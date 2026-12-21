"""Private Training producer bridge; inaccessible from public HostOps ingress.

The protected owner composition supplies the validated runtime path and actual
independent verifier pins. This module never enrolls identities, starts a
worker, executes callbacks from a record, or trusts a managed/remote store.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import stat

from ai_commerce.hostops_v3.contract import Denied, canonical, decode, shape
from .training_admission import TrainingLaunchBinding, TrainingOwnerEnrollment, verify_training_admission
from .training_grade import (
    TrainingGradeAuthority, _GRADE_SCHEMA, _MAX_WIRE, _exact_grade_binding, _grade_scores,
    _hex, _ordered_grade_artifacts, _receipt_window, _verify_grader, native_manifest_sha256,
)
from .training_verifier_custody import windows_training_verifier_custody
from .training_v2 import TrainingLedger, _has_owner_start

_LEDGER = "training-v2.sqlite3"
_HANDOFF = "training-v2-completion"
_RECEIPT = "grade.receipt.json"
_ARMS = ("arm-a.bin", "arm-b.bin")
_ARM_LIMIT = 1024 * 1024


def _check(value) -> None:
    if not value:
        raise ValueError("TRAINING_PRIVATE_INPUT_UNVERIFIED")


def _exact_round(launch, offer, payload, row) -> dict:
    return {
        "round_id": offer.turn.round_id, "source_sha": launch.source_sha,
        "request_sha256": offer.turn.request_sha256, "reservation_id": offer.turn.reservation_id,
        "account_id": launch.account_id, "dot_target_sha256": launch.dot_target_sha256,
        "payload_sha256": payload, "document": row.document, "user_turn_ref": row.user_ref,
    }


def _owned_bytes(path: Path, repository_root: Path, sid: str, limit: int) -> bytes:
    # Import lazily: the existing protected runner owns path/ACL/handle checks.
    from ai_commerce.wakehub_runtime.runner import _linked, _private_access, _private_identity, _regular
    # Check terminal parents without following links. Existing private access
    # independently repeats and pins these checks for any actual byte read.
    missing_parent = False
    for ancestor in reversed(path.parents):
        try:
            info = ancestor.lstat()
        except FileNotFoundError:
            missing_parent = True
            break
        _check(stat.S_ISDIR(info.st_mode) and not _linked(info))
    if missing_parent:
        raise FileNotFoundError
    with _private_access(path, repository_root, max_bytes=limit) as (owner, files):
        _check(owner == sid)
        descriptor = files.open(path.name, os.O_RDONLY)
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            current = path.lstat()
            _check(_regular(current) and os.path.samestat(before, current) and _private_identity(path) == sid)
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            current = path.lstat()
            _check(0 < len(data) <= limit and _regular(current)
                   and os.path.samestat(before, current) and _private_identity(path) == sid
                   and (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                   == (after.st_size, after.st_mtime_ns, after.st_ctime_ns))
        return data


@dataclass(frozen=True, repr=False)
class TrainingOwnerLocalInputs:
    """Private validated inputs, never an enrollment or permission to Start."""
    plan: object
    enrollment: TrainingOwnerEnrollment
    grader: TrainingGradeAuthority
    grant: bytes
    manifests: tuple[str, str]
    plan_sha256: str


def load_owner_training_inputs(
    *, config: Path, repository_root: Path, launch: TrainingLaunchBinding,
    enrollment: TrainingOwnerEnrollment, grader: TrainingGradeAuthority,
    revalidate_owner, now,
) -> TrainingOwnerLocalInputs | None:
    """Read fixed existing private records and verify exact two-manifest grant."""
    _check(type(launch) is TrainingLaunchBinding and isinstance(config, Path)
           and config.is_absolute() and callable(revalidate_owner) and callable(now))
    names = ("training-v2-pilot.json", "training-v2-owner.allowed_signers",
             "training-v2-grader.allowed_signers", "training-v2-owner-admission.json")
    paths = tuple(config.parent / name for name in names)
    limits = (32768, 8192, 8192, _MAX_WIRE)

    def read(path, limit):
        return _owned_bytes(path, repository_root, launch.windows_sid, limit)

    revalidate_owner()
    try:
        raw_plan = read(paths[0], limits[0])
    except FileNotFoundError:
        revalidate_owner()
        return None

    _check(type(enrollment) is TrainingOwnerEnrollment and type(grader) is TrainingGradeAuthority
           and enrollment.public_signer == paths[1] and grader.allowed_signers == paths[2]
           and enrollment.independent_grader_principal == grader.principal == "training-grader-hostops-01"
           and grader.allowed_signers_sha256 == enrollment.independent_grader_policy_sha256
           and grader.ssh_keygen == enrollment.ssh_keygen
           and grader.ssh_keygen_sha256 == enrollment.ssh_keygen_sha256)

    def snapshots():
        try:
            return tuple(read(path, limit) for path, limit in zip(paths, limits, strict=True))
        except FileNotFoundError:
            raise ValueError("TRAINING_PRIVATE_PILOT_INCOMPLETE") from None

    from .training_private_plan import parse_training_private_plan, private_plan_manifest_digests

    revalidate_owner()
    observed = snapshots()
    _check(observed[0] == raw_plan and sha256(observed[1]).hexdigest() == enrollment.public_signer_sha256
           and sha256(observed[2]).hexdigest() == grader.allowed_signers_sha256)
    plan = parse_training_private_plan(raw_plan)
    manifests = private_plan_manifest_digests(raw_plan, launch, grader)
    with windows_training_verifier_custody(enrollment.ssh_keygen, enrollment.ssh_keygen_sha256) as pinned:
        _check(pinned == enrollment.ssh_keygen)
        revalidate_owner()
        _check(snapshots() == observed)
        verify_training_admission(observed[3], enrollment, launch, manifests, grader, now=now())
        revalidate_owner()
        _check(snapshots() == observed)
    revalidate_owner()
    _check(snapshots() == observed)
    revalidate_owner()
    return TrainingOwnerLocalInputs(plan, enrollment, grader, observed[3], manifests,
                                   sha256(raw_plan).hexdigest())


def _native_no_delete_supported() -> bool:
    return os.name == "nt"


@contextmanager
def _owner_ledger(config: Path, repository_root: Path, sid: str, *, mutation: bool = False):
    from ai_commerce.wakehub_runtime.runner import _private_access, _private_identity, _regular
    if mutation and not _native_no_delete_supported():
        raise ValueError("TRAINING_PRIVATE_LEDGER_NO_DELETE_UNPROVEN")
    path = config.parent / _LEDGER
    with _private_access(path, repository_root) as (owner, files):
        _check(owner == sid)
        # The existing Windows helper denies delete/rename for the entire
        # lifetime of this final handle, while sharing read/write with SQLite.
        fd = files.open(path.name, os.O_RDONLY)
        try:
            opened = os.fstat(fd)
            _check(_regular(opened) and bool(opened.st_ino))

            def same_file():
                current = path.lstat()
                _check(_regular(current) and os.path.samestat(opened, current)
                       and _private_identity(path) == sid)

            same_file()
            yield TrainingLedger(path), same_file
        finally:
            os.close(fd)


def _record_start(db, grant_sha256: str) -> None:
    # This is control provenance, not a second attempt ledger. The table is
    # created only during an explicit owner Start on the pinned existing DB.
    # Do not use executescript: its implicit commit would split the CAS.
    db.execute("""
        CREATE TABLE IF NOT EXISTS training_owner_start(
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            grant_sha256 TEXT NOT NULL CHECK(length(grant_sha256) = 64)
        )
    """)
    # A generic/old control adapter may legally set Pause. Any control write
    # must invalidate provenance, even if it toggles back to unpaused later.
    for event in ("UPDATE", "INSERT", "DELETE"):
        db.execute(f"""
            CREATE TRIGGER IF NOT EXISTS invalidate_training_start_{event.lower()}
            AFTER {event} ON training_control
            BEGIN DELETE FROM training_owner_start WHERE singleton = 1; END
        """)
    db.execute("INSERT INTO training_owner_start VALUES (1, ?) "
               "ON CONFLICT(singleton) DO UPDATE SET grant_sha256 = excluded.grant_sha256",
               (grant_sha256,))


def _set_pinned_pause(*, config, repository_root, sid, paused, expected_paused, revalidate,
                      start_grant_sha256: str | None = None):
    _check(start_grant_sha256 is None or (not paused and expected_paused and _hex(start_grant_sha256)))
    with _owner_ledger(config, repository_root, sid, mutation=True) as (ledger, same_file):
        revalidate()
        same_file()
        uri = ledger.database.absolute().as_uri() + "?mode=rw"
        attempted = False
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN IMMEDIATE")
                try:
                    # All authority and native file pins are checked at point
                    # of CAS, after acquire. No blocking lock wait is allowed.
                    revalidate()
                    same_file()
                    attempted = True
                    changed = db.execute("UPDATE training_control SET paused = ? "
                                         "WHERE singleton = 1 AND paused = ?",
                                         (int(paused), int(expected_paused))).rowcount
                    if changed == 1 and start_grant_sha256 is not None:
                        _record_start(db, start_grant_sha256)
                    same_file()
                    db.commit()
                    return changed == 1
                except BaseException:
                    db.rollback()
                    raise
        except (sqlite3.Error, ValueError, OSError) as exc:
            if attempted:
                raise ValueError("TRAINING_PRIVATE_CONTROL_UNKNOWN_READBACK") from None
            if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise ValueError("TRAINING_PRIVATE_CONTROL_BUSY_NO_EFFECT") from None
            raise


def _verify_current_admission(grant, enrollment, launch, manifests, grader, *, now):
    _check(type(enrollment) is TrainingOwnerEnrollment)
    with windows_training_verifier_custody(enrollment.ssh_keygen, enrollment.ssh_keygen_sha256) as pinned:
        _check(pinned == enrollment.ssh_keygen)
        verify_training_admission(grant, enrollment, launch, manifests, grader, now=now())


def _verify_current_grade(body, signature, authority):
    _check(type(authority) is TrainingGradeAuthority)
    with windows_training_verifier_custody(authority.ssh_keygen, authority.ssh_keygen_sha256) as pinned:
        _check(pinned == authority.ssh_keygen)
        _verify_grader(body, signature, authority)


def set_owner_training_paused(
    *, config: Path, repository_root: Path, launch: TrainingLaunchBinding,
    enrollment: TrainingOwnerEnrollment, grader: TrainingGradeAuthority,
    manifests: tuple[str, str], grant: bytes, paused: bool, expected_paused: bool,
    revalidate_owner, now,
) -> bool:
    """Exact fresh grant control; no implicit start or HostOps command."""
    _check(type(paused) is bool and type(expected_paused) is bool and paused != expected_paused
           and type(launch) is TrainingLaunchBinding
           and type(grant) is bytes and 0 < len(grant) <= _MAX_WIRE)

    def revalidate():
        revalidate_owner()
        _verify_current_admission(grant, enrollment, launch, manifests, grader, now=now)

    return _set_pinned_pause(config=config, repository_root=repository_root,
                             sid=launch.windows_sid, paused=paused, expected_paused=expected_paused,
                             revalidate=revalidate,
                             start_grant_sha256=None if paused else sha256(grant).hexdigest())


def read_owner_training_started(
    *, config: Path, repository_root: Path, launch: TrainingLaunchBinding,
    enrollment: TrainingOwnerEnrollment, grader: TrainingGradeAuthority,
    manifests: tuple[str, str], grant: bytes, revalidate_owner, now,
) -> bool:
    """Read exact current-Run Start; never upgrade a legacy unpaused state.

    The typed protected caller revalidates the live Run and operational route.
    Start provenance and Pause are read from one zero-wait read-only snapshot.
    Only an explicit, successful same-file owner CAS can issue provenance.
    """
    _check(type(launch) is TrainingLaunchBinding and type(grant) is bytes and 0 < len(grant) <= _MAX_WIRE)
    revalidate_owner()
    with _owner_ledger(config, repository_root, launch.windows_sid) as (ledger, same_file):
        same_file()
        uri = ledger.database.absolute().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN")
                started = _has_owner_start(db, sha256(grant).hexdigest())
        except sqlite3.Error:
            raise ValueError("TRAINING_PRIVATE_START_READ_UNVERIFIED") from None
        same_file()
        revalidate_owner()
        _verify_current_admission(grant, enrollment, launch, manifests, grader, now=now)
        same_file()
        return started


def mirror_existing_protected_pause(*, chrome, launch: TrainingLaunchBinding, repository_root: Path) -> bool:
    """Mirror an already owner-authorized exact protected Pause, never unpause."""
    from ai_commerce.wakehub_runtime.runner import (
        _SupervisorChrome, _read_runtime_config, _supervisor_deployment_value, _decode_unique,
    )
    _check(type(chrome) is _SupervisorChrome and type(launch) is TrainingLaunchBinding)
    local = chrome.runtime
    custody = chrome._operational_custody
    _check(custody is not None and not chrome.hostops)

    def revalidate():
        _check(chrome._operational_custody is custody)
        custody()
        run = _decode_unique(_supervisor_deployment_value("Run"))
        current = _read_runtime_config(local.path, repository_root)
        registration = current.registration
        project = current.project
        _check(type(run) is dict and run.get("instance") == launch.launch_instance
               and run.get("source_sha") == launch.source_sha and run.get("sid") == launch.windows_sid
               and current.principal == launch.windows_sid and current.chrome_lifecycle == "paused"
               and registration.project_only and registration.source_sha == launch.source_sha
               and registration.binding.generation == launch.route_generation
               and registration.binding.route_id == "decision-project"
               and project is not None and project.account_id == launch.account_id)

    return _set_pinned_pause(config=local.path, repository_root=repository_root,
                             sid=launch.windows_sid, paused=True, expected_paused=False,
                             revalidate=revalidate)


def read_owner_training_pause(*, config: Path, repository_root: Path, sid: str, revalidate_owner):
    """Independent readback; after UNKNOWN only inspect, do not replay."""
    with _owner_ledger(config, repository_root, sid) as (ledger, same_file):
        revalidate_owner()
        same_file()
        with closing(sqlite3.connect(ledger.database.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            rows = db.execute("SELECT paused FROM training_control WHERE singleton=1").fetchall()
            _check(rows in ([(0,)], [(1,)]))
            same_file()
            revalidate_owner()
            return bool(rows[0][0])


def read_owner_training_completion(
    *, config: Path, repository_root: Path, launch: TrainingLaunchBinding,
    offer, enrollment: TrainingOwnerEnrollment, grader: TrainingGradeAuthority,
    manifests: tuple[str, str], grant: bytes, revalidate_owner, now, final: bool = False,
):
    """Read the exact requested frozen round; absence is not a bad grade."""
    from ai_commerce.remote.cdp_doorbell import TrainingDotReturn
    from ai_commerce.wakehub_runtime.runner import _TrainingGradeInput, _TrainingRoundOffer

    _check(type(launch) is TrainingLaunchBinding and type(offer) is _TrainingRoundOffer
           and type(offer.turn) is TrainingDotReturn and type(grader) is TrainingGradeAuthority
           and type(manifests) is tuple and len(manifests) == 2
           and type(final) is bool and all(_hex(item) for item in manifests) and _hex(offer.turn.round_id)
           and type(offer.message) is str and offer.message.isascii() and 0 < len(offer.message) <= 8192
           and offer.turn.matches_request(offer.message))
    revalidate_owner()
    _verify_current_admission(grant, enrollment, launch, manifests, grader, now=now)
    with _owner_ledger(config, repository_root, launch.windows_sid) as (ledger, same_file):
        same_file()
        row = ledger.native_custody(offer.turn.round_id)
        if (row is None or row.manifest_sha256 != manifests[int(final)] or row.fence != 3
                or row.document is None or row.user_ref is None):
            return None
        # The filenames are fixed; neither the receipt nor a learner selects
        # a path. No optional discovery, list, write, rename, or removal.
        location = config.parent / _HANDOFF / offer.turn.round_id
        receipt = location / _RECEIPT
        try:
            raw = _owned_bytes(receipt, repository_root, launch.windows_sid, _MAX_WIRE)
            envelope = decode(raw, _MAX_WIRE)
            shape(envelope, "body signature_b64")
            body = envelope["body"]
            shape(body, "schema grader_principal receipt_id issued_at expires_at binding scores critical_failure")
            _check(raw == canonical(envelope) and body["schema"] == _GRADE_SCHEMA
                   and body["grader_principal"] == grader.principal)
            target = body["binding"]
            _check(type(target) is dict and all(target.get(k) == v for k, v in _exact_round(
                launch, offer, sha256(offer.message.encode("ascii")).hexdigest(), row,
            ).items()))
            artifacts = target.get("artifacts")
            _check(type(artifacts) is list and len(artifacts) == 2)
            for artifact, ref in zip(artifacts, offer.turn.artifact_refs, strict=True):
                shape(artifact, "artifact_ref sha256")
                _check(artifact["artifact_ref"] == ref and _hex(artifact["sha256"]))
            _receipt_window(body, offer.not_before, resume=False)
            _verify_current_grade(body, envelope["signature_b64"], grader)
            arm_bytes = tuple(_owned_bytes(location / name, repository_root, launch.windows_sid, _ARM_LIMIT)
                              for name in _ARMS)
            _check(tuple(sha256(data).hexdigest() for data in arm_bytes)
                   == tuple(artifact["sha256"] for artifact in artifacts))
            revalidate_owner()
            same_file()
            _check(ledger.native_custody(offer.turn.round_id) == row
                   and _owned_bytes(receipt, repository_root, launch.windows_sid, _MAX_WIRE) == raw)
            same_file()
            _verify_current_admission(grant, enrollment, launch, manifests, grader, now=now)
            _receipt_window(body, offer.not_before, resume=False)
            return _TrainingGradeInput(offer.turn.round_id, raw, arm_bytes)
        except FileNotFoundError:
            # The producer may not have finished an atomic publication.
            return None
        except (Denied, OSError, TypeError, KeyError, ValueError, RecursionError):
            raise ValueError("TRAINING_PRIVATE_INPUT_UNVERIFIED") from None


@dataclass(frozen=True, repr=False)
class PreparedUnsignedGrade:
    """Private in-memory preparation only; not a receipt or publishing grant."""

    unsigned_body: bytes
    relative_directory: tuple[str, str]
    ordered_arm_files: tuple[tuple[str, int, str], tuple[str, int, str]]
    receipt_filename: str


def prepare_unsigned_grade(
    *, pilot, witness, scope, authority: TrainingGradeAuthority,
    artifacts: tuple[bytes, bytes], scores: tuple[int, int], critical_failure: bool,
    receipt_id: str, issued_at: int, expires_at: int,
) -> PreparedUnsignedGrade:
    """Bind an assessor verdict to witnessed ordered bytes; no I/O or signing.

    Private trusted caller only. It supplies bytes and a previously observed
    Doorbell witness. This does not prove their custody or assessor independence
    and is never a substitute for the protected signed-receipt validator.
    """
    binding = _exact_grade_binding(pilot, witness, scope, authority)
    _check(scope.turn.outcome_version == 1)
    _ordered_grade_artifacts(witness, artifacts)
    return _prepare_bound_unsigned_grade(
        binding=binding, scope=scope, authority=authority, artifacts=artifacts, scores=scores,
        critical_failure=critical_failure, receipt_id=receipt_id, issued_at=issued_at, expires_at=expires_at,
    )


def _prepare_bound_unsigned_grade(
    *, binding, scope, authority, artifacts, scores, critical_failure, receipt_id, issued_at, expires_at,
) -> PreparedUnsignedGrade:
    """Only call after exact witness and arm verification and the applicable assessor path."""
    _check(type(scores) is tuple and type(critical_failure) is bool and _hex(receipt_id))
    bounded_scores = list(scores)
    _grade_scores(bounded_scores)
    body = {
        "schema": _GRADE_SCHEMA, "grader_principal": authority.principal,
        "receipt_id": receipt_id, "issued_at": issued_at, "expires_at": expires_at,
        "binding": binding, "scores": bounded_scores, "critical_failure": critical_failure,
    }
    _receipt_window(body, scope.not_before, resume=False)
    return PreparedUnsignedGrade(
        canonical(body), (_HANDOFF, binding["round_id"]),
        tuple((name, len(data), item["sha256"])
              for name, data, item in zip(_ARMS, artifacts, binding["artifacts"], strict=True)),
        _RECEIPT,
    )


@dataclass(frozen=True, repr=False)
class PreparedObjectiveTraining:
    """Bounded private material for a separately enrolled grader; never a receipt."""

    prepared: PreparedUnsignedGrade
    artifacts: tuple[bytes, bytes]


def prepare_witnessed_objective_grade(
    *, pilot, witness, scope, authority: TrainingGradeAuthority, oracle_raw: bytes,
    route_generation: int, receipt_id: str, issued_at: int, expires_at: int,
) -> PreparedObjectiveTraining:
    """Evaluate only the actual ordered bytes from a verified V2 observation.

    Recompute and check the durable reserved manifest before grading. The
    private caller supplies the separately held oracle for the rubric in that
    manifest. The caller still owns protected launch/custody authorization.
    No caller can inject scores or
    substitute artifacts. The output remains unsigned and never writes files,
    accepts a grade, enrolls a signer, changes Pause, or reserves another round.
    """
    from .training_objective_grader import grade_training_artifacts

    binding = _exact_grade_binding(pilot, witness, scope, authority)
    _check(scope.turn.outcome_version == 2)
    manifest = native_manifest_sha256(
        scope.turn, source_sha=scope.source_sha, case_sha256=scope.case_sha256,
        rubric_sha256=scope.rubric_sha256, payload_sha256=scope.payload_sha256,
        dot_target_sha256=scope.dot_target_sha256, account_id=scope.account_id,
        route_generation=route_generation, blind_map_sha256=scope.blind_mapping_sha256(),
        not_before=scope.not_before, authority=authority,
    )
    _check(pilot.native_manifest(scope.turn.round_id) == manifest)
    artifacts = witness.outcome.artifact_bytes
    _ordered_grade_artifacts(witness, artifacts)
    verdict = grade_training_artifacts(
        oracle_raw, artifacts, case_sha256=scope.case_sha256, rubric_sha256=scope.rubric_sha256,
    )
    prepared = _prepare_bound_unsigned_grade(
        binding=binding, scope=scope, authority=authority, artifacts=artifacts,
        scores=verdict.scores, critical_failure=verdict.critical_failure, receipt_id=receipt_id,
        issued_at=issued_at, expires_at=expires_at,
    )
    return PreparedObjectiveTraining(prepared, artifacts)
