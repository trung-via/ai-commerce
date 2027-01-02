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


def prepare(direct, tmp_path, *, motion=False, static=False):
    owner, key, store, _, _ = direct
    task = acceptance.register_a03_direct_task(owner, key)
    body = _body(task)
    if static:
        # An intentionally static fictional editorial treatment is a valid
        # creative choice; this fixture does not represent physical efficacy.
        body["r2"]["select"]["rationale"] = "Intentional still composition and readable contrast"
        plan = body["r3"]["production_spec"]
        plan["narrative_intention"] = "Intentional still editorial composition, no performed action"
        for scene in plan["scenes"]:
            scene.update(state_s0="Uncaptioned still composition",
                         action="Show the still with an editorial caption",
                         state_s1="Still composition with a readable caption")
            scene["camera"]["movement"] = "static tripod"
    accepted = acceptance.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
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


def q2_fixture(owner, key, spec, note, *, mode="ACTION_LED"):
    # Synthetic critic opinion to exercise the actual callback contract, not
    # an artistic grade for these fixtures or an authenticated external review.
    _, pkg, accepted, _ = lane._source(owner, key)
    package = json.loads(pkg.read_bytes())
    scenes = [scene.scene_id for scene in spec.scenes]
    reasons = {
        "source_product_truth": "Fixture scope: no real product or customer claim.",
        "hook_and_script": "The opening fixture identifies the editorial question.",
        "objective_action_or_information_payoff": "Compare the declared entry and visible result.",
        "shot_progression_and_artistry": "The two authored scene compositions have separate roles.",
        "feasible_assets_timeline_audio": "The fixture builder and media clock support both scenes.",
    }
    return {
        "schema_version": lane.Q2_PREFLIGHT_SCHEMA,
        "spec_sha256": digest(spec.to_dict()),
        "package_sha256": accepted.package_sha256,
        "product_advisory_sha256": digest(package["product_advisory"]) if "product_advisory" in package else None,
        "objective_mode": mode,
        "objective_reason": "Fixture: evaluate the selected declared objective, not an external model.",
        "criteria": {criterion: {"score": 1.6, "status": "MET", "reason": reasons[criterion],
            "evidence": ["Synthetic test: " + reasons[criterion]], "scene_refs": scenes}
            for criterion in lane.Q2_CRITERIA},
        "unresolved_issues": [],
        "scene_notes": {scene: note for scene in scenes},
    }


def rows(owner):
    with sqlite3.connect(owner._state_dir / "production.sqlite") as db:
        return db.execute("SELECT key,state,attempts,witness,dispatched FROM outbox ORDER BY rowid").fetchall()


@pytest.mark.parametrize("question,item,support", [
    ("Thẻ và tấm lót có đi cùng nhau so với mép bàn?", "thẻ", "tấm lót"),
    ("Cuộn chỉ và khay có đi cùng nhau so với mép bàn?", "cuộn chỉ", "khay"),
])
@pytest.mark.parametrize("mode", ["clear", "hidden_edge", "hidden_dot", "pan", "slide", "broken",
                                  "different", "spoiled", "unknown_prediction", "another_cause",
                                  "drift", "no_spacing"])
def test_context_reveal_delivery(direct, tmp_path, question, item, support, mode):
    from ai_commerce.creative.brain_aggregate import SceneStudy, context_readings, with_context_reveal
    from ai_commerce.creative.models import ProductionPackageSpec
    from test_a03_brain_aggregate import wire
    from test_a03_upgrade_v11 import production_spec_payload

    owner, key, store, _, _ = direct
    task = acceptance.register_a03_direct_task(owner, key)
    study = SceneStudy.select(task, lesson="AC5-17.v1", question=question,
                              fit_reason="Cận vật không phân biệt được chuyển động của máy, vật và nền đỡ")
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    for draft, title in zip(body["r2"]["explore"], ("Nêu đáp án", "Theo vật qua hai cỡ cảnh")):
        draft.update(title=title, premise=question, visual_direction=title)
    body["r2"]["critique"][0]["text"] = "Thiếu chứng cứ"
    body["r2"]["critique"][1]["text"] = "Có thể nhầm do máy lia"
    body["r2"]["select"]["rationale"] = "Cắt sang gương mặt"
    body["r2"]["develop"]["edits"] = {"title": question}
    plan = production_spec_payload(silent=True).to_dict()
    plan.update(narrative_intention=question, visual_style="Tối giản", lighting_direction="Hắt mềm",
                physics_invariants=["Mặt bàn cố định"], temporal_invariants=["Giữ cùng trục nhìn"],
                creative_freedoms=["Màu nền"])
    intention = f"Theo {item} có vạch đỏ sang trái"
    for i, (a, b, c) in enumerate(((f"{item} bên phải", intention, f"{item} ở giữa"),
                                   ("Cận người xem", "Nhìn xuống", "Gật đầu"))):
        plan["scenes"][i].update(duration_seconds=2, state_s0=a, action=b, state_s1=c,
                                lighting="Hắt mềm", visual_style="Tối giản",
                                camera=dict(framing=(f"Cận {item}", "Cận mặt")[i], lens="50mm", movement="Tĩnh"))
    if mode == "spoiled":
        plan["scenes"][0]["camera"]["framing"] = "Thấy mép bàn cố định và chấm cùng đi với vạch"
    plan["transitions"][0].update(kind="cut", notes="Cắt theo hướng nhìn")
    plan["script"][0]["delivery_notes"] = "Im lặng. " + intention
    plan["script"][1]["delivery_notes"] = "Im lặng. Gật đầu"
    plan["qa_expectations"][0].update(criterion=intention, target="scene:s1", verification_method="Xem s1")
    body["r3"].update(production_spec=plan, hypotheses=["Cắt sang gương mặt"])
    baseline = wire(body)
    old = ProductionPackageSpec.from_dict(plan)
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"] = [study.rationale]
    # Moves left in frame: red stripe on item, table edge, dot on support.
    # Last question: constant horizontal separation of stripe and dot?
    predictions = {"together": (True, False, True, True), "pan": (True, True, True, True),
                   "slide": (True, False, False, False), "still": (False, False, False, True),
                   "drift": (True, False, True, False)}
    detail = [True, None, None, None]
    wide = [True, False, True, True]
    change = {
        "clear": "Mép bàn đứng yên, chấm và vạch đi trái cách nhau một ô",
        "hidden_edge": "Cắt mất mép bàn",
        "hidden_dot": "Tay che chấm",
        "drift": "Cùng hướng nhưng khoảng cách tăng",
        "no_spacing": "Chỉ biết cùng hướng, chưa đo khoảng cách",
        "pan": "Mép bàn cũng chạy sang trái",
        "slide": "Chấm đứng yên",
        "broken": "Vạch dừng trong khi chấm đi",
        "different": "Khuất vạch đỏ",
        "spoiled": "Cả ba dấu đã rõ từ đầu",
        "unknown_prediction": "Chưa biết chấm có đi cùng vạch",
        "another_cause": "Trong phản chiếu, hai dấu cùng dịch nhưng vật thật đứng yên",
    }[mode]
    if mode == "hidden_edge":
        wide[1] = None
    elif mode == "hidden_dot":
        wide[2:] = [None, None]
    elif mode == "pan":
        wide[1] = True
    elif mode == "slide":
        wide[2:] = [False, False]
    elif mode == "broken":
        wide[0] = False
    elif mode == "different":
        wide[0] = wide[3] = None
    elif mode == "drift":
        wide[3] = False
    elif mode == "no_spacing":
        wide[3] = None
    elif mode == "spoiled":
        detail = wide.copy()
    elif mode == "unknown_prediction":
        predictions["together"] = (True, False, True, None)
    elif mode == "another_cause":
        predictions["reflection"] = predictions["together"]
    action = f"Giữ {item} và {support} trong hình. " + change
    cue = "Im lặng. " + action
    criterion = f"Vạch trên {item} và chấm trên {support} cách nhau một ô khi sang trái so với mép bàn cố định"
    plan["scenes"][1].update(state_s0=f"{item} ở giữa", action=action, state_s1=f"{item} sang bên trái",
                             camera=dict(framing="Toàn mặt bàn", lens="35mm", movement="Tĩnh"))
    plan["transitions"][0]["notes"] = "Giữ hướng trái qua điểm cắt và dấu nhận dạng"
    plan["script"][1]["delivery_notes"] = cue
    plan["qa_expectations"].append(dict(check_id="context2", target="scene:s2", criterion=criterion,
        verification_method="So hai mốc với vạch, kiểm đúng vật qua điểm cắt",
        claim_authority="HYPOTHESIS", verification_status="UNVERIFIED"))
    notes = {"s1": intention, "s2": criterion}

    def critique(spec):
        if spec.script[1].delivery_notes != cue or spec.scenes[1].action != action:
            return None
        return notes

    card = dict(detail_id="s1", wide_id="s2", check_id="context2", detail=detail, wide=wide,
                predictions=predictions, intended="together")
    guarded = with_context_reveal(critique, **card)
    review = study.preflight(task, baseline=baseline, candidate=wire(body), scene_id="s2", critique=guarded)
    current = ProductionPackageSpec.from_dict(plan)
    expected = notes if mode == "clear" else None
    assert review(old) is None and review(current) == expected and critique(current) == notes
    if mode == "clear":
        before, after = context_readings(predictions, detail, wide)
        assert before == ("together", "pan", "slide", "drift") and after == ("together",)
        for change_id in (dict(check_id="qa1"), dict(detail_id="missing"), dict(wide_id="missing")):
            assert with_context_reveal(critique, **dict(card, **change_id))(current) is None
        assert with_context_reveal(lambda spec: None, **card)(current) is None
        from itertools import product

        for observed in product((False, None, True), repeat=4):
            verdict = with_context_reveal(critique, **dict(card, wide=observed))(current)
            assert verdict == (notes if observed == (True, False, True, True) else None)
        wide[1] = None
        assert with_context_reveal(critique, **card)(current) is None and review(current) == notes
    first, second = current.scenes
    accepted = acceptance.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    status, readback, receipt = acceptance.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == accepted
    assert not receipt["a04_invoked"] and receipt["package_sha256"] == accepted.package_sha256
    package = store._read("brain-production-packages", accepted.package_sha256)
    assert package["r2_receipt_sha256"] == accepted.r2_sha256 and package["spec"] == plan
    assert study.rationale in package["hypotheses"]
    loaded = ProductionPackageSpec.from_dict(package["spec"])
    assert review(loaded) == expected
    timeline = lane.bridge._timeline(loaded, 24)
    assert timeline[0]["duration_frames"] == timeline[1]["start_frame"] == 48
    assert timeline[1]["script_segments"][0]["delivery_notes"] == cue
    if mode == "clear":
        # Same timing and script with a foreign visual must not inherit this review.
        other = replace(first, state_s1="Vật đã bị thay")
        swapped = replace(loaded, scenes=(other, loaded.scenes[1]))
        assert lane.bridge._timeline(swapped, 24) == timeline
        assert review(swapped) is None

    class InputObserved(Exception):
        pass

    seen = []

    def observe(scene, lines, note, folder):
        assert lines == tuple(s for s in current.script if s.scene_id == scene.scene_id)
        seen.append(scene.scene_id)
        if scene == first:
            assert note == intention and lines[0].delivery_notes == "Im lặng. " + intention
            return {"path": str(folder / "unused.png")}
        assert seen == ["s1", "s2"] and scene == second and note == criterion and lines[0].delivery_notes == cue
        raise InputObserved

    grants = tuple(replace(owner._grant(), route_id=route) for route in lane.ROUTES)
    if expected is None:
        with pytest.raises(OrchestrationError, match="DIRECT_SCRIPT_REVISE"):
            lane.run_direct_local_lifecycle(owner, key, grants=grants, width=720, height=1280, fps=24,
                                            critique=review, build_scene=observe)
        assert not seen and not (lane._root(owner, key) / "scenes").exists()
        return
    with pytest.raises(InputObserved):
        lane.run_direct_local_lifecycle(owner, key, grants=grants, width=720, height=1280, fps=24,
                                        critique=review, build_scene=observe)


def test_context_readings_unknowns():
    from itertools import product
    from ai_commerce.creative.brain_aggregate import CreativeValidationError, context_readings

    options = list(product((None, True, False), repeat=2))
    concrete = list(product((True, False), repeat=2))

    def completions(row):
        return {v for v in concrete if all(x is None or x == y for x, y in zip(row, v))}

    for a, b, detail, wide in product(options, repeat=4):
        predictions = {"a": a, "b": b}
        before, after = context_readings(predictions, detail, wide)
        allowed = completions(detail)
        assert before == tuple(k for k, v in predictions.items() if allowed & completions(v))
        assert after == tuple(k for k, v in predictions.items() if allowed & completions(v) & completions(wide))
    for invalid in ([], [True], [False, 0], [None, "no"]):
        with pytest.raises(CreativeValidationError):
            context_readings(predictions, detail, invalid)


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

def test_direct_late_original_witness_after_expired_reader(direct, tmp_path, monkeypatch):
    """A slow original local render may finish after a reader sees UNKNOWN.

    Do not replay the effect; the incumbent original verified witness closes it.
    The temporary motion fixture is independent of any failed real media work.
    """
    import time
    owner, key, assets, grants = prepare(direct, tmp_path, motion=True)
    actual = lane.bridge.run_package
    calls = []
    def slow_original(*args, **kwargs):
        calls.append(1)
        now = time.time()
        with monkeypatch.context() as expired:
            expired.setattr(time, "time", lambda: now + 301)
            observed = run(owner, key, assets, grants)
            assert [r.status for r in observed] == ["SUCCESS", "UNKNOWN"]
            assert rows(owner)[-1][1:4] == ("UNKNOWN", 1, None)
            assert calls == [1]
        return actual(*args, **kwargs)
    monkeypatch.setattr(lane.bridge, "run_package", slow_original)
    completed = run(owner, key, assets, grants)
    assert [r.status for r in completed] == ["SUCCESS"] * 3
    assert completed[1].receiver_receipt["schema_version"] == "E01PackageManifest.v2"
    before = rows(owner)
    assert len(before) == 4 and all(r[1:3] == ("SUCCESS", 1) for r in before)
    assert calls == [1]
    again = run(owner, key, assets, grants)
    assert [r.event for r in again] == [r.event for r in completed]
    assert calls == [1] and rows(owner) == before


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


def test_owner_product_advisory_editorial_forward_and_portable_rejection(tmp_path, monkeypatch):
    from ai_commerce.product import build_evidence_pack, write_evidence_pack
    from ai_commerce.product.pack import project_product_advisory
    from ai_commerce.production_orchestration.contracts import LocalAuthorization, bytes_digest
    from ai_commerce.production_orchestration.orchestrator import ProductionPipelineOrchestrator
    from ai_commerce.creative.brain_aggregate import direct_a03_inputs
    from ai_commerce.opportunity.bridge.cli import run_automation
    from ai_commerce.core.provenance import canonical_bytes
    from ai_commerce.affiliate_release.evidence_pack import build_affiliate_release_pack
    from test_a03_brain_aggregate import make
    from test_a12_integration import _sample_snapshot, CAPTURE
    from test_a13_evidence_pack import standard_bundle

    snapshot = _sample_snapshot(tmp_path, synthetic=True)
    pack = build_evidence_pack(snapshot, ordinal=1, as_of=CAPTURE, generated_at=CAPTURE)
    other = build_evidence_pack(snapshot, ordinal=2, as_of=CAPTURE, generated_at=CAPTURE)
    pack_path, other_path = tmp_path / "a12.json", tmp_path / "other-a12.json"
    write_evidence_pack(pack_path, pack)
    write_evidence_pack(other_path, other)
    raw = pack_path.read_bytes()
    advisory = project_product_advisory(raw)
    assert advisory["subject"]["synthetic"] is True
    product = pack.listing["title"] + " (blue, size L; synthetic fixture)"
    editorial = {"title": "Áo xanh: góc nhìn minh họa", "caption": "Bản nháp tiếng Việt.\nKhông phải kiểm nghiệm sản phẩm.",
                 "hashtags": ["minhhọa", "thietke"]}
    source = "3" * 40
    grant = LocalAuthorization(journey_id="journey:editorial", cycle_id="direct", job_id="editorial-fixture",
                               source_sha=source, authorization_ref="synthetic-owner-approval")
    owner = ProductionPipelineOrchestrator(state_dir=tmp_path / "prod", source_sha=source, local_authorization=grant)
    effects = ("IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF")
    req = dict(schema_version="A10ResearchRequest.v1", job_id=grant.job_id, source_sha=source,
               objective="Synthetic editorial preview only", market="VN", locale="vi-VN", as_of=CAPTURE,
               lookback_days=30, topic="owner-assumption:" + product, allowed_effects=list(effects))
    pending = run_automation(req, base_dir=tmp_path / "a10", source_sha=source, state_dir=tmp_path / "a10",
                             mode="brain-research", permissions=effects, production=owner, direct_research=True)
    key = pending["research_request_sha256"]
    args = dict(product=product, owner_editorial=editorial, product_evidence_path=pack_path,
                product_evidence_sha256=bytes_digest(raw), product_evidence_id=pack.pack_id, product_subject=pack.subject)
    for bad in ({"product_evidence_sha256": "0"*64}, {"product_evidence_id": other.pack_id},
                {"product_evidence_path": other_path}, {"product_subject": other.subject},
                {"product_subject": {**pack.subject, "ordinal": True}}, {"product_evidence_id": None},
                {"owner_editorial": {**editorial, "hashtags": ["#unescaped"]}}):
        with pytest.raises(ValueError):
            owner.select_direct_owner_assumption(key, **(args | bad))
    assert rows(owner) == [] and not owner._product_advisory_path(bytes_digest(raw)).exists()
    assert owner.select_direct_owner_assumption(key, **args).status == "SUCCESS"
    assert owner.select_direct_owner_assumption(key, **args).status == "SUCCESS"
    with pytest.raises(OrchestrationError, match="ASSUMPTION_CONFLICT"):
        owner.select_direct_owner_assumption(key, **(args | {"owner_editorial": {**editorial, "title": "Changed draft"}}))
    stored = owner._product_advisory_path(bytes_digest(raw))
    assert stored.read_bytes() == raw
    # The original caller path may disappear; exact authorized custody persists.
    pack_path.unlink()
    task = acceptance.register_a03_direct_task(owner, key)
    brief = task["request"]["brief"]
    assert brief["owner_editorial"] == editorial and brief["product_advisory"] == advisory
    assert brief["source_refs"] == task["request"]["evidence_refs"] == [] and brief["product_ref"] is None
    body = make()
    inputs = direct_a03_inputs(task)
    body.update({k: inputs[k] for k in ("request_sha256", "reservation_id", "correlation_id")})
    for draft in body["r2"]["explore"]:
        draft["source_refs"] = []
    body["r3"]["evidence_refs"] = []
    body["r3"]["production_spec"]["attributions"] = []
    accepted = acceptance.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    assert accepted.status == "R2_R3_DIRECT_OUTPUT_VERIFIED"
    store, _ = acceptance._direct_store(owner, key)
    package_raw = store._path("brain-production-packages", accepted.package_sha256).read_bytes()
    package = json.loads(package_raw)
    assert package["owner_editorial"] == editorial and package["product_advisory"] == advisory
    assert package["evidence_refs"] == [] and package["rights_status"] == "UNKNOWN"
    assets = {}
    for i, scene in enumerate(package["spec"]["scenes"]):
        f = tmp_path / f"editorial-{i}.png"
        f.write_bytes(png(i*30 + 20))
        assets[scene["scene_id"]] = {"path": str(f), "asset_origin": "SYNTHETIC_FIXTURE"}
    grants = tuple(replace(grant, route_id=route) for route in lane.ROUTES)
    stored.write_bytes(other.to_bytes())
    assert acceptance.inspect_a04_direct_readiness(owner, key)[0] == "HOLD_A04_DIRECT_PACKAGE_UNVERIFIED"
    stored.write_bytes(raw)
    initial = rows(owner)
    for foreign_pin in (None, "0"*64, advisory["pack_sha256"]):
        def wrong_product(spec):
            report = q2_fixture(owner, key, spec, "Synthetic editorial test")
            assert report["product_advisory_sha256"] == digest(advisory)
            report["product_advisory_sha256"] = foreign_pin
            return report
        with pytest.raises(OrchestrationError, match="DIRECT_SCRIPT_REVISE"):
            lane.run_direct_local_lifecycle(owner, key, grants=grants, width=64, height=96,
                fps=2, critique=wrong_product, build_scene=lambda *a: pytest.fail("foreign product built"))
        assert rows(owner) == initial
        assert not (lane._root(owner, key) / "scenes").exists()
    result = run(owner, key, assets, grants)
    assert [r.status for r in result] == ["SUCCESS"]*3
    location = lane._root(owner, key)
    e01, a08 = location / "e01", location / "a08"
    assert (e01 / "custody" / lane.bridge.PACKAGE).read_bytes() == package_raw
    output = lane.assisted.inspect_a03_package(a08, source=e01, direct_owner=owner)
    assert output["product_advisory"] == advisory and output["product_ref"] is None
    assert {k: output[k] for k in editorial} == editorial
    assert output["editorial_metadata_origin"] == "OWNER_DRAFT"
    assert output["files"][lane.assisted.PRODUCT_ADVISORY] == bytes_digest(raw)
    assert (a08 / lane.assisted.PRODUCT_ADVISORY).read_bytes() == raw
    assert output["rights_status"] == "UNKNOWN" and output["factual_status"] == "UNVERIFIED"
    assert output["publication_status"] == "NOT_ATTEMPTED" and output["inspection"]["publication_authority"] == "NONE"
    assert (a08 / "caption.txt").read_bytes() == editorial["caption"].encode()
    assert (a08 / "hashtags.txt").read_bytes() == "#minhhọa\n#thietke\n".encode()
    before = rows(owner)
    with monkeypatch.context() as guarded:
        def forbidden(*a, **k): pytest.fail("direct replay invoked an effect")
        guarded.setattr(lane.bridge, "run_package", forbidden)
        guarded.setattr(lane.assisted, "export_a03_package", forbidden)
        assert [r.event for r in run(owner, key, assets, grants)] == [r.event for r in result]
    assert before == rows(owner)
    # Portable local bytes do not become A13 commerce evidence.
    release = build_affiliate_release_pack(**standard_bundle(distribution_package=a08))
    assert release.state == "HOLD" and release.components["distribution_handoff"]["reason_codes"] == [
        "A03_PREVIEW_NOT_AFFILIATE_RELEASE_ELIGIBLE", "A03_PREVIEW_PORTABLE_INTEGRITY_ONLY"]
    assert not any(ref["kind"] == "A08_DISTRIBUTION_PACKAGE" for ref in release.evidence_refs)
    advisory_file = a08 / lane.assisted.PRODUCT_ADVISORY
    advisory_file.write_bytes(other.to_bytes())
    with pytest.raises(lane.assisted.DistributionError): lane.assisted.inspect_a03_package(a08)
    advisory_file.write_bytes(raw)
    record_path = a08 / "package.json"
    original = record_path.read_bytes()
    altered = json.loads(original)
    altered["product_ref"] = pack.subject["product_id"]
    altered.pop("package_id"); altered.pop("package_sha256")
    record_path.write_bytes(canonical_bytes(lane.assisted._record(altered)))
    with pytest.raises(lane.assisted.DistributionError): lane.assisted.inspect_a03_package(a08)
    record_path.write_bytes(original)
    # Self-sealing changed draft text and its file hash cannot replace the
    # exact frozen source package editorial metadata.
    changed_record = json.loads(original)
    caption_path = a08 / "caption.txt"
    caption_original = caption_path.read_bytes()
    caption_path.write_bytes(b"Changed draft")
    changed_record["caption"] = "Changed draft"
    changed_record["files"]["caption.txt"] = bytes_digest(caption_path.read_bytes())
    changed_record.pop("package_id"); changed_record.pop("package_sha256")
    record_path.write_bytes(canonical_bytes(lane.assisted._record(changed_record)))
    with pytest.raises(lane.assisted.DistributionError): lane.assisted.inspect_a03_package(a08)
    caption_path.write_bytes(caption_original)
    record_path.write_bytes(original)
    stored.unlink()
    assert lane.assisted.inspect_a03_package(a08)["inspection"]["scope"] == "BYTE_INTEGRITY_ONLY"
    with pytest.raises(lane.assisted.DistributionError):
        lane.assisted.inspect_a03_package(a08, source=e01, direct_owner=owner)
    stored.write_bytes(raw)
    assert lane.assisted.inspect_a03_package(a08, source=e01, direct_owner=owner) == output


@pytest.mark.parametrize("with_metadata", [False, True])
def test_owner_editorial_without_product_advisory_preserves_optional_preview(tmp_path, monkeypatch, with_metadata):
    from ai_commerce.production_orchestration.contracts import LocalAuthorization
    from ai_commerce.production_orchestration.orchestrator import ProductionPipelineOrchestrator
    from ai_commerce.creative.brain_aggregate import direct_a03_inputs
    from ai_commerce.opportunity.bridge.cli import run_automation
    from test_a03_brain_aggregate import make
    source = "3"*40
    grant = LocalAuthorization(journey_id="journey:editorial-only", cycle_id="direct", job_id="draft-fixture",
                               source_sha=source, authorization_ref="synthetic-owner-approval")
    owner = ProductionPipelineOrchestrator(state_dir=tmp_path / "prod", source_sha=source, local_authorization=grant)
    effects = ("IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF")
    req = dict(schema_version="A10ResearchRequest.v1", job_id=grant.job_id, source_sha=source,
               objective="Synthetic freeform draft", market="VN", locale="vi-VN", as_of="2026-12-14T00:00:00Z",
               lookback_days=30, topic=None, allowed_effects=list(effects))
    pending = run_automation(req, base_dir=tmp_path / "a10", source_sha=source, state_dir=tmp_path / "a10",
                             mode="brain-research", permissions=effects, production=owner, direct_research=True)
    key = pending["research_request_sha256"]
    draft = {"title": "Bản nháp", "caption": "Không có listing", "hashtags": []}
    args = {"owner_editorial": draft} if with_metadata else {}
    assert owner.select_direct_owner_assumption(key, product="generic-cable-clip", **args).status == "SUCCESS"
    task = acceptance.register_a03_direct_task(owner, key)
    assert "product_advisory" not in task["request"]["brief"]
    body = make()
    inputs = direct_a03_inputs(task)
    body.update({k: inputs[k] for k in ("request_sha256", "reservation_id", "correlation_id")})
    for item in body["r2"]["explore"]:
        item["source_refs"] = []
    body["r3"]["evidence_refs"] = []
    body["r3"]["production_spec"]["attributions"] = []
    accepted = acceptance.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    assert accepted.status == "R2_R3_DIRECT_OUTPUT_VERIFIED"
    store, _ = acceptance._direct_store(owner, key)
    package = json.loads(store._path("brain-production-packages", accepted.package_sha256).read_bytes())
    assert ("owner_editorial" in package) is with_metadata
    assets = {}
    for i, scene in enumerate(package["spec"]["scenes"]):
        f = tmp_path / f"draft-{i}.png"
        f.write_bytes(png(i*25 + 20))
        assets[scene["scene_id"]] = {"path": str(f), "asset_origin": "SYNTHETIC_FIXTURE"}
    grants = tuple(replace(grant, route_id=route) for route in lane.ROUTES)
    assert [r.status for r in run(owner, key, assets, grants)] == ["SUCCESS"]*3
    root = lane._root(owner, key)
    output = lane.assisted.inspect_a03_package(root / "a08", source=root / "e01", direct_owner=owner)
    assert output["product_ref"] is None and "product_advisory" not in output
    assert lane.assisted.PRODUCT_ADVISORY not in output["files"]
    expected = draft if with_metadata else {"title": lane.assisted.TITLE, "caption": lane.assisted.CAPTION, "hashtags": []}
    assert {k: output[k] for k in expected} == expected
    assert ("editorial_metadata_origin" in output) is with_metadata
    assert output["publication_status"] == "NOT_ATTEMPTED"


def test_script_first_direct_order_and_resume(direct, tmp_path):
    owner, key, assets, grants = prepare(direct, tmp_path)
    imported = {k: dict(v, asset_origin="LOCAL_IMPORTED_PREVIEW") for k, v in assets.items()}
    with pytest.raises(OrchestrationError, match="DIRECT_SCRIPT_FIRST_REQUIRED"):
        run(owner, key, imported, grants)
    events = []

    def review(spec):
        events.append("critique")
        return q2_fixture(owner, key, spec, "Show thumb contact and matching horizontal scroll")

    def build(scene, lines, note, folder):
        assert events[0] == "critique" and "contact" in note
        assert all(line.scene_id == scene.scene_id for line in lines)
        events.append(scene.scene_id)
        target = folder / "scene.png"
        target.write_bytes(png(30 * len(events)))
        return {"path": str(target), "asset_origin": "SYNTHETIC_FIXTURE"}

    def fresh(critique):
        return lane.run_direct_local_lifecycle(owner, key, grants=grants, width=64, height=96,
                                               fps=2, critique=critique, build_scene=build)

    with pytest.raises(OrchestrationError, match="DIRECT_SCRIPT_REVISE"):
        fresh(lambda spec: {})
    assert events == []
    result = fresh(review)
    assert [r.status for r in result] == ["SUCCESS"] * 3
    assert events == ["critique", *assets]
    assert [r.event for r in fresh(review)] == [r.event for r in result]
    assert events == ["critique", *assets]

    # Review the original build only. Frame 9 at 2 fps starts the second scene.
    from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
    from ai_commerce.creative.brain_aggregate import CreativeValidationError, direct_scene_at_frame

    root = lane._root(owner, key) / "e01"
    manifest = json.loads((root / "custody" / lane.bridge.MANIFEST).read_bytes())
    readiness = acceptance.inspect_a04_direct_readiness(owner, key)[2]
    args = dict(original=(tmp_path / "creative-transfer.json").read_bytes(),
                readiness=readiness, manifest=manifest,
                video_sha256=sha256_bytes((root / "video.mp4").read_bytes()))
    for index, expected, offset in ((0, "s1", 0), (8, "s1", 8), (9, "s2", 0), (20, "s2", 11)):
        shot, local_frame, lines, checks = direct_scene_at_frame(**args, frame_index=index)
        assert (shot.scene_id, local_frame) == (expected, offset)
        assert lines and all(line.scene_id == expected for line in lines)
        if expected == "s1":
            assert checks and all(q.target == "scene:s1" and q.verification_status == "UNVERIFIED"
                                  for q in checks)
    for change in ({"original": args["original"] + b" "}, {"video_sha256": "0" * 64},
                   {"frame_index": -1}, {"frame_index": True}, {"frame_index": 21}):
        with pytest.raises(CreativeValidationError):
            direct_scene_at_frame(**{**args, "frame_index": 0, **change})
    for change in ({"start_frame": 10}, {"duration_frames": 11}, {"script_segments": []}):
        altered = json.loads(json.dumps(manifest))
        altered["scene_timeline"][1].update(change)
        del altered["record_sha256"]
        altered["record_sha256"] = sha256_bytes(canonical_bytes(altered))
        with pytest.raises(CreativeValidationError, match="review scene mismatch"):
            direct_scene_at_frame(**{**args, "manifest": altered}, frame_index=0)
    assert events == ["critique", *assets]


def test_q2_rejects_legacy_or_material_failure_before_first_builder_then_revised_review(direct, tmp_path):
    owner, key, assets, grants = prepare(direct, tmp_path)
    calls = []
    first = lane.Q2_CRITERIA[0]

    def build(scene, lines, note, folder):
        calls.append((scene.scene_id, note))
        target = folder / "scene.png"
        target.write_bytes(png(30 * len(calls)))
        return {"path": str(target), "asset_origin": "SYNTHETIC_FIXTURE"}

    settings = dict(width=64, height=96, fps=2, build_scene=build)
    def run(critique):
        return lane.run_direct_local_lifecycle(owner, key, grants=grants, critique=critique, **settings)

    def invalid(change):
        def critique(spec):
            report = q2_fixture(owner, key, spec, "Repeat exact source-aligned planned action")
            change(report)
            return report
        return critique

    def grade(report, value, criterion=first):
        report["criteria"][criterion]["score"] = value

    def issue(report, severity):
        report["unresolved_issues"] = [{"severity": severity, "reason": "Planned payoff cannot be witnessed",
            "scene_refs": [next(iter(assets))]}]

    initial = rows(owner)
    for critique in (
        lambda spec: None,
        lambda spec: {s.scene_id: "Good" for s in spec.scenes},
        invalid(lambda r: r.update(schema_version="legacy")),
        invalid(lambda r: r.update(spec_sha256="0"*64)),
        invalid(lambda r: r.update(package_sha256="1"*64)),
        invalid(lambda r: r.update(product_advisory_sha256="2"*64)),
        invalid(lambda r: r.update(objective_mode="UNKNOWN")),
        invalid(lambda r: r.update(objective_reason=" ")),
        invalid(lambda r: grade(r, 1.59)),  # exactly 7.99, never rounded up
        invalid(lambda r: grade(r, float("nan"))),
        invalid(lambda r: grade(r, float("inf"))),
        invalid(lambda r: grade(r, True)),
        invalid(lambda r: grade(r, 2.01)),
        invalid(lambda r: [grade(r, 2, c) for c in lane.Q2_CRITERIA] + [grade(r, 0)]),  # total 8, still refuses
        invalid(lambda r: r["criteria"][first].update(status="UNMET", score=2)),
        invalid(lambda r: r["criteria"][first].update(reason=" ")),
        invalid(lambda r: r["criteria"][first].update(evidence=[])),
        invalid(lambda r: r["criteria"][first].update(scene_refs=["foreign"])),
        invalid(lambda r: r["criteria"].pop(first)),
        invalid(lambda r: issue(r, "P0")),
        invalid(lambda r: issue(r, "P1")),
        invalid(lambda r: r["scene_notes"].pop(next(iter(assets)))),
        invalid(lambda r: r["scene_notes"].update(foreign="Foreign scene")),
        invalid(lambda r: r["scene_notes"].update({next(iter(assets)): " "})),
    ):
        with pytest.raises(OrchestrationError, match="DIRECT_SCRIPT_REVISE"):
            run(critique)
        root = lane._root(owner, key)
        assert calls == [] and rows(owner) == initial
        assert not (root / "scenes").exists() and not (root / "intent.json").exists()

    def revised(spec):
        report = q2_fixture(owner, key, spec, "Revised source-aligned plan, show planned effect")
        issue(report, "P2")  # non-material preference may remain
        return report
    result = run(revised)
    assert [r.status for r in result] == ["SUCCESS"] * 3
    assert calls == [(scene_id, "Revised source-aligned plan, show planned effect") for scene_id in assets]
    before = rows(owner)
    # Reconciliation of an accepted build never substitutes/re-runs critique.
    assert [r.event for r in run(lambda spec: pytest.fail("review replay"))] == [r.event for r in result]
    assert rows(owner) == before and len(calls) == len(assets)


@pytest.mark.parametrize("mutation", ["spec", "package"])
def test_q2_callback_cannot_change_accepted_spec_or_backing_package(direct, tmp_path, mutation):
    owner, key, assets, grants = prepare(direct, tmp_path)
    _, pkg, _, _ = lane._source(owner, key)
    original = pkg.read_bytes()
    initial = rows(owner)
    calls = []
    def critique(spec):
        if mutation == "spec":
            # Frozen dataclasses are not a security boundary: the trusted
            # callback can replace even a nested scene before returning.
            object.__setattr__(spec.scenes[0], "action", "Changed to a repetitive photo zoom")
        report = q2_fixture(owner, key, spec, "Synthetic opinion for the current object")
        if mutation == "package":
            pkg.write_bytes(original + b" ")
        return report
    def build(*args):
        calls.append(args[0].scene_id)
        pytest.fail("Builder saw a changed accepted input")
    try:
        error = "DIRECT_SCRIPT_REVISE" if mutation == "spec" else "DIRECT_PACKAGE_MISMATCH"
        with pytest.raises(OrchestrationError, match=error):
            lane.run_direct_local_lifecycle(owner, key, grants=grants, width=64, height=96,
                fps=2, critique=critique, build_scene=build)
    finally:
        # Fixture only: restore the pre-existing exact bytes, never replace a
        # real immutable receipt or replay a real invocation.
        if pkg.read_bytes() != original:
            pkg.write_bytes(original)
    root = lane._root(owner, key)
    assert calls == [] and rows(owner) == initial
    assert not (root / "scenes").exists() and not (root / "intent.json").exists()
    assert lane._source(owner, key)[1].read_bytes() == original


def test_q2_intentional_static_does_not_require_product_action(direct, tmp_path):
    owner, key, assets, grants = prepare(direct, tmp_path, static=True)
    calls = []
    def critique(spec):
        assert "Intentional still editorial" in spec.narrative_intention
        report = q2_fixture(owner, key, spec, "Retain the intentionally static scene and readable caption",
                            mode="STATIC_INTENTIONAL")
        report["objective_reason"] = "Selected fixture explicitly intends a static editorial composition."
        return report
    def build(scene, lines, note, folder):
        calls.append(scene.scene_id)
        target = folder / "still.png"
        target.write_bytes(png(30 * len(calls)))
        return {"path": str(target), "asset_origin": "SYNTHETIC_FIXTURE"}
    result = lane.run_direct_local_lifecycle(owner, key, grants=grants, width=64, height=96,
                                            fps=2, critique=critique, build_scene=build)
    assert [r.status for r in result] == ["SUCCESS"] * 3
    assert calls == list(assets)


def test_script_first_invalid_settings_do_not_create_scenes(direct, tmp_path):
    owner, key, assets, grants = prepare(direct, tmp_path)
    calls = []
    def critique(spec):
        calls.append("critique")
        return q2_fixture(owner, key, spec, "Visible result")
    def build(scene, lines, note, folder):
        calls.append(scene.scene_id)
        target = folder / "scene.png"
        target.write_bytes(png(30 * len(calls)))
        return {"path": str(target), "asset_origin": "SYNTHETIC_FIXTURE"}
    settings = dict(width=64, height=96, fps=2, critique=critique, build_scene=build)
    for invalid, error in (({"width": 0}, "DIRECT_LOCAL_SETTINGS_INVALID"),
                            ({"width": 65}, "DIRECT_LOCAL_SETTINGS_INVALID"),
                            ({"height": 1}, "DIRECT_LOCAL_SETTINGS_INVALID"),
                            ({"channel": "invalid"}, "DIRECT_LOCAL_SETTINGS_INVALID"),
                            ({"audio_wav": str(tmp_path / "unknown.wav")}, "DIRECT_AUDIO_SUBTITLE_PAIR"),
                            ({"audio_wav": str(tmp_path / "p5a-0.png"), "audio_origin": "INVALID"}, "DIRECT_LOCAL_ASSET_ORIGIN")):
        with pytest.raises(OrchestrationError, match=error):
            lane.run_direct_local_lifecycle(owner, key, grants=grants, **(settings | invalid))
        assert calls == []
        root = lane._root(owner, key)
        assert not (root / "scenes").exists() and not (root / "intent.json").exists()
    result = lane.run_direct_local_lifecycle(owner, key, grants=grants, **settings)
    assert [r.status for r in result] == ["SUCCESS"] * 3
    assert calls == ["critique", *assets]


def test_script_first_m6_validation_before_effect_and_valid_retry(direct, tmp_path):
    from test_a06_m6_audio_srt_assisted import wav, captions
    owner, key, assets, grants = prepare(direct, tmp_path)
    calls = []
    def critique(spec):
        calls.append("critique")
        return q2_fixture(owner, key, spec, "Show actual result")
    def build(scene, lines, note, folder):
        calls.append(scene.scene_id)
        target = folder / "scene.png"
        target.write_bytes(png(30 * len(calls)))
        return {"path": str(target), "asset_origin": "SYNTHETIC_FIXTURE"}
    settings = dict(width=64, height=96, fps=2, critique=critique, build_scene=build)
    original, pkg, _, _ = lane._source(owner, key)
    package = json.loads(pkg.read_bytes())
    spec = lane.bridge.ProductionPackageSpec.from_dict(package["spec"])
    frames = sum(s["duration_frames"] for s in lane.bridge._timeline(spec, 2))
    import wave
    bad_duration = wav(tmp_path / "wrong-duration.wav", seconds=frames // 2 + 1)
    valid_audio = tmp_path / "valid.wav"
    with wave.open(str(valid_audio), "wb") as stream:
        stream.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\xe8\x03" * (frames * 4000))
    malformed = tmp_path / "invalid.srt"
    malformed.write_text("not an SRT", encoding="utf-8")
    valid_subtitle = captions(tmp_path / "valid.srt", "1\n00:00:00,200 --> 00:00:00,800\nFixture only\n")
    for change in ({"audio_wav": next(iter(assets.values()))["path"], "audio_origin": "LOCAL_IMPORTED_PREVIEW"},
                   {"audio_wav": str(bad_duration), "audio_origin": "SYNTHETIC_FIXTURE"},
                   {"subtitles_srt": str(malformed), "subtitle_origin": "LOCAL_IMPORTED_PREVIEW"}):
        with pytest.raises(lane.bridge.E01Error):
            lane.run_direct_local_lifecycle(owner, key, grants=grants, **(settings | change))
        root = lane._root(owner, key)
        assert calls == []
        assert not (root / "scenes").exists() and not (root / "intent.json").exists()
        assert len(rows(owner)) == 1
    valid = settings | {"audio_wav": str(valid_audio), "audio_origin": "SYNTHETIC_FIXTURE",
                        "subtitles_srt": str(valid_subtitle), "subtitle_origin": "SYNTHETIC_FIXTURE"}
    outcome = lane.run_direct_local_lifecycle(owner, key, grants=grants, **valid)
    assert [r.status for r in outcome] == ["SUCCESS"] * 3
    assert calls == ["critique", *assets]
    before = rows(owner)
    assert [r.event for r in lane.run_direct_local_lifecycle(owner, key, grants=grants, **valid)] == [r.event for r in outcome]
    assert rows(owner) == before and calls == ["critique", *assets]
