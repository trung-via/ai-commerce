"""A04 Flow companion input resolution; deliberately pure/local, never submits."""
from __future__ import annotations

from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
from ai_commerce.creative._validation import exact_fields, read_json
from ai_commerce.creative.flow_plan import MODES, integer, need, rows, text, texts
from ai_commerce.creative.models import require_digest
from ai_commerce.opportunity.signals.files import local_path, read_local
from .files import validate_media_file
from .generation import GenerationJobRequest


def _read_pinned(path, expected, *, limit=256 * 1024):
    require_digest(expected)
    raw = read_local(local_path(path), limit=limit)
    need(sha256_bytes(raw) == expected, "FLOW_INPUT_DIGEST_MISMATCH")
    return raw


def _json_pinned(path, expected):
    return read_json(_read_pinned(path, expected).decode("utf-8"))


def resolve_flow_dry_run(*, plan, plan_sha256, authorization_ref,
                         input_path, input_sha256, parent_package):
    """Validate exact local fixtures via A04; no actual UI settings/rights proof.

    A trusted owner must explicitly transfer a fixture envelope. Unknown real
    capability remains unknown. No native dispatch or mapping is supported.
    """
    body = exact_fields(_json_pinned(input_path, input_sha256),
                        {"schema_version", "scope", "plan_sha256", "authorization_ref",
                         "capability", "assets"})
    need(body["schema_version"] == "A04FlowDryRunInputs.v1" and
         body["scope"] == "LOCAL_DRY_RUN_FIXTURE_ONLY" and
         body["plan_sha256"] == plan_sha256 and body["authorization_ref"] == authorization_ref,
         "FLOW_DRY_RUN_BINDING")
    capability = exact_fields(body["capability"], {"path", "sha256"})
    cap = exact_fields(_json_pinned(capability["path"], capability["sha256"]),
                       {"schema_version", "scope", "surface", "model_family", "model",
                        "effective_audio", "modes"})
    need(cap["schema_version"] == "FlowDryRunCapability.v1" and
         cap["scope"] == "LOCAL_DRY_RUN_FIXTURE_ONLY" and cap["surface"] == "FIXTURE",
         "FLOW_NATIVE_CAPABILITY_NOT_VERIFIED")
    for name in ("model_family", "model"):
        text(cap[name], name)
    need(cap["effective_audio"] in ("SILENT", "AUDIO_ENABLED"), "FLOW_AUDIO_CAPABILITY_UNKNOWN")
    modes = {}
    for raw in rows(cap["modes"], "fixture modes"):
        item = exact_fields(raw, {"mode", "durations_ms", "aspects", "max_refs"})
        mode = item["mode"]
        need(type(mode) is str and mode in MODES and mode not in modes, "FLOW_CAPABILITY_MODE_INVALID")
        durations = rows(item["durations_ms"], "duration options")
        need(all(type(v) is int and v > 0 for v in durations) and len(set(durations)) == len(durations),
             "FLOW_CAPABILITY_DURATION")
        texts(item["aspects"], "aspect options")
        integer(item["max_refs"], "max refs")
        modes[mode] = item

    assets = {}
    expected_assets = {item["asset_id"]: item for item in plan["reference_plan"]}
    # Planned extraction must later prove an actual approved parent clip/frame
    # lineage. This pure image-fixture resolver does not establish that proof.
    need(not any(a["origin"] == "EXTRACT_FRAME" or a["role"] == "source_clip"
                 for a in expected_assets.values()),
         "FLOW_FRAME_EXTRACTION_LINEAGE_NOT_VERIFIED")
    for raw in rows(body["assets"], "asset input files", required=False):
        item = exact_fields(raw, {"asset_id", "path", "sha256", "mime_type", "rights_evidence"})
        key = text(item["asset_id"], "asset id")
        need(key in expected_assets and key not in assets, "FLOW_UNEXPECTED_INPUT_ASSET")
        need(item["mime_type"] in ("image/png", "image/jpeg", "image/webp"), "FLOW_FIXTURE_IMAGE_REQUIRED")
        content = _read_pinned(item["path"], item["sha256"], limit=8*1024*1024)
        # Existing bounded media validation; subsequent fresh read catches
        # changed content. The local dry-run does not expose a submit handle.
        verification = validate_media_file(local_path(item["path"]), item["mime_type"])
        need(verification.kind == "image", "FLOW_FIXTURE_IMAGE_REQUIRED")
        _read_pinned(item["path"], item["sha256"], limit=8*1024*1024)
        rights = exact_fields(item["rights_evidence"], {"path", "sha256"})
        assertion = exact_fields(_json_pinned(rights["path"], rights["sha256"]),
                                 {"schema_version", "scope", "plan_sha256", "authorization_ref",
                                  "asset_id", "asset_sha256", "source_ref"})
        need(assertion == {"schema_version": "FlowDryRunAssetAuthorization.v1",
                           "scope": "SYNTHETIC_OR_OWNER_SUPPLIED_FIXTURE_ONLY",
                           "plan_sha256": plan_sha256, "authorization_ref": authorization_ref,
                           "asset_id": key, "asset_sha256": item["sha256"],
                           "source_ref": expected_assets[key]["source_ref"]},
             "FLOW_ASSET_LOCAL_AUTHORIZATION_MISMATCH")
        assets[key] = {"asset_id": key, "sha256": item["sha256"], "size_bytes": len(content),
                       "mime_type": item["mime_type"], "rights_evidence_sha256": rights["sha256"],
                       "source_ref": assertion["source_ref"], "rights_status": "FIXTURE_ONLY",
                       "planned_origin": expected_assets[key]["origin"],
                       "planned_dependencies": expected_assets[key]["depends_on"],
                       "media_lineage": "UNVERIFIED"}
    need(set(assets) == set(expected_assets), "FLOW_REQUIRED_INPUT_ASSET_MISSING")

    script = {item["segment_id"]: item for item in parent_package["spec"]["script"]}
    resolved = []
    for shot in plan["shot_program"]:
        mode = modes.get(shot["mode"])
        need(mode is not None and shot["generate_duration_ms"] in mode["durations_ms"] and
             shot["aspect"] in mode["aspects"] and len(shot["reference_bindings"]) <= mode["max_refs"] and
             shot["preferred_model_family"] in ("UNKNOWN", cap["model_family"]),
             "FLOW_SETTINGS_UNSUPPORTED")
        # Effective project mute is distinct from an authored prompt. Native
        # dialogue/ambience cannot be simulated as supported on silent fixture.
        need((shot["audio_intent"] in ("SILENCE", "POST_VOICEOVER") and cap["effective_audio"] == "SILENT")
             or (shot["audio_intent"] in ("AMBIENCE", "NATIVE_DIALOGUE") and cap["effective_audio"] == "AUDIO_ENABLED"),
             "FLOW_EFFECTIVE_AUDIO_MISMATCH")
        prompt_sha = sha256_bytes(shot["prompt"].encode("utf-8"))
        decision = {"schema_version": "FlowResolvedDryRunShot.v1", "scope": body["scope"],
                    "plan_sha256": plan_sha256, "input_sha256": input_sha256,
                    "capability_sha256": capability["sha256"], "shot_id": shot["shot_id"],
                    "source_scene_id": shot["source_scene_id"], "mode": shot["mode"],
                    "duration_ms": shot["generate_duration_ms"], "aspect": shot["aspect"],
                    "effective_audio": cap["effective_audio"], "audio_intent": shot["audio_intent"], "model": cap["model"],
                    "script_segments": [script[key] for key in shot["script_refs"]],
                    "reference_bindings": [assets[r["asset_id"]] | {"role": r["role"]} for r in shot["reference_bindings"]],
                    "prompt": shot["prompt"], "authored_prompt_sha256": prompt_sha,
                    "resolved_prompt_sha256": prompt_sha, "submitted_prompt_sha256": None}
        decision_sha = sha256_bytes(canonical_bytes(decision))
        # Use the existing v2 request record, not a new provider bridge. This
        # nominal fixture provider is not a selectable Flow adapter. Rights
        # UNKNOWN prevents treating local evidence as a real release grant.
        request = GenerationJobRequest(provider="google-flow-dry-run-fixture",
            model=cap["model"], source_ref="sha256:" + decision_sha, source_sha256=decision_sha,
            mime_type="video/mp4", prompt_sha256=prompt_sha, prompt_version=plan["schema_version"])
        resolved.append({"decision": decision, "decision_sha256": decision_sha,
                         "generation_request": request.to_dict(), "generation_request_sha256": request.digest})
    return {"schema_version": "A04FlowInputReadback.v1", "status": "INPUT_READY",
            "scope": body["scope"], "plan_sha256": plan_sha256, "input_sha256": input_sha256,
            "native_capability": "UNVERIFIED", "provider_submission": "NOT_ATTEMPTED",
            "handoff_status": "LOCAL_TYPED_REQUEST_READBACK_ONLY", "pulse_execution": "NOT_ATTEMPTED",
            "rights_status": "UNKNOWN", "media_status": "NOT_GENERATED", "resolved_shots": resolved,
            "conditional_edits": "NOT_RESOLVED", "asset_readbacks": [assets[k] for k in sorted(assets)],
            "a04_invoked": False}
