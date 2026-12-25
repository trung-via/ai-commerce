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

def _project_direct_no_suitable(owner, candidate, job: Path, a10: Path, receipt, raw,
                                manifest, stages: dict) -> None:
    """Verify terminal owner evidence without an A03 receipt or new dispatch."""
    from ai_commerce.opportunity.core.models import RESEARCH_REQUIRED_EFFECTS, validate_opportunity_decision
    from ai_commerce.opportunity.signals import SignalLedger
    from ai_commerce.opportunity.signals.importer import prepare_pinned_source
    from ai_commerce.opportunity.trends.tracking import M00_RULE, build_series, evaluate_trend
    from .contracts import require

    # An accepted non-selection can predate downstream materialization. Do not
    # invent a terminal completion or infer execution from the M00 outcome alone.
    terminal = []
    for path in job.glob("a10event-*.json"):
        event, event_raw = owner._read_json(path)
        require(event.get("schema_version") == "A10AutomationResult.v1"
                and event.get("job_id") == candidate.job_id
                and event.get("source_sha") == candidate.source_sha
                and event.get("research_request_sha256") == candidate.request_sha256
                and event.get("research_receipt_id") == receipt["receipt_id"]
                and event.get("research_receipt_sha256") == digest(receipt)
                and manifest is not None and event.get("manifest_sha256") == digest(manifest)
                and event.get("event_id") == "a10event-" + bytes_digest(artifact_bytes(
                    {k: v for k, v in event.items() if k != "event_id"}))
                and path.name == event["event_id"] + ".json", "TERMINAL_A10_EVENT_BINDING")
        if event.get("reason") == "NO_SUITABLE_OPPORTUNITY":
            terminal.append((path, event, event_raw))
    decision_path = local_path(job / "decision.json")
    require(not local_path(job / "brief.json").exists(), "TERMINAL_A10_UNEXPECTED_BRIEF")
    with owner._read_database() as db:
        require(db.execute("SELECT 1 FROM outbox WHERE slot=?",
                           (owner._base_slot(owner._grant()),)).fetchone() is None,
                "TERMINAL_A10_UNEXPECTED_OUTBOX")
    if not terminal and not decision_path.exists():
        return
    require(len(terminal) == 1 and decision_path.exists(), "TERMINAL_A10_CUSTODY_MISSING_OR_AMBIGUOUS")
    path, event, event_raw = terminal[0]
    require(set(event) == {"schema_version", "job_id", "manifest_sha256", "source_sha", "status", "reason",
                           "next_step", "next_state", "source_hashes", "import_ids", "insight_ids", "series",
                           "hypotheses", "proposals", "ai_task", "assessment", "handoff", "brief", "selection_template",
                           "decision", "decision_sha256", "brief_sha256", "metrics", "publication_status",
                           "dispatch_status", "brief_ref", "brief_bytes_sha256", "research_request_sha256",
                           "research_receipt_id", "research_receipt_sha256", "required_effects", "event_id"},
            "TERMINAL_A10_EVENT_SCHEMA")
    require((event["status"], event["reason"], event["next_step"], event["next_state"]) ==
            ("COMPLETE", "NO_SUITABLE_OPPORTUNITY", "NO_SUITABLE_OPPORTUNITY", "NO_SUITABLE_OPPORTUNITY")
            and all(event[k] is None for k in ("brief", "brief_ref", "brief_sha256", "brief_bytes_sha256",
                                              "ai_task", "assessment", "handoff", "selection_template"))
            and event["dispatch_status"] == event["publication_status"] == "NOT_ATTEMPTED"
            and event["metrics"] == {"human_actions": "UNKNOWN", "time_seconds": "UNKNOWN", "tokens": "UNKNOWN"}
            and event["required_effects"] == sorted(RESEARCH_REQUIRED_EFFECTS) and event["insight_ids"] == [], "TERMINAL_A10_EVENT_SCOPE")
    saved_binding, _ = owner._read_json(job / "job.json")
    require(saved_binding == {"schema_version": "A10AutomationBinding.v1", "job_id": candidate.job_id,
                              "manifest_sha256": digest(manifest), "manifest": manifest,
                              "request_sha256": candidate.request_sha256, "request": candidate.request,
                              "mode": "brain-research"}, "TERMINAL_A10_JOB_BINDING")
    decision, _ = owner._read_json(decision_path)
    require(decision.get("outcome") == receipt["outcome"] == "NO_SUITABLE_OPPORTUNITY"
            and event["decision"] == decision and event["decision_sha256"] == digest(decision),
            "TERMINAL_A10_DECISION_MISMATCH")
    mappings = decision["provenance"]["research_receipt"]["candidate_mappings"]
    ledger = SignalLedger(job / "signals.sqlite") if manifest["sources"] else None
    hashes, ids, series, hypotheses = [], [], [], []
    for src in manifest["sources"]:
        item = prepare_pinned_source(read_local(job / src["file"]), expected_sha256=src["sha256"],
                                     source_snapshot=src["snapshot"], file_format="json")
        iid = item.record["import_id"]
        inspected = ledger.inspect(iid)
        require(inspected["verified"] is True and inspected["raw_sha256"] == src["sha256"]
                and inspected["signal_count"] == item.record["signal_count"], "TERMINAL_A10_IMPORT_MISMATCH")
        hashes.append(src["sha256"])
        ids.append(iid)
        rebuilt = build_series(ledger, import_ids=[iid], topic=src["topic"],
                               comparison_contexts={iid: src["comparison_context"]})
        series.append(rebuilt)
        hypotheses.append(evaluate_trend(rebuilt, as_of=receipt["accepted_at"], rule=M00_RULE))
    for field, value in (("source_hashes", hashes), ("import_ids", ids), ("series", series),
                         ("hypotheses", hypotheses)):
        require(artifact_bytes(event[field]) == artifact_bytes(value), "TERMINAL_A10_LOGICAL_MISMATCH")
    # The incumbent decision validator replays the proposal graph and checks the
    # exact candidate mapping against these persisted imports and accepted M00.
    require(validate_opportunity_decision(
        decision, proposals=event["proposals"], job_id=candidate.job_id, source_sha=candidate.source_sha,
        manifest_sha256=digest(manifest), research_context={
            "request": candidate.request, "request_sha256": candidate.request_sha256,
            "research_receipt": receipt, "response_bytes": raw, "manifest": manifest,
            "candidate_mappings": mappings, "signal_ledger": ledger,
        }) == decision, "TERMINAL_A10_DECISION_MISMATCH")
    event_ref = _ref(a10, path, "A10", raw_sha256=bytes_digest(event_raw),
                     canonical_record_sha256=digest(event))
    for stage in ("M01", "M02", "M04"):
        fields = _LOGICAL_FIELDS[stage]
        if any(event[field] for field in fields):
            stages[stage] = {"status": "RECORDED_IN_VERIFIED_TERMINAL_A10_EVENT", "event": event_ref,
                             "logical_fields": {field: digest(event[field]) for field in fields}}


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
        manifest = None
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
            if direct_research and original is not None and intake_status == "NO_SUITABLE_OPPORTUNITY":
                _project_direct_no_suitable(owner, candidate, job, a10, receipt, raw, manifest, stages)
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
