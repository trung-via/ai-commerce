"""V2 generation intent and asynchronous provider observations, separate from V1.

The async contract describes jobs that finish later; methods make one bounded
local interaction and never poll, retry, or start a background worker.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Protocol

from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
from .base import Cost
from .files import SUPPORTED_MIME_KINDS

DIGEST = re.compile(r"[0-9a-f]{64}")
STATES = {"SUBMITTED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN"}
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED"}


def _text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 1024:
        raise ValueError(f"Invalid {name}")


def _digest(value: str, name: str) -> None:
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise ValueError(f"Invalid {name}")


@dataclass(frozen=True)
class GenerationJobRequest:
    provider: str
    model: str
    source_ref: str
    source_sha256: str
    mime_type: str = "image/png"
    prompt_sha256: str | None = None
    prompt_version: str | None = None
    rights_status: str = "UNKNOWN"
    rights_ref: str | None = None
    job_version: int = field(default=2, init=False)

    def __post_init__(self) -> None:
        for name in ("provider", "model", "source_ref"):
            _text(getattr(self, name), name)
        _digest(self.source_sha256, "source_sha256")
        if self.mime_type not in SUPPORTED_MIME_KINDS:
            raise ValueError("Unsupported output MIME")
        if self.prompt_sha256 is not None:
            _digest(self.prompt_sha256, "prompt_sha256")
        if self.prompt_version is not None:
            _text(self.prompt_version, "prompt_version")
            if self.prompt_sha256 is None:
                raise ValueError("Prompt version requires a prompt digest")
        if self.rights_status not in {"UNKNOWN", "GRANTED", "RESTRICTED", "NOT_APPLICABLE"}:
            raise ValueError("Invalid rights status")
        if self.rights_ref is not None:
            _text(self.rights_ref, "rights_ref")
        if self.rights_status == "GRANTED" and self.rights_ref is None:
            raise ValueError("GRANTED requires rights evidence; a generation label grants no rights")

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def digest(self) -> str:
        return sha256_bytes(canonical_bytes(self.to_dict()))

    @classmethod
    def from_dict(cls, record: dict) -> GenerationJobRequest:
        if (not isinstance(record, dict) or set(record) != set(cls.__dataclass_fields__)
                or type(record["job_version"]) is not int or record["job_version"] != 2):
            raise ValueError("Invalid generation request fields/version")
        return cls(**{k: v for k, v in record.items() if k != "job_version"})


@dataclass(frozen=True)
class GenerationEvent:
    event_id: str
    external_request_id: str
    request_digest: str
    sequence: int
    state: str
    side_effects: str = "UNKNOWN"
    cost: Cost = field(default_factory=Cost)
    output_sha256: str | None = None
    output_kind: str = "UNKNOWN"

    def __post_init__(self) -> None:
        _text(self.event_id, "event_id")
        _text(self.external_request_id, "external_request_id")
        _digest(self.request_digest, "request_digest")
        if type(self.sequence) is not int or self.sequence < 0 or self.state not in STATES:
            raise ValueError("Invalid provider state/sequence")
        if self.side_effects not in {"NONE", "UNKNOWN", "CONFIRMED"} or not isinstance(self.cost, Cost):
            raise ValueError("Invalid side-effect/cost certainty")
        if self.output_kind not in {"UNKNOWN", "SYNTHETIC_FIXTURE", "MODEL_GENERATED", "DERIVED_RENDER"}:
            raise ValueError("Invalid output provenance")
        if self.output_sha256 is not None:
            _digest(self.output_sha256, "output_sha256")
        if self.output_kind != "UNKNOWN" and (self.output_sha256 is None or self.state != "SUCCEEDED"
                                               or self.side_effects != "CONFIRMED"):
            raise ValueError("Proven output requires observed success, effects and output hash")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, record: dict) -> GenerationEvent:
        if not isinstance(record, dict) or set(record) != set(cls.__dataclass_fields__):
            raise ValueError("Invalid provider event fields")
        if not isinstance(record["cost"], dict) or set(record["cost"]) != {"status", "amount"}:
            raise ValueError("Invalid event cost")
        return cls(**{**record, "cost": Cost(**record["cost"])})


@dataclass(frozen=True)
class GenerationProviderCapabilities:
    name: str
    model: str
    synthetic_fixture: bool = False
    network_required: bool = False
    external_spend_possible: bool = False


@dataclass(frozen=True)
class GenerationFile:
    path: Path
    mime_type: str
    sha256: str
    external_request_id: str


class AsyncGenerationProvider(Protocol):
    @property
    def capabilities(self) -> GenerationProviderCapabilities: ...

    def submit(self, request: GenerationJobRequest, *, client_token: str) -> GenerationEvent: ...

    def observe(self, external_request_id: str) -> tuple[GenerationEvent, ...]: ...

    def fetch(self, external_request_id: str) -> GenerationFile: ...

    def reconcile(self, request: GenerationJobRequest, *, client_token: str,
                  external_request_id: str | None) -> tuple[GenerationEvent, ...]: ...


A04_CREATIVE_CONSUMER_ID = "ai_commerce.media.generation:accept_creative_production_package"
A04_HANDOFF_RECEIPT_SCHEMA = "A04CreativeHandoffReceipt.v1"
_SOURCE_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_PACKAGE_ID = re.compile(r"package:[0-9a-f]{64}")
_SELECTION_ID = re.compile(r"selection:[0-9a-f]{64}")
_CONCEPT_ID = re.compile(r"concept:[0-9a-f]{64}")
_RECEIPT_ID = re.compile(r"a04handoff-[0-9a-f]{64}")
_AUDIO_MODES = frozenset({"SILENCE", "AMBIENT_ONLY", "SPOKEN", "MUSIC_ONLY", "MUSIC_AND_SPOKEN"})
_MAX_A03_RECORD_BYTES = 4 * 1024 * 1024
_REPARSE_ATTR = 0x400


def _strict_text(value: object, name: str) -> None:
    if (type(value) is not str or not 0 < len(value) <= 1024
            or value != value.strip() or any(ord(c) < 32 for c in value)):
        raise ValueError(f"Invalid {name}")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError(f"Invalid {name}") from None


def _strict_digest(value: object, name: str) -> None:
    if type(value) is not str or not DIGEST.fullmatch(value):
        raise ValueError(f"Invalid {name}")


def _strict_int(value: object, name: str, *, minimum: int = 1) -> None:
    if type(value) is not int or value < minimum:
        raise ValueError(f"Invalid {name}")


def _check_not_link(path: Path) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR):
        raise ValueError("A04_UNSAFE_LINK_PATH")


def _safe_local_path(value: str | Path, name: str) -> Path:
    if not isinstance(value, (str, Path)):
        raise ValueError(f"Invalid {name}")
    text = str(value)
    if not text or any(ord(c) < 32 for c in text):
        raise ValueError(f"Invalid {name}")
    raw_path = Path(text)
    if ".." in raw_path.parts:
        raise ValueError(f"Unsafe traversal in {name}")
    abs_path = Path(os.path.abspath(raw_path))
    for ancestor in (*reversed(abs_path.parents), abs_path):
        _check_not_link(ancestor)
    return abs_path


def _read_exact_file(path: Path, *, limit: int = _MAX_A03_RECORD_BYTES) -> bytes:
    _check_not_link(path)
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("A04_REGULAR_FILE_REQUIRED")
    if info.st_size > limit:
        raise ValueError("A04_FILE_TOO_LARGE")
    data = path.read_bytes()
    if len(data) > limit:
        raise ValueError("A04_FILE_TOO_LARGE")
    return data


def _write_immutable_receipt(path: Path, content: bytes) -> None:
    safe = _safe_local_path(path, "receipt_path")
    safe.parent.mkdir(parents=True, exist_ok=True)
    _check_not_link(safe.parent)
    try:
        with safe.open("xb") as target:
            written = target.write(content)
            if written != len(content):
                raise OSError("Short write on A04 receipt")
    except FileExistsError:
        if _read_exact_file(safe, limit=131072) != content:
            raise ValueError("A04_RECEIPT_CONFLICT") from None
    if _read_exact_file(safe, limit=131072) != content:
        raise ValueError("A04_RECEIPT_BYTES_MISMATCH")


def _receipt_identity(body: dict) -> str:
    payload = {k: v for k, v in body.items() if k != "receipt_id"}
    return "a04handoff-" + sha256_bytes(canonical_bytes(payload))


@dataclass(frozen=True, kw_only=True)
class A04CreativeHandoffReceipt:
    """Native A04 source-only receipt for a verified A03 production package.

    This proves SOURCE_HANDOFF_VERIFIED only. It NEVER asserts video creation,
    model execution, rights grant, creative QA approval, or PULSE execution.
    """

    receipt_id: str
    consumer_id: str
    journey_id: str
    cycle_id: str
    job_id: str
    attempt: int
    actor_ref: str
    job_actor_ref: str
    source_sha: str
    a03_result_ref: str
    a03_result_digest: str
    package_id: str
    revision: int
    parent_package_digest: str | None
    package_ref: str
    package_digest: str
    brief_id: str
    source_brief_digest: str
    selection_id: str
    concept_id: str
    concept_revision: int
    concept_digest: str
    cycle_job_digest: str
    cycle_result_digest: str
    reasoning_receipt_digest: str | None
    audio_mode: str
    scene_count: int
    media_target_count: int
    rights_status: str = "UNKNOWN"
    status: str = "SOURCE_HANDOFF_VERIFIED"
    media_execution: str = "NOT_ATTEMPTED"
    factual_status: str = "UNVERIFIED"
    semantic_approval: str = "NOT_ATTEMPTED"
    qa_status: str = "UNVERIFIED"
    pulse_execution: str = "NOT_ATTEMPTED"
    schema_version: str = A04_HANDOFF_RECEIPT_SCHEMA

    def __post_init__(self) -> None:
        if self.schema_version != A04_HANDOFF_RECEIPT_SCHEMA:
            raise ValueError("Invalid A04 handoff receipt schema")
        if self.consumer_id != A04_CREATIVE_CONSUMER_ID:
            raise ValueError("Invalid A04 handoff consumer_id")
        if self.status != "SOURCE_HANDOFF_VERIFIED":
            raise ValueError("A04 source-only handoff status must be SOURCE_HANDOFF_VERIFIED")
        if self.media_execution != "NOT_ATTEMPTED":
            raise ValueError("A04 source-only handoff must keep media_execution=NOT_ATTEMPTED")
        if self.factual_status != "UNVERIFIED":
            raise ValueError("A04 source-only handoff cannot promote factual_status")
        if self.semantic_approval != "NOT_ATTEMPTED":
            raise ValueError("A04 source-only handoff cannot perform semantic approval")
        if self.qa_status != "UNVERIFIED":
            raise ValueError("A04 source-only handoff cannot assert QA pass")
        if self.pulse_execution != "NOT_ATTEMPTED":
            raise ValueError("A04 source-only handoff cannot assert PULSE execution")
        if self.rights_status not in ("UNKNOWN", "EVIDENCE_BOUND"):
            raise ValueError("A04 source-only handoff cannot grant rights")
        for name in ("journey_id", "cycle_id", "job_id", "actor_ref", "job_actor_ref",
                     "a03_result_ref", "package_ref", "brief_id"):
            _strict_text(getattr(self, name), name)
        if type(self.source_sha) is not str or not _SOURCE_SHA.fullmatch(self.source_sha):
            raise ValueError("Invalid source_sha")
        if type(self.package_id) is not str or not _PACKAGE_ID.fullmatch(self.package_id):
            raise ValueError("Invalid package_id")
        if type(self.selection_id) is not str or not _SELECTION_ID.fullmatch(self.selection_id):
            raise ValueError("Invalid selection_id")
        if type(self.concept_id) is not str or not _CONCEPT_ID.fullmatch(self.concept_id):
            raise ValueError("Invalid concept_id")
        if type(self.audio_mode) is not str or self.audio_mode not in _AUDIO_MODES:
            raise ValueError("Invalid audio_mode")
        _strict_int(self.attempt, "attempt", minimum=1)
        _strict_int(self.revision, "revision", minimum=1)
        _strict_int(self.concept_revision, "concept_revision", minimum=1)
        _strict_int(self.scene_count, "scene_count", minimum=1)
        _strict_int(self.media_target_count, "media_target_count", minimum=1)
        for name in ("a03_result_digest", "package_digest", "source_brief_digest",
                     "concept_digest", "cycle_job_digest", "cycle_result_digest"):
            _strict_digest(getattr(self, name), name)
        if self.revision == 1:
            if self.parent_package_digest is not None:
                raise ValueError("Initial package revision cannot carry parent_package_digest")
        else:
            _strict_digest(self.parent_package_digest, "parent_package_digest")
        if self.reasoning_receipt_digest is not None:
            _strict_digest(self.reasoning_receipt_digest, "reasoning_receipt_digest")
        expected_id = _receipt_identity(self.to_dict())
        if type(self.receipt_id) is not str or not _RECEIPT_ID.fullmatch(self.receipt_id) or self.receipt_id != expected_id:
            raise ValueError("A04 handoff receipt_id digest mismatch")

    @classmethod
    def create(cls, **kwargs) -> A04CreativeHandoffReceipt:
        if "receipt_id" in kwargs:
            raise ValueError("receipt_id is derived deterministically")
        body = {
            "consumer_id": A04_CREATIVE_CONSUMER_ID,
            "rights_status": "UNKNOWN",
            "status": "SOURCE_HANDOFF_VERIFIED",
            "media_execution": "NOT_ATTEMPTED",
            "factual_status": "UNVERIFIED",
            "semantic_approval": "NOT_ATTEMPTED",
            "qa_status": "UNVERIFIED",
            "pulse_execution": "NOT_ATTEMPTED",
            "schema_version": A04_HANDOFF_RECEIPT_SCHEMA,
            **kwargs,
        }
        body["receipt_id"] = _receipt_identity(body)
        return cls(**body)

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @property
    def digest(self) -> str:
        return sha256_bytes(canonical_bytes(self.to_dict()))

    @classmethod
    def from_dict(cls, record: object) -> A04CreativeHandoffReceipt:
        names = {f.name for f in fields(cls)}
        if type(record) is not dict or set(record) != names:
            raise ValueError("Invalid A04 handoff receipt fields")
        return cls(**record)


def a04_handoff_receipt_path(receipt_dir: str | Path, receipt_id: str) -> Path:
    if type(receipt_id) is not str or not _RECEIPT_ID.fullmatch(receipt_id):
        raise ValueError("Invalid A04 handoff receipt_id")
    return _safe_local_path(receipt_dir, "receipt_dir") / f"{receipt_id}.json"


def load_a04_handoff_receipt(path: str | Path) -> A04CreativeHandoffReceipt:
    from ai_commerce.creative._validation import read_json

    safe = _safe_local_path(path, "receipt_path")
    raw = _read_exact_file(safe, limit=131072)
    parsed = read_json(raw.decode("utf-8"))
    receipt = A04CreativeHandoffReceipt.from_dict(parsed)
    if raw != canonical_bytes(receipt.to_dict()):
        raise ValueError("A04_RECEIPT_BYTES_MISMATCH")
    if safe.name != f"{receipt.receipt_id}.json":
        raise ValueError("A04_RECEIPT_FILENAME_MISMATCH")
    return receipt


def accept_creative_production_package(
    *,
    creative_store_root: str | Path,
    package_id: str,
    revision: int,
    expected_package_digest: str,
    a03_result_ref: str | Path,
    expected_result_digest: str,
    source_sha: str,
    journey_id: str,
    cycle_id: str,
    job_id: str,
    attempt: int,
    actor_ref: str,
    receipt_dir: str | Path | None = None,
) -> A04CreativeHandoffReceipt:
    """Strict A03 -> A04 source-only intake on a persisted production package.

    Reads exact raw bytes, digest index, saved A03CreativeProductionResult.v1,
    R2 cycle provenance, selected concept/brief lineage and immutable parent
    chain. Returns a native SOURCE_HANDOFF_VERIFIED receipt with
    media_execution=NOT_ATTEMPTED. Never manufactures GenerationJobRequest,
    media assets, rights grants, QA passes, or PULSE execution.
    """
    from ai_commerce.creative._validation import read_json
    from ai_commerce.creative.briefs import brief_digest, intake_brief
    from ai_commerce.creative.models import ConceptRecord, ConceptSelection
    from ai_commerce.creative.sidecars import CreativeSidecarStore
    from ai_commerce.creative.v2 import A03CreativeProductionResult

    if type(package_id) is not str or not _PACKAGE_ID.fullmatch(package_id):
        raise ValueError("A04_INVALID_PACKAGE_ID")
    _strict_int(revision, "revision", minimum=1)
    _strict_digest(expected_package_digest, "expected_package_digest")
    _strict_digest(expected_result_digest, "expected_result_digest")
    if type(source_sha) is not str or not _SOURCE_SHA.fullmatch(source_sha):
        raise ValueError("A04_INVALID_SOURCE_SHA")
    for name, value in (("journey_id", journey_id), ("cycle_id", cycle_id),
                        ("job_id", job_id), ("actor_ref", actor_ref)):
        _strict_text(value, name)
    _strict_int(attempt, "attempt", minimum=1)

    store_root = _safe_local_path(creative_store_root, "creative_store_root")
    result_path = _safe_local_path(a03_result_ref, "a03_result_ref")
    sidecars = CreativeSidecarStore(store_root)

    expected_result_path = _safe_local_path(sidecars.production_result_path(expected_result_digest), "expected_result_path")
    if result_path != expected_result_path:
        raise ValueError("A04_RESULT_PATH_MISMATCH")

    raw_result = _read_exact_file(result_path)
    if sha256_bytes(raw_result) != expected_result_digest:
        raise ValueError("A04_RESULT_DIGEST_MISMATCH")
    parsed_result = A03CreativeProductionResult.from_dict(read_json(raw_result.decode("utf-8")))
    if raw_result != canonical_bytes(parsed_result.to_dict()) or parsed_result.digest != expected_result_digest:
        raise ValueError("A04_RESULT_BYTES_MISMATCH")

    origin, pkg, handoff = sidecars.verify_production_package_lineage(
        package_id, revision, origin_result_digest=expected_result_digest,
    )
    if origin != parsed_result:
        raise ValueError("A04_RESULT_LINEAGE_MISMATCH")
    if (origin.status != "CREATIVE_COMPLETE" or origin.failure is not None
            or origin.job.purpose != "PRODUCTION" or origin.stage is None
            or origin.stage.status != "CREATIVE_COMPLETE" or origin.package is None):
        raise ValueError("A04_REJECTED_NON_PRODUCTION_RESULT")
    if (origin.job.journey_id != journey_id or origin.job.cycle_id != cycle_id
            or origin.job.job_id != job_id or origin.job.attempt != attempt):
        raise ValueError("A04_JOB_CONTEXT_MISMATCH")

    for checked in (origin.package, pkg):
        exec_obs = checked.execution
        if (checked.observation.mode != "MODEL" or checked.observation.model == "UNKNOWN"
                or checked.configuration is None or exec_obs is None
                or exec_obs.kind != "AUTHENTICATED_CLI_PROBE"
                or exec_obs.effect != "PROCESS_INVOKED"
                or exec_obs.authorization_ref != origin.authorization.authorization_ref
                or (exec_obs.observed_model, exec_obs.observed_effort)
                != (checked.configuration.model, checked.configuration.effort)
                or checked.lineage.cycle_status != "CREATIVE_COMPLETE"):
            raise ValueError("A04_UNVERIFIED_MODEL_PROVENANCE")

    cycle = sidecars.load_cycle_by_digest(pkg.lineage.cycle_job_digest, pkg.lineage.cycle_result_digest)
    if cycle.status != "CREATIVE_COMPLETE" or cycle.job.seed.purpose != "PRODUCTION":
        raise ValueError("A04_UNVERIFIED_CYCLE_PROVENANCE")
    for step in cycle.steps:
        step_exec = step.reasoning.execution
        if (step.status != "CREATIVE_COMPLETE" or step.reasoning.observation.mode != "MODEL"
                or step.reasoning.observation.model == "UNKNOWN"
                or step_exec is None or step_exec.kind != "AUTHENTICATED_CLI_PROBE"
                or step_exec.effect != "PROCESS_INVOKED"):
            raise ValueError("A04_UNVERIFIED_CYCLE_STEP_PROVENANCE")

    package_path = _safe_local_path(sidecars.production_package_path(package_id, revision), "package_path")
    raw_pkg = _read_exact_file(package_path)
    if (sha256_bytes(raw_pkg) != expected_package_digest
            or expected_package_digest != pkg.digest
            or raw_pkg != canonical_bytes(pkg.to_dict())):
        raise ValueError("A04_PACKAGE_BYTES_MISMATCH")

    index_path = _safe_local_path(sidecars.production_package_digest_path(expected_package_digest), "index_path")
    expected_index = canonical_bytes({
        "package_id": pkg.package_id, "revision": pkg.revision, "package_digest": pkg.digest,
    })
    if _read_exact_file(index_path, limit=4096) != expected_index:
        raise ValueError("A04_PACKAGE_INDEX_MISMATCH")

    brief = intake_brief(handoff["brief"])
    if brief["brief_id"] != pkg.brief_id or brief_digest(brief) != pkg.source_brief_digest:
        raise ValueError("A04_BRIEF_LINEAGE_MISMATCH")
    raw_selection = handoff["selection"]
    if type(raw_selection) is not dict or "selection_id" not in raw_selection:
        raise ValueError("A04_CONCEPT_LINEAGE_MISMATCH")
    selection = ConceptSelection.from_dict({k: v for k, v in raw_selection.items() if k != "selection_id"})
    if raw_selection["selection_id"] != selection.selection_id:
        raise ValueError("A04_CONCEPT_LINEAGE_MISMATCH")
    concept = ConceptRecord.from_dict(handoff["concept"])
    if (selection != pkg.selected_concept or concept.digest != selection.concept_digest
            or concept.concept_id != selection.concept_id or concept.revision != selection.revision):
        raise ValueError("A04_CONCEPT_LINEAGE_MISMATCH")

    expected_actor = f"{pkg.edit_actor.kind}:{pkg.edit_actor.ref}"
    if actor_ref != expected_actor:
        raise ValueError("A04_ACTOR_MISMATCH")
    if (pkg.factual_status != "UNVERIFIED" or pkg.rights_status not in ("UNKNOWN", "EVIDENCE_BOUND")
            or any(t.generation_status != "NOT_GENERATED" for t in pkg.spec.media_targets)
            or any(q.verification_status != "UNVERIFIED" for q in pkg.spec.qa_expectations)):
        raise ValueError("A04_PREMATURE_CLAIM_REJECTED")

    receipt = A04CreativeHandoffReceipt.create(
        journey_id=journey_id,
        cycle_id=cycle_id,
        job_id=job_id,
        attempt=attempt,
        actor_ref=expected_actor,
        job_actor_ref=origin.job.provenance.actor_ref,
        source_sha=source_sha,
        a03_result_ref=str(result_path),
        a03_result_digest=origin.digest,
        package_id=pkg.package_id,
        revision=pkg.revision,
        parent_package_digest=pkg.parent.digest if pkg.parent is not None else None,
        package_ref=str(package_path),
        package_digest=pkg.digest,
        brief_id=pkg.brief_id,
        source_brief_digest=pkg.source_brief_digest,
        selection_id=selection.selection_id,
        concept_id=concept.concept_id,
        concept_revision=concept.revision,
        concept_digest=concept.digest,
        cycle_job_digest=pkg.lineage.cycle_job_digest,
        cycle_result_digest=pkg.lineage.cycle_result_digest,
        reasoning_receipt_digest=pkg.reasoning_receipt_digest,
        audio_mode=pkg.spec.audio.mode,
        scene_count=len(pkg.spec.scenes),
        media_target_count=len(pkg.spec.media_targets),
        rights_status=pkg.rights_status,
    )
    if receipt_dir is not None:
        dest = a04_handoff_receipt_path(receipt_dir, receipt.receipt_id)
        _write_immutable_receipt(dest, canonical_bytes(receipt.to_dict()))
        if load_a04_handoff_receipt(dest) != receipt:
            raise ValueError("A04_RECEIPT_PERSIST_MISMATCH")
    return receipt

# Separate Brain aggregate source consumer. The legacy CLI consumer above
# retains its authenticated process/model requirements; these receipts cannot
# substitute for, or be accepted as, A04CreativeHandoffReceipt.v1.
A04_BRAIN_AGGREGATE_CONSUMER_ID = "ai_commerce.media.generation:accept_a03_brain_production_package"
A04_BRAIN_HANDOFF_RECEIPT_SCHEMA = "A04BrainAggregateHandoffReceipt.v1"
_BRAIN_RECEIPT_ID = re.compile(r"a04brain-[0-9a-f]{64}")


def _brain_receipt_identity(record: dict) -> str:
    return "a04brain-" + sha256_bytes(canonical_bytes({
        k: v for k, v in record.items() if k != "receipt_id"
    }))


@dataclass(frozen=True, kw_only=True)
class A04BrainAggregateHandoffReceipt:
    """Verified source handoff, not model, media, QA or external authority."""

    receipt_id: str
    request_sha256: str
    intake_receipt_sha256: str
    reservation_id: str
    correlation_id: str
    brief_id: str
    brief_sha256: str
    observation_sha256: str
    response_sha256: str
    r2_sha256: str
    logical_r2_sha256: str
    r3_sha256: str
    logical_r3_sha256: str
    package_sha256: str
    selected_index: int
    concept_id: str
    concept_revision: int
    concept_digest: str
    scene_count: int
    media_target_count: int
    selection_provenance: str | None
    consumer_id: str = A04_BRAIN_AGGREGATE_CONSUMER_ID
    provenance_mode: str = "BRAIN_WITNESSED"
    model: str = "UNKNOWN"
    effort: str = "UNKNOWN"
    skill_invocation_proof: str = "UNVERIFIED"
    status: str = "SOURCE_HANDOFF_VERIFIED"
    media_execution: str = "NOT_ATTEMPTED"
    factual_status: str = "UNVERIFIED"
    rights_status: str = "UNKNOWN"
    semantic_approval: str = "NOT_ATTEMPTED"
    qa_status: str = "UNVERIFIED"
    pulse_execution: str = "NOT_ATTEMPTED"
    schema_version: str = A04_BRAIN_HANDOFF_RECEIPT_SCHEMA

    def __post_init__(self) -> None:
        for f in fields(self):
            if isinstance(f.default, str) and getattr(self, f.name) != f.default:
                raise ValueError("A04_BRAIN_RECEIPT_INVARIANT_INVALID")
        if self.selection_provenance not in (None, "OWNER_ASSUMPTION"):
            raise ValueError("A04_BRAIN_PROVENANCE_INVALID")
        for name in ("request_sha256", "intake_receipt_sha256", "reservation_id",
                     "brief_sha256", "observation_sha256", "response_sha256",
                     "r2_sha256", "logical_r2_sha256", "r3_sha256",
                     "logical_r3_sha256", "package_sha256", "concept_digest"):
            _strict_digest(getattr(self, name), name)
        _strict_text(self.correlation_id, "correlation_id")
        _strict_text(self.brief_id, "brief_id")
        if type(self.concept_id) is not str or not _CONCEPT_ID.fullmatch(self.concept_id):
            raise ValueError("A04_BRAIN_CONCEPT_ID_INVALID")
        _strict_int(self.selected_index, "selected_index", minimum=0)
        if self.selected_index > 2 or type(self.concept_revision) is not int or self.concept_revision != 2:
            raise ValueError("A04_BRAIN_SELECTION_INVALID")
        _strict_int(self.scene_count, "scene_count")
        _strict_int(self.media_target_count, "media_target_count")
        if type(self.receipt_id) is not str or self.receipt_id != _brain_receipt_identity(self.to_dict()):
            raise ValueError("A04_BRAIN_RECEIPT_ID_MISMATCH")

    @classmethod
    def create(cls, **kwargs) -> A04BrainAggregateHandoffReceipt:
        if "receipt_id" in kwargs:
            raise ValueError("receipt_id is derived deterministically")
        body = {f.name: f.default for f in fields(cls) if isinstance(f.default, str)}
        body.update(kwargs)
        return cls(receipt_id=_brain_receipt_identity(body), **body)

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def digest(self) -> str:
        return sha256_bytes(canonical_bytes(self.to_dict()))

    @classmethod
    def from_dict(cls, record: object) -> A04BrainAggregateHandoffReceipt:
        if type(record) is not dict or set(record) != {f.name for f in fields(cls)}:
            raise ValueError("A04_BRAIN_RECEIPT_FIELDS_INVALID")
        return cls(**record)


def a04_brain_handoff_receipt_path(receipt_dir: str | Path, receipt_id: str) -> Path:
    if type(receipt_id) is not str or not _BRAIN_RECEIPT_ID.fullmatch(receipt_id):
        raise ValueError("A04_BRAIN_RECEIPT_ID_INVALID")
    return _safe_local_path(receipt_dir, "receipt_dir") / f"{receipt_id}.json"


def _read_brain_file(path: Path, *, limit: int = _MAX_A03_RECORD_BYTES) -> bytes:
    """Bounded regular-file read, checking path and opened-file identity."""
    safe = _safe_local_path(path, "brain_artifact")
    before = os.lstat(safe)
    if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
        raise ValueError("A04_BRAIN_ARTIFACT_FILE_INVALID")
    fd = os.open(safe, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise ValueError("A04_BRAIN_ARTIFACT_FILE_CHANGED")
        raw = handle.read(limit + 1)
        final = os.fstat(handle.fileno())
        _safe_local_path(safe, "brain_artifact")
        after = os.lstat(safe)
        if (len(raw) > limit or not os.path.samestat(opened, after)
                or any((x.st_size, x.st_mtime_ns) != (before.st_size, before.st_mtime_ns)
                       for x in (opened, final, after)) or len(raw) != before.st_size):
            raise ValueError("A04_BRAIN_ARTIFACT_FILE_CHANGED")
    return raw


def _read_brain_sidecar(store, kind: str, key: str, *, content_addressed: bool = True) -> dict:
    """Read one of the original immutable A03 sidecars, never create/repair it."""
    from ai_commerce.creative._validation import read_json
    _strict_digest(key, "brain_artifact_key")
    raw = _read_brain_file(store._path(kind, key))
    if content_addressed and sha256_bytes(raw) != key:
        raise ValueError("A04_BRAIN_ARTIFACT_DIGEST_MISMATCH")
    parsed = read_json(raw.decode("utf-8"))
    if type(parsed) is not dict or canonical_bytes(parsed) != raw:
        raise ValueError("A04_BRAIN_ARTIFACT_BYTES_MISMATCH")
    return parsed


def load_a04_brain_handoff_receipt(path: str | Path) -> A04BrainAggregateHandoffReceipt:
    from ai_commerce.creative._validation import read_json
    safe = _safe_local_path(path, "receipt_path")
    raw = _read_brain_file(safe, limit=131072)
    result = A04BrainAggregateHandoffReceipt.from_dict(read_json(raw.decode("utf-8")))
    if raw != canonical_bytes(result.to_dict()) or safe.name != f"{result.receipt_id}.json":
        raise ValueError("A04_BRAIN_RECEIPT_BYTES_MISMATCH")
    return result


def _require_brain_record(actual: dict, wanted: dict, code: str) -> None:
    if canonical_bytes(actual) != canonical_bytes(wanted):
        raise ValueError(code)


def _require_unexecuted_brain_package(package: dict) -> None:
    if package.get("media") != "NOT_GENERATED" or package.get("media_qa") != "UNVERIFIED":
        raise ValueError("A04_PREMATURE_CLAIM_REJECTED")
    spec = package.get("spec")
    if type(spec) is not dict:
        raise ValueError("A04_BRAIN_PACKAGE_LINEAGE_MISMATCH")
    for key, field_name, expected in (
        ("media_targets", "generation_status", "NOT_GENERATED"),
        ("qa_expectations", "verification_status", "UNVERIFIED"),
        ("attributions", "rights_status", "UNKNOWN"),
    ):
        items = spec.get(key)
        if type(items) is not list or any(type(item) is not dict for item in items):
            raise ValueError("A04_BRAIN_PACKAGE_LINEAGE_MISMATCH")
        if any(item.get(field_name) != expected for item in items):
            raise ValueError("A04_PREMATURE_CLAIM_REJECTED")


def accept_a03_brain_production_package(
    *, creative_store_root: str | Path, request_sha256: str, reservation_id: str,
    correlation_id: str, brief_id: str, brief_sha256: str, authorized_source_refs,
    concept_count: int, intake_receipt_sha256: str, selection_provenance: str | None,
    observation_sha256: str, r2_sha256: str, r3_sha256: str, package_sha256: str,
    payload_sha256: str, destination_sha256: str, document: str, user_turn_ref: str,
    account_id: str | None = None, room_anchor_sha256: str | None = None,
    receipt_dir: str | Path | None = None,
) -> A04BrainAggregateHandoffReceipt:
    """Consume the protected owner's exact witnessed reservation and five sidecars.

    All supplied pins must come from the existing independently pinned receiver
    and committed intake, not the answer, a direct-import file or this consumer.
    Source verification alone never grants generation or external effects.
    """
    from ai_commerce.creative._validation import read_json
    from ai_commerce.creative.brain_aggregate import parse_aggregate_r2, parse_aggregate_r3
    from ai_commerce.creative.sidecars import CreativeSidecarStore

    for name, value in (("request_sha256", request_sha256), ("reservation_id", reservation_id),
                        ("brief_sha256", brief_sha256), ("intake_receipt_sha256", intake_receipt_sha256),
                        ("observation_sha256", observation_sha256), ("r2_sha256", r2_sha256),
                        ("r3_sha256", r3_sha256), ("package_sha256", package_sha256),
                        ("payload_sha256", payload_sha256), ("destination_sha256", destination_sha256),
                        ("document", document)):
        _strict_digest(value, name)
    for name, value in (("correlation_id", correlation_id), ("brief_id", brief_id),
                        ("user_turn_ref", user_turn_ref)):
        _strict_text(value, name)
    if selection_provenance not in (None, "OWNER_ASSUMPTION"):
        raise ValueError("A04_BRAIN_PROVENANCE_INVALID")
    if type(authorized_source_refs) not in (list, tuple) or (
            selection_provenance == "OWNER_ASSUMPTION" and authorized_source_refs):
        raise ValueError("A04_BRAIN_OWNER_ASSUMPTION_EVIDENCE_INVALID")
    if room_anchor_sha256 is not None:
        _strict_digest(room_anchor_sha256, "room_anchor_sha256")
        if account_id is not None:
            raise ValueError("A04_BRAIN_OBSERVATION_MISMATCH")
        schema, identity = "A03BrainTurnObservation.v2", {"room_anchor_sha256": room_anchor_sha256}
    else:
        if type(account_id) is not str or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,256}", account_id):
            raise ValueError("A04_BRAIN_OBSERVATION_MISMATCH")
        schema, identity = "A03BrainTurnObservation.v1", {"account_sha256": sha256_bytes(account_id.encode("utf-8"))}

    store = CreativeSidecarStore(_safe_local_path(creative_store_root, "creative_store_root"))
    ref = _read_brain_sidecar(store, "brain-turn-by-request", request_sha256, content_addressed=False)
    obs = _read_brain_sidecar(store, "brain-turn-observations", observation_sha256)
    r2_doc = _read_brain_sidecar(store, "brain-r2-results", r2_sha256)
    pkg_doc = _read_brain_sidecar(store, "brain-production-packages", package_sha256)
    r3_doc = _read_brain_sidecar(store, "brain-r3-results", r3_sha256)
    _require_brain_record(ref, {"reservation_id": reservation_id, "observation_sha256": observation_sha256},
                          "A04_BRAIN_OBSERVATION_MISMATCH")
    if r2_doc.get("scope") != "BRAIN_WITNESSED":
        raise ValueError("A04_BRAIN_PROVENANCE_INVALID")
    _require_unexecuted_brain_package(pkg_doc)
    if type(obs.get("raw_response_utf8")) is not str:
        raise ValueError("A04_BRAIN_OBSERVATION_MISMATCH")
    raw = obs["raw_response_utf8"].encode("utf-8")
    response_sha = sha256_bytes(raw)
    _strict_digest(obs.get("observed_document"), "observed_document")
    _strict_text(obs.get("assistant_turn_ref"), "assistant_turn_ref")
    if (obs["assistant_turn_ref"] == user_turn_ref or
            (room_anchor_sha256 is not None and obs["observed_document"] != document)):
        raise ValueError("A04_BRAIN_OBSERVATION_MISMATCH")
    _require_brain_record(obs, {
        "schema_version": schema, "request_sha256": request_sha256,
        "reservation_id": reservation_id, "correlation_id": correlation_id,
        "raw_response_utf8": obs["raw_response_utf8"], "response_sha256": response_sha,
        "document": document, "observed_document": obs["observed_document"],
        "user_turn_ref": user_turn_ref, "assistant_turn_ref": obs["assistant_turn_ref"],
        "destination_sha256": destination_sha256, "payload_sha256": payload_sha256, **identity,
    }, "A04_BRAIN_OBSERVATION_MISMATCH")

    inputs = dict(request_sha256=request_sha256, reservation_id=reservation_id,
                  correlation_id=correlation_id, brief_id=brief_id, brief_sha256=brief_sha256,
                  authorized_source_refs=authorized_source_refs, concept_count=concept_count)
    provenance = ({"selection_provenance": "OWNER_ASSUMPTION", "factual_status": "UNVERIFIED"}
                  if selection_provenance == "OWNER_ASSUMPTION" else {})
    r2 = parse_aggregate_r2(raw, **inputs)
    if r2.outcome != "SELECTED" or r2.developed is None:
        raise ValueError("A04_BRAIN_SELECTION_REQUIRED")
    _require_brain_record(r2_doc, {
        "schema_version": "A03BrainR2Readback.v1", **provenance,
        "scope": "BRAIN_WITNESSED", "request_sha256": request_sha256,
        "intake_receipt_sha256": intake_receipt_sha256,
        "observation_sha256": observation_sha256, "response_sha256": r2.original_sha256,
        "logical_r2_sha256": r2.r2_sha256, "selected_index": r2.selected_index,
        "candidate_pins": [p.to_dict() for p in r2.candidates],
        "developed_pin": r2.developed.to_dict(), "outcome": r2.outcome,
        "skills_self_report": list(r2.skills_self_report), "skill_invocation_proof": "UNVERIFIED",
        "model": "UNKNOWN", "effort": "UNKNOWN", "token_usage": None, "cost": None,
    }, "A04_BRAIN_R2_LINEAGE_MISMATCH")

    # Only after durable R2 byte verification, independently parse the same raw response.
    wire = read_json(raw.decode("utf-8"))
    raw_r3 = wire.get("r3")
    if type(raw_r3) is dict:
        _require_unexecuted_brain_package({"media": "NOT_GENERATED", "media_qa": "UNVERIFIED",
                                           "spec": raw_r3.get("production_spec")})
    package, selection, logical_r3_sha, evidence, hypotheses = parse_aggregate_r3(
        raw, durable_r2_projection=r2, **inputs)
    if selection_provenance == "OWNER_ASSUMPTION" and evidence:
        raise ValueError("A04_BRAIN_OWNER_ASSUMPTION_EVIDENCE_INVALID")
    _require_brain_record(pkg_doc, {
        "schema_version": "A03BrainProductionPackage.v1", **provenance,
        "request_sha256": request_sha256, "r2_receipt_sha256": r2_sha256,
        "observation_sha256": observation_sha256, "selected_pin": selection.to_dict(),
        "spec": package.to_dict(), "evidence_refs": list(evidence), "hypotheses": list(hypotheses),
        "media": "NOT_GENERATED", "media_qa": "UNVERIFIED", "a04_readiness": "UNVERIFIED",
    }, "A04_BRAIN_PACKAGE_LINEAGE_MISMATCH")
    _require_brain_record(r3_doc, {
        "schema_version": "A03BrainR3Readback.v1", **provenance,
        "request_sha256": request_sha256, "observation_sha256": observation_sha256,
        "r2_receipt_sha256": r2_sha256, "logical_r3_sha256": logical_r3_sha,
        "package_sha256": package_sha256, "model": "UNKNOWN", "effort": "UNKNOWN",
        "token_usage": None, "cost": None,
    }, "A04_BRAIN_R3_LINEAGE_MISMATCH")
    result = A04BrainAggregateHandoffReceipt.create(
        request_sha256=request_sha256, intake_receipt_sha256=intake_receipt_sha256,
        reservation_id=reservation_id, correlation_id=correlation_id, brief_id=brief_id,
        brief_sha256=brief_sha256, observation_sha256=observation_sha256,
        response_sha256=response_sha, r2_sha256=r2_sha256, logical_r2_sha256=r2.r2_sha256,
        r3_sha256=r3_sha256, logical_r3_sha256=logical_r3_sha, package_sha256=package_sha256,
        selected_index=r2.selected_index, concept_id=selection.concept_id,
        concept_revision=selection.revision, concept_digest=selection.concept_digest,
        scene_count=len(package.scenes), media_target_count=len(package.media_targets),
        selection_provenance=selection_provenance)
    if receipt_dir is not None:
        path = a04_brain_handoff_receipt_path(receipt_dir, result.receipt_id)
        _write_immutable_receipt(path, canonical_bytes(result.to_dict()))
        if load_a04_brain_handoff_receipt(path) != result:
            raise ValueError("A04_BRAIN_RECEIPT_BYTES_MISMATCH")
    return result


def inspect_a03_direct_production_package(
    *, creative_store_root: str | Path, direct_task: dict, observation_sha256: str,
    r2_sha256: str, package_sha256: str, r3_sha256: str,
) -> dict:
    """Read-only DIRECT consumer; identity supplied by the trusted A10/A03 owner.

    This receipt is intentionally distinct from A04BrainAggregateHandoffReceipt:
    no Wake reservation, browser identity, original native turn, generation or
    other external effect is verified or authorized here.
    """
    from ai_commerce.creative.brain_aggregate import (
        DIRECT_TASK_SCHEMA, direct_a03_inputs, direct_a03_observation,
        direct_a03_r2_record, direct_a03_r3_records, parse_aggregate_r2, parse_aggregate_r3,
    )
    from ai_commerce.creative.sidecars import CreativeSidecarStore

    if type(direct_task) is not dict or type(direct_task.get("request")) is not dict:
        raise ValueError("A04_DIRECT_TASK_INVALID")
    assumed = direct_task["request"].get("selection_provenance") == "OWNER_ASSUMPTION"
    source_field = "a10_assumption_sha256" if assumed else "a10_receipt_sha256"
    if set(direct_task) != {
        "schema_version", "request", "request_sha256", "a10_request_sha256", source_field,
        "authorization_ref", "transfer_origin", "native_transport", "direct_binding_sha256",
    }:
        raise ValueError("A04_DIRECT_TASK_INVALID")
    key = direct_task["request_sha256"]
    binding = direct_task["direct_binding_sha256"]
    for name in ("request_sha256", "a10_request_sha256", source_field, "direct_binding_sha256"):
        _strict_digest(direct_task[name], name)
    for name, value in (("observation_sha256", observation_sha256), ("r2_sha256", r2_sha256),
                        ("r3_sha256", r3_sha256), ("package_sha256", package_sha256)):
        _strict_digest(value, name)
    task = direct_task["request"]
    if (type(task) is not dict or task.get("schema_version") != "A03CreativeBrainRequest.v1"
            or task.get("selection_provenance") not in (None, "OWNER_ASSUMPTION")
            or (assumed and (task.get("factual_status") != "UNVERIFIED"
                             or task.get("evidence_refs") != []))
            or sha256_bytes(canonical_bytes(task)) != key
            or direct_task["schema_version"] != DIRECT_TASK_SCHEMA
            or direct_task["transfer_origin"] != "LOCAL_MARK_D_TRANSFER"
            or direct_task["native_transport"] != "NOT_VERIFIED"
            or sha256_bytes(canonical_bytes({k: v for k, v in direct_task.items()
                                             if k != "direct_binding_sha256"})) != binding):
        raise ValueError("A04_DIRECT_TASK_INVALID")
    _strict_text(direct_task["authorization_ref"], "authorization_ref")
    store = CreativeSidecarStore(_safe_local_path(creative_store_root, "creative_store_root"))
    _require_brain_record(_read_brain_sidecar(store, "brain-direct-task-by-request", key,
                                             content_addressed=False),
                          direct_task, "A04_DIRECT_TASK_MISMATCH")
    _require_brain_record(_read_brain_sidecar(store, "brain-turn-by-request", key, content_addressed=False),
                          {"direct_binding_sha256": binding, "observation_sha256": observation_sha256},
                          "A04_DIRECT_OBSERVATION_MISMATCH")
    observed = _read_brain_sidecar(store, "brain-turn-observations", observation_sha256)
    if type(observed.get("raw_response_utf8")) is not str:
        raise ValueError("A04_DIRECT_OBSERVATION_MISMATCH")
    raw = observed["raw_response_utf8"].encode("utf-8")
    _require_brain_record(observed, direct_a03_observation(direct_task, raw),
                          "A04_DIRECT_OBSERVATION_MISMATCH")
    inputs = direct_a03_inputs(direct_task)
    r2 = parse_aggregate_r2(raw, **inputs)
    if r2.outcome != "SELECTED" or r2.developed is None:
        raise ValueError("A04_DIRECT_SELECTION_REQUIRED")
    _require_brain_record(_read_brain_sidecar(store, "brain-r2-results", r2_sha256),
                          direct_a03_r2_record(direct_task, observation_sha256, r2),
                          "A04_DIRECT_R2_LINEAGE_MISMATCH")
    # Only the reopened and independently verified R2 permits the R3 parser.
    parsed_r3 = parse_aggregate_r3(raw, durable_r2_projection=r2, **inputs)
    pkg, r3 = direct_a03_r3_records(direct_task, observation_sha256, r2_sha256, parsed_r3)
    actual_pkg = _read_brain_sidecar(store, "brain-production-packages", package_sha256)
    _require_unexecuted_brain_package(actual_pkg)
    _require_brain_record(actual_pkg, pkg, "A04_DIRECT_PACKAGE_MISMATCH")
    _require_brain_record(_read_brain_sidecar(store, "brain-r3-results", r3_sha256),
                          r3, "A04_DIRECT_R3_LINEAGE_MISMATCH")
    if r3["package_sha256"] != package_sha256:
        raise ValueError("A04_DIRECT_PACKAGE_MISMATCH")
    package, selection, logical_r3_sha, _, _ = parsed_r3
    body = {
        "schema_version": "A04DirectReadinessReceipt.v1",
        "status": "SOURCE_HANDOFF_VERIFIED", "provenance_mode": "LOCAL_MARK_D_TRANSFER",
        "native_transport": "NOT_VERIFIED", "direct_binding_sha256": binding,
        "request_sha256": key, "intake_receipt_sha256": task["intake_receipt_sha256"],
        "a10_request_sha256": direct_task["a10_request_sha256"],
        source_field: direct_task[source_field],
        **({"selection_provenance": "OWNER_ASSUMPTION"} if assumed else {}),
        "observation_sha256": observation_sha256, "response_sha256": sha256_bytes(raw),
        "r2_sha256": r2_sha256, "r3_sha256": r3_sha256, "package_sha256": package_sha256,
        "logical_r2_sha256": r2.r2_sha256, "logical_r3_sha256": logical_r3_sha,
        "concept_id": selection.concept_id, "concept_revision": selection.revision,
        "concept_digest": selection.concept_digest, "selected_index": r2.selected_index,
        "scene_count": len(package.scenes), "media_target_count": len(package.media_targets),
        "factual_status": "UNVERIFIED", "rights_status": "UNKNOWN",
        "skill_invocation_proof": "UNVERIFIED", "model": "UNKNOWN", "effort": "UNKNOWN",
        "a04_invoked": False, "media_execution": "NOT_ATTEMPTED", "qa_status": "UNVERIFIED",
        "semantic_approval": "NOT_ATTEMPTED", "pulse_execution": "NOT_ATTEMPTED",
    }
    return {**body, "receipt_id": "a04directreadiness-" + sha256_bytes(canonical_bytes(body))}
