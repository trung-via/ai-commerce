"""Private, separately enrolled Human approval for one frozen Training pilot.

This boundary is not a HostOps operation, registration, enrollment, browser
capability, or grade. Only a protected owner composition may supply its
operator-managed public pins. Neither the plan nor the envelope supplies them.
"""
from dataclasses import dataclass
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from ai_commerce.hostops_v3.auth import verify_signature
from ai_commerce.hostops_v3.contract import Denied, canonical, decode, shape
from .training_identity import TrainingOwnerRoomIdentity, training_identity_fields
from .training_grade import TrainingGradeAuthority, _hex, _pinned_file

_NAMESPACE = "training-v2-owner-admission@ai-commerce"
_SCHEMA = "TrainingNativeOwnerAdmission.v1"
_ROOM_NAMESPACE = "training-v2-owner-room-admission@ai-commerce"
_ROOM_SCHEMA = "TrainingNativeOwnerAdmissionRoom.v1"
OWNER_LOCAL_TRUE_FLAT = "OWNER_LOCAL_TRUE_FLAT"
ISOLATED_ACCOUNT = "ISOLATED_ACCOUNT"
_LOCAL_ROOM_SCHEMA = "TrainingNativeOwnerAdmissionRoom.v2"


@dataclass(frozen=True, repr=False)
class TrainingOwnerEnrollment:
    owner_principal: str
    public_signer: Path
    public_signer_sha256: str
    ssh_keygen: Path
    ssh_keygen_sha256: str
    independent_grader_principal: str
    independent_grader_policy_sha256: str
    trust_mode: str = ISOLATED_ACCOUNT


@dataclass(frozen=True, repr=False)
class TrainingLaunchBinding:
    """Supply only from revalidated protected Supervisor custody."""
    source_sha: str
    launch_instance: str
    windows_sid: str
    account_id: str | None
    route_generation: int
    dot_target_sha256: str
    owner_room: TrainingOwnerRoomIdentity | None = None


def prepare_training_admission_body(
    enrollment: TrainingOwnerEnrollment, launch: TrainingLaunchBinding,
    manifests: tuple[str, str], grader: TrainingGradeAuthority, *,
    issued_at: int, expires_at: int, now: int,
) -> dict:
    """Create an unsigned proposal from protected caller-supplied bindings.

    This is not a grant or a Start. It performs no file access, signing,
    enrollment, native operation, or mutation. Only a separately authenticated
    owner may sign this exact body, and the usual verifier still checks the
    enrolled public pins and actual signature before any effect.
    """
    try:
        if not (
            type(enrollment) is TrainingOwnerEnrollment
            and type(launch) is TrainingLaunchBinding and type(grader) is TrainingGradeAuthority
            and grader.principal == enrollment.independent_grader_principal
            and grader.allowed_signers_sha256 == enrollment.independent_grader_policy_sha256
            and grader.ssh_keygen == enrollment.ssh_keygen
            and grader.ssh_keygen_sha256 == enrollment.ssh_keygen_sha256
            and type(manifests) is tuple and len(manifests) == 2
            and all(_hex(m) for m in manifests) and manifests[0] != manifests[1]
            and _hex(launch.source_sha, 40) and _hex(launch.dot_target_sha256)
            and type(launch.route_generation) is int and launch.route_generation > 0
            and type(launch.launch_instance) is str
            and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", launch.launch_instance)
            and type(launch.windows_sid) is str and re.fullmatch(r"S-1-(?:[0-9]+-){1,14}[0-9]+", launch.windows_sid)
            and type(enrollment.owner_principal) is str
            and re.fullmatch(r"training-owner-[a-z0-9-]{1,48}", enrollment.owner_principal)
            and type(enrollment.independent_grader_principal) is str
            and re.fullmatch(r"training-grader-[a-z0-9-]{1,48}", enrollment.independent_grader_principal)
            and _hex(enrollment.public_signer_sha256)
            and _hex(enrollment.independent_grader_policy_sha256)
            and enrollment.public_signer_sha256 != enrollment.independent_grader_policy_sha256
        ):
            raise ValueError
        if not (type(now) is int and type(issued_at) is int and type(expires_at) is int
                and 0 <= issued_at <= now < expires_at and expires_at - issued_at <= 3600):
            raise ValueError
        identity = training_identity_fields(launch.account_id, launch.owner_room)
        if enrollment.trust_mode not in (ISOLATED_ACCOUNT, OWNER_LOCAL_TRUE_FLAT) or (
                enrollment.trust_mode == OWNER_LOCAL_TRUE_FLAT and launch.owner_room is None):
            raise ValueError
        local = enrollment.trust_mode == OWNER_LOCAL_TRUE_FLAT
        return {
            "schema": _LOCAL_ROOM_SCHEMA if local else (_SCHEMA if launch.owner_room is None else _ROOM_SCHEMA), "owner_principal": enrollment.owner_principal,
            "issued_at": issued_at, "expires_at": expires_at,
            "binding": {
                **({"trust_mode": OWNER_LOCAL_TRUE_FLAT} if local else {}),
                "source_sha": launch.source_sha, "launch_instance": launch.launch_instance,
                "windows_sid": launch.windows_sid, **identity,
                "route_id": "decision-project", "route_generation": launch.route_generation,
                "dot_target_sha256": launch.dot_target_sha256, "manifests": list(manifests),
                "grader_principal": enrollment.independent_grader_principal,
                "grader_policy_sha256": enrollment.independent_grader_policy_sha256,
            },
        }
    except (ValueError, TypeError, KeyError):
        raise ValueError("TRAINING_ADMISSION_UNVERIFIED") from None


def verify_training_admission(
    raw: bytes, enrollment: TrainingOwnerEnrollment, launch: TrainingLaunchBinding,
    manifests: tuple[str, str], grader: TrainingGradeAuthority, *, now: int,
) -> None:
    """Check exact grant and dependencies; no reserve, token minting, or effects."""
    try:
        if type(raw) is not bytes:
            raise ValueError
        envelope = decode(raw, 24576)
        shape(envelope, "body signature_b64")
        body = envelope["body"]
        shape(body, "schema owner_principal issued_at expires_at binding")
        expected = prepare_training_admission_body(
            enrollment, launch, manifests, grader, issued_at=body["issued_at"],
            expires_at=body["expires_at"], now=now,
        )
        if raw != canonical(envelope) or canonical(body) != canonical(expected):
            raise ValueError
        namespace = _NAMESPACE if launch.owner_room is None else _ROOM_NAMESPACE
        public = _pinned_file(enrollment.public_signer, enrollment.public_signer_sha256, 8192)
        grader_public = _pinned_file(grader.allowed_signers, grader.allowed_signers_sha256, 8192)

        def public_key(pin: bytes, principal: str) -> str:
            rows = pin.decode("ascii").splitlines()
            columns = rows[0].split() if len(rows) == 1 else ()
            if len(columns) != 3 or columns[:2] != [principal, "ssh-ed25519"]:
                raise ValueError
            return columns[2]

        if public_key(public, enrollment.owner_principal) == public_key(grader_public, grader.principal):
            raise ValueError
        _pinned_file(enrollment.ssh_keygen, enrollment.ssh_keygen_sha256, 16 * 1024 * 1024)
        with TemporaryDirectory(prefix="training-owner-policy-") as folder:
            frozen_policy = Path(folder) / "allowed_signers"
            frozen_policy.write_bytes(public)
            verify_signature(body, envelope["signature_b64"], frozen_policy,
                             enrollment.owner_principal, namespace, enrollment.ssh_keygen)
    except (Denied, ValueError, TypeError, OSError, KeyError):
        raise ValueError("TRAINING_ADMISSION_UNVERIFIED") from None
