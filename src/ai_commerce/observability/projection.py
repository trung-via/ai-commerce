"""Pure projection of whitelisted observations. Versions are never identity edges."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

DEVELOPMENT = ("Intent", "Design", "Implementation", "Verification", "Brain Review",
               "Protected Merge", "Native", "Operational Proof")
PRODUCTION = ("A10", "A03", "A04", "PULSE", "Distribution", "A09", "A11")


@dataclass(frozen=True)
class Fact:
    ref: str
    stage: str
    state: str
    at: str = ""
    sha: str = ""
    parents: tuple = ()
    root: str = ""
    package: str = ""
    scope: str = ""
    link: str = ""
    detail: str = ""
    replaces: str = ""
    # CI observations carry the exact PR number, workflow, run, attempt and current attempt.
    ci: tuple = ()
    head: str = ""
    queue_seconds: int | None = None
    tier: str = "GitHub"
    title: str = ""


def instant(value):
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return t if t.tzinfo else None
    except (AttributeError, ValueError, TypeError):
        return None


def project(facts, refreshed):
    """Propagate only from explicit parents to children, never through a shared child."""
    rows = sorted(set(facts), key=lambda f: (f.at, f.ref, repr(f)))
    admitted = {f.ref for f in rows if f.ref.startswith("issue-body:") and f.state == "ADMITTED"}
    roots, children, variants = (defaultdict(set) for _ in range(3))
    heads = defaultdict(set)
    for f in rows:
        variants[f.ref].add(f)
        if f.root and not (f.root == f.ref and admitted.intersection(f.parents)):
            roots[f.ref].add(f.root)
        for p in f.parents:
            children[p].add(f.ref)
        if f.head:
            heads[f.ref].add(f.head)
    pending = list(roots)
    while pending:
        ref = pending.pop()
        for child in children[ref]:
            if not roots[ref] <= roots[child]:
                roots[child].update(roots[ref])
                pending.append(child)
    conflicts = {ref for ref in variants if len(variants[ref]) > 1 or len(roots[ref]) > 1}
    pending = list(conflicts)
    while pending:
        for child in children[pending.pop()] - conflicts:
            conflicts.add(child)
            pending.append(child)
    groups = defaultdict(list)
    loose = []
    for f in rows:
        targets = roots[f.ref]
        if len(targets) != 1 or f.ref in conflicts:
            loose.append(("CONFLICT" if f.ref in conflicts else "UNLINKED", f))
        else:
            groups[next(iter(targets))].append(f)

    now = instant(refreshed)
    streams = []
    for name, events in sorted(groups.items()):
        refs = {f.ref for f in events}
        successors = defaultdict(set)
        for f in events:
            if f.replaces in refs:
                successors[f.replaces].add(f.ref)
        replaced = set()
        for old in successors:
            seen = set()
            cur = old
            while cur in successors and len(successors[cur]) == 1 and cur not in seen:
                seen.add(cur)
                cur = next(iter(successors[cur]))
            if cur not in successors:
                replaced.add(old)
        scopes = {f.scope for f in events if f.scope}
        scope = next(iter(scopes)) if len(scopes) == 1 else "UNKNOWN"
        stages = defaultdict(list)
        attention = set()
        if len(scopes) > 1 or set(successors) != replaced:
            attention.add("CONFLICT")
        waits = []
        stale = []
        obligations = set()
        superseded = replaced.copy()
        for _ in range(len(events)):
            inherited = {f.ref for f in events if f.parents and set(f.parents) <= superseded}
            if inherited <= superseded:
                break
            superseded.update(inherited)
        latest_runs = defaultdict(int)
        for f in events:
            if f.ci:
                pr, workflow, run, attempt, latest = f.ci
                key = (pr, workflow, f.sha)
                latest_runs[key] = max(latest_runs[key], run)
        for f in events:
            label = ""
            if f.ref in superseded:
                label = "HISTORICAL" if f.tier == "PULSE offline" else "SUPERSEDED"
            elif f.ci:
                pr, workflow, run, attempt, latest = f.ci
                if (heads[pr] != {f.sha} or attempt != latest
                        or run != latest_runs[pr, workflow, f.sha]):
                    label = "OLD / unmatched HEAD or attempt"
                else:
                    label = "CURRENT HEAD"
                    waits.append(f.queue_seconds)
            if not label and f.tier == "WakeHub owner receipt" and f.state == "PENDING_AUTHORITY":
                obligations.add("Waiting Â· pending authority")
            if not label and f.tier == "PULSE offline" and f.state == "WAIT_BRAIN":
                obligations.add("Waiting Â· offline checkpoint")
            if label in ("", "CURRENT HEAD") and f.state in {
                "HOLD", "FAILED", "FAILURE", "QUEUED", "TIMED_OUT", "ACTION_REQUIRED",
                "UNKNOWN_EFFECT", "WAIT_BRAIN", "UNRESOLVED", "CANCELLED", "BLOCKED",
            }:
                attention.add(f.state)
            date = instant(f.at)
            if f.state == "OPEN" and date and now and now - date > timedelta(days=14):
                stale.append(f.ref)
            stages[f.stage].append((label, f))
        pipeline = PRODUCTION if name.startswith("journey:") else DEVELOPMENT
        title = next((f.title for f in events if f.title), "")
        streams.append(dict(name=name, title=title, scope=scope, stages=dict(stages), pipeline=pipeline,
                            packages=sorted({f.package for f in events if f.package}),
                            stale=stale, attention=sorted(attention),
                            brain=next(iter(obligations)) if len(obligations) == 1 else "UNKNOWN",
                            waits=waits))
    return dict(streams=streams, loose=loose, refreshed=refreshed)
