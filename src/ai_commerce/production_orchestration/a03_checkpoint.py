"""Dormant owner composition for exact A10 intake -> R2 -> R3 (no A04).

Only a protected native caller may supply owner policy and native evidence. This
module is not enrollment, a CLI, a source of grants, or a runtime activation.
"""
from dataclasses import dataclass

from ai_commerce.creative._validation import CreativeValidationError
from ai_commerce.creative.briefs import brief_digest
from ai_commerce.creative.live import (
    LiveCreativeReasoner, _client_transport, select_reasoning_provider,
)
from ai_commerce.creative.sidecars import CreativeSidecarStore
from ai_commerce.creative.store import CreativeStore
from ai_commerce.creative.standing_policy import resolve_a03_production_authorization
from ai_commerce.creative.v2 import (
    A03CreativeCycleJob, A03CreativeProductionJob, CreativeJobProvenance,
    ModelConfiguration, run_creative_cycle, run_creative_production,
)
from ai_commerce.opportunity.signals.files import local_path, read_local
from ai_commerce.opportunity.bridge.schemas import MAX_A03_BRIEF_BYTES

from .contracts import bytes_digest, require
from .orchestrator import ProductionPipelineOrchestrator


@dataclass(frozen=True, slots=True)
class A03CheckpointResult:
    status: str
    intake_sha256: str | None = None
    cycle_sha256: str | None = None
    production_sha256: str | None = None
    package_sha256: str | None = None
    failure: str | None = None


def continue_a03_checkpoint(
    owner: ProductionPipelineOrchestrator, request_sha256: str, *,
    expected_intake_sha256: str, reasoner: LiveCreativeReasoner,
    owner_policy_bytes: bytes, native_account_binding_sha256: str | None,
    native_credits_disabled: bool,
) -> A03CheckpointResult:
    """Resume only the existing committed intake, using fixed R2/R3 slots.

    The trusted host supplies its existing owner policy and independently
    observed account/credit setting; neither can be sourced from the brief. Existing creative claims remain the
    only effect fence; interrupted steps use their ordinary no-retry path.
    """
    require(type(owner) is ProductionPipelineOrchestrator, "A03_OWNER_REQUIRED")
    m00 = owner.inspect_a10_research(request_sha256)
    if m00 is None:
        return A03CheckpointResult("WAIT_M00_RECEIPT")
    state, proof = owner._inspect_a10_downstream_receipt(request_sha256, *m00)
    if state != "A03_INTAKE_VERIFIED":
        return A03CheckpointResult(state)
    require(proof is not None and proof.sha256 == expected_intake_sha256,
            "A03_INTAKE_PIN_MISMATCH")
    config = reasoner.config if type(reasoner) is LiveCreativeReasoner else None
    if type(config) is not ModelConfiguration:
        return A03CheckpointResult("HOLD", proof.sha256, failure="NATIVE_ADAPTER_UNVERIFIED")
    try:
        authorization = resolve_a03_production_authorization(
            owner_policy_bytes, route="a10-m05-to-a03", stage="R2", config=config,
            native_account_binding_sha256=native_account_binding_sha256,
            native_credits_disabled=native_credits_disabled,
        )
    except CreativeValidationError as exc:
        return A03CheckpointResult("HOLD", proof.sha256, failure=str(exc))
    transport = _client_transport(reasoner.client)
    if (reasoner.execution_mode != "MODEL" or transport is None
            or not transport.authenticated_kind or transport.provider != config.provider):
        return A03CheckpointResult("HOLD", proof.sha256, failure="NATIVE_ADAPTER_UNVERIFIED")
    for operation in ("EXPLORE", "CRITIQUE", "SELECT", "DEVELOP", "PRODUCE_PACKAGE"):
        route = select_reasoning_provider(config.provider, operation)
        if (route is None or route.unavailable_reason is not None
                or route.transport_id != transport.transport_id):
            return A03CheckpointResult("HOLD", proof.sha256, failure="NATIVE_ROUTE_UNAVAILABLE")

    grant = owner._grant()
    store = CreativeStore(local_path(owner._state_dir / "creative"))
    path = local_path(store.root / "briefs" / (proof.output_sha256 + ".json"))
    require(proof.artifact_ref is not None and local_path(proof.artifact_ref) == path
            and bytes_digest(read_local(path, limit=MAX_A03_BRIEF_BYTES)) == proof.output_sha256,
            "A03_INTAKE_ARTIFACT_MISMATCH")
    brief = store.load_brief(proof.output_sha256)
    require(brief_digest(brief) == proof.output_sha256, "A03_INTAKE_ARTIFACT_MISMATCH")

    base = dict(journey_id=grant.journey_id, cycle_id=grant.cycle_id, attempt=1,
                correlation_id="a03-intake:" + proof.sha256,
                configuration=config, provenance=CreativeJobProvenance(
                    "ai_commerce.production_orchestration:a03_checkpoint",
                    proof.receipt_ref, proof.sha256,
                ))
    sidecars = CreativeSidecarStore(store)
    cycle_job = A03CreativeCycleJob.create(
        brief, count=2, max_revisions=1, job_id=grant.job_id + ":r2", **base)
    cycle = run_creative_cycle(cycle_job, sidecars, reasoner, authorization=authorization)
    # A concurrent observer can return an uncommitted HOLD; do not claim durable
    # evidence for it and never let that observer create a production claim.
    if cycle.status != "CREATIVE_COMPLETE":
        saved = (sidecars.load_cycle(cycle_job) if sidecars.has_cycle_result(cycle_job) else None)
        return A03CheckpointResult(cycle.status, proof.sha256,
                                   saved.digest if saved == cycle else None, failure=cycle.failure)
    saved_cycle = sidecars.load_cycle(cycle_job)
    require(saved_cycle == cycle and saved_cycle.authorization == authorization,
            "A03_CYCLE_READBACK_MISMATCH")
    production_job = A03CreativeProductionJob.from_cycle(
        saved_cycle, job_id=grant.job_id + ":r3", **base)
    result = run_creative_production(
        production_job, sidecars, reasoner, authorization=authorization, production=None)
    saved_result = (sidecars.load_production_result(production_job)
                    if sidecars.has_production_result(production_job) else None)
    if result.status != "CREATIVE_COMPLETE":
        return A03CheckpointResult(result.status, proof.sha256, saved_cycle.digest,
                                   saved_result.digest if saved_result == result else None, failure=result.failure)
    require(saved_result == result and result.package is not None, "A03_PRODUCTION_READBACK_MISMATCH")
    package = sidecars.load_production_package_by_digest(result.package.digest)
    require(package == result.package, "A03_PACKAGE_READBACK_MISMATCH")
    return A03CheckpointResult("CREATIVE_COMPLETE", proof.sha256, saved_cycle.digest,
                               result.digest, package.digest)
