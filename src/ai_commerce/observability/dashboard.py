"""Static local report. All navigation is constructed here from typed references."""
from html import escape
import re

from .projection import PRODUCTION, instant
from .readers import REPO

MARKER = "<!doctype html><!-- AI Commerce HOV01 generated report -->"
HEADER = MARKER + """<html lang="en"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI Commerce · Mission control</title>
<style>
*{box-sizing:border-box}body{margin:auto;padding:3vw;max-width:1450px;background:#f3f5f6;
font:16px/1.5 system-ui;color:#192e40;overflow-wrap:anywhere}
h1,h2,h3,p{margin:.45em 0}h1{letter-spacing:-.04em;font-size:clamp(2rem,5vw,4rem)}
header{border-top:6px solid #12716c;padding:1rem 0}small,time{color:#486279}
article,details{margin:1rem 0;background:white;padding:1rem;border:1px solid #d3dfe5;border-radius:10px}
summary,label{cursor:pointer;font-weight:600}label{padding-right:1rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr));gap:.5rem}
section{background:#f2f6f8;padding:.75rem;border-radius:6px}a{color:#005e78}
.warn{color:#933d13;font-weight:600}li{margin:.5rem 0}ul{padding-left:1.1rem}
#dev:checked~main .prod,#prod:checked~main .dev,#attention:checked~main article:not(.flag){display:none}
code{font-size:.87em}b{color:#125d5a}
</style><body>"""


def evidence(f, refreshed=""):
    ref = escape(f.ref)
    if re.fullmatch(r"(?:issues/[1-9]\d*(?:#issuecomment-[1-9]\d*)?|pull/[1-9]\d*(?:#pullrequestreview-[1-9]\d*)?|"
                    r"actions/runs/[1-9]\d*/attempts/[1-9]\d*)", f.link):
        ref = f'<a rel="noreferrer" href="https://github.com/{REPO}/{f.link}">{ref}</a>'
    meta = " · ".join(x for x in (f.tier, f.title, f.at or "time UNKNOWN", f.sha or "version UNKNOWN", f.detail) if x)
    if f.tier == "HostOps receipt":
        now, observed = instant(refreshed), instant(f.at)
        age = int((now - observed).total_seconds()) if now and observed and now >= observed else None
        meta += f" · age {age}s" if age is not None else " · age UNKNOWN"
    return f"<strong>{escape(f.state)}</strong> {ref}<br><small>{escape(meta)}</small>"


def render(model, plans, coverage):
    refreshed = model["refreshed"]
    out = [HEADER, "<header><b>AI COMMERCE / LOCAL OBSERVATION</b><h1>Mission control</h1>",
           f"<time>Refreshed {escape(model['refreshed'])}</time> · Rerun to refresh",
           "<p>Partial evidence only. Research without a durable reference, native gaps and "
           "external outcomes remain UNKNOWN. Open PRs may be historical.</p></header>",
           "<details open><summary>Source coverage</summary><ul>"]
    for key, status in coverage.items():
        out.append(f"<li>{escape(key)} · {escape(status)}</li>")
    out.append("</ul></details><h2>Roadmap</h2><p>WBS and BQ are independent plans. "
               "Historical records do not measure current progress.</p>")
    ids = set()
    for key, (note, items, labels) in plans.items():
        if key in ("WBS", "BQ", "Roadmap A", "Roadmap B"):
            ids.update(items)
        count = str(len(items)) if items else "UNKNOWN"
        out.append(f"<details><summary>{escape(key)} · {count} · {escape(note)}</summary><div class=grid>")
        for item, label in zip(items, labels):
            out.append(f"<section><b>{escape(item)}</b> {escape(label)}</section>")
        out.append("</div></details>")
    out.append("""<h2>Workstreams</h2><p>Attention lists observed signals. Stale means an open PR
    last updated over 14 days ago, a heuristic only. CI refers to individual workflow attempts.</p>
    <input type=radio name=view id=all checked><label for=all>All</label>
    <input type=radio name=view id=dev><label for=dev>Development</label>
    <input type=radio name=view id=prod><label for=prod>Production</label>
    <input type=radio name=view id=attention><label for=attention>Attention</label><main>""")
    waits = []
    stale = []
    for s in model["streams"]:
        production = s["pipeline"] == PRODUCTION
        kind = "Production" if production else "Development"
        flags = s["attention"] + ["Stale " + x for x in s["stale"]]
        stale.extend(s["stale"])
        waits.extend(s["waits"])
        packages = ", ".join(p for p in s["packages"] if p in ids) or "UNLINKED to roadmap"
        heading = " · ".join(filter(None, (s["name"], s["title"])))
        if s["name"].startswith(("issue:", "pr:")):
            heading += " · UNLINKED to original objective"
        out.append(f'<article class="{"prod" if production else "dev"} {"flag" if flags else ""}">'
                   f'<b>{kind} · {escape(s["scope"])} · {escape(packages)}</b>'
                   f'<h3>{escape(heading)}</h3>Brain obligation · {escape(s["brain"])}'
                   f'<p class="warn">{escape(" · ".join(flags))}</p><div class="grid">')
        for stage in dict.fromkeys((*s["pipeline"], *s["stages"])):
            out.append(f"<section><b>{escape(stage)}</b>")
            entries = s["stages"].get(stage)
            if entries:
                out.append("<ul>")
                for label, f in entries:
                    out.append(f"<li>{escape(label)} {evidence(f, refreshed)}</li>")
                out.append("</ul>")
            elif stage in ("Native", "Operational Proof") and s["scope"] == "SOURCE_ONLY":
                out.append("<p>N/A · source only</p>")
            else:
                out.append("<p>UNKNOWN</p>")
            out.append("</section>")
        out.append("</div></article>")
    if not model["streams"]:
        out.append("<p>Journey coverage UNKNOWN</p>")
    out.append("</main><details><summary>Unlinked, conflicting and stale evidence</summary><ul>")
    for reason, f in model["loose"]:
        out.append(f"<li>{escape(reason)} · {evidence(f, refreshed)}</li>")
    out.extend(f"<li>Stale · {escape(ref)}</li>" for ref in stale)
    known = [w for w in waits if w is not None]
    wait = (f"{sum(known) / len(known):.1f} seconds ({len(known)} observed attempts)"
            if waits and len(waits) == len(known) else "UNKNOWN · missing start or creation times")
    out.append("</ul></details><h2>Measurement coverage</h2>"
               f"<p>Mean queue wait for linked current CI attempts · {wait}</p>"
               "<p>Lead time, rework, model usage and human intervention · UNKNOWN. "
               "End-to-end milestones, complete attempt counts and usage receipts are unavailable.</p>"
               "</body></html>")
    return "".join(out)
