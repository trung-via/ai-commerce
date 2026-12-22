"""Bounded receipt-driven Training V2 consumer; no transport or native grants.

The registered caller supplies only final receipts already authenticated by
its transport, and owns the real send. This module is not a public ingress.
"""
from dataclasses import dataclass
from enum import Enum
import hashlib
import json
from typing import Protocol

from .training_v2 import TrainingLedger, _check_refs


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()


@dataclass(frozen=True)
class Round:
    label: str
    variant: str
    rubric: str
    case_ref: str
    min_gain: int

    def __post_init__(self):
        _check_refs(self.label, self.variant, self.rubric, self.case_ref)
        if type(self.min_gain) is not int or not 1 <= self.min_gain <= 100:
            raise ValueError("invalid training improvement floor")


@dataclass(frozen=True)
class Request:
    round_id: str
    case_ref: str
    variant: str
    rubric: str


@dataclass(frozen=True)
class FinalGrade:
    """Transport readback with independent final scoring and exact request ID."""
    round_id: str
    rubric: str
    receipt_id: str
    baseline: int
    candidate: int
    critical_failure: bool


class Sender(Protocol):
    def __call__(self, request: Request, /) -> None: ...


class Step(Enum):
    NOT_ADMITTED = "NOT_ADMITTED"
    AWAITING_GRADE = "AWAITING_GRADE"
    UNKNOWN_EFFECT = "UNKNOWN_EFFECT"
    GRADE_REJECTED = "GRADE_REJECTED"
    GRADE_ACCEPTED = "GRADE_ACCEPTED"


def frozen_training_requests(pilot_id: str, rounds: tuple[Round, Round]) -> tuple[Request, Request]:
    """Pure existing V1 pilot identity, without a ledger or reservation."""
    _check_refs(pilot_id)
    if (type(rounds) is not tuple or len(rounds) != 2
            or any(type(item) is not Round for item in rounds)
            or rounds[0].label == rounds[1].label
            or rounds[0].case_ref == rounds[1].case_ref):
        raise ValueError("pilot requires two distinct frozen cases")
    scope = _digest([
        "TrainingPilot.v1", pilot_id,
        [[r.label, r.variant, r.rubric, r.case_ref, r.min_gain] for r in rounds],
    ])
    return tuple(Request(_digest([scope, r.label]), r.case_ref, r.variant, r.rubric) for r in rounds)


class TrainingPilot:
    """A frozen pilot of exactly two rounds, with one possible send each.

    This is deliberately not the native Supervisor or an ongoing scheduler.
    The same pinned plan must be restored on restart. Restoring or observing a
    reservation never sends. An ambiguous send stays reserved for reconciliation.
    """

    def __init__(
        self, ledger: TrainingLedger, *, pilot_id: str,
        rounds: tuple[Round, Round], send: Sender,
    ):
        self._requests = frozen_training_requests(pilot_id, rounds)
        self._ledger = ledger
        self._send = send
        self._rounds = rounds

    @property
    def first_request(self) -> Request:
        """Frozen first request, readable before the owner admits the pilot."""
        return self._requests[0]

    def native_manifest(self, round_id: str) -> str | None:
        """Read the durable admission witness without opening a send path."""
        if self.request_for_round(round_id) is None:
            return None
        return self._ledger.native_manifest(round_id)

    def start(self, *, native_manifest_sha256: str | None = None) -> Step:
        request = self.first_request
        if not self._ledger.reserve(
            round_id=request.round_id, variant=request.variant, rubric=request.rubric,
            native_manifest_sha256=native_manifest_sha256,
        ):
            return Step.NOT_ADMITTED
        return self._dispatch(request)

    def request_for_round(self, round_id: str) -> Request | None:
        """Read the frozen request identity without reserving or dispatching."""
        return next((request for request in self._requests if request.round_id == round_id), None)

    def accept_verified_grade(
        self, grade: FinalGrade, *, defer_successor: bool = False,
        native_manifest_sha256: str | None = None,
    ) -> Step:
        """Accept an authenticated grade; readback-only callers defer the successor."""
        if type(defer_successor) is not bool or (native_manifest_sha256 is not None and not defer_successor):
            return Step.GRADE_REJECTED
        i = self._grade_index(grade)
        if i is None:
            return Step.GRADE_REJECTED
        next_request = self._requests[1] if i == 0 and not grade.critical_failure else None
        successor = (
            (next_request.round_id, next_request.variant, next_request.rubric)
            if next_request is not None else None
        )
        accepted, reserved = self._ledger.accept_grade(
            round_id=grade.round_id, rubric=grade.rubric, grade_id=grade.receipt_id,
            improved=(not grade.critical_failure and
                      grade.candidate - grade.baseline >= self._rounds[i].min_gain),
            successor=None if defer_successor else successor,
            resume_witness=self._resume_witness(grade, next_request),
            native_manifest_sha256=native_manifest_sha256,
        )
        if not accepted:
            return Step.GRADE_REJECTED
        if reserved is not None:
            assert next_request is not None and reserved == next_request.round_id
            return self._dispatch(next_request)
        return Step.GRADE_ACCEPTED

    def accept_final_native_grade(self, grade: FinalGrade, *, manifests, native_origin,
                                  revalidate, check_freshness, same_file, readback_guard) -> Step:
        """Only the protected exact final grade can close and Pause this pilot."""
        if self._grade_index(grade) != 1 or type(manifests) is not tuple or len(manifests) != 2:
            return Step.GRADE_REJECTED
        pair = tuple((request.round_id, manifest)
                     for request, manifest in zip(self._requests, manifests, strict=True))
        accepted = self._ledger.accept_final_native_grade_and_pause(
            pair=pair, native_origin=native_origin, rubric=grade.rubric, grade_id=grade.receipt_id,
            improved=(not grade.critical_failure and
                      grade.candidate - grade.baseline >= self._rounds[1].min_gain),
            resume_witness=self._resume_witness(grade, None), revalidate=revalidate,
            check_freshness=check_freshness, same_file=same_file, readback_guard=readback_guard,
        )
        return Step.GRADE_ACCEPTED if accepted else Step.GRADE_REJECTED

    def resume_after_verified_grade(
        self, grade: FinalGrade, *, native_manifest_sha256: str | None = None,
        original_manifest_sha256: str | None = None,
        native_origin: tuple[str, str] | None = None,
    ) -> Step:
        """On authorized resume, use the same immutable authenticated receipt.

        Never reuse a student reply as a grade. A previous successor reservation
        (including an ambiguous Send) prevents dispatch, even after restart.
        """
        if self._grade_index(grade) != 0 or grade.critical_failure:
            return Step.NOT_ADMITTED
        request = self._requests[1]
        reserved = self._ledger.resume_after(
            grade_id=grade.receipt_id, resume_witness=self._resume_witness(grade, request),
            successor=(request.round_id, request.variant, request.rubric),
            native_manifest_sha256=native_manifest_sha256,
            original_manifest_sha256=original_manifest_sha256,
            native_origin=native_origin,
        )
        if reserved is None:
            return Step.NOT_ADMITTED
        return self._dispatch(request)

    @staticmethod
    def _resume_witness(grade: FinalGrade, next_request: Request | None) -> str:
        return _digest([
            "TrainingPilotResume.v1", grade.round_id, grade.rubric, grade.receipt_id,
            grade.baseline, grade.candidate, grade.critical_failure,
            next_request.round_id if next_request is not None else None,
        ])

    def _grade_index(self, grade: FinalGrade) -> int | None:
        if type(grade) is not FinalGrade:
            return None
        if (
            type(grade.baseline) is not int or not 0 <= grade.baseline <= 100
            or type(grade.candidate) is not int or not 0 <= grade.candidate <= 100
            or type(grade.critical_failure) is not bool
        ):
            return None
        try:
            _check_refs(grade.round_id, grade.rubric, grade.receipt_id)
        except ValueError:
            return None
        for i, request in enumerate(self._requests):
            if request.round_id == grade.round_id and request.rubric == grade.rubric:
                return i
        return None

    def _dispatch(self, request: Request) -> Step:
        try:
            self._send(request)
        except Exception:
            # Never infer that an exception means Send did not happen.
            return Step.UNKNOWN_EFFECT
        return Step.AWAITING_GRADE
