"""Forward direct local lifecycle on the actual owner and incumbent outbox."""
from dataclasses import replace
from pathlib import Path
import json
import sqlite3

import pytest

from ai_commerce.production_orchestration import a03_brain_acceptance as acceptance
from ai_commerce.production_orchestration import direct_local_lifecycle as lane
from ai_commerce.production_orchestration.contracts import OrchestrationError, digest
from test_a03_brain_acceptance import direct, _body, _transfer
from test_a06_e01 import png
from test_a06_a03_package_bridge import _motion_clip


def prepare(direct, tmp_path, *, motion=False):
    owner, key, store, _, _ = direct
    task = acceptance.register_a03_direct_task(owner, key)
    accepted = acceptance.accept_a03_direct_result(owner, key, **_transfer(tmp_path, _body(task)))
    assert accepted.status == "R2_R3_DIRECT_OUTPUT_VERIFIED"
    package = json.loads(store._path("brain-production-packages", accepted.package_sha256).read_bytes())
    assets = {}
    # Media prepared only AFTER actual registered task and accepted plan.
    for i, scene in enumerate(package["spec"]["scenes"]):
        f = tmp_path / f"p5a-{i}.png"
        f.write_bytes(png(i * 30 + 20))
        assets[scene["scene_id"]] = {"path": str(f), "asset_origin": "SYNTHETIC_FIXTURE"}
    if motion:
        first = package["spec"]["scenes"][0]
        clip = _motion_clip(tmp_path / "forward-motion.mp4", fps=2, frames=int(first["duration_seconds"] * 2))
        assets[first["scene_id"]] = {"path": str(clip), "asset_origin": "SYNTHETIC_FIXTURE"}
    grants = tuple(replace(owner._grant(), route_id=route) for route in lane.ROUTES)
    return owner, key, assets, grants


def run(owner, key, assets, grants):
    return lane.run_direct_local_lifecycle(owner, key, grants=grants, scene_assets=assets,
                                          width=64, height=96, fps=2, silence=True,
                                          allow_motion=any(Path(v['path']).suffix == '.mp4' for v in assets.values()))


def rows(owner):
    with sqlite3.connect(owner._state_dir / "production.sqlite") as db:
        return db.execute("SELECT key,state,attempts,witness,dispatched FROM outbox ORDER BY rowid").fetchall()


def test_direct_three_edges_forward_exact_receipts_and_no_replay(direct, tmp_path, monkeypatch):
    owner, key, assets, grants = prepare(direct, tmp_path, motion=True)
    initial = rows(owner)
    assert len(initial) == 1 and initial[0][1] == "SUCCESS"
    result = run(owner, key, assets, grants)
    assert [r.status for r in result] == ["SUCCESS"] * 3
    assert result[0].receiver_receipt["a04_invoked"] is False
    assert result[1].receiver_receipt["generation_performed"] is False
    assert result[1].receiver_receipt["schema_version"] == "E01PackageManifest.v2"
    assert result[2].receiver_receipt["inspection"]["publication_authority"] == "NONE"
    for i, r in enumerate(result):
        assert r.event.receipt.consumer_executed is True
        h = r.completed.spec.direct_handoff
        assert h.route_id == lane.ROUTES[i]
        assert h.journey_id == owner._grant().journey_id and h.job_id == owner._grant().job_id
        if i:
            assert h.predecessor_receipt_sha256 == result[i-1].event.receipt_sha256
    before = rows(owner)
    assert len(before) == 4 and all(r[1:3] == ("SUCCESS", 1) for r in before)
    def forbidden(*args, **kwargs):
        pytest.fail("invoked local effect twice")
    monkeypatch.setattr(lane.bridge, "run_package", forbidden)
    monkeypatch.setattr(lane.assisted, "export_a03_package", forbidden)
    replay = run(owner, key, assets, grants)
    assert [r.event for r in replay] == [r.event for r in result]
    assert rows(owner) == before
    changed = next(iter(assets.values()))
    Path(changed["path"]).write_bytes(png(99))
    with pytest.raises(OrchestrationError, match="CONFLICT"):
        run(owner, key, assets, grants)
    assert rows(owner) == before


def test_direct_stale_grant_no_new_rows(direct, tmp_path):
    owner, key, assets, grants = prepare(direct, tmp_path)
    before = rows(owner)
    stale = (grants[0], replace(grants[1], authorization_ref="not-owner"), grants[2])
    with pytest.raises(OrchestrationError, match="DIRECT_LOCAL_GRANT_MISMATCH"):
        run(owner, key, assets, stale)
    assert rows(owner) == before


@pytest.mark.parametrize("after_effect", [False, True])
def test_direct_reserved_failure_stays_unknown_and_no_replay(direct, tmp_path, monkeypatch, after_effect):
    owner, key, assets, grants = prepare(direct, tmp_path)
    actual = lane.bridge.run_package
    calls = []
    def stopped(*args, **kwargs):
        calls.append(1)
        if after_effect:
            actual(*args, **kwargs)
        raise RuntimeError("interrupted")
    monkeypatch.setattr(lane.bridge, "run_package", stopped)
    result = run(owner, key, assets, grants)
    assert [r.status for r in result] == ["SUCCESS", "UNKNOWN"]
    assert calls == [1]
    before = rows(owner)
    assert len(before) == 3 and before[-1][1:3] == ("UNKNOWN", 1)
    assert [r.status for r in run(owner, key, assets, grants)] == ["SUCCESS", "UNKNOWN"]
    assert calls == [1] and rows(owner) == before


def test_foreign_predecessor_and_tampered_journal_fail_readback(direct, tmp_path, monkeypatch):
    owner, key, assets, grants = prepare(direct, tmp_path)
    result = run(owner, key, assets, grants)
    peer = lane._peer(owner, lane.ROUTES[1])
    completed = result[1].completed
    # Rehash a completely unrelated predecessor, even though it is a real prior
    # SUCCESS in the same database. It is A10, not the authorized A04 edge.
    foreign = rows(owner)[0][0]
    h = replace(completed.spec.direct_handoff, predecessor_key=foreign)
    spec = replace(completed.spec, direct_handoff=h, input_sha256=digest(h.to_dict()),
                   idempotency_key=digest({"handoff": h.to_dict(), "consumer": completed.spec.consumer_id,
                                           "output": h.producer_sha256}))
    forged = replace(completed, spec=spec, input_sha256=spec.input_sha256)
    with pytest.raises(OrchestrationError, match="DIRECT_PREDECESSOR_UNVERIFIED"):
        lane.verified_input(peer, forged)
    # A mutation of the exact previous receipt's durable journal cannot be
    # treated as proof to advance. No rerender of the already produced files.
    with sqlite3.connect(owner._state_dir / "production.sqlite") as db:
        db.execute("UPDATE journal SET body=? WHERE key=? AND kind=?",
                   ("{}", result[0].completed.spec.idempotency_key, "ProductionStageReceipt.v1"))
    def forbidden(*args, **kwargs):
        pytest.fail("tampered predecessor re-executed media")
    monkeypatch.setattr(lane.bridge, "run_package", forbidden)
    monkeypatch.setattr(lane.assisted, "export_a03_package", forbidden)
    with pytest.raises(OrchestrationError, match="DIRECT_PREDECESSOR_MISMATCH"):
        lane.verified_input(peer, completed)
    # Standalone final-route dispatch/resume must prove the whole chain,
    # not merely the still-valid immediate E01 result. No record repair.
    final = lane._peer(owner, lane.ROUTES[2])
    final_key = result[2].completed.spec.idempotency_key
    def snapshot():
        with sqlite3.connect(owner._state_dir / "production.sqlite") as db:
            return rows(owner), db.execute("SELECT * FROM journal ORDER BY seq").fetchall()
    prior = snapshot()
    with pytest.raises(OrchestrationError, match="DIRECT_PREDECESSOR_MISMATCH"):
        final.dispatch_local(final_key)
    with pytest.raises(OrchestrationError, match="DIRECT_PREDECESSOR_MISMATCH"):
        final.resume_local()
    assert snapshot() == prior


def test_direct_own_completed_journal_tamper_rejects_no_mutation(direct, tmp_path, monkeypatch):
    owner, key, assets, grants = prepare(direct, tmp_path)
    result = run(owner, key, assets, grants)
    final = lane._peer(owner, lane.ROUTES[2])
    final_key = result[2].completed.spec.idempotency_key
    with sqlite3.connect(owner._state_dir / "production.sqlite") as db:
        db.execute("UPDATE journal SET body=? WHERE key=? AND kind=?",
                   ("{}", final_key, "ProductionStageCompleted.v1"))
    before = rows(owner)
    def forbidden(*args, **kwargs):
        pytest.fail("tampered completion replayed")
    monkeypatch.setattr(lane.assisted, "export_a03_package", forbidden)
    with pytest.raises(OrchestrationError, match="DIRECT_COMPLETED_JOURNAL_MISMATCH"):
        final.dispatch_local(final_key)
    assert rows(owner) == before


def test_direct_after_witness_before_receipt_readback_resumes(direct, tmp_path, monkeypatch):
    owner, key, assets, grants = prepare(direct, tmp_path)
    actual = lane.readback
    calls = []
    def interrupted(o, c):
        if c.spec.direct_handoff.route_id == lane.ROUTES[1] and not calls:
            calls.append(1)
            raise OrchestrationError("TEST_READBACK_INTERRUPTED")
        return actual(o, c)
    monkeypatch.setattr(lane, "readback", interrupted)
    with pytest.raises(OrchestrationError, match="TEST_READBACK_INTERRUPTED"):
        run(owner, key, assets, grants)
    before = rows(owner)
    assert len(before) == 3 and before[-1][1] == "RUNNING" and before[-1][3] is not None
    def forbidden(*args, **kwargs):
        pytest.fail("witnessed render replayed")
    monkeypatch.setattr(lane.bridge, "run_package", forbidden)
    monkeypatch.setattr(lane, "readback", actual)
    result = run(owner, key, assets, grants)
    assert [x.status for x in result] == ["SUCCESS"] * 3
    assert len(rows(owner)) == 4 and all(row[1:3] == ("SUCCESS", 1) for row in rows(owner))

@pytest.mark.parametrize("after_effect", [False, True])
def test_direct_interrupted_process_reservation_expires_unknown(direct, tmp_path, monkeypatch, after_effect):
    import time
    owner, key, assets, grants = prepare(direct, tmp_path)
    actual = lane.bridge.run_package
    calls = []

    class SimulatedProcessStop(BaseException):
        pass

    def stop(*args, **kwargs):
        calls.append(1)
        if after_effect:
            actual(*args, **kwargs)
        raise SimulatedProcessStop()

    monkeypatch.setattr(lane.bridge, "run_package", stop)
    with pytest.raises(SimulatedProcessStop):
        run(owner, key, assets, grants)
    assert rows(owner)[-1][1:3] == ("RUNNING", 1)
    assert [r.status for r in run(owner, key, assets, grants)] == ["SUCCESS", "RUNNING"]
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 301)
    assert [r.status for r in run(owner, key, assets, grants)] == ["SUCCESS", "UNKNOWN"]
    assert calls == [1] and rows(owner)[-1][1:3] == ("UNKNOWN", 1)

def test_direct_owner_manifest_registers_new_source_test_and_existing_consumer():
    from ai_commerce.engineering.impact_v21 import validate_component_onboarding_manifest
    from ai_commerce.engineering.minimum_test import TestGroup, approved_groups
    root = Path(__file__).resolve().parents[1]
    path = "work_items/mt01-components/direct-local-lifecycle.json"
    manifest = json.loads((root / path).read_bytes())
    incumbent_path = "work_items/mt01-components/production-orchestration.json"
    incumbent = json.loads((root / incumbent_path).read_bytes())
    assert manifest["sources"] == ["src/ai_commerce/production_orchestration/direct_local_lifecycle.py"]
    assert manifest["tests"] == ["tests/test_direct_local_lifecycle.py"]
    assert manifest["consumers"] == ["src/ai_commerce/production_orchestration/orchestrator.py"]
    assert set(manifest["consumers"]) <= set(incumbent["sources"])
    groups = (*approved_groups(), TestGroup(incumbent["component"], tuple(incumbent["tests"]),
              tuple(incumbent["acs"]), tuple(incumbent["sources"]),
              tuple(incumbent["consumers"]), (incumbent_path,)))
    changed = (*manifest["sources"], *manifest["tests"], path)
    baseline = tuple(p for g in groups for p in (*g.paths, *g.tests, *g.consumers, *g.contracts))
    result = validate_component_onboarding_manifest(manifest, manifest_path=path,
        changed_paths=changed, base_paths=baseline, existing_groups=groups,
        allowed_paths=changed, root=root)
    assert result["status"] == "VALIDATED_DATA_ONLY_NOT_VERIFICATION_PASS"
