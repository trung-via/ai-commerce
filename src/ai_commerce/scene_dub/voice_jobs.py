"""Scene-dub local speech jobs. Stock default; explicit existing local bank preview only."""
from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import struct
import tempfile
import wave

from .voice_bank import (PUBLIC_KEY, BANK_RECEIPT_SCHEMA, BANK_CACHE_SCHEMA, public_request, validate_optin_identity,
                         BANK_NATIVE_MODE, BANK_IDENTITY_FIELDS, BANK_SAMPLING, LocalSelection,
                         validate_native_identity, decode_profile)

RATE = 48000
CACHE_SCHEMA = "SceneDubVoiceReceipt.v1"
SCHEMA = "SceneDubVoiceReceipt.v2"
STOCK_VOICES = {"stock_mai_anh": "Mai Anh", "stock_thien_minh": "Thiện Minh",
                "stock_hai_dang": "Hải Đăng", "stock_pham_tuyen": "Phạm Tuyên",
                "stock_minh_duc": "Minh Đức"}
MAX_FRAMES = RATE * 180
MAX_BYTES = MAX_FRAMES * 2 + 65536
_NAME = re.compile(r"cue_[0-9]{3,6}\.wav\Z")


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(data):
    return sha256(data).hexdigest()


def request_for(job, identity):
    """Audio identity only: timeline repositioning need not resynthesize speech."""
    text, voice = job.get("text"), job.get("voice_id")
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        raise ValueError("VOICE_TEXT_INVALID")
    if voice not in STOCK_VOICES and (not isinstance(identity, dict) or PUBLIC_KEY not in identity):
        raise ValueError("VOICE_STOCK_ID_REQUIRED")
    if not isinstance(identity, dict) or not identity.get("model") or not identity.get("version"):
        raise ValueError("VOICE_IDENTITY_REQUIRED")
    if voice in STOCK_VOICES:
        # Opt-in selection is validated even when this particular cue is stock.
        # A stock cue neither consumes private conditioning nor needs bank data
        # in its receipt/cache identity. Legacy stock-only requests are unchanged.
        stock_identity = identity
        if BANK_IDENTITY_FIELDS & identity.keys():
            validate_optin_identity(identity)
            stock_identity = {k: v for k, v in identity.items() if k not in BANK_IDENTITY_FIELDS}
        row = {"text": text, "voice_id": voice, "stock_preset": STOCK_VOICES[voice],
               "delivery": job.get("delivery", "stock_default"), "identity": stock_identity}
    else:
        row = public_request(job, identity)
    if len(_json(row)) > 65536:
        raise ValueError("VOICE_REQUEST_TOO_LARGE")
    return row


def cache_key(job, identity):
    return _digest(_json(request_for(job, identity)))


def receipt_contract(job, identity):
    req = request_for(job, identity)
    if "bank_profile" not in req:
        return SCHEMA, CACHE_SCHEMA, "stock_preset_only"
    if identity["model"] == "offline-test-fixture":
        return BANK_RECEIPT_SCHEMA, BANK_CACHE_SCHEMA, "bank_fixture_only"
    validate_native_identity(identity)
    return BANK_RECEIPT_SCHEMA, BANK_CACHE_SCHEMA, BANK_NATIVE_MODE


def _capacity(job):
    if "start_sample" in job or "end_sample" in job:
        a, b = job.get("start_sample"), job.get("end_sample")
        if type(a) is not int or type(b) is not int or not 0 <= a < b:
            raise ValueError("VOICE_SAMPLE_WINDOW_INVALID")
        return b - a
    if "start_ms" in job or "end_ms" in job:
        a, b = job.get("start_ms"), job.get("end_ms")
        if type(a) is not int or type(b) is not int or not 0 <= a < b:
            raise ValueError("VOICE_TIME_WINDOW_INVALID")
        return (b - a) * 48
    return MAX_FRAMES


def inspect_wav(payload):
    """Validate one byte snapshot; reject truncated, wrong-format, silent/DC data."""
    if not isinstance(payload, bytes) or not 44 <= len(payload) <= MAX_BYTES:
        raise ValueError("VOICE_WAV_SIZE_INVALID")
    try:
        with wave.open(BytesIO(payload), "rb") as f:
            if (f.getnchannels(), f.getsampwidth(), f.getframerate(), f.getcomptype()) != (1, 2, RATE, "NONE"):
                raise ValueError("VOICE_WAV_FORMAT_INVALID")
            frames = f.getnframes()
            if not 0 < frames <= MAX_FRAMES:
                raise ValueError("VOICE_WAV_FRAMES_INVALID")
            data = f.readframes(frames)
    except (EOFError, wave.Error, OSError) as exc:
        raise ValueError("VOICE_WAV_DECODE_FAILED") from exc
    if len(data) != frames * 2:
        raise ValueError("VOICE_WAV_TRUNCATED")
    lo, hi = 32767, -32768
    for (x,) in struct.iter_unpack("<h", data):
        lo = min(lo, x)
        hi = max(hi, x)
    if hi == lo or max(abs(lo), abs(hi)) < 8:
        raise ValueError("VOICE_WAV_SILENT_OR_DC")
    return {"wav_sha256": _digest(payload), "bytes": len(payload),
            "frames": frames, "sample_rate": RATE, "channels": 1,
            "sample_width_bytes": 2, "duration_ms": frames * 1000 / RATE,
            "peak_pcm": max(abs(lo), abs(hi))}


def _receipt(job, payload, identity):
    stats = inspect_wav(payload)
    if stats["frames"] > _capacity(job):
        raise ValueError("VOICE_WAV_OVER_WINDOW")
    role = job.get("role")
    if not isinstance(role, str) or not role.strip():
        raise ValueError("VOICE_ROLE_REQUIRED")
    schema, _, delivery = receipt_contract(job, identity)
    return {"schema": schema, "key": cache_key(job, identity), "role": role,
            "request": request_for(job, identity), "audio": stats,
            "delivery_applied": delivery, "filename": job["wav"],
            "window_samples": _capacity(job),
            "start_sample": job.get("start_sample"), "end_sample": job.get("end_sample"),
            "start_ms": job.get("start_ms"), "end_ms": job.get("end_ms")}


def read_verified_snapshot(job, wav_path, receipt, identity):
    """Read each file once, validate current job and return exact consumed PCM."""
    receipt_sha = None
    if isinstance(receipt, (str, Path)):
        sidecar = Path(receipt)
        if sidecar.is_symlink() or not sidecar.is_file():
            raise ValueError("VOICE_RECEIPT_FILE_INVALID")
        with sidecar.open("rb") as f:
            raw = f.read(65537)
        if len(raw) > 65536:
            raise ValueError("VOICE_RECEIPT_TOO_LARGE")
        receipt_sha = _digest(raw)
        receipt = json.loads(raw.decode("utf-8"))
    path = Path(wav_path)
    if path.is_symlink() or not path.is_file() or path.name != job["wav"]:
        raise ValueError("VOICE_FILE_INVALID")
    with path.open("rb") as f:
        payload = f.read(MAX_BYTES + 1)
    if _receipt(job, payload, identity) != receipt:
        raise ValueError("VOICE_RECEIPT_MISMATCH")
    with wave.open(BytesIO(payload), "rb") as f:
        pcm = f.readframes(f.getnframes())
    return receipt, pcm, receipt_sha


def validate_receipt(job, wav_path, receipt, identity):
    """Compatibility API for a validated receipt, with no separate read."""
    return read_verified_snapshot(job, wav_path, receipt, identity)[0]


def _exclusive(path, payload):
    """Never replace an existing success or partial output."""
    with path.open("xb") as f:
        f.write(payload)


def generate_jobs(jobs, cache_dir, out_dir, producer, identity):
    """Single local worker. Producer(job)->bytes, cache and materialize fresh output.

    Cache corruption fails closed rather than overwriting or replaying it.
    Any uncommitted producer failure leaves its marker for explicit reconciliation.
    Delivery is keyed but stock producer cannot claim acting-style conditioning.
    """
    cache_dir, out_dir = Path(cache_dir), Path(out_dir)
    if cache_dir.is_symlink() or out_dir.is_symlink():
        raise ValueError("VOICE_DIRECTORY_SYMLINK")
    rows = list(jobs)
    names = [j.get("wav") for j in rows]
    if not names or len(set(names)) != len(names) or any(
            not isinstance(n, str) or not _NAME.fullmatch(n) for n in names):
        raise ValueError("VOICE_JOB_FILENAME_INVALID")
    # Validate requests before creating any output.
    for job in rows:
        _, _, delivery = receipt_contract(job, identity)
        if delivery == BANK_NATIVE_MODE:
            # Generic producers may provide synthetic fixture PCM but cannot
            # issue local-reference receipts for an unverified private selection.
            if type(producer) is not LocalVieNeuProducer:
                raise ValueError("VOICE_BANK_LOCAL_PRODUCER_REQUIRED")
            producer.validate_bank_job(job, identity)
        _capacity(job)
        if not isinstance(job.get("role"), str) or not job["role"].strip():
            raise ValueError("VOICE_ROLE_REQUIRED")
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=False)
    receipts = []
    for job in rows:
        key = cache_key(job, identity)
        _, cache_schema, _ = receipt_contract(job, identity)
        wav, sidecar, marker = (cache_dir / (key + suffix)
                                for suffix in (".wav", ".json", ".inflight"))
        if any(p.is_symlink() for p in (wav, sidecar, marker)):
            raise ValueError("VOICE_CACHE_SYMLINK")
        if marker.exists():
            raise ValueError("VOICE_INFLIGHT_HOLD")
        if wav.exists() or sidecar.exists():
            if not wav.is_file() or not sidecar.is_file():
                raise ValueError("VOICE_CACHE_INCOMPLETE")
            with wav.open("rb") as f:
                payload = f.read(MAX_BYTES + 1)
            with sidecar.open("rb") as f:
                stored = json.loads(f.read(65537).decode("utf-8"))
            expected = {"schema": cache_schema, "key": key,
                        "request": request_for(job, identity), "audio": inspect_wav(payload)}
            if stored != expected:
                raise ValueError("VOICE_CACHE_MISMATCH")
        else:
            _exclusive(marker, b"local voice job started\n")
            payload = producer(job)
            stats = inspect_wav(payload)
            # A long generated cue remains available for diagnosis, but may not
            # be materialized into an insufficient timing window.
            stored = {"schema": cache_schema, "key": key,
                      "request": request_for(job, identity), "audio": stats}
            _exclusive(wav, payload)
            _exclusive(sidecar, _json(stored))
            marker.unlink()
        receipt = _receipt(job, payload, identity)
        dest = out_dir / job["wav"]
        _exclusive(dest, payload)
        _exclusive(dest.with_suffix(".json"), _json(receipt))
        validate_receipt(job, dest, receipt, identity)
        receipts.append(receipt)
    return receipts


class LocalVieNeuProducer:
    """Read-only reuse of the existing TV producer in an isolated local process.

    Set process env HF_HUB_OFFLINE=1, HF_HOME=<benchmark>/hf,
    PYTHONDONTWRITEBYTECODE=1 before constructing. No TV profile registry or state used.
    """
    def __init__(self, producer_dir, benchmark_root, *, bank_selection=None):
        import importlib
        from importlib.metadata import version
        import importlib.util
        import os
        import sys

        self.root = Path(benchmark_root).resolve(strict=True)
        self.producer_dir = Path(producer_dir).resolve(strict=True)
        if (os.environ.get("HF_HUB_OFFLINE") != "1"
                or Path(os.environ.get("HF_HOME", ".")).resolve() != self.root / "hf"
                or not sys.dont_write_bytecode):
            raise RuntimeError("VOICE_OFFLINE_CHILD_REQUIRED")
        if version("vieneu") != "3.8.5":
            raise RuntimeError("VOICE_SDK_VERSION_MISMATCH")
        sys.path.insert(0, str(self.producer_dir))
        self.adapter = importlib.import_module("voiceover_vieneu")
        self.revision = importlib.import_module("voiceover_revision")
        self.store = importlib.import_module("voiceover_audio_store")
        for mod in (self.adapter, self.revision, self.store):
            if Path(mod.__file__).resolve().parent != self.producer_dir:
                raise RuntimeError("VOICE_PRODUCER_ORIGIN_MISMATCH")
        sdk_dir = Path(importlib.util.find_spec("vieneu").origin).parent
        raw = (sdk_dir / "assets" / "voices_v3_turbo.json").read_bytes()
        stock = json.loads(raw)["presets"]
        if not all(x in stock for x in STOCK_VOICES.values()):
            raise RuntimeError("VOICE_STOCK_PRESET_MISSING")
        codec_ref = (self.root / "hf" / "hub" /
                     ("models--" + self.adapter.CODEC_REPO.replace("/", "--")) /
                     "refs" / "main")
        if codec_ref.read_text(encoding="ascii").strip() != self.adapter.CODEC_REVISION:
            raise RuntimeError("VOICE_CODEC_REF_NOT_PINNED")
        self.identity = {
            "model": self.adapter.MODEL_REPO,
            "version": "vieneu-sdk-3.8.5-int8-cpu",
            "model_revision": self.adapter.MODEL_REVISION,
            "codec_repo": self.adapter.CODEC_REPO,
            "codec_revision": self.adapter.CODEC_REVISION,
            "stock_presets_sha256": _digest(raw),
            "producer_sha256": _digest(Path(self.adapter.__file__).read_bytes()),
            "wav_store_sha256": _digest(Path(self.store.__file__).read_bytes()),
            "delivery_mode": "stock_preset_only"
        }
        self._bank_selection = bank_selection
        self._bank_profiles = {}
        if bank_selection is not None:
            if type(bank_selection) is not LocalSelection:
                raise ValueError("VOICE_BANK_PRIVATE_SELECTION_REQUIRED")
            self.identity.update({PUBLIC_KEY: bank_selection.public,
                                  "bank_conditioning_mode": BANK_NATIVE_MODE,
                                  "bank_adapter_sha256": _digest(Path(__file__).read_bytes() +
                                      Path(__file__).with_name("voice_bank.py").read_bytes())})
            validate_native_identity(self.identity)
        # Scratch session only; never register selected voices with the TV owner.
        self.session = self.adapter.VieNeuOnnxSession(voice=STOCK_VOICES["stock_mai_anh"],
                                                     benchmark_root=self.root)

    def validate_bank_job(self, job, identity):
        if identity != self.identity or type(self._bank_selection) is not LocalSelection:
            raise ValueError("VOICE_BANK_PRIVATE_SELECTION_REQUIRED")
        validate_native_identity(identity)
        if self._bank_selection.public != identity[PUBLIC_KEY]:
            raise ValueError("VOICE_BANK_PRIVATE_SELECTION_MISMATCH")
        req = request_for(job, identity)
        voice, descriptor = req["voice_id"], req["bank_profile"]
        # Revalidate the selected immutable bytes even on a decoded-profile
        # or generated-WAV cache hit. Never reuse by voice ID alone.
        payload = self._bank_selection.resolve(voice)
        key = (identity[PUBLIC_KEY]["selection_sha256"], voice,
               descriptor["profile_sha256"], descriptor["profile_bytes"])
        if key not in self._bank_profiles:
            self._bank_profiles[key] = decode_profile(payload)
        # SDK takes a plain dictionary; detach it from the private cache. The
        # decoded arrays are already read-only, so ordinary caller edits to
        # the returned mapping cannot change subsequent conditioning.
        return dict(self._bank_profiles[key])

    def _bank_stream(self, cue, profile):
        # Reuse the existing isolated session engine, but pass an explicit
        # per-call dict via the verified SDK API. Never modify session.voice,
        # SDK presets, TV profiles, or enroll/save a reference.
        produced = False
        for chunk in self.session._open().infer_stream(cue.text, voice=profile, **BANK_SAMPLING):
            if chunk is None:
                raise ValueError("VIENEU_EMPTY_AUDIO_CHUNK")
            produced = True
            yield chunk
        if not produced:
            raise ValueError("VIENEU_NO_AUDIO")

    def __call__(self, job):
        req = request_for(job, self.identity)
        profile = self.validate_bank_job(job, self.identity) if "bank_profile" in req else None
        if profile is None:
            self.session.voice = STOCK_VOICES[job["voice_id"]]
        key = cache_key(job, self.identity)
        # Production store reused only in a fresh temporary local directory.
        # Stock or exact locally selected conditioning only; no mastering.
        cue = self.revision.NarrationCue(1, 0, 180000, job["text"], key)
        with tempfile.TemporaryDirectory(prefix="scene-dub-voice-") as td:
            store = self.store.VoiceoverWavStore(Path(td))
            chunks = self.session.stream(cue) if profile is None else self._bank_stream(cue, profile)
            result, fresh = store.synthesize(cue, chunks)
            checked = store.read_verified(cue)
            if not fresh or checked is None or result.wav_sha256 != _digest(checked[1]):
                raise RuntimeError("VOICE_LOCAL_PRODUCER_RECEIPT_MISMATCH")
            return checked[1]

    def close(self):
        self._bank_profiles.clear()
        self.session.close()
