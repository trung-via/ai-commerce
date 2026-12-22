"""Private independent grader operator. No Chrome or learner access.

Installed caller supplies the already pinned separate Windows profile and must
verify its protected source/imports before invoking. Never exports a key,
starts a service, enrolls credentials, retries a signature, or runs a third
round.
"""
from base64 import b64decode, b64encode
from hashlib import sha256
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time

from ai_commerce.hostops_v3.auth import child_environment
from ai_commerce.hostops_v3.contract import canonical, decode, shape
from .training_admission import TrainingOwnerEnrollment, OWNER_LOCAL_TRUE_FLAT
from .training_grade import GRADE_NAMESPACE, ROOM_GRADE_NAMESPACE, TrainingGradeAuthority, _pinned_file, _verify_grader
from .training_objective_grader import prepare_operator_grade_body
from .training_operator_exchange import hold_directional_slot, hold_operator_slot, _LOCAL_DIRECTORY
from .training_operator_native import installed_local_grader_sid
from .training_operator_protocol import (
    OperatorChallenge, GraderProcess, _READY, check, challenge_body, ready_body, verify_operator_start,
)
from .training_verifier_custody import windows_training_verifier_custody


def _signed_once(body, *, namespace, authority, public, private_directory, before):
    """Only a pre-existing signer under this grader SID; no key file is read."""
    check(type(authority) is TrainingGradeAuthority and type(body) is dict
          and namespace in (_READY, GRADE_NAMESPACE, ROOM_GRADE_NAMESPACE) and callable(before)
          and isinstance(private_directory, Path) and private_directory.is_absolute())
    before()
    # Windows OpenSSH uses this user's own existing agent for the public key.
    # No supplied socket or environment override can redirect to the Owner.
    policy = _pinned_file(authority.allowed_signers, authority.allowed_signers_sha256, 8192)
    row = policy.decode("ascii").splitlines()
    parts = row[0].split() if len(row) == 1 else []
    check(len(parts) == 3 and parts[:2] == [authority.principal, "ssh-ed25519"])
    _check_public(public, parts[1:])
    with windows_training_verifier_custody(authority.ssh_keygen, authority.ssh_keygen_sha256) as exe:
        with TemporaryDirectory(prefix="training-grader-sign-", dir=private_directory) as folder:
            message = Path(folder) / "body"
            message.write_bytes(canonical(body))
            before()
            _check_public(public, parts[1:])
            # The public-key form of -Y sign requires the existing isolated
            # agent. No dialog or password/secret input is collected here.
            command = [str(exe), "-Y", "sign", "-f", str(public), "-n", namespace, str(message)]
            proc = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                  timeout=15, check=False, env=child_environment())
            check(proc.returncode == 0)
            before()
            signature = message.with_suffix(".sig")
            check(signature.is_file() and not signature.is_symlink() and 20 <= signature.stat().st_size <= 12288)
            data = signature.read_bytes()
            check(20 <= len(data) <= 12288)
    before()
    return canonical({"body":body, "signature_b64":b64encode(data).decode("ascii")})


def _check_public(public, expected):
    check(isinstance(public, Path) and public.is_absolute() and public.name == "training-grader.pub"
          and public.is_file() and not public.is_symlink() and public.stat().st_size <= 8192)
    raw = public.read_bytes()
    fields = raw.decode("ascii").split()
    check(len(raw) <= 8192 and len(fields) == 2 and fields == expected)


def _decode_request(raw, *, challenge_commitment, index, manifest, case, rubric, round_id):
    request = decode(raw, 65536)
    shape(request, "schema challenge_sha256 index manifest_sha256 binding arms_b64 not_before")
    check(raw == canonical(request) and request["schema"] == "TrainingOperatorGradeRequest.v1"
          and request["challenge_sha256"] == challenge_commitment and request["index"] == index
          and type(request["index"]) is int and request["manifest_sha256"] == manifest
          and type(request["binding"]) is dict and request["binding"].get("case_sha256") == case
          and request["binding"].get("rubric_sha256") == rubric
          and request["binding"].get("round_id") == round_id
          and type(request["arms_b64"]) is list and len(request["arms_b64"]) == 2
          and all(type(arm) is str and 0 < len(arm) <= 11000 for arm in request["arms_b64"])
          and type(request["not_before"]) is int)
    arms = tuple(b64decode(arm, validate=True) for arm in request["arms_b64"])
    check(all(0 < len(arm) <= 8192 for arm in arms))
    return canonical(request["binding"]), arms, request["not_before"]


def run_attended_grader(*, scope: OperatorChallenge, process: GraderProcess, owner_session: int,
                       owner: TrainingOwnerEnrollment, grader: TrainingGradeAuthority, pinned_rounds: tuple,
                       public: Path, private_directory: Path, revalidate, now=time.time, config=None, repository_root=None):
    """One READY and at most two grades; caller owns installed role/custody.

    pinned_rounds is two independently frozen tuples (round_id, case SHA,
    rubric SHA, oracle bytes). Internal launcher only; no arbitrary operator
    input or in-band inference can select the role, oracle or signer.
    """
    from ai_commerce.hostops_v3.security import windows_identity
    from ai_commerce.remote.chrome_acquisition import _enrollment_operator, _current_process_session

    check(os.name == "nt" and type(scope) is OperatorChallenge and type(process) is GraderProcess
          and process.pid == os.getpid() and type(grader) is TrainingGradeAuthority
          and type(owner) is TrainingOwnerEnrollment
          and type(pinned_rounds) is tuple and len(pinned_rounds) == 2
          and all(type(p) is tuple and len(p) == 4 for p in pinned_rounds)
          and pinned_rounds[0][0] != pinned_rounds[1][0]
          and callable(revalidate) and callable(now))
    attended = _enrollment_operator(attended=True)
    local = scope.trust_mode == OWNER_LOCAL_TRUE_FLAT
    check(owner.trust_mode == scope.trust_mode and attended[2] == scope.grader_sid == process.sid
          and attended[1] == process.session and process.elevated is False)
    if local:
        check(process.session == owner_session and isinstance(config, Path)
              and config == attended[0] / "AI-Commerce" / "WakeHub" / "runtime-config.json"
              and private_directory.parent == config.parent / _LOCAL_DIRECTORY
              and public == private_directory / "training-grader.pub")
    else:
        check(process.session != owner_session
              and private_directory == attended[0] / "AI-Commerce" / "TrainingGrader"
              and public == private_directory / "training-grader.pub")
    commit = sha256(canonical(challenge_body(scope, int(now())))).hexdigest()

    def guard():
        revalidate()  # trusted launcher revalidates signed admission and installed release
        check(windows_identity() == (scope.grader_sid, False)
              and _current_process_session() == process.session and os.getpid() == process.pid
              and sha256(canonical(challenge_body(scope, int(now())))).hexdigest() == commit)

    def effect_guard():
        guard()
        if not local:
            check(installed_local_grader_sid(require_standard=True) == scope.grader_sid)
        guard()

    def exchange(direction, slot):
        args = dict(run_sha256=scope.run_sha256, owner_sid=scope.launch.windows_sid,
                    grader_sid=scope.grader_sid, direction=direction, slot=slot, revalidate=guard)
        if local:
            return hold_operator_slot(trust_mode=scope.trust_mode, config=config,
                repository_root=repository_root, role="grader", **args)
        return hold_directional_slot(**args)

    guard()
    with exchange("owner", "challenge") as channel, channel.read(24576) as challenge:
        check(type(challenge) is bytes and sha256(challenge).hexdigest() == commit)
    with exchange("owner", "admission") as channel, channel.read(24576) as grant:
        check(type(grant) is bytes and sha256(grant).hexdigest() == scope.grant_sha256)

    # An already-visible READY prevents signing or replay after restart.
    with exchange("grader", "ready") as channel:
        with channel.read(24576) as prior:
            check(prior is None)
        body = ready_body(scope, process, owner_session=owner_session, principal=grader.principal, now=int(now()))
        signed_ready = _signed_once(body, namespace=_READY, authority=grader, public=public,
                                    private_directory=private_directory, before=effect_guard)
        effect_guard()
        channel.publish_new(signed_ready)

    # READY only says that the enrolled producer is available under its own
    # credentials. A request file alone must never spend a grade signature
    # or expose rubric behavior before the independent Human signs START.
    def verify_start(raw):
        return verify_operator_start(
            scope, grant=grant, ready=signed_ready, start=raw, owner=owner, grader=grader,
            observed_grader=process, owner_session=owner_session, revalidate=guard, now=lambda: int(now()),
        )

    start_deadline = time.monotonic() + min(900, max(0, scope.expires_at - now()))
    while True:
        guard()
        check(time.monotonic() < start_deadline)
        with exchange("owner","start") as channel, channel.read(24576) as start:
            if start is not None:
                approved = verify_start(start)
                break
        time.sleep(0.5)

    def grade_guard():
        effect_guard()
        for direction, slot, expected in (
            ("owner","challenge",challenge), ("owner","admission",grant), ("grader","ready",signed_ready),
            ("owner","start",start),
        ):
            with exchange(direction,slot) as channel, channel.read(24576) as current:
                check(current == expected)
        check(approved.scope == scope and approved.start_sha256 == sha256(start).hexdigest())
        effect_guard()

    for idx, (round_id, case, rubric, oracle) in enumerate(pinned_rounds, 1):
        while True:
            grade_guard()
            with exchange("owner", f"request-{idx}") as channel, channel.read(65536) as raw:
                if raw is not None:
                    binding, arms, not_before = _decode_request(raw, challenge_commitment=commit, index=idx,
                        manifest=scope.manifests[idx - 1], case=case, rubric=rubric, round_id=round_id)
                    break
            time.sleep(0.5)  # bounded by the strict current challenge deadline
        with exchange("grader", f"response-{idx}") as channel:
            with channel.read(24576) as prior:
                check(prior is None)
            t = int(now())
            body = decode(prepare_operator_grade_body(binding_raw=binding, ordered_arms=arms, oracle_raw=oracle,
                case_sha256=case, rubric_sha256=rubric, grader_principal=grader.principal,
                challenge_sha256=commit, issued_at=t, expires_at=min(t + 300, scope.expires_at),
                not_before=not_before, expected_owner_room=scope.launch.owner_room), 24576)
            namespace = GRADE_NAMESPACE if scope.launch.owner_room is None else ROOM_GRADE_NAMESPACE
            signed = _signed_once(body, namespace=namespace, authority=grader, public=public,
                                  private_directory=private_directory, before=grade_guard)
            envelope = decode(signed, 24576)
            _verify_grader(body, envelope["signature_b64"], grader)
            grade_guard()
            channel.publish_new(signed)
