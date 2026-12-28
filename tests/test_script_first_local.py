from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ai_commerce.e2e import a03_package_bridge as bridge


def test_script_first_mouse(tmp_path):
    events = []
    scene = SimpleNamespace(scene_id="wheel", order=1, duration_seconds=2)
    line = SimpleNamespace(scene_id="wheel", spoken_text="Cuộn ngang", to_dict=lambda: {})
    spec = SimpleNamespace(scenes=(scene,), script=(line,))
    package = tmp_path / "package.json"
    package.write_bytes(b"{}")
    output = tmp_path / "render"
    args = dict(package_sha256="a" * 64, direct_owner=object(),
                direct_a10_request_sha256="b" * 64)

    def review(plan):
        assert plan is spec
        events.append("review")
        return {"wheel": "Show thumb contact and corresponding column shift"}

    def build(shot, lines, note, directory):
        assert shot is scene and lines == (line,) and "contact" in note
        events.append("build")
        target = directory / "wheel.mp4"
        target.write_bytes(b"fixture")
        return {"path": str(target), "asset_origin": "SYNTHETIC_FIXTURE"}

    def run(**changes):
        return bridge.run_script_first(package, output, **args,
                                       **({"critique": review, "build_scene": build} | changes))

    with patch.object(bridge, "_package") as parent, patch.object(bridge, "run_package") as render:
        parent.side_effect = bridge.E01Error("PACKAGE_DIRECT_READINESS_UNVERIFIED")
        with pytest.raises(bridge.E01Error):
            run()
        assert events == []
        parent.side_effect = None
        parent.return_value = ({}, spec, "LOCAL_MARK_D_TRANSFER")
        for notes in (None, {}, {"wheel": " "}):
            with pytest.raises(bridge.E01Error, match="SCRIPT_FIRST_REVISE"):
                run(critique=lambda plan: notes)
        assert events == []
        render.assert_not_called()
        result = run()
        assert events == ["review", "build"]
        assert result["creative_review"] == "PENDING"
        assert render.call_args.kwargs["package_sha256"] == args["package_sha256"]
        with pytest.raises(bridge.E01Error, match="RECONCILE"):
            run()
        assert events.count("build") == 1
        output = tmp_path / "other"
        with pytest.raises(bridge.E01Error, match="EXTERNAL_ASSET"):
            run(build_scene=lambda *a: {"path": str(package)})
        render.assert_called_once()
