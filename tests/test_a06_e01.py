"""A06: consumer-level evidence and playable MP4 from explicitly imported stills."""
import json
import struct
import zlib
from pathlib import Path

import pytest

from ai_commerce.cli import main
from ai_commerce.composition import Canvas, CompositionStore, FrameRate, compose_images
from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
from ai_commerce.e2e import E01Error, inspect, run, verify


def png(red: int) -> bytes:
    width = height = 16
    row = b"\x00" + bytes((red, 30, 170)) * width
    pixels = zlib.compress(row * height)
    def chunk(kind, content):
        return (struct.pack(">I", len(content)) + kind + content
                + struct.pack(">I", zlib.crc32(kind + content) & 0xffffffff))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", pixels) + chunk(b"IEND", b""))


def assets(root):
    result = []
    for n, red in enumerate((50, 220)):
        path = root / f"scene-{n}.png"
        path.write_bytes(png(red))
        result.append(path)
    return result


def test_local_two_scene_mp4_and_reopen_with_truthful_provenance(tmp_path, monkeypatch):
    images = assets(tmp_path)
    out = tmp_path / "e01"
    result = run("A fictional robot cat story; no product, no CTA", images, out,
                 width=64, height=96, fps=24, frames=12, silence=False)
    assert result["state"] == "DELIVERED"
    assert result["ffprobe_full_decode"] is True
    assert result["assets"] == 2
    assert result["publication_status"] == "NOT_ATTEMPTED"
    assert result["generation_performed"] is False
    assert (out / "video.mp4").stat().st_size > 0
    manifest = inspect(out)
    assert len(manifest["assets"]) == 2
    assert all(row["origin"] == "LOCAL_IMPORT" and row["realization_claim"] is False
               for row in manifest["assets"])
    assert manifest["render"]["job_id"]
    from ai_commerce.render import RenderManifest
    from ai_commerce.operations import AssetJobManifest, LocalMediaRunner

    original_to_dict = RenderManifest.to_dict
    original_asset_dict = AssetJobManifest.to_dict
    original_load = LocalMediaRunner.load
    original_read = Path.read_bytes
    snapshots, loaded, asset_reads, view_reads = [], [], [], []

    def observed_load(runner, *args, **kwargs):
        item = original_load(runner, *args, **kwargs)
        loaded.append(item)
        return item

    def observed_asset_dict(item):
        if any(item is saved for saved in loaded):
            asset_reads.append(item)
        return original_asset_dict(item)

    def observed_read(path):
        if path == out / "e01-manifest.json":
            view_reads.append(path)
        return original_read(path)

    def counted(receipt):
        snapshots.append(receipt)
        return original_to_dict(receipt)

    with monkeypatch.context() as patch:
        patch.setattr(RenderManifest, "to_dict", counted)
        patch.setattr(LocalMediaRunner, "load", observed_load)
        patch.setattr(AssetJobManifest, "to_dict", observed_asset_dict)
        patch.setattr(Path, "read_bytes", observed_read)
        assert verify(out) == result
        assert len(loaded) == len(asset_reads) == 2
        assert all(item is saved for item, saved in zip(asset_reads, loaded))
        assert view_reads == [out / "e01-manifest.json"] * 2
        # A05 load and A06 verify each decode one local snapshot of the
        # same validated immutable receipt; full native decode still runs.
        assert len(snapshots) == 2 and snapshots[0] is snapshots[1]


def test_video_tamper_refused_even_if_custody_is_untouched(tmp_path):
    image = assets(tmp_path)[0]
    out = tmp_path / "e01"
    run("A still", [image], out, frames=2)
    with (out / "video.mp4").open("ab") as stream:
        stream.write(b"tampering")
    with pytest.raises(E01Error, match="E01_VIDEO_BYTES_MISMATCH"):
        verify(out)


def test_manifest_tamper_not_mistaken_for_success(tmp_path, monkeypatch):
    image = assets(tmp_path)[0]
    out = tmp_path / "e01"
    run("A still", [image], out, frames=2)
    view = out / "e01-manifest.json"
    original_read = Path.read_bytes
    raw = original_read(view)
    reads = []

    def changed_first_read(path):
        data = original_read(path)
        if path == view:
            reads.append(path)
            # Same valid JSON object, different bytes from retained custody.
            return data + b" " if len(reads) == 1 else data
        return data

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", changed_first_read)
        with pytest.raises(E01Error, match="E01_MANIFEST_VIEW_MISMATCH"):
            verify(out)
    assert reads == [view] and original_read(view) == raw
    record = json.loads(raw)
    record["publication_status"] = "PUBLISHED_CONFIRMED"
    (out / "e01-manifest.json").write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(E01Error):
        verify(out)


def test_missing_corrupt_input_and_partial_delivery_do_not_pass(tmp_path):
    with pytest.raises(E01Error, match="E01_LOCAL_ASSET_REQUIRED"):
        run("A", [], tmp_path / "missing")
    with pytest.raises(E01Error, match="E01_INVALID_LOCAL_IMAGE"):
        run("A", [tmp_path / "nonexistent.png"], tmp_path / "noimage")
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"not a PNG")
    with pytest.raises(Exception):
        run("A", [broken], tmp_path / "corrupt")
    partial = tmp_path / "interrupted"
    partial.mkdir()
    (partial / "request.json").write_text("{}", encoding="utf-8")
    assert inspect(partial)["state"] == "INCOMPLETE"
    with pytest.raises(E01Error, match="E01_PACKAGE_INCOMPLETE"):
        verify(partial)


def test_existing_output_never_silently_overwritten(tmp_path):
    image = assets(tmp_path)[0]
    out = tmp_path / "e01"
    run("An original story", [image], out, frames=2)
    with pytest.raises(E01Error, match="E01_OUTPUT_NOT_EMPTY"):
        run("A competing story", [image], out, frames=2)
    assert verify(out)["state"] == "DELIVERED"


def test_cli_additive_commands_create_inspect_verify(tmp_path, capsys):
    image = assets(tmp_path)[0]
    out = tmp_path / "demo"
    assert main(["creative-e2e", "run", "--prompt", "Cat in space",
                 "--asset", str(image), "--output", str(out), "--frames", "2"]) == 0
    capsys.readouterr()
    assert main(["creative-e2e", "inspect", "--run", str(out)]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "DELIVERED"
    assert main(["creative-e2e", "verify", "--run", str(out),
                 "--full-decode"]) == 0
    assert json.loads(capsys.readouterr().out)["ffprobe_full_decode"] is True


def test_e01_rejects_resigned_manifest_pointing_to_unrelated_valid_composition(tmp_path):
    """Individually valid digests cannot substitute a different scene order."""
    images = assets(tmp_path)
    out = tmp_path / "e01"
    run("Two original scenes", images, out, width=64, height=96, fps=24, frames=12)

    manifest_path = out / "e01-manifest.json"
    record = json.loads(manifest_path.read_bytes())
    store = CompositionStore(out / "custody")
    original = store.load(record["composition"]["id"], record["composition"]["revision"])
    swapped = store.save(compose_images(
        "Two original scenes",
        [(original.media[1], 12), (original.media[0], 12)],
        canvas=Canvas(64, 96, FrameRate(24)),
    ))
    record["composition"] = {
        "id": swapped.composition_id,
        "revision": swapped.revision,
        "digest": swapped.digest,
        "ref": store.revision_ref(swapped.composition_id, swapped.revision),
    }
    record["record_sha256"] = sha256_bytes(canonical_bytes({
        key: value for key, value in record.items() if key != "record_sha256"
    }))
    raw = canonical_bytes(record)
    manifest_path.write_bytes(raw)
    (out / "custody" / "e01" / "manifest.json").write_bytes(raw)
    delivery_path = out / "delivery.json"
    delivery = json.loads(delivery_path.read_bytes())
    delivery["manifest_sha256"] = sha256_bytes(raw)
    delivery_path.write_bytes(canonical_bytes(delivery))

    # The alternate composition and render receipt are each legitimate, but
    # they do not belong to the same request/asset/render lineage.
    with pytest.raises(E01Error, match="E01_COMPOSITION_SOURCE_MISMATCH"):
        verify(out)
