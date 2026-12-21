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


def _publication_round(tmp_path, *, opt_in=True, witnessed=True):
    import sqlite3
    from contextlib import closing
    from ai_commerce.learning.training_owner_local import _record_start

    path = tmp_path / "publication.sqlite"
    grant = "a" * 64
    ledger = TrainingLedger(path, owner_start_grant_sha256=grant)
    ledger.set_paused(False)
    with closing(sqlite3.connect(path)) as db, db:
        _record_start(db, grant)
    scope = dict(round_id="round-1", manifest_sha256="b" * 64)
    assert ledger.reserve(
        round_id=scope["round_id"], variant="creative", rubric="r1",
        native_manifest_sha256=scope["manifest_sha256"], prepare_grade_publication=opt_in,
    )
    assert ledger.fence_native_open(**scope)
    assert ledger.fence_native_stage(**scope, document="c" * 64, prior_refs=("prior",))
    scope["document"] = "c" * 64
    assert ledger.fence_native_click(**scope)
    if witnessed:
        assert ledger.record_native_user(**scope, user_ref="new")
    return ledger, grant, dict(**scope, user_ref="new", original_witness_sha256="d" * 64,
                               signed_receipt_sha256="e" * 64)


def test_first_grade_publication_is_exact_and_permanently_consumed(tmp_path):
    import json
    from hashlib import sha256
    ledger, grant, scope = _publication_round(tmp_path)
    assert ledger.grade_publication_commitment(scope["round_id"]) is None
    for key, wrong in (("round_id", "round-2"), ("manifest_sha256", "1" * 64),
                       ("document", "2" * 64), ("user_ref", "other")):
        assert not ledger.fence_first_grade_publication(**(scope | {key: wrong}))
    assert not TrainingLedger(ledger.database, owner_start_grant_sha256="f" * 64
                              ).fence_first_grade_publication(**scope)
    assert ledger.fence_first_grade_publication(**scope)
    # Synthetic process death/partial/unknown: no success completion is written.
    reopened = TrainingLedger(ledger.database, owner_start_grant_sha256=grant)
    commitment = sha256(json.dumps(("TrainingFirstGradePublication.v1", grant, *scope.values()),
                                   separators=(",", ":")).encode()).hexdigest()
    assert reopened.grade_publication_commitment(scope["round_id"]) == commitment
    assert not reopened.fence_first_grade_publication(**scope)
    for key in ("signed_receipt_sha256", "original_witness_sha256"):
        assert not reopened.fence_first_grade_publication(**(scope | {key: "0" * 64}))
    assert reopened.grade_publication_commitment(scope["round_id"]) == commitment


@pytest.mark.parametrize("opt_in,witnessed", [(False, True), (True, False)])
def test_grade_publication_legacy_or_no_user_never_vends_claim(tmp_path, opt_in, witnessed):
    ledger, _, scope = _publication_round(tmp_path, opt_in=opt_in, witnessed=witnessed)
    assert not ledger.fence_first_grade_publication(**scope)
    assert ledger.grade_publication_commitment(scope["round_id"]) is None


def test_first_grade_publication_at_most_one_winner_under_sqlite_contention(tmp_path):
    import json
    import sqlite3
    from hashlib import sha256
    from threading import Barrier
    ledger, grant, scope = _publication_round(tmp_path)
    contenders = Barrier(8)

    def claim(_):
        clone = TrainingLedger(ledger.database, owner_start_grant_sha256=grant)
        contenders.wait(timeout=10)
        try:
            return clone.fence_first_grade_publication(**scope)
        except sqlite3.OperationalError as exc:
            assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
            return None  # Busy is not a lost claim and cannot justify a retry.

    with ThreadPoolExecutor(8) as pool:
        outcomes = list(pool.map(claim, range(8)))
    winners = outcomes.count(True)
    assert winners <= 1
    commitment = ledger.grade_publication_commitment(scope["round_id"])
    if winners:
        expected = sha256(json.dumps(("TrainingFirstGradePublication.v1", grant, *scope.values()),
                                       separators=(",", ":")).encode()).hexdigest()
        assert commitment == expected
    else:
        assert commitment is None
        # With timeout=0 even COMMIT may be busy. Reject rejections without
        # either a committed winner or a real SQLite lock error in every caller.
        assert all(outcome is None for outcome in outcomes)


@pytest.mark.parametrize("lock", ["writer", "reader"])
def test_first_grade_publication_busy_cannot_vend_or_leave_claim(tmp_path, lock):
    import sqlite3
    from contextlib import closing
    ledger, _, scope = _publication_round(tmp_path)
    with closing(sqlite3.connect(ledger.database, isolation_level=None, timeout=0)) as blocker:
        assert blocker.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        if lock == "writer":
            blocker.execute("BEGIN IMMEDIATE")
        else:
            blocker.execute("BEGIN")
            assert blocker.execute("SELECT round_id FROM training_round").fetchone() == (scope["round_id"],)
        # A reserved writer blocks BEGIN IMMEDIATE. A shared reader allows
        # BEGIN and the UPDATE, but blocks the exclusive COMMIT lock.
        with pytest.raises(sqlite3.OperationalError) as busy:
            ledger.fence_first_grade_publication(**scope)
        assert busy.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        blocker.rollback()
    assert ledger.grade_publication_commitment(scope["round_id"]) is None


def test_grade_publication_readback_never_creates_and_claim_needs_existing_db(tmp_path):
    import sqlite3

    ledger = TrainingLedger(tmp_path / "missing.sqlite", owner_start_grant_sha256="a" * 64)
    assert ledger.grade_publication_commitment("round-1") is None
    with pytest.raises(sqlite3.OperationalError):
        ledger.fence_first_grade_publication(
            round_id="round-1", manifest_sha256="b" * 64, document="c" * 64, user_ref="new",
            original_witness_sha256="d" * 64, signed_receipt_sha256="e" * 64,
        )
    assert not ledger.database.exists()



def test_first_grade_publication_cannot_transfer_to_replacement_start(tmp_path):
    import sqlite3
    from contextlib import closing
    from ai_commerce.learning.training_owner_local import _record_start

    ledger, _, scope = _publication_round(tmp_path)
    replacement = "f" * 64
    ledger.set_paused(True)
    assert not ledger.fence_first_grade_publication(**scope)
    ledger.set_paused(False)
    assert not ledger.fence_first_grade_publication(**scope)  # Pause invalidated Start.
    with closing(sqlite3.connect(ledger.database)) as db, db:
        _record_start(db, replacement)
    other = TrainingLedger(ledger.database, owner_start_grant_sha256=replacement)
    assert not other.fence_first_grade_publication(**scope)
    assert other.grade_publication_commitment(scope["round_id"]) is None
