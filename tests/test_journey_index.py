from datetime import datetime
import hashlib
import json
import subprocess
import sys

import pytest

from ai_commerce.opportunity.bridge.cli import run_automation
from ai_commerce.production_orchestration.contracts import LocalAuthorization, bytes_digest, digest
from ai_commerce.production_orchestration.journey_index import inspect_journey
from ai_commerce.production_orchestration.orchestrator import ProductionPipelineOrchestrator
from test_production_orchestration import (
    _m00_mint_verified_research_observation, _m00_synthetic_research_payload,
)


def _fixture(tmp_path, monkeypatch, *, assumption=False):
    job = "a10_a03_e2e_real_01" if assumption else "w1"
    grant = LocalAuthorization(journey_id="real01" if assumption else "journey:w1",
                               cycle_id="real01" if assumption else "w1", job_id=job,
                               source_sha="3" * 40, authorization_ref="offline-fixture")
    production, a10 = tmp_path / "prod", tmp_path / "a10"
    effects = ("IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF")
    owner = ProductionPipelineOrchestrator(state_dir=production, source_sha=grant.source_sha,
                                           local_authorization=grant)
    monkeypatch.setattr(type(owner), "_research_receiver_now", staticmethod(
        lambda: datetime.fromisoformat("2026-12-14T14:00:00+00:00")))
    request = dict(schema_version="A10ResearchRequest.v1", job_id=grant.job_id,
                   source_sha=grant.source_sha, objective="Sensitive fixture objective",
                   market="VN" if assumption else "US", locale="vi-VN" if assumption else "en-US",
                   as_of="2026-12-14T00:00:00Z", lookback_days=30, topic=None,
                   allowed_effects=list(effects))
    pending = run_automation(request, base_dir=a10, source_sha=grant.source_sha, state_dir=a10,
                             mode="brain-research", permissions=effects, production=owner)
    args = dict(state_dir=production, a10_state_dir=a10, authorization_ref=grant.authorization_ref,
                request_sha256=pending["research_request_sha256"], job_id=job)
    return owner, args


def _accept(owner, args, monkeypatch):
    obs = _m00_mint_verified_research_observation(
        monkeypatch, request_sha256=args["request_sha256"],
        payload=_m00_synthetic_research_payload(selected="c_beta"))
    receipt, _ = owner.accept_a10_research_result(args["request_sha256"], observation=obs)
    return receipt, obs


def _snapshot(path):
    return {p.relative_to(path).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in path.rglob("*") if p.is_file()}


def _forbid_effects(monkeypatch):
    def no_effect(*args, **kwargs):
        pytest.fail("projection must not dispatch or write")
    monkeypatch.setattr(ProductionPipelineOrchestrator, "_database", no_effect)
    monkeypatch.setattr(ProductionPipelineOrchestrator, "dispatch_local", no_effect)


def test_exact_projection_readonly_owner_proofs(tmp_path, monkeypatch):
    owner, args = _fixture(tmp_path, monkeypatch)
    receipt, obs = _accept(owner, args, monkeypatch)
    output, dispatch = owner.continue_a10_research(args["request_sha256"])
    proof = dispatch.event.receipt
    status, task = owner.inspect_a03_brain_request(args["request_sha256"])
    assert status == "A03_BRAIN_REQUEST_READY"
    before = _snapshot(tmp_path)
    _forbid_effects(monkeypatch)
    result = inspect_journey(**args)
    assert result == inspect_journey(**args)
    assert _snapshot(tmp_path) == before
    assert result["status"] == "REGISTERED_REQUEST_VERIFIED"
    assert result["request"]["raw_sha256"] == before["a10/w1/research_request.json"]
    assert result["stages"]["M00"]["receipt"]["canonical_record_sha256"] == digest(receipt)
    assert result["stages"]["M00"]["receipt"]["raw_sha256"] == before["a10/w1/research_receipt.json"]
    assert result["stages"]["M00"]["response"]["raw_sha256"] == bytes_digest(obs.assistant_bytes)
    assert result["stages"]["M00"]["market_research_pass"] == "NOT_ESTABLISHED"
    assert result["stages"]["M00"]["capture_provenance"] == "BRAIN_REPORTED_NOT_PROVIDER_AUTHENTICATED"
    assert result["stages"]["M00"]["factual_status"] == "UNVERIFIED"
    assert result["stages"]["M01"]["logical_fields"]["source_hashes"] == digest(output["source_hashes"])
    assert result["stages"]["M03"]["status"] == "NOT_OBSERVED"
    assert result["stages"]["M05"]["content_brief"]["raw_sha256"] == before["a10/w1/brief.json"]
    assert result["a03"]["intake_receipt"]["canonical_record_sha256"] == proof.sha256
    assert result["a03"]["content_brief"]["raw_sha256"] == proof.output_sha256
    assert result["a03"]["derived_request_sha256"] == task.request_sha256
    assert result["a03"]["R2"] == result["a03"]["R3"] == "NOT_OBSERVED"
    serialized = json.dumps(result)
    assert str(tmp_path) not in serialized and "offline-fixture" not in serialized
    assert "Sensitive fixture objective" not in serialized
    cli = subprocess.run([sys.executable, "-m", "ai_commerce.production_orchestration.journey_index",
                          *[arg for k, v in args.items() for arg in ("--" + k.replace("_", "-"), str(v))]],
                         capture_output=True, text=True, check=True)
    assert json.loads(cli.stdout) == result
    assert _snapshot(tmp_path) == before


def test_projection_absent_scope_and_unknown(tmp_path, monkeypatch):
    owner, args = _fixture(tmp_path, monkeypatch)
    pending = inspect_journey(**args)
    assert pending["a03"]["request_status"] == "WAIT_M00_RECEIPT"
    assert pending["stages"]["M00"]["status"] == "NOT_OBSERVED"
    for override in ({"job_id": "wrong"}, {"authorization_ref": "wrong"},
                     {"request_sha256": "e" * 64}, {"a10_state_dir": tmp_path / "wrong"},
                     {"state_dir": tmp_path / "wrong"}):
        miss = inspect_journey(**(args | override))
        assert miss["status"] == "UNVERIFIED_OR_NOT_OBSERVED" and "scope" not in miss
    assert not (tmp_path / "wrong").exists()
    _accept(owner, args, monkeypatch)
    owner.continue_a10_research(args["request_sha256"])
    with owner._database() as db:
        db.execute("UPDATE outbox SET state='UNKNOWN'")
    before = _snapshot(tmp_path)
    _forbid_effects(monkeypatch)
    value = inspect_journey(**args)
    assert value["a03"]["request_status"] == "UNKNOWN"
    assert value["stages"]["M05"]["status"] == "NOT_OBSERVED"
    assert "intake_receipt" not in value["a03"]
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("target", ["request", "response", "receipt", "producer", "brief", "creative", "missing"])
def test_no_claim_when_owner_evidence_tampered(tmp_path, monkeypatch, target):
    owner, args = _fixture(tmp_path, monkeypatch)
    _accept(owner, args, monkeypatch)
    _, dispatch = owner.continue_a10_research(args["request_sha256"])
    proof = dispatch.event.receipt
    job = args["a10_state_dir"] / args["job_id"]
    from pathlib import Path
    selected = {
        "request": job / "research_request.json", "response": job / "research_response.json",
        "receipt": job / "research_receipt.json", "producer": Path(proof.spec.local_handoff.producer_result_ref),
        "brief": job / "brief.json", "creative": Path(proof.artifact_ref), "missing": job / "research_response.json",
    }[target]
    if target == "missing":
        selected.unlink()
    else:
        selected.write_bytes(selected.read_bytes() + b" ")
    _forbid_effects(monkeypatch)
    before = _snapshot(tmp_path)
    assert inspect_journey(**args)["status"] == "UNVERIFIED_OR_NOT_OBSERVED"
    assert _snapshot(tmp_path) == before


def test_owner_assumption_is_not_real_m00(tmp_path, monkeypatch):
    owner, args = _fixture(tmp_path, monkeypatch, assumption=True)
    authority = dict(approval_sha256="b" * 64, native_run_sha256="c" * 64,
                     reservation_id="d" * 64, product="fold-flat-laundry-rack", revalidate=lambda: None)
    complete, _ = owner._record_owner_assumption(args["request_sha256"], **authority)
    assert owner._dispatch_owner_assumption(
        complete.spec.idempotency_key, approval_sha256=authority["approval_sha256"],
        native_run_sha256=authority["native_run_sha256"], revalidate=lambda: None).status == "SUCCESS"
    before = _snapshot(tmp_path)
    _forbid_effects(monkeypatch)
    result = inspect_journey(**args)
    assert result["selection_provenance"] == "OWNER_ASSUMPTION"
    assert result["assumption"]["factual_status"] == "UNVERIFIED"
    assert result["stages"]["M00"]["status"] == "NOT_OBSERVED"
    assert all(result["stages"][f"M{i:02d}"]["status"] == "BYPASSED_OWNER_ASSUMPTION"
               for i in range(1, 6))
    assert result["a03"]["request_status"] == "A03_BRAIN_REQUEST_READY"
    assert result["a03"]["R3"] == "NOT_OBSERVED"
    assert _snapshot(tmp_path) == before

@pytest.mark.parametrize("outcome", ["NO_SUITABLE_OPPORTUNITY", "INSUFFICIENT_EVIDENCE"])
def test_accepted_m00_nonselect_is_not_a03_intake(tmp_path, monkeypatch, outcome):
    owner, args = _fixture(tmp_path, monkeypatch)
    obs = _m00_mint_verified_research_observation(
        monkeypatch, request_sha256=args["request_sha256"],
        payload=_m00_synthetic_research_payload(outcome=outcome))
    owner.accept_a10_research_result(args["request_sha256"], observation=obs)
    before = _snapshot(tmp_path)
    _forbid_effects(monkeypatch)
    result = inspect_journey(**args)
    assert result["stages"]["M00"]["outcome"] == outcome
    assert result["a03"]["request_status"] == outcome
    assert "intake_receipt" not in result["a03"]
    assert result["stages"]["M05"]["status"] == "NOT_OBSERVED"
    assert _snapshot(tmp_path) == before


def test_direct_index_explicit_scope_readback_and_capture_refs(tmp_path, monkeypatch):
    from test_production_orchestration import _m00_direct_fixture as direct_fixture, _m00_direct_write
    owner, req, _, key, scope = direct_fixture(tmp_path, monkeypatch)
    args = dict(**scope, request_sha256=key, job_id=req["job_id"])
    assert inspect_journey(**args)["status"] == "UNVERIFIED_OR_NOT_OBSERVED"
    pending = inspect_journey(**args, direct_research=True)
    assert pending["research_origin"] == "LOCAL_MARK_D_TRANSFER"
    assert pending["native_transport"] == "NOT_VERIFIED"
    assert pending["stages"]["M00"]["status"] == "NOT_OBSERVED"
    assert pending["a03"]["reasoning_boundary"] == "DIRECT_RESULT_NOT_OBSERVED"
    path, sha, _ = _m00_direct_write(tmp_path, key)
    receipt, _ = owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha)
    accepted = inspect_journey(**args, direct_research=True)
    assert accepted["stages"]["M00"]["outcome"] == "SELECT"
    assert accepted["stages"]["M00"]["market_research_pass"] == "NOT_ESTABLISHED"
    assert "normalized_captures" not in accepted["stages"]["M00"]
    _, dispatch = owner.continue_a10_research(key)
    assert dispatch.status == "SUCCESS"
    before = _snapshot(tmp_path)
    _forbid_effects(monkeypatch)
    value = inspect_journey(**args, direct_research=True)
    assert value == inspect_journey(**args, direct_research=True)
    assert value["selection_provenance"] == "ACCEPTED_DIRECT_M00_ROUTE"
    assert value["direct_binding_sha256"] == receipt["direct_binding_sha256"]
    assert value["stages"]["M00"]["response"]["raw_sha256"] == sha
    assert value["stages"]["M00"]["receipt"]["canonical_record_sha256"] == digest(receipt)
    assert value["stages"]["M00"]["native_transport"] == "NOT_VERIFIED"
    assert value["stages"]["M00"]["market_research_pass"] == "NOT_ESTABLISHED"
    captures = value["stages"]["M00"]["normalized_captures"]
    assert len(captures) == 2 and {c["source_key"] for c in captures} == {"s_alpha", "s_beta"}
    for capture in captures:
        assert before["a10/" + capture["path"]] == capture["raw_sha256"]
        assert capture["capture_kind"] == "BRAIN_WEB_RESEARCH_CAPTURE"
        assert "source_ref_sha256" in capture
    manifest = value["stages"]["M00"]["normalized_capture_manifest"]
    assert before["a10/" + manifest["path"]] == manifest["raw_sha256"]
    assert value["a03"]["request_status"] == "A03_BRAIN_REQUEST_READY"
    assert value["a03"]["R2"] == value["a03"]["R3"] == "NOT_OBSERVED"
    assert inspect_journey(**args)["status"] == "UNVERIFIED_OR_NOT_OBSERVED"
    assert inspect_journey(**(args | {"authorization_ref": "other"}), direct_research=True)["status"] == "UNVERIFIED_OR_NOT_OBSERVED"
    assert _snapshot(tmp_path) == before
    serialized = json.dumps(value)
    assert str(tmp_path) not in serialized and scope["authorization_ref"] not in serialized
    cli = subprocess.run([sys.executable, "-m", "ai_commerce.production_orchestration.journey_index",
                         *[arg for k, v in args.items() for arg in ("--" + k.replace("_", "-"), str(v))],
                         "--direct-research"], capture_output=True, text=True, check=True)
    assert json.loads(cli.stdout) == value
    capture_path = scope["a10_state_dir"] / captures[0]["path"]
    capture_path.write_bytes(capture_path.read_bytes() + b" ")
    assert inspect_journey(**args, direct_research=True)["status"] == "UNVERIFIED_OR_NOT_OBSERVED"


@pytest.mark.parametrize("scenario", ["pending", "accepted", "STOP", "REFUSED", "R2", "R3", "unknown", "partial_storage", "partial_corrupt_storage"])
def test_direct_creative_projection_exact_readback_no_effects(tmp_path, monkeypatch, scenario):
    from test_production_orchestration import _m00_direct_fixture, _m00_direct_write
    from test_a03_brain_acceptance import _body, _transfer
    from ai_commerce.creative.sidecars import CreativeSidecarStore
    from ai_commerce.production_orchestration import a03_brain_acceptance as creative

    owner, req, _, key, scope = _m00_direct_fixture(tmp_path, monkeypatch)
    path, sha, _ = _m00_direct_write(tmp_path, key)
    owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha)
    owner.continue_a10_research(key)
    args = dict(**scope, request_sha256=key, job_id=req["job_id"], direct_research=True)
    not_committed = inspect_journey(**args)
    assert not_committed["a03"]["direct_task_status"] == "NOT_COMMITTED"
    task = creative.register_a03_direct_task(owner, key)
    store = CreativeSidecarStore(scope["state_dir"] / "creative")
    response_sha = readback = None
    if scenario != "pending":
        body = _body(task)
        if scenario in ("STOP", "REFUSED"):
            body.update(outcome=scenario, r2={"reason": "Not enough facts"}, r3=None)
        elif scenario == "R2":
            body["r2"]["explore"][0]["source_refs"] = ["not-authorized"]
        elif scenario == "R3":
            body["r3"]["candidate_index"] = 0
        transfer = _transfer(tmp_path, body)
        response_sha = transfer["response_sha256"]
        readback = creative.accept_a03_direct_result(owner, key, **transfer)
        if scenario == "unknown":
            store._path("brain-turn-observations", readback.observation_sha256).unlink()
        elif scenario == "partial_storage":
            store._path("brain-r3-results", readback.r3_sha256).unlink()
        elif scenario == "partial_corrupt_storage":
            store._path("brain-r3-results", readback.r3_sha256).write_bytes(b"{}")
    before = _snapshot(tmp_path)
    _forbid_effects(monkeypatch)

    def no_effect(*args, **kwargs):
        pytest.fail("index cannot save, register, resume or invoke")
    monkeypatch.setattr(CreativeSidecarStore, "_save", no_effect)
    for name in ("register_a03_direct_task", "accept_a03_direct_result", "resume_a03_direct_result"):
        monkeypatch.setattr(creative, name, no_effect)

    value = inspect_journey(**args)
    assert value == inspect_journey(**args)
    assert value["status"] == "REGISTERED_REQUEST_VERIFIED"
    assert value["stages"]["M00"]["market_research_pass"] == "NOT_ESTABLISHED"
    a03 = value["a03"]
    assert a03["direct_task_status"] == "COMMITTED"
    assert a03["direct_binding_sha256"] == task["direct_binding_sha256"]
    assert a03["direct_task"]["raw_sha256"] == before["prod/" + a03["direct_task"]["path"]]
    if scenario == "pending":
        assert a03["reasoning_boundary"] == "DIRECT_RESULT_NOT_OBSERVED"
        assert a03["R2"] == a03["R3"] == "NOT_OBSERVED"
    elif scenario == "unknown":
        assert a03["reasoning_boundary"] == "DIRECT_CUSTODY_UNKNOWN_OR_UNVERIFIED"
        assert a03["R2"] == a03["R3"] == "UNKNOWN"
        assert "original_observation" not in a03 and "package" not in a03
    elif scenario in ("partial_storage", "partial_corrupt_storage"):
        partial = creative.inspect_a04_direct_readiness(owner, key)
        assert partial[0] == "HOLD_A04_DIRECT_PACKAGE_UNVERIFIED" and partial[2] is None
        assert partial[1].r2_sha256 == readback.r2_sha256 and partial[1].r3_sha256 is None
        assert a03["reasoning_boundary"] == "R3_READBACK_UNVERIFIED_R2_RETAINED"
        assert a03["R2"] == "DIRECT_READBACK_VERIFIED" and a03["R3"] == "UNKNOWN"
        assert a03["raw_response_sha256"] == response_sha
        assert a03["r2_receipt"]["raw_sha256"] == readback.r2_sha256
        assert before["prod/" + a03["r2_receipt"]["path"]] == readback.r2_sha256
        assert "r3_receipt" not in a03 and "package" not in a03
        assert a03["a04_readiness"]["status"] == "HOLD_A04_DIRECT_PACKAGE_UNVERIFIED"
    else:
        assert a03["reasoning_boundary"] == readback.status
        assert a03["raw_response_sha256"] == response_sha
        assert a03["raw_response_sha256"] != a03["original_observation"]["raw_sha256"]
        assert a03["native_transport"] == "NOT_VERIFIED"
        assert a03["factual_status"] == "UNVERIFIED" and a03["rights_status"] == "UNKNOWN"
        assert a03["model"] == a03["effort"] == "UNKNOWN"
        for name in ("original_observation", "r2_receipt", "r3_receipt", "package"):
            if name in a03:
                assert a03[name]["raw_sha256"] == before["prod/" + a03[name]["path"]]
        if scenario == "accepted":
            assert a03["R2"] == a03["R3"] == "DIRECT_READBACK_VERIFIED"
            assert a03["package"]["raw_sha256"] == readback.package_sha256
            readiness = creative.inspect_a04_direct_readiness(owner, key)[2]
            assert a03["a04_readiness"]["canonical_record_sha256"] == digest(readiness)
            assert a03["a04_readiness"]["a04_invoked"] is False
            assert a03["a04_readiness"]["storage"] == "READ_ONLY_RECOMPUTED"
        elif scenario in ("STOP", "REFUSED"):
            assert a03["R2"] == "DIRECT_READBACK_VERIFIED" and a03["R3"] == "NOT_APPLICABLE"
            assert "package" not in a03
        elif scenario == "R2":
            assert a03["R2"] == "INVALID_ORIGINAL_RETAINED" and "r2_receipt" not in a03
        else:
            assert a03["R2"] == "DIRECT_READBACK_VERIFIED" and a03["R3"] == "INVALID_R2_RETAINED"
            assert "package" not in a03
    assert _snapshot(tmp_path) == before
    serialized = json.dumps(value)
    assert str(tmp_path) not in serialized and scope["authorization_ref"] not in serialized
    assert "raw_response_utf8" not in serialized


@pytest.mark.parametrize("outcome,has_candidate", [
    ("INSUFFICIENT_EVIDENCE", True),
    ("INSUFFICIENT_EVIDENCE", False),
    ("NO_SUITABLE_OPPORTUNITY", True),
])
def test_direct_nonselect_normalized_artifacts_verified_without_a03(tmp_path, monkeypatch, outcome, has_candidate):
    from test_production_orchestration import _m00_direct_fixture, _m00_direct_write

    owner, req, _, key, scope = _m00_direct_fixture(tmp_path, monkeypatch)
    args = dict(**scope, request_sha256=key, job_id=req["job_id"], direct_research=True)
    # A non-select result may contain usable observations (the actual
    # prior-seen journey did), or no candidate at all. Both are valid.
    payload = _m00_synthetic_research_payload(
        outcome="NO_SUITABLE_OPPORTUNITY" if has_candidate else outcome)
    payload["outcome"] = outcome
    path, sha, _ = _m00_direct_write(tmp_path, key, payload=payload)
    owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha)
    before = _snapshot(tmp_path)
    pending = inspect_journey(**args)
    assert pending["stages"]["M00"]["outcome"] == outcome
    assert pending["stages"]["M00"]["normalized_capture_status"] == "MANIFEST_NOT_OBSERVED"
    assert "normalized_captures" not in pending["stages"]["M00"]
    assert "normalized_capture_manifest" not in pending["stages"]["M00"]
    assert pending["a03"]["request_status"] == outcome
    assert _snapshot(tmp_path) == before

    result, dispatch = owner.continue_a10_research(key)
    assert dispatch is None and result["reason"] != "A03_BRIEF_CREATED"
    before = _snapshot(tmp_path)
    _forbid_effects(monkeypatch)
    index = inspect_journey(**args)
    assert index == inspect_journey(**args)
    m00 = index["stages"]["M00"]
    assert m00["normalized_capture_status"] == "VERIFIED_ARTIFACTS"
    assert m00["outcome"] == outcome and m00["market_research_pass"] == "NOT_ESTABLISHED"
    assert m00["factual_status"] == "UNVERIFIED" and m00["native_transport"] == "NOT_VERIFIED"
    assert len(m00["normalized_captures"]) == (1 if has_candidate else 0)
    for ref in [m00["normalized_capture_manifest"], *m00["normalized_captures"]]:
        assert before["a10/" + ref["path"]] == ref["raw_sha256"]
    if has_candidate:
        assert m00["normalized_captures"][0]["verification_status"] == "BRAIN_RESEARCH_REPORTED_NOT_PROVIDER_VERIFIED"
    assert index["a03"]["request_status"] == outcome
    assert "intake_receipt" not in index["a03"]
    assert index["a03"]["R2"] == index["a03"]["R3"] == "NOT_OBSERVED"
    assert index["stages"]["M05"]["status"] == "NOT_OBSERVED"
    if outcome == "NO_SUITABLE_OPPORTUNITY":
        fields = {"M01": ("source_hashes", "import_ids"), "M02": ("series", "hypotheses"),
                  "M04": ("proposals", "decision")}
        for stage, keys in fields.items():
            observed = index["stages"][stage]
            assert observed["status"] == "RECORDED_IN_VERIFIED_TERMINAL_A10_EVENT"
            assert observed["logical_fields"] == {k: digest(result[k]) for k in keys}
            assert observed["event"]["raw_sha256"] == before["a10/" + observed["event"]["path"]]
            assert observed["event"]["canonical_record_sha256"] == digest(result)
        assert index["stages"]["M03"] == {"status": "NOT_OBSERVED"}
    else:
        assert all(index["stages"][m] == {"status": "NOT_OBSERVED"} for m in ("M01", "M02", "M03", "M04"))
    assert _snapshot(tmp_path) == before
    assert inspect_journey(**{**args, "direct_research": False})["status"] == "UNVERIFIED_OR_NOT_OBSERVED"

    # A materialized job whose normalized bytes disappear or change must not
    # be represented as an ordinary pre-materialization partial.
    if has_candidate:
        capture = scope["a10_state_dir"] / m00["normalized_captures"][0]["path"]
        raw = capture.read_bytes()
        capture.write_bytes(raw + b" ")
        assert inspect_journey(**args)["status"] == "UNVERIFIED_OR_NOT_OBSERVED"
        capture.unlink()
        assert inspect_journey(**args)["status"] == "UNVERIFIED_OR_NOT_OBSERVED"
        capture.write_bytes(raw)
    manifest = scope["a10_state_dir"] / m00["normalized_capture_manifest"]["path"]
    manifest.unlink()
    assert inspect_journey(**args)["status"] == "UNVERIFIED_OR_NOT_OBSERVED"


@pytest.mark.parametrize("tamper", ["event_missing", "decision_missing", "event_hash", "foreign_event",
                                    "resealed_series", "resealed_hypothesis", "resealed_import",
                                    "resealed_proposal", "resealed_decision", "ledger_missing", "ledger_tamper",
                                    "job_binding", "resealed_metrics", "resealed_extra", "ambiguous", "brief"])
def test_direct_no_suitable_terminal_projection_rejects_missing_or_resealed_evidence(tmp_path, monkeypatch, tamper):
    from ai_commerce.core.provenance import canonical_bytes
    from ai_commerce.opportunity.signals import SignalLedger
    from test_production_orchestration import _m00_direct_fixture, _m00_direct_write
    owner, req, _, key, scope = _m00_direct_fixture(tmp_path, monkeypatch)
    args = dict(**scope, request_sha256=key, job_id=req["job_id"], direct_research=True)
    path, sha, _ = _m00_direct_write(tmp_path, key,
        payload=_m00_synthetic_research_payload(outcome="NO_SUITABLE_OPPORTUNITY"))
    owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha)
    result, dispatch = owner.continue_a10_research(key)
    assert dispatch is None and result["reason"] == "NO_SUITABLE_OPPORTUNITY"
    job = scope["a10_state_dir"] / req["job_id"]
    event_path = job / (result["event_id"] + ".json")
    decision_path = job / "decision.json"
    assert inspect_journey(**args)["stages"]["M04"]["status"] == "RECORDED_IN_VERIFIED_TERMINAL_A10_EVENT"
    def reseal(event, *, remove=True):
        event.pop("event_id")
        event["event_id"] = "a10event-" + digest(event)
        if remove:
            event_path.unlink()
        (job / (event["event_id"] + ".json")).write_bytes(canonical_bytes(event) + b"\n")
    if tamper == "event_missing":
        event_path.unlink()
    elif tamper == "decision_missing":
        decision_path.unlink()
    elif tamper == "event_hash":
        event = json.loads(event_path.read_bytes())
        event["source_sha"] = "a" * 40
        event_path.write_bytes(canonical_bytes(event) + b"\n")
    elif tamper == "ledger_missing":
        (job / "signals.sqlite").unlink()
    elif tamper == "ledger_tamper":
        import sqlite3
        # Deliberately bypass append-only triggers only inside this fixture.
        with sqlite3.connect(job / "signals.sqlite") as db:
            db.execute("DROP TRIGGER signals_no_delete")
            db.execute("DELETE FROM signals")
    elif tamper == "job_binding":
        binding = job / "job.json"
        obj = json.loads(binding.read_bytes())
        obj["request_sha256"] = "f"*64
        binding.write_bytes(canonical_bytes(obj) + b"\n")
    elif tamper == "brief":
        (job / "brief.json").write_bytes(b"{}\n")
    else:
        event = json.loads(event_path.read_bytes())
        if tamper == "foreign_event":
            event["research_request_sha256"] = "e"*64
        elif tamper == "resealed_series":
            event["series"][0]["series_id"] = "foreign-series"
        elif tamper == "resealed_hypothesis":
            event["hypotheses"][0]["injected"] = True
        elif tamper == "resealed_import":
            event["import_ids"][0] = "a10-" + "0"*64
        elif tamper == "resealed_proposal":
            event["proposals"][0]["injected"] = True
        elif tamper == "resealed_decision":
            event["decision"]["decision_id"] = "a10decision-" + "f"*64
            event["decision_sha256"] = digest(event["decision"])
            decision_path.write_bytes(canonical_bytes(event["decision"]) + b"\n")
        elif tamper in ("ambiguous", "resealed_metrics"):
            event["metrics"]["tokens"] = 1
        elif tamper == "resealed_extra":
            event["fabricated_receipt"] = "unsupported"
        reseal(event, remove=tamper != "ambiguous")
    before = _snapshot(tmp_path)
    _forbid_effects(monkeypatch)
    def no_import(*a, **k): pytest.fail("read-only projection invoked import")
    monkeypatch.setattr(SignalLedger, "import_bytes", no_import)
    value = inspect_journey(**args)
    assert value == {"schema_version": "A10A03JourneyIndex.v1", "status": "UNVERIFIED_OR_NOT_OBSERVED",
                     "registration_sha256": key}
    assert _snapshot(tmp_path) == before
