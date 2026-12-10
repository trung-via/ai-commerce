"""Pure/synthetic fast-attestation cache tests. No PowerShell/Chrome/CDP."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import threading

import pytest

from ai_commerce.remote import _private_state, chrome_acquisition as ca
from ai_commerce.remote import wake_readiness_cache
from ai_commerce.remote._private_state import PrivateJsonState, PrivateStateError
from ai_commerce.remote.wake_readiness_cache import ChromeAttestationCache
from test_ef02_d5_local_handoff import provision


def cache(*, live=None):
    obj = object.__new__(ChromeAttestationCache)
    obj._fingerprint = lambda: "fingerprint-v1"
    identity = live or {
        "address": "127.0.0.1", "pid": 15924,
        "creation": "2026-11-02T12:30:00.0000000Z", "session": 1,
    }
    obj.identity_reader = lambda: identity
    obj._valid_live = lambda value: (
        value.get("address") == "127.0.0.1" and
        value.get("pid") == 15924 and value.get("session") == 1
    )
    obj.protocol_probe = lambda: None
    obj._read = lambda: {
        "v": 1, "fingerprint": "fingerprint-v1",
        "pid": 15924, "creation": "2026-11-02T12:30:00.0000000Z",
        "session": 1,
    }
    return obj


def test_fast_reuse_when_same_live_identity_and_protocol():
    c = cache()
    result = c.reuse()
    assert result["status"] == "READY_ATTACH"
    assert result["cdp_verified"] is True
    assert result["verification"] == "LIVE_PID_CREATION_AND_CDP_REUSED"
    assert result["launched"] is False


def test_unchanged_live_process_never_forces_periodic_full_rescan():
    assert cache().reuse()["status"] == "READY_ATTACH"


def test_fast_cache_rejected_if_pid_creation_changed():
    c = cache(live={
        "address": "127.0.0.1", "pid": 15924,
        "creation": "2026-11-02T13:00:00.0000000Z", "session": 1,
    })
    assert c.reuse() is None


def test_fast_cache_rejected_if_fingerprint_changed():
    c = cache()
    c._fingerprint = lambda: "different-config"
    assert c.reuse() is None


def test_fast_cache_rejected_if_protocol_rejects():
    c = cache()
    def fail():
        raise ca.AcquisitionBlocked("CDP_PROTOCOL_UNAVAILABLE")
    c.protocol_probe = fail
    assert c.reuse() is None


def test_fast_reuse_does_not_invoke_full_acquisition(monkeypatch):
    c = cache()
    def prohibited(*a, **k):
        raise AssertionError("Full Chrome enumeration must be skipped")
    monkeypatch.setattr(ca, "run", prohibited)
    assert c.acquire(opt_in_launch=True)["status"] == "READY_ATTACH"


def test_cache_miss_runs_full_acquisition_once(monkeypatch):
    c = cache(live={"address": "127.0.0.2", "pid": 15924,
                    "creation": "2026-11-02T12:30:00.0000000Z",
                    "session": 1})
    calls = []
    def fallback(env, *, launch, opt_in):
        calls.append((launch, opt_in))
        return {"status": "NOT_RUNNING", "cdp_verified": False,
                "launched": False}
    monkeypatch.setattr(ca, "run", fallback)
    c.env = object()
    assert c.acquire(opt_in_launch=True)["status"] == "NOT_RUNNING"
    assert calls == [(True, True)]


def test_failed_full_acquisition_is_never_replayed(monkeypatch):
    c = cache(live={"address": "127.0.0.2", "pid": 15924,
                    "creation": "2026-11-02T12:30:00.0000000Z", "session": 1})
    c.env = object()
    calls = []
    def fail(env, *, launch, opt_in):
        calls.append(1)
        raise ca.AcquisitionBlocked("CDP_NOT_LOOPBACK_OWNED")
    monkeypatch.setattr(ca, "run", fail)
    try:
        c.acquire(opt_in_launch=True)
        assert False, "Must raise"
    except ca.AcquisitionBlocked as exc:
        assert str(exc) == "CDP_NOT_LOOPBACK_OWNED"
    assert len(calls) == 1


def _real_cache(tmp_path, monkeypatch, *, private=None, checkout=None):
    checkout = checkout or (tmp_path / "checkout")
    checkout.mkdir(exist_ok=True)
    private = private or provision(tmp_path / "private")
    exe = tmp_path / "fake-chrome.exe"
    if not exe.exists():
        exe.write_bytes(b"fake")
    cfg = tmp_path / "chrome-config.json"
    if not cfg.exists():
        cfg.write_text('{"port":9444}', encoding="utf-8")
    resolved_exe = exe.resolve(strict=True)
    env = ca.ChromeEnvironment(
        executable=resolved_exe,
        user_data_dir=tmp_path / "profile-root",
        profile_directory="Default",
        endpoint="http://127.0.0.1:9444",
        port=9444,
        allow_launch=False,
        config_path=cfg,
    )
    live = {
        "address": "127.0.0.1",
        "pid": 15924,
        "creation": "2026-11-02T12:30:00.0000000Z",
        "executable": str(resolved_exe),
        "session": 1,
    }
    monkeypatch.setattr(ca, "_interactive_session", lambda: 1)
    return ChromeAttestationCache(
        path=private / "cache.json",
        checkout=checkout,
        env=env,
        identity_reader=lambda: dict(live),
        protocol_probe=lambda: None,
    )


def _track_cache_lock(monkeypatch):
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


def test_cache_contending_lock_and_identity_boundary_defers_leaf_to_lock(
        tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    private = provision(tmp_path / "private")
    cache_a = _real_cache(tmp_path, monkeypatch, private=private, checkout=checkout)
    cache_b = _real_cache(tmp_path, monkeypatch, private=private, checkout=checkout)
    cache_a.remember_verified()
    leaf = cache_a.state.path
    lock_path = leaf.with_name(leaf.name + ".lock")

    holder, contended, peer_contending = _track_cache_lock(monkeypatch)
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

    orig_identity = wake_readiness_cache._private_identity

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
            assert peer_contending.wait(5), "contending cache reader did not reach OS lock"
        return orig_replace(*args, **kwargs)

    monkeypatch.setattr(Path, "lstat", spy_lstat)
    monkeypatch.setattr(Path, "exists", spy_exists)
    monkeypatch.setattr(Path, "resolve", spy_resolve)
    monkeypatch.setattr(Path, "is_symlink", spy_is_symlink)
    monkeypatch.setattr(PrivateJsonState, "_check_location", spy_check_location)
    monkeypatch.setattr(wake_readiness_cache, "_private_identity", spy_identity)
    monkeypatch.setattr(_private_state.os, "replace", coordinated_replace)

    updated_record = {
        "v": 1, "fingerprint": cache_a._fingerprint(),
        "pid": 15924, "creation": "2026-11-02T12:30:00.0000000Z", "session": 1,
    }

    def writer():
        try:
            cache_a._write(updated_record)
        finally:
            in_replace.set()

    def reader():
        assert in_replace.wait(5), "cache writer did not reach atomic replace"
        try:
            return cache_b._read()
        finally:
            peer_contending.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_w = pool.submit(writer)
        fut_r = pool.submit(reader)
        fut_w.result()
        observed = fut_r.result()

    assert contended[0] is True
    assert observed == updated_record
    assert leaf_ops and all(held is True for _, held in leaf_ops)
    assert any(op == "lstat" and held for op, held in leaf_ops)
    assert any(op == "resolve" and held for op, held in leaf_ops)
    pre_lock_identities = [path for path, held in identity_ops if not held]
    assert pre_lock_identities and all(path == private for path in pre_lock_identities)
    assert sum(1 for path, held in identity_ops if path == leaf and held) >= 2
    assert sum(1 for path, held in identity_ops if path == lock_path and held) >= 2
    assert all(include_leaf is held for include_leaf, held in location_ops)
    assert location_ops.count((False, False)) == 2
    assert location_ops.count((True, True)) == 2


def test_cache_real_lock_parent_owner_drift_and_invalid_leaf_block_without_launch(
        tmp_path, monkeypatch):
    c = _real_cache(tmp_path, monkeypatch)
    c.remember_verified()
    assert c.reuse()["status"] == "READY_ATTACH"
    leaf = c.state.path
    parent = leaf.parent
    before = leaf.read_bytes()
    wrong_principal = "S-1-5-21-999999" if os.name == "nt" else "uid:999999"
    real_identity = wake_readiness_cache._private_identity

    # 1. Parent owner drift between pre-lock and under-lock blocks read/write/reuse.
    parent_calls = [0]

    def drifting_identity(path):
        if path == parent:
            parent_calls[0] += 1
            if parent_calls[0] >= 2:
                return wrong_principal
        return real_identity(path)

    monkeypatch.setattr(wake_readiness_cache, "_private_identity", drifting_identity)
    with pytest.raises(ValueError, match="CACHE_OWNER_MISMATCH"):
        c._read()
    parent_calls[0] = 0
    with pytest.raises(ValueError, match="CACHE_OWNER_MISMATCH"):
        c._write({"v": 1})
    assert leaf.read_bytes() == before
    parent_calls[0] = 0
    assert c.reuse() is None

    # 2. Wrong leaf owner under lock blocks read/write/reuse without modifying bytes.
    monkeypatch.setattr(
        wake_readiness_cache, "_private_identity",
        lambda p: wrong_principal if p == leaf else real_identity(p))
    with pytest.raises(ValueError, match="CACHE_OWNER_MISMATCH"):
        c._read()
    with pytest.raises(ValueError, match="CACHE_OWNER_MISMATCH"):
        c._write({"v": 1})
    assert leaf.read_bytes() == before
    assert c.reuse() is None
    monkeypatch.setattr(wake_readiness_cache, "_private_identity", real_identity)

    # 3. Invalid leaf reparse/link under lock blocks read/write/reuse and never grants launch.
    leaf_stat = leaf.lstat()
    real_linked = _private_state._linked
    monkeypatch.setattr(
        _private_state, "_linked",
        lambda info: (info.st_dev, info.st_ino) == (leaf_stat.st_dev, leaf_stat.st_ino)
        or real_linked(info))
    with pytest.raises(PrivateStateError, match="LOCATION_INVALID"):
        c._read()
    with pytest.raises(PrivateStateError, match="LOCATION_INVALID"):
        c._write({"v": 1})
    assert leaf.read_bytes() == before
    assert c.reuse() is None

    fallback_calls = []

    def fallback(env, *, launch, opt_in):
        fallback_calls.append((launch, opt_in))
        return {"status": "NOT_RUNNING", "cdp_verified": False, "launched": False}

    monkeypatch.setattr(ca, "run", fallback)
    result = c.acquire(opt_in_launch=False)
    assert result["status"] == "NOT_RUNNING"
    assert fallback_calls == [(False, False)]


def test_cache_two_precreated_instances_concurrent_barrier_read_write(
        tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    private = provision(tmp_path / "private")
    cache_a = _real_cache(tmp_path, monkeypatch, private=private, checkout=checkout)
    cache_b = _real_cache(tmp_path, monkeypatch, private=private, checkout=checkout)
    cache_a.remember_verified()
    fp = cache_a._fingerprint()

    for i in range(5):
        record = {
            "v": 1, "fingerprint": fp, "pid": 15924,
            "creation": f"2026-11-02T12:30:0{i}.0000000Z", "session": 1,
        }
        barrier = threading.Barrier(2)

        def do_write():
            barrier.wait(timeout=5)
            cache_a._write(record)
            return "WROTE"

        def do_read():
            barrier.wait(timeout=5)
            return cache_b._read()

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_w = pool.submit(do_write)
            fut_r = pool.submit(do_read)
            assert fut_w.result() == "WROTE"
            seen = fut_r.result()
        assert seen["v"] == 1 and seen["fingerprint"] == fp and seen["pid"] == 15924
        assert cache_b._read() == record
