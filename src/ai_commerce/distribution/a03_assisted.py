"""A08 manual-review adapter for verified A03 M4/M6 packages.

No publication event, network, model, OAuth, upload or generation. The original
E01 custody is read-only; the bundle contains portable exact source snapshots.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
from ai_commerce.creative_quality.critic import package_preflight_advisory
from ai_commerce.creative.models import ProductionPackageSpec
from ai_commerce.e2e.a03_package_bridge import (
    MANIFEST, PACKAGE, _canonical, _copy_output, _local, _read, _timeline, verify_package,
)
from ai_commerce.media.base import MediaProviderError
from ai_commerce.media.files import hash_file
from ai_commerce.operations.errors import MediaOperationError
from ai_commerce.render.models import RenderError
from .assisted import DistributionError, _account, _instructions, _require
from .model import CapabilityError, validate_request

SCHEMA = "A08A03DistributionPackage.v1"
QA = "e01/bq02a_preflight.json"
BRIEF = "e01/source_brief.json"
PRODUCT_ADVISORY = "e01/a12_product_evidence.json"
CHANNELS = {"tiktok": ("TIKTOK", "VIDEO"), "youtube_shorts": ("YOUTUBE", "SHORT"),
            "reels": ("INSTAGRAM", "REEL")}
DEFAULT_ACCOUNT = "internal_alias:real01-owner-preview"
TITLE = "A03 offline preview"
CAPTION = "Offline preview only. Product claims and rights are unverified; no publication has occurred."
CLAIMS = {"factual_status": "UNVERIFIED", "rights_status": "UNKNOWN", "voice_consent": "UNPROVEN",
          "realization_claim": False, "generation_performed": False,
          "native_witness_reverified": False, "publication_status": "NOT_ATTEMPTED"}


def _provider_disclosure(manifest):
    providers = []
    for asset in manifest["assets"]:
        proof = asset.get("provider_proof")
        if asset["asset_origin"] == "PROVIDER_GENERATED":
            _require(type(proof) is dict and proof.get("provider") == "google_flow"
                     and proof.get("watermark_visible") is True
                     and proof.get("product_evidence") == "NOT_ESTABLISHED"
                     and proof.get("rights_status") == "UNKNOWN", "A03_PROVIDER_DISCLOSURE_INVALID")
            entry = {"scene_id": asset["scene_id"], "asset_origin": "PROVIDER_GENERATED",
                     "receipt_sha256": proof["receipt_sha256"],
                     "model": proof["model"], "watermark_visible": True}
            if asset.get("media_kind") == "video":
                _require(proof.get("proof_kind") == "FLOW_VIDEO_UI_OBSERVED_V1"
                         and proof.get("provider_attested") is False
                         and proof.get("verification_scope") == "PINNED_OBSERVED_VIDEO_RECEIPT_AND_LOCAL_BYTES",
                         "A03_PROVIDER_VIDEO_DISCLOSURE_INVALID")
                entry.update({"media_kind": "video", "verification_scope": proof["verification_scope"],
                              "provider_attested": False, "source_audio": "OMITTED"})
            providers.append(entry)
        else:
            _require(proof is None, "A03_PROVIDER_ORIGIN_RELABELED")
    return ({"ai_generated_visuals": True, "provider": "google_flow",
             "watermark_visible": True, "rights_status": "UNKNOWN",
             "product_evidence": "NOT_ESTABLISHED", "scenes": providers,
             "publication_authority": "NONE"} if providers else None)


def _editorial(package):
    if "owner_editorial" in package or "product_advisory" in package:
        _require(package.get("schema_version") == "A03DirectProductionPackage.v1"
                 and package.get("selection_provenance") == "OWNER_ASSUMPTION",
                 "A03_OWNER_EDITORIAL_SCOPE")
    if "owner_editorial" in package:
        from ai_commerce.creative.briefs import owner_editorial_metadata
        return owner_editorial_metadata(package["owner_editorial"])
    return {"title": TITLE, "caption": CAPTION, "hashtags": []}


def _check_product_advisory(package, raw):
    from ai_commerce.product.pack import project_product_advisory
    _require("product_advisory" in package
             and canonical_bytes(project_product_advisory(raw)) == canonical_bytes(package["product_advisory"]),
             "A03_PRODUCT_ADVISORY_MISMATCH")


def _text_files(platform, surface, account, selection, manifest, package):
    instruction = _instructions(platform, surface, account) + (
        "\n## Preview limitations\n"
        f"Selection provenance: {selection or 'UNKNOWN'}.\n"
        "Product facts UNVERIFIED; rights UNKNOWN; voice consent UNPROVEN.\n"
        "The source was full-decode verified at export, not creative-quality approved.\n"
        "Review e01/bq02a_preflight.json and any subtitles.srt. No posting, product claims, "
        "provider eligibility or release authority is established by this bundle.\n"
    )
    if manifest.get("schema_version") == "E01PackageManifest.v2":
        instruction += ("\n## Local motion preview\n"
                        "Contains imported whole MP4 clip(s). Original clip audio omitted; "
                        "any soundtrack is separately bound local PCM or silence. "
                        + ("Provider-video origin is supported only by pinned observed UI receipt and local bytes, "
                           "not provider attestation or verified product footage. "
                           if any(a.get("media_kind") == "video" and a.get("asset_origin") == "PROVIDER_GENERATED"
                                  for a in manifest["assets"])
                           else "Clip origin is not provider-generation proof or verified product footage. ")
                        + "Technical full decode does not establish semantic motion or creative quality.\n")
    disclosure = _provider_disclosure(manifest)
    if disclosure is not None:
        instruction += ("\n## AI-generated visual disclosure checklist\n"
                        "- [ ] Disclose AI-generated Google Flow visuals (visible AI watermark).\n"
                        "- [ ] Review current platform AI-label rules and rights/consent before any use.\n"
                        "- [ ] Keep original receipt references and do not present as verified product footage.\n"
                        "- [ ] Manual review only; no permission to post is supplied.\n")
    editorial = _editorial(package)
    if "owner_editorial" in package:
        instruction += "\nOwner-supplied editorial draft; title, caption and hashtags are not verified claims or publication authority.\n"
    if "product_advisory" in package:
        instruction += "\nA12 advisory snapshot only; listing identity is not proof of depicted SKU, rights or affiliate eligibility.\n"
    return {"title.txt": editorial["title"].encode(), "caption.txt": editorial["caption"].encode(),
            "hashtags.txt": ("\n".join("#" + v for v in editorial["hashtags"]) + "\n").encode(),
            "publish-instructions.md": instruction.encode()}


def _capability(channel, account):
    platform, surface = CHANNELS[channel]
    req = {"schema_version": "ChannelCapabilityRequest.v1", "platform": platform,
           "surface": surface, "account_ref": account, "app_ref": None, "market": None,
           "action": "EXPORT_PACKAGE"}
    validate_request(req)
    from .registry import CapabilityRegistry
    from .evaluator import evaluate
    # The offline owner preview has no account snapshot. Use existing A07
    # evaluator with a disposable empty registry, never a caller or source DB.
    with tempfile.TemporaryDirectory(prefix="a08-a03-empty-capability-") as temp:
        decision = evaluate(req, CapabilityRegistry(Path(temp) / "capability.sqlite3"))
    result = {k: decision[k] for k in ("decision", "verification", "reason_codes")}
    _require(result == {"decision": "UNKNOWN", "verification": "OFFLINE_RECORDED_NOT_LIVE_VERIFIED",
                        "reason_codes": ["NO_MATCHING_SNAPSHOT"]}, "A03_CAPABILITY_UNEXPECTED_OBSERVATION")
    return result


def _payload(channel, account, capability, manifest, manifest_raw, package_raw, qa_raw, brief_raw, file_hashes):
    platform, surface = CHANNELS[channel]
    video = manifest["video_verification"]
    format_name = "VERTICAL_SHORT" if video["height"] > video["width"] and manifest["total_duration_seconds"] <= 60 else "OTHER_PREVIEW"
    package = _canonical(package_raw)
    editorial = _editorial(package)
    return {"schema_version": SCHEMA, "channel": channel, "platform": platform, "surface": surface,
            "output_format": format_name, "account_ref": account, "market": None, "app_ref": None,
            "state": "EXPORTED_FOR_MANUAL_HANDOFF", "handoff_mode": "MANUAL_HANDOFF_ONLY",
            "source_manifest_sha256": sha256_bytes(manifest_raw), "a03_package_sha256": sha256_bytes(package_raw),
            "source_brief_sha256": sha256_bytes(brief_raw) if brief_raw is not None else None,
            "provenance_mode": manifest["provenance_mode"], "selection_provenance": manifest["selection_provenance"],
            "video_sha256": manifest["output_sha256"], "subtitles_sha256": manifest.get("srt_source_sha256"),
            "qa_sha256": sha256_bytes(qa_raw), "audio_origin": manifest.get("audio_origin"),
            "subtitle_origin": manifest.get("subtitle_origin"), "speech_sync": manifest.get("speech_sync", "NOT_ESTABLISHED"),
            **editorial, "product_ref": None, "disclosure": _provider_disclosure(manifest),
            **({"editorial_metadata_origin": "OWNER_DRAFT"} if "owner_editorial" in package else {}),
            **({"product_advisory": package["product_advisory"]} if "product_advisory" in package else {}),
            "capability": capability, "files": file_hashes, **CLAIMS}


def _record(payload):
    identity = "a08a03-" + sha256_bytes(canonical_bytes(payload))[:24]
    record = {**payload, "package_id": identity}
    return {**record, "package_sha256": sha256_bytes(canonical_bytes(record))}


def _verify_source(source, *, direct_owner=None):
    manifest = verify_package(source, direct_owner=direct_owner)
    manifest_raw = _read(source / "custody" / MANIFEST)
    package_raw = _read(source / "custody" / PACKAGE)
    exact = _canonical(manifest_raw)
    _require(manifest == {**exact, "ffprobe_full_decode": True, "video": str(source / "video.mp4")},
             "A03_SOURCE_MANIFEST_DRIFT")
    _require(hash_file(source / "video.mp4") == (exact["output_sha256"], exact["output_size_bytes"]),
             "A03_SOURCE_VIDEO_DRIFT")
    # Never pick up an undeclared sidecar or imply it was verified.
    srt = _local(source / "subtitles.srt")
    _require(bool(exact.get("srt_source_sha256")) == srt.exists(), "A03_SOURCE_SRT_BINDING")
    if exact.get("srt_source_sha256") is not None:
        _require(hash_file(_local(srt))[0] == exact["srt_source_sha256"], "A03_SOURCE_SRT_DRIFT")
    return exact, manifest_raw, package_raw


def _snapshot(root, name):
    return _read(_local(root / name))


def _inspect(root, *, source=None, direct_owner=None):
    root = _local(root)
    raw = _snapshot(root, "package.json")
    record = _canonical(raw)
    _require(record.get("schema_version") == SCHEMA and record.get("channel") in CHANNELS, "A03_PACKAGE_SCHEMA")
    platform, surface = CHANNELS[record["channel"]]
    account = record["account_ref"]
    _require(type(account) is dict and set(account) == {"namespace", "id"}
             and account == _account(platform, f"{account['namespace']}:{account['id']}"), "A03_ACCOUNT_INVALID")
    _require(record["capability"] == _capability(record["channel"], account), "A03_CAPABILITY_MISMATCH")
    _require(type(record["files"]) is dict, "A03_FILES_INVALID")
    package_raw = _snapshot(root, PACKAGE)
    manifest_raw = _snapshot(root, MANIFEST)
    package = _canonical(package_raw)
    manifest = _canonical(manifest_raw)
    if "owner_editorial" in package or "product_advisory" in package:
        _require(manifest.get("package_sha256") == sha256_bytes(package_raw), "A03_EDITORIAL_SOURCE_PACKAGE_MISMATCH")
    spec = ProductionPackageSpec.from_dict(package["production_spec"] if package.get("schema") == "A03OwnerDirectPackage.v1" else package["spec"])
    video = manifest["video_verification"]
    _require(type(video["fps"]) is int and video["fps"] > 0
             and manifest["scene_timeline"] == _timeline(spec, video["fps"])
             and sum(x["duration_frames"] for x in manifest["scene_timeline"]) == video["frame_count"]
             and sum(x["duration_frames"] for x in manifest["scene_timeline"]) / video["fps"] == manifest["total_duration_seconds"],
             "A03_EXPORT_TIMELINE_MISMATCH")
    brief_raw = _snapshot(root, BRIEF) if record.get("source_brief_sha256") is not None else None
    qa_raw = _snapshot(root, QA)
    expected_qa = canonical_bytes(package_preflight_advisory(package, manifest,
                                                  source_brief=_canonical(brief_raw) if brief_raw else None))
    _require(qa_raw == expected_qa, "A03_QA_ADVISORY_MISMATCH")
    file_hashes = {PACKAGE: sha256_bytes(package_raw), MANIFEST: sha256_bytes(manifest_raw), QA: sha256_bytes(qa_raw)}
    if brief_raw is not None:
        file_hashes[BRIEF] = sha256_bytes(brief_raw)
    if "product_advisory" in package:
        from ai_commerce.opportunity.signals.files import read_local
        from ai_commerce.product.schemas import MAX_DOCUMENT_BYTES
        product_raw = read_local(root / PRODUCT_ADVISORY, limit=MAX_DOCUMENT_BYTES)
        _check_product_advisory(package, product_raw)
        file_hashes[PRODUCT_ADVISORY] = sha256_bytes(product_raw)
    expected_files = _text_files(platform, surface, account, manifest["selection_provenance"], manifest, package)
    for name, data in expected_files.items():
        _require(_snapshot(root, name) == data, "A03_PREVIEW_METADATA_MISMATCH:" + name)
        file_hashes[name] = sha256_bytes(data)
    _require(hash_file(_local(root / "video.mp4")) == (manifest["output_sha256"], manifest["output_size_bytes"]),
             "A03_EXPORT_VIDEO_MISMATCH")
    file_hashes["video.mp4"] = manifest["output_sha256"]
    if manifest.get("srt_source_sha256") is not None:
        _require(hash_file(_local(root / "subtitles.srt"))[0] == manifest["srt_source_sha256"], "A03_EXPORT_SRT_MISMATCH")
        file_hashes["subtitles.srt"] = manifest["srt_source_sha256"]
    expected = _record(_payload(record["channel"], account, record["capability"], manifest, manifest_raw,
                                package_raw, qa_raw, brief_raw, file_hashes))
    _require(raw == canonical_bytes(expected), "A03_EXPORT_RECORD_MISMATCH")
    _require(set(p.name for p in root.iterdir()) == {name for name in file_hashes if "/" not in name} | {"e01", "package.json"}
             and set(p.name for p in _local(root / "e01").iterdir()) == {name.split("/")[1] for name in file_hashes if "/" in name},
             "A03_EXPORT_UNEXPECTED_FILES")
    if source is not None:
        _, original_manifest, original_package = _verify_source(_local(source), direct_owner=direct_owner)
        _require(original_manifest == manifest_raw and original_package == package_raw, "A03_EXPORT_SOURCE_MISMATCH")
        if "product_advisory" in package:
            _require(direct_owner._read_owner_advisory(package["product_advisory"]) == product_raw,
                     "A03_PRODUCT_ADVISORY_SOURCE_MISMATCH")
        return _inspection(expected, verified_source=True)
    return _inspection(expected, verified_source=False)


def _inspection(record, *, verified_source):
    # Computed on each read; not stored in the self-sealable package record.
    return {**record, "inspection": {
        "scope": "ORIGINAL_SOURCE_CUSTODY_AND_FULL_DECODE" if verified_source else "BYTE_INTEGRITY_ONLY",
        "original_source": "VERIFIED_LOCAL_CUSTODY" if verified_source else "ORIGINAL_SOURCE_UNVERIFIED",
        "source_full_decode": "VERIFIED" if verified_source else "NOT_PERFORMED",
        "portable_record_claims_are_authentication": False,
        "publication_authority": "NONE",
    }}


def inspect_a03_package(root, *, source=None, direct_owner=None):
    """Read back portable bytes; optional source reopens original full-decode custody."""
    try:
        return _inspect(root, source=source, direct_owner=direct_owner)
    except (OSError, ValueError, TypeError, KeyError, MediaProviderError, MediaOperationError, RenderError, sqlite3.DatabaseError, CapabilityError) as exc:
        if isinstance(exc, DistributionError):
            raise
        raise DistributionError("A03_EXPORT_READ_OR_VALIDATION_FAILED") from exc


def export_a03_package(source, output, *, channel, account=DEFAULT_ACCOUNT, brief=None, capability_db=None, direct_owner=None):
    """Prepare a fresh offline review bundle; no journal or external effect."""
    try:
        _require(capability_db is None, "A03_CALLER_CAPABILITY_DB_UNSUPPORTED")
        source, output = _local(source), _local(output)
        _require(channel in CHANNELS, "A03_CHANNEL_INVALID")
        _require(not output.exists() and not output.is_relative_to(source) and not source.is_relative_to(output),
                 "A03_OUTPUT_EXISTS_OR_ALIASES_SOURCE")
        platform, surface = CHANNELS[channel]
        account_ref = _account(platform, account)
        manifest, manifest_raw, package_raw = _verify_source(source, direct_owner=direct_owner)
        brief_raw = _read(_local(brief)) if brief is not None else None
        qa_raw = canonical_bytes(package_preflight_advisory(_canonical(package_raw), manifest,
                                          source_brief=_canonical(brief_raw) if brief_raw is not None else None))
        capability = _capability(channel, account_ref)
        package = _canonical(package_raw)
        files_bytes = _text_files(platform, surface, account_ref, manifest["selection_provenance"], manifest, package)
        files_bytes.update({PACKAGE: package_raw, MANIFEST: manifest_raw, QA: qa_raw})
        if "product_advisory" in package:
            _require(direct_owner is not None, "A03_PRODUCT_ADVISORY_SOURCE_REQUIRED")
            product_raw = direct_owner._read_owner_advisory(package["product_advisory"])
            _check_product_advisory(package, product_raw)
            files_bytes[PRODUCT_ADVISORY] = product_raw
        if brief_raw is not None:
            files_bytes[BRIEF] = brief_raw
        file_hashes = {k: sha256_bytes(v) for k, v in files_bytes.items()}
        output.parent.mkdir(parents=True, exist_ok=True)
        _local(output)
        temp = Path(tempfile.mkdtemp(prefix=".a08-a03-export-", dir=output.parent))
        claimed = None
        try:
            _copy_output(temp, source / "video.mp4", (manifest["output_sha256"], manifest["output_size_bytes"]))
            file_hashes["video.mp4"] = manifest["output_sha256"]
            if manifest.get("srt_source_sha256") is not None:
                identity = hash_file(_local(source / "subtitles.srt"))
                _require(identity[0] == manifest["srt_source_sha256"], "A03_SOURCE_SRT_DRIFT")
                _copy_output(temp, source / "subtitles.srt", identity, filename="subtitles.srt")
                file_hashes["subtitles.srt"] = identity[0]
            (temp / "e01").mkdir()
            for name, data in files_bytes.items():
                with (temp / name).open("xb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            record = _record(_payload(channel, account_ref, capability, manifest, manifest_raw,
                                       package_raw, qa_raw, brief_raw, file_hashes))
            with (temp / "package.json").open("xb") as stream:
                stream.write(canonical_bytes(record))
                stream.flush()
                os.fsync(stream.fileno())
            _inspect(temp)
            _require(_read(source / "custody" / MANIFEST) == manifest_raw
                     and _read(source / "custody" / PACKAGE) == package_raw
                     and hash_file(source / "video.mp4") == (manifest["output_sha256"], manifest["output_size_bytes"]),
                     "A03_SOURCE_CHANGED_DURING_EXPORT")
            if manifest.get("srt_source_sha256") is not None:
                _require(hash_file(_local(source / "subtitles.srt"))[0] == manifest["srt_source_sha256"], "A03_SOURCE_SRT_DRIFT")
            if "product_advisory" in package:
                _require(direct_owner._read_owner_advisory(package["product_advisory"]) == product_raw,
                         "A03_PRODUCT_ADVISORY_SOURCE_MISMATCH")
            _local(output)
            if os.name != "nt":
                # POSIX rename may replace an empty directory; first claim it
                # exclusively so an incumbent output can never be overwritten.
                output.mkdir(exist_ok=False)
                info = output.lstat()
                claimed = (info.st_dev, info.st_ino)
            temp.rename(output)  # Windows fails if destination exists.
            claimed = None
            return _inspection(_inspect(output), verified_source=True)
        finally:
            if claimed is not None and output.exists():
                info = output.lstat()
                if (info.st_dev, info.st_ino) == claimed and not any(output.iterdir()):
                    output.rmdir()
            if temp.exists():
                shutil.rmtree(temp)
    except (OSError, ValueError, TypeError, KeyError, MediaProviderError, MediaOperationError, RenderError, sqlite3.DatabaseError, CapabilityError) as exc:
        if isinstance(exc, DistributionError):
            raise
        raise DistributionError("A03_EXPORT_SOURCE_OR_VALIDATION_FAILED") from exc
