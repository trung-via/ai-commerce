"""Pure creative-owner validation for one A03 aggregate, not transport proof."""
from dataclasses import dataclass
import unicodedata

from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
from ._validation import CreativeValidationError, exact_fields, json_object, read_json, require_text, text_tuple
from .models import ConceptDraft, ConceptSelection, EDITABLE_FIELDS, ProductionPackageSpec, require_digest

SCHEMA_VERSION = "A03CreativeBrainResult.v1"
MAX_RESPONSE_BYTES = 65536
_DRAFT = set(EDITABLE_FIELDS) | {"source_refs", "assumptions"}
_BRAIN_SKILL_REPORT = frozenset({"creative-director", "creative-research-evidence",
                                 "creative-realism-intelligence", "creative-production-handoff",
                                 "creative-quality-intelligence"})


def _need(condition, message):
    if not condition:
        raise CreativeValidationError(message)


def _hash(value):
    return sha256_bytes(canonical_bytes(value))


def _norm(value):
    return unicodedata.normalize("NFKC", value).strip().casefold()


def _index(value, count):
    _need(type(value) is int and 0 <= value < count, "A03 candidate index invalid")
    return value


@dataclass(frozen=True, slots=True)
class A03AggregateR2:
    """Pure local semantic projection; not a legacy ConceptRecord receipt."""

    outcome: str
    original_sha256: str
    r2_sha256: str
    candidates: tuple[ConceptSelection, ...] = ()
    selected_index: int | None = None
    developed: ConceptSelection | None = None
    skills_self_report: tuple[str, ...] = ()


def parse_brain_wire(raw, *, request_sha256, reservation_id, correlation_id):
    """Verify exact original body bytes extracted from a single fenced Dot answer."""
    require_digest(request_sha256)
    require_digest(reservation_id)
    require_text(correlation_id, "A03 correlation identity")
    _need(type(raw) is bytes and 0 < len(raw) <= MAX_RESPONSE_BYTES, "A03 aggregate answer size invalid")
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise CreativeValidationError("A03 aggregate answer encoding invalid") from exc
    body = exact_fields(read_json(text), {"schema_version", "request_sha256", "reservation_id",
                                          "correlation_id", "outcome", "r2", "r3", "skills_applied"})
    _need((body["schema_version"], body["request_sha256"], body["reservation_id"], body["correlation_id"]) ==
          (SCHEMA_VERSION, request_sha256, reservation_id, correlation_id), "A03 aggregate binding mismatch")
    _need(body["outcome"] in ("SELECTED", "STOP", "REFUSED"), "A03 aggregate outcome invalid")
    reported = text_tuple(body["skills_applied"], "A03 Brain skills self-report")
    _need(len(set(reported)) == len(reported) and set(reported) <= _BRAIN_SKILL_REPORT,
          "A03 skills self-report invalid")
    return body


def parse_aggregate_r2(raw, *, request_sha256, reservation_id, correlation_id,
                       brief_id, brief_sha256, authorized_source_refs, concept_count):
    """Validate/derive logical R2 artifacts without asserting they ran separately."""
    require_text(brief_id, "A03 brief identity")
    require_digest(brief_sha256)
    _need(type(concept_count) is int and 2 <= concept_count <= 3, "A03 request bounds invalid")
    allowed = frozenset(text_tuple(authorized_source_refs, "A03 request evidence"))
    body = parse_brain_wire(raw, request_sha256=request_sha256, reservation_id=reservation_id,
                           correlation_id=correlation_id)
    outcome, r2 = body["outcome"], body["r2"]
    if outcome != "SELECTED":
        require_text(exact_fields(r2, {"reason"})["reason"], "A03 stop reason")
        _need(body["r3"] is None, "A03 terminal stop cannot include a package")
        return A03AggregateR2(outcome, sha256_bytes(raw), _hash(r2),
                              skills_self_report=tuple(body["skills_applied"]))
    r2 = exact_fields(r2, {"explore", "critique", "select", "develop"})
    _need(type(r2["explore"]) is list and len(r2["explore"]) == concept_count, "A03 exploration count invalid")
    drafts = tuple(ConceptDraft.from_dict(exact_fields(item, _DRAFT)) for item in r2["explore"])
    _need(all(set(d.source_refs) <= allowed for d in drafts), "A03 draft rebound source evidence")
    _need(len({_norm(d.family) for d in drafts}) == len(drafts) and
          len({(_norm(d.premise), _norm(d.visual_direction)) for d in drafts}) == len(drafts),
          "A03 diverge requires distinct families and mechanisms")
    parts = r2["critique"]
    _need(type(parts) is list and len(parts) == len(drafts), "A03 needs one critique for each candidate")
    indexes = []
    for item in parts:
        critique = exact_fields(item, {"candidate_index", "text"})
        indexes.append(_index(critique["candidate_index"], len(drafts)))
        require_text(critique["text"], "A03 critique text")
    _need(len(set(indexes)) == len(drafts), "A03 duplicate critique candidate")
    selected = exact_fields(r2["select"], {"candidate_index", "rationale"})
    index = _index(selected["candidate_index"], len(drafts))
    require_text(selected["rationale"], "A03 selection rationale")
    develop = exact_fields(r2["develop"], {"candidate_index", "edits"})
    _need(_index(develop["candidate_index"], len(drafts)) == index, "A03 develop rebound candidate")
    edits = json_object(develop["edits"])
    _need(bool(edits) and edits.keys() <= EDITABLE_FIELDS, "A03 develop fields invalid")
    for field, value in edits.items():
        _need(_norm(require_text(value, field)) != _norm(getattr(drafts[index], field)), "A03 no-op develop edit")
    developed = ConceptDraft.from_dict({**drafts[index].to_dict(), **edits})
    _need(all(_norm(developed.family) != _norm(d.family) and
              (_norm(developed.premise), _norm(developed.visual_direction))
              != (_norm(d.premise), _norm(d.visual_direction))
              for i, d in enumerate(drafts) if i != index), "A03 developed concept duplicates another candidate")
    pins = tuple(ConceptSelection("concept:" + _hash({"kind": "A03-BRAIN-AGGREGATE",
                           "request_sha256": request_sha256, "index": i, "draft": draft.to_dict()}),
                 1, _hash({"draft": draft.to_dict(), "brief_sha256": brief_sha256, "revision": 1}),
                 brief_id, brief_sha256) for i, draft in enumerate(drafts))
    pin = pins[index]
    child = ConceptSelection(pin.concept_id, 2, _hash({"parent": pin.to_dict(), "draft": developed.to_dict()}),
                             brief_id, brief_sha256)
    return A03AggregateR2(outcome, sha256_bytes(raw), _hash(r2), pins, index, child,
                          tuple(body["skills_applied"]))


def parse_aggregate_r3(raw, *, durable_r2_projection, **identity):
    """Rebuild the logical R2 pin; the owner must independently read it from durable custody."""
    r2 = parse_aggregate_r2(raw, **identity)
    _need(type(durable_r2_projection) is A03AggregateR2 and durable_r2_projection == r2
          and r2.outcome == "SELECTED", "A03 R3 requires the exact selected R2 readback")
    body = parse_brain_wire(raw, **{k: identity[k] for k in (
        "request_sha256", "reservation_id", "correlation_id",
    )})
    r3 = exact_fields(body["r3"], {"candidate_index", "production_spec", "evidence_refs", "hypotheses"})
    _need(_index(r3["candidate_index"], len(r2.candidates)) == r2.selected_index,
          "A03 R3 rebound selected candidate")
    evidence = text_tuple(r3["evidence_refs"], "A03 production evidence")
    allowed = set(identity["authorized_source_refs"])
    _need(len(set(evidence)) == len(evidence) and set(evidence) <= allowed, "A03 R3 rebound source evidence")
    hypotheses = text_tuple(r3["hypotheses"], "A03 production hypotheses")
    spec = ProductionPackageSpec.from_dict(r3["production_spec"])
    _need(all(a.rights_status == "UNKNOWN" and a.source_ref in allowed for a in spec.attributions),
          "A03 unverified package rights attribution")
    return spec, r2.developed, _hash(r3), evidence, hypotheses
