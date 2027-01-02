from dataclasses import replace
from types import SimpleNamespace

import pytest

from ai_commerce.creative._validation import CreativeValidationError
from ai_commerce.creative.brain_aggregate import direct_a03_inputs
from ai_commerce.creative.sidecars import CreativeSidecarStore
from ai_commerce.creative.store import CreativeStore
from ai_commerce.production_orchestration import a03_brain_acceptance as m
from ai_commerce.production_orchestration.contracts import OrchestrationError, bytes_digest
from ai_commerce.production_orchestration.orchestrator import ProductionPipelineOrchestrator
from ai_commerce.production_orchestration.a03_brain_request import discover_a03_brain_intakes
from ai_commerce.media.generation import (
    A04BrainAggregateHandoffReceipt, accept_a03_brain_production_package,
    inspect_a03_direct_production_package,
)
from test_production_orchestration import _m00_direct_fixture, _m00_direct_write
from ai_commerce.remote import cdp_doorbell as d
from test_a03_brain_aggregate import IDENTITY, IDS, make, wire


@pytest.fixture
def staged(monkeypatch, tmp_path):
    store = CreativeSidecarStore(CreativeStore(tmp_path))
    task = SimpleNamespace(request_sha256=IDS["request_sha256"], selection_provenance=None,
                           brief_sha256=IDENTITY["brief_sha256"], intake_receipt_sha256="f" * 64,
                           to_dict=lambda: {"correlation_id": IDS["correlation_id"],
                                            "brief_id": IDENTITY["brief_id"],
                                            "evidence_refs": list(IDENTITY["authorized_source_refs"]),
                                            "bounds": {"concept_count": 2}})
    owner = object()
    monkeypatch.setattr(m, "_store", lambda o, _: (store, task))
    expected = d.A03BrainDotReturn(**IDS)
    binding = dict(payload_sha256="e" * 64, destination_sha256="d" * 64,
                   account_id="fixture-only", document="c" * 64, user_turn_ref="user-test")

    def mint(data, *, authorize=True, room_anchor=None, observed_doc=None, recovered=False):
        raw = wire(data)
        w = d.A03BrainDotObservation(expected, raw, m.bytes_digest(raw), binding["payload_sha256"],
                                    binding["destination_sha256"], None if room_anchor else binding["account_id"], binding["document"],
                                    observed_doc or binding["document"], binding["user_turn_ref"], "assistant-test",
                                    True, binding["user_turn_ref"], recovered)
        if room_anchor:
            object.__setattr__(w, "room_anchor_sha256", room_anchor)
        if authorize:  # sandbox-only fixture emulates the process-local seal, no actual Chrome effect
            monkeypatch.setitem(d._ISSUED_A03_BRAIN_DOT_OBSERVATIONS, id(w), w)
        return w
    journal = {}
    def accept(w, **overrides):
        observed = m.capture_a03_brain_turn(owner, "fixture-a10", expected=expected, witness=w,
                                          **(binding | overrides))
        journal["observation_sha256"] = observed
        return resume(**overrides)
    def resume(**overrides):
        return m.resume_a03_brain_turn(owner, "fixture-a10", expected=expected,
                                      **(binding | journal | overrides))
    resume.inspect = lambda **overrides: m.inspect_a04_brain_readiness(owner, "fixture-a10", expected=expected,
                                                         **(binding | journal | overrides))
    def consumer_args(result, **overrides):
        return dict(creative_store_root=store.creative.root, **m._keys(task, expected),
                    intake_receipt_sha256=task.intake_receipt_sha256,
                    selection_provenance=task.selection_provenance,
                    observation_sha256=result.observation_sha256, r2_sha256=result.r2_sha256,
                    package_sha256=result.package_sha256, r3_sha256=result.r3_sha256,
                    **(binding | overrides))
    resume.consumer_args = consumer_args
    resume.record = lambda result, **overrides: m.record_a04_brain_readiness(
        owner, "fixture-a10", result, expected=expected, **(binding | journal | overrides))
    return store, mint, accept, resume


def test_unsealed_copy_or_wrong_reserved_hash_cannot_store(staged):
    store, mint, accept, _ = staged
    witness = mint(make())
    for w in (mint(make(), authorize=False), replace(witness)):
        with pytest.raises(OrchestrationError, match="RESERVED_TURN"):
            accept(w)
    with pytest.raises(OrchestrationError, match="RESERVED_TURN"):
        accept(witness, payload_sha256="0" * 64)
    assert not (store.root / "brain-turn-by-request").exists()


def test_exact_original_writes_once_recovers_and_preserves_two_lineages(staged):
    store, mint, accept, resume = staged
    witness = mint(make())
    accepted = accept(witness)
    assert accepted.status == "R2_R3_BRAIN_OUTPUT_VERIFIED"
    assert accepted == accept(witness) == resume()
    with pytest.raises(OrchestrationError, match="OBSERVATION_MISMATCH"):
        resume(account_id="different")
    with pytest.raises(OrchestrationError, match="OBSERVATION_MISMATCH"):
        resume(observation_sha256="0" * 64)
    r2 = store._read("brain-r2-results", accepted.r2_sha256)
    r3 = store._read("brain-r3-results", accepted.r3_sha256)
    spec = store._read("brain-production-packages", accepted.package_sha256)
    assert r2["observation_sha256"] == r3["observation_sha256"] == accepted.observation_sha256
    assert r3["r2_receipt_sha256"] == accepted.r2_sha256
    assert r2["model"] == r3["model"] == "UNKNOWN" and r2["token_usage"] is None
    assert r2["skills_self_report"] == ["creative-director", "creative-production-handoff"]
    assert r2["skill_invocation_proof"] == "UNVERIFIED"
    assert spec["media"] == "NOT_GENERATED" and spec["a04_readiness"] == "UNVERIFIED"
    other = make()
    other["r3"]["hypotheses"] = ["Altered"]
    with pytest.raises((FileExistsError, CreativeValidationError)):
        accept(mint(other))
    assert resume() == accepted


def test_partial_r3_write_resumes_from_original_without_reobserving(staged, monkeypatch):
    store, mint, accept, resume = staged
    save = CreativeSidecarStore._save

    def stop(self, kind, *a):
        if kind == "brain-production-packages":
            raise OSError("fixture only")
        return save(self, kind, *a)

    with monkeypatch.context() as temporary:
        temporary.setattr(CreativeSidecarStore, "_save", stop)
        with pytest.raises(OSError):
            accept(mint(make()))
    assert len(list((store.root / "brain-r2-results").glob("*.json"))) == 1
    recovered = resume()
    assert recovered.status == "R2_R3_BRAIN_OUTPUT_VERIFIED"
    assert len(list((store.root / "brain-r2-results").glob("*.json"))) == 1


def test_invalid_r3_keeps_r2_without_package(staged):
    store, mint, accept, resume = staged
    data = make()
    data["r3"]["candidate_index"] = 0
    got = accept(mint(data))
    assert got == resume() and got.status == "R3_OUTPUT_INVALID_R2_RETAINED"
    assert got.r2_sha256 is not None and got.package_sha256 is None
    assert not (store.root / "brain-production-packages").exists()


def test_a04_readiness_only_reads_verified_brain_package(staged, monkeypatch):
    store, mint, accept, resume = staged
    result = accept(mint(make()))

    def no_write(*args, **kwargs):
        raise AssertionError("W7 must not write or regenerate any sidecar")

    monkeypatch.setattr(CreativeSidecarStore, "_save", no_write)
    status, checked = resume.inspect()
    assert status == "A04_BRAIN_AGGREGATE_READINESS_VERIFIED"
    assert checked == result
    store._path("brain-production-packages", result.package_sha256).unlink()
    assert resume.inspect() == ("HOLD_A04_BRAIN_PACKAGE_UNVERIFIED", None)


def test_room_mode_exact_custody_roundtrip_and_readiness(staged):
    store, mint, accept, resume = staged
    mode = {"account_id": None, "room_anchor_sha256": "a" * 64}
    accepted = accept(mint(make(), room_anchor=mode["room_anchor_sha256"]), **mode)
    assert accepted.status == "R2_R3_BRAIN_OUTPUT_VERIFIED"
    saved = store._read("brain-turn-observations", accepted.observation_sha256)
    assert saved["schema_version"] == "A03BrainTurnObservation.v2"
    assert saved["room_anchor_sha256"] == mode["room_anchor_sha256"]
    assert "account_sha256" not in saved
    assert resume(**mode) == accepted
    assert resume.inspect(**mode) == ("A04_BRAIN_AGGREGATE_READINESS_VERIFIED", accepted)
    with pytest.raises((OrchestrationError, CreativeValidationError)):
        resume()  # An account cannot substitute for the original room.
    with pytest.raises(OrchestrationError, match="OBSERVATION_MISMATCH"):
        resume(**(mode | {"room_anchor_sha256": "b" * 64}))


@pytest.mark.parametrize("mint_args, override", [
    ({"authorize": False}, {}),
    ({"observed_doc": "b" * 64}, {}),
    ({"recovered": True}, {}),
    ({}, {"account_id": "fixture-only"}),
    ({}, {"room_anchor_sha256": "b" * 64}),
    ({}, {"room_anchor_sha256": "malformed"}),
])
def test_room_mode_rejects_nonoriginal_or_wrong_witness(staged, mint_args, override):
    store, mint, accept, _ = staged
    mode = {"account_id": None, "room_anchor_sha256": "a" * 64}
    with pytest.raises(OrchestrationError, match="RESERVED_TURN"):
        accept(mint(make(), room_anchor=mode["room_anchor_sha256"], **mint_args), **(mode | override))
    assert not (store.root / "brain-turn-by-request").exists()



def test_a03_owner_assumption_receipts_are_not_market_evidence(staged, monkeypatch):
    from ai_commerce.wakehub_runtime import runner as runtime

    store, mint, accept, resume = staged
    _, task = m._store(None, None)
    monkeypatch.setattr(task, "selection_provenance", "OWNER_ASSUMPTION")
    old_task = task.to_dict()
    monkeypatch.setattr(task, "to_dict", lambda: old_task | {"evidence_refs": []})
    response = make()
    for candidate in response["r2"]["explore"]:
        candidate["source_refs"] = []
    response["r3"]["evidence_refs"] = []
    result = accept(mint(response))
    assert result.selection_provenance == "OWNER_ASSUMPTION"
    assert runtime._a03_brain_readback_result(result).code == "A03_HYPOTHESIS_R2_R3_OUTPUT_VERIFIED"
    assert result == resume()
    for name, key in (("brain-r2-results", result.r2_sha256), ("brain-r3-results", result.r3_sha256),
                      ("brain-production-packages", result.package_sha256)):
        raw = store._read(name, key)
        assert raw["selection_provenance"] == "OWNER_ASSUMPTION" and raw["factual_status"] == "UNVERIFIED"
    status, inspected = resume.inspect()
    assert status == "A04_BRAIN_AGGREGATE_READINESS_VERIFIED" and inspected == result


@pytest.mark.parametrize("assumed", [False, True])
def test_a04_brain_source_receipt_and_record_with_no_effect(staged, monkeypatch, tmp_path, assumed):
    from ai_commerce.media import generation as g
    store, mint, accept, resume = staged
    _, task = m._store(None, None)
    response = make()
    if assumed:
        original = task.to_dict()
        monkeypatch.setattr(task, "selection_provenance", "OWNER_ASSUMPTION")
        monkeypatch.setattr(task, "to_dict", lambda: original | {"evidence_refs": []})
        for candidate in response["r2"]["explore"]:
            candidate["source_refs"] = []
        response["r3"]["evidence_refs"] = []
    result = accept(mint(response))
    def state():
        return {str(p.relative_to(tmp_path)): p.read_bytes() for p in tmp_path.rglob("*.json")}
    before = state()
    args = resume.consumer_args(result)
    receipt = g.accept_a03_brain_production_package(**args)
    assert receipt == g.accept_a03_brain_production_package(**args)
    assert receipt.provenance_mode == "BRAIN_WITNESSED"
    assert receipt.selection_provenance == ("OWNER_ASSUMPTION" if assumed else None)
    assert (receipt.model, receipt.effort, receipt.skill_invocation_proof) == ("UNKNOWN", "UNKNOWN", "UNVERIFIED")
    assert receipt.status == "SOURCE_HANDOFF_VERIFIED" and receipt.media_execution == "NOT_ATTEMPTED"
    assert receipt.factual_status == "UNVERIFIED" and receipt.rights_status == "UNKNOWN"
    assert receipt.semantic_approval == "NOT_ATTEMPTED" and receipt.qa_status == "UNVERIFIED"
    assert receipt.pulse_execution == "NOT_ATTEMPTED"
    assert receipt.observation_sha256 == result.observation_sha256 and receipt.package_sha256 == result.package_sha256
    assert resume.inspect() == ("A04_BRAIN_AGGREGATE_READINESS_VERIFIED", result)
    assert state() == before
    written = resume.record(result)
    assert written.a04_readiness == "A04_BRAIN_AGGREGATE_READINESS_VERIFIED"
    data = store._read("brain-a04-readiness", written.a04_readiness_sha256)
    assert data["a04_invoked"] is False and data["media_execution"] == "NOT_ATTEMPTED"
    assert data["consumer_id"] == g.A04_BRAIN_AGGREGATE_CONSUMER_ID
    assert data["a04_handoff_receipt_id"] == receipt.receipt_id
    assert resume.record(result) == written
    assert set(state()) - set(before) == {str(store._path("brain-a04-readiness", written.a04_readiness_sha256).relative_to(tmp_path))}
    target = tmp_path / "explicit-receipts"
    assert g.accept_a03_brain_production_package(**args, receipt_dir=target) == receipt
    path = g.a04_brain_handoff_receipt_path(target, receipt.receipt_id)
    assert g.load_a04_brain_handoff_receipt(path) == receipt
    assert g.accept_a03_brain_production_package(**args, receipt_dir=target) == receipt
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="A04_RECEIPT_CONFLICT"):
        g.accept_a03_brain_production_package(**args, receipt_dir=target)


@pytest.mark.parametrize("kind,key", [
    ("brain-turn-by-request", "request_sha256"), ("brain-turn-observations", "observation_sha256"),
    ("brain-r2-results", "r2_sha256"), ("brain-production-packages", "package_sha256"),
    ("brain-r3-results", "r3_sha256"),
])
def test_a04_brain_rejects_all_five_byte_tampers(staged, kind, key):
    from ai_commerce.media.generation import accept_a03_brain_production_package
    store, mint, accept, resume = staged
    result = accept(mint(make()))
    args = resume.consumer_args(result)
    path = store._path(kind, args[key])
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError):
        accept_a03_brain_production_package(**args)
    assert resume.inspect()[0] == "HOLD_A04_BRAIN_PACKAGE_UNVERIFIED"


@pytest.mark.parametrize("kind,key", [
    ("brain-turn-by-request", "request_sha256"), ("brain-turn-observations", "observation_sha256"),
    ("brain-r2-results", "r2_sha256"), ("brain-production-packages", "package_sha256"),
    ("brain-r3-results", "r3_sha256"),
])
def test_a04_brain_rejects_all_five_symlink_paths(staged, tmp_path, kind, key):
    from ai_commerce.media.generation import accept_a03_brain_production_package
    store, mint, accept, resume = staged
    result = accept(mint(make()))
    args = resume.consumer_args(result)
    path = store._path(kind, args[key])
    other = tmp_path / "same-bytes-outside-sidecars.json"
    other.write_bytes(path.read_bytes())
    path.unlink()
    try:
        path.symlink_to(other)
    except (OSError, NotImplementedError):
        pytest.skip("filesystem does not support symlinks")
    with pytest.raises(ValueError, match="UNSAFE_LINK"):
        accept_a03_brain_production_package(**args)
    assert resume.inspect()[0] == "HOLD_A04_BRAIN_PACKAGE_UNVERIFIED"


@pytest.mark.parametrize("kind,key,field,value", [
    ("brain-r2-results", "r2_sha256", "scope", "OWNER_DIRECT_IMPORT"),
    ("brain-r2-results", "r2_sha256", "scope", "AUTHENTICATED_CLI_PROBE"),
    ("brain-r2-results", "r2_sha256", "model", "fabricated-model"),
    ("brain-r2-results", "r2_sha256", "effort", "HIGH"),
    ("brain-r2-results", "r2_sha256", "skill_invocation_proof", "VERIFIED"),
    ("brain-r2-results", "r2_sha256", "intake_receipt_sha256", "1"*64),
    ("brain-r3-results", "r3_sha256", "logical_r3_sha256", "1"*64),
    ("brain-r3-results", "r3_sha256", "package_sha256", "1"*64),
    ("brain-r3-results", "r3_sha256", "r2_receipt_sha256", "1"*64),
    ("brain-production-packages", "package_sha256", "observation_sha256", "1"*64),
    ("brain-production-packages", "package_sha256", "request_sha256", "1"*64),
    ("brain-production-packages", "package_sha256", "selection_provenance", "OWNER_ASSUMPTION"),
])
def test_a04_brain_rehash_cannot_rebind_lineage(staged, kind, key, field, value):
    from ai_commerce.media.generation import accept_a03_brain_production_package
    store, mint, accept, resume = staged
    result = accept(mint(make()))
    args = resume.consumer_args(result)
    changed = store._read(kind, args[key]) | {field: value}
    args[key] = m._write_read(store, kind, changed)
    with pytest.raises(ValueError):
        accept_a03_brain_production_package(**args)


@pytest.mark.parametrize("claim", [
    lambda p: p.update(media="GENERATED"),
    lambda p: p.update(media_qa="PASS"),
    lambda p: p["spec"]["media_targets"][0].update(generation_status="GENERATED"),
    lambda p: p["spec"]["qa_expectations"][0].update(verification_status="PASS"),
    lambda p: p["spec"].update(attributions=[{"rights_status": "GRANTED"}]),
])
def test_a04_brain_rejects_premature_claim_even_when_rehashed(staged, claim):
    from ai_commerce.media.generation import accept_a03_brain_production_package
    store, mint, accept, resume = staged
    result = accept(mint(make()))
    args = resume.consumer_args(result)
    package = store._read("brain-production-packages", result.package_sha256)
    claim(package)
    args["package_sha256"] = m._write_read(store, "brain-production-packages", package)
    with pytest.raises(ValueError, match="A04_PREMATURE_CLAIM_REJECTED"):
        accept_a03_brain_production_package(**args)


@pytest.mark.parametrize("outcome", ["STOP", "REFUSED", "R3_OUTPUT_INVALID_R2_RETAINED"])
def test_a04_brain_terminal_or_partial_is_hold(staged, outcome):
    store, mint, accept, resume = staged
    data = make()
    if outcome == "R3_OUTPUT_INVALID_R2_RETAINED":
        data["r3"]["candidate_index"] = 0
    else:
        data.update(outcome=outcome, r2={"reason": "No support"}, r3=None)
    result = accept(mint(data))
    assert result.status == outcome
    assert resume.inspect() == ("HOLD_A04_BRAIN_PACKAGE_UNVERIFIED", result)
    with pytest.raises(OrchestrationError):
        resume.record(result)
    assert not (store.root / "brain-a04-readiness").exists()


def test_a04_brain_direct_import_and_assumption_refs_cannot_supply_authority(staged):
    from ai_commerce.media.generation import accept_a03_brain_production_package
    _, mint, accept, resume = staged
    result = accept(mint(make()))
    args = resume.consumer_args(result)
    for provenance in ("OWNER_DIRECT_IMPORT", "OWNER_ASSUMPTION"):
        with pytest.raises(ValueError):
            accept_a03_brain_production_package(**(args | {"selection_provenance": provenance}))


def test_a04_brain_rehashed_observation_cannot_reuse_original_r2(staged):
    from ai_commerce.media.generation import accept_a03_brain_production_package
    store, mint, accept, resume = staged
    result = accept(mint(make()))
    args = resume.consumer_args(result)
    obs = store._read("brain-turn-observations", result.observation_sha256)
    obs["raw_response_utf8"] += " "
    obs["response_sha256"] = m.bytes_digest(obs["raw_response_utf8"].encode("utf-8"))
    args["observation_sha256"] = m._write_read(store, "brain-turn-observations", obs)
    # Deliberately emulate a corrupt/forged reference in isolated fixture,
    # not an authorized replacement of the actual immutable row.
    store._path("brain-turn-by-request", args["request_sha256"]).write_bytes(m.canonical_bytes({
        "reservation_id": args["reservation_id"], "observation_sha256": args["observation_sha256"],
    }))
    with pytest.raises(ValueError, match="A04_BRAIN_R2_LINEAGE_MISMATCH"):
        accept_a03_brain_production_package(**args)


@pytest.mark.parametrize("malformed", [None, 17, False, [], {}])
def test_a04_brain_nonstring_observation_holds_without_writes(staged, tmp_path, malformed):
    store, mint, accept, resume = staged
    result = accept(mint(make()))
    args = resume.consumer_args(result)
    obs = store._read("brain-turn-observations", result.observation_sha256)
    obs["raw_response_utf8"] = malformed
    forged = m._write_read(store, "brain-turn-observations", obs)
    store._path("brain-turn-by-request", args["request_sha256"]).write_bytes(m.canonical_bytes({
        "reservation_id": args["reservation_id"], "observation_sha256": forged,
    }))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.json")}
    assert resume.inspect(observation_sha256=forged) == ("HOLD_A04_BRAIN_PACKAGE_UNVERIFIED", None)
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.json")} == before


# One Brain S3 direct transfer fixtures under the incumbent registered owner.
@pytest.fixture
def direct(tmp_path, monkeypatch):
    owner, req, args, key, scope = _m00_direct_fixture(tmp_path, monkeypatch)
    path, sha, _ = _m00_direct_write(tmp_path, key)
    owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha)
    result, dispatch = owner.continue_a10_research(key)
    assert result["reason"] == "A03_BRIEF_CREATED" and dispatch.status == "SUCCESS"
    store = CreativeSidecarStore(scope["state_dir"] / "creative")
    return owner, key, store, scope, req


def _body(record):
    body = make()
    inputs = direct_a03_inputs(record)
    body.update({k: inputs[k] for k in ("request_sha256", "reservation_id", "correlation_id")})
    evidence = inputs["authorized_source_refs"]
    assert evidence, "direct A03 fixture must be research-evidence linked"
    for draft in body["r2"]["explore"]:
        draft["source_refs"] = [evidence[0]]
    body["r3"]["evidence_refs"] = [evidence[0]]
    return body


def _transfer(tmp_path, body):
    raw = wire(body)
    path = tmp_path / "creative-transfer.json"
    path.write_bytes(raw)
    return dict(response_path=path, response_sha256=bytes_digest(raw))


@pytest.mark.parametrize("mark,setup,action,result,view", [
    ("Móc tam giác", "Ba móc đều có chìa", "Tay nhấc chìa giữa rồi rời khung",
     "Móc tam giác trống giữa hai chìa", "Chính diện cả ba móc"),
    ("Lót đĩa sọc", "Hai đĩa bánh trên hai lót", "Tay bê đĩa phải ra khỏi bàn",
     "Lót đĩa sọc trống bên phải đĩa còn lại", "Từ trên nhìn trọn hai lót"),
])
@pytest.mark.parametrize("mode", [
    "control", "clean", "agreed_wrong_view", "agreed_wrong_result", "agreed_wrong_join",
    "missing_mark", "missing_origin", "blend", "qa", "cue", "wrong_note", "veto", "mode",
    "origin_ref", "target_ref", "wrong_order", "mark_drift", "pan", "wrong_action", "wrong_lens",
])
def test_landmark_reveal(direct, tmp_path, mark, setup, action, result, view, mode):
    from copy import deepcopy

    from ai_commerce.creative.brain_aggregate import LandmarkReveal, SceneStudy
    from ai_commerce.creative.models import CameraSpec, IdentityContinuity, ProductionPackageSpec
    from ai_commerce.production_orchestration import direct_local_lifecycle as lane
    from test_a03_upgrade_v11 import production_spec_payload
    from test_direct_local_lifecycle import q2_fixture

    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    question = "Vị trí nào vừa trống?"
    study = SceneStudy.select(task, lesson="AC5-30.v1", question=question,
                              fit_reason="Cần nhận đúng vị trí sau khi vật rời khung")
    anchor = "obj:landmark"
    # Fix the brief independently before either alternative is drafted.
    landmark = IdentityContinuity(anchor, "OBJECT", mark, (mark,))
    intent = LandmarkReveal("s1", "s2", landmark, CameraSpec(view, "50mm", "Tĩnh"), action, setup, result)
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    for draft, option in zip(body["r2"]["explore"], ("Theo dõi vị trí", "Theo bàn tay")):
        draft.update(title=option, premise=question, visual_direction=option)
    body["r2"]["critique"][0]["text"] = "Cần nhìn rõ mốc trước và sau"
    body["r2"]["critique"][1]["text"] = "Mất mốc khi đi theo tay"
    body["r2"]["select"]["rationale"] = "Theo vật vừa được lấy"
    body["r2"]["develop"]["edits"] = {"title": question}
    plan = production_spec_payload(silent=True).to_dict()
    plan.update(narrative_intention=question, visual_style="Tả thực", lighting_direction="Sáng mềm",
                physics_invariants=["Vật tựa đúng chỗ"], temporal_invariants=["Mốc đứng yên"],
                creative_freedoms=["Màu nền"], identities=[
                    dict(identity_id=anchor, kind="OBJECT", description=mark, continuity_invariants=[mark]),
                    dict(identity_id="obj:surface", kind="OBJECT", description="Nền", continuity_invariants=["Nền gỗ"])])
    first, tail = plan["scenes"]
    for shot in plan["scenes"]:
        shot.update(visual_style="Tả thực", lighting="Sáng mềm", duration_seconds=1.5,
                    identity_refs=[anchor, "obj:surface"], camera=dict(framing=view, lens="50mm", movement="Tĩnh"))
    first.update(state_s0="Chưa có tay trong khung", action="Tay tiến gần", state_s1=setup)
    tail.update(state_s0=setup, action=action, state_s1=result)
    tail["camera"]["framing"] = "Cận vật rời vị trí"
    plan["transitions"][0].update(kind="cut", notes="Nối khi tay tiến gần")
    plan["script"][0]["delivery_notes"] = setup
    plan["script"][1]["delivery_notes"] = "Theo vật"
    plan["qa_expectations"][0].update(criterion=setup, verification_method="Đếm vị trí", claim_authority="HYPOTHESIS")
    body["r3"].update(production_spec=plan, hypotheses=["Thấy vật đủ biết chỗ cũ"])
    original = deepcopy(body)
    baseline = wire(original)
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"] = [study.rationale]
    tail["camera"]["framing"] = view
    plan["script"][1]["delivery_notes"] = result
    plan["qa_expectations"].append(dict(check_id="empty", target="scene:s2", criterion=result,
        verification_method="Chỉ vị trí theo mốc", claim_authority="HYPOTHESIS", verification_status="UNVERIFIED"))
    notes = {"s1": setup, "s2": result}
    if mode == "agreed_wrong_view":
        tail["camera"]["framing"] = "Chỉ thấy bàn tay"
        tail["state_s1"] = plan["script"][1]["delivery_notes"] = notes["s2"] = "Chỉ thấy bàn tay"
        plan["qa_expectations"][-1]["criterion"] = notes["s2"]
    elif mode == "agreed_wrong_result":
        tail["state_s1"] = plan["script"][1]["delivery_notes"] = notes["s2"] = "Trống chỗ khác"
        plan["qa_expectations"][-1]["criterion"] = notes["s2"]
    elif mode == "agreed_wrong_join":
        first["state_s1"] = tail["state_s0"] = notes["s1"] = "Đã mất một vật"
        plan["script"][0]["delivery_notes"] = plan["qa_expectations"][0]["criterion"] = notes["s1"]
    elif mode in ("missing_mark", "missing_origin"):
        (first if mode == "missing_origin" else tail)["identity_refs"] = ["obj:surface"]
    elif mode == "blend":
        plan["transitions"][0]["kind"] = "dissolve"
    elif mode == "qa":
        plan["qa_expectations"][-1]["criterion"] = "Đúng màu"
    elif mode == "cue":
        plan["script"][1]["delivery_notes"] = "Cận tay"
    elif mode == "wrong_note":
        notes["s2"] = "Chỉ nhìn tay"
    elif mode == "mark_drift":
        plan["identities"][0]["continuity_invariants"] = ["Đổi dấu"]
    elif mode == "pan":
        tail["camera"]["movement"] = "Lia theo tay"
    elif mode == "wrong_lens":
        first["camera"]["lens"] = tail["camera"]["lens"] = "100mm"
    elif mode == "wrong_action":
        tail["action"] = "Tay che kín toàn bộ mốc"
    elif mode == "wrong_order":
        intent = replace(intent, origin="s2", payoff="s1")

    control = mode == "control"
    if control:
        body = original
        notes["s2"] = "Theo vật"
    else:
        def critic(candidate):
            return None if mode == "veto" else report

        args = dict(baseline=baseline, candidate=wire(body), scene_id="s2")
        review = study.preflight(task, **args, critique=intent.bind(critic))
        plain = study.preflight(task, **args, critique=critic)

    accepted = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    status, readback, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == accepted
    assert not receipt["a04_invoked"] and receipt["package_sha256"] == accepted.package_sha256
    package = store._read("brain-production-packages", accepted.package_sha256)
    assert package["r2_receipt_sha256"] == accepted.r2_sha256
    assert (study.rationale in package["hypotheses"]) == (not control)
    loaded = ProductionPackageSpec.from_dict(package["spec"])
    assert loaded == ProductionPackageSpec.from_dict(body["r3"]["production_spec"])
    report = q2_fixture(owner, key, loaded, setup, mode="ACTION_LED" if mode == "mode" else "EDITORIAL_REVEAL")
    report["scene_notes"] = notes
    if mode in ("origin_ref", "target_ref"):
        report["criteria"]["objective_action_or_information_payoff"]["scene_refs"] = [
            "s2" if mode == "origin_ref" else "s1"]
    if control:
        def review(candidate):
            return report if candidate == loaded else None
    else:
        assert plain(loaded) == (None if mode == "veto" else report)
    reaches_builder = control or mode == "clean"
    assert review(loaded) == (report if reaches_builder else None)

    class InputObserved(Exception):
        pass

    seen = []

    def observe(scene, lines, note, folder):
        seen.append(scene.scene_id)
        assert note == notes[scene.scene_id] == lines[0].delivery_notes
        if scene.scene_id == "s2":
            assert seen == ["s1", "s2"] and anchor in scene.identity_refs
            assert scene.camera.framing == ("Cận vật rời vị trí" if control else view)
            assert [s["start_frame"] for s in lane.bridge._timeline(loaded, 24)] == [0, 36]
            raise InputObserved
        return {"path": str(folder / "unused.png")}

    grants = tuple(replace(owner._grant(), route_id=route) for route in lane.ROUTES)
    with pytest.raises(InputObserved if reaches_builder else OrchestrationError,
                       match=None if reaches_builder else "DIRECT_SCRIPT_REVISE"):
        lane.run_direct_local_lifecycle(owner, key, grants=grants, width=720, height=1280, fps=24,
                                        critique=review, build_scene=observe)
    if not reaches_builder:
        assert not seen and not (lane._root(owner, key) / "scenes").exists()


def test_direct_register_accept_r2_r3_readiness_no_wake(direct, tmp_path, monkeypatch):
    owner, key, store, scope, req = direct
    task = m.register_a03_direct_task(owner, key)
    assert task == m.register_a03_direct_task(owner, key)
    assert task["request"]["job_id"] == req["job_id"]
    assert task["native_transport"] == "NOT_VERIFIED" and "reservation_id" not in task
    assert not store._path("brain-turn-by-request", task["request_sha256"]).exists()
    assert discover_a03_brain_intakes(**scope, source_sha=req["source_sha"], request_not_before=req["as_of"]) == ()
    assert m.inspect_a04_direct_readiness(owner, key) == ("HOLD_A04_DIRECT_PACKAGE_UNVERIFIED", None, None)
    body = _body(task)
    transfer = _transfer(tmp_path, body)
    accepted = m.accept_a03_direct_result(owner, key, **transfer)
    assert accepted.status == "R2_R3_DIRECT_OUTPUT_VERIFIED"
    assert accepted == m.accept_a03_direct_result(owner, key, **transfer)
    assert accepted == m.resume_a03_direct_result(owner, key)
    obs = store._read("brain-turn-observations", accepted.observation_sha256)
    r2 = store._read("brain-r2-results", accepted.r2_sha256)
    r3 = store._read("brain-r3-results", accepted.r3_sha256)
    pkg = store._read("brain-production-packages", accepted.package_sha256)
    assert obs["response_sha256"] == transfer["response_sha256"]
    assert "reservation_id" not in obs and "user_turn_ref" not in obs
    assert obs["native_transport"] == r2["native_transport"] == r3["native_transport"] == "NOT_VERIFIED"
    assert r2["model"] == r3["model"] == "UNKNOWN" and r2["skill_invocation_proof"] == "UNVERIFIED"
    assert pkg["scope"] == "LOCAL_MARK_D_TRANSFER" and len(pkg["evidence_refs"]) == 1
    assert pkg["media"] == "NOT_GENERATED" and pkg["r2_receipt_sha256"] == accepted.r2_sha256
    def no_write(*args, **kwargs):
        pytest.fail("A04 direct readiness must not write")
    monkeypatch.setattr(CreativeSidecarStore, "_save", no_write)
    status, readback, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == accepted
    assert receipt["a04_invoked"] is False and receipt["media_execution"] == "NOT_ATTEMPTED"
    assert receipt["native_transport"] == "NOT_VERIFIED"
    assert receipt["schema_version"] == "A04DirectReadinessReceipt.v1"
    assert receipt["package_sha256"] == accepted.package_sha256
    with pytest.raises(ValueError):
        A04BrainAggregateHandoffReceipt.from_dict(receipt)


def test_native_route_cannot_mint_witness_or_consume_direct(direct, tmp_path):
    owner, key, store, scope, req = direct
    task = m.register_a03_direct_task(owner, key)
    # Exact owner A03 intake is direct-only even if native receiver is called explicitly.
    with pytest.raises(OrchestrationError, match="A03_BRAIN_NATIVE_ORIGIN_REQUIRED"):
        m._store(owner, key)
    accepted = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, _body(task)))
    with pytest.raises(ValueError, match="A04_BRAIN_OBSERVATION_MISMATCH"):
        accept_a03_brain_production_package(
            creative_store_root=store.creative.root, **direct_a03_inputs(task),
            intake_receipt_sha256=task["request"]["intake_receipt_sha256"], selection_provenance=None,
            observation_sha256=accepted.observation_sha256, r2_sha256=accepted.r2_sha256,
            package_sha256=accepted.package_sha256, r3_sha256=accepted.r3_sha256,
            payload_sha256="e"*64, destination_sha256="d"*64, document="c"*64,
            user_turn_ref="fixture", account_id="fixture")
    wrong = {**task, "authorization_ref": "other-owner"}
    with pytest.raises(ValueError):
        inspect_a03_direct_production_package(
            creative_store_root=store.creative.root, direct_task=wrong,
            observation_sha256=accepted.observation_sha256, r2_sha256=accepted.r2_sha256,
            package_sha256=accepted.package_sha256, r3_sha256=accepted.r3_sha256)
    grant = ProductionPipelineOrchestrator.open_committed_a10_research(
        **scope, request_sha256=key, direct_research=True)[1].grant
    wrong_owner = ProductionPipelineOrchestrator(state_dir=scope["state_dir"], source_sha=req["source_sha"],
                           local_authorization=replace(grant, authorization_ref="other-owner"))
    with pytest.raises(OrchestrationError):
        m.register_a03_direct_task(wrong_owner, key)


def test_bad_hash_stale_binding_conflict_partial_recovery(direct, tmp_path, monkeypatch):
    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    body = _body(task)
    transfer = _transfer(tmp_path, body)
    with pytest.raises(OrchestrationError, match="HASH_MISMATCH"):
        m.accept_a03_direct_result(owner, key, **{**transfer, "response_sha256": "0"*64})
    stale = {**body, "reservation_id": "3"*64}
    with pytest.raises(CreativeValidationError, match="binding mismatch"):
        m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, stale))
    assert not store._path("brain-turn-by-request", task["request_sha256"]).exists()
    transfer = _transfer(tmp_path, body)
    save = CreativeSidecarStore._save
    def stop_after_r2(self, kind, *a):
        if kind == "brain-production-packages":
            raise OSError("fixture crash after R2")
        return save(self, kind, *a)
    with monkeypatch.context() as crash:
        crash.setattr(CreativeSidecarStore, "_save", stop_after_r2)
        with pytest.raises(OSError, match="after R2"):
            m.accept_a03_direct_result(owner, key, **transfer)
    assert len(list((store.root / "brain-r2-results").glob("*.json"))) == 1
    assert not (store.root / "brain-production-packages").exists()
    assert m.inspect_a04_direct_readiness(owner, key)[0] == "HOLD_A04_DIRECT_PACKAGE_UNVERIFIED"
    got = m.resume_a03_direct_result(owner, key)
    assert got.status == "R2_R3_DIRECT_OUTPUT_VERIFIED"
    assert len(list((store.root / "brain-r2-results").glob("*.json"))) == 1
    body["r3"]["hypotheses"] = ["Changed answer"]
    with pytest.raises(OrchestrationError, match="A03_DIRECT_RESULT_CONFLICT"):
        m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    assert m.resume_a03_direct_result(owner, key) == got
    pkg_path = store._path("brain-production-packages", got.package_sha256)
    original_package = pkg_path.read_bytes()
    pkg_path.write_bytes(b"{}")
    assert m.inspect_a04_direct_readiness(owner, key)[0] == "HOLD_A04_DIRECT_PACKAGE_UNVERIFIED"
    with pytest.raises((OSError, ValueError)):
        m.resume_a03_direct_result(owner, key)
    assert pkg_path.read_bytes() == b"{}"
    pkg_path.write_bytes(original_package)
    store._path("brain-turn-observations", got.observation_sha256).unlink()
    assert m.inspect_a04_direct_readiness(owner, key)[0] == "HOLD_A04_DIRECT_PACKAGE_UNVERIFIED"
    with pytest.raises((OSError, ValueError)):
        m.resume_a03_direct_result(owner, key)


@pytest.mark.parametrize("case", ["STOP", "REFUSED", "R2", "R3"])
def test_terminal_and_invalid_preserve_original_no_package(direct, tmp_path, case):
    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    body = _body(task)
    if case in ("STOP", "REFUSED"):
        body.update(outcome=case, r2={"reason": "Not enough facts"}, r3=None)
        expected = case
    elif case == "R2":
        body["r2"]["explore"][0]["source_refs"] = ["not-authorized"]
        expected = "R2_OUTPUT_INVALID_ORIGINAL_RETAINED"
    else:
        body["r3"]["candidate_index"] = 0
        expected = "R3_OUTPUT_INVALID_R2_RETAINED"
    accepted = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    assert accepted.status == expected
    assert accepted == m.resume_a03_direct_result(owner, key)
    assert accepted.package_sha256 is None and accepted.r3_sha256 is None
    assert (accepted.r2_sha256 is None) == (case == "R2")
    assert not (store.root / "brain-production-packages").exists()
    assert m.inspect_a04_direct_readiness(owner, key)[0] == "HOLD_A04_DIRECT_PACKAGE_UNVERIFIED"


def test_pin_original_before_write_never_accepts_second_answer(direct, tmp_path, monkeypatch):
    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    body = _body(task)
    transfer = _transfer(tmp_path, body)
    original = transfer["response_path"].read_bytes()
    save = CreativeSidecarStore._save
    def stop_before_original(self, kind, *a):
        if kind == "brain-turn-observations":
            raise OSError("fixture crash after original pin")
        return save(self, kind, *a)
    with monkeypatch.context() as crash:
        crash.setattr(CreativeSidecarStore, "_save", stop_before_original)
        with pytest.raises(OSError, match="after original pin"):
            m.accept_a03_direct_result(owner, key, **transfer)
    assert store._path("brain-turn-by-request", task["request_sha256"]).is_file()
    assert not (store.root / "brain-turn-observations").exists()
    body["r3"]["hypotheses"] = ["Second response"]
    with pytest.raises(OrchestrationError, match="RESULT_CONFLICT"):
        m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    with pytest.raises(OSError):
        m.resume_a03_direct_result(owner, key)
    transfer["response_path"].write_bytes(original)
    got = m.accept_a03_direct_result(owner, key, **transfer)
    assert got.status == "R2_R3_DIRECT_OUTPUT_VERIFIED"
    assert len(list((store.root / "brain-turn-observations").glob("*.json"))) == 1
    # A missing committed task cannot be backfilled after acceptance.
    store._path("brain-direct-task-by-request", task["request_sha256"]).unlink()
    with pytest.raises(OSError):
        m.register_a03_direct_task(owner, key)
    assert m.inspect_a04_direct_readiness(owner, key)[0] == "HOLD_A04_DIRECT_PACKAGE_UNVERIFIED"


@pytest.mark.parametrize("tool,gesture,actual,foil", [
    ("nhíp", "Khép hai đầu nhíp", "hạt mè trên bánh nhỏ", "viên đá trên nhẫn"),
    ("cọ", "Xoay cổ tay một vòng", "lông mày trên củ khoai", "nét mực trên tranh"),
    ("ống bản vẽ", "Đưa ống ngang", "ống nằm trong tay người bên phải", "ống nằm trên giá giữa bàn"),
    ("khay vé", "Trượt khay trên bàn", "khay được người bên phải giữ lại", "khay dừng ở thanh chắn"),
])
@pytest.mark.parametrize("mode", ["clear", "title", "qa", "method", "key", "reason", "setup", "hint", "light",
                                  "cut", "clock", "framing", "entry",
                                  "result", "paraphrase", "same_meaning", "same_action", "same_cue", "veto", "stale", "note",
                                  "q2_notes", "q2_mode", "q2_payoff", "q2_spec", "q2_package",
                                  "q2_advisory", "q2_p1", "q2_low", "q2_legacy"])
def test_paired_ending(direct, tmp_path, tool, gesture, actual, foil, mode):
    from copy import deepcopy
    from ai_commerce.creative.brain_aggregate import SceneStudy
    from ai_commerce.creative.models import ProductionPackageSpec
    from ai_commerce.production_orchestration import direct_local_lifecycle as lane
    from test_a03_upgrade_v11 import production_spec_payload

    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    question = f"Động tác với {tool} ban đầu thực ra để làm gì?"
    handoff = tool in {"ống bản vẽ", "khay vé"}
    reason = "Đích của một động tác tỉ mỉ có thể đổi cách hiểu"
    if handoff:
        question = "Khi trở lại khung rộng, chi tiết nào cho thấy hai người đã phối hợp?"
        reason = "Cùng đứng gần một vật chưa chứng minh người thứ hai tiếp nhận"
    study = SceneStudy.select(task, lesson="AC5-24.v1" if handoff else "AC5-23.v1",
                              question=question, fit_reason=reason)
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    for draft, option in zip(body["r2"]["explore"], ("Đọc tên vật", "Tự nhận ra qua cử chỉ")):
        draft.update(title=option, premise=question, visual_direction=option)
    body["r2"]["critique"][0]["text"] = "Lộ kết quả qua lời"
    body["r2"]["critique"][1]["text"] = "Cần giữ tay trong hình"
    body["r2"]["select"]["rationale"] = "Cho xem vật đã hoàn thành"
    body["r2"]["develop"]["edits"] = {"title": question}
    plan = production_spec_payload(silent=True).to_dict()
    plan.update(narrative_intention=question, visual_style="Đời thường", lighting_direction="Sáng mềm",
                physics_invariants=["Giữ tay phải"], temporal_invariants=["Giữ trục"], creative_freedoms=["Màu áo"])
    intention = gesture + ", giấu đích dưới mép dưới"
    start = f"Tay phải giữ {tool} sát mép dưới, đầu dụng cụ khuất"
    action = f"Hạ máy theo {tool}, thấy đầu dụng cụ chạm rồi rời để lộ {actual}"
    criterion = f"Đọc được liên hệ giữa {tool} và {actual} trong s2"
    cue = f"Im lặng. Giữ tiếp xúc rồi rút {tool}, giữ rõ {actual}"
    entry, weak = f"Tay nâng {tool}", "Rút tay trước khi hạ máy"
    method = "Xem đầu dụng cụ, tiếp xúc và đích"
    if handoff:
        entry = f"Hai người hai bên bàn, người bên trái giữ {tool} bằng tay phải"
        intention = gesture + " về giữa bàn, thu khung vào tay đưa"
        start = f"Tay phải người bên trái giữ {tool} giữa bàn"
        weak = "Mở rộng sau khi tay đưa đã rút, chỉ thấy kết quả"
        action = f"Mở rộng trước khi buông, thấy cả hai tay và điểm đỡ, tay đưa rút sau khi {actual}"
        criterion = f"Thấy {actual} trước lúc người bên trái buông và vật vẫn ổn định khi tay rút"
        cue = f"Im lặng. Giữ cả hai tay tới khi {actual}, rồi giữ nhịp rút tay"
        method = "Xem ai hoặc vật gì đỡ trước khi buông và sau khi tay đưa rút"
    for i, (x, y, z) in enumerate(((entry, intention, start), (start, weak, actual))):
        plan["scenes"][i].update(duration_seconds=2, state_s0=x, action=y, state_s1=z,
                                lighting="Sáng mềm", visual_style="Đời thường",
                                camera=dict(framing="Cận tay", lens="50mm", movement="Tĩnh" if not i else "Chúc xuống"))
    if handoff:
        for scene, movement in zip(plan["scenes"], ("Thu khung vào tay đưa", "Mở khung tới hai người")):
            scene["camera"].update(framing="Hai tay và mặt bàn", movement=movement)
    plan["transitions"][0].update(kind="cut", notes="Khớp cổ tay")
    plan["script"][0]["delivery_notes"] = "Im lặng. " + intention
    plan["script"][1]["delivery_notes"] = "Im lặng. Chỉ giữ kết quả"
    plan["qa_expectations"][0].update(criterion=intention, target="scene:s1", verification_method="Dừng ở s1")
    body["r3"].update(production_spec=plan, hypotheses=["Kết quả tự giải thích"])
    baseline = wire(body)
    old = ProductionPackageSpec.from_dict(plan)
    plan["scenes"][1]["action"] = action
    plan["script"][1]["delivery_notes"] = cue
    plan["qa_expectations"].append(dict(check_id="link", target="scene:s2", criterion=criterion,
        verification_method=method, claim_authority="HYPOTHESIS",
        verification_status="UNVERIFIED"))
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"] = [study.rationale]
    other = deepcopy(body)
    alt = other["r3"]["production_spec"]
    alt["scenes"][1].update(action=action.replace(actual, foil), state_s1=foil)
    alt["script"][1]["delivery_notes"] = cue.replace(actual, foil)
    alt["qa_expectations"][-1]["criterion"] = criterion.replace(actual, foil)
    if mode == "setup":
        plan["scenes"][0]["action"] = "Chỉ vào vật"
    elif mode == "hint":
        alt["script"][0]["delivery_notes"] = foil
    elif mode == "light":
        alt["scenes"][0]["lighting"] = "Ánh sáng khác"
    elif mode == "cut":
        plan["transitions"][0]["notes"] = "Đổi trục"
    elif mode == "clock":
        alt["scenes"][0]["duration_seconds"] = 3
    elif mode == "framing":
        alt["scenes"][1]["camera"]["framing"] = "Toàn cảnh"
    elif mode == "entry":
        plan["scenes"][1]["state_s0"] = "Tay ở mép trên"
    elif mode == "result":
        plan["scenes"][1]["state_s1"] = "Đổi cả đích"
    elif mode == "paraphrase":
        alt["scenes"][1]["state_s1"] = actual.upper().replace(" ", "  ")
    elif mode == "same_meaning":
        alt["scenes"][1].update(state_s1="một " + actual, action=action + " thôi")
        alt["script"][1]["delivery_notes"] = cue + " thêm chút"
        alt["qa_expectations"][-1]["criterion"] = criterion + " thật rõ"
    elif mode == "same_action":
        alt["scenes"][1]["action"] = action
    elif mode == "same_cue":
        alt["script"][1]["delivery_notes"] = cue
    elif mode == "stale":
        alt["qa_expectations"][0]["criterion"] = "Đổi mục tiêu cũ"

    elif mode == "qa":
        alt["qa_expectations"][-1]["criterion"] = criterion
    elif mode == "method":
        alt["qa_expectations"][-1]["verification_method"] = "Xem phản ứng"
    elif mode == "title":
        for d in (body, other):
            d["r2"]["develop"]["edits"]["title"] = actual
    elif mode == "key":
        alt["qa_expectations"][-1]["check_id"] = "another"
    elif mode == "reason":
        other["r3"]["hypotheses"].append(foil)
    notes = {"s1": intention, "s2": criterion}
    calls = []

    def critique(spec, contrast):
        calls.append(contrast.scenes[1].state_s1)
        if mode == "veto":
            return None
        return dict(notes, s2="Chỉ đọc chữ") if mode == "note" else notes

    review = study.paired_ending(task, baseline=baseline, candidate=wire(body), alternative=wire(other),
                                 scene_id="s2", intended_result=actual, contrast_result=foil, critique=critique)
    current = ProductionPackageSpec.from_dict(plan)
    expected = notes if mode == "clear" or mode.startswith("q2_") else None
    assert review(old) is None and review(ProductionPackageSpec.from_dict(alt)) is None
    assert review(current) == expected
    assert calls == ([foil] if expected or mode in {"veto", "note"} else [])
    output_fps = 24
    first, second = current.scenes
    accepted = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    status, readback, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == accepted
    assert not receipt["a04_invoked"] and receipt["package_sha256"] == accepted.package_sha256
    package = store._read("brain-production-packages", accepted.package_sha256)
    assert package["r2_receipt_sha256"] == accepted.r2_sha256 and package["spec"] == plan
    assert study.rationale in package["hypotheses"]
    loaded = ProductionPackageSpec.from_dict(package["spec"])
    assert loaded.qa_expectations[-1].verification_method == plan["qa_expectations"][-1]["verification_method"]
    assert review(loaded) == expected
    timeline = lane.bridge._timeline(loaded, output_fps)
    assert timeline[0]["duration_frames"] == timeline[1]["start_frame"] == 2 * output_fps
    assert timeline[1]["script_segments"][0]["delivery_notes"] == plan["script"][1]["delivery_notes"]
    if expected:
        # Same timing and script with a foreign visual must not inherit this review.
        other = replace(first, state_s1="Vật đã bị thay")
        swapped = replace(loaded, scenes=(other, loaded.scenes[1]))
        assert lane.bridge._timeline(swapped, output_fps) == timeline
        assert review(swapped) is None

    from test_direct_local_lifecycle import q2_fixture
    report = q2_fixture(owner, key, loaded, intention)
    report["scene_notes"] = dict(notes)
    payoff = report["criteria"]["objective_action_or_information_payoff"]
    if mode == "q2_notes":
        report["scene_notes"]["s2"] = "Chỉ thấy kết quả"
    elif mode == "q2_mode":
        report["objective_mode"] = "STATIC_INTENTIONAL"
    elif mode == "q2_payoff":
        payoff["scene_refs"] = ["s1"]
    elif mode == "q2_spec":
        report["spec_sha256"] = "a" * 64
    elif mode == "q2_package":
        report["package_sha256"] = "b" * 64
    elif mode == "q2_advisory":
        report["product_advisory_sha256"] = "c" * 64
    elif mode == "q2_p1":
        report["unresolved_issues"] = [dict(severity="P1", reason="Thiếu vật thật", scene_refs=["s2"])]
    elif mode == "q2_low":
        payoff["score"] = 1.59
    if mode != "q2_legacy":
        review = study.with_q2(review, report=report, scene_id="s2", objective_mode="ACTION_LED")
        if mode == "clear":
            assert review(loaded) == report
            assert review(swapped) is None
            report["scene_notes"].clear()
    if mode.startswith("q2_"):
        expected = None

    class InputObserved(Exception):
        pass

    seen = []

    def observe(scene, lines, note, folder):
        assert lines == tuple(s for s in current.script if s.scene_id == scene.scene_id)
        seen.append(scene.scene_id)
        if scene == first:
            assert note == intention and lines[0].delivery_notes == "Im lặng. " + intention
            return {"path": str(folder / "unused.png")}
        assert seen == ["s1", "s2"] and scene == second and note == criterion and lines[0].delivery_notes == cue
        raise InputObserved

    grants = tuple(replace(owner._grant(), route_id=route) for route in lane.ROUTES)
    if expected is None:
        with pytest.raises(OrchestrationError, match="DIRECT_SCRIPT_REVISE"):
            lane.run_direct_local_lifecycle(owner, key, grants=grants, width=720, height=1280, fps=output_fps,
                                            critique=review, build_scene=observe)
        assert not seen and not (lane._root(owner, key) / "scenes").exists()
        return
    with pytest.raises(InputObserved):
        lane.run_direct_local_lifecycle(owner, key, grants=grants, width=720, height=1280, fps=output_fps,
                                        critique=review, build_scene=observe)


@pytest.mark.parametrize("setup,result,caption", [
    ("Thợ may mở áo khoác cạnh bàn", "Mảnh vá trùng sọc áo, đường rách đã khép", "Vá áo giữ sọc"),
    ("Nhân viên rạp bật dãy đèn sát sàn", "Vệt sáng dẫn tới cửa bên thay vì sân khấu", "Lối ra bên hông"),
])
@pytest.mark.parametrize("mode", ["clean", "early", "note", "opening", "short", "blend", "other", "missing",
                                  "abbreviated", "drift", "title_note"])
def test_before_caption(direct, tmp_path, setup, result, caption, mode):
    from ai_commerce.creative.brain_aggregate import SceneStudy
    from ai_commerce.creative.models import ProductionPackageSpec
    from ai_commerce.production_orchestration import direct_local_lifecycle as lane
    from test_a03_upgrade_v11 import production_spec_payload
    from test_direct_local_lifecycle import q2_fixture

    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    question = "Trước khi chữ hiện lên, hình đã cho thấy điều gì?"
    study = SceneStudy.select(task, lesson="AC5-25.v1", question=question,
                              fit_reason="Cần thử riêng khả năng đọc kết quả qua hình")
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    for draft, option in zip(body["r2"]["explore"], ("Đọc kết quả", "Quan sát kết quả")):
        draft.update(title=option, premise=question, visual_direction=option)
    body["r2"]["critique"][0]["text"] = "Lời có thể tiết lộ đáp án"
    body["r2"]["critique"][1]["text"] = "Cần khoảng trống trước chữ"
    body["r2"]["select"]["rationale"] = "Chữ xuất hiện cùng kết quả"
    body["r2"]["develop"]["edits"] = {"title": question}
    plan = production_spec_payload(silent=True).to_dict()
    plan.update(narrative_intention=question, visual_style="Tả thực", lighting_direction="Sáng xiên",
                physics_invariants=["Giữ vị trí vật"], temporal_invariants=["Giữ trục"], creative_freedoms=["Màu nền"])
    first, hold = plan["scenes"]
    first.update(duration_seconds=2, state_s0=setup, action="Mở khung theo bàn tay", state_s1=result,
                 visual_style="Tả thực", lighting="Sáng xiên", camera=dict(framing="Cận", lens="50mm", movement="Lùi"))
    hold.update(duration_seconds=0.75, state_s0=result, action="Tay rời mép, hiện chữ " + caption, state_s1=result + ", tay đã rời",
                visual_style="Tả thực", lighting="Sáng xiên", camera=dict(framing="Vừa", lens="50mm", movement="Tĩnh"))
    title = dict(hold, scene_id="s3", order=3, duration_seconds=1.25, state_s0=hold["state_s1"],
                 action="Hiện chữ " + caption, state_s1=result + " có chữ")
    plan["scenes"].append(title)
    plan["transitions"][0].update(kind="cut", notes="Nối vị trí")
    plan["transitions"].append(dict(from_scene_id="s2", to_scene_id="s3", kind="cut", notes="Giữ trục"))
    for target in plan["media_targets"]:
        target["scene_refs"] = ["s1", "s2", "s3"]
    plan["script"][0]["delivery_notes"] = setup
    plan["script"][1]["delivery_notes"] = "Đặt chữ ngay"
    plan["script"].append(dict(plan["script"][1], scene_id="s3", segment_id="seg3", delivery_notes=caption))
    plan["qa_expectations"][0].update(criterion=setup, verification_method="Xem khung mở", claim_authority="HYPOTHESIS")
    body["r3"].update(production_spec=plan, hypotheses=["Chữ giúp hiểu kết quả"])
    baseline = wire(body)
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"] = [study.rationale]
    hold["action"] = "Giữ kết quả rõ khi tay rời mép khung, không chữ"
    plan["script"][1]["delivery_notes"] = "Im lặng, giữ hình không chữ"
    check = "Đọc được bằng hình trước chữ — " + result
    plan["qa_expectations"].append(dict(check_id="hold", target="scene:s2", criterion=check,
        verification_method="Dừng ngay trước s3", claim_authority="HYPOTHESIS", verification_status="UNVERIFIED"))
    notes = {"s1": setup, "s2": check, "s3": caption}
    short = "Vá giữ sọc" if caption == "Vá áo giữ sọc" else "Cửa hông"
    leak = "  ".join(caption.upper().split())
    if mode == "early":
        plan["script"][1]["delivery_notes"] += " " + leak
    elif mode == "note":
        notes["s2"] += " " + leak
    elif mode == "opening":
        first["action"] += " " + leak
    elif mode == "short":
        hold["duration_seconds"] = 0.5
    elif mode == "blend":
        plan["transitions"][1]["kind"] = "dissolve"
    elif mode == "other":
        title["state_s0"] = "Đổi sang vật khác"
    elif mode == "missing":
        title["action"] = "Giữ nền trống"
    elif mode == "abbreviated":
        notes["s2"] += " " + short
    elif mode == "drift":
        plan["script"][2]["delivery_notes"] = short
    elif mode == "title_note":
        notes["s3"] = short

    raw = wire(body)
    spec = ProductionPackageSpec.from_dict(plan)
    plain = study.preflight(task, baseline=baseline, candidate=raw, scene_id="s2", critique=lambda _: notes)
    assert plain(spec) == notes
    if mode == "abbreviated":
        assert study.before_caption(plain, scene_id="s2", caption=caption, minimum_seconds=0.75)(spec) == notes
    review = study.before_caption(plain, scene_id="s2", caption=caption, minimum_seconds=0.75, variants=(short,))
    assert review(spec) == (notes if mode == "clean" else None)
    accepted = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    status, readback, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == accepted
    assert not receipt["a04_invoked"] and receipt["package_sha256"] == accepted.package_sha256
    package = store._read("brain-production-packages", accepted.package_sha256)
    assert package["r2_receipt_sha256"] == accepted.r2_sha256 and study.rationale in package["hypotheses"]
    loaded = ProductionPackageSpec.from_dict(package["spec"])
    assert loaded == spec
    report = q2_fixture(owner, key, loaded, setup, mode="EDITORIAL_REVEAL")
    report["scene_notes"] = notes
    critic = study.with_q2(review, report=report, objective_mode="EDITORIAL_REVEAL", scene_id="s2")

    class TitleReached(Exception):
        pass

    seen = []

    def observe(scene, lines, note, folder):
        seen.append(scene.scene_id)
        assert note == notes[scene.scene_id] and lines == (spec.script[scene.order - 1],)
        if scene.scene_id == "s3":
            assert seen == ["s1", "s2", "s3"] and lines[0].delivery_notes == caption
            assert [s["start_frame"] for s in lane.bridge._timeline(loaded, 24)] == [0, 48, 66]
            raise TitleReached
        return {"path": str(folder / "unused.png")}

    grants = tuple(replace(owner._grant(), route_id=route) for route in lane.ROUTES)
    with pytest.raises(TitleReached if mode == "clean" else OrchestrationError,
                       match=None if mode == "clean" else "DIRECT_SCRIPT_REVISE"):
        lane.run_direct_local_lifecycle(owner, key, grants=grants, width=720, height=1280, fps=24,
                                        critique=critic, build_scene=observe)
    if mode != "clean":
        assert not seen and not (lane._root(owner, key) / "scenes").exists()


@pytest.mark.parametrize("question,setup,clue,reveal", [
    ("Quán đã đóng rồi sao?", "Biển ngoài cửa lật vào trong", "Ánh sáng lọt dưới ô nhỏ",
     "Ô nhận hàng mở, người bán đẩy túi bánh ra"),
    ("Cả đội quên sinh nhật à?", "Ghế trong phòng họp trống", "Dải giấy màu thò khỏi rèm",
     "Rèm mở, đồng đội cùng nâng tấm thiệp"),
])
@pytest.mark.parametrize("mode", ["clean", "crlf", "cross", "gap", "early_end", "other", "third",
                                  "script", "note", "late_swap", "wrong_cut", "blend", "no_answer", "wrong_scene", "answer_text", "qa"])
def test_question_across_cut(direct, tmp_path, question, setup, clue, reveal, mode):
    from ai_commerce.creative.brain_aggregate import SceneStudy
    from ai_commerce.creative.models import ProductionPackageSpec
    from ai_commerce.media.files import hash_file
    from ai_commerce.production_orchestration import direct_local_lifecycle as lane
    from test_a03_upgrade_v11 import production_spec_payload
    from test_direct_local_lifecycle import q2_fixture

    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    study = SceneStudy.select(task, lesson="AC5-26.v1", question=question,
                              fit_reason="Một câu hỏi nối hai hình trước khi có lời giải")
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    for draft, option in zip(body["r2"]["explore"], ("Nêu đáp án", "Giữ câu hỏi")):
        draft.update(title=option, premise=question, visual_direction=option)
    body["r2"]["critique"][0]["text"] = "Hình sau chỉ minh họa lời"
    body["r2"]["critique"][1]["text"] = "Cần một dấu hiệu đổi cách đọc"
    body["r2"]["select"]["rationale"] = "Bỏ chữ ngay sau cảnh đầu"
    body["r2"]["develop"]["edits"] = {"title": question}
    plan = production_spec_payload(silent=True).to_dict()
    plan.update(narrative_intention=question, visual_style="Đời thường", lighting_direction="Sáng xiên",
                physics_invariants=["Giữ vị trí cửa và rèm"], temporal_invariants=["Giữ trục"], creative_freedoms=["Màu nền"])
    first, second = plan["scenes"]
    first.update(duration_seconds=1.5, state_s0="Nhìn từ ngoài", action="Mở khung", state_s1=setup,
                 visual_style="Đời thường", lighting="Sáng xiên", camera=dict(framing="Rộng", lens="35mm", movement="Lùi"))
    second.update(duration_seconds=1.25, state_s0=setup, action="Lướt nhanh qua chi tiết", state_s1=clue,
                  visual_style="Đời thường", lighting="Sáng xiên", camera=dict(framing="Cận", lens="50mm", movement="Ngang"))
    plan["scenes"].append(dict(second, scene_id="s3", order=3, state_s0=clue, action=reveal,
                               state_s1="Thấy rõ người phía trong", camera=first["camera"].copy()))
    plan["transitions"][0].update(kind="cut", notes="Giữ trục")
    plan["transitions"].append(dict(from_scene_id="s2", to_scene_id="s3", kind="cut", notes="Mở rộng"))
    for target in plan["media_targets"]:
        target["scene_refs"] = ["s1", "s2", "s3"]
    plan["script"][0]["delivery_notes"] = question
    plan["script"][1]["delivery_notes"] = "Bỏ câu hỏi"
    plan["script"].append(dict(plan["script"][1], scene_id="s3", segment_id="seg3", delivery_notes="Chỉ hình"))
    plan["qa_expectations"][0].update(criterion=setup, verification_method="Xem khung mở", claim_authority="HYPOTHESIS")
    body["r3"].update(production_spec=plan, hypotheses=["Một lần hỏi là đủ"])
    baseline = wire(body)
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"] = [study.rationale]
    second["action"] = "Dừng trên dấu hiệu " + clue
    plan["script"][1]["delivery_notes"] = question if mode != "script" else "Chữ khác"
    if mode == "blend":
        plan["transitions"][1]["kind"] = "dissolve"
    if mode == "wrong_cut":
        first["duration_seconds"], second["duration_seconds"] = 1.75, 1
    check = question + " — giữ tới hết " + clue
    plan["qa_expectations"].append(dict(check_id="carry", target="scene:s2", criterion=check,
        verification_method="Đọc hai phía điểm cắt và lúc bỏ chữ", claim_authority="HYPOTHESIS",
        verification_status="UNVERIFIED"))
    notes = {"s1": question, "s2": check, "s3": question if mode == "note" else reveal}
    if mode == "answer_text":
        plan["scenes"][2]["action"] += "  " + question.upper().replace(" ", "  ")
    elif mode == "qa":
        plan["qa_expectations"][-1]["criterion"] = "Chỉ kiểm nền"
    spec = ProductionPackageSpec.from_dict(plan)
    plain = study.preflight(task, baseline=baseline, candidate=wire(body), scene_id="s2", critique=lambda _: notes)
    assert plain(spec) == notes
    path = tmp_path / "editorial.srt"
    text = (f"1\n00:00:00,000 --> 00:00:01,500\n{question}\n\n"
            f"2\n00:00:01,500 --> 00:00:02,750\n{question}\n")
    if mode == "cross":
        text = f"1\n00:00:00,000 --> 00:00:02,750\n{question}\n"
    elif mode == "crlf":
        text = text.replace("\n", "\r\n")
    elif mode == "gap":
        text = text.replace("01,500 -->", "01,501 -->")
    elif mode == "early_end":
        text = text.replace("02,750", "02,749")
    elif mode == "other":
        text = text.replace(question, "Hỏi ai?", 1)
    elif mode == "third":
        text += f"\n3\n00:00:02,750 --> 00:00:03,500\n{question}\n"
    path.write_bytes(text.encode())
    review = study.question_across_cut(plain, sidecar_sha256=lambda: hash_file(path)[0])
    clean = mode in {"clean", "crlf"}
    assert review(spec) == (notes if clean or mode in {"late_swap", "no_answer", "wrong_scene"} else None)
    accepted = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    status, readback, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == accepted
    assert not receipt["a04_invoked"] and receipt["package_sha256"] == accepted.package_sha256
    package = store._read("brain-production-packages", accepted.package_sha256)
    assert package["r2_receipt_sha256"] == accepted.r2_sha256 and study.rationale in package["hypotheses"]
    loaded = ProductionPackageSpec.from_dict(package["spec"])
    assert loaded == spec
    report = q2_fixture(owner, key, loaded, question, mode="EDITORIAL_REVEAL")
    report["scene_notes"] = notes
    if mode == "no_answer":
        report["criteria"]["objective_action_or_information_payoff"]["scene_refs"] = ["s1", "s2"]
    inputs = m.direct_question_inputs(
        study, plain, report=report, scene_id="s1" if mode == "wrong_scene" else "s2",
        objective_mode="EDITORIAL_REVEAL", subtitles_srt=str(path), subtitle_origin="SYNTHETIC_FIXTURE")
    if mode == "late_swap":
        path.write_bytes(text.replace(question, "Đổi sau phê bình").encode())

    class AnswerReached(Exception):
        pass

    seen = []

    def observe(scene, lines, note, folder):
        seen.append(scene.scene_id)
        assert note == notes[scene.scene_id] and lines == (spec.script[scene.order - 1],)
        if scene.scene_id == "s3":
            assert seen == ["s1", "s2", "s3"] and lines[0].delivery_notes == "Chỉ hình"
            assert [s["start_frame"] for s in lane.bridge._timeline(loaded, 24)] == [0, 36, 66]
            raise AnswerReached
        assert lines[0].delivery_notes == question
        return {"path": str(folder / "unused.png")}

    grants = tuple(replace(owner._grant(), route_id=route) for route in lane.ROUTES)
    error, reason = OrchestrationError, "DIRECT_SCRIPT_REVISE"
    if mode in {"cross", "wrong_cut"}:
        error, reason = lane.bridge.E01Error, "M6_SRT_SCENE_ALIGNMENT"
    with pytest.raises(AnswerReached if clean else error, match=None if clean else reason):
        lane.run_direct_local_lifecycle(owner, key, grants=grants, width=720, height=1280, fps=24,
                                        build_scene=observe, **inputs)
    if not clean:
        assert not seen and not (lane._root(owner, key) / "scenes").exists()


def test_direct_native_origin_is_not_convertible(direct):
    from ai_commerce.opportunity.bridge.cli import run_automation
    owner, key, _, scope, req = direct
    grant = ProductionPipelineOrchestrator.open_committed_a10_research(
        **scope, request_sha256=key, direct_research=True)[1].grant
    native_grant = replace(grant, job_id="other-native")
    native = ProductionPipelineOrchestrator(state_dir=scope["state_dir"], source_sha=req["source_sha"],
                                              local_authorization=native_grant)
    request = {**req, "job_id": native_grant.job_id}
    pending = run_automation(request, base_dir=scope["a10_state_dir"],
                             source_sha=req["source_sha"], state_dir=scope["a10_state_dir"],
                             mode="brain-research", permissions=req["allowed_effects"], production=native)
    assert pending["reason"] == "M00_RESEARCH_PENDING"
    with pytest.raises(OrchestrationError, match="A03_DIRECT_ORIGIN_REQUIRED"):
        m.register_a03_direct_task(native, pending["research_request_sha256"])


@pytest.mark.parametrize("kind", [
    "brain-direct-task-by-request", "brain-turn-by-request", "brain-turn-observations",
    "brain-r2-results", "brain-production-packages", "brain-r3-results",
])
def test_direct_kind_reparse_or_symlink_rejected_before_outside_write(direct, tmp_path, kind):
    import os
    import stat
    import subprocess
    owner, key, store, _, _ = direct
    if kind != "brain-direct-task-by-request":
        task = m.register_a03_direct_task(owner, key)
        transfer = _transfer(tmp_path, _body(task))
    outside = tmp_path / "outside-owner"
    outside.mkdir()
    sentinel = outside / "sentinel.bin"
    sentinel.write_bytes(b"untouched")
    store.root.mkdir(parents=True, exist_ok=True)
    link = store.root / kind
    assert not link.exists()

    def is_test_junction():
        # Python 3.11 (Windows CI) has no Path.is_junction(). Verify the
        # actual mount-point reparse tag without following the target.
        try:
            info = link.lstat()
        except FileNotFoundError:
            return False
        return bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT)

    if os.name == "nt":
        # Junctions generally need no symlink privilege. The fixture creates
        # one exact directory link; it never touches any production tree.
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "New-Item -ItemType Junction -Path $env:S2_TEST_LINK -Target $env:S2_TEST_TARGET | Out-Null"],
            env={**os.environ, "S2_TEST_LINK": str(link), "S2_TEST_TARGET": str(outside)},
            capture_output=True, text=True)
        if completed.returncode != 0 or not is_test_junction():
            pytest.skip("filesystem does not support test junctions")
    else:
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("filesystem does not support symlinks")
    try:
        info = link.lstat()
        assert stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024))
        with pytest.raises(ValueError, match="PATH_LINK_NOT_ALLOWED"):
            if kind == "brain-direct-task-by-request":
                m.register_a03_direct_task(owner, key)
            else:
                m.accept_a03_direct_result(owner, key, **transfer)
        assert set(outside.iterdir()) == {sentinel}
        assert sentinel.read_bytes() == b"untouched"
    finally:
        # Remove the link itself only, never recursively remove its target.
        if os.name == "nt":
            assert is_test_junction()
            link.rmdir()
        else:
            assert link.is_symlink()
            link.unlink()


def test_direct_max_escaped_stop_preserves_original_beyond_contract_envelope(direct, tmp_path):
    from ai_commerce.core.provenance import canonical_bytes as artifact_bytes
    from ai_commerce.creative.brain_aggregate import direct_a03_observation, parse_aggregate_r2
    from ai_commerce.production_orchestration.contracts import canonical_bytes
    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    body = _body(task)
    body.update(outcome="STOP", r2={"reason": "x"}, r3=None)
    fixed = len(wire(body)) - 1
    remaining = 65535 - fixed
    assert remaining > 0
    body["r2"]["reason"] = chr(92) * (remaining // 2) + ("x" if remaining % 2 else "")
    raw = wire(body)
    assert len(raw) == 65535
    assert parse_aggregate_r2(raw, **direct_a03_inputs(task)).outcome == "STOP"
    observation = direct_a03_observation(task, raw)
    encoded = artifact_bytes(observation)
    assert len(encoded) > 131072
    with pytest.raises(OrchestrationError, match="DOCUMENT_TOO_LARGE"):
        canonical_bytes(observation)  # Public detached contract bound remains intact.
    transfer = _transfer(tmp_path, body)
    accepted = m.accept_a03_direct_result(owner, key, **transfer)
    assert accepted.status == "STOP" and accepted.r2_sha256 is not None
    assert accepted.package_sha256 is None and accepted.r3_sha256 is None
    assert accepted.observation_sha256 == bytes_digest(encoded)
    assert store._path("brain-turn-observations", accepted.observation_sha256).read_bytes() == encoded
    assert m.resume_a03_direct_result(owner, key) == accepted
    assert m.accept_a03_direct_result(owner, key, **transfer) == accepted
    status, checked, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "HOLD_A04_DIRECT_PACKAGE_UNVERIFIED" and checked == accepted and receipt is None


def test_direct_a03_registered_task_prepares_exact_pinned_method_and_readiness(direct, tmp_path, monkeypatch):
    """Synthetic owner composition, no provider invocation, Wake or generation."""
    import json
    from ai_commerce.core.provenance import canonical_bytes
    from ai_commerce.production_orchestration.method_snapshot import (
        STAGES, a03_owner_template, prepare, sha,
    )
    owner, key, store, scope, req = direct
    task = m.register_a03_direct_task(owner, key)
    assert task == m.register_a03_direct_task(owner, key)
    # Pins are fixture-known method documents independent from the task/body.
    root = tmp_path / "pinned-creative-skills"
    template = a03_owner_template()
    docs = []
    for skill in STAGES["A03.R2_R3"]:
        path = root / skill / "SKILL.md"
        path.parent.mkdir(parents=True)
        method = ("---\nname: " + skill + "\n---\nSynthetic method only.\n").encode("utf-8")
        path.write_bytes(method)
        docs.append(dict(skill_id=skill, relative_path="SKILL.md", sha256=sha(method)))
    raw_request = canonical_bytes(task["request"])
    assert sha(raw_request) == task["request_sha256"]
    pins = dict(schema_version="MethodPins.v1", stage="A03.R2_R3", skill_release="1.25.0",
                source_sha=req["source_sha"], owner_template_sha256=sha(template), documents=docs)
    args = dict(pins=pins, skill_root=root, request_bytes=raw_request,
                expected_request_sha256=task["request_sha256"], expected_source_sha=req["source_sha"],
                task_binding_id=task["direct_binding_sha256"], owner_template=template)
    before = {p.relative_to(tmp_path).as_posix(): sha(p.read_bytes())
              for p in tmp_path.rglob("*") if p.is_file()}
    prepared = prepare(**args)
    assert prepared == prepare(**args)
    assert before == {p.relative_to(tmp_path).as_posix(): sha(p.read_bytes())
                     for p in tmp_path.rglob("*") if p.is_file()}
    assert prepared["status"] == "PREPARED"
    snapshot = prepared["snapshot"]
    assert snapshot["request_sha256"] == task["request_sha256"]
    assert snapshot["task_binding_id"] == task["direct_binding_sha256"]
    assert snapshot["binding_kind"] == "DIRECT_TASK_ONLY"
    assert prepared["snapshot_sha256"] == sha(canonical_bytes(snapshot))
    frame = json.loads(prepared["prompt"].splitlines()[-1])
    assert frame["task"] == task["request"]
    assert frame["task_binding_id"] == task["direct_binding_sha256"]
    assert frame["request_sha256"] == task["request_sha256"]
    assert "native" not in frame and "reservation_id" not in frame
    # Simulate exact structured output shaped by this prepared frame. No model.
    body = _body(task)
    body["reservation_id"] = frame["task_binding_id"]
    body["request_sha256"] = frame["request_sha256"]
    body["correlation_id"] = frame["task"]["correlation_id"]
    response = _transfer(tmp_path, body)
    result = m.accept_a03_direct_result(owner, key, **response)
    assert result.status == "R2_R3_DIRECT_OUTPUT_VERIFIED"
    assert m.resume_a03_direct_result(owner, key) == result

    def no_write(*args, **kwargs):
        pytest.fail("readiness must not write or dispatch")
    monkeypatch.setattr(CreativeSidecarStore, "_save", no_write)
    monkeypatch.setattr(ProductionPipelineOrchestrator, "_database", no_write)
    monkeypatch.setattr(ProductionPipelineOrchestrator, "dispatch_local", no_write)
    status, checked, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and checked == result
    assert receipt["request_sha256"] == snapshot["request_sha256"]
    assert receipt["direct_binding_sha256"] == snapshot["task_binding_id"]
    assert receipt["response_sha256"] == response["response_sha256"]
    assert receipt["package_sha256"] == result.package_sha256
    assert receipt["native_transport"] == "NOT_VERIFIED"
    assert receipt["a04_invoked"] is False and receipt["media_execution"] == "NOT_ATTEMPTED"
def test_legacy_direct_cable_assumption_readback_keeps_old_brief():
    from ai_commerce.production_orchestration.orchestrator import (
        _DIRECT_RESEARCH_REGISTERED, _direct_owner_assumption_body,
    )
    registration = {"schema_version": _DIRECT_RESEARCH_REGISTERED,
                    "request": {"locale": "vi-VN", "market": "VN", "topic": None},
                    "request_sha256": "1" * 64, "journey_id": "historic", "cycle_id": "direct",
                    "job_id": "historic-cable", "source_sha": "3" * 40, "authorization_ref": "historic"}
    expected = _direct_owner_assumption_body(registration, product="generic-cable-clip")
    registration["request"]["topic"] = "owner-assumption:generic-cable-clip"
    assert _direct_owner_assumption_body(registration, product="generic-cable-clip") == expected
    registration["request"]["topic"] = "owner-assumption:another-product"
    with pytest.raises(OrchestrationError):
        _direct_owner_assumption_body(registration, product="generic-cable-clip")
    assert _direct_owner_assumption_body(registration, product="generic-cable-clip",
                                        legacy_readback=True) == expected


@pytest.mark.parametrize("product,topic", [
    ("generic-cable-clip", None),
    ("Logitech M185 (photographed legacy emblem variant)", "owner-assumption:Logitech M185 (photographed legacy emblem variant)"),
])
def test_direct_owner_assumption_fresh_no_m00_native_or_factual_claim(tmp_path, monkeypatch, product, topic):
    from ai_commerce.production_orchestration.contracts import LocalAuthorization
    from ai_commerce.opportunity.bridge.cli import run_automation
    from ai_commerce.production_orchestration.journey_index import inspect_journey
    source = "3" * 40
    grant = LocalAuthorization(journey_id="journey:assumed", cycle_id="direct", job_id="assumed-cable",
                               source_sha=source, authorization_ref="fixture-owner-approval")
    root, state = tmp_path / "prod", tmp_path / "a10"
    effects = ("IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF")
    owner = ProductionPipelineOrchestrator(state_dir=root, source_sha=source, local_authorization=grant)
    request = dict(schema_version="A10ResearchRequest.v1", job_id=grant.job_id, source_sha=source,
                   objective="Provisional creative intake only", market="VN", locale="vi-VN",
                   as_of="2026-12-14T00:00:00Z", lookback_days=30, topic=topic, allowed_effects=list(effects))
    pending = run_automation(request, base_dir=state, source_sha=source, state_dir=state,
                             mode="brain-research", permissions=effects, production=owner, direct_research=True)
    key = pending["research_request_sha256"]
    with pytest.raises(OrchestrationError):
        owner.select_direct_owner_assumption(key, product="unapproved")
    if topic is not None:
        with pytest.raises(OrchestrationError):
            owner.select_direct_owner_assumption(key, product="generic-cable-clip")
    wrong = ProductionPipelineOrchestrator(state_dir=root, source_sha=source,
                                          local_authorization=replace(grant, authorization_ref="wrong"))
    with pytest.raises(OrchestrationError):
        wrong.select_direct_owner_assumption(key, product=product)
    orphan = state / grant.job_id / "research_response.json"
    orphan.write_bytes(b"original uncertain response")
    with pytest.raises(OrchestrationError, match="A10_DIRECT_ASSUMPTION_M00_OCCUPIED"):
        owner.select_direct_owner_assumption(key, product=product)
    orphan.unlink()
    result = owner.select_direct_owner_assumption(key, product=product)
    assert result.status == "SUCCESS"
    assert owner.select_direct_owner_assumption(key, product=product).status == "SUCCESS"
    assert owner.inspect_a10_research(key) is None
    assert owner.resume_local() == ()
    with pytest.raises(OrchestrationError):
        owner.dispatch_local(result.completed.spec.idempotency_key)
    scope = dict(state_dir=root, a10_state_dir=state, authorization_ref=grant.authorization_ref)
    assert discover_a03_brain_intakes(**scope, source_sha=source, request_not_before=request["as_of"]) == ()
    task = m.register_a03_direct_task(owner, key)
    assert task["request"]["selection_provenance"] == "OWNER_ASSUMPTION"
    assert "a10_receipt_sha256" not in task and "a10_assumption_sha256" in task
    body = make()
    inputs = direct_a03_inputs(task)
    body.update({k: inputs[k] for k in ("request_sha256", "reservation_id", "correlation_id")})
    assert inputs["authorized_source_refs"] == []
    for draft in body["r2"]["explore"]:
        draft["source_refs"] = []
    body["r3"]["evidence_refs"] = []
    body["r3"]["production_spec"]["attributions"] = []
    result = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    assert result.status == "R2_R3_DIRECT_OUTPUT_VERIFIED"
    status, _, readiness = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED"
    assert readiness["selection_provenance"] == "OWNER_ASSUMPTION" and readiness["a04_invoked"] is False
    assert "a10_receipt_sha256" not in readiness
    if topic is not None:
        assert product in task["request"]["brief"]["objective"]
        assert "cable clip" not in task["request"]["brief"]["prompt"]
        assert task["request"]["evidence_refs"] == []

    projection = inspect_journey(**scope, request_sha256=key, job_id=grant.job_id, direct_research=True)
    assert projection["selection_provenance"] == "OWNER_ASSUMPTION"
    assert projection["stages"]["M00"]["market_research_pass"] == "NOT_ESTABLISHED"
    assert projection["a03"]["R3"] == "DIRECT_READBACK_VERIFIED"
    path, sha, _ = _m00_direct_write(tmp_path, key)
    with pytest.raises(OrchestrationError, match="A10_OWNER_ASSUMPTION_ALREADY_SELECTED"):
        owner.accept_a10_direct_research_result(key, response_path=path, response_sha256=sha)
    assert owner.inspect_a10_research(key) is None

    # Continue the same committed assumption through the real local FFmpeg preview
    # and offline A08 handoff; only the scene images and upstream response are fixtures.
    from ai_commerce.e2e.a03_package_bridge import run_package, verify_package, E01Error
    from ai_commerce.distribution.a03_assisted import export_a03_package, inspect_a03_package
    from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
    from test_a06_e01 import png
    import json

    store = CreativeSidecarStore(CreativeStore(root / "creative"))
    package = store._path("brain-production-packages", result.package_sha256)
    raw = package.read_bytes()
    package_body = json.loads(raw)
    assert package_body["selection_provenance"] == "OWNER_ASSUMPTION"
    assert package_body["native_transport"] == "NOT_VERIFIED" and package_body["evidence_refs"] == []
    assets = {}
    for i, scene in enumerate(package_body["spec"]["scenes"]):
        path = tmp_path / f"assumption-preview-{i}.png"
        path.write_bytes(png(11 + i * 40))
        assets[scene["scene_id"]] = {"path": str(path), "asset_origin": "SYNTHETIC_FIXTURE"}
    out = tmp_path / "local-preview"
    with pytest.raises(E01Error, match="PACKAGE_DIRECT_READINESS_UNVERIFIED"):
        run_package(package, assets, out, width=64, height=96, silence=False)
    assert not out.exists()
    with pytest.raises(E01Error, match="PACKAGE_DIRECT_READINESS_UNVERIFIED"):
        run_package(package, assets, out, width=64, height=96, silence=False,
                    direct_owner=wrong, direct_a10_request_sha256=key)
    assert not out.exists()
    preview = run_package(package, assets, out, width=64, height=96, silence=False,
                          direct_owner=owner, direct_a10_request_sha256=key)
    assert preview["selection_provenance"] == "OWNER_ASSUMPTION"
    assert preview["direct_readiness_sha256"] == sha256_bytes(canonical_bytes(readiness))
    assert preview["provenance_mode"] == "LOCAL_MARK_D_TRANSFER"
    assert preview["ffprobe_full_decode"] is True and preview["audio_mode"] == "NO_AUDIO_TRACK"
    assert preview["generation_performed"] is preview["native_witness_reverified"] is False
    assert preview["factual_status"] == "UNVERIFIED" and preview["rights_status"] == "UNKNOWN"
    assert preview == verify_package(out, direct_owner=owner)
    with pytest.raises(E01Error, match="PACKAGE_DIRECT_READINESS_UNVERIFIED"):
        verify_package(out)
    exported = tmp_path / "offline-export"
    distribution = export_a03_package(out, exported, channel="tiktok", direct_owner=owner)
    assert distribution["selection_provenance"] == "OWNER_ASSUMPTION"
    assert distribution["publication_status"] == "NOT_ATTEMPTED"
    assert distribution["generation_performed"] is False and distribution["capability"]["decision"] == "UNKNOWN"
    assert inspect_a03_package(exported, source=out, direct_owner=owner) == distribution
    assert inspect_a03_package(exported)["inspection"]["scope"] == "BYTE_INTEGRITY_ONLY"
    assert owner.inspect_a10_research(key) is None
    assert owner.resume_local() == ()
    package.write_bytes(raw + b" ")
    with pytest.raises(E01Error, match="PACKAGE_DIRECT_READINESS_UNVERIFIED"):
        verify_package(out, direct_owner=owner)


@pytest.mark.parametrize("scene_id,question,action,lighting,note,check", [
    ("s1", "Where does the first drop land?", "Hold the reflection as the first ring expands.",
     "Raking amber light crosses the ripple then recedes.", "Stay silent through first contact.",
     "Locate impact and follow one complete ring before the reflection fades."),
    ("s2", "When is the wind gone?", "Settle the pan as the last ripples leave the lamp reflection.",
     "Keep a narrow reflected highlight visible until still.", "Wait for stillness before voiceover.",
     "Track the same highlight through the last distortion into a steady reflection."),
])
def test_scene_study_direct_consumer(direct, tmp_path, scene_id, question, action, lighting, note, check):
    from ai_commerce.creative.brain_aggregate import SceneStudy
    from ai_commerce.creative.models import ProductionPackageSpec

    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    choice = dict(lesson="AC5-01.v1", question=question)
    # A specular highlight cannot show a thumb driving the wheel or a column shift.
    assert SceneStudy.select(task, lesson=choice["lesson"], question="MX Master 3S hand demo?",
                             fit_reason=None) is None
    study = SceneStudy.select(task, **choice, fit_reason="A changing reflection can reveal the event.")
    body = _body(task)
    baseline = wire(body)
    plan = body["r3"]["production_spec"]
    before = ProductionPackageSpec.from_dict(plan)
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"].append(study.rationale)
    notes = {"s1": "Watch the impact.", "s2": "Retain the reflection.", scene_id: check}

    def preflight():
        return study.preflight(task, baseline=baseline, candidate=wire(body),
                               scene_id=scene_id, critique=lambda spec: notes)

    with pytest.raises(CreativeValidationError, match="unchanged"):
        preflight()
    next(s for s in plan["scenes"] if s["scene_id"] == scene_id).update(action=action, lighting=lighting)
    next(s for s in plan["script"] if s["scene_id"] == scene_id)["delivery_notes"] = note
    with pytest.raises(CreativeValidationError, match="new scene check"):
        preflight()
    plan["qa_expectations"].append(dict(check_id="study", target="scene:" + scene_id,
        criterion=check, verification_method="Compare entry, event and exit PTS on the actual cut.",
        claim_authority="HYPOTHESIS", verification_status="UNVERIFIED"))
    scene = next(s for s in plan["scenes"] if s["scene_id"] == scene_id)
    line = next(s for s in plan["script"] if s["scene_id"] == scene_id)
    old = next(s for s in before.scenes if s.scene_id == scene_id)
    old_line = next(s for s in before.script if s.scene_id == scene_id)
    scene.update(action="  " + old.action.upper(), lighting=old.lighting)
    with pytest.raises(CreativeValidationError, match="unchanged"):
        preflight()
    scene.update(action=action, lighting=lighting)
    line["delivery_notes"] = old_line.delivery_notes.replace(" ", "  ")
    with pytest.raises(CreativeValidationError, match="unchanged"):
        preflight()
    line["delivery_notes"] = note
    review = preflight()
    assert review(before) is None
    with pytest.raises(CreativeValidationError, match="task changed"):
        study.preflight({**task, "authorization_ref": "different"}, baseline=baseline,
                        candidate=wire(body), scene_id=scene_id, critique=lambda spec: notes)
    assert m.inspect_a04_direct_readiness(owner, key)[2] is None
    result = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    status, readback, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == result
    assert not receipt["a04_invoked"] and receipt["package_sha256"] == result.package_sha256
    package = store._read("brain-production-packages", receipt["package_sha256"])
    assert package["r2_receipt_sha256"] == result.r2_sha256
    assert study.rationale in package["hypotheses"] and package["spec"] == plan
    actual = ProductionPackageSpec.from_dict(package["spec"])
    assert review(actual)[scene_id] == check
    decline = study.preflight(task, baseline=baseline, candidate=wire(body),
                              scene_id=scene_id, critique=lambda spec: None)
    assert decline(actual) is None


@pytest.mark.parametrize("setup,distraction,cleared,reaction,ending", [
    ("Thợ bánh chờ chuông cạnh khay trống", "Một tay nhấc chuông khỏi bàn",
     "Chuông đã ra khỏi hình, ngón tay còn giơ", "Ngón tay nhấn vào khoảng trống rồi khựng lại sát bàn", "Ngón tay dừng sát mặt bàn"),
    ("Thủ môn tí hon bằng giấy trước khung thành", "Quả bóng lăn ra ngoài biên phải",
     "Bóng đã ra khỏi hình, thủ môn còn đứng", "Tay kéo cần cho thủ môn đổ về phía ngược lại", "Thủ môn nằm bên trái"),
])
@pytest.mark.parametrize("mode", ["clean", "short", "blend", "reset", "late", "stale", "lead", "note", "qa", "ending", "stalled"])
def test_after_exit(direct, tmp_path, setup, distraction, cleared, reaction, ending, mode):
    from ai_commerce.creative.brain_aggregate import SceneStudy
    from ai_commerce.creative.models import ProductionPackageSpec
    from ai_commerce.production_orchestration import direct_local_lifecycle as lane
    from test_a03_upgrade_v11 import production_spec_payload
    from test_direct_local_lifecycle import q2_fixture

    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    question = "Vật đã đi rồi, ai vẫn diễn tiếp?"
    study = SceneStudy.select(task, lesson="AC5-27.v1", question=question,
                              fit_reason="Phản ứng muộn là câu trả lời bằng hình")
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    for draft, option in zip(body["r2"]["explore"], ("Giữ người", "Bám vật")):
        draft.update(title=option, premise=question, visual_direction=option)
    body["r2"]["critique"][0]["text"] = "Có thể hụt nhịp nếu cắt lúc vật đi"
    body["r2"]["critique"][1]["text"] = "Bám vật sẽ mất phản ứng"
    body["r2"]["select"]["rationale"] = "Giữ tư thế chờ"
    body["r2"]["develop"]["edits"] = {"title": question}
    plan = production_spec_payload(silent=True).to_dict()
    plan.update(narrative_intention=question, visual_style="Tả thực", lighting_direction="Sáng xiên",
                physics_invariants=["Giữ mặt bàn"], temporal_invariants=["Giữ trục"], creative_freedoms=["Màu nền"])
    first, tail = plan["scenes"]
    for shot in (first, tail):
        shot.update(visual_style="Tả thực", lighting="Sáng xiên", camera=dict(framing="Vừa", lens="50mm", movement="Tĩnh"))
    first.update(duration_seconds=2, state_s0=setup, action=distraction, state_s1=cleared)
    tail.update(duration_seconds=0.75, state_s0=cleared, action="Giữ tư thế chờ", state_s1=cleared + ", vẫn chờ")
    plan["transitions"][0].update(kind="cut", notes="Giữ cùng trục")
    plan["script"][0]["delivery_notes"] = cleared
    plan["script"][1]["delivery_notes"] = "Chờ"
    plan["qa_expectations"][0].update(criterion=cleared, verification_method="Kiểm lúc vật rời", claim_authority="HYPOTHESIS")
    body["r3"].update(production_spec=plan, hypotheses=["Tư thế chờ đủ rõ"])
    baseline = wire(body)
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"] = [study.rationale]
    tail.update(action=reaction, state_s1=ending)
    plan["script"][1]["delivery_notes"] = reaction
    plan["qa_expectations"].append(dict(check_id="exit", target="scene:s2", criterion=reaction,
        verification_method="Đếm phản ứng liên tục từ khi vật rời", claim_authority="HYPOTHESIS", verification_status="UNVERIFIED"))
    notes = {"s1": cleared, "s2": reaction}
    if mode == "short":
        tail["duration_seconds"] = 0.5
    elif mode == "blend":
        plan["transitions"][0]["kind"] = "dissolve"
    elif mode == "reset":
        tail["state_s0"] = setup
    elif mode == "stalled":
        first["action"] = "Vật đi được nửa đường rồi dừng lại"
    elif mode == "ending":
        tail["state_s1"] = setup
    elif mode == "late":
        first["state_s1"] = "Vật vẫn còn một phần trong hình"
    elif mode == "stale":
        plan["script"][1]["delivery_notes"] = "Chờ thêm"
    elif mode == "lead":
        notes["s1"] = setup
    elif mode == "note":
        notes["s2"] = cleared
    elif mode == "qa":
        plan["qa_expectations"][-1]["criterion"] = "Đúng màu nền"
    spec = ProductionPackageSpec.from_dict(plan)
    plain = study.preflight(task, baseline=baseline, candidate=wire(body), scene_id="s2", critique=lambda _: notes)
    assert plain(spec) == notes
    review = study.after_exit(plain, scene_id="s2", departure=distraction, cleared=cleared,
                              reaction=reaction, ending=ending, minimum_seconds=0.75)
    assert review(spec) == (notes if mode == "clean" else None)
    accepted = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    status, readback, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == accepted
    assert not receipt["a04_invoked"] and receipt["package_sha256"] == accepted.package_sha256
    package = store._read("brain-production-packages", accepted.package_sha256)
    assert package["r2_receipt_sha256"] == accepted.r2_sha256 and study.rationale in package["hypotheses"]
    loaded = ProductionPackageSpec.from_dict(package["spec"])
    assert loaded == spec
    report = q2_fixture(owner, key, loaded, setup, mode="EDITORIAL_REVEAL")
    report["scene_notes"] = notes
    critic = study.with_q2(review, report=report, objective_mode="EDITORIAL_REVEAL", scene_id="s2")

    class InputObserved(Exception):
        pass

    seen = []

    def observe(scene, lines, note, folder):
        seen.append(scene.scene_id)
        assert note == notes[scene.scene_id] and lines == (spec.script[scene.order - 1],)
        if scene.scene_id == "s2":
            assert seen == ["s1", "s2"] and lines[0].delivery_notes == reaction
            assert [s["start_frame"] for s in lane.bridge._timeline(loaded, 24)] == [0, 48]
            raise InputObserved
        return {"path": str(folder / "unused.png")}

    grants = tuple(replace(owner._grant(), route_id=route) for route in lane.ROUTES)
    with pytest.raises(InputObserved if mode == "clean" else OrchestrationError,
                       match=None if mode == "clean" else "DIRECT_SCRIPT_REVISE"):
        lane.run_direct_local_lifecycle(owner, key, grants=grants, width=720, height=1280, fps=24,
                                        critique=critic, build_scene=observe)
    if mode != "clean":
        assert not seen and not (lane._root(owner, key) / "scenes").exists()


def test_direct_exit_runs():
    from ai_commerce.creative.brain_aggregate import direct_exit_runs

    p = [True, False, False, False, True, False]
    assert direct_exit_runs(p, [False, True, True, False, False, True]) == ((1, 2, False), (5, 1, True))
    assert direct_exit_runs(p, [False, True, False, True, False, True]) == ((1, 1, False), (5, 1, True))
    assert direct_exit_runs(p, [False, True, None, True, False, False]) == ((1, 1, True), (5, 0, False))
    assert direct_exit_runs([True, None, False], [False, True, True]) == ()
    for bad in ([True], [1, False], ["yes", None]):
        with pytest.raises(CreativeValidationError):
            direct_exit_runs(bad, [True, False])


@pytest.mark.parametrize("setup,place,anchor,add,both", [
    ("Hai lỗ trống trên bảng", "Tay cắm chốt đỏ bên trái", "Chốt đỏ đứng trong lỗ trái",
     "Tay cắm chốt xanh bên phải", "Chốt đỏ bên trái và chốt xanh bên phải cùng hiện rõ"),
    ("Hai ô trắng trên phiếu", "Tay đóng dấu tròn vào ô trên", "Dấu tròn nằm trong ô trên",
     "Tay đóng dấu vuông vào ô dưới", "Dấu tròn ở trên và dấu vuông ở dưới cùng hiện rõ"),
])
@pytest.mark.parametrize("mode", ["control", "clean", "origin", "payoff", "reset", "blend", "qa", "crop", "swap", "note", "erase",
                                  "irrelevant", "wrong_end", "misdirect"])
def test_retained_result(direct, tmp_path, setup, place, anchor, add, both, mode):
    from copy import deepcopy

    from ai_commerce.creative.brain_aggregate import SceneStudy
    from ai_commerce.creative.models import ProductionPackageSpec
    from ai_commerce.production_orchestration import direct_local_lifecycle as lane
    from test_a03_upgrade_v11 import production_spec_payload
    from test_direct_local_lifecycle import q2_fixture

    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    question = "Khi làm lần thứ hai, dấu vết lần đầu còn ở đâu?"
    study = SceneStudy.select(task, lesson="AC5-28.v1", question=question,
                              fit_reason="Hai kết quả phải kiểm đếm được trong cùng khung")
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    for draft, option in zip(body["r2"]["explore"], ("Theo thao tác", "Chỉ xem thành phẩm")):
        draft.update(title=option, premise=question, visual_direction=option)
    body["r2"]["critique"][0]["text"] = "Cận quá làm mất mốc đầu"
    body["r2"]["critique"][1]["text"] = "Thiếu động tác tạo kết quả"
    body["r2"]["select"]["rationale"] = "Ưu tiên xem gần thao tác thứ hai"
    body["r2"]["develop"]["edits"] = {"title": question}
    plan = production_spec_payload(silent=True).to_dict()
    plan.update(narrative_intention=question, visual_style="Tả thực", lighting_direction="Sáng xiên",
                physics_invariants=["Cố định mặt bàn"], temporal_invariants=["Giữ trục"], creative_freedoms=["Màu nền"])
    first, tail = plan["scenes"]
    wide = dict(framing="Thấy cả hai vị trí", lens="50mm", movement="Tĩnh")
    tight = dict(wide, framing="Chỉ thấy vị trí thứ hai")
    for shot in (first, tail):
        shot.update(visual_style="Tả thực", lighting="Sáng xiên", duration_seconds=1.5)
    first.update(state_s0=setup, action=place, state_s1=anchor, camera=wide)
    tail.update(state_s0=anchor, action=add, state_s1=both, camera=tight)
    plan["transitions"][0].update(kind="cut", notes="Giữ trục")
    plan["script"][0]["delivery_notes"] = anchor
    plan["script"][1]["delivery_notes"] = "Theo sát tay"
    plan["qa_expectations"][0].update(criterion=anchor, verification_method="Kiểm vị trí đầu", claim_authority="HYPOTHESIS")
    body["r3"].update(production_spec=plan, hypotheses=["Cận tay giúp hiểu thao tác"])
    original = deepcopy(body)
    baseline = wire(original)
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"] = [study.rationale]
    tail.update(camera=wide)
    plan["script"][1]["delivery_notes"] = both
    plan["qa_expectations"].append(dict(check_id="retain", target="scene:s2", criterion=both,
        verification_method="Theo vị trí đầu suốt động tác sau", claim_authority="HYPOTHESIS", verification_status="UNVERIFIED"))
    notes = {"s1": anchor, "s2": both}
    if mode == "reset":
        tail["state_s0"] = setup
    elif mode == "blend":
        plan["transitions"][0]["kind"] = "dissolve"
    elif mode == "qa":
        plan["qa_expectations"].pop(0)
    elif mode == "crop":
        tail["camera"] = dict(tight, movement="Lia theo tay")
    elif mode == "swap":
        tail["action"] = place
    elif mode == "note":
        plan["script"][1]["delivery_notes"] = "Bỏ vị trí đầu"
    elif mode == "erase":
        tail["state_s1"] = "Chỉ còn vật thứ hai"
    elif mode == "irrelevant":
        plan["qa_expectations"][0]["criterion"] = "Kiểm tra cỡ chữ"
    elif mode == "wrong_end":
        plan["qa_expectations"][-1]["criterion"] = "Giữ màu nền"
    elif mode == "misdirect":
        notes["s1"] = "Theo sát tay"

    def check(candidate):
        a, b = candidate.scenes
        # The brief owner still judges the actions and the establishing view.
        if a.action == place and b.action == add and a.camera.to_dict() == wide:
            return notes
        return None

    spec = ProductionPackageSpec.from_dict(plan)
    review = study.preflight(task, baseline=baseline, candidate=wire(body), scene_id="s2", critique=check)
    if mode == "clean":
        for keep_closeup in (True, False):
            ablated = deepcopy(body)
            variant = ablated["r3"]["production_spec"]
            if keep_closeup:
                variant["scenes"][1]["camera"] = tight
            else:
                variant["script"][1]["delivery_notes"] = "Theo sát tay"
            with pytest.raises(CreativeValidationError, match="study scene or script unchanged"):
                study.preflight(task, baseline=baseline, candidate=wire(ablated), scene_id="s2", critique=check)
    # One accepted answer per isolated task, even in the unmodified control arm.
    control = mode == "control"
    if control:
        body = original
        spec = ProductionPackageSpec.from_dict(body["r3"]["production_spec"])
        assert review(spec) is None
        notes = {"s1": anchor, "s2": "Theo sát tay"}

        def control_review(candidate):
            return notes if candidate == spec else None

        review = control_review

    accepted = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    status, readback, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == accepted
    assert not receipt["a04_invoked"] and receipt["package_sha256"] == accepted.package_sha256
    package = store._read("brain-production-packages", accepted.package_sha256)
    assert package["r2_receipt_sha256"] == accepted.r2_sha256
    assert (study.rationale in package["hypotheses"]) == (not control)
    loaded = ProductionPackageSpec.from_dict(package["spec"])
    assert loaded == spec
    report = q2_fixture(owner, key, loaded, setup, mode="ACTION_LED")
    report["scene_notes"] = notes
    if mode in ("origin", "payoff"):
        report["criteria"]["objective_action_or_information_payoff"]["scene_refs"] = ["s2" if mode == "origin" else "s1"]
    options = dict(report=report, objective_mode="ACTION_LED", scene_id="s2")
    if mode not in ("payoff", "swap"):
        assert study.with_q2(review, **options)(loaded) == report
    critic = study.with_q2(review, carry_from="s1", **options)
    assert critic(loaded) == (report if mode == "clean" else None)
    if control:
        critic = study.with_q2(review, **options)
    reaches_builder = control or mode == "clean"

    class InputObserved(Exception):
        pass

    seen = []

    def observe(scene, lines, note, folder):
        seen.append(scene.scene_id)
        assert note == notes[scene.scene_id] and lines == (spec.script[scene.order - 1],)
        if scene.scene_id == "s2":
            assert seen == ["s1", "s2"] and lines[0].delivery_notes == notes["s2"]
            assert scene.camera.to_dict() == (tight if control else wide)
            assert [s["start_frame"] for s in lane.bridge._timeline(loaded, 24)] == [0, 36]
            raise InputObserved
        return {"path": str(folder / "unused.png")}

    grants = tuple(replace(owner._grant(), route_id=route) for route in lane.ROUTES)
    with pytest.raises(InputObserved if reaches_builder else OrchestrationError,
                       match=None if reaches_builder else "DIRECT_SCRIPT_REVISE"):
        lane.run_direct_local_lifecycle(owner, key, grants=grants, width=720, height=1280, fps=24,
                                        critique=critic, build_scene=observe)
    if not reaches_builder:
        assert not seen and not (lane._root(owner, key) / "scenes").exists()


@pytest.mark.parametrize("prop,setup,push,edge,finish,result,view", [
    ("Thẻ có góc xanh", "Thẻ nằm ngoài hòm", "Tay đưa thẻ vào khe",
     "Góc xanh vừa qua mép khe", "Thẻ trượt xuống khay", "Thẻ nằm trên khay, góc xanh còn rõ", "Từ trong hòm nhìn về khe"),
    ("Dây có đầu vàng", "Dây nằm trước tấm gỗ", "Tay luồn dây qua lỗ",
     "Đầu vàng vừa nhô khỏi lỗ", "Tay kéo dây thêm một đoạn", "Đầu vàng thõng xuống sau tấm gỗ", "Từ sau tấm gỗ nhìn về lỗ"),
])
@pytest.mark.parametrize("mode", ["control", "clean", "origin", "payoff", "delivery", "veto", "bad_qa", "move", "alias", "wrong_note",
                                  "swap", "invariant", "time", "reset", "blend", "repeat", "lens", "origin_edit", "lost_qa"])
def test_reframed_event(direct, tmp_path, prop, setup, push, edge, finish, result, view, mode):
    from copy import deepcopy

    from ai_commerce.creative.brain_aggregate import SceneStudy
    from ai_commerce.creative.models import ProductionPackageSpec
    from test_a03_upgrade_v11 import production_spec_payload

    owner, key, _, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    question = "Qua mép khuất rồi, vật đi đâu?"
    study = SceneStudy.select(task, lesson="AC5-29.v1", question=question,
                              fit_reason="Mặt nhận bị che khi nhìn từ phía gửi")
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    for draft, option in zip(body["r2"]["explore"], ("Theo vật", "Chỉ quay tay")):
        draft.update(title=option, premise=question, visual_direction=option)
    body["r2"]["critique"][0]["text"] = "Cần giữ dấu nhận dạng qua hai phía"
    body["r2"]["critique"][1]["text"] = "Thiếu vị trí nhận"
    body["r2"]["select"]["rationale"] = "Giữ máy bên gửi"
    body["r2"]["develop"]["edits"] = {"title": question}
    plan = production_spec_payload(silent=True).to_dict()
    anchor = "obj:transfer"
    plan.update(narrative_intention=question, visual_style="Tả thực", lighting_direction="Sáng xiên",
                physics_invariants=["Không xuyên vật cản"], temporal_invariants=["Không lặp động tác"],
                creative_freedoms=["Màu nền"], identities=[
                    dict(identity_id=anchor, kind="OBJECT", description=prop, continuity_invariants=[prop]),
                    dict(identity_id="obj:edge", kind="OBJECT", description="Mép", continuity_invariants=["Mép thẳng"])])
    first, tail = plan["scenes"]
    outside = dict(framing="Phía gửi", lens="50mm", movement="Tĩnh")
    for shot in plan["scenes"]:
        shot.update(visual_style="Tả thực", lighting="Sáng xiên", duration_seconds=1.5,
                    identity_refs=[anchor, "obj:edge"], camera=outside.copy())
    first.update(state_s0=setup, action=push, state_s1=edge)
    tail.update(state_s0=edge, action=finish, state_s1=result)
    plan["transitions"][0].update(kind="cut", notes="Nối tại mép")
    plan["script"][0]["delivery_notes"] = edge
    plan["script"][1]["delivery_notes"] = "Giữ máy phía gửi"
    plan["qa_expectations"][0].update(criterion=edge, verification_method="Kiểm dấu ở mép", claim_authority="HYPOTHESIS")
    body["r3"].update(production_spec=plan, hypotheses=["Nhìn tay đủ hiểu vị trí nhận"])
    original = deepcopy(body)
    baseline = wire(original)
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"] = [study.rationale]
    tail["camera"]["framing"] = view
    plan["script"][1]["delivery_notes"] = view
    plan["qa_expectations"].append(dict(check_id="receive", target="scene:s2", criterion=result,
        verification_method="Theo cùng dấu qua mép", claim_authority="HYPOTHESIS", verification_status="UNVERIFIED"))
    notes = {"s1": edge, "s2": view}
    if mode == "swap":
        tail["identity_refs"] = ["obj:edge"]
    elif mode == "invariant":
        plan["identities"][0]["continuity_invariants"] = ["Đổi màu"]
    elif mode == "time":
        tail["duration_seconds"] = 2
    elif mode == "reset":
        tail["state_s0"] = setup
    elif mode == "blend":
        plan["transitions"][0]["kind"] = "dissolve"
    elif mode == "repeat":
        tail["action"] = push
    elif mode == "lens":
        tail["camera"] = dict(outside, lens="85mm")
    elif mode == "origin_edit":
        first["action"] = finish
    elif mode == "lost_qa":
        plan["qa_expectations"].pop(0)
    elif mode == "delivery":
        plan["script"][1]["delivery_notes"] = "Quay tay từ xa"
    elif mode == "bad_qa":
        plan["qa_expectations"][-1]["criterion"] = "Đúng màu nền"
    elif mode == "move":
        tail["camera"]["movement"] = "Lia"
    elif mode == "alias":
        tail["camera"]["framing"] = "Khung ngoài mới"
    elif mode == "wrong_note":
        notes["s2"] = "Bám theo tay"

    def check(spec):
        if mode == "veto":
            return None
        return notes

    args = dict(baseline=baseline, candidate=wire(body), scene_id="s2", critique=check)
    spec = ProductionPackageSpec.from_dict(plan)
    if mode in ("swap", "invariant", "time", "reset", "blend", "repeat", "lens", "origin_edit", "lost_qa",
                "delivery", "bad_qa", "move", "alias"):
        assert study.preflight(task, **args)(spec) == notes
        with pytest.raises(CreativeValidationError, match="reframe"):
            study.preflight(task, reframe_identity=anchor, **args)
        return
    review = study.preflight(task, reframe_identity=anchor, **args)
    plain = study.preflight(task, **args)
    expected = ("Phía gửi" if mode == "control" else view, anchor, edge)
    _observe_reframe(direct, tmp_path, study, original, body, notes, review, expected, mode, "ACTION_LED", plain)


def test_reframe_intent_is_optional_and_bound_to_the_choice():
    from ai_commerce.creative.brain_aggregate import ReframeIntent, SceneStudy
    from ai_commerce.creative.models import CameraSpec, IdentityContinuity

    choice = ReframeIntent("s2", IdentityContinuity("obj:a", "OBJECT", "Rèm", ("Tua",)),
                           CameraSpec("Cận tay", "50mm", "Tĩnh"), "Chờ", "Nắm", "Mềm", "Toàn sân", "Khép", "Vén", "Mở", 1.25)
    args = dict(lesson="AC5-31.v1", question="Ra mắt gì?")
    assert SceneStudy.select({}, **args, fit_reason=None, reframe=choice) is None
    plain = SceneStudy.select({}, **args, fit_reason="Thấy tỷ lệ")
    assert plain.rationale == "[AC5-31.v1] Ra mắt gì? — Thấy tỷ lệ"
    with pytest.raises(CreativeValidationError):
        SceneStudy.select({}, **args, fit_reason="Thấy tỷ lệ", reframe={})
    with pytest.raises(CreativeValidationError):
        replace(choice, reveal=" CẬN  TAY ")
    for invalid in (False, True, 0, -1, float("inf"), float("nan")):
        with pytest.raises(CreativeValidationError):
            replace(choice, minimum_seconds=invalid)
    pinned = replace(plain, reframe=choice)
    assert pinned.rationale != replace(pinned, reframe=replace(choice, minimum_seconds=1.5)).rationale


@pytest.mark.parametrize("prop,setup,action,edge,finish,result,opening,view", [
    ("Ruy băng chấm trắng", "Dải đỏ căng", "Hai lưỡi kéo tiến sát chấm trắng",
     "Kéo chạm cạnh chấm trắng", "Cắt một lần, hai đầu dải rủ xuống",
     "Lộ kệ chỉ có một lọ tiêu", "Cận kéo và chấm trắng", "Thấy cả kệ tiêu và hai đầu dải đỏ"),
    ("Màn có tua vàng", "Màn nhung khép", "Hai tay đeo găng nắm hai mép màn",
     "Hai mép còn chạm nhau ở tua vàng", "Hai tay vén màn sang hai bên",
     "Lộ chiếc bánh quy duy nhất trên đĩa", "Cận tay và tua vàng", "Thấy đĩa bánh giữa hai vạt màn"),
])
@pytest.mark.parametrize("mode", [
    "control", "clean", "origin", "payoff", "veto", "wrong_note",
    "synced", "early", "control_drift", "wrong_join", "wrong_result", "other_target", "other_identity",
    "origin_cue", "origin_note", "rebound", "block", "switch", "pan", "short", "spoiler", "lighting", "start_drift",
])
def test_planned_reframe(direct, tmp_path, prop, setup, action, edge, finish, result, opening, view, mode):
    from copy import deepcopy

    from ai_commerce.creative.brain_aggregate import ReframeIntent, SceneStudy
    from ai_commerce.creative.models import CameraSpec, IdentityContinuity, ProductionPackageSpec
    from test_a03_upgrade_v11 import production_spec_payload

    owner, key, _, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    question = "Màn ra mắt long trọng này dành cho thứ gì?"
    anchor = "obj:ceremony"
    intent = ReframeIntent(
        target="s1" if mode == "other_target" else "s2", identity=IdentityContinuity(anchor, "OBJECT", prop, (prop,)),
        opening=CameraSpec(opening, "50mm", "Tĩnh"), reveal=view, handoff=edge, action=finish, result=result,
        opening_state=setup, opening_action=action, lighting="Sáng xiên", minimum_seconds=1.25,
    )
    study = SceneStudy.select(task, lesson="AC5-31.v1", question=question, reframe=intent,
                              fit_reason=f"Giữ nghi thức rồi lộ quy mô thật. {opening} → {view}")
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    for draft, option in zip(body["r2"]["explore"], ("Theo nghi thức", "Cho thấy hết ngay")):
        draft.update(title=option, premise=question, visual_direction=option)
    body["r2"]["critique"][0]["text"] = "Đừng cắt mất dấu nối"
    body["r2"]["critique"][1]["text"] = "Đoán ra quá sớm"
    body["r2"]["select"]["rationale"] = "Giữ cận cảnh đến hết"
    body["r2"]["develop"]["edits"] = {"title": question}
    plan = production_spec_payload(silent=True).to_dict()
    plan.update(narrative_intention=question, visual_style="Trang trọng", lighting_direction="Sáng xiên",
                physics_invariants=["Vải rủ theo trọng lực"], temporal_invariants=["Không lặp hành động"],
                creative_freedoms=["Màu nền"], identities=[
                    dict(identity_id=anchor, kind="OBJECT", description=prop, continuity_invariants=[prop]),
                    dict(identity_id="obj:table", kind="OBJECT", description="Bàn", continuity_invariants=["Gỗ"])])
    first, tail = plan["scenes"]
    for shot in plan["scenes"]:
        shot.update(visual_style="Trang trọng", lighting="Sáng xiên", duration_seconds=1.5,
                    identity_refs=[anchor, "obj:table"], camera=dict(framing=opening, lens="50mm", movement="Tĩnh"))
    first.update(state_s0=setup, action=action, state_s1=edge)
    tail.update(state_s0=edge, action=finish, state_s1=result)
    plan["transitions"][0].update(kind="cut", notes="Giữ mốc trên vải")
    plan["script"][0]["delivery_notes"] = edge
    plan["script"][1]["delivery_notes"] = "Giữ cận"
    plan["qa_expectations"][0].update(criterion=edge, verification_method="Kiểm dấu", claim_authority="HYPOTHESIS")
    body["r3"].update(production_spec=plan, hypotheses=["Cận tay đủ rõ"])
    if mode == "start_drift":
        first["state_s0"] = "Sản phẩm lộ rõ ngay từ đầu"
    elif mode == "spoiler":
        first["action"] = "Đưa sản phẩm ra trước rồi giấu lại"
    elif mode == "lighting":
        tail["lighting"] = "Tắt hết đèn, nền đen không thấy sản phẩm"
    elif mode == "block":
        tail["action"] = "Tay vẫn che kín toàn bộ vật"
    elif mode == "switch":
        plan["identities"][0]["description"] = "Khăn không dấu"
    elif mode == "pan":
        first["camera"]["movement"] = tail["camera"]["movement"] = "Lia sang bức tường trống"
    elif mode == "short":
        tail["duration_seconds"] = 0.125
    elif mode == "origin_cue":
        plan["script"][0]["delivery_notes"] = "Cho thấy hết ngay"
    elif mode == "early":
        first["camera"]["framing"] = "Toàn cảnh đã lộ vật"
    elif mode == "wrong_join":
        first["state_s1"] = tail["state_s0"] = "Tay đã buông"
    elif mode == "wrong_result":
        tail["state_s1"] = "Chỉ thấy tay"
    original = deepcopy(body)
    if mode == "control_drift":
        original["r3"]["production_spec"]["scenes"][1]["camera"]["framing"] = "Chéo từ trên"
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"] = [study.rationale]
    cue = "Vẫn nhìn cận tay, không thấy vật" if mode == "synced" else view
    tail["camera"]["framing"] = plan["script"][1]["delivery_notes"] = cue
    plan["qa_expectations"].append(dict(check_id="context", target="scene:s2", criterion=tail["state_s1"],
        verification_method="Kiểm tỷ lệ và dấu cũ", claim_authority="HYPOTHESIS", verification_status="UNVERIFIED"))
    notes = {"s1": "Khác" if mode == "origin_note" else edge,
             "s2": "Sai góc" if mode == "wrong_note" else cue}

    def check(candidate):
        return None if mode == "veto" else notes

    args = dict(baseline=wire(original), candidate=wire(body), scene_id="s2", critique=check)
    spec = ProductionPackageSpec.from_dict(plan)
    if mode == "rebound":
        other = replace(study, reframe=replace(intent, reveal="Đổi góc sau R2"))
        with pytest.raises(CreativeValidationError, match="selection mismatch"):
            other.preflight(task, **args)
        return
    if mode in ("synced", "early", "control_drift", "wrong_join", "wrong_result", "other_target",
                "other_identity", "origin_cue", "block", "switch", "pan", "short", "spoiler", "lighting", "start_drift"):
        if mode == "other_identity":
            args["reframe_identity"] = "obj:table"
        loose = replace(study, reframe=None)
        alternative = deepcopy(body)
        alternative["r2"]["select"]["rationale"] = loose.rationale
        alternative["r3"]["hypotheses"] = [loose.rationale]
        assert loose.preflight(task, **dict(args, candidate=wire(alternative), reframe_identity=anchor))(spec) == notes
        with pytest.raises(CreativeValidationError, match="reframe"):
            study.preflight(task, **args)
        return
    review = study.preflight(task, **args)
    expected = (opening if mode == "control" else view, anchor, edge)
    _observe_reframe(direct, tmp_path, study, original, body, notes, review, expected, mode, "EDITORIAL_REVEAL")


def _observe_reframe(direct, tmp_path, study, original, body, notes, review, expected, mode, objective, plain=None):
    from ai_commerce.creative.models import ProductionPackageSpec
    from ai_commerce.production_orchestration import direct_local_lifecycle as lane
    from test_direct_local_lifecycle import q2_fixture

    owner, key, store, _, _ = direct
    framing, anchor, edge = expected
    spec = ProductionPackageSpec.from_dict(body["r3"]["production_spec"])
    # One accepted answer per isolated task, even in the unmodified control arm.
    control = mode == "control"
    if control:
        body = original
        spec = ProductionPackageSpec.from_dict(body["r3"]["production_spec"])
        assert review(spec) is None
        notes = {"s1": edge, "s2": spec.script[1].delivery_notes}

        def control_review(candidate):
            return notes if candidate == spec else None

        review = control_review

    accepted = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    status, readback, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == accepted
    assert not receipt["a04_invoked"] and receipt["package_sha256"] == accepted.package_sha256
    package = store._read("brain-production-packages", accepted.package_sha256)
    assert package["r2_receipt_sha256"] == accepted.r2_sha256
    assert (study.rationale in package["hypotheses"]) == (not control)
    loaded = ProductionPackageSpec.from_dict(package["spec"])
    assert loaded == spec
    report = q2_fixture(owner, key, loaded, spec.scenes[0].state_s0, mode=objective)
    report["scene_notes"] = notes
    if mode in ("origin", "payoff"):
        report["criteria"]["objective_action_or_information_payoff"]["scene_refs"] = ["s2" if mode == "origin" else "s1"]
    options = dict(report=report, objective_mode=objective, scene_id="s2")
    if plain is not None and mode in ("origin", "wrong_note"):
        assert study.with_q2(plain, **options)(loaded) == report
    critic = study.with_q2(review, **options)
    reaches_builder = control or mode == "clean"
    assert critic(loaded) == (report if reaches_builder else None)

    class InputObserved(Exception):
        pass

    seen = []

    def observe(scene, lines, note, folder):
        seen.append(scene.scene_id)
        assert note == notes[scene.scene_id] and lines == (spec.script[scene.order - 1],)
        if scene.scene_id == "s2":
            assert seen == ["s1", "s2"] and lines[0].delivery_notes == notes["s2"]
            assert scene.camera.framing == framing
            assert anchor in scene.identity_refs and scene.state_s0 == edge
            assert [s["start_frame"] for s in lane.bridge._timeline(loaded, 24)] == [0, 36]
            raise InputObserved
        return {"path": str(folder / "unused.png")}

    grants = tuple(replace(owner._grant(), route_id=route) for route in lane.ROUTES)
    with pytest.raises(InputObserved if reaches_builder else OrchestrationError,
                       match=None if reaches_builder else "DIRECT_SCRIPT_REVISE"):
        lane.run_direct_local_lifecycle(owner, key, grants=grants, width=720, height=1280, fps=24,
                                        critique=critic, build_scene=observe)
    if not reaches_builder:
        assert not seen and not (lane._root(owner, key) / "scenes").exists()


def _grip(mark, opening, approach, edge, action, result):
    from ai_commerce.creative.brain_aggregate import LandmarkReveal, SharedGrip
    from ai_commerce.creative.models import CameraSpec, IdentityContinuity

    item = IdentityContinuity("obj:marked", "OBJECT", mark, (mark,))
    pair = LandmarkReveal("s1", "s2", item, CameraSpec("Hai tay và dấu", "50mm", "Tĩnh"), action, edge, result)
    return SharedGrip(pair, IdentityContinuity("left", "CHARACTER", "Người bên trái", ("Tay áo lam",)),
                      IdentityContinuity("right", "CHARACTER", "Người bên phải", ("Tay áo kem",)),
                      opening, approach, "Sáng tản", "Cắt trước tiếp xúc", 1.25)


def test_shared_grip_observation():
    from ai_commerce.creative.brain_aggregate import SceneStudy

    grip = _grip("Dấu", "Mở", "Đưa", "Chờ", "Đỡ rồi nhả", "Nhận")
    with pytest.raises(CreativeValidationError):
        replace(grip, receiver=grip.giver)
    with pytest.raises(CreativeValidationError):
        replace(grip, minimum_seconds=True)
    args = dict(lesson="AC5-32.v1", question="Ai giữ?")
    assert SceneStudy.select({}, **args, fit_reason=None, grip=grip) is None
    study = SceneStudy.select({}, **args, fit_reason="Cần thấy lúc đổi tay", grip=grip)
    assert study.rationale != replace(study, grip=replace(grip, receiver=grip.giver, giver=grip.receiver)).rationale


def _check_grip_rows(grip, spec):
    scene = spec.scenes[1]
    lines = tuple(line for line in spec.script if line.scene_id == scene.scene_id)
    checks = tuple(q for q in spec.qa_expectations if q.target == "scene:s2")

    def row(frame, holders):
        return ((scene, frame, lines, checks), "obj:marked", holders)

    a, b = frozenset(["left"]), frozenset(["right"])
    rows = [row(i, holders) for i, holders in enumerate((a, a, a | b, a | b, b, b), 8)]
    assert grip.observed_span(rows) == (10, 12, 14)
    assert grip.observed_span([]) is None
    assert grip.observed_span(rows[2:]) is None
    assert grip.observed_span(rows[:4]) is None
    assert grip.observed_span(rows[:2] + rows[4:]) is None
    for index, (resolved, item, holders) in enumerate(rows):
        for broken in (((spec.scenes[0], resolved[1], lines, checks), item, holders),
                       ((scene, True, lines, checks), item, holders),
                       ((scene, resolved[1], lines, ()), item, holders),
                       (resolved, "obj:other", holders), (resolved, item, None)):
            assert grip.observed_span(rows[:index] + [broken] + rows[index + 1:]) is None
    for holders in ((a, b), (a, b, a | b, b), (b, a | b, a), (a, a | b, b, a),
                    (a, frozenset(), b), (a, a | b | {"third"}, b)):
        assert grip.observed_span([row(i, h) for i, h in enumerate(holders)]) is None


@pytest.mark.parametrize("mark,opening,approach,edge,action,result", [
    ("Đũa chỉ huy có vòng đỏ", "Tay lam giữ đũa bên giá nhạc", "Tay lam đưa đũa ngang về tay kem",
     "Tay lam còn giữ đũa, tay kem mở dưới cán", "Tay kem nắm cán, cả hai giữ hai phía vòng đỏ rồi tay lam buông",
     "Tay kem một mình nâng đũa, vòng đỏ còn thấy"),
    ("Chậu cây có quai sọc", "Tay lam giữ chậu bên bệ cửa", "Tay lam đưa chậu ngang tới tay kem",
     "Tay lam còn giữ quai, tay kem mở dưới đáy", "Tay kem đỡ đáy, cả hai giữ chậu rồi tay lam nhả quai sọc",
     "Tay kem một mình đỡ chậu, quai sọc rủ xuống"),
])
@pytest.mark.parametrize("mode", [
    "control", "clean", "origin", "payoff", "veto", "wrong_note", "mode", "first_note",
    "swap", "missing", "hide", "mark", "s0", "approach", "early", "skip", "short", "dim", "lens",
    "agreed", "wipe", "qa", "cut", "rebind", "reverse", "cut_note", "method",
])
def test_shared_grip(direct, tmp_path, mark, opening, approach, edge, action, result, mode):
    from copy import deepcopy

    from ai_commerce.creative.brain_aggregate import SceneStudy
    from ai_commerce.creative.models import ProductionPackageSpec
    from test_a03_upgrade_v11 import production_spec_payload

    owner, key, _, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    question = "Ai đang giữ vật và ta thấy nó đổi tay bằng cách nào?"
    grip = _grip(mark, opening, approach, edge, action, result)
    if mode == "reverse":
        grip = replace(grip, giver=grip.receiver, receiver=grip.giver)
    study = SceneStudy.select(task, lesson="AC5-32.v1", question=question, grip=grip,
                              fit_reason="Cần thấy hai tay cùng giữ trước khi một tay rời")
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    for draft, option in zip(body["r2"]["explore"], ("Theo ánh mắt", "Theo dấu trên vật")):
        draft.update(title=option, premise=question, visual_direction=option)
    body["r2"]["critique"][0]["text"] = "Ánh mắt không thay được bàn tay"
    body["r2"]["critique"][1]["text"] = "Cần giữ dấu lộ suốt lúc đổi tay"
    body["r2"]["select"]["rationale"] = "Theo người nhận"
    body["r2"]["develop"]["edits"] = {"title": question}
    plan = production_spec_payload(silent=True).to_dict()
    actors = (grip.pair.landmark, *sorted((grip.giver, grip.receiver), key=lambda actor: actor.identity_id))
    plan.update(narrative_intention=question, visual_style="Tả thực", lighting_direction=grip.lighting,
                physics_invariants=["Vật luôn có điểm tựa"], temporal_invariants=["Không lặp động tác"],
                creative_freedoms=["Màu nền"], identities=[a.to_dict() for a in actors])
    first, tail = plan["scenes"]
    for shot in plan["scenes"]:
        shot.update(visual_style="Tả thực", lighting=grip.lighting, duration_seconds=1.5,
                    identity_refs=[a.identity_id for a in actors], camera=grip.pair.camera.to_dict())
    first.update(state_s0=opening, action=approach, state_s1=edge)
    tail.update(state_s0=edge, action=action, state_s1=result)
    tail["camera"]["framing"] = "Cận cổ tay kem"
    plan["transitions"][0].update(kind="cut", notes="Cắt trước tiếp xúc")
    plan["script"][0]["delivery_notes"] = edge
    plan["script"][1]["delivery_notes"] = "Theo tay kem"
    plan["qa_expectations"][0].update(criterion=edge, verification_method="Kiểm tư thế", claim_authority="HYPOTHESIS")
    body["r3"].update(production_spec=plan, hypotheses=["Cận tay nhận đủ rõ"])
    original = deepcopy(body)
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"] = [study.rationale]
    tail["camera"]["framing"] = grip.pair.camera.framing
    plan["script"][1]["delivery_notes"] = result
    plan["qa_expectations"].append(dict(check_id="grip", target="scene:s2", criterion=result,
        verification_method="Track obj:marked in one take from left alone through both to right alone", claim_authority="HYPOTHESIS",
        verification_status="UNVERIFIED"))
    notes = {"s1": edge, "s2": result}
    if mode == "wrong_note":
        notes["s2"] = "Cắt sớm"
    elif mode == "first_note":
        notes["s1"] = "Đã buông"
    elif mode == "swap":
        plan["identities"][1]["description"] = "Người bên phải"
    elif mode == "missing":
        first["identity_refs"].remove("right")
    elif mode == "hide":
        tail["identity_refs"].remove("left")
    elif mode == "mark":
        plan["identities"][0]["continuity_invariants"] = ["Không dấu"]
    elif mode == "s0":
        first["state_s0"] = "Tay kem đã giữ vật"
    elif mode == "approach":
        first["action"] = "Ném vật"
    elif mode == "early":
        first["state_s1"] = tail["state_s0"] = "Hai tay đã cùng giữ"
    elif mode == "skip":
        tail["action"] = "Tay lam buông trước khi tay kem chạm"
    elif mode == "short":
        tail["duration_seconds"] = 0.5
    elif mode == "dim":
        tail["lighting"] = "Tối đen"
    elif mode == "lens":
        tail["camera"]["lens"] = "100mm"
    elif mode == "agreed":
        tail["state_s1"] = plan["script"][1]["delivery_notes"] = notes["s2"] = "Tay lam vẫn giữ"
        plan["qa_expectations"][-1]["criterion"] = notes["s2"]
    elif mode == "wipe":
        plan["script"][0]["delivery_notes"] = "Che kín tay"
    elif mode == "qa":
        plan["qa_expectations"][-1]["criterion"] = "Có vật"
    elif mode == "cut":
        plan["transitions"][0]["kind"] = "dissolve"
    elif mode == "method":
        plan["qa_expectations"][-1]["verification_method"] = "Chỉ so khung cuối"
    elif mode == "cut_note":
        plan["transitions"][0]["notes"] = "Cắt lúc đang đổi tay"

    args = dict(baseline=wire(original), scene_id="s2", critique=lambda _: None if mode == "veto" else notes)
    if mode == "rebind":
        other = replace(study, grip=replace(grip, minimum_seconds=0.5))
        with pytest.raises(CreativeValidationError, match="selection mismatch"):
            other.preflight(task, candidate=wire(body), **args)
        return
    spec = ProductionPackageSpec.from_dict(plan)
    if mode in ("swap", "missing", "hide", "mark", "s0", "approach", "early", "skip",
                "short", "dim", "lens", "agreed", "wipe", "qa", "cut", "reverse", "method", "cut_note"):
        plain = replace(study, grip=None)
        alternate = deepcopy(body)
        alternate["r2"]["select"]["rationale"] = plain.rationale
        alternate["r3"]["hypotheses"] = [plain.rationale]
        assert plain.preflight(task, candidate=wire(alternate), **args)(spec) == notes
        with pytest.raises(CreativeValidationError, match="grip"):
            study.preflight(task, candidate=wire(body), **args)
        return
    review = study.preflight(task, candidate=wire(body), **args)
    if mode == "clean":
        _check_grip_rows(grip, spec)
    expected = ("Cận cổ tay kem" if mode == "control" else grip.pair.camera.framing, "obj:marked", edge)
    objective = "EDITORIAL_REVEAL" if mode == "mode" else "ACTION_LED"
    _observe_reframe(direct, tmp_path, study, original, body, notes, review, expected, mode, objective)
