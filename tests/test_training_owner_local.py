"""Owner-local artifact and control adapters, portable offline tests only."""
import base64
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import os
import time
from pathlib import Path
import shutil
import subprocess
import sqlite3
import pytest

from ai_commerce.hostops_v3.contract import canonical
from ai_commerce.learning import training_owner_local as local
from ai_commerce.learning.training_admission import TrainingLaunchBinding, TrainingOwnerEnrollment
from ai_commerce.learning.training_grade import TrainingGradeAuthority, GRADE_NAMESPACE
from ai_commerce.learning.training_v2 import TrainingLedger
from ai_commerce.remote.cdp_doorbell import TrainingDotReturn
from ai_commerce.wakehub_runtime import runner as r


@pytest.fixture(autouse=True)
def offline_verifier_custody(monkeypatch):
    @contextmanager
    def custody(path, digest):
        yield path
    monkeypatch.setattr(local, "windows_training_verifier_custody", custody)


@pytest.fixture()
def owner_local(tmp_path, monkeypatch):
    available = shutil.which("ssh-keygen")
    if not available:
        pytest.skip("OpenSSH required for signed offline fixture")
    executable = Path(available).resolve()
    exe_pin = hashlib.sha256(executable.read_bytes()).hexdigest()
    principals = ("training-owner-fixture", "training-grader-fixture")
    policies = []
    keys = []
    for i, principal in enumerate(principals):
        key = tmp_path / f"temp-key-{i}"
        subprocess.run([str(executable), "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        public = key.with_suffix(".pub").read_text().split()[:2]
        policy = tmp_path / f"policy-{i}"
        policy.write_bytes((" ".join([principal, *public]) + "\n").encode("ascii"))
        policies.append((policy, hashlib.sha256(policy.read_bytes()).hexdigest()))
        keys.append(key)

    def sign(body, i, namespace):
        result = subprocess.run([str(executable), "-Y", "sign", "-f", str(keys[i]), "-n", namespace],
                                capture_output=True, check=True, input=canonical(body))
        return canonical({"body": body, "signature_b64": base64.b64encode(result.stdout).decode("ascii")})

    sid = "S-1-5-21-11-22-33-1000"
    monkeypatch.setattr(r, "_private_identity", lambda path: sid)
    monkeypatch.setattr(local, "_native_no_delete_supported", lambda: True)
    private = tmp_path / "owner-values"
    repo = tmp_path / "source-checkout"
    private.mkdir(mode=0o700)
    repo.mkdir()
    config = private / "runtime-config.json"
    config.write_text("{}")
    launch = TrainingLaunchBinding(
        "a" * 40, "12345678-aaaa-bbbb-cccc-1234567890ab", sid, "owner-account", 7, "f" * 64,
    )
    enrollment = TrainingOwnerEnrollment(principals[0], *policies[0], executable, exe_pin,
                                         principals[1], policies[1][1])
    grader = TrainingGradeAuthority(principals[1], *policies[1], executable, exe_pin)
    first, second = "1" * 64, "2" * 64
    now = int(time.time())
    grant_body = {
        "schema": "TrainingNativeOwnerAdmission.v1", "owner_principal": principals[0],
        "issued_at": now - 20, "expires_at": now + 200,
        "binding": {"source_sha": launch.source_sha, "launch_instance": launch.launch_instance,
                    "windows_sid": sid, "account_id": launch.account_id, "route_id": "decision-project",
                    "route_generation": launch.route_generation, "dot_target_sha256": launch.dot_target_sha256,
                    "manifests": [first, second], "grader_principal": principals[1],
                    "grader_policy_sha256": policies[1][1]},
    }
    exact_grant = sign(grant_body, 0, "training-v2-owner-admission@ai-commerce")
    guards = []
    common = dict(config=config, repository_root=repo, launch=launch, enrollment=enrollment, grader=grader,
                  manifests=(first, second), grant=exact_grant,
                  revalidate_owner=lambda: guards.append(True), now=lambda: now)
    ledger = TrainingLedger(private / local._LEDGER)
    ledger.set_paused(True)
    expected = TrainingDotReturn("3" * 64, "4" * 64, "5" * 64, ("6" * 64, "7" * 64))
    offer = r._TrainingRoundOffer(expected, expected.request_manifest(), "8" * 64, "9" * 64,
                                  0, "a" * 64, now - 10)
    round_dir = private / local._HANDOFF / expected.round_id
    round_dir.mkdir(mode=0o700, parents=True)
    a, b = b"learner arm A", b"learner arm B"
    doc, user = "b" * 64, "Sentinel_" + "c" * 32
    body = {
        "schema": "TrainingIndependentGrade.v1", "grader_principal": principals[1], "receipt_id": "d" * 64,
        "issued_at": now, "expires_at": now + 60, "scores": [70, 91], "critical_failure": False,
        "binding": {"round_id": expected.round_id, "source_sha": launch.source_sha,
                    "request_sha256": expected.request_sha256, "reservation_id": expected.reservation_id,
                    "account_id": launch.account_id, "dot_target_sha256": launch.dot_target_sha256,
                    "payload_sha256": hashlib.sha256(offer.message.encode()).hexdigest(),
                    "document": doc, "user_turn_ref": user,
                    "artifacts": [{"artifact_ref": ref, "sha256": hashlib.sha256(data).hexdigest()}
                                  for ref, data in zip(expected.artifact_refs, (a, b), strict=True)]},
    }
    return locals()


def test_pause_is_exact_grant_and_never_reserves(owner_local):
    x = owner_local
    with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
        local.set_owner_training_paused(**(x["common"] | {"launch": replace(x["launch"], route_generation=8)}),
                                        paused=False, expected_paused=True)
    assert not x["ledger"].reserve(round_id=x["expected"].round_id, variant="v", rubric="r")
    local.set_owner_training_paused(**x["common"], paused=False, expected_paused=True)
    assert x["ledger"].active() is None
    kwargs = dict(round_id=x["expected"].round_id, manifest_sha256=x["first"])
    assert x["ledger"].reserve(round_id=kwargs["round_id"], variant="v", rubric="r",
                               native_manifest_sha256=kwargs["manifest_sha256"])
    assert x["ledger"].fence_native_open(**kwargs)
    local.set_owner_training_paused(**x["common"], paused=True, expected_paused=False)
    assert not x["ledger"].fence_native_stage(**kwargs, document=x["doc"], prior_refs=())
    local.set_owner_training_paused(**x["common"], paused=False, expected_paused=True)
    assert not x["ledger"].fence_native_open(**kwargs)  # unknown original is not restarted
    assert x["ledger"].native_custody(kwargs["round_id"]).fence == 1


def test_only_signed_exact_original_and_real_ordered_bytes_can_enter_slot(owner_local):
    x = owner_local
    paths = [x["round_dir"] / name for name in (local._RECEIPT, *local._ARMS)]
    raw = x["sign"](x["body"], 1, GRADE_NAMESPACE)
    paths[0].write_bytes(raw)
    def read(**overrides):
        return local.read_owner_training_completion(**(x["common"] | overrides), offer=x["offer"])
    assert read() is None  # no reservation or actual USER, despite valid signed receipt
    local.set_owner_training_paused(**x["common"], paused=False, expected_paused=True)
    kwargs = dict(round_id=x["expected"].round_id, manifest_sha256=x["first"])
    assert x["ledger"].reserve(round_id=kwargs["round_id"], variant="v", rubric="r",
                               native_manifest_sha256=kwargs["manifest_sha256"])
    assert x["ledger"].fence_native_open(**kwargs)
    assert x["ledger"].fence_native_stage(**kwargs, document=x["doc"], prior_refs=())
    assert x["ledger"].fence_native_click(**kwargs, document=x["doc"])
    assert read() is None  # fenced click alone not a successful send
    assert x["ledger"].record_native_user(**kwargs, document=x["doc"], user_ref=x["user"])
    with pytest.raises(local.TrainingReceiptReadbackOnly, match="^TRAINING_PRIVATE_ARTIFACTS_PARTIAL_READBACK_ONLY$"):
        read()  # receipt observed before arms: preserve evidence as readback only
    paths[1].write_bytes(x["b"])
    paths[2].write_bytes(x["a"])
    with pytest.raises(ValueError, match="TRAINING_PRIVATE_INPUT_UNVERIFIED"):
        read()
    paths[1].write_bytes(x["a"])
    paths[2].write_bytes(x["b"])
    exact = read()
    slot = r._TrainingCompletionSlot()
    assert not slot.publish(exact)
    assert slot._after_original_user(x["expected"].round_id)
    assert slot.publish(exact) and slot._read() == exact and not slot.publish(exact)
    assert exact.grade == raw and exact.artifacts == (x["a"], x["b"])
    paths[0].write_bytes(x["sign"](x["body"], 0, GRADE_NAMESPACE))
    with pytest.raises(ValueError, match="TRAINING_PRIVATE_INPUT_UNVERIFIED"):
        read()
    paths[0].write_bytes(raw)

    checks = []
    def tear_receipt():
        checks.append(1)
        if len(checks) == 2:
            paths[0].write_bytes(b"replaced while reading the real files")
    with pytest.raises(ValueError, match="TRAINING_PRIVATE_INPUT_UNVERIFIED"):
        read(revalidate_owner=tear_receipt)
    paths[0].write_bytes(raw)
    paths[2].unlink()
    try:
        paths[2].symlink_to(paths[1])
    except OSError:
        pytest.skip("test host does not support creating symlinks")
    with pytest.raises(ValueError, match="TRAINING_PRIVATE_INPUT_UNVERIFIED"):
        read()
    assert x["ledger"].active() == x["expected"].round_id


def test_control_busy_expiry_file_swap_and_unknown_are_never_replayed(owner_local, monkeypatch):
    x = owner_local
    def start(**extra):
        return local.set_owner_training_paused(**(x["common"] | extra), paused=False, expected_paused=True)

    dbpath = x["ledger"].database
    params = dict(config=x["config"], repository_root=x["repo"], sid=x["sid"],
                  revalidate_owner=lambda: None)
    with sqlite3.connect(dbpath) as busy:
        busy.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="TRAINING_PRIVATE_CONTROL_BUSY_NO_EFFECT"):
            start()
    assert local.read_owner_training_pause(**params)
    moments = iter((x["now"], x["grant_body"]["expires_at"]))
    with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
        start(now=lambda: next(moments))
    assert local.read_owner_training_pause(**params)

    replacement = TrainingLedger(dbpath.with_suffix(".new"))
    replacement.set_paused(True)
    backup = dbpath.with_suffix(".original")
    checks = []
    def replace_target():
        checks.append(True)
        if len(checks) == 2:
            dbpath.replace(backup)
            replacement.database.replace(dbpath)
    if os.name == "nt":
        # A native no-delete handle must prevent even the first rename.
        # Do not retry it or construct another target after the OS denial.
        with pytest.raises(OSError) as denied:
            start(revalidate_owner=replace_target)
        assert denied.value.winerror == 32 and not backup.exists()
        untouched_path = dbpath
    else:
        # The portable fixture has no native no-delete handle; the
        # independent same-file identity check must still reject the change.
        with pytest.raises(ValueError, match="TRAINING_PRIVATE_INPUT_UNVERIFIED"):
            start(revalidate_owner=replace_target)
        untouched_path = backup
    assert checks == [True, True] and local.read_owner_training_pause(**params)
    with sqlite3.connect(untouched_path) as untouched:
        assert untouched.execute("SELECT paused FROM training_control").fetchone() == (1,)

    connect = sqlite3.connect
    class CommitResponseDropped:
        def __init__(self, db):
            self.db = db
        def __getattr__(self, field):
            return getattr(self.db, field)
        def commit(self):
            self.db.commit()
            raise sqlite3.OperationalError("test: response unavailable")
    with monkeypatch.context() as interrupted:
        interrupted.setattr(sqlite3, "connect", lambda *args, **kw: CommitResponseDropped(connect(*args, **kw)))
        with pytest.raises(ValueError, match="TRAINING_PRIVATE_CONTROL_UNKNOWN_READBACK"):
            start()
    assert local.read_owner_training_pause(**params) is False


def test_expired_start_grant_does_not_block_existing_protected_owner_pause(owner_local, monkeypatch):
    from types import SimpleNamespace
    x = owner_local
    assert local.set_owner_training_paused(**x["common"], paused=False, expected_paused=True)
    launch = x["launch"]
    runtime = SimpleNamespace(
        principal=x["sid"], path=x["config"], chrome_lifecycle="running",
        registration=SimpleNamespace(project_only=True, source_sha=launch.source_sha,
                                     binding=SimpleNamespace(generation=launch.route_generation,
                                                             route_id="decision-project")),
        project=SimpleNamespace(account_id=launch.account_id),
    )
    chrome = r._SupervisorChrome(runtime=runtime, sender=None, config={}, stop=lambda: False)
    proof = []
    chrome._operational_custody = lambda: proof.append(True)
    current_run = {"instance": launch.launch_instance, "source_sha": launch.source_sha, "sid": x["sid"]}
    monkeypatch.setattr(r, "_supervisor_deployment_value", lambda key: canonical(current_run).decode())
    monkeypatch.setattr(r, "_read_runtime_config", lambda *args: runtime)
    with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
        local.set_owner_training_paused(**(x["common"] | {"now": lambda: x["now"] + 1000}),
                                        paused=True, expected_paused=False)
    with pytest.raises(ValueError, match="TRAINING_PRIVATE_INPUT_UNVERIFIED"):
        local.mirror_existing_protected_pause(chrome=chrome, launch=launch, repository_root=x["repo"])
    runtime.chrome_lifecycle = "paused"
    with pytest.raises(ValueError, match="TRAINING_PRIVATE_INPUT_UNVERIFIED"):
        local.mirror_existing_protected_pause(chrome=chrome, repository_root=x["repo"],
                                              launch=replace(launch, route_generation=99))
    assert local.mirror_existing_protected_pause(chrome=chrome, launch=launch, repository_root=x["repo"])
    assert not local.mirror_existing_protected_pause(chrome=chrome, launch=launch, repository_root=x["repo"])
    assert len(proof) >= 6


@pytest.mark.parametrize("final_fault", ["none", "pause_failure", "readback_failure"])
def test_real_validator_first_feed_then_final_grade_and_no_third(owner_local, monkeypatch, final_fault):
    import json
    from types import SimpleNamespace
    from ai_commerce.learning.training_grade import (
        TrainingGradeScope, accept_supervisor_training_grade, accept_supervisor_training_final_grade,
        native_manifest_sha256, resume_supervisor_training_successor,
    )
    from ai_commerce.learning.training_pilot import Round, Step, TrainingPilot
    from ai_commerce.remote import cdp_doorbell as doorbell
    from ai_commerce.remote.conversation_binding import ResolvedBinding

    x = owner_local
    ledger = x["ledger"]
    sent = []
    pilot = TrainingPilot(ledger, pilot_id="follow-on-two-round-proof", rounds=(
        Round("round-one", "variant", "rubric", "case-a", 1),
        Round("round-two", "variant", "rubric", "case-b", 1),
    ), send=sent.append)
    launch = x["launch"]
    url = f"https://chatgpt.com/dots/{'1' * 64}~{'2' * 32}"
    dot = hashlib.sha256(url.encode()).hexdigest()
    launch = replace(launch, dot_target_sha256=dot)
    monkeypatch.setattr(doorbell, "_OWNER_DOT_URL_SHA256", dot)
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    adapter = doorbell.LocalChromeDoorbellAdapter(allow_submit=False, send_only=True)
    binding = ResolvedBinding(route_id="decision-project", generation=launch.route_generation,
                              chat_url=url, cdp_endpoint="http://127.0.0.1:9444")
    arms = (b"blind candidate one", b"blind candidate two")
    digest = tuple(hashlib.sha256(v).hexdigest() for v in arms)
    rounds = []

    for idx, request in enumerate(pilot._requests):
        turn = TrainingDotReturn("a" * 64, "b" * 64, request.round_id, ("c" * 64, "d" * 64))
        payload = {"schema_version": "TrainingDotOutcome.v1", "request_sha256": turn.request_sha256,
                   "reservation_id": turn.reservation_id, "round_id": turn.round_id,
                   "artifacts": [{"artifact_ref": ref, "sha256": value}
                                 for ref, value in zip(turn.artifact_refs, digest)], "grade_receipt_hint": None}
        user = f"Sentinel_{('1' if not idx else '4') * 32}"
        assistant = f"Sentinel_{('2' if not idx else '5') * 32}"
        prev = f"Sentinel_{'3' * 32}"
        clock, ctx, target = 900.0 + idx, "9" * 32, "8" * 32
        document = hashlib.sha256(f"{ctx}:{target}:{clock.hex()}".encode()).hexdigest()

        def evaluate(script, _value=None):
            if script == doorbell._DOCUMENT_CLOCK:
                return clock
            assert script == doorbell._DOT_ASSISTANT_RESEARCH
            return {"status": "COMPLETE", "userRef": user, "assistantRef": assistant,
                    "directReply": True, "replyToRef": user, "authorEvidence": "DOT_MESSAGE_MARKED",
                    "text": json.dumps(payload)}

        page = SimpleNamespace(url=url, evaluate=evaluate)
        ctx_browser = SimpleNamespace(pages=[page], new_cdp_session=lambda _page: SimpleNamespace(
            send=lambda _m: {"targetInfo": {"type": "page", "url": url, "targetId": target,
                                            "browserContextId": ctx}}, detach=lambda: None,
        ))
        browser = SimpleNamespace(contexts=[ctx_browser], is_connected=lambda: True)
        message = turn.request_manifest()
        payload_sha256 = hashlib.sha256(message.encode()).hexdigest()
        observed = adapter.dot_decision_ui(
            binding=binding, dot_url=url, message=message, revalidate=lambda: None,
            observe=True, document=document, prior_refs=(prev,), expected_dot_sha256=dot,
            expected_user_turn_ref=user, account_id=launch.account_id, training_return=turn,
            reserved_payload_sha256=payload_sha256, _attached_browser=browser,
        )
        assert observed.code == doorbell.LOCAL_UI_EXISTING_TURN_RECONCILED
        witness = observed.assistant_training
        scope = TrainingGradeScope(turn, launch.source_sha, "e" * 64, "f" * 64, 0, "8" * 64,
                                   payload_sha256, dot, launch.account_id, document, user, x["now"] - 10)
        manifest = native_manifest_sha256(
            turn, source_sha=launch.source_sha, case_sha256=scope.case_sha256,
            rubric_sha256=scope.rubric_sha256, payload_sha256=payload_sha256, dot_target_sha256=dot,
            account_id=launch.account_id, route_generation=launch.route_generation,
            blind_map_sha256=scope.blind_mapping_sha256(), not_before=scope.not_before, authority=x["grader"],
        )
        grade = {
            "schema": "TrainingIndependentGrade.v1", "grader_principal": x["grader"].principal,
            "receipt_id": ("6" if not idx else "7") * 64, "issued_at": x["now"], "expires_at": x["now"] + 100,
            "scores": [70, 91], "critical_failure": False,
            "binding": {"source_sha": launch.source_sha, "round_id": request.round_id,
                        "case_ref": request.case_ref, "case_sha256": scope.case_sha256,
                        "rubric": request.rubric, "rubric_sha256": scope.rubric_sha256,
                        "blind_mapping_sha256": scope.blind_mapping_sha256(), "request_sha256": turn.request_sha256,
                        "reservation_id": turn.reservation_id, "payload_sha256": payload_sha256,
                        "dot_target_sha256": dot, "account_id": launch.account_id, "document": document,
                        "user_turn_ref": user, "assistant_turn_ref": assistant,
                        "assistant_sha256": witness.assistant_sha256, "artifacts": payload["artifacts"]},
        }
        offers = r._TrainingRoundOffer(turn, message, scope.case_sha256, scope.rubric_sha256,
                                       scope.baseline_slot, scope.blind_map_nonce, scope.not_before)
        rounds.append((request, scope, witness, manifest, offers, x["sign"](grade, 1, GRADE_NAMESPACE)))

    manifests = tuple(item[3] for item in rounds)
    grant_body = x["grant_body"] | {"binding": x["grant_body"]["binding"] | {
        "dot_target_sha256": dot, "manifests": list(manifests)}}
    common = x["common"] | {"launch": launch, "manifests": manifests,
                           "grant": x["sign"](grant_body, 0, "training-v2-owner-admission@ai-commerce")}
    assert local.set_owner_training_paused(**common, paused=False, expected_paused=True)
    # Exact current admission is attached to the actual protected native ledger.
    bound = TrainingLedger(ledger.database, owner_start_grant_sha256=hashlib.sha256(common["grant"]).hexdigest())
    pilot = TrainingPilot(bound, pilot_id="follow-on-two-round-proof", rounds=pilot._rounds, send=sent.append)
    assert pilot.start(native_manifest_sha256=manifests[0]) is Step.AWAITING_GRADE

    def capture(index):
        request, scope, *_ = rounds[index]
        addr = dict(round_id=request.round_id, manifest_sha256=manifests[index])
        assert ledger.fence_native_open(**addr)
        assert ledger.fence_native_stage(**addr, document=scope.document, prior_refs=())
        assert ledger.fence_native_click(**addr, document=scope.document)
        assert ledger.record_native_user(**addr, document=scope.document, user_ref=scope.user_turn_ref)

    capture(0)
    original, scope, witness, manifest, offer, grade = rounds[0]
    folder = x["config"].parent / local._HANDOFF / original.round_id
    folder.mkdir(mode=0o700, parents=True)
    for name, data in zip((*local._ARMS, local._RECEIPT), (*arms, grade), strict=True):
        (folder / name).write_bytes(data)
    ready = local.read_owner_training_completion(**common, offer=offer)
    assert ready.artifacts == arms
    grade_args = dict(witness=witness, scope=scope, authority=x["grader"],
                      artifacts=ready.artifacts, revalidate=lambda: None)
    assert accept_supervisor_training_grade(
        pilot, ready.grade, manifest_sha256=manifest, **grade_args,
    ) is Step.GRADE_ACCEPTED
    pause_args = {k: common[k] for k in ("config", "repository_root", "revalidate_owner")} | {"sid": launch.windows_sid}
    assert not local.read_owner_training_pause(**pause_args)
    assert local.read_owner_training_started(**common)
    assert resume_supervisor_training_successor(
        pilot, ready.grade, route_generation=launch.route_generation, successor_manifest_sha256=manifests[1],
        **grade_args,
    ) is Step.AWAITING_GRADE
    capture(1)
    _, scope, witness, manifest, _, grade = rounds[1]
    final_args = dict(witness=witness, scope=scope, authority=x["grader"], artifacts=arms, revalidate=lambda: None)
    with local._owner_ledger(x["config"], x["repo"], launch.windows_sid, mutation=True) as (_, same_file):
        pause_proof = dict(same_file=same_file, readback_guard=lambda: None)
        assert accept_supervisor_training_final_grade(
            pilot, grade[:-1], manifests=manifests, **final_args, **pause_proof,
        ) is Step.GRADE_REJECTED
        assert accept_supervisor_training_final_grade(
            pilot, grade, manifests=(manifests[0], "a" * 64), **final_args, **pause_proof,
        ) is Step.GRADE_REJECTED
        stale = TrainingPilot(TrainingLedger(ledger.database, owner_start_grant_sha256="f" * 64),
                              pilot_id="follow-on-two-round-proof", rounds=pilot._rounds, send=sent.append)
        assert accept_supervisor_training_final_grade(
            stale, grade, manifests=manifests, **final_args, **pause_proof,
        ) is Step.GRADE_REJECTED
        assert not local.read_owner_training_pause(**pause_args)
        # Expiry between signature verification and first mutation must reject
        # without marking final grade or Pause.
        from ai_commerce.learning import training_grade as grade_module
        original_window = grade_module._receipt_window
        checks = 0
        pair_validated = False
        original_pair = TrainingLedger._final_native_pair

        def observe_pair(*args, **kwargs):
            nonlocal pair_validated
            matched = original_pair(*args, **kwargs)
            pair_validated = matched
            return matched

        def expires_at_cas(body, not_before, *, resume):
            nonlocal checks
            checks += 1
            if checks == 3:
                assert pair_validated
                raise ValueError("fixture receipt expired at CAS")
            original_window(body, not_before, resume=resume)

        with monkeypatch.context() as expiry:
            expiry.setattr(grade_module, "_receipt_window", expires_at_cas)
            expiry.setattr(TrainingLedger, "_final_native_pair", staticmethod(observe_pair))
            assert accept_supervisor_training_final_grade(
                pilot, grade, manifests=manifests, **final_args, **pause_proof,
            ) is Step.GRADE_REJECTED
        assert checks == 3 and not local.read_owner_training_pause(**pause_args)
        if final_fault == "pause_failure":
            # Abort after the grade and witness UPDATE/INSERT; transaction must
            # roll them back when final Pause fails. Never retry this attempt.
            with sqlite3.connect(ledger.database) as db:
                db.execute("CREATE TRIGGER test_final_pause_failure BEFORE UPDATE OF paused ON training_control "
                           "WHEN new.paused=1 BEGIN SELECT RAISE(ABORT,'test pause failure'); END")
            with pytest.raises(ValueError, match="TRAINING_FINAL_PAUSE_UNKNOWN_READBACK"):
                accept_supervisor_training_final_grade(
                    pilot, grade, manifests=manifests, **final_args, **pause_proof,
                )
            with sqlite3.connect(ledger.database) as db:
                assert db.execute("SELECT grade_id FROM training_round ORDER BY ordinal").fetchall()[1] == (None,)
                assert db.execute("SELECT count(*) FROM training_resume_witness").fetchone() == (1,)
            assert not local.read_owner_training_pause(**pause_args)
            assert len(sent) == 2 and ledger.active() == rounds[1][0].round_id
            return
        if final_fault == "readback_failure":
            def unavailable():
                raise ValueError("fixture readback unavailable")
            with pytest.raises(ValueError, match="TRAINING_FINAL_PAUSE_UNKNOWN_READBACK"):
                accept_supervisor_training_final_grade(
                    pilot, grade, manifests=manifests, **final_args,
                    **(pause_proof | {"readback_guard": unavailable}),
                )
            # Commit happened despite missing confirmation. Independently
            # read actual state; do not repeat the final transaction.
            assert local.read_owner_training_pause(**pause_args)
            with sqlite3.connect(ledger.database) as db:
                assert db.execute("SELECT count(DISTINCT grade_id) FROM training_round").fetchone() == (2,)
            assert len(sent) == 2 and ledger.active() is None
            return
        assert accept_supervisor_training_final_grade(
            pilot, grade, manifests=manifests, **final_args, **pause_proof,
        ) is Step.GRADE_ACCEPTED
        assert local.read_owner_training_pause(**pause_args)
        assert not local.read_owner_training_started(**common)
        assert accept_supervisor_training_final_grade(
            pilot, grade, manifests=manifests, **final_args, **pause_proof,
        ) is Step.GRADE_REJECTED
    assert resume_supervisor_training_successor(
        pilot, grade, route_generation=launch.route_generation, successor_manifest_sha256="a" * 64, **final_args,
    ) is Step.NOT_ADMITTED
    assert len(sent) == 2 and ledger.active() is None


@pytest.mark.parametrize(("outcome_version", "idx"), [(1, 0), (2, 0), (2, 1)])
def test_private_unsigned_preflight_is_exact_and_does_not_sign(tmp_path, monkeypatch, outcome_version, idx):
    import json
    from types import SimpleNamespace
    from ai_commerce.learning.training_grade import TrainingGradeScope
    from ai_commerce.learning.training_pilot import Round, TrainingPilot
    from ai_commerce.remote import cdp_doorbell as doorbell
    from ai_commerce.remote.conversation_binding import ResolvedBinding

    now = int(time.time())
    ledger = TrainingLedger(tmp_path / "fixture-only.sqlite3")
    sent = []
    pilot = TrainingPilot(ledger, pilot_id="follow-on-two-round-proof", rounds=(
        Round("round-one", "variant", "rubric", "case-a", 1),
        Round("round-two", "variant", "rubric", "case-b", 1),
    ), send=sent.append)
    launch = TrainingLaunchBinding("a" * 40, "12345678-aaaa-bbbb-cccc-1234567890ab",
                                   "S-1-5-21-11-22-33-1000", "fixture", 1, "f" * 64)
    url = f"https://chatgpt.com/dots/{'1' * 64}~{'2' * 32}"
    dot = hashlib.sha256(url.encode()).hexdigest()
    launch = replace(launch, dot_target_sha256=dot)
    monkeypatch.setattr(doorbell, "_OWNER_DOT_URL_SHA256", dot)
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    adapter = doorbell.LocalChromeDoorbellAdapter(allow_submit=False, send_only=True)
    binding = ResolvedBinding(route_id="decision-project", generation=launch.route_generation,
                              chat_url=url, cdp_endpoint="http://127.0.0.1:9444")
    case_sha = "f" * 64
    rubric_sha = "e" * 64
    oracle = None
    arms = (b"blind candidate one", b"blind candidate two")
    if outcome_version == 2:
        weights = {"causal": 25, "evidence": 25, "decision": 20, "preservation": 20, "minimality": 10}
        rules = {key: {"allowed": ["correct"], "critical": [],
                       "tiers": [{"tokens": ["correct"], "points": weight}]}
                 for key, weight in weights.items()}
        oracle = canonical({"schema": "TrainingObjectiveOracle.v1", "case_sha256": case_sha,
                            "rules": rules})
        rubric_sha = hashlib.sha256(oracle).hexdigest()
        answer = {"schema": "TrainingObjectiveAnswer.v1", "case_sha256": case_sha,
                  **{key: ["correct"] for key in weights}}
        arms = (canonical(answer), canonical({**answer, "minimality": []}))
    digest = tuple(hashlib.sha256(v).hexdigest() for v in arms)

    request = pilot._requests[idx]
    turn = TrainingDotReturn("a" * 64, "b" * 64, request.round_id, ("c" * 64, "d" * 64),
                             outcome_version=outcome_version)
    payload = {"schema_version": "TrainingDotOutcome.v1", "request_sha256": turn.request_sha256,
               "reservation_id": turn.reservation_id, "round_id": turn.round_id,
               "artifacts": [{"artifact_ref": ref, "sha256": value}
                             for ref, value in zip(turn.artifact_refs, digest)], "grade_receipt_hint": None}
    if outcome_version == 2:
        payload["schema_version"] = "TrainingDotOutcome.v2"
        payload["artifacts"] = [{"artifact_ref": ref, "payload": raw.decode("utf-8")}
                                for ref, raw in zip(turn.artifact_refs, arms, strict=True)]
        del payload["grade_receipt_hint"]
    user = f"Sentinel_{('1' if not idx else '4') * 32}"
    assistant = f"Sentinel_{('2' if not idx else '5') * 32}"
    prev = f"Sentinel_{'3' * 32}"
    clock, ctx, target = 900.0 + idx, "9" * 32, "8" * 32
    document = hashlib.sha256(f"{ctx}:{target}:{clock.hex()}".encode()).hexdigest()

    def evaluate(script, _value=None):
        if script == doorbell._DOCUMENT_CLOCK:
            return clock
        assert script == doorbell._DOT_ASSISTANT_RESEARCH
        return {"status": "COMPLETE", "userRef": user, "assistantRef": assistant,
                "directReply": True, "replyToRef": user, "authorEvidence": "DOT_MESSAGE_MARKED",
                "text": json.dumps(payload)}

    page = SimpleNamespace(url=url, evaluate=evaluate)
    ctx_browser = SimpleNamespace(pages=[page], new_cdp_session=lambda _page: SimpleNamespace(
        send=lambda _m: {"targetInfo": {"type": "page", "url": url, "targetId": target,
                                        "browserContextId": ctx}}, detach=lambda: None,
    ))
    browser = SimpleNamespace(contexts=[ctx_browser], is_connected=lambda: True)
    message = turn.request_manifest()
    payload_sha256 = hashlib.sha256(message.encode()).hexdigest()
    observed = adapter.dot_decision_ui(
        binding=binding, dot_url=url, message=message, revalidate=lambda: None,
        observe=True, document=document, prior_refs=(prev,), expected_dot_sha256=dot,
        expected_user_turn_ref=user, account_id=launch.account_id, training_return=turn,
        reserved_payload_sha256=payload_sha256, _attached_browser=browser,
    )
    assert observed.code == doorbell.LOCAL_UI_EXISTING_TURN_RECONCILED
    witness = observed.assistant_training
    scope = TrainingGradeScope(turn, launch.source_sha, rubric_sha, case_sha, 0, "8" * 64,
                               payload_sha256, dot, launch.account_id, document, user, now - 10)

    authority = TrainingGradeAuthority("synthetic-assessor", tmp_path / "absent-policy", "1" * 64,
                                       tmp_path / "absent-verifier", "2" * 64)
    args = dict(pilot=pilot, witness=witness, scope=scope, authority=authority, artifacts=arms,
                scores=(70, 91), critical_failure=False, receipt_id="4" * 64,
                issued_at=now, expires_at=now + 30)
    objective = {key: args[key] for key in ("pilot", "witness", "scope", "authority", "receipt_id",
                                            "issued_at", "expires_at")}
    objective["route_generation"] = launch.route_generation
    if outcome_version == 2:
        from ai_commerce.learning.training_grade import native_manifest_sha256

        with pytest.raises(ValueError):
            local.prepare_witnessed_objective_grade(**objective, oracle_raw=oracle)
        manifest = native_manifest_sha256(
            turn, source_sha=scope.source_sha, case_sha256=scope.case_sha256,
            rubric_sha256=scope.rubric_sha256, payload_sha256=scope.payload_sha256,
            dot_target_sha256=scope.dot_target_sha256, account_id=scope.account_id,
            route_generation=launch.route_generation, blind_map_sha256=scope.blind_mapping_sha256(),
            not_before=scope.not_before, authority=authority,
        )
        # Synthetic existing reservation; do not call the sender even in this fixture.
        ledger.set_paused(False)
        assert ledger.reserve(round_id=request.round_id, variant=request.variant, rubric=request.rubric,
                              native_manifest_sha256=manifest)
    before = sorted(tmp_path.iterdir())
    if outcome_version == 2:
        with pytest.raises(ValueError):
            local.prepare_unsigned_grade(**args)  # Real V2 bytes cannot get caller-supplied scores.
        objective_result = local.prepare_witnessed_objective_grade(**objective, oracle_raw=oracle)
        assert objective_result.artifacts == arms
        prepared = objective_result.prepared
    else:
        prepared = local.prepare_unsigned_grade(**args)
    body = json.loads(prepared.unsigned_body)
    assert prepared.unsigned_body == canonical(body)
    assert body["binding"]["artifacts"] == [
        {"artifact_ref": ref, "sha256": sha} for ref, sha in zip(turn.artifact_refs, digest, strict=True)
    ]
    assert body["binding"]["assistant_turn_ref"] == assistant
    assert body["scores"] == ([100, 90] if outcome_version == 2 else [70, 91])
    assert "signature_b64" not in body and "baseline_slot" not in body["binding"]
    assert prepared.relative_directory == ("training-v2-completion", request.round_id)
    assert prepared.ordered_arm_files == tuple(
        (name, len(data), value) for name, data, value in zip(
            ("arm-a.bin", "arm-b.bin"), arms, digest, strict=True))
    assert prepared.receipt_filename == "grade.receipt.json"

    for change in ({"artifacts": arms[::-1]}, {"artifacts": (arms[0], b"not the observed arm")},
                   {"scores": (True, 91)}, {"issued_at": now-20}, {"expires_at": now},
                   {"scope": replace(scope, document="0" * 64)}):
        with pytest.raises(ValueError):
            local.prepare_unsigned_grade(**(args | change))
    if outcome_version == 2:
        assert body["critical_failure"] is False
        assert "correct" not in repr(witness.outcome)
        from ai_commerce.learning import training_publication as pub
        from ai_commerce.learning import training_verifier_custody as verifier

        # Fixture-only verification, no real keys or signatures are generated.
        # Recompute actual objective from the real V2 witness above, and use
        # one strictly read-only in-memory port for each frozen request.
        signature = "synthetic verifier assertion only"
        signed = canonical({"body": body, "signature_b64": signature})
        @contextmanager
        def custody(path, expected):
            assert (path, expected) == (authority.ssh_keygen, authority.ssh_keygen_sha256)
            yield path
        def verify(seen, proof, pinned):
            assert (seen, proof, pinned) == (body, signature, authority)
        monkeypatch.setattr(verifier, "windows_training_verifier_custody", custody)
        monkeypatch.setattr(pub, "_verify_grader", verify)
        ports = []
        contents = {}
        class ReadOnlyFixture:
            @contextmanager
            def pin_round(self, round_id):
                ports.append(round_id)
                assert round_id == request.round_id
                yield self
            def read_exact(self, name, limit):
                return contents.get(name)
            def promote_held_no_replace(self, *args):
                raise AssertionError("same-manifest readback must never publish")
        original = r._TrainingObservedOriginal(
            r._TrainingObservationJob(pilot, scope, authority, url, message, launch.route_generation, (prev,)),
            witness, manifest, lambda: None,
        )
        fixture = ReadOnlyFixture()
        def readback(carrier=original, wire=signed):
            return pub.reconcile_observed_objective_training_receipt(carrier, wire, oracle_raw=oracle, sink=fixture)
        assert readback() is pub.TrainingPublicationResult.EMPTY
        contents[pub._ARMS[0]] = arms[0]
        assert readback() is pub.TrainingPublicationResult.PARTIAL
        contents.update({pub._ARMS[1]: arms[1], pub._RECEIPT: signed})
        assert readback() is pub.TrainingPublicationResult.OBSERVED
        assert readback() is pub.TrainingPublicationResult.OBSERVED
        assert readback(replace(original, manifest_sha256="0"*64)) is pub.TrainingPublicationResult.HOLD
        assert readback(wire=canonical({"body": body | {"scores": [0, 0]}, "signature_b64": signature})) \
            is pub.TrainingPublicationResult.HOLD
        assert ports == [request.round_id] * 4
        with pytest.raises(ValueError):
            local.prepare_witnessed_objective_grade(**objective, oracle_raw=oracle + b" ")
        changed_oracle = json.loads(oracle)
        changed_oracle["rules"]["minimality"]["allowed"].append("extra")
        changed_bytes = canonical(changed_oracle)
        changed_scope = replace(scope, rubric_sha256=hashlib.sha256(changed_bytes).hexdigest())
        with pytest.raises(ValueError):
            local.prepare_witnessed_objective_grade(
                **(objective | {"scope": changed_scope}), oracle_raw=changed_bytes,
            )
        with pytest.raises(ValueError):
            local.prepare_witnessed_objective_grade(
                **(objective | {"route_generation": launch.route_generation + 1}), oracle_raw=oracle,
            )
        with pytest.raises(ValueError):
            local.prepare_witnessed_objective_grade(
                **(objective | {"scope": replace(scope, document="0" * 64)}), oracle_raw=oracle,
            )
        with pytest.raises(ValueError):
            local.prepare_witnessed_objective_grade(
                **(objective | {"witness": replace(witness)}), oracle_raw=oracle,
            )
    else:
        with pytest.raises(ValueError):
            local.prepare_witnessed_objective_grade(**objective, oracle_raw=b"{}")
    assert sorted(tmp_path.iterdir()) == before and sent == []


@pytest.fixture()
def owner_start_control(tmp_path, monkeypatch):
    """Exercise exact Start CAS without keys; admission pin validation has its own suite."""
    sid = "S-1-5-21-11-22-33-1000"
    monkeypatch.setattr(r, "_private_identity", lambda path: sid)
    monkeypatch.setattr(local, "_native_no_delete_supported", lambda: True)
    private = tmp_path / "owner-values"
    repo = tmp_path / "source-checkout"
    private.mkdir(mode=0o700)
    repo.mkdir()
    config = private / "runtime-config.json"
    config.write_text("{}")
    launch = TrainingLaunchBinding("a" * 40, "12345678-aaaa-bbbb-cccc-1234567890ab",
                                  sid, "owner-account", 7, "f" * 64)
    next_launch = replace(launch, launch_instance="12345678-aaaa-bbbb-cccc-1234567890ac")
    grant, other = b"fixed test admission", b"fixed different-Run admission"
    manifests = ("1" * 64, "2" * 64)
    ledger = TrainingLedger(private / local._LEDGER)
    ledger.set_paused(True)

    def verify(raw, _enrollment, bindings, supplied, _grader, *, now):
        if (raw, bindings) not in ((grant, launch), (other, next_launch)) or supplied != manifests or now != 100:
            raise ValueError("TRAINING_ADMISSION_UNVERIFIED")
    monkeypatch.setattr(local, "verify_training_admission", verify)
    binary = tmp_path / "synthetic-verifier"
    pins = TrainingOwnerEnrollment("test", binary, "a" * 64, binary, "b" * 64, "grader", "c" * 64)
    common = dict(config=config, repository_root=repo, launch=launch, enrollment=pins, grader=None,
                  manifests=manifests, grant=grant, revalidate_owner=lambda: None, now=lambda: 100)
    protected = TrainingLedger(ledger.database, owner_start_grant_sha256=hashlib.sha256(grant).hexdigest())
    return locals()


def test_owner_start_is_exact_and_legacy_unpause_never_mints_provenance(owner_start_control):
    x = owner_start_control
    old, protected, args = x["ledger"], x["protected"], x["common"]
    native = {"round_id": "3" * 64, "manifest_sha256": x["manifests"][0]}

    def reserve():
        return protected.reserve(round_id=native["round_id"], variant="v", rubric="r",
                                 native_manifest_sha256=native["manifest_sha256"])

    old.set_paused(False)
    assert not local.read_owner_training_started(**args) and not reserve()
    assert not local.set_owner_training_paused(**args, paused=False, expected_paused=True)
    with sqlite3.connect(old.database) as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='training_owner_start'").fetchone() is None

    old.set_paused(True)
    assert local.set_owner_training_paused(**args, paused=False, expected_paused=True)
    assert local.read_owner_training_started(**args) and reserve()
    assert local.read_owner_training_started(**{**args, "launch": x["next_launch"], "grant": x["other"]}) is False
    with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
        local.read_owner_training_started(**{**args, "now": lambda: 200})
    assert protected.fence_native_open(**native)

    old.set_paused(True)
    old.set_paused(False)
    assert not local.read_owner_training_started(**args)
    assert not protected.fence_native_stage(**native, document="b" * 64, prior_refs=())
    assert protected.native_custody(native["round_id"]).fence == 1
    assert not local.set_owner_training_paused(**args, paused=False, expected_paused=True)


def test_owner_start_receipt_and_pause_cas_are_atomic_after_unknown(owner_start_control, monkeypatch):
    x = owner_start_control
    old, args = x["ledger"], x["common"]
    original = sqlite3.connect
    class DropCommitReply:
        def __init__(self, wrapped):
            self.wrapped = wrapped
        def __getattr__(self, name):
            return getattr(self.wrapped, name)
        def commit(self):
            self.wrapped.commit()
            raise sqlite3.OperationalError("synthetic commit reply loss")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(sqlite3, "connect", lambda *aa, **kk: DropCommitReply(original(*aa, **kk)))
        with pytest.raises(ValueError, match="TRAINING_PRIVATE_CONTROL_UNKNOWN_READBACK"):
            local.set_owner_training_paused(**args, paused=False, expected_paused=True)
    assert local.read_owner_training_started(**args)  # same-file readback, not a second CAS
    assert old.active() is None
    assert local.set_owner_training_paused(**args, paused=True, expected_paused=False)
    assert not local.read_owner_training_started(**args)


def test_owner_start_provenance_guards_successor_and_final_click(owner_start_control):
    x = owner_start_control
    old, protected, args = x["ledger"], x["protected"], x["common"]
    first, second = x["manifests"]
    native = {"round_id": "3" * 64, "manifest_sha256": first}
    origin = {"document": "b" * 64, "user_ref": "Sentinel_" + "c" * 32}
    assert local.set_owner_training_paused(**args, paused=False, expected_paused=True)
    assert protected.reserve(round_id=native["round_id"], variant="v", rubric="r",
                             native_manifest_sha256=first)
    assert protected.fence_native_open(**native)
    assert protected.fence_native_stage(**native, document=origin["document"], prior_refs=())
    assert protected.fence_native_click(**native, document=origin["document"])
    assert protected.native_click_still_allowed(**native, document=origin["document"])

    # Generic unpause cannot recreate exact Start while before-click is held.
    old.set_paused(True)
    old.set_paused(False)
    assert not protected.native_click_still_allowed(**native, document=origin["document"])
    # Reconciliation of an already executed USER remains legal without a new Start.
    assert protected.record_native_user(**native, **origin)
    assert protected.accept_grade(round_id=native["round_id"], rubric="r", grade_id="g",
                                  improved=True, resume_witness="w", native_manifest_sha256=first) == (True, None)
    assert protected.resume_after(grade_id="g", successor=("4" * 64, "v", "r"), resume_witness="w",
                                  native_manifest_sha256=second, original_manifest_sha256=first,
                                  native_origin=tuple(origin.values())) is None
    assert protected.native_manifest("4" * 64) is None


@pytest.mark.parametrize("mode", ["absent", "missing-policy", "changed", "exact"])
def test_fixed_training_loader_custody(mode, tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    config = tmp_path / "runtime-config.json"
    owner = tmp_path / "training-v2-owner.allowed_signers"
    grader_policy = tmp_path / "training-v2-grader.allowed_signers"
    verifier = Path("/fixture/OpenSSH/ssh-keygen")
    events = []
    pin = lambda raw: hashlib.sha256(raw).hexdigest()
    files = {
        "training-v2-pilot.json": b"pilot",
        owner.name: b"owner",
        grader_policy.name: b"grader",
        "training-v2-owner-admission.json": b"admission",
    }
    if mode == "absent":
        del files["training-v2-pilot.json"]
    if mode == "missing-policy":
        del files[owner.name]
    def read(path, root, sid, limit):
        assert root == tmp_path and sid == "fixture-sid"
        try:
            return files[path.name]
        except KeyError:
            raise FileNotFoundError from None
    monkeypatch.setattr(local, "_owned_bytes", read)
    monkeypatch.setitem(sys.modules, "ai_commerce.learning.training_private_plan", SimpleNamespace(
        parse_training_private_plan=lambda raw: ("plan", raw),
        private_plan_manifest_digests=lambda raw, *args: ("1"*64, "2"*64),
    ))
    @contextmanager
    def custody(path, digest):
        events.append("open")
        try:
            yield path
        finally:
            events.append("close")
    def verify(grant, *args, **kwargs):
        assert grant == b"admission" and events == ["open"]
        events.append("verified")
        if mode == "changed":
            files[grader_policy.name] = b"changed during check"
    monkeypatch.setattr(local, "windows_training_verifier_custody", custody)
    monkeypatch.setattr(local, "verify_training_admission", verify)
    launch = TrainingLaunchBinding("a"*40, "test", "fixture-sid", "account", 7, "b"*64)
    enrollment = TrainingOwnerEnrollment("human", owner, pin(b"owner"), verifier, "c"*64,
                                         "training-grader-hostops-01", pin(b"grader"))
    grader = TrainingGradeAuthority("training-grader-hostops-01", grader_policy, pin(b"grader"),
                                   verifier, "c"*64)
    args = dict(config=config, repository_root=tmp_path, launch=launch, enrollment=enrollment,
                grader=grader, revalidate_owner=lambda: None, now=lambda: 10)
    if mode == "absent":
        assert local.load_owner_training_inputs(**args) is None and events == []
    elif mode in ("missing-policy", "changed"):
        with pytest.raises(ValueError, match="TRAINING_PRIVATE_"):
            local.load_owner_training_inputs(**args)
        assert not events if mode == "missing-policy" else events == ["open", "verified", "close"]
    else:
        inputs = local.load_owner_training_inputs(**args)
        assert inputs.grant == b"admission" and inputs.manifests == ("1"*64, "2"*64)
        assert inputs.plan_sha256 == pin(b"pilot") and events == ["open", "verified", "close"]
    assert not (tmp_path / local._LEDGER).exists()


@pytest.mark.parametrize("final", [False, True])
def test_missing_after_seen_marker_is_readback_only_in_both_completion_lanes(tmp_path, monkeypatch, final):
    from types import SimpleNamespace as NS

    launch = TrainingLaunchBinding(
        "a"*40, "12345678-aaaa-bbbb-cccc-1234567890ab", "S-1-5-21-11-22-33-1000",
        "fixture-literal-account", 7, "b"*64,
    )
    config = tmp_path / "runtime-config.json"
    manifests = ("c"*64, "d"*64)
    turn = TrainingDotReturn("1"*64, "2"*64, ("4" if final else "3")*64, ("5"*64, "6"*64))
    offer = r._TrainingRoundOffer(turn, turn.request_manifest(), "e"*64, "f"*64, 0, "7"*64, int(time.time())-10)
    arms = (b"fixture arm A", b"fixture arm B")
    row = NS(manifest_sha256=manifests[int(final)], fence=3, document="8"*64, user_ref="Sentinel_"+"9"*32)
    held = []
    @contextmanager
    def exact_ledger(cfg, root, sid):
        assert (cfg, root, sid) == (config, tmp_path, launch.windows_sid)
        yield NS(native_custody=lambda round_id: row if round_id == turn.round_id else None), lambda: held.append(True)
    monkeypatch.setattr(local, "_owner_ledger", exact_ledger)
    monkeypatch.setattr(local, "_verify_current_admission", lambda *a, **k: None)
    monkeypatch.setattr(local, "_verify_current_grade", lambda *a, **k: None)
    grade = TrainingGradeAuthority("training-grader-fixture", tmp_path/"policy", "a"*64,
                                   tmp_path/"verifier", "b"*64)
    current = int(time.time())
    body = dict(schema="TrainingIndependentGrade.v1", grader_principal=grade.principal, receipt_id="8"*64,
                issued_at=current, expires_at=current+30, scores=[87, 96], critical_failure=False,
                binding=local._exact_round(launch, offer, hashlib.sha256(offer.message.encode()).hexdigest(), row))
    body["binding"]["artifacts"] = [
        dict(artifact_ref=ref, sha256=hashlib.sha256(value).hexdigest())
        for ref, value in zip(turn.artifact_refs, arms, strict=True)
    ]
    receipt = canonical({"body": body, "signature_b64": "fixture-only"})
    nodes = {local._ARMS[0]: arms[0]}
    def read(path, root, sid, limit):
        assert root == tmp_path and sid == launch.windows_sid
        assert path.parent == tmp_path/local._HANDOFF/turn.round_id
        if path.name not in nodes:
            raise FileNotFoundError
        return nodes[path.name]
    monkeypatch.setattr(local, "_owned_bytes", read)
    def run():
        return local.read_owner_training_completion(
            config=config, repository_root=tmp_path, launch=launch, offer=offer, enrollment=None,
            grader=grade, manifests=manifests, grant=b"fixture", revalidate_owner=lambda: None,
            now=lambda: current, final=final,
        )
    assert run() is None  # arms alone are not a receipt; stage remains read-only
    nodes[local._RECEIPT] = receipt
    with pytest.raises(local.TrainingReceiptReadbackOnly, match="^TRAINING_PRIVATE_ARTIFACTS_PARTIAL_READBACK_ONLY$"):
        run()
    nodes[local._ARMS[1]] = arms[1]
    assert run() == r._TrainingGradeInput(turn.round_id, receipt, arms)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mode", ["exact", "account", "plan drift", "Run drift", "pins drift", "config drift"])
def test_unsigned_owner_proposal_is_read_only_current_run_and_exact_plan(mode, tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from test_training_private_plan import frozen_plan
    from ai_commerce.learning import training_verifier_custody as verifier
    from ai_commerce.learning.training_private_plan import private_plan_manifest_digests

    config = tmp_path / "runtime-config.json"
    launch = TrainingLaunchBinding(
        "a" * 40, "12345678-aaaa-bbbb-cccc-1234567890ab",
        "S-1-5-21-11-22-33-1000", "owner-account", 7, "b" * 64,
    )
    pins = {
        "schema": "TrainingOwnerSetupPins.v1", "owner_principal": "training-owner-fixture",
        "owner_policy_sha256": "c" * 64, "grader_principal": "training-grader-hostops-01",
        "grader_policy_sha256": "d" * 64, "verifier_sha256": "e" * 64,
    }
    config_key = r._TRAINING_OWNER_SETUP_CONFIG
    raw = {config_key: pins}
    config_bytes = canonical(raw)
    project = NS(account_id="mismatch" if mode == "account" else launch.account_id)
    binding = NS(route_id="decision-project", generation=launch.route_generation)
    runtime = NS(raw=raw, path=config, principal=launch.windows_sid, project=project,
                 registration=NS(project_only=True, binding=binding))
    plan = canonical(frozen_plan())
    state = dict(proofs=0, reads=[])
    def guard():
        if mode == "Run drift" and state["reads"]:
            raise ValueError("TEST_RUN_DRIFT")
    def verify_pins(actual, path, root):
        assert actual == pins and path == config and root == tmp_path
        state["proofs"] += 1
        if mode == "pins drift" and state["proofs"] == 2:
            raise ValueError("TEST_PINS_DRIFT")
        return pins
    def read_config(*args):
        assert args == (config, tmp_path)
        return raw, b"drift" if mode == "config drift" and state["reads"] else config_bytes
    def read_private(path, root, sid, limit):
        assert (path, root, sid, limit) == (
            tmp_path / "training-v2-pilot.json", tmp_path, launch.windows_sid, 32768,
        )
        state["reads"].append(path)
        return plan + b" " if mode == "plan drift" and len(state["reads"]) > 1 else plan
    monkeypatch.setattr(r, "_read_owned_json_snapshot", read_config)
    monkeypatch.setattr(r, "_read_runtime_config", lambda *a, **k: runtime)
    monkeypatch.setattr(r, "_prove_training_owner_setup_files", verify_pins)
    monkeypatch.setattr(verifier, "_windows_system_directory", lambda: tmp_path)
    monkeypatch.setattr(local, "_owned_bytes", read_private)
    def prohibited(*args, **kwargs):
        pytest.fail("no signed file, verifier execution, Start or journal in proposal")
    monkeypatch.setattr(local, "verify_training_admission", prohibited)
    monkeypatch.setattr(local, "_owner_ledger", prohibited)
    kwargs = dict(config=config, repository_root=tmp_path, launch=launch,
                  revalidate_owner=guard, now=lambda: 13000)
    if mode == "exact":
        proposal = local.prepare_owner_training_proposal(**kwargs)
        body = local.decode(proposal.body, 8192)
        grader = TrainingGradeAuthority(
            pins["grader_principal"], tmp_path / "training-v2-grader.allowed_signers",
            pins["grader_policy_sha256"], tmp_path / "OpenSSH" / "ssh-keygen.exe", pins["verifier_sha256"],
        )
        assert proposal.body == canonical(body)
        assert proposal.manifests == private_plan_manifest_digests(plan, launch, grader)
        assert body["binding"]["manifests"] == list(proposal.manifests) and len(proposal.manifests) == 2
        assert body["binding"]["account_id"] == launch.account_id and body["binding"]["launch_instance"] == launch.launch_instance
        assert body["expires_at"] - body["issued_at"] == 1800
        assert "signature_b64" not in body and state["proofs"] == len(state["reads"]) == 2
    else:
        with pytest.raises(ValueError, match="TRAINING_PRIVATE_INPUT_UNVERIFIED|TEST_RUN_DRIFT|TEST_PINS_DRIFT"):
            local.prepare_owner_training_proposal(**kwargs)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mode", ["ready", "native required", "existing", "sidecar", "ambiguous absence",
                                  "expired", "grant/plan mismatch", "race exists", "owner open failure",
                                  "post-write custody drift"])
def test_first_ledger_initialize_is_paused_only_exclusive(mode, tmp_path, monkeypatch):
    from types import SimpleNamespace
    launch = TrainingLaunchBinding(
        "a" * 40, "12345678-aaaa-bbbb-cccc-1234567890ab",
        "S-1-5-21-11-22-33-1000", "account", 7, "b" * 64,
    )
    cfg = tmp_path / "runtime-config.json"
    ledger = tmp_path / local._LEDGER
    proposal = local.TrainingUnsignedOwnerProposal(
        canonical({"issued_at": 1000, "expires_at": 2800}), "c" * 64, ("d" * 64, "e" * 64))
    events = []
    monkeypatch.setattr(local, "_native_no_delete_supported", lambda: mode != "native required")
    monkeypatch.setattr(r, "_private_identity", lambda path: launch.windows_sid)
    def verify(**kwargs):
        assert kwargs["config"] == cfg and kwargs["launch"] == launch and kwargs["now"]() == 1000
        events.append("proved")
        if mode == "post-write custody drift" and ledger.exists():
            raise ValueError("TEST_CUSTODY_CHANGED")
        return replace(proposal, plan_sha256="0" * 64) if mode == "grant/plan mismatch" else proposal
    monkeypatch.setattr(local, "prepare_owner_training_proposal", verify)
    if mode == "existing":
        ledger.write_bytes(b"unexamined existing")
    if mode == "sidecar":
        ledger.with_name(ledger.name + "-wal").write_bytes(b"unexamined sidecar")
    if mode == "ambiguous absence":
        old_lstat = Path.lstat
        def uncertain(path, *a, **k):
            if path == ledger:
                raise PermissionError("fixture ambiguous")
            return old_lstat(path, *a, **k)
        with monkeypatch.context() as temp:
            temp.setattr(Path, "lstat", uncertain)
            with pytest.raises(ValueError, match="^TRAINING_FIRST_LEDGER_ABSENCE_UNPROVEN$"):
                local.initialize_owner_training_paused(
                    config=cfg, repository_root=tmp_path, launch=launch, proposal=proposal,
                    revalidate_owner=lambda: None, now=lambda: 1200,
                )
        assert not ledger.exists()
        return
    def open_exact(name, flags):
        assert name == ledger.name and flags == os.O_RDWR | os.O_CREAT | os.O_EXCL
        events.append("create")
        if mode == "race exists":
            ledger.write_bytes(b"concurrent winner")
        fd = os.open(ledger, flags, 0o600)
        if mode == "owner open failure":
            os.close(fd)
            raise OSError("post-create failure")
        return fd
    @contextmanager
    def held(path, root):
        assert (path, root) == (ledger, tmp_path)
        yield launch.windows_sid, SimpleNamespace(open=open_exact)
    monkeypatch.setattr(r, "_private_access", held)
    call = lambda: local.initialize_owner_training_paused(
        config=cfg, repository_root=tmp_path, launch=launch, proposal=proposal,
        revalidate_owner=lambda: None, now=lambda: 2800 if mode == "expired" else 1200,
    )
    if mode == "ready":
        digest = call()
        assert digest == hashlib.sha256(ledger.read_bytes()).hexdigest()
        assert events == ["proved", "proved", "create", "proved"]
        with sqlite3.connect(ledger.absolute().as_uri() + "?mode=ro", uri=True) as db:
            assert db.execute("SELECT singleton, paused FROM training_control").fetchall() == [(1, 1)]
            assert db.execute("SELECT count(*) FROM training_round").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM training_native_attempt").fetchone() == (0,)
            assert db.execute("SELECT name FROM sqlite_master WHERE name='training_owner_start'").fetchone() is None
        with pytest.raises(ValueError, match="^TRAINING_FIRST_LEDGER_ALREADY_PRESENT$"):
            call()
    else:
        code = {
            "native required": "TRAINING_PRIVATE_LEDGER_NO_DELETE_UNPROVEN",
            "existing": "TRAINING_FIRST_LEDGER_ALREADY_PRESENT",
            "sidecar": "TRAINING_FIRST_LEDGER_ALREADY_PRESENT",
            "expired": "TRAINING_PRIVATE_INPUT_UNVERIFIED",
            "grant/plan mismatch": "TRAINING_PRIVATE_INPUT_UNVERIFIED",
            "race exists": "TRAINING_FIRST_LEDGER_ALREADY_PRESENT",
            "owner open failure": "TRAINING_FIRST_LEDGER_UNKNOWN_READBACK",
            "post-write custody drift": "TRAINING_FIRST_LEDGER_UNKNOWN_READBACK",
        }[mode]
        with pytest.raises(ValueError, match="^" + code + "$"):
            call()
        if mode == "existing":
            assert ledger.read_bytes() == b"unexamined existing" and "create" not in events
        elif mode == "race exists":
            assert ledger.read_bytes() == b"concurrent winner" and events.count("create") == 1
        elif mode == "owner open failure":
            assert ledger.read_bytes() == b"" and events.count("create") == 1
        elif mode == "post-write custody drift":
            assert ledger.read_bytes().startswith(b"SQLite format 3") and events.count("create") == 1
        else:
            assert not ledger.exists() and "create" not in events


@pytest.mark.parametrize("mode", ["prepare", "read-before-write", "start", "owner denied", "account denied",
                                  "run drift", "wrong signed body", "not pristine",
                                  "ambiguous confirmed", "ambiguous absent", "after success missing"])
def test_attended_start_source_integration_one_cas_and_reconciliation(mode, tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from ai_commerce.hostops_v3 import security

    class Chrome:
        pass

    class Composition:
        pass

    sid = "S-1-5-21-11-22-33-1000"
    owner = (tmp_path, 9, sid)
    cfg = tmp_path / "AI-Commerce" / r._RUNTIME_CONFIG_LOCATIONS[0]
    launch = TrainingLaunchBinding(
        "a" * 40, "12345678-aaaa-bbbb-cccc-1234567890ab", sid, "actual-account", 7,
        r.cdp_doorbell._OWNER_DOT_URL_SHA256,
    )
    expected = local.TrainingUnsignedOwnerProposal(canonical({"private": "fixture"}),
                                                   "a" * 64, ("b" * 64, "c" * 64))
    clean = b"initial paused-only database bytes"
    digest = hashlib.sha256(clean).hexdigest()
    setup = local.TrainingAttendedFirstSetup(
        expected, replace(launch, launch_instance="old") if mode == "run drift" else launch, digest,
    )
    events = []
    chrome = Chrome()
    chrome._operational_custody = lambda: None
    chrome.hostops = False
    chrome.runtime = NS(path=cfg)
    chrome.sender = NS(project_context=(owner, "exact-desktop"))
    chrome.stop = lambda: False

    def attended(*, attended):
        assert attended is True
        return (tmp_path, 10, sid) if mode == "owner denied" else owner
    monkeypatch.setattr(r, "_SupervisorChrome", Chrome)
    monkeypatch.setattr(r, "_CODE_ROOT", tmp_path)
    monkeypatch.setattr(r, "_TrainingOwnerLocalComposition", Composition)
    monkeypatch.setattr(r, "_owner_training_launch", lambda obj, dot: launch)
    monkeypatch.setattr(r, "_supervised_desktop", lambda *_: "exact-desktop")
    monkeypatch.setattr(r.chrome_acquisition, "_enrollment_operator", attended)
    monkeypatch.setattr(security, "windows_identity", lambda: (sid, False))

    def propose(**kwargs):
        kwargs["revalidate_owner"]()
        events.append("proposal")
        return expected
    def initialize(**kwargs):
        kwargs["revalidate_owner"]()
        assert kwargs["proposal"] == expected
        events.append("initialize-paused")
        return digest
    monkeypatch.setattr(local, "prepare_owner_training_proposal", propose)
    monkeypatch.setattr(local, "initialize_owner_training_paused", initialize)

    composition = Composition()
    envelope = {"body": {"private": "wrong" if mode == "wrong signed body" else "fixture"}, "signature_b64": "separate"}
    composition.job = NS(grant=canonical(envelope), grader=object())
    composition.enrollment = object()
    def compose(*args):
        events.append("private-grant-verified")
        return composition
    monkeypatch.setattr(r, "_compose_training_owner_from_protected_pins", compose)

    def owned_bytes(path, root, who, limit):
        assert (path, root, who, limit) == (cfg.with_name(local._LEDGER), tmp_path, sid, 1024 * 1024)
        events.append("pristine-ledger-read")
        return b"changed ledger" if mode == "not pristine" else clean
    monkeypatch.setattr(local, "_owned_bytes", owned_bytes)

    def readback(**kwargs):
        kwargs["revalidate_owner"]()
        assert kwargs["grant"] == composition.job.grant and kwargs["manifests"] == expected.manifests
        events.append("readback")
        return mode == "read-before-write" or ("CAS" in events and mode in ("start", "ambiguous confirmed"))
    monkeypatch.setattr(local, "read_owner_training_started", readback)

    def cas(**kwargs):
        assert kwargs["paused"] is False and kwargs["expected_paused"] is True
        kwargs["revalidate_owner"]()
        events.append("CAS")
        if mode.startswith("ambiguous"):
            raise ValueError("TRAINING_PRIVATE_CONTROL_UNKNOWN_READBACK")
        return True
    monkeypatch.setattr(local, "set_owner_training_paused", cas)

    kwargs = dict(chrome=chrome, repository_root=tmp_path, now=lambda: 10,
                  observe_literal_account=lambda: "bad" if mode == "account denied" else launch.account_id)
    if mode == "prepare":
        assert local.prepare_attended_first_training_setup(**kwargs) == setup
        assert events == ["proposal", "initialize-paused"]
    elif mode in ("owner denied", "account denied", "run drift", "wrong signed body", "not pristine"):
        with pytest.raises(ValueError, match="^TRAINING_PRIVATE_INPUT_UNVERIFIED$"):
            local.start_attended_first_training_setup(**kwargs, setup=setup)
        assert "CAS" not in events
        if mode in ("owner denied", "account denied", "run drift"):
            assert events == []
    else:
        result = local.start_attended_first_training_setup(**kwargs, setup=setup)
        assert result == {
            "read-before-write": "TRAINING_OWNER_START_ALREADY_OBSERVED",
            "start": "TRAINING_OWNER_START_OBSERVED",
            "ambiguous confirmed": "TRAINING_OWNER_START_OBSERVED",
            "ambiguous absent": "TRAINING_OWNER_START_UNKNOWN_READBACK",
            "after success missing": "TRAINING_OWNER_START_UNKNOWN_READBACK",
        }[mode]
        if mode == "read-before-write":
            assert events == ["private-grant-verified", "readback"]
        else:
            assert events.count("CAS") == 1 and events[-1] == "readback"
    assert list(tmp_path.iterdir()) == []
