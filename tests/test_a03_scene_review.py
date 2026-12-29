"""Scene-local editorial decisions on the actual direct A03 owner fixture."""
from dataclasses import replace

import pytest

from ai_commerce.creative._validation import CreativeValidationError
from ai_commerce.creative.brain_aggregate import SceneStudy
from ai_commerce.creative.models import ProductionPackageSpec
from ai_commerce.creative.scene_review import FrameCheck, with_frame_checks
from ai_commerce.production_orchestration import a03_brain_acceptance as owner_api
from ai_commerce.production_orchestration import direct_local_lifecycle as lane
from ai_commerce.production_orchestration.contracts import OrchestrationError
from test_a03_brain_acceptance import direct, _body, _transfer
from test_a03_brain_aggregate import wire
from test_a03_upgrade_v11 import production_spec_payload


CASES = [
    ("Thẻ vẫn là thẻ ban đầu?", "Lật nhanh để lộ mặt trắng", "Thẻ hành lý mặt vàng, dây xanh xuyên lỗ",
     "Xoay thẻ bằng mép dưới, giữ lỗ và dây xanh trong khung",
     "Mặt trắng hiện ra, dây xanh còn xuyên lỗ", "Thả mép thẻ, để thẻ treo",
     "Thẻ treo mặt trắng", "Dây xanh xuyên lỗ cả lúc thẻ chỉ còn một cạnh", "Thẻ treo trên dây sau khi tay rời"),
    ("Cửa nào vừa mở?", "Mở nhanh cánh tủ", "Cánh tủ đóng, bản lề đồng bên trái",
     "Kéo núm cửa, giữ trục bản lề và mép tủ trong khung",
     "Cánh mở lộ ngăn, trục vẫn ở trái", "Đặt cốc vào ngăn",
     "Cốc nằm trong ngăn đã mở", "Trục đồng bên trái còn thấy khi cánh xoay", "Cốc đứng trên kệ sau khi tay rời"),
]


def drafts(task, case, *, overrun=False):
    question, quick, initial, action, result, reaction, end, anchor, consequence = case
    study = SceneStudy.select(task, lesson="AC5-04.v1", question=question,
                              fit_reason="Vật quay qua góc hẹp cần một mốc nhận dạng liên tục")
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    body["r2"]["explore"][0].update(title="Kết quả", premise=end, visual_direction="Cận cảnh cuối")
    body["r2"]["explore"][1].update(title="Theo dõi", premise=result, visual_direction="Thấy cả trục và vật")
    body["r2"]["select"]["rationale"] = "Giữ cùng góc máy."
    body["r2"]["develop"]["edits"] = {"title": "Qua góc hẹp"}
    plan = production_spec_payload(silent=True).to_dict()
    plan.update(narrative_intention=question, visual_style="Tự nhiên", lighting_direction="Hắt bên",
                physics_invariants=["Giữ liên kết vật lý"], temporal_invariants=["Xoay trước khi thả tay"],
                creative_freedoms=["Màu nền"])
    for k, (s0, act, s1) in enumerate(((initial, quick, result), (result, reaction, end))):
        plan["scenes"][k].update(duration_seconds=(2.5, 1.5)[k], state_s0=s0, action=act, state_s1=s1,
                                 lighting="Sáng mềm", visual_style="Tự nhiên",
                                 camera=dict(framing="Trọn vật và điểm gắn", lens="50mm", movement="tĩnh"))
    plan["transitions"][0].update(kind="cut", notes="Giữ trục qua điểm cắt")
    plan["script"][0]["delivery_notes"] = "Im lặng, xoay nhanh"
    plan["script"][1]["delivery_notes"] = "Im lặng, giữ kết quả"
    plan["qa_expectations"][0].update(criterion="Thấy kết quả", verification_method="Xem khung cuối")
    body["r3"].update(production_spec=plan, hypotheses=["Có thể theo dõi vật"])
    baseline = wire(body)
    before = ProductionPackageSpec.from_dict(plan)
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"].append(study.rationale)
    plan["scenes"][0]["action"] = action
    plan["script"][0]["delivery_notes"] = "Im lặng, chậm qua cạnh, không che trục"
    checks = (FrameCheck("pivot", "s1", anchor, 24, 12, 61 if overrun else 60),
              FrameCheck("finish", "s2", consequence, 24, 60, 84))
    plan["qa_expectations"][:1] = [c.expectation().to_dict() for c in checks]
    notes = {"s1": action, "s2": reaction}
    review = study.preflight(task, baseline=baseline, candidate=wire(body), scene_id="s1",
                             critique=with_frame_checks(lambda spec: notes, fps=24, checks=checks))
    assert review(before) is None
    return body, review, checks, notes


@pytest.mark.parametrize("case", CASES)
def test_frame_checks_readback(direct, tmp_path, case):
    owner, key, store, _, _ = direct
    task = owner_api.register_a03_direct_task(owner, key)
    body, review, checks, notes = drafts(task, case)
    spec = ProductionPackageSpec.from_dict(body["r3"]["production_spec"])
    assert review(spec) == notes
    result = owner_api.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    status, readback, receipt = owner_api.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == result
    assert not receipt["a04_invoked"] and receipt["package_sha256"] == result.package_sha256
    package = store._read("brain-production-packages", receipt["package_sha256"])
    assert package["r2_receipt_sha256"] == result.r2_sha256
    assert body["r2"]["select"]["rationale"] in package["hypotheses"]
    actual = ProductionPackageSpec.from_dict(package["spec"])
    assert actual == spec and review(actual) == notes
    assert with_frame_checks(lambda _: None, fps=24, checks=checks)(actual) is None

    # Stop at the real builder boundary. No asset, delivery or retry.
    class InputObserved(Exception):
        pass

    def observe(scene, lines, note, folder):
        assert scene == actual.scenes[0] and note == notes["s1"]
        assert lines == tuple(line for line in actual.script if line.scene_id == "s1")
        raise InputObserved

    grants = tuple(replace(owner._grant(), route_id=route) for route in lane.ROUTES)
    with pytest.raises(InputObserved):
        lane.run_direct_local_lifecycle(owner, key, grants=grants, width=64, height=96, fps=24,
                                        critique=review, build_scene=observe)


def test_window_past_cut_revises_before_builder(direct, tmp_path):
    owner, key, _, _, _ = direct
    task = owner_api.register_a03_direct_task(owner, key)
    body, review, _, _ = drafts(task, CASES[0], overrun=True)
    assert review(ProductionPackageSpec.from_dict(body["r3"]["production_spec"])) is None
    owner_api.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    grants = tuple(replace(owner._grant(), route_id=route) for route in lane.ROUTES)
    with pytest.raises(OrchestrationError, match="DIRECT_SCRIPT_REVISE"):
        lane.run_direct_local_lifecycle(owner, key, grants=grants, width=64, height=96, fps=24,
                                        critique=review, build_scene=lambda *args: pytest.fail("builder reached"))


def test_window_boundaries_and_qa_drift():
    spec = production_spec_payload(silent=True)
    a = FrameCheck("a", "s1", "Follow pivot", 24, 0, 108)
    b = FrameCheck("b", "s2", "Inspect rest", 24, 108, 252)
    checks = [a, b]
    spec = replace(spec, qa_expectations=(a.expectation(), b.expectation()))
    seen = []
    review = with_frame_checks(lambda value: seen.append(value), fps=24, checks=checks)
    checks.clear()
    first, second = spec.scenes
    for d1, d2 in ((4, 6.5), (5, 5.5), (4.51, 5.99), (4.5, 5)):
        assert review(replace(spec, scenes=(replace(first, duration_seconds=d1),
                                            replace(second, duration_seconds=d2)))) is None
    for bad in (replace(b, scene_id="s1"), replace(b, criterion="Other"), replace(b, stop=251)):
        assert review(replace(spec, qa_expectations=(a.expectation(), bad.expectation()))) is None
    assert review(replace(spec, qa_expectations=(a.expectation(),))) is None
    assert not seen
    review(spec)
    assert seen == [spec]
    for invalid in ((), (a, a), (replace(a, fps=25),)):
        with pytest.raises(CreativeValidationError):
            with_frame_checks(lambda _: None, fps=24, checks=invalid)
    for args in ((True, 0, 1), (24, False, 1), (24, 1, 1), (24, -1, 1), (24, 0, 1.5)):
        with pytest.raises(CreativeValidationError):
            FrameCheck("a", "s1", "Check", *args)
