"""Offline A03 package preview. The source package and its provenance are immutable."""

from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
from fractions import Fraction
from pathlib import Path

from ai_commerce.bridge import BridgeStore, CreativeAssetLink, composition_to_render_plan
from ai_commerce.composition import (Canvas, CompositionStore, FrameRate, MediaReference, SceneItem,
                                     Track, compose_images, create_composition)
from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
from ai_commerce.creative.models import ConceptSelection, ProductionPackageSpec
from ai_commerce.e2e.service import MIME, E01Error
from ai_commerce.media import MediaRequest
from ai_commerce.media.files import MAX_IMAGE_BYTES, _tool, copy_and_hash, hash_file, open_regular, validate_media_file
from ai_commerce.media.generation import load_a04_brain_handoff_receipt
from ai_commerce.operations import ArtifactRegistry, LocalMediaRunner
from ai_commerce.operations.manifest import strict_json
from ai_commerce.render import FFmpegRenderer, RenderPlan
from ai_commerce.render.models import Canvas as RenderCanvas
from . import package_audio as m6

PACKAGE = "e01/source_package.json"
REQUEST = "e01/package_request.json"
MANIFEST = "e01/package_manifest.json"
OWNER_RECEIPT = "e01/owner_receipt.json"
DIRECT_READINESS = "e01/direct-readiness.json"
MAX_JSON = 1024 * 1024
ORIGINS = {"HUMAN_SUPPLIED": "LOCAL_IMPORT", "SYNTHETIC_FIXTURE": "SYNTHETIC_FIXTURE",
           "LOCAL_IMPORTED_PREVIEW": "LOCAL_IMPORT", "PROVIDER_GENERATED": "MODEL_GENERATED"}
CLAIMS = {
    "factual_status": "UNVERIFIED", "rights_status": "UNKNOWN",
    "realization_claim": False, "generation_performed": False,
    "publication_status": "NOT_ATTEMPTED", "native_witness_reverified": False,
}


def _require(condition, code):
    if not condition:
        raise E01Error(code)


def _digest(value):
    _require(type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None,
             "PACKAGE_DIGEST_INVALID")
    return value


def _local(value):
    p = Path(value)
    _require(".." not in p.parts and not (p.drive and not p.is_absolute())
             and not p.drive.startswith("\\\\") and
             all(":" not in part for part in p.parts[1 if p.anchor else 0:]),
             "PACKAGE_UNSAFE_PATH")
    # Check lexical ancestors before normalization and never resolve links.
    p = p.absolute()
    for part in (*reversed(p.parents), p):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        _require(not stat.S_ISLNK(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400,
                 "PACKAGE_LINKED_PATH")
        if part != p:
            _require(stat.S_ISDIR(info.st_mode), "PACKAGE_NON_DIRECTORY_ANCESTOR")
    return p


def _read(path):
    with open_regular(_local(path)) as stream:
        raw = stream.read(MAX_JSON + 1)
    _require(0 < len(raw) <= MAX_JSON, "PACKAGE_JSON_SIZE")
    return raw


def _canonical(raw):
    value = strict_json(raw)
    _require(canonical_bytes(value) == raw, "PACKAGE_NONCANONICAL_JSON")
    return value


def _owner_binding(pkg, raw, receipt_raw, expected):
    _require(set(pkg) == {
        "a04_invoked", "direct_import_id", "effort", "evidence_refs", "factual_status", "hypotheses",
        "media", "media_qa", "model", "native_transport", "production_spec", "provenance",
        "r2_artifact_sha256", "r3_sha256", "request_sha256", "rights_status", "schema",
        "selection", "selection_provenance", "skill_invocation_proof",
    }, "PACKAGE_OWNER_FIELDS")
    for name in ("direct_import_id", "r2_artifact_sha256", "r3_sha256"):
        _digest(pkg[name])
    ConceptSelection.from_dict(pkg["selection"])
    _require(pkg.get("schema") == "A03OwnerDirectPackage.v1"
             and pkg.get("provenance") == "OWNER_DIRECT_IMPORT"
             and pkg.get("native_transport") == "NOT_VERIFIED"
             and pkg.get("model") == pkg.get("effort") == "UNKNOWN"
             and pkg.get("skill_invocation_proof") == "UNVERIFIED"
             and pkg.get("a04_invoked") is False
             and pkg.get("factual_status") == "UNVERIFIED"
             and pkg.get("rights_status") == "UNKNOWN",
             "PACKAGE_OWNER_PROVENANCE_INVALID")
    if receipt_raw is not None:
        r = _canonical(receipt_raw)
        _require(r.get("schema") == "A03OwnerDirectValidationReceipt.v1"
                 and r.get("status") == "OWNER_DIRECT_VALIDATION_PASS"
                 and r.get("r3_readback_verified") is True
                 and r.get("r2_readback_verified") is True
                 and r.get("native_transport") == "NOT_VERIFIED"
                 and r.get("a04_invoked") is False
                 and r.get("media_execution") == "NOT_ATTEMPTED"
                 and r.get("m00_verified") is False
                 and r.get("production_journal_written") is False
                 and r.get("factual_status") == "UNVERIFIED"
                 and all(r.get(k) == pkg.get(k) for k in (
                     "request_sha256", "r3_sha256", "r2_artifact_sha256",
                     "direct_import_id", "provenance", "selection_provenance")),
                 "PACKAGE_OWNER_RECEIPT_MISMATCH")
        pin = _digest(r.get("package_sha256"))
        _require(expected is None or expected == pin, "PACKAGE_OWNER_PIN_MISMATCH")
        expected = pin
    _require(_digest(expected) == sha256_bytes(raw), "PACKAGE_BYTES_MISMATCH")
    return "OWNER_DIRECT_IMPORT"


def _direct_readiness(owner, a10_key, raw):
    from ai_commerce.production_orchestration.a03_brain_acceptance import inspect_a04_direct_readiness
    _digest(a10_key)
    status, _, readiness = inspect_a04_direct_readiness(owner, a10_key)
    _require(status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readiness is not None
             and readiness["package_sha256"] == sha256_bytes(raw)
             and readiness["a10_request_sha256"] == a10_key
             and readiness["provenance_mode"] == "LOCAL_MARK_D_TRANSFER",
             "PACKAGE_DIRECT_READINESS_UNVERIFIED")
    return canonical_bytes(readiness)


def _package(raw, *, expected=None, owner_raw=None, brain_path=None, brain_id=None,
             direct_owner=None, direct_a10_request_sha256=None):
    pkg = _canonical(raw)
    request_sha = _digest(pkg.get("request_sha256"))
    selection = pkg.get("selection_provenance")
    _require(selection in (None, "OWNER_ASSUMPTION") and
             pkg.get("media") == "NOT_GENERATED" and pkg.get("media_qa") == "UNVERIFIED"
             and pkg.get("factual_status", "UNVERIFIED") == "UNVERIFIED"
             and pkg.get("rights_status", "UNKNOWN") == "UNKNOWN",
             "PACKAGE_PREMATURE_CLAIM")
    if selection == "OWNER_ASSUMPTION":
        _require(pkg.get("evidence_refs") == [], "PACKAGE_OWNER_ASSUMPTION_EVIDENCE")
    direct = pkg.get("schema_version") == "A03DirectProductionPackage.v1"
    _require(direct or (direct_owner is None and direct_a10_request_sha256 is None),
             "PACKAGE_DIRECT_SCOPE_MISMATCH")
    if direct:
        _require(owner_raw is None and brain_path is None and brain_id is None and direct_owner is not None
                 and direct_a10_request_sha256 is not None,
                 "PACKAGE_DIRECT_READINESS_UNVERIFIED")
        _direct_readiness(direct_owner, direct_a10_request_sha256, raw)
        _require(expected is None or _digest(expected) == sha256_bytes(raw), "PACKAGE_BYTES_MISMATCH")
        _require(pkg.get("scope") == "LOCAL_MARK_D_TRANSFER" and pkg.get("native_transport") == "NOT_VERIFIED"
                 and pkg.get("a04_readiness") == "UNVERIFIED", "PACKAGE_DIRECT_SCOPE_MISMATCH")
        mode = "LOCAL_MARK_D_TRANSFER"
        spec = ProductionPackageSpec.from_dict(pkg["spec"])
    elif pkg.get("schema") == "A03OwnerDirectPackage.v1":
        _require(brain_path is None and brain_id is None, "PACKAGE_OWNER_NOT_BRAIN")
        mode = _owner_binding(pkg, raw, owner_raw, expected)
        spec = ProductionPackageSpec.from_dict(pkg["production_spec"])
    else:
        _require(pkg.get("schema_version") == "A03BrainProductionPackage.v1"
                 and pkg.get("a04_readiness") == "UNVERIFIED"
                 and owner_raw is None and brain_path is not None and brain_id is not None,
                 "PACKAGE_BRAIN_RECEIPT_REQUIRED")
        # Reuse the source consumer's canonical closed receipt reader. This
        # authenticates binding/identity, not signer custody or a new native turn.
        receipt = load_a04_brain_handoff_receipt(_local(brain_path))
        mode = receipt.provenance_mode
        spec = ProductionPackageSpec.from_dict(pkg["spec"])
        expected_fields = {"schema_version", "request_sha256", "r2_receipt_sha256",
                           "observation_sha256", "selected_pin", "spec", "evidence_refs", "hypotheses",
                           "media", "media_qa", "a04_readiness"}
        if selection == "OWNER_ASSUMPTION":
            expected_fields |= {"selection_provenance", "factual_status"}
        _require(set(pkg) == expected_fields, "PACKAGE_BRAIN_FIELDS")
        pin = ConceptSelection.from_dict(pkg["selected_pin"])
        _require(receipt.receipt_id == brain_id
                 and receipt.package_sha256 == sha256_bytes(raw)
                 and (expected is None or _digest(expected) == receipt.package_sha256)
                 and receipt.request_sha256 == request_sha
                 and receipt.selection_provenance == selection
                 and receipt.r2_sha256 == pkg.get("r2_receipt_sha256")
                 and receipt.observation_sha256 == pkg.get("observation_sha256")
                 and receipt.concept_id == pin.concept_id
                 and receipt.concept_revision == pin.revision
                 and receipt.concept_digest == pin.concept_digest
                 and receipt.brief_id == pin.brief_id
                 and receipt.brief_sha256 == pin.source_brief_digest
                 and receipt.scene_count == len(spec.scenes)
                 and receipt.media_target_count == len(spec.media_targets),
                 "PACKAGE_BRAIN_RECEIPT_MISMATCH")
    _require(all(x.rights_status == "UNKNOWN" for x in spec.attributions),
             "PACKAGE_RIGHTS_UNSUPPORTED")
    return pkg, spec, mode


# A local evidence sidecar only. It neither executes nor authenticates Flow.
_FLOW_OBSERVATION_FIELDS = {
    "schema_version", "observation_kind", "provider_result_ref", "package_sha256",
    "owner_receipt_sha256", "request_sha256", "selection_id", "scene_id", "target_id",
    "prompt_sha256", "ui_capture_sha256", "image_sha256", "image_size_bytes", "mime_type",
}
_FLOW_PARTS = {"observation.json": MAX_JSON, "package.json": MAX_JSON,
               "prompt.txt": 64 * 1024, "ui-capture.bin": 16 * MAX_JSON}


def _flow_part_limits(raw):
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_JSON, "FLOW_OBSERVATION_BYTE_LIMIT")
    observation = _canonical(raw)
    direct = "direct_readiness_sha256" in observation or "a10_request_sha256" in observation
    return {**_FLOW_PARTS, "direct-readiness.json" if direct else "owner.json": MAX_JSON}


def _flow_inputs(parts, observation_sha256, *, direct_owner=None):
    limits = _flow_part_limits(parts["observation.json"])
    direct = "direct-readiness.json" in limits
    _require(set(parts) == set(limits), "FLOW_OBSERVATION_PARTS")
    for name, limit in limits.items():
        _require(type(parts[name]) is bytes and 0 < len(parts[name]) <= limit, "FLOW_OBSERVATION_BYTE_LIMIT")
    raw = parts["observation.json"]
    _require(sha256_bytes(raw) == _digest(observation_sha256), "FLOW_OBSERVATION_PIN_MISMATCH")
    observation = _canonical(raw)
    fields = (_FLOW_OBSERVATION_FIELDS - {"owner_receipt_sha256"} |
              {"direct_readiness_sha256", "a10_request_sha256"}) if direct else _FLOW_OBSERVATION_FIELDS
    _require(set(observation) == fields
             and observation["schema_version"] == "FlowImageObservationInput.v1"
             and observation["observation_kind"] in ("REPORTED_UI_CAPTURE", "SYNTHETIC_FIXTURE"),
             "FLOW_OBSERVATION_FIELDS")
    # Opaque result identity only, never a URL, credential or entitlement.
    ref = observation["provider_result_ref"]
    _require(type(ref) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", ref) is not None,
             "FLOW_RESULT_REF_INVALID")
    proof_pin = ("direct_readiness_sha256", "direct-readiness.json") if direct else ("owner_receipt_sha256", "owner.json")
    for field, name in (("package_sha256", "package.json"), proof_pin,
                        ("prompt_sha256", "prompt.txt"), ("ui_capture_sha256", "ui-capture.bin")):
        _require(_digest(observation[field]) == sha256_bytes(parts[name]), "FLOW_INPUT_PIN_MISMATCH")
    if direct:
        # S3 is local Mark D transfer, not the historical assumption import.
        # Reopen the incumbent typed owner and committed sidecars on every read.
        from ai_commerce.production_orchestration.a03_brain_acceptance import inspect_a04_direct_readiness
        status, _, readiness = inspect_a04_direct_readiness(direct_owner, _digest(observation["a10_request_sha256"]))
        _require(status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readiness is not None
                 and canonical_bytes(readiness) == parts["direct-readiness.json"]
                 and readiness["package_sha256"] == observation["package_sha256"]
                 and readiness["request_sha256"] == observation["request_sha256"]
                 and readiness["provenance_mode"] == "LOCAL_MARK_D_TRANSFER", "FLOW_DIRECT_READINESS_UNVERIFIED")
        pkg = _canonical(parts["package.json"])
        _require(pkg.get("schema_version") == "A03DirectProductionPackage.v1"
                 and pkg.get("scope") == "LOCAL_MARK_D_TRANSFER"
                 and pkg.get("native_transport") == "NOT_VERIFIED", "FLOW_PACKAGE_SCOPE_MISMATCH")
        spec, mode = ProductionPackageSpec.from_dict(pkg["spec"]), "LOCAL_MARK_D_TRANSFER"
        pin = ConceptSelection.from_dict(pkg["selected_pin"])
    else:
        _require(direct_owner is None, "FLOW_PACKAGE_SCOPE_MISMATCH")
        pkg, spec, mode = _package(parts["package.json"], expected=observation["package_sha256"],
                                   owner_raw=parts["owner.json"])
        _require(mode == "OWNER_DIRECT_IMPORT" and observation["request_sha256"] == pkg["request_sha256"],
                 "FLOW_PACKAGE_SCOPE_MISMATCH")
        pin = ConceptSelection.from_dict(pkg["selection"])
    _require(observation["selection_id"] == pin.selection_id, "FLOW_SELECTION_MISMATCH")
    _require(type(observation["target_id"]) is str and type(observation["scene_id"]) is str,
             "FLOW_SCENE_TARGET_MISMATCH")
    targets = {t.target_id: t for t in spec.media_targets}
    target = targets.get(observation["target_id"])
    _require(target is not None and target.media_kind in ("image", "storyboard_frame", "video")
             and observation["scene_id"] in target.scene_refs, "FLOW_SCENE_TARGET_MISMATCH")
    prompt = parts["prompt.txt"].decode("utf-8")
    _require(bool(prompt.strip()) and "\x00" not in prompt, "FLOW_PROMPT_INVALID")
    _require(type(observation["image_size_bytes"]) is int and 0 < observation["image_size_bytes"] <= MAX_IMAGE_BYTES
             and type(observation["mime_type"]) is str and observation["mime_type"] in set(MIME.values()),
             "FLOW_IMAGE_INVALID")
    _digest(observation["image_sha256"])
    return observation, pin, prompt, mode


def _flow_receipt(registry, observation_sha256, observation, pin, prompt, mode, *, save_link=False):
    runner, bridge = LocalMediaRunner(registry), BridgeStore(registry)
    job_id = "flow-observation-" + observation_sha256
    manifest = runner.load(job_id)
    record = manifest.to_dict()
    artifact = record["result"]["artifact"]
    _require(record["state"] == "SUCCEEDED" and record["request"]["mode"] == "import"
             and artifact is not None and artifact["origin"] == "LOCAL_IMPORT"
             and artifact["source_generation"] == "UNKNOWN" and artifact["generation_performed"] is False
             and artifact["rights_status"] == "UNKNOWN" and artifact["rights_ref"] is None
             and (artifact["sha256"], artifact["size_bytes"], artifact["mime_type"]) ==
             (observation["image_sha256"], observation["image_size_bytes"], observation["mime_type"]),
             "FLOW_IMPORT_BINDING_MISMATCH")
    # Derive the same link after a partial local write. Its prompt association
    # is not a claim that a provider generated or realized the scene.
    link = CreativeAssetLink(prompt=prompt, prompt_digest=sha256_bytes(canonical_bytes(prompt)),
            asset_role=f"scene:{observation['scene_id']}", artifact_id=artifact["artifact_id"],
            artifact_sha256=artifact["sha256"], job_id=job_id, attempt=1,
            manifest_record_sha256=record["record_sha256"], manifest_ref=runner.manifest_ref(job_id),
            selection_id=pin.selection_id, concept_id=pin.concept_id, concept_revision=pin.revision,
            provenance_class="LOCAL_IMPORT", realization_claim=False,
            created_at=record["result"]["source_snapshot"]["captured_at"])
    ref = bridge.link_ref(link.digest)
    if save_link:
        bridge.save(link)
    _require(bridge.load(ref) == link, "FLOW_LINK_MISMATCH")
    value = {"schema_version": "FlowAssetObservation.v1", "observation_sha256": observation_sha256,
             "observation": observation, "status": "LOCAL_IMPORT_VERIFIED",
             "provider_origin_claim": "FLOW_UI_REPORTED" if observation["observation_kind"] == "REPORTED_UI_CAPTURE"
                                      else "UNKNOWN",
             "observation_authenticity": "UNVERIFIED", "provider_attested": False,
             "provider_generation_verified": False, "model": "UNKNOWN", "cost_status": "UNKNOWN",
             "provider_cost_amount": None, "artifact_id": artifact["artifact_id"],
             "artifact_ref": artifact["path"], "manifest_ref": runner.manifest_ref(job_id),
             "manifest_sha256": record["record_sha256"], "link_ref": ref, "link_id": link.link_id,
             "verification_scope": "LOCAL_MEDIA_CUSTODY_AND_REPORTED_EVIDENCE_BYTES_ONLY",
             "source_provenance_mode": mode,
             "purpose": "SCENE_STILL_PREVIEW", "origin": "LOCAL_IMPORT", "source_generation": "UNKNOWN",
             "a04_invoked": False, **CLAIMS}
    return {**value, "record_sha256": sha256_bytes(canonical_bytes(value))}


def verify_flow_image_observation(registry, observation_sha256, *, direct_owner=None):
    """Read back a previously imported observation, not native/provider proof."""
    _require(type(registry) is ArtifactRegistry, "FLOW_REGISTRY_REQUIRED")
    base = "flow-observations/" + _digest(observation_sha256)
    parts = {"observation.json": _read(registry.safe_path(f"{base}/observation.json"))}
    for name, limit in _flow_part_limits(parts["observation.json"]).items():
        if name == "observation.json":
            continue
        with open_regular(registry.safe_path(f"{base}/{name}")) as stream:
            raw = stream.read(limit + 1)
        parts[name] = raw
    observation, pin, prompt, mode = _flow_inputs(parts, observation_sha256, direct_owner=direct_owner)
    expected = _flow_receipt(registry, observation_sha256, observation, pin, prompt, mode)
    raw = _read(registry.safe_path(f"{base}/receipt.json"))
    _require(raw == canonical_bytes(expected), "FLOW_RECEIPT_MISMATCH")
    return expected


def import_flow_image_observation(registry, *, observation_sha256, observation_raw,
                                  package_raw, prompt_raw, ui_capture_raw, image_path, owner_receipt_raw=None,
                                  direct_readiness_raw=None, direct_owner=None):
    """Import existing local bytes and pin reported evidence. No provider invocation."""
    _require(type(registry) is ArtifactRegistry, "FLOW_REGISTRY_REQUIRED")
    _require((owner_receipt_raw is None) != (direct_readiness_raw is None), "FLOW_OBSERVATION_PARTS")
    parts = {"observation.json": observation_raw, "package.json": package_raw,
             "prompt.txt": prompt_raw, "ui-capture.bin": ui_capture_raw,
             **({"owner.json": owner_receipt_raw} if owner_receipt_raw is not None
                else {"direct-readiness.json": direct_readiness_raw})}
    observation, pin, prompt, mode = _flow_inputs(parts, observation_sha256, direct_owner=direct_owner)
    path = _local(image_path)
    with open_regular(path) as stream:
        _require(os.fstat(stream.fileno()).st_size == observation["image_size_bytes"], "FLOW_IMAGE_SIZE_MISMATCH")
        _require(copy_and_hash(stream) == (observation["image_sha256"], observation["image_size_bytes"]),
                 "FLOW_IMAGE_DIGEST_MISMATCH")
    validate_media_file(path, observation["mime_type"])
    base = "flow-observations/" + observation_sha256
    for name, raw in parts.items():
        registry.put_immutable(f"{base}/{name}", raw)
    if registry.exists(f"{base}/receipt.json"):
        return verify_flow_image_observation(registry, observation_sha256, direct_owner=direct_owner)
    runner = LocalMediaRunner(registry)
    runner.import_file(MediaRequest(mode="import", source_path=path, mime_type=observation["mime_type"],
                                    rights_status="UNKNOWN"), job_id="flow-observation-" + observation_sha256,
                       expected_sha256=observation["image_sha256"], expected_size_bytes=observation["image_size_bytes"])
    receipt = _flow_receipt(registry, observation_sha256, observation, pin, prompt, mode, save_link=True)
    registry.put_immutable(f"{base}/receipt.json", canonical_bytes(receipt))
    return verify_flow_image_observation(registry, observation_sha256, direct_owner=direct_owner)


def _timeline(spec, fps):
    scenes, start = [], 0
    for scene in spec.scenes:
        frames = Fraction(str(scene.duration_seconds)) * fps
        _require(frames.denominator == 1 and frames > 0, "PACKAGE_NONINTEGRAL_FRAMES")
        frames = int(frames)
        scenes.append({"scene_id": scene.scene_id, "order": scene.order,
                       "start_frame": start, "duration_frames": frames,
                       "duration_seconds": scene.duration_seconds,
                       "script_segments": [s.to_dict() for s in spec.script if s.scene_id == scene.scene_id]})
        start += frames
    return scenes


_PROOF_KINDS = ("intent", "receipt", "visual_review")
_VIDEO_PROOF_KINDS = ("intent", "receipt", "reference_receipt")
VIDEO_PROOF_KIND = "FLOW_VIDEO_UI_OBSERVED_V1"


def _provider_kinds(mime):
    if mime == "image/png":
        return _PROOF_KINDS
    if mime == "video/mp4":
        return _VIDEO_PROOF_KINDS
    raise E01Error("FLOW_PROVIDER_PROOF_REQUIRED")


def _provider_inputs(parts, pins, path, digest, size, canvas):
    """Verify caller-pinned observed Flow evidence; no provider attestation/rights grant."""
    from PIL import Image
    for kind in _PROOF_KINDS:
        _require(sha256_bytes(parts[kind]) == _digest(pins[kind]), "FLOW_PROVIDER_PIN_MISMATCH")
    intent, receipt, visual = (strict_json(parts[k]) for k in _PROOF_KINDS)
    _require(all(type(v) is dict for v in (intent, receipt, visual)), "FLOW_PROVIDER_SCHEMA")
    _require(intent.get("schema") == "FlowSingleImageCapabilityIntent.v1"
             and intent.get("source") == "Google Flow standard Image UI"
             and intent.get("state") == "PRE_SEND_INTENT"
             and type(intent.get("max_displayed_credits")) is int and intent["max_displayed_credits"] == 0
             and type(intent.get("max_outputs")) is int and intent["max_outputs"] == 1
             and intent.get("model") == "Nano Banana 3"
             and intent.get("aspect") in ("16:9", "9:16")
             and intent.get("resolution") == "2K"
             and type(intent.get("prompt")) is str and bool(intent["prompt"])
             and sha256_bytes(intent["prompt"].encode("utf-8")) == intent.get("prompt_sha256")
             and type(intent.get("owner_approval")) is str and bool(intent["owner_approval"]),
             "FLOW_PROVIDER_INTENT_INVALID")
    _require(receipt.get("schema") == "FlowSingleImageCapabilityReceipt.v1"
             and receipt.get("intent_sha256") == pins["intent"]
             and receipt.get("status") == "GENERATED_DOWNLOADED_VERIFIED"
             and receipt.get("native_flow_observed") is True
             and receipt.get("full_decode_verified") is True
             and receipt.get("product_evidence") == "NOT_ESTABLISHED"
             and receipt.get("publication") == "NOT_ATTEMPTED"
             and receipt.get("training") == "NOT_ADMITTED"
             and receipt.get("rights_status", "UNKNOWN") == "UNKNOWN"
             and receipt.get("provider", "google_flow") == "google_flow"
             and receipt.get("model_observed") == intent["model"]
             and receipt.get("aspect") == intent["aspect"]
             and receipt.get("resolution_ui") == intent["resolution"]
             and receipt.get("download") == "original 2K"
             and receipt.get("format") == "PNG"
             and type(receipt.get("asset_id")) is str and bool(receipt["asset_id"])
             and all(type(receipt.get(k)) is int and receipt[k] == v for k, v in
                     {"outputs": 1, "submit_calls": 1, "displayed_credit_cost": 0,
                      "size_bytes": size}.items())
             and receipt.get("sha256") == digest,
             "FLOW_PROVIDER_RECEIPT_INVALID")
    _require(visual.get("schema") == "FlowVisualReview.v1"
             and visual.get("receipt_sha256") == pins["receipt"]
             and visual.get("original_preserved") is True
             and visual.get("watermark_visible") is True,
             "FLOW_PROVIDER_WATERMARK_UNVERIFIED")
    dims = receipt.get("dimensions")
    _require(type(dims) is list and len(dims) == 2 and all(type(v) is int and v > 0 for v in dims),
             "FLOW_PROVIDER_DIMENSIONS_INVALID")
    _require(abs(Fraction(*dims) / Fraction(*map(int, intent["aspect"].split(":"))) - 1) <= Fraction(1, 100),
             "FLOW_PROVIDER_DIMENSIONS_INVALID")
    # Decode the exact opened original, not merely the metadata/container.
    with open_regular(path) as stream:
        _require(copy_and_hash(stream) == (digest, size), "FLOW_PROVIDER_IMAGE_CHANGED")
        stream.seek(0)
        with Image.open(stream) as image:
            _require(image.format == "PNG" and list(image.size) == dims
                     and image.mode == receipt.get("image_mode"), "FLOW_PROVIDER_DIMENSIONS_INVALID")
            image.verify()
        stream.seek(0)
        with Image.open(stream) as image:
            image.load()
    return {"provider": "google_flow", "model": receipt["model_observed"],
            "intent_sha256": pins["intent"], "receipt_sha256": pins["receipt"],
            "visual_review_sha256": pins["visual_review"], "watermark_visible": True,
            "product_evidence": "NOT_ESTABLISHED", "rights_status": "UNKNOWN",
            "provider_attested": False, "verification_scope": "PINNED_OBSERVED_RECEIPT_AND_LOCAL_BYTES",
            "aspect_adaptation": {"method": "FIT_PAD", "source_dimensions": dims,
                                  "canvas_dimensions": [canvas.width, canvas.height],
                                  "distortion": False, "crop": False}}



def _provider_video_inputs(parts, pins, path, digest, size, canvas, scene, package_sha256):
    """Bind the observed one-shot receipt to the original video and A03 scene.

    The reference receipt and Q4 observation are caller-pinned local evidence,
    not provider cryptographic attestation. A04 and C06 still decode the source
    and enforce the whole exact frame timeline on render and reopen.
    """
    for kind in _VIDEO_PROOF_KINDS:
        _require(sha256_bytes(parts[kind]) == _digest(pins[kind]), "FLOW_PROVIDER_PIN_MISMATCH")
    intent, receipt, reference = (strict_json(parts[k]) for k in _VIDEO_PROOF_KINDS)
    _require(all(type(v) is dict for v in (intent, receipt, reference)), "FLOW_VIDEO_PROOF_SCHEMA")
    scope = intent.get("owner_scope")
    seconds = intent.get("duration_seconds")
    cost = intent.get("displayed_credit_cost")
    _require(intent.get("schema") == "FlowSingleVideoCapabilityIntent.v1-exploratory"
             and intent.get("state") == "PRE_SUBMIT_VERIFIED"
             and intent.get("purpose") == "FICTIONAL_CAPABILITY_TEST_ONLY"
             and intent.get("product_evidence") == "NOT_ESTABLISHED" and intent.get("rights") == "UNKNOWN"
             and intent.get("scene_id") == scene["scene_id"]
             and intent.get("package_sha256") == _digest(package_sha256)
             and type(intent.get("owner_approval_message")) is str and bool(intent["owner_approval_message"])
             and type(intent.get("observed_model")) is str and bool(intent["observed_model"])
             and intent.get("mode") == "Frames to Video, first frame only"
             and intent.get("aspect") in ("16:9", "9:16")
             and type(intent.get("resolution")) is str and bool(intent["resolution"])
             and type(intent.get("outputs")) is int and intent["outputs"] == 1
             and type(seconds) is int and seconds > 0
             and seconds == scene["duration_seconds"] and seconds * canvas.fps == scene["duration_frames"]
             and type(scope) is dict and type(scope.get("outputs")) is int and scope["outputs"] == 1
             and type(scope.get("duration_seconds")) is int and scope["duration_seconds"] == seconds
             and type(cost) is int and type(scope.get("max_existing_credits")) is int
             and 0 <= cost <= scope["max_existing_credits"]
             and all(scope.get(k) is False for k in ("purchase", "retry_if_unknown", "publication"))
             and intent.get("music_requested") is False
             and type(intent.get("prompt")) is str and bool(intent["prompt"])
             and sha256_bytes(intent["prompt"].encode("utf-8")) == intent.get("prompt_sha256"),
             "FLOW_VIDEO_INTENT_INVALID")
    _require(intent.get("source_provider_receipt_sha256") == pins["reference_receipt"]
             and type(intent.get("source_asset_id")) is str and bool(intent["source_asset_id"])
             and reference.get("schema") == "FlowSingleImageCapabilityReceipt.v1"
             and reference.get("native_flow_observed") is True
             and reference.get("full_decode_verified") is True
             and reference.get("product_evidence") == "NOT_ESTABLISHED"
             and reference.get("asset_id") == intent["source_asset_id"]
             and reference.get("sha256") == _digest(intent.get("reference_sha256")),
             "FLOW_VIDEO_REFERENCE_MISMATCH")
    # The output video remains provider-generated. Its first-frame source may
    # instead be an existing, locally observed uploaded image. Never relabel
    # that reference as a Flow-generated image or infer byte/pixel identity.
    # Both distinct reference hashes must already be pinned in the intent;
    # the receipt is local observed evidence, not a provider attestation.
    reference_details = {}
    if reference.get("status") == "UPLOADED_EXISTING_IMAGE_READBACK_VERIFIED":
        native_pin = intent.get("reference_native_readback_sha256")
        _require(reference.get("source_origin") == "INTEGRATED_IMAGEGEN_TARGETED_EDIT"
                 and type(native_pin) is str and re.fullmatch(r"[0-9a-f]{64}", native_pin) is not None
                 and native_pin == reference.get("native_readback_sha256")
                 and native_pin != intent["reference_sha256"]
                 and reference.get("pixel_identical") is False
                 and reference.get("rights_status", "UNKNOWN") == "UNKNOWN"
                 and reference.get("rights", "UNKNOWN") == "UNKNOWN",
                 "FLOW_VIDEO_REFERENCE_MISMATCH")
        reference_details = {
            "reference_status": reference["status"],
            "reference_origin": reference["source_origin"],
            "reference_native_readback_sha256": native_pin,
            "reference_pixel_identical": False,
        }
    else:
        # Preserve historical generated-reference proof bytes. Upload-specific
        # markers cannot be reclassified to take the old generated branch.
        _require(reference.get("status") == "GENERATED_DOWNLOADED_VERIFIED"
                 and reference.get("source_origin") != "INTEGRATED_IMAGEGEN_TARGETED_EDIT"
                 and "reference_native_readback_sha256" not in intent
                 and "native_readback_sha256" not in reference,
                 "FLOW_VIDEO_REFERENCE_MISMATCH")
    t, q = receipt.get("technical"), receipt.get("q4")
    _require(receipt.get("schema") == "FlowSingleVideoCapabilityReceipt.v1-exploratory"
             and receipt.get("status") == "GENERATED_DOWNLOADED_VERIFIED"
             and receipt.get("intent_sha256") == pins["intent"]
             and receipt.get("provider") == "google_flow"
             and receipt.get("native_ui_observed") is True
             and receipt.get("cryptographic_provider_attestation") is False
             and receipt.get("local_provenance") == "FLOW_UI_REPORTED_AND_ORIGINAL_DOWNLOAD_VERIFIED"
             and receipt.get("source_asset_id") == intent["source_asset_id"]
             and type(receipt.get("asset_id")) is str and bool(receipt["asset_id"])
             and receipt["asset_id"] != intent["source_asset_id"]
             and receipt.get("observed_model") == intent["observed_model"]
             and receipt.get("observed_mode") == intent["mode"]
             and receipt.get("resolution_ui") == intent["resolution"] and receipt.get("aspect") == intent["aspect"]
             and all(type(receipt.get(k)) is int and receipt[k] == v for k, v in
                     {"duration_ui_seconds": seconds, "outputs": 1, "submit_calls": 1, "displayed_cost": cost}.items())
             and receipt.get("download") == f'{intent["resolution"]} original size'
             and receipt.get("product_evidence") == "NOT_ESTABLISHED" and receipt.get("rights") == "UNKNOWN"
             and receipt.get("publication") == "NOT_ATTEMPTED" and receipt.get("training") == "NOT_ADMITTED"
             and type(t) is dict and t.get("original_sha256") == digest
             and type(t.get("size_bytes")) is int and t["size_bytes"] == size
             and type(t.get("decoded_frames")) is int and t["decoded_frames"] == scene["duration_frames"]
             and type(q) is dict and q.get("technical_status") == "SUPPORTED"
             and q.get("watermark_visible") is True and q.get("claim") == "NOT_ESTABLISHED"
             and q.get("creative_status") == "PARTIAL_FICTIONAL_MOTION_ONLY",
             "FLOW_VIDEO_RECEIPT_INVALID")
    observed = t.get("original_video")
    _require(type(observed) is dict and observed.get("codec") == "h264"
             and all(type(observed.get(k)) is int and observed[k] == v for k, v in
                     {"duration": seconds, "fps": canvas.fps, "frames": scene["duration_frames"]}.items())
             and all(type(observed.get(k)) is int and observed[k] > 0 for k in ("width", "height")),
             "FLOW_VIDEO_TIMING_INVALID")
    dims = [observed["width"], observed["height"]]
    _require(abs(Fraction(*dims) / Fraction(*map(int, intent["aspect"].split(":"))) - 1) <= Fraction(1, 100),
             "FLOW_VIDEO_DIMENSIONS_INVALID")
    # Reuse A04's bounded ffprobe runner; C06 independently checks exact decoded
    # frame timestamps and drops source audio. Do not trust reported dimensions.
    ffprobe = shutil.which("ffprobe")
    _require(ffprobe is not None, "FLOW_VIDEO_PROBE_UNAVAILABLE")
    _require(hash_file(path) == (digest, size), "FLOW_VIDEO_SOURCE_CHANGED")
    probed = strict_json(_tool([ffprobe, "-v", "error", "-protocol_whitelist", "file",
        "-enable_drefs", "0", "-select_streams", "v", "-show_entries",
        "stream=codec_name,width,height,sample_aspect_ratio,avg_frame_rate,r_frame_rate,start_pts,time_base,duration_ts",
        "-of", "json", "-i", str(path)], path.parent))
    try:
        streams = probed["streams"]
        stream = streams[0]
        _require(len(streams) == 1 and stream["codec_name"] == "h264"
                 and [stream["width"], stream["height"]] == dims
                 and stream.get("sample_aspect_ratio", "N/A") in ("N/A", "1:1")
                 and Fraction(stream["avg_frame_rate"]) == Fraction(canvas.fps)
                 and Fraction(stream["r_frame_rate"]) == Fraction(canvas.fps)
                 and int(stream["start_pts"]) == 0
                 and Fraction(stream["time_base"]) * int(stream["duration_ts"]) == seconds,
                 "FLOW_VIDEO_ACTUAL_MEDIA_MISMATCH")
    except (KeyError, IndexError, TypeError, ValueError, ArithmeticError) as exc:
        raise E01Error("FLOW_VIDEO_ACTUAL_MEDIA_MISMATCH") from exc
    _require(hash_file(path) == (digest, size), "FLOW_VIDEO_SOURCE_CHANGED")
    return {"proof_kind": VIDEO_PROOF_KIND, "provider": "google_flow", "model": receipt["observed_model"],
            "intent_sha256": pins["intent"], "receipt_sha256": pins["receipt"],
            "reference_receipt_sha256": pins["reference_receipt"], "reference_asset_id": intent["source_asset_id"],
            "reference_sha256": intent["reference_sha256"], **reference_details,
            "asset_id": receipt["asset_id"],
            "scene_id": scene["scene_id"], "package_sha256": package_sha256,
            "duration_seconds": seconds, "frame_count": scene["duration_frames"], "fps": canvas.fps,
            "watermark_visible": True, "product_evidence": "NOT_ESTABLISHED", "rights_status": "UNKNOWN",
            "provider_attested": False, "verification_scope": "PINNED_OBSERVED_VIDEO_RECEIPT_AND_LOCAL_BYTES",
            "source_audio": "OMITTED",
            "aspect_adaptation": {"method": "FIT_PAD", "source_dimensions": dims,
                                  "canvas_dimensions": [canvas.width, canvas.height],
                                  "distortion": False, "crop": False}}


def _provider_inputs_for_mime(mime, parts, pins, path, digest, size, canvas, scene, package_sha256):
    if mime == "video/mp4":
        return _provider_video_inputs(parts, pins, path, digest, size, canvas, scene, package_sha256)
    return _provider_inputs(parts, pins, path, digest, size, canvas)


def _provider_ref(proof, kind):
    return f"e01/provider-proof/{proof['receipt_sha256']}/{kind}.json"


def _provider_pin_values(proof, kinds):
    return {kind: proof[f"{kind}_sha256"] for kind in kinds}


def _assets(mapping, timeline, canvas, *, package_sha256, allow_motion=False):
    _require(type(allow_motion) is bool, "PACKAGE_MOTION_INVALID")
    _require(type(mapping) is dict and set(mapping) == {s["scene_id"] for s in timeline},
             "PACKAGE_SCENE_ASSET_SET")
    sources, paths, hashes = [], set(), {}
    for scene in timeline:
        row = mapping[scene["scene_id"]]
        _require(type(row) is dict and row.get("asset_origin") in ORIGINS
                 and set(row) == ({"path", "asset_origin", "provider_proof"}
                                   if row["asset_origin"] == "PROVIDER_GENERATED" else {"path", "asset_origin"})
                 and type(row["path"]) is str, "PACKAGE_ASSET_FIELDS")
        path = _local(row["path"])
        mime = "video/mp4" if path.suffix.lower() == ".mp4" and allow_motion else MIME.get(path.suffix.lower())
        _require(mime is not None, "PACKAGE_ASSET_PATH")
        with open_regular(path) as stream:
            _require(0 < os.fstat(stream.fileno()).st_size <= MAX_IMAGE_BYTES,
                     "PACKAGE_ASSET_SIZE")
            digest, count = copy_and_hash(stream)
        proof = None
        parts = None
        if row["asset_origin"] == "PROVIDER_GENERATED":
            supplied = row["provider_proof"]
            kinds = _provider_kinds(mime)
            _require(type(supplied) is dict
                     and set(supplied) == {f"{kind}_{suffix}" for kind in kinds
                                           for suffix in ("path", "sha256")}, "FLOW_PROVIDER_PROOF_REQUIRED")
            parts = {kind: _read(supplied[f"{kind}_path"]) for kind in kinds}
            pins = {kind: supplied[f"{kind}_sha256"] for kind in kinds}
            proof = _provider_inputs_for_mime(mime, parts, pins, path, digest, count, canvas, scene, package_sha256)
        # Only an exact provider proof may reuse identical content; one import
        # manifest/reference is reused across roles. Other origins retain the
        # existing duplicate guard, including mixed provider/human labels.
        repeat = digest in hashes
        _require(not repeat or (proof is not None and hashes[digest] == proof),
                 "PACKAGE_DUPLICATE_ASSET_CONTENT")
        _require(path not in paths or repeat, "PACKAGE_ASSET_PATH")
        paths.add(path)
        hashes[digest] = proof
        sources.append((path, mime, row["asset_origin"], digest, count, proof, parts))
    return sources


def _typed_assets(refs, source_assets, assets):
    motion = any(ref.artifact["kind"] == "video" for ref in refs)
    if motion:
        for ref, source, asset in zip(refs, source_assets, assets):
            typed = {"media_kind": ref.artifact["kind"], "mime_type": ref.artifact["mime_type"]}
            source.update(typed)
            asset.update(typed)
    return motion


def _composition(spec, refs, timeline, canvas, motion):
    if not motion:
        return compose_images(spec.narrative_intention,
                              [(ref, scene["duration_frames"]) for ref, scene in zip(refs, timeline)],
                              canvas=canvas)
    media = {}
    items = []
    for index, (ref, scene) in enumerate(zip(refs, timeline), 1):
        _require(ref.artifact_id not in media or media[ref.artifact_id] == ref, "PACKAGE_MEDIA_CONFLICT")
        media[ref.artifact_id] = ref
        items.append(SceneItem(f"scene-{index}", ref.artifact["kind"], scene["start_frame"],
                               scene["duration_frames"], ref.artifact_id))
    return create_composition(spec.narrative_intention, canvas=canvas,
                              tracks=(Track("visual", tuple(items)),), media=tuple(media.values()))


def _request(raw, pkg, spec, mode, canvas, silence, timeline, source_assets,
             owner_sha, brain_id, brain_sha, audio_binding=None, direct_raw=None):
    motion = any(a.get("media_kind") == "video" for a in source_assets)
    value = {"schema_version": "E01PackageRequest.v2" if motion else "E01PackageRequest.v1",
            "package_sha256": sha256_bytes(raw), "request_sha256": pkg["request_sha256"],
            "provenance_mode": mode, "selection_provenance": pkg.get("selection_provenance"),
            "owner_receipt_sha256": owner_sha, "a04_handoff_receipt_id": brain_id,
            "brain_receipt_validation": ("EXISTING_RECEIPT_ID_AND_PACKAGE_BINDING_ONLY"
                                         if mode == "BRAIN_WITNESSED" else
                                          "DIRECT_OWNER_READBACK" if mode == "LOCAL_MARK_D_TRANSFER" else "NOT_APPLICABLE"),
            "a04_handoff_receipt_sha256": brain_sha, "canvas": canvas.to_dict(),
            "silence": silence, "audio_plan": spec.audio.to_dict(),
            "audio_mode": "SILENT_AAC" if silence else "NO_AUDIO_TRACK",
            "scene_timeline": timeline, "source_assets": source_assets, **CLAIMS}
    if direct_raw is not None:
        value["direct_readiness_sha256"] = sha256_bytes(direct_raw)
        value["direct_a10_request_sha256"] = _canonical(direct_raw)["a10_request_sha256"]
    if audio_binding is not None:
        value["audio_binding"] = audio_binding
        if not audio_binding["audio_clock_only"]:
            value["audio_mode"] = "LOCAL_PCM_AAC"
    return value


def _render_evidence(renderer, job_id, plan):
    record = renderer.load(job_id).to_dict()  # actual full ffprobe and decode
    _require(record["state"] == "SUCCEEDED" and record["output"] is not None
             and RenderPlan.from_dict(record["plan"]).to_dict() == plan.to_dict(),
             "PACKAGE_RENDER_MISMATCH")
    return record


def _manifest(request, request_raw, assets, comp, comp_ref, render, renderer, mux=None):
    output = render["output"] if mux is None else mux["output"]
    value = {"schema_version": "E01PackageManifest.v2" if request["schema_version"] == "E01PackageRequest.v2"
             else "E01PackageManifest.v1", "state": "DELIVERED",
             "package_sha256": request["package_sha256"],
             "request_sha256": request["request_sha256"],
             "package_request_sha256": sha256_bytes(request_raw),
             "provenance_mode": request["provenance_mode"],
             "selection_provenance": request["selection_provenance"],
             "a04_handoff_receipt_id": request["a04_handoff_receipt_id"],
             "brain_receipt_validation": request["brain_receipt_validation"],
             "scene_timeline": request["scene_timeline"], "audio_mode": request["audio_mode"],
             "total_duration_seconds": sum(s["duration_frames"] for s in request["scene_timeline"]) / request["canvas"]["fps"],
             "assets": assets, "composition": {"id": comp.composition_id, "revision": comp.revision,
             "digest": comp.digest, "ref": comp_ref},
             "render": {"job_id": render["job_id"], "manifest_sha256": render["record_sha256"],
                        "manifest_ref": renderer.manifest_ref(render["job_id"])},
             "video_ref": "video.mp4", "output_sha256": output["sha256"], "output_size_bytes": output["size_bytes"],
             "video_verification": output["verification"],
             **CLAIMS}
    if "direct_readiness_sha256" in request:
        value["direct_readiness_sha256"] = request["direct_readiness_sha256"]
        value["direct_a10_request_sha256"] = request["direct_a10_request_sha256"]
    if "audio_binding" in request:
        value.update(request["audio_binding"])
        value["mux"] = mux
    return {**value, "record_sha256": sha256_bytes(canonical_bytes(value))}


def _copy_output(root, source, identity, *, filename="video.mp4"):
    dest = root / filename
    with tempfile.NamedTemporaryFile(dir=root, prefix=".package-video-", delete=False) as stream:
        temp = Path(stream.name)
        try:
            with open_regular(source) as original:
                _require(copy_and_hash(original, stream) == identity, "PACKAGE_OUTPUT_CHANGED")
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        _require(hash_file(temp) == identity, "PACKAGE_COPY_CHANGED")
        # Atomic publication without replacing an incumbent file.
        if os.name == "nt":
            temp.rename(dest)  # Windows rename fails if destination exists.
        else:
            os.link(temp, dest)
    finally:
        temp.unlink(missing_ok=True)


def _mux_binding(audio, base, output):
    body = {"schema_version": "E01LocalMuxReceipt.v1", "base_output_sha256": base["sha256"],
            "audio_source_sha256": audio["audio_source_sha256"], "audio_clock_only": audio["audio_clock_only"],
            "srt_source_sha256": audio["srt_source_sha256"], "subtitle_mode": audio["subtitle_mode"],
            "output": output, "native_witness_reverified": False, "realization_claim": False}
    return {**body, "record_sha256": sha256_bytes(canonical_bytes(body))}


def _needs_mux(audio):
    return audio is not None and (not audio["audio_clock_only"] or audio["subtitle_mode"] == "burn")


def run_script_first(package_path, output, *, package_sha256, direct_owner,
                     direct_a10_request_sha256, critique, build_scene, **options):
    """Start fresh offline scene work only from an accepted direct package.

    critique(spec) returns per-scene editorial notes or None for revision.
    build_scene(scene, script, note, directory) writes one local asset there
    and returns its normal E01 row. No provider, automatic retry or release.
    This orders callback execution, not the creation of underlying references.
    """
    raw = _read(package_path)
    digest = _digest(package_sha256)
    _, spec, mode = _package(raw, expected=digest, direct_owner=direct_owner,
                             direct_a10_request_sha256=direct_a10_request_sha256)
    _require(mode == "LOCAL_MARK_D_TRANSFER", "SCRIPT_FIRST_DIRECT_ONLY")
    _timeline(spec, options.get("fps", 24))
    root = _local(output)
    _require(not root.exists() and root.parent.is_dir(), "PACKAGE_OUTPUT_NOT_EMPTY")
    notes = critique(spec)
    _require(type(notes) is dict and set(notes) == {s.scene_id for s in spec.scenes}
             and all(type(v) is str and v.strip() for v in notes.values()),
             "SCRIPT_FIRST_REVISE")
    notes = notes.copy()
    work = root.with_name(root.name + ".scenes")
    _local(work)
    try:
        work.mkdir()
    except FileExistsError as exc:
        raise E01Error("SCRIPT_FIRST_RECONCILE_EXISTING") from exc
    mapping = {}
    for index, scene in enumerate(spec.scenes):
        directory = work / str(index)
        directory.mkdir()
        lines = tuple(s for s in spec.script if s.scene_id == scene.scene_id)
        row = build_scene(scene, lines, notes[scene.scene_id], directory)
        _require(type(row) is dict and type(row.get("path")) is str,
                 "SCRIPT_FIRST_ASSET_REQUIRED")
        path = _local(row["path"])
        _require(path.parent == directory and path.is_file(), "SCRIPT_FIRST_EXTERNAL_ASSET")
        mapping[scene.scene_id] = dict(row)
    # Reopen exact parent and use the existing media validation, custody and renderer.
    result = run_package(package_path, mapping, root, package_sha256=digest,
                         direct_owner=direct_owner,
                         direct_a10_request_sha256=direct_a10_request_sha256, **options)
    return {"render": result, "package_sha256": digest, "scene_notes": notes,
            "creative_review": "PENDING", "publication_authority": "NONE"}


def run_package(package_path, scene_assets, output, *, package_sha256=None, owner_receipt=None,
                a04_receipt=None, a04_handoff_receipt_id=None, width=1080, height=1920,
                fps=24, silence=True, audio_wav=None, audio_origin=None, subtitles_srt=None,
                subtitle_mode="sidecar", subtitle_origin=None,
                direct_owner=None, direct_a10_request_sha256=None, allow_motion=False):
    """Preview/import only. For new direct editorial work use run_script_first.

    Render local stills or explicitly enabled whole MP4 clips; supply the detached receipt ID from an existing
    verified A04 consumer. Its package binding is checked, not native reauthentication.
    """
    raw = _read(package_path)
    owner_raw = _read(owner_receipt) if owner_receipt is not None else None
    brain_raw = _read(a04_receipt) if a04_receipt is not None else None
    pkg, spec, mode = _package(raw, expected=package_sha256, owner_raw=owner_raw,
                               brain_path=a04_receipt, brain_id=a04_handoff_receipt_id,
                               direct_owner=direct_owner, direct_a10_request_sha256=direct_a10_request_sha256)
    direct_raw = (_direct_readiness(direct_owner, direct_a10_request_sha256, raw)
                  if mode == "LOCAL_MARK_D_TRANSFER" else None)
    canvas = RenderCanvas(width, height, fps)
    _require(type(silence) is bool, "PACKAGE_AUDIO_INVALID")
    timeline = _timeline(spec, fps)
    mapping = strict_json(_read(scene_assets)) if isinstance(scene_assets, (str, Path)) else scene_assets
    sources = _assets(mapping, timeline, canvas, package_sha256=sha256_bytes(raw), allow_motion=allow_motion)
    root = _local(output)
    _require(root != Path(root.anchor) and (not root.exists() or
             (root.is_dir() and not any(root.iterdir()))), "PACKAGE_OUTPUT_NOT_EMPTY")
    root.mkdir(parents=True, exist_ok=True)
    registry = ArtifactRegistry(root / "custody")
    # This is the exclusive claim for the fresh output root. Losing an identical
    # content race must not start a second import/render.
    _require(registry.put_immutable(PACKAGE, raw) is True, "PACKAGE_OUTPUT_NOT_EMPTY")
    if owner_raw is not None:
        registry.put_immutable(OWNER_RECEIPT, owner_raw)
    if direct_raw is not None:
        registry.put_immutable(DIRECT_READINESS, direct_raw)
    if brain_raw is not None:
        ref = f"e01/{a04_handoff_receipt_id}.json"
        registry.put_immutable(ref, brain_raw)
        # Bind exact captured receipt bytes, not a second external read.
        _package(raw, expected=package_sha256, brain_path=registry.safe_path(ref),
                 brain_id=a04_handoff_receipt_id)
    audio_binding = m6.capture(registry, timeline, fps,
        wav=_local(audio_wav) if audio_wav is not None else None, audio_origin=audio_origin,
        subtitle=_local(subtitles_srt) if subtitles_srt is not None else None,
        subtitle_origin=subtitle_origin, subtitle_mode=subtitle_mode)
    if audio_wav is not None:
        # The supplied local source replaces, never mixes with, the default silence.
        silence = False
    runner, bridge = LocalMediaRunner(registry), BridgeStore(registry)
    refs, assets, source_assets = [], [], []
    provider_imports = {}
    for scene, (path, mime, origin, digest, size, proof, parts) in zip(timeline, sources):
        if proof is not None:
            for kind, data in parts.items():
                registry.put_immutable(_provider_ref(proof, kind), data)
        if proof is not None and digest in provider_imports:
            imported = provider_imports[digest]
        else:
            request_media = MediaRequest(mode="import", source_path=path, mime_type=mime)
            imported = runner.import_file(request_media, **(
                {"expected_sha256": digest, "expected_size_bytes": size} if proof is not None else {}))
            if proof is not None:
                provider_imports[digest] = imported
        record = imported.to_dict()
        _require(record["state"] == "SUCCEEDED", "PACKAGE_IMPORT_FAILED")
        artifact = record["result"]["artifact"]
        _require((artifact["sha256"], artifact["size_bytes"]) == (digest, size),
                 "PACKAGE_IMPORT_SOURCE_CHANGED")
        ref = runner.manifest_ref(imported.job_id, imported.attempt)
        link = CreativeAssetLink.create(prompt=spec.narrative_intention,
            asset_role=f"scene:{scene['scene_id']}", artifact=artifact, job_id=imported.job_id,
            attempt=imported.attempt, manifest_record_sha256=record["record_sha256"],
            manifest_ref=ref, provenance_class=ORIGINS[origin], realization_claim=False,
            provider_request_ref=_provider_ref(proof, "receipt") if proof is not None else None)
        refs.append(MediaReference.from_manifest(record))
        source_assets.append({"scene_id": scene["scene_id"], "asset_origin": origin, "realization_claim": False,
                              "sha256": digest, "size_bytes": size})
        if proof is not None:
            source_assets[-1]["provider_proof"] = proof
        assets.append({**source_assets[-1], "job_id": imported.job_id, "attempt": imported.attempt,
                       "manifest_ref": ref, "manifest_sha256": record["record_sha256"],
                       "link_ref": bridge.save(link), "link_id": link.link_id})
    motion = _typed_assets(refs, source_assets, assets)
    request = _request(raw, pkg, spec, mode, canvas, silence, timeline, source_assets,
                       sha256_bytes(owner_raw) if owner_raw else None, a04_handoff_receipt_id,
                       sha256_bytes(brain_raw) if brain_raw else None, audio_binding, direct_raw)
    request_raw = canonical_bytes(request)
    registry.put_immutable(REQUEST, request_raw)
    comp = _composition(spec, refs, timeline, Canvas(width, height, FrameRate(fps, 1)), motion)
    store = CompositionStore(registry.root)
    comp = store.save(comp)
    comp_ref = store.revision_ref(comp.composition_id, comp.revision)
    plan = composition_to_render_plan(comp, silence=silence, composition_ref=comp_ref, allow_motion=motion)
    renderer = FFmpegRenderer(registry)
    rendered = renderer.render(plan).to_dict()
    _require(rendered["state"] == "SUCCEEDED", "PACKAGE_RENDER_FAILED")
    render = _render_evidence(renderer, rendered["job_id"], plan)
    mux = None
    delivered = render["output"]
    if _needs_mux(audio_binding):
        delivered = renderer.mux_local(plan, delivered,
            wav=None if audio_binding["audio_clock_only"] else (m6.WAV, audio_binding["audio_source_sha256"]),
            burn_srt=(m6.SRT, audio_binding["srt_source_sha256"]) if audio_binding["subtitle_mode"] == "burn" else None)
        mux = _mux_binding(audio_binding, render["output"], delivered)
        registry.put_immutable("e01/mux_receipt.json", canonical_bytes(mux))
    if audio_binding is not None and audio_binding["srt_source_sha256"] is not None:
        caption = registry.safe_path(m6.SRT)
        _copy_output(root, caption, hash_file(caption), filename="subtitles.srt")
    manifest = _manifest(request, request_raw, assets, comp, comp_ref, render, renderer, mux)
    _copy_output(root, registry.safe_path(delivered["ref"]),
                 (manifest["output_sha256"], manifest["output_size_bytes"]))
    registry.put_immutable(MANIFEST, canonical_bytes(manifest))
    return verify_package(root, direct_owner=direct_owner)


def verify_package(output, *, direct_owner=None):
    """Reconstruct all bindings and decode the saved MP4; never rerender."""
    root = _local(output)
    _require(root.is_dir() and (root / "custody").is_dir(), "PACKAGE_INCOMPLETE")
    registry = ArtifactRegistry(root / "custody")
    manifest_raw = _read(registry.safe_path(MANIFEST))
    manifest = _canonical(manifest_raw)
    request_raw = _read(registry.safe_path(REQUEST))
    request = _canonical(request_raw)
    raw = _read(registry.safe_path(PACKAGE))
    owner_sha = request["owner_receipt_sha256"]
    owner_raw = _read(registry.safe_path(OWNER_RECEIPT)) if owner_sha is not None else None
    brain_id, brain_sha = request["a04_handoff_receipt_id"], request["a04_handoff_receipt_sha256"]
    brain_path = registry.safe_path(f"e01/{brain_id}.json") if brain_id is not None else None
    _require((sha256_bytes(owner_raw) if owner_raw is not None else None) == owner_sha
             and (sha256_bytes(_read(brain_path)) if brain_path else None) == brain_sha,
             "PACKAGE_RECEIPT_TAMPERED")
    direct_key = request.get("direct_a10_request_sha256")
    direct_sha = request.get("direct_readiness_sha256")
    _require((direct_key is None) == (direct_sha is None), "PACKAGE_DIRECT_SCOPE_MISMATCH")
    direct_raw = _read(registry.safe_path(DIRECT_READINESS)) if direct_key is not None else None
    if direct_raw is not None:
        _require(sha256_bytes(direct_raw) == direct_sha and direct_owner is not None
                 and _direct_readiness(direct_owner, direct_key, raw) == direct_raw,
                 "PACKAGE_DIRECT_READINESS_UNVERIFIED")
    pkg, spec, mode = _package(raw, expected=request["package_sha256"], owner_raw=owner_raw,
                               brain_path=brain_path, brain_id=brain_id, direct_owner=direct_owner,
                               direct_a10_request_sha256=direct_key)
    canvas = RenderCanvas.from_dict(request["canvas"])
    timeline = _timeline(spec, canvas.fps)
    silence = request["silence"]
    _require(type(silence) is bool and len(manifest["assets"]) == len(timeline)
             and len(request["source_assets"]) == len(timeline), "PACKAGE_LAYOUT_MISMATCH")
    runner, bridge = LocalMediaRunner(registry), BridgeStore(registry)
    refs, assets, source_assets = [], [], []
    observed_proofs = {}
    for scene, a in zip(timeline, manifest["assets"]):
        record = runner.load(a["job_id"], a["attempt"]).to_dict()
        _require(record["state"] == "SUCCEEDED" and record["request"]["mode"] == "import"
                 and record["request"]["rights_status"] == "UNKNOWN"
                 and record["request"]["provider"]["network_required"] is False,
                 "PACKAGE_ASSET_NOT_SUCCEEDED")
        artifact = record["result"]["artifact"]
        ref = runner.manifest_ref(a["job_id"], a["attempt"])
        link = bridge.load(a["link_ref"])
        origin = a["asset_origin"]
        proof = a.get("provider_proof")
        if origin == "PROVIDER_GENERATED":
            kinds = _provider_kinds(artifact["mime_type"])
            _require(type(proof) is dict and all(f"{k}_sha256" in proof for k in kinds),
                     "FLOW_PROVIDER_PROOF_REQUIRED")
            # Digest must be validated before constructing any custody path.
            pins = {k: _digest(v) for k, v in _provider_pin_values(proof, kinds).items()}
            parts = {k: _read(registry.safe_path(_provider_ref(proof, k))) for k in kinds}
            _require(_provider_inputs_for_mime(artifact["mime_type"], parts, pins, registry.safe_path(artifact["path"]),
                                          artifact["sha256"], artifact["size_bytes"], canvas, scene, sha256_bytes(raw)) == proof,
                     "FLOW_PROVIDER_PROOF_CHANGED")
        else:
            _require(proof is None, "FLOW_PROVIDER_ORIGIN_RELABELED")
        identity = artifact["sha256"]
        if identity in observed_proofs:
            old_proof, old_ref = observed_proofs[identity]
            _require(proof is not None and old_proof == proof and old_ref == ref,
                     "PACKAGE_DUPLICATE_ASSET_CONTENT")
        observed_proofs[identity] = (proof, ref)
        _require(origin in ORIGINS and link.asset_role == f"scene:{scene['scene_id']}"
                 and link.prompt == spec.narrative_intention and link.provenance_class == ORIGINS[origin]
                 and link.realization_claim is False and link.job_id == a["job_id"]
                 and link.attempt == a["attempt"] and link.manifest_ref == ref
                 and link.manifest_record_sha256 == record["record_sha256"]
                 and link.artifact_sha256 == artifact["sha256"]
                 and link.provider_request_ref == (_provider_ref(proof, "receipt") if proof is not None else None),
                 "PACKAGE_LINK_MISMATCH")
        source_assets.append({"scene_id": scene["scene_id"], "asset_origin": origin, "realization_claim": False,
                              "sha256": artifact["sha256"], "size_bytes": artifact["size_bytes"]})
        if proof is not None:
            source_assets[-1]["provider_proof"] = proof
        assets.append({**source_assets[-1], "job_id": a["job_id"], "attempt": a["attempt"],
                       "manifest_ref": ref, "manifest_sha256": record["record_sha256"],
                       "link_ref": a["link_ref"], "link_id": link.link_id})
        refs.append(MediaReference.from_manifest(record))
    audio_binding = m6.reopen(registry, timeline, canvas.fps, request["audio_binding"]) if "audio_binding" in request else None
    _require(audio_binding is None or audio_binding["audio_clock_only"] or not silence, "M6_AUDIO_BASE_MISMATCH")
    motion = _typed_assets(refs, source_assets, assets)
    expected_request = _request(raw, pkg, spec, mode, canvas, silence, timeline,
                                source_assets, owner_sha, brain_id, brain_sha, audio_binding, direct_raw)
    _require(canonical_bytes(expected_request) == request_raw, "PACKAGE_REQUEST_MISMATCH")
    store = CompositionStore(registry.root)
    comp = store.load(manifest["composition"]["id"], manifest["composition"]["revision"])
    expected = _composition(spec, refs, timeline, Canvas(canvas.width, canvas.height, FrameRate(canvas.fps, 1)), motion)
    _require(comp.to_dict() == expected.to_dict(), "PACKAGE_COMPOSITION_MISMATCH")
    comp_ref = store.revision_ref(comp.composition_id, comp.revision)
    plan = composition_to_render_plan(comp, silence=silence, composition_ref=comp_ref, allow_motion=motion)
    renderer = FFmpegRenderer(registry)
    render = _render_evidence(renderer, manifest["render"]["job_id"], plan)
    mux = None
    if _needs_mux(audio_binding):
        supplied = _canonical(_read(registry.safe_path("e01/mux_receipt.json")))
        verified = renderer.verify_local_mux(plan, supplied["output"],
                                             expected_audio=not audio_binding["audio_clock_only"] or silence)
        mux = _mux_binding(audio_binding, render["output"], verified)
        _require(supplied == mux, "M6_MUX_RECEIPT_CHANGED")
    if audio_binding is not None and audio_binding["srt_source_sha256"] is not None:
        _require(hash_file(_local(root / "subtitles.srt"))[0] == audio_binding["srt_source_sha256"], "M6_SIDECAR_CHANGED")
    expected_manifest = _manifest(request, request_raw, assets, comp, comp_ref, render, renderer, mux)
    _require(canonical_bytes(expected_manifest) == manifest_raw
             and _read(registry.safe_path(MANIFEST)) == manifest_raw
             and _read(registry.safe_path(REQUEST)) == request_raw
             and _read(registry.safe_path(PACKAGE)) == raw
             and (owner_raw is None or _read(registry.safe_path(OWNER_RECEIPT)) == owner_raw)
             and (brain_path is None or sha256_bytes(_read(brain_path)) == brain_sha)
             and (direct_raw is None or _read(registry.safe_path(DIRECT_READINESS)) == direct_raw
                  and _direct_readiness(direct_owner, direct_key, raw) == direct_raw),
             "PACKAGE_MANIFEST_MISMATCH")
    _require(hash_file(_local(root / "video.mp4")) ==
             (manifest["output_sha256"], manifest["output_size_bytes"]), "PACKAGE_OUTPUT_MISMATCH")
    return {**manifest, "ffprobe_full_decode": True, "video": str(root / "video.mp4")}
