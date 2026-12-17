"""Synthetic Windows subprocess/FFmpeg proof, never a live PULSE installation.

All inputs, prompts, process fault hooks and audit logs live in pytest temp.
The fixture sitecustomize audits the real `python -m ...attended_cli` process;
it is not an in-process CLI substitute and adds no runtime fault switches.
"""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import time
import zlib

import pytest

from ai_commerce.media.base import MediaValidationError
from ai_commerce.production_runtime import attended_worker as worker
from ai_commerce.production_runtime import receipt as receipt_owner
from ai_commerce.production_runtime.contracts import canonical_bytes, draft_authorization, parse_contract, seal_contract
from ai_commerce.production_runtime.journal import EffectTarget, Journal, JournalHold, Lease
from ai_commerce.production_runtime.recovery import recover
from ai_commerce.production_runtime.receipt import ReceiptHold, parse_packet, put_new
from ai_commerce.production_runtime.state_machine import Event, EventKind

ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, "-m", "ai_commerce.production_runtime.attended_cli"]
PRIVATE_TEXT = "SYNTHETIC_PRIVATE_BRIEF_đừng_xuất_customer_fixture"


@pytest.fixture
def source_tree(tmp_path, monkeypatch):
    assert ROOT != tmp_path and ROOT not in tmp_path.parents
    root = tmp_path / "shipped"
    module = root / "production_runtime" / "attended_worker.py"
    module.parent.mkdir(parents=True)
    module.write_bytes(b"# synthetic shipped worker\n")
    monkeypatch.setattr(worker, "__file__", str(module))
    return root, module


def legacy_source_digest(root):
    digest = sha256()
    for path in sorted(root.rglob("*.py")):
        name = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(name).to_bytes(4, "big") + name + sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def test_anchor_checks_every_retained_prefix_in_one_verified_read(tmp_path, monkeypatch):
    from dataclasses import asdict

    journal = Journal.create(str(tmp_path / "journal.sqlite"), journal_id="fixture:anchors",
                             source_sha=worker.SOURCE_SHA)
    genesis = journal.inspect().checkpoint
    lease = journal.acquire(owner="writer:anchors", at=10, ttl=100, event_id="lease:acquire")
    prior = journal.inspect().checkpoint
    journal.release(lease, at=11, event_id="lease:release")
    latest = journal.inspect().checkpoint

    def write(checkpoint):
        path = tmp_path / f"checkpoint-{checkpoint.position:06d}.json"
        path.write_bytes(canonical_bytes(asdict(checkpoint)))
        return path

    for checkpoint in (genesis, prior, latest):
        write(checkpoint)
    calls = []
    original = Journal._verify

    def counted(self, conn, **kwargs):
        calls.append(self.anchor)
        return original(self, conn, **kwargs)

    monkeypatch.setattr(Journal, "_verify", counted)
    anchored, history = worker._anchor(tmp_path, journal)
    assert anchored.anchor == history.checkpoint == latest and calls == [latest]
    assert anchored.inspect() == history and calls == [latest, latest]

    # A valid latest checkpoint must not hide damage to any older prefix.
    for bad in (replace(genesis, generation=1), replace(prior, sha256="0" * 64),
                replace(prior, generation=prior.generation + 1),
                replace(prior, journal_id="fixture:foreign")):
        path = write(bad)
        with pytest.raises(JournalHold):
            worker._anchor(tmp_path, journal)
        write(genesis if bad.position == 0 else prior)
        assert path.is_file()
    future = write(replace(latest, position=latest.position + 1))
    with pytest.raises(JournalHold, match="^ROLLED_BACK_OR_TRUNCATED_JOURNAL$"):
        worker._anchor(tmp_path, journal)
    future.unlink()
    anchored, history = worker._anchor(tmp_path, journal)
    assert anchored.anchor == history.checkpoint == latest


def test_read_verifies_retained_checkpoints_without_unanchored_replay(case, monkeypatch):
    from dataclasses import asdict

    root = case["private"]
    directive, _, intent = worker._inputs(**case["args"])
    (root / "intent.json").write_bytes(canonical_bytes(intent))
    journal = Journal.create(str(root / "journal.sqlite"), journal_id=intent["journal_id"],
                             source_sha=intent["source_sha"])
    genesis = journal.inspect().checkpoint
    worker._checkpoint(root, journal)
    lease = journal.acquire(owner="writer:read", at=10, ttl=100, event_id="lease:read")
    worker._checkpoint(root, journal)
    journal.create_journey(directive, directive_ref="directive:" + intent["directive_sha256"],
                           lease=lease, at=11, event_id="event:input-accepted")
    worker._checkpoint(root, journal)
    expected = journal.inspect()
    calls, snapshots = [], []
    original = Journal._verify

    def counted(self, conn, **kwargs):
        calls.append((self.anchor, kwargs.get("checkpoints", ())))
        verified = original(self, conn, **kwargs)
        snapshots.append(verified)
        return verified

    monkeypatch.setattr(Journal, "_verify", counted)
    before = Path(journal.path).read_bytes()
    anchored, history, result = worker._read(root, directive, intent)
    assert history == expected and anchored.anchor == expected.checkpoint
    assert result.state == "INPUT_VALIDATED"
    assert len(calls) == 1 and calls[0][0] == expected.checkpoint
    assert len(calls[0][1]) == 2 and genesis in calls[0][1]
    assert len(snapshots) == 1 and history is snapshots[0]
    assert Path(journal.path).read_bytes() == before

    # A correct latest anchor does not excuse a damaged older one.
    (root / "checkpoint-000000.json").write_bytes(
        canonical_bytes(asdict(replace(genesis, sha256="0" * 64))))
    calls.clear()
    with pytest.raises(JournalHold, match="^CHECKPOINT_MISMATCH$"):
        worker._read(root, directive, intent)
    assert len(calls) == 1 and calls[0][0] == expected.checkpoint
    assert Path(journal.path).read_bytes() == before

    # A new independent read must see a valid append after the original
    # snapshot, even when the retained latest checkpoint has not advanced.
    (root / "checkpoint-000000.json").write_bytes(canonical_bytes(asdict(genesis)))
    journal.release(lease, at=12, event_id="lease:released")
    changed = Path(journal.path).read_bytes()
    calls.clear()
    snapshots.clear()
    next_anchored, next_history, next_result = worker._read(root, directive, intent)
    assert len(calls) == len(snapshots) == 1 and next_history is snapshots[0]
    assert next_anchored.anchor == anchored.anchor == expected.checkpoint
    assert next_history.records[:-1] == history.records
    assert next_history.checkpoint.position == history.checkpoint.position + 1
    assert history.lease == lease and next_history.lease is None
    assert next_result.state == result.state == "INPUT_VALIDATED"
    assert Path(journal.path).read_bytes() == changed


@pytest.mark.parametrize("size", [0, 131072, 131073, 3 * 65536 + 17, 8 * 1024 * 1024])
def test_runtime_hash_streams_full_source_with_legacy_delimiter(source_tree, monkeypatch, size):
    root, _ = source_tree
    path = root / "large.py"
    # Sparse creation bounds fixture allocation even at the exact source cap.
    with path.open("wb") as stream:
        stream.truncate(size)
        if size:
            stream.seek(size - 1)
            stream.write(b"z")
    (root / "z.py").write_bytes(b"# last\n")
    expected = legacy_source_digest(root)
    original, reads = os.read, []
    def bounded_read(fd, count):
        assert 0 < count <= 65536
        block = original(fd, count)
        reads.append(len(block))
        return block
    def forbidden(*args, **kwargs):
        pytest.fail("source hashing used the document reader or one-shot allocation")
    monkeypatch.setattr(os, "read", bounded_read)
    monkeypatch.setattr(worker, "_bytes", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    assert worker._runtime_hash() == expected
    assert sum(reads) == size + len(b"# last\n") + len(b"# synthetic shipped worker\n")


def test_local_existing_path_uses_nofollow_metadata_without_redundant_probes(source_tree, monkeypatch):
    root, module = source_tree
    absent = root / "absent.py"
    assert worker._local(str(absent), missing=True, under=root) == absent
    with pytest.raises(worker.WorkerHold, match="^LOCAL_PATH_MISSING$"):
        worker._local(str(absent))
    with pytest.raises(worker.WorkerHold, match="^LOCAL_PATH_MISSING$"):
        worker._local(str(absent / "child"), missing=True)
    def redundant(*args, **kwargs):
        pytest.fail("existing-path validation repeated a follow-link stat")
    with monkeypatch.context() as mp:
        for name in ("exists", "is_file", "is_dir"):
            mp.setattr(Path, name, redundant)
        assert worker._local(str(module), under=root) == module
        assert worker._local(str(root), directory=True) == root
        with pytest.raises(worker.WorkerHold, match="^LOCAL_PATH_TYPE_INVALID$"):
            worker._local(str(module), directory=True)
        with pytest.raises(worker.WorkerHold, match="^LOCAL_PATH_TYPE_INVALID$"):
            worker._local(str(root))
        with pytest.raises(worker.WorkerHold, match="^ASSET_PATH_ESCAPE$"):
            worker._local(str(module), under=root / "other")


@pytest.mark.parametrize("metadata", [False, True])
def test_local_builds_lexical_ancestors_once_without_caching_metadata(source_tree, monkeypatch, metadata):
    root, module = source_tree
    original = Path.parents
    lookups = []
    def observe(path):
        if path == module:
            lookups.append(path)
        return original.__get__(path, type(path))

    monkeypatch.setattr(Path, "parents", property(observe))
    checks = [worker._local(str(module), under=root, metadata=metadata) for _ in range(2)]
    if metadata:
        (first, one), (second, two) = checks
        assert first == second == module and one is not two
        assert one.st_ino == two.st_ino and one.st_size == two.st_size
    else:
        assert checks == [module, module]
    assert lookups == [module, module]


def test_local_compiled_path_predicate_matches_legacy_and_rejects_before_io(source_tree, monkeypatch):
    root, module = source_tree
    for value in ("", *map(chr, range(256)), "\u0100", "\u1ebf", "\U0001f600", "normal.txt"):
        assert bool(worker._PATH_AMBIGUOUS_CHAR.search(value)) == any(
            ord(c) < 32 or c in ':<>|?*' for c in value)
    assert worker._local(str(module), under=root) == module
    def no_io(*args, **kwargs):
        pytest.fail("ambiguous or device path reached filesystem metadata")
    with monkeypatch.context() as mp:
        mp.setattr(Path, "lstat", no_io)
        for char in (*map(chr, range(1, 32)), *':<>|?*'):
            with pytest.raises(worker.WorkerHold, match="^PATH_AMBIGUITY_DENIED$"):
                worker._local(str(root / ("bad" + char + "name")))
        for name in ("con.txt", "COM0.py", "lpt9", "NUL.txt", "aux", "PRN"):
            with pytest.raises(worker.WorkerHold, match="^DEVICE_PATH_DENIED$"):
                worker._local(str(root / name))
        for name in ("bad.", "bad "):
            with pytest.raises(worker.WorkerHold, match="^PATH_AMBIGUITY_DENIED$"):
                worker._local(str(root / name))


def test_render_tree_preflight_denies_unsafe_or_oversized_paths_without_reading_contents(tmp_path, monkeypatch):
    root = tmp_path / "e01-test"
    root.mkdir()
    child = root / "custody"
    child.mkdir()
    movie = root / "video.mp4"
    movie.write_bytes(b"test video")
    other = child / "manifest.json"
    other.write_bytes(b"{}")
    expected = sha256(canonical_bytes({
        "video.mp4": sha256(movie.read_bytes()).hexdigest(),
        "custody/manifest.json": sha256(other.read_bytes()).hexdigest(),
    })).hexdigest()
    assert worker._tree_hash(root) == expected

    def no_content(*args, **kwargs):
        pytest.fail("tree preflight read file contents")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_bytes", no_content)
        assert worker._tree_hash(root, preflight=True) is None
        patch.setattr(worker.service, "inspect", lambda *a, **k: pytest.fail("unsafe tree reached A06"))
        patch.setattr(worker.service, "verify", lambda *a, **k: pytest.fail("unsafe tree reached native decode"))
        intent = {"render_ref": "local:e01-test"}
        with monkeypatch.context() as limit:
            limit.setattr(worker, "MAX_TREE_BYTES", movie.stat().st_size)
            with pytest.raises(worker.WorkerHold, match="^LOCAL_OUTPUT_LIMIT$"):
                worker._verify(tmp_path, None, intent)
        original = Path.is_symlink
        patch.setattr(Path, "is_symlink", lambda p: p == other or original(p))
        with pytest.raises(worker.WorkerHold, match="^PATH_LINK_DENIED$"):
            worker._verify(tmp_path, None, intent)

    assert worker._tree_hash(root) == expected


def test_runtime_hash_reuses_fresh_nofollow_target_observations(source_tree, monkeypatch):
    root, module = source_tree
    expected = legacy_source_digest(root)
    original_lstat = Path.lstat
    original_local = worker._local
    original_symlink = Path.is_symlink
    original_junction = getattr(Path, "is_junction", lambda self: False)
    target_stats, source_guards, links, junctions = [], [], [], []
    in_guard = False

    def observed_lstat(path, *args, **kwargs):
        # Count direct worker nofollow observations, not pathlib's own
        # implementation of the separately retained link/junction predicates.
        caller = sys._getframe(1)
        if path == module and caller.f_globals.get("__name__") == worker.__name__:
            target_stats.append((caller.f_code.co_name, in_guard))
        return original_lstat(path, *args, **kwargs)

    def observed_local(value, **kwargs):
        nonlocal in_guard
        in_guard = True
        try:
            result = original_local(value, **kwargs)
        finally:
            in_guard = False
        if Path(value) == module:
            assert kwargs.get("metadata") is True
            assert result[0] == module and result[1].st_size == module.stat().st_size
            source_guards.append(result[1])
        return result

    def observed_symlink(path):
        if path == module:
            links.append(path)
        return original_symlink(path)

    def observed_junction(path):
        if path == module:
            junctions.append(path)
        return original_junction(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", observed_lstat)
        patch.setattr(Path, "is_symlink", observed_symlink)
        patch.setattr(Path, "is_junction", observed_junction, raising=False)
        patch.setattr(worker, "_local", observed_local)
        assert worker._runtime_hash() == expected

    # Two complete inventories and three independent source custody boundaries.
    assert target_stats == [
        ("inventory", False), ("_local", True), ("_local", True),
        ("_local", True), ("inventory", False),
    ]
    assert len(source_guards) == len(links) == len(junctions) == 3
    assert all(left is not right for i, left in enumerate(source_guards)
               for right in source_guards[i + 1:])


def test_runtime_hash_current_sources_match_legacy_digest(record_property):
    root = Path(worker.__file__).parent.parent
    files = sorted(root.rglob("*.py"))
    # The checked-in module sizes are not an invariant: transport.py may
    # legitimately shrink below MAX_BYTES. Oversized streaming is exercised
    # independently with explicit 128 KiB/8 MiB fixtures above.
    expected = legacy_source_digest(root)
    assert worker._runtime_hash() == expected
    record_property("shipped_python_modules", len(files))
    record_property("runtime_sha256", expected)


def test_runtime_hash_small_source_and_document_limit_are_unchanged(source_tree):
    root, module = source_tree
    assert worker._bytes(module) == module.read_bytes()
    assert worker._runtime_hash() == legacy_source_digest(root)
    large = root / "large.py"
    with large.open("wb") as stream:
        stream.truncate(worker.MAX_BYTES + 1)
    assert worker.MAX_BYTES == 131072
    with pytest.raises(worker.WorkerHold, match="^LOCAL_FILE_TOO_LARGE$"):
        worker._bytes(large)
    assert worker._runtime_hash() == legacy_source_digest(root)


def test_runtime_hash_rejects_oversized_source_before_read(source_tree, monkeypatch):
    root, _ = source_tree
    with (root / "oversized.py").open("wb") as stream:
        stream.truncate(8 * 1024 * 1024 + 1)
    monkeypatch.setattr(os, "read", lambda *args: pytest.fail("oversized source was read"))
    with pytest.raises(worker.WorkerHold, match="^SOURCE_FILE_TOO_LARGE$"):
        worker._runtime_hash()


def test_runtime_hash_module_inventory_is_bounded(source_tree):
    root, _ = source_tree
    for index in range(1023):
        (root / f"module-{index:04d}.py").write_bytes(b"")
    assert worker._runtime_hash() == legacy_source_digest(root)
    (root / "overflow.py").write_bytes(b"")
    with pytest.raises(worker.WorkerHold, match="^SOURCE_TREE_LIMIT$"):
        worker._runtime_hash()


@pytest.mark.parametrize("operation", ["disappear", "replace", "permission"])
def test_runtime_hash_open_races_hold(source_tree, monkeypatch, operation):
    root, module = source_tree
    original, attempted = os.open, []
    def raced(path, flags, *args, **kwargs):
        if Path(path) == module:
            attempted.append(path)
            if operation == "permission":
                raise PermissionError("PRIVATE_PATH_MUST_NOT_LEAVE_WORKER")
            module.unlink()
            if operation == "replace":
                module.write_bytes(b"# replacement\n")
        return original(path, flags, *args, **kwargs)
    monkeypatch.setattr(os, "open", raced)
    with pytest.raises(worker.WorkerHold, match="^SOURCE_TREE_(DRIFT|UNREADABLE)$"):
        worker._runtime_hash()
    assert attempted


@pytest.mark.parametrize("mutation", ["rewrite", "truncate", "grow", "grow-past-cap", "permission"])
def test_runtime_hash_changes_during_stream_hold(source_tree, monkeypatch, mutation):
    root, module = source_tree
    with module.open("wb") as stream:
        stream.truncate(2 * 65536 + 1)
    before = module.stat()
    original, changed, read_sizes = os.read, False, []
    def raced(fd, count):
        nonlocal changed
        assert 0 < count <= 65536
        read_sizes.append(count)
        if mutation == "permission":
            raise PermissionError("PRIVATE_SOURCE_READ_DENIED")
        block = original(fd, count)
        if not changed:
            changed = True
            with module.open("r+b") as stream:
                if mutation == "rewrite":
                    stream.seek(65536)
                    stream.write(b"x")
                else:
                    stream.truncate({"truncate": 1, "grow": before.st_size + 1,
                                     "grow-past-cap": 8 * 1024 * 1024 + 1}[mutation])
            os.utime(module, ns=(before.st_atime_ns, before.st_mtime_ns + 1000000000))
        return block
    monkeypatch.setattr(os, "read", raced)
    with pytest.raises(worker.WorkerHold, match="^SOURCE_(TREE_(DRIFT|UNREADABLE)|FILE_TOO_LARGE)$"):
        worker._runtime_hash()
    assert read_sizes


@pytest.mark.parametrize("mutation", ["add", "remove", "change-earlier", "unreadable-directory"])
def test_runtime_hash_rechecks_complete_inventory(source_tree, monkeypatch, mutation):
    root, module = source_tree
    earlier = root / "a.py"
    earlier.write_bytes(b"# original\n")
    original, scans = os.scandir, 0
    def raced(path):
        nonlocal scans
        if Path(path) == root:
            scans += 1
            if scans == 2:
                if mutation == "add":
                    (root / "new.py").write_bytes(b"# new\n")
                elif mutation == "remove":
                    earlier.unlink()
                elif mutation == "change-earlier":
                    earlier.write_bytes(b"# changed\n")
                else:
                    raise PermissionError("PRIVATE_DIRECTORY_DENIED")
        return original(path)
    monkeypatch.setattr(os, "scandir", raced)
    with pytest.raises(worker.WorkerHold, match="^SOURCE_TREE_(DRIFT|UNREADABLE)$"):
        worker._runtime_hash()
    assert scans == 2



@pytest.mark.parametrize("mutation", ["create", "remove", "rewrite"])
def test_runtime_hash_accepts_bytecode_only_cache_churn_between_scans(source_tree, monkeypatch, mutation):
    """Unrelated imports may mutate pyc caches between two source inventories."""
    root, _ = source_tree
    cache = root / "production_runtime" / "__pycache__"
    bytecode = cache / "attended_worker.cpython-311.pyc"
    if mutation != "create":
        cache.mkdir()
        bytecode.write_bytes(b"initial bytecode")
    expected = legacy_source_digest(root)
    original, scans = os.scandir, 0

    def raced(path):
        nonlocal scans
        if Path(path) == root:
            scans += 1
            if scans == 2:
                if mutation == "create":
                    cache.mkdir()
                    bytecode.write_bytes(b"created bytecode")
                elif mutation == "remove":
                    bytecode.unlink()
                    cache.rmdir()
                else:
                    bytecode.write_bytes(b"new bytecode from concurrent worker")
        return original(path)

    monkeypatch.setattr(os, "scandir", raced)
    assert worker._runtime_hash() == expected
    assert scans == 2


def test_runtime_hash_rejects_new_python_source_even_inside_cache_directory(source_tree, monkeypatch):
    """Cache tolerance must not hide a new real Python source or path swap."""
    root, _ = source_tree
    expected = legacy_source_digest(root)
    original, scans = os.scandir, 0
    def raced(path):
        nonlocal scans
        if Path(path) == root:
            scans += 1
            if scans == 2:
                cache = root / "production_runtime" / "__pycache__"
                cache.mkdir()
                (cache / "unexpected.py").write_bytes(b"# new shipped python source\\n")
        return original(path)
    monkeypatch.setattr(os, "scandir", raced)
    with pytest.raises(worker.WorkerHold, match="^SOURCE_TREE_DRIFT$"):
        worker._runtime_hash()
    assert scans == 2
    assert expected != legacy_source_digest(root)


def test_runtime_hash_cannot_accept_an_incomplete_worker_inventory(source_tree):
    _, module = source_tree
    module.unlink()
    with pytest.raises(worker.WorkerHold, match="^SOURCE_TREE_DRIFT$"):
        worker._runtime_hash()


@pytest.mark.parametrize("kind", ["symlink", "junction", "reparse"])
def test_runtime_hash_structural_path_guards_before_read(source_tree, monkeypatch, kind):
    _, module = source_tree
    if kind in {"symlink", "junction"}:
        method = "is_symlink" if kind == "symlink" else "is_junction"
        original = getattr(Path, method, lambda self: False)
        monkeypatch.setattr(Path, method, lambda p: p == module or original(p), raising=False)
    else:
        original = Path.lstat
        class ReparseStat:
            st_file_attributes = 0x400
            def __init__(self, info):
                self.info = info
            def __getattr__(self, key):
                return getattr(self.info, key)
        monkeypatch.setattr(Path, "lstat", lambda p, **kw:
                            ReparseStat(original(p, **kw)) if p == module else original(p, **kw))
    monkeypatch.setattr(os, "read", lambda *args: pytest.fail("link/reparse source was read"))
    with pytest.raises(worker.WorkerHold, match="^PATH_(LINK|REPARSE)_DENIED$"):
        worker._runtime_hash()


def test_runtime_hash_opened_identity_checked_before_any_contents(source_tree, tmp_path, monkeypatch):
    _, module = source_tree
    external = tmp_path / "private.py"
    external.write_bytes(b"PRIVATE_EXTERNAL_SOURCE_MUST_NOT_BE_READ")
    original, attempted = os.open, []
    def substituted(path, flags, *args, **kwargs):
        attempted.append(path)
        return original(external if Path(path) == module else path, flags, *args, **kwargs)
    monkeypatch.setattr(os, "open", substituted)
    monkeypatch.setattr(os, "read", lambda *args: pytest.fail("substituted source target was read"))
    with pytest.raises(worker.WorkerHold, match="^SOURCE_TREE_DRIFT$"):
        worker._runtime_hash()
    assert attempted == [module]


@pytest.mark.parametrize("kind", ["file-symlink", "directory-symlink", "junction"])
def test_runtime_hash_native_links_cannot_escape(source_tree, tmp_path, monkeypatch, kind):
    root, _ = source_tree
    external = tmp_path / "private-sources"
    external.mkdir()
    secret = external / "secret.py"
    secret.write_bytes(b"PRIVATE_EXTERNAL_SOURCE_MUST_NOT_BE_READ")
    link = root / ("escape.py" if kind == "file-symlink" else "escape")
    try:
        if kind == "junction":
            assert sys.platform == "win32", "MATERIAL_UNPROVEN_WINDOWS_REQUIRED"
            import _winapi
            _winapi.CreateJunction(str(external), str(link))
        else:
            link.symlink_to(secret if kind == "file-symlink" else external,
                            target_is_directory=kind == "directory-symlink")
    except OSError:
        pytest.skip("UNPROVEN_NATIVE_SOURCE_LINK: host denies link creation")
    monkeypatch.setattr(os, "read", lambda *args: pytest.fail("external source contents were read"))
    with pytest.raises(worker.WorkerHold, match="^PATH_(LINK|REPARSE)_DENIED$"):
        worker._runtime_hash()


def png(red):
    def chunk(kind, content):
        return struct.pack(">I", len(content)) + kind + content + struct.pack(">I", zlib.crc32(kind + content) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress((b"\x00" + bytes((red, 20, 180)) * 16) * 16)) + chunk(b"IEND", b""))


SITE = '''
import os,sys,json,socket,subprocess
from pathlib import Path
audit=Path(os.environ["B03_TEST_AUDIT"])
def record(value):
    with audit.open("a",encoding="utf-8") as f: f.write(json.dumps(value)+"\\n")
def deny(*a,**k):
    record({"denied_network":True})
    raise RuntimeError("TEST_NETWORK_DENIED")
socket.create_connection=deny
socket.getaddrinfo=deny
for n in ("connect","connect_ex","sendto"): setattr(socket.socket,n,deny)
allowed={str(Path(os.environ[n]).resolve()).lower() for n in ("B03_FFMPEG","B03_FFPROBE")}
approved=[]
real_popen=subprocess.Popen
class CheckedPopen(real_popen):
    def __init__(self,argv,*args,**kwargs):
        if (not isinstance(argv,(tuple,list)) or not argv or kwargs.get("shell",False)
            or str(Path(argv[0]).resolve()).lower() not in allowed
            or (kwargs.get("executable") is not None and
                str(Path(kwargs["executable"]).resolve()).lower()!=str(Path(argv[0]).resolve()).lower())):
            record({"denied_process":True}); raise RuntimeError("TEST_PROCESS_DENIED")
        approved.append((subprocess.list2cmdline(argv),list(argv)))
        record({"media_process":Path(argv[0]).stem.lower(),"decode":"-xerror" in argv})
        super().__init__(argv,*args,**kwargs)
subprocess.Popen=CheckedPopen
def audit_event(name,args):
    if name.startswith("socket.") and name not in {"socket.__new__"}: deny()
    if name=="subprocess.Popen":
        exe,argv,cwd,env=args
        # CPython Windows converts an argv list to a command-line string before
        # its audit event. Accept only the exact prechecked conversion, with
        # shell=False and a pinned local executable; never parse arbitrary text.
        if not approved:
            record({"denied_process":True}); raise RuntimeError("TEST_PROCESS_DENIED")
        cmdline,original=approved.pop(0)
        if ((argv!=cmdline if isinstance(argv,str) else list(argv)!=original)
            or (exe is not None and str(Path(exe).resolve()).lower()!=str(Path(original[0]).resolve()).lower())):
            record({"denied_process":True}); raise RuntimeError("TEST_PROCESS_DENIED")
sys.addaudithook(audit_event)
from ai_commerce.production_runtime import attended_worker as w
real=w.service.run
def counted(*a,**k):
    record({"render_call":True,"pid":os.getpid()})
    return real(*a,**k)
w.service.run=counted
def cut(name):
    if name==os.environ.get("B03_TEST_CUT"):
        print("B03_CUT="+name,flush=True)
        sys.stdin.readline()
w._step=cut
record({"python_pid":os.getpid()})
'''


def make_case(tmp_path):
    asset_dir, private, exports, hooks = (tmp_path / x for x in ("assets", "private", "export", "hooks"))
    for path in (asset_dir, private, exports, hooks):
        path.mkdir()
    assets, selections = [], []
    for index, red in enumerate((40, 200)):
        image = asset_dir / f"synthetic-{index}.png"
        image.write_bytes(png(red))
        digest = sha256(image.read_bytes()).hexdigest()
        ref = "asset:" + digest
        selections.append(ref + "=" + str(image))
        assets.append({"ref": ref, "sha256": digest, "evidence_type": "SYNTHETIC_FIXTURE",
                       "rights": {"status": "NOT_APPLICABLE", "ref": None, "sha256": None}})
    body = {"schema_version": "CreativeDirective.v1", "journey_id": "journey:" + "1" * 32,
        "source_sha": worker.SOURCE_SHA, "directive_version": 1,
        "creative": {"freeform": PRIVATE_TEXT, "product_ref": None},
        "scope": {"action_class": "EXPORT_DRAFT", "provider_ref": None,
                  "account_ref": None, "surface": None, "asset_sha256": None},
        "assets": assets, "action_classes": ["EXPORT_DRAFT"], "allowed_tools": [worker.TOOL],
        "provenance": {"actor": "FIXTURE", "actor_ref": "fixture:" + "2" * 32,
                       "evidence_type": "SYNTHETIC_FIXTURE", "source_ref": "local:" + "3" * 32,
                       "source_sha": worker.SOURCE_SHA}, "authorization": draft_authorization()}
    directive = tmp_path / "directive.json"
    directive.write_bytes(seal_contract("CreativeDirective", body).raw)
    (hooks / "sitecustomize.py").write_text(SITE, encoding="utf-8")
    audit = tmp_path / "audit.jsonl"
    env = os.environ.copy()
    env.update(PYTHONPATH=os.pathsep.join((str(hooks), str(ROOT / "src"))),
        B03_TEST_AUDIT=str(audit), B03_FFMPEG=shutil.which("ffmpeg") or "UNAVAILABLE",
        B03_FFPROBE=shutil.which("ffprobe") or "UNAVAILABLE")
    env.pop("B03_TEST_CUT", None)
    args = {"directive_path": str(directive), "assets": tuple(selections), "rights": (),
        "asset_root": str(asset_dir), "source_sha": worker.SOURCE_SHA, "human_attended": True}
    return {"root": tmp_path, "private": private, "exports": exports, "body": body,
            "args": args, "env": env, "audit": audit}


@pytest.fixture
def case(tmp_path):
    return make_case(tmp_path)


def arguments(case, command, extra=()):
    arg = case["args"]
    result = [command, "--human-attended", "--directive", arg["directive_path"],
        "--source-sha", arg["source_sha"], "--asset-root", arg["asset_root"],
        "--private-dir", str(case["private"])]
    for value in arg["assets"]:
        result += ["--asset", value]
    for value in arg["rights"]:
        result += ["--rights", value]
    if command == "export":
        result += ["--destination", str(case["exports"])]
    return [*result, *extra]


def cli(case, command, extra=(), expected=0):
    response = subprocess.run([*CLI, *arguments(case, command, extra)], env=case["env"],
        cwd=case["root"], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert response.returncode == expected, (response.returncode, response.stdout, response.stderr)
    assert PRIVATE_TEXT not in response.stdout + response.stderr
    assert str(case["root"]) not in response.stdout + response.stderr
    return response


def audit(case):
    return [json.loads(line) for line in case["audit"].read_text().splitlines()]


def render_count(case):
    return sum(row.get("render_call", False) for row in audit(case))


def journal(case):
    intent = json.loads((case["private"] / "intent.json").read_bytes())
    return Journal.open(str(case["private"] / "journal.sqlite"), journal_id=intent["journal_id"], source_sha=worker.SOURCE_SHA)


def rewrite(case, body=None):
    Path(case["args"]["directive_path"]).write_bytes(seal_contract("CreativeDirective", body or case["body"]).raw)


def require_media():
    # Missing material prerequisites are a failed proof, never a skipped PASS.
    assert sys.platform == "win32", "MATERIAL_UNPROVEN_WINDOWS_REQUIRED"
    assert shutil.which("ffmpeg") and shutil.which("ffprobe"), "MATERIAL_UNPROVEN_FFMPEG_REQUIRED"


def test_windows_selfhost_real_separate_process_mp4_reopen_and_identical_export(case, record_property):
    require_media()
    # Windows can recycle a PID after a process exits. Correlate each
    # synchronous CLI launch with exactly one child startup audit instead.
    def checked_cli(command):
        offset = len(audit(case)) if case["audit"].exists() else 0
        result = cli(case, command)
        startups = [row["python_pid"] for row in audit(case)[offset:] if "python_pid" in row]
        assert len(startups) == 1
        assert type(startups[0]) is int and startups[0] > 0 and startups[0] != os.getpid()
        return result

    first = checked_cli("run")
    assert json.loads(first.stdout)["state"] == "WAIT_BRAIN"
    before = journal(case).inspect()
    assert len([r for r in before.records if r.journey_id]) == 4
    assert [r.data().get("kind", r.kind) for r in before.records if r.journey_id] == [
        "JOURNEY_CREATED", "START", "OUTPUT_READY", "QA_PASSED"]
    assert json.loads(checked_cli("inspect").stdout)["journal_sequence"] == 4
    checked_cli("resume")
    assert journal(case).inspect() == before
    first_export = json.loads(checked_cli("export").stdout)
    saved = {p.name: p.read_bytes() for p in case["exports"].iterdir()}
    second_export = json.loads(checked_cli("export").stdout)
    assert first_export == second_export
    assert saved == {p.name: p.read_bytes() for p in case["exports"].iterdir()}
    receipt = parse_contract("ProductJourneyReceipt", saved["ProductJourneyReceipt.v1.json"]).to_dict()
    packet = parse_packet(saved["attended-evidence.json"])
    assert receipt["brain_decision"] is None and receipt["effect"]["status"] == "NONE"
    assert receipt["state"] == "WAIT_BRAIN" and receipt["authorization"] == draft_authorization()
    assert all(p["evidence_type"] == "SYNTHETIC_FIXTURE" for p in receipt["owner_evidence_refs"])
    assert packet["local_artifact"]["ffprobe_full_decode"] is True
    assert packet["local_artifact"]["origin"] == "LOCAL_IMPORT"
    assert packet["provider_network_calls"] == packet["paid_generation_calls"] == packet["publish_calls"] == 0
    assert before.records[1].data()["product_ref"] is None
    assert render_count(case) == 1
    assert sum("python_pid" in row for row in audit(case)) == 5
    assert any(row.get("media_process") == "ffprobe" for row in audit(case))
    assert any(row.get("media_process") == "ffmpeg" and row["decode"] for row in audit(case))
    assert not any(row.get("denied_network") or row.get("denied_process") for row in audit(case))
    for raw in [*saved.values(), (case["private"] / "journal.sqlite").read_bytes(),
                (case["private"] / "intent.json").read_bytes()]:
        assert PRIVATE_TEXT.encode() not in raw and str(case["root"]).encode() not in raw
    for name in ("artifact_sha256", "manifest_sha256", "tree_sha256"):
        record_property(name, packet["local_artifact"][name])
    record_property("receipt_file_sha256", first_export["receipt_file_sha256"])
    record_property("packet_sha256", first_export["packet_sha256"])
    record_property("journal_sequence", 4)
    record_property("independent_python_processes", 5)
    record_property("ffprobe_full_decode", True)


def stopped(case, cut):
    env = {**case["env"], "B03_TEST_CUT": cut}
    process = subprocess.Popen([*CLI, *arguments(case, "run")], env=env, cwd=case["root"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        marker = pool.submit(process.stdout.readline).result(timeout=50)
        assert marker.strip() == "B03_CUT=" + cut, marker
    except BaseException:
        process.kill()
        process.communicate(timeout=5)
        raise
    finally:
        pool.shutdown(wait=False)
    return process


@pytest.mark.parametrize("cut", ["before_start", "after_start", "after_a06", "after_output", "after_wait"])
def test_real_process_kill_at_commit_cuts_never_rerenders(case, cut, record_property):
    require_media()
    process = stopped(case, cut)
    process.kill()
    process.communicate(timeout=5)
    before = journal(case).inspect()
    cli(case, "run", expected=20)
    if cut in {"before_start", "after_start"}:
        cli(case, "resume", extra=("--reconcile-stopped-generation", "1"), expected=20)
        assert journal(case).inspect() == before
        assert render_count(case) == 0
        assert not list(case["private"].glob("e01-*"))
    else:
        if cut != "after_wait":
            cli(case, "resume", expected=20)  # No implicit abandoned lease takeover.
            assert journal(case).inspect() == before
        cli(case, "resume", extra=("--reconcile-stopped-generation", "1"))
        assert render_count(case) == 1
        cli(case, "export")
        assert len([r for r in journal(case).inspect().records if r.journey_id]) == 4
        assert json.loads(cli(case, "inspect").stdout)["state"] == "WAIT_BRAIN"
    record_property("actual_kill_cut", cut)
    record_property("render_calls", render_count(case))
    record_property("terminated_process_exit", process.returncode)


def test_two_genuine_processes_conflict_while_first_has_lease(case):
    process = stopped(case, "before_start")
    try:
        before = journal(case).inspect()
        assert "PROCESS_LOCK_BUSY" in cli(case, "run", expected=20).stderr
        assert "PROCESS_LOCK_BUSY" in cli(case, "resume", expected=20).stderr
        assert journal(case).inspect() == before
    finally:
        process.kill()
        process.communicate(timeout=5)


@pytest.mark.parametrize("mutation", ["digest", "json", "tool", "extra-tool", "publish", "generate",
    "source", "provenance", "private-source-ref", "brain-identity", "authorization", "unselected-asset"])
def test_invalid_ingress_never_calls_a06_or_creates_journal(case, mutation):
    body = deepcopy(case["body"])
    path = Path(case["args"]["directive_path"])
    if mutation == "digest":
        value = json.loads(path.read_bytes())
        value["creative"]["freeform"] = "Changed"
        path.write_bytes(canonical_bytes(value))
    elif mutation == "json":
        path.write_bytes(b'{"duplicate":1,"duplicate":2}')
    elif mutation == "tool":
        body["allowed_tools"] = ["tool:arbitrary-executable"]
    elif mutation == "extra-tool":
        body["allowed_tools"].append("tool:online-provider")
    elif mutation in {"publish", "generate"}:
        body["scope"]["action_class"] = "PUBLISH" if mutation == "publish" else "GENERATE_MEDIA"
        body["action_classes"] = [body["scope"]["action_class"]]
    elif mutation == "source":
        body["source_sha"] = body["provenance"]["source_sha"] = "0" * 40
    elif mutation == "provenance":
        body["provenance"]["actor"] = "UNKNOWN"
    elif mutation == "private-source-ref":
        body["provenance"]["source_ref"] = "customer:PRIVATE_CUSTOMER_SECRET"
    elif mutation == "brain-identity":
        body["provenance"].update(actor="CHATGPT_BRAIN", evidence_type="HUMAN_SUPPLIED")
    elif mutation == "authorization":
        value = json.loads(path.read_bytes())
        value["authorization"]["allow_network"] = True
        path.write_bytes(canonical_bytes(value))
    elif mutation == "unselected-asset":
        case["args"]["assets"] = case["args"]["assets"][:1]
    if mutation not in {"digest", "json", "authorization"}:
        rewrite(case, body)
    cli(case, "run", expected=20)
    assert not list(case["private"].iterdir())
    assert render_count(case) == 0


@pytest.mark.parametrize("bad", ["relative.png", r"\\server\share\asset.png", r"\\?\C:\asset.png",
    r"\\.\NUL", "C:/NUL.png", "C:/COM1/x.png", "C:/a/../b.png", "C:/a.png:stream", "C:/trailing./a.png"])
def test_ambiguous_asset_paths_hold_without_effect(case, bad):
    ref = case["args"]["assets"][0].split("=", 1)[0]
    case["args"]["assets"] = (ref + "=" + bad, case["args"]["assets"][1])
    cli(case, "run", expected=20)
    assert render_count(case) == 0 and not list(case["private"].iterdir())


def test_asset_path_escape_denied(case):
    original = case["args"]["assets"]
    ref, image = original[0].split("=", 1)
    other = case["root"] / "escape.png"
    other.write_bytes(Path(image).read_bytes())
    case["args"]["assets"] = (ref + "=" + str(other), original[1])
    cli(case, "run", expected=20)
    assert render_count(case) == 0


def test_real_windows_junction_denied_when_host_permits(case):
    assert sys.platform == "win32", "MATERIAL_UNPROVEN_WINDOWS_REQUIRED"
    import _winapi
    linked = case["root"] / "junction"
    try:
        _winapi.CreateJunction(case["args"]["asset_root"], str(linked))
    except OSError:
        pytest.skip("UNPROVEN_NATIVE_JUNCTION: host denies creation; lexical escape and structural link guard tested separately")
    original = case["args"]["assets"]
    ref, image = original[0].split("=", 1)
    case["args"]["assets"] = (ref + "=" + str(linked / Path(image).name), original[1])
    cli(case, "run", expected=20)
    assert render_count(case) == 0


def test_actual_file_symlink_when_host_permits(case):
    ref, image = case["args"]["assets"][0].split("=", 1)
    link = Path(case["args"]["asset_root"]) / "linked.png"
    try:
        link.symlink_to(image)
    except OSError:
        pytest.skip("UNPROVEN_NATIVE_FILE_SYMLINK: host denies creation; structural link guard tested separately")
    case["args"]["assets"] = (ref + "=" + str(link), case["args"]["assets"][1])
    cli(case, "run", expected=20)
    assert render_count(case) == 0


def test_structural_symlink_and_reparse_attribute_guards(case, monkeypatch):
    image = Path(case["args"]["assets"][0].split("=", 1)[1])
    original = Path.is_symlink
    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_symlink", lambda p: p == image or original(p))
        with pytest.raises(worker.WorkerHold, match="PATH_LINK_DENIED"):
            worker._local(str(image))
    # Covers the Python 3.11 fallback without asserting native link creation.
    from types import SimpleNamespace
    original_lstat = Path.lstat
    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", lambda p, **kw: SimpleNamespace(st_mode=original_lstat(p, **kw).st_mode,
            st_file_attributes=0x400) if p == image else original_lstat(p, **kw))
        patch.setattr(Path, "is_symlink", lambda p: False if p == image else original(p))
        patch.setattr(Path, "is_junction", lambda p: False, raising=False)
        with pytest.raises(worker.WorkerHold, match="PATH_REPARSE_DENIED"):
            worker._local(str(image))


@pytest.mark.parametrize("mutation", ["asset", "directive", "directive-file-bytes", "intent-source", "journal-corrupt", "journal-rollback", "output-missing", "output-partial", "output-corrupt", "output-foreign"])
def test_post_run_tamper_or_rollback_holds_without_rerender(case, mutation):
    require_media()
    cli(case, "run")
    render = next(case["private"].glob("e01-*"))
    if mutation == "asset":
        Path(case["args"]["assets"][0].split("=", 1)[1]).write_bytes(png(99))
    elif mutation == "directive":
        body = deepcopy(case["body"])
        body["creative"]["freeform"] = "Other directive"
        rewrite(case, body)
    elif mutation == "directive-file-bytes":
        path = Path(case["args"]["directive_path"])
        path.write_bytes(path.read_bytes() + b"\n")
    elif mutation == "intent-source":
        path = case["private"] / "intent.json"
        value = json.loads(path.read_bytes())
        value["runtime_sha256"] = "0" * 64
        path.write_bytes(canonical_bytes(value))
    elif mutation == "journal-corrupt":
        (case["private"] / "journal.sqlite").write_bytes(b"foreign journal")
    elif mutation == "journal-rollback":
        j = journal(case)
        # Exact old, internally valid database with independently retained tail anchors.
        other = case["root"] / "old.sqlite"
        Journal.create(str(other), journal_id=j.journal_id, source_sha=worker.SOURCE_SHA)
        shutil.copyfile(other, j.path)
    elif mutation == "output-missing":
        (render / "video.mp4").unlink()
    elif mutation == "output-partial":
        (render / "delivery.json").unlink()
    elif mutation == "output-corrupt":
        with (render / "video.mp4").open("ab") as stream:
            stream.write(b"corruption")
    else:
        request = render / "custody" / "e01" / "request.json"
        request.write_bytes(b"{}")
    before = (case["private"] / "journal.sqlite").read_bytes()
    cli(case, "resume", expected=20)
    cli(case, "export", expected=20)
    assert (case["private"] / "journal.sqlite").read_bytes() == before
    assert render_count(case) == 1


def test_stale_fence_and_exact_lease_reconciliation(case):
    process = stopped(case, "after_output")
    process.kill()
    process.communicate(timeout=5)
    j = journal(case)
    before = j.inspect()
    cli(case, "resume", extra=("--expected-generation", "999"), expected=20)
    cli(case, "resume", extra=("--reconcile-stopped-generation", "999"), expected=20)
    assert j.inspect() == before
    cli(case, "resume", extra=("--reconcile-stopped-generation", "1"))
    with pytest.raises(JournalHold):
        j.release(Lease(before.lease.owner, 1, before.lease.expires_at), at=int(time.time()), event_id="lease:stale")
    assert render_count(case) == 1


@pytest.mark.parametrize("damage", ["missing", "partial", "corrupt"])
def test_killed_after_a06_with_ambiguous_package_holds_without_mutation(case, damage):
    process = stopped(case, "after_a06")
    process.kill()
    process.communicate(timeout=5)
    render = next(case["private"].glob("e01-*"))
    if damage == "missing":
        (render / "video.mp4").unlink()
    elif damage == "partial":
        (render / "delivery.json").unlink()
    else:
        (render / "video.mp4").write_bytes(b"corrupt")
    before = journal(case).inspect()
    assert "PENDING_OFFLINE_EFFECT_RECONCILIATION" in cli(case, "resume",
        extra=("--reconcile-stopped-generation", "1"), expected=20).stderr
    assert journal(case).inspect() == before and render_count(case) == 1


def test_foreign_or_missing_journal_is_never_created_by_resume(case):
    cli(case, "resume", expected=20)
    assert not list(case["private"].iterdir())
    (case["private"] / "journal.sqlite").write_bytes(b"foreign")
    before = (case["private"] / "journal.sqlite").read_bytes()
    cli(case, "inspect", expected=20)
    cli(case, "run", expected=20)
    assert (case["private"] / "journal.sqlite").read_bytes() == before


def test_export_conflict_and_atomic_concurrent_byte_identical_publication(case):
    cli(case, "run")
    cli(case, "export")
    target = case["exports"] / "attended-evidence.json"
    target.write_bytes(b"divergent packet")
    before = (case["exports"] / "ProductJourneyReceipt.v1.json").read_bytes()
    cli(case, "export", expected=20)
    assert target.read_bytes() == b"divergent packet"
    assert (case["exports"] / "ProductJourneyReceipt.v1.json").read_bytes() == before
    atomic = case["exports"] / "atomic.json"
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(put_new, atomic, b"identical") for _ in range(2)]
        for future in futures:
            future.result(timeout=5)
    with pytest.raises(ReceiptHold):
        put_new(atomic, b"different")
    assert atomic.read_bytes() == b"identical"


@pytest.mark.skipif(os.name != "nt", reason="Windows file-sharing semantics")
@pytest.mark.parametrize("entry", ["existing", "rename_collision"])
@pytest.mark.parametrize("outcome", ["identical", "divergent", "persistent", "access_denied"])
def test_put_new_windows_read_sharing_is_bounded(tmp_path, monkeypatch, entry, outcome):
    target = tmp_path / "receipt.json"
    winner = b"different" if outcome == "divergent" else b"identical"
    if entry == "existing":
        target.write_bytes(winner)
    else:
        def publish_winner(source, destination):
            assert Path(destination) == target
            assert not target.exists()
            target.write_bytes(winner)
            raise FileExistsError(17, "already exists", str(target))
        monkeypatch.setattr(receipt_owner.os, "rename", publish_winner)

    original_read = Path.read_bytes
    reads, sleeps = [], []

    def read_with_sharing(path):
        if path != target:
            return original_read(path)
        reads.append(path)
        if outcome == "access_denied":
            raise PermissionError(13, "access denied", str(path), 5)
        if outcome == "persistent" or len(reads) == 1:
            # Match the CRT EACCES from CI, without a Win32 code.
            raise PermissionError(13, "temporarily denied", str(path))
        return original_read(path)

    monkeypatch.setattr(Path, "read_bytes", read_with_sharing)
    monkeypatch.setattr(receipt_owner.time, "sleep", sleeps.append)
    if outcome == "identical":
        put_new(target, b"identical")
    elif outcome == "divergent":
        with pytest.raises(ReceiptHold, match="^EXPORT_CONFLICT$"):
            put_new(target, b"identical")
    else:
        with pytest.raises(PermissionError):
            put_new(target, b"identical")

    expected = [] if outcome == "access_denied" else (
        [0.01, 0.02, 0.04, 0.08, 0.16, 0.32] if outcome == "persistent" else [0.01]
    )
    assert sleeps == expected
    assert len(reads) == len(expected) + 1
    assert original_read(target) == winner
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("mode", ["missing", "expired", "wrong-hash", "valid"])
def test_human_import_requires_matching_local_rights_with_freshness(case, mode):
    body = deepcopy(case["body"])
    body["provenance"].update(actor="HUMAN", actor_ref="human:" + "4" * 32, evidence_type="HUMAN_SUPPLIED")
    right_args = []
    for index, asset in enumerate(body["assets"]):
        asset["evidence_type"] = "HUMAN_SUPPLIED"
        claim = {"schema_version": "LocalStillRights.v1", "asset_sha256": asset["sha256"],
            "source_sha": worker.SOURCE_SHA, "scope": "OFFLINE_LOCAL_RENDER", "status": "GRANTED",
            "valid_from": 0, "expires_at": 1 if mode == "expired" else int(time.time()) + 300}
        raw = canonical_bytes(claim)
        path = Path(case["args"]["asset_root"]) / f"rights-{index}.json"
        path.write_bytes(raw)
        digest = sha256(raw).hexdigest()
        asset["rights"] = {"status": "GRANTED", "ref": "rights:" + digest,
                           "sha256": "0" * 64 if mode == "wrong-hash" else digest}
        right_args.append("rights:" + digest + "=" + str(path))
    case["args"]["rights"] = () if mode == "missing" else tuple(right_args)
    rewrite(case, body)
    cli(case, "run", expected=0 if mode == "valid" else 20)
    assert render_count(case) == (1 if mode == "valid" else 0)
    if mode == "valid":
        cli(case, "export")
        receipt = parse_contract("ProductJourneyReceipt", (case["exports"] / "ProductJourneyReceipt.v1.json").read_bytes()).to_dict()
        assert all(pin["evidence_type"] == "HUMAN_SUPPLIED" for pin in receipt["owner_evidence_refs"])


def test_no_brain_decision_command_or_arbitrary_tool_argv(case):
    for extra in [("--brain-decision", PRIVATE_TEXT), ("--tool", "powershell"), ("--command", "cmd.exe")]:
        cli(case, "run", extra=extra, expected=20)
    assert not list(case["private"].iterdir()) and render_count(case) == 0
    assert "CLI_ARGUMENTS_INVALID" in cli(case, "brain-accept", expected=20).stderr


def test_b02_reserved_publish_unknown_is_preserved_and_not_rekeyed(case):
    # Legacy B0.2 evidence stays UNKNOWN. B0.3 denies this directive at ingress.
    body = deepcopy(case["body"])
    body["scope"] = {"action_class": "PUBLISH", "provider_ref": "provider:fixture",
        "account_ref": "account:fixture", "surface": "surface:fixture", "asset_sha256": "a" * 64}
    body["action_classes"] = ["PUBLISH"]
    directive = seal_contract("CreativeDirective", body)
    path = case["private"] / "journal.sqlite"
    j = Journal.create(str(path), journal_id="fixture:unknown", source_sha=worker.SOURCE_SHA)
    lease = j.acquire(owner="fixture:owner", at=1, ttl=100, event_id="lease:one")
    j.create_journey(directive, directive_ref="directive:fixture", lease=lease, at=2, event_id="event:input")
    from ai_commerce.production_runtime.state_machine import EvidencePin
    pin = EvidencePin("MEDIA_CREATIVE", "fixture:qa", "c" * 64, "SYNTHETIC_FIXTURE")
    for seq, kind in enumerate((EventKind.START, EventKind.OUTPUT_READY, EventKind.QA_PASSED), 1):
        j.append_event(Event("event:" + str(seq), kind, body["journey_id"], worker.SOURCE_SHA,
            tool=worker.TOOL if seq == 1 else None, evidence=() if seq == 1 else (pin,)),
            directive=directive, lease=lease, at=3, expected_sequence=seq)
    target = EffectTarget("PUBLISH", "provider:fixture", "account:fixture", "surface:fixture", "a" * 64)
    j.reserve_intent(body["journey_id"], target, directive=directive, lease=lease,
                     at=4, event_id="event:reserve", expected_sequence=4)
    rewrite(case, body)
    before = path.read_bytes()
    cli(case, "resume", expected=20)
    assert path.read_bytes() == before and render_count(case) == 0
    assert recover(str(path), journal_id=j.journal_id, source_sha=worker.SOURCE_SHA,
                   journey_id=body["journey_id"], directive=directive).state == "UNKNOWN_EFFECT"


def test_finite_literal_dependencies_and_no_dynamic_dispatch_or_authority_context():
    expected = {"attended_worker.py": {"os", "pathlib", "time", "uuid", "msvcrt"},
                "attended_cli.py": {"argparse", "sys"}, "receipt.py": {"os", "pathlib", "tempfile", "time"}}
    for name, permitted in expected.items():
        tree = ast.parse((ROOT / "src/ai_commerce/production_runtime" / name).read_text(encoding="utf-8"))
        actual = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "__import__":
                assert len(node.args) == 1 and isinstance(node.args[0], ast.Constant)
                actual.add(node.args[0].value)
            if isinstance(node, ast.Name):
                assert node.id not in {"eval", "exec", "compile", "AuthorityReceipt", "VerificationContext"}
            if isinstance(node, ast.ImportFrom) and node.level:
                if node.module in {"media", "creative_quality"}:
                    assert name == "receipt.py" and node.level == 2
                    allowed = {"files"} if node.module == "media" else {"audio_observation", "subtitle_clock_observation"}
                    assert {alias.name for alias in node.names} <= allowed
                else:
                    assert node.module in {"e2e", "contracts", "journal", "recovery", "state_machine", "receipt", None}
        assert actual == permitted
    source = (ROOT / "src/ai_commerce/production_runtime/attended_worker.py").read_text(encoding="utf-8")
    assert source.count("service.run(") == 1
    assert "reserve_intent(" not in source and "BRAIN_ACCEPTED" not in source


@pytest.fixture(scope="module")
def b15_native_seed(tmp_path_factory):
    """One genuine B0.3 subprocess/A06 render; each test gets a private copy."""
    require_media()
    seed = make_case(tmp_path_factory.mktemp("b15-native"))
    cli(seed, "run")
    cli(seed, "export")
    assert render_count(seed) == 1
    assert any(row.get("media_process") == "ffmpeg" and row.get("decode") for row in audit(seed))
    return seed


@pytest.fixture
def b15_case(b15_native_seed, tmp_path, monkeypatch):
    seed = b15_native_seed
    root = tmp_path / "current"
    shutil.copytree(seed["root"], root)
    args = dict(seed["args"])
    for key in ("directive_path", "asset_root"):
        args[key] = str(root / Path(args[key]).relative_to(seed["root"]))
    args["assets"] = tuple(ref + "=" + str(root / Path(path).relative_to(seed["root"]))
                           for ref, path in (item.split("=", 1) for item in args["assets"]))
    inputs = {**args, "private_dir": str(root / "private"),
              "receipt_path": str(root / "export" / "ProductJourneyReceipt.v1.json"),
              "evidence_path": str(root / "export" / "attended-evidence.json")}

    def deny(*args, **kwargs):
        pytest.fail("B1.5 attempted generation, network or journal mutation")
    monkeypatch.setattr(worker.service, "run", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, deny)
    for name in ("create", "acquire", "release", "append_event", "reserve_intent"):
        monkeypatch.setattr(Journal, name, deny)
    return root, inputs


def b15_snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def b15_reseal(value, field="packet_sha256"):
    body = {k: v for k, v in value.items() if k != field}
    return canonical_bytes({**body, field: sha256(canonical_bytes(body)).hexdigest()})


def b15_text(value):
    if type(value) is dict:
        return " ".join(b15_text(part) for pair in value.items() for part in pair)
    if type(value) is list:
        return " ".join(b15_text(part) for part in value)
    return value if type(value) is str else ""


def b15_observation(root, *, level="activity", silent=False, subtitles=True):
    from ai_commerce.creative_quality import audio_observation as pcm
    from ai_commerce.creative_quality import subtitle_clock_observation as srt

    root.mkdir()
    samples = (0,) * 8000 if silent else (0, 100, -200, 32767) * 2000
    data = struct.pack("<" + "h" * len(samples), *samples)
    raw = (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
           + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
           + b"data" + struct.pack("<I", len(data)) + data)
    (root / "PRIVATE_PCM_REF.wav").write_bytes(raw)
    digest = sha256(raw).hexdigest()
    observation = {"root": root, "wav_ref": "PRIVATE_PCM_REF.wav", "wav_sha256": digest,
                   "audio_packet": pcm.inspect_local_pcm_wav(root, "PRIVATE_PCM_REF.wav", digest).raw,
                   "srt_ref": None, "srt_sha256": None}
    if subtitles:
        text = ("1\n00:00:00,000 --> 00:00:00,100\n" + PRIVATE_TEXT + "\n\n"
                "2\n00:00:00,200 --> 00:00:00,400\nTiếng Việt\n").encode("utf-8")
        (root / "PRIVATE_SRT_REF.srt").write_bytes(text)
        observation.update(srt_ref="PRIVATE_SRT_REF.srt", srt_sha256=sha256(text).hexdigest())
    kwargs = {k: v for k, v in observation.items() if k != "root"}
    if level in {"clock", "activity"}:
        observation["clock_packet"] = srt.inspect_local_srt_clock(root, **kwargs).raw
    if level == "activity":
        observation["activity_packet"] = srt.inspect_local_srt_pcm_activity(
            root, **kwargs, clock_packet=observation["clock_packet"]).raw
    return observation


def test_b15_current_native_pair_is_canonical_stable_and_keeps_b03_bytes(b15_case, record_property):
    root, inputs = b15_case
    before = b15_snapshot(root)
    raw = receipt_owner.inspect_wait_brain_handoff(**inputs)
    value = json.loads(raw)
    assert raw == canonical_bytes(value) == b15_reseal(value)
    assert receipt_owner.recheck_wait_brain_handoff(raw, **inputs) == raw
    assert receipt_owner.inspect_wait_brain_handoff(**inputs) == raw
    assert b15_snapshot(root) == before
    assert value["schema_version"] == "B15OfflineWaitBrainEvidence.v1"
    assert value["state"] == "WAIT_BRAIN_DRAFT_ONLY"
    assert value["observation"] is None and value["original"]["product_ref"] is None
    assert value["original"]["provenance_class"] == "SYNTHETIC_FIXTURE"
    assert value["audio_link"] == "AUDIO_LINK_UNVERIFIED"
    assert value["authorization"] == draft_authorization()
    assert value["brain_decision"] is None and value["brain_identity_authenticated"] is False
    assert value["generation_performed"] is False
    assert value["provider_network_calls"] == value["paid_generation_calls"] == value["publish_calls"] == 0
    assert value["unproven"] == receipt_owner.B15_UNPROVEN
    packet_raw = Path(inputs["evidence_path"]).read_bytes()
    packet = parse_packet(packet_raw)
    original = value["original"]
    assert original["attended_evidence_file_sha256"] == sha256(packet_raw).hexdigest()
    assert original["attended_evidence_sha256"] == packet["packet_sha256"]
    assert original["receipt_file_sha256"] == packet["receipt_file_sha256"]
    assert original["directive_file_sha256"] == sha256(Path(inputs["directive_path"]).read_bytes()).hexdigest()
    assert original["runtime_sha256"] == worker._runtime_hash()
    assert original["journal_checkpoint"] == packet["journal_checkpoint"]
    assert original["local_artifact"] == packet["local_artifact"]
    for secret in (str(root), PRIVATE_TEXT, "PRIVATE_PCM_REF", "PRIVATE_SRT_REF"):
        assert secret not in b15_text(value)
    record_property("b15_packet_sha256", value["packet_sha256"])
    record_property("a06_mp4_sha256", original["local_artifact"]["artifact_sha256"])
    record_property("b03_receipts_unchanged", True)


@pytest.mark.parametrize("level,silent,subtitles", [
    ("pcm", False, False), ("clock", False, True), ("activity", False, True),
    ("activity", True, False), ("activity", True, True),
])
def test_b15_optional_public_observers_measure_separate_sources_without_track_claim(
        b15_case, level, silent, subtitles, record_property):
    root, inputs = b15_case
    observation = b15_observation(root / "optional", level=level, silent=silent, subtitles=subtitles)
    before = b15_snapshot(root)
    raw = receipt_owner.inspect_wait_brain_handoff(**inputs, observation=observation)
    assert receipt_owner.recheck_wait_brain_handoff(raw, **inputs, observation=observation) == raw
    value = json.loads(raw)
    measured = value["observation"]
    assert measured["pcm"]["observed"]["sample_count"] == 8000
    assert measured["pcm"]["observed"]["all_samples_zero"] is silent
    assert measured["subtitle_state"] == ("LOCAL_CLOCK_BOUNDS_ONLY" if subtitles else "NO_SUBTITLE_SUPPLIED")
    if measured["subtitles"] is not None:
        assert measured["subtitles"]["timing"]["cue_count"] == (2 if subtitles else 0)
    else:
        assert level == "pcm" and not subtitles
    if level == "activity":
        activity = measured["activity"]["measurement"]
        assert activity["covered_frame_count"] == (2400 if subtitles else 0)
        assert activity["uncovered_frame_count"] == (5600 if subtitles else 8000)
        assert activity["pcm_state"] == ("MEASURED_SILENCE" if silent else "MEASURED_NONZERO_PCM_NOT_SPEECH")
        if subtitles:
            assert activity["windows"][0]["nonzero_sample_count"] == (0 if silent else 600)
        else:
            assert not activity["windows"]
    else:
        assert measured["activity"] is None
    assert value["audio_link"] == "AUDIO_LINK_UNVERIFIED"
    assert value["unproven"] == receipt_owner.B15_UNPROVEN
    for secret in (str(root), PRIVATE_TEXT, "PRIVATE_PCM_REF", "PRIVATE_SRT_REF", "Tiếng Việt"):
        assert secret not in b15_text(value)
    assert b15_snapshot(root) == before
    record_property("optional_b13_level", level)
    record_property("embedded_audio_link", value["audio_link"])


def test_b15_forged_b03_pair_with_matching_self_seals_cannot_replace_current_sources(b15_case):
    _, inputs = b15_case
    receipt = json.loads(Path(inputs["receipt_path"]).read_bytes())
    receipt.pop("receipt_sha256")
    receipt["provenance"]["actor_ref"] = "fixture:forged"
    forged = seal_contract("ProductJourneyReceipt", receipt)
    packet = parse_packet(Path(inputs["evidence_path"]).read_bytes())
    packet.update(receipt_file_sha256=sha256(forged.raw).hexdigest(),
                  receipt_sha256=forged.to_dict()["receipt_sha256"])
    Path(inputs["receipt_path"]).write_bytes(forged.raw)
    Path(inputs["evidence_path"]).write_bytes(b15_reseal(packet))
    assert parse_packet(Path(inputs["evidence_path"]).read_bytes())["receipt_file_sha256"] == sha256(forged.raw).hexdigest()
    with pytest.raises(ReceiptHold, match="^B15_CURRENT_SOURCE_HOLD$"):
        receipt_owner.inspect_wait_brain_handoff(**inputs)


@pytest.mark.parametrize("target", ["asset", "directive", "source", "intent", "checkpoint", "mp4", "receipt", "packet", "journal"])
def test_b15_recheck_invalidates_changed_original_bytes(b15_case, monkeypatch, target):
    root, inputs = b15_case
    raw = receipt_owner.inspect_wait_brain_handoff(**inputs)
    if target == "source":
        monkeypatch.setattr(worker, "_runtime_hash", lambda: "0" * 64)
    else:
        path = {
            "asset": Path(inputs["assets"][0].split("=", 1)[1]),
            "directive": Path(inputs["directive_path"]),
            "intent": root / "private" / "intent.json",
            "checkpoint": sorted((root / "private").glob("checkpoint-*.json"))[-1],
            "mp4": next((root / "private").glob("e01-*/video.mp4")),
            "receipt": Path(inputs["receipt_path"]), "packet": Path(inputs["evidence_path"]),
            "journal": root / "private" / "journal.sqlite",
        }[target]
        path.write_bytes(b"foreign journal" if target == "journal" else path.read_bytes() + b"\n")
    with pytest.raises(ReceiptHold, match="^B15_CURRENT_SOURCE_HOLD$") as held:
        receipt_owner.recheck_wait_brain_handoff(raw, **inputs)
    assert str(root) not in str(held.value)


@pytest.mark.parametrize("field", ["runtime_sha256", "directive_file_sha256", "artifact_sha256", "generation"])
def test_b15_self_resealed_attended_evidence_must_match_native_checkpoint_and_output(b15_case, field):
    _, inputs = b15_case
    path = Path(inputs["evidence_path"])
    value = parse_packet(path.read_bytes())
    if field == "artifact_sha256":
        value["local_artifact"][field] = "0" * 64
    elif field == "generation":
        value["journal_checkpoint"][field] += 1
    else:
        value[field] = "0" * 64
    path.write_bytes(b15_reseal(value))
    parse_packet(path.read_bytes())  # Digest validity alone is deliberately insufficient.
    with pytest.raises(ReceiptHold, match="^B15_CURRENT_SOURCE_HOLD$"):
        receipt_owner.inspect_wait_brain_handoff(**inputs)


@pytest.mark.parametrize("target", ["wav", "srt", "audio_packet", "clock_packet", "activity_packet", "fake-consent", "embedded-claim"])
def test_b15_optional_stale_or_self_resealed_measurements_hold(b15_case, target):
    root, inputs = b15_case
    observation = b15_observation(root / "optional")
    raw = receipt_owner.inspect_wait_brain_handoff(**inputs, observation=observation)
    if target in {"wav", "srt"}:
        path = observation["root"] / observation["wav_ref" if target == "wav" else "srt_ref"]
        path.write_bytes(path.read_bytes() + b"x")
    elif target == "embedded-claim":
        observation["embedded_audio_verified"] = True
    else:
        key = "audio_packet" if target == "fake-consent" else target
        value = json.loads(observation[key])
        if target == "audio_packet":
            value["observed"]["peak_absolute_pcm"] -= 1
        elif target == "clock_packet":
            value["timing"]["cues"][0]["text_sha256"] = "0" * 64
        elif target == "activity_packet":
            value["measurement"]["windows"][0]["sum_squared_pcm"] += 1
        else:
            value["unobserved"]["voice_consent"] = "GRANTED"
        observation[key] = b15_reseal(value, "record_sha256")
    with pytest.raises(ReceiptHold, match="^B15_CURRENT_SOURCE_HOLD$"):
        receipt_owner.recheck_wait_brain_handoff(raw, **inputs, observation=observation)


@pytest.mark.parametrize("caption", [
    b"1\n00:00:00,900 --> 00:00:01,001\nOutside measured PCM\n",
    b"1\n00:00:00,000 --> 00:00:00,200\nA\n\n2\n00:00:00,100 --> 00:00:00,300\nB\n",
    b"foreign non-SRT",
])
def test_b15_native_srt_rejects_out_of_range_overlap_and_foreign_bytes(b15_case, caption):
    root, inputs = b15_case
    observation = b15_observation(root / "optional", level="pcm")
    (observation["root"] / observation["srt_ref"]).write_bytes(caption)
    observation["srt_sha256"] = sha256(caption).hexdigest()
    with pytest.raises(ReceiptHold, match="^B15_CURRENT_SOURCE_HOLD$"):
        receipt_owner.inspect_wait_brain_handoff(**inputs, observation=observation)


@pytest.mark.parametrize("change", ["audio-link", "grant", "rights", "approve", "generation", "spend", "private-path", "extra"])
def test_b15_self_resealed_handoff_never_grants_authority_or_claims_track_equivalence(b15_case, change):
    root, inputs = b15_case
    raw = receipt_owner.inspect_wait_brain_handoff(**inputs)
    value = json.loads(raw)
    if change == "audio-link":
        value["audio_link"] = "EMBEDDED_AUDIO_VERIFIED"
    elif change in {"grant", "rights"}:
        value["unproven"]["release_authority" if change == "grant" else "licensing"] = "GRANTED"
    elif change == "approve":
        value["brain_decision"] = {"decision": "APPROVE"}
    elif change == "generation":
        value["generation_performed"] = True
    elif change == "spend":
        value["paid_generation_calls"] = 1
    elif change == "private-path":
        value["original"]["product_ref"] = str(root)
    else:
        value["extra"] = True
    with pytest.raises(ReceiptHold, match="^B15_CURRENT_REPLAY_REQUIRED$"):
        receipt_owner.recheck_wait_brain_handoff(b15_reseal(value), **inputs)


@pytest.mark.parametrize("raw", [b"", b"[]", b'{"a":1,"a":1}', b"{" * 2000,
                                    b"x" * (receipt_owner.B15_MAX_BYTES + 1)],
                         ids=["empty", "array", "duplicate-key", "deep-json", "oversized-bytes"])
def test_b15_malformed_or_oversized_packet_is_bounded_before_source_access(raw, monkeypatch):
    monkeypatch.setattr(receipt_owner, "inspect_wait_brain_handoff", lambda **kw: pytest.fail("invalid packet reached sources"))
    with pytest.raises(ReceiptHold, match="^B15_PACKET_INVALID$"):
        receipt_owner.recheck_wait_brain_handoff(raw)


@pytest.mark.parametrize("kind", ["hardlink", "reparse", "alias", "private-error", "oversized"])
def test_b15_unsafe_original_paths_and_errors_hold_without_private_path_leak(b15_case, monkeypatch, kind):
    root, inputs = b15_case
    path = Path(inputs["receipt_path"])
    if kind == "hardlink":
        os.link(path, root / "hardlink.json")
    elif kind == "reparse":
        original = Path.lstat
        class ReparseStat:
            st_file_attributes = 0x400
            def __init__(self, info):
                self.info = info
            def __getattr__(self, name):
                return getattr(self.info, name)
        monkeypatch.setattr(Path, "lstat", lambda p, **kw:
                            ReparseStat(original(p, **kw)) if p == path else original(p, **kw))
    elif kind == "alias":
        inputs["receipt_path"] = str(path.parent) + "/./" + path.name
    elif kind == "private-error":
        def denied(*args, **kwargs):
            raise PermissionError(str(root) + PRIVATE_TEXT)
        monkeypatch.setattr(receipt_owner, "_b15_file", denied)
    else:
        path.write_bytes(b"x" * (worker.MAX_BYTES + 1))
    with pytest.raises(ReceiptHold, match="^B15_CURRENT_SOURCE_HOLD$") as held:
        receipt_owner.inspect_wait_brain_handoff(**inputs)
    assert str(root) not in str(held.value) and PRIVATE_TEXT not in str(held.value)
    assert held.value.__suppress_context__


def test_b15_reopens_sources_after_optional_observation(b15_case, monkeypatch):
    _, inputs = b15_case
    original = receipt_owner._b15_observation
    def raced(supplied):
        measured = original(supplied)
        path = Path(inputs["directive_path"])
        path.write_bytes(path.read_bytes() + b"\n")
        return measured
    monkeypatch.setattr(receipt_owner, "_b15_observation", raced)
    with pytest.raises(ReceiptHold, match="^B15_CURRENT_SOURCE_HOLD$"):
        receipt_owner.inspect_wait_brain_handoff(**inputs)


def test_b15_source_inventory_reopens_actual_bytes_and_denies_hardlinks(source_tree, tmp_path):
    root, module = source_tree
    first = receipt_owner._b15_tree(root, sources=True)
    assert first == legacy_source_digest(root)
    module.write_bytes(module.read_bytes() + b"# changed source\n")
    assert receipt_owner._b15_tree(root, sources=True) != first
    os.link(module, tmp_path / "source-alias.py")
    with pytest.raises(MediaValidationError, match="unlinked regular file"):
        receipt_owner._b15_tree(root, sources=True)


def _make_autonomous_a04_pulse_fixture(tmp_path, *, source_sha="95f4f5d9d448410305fbfa809c25ea331008723c", expires_at=None):
    from ai_commerce.a04_pulse_handoff.handoff import (
        A04PulseReceiverAuthorization,
        build_a04_pulse_handoff_packet,
    )
    from ai_commerce.core.provenance import canonical_bytes as a04_canonical_bytes, sha256_bytes
    from ai_commerce.media.generation import A04CreativeHandoffReceipt

    asset_dir = tmp_path / "assets"
    private_dir = tmp_path / "pulse-private"
    export_dir = tmp_path / "pulse-export"
    for folder in (asset_dir, private_dir, export_dir):
        folder.mkdir(parents=True)

    png_path = asset_dir / "still-01.png"
    png_bytes = png(120)
    png_path.write_bytes(png_bytes)
    asset_sha = sha256(png_bytes).hexdigest()
    asset_ref = "asset:" + asset_sha

    rights_claim = {
        "schema_version": "LocalStillRights.v1",
        "asset_sha256": asset_sha,
        "source_sha": source_sha,
        "scope": "OFFLINE_LOCAL_RENDER",
        "status": "GRANTED",
        "valid_from": 0,
        "expires_at": int(time.time()) + 3600 if expires_at is None else expires_at,
    }
    rights_raw = canonical_bytes(rights_claim)
    rights_path = asset_dir / "rights-01.json"
    rights_path.write_bytes(rights_raw)
    rights_sha = sha256(rights_raw).hexdigest()
    rights_ref = "rights:" + rights_sha

    journey_id = "journey:" + "11" * 16
    pkg_raw = b'{"package":"w2-pulse-02-r1"}'
    res_raw = b'{"a03_result":"complete"}'
    pkg_path = tmp_path / "a03-package.json"
    res_path = tmp_path / "a03-result.json"
    pkg_path.write_bytes(pkg_raw)
    res_path.write_bytes(res_raw)

    a04_receipt = A04CreativeHandoffReceipt.create(
        journey_id=journey_id,
        cycle_id="cycle:w2-01",
        job_id="job:w2-01",
        attempt=1,
        actor_ref="HUMAN:human:director",
        job_actor_ref="human:operator-01",
        source_sha=source_sha,
        a03_result_ref=str(res_path),
        a03_result_digest=sha256_bytes(res_raw),
        package_id="package:" + "a" * 64,
        revision=1,
        parent_package_digest=None,
        package_ref=str(pkg_path),
        package_digest=sha256_bytes(pkg_raw),
        brief_id="brief-w2-01",
        source_brief_digest="b" * 64,
        selection_id="selection:" + "c" * 64,
        concept_id="concept:" + "d" * 64,
        concept_revision=1,
        concept_digest="e" * 64,
        cycle_job_digest="1" * 64,
        cycle_result_digest="2" * 64,
        reasoning_receipt_digest="3" * 64,
        audio_mode="SILENCE",
        scene_count=1,
        media_target_count=1,
        rights_status="EVIDENCE_BOUND",
    )
    a04_receipt_raw = a04_canonical_bytes(a04_receipt.to_dict())
    a04_receipt_path = tmp_path / f"{a04_receipt.receipt_id}.json"
    a04_receipt_path.write_bytes(a04_receipt_raw)

    directive_body = {
        "schema_version": "CreativeDirective.v1",
        "journey_id": journey_id,
        "source_sha": source_sha,
        "directive_version": 1,
        "creative": {"freeform": PRIVATE_TEXT, "product_ref": None},
        "scope": {
            "action_class": "EXPORT_DRAFT",
            "provider_ref": None,
            "account_ref": None,
            "surface": None,
            "asset_sha256": None,
        },
        "assets": [{
            "ref": asset_ref,
            "sha256": asset_sha,
            "evidence_type": "HUMAN_SUPPLIED",
            "rights": {"status": "GRANTED", "ref": rights_ref, "sha256": rights_sha},
        }],
        "action_classes": ["EXPORT_DRAFT"],
        "allowed_tools": [worker.TOOL],
        "provenance": {
            "actor": "HUMAN",
            "actor_ref": "human:" + "4" * 32,
            "evidence_type": "HUMAN_SUPPLIED",
            "source_ref": "directive:" + "5" * 32,
            "source_sha": source_sha,
        },
        "authorization": draft_authorization(),
    }
    directive = seal_contract("CreativeDirective", directive_body)
    directive_path = tmp_path / "directive.json"
    directive_path.write_bytes(directive.raw)

    packet = build_a04_pulse_handoff_packet(
        a04_receipt=a04_receipt,
        directive=directive,
        cta_mode="NONE",
        cta_text=None,
        directive_bytes=directive.raw,
        receipt_bytes=a04_receipt_raw,
        package_bytes=pkg_raw,
        a03_result_bytes=res_raw,
        asset_bytes_by_ref={asset_ref: png_bytes},
        rights_bytes_by_ref={rights_ref: rights_raw},
        expected_source_sha=source_sha,
    )
    packet_path = tmp_path / f"{packet.packet_id}.json"
    packet_path.write_bytes(packet.to_canonical_bytes())

    auth = A04PulseReceiverAuthorization(
        authorization_ref="grant:w2-autonomous-offline",
        caller_id="ai_commerce.production_orchestration.orchestrator:ProductionPipelineOrchestrator",
        journey_id=packet.journey_id,
        cycle_id=packet.cycle_id,
        job_id=packet.job_id,
        attempt=packet.attempt,
        source_sha=source_sha,
        packet_id=packet.packet_id,
        packet_sha256=packet.packet_sha256,
        logical_identity=packet.logical_identity,
        human_attended=False,
    )
    inputs = {
        "authorization": auth,
        "packet_path": str(packet_path),
        "a04_receipt_path": str(a04_receipt_path),
        "directive_path": str(directive_path),
        "assets": (f"{asset_ref}={png_path}",),
        "rights": (f"{rights_ref}={rights_path}",),
        "asset_root": str(asset_dir),
        "source_sha": source_sha,
        "package_path": str(pkg_path),
        "a03_result_path": str(res_path),
    }
    return {
        "private_dir": private_dir,
        "export_dir": export_dir,
        "inputs": inputs,
        "packet": packet,
        "a04_receipt": a04_receipt,
        "directive": directive,
        "png_path": png_path,
        "rights_path": rights_path,
    }


def test_autonomous_a04_pulse_offline_intake_real_mp4_q4_qa_wait_brain_and_b15_replay(tmp_path, monkeypatch):
    require_media()
    # Legacy B0.3 constant and human_attended=True guard remain untouched.
    assert worker.SOURCE_SHA == "32f42b84567e1217a93854389b1c96435bbf454d"
    fixture = _make_autonomous_a04_pulse_fixture(tmp_path)
    assert fixture["inputs"]["source_sha"] != worker.SOURCE_SHA

    with pytest.raises(worker.WorkerHold, match="HUMAN_ATTENDED_REQUIRED"):
        worker.run_once(
            private_dir=str(tmp_path / "legacy-denied"),
            directive_path=fixture["inputs"]["directive_path"],
            assets=fixture["inputs"]["assets"],
            rights=fixture["inputs"]["rights"],
            asset_root=fixture["inputs"]["asset_root"],
            source_sha=worker.SOURCE_SHA,
            human_attended=False,
        )

    renders = []
    real_run = worker.service.run
    def count_run(*args, **kwargs):
        renders.append(args[1])
        return real_run(*args, **kwargs)
    monkeypatch.setattr(worker.service, "run", count_run)

    received = worker.receive_a04_pulse_handoff(
        private_dir=str(fixture["private_dir"]),
        export_dir=str(fixture["export_dir"]),
        **fixture["inputs"],
    )
    assert len(renders) == 1
    assert received["schema_version"] == "A04PulseReceiverReceipt.v1"
    assert received["intake_mode"] == "AUTONOMOUS_OFFLINE_LOCAL"
    assert received["human_attended"] is False
    assert received["state"] == "WAIT_BRAIN"
    assert received["journal_sequence"] == 4
    assert received["brain_decision"] is None
    assert received["q4_qa_ref"].startswith("q4:")
    assert received["provider_network_calls"] == received["paid_generation_calls"] == received["publish_calls"] == 0

    receipt_path = fixture["export_dir"] / "ProductJourneyReceipt.v1.json"
    evidence_path = fixture["export_dir"] / "autonomous-offline-evidence.json"
    parsed_receipt = parse_contract("ProductJourneyReceipt", receipt_path.read_bytes()).to_dict()
    parsed_evidence = receipt_owner.parse_autonomous_evidence_packet(evidence_path.read_bytes())
    assert parsed_receipt["state"] == "WAIT_BRAIN"
    assert parsed_receipt["brain_decision"] is None
    assert parsed_receipt["effect"]["status"] == "NONE"
    assert parsed_receipt["source_sha"] == fixture["inputs"]["source_sha"]
    assert any(pin["ref"] == received["q4_qa_ref"] for pin in parsed_receipt["owner_evidence_refs"])
    assert parsed_evidence["human_attended"] is False
    assert parsed_evidence["q4_technical_qa"]["status"] == "TECHNICAL_QA_PASSED"
    assert parsed_evidence["q4_technical_qa"]["ffprobe_full_decode"] is True
    assert parsed_evidence["q4_technical_qa"]["audio_mode"] == "SILENCE"
    assert parsed_evidence["q4_technical_qa"]["cta_mode"] == "NONE"
    assert PRIVATE_TEXT.encode() not in receipt_path.read_bytes()
    assert PRIVATE_TEXT.encode() not in evidence_path.read_bytes()

    # Exact read-only readback matches without rendering again. Witness the
    # actual _bytes calls inside both tree scans, not a substituted digest.
    original_tree, original_bytes = worker._tree_hash, worker._bytes
    scans = []

    def observe_tree(root, *, preflight=False):
        reads = []
        def counted_bytes(path, *args, **kwargs):
            raw = original_bytes(path, *args, **kwargs)
            reads.append((Path(path), len(raw)))
            return raw
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_bytes", counted_bytes)
            digest = original_tree(root, preflight=preflight)
        scans.append((Path(root), preflight, reads, digest))
        return digest

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_tree_hash", observe_tree)
        inspected = worker.inspect_a04_pulse_handoff(
            private_dir=str(fixture["private_dir"]),
            export_dir=str(fixture["export_dir"]),
            **fixture["inputs"],
        )
    assert inspected == received
    assert len(renders) == 1
    assert len(scans) == 2
    root, preflight, reads, digest = scans[0]
    assert preflight is True and not reads and digest is None
    final_root, preflight, reads, digest = scans[1]
    assert final_root == root and preflight is False
    actual = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert dict(reads) == {path: len(raw) for path, raw in actual.items()}
    assert len(reads) == len(actual)
    assert digest == sha256(canonical_bytes({
        path.relative_to(root).as_posix(): sha256(raw).hexdigest()
        for path, raw in actual.items()
    })).hexdigest()
    assert digest == parsed_evidence["local_artifact"]["tree_sha256"]

    # B1.5 autonomous WAIT_BRAIN replay verifies live sources and keeps external rights UNPROVEN.
    b15_raw = receipt_owner.inspect_autonomous_wait_brain_handoff(
        private_dir=str(fixture["private_dir"]),
        receipt_path=str(receipt_path),
        evidence_path=str(evidence_path),
        **fixture["inputs"],
    )
    assert receipt_owner.recheck_autonomous_wait_brain_handoff(
        b15_raw,
        private_dir=str(fixture["private_dir"]),
        receipt_path=str(receipt_path),
        evidence_path=str(evidence_path),
        **fixture["inputs"],
    ) == b15_raw
    b15_data = json.loads(b15_raw)
    assert b15_data["human_attended"] is False
    assert b15_data["original"]["product_ref"] is None
    assert b15_data["unproven"] == receipt_owner.B15_UNPROVEN


def test_autonomous_a04_pulse_crash_after_a06_converges_without_double_render(tmp_path, monkeypatch):
    require_media()
    fixture = _make_autonomous_a04_pulse_fixture(tmp_path)
    renders = []
    real_run = worker.service.run
    def count_run(*args, **kwargs):
        renders.append(1)
        return real_run(*args, **kwargs)
    monkeypatch.setattr(worker.service, "run", count_run)

    class _CutCrash(BaseException):
        pass

    def crash_after_a06(name):
        if name == "after_a06":
            raise _CutCrash()

    monkeypatch.setattr(worker, "_step", crash_after_a06)
    with pytest.raises(_CutCrash):
        worker.receive_a04_pulse_handoff(
            private_dir=str(fixture["private_dir"]),
            export_dir=str(fixture["export_dir"]),
            **fixture["inputs"],
        )
    assert len(renders) == 1
    assert not (fixture["export_dir"] / "ProductJourneyReceipt.v1.json").exists()

    monkeypatch.setattr(worker, "_step", lambda name: None)
    # Without exact stopped generation, resume refuses to reclaim active/stale lease.
    with pytest.raises(worker.WorkerHold, match="STALE_LEASE_ATTENDED_RECONCILIATION_REQUIRED"):
        worker.resume_a04_pulse_handoff(
            private_dir=str(fixture["private_dir"]),
            export_dir=str(fixture["export_dir"]),
            **fixture["inputs"],
        )
    assert len(renders) == 1

    # Reconciling with exact generation converges to WAIT_BRAIN + receipt with ZERO extra renders.
    resumed = worker.resume_a04_pulse_handoff(
        private_dir=str(fixture["private_dir"]),
        export_dir=str(fixture["export_dir"]),
        reconcile_stopped_generation=1,
        **fixture["inputs"],
    )
    assert resumed["state"] == "WAIT_BRAIN"
    assert len(renders) == 1
    assert (fixture["export_dir"] / "ProductJourneyReceipt.v1.json").is_file()


def test_autonomous_a04_pulse_negative_auth_source_rights_q4_and_tamper_hold(tmp_path, monkeypatch):
    require_media()
    fixture = _make_autonomous_a04_pulse_fixture(tmp_path / "neg-auth")
    monkeypatch.setattr(worker.service, "run", lambda *a, **k: pytest.fail("A06 must not run"))

    # Missing authorization object
    with pytest.raises(worker.WorkerHold, match="RECEIVER_AUTHORIZATION_REQUIRED"):
        worker.receive_a04_pulse_handoff(
            private_dir=str(fixture["private_dir"]),
            export_dir=str(fixture["export_dir"]),
            **{**fixture["inputs"], "authorization": None},
        )
    # Legacy SOURCE_SHA mismatch against pinned packet source_sha
    with pytest.raises(worker.WorkerHold, match="SOURCE_SHA_MISMATCH"):
        worker.receive_a04_pulse_handoff(
            private_dir=str(fixture["private_dir"]),
            export_dir=str(fixture["export_dir"]),
            **{**fixture["inputs"], "source_sha": worker.SOURCE_SHA},
        )
    # Expired local rights rejected before creating journal or running A06
    expired = _make_autonomous_a04_pulse_fixture(tmp_path / "neg-expired", expires_at=1)
    with pytest.raises(worker.WorkerHold, match="LOCAL_RIGHTS_EXPIRED"):
        worker.receive_a04_pulse_handoff(
            private_dir=str(expired["private_dir"]),
            export_dir=str(expired["export_dir"]),
            **expired["inputs"],
        )
    assert not list(expired["private_dir"].iterdir())

    # Invalid Q4 technical QA fails closed before QA_PASSED / WAIT_BRAIN receipt
    q4_case = _make_autonomous_a04_pulse_fixture(tmp_path / "neg-q4")
    monkeypatch.undo()
    monkeypatch.setattr(
        worker, "_q4_technical_qa", lambda *a, **k: (_ for _ in ()).throw(worker.WorkerHold("Q4_TECHNICAL_QA_FAILED"))
    )
    with pytest.raises(worker.WorkerHold, match="Q4_TECHNICAL_QA_FAILED"):
        worker.receive_a04_pulse_handoff(
            private_dir=str(q4_case["private_dir"]),
            export_dir=str(q4_case["export_dir"]),
            **q4_case["inputs"],
        )
    assert not (q4_case["export_dir"] / "ProductJourneyReceipt.v1.json").exists()


def test_w3a_brain_evidence_request_deterministic_bounded_sanitized_and_rechecked(tmp_path, monkeypatch):
    require_media()
    fixture = _make_autonomous_a04_pulse_fixture(tmp_path / "w3a-req")
    received = worker.receive_a04_pulse_handoff(
        private_dir=str(fixture["private_dir"]),
        export_dir=str(fixture["export_dir"]),
        **fixture["inputs"],
    )
    assert received["state"] == "WAIT_BRAIN"

    monkeypatch.setattr(worker.service, "run", lambda *a, **k: pytest.fail("W3a evidence request must never render"))
    before_private = b15_snapshot(fixture["private_dir"])
    before_export = b15_snapshot(fixture["export_dir"])

    original_parse = receipt_owner.parse_contract
    parsed_receipts = []

    def observed_parse(name, raw):
        verified = original_parse(name, raw)
        if name == "ProductJourneyReceipt":
            parsed_receipts.append(verified)
        return verified

    with monkeypatch.context() as patch:
        patch.setattr(receipt_owner, "parse_contract", observed_parse)
        req_raw = worker.build_a04_pulse_brain_evidence_request(
            private_dir=str(fixture["private_dir"]),
            export_dir=str(fixture["export_dir"]),
            **fixture["inputs"],
        )
        retained = (fixture["export_dir"] / "ProductJourneyReceipt.v1.json").read_bytes()
        assert len(parsed_receipts) == 1 and parsed_receipts[0].raw == retained

        req_raw_again = worker.build_a04_pulse_brain_evidence_request(
            private_dir=str(fixture["private_dir"]),
            export_dir=str(fixture["export_dir"]),
            **fixture["inputs"],
        )
        # Each independent request rebuilds and verifies its own receipt.
        # Only the redundant second parse within each request is eliminated.
        assert len(parsed_receipts) == 2
        assert parsed_receipts[0] is not parsed_receipts[1]
        assert parsed_receipts[1].raw == retained
    assert req_raw == req_raw_again
    assert len(req_raw) <= receipt_owner.BRAIN_REVIEW_REQUEST_MAX_BYTES
    assert b15_snapshot(fixture["private_dir"]) == before_private
    assert b15_snapshot(fixture["export_dir"]) == before_export

    parsed = receipt_owner.parse_brain_review_evidence_request(req_raw)
    assert parsed["schema_version"] == "BrainReviewEvidenceRequest.v1"
    assert parsed["intake_mode"] == "AUTONOMOUS_OFFLINE_LOCAL"
    assert parsed["human_attended"] is False
    assert parsed["state"] == "WAIT_BRAIN"
    assert parsed["review_scope"] == "DIRECTIVE_ONLY"
    assert parsed["required_channel"] == "CURRENT_CHATGPT_CHAT"
    assert parsed["journey_id"] == received["journey_id"]
    assert parsed["source_sha"] == received["source_sha"]
    assert parsed["directive_version"] == 1
    assert parsed["directive_sha256"] == fixture["directive"].to_dict()["directive_sha256"]
    assert parsed["receipt_ref"] == "receipt:" + received["receipt_sha256"]
    assert parsed["receipt_sha256"] == received["receipt_sha256"]
    assert parsed["receipt_file_sha256"] == received["receipt_file_sha256"]
    assert parsed["local_artifact"]["artifact_sha256"] == received["artifact_sha256"]
    assert parsed["local_artifact"]["ffprobe_full_decode"] is True
    assert parsed["q4_technical_qa"]["qa_ref"] == received["q4_qa_ref"]
    assert parsed["q4_technical_qa"]["qa_sha256"] == received["q4_qa_sha256"]
    assert parsed["journal_checkpoint"] == received["journal_checkpoint"]
    assert len(parsed["journal_sequence"]) == 4
    assert parsed["brain_identity_authenticated"] is False
    assert parsed["brain_decision"] is None
    assert parsed["authorization"] == draft_authorization()
    assert parsed["unproven"] == receipt_owner.B15_UNPROVEN
    assert parsed["provider_network_calls"] == parsed["paid_generation_calls"] == parsed["publish_calls"] == 0
    for secret in (str(tmp_path), PRIVATE_TEXT):
        assert secret not in b15_text(parsed)
        assert secret.encode("utf-8") not in req_raw

    receipt_path = str(fixture["export_dir"] / "ProductJourneyReceipt.v1.json")
    evidence_path = str(fixture["export_dir"] / "autonomous-offline-evidence.json")
    assert receipt_owner.recheck_brain_review_evidence_request(
        req_raw,
        private_dir=str(fixture["private_dir"]),
        receipt_path=receipt_path,
        evidence_path=evidence_path,
        **fixture["inputs"],
    ) == req_raw

    # Malformed or self-resealed forged fields are bounded and rejected before source access.
    forged = dict(parsed)
    forged["brain_identity_authenticated"] = True
    with pytest.raises(ReceiptHold, match="^BRAIN_EVIDENCE_REQUEST_INVALID$"):
        receipt_owner.parse_brain_review_evidence_request(b15_reseal(forged, "request_sha256"))
    with pytest.raises(ReceiptHold, match="^BRAIN_EVIDENCE_REQUEST_INVALID$"):
        receipt_owner.parse_brain_review_evidence_request(b"x" * (receipt_owner.BRAIN_REVIEW_REQUEST_MAX_BYTES + 1))

    # Post-build tamper to MP4 or receipt invalidates live recheck without leaking paths.
    mp4 = next(fixture["private_dir"].glob("e01-*/video.mp4"))
    saved_mp4 = mp4.read_bytes()
    try:
        mp4.write_bytes(saved_mp4 + b"tampered")
        with pytest.raises(ReceiptHold, match="^BRAIN_EVIDENCE_REQUEST_HOLD$") as held:
            receipt_owner.recheck_brain_review_evidence_request(
                req_raw,
                private_dir=str(fixture["private_dir"]),
                receipt_path=receipt_path,
                evidence_path=evidence_path,
                **fixture["inputs"],
            )
        assert str(tmp_path) not in str(held.value) and PRIVATE_TEXT not in str(held.value)
    finally:
        mp4.write_bytes(saved_mp4)
