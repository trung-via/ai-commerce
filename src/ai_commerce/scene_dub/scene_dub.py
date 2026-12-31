"""Offline edit plan and local preview inputs. No network, TTS or publication."""
import argparse
import json
import re
import subprocess
import wave
from pathlib import Path
from fractions import Fraction

from ai_commerce.scene_dub.voice_jobs import read_verified_snapshot
from ai_commerce.media.files import hash_file
from ai_commerce.production_orchestration.contracts import digest

RATE = 48000
FPS = 24
SAMPLES_PER_FRAME = RATE // FPS
TIMEOUT = 120
ORIGIN = "LOCAL_IMPORTED_PREVIEW"


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def frame_at(ms):
    return (ms * FPS + 500) // 1000


def sample_ms(samples):
    return (samples * 1000 + RATE // 2) // RATE


def plan(spec):
    """Times are integer milliseconds. Cue offsets are relative to the cut."""
    cuts = spec["cuts"]
    check(2 <= len(cuts) <= 64, "story and final reveal required")
    jobs, edits, seen, voices = [], [], set(), {}
    clock = 0
    affiliate = spec.get("affiliate", True)
    check(type(affiliate) is bool, "affiliate must be boolean")
    if not affiliate:
        check(not any(k in spec for k in ("sku", "product", "callback", "affiliate_route")), "nonaffiliate product fields")
    for i, cut in enumerate(cuts):
        key = cut["scene_id"]
        check(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key) and key.lower() not in seen,
              "invalid or duplicate scene")
        seen.add(key.lower())
        start, length = cut["in_ms"], cut["duration_ms"]
        check(type(start) is int and type(length) is int and start >= 0
              and 0 < length <= 180000 - clock, "invalid cut or preview too long")
        at_frame = frame_at(clock)
        frames = frame_at(clock + length) - at_frame
        check(frames > 0, "cut shorter than frame clock")
        if "duration_frames" in cut:
            check(type(cut["duration_frames"]) is int and cut["duration_frames"] == frames,
                  "declared frames disagree with cumulative clock")
        if not affiliate:
            check(not any(k in cut for k in ("sku", "product", "callback", "affiliate_route")), "nonaffiliate product fields")
        elif i == len(cuts) - 1:
            check(cut.get("sku", "").strip() and 1000 <= length <= 3000
                  and 24 <= frames <= 72
                  and cut.get("callback", "").strip(), "final product payoff")
        else:
            check(not any(k in cut for k in ("sku", "product", "callback", "affiliate_route")), "early product placement")
        framing = cut.get("framing", "fit")
        check(framing in ("fit", "crop") and (framing != "crop" or bool(cut.get("framing_reason", "").strip())),
              "crop must have framing justification")
        edits.append(dict(scene_id=key, source=cut["source"], in_ms=start,
                          at_ms=clock, duration_ms=length, at_frame=at_frame,
                          duration_frames=frames, framing=framing))
        previous = 0
        for cue in cut.get("lines", []):
            a, b = cue["from_ms"], cue["to_ms"]
            check(type(a) is int and type(b) is int and previous <= a < b <= length,
                  "overlap or line outside shot")
            previous = b
            role, text = cue["role"].strip(), cue["text"].strip()
            voice = spec["cast"][role].strip()
            check(role and voice and text and '\n' not in text and '\r' not in text,
                  "empty cast or invalid text")
            voices[role] = voice
            start_sample = at_frame * SAMPLES_PER_FRAME + a * 48
            end_sample = min(at_frame * SAMPLES_PER_FRAME + b * 48,
                             (at_frame + frames) * SAMPLES_PER_FRAME)
            check(start_sample < end_sample, "line outside exact frame clock")
            jobs.append(dict(role=role, voice_id=voice, text=text,
                             start_ms=sample_ms(start_sample), end_ms=sample_ms(end_sample),
                             start_sample=start_sample, end_sample=end_sample,
                             wav=f"cue_{len(jobs)+1:03}.wav"))
            if "delivery" in cue:
                jobs[-1]["delivery"] = cue["delivery"]
        clock += length
    check(len(set(voices.values())) == len(voices) >= 2, "distinct character voices")
    n = frame_at(clock)
    result = dict(duration_ms=clock, duration_frames=n, duration_samples=n*SAMPLES_PER_FRAME,
                  fps=FPS, edits=edits, jobs=jobs, affiliate=affiliate, status="PREVIEW_ONLY")
    if affiliate:
        result.update(product=cuts[-1]["sku"], callback=cuts[-1]["callback"],
                      payoff_frames=edits[-1]["duration_frames"])
    return result


def stamp(ms):
    return f"{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02},{ms%1000:03}"


def soundtrack(p, wav_dir, *, voice_identity, synthetic_fixture=False):
    """Mix only verified PCM snapshots; never reopen mutable source WAV paths."""
    check(isinstance(voice_identity, dict) and bool(voice_identity.get("model"))
          and bool(voice_identity.get("version")), "VOICE_IDENTITY_REQUIRED")
    is_fixture = voice_identity["model"] == "offline-test-fixture"
    check(type(synthetic_fixture) is bool and synthetic_fixture == is_fixture,
          "VOICE_SYNTHETIC_FIXTURE_EXPLICIT")
    track = bytearray(p["duration_samples"] * 2)
    receipts = []
    for job in p["jobs"]:
        path = wav_dir / job["wav"]
        receipt, data, receipt_sha = read_verified_snapshot(
            job, path, path.with_suffix(".json"), voice_identity)
        at = job["start_sample"] * 2
        track[at:at+len(data)] = data
        receipts.append({"receipt": receipt, "receipt_sha256": receipt_sha})
    return track, receipts


def probe(path):
    args = ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)]
    return json.loads(subprocess.check_output(args, timeout=TIMEOUT))["streams"]


def verify_video(path, frames, *, audio=False):
    streams = probe(path)
    v = [s for s in streams if s["codec_type"] == "video"]
    a = [s for s in streams if s["codec_type"] == "audio"]
    check(len(v) == 1 and v[0].get("codec_name") == "h264" and
          (v[0]["width"], v[0]["height"], v[0].get("pix_fmt")) == (1080,1920,"yuv420p")
          and v[0].get("avg_frame_rate") == "24/1"
          and int(v[0].get("nb_frames", "0")) == frames, "short shot or frame drift")
    frame_info = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames",
         "-show_entries", "frame=best_effort_timestamp", "-of", "json", str(path)], timeout=TIMEOUT))["frames"]
    tick = Fraction(v[0]["time_base"])
    check(len(frame_info) == frames and all(Fraction(int(f["best_effort_timestamp"]))*tick == Fraction(i,FPS)
              for i,f in enumerate(frame_info)), "nonuniform frame timestamps")
    check((len(a) == 1 and a[0].get("codec_name") == "aac" and
           a[0].get("sample_rate") == "48000" and a[0].get("channels") == 1)
          if audio else len(a) == 0, "unexpected audio stream")


def _media_pin(path, origin=ORIGIN):
    path = Path(path).resolve()
    sha, size = hash_file(path)
    return {"path": str(path), "sha256": sha, "size_bytes": size, "asset_origin": origin}


def prepare(spec, root, wav_dir, out, *, voice_identity=None, synthetic_fixture=False):
    p = plan(spec)
    track, voice_receipts = soundtrack(p, wav_dir, voice_identity=voice_identity,
                                      synthetic_fixture=synthetic_fixture)
    out.mkdir(parents=True, exist_ok=False)
    assets = {}
    for i, edit in enumerate(p["edits"]):
        source = (root / edit["source"]).resolve()
        check(source.is_relative_to(root.resolve()) and source.is_file()
              and source.suffix.lower() in {".mp4", ".mkv", ".mov"}, "local media only")
        dest = out / f"shot_{i:03}.mp4"
        framing = (
            "scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            "pad=1080:1920:(ow-iw)/2:(oh-ih)/2" if edit["framing"] == "fit" else
            "scale=1080:1920:force_original_aspect_ratio=increase:force_divisible_by=2,"
            "crop=1080:1920")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-n", "-protocol_whitelist",
                        "file", "-format_whitelist", "mov,matroska,webm", "-ss",
                        str(edit["in_ms"]/1000), "-i", str(source), "-frames:v",
                        str(edit["duration_frames"]), "-map", "0:v:0", "-an", "-sn",
                        "-map_metadata", "-1", "-vf", "fps=24," + framing + ",setsar=1",
                        "-c:v", "libx264", "-preset", "fast", "-threads", "2",
                        "-pix_fmt", "yuv420p", str(dest)], check=True, timeout=TIMEOUT)
        verify_video(dest, edit["duration_frames"])
        assets[edit["scene_id"]] = dict(path=str(dest.resolve()), asset_origin=ORIGIN)
    audio, subs = out / "dub.wav", out / "dub.srt"
    with wave.open(str(audio), "wb") as f:
        f.setparams((1, 2, RATE, 0, "NONE", "NONE"))
        f.writeframes(track)
    subs.write_text("".join(
        f"{i}\n{stamp(j['start_ms'])} --> {stamp(j['end_ms'])}\n{j['text']}\n\n"
        for i, j in enumerate(p["jobs"], 1)), encoding="utf8")
    manifest = out / "shots.concat"
    manifest.write_text("".join(f"file 'shot_{i:03}.mp4'\n" for i in range(len(p["edits"]))), encoding="ascii")
    assembled = out / "preview.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "concat", "-safe", "1",
                    "-i", str(manifest), "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0",
                    "-vf", "setpts=N/(24*TB)", "-fps_mode", "passthrough",
                    "-c:v", "libx264", "-preset", "fast", "-threads", "2", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-ar", "48000", "-ac", "1",
                    "-movflags", "+faststart", "-map_metadata", "-1", str(assembled)],
                   check=True, timeout=TIMEOUT)
    verify_video(assembled, p["duration_frames"], audio=True)
    result = dict(status="PREVIEW_ONLY", assembled_preview=str(assembled.resolve()),
                  duration_frames=p["duration_frames"], duration_samples=p["duration_samples"],
                  audio_wav=str(audio.resolve()), subtitles_srt=str(subs.resolve()),
                  affiliate=p["affiliate"], already_assembled=True,
                  voice_receipts=voice_receipts, synthetic_fixture=synthetic_fixture,
                  voice_identity=voice_identity, plan_sha256=digest(p),
                  media={"assets": {k: _media_pin(v["path"], v["asset_origin"]) for k,v in assets.items()},
                         "audio": _media_pin(audio), "subtitles": _media_pin(subs)})
    if p["affiliate"]:
        result.update(product=p["product"], payoff_frames=p["payoff_frames"])
    args = dict(imported_preview=True, scene_assets=assets, allow_motion=True, silence=False,
                audio_wav=str(audio.resolve()), audio_origin=ORIGIN,
                subtitles_srt=str(subs.resolve()), subtitle_origin=ORIGIN)
    (out / "preview_kwargs.json").write_text(json.dumps(args, indent=2), encoding="utf8")
    (out / "render_receipt.json").write_text(json.dumps(result, indent=2), encoding="utf8")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("spec", type=Path)
    parser.add_argument("--prepare", nargs=2, type=Path, metavar=("WAV_DIR", "OUTPUT"))
    parser.add_argument("--voice-identity", type=Path, help="Expected voice producer identity JSON (required with --prepare)")
    options = parser.parse_args()
    brief = json.loads(options.spec.read_text(encoding="utf8"))
    if options.prepare:
        if options.voice_identity is None:
            parser.error("--prepare requires --voice-identity")
        identity = json.loads(options.voice_identity.read_text(encoding="utf8"))
        prepare(brief, options.spec.parent, *options.prepare, voice_identity=identity)
    else:
        print(json.dumps(plan(brief), ensure_ascii=False, indent=2))
