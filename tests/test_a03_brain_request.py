from datetime import datetime
from dataclasses import replace
import json

import pytest

from ai_commerce.opportunity.bridge.cli import run_automation
from ai_commerce.production_orchestration.a03_brain_request import (
    A03CreativeBrainRequest, discover_a03_brain_intakes, render_a03_brain_dot_carrier,
)
from ai_commerce.production_orchestration.contracts import (
    LocalAuthorization, OrchestrationError, bytes_digest,
)
from ai_commerce.production_orchestration.orchestrator import ProductionPipelineOrchestrator
from test_production_orchestration import (
    _m00_mint_verified_research_observation, _m00_synthetic_research_payload,
)


def test_existing_exact_intake_is_the_rediscoverable_obligation(tmp_path, monkeypatch):
    source = "3" * 40
    grant = LocalAuthorization(journey_id="journey:w1", cycle_id="w1", job_id="w1", source_sha=source,
                               authorization_ref="offline-fixture")
    root, state = tmp_path / "prod", tmp_path / "a10"
    effects = ("IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF")
    owner = ProductionPipelineOrchestrator(state_dir=root, source_sha=source, local_authorization=grant)
    monkeypatch.setattr(type(owner), "_research_receiver_now", staticmethod(
        lambda: datetime.fromisoformat("2026-12-14T14:00:00+00:00")))
    request = dict(schema_version="A10ResearchRequest.v1", job_id=grant.job_id, source_sha=source,
                   objective="Synthetic scope check", market="US", locale="en-US",
                   as_of="2026-12-14T00:00:00Z", lookback_days=30, topic=None, allowed_effects=list(effects))
    pending = run_automation(request, base_dir=state, source_sha=source, state_dir=state,
                             mode="brain-research", permissions=effects, production=owner)
    req_sha = pending["research_request_sha256"]
    assert owner.inspect_a03_brain_request(req_sha) == ("WAIT_M00_RECEIPT", None)
    obs = _m00_mint_verified_research_observation(
        monkeypatch, request_sha256=req_sha, payload=_m00_synthetic_research_payload(selected="c_beta"))
    receipt, _ = owner.accept_a10_research_result(req_sha, observation=obs)
    assert owner.inspect_a03_brain_request(req_sha) == ("NOT_OBSERVED", None)
    output, dispatch = owner.continue_a10_research(req_sha)
    proof = dispatch.event.receipt
    reopened = ProductionPipelineOrchestrator(state_dir=root, source_sha=source, local_authorization=grant)
    def no_effect(*args, **kwargs):
        pytest.fail("A03 request discovery cannot write or dispatch")
    monkeypatch.setattr(type(owner), "_database", no_effect)
    monkeypatch.setattr(type(owner), "dispatch_local", no_effect)
    selection = dict(state_dir=root, a10_state_dir=state, authorization_ref=grant.authorization_ref,
                     source_sha=source, request_not_before=request["as_of"])
    first = owner.inspect_a03_brain_request(req_sha)
    second = reopened.inspect_a03_brain_request(req_sha)
    assert first == second
    status, typed = first
    assert status == "A03_BRAIN_REQUEST_READY"
    wire = json.loads(typed.request_bytes)
    artifact = root / "creative" / "briefs" / (proof.output_sha256 + ".json")
    assert typed.brief_bytes == artifact.read_bytes()
    assert discover_a03_brain_intakes(**selection) == ((req_sha, typed),)
    assert discover_a03_brain_intakes(**selection, a10_request_sha256="e" * 64) == ()
    for overrides in ({"source_sha": "e" * 40}, {"authorization_ref": "else"},
                      {"request_not_before": "2026-12-14T00:00:01Z"}):
        assert discover_a03_brain_intakes(**{**selection, **overrides}) == ()
    assert wire["brief"] == output["brief"]
    # The normal producer fixture emits a much larger brief than the current
    # exact Dot composer can carry. Do not let a short artificial fixture hide
    # the need for an approved exact-byte retrieval path.
    assert len(typed.request_bytes) > 8192
    with pytest.raises(OrchestrationError, match="A03_BRAIN_REQUEST_TOO_LARGE"):
        render_a03_brain_dot_carrier(typed, "f" * 64)
    reference = render_a03_brain_dot_carrier(typed, "f" * 64, exact_read_ref=("d" * 64, "e" * 64))
    assert len(reference) <= 8192
    reader = json.loads(reference.splitlines()[-1])
    assert reader["schema_version"] == "A03OwnerLocalRead.v1"
    assert reader["request_sha256"] == bytes_digest(typed.request_bytes)
    assert reader["request_bytes_count"] == len(typed.request_bytes)
    assert reader["brief_sha256"] == typed.brief_sha256
    assert "brief" not in reader and str(tmp_path).encode() not in reference
    assert wire["intake_receipt_sha256"] == proof.sha256
    assert wire["brief_sha256"] == bytes_digest(typed.brief_bytes)
    assert wire["bounds"] == {"concept_count": 2, "max_revisions": 1, "stop_before": "A04"}
    assert str(tmp_path) not in typed.request_bytes.decode()
    assert "authorization_ref" not in wire
    assert reopened.inspect_a10_downstream(req_sha, receipt, obs.assistant_bytes) == (
        "A03_INTAKE_VERIFIED", proof.sha256)
    with pytest.raises(OrchestrationError, match="A03_BRAIN_INTAKE_SCOPE_MISMATCH"):
        A03CreativeBrainRequest.from_intake(
            authorization=replace(grant, job_id="different"), receipt=proof, brief_bytes=typed.brief_bytes)
    artifact.write_bytes(typed.brief_bytes + b" ")
    with pytest.raises(OrchestrationError, match="INVOCATION_WITNESS_MISMATCH"):
        reopened.inspect_a03_brain_request(req_sha)


def test_carrier_preserves_whole_unicode_task_and_refuses_post_escape_oversize(monkeypatch):
    import json
    from ai_commerce.production_orchestration.a03_brain_request import A03CreativeBrainRequest, render_a03_brain_dot_carrier
    from ai_commerce.production_orchestration.contracts import OrchestrationError
    from ai_commerce.remote.cdp_doorbell import A03BrainDotReturn

    mock_task = A03CreativeBrainRequest("a" * 40, "j", "c", "job", "b" * 64, "receipt",
                                        "d" * 64, b"{}")
    small = {"correlation_id": "real-01", "brief": {"title": "Chuyện ở Việt Nam"}}
    monkeypatch.setattr(A03CreativeBrainRequest, "to_dict", lambda _: small)
    encoded = render_a03_brain_dot_carrier(mock_task, "f" * 64)
    assert encoded.isascii() and json.loads(encoded.splitlines()[-1]) == small
    assert b"ConceptDraft{" in encoded and b"ProductionPackageSpec{" in encoded
    assert b"ScriptSegment{" in encoded and b"generation_status=NOT_GENERATED" in encoded
    assert A03BrainDotReturn(mock_task.request_sha256, "f" * 64, "real-01").matches_request(encoded.decode("ascii"))
    large = {"correlation_id": "real-01", "brief": {"title": "🎬" * 900}}
    monkeypatch.setattr(A03CreativeBrainRequest, "to_dict", lambda _: large)
    with pytest.raises(OrchestrationError, match="A03_BRAIN_REQUEST_TOO_LARGE"):
        render_a03_brain_dot_carrier(mock_task, "f" * 64)


@pytest.mark.parametrize("command", ["supervise", "run", "register", "project-agy-procedure"])
def test_pinned_reader_bootstrap_denies_other_commands_before_native_access(command, monkeypatch, capsys):
    from types import SimpleNamespace
    import sys
    from ai_commerce.wakehub_runtime import a03_reader_bootstrap as boot

    monkeypatch.setattr(boot, "os", SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(boot, "sys", SimpleNamespace(argv=["reader.py", command],
                                                  flags=SimpleNamespace(isolated=1, no_site=1),
                                                  dont_write_bytecode=True, modules={}))

    def unexpected(*args):
        pytest.fail("non-reader command reached Windows native access")

    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(OpenKey=unexpected))
    assert boot.main() == 2
    assert json.loads(capsys.readouterr().out)["code"] == "A03_BRAIN_READER_BOOTSTRAP_UNVERIFIED"
