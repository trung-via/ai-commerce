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


# Transitive fixtures for the separate real protected Scheduler invocation.
from test_wakehub_runtime import (composition, ingress, native_ingress, r3a_ingress,
                                 supervisor, synthetic_project_activation)


@pytest.mark.parametrize(("supervisor_mode", "version"), [
    (False, 1), (True, 1), ("owner-local", 1), ("owner-local-unconfigured", 1), (False, 2),
    ("owner-local-delayed-start", 1), ("owner-local-no-start", 1),
    ("owner-local-delayed-ledger", 1), ("owner-local-setup-flap", 1),
])
def test_native_training_grade_bridge(monkeypatch, tmp_path, supervisor_mode, version, request):
    import subprocess
    from shutil import which
    from pathlib import Path

    genuine_dot_ui = doorbell.LocalChromeDoorbellAdapter.dot_decision_ui
    genuine_run = subprocess.run
    protected = request.getfixturevalue("synthetic_project_activation") if supervisor_mode else None
    if protected is not None:
        task_fixture_run = subprocess.run
        test_ssh = str(Path(which("ssh-keygen")).resolve()) if which("ssh-keygen") else None

        def ssh_or_task_fixture(argv, *args, **kwargs):
            # Only the exact fixture OpenSSH binary runs; all synthetic
            # Windows task commands stay intercepted by their own fixture.
            if type(argv) is list and argv[0] == test_ssh:
                return genuine_run(argv, *args, **kwargs)
            return task_fixture_run(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", ssh_or_task_fixture)
        # Restore the real decoder from the activation fixture's fail-fast
        # sentinel so the existing synthetic document read can exercise it.
        monkeypatch.setattr(doorbell.LocalChromeDoorbellAdapter, "dot_decision_ui", genuine_dot_ui)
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
    expected = doorbell.TrainingDotReturn(
        "a" * 64, "b" * 64, pilot.first_request.round_id, ("d" * 64, "e" * 64),
        outcome_version=version,
    )
    message = expected.request_manifest() + "\nFrozen synthetic outcome test"
    arm_bytes = (b"frozen ordered arm A", b"frozen ordered arm B")
    arm_digests = tuple(hashlib.sha256(raw).hexdigest() for raw in arm_bytes)
    payload = {"schema_version": "TrainingDotOutcome.v1", "request_sha256": expected.request_sha256,
               "reservation_id": expected.reservation_id, "round_id": expected.round_id,
               "artifacts": [{"artifact_ref": label, "sha256": digest}
                             for label, digest in zip(expected.artifact_refs, arm_digests)],
               "grade_receipt_hint": "1" * 64}
    if version == 2:
        answers = (
            json.dumps({"verdict": "Giữ nguyên " + "đ" * 1200}, ensure_ascii=False) + "\r\n",
            "  " + json.dumps({"verdict": "Đối chiếu " + "ệ" * 800}, ensure_ascii=False),
        )
        arm_bytes = tuple(answer.encode("utf-8") for answer in answers)
        arm_digests = tuple(hashlib.sha256(raw).hexdigest() for raw in arm_bytes)
        payload = {"schema_version": "TrainingDotOutcome.v2", **expected._wire_identity(),
                   "artifacts": [{"artifact_ref": label, "payload": answer}
                                 for label, answer in zip(expected.artifact_refs, answers)]}
    user, assistant, prior = (f"Sentinel_{v * 16}" for v in ("11", "22", "33"))
    clock, ctx, target = 900.0, "9" * 32, "8" * 32
    doc = hashlib.sha256(f"{ctx}:{target}:{clock.hex()}".encode()).hexdigest()
    text = json.dumps(payload, ensure_ascii=False)
    if version == 2:
        assert len(text.encode("utf-8")) > 4096

    def read(script, args=None):
        if script == doorbell._DOCUMENT_CLOCK:
            return clock
        assert script == doorbell._DOT_ASSISTANT_RESEARCH
        assert (args["url"], args["account_id"], args["expectedUserRef"], args["priorRefs"], args["text"]) == (
            fake_url, "acct-owner-1", user, [prior], message,
        )
        assert args["assistantMaxChars"] == expected.response_max_bytes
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
    assert witness.outcome.artifact_bytes == (arm_bytes if version == 2 else None)
    if version == 2:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        from ai_commerce.learning.training_grade import _ordered_grade_artifacts
        _ordered_grade_artifacts(witness, arm_bytes)
        with pytest.raises(ValueError, match="TRAINING_GRADE_REJECTED"):
            _ordered_grade_artifacts(witness, arm_bytes[::-1])
    else:
        text = json.dumps(payload | {"grade_receipt_hint": None})
    alternate_witness = adapter.dot_decision_ui(**args).assistant_training
    assert alternate_witness.outcome.grade_receipt_hint is None
    text = json.dumps(payload, ensure_ascii=False)
    _assert_native_training_grade_roundtrip(
        monkeypatch, tmp_path, pilot, ledger, sent, witness, alternate_witness,
        supervisor_mode, args, arm_bytes, adapter, browser, protected=protected,
    )



def test_v2_training_return_is_selected_by_frozen_request():
    legacy = doorbell.TrainingDotReturn("a" * 64, "b" * 64, "c" * 64, ("d" * 64, "e" * 64))
    expected = replace(legacy, outcome_version=2)
    assert '"schema_version":"TrainingDotRequest.v1"' in legacy.request_manifest()
    assert '"schema_version":"TrainingDotRequest.v2"' in expected.request_manifest()
    assert not legacy.matches_request(expected.request_manifest())
    assert not expected.matches_request(legacy.request_manifest())
    assert legacy.response_max_bytes == 4096
    with pytest.raises(ValueError, match="REQUEST_INVALID"):
        replace(legacy, outcome_version=True)
    with pytest.raises(ValueError, match="REQUEST_INVALID"):
        replace(legacy, outcome_version=3)
    v1 = {"schema_version": "TrainingDotOutcome.v1", **legacy._wire_identity(),
          "artifacts": [{"artifact_ref": ref, "sha256": "f" * 64} for ref in legacy.artifact_refs],
          "grade_receipt_hint": None}
    v2 = {"schema_version": "TrainingDotOutcome.v2", **expected._wire_identity(),
          "artifacts": [{"artifact_ref": ref, "payload": '{"result":"giữ nguyên"}'}
                        for ref in expected.artifact_refs]}
    old_outcome = doorbell._parse_training_dot_outcome(json.dumps(v1), legacy)[0]
    assert old_outcome.artifact_bytes is None
    for manifest, response in ((legacy, v2), (expected, v1)):
        with pytest.raises(ValueError, match="RESPONSE_INVALID"):
            doorbell._parse_training_dot_outcome(json.dumps(response), manifest)
    text = json.dumps(v2, ensure_ascii=False)
    outcome, raw, digest = doorbell._parse_training_dot_outcome(text, expected)
    assert raw == text.encode("utf-8")
    assert digest == hashlib.sha256(raw).hexdigest()
    assert outcome.artifact_bytes == tuple(arm["payload"].encode() for arm in v2["artifacts"])


def test_v2_training_return_rejects_bad_shape_identity_and_bounds():
    turn = doorbell.TrainingDotReturn("a" * 64, "b" * 64, "c" * 64, ("d" * 64, "e" * 64),
                                      outcome_version=2)
    first, second = ({"artifact_ref": ref, "payload": '{"result":"ok"}'} for ref in turn.artifact_refs)
    response = {"schema_version": "TrainingDotOutcome.v2", **turn._wire_identity(),
                "artifacts": [first, second]}
    def parse(payload):
        return doorbell._parse_training_dot_outcome(json.dumps(payload, ensure_ascii=False), turn)
    with pytest.raises(ValueError, match="RESPONSE_BINDING_MISMATCH"):
        parse(response | {"round_id": "0" * 64})
    for payload in (
        response | {"artifacts": [second, first]},
        response | {"artifacts": [first, first]},
        response | {"artifacts": [first | {"sha256": "1" * 64}, second]},
        response | {"grade_receipt_hint": None},
        response | {"schema_version": "TrainingDotOutcome.v3"},
        *(response | {"artifacts": [first | {"payload": bad}, second]}
          for bad in ("", '"not structured"', '{"a":1,"a":2}', '{"x":NaN}', [], "{}", "\ud800")),
    ):
        with pytest.raises(ValueError, match="RESPONSE_INVALID"):
            parse(payload)
    with pytest.raises(ValueError, match="RESPONSE_INVALID"):
        doorbell._parse_training_dot_outcome('{"round_id":0,"round_id":1}', turn)
    oversize_arm = json.dumps({"x": "ệ" * 1500}, ensure_ascii=False)
    assert len(oversize_arm) < doorbell._TRAINING_DOT_V2_ARM_MAX
    with pytest.raises(ValueError, match="RESPONSE_TOO_LARGE"):
        parse(response | {"artifacts": [first | {"payload": oversize_arm}, second]})
    with pytest.raises(ValueError, match="RESPONSE_TOO_LARGE"):
        doorbell._parse_training_dot_outcome("ệ" * 6000, turn)


def _assert_native_training_grade_roundtrip(monkeypatch, tmp_path, pilot, ledger, sent, witness, alternate_witness,
                                            supervisor, args, arm_bytes, adapter, browser, *, protected=None):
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
        native_manifest_sha256, resume_supervisor_training_successor,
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
        turn=witness.expected, source_sha=(protected.registration.source_sha if protected else "7" * 40), rubric_sha256="9" * 64, case_sha256="8" * 64,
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
        if supervisor:
            custody = dict(round_id=request.round_id, manifest_sha256=attempt)
            assert ledger.fence_native_open(**custody)
            assert ledger.fence_native_stage(**custody, document=scope.document, prior_refs=args["prior_refs"])
            assert ledger.fence_native_click(**custody, document=scope.document)
            assert ledger.record_native_user(**custody, document=scope.document, user_ref=scope.user_turn_ref)

        def signed(value=grade, *, path=key, namespace=GRADE_NAMESPACE):
            signature = subprocess.run([str(exe), "-Y", "sign", "-n", namespace, "-f", str(path)],
                                       capture_output=True, check=True, timeout=15, input=canonical(value)).stdout
            return canonical({"body": value, "signature_b64": base64.b64encode(signature).decode("ascii")})

        def accept(raw, **overrides):
            return accept_signed_dot_grade(pilot, raw, **({
                "witness": witness, "scope": scope, "authority": authority,
            } | overrides))

        original = signed()
        if supervisor:
            _assert_dormant_signed_successor(
                monkeypatch, tmp_path, scope, args, witness, grade, arm_bytes,
                authority, unrelated, signed, original, pilot, protected, supervisor,
            )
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

            # The independent producer can observe the exact original before
            # a signed grade exists, but observation confers no grade or Send.
            precursor = runner._TrainingObservationJob(
                pilot=pilot, scope=scope, grader=authority, dot_url=args["dot_url"],
                message=args["message"], route_generation=args["binding"].generation,
                prior_refs=args["prior_refs"],
            )
            observed = runner._protected_operational_tick(
                lambda: runner._observe_supervisor_training_grade(chrome, health, precursor),
                lambda: runner.Result("HOLD", "CHROME_OBSERVATION_HOLD", "SYNTHETIC_FIXTURE"),
            )
            assert type(observed) is tuple and observed[0].outcome == witness.outcome
            assert ledger.active() == request.round_id and len(sent) == 1
            assert tick(precursor).code == "TRAINING_RETURN_GRADE_REJECTED"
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
            def resume_native(raw=original, **overrides):
                return resume_supervisor_training_successor(pilot, raw, **({
                    "witness": witness, "scope": scope, "authority": authority,
                    "artifacts": arm_bytes, "revalidate": lambda: None,
                    "route_generation": 1, "successor_manifest_sha256": "f" * 64,
                } | overrides))
            assert resume_native(artifacts=arm_bytes[::-1]) is Step.GRADE_REJECTED
            assert resume_native(alternate, witness=alternate_witness) is Step.NOT_ADMITTED
            assert resume_native(route_generation=2) is Step.NOT_ADMITTED
            assert resume_native(successor_manifest_sha256=attempt) is Step.GRADE_REJECTED
            ledger.set_paused(True)
            assert resume_native() is Step.NOT_ADMITTED
            ledger.set_paused(False)
            with ThreadPoolExecutor(4) as pool:
                native = list(pool.map(lambda _: resume_native(), range(8)))
            assert native.count(Step.AWAITING_GRADE) == 1
            assert native.count(Step.NOT_ADMITTED) == 7
            assert [item.case_ref for item in sent] == ["case-one", "case-two"]
            assert ledger.native_manifest(sent[1].round_id) == "f" * 64
            assert resume_native(successor_manifest_sha256="0" * 64) is Step.NOT_ADMITTED
        else:
            assert resumed.count(Step.AWAITING_GRADE) == 1
            assert resumed.count(Step.NOT_ADMITTED) == 2
            assert [item.case_ref for item in sent] == ["case-one", "case-two"]
        assert accept(original) is Step.GRADE_REJECTED


def _assert_dormant_signed_successor(monkeypatch, tmp_path, scope, args, witness, grade,
                                       arm_bytes, authority, owner_key, signed, independent, original_pilot,
                                       protected, supervisor_mode):
    """Real signatures + ledger + protected consumer, no native launch, CDP or send."""
    from contextlib import nullcontext

    from ai_commerce.hostops_v3.contract import canonical
    from ai_commerce.learning import training_native_send
    from ai_commerce.learning.training_admission import TrainingOwnerEnrollment
    from ai_commerce.learning.training_grade import native_manifest_sha256
    from ai_commerce.wakehub_runtime import runner as r

    source = scope.source_sha
    route = args["binding"].generation
    owner = "training-owner-fixture"
    assert protected is not None and protected.activate() == r._PROJECT_ACTIVATED
    config = protected.config
    configured = json.loads(config.read_text())
    configured[r._PROJECT_WAKE]["account_id"] = scope.account_id
    setup_flap = supervisor_mode == "owner-local-setup-flap"
    if setup_flap:
        configured[r._TRAINING_OWNER_SETUP_CONFIG] = dict(schema="TrainingOwnerSetupPins.v1",
            owner_principal="training-owner-fixture", owner_policy_sha256="1"*64,
            grader_principal="training-grader-hostops-01", grader_policy_sha256="2"*64,
            verifier_sha256="3"*64)
    config.write_text(json.dumps(configured))
    runtime = r._read_runtime_config(config, protected.root)
    sid = runtime.principal
    instance = "87654321-1234-abcd-4321-0123456789ab"
    pin_hash, _ = r._deployment_config(config, protected.root, protected.owner)
    deployment = dict(source_sha=source, source_digest="a" * 64, config_digest=pin_hash,
                      desktop=protected.desktop, session=protected.owner[1], sid=sid, config=str(config),
                      nonce="a" * 32, comment=23, instance=instance)
    protected.deployment["Run"] = json.dumps(deployment)
    pub = owner_key.with_suffix(".pub").read_text().split()[:2]
    pin = tmp_path / "owner-admission-signers"
    pin.write_bytes((" ".join([owner, *pub]) + "\n").encode("ascii"))
    enrolled = TrainingOwnerEnrollment(owner, pin, hashlib.sha256(pin.read_bytes()).hexdigest(),
                                        authority.ssh_keygen, authority.ssh_keygen_sha256,
                                        authority.principal, authority.allowed_signers_sha256)
    ledger = TrainingLedger(config.parent / "training-v2.sqlite3")
    ledger.set_paused(False)
    frozen_rounds = original_pilot._rounds
    fresh_pilot = TrainingPilot(ledger, pilot_id="private-trial", rounds=frozen_rounds, send=lambda _: None)
    assert fresh_pilot.first_request.round_id == scope.turn.round_id
    next_round = fresh_pilot._requests[1].round_id
    second = doorbell.TrainingDotReturn("6" * 64, "5" * 64, next_round, ("4" * 64, "3" * 64))
    offers = (
        r._TrainingRoundOffer(scope.turn, args["message"], scope.case_sha256, scope.rubric_sha256,
                              scope.baseline_slot, scope.blind_map_nonce, scope.not_before),
        r._TrainingRoundOffer(second, second.request_manifest() + "\nSecond test", "3" * 64, "4" * 64,
                              0, "1" * 64, scope.not_before),
    )
    manifests = tuple(native_manifest_sha256(
        offer.turn, source_sha=source, case_sha256=offer.case_sha256,
        rubric_sha256=offer.rubric_sha256, payload_sha256=hashlib.sha256(offer.message.encode()).hexdigest(),
        dot_target_sha256=scope.dot_target_sha256, account_id=scope.account_id, route_generation=route,
        blind_map_sha256=hashlib.sha256(canonical(["TrainingBlindArmMapping.v1", offer.turn.round_id,
                            list(offer.turn.artifact_refs), offer.baseline_slot, offer.blind_map_nonce])).hexdigest(),
        not_before=offer.not_before, authority=authority,
    ) for offer in offers)
    body = dict(schema="TrainingNativeOwnerAdmission.v1", owner_principal=owner,
                issued_at=grade["issued_at"], expires_at=grade["expires_at"], binding={
                    "source_sha": source, "launch_instance": instance, "windows_sid": sid,
                    "account_id": scope.account_id, "route_id": "decision-project",
                    "route_generation": route, "dot_target_sha256": scope.dot_target_sha256,
                    "manifests": list(manifests), "grader_principal": authority.principal,
                    "grader_policy_sha256": authority.allowed_signers_sha256,
                })
    grant = signed(body, path=owner_key, namespace="training-v2-owner-admission@ai-commerce")
    job = r._TrainingFirstSendJob("private-trial", frozen_rounds, offers, authority, args["dot_url"], grant)
    native = (None, None, None, None, (), "")
    samples = []
    instances = []
    attempts = []
    imports = []
    from ai_commerce.learning import training_owner_local as owner_local
    owner_local_mode = supervisor_mode in ("owner-local", "owner-local-delayed-start", "owner-local-no-start", "owner-local-delayed-ledger")
    delayed_ledger = supervisor_mode == "owner-local-delayed-ledger"
    delayed_start = supervisor_mode in ("owner-local-delayed-start", "owner-local-delayed-ledger")
    flap_attempts, flap_ordinary = [], []
    ledger_stash = ledger.database.with_name("fixture-ledger-not-yet-installed")
    never_start = supervisor_mode == "owner-local-no-start"
    start_events = []
    ordinary_before_start = []
    default_off = supervisor_mode == "owner-local-unconfigured"

    final_user = "Sentinel_" + "f" * 32
    final_assistant = "Sentinel_" + "a" * 32
    final_target, final_browser_context, final_clock = "7" * 32, "9" * 32, 901.0
    final_document = hashlib.sha256(
        f"{final_browser_context}:{final_target}:{final_clock.hex()}".encode()
    ).hexdigest()
    final_scope = replace(
        scope, turn=second, document=final_document, user_turn_ref=final_user,
        case_sha256=offers[1].case_sha256, rubric_sha256=offers[1].rubric_sha256,
        baseline_slot=offers[1].baseline_slot, blind_map_nonce=offers[1].blind_map_nonce,
        payload_sha256=hashlib.sha256(offers[1].message.encode()).hexdigest(),
    )
    if owner_local_mode:
        from ai_commerce.remote.cdp_doorbell import LocalChromeDoorbellAdapter
        # Same protected launch; successor has its own synthetic document.
        final_payload = {
            "schema_version": "TrainingDotOutcome.v1", "request_sha256": second.request_sha256,
            "reservation_id": second.reservation_id, "round_id": second.round_id,
            "artifacts": [{"artifact_ref": ref, "sha256": hashlib.sha256(data).hexdigest()}
                          for ref, data in zip(second.artifact_refs, arm_bytes, strict=True)],
            "grade_receipt_hint": None,
        }

        def read_final(script, knobs=None):
            if script == doorbell._DOCUMENT_CLOCK:
                return final_clock
            assert script == doorbell._DOT_ASSISTANT_RESEARCH
            assert knobs["expectedUserRef"] == final_user
            return dict(status="COMPLETE", userRef=final_user, assistantRef=final_assistant, directReply=True,
                        replyToRef=final_user, authorEvidence="DOT_MESSAGE_MARKED", text=json.dumps(final_payload))

        page = SimpleNamespace(url=args["dot_url"], evaluate=read_final)
        context = SimpleNamespace(pages=[page], new_cdp_session=lambda _: SimpleNamespace(
            send=lambda _m: {"targetInfo": {"type": "page", "url": args["dot_url"], "targetId": final_target,
                                            "browserContextId": final_browser_context}}, detach=lambda: None,
        ))
        browser = SimpleNamespace(contexts=[context], is_connected=lambda: True)
        adapter = LocalChromeDoorbellAdapter(allow_submit=False, send_only=True)
        final_observation = adapter.dot_decision_ui(**(args | dict(
            message=offers[1].message, document=final_document, expected_user_turn_ref=final_user, training_return=second,
            reserved_payload_sha256=final_scope.payload_sha256, _attached_browser=browser,
        )))
        assert final_observation.code == doorbell.LOCAL_UI_EXISTING_TURN_RECONCILED
        final_witness = final_observation.assistant_training
        final_body = owner_local.prepare_unsigned_grade(
            pilot=fresh_pilot, scope=final_scope, witness=final_witness, authority=authority,
            artifacts=arm_bytes, scores=(71, 93), critical_failure=False, receipt_id="a" * 64,
            issued_at=grade["issued_at"], expires_at=grade["expires_at"],
        )
        final_receipt = signed(json.loads(final_body.unsigned_body))

    def synthetic_send(**params):
        request, manifest = params["request"], params["manifest"]
        offset = len(attempts)
        assert offset < 2 and manifest == manifests[offset]
        assert params["offer"] is offers[offset]
        assert request.round_id == offers[offset].turn.round_id
        assert ledger.native_manifest(request.round_id) == manifest
        params["guard"]()
        params["revalidate_grant"]()
        exact = dict(round_id=request.round_id, manifest_sha256=manifest)
        doc = scope.document if offset == 0 else final_document
        user_ref = scope.user_turn_ref if offset == 0 else final_user
        assert ledger.fence_native_open(**exact)
        assert ledger.fence_native_stage(**exact, document=doc, prior_refs=args["prior_refs"])
        assert ledger.fence_native_click(**exact, document=doc)
        assert ledger.record_native_user(**exact, document=doc, user_ref=user_ref)
        attempts.append(request.case_ref)

    def exact_observe(_chrome, _health, received, **options):
        if options:
            assert options["owner_live_launch"].source_sha == source
            assert options["owner_live_launch"].launch_instance == instance
            assert options["owner_live_launch"].account_id == scope.account_id
        assert received.dot_url == args["dot_url"] and received.prior_refs == args["prior_refs"]
        if owner_local_mode and received.scope == final_scope:
            return final_witness, lambda: None, manifests[1]
        assert received.scope == scope
        return witness, lambda: None, manifests[0]

    with monkeypatch.context() as fake:
        from contextlib import contextmanager
        slots = set()
        completion = r._TrainingCompletionSlot()
        exact_grade = r._TrainingGradeInput(scope.turn.round_id, independent, arm_bytes)
        wrong_grade = r._TrainingGradeInput(next_round, independent, arm_bytes)
        assert not completion.publish(exact_grade)

        @contextmanager
        def slot(name=r._SUPERVISOR_MUTEX):
            assert name not in slots
            slots.add(name)
            try:
                yield
            finally:
                slots.remove(name)

        original_compose = r._compose_supervisor_chrome
        def compose(runtime, stopped, **kwargs):
            chrome = original_compose(runtime, stopped, **kwargs)
            fake.setattr(chrome.sender, "_owner_snapshot", lambda: ("OWNED", native))
            fake.setattr(chrome.sender, "_matches_owner", lambda *args: True)
            fake.setattr(chrome.sender, "_same_lifecycle", lambda *args: True)
            fake.setattr(chrome, "_lifecycle_snapshot", lambda: ("OWNED", None, False))
            return chrome

        def ordinary(chrome, health):
            if setup_flap:
                flap_ordinary.append(True)
            # Arrives strictly between Supervisor ticks, while holding the
            # same protected launch. No first proof -> slot cannot be armed.
            assert r._SUPERVISOR_TICK_MUTEX in slots
            if owner_local_mode and not start_events and not attempts:
                if delayed_ledger and ledger_stash.exists():
                    assert not ledger.database.exists()
                    ledger_stash.rename(ledger.database)
                assert ledger.active() is None and completion._read() is None
                ordinary_before_start.append(True)
                if delayed_start:
                    owner_start()
            if attempts == ["case-one"] and samples == []:
                if owner_local_mode:
                    # No signed file or grade is supplied. The source-owned
                    # branch observes the already witnessed original only.
                    precursor = r._admit_supervisor_training_first(
                        chrome, health, job, enrolled, run=r._decode_unique(protected.deployment["Run"]),
                        repository_root=protected.root, observe_original_only=True, require_owner_start=True,
                    )
                    assert type(precursor) is r._TrainingObservedOriginal
                    assert precursor.witness is witness and precursor.manifest_sha256 == manifests[0]
                    assert not hasattr(precursor.observation, "grade")
                    assert ledger.native_custody(scope.turn.round_id).fence == 3
                    assert attempts == ["case-one"] and completion._read() is None
                    # The source-owned reader ran under protected custody and
                    # found no grade yet. The benign fixture arrives after USER.
                    assert imports == [(False, False)]
                    directory = config.parent / owner_local._HANDOFF / scope.turn.round_id
                    directory.mkdir(mode=0o700, parents=True)
                    for name, data in zip(owner_local._ARMS, arm_bytes, strict=True):
                        (directory / name).write_bytes(data)
                    (directory / owner_local._RECEIPT).write_bytes(independent)
                else:
                    assert not completion.publish(wrong_grade)
                    assert completion.publish(exact_grade)
                    assert not completion.publish(exact_grade)
                samples.append("producer")
            if owner_local_mode and attempts == ["case-one", "case-two"] and samples == ["producer"]:
                assert imports == [(False, False), (False, True), (True, False)]
                directory = config.parent / owner_local._HANDOFF / second.round_id
                directory.mkdir(mode=0o700, parents=True)
                for name, data in zip(owner_local._ARMS, arm_bytes, strict=True):
                    (directory / name).write_bytes(data)
                (directory / owner_local._RECEIPT).write_bytes(final_receipt)
                samples.append("final-producer")
            return r.Result("HOLD", "PROJECT_DECISION_WAITING", health.evidence_type)

        def validate_launch(*args, **kwargs):
            actual = r._decode_unique(protected.deployment["Run"])
            assert actual["instance"] == instance and r._SUPERVISOR_TICK_MUTEX in slots
            instances.append(actual["instance"])
            return synthetic_send(**kwargs)

        fake.setattr(r, "_supervisor_slot", slot)
        fake.setattr(r, "_deployment_health", lambda *a, **k: (lambda *a, **k: None, lambda *a: None))
        fake.setattr(r, "_compose_supervisor_chrome", compose)
        fake.setattr(r._SupervisorChrome, "run_once", lambda c, **_: r.Result(
            "HOLD", "CHROME_OWNED", c.runtime.registration.evidence_type,
        ))
        fake.setattr(r, "_run_project_wake", ordinary)
        if setup_flap:
            def flap(*args):
                flap_attempts.append(True)
                raise r.RuntimeHold("TRAINING_PRIVATE_PILOT_INCOMPLETE" if len(flap_attempts)%2 else
                                    "TRAINING_PRIVATE_INPUT_UNVERIFIED")
            fake.setattr(r, "_compose_training_owner_from_protected_pins", flap)
        fake.setattr(r, "_private_identity", lambda *args: sid)
        fake.setattr(r, "_owned_chrome_process", lambda *args: ("generation", 10))
        fake.setattr(r, "_check_project_browser_generation", lambda *args, **kw: 10)
        fake.setattr(r, "_same_project_browser", lambda *args: True)
        fake.setattr(r, "_observe_supervisor_training_grade", exact_observe)
        fake.setattr(training_native_send, "send_first_reserved_training", validate_launch)
        read_private = owner_local.read_owner_training_completion

        def observed_read(**opts):
            final = opts["final"]
            assert r._SUPERVISOR_TICK_MUTEX in slots and attempts == (
                ["case-one", "case-two"] if final else ["case-one"]
            )
            assert opts["launch"].launch_instance == instance
            assert opts["manifests"] == manifests and opts["offer"] is offers[int(final)]
            data = read_private(**opts)
            imports.append((final, data is not None))
            return data

        fake.setattr(owner_local, "read_owner_training_completion", observed_read)
        if owner_local_mode:
            from ai_commerce.learning.training_admission import TrainingLaunchBinding
            from time import time
            # This synthetic owner deliberately Start-authorizes the exact
            # current Run. Loading the source composition alone never starts.
            if not never_start:
                ledger.set_paused(True)
            fake.setattr(owner_local, "_native_no_delete_supported", lambda: True)
            from contextlib import nullcontext
            fake.setattr(owner_local, "windows_training_verifier_custody",
                         lambda path, digest: nullcontext(path))

            def owner_start():
                assert not start_events and not attempts and ledger.active() is None
                assert owner_local.set_owner_training_paused(
                    config=config, repository_root=protected.root,
                    launch=TrainingLaunchBinding(source, instance, sid, scope.account_id, route,
                                                 scope.dot_target_sha256),
                    enrollment=enrolled, grader=authority, manifests=manifests, grant=grant,
                    paused=False, expected_paused=True, revalidate_owner=lambda: None, now=lambda: int(time()),
                )
                start_events.append(True)

            if delayed_ledger:
                ledger.database.rename(ledger_stash)
            if not (delayed_start or never_start):
                owner_start()
        options = (dict(_training_owner_local=r._TrainingOwnerLocalComposition(job, enrolled))
                   if owner_local_mode else {} if default_off or setup_flap else
                   dict(_training_first_job=job, _training_owner_enrollment=enrolled,
                        _training_completion=completion))
        r.run_supervisor(config, protected.root, max_ticks=12 if delayed_start else 5 if never_start else 10 if owner_local_mode else 5, idle_seconds=1, _deployment=deployment, **options)
        if setup_flap:
            assert len(flap_attempts) >= 3 and len(flap_ordinary) >= 3
            assert attempts == imports == samples == [] and ledger.active() is None
            return
        if never_start:
            assert not start_events and len(ordinary_before_start) >= 2
            assert attempts == imports == samples == [] and ledger.active() is None
            return
        if delayed_start:
            assert start_events == [True] and ordinary_before_start == [True]
        if default_off:
            assert attempts == imports == samples == [] and ledger.active() is None
            return
        assert imports == ([(False, False), (False, True), (True, False), (True, True)] if owner_local_mode else [])
        assert samples == (["producer", "final-producer"] if owner_local_mode else ["producer"])
        assert attempts == ["case-one", "case-two"]
        assert instances == [instance, instance]
        assert ledger.active() == (None if owner_local_mode else next_round)
        assert completion._read() is None and not completion.publish(exact_grade)


def test_owner_training_binding_uses_live_run_and_never_substitutes_account():
    from types import SimpleNamespace as NS

    from ai_commerce.wakehub_runtime import runner as r

    binding = NS(route_id="decision-project", generation=11)
    registration = NS(source_sha="a" * 40, project_only=True, binding=binding)
    runtime = NS(registration=registration, project=NS(account_id="exact-account"),
                 principal="S-1-5-21-100")
    custody_reads = []
    chrome = NS(runtime=runtime, _training_live_run=("b" * 40, "expected-instance"),
                _operational_custody=lambda: custody_reads.append(True))

    launch = r._owner_training_launch(chrome, "d" * 64)
    assert launch.source_sha == "b" * 40
    assert launch.launch_instance == "expected-instance"
    assert launch.account_id == "exact-account"
    assert launch.route_generation == 11
    assert runtime.registration.source_sha == "a" * 40
    assert custody_reads == [True]

    runtime.project.account_id = None
    with pytest.raises(r.RuntimeHold, match="TRAINING_NATIVE_ACCOUNT_OR_RUN_UNVERIFIED"):
        r._owner_training_launch(chrome, "d" * 64)
    runtime.project.account_id = "exact-account"
    chrome._training_live_run = None
    with pytest.raises(r.RuntimeHold, match="TRAINING_NATIVE_ACCOUNT_OR_RUN_UNVERIFIED"):
        r._owner_training_launch(chrome, "d" * 64)
    assert custody_reads == [True]


def test_installed_protected_training_does_not_dispatch_without_enrolled_producer(
    synthetic_project_activation, monkeypatch,
):
    """The actual scheduled composition holds before first reserve/USER."""
    from contextlib import contextmanager
    from ai_commerce.wakehub_runtime import runner as r

    native = synthetic_project_activation
    assert native.activate() == r._PROJECT_ACTIVATED
    configured = json.loads(native.config.read_bytes())
    configured[r._PROJECT_WAKE]["account_id"] = "fixture-literal-account"
    configured[r._TRAINING_OWNER_SETUP_CONFIG] = dict(
        schema="TrainingOwnerSetupPins.v1", owner_principal="training-owner-fixture", owner_policy_sha256="1"*64,
        grader_principal="training-grader-hostops-01", grader_policy_sha256="2"*64, verifier_sha256="3"*64,
    )
    native.config.write_text(json.dumps(configured))
    config_pin, _ = r._deployment_config(native.config, native.root, native.owner)
    live = dict(source_sha="a"*40, source_digest="b"*64, config_digest=config_pin, desktop=native.desktop,
                session=native.owner[1], sid=native.owner[2], config=str(native.config), nonce="c"*32,
                comment=23, instance="87654321-1234-abcd-4321-0123456789ab")
    native.deployment["Run"] = json.dumps(live)
    slots, statuses, ordinary, composed = set(), [], [], []
    @contextmanager
    def slot(name=r._SUPERVISOR_MUTEX):
        assert name not in slots
        slots.add(name)
        try:
            yield
        finally:
            slots.remove(name)
    def composition(ctx, root):
        assert root == native.root and ctx._operational_custody is not None
        ctx._operational_custody()
        composed.append(True)
        # Model verified owner setup (not grader enrollment); never sign
        # or persist a grant in this no-effect gate fixture.
        return r._TrainingOwnerLocalComposition(object(), object())
    actual_tick = r._protected_operational_tick
    def observed_tick(*args):
        result = actual_tick(*args)
        statuses.append(result.code)
        return result
    def ordinary_tick(_ctx, health):
        ordinary.append(health.code)
        return r.Result("HOLD", "PROJECT_DECISION_WAITING", health.evidence_type)
    def forbidden(*args, **kwargs):
        pytest.fail("no eligible producer: first reservation/sender must not run")
    monkeypatch.setattr(r, "_supervisor_slot", slot)
    monkeypatch.setattr(r, "_deployment_health", lambda *a, **k: (lambda *a, **k: None, lambda *a: None))
    monkeypatch.setattr(r._SupervisorChrome, "run_once", lambda ctx, **kw: r.Result(
        "HOLD", "CHROME_OWNED", ctx.runtime.registration.evidence_type,
    ))
    monkeypatch.setattr(r, "_compose_training_owner_from_protected_pins", composition)
    monkeypatch.setattr(r, "_admit_supervisor_training_first", forbidden)
    monkeypatch.setattr(r, "_protected_operational_tick", observed_tick)
    monkeypatch.setattr(r, "_run_project_wake", ordinary_tick)
    r.run_supervisor(native.config, native.root, max_ticks=3, idle_seconds=1, _deployment=live)
    assert composed and statuses.count("TRAINING_NATIVE_GRADER_PRODUCER_UNVERIFIED") == 1
    assert ordinary == ["CHROME_OWNED"] * 2 and not slots


@pytest.mark.parametrize("final_result", [("GRADE_ACCEPTED", "TRAINING_FINAL_GRADE_ACCEPTED_PAUSED"),
                                           ("UNKNOWN_EFFECT", "TRAINING_FINAL_PAUSE_UNKNOWN_READBACK")])
def test_installed_room_tick_runs_two_receipts_then_stops(synthetic_project_activation, monkeypatch, final_result):
    """Real protected tick scheduling; browser, ACL and signer are synthetic boundaries."""
    from contextlib import contextmanager
    from ai_commerce.learning import training_operator_owner as operator
    from ai_commerce.wakehub_runtime import runner as r

    native = synthetic_project_activation
    assert native.activate() == r._PROJECT_ACTIVATED
    raw = json.loads(native.config.read_bytes())
    raw[r._TRAINING_OWNER_SETUP_CONFIG] = dict(
        schema="TrainingOwnerSetupPins.v1", owner_principal="training-owner-fixture", owner_policy_sha256="1"*64,
        grader_principal="training-grader-hostops-01", grader_policy_sha256="2"*64, verifier_sha256="3"*64,
    )
    native.config.write_text(json.dumps(raw))
    config_pin, _ = r._deployment_config(native.config, native.root, native.owner)
    live = dict(source_sha="a"*40, source_digest="b"*64, config_digest=config_pin, desktop=native.desktop,
                session=native.owner[1], sid=native.owner[2], config=str(native.config), nonce="c"*32,
                comment=23, instance="87654321-1234-abcd-4321-0123456789ab")
    native.deployment["Run"] = json.dumps(live)
    room = doorbell.TrainingRoomTurnScope(
        doorbell.A03OwnerRoomAnchor(doorbell._OWNER_DOT_URL_SHA256, "Sentinel_"+"1"*32,"2"*64,"3"*64),
        "4"*64,"a"*40,
    )
    def offer(i):
        turn = doorbell.TrainingDotReturn(str(i)*64,"5"*64,str(i)*64,("6"*64,"7"*64),2)
        return r._TrainingRoundOffer(turn, "fixture", str(i)*64,"9"*64,0,"8"*64,1)
    seen, slots, available, waiting = [], set(), set(), set()
    pinned = object()
    job = r._TrainingFirstSendJob("pilot",(),(offer(1),offer(2)),object(),"exact room",
                                 b"synthetic never signed",room, pinned, object())
    comp = r._TrainingOwnerLocalComposition(job,object(),object(),job.room_loaded,pinned)
    evidence = "GITHUB_AUTHENTICATED"

    @contextmanager
    def slot(name=r._SUPERVISOR_MUTEX):
        assert name not in slots
        slots.add(name)
        try:
            yield
        finally:
            slots.remove(name)

    def preload(ctx, root):
        assert root == native.root and ctx._operational_custody is not None
        ctx._operational_custody()
        seen.append("start-custody")
        return comp

    def ingress(ctx, health, actual_job, enrol, **opts):
        assert r._SUPERVISOR_TICK_MUTEX in slots and actual_job is job and opts.get("require_owner_start")
        final = bool(opts.get("final_grade_only"))
        n = 2 if final else 1
        if opts.get("observe_original_only"):
            seen.append(f"witness-{n}")
            return r._TrainingObservedOriginal(n, None, "a"*64, lambda:None)
        if (completion_slot := opts.get("owner_local_completion")) is not None:
            assert n in available, "Room must not invoke the legacy completion read before its receipt"
            seen.append(f"readback-{n}")
            assert completion_slot.publish(r._TrainingGradeInput(str(n)*64,b"grade",(b"a",b"b")))
            return r.Result("WAIT","TRAINING_PRIVATE_ARTIFACTS_READY",evidence)
        if "original_grade" not in opts:
            seen.append("user-1")
            return r.Result("UI_TURN_OBSERVED","TRAINING_NATIVE_USER_OBSERVED",evidence)
        seen.append(f"grade-{n}")
        if final:
            return r.Result(*final_result, evidence)
        seen.append("user-2")
        return r.Result("UI_TURN_OBSERVED","TRAINING_NATIVE_USER_OBSERVED",evidence)

    def feed(*args, final):
        assert r._SUPERVISOR_TICK_MUTEX in slots and args[-1].observation == (2 if final else 1)
        assert args[4] is pinned
        n = 2 if final else 1
        assert n not in available
        if n not in waiting:
            waiting.add(n)
            seen.append(f"wait-{n}")
            return "WAIT"
        available.add(n)
        seen.append(f"receipt-last-{n}")
        return "READY"

    def ordinary(*args):
        seen.append("ordinary")
        return r.Result("HOLD","PROJECT_DECISION_WAITING",evidence)

    monkeypatch.setattr(r, "_supervisor_slot", slot)
    monkeypatch.setattr(r, "_deployment_health", lambda *a, **k: (lambda *a, **k: None, lambda *a: None))
    monkeypatch.setattr(r._SupervisorChrome, "run_once", lambda ctx, **kw: r.Result("HOLD","CHROME_OWNED",evidence))
    monkeypatch.setattr(r, "_compose_training_owner_from_protected_pins", preload)
    monkeypatch.setattr(r, "_admit_supervisor_training_first", ingress)
    monkeypatch.setattr(operator, "feed_incumbent_room_grade", feed)
    monkeypatch.setattr(r, "_run_project_wake", ordinary)
    r.run_supervisor(native.config, native.root, max_ticks=10, idle_seconds=1, _deployment=live)
    assert seen[:17] == [
        "start-custody", "user-1", "witness-1", "wait-1", "ordinary",
        "witness-1", "receipt-last-1", "readback-1", "grade-1", "user-2",
        "witness-2", "wait-2", "ordinary",
        "witness-2", "receipt-last-2", "readback-2", "grade-2",
    ]
    assert seen[17:] and set(seen[17:]) == {"ordinary"}
    assert not slots
