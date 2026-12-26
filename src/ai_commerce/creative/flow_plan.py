"""Closed, Flow-only companion content. No provider, capability or rights assertion."""
from __future__ import annotations

from decimal import Decimal
import re

from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
from ._validation import CreativeValidationError, exact_fields, require_text
from .models import require_digest

SCHEMA = "A03FlowProductionPlan.v1"
PLAN_KIND = "brain-flow-production-plans"
MAX_PLAN_BYTES = 128 * 1024
MODES = frozenset({"TEXT_TO_VIDEO", "INGREDIENTS", "FIRST_FRAME", "FIRST_LAST_FRAMES"})
ROLES = frozenset({"product", "character", "location", "style", "prop", "first_frame", "last_frame", "source_clip"})
_PAYLOAD = {"flow_intent", "creative_direction", "reference_plan", "shot_program",
            "post_plan", "verification_plan", "recipe_provenance"}
_BINDING = {"schema_version", "status", "source_sha", "journey_id", "cycle_id", "job_id",
            "request_sha256", "direct_binding_sha256", "r2_sha256", "r3_sha256",
            "parent_package_ref", "parent_package_sha256", "selected_pin",
            "plan_revision", "parent_plan_sha256", "media_status"}


def need(condition, message):
    if not condition:
        raise CreativeValidationError(message)


def text(value, label):
    require_text(value, label)
    need(len(value.encode("utf-8")) <= 16384, f"{label}: text too large")
    return value


def prompt(value, label):
    text(value, label)
    # Logical asset ids live in bindings, never as unresolved prompt tokens.
    need(not re.search(r"\{\{[^}]*\}\}|\$\{[^}]*\}|<[^>]*(?:placeholder|asset_id)[^>]*>|(?<!\w)@[\w-]+",
                       value, re.I), f"{label}: unresolved prompt handle")
    return value


def rows(value, label, *, required=True):
    need(type(value) is list and (not required or bool(value)) and len(value) <= 128,
         f"{label}: invalid array")
    return value


def texts(value, label, *, required=True):
    values = rows(value, label, required=required)
    for item in values:
        text(item, label)
    need(len(set(values)) == len(values), f"{label}: duplicate")
    return values


def integer(value, label, minimum=0):
    need(type(value) is int and value >= minimum, f"{label}: invalid integer")
    return value


def ms(value):
    converted = Decimal(str(value)) * 1000
    need(converted.is_finite() and converted == converted.to_integral_value(),
         "FLOW_PARENT_SCENE_NOT_INTEGER_MS")
    return int(converted)


def _validate_graph(assets, used):
    complete, active = set(), set()

    def visit(asset_id):
        need(asset_id in assets and asset_id not in active, "FLOW_ASSET_MISSING_OR_CYCLIC")
        if asset_id in complete:
            return
        active.add(asset_id)
        for dep in assets[asset_id]["depends_on"]:
            visit(dep)
        active.remove(asset_id)
        complete.add(asset_id)

    for asset_id in used:
        visit(asset_id)
    need(complete == set(assets), "FLOW_UNREFERENCED_ASSET")


def _payload(candidate, package):
    payload = exact_fields(candidate, _PAYLOAD)
    need(payload["flow_intent"] == "GOOGLE_FLOW", "FLOW_INTENT_REQUIRED")
    spec = package["spec"]
    direction = exact_fields(payload["creative_direction"], {"visual_grammar", "must_preserve", "creative_freedoms"})
    text(direction["visual_grammar"], "visual grammar")
    texts(direction["must_preserve"], "must preserve")
    texts(direction["creative_freedoms"], "freedoms", required=False)
    scene_ids = [s["scene_id"] for s in spec["scenes"]]
    authorized = set(package["evidence_refs"]) | {a["source_ref"] for a in spec["attributions"]}
    assets = {}
    for raw in rows(payload["reference_plan"], "reference plan", required=False):
        item = exact_fields(raw, {"asset_id", "role", "origin", "source_ref", "rights_status",
                                  "depends_on", "scene_refs", "image_prompt", "visible_anchors", "qa"})
        key = text(item["asset_id"], "asset id")
        need(key not in assets and item["role"] in ROLES, "FLOW_ASSET_ID_OR_ROLE")
        need(set(texts(item["scene_refs"], "asset scenes")) <= set(scene_ids), "FLOW_ASSET_SCENE_UNKNOWN")
        texts(item["depends_on"], "asset dependencies", required=False)
        texts(item["visible_anchors"], "asset visible anchors")
        texts(item["qa"], "asset QA")
        need(item["rights_status"] == "UNKNOWN", "FLOW_PLAN_CANNOT_GRANT_RIGHTS")
        ref = item["source_ref"]
        need(ref is None or (type(ref) is str and ref in authorized), "FLOW_SOURCE_NOT_IN_PARENT")
        origin = item["origin"]
        if item["role"] == "source_clip":
            need(origin == "EXISTING_ASSET", "FLOW_SOURCE_CLIP_MUST_EXIST")
        if origin == "GENERATE_IMAGE":
            prompt(item["image_prompt"], "image prompt")
            need(ref is None, "FLOW_GENERATED_REF_NOT_OBSERVED")
        elif origin == "EXISTING_ASSET":
            need(item["image_prompt"] is None and not item["depends_on"], "FLOW_EXISTING_ASSET_FIELDS")
        elif origin == "EXTRACT_FRAME":
            need(item["image_prompt"] is None and len(item["depends_on"]) == 1, "FLOW_FRAME_EXTRACTION_PARENT")
        else:
            need(False, "FLOW_ASSET_ORIGIN")
        assets[key] = item
    # Cross-scene dependencies may be shared only when declared for each consuming scene.
    for asset in assets.values():
        for dep in asset["depends_on"]:
            need(dep in assets and set(asset["scene_refs"]) <= set(assets[dep]["scene_refs"]),
                 "FLOW_CROSS_SCENE_DEPENDENCY")
            if asset["origin"] == "EXTRACT_FRAME":
                need(assets[dep]["role"] == "source_clip", "FLOW_FRAME_EXTRACTION_REQUIRES_CLIP")
            elif assets[dep]["role"] == "source_clip":
                need(False, "FLOW_SOURCE_CLIP_ONLY_FOR_FRAME_EXTRACTION")

    bounds, end = {}, 0
    for scene in spec["scenes"]:
        start = end
        end += ms(scene["duration_seconds"])
        bounds[scene["scene_id"]] = (start, end)
    script = {s["segment_id"]: s for s in spec["script"]}
    spoken_order = [seg for seg, s in script.items() if s["speech_mode"] == "SPOKEN"]
    spoken = set(spoken_order)
    used, used_script, shot_ids, cursor = set(), [], set(), 0
    for raw in rows(payload["shot_program"], "shot program"):
        shot = exact_fields(raw, {"shot_id", "source_scene_id", "purpose", "timeline_in_ms", "timeline_out_ms",
                                  "trim_in_ms", "trim_out_ms", "generate_duration_ms", "aspect",
                                  "preferred_model_family", "mode", "reference_bindings", "state_s0", "action",
                                  "state_s1", "causal_beats", "camera", "editorial_transition", "prompt",
                                  "audio_intent", "script_refs", "must_preserve", "creative_freedoms",
                                  "acceptance", "failure"})
        key = text(shot["shot_id"], "shot id")
        scene = shot["source_scene_id"]
        need(key not in shot_ids and type(scene) is str and scene in bounds, "FLOW_SHOT_ID_OR_SCENE")
        shot_ids.add(key)
        begin, finish = (integer(shot[k], k) for k in ("timeline_in_ms", "timeline_out_ms"))
        lo, hi = bounds[scene]
        need(begin == cursor and lo <= begin < finish <= hi, "FLOW_TIMELINE_GAP_OVERLAP_OR_SCENE")
        cursor = finish
        trim_in, trim_out, generate = (integer(shot[k], k) for k in ("trim_in_ms", "trim_out_ms", "generate_duration_ms"))
        need(trim_in < trim_out <= generate and trim_out-trim_in == finish-begin,
             "FLOW_TRIM_DURATION_MISMATCH")
        for name in ("purpose", "aspect", "preferred_model_family", "state_s0", "action", "state_s1",
                     "camera", "editorial_transition"):
            text(shot[name], name)
        need(any(t["media_kind"] == "video" and scene in t["scene_refs"] and shot["aspect"] == t["aspect_ratio"]
                 for t in spec["media_targets"]), "FLOW_TARGET_ASPECT_NOT_IN_PARENT")
        for name in ("causal_beats", "must_preserve", "acceptance", "failure"):
            texts(shot[name], name)
        texts(shot["creative_freedoms"], "shot freedoms", required=False)
        prompt(shot["prompt"], "motion prompt")
        mode = shot["mode"]
        need(type(mode) is str and mode in MODES, "FLOW_SHOT_MODE")
        bound, roles = set(), []
        for raw_binding in rows(shot["reference_bindings"], "shot reference bindings", required=False):
            link = exact_fields(raw_binding, {"asset_id", "role"})
            asset_id = text(link["asset_id"], "bound asset id")
            need(asset_id not in bound and asset_id in assets, "FLOW_BOUND_ASSET_INVALID")
            asset = assets[asset_id]
            need(link["role"] == asset["role"] and scene in asset["scene_refs"], "FLOW_ASSET_ROLE_OR_SCENE")
            bound.add(asset_id)
            roles.append(asset["role"])
        used |= bound
        need((mode == "TEXT_TO_VIDEO" and not roles)
             or (mode == "INGREDIENTS" and bool(roles) and not ({"first_frame", "last_frame", "source_clip"} & set(roles)))
             or (mode == "FIRST_FRAME" and roles == ["first_frame"])
             or (mode == "FIRST_LAST_FRAMES" and roles == ["first_frame", "last_frame"]),
             "FLOW_MODE_REFERENCE_MISMATCH")
        audio = shot["audio_intent"]
        need(audio in ("SILENCE", "AMBIENCE", "NATIVE_DIALOGUE", "POST_VOICEOVER"), "FLOW_AUDIO_INTENT")
        refs = texts(shot["script_refs"], "shot script refs", required=False)
        need(set(refs) <= spoken and all(script[r]["scene_id"] == scene for r in refs),
             "FLOW_SCRIPT_REFERENCE_MISMATCH")
        need(refs == spoken_order[len(used_script):len(used_script) + len(refs)],
             "FLOW_SCRIPT_SEQUENCE_MISMATCH")
        used_script.extend(refs)
        if audio in ("NATIVE_DIALOGUE", "POST_VOICEOVER"):
            need(bool(refs), "FLOW_SPOKEN_SCRIPT_REQUIRED")
            if audio == "NATIVE_DIALOGUE":
                # Formatting can vary by model; exact approved words cannot.
                at = 0
                for ref in refs:
                    words = script[ref]["spoken_text"]
                    found = shot["prompt"].find(words, at)
                    need(found >= 0, "FLOW_NATIVE_DIALOGUE_SCRIPT_CHANGED_OR_REORDERED")
                    at = found + len(words)
        else:
            need(not refs, "FLOW_NO_SPEECH_HAS_SCRIPT")
        if spec["audio"]["mode"] == "SILENCE":
            need(audio == "SILENCE", "FLOW_PARENT_SILENCE_REQUIRED")
    need(cursor == end and spoken_order == used_script, "FLOW_TIMELINE_OR_SCRIPT_INCOMPLETE")
    _validate_graph(assets, used)
    post = exact_fields(payload["post_plan"], {"assembly_notes", "script_policy", "conditional_edits"})
    text(post["assembly_notes"], "assembly notes")
    need(post["script_policy"] == "PRESERVE_PARENT_EXACT", "FLOW_SCRIPT_POLICY")
    for raw in rows(post["conditional_edits"], "conditional edits", required=False):
        edit = exact_fields(raw, {"shot_id", "operation", "prompt", "preserve", "condition"})
        need(edit["shot_id"] in shot_ids and edit["operation"] in ("EDIT", "EXTEND"), "FLOW_POST_PARENT")
        prompt(edit["prompt"], "edit prompt")
        texts(edit["preserve"], "edit invariants")
        text(edit["condition"], "edit condition")
    verify = exact_fields(payload["verification_plan"], {"continuity", "claims_and_rights"})
    texts(verify["continuity"], "continuity checks")
    texts(verify["claims_and_rights"], "claim/rights checks")
    recipe = exact_fields(payload["recipe_provenance"], {"method_version", "evidence_refs", "capability_status"})
    text(recipe["method_version"], "method version")
    texts(recipe["evidence_refs"], "method evidence refs")
    need(recipe["capability_status"] == "UNVERIFIED", "FLOW_NATIVE_CAPABILITY_UNVERIFIED")
    need(len(canonical_bytes(payload)) <= MAX_PLAN_BYTES, "FLOW_PLAN_TOO_LARGE")
    return payload


def binding(task, readiness, package):
    request = task["request"]
    return {"schema_version": SCHEMA, "status": "PLAN_READY", "media_status": "NOT_GENERATED",
            "source_sha": request["source_sha"], "journey_id": request["journey_id"],
            "cycle_id": request["cycle_id"], "job_id": request["job_id"],
            "request_sha256": readiness["request_sha256"],
            "direct_binding_sha256": readiness["direct_binding_sha256"],
            "r2_sha256": readiness["r2_sha256"], "r3_sha256": readiness["r3_sha256"],
            "parent_package_ref": "sha256:" + readiness["package_sha256"],
            "parent_package_sha256": readiness["package_sha256"],
            "selected_pin": package["selected_pin"]}


def build_plan(candidate, *, parent_binding, package, revision=1, parent_plan_sha256=None):
    integer(revision, "plan revision", 1)
    if revision == 1:
        need(parent_plan_sha256 is None, "FLOW_INITIAL_REVISION_HAS_PARENT")
    else:
        require_digest(parent_plan_sha256)
    body = {**parent_binding, "plan_revision": revision, "parent_plan_sha256": parent_plan_sha256,
            **_payload(candidate, package)}
    need(len(canonical_bytes(body)) <= MAX_PLAN_BYTES, "FLOW_PLAN_TOO_LARGE")
    return body


def validate_plan(record, *, parent_binding, package):
    value = exact_fields(record, _PAYLOAD | _BINDING)
    rebuilt = build_plan({key: value[key] for key in _PAYLOAD}, parent_binding=parent_binding,
                         package=package, revision=value["plan_revision"],
                         parent_plan_sha256=value["parent_plan_sha256"])
    need(canonical_bytes(rebuilt) == canonical_bytes(value), "FLOW_PLAN_PARENT_MISMATCH")
    return value


def payload_digest(plan):
    return sha256_bytes(canonical_bytes({key: plan[key] for key in _PAYLOAD}))
