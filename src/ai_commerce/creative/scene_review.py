"""Optional timing checks for a script-first critique. No media or quality verdict."""
from dataclasses import dataclass
from fractions import Fraction

from ._validation import CreativeValidationError, require_text
from .models import ProductionPackageSpec, QAExpectation


@dataclass(frozen=True, slots=True)
class FrameCheck:
    """One planned observation in absolute, zero-based frames of the proposed cut."""

    check_id: str
    scene_id: str
    criterion: str
    fps: int
    start: int
    stop: int

    def __post_init__(self):
        for field in ("check_id", "scene_id", "criterion"):
            require_text(getattr(self, field), field)
        if (any(type(n) is not int for n in (self.fps, self.start, self.stop))
                or self.fps <= 0 or not 0 <= self.start < self.stop):
            raise CreativeValidationError("invalid review interval")

    def expectation(self) -> QAExpectation:
        return QAExpectation(self.check_id, f"scene:{self.scene_id}", self.criterion,
                             f"Inspect output frames [{self.start}, {self.stop}) at {self.fps} fps, zero-based.",
                             "HYPOTHESIS")


def with_frame_checks(critique, *, fps, checks):
    """Wrap the editorial callback passed to SceneStudy.preflight.

    Use the same fps argument for the direct lifecycle. Only the spec reaches
    critique, so this cannot verify the renderer settings or actual output.
    """
    checks = tuple(checks)
    if (not callable(critique) or type(fps) is not int or not checks
            or any(type(c) is not FrameCheck or c.fps != fps for c in checks)
            or len({c.check_id for c in checks}) != len(checks)):
        raise CreativeValidationError("invalid review checks")

    def review(spec):
        if type(spec) is not ProductionPackageSpec:
            return None
        spans = {}
        start = 0
        for scene in spec.scenes:
            count = Fraction(str(scene.duration_seconds)) * fps
            if count.denominator != 1 or count <= 0:
                return None
            end = start + int(count)
            spans[scene.scene_id] = start, end
            start = end
        for check in checks:
            if check.scene_id not in spans or check.expectation() not in spec.qa_expectations:
                return None
            first, stop = spans[check.scene_id]
            if check.start < first or check.stop > stop:
                return None
        return critique(spec)

    return review
