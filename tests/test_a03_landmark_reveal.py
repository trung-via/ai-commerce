"""Owner-to-builder probes for an optional before/after landmark brief."""

from copy import deepcopy
from dataclasses import replace

import pytest

from ai_commerce.creative.brain_aggregate import SceneStudy
from ai_commerce.creative.landmark_reveal import LandmarkReveal
from ai_commerce.creative.models import CameraSpec, IdentityContinuity, ProductionPackageSpec
from ai_commerce.production_orchestration import a03_brain_acceptance as m
from ai_commerce.production_orchestration import direct_local_lifecycle as lane
from ai_commerce.production_orchestration.contracts import OrchestrationError
from test_a03_brain_acceptance import _body, _transfer, direct, wire
from test_a03_upgrade_v11 import production_spec_payload
from test_direct_local_lifecycle import q2_fixture


@pytest.mark.parametrize("mark,setup,action,result,view", [
    ("Móc tam giác", "Ba móc đều có chìa", "Tay nhấc chìa giữa rồi rời khung",
     "Móc tam giác trống giữa hai chìa", "Chính diện cả ba móc"),
    ("Lót đĩa sọc", "Hai đĩa bánh trên hai lót", "Tay bê đĩa phải ra khỏi bàn",
     "Lót đĩa sọc trống bên phải đĩa còn lại", "Từ trên nhìn trọn hai lót"),
])
@pytest.mark.parametrize("mode", [
    "control", "clean", "agreed_wrong_view", "agreed_wrong_result", "agreed_wrong_join",
    "missing_mark", "missing_origin", "blend", "qa", "cue", "wrong_note", "veto", "mode",
    "origin_ref", "target_ref", "wrong_order", "mark_drift", "pan", "wrong_action", "wrong_lens",
])
def test_landmark_reveal(direct, tmp_path, mark, setup, action, result, view, mode):
    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    question = "Vị trí nào vừa trống?"
    study = SceneStudy.select(task, lesson="AC5-30.v1", question=question,
                              fit_reason="Cần nhận đúng vị trí sau khi vật rời khung")
    anchor = "obj:landmark"
    # Fix the brief independently before either alternative is drafted.
    landmark = IdentityContinuity(anchor, "OBJECT", mark, (mark,))
    intent = LandmarkReveal("s1", "s2", landmark, CameraSpec(view, "50mm", "Tĩnh"), action, setup, result)
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    for draft, option in zip(body["r2"]["explore"], ("Theo dõi vị trí", "Theo bàn tay")):
        draft.update(title=option, premise=question, visual_direction=option)
    body["r2"]["critique"][0]["text"] = "Cần nhìn rõ mốc trước và sau"
    body["r2"]["critique"][1]["text"] = "Mất mốc khi đi theo tay"
    body["r2"]["select"]["rationale"] = "Theo vật vừa được lấy"
    body["r2"]["develop"]["edits"] = {"title": question}
    plan = production_spec_payload(silent=True).to_dict()
    plan.update(narrative_intention=question, visual_style="Tả thực", lighting_direction="Sáng mềm",
                physics_invariants=["Vật tựa đúng chỗ"], temporal_invariants=["Mốc đứng yên"],
                creative_freedoms=["Màu nền"], identities=[
                    dict(identity_id=anchor, kind="OBJECT", description=mark, continuity_invariants=[mark]),
                    dict(identity_id="obj:surface", kind="OBJECT", description="Nền", continuity_invariants=["Nền gỗ"])])
    first, tail = plan["scenes"]
    for shot in plan["scenes"]:
        shot.update(visual_style="Tả thực", lighting="Sáng mềm", duration_seconds=1.5,
                    identity_refs=[anchor, "obj:surface"], camera=dict(framing=view, lens="50mm", movement="Tĩnh"))
    first.update(state_s0="Chưa có tay trong khung", action="Tay tiến gần", state_s1=setup)
    tail.update(state_s0=setup, action=action, state_s1=result)
    tail["camera"]["framing"] = "Cận vật rời vị trí"
    plan["transitions"][0].update(kind="cut", notes="Nối khi tay tiến gần")
    plan["script"][0]["delivery_notes"] = setup
    plan["script"][1]["delivery_notes"] = "Theo vật"
    plan["qa_expectations"][0].update(criterion=setup, verification_method="Đếm vị trí", claim_authority="HYPOTHESIS")
    body["r3"].update(production_spec=plan, hypotheses=["Thấy vật đủ biết chỗ cũ"])
    original = deepcopy(body)
    baseline = wire(original)
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"] = [study.rationale]
    tail["camera"]["framing"] = view
    plan["script"][1]["delivery_notes"] = result
    plan["qa_expectations"].append(dict(check_id="empty", target="scene:s2", criterion=result,
        verification_method="Chỉ vị trí theo mốc", claim_authority="HYPOTHESIS", verification_status="UNVERIFIED"))
    notes = {"s1": setup, "s2": result}
    if mode == "agreed_wrong_view":
        tail["camera"]["framing"] = "Chỉ thấy bàn tay"
        tail["state_s1"] = plan["script"][1]["delivery_notes"] = notes["s2"] = "Chỉ thấy bàn tay"
        plan["qa_expectations"][-1]["criterion"] = notes["s2"]
    elif mode == "agreed_wrong_result":
        tail["state_s1"] = plan["script"][1]["delivery_notes"] = notes["s2"] = "Trống chỗ khác"
        plan["qa_expectations"][-1]["criterion"] = notes["s2"]
    elif mode == "agreed_wrong_join":
        first["state_s1"] = tail["state_s0"] = notes["s1"] = "Đã mất một vật"
        plan["script"][0]["delivery_notes"] = plan["qa_expectations"][0]["criterion"] = notes["s1"]
    elif mode in ("missing_mark", "missing_origin"):
        (first if mode == "missing_origin" else tail)["identity_refs"] = ["obj:surface"]
    elif mode == "blend":
        plan["transitions"][0]["kind"] = "dissolve"
    elif mode == "qa":
        plan["qa_expectations"][-1]["criterion"] = "Đúng màu"
    elif mode == "cue":
        plan["script"][1]["delivery_notes"] = "Cận tay"
    elif mode == "wrong_note":
        notes["s2"] = "Chỉ nhìn tay"
    elif mode == "mark_drift":
        plan["identities"][0]["continuity_invariants"] = ["Đổi dấu"]
    elif mode == "pan":
        tail["camera"]["movement"] = "Lia theo tay"
    elif mode == "wrong_lens":
        first["camera"]["lens"] = tail["camera"]["lens"] = "100mm"
    elif mode == "wrong_action":
        tail["action"] = "Tay che kín toàn bộ mốc"
    elif mode == "wrong_order":
        intent = replace(intent, origin="s2", payoff="s1")

    control = mode == "control"
    if control:
        body = original
        notes["s2"] = "Theo vật"
    else:
        def critic(candidate):
            return None if mode == "veto" else report

        args = dict(baseline=baseline, candidate=wire(body), scene_id="s2")
        review = study.preflight(task, **args, critique=intent.bind(critic))
        plain = study.preflight(task, **args, critique=critic)

    accepted = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    status, readback, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == accepted
    assert not receipt["a04_invoked"] and receipt["package_sha256"] == accepted.package_sha256
    package = store._read("brain-production-packages", accepted.package_sha256)
    assert package["r2_receipt_sha256"] == accepted.r2_sha256
    assert (study.rationale in package["hypotheses"]) == (not control)
    loaded = ProductionPackageSpec.from_dict(package["spec"])
    assert loaded == ProductionPackageSpec.from_dict(body["r3"]["production_spec"])
    report = q2_fixture(owner, key, loaded, setup, mode="ACTION_LED" if mode == "mode" else "EDITORIAL_REVEAL")
    report["scene_notes"] = notes
    if mode in ("origin_ref", "target_ref"):
        report["criteria"]["objective_action_or_information_payoff"]["scene_refs"] = [
            "s2" if mode == "origin_ref" else "s1"]
    if control:
        def review(candidate):
            return report if candidate == loaded else None
    else:
        assert plain(loaded) == (None if mode == "veto" else report)
    reaches_builder = control or mode == "clean"
    assert review(loaded) == (report if reaches_builder else None)

    class InputObserved(Exception):
        pass

    seen = []

    def observe(scene, lines, note, folder):
        seen.append(scene.scene_id)
        assert note == notes[scene.scene_id] == lines[0].delivery_notes
        if scene.scene_id == "s2":
            assert seen == ["s1", "s2"] and anchor in scene.identity_refs
            assert scene.camera.framing == ("Cận vật rời vị trí" if control else view)
            assert [s["start_frame"] for s in lane.bridge._timeline(loaded, 24)] == [0, 36]
            raise InputObserved
        return {"path": str(folder / "unused.png")}

    grants = tuple(replace(owner._grant(), route_id=route) for route in lane.ROUTES)
    with pytest.raises(InputObserved if reaches_builder else OrchestrationError,
                       match=None if reaches_builder else "DIRECT_SCRIPT_REVISE"):
        lane.run_direct_local_lifecycle(owner, key, grants=grants, width=720, height=1280, fps=24,
                                        critique=review, build_scene=observe)
    if not reaches_builder:
        assert not seen and not (lane._root(owner, key) / "scenes").exists()
