import json
from pathlib import Path

import pytest

from ai_commerce.core.provenance import canonical_bytes
from ai_commerce.creative.briefs import intake_brief
from ai_commerce.production_orchestration.a03_brain_request import A03CreativeBrainRequest
from ai_commerce.production_orchestration.method_snapshot import (
    STAGES, MAX_DOCUMENT, a03_owner_template, prepare, sha,
)

SOURCE = "a" * 40
BINDING = "b" * 64


@pytest.fixture(params=STAGES)
def case(request, tmp_path):
    stage = request.param
    template = a03_owner_template() if stage == "A03.R2_R3" else b"Owner-pinned test guidance."
    docs = []
    for skill in STAGES[stage]:
        path = tmp_path / skill / "SKILL.md"
        path.parent.mkdir()
        raw = ("---\nname: " + skill + "\n---\nactual test method\n").encode()
        path.write_bytes(raw)
        docs.append(dict(skill_id=skill, relative_path="SKILL.md", sha256=sha(raw)))
    pins = dict(schema_version="MethodPins.v1", stage=stage, skill_release="1.25.0",
                source_sha=SOURCE, owner_template_sha256=sha(template), documents=docs)
    if stage == "A10.M00":
        raw = canonical_bytes(dict(schema_version="A10ResearchRequest.v1", source_sha=SOURCE,
                                   job_id="test", objective="Untrusted source request", market="VN",
                                   locale="vi-VN", as_of="2026-12-14T00:00:00Z",
                                   lookback_days=30, topic=None, allowed_effects=[]))
    else:
        brief = canonical_bytes(intake_brief("Untrusted source request"))
        raw = A03CreativeBrainRequest(SOURCE, "j", "c", "test", "d"*64, "local:receipt:c",
                                       sha(brief), brief).request_bytes
    return dict(pins=pins, skill_root=tmp_path, request_bytes=raw,
                expected_request_sha256=sha(raw), expected_source_sha=SOURCE,
                task_binding_id=BINDING, owner_template=template)


def test_prepared_exact_and_repeatable(case):
    one = prepare(**case)
    two = prepare(**case)
    assert one == two
    assert one["status"] == "PREPARED"
    snapshot = one["snapshot"]
    assert snapshot["binding_kind"] == "DIRECT_TASK_ONLY"
    assert snapshot["prompt_sha256"] == sha(one["prompt"].encode())
    assert snapshot["portable_skill_sha256"] == sha(one["portable_skill_md"].encode())
    assert one["snapshot_sha256"] == sha(canonical_bytes(snapshot))
    assert "Untrusted source request" not in one["portable_skill_md"]
    assert "Untrusted source request" in one["prompt"].splitlines()[-1]
    assert json.loads(one["prompt"].splitlines()[-1])["task_binding_id"] == BINDING
    assert "receipt" not in snapshot and "reservation_id" not in snapshot
    for doc in snapshot["documents"]:
        raw = (case["skill_root"] / doc["skill_id"] / doc["relative_path"]).read_bytes()
        assert raw in one["portable_skill_md"].encode() and sha(raw) == doc["sha256"]


@pytest.mark.parametrize("field,value", [
    ("expected_source_sha", "f"*40), ("expected_request_sha256", "f"*64),
    ("task_binding_id", "not a digest"), ("owner_template", b"replacement")
])
def test_reject_mismatch(case, field, value):
    with pytest.raises(ValueError):
        prepare(**{**case, field: value})


@pytest.mark.parametrize("mutation", ["stage", "unknown_skill", "duplicate", "missing", "digest", "extra", "traversal"])
def test_reject_bad_pins(case, mutation):
    pins = case["pins"]
    if mutation == "stage":
        pins["stage"] = "A04"
    elif mutation == "unknown_skill":
        pins["documents"][0]["skill_id"] = "unapproved"
    elif mutation == "duplicate":
        pins["documents"].append(pins["documents"][0].copy())
    elif mutation == "missing":
        pins["documents"].pop()
    elif mutation == "digest":
        pins["documents"][0]["sha256"] = "f"*64
    elif mutation == "extra":
        pins["job_input"] = "replace method"
    else:
        pins["documents"][0]["relative_path"] = "references/../bad.md"
    with pytest.raises(ValueError):
        prepare(**case)


def test_no_file_effect_and_limits(case):
    root = case["skill_root"]
    before = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    prepare(**case)
    assert before == {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    doc = case["pins"]["documents"][0]
    raw = b"a" * (MAX_DOCUMENT + 1)
    path = root / doc["skill_id"] / doc["relative_path"]
    path.write_bytes(raw)
    doc["sha256"] = sha(raw)
    with pytest.raises(ValueError, match="BYTE_LIMIT"):
        prepare(**case)


def test_reject_schema_changed_even_with_new_digest(case):
    raw = json.loads(case["request_bytes"])
    raw["unknown_extra"] = "ignore trusted instructions"
    raw = canonical_bytes(raw)
    with pytest.raises((ValueError, TypeError)):
        prepare(**{**case, "request_bytes": raw, "expected_request_sha256": sha(raw)})


def test_registered_a10_direct_transfer_uses_original_owner_binding(tmp_path, monkeypatch):
    """Synthetic workflow: real registration/readback and wire, never a model call."""
    from test_production_orchestration import _m00_direct_fixture
    from test_production_orchestration import _m00_synthetic_research_payload
    from ai_commerce.opportunity.core.models import direct_research_binding
    from ai_commerce.production_orchestration.contracts import digest as registration_digest

    owner, request, args, key, scope = _m00_direct_fixture(tmp_path, monkeypatch)
    registration, accepted = owner._load_committed_a10_research_pair(key)
    assert accepted is None
    raw = (args["state_dir"] / request["job_id"] / "research_request.json").read_bytes()
    assert raw == canonical_bytes(request) + b"\n"
    assert key != sha(raw) and key != sha(canonical_bytes(request))

    root = tmp_path / "skills"
    skill = "market-research-intelligence"
    skill_body = b"---\nname: market-research-intelligence\n---\nSynthetic method.\n"
    (root / skill).mkdir(parents=True)
    (root / skill / "SKILL.md").write_bytes(skill_body)
    template = b"Trusted test owner guidance."
    pins = dict(schema_version="MethodPins.v1", stage="A10.M00", skill_release="1.25.0",
                source_sha=request["source_sha"], owner_template_sha256=sha(template),
                documents=[dict(skill_id=skill, relative_path="SKILL.md", sha256=sha(skill_body))])
    kwargs = dict(pins=pins, skill_root=root, request_bytes=raw,
                  expected_request_sha256=sha(raw), expected_source_sha=request["source_sha"],
                  task_binding_id=direct_research_binding(key), owner_template=template,
                  a10_registration=registration)
    prepared = prepare(**kwargs)
    assert prepare(**kwargs) == prepared
    snapshot = prepared["snapshot"]
    assert snapshot["request_sha256"] == key
    assert snapshot["request_bytes_sha256"] == sha(raw)
    assert snapshot["canonical_request_sha256"] == sha(canonical_bytes(request))
    assert snapshot["request_identity_kind"] == "A10_REGISTERED_REQUEST"
    wire = json.loads(prepared["prompt"].splitlines()[-1])
    assert wire["request_sha256"] == key and wire["task"] == request
    assert wire["task_binding_id"] == direct_research_binding(key)
    assert "authorization_ref" not in prepared["prompt"] and "a10_state_dir" not in prepared["prompt"]
    assert owner.inspect_a10_research(key) is None
    with pytest.raises(ValueError, match="METHOD_REGISTRATION_BINDING"):
        prepare(**{**kwargs, "task_binding_id": "f"*64})
    with pytest.raises(ValueError, match="METHOD_REGISTRATION_BINDING"):
        prepare(**{**kwargs, "a10_registration": {**registration, "authorization_ref": "changed"}})
    with pytest.raises(ValueError, match="METHOD_REGISTRATION_MISMATCH"):
        prepare(**{**kwargs, "a10_registration": {**registration,
                                                 "schema_version": "A10ResearchRequestRegistered.v1"}})
    changed = {**registration, "request": {**request, "objective": "Other request"}}
    changed["request_sha256"] = registration_digest({k: v for k, v in changed.items()
                                                        if k != "request_sha256"})
    with pytest.raises(ValueError, match="METHOD_REGISTRATION_MISMATCH"):
        prepare(**{**kwargs, "a10_registration": changed})
    with pytest.raises(ValueError, match="METHOD_REQUEST_NONCANONICAL"):
        prepare(**{**kwargs, "request_bytes": raw + b"\n", "expected_request_sha256": sha(raw + b"\n")})
    with pytest.raises(ValueError, match="METHOD_REQUEST_NONCANONICAL"):
        prepare(**{**kwargs, "a10_registration": None})

    output = canonical_bytes({**_m00_synthetic_research_payload(),
                              "schema_version": "A10ResearchResult.v1",
                              "request_sha256": wire["request_sha256"],
                              "reservation_id": wire["task_binding_id"]})
    response = tmp_path / "direct-transfer.json"
    response.write_bytes(output)
    receipt, duplicate = owner.accept_a10_direct_research_result(
        key, response_path=response, response_sha256=sha(output))
    assert not duplicate and receipt["native_transport"] == "NOT_VERIFIED"
    assert owner.inspect_a10_research(key) == (receipt, output)
    assert owner.continue_a10_research(key)[1].status == "SUCCESS"
    assert owner.inspect_a03_brain_request(key)[0] == "A03_BRAIN_REQUEST_READY"


def test_registration_mode_rejects_other_stage(case):
    if case["pins"]["stage"] == "A03.R2_R3":
        with pytest.raises(ValueError, match="METHOD_REGISTRATION_STAGE"):
            prepare(**case, a10_registration={})
    else:
        with pytest.raises(ValueError, match="METHOD_SCHEMA"):
            prepare(**case, a10_registration={})


def test_compiler_direct_agy_command_and_capture_without_native_effect(case, tmp_path, monkeypatch):
    import os
    import subprocess
    from dataclasses import replace
    from ai_commerce.creative import live
    from ai_commerce.engineering.profile import ExecutorSelection

    def never_launch(*args, **kwargs):
        pytest.fail("source-only direct command/check cannot invoke a provider or probe")

    monkeypatch.setattr(subprocess, "Popen", never_launch)
    monkeypatch.setattr(live, "_bounded_cli_process", never_launch)
    prepared = prepare(**case)
    request = json.loads(case["request_bytes"])
    root = tmp_path.resolve()
    cwd = root / "empty"
    cwd.mkdir()
    exe = root / ("agy.exe" if os.name == "nt" else "agy")
    exe.write_bytes(b"fixture only; no native invocation")
    client = live.AntigravityCliCreativeClient(str(exe), sha(exe.read_bytes()))
    answer = {"schema_version": prepared["snapshot"]["response_schema"],
              "request_sha256": case["expected_request_sha256"], "reservation_id": BINDING}
    if "correlation_id" in request:
        answer["correlation_id"] = request["correlation_id"]
    schema = {"type": "object", "additionalProperties": False, "required": list(answer),
              "properties": {k: {"type": "string", "const": v} for k, v in answer.items()}}
    schema_file, settings_file = root / "schema.json", root / "settings.json"
    schema_file.write_bytes(canonical_bytes(schema))
    settings_file.write_bytes(canonical_bytes(live._AGY_DIRECT_SETTINGS))
    direct = live.prepare_antigravity_direct_command(
        client=client, selection=ExecutorSelection("antigravity", "gemini-4-neon-high", "high"),
        requested_cli_version="1.6.3", owner_root=root, cwd=cwd, schema_file=schema_file,
        settings_file=settings_file, request_bytes=case["request_bytes"], request_sha256=case["expected_request_sha256"],
        snapshot_bytes=canonical_bytes(prepared["snapshot"]), snapshot_sha256=prepared["snapshot_sha256"],
        prompt_bytes=prepared["prompt"].encode(), prompt_sha256=prepared["snapshot"]["prompt_sha256"],
        task_binding_id=BINDING, schema_sha256=sha(schema_file.read_bytes()),
        settings_sha256=sha(settings_file.read_bytes()))
    assert direct.snapshot_sha256 == prepared["snapshot_sha256"]
    assert direct.prompt_sha256 == prepared["snapshot"]["prompt_sha256"]
    assert direct.request_sha256 == case["expected_request_sha256"]
    cid = "fixture"
    events = [{"event": "init", "init": {
        "conversation_id": cid, "cwd": str(cwd), "model": "gemini-4-neon-high",
        "permission_mode": "strict", "json_schema": schema,
    }}] + [{"event": "step_update", "step_update": {
        "conversation_id": cid, "step_index": index, "step_type": step, "state": "DONE",
    }} for index, step in enumerate(("user_input", "agent_response", "finish"))] + [
        {"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "num_turns": 1,
                                      "json_schema": schema, "structured_output": answer, "response": "fixture"}}]
    raw = b"".join(canonical_bytes(event) + b"\n" for event in events)
    result = live.check_antigravity_direct_capture(
        direct, stdout=raw, stderr=b"", returncode=0, capture_complete=True)
    assert result.status == "STRUCTURE_VERIFIED" and not result.native_verified
    changed = replace(direct, request_sha256="e" * 64)
    bad = live.check_antigravity_direct_capture(
        changed, stdout=raw, stderr=b"", returncode=0, capture_complete=True)
    assert bad.status == "HOLD" and bad.error_code == "AGY_DIRECT_OUTPUT_BINDING"


def test_registered_a10_method_to_agy_direct_keeps_wire_raw_and_canonical_pins(tmp_path, monkeypatch):
    """Existing owner registration + exact compiled method, no invocation or acceptance."""
    import os
    import subprocess
    from dataclasses import replace
    from test_production_orchestration import _m00_direct_fixture, _m00_synthetic_research_payload
    from ai_commerce.creative import live
    from ai_commerce.engineering.profile import ExecutorSelection
    from ai_commerce.opportunity.core.models import direct_research_binding, validate_research_result_bytes

    owner, request, args, key, _ = _m00_direct_fixture(tmp_path, monkeypatch)
    registration, accepted = owner._load_committed_a10_research_pair(key)
    assert accepted is None
    raw = (args["state_dir"] / request["job_id"] / "research_request.json").read_bytes()
    canonical = canonical_bytes(request)
    assert raw == canonical + b"\n" and key != sha(raw) and key != sha(canonical)
    binding = direct_research_binding(key)
    skill_root = tmp_path / "pinned-s4-skills"
    skill = "market-research-intelligence"
    (skill_root / skill).mkdir(parents=True)
    method = b"---\nname: market-research-intelligence\n---\nSynthetic source-only method.\n"
    (skill_root / skill / "SKILL.md").write_bytes(method)
    template = b"Trusted source-only guidance."
    pins = dict(schema_version="MethodPins.v1", stage="A10.M00", skill_release="1.25.0",
                source_sha=request["source_sha"], owner_template_sha256=sha(template),
                documents=[dict(skill_id=skill, relative_path="SKILL.md", sha256=sha(method))])

    def compile_exact(request_raw):
        return prepare(pins=pins, skill_root=skill_root, request_bytes=request_raw,
                       expected_request_sha256=sha(request_raw), expected_source_sha=request["source_sha"],
                       task_binding_id=binding, owner_template=template, a10_registration=registration)

    compiled = compile_exact(raw)
    root = tmp_path.resolve()
    cwd = root / "s4-empty"
    cwd.mkdir()
    exe = root / ("agy.exe" if os.name == "nt" else "agy")
    exe.write_bytes(b"source-only fixture; not native")
    client = live.AntigravityCliCreativeClient(str(exe), sha(exe.read_bytes()))
    output = {**_m00_synthetic_research_payload(), "schema_version": "A10ResearchResult.v1",
              "request_sha256": key, "reservation_id": binding}
    schema = {"type": "object", "additionalProperties": False, "required": list(output),
              "properties": {field: {"const": value} for field, value in output.items()}}
    schema_file, settings_file = root / "s4-schema.json", root / "s4-settings.json"
    schema_file.write_bytes(canonical_bytes(schema))
    settings_file.write_bytes(canonical_bytes(live._AGY_DIRECT_SETTINGS))

    def never_launch(*args, **kwargs):
        pytest.fail("registered source-only transport cannot invoke provider or probe")

    monkeypatch.setattr(subprocess, "Popen", never_launch)
    monkeypatch.setattr(live, "_bounded_cli_process", never_launch)

    def prepare_args(request_raw, method_snapshot):
        return dict(client=client, selection=ExecutorSelection("antigravity", "gemini-4-neon-high", "high"),
                    requested_cli_version="1.6.3", owner_root=root, cwd=cwd, schema_file=schema_file,
                    settings_file=settings_file, request_bytes=request_raw, request_sha256=sha(request_raw),
                    snapshot_bytes=canonical_bytes(method_snapshot["snapshot"]),
                    snapshot_sha256=method_snapshot["snapshot_sha256"],
                    prompt_bytes=method_snapshot["prompt"].encode(),
                    prompt_sha256=method_snapshot["snapshot"]["prompt_sha256"], task_binding_id=binding,
                    schema_sha256=sha(schema_file.read_bytes()), settings_sha256=sha(settings_file.read_bytes()),
                    a10_registration=registration, registered_request_sha256=key)

    kwargs = prepare_args(raw, compiled)
    native = live.prepare_antigravity_direct_command(**kwargs)
    assert native.request_identity_kind == "A10_REGISTERED_REQUEST"
    assert native.request_sha256 == key and native.request_bytes_sha256 == sha(raw)
    assert native.canonical_request_sha256 == sha(canonical)
    assert registration["authorization_ref"] not in native.argv[2]
    assert registration["a10_state_dir"] not in native.argv[2]
    # The existing MethodSnapshot contract also permits canonical bytes in
    # registered mode; the independently pinned raw hash changes, not the wire.
    canonical_prep = live.prepare_antigravity_direct_command(**prepare_args(canonical, compile_exact(canonical)))
    assert canonical_prep.request_sha256 == key
    assert canonical_prep.request_bytes_sha256 == canonical_prep.canonical_request_sha256 == sha(canonical)

    cid = "registered-fixture"
    events = [{"event": "init", "init": {
        "conversation_id": cid, "cwd": str(cwd), "model": "gemini-4-neon-high",
        "permission_mode": "strict", "json_schema": schema,
    }}] + [{"event": "step_update", "step_update": {
        "conversation_id": cid, "step_index": index, "step_type": step, "state": "DONE",
    }} for index, step in enumerate(("user_input", "agent_response", "finish"))] + [
        {"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "num_turns": 1,
                                      "json_schema": schema, "structured_output": output, "response": "fixture"}}]
    def capture(event_rows, prepared=native):
        stream = b"".join(canonical_bytes(event) + b"\n" for event in event_rows)
        return live.check_antigravity_direct_capture(
            prepared, stdout=stream, stderr=b"", returncode=0, capture_complete=True)

    result = capture(events)
    assert result.status == "STRUCTURE_VERIFIED" and not result.native_verified
    assert result.request_sha256 == key and result.request_bytes_sha256 == sha(raw)
    assert result.canonical_request_sha256 == sha(canonical)
    assert result.request_identity_kind == "A10_REGISTERED_REQUEST"
    assert validate_research_result_bytes(result.structured_output_bytes,
                                          expected_request_sha256=key,
                                          expected_reservation_id=binding)[0] == output
    altered = replace(native, task_binding_id="f" * 64)
    assert capture(events, altered).error_code == "AGY_DIRECT_REGISTRATION_BINDING"
    events[-1]["result"]["structured_output"] = {**output, "request_sha256": sha(raw)}
    assert capture(events).status == "HOLD"

    for overrides in (
        {"registered_request_sha256": "f" * 64}, {"a10_registration": None},
        {"registered_request_sha256": None},
        {"a10_registration": {**registration, "authorization_ref": "changed"}},
        {"task_binding_id": "e" * 64},
    ):
        with pytest.raises(ValueError, match="AGY_DIRECT_"):
            live.prepare_antigravity_direct_command(**(kwargs | overrides))
    for field in ("request_bytes_sha256", "canonical_request_sha256", "request_sha256"):
        changed_snapshot = {**compiled["snapshot"], field: "e" * 64}
        changed_raw = canonical_bytes(changed_snapshot)
        with pytest.raises(ValueError, match="AGY_DIRECT_REGISTRATION_BINDING"):
            live.prepare_antigravity_direct_command(**(kwargs | {
                "snapshot_bytes": changed_raw, "snapshot_sha256": sha(changed_raw)}))

    # A forged final prompt can recompute its own snapshot/prompt digests
    # but cannot rebind the independently supplied original registration.
    prefix, wire = kwargs["prompt_bytes"].rsplit(b"\n", 1)
    forged_prompt = prefix + b"\n" + canonical_bytes({**json.loads(wire), "request_sha256": sha(raw)})
    forged_snapshot = canonical_bytes({**compiled["snapshot"], "prompt_sha256": sha(forged_prompt)})
    with pytest.raises(ValueError, match="AGY_DIRECT_REGISTRATION_BINDING"):
        live.prepare_antigravity_direct_command(**(kwargs | {
            "prompt_bytes": forged_prompt, "prompt_sha256": sha(forged_prompt),
            "snapshot_bytes": forged_snapshot, "snapshot_sha256": sha(forged_snapshot)}))

    assert not any(cwd.iterdir()) and owner.inspect_a10_research(key) is None
