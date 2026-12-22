"""Private operator transcript verification. Never enroll, sign, Start or send."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from ai_commerce.hostops_v3.auth import verify_signature
from ai_commerce.hostops_v3.contract import Denied, canonical, decode, shape
from .training_identity import training_identity_fields
from .training_admission import (TrainingLaunchBinding, TrainingOwnerEnrollment, verify_training_admission,
                                 ISOLATED_ACCOUNT, OWNER_LOCAL_TRUE_FLAT)
from .training_grade import TrainingGradeAuthority, _pinned_file
from .training_verifier_custody import windows_training_verifier_custody

_READY = "training-v2-independent-grader-ready@ai-commerce"
_START = "training-v2-attended-owner-start@ai-commerce"
_LIMIT = 24576
_SID = re.compile(r"S-1-(?:[0-9]+-){1,14}[0-9]+\Z")


def check(ok):
    if not ok:
        raise ValueError("TRAINING_OPERATOR_HANDOFF_UNVERIFIED")


def hx(value, length=64):
    return type(value) is str and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None


def digest(raw):
    return sha256(raw).hexdigest()


@dataclass(frozen=True, repr=False)
class OperatorChallenge:
    launch: TrainingLaunchBinding
    run_sha256: str
    plan_sha256: str
    paused_sha256: str
    manifests: tuple[str, str]
    grant_sha256: str
    grader_sid: str
    nonce: str
    issued_at: int
    expires_at: int
    trust_mode: str = ISOLATED_ACCOUNT


@dataclass(frozen=True, repr=False)
class GraderProcess:
    sid: str
    session: int
    pid: int
    created_filetime: int
    image_sha256: str
    elevated: bool


@dataclass(frozen=True, repr=False)
class VerifiedOperatorStart:
    scope: OperatorChallenge
    challenge_sha256: str
    start_sha256: str
    ready_sha256: str


def challenge_body(scope: OperatorChallenge, now: int) -> dict:
    check(type(scope) is OperatorChallenge and type(scope.launch) is TrainingLaunchBinding)
    launch = scope.launch
    check(hx(launch.source_sha, 40) and hx(launch.dot_target_sha256)
          and type(launch.launch_instance) is str
          and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", launch.launch_instance)
          and type(launch.route_generation) is int and launch.route_generation > 0
          and all(type(x) is str and _SID.fullmatch(x) for x in (launch.windows_sid, scope.grader_sid))
          and ((scope.trust_mode == ISOLATED_ACCOUNT and launch.windows_sid != scope.grader_sid)
               or (scope.trust_mode == OWNER_LOCAL_TRUE_FLAT and launch.owner_room is not None
                   and launch.windows_sid == scope.grader_sid))
          and all(hx(x) for x in (scope.run_sha256, scope.plan_sha256, scope.paused_sha256,
                                  scope.grant_sha256, scope.nonce))
          and type(scope.manifests) is tuple and len(scope.manifests) == 2
          and all(hx(x) for x in scope.manifests) and scope.manifests[0] != scope.manifests[1]
          and all(type(x) is int for x in (now, scope.issued_at, scope.expires_at))
          and 0 <= scope.issued_at <= now < scope.expires_at <= scope.issued_at + 900)
    identity = training_identity_fields(launch.account_id, launch.owner_room)
    check(launch.owner_room is None or launch.owner_room.native_run_sha256 == scope.run_sha256)
    schema = "TrainingOperatorChallenge.v1" if launch.owner_room is None else "TrainingRoomOperatorChallenge.v1"
    if scope.trust_mode == OWNER_LOCAL_TRUE_FLAT:
        schema = "TrainingRoomOperatorChallenge.v2"
    return {"schema":schema, **({"trust_mode":scope.trust_mode} if scope.trust_mode == OWNER_LOCAL_TRUE_FLAT else {}),
            "run_sha256":scope.run_sha256,
            "source_sha":launch.source_sha, "instance":launch.launch_instance,
            "owner_sid":launch.windows_sid, **identity, "route_id":"decision-project",
            "route_generation":launch.route_generation, "dot_target_sha256":launch.dot_target_sha256,
            "plan_sha256":scope.plan_sha256, "paused_sha256":scope.paused_sha256,
            "manifests":list(scope.manifests), "grant_sha256":scope.grant_sha256,
            "grader_sid":scope.grader_sid, "nonce":scope.nonce,
            "issued_at":scope.issued_at, "expires_at":scope.expires_at}


def ready_body(scope, process, *, owner_session, principal, now):
    commitment = digest(canonical(challenge_body(scope, now)))
    check(type(process) is GraderProcess and type(owner_session) is int and owner_session > 0
          and type(process.session) is int and 0 < process.session <= 0xffffffff
          and ((owner_session == process.session) if scope.trust_mode == OWNER_LOCAL_TRUE_FLAT
               else owner_session != process.session) and process.sid == scope.grader_sid
          and process.elevated is False and type(process.pid) is int and 0 < process.pid <= 0xffffffff
          and type(process.created_filetime) is int and 0 < process.created_filetime < 2**63
          and hx(process.image_sha256) and principal == "training-grader-hostops-01")
    return {"schema":"TrainingIndependentGraderReady.v1", "challenge_sha256":commitment,
            "grader_principal":principal, "process":{"sid":process.sid, "session":process.session,
            "pid":process.pid, "created_filetime":process.created_filetime, "image_sha256":process.image_sha256}}


def start_body(scope, *, ready, principal, now):
    commitment = digest(canonical(challenge_body(scope, now)))
    check(type(ready) is bytes and 0 < len(ready) <= _LIMIT
          and type(principal) is str and re.fullmatch(r"training-owner-[a-z0-9-]{1,48}", principal))
    return {"schema":"TrainingAttendedOwnerStart.v1", "challenge_sha256":commitment,
            "admission_sha256":scope.grant_sha256, "ready_sha256":digest(ready), "owner_principal":principal}


def _verify(raw, body, signer, sha, identity, namespace, exe):
    check(type(raw) is bytes)
    env = decode(raw, _LIMIT)
    shape(env, "body signature_b64")
    check(raw == canonical(env) and canonical(body) == canonical(env["body"]))
    public = _pinned_file(signer, sha, 8192)
    with TemporaryDirectory(prefix="training-operator-signers-") as tmp:
        path = Path(tmp) / "allowed_signers"
        path.write_bytes(public)
        verify_signature(body, env["signature_b64"], path, identity, namespace, exe)


def verify_operator_start(scope, *, grant, ready, start, owner, grader, observed_grader,
                          owner_session, revalidate, now):
    """Only protected caller can obtain observations; transcript is not a CAS permit."""
    try:
        check(type(owner) is TrainingOwnerEnrollment and type(grader) is TrainingGradeAuthority
              and type(scope) is OperatorChallenge and owner.trust_mode == scope.trust_mode
              and type(grant) is bytes
              and digest(grant) == scope.grant_sha256 and callable(revalidate) and callable(now))
        revalidate()
        with windows_training_verifier_custody(owner.ssh_keygen, owner.ssh_keygen_sha256) as exe:
            check(exe == grader.ssh_keygen and owner.ssh_keygen_sha256 == grader.ssh_keygen_sha256)
            verify_training_admission(grant, owner, scope.launch, scope.manifests, grader, now=now())
            r = ready_body(scope, observed_grader, owner_session=owner_session, principal=grader.principal, now=now())
            _verify(ready, r, grader.allowed_signers, grader.allowed_signers_sha256, grader.principal, _READY, exe)
            revalidate()
            s = start_body(scope, ready=ready, principal=owner.owner_principal, now=now())
            _verify(start, s, owner.public_signer, owner.public_signer_sha256, owner.owner_principal, _START, exe)
            revalidate()
            verify_training_admission(grant, owner, scope.launch, scope.manifests, grader, now=now())
            challenge_body(scope, now())
            revalidate()
        return VerifiedOperatorStart(scope, s["challenge_sha256"], digest(start), digest(ready))
    except (Denied, OSError, ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("TRAINING_OPERATOR_HANDOFF_UNVERIFIED") from None
