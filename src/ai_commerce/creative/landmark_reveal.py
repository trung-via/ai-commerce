"""Opt-in Q2 critique for a silent reveal with a persistent visual landmark."""

from dataclasses import dataclass

from ._validation import require_text
from .models import CameraSpec, IdentityContinuity, ProductionPackageSpec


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
