from concurrent.futures import ThreadPoolExecutor
import pytest

from ai_commerce.learning.training_v2 import TrainingLedger


def reserve(ledger, number, variant="creative"):
    return ledger.reserve(round_id=str(number), variant=variant, rubric="r1")


def grade(ledger, number, *, improved=False, rubric="r1", grade_id=None,
          successor=None):
    return ledger.accept_grade(
        round_id=str(number), rubric=rubric, grade_id=grade_id or f"g{number}",
        improved=improved, successor=successor,
    )


def test_default_pause_and_reopen(tmp_path):
    path = tmp_path / "private.sqlite"
    first = TrainingLedger(path)
    assert not reserve(first, 1)
    first.set_paused(False)
    assert reserve(first, 1)
    resumed = TrainingLedger(path)
    assert resumed.active() == "1"
    assert not reserve(resumed, 1)
    assert not reserve(resumed, 2)
    assert grade(resumed, 1, improved=True, successor=("2", "creative", "r1")) == (True, "2")
    assert TrainingLedger(path).active() == "2"
    assert grade(resumed, 1, improved=True, successor=("3", "creative", "r1")) == (False, None)
    assert not reserve(resumed, 3)


def test_exact_grade_and_pause(tmp_path):
    ledger = TrainingLedger(tmp_path / "private.sqlite")
    ledger.set_paused(False)
    assert reserve(ledger, 1)
    assert grade(ledger, 2, successor=("3", "creative", "r1")) == (False, None)
    assert grade(ledger, 1, rubric="other", successor=("3", "creative", "r1")) == (False, None)
    ledger.set_paused(True)
    assert grade(ledger, 1, successor=("2", "creative", "r1")) == (True, None)
    assert ledger.active() is None
    ledger.set_paused(False)
    assert not reserve(ledger, 2)
    assert ledger.resume_after(grade_id="other", successor=("2", "creative", "r1")) is None
    assert ledger.resume_after(grade_id="g1", successor=("2", "creative", "r1")) == "2"
    assert ledger.resume_after(grade_id="g1", successor=("3", "creative", "r1")) is None


def test_two_no_gain_stops_only_variant(tmp_path):
    ledger = TrainingLedger(tmp_path / "private.sqlite")
    ledger.set_paused(False)
    assert reserve(ledger, 1)
    assert grade(ledger, 1, successor=("2", "creative", "r1")) == (True, "2")
    assert grade(ledger, 2, successor=("3", "creative", "r1")) == (True, None)
    assert ledger.active() is None
    assert ledger.resume_after(grade_id="g2", successor=("3", "creative", "r1")) is None
    assert ledger.resume_after(grade_id="g2", successor=("3", "other", "r1")) == "3"


def test_concurrent_admission_one_winner(tmp_path):
    ledger = TrainingLedger(tmp_path / "private.sqlite")
    ledger.set_paused(False)
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(lambda n: reserve(ledger, n), range(10))) == 1


def test_concurrent_duplicate_grade_one_successor(tmp_path):
    ledger = TrainingLedger(tmp_path / "private.sqlite")
    ledger.set_paused(False)
    assert reserve(ledger, 1)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(
            lambda n: grade(ledger, 1, successor=(str(n), "creative", "r1")),
            range(2, 8),
        ))
    winners = [reservation for accepted, reservation in results if accepted]
    assert winners == [ledger.active()]
    assert winners[0] is not None
    assert results.count((False, None)) == 5


def test_reject_free_text_and_non_boolean_grade(tmp_path):
    ledger = TrainingLedger(tmp_path / "private.sqlite")
    with pytest.raises(ValueError):
        reserve(ledger, "prompt text")
    with pytest.raises(ValueError):
        grade(ledger, 1, improved="yes")


def test_native_custody_uses_one_fence_and_all_prior_refs(tmp_path):
    ledger = TrainingLedger(tmp_path / "trial.sqlite")
    key = {"round_id": "1", "manifest_sha256": "a" * 64}
    document = "d" * 64
    old = ("Sentinel_prior_one", "Sentinel_prior_two")
    ledger.set_paused(False)
    assert ledger.reserve(round_id="1", variant="creative", rubric="r1", native_manifest_sha256="a" * 64)
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(lambda _: ledger.fence_native_open(**key), range(8))) == 1
    assert not ledger.fence_native_click(**key, document=document)
    assert ledger.fence_native_stage(**key, document=document, prior_refs=old)
    ledger.set_paused(True)
    assert not ledger.fence_native_click(**key, document=document)
    ledger.set_paused(False)
    assert not ledger.fence_native_click(**key, document="e" * 64)
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(lambda _: ledger.fence_native_click(**key, document=document), range(8))) == 1
    assert not ledger.record_native_user(**key, document=document, user_ref=old[1])
    assert not ledger.record_native_user(**key, document="e" * 64, user_ref="Sentinel_new")
    ledger.set_paused(True)
    assert ledger.record_native_user(**key, document=document, user_ref="Sentinel_new")
    assert not ledger.record_native_user(**key, document=document, user_ref="Sentinel_another")
    snapshot = TrainingLedger(ledger.database).native_custody("1")
    assert (snapshot.document, snapshot.prior_refs, snapshot.user_ref, snapshot.fence) == (
        document, old, "Sentinel_new", 3,
    )


def test_native_legacy_migration_does_not_invent_custody(tmp_path):
    import sqlite3
    from contextlib import closing

    ledger = TrainingLedger(tmp_path / "old.sqlite")
    with closing(sqlite3.connect(ledger.database)) as db, db:
        db.execute("CREATE TABLE training_native_attempt(round_id TEXT PRIMARY KEY, manifest_sha256 TEXT NOT NULL UNIQUE)")
        db.execute("INSERT INTO training_native_attempt VALUES (?, ?)", ("1", "a" * 64))
    assert ledger.native_manifest("1") == "a" * 64 and ledger.native_custody("1") is None
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: ledger.set_paused(False), range(8)))
    snapshot = ledger.native_custody("1")
    assert snapshot.manifest_sha256 == "a" * 64
    assert (snapshot.document, snapshot.user_ref, snapshot.fence) == (None, None, 0)
    assert not ledger.fence_native_open(round_id="1", manifest_sha256="a" * 64)
