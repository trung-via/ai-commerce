"""Prepare and coordinate Training receipt-last publication, without a native sink.

No package caller supplies a production sink. A future protected owner path
must establish actual pinned Windows custody; this module cannot provide it.
"""
from contextlib import AbstractContextManager
from enum import Enum
from hashlib import sha256
from typing import Protocol

from ai_commerce.hostops_v3.contract import Denied, canonical, decode, shape
from .training_grade import (
    TrainingGradeAuthority, _GRADE_SCHEMA, _MAX_WIRE, _hex, _receipt_window, _verify_grader,
)
from .training_owner_local import (
    PreparedObjectiveTraining, PreparedUnsignedGrade, _ARM_LIMIT, _ARMS, _HANDOFF, _RECEIPT,
)


class _PinnedRound(Protocol):
    """Future native custody contract, not attestation from an arbitrary caller.

    Retain owner/ACL and no-reparse/no-delete custody for the fixed round
    directory and named published files through exit. Read one bounded regular
    file using the pinned target; only definite absence yields None. Promote
    flushes and checks a held staged file, atomically renames it to an absent
    literal name in this same directory, and retains custody of the final file.
    Any collision/indeterminate effect raises and is never retried.
    """

    def read_exact(self, name: str, limit: int) -> bytes | None: ...

    def promote_held_no_replace(self, name: str, data: bytes) -> None: ...


class _TrainingPublicationSink(Protocol):
    """Open an existing exact private round without creating/changing it."""

    def pin_round(self, round_id: str) -> AbstractContextManager[_PinnedRound]: ...


class TrainingPublicationResult(Enum):
    EMPTY = "TRAINING_PUBLICATION_EMPTY"
    OBSERVED = "TRAINING_PUBLICATION_OBSERVED"
    PUBLISHED = "TRAINING_PUBLICATION_PUBLISHED"
    PARTIAL = "TRAINING_PUBLICATION_PARTIAL_READBACK_ONLY"
    HOLD = "TRAINING_PUBLICATION_UNVERIFIED"
    UNKNOWN = "TRAINING_PUBLICATION_UNKNOWN_READBACK_ONLY"


def _check(condition):
    if not condition:
        raise ValueError("TRAINING_PUBLICATION_UNVERIFIED")


def _verified_payloads(preparation, signed, authority, not_before, *, inspect_only):
    _check(type(preparation) is PreparedObjectiveTraining and type(signed) is bytes
           and type(authority) is TrainingGradeAuthority)
    plan, arms = preparation.prepared, preparation.artifacts
    _check(type(plan) is PreparedUnsignedGrade and type(arms) is tuple and len(arms) == 2
           and all(type(data) is bytes and 0 < len(data) <= _ARM_LIMIT for data in arms))
    envelope = decode(signed, _MAX_WIRE)
    shape(envelope, "body signature_b64")
    body = envelope["body"]
    shape(body, "schema grader_principal receipt_id issued_at expires_at binding scores critical_failure")
    _check(signed == canonical(envelope) and canonical(body) == plan.unsigned_body
           and body["schema"] == _GRADE_SCHEMA and body["grader_principal"] == authority.principal)
    round_id = body["binding"]["round_id"]
    _check(_hex(round_id) and plan.relative_directory == (_HANDOFF, round_id)
           and plan.receipt_filename == _RECEIPT)
    bindings = body["binding"]["artifacts"]
    _check(type(bindings) is list and len(bindings) == 2)
    hashes = tuple(sha256(data).hexdigest() for data in arms)
    expected = tuple((name, len(data), digest)
                     for name, data, digest in zip(_ARMS, arms, hashes, strict=True))
    _check(expected == plan.ordered_arm_files and tuple(b["sha256"] for b in bindings) == hashes)
    _receipt_window(body, not_before, resume=inspect_only)
    _verify_grader(body, envelope["signature_b64"], authority)
    return round_id, (*arms, signed), body


def reconcile_or_publish_training_receipt(
    preparation: PreparedObjectiveTraining, signed: bytes, *,
    authority: TrainingGradeAuthority, not_before: int,
    sink: _TrainingPublicationSink, revalidate, publish: bool = False,
) -> TrainingPublicationResult:
    """Reconcile exact nothing/all/partial; only a fresh empty slot can publish.

    The protected caller owns the live grant, original witness, and durable
    decision that this is an initial attempt rather than UNKNOWN recovery.
    The default is read-only, including on a fully empty slot. This interface
    does not grant permission to publish or accept a grade.
    """
    result = TrainingPublicationResult
    attempted = False
    try:
        _check(type(publish) is bool)
        round_id, expected, verified_body = _verified_payloads(
            preparation, signed, authority, not_before, inspect_only=not publish,
        )
        names, limits = (*_ARMS, _RECEIPT), (_ARM_LIMIT, _ARM_LIMIT, _MAX_WIRE)
        revalidate()
        with sink.pin_round(round_id) as pinned:
            revalidate()
            current = tuple(pinned.read_exact(name, limit) for name, limit in zip(names, limits, strict=True))
            revalidate()
            if any(data is not None and (type(data) is not bytes or data != target)
                   for data, target in zip(current, expected, strict=True)):
                return result.HOLD
            if current == expected:
                return result.OBSERVED
            if any(data is not None for data in current):
                return result.PARTIAL
            if not publish:
                return result.EMPTY
            for name, limit, payload in zip(names, limits, expected, strict=True):
                if name == _RECEIPT:
                    _check(tuple(pinned.read_exact(arm, _ARM_LIMIT) for arm in _ARMS) == expected[:2])
                revalidate()
                _receipt_window(verified_body, not_before, resume=False)
                # Native port must not infer absence from a path check or
                # overwrite after a collision. Mark ambiguity before calling.
                attempted = True
                pinned.promote_held_no_replace(name, payload)
                _check(pinned.read_exact(name, limit) == payload)
            revalidate()
            _check(tuple(pinned.read_exact(name, limit) for name, limit in zip(names, limits, strict=True))
                   == expected)
            revalidate()
            return result.PUBLISHED
    except (Denied, OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return result.UNKNOWN if attempted else result.HOLD
