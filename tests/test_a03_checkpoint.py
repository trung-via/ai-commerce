import json
from types import SimpleNamespace

import pytest

from ai_commerce.production_orchestration import a03_checkpoint as m
from ai_commerce.production_orchestration.contracts import OrchestrationError

ACCOUNT = "e" * 64
CONFIG = m.ModelConfiguration("antigravity-cli", "gemini-4-neon-high", "high")
POLICY = json.dumps({
    "schema_version": "A03ProductionStandingPolicy.v1", "enabled": True,
    "policy_id": "fixture-only", "route": "a10-m05-to-a03",
    "provider": CONFIG.provider, "model": CONFIG.model, "effort": CONFIG.effort,
    "account_binding_sha256": ACCOUNT, "subscription_only": True,
}).encode()
NATIVE = dict(owner_policy_bytes=POLICY, native_account_binding_sha256=ACCOUNT,
              native_credits_disabled=True)


def owner(monkeypatch, m00, state, proof):
    o = object.__new__(m.ProductionPipelineOrchestrator)
    monkeypatch.setattr(m.ProductionPipelineOrchestrator, "inspect_a10_research",
                        lambda *a: m00)
    monkeypatch.setattr(m.ProductionPipelineOrchestrator, "_inspect_a10_downstream_receipt",
                        lambda *a: (state, proof))
    def no_effect(*a, **k):
        pytest.fail("checkpoint called a provider before preflight or positive durable R2")
    monkeypatch.setattr(m, "run_creative_cycle", no_effect)
    monkeypatch.setattr(m, "run_creative_production", no_effect)
    return o


@pytest.mark.parametrize("state", ["NO_SUITABLE_OPPORTUNITY", "INSUFFICIENT_EVIDENCE", "UNKNOWN"])
def test_existing_noncreative_or_unknown_checkpoint_is_not_dispatched(monkeypatch, state):
    o = owner(monkeypatch, ({}, b""), state, None)
    assert m.continue_a03_checkpoint(o, "req", expected_intake_sha256="pin", reasoner=None,
                                    **NATIVE).status == state


def test_requires_the_exact_original_intake_and_grant(monkeypatch):
    o = owner(monkeypatch, ({}, b""), "A03_INTAKE_VERIFIED", SimpleNamespace(sha256="pin"))
    with pytest.raises(OrchestrationError, match="A03_INTAKE_PIN_MISMATCH"):
        m.continue_a03_checkpoint(o, "req", expected_intake_sha256="other", reasoner=None,
                                  **NATIVE)
    unsafe = {**NATIVE, "native_credits_disabled": False}
    result = m.continue_a03_checkpoint(o, "req", expected_intake_sha256="pin",
                                       reasoner=m.LiveCreativeReasoner(CONFIG), **unsafe)
    assert result.failure == "A03_STANDING_NATIVE_POLICY_UNVERIFIED"


def test_no_configured_native_adapter_does_not_claim_or_infer(monkeypatch):
    o = owner(monkeypatch, ({}, b""), "A03_INTAKE_VERIFIED", SimpleNamespace(sha256="pin"))
    result = m.continue_a03_checkpoint(o, "req", expected_intake_sha256="pin", reasoner=None,
                                       **NATIVE)
    assert result.failure == "NATIVE_ADAPTER_UNVERIFIED"


@pytest.mark.parametrize("case", ["complete", "r2_unknown", "r2_race", "tamper", "wrong_adapter", "wrong_transport"])
def test_wiring_pins_brief_and_omits_a04(monkeypatch, tmp_path, case):
    from ai_commerce.creative.briefs import intake_brief
    store = m.CreativeStore(tmp_path / "creative")
    brief = intake_brief("A short original narrative")
    brief_hash = store.save_brief(brief)
    artifact = store.root / "briefs" / (brief_hash + ".json")
    proof = SimpleNamespace(sha256="1" * 64, artifact_ref=str(artifact),
                            output_sha256=brief_hash, receipt_ref="local:intake")
    o = owner(monkeypatch, ({}, b""), "A03_INTAKE_VERIFIED", proof)
    o._state_dir = tmp_path
    monkeypatch.setattr(type(o), "_grant", lambda self: SimpleNamespace(
        journey_id="j", cycle_id="c", job_id="old-job"))
    reasoner = m.LiveCreativeReasoner(CONFIG)
    monkeypatch.setattr(m.LiveCreativeReasoner, "execution_mode", property(lambda self: "MODEL"))
    monkeypatch.setattr(m, "_client_transport", lambda _: SimpleNamespace(
        authenticated_kind="OFFLINE_TEST_DOUBLE",
        provider="codex-cli" if case == "wrong_adapter" else CONFIG.provider,
        transport_id="wrong" if case == "wrong_transport" else "agy-fixture",
    ))
    # Only mock the source adapter observation here, never native provider proof.
    monkeypatch.setattr(m, "select_reasoning_provider", lambda *a: SimpleNamespace(unavailable_reason=None, transport_id="agy-fixture"))
    grant = m.resolve_a03_production_authorization(POLICY, route="a10-m05-to-a03",
                 stage="R2", config=CONFIG, native_account_binding_sha256=ACCOUNT,
                 native_credits_disabled=True)
    calls = []
    package = SimpleNamespace(digest="package")
    result = SimpleNamespace(status="CREATIVE_COMPLETE", digest="production", package=package)
    cycle = SimpleNamespace(status="CREATIVE_COMPLETE", digest="cycle", authorization=grant)

    def r2(job, sidecars, receiver, *, authorization):
        calls.append("r2")
        assert job.seed.source_brief_digest == brief_hash
        assert job.seed.provenance.source_sha256 == proof.sha256
        assert job.seed.job_id == "old-job:r2"
        if case in ("r2_unknown", "r2_race"):
            return SimpleNamespace(status="HOLD", failure="UNRESOLVED_CYCLE_STEP")
        return cycle

    def r3(job, sidecars, receiver, *, authorization, production):
        calls.append("r3")
        assert production is None
        assert job == "exact-r3"
        return result

    monkeypatch.setattr(m, "run_creative_cycle", r2)
    monkeypatch.setattr(m, "run_creative_production", r3)
    def derive(cls, saved, *, job_id, **kwargs):
        assert saved is cycle and job_id == "old-job:r3"
        return "exact-r3"
    monkeypatch.setattr(m.A03CreativeProductionJob, "from_cycle", classmethod(derive))
    monkeypatch.setattr(m.CreativeSidecarStore, "has_cycle_result", lambda *a: case == "r2_race")
    monkeypatch.setattr(m.CreativeSidecarStore, "load_cycle", lambda *a: cycle)
    monkeypatch.setattr(m.CreativeSidecarStore, "has_production_result", lambda *a: True)
    monkeypatch.setattr(m.CreativeSidecarStore, "load_production_result", lambda *a: result)
    monkeypatch.setattr(m.CreativeSidecarStore, "load_production_package_by_digest", lambda _, d: package)

    if case in ("wrong_adapter", "wrong_transport"):
        got = m.continue_a03_checkpoint(o, "req", expected_intake_sha256=proof.sha256,
                                       reasoner=reasoner, **NATIVE)
        assert got.failure == ("NATIVE_ADAPTER_UNVERIFIED" if case == "wrong_adapter" else "NATIVE_ROUTE_UNAVAILABLE")
        assert not calls
    elif case == "tamper":
        artifact.write_bytes(b"{}")
        with pytest.raises(OrchestrationError, match="A03_INTAKE_ARTIFACT_MISMATCH"):
            m.continue_a03_checkpoint(o, "req", expected_intake_sha256=proof.sha256,
                                      reasoner=reasoner, **NATIVE)
        assert not calls
    else:
        got = m.continue_a03_checkpoint(o, "req", expected_intake_sha256=proof.sha256,
                                       reasoner=reasoner, **NATIVE)
        assert calls == (["r2", "r3"] if case == "complete" else ["r2"])
        assert got.package_sha256 == ("package" if case == "complete" else None)
        assert got.cycle_sha256 == ("cycle" if case == "complete" else None)
