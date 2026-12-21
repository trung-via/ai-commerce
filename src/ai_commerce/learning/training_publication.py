"""Prepare and coordinate Training receipt-last publication, with dormant native custody.

No installed caller can activate the Windows sink. Filesystem custody alone
is not authority to publish or evidence of enrolled grading.
"""
from contextlib import AbstractContextManager, ExitStack, contextmanager
from enum import Enum
from hashlib import sha256
import os
import re
from pathlib import Path
from secrets import token_hex
from typing import Protocol

from ai_commerce.hostops_v3.contract import Denied, canonical, decode, shape
from .training_grade import (
    TrainingGradeAuthority, _GRADE_SCHEMA, _ROOM_GRADE_SCHEMA, _MAX_WIRE, _hex, _receipt_window, _verify_grader,
)
from .training_owner_local import (
    PreparedObjectiveTraining, PreparedUnsignedGrade, _ARM_LIMIT, _ARMS, _HANDOFF, _RECEIPT,
)


class _PinnedRound(Protocol):
    """Future native custody contract, not attestation from an arbitrary caller.

    Retain owner/ACL and no-reparse/no-delete custody for the fixed round
    directory and named published files through exit. Read one bounded regular
    file using the pinned target; only definite absence yields None. Promote
    flushes and checks a held staged file, atomically renames it to an absent
    literal name in this same directory, and retains custody of the final file.
    Any collision/indeterminate effect raises and is never retried.
    """

    def read_exact(self, name: str, limit: int) -> bytes | None: ...

    def promote_held_no_replace(self, name: str, data: bytes) -> None: ...


class _TrainingPublicationSink(Protocol):
    """Open an existing exact private round without creating/changing it."""

    def pin_round(self, round_id: str) -> AbstractContextManager[_PinnedRound]: ...


class TrainingPublicationResult(Enum):
    EMPTY = "TRAINING_PUBLICATION_EMPTY"
    OBSERVED = "TRAINING_PUBLICATION_OBSERVED"
    PUBLISHED = "TRAINING_PUBLICATION_PUBLISHED"
    PARTIAL = "TRAINING_PUBLICATION_PARTIAL_READBACK_ONLY"
    HOLD = "TRAINING_PUBLICATION_UNVERIFIED"
    UNKNOWN = "TRAINING_PUBLICATION_UNKNOWN_READBACK_ONLY"


def _check(condition):
    if not condition:
        raise ValueError("TRAINING_PUBLICATION_UNVERIFIED")


def _verified_payloads(preparation, signed, authority, not_before, *, inspect_only):
    _check(type(preparation) is PreparedObjectiveTraining and type(signed) is bytes
           and type(authority) is TrainingGradeAuthority)
    plan, arms = preparation.prepared, preparation.artifacts
    _check(type(plan) is PreparedUnsignedGrade and type(arms) is tuple and len(arms) == 2
           and all(type(data) is bytes and 0 < len(data) <= _ARM_LIMIT for data in arms))
    envelope = decode(signed, _MAX_WIRE)
    shape(envelope, "body signature_b64")
    body = envelope["body"]
    shape(body, "schema grader_principal receipt_id issued_at expires_at binding scores critical_failure")
    _check(signed == canonical(envelope) and canonical(body) == plan.unsigned_body
           and body["schema"] == (_ROOM_GRADE_SCHEMA if "owner_room" in body["binding"] else _GRADE_SCHEMA)
           and body["grader_principal"] == authority.principal)
    round_id = body["binding"]["round_id"]
    _check(_hex(round_id) and plan.relative_directory == (_HANDOFF, round_id)
           and plan.receipt_filename == _RECEIPT)
    bindings = body["binding"]["artifacts"]
    _check(type(bindings) is list and len(bindings) == 2)
    hashes = tuple(sha256(data).hexdigest() for data in arms)
    expected = tuple((name, len(data), digest)
                     for name, data, digest in zip(_ARMS, arms, hashes, strict=True))
    _check(expected == plan.ordered_arm_files and tuple(b["sha256"] for b in bindings) == hashes)
    _receipt_window(body, not_before, resume=inspect_only)
    _verify_grader(body, envelope["signature_b64"], authority)
    return round_id, (*arms, signed), body


def reconcile_or_publish_training_receipt(
    preparation: PreparedObjectiveTraining, signed: bytes, *,
    authority: TrainingGradeAuthority, not_before: int,
    sink: _TrainingPublicationSink, revalidate, publish: bool = False,
) -> TrainingPublicationResult:
    """Reconcile exact nothing/all/partial; only a fresh empty slot can publish.

    The protected caller owns the live grant, original witness, and durable
    decision that this is an initial attempt rather than UNKNOWN recovery.
    The default is read-only, including on a fully empty slot. This interface
    does not grant permission to publish or accept a grade.
    """
    result = TrainingPublicationResult
    attempted = False
    try:
        _check(type(publish) is bool)
        # The legacy/test coordinator cannot activate the concrete Windows sink
        # from an arbitrary publish flag. A trusted fence-bound caller is not
        # installed, and readback alone never gains such authority.
        _check(not publish or not isinstance(sink, _WindowsTrainingPublicationSink))
        round_id, expected, verified_body = _verified_payloads(
            preparation, signed, authority, not_before, inspect_only=not publish,
        )
        names, limits = (*_ARMS, _RECEIPT), (_ARM_LIMIT, _ARM_LIMIT, _MAX_WIRE)
        revalidate()
        with sink.pin_round(round_id) as pinned:
            _check(not publish or not isinstance(pinned, _WindowsPinnedTrainingRound))
            revalidate()
            current = tuple(pinned.read_exact(name, limit) for name, limit in zip(names, limits, strict=True))
            revalidate()
            if any(data is not None and (type(data) is not bytes or data != target)
                   for data, target in zip(current, expected, strict=True)):
                return result.HOLD
            if current == expected:
                return result.OBSERVED
            if (any(data is not None for data in current)
                    or (type(pinned) is _WindowsPinnedTrainingRound and pinned._prior_stage)):
                return result.PARTIAL
            if not publish:
                return result.EMPTY
            for name, limit, payload in zip(names, limits, expected, strict=True):
                if name == _RECEIPT:
                    _check(tuple(pinned.read_exact(arm, _ARM_LIMIT) for arm in _ARMS) == expected[:2])
                revalidate()
                _receipt_window(verified_body, not_before, resume=False)
                # Native port must not infer absence from a path check or
                # overwrite after a collision. Mark ambiguity before calling.
                attempted = True
                pinned.promote_held_no_replace(name, payload)
                _check(pinned.read_exact(name, limit) == payload)
            revalidate()
            _check(tuple(pinned.read_exact(name, limit) for name, limit in zip(names, limits, strict=True))
                   == expected)
            revalidate()
            return result.PUBLISHED
    except (Denied, OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return result.UNKNOWN if attempted else result.HOLD



def reconcile_observed_objective_training_receipt(
    observed, signed: bytes, *, oracle_raw: bytes, sink: _TrainingPublicationSink,
) -> TrainingPublicationResult:
    """Compose exact current observation and objective proof, readback only.

    Future protected independent holder calls within the original guard scope.
    No learner-supplied score, signer callback, reservation, acceptance or
    publication attempt crosses this interface. It does not establish native
    grade enrollment or prove a first-publication fence.
    """
    from ai_commerce.wakehub_runtime.runner import _TrainingObservationJob, _TrainingObservedOriginal
    from .training_owner_local import prepare_witnessed_objective_grade
    from .training_verifier_custody import windows_training_verifier_custody

    hold = TrainingPublicationResult.HOLD
    try:
        _check(type(observed) is _TrainingObservedOriginal and callable(observed.revalidate)
               and type(observed.observation) is _TrainingObservationJob
               and type(signed) is bytes)
        request, guard = observed.observation, observed.revalidate
        scope, authority = request.scope, request.grader
        guard()
        _check(_hex(observed.manifest_sha256) and
               request.pilot.native_manifest(scope.turn.round_id) == observed.manifest_sha256)
        envelope = decode(signed, _MAX_WIRE)
        shape(envelope, "body signature_b64")
        body = envelope["body"]
        shape(body, "schema grader_principal receipt_id issued_at expires_at binding scores critical_failure")
        preparation = prepare_witnessed_objective_grade(
            pilot=request.pilot, witness=observed.witness, scope=scope, authority=authority, oracle_raw=oracle_raw,
            route_generation=request.route_generation, receipt_id=body["receipt_id"],
            issued_at=body["issued_at"], expires_at=body["expires_at"],
        )
        guard()
        with windows_training_verifier_custody(authority.ssh_keygen, authority.ssh_keygen_sha256) as pinned:
            _check(pinned == authority.ssh_keygen)
            guard()
            return reconcile_or_publish_training_receipt(
                preparation, signed, authority=authority, not_before=scope.not_before,
                sink=sink, revalidate=guard, publish=False,
            )
    except (Denied, OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return hold



def _rename_held_stage_no_replace(handle: int, target: Path) -> None:
    """Native same-handle rename only. Target was selected under fixed custody."""
    import ctypes
    from ctypes import wintypes

    class RenameInfo(ctypes.Structure):
        _fields_ = [("flags", wintypes.DWORD), ("root_directory", wintypes.HANDLE),
                    ("file_name_length", wintypes.DWORD), ("file_name", ctypes.c_uint16 * 1)]

    name = str(target).encode("utf-16-le")
    size = max(ctypes.sizeof(RenameInfo), RenameInfo.file_name.offset + len(name) + 2)
    buf = ctypes.create_string_buffer(size)
    header = RenameInfo.from_buffer(buf)
    header.flags = 0  # FileRenameInfo ReplaceIfExists=FALSE, never POSIX replace.
    header.root_directory = None  # absolute exact child of held same directory
    header.file_name_length = len(name)
    ctypes.memmove(ctypes.addressof(buf) + RenameInfo.file_name.offset, name, len(name))
    set_info = ctypes.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
    set_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    set_info.restype = wintypes.BOOL
    if not set_info(handle, 3, buf, size):  # FILE_INFO_BY_HANDLE_CLASS FileRenameInfo
        raise OSError(ctypes.get_last_error(), "TRAINING_HELD_RENAME_UNVERIFIED")


@contextmanager
def _hold_native_training_promotion(
    *, config: Path, repository_root: Path, sid: str, round_id: str, name: str,
    data: bytes, revalidate,
):
    """Dormant primitive: no caller is wired to a sign or publication grant.

    Caller must separately own the native grant and durable first-publication
    fence. Hold the exact stage across the no-replace promotion and retain
    that same file handle through consumer readback. Any failure after stage
    creation is preserved; neither the stage nor the destination is removed.
    """
    from ai_commerce.remote._private_state import _regular, _windows_handle
    from ai_commerce.wakehub_runtime.runner import _private_access, _private_identity

    _check(os.name == "nt" and isinstance(config, Path) and config.is_absolute()
           and config.parts[-3:] == ("AI-Commerce", "WakeHub", "runtime-config.json")
           and isinstance(repository_root, Path) and repository_root.is_absolute()
           and type(name) is str and name in (*_ARMS, _RECEIPT) and _hex(round_id)
           and type(data) is bytes and callable(revalidate))
    limit = _MAX_WIRE if name == _RECEIPT else _ARM_LIMIT
    _check(0 < len(data) <= limit)
    import msvcrt

    directory = config.parent / _HANDOFF / round_id
    final = directory / name
    stage = directory / (name + "." + token_hex(16) + ".part")
    revalidate()
    with _private_access(final, repository_root) as (owner, _):
        _check(owner == sid == _private_identity(config))
        revalidate()
        handle, close = _windows_handle(
            stage, os.O_RDWR | os.O_CREAT | os.O_EXCL, new_file_owner_sid=sid, rename_stage=True,
        )
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except BaseException:
            close(handle)
            raise
        try:
            stream = os.fdopen(fd, "r+b")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            identity = os.fstat(stream.fileno())

            def same(path):
                current = path.lstat()
                _check(_regular(current) and os.path.samestat(identity, current) and _private_identity(path) == sid)

            same(stage)
            revalidate()
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            _check(stream.read(limit + 1) == data)
            same(stage)
            revalidate()
            _rename_held_stage_no_replace(handle, final)
            same(final)
            stream.seek(0)
            _check(stream.read(limit + 1) == data)
            revalidate()
            try:
                def read_held(bound):
                    _check(type(bound) is int and 0 < bound <= limit)
                    revalidate()
                    same(final)
                    stream.seek(0)
                    observed = stream.read(bound + 1)
                    _check(0 < len(observed) <= bound and observed == data)
                    same(final)
                    revalidate()
                    return observed

                yield read_held
            finally:
                same(final)
                revalidate()



class _WindowsPinnedTrainingRound:
    """Private, scoped reader/promoter. No file handle is exported or reopened."""
    def __init__(self, stack, *, config, repository_root, sid, round_id, revalidate, prior_stage):
        self._stack = stack
        self._config, self._root, self._sid = config, repository_root, sid
        self._round_id, self._guard = round_id, revalidate
        self._dir = config.parent / _HANDOFF / round_id
        self._readers = {}
        self._prior_stage = prior_stage
        self._live = True

    def _bound(self, name):
        _check(self._live and type(name) is str and name in (*_ARMS, _RECEIPT))
        self._guard()
        return _MAX_WIRE if name == _RECEIPT else _ARM_LIMIT

    def read_exact(self, name: str, limit: int) -> bytes | None:
        _check(type(limit) is int and 0 < limit <= self._bound(name))
        if name not in self._readers:
            try:
                self._readers[name] = self._stack.enter_context(self._hold_existing(name))
            except FileNotFoundError:
                # Only the exact open under pinned parents may attest absence.
                self._guard()
                return None
        return self._readers[name](limit)

    @contextmanager
    def _hold_existing(self, name):
        import msvcrt
        from ai_commerce.remote._private_state import _regular, _windows_handle
        from ai_commerce.wakehub_runtime.runner import _private_identity

        path = self._dir / name
        handle, close = _windows_handle(path, os.O_RDONLY, read_only_share=True)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            close(handle)
            raise
        try:
            stream = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            identity = os.fstat(stream.fileno())

            def same():
                current = path.lstat()
                held = os.fstat(stream.fileno())
                _check(_regular(current) and os.path.samestat(identity, current)
                       and current.st_size == identity.st_size and _private_identity(path) == self._sid
                       and os.path.samestat(identity, held)
                       and (held.st_size, held.st_mtime_ns, held.st_ctime_ns)
                       == (identity.st_size, identity.st_mtime_ns, identity.st_ctime_ns))

            def read_held(limit):
                self._guard()
                same()
                stream.seek(0)
                data = stream.read(limit + 1)
                _check(0 < len(data) <= limit and len(data) == identity.st_size)
                same()
                self._guard()
                return data

            try:
                same()
            except FileNotFoundError:
                # A handle already opened: a disappearing path is not absence.
                raise ValueError("TRAINING_PUBLICATION_UNVERIFIED") from None
            try:
                yield read_held
            finally:
                same()

    def promote_held_no_replace(self, name: str, data: bytes) -> None:
        self._bound(name)
        _check(not self._prior_stage and name not in self._readers)
        self._readers[name] = self._stack.enter_context(_hold_native_training_promotion(
            config=self._config, repository_root=self._root, sid=self._sid,
            round_id=self._round_id, name=name, data=data, revalidate=self._guard,
        ))


class _WindowsTrainingPublicationSink:
    """Pin one existing literal private round; never create a directory."""
    def __init__(self, *, config: Path, repository_root: Path, sid: str, revalidate):
        _check(os.name == "nt" and isinstance(config, Path) and config.is_absolute()
               and config.parts[-3:] == ("AI-Commerce", "WakeHub", "runtime-config.json")
               and isinstance(repository_root, Path) and repository_root.is_absolute()
               and type(sid) is str and bool(sid) and callable(revalidate))
        self._config, self._root, self._sid, self._guard = config, repository_root, sid, revalidate

    @contextmanager
    def pin_round(self, round_id):
        from ai_commerce.wakehub_runtime.runner import _private_access, _private_identity

        _check(_hex(round_id))
        self._guard()
        folder = self._config.parent / _HANDOFF / round_id
        # Pin every ancestor through the containing folder for the whole readback.
        with _private_access(folder / _RECEIPT, self._root) as (owner, _):
            _check(owner == self._sid == _private_identity(self._config))
            self._guard()
            prior_stage = False
            with os.scandir(folder) as entries:
                for i, entry in enumerate(entries):
                    _check(i < 32)
                    if entry.name in (*_ARMS, _RECEIPT):
                        continue
                    if any(re.fullmatch(re.escape(name) + r"\.[a-f0-9]{32}\.part", entry.name)
                           for name in (*_ARMS, _RECEIPT)):
                        prior_stage = True
                        continue
                    raise ValueError("TRAINING_PUBLICATION_UNVERIFIED")
            with ExitStack() as files:
                pinned = _WindowsPinnedTrainingRound(
                    files, config=self._config, repository_root=self._root,
                    sid=self._sid, round_id=round_id, revalidate=self._guard, prior_stage=prior_stage,
                )
                try:
                    yield pinned
                finally:
                    pinned._live = False
                    self._guard()


def publish_protected_operator_grade(chrome, observed, signed, *, oracle_raw: bytes,
                                    operator, reobserve_operator, repository_root: Path
                                    ) -> TrainingPublicationResult:
    """One protected native promotion after live operator+original witness.

    The installed incumbent reobserves the exact Run and held signed READY and
    START from their exclusive role slots. This verifies producer credentials
    and custody, not foreign process liveness or privilege. The protected
    caller cannot substitute a publish bit for the original witness.
    """
    from ai_commerce.wakehub_runtime import runner
    from .training_grade import _exact_grade_binding
    from .training_operator_protocol import VerifiedOperatorStart, challenge_body
    from .training_owner_local import _owner_ledger, prepare_witnessed_objective_grade
    from .training_verifier_custody import windows_training_verifier_custody
    from .training_v2 import TrainingLedger
    import time

    result = TrainingPublicationResult
    attempted = False
    try:
        _check(type(chrome) is runner._SupervisorChrome and type(observed) is runner._TrainingObservedOriginal
               and type(observed.observation) is runner._TrainingObservationJob
               and type(operator) is VerifiedOperatorStart and callable(reobserve_operator)
               and type(signed) is bytes and repository_root == runner._CODE_ROOT
               and chrome._operational_custody is not None
               and chrome._operational_run_sha256 == operator.scope.run_sha256)
        custody = chrome._operational_custody
        request = observed.observation
        grade_scope, authority = request.scope, request.grader
        launch, config = operator.scope.launch, chrome.runtime.path
        round_id = grade_scope.turn.round_id
        ledger = request.pilot._ledger
        _check(type(ledger) is TrainingLedger and ledger.database == config.with_name("training-v2.sqlite3")
               and ledger._owner_start_grant_sha256 == operator.scope.grant_sha256
               and _hex(observed.manifest_sha256) and observed.manifest_sha256 in operator.scope.manifests
               and request.pilot.native_manifest(round_id) == observed.manifest_sha256)

        def guard():
            _check(custody is chrome._operational_custody and
                   chrome._operational_run_sha256 == operator.scope.run_sha256
                   and runner._owner_training_launch(
                       chrome, grade_scope.dot_target_sha256,
                       **({"room_scope": observed.witness.training_room_scope}
                          if launch.owner_room is not None else {}),
                   ) == launch
                   and operator.challenge_sha256 == sha256(canonical(
                       challenge_body(operator.scope, int(time.time())))).hexdigest())
            custody()
            observed.revalidate()
            _check(reobserve_operator() == operator)
            custody()

        guard()
        binding_raw = canonical(_exact_grade_binding(request.pilot, observed.witness, grade_scope, authority))
        receipt_id = sha256(canonical(["TrainingOperatorGradeBinding.v1", operator.challenge_sha256,
                                       sha256(binding_raw).hexdigest()])).hexdigest()
        body = decode(signed, _MAX_WIRE)["body"]
        _check(body["receipt_id"] == receipt_id)
        prepared = prepare_witnessed_objective_grade(
            pilot=request.pilot, witness=observed.witness, scope=grade_scope, authority=authority,
            oracle_raw=oracle_raw, route_generation=request.route_generation, receipt_id=receipt_id,
            issued_at=body["issued_at"], expires_at=body["expires_at"],
        )
        names, limits = (*_ARMS, _RECEIPT), (_ARM_LIMIT, _ARM_LIMIT, _MAX_WIRE)
        with windows_training_verifier_custody(authority.ssh_keygen, authority.ssh_keygen_sha256) as exe:
            _check(exe == authority.ssh_keygen)
            guard()
            target, expected, _ = _verified_payloads(prepared, signed, authority, grade_scope.not_before,
                                                      inspect_only=True)
            _check(target == round_id)
            with _owner_ledger(config, repository_root, launch.windows_sid, mutation=True) as (_, same_ledger):
                def held_guard():
                    guard()
                    same_ledger()

                sink = _WindowsTrainingPublicationSink(config=config, repository_root=repository_root,
                                                       sid=launch.windows_sid, revalidate=held_guard)
                with sink.pin_round(round_id) as pinned:
                    held_guard()
                    current = tuple(pinned.read_exact(name, limit) for name, limit in zip(names, limits, strict=True))
                    if any(data is not None and data != wanted for data, wanted in zip(current, expected, strict=True)):
                        return result.HOLD
                    if current == expected:
                        return result.OBSERVED
                    if any(data is not None for data in current) or pinned._prior_stage:
                        return result.PARTIAL
                    _receipt_window(body, grade_scope.not_before, resume=False)
                    held_guard()
                    # First possibly effective durable CAS; never permit after
                    # ambiguous or prior outcome, even if no files are visible yet.
                    attempted = True
                    if not ledger.fence_first_grade_publication(
                            round_id=round_id, manifest_sha256=observed.manifest_sha256,
                            document=grade_scope.document, user_ref=grade_scope.user_turn_ref,
                            original_witness_sha256=observed.witness.assistant_sha256,
                            signed_receipt_sha256=sha256(signed).hexdigest()):
                        return result.UNKNOWN
                    for name, limit, content in zip(names, limits, expected, strict=True):
                        held_guard()
                        _receipt_window(body, grade_scope.not_before, resume=False)
                        if name == _RECEIPT:
                            _check(tuple(pinned.read_exact(arm, _ARM_LIMIT) for arm in _ARMS) == expected[:2])
                        pinned.promote_held_no_replace(name, content)
                        _check(pinned.read_exact(name, limit) == content)
                    held_guard()
                    _check(tuple(pinned.read_exact(name, limit)
                                 for name, limit in zip(names, limits, strict=True)) == expected)
                    return result.PUBLISHED
    except (Denied, OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return result.UNKNOWN if attempted else result.HOLD
