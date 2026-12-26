from copy import deepcopy

import pytest

from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
from ai_commerce.creative.flow_plan import PLAN_KIND
from ai_commerce.creative.sidecars import CreativeSidecarStore
from ai_commerce.production_orchestration import a03_brain_acceptance as incumbent
from ai_commerce.production_orchestration.a03_flow import (
    commit_a03_flow_plan, inspect_a04_flow_inputs, read_a03_flow_plan,
)
from test_a03_brain_acceptance import direct, _body, _transfer
from test_a04_media_operations import png


def _write(path, data):
    raw = canonical_bytes(data)
    path.write_bytes(raw)
    return {"path": str(path), "sha256": sha256_bytes(raw)}


@pytest.fixture
def selected(direct, tmp_path):
    owner, key, store, _, _ = direct
    task = incumbent.register_a03_direct_task(owner, key)
    body = _body(task)
    accepted = incumbent.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    assert accepted.status == "R2_R3_DIRECT_OUTPUT_VERIFIED"
    return owner, key, store, task, accepted, body["r3"]["production_spec"]


def candidate(spec):
    program = []
    cursor = 0
    for s in spec["scenes"]:
        duration = int(s["duration_seconds"] * 1000)
        refs = [item["segment_id"] for item in spec["script"]
                if item["scene_id"] == s["scene_id"] and item["speech_mode"] == "SPOKEN"]
        program.append({"shot_id": "shot-" + s["scene_id"], "source_scene_id": s["scene_id"],
            "purpose": "Show the observed change", "timeline_in_ms": cursor, "timeline_out_ms": cursor + duration,
            "trim_in_ms": 0, "trim_out_ms": duration, "generate_duration_ms": 8000,
            "aspect": "9:16", "preferred_model_family": "UNKNOWN", "mode": "TEXT_TO_VIDEO",
            "reference_bindings": [], "state_s0": s["state_s0"], "action": s["action"],
            "state_s1": s["state_s1"], "causal_beats": ["A deliberate transition"],
            "camera": "Stable camera", "editorial_transition": "Cut on movement",
            "prompt": "Máy quay ổn định; cho thấy chuyển động thật, không biến dạng.",
            "audio_intent": "POST_VOICEOVER" if refs else "SILENCE", "script_refs": refs,
            "must_preserve": ["Keep main subject"], "creative_freedoms": ["Soft lighting"],
            "acceptance": ["Consistent geometry"], "failure": ["An unexpected new object"]})
        cursor += duration
    return {"flow_intent": "GOOGLE_FLOW",
            "creative_direction": {"visual_grammar": "Quiet editorial", "must_preserve": ["Same subject"],
                                   "creative_freedoms": ["Subtle contrast"]},
            "reference_plan": [], "shot_program": program,
            "post_plan": {"assembly_notes": "Preserve timeline; local voiceover if needed",
                          "script_policy": "PRESERVE_PARENT_EXACT", "conditional_edits": []},
            "verification_plan": {"continuity": ["Compare first and final frames"],
                                  "claims_and_rights": ["No added factual claims"]},
            "recipe_provenance": {"method_version": "fixture-v1", "evidence_refs": ["fixture recipe"],
                                  "capability_status": "UNVERIFIED"}}


def _commit(tmp_path, selected, data, **kwargs):
    owner, key, _, _, accepted, _ = selected
    authored = _write(tmp_path / "flow-candidate.json", data)
    return commit_a03_flow_plan(owner, key, candidate_path=authored["path"],
        candidate_sha256=authored["sha256"], expected_parent_package_sha256=accepted.package_sha256, **kwargs)


def _inputs(tmp_path, selected, sha, *, mode="TEXT_TO_VIDEO", max_refs=0, rows=(), edits=None):
    _, _, _, task, _, _ = selected
    cap = {"schema_version": "FlowDryRunCapability.v1", "scope": "LOCAL_DRY_RUN_FIXTURE_ONLY",
           "surface": "FIXTURE", "model_family": "fixture-family", "model": "fixture-model",
           "effective_audio": "SILENT",
           "modes": [{"mode": "TEXT_TO_VIDEO", "durations_ms": [8000], "aspects": ["9:16"], "max_refs": 0}]}
    if mode != "TEXT_TO_VIDEO":
        cap["modes"].append({"mode": mode, "durations_ms": [8000], "aspects": ["9:16"], "max_refs": max_refs})
    if edits:
        cap.update(edits)
    ref = _write(tmp_path / "capability.json", cap)
    return _write(tmp_path / "inputs.json", {"schema_version": "A04FlowDryRunInputs.v1",
        "scope": "LOCAL_DRY_RUN_FIXTURE_ONLY", "plan_sha256": sha,
        "authorization_ref": task["authorization_ref"], "capability": ref, "assets": list(rows)})


def _resolve(selected, sha, inputs):
    owner, key, _, _, _, _ = selected
    return inspect_a04_flow_inputs(owner, key, plan_sha256=sha, input_path=inputs["path"],
                                   input_sha256=inputs["sha256"])


def test_flow_exact_parent_readback_dedup_revision_and_fixture_consumer(selected, tmp_path, monkeypatch):
    owner, key, store, task, parent, spec = selected
    before = incumbent.inspect_a04_direct_readiness(owner, key)
    original = {p: p.read_bytes() for p in store.root.rglob("*.json")}
    assert not (store.root / PLAN_KIND).exists()
    data = candidate(spec)
    sha, plan = _commit(tmp_path, selected, data)
    assert _commit(tmp_path, selected, data) == (sha, plan)
    assert plan["parent_package_sha256"] == parent.package_sha256
    assert plan["source_sha"] == task["request"]["source_sha"]
    assert plan["r2_sha256"] == parent.r2_sha256 and plan["r3_sha256"] == parent.r3_sha256
    assert plan["plan_revision"] == 1 and plan["media_status"] == "NOT_GENERATED"
    assert read_a03_flow_plan(owner, key, plan_sha256=sha) == plan
    assert sha256_bytes(store._path(PLAN_KIND, sha).read_bytes()) == sha
    with pytest.raises(ValueError, match="UNCHANGED"):
        _commit(tmp_path, selected, data, parent_plan_sha256=sha)
    data["creative_direction"]["visual_grammar"] = "A warmer light"
    revised_sha, revised = _commit(tmp_path, selected, data, parent_plan_sha256=sha)
    assert revised_sha != sha and revised["plan_revision"] == 2
    assert revised["parent_plan_sha256"] == sha
    assert _commit(tmp_path, selected, data, parent_plan_sha256=sha) == (revised_sha, revised)
    def no_write(*args, **kwargs):
        pytest.fail("A04 / Flow readback must not write")
    monkeypatch.setattr(CreativeSidecarStore, "_save", no_write)
    inputs = _inputs(tmp_path, selected, revised_sha)
    ready = _resolve(selected, revised_sha, inputs)
    assert _resolve(selected, revised_sha, inputs) == ready
    assert ready["status"] == "INPUT_READY" and ready["scope"] == "LOCAL_DRY_RUN_FIXTURE_ONLY"
    assert ready["provider_submission"] == "NOT_ATTEMPTED" and ready["native_capability"] == "UNVERIFIED"
    assert ready["rights_status"] == "UNKNOWN" and ready["a04_invoked"] is False
    for shot, resolved in zip(revised["shot_program"], ready["resolved_shots"], strict=True):
        decision = resolved["decision"]
        exact = sha256_bytes(shot["prompt"].encode("utf-8"))
        assert decision["authored_prompt_sha256"] == decision["resolved_prompt_sha256"] == exact
        assert decision["submitted_prompt_sha256"] is None
        assert resolved["generation_request"]["source_sha256"] == sha256_bytes(canonical_bytes(decision))
        assert resolved["generation_request"]["prompt_sha256"] == exact
        assert resolved["generation_request_sha256"] == sha256_bytes(canonical_bytes(resolved["generation_request"]))
    assert incumbent.inspect_a04_direct_readiness(owner, key) == before
    assert all(p.read_bytes() == raw for p, raw in original.items())


def _asset(scene, role, name, source=None):
    return {"asset_id": name, "role": role, "origin": "EXISTING_ASSET", "source_ref": source,
            "rights_status": "UNKNOWN", "depends_on": [], "scene_refs": [scene], "image_prompt": None,
            "visible_anchors": ["Material and shape"], "qa": ["Exact reference geometry"]}


@pytest.mark.parametrize("mode,roles", [("INGREDIENTS", ["product"]), ("FIRST_FRAME", ["first_frame"]),
                                         ("FIRST_LAST_FRAMES", ["first_frame", "last_frame"])])
def test_mode_bindings_and_exact_local_input_files(selected, tmp_path, mode, roles):
    data = candidate(selected[-1])
    shot = data["shot_program"][0]
    scene = shot["source_scene_id"]
    data["reference_plan"] = [_asset(scene, role, "asset-" + role) for role in roles]
    shot["mode"] = mode
    shot["reference_bindings"] = [{"asset_id": a["asset_id"], "role": a["role"]} for a in data["reference_plan"]]
    sha, plan = _commit(tmp_path, selected, data)
    _, _, _, task, _, _ = selected
    rows = []
    for i, a in enumerate(plan["reference_plan"]):
        p = tmp_path / ("ref-" + str(i) + ".png")
        image = png(pixel=bytes([22+i, 60, 42]))
        p.write_bytes(image)
        h = sha256_bytes(image)
        assertion = _write(tmp_path / ("rights-" + str(i) + ".json"), {
            "schema_version": "FlowDryRunAssetAuthorization.v1", "scope": "SYNTHETIC_OR_OWNER_SUPPLIED_FIXTURE_ONLY",
            "plan_sha256": sha, "authorization_ref": task["authorization_ref"],
            "asset_id": a["asset_id"], "asset_sha256": h, "source_ref": a["source_ref"]})
        rows.append({"asset_id": a["asset_id"], "path": str(p), "sha256": h,
                     "mime_type": "image/png", "rights_evidence": assertion})
    with pytest.raises(ValueError, match="REQUIRED_INPUT_ASSET_MISSING"):
        _resolve(selected, sha, _inputs(tmp_path, selected, sha, mode=mode, max_refs=len(roles), rows=[]))
    ready = _resolve(selected, sha, _inputs(tmp_path, selected, sha, mode=mode, max_refs=len(roles), rows=rows))
    got = ready["resolved_shots"][0]["decision"]["reference_bindings"]
    assert [a["role"] for a in got] == roles
    assert [a["sha256"] for a in got] == [a["sha256"] for a in rows]
    with pytest.raises(ValueError, match="SETTINGS_UNSUPPORTED"):
        _resolve(selected, sha, _inputs(tmp_path, selected, sha, mode=mode, max_refs=0, rows=rows))
    inputs = _inputs(tmp_path, selected, sha, mode=mode, max_refs=len(roles), rows=rows)
    from pathlib import Path
    Path(rows[0]["path"]).write_bytes(png())
    with pytest.raises(ValueError, match="DIGEST_MISMATCH"):
        _resolve(selected, sha, inputs)


@pytest.mark.parametrize("mutation", [
    lambda d: d.update(media_status="GENERATED"),
    lambda d: d["shot_program"][0].update(timeline_in_ms=1),
    lambda d: d["shot_program"][1].update(timeline_in_ms=4499),
    lambda d: d["shot_program"][0].update(source_scene_id="fake"),
    lambda d: d["shot_program"][0].update(trim_out_ms=8001),
    lambda d: d["shot_program"][0].update(generate_duration_ms=True),
    lambda d: d["shot_program"][0].update(mode="FIRST_FRAME"),
    lambda d: d["shot_program"][0].update(prompt="Use {{asset_id}}"),
    lambda d: d["shot_program"][0].update(aspect="1:1"),
    lambda d: d["shot_program"][1].update(shot_id=d["shot_program"][0]["shot_id"]),
    lambda d: d["shot_program"][1].update(script_refs=[]),
    lambda d: d["recipe_provenance"].update(capability_status="UI_OBSERVED"),
])
def test_invalid_candidate_negative_controls(selected, tmp_path, mutation):
    data = candidate(selected[-1])
    mutation(data)
    with pytest.raises(ValueError):
        _commit(tmp_path, selected, data)
    assert not (selected[2].root / PLAN_KIND).exists()


def test_declared_graph_cycle_wrong_role_and_unsupported_source(selected, tmp_path):
    for bad in ("cycle", "role", "source", "scene", "unused"):
        data = candidate(selected[-1])
        shot = data["shot_program"][0]
        aid = _asset(shot["source_scene_id"], "product", "a")
        data["reference_plan"] = [aid]
        shot.update(mode="INGREDIENTS", reference_bindings=[{"asset_id": "a", "role": "product"}])
        if bad == "cycle":
            aid.update(origin="GENERATE_IMAGE", image_prompt="A plain object", depends_on=["a"])
        if bad == "role":
            shot["reference_bindings"][0]["role"] = "prop"
        if bad == "source":
            aid["source_ref"] = "invented"
        if bad == "scene":
            aid["scene_refs"] = [data["shot_program"][1]["source_scene_id"]]
        if bad == "unused":
            shot.update(mode="TEXT_TO_VIDEO", reference_bindings=[])
        with pytest.raises(ValueError):
            _commit(tmp_path, selected, data)


def test_stale_parent_tampered_plan_and_fixture_not_native(selected, tmp_path):
    owner, key, store, _, _, spec = selected
    data = candidate(spec)
    authored = _write(tmp_path / "candidate.json", data)
    with pytest.raises(ValueError, match="EXPECTED_PARENT_MISMATCH"):
        commit_a03_flow_plan(owner, key, candidate_path=authored["path"],
                             candidate_sha256=authored["sha256"], expected_parent_package_sha256="0"*64)
    sha, plan = _commit(tmp_path, selected, data)
    with pytest.raises(ValueError, match="NATIVE_CAPABILITY_NOT_VERIFIED"):
        _resolve(selected, sha, _inputs(tmp_path, selected, sha, edits={"surface": "GOOGLE_FLOW_WEB"}))
    with pytest.raises(ValueError, match="EFFECTIVE_AUDIO_MISMATCH"):
        _resolve(selected, sha, _inputs(tmp_path, selected, sha, edits={"effective_audio": "AUDIO_ENABLED"}))
    forged = deepcopy(plan)
    forged["journey_id"] = "different-journey"
    forged_sha = sha256_bytes(canonical_bytes(forged))
    store._save(PLAN_KIND, forged_sha, forged)
    with pytest.raises(ValueError, match="PARENT_MISMATCH"):
        read_a03_flow_plan(owner, key, plan_sha256=forged_sha)
    store._path(PLAN_KIND, sha).write_bytes(canonical_bytes(plan) + b" ")
    with pytest.raises(ValueError, match="DIGEST_MISMATCH"):
        read_a03_flow_plan(owner, key, plan_sha256=sha)

def test_native_dialogue_exact_script_no_punctuation_gate(selected, tmp_path):
    data = candidate(selected[-1])
    shot = data["shot_program"][1]
    script = [r for r in selected[-1]["script"] if r["segment_id"] in shot["script_refs"]]
    data["shot_program"][0]["audio_intent"] = "AMBIENCE"
    shot["audio_intent"] = "NATIVE_DIALOGUE"
    with pytest.raises(ValueError, match="NATIVE_DIALOGUE_SCRIPT_CHANGED"):
        _commit(tmp_path, selected, data)
    shot["prompt"] = "Speak naturally: " + script[0]["spoken_text"]
    sha, _ = _commit(tmp_path, selected, data)
    ready = _resolve(selected, sha, _inputs(tmp_path, selected, sha, edits={"effective_audio": "AUDIO_ENABLED"}))
    assert ready["resolved_shots"][1]["decision"]["script_segments"] == script


def test_unselected_parent_cannot_mint_companion(direct, tmp_path):
    owner, key, store, _, _ = direct
    task = incumbent.register_a03_direct_task(owner, key)
    body = _body(task)
    spec = body["r3"]["production_spec"]
    body.update(outcome="STOP", r2={"reason": "No selected concept"}, r3=None)
    accepted = incumbent.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    assert accepted.status == "STOP"
    data = _write(tmp_path / "flow-candidate.json", candidate(spec))
    with pytest.raises(ValueError, match="SELECTED_PARENT_REQUIRED"):
        commit_a03_flow_plan(owner, key, candidate_path=data["path"], candidate_sha256=data["sha256"],
                             expected_parent_package_sha256="0"*64)
    assert not (store.root / PLAN_KIND).exists()


def test_generated_keyframe_dependency_and_fixture_rights_do_not_grant_native(selected,tmp_path):
    data = candidate(selected[-1])
    shot = data["shot_program"][0]
    scene = shot["source_scene_id"]
    source = _asset(scene, "prop", "master")
    frame = _asset(scene, "first_frame", "keyframe")
    frame.update(origin="GENERATE_IMAGE", depends_on=["master"],
                 image_prompt="Frame the exact same prop; soft side lighting.")
    data["reference_plan"] = [source, frame]
    shot.update(mode="FIRST_FRAME", reference_bindings=[{"asset_id": "keyframe", "role": "first_frame"}])
    sha, plan = _commit(tmp_path, selected, data)
    assert plan["status"] == "PLAN_READY" and all(x["rights_status"] == "UNKNOWN" for x in plan["reference_plan"])
    _, _, _, task, _, _ = selected
    rows = []
    for idx, asset in enumerate(data["reference_plan"]):
        p = tmp_path / (asset["asset_id"] + ".png")
        image = png(pixel=bytes([1,2,idx]))
        p.write_bytes(image)
        h = sha256_bytes(image)
        evidence = {"schema_version": "FlowDryRunAssetAuthorization.v1", "scope": "SYNTHETIC_OR_OWNER_SUPPLIED_FIXTURE_ONLY",
                    "plan_sha256": sha, "authorization_ref": task["authorization_ref"], "asset_id": asset["asset_id"],
                    "asset_sha256": h, "source_ref": asset["source_ref"]}
        rights = _write(tmp_path / (asset["asset_id"] + "-rights.json"), evidence)
        rows.append({"asset_id": asset["asset_id"], "path": str(p), "sha256": h, "mime_type": "image/png",
                     "rights_evidence": rights})
    with pytest.raises(ValueError, match="REQUIRED_INPUT_ASSET_MISSING"):
        _resolve(selected, sha, _inputs(tmp_path, selected, sha, mode="FIRST_FRAME", max_refs=1, rows=rows[1:]))
    ready = _resolve(selected, sha, _inputs(tmp_path, selected, sha, mode="FIRST_FRAME", max_refs=1, rows=rows))
    assert ready["rights_status"] == "UNKNOWN"
    evidence["scope"] = "REAL_PROVIDER_UPLOAD"
    rows[-1]["rights_evidence"] = _write(tmp_path / "keyframe-rights.json", evidence)
    with pytest.raises(ValueError, match="ASSET_LOCAL_AUTHORIZATION_MISMATCH"):
        _resolve(selected, sha, _inputs(tmp_path, selected, sha, mode="FIRST_FRAME", max_refs=1, rows=rows))

def test_original_script_order_same_scene_not_set_equality(direct, tmp_path):
    owner, key, store, _, _ = direct
    task = incumbent.register_a03_direct_task(owner, key)
    body = _body(task)
    spec = body["r3"]["production_spec"]
    spec["script"][-1]["spoken_text"] = "First words."
    spec["script"].append({**spec["script"][-1], "segment_id": "second", "spoken_text": "Second words."})
    accepted = incumbent.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    assert accepted.status == "R2_R3_DIRECT_OUTPUT_VERIFIED"
    selected = owner, key, store, task, accepted, spec
    data = candidate(spec)
    shot = data["shot_program"][1]
    assert shot["script_refs"] == ["seg2", "second"]
    shot["script_refs"] = ["second", "seg2"]
    with pytest.raises(ValueError, match="SCRIPT_SEQUENCE_MISMATCH"):
        _commit(tmp_path, selected, data)
    shot["script_refs"] = ["seg2", "second"]
    _commit(tmp_path, selected, data)
    shot.update(audio_intent="NATIVE_DIALOGUE", prompt="Second words. First words.")
    with pytest.raises(ValueError, match="SCRIPT_CHANGED_OR_REORDERED"):
        _commit(tmp_path, selected, data)
    data["shot_program"][0]["audio_intent"] = "AMBIENCE"
    shot["prompt"] = "First words. A pause, then Second words."
    sha, _ = _commit(tmp_path, selected, data)
    ready = _resolve(selected, sha, _inputs(tmp_path, selected, sha, edits={"effective_audio": "AUDIO_ENABLED"}))
    assert [s["spoken_text"] for s in ready["resolved_shots"][1]["decision"]["script_segments"]] == [
        "First words.", "Second words."]


def test_source_clip_never_ready_as_image_dependency(selected, tmp_path):
    data = candidate(selected[-1])
    shot = data["shot_program"][0]
    scene = shot["source_scene_id"]
    source = _asset(scene, "source_clip", "clip")
    frame = _asset(scene, "first_frame", "frame")
    source.update(origin="GENERATE_IMAGE", image_prompt="Not actually a clip")
    frame.update(origin="GENERATE_IMAGE", image_prompt="Keyframe", depends_on=["clip"])
    data["reference_plan"] = [source, frame]
    shot.update(mode="FIRST_FRAME", reference_bindings=[{"asset_id":"frame","role":"first_frame"}])
    with pytest.raises(ValueError, match="SOURCE_CLIP_MUST_EXIST"):
        _commit(tmp_path, selected, data)
    source.update(origin="EXISTING_ASSET", image_prompt=None)
    with pytest.raises(ValueError, match="SOURCE_CLIP_ONLY_FOR_FRAME_EXTRACTION"):
        _commit(tmp_path, selected, data)
    frame.update(origin="EXTRACT_FRAME", image_prompt=None)
    sha, _ = _commit(tmp_path, selected, data)
    with pytest.raises(ValueError, match="FRAME_EXTRACTION_LINEAGE_NOT_VERIFIED"):
        _resolve(selected, sha, _inputs(tmp_path, selected, sha, mode="FIRST_FRAME", max_refs=1))

def test_immutable_a04_request_readback_is_not_provider_submission(selected,tmp_path,monkeypatch):
    from ai_commerce.production_orchestration.a03_flow import (
        FLOW_INPUT_READBACK_KIND, commit_a04_flow_dry_run, read_a04_flow_dry_run,
    )
    from ai_commerce.media.generation import GenerationJobRequest
    from ai_commerce.media.fake_generation import FakeAsyncMediaProvider
    from ai_commerce.media.base import MediaValidationError
    from ai_commerce.operations.generation import GenerationJobRunner
    owner,key,store,_,_,spec = selected
    sha,_ = _commit(tmp_path, selected, candidate(spec))
    inputs = _inputs(tmp_path, selected, sha)
    args = dict(plan_sha256=sha,input_path=inputs["path"],input_sha256=inputs["sha256"])
    expected = inspect_a04_flow_inputs(owner,key,**args)
    assert not (store.root / FLOW_INPUT_READBACK_KIND).exists()
    digest,checked = commit_a04_flow_dry_run(owner,key,**args)
    assert checked == expected
    assert checked["handoff_status"] == "LOCAL_TYPED_REQUEST_READBACK_ONLY"
    assert checked["pulse_execution"] == "NOT_ATTEMPTED"
    assert sha256_bytes(store._path(FLOW_INPUT_READBACK_KIND,digest).read_bytes()) == digest
    assert commit_a04_flow_dry_run(owner,key,**args) == (digest,checked)
    assert read_a04_flow_dry_run(owner,key,readback_sha256=digest,**args) == checked
    request = GenerationJobRequest.from_dict(checked["resolved_shots"][0]["generation_request"])
    fixture = FakeAsyncMediaProvider(tmp_path / "not-opened.png")
    class MustNotTouchRegistry:
        def __getattr__(self,name):
            pytest.fail("Rejected fixture request reached job journal")
    runner = GenerationJobRunner(MustNotTouchRegistry(), fixture)
    with pytest.raises(MediaValidationError, match="Provider/model identity"):
        runner.submit(request,job_id="flow-dryrun-not-submittable")
    assert fixture.submit_calls == 0
    forged = deepcopy(checked)
    forged["resolved_shots"][0]["generation_request"]["prompt_sha256"] = "0"*64
    wrong = sha256_bytes(canonical_bytes(forged))
    store._save(FLOW_INPUT_READBACK_KIND,wrong,forged)
    with pytest.raises(ValueError, match="INPUT_READBACK_MISMATCH"):
        read_a04_flow_dry_run(owner,key,readback_sha256=wrong,**args)
    def no_write(*args,**kwargs):
        pytest.fail("A04 readback attempted a write")
    monkeypatch.setattr(CreativeSidecarStore,"_save",no_write)
    assert read_a04_flow_dry_run(owner,key,readback_sha256=digest,**args) == checked

def test_large_valid_plan_expands_to_bounded_internal_receipt(direct, tmp_path):
    from ai_commerce.production_orchestration.a03_flow import (
        FLOW_INPUT_READBACK_KIND, _persist_flow_input_receipt,
        commit_a04_flow_dry_run, read_a04_flow_dry_run,
    )
    owner,key,store,_,_ = direct
    task = incumbent.register_a03_direct_task(owner,key)
    body = _body(task)
    spec = body["r3"]["production_spec"]
    from test_a03_upgrade_v11 import production_spec_payload
    spec = production_spec_payload(silent=True).to_dict()
    body["r3"]["production_spec"] = spec
    spec["scenes"] = [spec["scenes"][0]]
    spec["scenes"][0]["duration_seconds"] = 48
    spec["script"] = [spec["script"][0]]
    spec["transitions"] = []
    for target in spec["media_targets"]:
        target["scene_refs"] = ["s1"]
    accepted = incumbent.accept_a03_direct_result(owner,key,**_transfer(tmp_path,body))
    assert accepted.status == "R2_R3_DIRECT_OUTPUT_VERIFIED"
    selected = owner,key,store,task,accepted,spec
    data = candidate(spec)
    shot = data["shot_program"][0]
    # Synthetic size control: near the existing detached plan bound, not a
    # prompting recommendation or real media request.
    data["shot_program"] = [
        {**shot, "shot_id":f"shot-{i}", "timeline_in_ms":i*4000,
         "timeline_out_ms":(i+1)*4000, "trim_out_ms":4000,
         "prompt":"Hold "} for i in range(12)
    ]
    padding = (125000 - len(canonical_bytes(data))) // 12
    for shot in data["shot_program"]:
        shot["prompt"] += "a"*padding
    sha, plan = _commit(tmp_path,selected,data)
    assert len(canonical_bytes(plan)) <= 131072
    inputs = _inputs(tmp_path,selected,sha)
    args = dict(plan_sha256=sha,input_path=inputs["path"],input_sha256=inputs["sha256"])
    receipt = inspect_a04_flow_inputs(owner,key,**args)
    assert len(canonical_bytes(receipt)) > 131072
    digest, readback = commit_a04_flow_dry_run(owner,key,**args)
    assert readback == receipt
    assert sha256_bytes(store._path(FLOW_INPUT_READBACK_KIND,digest).read_bytes()) == digest
    assert read_a04_flow_dry_run(owner,key,readback_sha256=digest,**args) == receipt
    before = set((store.root / FLOW_INPUT_READBACK_KIND).iterdir())
    with pytest.raises(ValueError,match="ARTIFACT_TOO_LARGE"):
        _persist_flow_input_receipt(store,{"control":"x"*(4*1024*1024)})
    assert set((store.root / FLOW_INPUT_READBACK_KIND).iterdir()) == before
