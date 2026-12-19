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
