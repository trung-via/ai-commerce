"""Scene Dub research helpers: time alignment and editorial examples, not source gates.

Frame observations must be supplied from actual inspection. This module does not
infer recognition, humor, audience response, rights, or production authority.
"""
from fractions import Fraction
import hashlib
import random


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
