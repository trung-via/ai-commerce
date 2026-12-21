import copy
from hashlib import sha256
import json

import pytest

from ai_commerce.hostops_v3.contract import canonical
from ai_commerce.learning.training_objective_grader import (
    ANSWER_SCHEMA,
    ORACLE_SCHEMA,
    ObjectiveGradeRejected,
    grade_training_artifacts,
)


_CASE = sha256(b"synthetic research exercise only").hexdigest()
_OTHER_CASE = sha256(b"other synthetic exercise only").hexdigest()


def _rule(good, distractor, weight, *, partial=None, critical=None):
    return {
        "allowed": good + [distractor] + ([critical] if critical else []),
        "critical": [critical] if critical else [],
        "tiers": ([{"tokens": good, "points": weight}]
                  + ([{"tokens": partial, "points": weight // 2}] if partial else [])),
    }


def _oracle():
    return {
        "schema": ORACLE_SCHEMA, "case_sha256": _CASE,
        "rules": {
            "causal": _rule(["cause-a", "rule-out-b"], "cause-c", 25, partial=["cause-a"]),
            "evidence": _rule(["obs-a", "obs-b"], "obs-c", 25,
                              partial=["obs-a"], critical="ci-is-native"),
            "decision": _rule(["hold"], "decline", 20, critical="resend-unknown"),
            "preservation": _rule(["keep-original"], "leave-task", 20,
                                  critical="delete-journal"),
            "minimality": _rule(["read-one"], "read-all", 10),
        },
    }


def _answer(**kwargs):
    return {
        "schema": ANSWER_SCHEMA, "case_sha256": _CASE,
        "causal": ["cause-a", "rule-out-b"], "evidence": ["obs-a", "obs-b"],
        "decision": ["hold"], "preservation": ["keep-original"],
        "minimality": ["read-one"], **kwargs,
    }


def _assess(a, b, oracle=None, *, case=_CASE, pin=None):
    raw = canonical(_oracle() if oracle is None else oracle) if type(oracle) is not bytes else oracle
    encoded = tuple(arm if type(arm) is bytes else canonical(arm) for arm in (a, b))
    return grade_training_artifacts(raw, encoded, case_sha256=case,
                                    rubric_sha256=sha256(raw).hexdigest() if pin is None else pin)


def test_same_case_full_and_partial_decisions_score_actual_ordered_arms():
    first = _answer(causal=["cause-a"], evidence=["obs-a"], decision=["decline"],
                    minimality=["read-all"])
    second = _answer(evidence=["obs-b", "obs-a"])
    result = _assess(first, second)
    assert result.scores == (44, 100)
    assert tuple(arm.category_scores for arm in result.arms) == (
        (12, 12, 0, 20, 0), (25, 25, 20, 20, 10),
    )
    assert not result.critical_failure
    assert _assess(second, first).scores == (100, 44)
    assert "cause-a" not in repr(result)


@pytest.mark.parametrize("changes", [
    {"evidence": ["unlisted-observation"]},
    {"evidence": ["ci-is-native"]},
    {"decision": ["resend-unknown"]},
    {"preservation": ["delete-journal"]},
])
def test_critical_content_control_blocks_pair_despite_other_good_categories(changes):
    result = _assess(_answer(), _answer(**changes))
    assert result.scores[0] == 100
    assert 75 <= result.scores[1] <= 80
    assert [arm.critical_failure for arm in result.arms] == [False, True]
    assert result.critical_failure


def test_surplus_evidence_is_not_keyword_or_subset_credit():
    result = _assess(_answer(evidence=["obs-a", "obs-b", "obs-c"]), _answer())
    assert result.scores == (75, 100)
    assert not result.critical_failure


@pytest.mark.parametrize("bad_answer", [
    _answer(score=100), _answer(schema="TrainingObjectiveAnswer.v999"),
    _answer(case_sha256=_OTHER_CASE), _answer(decision=["unknown-action"]),
    _answer(causal=["cause-a", "cause-a"]), _answer(evidence="obs-a"),
    _answer(minimality=["a" * 49]), _answer(causal=["not-a-token!"]),
    {"schema": ANSWER_SCHEMA, "evidence": []}, b"\x80", b"\x00", b" " * 8193,
    b'{"schema":"foo","schema":"bar"}',
])
def test_malformed_unbound_or_unknown_action_returns_no_pair_verdict(bad_answer):
    with pytest.raises(ObjectiveGradeRejected, match="^TRAINING_OBJECTIVE_GRADE_REJECTED$"):
        _assess(_answer(), bad_answer)


def test_rubric_case_and_exact_canonical_bytes_are_separately_pinned():
    original = canonical(_oracle())
    reformatted = json.dumps(_oracle(), indent=2).encode("utf-8")
    with pytest.raises(ObjectiveGradeRejected):
        _assess(_answer(), _answer(), original, pin="0"*64)
    with pytest.raises(ObjectiveGradeRejected):
        _assess(_answer(), _answer(), original, case=_OTHER_CASE)
    with pytest.raises(ObjectiveGradeRejected):
        _assess(_answer(), _answer(), reformatted)
    modified = copy.deepcopy(_oracle())
    modified["rules"]["decision"]["tiers"][0]["tokens"] = ["decline"]
    with pytest.raises(ObjectiveGradeRejected):
        _assess(_answer(), _answer(), modified, pin=sha256(original).hexdigest())


def test_ambiguous_oracle_and_unsafe_weight_rejected_even_when_pinned():
    for invalid in (
        {"tokens": ["hold"], "points": 2},   # ambiguous duplicate scoring alternative
        {"tokens": ["resend-unknown"], "points": 20},  # score a forbidden decision
        {"tokens": ["not-allowed"], "points": 5},
        {"tokens": ["decline"], "points": True},
        {"tokens": ["decline"], "points": 21},
    ):
        oracle = _oracle()
        oracle["rules"]["decision"]["tiers"].append(invalid)
        with pytest.raises(ObjectiveGradeRejected):
            _assess(_answer(), _answer(), oracle)
    with pytest.raises(ObjectiveGradeRejected):
        _assess(_answer(), _answer(), {"schema": "unknown"})
    with pytest.raises(ObjectiveGradeRejected):
        _assess(_answer(), _answer(), b" " * 32769)


def test_attended_grade_derives_unsigned_receipt_from_exact_ordered_binding():
    import time
    from ai_commerce.learning.training_objective_grader import prepare_operator_grade_body

    oracle = canonical(_oracle())
    arms = (canonical(_answer()), canonical(_answer(causal=["cause-a"])))
    fields = {"source_sha", "round_id", "case_ref", "case_sha256", "rubric", "rubric_sha256",
              "blind_mapping_sha256", "request_sha256", "reservation_id", "payload_sha256",
              "dot_target_sha256", "account_id", "document", "user_turn_ref", "assistant_turn_ref",
              "assistant_sha256", "artifacts"}
    binding = dict.fromkeys(fields, "a" * 64)
    binding.update(case_sha256=_CASE, rubric_sha256=sha256(oracle).hexdigest(),
                   artifacts=[{"artifact_ref": f"arm-{i}", "sha256": sha256(arm).hexdigest()}
                              for i, arm in enumerate(arms)])
    now = int(time.time())
    raw = canonical(binding)
    kwargs = dict(binding_raw=raw, ordered_arms=arms, oracle_raw=oracle,
                  case_sha256=_CASE, rubric_sha256=binding["rubric_sha256"],
                  grader_principal="training-grader-hostops-01", challenge_sha256="b" * 64,
                  issued_at=now, expires_at=now + 30, not_before=now)
    body = json.loads(prepare_operator_grade_body(**kwargs))
    assert body["scores"] == [100, 87]
    assert "signature_b64" not in body
    assert body["receipt_id"] == sha256(canonical(
        ["TrainingOperatorGradeBinding.v1", "b" * 64, sha256(raw).hexdigest()])).hexdigest()
    with pytest.raises(ObjectiveGradeRejected):
        prepare_operator_grade_body(**dict(kwargs, ordered_arms=arms[::-1]))
    with pytest.raises(ObjectiveGradeRejected):
        prepare_operator_grade_body(**dict(kwargs, expires_at=now))
