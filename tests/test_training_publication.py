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


@pytest.mark.parametrize("name", ["../grade.receipt.json", "arm-a.bin:extra", "grade.receipt.json.tmp", object()])
def test_held_native_training_promotion_rejects_nonliteral_before_open(monkeypatch, tmp_path, name):
    from types import SimpleNamespace
    # Simulate entry selection only; forbidden paths must not reach Win32.
    monkeypatch.setattr(p, "os", SimpleNamespace(name="nt"))
    args = dict(config=tmp_path/"AI-Commerce"/"WakeHub"/"runtime-config.json", repository_root=tmp_path/"checkout",
                sid="fixture-owner", round_id="a"*64, name=name, data=b"synthetic",
                revalidate=lambda: pytest.fail("guard must not run for an invalid destination"))
    with pytest.raises(ValueError, match="^TRAINING_PUBLICATION_UNVERIFIED$"):
        with p._hold_native_training_promotion(**args):
            pytest.fail("invalid name escaped preflight")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(p.os.name == "nt", reason="Non-Windows native-port refusal")
def test_held_native_training_promotion_never_runs_on_non_windows(tmp_path):
    with pytest.raises(ValueError, match="^TRAINING_PUBLICATION_UNVERIFIED$"):
        with p._hold_native_training_promotion(
            config=tmp_path/"runtime-config.json", repository_root=tmp_path/"checkout",
            sid="fixture-owner", round_id="a"*64, name=p._ARMS[0], data=b"synthetic",
            revalidate=lambda: pytest.fail("non-Windows guard invocation"),
        ):
            pytest.fail("non-Windows escaped the platform boundary")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(p.os.name != "nt", reason="Native held Win32 rename requires Windows")
@pytest.mark.parametrize("collision", [False, True])
def test_native_held_stage_no_replace_on_synthetic_windows_files(tmp_path, monkeypatch, collision):
    import os
    from ai_commerce.remote.local_completion_handoff import _windows_acl, _windows_process_sid
    from ai_commerce.wakehub_runtime import runner

    # Actual CreateFileW/FILE_SHARE_READ/SetFileInformationByHandle on temp
    # bytes; fixture satisfies only path-level policy, not owner enrollment.
    sid = _windows_process_sid()
    monkeypatch.setattr(runner, "_private_identity", lambda path: sid)
    root = tmp_path/"checkout"
    root.mkdir()
    config = tmp_path/"AI-Commerce"/"WakeHub"/"runtime-config.json"
    config.parent.mkdir(parents=True)
    config.write_bytes(b"not a real configuration")
    round_id = "a"*64
    folder = config.parent/p._HANDOFF/round_id
    folder.mkdir(parents=True)
    final = folder/p._ARMS[0]
    if collision:
        final.write_bytes(b"existing fixed synthetic file")
    flags = []
    def revalidate():
        flags.append(True)
    enter = lambda: p._hold_native_training_promotion(
        config=config, repository_root=root, sid=sid, round_id=round_id, name=p._ARMS[0],
        data=b"new exact synthetic bytes", revalidate=revalidate,
    )
    if collision:
        start = final.stat()
        with pytest.raises(OSError, match="TRAINING_HELD_RENAME_UNVERIFIED"):
            with enter():
                pytest.fail("force or replacement was possible")
        assert os.path.samestat(final.stat(), start)
        assert final.read_bytes() == b"existing fixed synthetic file"
        kept = list(folder.glob("arm-a.bin.*.part"))
        assert len(kept) == 1 and kept[0].read_bytes() == b"new exact synthetic bytes"
    else:
        with enter():
            target = final.lstat()
            assert _windows_acl(final)[0] == sid
            for mutate in (
                lambda: final.unlink(),
                lambda: final.rename(final.with_name("other")),
                lambda: final.write_bytes(b"changed while held"),
            ):
                with pytest.raises(OSError):
                    mutate()
        assert os.path.samestat(final.stat(), target)
        assert final.read_bytes() == b"new exact synthetic bytes"
        assert not list(folder.glob("*.part"))
    assert len(flags) >= 4


def test_pinned_round_uses_lent_reader_not_path_reopen(tmp_path, monkeypatch):
    from contextlib import ExitStack, contextmanager

    entered = []
    @contextmanager
    def promote(**kwargs):
        entered.append(kwargs["name"])
        try:
            yield lambda limit: kwargs["data"][:limit]
        finally:
            entered.append("released")

    monkeypatch.setattr(p, "_hold_native_training_promotion", promote)
    with ExitStack() as stack:
        round_ = p._WindowsPinnedTrainingRound(
            stack, config=tmp_path/"runtime-config.json", repository_root=tmp_path,
            sid="synthetic", round_id="a"*64, revalidate=lambda: None, prior_stage=False,
        )
        monkeypatch.setattr(round_, "_hold_existing", lambda _: pytest.fail("unexpected reopen"))
        round_.promote_held_no_replace(p._ARMS[0], b"retained")
        assert round_.read_exact(p._ARMS[0], p._ARM_LIMIT) == b"retained"
        assert entered == [p._ARMS[0]]
        with pytest.raises(ValueError):
            round_.promote_held_no_replace(p._ARMS[0], b"would overwrite")
    assert entered == [p._ARMS[0], "released"]


@pytest.mark.skipif(p.os.name != "nt", reason="Native pinned publication requires Windows")
@pytest.mark.parametrize("prior_stage", [False, True])
def test_windows_pinned_sink_real_readback_retains_handles(candidate, tmp_path, monkeypatch, prior_stage):
    from ai_commerce.remote.local_completion_handoff import _windows_process_sid
    from ai_commerce.wakehub_runtime import runner

    sid = _windows_process_sid()
    # Existing ideal ACL fixture is only a path-policy stub; handle access,
    # sharing, actual new ownership and no-replace are Win32 operations.
    monkeypatch.setattr(runner, "_private_identity", lambda path: sid)
    root = tmp_path/"checkout"
    root.mkdir()
    config = tmp_path/"AI-Commerce"/"WakeHub"/"runtime-config.json"
    config.parent.mkdir(parents=True)
    config.write_bytes(b"synthetic config")
    run, body, *_ = candidate
    folder = config.parent/p._HANDOFF/body["binding"]["round_id"]
    folder.mkdir(parents=True)
    sink = p._WindowsTrainingPublicationSink(
        config=config, repository_root=root, sid=sid, revalidate=lambda: None,
    )
    if prior_stage:
        stage = folder/(p._ARMS[0] + "." + "a"*32 + ".part")
        stage.write_bytes(b"historical uncertain stage")
        assert run(sink).name == "PARTIAL"
        assert run(sink, publish=True).name == "HOLD"
        assert list(folder.iterdir()) == [stage]
        return
    assert run(sink).name == "EMPTY"
    assert run(sink, publish=True).name == "HOLD"
    assert not list(folder.iterdir())
    # Exercise the dormant primitive directly on its synthetic directory.
    _, _, _, prepared, signed, _ = candidate
    with sink.pin_round(folder.name) as pinned:
        for name, data in zip((*p._ARMS, p._RECEIPT), (*prepared.artifacts, signed), strict=True):
            pinned.promote_held_no_replace(name, data)
            assert pinned.read_exact(name, p._MAX_WIRE if name == p._RECEIPT else p._ARM_LIMIT) == data
    assert run(sink).name == "OBSERVED"
    with sink.pin_round(folder.name) as pinned:
        assert pinned.read_exact(p._ARMS[0], p._ARM_LIMIT)
        with pytest.raises(OSError):
            (folder/p._ARMS[0]).unlink()
        with pytest.raises(OSError):
            (folder/p._ARMS[0]).write_bytes(b"tamper")
    with pytest.raises(ValueError):
        pinned.read_exact(p._ARMS[0], p._ARM_LIMIT)


def test_legacy_publish_flag_cannot_activate_native_sink(candidate):
    run, *_ = candidate

    class DerivedSink(p._WindowsTrainingPublicationSink):
        pass

    for cls in (p._WindowsTrainingPublicationSink, DerivedSink):
        sink = object.__new__(cls)
        assert run(sink, publish=True, revalidate=lambda: pytest.fail("guard reached")).name == "HOLD"


def test_legacy_publish_flag_cannot_promote_through_forwarded_native_round(candidate, monkeypatch):
    run, *_ = candidate
    native_round = object.__new__(p._WindowsPinnedTrainingRound)
    monkeypatch.setattr(native_round, "read_exact", lambda *a: pytest.fail("native read reached"))
    monkeypatch.setattr(native_round, "promote_held_no_replace", lambda *a: pytest.fail("promotion reached"))

    class ForwardingSink:
        @contextmanager
        def pin_round(self, _):
            yield native_round

    assert run(ForwardingSink(), publish=True).name == "HOLD"
