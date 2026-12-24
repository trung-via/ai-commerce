"""Local Mark D transfer: offline synthetic contracts, not market or native proof."""
from datetime import datetime
import json

import pytest

from ai_commerce.opportunity.bridge.cli import run_automation
from ai_commerce.opportunity.core.models import direct_research_binding
from ai_commerce.production_orchestration.a03_brain_request import discover_a03_brain_intakes
from ai_commerce.production_orchestration.contracts import (
    LocalAuthorization, OrchestrationError, bytes_digest,
)
from ai_commerce.production_orchestration.orchestrator import ProductionPipelineOrchestrator
from test_production_orchestration import (
    _m00_mint_verified_research_observation, _m00_synthetic_research_payload,
)


def _fixture(tmp_path, monkeypatch, *, job="direct-m00"):
    source = "3" * 40
    grant = LocalAuthorization(journey_id="journey:direct", cycle_id="direct", job_id=job,
                               source_sha=source, authorization_ref="fixture-local-owner")
    root, state = tmp_path / "prod", tmp_path / "a10"
    effects = ("IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF")
    owner = ProductionPipelineOrchestrator(state_dir=root, source_sha=source, local_authorization=grant)
    monkeypatch.setattr(type(owner), "_research_receiver_now", staticmethod(
        lambda: datetime.fromisoformat("2026-12-14T14:00:00+00:00")))
    request = dict(schema_version="A10ResearchRequest.v1", job_id=job, source_sha=source,
                   objective="Synthetic direct transfer scope check", market="US", locale="en-US",
                   as_of="2026-12-14T00:00:00Z", lookback_days=30, topic=None, allowed_effects=list(effects))
    args = dict(base_dir=state, source_sha=source, state_dir=state,
                mode="brain-research", permissions=effects, production=owner)
    pending = run_automation(request, **args, direct_research=True)
    assert pending["status"] == "WAIT" and pending["reason"] == "M00_RESEARCH_PENDING"
    req_sha = pending["research_request_sha256"]
    return owner, request, args, req_sha, dict(state_dir=root, a10_state_dir=state,
                                              authorization_ref=grant.authorization_ref)


def _write(tmp_path, req_sha, *, payload=None, binding=None):
    path = tmp_path / "transfer.json"
    raw = json.dumps({
        **(payload or _m00_synthetic_research_payload()),
        "schema_version": "A10ResearchResult.v1",
        "request_sha256": req_sha,
        "reservation_id": binding or direct_research_binding(req_sha),
    }, sort_keys=True, separators=(",", ":")).encode()
    path.write_bytes(raw)
    return path, bytes_digest(raw), raw


def test_direct_exact_owner_journal_readback_no_wake(tmp_path, monkeypatch):
    owner, request, args, key, scope = _fixture(tmp_path, monkeypatch)
    assert run_automation(request, **args, direct_research=True)["research_request_sha256"] == key
    assert ProductionPipelineOrchestrator.discover_committed_a10_research(**scope) == ()
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_REQUEST_CONFLICT"):
        owner.register_a10_research_request(request=request, a10_state_dir=args["state_dir"],
                                           authorized_effects=args["permissions"])
    assert owner.inspect_a10_research(key) is None
    assert owner.inspect_a03_brain_request(key) == ("WAIT_M00_RECEIPT", None)
    assert ProductionPipelineOrchestrator.open_committed_a10_research(**scope, request_sha256=key) is None
    with pytest.raises(OrchestrationError, match="A10_DIRECT_RESEARCH_SCOPE_INVALID"):
        ProductionPipelineOrchestrator.discover_committed_a10_research(**scope, direct_research=True)
    opened = ProductionPipelineOrchestrator.open_committed_a10_research(
        **scope, request_sha256=key, direct_research=True)
    assert opened is not None and opened[1].accepted_receipt is None
    path, sha, raw = _write(tmp_path, key)
    receipt, duplicate = owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha)
    assert not duplicate
    assert receipt["schema_version"] == "A10DirectResearchReceipt.v1"
    assert receipt["direct_binding_sha256"] == direct_research_binding(key)
    assert receipt["native_transport"] == "NOT_VERIFIED"
    assert receipt["transfer_origin"] == "LOCAL_MARK_D_TRANSFER"
    assert receipt["factual_status"] == "UNVERIFIED" and receipt["cli_execution_receipt"] is None
    assert receipt["reported_model"] == receipt["reported_effort"] == "UNKNOWN"
    assert "reservation_id" not in receipt and "local_correlation" not in receipt
    assert owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha) == (receipt, True)
    assert opened[0].inspect_a10_research(key) == (receipt, raw)
    assert owner.inspect_a10_downstream(key, receipt, raw) == ("NOT_OBSERVED", None)
    result, dispatch = owner.continue_a10_research(key)
    assert result["status"] == "COMPLETE" and result["reason"] == "A03_BRIEF_CREATED", result
    assert dispatch.status == "SUCCESS"
    again, _ = opened[0].continue_a10_research(key)
    assert again == result
    assert ProductionPipelineOrchestrator.discover_committed_a10_research(**scope, include_accepted=True) == ()
    assert discover_a03_brain_intakes(**scope, source_sha=request["source_sha"],
                                      request_not_before=request["as_of"]) == ()
    assert opened[0].inspect_a03_brain_request(key)[0] == "A03_BRAIN_REQUEST_READY"


def test_direct_rejects_cross_origin_bad_raw_and_recovers_exact_orphan(tmp_path, monkeypatch):
    owner, request, args, key, scope = _fixture(tmp_path, monkeypatch)
    path, sha, raw = _write(tmp_path, key)
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_RESPONSE_INVALID"):
        owner.accept_a10_direct_research_result(key, response_path=path, response_sha256="a"*64)
    _, other, _ = _write(tmp_path, key, binding="e"*64)
    with pytest.raises(OrchestrationError):
        owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=other)
    native = _m00_mint_verified_research_observation(
        monkeypatch, request_sha256=key, payload=_m00_synthetic_research_payload(),
        reservation_id=direct_research_binding(key))
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_ORIGIN_MISMATCH"):
        owner.accept_a10_research_result(key, observation=native)
    path.write_bytes(raw)
    with monkeypatch.context() as crash:
        def fail(*args):
            raise RuntimeError("after immutable write")
        crash.setattr(owner, "_journal", fail)
        with pytest.raises(RuntimeError, match="after immutable"):
            owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha)
    assert owner.inspect_a10_research(key) is None
    receipt, duplicate = owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha)
    assert not duplicate
    _, conflicting, _ = _write(tmp_path, key, payload=_m00_synthetic_research_payload(selected="c_alpha"))
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_RESULT_CONFLICT"):
        owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=conflicting)
    assert owner.inspect_a10_research(key) == (receipt, raw)
    (args["state_dir"] / request["job_id"] / "research_response.json").write_bytes(b"{}")
    with pytest.raises(OrchestrationError):
        owner.inspect_a10_research(key)


@pytest.mark.parametrize("outcome", ["INSUFFICIENT_EVIDENCE", "NO_SUITABLE_OPPORTUNITY"])
def test_direct_terminal_no_a03_intake(tmp_path, monkeypatch, outcome):
    owner, request, args, key, scope = _fixture(tmp_path, monkeypatch)
    path, sha, _ = _write(tmp_path, key, payload=_m00_synthetic_research_payload(outcome=outcome))
    receipt, _ = owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha)
    result, dispatch = owner.continue_a10_research(key)
    assert receipt["outcome"] == outcome
    assert result["reason"] != "A03_BRIEF_CREATED"
    assert dispatch is None
    assert owner.inspect_a03_brain_request(key)[0] != "A03_BRAIN_REQUEST_READY"


def test_direct_trusted_owner_scope_and_historical_job_rejected(tmp_path, monkeypatch):
    from dataclasses import replace
    owner, request, args, key, scope = _fixture(tmp_path, monkeypatch)
    path, sha, _ = _write(tmp_path, key)
    opened = ProductionPipelineOrchestrator.open_committed_a10_research(
        **scope, request_sha256=key, direct_research=True)
    wrong = replace(opened[1].grant, authorization_ref="different-owner")
    wrong_owner = ProductionPipelineOrchestrator(state_dir=scope["state_dir"],
                    source_sha=request["source_sha"], local_authorization=wrong)
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_SCOPE_MISMATCH"):
        wrong_owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha)
    assert owner.inspect_a10_research(key) is None
    historical = replace(opened[1].grant, job_id="a10_a03_e2e_real_01")
    old_owner = ProductionPipelineOrchestrator(state_dir=scope["state_dir"],
                    source_sha=request["source_sha"], local_authorization=historical)
    with pytest.raises(OrchestrationError, match="A10_DIRECT_RESEARCH_SCOPE_INVALID"):
        old_owner.register_a10_research_request(
            request={**request, "job_id": historical.job_id},
            a10_state_dir=args["state_dir"], authorized_effects=args["permissions"],
            direct_research=True)
    with pytest.raises(OrchestrationError, match="PERMISSION_DENIED"):
        owner.register_a10_research_request(
            request=request, a10_state_dir=args["state_dir"], authorized_effects=("CREATE_BRIEF",),
            direct_research=True)


def test_native_registration_cannot_be_reinterpreted_as_direct(tmp_path, monkeypatch):
    from dataclasses import replace
    owner, request, args, key, scope = _fixture(tmp_path, monkeypatch)
    opened = ProductionPipelineOrchestrator.open_committed_a10_research(
        **scope, request_sha256=key, direct_research=True)
    grant = replace(opened[1].grant, job_id="native-m00")
    native = ProductionPipelineOrchestrator(state_dir=scope["state_dir"],
                    source_sha=request["source_sha"], local_authorization=grant)
    request = {**request, "job_id": grant.job_id}
    args = {**args, "production": native}
    pending = run_automation(request, **args)
    native_key = pending["research_request_sha256"]
    assert native_key != key
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_REQUEST_CONFLICT"):
        native.register_a10_research_request(
            request=request, a10_state_dir=args["state_dir"],
            authorized_effects=args["permissions"], direct_research=True)
    path, sha, _ = _write(tmp_path, native_key)
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_ORIGIN_MISMATCH"):
        native.accept_a10_direct_research_result(native_key, response_path=path, response_sha256=sha)
    assert native.inspect_a10_research(native_key) is None
    assert ProductionPipelineOrchestrator.discover_committed_a10_research(**scope)[0].request_sha256 == native_key
    assert ProductionPipelineOrchestrator.open_committed_a10_research(
        **scope, request_sha256=native_key, direct_research=True) is None
