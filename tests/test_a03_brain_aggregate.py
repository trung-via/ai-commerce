import json

import pytest

from ai_commerce.creative._validation import CreativeValidationError
from ai_commerce.creative.brain_aggregate import parse_aggregate_r2, parse_aggregate_r3
from test_a03_upgrade_v11 import production_spec_payload

IDS = dict(request_sha256="a" * 64, reservation_id="b" * 64, correlation_id="a03-intake:c")
IDENTITY = dict(**IDS, brief_id="brief-original", brief_sha256="c" * 64,
                authorized_source_refs=("source-approved",), concept_count=2)


def make():
    def draft(family, title, premise, vision):
        return {"family": family, "title": title, "premise": premise, "visual_direction": vision,
                "source_refs": ["source-approved"], "assumptions": []}
    return {"schema_version": "A03CreativeBrainResult.v1", **IDS, "outcome": "SELECTED",
            "skills_applied": ["creative-director", "creative-production-handoff"],
            "r2": {"explore": [draft("test", "Independent A", "First premise", "One frame"),
                               draft("compare", "Independent B", "Second premise", "Several cuts")],
                   "critique": [{"candidate_index": 0, "text": "Assumption too broad"},
                                {"candidate_index": 1, "text": "Show unknown feasibility"}],
                   "select": {"candidate_index": 1, "rationale": "More relevant and testable"},
                   "develop": {"candidate_index": 1, "edits": {"title": "Explicit unknowns"}}},
            "r3": {"candidate_index": 1, "production_spec": production_spec_payload().to_dict(),
                   "evidence_refs": ["source-approved"], "hypotheses": ["Time saved is untested"]}}


def wire(d):
    return json.dumps(d, ensure_ascii=False).encode()


def test_one_answer_gives_two_pins_and_no_fake_cli_or_model_result():
    raw = wire(make())
    r2 = parse_aggregate_r2(raw, **IDENTITY)
    assert r2.outcome == "SELECTED" and r2.selected_index == 1
    assert r2.skills_self_report == ("creative-director", "creative-production-handoff")
    assert r2.developed.revision == 2 and r2.developed.concept_id == r2.candidates[1].concept_id
    spec, selection, r3_sha, evidence, hypotheses = parse_aggregate_r3(raw, durable_r2_projection=r2, **IDENTITY)
    assert spec.scenes and selection == r2.developed and r3_sha != r2.r2_sha256
    assert evidence == ("source-approved",) and hypotheses == ("Time saved is untested",)


@pytest.mark.parametrize("mutation", [
    lambda d: d.update(request_sha256="0" * 64),
    lambda d: d.update(reservation_id="0" * 64),
    lambda d: d.update(correlation_id="other"),
    lambda d: d.update(model="invented"),
    lambda d: d.update(skills_applied=["fake-attested-tool"]),
    lambda d: d.update(skills_applied=["creative-director", "creative-director"]),
    lambda d: d["r2"]["explore"][0].update(source_refs=["unknown"]),
    lambda d: d["r2"]["explore"][0].update(family="COMPARE"),
    lambda d: d["r2"]["critique"][0].update(candidate_index=1),
    lambda d: d["r2"]["select"].update(candidate_index=True),
    lambda d: d["r2"]["develop"].update(edits={"title": "Independent B"}),
    lambda d: d["r2"]["develop"].update(edits={"family": "test"}),
])
def test_wrong_turn_authority_shape_and_selection_fail_closed(mutation):
    d = make()
    mutation(d)
    with pytest.raises(CreativeValidationError):
        parse_aggregate_r2(wire(d), **IDENTITY)


def test_stop_cannot_mint_package():
    d = make()
    d.update(outcome="STOP", r2={"reason": "No support"})
    with pytest.raises(CreativeValidationError):
        parse_aggregate_r2(wire(d), **IDENTITY)
    d["r3"] = None
    r2 = parse_aggregate_r2(wire(d), **IDENTITY)
    assert r2.outcome == "STOP" and r2.developed is None
    with pytest.raises(CreativeValidationError):
        parse_aggregate_r3(wire(d), durable_r2_projection=r2, **IDENTITY)


@pytest.mark.parametrize("bad", ["selection", "rights", "source", "absent"])
def test_r2_remains_valid_when_r3_fails(bad):
    d = make()
    if bad == "selection":
        d["r3"]["candidate_index"] = 0
    if bad == "rights":
        d["r3"]["production_spec"]["attributions"] = [{
            "source_ref": "source-approved", "attribution": "Claimed cleared",
            "rights_status": "EVIDENCE_BOUND", "evidence_sha256": "1" * 64,
            "verification_ref": "not-really-verified",
        }]
    if bad == "source":
        d["r3"]["evidence_refs"] = ["different"]
    if bad == "absent":
        d["r3"] = None
    raw = wire(d)
    r2 = parse_aggregate_r2(raw, **IDENTITY)
    assert r2.developed is not None
    with pytest.raises(CreativeValidationError):
        parse_aggregate_r3(raw, durable_r2_projection=r2, **IDENTITY)


def test_changed_original_raw_body_cannot_reuse_r2():
    raw = wire(make())
    r2 = parse_aggregate_r2(raw, **IDENTITY)
    with pytest.raises(CreativeValidationError, match="exact selected R2"):
        parse_aggregate_r3(raw + b" ", durable_r2_projection=r2, **IDENTITY)
