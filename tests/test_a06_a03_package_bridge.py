"""REAL-01 offline package consumer, no provider or production effects."""
import json
from pathlib import Path

import pytest

from ai_commerce.cli import main
from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
from ai_commerce.creative.models import (
    AudioPlan, CameraSpec, MediaOutputTarget, ProductionPackageSpec, ProductionScene,
    QAExpectation, SceneTransition, ScriptSegment,
)
from ai_commerce.e2e.a03_package_bridge import run_package, verify_package, E01Error
from ai_commerce.media.generation import accept_a03_brain_production_package
from test_a03_brain_acceptance import staged, direct
from test_a03_brain_aggregate import make
from test_a06_e01 import png


def spec():
    ids = ("s1", "s2", "s3", "s4")
    return ProductionPackageSpec(
        narrative_intention="Offline storyboard fixture",
        visual_style="still blocks", lighting_direction="neutral", identities=(),
        physics_invariants=("No claim",), temporal_invariants=("Order",),
        creative_freedoms=("Framing",),
        scenes=tuple(ProductionScene(sid, i, seconds, "Before", "Move", "After",
                     CameraSpec("wide", "normal", "locked"), "neutral", "still", "SPOKEN")
                     for i, (sid, seconds) in enumerate(zip(ids, (3, 6, 9, 6)), 1)),
        script=tuple(ScriptSegment(f"seg-{sid}", sid, "SPOKEN", f"Planned {sid}", "vi") for sid in ids),
        transitions=tuple(SceneTransition(a, b, "cut") for a, b in zip(ids, ids[1:])),
        audio=AudioPlan("MIXED", voiceover="Planned, not synthesized"),
        media_targets=(MediaOutputTarget("v1", "video", "9:16", "video/mp4", ids),),
        qa_expectations=(QAExpectation("qa1", "video", "Ordered", "review"),),
    )


def make_owner(root):
    payload = {"schema": "A03OwnerDirectPackage.v1", "production_spec": spec().to_dict(),
               "provenance": "OWNER_DIRECT_IMPORT", "selection_provenance": "OWNER_ASSUMPTION",
               "request_sha256": "a"*64, "r3_sha256": "b"*64, "r2_artifact_sha256": "c"*64,
               "direct_import_id": "d"*64, "native_transport": "NOT_VERIFIED",
               "factual_status": "UNVERIFIED", "rights_status": "UNKNOWN",
               "media": "NOT_GENERATED", "media_qa": "UNVERIFIED", "a04_invoked": False,
               "evidence_refs": [], "hypotheses": ["Unverified fixture"], "model": "UNKNOWN",
               "effort": "UNKNOWN", "skill_invocation_proof": "UNVERIFIED",
               "selection": {"schema_version": "a03.selection.v1", "concept_id": "concept:"+"e"*64,
                             "revision": 2, "concept_digest": "f"*64, "brief_id": "fixture",
                             "source_brief_digest": "1"*64}}
    package = root / "source.json"
    raw = canonical_bytes(payload)
    package.write_bytes(raw)
    receipt = root / "receipt.json"
    receipt.write_bytes(canonical_bytes({
        "schema": "A03OwnerDirectValidationReceipt.v1", "status": "OWNER_DIRECT_VALIDATION_PASS",
        "package_sha256": sha256_bytes(raw), "r3_readback_verified": True, "r2_readback_verified": True,
        "media_execution": "NOT_ATTEMPTED", "m00_verified": False, "production_journal_written": False, **{k: payload[k] for k in (
            "request_sha256", "r3_sha256", "r2_artifact_sha256", "direct_import_id", "provenance",
            "selection_provenance", "native_transport", "a04_invoked", "factual_status")},
    }))
    return package, receipt, payload


def stills(root):
    assets = {}
    for i in reversed(range(1, 5)):  # caller map order must never override spec order
        path = root / f"still-{i}.png"
        path.write_bytes(png(i * 40))
        assets[f"s{i}"] = {"path": str(path), "asset_origin": "HUMAN_SUPPLIED" if i == 2 else "SYNTHETIC_FIXTURE"}
    return assets


def flow_case(tmp_path, *, kind="SYNTHETIC_FIXTURE"):
    from ai_commerce.creative.models import ConceptSelection
    from ai_commerce.operations import ArtifactRegistry
    package, owner, payload = make_owner(tmp_path)
    image = tmp_path / "one-fixture.png"
    image.write_bytes(png(20))
    prompt = b"A fictional scene-preview fixture, not a generation."
    capture = b"Synthetic observation metadata; no real browser or provider call."
    observation = {"schema_version": "FlowImageObservationInput.v1", "observation_kind": kind,
                   "provider_result_ref": "fixture-result-1", "package_sha256": sha256_bytes(package.read_bytes()),
                   "owner_receipt_sha256": sha256_bytes(owner.read_bytes()), "request_sha256": payload["request_sha256"],
                   "selection_id": ConceptSelection.from_dict(payload["selection"]).selection_id,
                   "scene_id": "s1", "target_id": "v1", "prompt_sha256": sha256_bytes(prompt),
                   "ui_capture_sha256": sha256_bytes(capture), "image_sha256": sha256_bytes(image.read_bytes()),
                   "image_size_bytes": len(image.read_bytes()), "mime_type": "image/png"}
    raw = canonical_bytes(observation)
    registry = ArtifactRegistry(tmp_path / "custody")
    return registry, dict(observation_sha256=sha256_bytes(raw), observation_raw=raw,
                          package_raw=package.read_bytes(), owner_receipt_raw=owner.read_bytes(),
                          prompt_raw=prompt, ui_capture_raw=capture, image_path=image)


@pytest.mark.parametrize("kind", ["SYNTHETIC_FIXTURE", "REPORTED_UI_CAPTURE"])
def test_flow_image_observation_local_only_readback(tmp_path, monkeypatch, kind):
    from ai_commerce.e2e.a03_package_bridge import import_flow_image_observation, verify_flow_image_observation
    from ai_commerce.operations import LocalMediaRunner
    from ai_commerce.bridge import BridgeStore
    from ai_commerce.render import FFmpegRenderer
    from ai_commerce.operations.generation import GenerationJobRunner
    import socket
    def forbidden(*args, **kwargs):
        pytest.fail("observation path performed a provider/render/network effect")
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(FFmpegRenderer, "render", forbidden)
    monkeypatch.setattr(GenerationJobRunner, "submit", forbidden)
    registry, args = flow_case(tmp_path, kind=kind)
    receipt = import_flow_image_observation(registry, **args)
    assert receipt["status"] == "LOCAL_IMPORT_VERIFIED"
    assert receipt["provider_origin_claim"] == ("UNKNOWN" if kind == "SYNTHETIC_FIXTURE" else "FLOW_UI_REPORTED")
    assert receipt["provider_attested"] is receipt["provider_generation_verified"] is False
    assert receipt["observation_authenticity"] == "UNVERIFIED"
    assert receipt["verification_scope"] == "LOCAL_MEDIA_CUSTODY_AND_REPORTED_EVIDENCE_BYTES_ONLY"
    assert receipt["model"] == receipt["cost_status"] == receipt["rights_status"] == receipt["source_generation"] == "UNKNOWN"
    assert receipt["generation_performed"] is receipt["realization_claim"] is receipt["a04_invoked"] is False
    assert receipt["publication_status"] == "NOT_ATTEMPTED"
    assert registry.safe_path(receipt["artifact_ref"]).read_bytes() == args["image_path"].read_bytes()
    base = "flow-observations/" + args["observation_sha256"]
    assert registry.read(base + "/prompt.txt") == args["prompt_raw"]
    assert registry.read(base + "/ui-capture.bin") == args["ui_capture_raw"]
    link = BridgeStore(registry).load(receipt["link_ref"])
    assert link.prompt == args["prompt_raw"].decode("utf-8") and link.provenance_class == "LOCAL_IMPORT"
    assert link.realization_claim is False and link.provider_request_ref is None
    def tree():
        return {p.relative_to(registry.root): p.read_bytes() for p in registry.root.rglob("*") if p.is_file()}
    before = tree()
    monkeypatch.setattr(LocalMediaRunner, "import_file", forbidden)
    assert verify_flow_image_observation(registry, args["observation_sha256"]) == receipt
    assert import_flow_image_observation(registry, **args) == receipt
    assert tree() == before
    from ai_commerce.operations.errors import ArtifactCorruptError
    stored = registry.safe_path(receipt["artifact_ref"])
    original = stored.read_bytes()
    stored.write_bytes(original + b"x")
    with pytest.raises(ArtifactCorruptError):
        verify_flow_image_observation(registry, args["observation_sha256"])
    stored.write_bytes(original)
    changed = {**receipt, "provider_attested": True}
    changed["record_sha256"] = sha256_bytes(canonical_bytes({k: v for k, v in changed.items() if k != "record_sha256"}))
    registry.safe_path(base + "/receipt.json").write_bytes(canonical_bytes(changed))
    with pytest.raises(E01Error, match="FLOW_RECEIPT_MISMATCH"):
        verify_flow_image_observation(registry, args["observation_sha256"])
    registry.safe_path(base + "/receipt.json").write_bytes(canonical_bytes(receipt))
    registry.safe_path(base + "/ui-capture.bin").write_bytes(b"changed capture")
    with pytest.raises(E01Error, match="FLOW_INPUT_PIN_MISMATCH"):
        verify_flow_image_observation(registry, args["observation_sha256"])


@pytest.mark.parametrize("field,value", [("selection_id", "selection:"+"0"*64), ("scene_id", "missing"),
    ("target_id", "missing"), ("prompt_sha256", "0"*64), ("ui_capture_sha256", "0"*64),
    ("image_sha256", "0"*64), ("image_size_bytes", True), ("provider_result_ref", "https://example.invalid/token"),
    ("rights_status", "GRANTED"), ("provider_attested", True), ("observation_kind", "NATIVE_AUTHENTICATED")])
def test_flow_image_observation_rejects_before_import(tmp_path, monkeypatch, field, value):
    from ai_commerce.e2e.a03_package_bridge import import_flow_image_observation
    from ai_commerce.operations import LocalMediaRunner
    registry, args = flow_case(tmp_path)
    observation = json.loads(args["observation_raw"])
    observation[field] = value
    args["observation_raw"] = canonical_bytes(observation)
    args["observation_sha256"] = sha256_bytes(args["observation_raw"])
    def forbidden(*a, **kw):
        pytest.fail("invalid observation reached local import")
    monkeypatch.setattr(LocalMediaRunner, "import_file", forbidden)
    with pytest.raises(E01Error):
        import_flow_image_observation(registry, **args)
    assert not list(registry.root.rglob("*.json"))


@pytest.mark.parametrize("problem", ["hardlink", "wrong_mime", "traversal"])
def test_flow_image_source_guard(tmp_path, monkeypatch, problem):
    import os
    from ai_commerce.e2e.a03_package_bridge import import_flow_image_observation
    from ai_commerce.media.base import MediaValidationError
    from ai_commerce.operations import LocalMediaRunner
    registry, args = flow_case(tmp_path)
    if problem == "hardlink":
        os.link(args["image_path"], tmp_path / "alias.png")
    elif problem == "wrong_mime":
        observation = json.loads(args["observation_raw"])
        observation["mime_type"] = "image/webp"
        args["observation_raw"] = canonical_bytes(observation)
        args["observation_sha256"] = sha256_bytes(args["observation_raw"])
    else:
        args["image_path"] = tmp_path / "missing" / ".." / args["image_path"].name
    def forbidden(*a, **kw):
        pytest.fail("unsafe local file reached import")
    monkeypatch.setattr(LocalMediaRunner, "import_file", forbidden)
    with pytest.raises((E01Error, MediaValidationError)):
        import_flow_image_observation(registry, **args)
    assert not list(registry.root.rglob("*.json"))


def test_flow_image_change_at_capture_no_wrong_commit_and_exact_recovery(tmp_path, monkeypatch):
    from ai_commerce.e2e.a03_package_bridge import import_flow_image_observation, verify_flow_image_observation
    from ai_commerce.operations import LocalMediaRunner
    from ai_commerce.media.base import MediaValidationError
    registry, args = flow_case(tmp_path)
    original = args["image_path"].read_bytes()
    replacement = png(90)
    assert replacement != original and len(replacement) == len(original)
    import_file = LocalMediaRunner.import_file
    def swap_before_capture(self, request, **kwargs):
        request.source_path.write_bytes(replacement)
        return import_file(self, request, **kwargs)
    monkeypatch.setattr(LocalMediaRunner, "import_file", swap_before_capture)
    with pytest.raises(MediaValidationError, match="Captured import differs from expected source identity"):
        import_flow_image_observation(registry, **args)
    # Exact A evidence may be retained, but neither wrong B nor any job can be bound.
    assert not (registry.root / "jobs").exists()
    assert not (registry.root / "objects").exists()
    assert not list(registry.root.rglob("receipt.json"))
    args["image_path"].write_bytes(original)
    monkeypatch.setattr(LocalMediaRunner, "import_file", import_file)
    result = import_flow_image_observation(registry, **args)
    assert registry.read(result["artifact_ref"]) == original
    assert verify_flow_image_observation(registry, args["observation_sha256"]) == result


def test_flow_image_direct_s3_requires_live_owner_readiness(direct, tmp_path, monkeypatch):
    from ai_commerce.e2e.a03_package_bridge import import_flow_image_observation, verify_flow_image_observation
    from ai_commerce.production_orchestration import a03_brain_acceptance as m
    from ai_commerce.creative.models import ConceptSelection
    from test_a03_brain_acceptance import _body, _transfer
    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    accepted = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, _body(task)))
    status, _, readiness = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED"
    package = store._path("brain-production-packages", accepted.package_sha256).read_bytes()
    pkg = json.loads(package)
    root = tmp_path / "flow"
    root.mkdir()
    registry, args = flow_case(root)
    observation = json.loads(args["observation_raw"])
    observation.pop("owner_receipt_sha256")
    target = next(t for t in pkg["spec"]["media_targets"] if t["media_kind"] in ("image", "video", "storyboard_frame"))
    raw = canonical_bytes(readiness)
    observation.update(package_sha256=accepted.package_sha256, request_sha256=pkg["request_sha256"],
                       selection_id=ConceptSelection.from_dict(pkg["selected_pin"]).selection_id,
                       scene_id=target["scene_refs"][0], target_id=target["target_id"],
                       a10_request_sha256=key, direct_readiness_sha256=sha256_bytes(raw))
    args.pop("owner_receipt_raw")
    args.update(package_raw=package, direct_readiness_raw=raw, observation_raw=canonical_bytes(observation))
    args["observation_sha256"] = sha256_bytes(args["observation_raw"])
    with pytest.raises(E01Error, match="FLOW_DIRECT_READINESS_UNVERIFIED"):
        import_flow_image_observation(registry, **args)
    assert not list(registry.root.rglob("*.json"))
    result = import_flow_image_observation(registry, **args, direct_owner=owner)
    assert result["source_provenance_mode"] == "LOCAL_MARK_D_TRANSFER"
    assert result["provider_attested"] is result["generation_performed"] is result["a04_invoked"] is False
    assert result["rights_status"] == "UNKNOWN"
    assert verify_flow_image_observation(registry, args["observation_sha256"], direct_owner=owner) == result
    with pytest.raises(E01Error, match="FLOW_DIRECT_READINESS_UNVERIFIED"):
        verify_flow_image_observation(registry, args["observation_sha256"])
    # Detached readiness bytes cannot survive loss of the actual source proof.
    pkg_path = store._path("brain-production-packages", accepted.package_sha256)
    pkg_path.write_bytes(package + b" ")
    with pytest.raises(E01Error, match="FLOW_DIRECT_READINESS_UNVERIFIED"):
        verify_flow_image_observation(registry, args["observation_sha256"], direct_owner=owner)


def test_owner_four_scene_video_cli_reopen_and_tampering(tmp_path, monkeypatch, capsys):
    package, receipt, _ = make_owner(tmp_path)
    assets = stills(tmp_path)
    asset_file = tmp_path / "assets.json"
    asset_file.write_bytes(canonical_bytes(assets))
    out = tmp_path / "preview"
    # No network, browser or provider access from this offline path.
    import socket
    def forbidden(*args, **kwargs):
        raise AssertionError("Network attempted")
    monkeypatch.setattr(socket, "create_connection", forbidden)
    assert main(["creative-e2e", "run-package", "--package", str(package), "--owner-receipt", str(receipt),
                 "--scene-assets", str(asset_file), "--output", str(out),
                 "--width", "64", "--height", "96", "--fps", "24"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["state"] == "DELIVERED" and r["ffprobe_full_decode"] is True
    assert r["video_ref"] == "video.mp4" and r["total_duration_seconds"] == 24
    assert [s["duration_frames"] for s in r["scene_timeline"]] == [72, 144, 216, 144]
    assert [s["start_frame"] for s in r["scene_timeline"]] == [0, 72, 216, 432]
    assert [s["scene_id"] for s in r["assets"]] == ["s1", "s2", "s3", "s4"]
    assert r["assets"][1]["asset_origin"] == "HUMAN_SUPPLIED"
    assert all(s["script_segments"][0]["spoken_text"] == "Planned " + s["scene_id"] for s in r["scene_timeline"])
    assert r["audio_mode"] == "SILENT_AAC" and r["generation_performed"] is False
    assert r["provenance_mode"] == "OWNER_DIRECT_IMPORT" and r["selection_provenance"] == "OWNER_ASSUMPTION"
    assert r["rights_status"] == "UNKNOWN" and r["realization_claim"] is False
    assert r["publication_status"] == "NOT_ATTEMPTED" and r["factual_status"] == "UNVERIFIED"
    assert r["native_witness_reverified"] is False
    assert r["brain_receipt_validation"] == "NOT_APPLICABLE"
    assert r["video_verification"]["frame_count"] == 576
    assert (out / "custody/e01/source_package.json").read_bytes() == package.read_bytes()
    assert not (out / "output.mp4").exists()
    persisted = json.loads((out / "custody" / r["render"]["manifest_ref"]).read_bytes())
    observed = persisted["output"]["verification"]
    assert (observed["codec"], observed["pixel_format"], observed["frame_count"]) == ("h264", "yuv420p", 576)
    assert (observed["width"], observed["height"], observed["fps"]) == (64, 96, 24)
    assert observed["audio"]["codec"] == "aac"
    # Verify is readback, not rerender. Reject duplicate run before any new effect.
    from ai_commerce.render import FFmpegRenderer
    monkeypatch.setattr(FFmpegRenderer, "render", forbidden)
    assert main(["creative-e2e", "verify-package", "--run", str(out), "--full-decode"]) == 0
    assert json.loads(capsys.readouterr().out) == r
    with pytest.raises(E01Error, match="PACKAGE_OUTPUT_NOT_EMPTY"):
        run_package(package, assets, out, owner_receipt=receipt)
    movie = out / "video.mp4"
    original = movie.read_bytes()
    movie.write_bytes(original + b"x")
    with pytest.raises(E01Error, match="PACKAGE_OUTPUT_MISMATCH"):
        verify_package(out)
    movie.write_bytes(original)
    # Independent source package and receipt binding cannot be silently upgraded.
    req = out / "custody/e01/package_request.json"
    original_request = req.read_bytes()
    changed = json.loads(original_request)
    changed["scene_timeline"][0]["duration_frames"] -= 1
    req.write_bytes(canonical_bytes(changed))
    with pytest.raises(E01Error, match="PACKAGE_REQUEST_MISMATCH"):
        verify_package(out)
    req.write_bytes(original_request)
    src = out / "custody/e01/source_package.json"
    src.write_bytes(src.read_bytes() + b" ")
    with pytest.raises(E01Error):
        verify_package(out)


@pytest.mark.parametrize("failure", ["missing", "extra", "tampered", "generated", "granted", "brain",
                                       "wrong_digest", "nonintegral", "duplicate", "duplicate_content", "traversal", "nonempty", "bad_receipt"])
def test_reject_invalid_before_render(tmp_path, failure, monkeypatch):
    package, receipt, payload = make_owner(tmp_path)
    assets = stills(tmp_path)
    output = tmp_path / "out"
    opts = {"owner_receipt": receipt}
    if failure == "missing":
        assets.pop("s4")
    elif failure == "extra":
        assets["bad"] = assets["s1"]
    elif failure == "tampered":
        package.write_bytes(package.read_bytes() + b" ")
    elif failure in ("generated", "granted", "brain", "nonintegral"):
        if failure == "generated":
            payload["production_spec"]["media_targets"][0]["generation_status"] = "GENERATED"
        elif failure == "granted":
            payload["rights_status"] = "GRANTED"
        elif failure == "brain":
            payload["schema"] = "A03BrainProductionPackage.v1"
            payload["provenance"] = "BRAIN_WITNESSED"
        else:
            payload["production_spec"]["scenes"][0]["duration_seconds"] = 0.01
        package.write_bytes(canonical_bytes(payload))
        opts = {"package_sha256": sha256_bytes(package.read_bytes())}
    elif failure == "wrong_digest":
        opts = {"package_sha256": "0"*64}
    elif failure == "duplicate":
        assets["s2"] = dict(assets["s1"])
    elif failure == "duplicate_content":
        Path(assets["s2"]["path"]).write_bytes(Path(assets["s1"]["path"]).read_bytes())
    elif failure == "bad_receipt":
        data = json.loads(receipt.read_bytes())
        data["r3_sha256"] = "0"*64
        receipt.write_bytes(canonical_bytes(data))
    elif failure == "traversal":
        assets["s1"]["path"] = str(tmp_path / ".." / tmp_path.name / "still-1.png")
    else:
        output.mkdir()
        (output / "existing").write_text("keep")
    from ai_commerce.render import FFmpegRenderer
    monkeypatch.setattr(FFmpegRenderer, "render", lambda *_: pytest.fail("Unexpected render"))
    with pytest.raises(ValueError):
        run_package(package, assets, output, width=64, height=96, **opts)
    assert not (output / "custody").exists()


def test_existing_brain_consumer_receipt_positive_and_bound(tmp_path, staged):
    store, mint, accept, resume = staged
    data = make()
    data["r3"]["production_spec"] = spec().to_dict()
    result = accept(mint(data))
    receipt_dir = tmp_path / "receipts"
    args = resume.consumer_args(result)
    receipt = accept_a03_brain_production_package(**{**args, "receipt_dir": receipt_dir})
    path = store._path("brain-production-packages", result.package_sha256)
    receipt_path = receipt_dir / f"{receipt.receipt_id}.json"
    assets = stills(tmp_path)
    with pytest.raises(E01Error, match="PACKAGE_BRAIN_RECEIPT_REQUIRED"):
        run_package(path, assets, tmp_path / "missing-receipt", package_sha256=result.package_sha256)
    with pytest.raises(E01Error, match="PACKAGE_BRAIN_RECEIPT_MISMATCH"):
        run_package(path, assets, tmp_path / "wrong-receipt", a04_receipt=receipt_path,
                    a04_handoff_receipt_id="a04brain-"+"0"*64)
    output = tmp_path / "brain-preview"
    r = run_package(path, assets, output, a04_receipt=receipt_path,
                    a04_handoff_receipt_id=receipt.receipt_id, width=64, height=96, fps=2, silence=False)
    assert r["provenance_mode"] == "BRAIN_WITNESSED"
    assert r["a04_handoff_receipt_id"] == receipt.receipt_id
    assert r["native_witness_reverified"] is False
    assert r["brain_receipt_validation"] == "EXISTING_RECEIPT_ID_AND_PACKAGE_BINDING_ONLY"
    assert r["generation_performed"] is False and r["audio_mode"] == "NO_AUDIO_TRACK"
    assert r["total_duration_seconds"] == 24
    assert verify_package(output) == r
    # A rehashed manifest cannot uplift a source binding into native authentication.
    manifest = output / "custody/e01/package_manifest.json"
    good = manifest.read_bytes()
    forged = json.loads(good)
    forged["native_witness_reverified"] = True
    forged["record_sha256"] = sha256_bytes(canonical_bytes({k: v for k, v in forged.items()
                                                          if k != "record_sha256"}))
    manifest.write_bytes(canonical_bytes(forged))
    with pytest.raises(E01Error, match="PACKAGE_MANIFEST_MISMATCH"):
        verify_package(output)
    manifest.write_bytes(good)
    req = output / "custody/e01/package_request.json"
    request = json.loads(req.read_bytes())
    request["brain_receipt_validation"] = "NATIVE_AUTHENTICATED"
    req.write_bytes(canonical_bytes(request))
    with pytest.raises(E01Error, match="PACKAGE_REQUEST_MISMATCH"):
        verify_package(output)

def test_duplicate_json_scene_key_is_rejected(tmp_path):
    from ai_commerce.operations.errors import ManifestValidationError
    package, receipt, _ = make_owner(tmp_path)
    stills(tmp_path)
    mapping = tmp_path / "duplicated.json"
    mapping.write_bytes(b'{"s1":{},"s1":{}}')
    with pytest.raises(ManifestValidationError, match="Duplicate JSON key"):
        run_package(package, mapping, tmp_path / "output", owner_receipt=receipt)
    assert not (tmp_path / "output").exists()


def test_losing_same_package_claim_never_imports_or_renders(tmp_path, monkeypatch):
    from ai_commerce.operations import ArtifactRegistry, LocalMediaRunner
    from ai_commerce.render import FFmpegRenderer
    package, receipt, _ = make_owner(tmp_path)
    assets = stills(tmp_path)
    output = tmp_path / "race"
    original_put = ArtifactRegistry.put_immutable
    claims = []
    def lost(registry, relative, content):
        if relative == "e01/source_package.json":
            # Reproduce another writer claiming the identical package first.
            assert original_put(registry, relative, content) is True
            claims.append(relative)
            return original_put(registry, relative, content)
        pytest.fail("Losing writer attempted another immutable write")
    monkeypatch.setattr(ArtifactRegistry, "put_immutable", lost)
    monkeypatch.setattr(LocalMediaRunner, "import_file", lambda *_: pytest.fail("Unexpected import"))
    monkeypatch.setattr(FFmpegRenderer, "render", lambda *_: pytest.fail("Unexpected render"))
    with pytest.raises(E01Error, match="PACKAGE_OUTPUT_NOT_EMPTY"):
        run_package(package, assets, output, owner_receipt=receipt)
    assert claims == ["e01/source_package.json"]
    assert not (output / "video.mp4").exists()
    assert not (output / "custody/e01/package_manifest.json").exists()


@pytest.mark.parametrize("provider", [False, True])
def test_direct_s3_preview_and_a08_require_owner_readback(direct, tmp_path, provider):
    from ai_commerce.production_orchestration import a03_brain_acceptance as m
    from ai_commerce.distribution.a03_assisted import export_a03_package, inspect_a03_package
    from test_a03_brain_acceptance import _body, _transfer
    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    accepted = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, _body(task)))
    status, _, readiness = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED"
    package = store._path("brain-production-packages", accepted.package_sha256)
    raw = package.read_bytes()
    assets = {}
    original = provider_fixture(tmp_path) if provider else None
    for i, scene in enumerate(json.loads(raw)["spec"]["scenes"]):
        if provider:
            assets[scene["scene_id"]] = original
        else:
            image = tmp_path / f"direct-{i}.png"
            image.write_bytes(png(i * 40 + 10))
            assets[scene["scene_id"]] = {"path": str(image), "asset_origin": "SYNTHETIC_FIXTURE"}
    out = tmp_path / "direct-preview"
    with pytest.raises(E01Error, match="PACKAGE_DIRECT_READINESS_UNVERIFIED"):
        run_package(package, assets, out, width=64, height=96)
    assert not out.exists()
    caption = {}
    if provider:
        srt = tmp_path / "provider-direct.srt"
        srt.write_bytes("1\n00:00:00,000 --> 00:00:00,500\nPlanned preview only\n\n".encode())
        caption = {"subtitles_srt": srt, "subtitle_origin": "SYNTHETIC_FIXTURE"}
    result = run_package(package, assets, out, width=64, height=96, silence=False,
                         direct_owner=owner, direct_a10_request_sha256=key, **caption)
    if provider:
        assert result["audio_clock_only"] is True and result["audio_mode"] == "NO_AUDIO_TRACK"
        assert result["speech_sync"] == "NOT_ESTABLISHED"
        assert (out / "subtitles.srt").read_bytes() == srt.read_bytes()
    assert result["provenance_mode"] == "LOCAL_MARK_D_TRANSFER"
    assert result["direct_readiness_sha256"] == sha256_bytes(canonical_bytes(readiness))
    assert result["brain_receipt_validation"] == "DIRECT_OWNER_READBACK"
    assert result["ffprobe_full_decode"] is True and result["generation_performed"] is False
    assert result == verify_package(out, direct_owner=owner)
    with pytest.raises(E01Error, match="PACKAGE_DIRECT_READINESS_UNVERIFIED"):
        verify_package(out)
    exported = tmp_path / "direct-a08"
    output = export_a03_package(out, exported, channel="tiktok", direct_owner=owner)
    assert output["provenance_mode"] == "LOCAL_MARK_D_TRANSFER"
    assert output["publication_status"] == "NOT_ATTEMPTED"
    assert bool(output["disclosure"]) is provider
    if provider:
        assert (exported / "subtitles.srt").read_bytes() == srt.read_bytes()
        assert output["speech_sync"] == "NOT_ESTABLISHED"
    assert inspect_a03_package(exported)["inspection"]["scope"] == "BYTE_INTEGRITY_ONLY"
    assert inspect_a03_package(exported, source=out, direct_owner=owner) == output
    package.write_bytes(raw + b" ")
    with pytest.raises(E01Error, match="PACKAGE_DIRECT_READINESS_UNVERIFIED"):
        verify_package(out, direct_owner=owner)


def provider_fixture(root, name="provider", aspect="16:9", color=20):
    """Synthetic receipt fixture only; no actual provider call or evidence claim."""
    from PIL import Image
    dims = (32, 18) if aspect == "16:9" else (18, 32)
    image = root / (name + ".png")
    Image.new("RGB", dims, (color, 30, 170)).save(image)
    prompt = "Synthetic receipt fixture"
    intent = {"schema": "FlowSingleImageCapabilityIntent.v1",
              "source": "Google Flow standard Image UI", "state": "PRE_SEND_INTENT",
              "max_displayed_credits": 0, "max_outputs": 1, "model": "Nano Banana 3",
              "aspect": aspect, "resolution": "2K", "prompt": prompt,
              "prompt_sha256": sha256_bytes(prompt.encode()), "owner_approval": "fixture"}
    receipt = {"schema": "FlowSingleImageCapabilityReceipt.v1", "intent_sha256": sha256_bytes(canonical_bytes(intent)),
               "status": "GENERATED_DOWNLOADED_VERIFIED", "native_flow_observed": True,
               "full_decode_verified": True, "product_evidence": "NOT_ESTABLISHED",
               "publication": "NOT_ATTEMPTED", "training": "NOT_ADMITTED", "model_observed": intent["model"],
               "aspect": aspect, "resolution_ui": "2K", "download": "original 2K",
               "format": "PNG", "image_mode": "RGB", "asset_id": name, "outputs": 1,
               "submit_calls": 1, "displayed_credit_cost": 0, "sha256": sha256_bytes(image.read_bytes()),
               "size_bytes": image.stat().st_size, "dimensions": list(dims)}
    visual = {"schema": "FlowVisualReview.v1", "receipt_sha256": sha256_bytes(canonical_bytes(receipt)),
              "original_preserved": True, "watermark_visible": True}
    proof = {}
    for kind, obj in (("intent", intent), ("receipt", receipt), ("visual_review", visual)):
        path = root / f"{name}-{kind}.json"
        path.write_bytes(canonical_bytes(obj))
        proof[f"{kind}_path"] = str(path)
        proof[f"{kind}_sha256"] = sha256_bytes(path.read_bytes())
    return {"path": str(image), "asset_origin": "PROVIDER_GENERATED", "provider_proof": proof}


@pytest.mark.parametrize("distinct", [False, True])
def test_provider_origin_package_and_a08_fixture(tmp_path, distinct):
    from ai_commerce.distribution.a03_assisted import export_a03_package, inspect_a03_package
    from ai_commerce.bridge import BridgeStore
    from ai_commerce.operations import ArtifactRegistry
    package, receipt, _ = make_owner(tmp_path)
    if distinct:
        rows = {f"s{i}": provider_fixture(tmp_path, f"p{i}", "9:16", i * 40) for i in range(1, 5)}
    else:
        row = provider_fixture(tmp_path)
        rows = {f"s{i}": row for i in range(1, 5)}
    out = tmp_path / "preview"
    result = run_package(package, rows, out, owner_receipt=receipt, width=54, height=96, fps=2, silence=False)
    assert result == verify_package(out)
    assert result["total_duration_seconds"] == 24
    assert result["ffprobe_full_decode"] and not result["generation_performed"] and not result["realization_claim"]
    assert len({a["job_id"] for a in result["assets"]}) == (4 if distinct else 1)
    assert len({a["link_id"] for a in result["assets"]}) == 4
    store = BridgeStore(ArtifactRegistry(out / "custody"))
    for a in result["assets"]:
        proof = a["provider_proof"]
        assert a["asset_origin"] == "PROVIDER_GENERATED"
        assert proof["provider"] == "google_flow" and proof["watermark_visible"] is True
        assert proof["provider_attested"] is False and proof["rights_status"] == "UNKNOWN"
        assert proof["aspect_adaptation"] == {"method": "FIT_PAD",
            "source_dimensions": [18, 32] if distinct else [32, 18],
            "canvas_dimensions": [54, 96], "distortion": False, "crop": False}
        link = store.load(a["link_ref"])
        assert link.provenance_class == "MODEL_GENERATED" and link.realization_claim is False
        assert link.provider_request_ref.endswith(proof["receipt_sha256"] + "/receipt.json")
    export = tmp_path / "a08"
    bundle = export_a03_package(out, export, channel="tiktok")
    assert bundle == inspect_a03_package(export, source=out)
    assert bundle["disclosure"]["ai_generated_visuals"] is True and bundle["disclosure"]["watermark_visible"] is True
    assert len(bundle["disclosure"]["scenes"]) == 4
    assert bundle["disclosure"]["publication_authority"] == "NONE"
    assert "AI-generated visual disclosure checklist" in (export / "publish-instructions.md").read_text()
    manifest_path = out / "custody/e01/package_manifest.json"
    manifest_raw = manifest_path.read_bytes()
    changed = json.loads(manifest_raw)
    changed["assets"][0]["asset_origin"] = "HUMAN_SUPPLIED"
    manifest_path.write_bytes(canonical_bytes(changed))
    with pytest.raises(E01Error, match="FLOW_PROVIDER_ORIGIN_RELABELED"):
        verify_package(out)
    manifest_path.write_bytes(manifest_raw)
    proof_path = out / "custody" / store.load(result["assets"][0]["link_ref"]).provider_request_ref
    raw = proof_path.read_bytes()
    proof_path.write_bytes(raw + b" ")
    with pytest.raises(E01Error, match="FLOW_PROVIDER_PIN_MISMATCH"):
        verify_package(out)


@pytest.mark.parametrize("problem", ["missing", "bad_pin", "false_watermark", "missing_watermark",
                                     "changed_bytes", "relabel", "mixed_origin", "wrong_dimensions", "cost"])
def test_provider_origin_invalid_before_import(tmp_path, monkeypatch, problem):
    from ai_commerce.operations import LocalMediaRunner
    package, receipt, _ = make_owner(tmp_path)
    row = provider_fixture(tmp_path)
    proof = row["provider_proof"]
    rows = {f"s{i}": row for i in range(1, 5)}
    def replace(kind, field, value=None, delete=False):
        path = Path(proof[f"{kind}_path"])
        obj = json.loads(path.read_bytes())
        if delete:
            obj.pop(field)
        else:
            obj[field] = value
        path.write_bytes(canonical_bytes(obj))
        proof[f"{kind}_sha256"] = sha256_bytes(path.read_bytes())
        if kind == "receipt":
            replace("visual_review", "receipt_sha256", proof["receipt_sha256"])
    if problem == "missing":
        row.pop("provider_proof")
    elif problem == "bad_pin":
        proof["receipt_sha256"] = "0" * 64
    elif problem == "false_watermark":
        replace("visual_review", "watermark_visible", False)
    elif problem == "missing_watermark":
        replace("visual_review", "watermark_visible", delete=True)
    elif problem == "changed_bytes":
        path = Path(row["path"])
        path.write_bytes(path.read_bytes() + b"x")
    elif problem == "relabel":
        row["asset_origin"] = "HUMAN_SUPPLIED"
    elif problem == "mixed_origin":
        rows["s4"] = {"path": row["path"], "asset_origin": "HUMAN_SUPPLIED"}
    elif problem == "wrong_dimensions":
        replace("receipt", "dimensions", [64, 36])
    elif problem == "cost":
        replace("receipt", "displayed_credit_cost", 1)
    monkeypatch.setattr(LocalMediaRunner, "import_file", lambda *_args, **_kwargs: pytest.fail("invalid input imported"))
    out = tmp_path / "preview"
    with pytest.raises(E01Error):
        run_package(package, rows, out, owner_receipt=receipt, width=54, height=96, fps=2, silence=False)
    assert not out.exists()

def _motion_clip(path, *, fps=2, frames=6):
    import subprocess
    rgb = b"".join(bytes((i * 31 % 256, 200 - i * 15 % 200, 40)) * 16 * 16
                   for i in range(frames))
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "rawvideo",
                    "-pix_fmt", "rgb24", "-s", "16x16", "-r", str(fps),
                    "-i", "pipe:0", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-threads", "1", "-an", str(path)], input=rgb, check=True)
    return path


def test_motion_package_timeout_budget_exact_and_bounded(tmp_path):
    from ai_commerce.e2e import a03_package_bridge as bridge
    from ai_commerce.operations import ArtifactRegistry, LocalMediaRunner
    from ai_commerce.media import MediaRequest
    from ai_commerce.render import Canvas, FFmpegRenderer, RenderItem, RenderPlan, SourceMediaRef

    # Metadata-only budget cases use an actual registered tiny fixture asset.
    # The long declared lengths are not rendered or asserted as source timing.
    registry = ArtifactRegistry(tmp_path / "budget")
    media = LocalMediaRunner(registry)
    clip = _motion_clip(tmp_path / "budget.mp4")
    movie = media.import_file(MediaRequest(source_path=clip, mime_type="video/mp4"))
    source = SourceMediaRef.from_manifest(movie, manifest_ref=media.manifest_ref(movie.job_id))
    still_path = tmp_path / "budget.png"
    still_path.write_bytes(png(17))
    still = media.import_file(MediaRequest(source_path=still_path, mime_type="image/png"))
    image = SourceMediaRef.from_manifest(still, manifest_ref=media.manifest_ref(still.job_id))
    canvas = Canvas(1080, 1920, 24)
    for frames, expected in ((120, 60), (121, 61), (882, 251), (4320, 1110),
                             (14280, 3600), (10**30, 3600)):
        plan = RenderPlan(canvas, (RenderItem(source, 0, frames),), contract_version=2)
        assert bridge._package_render_timeout(plan) == expected
        assert bridge._package_renderer(registry, plan).timeout == expected
        restored = RenderPlan.from_dict(plan.to_dict())
        assert bridge._package_renderer(registry, restored).timeout == expected
    # Same frame/pixel workload, not an fps/duration float approximation.
    half_area = RenderPlan(Canvas(540, 1920, 60), (RenderItem(source, 0, 882),), contract_version=2)
    assert bridge._package_render_timeout(half_area) == 141
    long_still = RenderPlan(canvas, (RenderItem(image, 0, 10**6),))
    assert bridge._package_renderer(registry, long_still).timeout == 60
    assert FFmpegRenderer(registry, timeout_seconds=1).timeout == 1
    with pytest.raises(ValueError, match="validated RenderPlan"):
        bridge._package_render_timeout(None)
    with pytest.raises(ValueError, match="Unsupported renderer plan version"):
        RenderPlan(canvas, (RenderItem(source, 0, 882),), contract_version=3)
    with pytest.raises(ValueError, match="explicit RenderPlan v2"):
        RenderPlan(canvas, (RenderItem(source, 0, 882),))


def test_motion_package_timeout_is_terminal_and_no_delivery(tmp_path, monkeypatch):
    import subprocess
    from ai_commerce.e2e import a03_package_bridge as bridge
    package, receipt, _ = make_owner(tmp_path)
    assets = stills(tmp_path)
    clip = _motion_clip(tmp_path / "timeout-motion.mp4")
    assets["s1"] = {"path": str(clip), "asset_origin": "LOCAL_IMPORTED_PREVIEW"}
    # Exercise the actual ToolRunner TimeoutExpired -> immutable FAILED mapping
    # on a synthetic fixture; only the ENCODE child is replaced, no live replay.
    monkeypatch.setattr(bridge, "_package_render_timeout", lambda plan: 251)
    original_run = subprocess.run
    calls = []
    def timed_encode(argv, *args, **kwargs):
        if "-filter_complex" in argv:
            calls.append(kwargs["timeout"])
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return original_run(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, "run", timed_encode)
    out = tmp_path / "timed-out"
    with pytest.raises(E01Error, match="PACKAGE_RENDER_FAILED"):
        run_package(package, assets, out, owner_receipt=receipt, width=64, height=96,
                    fps=2, silence=False, allow_motion=True)
    assert calls == [251]
    jobs = list((out / "custody" / "render-jobs").glob("*/manifest.json"))
    assert len(jobs) == 1
    record = json.loads(jobs[0].read_bytes())
    assert record["state"] == "FAILED" and record["output"] is None
    assert record["error"]["code"] == "RENDER_TIMEOUT" and record["error"]["stage"] == "ENCODE"
    diag = json.loads((out / "custody" / record["diagnostics"]["ref"]).read_bytes())
    assert [(c["stage"], c["timeout_seconds"], c["timed_out"]) for c in diag["commands"] if c["stage"] == "ENCODE"] == [
        ("ENCODE", 251, True)]
    assert not (out / "video.mp4").exists()


@pytest.mark.parametrize("local_voice", [False, True])
def test_real_mixed_motion_package_and_a08(tmp_path, local_voice, monkeypatch):
    from ai_commerce.distribution.a03_assisted import export_a03_package, inspect_a03_package
    from ai_commerce.e2e import a03_package_bridge as bridge
    actual_budget = bridge._package_render_timeout
    budgets = []
    def observed_budget(plan):
        budget = actual_budget(plan)
        budgets.append((plan.digest, budget))
        return budget
    monkeypatch.setattr(bridge, "_package_render_timeout", observed_budget)
    package, receipt, _ = make_owner(tmp_path)
    assets = stills(tmp_path)
    clip = _motion_clip(tmp_path / "motion.mp4")
    origin = "LOCAL_IMPORTED_PREVIEW" if local_voice else "SYNTHETIC_FIXTURE"
    assets["s1"] = {"path": str(clip), "asset_origin": origin}
    kwargs = {}
    if local_voice:
        from test_a06_m6_audio_srt_assisted import wav
        kwargs = {"audio_wav": wav(tmp_path / "local-voice.wav"), "audio_origin": origin}
    srt = tmp_path / "captions.srt"
    srt.write_bytes(b"1\n00:00:00,000 --> 00:00:02,000\nFixture only\n")
    out = tmp_path / "mixed"
    result = run_package(package, assets, out, owner_receipt=receipt, width=64, height=96, fps=2,
                         silence=False, allow_motion=True, subtitles_srt=srt,
                         subtitle_origin=origin, **kwargs)
    assert result["schema_version"] == "E01PackageManifest.v2"
    assert result["video_verification"]["frame_count"] == 48
    import subprocess
    pixels = subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-i",
        str(out / "video.mp4"), "-frames:v", "6", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
    assert len(pixels) == 6 * 64 * 96 * 3
    reds = [pixels[i * 64 * 96 * 3 + (48 * 64 + 32) * 3] for i in range(6)]
    assert all(a + 15 < b for a, b in zip(reds, reds[1:]))
    if local_voice:
        assert result["audio_origin"] == result["subtitle_origin"] == origin
        assert result["audio_activity"] == "NONZERO_PCM_NOT_SPEECH"
        assert result["speech_sync"] == "NOT_ESTABLISHED"
        assert result["video_verification"]["audio"]["duration"] == "24"
    else:
        assert result["video_verification"]["audio"] is None
    assert result["ffprobe_full_decode"] is True
    assert result["realization_claim"] is result["generation_performed"] is False
    assert result["assets"][0]["media_kind"] == "video"
    assert result["assets"][0]["mime_type"] == "video/mp4"
    assert result["assets"][0]["sha256"] == sha256_bytes(clip.read_bytes())
    assert all(a["media_kind"] == "image" for a in result["assets"][1:])
    assert verify_package(out) == result
    assert len(budgets) >= 3 and len(set(budgets)) == 1 and budgets[0][1] == 60
    export = tmp_path / "bundle"
    bundle = export_a03_package(out, export, channel="tiktok")
    assert bundle == inspect_a03_package(export, source=out)
    assert bundle["disclosure"] is None
    if local_voice:
        assert bundle["audio_origin"] == bundle["subtitle_origin"] == origin
        assert bundle["speech_sync"] == "NOT_ESTABLISHED"
        assert bundle["inspection"]["publication_authority"] == "NONE"
    assert bundle["publication_status"] == "NOT_ATTEMPTED"
    assert b"Original clip audio omitted" in (export / "publish-instructions.md").read_bytes()
    assert (export / "subtitles.srt").read_bytes() == srt.read_bytes()
    assert sha256_bytes((export / "video.mp4").read_bytes()) == result["output_sha256"]
    # A portable copy cannot become a v1 still or a provider-attested motion
    # asset merely by relabeling and recomputing the outer digest.
    from ai_commerce.creative_quality.critic import package_preflight_advisory, Error
    manifest = json.loads((export / "e01" / "package_manifest.json").read_bytes())
    for changed in ({**manifest, "schema_version": "E01PackageManifest.v1"},
                    {**manifest, "assets": [{**manifest["assets"][0], "asset_origin": "PROVIDER_GENERATED"},
                                            *manifest["assets"][1:]]}):
        changed["record_sha256"] = sha256_bytes(canonical_bytes(
            {k: v for k, v in changed.items() if k != "record_sha256"}))
        with pytest.raises(Error, match="motion"):
            package_preflight_advisory(json.loads(package.read_bytes()), changed)
    # Confirm exact asset binding, not just output video digest.
    from ai_commerce.operations import ArtifactRegistry, LocalMediaRunner
    registry = ArtifactRegistry(out / "custody")
    artifact = LocalMediaRunner(registry).load(result["assets"][0]["job_id"],
                                               result["assets"][0]["attempt"]).to_dict()["result"]["artifact"]
    copied = registry.safe_path(artifact["path"])
    copied.write_bytes(copied.read_bytes() + b"tamper")
    from ai_commerce.operations.errors import ArtifactCorruptError
    with pytest.raises(ArtifactCorruptError, match="recorded SHA256/size"):
        verify_package(out)


@pytest.mark.parametrize("mode", ["no-opt-in", "provider-proof", "short", "wrong-fps"])
def test_motion_package_rejects_invalid_source(tmp_path, mode):
    package, receipt, _ = make_owner(tmp_path)
    assets = stills(tmp_path)
    clip = _motion_clip(tmp_path / "motion.mp4", frames=5 if mode == "short" else 6,
                        fps=3 if mode == "wrong-fps" else 2)
    assets["s1"] = {"path": str(clip), "asset_origin": "SYNTHETIC_FIXTURE"}
    if mode == "provider-proof":
        assets["s1"] = {"path": str(clip), "asset_origin": "PROVIDER_GENERATED", "provider_proof": {}}
    out = tmp_path / "rejected"
    with pytest.raises(E01Error, match={
        "no-opt-in": "PACKAGE_ASSET_PATH", "provider-proof": "FLOW_PROVIDER_PROOF_REQUIRED",
        "short": "PACKAGE_RENDER_FAILED", "wrong-fps": "PACKAGE_RENDER_FAILED",
    }[mode]):
        run_package(package, assets, out, owner_receipt=receipt, width=64, height=96, fps=2,
                    silence=False, allow_motion=mode != "no-opt-in")
    assert not (out / "video.mp4").exists()
    if mode in ("no-opt-in", "provider-proof"):
        assert not out.exists()

def video_provider_fixture(root, package, reference):
    """Synthetic provider-observation records and actually decoded local MP4."""
    import subprocess
    clip = root / "reported-video.mp4"
    pixels = b"".join(bytes((i*17, 100, 20)) * 18*32 for i in range(12))
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                    "-s", "18x32", "-r", "2", "-i", "pipe:0", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-threads", "1", "-an", str(clip)],
                   input=pixels, check=True)
    ref_path = Path(reference["provider_proof"]["receipt_path"])
    ref = json.loads(ref_path.read_bytes())
    prompt = "Synthetic local test, camera move."
    intent = {"schema": "FlowSingleVideoCapabilityIntent.v1-exploratory",
              "state": "PRE_SUBMIT_VERIFIED", "purpose": "FICTIONAL_CAPABILITY_TEST_ONLY",
              "product_evidence": "NOT_ESTABLISHED", "rights": "UNKNOWN",
              "scene_id": "s2", "package_sha256": sha256_bytes(package.read_bytes()),
              "owner_approval_message": "fixture-only",
              "observed_model": "Omni 1.2 Flash", "mode": "Frames to Video, first frame only",
              "aspect": "9:16", "resolution": "360p", "outputs": 1, "duration_seconds": 6,
              "owner_scope": {"outputs": 1, "duration_seconds": 6, "max_existing_credits": 10,
                              "purchase": False, "retry_if_unknown": False, "publication": False},
              "displayed_credit_cost": 6, "music_requested": False,
              "prompt": prompt, "prompt_sha256": sha256_bytes(prompt.encode()),
              "source_provider_receipt_sha256": sha256_bytes(ref_path.read_bytes()),
              "source_asset_id": ref["asset_id"], "reference_sha256": ref["sha256"]}
    if ref.get("status") == "UPLOADED_EXISTING_IMAGE_READBACK_VERIFIED":
        intent["reference_native_readback_sha256"] = ref["native_readback_sha256"]
    receipt = {"schema": "FlowSingleVideoCapabilityReceipt.v1-exploratory",
               "status": "GENERATED_DOWNLOADED_VERIFIED", "intent_sha256": sha256_bytes(canonical_bytes(intent)),
               "provider": "google_flow", "native_ui_observed": True,
               "cryptographic_provider_attestation": False,
               "local_provenance": "FLOW_UI_REPORTED_AND_ORIGINAL_DOWNLOAD_VERIFIED",
               "source_asset_id": ref["asset_id"], "asset_id": "video-fixture",
               "observed_model": intent["observed_model"], "observed_mode": intent["mode"],
               "resolution_ui": intent["resolution"], "aspect": intent["aspect"],
               "duration_ui_seconds": 6, "outputs": 1, "submit_calls": 1, "displayed_cost": 6,
               "download": "360p original size", "product_evidence": "NOT_ESTABLISHED", "rights": "UNKNOWN",
               "publication": "NOT_ATTEMPTED", "training": "NOT_ADMITTED",
               "technical": {"original_sha256": sha256_bytes(clip.read_bytes()), "size_bytes": clip.stat().st_size,
                             "decoded_frames": 12, "original_video": {"codec": "h264", "duration": 6, "fps": 2,
                                                                       "frames": 12, "width": 18, "height": 32}},
               "q4": {"technical_status": "SUPPORTED", "watermark_visible": True,
                      "claim": "NOT_ESTABLISHED", "creative_status": "PARTIAL_FICTIONAL_MOTION_ONLY"}}
    proof = {"reference_receipt_path": str(ref_path), "reference_receipt_sha256": sha256_bytes(ref_path.read_bytes())}
    for kind, obj in (("intent", intent), ("receipt", receipt)):
        path = root / f"video-{kind}.json"
        path.write_bytes(canonical_bytes(obj))
        proof[f"{kind}_path"] = str(path)
        proof[f"{kind}_sha256"] = sha256_bytes(path.read_bytes())
    return {"path": str(clip), "asset_origin": "PROVIDER_GENERATED", "provider_proof": proof}


def test_provider_video_exact_scene_and_manual_disclosure(tmp_path):
    from ai_commerce.distribution.a03_assisted import export_a03_package, inspect_a03_package
    from ai_commerce.creative_quality.critic import package_preflight_advisory, Error
    package, receipt, _ = make_owner(tmp_path)
    still = provider_fixture(tmp_path, "source", "9:16")
    assets = stills(tmp_path)
    assets["s1"] = still
    assets["s2"] = video_provider_fixture(tmp_path, package, still)
    out = tmp_path / "provider-motion"
    result = run_package(package, assets, out, owner_receipt=receipt, width=54, height=96,
                         fps=2, silence=False, allow_motion=True)
    assert verify_package(out) == result
    assert result["schema_version"] == "E01PackageManifest.v2"
    assert result["video_verification"]["frame_count"] == 48
    assert result["video_verification"]["audio"] is None
    assert result["realization_claim"] is result["generation_performed"] is False
    proof = result["assets"][1]["provider_proof"]
    assert proof["scene_id"] == "s2" and proof["frame_count"] == 12
    assert proof["proof_kind"] == "FLOW_VIDEO_UI_OBSERVED_V1"
    assert proof["provider_attested"] is False and proof["source_audio"] == "OMITTED"
    assert not {"reference_status", "reference_origin", "reference_native_readback_sha256",
                "reference_pixel_identical"} & set(proof)
    export = tmp_path / "a08"
    bundle = export_a03_package(out, export, channel="tiktok")
    assert bundle == inspect_a03_package(export, source=out)
    assert inspect_a03_package(export)["inspection"]["scope"] == "BYTE_INTEGRITY_ONLY"
    assert bundle["publication_status"] == "NOT_ATTEMPTED"
    assert bundle["disclosure"]["publication_authority"] == "NONE"
    assert bundle["disclosure"]["scenes"][1]["media_kind"] == "video"
    assert bundle["disclosure"]["scenes"][1]["provider_attested"] is False
    assert "not provider attestation" in (export / "publish-instructions.md").read_text()
    # A portable re-seal cannot claim an image-only schema or move the video proof
    # into a different scene. Original source readback must independently bind it.
    path = out / "custody/e01/package_manifest.json"
    raw = path.read_bytes()
    manifest = json.loads(raw)
    stripped = [{k: v for k, v in a.items() if k not in ("mime_type", "media_kind")} for a in manifest["assets"]]
    stripped[1] = {**stripped[1], "provider_proof": {k: v for k, v in proof.items() if k != "proof_kind"}}
    swapped_assets = list(manifest["assets"]); swapped_timeline = list(manifest["scene_timeline"])
    swapped_assets[1], swapped_assets[3] = swapped_assets[3], swapped_assets[1]
    swapped_timeline[1], swapped_timeline[3] = swapped_timeline[3], swapped_timeline[1]
    invented_assets = list(manifest["assets"]); invented_timeline = list(manifest["scene_timeline"])
    invented_assets[1] = {**invented_assets[1], "scene_id": "invented", "provider_proof": {**proof, "scene_id": "invented"}}
    invented_timeline[1] = {**invented_timeline[1], "scene_id": "invented"}
    for bad in ({**manifest, "schema_version": "E01PackageManifest.v1",
                 "assets": [{k: v for k, v in a.items() if k not in ("mime_type", "media_kind")}
                            for a in manifest["assets"]]},
                {**manifest, "schema_version": "E01PackageManifest.v1", "assets": stripped},
                {**manifest, "assets": [*manifest["assets"], None]},
                {**manifest, "assets": [*manifest["assets"], "extraneous"]},
                {**manifest, "scene_timeline": [*manifest["scene_timeline"][:-1], None]},
                {**manifest, "video_verification": None},
                {**manifest, "assets": swapped_assets, "scene_timeline": swapped_timeline},
                {**manifest, "assets": invented_assets, "scene_timeline": invented_timeline},
                {**manifest, "assets": [manifest["assets"][0],
                 {**manifest["assets"][1], "media_kind": "image", "mime_type": "image/png",
                  "provider_proof": stripped[1]["provider_proof"]}, *manifest["assets"][2:]]},
                {**manifest, "assets": [manifest["assets"][0],
                 {**manifest["assets"][1], "provider_proof": {**proof, "scene_id": "s4"}},
                 *manifest["assets"][2:]]}):
        bad["record_sha256"] = sha256_bytes(canonical_bytes({k: v for k, v in bad.items() if k != "record_sha256"}))
        with pytest.raises(Error, match="motion"):
            package_preflight_advisory(json.loads(package.read_bytes()), bad)
    manifest["assets"][1], manifest["assets"][3] = manifest["assets"][3], manifest["assets"][1]
    manifest["record_sha256"] = sha256_bytes(canonical_bytes({k: v for k, v in manifest.items() if k != "record_sha256"}))
    path.write_bytes(canonical_bytes(manifest))
    with pytest.raises(E01Error, match="PACKAGE_LINK_MISMATCH"):
        verify_package(out)
    path.write_bytes(raw)
    assert verify_package(out) == result


@pytest.mark.parametrize("problem", ["scene", "package", "reference", "intent_cost", "receipt_cost",
                                     "dimensions", "duration", "attestation", "relabel", "changed_bytes"])
def test_provider_video_rejects_mismatched_proof_before_import(tmp_path, monkeypatch, problem):
    from ai_commerce.operations import LocalMediaRunner
    package, owner, _ = make_owner(tmp_path)
    still = provider_fixture(tmp_path, "source", "9:16")
    assets = stills(tmp_path)
    row = video_provider_fixture(tmp_path, package, still)
    assets["s2"] = row
    proof = row["provider_proof"]
    def change(kind, edit):
        path = Path(proof[f"{kind}_path"])
        data = json.loads(path.read_bytes())
        edit(data)
        path.write_bytes(canonical_bytes(data))
        proof[f"{kind}_sha256"] = sha256_bytes(path.read_bytes())
        if kind == "intent":
            change("receipt", lambda d: d.update(intent_sha256=proof["intent_sha256"]))
    actions = {
        "scene": lambda: change("intent", lambda d: d.update(scene_id="s4")),
        "package": lambda: change("intent", lambda d: d.update(package_sha256="a"*64)),
        "reference": lambda: change("intent", lambda d: d.update(reference_sha256="a"*64)),
        "intent_cost": lambda: change("intent", lambda d: d.update(displayed_credit_cost=11)),
        "receipt_cost": lambda: change("receipt", lambda d: d.update(displayed_cost=10)),
        "dimensions": lambda: change("receipt", lambda d: d["technical"]["original_video"].update(width=36, height=64)),
        "duration": lambda: change("intent", lambda d: d.update(duration_seconds=3)),
        "attestation": lambda: change("receipt", lambda d: d.update(cryptographic_provider_attestation=True)),
        "relabel": lambda: row.update(asset_origin="HUMAN_SUPPLIED"),
        "changed_bytes": lambda: Path(row["path"]).write_bytes(Path(row["path"]).read_bytes()+b"x"),
    }
    actions[problem]()
    monkeypatch.setattr(LocalMediaRunner, "import_file", lambda *_a, **_kw: pytest.fail("invalid video imported"))
    out = tmp_path / "rejected"
    with pytest.raises(E01Error):
        run_package(package, assets, out, owner_receipt=owner, width=54, height=96, fps=2,
                    silence=False, allow_motion=True)
    assert not out.exists()


def uploaded_reference_fixture(root):
    """Two actually encoded fixture files, not observed provider effects."""
    from PIL import Image
    original = root / "uploaded-original.png"
    native = root / "uploaded-native-readback.jpg"
    image = Image.new("RGB", (18, 32), (100, 50, 20))
    image.save(original)
    # Distinct JPEG bytes and pixel values intentionally not equal to original.
    # No simulated provider invocation; receipts below are local test inputs.
    Image.new("RGB", (18, 32), (101, 50, 20)).save(native, quality=90)
    reference = {
        "schema": "FlowSingleImageCapabilityReceipt.v1",
        "status": "UPLOADED_EXISTING_IMAGE_READBACK_VERIFIED",
        "source_origin": "INTEGRATED_IMAGEGEN_TARGETED_EDIT",
        "asset_id": "uploaded-fixture-id",
        "sha256": sha256_bytes(original.read_bytes()),
        "native_readback_sha256": sha256_bytes(native.read_bytes()),
        "native_flow_observed": True,
        "full_decode_verified": True,
        "pixel_identical": False,
        "product_evidence": "NOT_ESTABLISHED",
        "source_record_sha256": "a"*64,
    }
    receipt_path = root / "uploaded-reference-receipt.json"
    receipt_path.write_bytes(canonical_bytes(reference))
    return {"path": str(original), "provider_proof": {
        "receipt_path": str(receipt_path), "receipt_sha256": sha256_bytes(receipt_path.read_bytes())}}


def test_provider_video_uploaded_reference_exact_pins_export_and_readback(tmp_path):
    from ai_commerce.distribution.a03_assisted import export_a03_package, inspect_a03_package
    package, owner, _ = make_owner(tmp_path)
    reference = uploaded_reference_fixture(tmp_path)
    saved_reference = json.loads(Path(reference["provider_proof"]["receipt_path"]).read_bytes())
    assets = stills(tmp_path)
    assets["s2"] = video_provider_fixture(tmp_path, package, reference)
    out = tmp_path / "uploaded-reference-video"
    result = run_package(package, assets, out, owner_receipt=owner, width=54, height=96, fps=2,
                         silence=False, allow_motion=True)
    assert verify_package(out) == result
    assert result["schema_version"] == "E01PackageManifest.v2"
    assert result["generation_performed"] is result["native_witness_reverified"] is False
    assert result["rights_status"] == "UNKNOWN" and result["publication_status"] == "NOT_ATTEMPTED"
    proof = result["assets"][1]["provider_proof"]
    assert proof["reference_status"] == "UPLOADED_EXISTING_IMAGE_READBACK_VERIFIED"
    assert proof["reference_origin"] == "INTEGRATED_IMAGEGEN_TARGETED_EDIT"
    assert proof["reference_sha256"] == saved_reference["sha256"]
    assert proof["reference_native_readback_sha256"] == saved_reference["native_readback_sha256"]
    assert proof["reference_sha256"] != proof["reference_native_readback_sha256"]
    assert proof["reference_asset_id"] == saved_reference["asset_id"]
    assert proof["reference_pixel_identical"] is False
    assert proof["provider_attested"] is False and proof["product_evidence"] == "NOT_ESTABLISHED"
    assert proof["rights_status"] == "UNKNOWN" and proof["source_audio"] == "OMITTED"
    export = tmp_path / "a08-uploaded-reference"
    bundle = export_a03_package(out, export, channel="tiktok")
    assert bundle == inspect_a03_package(export, source=out)
    assert bundle["publication_status"] == "NOT_ATTEMPTED"
    assert bundle["disclosure"]["publication_authority"] == "NONE"
    assert bundle["disclosure"]["scenes"][0]["provider_attested"] is False
    assert "not provider attestation" in (export / "publish-instructions.md").read_text()
    # Reopen the exact saved source proof and reject any later mutation.
    ref = out / "custody/e01/provider-proof" / proof["receipt_sha256"] / "reference_receipt.json"
    raw = ref.read_bytes()
    ref.write_bytes(raw + b" ")
    with pytest.raises(E01Error, match="FLOW_PROVIDER_PIN_MISMATCH"):
        verify_package(out)
    ref.write_bytes(raw)
    assert verify_package(out) == result


@pytest.mark.parametrize("problem", [
    "missing-intent-readback", "missing-reference-readback", "changed-readback",
    "invalid-readback", "same-original-and-native", "wrong-origin", "status-relabel",
    "wrong-reference-original", "wrong-reference-asset-id", "wrong-video-source-id",
    "pixel-identical", "native-unobserved", "decode-unverified", "rights-claimed",
])
def test_uploaded_reference_video_rejects_inconsistent_pinned_proof(tmp_path, monkeypatch, problem):
    from ai_commerce.operations import LocalMediaRunner
    package, owner, _ = make_owner(tmp_path)
    reference = uploaded_reference_fixture(tmp_path)
    assets = stills(tmp_path)
    row = video_provider_fixture(tmp_path, package, reference)
    assets["s2"] = row
    proof = row["provider_proof"]

    def change(kind, edit):
        path = Path(proof[f"{kind}_path"])
        value = json.loads(path.read_bytes())
        edit(value)
        path.write_bytes(canonical_bytes(value))
        proof[f"{kind}_sha256"] = sha256_bytes(path.read_bytes())
        if kind == "reference_receipt":
            change("intent", lambda d: d.update(source_provider_receipt_sha256=proof["reference_receipt_sha256"]))
        elif kind == "intent":
            change("receipt", lambda d: d.update(intent_sha256=proof["intent_sha256"]))

    actions = {
        "missing-intent-readback": lambda: change("intent", lambda d: d.pop("reference_native_readback_sha256")),
        "missing-reference-readback": lambda: change("reference_receipt", lambda d: d.pop("native_readback_sha256")),
        "changed-readback": lambda: change("reference_receipt", lambda d: d.update(native_readback_sha256="b"*64)),
        "invalid-readback": lambda: (change("intent", lambda d: d.update(reference_native_readback_sha256="bad")),
                                    change("reference_receipt", lambda d: d.update(native_readback_sha256="bad"))),
        "same-original-and-native": lambda: (
            change("intent", lambda d: d.update(reference_native_readback_sha256=d["reference_sha256"])),
            change("reference_receipt", lambda d: d.update(native_readback_sha256=d["sha256"]))),
        "wrong-origin": lambda: change("reference_receipt", lambda d: d.update(source_origin="FLOW_GENERATED")),
        "status-relabel": lambda: change("reference_receipt", lambda d: d.update(status="GENERATED_DOWNLOADED_VERIFIED")),
        "wrong-reference-original": lambda: change("reference_receipt", lambda d: d.update(sha256="b"*64)),
        "wrong-reference-asset-id": lambda: change("reference_receipt", lambda d: d.update(asset_id="another-reference")),
        "wrong-video-source-id": lambda: change("receipt", lambda d: d.update(source_asset_id="another-reference")),
        "pixel-identical": lambda: change("reference_receipt", lambda d: d.update(pixel_identical=True)),
        "native-unobserved": lambda: change("reference_receipt", lambda d: d.update(native_flow_observed=False)),
        "decode-unverified": lambda: change("reference_receipt", lambda d: d.update(full_decode_verified=False)),
        "rights-claimed": lambda: change("reference_receipt", lambda d: d.update(rights_status="GRANTED")),
    }
    actions[problem]()
    monkeypatch.setattr(LocalMediaRunner, "import_file", lambda *_a, **_kw: pytest.fail("invalid video imported"))
    out = tmp_path / "rejected-upload-reference"
    with pytest.raises(E01Error, match="FLOW_VIDEO_RECEIPT_INVALID" if problem == "wrong-video-source-id" else
                       "FLOW_VIDEO_REFERENCE_MISMATCH"):
        run_package(package, assets, out, owner_receipt=owner, width=54, height=96, fps=2,
                    silence=False, allow_motion=True)
    assert not out.exists()
