"""Synthetic contract checks only; no device, signer or native effects."""
from copy import deepcopy
from hashlib import sha256

import pytest

from ai_commerce.hostops_v3.contract import canonical
from ai_commerce.learning.training_pilot import Round, frozen_training_requests
from ai_commerce.learning.training_private_plan import parse_training_private_plan
from ai_commerce.remote.cdp_doorbell import TrainingDotReturn


def h(text):
    return sha256(text.encode("ascii")).hexdigest()


def frozen_plan():
    rounds = [dict(label=f"round-{i}", variant="candidate", rubric="hostops",
                   case_ref=f"case-{i}", min_gain=3) for i in range(2)]
    requests = frozen_training_requests("fixture", tuple(Round(**r) for r in rounds))
    offers = []
    for i, request in enumerate(requests):
        t = TrainingDotReturn(h(f"request-{i}"), h(f"reservation-{i}"), request.round_id,
                              (h(f"arm-{i}a"), h(f"arm-{i}b")), outcome_version=2)
        offers.append(dict(request_sha256=t.request_sha256, reservation_id=t.reservation_id,
                           artifact_refs=list(t.artifact_refs), message=t.request_manifest() + "\nsynthetic fixture",
                           case_sha256=h(f"case-{i}"), rubric_sha256=h("rubric"), baseline_slot=i,
                           blind_map_nonce=h(f"nonce-{i}"), not_before=12345))
    return dict(schema="TrainingPrivatePlan.v1", pilot_id="fixture", rounds=rounds, offers=offers)


def test_plan_reuses_exact_ordered_pilot_identity():
    body = frozen_plan()
    plan = parse_training_private_plan(canonical(body))
    requests = frozen_training_requests(plan.pilot_id, plan.rounds)
    assert tuple(o.turn.round_id for o in plan.offers) == tuple(r.round_id for r in requests)
    assert tuple(o.turn.outcome_version for o in plan.offers) == (2, 2)
    assert "synthetic fixture" not in repr(plan)


@pytest.mark.parametrize("case", ["reordered", "duplicate", "zero", "third", "path", "grant",
                                  "bool", "long", "nonascii", "wrongversion", "same_nonce", "same_case"])
def test_plan_rejects_malformed_or_out_of_scope_input(case):
    body = frozen_plan()
    if case == "reordered":
        body["offers"].reverse()
    elif case == "duplicate":
        body["offers"][1] = deepcopy(body["offers"][0])
    elif case == "zero":
        body["offers"].clear()
    elif case == "third":
        body["offers"].append(deepcopy(body["offers"][0]))
    elif case in ("path", "grant"):
        body[case] = "untrusted"
    elif case == "bool":
        body["offers"][0]["not_before"] = True
    elif case == "long":
        body["offers"][0]["message"] += "a" * 8192
    elif case == "nonascii":
        body["offers"][0]["message"] += "ữ"
    elif case == "wrongversion":
        body["offers"][0]["message"] = body["offers"][0]["message"].replace("TrainingDotRequest.v2", "TrainingDotRequest.v1")
    elif case == "same_nonce":
        body["offers"][1]["blind_map_nonce"] = body["offers"][0]["blind_map_nonce"]
    else:
        body["offers"][1]["case_sha256"] = body["offers"][0]["case_sha256"]
    with pytest.raises(ValueError, match="^TRAINING_PRIVATE_PLAN_UNVERIFIED$"):
        parse_training_private_plan(canonical(body))


def test_plan_rejects_noncanonical_duplicate_keys_and_bad_wire():
    raw = canonical(frozen_plan())
    for variant in (raw.rstrip(), raw.replace(b'"schema":', b'"schema":"duplicate","schema":', 1),
                    b"\xff", b" " * 65537, "not bytes"):
        with pytest.raises(ValueError, match="^TRAINING_PRIVATE_PLAN_UNVERIFIED$"):
            parse_training_private_plan(variant)


def test_real_plan_unsigned_proposal_signed_loader_roundtrip(tmp_path, monkeypatch):
    """Real ephemeral signature fixture; native custody is independently tested."""
    import base64
    from contextlib import nullcontext
    from pathlib import Path
    from shutil import which
    from subprocess import run
    from ai_commerce.learning import training_owner_local as local
    from ai_commerce.learning.training_admission import (
        TrainingLaunchBinding, TrainingOwnerEnrollment, prepare_training_admission_body,
    )
    from ai_commerce.learning.training_grade import TrainingGradeAuthority
    from ai_commerce.learning.training_private_plan import private_plan_manifest_digests

    available = which("ssh-keygen")
    if not available:
        pytest.skip("OpenSSH fixture support unavailable")
    executable = Path(available).resolve()
    executable_sha = sha256(executable.read_bytes()).hexdigest()
    owner, grader = "training-owner-test", "training-grader-hostops-01"
    launch = TrainingLaunchBinding("1" * 40, "12345678-abcd-1234-abcd-1234567890ab",
                                   "S-1-5-21-1-2-3-1000", "acct-test", 1, "4" * 64)
    dirs = tmp_path / "private"
    dirs.mkdir(mode=0o700)
    config = dirs / "runtime-config.json"
    def key_policy(name, principal, policy_name):
        private = tmp_path / name
        run([str(executable), "-q", "-t", "ed25519", "-N", "", "-f", str(private)], check=True)
        policy = dirs / policy_name
        pub = private.with_suffix(".pub").read_text().split()[:2]
        policy.write_bytes((" ".join([principal, *pub])+"\n").encode("ascii"))
        return private, policy, sha256(policy.read_bytes()).hexdigest()
    owner_private, owner_policy, owner_sha = key_policy("owner", owner, "training-v2-owner.allowed_signers")
    _, grader_policy, grader_sha = key_policy("grader", grader, "training-v2-grader.allowed_signers")
    enrolled = TrainingOwnerEnrollment(owner, owner_policy, owner_sha, executable, executable_sha,
                                        grader, grader_sha)
    authority = TrainingGradeAuthority(grader, grader_policy, grader_sha, executable, executable_sha)
    raw_plan = canonical(frozen_plan())
    plan_path = dirs / "training-v2-pilot.json"
    plan_path.write_bytes(raw_plan)
    manifests = private_plan_manifest_digests(raw_plan, launch, authority)
    proposal = prepare_training_admission_body(enrolled, launch, manifests, authority,
                                               issued_at=90, expires_at=200, now=100)
    body_file = tmp_path / "grant-body"
    body_file.write_bytes(canonical(proposal))
    run([str(executable), "-Y", "sign", "-f", str(owner_private), "-n",
         "training-v2-owner-admission@ai-commerce", str(body_file)], check=True, capture_output=True)
    admission = canonical({"body": proposal,
                           "signature_b64": base64.b64encode(body_file.with_suffix(".sig").read_bytes()).decode()})
    (dirs / "training-v2-owner-admission.json").write_bytes(admission)
    monkeypatch.setattr(local, "_owned_bytes", lambda path, *_: path.read_bytes())
    monkeypatch.setattr(local, "windows_training_verifier_custody", lambda path, digest: nullcontext(path))
    args = dict(config=config, repository_root=tmp_path / "repo", launch=launch, enrollment=enrolled,
                grader=authority, revalidate_owner=lambda: None, now=lambda: 100)
    loaded = local.load_owner_training_inputs(**args)
    assert loaded.manifests == manifests and loaded.grant == admission
    assert loaded.plan_sha256 == sha256(raw_plan).hexdigest()
    assert not (dirs / "training-v2.sqlite3").exists()
    wrong = frozen_plan()
    wrong["offers"][1]["message"] += " changed"
    plan_path.write_bytes(canonical(wrong))
    with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
        local.load_owner_training_inputs(**args)
    assert not (dirs / "training-v2.sqlite3").exists()


def test_protected_owner_composition_has_no_start_and_no_account_fallback(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from ai_commerce.learning import training_owner_local as local, training_verifier_custody as binary
    from ai_commerce.learning.training_private_plan import private_plan_manifest_digests
    from ai_commerce.wakehub_runtime import runner as r

    raw = canonical(frozen_plan())
    plan = parse_training_private_plan(raw)
    pins = {"schema": "TrainingOwnerSetupPins.v1", "owner_principal": "training-owner-test",
            "owner_policy_sha256": "1" * 64, "grader_principal": "training-grader-hostops-01",
            "grader_policy_sha256": "2" * 64, "verifier_sha256": "3" * 64}
    runtime = NS(raw={r._TRAINING_OWNER_SETUP_CONFIG: pins}, path=tmp_path / "runtime-config.json",
                 principal="S-1-5-21-1-2-3-1000", project=NS(account_id="acct-test"),
                 registration=NS(source_sha="a"*40, project_only=True,
                     binding=NS(route_id="decision-project", generation=2)))
    calls = []
    chrome = NS(runtime=runtime, _training_live_run=("b" * 40, "12345678-abcd-1234-abcd-1234567890ab"),
                _operational_custody=lambda: calls.append("custody"))
    fake_url = "fixture-owner-dot"
    monkeypatch.setattr(r, "_read_dot_target_env", lambda: (fake_url, None))
    monkeypatch.setattr(r.cdp_doorbell, "_validate_dot_target_url",
                        lambda url, **kw: "d"*64 if url == fake_url else None)
    monkeypatch.setattr(binary, "_windows_system_directory", lambda: tmp_path / "System32")
    def load(**kw):
        calls.append("read")
        assert kw["launch"].source_sha == "b" * 40 and kw["launch"].account_id == "acct-test"
        assert kw["enrollment"].public_signer_sha256 == pins["owner_policy_sha256"]
        assert kw["grader"].allowed_signers_sha256 == pins["grader_policy_sha256"]
        return local.TrainingOwnerLocalInputs(plan, kw["enrollment"], kw["grader"], b"fixture-grant",
            private_plan_manifest_digests(raw, kw["launch"], kw["grader"]), sha256(raw).hexdigest())
    monkeypatch.setattr(local, "load_owner_training_inputs", load)
    composition = r._compose_training_owner_from_protected_pins(chrome, tmp_path)
    assert composition.job.grant == b"fixture-grant" and len(composition.job.offers) == 2
    assert [o.turn.round_id for o in composition.job.offers] == [o.turn.round_id for o in plan.offers]
    assert calls.count("read") == 1 and not (tmp_path / "training-v2.sqlite3").exists()
    runtime.project.account_id = None
    with pytest.raises(r.RuntimeHold, match="TRAINING_NATIVE_ACCOUNT_OR_RUN_UNVERIFIED"):
        r._compose_training_owner_from_protected_pins(chrome, tmp_path)
    assert calls.count("read") == 1
    runtime.project.account_id = "acct-test"
    flat = pins | {"schema":"TrainingOwnerSetupPins.v2","trust_mode":"OWNER_LOCAL_TRUE_FLAT"}
    assert r._training_owner_setup_pins(flat) == flat
    for malformed in (flat | {"trust_mode":"ISOLATED_ACCOUNT"}, flat | {"schema":"TrainingOwnerSetupPins.v1"},
                      pins | {"schema":"TrainingOwnerSetupPins.v2"}, pins | {"path": "not-authorized"}, pins | {"grader_principal": "training-grader-other"},
                      pins | {"grader_policy_sha256": pins["owner_policy_sha256"]}):
        with pytest.raises(r.RuntimeHold, match="TRAINING_OWNER_SETUP_PINS_INVALID"):
            r._training_owner_setup_pins(malformed)
    monkeypatch.setattr(local, "load_owner_training_inputs", lambda **kw: None)
    assert r._compose_training_owner_from_protected_pins(chrome, tmp_path) is None
