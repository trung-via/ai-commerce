"""Read one committed A10 -> A03 journey, without dispatch or new persistence.

The incumbent owners verify the evidence. This projection is not a receipt,
an authorization, a market-research verdict, or proof of Creative completion.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sqlite3

from ai_commerce.opportunity.core.models import (
    DIRECT_RESEARCH_RECEIPT_SCHEMA, build_research_input_manifest,
    direct_research_binding, verify_research_job_artifacts,
)
from ai_commerce.opportunity.signals.files import local_path, read_local

from .contracts import OrchestrationError, bytes_digest, digest
from .orchestrator import ProductionPipelineOrchestrator, artifact_bytes

_SCHEMA = "A10A03JourneyIndex.v1"
_LOGICAL_FIELDS = {
    "M01": ("source_hashes", "import_ids"),
    "M02": ("series", "hypotheses"),
    "M03": ("insight_ids",),
    "M04": ("proposals", "decision"),
}


def _unverified(request_sha256: str) -> dict:
    return {"schema_version": _SCHEMA, "status": "UNVERIFIED_OR_NOT_OBSERVED",
            "registration_sha256": request_sha256}


def _ref(root: Path, path: Path, owner: str, **hashes: str) -> dict:
    relative = local_path(path).relative_to(local_path(root)).as_posix()
    return {"owner": owner, "path": relative, **hashes}



def _project_direct_creative(owner, request_sha256: str, production: Path, projection: dict) -> None:
    """Read the incumbent direct task and consumer witnesses; no recovery/writes."""
    from ai_commerce.media.generation import _read_brain_sidecar
    from .a03_brain_acceptance import (
        _direct_path, _direct_reference, _direct_store, _direct_task_readback,
        inspect_a04_direct_readiness,
    )

    try:
        store, record = _direct_store(owner, request_sha256)
        key = record["request_sha256"]
        task_path = _direct_path(store, "brain-direct-task-by-request", key)
        original_path = _direct_path(store, "brain-turn-by-request", key)
        if not task_path.exists() and not original_path.exists():
            projection["direct_task_status"] = "NOT_COMMITTED"
            return
        _direct_task_readback(store, record)
        projection.update({
            "direct_task_status": "COMMITTED",
            "direct_binding_sha256": record["direct_binding_sha256"],
            "direct_task": _ref(production, task_path, "Production",
                                raw_sha256=bytes_digest(artifact_bytes(record)),
                                canonical_record_sha256=bytes_digest(artifact_bytes(record))),
        })
        if not original_path.exists():
            # The local original has not been observed; this is not proof
            # of no model invocation and does not authorize another call.
            return
        original_ref = _direct_reference(store, record)
        status, readback, readiness = inspect_a04_direct_readiness(owner, request_sha256)
        if readback is None:
            raise ValueError("DIRECT_CREATIVE_CUSTODY_UNVERIFIED")
        if readback.observation_sha256 != original_ref["observation_sha256"]:
            raise ValueError("DIRECT_CREATIVE_CUSTODY_MISMATCH")
        obs = _read_brain_sidecar(store, "brain-turn-observations", readback.observation_sha256)
        if (obs["request_sha256"] != key
                or obs["direct_binding_sha256"] != record["direct_binding_sha256"]
                or bytes_digest(obs["raw_response_utf8"].encode("utf-8")) != obs["response_sha256"]):
            raise ValueError("DIRECT_CREATIVE_CUSTODY_MISMATCH")

        def sidecar(kind, digest_value):
            return _ref(production, _direct_path(store, kind, digest_value), "Production",
                        raw_sha256=digest_value, canonical_record_sha256=digest_value)

        projection.update({
            "reasoning_boundary": readback.status,
            "native_transport": "NOT_VERIFIED",
            "factual_status": "UNVERIFIED",
            "rights_status": "UNKNOWN",
            "model": "UNKNOWN",
            "effort": "UNKNOWN",
            "skill_invocation_proof": "UNVERIFIED",
            "original_observation": sidecar("brain-turn-observations", readback.observation_sha256),
            "raw_response_sha256": obs["response_sha256"],
            "raw_response_storage": "UTF8_IN_OBSERVATION",
            "R2": "DIRECT_READBACK_VERIFIED" if readback.r2_sha256 else "INVALID_ORIGINAL_RETAINED",
            "R3": "NOT_OBSERVED",
            "a04_readiness": {"status": status},
        })
        if readback.r2_sha256 is not None:
            projection["r2_receipt"] = sidecar("brain-r2-results", readback.r2_sha256)
        if readback.status in ("STOP", "REFUSED"):
            projection["R3"] = "NOT_APPLICABLE"
        elif readback.status == "R3_OUTPUT_INVALID_R2_RETAINED":
            projection["R3"] = "INVALID_R2_RETAINED"
        elif readback.status == "R3_READBACK_UNVERIFIED_R2_RETAINED":
            projection["R3"] = "UNKNOWN"
        if readiness is not None:
            if (readback.r3_sha256 is None or readback.package_sha256 is None
                    or readiness["request_sha256"] != key
                    or readiness["direct_binding_sha256"] != record["direct_binding_sha256"]
                    or readiness["package_sha256"] != readback.package_sha256
                    or readiness["r3_sha256"] != readback.r3_sha256
                    or readiness["a04_invoked"] is not False):
                raise ValueError("DIRECT_CREATIVE_READINESS_MISMATCH")
            projection.update({
                "R3": "DIRECT_READBACK_VERIFIED",
                "r3_receipt": sidecar("brain-r3-results", readback.r3_sha256),
                "package": sidecar("brain-production-packages", readback.package_sha256),
                "a04_readiness": {
                    "status": status, "receipt_id": readiness["receipt_id"],
                    "canonical_record_sha256": digest(readiness),
                    "consumer": "media.generation.inspect_a03_direct_production_package",
                    "storage": "READ_ONLY_RECOMPUTED", "a04_invoked": False,
                    "media_execution": "NOT_ATTEMPTED",
                    "semantic_approval": "NOT_ATTEMPTED",
                },
            })
    except (ValueError, OSError, TypeError, KeyError, RuntimeError):
        # Preserve the separately verified A10/intake projection without
        # confusing unverifiable A03 custody with no original or no effect.
        for key in ("original_observation", "raw_response_sha256", "raw_response_storage",
                    "r2_receipt", "r3_receipt", "package", "a04_readiness"):
            projection.pop(key, None)
        projection.update({"reasoning_boundary": "DIRECT_CUSTODY_UNKNOWN_OR_UNVERIFIED",
                           "R2": "UNKNOWN", "R3": "UNKNOWN",
                           "a04_readiness": {"status": "HOLD_A04_DIRECT_PACKAGE_UNVERIFIED"}})

def inspect_journey(*, state_dir: str | Path, a10_state_dir: str | Path,
                    authorization_ref: str, request_sha256: str, job_id: str,
                    direct_research: bool = False) -> dict:
    """Project exact owner-verified evidence, with no new claim of authority.

    The caller's existing source authorization reference is required and never
    returned. The requested job is checked against the registered scope.
    Absent, incorrectly scoped, and unverifiable roots are deliberately
    indistinguishable to an unverified caller.
    """
    if not isinstance(request_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", request_sha256):
        raise OrchestrationError("JOURNEY_SELECTOR_INVALID")
    if not authorization_ref or not job_id or type(direct_research) is not bool:
        raise OrchestrationError("JOURNEY_SELECTOR_INVALID")
    try:
        opened = ProductionPipelineOrchestrator.open_committed_a10_research(
            state_dir=state_dir, a10_state_dir=a10_state_dir,
            authorization_ref=authorization_ref, request_sha256=request_sha256,
            **({"direct_research": True} if direct_research else {}),
        )
        if opened is None:
            return _unverified(request_sha256)
        owner, candidate = opened
        if candidate.job_id != job_id:
            return _unverified(request_sha256)

        a10 = local_path(a10_state_dir)
        production = local_path(state_dir)
        job = local_path(a10 / candidate.job_id)
        request_path = local_path(job / "research_request.json")
        request_bytes = artifact_bytes(candidate.request) + b"\n"
        if read_local(request_path, limit=256 * 1024 + 16) != request_bytes:
            return _unverified(request_sha256)
        stages = {f"M{i:02d}": {"status": "NOT_OBSERVED"} for i in range(6)}
        result = {
            "schema_version": _SCHEMA,
            "status": "REGISTERED_REQUEST_VERIFIED",
            "registration_sha256": request_sha256,
            "scope": {"job_id": candidate.job_id, "journey_id": candidate.journey_id,
                      "cycle_id": candidate.cycle_id, "registered_source_sha": candidate.source_sha},
            "request": _ref(a10, request_path, "A10", raw_sha256=bytes_digest(request_bytes),
                            canonical_record_sha256=digest(candidate.request)),
            "stages": stages,
            "selection_provenance": "NOT_OBSERVED",
            "a03": {"request_status": "NOT_OBSERVED", "R2": "NOT_OBSERVED", "R3": "NOT_OBSERVED",
                    "reasoning_boundary": "AUTHENTICATED_CUSTODY_NOT_REOPENED"},
        }
        if direct_research:
            result["research_origin"] = "LOCAL_MARK_D_TRANSFER"
            result["native_transport"] = "NOT_VERIFIED"
            result["direct_binding_sha256"] = direct_research_binding(request_sha256)
            result["a03"]["reasoning_boundary"] = "DIRECT_RESULT_NOT_OBSERVED"
        original = owner.inspect_a10_research(request_sha256)
        if original is not None:
            receipt, raw = original
            receipt_path = job / "research_receipt.json"
            saved, receipt_bytes = owner._read_json(receipt_path, limit=1024 * 1024)
            if saved != receipt:
                return _unverified(request_sha256)
            stages["M00"] = {
                "status": "ACCEPTED_RECEIPT_VERIFIED", "outcome": receipt["outcome"],
                "market_research_pass": "NOT_ESTABLISHED",
                "capture_provenance": receipt["capture_provenance"],
                "factual_status": receipt["factual_status"],
                "rights_status": receipt["rights_status"],
                "reported_model": receipt["reported_model"],
                "reported_effort": receipt["reported_effort"],
                "response": _ref(a10, job / "research_response.json", "A10",
                                 raw_sha256=bytes_digest(raw)),
                "receipt": _ref(a10, receipt_path, "A10", raw_sha256=bytes_digest(receipt_bytes),
                                canonical_record_sha256=digest(receipt)),
            }
            if direct_research:
                if (receipt["schema_version"] != DIRECT_RESEARCH_RECEIPT_SCHEMA
                        or receipt["direct_binding_sha256"] != result["direct_binding_sha256"]):
                    return _unverified(request_sha256)
                stages["M00"]["native_transport"] = "NOT_VERIFIED"
                stages["M00"]["transfer_origin"] = "LOCAL_MARK_D_TRANSFER"
                # Normalized M00 evidence belongs to the research owner, not
                # to an A03 selection. The producer commits capture files and
                # their manifest even for terminal non-select outcomes.
                manifest_path = local_path(job / "research_manifest.json")
                if manifest_path.exists():
                    manifest, _ = build_research_input_manifest(
                        candidate.request, request_sha256=request_sha256,
                        research_receipt=receipt, response_bytes=raw)
                    verify_research_job_artifacts(job, {
                        "request": candidate.request, "request_sha256": request_sha256,
                        "research_receipt": receipt, "response_bytes": raw, "manifest": manifest})
                    stages["M00"]["normalized_capture_status"] = "VERIFIED_ARTIFACTS"
                    stages["M00"]["normalized_capture_manifest"] = _ref(
                        a10, manifest_path, "A10",
                        raw_sha256=bytes_digest(artifact_bytes(manifest) + b"\n"),
                        canonical_record_sha256=digest(manifest))
                    stages["M00"]["normalized_captures"] = [
                        {**_ref(a10, job / item["file"], "A10", raw_sha256=item["sha256"]),
                         "source_key": item["primary_source_key"],
                         "source_ref_sha256": digest(item["snapshot"]["source_ref"]),
                         "capture_kind": item["snapshot"]["source_kind"],
                         "verification_status": item["snapshot"]["verification_status"]}
                        for item in manifest["sources"]
                    ]
                elif local_path(job / "job.json").exists():
                    # The producer writes its immutable job binding after the
                    # manifest. Its presence without that manifest is not an
                    # ordinary accepted-but-not-materialized M00.
                    return _unverified(request_sha256)
                else:
                    stages["M00"]["normalized_capture_status"] = "MANIFEST_NOT_OBSERVED"
        if (original is None) != (candidate.accepted_receipt is None):
            return _unverified(request_sha256)
        if original is not None and original[0] != candidate.accepted_receipt:
            return _unverified(request_sha256)

        assumption = owner._read_owner_assumption_for_request(request_sha256)
        if assumption is not None:
            if direct_research != (assumption["schema_version"] == "A10DirectOwnerAssumptionSelected.v1"):
                return _unverified(request_sha256)
            if direct_research:
                if original is not None:
                    return _unverified(request_sha256)
                stages["M00"] = {"status": "BYPASSED_OWNER_ASSUMPTION", "market_research_pass": "NOT_ESTABLISHED"}
            result["selection_provenance"] = "OWNER_ASSUMPTION"
            result["assumption"] = {"owner": "Production", "path": "production.sqlite",
                                    "registration_sha256": request_sha256,
                                    "canonical_record_sha256": digest(assumption),
                                    "factual_status": "UNVERIFIED"}
            for stage in ("M01", "M02", "M03", "M04", "M05"):
                stages[stage] = {"status": "BYPASSED_OWNER_ASSUMPTION"}
            intake_status, proof = owner._inspect_assumption_intake(assumption)
        elif original is not None:
            intake_status, proof = owner._inspect_a10_downstream_receipt(request_sha256, *original)
        else:
            intake_status, proof = "WAIT_M00_RECEIPT", None

        a03_status, task = owner.inspect_a03_brain_request(request_sha256)
        if proof is None:
            if task is not None or a03_status != intake_status:
                return _unverified(request_sha256)
        else:
            if a03_status == "A03_BRAIN_REQUEST_READY":
                if task is None or task.intake_receipt_sha256 != proof.sha256:
                    return _unverified(request_sha256)
            elif a03_status != "A03_BRAIN_REQUEST_TOO_LARGE" or task is not None:
                return _unverified(request_sha256)
            handoff = proof.spec.local_handoff
            if handoff is None or proof.artifact_ref is None:
                return _unverified(request_sha256)
            if assumption is None:
                event_path = local_path(handoff.producer_result_ref)
                event, event_bytes = owner._read_json(event_path)
                if bytes_digest(event_bytes) != handoff.producer_result_sha256:
                    return _unverified(request_sha256)
                event_ref = _ref(a10, event_path, "A10", raw_sha256=bytes_digest(event_bytes),
                                 canonical_record_sha256=digest(event))
                result["selection_provenance"] = (
                    "ACCEPTED_DIRECT_M00_ROUTE" if direct_research else "ACCEPTED_M00_ROUTE")
                if direct_research and stages["M00"].get("normalized_capture_status") != "VERIFIED_ARTIFACTS":
                    # A committed downstream proof previously required the
                    # exact normalized source artifacts; never relax that.
                    return _unverified(request_sha256)
                for stage, fields in _LOGICAL_FIELDS.items():
                    observed = any(event[field] for field in fields)
                    stages[stage] = {
                        "status": ("RECORDED_IN_VERIFIED_M05_EVENT" if observed
                                   else "NOT_OBSERVED"),
                        "event": event_ref,
                        "logical_fields": {field: digest(event[field]) for field in fields},
                    }
                stages["M05"] = {
                    "status": "BRIEF_AND_INTAKE_VERIFIED",
                    "event": event_ref,
                    "content_brief": _ref(a10, Path(handoff.brief_ref), "A10",
                                          raw_sha256=handoff.brief_bytes_sha256,
                                          canonical_record_sha256=proof.output_sha256),
                }
            result["a03"]["intake_receipt"] = {
                "owner": "Production", "path": "production.sqlite",
                "record_kind": proof.schema_version,
                "idempotency_key": proof.spec.idempotency_key,
                "canonical_record_sha256": proof.sha256,
            }
            result["a03"]["content_brief"] = _ref(
                production, Path(proof.artifact_ref), "Production",
                raw_sha256=proof.output_sha256, canonical_record_sha256=proof.output_sha256)
            if task is not None:
                result["a03"]["derived_request_sha256"] = task.request_sha256

        result["a03"]["intake_status"] = intake_status
        result["a03"]["request_status"] = a03_status
        if direct_research and a03_status == "A03_BRAIN_REQUEST_READY":
            _project_direct_creative(owner, request_sha256, production, result["a03"])
        return result
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, RuntimeError):
        # A projection cannot certify partly verified or concurrently changed
        # custody. Never expose exception text (may contain private paths).
        return _unverified(request_sha256)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--a10-state-dir", required=True)
    parser.add_argument("--authorization-ref", required=True)
    parser.add_argument("--request-sha256", required=True)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--direct-research", action="store_true",
                        help="Exact local-direct lookup only; never native discovery.")
    args = parser.parse_args()
    try:
        result = inspect_journey(**vars(args))
    except OrchestrationError:
        result = {"schema_version": _SCHEMA, "status": "INVALID_SELECTOR"}
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0 if result["status"] == "REGISTERED_REQUEST_VERIFIED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
