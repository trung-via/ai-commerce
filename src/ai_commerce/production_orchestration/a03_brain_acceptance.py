"""Owner-local, no-Send projection of one verified A03 Dot result.

The Wake receiver must pass its frozen reservation projection, never values
supplied by the answer. The current runtime launcher does not call this seam.
It creates no queue, effect reservation, authority, or A04 action.
"""
from dataclasses import dataclass

from ai_commerce.creative.brain_aggregate import parse_aggregate_r2, parse_aggregate_r3
from ai_commerce.creative.sidecars import CreativeSidecarStore
from ai_commerce.creative.store import CreativeStore
from ai_commerce.creative._validation import CreativeValidationError, exact_fields
from ai_commerce.opportunity.signals.files import local_path
from ai_commerce.remote.cdp_doorbell import A03BrainDotObservation, A03BrainDotReturn

from .contracts import bytes_digest, canonical_bytes, require
from .orchestrator import ProductionPipelineOrchestrator


@dataclass(frozen=True, slots=True)
class A03BrainOwnerReadback:
    status: str
    observation_sha256: str
    r2_sha256: str | None = None
    r3_sha256: str | None = None
    package_sha256: str | None = None


def _store(owner, a10_request_sha256):
    require(type(owner) is ProductionPipelineOrchestrator, "A03_BRAIN_OWNER_REQUIRED")
    status, task = owner.inspect_a03_brain_request(a10_request_sha256)
    require(status == "A03_BRAIN_REQUEST_READY" and task is not None, "A03_BRAIN_INTAKE_REQUIRED")
    root = local_path(owner._state_dir / "creative")
    return CreativeSidecarStore(CreativeStore(root)), task


def _write_read(store, kind, payload):
    digest = bytes_digest(canonical_bytes(payload))
    store._save(kind, digest, payload)
    require(store._read(kind, digest) == payload, "A03_BRAIN_ARTIFACT_READBACK_MISMATCH")
    return digest


def _keys(task, expected):
    return dict(request_sha256=task.request_sha256, correlation_id=expected.correlation_id,
                reservation_id=expected.reservation_id, brief_id=task.to_dict()["brief_id"],
                brief_sha256=task.brief_sha256, authorized_source_refs=task.to_dict()["evidence_refs"],
                concept_count=task.to_dict()["bounds"]["concept_count"])


def _resume(store, task, expected, observation_sha, custody):
    doc = exact_fields(store._read("brain-turn-observations", observation_sha), {
        "schema_version", "request_sha256", "reservation_id", "correlation_id",
        "raw_response_utf8", "response_sha256", "document", "observed_document",
        "user_turn_ref", "assistant_turn_ref", "destination_sha256", "payload_sha256", "account_sha256",
    })
    require(doc["schema_version"] == "A03BrainTurnObservation.v1"
            and (doc["request_sha256"], doc["reservation_id"], doc["correlation_id"]) ==
            (task.request_sha256, expected.reservation_id, expected.correlation_id)
            and tuple(doc[k] for k in ("payload_sha256", "destination_sha256", "account_sha256",
                                       "document", "user_turn_ref")) == custody,
            "A03_BRAIN_OBSERVATION_MISMATCH")
    raw = doc["raw_response_utf8"].encode("utf-8")
    require(bytes_digest(raw) == doc["response_sha256"], "A03_BRAIN_OBSERVATION_MISMATCH")
    inputs = _keys(task, expected)
    r2 = parse_aggregate_r2(raw, **inputs)
    r2_sha = _write_read(store, "brain-r2-results", {
        "schema_version": "A03BrainR2Readback.v1",
        "scope": "BRAIN_WITNESSED", "request_sha256": task.request_sha256,
        "intake_receipt_sha256": task.intake_receipt_sha256,
        "observation_sha256": observation_sha, "response_sha256": r2.original_sha256,
        "logical_r2_sha256": r2.r2_sha256, "selected_index": r2.selected_index,
        "candidate_pins": [p.to_dict() for p in r2.candidates],
        "developed_pin": r2.developed.to_dict() if r2.developed is not None else None,
        "outcome": r2.outcome, "model": "UNKNOWN", "effort": "UNKNOWN",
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
    package_sha = _write_read(store, "brain-production-packages", {
        "schema_version": "A03BrainProductionPackage.v1", "request_sha256": task.request_sha256,
        "r2_receipt_sha256": r2_sha, "observation_sha256": observation_sha,
        "selected_pin": selected.to_dict(), "spec": package.to_dict(),
        "evidence_refs": list(evidence), "hypotheses": list(hypotheses),
        "media": "NOT_GENERATED", "media_qa": "UNVERIFIED", "a04_readiness": "UNVERIFIED",
    })
    r3_sha = _write_read(store, "brain-r3-results", {
        "schema_version": "A03BrainR3Readback.v1", "request_sha256": task.request_sha256,
        "observation_sha256": observation_sha, "r2_receipt_sha256": r2_sha,
        "logical_r3_sha256": section_sha, "package_sha256": package_sha,
        "model": "UNKNOWN", "effort": "UNKNOWN", "token_usage": None, "cost": None,
    })
    return A03BrainOwnerReadback("R2_R3_BRAIN_OUTPUT_VERIFIED", observation_sha, r2_sha, r3_sha, package_sha)


def capture_a03_brain_turn(
    owner, a10_request_sha256, *, expected: A03BrainDotReturn, witness: A03BrainDotObservation,
    payload_sha256: str, destination_sha256: str, account_id: str, document: str, user_turn_ref: str,
) -> str:
    """Persist the original; the Wake owner durably pins this digest before projecting R2/R3."""
    store, task = _store(owner, a10_request_sha256)
    require(type(expected) is A03BrainDotReturn and type(witness) is A03BrainDotObservation
            and witness.verified_by_doorbell and witness.expected == expected
            and expected.request_sha256 == task.request_sha256
            and expected.correlation_id == task.to_dict()["correlation_id"]
            and (witness.payload_sha256, witness.dot_target_sha256, witness.account_id,
                 witness.document, witness.turn_ref) ==
            (payload_sha256, destination_sha256, account_id, document, user_turn_ref)
            and bytes_digest(witness.assistant_bytes) == witness.assistant_sha256,
            "A03_BRAIN_RESERVED_TURN_REQUIRED")
    obs_sha = _write_read(store, "brain-turn-observations", {
        "schema_version": "A03BrainTurnObservation.v1",
        "request_sha256": task.request_sha256, "reservation_id": expected.reservation_id,
        "correlation_id": expected.correlation_id, "raw_response_utf8": witness.assistant_bytes.decode("utf-8"),
        "response_sha256": witness.assistant_sha256, "document": witness.document,
        "observed_document": witness.observed_document, "user_turn_ref": witness.turn_ref,
        "assistant_turn_ref": witness.assistant_turn_ref, "destination_sha256": destination_sha256,
        "payload_sha256": payload_sha256, "account_sha256": bytes_digest(account_id.encode("utf-8")),
    })
    # Include the exact reservation in the immutable reference. Another answer
    # cannot replace this reference even if content-addressed bytes were saved.
    ref = {"reservation_id": expected.reservation_id, "observation_sha256": obs_sha}
    store._save("brain-turn-by-request", task.request_sha256, ref)
    store._check_path_bytes(store._path("brain-turn-by-request", task.request_sha256), ref)
    return obs_sha


def resume_a03_brain_turn(
    owner, a10_request_sha256, *, expected: A03BrainDotReturn, observation_sha256: str,
    payload_sha256: str, destination_sha256: str, account_id: str, document: str, user_turn_ref: str,
) -> A03BrainOwnerReadback:
    """Replay storage only from the independently pinned Wake reservation projection.

    The caller must supply the accepted original observation digest and scope
    from the protected journal, never from the sidecar or request. A partial
    immutable file collision is a hard HOLD, not authority to overwrite or Send.
    """
    store, task = _store(owner, a10_request_sha256)
    require(type(expected) is A03BrainDotReturn and expected.request_sha256 == task.request_sha256
            and expected.correlation_id == task.to_dict()["correlation_id"],
            "A03_BRAIN_RESERVED_TURN_REQUIRED")
    path = store._path("brain-turn-by-request", task.request_sha256)
    from ai_commerce.creative._validation import read_json
    raw = store._read_file_bytes(path)
    ref = exact_fields(read_json(raw.decode("utf-8")), {"reservation_id", "observation_sha256"})
    require(canonical_bytes(ref) == raw and ref["reservation_id"] == expected.reservation_id
            and ref["observation_sha256"] == observation_sha256,
            "A03_BRAIN_OBSERVATION_MISMATCH")
    custody = (payload_sha256, destination_sha256, bytes_digest(account_id.encode("utf-8")),
               document, user_turn_ref)
    return _resume(store, task, expected, observation_sha256, custody)
