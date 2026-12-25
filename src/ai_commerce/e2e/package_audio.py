"""M6.1 local byte custody and B1.3 technical observations, never speech claims."""
from fractions import Fraction
from io import BytesIO
import wave

from ai_commerce.core.provenance import sha256_bytes
from ai_commerce.creative_quality import audio_observation as pcm, subtitle_clock_observation as srt
from ai_commerce.media.files import open_regular
from .service import E01Error

WAV = "e01/audio.wav"
SRT = "e01/subtitles.srt"
AUDIO_OBS = "e01/audio_observation.json"
SRT_OBS = "e01/srt_observation.json"
ACTIVITY = "e01/srt_pcm_activity.json"
# A real local TTS/caption artifact is neither a Human-supplied recording
# nor a synthetic test fixture. This import class proves byte custody and
# PCM activity only; it does not establish speech correctness or rights.
ORIGINS = {"HUMAN_SUPPLIED", "SYNTHETIC_FIXTURE", "LOCAL_IMPORTED_PREVIEW"}


def require(ok, code):
    if not ok:
        raise E01Error(code)


def read(path, limit):
    with open_regular(path) as stream:
        raw = stream.read(limit + 1)
    require(0 < len(raw) <= limit, "M6_SOURCE_SIZE")
    return raw


def clock_wave(frames, fps):
    # Silent clock reference only, never an audible substitute for missing speech.
    count = Fraction(frames * 8000, fps)
    require(count.denominator == 1 and 0 < count <= pcm.MAX_BYTES // 2 - 44,
            "M6_CLOCK_DURATION_UNSUPPORTED")
    raw = BytesIO()
    with wave.open(raw, "wb") as out:
        out.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        out.writeframes(b"\0" * (count.numerator * 2))
    return raw.getvalue()


def observe(registry, timeline, fps, *, audio_origin, subtitle_origin, subtitle_mode,
            wav_sha, srt_sha, clock_only, write=False):
    require(audio_origin in (ORIGINS | {"SYNTHETIC_CLOCK_ONLY"})
            and (clock_only == (audio_origin == "SYNTHETIC_CLOCK_ONLY")), "M6_AUDIO_ORIGIN")
    require(subtitle_mode in {"sidecar", "burn"} and (srt_sha is not None or subtitle_mode == "sidecar")
            and (subtitle_origin in (ORIGINS | {"LOCAL_FILE_UNCLASSIFIED"}) if srt_sha is not None
                 else subtitle_origin is None), "M6_SUBTITLE_ORIGIN")
    if clock_only:
        require(srt_sha is not None and sha256_bytes(clock_wave(sum(x["duration_frames"] for x in timeline), fps)) == wav_sha,
                "M6_CLOCK_BINDING")
    try:
        audio = pcm.inspect_local_pcm_wav(registry.root, WAV, wav_sha)
        metrics = audio.to_dict()["observed"]
        duration = Fraction(sum(x["duration_frames"] for x in timeline), fps)
        require(Fraction(metrics["duration_fraction_seconds"]) == duration, "M6_AUDIO_DURATION")
        require(metrics["clipped_sample_count"] == 0, "M6_AUDIO_CLIPPING")
        require(not clock_only or metrics["all_samples_zero"], "M6_CLOCK_NOT_SILENT")
        require(clock_only or not metrics["all_samples_zero"], "M6_AUDIO_ALL_SILENT")
        timing = activity = None
        if srt_sha is not None:
            timing = srt.inspect_local_srt_clock(registry.root, audio.raw, WAV, wav_sha,
                                                srt_ref=SRT, srt_sha256=srt_sha)
            for cue in timing.to_dict()["timing"]["cues"]:
                start, end = Fraction(cue["start_ms"], 1000), Fraction(cue["end_ms"], 1000)
                require(any(Fraction(sc["start_frame"], fps) <= start < end <=
                            Fraction(sc["start_frame"] + sc["duration_frames"], fps)
                            for sc in timeline), "M6_SRT_SCENE_ALIGNMENT")
            activity = srt.inspect_local_srt_pcm_activity(registry.root, audio.raw, WAV, wav_sha,
                srt_ref=SRT, srt_sha256=srt_sha, clock_packet=timing.raw)
            if not clock_only:
                require(all(row["nonzero_sample_count"] > 0 for row in activity.to_dict()["measurement"]["windows"]),
                        "M6_SRT_PCM_CUE_SILENT")
        for ref, obs in ((AUDIO_OBS, audio), (SRT_OBS, timing), (ACTIVITY, activity)):
            if obs is not None:
                if write:
                    require(registry.put_immutable(ref, obs.raw) is True, "M6_OBSERVATION_ALREADY_EXISTS")
                else:
                    require(read(registry.safe_path(ref), 1024 * 1024) == obs.raw, "M6_OBSERVATION_CHANGED")
        return {"audio_origin": audio_origin, "audio_clock_only": clock_only,
                "audio_source_sha256": wav_sha, "audio_observation_sha256": sha256_bytes(audio.raw),
                "audio_activity": "MEASURED_SILENCE" if metrics["all_samples_zero"] else "NONZERO_PCM_NOT_SPEECH",
                "subtitle_origin": subtitle_origin, "subtitle_mode": subtitle_mode,
                "srt_source_sha256": srt_sha, "srt_observation_sha256": sha256_bytes(timing.raw) if timing else None,
                "srt_pcm_activity_sha256": sha256_bytes(activity.raw) if activity else None,
                "speech_sync": "NOT_ESTABLISHED", "realization_claim": False}
    except (pcm.AudioObservationHold, srt.SrtObservationHold) as exc:
        raise E01Error(str(exc)) from exc


def capture(registry, timeline, fps, *, wav, audio_origin, subtitle, subtitle_origin, subtitle_mode):
    require((wav is None and audio_origin is None) or (wav is not None and audio_origin in ORIGINS), "M6_AUDIO_ORIGIN")
    require(subtitle_mode in {"sidecar", "burn"} and (subtitle is not None or subtitle_mode == "sidecar")
            and (subtitle_origin is None or (subtitle is not None and subtitle_origin in ORIGINS)), "M6_SUBTITLE_ORIGIN")
    if wav is None and subtitle is None:
        return None
    clock_only = wav is None
    raw = clock_wave(sum(x["duration_frames"] for x in timeline), fps) if clock_only else read(wav, pcm.MAX_BYTES)
    require(registry.put_immutable(WAV, raw) is True, "M6_SOURCE_ALREADY_EXISTS")
    caption = read(subtitle, srt.MAX_SRT_BYTES) if subtitle is not None else None
    if caption is not None:
        require(registry.put_immutable(SRT, caption) is True, "M6_SOURCE_ALREADY_EXISTS")
    return observe(registry, timeline, fps, audio_origin="SYNTHETIC_CLOCK_ONLY" if clock_only else audio_origin,
                   subtitle_origin=(subtitle_origin or "LOCAL_FILE_UNCLASSIFIED") if caption is not None else None,
                   subtitle_mode=subtitle_mode, wav_sha=sha256_bytes(raw),
                   srt_sha=sha256_bytes(caption) if caption is not None else None, clock_only=clock_only, write=True)


def reopen(registry, timeline, fps, record):
    actual = observe(registry, timeline, fps, audio_origin=record["audio_origin"],
                     subtitle_origin=record["subtitle_origin"], subtitle_mode=record["subtitle_mode"],
                     wav_sha=record["audio_source_sha256"], srt_sha=record["srt_source_sha256"],
                     clock_only=record["audio_clock_only"])
    require(actual == record, "M6_BINDING_CHANGED")
    return actual
