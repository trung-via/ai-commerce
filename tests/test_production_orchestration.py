"""Offline contract/owner evidence; no live dispatch or publication proof."""
import copy
from dataclasses import FrozenInstanceError, replace
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from ai_commerce.creative.briefs import brief_digest, intake_brief
from ai_commerce.opportunity.bridge.briefs import opportunity_to_brief
from ai_commerce.opportunity.bridge.cli import run_automation
from ai_commerce.opportunity.core.models import direct_research_binding
from ai_commerce.production_orchestration.a03_brain_request import discover_a03_brain_intakes
from ai_commerce.opportunity.proposals import propose_opportunities
from ai_commerce.production_orchestration import (
    CONSUMER_ROUTES, LocalAuthorization, OrchestrationError, ProductionPipelineOrchestrator,
    ProductionStageCompleted, ProductionStageDispatched, ProductionStageReceipt,
    Provenance, RouteAuthorization, StageSpec, bytes_digest, canonical_bytes, digest,
)

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "Synthetic Human direction: a quiet cloud.".encode("utf-8")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("Network attempted")
    monkeypatch.setattr(socket, "socket", deny)
    monkeypatch.setattr(socket, "create_connection", deny)


def test_optional_production_read_deadline_bounds_busy_and_sql_without_changing_default(tmp_path, monkeypatch):
    from contextlib import closing
    from ai_commerce.production_orchestration import orchestrator as module
    path = tmp_path / "production.sqlite"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA user_version=1")
        writer.execute("CREATE TABLE fixture(value INTEGER)")
        writer.execute("INSERT INTO fixture VALUES (1)")
        writer.commit()
        clock = [0.]
        monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
        connect = sqlite3.connect
        timeouts = []

        def tracked(*args, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            return connect(*args, **kwargs)

        monkeypatch.setattr(module.sqlite3, "connect", tracked)
        ordinary = ProductionPipelineOrchestrator(state_dir=tmp_path)
        bounded = ProductionPipelineOrchestrator(state_dir=tmp_path, _read_deadline=1.)
        with ordinary._read_database() as db:
            assert db.execute("SELECT value FROM fixture").fetchone()[0] == 1
        assert timeouts[-1] == 5
        writer.execute("BEGIN EXCLUSIVE")
        try:
            with pytest.raises(OrchestrationError, match="JOURNAL_INVALID"):
                with bounded._read_database() as db:
                    db.execute("SELECT value FROM fixture").fetchone()
            assert timeouts[-1] == 0
        finally:
            writer.rollback()
        with bounded._read_database() as db:
            assert db.execute("SELECT value FROM fixture").fetchone()[0] == 1
        with pytest.raises(OrchestrationError, match="JOURNAL_READ_DEADLINE"):
            with bounded._read_database() as db:
                clock[0] = 2.
                db.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<100000) "
                           "SELECT sum(i) FROM n").fetchone()
        count = len(timeouts)
        with pytest.raises(OrchestrationError, match="JOURNAL_READ_DEADLINE"):
            with bounded._read_database():
                pytest.fail("expired bounded read opened")
        assert len(timeouts) == count
        with ordinary._read_database() as db:
            assert db.execute("SELECT value FROM fixture").fetchone()[0] == 1


def stage(route="a03-creative-brief", key="synthetic-stage-1"):
    if route == "a10-m05-content-brief":
        input_value = propose_opportunities(as_of="2026-10-29T12:00:00Z", manual_idea=SOURCE.decode())[0]
        output = opportunity_to_brief(input_value, synthetic=True)
    else:
        input_value = intake_brief(SOURCE.decode())
        output = intake_brief(input_value)
    consumer, path = CONSUMER_ROUTES[route]
    provenance = Provenance(actor_ref="fixture:producer", source_ref="fixture:human-direction",
                            source_sha256=bytes_digest(SOURCE), evidence_type="SYNTHETIC_FIXTURE")
    spec = StageSpec(stage_id="stage:brief", route_id=route, consumer_id=consumer, consumer_path=path,
                     source_sha256=bytes_digest(SOURCE), input_sha256=digest(input_value),
                     output_sha256=digest(output), idempotency_key=key, provenance=provenance,
                     authorization=RouteAuthorization(route_id=route, consumer_id=consumer,
                                                      consumer_path=path, authorization_ref="fixture:route-permit"))
    completed = ProductionStageCompleted(spec=spec, completion_ref="fixture:completed:" + key,
                                         source_sha256=spec.source_sha256, input_sha256=spec.input_sha256,
                                         output_sha256=spec.output_sha256)
    return completed, input_value, output


def owner(completed, receipt=None):
    spec = completed.spec
    return ProductionPipelineOrchestrator(
        authorized_specs=((spec.authorization.authorization_ref, spec.sha256),),
        verified_receipts=() if receipt is None else ((receipt.consumer_id, receipt.sha256),))


def record(orchestrator, completed, input_value, output):
    return orchestrator.record_completed(completed, source_bytes=SOURCE, input_value=input_value, output=output)


def receipt_after_offline_execution(completed, input_value):
    spec = completed.spec
    if spec.route_id == "a10-m05-content-brief":
        actual = opportunity_to_brief(input_value, synthetic=True)
    else:
        actual = intake_brief(input_value)
    # The fixture actually calls the selected local consumer before authoring
    # its synthetic receipt. This is not provider or production attestation.
    assert digest(actual) == spec.output_sha256
    return ProductionStageReceipt(spec=spec, completed_sha256=completed.sha256,
                                  output_sha256=digest(actual), consumer_id=spec.consumer_id,
                                  receipt_ref="fixture:receipt:" + spec.idempotency_key,
                                  execution_ref="fixture:execution:" + spec.idempotency_key,
                                  provenance=replace(spec.provenance, actor_ref=spec.consumer_id),
                                  consumer_executed=True)


P0_BRIEF_ROUTES = ("a10-m05-content-brief", "a03-creative-brief")


@pytest.mark.parametrize("route", P0_BRIEF_ROUTES)
def test_real_consumer_snapshots_need_separate_receipts(route):
    completed, input_value, output = stage(route)
    receipt = receipt_after_offline_execution(completed, input_value)
    orchestrator = owner(completed, receipt)
    result = record(orchestrator, completed, input_value, output)
    assert result.status == "NOT_DISPATCHED"
    assert result.accepted_consumer is None and result.event is None
    assert digest(output) == brief_digest(output)
    result = orchestrator.record_receipt(receipt)
    assert result.status == "RECEIPT_RECORDED"
    assert result.accepted_consumer == completed.spec.consumer_id
    assert result.event.receipt == receipt
    assert result.event.receipt_sha256 == receipt.sha256


def test_dispatch_has_no_consumer_execution(monkeypatch):
    completed, input_value, output = stage()
    orchestrator = owner(completed)
    record(orchestrator, completed, input_value, output)
    def deny(*args, **kwargs):
        raise AssertionError("Consumer execution attempted")
    monkeypatch.setattr("ai_commerce.creative.briefs.intake_brief", deny)
    monkeypatch.setattr("ai_commerce.opportunity.bridge.briefs.opportunity_to_brief", deny)
    for _ in range(2):
        result = orchestrator.dispatch(completed.spec.idempotency_key)
        assert result.status == "NOT_DISPATCHED" and result.accepted_consumer is None


def test_strict_wire_roundtrip_versions_missing_and_extra_fields():
    completed, input_value, _ = stage()
    receipt = receipt_after_offline_execution(completed, input_value)
    dispatched = ProductionStageDispatched(spec=completed.spec, completed_sha256=completed.sha256,
                                           receipt=receipt, receipt_sha256=receipt.sha256)
    for value in (completed.spec, completed, receipt, dispatched):
        kind = type(value)
        wire = json.loads(canonical_bytes(value.to_dict()))
        assert kind.from_dict(wire) == value
        for version in (None, 1, "v1", value.schema_version.replace(".v1", ".v2")):
            with pytest.raises(OrchestrationError, match="SCHEMA_VERSION"):
                kind.from_dict({**wire, "schema_version": version})
        with pytest.raises(OrchestrationError, match="CONTRACT_FIELDS"):
            kind.from_dict({**wire, "unreviewed": True})
        del wire["schema_version"]
        with pytest.raises(OrchestrationError, match="CONTRACT_FIELDS"):
            kind.from_dict(wire)
    with pytest.raises(FrozenInstanceError):
        completed.spec.stage_id = "modified"


@pytest.mark.parametrize("field", ("source_sha256", "input_sha256", "output_sha256"))
@pytest.mark.parametrize("bad", (None, 7, "", "a" * 63, "g" * 64, "A" * 64, "sha256:" + "a" * 64))
def test_hash_shapes_are_strict(field, bad):
    completed, _, _ = stage()
    with pytest.raises(OrchestrationError, match="INVALID_SHA256"):
        replace(completed.spec, **{field: bad})
    with pytest.raises(OrchestrationError, match="INVALID_SHA256"):
        replace(completed, **{field: bad})


@pytest.mark.parametrize("part", ("source", "input", "output"))
def test_valid_hash_syntax_does_not_hide_changed_content(part):
    completed, input_value, output = stage()
    args = dict(source_bytes=SOURCE, input_value=input_value, output=output)
    if part == "source":
        args["source_bytes"] += b" changed"
    else:
        name = "input_value" if part == "input" else "output"
        args[name] = {**args[name], "objective": "different"}
    with pytest.raises(OrchestrationError, match=part.upper() + "_HASH_MISMATCH"):
        owner(completed).record_completed(completed, **args)


def test_source_provenance_completed_and_output_pins_must_agree():
    completed, _, _ = stage()
    with pytest.raises(OrchestrationError, match="PROVENANCE_SOURCE_MISMATCH"):
        replace(completed.spec, source_sha256="0" * 64)
    with pytest.raises(OrchestrationError, match="COMPLETED_HASH_MISMATCH"):
        replace(completed, output_sha256="0" * 64)
    with pytest.raises(OrchestrationError, match="OUTPUT_CONTRACT"):
        replace(completed.spec, output_contract="ContentBrief.v2")


def test_route_consumer_and_independent_authorization_are_bound():
    completed, input_value, output = stage()
    spec = completed.spec
    for change in ({"route_id": "unregistered"}, {"consumer_id": "unregistered:consumer"},
                   {"consumer_path": "src/ai_commerce/missing.py"}):
        with pytest.raises(OrchestrationError, match="CONSUMER_BINDING"):
            replace(spec, **change)
    other = stage("a10-m05-content-brief")[0].spec.authorization
    with pytest.raises(OrchestrationError, match="ROUTE_AUTHORIZATION_MISMATCH"):
        replace(spec, authorization=other)
    with pytest.raises(OrchestrationError, match="AUTHORIZATION_SCOPE"):
        replace(spec.authorization, scope="EXECUTE")
    with pytest.raises(OrchestrationError, match="ROUTE_NOT_AUTHORIZED"):
        record(ProductionPipelineOrchestrator(), completed, input_value, output)
    changed = replace(completed, spec=replace(spec, idempotency_key="different"))
    with pytest.raises(OrchestrationError, match="ROUTE_NOT_AUTHORIZED"):
        record(owner(completed), changed, input_value, output)


def test_idempotent_replay_and_conflicting_completion():
    completed, input_value, output = stage()
    receipt = receipt_after_offline_execution(completed, input_value)
    orchestrator = owner(completed, receipt)
    assert record(orchestrator, completed, input_value, output) == record(orchestrator, completed, input_value, output)
    conflict = replace(completed, completion_ref="fixture:another-completion")
    with pytest.raises(OrchestrationError, match="IDEMPOTENCY_CONFLICT"):
        record(orchestrator, conflict, input_value, output)
    first = orchestrator.record_receipt(receipt)
    assert orchestrator.record_receipt(receipt) == first
    with pytest.raises(OrchestrationError, match="IDEMPOTENCY_CONFLICT"):
        orchestrator.record_receipt(replace(receipt, execution_ref="fixture:another-execution"))
    assert orchestrator.dispatch(completed.spec.idempotency_key) == first


def test_missing_malformed_and_mismatched_receipts_never_accept_consumer():
    completed, input_value, output = stage()
    orchestrator = owner(completed)
    record(orchestrator, completed, input_value, output)
    for bad in (None, {}, {"consumer_executed": True}, output):
        with pytest.raises(OrchestrationError, match="RECEIPT_REQUIRED"):
            orchestrator.record_receipt(bad)
    receipt = receipt_after_offline_execution(completed, input_value)
    for change, code in (({"consumer_executed": False}, "CONSUMER_NOT_EXECUTED"),
                         ({"consumer_executed": 1}, "CONSUMER_NOT_EXECUTED"),
                         ({"execution_ref": ""}, "INVALID_REFERENCE"),
                         ({"consumer_id": "unregistered:consumer"}, "RECEIPT_CONSUMER_MISMATCH"),
                         ({"output_sha256": "0" * 64}, "RECEIPT_OUTPUT_MISMATCH")):
        with pytest.raises(OrchestrationError, match=code):
            replace(receipt, **change)
    with pytest.raises(OrchestrationError, match="RECEIPT_COMPLETION_MISMATCH"):
        orchestrator.record_receipt(replace(receipt, completed_sha256="0" * 64))
    with pytest.raises(OrchestrationError, match="COMPLETED_NOT_FOUND"):
        owner(completed).record_receipt(receipt)
    assert orchestrator.dispatch(completed.spec.idempotency_key).accepted_consumer is None


def test_receipt_and_execution_references_cannot_be_reused_for_another_stage():
    one, input_value, output = stage(key="first")
    two = replace(one, spec=replace(one.spec, idempotency_key="second"), completion_ref="fixture:second")
    first = receipt_after_offline_execution(one, input_value)
    second = receipt_after_offline_execution(two, input_value)
    orchestrator = ProductionPipelineOrchestrator(authorized_specs=tuple(
        (c.spec.authorization.authorization_ref, c.spec.sha256) for c in (one, two)),
        verified_receipts=tuple((r.consumer_id, r.sha256) for r in (first, second)))
    for completed in (one, two):
        record(orchestrator, completed, input_value, output)
    orchestrator.record_receipt(first)
    for change in ({"receipt_ref": first.receipt_ref}, {"execution_ref": first.execution_ref}):
        with pytest.raises(OrchestrationError, match="RECEIPT_REPLAY"):
            orchestrator.record_receipt(replace(second, **change))
    assert orchestrator.dispatch("second").status == "NOT_DISPATCHED"


def test_wire_receipt_cannot_attest_its_own_execution():
    completed, input_value, output = stage()
    receipt = receipt_after_offline_execution(completed, input_value)
    for pins in ((), ((receipt.consumer_id, "0" * 64),), (("wrong:consumer", receipt.sha256),)):
        orchestrator = ProductionPipelineOrchestrator(
            authorized_specs=((completed.spec.authorization.authorization_ref, completed.spec.sha256),),
            verified_receipts=pins)
        record(orchestrator, completed, input_value, output)
        with pytest.raises(OrchestrationError, match="RECEIPT_NOT_VERIFIED"):
            orchestrator.record_receipt(receipt)
        assert orchestrator.dispatch(completed.spec.idempotency_key).accepted_consumer is None


@pytest.mark.parametrize("route", P0_BRIEF_ROUTES)
def test_repinned_output_still_requires_the_selected_consumer_contract(route):
    completed, input_value, output = stage(route)
    if route == "a10-m05-content-brief":
        output = {k: v for k, v in output.items() if k != "opportunity_bridge"}
        code = "CONSUMER_CONTRACT_INVALID"
    else:
        output = {**output, "objective": "A different valid brief"}
        code = "A03_INPUT_BINDING"
    spec = replace(completed.spec, output_sha256=digest(output))
    changed = replace(completed, spec=spec, output_sha256=spec.output_sha256)
    with pytest.raises(OrchestrationError, match=code):
        record(owner(changed), changed, input_value, output)


def test_missing_receipt_fields_wrong_route_and_provenance():
    completed, input_value, output = stage()
    receipt = receipt_after_offline_execution(completed, input_value)
    for field in ("receipt_ref", "execution_ref", "consumer_executed", "provenance"):
        wire = receipt.to_dict()
        del wire[field]
        with pytest.raises(OrchestrationError, match="CONTRACT_FIELDS"):
            ProductionStageReceipt.from_dict(wire)
    with pytest.raises(OrchestrationError, match="RECEIPT_PROVENANCE_MISMATCH"):
        replace(receipt, provenance=replace(receipt.provenance, source_sha256="0" * 64))
    orchestrator = owner(completed)
    record(orchestrator, completed, input_value, output)
    other, other_input, _ = stage("a10-m05-content-brief")
    with pytest.raises(OrchestrationError, match="RECEIPT_COMPLETION_MISMATCH"):
        orchestrator.record_receipt(receipt_after_offline_execution(other, other_input))
    with pytest.raises(OrchestrationError, match="RECEIPT_REQUIRED"):
        ProductionStageDispatched(spec=completed.spec, completed_sha256=completed.sha256,
                                  receipt=None, receipt_sha256="0" * 64)
    with pytest.raises(OrchestrationError, match="DISPATCH_RECEIPT_HASH_MISMATCH"):
        ProductionStageDispatched(spec=completed.spec, completed_sha256=completed.sha256,
                                  receipt=receipt, receipt_sha256="0" * 64)
    assert orchestrator.dispatch(completed.spec.idempotency_key).status == "NOT_DISPATCHED"


def test_manifest_uses_real_registered_source_owners_and_test_closure():
    from ai_commerce.engineering.impact_v21 import select_impact, validate_component_onboarding_manifest
    from ai_commerce.engineering.minimum_test import TestGroup, approved_groups
    manifest_path = "work_items/mt01-components/production-orchestration.json"
    manifest = json.loads((ROOT / manifest_path).read_bytes())
    assert manifest["sources"] == [f"src/ai_commerce/production_orchestration/{name}.py"
                                   for name in ("__init__", "contracts", "orchestrator", "direct_local_lifecycle")]
    assert manifest["tests"] == ["tests/test_production_orchestration.py", "tests/test_direct_local_lifecycle.py"]
    assert manifest["acs"] == ["PRODUCTION.orchestration-p0"]
    route_paths = {path for _, path in CONSUMER_ROUTES.values()}
    assert set(manifest["consumers"]) <= route_paths
    groups = approved_groups()
    owners = {g.name: g for g in groups if set(g.paths) & set(manifest["consumers"])}
    assert set(owners) == {"a03", "a10"}
    route_owners = {g.name: g for g in groups if set(g.paths) & route_paths}
    assert set(route_owners) == {"a03", "a04", "a10"}
    assert "tests/test_a03_creative.py" in owners["a03"].tests
    assert "tests/test_a10_m05.py" in owners["a10"].tests
    assert "tests/test_a04_upgrade_v11.py" in route_owners["a04"].tests
    for path in (*manifest["sources"], *manifest["tests"], *manifest["consumers"], *route_paths,
                 *(test for group in route_owners.values() for test in group.tests)):
        assert (ROOT / path).is_file()
    changed = (*manifest["sources"], *manifest["tests"], manifest_path)
    # Static admission/selection only. EF01 independently binds the immutable
    # base tree and proves actual collection/execution; this test does neither.
    admission = validate_component_onboarding_manifest(
        manifest, manifest_path=manifest_path, changed_paths=changed,
        base_paths=tuple(p for g in groups for p in (*g.paths, *g.tests, *g.consumers, *g.contracts)),
        existing_groups=groups, allowed_paths=changed, root=ROOT)
    assert admission["status"] == "VALIDATED_DATA_ONLY_NOT_VERIFICATION_PASS"
    new_owner = TestGroup(name=admission["name"], tests=admission["tests"], acs=admission["acs"],
                          paths=admission["paths"], consumers=admission["consumers"],
                          contracts=(manifest_path,))
    plan = select_impact(root=ROOT, changed_paths=changed, groups=(*groups, new_owner))
    assert plan.runnable, plan.missing_mapping
    # MT-01 selects only the owner, its immediate/two-hop consumers and the
    # explicitly registered onboarding owners. Deeper transitive imports are
    # reported for review; they must not balloon the mandatory CI test set.
    # The protected HostOps successor imports production orchestration, and
    # ef02-wake owns chrome_acquisition, which imports HostOps personal.
    wake_owner = next(group for group in groups if group.name == "ef02-wake")
    assert "src/ai_commerce/remote/chrome_acquisition.py" in (
        set(plan.affected_paths) & set(wake_owner.paths)
    )
    expected_groups = {
        "production-orchestration", "a03", "a04", "a10", "cli", "ef02-wake",
    }
    assert set(plan.selected_groups) == expected_groups
    assert any(w.startswith("DEFERRED_TRANSITIVE_IMPORT_PATHS:") for w in plan.inventory_warnings)
    assert set(plan.selected_tests) == {
        test for group in (*groups, new_owner) if group.name in expected_groups
        for test in group.tests
    }
    assert "ONBOARD_CONSUMER_OWNER_CLOSURE" in plan.reason_codes


@pytest.fixture
def local_case(tmp_path):
    """Real synthetic M01-M05 producer; no model or alternate domain store."""
    from ai_commerce.opportunity import run_automation
    module = importlib.util.spec_from_file_location("production_synthetic_demo", ROOT / "scripts/a10_demo.py")
    demo = importlib.util.module_from_spec(module)
    module.loader.exec_module(demo)
    raw = canonical_bytes({"schema_version": "ManualSignalRows.v1", "rows": [
        demo._row(demo.JSON_TOPIC, day, count) for day, count in ((27, 0), (28, 0), (29, 4))]})
    (tmp_path / "signals.json").write_bytes(raw)
    manifest = {"schema_version": "A10AutomationJob.v1", "job_id": "synthetic-production",
        "source_sha": "b" * 40, "topic": demo.JSON_TOPIC, "as_of": demo.AS_OF,
        "provider": None, "ai_assessment": False, "sources": [{"file": "signals.json", "format": "json",
        "sha256": bytes_digest(raw), "snapshot": demo._snapshot(raw, "production"),
        "comparison_context": demo._comparison()}], "allowed_effects": ["IMPORT_SIGNALS", "CREATE_BRIEF"]}
    result = run_automation(manifest, base_dir=tmp_path, source_sha=manifest["source_sha"],
        state_dir=tmp_path / "a10", mode="offline", permissions=manifest["allowed_effects"])
    assert result["status"] == "COMPLETE" and result["reason"] == "A03_BRIEF_CREATED"
    grant = LocalAuthorization(journey_id="synthetic:journey", cycle_id="cycle:1", job_id=manifest["job_id"],
        source_sha=manifest["source_sha"], authorization_ref="fixture:local-grant")
    def make_owner(**changes):
        return ProductionPipelineOrchestrator(**{ "state_dir": tmp_path / "production",
            "source_sha": grant.source_sha, "local_authorization": grant, **changes})
    refs = {"result_ref": tmp_path / "a10" / manifest["job_id"] / (result["event_id"] + ".json"),
            "brief_ref": Path(result["brief_ref"])}
    return result, refs, make_owner


def invocation_rows(owner, kind):
    with sqlite3.connect(owner._state_dir / "production.sqlite") as db:
        return [json.loads(row[0]) for row in db.execute("SELECT body FROM journal WHERE kind=?", (kind,))]


def test_local_p1_true_receiver_receipt_and_durable_duplicate(local_case, monkeypatch):
    result, refs, make_owner = local_case
    from ai_commerce.creative import briefs
    real, calls = briefs.intake_brief, []
    def observe(raw):
        # CreativeStore also revalidates mappings; count the exact text handoff.
        if isinstance(raw, str):
            calls.append(raw.encode("utf-8"))
        return real(raw)
    monkeypatch.setattr(briefs, "intake_brief", observe)
    owner = make_owner()
    actual = owner.complete_a10(result, **refs)
    assert actual.status == "SUCCESS" and actual.event.receipt.outcome == "SUCCESS"
    assert calls == [refs["brief_ref"].read_bytes()]
    assert actual.event.receipt.execution_ref.startswith("local:a03:")
    assert actual.event.receipt.output_sha256 == result["brief_sha256"]
    assert actual.completed.spec.local_handoff.source_sha == result["source_sha"]
    from ai_commerce.creative import CreativeStore
    assert CreativeStore(owner._state_dir / "creative").load_brief(result["brief_sha256"]) == result["brief"]
    assert all(result["brief"][k] is None for k in ("audience", "product_ref", "cta"))
    reopened = make_owner()
    assert reopened.complete_a10(result, **refs) == actual
    assert reopened.resume_local() == (actual,)
    assert len(calls) == 1
    for kind in ("ProductionStageCompleted.v1", "ProductionDispatchAttempt.v1", "A03LocalInvocation.v1",
                 "ProductionStageReceipt.v1", "ProductionStageDispatched.v1"):
        assert len(invocation_rows(owner, kind)) == 1
    request = ProductionStageDispatched.from_dict(invocation_rows(owner, "ProductionStageDispatched.v1")[0])
    assert request.phase == "DISPATCHED" and request.receipt is None and request.receipt_sha256 is None
    assert request.completed_sha256 == actual.completed.sha256
    with sqlite3.connect(owner._state_dir / "production.sqlite") as db:
        kinds = [row[0] for row in db.execute("SELECT kind FROM journal ORDER BY seq")]
    assert kinds.index("ProductionStageCompleted.v1") < kinds.index("ProductionStageDispatched.v1")
    assert kinds.index("ProductionStageDispatched.v1") < kinds.index("A03LocalInvocation.v1")
    assert kinds.index("A03LocalInvocation.v1") < kinds.index("ProductionStageReceipt.v1")
    # Wire receipts cannot insert/attest a durable P1 invocation.
    with pytest.raises(OrchestrationError, match="COMPLETED_NOT_FOUND"):
        reopened.record_receipt(actual.event.receipt)


def test_local_outbox_commit_survives_crash_before_dispatch(local_case, monkeypatch):
    result, refs, make_owner = local_case
    first = make_owner()
    pending = first.complete_a10(result, **refs, dispatch=False)
    assert pending.status == "PENDING" and pending.event is None
    assert invocation_rows(first, "ProductionStageCompleted.v1") == [pending.completed.to_dict()]
    assert not invocation_rows(first, "A03LocalInvocation.v1")
    assert not invocation_rows(first, "ProductionStageDispatched.v1")
    resumed = make_owner().resume_local()
    assert len(resumed) == 1 and resumed[0].status == "SUCCESS"


class LocalCrash(BaseException):
    pass


@pytest.mark.parametrize("window", ["after-intake", "after-witness"])
def test_local_crash_windows_never_blindly_reinvoke(local_case, monkeypatch, window):
    result, refs, make_owner = local_case
    from ai_commerce.creative import briefs
    first, calls = make_owner(), []
    real_intake = briefs.intake_brief
    def observe(raw):
        if isinstance(raw, str):
            calls.append(raw)
        return real_intake(raw)
    monkeypatch.setattr(briefs, "intake_brief", observe)
    real = first._invoke_a03
    def invoke(completed, raw):
        witness = real(completed, raw)
        if window == "after-intake":
            raise LocalCrash()
        return witness
    monkeypatch.setattr(first, "_invoke_a03", invoke)
    if window == "after-witness":
        def crash(*args):
            raise LocalCrash()
        monkeypatch.setattr(first, "_finish_local", crash)
    with pytest.raises(LocalCrash):
        first.complete_a10(result, **refs)
    assert not invocation_rows(first, "ProductionStageReceipt.v1")
    monkeypatch.setattr("ai_commerce.production_orchestration.orchestrator.time.time", lambda: 10**12)
    second = make_owner()
    recovered = second.resume_local()[0]
    assert recovered.status == ("UNKNOWN" if window == "after-intake" else "SUCCESS")
    assert second.resume_local() == (recovered,)
    assert len(calls) == 1
    assert len(invocation_rows(first, "A03LocalInvocation.v1")) == (window == "after-witness")
    assert len(invocation_rows(first, "ProductionStageReceipt.v1")) == (window == "after-witness")


def test_local_active_lease_and_reordered_delivery(local_case, monkeypatch):
    result, refs, make_owner = local_case
    first, second = make_owner(), make_owner()
    pending = first.complete_a10(result, **refs, dispatch=False)
    key = pending.completed.spec.idempotency_key
    with pytest.raises(OrchestrationError, match="COMPLETED_NOT_FOUND"):
        second.dispatch_local("reordered:missing-completion")
    real = first._invoke_a03
    observations = []
    def invoke(completed, raw):
        observations.append(second.dispatch_local(key))
        return real(completed, raw)
    monkeypatch.setattr(first, "_invoke_a03", invoke)
    actual = first.dispatch_local(key)
    assert observations[0].status == "RUNNING" and observations[0].event is None
    assert actual.status == "SUCCESS" and second.dispatch_local(key) == actual
    assert len(invocation_rows(first, "ProductionDispatchAttempt.v1")) == 1


@pytest.mark.parametrize("failure,expected", [("reject", "UNKNOWN"), ("alter", "UNKNOWN"), ("unknown", "UNKNOWN")])
def test_local_receiver_failure_never_mints_success(local_case, monkeypatch, failure, expected):
    result, refs, make_owner = local_case
    from ai_commerce.creative import briefs
    real, calls = briefs.intake_brief, []
    def fail(raw):
        calls.append(raw)
        if failure == "reject":
            raise ValueError("synthetic rejection")
        if failure == "unknown":
            raise RuntimeError("synthetic unknown receiver failure")
        return {**real(raw), "objective": "altered receiver output"}
    monkeypatch.setattr(briefs, "intake_brief", fail)
    first = make_owner()
    actual = first.complete_a10(result, **refs)
    assert actual.status == expected and actual.event is None and actual.accepted_consumer is None
    assert actual.reason == "RECEIVER_UNRESOLVED"
    assert make_owner().resume_local() == (actual,)
    assert len(calls) == 1
    assert not invocation_rows(first, "ProductionStageReceipt.v1")


@pytest.mark.parametrize("target", ["brief_ref", "result_ref"])
def test_local_altered_immutable_bytes_fail_closed(local_case, monkeypatch, target):
    result, refs, make_owner = local_case
    first = make_owner()
    first.complete_a10(result, **refs, dispatch=False)
    refs[target].write_bytes(refs[target].read_bytes() + b" ")
    actual = make_owner().resume_local()[0]
    assert actual.status == "FAILED" and actual.event is None
    assert not invocation_rows(first, "ProductionDispatchAttempt.v1")


def test_local_malformed_brief_cannot_resume_to_success(local_case):
    result, refs, make_owner = local_case
    owner = make_owner()
    owner.complete_a10(result, **refs, dispatch=False)
    refs["brief_ref"].write_bytes(b"{\n")
    rejected, = make_owner().resume_local()
    assert (rejected.status, rejected.reason, rejected.event) == ("FAILED", "INPUT_REJECTED", None)
    assert not invocation_rows(owner, "ProductionDispatchAttempt.v1")
    assert not invocation_rows(owner, "ProductionStageReceipt.v1")


def test_local_same_completion_with_conflicting_grant_preserves_original_slot(local_case):
    result, refs, make_owner = local_case
    owner = make_owner()
    pending = owner.complete_a10(result, **refs, dispatch=False)
    changed_grant = replace(owner._local_authorization, authorization_ref="fixture:conflicting-grant")
    with pytest.raises(OrchestrationError, match="IDEMPOTENCY_CONFLICT"):
        make_owner(local_authorization=changed_grant).complete_a10(result, **refs)
    assert invocation_rows(owner, "ProductionStageCompleted.v1") == [pending.completed.to_dict()]
    assert not invocation_rows(owner, "ProductionDispatchAttempt.v1")


@pytest.mark.parametrize("field,value", [("schema_version", "StageSpec.v2"),
    ("consumer_id", "wrong:consumer"), ("route_id", "a10-m05-content-brief")])
def test_local_wrong_schema_consumer_route_rejected(local_case, field, value):
    result, refs, make_owner = local_case
    first = make_owner()
    pending = first.complete_a10(result, **refs, dispatch=False)
    wire = pending.completed.to_dict()
    wire["spec"][field] = value
    with sqlite3.connect(first._state_dir / "production.sqlite") as db:
        db.execute("UPDATE outbox SET completed=?", (json.dumps(wire),))
    with pytest.raises(OrchestrationError):
        make_owner().resume_local()
    assert not invocation_rows(first, "ProductionDispatchAttempt.v1")


def test_local_caller_source_and_revoked_authorization(local_case):
    result, refs, make_owner = local_case
    with pytest.raises(OrchestrationError, match="SOURCE_SHA_MISMATCH"):
        make_owner(source_sha="c" * 40).complete_a10(result, **refs)
    with pytest.raises(OrchestrationError, match="LOCAL_AUTHORIZATION_REQUIRED"):
        make_owner(local_authorization=None).complete_a10(result, **refs)
    first = make_owner()
    first.complete_a10(result, **refs, dispatch=False)
    first.revoke_local_authorization()
    with pytest.raises(OrchestrationError, match="LOCAL_AUTHORIZATION_REQUIRED"):
        first.resume_local()
    wrong = replace(make_owner()._local_authorization, authorization_ref="revoked-and-replaced")
    with pytest.raises(OrchestrationError, match="ROUTE_NOT_AUTHORIZED"):
        make_owner(local_authorization=wrong).resume_local()
    assert not invocation_rows(first, "ProductionDispatchAttempt.v1")


@pytest.mark.parametrize("restore", [True, False])
def test_local_only_preinvocation_missing_input_has_bounded_safe_retry(local_case, restore):
    result, refs, make_owner = local_case
    first = make_owner(max_attempts=2)
    first.complete_a10(result, **refs, dispatch=False)
    raw = refs["brief_ref"].read_bytes()
    refs["brief_ref"].unlink()
    actual = first.resume_local()[0]
    assert actual.status == "RETRY_SAFE" and actual.event is None
    assert not invocation_rows(first, "ProductionDispatchAttempt.v1")
    if restore:
        refs["brief_ref"].write_bytes(raw)
    second = make_owner(max_attempts=2)
    terminal = second.resume_local()[0]
    assert terminal.status == ("SUCCESS" if restore else "FAILED")
    assert second.resume_local() == (terminal,)


def test_original_p0_wire_records_remain_readable():
    completed, input_value, _ = stage()
    receipt = receipt_after_offline_execution(completed, input_value)
    wire = completed.to_dict()
    assert "local_handoff" not in wire["spec"]
    assert ProductionStageCompleted.from_dict(wire) == completed
    wire = receipt.to_dict()
    assert not {"outcome", "artifact_ref"} & wire.keys()
    assert "local_handoff" not in wire["spec"]
    assert ProductionStageReceipt.from_dict(wire) == receipt


@pytest.mark.parametrize("change", [{"schema_version": "A10AutomationResult.v2"}, {"status": "WAIT"},
    {"reason": "NO_SUITABLE_OPPORTUNITY"}, {"next_step": "UNKNOWN"}, {"source_sha": "c" * 40},
    {"brief_sha256": "0" * 64}, {"event_id": "a10event-" + "0" * 64}])
def test_local_untrusted_or_nonterminal_producer_cannot_self_authorize(local_case, change):
    result, refs, make_owner = local_case
    owner = make_owner()
    with pytest.raises(OrchestrationError):
        owner.complete_a10({**result, **change}, **refs)
    assert not owner._state_dir.exists()


@pytest.mark.parametrize("failure", ["revoked", "artifact", "journal-version"])
def test_local_witness_reconciliation_rechecks_authority_output_and_schema(local_case, monkeypatch, failure):
    result, refs, make_owner = local_case
    first = make_owner()
    def crash(*args):
        raise LocalCrash()
    monkeypatch.setattr(first, "_finish_local", crash)
    with pytest.raises(LocalCrash):
        first.complete_a10(result, **refs)
    assert len(invocation_rows(first, "A03LocalInvocation.v1")) == 1
    if failure == "revoked":
        second = make_owner(local_authorization=None)
    elif failure == "artifact":
        witness = invocation_rows(first, "A03LocalInvocation.v1")[0]
        Path(witness["artifact_ref"]).write_bytes(b"altered output")
        second = make_owner()
    else:
        with sqlite3.connect(first._state_dir / "production.sqlite") as db:
            db.execute("PRAGMA user_version=2")
        second = make_owner()
    with pytest.raises(OrchestrationError):
        second.resume_local()
    assert not invocation_rows(first, "ProductionStageReceipt.v1")


_A03_HELPERS = None


def _a03_helpers():
    global _A03_HELPERS
    if _A03_HELPERS is None:
        spec = importlib.util.spec_from_file_location(
            "a03_upgrade_v11_helpers", ROOT / "tests/test_a03_upgrade_v11.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _A03_HELPERS = mod
    return _A03_HELPERS


def _make_r4_cli(host_root: Path, monkeypatch):
    from ai_commerce.creative import (
        CodexCliCreativeClient, LiveCreativeReasoner, ModelConfiguration,
        ReasoningRequest, StructuredModelRequest,
    )

    h = _a03_helpers()
    cli = h.FakeInstalledCreativeCLI(host_root)
    r2_sampler = h.CycleFakeClient()
    r3_sampler = h.ProductionFakeClient(silent=True, variant="r4-v1")

    def dispatch_packet(packet):
        req = packet["request"]
        creative = ReasoningRequest.from_dict(req["creative"])
        model_req = StructuredModelRequest(ModelConfiguration.from_dict(req["config"]), creative)
        if creative.production is not None:
            return json.loads(r3_sampler.complete(model_req).output_json)
        val = json.loads(r2_sampler.complete(model_req).output_json)
        if creative.operation == "DEVELOP":
            val["edits"] = {n: val["edits"].get(n) for n in ("family", "title", "premise", "visual_direction")}
        return val

    cli.creative_output = dispatch_packet
    h.install_fake_popen(monkeypatch, cli)
    reasoner = LiveCreativeReasoner(cli.config, CodexCliCreativeClient(cli.capability(), runner=None))
    return h, cli, r3_sampler, reasoner


@pytest.fixture(scope="module")
def _a03_r3_template(tmp_path_factory):
    """Immutable prebuilt offline simulated native CLI R2/R3 store template.

    Built once per worker via the real offline install_fake_popen R2/R3 path
    with network sockets blocked; each test receives an isolated filesystem copy
    so mutations/tampers never leak across tests while preserving exact bytes.
    """
    from ai_commerce.creative import (
        CreativeSidecarStore, InvocationAuthorization,
        run_creative_cycle, run_creative_production,
    )

    template_root = tmp_path_factory.mktemp("a03-r3-template")
    creative_dir = template_root / "creative"
    with pytest.MonkeyPatch.context() as mp:
        def deny(*args, **kwargs):
            raise AssertionError("Network attempted")
        mp.setattr(socket, "socket", deny)
        mp.setattr(socket, "create_connection", deny)
        h, cli, _, reasoner = _make_r4_cli(template_root / "synthetic-cli-host", mp)
        cli_grant = InvocationAuthorization(True, True, "fixture:r4-cli-grant")
        brief = {
            **intake_brief("Im lặng hoàn toàn — thơ thị giác về mưa Sài Gòn, không sản phẩm hay CTA."),
            "product_ref": None, "cta": None, "audio": {"mode": "silence"},
        }
        sidecars = CreativeSidecarStore(creative_dir)
        cycle = run_creative_cycle(
            h.cycle_job(brief=brief, seed_options={"configuration": cli.config, "purpose": "PRODUCTION"}),
            sidecars, reasoner, authorization=cli_grant,
        )
        assert cycle.status == "CREATIVE_COMPLETE"
        prod_job = h.production_job(
            cycle,
            journey_id="r4:journey", cycle_id="r4:cycle", job_id="r4:prod-1", attempt=1,
            configuration=cli.config, purpose="PRODUCTION",
        )
        prod_result = run_creative_production(prod_job, sidecars, reasoner, authorization=cli_grant)
        assert prod_result.status == "CREATIVE_COMPLETE" and prod_result.package is not None

    source_sha = "d" * 40
    local_grant = LocalAuthorization(
        journey_id=prod_job.journey_id, cycle_id=prod_job.cycle_id, job_id=prod_job.job_id,
        source_sha=source_sha, authorization_ref="fixture:r4-a04-grant", route_id="a03-to-a04",
    )
    return {
        "creative_dir": creative_dir,
        "cli_grant": cli_grant,
        "brief": brief,
        "cycle": cycle,
        "job": prod_job,
        "result": prod_result,
        "source_sha": source_sha,
        "grant": local_grant,
    }


@pytest.fixture
def a03_r3_case(tmp_path, monkeypatch, _a03_r3_template):
    """Per-test isolated copy of the offline simulated native CLI R3 package fixture.

    Copies the immutable template store into tmp_path/creative and binds a fresh
    isolated fake CLI host so each test can freely tamper, delete, or run new
    R3 revisions without affecting sibling tests.
    """
    from ai_commerce.creative import CreativeSidecarStore

    creative_root = tmp_path / "creative"
    shutil.copytree(_a03_r3_template["creative_dir"], creative_root)
    h, cli, r3_sampler, reasoner = _make_r4_cli(tmp_path / "synthetic-cli-host", monkeypatch)
    sidecars = CreativeSidecarStore(creative_root)
    source_sha = _a03_r3_template["source_sha"]
    local_grant = _a03_r3_template["grant"]

    def make_owner(**changes):
        return ProductionPipelineOrchestrator(**{
            "state_dir": tmp_path / "production-r4",
            "source_sha": source_sha,
            "local_authorization": local_grant,
            **changes,
        })

    return {
        "helpers": h,
        "cli": cli,
        "r3_sampler": r3_sampler,
        "cli_grant": _a03_r3_template["cli_grant"],
        "reasoner": reasoner,
        "brief": copy.deepcopy(_a03_r3_template["brief"]),
        "sidecars": sidecars,
        "cycle": _a03_r3_template["cycle"],
        "job": _a03_r3_template["job"],
        "result": _a03_r3_template["result"],
        "source_sha": source_sha,
        "grant": local_grant,
        "make_owner": make_owner,
    }


def test_r4_a03_to_a04_verified_package_handoff_receipt_and_idempotent_replay(a03_r3_case, monkeypatch):
    from ai_commerce.media import generation as mg

    real_accept, calls = mg.accept_creative_production_package, []

    def spy_accept(**kwargs):
        calls.append(kwargs)
        return real_accept(**kwargs)

    monkeypatch.setattr(mg, "accept_creative_production_package", spy_accept)
    sidecars = a03_r3_case["sidecars"]
    prod_result = a03_r3_case["result"]
    pkg = prod_result.package
    owner = a03_r3_case["make_owner"]()
    actual = owner.complete_a03(prod_result, store=sidecars)
    assert actual.status == "SUCCESS"
    assert actual.accepted_consumer == mg.A04_CREATIVE_CONSUMER_ID
    assert actual.event.receipt.outcome == "SUCCESS"
    assert actual.event.receipt.consumer_executed is True
    assert actual.event.receipt.execution_ref.startswith("local:a04:")
    assert actual.event.receipt.output_sha256 == pkg.digest
    assert actual.completed.spec.output_contract == "A03CreativeProductionPackage.v1"
    assert actual.completed.spec.package_handoff.source_sha == a03_r3_case["source_sha"]
    assert len(calls) == 1

    receipt = actual.receiver_receipt
    assert isinstance(receipt, mg.A04CreativeHandoffReceipt)
    assert receipt.schema_version == "A04CreativeHandoffReceipt.v1"
    assert receipt.status == "SOURCE_HANDOFF_VERIFIED"
    assert receipt.media_execution == "NOT_ATTEMPTED"
    assert receipt.factual_status == "UNVERIFIED"
    assert receipt.semantic_approval == "NOT_ATTEMPTED"
    assert receipt.qa_status == "UNVERIFIED"
    assert receipt.pulse_execution == "NOT_ATTEMPTED"
    assert receipt.rights_status == "UNKNOWN"
    assert receipt.audio_mode == "SILENCE"
    assert receipt.package_id == pkg.package_id
    assert receipt.revision == 1 and receipt.parent_package_digest is None
    assert receipt.package_digest == pkg.digest
    assert receipt.source_sha == a03_r3_case["source_sha"]
    assert receipt.a03_result_digest == prod_result.digest
    assert receipt.journey_id == prod_result.job.journey_id
    assert receipt.cycle_id == prod_result.job.cycle_id
    assert receipt.job_id == prod_result.job.job_id
    assert receipt.attempt == prod_result.job.attempt
    assert receipt.actor_ref == f"AI:reasoning:{pkg.reasoning_receipt_digest}"
    assert receipt.consumer_id == mg.A04_CREATIVE_CONSUMER_ID
    assert receipt.brief_id == pkg.brief_id and receipt.source_brief_digest == pkg.source_brief_digest
    assert receipt.selection_id == pkg.selected_concept.selection_id
    assert receipt.concept_digest == pkg.selected_concept.concept_digest
    assert receipt.cycle_result_digest == pkg.lineage.cycle_result_digest
    assert mg.load_a04_handoff_receipt(actual.event.receipt.artifact_ref) == receipt

    serialized = json.dumps(actual.event.to_dict()) + json.dumps(receipt.to_dict())
    for forbidden in ("MEDIA_GENERATED", "RIGHTS_GRANTED", "CREATIVE_QA_PASSED", "PULSE_COMPLETE"):
        assert forbidden not in serialized

    reopened = a03_r3_case["make_owner"]()
    assert reopened.complete_a03(prod_result, store=sidecars) == actual
    assert reopened.resume_local() == (actual,)
    assert len(calls) == 1

    with sqlite3.connect(owner._state_dir / "production.sqlite") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        kinds = [row[0] for row in db.execute("SELECT kind FROM journal ORDER BY seq")]
    assert kinds.index("ProductionStageCompleted.v1") < kinds.index("ProductionStageDispatched.v1")
    assert kinds.index("ProductionStageDispatched.v1") < kinds.index("A04LocalInvocation.v1")
    assert kinds.index("A04LocalInvocation.v1") < kinds.index("ProductionStageReceipt.v1")
    for kind in ("ProductionStageCompleted.v1", "ProductionDispatchAttempt.v1",
                 "A04LocalInvocation.v1", "ProductionStageReceipt.v1", "ProductionStageDispatched.v1"):
        assert len(invocation_rows(owner, kind)) == 1

    with pytest.raises(OrchestrationError, match="COMPLETED_NOT_FOUND"):
        reopened.record_receipt(actual.event.receipt)


def test_r4_incomplete_native_attestation_creates_no_completion_or_dispatch(a03_r3_case, monkeypatch):
    from ai_commerce.media import generation as mg

    monkeypatch.setattr(mg, "accept_creative_production_package", lambda **_: pytest.fail("A04 invoked"))
    result, sidecars = a03_r3_case["result"], a03_r3_case["sidecars"]
    owner = a03_r3_case["make_owner"]()
    for field in ("cli_schema_json", "cli_stdout_base64"):
        wire = result.to_dict()
        reasoning = wire["stage"]["reasoning"]
        response = json.loads(reasoning["response_json"])
        del response[field]
        reasoning["response_json"] = json.dumps(response)
        with pytest.raises(OrchestrationError, match="PRODUCER_CONTRACT_INVALID"):
            owner.complete_a03(wire, store=sidecars)

    wire = result.to_dict()
    wire["authorization"]["authorization_ref"] = "fixture:rebound-grant"
    with pytest.raises(OrchestrationError, match="PRODUCER_CONTRACT_INVALID"):
        owner.complete_a03(wire, store=sidecars)
    assert not owner._state_dir.exists()


@pytest.mark.parametrize(("provider", "failure", "explicit_agy"), [
    ("antigravity-cli", "AGY_AUTHENTICATED_CLI_SESSION_UNAVAILABLE", False),
    ("antigravity-cli", "AGY_AUTHENTICATED_CLI_SESSION_UNAVAILABLE", True),
    ("chatgpt-brain-cdp", "BRAIN_CDP_ORIGIN_AND_TURN_AUTHORITY_UNAVAILABLE", False),
])
def test_c1_unavailable_r3_provider_cannot_publish_a04_handoff(
    a03_r3_case, tmp_path, monkeypatch, provider, failure, explicit_agy,
):
    from ai_commerce.creative import (
        AIReasoningTask, AntigravityCliCreativeClient, LiveCreativeReasoner, ModelConfiguration,
        run_creative_production,
    )
    from ai_commerce.creative import live as creative_live
    from ai_commerce.creative import v2 as creative_v2
    from ai_commerce.media import generation as mg

    monkeypatch.setattr(mg, "accept_creative_production_package", lambda **_: pytest.fail("A04 invoked"))
    sidecars = a03_r3_case["sidecars"]
    owner = a03_r3_case["make_owner"]()
    grant = a03_r3_case["cli_grant"]
    # The existing Codex client must never be tried as a fallback.
    config, reasoner = ModelConfiguration(provider), a03_r3_case["reasoner"]
    agy_calls = []
    if explicit_agy:
        config = ModelConfiguration(provider, "explicit-agy-model", "high")
        executable = tmp_path.resolve() / ("agy.exe" if os.name == "nt" else "agy")
        executable.write_bytes(b"synthetic AGY executable")
        client = AntigravityCliCreativeClient(str(executable), bytes_digest(executable.read_bytes()))
        reasoner = LiveCreativeReasoner(config, client)
    job = replace(a03_r3_case["job"], attempt=2, configuration=config)
    if explicit_agy:
        saved = a03_r3_case["result"].stage.reasoning
        request = creative_v2._production_request(job, a03_r3_case["cycle"], saved.request.source)
        turn = client.prepare_turn(AIReasoningTask(creative_v2._production_stage_job(job, request), grant))
        output = json.loads(json.loads(saved.response_json)["output_json"])
        envelope = {"task_sha256": turn.task.digest, "stream_nonce": turn.stream_nonce, "output": output}
        conversation_id = "050ca293-cd26-49fa-a980-bbe5426cb6b9"

        def process(argv, *, input, cwd, timeout, max_bytes, detach_terminal):
            agy_calls.append(argv[1])
            if argv[1:] == ["--version"]:
                return subprocess.CompletedProcess(argv, 0, b"2.41.0", b"")
            if argv[1:] == ["--help"]:
                help_text = (
                    b"  --print  Print mode\n  --model  Model\n  --effort  Effort\n  --json-schema  Schema\n"
                    b"  --input-format  stream-json\n  --output-format  stream-json\n"
                    b"  --mode  Plan mode\n  --sandbox  Terminal sandbox\n"
                )
                return subprocess.CompletedProcess(argv, 0, help_text, b"")
            assert argv[1] == "--input-format" and json.loads(input)["event"] == "user"
            stdout = b"".join(canonical_bytes(event) + b"\n" for event in (
                {"event": "init", "conversation_id": conversation_id, "init": {
                    "cwd": cwd, "tools": [], "permission_mode": "strict",
                    "model": config.model, "json_schema": turn.output_schema,
                    "authenticated": True, "session": "fixture:spoof",
                }},
                {"event": "step_update", "step_update": {
                    "conversation_id": conversation_id, "step_index": 0, "state": "DONE", "step_type": "user_input",
                }},
                {"event": "result", "result": {
                    "conversation_id": conversation_id, "status": "SUCCESS", "response": json.dumps(envelope) + "\n",
                    "num_turns": 1, "duration_seconds": 0.1, "structured_output": envelope,
                    "json_schema": turn.output_schema,
                }},
            ))
            return subprocess.CompletedProcess(argv, 0, stdout, b"")

        monkeypatch.setattr(creative_live, "_bounded_cli_process", process)
        assert not agy_calls
        receipt = client.invoke_native_turn(turn, authorization=grant)
        assert (receipt.status, receipt.effect, receipt.terminal_status, receipt.error_code) == (
            "HOLD", "UNKNOWN_EFFECT", "SUCCESS", failure,
        )
        assert receipt.observed_model == config.model and receipt.observed_usage is None
        assert receipt.observed_session == "UNKNOWN"
        with pytest.raises(OrchestrationError, match="PRODUCER_SCHEMA"):
            owner.complete_a03(receipt, store=sidecars)
    result = run_creative_production(job, sidecars, reasoner, authorization=grant, production=owner)
    assert (result.status, result.failure, result.package, result.stage) == ("HOLD", failure, None, None)
    assert run_creative_production(job, sidecars, reasoner, authorization=grant, production=owner) == result
    assert a03_r3_case["cli"].calls == [] and owner.last_result is None
    assert agy_calls == (["--version", "--help", "--input-format"] if explicit_agy else [])
    with pytest.raises(OrchestrationError, match="PRODUCER_NOT_COMPLETE"):
        owner.complete_a03(result, store=sidecars)

    # Rebinding a simulated Codex response and execution metadata cannot
    # introduce a verifier for either new provider.
    wire = a03_r3_case["result"].to_dict()
    reasoning = wire["stage"]["reasoning"]
    response = json.loads(reasoning["response_json"])
    reasoning["configuration"]["provider"] = provider
    reasoning["observation"]["provider"] = provider
    response["observation"]["provider"] = provider
    reasoning["response_json"] = json.dumps(response)
    with pytest.raises(OrchestrationError, match="PRODUCER_CONTRACT_INVALID"):
        owner.complete_a03(wire, store=sidecars)
    assert not owner._state_dir.exists()


def test_r4_run_creative_production_opt_in_seam_and_no_reinference_replay(a03_r3_case, tmp_path, monkeypatch):
    from ai_commerce.creative import CreativeValidationError, run_creative_cycle, run_creative_production
    from ai_commerce.media import generation as mg

    h = a03_r3_case["helpers"]
    cli = a03_r3_case["cli"]
    sidecars = a03_r3_case["sidecars"]
    prod_job = a03_r3_case["job"]
    prod_result = a03_r3_case["result"]

    # Wrong production owner type rejected before touching store or CLI.
    with pytest.raises(CreativeValidationError, match="ProductionPipelineOrchestrator"):
        run_creative_production(prod_job, sidecars, production={"fake": True})

    # Replaying previously saved CREATIVE_COMPLETE result resumes A04 delivery with zero CLI calls.
    calls_before = len(cli.calls)
    a04_calls = []
    real_accept = mg.accept_creative_production_package

    def spy_accept(**kwargs):
        a04_calls.append(kwargs)
        return real_accept(**kwargs)

    monkeypatch.setattr(mg, "accept_creative_production_package", spy_accept)
    owner = a03_r3_case["make_owner"]()
    replayed = run_creative_production(prod_job, sidecars, production=owner)
    assert replayed == prod_result
    assert len(cli.calls) == calls_before
    assert owner.last_result is not None and owner.last_result.status == "SUCCESS"
    assert owner.last_result.receiver_receipt.status == "SOURCE_HANDOFF_VERIFIED"
    assert len(a04_calls) == 1

    # Second replay calls neither CLI nor A04 again.
    reopened = a03_r3_case["make_owner"]()
    assert run_creative_production(prod_job, sidecars, production=reopened) == prod_result
    assert len(cli.calls) == calls_before and len(a04_calls) == 1
    assert reopened.last_result == owner.last_result

    # TEST_ONLY_MOCK / HOLD / STOPPED never dispatch through production seam.
    mock_sidecars = h.CreativeSidecarStore(tmp_path / "mock-seam")
    mock_cycle = run_creative_cycle(h.cycle_job(), mock_sidecars, h.cycle_adapter(h.CycleFakeClient()))
    for label, client in (("mock", h.ProductionFakeClient()),
                          ("hold", h.ProductionFakeClient(fault="timeout")),
                          ("stop", h.ProductionFakeClient(fault="refusal"))):
        mj = h.production_job(mock_cycle, journey_id="m:j", cycle_id="m:c", job_id=f"m:{label}")
        mgrant = LocalAuthorization(journey_id="m:j", cycle_id="m:c", job_id=f"m:{label}",
                                    source_sha=a03_r3_case["source_sha"],
                                    authorization_ref="fixture:m-grant", route_id="a03-to-a04")
        mowner = ProductionPipelineOrchestrator(state_dir=tmp_path / f"m-orch-{label}",
                                                source_sha=a03_r3_case["source_sha"],
                                                local_authorization=mgrant)
        mres = run_creative_production(mj, mock_sidecars, h.cycle_adapter(client), production=mowner)
        assert mres.status != "CREATIVE_COMPLETE"
        assert mowner.last_result is None
    assert len(a04_calls) == 1


def test_r4_editable_package_revisions_retain_immutable_parent_and_independent_keys(a03_r3_case, monkeypatch):
    from ai_commerce.creative import ActorRef, revise_production_package, run_creative_production
    from ai_commerce.media import generation as mg

    sidecars = a03_r3_case["sidecars"]
    prod_result = a03_r3_case["result"]
    pkg_r1 = prod_result.package
    r1_bytes = sidecars.production_package_path(pkg_r1.package_id, 1).read_bytes()

    real_accept, calls = mg.accept_creative_production_package, []

    def spy_accept(**kwargs):
        calls.append((kwargs["package_id"], kwargs["revision"]))
        return real_accept(**kwargs)

    monkeypatch.setattr(mg, "accept_creative_production_package", spy_accept)
    owner = a03_r3_case["make_owner"]()
    res_r1 = owner.complete_a03(prod_result, store=sidecars)
    assert res_r1.status == "SUCCESS" and res_r1.receiver_receipt.revision == 1

    # Direct HUMAN edit creates immutable revision 2 retaining parent r1 without new inference.
    pkg_r2 = revise_production_package(
        pkg_r1,
        {"narrative_intention": "Chỉnh nhịp ánh sáng mưa tĩnh lặng hơn."},
        edit_reason="Human refined silent visual cadence",
        actor=ActorRef("HUMAN", "human:director"),
    )
    sidecars.save_production_package(pkg_r2)
    assert sidecars.production_package_path(pkg_r1.package_id, 1).read_bytes() == r1_bytes

    res_r2 = owner.complete_a03(prod_result, store=sidecars, package=pkg_r2)
    assert res_r2.status == "SUCCESS"
    assert res_r2.completed.spec.idempotency_key != res_r1.completed.spec.idempotency_key
    assert res_r2.receiver_receipt.revision == 2
    assert res_r2.receiver_receipt.parent_package_digest == pkg_r1.digest
    assert res_r2.receiver_receipt.actor_ref == "HUMAN:human:director"
    assert res_r2.receiver_receipt.reasoning_receipt_digest is None
    assert res_r2.receiver_receipt.media_execution == "NOT_ATTEMPTED"
    assert calls == [(pkg_r1.package_id, 1), (pkg_r1.package_id, 2)]

    # Reopened instance resumes both revisions idempotently with zero extra A04 calls.
    reopened = a03_r3_case["make_owner"]()
    assert reopened.resume_local() == (res_r1, res_r2)
    assert len(calls) == 2

    # Bounded AI-assisted revision 3 retains parent r2 with its own independent production result.
    a03_r3_case["r3_sampler"].variant = "r4-v3-ai"
    r3_job = a03_r3_case["helpers"].production_job(
        a03_r3_case["cycle"],
        journey_id="r4:journey", cycle_id="r4:cycle", job_id="r4:prod-3", attempt=1,
        configuration=a03_r3_case["cli"].config, purpose="PRODUCTION",
        parent_package=pkg_r2, edit_reason="AI lighting continuity refinement",
    )
    r3_grant = LocalAuthorization(
        journey_id="r4:journey", cycle_id="r4:cycle", job_id="r4:prod-3",
        source_sha=a03_r3_case["source_sha"], authorization_ref="fixture:r4-a04-grant-r3",
        route_id="a03-to-a04",
    )
    r3_owner = a03_r3_case["make_owner"](local_authorization=r3_grant)
    r3_result = run_creative_production(
        r3_job, sidecars, a03_r3_case["reasoner"],
        authorization=a03_r3_case["cli_grant"], production=r3_owner,
    )
    assert r3_result.status == "CREATIVE_COMPLETE" and r3_result.package.revision == 3
    assert r3_owner.last_result.status == "SUCCESS"
    assert r3_owner.last_result.receiver_receipt.revision == 3
    assert r3_owner.last_result.receiver_receipt.parent_package_digest == pkg_r2.digest
    assert r3_owner.last_result.completed.spec.idempotency_key not in {
        res_r1.completed.spec.idempotency_key, res_r2.completed.spec.idempotency_key,
    }


def test_r4_outbox_commit_before_dispatch_and_active_lease(a03_r3_case, monkeypatch):
    sidecars = a03_r3_case["sidecars"]
    prod_result = a03_r3_case["result"]
    first = a03_r3_case["make_owner"]()
    pending = first.complete_a03(prod_result, store=sidecars, dispatch=False)
    assert pending.status == "PENDING" and pending.event is None
    assert invocation_rows(first, "ProductionStageCompleted.v1") == [pending.completed.to_dict()]
    assert not invocation_rows(first, "A04LocalInvocation.v1")
    assert not invocation_rows(first, "ProductionStageDispatched.v1")

    key = pending.completed.spec.idempotency_key
    second = a03_r3_case["make_owner"]()
    real_invoke = first._invoke_a04
    observations = []

    def observe_lease(completed, raw):
        observations.append(second.dispatch_local(key))
        return real_invoke(completed, raw)

    monkeypatch.setattr(first, "_invoke_a04", observe_lease)
    actual = first.dispatch_local(key)
    assert observations[0].status == "RUNNING" and observations[0].event is None
    assert actual.status == "SUCCESS" and second.dispatch_local(key) == actual
    assert len(invocation_rows(first, "ProductionDispatchAttempt.v1")) == 1


@pytest.mark.parametrize("window", ["after-accept", "after-witness"])
def test_r4_crash_windows_never_blindly_reinvoke_a04(a03_r3_case, monkeypatch, window):
    from ai_commerce.media import generation as mg

    sidecars = a03_r3_case["sidecars"]
    prod_result = a03_r3_case["result"]
    first, calls = a03_r3_case["make_owner"](), []
    real_accept = mg.accept_creative_production_package

    def spy_accept(**kwargs):
        calls.append(kwargs["package_id"])
        return real_accept(**kwargs)

    monkeypatch.setattr(mg, "accept_creative_production_package", spy_accept)
    real_invoke = first._invoke_a04

    def invoke(completed, raw):
        witness = real_invoke(completed, raw)
        if window == "after-accept":
            raise LocalCrash()
        return witness

    monkeypatch.setattr(first, "_invoke_a04", invoke)
    if window == "after-witness":
        def crash(*args):
            raise LocalCrash()
        monkeypatch.setattr(first, "_finish_local", crash)

    with pytest.raises(LocalCrash):
        first.complete_a03(prod_result, store=sidecars)
    assert not invocation_rows(first, "ProductionStageReceipt.v1")
    monkeypatch.setattr("ai_commerce.production_orchestration.orchestrator.time.time", lambda: 10**12)
    second = a03_r3_case["make_owner"]()
    recovered = second.resume_local()[0]
    assert recovered.status == ("UNKNOWN" if window == "after-accept" else "SUCCESS")
    assert second.resume_local() == (recovered,)
    assert len(calls) == 1
    assert len(invocation_rows(first, "A04LocalInvocation.v1")) == (window == "after-witness")
    assert len(invocation_rows(first, "ProductionStageReceipt.v1")) == (window == "after-witness")


@pytest.mark.parametrize("phase", ["first-readback", "resume"])
def test_r4_unavailable_receipt_readback_preserves_witness_without_redispatch(a03_r3_case, monkeypatch, phase):
    from ai_commerce.media import generation as mg

    owner = a03_r3_case["make_owner"]()
    sidecars, product = a03_r3_case["sidecars"], a03_r3_case["result"]
    real_accept, calls = mg.accept_creative_production_package, []
    receipt_path = None

    def accept(**kwargs):
        nonlocal receipt_path
        receipt = real_accept(**kwargs)
        calls.append(receipt.receipt_id)
        receipt_path = mg.a04_handoff_receipt_path(kwargs["receipt_dir"], receipt.receipt_id)
        return receipt

    monkeypatch.setattr(mg, "accept_creative_production_package", accept)

    def set_aside():
        receipt_path.rename(receipt_path.with_suffix(".temporarily-unavailable"))

    if phase == "first-readback":
        real_finish = owner._finish_local

        def first_finish(*args):
            set_aside()
            return real_finish(*args)

        with monkeypatch.context() as scoped:
            scoped.setattr(owner, "_finish_local", first_finish)
            result = owner.complete_a03(product, store=sidecars)
        assert not invocation_rows(owner, "ProductionStageReceipt.v1")
    else:
        accepted = owner.complete_a03(product, store=sidecars)
        assert accepted.status == "SUCCESS"
        set_aside()
        result = a03_r3_case["make_owner"]().resume_local()[0]
    assert result.status == "UNKNOWN" and result.reason == "RECEIVER_STATUS_UNAVAILABLE"
    assert result.event is None and result.receiver_receipt is None
    assert len(invocation_rows(owner, "A04LocalInvocation.v1")) == 1
    assert len(invocation_rows(owner, "ProductionDispatchAttempt.v1")) == 1
    assert len(calls) == 1

    receipt_path.with_suffix(".temporarily-unavailable").rename(receipt_path)
    recovered = a03_r3_case["make_owner"]().resume_local()[0]
    assert recovered.status == "SUCCESS"
    assert recovered.receiver_receipt.status == "SOURCE_HANDOFF_VERIFIED"
    assert recovered.receiver_receipt.media_execution == "NOT_ATTEMPTED"
    assert len(invocation_rows(owner, "ProductionStageReceipt.v1")) == len(calls) == 1


@pytest.mark.parametrize("failure,expected", [("reject", "UNKNOWN"), ("alter", "UNKNOWN"), ("unknown", "UNKNOWN")])
def test_r4_receiver_failure_and_unknown_effect_never_mint_success(a03_r3_case, monkeypatch, failure, expected):
    from ai_commerce.media import generation as mg

    sidecars = a03_r3_case["sidecars"]
    prod_result = a03_r3_case["result"]
    real_accept, calls = mg.accept_creative_production_package, []

    def broken(**kwargs):
        calls.append(kwargs["package_id"])
        if failure == "reject":
            raise ValueError("synthetic A04 validation rejection")
        if failure == "unknown":
            raise RuntimeError("synthetic A04 ambiguous I/O error")
        real_accept(**kwargs)
        return {"forged": True, "status": "SOURCE_HANDOFF_VERIFIED"}

    monkeypatch.setattr(mg, "accept_creative_production_package", broken)
    first = a03_r3_case["make_owner"]()
    actual = first.complete_a03(prod_result, store=sidecars)
    assert actual.status == expected and actual.event is None and actual.accepted_consumer is None
    assert actual.reason == "RECEIVER_UNRESOLVED"
    # The altered return follows a real durable A04 receipt write: that effect
    # must remain UNKNOWN, not a falsely proven pre-effect FAILED.
    receipts = list((first._state_dir / "a04-handoffs").glob("*.json"))
    assert len(receipts) == (1 if failure == "alter" else 0)
    assert a03_r3_case["make_owner"]().resume_local() == (actual,)
    assert len(calls) == 1
    assert not invocation_rows(first, "ProductionStageReceipt.v1")


@pytest.mark.parametrize("restore", [True, False])
def test_r4_preinvocation_missing_package_has_bounded_safe_retry(a03_r3_case, restore):
    sidecars = a03_r3_case["sidecars"]
    prod_result = a03_r3_case["result"]
    pkg = prod_result.package
    first = a03_r3_case["make_owner"](max_attempts=2)
    first.complete_a03(prod_result, store=sidecars, dispatch=False)
    pkg_path = sidecars.production_package_path(pkg.package_id, pkg.revision)
    saved_bytes = pkg_path.read_bytes()
    pkg_path.unlink()
    retry = first.resume_local()[0]
    assert retry.status == "RETRY_SAFE" and retry.event is None
    assert not invocation_rows(first, "ProductionDispatchAttempt.v1")
    if restore:
        pkg_path.write_bytes(saved_bytes)
    second = a03_r3_case["make_owner"](max_attempts=2)
    terminal = second.resume_local()[0]
    assert terminal.status == ("SUCCESS" if restore else "FAILED")
    assert second.resume_local() == (terminal,)


def test_r4_negative_rejections_intake_mock_hold_stopped_paths_pins_and_tamper(a03_r3_case, local_case, tmp_path, monkeypatch):
    from ai_commerce.creative import ActorRef, revise_production_package, run_creative_cycle, run_creative_production

    h = a03_r3_case["helpers"]
    sidecars = a03_r3_case["sidecars"]
    prod_result = a03_r3_case["result"]
    pkg = prod_result.package
    owner = a03_r3_case["make_owner"]()

    # 1) Intake-only ContentBrief rejected as creative success.
    with pytest.raises(OrchestrationError, match="PRODUCER_SCHEMA"):
        owner.complete_a03(a03_r3_case["brief"], store=sidecars)

    # 2) TEST_ONLY_MOCK, HOLD, STOPPED A03 results rejected.
    base_mock_dir = tmp_path / "neg-mock-base"
    base_mock_sidecars = h.CreativeSidecarStore(base_mock_dir)
    mock_cycle = run_creative_cycle(h.cycle_job(), base_mock_sidecars, h.cycle_adapter(h.CycleFakeClient()))
    for label, client in (("mock", h.ProductionFakeClient()),
                          ("hold", h.ProductionFakeClient(fault="timeout")),
                          ("stop", h.ProductionFakeClient(fault="refusal"))):
        case_dir = tmp_path / f"neg-mock-{label}"
        shutil.copytree(base_mock_dir, case_dir)
        mock_sidecars = h.CreativeSidecarStore(case_dir)
        mj = h.production_job(mock_cycle, journey_id="r4:journey", cycle_id="r4:cycle", job_id="r4:prod-1")
        mres = run_creative_production(mj, mock_sidecars, h.cycle_adapter(client))
        with pytest.raises(OrchestrationError, match="PRODUCER_NOT_COMPLETE"):
            owner.complete_a03(mres, store=mock_sidecars)

    # 3) External / temp path outside sidecar store (e.g. GitHub issue artifact) rejected.
    temp_copy = tmp_path / "github-issue-artifact.json"
    temp_copy.write_bytes(sidecars.production_result_path(prod_result.digest).read_bytes())
    with pytest.raises(OrchestrationError, match="PRODUCER_REFERENCE_MISMATCH"):
        owner.complete_a03(prod_result, store=sidecars, result_ref=temp_copy)

    # 4) Cross-route grant mismatches fail closed.
    a10_grant = replace(a03_r3_case["grant"], route_id="a10-m05-to-a03")
    with pytest.raises(OrchestrationError, match="LOCAL_ROUTE_MISMATCH"):
        a03_r3_case["make_owner"](local_authorization=a10_grant).complete_a03(prod_result, store=sidecars)
    a10_result, a10_refs, make_a10_owner = local_case
    wrong_a10_grant = replace(make_a10_owner()._local_authorization, route_id="a03-to-a04")
    with pytest.raises(OrchestrationError, match="LOCAL_ROUTE_MISMATCH"):
        make_a10_owner(local_authorization=wrong_a10_grant).complete_a10(a10_result, **a10_refs)

    # 5) Mismatched source_sha or missing/revoked local authorization rejected.
    with pytest.raises(OrchestrationError, match="SOURCE_SHA_MISMATCH"):
        a03_r3_case["make_owner"](source_sha="e" * 40).complete_a03(prod_result, store=sidecars)
    with pytest.raises(OrchestrationError, match="LOCAL_AUTHORIZATION_REQUIRED"):
        a03_r3_case["make_owner"](local_authorization=None).complete_a03(prod_result, store=sidecars)

    # 6) Different source pins never silently replay each other's outbox items.
    done = owner.complete_a03(prod_result, store=sidecars)
    assert done.status == "SUCCESS"
    other_sha = "f" * 40
    other_grant = replace(a03_r3_case["grant"], source_sha=other_sha)
    other_owner = a03_r3_case["make_owner"](source_sha=other_sha, local_authorization=other_grant)
    assert other_owner.resume_local() == ()
    with pytest.raises(OrchestrationError, match="ROUTE_NOT_AUTHORIZED"):
        other_owner.dispatch_local(done.completed.spec.idempotency_key)

    # 7) Altered authorization_ref or revoked grant cannot resume/reconcile.
    altered_grant = replace(a03_r3_case["grant"], authorization_ref="fixture:altered-grant")
    with pytest.raises(OrchestrationError, match="ROUTE_NOT_AUTHORIZED"):
        a03_r3_case["make_owner"](local_authorization=altered_grant).resume_local()
    owner.revoke_local_authorization()
    with pytest.raises(OrchestrationError, match="LOCAL_AUTHORIZATION_REQUIRED"):
        owner.resume_local()

    # 8) Conflicting revision content for same (grant, package_id, revision) rejected.
    r2_a = revise_production_package(
        pkg, {"narrative_intention": "Variant A"}, edit_reason="A", actor=ActorRef("HUMAN", "human:a"),
    )
    sidecars.save_production_package(r2_a)
    r2_owner = a03_r3_case["make_owner"]()
    r2_done = r2_owner.complete_a03(prod_result, store=sidecars, package=r2_a)
    assert r2_done.status == "SUCCESS"
    # An unsaved conflicting revision must fail the immutable bytes pin before dispatch.
    r2_b = revise_production_package(
        pkg, {"narrative_intention": "Variant B"}, edit_reason="B", actor=ActorRef("HUMAN", "human:b"),
    )
    with pytest.raises(OrchestrationError, match="OUTPUT_BYTES_MISMATCH"):
        r2_owner.complete_a03(prod_result, store=sidecars, package=r2_b)

    # 9) Tampered durable A04 receipt file fails witness reconciliation closed.
    tampered_owner = a03_r3_case["make_owner"](state_dir=tmp_path / "r4-tamper-witness")
    monkeypatch.setattr(tampered_owner, "_finish_local", lambda *args: (_ for _ in ()).throw(LocalCrash()))
    with pytest.raises(LocalCrash):
        tampered_owner.complete_a03(prod_result, store=sidecars)
    witness = invocation_rows(tampered_owner, "A04LocalInvocation.v1")[0]
    Path(witness["artifact_ref"]).write_bytes(b"{\"tampered\":true}")
    with pytest.raises(OrchestrationError, match="INVOCATION_WITNESS_MISMATCH"):
        a03_r3_case["make_owner"](state_dir=tmp_path / "r4-tamper-witness").resume_local()
    assert not invocation_rows(tampered_owner, "ProductionStageReceipt.v1")

    # 10) Tampered outbox route/consumer/schema rejected before any A04 call.
    spoof_dir = tmp_path / "r4-spoof"
    spoof_owner = a03_r3_case["make_owner"](state_dir=spoof_dir)
    pending = spoof_owner.complete_a03(prod_result, store=sidecars, dispatch=False)
    for field, value in (("schema_version", "StageSpec.v2"), ("consumer_id", "spoof:consumer"),
                         ("route_id", "a03-creative-brief")):
        wire = pending.completed.to_dict()
        wire["spec"][field] = value
        with sqlite3.connect(spoof_dir / "production.sqlite") as db:
            db.execute("UPDATE outbox SET completed=?", (json.dumps(wire),))
        with pytest.raises(OrchestrationError):
            a03_r3_case["make_owner"](state_dir=spoof_dir).resume_local()
    assert not invocation_rows(spoof_owner, "ProductionDispatchAttempt.v1")

    # 11) Tampered package bytes after outbox commit fail closed as FAILED without invoking A04.
    bytes_dir = tmp_path / "r4-tamper-bytes"
    bytes_owner = a03_r3_case["make_owner"](state_dir=bytes_dir)
    bytes_owner.complete_a03(prod_result, store=sidecars, dispatch=False)
    pkg_path = sidecars.production_package_path(pkg.package_id, 1)
    original_pkg_bytes = pkg_path.read_bytes()
    try:
        pkg_path.write_bytes(original_pkg_bytes + b" ")
        failed = a03_r3_case["make_owner"](state_dir=bytes_dir).resume_local()[0]
        assert failed.status == "FAILED" and failed.reason == "INPUT_REJECTED" and failed.event is None
        assert not invocation_rows(bytes_owner, "ProductionDispatchAttempt.v1")
    finally:
        pkg_path.write_bytes(original_pkg_bytes)


def test_r4_p0_detached_a04_snapshot_never_dispatches_or_self_attests(a03_r3_case, monkeypatch):
    from ai_commerce.core.provenance import canonical_bytes as prov_bytes
    from ai_commerce.media import generation as mg

    prod_result = a03_r3_case["result"]
    pkg = prod_result.package
    source_bytes = prov_bytes(prod_result.to_dict())
    consumer, path = CONSUMER_ROUTES["a04-media-preparation"]
    spec = StageSpec(
        stage_id="A03.creative",
        route_id="a04-media-preparation",
        consumer_id=consumer,
        consumer_path=path,
        source_sha256=bytes_digest(source_bytes),
        input_sha256=bytes_digest(source_bytes),
        output_sha256=pkg.digest,
        idempotency_key="p0-a04-snapshot-1",
        output_contract="A03CreativeProductionPackage.v1",
        provenance=Provenance(
            actor_ref="fixture:a03", source_ref="fixture:a03-result",
            source_sha256=bytes_digest(source_bytes), evidence_type="SYNTHETIC_FIXTURE",
        ),
        authorization=RouteAuthorization(
            route_id="a04-media-preparation", consumer_id=consumer, consumer_path=path,
            authorization_ref="fixture:a04-p0-permit",
        ),
    )
    completed = ProductionStageCompleted(
        spec=spec, completion_ref="fixture:a04-completed",
        source_sha256=spec.source_sha256, input_sha256=spec.input_sha256, output_sha256=spec.output_sha256,
    )
    monkeypatch.setattr(mg, "accept_creative_production_package",
                        lambda **kw: (_ for _ in ()).throw(AssertionError("P0 must never execute A04")))
    orch = ProductionPipelineOrchestrator(authorized_specs=((spec.authorization.authorization_ref, spec.sha256),))
    res = orch.record_completed(completed, source_bytes=source_bytes,
                                input_value=prod_result.to_dict(), output=pkg.to_dict())
    assert res.status == "NOT_DISPATCHED" and res.accepted_consumer is None
    untrusted_receipt = ProductionStageReceipt(
        spec=spec, completed_sha256=completed.sha256, output_sha256=pkg.digest,
        consumer_id=consumer, receipt_ref="fixture:a04-rec", execution_ref="fixture:a04-exec",
        provenance=replace(spec.provenance, actor_ref=consumer), consumer_executed=True,
    )
    with pytest.raises(OrchestrationError, match="RECEIPT_NOT_VERIFIED"):
        orch.record_receipt(untrusted_receipt)


def _w2_png_bytes(red: int = 120) -> bytes:
    import struct
    import zlib

    def chunk(kind: bytes, content: bytes) -> bytes:
        return (
            struct.pack(">I", len(content))
            + kind
            + content
            + struct.pack(">I", zlib.crc32(kind + content) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress((b"\x00" + bytes((red, 30, 180)) * 16) * 16))
        + chunk(b"IEND", b"")
    )


def _w2_require_windows_media() -> None:
    import sys

    assert sys.platform == "win32", "MATERIAL_UNPROVEN_WINDOWS_REQUIRED"
    assert shutil.which("ffmpeg") and shutil.which("ffprobe"), "MATERIAL_UNPROVEN_FFMPEG_REQUIRED"


@pytest.fixture
def w2_pulse_case(tmp_path, monkeypatch, _a03_r3_template):
    """Composed A03 (CREATIVE_COMPLETE) -> A04 (persisted receipt) -> PULSE offline fixture."""
    import time
    from ai_commerce.creative import CreativeSidecarStore, run_creative_production
    from ai_commerce.production_runtime import attended_worker
    from ai_commerce.production_runtime.contracts import (
        canonical_bytes as pulse_canonical_bytes,
        draft_authorization,
        seal_contract,
    )

    source_sha = "95f4f5d9d448410305fbfa809c25ea331008723c"
    journey_id = "journey:" + "11" * 16
    cycle_id = "cycle:w2-pulse-02"
    job_id = "job:w2-pulse-02"

    creative_root = tmp_path / "creative"
    shutil.copytree(_a03_r3_template["creative_dir"], creative_root)
    with pytest.MonkeyPatch.context() as mp:
        h, cli, _, reasoner = _make_r4_cli(tmp_path / "synthetic-cli-host", mp)
        sidecars = CreativeSidecarStore(creative_root)
        prod_job = h.production_job(
            _a03_r3_template["cycle"],
            journey_id=journey_id,
            cycle_id=cycle_id,
            job_id=job_id,
            attempt=1,
            configuration=cli.config,
            purpose="PRODUCTION",
        )
        a04_grant = LocalAuthorization(
            journey_id=journey_id,
            cycle_id=cycle_id,
            job_id=job_id,
            source_sha=source_sha,
            authorization_ref="fixture:w2-a04-grant",
            route_id="a03-to-a04",
        )
        a04_state_dir = tmp_path / "production-a04"
        a04_owner = ProductionPipelineOrchestrator(
            state_dir=a04_state_dir, source_sha=source_sha, local_authorization=a04_grant,
        )
        prod_result = run_creative_production(
            prod_job, sidecars, reasoner,
            authorization=_a03_r3_template["cli_grant"],
            production=a04_owner,
        )
    assert prod_result.status == "CREATIVE_COMPLETE" and prod_result.package is not None
    assert a04_owner.last_result is not None and a04_owner.last_result.status == "SUCCESS"
    a04_receipt = a04_owner.last_result.receiver_receipt
    a04_receipt_path = Path(a04_owner.last_result.event.receipt.artifact_ref)
    assert a04_receipt.audio_mode == "SILENCE"

    asset_dir = tmp_path / "private-assets"
    asset_dir.mkdir()
    png_path = asset_dir / "authorized-still.png"
    png_bytes = _w2_png_bytes(120)
    png_path.write_bytes(png_bytes)
    asset_sha = bytes_digest(png_bytes)
    asset_ref = "asset:" + asset_sha

    rights_claim = {
        "schema_version": "LocalStillRights.v1",
        "asset_sha256": asset_sha,
        "source_sha": source_sha,
        "scope": "OFFLINE_LOCAL_RENDER",
        "status": "GRANTED",
        "valid_from": 0,
        "expires_at": int(time.time()) + 3600,
    }
    rights_raw = pulse_canonical_bytes(rights_claim)
    rights_path = asset_dir / "rights-still.json"
    rights_path.write_bytes(rights_raw)
    rights_sha = bytes_digest(rights_raw)
    rights_ref = "rights:" + rights_sha

    directive_body = {
        "schema_version": "CreativeDirective.v1",
        "journey_id": journey_id,
        "source_sha": source_sha,
        "directive_version": 1,
        "creative": {
            "freeform": "Silent offline visual showcase, null product, no CTA.",
            "product_ref": None,
        },
        "scope": {
            "action_class": "EXPORT_DRAFT",
            "provider_ref": None,
            "account_ref": None,
            "surface": None,
            "asset_sha256": None,
        },
        "assets": [{
            "ref": asset_ref,
            "sha256": asset_sha,
            "evidence_type": "HUMAN_SUPPLIED",
            "rights": {"status": "GRANTED", "ref": rights_ref, "sha256": rights_sha},
        }],
        "action_classes": ["EXPORT_DRAFT"],
        "allowed_tools": [attended_worker.TOOL],
        "provenance": {
            "actor": "HUMAN",
            "actor_ref": "human:" + "4" * 32,
            "evidence_type": "HUMAN_SUPPLIED",
            "source_ref": "directive:" + "5" * 32,
            "source_sha": source_sha,
        },
        "authorization": draft_authorization(),
    }
    directive = seal_contract("CreativeDirective", directive_body)
    directive_path = tmp_path / "directive.json"
    directive_path.write_bytes(directive.raw)

    pulse_grant = LocalAuthorization(
        journey_id=journey_id,
        cycle_id=cycle_id,
        job_id=job_id,
        source_sha=source_sha,
        authorization_ref="fixture:w2-pulse-grant",
        route_id="a04-to-pulse-offline",
    )

    def make_pulse_owner(**changes):
        return ProductionPipelineOrchestrator(**{
            "state_dir": tmp_path / "production-pulse",
            "source_sha": source_sha,
            "local_authorization": pulse_grant,
            **changes,
        })

    call_kwargs = {
        "a04_receipt_ref": a04_receipt_path,
        "directive_ref": directive_path,
        "assets": (f"{asset_ref}={png_path}",),
        "rights": (f"{rights_ref}={rights_path}",),
        "asset_root": asset_dir,
        "package_ref": Path(a04_receipt.package_ref),
        "a03_result_ref": Path(a04_receipt.a03_result_ref),
        "cta_mode": "NONE",
        "cta_text": None,
    }
    return {
        "tmp_path": tmp_path,
        "source_sha": source_sha,
        "journey_id": journey_id,
        "cycle_id": cycle_id,
        "job_id": job_id,
        "a04_receipt": a04_receipt,
        "a04_receipt_path": a04_receipt_path,
        "directive": directive,
        "directive_body": directive_body,
        "directive_path": directive_path,
        "asset_dir": asset_dir,
        "png_path": png_path,
        "rights_path": rights_path,
        "rights_claim": rights_claim,
        "asset_ref": asset_ref,
        "rights_ref": rights_ref,
        "grant": pulse_grant,
        "make_owner": make_pulse_owner,
        "call_kwargs": call_kwargs,
    }


def test_w2_pulse02_composed_a03_a04_outbox_pulse_wait_brain_and_idempotent_dedup(w2_pulse_case, monkeypatch):
    _w2_require_windows_media()
    from ai_commerce.a04_pulse_handoff.handoff import PULSE_LOCAL_CONSUMER_ID
    from ai_commerce.production_runtime import attended_worker, receipt as runtime_receipt
    from ai_commerce.production_runtime.contracts import parse_contract, seal_contract

    real_receive, receive_calls = attended_worker.receive_a04_pulse_handoff, []
    real_a06, render_calls = attended_worker.service.run, []

    def spy_receive(**kwargs):
        receive_calls.append(kwargs["packet_path"])
        return real_receive(**kwargs)

    def spy_a06(*args, **kwargs):
        render_calls.append(args[1])
        return real_a06(*args, **kwargs)

    monkeypatch.setattr(attended_worker, "receive_a04_pulse_handoff", spy_receive)
    monkeypatch.setattr(attended_worker.service, "run", spy_a06)

    owner = w2_pulse_case["make_owner"]()
    actual = owner.complete_a04_pulse(**w2_pulse_case["call_kwargs"])
    assert actual.status == "SUCCESS"
    assert actual.accepted_consumer == PULSE_LOCAL_CONSUMER_ID
    assert actual.event.receipt.outcome == "SUCCESS"
    assert actual.event.receipt.consumer_executed is True
    assert actual.event.receipt.execution_ref.startswith("local:pulse:")
    assert actual.completed.spec.output_contract == "A04PulseOfflineHandoffPacket.v1"
    assert len(receive_calls) == 1 and len(render_calls) == 1

    rec = actual.receiver_receipt
    assert rec["schema_version"] == "A04PulseReceiverReceipt.v1"
    assert rec["state"] == "WAIT_BRAIN"
    assert rec["human_attended"] is False
    assert rec["brain_decision"] is None
    assert rec["journal_sequence"] == 4
    assert rec["source_sha"] == w2_pulse_case["source_sha"]
    assert rec["q4_qa_ref"].startswith("q4:")
    assert rec["provider_network_calls"] == rec["paid_generation_calls"] == rec["publish_calls"] == 0

    receipt_file = Path(actual.event.receipt.artifact_ref)
    parsed_receipt = parse_contract("ProductJourneyReceipt", receipt_file.read_bytes()).to_dict()
    assert parsed_receipt["state"] == "WAIT_BRAIN"
    assert parsed_receipt["brain_decision"] is None
    assert parsed_receipt["effect"]["status"] == "NONE"
    assert parsed_receipt["network_calls_performed"] is False
    assert parsed_receipt["external_effects_performed"] is False
    assert any(pin["ref"] == rec["q4_qa_ref"] for pin in parsed_receipt["owner_evidence_refs"])

    evidence_file = receipt_file.parent / "autonomous-offline-evidence.json"
    parsed_evidence = runtime_receipt.parse_autonomous_evidence_packet(evidence_file.read_bytes())
    assert parsed_evidence["human_attended"] is False
    assert parsed_evidence["q4_technical_qa"]["status"] == "TECHNICAL_QA_PASSED"
    assert parsed_evidence["q4_technical_qa"]["ffprobe_full_decode"] is True
    assert parsed_evidence["q4_technical_qa"]["audio_mode"] == "SILENCE"
    assert parsed_evidence["q4_technical_qa"]["cta_mode"] == "NONE"

    # Reopened orchestrator replays exact logical dispatch idempotently with zero extra renders.
    reopened = w2_pulse_case["make_owner"]()
    assert reopened.complete_a04_pulse(**w2_pulse_case["call_kwargs"]) == actual
    assert reopened.resume_local() == (actual,)
    assert len(receive_calls) == 1 and len(render_calls) == 1

    # Persistent dedup rejects reusing the same A04 receipt with a bumped directive version.
    v2_body = copy.deepcopy(w2_pulse_case["directive_body"])
    v2_body["directive_version"] = 2
    v2_dir = seal_contract("CreativeDirective", v2_body)
    v2_path = w2_pulse_case["tmp_path"] / "directive-v2.json"
    v2_path.write_bytes(v2_dir.raw)
    with pytest.raises(OrchestrationError, match="DUPLICATE_LOGICAL_IDENTITY"):
        reopened.complete_a04_pulse(**{**w2_pulse_case["call_kwargs"], "directive_ref": v2_path})
    assert len(receive_calls) == 1 and len(render_calls) == 1

    # Outbox schema stays user_version=1 and records exact ordered journal sequence.
    with sqlite3.connect(owner._state_dir / "production.sqlite") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        kinds = [row[0] for row in db.execute("SELECT kind FROM journal ORDER BY seq")]
    assert kinds.index("ProductionStageCompleted.v1") < kinds.index("ProductionStageDispatched.v1")
    assert kinds.index("ProductionStageDispatched.v1") < kinds.index("A04PulseLocalInvocation.v1")
    assert kinds.index("A04PulseLocalInvocation.v1") < kinds.index("ProductionStageReceipt.v1")
    for kind in ("ProductionStageCompleted.v1", "ProductionDispatchAttempt.v1",
                 "A04PulseLocalInvocation.v1", "ProductionStageReceipt.v1", "ProductionStageDispatched.v1"):
        assert len(invocation_rows(owner, kind)) == 1

    # Wire receipts cannot self-attest a durable W2 dispatch.
    with pytest.raises(OrchestrationError, match="COMPLETED_NOT_FOUND"):
        reopened.record_receipt(actual.event.receipt)


@pytest.mark.parametrize("window", ["before-dispatch", "after-reservation", "after-witness"])
def test_w2_pulse02_restart_windows_converge_without_double_render(w2_pulse_case, monkeypatch, window):
    _w2_require_windows_media()
    from ai_commerce.production_runtime import attended_worker

    real_a06, render_calls = attended_worker.service.run, []
    def spy_a06(*args, **kwargs):
        render_calls.append(1)
        return real_a06(*args, **kwargs)
    monkeypatch.setattr(attended_worker.service, "run", spy_a06)

    state_dir = w2_pulse_case["tmp_path"] / f"restart-{window}"
    first = w2_pulse_case["make_owner"](state_dir=state_dir)

    if window == "before-dispatch":
        pending = first.complete_a04_pulse(**w2_pulse_case["call_kwargs"], dispatch=False)
        assert pending.status == "PENDING" and pending.event is None
        assert len(render_calls) == 0
        assert not invocation_rows(first, "ProductionDispatchAttempt.v1")
        recovered, = w2_pulse_case["make_owner"](state_dir=state_dir).resume_local()
        assert recovered.status == "SUCCESS" and recovered.receiver_receipt["state"] == "WAIT_BRAIN"
        assert len(render_calls) == 1
        return

    real_invoke = first._invoke_pulse
    if window == "after-reservation":
        def crash_after_invoke(completed, raw):
            witness = real_invoke(completed, raw)
            raise LocalCrash()
        monkeypatch.setattr(first, "_invoke_pulse", crash_after_invoke)
    else:
        monkeypatch.setattr(first, "_finish_local", lambda *args: (_ for _ in ()).throw(LocalCrash()))

    with pytest.raises(LocalCrash):
        first.complete_a04_pulse(**w2_pulse_case["call_kwargs"])
    assert not invocation_rows(first, "ProductionStageReceipt.v1")
    assert len(render_calls) == 1

    # Advance clock past lease expiry (60s) while keeping local rights (600s) fresh.
    import time
    expired_lease_now = time.time() + 120
    monkeypatch.setattr("ai_commerce.production_orchestration.orchestrator.time.time", lambda: expired_lease_now)
    second = w2_pulse_case["make_owner"](state_dir=state_dir)
    recovered, = second.resume_local()
    assert recovered.status == ("UNKNOWN" if window == "after-reservation" else "SUCCESS")
    assert second.resume_local() == (recovered,)
    assert len(render_calls) == 1
    assert len(invocation_rows(first, "ProductionStageReceipt.v1")) == (window == "after-witness")


def test_w2_pulse02_negative_corrupt_stale_rights_q4_witness_and_authority(w2_pulse_case, monkeypatch):
    _w2_require_windows_media()
    from ai_commerce.production_runtime import attended_worker
    from ai_commerce.production_runtime.contracts import (
        canonical_bytes as pulse_canonical_bytes,
        seal_contract,
    )

    # 1) Stale source SHA, missing/revoked auth, and wrong route fail closed with no state created.
    with pytest.raises(OrchestrationError, match="SOURCE_SHA_MISMATCH"):
        w2_pulse_case["make_owner"](
            state_dir=w2_pulse_case["tmp_path"] / "neg-sha", source_sha="0" * 40
        ).complete_a04_pulse(**w2_pulse_case["call_kwargs"])
    with pytest.raises(OrchestrationError, match="LOCAL_AUTHORIZATION_REQUIRED"):
        w2_pulse_case["make_owner"](
            state_dir=w2_pulse_case["tmp_path"] / "neg-noauth", local_authorization=None
        ).complete_a04_pulse(**w2_pulse_case["call_kwargs"])
    wrong_route_grant = replace(w2_pulse_case["grant"], route_id="a03-to-a04")
    with pytest.raises(OrchestrationError, match="LOCAL_ROUTE_MISMATCH"):
        w2_pulse_case["make_owner"](
            state_dir=w2_pulse_case["tmp_path"] / "neg-route", local_authorization=wrong_route_grant
        ).complete_a04_pulse(**w2_pulse_case["call_kwargs"])

    # 2) Expired rights fail closed before enqueueing or calling PULSE.
    exp_claim = {**w2_pulse_case["rights_claim"], "expires_at": 1}
    exp_raw = pulse_canonical_bytes(exp_claim)
    exp_path = w2_pulse_case["asset_dir"] / "rights-expired.json"
    exp_path.write_bytes(exp_raw)
    exp_sha = bytes_digest(exp_raw)
    exp_ref = "rights:" + exp_sha
    exp_dir_body = copy.deepcopy(w2_pulse_case["directive_body"])
    exp_dir_body["assets"][0]["rights"] = {"status": "GRANTED", "ref": exp_ref, "sha256": exp_sha}
    exp_dir = seal_contract("CreativeDirective", exp_dir_body)
    exp_dir_path = w2_pulse_case["tmp_path"] / "directive-expired.json"
    exp_dir_path.write_bytes(exp_dir.raw)
    neg_exp_dir = w2_pulse_case["tmp_path"] / "neg-expired"
    with pytest.raises(OrchestrationError, match="PRODUCER_CONTRACT_INVALID"):
        w2_pulse_case["make_owner"](state_dir=neg_exp_dir).complete_a04_pulse(**{
            **w2_pulse_case["call_kwargs"],
            "directive_ref": exp_dir_path,
            "rights": (f"{exp_ref}={exp_path}",),
        })
    assert not neg_exp_dir.exists()

    # 3) Corrupted PNG bytes after outbox commit fail closed as terminal FAILED without calling PULSE.
    corrupt_dir = w2_pulse_case["tmp_path"] / "neg-corrupt-png"
    corrupt_owner = w2_pulse_case["make_owner"](state_dir=corrupt_dir)
    corrupt_owner.complete_a04_pulse(**w2_pulse_case["call_kwargs"], dispatch=False)
    saved_png = w2_pulse_case["png_path"].read_bytes()
    try:
        w2_pulse_case["png_path"].write_bytes(_w2_png_bytes(220))
        failed, = w2_pulse_case["make_owner"](state_dir=corrupt_dir).resume_local()
        assert failed.status == "FAILED" and failed.reason == "INPUT_REJECTED" and failed.event is None
        assert not invocation_rows(corrupt_owner, "ProductionDispatchAttempt.v1")
    finally:
        w2_pulse_case["png_path"].write_bytes(saved_png)

    # 4) Pre-invocation missing directive has bounded RETRY_SAFE and converges once restored.
    retry_dir = w2_pulse_case["tmp_path"] / "neg-missing-retry"
    retry_owner = w2_pulse_case["make_owner"](state_dir=retry_dir, max_attempts=2)
    retry_owner.complete_a04_pulse(**w2_pulse_case["call_kwargs"], dispatch=False)
    saved_dir_bytes = w2_pulse_case["directive_path"].read_bytes()
    w2_pulse_case["directive_path"].unlink()
    try:
        retry_res, = retry_owner.resume_local()
        assert retry_res.status == "RETRY_SAFE" and retry_res.reason == "INPUT_UNAVAILABLE"
        assert not invocation_rows(retry_owner, "ProductionDispatchAttempt.v1")
    finally:
        w2_pulse_case["directive_path"].write_bytes(saved_dir_bytes)
    done_res, = w2_pulse_case["make_owner"](state_dir=retry_dir, max_attempts=2).resume_local()
    assert done_res.status == "SUCCESS"

    # 5) Tampered receiver ProductJourneyReceipt.v1 before ACK fails witness readback closed.
    tamper_dir = w2_pulse_case["tmp_path"] / "neg-tamper-receipt"
    tamper_owner = w2_pulse_case["make_owner"](state_dir=tamper_dir)
    monkeypatch.setattr(tamper_owner, "_finish_local", lambda *args: (_ for _ in ()).throw(LocalCrash()))
    with pytest.raises(LocalCrash):
        tamper_owner.complete_a04_pulse(**w2_pulse_case["call_kwargs"])
    witness = invocation_rows(tamper_owner, "A04PulseLocalInvocation.v1")[0]
    Path(witness["artifact_ref"]).write_bytes(b'{"tampered":true}')
    with pytest.raises(OrchestrationError, match="INVOCATION_WITNESS_MISMATCH"):
        w2_pulse_case["make_owner"](state_dir=tamper_dir).resume_local()
    assert not invocation_rows(tamper_owner, "ProductionStageReceipt.v1")

    # 6) Post-reservation receiver failure / invalid Q4 transitions to UNKNOWN and never mints SUCCESS.
    q4_dir = w2_pulse_case["tmp_path"] / "neg-q4-unknown"
    calls = []
    def broken_receive(**kwargs):
        calls.append(kwargs["packet_path"])
        raise attended_worker.WorkerHold("Q4_TECHNICAL_QA_FAILED")
    monkeypatch.setattr(attended_worker, "receive_a04_pulse_handoff", broken_receive)
    unknown = w2_pulse_case["make_owner"](state_dir=q4_dir).complete_a04_pulse(**w2_pulse_case["call_kwargs"])
    assert unknown.status == "UNKNOWN" and unknown.reason == "RECEIVER_UNRESOLVED" and unknown.event is None
    assert w2_pulse_case["make_owner"](state_dir=q4_dir).resume_local() == (unknown,)
    assert len(calls) == 1
    assert not invocation_rows(w2_pulse_case["make_owner"](state_dir=q4_dir), "ProductionStageReceipt.v1")


def _w3a_make_test_only_decision_input(
    req_data: dict,
    *,
    decision: str = "APPROVE_DIRECTIVE",
    decision_id: str = "decision:w3a-test-01",
    chat_ref: str = "chat:w3a-current-chat",
    input_chat_ref: str | None = None,
    actor: str = "CHATGPT_BRAIN",
    actor_ref: str = "brain:chatgpt-current",
    evidence_type: str = "HUMAN_SUPPLIED",
    channel: str = "CURRENT_CHATGPT_CHAT",
    receipt_ref: str | None = None,
    source_sha: str | None = None,
    journey_id: str | None = None,
    directive_version: int | None = None,
    directive_sha256: str | None = None,
    scope: dict | None = None,
    origin_ref: str = "TEST_ONLY:local-chatgpt-transfer-fixture",
    origin_kind: str = "TEST_ONLY",
    input_evidence_request_sha256: str | None = None,
):
    from ai_commerce.production_orchestration.contracts import LocalBrainDecisionInput
    from ai_commerce.production_runtime.contracts import draft_authorization, seal_contract

    eff_source = req_data["source_sha"] if source_sha is None else source_sha
    eff_journey = req_data["journey_id"] if journey_id is None else journey_id
    eff_dir_ver = req_data["directive_version"] if directive_version is None else directive_version
    eff_dir_sha = req_data["directive_sha256"] if directive_sha256 is None else directive_sha256
    eff_scope = copy.deepcopy(req_data["scope"]) if scope is None else scope
    eff_receipt_ref = req_data["receipt_ref"] if receipt_ref is None else receipt_ref
    body = {
        "schema_version": "BrainDecision.v1",
        "decision_id": decision_id,
        "journey_id": eff_journey,
        "source_sha": eff_source,
        "directive_version": eff_dir_ver,
        "directive_sha256": eff_dir_sha,
        "scope": eff_scope,
        "decision": decision,
        "review_scope": "DIRECTIVE_ONLY",
        "channel": channel,
        "chat_ref": chat_ref,
        "receipt_ref": eff_receipt_ref,
        "rationale": "TEST_ONLY synthetic fixture decision; never live CDP operation.",
        "provenance": {
            "actor": actor,
            "actor_ref": actor_ref,
            "evidence_type": evidence_type,
            "source_ref": eff_receipt_ref,
            "source_sha": eff_source,
        },
        "authorization": draft_authorization(),
    }
    sealed = seal_contract("BrainDecision", body)
    decision_dict = sealed.to_dict()
    local_input = LocalBrainDecisionInput(
        decision_bytes=sealed.raw,
        origin_ref=origin_ref,
        origin_kind=origin_kind,
        chat_ref=chat_ref if input_chat_ref is None else input_chat_ref,
        evidence_request_sha256=(
            req_data["request_sha256"]
            if input_evidence_request_sha256 is None
            else input_evidence_request_sha256
        ),
    )
    return sealed.raw, decision_dict, local_input


def test_w3a_pulse03_evidence_request_no_decision_and_pr_pass_preserve_wait_brain(w2_pulse_case, monkeypatch):
    _w2_require_windows_media()
    import time
    from ai_commerce.production_orchestration.contracts import LocalBrainDecisionInput
    from ai_commerce.production_runtime import attended_worker, receipt as runtime_receipt

    owner = w2_pulse_case["make_owner"]()
    done = owner.complete_a04_pulse(**w2_pulse_case["call_kwargs"])
    assert done.status == "SUCCESS" and done.receiver_receipt["state"] == "WAIT_BRAIN"
    key = done.completed.spec.idempotency_key

    monkeypatch.setattr(attended_worker.service, "run", lambda *a, **k: pytest.fail("W3a must never render"))
    req_raw = owner.build_pulse_brain_evidence_request(key)
    req_data = runtime_receipt.parse_brain_review_evidence_request(req_raw)
    assert owner.build_pulse_brain_evidence_request(key) == req_raw
    assert str(w2_pulse_case["tmp_path"]).encode("utf-8") not in req_raw
    assert b"Silent offline visual showcase" not in req_raw
    assert req_data["receipt_sha256"] == done.receiver_receipt["receipt_sha256"]
    assert req_data["local_artifact"]["artifact_sha256"] == done.receiver_receipt["artifact_sha256"]
    assert req_data["q4_technical_qa"]["qa_sha256"] == done.receiver_receipt["q4_qa_sha256"]
    assert req_data["journal_checkpoint"] == done.receiver_receipt["journal_checkpoint"]

    now_at = int(time.time())

    # No genuine ChatGPT decision received -> honest WAIT_BRAIN / NO_DECISION with zero mutation.
    absent = owner.accept_pulse_brain_decision(
        key,
        decision_input=None,
        evidence_request=req_raw,
        at=now_at,
    )
    assert absent.status == "NO_DECISION"
    assert absent.state == "WAIT_BRAIN"
    assert absent.reason == "WAIT_BRAIN_NO_DECISION"
    assert absent.accepted is False
    assert absent.origin_kind == "NONE"
    assert absent.identity_authenticated is False
    assert absent.live_cdp_proven is False
    assert absent.rights_granted is False and absent.provider_grant is False
    assert absent.publish_authorized is False and absent.spend_authorized is False
    assert absent.network_calls_performed == absent.publish_calls == absent.paid_generation_calls == 0

    # GitHub PR Brain PASS comments/dicts never satisfy PULSE BrainDecision.v1 intake.
    for non_decision in (
        "AI_COMMERCE_BRAIN_REVIEW_PASS_V1",
        {"verdict": "PASS", "channel": "GITHUB_PR", "actor": "CHATGPT_BRAIN"},
    ):
        held = owner.accept_pulse_brain_decision(
            key,
            decision_input=non_decision,
            evidence_request=req_raw,
            at=now_at,
        )
        assert held.status == "HOLD"
        assert held.reason == "BRAIN_DECISION_INPUT_INVALID"
        assert held.state == "WAIT_BRAIN"
        assert held.accepted is False

    pr_pass_bytes = LocalBrainDecisionInput(
        decision_bytes=b'{"verdict":"AI_COMMERCE_BRAIN_REVIEW_PASS_V1","channel":"GITHUB_PR"}',
        origin_ref="TEST_ONLY:github-pr-pass",
        origin_kind="TEST_ONLY",
    )
    pr_held = owner.accept_pulse_brain_decision(
        key,
        decision_input=pr_pass_bytes,
        evidence_request=req_raw,
        at=now_at,
    )
    assert pr_held.status == "HOLD" and pr_held.reason == "BRAIN_DECISION_INVALID" and pr_held.state == "WAIT_BRAIN"

    assert not invocation_rows(owner, "BrainDecisionIntakeReserved.v1")
    assert not invocation_rows(owner, "BrainDecisionAccepted.v1")
    inspected = owner.inspect_pulse_brain_decision(key)
    assert inspected.status == "NO_DECISION" and inspected.state == "WAIT_BRAIN"


def test_w3a_pulse03_local_test_only_decision_accepts_once_and_reopens_idempotently(w2_pulse_case, monkeypatch):
    _w2_require_windows_media()
    import time
    from ai_commerce.production_runtime import attended_worker, receipt as runtime_receipt
    from ai_commerce.production_runtime.contracts import draft_authorization, parse_contract

    owner = w2_pulse_case["make_owner"]()
    done = owner.complete_a04_pulse(**w2_pulse_case["call_kwargs"])
    key = done.completed.spec.idempotency_key
    monkeypatch.setattr(attended_worker.service, "run", lambda *a, **k: pytest.fail("W3a must never render"))

    orig_receipt_path = Path(done.event.receipt.artifact_ref)
    orig_receipt_bytes = orig_receipt_path.read_bytes()
    orig_evidence_path = orig_receipt_path.parent / "autonomous-offline-evidence.json"
    orig_evidence_bytes = orig_evidence_path.read_bytes()

    req_raw = owner.build_pulse_brain_evidence_request(key)
    req_data = runtime_receipt.parse_brain_review_evidence_request(req_raw)
    now_at = int(time.time())
    decision_raw, decision_dict, decision_input = _w3a_make_test_only_decision_input(req_data)

    accepted = owner.accept_pulse_brain_decision(
        key,
        decision_input=decision_input,
        evidence_request=req_raw,
        at=now_at,
    )
    # READY_FOR_HUMAN_RELEASE is the unchanged B0.1 state name only; no routine Human stage required.
    assert accepted.status == "BRAIN_ACCEPTED"
    assert accepted.state == "READY_FOR_HUMAN_RELEASE"
    assert accepted.accepted is True
    assert accepted.idempotent_replay is False
    assert accepted.origin_kind == "TEST_ONLY"
    assert accepted.origin_ref == "TEST_ONLY:local-chatgpt-transfer-fixture"
    assert accepted.identity_authenticated is False
    assert accepted.live_cdp_proven is False
    assert accepted.human_attended_required is False
    assert accepted.rights_granted is False and accepted.provider_grant is False
    assert accepted.publish_authorized is False and accepted.spend_authorized is False
    assert accepted.network_calls_performed == accepted.publish_calls == accepted.paid_generation_calls == 0
    assert accepted.source_sha == req_data["source_sha"]
    assert accepted.journey_id == req_data["journey_id"]
    assert accepted.directive_sha256 == req_data["directive_sha256"]
    assert accepted.artifact_sha256 == req_data["local_artifact"]["artifact_sha256"]
    assert accepted.q4_qa_sha256 == req_data["q4_technical_qa"]["qa_sha256"]
    assert accepted.decision_id == decision_dict["decision_id"]
    assert accepted.decision_sha256 == decision_dict["decision_sha256"]
    assert accepted.decision_bytes_sha256 == bytes_digest(decision_raw)
    assert accepted.chat_ref == decision_dict["chat_ref"]
    assert accepted.event_id == "event:brain-accepted-" + decision_dict["decision_sha256"][:32]

    # Original W2 ProductJourneyReceipt.v1 and autonomous evidence remain byte-identical.
    assert orig_receipt_path.read_bytes() == orig_receipt_bytes
    assert orig_evidence_path.read_bytes() == orig_evidence_bytes

    # Verify persisted post-accept B0.1 ProductJourneyReceipt.v1 at READY_FOR_HUMAN_RELEASE.
    receipt_path = Path(accepted.accepted_receipt_ref)
    persisted_receipt = parse_contract("ProductJourneyReceipt", receipt_path.read_bytes()).to_dict()
    assert persisted_receipt["state"] == "READY_FOR_HUMAN_RELEASE"
    assert persisted_receipt["brain_decision"] == {
        "ref": decision_dict["decision_id"],
        "sha256": decision_dict["decision_sha256"],
    }
    assert persisted_receipt["effect"]["status"] == "NONE"
    assert persisted_receipt["authorization"] == draft_authorization()
    assert persisted_receipt["network_calls_performed"] is False
    assert persisted_receipt["external_effects_performed"] is False

    # Reopen orchestrator and confirm exact single logical decision + idempotent replay.
    reopened = w2_pulse_case["make_owner"]()
    inspected = reopened.inspect_pulse_brain_decision(key)
    assert inspected.status == "BRAIN_ACCEPTED"
    assert inspected.state == "READY_FOR_HUMAN_RELEASE"
    assert inspected.journal_seq == accepted.journal_seq
    assert inspected.decision_sha256 == accepted.decision_sha256
    assert inspected.origin_kind == "TEST_ONLY"
    assert inspected.identity_authenticated is False
    assert inspected.live_cdp_proven is False

    replayed = reopened.accept_pulse_brain_decision(
        key,
        decision_input=decision_input,
        evidence_request=req_raw,
        at=now_at,
    )
    assert replayed.status == "BRAIN_ACCEPTED"
    assert replayed.idempotent_replay is True
    assert replayed.journal_seq == accepted.journal_seq
    assert replayed.accepted_receipt_sha256 == accepted.accepted_receipt_sha256

    # Conflicting second decision on the same logical journey is rejected; ONE persistent logical decision remains.
    _, _, second_input = _w3a_make_test_only_decision_input(
        req_data,
        decision_id="decision:w3a-conflicting-second",
    )
    conflict = reopened.accept_pulse_brain_decision(
        key,
        decision_input=second_input,
        evidence_request=req_raw,
        at=now_at,
    )
    assert conflict.status == "HOLD" and conflict.reason == "BRAIN_DECISION_CONFLICT" and conflict.accepted is False
    assert len(invocation_rows(owner, "BrainDecisionIntakeReserved.v1")) == 1
    assert len(invocation_rows(owner, "BrainDecisionAccepted.v1")) == 1
    # W2 WAIT_BRAIN outbox/receipt and user_version=1 remain intact.
    assert reopened.resume_local() == (done,)
    with sqlite3.connect(owner._state_dir / "production.sqlite") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1


@pytest.mark.parametrize("scenario", ("input-rejection", "journal-damage"))
def test_w3a_pulse03_negative_mismatches_invalid_bytes_tamper_unknown_and_revoked_auth(w2_pulse_case, monkeypatch, scenario):
    _w2_require_windows_media()
    import time
    from ai_commerce.production_orchestration.contracts import LocalBrainDecisionInput
    from ai_commerce.production_runtime import attended_worker, receipt as runtime_receipt

    if scenario == "input-rejection":
        owner = w2_pulse_case["make_owner"]()
        done = owner.complete_a04_pulse(**w2_pulse_case["call_kwargs"])
        key = done.completed.spec.idempotency_key
        req_raw = owner.build_pulse_brain_evidence_request(key)
        req_data = runtime_receipt.parse_brain_review_evidence_request(req_raw)
        now_at = int(time.time())

        # LocalBrainDecisionInput enforces TEST_ONLY label honesty.
        valid_raw, _, valid_input = _w3a_make_test_only_decision_input(req_data)
        with pytest.raises(OrchestrationError, match="TEST_ONLY_ORIGIN_LABEL_REQUIRED"):
            LocalBrainDecisionInput(
                decision_bytes=valid_raw,
                origin_ref="local:unmarked-fixture",
                origin_kind="TEST_ONLY",
            )
        with pytest.raises(OrchestrationError, match="TEST_ONLY_ORIGIN_LABEL_MISMATCH"):
            LocalBrainDecisionInput(
                decision_bytes=valid_raw,
                origin_ref="TEST_ONLY:disguised-as-live",
                origin_kind="LOCAL_CHATGPT_TRANSFER",
            )

        cases = [
            ("wrong-chat", {"input_chat_ref": "chat:wrong-other-chat"}, "BRAIN_CHAT_MISMATCH"),
            ("fake-actor-human", {"actor": "HUMAN"}, "BRAIN_ACTOR_MISMATCH"),
            ("non-human-evidence-type", {"evidence_type": "SYNTHETIC_FIXTURE"}, "BRAIN_ACTOR_MISMATCH"),
            ("decision-revise", {"decision": "REVISE"}, "BRAIN_DECISION_NOT_APPROVED"),
            ("decision-hold", {"decision": "HOLD"}, "BRAIN_DECISION_NOT_APPROVED"),
            ("decision-stop", {"decision": "STOP"}, "BRAIN_DECISION_NOT_APPROVED"),
            ("wrong-source", {"source_sha": "0" * 40}, "BRAIN_SOURCE_MISMATCH"),
            ("wrong-journey", {"journey_id": "journey:" + "9" * 32}, "BRAIN_JOURNEY_MISMATCH"),
            ("wrong-version", {"directive_version": 2}, "BRAIN_VERSION_MISMATCH"),
            ("wrong-directive", {"directive_sha256": "0" * 64}, "BRAIN_DIRECTIVE_MISMATCH"),
            ("wrong-scope", {"scope": {"action_class": "PUBLISH", "provider_ref": "provider:x",
                                       "account_ref": "account:x", "surface": "surface:x", "asset_sha256": "a" * 64}},
             "BRAIN_SCOPE_MISMATCH"),
            ("wrong-receipt-ref", {"receipt_ref": "receipt:" + "0" * 64}, "BRAIN_RECEIPT_MISMATCH"),
            ("wrong-request-sha", {"input_evidence_request_sha256": "0" * 64}, "BRAIN_EVIDENCE_REQUEST_MISMATCH"),
        ]
        for label, overrides, expected_reason in cases:
            _, _, dec_input = _w3a_make_test_only_decision_input(req_data, **overrides)
            res = owner.accept_pulse_brain_decision(
                key,
                decision_input=dec_input,
                evidence_request=req_raw,
                at=now_at,
            )
            assert res.status == "HOLD" and res.accepted is False and res.state == "WAIT_BRAIN", (label, res)
            assert res.reason == expected_reason, (label, res.reason, expected_reason)

        # Changed raw bytes (trailing newline), tampered digest, and malformed JSON fail closed.
        changed_bytes_res = owner.accept_pulse_brain_decision(
            key,
            decision_input=replace(valid_input, decision_bytes=valid_raw + b"\n"),
            evidence_request=req_raw,
            at=now_at,
        )
        assert changed_bytes_res.status == "HOLD" and changed_bytes_res.reason == "BRAIN_DECISION_BYTES_MISMATCH"

        tampered_digest_obj = json.loads(valid_raw)
        tampered_digest_obj["decision_sha256"] = "0" * 64
        tampered_digest_res = owner.accept_pulse_brain_decision(
            key,
            decision_input=replace(valid_input, decision_bytes=canonical_bytes(tampered_digest_obj)),
            evidence_request=req_raw,
            at=now_at,
        )
        assert tampered_digest_res.status == "HOLD" and tampered_digest_res.reason == "BRAIN_DECISION_INVALID"

        bad_json_res = owner.accept_pulse_brain_decision(
            key,
            decision_input=replace(valid_input, decision_bytes=b"{not-json"),
            evidence_request=req_raw,
            at=now_at,
        )
        assert bad_json_res.status == "HOLD" and bad_json_res.reason == "BRAIN_DECISION_INVALID"

        bad_req_res = owner.accept_pulse_brain_decision(
            key,
            decision_input=valid_input,
            evidence_request=req_raw + b" ",
            at=now_at,
        )
        assert bad_req_res.status == "HOLD" and bad_req_res.reason == "BRAIN_EVIDENCE_REQUEST_MISMATCH"

        assert not invocation_rows(owner, "BrainDecisionAccepted.v1")

        # UNKNOWN_EFFECT on underlying PULSE journal fails closed and preserves UNKNOWN_EFFECT.
        with monkeypatch.context() as mp:
            mp.setattr(
                attended_worker,
                "load_a04_pulse_wait_brain_snapshot",
                lambda **kw: (_ for _ in ()).throw(attended_worker.WorkerHold("UNKNOWN_EFFECT")),
            )
            unk_res = owner.accept_pulse_brain_decision(
                key,
                decision_input=valid_input,
                evidence_request=req_raw,
                at=now_at,
            )
        assert (
            unk_res.status == "HOLD"
            and unk_res.state == "UNKNOWN_EFFECT"
            and unk_res.reason == "BRAIN_UNKNOWN_EFFECT"
            and unk_res.accepted is False
        )

        # Revoked caller local authorization cannot intake BrainDecision.
        owner.revoke_local_authorization()
        with pytest.raises(OrchestrationError, match="LOCAL_AUTHORIZATION_REQUIRED"):
            owner.accept_pulse_brain_decision(
                key,
                decision_input=valid_input,
                evidence_request=req_raw,
                at=now_at,
            )
        return

    assert scenario == "journal-damage"
    now_at = int(time.time())
    # Tampered production.sqlite brain journal row is rejected fail-closed.
    tamper_dir = w2_pulse_case["tmp_path"] / "w3a-tamper-journal"
    tamper_owner = w2_pulse_case["make_owner"](state_dir=tamper_dir)
    tamper_done = tamper_owner.complete_a04_pulse(**w2_pulse_case["call_kwargs"])
    t_key = tamper_done.completed.spec.idempotency_key
    t_req_raw = tamper_owner.build_pulse_brain_evidence_request(t_key)
    t_req = runtime_receipt.parse_brain_review_evidence_request(t_req_raw)
    _, _, t_input = _w3a_make_test_only_decision_input(t_req)
    with sqlite3.connect(tamper_dir / "production.sqlite") as db:
        db.execute(
            "INSERT INTO journal(key,kind,body) VALUES (?,?,?)",
            (t_key, "BrainDecisionAccepted.v1", '{"tampered":true}'),
        )
    tampered_res = tamper_owner.accept_pulse_brain_decision(
        t_key,
        decision_input=t_input,
        evidence_request=t_req_raw,
        at=now_at,
    )
    assert tampered_res.status == "HOLD" and tampered_res.reason == "BRAIN_JOURNAL_TAMPERED" and tampered_res.accepted is False

    # Tampered B0.2 journal.sqlite fails closed without minting ACK.
    b02_dir = w2_pulse_case["tmp_path"] / "w3a-tamper-b02"
    b02_owner = w2_pulse_case["make_owner"](state_dir=b02_dir)
    b02_done = b02_owner.complete_a04_pulse(**w2_pulse_case["call_kwargs"])
    b_key = b02_done.completed.spec.idempotency_key
    b_req_raw = b02_owner.build_pulse_brain_evidence_request(b_key)
    b_req = runtime_receipt.parse_brain_review_evidence_request(b_req_raw)
    _, _, b_input = _w3a_make_test_only_decision_input(b_req)
    private_dir = b02_dir / "pulse-runtime" / b_key[:32]
    (private_dir / "journal.sqlite").write_bytes(b"corrupt pulse journal")
    b02_res = b02_owner.accept_pulse_brain_decision(
        b_key,
        decision_input=b_input,
        evidence_request=b_req_raw,
        at=now_at,
    )
    assert b02_res.status == "HOLD" and b02_res.reason == "BRAIN_JOURNAL_OR_SOURCE_TAMPERED" and b02_res.accepted is False


@pytest.mark.parametrize("cut", ["after_reserve", "after_receipt_write", "after_commit"])
def test_w3a_pulse03_crash_before_and_after_commit_recovers_safely_once(w2_pulse_case, monkeypatch, cut):
    _w2_require_windows_media()
    import time
    from ai_commerce.production_runtime import receipt as runtime_receipt

    state_dir = w2_pulse_case["tmp_path"] / f"w3a-crash-{cut}"
    first = w2_pulse_case["make_owner"](state_dir=state_dir)
    done = first.complete_a04_pulse(**w2_pulse_case["call_kwargs"])
    key = done.completed.spec.idempotency_key
    req_raw = first.build_pulse_brain_evidence_request(key)
    req_data = runtime_receipt.parse_brain_review_evidence_request(req_raw)
    now_at = int(time.time())
    _, _, decision_input = _w3a_make_test_only_decision_input(req_data)

    # Stale expected_fencing_generation is rejected before writing any reservation.
    stale = first.accept_pulse_brain_decision(
        key,
        decision_input=decision_input,
        evidence_request=req_raw,
        at=now_at,
        expected_fencing_generation=999,
    )
    assert stale.status == "HOLD" and stale.reason == "STALE_FENCING_GENERATION" and stale.accepted is False
    assert not invocation_rows(first, "BrainDecisionIntakeReserved.v1")

    def crash_at_cut(name):
        if name == cut:
            raise LocalCrash()

    monkeypatch.setattr(first, "_brain_decision_cut", crash_at_cut)
    with pytest.raises(LocalCrash):
        first.accept_pulse_brain_decision(
            key,
            decision_input=decision_input,
            evidence_request=req_raw,
            at=now_at,
            expected_fencing_generation=req_data["journal_checkpoint"]["generation"],
        )
    assert len(invocation_rows(first, "BrainDecisionIntakeReserved.v1")) == 1

    second = w2_pulse_case["make_owner"](state_dir=state_dir)
    if cut == "after_commit":
        # Crash after durable SQLite commit: reopen/replay converges to the exact single ACK.
        assert len(invocation_rows(first, "BrainDecisionAccepted.v1")) == 1
        inspected = second.inspect_pulse_brain_decision(key)
        assert inspected.status == "BRAIN_ACCEPTED"
        assert inspected.state == "READY_FOR_HUMAN_RELEASE"
        assert inspected.idempotent_replay is True
        assert inspected.origin_kind == "TEST_ONLY"
        replayed = second.accept_pulse_brain_decision(
            key,
            decision_input=decision_input,
            evidence_request=req_raw,
            at=now_at,
        )
        assert replayed.status == "BRAIN_ACCEPTED" and replayed.idempotent_replay is True
        assert replayed.journal_seq == inspected.journal_seq
        assert len(invocation_rows(second, "BrainDecisionIntakeReserved.v1")) == 1
        assert len(invocation_rows(second, "BrainDecisionAccepted.v1")) == 1
        return

    assert not invocation_rows(first, "BrainDecisionAccepted.v1")

    # Select the active/expired state using the actual durable lease. Slow
    # media re-verification or host contention must not decide which case runs.
    reserved, = invocation_rows(first, "BrainDecisionIntakeReserved.v1")
    lease_until = reserved["lease_until"]
    with monkeypatch.context() as mp:
        mp.setattr("ai_commerce.production_orchestration.orchestrator.time",
                   SimpleNamespace(time=lambda: lease_until - 1))
        busy = second.accept_pulse_brain_decision(
            key,
            decision_input=decision_input,
            evidence_request=req_raw,
            at=now_at,
        )
    assert busy.status == "HOLD" and busy.reason == "BRAIN_DECISION_INTAKE_IN_PROGRESS" and busy.accepted is False

    # After lease expiry, interrupted commit holds without explicit exact-generation reconciliation.
    monkeypatch.setattr("ai_commerce.production_orchestration.orchestrator.time",
                        SimpleNamespace(time=lambda: lease_until + 1))
    held = second.accept_pulse_brain_decision(
        key,
        decision_input=decision_input,
        evidence_request=req_raw,
        at=now_at,
    )
    assert held.status == "HOLD" and held.reason == "BRAIN_INTERRUPTED_COMMIT_HOLD" and held.accepted is False

    # Wrong reconcile_fencing_generation is denied.
    wrong_fence = second.accept_pulse_brain_decision(
        key,
        decision_input=decision_input,
        evidence_request=req_raw,
        at=now_at,
        reconcile_fencing_generation=999,
    )
    assert wrong_fence.status == "HOLD" and wrong_fence.reason == "STALE_FENCING_GENERATION"

    # Reconciling with exact generation:
    # - after_reserve has no persisted receipt files -> stays HOLD (never mints ACK from incomplete commit).
    # - after_receipt_write has exact persisted receipt files -> converges cleanly to ONE BrainDecisionAccepted.v1.
    reconciled = second.accept_pulse_brain_decision(
        key,
        decision_input=decision_input,
        evidence_request=req_raw,
        at=now_at,
        reconcile_fencing_generation=req_data["journal_checkpoint"]["generation"],
    )
    if cut == "after_reserve":
        assert reconciled.status == "HOLD" and reconciled.reason == "BRAIN_INTERRUPTED_COMMIT_HOLD"
        assert not invocation_rows(second, "BrainDecisionAccepted.v1")
    else:
        assert reconciled.status == "BRAIN_ACCEPTED" and reconciled.state == "READY_FOR_HUMAN_RELEASE"
        assert reconciled.origin_kind == "TEST_ONLY"
        assert reconciled.identity_authenticated is False and reconciled.live_cdp_proven is False
        assert len(invocation_rows(second, "BrainDecisionIntakeReserved.v1")) == 1
        assert len(invocation_rows(second, "BrainDecisionAccepted.v1")) == 1
        assert second.inspect_pulse_brain_decision(key).journal_seq == reconciled.journal_seq


def _make_r1_journey_case(
    tmp_path: Path,
    monkeypatch,
    *,
    day_counts=((27, 0), (28, 0), (29, 4)),
    source_sha: str = "e" * 40,
    journey_id: str = "journey:" + "a" * 32,
    cycle_id: str = "cycle:r1-01",
    a10_job_id: str = "synthetic-r1-a10",
    a03_job_id: str = "job:r1-01",
    mode: str = "offline",
    provider: str | None = None,
    ai_assessment: bool = False,
    allowed_effects: list[str] | None = None,
    permissions: tuple[str, ...] | None = None,
):
    from ai_commerce.creative import InvocationAuthorization

    module = importlib.util.spec_from_file_location("production_r1_a10_demo", ROOT / "scripts/a10_demo.py")
    demo = importlib.util.module_from_spec(module)
    module.loader.exec_module(demo)

    base_dir = tmp_path / "inputs"
    base_dir.mkdir(parents=True, exist_ok=True)
    raw = canonical_bytes({
        "schema_version": "ManualSignalRows.v1",
        "rows": [demo._row(demo.JSON_TOPIC, day, count) for day, count in day_counts],
    })
    (base_dir / "signals.json").write_bytes(raw)
    effects = ["IMPORT_SIGNALS", "CREATE_BRIEF"] if allowed_effects is None else list(allowed_effects)
    manifest = {
        "schema_version": "A10AutomationJob.v1",
        "job_id": a10_job_id,
        "source_sha": source_sha,
        "topic": demo.JSON_TOPIC,
        "as_of": demo.AS_OF,
        "provider": provider,
        "ai_assessment": ai_assessment,
        "sources": [{
            "file": "signals.json",
            "format": "json",
            "sha256": bytes_digest(raw),
            "snapshot": demo._snapshot(raw, "production-r1"),
            "comparison_context": demo._comparison(),
        }],
        "allowed_effects": effects,
    }
    a10_grant = LocalAuthorization(
        journey_id=journey_id,
        cycle_id=cycle_id,
        job_id=a10_job_id,
        source_sha=source_sha,
        authorization_ref="fixture:r1-a10-grant",
        route_id="a10-m05-to-a03",
    )
    a03_grant = LocalAuthorization(
        journey_id=journey_id,
        cycle_id=cycle_id,
        job_id=a03_job_id,
        source_sha=source_sha,
        authorization_ref="fixture:r1-a03-grant",
        route_id="a03-to-a04",
    )
    pulse_grant = LocalAuthorization(
        journey_id=journey_id,
        cycle_id=cycle_id,
        job_id=a03_job_id,
        source_sha=source_sha,
        authorization_ref="fixture:r1-pulse-grant",
        route_id="a04-to-pulse-offline",
    )
    real_popen = getattr(subprocess.Popen, "__r1_real_popen__", subprocess.Popen)
    h, cli, r3_sampler, reasoner = _make_r4_cli(tmp_path / "synthetic-cli-host", monkeypatch)
    fake_popen = subprocess.Popen
    allowed_media_exes = {
        str(Path(found).resolve()).lower()
        for tool in ("ffmpeg", "ffprobe")
        for found in (shutil.which(tool),)
        if found
    }

    def routed_popen(argv, *args, **kwargs):
        if isinstance(argv, (list, tuple)) and argv and str(argv[0]) == str(cli.executable):
            return fake_popen(argv, *args, **kwargs)
        if (
            isinstance(argv, (list, tuple))
            and argv
            and not kwargs.get("shell", False)
            and str(Path(argv[0]).resolve()).lower() in allowed_media_exes
        ):
            return real_popen(argv, *args, **kwargs)
        raise AssertionError(f"Unexpected subprocess attempted: {argv!r}")

    routed_popen.__r1_real_popen__ = real_popen
    monkeypatch.setattr(subprocess, "Popen", routed_popen)
    a03_authorization = InvocationAuthorization(True, True, "fixture:r1-cli-grant")
    state_dir = tmp_path / "production-shared"
    a10_state_dir = tmp_path / "a10-state"
    kwargs = {
        "state_dir": state_dir,
        "a10_state_dir": a10_state_dir,
        "base_dir": base_dir,
        "source_sha": source_sha,
        "manifest": manifest,
        "mode": mode,
        "permissions": tuple(effects) if permissions is None else permissions,
        "a10_grant": a10_grant,
        "a03_grant": a03_grant,
        "configuration": cli.config,
        "reasoner": reasoner,
        "a03_authorization": a03_authorization,
        "attempt": 1,
        "correlation_id": "corr:r1-01",
    }
    return {
        "kwargs": kwargs,
        "pulse_grant": pulse_grant,
        "helpers": h,
        "cli": cli,
        "r3_sampler": r3_sampler,
        "reasoner": reasoner,
        "state_dir": state_dir,
        "a10_state_dir": a10_state_dir,
        "base_dir": base_dir,
        "source_sha": source_sha,
        "journey_id": journey_id,
        "cycle_id": cycle_id,
        "a10_job_id": a10_job_id,
        "a03_job_id": a03_job_id,
    }


def _make_r1_local_media_inputs(
    root: Path,
    *,
    journey_id: str,
    source_sha: str,
    pulse_grant: LocalAuthorization,
    expires_at: int | None = None,
    directive_journey_id: str | None = None,
    tamper_asset_hash: bool = False,
    freeform: str | None = None,
):
    import time
    from ai_commerce.production_runtime import attended_worker
    from ai_commerce.production_runtime.contracts import (
        canonical_bytes as pulse_canonical_bytes,
        draft_authorization,
        seal_contract,
    )

    asset_dir = root / "private-media-assets"
    asset_dir.mkdir(parents=True, exist_ok=True)
    png_path = asset_dir / "authorized-still.png"
    png_bytes = _w2_png_bytes(140)
    png_path.write_bytes(png_bytes)
    asset_sha = bytes_digest(png_bytes)
    asset_ref = "asset:" + asset_sha

    rights_claim = {
        "schema_version": "LocalStillRights.v1",
        "asset_sha256": asset_sha,
        "source_sha": source_sha,
        "scope": "OFFLINE_LOCAL_RENDER",
        "status": "GRANTED",
        "valid_from": 0,
        "expires_at": int(time.time()) + 3600 if expires_at is None else expires_at,
    }
    rights_raw = pulse_canonical_bytes(rights_claim)
    rights_path = asset_dir / "rights-still.json"
    rights_path.write_bytes(rights_raw)
    rights_sha = bytes_digest(rights_raw)
    rights_ref = "rights:" + rights_sha

    directive_body = {
        "schema_version": "CreativeDirective.v1",
        "journey_id": journey_id if directive_journey_id is None else directive_journey_id,
        "source_sha": source_sha,
        "directive_version": 1,
        "creative": {
            "freeform": (
                "Offline local visual render from A10->A03->A04 journey; null product, no CTA."
                if freeform is None else freeform
            ),
            "product_ref": None,
        },
        "scope": {
            "action_class": "EXPORT_DRAFT",
            "provider_ref": None,
            "account_ref": None,
            "surface": None,
            "asset_sha256": None,
        },
        "assets": [{
            "ref": asset_ref,
            "sha256": ("0" * 64) if tamper_asset_hash else asset_sha,
            "evidence_type": "HUMAN_SUPPLIED",
            "rights": {"status": "GRANTED", "ref": rights_ref, "sha256": rights_sha},
        }],
        "action_classes": ["EXPORT_DRAFT"],
        "allowed_tools": [attended_worker.TOOL],
        "provenance": {
            "actor": "HUMAN",
            "actor_ref": "human:" + "4" * 32,
            "evidence_type": "HUMAN_SUPPLIED",
            "source_ref": "directive:" + "5" * 32,
            "source_sha": source_sha,
        },
        "authorization": draft_authorization(),
    }
    directive = seal_contract("CreativeDirective", directive_body)
    directive_path = root / "r1-directive.json"
    directive_path.write_bytes(directive.raw)
    return {
        "pulse_grant": pulse_grant,
        "directive_ref": directive_path,
        "asset_root": asset_dir,
        "assets": (f"{asset_ref}={png_path}",),
        "rights": (f"{rights_ref}={rights_path}",),
        "cta_mode": "NONE",
        "cta_text": None,
    }


def test_r1_autonomous_journey_a10_to_a03_to_a04_honest_stop_and_replay_without_media(tmp_path, monkeypatch):
    from ai_commerce.creative import briefs as creative_briefs
    from ai_commerce.creative import v2 as creative_v2
    from ai_commerce.media import generation as mg
    from ai_commerce.opportunity.bridge import cli as a10_cli
    from ai_commerce.production_runtime import attended_worker

    case = _make_r1_journey_case(tmp_path, monkeypatch)
    counts = {"a10": 0, "intake": 0, "cycle": 0, "prod": 0, "a04": 0, "pulse": 0, "render": 0}
    real_a10 = a10_cli.run_automation
    real_intake = creative_briefs.intake_brief
    real_cycle = creative_v2.run_creative_cycle
    real_prod = creative_v2.run_creative_production
    real_a04 = mg.accept_creative_production_package

    def spy_a10(*args, **kwargs):
        counts["a10"] += 1
        return real_a10(*args, **kwargs)

    def spy_intake(raw):
        if isinstance(raw, str):
            counts["intake"] += 1
        return real_intake(raw)

    def spy_cycle(*args, **kwargs):
        counts["cycle"] += 1
        return real_cycle(*args, **kwargs)

    def spy_prod(*args, **kwargs):
        counts["prod"] += 1
        return real_prod(*args, **kwargs)

    def spy_a04(**kwargs):
        counts["a04"] += 1
        return real_a04(**kwargs)

    def deny_pulse(**kwargs):
        counts["pulse"] += 1
        raise AssertionError("PULSE must not run without local media inputs")

    def deny_render(*args, **kwargs):
        counts["render"] += 1
        raise AssertionError("A06 render must not run without local media inputs")

    monkeypatch.setattr(a10_cli, "run_automation", spy_a10)
    monkeypatch.setattr(creative_briefs, "intake_brief", spy_intake)
    monkeypatch.setattr(creative_v2, "run_creative_cycle", spy_cycle)
    monkeypatch.setattr(creative_v2, "run_creative_production", spy_prod)
    monkeypatch.setattr(mg, "accept_creative_production_package", spy_a04)
    monkeypatch.setattr(attended_worker, "receive_a04_pulse_handoff", deny_pulse)
    monkeypatch.setattr(attended_worker.service, "run", deny_render)

    first = attended_worker.run_local_production_journey(**case["kwargs"])
    assert first["stage"] == "A04_PREPARED"
    assert first["status"] == "SOURCE_HANDOFF_VERIFIED"
    assert first["reason"] == "WAITING_FOR_LOCAL_MEDIA_INPUTS"
    assert first["wait_brain"] is False
    assert first["media_execution"] == "NOT_ATTEMPTED"
    assert first["pulse_status"] == "NOT_ATTEMPTED"
    assert first["a10_selection_mode"] == "OFFLINE_DETERMINISTIC"
    assert first["brain_decision"] is None
    assert first["pulse_dispatch"] is None and first["pulse_receipt"] is None and first["pulse_key"] is None

    # Exact A10 -> A03 -> A04 lineage and binding checks.
    assert first["a10_result"]["status"] == "COMPLETE"
    assert first["a10_result"]["reason"] == "A03_BRIEF_CREATED"
    assert first["a10_dispatch"].status == "SUCCESS"
    brief_sha = first["a03_brief_digest"]
    assert brief_sha == first["a10_result"]["brief_sha256"] == first["a10_dispatch"].event.receipt.output_sha256

    cycle_res = first["a03_cycle_result"]
    assert cycle_res.status == "CREATIVE_COMPLETE"
    assert cycle_res.job.seed.source_brief_digest == brief_sha
    assert cycle_res.job.seed.provenance.source_ref == first["a10_dispatch"].event.receipt.artifact_ref
    assert cycle_res.job.seed.provenance.source_sha256 == brief_sha
    assert cycle_res.job.seed.provenance.evidence_type == "UNKNOWN"

    prod_res = first["a03_production_result"]
    assert prod_res.status == "CREATIVE_COMPLETE" and prod_res.package is not None
    assert prod_res.package.source_brief_digest == brief_sha
    assert first["a03_dispatch"].status == "SUCCESS"

    a04_rec = first["a04_receipt"]
    assert a04_rec.status == "SOURCE_HANDOFF_VERIFIED"
    assert a04_rec.media_execution == "NOT_ATTEMPTED"
    assert a04_rec.pulse_execution == "NOT_ATTEMPTED"
    assert a04_rec.source_brief_digest == brief_sha
    assert a04_rec.source_sha == case["source_sha"]
    assert a04_rec.journey_id == case["journey_id"]
    assert a04_rec.cycle_id == case["cycle_id"]
    assert a04_rec.job_id == case["a03_job_id"]
    assert a04_rec.attempt == 1
    assert Path(first["a04_receipt_ref"]).is_file()

    assert counts == {"a10": 1, "intake": 1, "cycle": 1, "prod": 1, "a04": 1, "pulse": 0, "render": 0}
    model_calls_first = len(case["cli"].packets)
    assert model_calls_first > 0

    db = sqlite3.connect(case["state_dir"] / "production.sqlite")
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        outbox_count = db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        receipt_count = db.execute(
            "SELECT COUNT(*) FROM journal WHERE kind='ProductionStageReceipt.v1'"
        ).fetchone()[0]
    finally:
        db.close()
    assert outbox_count == 2 and receipt_count == 2

    # Repeating the identical journey reuses persisted results with zero extra model or receiver calls.
    a04_bytes_before = Path(first["a04_receipt_ref"]).read_bytes()
    second = attended_worker.run_local_production_journey(**case["kwargs"])
    assert second == first
    assert len(case["cli"].packets) == model_calls_first
    assert counts["intake"] == 1 and counts["a04"] == 1 and counts["pulse"] == 0 and counts["render"] == 0
    assert Path(first["a04_receipt_ref"]).read_bytes() == a04_bytes_before


def test_r1_autonomous_journey_with_matching_local_media_reaches_wait_brain_and_replays_idempotently(
    tmp_path, monkeypatch,
):
    _w2_require_windows_media()
    from ai_commerce.media import generation as mg
    from ai_commerce.production_runtime import attended_worker, receipt as runtime_receipt
    from ai_commerce.production_runtime.contracts import parse_contract

    case = _make_r1_journey_case(tmp_path, monkeypatch)
    media_inputs = _make_r1_local_media_inputs(
        tmp_path,
        journey_id=case["journey_id"],
        source_sha=case["source_sha"],
        pulse_grant=case["pulse_grant"],
    )
    a04_calls, receive_calls, render_calls = [], [], []
    real_a04 = mg.accept_creative_production_package
    real_receive = attended_worker.receive_a04_pulse_handoff
    real_render = attended_worker.service.run

    def spy_a04(**kwargs):
        a04_calls.append(kwargs["package_id"])
        return real_a04(**kwargs)

    def spy_receive(**kwargs):
        receive_calls.append(kwargs["packet_path"])
        return real_receive(**kwargs)

    def spy_render(*args, **kwargs):
        render_calls.append(args[1])
        return real_render(*args, **kwargs)

    monkeypatch.setattr(mg, "accept_creative_production_package", spy_a04)
    monkeypatch.setattr(attended_worker, "receive_a04_pulse_handoff", spy_receive)
    monkeypatch.setattr(attended_worker.service, "run", spy_render)

    full_kwargs = {**case["kwargs"], **media_inputs}
    first = attended_worker.run_local_production_journey(**full_kwargs)
    assert first["stage"] == "WAIT_BRAIN"
    assert first["status"] == "WAIT_BRAIN"
    assert first["reason"] == "WAIT_BRAIN"
    assert first["wait_brain"] is True
    assert first["media_execution"] == "LOCAL_OFFLINE_RENDERED"
    assert first["pulse_status"] == "WAIT_BRAIN"
    assert first["brain_decision"] is None
    assert first["a10_selection_mode"] == "OFFLINE_DETERMINISTIC"

    # Full lineage A10 -> A03 -> A04 -> PULSE.
    brief_sha = first["a03_brief_digest"]
    assert brief_sha == first["a10_result"]["brief_sha256"]
    assert first["a03_cycle_result"].job.seed.source_brief_digest == brief_sha
    assert first["a03_production_result"].package.source_brief_digest == brief_sha
    assert first["a04_receipt"].source_brief_digest == brief_sha

    rec = first["pulse_receipt"]
    assert first["pulse_dispatch"].status == "SUCCESS"
    assert rec["schema_version"] == "A04PulseReceiverReceipt.v1"
    assert rec["state"] == "WAIT_BRAIN"
    assert rec["human_attended"] is False
    assert rec["brain_decision"] is None
    assert rec["journal_sequence"] == 4
    assert rec["source_sha"] == case["source_sha"]
    assert rec["journey_id"] == case["journey_id"]
    assert rec["a04_receipt_id"] == first["a04_receipt"].receipt_id
    assert rec["a04_receipt_digest"] == first["a04_receipt"].digest
    assert rec["q4_qa_ref"].startswith("q4:")
    assert rec["provider_network_calls"] == rec["paid_generation_calls"] == rec["publish_calls"] == 0
    assert first["pulse_key"] == first["pulse_dispatch"].completed.spec.idempotency_key

    receipt_file = Path(first["pulse_receipt_ref"])
    evidence_file = receipt_file.parent / "autonomous-offline-evidence.json"
    receipt_bytes = receipt_file.read_bytes()
    evidence_bytes = evidence_file.read_bytes()
    parsed_receipt = parse_contract("ProductJourneyReceipt", receipt_bytes).to_dict()
    parsed_evidence = runtime_receipt.parse_autonomous_evidence_packet(evidence_bytes)
    assert parsed_receipt["state"] == "WAIT_BRAIN" and parsed_receipt["brain_decision"] is None
    assert parsed_receipt["effect"]["status"] == "NONE"
    assert parsed_receipt["network_calls_performed"] is False
    assert parsed_receipt["external_effects_performed"] is False
    assert parsed_evidence["human_attended"] is False
    assert parsed_evidence["q4_technical_qa"]["status"] == "TECHNICAL_QA_PASSED"
    assert parsed_evidence["q4_technical_qa"]["ffprobe_full_decode"] is True

    assert len(a04_calls) == 1 and len(receive_calls) == 1 and len(render_calls) == 1
    model_calls_first = len(case["cli"].packets)
    assert model_calls_first > 0

    db = sqlite3.connect(case["state_dir"] / "production.sqlite")
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 3
        assert db.execute(
            "SELECT COUNT(*) FROM journal WHERE kind='ProductionStageReceipt.v1'"
        ).fetchone()[0] == 3
    finally:
        db.close()

    # Repeat the exact same journey: zero extra model calls, renders, or receipts; unchanged evidence.
    second = attended_worker.run_local_production_journey(**full_kwargs)
    assert second == first
    assert len(case["cli"].packets) == model_calls_first
    assert len(a04_calls) == 1 and len(receive_calls) == 1 and len(render_calls) == 1
    assert receipt_file.read_bytes() == receipt_bytes
    assert evidence_file.read_bytes() == evidence_bytes
    db = sqlite3.connect(case["state_dir"] / "production.sqlite")
    try:
        assert db.execute(
            "SELECT COUNT(*) FROM journal WHERE kind='ProductionStageReceipt.v1'"
        ).fetchone()[0] == 3
    finally:
        db.close()

    # Existing W3a evidence request works directly over the resulting WAIT_BRAIN outbox key.
    pulse_owner = ProductionPipelineOrchestrator(
        state_dir=case["state_dir"],
        source_sha=case["source_sha"],
        local_authorization=case["pulse_grant"],
    )
    req_raw = pulse_owner.build_pulse_brain_evidence_request(first["pulse_key"])
    req_data = runtime_receipt.parse_brain_review_evidence_request(req_raw)
    assert req_data["state"] == "WAIT_BRAIN"
    assert req_data["receipt_sha256"] == rec["receipt_sha256"]
    assert req_data["local_artifact"]["artifact_sha256"] == rec["artifact_sha256"]


def test_r1_negative_pre_effect_grant_route_source_journey_cycle_mode_and_incomplete_pulse(tmp_path, monkeypatch):
    from ai_commerce.creative import v2 as creative_v2
    from ai_commerce.media import generation as mg
    from ai_commerce.opportunity.bridge import cli as a10_cli
    from ai_commerce.production_runtime import attended_worker

    case = _make_r1_journey_case(tmp_path, monkeypatch)
    media = _make_r1_local_media_inputs(
        tmp_path,
        journey_id=case["journey_id"],
        source_sha=case["source_sha"],
        pulse_grant=case["pulse_grant"],
    )

    def fail_if_called(*args, **kwargs):
        raise AssertionError("Producer or downstream consumer must not be called on pre-effect error")

    monkeypatch.setattr(a10_cli, "run_automation", fail_if_called)
    monkeypatch.setattr(creative_v2, "run_creative_cycle", fail_if_called)
    monkeypatch.setattr(creative_v2, "run_creative_production", fail_if_called)
    monkeypatch.setattr(mg, "accept_creative_production_package", fail_if_called)
    monkeypatch.setattr(attended_worker, "receive_a04_pulse_handoff", fail_if_called)

    base = case["kwargs"]
    bad_cases = [
        ("missing-a10-grant", {"a10_grant": None}, "LOCAL_AUTHORIZATION_REQUIRED"),
        ("wrong-a03-grant-type", {"a03_grant": {"route_id": "a03-to-a04"}}, "LOCAL_AUTHORIZATION_REQUIRED"),
        ("wrong-a10-route", {"a10_grant": replace(base["a10_grant"], route_id="a03-to-a04")}, "LOCAL_ROUTE_MISMATCH"),
        ("wrong-a03-route", {"a03_grant": replace(base["a03_grant"], route_id="a10-m05-to-a03")}, "LOCAL_ROUTE_MISMATCH"),
        ("wrong-pulse-route", {**media, "pulse_grant": replace(case["pulse_grant"], route_id="a03-to-a04")}, "LOCAL_ROUTE_MISMATCH"),
        ("source-sha-mismatch-a03", {"a03_grant": replace(base["a03_grant"], source_sha="0" * 40)}, "SOURCE_SHA_MISMATCH"),
        ("source-sha-mismatch-manifest", {"manifest": {**base["manifest"], "source_sha": "0" * 40}}, "SOURCE_SHA_MISMATCH"),
        ("journey-mismatch", {"a03_grant": replace(base["a03_grant"], journey_id="journey:" + "9" * 32)}, "JOURNEY_ID_MISMATCH"),
        ("cycle-mismatch", {"a03_grant": replace(base["a03_grant"], cycle_id="cycle:wrong")}, "CYCLE_ID_MISMATCH"),
        ("a10-job-id-mismatch", {"a10_grant": replace(base["a10_grant"], job_id="other-a10-job")}, "A10_JOB_ID_MISMATCH"),
        ("pulse-job-id-mismatch", {**media, "pulse_grant": replace(case["pulse_grant"], job_id="job:wrong")}, "JOB_ID_MISMATCH"),
        ("pulse-journey-mismatch", {**media, "pulse_grant": replace(case["pulse_grant"], journey_id="journey:" + "8" * 32)}, "JOURNEY_ID_MISMATCH"),
        ("pulse-cycle-mismatch", {**media, "pulse_grant": replace(case["pulse_grant"], cycle_id="cycle:wrong")}, "CYCLE_ID_MISMATCH"),
        ("mode-plan", {"mode": "plan"}, "INVALID_A10_MODE"),
        ("mode-manual", {"mode": "manual"}, "INVALID_A10_MODE"),
        ("manifest-manual", {"manifest": {**base["manifest"], "decision_mode": "manual"}}, "MANUAL_MODE_NOT_ALLOWED"),
        ("incomplete-pulse-grant-only", {"pulse_grant": case["pulse_grant"]}, "INCOMPLETE_PULSE_INPUTS"),
        ("incomplete-media-without-grant", {**media, "pulse_grant": None}, "INCOMPLETE_PULSE_INPUTS"),
        ("incomplete-empty-assets", {**media, "assets": ()}, "INCOMPLETE_PULSE_INPUTS"),
        ("shared-a10-and-prod-state", {"a10_state_dir": base["state_dir"]}, "SEPARATE_STATE_DIRS_REQUIRED"),
    ]
    for label, overrides, code in bad_cases:
        with pytest.raises(attended_worker.WorkerHold, match=f"^{code}$"):
            attended_worker.run_local_production_journey(**{**base, **overrides})
        assert not case["state_dir"].exists(), label
        assert not case["a10_state_dir"].exists(), label


def test_r1_negative_a10_no_suitable_missing_capability_and_reserved_unknown_never_call_a03(tmp_path, monkeypatch):
    from ai_commerce.creative import v2 as creative_v2
    from ai_commerce.media import generation as mg
    from ai_commerce.opportunity import ai_provider_profile, run_automation
    from ai_commerce.production_runtime import attended_worker

    def deny(*args, **kwargs):
        raise AssertionError("Downstream A03/A04/PULSE must not be called when A10 does not produce a brief")

    monkeypatch.setattr(creative_v2, "run_creative_cycle", deny)
    monkeypatch.setattr(creative_v2, "run_creative_production", deny)
    monkeypatch.setattr(mg, "accept_creative_production_package", deny)
    monkeypatch.setattr(attended_worker, "receive_a04_pulse_handoff", deny)

    # 1) No suitable opportunity (absent topic -> COMPLETE / NO_SUITABLE_OPPORTUNITY).
    no_opp = _make_r1_journey_case(tmp_path / "no-opp", monkeypatch)
    no_opp["kwargs"]["manifest"]["topic"] = "SYNTHETIC absent topic"
    res_no_opp = attended_worker.run_local_production_journey(**no_opp["kwargs"])
    assert res_no_opp["stage"] == "A10"
    assert res_no_opp["status"] == "NO_SUITABLE_OPPORTUNITY"
    assert res_no_opp["reason"] == "NO_SUITABLE_OPPORTUNITY"
    assert res_no_opp["a10_result"]["status"] == "COMPLETE"
    assert res_no_opp["a10_result"]["reason"] == "NO_SUITABLE_OPPORTUNITY"
    assert res_no_opp["a03_cycle_result"] is None
    assert not no_opp["state_dir"].exists()

    # 2) Execute mode with missing provider/capability -> WAIT / PROVIDER_UNAVAILABLE.
    no_cap = _make_r1_journey_case(
        tmp_path / "no-cap", monkeypatch, mode="execute", provider="codex-cli", ai_assessment=True,
        allowed_effects=["IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF"],
    )
    res_no_cap = attended_worker.run_local_production_journey(**no_cap["kwargs"])
    assert res_no_cap["stage"] == "A10"
    assert res_no_cap["status"] == "WAIT"
    assert res_no_cap["reason"] == "PROVIDER_UNAVAILABLE"
    assert res_no_cap["a03_cycle_result"] is None

    # 3) Reserved A10 invocation without assessment receipt -> UNKNOWN / UNKNOWN_EFFECT, no retry, no A03.
    reserved = _make_r1_journey_case(
        tmp_path / "reserved-unknown", monkeypatch, mode="execute", provider="codex-cli", ai_assessment=True,
        allowed_effects=["IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF"],
    )
    provider = ai_provider_profile("codex-cli")
    capability = {
        "argv": ["codex", "exec", "--model", provider["model"], "--effort", provider["effort"]],
        "model": provider["model"],
        "effort": provider["effort"],
        "structured_json_stdio": True,
        "read_only": True,
        "no_tools": True,
    }

    def timeout_runner(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 60)

    interrupted = run_automation(
        reserved["kwargs"]["manifest"],
        base_dir=reserved["base_dir"],
        source_sha=reserved["source_sha"],
        state_dir=reserved["a10_state_dir"],
        mode="execute",
        permissions=reserved["kwargs"]["permissions"],
        capability=capability,
        runner=timeout_runner,
    )
    assert interrupted["status"] == "WAIT" and interrupted["reason"] == "UNKNOWN_EFFECT"
    # Simulate lost assessment receipt while invocation.json reservation persists on disk.
    (reserved["a10_state_dir"] / reserved["a10_job_id"] / "assessment.json").unlink()
    assert (reserved["a10_state_dir"] / reserved["a10_job_id"] / "invocation.json").is_file()

    res_unknown = attended_worker.run_local_production_journey(
        **{**reserved["kwargs"], "capability": capability},
    )
    assert res_unknown["stage"] == "A10"
    assert res_unknown["status"] == "UNKNOWN"
    assert res_unknown["reason"] == "UNKNOWN_EFFECT"
    assert res_unknown["a10_result"]["assessment"]["status"] == "UNKNOWN_EFFECT"
    assert res_unknown["a03_cycle_result"] is None


def test_r1_negative_a03_hold_test_only_mock_and_interrupted_production_never_call_a04_or_pulse(
    tmp_path, monkeypatch,
):
    from ai_commerce.creative import InvocationAuthorization, LiveCreativeReasoner, v2 as creative_v2
    from ai_commerce.creative.sidecars import CreativeSidecarStore
    from ai_commerce.media import generation as mg
    from ai_commerce.production_runtime import attended_worker

    def deny_downstream(*args, **kwargs):
        raise AssertionError("A04 and PULSE must not run when A03 does not reach CREATIVE_COMPLETE")

    monkeypatch.setattr(mg, "accept_creative_production_package", deny_downstream)
    monkeypatch.setattr(attended_worker, "receive_a04_pulse_handoff", deny_downstream)
    monkeypatch.setattr(attended_worker.service, "run", deny_downstream)

    # 1) Unauthorized A03 runner grant -> real run_creative_cycle returns HOLD / UNAUTHORIZED.
    unauth = _make_r1_journey_case(tmp_path / "a03-hold", monkeypatch)
    res_hold = attended_worker.run_local_production_journey(
        **{**unauth["kwargs"], "a03_authorization": InvocationAuthorization(False, False, None)},
    )
    assert res_hold["stage"] == "A03_CYCLE"
    assert res_hold["status"] == "HOLD"
    assert res_hold["reason"] == "UNAUTHORIZED"
    assert res_hold["a03_production_result"] is None and res_hold["a04_receipt"] is None

    # 2) Mock adapter under PRODUCTION purpose -> real run_creative_cycle holds ADAPTER_MODE_MISMATCH.
    mock_case = _make_r1_journey_case(tmp_path / "a03-mock-adapter", monkeypatch)
    mock_reasoner = LiveCreativeReasoner(mock_case["cli"].config, mock_case["helpers"].CycleFakeClient())
    res_mock_hold = attended_worker.run_local_production_journey(
        **{**mock_case["kwargs"], "reasoner": mock_reasoner},
    )
    assert res_mock_hold["stage"] == "A03_CYCLE"
    assert res_mock_hold["status"] == "HOLD"
    assert res_mock_hold["reason"] == "ADAPTER_MODE_MISMATCH"
    assert res_mock_hold["a03_production_result"] is None and res_mock_hold["a04_receipt"] is None

    # 3) Explicit TEST_ONLY_MOCK cycle result is rejected by driver even if returned.
    mock_status_case = _make_r1_journey_case(tmp_path / "a03-test-only-mock", monkeypatch)
    real_run_cycle = creative_v2.run_creative_cycle
    with monkeypatch.context() as mp:
        def return_mock_cycle(job, store, reasoner=None, *, authorization=None):
            mock_job = creative_v2.A03CreativeCycleJob.create(
                job.seed.request.brief,
                journey_id=job.seed.journey_id,
                cycle_id=job.seed.cycle_id,
                job_id=job.seed.job_id,
                attempt=job.seed.attempt,
                correlation_id=job.seed.correlation_id,
                provenance=job.seed.provenance,
                configuration=job.seed.configuration,
                purpose="TEST_ONLY_MOCK",
            )
            return real_run_cycle(
                mock_job,
                store,
                LiveCreativeReasoner(job.seed.configuration, mock_status_case["helpers"].CycleFakeClient()),
                authorization=authorization,
            )

        mp.setattr(creative_v2, "run_creative_cycle", return_mock_cycle)
        res_mock = attended_worker.run_local_production_journey(**mock_status_case["kwargs"])
    assert res_mock["stage"] == "A03_CYCLE"
    assert res_mock["status"] == "TEST_ONLY_MOCK"
    assert res_mock["a03_production_result"] is None and res_mock["a04_receipt"] is None

    # 4) Interrupted A03 production claim recovers on restart to HOLD / UNRESOLVED_PRODUCTION_STEP
    #    without re-invoking model or calling A04/PULSE.
    interrupted = _make_r1_journey_case(tmp_path / "a03-prod-crash", monkeypatch)
    real_claim = CreativeSidecarStore.claim_production_job
    claimed_once = []

    def crash_after_claim(self, job, grant):
        fresh = real_claim(self, job, grant)
        claimed_once.append(fresh)
        raise LocalCrash()

    with monkeypatch.context() as mp:
        mp.setattr(CreativeSidecarStore, "claim_production_job", crash_after_claim)
        with pytest.raises(LocalCrash):
            attended_worker.run_local_production_journey(**interrupted["kwargs"])
    assert claimed_once == [True]
    calls_before_resume = len(interrupted["cli"].packets)
    res_interrupted = attended_worker.run_local_production_journey(**interrupted["kwargs"])
    assert res_interrupted["stage"] == "A03_PRODUCTION"
    assert res_interrupted["status"] == "HOLD"
    assert res_interrupted["reason"] == "UNRESOLVED_PRODUCTION_STEP"
    assert res_interrupted["a04_receipt"] is None and res_interrupted["pulse_receipt"] is None
    assert len(interrupted["cli"].packets) == calls_before_resume


def test_r1_negative_a04_non_success_and_mismatched_media_never_render(tmp_path, monkeypatch):
    from ai_commerce.media import generation as mg
    from ai_commerce.production_runtime import attended_worker

    # 1) A04 non-success / ambiguous receiver -> UNKNOWN at A03_TO_A04, never calls PULSE or renders.
    a04_fail_case = _make_r1_journey_case(tmp_path / "a04-unknown", monkeypatch)
    media_ok = _make_r1_local_media_inputs(
        tmp_path / "a04-unknown",
        journey_id=a04_fail_case["journey_id"],
        source_sha=a04_fail_case["source_sha"],
        pulse_grant=a04_fail_case["pulse_grant"],
    )
    a04_attempts = []

    def fail_a04(**kwargs):
        a04_attempts.append(kwargs["package_id"])
        raise RuntimeError("synthetic A04 receiver ambiguity")

    def deny_pulse(*args, **kwargs):
        raise AssertionError("PULSE/render must not run when A04 fails or is ambiguous")

    with monkeypatch.context() as mp:
        mp.setattr(mg, "accept_creative_production_package", fail_a04)
        mp.setattr(attended_worker, "receive_a04_pulse_handoff", deny_pulse)
        mp.setattr(attended_worker.service, "run", deny_pulse)
        first_unknown = attended_worker.run_local_production_journey(
            **{**a04_fail_case["kwargs"], **media_ok},
        )
        assert first_unknown["stage"] == "A03_TO_A04"
        assert first_unknown["status"] == "UNKNOWN"
        assert first_unknown["reason"] == "RECEIVER_UNRESOLVED"
        assert first_unknown["pulse_dispatch"] is None and first_unknown["pulse_receipt"] is None
        assert len(a04_attempts) == 1
        # Replay preserves UNKNOWN without re-invoking A04 or PULSE.
        second_unknown = attended_worker.run_local_production_journey(
            **{**a04_fail_case["kwargs"], **media_ok},
        )
        assert second_unknown["stage"] == "A03_TO_A04"
        assert second_unknown["status"] == "UNKNOWN"
        assert len(a04_attempts) == 1

    # 2) Mismatched local media directive, asset hash, or expired rights -> fails closed with zero render.
    media_case = _make_r1_journey_case(tmp_path / "bad-media", monkeypatch)
    # Run once without media to confirm real A10->A03->A04 state is present.
    prepared = attended_worker.run_local_production_journey(**media_case["kwargs"])
    assert prepared["stage"] == "A04_PREPARED" and prepared["status"] == "SOURCE_HANDOFF_VERIFIED"

    monkeypatch.setattr(attended_worker, "receive_a04_pulse_handoff", deny_pulse)
    monkeypatch.setattr(attended_worker.service, "run", deny_pulse)

    for label, media_overrides in (
        ("expired-rights", {"expires_at": 1}),
        ("tampered-asset-hash", {"tamper_asset_hash": True}),
        ("mismatched-directive-journey", {"directive_journey_id": "journey:" + "7" * 32}),
    ):
        bad_media = _make_r1_local_media_inputs(
            tmp_path / f"bad-media-{label}",
            journey_id=media_case["journey_id"],
            source_sha=media_case["source_sha"],
            pulse_grant=media_case["pulse_grant"],
            **media_overrides,
        )
        with pytest.raises(OrchestrationError):
            attended_worker.run_local_production_journey(**{**media_case["kwargs"], **bad_media})
        assert not (media_case["state_dir"] / "pulse-runtime").exists(), label
        assert not (media_case["state_dir"] / "pulse-exports").exists(), label


def _r2_mint_verified_observation(monkeypatch, *, req_data: dict, decision: str, rationale: str,
                                  reservation_id: str | None = None, chat_url: str | None = None,
                                  tgt_id: str | None = None, turn_ref: str | None = None):
    """Run real LocalChromeDoorbellAdapter.project_decision_ui on a deterministic fake DOM to obtain a real observation."""
    import hashlib
    from contextlib import contextmanager
    from types import SimpleNamespace
    from ai_commerce.remote import cdp_doorbell as doorbell
    from ai_commerce.remote.conversation_binding import ResolvedBinding

    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    monkeypatch.setattr(doorbell, "_PROJECT_POLL_SECONDS", 0)
    monkeypatch.setattr(doorbell, "_PROJECT_USER_OBSERVE_SECONDS", 0.05)

    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    binding = ResolvedBinding(
        route_id="decision-project",
        generation=1,
        chat_url=selection.project_url,
        cdp_endpoint="http://127.0.0.1:9444",
    )
    res_id = reservation_id or ("7" * 64)
    target_chat = chat_url or f"https://chatgpt.com/g/{selection.project_id}/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    message = "[AI COMMERCE PROJECT DECISION WAKE]\n{\"r2\":true}\nReview."
    payload_sha = hashlib.sha256(message.encode("ascii")).hexdigest()
    reply_json = json.dumps({
        "request_sha256": req_data["request_sha256"],
        "reservation_id": res_id,
        "decision": decision,
        "rationale": rationale,
    })
    ctx_id, tgt_id, clock = "a" * 32, (tgt_id or ("b" * 32)), 4242.0
    observed_turn_ref = turn_ref or "user-turn-r2"
    doc_id = hashlib.sha256(f"{ctx_id}:{tgt_id}:{float(clock).hex()}".encode("ascii")).hexdigest()

    class _Session:
        def send(self, method, params=None):
            return {"targetInfo": {"type": "page", "targetId": tgt_id, "browserContextId": ctx_id, "url": target_chat}}

        def detach(self):
            pass

    class _Page:
        url = target_chat

        def evaluate(self, script, args=None):
            if script == doorbell._DOCUMENT_CLOCK:
                return clock
            if script == doorbell._EXISTING_USER_TURN:
                return observed_turn_ref
            if script == doorbell._PROJECT_COMPETING_TURN:
                return False
            if script == doorbell._PROJECT_ASSISTANT_DECISION:
                return {"status": "COMPLETE", "text": reply_json}
            raise AssertionError(script[:60])

    page = _Page()
    ctx = SimpleNamespace(pages=[page], new_cdp_session=lambda _p: _Session())
    browser = SimpleNamespace(contexts=[ctx], is_connected=lambda: True)

    class _Inv:
        @contextmanager
        def _browser(self, endpoint):
            yield browser

    adapter = doorbell.LocalChromeDoorbellAdapter(allow_submit=True, send_only=True, inventory=_Inv())
    observed = adapter.project_decision_ui(
        binding=binding,
        selection=selection,
        message=message,
        revalidate=lambda: None,
        observe=True,
        document=doc_id,
        reserved_payload_sha256=payload_sha,
        pulse_return=(req_data["request_sha256"], res_id),
    )
    assert observed.assistant_decision is not None and observed.assistant_decision.verified_by_doorbell is True
    return observed.assistant_decision


def test_r2_local_discovery_absent_wrong_grant_and_independent_journey_isolation(tmp_path, monkeypatch):
    _w2_require_windows_media()
    from ai_commerce.production_runtime import attended_worker

    # Absent state_dir / production.sqlite returns idle without creating DB or folder.
    missing_dir = tmp_path / "absent-state-dir"
    assert ProductionPipelineOrchestrator.discover_committed_pulse_wait_brain(
        state_dir=missing_dir,
        authorization_ref="grant:r2-enrolled",
    ) == ()
    assert not missing_dir.exists()

    # Create genuine R1 WAIT_BRAIN journey.
    case = _make_r1_journey_case(tmp_path / "j1", monkeypatch)
    media = _make_r1_local_media_inputs(
        tmp_path / "j1",
        journey_id=case["journey_id"],
        source_sha=case["source_sha"],
        pulse_grant=case["pulse_grant"],
    )
    wait = attended_worker.run_local_production_journey(**{**case["kwargs"], **media})
    assert wait["stage"] == "WAIT_BRAIN"

    # Legacy / different authorization_ref is NOT enrolled.
    assert ProductionPipelineOrchestrator.discover_committed_pulse_wait_brain(
        state_dir=case["state_dir"],
        authorization_ref="grant:wrong-unmatched-ref",
    ) == ()

    # Exact enrolled authorization_ref discovers the committed W2 WAIT_BRAIN read-only.
    found = ProductionPipelineOrchestrator.discover_committed_pulse_wait_brain(
        state_dir=case["state_dir"],
        authorization_ref=case["pulse_grant"].authorization_ref,
    )
    assert len(found) == 1
    cand = found[0]
    assert cand.pulse_key == wait["pulse_key"]
    assert cand.journey_id == case["journey_id"]
    assert cand.decision_state.status == "NO_DECISION"
    assert "Offline local visual render" in cand.directive_freeform

    # Insert an unresolved/corrupt sibling row in outbox; genuine eligible journey is still discovered.
    with sqlite3.connect(case["state_dir"] / "production.sqlite") as db:
        db.execute(
            "INSERT INTO outbox(key,slot,completed,state,witness,dispatched) VALUES (?,?,?,'SUCCESS','{}','{}')",
            ("0" * 64, "corrupt-slot", '{"not":"valid"}'),
        )
    # Count real snapshot verification calls, not a simulated successful read.
    snapshot_reads = []
    original_snapshot = attended_worker.load_a04_pulse_wait_brain_snapshot
    def observed_snapshot(**kwargs):
        snapshot_reads.append(kwargs["private_dir"])
        return original_snapshot(**kwargs)
    decoded_corrupt = []
    original_from_dict = ProductionStageCompleted.from_dict
    def observed_from_dict(body):
        if body == {"not": "valid"}:
            decoded_corrupt.append(True)
        return original_from_dict(body)
    with monkeypatch.context() as mp:
        mp.setattr(attended_worker, "load_a04_pulse_wait_brain_snapshot", observed_snapshot)
        mp.setattr(ProductionStageCompleted, "from_dict", staticmethod(observed_from_dict))
        found_after = ProductionPipelineOrchestrator.discover_committed_pulse_wait_brain(
            state_dir=case["state_dir"],
            authorization_ref=case["pulse_grant"].authorization_ref,
        )
        assert len(found_after) == 1 and found_after[0].pulse_key == wait["pulse_key"]
        assert len(snapshot_reads) == 1 and decoded_corrupt == [True]

        snapshot_reads.clear()
        decoded_corrupt.clear()
        opened = ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
            state_dir=case["state_dir"],
            authorization_ref=case["pulse_grant"].authorization_ref,
            pulse_key=wait["pulse_key"],
            request_sha256=cand.request_sha256,
        )
        assert opened is not None and opened[1] == cand
        assert len(snapshot_reads) == 1 and decoded_corrupt == []

        snapshot_reads.clear()
        assert ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
            state_dir=case["state_dir"],
            authorization_ref=case["pulse_grant"].authorization_ref,
            pulse_key="missing",
        ) is None
        assert snapshot_reads == [] and decoded_corrupt == []
        # Each distinct public read revalidates; there is no persistent cache.
        assert opened[0].inspect_pulse_brain_decision(wait["pulse_key"]).status == "NO_DECISION"
        assert len(snapshot_reads) == 1

        # No cross-operation snapshot reuse: changing durable receipt bytes
        # after the successful read must invalidate the next exact-key open.
        receipt_path = Path(wait["pulse_receipt_ref"])
        original_receipt = receipt_path.read_bytes()
        try:
            receipt_path.write_bytes(original_receipt + b" ")
            assert ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
                state_dir=case["state_dir"],
                authorization_ref=case["pulse_grant"].authorization_ref,
                pulse_key=wait["pulse_key"],
            ) is None
            assert len(snapshot_reads) == 2
        finally:
            receipt_path.write_bytes(original_receipt)


@pytest.mark.parametrize("verdict", ["APPROVE_DIRECTIVE", "HOLD", "STOP", "REVISE"])
def test_r2_w3a_wakehub_correlated_four_verdicts_and_r1_reentry(tmp_path, monkeypatch, verdict):
    _w2_require_windows_media()
    import time
    from ai_commerce.creative.live import InvocationAuthorization
    from ai_commerce.media import generation as mg
    from ai_commerce.production_orchestration.contracts import LocalBrainDecisionInput
    from ai_commerce.production_runtime import attended_worker
    from ai_commerce.production_runtime.contracts import parse_contract
    from ai_commerce.remote.cdp_doorbell import ProjectAssistantObservation

    case = _make_r1_journey_case(tmp_path / verdict.lower(), monkeypatch)
    media = _make_r1_local_media_inputs(
        tmp_path / verdict.lower(),
        journey_id=case["journey_id"],
        source_sha=case["source_sha"],
        pulse_grant=case["pulse_grant"],
    )
    full_kwargs = {**case["kwargs"], **media}
    wait = attended_worker.run_local_production_journey(**full_kwargs)
    assert wait["stage"] == "WAIT_BRAIN"
    pulse_key = wait["pulse_key"]
    model_calls_initial = len(case["cli"].packets)

    orig_receipt_path = Path(wait["pulse_receipt_ref"])
    orig_receipt_bytes = orig_receipt_path.read_bytes()
    orig_evidence_path = orig_receipt_path.parent / "autonomous-offline-evidence.json"
    orig_evidence_bytes = orig_evidence_path.read_bytes()

    opened = ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
        state_dir=case["state_dir"],
        authorization_ref=case["pulse_grant"].authorization_ref,
        pulse_key=pulse_key,
    )
    assert opened is not None
    owner, cand = opened
    now_at = int(time.time())

    # 1) Arbitrary caller-fabricated observation without doorbell sentinel MUST fail closed.
    fake_obs = ProjectAssistantObservation(
        request_sha256=cand.request_sha256,
        reservation_id="7" * 64,
        decision="APPROVE_DIRECTIVE",
        rationale="Forged caller rationale.",
        assistant_bytes=b'{"forged":true}',
        assistant_sha256=bytes_digest(b'{"forged":true}'),
        document="d" * 64,
        chat_url=None,
        turn_ref="turn-forged",
    )
    assert fake_obs.verified_by_doorbell is False
    with pytest.raises(OrchestrationError, match="WAKEHUB_CORRELATED_OBSERVATION_REQUIRED"):
        ProductionPipelineOrchestrator.build_wakehub_correlated_brain_decision(
            cand.request_data, observation=fake_obs,
        )

    # 2) Real verified doorbell observation constructs canonical BrainDecision.v1 with UNKNOWN provenance.
    rationale = f"R2 verified verdict {verdict}: tighten visual pacing and check directive constraints."
    obs = _r2_mint_verified_observation(monkeypatch, req_data=cand.request_data, decision=verdict, rationale=rationale)
    decision_bytes, decision_input = ProductionPipelineOrchestrator.build_wakehub_correlated_brain_decision(
        cand.request_data, observation=obs,
    )
    parsed_dec = parse_contract("BrainDecision", decision_bytes).to_dict()
    assert parsed_dec["provenance"]["actor"] == "CHATGPT_BRAIN"
    assert parsed_dec["provenance"]["evidence_type"] == "UNKNOWN"
    assert parsed_dec["decision"] == verdict

    # Forged LocalBrainDecisionInput passing fake_obs directly to accept_pulse_brain_decision fails closed.
    forged_input = LocalBrainDecisionInput(
        decision_bytes=decision_bytes,
        origin_ref="wakehub-correlated:" + "7" * 64,
        origin_kind="WAKEHUB_CORRELATED_LOCAL",
        chat_ref=decision_input.chat_ref,
        evidence_request_sha256=cand.request_sha256,
        observation=fake_obs,
    )
    forged_res = owner.accept_pulse_brain_decision(
        pulse_key, decision_input=forged_input, evidence_request=cand.request_raw, at=now_at,
    )
    assert forged_res.status == "HOLD" and forged_res.reason == "WAKEHUB_CORRELATED_OBSERVATION_REQUIRED"

    # Commit the real verified decision.
    committed = owner.accept_pulse_brain_decision(
        pulse_key, decision_input=decision_input, evidence_request=cand.request_raw, at=now_at,
    )
    assert committed.decision_committed is True
    assert committed.origin_kind == "WAKEHUB_CORRELATED_LOCAL"
    assert committed.decision == verdict
    assert committed.rationale == rationale
    assert committed.identity_authenticated is False and committed.live_cdp_proven is False
    assert committed.publish_authorized is False and committed.spend_authorized is False
    assert committed.rights_granted is False and committed.provider_grant is False
    assert committed.human_attended_required is False

    expected_status = {
        "APPROVE_DIRECTIVE": "BRAIN_ACCEPTED",
        "REVISE": "BRAIN_REVISION_REQUESTED",
        "HOLD": "BRAIN_HELD",
        "STOP": "BRAIN_STOPPED",
    }[verdict]
    expected_state = {
        "APPROVE_DIRECTIVE": "READY_FOR_HUMAN_RELEASE",
        "REVISE": "HOLD",
        "HOLD": "HOLD",
        "STOP": "STOPPED",
    }[verdict]
    assert committed.status == expected_status
    assert committed.state == expected_state
    assert committed.accepted is (verdict == "APPROVE_DIRECTIVE")

    # Original W2 bytes remain completely intact.
    assert orig_receipt_path.read_bytes() == orig_receipt_bytes
    assert orig_evidence_path.read_bytes() == orig_evidence_bytes

    # Persisted post-decision ProductJourneyReceipt.v1 matches exact state and decision pin.
    persisted_receipt = parse_contract("ProductJourneyReceipt", Path(committed.accepted_receipt_ref).read_bytes()).to_dict()
    assert persisted_receipt["state"] == expected_state
    assert persisted_receipt["brain_decision"] == {
        "ref": parsed_dec["decision_id"],
        "sha256": parsed_dec["decision_sha256"],
    }

    # Identical committed readback & idempotent replay.
    expected_corr = {
        "document": obs.document,
        "turn_ref": obs.turn_ref,
        "chat_url": obs.chat_url,
        "assistant_sha256": obs.assistant_sha256,
    }
    assert committed.local_correlation == expected_corr
    inspected = owner.inspect_pulse_brain_decision(pulse_key)
    assert inspected.status == expected_status and inspected.state == expected_state
    assert inspected.journal_seq == committed.journal_seq and inspected.decision == verdict
    assert inspected.local_correlation == expected_corr
    # A reserved/accepted row is not fresh work. Discovery may exclude it
    # without a media read, but an explicit historical read must still verify.
    if verdict == "HOLD":
        snapshot_reads = []
        original_snapshot = attended_worker.load_a04_pulse_wait_brain_snapshot
        def observed_snapshot(**kwargs):
            snapshot_reads.append(kwargs["private_dir"])
            return original_snapshot(**kwargs)
        with monkeypatch.context() as mp:
            mp.setattr(attended_worker, "load_a04_pulse_wait_brain_snapshot", observed_snapshot)
            assert ProductionPipelineOrchestrator.discover_committed_pulse_wait_brain(
                state_dir=case["state_dir"], authorization_ref=case["pulse_grant"].authorization_ref,
            ) == ()
            assert snapshot_reads == []
            historical = ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
                state_dir=case["state_dir"], authorization_ref=case["pulse_grant"].authorization_ref,
                pulse_key=pulse_key,
            )
            assert historical is not None
            assert historical[1].decision_state.status == expected_status
            assert historical[1].decision_state.journal_seq == committed.journal_seq
            assert len(snapshot_reads) == 1
    replayed = owner.accept_pulse_brain_decision(
        pulse_key, decision_input=decision_input, evidence_request=cand.request_raw, at=now_at,
    )
    assert replayed.status == expected_status and replayed.idempotent_replay is True
    assert replayed.journal_seq == committed.journal_seq
    assert replayed.local_correlation == expected_corr

    # Same request/reservation/verdict/chat from a DIFFERENT document fails replay as conflict.
    obs_other_doc = _r2_mint_verified_observation(
        monkeypatch, req_data=cand.request_data, decision=verdict, rationale=rationale,
        tgt_id="d" * 32,
    )
    assert obs_other_doc.document != obs.document
    _, other_doc_input = ProductionPipelineOrchestrator.build_wakehub_correlated_brain_decision(
        cand.request_data, observation=obs_other_doc,
    )
    other_doc_res = owner.accept_pulse_brain_decision(
        pulse_key, decision_input=other_doc_input, evidence_request=cand.request_raw, at=now_at,
    )
    assert other_doc_res.status == "HOLD" and other_doc_res.reason == "BRAIN_DECISION_CONFLICT"

    # Conflicting decision on the same revision is rejected.
    other_verdict = "HOLD" if verdict != "HOLD" else "STOP"
    obs_conflict = _r2_mint_verified_observation(
        monkeypatch, req_data=cand.request_data, decision=other_verdict, rationale="Conflicting verdict.",
        reservation_id="8" * 64,
    )
    _, conflict_input = ProductionPipelineOrchestrator.build_wakehub_correlated_brain_decision(
        cand.request_data, observation=obs_conflict,
    )
    conflict = owner.accept_pulse_brain_decision(
        pulse_key, decision_input=conflict_input, evidence_request=cand.request_raw, at=now_at,
    )
    assert conflict.status == "HOLD" and conflict.reason == "BRAIN_DECISION_CONFLICT"

    # R1 reentry: deny any fresh render or A04 call!
    render_calls = []
    monkeypatch.setattr(attended_worker.service, "run", lambda *a, **k: render_calls.append(a))
    a04_calls = []
    monkeypatch.setattr(mg, "accept_creative_production_package", lambda **kw: a04_calls.append(kw))

    resumed = attended_worker.run_local_production_journey(**full_kwargs)
    assert render_calls == [] and a04_calls == []
    assert len(case["cli"].packets) == model_calls_initial  # Zero extra model calls on reentry!
    assert resumed["wait_brain"] is False
    assert resumed["brain_decision"].decision_sha256 == committed.decision_sha256

    if verdict == "APPROVE_DIRECTIVE":
        assert resumed["stage"] == "READY_FOR_HUMAN_RELEASE"
        assert resumed["status"] == "READY_FOR_HUMAN_RELEASE"
        assert resumed["brain_decision"].publish_authorized is False
    elif verdict == "HOLD":
        assert resumed["stage"] == "BRAIN_HOLD" and resumed["status"] == "HOLD"
    elif verdict == "STOP":
        assert resumed["stage"] == "BRAIN_STOPPED" and resumed["status"] == "STOPPED"
    else:
        # REVISE without trusted revision_inputs -> explicit REVISION_INPUT_REQUIRED, zero model/render.
        assert resumed["stage"] == "BRAIN_REVISE"
        assert resumed["status"] == "REVISION_INPUT_REQUIRED"
        assert resumed["reason"] == "REVISION_INPUT_REQUIRED"
        assert resumed["pulse_status"] == "HOLD"
        assert resumed["revision_result"] is None
        assert resumed["revision_route"]["parent_package_digest"] == wait["a03_production_result"].package.digest
        assert resumed["revision_route"]["rationale"] == rationale
        assert resumed["revision_route"]["cycle_result_digest"] == wait["a03_cycle_result"].digest

        # REVISE with same attempt (attempt=1) is rejected as REVISION_INPUT_REQUIRED (no auto-replay).
        same_attempt_res = attended_worker.run_local_production_journey(
            **full_kwargs,
            revision_inputs={
                "attempt": 1,
                "correlation_id": "corr:r2-rev-same-attempt",
                "configuration": case["cli"].config,
                "authorization": InvocationAuthorization(True, True, "fixture:r2-rev-grant"),
                "reasoner": case["reasoner"],
            },
        )
        assert same_attempt_res["status"] == "REVISION_INPUT_REQUIRED"
        assert len(case["cli"].packets) == model_calls_initial

        # REVISE with trusted caller supplying distinct revision identity + grant -> routes to A03 revision 2!
        case["r3_sampler"].variant = "r2-rev-02"
        revised = attended_worker.run_local_production_journey(
            **full_kwargs,
            revision_inputs={
                "attempt": 2,
                "correlation_id": "corr:r2-rev-02",
                "configuration": case["cli"].config,
                "authorization": InvocationAuthorization(True, True, "fixture:r2-rev-02-grant"),
                "reasoner": case["reasoner"],
            },
        )
        assert revised["stage"] == "BRAIN_REVISE"
        assert revised["status"] == "REVISION_PRODUCED"
        assert revised["reason"] == "A03_REVISION_PRODUCED"
        assert revised["pulse_status"] == "HOLD"  # Old version remains frozen HOLD!
        rev_pkg = revised["revision_result"].package
        assert rev_pkg is not None
        assert rev_pkg.revision == wait["a03_production_result"].package.revision + 1
        assert rev_pkg.parent is not None
        assert rev_pkg.parent.digest == wait["a03_production_result"].package.digest
        assert render_calls == [] and a04_calls == []  # No A10 rerun, no A04 dispatch, no new media render!

        # Distinct new revision after REVISE (directive_version=2 + distinct directive_sha256) is allowed
        # by journal invariant validation, whereas same-revision duplicate key is rejected as conflict.
        db = sqlite3.connect(case["state_dir"] / "production.sqlite")
        try:
            db.row_factory = sqlite3.Row
            with pytest.raises(OrchestrationError, match="BRAIN_DECISION_CONFLICT"):
                owner._validate_brain_journal_records(
                    db,
                    key="f" * 64,
                    logical_identity="logical:r2-same-rev-conflict",
                    journey_id=cand.journey_id,
                    completed_sha256="e" * 64,
                    directive_version=int(cand.request_data["directive_version"]),
                    directive_sha256=cand.request_data["directive_sha256"],
                )
            reserved_row, accepted_row, other_events, other_decisions = owner._validate_brain_journal_records(
                db,
                key="f" * 64,
                logical_identity="logical:r2-next-rev",
                journey_id=cand.journey_id,
                completed_sha256="e" * 64,
                directive_version=int(cand.request_data["directive_version"]) + 1,
                directive_sha256="9" * 64,
            )
            assert reserved_row is None and accepted_row is None
            assert parsed_dec["decision_id"] in other_decisions
        finally:
            db.close()


def test_r2_f02_manual_row_preservation_and_terminal_lineage(tmp_path, monkeypatch):
    _w2_require_windows_media()
    import time
    from ai_commerce.production_runtime import attended_worker

    now_at = int(time.time())

    # 1) Legacy manual TEST_ONLY row shape is preserved (no decision/rationale/local_correlation),
    #    and terminal manual approval denies any successor version.
    manual_case = _make_r1_journey_case(tmp_path / "f02-manual", monkeypatch)
    manual_media = _make_r1_local_media_inputs(
        tmp_path / "f02-manual",
        journey_id=manual_case["journey_id"],
        source_sha=manual_case["source_sha"],
        pulse_grant=manual_case["pulse_grant"],
    )
    manual_wait = attended_worker.run_local_production_journey(**{**manual_case["kwargs"], **manual_media})
    manual_owner, manual_cand = ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
        state_dir=manual_case["state_dir"],
        authorization_ref=manual_case["pulse_grant"].authorization_ref,
        pulse_key=manual_wait["pulse_key"],
    )
    _, _, manual_input = _w3a_make_test_only_decision_input(manual_cand.request_data)
    manual_acc = manual_owner.accept_pulse_brain_decision(
        manual_wait["pulse_key"], decision_input=manual_input, evidence_request=manual_cand.request_raw, at=now_at,
    )
    assert manual_acc.status == "BRAIN_ACCEPTED" and manual_acc.local_correlation is None
    for kind in ("BrainDecisionIntakeReserved.v1", "BrainDecisionAccepted.v1"):
        row_body = invocation_rows(manual_owner, kind)[0]
        assert "decision" not in row_body and "rationale" not in row_body and "local_correlation" not in row_body
    with sqlite3.connect(manual_case["state_dir"] / "production.sqlite") as db:
        db.row_factory = sqlite3.Row
        with pytest.raises(OrchestrationError, match="BRAIN_DECISION_CONFLICT"):
            manual_owner._validate_brain_journal_records(
                db,
                key="1" * 64,
                logical_identity="logical:f02-after-manual",
                journey_id=manual_cand.journey_id,
                completed_sha256="2" * 64,
                directive_version=2,
                directive_sha256="3" * 64,
            )


def test_r2_f02_reserved_only_revise_denies_successor(tmp_path, monkeypatch):
    _w2_require_windows_media()
    import time
    from ai_commerce.production_runtime import attended_worker

    now_at = int(time.time())

    # 2) Reserved-only REVISE (not committed!) MUST reject any successor version.
    res_only_case = _make_r1_journey_case(tmp_path / "f02-res-only", monkeypatch)
    res_only_media = _make_r1_local_media_inputs(
        tmp_path / "f02-res-only",
        journey_id=res_only_case["journey_id"],
        source_sha=res_only_case["source_sha"],
        pulse_grant=res_only_case["pulse_grant"],
    )
    res_only_wait = attended_worker.run_local_production_journey(**{**res_only_case["kwargs"], **res_only_media})
    res_owner, res_cand = ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
        state_dir=res_only_case["state_dir"],
        authorization_ref=res_only_case["pulse_grant"].authorization_ref,
        pulse_key=res_only_wait["pulse_key"],
    )
    obs_res_only = _r2_mint_verified_observation(
        monkeypatch, req_data=res_cand.request_data, decision="REVISE", rationale="Reserved only.",
    )
    _, dec_in_res_only = ProductionPipelineOrchestrator.build_wakehub_correlated_brain_decision(
        res_cand.request_data, observation=obs_res_only,
    )
    monkeypatch.setattr(
        res_owner,
        "_brain_decision_cut",
        lambda name: (_ for _ in ()).throw(LocalCrash()) if name == "after_reserve" else None,
    )
    with pytest.raises(LocalCrash):
        res_owner.accept_pulse_brain_decision(
            res_only_wait["pulse_key"],
            decision_input=dec_in_res_only,
            evidence_request=res_cand.request_raw,
            at=now_at,
        )
    assert len(invocation_rows(res_owner, "BrainDecisionIntakeReserved.v1")) == 1
    assert not invocation_rows(res_owner, "BrainDecisionAccepted.v1")
    with sqlite3.connect(res_only_case["state_dir"] / "production.sqlite") as db:
        db.row_factory = sqlite3.Row
        with pytest.raises(OrchestrationError, match="BRAIN_DECISION_CONFLICT"):
            res_owner._validate_brain_journal_records(
                db,
                key="4" * 64,
                logical_identity="logical:f02-after-reserved-revise",
                journey_id=res_cand.journey_id,
                completed_sha256="5" * 64,
                directive_version=2,
                directive_sha256="6" * 64,
            )


@pytest.mark.parametrize("term_verdict", ["APPROVE_DIRECTIVE", "HOLD", "STOP"])
def test_r2_f02_terminal_predecessor_denies_successor(tmp_path, monkeypatch, term_verdict):
    _w2_require_windows_media()
    import time
    from ai_commerce.production_runtime import attended_worker

    now_at = int(time.time())

    # 3) Terminal predecessors (APPROVE_DIRECTIVE, HOLD, STOP) deny successor versions.
    t_case = _make_r1_journey_case(tmp_path / f"f02-term-{term_verdict.lower()}", monkeypatch)
    t_media = _make_r1_local_media_inputs(
        tmp_path / f"f02-term-{term_verdict.lower()}",
        journey_id=t_case["journey_id"],
        source_sha=t_case["source_sha"],
        pulse_grant=t_case["pulse_grant"],
    )
    t_wait = attended_worker.run_local_production_journey(**{**t_case["kwargs"], **t_media})
    t_owner, t_cand = ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
        state_dir=t_case["state_dir"],
        authorization_ref=t_case["pulse_grant"].authorization_ref,
        pulse_key=t_wait["pulse_key"],
    )
    t_obs = _r2_mint_verified_observation(
        monkeypatch, req_data=t_cand.request_data, decision=term_verdict, rationale=f"Terminal {term_verdict}.",
    )
    _, t_in = ProductionPipelineOrchestrator.build_wakehub_correlated_brain_decision(
        t_cand.request_data, observation=t_obs,
    )
    assert t_owner.accept_pulse_brain_decision(
        t_wait["pulse_key"], decision_input=t_in, evidence_request=t_cand.request_raw, at=now_at,
    ).decision_committed is True
    with sqlite3.connect(t_case["state_dir"] / "production.sqlite") as db:
        db.row_factory = sqlite3.Row
        with pytest.raises(OrchestrationError, match="BRAIN_DECISION_CONFLICT"):
            t_owner._validate_brain_journal_records(
                db,
                key="7" * 64,
                logical_identity=f"logical:f02-after-{term_verdict.lower()}",
                journey_id=t_cand.journey_id,
                completed_sha256="8" * 64,
                directive_version=2,
                directive_sha256="9" * 64,
            )


def test_r2_f02_revision_custody_lineage(tmp_path, monkeypatch):
    _w2_require_windows_media()
    import time
    from ai_commerce.production_runtime import attended_worker

    now_at = int(time.time())

    # 4) Committed REVISE chain: forward distinct version permitted, same/backwards/same-digest denied,
    #    and older committed REVISE remains readable after a valid terminal successor!
    chain_case = _make_r1_journey_case(tmp_path / "f02-chain", monkeypatch)
    chain_media = _make_r1_local_media_inputs(
        tmp_path / "f02-chain",
        journey_id=chain_case["journey_id"],
        source_sha=chain_case["source_sha"],
        pulse_grant=chain_case["pulse_grant"],
    )
    chain_wait = attended_worker.run_local_production_journey(**{**chain_case["kwargs"], **chain_media})
    v1_key = chain_wait["pulse_key"]
    c_owner, c_cand = ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
        state_dir=chain_case["state_dir"],
        authorization_ref=chain_case["pulse_grant"].authorization_ref,
        pulse_key=v1_key,
    )
    v1_obs = _r2_mint_verified_observation(
        monkeypatch, req_data=c_cand.request_data, decision="REVISE", rationale="Revise v1 to v2.",
    )
    _, v1_in = ProductionPipelineOrchestrator.build_wakehub_correlated_brain_decision(
        c_cand.request_data, observation=v1_obs,
    )
    v1_committed = c_owner.accept_pulse_brain_decision(
        v1_key, decision_input=v1_in, evidence_request=c_cand.request_raw, at=now_at,
    )
    assert v1_committed.status == "BRAIN_REVISION_REQUESTED"
    v1_res_row = invocation_rows(c_owner, "BrainDecisionIntakeReserved.v1")[0]
    v1_acc_row = invocation_rows(c_owner, "BrainDecisionAccepted.v1")[0]

    def _insert_paired_version(db, *, key, logical_identity, directive_version, directive_sha256,
                               decision_val, decision_id, event_id, accepted_state):
        res_body = {k: v for k, v in v1_res_row.items() if k != "record_sha256"}
        res_body.update({
            "completed_sha256": "c" * 64,
            "logical_identity": logical_identity,
            "directive_version": directive_version,
            "directive_sha256": directive_sha256,
            "decision": decision_val,
            "decision_id": decision_id,
            "event_id": event_id,
        })
        res_sha = digest(res_body)
        res_full = {**res_body, "record_sha256": res_sha}
        db.execute(
            "INSERT INTO journal(key,kind,body) VALUES (?,?,?)",
            (key, "BrainDecisionIntakeReserved.v1", canonical_bytes(res_full).decode("utf-8")),
        )
        res_seq = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        acc_body = {k: v for k, v in v1_acc_row.items() if k not in ("record_sha256", "revision_route")}
        acc_body.update({
            "completed_sha256": "c" * 64,
            "logical_identity": logical_identity,
            "directive_version": directive_version,
            "directive_sha256": directive_sha256,
            "reserved_seq": res_seq,
            "reserved_record_sha256": res_sha,
            "decision": decision_val,
            "decision_id": decision_id,
            "event_id": event_id,
            "accepted_state": accepted_state,
            "rationale": f"Chain {decision_val} v{directive_version}.",
        })
        if decision_val == "REVISE":
            acc_body["revision_route"] = dict(v1_acc_row["revision_route"])
        acc_full = {**acc_body, "record_sha256": digest(acc_body)}
        db.execute(
            "INSERT INTO journal(key,kind,body) VALUES (?,?,?)",
            (key, "BrainDecisionAccepted.v1", canonical_bytes(acc_full).decode("utf-8")),
        )

    # Same version or same directive digest after committed REVISE is denied.
    with sqlite3.connect(chain_case["state_dir"] / "production.sqlite") as db:
        db.row_factory = sqlite3.Row
        for bad_ver, bad_hash in (
            (1, "a" * 64),  # same version
            (2, c_cand.directive_sha256),  # same directive digest
        ):
            with pytest.raises(OrchestrationError, match="BRAIN_DECISION_CONFLICT"):
                c_owner._validate_brain_journal_records(
                    db,
                    key="d" * 64,
                    logical_identity="logical:" + "d" * 64,
                    journey_id=c_cand.journey_id,
                    completed_sha256="c" * 64,
                    directive_version=bad_ver,
                    directive_sha256=bad_hash,
                )
        # Valid v2 committed REVISE -> then check backwards version (v1) and same version (v2) denied,
        # forward v3 permitted!
        _insert_paired_version(
            db,
            key="e" * 64,
            logical_identity="logical:" + "e" * 64,
            directive_version=2,
            directive_sha256="2" * 64,
            decision_val="REVISE",
            decision_id="decision:chain-v2",
            event_id="event:brain-revise-v2",
            accepted_state="HOLD",
        )
        for bad_ver, bad_hash in (
            (1, "3" * 64),  # backwards version!
            (2, "3" * 64),  # same version!
            (3, c_cand.directive_sha256),  # reusing v1 digest!
            (3, "2" * 64),  # reusing v2 digest!
        ):
            with pytest.raises(OrchestrationError, match="BRAIN_DECISION_CONFLICT"):
                c_owner._validate_brain_journal_records(
                    db,
                    key="f" * 64,
                    logical_identity="logical:" + "f" * 64,
                    journey_id=c_cand.journey_id,
                    completed_sha256="c" * 64,
                    directive_version=bad_ver,
                    directive_sha256=bad_hash,
                )
        # Valid v3 terminal APPROVE_DIRECTIVE successor.
        _insert_paired_version(
            db,
            key="f" * 64,
            logical_identity="logical:" + "f" * 64,
            directive_version=3,
            directive_sha256="3" * 64,
            decision_val="APPROVE_DIRECTIVE",
            decision_id="decision:chain-v3",
            event_id="event:brain-accepted-v3",
            accepted_state="READY_FOR_HUMAN_RELEASE",
        )
        # v4 after terminal v3 MUST be denied.
        with pytest.raises(OrchestrationError, match="BRAIN_DECISION_CONFLICT"):
            c_owner._validate_brain_journal_records(
                db,
                key="0" * 64,
                logical_identity="logical:" + "0" * 64,
                journey_id=c_cand.journey_id,
                completed_sha256="c" * 64,
                directive_version=4,
                directive_sha256="4" * 64,
            )

    # Older committed REVISE (v1) remains readable after valid terminal v3 successor!
    reopened_v1 = c_owner.inspect_pulse_brain_decision(v1_key)
    assert reopened_v1.status == "BRAIN_REVISION_REQUESTED"
    assert reopened_v1.journal_seq == v1_committed.journal_seq
    assert reopened_v1.decision_sha256 == v1_committed.decision_sha256
    assert reopened_v1.local_correlation == v1_committed.local_correlation


def test_r2_f02_historical_incomplete_correlation_preservation(tmp_path, monkeypatch):
    _w2_require_windows_media()
    import time
    from ai_commerce.production_runtime import attended_worker

    now_at = int(time.time())

    # 5) Historical incomplete WAKEHUB_CORRELATED_LOCAL row (no local_correlation) is preserved as unproven
    #    on readback and never rewritten on replay.
    hist_case = _make_r1_journey_case(tmp_path / "f02-hist", monkeypatch)
    hist_media = _make_r1_local_media_inputs(
        tmp_path / "f02-hist",
        journey_id=hist_case["journey_id"],
        source_sha=hist_case["source_sha"],
        pulse_grant=hist_case["pulse_grant"],
    )
    hist_wait = attended_worker.run_local_production_journey(**{**hist_case["kwargs"], **hist_media})
    h_owner, h_cand = ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
        state_dir=hist_case["state_dir"],
        authorization_ref=hist_case["pulse_grant"].authorization_ref,
        pulse_key=hist_wait["pulse_key"],
    )
    h_obs = _r2_mint_verified_observation(
        monkeypatch, req_data=h_cand.request_data, decision="APPROVE_DIRECTIVE", rationale="Historical row.",
    )
    _, h_in = ProductionPipelineOrchestrator.build_wakehub_correlated_brain_decision(
        h_cand.request_data, observation=h_obs,
    )
    assert h_owner.accept_pulse_brain_decision(
        hist_wait["pulse_key"], decision_input=h_in, evidence_request=h_cand.request_raw, at=now_at,
    ).decision_committed is True
    with sqlite3.connect(hist_case["state_dir"] / "production.sqlite") as db:
        rows = db.execute(
            "SELECT seq, kind, body FROM journal WHERE kind IN ('BrainDecisionIntakeReserved.v1', 'BrainDecisionAccepted.v1') ORDER BY seq"
        ).fetchall()
        res_seq, _, res_raw = rows[0]
        acc_seq, _, acc_raw = rows[1]
        res_b = json.loads(res_raw)
        res_b.pop("local_correlation")
        res_b.pop("record_sha256")
        res_sha = digest(res_b)
        res_b["record_sha256"] = res_sha
        acc_b = json.loads(acc_raw)
        acc_b.pop("local_correlation")
        acc_b.pop("record_sha256")
        acc_b["reserved_record_sha256"] = res_sha
        acc_b["record_sha256"] = digest(acc_b)
        db.execute("UPDATE journal SET body=? WHERE seq=?", (canonical_bytes(res_b).decode("utf-8"), res_seq))
        db.execute("UPDATE journal SET body=? WHERE seq=?", (canonical_bytes(acc_b).decode("utf-8"), acc_seq))
    hist_read = h_owner.inspect_pulse_brain_decision(hist_wait["pulse_key"])
    assert hist_read.decision_committed is True and hist_read.local_correlation is None
    hist_replay = h_owner.accept_pulse_brain_decision(
        hist_wait["pulse_key"], decision_input=h_in, evidence_request=h_cand.request_raw, at=now_at,
    )
    assert hist_replay.status == "HOLD" and hist_replay.reason == "BRAIN_DECISION_CONFLICT"
    assert h_owner.inspect_pulse_brain_decision(hist_wait["pulse_key"]).local_correlation is None


def test_r2_f03_interrupted_wakehub_correlated_reconcile_and_mismatch_hold(tmp_path, monkeypatch):
    _w2_require_windows_media()
    import time
    from ai_commerce.production_runtime import attended_worker

    now_at = int(time.time())

    # 1) Crash after_receipt_write: lease-active denied, mismatched observation denied,
    #    expired exact same observation converges ONCE via derived fencing generation.
    case_rec = _make_r1_journey_case(tmp_path / "f03-rec", monkeypatch)
    media_rec = _make_r1_local_media_inputs(
        tmp_path / "f03-rec",
        journey_id=case_rec["journey_id"],
        source_sha=case_rec["source_sha"],
        pulse_grant=case_rec["pulse_grant"],
    )
    wait_rec = attended_worker.run_local_production_journey(**{**case_rec["kwargs"], **media_rec})
    owner_rec, cand_rec = ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
        state_dir=case_rec["state_dir"],
        authorization_ref=case_rec["pulse_grant"].authorization_ref,
        pulse_key=wait_rec["pulse_key"],
    )
    obs_rec = _r2_mint_verified_observation(
        monkeypatch, req_data=cand_rec.request_data, decision="HOLD", rationale="Interrupted after receipt.",
    )
    _, dec_in_rec = ProductionPipelineOrchestrator.build_wakehub_correlated_brain_decision(
        cand_rec.request_data, observation=obs_rec,
    )
    monkeypatch.setattr(
        owner_rec,
        "_brain_decision_cut",
        lambda name: (_ for _ in ()).throw(LocalCrash()) if name == "after_receipt_write" else None,
    )
    with pytest.raises(LocalCrash):
        owner_rec.accept_pulse_brain_decision(
            wait_rec["pulse_key"], decision_input=dec_in_rec, evidence_request=cand_rec.request_raw, at=now_at,
        )
    reopened_rec, _ = ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
        state_dir=case_rec["state_dir"],
        authorization_ref=case_rec["pulse_grant"].authorization_ref,
        pulse_key=wait_rec["pulse_key"],
    )
    # Active lease -> never bypasses lease, independently of test wall time.
    rec_reserved, = invocation_rows(owner_rec, "BrainDecisionIntakeReserved.v1")
    assert not invocation_rows(owner_rec, "BrainDecisionAccepted.v1")
    rec_lease_until = rec_reserved["lease_until"]
    with monkeypatch.context() as mp:
        mp.setattr("ai_commerce.production_orchestration.orchestrator.time",
                   SimpleNamespace(time=lambda: rec_lease_until - 1))
        assert reopened_rec.interrupted_pulse_brain_reconcile_generation(
            wait_rec["pulse_key"], decision_input=dec_in_rec, evidence_request=cand_rec.request_raw,
        ) is None

    with monkeypatch.context() as mp:
        mp.setattr("ai_commerce.production_orchestration.orchestrator.time",
                   SimpleNamespace(time=lambda: rec_lease_until + 1))
        # Mismatched document observation -> stays None / HOLD.
        obs_wrong_doc = _r2_mint_verified_observation(
            monkeypatch, req_data=cand_rec.request_data, decision="HOLD",
            rationale="Interrupted after receipt.", tgt_id="e" * 32,
        )
        _, dec_in_wrong = ProductionPipelineOrchestrator.build_wakehub_correlated_brain_decision(
            cand_rec.request_data, observation=obs_wrong_doc,
        )
        assert reopened_rec.interrupted_pulse_brain_reconcile_generation(
            wait_rec["pulse_key"], decision_input=dec_in_wrong, evidence_request=cand_rec.request_raw,
        ) is None
        # Exact same observation + complete bytes -> derives exact generation and converges once!
        gen = reopened_rec.interrupted_pulse_brain_reconcile_generation(
            wait_rec["pulse_key"], decision_input=dec_in_rec, evidence_request=cand_rec.request_raw,
        )
        assert gen == cand_rec.request_data["journal_checkpoint"]["generation"]
        converged = reopened_rec.accept_pulse_brain_decision(
            wait_rec["pulse_key"],
            decision_input=dec_in_rec,
            evidence_request=cand_rec.request_raw,
            at=now_at,
            reconcile_fencing_generation=gen,
        )
        assert converged.status == "BRAIN_HELD" and converged.decision_committed is True
        assert converged.local_correlation == {
            "document": obs_rec.document,
            "turn_ref": obs_rec.turn_ref,
            "chat_url": obs_rec.chat_url,
            "assistant_sha256": obs_rec.assistant_sha256,
        }
        assert len(invocation_rows(reopened_rec, "BrainDecisionIntakeReserved.v1")) == 1
        assert len(invocation_rows(reopened_rec, "BrainDecisionAccepted.v1")) == 1


def test_r2_f03_reserved_without_receipt_remains_hold(tmp_path, monkeypatch):
    _w2_require_windows_media()
    import time
    from ai_commerce.production_runtime import attended_worker

    now_at = int(time.time())

    # 2) Crash after_reserve (missing receipt files) -> stays HOLD even after lease expiry.
    case_res = _make_r1_journey_case(tmp_path / "f03-res", monkeypatch)
    media_res = _make_r1_local_media_inputs(
        tmp_path / "f03-res",
        journey_id=case_res["journey_id"],
        source_sha=case_res["source_sha"],
        pulse_grant=case_res["pulse_grant"],
    )
    wait_res = attended_worker.run_local_production_journey(**{**case_res["kwargs"], **media_res})
    owner_res, cand_res = ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
        state_dir=case_res["state_dir"],
        authorization_ref=case_res["pulse_grant"].authorization_ref,
        pulse_key=wait_res["pulse_key"],
    )
    obs_res = _r2_mint_verified_observation(
        monkeypatch, req_data=cand_res.request_data, decision="APPROVE_DIRECTIVE", rationale="Interrupted after reserve.",
    )
    _, dec_in_res = ProductionPipelineOrchestrator.build_wakehub_correlated_brain_decision(
        cand_res.request_data, observation=obs_res,
    )
    monkeypatch.setattr(
        owner_res,
        "_brain_decision_cut",
        lambda name: (_ for _ in ()).throw(LocalCrash()) if name == "after_reserve" else None,
    )
    with pytest.raises(LocalCrash):
        owner_res.accept_pulse_brain_decision(
            wait_res["pulse_key"], decision_input=dec_in_res, evidence_request=cand_res.request_raw, at=now_at,
        )
    reopened_res, _ = ProductionPipelineOrchestrator.open_committed_pulse_wait_brain(
        state_dir=case_res["state_dir"],
        authorization_ref=case_res["pulse_grant"].authorization_ref,
        pulse_key=wait_res["pulse_key"],
    )
    res_reserved, = invocation_rows(owner_res, "BrainDecisionIntakeReserved.v1")
    assert not invocation_rows(owner_res, "BrainDecisionAccepted.v1")
    res_lease_until = res_reserved["lease_until"]
    with monkeypatch.context() as mp:
        mp.setattr("ai_commerce.production_orchestration.orchestrator.time",
                   SimpleNamespace(time=lambda: res_lease_until + 1))
        assert reopened_res.interrupted_pulse_brain_reconcile_generation(
            wait_res["pulse_key"], decision_input=dec_in_res, evidence_request=cand_res.request_raw,
        ) is None
        still_held = reopened_res.accept_pulse_brain_decision(
            wait_res["pulse_key"], decision_input=dec_in_res, evidence_request=cand_res.request_raw, at=now_at,
        )
        assert still_held.status == "HOLD" and still_held.reason == "BRAIN_INTERRUPTED_COMMIT_HOLD"
        assert not invocation_rows(reopened_res, "BrainDecisionAccepted.v1")


def _m00_mint_verified_research_observation(monkeypatch, *, request_sha256: str, payload: dict,
                                            reservation_id: str | None = None, chat_url: str | None = None):
    """Run real LocalChromeDoorbellAdapter.project_decision_ui on a fake DOM to mint a verified M00 observation."""
    import hashlib
    from contextlib import contextmanager
    from types import SimpleNamespace
    from ai_commerce.remote import cdp_doorbell as doorbell
    from ai_commerce.remote.conversation_binding import ResolvedBinding

    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    monkeypatch.setattr(doorbell, "_PROJECT_POLL_SECONDS", 0)
    monkeypatch.setattr(doorbell, "_PROJECT_USER_OBSERVE_SECONDS", 0.05)

    # Advance only simulated poll time, not host scheduling or validator import time.
    # Keep the finite 50 ms deadline and real repeated-read validation.
    elapsed = 0.0

    def sleep(seconds):
        nonlocal elapsed
        elapsed += max(seconds, 0.001)

    monkeypatch.setattr(doorbell, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))

    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    binding = ResolvedBinding(
        route_id="decision-project",
        generation=1,
        chat_url=selection.project_url,
        cdp_endpoint="http://127.0.0.1:9444",
    )
    res_id = reservation_id or ("6" * 64)
    target_chat = chat_url or f"https://chatgpt.com/g/{selection.project_id}/c/bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
    message = '[AI COMMERCE PROJECT DECISION WAKE]\n{"m00":true}\nResearch.'
    payload_sha = hashlib.sha256(message.encode("ascii")).hexdigest()
    reply_json = json.dumps({
        **payload,
        "schema_version": "A10ResearchResult.v1",
        "request_sha256": request_sha256,
        "reservation_id": res_id,
    }, sort_keys=True, separators=(",", ":"))
    ctx_id, tgt_id, clock = "a" * 32, "c" * 32, 23456.0
    doc_id = hashlib.sha256(f"{ctx_id}:{tgt_id}:{float(clock).hex()}".encode("ascii")).hexdigest()

    class _Btn:
        def evaluate(self, _s, _a):
            return True

        def click(self, timeout=None):
            page.sent = True
            page.url = target_chat

    class _Session:
        def send(self, method, params=None):
            assert method == "Target.getTargetInfo"
            return {"targetInfo": {"type": "page", "targetId": tgt_id, "browserContextId": ctx_id, "url": page.url}}

        def detach(self):
            pass

    class _Page:
        def __init__(self):
            self.url = selection.project_url
            self.staged = False
            self.sent = False

        def evaluate(self, script, args=None):
            if script == doorbell._DOCUMENT_CLOCK:
                return clock
            if script == doorbell._CHECK:
                return "DRAFT_PRESENT" if self.staged else "READY"
            if script == doorbell._PRE_STAGE_REFS:
                return []
            if script == doorbell._INSERT:
                self.staged = True
                return True
            if script == doorbell._READY:
                return self.staged
            if script == doorbell._EXISTING_USER_TURN:
                return "turn-m00-1" if self.sent and args["text"] == message else False
            if script == doorbell._PROJECT_COMPETING_TURN:
                return False
            if script == doorbell._PROJECT_ASSISTANT_DECISION:
                return {"status": "COMPLETE", "text": reply_json}
            raise AssertionError(script[:60])

        def evaluate_handle(self, script, args=None):
            return SimpleNamespace(as_element=lambda: _Btn())

        def wait_for_function(self, *a, **k):
            return True

    page = _Page()
    ctx = SimpleNamespace(pages=[page], new_cdp_session=lambda _p: _Session())
    browser = SimpleNamespace(contexts=[ctx], is_connected=lambda: True)

    class _Inv:
        @contextmanager
        def _browser(self, _ep):
            yield browser

    adapter = doorbell.LocalChromeDoorbellAdapter(allow_submit=True, send_only=True, inventory=_Inv())
    tab = doorbell._FreshProjectTab(ctx_id, tgt_id, doc_id, page)
    res = adapter.project_decision_ui(
        binding=binding, selection=selection, message=message, revalidate=lambda: None,
        before_stage=lambda: None, before_send=lambda: None, document=doc_id,
        reserved_payload_sha256=payload_sha, native_send=True,
        a10_research_return=(request_sha256, res_id),
        _owned_click=(tab, lambda _d: None), _attached_browser=browser,
    )
    assert res.code == doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED
    assert res.assistant_research is not None and res.assistant_research.verified_by_doorbell
    return res.assistant_research


def _m00_synthetic_research_payload(*, outcome="SELECT", selected="c_beta", stale_selected=False):
    def _src(key):
        return {
            "source_key": key,
            "url": f"https://example.org/synthetic/{key}",
            "publisher": "Synthetic Market Index",
            "retrieved_at": "2026-12-14T12:00:00Z",
            "published_at": "2026-12-13T00:00:00Z",
            "excerpt": f"Synthetic captured excerpt for {key}.",
            "metric": "search_interest",
            "metric_kind": "RELATIVE_INDEX",
            "unit": "index",
            "denominator": None,
            "query_context": "synthetic-home-goods",
            "geo": "US",
            "locale": "en-US",
            "timezone": "UTC",
            "baseline_id": "base-2026-12",
            "normalization_id": "norm-0-100",
            "query_batch": f"batch-{key}",
            "relative_scale": [0, 100],
            "window_kind": "POINT",
        }

    def _obs(ts, val):
        return {
            "observed_at": ts, "observation_window": None, "status": "AVAILABLE",
            "value": val, "evidence_excerpt": f"Synthetic obs {ts}={val}",
        }

    if outcome == "INSUFFICIENT_EVIDENCE":
        return {
            "outcome": "INSUFFICIENT_EVIDENCE",
            "sources": [_src("s_alpha")],
            "candidates": [],
            "selected_candidate_key": None,
            "limitations": ["Synthetic insufficient evidence"],
        }
    if outcome == "NO_SUITABLE_OPPORTUNITY":
        return {
            "outcome": "NO_SUITABLE_OPPORTUNITY",
            "sources": [_src("s_alpha")],
            "candidates": [{
                "candidate_key": "c_alpha",
                "topic": "synthetic flat kettle",
                "primary_source_key": "s_alpha",
                "observations": [
                    _obs("2026-12-08T00:00:00Z", 50),
                    _obs("2026-12-10T00:00:00Z", 40),
                    _obs("2026-12-12T00:00:00Z", 10),
                ],
                "evidence_source_keys": ["s_alpha"],
                "audience_findings": {"text": "Declining interest", "source_keys": ["s_alpha"]},
                "rationale": {"text": "No suitable rising trend", "source_keys": ["s_alpha"]},
                "counterevidence": {"text": "Dropping sharply", "source_keys": ["s_alpha"]},
            }],
            "selected_candidate_key": None,
            "limitations": ["No suitable candidate found"],
        }
    beta_obs = (
        [_obs(f"2026-11-{day}T00:00:00Z", day) for day in (20, 22, 24)]
        if stale_selected
        else [_obs(f"2026-12-{day:02}T00:00:00Z", value)
              for day, value in enumerate([15, 20, 12, 19, 15, 13, 25, 30, 25, 45, 33, 27, 38, 31], 1)]
    )
    return {
        "outcome": "SELECT",
        "sources": [_src("s_alpha"), _src("s_beta")],
        "candidates": [
            {
                "candidate_key": "c_alpha",
                "topic": "synthetic modular desk shelf",
                "primary_source_key": "s_alpha",
                "observations": [
                    _obs("2026-12-08T00:00:00Z", 20),
                    _obs("2026-12-10T00:00:00Z", 25),
                    _obs("2026-12-12T00:00:00Z", 60),
                ],
                "evidence_source_keys": ["s_alpha"],
                "audience_findings": {"text": "Synthetic desk organization interest", "source_keys": ["s_alpha"]},
                "rationale": {"text": "Growing synthetic candidate alpha", "source_keys": ["s_alpha"]},
                "counterevidence": {"text": "Moderate competition", "source_keys": ["s_alpha"]},
            },
            {
                "candidate_key": "c_beta",
                "topic": "synthetic ceramic pour over dripper",
                "primary_source_key": "s_beta",
                "observations": beta_obs,
                "evidence_source_keys": ["s_beta", "s_alpha"],
                "audience_findings": {"text": "Synthetic home coffee ritual interest", "source_keys": ["s_beta"]},
                "rationale": {"text": "Strongest comparable growth in beta", "source_keys": ["s_beta"]},
                "counterevidence": {"text": "Seasonal holiday spike possible", "source_keys": ["s_beta"]},
            },
        ],
        "selected_candidate_key": selected,
        "limitations": ["Synthetic dual-candidate research fixture"],
    }


def test_m00_orchestrator_journey_outcomes_tamper_and_a03_unknown_preservation(tmp_path, monkeypatch):
    from ai_commerce.creative.store import CreativeStore
    from ai_commerce.opportunity.core.schemas import BRAIN_RESEARCH_SOURCE_STATUS
    from ai_commerce.production_runtime import attended_worker

    from datetime import datetime as ReceiverTime
    from ai_commerce.creative.intent import capture_intent

    frozen = ReceiverTime.fromisoformat("2026-12-14T14:00:00+00:00")
    monkeypatch.setattr(ProductionPipelineOrchestrator, "_research_receiver_now", staticmethod(lambda: frozen))

    # 1) Read-only discovery on absent DB is idle and does not create DB.
    absent_prod = tmp_path / "absent-prod"
    absent_a10 = tmp_path / "absent-a10"
    assert ProductionPipelineOrchestrator.discover_committed_a10_research(
        state_dir=absent_prod, a10_state_dir=absent_a10, authorization_ref="grant:absent",
    ) == ()
    assert not absent_prod.exists()

    # 2) run_local_production_journey in brain-research mode: initial WAIT before A03 reasoning,
    #    then accept + continue -> real M01/M02/M04/M05 -> A03 CreativeStore, then reentry reuses accepted receipt!
    case = _make_r1_journey_case(tmp_path / "m00-journey", monkeypatch)
    req = {
        "schema_version": "A10ResearchRequest.v1",
        "job_id": case["kwargs"]["a10_grant"].job_id,
        "source_sha": case["source_sha"],
        "objective": "Synthetic discovery for home workspace products",
        "market": "US",
        "locale": "en-US",
        "as_of": "2026-12-14T00:00:00Z",
        "lookback_days": 30,
        "topic": None,
        "allowed_effects": ["IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF"],
    }
    journey_kwargs = {
        **case["kwargs"],
        "base_dir": None,
        "manifest": req,
        "mode": "brain-research",
        "permissions": ("IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF"),
    }
    wait_res = attended_worker.run_local_production_journey(**journey_kwargs)
    assert wait_res["stage"] == "A10"
    assert wait_res["status"] == "WAIT"
    assert wait_res["reason"] == "M00_RESEARCH_PENDING"
    assert wait_res["wait_brain"] is True
    assert wait_res["a10_selection_mode"] == "BRAIN_RESEARCH"
    assert len(case["cli"].packets) == 0  # Zero live A03 reasoner calls on initial WAIT!
    req_sha = wait_res["a10_result"]["research_request_sha256"]

    opened = ProductionPipelineOrchestrator.open_committed_a10_research(
        state_dir=case["state_dir"],
        a10_state_dir=case["a10_state_dir"],
        authorization_ref=case["kwargs"]["a10_grant"].authorization_ref,
        request_sha256=req_sha,
    )
    assert opened is not None
    owner, cand = opened
    assert cand.accepted_receipt is None

    obs = _m00_mint_verified_research_observation(
        monkeypatch, request_sha256=req_sha, payload=_m00_synthetic_research_payload(selected="c_beta"),
    )
    job = case["a10_state_dir"] / req["job_id"]
    with monkeypatch.context() as early:
        early.setattr(owner, "_research_receiver_now",
                      lambda: ReceiverTime.fromisoformat("2026-12-13T23:59:59+00:00"))
        with pytest.raises(OrchestrationError, match="A10_RESEARCH_ACCEPTANCE_TIME_INVALID"):
            owner.accept_a10_research_result(req_sha, observation=obs)
    assert not (job / "research_receipt.json").exists()
    with monkeypatch.context() as crash:
        def interrupt(*args):
            raise RuntimeError("after files")
        crash.setattr(owner, "_journal", interrupt)
        with pytest.raises(RuntimeError, match="after files"):
            owner.accept_a10_research_result(req_sha, observation=obs)
    orphan = (job / "research_receipt.json").read_bytes()
    frozen = ReceiverTime.fromisoformat("2026-12-14T13:59:59+00:00")
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_ACCEPTANCE_TIME_INVALID"):
        owner.accept_a10_research_result(req_sha, observation=obs)
    assert owner.inspect_a10_research(req_sha) is None
    frozen = ReceiverTime.fromisoformat("2026-12-15T14:00:00+00:00")
    receipt, dup1 = owner.accept_a10_research_result(req_sha, observation=obs)
    assert receipt["accepted_at"] == "2026-12-14T14:00:00Z"
    assert (job / "research_receipt.json").read_bytes() == orphan
    assert owner.inspect_a10_research(req_sha) == (receipt, obs.assistant_bytes)
    frozen = ReceiverTime.fromisoformat("2027-01-15T00:00:00+00:00")
    assert dup1 is False and receipt["source_status"] == BRAIN_RESEARCH_SOURCE_STATUS
    # Idempotent replay on identical bytes succeeds; conflicting bytes are rejected!
    receipt2, dup2 = owner.accept_a10_research_result(req_sha, observation=obs)
    assert dup2 is True and receipt2 == receipt
    diff_obs = _m00_mint_verified_research_observation(
        monkeypatch, request_sha256=req_sha, payload=_m00_synthetic_research_payload(selected="c_alpha"),
    )
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_RESULT_CONFLICT"):
        owner.accept_a10_research_result(req_sha, observation=diff_obs)

    assert owner.inspect_a10_downstream(req_sha, receipt, obs.assistant_bytes) == ("NOT_OBSERVED", None)
    prod_res, dispatch_res = owner.continue_a10_research(req_sha)
    assert prod_res["status"] == "COMPLETE" and prod_res["reason"] == "A03_BRIEF_CREATED"
    assert len(prod_res["proposals"]) == 2
    assert prod_res["decision"]["policy"] == "A10BrainResearchChoice.v1"
    assert prod_res["decision"]["provenance"]["research_receipt"]["selected_candidate_key"] == "c_beta"
    assert prod_res["brief"]["opportunity_bridge"]["source_status"] == BRAIN_RESEARCH_SOURCE_STATUS
    assert prod_res["brief"]["opportunity_bridge"]["proposal"]["topic"] == "synthetic ceramic pour over dripper"
    assert dispatch_res is not None and dispatch_res.status == "SUCCESS"
    with monkeypatch.context() as readonly:
        def forbid_database_write(*args, **kwargs):
            pytest.fail("receipt readback attempted to open a write database")
        readonly.setattr(owner, "_database", forbid_database_write)
        assert owner.inspect_a10_downstream(req_sha, receipt, obs.assistant_bytes) == (
            "A03_INTAKE_VERIFIED", dispatch_res.event.receipt.sha256)
    store = CreativeStore(case["state_dir"] / "creative")
    saved = store.load_brief(prod_res["brief_sha256"])
    assert saved == prod_res["brief"]
    artifact = case["state_dir"] / "creative" / "briefs" / (prod_res["brief_sha256"] + ".json")
    retained = artifact.read_bytes()
    artifact.write_bytes(retained + b" ")
    with pytest.raises(OrchestrationError, match="INVOCATION_WITNESS_MISMATCH"):
        owner.inspect_a10_downstream(req_sha, receipt, obs.assistant_bytes)
    artifact.write_bytes(retained)
    selected = saved["opportunity_bridge"]["proposal"]
    assert selected["as_of"] == receipt["accepted_at"]
    assert selected["trend"]["status"] == "GROWING"
    assert {s["freshness"] for s in selected["signal_evidence"]} == {"FRESH", "STALE"}
    assert not selected["audience_insights"] and saved["product_ref"] is saved["cta"] is None
    assert saved["research_context"]["candidate_key"] == "c_beta"
    assert saved["research_context"]["sources"] == json.loads(obs.assistant_bytes)["sources"]
    intent = capture_intent(saved)
    assert "Synthetic home coffee ritual interest" in intent.raw_text
    assert "Seasonal holiday spike possible" in intent.raw_text
    assert "Synthetic desk organization interest" not in intent.raw_text
    assert "https://example.org/synthetic/s_beta" in intent.raw_text
    assert json.loads((job / "research_manifest.json").read_bytes())["as_of"] == req["as_of"]

    # Later caller reentry reuses exact accepted A10 + A03 receipt (no second research dispatch) and proceeds to A03/A04.
    reentry = attended_worker.run_local_production_journey(**journey_kwargs)
    assert reentry["stage"] == "A04_PREPARED" and reentry["status"] == "SOURCE_HANDOFF_VERIFIED"
    assert reentry["a03_brief_digest"] == prod_res["brief_sha256"]

    from ai_commerce.core.provenance import canonical_bytes as encode
    from ai_commerce.opportunity.core.models import OpportunityError, make_opportunity_decision
    from ai_commerce.opportunity.signals import SignalLedger
    mappings = prod_res["decision"]["provenance"]["research_receipt"]["candidate_mappings"]
    swapped = {key: dict(entry) for key, entry in mappings.items()}
    for key in ("import_id", "series_id", "proposal_id", "proposal_sha256"):
        swapped["c_beta"][key], swapped["c_alpha"][key] = swapped["c_alpha"][key], swapped["c_beta"][key]
    context = dict(request=req, request_sha256=req_sha, research_receipt=receipt, response_bytes=obs.assistant_bytes,
                   manifest=json.loads((job / "research_manifest.json").read_bytes()), candidate_mappings=swapped,
                   signal_ledger=SignalLedger(job / "signals.sqlite"))
    with pytest.raises(OpportunityError, match="M00_DECISION_CONFLICT"):
        make_opportunity_decision(actor="BRAIN", proposals=prod_res["proposals"], job_id=req["job_id"],
                                  manifest_sha256=prod_res["manifest_sha256"], source_sha=req["source_sha"],
                                  research_context=context)
    (job / "research_response.json").write_bytes(diff_obs.assistant_bytes)
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_RECEIPT_TAMPERED"):
        owner.inspect_a10_research(req_sha)
    (job / "research_response.json").write_bytes(obs.assistant_bytes)
    for field in ("prompt", "research_context"):
        forged = json.loads(encode(prod_res))
        brief = forged["brief"]
        if field == "prompt":
            brief[field] = "Rewritten prompt"
        else:
            brief[field]["candidate_key"] = "c_alpha"
        brief["brief_id"] = "brief:a10:" + bytes_digest(encode(brief))
        raw = encode(brief) + b"\n"
        forged.update(brief_sha256=bytes_digest(encode(brief)), brief_bytes_sha256=bytes_digest(raw))
        forged["event_id"] = "a10event-" + bytes_digest(encode({k: v for k, v in forged.items() if k != "event_id"}))
        path = job / (forged["event_id"] + ".json")
        path.write_bytes(encode(forged) + b"\n")
        (job / "brief.json").write_bytes(raw)
        with pytest.raises(OrchestrationError, match="M05_INPUT_BINDING"):
            owner._producer(forged, path, job / "brief.json")
        (job / "brief.json").write_bytes(encode(saved) + b"\n")

    frozen = ReceiverTime.fromisoformat("2026-12-14T14:00:00+00:00")
    invalid_timeline = _m00_synthetic_research_payload()
    invalid_timeline["sources"][0]["retrieved_at"] = "2026-12-14T15:00:00Z"
    legacy = _m00_synthetic_research_payload(selected="c_alpha")
    for source in legacy["sources"]:
        source["retrieved_at"] = "2026-12-13T12:00:00Z"
    # 3) AC4: Ineligible selected candidate -> WAIT / M00_DECISION_CONFLICT, NO A03.
    #    NO_SUITABLE_OPPORTUNITY -> terminal COMPLETE, NO A03.
    #    INSUFFICIENT_EVIDENCE -> distinct WAIT / M00_INSUFFICIENT_EVIDENCE, NO A03.
    for label, payload, exp_status, exp_reason in (
        ("legacy", legacy, "COMPLETE", "A03_BRIEF_CREATED"),
        ("future-source", invalid_timeline, "WAIT", "M00_DECISION_CONFLICT"),
        ("delayed", _m00_synthetic_research_payload(), "WAIT", "M00_DECISION_CONFLICT"),
        ("stale-selected", _m00_synthetic_research_payload(stale_selected=True), "WAIT", "M00_DECISION_CONFLICT"),
        ("no-suitable", _m00_synthetic_research_payload(outcome="NO_SUITABLE_OPPORTUNITY"), "COMPLETE", "NO_SUITABLE_OPPORTUNITY"),
        ("insufficient", _m00_synthetic_research_payload(outcome="INSUFFICIENT_EVIDENCE"), "WAIT", "M00_INSUFFICIENT_EVIDENCE"),
    ):
        sub_state = tmp_path / f"ac4-{label}-prod"
        sub_a10 = tmp_path / f"ac4-{label}-a10"
        grant = LocalAuthorization(
            journey_id="journey:" + "4" * 32, cycle_id=f"cyc-{label}", job_id=f"job-{label}",
            source_sha=case["source_sha"], authorization_ref=f"grant:{label}",
            route_id="a10-m05-to-a03", scope="SOURCE_ONLY_LOCAL",
        )
        sub_owner = ProductionPipelineOrchestrator(state_dir=sub_state, source_sha=case["source_sha"], local_authorization=grant)
        sub_req = {**req, "job_id": grant.job_id}
        from ai_commerce.opportunity.bridge.cli import run_automation
        w = run_automation(sub_req, base_dir=sub_a10, source_sha=case["source_sha"], state_dir=sub_a10,
                           mode="brain-research", permissions=("IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF"),
                           production=sub_owner)
        assert w["status"] == "WAIT" and w["reason"] == "M00_RESEARCH_PENDING"
        rsha = w["research_request_sha256"]
        obs_sub = _m00_mint_verified_research_observation(monkeypatch, request_sha256=rsha, payload=payload)
        if label == "legacy":
            from ai_commerce.opportunity.core.models import make_a10_research_receipt
            folder = sub_a10 / grant.job_id
            response_path = folder / "research_response.json"
            old = make_a10_research_receipt(
                request_sha256=rsha, journey_id=grant.journey_id, cycle_id=grant.cycle_id,
                job_id=grant.job_id, source_sha=grant.source_sha, authorization_ref=grant.authorization_ref,
                reservation_id=obs_sub.reservation_id, response_bytes=obs_sub.assistant_bytes,
                response_ref=str(response_path), local_correlation={k: getattr(obs_sub, k) for k in
                    ("document", "turn_ref", "chat_url", "assistant_sha256", "reservation_id")})
            response_path.write_bytes(obs_sub.assistant_bytes)
            (folder / "research_receipt.json").write_bytes(encode(old) + b"\n")
        with monkeypatch.context() as delayed:
            if label == "delayed":
                delayed.setattr(sub_owner, "_research_receiver_now",
                                lambda: ReceiverTime.fromisoformat("2026-12-22T14:00:00+00:00"))
            accepted, duplicate = sub_owner.accept_a10_research_result(rsha, observation=obs_sub)
        assert not duplicate and sub_owner.inspect_a10_research(rsha) == (accepted, obs_sub.assistant_bytes)
        p_out, d_out = sub_owner.continue_a10_research(rsha)
        if label in ("no-suitable", "insufficient"):
            assert sub_owner.inspect_a10_downstream(rsha, accepted, obs_sub.assistant_bytes) == (payload["outcome"], None)
        assert (p_out["status"], p_out["reason"]) == (exp_status, exp_reason), (label, p_out)
        if label == "legacy":
            assert accepted == old and "accepted_at" not in old
            assert sub_owner.accept_a10_research_result(rsha, observation=obs_sub) == (old, True)
            assert "research_context" not in p_out["brief"]
            assert p_out["brief"]["prompt"] == p_out["brief"]["objective"]
            assert all(h["rule"]["version"] == "median-baseline-delta.v1" for h in p_out["hypotheses"])
            assert sub_owner.continue_a10_research(rsha)[0] == p_out
        else:
            assert d_out is None and not (sub_state / "creative").exists(), label

    # 4) AC8: Downstream A03 UNKNOWN preserves committed A10 producer success; resume_local reconciles without new attempt.
    ac8_state = tmp_path / "ac8-prod"
    ac8_a10 = tmp_path / "ac8-a10"
    ac8_grant = LocalAuthorization(
        journey_id="journey:" + "5" * 32, cycle_id="cyc-ac8", job_id="job-ac8",
        source_sha=case["source_sha"], authorization_ref="grant:ac8",
        route_id="a10-m05-to-a03", scope="SOURCE_ONLY_LOCAL",
    )
    ac8_owner = ProductionPipelineOrchestrator(state_dir=ac8_state, source_sha=case["source_sha"], local_authorization=ac8_grant)
    ac8_req = {**req, "job_id": ac8_grant.job_id}
    from ai_commerce.opportunity.bridge.cli import run_automation
    ac8_wait = run_automation(ac8_req, base_dir=ac8_a10, source_sha=case["source_sha"], state_dir=ac8_a10,
                              mode="brain-research", permissions=("IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF"),
                              production=ac8_owner)
    ac8_rsha = ac8_wait["research_request_sha256"]
    ac8_obs = _m00_mint_verified_research_observation(
        monkeypatch, request_sha256=ac8_rsha, payload=_m00_synthetic_research_payload(selected="c_beta"),
    )
    ac8_owner.accept_a10_research_result(ac8_rsha, observation=ac8_obs)
    with monkeypatch.context() as mp:
        mp.setattr(ac8_owner, "_invoke_a03", lambda *a: (_ for _ in ()).throw(ValueError("synthetic a03 ambiguity")))
        p_ac8, d_ac8 = ac8_owner.continue_a10_research(ac8_rsha)
    assert p_ac8["status"] == "COMPLETE" and p_ac8["reason"] == "A03_BRIEF_CREATED"
    assert d_ac8 is not None and d_ac8.status == "UNKNOWN" and d_ac8.reason == "RECEIVER_UNRESOLVED"
    ac8_receipt, ac8_raw = ac8_owner.inspect_a10_research(ac8_rsha)
    assert ac8_owner.inspect_a10_downstream(ac8_rsha, ac8_receipt, ac8_raw) == ("UNKNOWN", None)
    # Producer result on disk is intact and NOT rewritten.
    saved_p_ac8 = json.loads((ac8_a10 / ac8_grant.job_id / f"{p_ac8['event_id']}.json").read_bytes())
    assert saved_p_ac8 == p_ac8



@pytest.mark.parametrize(("market", "big", "status", "reason"), [
    ("United States", False, "COMPLETE", "A03_BRIEF_CREATED"),
    ("Vietnam", False, "WAIT", "M00_DECISION_CONFLICT"),
    ("United States", True, "FAIL", "JOB_BRIEF_TOO_LARGE"),
])
def test_m05_rejects_wrong_market_and_large_rendered_brief(
    tmp_path, monkeypatch, market, big, status, reason,
):
    from datetime import datetime, timedelta, timezone
    from ai_commerce.opportunity.bridge.cli import run_automation

    accepted = datetime.fromisoformat("2026-12-14T14:00:00+00:00")
    monkeypatch.setattr(ProductionPipelineOrchestrator, "_research_receiver_now", staticmethod(lambda: accepted))
    source_sha = "3" * 40
    effects = ("IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF")
    grant = LocalAuthorization(journey_id="journey:" + "4" * 32, cycle_id="m05-test",
        job_id="m05-test", source_sha=source_sha, authorization_ref="grant:offline-fixture",
        route_id="a10-m05-to-a03", scope="SOURCE_ONLY_LOCAL")
    owner = ProductionPipelineOrchestrator(state_dir=tmp_path / "prod",
        source_sha=source_sha, local_authorization=grant)
    request = dict(schema_version="A10ResearchRequest.v1", job_id=grant.job_id, source_sha=source_sha,
        objective="Synthetic scope check", market=market, locale="vi-VN", as_of="2026-12-14T00:00:00Z",
        lookback_days=30, topic=None, allowed_effects=list(effects))
    state = tmp_path / "a10"
    pending = run_automation(request, base_dir=state, source_sha=source_sha, state_dir=state,
        mode="brain-research", permissions=effects, production=owner)
    req_sha = pending["research_request_sha256"]
    payload = _m00_synthetic_research_payload()
    if big:
        for source in payload["sources"]:
            source["excerpt"] = "Catalogue field definition, source method and measurement context. " * 14
        anchor = datetime(2026, 12, 1, tzinfo=timezone.utc)
        payload["candidates"][1]["observations"] = [
            dict(observed_at=(anchor + timedelta(hours=i * 4)).isoformat(), observation_window=None,
                status="AVAILABLE", value=18 if i < 36 else 61,
                evidence_excerpt="Synthetic recorded datum with reproducible collection context." * 2)
            for i in range(78)
        ]
    obs = _m00_mint_verified_research_observation(monkeypatch, request_sha256=req_sha, payload=payload)
    owner.accept_a10_research_result(req_sha, observation=obs)
    result, dispatch = owner.continue_a10_research(req_sha)
    assert (result["status"], result["reason"]) == (status, reason)
    assert (state / grant.job_id / "brief.json").exists() is (status == "COMPLETE")
    assert (dispatch is not None and dispatch.status == "SUCCESS") is (status == "COMPLETE")
    assert owner.inspect_a10_research(req_sha) is not None


@pytest.mark.parametrize("historic_receipt", [False, True], ids=["accepted-at", "legacy"])
def test_m05_replays_canonical_brief_for_both_valid_m00_receipt_formats(tmp_path, monkeypatch, historic_receipt):
    """Validate normal writer/consumer interoperability; no provider or external effect."""
    from datetime import datetime
    from ai_commerce.core.provenance import canonical_bytes as encode
    from ai_commerce.creative.store import CreativeStore
    from ai_commerce.opportunity.bridge.cli import run_automation
    from ai_commerce.opportunity.core.models import make_a10_research_receipt

    moment = datetime.fromisoformat("2026-12-14T14:00:00+00:00")
    monkeypatch.setattr(ProductionPipelineOrchestrator, "_research_receiver_now", staticmethod(lambda: moment))
    source_sha = "3" * 40
    effects = ("IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF")
    grant = LocalAuthorization(journey_id="journey:" + "4" * 32, cycle_id="m05-format",
        job_id="m05-format", source_sha=source_sha, authorization_ref="grant:offline-fixture",
        route_id="a10-m05-to-a03", scope="SOURCE_ONLY_LOCAL")
    prod = tmp_path / "production"
    owner = ProductionPipelineOrchestrator(state_dir=prod, source_sha=source_sha, local_authorization=grant)
    request = dict(schema_version="A10ResearchRequest.v1", job_id=grant.job_id, source_sha=source_sha,
        objective="Synthetic scope check", market="US", locale="en-US", as_of="2026-12-14T00:00:00Z",
        lookback_days=30, topic=None, allowed_effects=list(effects))
    state = tmp_path / "a10"
    pending = run_automation(request, base_dir=state, source_sha=source_sha, state_dir=state,
        mode="brain-research", permissions=effects, production=owner)
    assert (pending["status"], pending["reason"]) == ("WAIT", "M00_RESEARCH_PENDING")
    req_sha = pending["research_request_sha256"]
    payload = _m00_synthetic_research_payload(selected="c_alpha" if historic_receipt else "c_beta")
    if historic_receipt:
        for record in payload["sources"]:
            record["retrieved_at"] = "2026-12-13T12:00:00Z"
    obs = _m00_mint_verified_research_observation(monkeypatch, request_sha256=req_sha, payload=payload)
    job_dir = state / grant.job_id
    if historic_receipt:
        original = job_dir / "research_response.json"
        old_format = make_a10_research_receipt(
            request_sha256=req_sha, journey_id=grant.journey_id, cycle_id=grant.cycle_id,
            job_id=grant.job_id, source_sha=grant.source_sha, authorization_ref=grant.authorization_ref,
            reservation_id=obs.reservation_id, response_bytes=obs.assistant_bytes,
            response_ref=str(original), local_correlation={key: getattr(obs, key) for key in
                ("document", "turn_ref", "chat_url", "assistant_sha256", "reservation_id")})
        original.write_bytes(obs.assistant_bytes)
        (job_dir / "research_receipt.json").write_bytes(encode(old_format) + b"\n")
    accepted, duplicate = owner.accept_a10_research_result(req_sha, observation=obs)
    assert not duplicate and ("accepted_at" in accepted) is not historic_receipt
    out, dispatch = owner.continue_a10_research(req_sha)
    assert out["status"] == "COMPLETE"
    assert ("research_context" in out["brief"]) is not historic_receipt
    assert out["brief"]["product_ref"] is out["brief"]["cta"] is None
    assert dispatch.status == "SUCCESS"
    assert (job_dir / "brief.json").read_bytes() == encode(out["brief"]) + b"\n"
    assert CreativeStore(prod / "creative").load_brief(out["brief_sha256"]) == out["brief"]
    assert owner.inspect_a10_downstream(req_sha, accepted, obs.assistant_bytes) == (
        "A03_INTAKE_VERIFIED", dispatch.event.receipt.sha256)



@pytest.mark.parametrize("first", ["assumption", "m00", "failed-claim"])
def test_real01_owner_assumption_one_slot_and_late_m00_is_only_evidence(tmp_path, monkeypatch, first):
    from datetime import datetime as ReceiverTime
    from ai_commerce.production_orchestration.orchestrator import RESEARCH_REQUIRED_EFFECTS
    from ai_commerce.production_orchestration.a03_brain_request import discover_a03_brain_intakes

    state = tmp_path / "prod"
    a10 = tmp_path / "a10"
    a10.mkdir()
    grant = LocalAuthorization(journey_id="real01", cycle_id="real01", job_id="a10_a03_e2e_real_01",
                               source_sha="a" * 40, authorization_ref="source-native-test")
    owner = ProductionPipelineOrchestrator(state_dir=state, source_sha=grant.source_sha, local_authorization=grant)
    request = {"schema_version": "A10ResearchRequest.v1", "job_id": grant.job_id,
               "source_sha": grant.source_sha, "objective": "Vietnam affiliate", "market": "VN",
               "locale": "vi-VN", "as_of": "2026-12-14T00:00:00Z", "lookback_days": 30, "topic": None,
               "allowed_effects": sorted(RESEARCH_REQUIRED_EFFECTS)}
    req, _ = owner.register_a10_research_request(
        request=request, a10_state_dir=a10, authorized_effects=RESEARCH_REQUIRED_EFFECTS,
    )
    job = a10 / request["job_id"]
    job.mkdir(exist_ok=True)
    (job / "research_request.json").write_bytes(canonical_bytes(request) + b"\n")
    reservation = "d" * 64
    args = dict(approval_sha256="b" * 64, native_run_sha256="c" * 64, reservation_id=reservation,
                product="fold-flat-laundry-rack", revalidate=lambda: None)
    payload = _m00_synthetic_research_payload()
    for source in payload["sources"]:
        source.update(geo="VN", locale="vi-VN")
    observation = _m00_mint_verified_research_observation(
        monkeypatch, request_sha256=req, payload=payload, reservation_id=reservation,
    )
    if first == "m00":
        monkeypatch.setattr(owner, "_research_receiver_now",
                            lambda: ReceiverTime.fromisoformat("2026-12-14T14:00:00+00:00"))
        receipt, duplicate = owner.accept_a10_research_result(req, observation=observation)
        assert not duplicate and receipt["outcome"] == "SELECT"
        with pytest.raises(OrchestrationError, match="A10_OWNER_ASSUMPTION_DOWNSTREAM_OCCUPIED"):
            owner._record_owner_assumption(req, **args)
        assert owner.inspect_a10_research(req) == (receipt, observation.assistant_bytes)
        assert not owner.inspect_late_m00_observed_only(req, reservation_id=reservation)
        # Prove the exact REAL-01 grant's ordinary M00->M05 outbox still
        # resumes through the incumbent route, not just other job IDs.
        ordinary, dispatch = owner.continue_a10_research(req)
        assert ordinary["reason"] == "A03_BRIEF_CREATED" and dispatch.status == "SUCCESS"
        recovered, = owner.resume_local()
        assert recovered.status == "SUCCESS" and recovered.completed == dispatch.completed
        return
    if first == "failed-claim":
        attempts = 0
        def guard():
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise OrchestrationError("SOURCE_DRIFT_TEST")
        with pytest.raises(OrchestrationError, match="SOURCE_DRIFT_TEST"):
            owner._record_owner_assumption(req, **(args | {"revalidate": guard}))
        with owner._read_database() as db:
            assert db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
        assert owner.inspect_a03_brain_request(req) == ("WAIT_M00_RECEIPT", None)
        return
    complete, repeated = owner._record_owner_assumption(req, **args)
    assert not repeated and owner._record_owner_assumption(req, **args) == (complete, True)
    with pytest.raises(OrchestrationError, match="A10_OWNER_ASSUMPTION_CONFLICT"):
        owner._record_owner_assumption(req, **(args | {"approval_sha256": "f" * 64}))
    assert owner.inspect_a03_brain_request(req) == ("NOT_OBSERVED", None)
    assert owner.resume_local() == ()
    assert complete.spec.provenance.actor_ref == "ai_commerce.hostops_v3.personal:_publish_project_issue_config"
    with pytest.raises(OrchestrationError, match="A10_OWNER_ASSUMPTION_AUTHORITY"):
        owner.dispatch_local(complete.spec.idempotency_key)
    with pytest.raises(OrchestrationError, match="A10_OWNER_ASSUMPTION_AUTHORITY"):
        owner._dispatch_owner_assumption(
            complete.spec.idempotency_key, approval_sha256=args["approval_sha256"],
            native_run_sha256="0"*64, revalidate=lambda: pytest.fail("wrong Run must not invoke guard"),
        )
    assert owner._dispatch_owner_assumption(
        complete.spec.idempotency_key, approval_sha256=args["approval_sha256"],
        native_run_sha256=args["native_run_sha256"], revalidate=lambda: None,
    ).status == "SUCCESS"
    status, task = owner.inspect_a03_brain_request(req)
    assert status == "A03_BRAIN_REQUEST_READY"
    assert owner.resume_local() == ()
    assert task.to_dict()["selection_provenance"] == "OWNER_ASSUMPTION"
    assert task.to_dict()["factual_status"] == "UNVERIFIED" and not task.to_dict()["evidence_refs"]
    assert discover_a03_brain_intakes(
        state_dir=state, a10_state_dir=a10, authorization_ref=grant.authorization_ref, source_sha=grant.source_sha,
        request_not_before="2026-12-13T00:00:00Z", a10_request_sha256=req,
    ) == ((req, task),)
    sentinel, duplicate = owner.accept_a10_research_result(req, observation=observation)
    assert not duplicate and sentinel == {"schema_version": "A10LateResearchObservedOnly.v1", "outcome": "SELECT"}
    assert owner.accept_a10_research_result(req, observation=observation) == (sentinel, True)
    assert owner.inspect_late_m00_observed_only(req, reservation_id=reservation)
    assert not (job / "research_receipt.json").exists()
    assert owner.inspect_a10_research(req) is None
    assert owner.continue_a10_research(req)[0]["reason"] == "A10_OWNER_ASSUMPTION_SELECTED"
    with owner._read_database() as db:
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM journal WHERE kind='A10LateResearchObservedOnly.v1'").fetchone()[0] == 1


# S2 direct M00: incumbent production owner; synthetic offline evidence only.
def _m00_direct_fixture(tmp_path, monkeypatch, *, job="direct-m00"):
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


def _m00_direct_write(tmp_path, req_sha, *, payload=None, binding=None):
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
    owner, request, args, key, scope = _m00_direct_fixture(tmp_path, monkeypatch)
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
    path, sha, raw = _m00_direct_write(tmp_path, key)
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
    owner, request, args, key, scope = _m00_direct_fixture(tmp_path, monkeypatch)
    path, sha, raw = _m00_direct_write(tmp_path, key)
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_RESPONSE_INVALID"):
        owner.accept_a10_direct_research_result(key, response_path=path, response_sha256="a"*64)
    _, other, _ = _m00_direct_write(tmp_path, key, binding="e"*64)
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
    _, conflicting, _ = _m00_direct_write(tmp_path, key, payload=_m00_synthetic_research_payload(selected="c_alpha"))
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_RESULT_CONFLICT"):
        owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=conflicting)
    assert owner.inspect_a10_research(key) == (receipt, raw)
    (args["state_dir"] / request["job_id"] / "research_response.json").write_bytes(b"{}")
    with pytest.raises(OrchestrationError):
        owner.inspect_a10_research(key)


@pytest.mark.parametrize("outcome", ["INSUFFICIENT_EVIDENCE", "NO_SUITABLE_OPPORTUNITY"])
def test_direct_terminal_no_a03_intake(tmp_path, monkeypatch, outcome):
    owner, request, args, key, scope = _m00_direct_fixture(tmp_path, monkeypatch)
    path, sha, _ = _m00_direct_write(tmp_path, key, payload=_m00_synthetic_research_payload(outcome=outcome))
    receipt, _ = owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha)
    result, dispatch = owner.continue_a10_research(key)
    assert receipt["outcome"] == outcome
    assert result["reason"] != "A03_BRIEF_CREATED"
    assert dispatch is None
    assert owner.inspect_a03_brain_request(key)[0] != "A03_BRAIN_REQUEST_READY"


def test_direct_trusted_owner_scope_and_historical_job_rejected(tmp_path, monkeypatch):
    from dataclasses import replace
    owner, request, args, key, scope = _m00_direct_fixture(tmp_path, monkeypatch)
    path, sha, _ = _m00_direct_write(tmp_path, key)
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
    owner, request, args, key, scope = _m00_direct_fixture(tmp_path, monkeypatch)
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
    path, sha, _ = _m00_direct_write(tmp_path, native_key)
    with pytest.raises(OrchestrationError, match="A10_RESEARCH_ORIGIN_MISMATCH"):
        native.accept_a10_direct_research_result(native_key, response_path=path, response_sha256=sha)
    assert native.inspect_a10_research(native_key) is None
    assert ProductionPipelineOrchestrator.discover_committed_a10_research(**scope)[0].request_sha256 == native_key
    assert ProductionPipelineOrchestrator.open_committed_a10_research(
        **scope, request_sha256=native_key, direct_research=True) is None
