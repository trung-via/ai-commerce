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
from test_a03_brain_acceptance import staged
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
