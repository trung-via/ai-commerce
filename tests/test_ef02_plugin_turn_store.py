"""D5 turn private store fixture tests; never CDP, GitHub or Send."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import os
from pathlib import Path
import threading

import pytest

from ai_commerce.remote import _private_state, plugin_turn_store
from ai_commerce.remote._private_state import PrivateJsonState, PrivateStateError
from ai_commerce.remote.plugin_turn_handoff import TurnHandoffError
from ai_commerce.remote.plugin_turn_store import TurnSessionStore
from test_ef02_d5_local_handoff import provision


@pytest.fixture
def ledger(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    private = provision(tmp_path / "private")
    return TurnSessionStore(path=private / "turn.json", repository_root=root)


def new(ledger):
    return ledger.create(
        handoff_id="d5-turn-" + "1" * 32, issue_number=181,
        source_sha="2" * 40)


def test_private_store_requires_explicit_create(ledger):
    with pytest.raises(TurnHandoffError, match="NOT_FOUND"):
        ledger.read()
    assert not ledger.state.path.exists()


def test_private_store_persists_immutable_unique_session(ledger):
    first = new(ledger)
    assert ledger.read() == first
    with pytest.raises(TurnHandoffError, match="ALREADY_EXISTS"):
        new(ledger)
    assert ledger.read() == first


def test_private_store_refuses_unauthorized_intent_without_writes(ledger):
    new(ledger)
    before = ledger.state.path.read_bytes()
    with pytest.raises(TurnHandoffError, match="APPROVAL_REQUIRED"):
        ledger.record_intent(operator_approved=False)
    assert ledger.state.path.read_bytes() == before


def test_private_store_persists_unknown_and_no_auto_replay(ledger):
    new(ledger)
    unknown = ledger.record_intent(operator_approved=True)
    assert unknown["phase"] == "SUBMISSION_UNKNOWN"
    assert ledger.read() == unknown
    before = ledger.state.path.read_bytes()
    with pytest.raises(TurnHandoffError, match="NOT_READY"):
        ledger.record_intent(operator_approved=True)
    assert ledger.state.path.read_bytes() == before


def test_checked_intent_requires_approval_and_exact_snapshot(ledger):
    ready = new(ledger)
    before = ledger.state.path.read_bytes()
    with pytest.raises(TurnHandoffError, match="APPROVAL_REQUIRED"):
        ledger.record_intent_checked(expected_state=ready)
    assert ledger.state.path.read_bytes() == before

    stale = deepcopy(ready)
    stale["source_sha"] = "3" * 40
    with pytest.raises(TurnHandoffError, match="STATE_CHANGED"):
        ledger.record_intent_checked(
            expected_state=stale, operator_approved=True)
    assert ledger.state.path.read_bytes() == before

    unknown = ledger.record_intent_checked(
        expected_state=ready, operator_approved=True)
    assert unknown["phase"] == "SUBMISSION_UNKNOWN"
    assert ledger.read() == unknown
    written = ledger.state.path.read_bytes()
    with pytest.raises(TurnHandoffError, match="STATE_CHANGED"):
        ledger.record_intent_checked(
            expected_state=ready, operator_approved=True)
    assert ledger.state.path.read_bytes() == written


def test_checked_intent_racing_same_snapshot_only_one_wins(ledger):
    ready = new(ledger)

    def attempt(_):
        try:
            ledger.record_intent_checked(
                expected_state=ready, operator_approved=True)
            return "OK"
        except TurnHandoffError:
            return "BLOCKED"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, range(2)))
    assert sorted(outcomes) == ["BLOCKED", "OK"]
    assert ledger.read()["phase"] == "SUBMISSION_UNKNOWN"


def test_private_store_human_reconciles_three_distinct_turns(ledger):
    new(ledger)
    for i in range(3):
        ledger.record_intent(operator_approved=True)
        state = ledger.observe_reply(
            issue_comment_ref=(
                "https://github.com/trung-via/ai-commerce/issues/181#issuecomment-"
                + str(100 + i)),
            operator_verified=True)
        assert state["turn_index"] == i + 1
    assert ledger.read()["phase"] == "COMPLETE_UI_ONLY"
    with pytest.raises(TurnHandoffError, match="NOT_READY"):
        ledger.record_intent(operator_approved=True)


def test_private_store_bad_evidence_never_advances(ledger):
    new(ledger)
    ledger.record_intent(operator_approved=True)
    before = ledger.state.path.read_bytes()
    with pytest.raises(TurnHandoffError, match="EVIDENCE_INVALID"):
        ledger.observe_reply(
            issue_comment_ref="https://example.com/secret",
            operator_verified=True)
    assert ledger.state.path.read_bytes() == before


def test_private_store_invalid_location_inside_checkout(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    with pytest.raises(ValueError):
        TurnSessionStore(path=checkout / "turn.json", repository_root=checkout)


def test_private_store_rejects_corrupted_saved_state(ledger):
    new(ledger)
    ledger.state.path.write_text('{"phase":"READY"}', encoding="utf-8")
    with pytest.raises(TurnHandoffError, match="SESSION_INVALID"):
        ledger.read()


def test_private_store_intent_cas_concurrent_writers(ledger):
    new(ledger)
    def attempt(_):
        try:
            ledger.record_intent(operator_approved=True)
            return "OK"
        except TurnHandoffError:
            return "BLOCKED"
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, range(2)))
    assert sorted(outcomes) == ["BLOCKED", "OK"]
    assert ledger.read()["phase"] == "SUBMISSION_UNKNOWN"


def test_private_store_result_is_detached(ledger):
    new(ledger)
    detached = ledger.read()
    detached["evidence"].append({"private": "not_written"})
    assert ledger.read()["evidence"] == []


def test_private_store_no_transport_code():
    import inspect
    import ai_commerce.remote.plugin_turn_store as module
    code = inspect.getsource(module)
    assert "playwright" not in code
    assert "button.click(" not in code
    assert "requests." not in code
    assert "subprocess" not in code
    assert "urlopen" not in code


def _track_os_lock(monkeypatch):
    holder = [None]
    contended = [False]
    peer_contending = threading.Event()
    if os.name == "nt":
        import msvcrt
        orig_locking = msvcrt.locking

        def tracked_locking(fd, mode, nbytes):
            if mode == msvcrt.LK_UNLCK:
                holder[0] = None
                return orig_locking(fd, mode, nbytes)
            try:
                res = orig_locking(fd, mode, nbytes)
            except OSError:
                if mode == msvcrt.LK_NBLCK:
                    contended[0] = True
                    peer_contending.set()
                raise
            if mode == msvcrt.LK_NBLCK:
                holder[0] = threading.get_ident()
            return res

        monkeypatch.setattr(msvcrt, "locking", tracked_locking)
    else:
        import fcntl
        orig_flock = fcntl.flock

        def tracked_flock(fd, op):
            if op & fcntl.LOCK_UN:
                holder[0] = None
                return orig_flock(fd, op)
            try:
                res = orig_flock(fd, op)
            except OSError:
                if op & fcntl.LOCK_EX:
                    contended[0] = True
                    peer_contending.set()
                raise
            if op & fcntl.LOCK_EX:
                holder[0] = threading.get_ident()
            return res

        monkeypatch.setattr(fcntl, "flock", tracked_flock)
    return holder, contended, peer_contending


def test_turn_store_contending_lock_and_identity_boundary_defers_leaf_to_lock(
        tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    private = provision(tmp_path / "private")
    leaf = private / "turn.json"
    lock_path = private / "turn.json.lock"
    store_a = TurnSessionStore(path=leaf, repository_root=root)
    store_b = TurnSessionStore(path=leaf, repository_root=root)
    new(store_a)

    holder, contended, peer_contending = _track_os_lock(monkeypatch)
    leaf_ops = []
    identity_ops = []
    location_ops = []

    orig_lstat = Path.lstat
    orig_exists = Path.exists
    orig_resolve = Path.resolve
    orig_is_symlink = Path.is_symlink

    def spy_lstat(self, *args, **kwargs):
        if self == leaf:
            leaf_ops.append(("lstat", holder[0] == threading.get_ident()))
        return orig_lstat(self, *args, **kwargs)

    def spy_exists(self, *args, **kwargs):
        if self == leaf:
            leaf_ops.append(("exists", holder[0] == threading.get_ident()))
        return orig_exists(self, *args, **kwargs)

    def spy_resolve(self, *args, **kwargs):
        if self == leaf:
            leaf_ops.append(("resolve", holder[0] == threading.get_ident()))
        return orig_resolve(self, *args, **kwargs)

    def spy_is_symlink(self, *args, **kwargs):
        if self == leaf:
            leaf_ops.append(("is_symlink", holder[0] == threading.get_ident()))
        return orig_is_symlink(self, *args, **kwargs)

    orig_check_location = PrivateJsonState._check_location

    def spy_check_location(self, *, include_leaf=True):
        location_ops.append((include_leaf, holder[0] == threading.get_ident()))
        return orig_check_location(self, include_leaf=include_leaf)

    orig_identity = plugin_turn_store._private_identity

    def spy_identity(path):
        identity_ops.append((path, holder[0] == threading.get_ident()))
        return orig_identity(path)

    in_replace = threading.Event()
    orig_replace = _private_state.os.replace
    paused_once = [False]

    def coordinated_replace(*args, **kwargs):
        if not paused_once[0]:
            paused_once[0] = True
            in_replace.set()
            assert peer_contending.wait(5), "contending peer did not reach OS lock"
        return orig_replace(*args, **kwargs)

    monkeypatch.setattr(Path, "lstat", spy_lstat)
    monkeypatch.setattr(Path, "exists", spy_exists)
    monkeypatch.setattr(Path, "resolve", spy_resolve)
    monkeypatch.setattr(Path, "is_symlink", spy_is_symlink)
    monkeypatch.setattr(PrivateJsonState, "_check_location", spy_check_location)
    monkeypatch.setattr(plugin_turn_store, "_private_identity", spy_identity)
    monkeypatch.setattr(_private_state.os, "replace", coordinated_replace)

    def writer_a():
        try:
            return ("OK", store_a.record_intent(operator_approved=True))
        finally:
            in_replace.set()

    def writer_b():
        assert in_replace.wait(5), "writer_a did not reach atomic replace"
        try:
            store_b.record_intent(operator_approved=True)
            return ("OK", None)
        except TurnHandoffError as exc:
            return ("BLOCKED", str(exc))
        finally:
            peer_contending.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(writer_a)
        fut_b = pool.submit(writer_b)
        res_a = fut_a.result()
        res_b = fut_b.result()

    final_state = store_b.read()

    assert contended[0] is True
    assert res_a[0] == "OK" and res_a[1]["phase"] == "SUBMISSION_UNKNOWN"
    assert res_b == ("BLOCKED", "TURN_NOT_READY")
    assert final_state == res_a[1]
    assert leaf_ops and all(held is True for _, held in leaf_ops)
    assert any(op == "lstat" and held for op, held in leaf_ops)
    assert any(op == "resolve" and held for op, held in leaf_ops)
    pre_lock_identities = [path for path, held in identity_ops if not held]
    assert pre_lock_identities and all(path == private for path in pre_lock_identities)
    assert any(path == leaf and held for path, held in identity_ops)
    assert any(path == lock_path and held for path, held in identity_ops)
    assert all(include_leaf is held for include_leaf, held in location_ops)
    assert location_ops.count((False, False)) == 3
    assert location_ops.count((True, True)) == 3


@pytest.mark.parametrize("mode", ["record_intent", "record_intent_checked"])
def test_two_precreated_stores_concurrent_cas_with_barrier(tmp_path, mode):
    root = tmp_path / "checkout"
    root.mkdir()
    private = provision(tmp_path / "private")
    expected_error = "TURN_NOT_READY" if mode == "record_intent" else "TURN_STATE_CHANGED"

    for i in range(5):
        leaf = private / f"turn-{mode}-{i}.json"
        store_a = TurnSessionStore(path=leaf, repository_root=root)
        store_b = TurnSessionStore(path=leaf, repository_root=root)
        ready = new(store_a)
        barrier = threading.Barrier(2)

        def attempt(store):
            barrier.wait(timeout=5)
            try:
                if mode == "record_intent":
                    state = store.record_intent(operator_approved=True)
                else:
                    state = store.record_intent_checked(
                        expected_state=ready, operator_approved=True)
                return ("OK", state["phase"])
            except TurnHandoffError as exc:
                return ("BLOCKED", str(exc))

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, (store_a, store_b)))

        assert sorted(outcomes) == [("BLOCKED", expected_error), ("OK", "SUBMISSION_UNKNOWN")]
        durable = leaf.read_bytes()
        assert store_a.read()["phase"] == "SUBMISSION_UNKNOWN"
        assert store_b.read()["phase"] == "SUBMISSION_UNKNOWN"
        with pytest.raises(TurnHandoffError, match=expected_error):
            if mode == "record_intent":
                store_b.record_intent(operator_approved=True)
            else:
                store_b.record_intent_checked(expected_state=ready, operator_approved=True)
        assert leaf.read_bytes() == durable


def test_turn_store_unsafe_parent_and_under_lock_leaf_or_owner_failure_never_write(
        ledger, monkeypatch):
    new(ledger)
    leaf = ledger.state.path
    parent = leaf.parent
    before = leaf.read_bytes()
    wrong_principal = "S-1-5-21-999999" if os.name == "nt" else "uid:999999"

    # 1. Pre-lock unsafe parent directory must fail before acquiring the OS lock.
    parent_stat = parent.lstat()
    real_linked = _private_state._linked
    holder, _, _ = _track_os_lock(monkeypatch)
    lock_attempts = []
    if os.name == "nt":
        import msvcrt
        orig = msvcrt.locking
        monkeypatch.setattr(
            msvcrt, "locking",
            lambda *a, **kw: (lock_attempts.append(True), orig(*a, **kw))[1])
    else:
        import fcntl
        orig = fcntl.flock
        monkeypatch.setattr(
            fcntl, "flock",
            lambda *a, **kw: (lock_attempts.append(True), orig(*a, **kw))[1])
    monkeypatch.setattr(
        _private_state, "_linked",
        lambda info: (info.st_dev, info.st_ino) == (parent_stat.st_dev, parent_stat.st_ino)
        or real_linked(info))
    with pytest.raises(PrivateStateError, match="LOCATION_INVALID"):
        ledger.record_intent(operator_approved=True)
    assert not lock_attempts
    assert leaf.read_bytes() == before

    # 2. Under-lock leaf reparse/link must fail after lock without writing.
    leaf_stat = leaf.lstat()
    monkeypatch.setattr(
        _private_state, "_linked",
        lambda info: (info.st_dev, info.st_ino) == (leaf_stat.st_dev, leaf_stat.st_ino)
        or real_linked(info))
    with pytest.raises(PrivateStateError, match="LOCATION_INVALID"):
        ledger.record_intent(operator_approved=True)
    assert lock_attempts
    assert leaf.read_bytes() == before
    monkeypatch.setattr(_private_state, "_linked", real_linked)

    # 3. Under-lock wrong leaf owner must reject without writing.
    real_identity = plugin_turn_store._private_identity
    monkeypatch.setattr(
        plugin_turn_store, "_private_identity",
        lambda p: wrong_principal if p == leaf else real_identity(p))
    with pytest.raises(TurnHandoffError, match="OWNER_MISMATCH"):
        ledger.record_intent(operator_approved=True)
    with pytest.raises(TurnHandoffError, match="OWNER_MISMATCH"):
        ledger.read()
    assert leaf.read_bytes() == before

    # 4. Parent owner drift between pre-lock and under-lock must reject without writing.
    parent_calls = [0]

    def drifting_identity(path):
        if path == parent:
            parent_calls[0] += 1
            if parent_calls[0] >= 2:
                return wrong_principal
        return real_identity(path)

    monkeypatch.setattr(plugin_turn_store, "_private_identity", drifting_identity)
    with pytest.raises(TurnHandoffError, match="OWNER_MISMATCH"):
        ledger.record_intent(operator_approved=True)
    assert parent_calls[0] >= 2
    assert leaf.read_bytes() == before
    assert holder[0] is None
