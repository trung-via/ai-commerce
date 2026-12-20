"""Offline synthetic custody: tests don't assert Windows or signer enrollment."""
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import time

import pytest

from ai_commerce.hostops_v3.contract import canonical
from ai_commerce.learning import training_publication as p
from ai_commerce.learning.training_grade import TrainingGradeAuthority
from ai_commerce.learning.training_owner_local import PreparedObjectiveTraining, PreparedUnsignedGrade


class OfflinePort:
    def __init__(self, *, crash=None, collide=None, corrupt_readback=None):
        self.rounds = []
        self.attempts = []
        self.files = {}
        self.crash = crash
        self.collide = collide
        self.corrupt_readback = corrupt_readback

    @contextmanager
    def pin_round(self, round_id):
        self.rounds.append(round_id)
        yield self

    def read_exact(self, name, limit):
        result = self.files.get(name)
        if result is not None and len(result) > limit:
            raise OSError("unsafe")
        if name == self.corrupt_readback and len(self.attempts) == 2:
            return b"unexpected bytes"
        return result

    def promote_held_no_replace(self, name, data):
        self.attempts.append(name)
        if name == self.collide:
            self.files[name] = b"other writer's file"
        if name in self.files:
            raise FileExistsError
        self.files[name] = data
        if name == self.crash:
            raise OSError("post-mutation")


@pytest.fixture
def candidate(monkeypatch):
    arms = (b"original arm A", b"original arm B")
    now = int(time.time())
    round_id = "a" * 64
    hashes = tuple(sha256(arm).hexdigest() for arm in arms)
    body = {"schema": "TrainingIndependentGrade.v1", "grader_principal": "training-grader-test",
            "receipt_id": "b" * 64, "issued_at": now, "expires_at": now + 100,
            "scores": [80, 90], "critical_failure": False,
            "binding": {"round_id": round_id, "artifacts": [{"sha256": h} for h in hashes]}}
    authority = TrainingGradeAuthority("training-grader-test", Path("fixture-policy"), "1" * 64,
                                       Path("fixture-verifier"), "2" * 64)
    prepared = PreparedUnsignedGrade(canonical(body), ("training-v2-completion", round_id),
        tuple((name, len(arm), h) for name, arm, h in zip(p._ARMS, arms, hashes, strict=True)),
        "grade.receipt.json")
    signature = "fixture confirms verifier inputs only"
    verifications = []

    def verify(seen, proof, pinned):
        assert (seen, proof, pinned) == (body, signature, authority)
        verifications.append(seen)

    monkeypatch.setattr(p, "_verify_grader", verify)
    grade = PreparedObjectiveTraining(prepared, arms)
    signed = canonical({"body": body, "signature_b64": signature})

    def run(port, *, publish=False, revalidate=lambda: None, **changes):
        values = dict(preparation=grade, signed=signed, authority=authority, not_before=now - 10)
        return p.reconcile_or_publish_training_receipt(**(values | changes), sink=port,
                                                       revalidate=revalidate, publish=publish)
    return run, body, signature, grade, signed, verifications


def test_receipt_last_then_exact_read_only_reconciliation(candidate):
    run, body, _, grade, signed, verifications = candidate
    port = OfflinePort()
    assert run(port).name == "EMPTY"
    assert not port.attempts
    assert run(port, publish=True).name == "PUBLISHED"
    assert port.attempts == list((*p._ARMS, p._RECEIPT))
    assert list(port.files.values()) == [*grade.artifacts, signed]
    assert run(port).name == "OBSERVED"
    assert len(port.attempts) == 3
    assert port.rounds == [body["binding"]["round_id"]] * 3
    assert len(verifications) == 3


@pytest.mark.parametrize("filename", (*p._ARMS, p._RECEIPT))
def test_unknown_never_written_again(candidate, filename):
    run, *_ = candidate
    port = OfflinePort(crash=filename)
    assert run(port, publish=True).name == "UNKNOWN"
    attempts = tuple(port.attempts)
    assert run(port).name == ("OBSERVED" if filename == p._RECEIPT else "PARTIAL")
    assert tuple(port.attempts) == attempts


def test_no_replace_and_no_receipt_for_collision_or_altered_bytes(candidate):
    run, *_ = candidate
    port = OfflinePort(collide=p._ARMS[1])
    assert run(port, publish=True).name == "UNKNOWN"
    assert port.files[p._ARMS[1]] == b"other writer's file"
    assert run(port, publish=True).name == "HOLD"
    assert p._RECEIPT not in port.files
    port = OfflinePort(corrupt_readback=p._ARMS[0])
    assert run(port, publish=True).name == "UNKNOWN"
    assert port.attempts == list(p._ARMS)


def test_partial_prefix_or_receipt_alone_is_never_written(candidate):
    run, _, _, grade, signed, _ = candidate
    port = OfflinePort()
    for name, data in zip((*p._ARMS, p._RECEIPT), (*grade.artifacts, signed), strict=True):
        port.files = {name: data}
        assert run(port, publish=True).name == "PARTIAL"
        assert not port.attempts


def test_body_signature_arm_order_expiry_and_target_preflight(candidate, monkeypatch):
    run, body, signature, grade, _, verifications = candidate
    port = OfflinePort()
    substitutions = (
        {"signed": canonical({"body": body | {"scores": [0, 0]}, "signature_b64": signature})},
        {"preparation": replace(grade, artifacts=grade.artifacts[::-1])},
        {"preparation": replace(grade, prepared=replace(grade.prepared, receipt_filename="foreign"))},
        {"not_before": body["issued_at"] + 1},
    )
    for overrides in substitutions:
        assert run(port, publish=True, **overrides).name == "HOLD"
    assert not port.rounds and not verifications
    def invalid(*_):
        raise ValueError("grader pin mismatch")
    monkeypatch.setattr(p, "_verify_grader", invalid)
    assert run(port, publish=True).name == "HOLD"
    assert not port.rounds


def test_revoked_grant_between_arms_never_publishes_marker(candidate):
    run, *_ = candidate
    port = OfflinePort()

    def revalidate():
        if port.attempts:
            raise ValueError("revoked")

    assert run(port, publish=True, revalidate=revalidate).name == "UNKNOWN"
    assert port.attempts == [p._ARMS[0]]
    assert p._RECEIPT not in port.files


def test_expires_before_marker_but_historical_readback_stays_read_only(candidate, monkeypatch):
    from ai_commerce.learning import training_grade as grade_module

    run, body, *_ = candidate
    port = OfflinePort()
    monkeypatch.setattr(grade_module.time, "time", lambda: body["issued_at"])
    assert run(port, publish=True).name == "PUBLISHED"
    monkeypatch.setattr(grade_module.time, "time", lambda: body["expires_at"])
    assert run(port).name == "OBSERVED"
    assert run(port, publish=True).name == "HOLD"
    assert len(port.attempts) == 3

    port = OfflinePort()
    monkeypatch.setattr(grade_module.time, "time",
                        lambda: body["expires_at"] if len(port.attempts) >= 2 else body["issued_at"])
    assert run(port, publish=True).name == "UNKNOWN"
    assert port.attempts == list(p._ARMS)
    assert p._RECEIPT not in port.files
