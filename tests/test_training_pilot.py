from contextlib import closing
from dataclasses import replace
import sqlite3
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


def test_authorized_resume_uses_exact_final_grade_and_only_one_reservation(tmp_path):
    db, sent, pilot = setup_pilot(tmp_path)
    db.set_paused(False)
    assert pilot.start() is Step.AWAITING_GRADE
    grade = final(sent[0])
    assert pilot.resume_after_verified_grade(grade) is Step.NOT_ADMITTED
    db.set_paused(True)
    assert pilot.accept_verified_grade(grade) is Step.GRADE_ACCEPTED
    assert pilot.resume_after_verified_grade(grade) is Step.NOT_ADMITTED
    reopened = TrainingLedger(db.database)
    restored = TrainingPilot(reopened, pilot_id="p1", rounds=ROUNDS, send=sent.append)
    reopened.set_paused(False)
    assert restored.start() is Step.NOT_ADMITTED
    assert restored.accept_verified_grade(grade) is Step.GRADE_REJECTED
    assert restored.resume_after_verified_grade(replace(grade, receipt_id="other")) is Step.NOT_ADMITTED
    assert restored.resume_after_verified_grade(replace(grade, candidate=99)) is Step.NOT_ADMITTED
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: restored.resume_after_verified_grade(grade), range(8)))
    assert results.count(Step.AWAITING_GRADE) == 1
    assert results.count(Step.NOT_ADMITTED) == 7
    assert [req.case_ref for req in sent] == ["case-a", "case-b"]
    second = final(sent[1], "g2")
    assert restored.accept_verified_grade(second) is Step.GRADE_ACCEPTED
    assert restored.resume_after_verified_grade(second) is Step.NOT_ADMITTED


def test_critical_grade_and_ambiguous_successor_are_not_resumed(tmp_path):
    critical, sent, pilot = setup_pilot(tmp_path)
    critical.set_paused(False)
    assert pilot.start() is Step.AWAITING_GRADE
    grade = replace(final(sent[0]), critical_failure=True)
    assert pilot.accept_verified_grade(grade) is Step.GRADE_ACCEPTED
    assert pilot.resume_after_verified_grade(grade) is Step.NOT_ADMITTED
    assert pilot.resume_after_verified_grade(replace(grade, critical_failure=False)) is Step.NOT_ADMITTED
    assert len(sent) == 1

    ledger = TrainingLedger(tmp_path / "ambiguous.sqlite")
    ledger.set_paused(False)

    def send(request):
        sent.append(request)
        if request.case_ref == "case-b":
            raise TimeoutError

    pilot = TrainingPilot(ledger, pilot_id="p1", rounds=ROUNDS, send=send)
    assert pilot.start() is Step.AWAITING_GRADE
    ledger.set_paused(True)
    grade = final(sent[-1])
    assert pilot.accept_verified_grade(grade) is Step.GRADE_ACCEPTED
    ledger.set_paused(False)
    assert pilot.resume_after_verified_grade(grade) is Step.UNKNOWN_EFFECT
    restored = TrainingPilot(TrainingLedger(ledger.database), pilot_id="p1", rounds=ROUNDS, send=send)
    assert restored.resume_after_verified_grade(grade) is Step.NOT_ADMITTED
    assert [request.case_ref for request in sent] == ["case-a", "case-a", "case-b"]


def test_native_binding_precedes_both_sends_and_cannot_be_replayed(tmp_path):
    path = tmp_path / "training.sqlite"
    ledger = TrainingLedger(path)
    sent = []
    first, second, document = "a" * 64, "b" * 64, "e" * 64
    user, prior = "Sentinel_new", "Sentinel_prior"

    def send(request):
        # Read through a fresh, read-only connection: the reservation already
        # survived the transaction before the browser transport may be called.
        sent.append((request, TrainingLedger(path).native_manifest(request.round_id)))
        if request.case_ref == "case-a":
            key = {"round_id": request.round_id, "manifest_sha256": first}
            assert ledger.fence_native_open(**key)
            assert ledger.fence_native_stage(**key, document=document, prior_refs=(prior,))
            assert ledger.fence_native_click(**key, document=document)
            assert ledger.record_native_user(**key, document=document, user_ref=user)
        raise TimeoutError

    pilot = TrainingPilot(ledger, pilot_id="p1", rounds=ROUNDS, send=send)
    assert ledger.native_manifest("missing") is None
    assert not path.exists()
    assert pilot.start(native_manifest_sha256=first) is Step.NOT_ADMITTED
    ledger.set_paused(False)
    with pytest.raises(ValueError, match="invalid native training manifest"):
        pilot.start(native_manifest_sha256="invalid")
    assert ledger.active() is None
    assert pilot.start(native_manifest_sha256=first) is Step.UNKNOWN_EFFECT
    assert sent[0][1] == first
    reopened = TrainingLedger(path)
    restored = TrainingPilot(reopened, pilot_id="p1", rounds=ROUNDS, send=send)
    for manifest in (None, first, second):
        assert restored.start(native_manifest_sha256=manifest) is Step.NOT_ADMITTED
    grade = final(sent[0][0])
    assert restored.accept_verified_grade(grade) is Step.GRADE_REJECTED
    assert restored.accept_verified_grade(grade, defer_successor=True, native_manifest_sha256=second) is Step.GRADE_REJECTED
    assert restored.accept_verified_grade(grade, defer_successor=True, native_manifest_sha256=first) is Step.GRADE_ACCEPTED
    assert reopened.active() is None
    assert restored.resume_after_verified_grade(grade) is Step.NOT_ADMITTED
    assert restored.resume_after_verified_grade(grade, native_manifest_sha256=first) is Step.NOT_ADMITTED
    reopened.set_paused(True)
    assert restored.resume_after_verified_grade(grade, native_manifest_sha256=second) is Step.NOT_ADMITTED
    reopened.set_paused(False)
    assert restored.resume_after_verified_grade(grade, native_manifest_sha256=second) is Step.NOT_ADMITTED
    origin = {"original_manifest_sha256": first, "native_origin": (document, user)}
    assert restored.resume_after_verified_grade(
        grade, native_manifest_sha256=second, **(origin | {"native_origin": (document, prior)})
    ) is Step.NOT_ADMITTED
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(
            lambda _: restored.resume_after_verified_grade(
                grade, native_manifest_sha256=second, **origin,
            ),
            range(8),
        ))
    assert results.count(Step.UNKNOWN_EFFECT) == 1
    assert results.count(Step.NOT_ADMITTED) == 7
    assert sent[1][1] == second
    assert restored.resume_after_verified_grade(grade, native_manifest_sha256="c" * 64) is Step.NOT_ADMITTED
    assert [manifest for _, manifest in sent] == [first, second]


def test_native_binding_failure_rolls_back_admission_before_transport(tmp_path):
    ledger, sent, pilot = setup_pilot(tmp_path)
    ledger.set_paused(False)
    with closing(sqlite3.connect(ledger.database)) as db, db:
        db.execute("""
            CREATE TRIGGER reject_native_binding BEFORE INSERT ON training_native_attempt
            BEGIN SELECT RAISE(ABORT, 'synthetic native binding error'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="synthetic native binding error"):
        pilot.start(native_manifest_sha256="a" * 64)
    assert ledger.active() is None and not sent
    with closing(sqlite3.connect(ledger.database)) as db, db:
        db.execute("DROP TRIGGER reject_native_binding")
    assert pilot.start(native_manifest_sha256="a" * 64) is Step.AWAITING_GRADE
    assert ledger.native_manifest(sent[0].round_id) == "a" * 64
