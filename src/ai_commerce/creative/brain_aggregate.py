"""Pure creative-owner validation for one A03 aggregate, not transport proof."""
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
import unicodedata

from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
from ._validation import CreativeValidationError, exact_fields, json_object, read_json, require_text, text_tuple
from .models import CameraSpec, IdentityContinuity, ConceptDraft, ConceptSelection, EDITABLE_FIELDS, ProductionPackageSpec, require_digest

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
    return _parse_selected_spec(raw, r2, identity)


def _parse_selected_spec(raw, r2, identity):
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


DIRECT_TASK_SCHEMA = "A03DirectTask.v1"
DIRECT_OBSERVATION_SCHEMA = "A03DirectObservation.v1"
DIRECT_R2_SCHEMA = "A03DirectR2Readback.v1"
DIRECT_PACKAGE_SCHEMA = "A03DirectProductionPackage.v1"
DIRECT_R3_SCHEMA = "A03DirectR3Readback.v1"


@dataclass(frozen=True, slots=True)
class LandmarkReveal:
    """Author from the brief before R2, independently of the generated notes.

    Pass bind(critic) as SceneStudy.preflight's critique, then use the returned
    callback in the direct lifecycle. The critic still owns artistic judgment,
    the lifecycle verifies the report, and visibility needs actual footage.
    """

    origin: str
    payoff: str
    landmark: IdentityContinuity
    camera: CameraSpec
    action: str
    handoff: str
    result: str

    def __post_init__(self):
        for field in ("origin", "payoff", "action", "handoff", "result"):
            require_text(getattr(self, field), field)

    def _matches(self, spec):
        if type(spec) is not ProductionPackageSpec or spec.audio.mode != "SILENCE":
            return False
        if self.landmark not in spec.identities:
            return False
        anchor = self.landmark.identity_id
        for first, last, transition in zip(spec.scenes, spec.scenes[1:], spec.transitions):
            if (first.scene_id, last.scene_id) != (self.origin, self.payoff):
                continue
            if not (transition.kind == "cut"
                    and anchor in first.identity_refs and anchor in last.identity_refs
                    and first.camera == self.camera == last.camera and last.action == self.action
                    and first.state_s1 == self.handoff == last.state_s0
                    and last.state_s1 == self.result != self.handoff):
                return False
            for scene, note in ((first, self.handoff), (last, self.result)):
                lines = [line.delivery_notes for line in spec.script if line.scene_id == scene.scene_id]
                if lines != [note] or not any(
                    q.target == f"scene:{scene.scene_id}" and q.criterion == note
                    and q.claim_authority == "HYPOTHESIS" and q.verification_status == "UNVERIFIED"
                    for q in spec.qa_expectations
                ):
                    return False
            return True
        return False

    def bind(self, critic):
        """Veto drift even when the script, camera and critic agree with each other."""
        def review(spec):
            if not self._matches(spec):
                return None
            report = critic(spec)
            if type(report) is not dict or report.get("objective_mode") != "EDITORIAL_REVEAL":
                return None
            criteria = report.get("criteria")
            key = "objective_action_or_information_payoff"
            payoff = criteria.get(key) if type(criteria) is dict else None
            refs = payoff.get("scene_refs") if type(payoff) is dict else None
            notes = report.get("scene_notes")
            if (type(refs) is not list or self.origin not in refs or self.payoff not in refs
                    or type(notes) is not dict or notes.get(self.origin) != self.handoff
                    or notes.get(self.payoff) != self.result):
                return None
            return report

        return review


def direct_a03_task_record(task, *, a10_request_sha256, a10_receipt_sha256=None, authorization_ref, a10_assumption_sha256=None):
    """Pure local transfer task, never Wake or provider authority.

    The historically named reservation_id in the aggregate response wire carries
    this direct task binding only; the persisted records use the distinct name.
    """
    require_digest(a10_request_sha256)
    assumed = task.selection_provenance == "OWNER_ASSUMPTION"
    _need(assumed == (a10_assumption_sha256 is not None)
          and assumed == (a10_receipt_sha256 is None), "A03 direct source identity mismatch")
    require_digest(a10_assumption_sha256 if assumed else a10_receipt_sha256)
    require_text(authorization_ref, "A03 local authorization reference")
    _need(task.selection_provenance in (None, "OWNER_ASSUMPTION"), "A03 direct provenance")
    body = {
        "schema_version": DIRECT_TASK_SCHEMA,
        "request": task.to_dict(), "request_sha256": task.request_sha256,
        "a10_request_sha256": a10_request_sha256,
        **({"a10_assumption_sha256": a10_assumption_sha256} if assumed else {"a10_receipt_sha256": a10_receipt_sha256}),
        "authorization_ref": authorization_ref,
        "transfer_origin": "LOCAL_MARK_D_TRANSFER", "native_transport": "NOT_VERIFIED",
    }
    return {**body, "direct_binding_sha256": _hash(body)}


def direct_a03_inputs(record):
    """The pure parser expects the old aggregate wire field names, not native proof."""
    task = record["request"]
    return dict(request_sha256=record["request_sha256"],
                reservation_id=record["direct_binding_sha256"], correlation_id=task["correlation_id"],
                brief_id=task["brief_id"], brief_sha256=task["brief_sha256"],
                authorized_source_refs=task["evidence_refs"], concept_count=task["bounds"]["concept_count"])


def direct_a03_observation(record, raw):
    inputs = direct_a03_inputs(record)
    # Check the binding before occupying the original-response slot. Malformed
    # or stale envelopes cannot claim a different pending task.
    parse_brain_wire(raw, **{k: inputs[k] for k in ("request_sha256", "reservation_id", "correlation_id")})
    return {
        "schema_version": DIRECT_OBSERVATION_SCHEMA,
        "request_sha256": record["request_sha256"], "direct_binding_sha256": record["direct_binding_sha256"],
        "correlation_id": inputs["correlation_id"], "raw_response_utf8": raw.decode("utf-8"),
        "response_sha256": sha256_bytes(raw),
        "transfer_origin": "LOCAL_MARK_D_TRANSFER", "native_transport": "NOT_VERIFIED",
    }


def direct_a03_r2_record(record, observation_sha256, r2):
    return {
        "schema_version": DIRECT_R2_SCHEMA, "scope": "LOCAL_MARK_D_TRANSFER",
        **({"selection_provenance": "OWNER_ASSUMPTION"} if record["request"].get("selection_provenance") == "OWNER_ASSUMPTION" else {}),
        "native_transport": "NOT_VERIFIED", "factual_status": "UNVERIFIED",
        "request_sha256": record["request_sha256"],
        "direct_binding_sha256": record["direct_binding_sha256"],
        "intake_receipt_sha256": record["request"]["intake_receipt_sha256"],
        "observation_sha256": observation_sha256, "response_sha256": r2.original_sha256,
        "logical_r2_sha256": r2.r2_sha256, "selected_index": r2.selected_index,
        "candidate_pins": [p.to_dict() for p in r2.candidates],
        "developed_pin": r2.developed.to_dict() if r2.developed is not None else None,
        "outcome": r2.outcome, "skills_self_report": list(r2.skills_self_report),
        "skill_invocation_proof": "UNVERIFIED", "model": "UNKNOWN", "effort": "UNKNOWN",
        "token_usage": None, "cost": None,
    }


def direct_a03_r3_records(record, observation_sha256, r2_sha256, parsed_r3):
    package, selected, section_sha, evidence, hypotheses = parsed_r3
    common = {
        "request_sha256": record["request_sha256"],
        "direct_binding_sha256": record["direct_binding_sha256"],
        "scope": "LOCAL_MARK_D_TRANSFER", "native_transport": "NOT_VERIFIED",
        **({"selection_provenance": "OWNER_ASSUMPTION"} if record["request"].get("selection_provenance") == "OWNER_ASSUMPTION" else {}),
        "factual_status": "UNVERIFIED", "observation_sha256": observation_sha256,
        "r2_receipt_sha256": r2_sha256,
    }
    pkg = {
        "schema_version": DIRECT_PACKAGE_SCHEMA, **common,
        "selected_pin": selected.to_dict(), "spec": package.to_dict(),
        "evidence_refs": list(evidence), "hypotheses": list(hypotheses),
        "rights_status": "UNKNOWN", "media": "NOT_GENERATED", "media_qa": "UNVERIFIED",
        "a04_readiness": "UNVERIFIED",
    }
    # Never source editorial text or A12 subject from the model response.
    if record["request"].get("selection_provenance") == "OWNER_ASSUMPTION":
        brief = record["request"]["brief"]
        for key in ("owner_editorial", "product_advisory"):
            if key in brief:
                pkg[key] = brief[key]
    r3 = {
        "schema_version": DIRECT_R3_SCHEMA, **common,
        "logical_r3_sha256": section_sha, "package_sha256": _hash(pkg),
        "model": "UNKNOWN", "effort": "UNKNOWN", "token_usage": None, "cost": None,
    }
    return pkg, r3


def _matched_result_pair(spec, notes, origin, payoff):
    """Only for two consecutive silent shots with the same framing and explicit result cues."""
    if spec.audio.mode != "SILENCE":
        return False
    for first, second, cut in zip(spec.scenes, spec.scenes[1:], spec.transitions):
        if (first.scene_id, second.scene_id) != (origin, payoff):
            continue
        if cut.kind != "cut" or first.state_s1 != second.state_s0 or first.camera != second.camera:
            return False
        for shot in (first, second):
            cue = shot.state_s1
            deliveries = [line.delivery_notes for line in spec.script if line.scene_id == shot.scene_id]
            if notes.get(shot.scene_id) != cue or deliveries != [cue]:
                return False
            if not any(q.target == f"scene:{shot.scene_id}" and q.criterion == cue
                       and q.claim_authority == "HYPOTHESIS" for q in spec.qa_expectations):
                return False
        return True
    return False


@dataclass(frozen=True, slots=True)
class ReframeIntent:
    """Choose a fixed-light pair before R2. The minimum covers the second shot only.

    Framing changes at the cut. Keep lens, movement and light matched.
    Inspect the actual edit separately for occlusion and early spoilers.
    """

    target: str
    identity: IdentityContinuity
    opening: CameraSpec
    opening_state: str
    opening_action: str
    lighting: str
    reveal: str
    handoff: str
    action: str
    result: str
    minimum_seconds: float

    def __post_init__(self):
        _need(type(self.identity) is IdentityContinuity and type(self.opening) is CameraSpec,
              "reframe needs an identity and camera")
        _need(type(self.minimum_seconds) in (int, float) and 0 < self.minimum_seconds < float("inf"),
              "invalid reframe minimum")
        for field in ("target", "opening_state", "opening_action", "lighting", "reveal", "handoff", "action", "result"):
            require_text(getattr(self, field), field)
        _need(_norm(self.opening.framing).split() != _norm(self.reveal).split(),
              "reframe needs distinct views")


@dataclass(frozen=True, slots=True)
class SharedGrip:
    """Optional direct handoff with the entire change of holder in shot two.

    Reuse the fixed-view landmark pair for the marked object. The action
    names the shared hold and release. Editorial truth needs separate review.
    """

    pair: LandmarkReveal
    giver: IdentityContinuity
    receiver: IdentityContinuity
    opening: str
    approach: str
    lighting: str
    cut_note: str
    minimum_seconds: float

    def __post_init__(self):
        _need(type(self.pair) is LandmarkReveal and type(self.pair.camera) is CameraSpec,
              "invalid grip pair")
        roles = (self.pair.landmark, self.giver, self.receiver)
        _need(all(type(role) is IdentityContinuity for role in roles)
              and tuple(role.kind for role in roles) == ("OBJECT", "CHARACTER", "CHARACTER")
              and len({role.identity_id for role in roles}) == 3, "invalid grip roles")
        for field in ("opening", "approach", "lighting", "cut_note"):
            require_text(getattr(self, field), field)
        _need(type(self.minimum_seconds) in (int, float) and 0 < self.minimum_seconds < float("inf"),
              "invalid grip duration")

    @property
    def verification_method(self):
        a, b = self.giver.identity_id, self.receiver.identity_id
        return f"Track {self.pair.landmark.identity_id} in one take from {a} alone through both to {b} alone"

    def _has_check(self, checks):
        return any(q.target == f"scene:{self.pair.payoff}" and q.criterion == self.pair.result
                   and q.claim_authority == "HYPOTHESIS" and q.verification_method == self.verification_method
                   for q in checks)

    def matches(self, spec):
        if not self.pair._matches(spec):
            return False
        scenes = {s.scene_id: s for s in spec.scenes}
        first, last = scenes[self.pair.origin], scenes[self.pair.payoff]
        return (self._has_check(spec.qa_expectations) and spec.transitions[first.order - 1].notes == self.cut_note
                and first.state_s0 == self.opening and first.action == self.approach
                and first.lighting == last.lighting == self.lighting
                and last.duration_seconds >= self.minimum_seconds
                and all(person in spec.identities and person.identity_id in first.identity_refs
                        and person.identity_id in last.identity_refs for person in (self.giver, self.receiver)))

    def observed_span(self, rows):
        """One reviewed take, indexed by direct_scene_at_frame within the payoff.

        Each row is (direct_scene_at_frame result, marked object ID, frozenset of
        visible holder IDs or None). Supply the whole event, including both
        solo states. Return first joint, first receiver-only and end-exclusive
        offsets, or None for missing or contradictory evidence. No inference
        from proximity, a cut, or a change in screen position.
        """
        giver, receiver = self.giver.identity_id, self.receiver.identity_id
        phases = (frozenset([giver]), frozenset([giver, receiver]), frozenset([receiver]))
        starts = []
        previous = None
        take = None
        for resolved, item, holders in rows:
            scene, frame, lines, checks = resolved
            if take is None:
                take = scene, lines, checks
                if (scene.scene_id != self.pair.payoff or not self._has_check(checks)
                        or scene.action != self.pair.action or scene.state_s0 != self.pair.handoff
                        or scene.state_s1 != self.pair.result or scene.camera != self.pair.camera
                        or scene.lighting != self.lighting or scene.duration_seconds < self.minimum_seconds
                        or not {giver, receiver, self.pair.landmark.identity_id}.issubset(scene.identity_refs)
                        or [line.delivery_notes for line in lines] != [self.pair.result]):
                    return None
            if ((scene, lines, checks) != take or item != self.pair.landmark.identity_id
                    or type(frame) is not int or frame < 0 or type(holders) is not frozenset
                    or (previous is not None and frame != previous + 1)):
                return None
            if not starts or holders != phases[len(starts) - 1]:
                if len(starts) == len(phases) or holders != phases[len(starts)]:
                    return None
                starts.append(frame)
            previous = frame
        if len(starts) == 3:
            return starts[1], starts[2], previous + 1
        return None


@dataclass(frozen=True, slots=True)
class _PairReview:
    """Carry both payoff references into Q2 for this opt-in comparison."""

    origin: str
    target: str
    target_note: str
    review: Callable
    handoff: str | None = None
    objective: str | None = None

    def __call__(self, spec):
        notes = self.review(spec)
        if type(notes) is not dict or notes.get(self.target) != self.target_note:
            return None
        if self.handoff is not None and notes.get(self.origin) != self.handoff:
            return None
        return notes


def _reframe_review(before, after, scene_id, identity_id, review, intent):
    """Allow only the changed view, its direction and one new result check."""
    require_text(identity_id, "shared identity")
    shot = next(s for s in after.scenes if s.scene_id == scene_id)
    i = shot.order - 1
    _need(i > 0 and after.transitions[i - 1].kind == "cut" and after.audio.mode == "SILENCE",
          "reframe needs a silent cut")
    origin = after.scenes[i - 1]
    _need(identity_id in origin.identity_refs and identity_id in shot.identity_refs
          and origin.state_s1 == shot.state_s0, "reframe lost event continuity")
    framing = shot.camera.framing
    if intent is not None:
        _need(scene_id == intent.target and intent.identity in after.identities
              and origin.camera == before.scenes[i].camera == intent.opening and framing == intent.reveal
              and origin.state_s0 == intent.opening_state and origin.action == intent.opening_action
              and origin.lighting == shot.lighting == intent.lighting
              and shot.state_s0 == intent.handoff and shot.action == intent.action and shot.state_s1 == intent.result
              and shot.duration_seconds >= intent.minimum_seconds
              and [s.delivery_notes for s in after.script if s.scene_id == origin.scene_id] == [intent.handoff],
              "reframe diverged from brief")
    _need(_norm(framing) not in (_norm(origin.camera.framing), _norm(before.scenes[i].camera.framing)),
          "reframe needs a different view")
    checks = [q for q in after.qa_expectations if q not in before.qa_expectations]
    _need(len(checks) == 1 and checks[0].target == f"scene:{scene_id}"
          and checks[0].claim_authority == "HYPOTHESIS" and checks[0].criterion == shot.state_s1,
          "reframe needs a result check")
    scenes = list(before.scenes)
    scenes[i] = replace(scenes[i], camera=replace(scenes[i].camera, framing=framing))
    _need(sum(s.scene_id == scene_id for s in before.script) == 1, "reframe needs one direction")
    script = tuple(replace(s, delivery_notes=framing) if s.scene_id == scene_id else s for s in before.script)
    retained = tuple(q for q in after.qa_expectations if q != checks[0])
    _need(retained == before.qa_expectations and len(after.qa_expectations) == len(retained) + 1
          and replace(before, scenes=tuple(scenes), script=script, qa_expectations=after.qa_expectations) == after,
          "reframe changed the underlying event")
    return _PairReview(origin.scene_id, scene_id, framing, review, intent.handoff if intent else None)


@dataclass(frozen=True, slots=True)
class SceneStudy:
    """Optional editorial choice before drafting. Never a source ref or a quality verdict."""

    binding: str
    lesson: str
    question: str
    reason: str
    reframe: ReframeIntent | None = None
    grip: SharedGrip | None = None

    @classmethod
    def select(cls, record, *, lesson, question, fit_reason, reframe=None, grip=None):
        """The director evaluates fit against the registered brief. None explicitly abstains."""
        if fit_reason is None:
            return None
        _need(reframe is None or type(reframe) is ReframeIntent, "invalid reframe intent")
        _need(grip is None or (type(grip) is SharedGrip and reframe is None), "invalid grip selection")
        return cls(_hash(record), require_text(lesson, "versioned lesson"),
                   require_text(question, "viewer question"), require_text(fit_reason, "brief fit"), reframe, grip)

    @staticmethod
    def with_q2(study_review, *, report, scene_id, objective_mode, carry_from=None):
        """Bind a study's notes to an authored report for the direct lifecycle.

        Keep artistic judgment with the critic. The lifecycle still owns report
        validation, including package and advisory binding, scores and vetoes.
        carry_from opts into a matched-camera pair. For this template each
        shot's result doubles as its silent direction and QA hypothesis.
        Inspect the actual frames separately for occlusion and identity.
        """
        _need(callable(study_review), "missing study review")
        require_text(scene_id, "study scene")
        require_text(objective_mode, "study objective")
        if carry_from is not None:
            require_text(carry_from, "origin scene")
            _need(carry_from != scene_id, "origin must precede payoff")
        frozen = canonical_bytes(json_object(report)) if type(report) is dict else None

        def critique(spec):
            if frozen is None or type(spec) is not ProductionPackageSpec:
                return None
            submitted = read_json(frozen.decode("utf-8"))
            criteria = submitted.get("criteria")
            payoff = criteria.get("objective_action_or_information_payoff") if type(criteria) is dict else None
            refs = payoff.get("scene_refs") if type(payoff) is dict else None
            if (submitted.get("objective_mode") != objective_mode or submitted.get("spec_sha256") != _hash(spec.to_dict())
                    or type(refs) is not list or scene_id not in refs):
                return None
            if isinstance(study_review, _PairReview) and (
                scene_id != study_review.target or study_review.origin not in refs
                or (study_review.objective is not None and objective_mode != study_review.objective)
            ):
                return None
            notes = study_review(spec)
            if type(notes) is not dict or scene_id not in notes or notes != submitted.get("scene_notes"):
                return None
            if carry_from is not None and (
                carry_from not in refs or not _matched_result_pair(spec, notes, carry_from, scene_id)
            ):
                return None
            return submitted

        return critique

    @staticmethod
    def before_caption(study_review, *, scene_id, caption, minimum_seconds, variants=()):
        """Opt in to a silent visual hold followed by a separate title shot.

        Reject literal spoilers in upstream scene and delivery instructions.
        A director must still check paraphrases, external assets and rendered
        frames. The specified hold is a plan, never a measured viewing result.
        """
        from fractions import Fraction

        def normalize(value):
            return " ".join(_norm(value).split())

        _need(callable(study_review), "missing study review")
        require_text(scene_id, "hold scene")
        require_text(caption, "caption")
        _need(type(minimum_seconds) in (int, float) and 0 < minimum_seconds < float("inf"),
              "invalid minimum hold")
        _need(type(variants) in (list, tuple), "invalid caption variants")
        label = normalize(caption)
        blocked = (label,) + tuple(normalize(require_text(v, "caption variant")) for v in variants)

        def review(spec):
            if type(spec) is not ProductionPackageSpec or len(spec.scenes) < 3:
                return None
            hold, title = spec.scenes[-2:]
            if (hold.scene_id != scene_id or spec.audio.mode != "SILENCE"
                    or Fraction(str(hold.duration_seconds)) < Fraction(str(minimum_seconds))
                    or spec.scenes[-3].state_s1 != hold.state_s0 or title.state_s0 != hold.state_s1
                    or label not in normalize(title.action)):
                return None
            if any(t.kind != "cut" for t in spec.transitions[-2:]):
                return None
            notes = study_review(spec)
            if (type(notes) is not dict or type(notes.get(title.scene_id)) is not str
                    or normalize(notes[title.scene_id]) != label
                    or not any(s.scene_id == title.scene_id and normalize(s.delivery_notes or "") == label
                               for s in spec.script)):
                return None
            lines = [s.delivery_notes or "" for s in spec.script if s.scene_id != title.scene_id]
            lines.extend(notes.get(s.scene_id) for s in spec.scenes[:-1])
            for scene in spec.scenes[:-1]:
                lines.extend((scene.state_s0, scene.action, scene.state_s1, scene.lighting,
                              scene.visual_style, scene.camera.movement, scene.camera.framing, scene.camera.lens))
            if any(type(line) is not str or any(key in normalize(line) for key in blocked) for line in lines):
                return None
            return notes

        return review

    @staticmethod
    def after_exit(study_review, *, scene_id, departure, cleared, reaction, ending, minimum_seconds):
        """Optional silent reaction shot immediately after the distraction leaves."""
        from fractions import Fraction

        _need(callable(study_review), "missing study review")
        for value in (scene_id, departure, cleared, reaction, ending):
            require_text(value, "exit direction")
        _need(_norm(cleared) != _norm(reaction) and type(minimum_seconds) in (int, float)
              and 0 < minimum_seconds < float("inf"), "invalid exit beat")

        def review(spec):
            if type(spec) is not ProductionPackageSpec or len(spec.scenes) < 2:
                return None
            lead, tail = spec.scenes[-2:]
            if (tail.scene_id != scene_id or spec.audio.mode != "SILENCE"
                    or spec.transitions[-1].kind != "cut" or lead.action != departure or lead.state_s1 != cleared
                    or tail.state_s0 != cleared or tail.action != reaction or tail.state_s1 != ending
                    or Fraction(str(tail.duration_seconds)) < Fraction(str(minimum_seconds))):
                return None
            notes = study_review(spec)
            if type(notes) is not dict:
                return None
            for shot, cue in ((lead, cleared), (tail, reaction)):
                deliveries = [s.delivery_notes for s in spec.script if s.scene_id == shot.scene_id]
                if notes.get(shot.scene_id) != cue or deliveries != [cue]:
                    return None
            if any(q.target == f"scene:{scene_id}" and q.criterion == reaction
                   and q.claim_authority == "HYPOTHESIS" for q in spec.qa_expectations):
                return notes
            return None

        return review

    def question_across_cut(self, study_review, *, sidecar_sha256):
        """Opt-in brief: one silent question over two shots, then a clean answer.

        Bind the same file passed to direct local via a live digest callback.
        Compare to a canonical two-cue UTF-8 SRT, not a second general parser.
        M6 still owns subtitle validity, custody and scene alignment.
        """
        from fractions import Fraction

        _need(callable(study_review) and callable(sidecar_sha256), "missing review or subtitle reader")
        _need(len(self.question.splitlines()) == 1 and self.question == self.question.strip(),
              "expected a single line question")

        def clock(ms):
            seconds, millis = divmod(int(ms), 1000)
            minutes, seconds = divmod(seconds, 60)
            hours, minutes = divmod(minutes, 60)
            return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"

        def review(spec):
            if (type(spec) is not ProductionPackageSpec or spec.narrative_intention != self.question
                    or spec.audio.mode != "SILENCE" or len(spec.scenes) != 3
                    or any(t.kind != "cut" for t in spec.transitions)
                    or tuple(s.scene_id for s in spec.script) != tuple(s.scene_id for s in spec.scenes)):
                return None
            first, second, answer = spec.script
            if first.delivery_notes != self.question or second.delivery_notes != self.question:
                return None
            durations = [Fraction(str(s.duration_seconds)) * 1000 for s in spec.scenes[:2]]
            if any(ms.denominator != 1 for ms in durations):
                return None
            cut, end = clock(durations[0]), clock(sum(durations))
            cues = (f"1\n00:00:00,000 --> {cut}\n{self.question}\n\n"
                    f"2\n{cut} --> {end}\n{self.question}\n")
            notes = study_review(spec)
            if (type(notes) is not dict or any(type(notes.get(s.scene_id)) is not str for s in spec.script)
                    or self.question not in notes[first.scene_id] or self.question not in notes[second.scene_id]):
                return None

            def words(text):
                return " ".join(_norm(text).split())

            last = spec.scenes[-1]
            if any(words(self.question) in words(value) for value in (
                    last.action, last.state_s0, last.state_s1, answer.delivery_notes or "", notes[answer.scene_id])):
                return None
            if not any(q.target == f"scene:{second.scene_id}" and q.criterion == notes[second.scene_id]
                       and q.claim_authority == "HYPOTHESIS" and q.verification_status == "UNVERIFIED"
                       for q in spec.qa_expectations):
                return None
            expected = {sha256_bytes(cues.replace("\n", sep).encode("utf-8")) for sep in ("\n", "\r\n")}
            actual = sidecar_sha256()
            return notes if type(actual) is str and actual in expected else None

        return review

    def paired_ending(self, record, *, baseline, candidate, alternative, scene_id, intended_result, contrast_result, critique):
        """Opt-in two-shot silent comparison. Persist only the candidate.

        B retains A's result. A second ending tests the same setup with a
        different result. The editor judges plausibility and any visual leaks.
        """
        _need(callable(critique), "paired ending requires editorial review")
        require_text(intended_result, "intended result")
        require_text(contrast_result, "contrast result")
        self.preflight(record, baseline=baseline, candidate=alternative, scene_id=scene_id, critique=critique)

        def norm(text):
            return " ".join(_norm(text or "").split())

        def controls(raw, extra):
            # Work on a fresh decoded copy of each validated wire. Only
            # the select rationale, hypotheses, ending and its new QA may vary.
            body = read_json(raw.decode("utf-8"))
            body["r2"]["select"].pop("rationale")
            hypotheses = body["r3"].pop("hypotheses")
            plan = body["r3"]["production_spec"]
            spec = ProductionPackageSpec.from_dict(plan)
            if (len(spec.scenes) != 2 or spec.scenes[-1].scene_id != scene_id
                    or spec.scenes[0].state_s1 != spec.scenes[1].state_s0
                    or spec.audio.mode != "SILENCE" or any(s.sound_cue for s in spec.scenes)
                    or tuple(s.scene_id for s in spec.script) != tuple(s.scene_id for s in spec.scenes)
                    or any(s.speech_mode != "SILENCE" for s in spec.script)):
                return None
            last = plan["scenes"][-1]
            last.pop("action")
            last.pop("state_s1")
            plan["script"][-1].pop("delivery_notes", None)
            if extra:
                check = plan["qa_expectations"].pop()
                if (check["target"] != f"scene:{scene_id}" or check["claim_authority"] != "HYPOTHESIS"
                        or check["verification_status"] != "UNVERIFIED"):
                    return None
            return body, hypotheses, spec

        def compare(spec):
            if not base or not selected or not foil or base[0] != selected[0] or selected[:2] != foil[:2]:
                return None
            old, other = base[2], foil[2]
            if (spec.scenes[-1].state_s1 != intended_result or other.scenes[-1].state_s1 != contrast_result
                    or old.scenes[-1].state_s1 != spec.scenes[-1].state_s1
                    or norm(spec.scenes[-1].state_s1) == norm(other.scenes[-1].state_s1)):
                return None
            check, contrast = spec.qa_expectations[-1], other.qa_expectations[-1]
            if (check.check_id != contrast.check_id or check.verification_method != contrast.verification_method
                    or norm(check.criterion) == norm(contrast.criterion)):
                return None
            trio = old, spec, other
            cues = {norm(p.script[-1].delivery_notes) for p in trio}
            if len({norm(p.scenes[-1].action) for p in trio}) != 3 or "" in cues or len(cues) != 3:
                return None
            notes = critique(spec, other)
            return notes if type(notes) is dict and notes.get(scene_id) == check.criterion else None

        review = self.preflight(record, baseline=baseline, candidate=candidate, scene_id=scene_id, critique=compare)
        base = controls(baseline, False)
        selected = controls(candidate, True)
        foil = controls(alternative, True)
        return review

    @property
    def rationale(self):
        basis = f"[{self.lesson}] {self.question} — {self.reason}"
        if self.grip is not None:
            return f"{basis} [grip:{_hash(asdict(self.grip))}]"
        if self.reframe is None:
            return basis
        return f"{basis} [reframe:{_hash(asdict(self.reframe))}]"

    def preflight(self, record, *, baseline, candidate, scene_id, critique, reframe_identity=None):
        """Compare uncommitted alternatives. Never persist or alter the one original answer.

        Optionally isolate a new framing of a shared identity in a silent
        pair. Use that framing as the delivery and critic note, and the
        resulting state as the new QA criterion. Pass the returned callable
        directly to with_q2 so it can check both payoff references.
        A reframe selected before R2 supplies the identity and checks both
        drafts against that intent, even if all revised notes agree.
        A grip instead checks the candidate against the planned exchange.
        Keep the returned callable intact for ACTION_LED Q2.
        Return a notes callback bound to the exact proposed spec. For direct local
        work use with_q2 with the authored report. The caller must still obtain normal owner acceptance, A04 readback and editorial critique.
        """
        _need(self.binding == _hash(record), "study task changed")
        inputs = direct_a03_inputs(record)

        def draft(raw):
            r2 = parse_aggregate_r2(raw, **inputs)
            _need(r2.outcome == "SELECTED", "study needs selected draft")
            # Preview only. No durable R2 or package receipt is synthesized here.
            body = read_json(raw.decode("utf-8"))
            return body, _parse_selected_spec(raw, r2, inputs)[0]

        old, before = draft(baseline)
        new, after = draft(candidate)
        _need(callable(critique) and old["r2"]["explore"] == new["r2"]["explore"]
              and old["r3"]["evidence_refs"] == new["r3"]["evidence_refs"]
              and before.narrative_intention == after.narrative_intention
              and [s.scene_id for s in before.scenes] == [s.scene_id for s in after.scenes]
              and old["r2"]["select"]["candidate_index"] == new["r2"]["select"]["candidate_index"]
              and new["r2"]["select"]["rationale"] == self.rationale
              and self.rationale != old["r2"]["select"]["rationale"], "study selection mismatch")
        _need(self.rationale in new["r3"]["hypotheses"]
              and self.rationale not in old["r3"]["hypotheses"], "study hypothesis missing")

        def shot(spec):
            scenes = {s.scene_id: s for s in spec.scenes}
            _need(scene_id in scenes, "study scene missing")
            return scenes[scene_id], [s for s in spec.script if s.scene_id == scene_id]

        def words(value):
            return " ".join(_norm(value or "").split())

        def direction(spec):
            scene, lines = shot(spec)
            visual = (scene.state_s0, scene.action, scene.state_s1, scene.lighting,
                      scene.camera.framing, scene.camera.lens, scene.camera.movement)
            script = [(words(s.spoken_text), words(s.delivery_notes)) for s in lines]
            return tuple(map(words, visual)), [line for line in script if any(line)]

        visual, script = direction(before)
        revised, delivery = direction(after)
        _need(visual != revised and script != delivery and delivery, "study scene or script unchanged")
        previous = {words(q.criterion) for q in before.qa_expectations}
        _need(any(q.target == f"scene:{scene_id}" and q.claim_authority == "HYPOTHESIS"
                  and words(q.criterion) not in previous for q in after.qa_expectations),
              "study needs a new scene check")

        def review(spec):
            if type(spec) is not ProductionPackageSpec or spec != after:
                return None
            return critique(spec)

        if self.grip is not None:
            pair = self.grip.pair
            _need(reframe_identity is None and scene_id == pair.payoff and self.grip.matches(after),
                  "grip diverged from brief")
            return _PairReview(pair.origin, scene_id, pair.result, review, pair.handoff, "ACTION_LED")
        if self.reframe is not None:
            _need(reframe_identity is None or reframe_identity == self.reframe.identity.identity_id,
                  "reframe identity contradicts brief")
            reframe_identity = self.reframe.identity.identity_id
        if reframe_identity is not None:
            return _reframe_review(before, after, scene_id, reframe_identity, review, self.reframe)
        return review


def direct_scene_at_frame(*, original, readiness, manifest, video_sha256, frame_index):
    """Locate a decoded frame in an existing direct handoff for editorial review.

    Supply the original response bytes, owner-verified A04 readiness, the stored
    E01 manifest and the digest measured on the reviewed video. This checks
    correspondence only. It never authenticates a bundle, decodes, grades or writes.
    """
    from fractions import Fraction

    require_digest(video_sha256)
    _need(type(frame_index) is int and frame_index >= 0, "invalid review frame")
    _need(type(original) is bytes and 0 < len(original) <= MAX_RESPONSE_BYTES
          and type(readiness) is dict and type(manifest) is dict, "invalid review inputs")
    _need(readiness.get("schema_version") == "A04DirectReadinessReceipt.v1"
          and readiness.get("status") == "SOURCE_HANDOFF_VERIFIED"
          and readiness.get("response_sha256") == sha256_bytes(original)
          and readiness.get("receipt_id") == "a04directreadiness-" + _hash(
              {k: v for k, v in readiness.items() if k != "receipt_id"}), "review response mismatch")
    _need(manifest.get("schema_version") in ("E01PackageManifest.v1", "E01PackageManifest.v2")
          and manifest.get("state") == "DELIVERED"
          and manifest.get("record_sha256") == _hash({k: v for k, v in manifest.items() if k != "record_sha256"})
          and manifest.get("output_sha256") == video_sha256
          and manifest.get("direct_readiness_sha256") == _hash(readiness)
          and manifest.get("package_sha256") == readiness.get("package_sha256")
          and manifest.get("request_sha256") == readiness.get("request_sha256")
          and manifest.get("direct_a10_request_sha256") == readiness.get("a10_request_sha256"),
          "review output mismatch")
    for field in ("request_sha256", "package_sha256", "a10_request_sha256", "direct_binding_sha256"):
        require_digest(readiness.get(field))
    body = read_json(original.decode("utf-8"))
    _need(type(body) is dict and body.get("schema_version") == SCHEMA_VERSION
          and body.get("outcome") == "SELECTED" and type(body.get("r3")) is dict
          and body.get("reservation_id") == readiness.get("direct_binding_sha256")
          and body.get("request_sha256") == readiness.get("request_sha256")
          and _hash(body.get("r2")) == readiness.get("logical_r2_sha256")
          and _hash(body["r3"]) == readiness.get("logical_r3_sha256"), "review plan mismatch")
    spec = ProductionPackageSpec.from_dict(body["r3"].get("production_spec"))
    video, timeline = manifest.get("video_verification"), manifest.get("scene_timeline")
    _need(type(video) is dict and type(video.get("fps")) is int and video["fps"] > 0
          and type(video.get("frame_count")) is int and type(timeline) is list
          and len(timeline) == len(spec.scenes), "invalid review timeline")
    start, found = 0, None
    for scene, row in zip(spec.scenes, timeline):
        lines = tuple(s for s in spec.script if s.scene_id == scene.scene_id)
        _need(type(row) is dict and row.get("scene_id") == scene.scene_id
              and type(row.get("order")) is int and row["order"] == scene.order
              and type(row.get("start_frame")) is int and row["start_frame"] == start
              and type(row.get("duration_frames")) is int and row["duration_frames"] > 0
              and type(row.get("duration_seconds")) in (int, float)
              and row["duration_seconds"] == scene.duration_seconds
              and row["duration_frames"] == Fraction(str(scene.duration_seconds)) * video["fps"]
              and row.get("script_segments") == [s.to_dict() for s in lines], "review scene mismatch")
        end = start + row["duration_frames"]
        if start <= frame_index < end:
            checks = tuple(q for q in spec.qa_expectations if q.target == f"scene:{scene.scene_id}")
            found = scene, frame_index - start, lines, checks
        start = end
    _need(found is not None and start == video["frame_count"], "review frame outside timeline")
    return found


def direct_exit_runs(present, response):
    """Return (first absent frame, consecutive response frames, censored) per witnessed exit.

    Supply aligned per-frame bool/None observations within one verified window.
    Offsets are relative to its start. An unknown edge cannot establish an exit.
    """
    _need(type(present) in (tuple, list) and type(response) in (tuple, list)
          and len(present) == len(response) > 0
          and all(v is None or type(v) is bool for row in (present, response) for v in row),
          "invalid exit observations")
    runs = []
    for start in range(1, len(present)):
        if present[start - 1] is not True or present[start] is not False:
            continue
        stop = start
        while stop < len(present) and present[stop] is False and response[stop] is True:
            stop += 1
        censored = stop == len(present) or (present[stop] is not True and response[stop] is not False)
        runs.append((start, stop - start, censored))
    return tuple(runs)
