"""Scene Dub research helpers: time alignment and editorial examples, not source gates.

Frame observations must be supplied from actual inspection. This module does not
infer recognition, humor, audience response, rights, or production authority.
"""
from fractions import Fraction
import hashlib
import random
import re
import subprocess
from pathlib import Path

from .scene_dub import frame_at


def frame_span(in_ms, duration_ms, fps=24):
    """Return half-open source frame span for frame-aligned cut times."""
    if type(in_ms) is not int or type(duration_ms) is not int or in_ms < 0 or duration_ms <= 0:
        raise ValueError("invalid edit window")
    a = Fraction(in_ms * fps, 1000)
    b = Fraction((in_ms + duration_ms) * fps, 1000)
    if a.denominator != 1 or b.denominator != 1:
        raise ValueError("window is not frame aligned")
    return int(a), int(b)


def timeline_observations(cuts, observations, fps=24):
    """Project manually observed source-frame intervals onto an edit timeline.

    Missing source-frame observations remain missing; they are never interpreted
    as an absent product. No file is opened or approved by this routine.
    """
    rows = []
    at = 0
    for cut in cuts:
        a, b = frame_span(cut["in_ms"], cut["duration_ms"], fps)
        for item in observations.get(cut["source"], []):
            lo = max(a, item["from_frame"])
            hi = min(b, item["to_frame"])
            if lo < hi:
                rows.append({"scene_id": cut["scene_id"], "source": cut["source"],
                             "source_frames": [lo, hi], "output_frames": [at + lo - a, at + hi - a],
                             "observation": item["observation"], "product_visible": item.get("product_visible")})
        at += b - a
    return {"total_frames": at, "observations": rows}


def visibility_summary(timeline, fps=24):
    """Describe observed selected-product visibility, not an ingestion gate."""
    n = timeline["total_frames"]
    labels = [None] * n
    conflicting = set()
    for item in timeline["observations"]:
        lo, hi = item["output_frames"]
        value = item["product_visible"]
        if value is None:
            continue
        if type(value) is not bool or not 0 <= lo < hi <= n:
            raise ValueError("invalid observation")
        for i in range(lo, hi):
            if i in conflicting:
                continue
            if labels[i] is not None and labels[i] != value:
                conflicting.add(i)
                labels[i] = None
            else:
                labels[i] = value
    visible = [i for i, label in enumerate(labels) if label is True]
    first = visible[0] if visible else None
    return {"total_frames": n, "first_observed_visible_frame": first,
            "first_observed_visible_ms": float(Fraction(first * 1000, fps)) if first is not None else None,
            "visible_frames": len(visible), "unknown_frames": labels.count(None),
            "conflicting_frames": len(conflicting), "frames_from_first_to_end": n - first if first is not None else None}


def blind_endings(case_id, lead, endings):
    """Prepare a reproducibly shuffled editorial A/B/C comparison, not a score."""
    if set(endings) != {"A", "B", "C"}:
        raise ValueError("A/B/C endings required")
    order = sorted(endings)
    seed = int.from_bytes(hashlib.sha256(case_id.encode("utf-8")).digest()[:8], "big")
    random.Random(seed).shuffle(order)
    names = ("X", "Y", "Z")
    return ({name: {"lead": lead, "ending": endings[key]} for name, key in zip(names, order)},
            dict(zip(names, order)))


def retrieve_lessons(records, reaction, situation):
    """Simple deterministic retrieval of existing editorial lessons by evidence tags."""
    return sorted((item for item in records if item.get("reaction") == reaction and situation in item.get("situations", [])),
                  key=lambda item: item["lesson_id"])

# FFmpeg emits its exact time base and selected-frame PTS as integers. The
# human-readable pts_time may be rounded; do not use it as the scene clock.
def parse_scene_cut_log(log):
    """Read candidates from showinfo after setpts=PTS-STARTPTS.

    PTS is relative to the first decoded frame. Candidate index is the index
    among selected frames, not the source frame index. ``in_ms`` is the nearest
    integer millisecond for the editor; ``plan_frame`` uses the existing 24 fps
    plan clock. Keep exact rational time alongside those rounded suggestions.
    """
    timebase = None
    rows = []
    for line in log.splitlines():
        if "showinfo" not in line:
            continue
        m = re.search(r"config in time_base:\s*(\d+)/(\d+)", line)
        if m:
            den = int(m[2])
            if den == 0 or int(m[1]) == 0:
                raise ValueError("missing exact scene time base")
            tb = Fraction(int(m[1]), den)
            if timebase is not None and tb != timebase:
                raise ValueError("scene time base changed")
            timebase = tb
            continue
        if not re.search(r"\bn:\s*\d+\s+pts:", line):
            continue
        m = re.search(r"\bn:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:", line)
        if m is None or timebase is None:
            raise ValueError("selected frame has no exact PTS")
        index, pts = map(int, m.groups())
        if pts < 0:
            raise ValueError("negative relative scene PTS")
        exact = pts * timebase
        ms = exact * 1000
        rounded_ms = (ms + Fraction(1, 2)) // 1
        rows.append({"candidate_index": index, "relative_pts": pts,
                     "time_base": str(timebase), "relative_seconds": str(exact),
                     "in_ms": rounded_ms, "plan_frame": frame_at(rounded_ms),
                     "status": "SUGGESTION_ONLY"})
    if timebase is None:
        raise ValueError("missing scene time base")
    return rows


def suggest_scene_cuts(source, threshold=0.10):
    """Detect visual discontinuity candidates from an explicitly provided local file.

    No acquisition, no approval/ingest gate, no generated media. Scene change
    threshold is a sensitivity setting, not a QA score; gradual transitions
    can be missed and lighting or moving objects can yield false candidates.
    The existing frame-aligned ``frame_span`` observation helper remains limited
    to exact frame-aligned cuts; this detector only proposes rounded editor times.
    """
    if type(threshold) not in (int, float) or not 0 < threshold < 1:
        raise ValueError("scene sensitivity must be between zero and one")
    path = Path(source).resolve()
    if not path.is_file():
        raise FileNotFoundError("local media could not be read")
    filtergraph = f"setpts=PTS-STARTPTS,select='gt(scene,{threshold:.12g})',showinfo"
    result = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "info",
                             "-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,webm",
                             "-i", str(path), "-map", "0:v:0", "-vf", filtergraph,
                             "-an", "-sn", "-f", "null", "-"],
                            check=True, capture_output=True, text=True, timeout=120)
    return {"threshold": threshold, "candidates": parse_scene_cut_log(result.stderr),
            "status": "SUGGESTION_ONLY", "time_origin": "FIRST_DECODED_FRAME"}


# Example-only evidence-backed lesson. Callers can retrieve it explicitly;
# it is not automatically applied to a brief or treated as a new gate.
SD04_LATE_REVEAL_LESSON = {
    "lesson_id": "SD04-T06-late-reveal-v1",
    "reaction": "surprise",
    "situations": ["search", "small_object"],
    "observation": "A module already appeared during a 13s draft lead. The 10s imported preview kept the case closed for 168 frames, then showed the module on its dock in the last 72 frames.",
    "before": "Tìm đồ mà gọi cần cẩu à?",
    "after": "Mở kho lâu thế?",
    "payoff": "Dạ, có bãi đáp riêng!",
    "condition": "Use only if actual lead frames conceal the selected item and final image supports the payoff. Do not invent a product feature or actual commercial SKU.",
    "counterexample": "A title or product visible in the lead is not a late reveal; a noncommercial ending may be preferable.",
    "evidence": {
        "issue": "https://github.com/trung-via/ai-commerce/issues/2817",
        "draft_sha256": "d44983f52fce89b91efd651507d56239580053f0cf2d926987fa0d5ed3241962",
        "accepted_a03_package_sha256": "6d6a3ea71c2c5a3aa92270042df379abcc943f62e4932f74cb097b6b37c6c87b",
        "actual_preview_sha256": "c7673812d19984d05a4091ffa900813848dee48d61cb19d2b5edb981c7f756f4",
        "scope": "RETROSPECTIVE_EDITORIAL_EXAMPLE_ONLY",
    },
}
