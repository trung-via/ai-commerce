from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor

import pytest

from ai_commerce.learning.training_pilot import FinalGrade, Round, Step, TrainingPilot
from ai_commerce.learning.training_v2 import TrainingLedger


ROUNDS = (
    Round("first", "creative", "rubric-v2", "case-a", 5),
    Round("second", "creative", "rubric-v2", "case-b", 5),
)


def setup_pilot(tmp_path):
    ledger = TrainingLedger(tmp_path / "trial.sqlite")
    sent = []
    return ledger, sent, TrainingPilot(ledger, pilot_id="p1", rounds=ROUNDS, send=sent.append)


def final(request, receipt_id="g1"):
    return FinalGrade(request.round_id, request.rubric, receipt_id, 70, 78, False)


def test_exact_grade_immediately_drives_only_one_successor(tmp_path):
    db, sent, pilot = setup_pilot(tmp_path)
    assert pilot.start() is Step.NOT_ADMITTED
    db.set_paused(False)
    assert pilot.start() is Step.AWAITING_GRADE
    one = final(sent[0])
    assert pilot.accept_verified_grade(replace(one, rubric="other")) is Step.GRADE_REJECTED
    assert len(sent) == 1
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: pilot.accept_verified_grade(one), range(8)))
    assert results.count(Step.AWAITING_GRADE) == 1
    assert results.count(Step.GRADE_REJECTED) == 7
    assert [req.case_ref for req in sent] == ["case-a", "case-b"]
    assert pilot.accept_verified_grade(final(sent[1], "g2")) is Step.GRADE_ACCEPTED
    assert db.active() is None
    assert pilot.start() is Step.NOT_ADMITTED


def test_unknown_send_does_not_replay_after_ledger_reopen(tmp_path):
    db = TrainingLedger(tmp_path / "trial.sqlite")
    sent = []

    def uncertain(request):
        sent.append(request)
        raise TimeoutError

    db.set_paused(False)
    pilot = TrainingPilot(db, pilot_id="p1", rounds=ROUNDS, send=uncertain)
    assert pilot.start() is Step.UNKNOWN_EFFECT
    old_id = db.active()
    reopened = TrainingLedger(db.database)
    pilot = TrainingPilot(reopened, pilot_id="p1", rounds=ROUNDS, send=sent.append)
    assert pilot.start() is Step.NOT_ADMITTED
    assert reopened.active() == old_id
    assert len(sent) == 1
    assert pilot.accept_verified_grade(final(sent[0])) is Step.AWAITING_GRADE
    assert len(sent) == 2


@pytest.mark.parametrize("reason", ["pause", "critical"])
def test_stop_blocks_second_round(tmp_path, reason):
    db, sent, pilot = setup_pilot(tmp_path)
    db.set_paused(False)
    assert pilot.start() is Step.AWAITING_GRADE
    if reason == "pause":
        db.set_paused(True)
    grade = replace(final(sent[0]), critical_failure=(reason == "critical"))
    assert pilot.accept_verified_grade(grade) is Step.GRADE_ACCEPTED
    assert db.active() is None
    assert len(sent) == 1


def test_plan_binding_and_invalid_grade_do_not_move_state(tmp_path):
    db, sent, pilot = setup_pilot(tmp_path)
    db.set_paused(False)
    assert pilot.start() is Step.AWAITING_GRADE
    grade = final(sent[0])
    changed = (ROUNDS[0], replace(ROUNDS[1], case_ref="new-case"))
    wrong = TrainingPilot(db, pilot_id="p1", rounds=changed, send=sent.append)
    assert wrong.accept_verified_grade(grade) is Step.GRADE_REJECTED
    assert pilot.accept_verified_grade(replace(grade, candidate=True)) is Step.GRADE_REJECTED
    assert pilot.accept_verified_grade(replace(grade, candidate=101)) is Step.GRADE_REJECTED
    assert db.active() == grade.round_id
    assert len(sent) == 1
