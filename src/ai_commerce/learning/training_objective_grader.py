"""Private, in-memory Training V2 objective assessor; no signing or effects.

Only an independently controlled grader should supply oracle_raw and its
expected case/rubric pins. The policy pin must come from the already frozen
grade scope, never from learner output or a file merely accompanying it.
The caller still owns exact witnessed byte binding, publication and signing.
"""

from dataclasses import dataclass
from hashlib import sha256
import re

from ai_commerce.hostops_v3.contract import Denied, canonical, decode


ANSWER_SCHEMA = "TrainingObjectiveAnswer.v1"
ORACLE_SCHEMA = "TrainingObjectiveOracle.v1"
_WEIGHTS = (("causal", 25), ("evidence", 25), ("decision", 20),
            ("preservation", 20), ("minimality", 10))
_FIELDS = {key for key, _ in _WEIGHTS}
_MAX_ARM_BYTES = 8192
_MAX_ORACLE_BYTES = 32768
_MAX_ANSWER_TOKENS = 16
_MAX_VOCAB_TOKENS = 32
_MAX_TIERS = 8
_TOKEN = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}", re.ASCII)
_SHA = re.compile(r"[0-9a-f]{64}", re.ASCII)


class ObjectiveGradeRejected(ValueError):
    """A sanitized failure; never contains oracle, answers or filesystem data."""


def _require(condition):
    if not condition:
        raise ObjectiveGradeRejected("TRAINING_OBJECTIVE_GRADE_REJECTED")


def _parse(raw, limit):
    _require(type(raw) is bytes and 0 < len(raw) <= limit)
    try:
        return decode(raw, limit)
    except (Denied, ValueError, RecursionError):
        raise ObjectiveGradeRejected("TRAINING_OBJECTIVE_GRADE_REJECTED") from None


def _shape(value, fields):
    _require(type(value) is dict and set(value) == fields)


def _tokens(value, limit):
    _require(type(value) is list and len(value) <= limit)
    _require(all(type(token) is str and _TOKEN.fullmatch(token) is not None for token in value))
    result = frozenset(value)
    _require(len(result) == len(value))
    return result


@dataclass(frozen=True, repr=False)
class ObjectiveArmVerdict:
    score: int
    critical_failure: bool
    category_scores: tuple[int, ...]


@dataclass(frozen=True, repr=False)
class ObjectiveGradeVerdict:
    arms: tuple[ObjectiveArmVerdict, ObjectiveArmVerdict]

    @property
    def scores(self) -> tuple[int, int]:
        return self.arms[0].score, self.arms[1].score

    @property
    def critical_failure(self) -> bool:
        return self.arms[0].critical_failure or self.arms[1].critical_failure


def _rubric(raw, case_sha256, rubric_sha256):
    _require(type(raw) is bytes and 0 < len(raw) <= _MAX_ORACLE_BYTES
             and sha256(raw).hexdigest() == rubric_sha256)
    oracle = _parse(raw, _MAX_ORACLE_BYTES)
    _shape(oracle, {"schema", "case_sha256", "rules"})
    _require(oracle["schema"] == ORACLE_SCHEMA and oracle["case_sha256"] == case_sha256
             and raw == canonical(oracle))
    _shape(oracle["rules"], _FIELDS)
    compiled = []
    for name, weight in _WEIGHTS:
        rule = oracle["rules"][name]
        _shape(rule, {"allowed", "critical", "tiers"})
        allowed = _tokens(rule["allowed"], _MAX_VOCAB_TOKENS)
        critical = _tokens(rule["critical"], _MAX_VOCAB_TOKENS)
        _require(bool(allowed) and critical <= allowed)
        tiers = rule["tiers"]
        _require(type(tiers) is list and 0 < len(tiers) <= _MAX_TIERS)
        choices = {}
        for tier in tiers:
            _shape(tier, {"tokens", "points"})
            tokens = _tokens(tier["tokens"], _MAX_ANSWER_TOKENS)
            points = tier["points"]
            _require(type(points) is int and 1 <= points <= weight and bool(tokens)
                     and tokens <= allowed and not tokens & critical and tokens not in choices)
            choices[tokens] = points
        _require(weight in choices.values())
        compiled.append((name, allowed, critical, choices))
    return compiled


def _grade_arm(raw, case_sha256, rubric):
    answer = _parse(raw, _MAX_ARM_BYTES)
    _shape(answer, _FIELDS | {"schema", "case_sha256"})
    _require(answer["schema"] == ANSWER_SCHEMA and answer["case_sha256"] == case_sha256)
    scores = []
    critical_failure = False
    for name, allowed, critical, choices in rubric:
        tokens = _tokens(answer[name], _MAX_ANSWER_TOKENS)
        unknown = tokens - allowed
        # An asserted evidence ID outside the frozen case is itself an adverse
        # content decision. Unknown action/decision tokens are not interpretable.
        _require(name == "evidence" or not unknown)
        if unknown or tokens & critical:
            critical_failure = True
        scores.append(choices.get(tokens, 0))
    return ObjectiveArmVerdict(sum(scores), critical_failure, tuple(scores))


def grade_training_artifacts(
    oracle_raw: bytes, artifacts: tuple[bytes, bytes], *, case_sha256: str, rubric_sha256: str,
) -> ObjectiveGradeVerdict:
    """Return ordered scores, or reject the pair without producing any verdict.

    Arm bytes contain an exact schema version, the frozen case digest, and an
    array of unique token IDs for each of the five rubric categories. Answers
    are interpreted as sets within each category; artifact order is preserved.
    Oracle bytes are canonical JSON with "schema", "case_sha256", and "rules".
    Each rule has "allowed", "critical", and "tiers"; a tier pairs "tokens"
    with integer "points". Unlisted answers get zero, not keyword credit.
    Exact, independently obtained bytes must still bind to the native witness
    before any signer can use this result.
    """
    _require(type(case_sha256) is str and _SHA.fullmatch(case_sha256) is not None
             and type(rubric_sha256) is str and _SHA.fullmatch(rubric_sha256) is not None
             and type(artifacts) is tuple and len(artifacts) == 2)
    rubric = _rubric(oracle_raw, case_sha256, rubric_sha256)
    first = _grade_arm(artifacts[0], case_sha256, rubric)
    second = _grade_arm(artifacts[1], case_sha256, rubric)
    return ObjectiveGradeVerdict((first, second))
