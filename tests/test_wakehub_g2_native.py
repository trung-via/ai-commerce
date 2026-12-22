"""Offline Windows fixtures, real ephemeral OpenSSH signatures and SQLite files.

OS custody/desktop/READ seams are explicitly mocked. Keys exist only in pytest
scratch, never enroll a signer or start/attach Chrome. These tests prove source
semantics and disk transactions, NOT native custody or any actual host effect.
No fixture modifies Git configuration, hooks, guards, refs or the worktree.
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import sqlite3
import subprocess
import sys
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ai_commerce.engineering import impact_v21, minimum_test
from ai_commerce.engineering.three_runner_topology import planned_topology
from ai_commerce.wakehub import native_authority as auth
from ai_commerce.wakehub import native_inventory as inv
from ai_commerce.wakehub import native_journal as jn
from ai_commerce.wakehub import native_runtime as rt
from ai_commerce.wakehub import private_operator as op


ROOT = Path(__file__).resolve().parents[1]
T = 1800000000.0
SID = "S-1-5-21-111-222-333-1001"
OBSERVER = "S-1-5-21-111-222-333-1002"
RUNNER = "S-1-5-21-111-222-333-1003"
TARGET = op.PrivateTarget(r"fixture-host\private-owner", SID, 7,
    r"C:\Private-Fixture\Chrome\chrome.exe", r"C:\Private-Fixture\Dedicated")
SOURCE = op.SourceBinding(auth.TASK_PARENT, 1, "a" * 40, 1)
JID = "a" * 32
LANE = jn.lane_for(TARGET)
PINS = dict(source_sha=SOURCE.source_sha, release_sha=SOURCE.release_sha,
            revocation_sha=auth._digest(jn.canonical([])))
START = op.Operation.START_IF_INDEPENDENTLY_VERIFIED_ABSENT
PATHS = ("src/ai_commerce/wakehub/native_runtime.py",
         "src/ai_commerce/wakehub/native_authority.py",
         "src/ai_commerce/wakehub/native_journal.py",
         "tests/test_wakehub_g2_native.py",
         "work_items/mt01-components/wakehub-g2-native.json")


def effect_key():
    return op.EffectKey(uuid4(), uuid4(), uuid4())


def grant(operation=START, **changes):
    expected = inv.ProcessIdentity(200, T - 60, TARGET.chrome_executable, SID, 7)
    value = op.PrivateGrant(operation, op._scope(operation), SOURCE, TARGET, effect_key(), T - 1, T + 20,
        expected if operation is op.Operation.REUSE else None,
        effect_key() if operation is op.Operation.RECONCILE_ONLY else None)
    return replace(value, **changes)


def provision_fixture(path, journal_id=JID, lane=LANE):
    # OFFLINE provisioning only. Production deliberately has no create/reset.
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(jn._SCHEMA)
        db.execute("INSERT INTO meta VALUES(1,?,?,1,1,1,?,?,?,?)",
                   (journal_id, lane, T - 2, *PINS.values()))
    return path


@pytest.fixture
def storage(tmp_path, monkeypatch):
    def fixture_path(self, path, *, directory=False):
        path = Path(path)
        if (not path.is_absolute() or not path.exists() or path.is_symlink()
                or not (tmp_path == path or tmp_path in path.parents or ROOT == path or ROOT in path.parents)):
            jn.deny()
        return path
    monkeypatch.setattr(jn.WindowsPathCustody, "check", fixture_path)
    path = provision_fixture(tmp_path / "fixture.sqlite3")
    def reopen():
        return jn.SQLitePrivateJournal(path, owner_sid=SID, journal_id=JID, lane=LANE)
    return SimpleNamespace(path=path, journal=reopen(), reopen=reopen, root=tmp_path)


def test_pending_reopens_poisoned_across_release_session_case_and_expiry(storage):
    first = grant()
    lease = storage.journal.reserve(op.PrivateIntent(first), T)
    changed = grant(source=replace(SOURCE, source_epoch=2, release_epoch=2, release_sha="b" * 40),
                    target=replace(TARGET, session_id=8, dedicated_profile=TARGET.dedicated_profile.upper()),
                    issued_at=T + 30, expires_at=T + 40)
    journal = storage.reopen()
    journal.checkpoint(2, 2, 2, T + 30, **{**PINS, "release_sha": changed.source.release_sha})
    assert journal.read(changed).state is op.JournalState.PENDING
    assert journal.read(changed).lease == lease
    assert journal.reserve(op.PrivateIntent(changed), T + 31) is None
    journal.mark_unknown(op.PrivateIntent(first))
    assert storage.reopen().read(changed).state is op.JournalState.UNKNOWN


@pytest.mark.parametrize("key_field", ["action_id", "effect_id", "one_shot_key"])
@pytest.mark.parametrize("new_field", ["action_id", "effect_id", "one_shot_key"])
def test_each_key_consumed_forever_even_cross_role(storage, key_field, new_field):
    first = grant()
    storage.journal.reserve(op.PrivateIntent(first), T)
    # Offline independent-outcome fixture; protocol complete cannot do this.
    with closing(sqlite3.connect(storage.path)) as db, db:
        lease = storage.journal.read(first).lease
        observed = op.ObservedEffect(lease, op.ObservedOutcome.NO_EFFECT_OBSERVED, T, None)
        # Syntactic fixture only; WindowsGrantVerifier audits the retained
        # signature before using a ledger for any authorized operation.
        db.execute("UPDATE intents SET state='OBSERVED',observation=?,proof=?",
                   (jn.canonical(jn.observation_data(observed)), b'{"body":{},"signature":"fixture"}'))
    second = grant(key=replace(effect_key(), **{new_field: getattr(first.key, key_field)}))
    assert storage.reopen().reserve(op.PrivateIntent(second), T + 1) is None
    assert storage.reopen().read(first).state is op.JournalState.OBSERVED


def test_concurrent_independent_connections_first_wins(storage):
    barrier = Barrier(2)
    journals = [storage.reopen(), storage.reopen()]
    intents = [op.PrivateIntent(grant()), op.PrivateIntent(grant())]
    def attempt(i):
        barrier.wait()
        try:
            return journals[i].reserve(intents[i], T)
        except jn.NativeDenied:
            return None  # bounded lock failure is a denial, never absence
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert sum(type(v) is op.PrivateLease for v in results) == 1
    with closing(sqlite3.connect(storage.path)) as db, db:
        assert db.execute("SELECT count(*) FROM intents").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM consumed").fetchone() == (3,)


@pytest.mark.parametrize("fault", ["before_commit", "after_commit"])
def test_crash_and_lost_reservation_ack(storage, monkeypatch, fault):
    original = jn.SQLitePrivateJournal._validate
    count = 0
    def crash(self, db):
        nonlocal count
        count += 1
        if fault == "before_commit" and count == 2:
            raise SystemExit("offline crash")
        original(self, db)
    monkeypatch.setattr(jn.SQLitePrivateJournal, "_validate", crash)
    value = grant()
    if fault == "before_commit":
        with pytest.raises(SystemExit):
            storage.journal.reserve(op.PrivateIntent(value), T)
        monkeypatch.setattr(jn.SQLitePrivateJournal, "_validate", original)
        assert storage.reopen().read(value).state is op.JournalState.EMPTY
    else:
        storage.journal.reserve(op.PrivateIntent(value), T)  # returned ACK is deliberately lost
        assert storage.reopen().read(grant()).state is op.JournalState.PENDING
        assert storage.reopen().reserve(op.PrivateIntent(grant()), T + 1) is None


def test_locked_database_is_hold_never_empty(storage):
    db = sqlite3.connect(storage.path, isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(jn.NativeDenied, match="^WAKEHUB_NATIVE_CUSTODY_HOLD$"):
            storage.reopen()
    finally:
        db.rollback()
        db.close()


@pytest.mark.parametrize("damage", ["corrupt", "empty", "missing", "orphan", "schema", "wrong_id"])
def test_corruption_or_replaced_ledger_never_bootstraps(storage, damage):
    if damage in ("corrupt", "empty"):
        storage.path.write_bytes(b"corrupted fixture" if damage == "corrupt" else b"")
    elif damage == "missing":
        storage.path.unlink()
    else:
        with closing(sqlite3.connect(storage.path)) as db, db:
            if damage == "orphan":
                db.execute("INSERT INTO consumed VALUES('orphan',999)")
            elif damage == "schema":
                db.execute("CREATE TRIGGER drop_keys AFTER INSERT ON intents BEGIN DELETE FROM consumed; END")
            else:
                db.execute("UPDATE meta SET journal_id='replaced'")
    with pytest.raises(jn.NativeDenied):
        storage.reopen()


@pytest.mark.parametrize("values", [(0, 1, 1, T), (1, 0, 1, T), (1, 1, 0, T), (1, 1, 1, T - 10)])
def test_epoch_clock_rollback_denied(storage, values):
    storage.journal.checkpoint(2, 2, 2, T, **PINS)
    with pytest.raises(jn.NativeDenied):
        storage.reopen().checkpoint(*values, **PINS)


@pytest.mark.parametrize("pin", ["source_sha", "release_sha", "revocation_sha"])
def test_epoch_cannot_be_reused_for_different_signed_content(storage, pin):
    pins = {**PINS, pin: "f" * (64 if pin == "revocation_sha" else 40)}
    with pytest.raises(jn.NativeDenied):
        storage.reopen().checkpoint(1, 1, 1, T, **pins)


def test_expired_future_duplicate_keys_and_wrong_lane(storage):
    values = [grant(issued_at=T - 29, expires_at=T - 1),
              grant(issued_at=T + 1, expires_at=T + 20),
              grant(target=replace(TARGET, dedicated_profile=r"C:\Private-Fixture\Other"))]
    key = effect_key()
    values.append(grant(key=replace(key, effect_id=key.action_id)))
    for value in values:
        with pytest.raises(jn.NativeDenied):
            storage.journal.reserve(op.PrivateIntent(value), T)
    assert storage.journal.read(grant()).state is op.JournalState.EMPTY


@pytest.mark.parametrize("owner,aces", [
    (RUNNER, []), (SID, None), (SID, [(0, 0, 0x40000000, RUNNER)]),
    (SID, [(0, 0, 0x40000, RUNNER)]), (SID, [(5, 0, 1, SID)]),
])
def test_acl_readback_rejects_foreign_custody(owner, aces):
    with pytest.raises(jn.NativeDenied):
        jn.WindowsPathCustody.check_descriptor(owner, aces, {SID, "S-1-5-18"})


def test_acl_readback_allows_private_owner_and_ignores_inherit_only():
    jn.WindowsPathCustody.check_descriptor(SID,
        [(0, 0, 0x1f01ff, SID), (0, 8, 0x40000000, RUNNER)], {SID})


def test_private_journal_acl_cannot_disclose_to_read_only_foreign_principal():
    with pytest.raises(jn.NativeDenied):
        jn.WindowsPathCustody.check_descriptor(SID, [(0, 0, 0x80000000, RUNNER)], {SID}, private=True)


@pytest.fixture(scope="session")
def crypto(tmp_path_factory):
    exe = shutil.which("ssh-keygen")
    if not exe:
        pytest.fail("Offline signature tests require the real OpenSSH verifier")
    root = tmp_path_factory.mktemp("offline-wakehub-signatures")
    keys, signers = {}, {}
    for role in ("issuer", "human", "observer"):
        key = root / role
        subprocess.run([exe, "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                       check=True, capture_output=True, timeout=10)
        public = Path(str(key) + ".pub").read_text().split()
        signers[role] = root / (role + "-signers")
        signers[role].write_text(auth.IDENTITIES[role] + " " + " ".join(public[:2]) + "\n")
        keys[role] = key
    def signed(body, role, purpose, *, namespace=None):
        file = root / (uuid4().hex + ".json")
        file.write_bytes(auth.signing_bytes(body))
        subprocess.run([exe, "-Y", "sign", "-f", str(keys[role]), "-n",
                       namespace or auth.NAMESPACES[purpose], str(file)],
                       check=True, capture_output=True, timeout=10)
        signature = base64.b64encode(Path(str(file) + ".sig").read_bytes()).decode("ascii")
        return jn.canonical({"body": body, "signature": signature})
    return SimpleNamespace(exe=exe, root=root, keys=keys, signers=signers, signed=signed)


@pytest.fixture
def enrolled(storage, monkeypatch, crypto):
    # This fixture bypasses OS custody only; signature validation still invokes
    # the real reviewed OpenSSH helper for independent keys/namespaces.
    monkeypatch.setattr(auth, "_desktop_identity", lambda target: None)
    monkeypatch.setattr(jn.WindowsPathCustody, "check", lambda self, path, **kw: Path(path))
    value = dict(schema="WakeHubG2Enrollment.v1", task_parent=auth.TASK_PARENT,
        source=asdict(SOURCE), target=asdict(TARGET), release_root=str(ROOT),
        files={}, journal_path=str(storage.path), journal_id=JID, lane=LANE,
        observer_root=str(storage.root), observer_sid=OBSERVER,
        issued_at=T - 60, expires_at=T + 60, enabled=True)
    for name, module in tuple(sys.modules.items()):
        file = getattr(module, "__file__", None)
        if file and (name == "ai_commerce" or name.startswith("ai_commerce.")):
            path = Path(file)
            value["files"][path.relative_to(ROOT).as_posix()] = auth._digest(path.read_bytes())
    enrollment_path = storage.root / "enrollment.json"
    anchor = dict(schema="WakeHubG2Anchor.v1", enrollment=str(enrollment_path),
        operator_sid=SID, runner_sids=[RUNNER], journal_path=str(storage.path), journal_id=JID, lane=LANE,
        verifier=dict(path=crypto.exe, sha256=auth._digest(Path(crypto.exe).read_bytes())))
    for role, path in crypto.signers.items():
        anchor[role + "_signers"] = dict(path=str(path), sha256=auth._digest(path.read_bytes()))
    rev = dict(schema="WakeHubG2Revocations.v1", journal_id=JID, epoch=1, source_epoch=1,
               release_epoch=1, issued_at=T - 1, expires_at=T + 20, revoked=[])
    def save():
        enrollment_path.write_bytes(crypto.signed(value, "issuer", "enrollment"))
        (storage.root / "revocations.json").write_bytes(crypto.signed(rev, "issuer", "revocations"))
    save()
    monkeypatch.setattr(auth, "_load_anchor", lambda: anchor)
    verifier = auth.WindowsGrantVerifier(clock=lambda: T)
    verifier.journal = storage.journal
    verifier._load(T)
    def proof(value, *, pause="RELEASED_INDEPENDENTLY", receiver="ONLINE", namespace=None):
        body = dict(schema="WakeHubG2Grant.v1", task_parent=auth.TASK_PARENT,
                    journal_id=JID, grant=jn.grant_data(value))
        consent = dict(schema="WakeHubG2Consent.v1", task_parent=auth.TASK_PARENT,
            journal_id=JID, grant_sha256=auth._digest(jn.canonical(body)),
            issued_at=value.issued_at, expires_at=value.expires_at, pause=pause, receiver=receiver)
        return op.PrivateGrantProof(crypto.signed(body, "issuer", "grant", namespace=namespace),
                                   crypto.signed(consent, "human", "consent"))
    return SimpleNamespace(verifier=verifier, storage=storage, value=value, rev=rev,
                           anchor=anchor, save=save, proof=proof, crypto=crypto)


def test_real_signatures_verify_only_exact_grant_and_separate_consent(enrolled):
    g = grant()
    p = enrolled.proof(g)
    assert enrolled.verifier.verify_grant(p, START, op.LifecyclePolicy(SOURCE), T) == g
    assert enrolled.verifier.verify_grant(p, op.Operation.REUSE, op.LifecyclePolicy(SOURCE), T) is None
    assert enrolled.verifier.verify_grant(op.PrivateGrantProof(p.signature, p.signature), START,
                                          op.LifecyclePolicy(SOURCE), T) is None


@pytest.mark.parametrize("namespace", ["hostops-v3-request", "hostops-d5", "wakehub-g2-9444-consent@ai-commerce"])
def test_d5_hostops_and_wrong_signature_domains_deny(enrolled, namespace):
    g = grant()
    assert enrolled.verifier.verify_grant(enrolled.proof(g, namespace=namespace), START,
                                          op.LifecyclePolicy(SOURCE), T) is None


@pytest.mark.parametrize("mutation", ["signature", "body", "consent", "unsigned", "boolean"])
def test_fabricated_signed_objects_never_authority(enrolled, mutation):
    g = grant()
    p = enrolled.proof(g)
    signature = jn.decode(p.signature)
    if mutation == "signature":
        signature["signature"] = base64.b64encode(b"not a signature" * 10).decode()
    elif mutation == "body":
        signature["body"]["grant"]["source"]["source_sha"] = "f" * 40
    elif mutation == "unsigned":
        signature = signature["body"]
    elif mutation == "boolean":
        signature = {"signed": True, "enabled": True}
    proof = op.PrivateGrantProof(jn.canonical(signature), b"{}" if mutation == "consent" else p.consent)
    assert enrolled.verifier.verify_grant(proof, START, op.LifecyclePolicy(SOURCE), T) is None


@pytest.mark.parametrize("change", ["source", "release", "epoch", "future", "expired", "30seconds", "sid", "session", "user", "replayed_key"])
def test_even_valid_signatures_cannot_override_local_binding(enrolled, change):
    g = grant()
    changes = {
        "source": dict(source=replace(SOURCE, source_sha="f" * 40)),
        "release": dict(source=replace(SOURCE, release_sha="f" * 40)),
        "epoch": dict(source=replace(SOURCE, source_epoch=2)),
        "future": dict(issued_at=T + 1, expires_at=T + 20),
        "expired": dict(issued_at=T - 20, expires_at=T - 1),
        "30seconds": dict(issued_at=T - 10, expires_at=T + 20),
        "sid": dict(target=replace(TARGET, user_sid=RUNNER)),
        "session": dict(target=replace(TARGET, session_id=8)),
        "user": dict(target=replace(TARGET, user_name="foreign-owner")),
        "replayed_key": dict(key=replace(g.key, effect_id=g.key.action_id)),
    }
    g = replace(g, **changes[change])
    assert enrolled.verifier.verify_grant(enrolled.proof(g), START, op.LifecyclePolicy(SOURCE), T) is None


@pytest.mark.parametrize("pause,receiver", [("PAUSED", "ONLINE"), ("RELEASED_INDEPENDENTLY", "OFFLINE"),
                                           ("RELEASED_INDEPENDENTLY", "UNPROVEN"), ("RELEASED_INDEPENDENTLY", "MUTED")])
def test_human_stop_and_receiver_are_not_released_by_presence(enrolled, pause, receiver):
    g = grant()
    assert enrolled.verifier.verify_grant(enrolled.proof(g, pause=pause, receiver=receiver), START,
                                          op.LifecyclePolicy(SOURCE), T) is None


@pytest.mark.parametrize("mutation", ["task_parent", "disabled", "same_runner_sid", "journal_move", "file_hash", "source_epoch", "revoked", "kill", "locked"])
def test_independent_enrollment_and_revocation_rechecked(enrolled, monkeypatch, mutation):
    g = grant()
    proof = enrolled.proof(g)
    assert enrolled.verifier.verify_grant(proof, START, op.LifecyclePolicy(SOURCE), T) == g
    if mutation == "task_parent":
        enrolled.value["task_parent"] = "f" * 40
    elif mutation == "disabled":
        enrolled.value["enabled"] = False
    elif mutation == "same_runner_sid":
        enrolled.anchor["runner_sids"].append(SID)
    elif mutation == "journal_move":
        enrolled.value["journal_id"] = "b" * 32
    elif mutation == "file_hash":
        enrolled.value["files"]["src/ai_commerce/wakehub/native_runtime.py"] = "0" * 64
    elif mutation == "source_epoch":
        enrolled.rev["source_epoch"] = 2
    elif mutation == "revoked":
        enrolled.rev["revoked"] = [str(g.key.one_shot_key)]
    elif mutation == "kill":
        (enrolled.storage.root / "KILL").touch()
    else:
        monkeypatch.setattr(auth, "_desktop_identity", lambda target: jn.deny())
    enrolled.save()
    assert enrolled.verifier.verify_grant(proof, START, op.LifecyclePolicy(SOURCE), T) is None


def read_fixture(enrolled, *, owned=False):
    g = grant(op.Operation.STATUS)
    proof = enrolled.proof(g, pause="PAUSED", receiver="OFFLINE")
    assert enrolled.verifier.verify_grant(proof, g.operation, op.LifecyclePolicy(SOURCE), T) == g
    runners = tuple((inv.ProcessIdentity(100 + i, T - 60, s.root + r"\bin\Runner.Listener.exe", SID, 7),)
                    for i, s in enumerate(planned_topology()))
    browser = inv.ChromeProcess(inv.ProcessIdentity(200, T - 60, TARGET.chrome_executable, SID, 7),
                                (9444,), ("127.0.0.1",), (TARGET.dedicated_profile,))
    identities = tuple(g[0] for g in runners) + ((browser.identity,) if owned else ())
    snap = inv.PrivateSnapshot(inv.SOURCE_EPOCH, T, TARGET.user_name, SID, 7, ("READY",) * 3,
        runners, (browser,) if owned else (), identities, identities,
        (inv.SocketListener("127.0.0.1", 9444, 200),) if owned else (), True)
    enrollment = enrolled.verifier.authorize_read()
    def save(snapshot=snap, sign=True):
        body = dict(schema="WakeHubG2Inventory.v1", journal_id=JID,
            grant_sha256=auth._digest(jn.canonical(jn.grant_data(g))), snapshot=asdict(snapshot),
            enrollment=asdict(enrollment), desktop=TARGET.desktop, pause="PAUSED", receiver="OFFLINE", verified_at=T)
        (enrolled.storage.root / "inventory.json").write_bytes(
            enrolled.crypto.signed(body, "observer", "inventory") if sign else jn.canonical(body))
    save()
    enrolled.verifier.backend = SimpleNamespace(read_fixed_inventory=lambda: snap)
    return SimpleNamespace(grant=g, proof=proof, snapshot=snap, save=save)


def test_status_preserves_deliberate_stop_with_independent_signed_read(enrolled):
    f = read_fixture(enrolled)
    operator = op.PrivateLifecycleOperator(op.LifecyclePolicy(SOURCE), verifier=enrolled.verifier,
        journal=enrolled.storage.journal, executor=rt.WindowsExecutor(), clock=lambda: T)
    receipt = operator.run(op.Operation.STATUS, f.proof)
    assert receipt.decision is op.Decision.STATUS_OBSERVED
    evidence = enrolled.verifier.read_verified(f.grant, T)
    assert evidence.pause is op.PauseState.PAUSED
    assert evidence.preflight.code == "PAUSED_BY_HUMAN"
    assert receipt.effect is op.EffectAttempt.NOT_ATTEMPTED


def test_separate_runtime_factory_binds_concrete_status_offline(enrolled, monkeypatch):
    f = read_fixture(enrolled)
    monkeypatch.setattr(rt, "windows_only", lambda: None)
    monkeypatch.setattr(rt, "WindowsGrantVerifier", lambda: enrolled.verifier)
    runtime = rt.WindowsPrivateRuntime.from_local_enrollment()
    assert runtime.run(op.Operation.STATUS, f.proof).decision is op.Decision.STATUS_OBSERVED
    assert runtime._authority.journal.path == enrolled.storage.path


def test_factory_journal_failure_is_unknown_reconcile_without_effect(enrolled, monkeypatch):
    monkeypatch.setattr(rt, "windows_only", lambda: None)
    monkeypatch.setattr(rt, "WindowsGrantVerifier", lambda: enrolled.verifier)
    monkeypatch.setattr(rt, "SQLitePrivateJournal", lambda *a, **kw: jn.deny())
    result = rt.WindowsPrivateRuntime.from_local_enrollment().run(START)
    assert result.decision is op.Decision.UNKNOWN_EFFECT
    assert json.loads(result.to_json())["next_operation"] == "RECONCILE_ONLY"
    assert result.effect is op.EffectAttempt.NOT_ATTEMPTED


@pytest.mark.parametrize("mutation", ["wrong_port", "ipv6", "wildcard", "duplicate", "profile", "race", "incomplete", "timeout", "unsigned", "observer_disagrees"])
def test_private_read_negatives_never_infer_absence(enrolled, mutation):
    f = read_fixture(enrolled, owned=True)
    snap = f.snapshot
    browser = snap.chrome_processes[0]
    if mutation in ("wrong_port", "ipv6", "wildcard", "profile"):
        changes = {"wrong_port": dict(ports=(9333,)), "ipv6": dict(addresses=("::1",)),
                   "wildcard": dict(addresses=("0.0.0.0",)), "profile": dict(profiles=(r"C:\Other",))}
        snap = replace(snap, chrome_processes=(replace(browser, **changes[mutation]),))
    elif mutation == "duplicate":
        snap = replace(snap, chrome_processes=(browser, browser))
    elif mutation == "race":
        snap = replace(snap, confirmed_processes=snap.confirmed_processes[:-1])
    elif mutation == "incomplete":
        snap = replace(snap, complete=False)
    elif mutation == "timeout":
        enrolled.verifier.backend = SimpleNamespace(read_fixed_inventory=lambda: (_ for _ in ()).throw(TimeoutError()))
    elif mutation == "unsigned":
        f.save(sign=False)
    if mutation not in ("timeout", "unsigned"):
        enrolled.verifier.backend = SimpleNamespace(read_fixed_inventory=lambda: snap)
        if mutation != "observer_disagrees":
            f.save(snap)
    if mutation == "observer_disagrees":
        # A matching unsigned digest would not detect this foreign observer read.
        f.save(replace(snap, complete=False))
    with pytest.raises(Exception):
        enrolled.verifier.read_verified(f.grant, T)
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.EMPTY


def original_outcome(enrolled, lease, *, basis="INDEPENDENT_DURABLE_ORIGINAL_OPERATION"):
    observation = op.ObservedEffect(lease, op.ObservedOutcome.NO_EFFECT_OBSERVED, T, None)
    body = dict(schema="WakeHubG2OriginalOutcome.v1", journal_id=JID,
        lease=jn.lease_data(lease), original_grant_sha256=auth._digest(jn.canonical(jn.grant_data(lease.intent.grant))),
        observation=jn.observation_data(observation), basis=basis)
    raw = enrolled.crypto.signed(body, "observer", "outcome")
    (enrolled.storage.root / "outcome.json").write_bytes(raw)
    return observation, raw


def fixture_runtime(enrolled):
    runtime = rt.WindowsPrivateRuntime()
    runtime._authority = enrolled.verifier
    runtime._operator = op.PrivateLifecycleOperator(op.LifecyclePolicy(enrolled.verifier.source),
        verifier=enrolled.verifier, journal=enrolled.storage.journal, executor=rt.WindowsExecutor(), clock=lambda: T)
    return runtime


def test_signed_original_no_effect_reconciliation_retains_all_keys(enrolled):
    g = grant()
    lease = enrolled.storage.journal.reserve(op.PrivateIntent(g), T)
    enrolled.storage.journal.mark_unknown(op.PrivateIntent(g))
    observation, raw = original_outcome(enrolled, lease)
    reconcile = grant(op.Operation.RECONCILE_ONLY, reconciles=g.key)
    result = fixture_runtime(enrolled).run(reconcile.operation, enrolled.proof(reconcile))
    assert result.decision is op.Decision.RECONCILED
    assert enrolled.storage.reopen().read(g).observation == observation
    assert enrolled.storage.reopen().reserve(op.PrivateIntent(g), T) is None
    # Lost final ACK/reconciliation replay can only read the same observation.
    assert fixture_runtime(enrolled).run(reconcile.operation, enrolled.proof(reconcile)).decision is op.Decision.RECONCILED


@pytest.mark.parametrize("invalid", ["present_only", "missing", "fake", "wrong_lease"])
def test_unknown_effect_requires_original_proof_not_chrome_presence(enrolled, invalid):
    g = grant()
    lease = enrolled.storage.journal.reserve(op.PrivateIntent(g), T)
    original_outcome(enrolled, replace(lease, lease_id=uuid4()) if invalid == "wrong_lease" else lease,
                     basis="CHROME_PRESENT" if invalid == "present_only" else "INDEPENDENT_DURABLE_ORIGINAL_OPERATION")
    path = enrolled.storage.root / "outcome.json"
    if invalid == "missing":
        path.unlink()
    elif invalid == "fake":
        path.write_bytes(b'{"signed":true}')
    r = grant(op.Operation.RECONCILE_ONLY, reconciles=g.key)
    assert fixture_runtime(enrolled).run(r.operation, enrolled.proof(r)).decision is op.Decision.HOLD
    assert enrolled.storage.reopen().read(grant()).state is op.JournalState.PENDING
    assert enrolled.storage.reopen().reserve(op.PrivateIntent(grant()), T) is None


def test_bare_observation_or_ack_cannot_clear_journal(storage):
    g = grant()
    lease = storage.journal.reserve(op.PrivateIntent(g), T)
    obs = op.ObservedEffect(lease, op.ObservedOutcome.NO_EFFECT_OBSERVED, T, None)
    record = storage.journal.read(g)
    assert storage.journal.complete(lease, obs) is False
    assert storage.journal.resolve(record, obs) is False
    with pytest.raises(jn.NativeDenied):
        storage.journal.resolve_verified(record, obs, b"fake", object())
    assert storage.reopen().read(g).state is op.JournalState.PENDING


@pytest.mark.parametrize("invalid", ["expired", "revoked", "forged_lease"])
def test_concrete_lease_is_rechecked_after_durable_reservation(enrolled, invalid):
    g = grant()
    assert enrolled.verifier.verify_grant(enrolled.proof(g), START, op.LifecyclePolicy(SOURCE), T) == g
    lease = enrolled.storage.journal.reserve(op.PrivateIntent(g), T)
    assert enrolled.verifier.verify_lease(lease, T)
    if invalid == "forged_lease":
        assert not enrolled.verifier.verify_lease(replace(lease, lease_id=uuid4()), T)
    else:
        if invalid == "revoked":
            enrolled.rev["revoked"] = [str(g.key.action_id)]
            enrolled.save()
        with pytest.raises(jn.NativeDenied):
            enrolled.verifier.verify_lease(lease, T + 22 if invalid == "expired" else T)
    assert enrolled.storage.reopen().read(grant()).state is op.JournalState.PENDING


def test_native_effects_are_blocked_before_reservation_even_if_enrolled(enrolled, monkeypatch):
    runtime = fixture_runtime(enrolled)
    monkeypatch.setattr(enrolled.storage.journal, "reserve", lambda *a: pytest.fail("no reservation"))
    for operation in (START, op.Operation.REUSE):
        result = runtime.to_json(operation, enrolled.proof(grant(operation)))
        assert json.loads(result)["code"] == "BLOCKED_NATIVE_START_ATTACH_OWNER_REQUIRED"
        assert json.loads(result)["receipt"]["effect"] == "NOT_ATTEMPTED"
    with pytest.raises(jn.NativeDenied):
        rt.WindowsExecutor().start_dedicated(None)
    with pytest.raises(jn.NativeDenied):
        rt.WindowsExecutor().reuse_owned(None)


@pytest.mark.parametrize("ci", ["CI", "GITHUB_ACTIONS", "GITHUB_RUN_ID", "TF_BUILD"])
def test_ci_runner_has_no_native_authority(monkeypatch, ci):
    monkeypatch.setenv(ci, "true")
    monkeypatch.setattr(rt, "WindowsGrantVerifier", lambda: pytest.fail("must not enroll in CI"))
    runtime = rt.WindowsPrivateRuntime.from_local_enrollment()
    assert runtime.run(START).decision is op.Decision.HOLD


def test_no_implicit_enrollment_and_no_issue_commands(monkeypatch):
    monkeypatch.setattr(rt, "WindowsGrantVerifier", lambda: (_ for _ in ()).throw(PermissionError("private fixture")))
    runtime = rt.WindowsPrivateRuntime.from_local_enrollment()
    for operation in ("STATUS", "START", {"issue": 499}, None):
        assert runtime.run(operation).reason is op.Reason.INVALID_REQUEST
    assert runtime.run(op.Operation.STATUS).reason is op.Reason.AUTHORITY_REQUIRED
    assert rt.WindowsPrivateRuntime().run(START).effect is op.EffectAttempt.NOT_ATTEMPTED


def test_public_receipts_do_not_disclose_private_values(enrolled):
    runtime = fixture_runtime(enrolled)
    result = runtime.to_json(START, enrolled.proof(grant()))
    for private in (SID, TARGET.user_name, TARGET.dedicated_profile, str(enrolled.storage.path),
                    "webSocket", "cookie", "token", "--user-data-dir"):
        assert private not in result
    body = json.loads(result)
    assert body["source"] == "SOURCE_ONLY"
    assert body["native_effect"] == "NOT_ATTEMPTED"


@pytest.mark.parametrize("invalid", ["runner", "same_keys", "digest", "foreign_principal"])
def test_admin_anchor_policy_cannot_be_fabricated_or_reuse_roles(enrolled, monkeypatch, tmp_path, invalid):
    anchor = json.loads(jn.canonical(enrolled.anchor))
    assert auth._validate_anchor(anchor) == anchor
    if invalid == "runner":
        anchor["operator_sid"] = RUNNER
    elif invalid == "same_keys":
        # Same public key under the other principal still fails independence.
        source = enrolled.crypto.signers["issuer"].read_text().split()
        path = tmp_path / "same-key-signers"
        path.write_text(auth.IDENTITIES["human"] + " " + " ".join(source[1:]) + "\n")
        anchor["human_signers"] = dict(path=str(path), sha256=auth._digest(path.read_bytes()))
    elif invalid == "digest":
        anchor["verifier"]["sha256"] = "0" * 64
    else:
        path = tmp_path / "foreign-signers"
        path.write_text(enrolled.crypto.signers["issuer"].read_text().replace("wakehub-g2-issuer", "hostops-human"))
        anchor["issuer_signers"] = dict(path=str(path), sha256=auth._digest(path.read_bytes()))
    with pytest.raises(jn.NativeDenied):
        auth._validate_anchor(anchor)


@pytest.mark.parametrize("sid,session", [(RUNNER, 7), (SID, 0), (SID, 8)])
def test_native_identity_rejects_runner_session_zero_and_foreign_session(monkeypatch, sid, session):
    monkeypatch.setattr(auth, "windows_only", lambda: None)
    monkeypatch.setattr(auth, "_windows_process_sid", lambda: sid)
    monkeypatch.setattr(auth, "_interactive_session", lambda: session)
    with pytest.raises(jn.NativeDenied):
        auth._desktop_identity(TARGET)


def test_non_windows_denies_before_loading_any_native_api(monkeypatch):
    # Replace only the authority's module reference, never global os.name.
    monkeypatch.setattr(auth, "os", SimpleNamespace(name="posix", environ={}))
    with pytest.raises(jn.NativeDenied):
        auth.windows_only()


@pytest.mark.parametrize("key", ["CI", "GITHUB_ACTIONS", "GITHUB_RUN_ID", "TF_BUILD", "BUILD_BUILDID"])
def test_native_desktop_entry_keeps_local_only_gate(monkeypatch, key):
    calls = []
    monkeypatch.setattr(auth, "_attest_desktop_identity", calls.append)
    monkeypatch.setattr(auth, "os", SimpleNamespace(name="nt", environ={key: "false"}))
    with pytest.raises(jn.NativeDenied):
        auth._desktop_identity(TARGET)
    assert calls == []

    monkeypatch.setattr(auth, "os", SimpleNamespace(name="nt", environ={}))
    auth._desktop_identity(TARGET)
    assert calls == [TARGET]


def test_durable_outcome_proof_is_reverified_after_reopen(enrolled):
    g = grant()
    lease = enrolled.storage.journal.reserve(op.PrivateIntent(g), T)
    observation, raw = original_outcome(enrolled, lease)
    record = enrolled.storage.journal.read(g)
    assert enrolled.storage.journal.resolve_verified(record, observation, raw, enrolled.verifier)
    with closing(sqlite3.connect(enrolled.storage.path)) as db, db:
        db.execute("UPDATE intents SET proof=?", (b'{"body":{},"signature":"forged"}',))
    # A different key cannot skip a forged older OBSERVED row.
    enrolled.verifier.journal = enrolled.storage.reopen()
    fresh = grant()
    assert enrolled.verifier.verify_grant(enrolled.proof(fresh), START,
                                          op.LifecyclePolicy(SOURCE), T) is None


def test_reconcile_original_outcome_across_release_and_session_changes(enrolled):
    g = grant()
    lease = enrolled.storage.journal.reserve(op.PrivateIntent(g), T)
    observation, raw = original_outcome(enrolled, lease)
    next_source = replace(SOURCE, source_epoch=2, release_epoch=2, release_sha="b" * 40)
    next_target = replace(TARGET, session_id=8)
    enrolled.value["source"] = asdict(next_source)
    enrolled.value["target"] = asdict(next_target)
    enrolled.rev.update(source_epoch=2, release_epoch=2, epoch=2)
    enrolled.save()
    enrolled.verifier._load(T)
    reconcile = grant(op.Operation.RECONCILE_ONLY, source=next_source, target=next_target, reconciles=g.key)
    assert fixture_runtime(enrolled).run(reconcile.operation, enrolled.proof(reconcile)).decision is op.Decision.RECONCILED
    assert enrolled.storage.reopen().read(g).observation == observation


def test_owner_admission_and_existing_consumer_closure():
    # Trusted repository planner loads immutable base owners; no registry edits,
    # fake owner comments, Git writes or environment/guard changes are used.
    groups = minimum_test.approved_groups()
    records = impact_v21.load_baseline_component_owner_records(root=ROOT,
        base_sha=auth.TASK_PARENT, existing_groups=groups)
    baseline = (*groups, *(r["group"] for r in records))
    data = json.loads((ROOT / PATHS[-1]).read_text())
    # This owner is now committed on the authorized baseline. Re-admitting its
    # manifest as NEW would defeat the immutable owner rule behind #541.
    assert any(r["group"].name == "wakehub-g2-native" for r in records)
    changed = PATHS[:-1]
    impact = impact_v21.select_impact(root=ROOT, changed_paths=changed, groups=baseline)
    assert impact.runnable, impact.missing_mapping
    wakehub_groups = {
        "wakehub-g2-native",
        "wakehub-private-operator",
        "wakehub-native-inventory",
        "hostops-personal",
    }
    wakehub_tests = {
        PATHS[3],
        "tests/test_wakehub_private_operator.py",
        "tests/test_wakehub_native_inventory.py",
        "tests/test_hostops_personal.py",
    }
    assert set(impact.selected_groups) == wakehub_groups
    assert set(impact.selected_tests) == wakehub_tests
    assert "ONBOARD_CONSUMER_OWNER_CLOSURE" in impact.reason_codes

    runner = "src/ai_commerce/wakehub_runtime/runner.py"
    hostops = "src/ai_commerce/hostops_v3/personal.py"
    reverse, _ = impact_v21._reverse_import_graph(ROOT, [*PATHS[:3], runner, hostops])
    assert runner not in reverse[PATHS[1]]
    assert runner in reverse[PATHS[2]]  # Retained Production reads use the native DACL reader.
    assert PATHS[0] in reverse[PATHS[1]]  # Signed native runtime still depends on its authority.
    assert hostops in reverse[runner]  # Local HostOps imports the protected supervisor.

    # The historical G2 baseline predates these two committed component owners.
    current_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    current_records = impact_v21.load_baseline_component_owner_records(
        root=ROOT, base_sha=current_head, existing_groups=groups)
    current_groups = (*groups, *(r["group"] for r in current_records))
    supervisor_impact = impact_v21.select_impact(root=ROOT, changed_paths=(runner,), groups=current_groups)
    assert supervisor_impact.runnable, supervisor_impact.missing_mapping
    assert {"wakehub-runtime", "hostops-personal"} <= set(supervisor_impact.selected_groups)
    assert {"tests/test_wakehub_runtime.py", "tests/test_hostops_personal.py"} <= set(supervisor_impact.selected_tests)

    profiles = json.loads((ROOT / ".github/ef02/verify-profiles.json").read_text())
    candidate = minimum_test.file_hashes(ROOT)
    base = dict(candidate)
    plan = impact_v21.registered_action_plan(repo=ROOT, base_sha=auth.TASK_PARENT,
        base_files=base, candidate_files=candidate, changed_paths=changed, required_acs=data["acs"],
        fallback_argv=profiles["mt01-component-onboarding"], groups=groups,
        registered_profiles=profiles, allowed_paths=changed)
    assert plan["selected_groups"] == sorted(wakehub_groups)
    assert set(plan["impact_v21"]["selected_tests"]) == wakehub_tests
    assert not plan["unknown_acs"]
    assert all(g["execute"] for g in plan["groups"]), plan["reason_codes"]
    for selected in plan["groups"]:
        assert selected["selected_profile"] == "mt01-component-onboarding"
        assert impact_v21.verified_onboarding_binding(workspace=ROOT, binding=selected["binding"],
            changed_paths=changed, allowed_paths=changed, base_sha=auth.TASK_PARENT,
            registered_profiles=profiles, expected_group=selected["group"])


def n3b_fixture(enrolled, monkeypatch, operation=START):
    """Real G2 signatures/durable store; ALL desktop and inventory seams offline.

    The positive result proves SOURCE_VERIFIED routing only. Neither these
    synthetic desktop observations nor the source contract enroll a native peer.
    """
    ca = rt.acquisition
    snap = read_fixture(enrolled, owned=operation is op.Operation.REUSE).snapshot
    g = grant(operation)
    proof = enrolled.proof(g)
    runtime = fixture_runtime(enrolled)
    reads, observations = [], []

    def read():
        reads.append("signed inventory")
        current = replace(snap, observed_at=T - .5 + len(reads) * .125)
        body = dict(schema="WakeHubG2Inventory.v1", journal_id=JID,
            grant_sha256=auth._digest(jn.canonical(jn.grant_data(g))), snapshot=asdict(current),
            enrollment=asdict(enrolled.verifier.authorize_read()), desktop=TARGET.desktop,
            pause="RELEASED_INDEPENDENTLY", receiver="ONLINE", verified_at=T)
        (enrolled.storage.root / "inventory.json").write_bytes(
            enrolled.crypto.signed(body, "observer", "inventory"))
        return current

    enrolled.verifier.backend = SimpleNamespace(read_fixed_inventory=read)
    local = PureWindowsPath(r"C:\Private-Fixture\Local")
    env = ca.ChromeEnvironment(PureWindowsPath(TARGET.chrome_executable),
        PureWindowsPath(TARGET.dedicated_profile), "Default", "http://127.0.0.1:9444", 9444,
        operation is START, local / "AI-Commerce" / "Chrome-Acquisition" / "config.json")
    process = (200, TARGET.chrome_executable, "offline exact command", 7, SID,
               datetime.fromtimestamp(T - 60, timezone.utc).isoformat())
    observation = ((local, 7, SID), env,
        ((("127.0.0.1", 9444, 200),), (process,)) if operation is op.Operation.REUSE else ((), ()))
    f = SimpleNamespace(runtime=runtime, grant=g, proof=proof, env=env,
        observation=observation, code="REUSE_ONLY" if operation is op.Operation.REUSE else "BLOCKED_NOT_DEPLOYED",
        reads=reads, observations=observations)

    def observe(checkout):
        assert checkout == ROOT
        observations.append("N3-A read")
        return f.code, f.observation

    def forbidden(*args, **kwargs):
        pytest.fail("Source preflight must not invoke native effects, provisioning or browser access")

    monkeypatch.setattr(ca, "_logon_observation", observe)
    for name in ("run", "_query_windows", "_NativeEnrollment", "_probe_cdp", "verify_playwright_attach", "build_opener"):
        monkeypatch.setattr(ca, name, forbidden)
    # Guard acquisition's process calls without mutating the shared module:
    # G2 and these offline fixtures still need real OpenSSH signing/verification.
    monkeypatch.setattr(ca, "subprocess", SimpleNamespace(
        Popen=forbidden, run=forbidden, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
        TimeoutExpired=subprocess.TimeoutExpired))
    runtime._operator._executor = SimpleNamespace(start_dedicated=forbidden, reuse_owned=forbidden)
    return f


@pytest.mark.parametrize("operation", [START, op.Operation.REUSE])
def test_n3b_signed_exact_route_and_durable_lease_still_require_native_owner(enrolled, monkeypatch, operation):
    f = n3b_fixture(enrolled, monkeypatch, operation)
    result = f.runtime.preflight_9444(ROOT, operation, f.proof)
    assert result.code is rt.Native9444Code.OWNER_REQUIRED
    assert result.contract.grant == f.grant
    assert result.contract.environment == f.env  # Includes exact profile-directory/config.
    assert f.reads == ["signed inventory"] * 2
    assert f.observations == ["N3-A read"] * 2
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.EMPTY
    public = json.loads(result.to_json())
    assert public["source_validation"] == "SOURCE_VERIFIED"
    assert public["receipt"]["decision"] == "HOLD"
    assert public["native_effect"] == "NOT_ATTEMPTED"
    assert public["desktop_executor"] == "NOT_ENROLLED_BY_SOURCE"
    assert public["lease"] == "NOT_RESERVED_BY_PREFLIGHT"
    # Existing G2 reservation and verifier, never a second ownership ledger.
    lease = enrolled.storage.journal.reserve(op.PrivateIntent(result.contract.grant), T)
    assert type(lease) is op.PrivateLease
    assert enrolled.verifier.verify_lease(lease, T)
    for supplied in (lease, replace(lease, lease_id=uuid4()), result.contract):
        with pytest.raises(jn.NativeDenied):
            rt.WindowsExecutor().start_dedicated(supplied)
        with pytest.raises(jn.NativeDenied):
            rt.WindowsExecutor().reuse_owned(supplied)
        assert rt.acquisition._start_or_reuse_9444(ROOT, request_id="same-logon", grant=supplied)["code"] == "BLOCKED_NOT_DEPLOYED"
    assert f.runtime.run(operation, f.proof).effect is op.EffectAttempt.NOT_ATTEMPTED
    # Even a legitimate durable lease is not a fresh authenticated handoff.
    for state in (op.JournalState.PENDING, op.JournalState.UNKNOWN):
        if state is op.JournalState.UNKNOWN:
            enrolled.storage.journal.mark_unknown(op.PrivateIntent(f.grant))
        held = f.runtime.preflight_9444(ROOT, operation, f.proof)
        assert held.code is rt.Native9444Code.RECONCILE_ONLY
        assert held.contract is None
        assert json.loads(held.to_json())["receipt"]["next_operation"] == "RECONCILE_ONLY"
    assert len(f.reads) == len(f.observations) == 2
    for private in (SID, TARGET.user_name, TARGET.chrome_executable, TARGET.dedicated_profile,
                    str(f.env.config_path), str(f.grant.key.action_id), "offline exact command"):
        assert private not in result.to_json()


@pytest.mark.parametrize("invalid", ["synthetic", "typed_text", "forged_signature", "expired", "revoked",
    "source", "release_epoch", "sid", "session", "paused", "receiver_offline", "locked_desktop"])
def test_n3b_preflight_never_downgrades_g2_signed_authority(enrolled, monkeypatch, invalid):
    f = n3b_fixture(enrolled, monkeypatch)
    proof = f.proof
    changes = {"expired": dict(issued_at=T - 20, expires_at=T - 1),
        "source": dict(source=replace(SOURCE, source_sha="f" * 40)),
        "release_epoch": dict(source=replace(SOURCE, release_epoch=2)),
        "sid": dict(target=replace(TARGET, user_sid=RUNNER)),
        "session": dict(target=replace(TARGET, session_id=8))}
    if invalid in changes:
        proof = enrolled.proof(replace(f.grant, **changes[invalid]))
    elif invalid == "synthetic":
        proof = f.grant
    elif invalid == "typed_text":
        proof = op.PrivateGrantProof(b"Human approved in GitHub", b"same SID")
    elif invalid == "forged_signature":
        proof = op.PrivateGrantProof(b'{"signed":true}', f.proof.consent)
    elif invalid == "revoked":
        enrolled.rev["revoked"] = [str(f.grant.key.action_id)]
        enrolled.save()
    elif invalid == "paused":
        proof = enrolled.proof(f.grant, pause="PAUSED")
    elif invalid == "receiver_offline":
        proof = enrolled.proof(f.grant, receiver="OFFLINE")
    else:
        monkeypatch.setattr(auth, "_desktop_identity", lambda target: jn.deny())
    result = f.runtime.preflight_9444(ROOT, START, proof)
    assert result.code is rt.Native9444Code.AUTHORITY_REQUIRED
    assert result.contract is None
    assert f.reads == f.observations == []
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.EMPTY


@pytest.mark.parametrize("invalid", ["no_config", "allow_launch_false", "unknown", "sid", "session_zero",
    "session", "executable", "profile", "config", "endpoint", "port", "launch_flag", "presence", "drift"])
def test_n3b_exact_advisory_cannot_select_another_target(enrolled, monkeypatch, invalid):
    f = n3b_fixture(enrolled, monkeypatch)
    (local, session, sid), env, identity = f.observation
    if invalid in ("no_config", "allow_launch_false", "unknown"):
        f.code = {"no_config": "FIRST_SUPERVISED_ENROLLMENT_REQUIRED",
                  "allow_launch_false": "LAUNCH_GRANT_REQUIRED", "unknown": "UNKNOWN_EFFECT"}[invalid]
    elif invalid == "sid":
        sid = RUNNER
    elif invalid in ("session_zero", "session"):
        session = 0 if invalid == "session_zero" else 8
    elif invalid == "presence":
        identity = ((), ((999, "unproven", "unproven", 7, SID, "unproven"),))
    elif invalid == "drift":
        def observe(checkout):
            f.observations.append("N3-A read")
            return f.code, (f.observation if len(f.observations) == 1 else (None, None, None))
        monkeypatch.setattr(rt.acquisition, "_logon_observation", observe)
    else:
        env = replace(env, **{
            "executable": dict(executable=PureWindowsPath(r"C:\Other\chrome.exe")),
            "profile": dict(user_data_dir=PureWindowsPath(r"C:\Other\Profile")),
            "config": dict(config_path=local / "chrome.json"),
            "endpoint": dict(endpoint="http://localhost:9444"), "port": dict(port=9333),
            "launch_flag": dict(allow_launch=False),
        }[invalid])
    f.observation = ((local, session, sid), env, identity)
    result = f.runtime.preflight_9444(ROOT, START, f.proof)
    assert result.contract is None
    assert result.code in (rt.Native9444Code.ADVISORY_HOLD, rt.Native9444Code.TARGET_MISMATCH,
                           rt.Native9444Code.EVIDENCE_GAP)
    assert len(f.reads) == 1
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.EMPTY


@pytest.mark.parametrize("invalid", ["stale_read", "read_timeout", "concurrent_logon", "revoked_after_read"])
def test_n3b_freshness_and_last_moment_journal_veto(enrolled, monkeypatch, invalid):
    f = n3b_fixture(enrolled, monkeypatch)
    original = enrolled.verifier.backend.read_fixed_inventory
    calls = []
    def read():
        calls.append("read")
        if len(calls) == 2:
            if invalid == "read_timeout":
                raise TimeoutError("private token/path")
            if invalid == "stale_read":
                # A signed but repeated observation is not a second fresh read.
                f.reads.pop()
        current = original()
        if len(calls) == 2 and invalid == "concurrent_logon":
            enrolled.storage.journal.reserve(op.PrivateIntent(f.grant), T)
        if len(calls) == 2 and invalid == "revoked_after_read":
            enrolled.rev["revoked"] = [str(f.grant.key.effect_id)]
            enrolled.save()
        return current
    enrolled.verifier.backend = SimpleNamespace(read_fixed_inventory=read)
    result = f.runtime.preflight_9444(ROOT, START, f.proof)
    assert result.contract is None
    assert len(calls) == 2  # No retry/third read after timeout, crash or a veto.
    assert result.code in (rt.Native9444Code.EVIDENCE_GAP, rt.Native9444Code.RECONCILE_ONLY,
                           rt.Native9444Code.AUTHORITY_REQUIRED)


def test_n3b_service_only_and_arbitrary_modes_have_no_desktop_fallback(enrolled, monkeypatch):
    f = n3b_fixture(enrolled, monkeypatch)
    f.runtime._broker = object()  # A service connection is not a GUI owner.
    result = f.runtime.preflight_9444(ROOT, START, f.proof)
    assert result.code is rt.Native9444Code.DESKTOP_TRANSPORT_REQUIRED
    for mode in (None, "START", {"issue": "start"}, op.Operation.STATUS, op.Operation.RECONCILE_ONLY):
        assert f.runtime.preflight_9444(ROOT, mode, f.proof).code is rt.Native9444Code.INVALID_REQUEST
    assert f.reads == f.observations == []


@pytest.mark.parametrize("drift", ["pid", "creation", "exe", "sid", "session", "binding", "duplicate"])
def test_n3b_reuse_requires_same_g2_and_n3a_process_never_starts(enrolled, monkeypatch, drift):
    f = n3b_fixture(enrolled, monkeypatch, op.Operation.REUSE)
    desktop, env, (listeners, processes) = f.observation
    process = list(processes[0])
    if drift == "pid":
        process[0] += 1
    elif drift == "creation":
        process[5] = datetime.fromtimestamp(T - 59, timezone.utc).isoformat()
    elif drift == "exe":
        process[1] = r"C:\Other\chrome.exe"
    elif drift == "sid":
        process[4] = RUNNER
    elif drift == "session":
        process[3] = 8
    elif drift == "binding":
        listeners = (("0.0.0.0", 9444, 200),)
    processes = (tuple(process),) * (2 if drift == "duplicate" else 1)
    f.observation = (desktop, env, (listeners, processes))
    result = f.runtime.preflight_9444(ROOT, op.Operation.REUSE, f.proof)
    assert result.code is rt.Native9444Code.TARGET_MISMATCH
    assert result.contract is None
    assert len(f.reads) == 1
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.EMPTY


@pytest.mark.parametrize("cross_role", [False, True])
def test_n3b_independently_reconciled_no_effect_still_consumes_grant(enrolled, monkeypatch, cross_role):
    f = n3b_fixture(enrolled, monkeypatch)
    lease = enrolled.storage.journal.reserve(op.PrivateIntent(f.grant), T)
    observation, raw = original_outcome(enrolled, lease)
    assert enrolled.storage.journal.resolve_verified(enrolled.storage.journal.read(f.grant),
                                                    observation, raw, enrolled.verifier)
    repeated = (replace(f.grant, key=replace(effect_key(), effect_id=f.grant.key.action_id))
                if cross_role else f.grant)
    result = f.runtime.preflight_9444(ROOT, START, enrolled.proof(repeated))
    assert result.code is rt.Native9444Code.DUPLICATE
    assert result.contract is None
    assert f.reads == f.observations == []


def test_n3b_public_contract_serializer_has_closed_code_allowlist():
    result = rt.Native9444Preflight(START, rt.Native9444Code.ADVISORY_HOLD,
        op.Reason.EVIDENCE_GAP, advisory=r"private SID/path/token")
    assert "private SID/path/token" not in result.to_json()
    assert json.loads(result.to_json())["advisory"] == "ABSENCE_UNPROVEN"
    with pytest.raises(ValueError, match="^WAKEHUB_9444_PUBLIC_INPUT_INVALID$"):
        replace(result, code=SimpleNamespace(value="private SID/path/token")).to_json()


def n3b2_fixture(enrolled, monkeypatch, operation=START, *, matching=False):
    f = n3b_fixture(enrolled, monkeypatch, operation)
    en = rt.enrollment
    enrollment = en.EnrollmentPins(SOURCE, 1, SID, OBSERVER, (RUNNER,), "1" * 64, "2" * 64,
        "3" * 64, "4" * 64, "5" * 64, "6" * 64, JID)
    f.pins = en.DesktopBootstrapPins(enrollment, TARGET,
        inv.ProcessIdentity(333, T - 60, en.DESKTOP_IMAGE, SID, 7), "0000000000012345",
        "7" * 64, "8" * 64, str(f.env.config_path), "9" * 64, "Default", f.env.allow_launch)
    new = set() if matching else {"desktop_transport", "desktop_outcome"}
    f.rows = tuple(en.Readback(r.name, "ABSENT") if r.name in new else en.Readback(r.name, "PRESENT", r.value)
                   for r in en.desktop_bootstrap_resources(f.pins))
    return f


def source_bootstrap(f, *, proof=None, pins=None, rows=None, previous_plan=None):
    return f.runtime.source_bootstrap_9444(ROOT, f.grant.operation, f.proof if proof is None else proof,
        pins=f.pins if pins is None else pins, readback=f.rows if rows is None else rows,
        previous_plan=previous_plan)


@pytest.mark.parametrize("operation", [START, op.Operation.REUSE])
@pytest.mark.parametrize("matching", [False, True])
def test_n3b2_signed_bootstrap_is_source_ready_only_and_all_effect_paths_deny(enrolled, monkeypatch, operation, matching):
    f = n3b2_fixture(enrolled, monkeypatch, operation, matching=matching)
    result = source_bootstrap(f)
    assert result.source_ready
    public = json.loads(result.to_json())
    assert public["code"] == "SOURCE_READY_FOR_ENROLLMENT"
    assert public["decision"] == "HOLD"
    assert public["start"] == public["reuse"] == "DENY"
    assert public["bootstrap"]["first_boot_eligible"] is not matching
    assert public["native_effect"] == "NOT_ATTEMPTED"
    assert tuple(public["missing_owners"]) == rt.enrollment.DESKTOP_MISSING_OWNERS
    assert len(f.reads) == len(f.observations) == 2
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.EMPTY
    assert f.pins.allow_launch is f.env.allow_launch  # REUSE accepts false, never changes it.
    for supplied in (result, result.plan, f.pins, result.preflight.contract):
        with pytest.raises(jn.NativeDenied): rt.WindowsExecutor().start_dedicated(supplied)
        with pytest.raises(jn.NativeDenied): rt.WindowsExecutor().reuse_owned(supplied)
    assert f.runtime.run(operation, f.proof).effect is op.EffectAttempt.NOT_ATTEMPTED
    for secret in (SID, TARGET.user_name, TARGET.chrome_executable, TARGET.dedicated_profile,
                   f.pins.logon_id, str(f.env.config_path), str(f.grant.key.action_id), result.plan.digest):
        assert secret not in result.to_json()


@pytest.mark.parametrize("fault", ["forged", "expired", "revoked", "locked", "stale_source", "stale_release"])
def test_n3b2_offline_ready_bytes_never_override_signed_authority(enrolled, monkeypatch, fault):
    f = n3b2_fixture(enrolled, monkeypatch, matching=True)
    proof = f.proof
    if fault == "forged": proof = op.PrivateGrantProof(b'{"signed":true}', proof.consent)
    elif fault == "expired": proof = enrolled.proof(replace(f.grant, issued_at=T - 20, expires_at=T - 1))
    elif fault == "revoked":
        enrolled.rev["revoked"] = [str(f.grant.key.one_shot_key)]; enrolled.save()
    elif fault == "locked": monkeypatch.setattr(auth, "_desktop_identity", lambda target: jn.deny())
    elif fault == "stale_source":
        enrolled.value["files"]["src/ai_commerce/wakehub/native_runtime.py"] = "0" * 64; enrolled.save()
    elif fault == "stale_release": proof = enrolled.proof(replace(f.grant, source=replace(SOURCE, release_epoch=2)))
    result = source_bootstrap(f, proof=proof)
    assert result.preflight.code is rt.Native9444Code.AUTHORITY_REQUIRED
    assert not result.source_ready and result.plan is None
    assert f.reads == f.observations == []
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.EMPTY


@pytest.mark.parametrize("fault", ["no_config", "allow_launch_false", "port9333", "sid", "session0", "profile", "foreign_pid"])
def test_n3b2_exact_chrome_and_desktop_boundary_is_not_overridden(enrolled, monkeypatch, fault):
    f = n3b2_fixture(enrolled, monkeypatch)
    (local, session, sid), env, identities = f.observation
    if fault == "no_config": f.code = "FIRST_SUPERVISED_ENROLLMENT_REQUIRED"
    elif fault == "allow_launch_false": f.code = "LAUNCH_GRANT_REQUIRED"
    elif fault == "port9333": env = replace(env, port=9333, endpoint="http://127.0.0.1:9333")
    elif fault == "sid": sid = RUNNER
    elif fault == "session0": session = 0
    elif fault == "profile": env = replace(env, user_data_dir=PureWindowsPath(r"C:\Foreign\Profile"))
    elif fault == "foreign_pid": identities = ((("127.0.0.1", 9444, 999),), ())
    f.observation = ((local, session, sid), env, identities)
    result = source_bootstrap(f)
    assert not result.source_ready and result.plan is None
    assert result.preflight.code in (rt.Native9444Code.ADVISORY_HOLD, rt.Native9444Code.TARGET_MISMATCH,
                                     rt.Native9444Code.EVIDENCE_GAP)
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.EMPTY


@pytest.mark.parametrize("fault", ["source", "target", "journal", "config_path", "profile_directory", "launch", "future_peer"])
def test_n3b2_bootstrap_pins_must_match_independently_verified_g2_route(enrolled, monkeypatch, fault):
    f = n3b2_fixture(enrolled, monkeypatch)
    changes = {
        "source": dict(enrollment=replace(f.pins.enrollment, source=replace(SOURCE, release_epoch=2))),
        "target": dict(target=replace(TARGET, dedicated_profile=r"C:\Foreign\Profile")),
        "journal": dict(enrollment=replace(f.pins.enrollment, journal_id="b" * 32)),
        "config_path": dict(config_path=r"C:\Foreign\AI-Commerce\Chrome-Acquisition\config.json"),
        "profile_directory": dict(profile_directory="Other"), "launch": dict(allow_launch=False),
        "future_peer": dict(peer=replace(f.pins.peer, created_at=T + 1)),
    }
    result = source_bootstrap(f, pins=replace(f.pins, **changes[fault]))
    assert result.preflight.code is rt.Native9444Code.TARGET_MISMATCH
    assert not result.source_ready
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.EMPTY


@pytest.mark.parametrize("fault", ["absent_config", "unknown_readback", "bad_hash", "foreign_acl", "symlink"])
def test_n3b2_signed_preflight_does_not_make_bad_bootstrap_readback_ready(enrolled, monkeypatch, fault):
    f = n3b2_fixture(enrolled, monkeypatch)
    rows = list(f.rows); i = next(i for i, r in enumerate(rows) if r.name == "chrome_config")
    if fault == "absent_config": rows[i] = rt.enrollment.Readback("chrome_config", "ABSENT")
    elif fault == "unknown_readback": rows[i] = rt.enrollment.Readback("chrome_config", "UNKNOWN")
    else:
        body = jn.decode(rows[i].value)
        key, value = {"bad_hash": ("image_sha256", "0" * 64), "foreign_acl": ("writers", "FOREIGN"),
                      "symlink": ("reparse_points", True)}[fault]
        body[key] = value; rows[i] = replace(rows[i], value=jn.canonical(body))
    result = source_bootstrap(f, rows=tuple(rows))
    assert result.preflight.code is rt.Native9444Code.OWNER_REQUIRED
    assert not result.source_ready
    assert json.loads(result.to_json())["next_operation"] == "RECONCILE_ONLY"
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.EMPTY


def test_n3b2_concurrent_reservation_vetoes_matching_offline_lane(enrolled, monkeypatch):
    f = n3b2_fixture(enrolled, monkeypatch)
    original = rt.enrollment.desktop_bootstrap_plan
    def competing_start(*args, **kwargs):
        # A different real SQLite connection wins while this source plan is
        # being computed. No verifier or journal ownership gate is replaced.
        with ThreadPoolExecutor(1) as pool:
            lease = pool.submit(enrolled.storage.reopen().reserve, op.PrivateIntent(f.grant), T).result()
        assert type(lease) is op.PrivateLease
        return original(*args, **kwargs)
    monkeypatch.setattr(rt.enrollment, "desktop_bootstrap_plan", competing_start)
    result = source_bootstrap(f)
    assert result.preflight.code is rt.Native9444Code.RECONCILE_ONLY
    assert json.loads(result.to_json())["decision"] == "UNKNOWN_EFFECT"
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.PENDING
    assert enrolled.storage.reopen().reserve(op.PrivateIntent(grant()), T) is None


@pytest.mark.parametrize("fault", ["reservation_error", "spawn_ambiguity", "timeout", "lost_ack"])
def test_n3b2_durable_external_unknown_has_exactly_no_second_start(enrolled, monkeypatch, fault):
    f = n3b2_fixture(enrolled, monkeypatch, matching=True)
    def forbidden(*args, **kwargs): pytest.fail("UNKNOWN reached a second native start/attach")
    monkeypatch.setattr(rt.WindowsExecutor, "start_dedicated", forbidden)
    monkeypatch.setattr(rt.WindowsExecutor, "reuse_owned", forbidden)
    # Offline state representing an external owner's possible effect. No native
    # executor exists here, and no successful spawn is invented or performed.
    enrolled.storage.journal.reserve(op.PrivateIntent(f.grant), T)
    if fault != "lost_ack": enrolled.storage.journal.mark_unknown(op.PrivateIntent(f.grant))
    for _ in range(2):
        f.runtime = fixture_runtime(enrolled)
        result = source_bootstrap(f)
        assert result.preflight.code is rt.Native9444Code.RECONCILE_ONLY
        assert json.loads(result.to_json())["decision"] == "UNKNOWN_EFFECT"
        assert json.loads(result.to_json())["next_operation"] == "RECONCILE_ONLY"
        assert result.plan is None
        assert f.runtime.run(START, f.proof).effect is op.EffectAttempt.NOT_ATTEMPTED
        assert enrolled.storage.reopen().reserve(op.PrivateIntent(grant()), T) is None
    assert f.reads == f.observations == []
    with closing(sqlite3.connect(enrolled.storage.path)) as db:
        assert db.execute("SELECT count(*) FROM intents").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM consumed").fetchone() == (3,)


def test_n3b2_consumed_grant_stays_consumed_after_signed_no_effect(enrolled, monkeypatch):
    f = n3b2_fixture(enrolled, monkeypatch, matching=True)
    lease = enrolled.storage.journal.reserve(op.PrivateIntent(f.grant), T)
    observation, raw = original_outcome(enrolled, lease)
    assert enrolled.storage.journal.resolve_verified(enrolled.storage.journal.read(f.grant),
                                                    observation, raw, enrolled.verifier)
    result = source_bootstrap(f)
    assert result.preflight.code is rt.Native9444Code.DUPLICATE
    assert not result.source_ready and f.reads == []


@pytest.mark.parametrize("fault", ["revoked_during_plan", "final_read_timeout"])
def test_n3b2_final_authority_and_journal_readback_cannot_be_skipped(enrolled, monkeypatch, fault):
    f = n3b2_fixture(enrolled, monkeypatch)
    if fault == "revoked_during_plan":
        original = rt.enrollment.desktop_bootstrap_plan
        def revoke(*args, **kwargs):
            result = original(*args, **kwargs)
            enrolled.rev["revoked"] = [str(f.grant.key.action_id)]; enrolled.save()
            return result
        monkeypatch.setattr(rt.enrollment, "desktop_bootstrap_plan", revoke)
    else:
        original = f.runtime._operator._record
        calls = []
        def record(*args, **kwargs):
            calls.append(1)
            if len(calls) == 3: raise TimeoutError("private path/token must not escape")
            return original(*args, **kwargs)
        monkeypatch.setattr(f.runtime._operator, "_record", record)
    result = source_bootstrap(f)
    assert not result.source_ready
    assert result.preflight.code is (rt.Native9444Code.AUTHORITY_REQUIRED if fault == "revoked_during_plan"
                                     else rt.Native9444Code.RECONCILE_ONLY)
    assert "private path/token" not in result.to_json()
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.EMPTY


def test_n3b2_postflight_never_turns_absent_or_unknown_into_another_first_boot(enrolled, monkeypatch):
    f = n3b2_fixture(enrolled, monkeypatch)
    first = source_bootstrap(f)
    assert first.source_ready
    after_lost_ack = source_bootstrap(f, previous_plan=first.plan)
    assert not after_lost_ack.source_ready
    assert json.loads(after_lost_ack.to_json())["decision"] == "UNKNOWN_EFFECT"
    assert json.loads(after_lost_ack.to_json())["bootstrap"]["first_boot_eligible"] is False
    assert enrolled.storage.journal.read(f.grant).state is op.JournalState.EMPTY


@pytest.mark.parametrize("boundary", ["unenrolled", "service_session0", "unresolved", "invalid_pins"])
def test_n3b2_no_runner_or_partial_factory_desktop_fallback(enrolled, monkeypatch, boundary):
    f = n3b2_fixture(enrolled, monkeypatch)
    pins = f.pins
    if boundary == "unenrolled": f.runtime = rt.WindowsPrivateRuntime()
    elif boundary == "service_session0": f.runtime._broker = object()
    elif boundary == "unresolved": f.runtime._unresolved = True
    elif boundary == "invalid_pins": pins = SimpleNamespace(**asdict(f.pins))
    result = source_bootstrap(f, pins=pins)
    assert not result.source_ready and result.plan is None
    assert f.reads == f.observations == []
    if boundary == "unresolved":
        assert f.runtime._run_authenticated(START, f.proof).decision is op.Decision.UNKNOWN_EFFECT
    assert f.runtime.run(START, f.proof).effect is op.EffectAttempt.NOT_ATTEMPTED
