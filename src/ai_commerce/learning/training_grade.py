"""Training-only signature and provenance bridge, not an activated runtime.

The trusted Supervisor composition must supply frozen private reservation/scope
and approved signer/binary pins, not values from a receipt, a student, or the
public runner. This proves verification under those pins, not signer enrollment,
private key custody, blind grading, organizational independence or Send rights.
"""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time

from ai_commerce.hostops_v3.auth import verify_signature
from ai_commerce.hostops_v3.contract import Denied, canonical, decode, shape
from ai_commerce.remote.cdp_doorbell import (
    DotTrainingOutcomeWitness, TrainingDotReturn, TrainingRoomTurnScope, _parse_training_dot_outcome,
)

from .training_identity import TrainingOwnerRoomIdentity, training_identity_fields
from .training_pilot import FinalGrade, Step, TrainingPilot


GRADE_NAMESPACE = "training-v2-independent-grade@ai-commerce"
_GRADE_SCHEMA = "TrainingIndependentGrade.v1"
_ROOM_GRADE_SCHEMA = "TrainingIndependentRoomGrade.v1"
ROOM_GRADE_NAMESPACE = "training-v2-independent-room-grade@ai-commerce"
_MAX_WIRE = 24576
_MAX_GRADE_SECONDS = 3600


def _hex(value, size=64):
    return type(value) is str and re.fullmatch(rf"[0-9a-f]{{{size}}}", value) is not None


@dataclass(frozen=True, repr=False)
class TrainingGradeAuthority:
    principal: str
    allowed_signers: Path
    allowed_signers_sha256: str
    ssh_keygen: Path
    ssh_keygen_sha256: str


@dataclass(frozen=True, repr=False)
class TrainingGradeScope:
    turn: TrainingDotReturn
    source_sha: str
    rubric_sha256: str
    case_sha256: str
    baseline_slot: int
    blind_map_nonce: str
    payload_sha256: str
    dot_target_sha256: str
    account_id: str | None
    document: str
    user_turn_ref: str
    not_before: int
    owner_room: TrainingOwnerRoomIdentity | None = None

    def blind_mapping_sha256(self) -> str:
        """Pre-freeze the ordered arm mapping without disclosing it to the grader."""
        return sha256(canonical([
            "TrainingBlindArmMapping.v1", self.turn.round_id, list(self.turn.artifact_refs),
            self.baseline_slot, self.blind_map_nonce,
        ])).hexdigest()


def native_manifest_sha256(
    turn: TrainingDotReturn, *, source_sha: str, case_sha256: str, rubric_sha256: str,
    payload_sha256: str, dot_target_sha256: str, account_id: str | None, route_generation: int,
    blind_map_sha256: str, not_before: int, authority: TrainingGradeAuthority,
    owner_room: TrainingOwnerRoomIdentity | None = None,
) -> str:
    """Stable before the click: no future document or USER turn is invented."""
    _require(
        type(turn) is TrainingDotReturn and type(authority) is TrainingGradeAuthority
        and _hex(source_sha, 40) and all(_hex(value) for value in (
            case_sha256, rubric_sha256, payload_sha256, dot_target_sha256, blind_map_sha256,
            authority.allowed_signers_sha256, authority.ssh_keygen_sha256,
        ))
        and (owner_room is not None
             or type(account_id) is str and 0 < len(account_id) <= 256 and account_id.isascii())
        and type(authority.principal) is str and 0 < len(authority.principal) <= 256
        and authority.principal.isascii()
        and type(route_generation) is int and route_generation > 0
        and type(not_before) is int and not_before >= 0
    )
    identity = account_id if owner_room is None else training_identity_fields(account_id, owner_room)
    schema = "TrainingNativeAttempt.v1" if owner_room is None else "TrainingNativeRoomAttempt.v1"
    return sha256(canonical([
        schema, turn.request_manifest(), source_sha, case_sha256, rubric_sha256,
        payload_sha256, dot_target_sha256, identity, route_generation, blind_map_sha256,
        not_before, authority.principal, authority.allowed_signers_sha256, authority.ssh_keygen_sha256,
    ])).hexdigest()


def native_offer_manifest(
    turn: TrainingDotReturn, *, message: str, source_sha: str, case_sha256: str,
    rubric_sha256: str, dot_target_sha256: str, account_id: str | None, route_generation: int,
    baseline_slot: int, blind_map_nonce: str, not_before: int, authority: TrainingGradeAuthority,
    owner_room: TrainingOwnerRoomIdentity | None = None,
) -> tuple[str, str]:
    """Derive exact payload and manifest without verifying a grant or starting a run."""
    if not (type(turn) is TrainingDotReturn and type(message) is str and message.isascii()
            and 0 < len(message) <= 8192 and turn.matches_request(message)
            and type(baseline_slot) is int and baseline_slot in (0, 1) and _hex(blind_map_nonce)):
        raise ValueError("TRAINING_ADMISSION_UNVERIFIED")
    payload = sha256(message.encode("ascii")).hexdigest()
    blind = sha256(canonical(["TrainingBlindArmMapping.v1", turn.round_id, list(turn.artifact_refs),
                              baseline_slot, blind_map_nonce])).hexdigest()
    manifest = native_manifest_sha256(
        turn, source_sha=source_sha, case_sha256=case_sha256, rubric_sha256=rubric_sha256,
        payload_sha256=payload, dot_target_sha256=dot_target_sha256, account_id=account_id,
        route_generation=route_generation, blind_map_sha256=blind, not_before=not_before,
        authority=authority, owner_room=owner_room,
    )
    return payload, manifest


def _require(condition):
    if not condition:
        raise ValueError("TRAINING_GRADE_REJECTED")


def _pinned_file(path, expected, limit):
    _require(isinstance(path, Path) and path.is_absolute() and _hex(expected) and not path.is_symlink())
    for part in (path, *path.parents):
        _require(not part.is_symlink() and not (getattr(part.lstat(), "st_file_attributes", 0) & 0x400))
    _require(path.is_file())
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    _require(0 < len(raw) <= limit and sha256(raw).hexdigest() == expected)
    return raw


def _verify_grader(body, signature, authority):
    _require(type(authority) is TrainingGradeAuthority and type(authority.principal) is str
             and re.fullmatch(r"training-grader-[a-z0-9-]{1,48}", authority.principal) is not None
             and type(signature) is str and 40 <= len(signature) <= 16384)
    signers = _pinned_file(authority.allowed_signers, authority.allowed_signers_sha256, 8192)
    row = signers.decode("ascii").splitlines()
    _require(len(row) == 1)
    columns = row[0].split()
    _require(len(columns) == 3 and columns[:2] == [authority.principal, "ssh-ed25519"])
    _pinned_file(authority.ssh_keygen, authority.ssh_keygen_sha256, 16 * 1024 * 1024)
    # Verify using the exact checked public policy bytes, not the original
    # mutable file. Binary path remains an operator-managed trusted location.
    with TemporaryDirectory(prefix="training-grade-policy-") as folder:
        snapshot = Path(folder) / "allowed_signers"
        snapshot.write_bytes(signers)
        namespace = ROOM_GRADE_NAMESPACE if body["schema"] == _ROOM_GRADE_SCHEMA else GRADE_NAMESPACE
        verify_signature(body, signature, snapshot, authority.principal, namespace, authority.ssh_keygen)


def _receipt_window(body, not_before, *, resume):
    issued, expires = body["issued_at"], body["expires_at"]
    now = int(time.time())
    _require(type(not_before) is int and type(issued) is int and type(expires) is int
             and 0 <= not_before <= issued <= now and (resume or now < expires)
             and 1 <= expires - issued <= _MAX_GRADE_SECONDS)


def _exact_grade_binding(pilot, witness, scope, authority):
    _require(type(pilot) is TrainingPilot and type(scope) is TrainingGradeScope
             and type(scope.turn) is TrainingDotReturn and type(authority) is TrainingGradeAuthority
             and type(witness) is DotTrainingOutcomeWitness and witness.verified_by_doorbell
             and type(scope.baseline_slot) is int and scope.baseline_slot in (0, 1)
             and _hex(scope.source_sha, 40) and all(_hex(v) for v in (
                 scope.case_sha256, scope.rubric_sha256, scope.document,
                 scope.payload_sha256, scope.dot_target_sha256, scope.blind_map_nonce,
             )))
    room = witness.training_room_scope
    if scope.owner_room is None:
        _require(room is None)
        identity = {"account_id": scope.account_id}
    else:
        _require(type(room) is TrainingRoomTurnScope and room.source_sha == scope.source_sha
                 and scope.account_id is None and witness.account_id is None
                 and scope.owner_room == TrainingOwnerRoomIdentity(room.native_run_sha256, room.anchor.commitment)
                 and room.anchor.target_sha256 == scope.dot_target_sha256)
        identity = training_identity_fields(scope.account_id, scope.owner_room)
    request = pilot.request_for_round(scope.turn.round_id)
    _require(request is not None and witness.expected == scope.turn
             and (witness.payload_sha256, witness.dot_target_sha256, witness.account_id,
                  witness.document, witness.turn_ref) == (
                 scope.payload_sha256, scope.dot_target_sha256, scope.account_id,
                 scope.document, scope.user_turn_ref,
             ) and type(witness.assistant_bytes) is bytes
             and len(witness.assistant_bytes) <= scope.turn.response_max_bytes)
    outcome, exact_bytes, output_sha256 = _parse_training_dot_outcome(
        witness.assistant_bytes.decode("utf-8"), scope.turn,
    )
    _require(exact_bytes == witness.assistant_bytes and output_sha256 == witness.assistant_sha256
             and outcome == witness.outcome)
    return {
        "source_sha": scope.source_sha, "round_id": request.round_id,
        "case_ref": request.case_ref, "case_sha256": scope.case_sha256,
        "rubric": request.rubric, "rubric_sha256": scope.rubric_sha256,
        "blind_mapping_sha256": scope.blind_mapping_sha256(),
        "request_sha256": scope.turn.request_sha256, "reservation_id": scope.turn.reservation_id,
        "payload_sha256": scope.payload_sha256, "dot_target_sha256": scope.dot_target_sha256,
        **identity, "document": scope.document,
        "user_turn_ref": scope.user_turn_ref, "assistant_turn_ref": witness.assistant_turn_ref,
        "assistant_sha256": output_sha256,
        "artifacts": [{"artifact_ref": ref, "sha256": artifact_sha}
                      for ref, artifact_sha in zip(scope.turn.artifact_refs, outcome.artifact_digests)],
    }


def _ordered_grade_artifacts(witness, artifacts):
    _require(type(witness) is DotTrainingOutcomeWitness and witness.verified_by_doorbell
             and type(artifacts) is tuple and len(artifacts) == 2
             and all(type(value) is bytes and 0 < len(value) <= 1024 * 1024 for value in artifacts)
             and tuple(sha256(value).hexdigest() for value in artifacts)
                 == witness.outcome.artifact_digests
             and (witness.expected.outcome_version == 1
                  or artifacts == witness.outcome.artifact_bytes))


def _grade_scores(scores):
    _require(type(scores) is list and len(scores) == 2 and all(type(v) is int and 0 <= v <= 100 for v in scores))


def _grade_for(pilot, raw, witness, scope, authority, *, resume):
    _require(type(raw) is bytes)
    binding = _exact_grade_binding(pilot, witness, scope, authority)
    envelope = decode(raw, _MAX_WIRE)
    shape(envelope, "body signature_b64")
    _require(raw == canonical(envelope))
    body = envelope["body"]
    shape(body, "schema grader_principal receipt_id issued_at expires_at binding scores critical_failure")
    schema = _GRADE_SCHEMA if scope.owner_room is None else _ROOM_GRADE_SCHEMA
    _require(body["schema"] == schema and body["grader_principal"] == authority.principal
             and _hex(body["receipt_id"]) and type(body["critical_failure"]) is bool)
    _receipt_window(body, scope.not_before, resume=resume)
    _require(body["binding"] == binding)
    scores = body["scores"]
    _grade_scores(scores)
    # The learner's opaque receipt hint is neither a grade nor a veto.
    _verify_grader(body, envelope["signature_b64"], authority)
    _receipt_window(body, scope.not_before, resume=resume)
    # Scores are a bounded pilot-routing input. No claim of better decisions,
    # generalization, or promotion can be made by this acceptance seam.
    ledger_grade_id = sha256(canonical([
        GRADE_NAMESPACE if scope.owner_room is None else ROOM_GRADE_NAMESPACE,
        authority.allowed_signers_sha256, body,
    ])).hexdigest()
    return FinalGrade(binding["round_id"], binding["rubric"], ledger_grade_id,
                      scores[scope.baseline_slot], scores[1 - scope.baseline_slot], body["critical_failure"])


def accept_signed_dot_grade(pilot, raw, *, witness, scope, authority, resume=False) -> Step:
    """Native grade-ingress seam; not itself enabled or callable by an external service.

    Restore may reverify an old receipt only through the ledger's exact
    previously accepted witness, never via fresh acceptance or Send replay.
    """
    if type(resume) is not bool:
        return Step.GRADE_REJECTED
    try:
        grade = _grade_for(pilot, raw, witness, scope, authority, resume=resume)
    except (Denied, OSError, ValueError, RecursionError):
        return Step.GRADE_REJECTED
    if resume:
        return pilot.resume_after_verified_grade(grade)
    return pilot.accept_verified_grade(grade)


def _supervisor_grade_for(pilot, raw, *, witness, scope, authority, artifacts,
                          revalidate, manifest_sha256, resume):
    _require(callable(revalidate) and _hex(manifest_sha256))
    _ordered_grade_artifacts(witness, artifacts)
    revalidate()
    grade = _grade_for(pilot, raw, witness, scope, authority, resume=resume)
    revalidate()
    return grade


def accept_supervisor_training_grade(pilot, raw, *, witness, scope, authority,
                                     artifacts, revalidate, manifest_sha256) -> Step:
    """Observe and admit the independently signed grade; never reserve a successor."""
    try:
        grade = _supervisor_grade_for(
            pilot, raw, witness=witness, scope=scope, authority=authority, artifacts=artifacts,
            revalidate=revalidate, manifest_sha256=manifest_sha256, resume=False,
        )
    except (Denied, OSError, ValueError, RecursionError):
        return Step.GRADE_REJECTED
    return pilot.accept_verified_grade(
        grade, defer_successor=True, native_manifest_sha256=manifest_sha256,
    )


def accept_supervisor_training_final_grade(pilot, raw, *, witness, scope, authority,
                                             artifacts, revalidate, manifests,
                                             same_file, readback_guard) -> Step:
    """Protected final original: authenticate, atomically record grade and Pause."""
    try:
        _require(type(manifests) is tuple and len(manifests) == 2 and all(_hex(x) for x in manifests)
                 and manifests[0] != manifests[1])
        grade = _supervisor_grade_for(
            pilot, raw, witness=witness, scope=scope, authority=authority, artifacts=artifacts, revalidate=revalidate,
            manifest_sha256=manifests[1], resume=False,
        )
    except (Denied, OSError, ValueError, RecursionError):
        return Step.GRADE_REJECTED
    # Raw bytes are immutable and already signature-verified; check their
    # freshness again after the ledger acquires its writer lock, not only
    # during the earlier external signature verification.
    body = decode(raw, _MAX_WIRE)["body"]

    def check_freshness():
        _receipt_window(body, scope.not_before, resume=False)

    return pilot.accept_final_native_grade(
        grade, manifests=manifests, native_origin=(scope.document, scope.user_turn_ref),
        revalidate=revalidate, check_freshness=check_freshness,
        same_file=same_file, readback_guard=readback_guard,
    )


def resume_supervisor_training_successor(
    pilot, raw, *, witness, scope, authority, artifacts, revalidate,
    route_generation: int, successor_manifest_sha256: str,
) -> Step:
    """Explicit, protected caller path. Reconcile the exact accepted grade only."""
    try:
        _require(type(scope) is TrainingGradeScope and _hex(successor_manifest_sha256))
        original_manifest = native_manifest_sha256(
            scope.turn, source_sha=scope.source_sha, case_sha256=scope.case_sha256,
            rubric_sha256=scope.rubric_sha256, payload_sha256=scope.payload_sha256,
            dot_target_sha256=scope.dot_target_sha256, account_id=scope.account_id,
            route_generation=route_generation, blind_map_sha256=scope.blind_mapping_sha256(),
            not_before=scope.not_before, authority=authority, owner_room=scope.owner_room,
        )
        _require(original_manifest != successor_manifest_sha256)
        grade = _supervisor_grade_for(
            pilot, raw, witness=witness, scope=scope, authority=authority, artifacts=artifacts,
            revalidate=revalidate, manifest_sha256=original_manifest, resume=True,
        )
    except (Denied, OSError, ValueError, RecursionError):
        return Step.GRADE_REJECTED
    # The ledger transaction checks the original document/USER and exact
    # accepted receipt, pause and single winner before reserving new bytes.
    return pilot.resume_after_verified_grade(
        grade, native_manifest_sha256=successor_manifest_sha256,
        original_manifest_sha256=original_manifest,
        native_origin=(scope.document, scope.user_turn_ref),
    )


def _grade_receipt_body(
    *, binding, grader_principal, receipt_id, issued_at, expires_at, scores, critical_failure,
):
    _require(type(scores) is tuple and type(critical_failure) is bool and _hex(receipt_id))
    bounded_scores = list(scores)
    _grade_scores(bounded_scores)
    return {
        "schema": _ROOM_GRADE_SCHEMA if "owner_room" in binding else _GRADE_SCHEMA,
        "grader_principal": grader_principal,
        "receipt_id": receipt_id, "issued_at": issued_at, "expires_at": expires_at,
        "binding": binding, "scores": bounded_scores, "critical_failure": critical_failure,
    }
