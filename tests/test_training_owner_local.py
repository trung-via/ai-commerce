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
    assert read() is None  # receipt observed before its arms: no handoff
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


def test_real_validator_first_feed_then_final_grade_and_no_third(owner_local, monkeypatch):
    import json
    from types import SimpleNamespace
    from ai_commerce.learning.training_grade import (
        TrainingGradeScope, accept_supervisor_training_grade, native_manifest_sha256,
        resume_supervisor_training_successor,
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
    assert resume_supervisor_training_successor(
        pilot, ready.grade, route_generation=launch.route_generation, successor_manifest_sha256=manifests[1],
        **grade_args,
    ) is Step.AWAITING_GRADE
    capture(1)
    _, scope, witness, manifest, _, grade = rounds[1]
    final_args = dict(witness=witness, scope=scope, authority=x["grader"], artifacts=arms, revalidate=lambda: None)
    assert accept_supervisor_training_grade(pilot, grade, manifest_sha256=manifest, **final_args) is Step.GRADE_ACCEPTED
    assert accept_supervisor_training_grade(pilot, grade, manifest_sha256=manifest, **final_args) is Step.GRADE_REJECTED
    assert resume_supervisor_training_successor(
        pilot, grade, route_generation=launch.route_generation, successor_manifest_sha256="a" * 64, **final_args,
    ) is Step.NOT_ADMITTED
    assert len(sent) == 2 and ledger.active() is None


@pytest.mark.parametrize("outcome_version", [1, 2])
def test_private_unsigned_preflight_is_exact_and_does_not_sign(tmp_path, monkeypatch, outcome_version):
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

    idx, request = 0, pilot._requests[0]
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
