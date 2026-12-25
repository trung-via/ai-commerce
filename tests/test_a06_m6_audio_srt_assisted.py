"""M6.1 only: synthetic non-speech PCM fixture, no external effects."""
import json
import struct
import subprocess
import wave
import pytest
from ai_commerce.e2e.a03_package_bridge import run_package, verify_package, E01Error
from test_a06_a03_package_bridge import make_owner, stills


def wav(path, *, seconds=24, value=1000):
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        stream.writeframes(struct.pack("<hh", value, -value) * (seconds * 4000))
    return path


def captions(path, text=None):
    text = text or "1\n00:00:00,200 --> 00:00:02,000\nSynthetic caption\n\n2\n00:00:03,200 --> 00:00:08,000\nFixture only\n"
    path.write_text(text, encoding="utf8", newline="\n")
    return path


def setup(tmp_path):
    package, receipt, _ = make_owner(tmp_path)
    return package, receipt, stills(tmp_path)


def run(tmp_path, **kwargs):
    package, receipt, assets = setup(tmp_path)
    return run_package(package, assets, tmp_path / "out", owner_receipt=receipt,
                       width=64, height=96, fps=2, **kwargs)


def video_hashes(path):
    raw = subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path),
                                   "-map", "0:v:0", "-f", "framemd5", "-"])
    return [line.rsplit(b",", 1)[-1].strip() for line in raw.splitlines() if not line.startswith(b"#")]


def test_public_cli_origin_choices_match_audio_owner():
    from ai_commerce.cli import build_parser
    from ai_commerce.e2e.package_audio import ORIGINS
    parser = build_parser()
    argv = ["creative-e2e", "run-package", "--package", "p.json",
            "--scene-assets", "assets.json", "--output", "out"]
    for origin in ORIGINS:
        selected = parser.parse_args(argv + ["--audio-origin", origin, "--subtitle-origin", origin])
        assert selected.audio_origin == selected.subtitle_origin == origin
    for option in ("--audio-origin", "--subtitle-origin"):
        for rejected in ("PROVIDER_GENERATED", "SYNTHETIC_CLOCK_ONLY", "LOCAL_FILE_UNCLASSIFIED"):
            with pytest.raises(SystemExit) as exc:
                parser.parse_args(argv + [option, rejected])
            assert exc.value.code == 2


@pytest.mark.parametrize("origin", ["SYNTHETIC_FIXTURE", "LOCAL_IMPORTED_PREVIEW"])
def test_pcm_and_srt_mux_reopen_no_claim(tmp_path, monkeypatch, origin):
    import socket
    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_k: pytest.fail("Network attempted"))
    audio = wav(tmp_path / "fixture.wav")
    srt = captions(tmp_path / "fixture.srt")
    if origin == "LOCAL_IMPORTED_PREVIEW":
        # Exercise the public CLI as well as the independent reopen path.
        from ai_commerce.cli import main
        package, receipt, assets = setup(tmp_path)
        mapping = tmp_path / "assets.json"
        mapping.write_text(json.dumps(assets), encoding="utf-8")
        assert main(["creative-e2e", "run-package", "--package", str(package),
                     "--owner-receipt", str(receipt), "--scene-assets", str(mapping),
                     "--output", str(tmp_path / "out"), "--width", "64", "--height", "96",
                     "--fps", "2", "--audio-wav", str(audio), "--audio-origin", origin,
                     "--subtitles-srt", str(srt), "--subtitle-origin", origin]) == 0
        output = verify_package(tmp_path / "out")
    else:
        output = run(tmp_path, audio_wav=audio, audio_origin=origin,
                     subtitles_srt=srt, subtitle_origin=origin)
    assert output["state"] == "DELIVERED" and output["ffprobe_full_decode"]
    assert output["audio_mode"] == "LOCAL_PCM_AAC" and output["audio_origin"] == origin and output["subtitle_origin"] == origin
    assert output["audio_activity"] == "NONZERO_PCM_NOT_SPEECH" and output["speech_sync"] == "NOT_ESTABLISHED"
    assert output["video_verification"]["frame_count"] == 48 and output["video_verification"]["audio"]["duration"] == "24"
    assert output["rights_status"] == "UNKNOWN" and output["realization_claim"] is False
    assert output["mux"]["base_output_sha256"] != output["output_sha256"]
    base = tmp_path / "out/custody/objects" / output["mux"]["base_output_sha256"]
    delivered = tmp_path / "out/video.mp4"
    assert len(video_hashes(base)) == 48 and video_hashes(base) == video_hashes(delivered)
    decoded_pcm = subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(delivered),
                                           "-map", "0:a:0", "-f", "s16le", "-"])
    assert len(decoded_pcm) >= 24 * 48000 * 2 * 2 and any(decoded_pcm)
    assert output["video_verification"]["audio"]["start_time"] == "0"
    # Independently challenge a plausible-looking shifted stream even if duration is unchanged.
    from ai_commerce.render import FFmpegRenderer, RenderPlan
    from ai_commerce.render.models import RenderError
    from ai_commerce.render.process import ToolRunner
    from ai_commerce.render.verify import verify_mp4
    from ai_commerce.operations import ArtifactRegistry
    registry = ArtifactRegistry(tmp_path / "out/custody")
    renderer = FFmpegRenderer(registry)
    plan = RenderPlan.from_dict(renderer.load(output["render"]["job_id"]).to_dict()["plan"])
    tools = renderer.detect()
    runner = ToolRunner(tmp_path, 60, [])
    class ShiftedProbe:
        def run(self, argv, stage, **kwargs):
            raw = runner.run(argv, stage, **kwargs)
            if stage == "FFPROBE":
                data = json.loads(raw)
                next(x for x in data["streams"] if x["codec_type"] == "audio")["start_time"] = "0.25"
                return json.dumps(data).encode()
            return raw
    with pytest.raises(RenderError, match="AAC stream start time exceeds"):
        verify_mp4(delivered, plan, tools, ShiftedProbe(), expected_audio=True)
    assert (tmp_path / "out" / "subtitles.srt").read_bytes() == srt.read_bytes()
    assert verify_package(tmp_path / "out") == output
    packet = tmp_path / "out/custody/e01/audio_observation.json"
    packet.write_bytes(b"{}")
    with pytest.raises(E01Error, match="M6_OBSERVATION_CHANGED"):
        verify_package(tmp_path / "out")


def test_sidecar_only_clock_preserves_silence(tmp_path):
    srt = captions(tmp_path / "fixture.srt")
    result = run(tmp_path, subtitles_srt=srt)
    assert result["audio_mode"] == "SILENT_AAC" and result["audio_clock_only"]
    assert result["audio_origin"] == "SYNTHETIC_CLOCK_ONLY" and result["audio_activity"] == "MEASURED_SILENCE"
    assert result["mux"] is None and result["speech_sync"] == "NOT_ESTABLISHED"
    assert verify_package(tmp_path / "out") == result
    (tmp_path / "out/subtitles.srt").write_bytes(b"tampered")
    with pytest.raises(E01Error, match="M6_SIDECAR_CHANGED"):
        verify_package(tmp_path / "out")


@pytest.mark.parametrize("case,error", [("length", "M6_AUDIO_DURATION"), ("clipped", "M6_AUDIO_CLIPPING"),
    ("format", "AUDIO_WAVE_CONTAINER_INVALID"), ("origin", "M6_AUDIO_ORIGIN"),
    ("overlap", "SRT_CUE_OVERLAP_OR_ZERO"), ("out_of_bounds", "SRT_EXCEEDS_MEASURED_PCM_DURATION"),
    ("cross_scene", "M6_SRT_SCENE_ALIGNMENT"), ("silent", "M6_AUDIO_ALL_SILENT"),
    ("silent_cue", "M6_SRT_PCM_CUE_SILENT")])
def test_invalid_audio_or_caption_no_render(tmp_path, monkeypatch, case, error):
    from ai_commerce.render import FFmpegRenderer
    monkeypatch.setattr(FFmpegRenderer, "render", lambda *_a, **_k: pytest.fail("Render attempted"))
    audio = wav(tmp_path / "fixture.wav", seconds=23 if case == "length" else 24,
                value=32767 if case == "clipped" else (0 if case == "silent" else 1000))
    if case == "silent_cue":
        # Nonzero technical samples outside both caption windows only.
        with wave.open(str(audio), "wb") as w:
            w.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            w.writeframes(b"\0" * (9 * 8000 * 2) + struct.pack("<hh", 1000, -1000) * (15 * 4000))
    if case == "format": audio.write_bytes(b"invalid")
    text = {"overlap": "1\n00:00:00,200 --> 00:00:02,000\nA\n\n2\n00:00:01,900 --> 00:00:02,500\nB\n",
            "out_of_bounds": "1\n00:00:23,000 --> 00:00:25,000\nA\n",
            "cross_scene": "1\n00:00:02,000 --> 00:00:04,000\nA\n"}.get(case)
    srt = captions(tmp_path / "fixture.srt", text)
    with pytest.raises(E01Error, match=error):
        run(tmp_path, audio_wav=audio, audio_origin=None if case == "origin" else "SYNTHETIC_FIXTURE",
            subtitles_srt=srt)
    assert not (tmp_path / "out/video.mp4").exists()


def test_burn_opt_in_or_explicit_tool_hold(tmp_path):
    import shutil, subprocess
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None or b"subtitles" not in subprocess.check_output([ffmpeg, "-hide_banner", "-filters"]):
        pytest.skip("Local FFmpeg subtitle filter unavailable")
    srt = captions(tmp_path / "fixture.srt")
    result = run(tmp_path, subtitles_srt=srt, subtitle_mode="burn", subtitle_origin="SYNTHETIC_FIXTURE")
    assert result["subtitle_mode"] == "burn" and result["mux"] is not None
    assert result["mux"]["base_output_sha256"] != result["output_sha256"]
    assert result["ffprobe_full_decode"] and result["video_verification"]["frame_count"] == 48
    base = tmp_path / "out/custody/objects" / result["mux"]["base_output_sha256"]
    delivered = tmp_path / "out/video.mp4"
    original_frames, burned_frames = video_hashes(base), video_hashes(delivered)
    assert len(original_frames) == len(burned_frames) == 48
    assert any(original_frames[i] != burned_frames[i] for i in (1, 2, 3))
    assert len(set(original_frames[:4])) == 1 and burned_frames[0] != burned_frames[1]
    assert verify_package(tmp_path / "out") == result
