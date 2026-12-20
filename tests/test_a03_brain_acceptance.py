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
    task = SimpleNamespace(request_sha256=IDS["request_sha256"],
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

    def mint(data, *, authorize=True):
        raw = wire(data)
        w = d.A03BrainDotObservation(expected, raw, m.bytes_digest(raw), binding["payload_sha256"],
                                    binding["destination_sha256"], binding["account_id"], binding["document"],
                                    binding["document"], binding["user_turn_ref"], "assistant-test",
                                    True, binding["user_turn_ref"], False)
        if authorize:  # sandbox-only fixture emulates the process-local seal, no actual Chrome effect
            monkeypatch.setitem(d._ISSUED_A03_BRAIN_DOT_OBSERVATIONS, id(w), w)
        return w
    journal = {}
    def accept(w, **overrides):
        observed = m.capture_a03_brain_turn(owner, "fixture-a10", expected=expected, witness=w,
                                          **(binding | overrides))
        journal["observation_sha256"] = observed
        return resume()
    def resume(**overrides):
        return m.resume_a03_brain_turn(owner, "fixture-a10", expected=expected,
                                      **(binding | journal | overrides))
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
