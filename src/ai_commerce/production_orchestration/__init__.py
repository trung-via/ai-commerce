"""Production snapshots and explicitly authorized SOURCE_ONLY local P1/R4 handoff."""

from .contracts import (
    A03PackageHandoff, A04PulseHandoff, DirectLocalHandoff, CONSUMER_ROUTES, LOCAL_ROUTES, LocalAuthorization, LocalHandoff,
    OrchestrationError, ProductionStageCompleted,
    ProductionStageDispatched, ProductionStageReceipt, Provenance,
    ROUTE_OUTPUT_CONTRACTS, RouteAuthorization, StageSpec, bytes_digest, canonical_bytes, digest,
)
from .orchestrator import DispatchResult, ProductionPipelineOrchestrator
from .direct_local_lifecycle import run_direct_local_lifecycle

__all__ = [
    "A03PackageHandoff", "A04PulseHandoff", "DirectLocalHandoff", "CONSUMER_ROUTES", "LOCAL_ROUTES", "LocalAuthorization", "LocalHandoff",
    "DispatchResult", "OrchestrationError",
    "ProductionPipelineOrchestrator", "run_direct_local_lifecycle", "ProductionStageCompleted",
    "ProductionStageDispatched", "ProductionStageReceipt", "Provenance",
    "ROUTE_OUTPUT_CONTRACTS", "RouteAuthorization", "StageSpec",
    "bytes_digest", "canonical_bytes", "digest",
]
