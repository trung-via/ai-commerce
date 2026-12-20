"""Scoped Windows acceptance for the independent signed Training grade seam."""
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace

import pytest

from ai_commerce.learning.training_pilot import Round, Step, TrainingPilot
from ai_commerce.learning.training_v2 import TrainingLedger
from ai_commerce.remote import cdp_doorbell as doorbell
from ai_commerce.remote.conversation_binding import ResolvedBinding


@pytest.mark.parametrize("supervisor", [False, True])
def test_native_training_grade_bridge(monkeypatch, tmp_path, supervisor):
    ledger = TrainingLedger(tmp_path / "training.sqlite")
    ledger.set_paused(False)
    sent = []
    pilot = TrainingPilot(ledger, pilot_id="private-trial", rounds=(
        Round("first", "creative", "frozen-rubric", "case-one", 5),
        Round("second", "creative", "frozen-rubric", "case-two", 5),
    ), send=sent.append)
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    fake_url = f"https://chatgpt.com/dots/{'7' * 64}~{'8' * 32}"
    dot_sha = hashlib.sha256(fake_url.encode()).hexdigest()
    monkeypatch.setattr(doorbell, "_OWNER_DOT_URL_SHA256", dot_sha)
    expected = doorbell.TrainingDotReturn("a" * 64, "b" * 64, pilot.first_request.round_id, ("d" * 64, "e" * 64))
    message = expected.request_manifest() + "\nFrozen synthetic outcome test"
    arm_bytes = (b"frozen ordered arm A", b"frozen ordered arm B")
    arm_digests = tuple(hashlib.sha256(raw).hexdigest() for raw in arm_bytes)
    payload = {"schema_version": "TrainingDotOutcome.v1", "request_sha256": expected.request_sha256,
               "reservation_id": expected.reservation_id, "round_id": expected.round_id,
               "artifacts": [{"artifact_ref": label, "sha256": digest}
                             for label, digest in zip(expected.artifact_refs, arm_digests)],
               "grade_receipt_hint": "1" * 64}
    user, assistant, prior = (f"Sentinel_{v * 16}" for v in ("11", "22", "33"))
    clock, ctx, target = 900.0, "9" * 32, "8" * 32
    doc = hashlib.sha256(f"{ctx}:{target}:{clock.hex()}".encode()).hexdigest()
    text = json.dumps(payload)

    def read(script, args=None):
        if script == doorbell._DOCUMENT_CLOCK:
            return clock
        assert script == doorbell._DOT_ASSISTANT_RESEARCH
        assert (args["url"], args["account_id"], args["expectedUserRef"], args["priorRefs"], args["text"]) == (
            fake_url, "acct-owner-1", user, [prior], message,
        )
        return dict(status="COMPLETE", userRef=user, assistantRef=assistant, directReply=True,
                    replyToRef=user, authorEvidence="DOT_MESSAGE_MARKED", text=text)

    page = SimpleNamespace(url=fake_url, evaluate=read)
    context = SimpleNamespace(pages=[page], new_cdp_session=lambda _page: SimpleNamespace(
        send=lambda _m: {"targetInfo": {"type": "page", "url": fake_url,
                                        "targetId": target, "browserContextId": ctx}}, detach=lambda: None,
    ))
    browser = SimpleNamespace(contexts=[context], is_connected=lambda: True)
    adapter = doorbell.LocalChromeDoorbellAdapter(allow_submit=False, send_only=True)
    binding = ResolvedBinding(route_id="decision-project", generation=1, chat_url=fake_url,
                              cdp_endpoint="http://127.0.0.1:9444")
    args = dict(binding=binding, dot_url=fake_url, message=message, revalidate=lambda: None,
                observe=True, document=doc, prior_refs=(prior,), expected_dot_sha256=dot_sha,
                expected_user_turn_ref=user, account_id="acct-owner-1", training_return=expected,
                reserved_payload_sha256=hashlib.sha256(message.encode()).hexdigest(), _attached_browser=browser)
    observed = adapter.dot_decision_ui(**args)
    assert observed.code == doorbell.LOCAL_UI_EXISTING_TURN_RECONCILED and not observed.staged
    witness = observed.assistant_training
    assert witness.verified_by_doorbell and witness.outcome.artifact_digests == arm_digests
    text = json.dumps(payload | {"grade_receipt_hint": None})
    alternate_witness = adapter.dot_decision_ui(**args).assistant_training
    assert alternate_witness.outcome.grade_receipt_hint is None
    text = json.dumps(payload)
    _assert_native_training_grade_roundtrip(
        monkeypatch, tmp_path, pilot, ledger, sent, witness, alternate_witness,
        supervisor, args, arm_bytes, adapter, browser,
    )


def _assert_native_training_grade_roundtrip(monkeypatch, tmp_path, pilot, ledger, sent, witness, alternate_witness,
                                            supervisor, args, arm_bytes, adapter, browser):
    import base64
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from pathlib import Path
    from shutil import which
    import sqlite3
    import subprocess
    from tempfile import TemporaryDirectory
    import time

    from ai_commerce.hostops_v3.contract import canonical
    from ai_commerce.learning import training_grade
    from ai_commerce.learning.training_grade import (
        GRADE_NAMESPACE, TrainingGradeAuthority, TrainingGradeScope, accept_signed_dot_grade,
        native_manifest_sha256,
    )
    from ai_commerce.learning.training_pilot import Step

    executable = which("ssh-keygen")
    if not executable:
        pytest.fail("OpenSSH ssh-keygen is required for the native grade contract test")
    exe = Path(executable).resolve()
    principal = "training-grader-test"
    now = int(time.time())
    request = pilot.first_request
    scope = TrainingGradeScope(
        turn=witness.expected, source_sha="7" * 40, rubric_sha256="9" * 64, case_sha256="8" * 64,
        baseline_slot=1, blind_map_nonce="2" * 64, payload_sha256=witness.payload_sha256,
        dot_target_sha256=witness.dot_target_sha256, account_id=witness.account_id,
        document=witness.document, user_turn_ref=witness.turn_ref, not_before=now - 5,
    )
    binding = dict(
        source_sha=scope.source_sha, round_id=request.round_id, case_ref=request.case_ref,
        case_sha256=scope.case_sha256, rubric=request.rubric, rubric_sha256=scope.rubric_sha256,
        blind_mapping_sha256=scope.blind_mapping_sha256(), request_sha256=scope.turn.request_sha256,
        reservation_id=scope.turn.reservation_id, payload_sha256=scope.payload_sha256,
        dot_target_sha256=scope.dot_target_sha256, account_id=scope.account_id,
        document=scope.document, user_turn_ref=scope.user_turn_ref,
        assistant_turn_ref=witness.assistant_turn_ref, assistant_sha256=witness.assistant_sha256,
        artifacts=[{"artifact_ref": ref, "sha256": sha} for ref, sha in
                   zip(scope.turn.artifact_refs, witness.outcome.artifact_digests)],
    )
    grade = dict(schema="TrainingIndependentGrade.v1", grader_principal=principal,
                 receipt_id="2" * 64, issued_at=now, expires_at=now + 600,
                 binding=binding, scores=[88, 72], critical_failure=False)
    assert grade["receipt_id"] != witness.outcome.grade_receipt_hint  # Not learner-controlled.

    with TemporaryDirectory(dir=tmp_path) as folder:
        key, unrelated = (Path(folder) / name for name in ("grader", "unrelated"))
        for ephemeral in (key, unrelated):
            subprocess.run([str(exe), "-q", "-t", "ed25519", "-N", "", "-f", str(ephemeral)],
                           capture_output=True, check=True, timeout=15)
        signer_file = Path(folder) / "allowed_signers"
        public_key = key.with_suffix(".pub").read_text().split()[:2]
        signer_file.write_bytes((" ".join([principal, *public_key]) + "\n").encode("ascii"))
        authority = TrainingGradeAuthority(principal, signer_file, hashlib.sha256(signer_file.read_bytes()).hexdigest(),
                                           exe, hashlib.sha256(exe.read_bytes()).hexdigest())

        attempt = native_manifest_sha256(
            scope.turn, source_sha=scope.source_sha, case_sha256=scope.case_sha256,
            rubric_sha256=scope.rubric_sha256, payload_sha256=scope.payload_sha256,
            dot_target_sha256=scope.dot_target_sha256, account_id=scope.account_id,
            route_generation=args["binding"].generation, blind_map_sha256=scope.blind_mapping_sha256(),
            not_before=scope.not_before, authority=authority,
        )
        assert pilot.start(native_manifest_sha256=attempt if supervisor else None) is Step.AWAITING_GRADE

        def signed(value=grade, *, path=key, namespace=GRADE_NAMESPACE):
            signature = subprocess.run([str(exe), "-Y", "sign", "-n", namespace, "-f", str(path)],
                                       capture_output=True, check=True, timeout=15, input=canonical(value)).stdout
            return canonical({"body": value, "signature_b64": base64.b64encode(signature).decode("ascii")})

        def accept(raw, **overrides):
            return accept_signed_dot_grade(pilot, raw, **({
                "witness": witness, "scope": scope, "authority": authority,
            } | overrides))

        original = signed()
        assert accept(original, resume=True) is Step.NOT_ADMITTED
        assert accept(witness.assistant_bytes) is Step.GRADE_REJECTED
        assert accept(original, witness=replace(witness)) is Step.GRADE_REJECTED
        assert accept(original, witness=replace(witness, assistant_bytes=b"{}")) is Step.GRADE_REJECTED
        assert accept(original, scope=replace(scope, account_id="foreign")) is Step.GRADE_REJECTED
        assert accept(original, scope=replace(scope, baseline_slot=0)) is Step.GRADE_REJECTED
        assert accept(original, authority=replace(authority, allowed_signers_sha256="0" * 64)) is Step.GRADE_REJECTED
        assert accept(signed(path=unrelated)) is Step.GRADE_REJECTED
        assert accept(signed(namespace="hostops-v3-request")) is Step.GRADE_REJECTED
        assert accept(signed(grade | {"issued_at": now - 5, "expires_at": now - 1})) is Step.GRADE_REJECTED
        assert accept(signed(grade | {"issued_at": now + 400})) is Step.GRADE_REJECTED
        assert accept(signed(grade | {"scores": [True, 72]})) is Step.GRADE_REJECTED
        assert accept(signed(grade | {"binding": binding | {"artifacts": binding["artifacts"][::-1]}})) is Step.GRADE_REJECTED
        changed = [binding["artifacts"][0], binding["artifacts"][1] | {"sha256": "aa" * 32}]
        assert accept(signed(grade | {"binding": binding | {"artifacts": changed}})) is Step.GRADE_REJECTED
        assert accept(signed(grade | {"binding": binding | {"assistant_turn_ref": f"Sentinel_{'55' * 16}"}})) is Step.GRADE_REJECTED
        assert accept(signed(grade | {"binding": binding | {"round_id": "a" * 64}})) is Step.GRADE_REJECTED
        assert accept(original.replace(b'"scores":[88,72]', b'"scores":[99,72]')) is Step.GRADE_REJECTED
        assert accept(original.replace(b'"scores":', b'"scores":null,"scores":')) is Step.GRADE_REJECTED
        assert [item.case_ref for item in sent] == ["case-one"]

        if supervisor:
            from contextlib import nullcontext
            from ai_commerce.wakehub_runtime import runner

            monkeypatch.setattr(adapter, "inventory", SimpleNamespace(_browser=lambda _url: nullcontext(browser)))
            lifecycle = ["OWNED", (), False]
            custody_checks = []
            runtime = SimpleNamespace(
                registration=SimpleNamespace(source_sha=scope.source_sha, binding=args["binding"],
                                             evidence_type="SYNTHETIC_FIXTURE", project_only=True),
                chrome_lifecycle="observe", project=SimpleNamespace(account_id=scope.account_id),
            )
            sender = SimpleNamespace(
                adapter=adapter, project_context=("fixture-owner", "fixture-desktop"),
                lifecycle_snapshot=lambda: tuple(lifecycle),
                _matches_owner=lambda _snapshot, _owner, _desktop: True,
                _same_lifecycle=lambda before, live: before == live,
            )
            chrome = runner._SupervisorChrome(runtime, sender, {}, lambda: False)
            chrome._operational_custody = lambda: custody_checks.append("checked")
            job = runner._TrainingReturnJob(
                pilot=pilot, scope=scope, grader=authority, dot_url=args["dot_url"], message=args["message"],
                route_generation=args["binding"].generation, prior_refs=args["prior_refs"],
                grade=original, artifacts=arm_bytes,
            )
            health = runner.Result("HOLD", "CHROME_OWNED", "SYNTHETIC_FIXTURE")
            monkeypatch.setattr(runner, "_supervisor_slot", lambda *_: nullcontext())
            pending = {}
            monkeypatch.setattr(runner, "_supervisor_deployment_value", pending.get)

            def tick(subject=job):
                return runner._protected_operational_tick(
                    lambda: runner._registered_result(lambda:
                        runner._reconcile_supervisor_training_return(chrome, health, subject)),
                    lambda: runner.Result("HOLD", "CHROME_OBSERVATION_HOLD", "SYNTHETIC_FIXTURE"),
                )

            pending["UpgradePending"] = object()
            assert tick().code == "CHROME_OBSERVATION_HOLD"
            pending.clear()
            assert not custody_checks
            assert tick(replace(job, route_generation=77)).code == "TRAINING_RETURN_CUSTODY_UNVERIFIED"
            assert tick(replace(job, scope=replace(scope, case_sha256="1" * 64))).code == (
                "TRAINING_RETURN_RESERVATION_UNVERIFIED"
            )
            assert tick(replace(job, grader=replace(authority, principal="another-grader"))).code == (
                "TRAINING_RETURN_RESERVATION_UNVERIFIED"
            )
            from pathlib import Path
            absent_path = Path(tmp_path) / "absent.sqlite"
            other_pilot = TrainingPilot(TrainingLedger(absent_path), pilot_id="private-trial",
                rounds=pilot._rounds, send=sent.append)
            assert tick(replace(job, pilot=other_pilot)).code == "TRAINING_RETURN_RESERVATION_UNVERIFIED"
            assert not absent_path.exists() and not custody_checks

            assert tick(replace(job, artifacts=arm_bytes[::-1])).code == "TRAINING_RETURN_GRADE_REJECTED"
            assert tick(replace(job, grade=witness.assistant_bytes)).code == "TRAINING_RETURN_GRADE_REJECTED"
            assert tick(replace(job, scope=replace(scope, document="0" * 64))).code == "TRAINING_RETURN_NOT_OBSERVED"
            original_check = training_grade._verify_grader
            def revoke_after_verification(*values):
                original_check(*values)
                lifecycle[0] = "ABSENT"
            with monkeypatch.context() as interrupted:
                interrupted.setattr(training_grade, "_verify_grader", revoke_after_verification)
                assert tick().code != "TRAINING_RETURN_GRADE_ACCEPTED"
            lifecycle[0] = "OWNED"
            assert ledger.active() == request.round_id and len(sent) == 1
            page, = browser.contexts[0].pages
            original_evaluate = page.evaluate

            def disconnect_clock(script, values=None):
                if script == doorbell._DOCUMENT_CLOCK:
                    raise OSError("synthetic transient CDP disconnect")
                return original_evaluate(script, values)

            def streaming(script, values=None):
                if script == doorbell._DOT_ASSISTANT_RESEARCH:
                    return dict(status="STREAMING", userRef=witness.turn_ref)
                return original_evaluate(script, values)

            for evaluate, expected_code in (
                (disconnect_clock, "PROJECT_CDP_UNAVAILABLE"),
                (streaming, "TRAINING_DOT_RESPONSE_PENDING"),
            ):
                with monkeypatch.context() as interrupted:
                    interrupted.setattr(page, "evaluate", evaluate)
                    result = tick()
                    assert (result.status, result.code) == ("WAIT", expected_code)
                    assert ledger.active() == request.round_id and len(sent) == 1
            assert accept(original) is Step.GRADE_REJECTED  # Legacy entry cannot grade a native round.
            assert tick().code == "TRAINING_RETURN_GRADE_ACCEPTED"
            assert tick().code == "TRAINING_RETURN_GRADE_REJECTED"
            # Even with the ledger unpaused and an improved grade there is no
            # successor reservation or Send from the return-only tick.
            assert len(sent) == 1 and ledger.active() is None
            ledger.set_paused(True)
        else:
            ledger.set_paused(True)
            assert accept(original) is Step.GRADE_ACCEPTED
            assert accept(original) is Step.GRADE_REJECTED
        assert accept(original, resume=True) is Step.NOT_ADMITTED
        assert len(sent) == 1 and ledger.active() is None
        with closing(sqlite3.connect(ledger.database)) as db:
            assert db.execute("SELECT grade_id, improved FROM training_round").fetchone() == (
                hashlib.sha256(canonical([GRADE_NAMESPACE, authority.allowed_signers_sha256, grade])).hexdigest(), 1,
            )  # Baseline is slot 1; blind score order is not arm order.
        ledger.set_paused(False)
        alternate = signed(grade | {"binding": binding | {"assistant_sha256": alternate_witness.assistant_sha256}})
        # Same logical issuer ID and scores, but different exact response bytes.
        # A valid signature for that alternate response may not resume the original.
        assert accept(alternate, witness=alternate_witness, resume=True) is Step.NOT_ADMITTED
        # After a long pause only a receipt accepted while fresh can resume.
        monkeypatch.setattr(training_grade, "time", SimpleNamespace(time=lambda: now + 7200))
        assert accept(original) is Step.GRADE_REJECTED
        assert accept(alternate, witness=alternate_witness, resume=True) is Step.NOT_ADMITTED
        with ThreadPoolExecutor(3) as pool:
            resumed = list(pool.map(lambda _item: accept(original, resume=True), range(3)))
        if supervisor:
            # The consume-only Supervisor slice does not allow legacy
            # resume to dispatch an unbound successor.
            assert resumed == [Step.NOT_ADMITTED] * 3
            assert [item.case_ref for item in sent] == ["case-one"]
        else:
            assert resumed.count(Step.AWAITING_GRADE) == 1
            assert resumed.count(Step.NOT_ADMITTED) == 2
            assert [item.case_ref for item in sent] == ["case-one", "case-two"]
        assert accept(original) is Step.GRADE_REJECTED
