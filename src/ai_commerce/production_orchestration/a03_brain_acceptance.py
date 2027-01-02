"""Owner-local, no-Send projection of one verified A03 Dot result.

The Wake receiver must pass its frozen reservation projection, never values
supplied by the answer. The runtime may resume only an independently pinned original turn.
It creates no queue, effect reservation, authority, or A04 action.
"""
import re
from dataclasses import dataclass, replace

from ai_commerce.core.provenance import canonical_bytes as artifact_bytes
from ai_commerce.creative.brain_aggregate import (
    MAX_RESPONSE_BYTES, direct_a03_inputs, direct_a03_observation, direct_a03_r2_record,
    direct_a03_r3_records, direct_a03_task_record, parse_aggregate_r2, parse_aggregate_r3,
)
from ai_commerce.creative.sidecars import CreativeSidecarStore
from ai_commerce.creative.store import CreativeStore
from ai_commerce.creative._validation import CreativeValidationError, exact_fields
from ai_commerce.opportunity.core.models import DIRECT_RESEARCH_RECEIPT_SCHEMA
from ai_commerce.opportunity.signals.files import local_path, read_local
from ai_commerce.remote.cdp_doorbell import A03BrainDotObservation, A03BrainDotReturn

from .contracts import bytes_digest, canonical_bytes, require
from .orchestrator import ProductionPipelineOrchestrator, _DIRECT_RESEARCH_REGISTERED


@dataclass(frozen=True, slots=True)
class A03BrainOwnerReadback:
    status: str
    observation_sha256: str
    r2_sha256: str | None = None
    r3_sha256: str | None = None
    package_sha256: str | None = None
    a04_readiness: str | None = None
    a04_readiness_sha256: str | None = None
    selection_provenance: str | None = None


def _store(owner, a10_request_sha256):
    require(type(owner) is ProductionPipelineOrchestrator, "A03_BRAIN_OWNER_REQUIRED")
    status, task = owner.inspect_a03_brain_request(a10_request_sha256)
    require(status == "A03_BRAIN_REQUEST_READY" and task is not None, "A03_BRAIN_INTAKE_REQUIRED")
    pair = owner._load_committed_a10_research_pair(a10_request_sha256)
    require(pair is not None and pair[0]["schema_version"] != _DIRECT_RESEARCH_REGISTERED,
            "A03_BRAIN_NATIVE_ORIGIN_REQUIRED")
    root = local_path(owner._state_dir / "creative")
    return CreativeSidecarStore(CreativeStore(root)), task


def _write_read(store, kind, payload):
    digest = bytes_digest(canonical_bytes(payload))
    store._save(kind, digest, payload)
    require(store._read(kind, digest) == payload, "A03_BRAIN_ARTIFACT_READBACK_MISMATCH")
    return digest


def _checked_read(store, kind, payload):
    """Recompute identity and read existing bytes; never repair or write."""
    digest = bytes_digest(canonical_bytes(payload))
    from ai_commerce.media.generation import _read_brain_sidecar
    require(_read_brain_sidecar(store, kind, digest) == payload, "A03_BRAIN_ARTIFACT_READBACK_MISMATCH")
    return digest


def _keys(task, expected):
    return dict(request_sha256=task.request_sha256, correlation_id=expected.correlation_id,
                reservation_id=expected.reservation_id, brief_id=task.to_dict()["brief_id"],
                brief_sha256=task.brief_sha256, authorized_source_refs=task.to_dict()["evidence_refs"],
                concept_count=task.to_dict()["bounds"]["concept_count"])


def _identity(account_id: str | None, room_anchor_sha256: str | None) -> tuple[str, str, str]:
    if room_anchor_sha256 is not None:
        require(account_id is None and type(room_anchor_sha256) is str
                and re.fullmatch(r"[a-f0-9]{64}", room_anchor_sha256) is not None,
                "A03_BRAIN_RESERVED_TURN_REQUIRED")
        return "A03BrainTurnObservation.v2", "room_anchor_sha256", room_anchor_sha256
    require(type(account_id) is str and re.fullmatch(r"[A-Za-z0-9_.:@-]{1,256}", account_id) is not None,
            "A03_BRAIN_RESERVED_TURN_REQUIRED")
    return "A03BrainTurnObservation.v1", "account_sha256", bytes_digest(account_id.encode("utf-8"))


def _resume(store, task, expected, observation_sha, custody, identity, *, persist=_write_read,
            read_only=False):
    schema, identity_key, identity_sha = identity
    if read_only:
        from ai_commerce.media.generation import _read_brain_sidecar
        observation = _read_brain_sidecar(store, "brain-turn-observations", observation_sha)
    else:
        observation = store._read("brain-turn-observations", observation_sha)
    doc = exact_fields(observation, {
        "schema_version", "request_sha256", "reservation_id", "correlation_id",
        "raw_response_utf8", "response_sha256", "document", "observed_document",
        "user_turn_ref", "assistant_turn_ref", "destination_sha256", "payload_sha256", identity_key,
    })
    require(doc["schema_version"] == schema and doc[identity_key] == identity_sha
            and (identity_key != "room_anchor_sha256" or doc["observed_document"] == doc["document"])
            and (doc["request_sha256"], doc["reservation_id"], doc["correlation_id"]) ==
            (task.request_sha256, expected.reservation_id, expected.correlation_id)
            and tuple(doc[k] for k in ("payload_sha256", "destination_sha256",
                                       "document", "user_turn_ref")) == custody,
            "A03_BRAIN_OBSERVATION_MISMATCH")
    require(type(doc["raw_response_utf8"]) is str, "A03_BRAIN_OBSERVATION_MISMATCH")
    raw = doc["raw_response_utf8"].encode("utf-8")
    require(bytes_digest(raw) == doc["response_sha256"], "A03_BRAIN_OBSERVATION_MISMATCH")
    inputs = _keys(task, expected)
    provenance = ({"selection_provenance": "OWNER_ASSUMPTION", "factual_status": "UNVERIFIED"}
                  if task.selection_provenance == "OWNER_ASSUMPTION" else {})
    r2 = parse_aggregate_r2(raw, **inputs)
    r2_sha = persist(store, "brain-r2-results", {
        "schema_version": "A03BrainR2Readback.v1", **provenance,
        "scope": "BRAIN_WITNESSED", "request_sha256": task.request_sha256,
        "intake_receipt_sha256": task.intake_receipt_sha256,
        "observation_sha256": observation_sha, "response_sha256": r2.original_sha256,
        "logical_r2_sha256": r2.r2_sha256, "selected_index": r2.selected_index,
        "candidate_pins": [p.to_dict() for p in r2.candidates],
        "developed_pin": r2.developed.to_dict() if r2.developed is not None else None,
        "outcome": r2.outcome, "skills_self_report": list(r2.skills_self_report),
        "skill_invocation_proof": "UNVERIFIED", "model": "UNKNOWN", "effort": "UNKNOWN",
        "token_usage": None, "cost": None,
    })
    if r2.outcome != "SELECTED":
        return A03BrainOwnerReadback(r2.outcome, observation_sha, r2_sha)
    try:
        package, selected, section_sha, evidence, hypotheses = parse_aggregate_r3(
            raw, durable_r2_projection=r2, **inputs,
        )
    except CreativeValidationError:
        return A03BrainOwnerReadback("R3_OUTPUT_INVALID_R2_RETAINED", observation_sha, r2_sha)
    package_sha = persist(store, "brain-production-packages", {
        "schema_version": "A03BrainProductionPackage.v1", **provenance, "request_sha256": task.request_sha256,
        "r2_receipt_sha256": r2_sha, "observation_sha256": observation_sha,
        "selected_pin": selected.to_dict(), "spec": package.to_dict(),
        "evidence_refs": list(evidence), "hypotheses": list(hypotheses),
        "media": "NOT_GENERATED", "media_qa": "UNVERIFIED", "a04_readiness": "UNVERIFIED",
    })
    r3_sha = persist(store, "brain-r3-results", {
        "schema_version": "A03BrainR3Readback.v1", **provenance, "request_sha256": task.request_sha256,
        "observation_sha256": observation_sha, "r2_receipt_sha256": r2_sha,
        "logical_r3_sha256": section_sha, "package_sha256": package_sha,
        "model": "UNKNOWN", "effort": "UNKNOWN", "token_usage": None, "cost": None,
    })
    return A03BrainOwnerReadback("R2_R3_BRAIN_OUTPUT_VERIFIED", observation_sha, r2_sha, r3_sha, package_sha,
                                 selection_provenance=task.selection_provenance)


def capture_a03_brain_turn(
    owner, a10_request_sha256, *, expected: A03BrainDotReturn, witness: A03BrainDotObservation,
    payload_sha256: str, destination_sha256: str, account_id: str | None = None, document: str, user_turn_ref: str,
    room_anchor_sha256: str | None = None,
) -> str:
    """Persist the original; the Wake owner durably pins this digest before projecting R2/R3."""
    identity = _identity(account_id, room_anchor_sha256)
    store, task = _store(owner, a10_request_sha256)
    require(type(expected) is A03BrainDotReturn and type(witness) is A03BrainDotObservation
            and witness.verified_by_doorbell and witness.expected == expected
            and getattr(witness, "room_anchor_sha256", None) == room_anchor_sha256
            and (room_anchor_sha256 is None or (
                witness.observed_document == document and not witness.recovered_by_turn_ref))
            and expected.request_sha256 == task.request_sha256
            and expected.correlation_id == task.to_dict()["correlation_id"]
            and (witness.payload_sha256, witness.dot_target_sha256, witness.account_id,
                 witness.document, witness.turn_ref) ==
            (payload_sha256, destination_sha256, account_id, document, user_turn_ref)
            and bytes_digest(witness.assistant_bytes) == witness.assistant_sha256,
            "A03_BRAIN_RESERVED_TURN_REQUIRED")
    obs_sha = _write_read(store, "brain-turn-observations", {
        "schema_version": identity[0],
        "request_sha256": task.request_sha256, "reservation_id": expected.reservation_id,
        "correlation_id": expected.correlation_id, "raw_response_utf8": witness.assistant_bytes.decode("utf-8"),
        "response_sha256": witness.assistant_sha256, "document": witness.document,
        "observed_document": witness.observed_document, "user_turn_ref": witness.turn_ref,
        "assistant_turn_ref": witness.assistant_turn_ref, "destination_sha256": destination_sha256,
        "payload_sha256": payload_sha256, identity[1]: identity[2],
    })
    # Include the exact reservation in the immutable reference. Another answer
    # cannot replace this reference even if content-addressed bytes were saved.
    ref = {"reservation_id": expected.reservation_id, "observation_sha256": obs_sha}
    store._save("brain-turn-by-request", task.request_sha256, ref)
    store._check_path_bytes(store._path("brain-turn-by-request", task.request_sha256), ref)
    return obs_sha


def resume_a03_brain_turn(
    owner, a10_request_sha256, *, expected: A03BrainDotReturn, observation_sha256: str,
    payload_sha256: str, destination_sha256: str, account_id: str | None = None, document: str, user_turn_ref: str,
    room_anchor_sha256: str | None = None,
    _read_only: bool = False,
) -> A03BrainOwnerReadback:
    """Replay storage only from the independently pinned Wake reservation projection.

    The caller must supply the accepted original observation digest and scope
    from the protected journal, never from the sidecar or request. A partial
    immutable file collision is a hard HOLD, not authority to overwrite or Send.
    """
    identity = _identity(account_id, room_anchor_sha256)
    store, task = _store(owner, a10_request_sha256)
    require(type(expected) is A03BrainDotReturn and expected.request_sha256 == task.request_sha256
            and expected.correlation_id == task.to_dict()["correlation_id"],
            "A03_BRAIN_RESERVED_TURN_REQUIRED")
    path = store._path("brain-turn-by-request", task.request_sha256)
    from ai_commerce.creative._validation import read_json
    if _read_only:
        from ai_commerce.media.generation import _read_brain_sidecar
        ref = _read_brain_sidecar(store, "brain-turn-by-request", task.request_sha256, content_addressed=False)
    else:
        raw = store._read_file_bytes(path)
        ref = read_json(raw.decode("utf-8"))
        require(canonical_bytes(ref) == raw, "A03_BRAIN_OBSERVATION_MISMATCH")
    ref = exact_fields(ref, {"reservation_id", "observation_sha256"})
    require(ref["reservation_id"] == expected.reservation_id
            and ref["observation_sha256"] == observation_sha256,
            "A03_BRAIN_OBSERVATION_MISMATCH")
    custody = (payload_sha256, destination_sha256, document, user_turn_ref)
    return _resume(store, task, expected, observation_sha256, custody, identity,
                   persist=_checked_read if _read_only else _write_read, read_only=_read_only)


def _inspect_a04_brain_readiness(owner, a10_request_sha256, **frozen_custody):
    """Verify the witnessed package and independent A04 source-only consumer."""
    from ai_commerce.media.generation import accept_a03_brain_production_package
    from .contracts import OrchestrationError

    try:
        result = resume_a03_brain_turn(owner, a10_request_sha256, _read_only=True, **frozen_custody)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OrchestrationError):
        return "HOLD_A04_BRAIN_PACKAGE_UNVERIFIED", None, None
    if result.status != "R2_R3_BRAIN_OUTPUT_VERIFIED":
        return "HOLD_A04_BRAIN_PACKAGE_UNVERIFIED", result, None
    try:
        store, task = _store(owner, a10_request_sha256)
        expected = frozen_custody["expected"]
        receipt = accept_a03_brain_production_package(
            creative_store_root=store.creative.root,
            **_keys(task, expected),
            intake_receipt_sha256=task.intake_receipt_sha256,
            selection_provenance=task.selection_provenance,
            observation_sha256=result.observation_sha256,
            r2_sha256=result.r2_sha256, r3_sha256=result.r3_sha256,
            package_sha256=result.package_sha256,
            **{k: frozen_custody[k] for k in ("payload_sha256", "destination_sha256",
                                             "document", "user_turn_ref")},
            account_id=frozen_custody.get("account_id"),
            room_anchor_sha256=frozen_custody.get("room_anchor_sha256"),
            receipt_dir=None,
        )
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OrchestrationError):
        return "HOLD_A04_BRAIN_PACKAGE_UNVERIFIED", result, None
    return "A04_BRAIN_AGGREGATE_READINESS_VERIFIED", result, receipt


def inspect_a04_brain_readiness(owner, a10_request_sha256, **frozen_custody):
    """Pure W7 source-consumer check; no A04 execution, authority or writes."""
    status, result, _ = _inspect_a04_brain_readiness(owner, a10_request_sha256, **frozen_custody)
    return status, result


def record_a04_brain_readiness(owner, a10_request_sha256, result: A03BrainOwnerReadback, **frozen_custody):
    """Record the verified read-only handoff in A03's existing sidecar store only."""
    from ai_commerce.media.generation import A04_BRAIN_AGGREGATE_CONSUMER_ID

    status, checked, receipt = _inspect_a04_brain_readiness(owner, a10_request_sha256, **frozen_custody)
    require(status == "A04_BRAIN_AGGREGATE_READINESS_VERIFIED" and checked == result and receipt is not None,
            "A03_BRAIN_PACKAGE_READBACK_REQUIRED")
    store, task = _store(owner, a10_request_sha256)
    provenance = ({"selection_provenance": "OWNER_ASSUMPTION", "factual_status": "UNVERIFIED"}
                  if task.selection_provenance == "OWNER_ASSUMPTION" else {})
    require(task.request_sha256 == receipt.request_sha256
            and task.selection_provenance == receipt.selection_provenance,
            "A03_BRAIN_PACKAGE_READBACK_REQUIRED")
    digest = _write_read(store, "brain-a04-readiness", {
        "schema_version": "A03BrainA04Readiness.v1", "request_sha256": task.request_sha256, **provenance,
        "observation_sha256": result.observation_sha256, "r2_sha256": result.r2_sha256,
        "r3_sha256": result.r3_sha256, "package_sha256": result.package_sha256,
        "status": status, "a04_invoked": False, "media_execution": "NOT_ATTEMPTED",
        "consumer_id": A04_BRAIN_AGGREGATE_CONSUMER_ID, "a04_handoff_receipt_id": receipt.receipt_id,
    })
    return replace(result, a04_readiness=status, a04_readiness_sha256=digest)


def _direct_store(owner, a10_request_sha256):
    """Resolve direct A03 only from exact committed S2 research and owner intake."""
    require(type(owner) is ProductionPipelineOrchestrator, "A03_BRAIN_OWNER_REQUIRED")
    grant = owner._grant()
    pair = owner._load_committed_a10_research_pair(a10_request_sha256)
    require(pair is not None and pair[0]["schema_version"] == _DIRECT_RESEARCH_REGISTERED,
            "A03_DIRECT_ORIGIN_REQUIRED")
    assumed = owner._read_owner_assumption_for_request(a10_request_sha256)
    accepted = owner.inspect_a10_research(a10_request_sha256)
    status, task = owner.inspect_a03_brain_request(a10_request_sha256)
    require(status == "A03_BRAIN_REQUEST_READY" and task is not None, "A03_DIRECT_INTAKE_REQUIRED")
    if assumed is not None:
        require(accepted is None and assumed["schema_version"] == "A10DirectOwnerAssumptionSelected.v1"
                and task.selection_provenance == "OWNER_ASSUMPTION", "A03_DIRECT_ASSUMPTION_REQUIRED")
        source = {"a10_assumption_sha256": bytes_digest(canonical_bytes(assumed))}
    else:
        require(accepted is not None and accepted[0]["schema_version"] == DIRECT_RESEARCH_RECEIPT_SCHEMA
                and accepted[0]["outcome"] == "SELECT", "A03_DIRECT_RESEARCH_REQUIRED")
        require(task.selection_provenance is None, "A03_DIRECT_INTAKE_REQUIRED")
        source = {"a10_receipt_sha256": bytes_digest(canonical_bytes(accepted[0]))}
    root = local_path(owner._state_dir / "creative")
    store = CreativeSidecarStore(CreativeStore(root))
    record = direct_a03_task_record(task, a10_request_sha256=a10_request_sha256,
                                    authorization_ref=grant.authorization_ref, **source)
    return store, record


def _direct_path(store, kind, key):
    # Check the actual target AND every existing ancestor (including the kind
    # directory), not just the Creative root. Existing reparse/symlink paths
    # must fail before the incumbent exclusive writer can follow them.
    return local_path(store._path(kind, key))


def _direct_record_bytes(kind, payload):
    # The original wire is already strictly parsed and bounded by
    # MAX_RESPONSE_BYTES. Escaping that UTF-8 text inside the observation can
    # exceed the smaller detached contract envelope bound; use the incumbent
    # artifact encoder for this one internal content-addressed record.
    if kind == "brain-turn-observations":
        raw = payload.get("raw_response_utf8")
        require(type(raw) is str and 0 < len(raw.encode("utf-8")) <= MAX_RESPONSE_BYTES,
                "A03_DIRECT_OBSERVATION_INVALID")
        return artifact_bytes(payload)
    return canonical_bytes(payload)


def _direct_checked_read(store, kind, payload, *, key=None):
    from ai_commerce.media.generation import _read_brain_sidecar
    content_addressed = key is None
    if content_addressed:
        key = bytes_digest(_direct_record_bytes(kind, payload))
    _direct_path(store, kind, key)
    require(_read_brain_sidecar(store, kind, key, content_addressed=content_addressed) == payload,
            "A03_DIRECT_ARTIFACT_READBACK_MISMATCH")
    return key


def _direct_write_read(store, kind, payload, *, key=None):
    content_addressed = key is None
    target = bytes_digest(_direct_record_bytes(kind, payload)) if content_addressed else key
    _direct_path(store, kind, target)
    store._save(kind, target, payload)
    return _direct_checked_read(store, kind, payload, key=key)


def _direct_task_readback(store, record):
    from ai_commerce.media.generation import _read_brain_sidecar
    _direct_path(store, "brain-direct-task-by-request", record["request_sha256"])
    saved = _read_brain_sidecar(store, "brain-direct-task-by-request",
                               record["request_sha256"], content_addressed=False)
    require(saved == record, "A03_DIRECT_TASK_MISMATCH")


def register_a03_direct_task(owner, a10_request_sha256) -> dict:
    """Trusted local owner only; one immutable task before any reasoning.

    No model/transport/provider action or claim about a performed invocation.
    A pending task is not authority for a retry of any possibly executed effect.
    """
    store, record = _direct_store(owner, a10_request_sha256)
    task_key = record["request_sha256"]
    ref_path = _direct_path(store, "brain-turn-by-request", task_key)
    if ref_path.exists():
        # Native and direct references share the same immutable occupation slot.
        from ai_commerce.media.generation import _read_brain_sidecar
        ref = _read_brain_sidecar(store, "brain-turn-by-request", task_key, content_addressed=False)
        require(set(ref) == {"direct_binding_sha256", "observation_sha256"}
                and ref["direct_binding_sha256"] == record["direct_binding_sha256"],
                "A03_DIRECT_ORIGIN_CONFLICT")
        # An accepted original cannot retroactively create its missing task proof.
        _direct_task_readback(store, record)
        return record
    _direct_write_read(store, "brain-direct-task-by-request", record, key=task_key)
    return record


def _direct_reference(store, record):
    from ai_commerce.media.generation import _read_brain_sidecar
    _direct_path(store, "brain-turn-by-request", record["request_sha256"])
    ref = _read_brain_sidecar(store, "brain-turn-by-request", record["request_sha256"],
                             content_addressed=False)
    require(set(ref) == {"direct_binding_sha256", "observation_sha256"}
            and ref["direct_binding_sha256"] == record["direct_binding_sha256"],
            "A03_DIRECT_ORIGIN_CONFLICT")
    return ref


def _resume_direct(store, record, *, read_only=False):
    from ai_commerce.media.generation import _read_brain_sidecar
    _direct_task_readback(store, record)
    ref = _direct_reference(store, record)
    observation_sha = ref["observation_sha256"]
    observation = _read_brain_sidecar(store, "brain-turn-observations", observation_sha)
    require(type(observation.get("raw_response_utf8")) is str, "A03_DIRECT_OBSERVATION_INVALID")
    raw = observation["raw_response_utf8"].encode("utf-8")
    require(observation == direct_a03_observation(record, raw), "A03_DIRECT_OBSERVATION_INVALID")
    inputs = direct_a03_inputs(record)
    persist = _direct_checked_read if read_only else _direct_write_read
    try:
        r2 = parse_aggregate_r2(raw, **inputs)
    except CreativeValidationError:
        return A03BrainOwnerReadback("R2_OUTPUT_INVALID_ORIGINAL_RETAINED", observation_sha)
    # Both parser projections use the *same* raw answer. R3 may not run
    # until the R2 readback has recovered the exact durable canonical artifact.
    r2_sha = persist(store, "brain-r2-results", direct_a03_r2_record(record, observation_sha, r2))
    if r2.outcome != "SELECTED":
        return A03BrainOwnerReadback(r2.outcome, observation_sha, r2_sha)
    try:
        parsed_r3 = parse_aggregate_r3(raw, durable_r2_projection=r2, **inputs)
    except CreativeValidationError:
        return A03BrainOwnerReadback("R3_OUTPUT_INVALID_R2_RETAINED", observation_sha, r2_sha)
    pkg, r3 = direct_a03_r3_records(record, observation_sha, r2_sha, parsed_r3)
    try:
        package_sha = persist(store, "brain-production-packages", pkg)
        require(package_sha == r3["package_sha256"], "A03_DIRECT_PACKAGE_MISMATCH")
        r3_sha = persist(store, "brain-r3-results", r3)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        if not read_only:
            raise
        # The original and exact durable R2 already passed their owner reads.
        # Missing or corrupted later custody cannot certify R3 or a package;
        # preserve only earlier independently verified evidence, never repair it.
        return A03BrainOwnerReadback("R3_READBACK_UNVERIFIED_R2_RETAINED", observation_sha, r2_sha)
    return A03BrainOwnerReadback("R2_R3_DIRECT_OUTPUT_VERIFIED", observation_sha, r2_sha, r3_sha, package_sha)


def accept_a03_direct_result(owner, a10_request_sha256, *, response_path, response_sha256):
    """Trusted owner transfers exact structured local bytes; no native witness."""
    store, record = _direct_store(owner, a10_request_sha256)
    _direct_task_readback(store, record)
    raw = read_local(local_path(response_path), limit=MAX_RESPONSE_BYTES)
    require(bytes_digest(raw) == response_sha256, "A03_DIRECT_RESPONSE_HASH_MISMATCH")
    obs = direct_a03_observation(record, raw)
    obs_sha = bytes_digest(_direct_record_bytes("brain-turn-observations", obs))
    ref = {"direct_binding_sha256": record["direct_binding_sha256"], "observation_sha256": obs_sha}
    task_key = record["request_sha256"]
    if not _direct_path(store, "brain-turn-by-request", task_key).exists():
        # Pin the original hash first. A crash before the observation bytes
        # cannot admit a second response. An exact original local transfer may
        # finish this storage-only commit; a new model response never can.
        _direct_write_read(store, "brain-turn-by-request", ref, key=task_key)
    require(_direct_reference(store, record) == ref, "A03_DIRECT_RESULT_CONFLICT")
    if _direct_path(store, "brain-turn-observations", obs_sha).exists():
        require(_direct_checked_read(store, "brain-turn-observations", obs) == obs_sha,
                "A03_DIRECT_OBSERVATION_INVALID")
    else:
        require(_direct_write_read(store, "brain-turn-observations", obs) == obs_sha,
                "A03_DIRECT_OBSERVATION_INVALID")
    return _resume_direct(store, record)


def resume_a03_direct_result(owner, a10_request_sha256):
    """Reconcile from original transferred response only; never prompt or recreate it."""
    store, record = _direct_store(owner, a10_request_sha256)
    return _resume_direct(store, record)


def inspect_a04_direct_readiness(owner, a10_request_sha256):
    """Independent local source consumer, read-only; never A04/media invocation."""
    from ai_commerce.media.generation import inspect_a03_direct_production_package
    from .contracts import OrchestrationError
    try:
        store, record = _direct_store(owner, a10_request_sha256)
        result = _resume_direct(store, record, read_only=True)
        if result.status != "R2_R3_DIRECT_OUTPUT_VERIFIED":
            return "HOLD_A04_DIRECT_PACKAGE_UNVERIFIED", result, None
        receipt = inspect_a03_direct_production_package(
            creative_store_root=store.creative.root, direct_task=record,
            observation_sha256=result.observation_sha256,
            r2_sha256=result.r2_sha256, package_sha256=result.package_sha256, r3_sha256=result.r3_sha256)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OrchestrationError):
        return "HOLD_A04_DIRECT_PACKAGE_UNVERIFIED", None, None
    return "A04_DIRECT_AGGREGATE_READINESS_VERIFIED", result, receipt


def direct_question_inputs(study, study_review, *, report, scene_id, objective_mode, subtitles_srt, subtitle_origin):
    """Optional kwargs for fresh direct local, never an acceptance or build.

    Pass this mapping intact. Bind critique to the same local SRT path sent
    to the lifecycle. M6 validates the file before calling this critique.
    """
    path = local_path(subtitles_srt)

    def current_digest():
        return bytes_digest(read_local(path, limit=64 * 1024))

    review = study.question_across_cut(study_review, sidecar_sha256=current_digest)
    bound = study.with_q2(review, report=report, scene_id=scene_id, objective_mode=objective_mode)

    def critique(spec):
        submitted = bound(spec)
        if submitted is None or spec.scenes[1].scene_id != scene_id:
            return None
        refs = submitted["criteria"]["objective_action_or_information_payoff"]["scene_refs"]
        if spec.scenes[2].scene_id not in refs:
            return None
        return submitted

    return dict(critique=critique, subtitles_srt=str(path), subtitle_origin=subtitle_origin)
