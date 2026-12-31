"""Offline edit plan and local preview inputs. No network, TTS or publication."""
import argparse
import json
import re
import subprocess
import wave
from pathlib import Path

RATE = 48000
ORIGIN = "LOCAL_IMPORTED_PREVIEW"


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def plan(spec):
    """Times are integer milliseconds. Cue offsets are relative to the cut."""
    cuts = spec["cuts"]
    check(2 <= len(cuts) <= 64, "story and final reveal required")
    jobs, edits, seen, voices = [], [], set(), {}
    clock = 0
    for i, cut in enumerate(cuts):
        key = cut["scene_id"]
        check(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key) and key.lower() not in seen,
              "invalid or duplicate scene")
        seen.add(key.lower())
        start, length = cut["in_ms"], cut["duration_ms"]
        check(type(start) is int and type(length) is int and start >= 0
              and 0 < length <= 180000 - clock, "invalid cut or preview too long")
        if i == len(cuts) - 1:
            check(cut.get("sku", "").strip() and 1000 <= length <= 3000
                  and cut.get("callback", "").strip(), "final product payoff")
        else:
            check("sku" not in cut, "early product placement")
        edits.append(dict(scene_id=key, source=cut["source"], in_ms=start,
                          at_ms=clock, duration_ms=length))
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
            jobs.append(dict(role=role, voice_id=voice, text=text, start_ms=clock+a,
                             end_ms=clock+b, wav=f"cue_{len(jobs)+1:03}.wav"))
        clock += length
    check(len(set(voices.values())) == len(voices) >= 2, "distinct character voices")
    return dict(duration_ms=clock, edits=edits, jobs=jobs, product=cuts[-1]["sku"],
                callback=cuts[-1]["callback"], status="PREVIEW_ONLY")


def stamp(ms):
    return f"{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02},{ms%1000:03}"


def soundtrack(p, wav_dir):
    track = bytearray(p["duration_ms"] * 96)
    for job in p["jobs"]:
        with wave.open(str(wav_dir / job["wav"]), "rb") as f:
            check((f.getnchannels(), f.getsampwidth(), f.getframerate()) == (1, 2, RATE),
                  "expected mono PCM16 48kHz")
            n = f.getnframes()
            check(0 < n <= (job["end_ms"]-job["start_ms"])*48, "rewrite long or empty cue")
            data = f.readframes(n)
            check(len(data) == 2*n and any(data), "silent or truncated cue")
            at = job["start_ms"]*96
            track[at:at+len(data)] = data
    return track


def prepare(spec, root, wav_dir, out):
    p = plan(spec)
    track = soundtrack(p, wav_dir)
    out.mkdir(parents=True, exist_ok=False)
    assets = {}
    for i, edit in enumerate(p["edits"]):
        source = (root / edit["source"]).resolve()
        check(source.is_relative_to(root.resolve()) and source.is_file()
              and source.suffix.lower() in {".mp4", ".mkv", ".mov"}, "local media only")
        dest = out / f"shot_{i:03}.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-n", "-protocol_whitelist",
                        "file", "-format_whitelist", "mov,matroska,webm", "-ss",
                        str(edit["in_ms"]/1000), "-i", str(source), "-t",
                        str(edit["duration_ms"]/1000), "-map", "0:v:0", "-an", "-sn",
                        "-map_metadata", "-1", "-vf",
                        "fps=24,scale=1080:1920:force_original_aspect_ratio=decrease:"
                        "force_divisible_by=2,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(dest)], check=True)
        frames = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                          "-show_entries", "stream=nb_frames", "-of", "csv=p=0",
                                          str(dest)])
        check(frames.strip().isdigit() and int(frames) > 0 and
              abs(int(frames)*1000 - edit["duration_ms"]*24) < 1000, "short shot")
        assets[edit["scene_id"]] = dict(path=str(dest.resolve()), asset_origin=ORIGIN)
    audio, subs = out / "dub.wav", out / "dub.srt"
    with wave.open(str(audio), "wb") as f:
        f.setparams((1, 2, RATE, 0, "NONE", "NONE"))
        f.writeframes(track)
    subs.write_text("".join(
        f"{i}\n{stamp(j['start_ms'])} --> {stamp(j['end_ms'])}\n{j['text']}\n\n"
        for i, j in enumerate(p["jobs"], 1)), encoding="utf8")
    args = dict(imported_preview=True, scene_assets=assets, allow_motion=True, silence=False,
                audio_wav=str(audio.resolve()), audio_origin=ORIGIN,
                subtitles_srt=str(subs.resolve()), subtitle_origin=ORIGIN)
    (out / "preview_kwargs.json").write_text(json.dumps(args, indent=2), encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("spec", type=Path)
    parser.add_argument("--prepare", nargs=2, type=Path, metavar=("WAV_DIR", "OUTPUT"))
    options = parser.parse_args()
    brief = json.loads(options.spec.read_text(encoding="utf8"))
    if options.prepare:
        prepare(brief, options.spec.parent, *options.prepare)
    else:
        print(json.dumps(plan(brief), ensure_ascii=False, indent=2))
