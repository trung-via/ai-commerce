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


@pytest.mark.parametrize("question,initial,action,result,reaction,end,check", [
    ("Còn gì sau khi dọn bàn?", "Bàn làm việc đầy giấy, một mẩu giấy dính khuỷu tay",
     "Thu giấy vào khay rồi giơ tay", "Bàn sạch, còn mẩu giấy trên tay áo",
     "Nhìn tay áo rồi đặt mẩu cuối vào khay", "Mẩu giấy trong khay",
     "Thấy mẩu giấy trước lúc chủ nhân nhìn xuống"),
    ("Ai đang giữ vé?", "Người đi tàu tìm trong túi áo, vé kẹp trên bìa sổ",
     "Mở sổ ra, cạnh vé ló trên mép", "Vé lộ rõ, mắt còn nhìn túi",
     "Nhìn lên rồi rút vé", "Vé trong tay", "Đọc được mép vé trước khi nhân vật nhìn lên"),
])
def test_scene_study_fixed_runtime_cut(direct, tmp_path, question, initial, action, result, reaction, end, check):
    from ai_commerce.creative.brain_aggregate import SceneStudy
    from ai_commerce.creative.models import ProductionPackageSpec
    from ai_commerce.e2e.a03_package_bridge import _timeline
    from test_a03_upgrade_v11 import production_spec_payload

    owner, key, store, _, _ = direct
    task = m.register_a03_direct_task(owner, key)
    study = SceneStudy.select(task, lesson="AC5-03.v1", question=question,
                              fit_reason="Cho người xem một nhịp phát hiện trước phản ứng")
    body = _body(task)
    body["skills_applied"] = ["creative-director", "creative-research-evidence",
                              "creative-realism-intelligence", "creative-quality-intelligence",
                              "creative-production-handoff"]
    body["r2"]["explore"][0].update(title="Cận kết quả", premise=result, visual_direction="Chỉ đồ vật")
    body["r2"]["explore"][1].update(title="Người xem đi trước", premise=action,
                                    visual_direction="Tay và vật chung khung")
    body["r2"]["select"]["rationale"] = "Giữ diễn tiến."
    body["r2"]["develop"]["edits"] = {"title": "Còn một thứ"}
    plan = production_spec_payload(silent=True).to_dict()
    plan.update(narrative_intention=question, visual_style="Trung tính", lighting_direction="Đèn nền mềm",
                physics_invariants=["Vật không tự biến mất"],
                temporal_invariants=["Thấy vật trước khi đổi hướng mắt"], creative_freedoms=["Màu nền"])
    for k, (s0, act, s1) in enumerate(((initial, action, result), (result, reaction, end))):
        plan["scenes"][k].update(duration_seconds=2, state_s0=s0, action=act, state_s1=s1,
                                 lighting="Phơi sáng cố định", visual_style="Tự nhiên",
                                 camera=dict(framing="Mắt, tay và vật", lens="50mm", movement="tĩnh"))
    plan["transitions"][0].update(kind="cut", notes="Giữ vị trí vật qua điểm cắt")
    plan["script"][0]["delivery_notes"] = "Im lặng, vật lộ ở 1,75 s, cắt 2 s."
    plan["script"][1]["delivery_notes"] = "Đổi hướng mắt ngay lúc cắt, im lặng."
    plan["qa_expectations"][0].update(criterion="Kết quả rõ", verification_method="Xem khung cuối")
    body["r3"].update(production_spec=plan, hypotheses=["Khoảng dừng có thể làm rõ chi tiết"])
    baseline = wire(body)
    before = ProductionPackageSpec.from_dict(plan)
    body["r2"]["select"]["rationale"] = study.rationale
    body["r3"]["hypotheses"].append(study.rationale)
    plan["qa_expectations"][0].update(claim_authority="HYPOTHESIS", criterion=check,
                                      verification_method="So khung 42, 59 và 60 ở 24 fps")
    notes = {"s1": check, "s2": reaction}

    def preview(first=2.5, second=1.5, fps=24):
        plan["scenes"][0]["duration_seconds"] = first
        plan["scenes"][1]["duration_seconds"] = second
        return study.preflight(task, baseline=baseline, candidate=wire(body), scene_id="s1",
                               critique=lambda spec: notes, timing_fps=fps)

    with pytest.raises(CreativeValidationError, match="unchanged"):
        preview()
    plan["script"][0]["delivery_notes"] = "Im lặng, vật lộ ở 1,75 s, giữ tới 2,5 s."
    for fps in (True, 0, 24.5):
        with pytest.raises(CreativeValidationError, match="invalid study fps"):
            preview(fps=fps)
    with pytest.raises(CreativeValidationError, match="unchanged"):
        preview(fps=None)
    with pytest.raises(CreativeValidationError, match="unchanged"):
        preview(2, 2)
    with pytest.raises(CreativeValidationError, match="length changed"):
        preview(2.5, 2)
    with pytest.raises(CreativeValidationError, match="fractional"):
        preview(2.01, 1.99)
    for row, field in ((plan["scenes"][0], "action"), (plan["script"][1], "delivery_notes")):
        original = row[field]
        row[field] = "Different content"
        with pytest.raises(CreativeValidationError, match="direction drift"):
            preview()
        row[field] = original

    review = preview()
    assert review(before) is None
    assert m.inspect_a04_direct_readiness(owner, key)[2] is None
    result = m.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    status, readback, receipt = m.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == result
    assert not receipt["a04_invoked"] and receipt["package_sha256"] == result.package_sha256
    package = store._read("brain-production-packages", receipt["package_sha256"])
    assert package["r2_receipt_sha256"] == result.r2_sha256
    assert study.rationale in package["hypotheses"] and package["spec"] == plan
    actual = ProductionPackageSpec.from_dict(package["spec"])
    assert review(actual) == notes
    assert actual.qa_expectations[0].criterion == check
    for spec, boundary in ((before, 48), (actual, 60)):
        first, second = _timeline(spec, 24)
        assert first["duration_frames"] == second["start_frame"] == boundary
        assert boundary + second["duration_frames"] == 96
        assert first["script_segments"] == [spec.script[0].to_dict()]
