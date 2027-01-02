"""Opt-in local voice-bank custody, explicit preview conditioning and receipts."""
from __future__ import annotations
import ast
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
import json
import math
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import zipfile
from types import MappingProxyType

MANIFEST_SCHEMA = "SceneDubLocalVoiceBankManifest.v1"
SELECTION_SCHEMA = "SceneDubVoiceBankSelection.v1"
RHYTHM_SCHEMA = "SceneDubRhythmHint.v1"
PUBLIC_KEY = "voice_bank_selection"
BANK_RECEIPT_SCHEMA = "SceneDubVoiceReceipt.v3"
BANK_CACHE_SCHEMA = "SceneDubVoiceCache.v2"
BANK_NATIVE_MODE = "local_reference_conditioning_only"
BANK_IDENTITY_FIELDS = {PUBLIC_KEY, "bank_adapter_sha256", "bank_conditioning_mode"}
# Exact installed VieNeu 3.8.5 ONNX CPU model/codec contract. A different
# model must not consume the same reference codes by coincidence.
BANK_MODEL = "pnnbao-ump/VieNeu-TTS-v3-Turbo"
BANK_MODEL_REVISION = "61b85e3d937fbbacb387714180e8182823512523"
BANK_CODEC = "OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX"
BANK_CODEC_REVISION = "ceff0d0749bfb3fa2d61149794ec6feef0d1e1ae"
BANK_SDK_VERSION = "vieneu-sdk-3.8.5-int8-cpu"
BANK_SAMPLING = MappingProxyType(dict(temperature=.65, top_k=25, top_p=.95))
# SDK speaker_embedding_dim=192, n_vq=16, audio_vocab_size=1024.
BANK_EMBED_DIM = 192
BANK_N_VQ = 16
BANK_AUDIO_VOCAB = 1024
# ONNX prepare_reference caps at 8s; 48,000Hz / 3840 samples per
# codec frame = at most 100 enrolled frames. Byte bounds remain independent.
BANK_REF_MAX_FRAMES = 100
ID = re.compile(r"bank_[A-Za-z0-9_-]{1,48}\Z")
TOKEN = re.compile(r"[A-Za-z0-9_-]{1,96}\Z")
SHA = re.compile(r"[a-f0-9]{64}\Z")
REV = re.compile(r"[a-f0-9]{40}\Z")
MAX_PRIVATE_PROFILE = 4 * 1024 * 1024
MAX_MANIFEST = 131072
QA_EXACT = "PROVISIONAL_EXACT_ASR_NO_MUSIC_FLAG"
PUBLIC_FIELDS = {"candidate_id", "profile_sha256", "profile_bytes", "source_sha256", "reference_sha256",
                 "qa_receipt_sha256", "qa_status", "reference_headroom_status", "model_revision", "codec_revision", "rhythm_hint"}
PRIVATE_FIELDS = PUBLIC_FIELDS | {"profile_relative_path"}


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf8")


def digest(value):
    return sha256(value).hexdigest()


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _hash(value):
    return type(value) is str and SHA.fullmatch(value) is not None


def _revision(value):
    return type(value) is str and REV.fullmatch(value) is not None


def _token(value):
    return type(value) is str and TOKEN.fullmatch(value) is not None


def _decode(raw):
    def pairs(xs):
        out = {}
        for k, v in xs:
            require(k not in out, "VOICE_BANK_DUPLICATE_JSON_KEY")
            out[k] = v
        return out
    return json.loads(raw.decode("utf8"), object_pairs_hook=pairs)


def _hint(value):
    if value is None:
        return
    require(type(value) is dict and set(value) == {"schema", "mode", "source_audit_sha256", "control_receipt_sha256",
                 "pause_target_ms", "articulation_rate_milli_syllables_per_s", "claim"}, "VOICE_BANK_RHYTHM_FIELDS")
    require(value["schema"] == RHYTHM_SCHEMA and value["mode"] == "ADVISORY_ONLY"
            and value["claim"] == "MEASURED_PROXY_NOT_EMOTION"
            and _hash(value["source_audit_sha256"])
            and (value["control_receipt_sha256"] is None or _hash(value["control_receipt_sha256"]))
            and type(value["pause_target_ms"]) is list and len(value["pause_target_ms"]) <= 16
            and all(type(x) is int and 0 <= x <= 4000 for x in value["pause_target_ms"])
            and (value["articulation_rate_milli_syllables_per_s"] is None or
                 type(value["articulation_rate_milli_syllables_per_s"]) is int
                 and 0 < value["articulation_rate_milli_syllables_per_s"] <= 20000), "VOICE_BANK_RHYTHM_INVALID")


def _descriptor(row, *, private=False):
    require(type(row) is dict and set(row) == (PRIVATE_FIELDS if private else PUBLIC_FIELDS), "VOICE_BANK_DESCRIPTOR_FIELDS")
    require(_token(row["candidate_id"])
            and all(_hash(row[k]) for k in ("profile_sha256", "source_sha256", "reference_sha256", "qa_receipt_sha256"))
            and type(row["profile_bytes"]) is int and 0 < row["profile_bytes"] <= MAX_PRIVATE_PROFILE
            and row["qa_status"] in {QA_EXACT, "HOLD_ASR_OR_MUSIC_FLAG", "HOLD_REFERENCE"}
            and row["reference_headroom_status"] in {"NO_CLIP", "OLD_CLIPPED_DIAGNOSTIC", "UNKNOWN"}
            and _revision(row["model_revision"]) and _revision(row["codec_revision"]), "VOICE_BANK_DESCRIPTOR_INVALID")
    _hint(row["rhythm_hint"])
    if private:
        require(type(row["profile_relative_path"]) is str, "VOICE_BANK_PROFILE_PATH_INVALID")


def _non_reparse(path):
    try:
        st = path.lstat()
    except OSError as exc:
        raise ValueError("VOICE_BANK_PROFILE_MISSING") from exc
    require(not path.is_symlink() and not (getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)), "VOICE_BANK_REPARSE_PATH")


def _local_file(root, relative):
    require(type(relative) is str and "\\" not in relative and len(relative) <= 240, "VOICE_BANK_PROFILE_PATH_INVALID")
    p = PurePosixPath(relative)
    require(not p.is_absolute() and p.as_posix() == relative and len(p.parts) >= 2
            and all(part not in (".", "..") and re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", part) for part in p.parts)
            and p.suffix == ".npz", "VOICE_BANK_PROFILE_PATH_INVALID")
    base = Path(root).absolute()
    require(base.is_dir(), "VOICE_BANK_ROOT_REQUIRED")
    # Check each path component for symlink or Windows reparse point before resolving.
    _non_reparse(base)
    cur = base
    for part in p.parts:
        cur = cur / part
        _non_reparse(cur)
    require(cur.resolve(strict=True).is_relative_to(base.resolve(strict=True)) and cur.is_file(), "VOICE_BANK_PROFILE_PATH_INVALID")
    return cur


def _immutable_profile_bytes(root, row):
    path = _local_file(root, row["profile_relative_path"])
    with path.open("rb") as stream:
        payload = stream.read(MAX_PRIVATE_PROFILE + 1)
    require(len(payload) == row["profile_bytes"] and digest(payload) == row["profile_sha256"], "VOICE_BANK_PROFILE_HASH_MISMATCH")
    # No reopening. Return immutable bytes to caller; no path or payload in receipt.
    return payload


# API provenance prevents accidental construction outside select_local. It is
# not a security boundary against arbitrary code executing inside this process.
_SELECTION_FACTORY_PROOF = object()


@dataclass(frozen=True, slots=True, init=False)
class LocalSelection:
    _public_bytes: bytes
    _profile_bytes: MappingProxyType = field(repr=False)
    _factory_proof: object = field(repr=False, compare=False)

    def __init__(self, *_args, **_kwargs):
        raise ValueError("VOICE_BANK_SELECTION_FACTORY_REQUIRED")

    def _require_factory(self):
        require(getattr(self, "_factory_proof", None) is _SELECTION_FACTORY_PROOF,
                "VOICE_BANK_SELECTION_FACTORY_REQUIRED")

    @property
    def public(self):
        self._require_factory()
        require(type(self._public_bytes) is bytes, "VOICE_BANK_PUBLIC_INVALID")
        return _decode(self._public_bytes)

    def resolve(self, voice_id):
        profiles = self.public["profiles"]
        require(type(self._profile_bytes) is MappingProxyType and type(profiles) is dict
                and self._profile_bytes.keys() == profiles.keys(), "VOICE_BANK_PRIVATE_SELECTION_MISMATCH")
        require(type(voice_id) is str and voice_id in profiles, "VOICE_BANK_ID_NOT_SELECTED")
        data, row = self._profile_bytes[voice_id], profiles[voice_id]
        require(type(data) is bytes, "VOICE_BANK_PROFILE_BYTES_TYPE")
        require(type(row.get("profile_bytes")) is int and 0 < len(data) == row["profile_bytes"] <= MAX_PRIVATE_PROFILE,
                "VOICE_BANK_PROFILE_SIZE_MISMATCH")
        require(_hash(row.get("profile_sha256")) and digest(data) == row["profile_sha256"],
                "VOICE_BANK_PROFILE_HASH_MISMATCH")
        return data


def select_local(root, manifest_relative, expected_manifest_sha256, selected_voice_ids, identity):
    """Explicit private local selection. One manifest read; one verified read per selected profile."""
    require(_hash(expected_manifest_sha256), "VOICE_BANK_MANIFEST_PIN_REQUIRED")
    base = Path(root).absolute()
    require(type(manifest_relative) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,96}\.json", manifest_relative), "VOICE_BANK_MANIFEST_PATH_INVALID")
    _non_reparse(base)
    path = base / manifest_relative
    _non_reparse(path)
    require(path.is_file(), "VOICE_BANK_MANIFEST_PATH_INVALID")
    with path.open("rb") as stream:
        raw = stream.read(MAX_MANIFEST + 1)
    require(len(raw) <= MAX_MANIFEST and digest(raw) == expected_manifest_sha256, "VOICE_BANK_MANIFEST_HASH_MISMATCH")
    m = _decode(raw)
    require(type(m) is dict and set(m) == {"schema", "custody", "profiles"}
            and m["schema"] == MANIFEST_SCHEMA and m["custody"] == "PRIVATE_LOCAL_ONLY"
            and type(m["profiles"]) is dict and 0 < len(m["profiles"]) <= 100,
            "VOICE_BANK_MANIFEST_INVALID")
    require(type(selected_voice_ids) is list and 0 < len(selected_voice_ids) <= 16
            and all(type(k) is str and ID.fullmatch(k) and k in m["profiles"] for k in selected_voice_ids)
            and len(set(selected_voice_ids)) == len(selected_voice_ids),
            "VOICE_BANK_SELECTION_REQUIRED")
    require(type(identity) is dict and _revision(identity.get("model_revision"))
            and _revision(identity.get("codec_revision")), "VOICE_BANK_MODEL_IDENTITY_REQUIRED")
    public_profiles, snapshots = {}, {}
    for key in selected_voice_ids:
        row = m["profiles"][key]
        _descriptor(row, private=True)
        require(row["qa_status"] == QA_EXACT, "VOICE_BANK_QA_HOLD")
        require(row["reference_headroom_status"] == "NO_CLIP", "VOICE_BANK_HEADROOM_NOT_VETTED")
        require(row["model_revision"] == identity["model_revision"] and row["codec_revision"] == identity["codec_revision"], "VOICE_BANK_MODEL_MISMATCH")
        snapshots[key] = _immutable_profile_bytes(base, row)
        public_profiles[key] = {k: v for k, v in row.items() if k in PUBLIC_FIELDS}
    public = {"schema": SELECTION_SCHEMA, "scope": "LOCAL_PROVISIONAL_PREVIEW", "manifest_sha256": expected_manifest_sha256,
              "profiles": public_profiles, "identity_claim": "NONE", "emotion_claim": "NONE"}
    public["selection_sha256"] = digest(canonical(public))
    validate_public(public, identity)
    # Only this verified factory can construct the normal public API object.
    selection = object.__new__(LocalSelection)
    object.__setattr__(selection, "_public_bytes", canonical(public))
    object.__setattr__(selection, "_profile_bytes", MappingProxyType(dict(snapshots)))
    object.__setattr__(selection, "_factory_proof", _SELECTION_FACTORY_PROOF)
    return selection


def validate_public(public, identity):
    require(type(public) is dict and set(public) == {"schema", "scope", "manifest_sha256", "profiles", "identity_claim", "emotion_claim", "selection_sha256"}, "VOICE_BANK_PUBLIC_FIELDS")
    require(public["schema"] == SELECTION_SCHEMA and public["scope"] == "LOCAL_PROVISIONAL_PREVIEW"
            and public["identity_claim"] == "NONE" and public["emotion_claim"] == "NONE"
            and _hash(public["manifest_sha256"]) and _hash(public["selection_sha256"])
            and digest(canonical({k:v for k,v in public.items() if k != "selection_sha256"})) == public["selection_sha256"]
            and type(public["profiles"]) is dict and 0 < len(public["profiles"]) <= 16,
            "VOICE_BANK_PUBLIC_INVALID")
    for key, row in public["profiles"].items():
        require(type(key) is str and ID.fullmatch(key), "VOICE_BANK_ID_INVALID")
        _descriptor(row)
        require(row["qa_status"] == QA_EXACT and row["reference_headroom_status"] == "NO_CLIP", "VOICE_BANK_QA_HOLD")
        require(row["model_revision"] == identity.get("model_revision") and row["codec_revision"] == identity.get("codec_revision"), "VOICE_BANK_MODEL_MISMATCH")
    return public


def validate_optin_identity(identity):
    """Validate the shared identity for every job in a bank-enabled preview."""
    # Bank receipts are shareable evidence only; reject unknown identity fields that could carry local paths/data.
    safe_fields = {"model", "version", "model_revision", "codec_repo", "codec_revision", "stock_presets_sha256",
                   "producer_sha256", "wav_store_sha256", "delivery_mode", "bank_adapter_sha256", "bank_conditioning_mode", PUBLIC_KEY}
    require(type(identity) is dict and set(identity) <= safe_fields, "VOICE_BANK_IDENTITY_PRIVATE_FIELD")
    for key, val in identity.items():
        if key == PUBLIC_KEY:
            continue
        if key.endswith("_sha256"):
            require(_hash(val), "VOICE_BANK_IDENTITY_HASH_INVALID")
        elif key.endswith("_revision"):
            require(_revision(val), "VOICE_BANK_MODEL_IDENTITY_REQUIRED")
        else:
            # Repo identifiers are owner/name or safe token, never absolute locations or URLs.
            require(type(val) is str and re.fullmatch(r"[A-Za-z0-9_.-]{1,96}(?:/[A-Za-z0-9_.-]{1,96})?", val),
                    "VOICE_BANK_IDENTITY_PRIVATE_FIELD")
    return validate_public(identity.get(PUBLIC_KEY), identity)


def public_request(job, identity):
    selection = validate_optin_identity(identity)
    voice = job.get("voice_id")
    require(type(voice) is str and ID.fullmatch(voice), "VOICE_BANK_ID_INVALID")
    require(voice in selection["profiles"], "VOICE_BANK_ID_NOT_SELECTED")
    delivery = job.get("delivery", "reference_conditioning_only")
    # Advisory rhythm metadata can be carried exactly; never accept a claim of applied expressive/pause work.
    require(delivery == "reference_conditioning_only", "VOICE_BANK_DELIVERY_NOT_IMPLEMENTED")
    # A bank request is shareable receipt metadata, not a mutable alias of
    # the caller's active producer identity or selection descriptor.
    return {"text": job["text"], "voice_id": voice,
            "bank_profile": _decode(canonical(selection["profiles"][voice])),
            "delivery": delivery, "identity": _decode(canonical(identity))}


def validate_native_identity(identity):
    validate_optin_identity(identity)
    require(identity.get("bank_conditioning_mode") == BANK_NATIVE_MODE,
            "VOICE_BANK_NATIVE_OPTIN_REQUIRED")
    require((identity.get("model"), identity.get("version"), identity.get("model_revision"),
             identity.get("codec_repo"), identity.get("codec_revision")) ==
            (BANK_MODEL, BANK_SDK_VERSION, BANK_MODEL_REVISION, BANK_CODEC, BANK_CODEC_REVISION)
            and all(_hash(identity.get(k)) for k in ("bank_adapter_sha256", "stock_presets_sha256",
                                                     "producer_sha256", "wav_store_sha256")),
            "VOICE_BANK_NATIVE_IDENTITY_MISMATCH")


def _profile_archive(payload):
    """Bound the archive before any optional numpy parsing/allocation."""
    require(type(payload) is bytes and 0 < len(payload) <= MAX_PRIVATE_PROFILE,
            "VOICE_BANK_PROFILE_ARCHIVE_SIZE")
    try:
        with zipfile.ZipFile(BytesIO(payload)) as archive:
            members = archive.infolist()
            require(len(members) == 2 and {m.filename for m in members} == {"speaker_emb.npy", "codes.npy"}
                    and all(not m.is_dir() and not (m.flag_bits & 1) and m.file_size > 0
                            for m in members), "VOICE_BANK_PROFILE_ARCHIVE_FIELDS")
            require(sum(m.file_size for m in members) <= MAX_PRIVATE_PROFILE,
                    "VOICE_BANK_PROFILE_ARCHIVE_SIZE")
            return {m.filename: archive.read(m) for m in members}
    except (OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:
        raise ValueError("VOICE_BANK_PROFILE_ARCHIVE_INVALID") from exc


def validate_profile(payload):
    """Validate bounded NPY headers and values without importing the SDK."""
    for name, raw in _profile_archive(payload).items():
        require(raw[:6] == b"\x93NUMPY" and len(raw) >= 10, "VOICE_BANK_PROFILE_NPY_INVALID")
        version = tuple(raw[6:8])
        require(version in ((1, 0), (2, 0)), "VOICE_BANK_PROFILE_NPY_VERSION")
        width = 2 if version == (1, 0) else 4
        size = int.from_bytes(raw[8:8 + width], "little")
        offset = 8 + width + size
        require(0 < size <= 10000 and offset < len(raw), "VOICE_BANK_PROFILE_NPY_SIZE")
        try:
            header = ast.literal_eval(raw[8 + width:offset].decode("latin1"))
        except (SyntaxError, ValueError, TypeError, RecursionError) as exc:
            raise ValueError("VOICE_BANK_PROFILE_NPY_HEADER") from exc
        require(type(header) is dict and set(header) == {"shape", "fortran_order", "descr"}
                and type(header["fortran_order"]) is bool and type(header["shape"]) is tuple
                and all(type(n) is int for n in header["shape"])
                and type(header["descr"]) is str, "VOICE_BANK_PROFILE_NPY_HEADER")
        shape = header["shape"]
        dtype = re.fullmatch(r"([<>=|])([fiu])([1248])", header["descr"])
        require(dtype is not None, "VOICE_BANK_PROFILE_NPY_DTYPE")
        endian, kind, item = dtype.groups(); item = int(item)
        require(endian != "|" or item == 1, "VOICE_BANK_PROFILE_NPY_DTYPE")
        if name == "speaker_emb.npy":
            require(shape in ((BANK_EMBED_DIM,), (1, BANK_EMBED_DIM))
                    and kind == "f" and item in (4, 8), "VOICE_BANK_PROFILE_EMBED_SHAPE_DTYPE")
        else:
            require(len(shape) == 2 and 0 < shape[0] <= BANK_REF_MAX_FRAMES and shape[1] == BANK_N_VQ
                    and kind in "iu", "VOICE_BANK_PROFILE_CODES_SHAPE_DTYPE")
        require(math.prod(shape) * item == len(raw) - offset, "VOICE_BANK_PROFILE_NPY_SIZE")
        code = {"f": {4: "f", 8: "d"}, "i": {1: "b", 2: "h", 4: "i", 8: "q"},
                "u": {1: "B", 2: "H", 4: "I", 8: "Q"}}[kind][item]
        prefix = endian if endian != "|" else "="
        values = [v for v, in struct.iter_unpack(prefix + code, raw[offset:])]
        if name == "speaker_emb.npy":
            require(all(math.isfinite(v) and abs(v) <= 3.4028234663852886e38 for v in values)
                    and any(v != 0 for v in values), "VOICE_BANK_PROFILE_EMBED_INVALID")
        else:
            require(all(0 <= v < BANK_AUDIO_VOCAB for v in values), "VOICE_BANK_PROFILE_CODES_RANGE")


@dataclass(frozen=True, slots=True)
class _DecodedProfileSnapshot:
    """Cache only immutable canonical bytes and fixed shape/dtype metadata."""
    speaker_bytes: bytes = field(repr=False)
    codes_bytes: bytes = field(repr=False)
    codes_shape: tuple[int, int]

    def materialize(self):
        import numpy as np
        # A read-only ndarray still permits ordinary shape/dtype assignment.
        # Each retrieval gets separate array/base metadata backed by immutable
        # bytes. The canonical dtypes and speaker shape are class invariants.
        return {"speaker_emb": np.frombuffer(self.speaker_bytes, dtype=np.float32).reshape(BANK_EMBED_DIM),
                "codes": np.frombuffer(self.codes_bytes, dtype=np.int64).reshape(self.codes_shape)}


def decode_profile_snapshot(payload):
    """Decode only pinned private bytes into an immutable cache snapshot."""
    validate_profile(payload)
    import numpy as np
    try:
        with np.load(BytesIO(payload), allow_pickle=False, max_header_size=10000) as values:
            emb = np.asarray(values["speaker_emb"], dtype=np.float32).reshape(BANK_EMBED_DIM)
            codes = np.asarray(values["codes"], dtype=np.int64)
        require(np.isfinite(emb).all() and np.any(emb != 0), "VOICE_BANK_PROFILE_EMBED_INVALID")
        # No ndarray (owning or view) is retained in the decoded cache.
        return _DecodedProfileSnapshot(emb.tobytes(order="C"), codes.tobytes(order="C"), tuple(codes.shape))
    except (OSError, EOFError, TypeError, OverflowError, KeyError, zipfile.BadZipFile) as exc:
        raise ValueError("VOICE_BANK_PROFILE_NPY_INVALID") from exc


def decode_profile(payload):
    """Decode a pinned synthetic or private profile to fresh read-only arrays."""
    return decode_profile_snapshot(payload).materialize()
