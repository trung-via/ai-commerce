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


def inspect_journey(*, state_dir: str | Path, a10_state_dir: str | Path,
                    authorization_ref: str, request_sha256: str, job_id: str) -> dict:
    """Project exact owner-verified evidence, with no new claim of authority.

    The caller's existing source authorization reference is required and never
    returned. The requested job is checked against the registered scope.
    Absent, incorrectly scoped, and unverifiable roots are deliberately
    indistinguishable to an unverified caller.
    """
    if not isinstance(request_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", request_sha256):
        raise OrchestrationError("JOURNEY_SELECTOR_INVALID")
    if not authorization_ref or not job_id:
        raise OrchestrationError("JOURNEY_SELECTOR_INVALID")
    try:
        opened = ProductionPipelineOrchestrator.open_committed_a10_research(
            state_dir=state_dir, a10_state_dir=a10_state_dir,
            authorization_ref=authorization_ref, request_sha256=request_sha256,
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
        if (original is None) != (candidate.accepted_receipt is None):
            return _unverified(request_sha256)
        if original is not None and original[0] != candidate.accepted_receipt:
            return _unverified(request_sha256)

        assumption = owner._read_owner_assumption_for_request(request_sha256)
        if assumption is not None:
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
                result["selection_provenance"] = "ACCEPTED_M00_ROUTE"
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
    args = parser.parse_args()
    try:
        result = inspect_journey(**vars(args))
    except OrchestrationError:
        result = {"schema_version": _SCHEMA, "status": "INVALID_SELECTOR"}
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0 if result["status"] == "REGISTERED_REQUEST_VERIFIED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
