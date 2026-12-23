from dataclasses import replace
from types import SimpleNamespace

import pytest

from ai_commerce.creative._validation import CreativeValidationError
from ai_commerce.creative.sidecars import CreativeSidecarStore
from ai_commerce.creative.store import CreativeStore
from ai_commerce.production_orchestration import a03_brain_acceptance as m
from ai_commerce.production_orchestration.contracts import OrchestrationError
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
