"""Bounded observations. No owner constructors, private payload exports or subprocess shells."""
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

from .projection import Fact, instant

REPO = "trung-via/ai-commerce"
PLANS = {
    "WBS": "WORK_TREE_V1_1.json",
    "BQ": "WORK_TREE_B_QUALITY_001_V1_0.json",
    "Register": "ROADMAP_EXECUTION_REGISTER_V2_2.json",
    "Roadmap A": "ROADMAP_A_CREATIVE_FIRST_V1_0.json",
    "Roadmap B": "ROADMAP_B_PA2_PRODUCTION_RUNTIME_V2_0.md",
    "Improvement": "AI_COMMERCE_IMPROVEMENT_ROADMAP_2026_11_23.md",
}
BAD = (TypeError, KeyError, ValueError, AttributeError, RecursionError, OverflowError, IndexError)
PHASES = ("PRE_SEND", "CREATE_RESERVED", "TARGET_BOUND", "SEND_RESERVED", "UI_TURN_OBSERVED")


def identifier(s):
    if (not isinstance(s, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", s)
            or re.search(r"(?i)gh[pours]_|github_pat_|(?:^|:)sk-|bearer|token|password|secret", s)):
        raise ValueError
    return s


def digest(s):
    if not isinstance(s, str) or not re.fullmatch("[a-f0-9]{40}(?:[a-f0-9]{24})?", s):
        raise ValueError
    return s


def number(n):
    if type(n) is not int or not 0 < n < 2**63:
        raise ValueError
    return n


def stamp(t):
    return t if isinstance(t, str) and len(t) <= 40 and instant(t) else ""


def utc(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


def parse(raw):
    return json.loads(raw, object_pairs_hook=_unique)


def roadmap(repo):
    result = {}
    for key, filename in PLANS.items():
        try:
            path = repo / "docs" / "roadmap" / filename
            if not path.is_file() or path.is_symlink():
                raise ValueError
            with path.open("rb") as stream:
                raw = stream.read(1_000_001)
            if len(raw) > 1_000_000:
                raise ValueError
            text = raw.decode("utf-8-sig")
            data = parse(text) if filename.endswith(".json") else {}
            note = "Plan"
            if key == "WBS":
                items = [i for s in data["workstreams"] for i in s["work_items"]]
            elif key == "BQ":
                items = data["planning_packages"]
            elif key == "Register":
                items = data["package_executions"]
                note = "Historical package/lane snapshot " + identifier(data["audit_date"]) + " main@" + digest(data["source_main_sha"])
            elif key == "Roadmap A":
                items = [i for s in data["stages"] for i in s["packages"]]
            elif key == "Roadmap B":
                items = [{"id": k, "title": title} for k, title in
                         re.findall(r"^## \d+\. (B\d(?:-S)?) — (.+)$", text, re.M)]
            else:
                note = "Historical overlay 2026-11-23 " + re.search(r"main@[a-f0-9]{40}", text)[0]
                items = [{"id": k} for k in dict.fromkeys(re.findall(r"`([A-Z]+-\d+)`", text))]
            ids = [identifier(item["id"]) for item in items]
            if not ids:
                raise ValueError
            labels = []
            for item in items:
                title = item.get("title", item.get("source_state", ""))
                if (not isinstance(title, str) or len(title) > 180
                        or re.search(r"(?i)https?:|@|gh[pours]_|github_pat_|\bsk-|bearer|password|secret", title)):
                    title = ""
                labels.append(title.strip())
            result[key] = (note + " · file sha256 " + sha256(raw).hexdigest()[:12], ids, labels)
        except BAD + (OSError,):
            result[key] = ("UNAVAILABLE", [], [])
    return result


def reservation(ref, phase, parent="", **kwargs):
    if phase not in PHASES:
        raise ValueError
    return Fact(ref, "Native", "UNRESOLVED" if phase != PHASES[-1] else phase,
                detail=phase, parents=(parent,) if parent else (), **kwargs)


def _local(db, kind, observed):
    def rows(sql):
        return db.execute(sql + (" LIMIT 41" if kind == "wakehub" else " LIMIT 201"))

    if kind == "pulse":
        sha = digest(db.execute("SELECT source_sha FROM metadata LIMIT 1").fetchone()[0])
        for event, journey, at, state, transition in rows(
                "SELECT event_id,journey_id,at,kind,json_extract(payload,'$.kind') "
                "FROM records WHERE journey_id IS NOT NULL ORDER BY position DESC"):
            if state == "TRANSITION":
                state = "WAIT_BRAIN" if transition == "QA_PASSED" else identifier(transition)
            elif state == "EFFECT_RESERVED":
                state = "UNKNOWN_EFFECT"
            yield Fact(identifier(event), "PULSE", identifier(state), utc(at), sha,
                       root="journey:" + identifier(journey), tier="PULSE offline")
    elif kind == "production":
        routes = {"A10.M05": ("local_handoff", "A03", "a10-m05-to-a03"),
                  "A03.creative": ("package_handoff", "A04", "a03-to-a04"),
                  "A04.pulse_handoff": ("pulse_handoff", "PULSE", "a04-to-pulse-offline")}
        for seq, key, event, raw, completed in rows(
                "SELECT j.seq,j.key,j.kind,j.body,o.completed FROM journal j "
                "JOIN outbox o ON j.key=o.key ORDER BY j.seq DESC"):
            obj = parse(raw)
            spec = parse(completed)["spec"]
            stage = identifier(spec["stage_id"])
            ref = "production:" + str(number(seq))
            if stage not in routes or not spec.get(routes[stage][0]):
                yield Fact(ref, "Production", identifier(event), observed, tier="local observation")
                continue
            field, target, route = routes[stage]
            hand = spec[field]
            if (hand["route_id"] != route or spec["idempotency_key"] != key
                    or obj.get("spec", spec) != spec):
                raise ValueError
            detail = " ".join(identifier(hand[k]) for k in ("cycle_id", "job_id")) + " " + stage
            if event in ("ProductionStageReceipt.v1", "ProductionStageDispatched.v1"):
                if (obj.get("schema_version") != event or obj.get("spec") != spec
                        or obj.get("completed_sha256") != sha256(completed.encode()).hexdigest()):
                    raise ValueError
            if event == "ProductionStageReceipt.v1":
                if (obj.get("consumer_executed") is not True or obj.get("outcome") != "SUCCESS"
                        or obj.get("consumer_id") != spec["consumer_id"]
                        or obj.get("output_sha256") != spec["output_sha256"]):
                    raise ValueError
                detail += " " + identifier(obj["receipt_ref"])
                state = "CONSUMER_RECEIPT"
            elif event == "ProductionStageCompleted.v1":
                target, state = stage.split(".")[0], "PRODUCER_COMPLETED"
            elif event == "ProductionStageDispatched.v1":
                state = "DISPATCHED"
            elif event == "BrainDecisionAccepted.v1" and obj.get("accepted_state") == "READY_FOR_HUMAN_RELEASE":
                state = "LOCAL_DECISION_ACCEPTED"
                detail += " · external authority UNKNOWN"
            elif event == "UNKNOWN" and obj.get("reason") in ("RECEIVER_UNRESOLVED", "UNRESOLVED_INVOCATION"):
                state = "UNKNOWN_EFFECT"
            else:
                state = identifier(event)
            yield Fact(ref, target, state, observed, digest(hand["source_sha"]),
                       root="journey:" + identifier(hand["journey_id"]), detail=detail,
                       tier="local offline · observed")
    elif kind == "wakehub":
        if (db.execute("PRAGMA application_id").fetchone() != (0x57485231,)
                or db.execute("PRAGMA user_version").fetchone()[0] not in (2, 3)):
            raise ValueError
        for decision, packet, phase in rows(
                "SELECT decision_id,packet_id,json_extract(record,'$.phase') "
                "FROM project_wakes ORDER BY rowid DESC"):
            yield reservation("decision:" + digest(decision), phase, "packet:" + digest(packet),
                              at=observed, tier="WakeHub · observed")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' LIMIT 64")}
        if {"source_identities", "execution_source_events", "execution_requests"} <= tables:
            for oid, body_sha, execution in rows(
                    "SELECT json_extract(i.identity,'$.object_id'),json_extract(e.source_event,'$.body_sha256'),"
                    "r.execution_id "
                    "FROM source_identities i JOIN execution_source_events e USING(source_key) "
                    "JOIN execution_requests r ON r.execution_id=json_extract(e.source_event,'$.execution_id') "
                    "WHERE json_extract(i.identity,'$.repository_id')=1435558901 "
                    "AND json_extract(i.identity,'$.kind')='github-issue-created' "
                    "AND json_extract(e.source_event,'$.schema')='project-issue.v1' ORDER BY e.rowid DESC"):
                if not re.fullmatch("[a-f0-9]{32}", execution) or len(digest(body_sha)) != 64:
                    raise ValueError
                yield Fact(f"issue-body:{number(oid)}:{body_sha}", "Intent", "ADMITTED",
                           observed, root="execution:" + execution, tier="WakeHub · observed")
        if {"continuity_packets", "execution_attempts"} <= tables:
            packets = {}
            for packet, batch, action, attempt, run_id, run_attempt in rows(
                    "SELECT p.packet_id,a.batch_id,a.action_id,a.attempt_id,a.run_id,a.run_attempt "
                    "FROM continuity_packets p JOIN execution_attempts a USING(execution_id) "
                    "WHERE a.repository='trung-via/ai-commerce' ORDER BY p.rowid DESC"):
                parent = _attempt(batch, dict(action_id=action, attempt_id=attempt))
                packets.setdefault(digest(packet), []).append(parent)
                yield Fact("wake-attempt:" + parent, "Native", "REGISTERED", observed,
                           parents=(parent,), tier="WakeHub · observed",
                           link=f"actions/runs/{number(run_id)}/attempts/{number(run_attempt)}")
            for packet, parents in packets.items():
                yield Fact("packet:" + packet, "Brain Review", "PACKET", observed,
                           parents=tuple(sorted(parents)), tier="WakeHub · observed")
        if "owner_decision_receipts" in tables:
            for comment, packet, date, disposition in rows(
                    "SELECT comment_id,packet_id,created_at,disposition FROM owner_decision_receipts "
                    "ORDER BY rowid DESC"):
                state = {"CONTINUE": "PENDING_AUTHORITY", "RECORD_ONLY": "RECORD_ONLY"}[disposition]
                yield Fact("owner-comment:" + str(number(comment)), "Brain Review", state, stamp(date),
                           parents=("packet:" + digest(packet),), tier="WakeHub owner receipt")
        for event, sha, attempt, state in rows(
                "SELECT event_id,source_sha,attempt,json_extract(record,'$.status') "
                "FROM events ORDER BY rowid DESC"):
            yield Fact(identifier(event), "Native", identifier(state or "UNKNOWN"), observed,
                       digest(sha), detail="attempt " + str(number(attempt)), tier="WakeHub · observed")
    else:
        raise ValueError


def local(path, kind, observed):
    if not path:
        return "UNAVAILABLE", []
    try:
        path = Path(path).absolute()
        with ExitStack() as pins:
            def pin(file):
                if not file.is_file() or file.is_symlink() or file.stat().st_size > 512 * 1024**2:
                    raise ValueError
                return pins.enter_context(file.open("rb"))

            header = pin(path).read(100)
            if len(header) != 100 or not header.startswith(b"SQLite format 3\0"):
                raise ValueError
            if Path(str(path) + "-journal").exists():
                return "LOCKED", []
            if header[18:20] == b"\x02\x02":
                pin(Path(str(path) + "-wal"))
                side = Path(str(path) + "-shm")
                shm = pin(side).read(96)
                if len(shm) != 96 or shm[:48] != shm[48:] or not shm[12]:
                    raise ValueError
                # mode=ro can still update reader marks in writable shared memory.
                if os.access(side, os.W_OK):
                    return "UNAVAILABLE · writable WAL index", []
            elif (header[18:20] != b"\x01\x01"
                  or any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm"))):
                raise ValueError
            db = pins.enter_context(closing(sqlite3.connect(path.as_uri() + "?mode=ro",
                                                           uri=True, timeout=0.12)))
            deadline = time.monotonic() + 0.8
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 500)
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 262144)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='view' OR "
                          "upper(sql) LIKE 'CREATE VIRTUAL%' LIMIT 1").fetchone():
                raise ValueError
            facts = list(_local(db, kind, observed))
            if kind == "wakehub" and len(facts) >= 41:
                return "OBSERVED · possibly TRUNCATED (41 per query)", facts
            return ("TRUNCATED" if len(facts) >= 201 else "OBSERVED"), facts[:200]
    except sqlite3.Error as exc:
        return ("LOCKED" if re.search("busy|locked", str(exc), re.I) else "UNAVAILABLE"), []
    except BAD + (OSError,):
        return "UNAVAILABLE", []


def gh_get(endpoint):
    proc = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "GET", endpoint],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=6, shell=False,
        env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
             "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1", "GH_DEBUG": ""})
    if proc.returncode:
        if b"rate limit" in proc.stderr.lower() or b"HTTP 429" in proc.stderr:
            raise RuntimeError("RATE_LIMIT")
        raise OSError
    if len(proc.stdout) > 8_000_000:
        raise ValueError
    return parse(proc.stdout)


def _lineage(data, n):
    roots = set()
    for field, prefix in (("original_objective_id", "objective:"), ("objective_id", "objective:"),
                          ("work_item_id", "work:"), ("original_issue_number", "issue:")):
        if data.get(field):
            value = data[field]
            roots.add(prefix + (str(number(value)) if prefix == "issue:" else identifier(value)))
    return tuple(sorted(roots or {"issue:" + str(n)}))


def _attempt(batch, action):
    parts = [identifier(x) for x in (batch, action["action_id"], action["attempt_id"])]
    if any(":" in part for part in parts):
        raise ValueError
    return "attempt:" + ":".join(parts)


def _branch(attempt):
    return "ef02/candidate/" + sha256((REPO + ":" + identifier(attempt)).encode()).hexdigest()[:32]


def _request(issue, data):
    n = number(issue["number"])
    at = stamp(issue.get("created_at"))
    sha = digest(data["source_sha"]) if "source_sha" in data else ""
    root_ids = _lineage(data, n)
    binding = f"issue-body:{number(issue['id'])}:{sha256(issue['body'].encode()).hexdigest()}"
    artifacts = set()
    for action in data.get("actions", []):
        op = action.get("operation")
        if isinstance(op, dict) and "artifact_id" in op:
            artifacts.add(f"artifact:{number(op['artifact_id'])}:{number(op['run_id'])}:{number(op['run_attempt'])}")
    if artifacts and root_ids == (f"issue:{n}",):
        root_ids = ("",)
    scope = data.get("scope")
    if scope not in ("SOURCE_ONLY", "NATIVE_REQUIRED", "EXTERNAL"):
        scope = ""
    ref = "issue:" + str(n)
    for root in root_ids:
        parents = set(artifacts) | {binding}
        if root.startswith("issue:") and root != ref:
            parents.add(root)
            root = ""
        yield Fact(ref, "Intent", "REQUEST", at, sha, tuple(sorted(parents)), root=root, link=f"issues/{n}",
                   package=identifier(data["package_id"]) if data.get("package_id") else "", scope=scope)
    if data.get("kind") == "AI_COMMERCE_REMOTE_ACTION_BATCH":
        if (not sha or type(data["version"]) is not int or data["version"] != 1
                or not 1 <= len(data["actions"]) <= 32
                or len({a["action_id"] for a in data["actions"]}) != len(data["actions"])
                or len({a["attempt_id"] for a in data["actions"]}) != len(data["actions"])):
            raise ValueError
        for action in data["actions"]:
            prev = action.get("supersedes")
            replaces = _attempt(prev["batch_id"], prev) if prev else ""
            yield Fact(_attempt(data["batch_id"], action), "Implementation", "REQUESTED",
                       at, sha, (ref,), link=f"issues/{n}", replaces=replaces)


def _comment(issue, data, comment, pages):
    n = issue["number"]
    at = stamp(comment["created_at"])
    if not at or comment.get("updated_at", at) != at:
        raise ValueError
    link = f"issues/{n}#issuecomment-{number(comment['id'])}"
    text = comment["body"]
    parent = "issue:" + str(n)
    if text.startswith("AI_COMMERCE_PERSONAL_HOSTOPS_RESULT_V1\n"):
        row = parse(text.split("\n", 1)[1])
        sha = digest(row["source_sha"])
        if (row["issue_number"] != n or row["issue_id"] != issue["id"]
                or row["request_sha256"] != sha256(issue["body"].encode()).hexdigest()
                or row["operation"] != data["operation"] or row["remote_shell_enabled"] is not False
                or row["repository_id"] != 1435558901 or row["repository_owner_id"] != 301941572
                or data["schema"] != "ai-commerce.personal-hostops.v1"
                or row["workflow_ref"] != REPO + "/.github/workflows/issue-ingress.yml@refs/heads/main"
                or row["workflow_sha"] != sha):
            raise ValueError
        state = row["status"]
        if state not in ("OBSERVED", "BLOCKED", "HOLD", "UNKNOWN_EFFECT"):
            raise ValueError
        run, attempt = number(int(row["run_id"])), number(int(row["run_attempt"]))
        kwargs = dict(at=at, sha=sha, link=link, tier="HostOps receipt")
        yield Fact(link, "Native", state, parents=(parent,), detail=identifier(row["operation"]) + f" run {run}/{attempt}", **kwargs)
        if state == "OBSERVED" and row["operation"] == "wakehub_operational_snapshot":
            snap = row["wakehub_snapshot"]
            if (snap["schema"] != "WakeHubOperationalSnapshot.v1" or row["event_name"] != "issues"
                    or row["approval_channel"] != "CHATGPT_TO_AI_COMMERCE_ISSUE"):
                raise ValueError
            kwargs["at"] = utc(number(snap["observed_at_ms"]) / 1000)
            page = snap["journal"].get("reservation_inventory")
            if page and page["status"] == "OBSERVED":
                start, end = page["before"], page["next_before"]
                if (type(start) is not int or start < 0 or start != data["parameters"]["reservation_before"]
                        or len(page["rows"]) > 5 or (end is not None and start and number(end) >= start)):
                    raise ValueError
                cursor = str(number(end)) if end is not None else "end"
                ids = [number(item["rowid"]) for item in page["rows"]]
                if (ids != sorted(set(ids), reverse=True) or (start and ids and ids[0] >= start)
                        or (end is not None and (len(ids) != 5 or end != ids[-1]))):
                    raise ValueError
                yield Fact(link + ":page", "Native", "PAGE READ", parents=(link,),
                           detail=f"{start} → {cursor} · completion UNKNOWN", **kwargs)
                for item in page["rows"]:
                    yield reservation(link + ":" + str(number(item["rowid"])), item["phase"], link, **kwargs)
        return
    if data.get("kind") != "AI_COMMERCE_REMOTE_ACTION_BATCH":
        return
    actions = {a["action_id"]: a for a in data["actions"]}
    batch = data["batch_id"]
    if text.startswith("{"):
        packet = parse(text)
        if (packet.get("kind") != "AI_COMMERCE_REMOTE_BATCH_RESULT" or packet["version"] != 1
                or packet["batch_id"] != batch or packet["source_sha"] != data["source_sha"]):
            return
        for item in packet["actions"][:32]:
            action = actions[item["action_id"]]
            if action["attempt_id"] != item["attempt_id"]:
                raise ValueError
            yield Fact(link + ":" + item["action_id"], "Implementation", identifier(item["status"]),
                       at, data["source_sha"], (_attempt(batch, action),), link=link)
        return
    lines = text.splitlines()
    if not lines or not re.fullmatch(r"EF02 (?:reasoning )?batch " + re.escape(batch) + r": [A-Z_0-9]+", lines[0]):
        return
    run = number(int(re.fullmatch(r"GitHub workflow run: (\d+)", lines[1])[1]))
    for line in lines[3:36]:
        match = re.fullmatch(r"- ([\w.-]+): ([A-Z_0-9]+)(?: \(refs/heads/(ef02/candidate/[a-f0-9]{32})\))?", line)
        if match:
            action = actions[match[1]]
            if match[3] and match[3] != _branch(action["attempt_id"]):
                raise ValueError
            yield Fact(link + ":" + match[1], "Implementation", identifier(match[2]), at,
                       data["source_sha"], (_attempt(batch, action),), detail=f"run {run}", link=link)
    for art in pages(f"actions/runs/{run}/artifacts", "artifacts"):
        match = re.fullmatch(f"ef02-results-{run}-([1-9][0-9]*)", art["name"])
        if match and art["workflow_run"]["id"] == run:
            attempt = number(int(match[1]))
            yield Fact(f"artifact:{number(art['id'])}:{run}:{attempt}", "Implementation",
                       "EXPIRED" if art["expired"] else "METADATA ONLY", stamp(art["created_at"]),
                       digest(art["workflow_run"]["head_sha"]), (parent,),
                       link=f"actions/runs/{run}/attempts/{attempt}")


def _pull(pr, branches):
    n = number(pr["number"])
    ref = f"pr:{n}"
    head = digest(pr["head"]["sha"])
    inputs = set()
    if (pr["head"].get("repo") or {}).get("full_name") == REPO:
        inputs.update(branches.get(pr["head"]["ref"], ()))
    if pr["user"]["login"] == "trung-via" and (pr.get("body") or "").startswith("{"):
        body = parse(pr["body"])
        if body.get("issue_number"):
            inputs.add("issue:" + str(number(body["issue_number"])))
        if body.get("attempt_id"):
            inputs.add(_attempt(body["batch_id"], body))
    state = {"open": "OPEN", "closed": "CLOSED"}[pr["state"]]
    yield Fact(ref, "Implementation", state, stamp(pr["updated_at"]), head, tuple(sorted(inputs)),
               head=head, link=f"pull/{n}")
    if stamp(pr.get("merged_at")) and pr.get("merge_commit_sha"):
        yield Fact(ref + ":merge", "Protected Merge", "MERGED · protection UNKNOWN",
                   pr["merged_at"], digest(pr["merge_commit_sha"]), (ref,), link=f"pull/{n}")


def _ci(run, get):
    rid, latest = number(run["id"]), number(run["run_attempt"])
    for attempt in range(latest, max(0, latest - 2), -1):
        path = f"actions/runs/{rid}/attempts/{attempt}"
        item = get(path)
        if (item.get("id") != rid or item.get("run_attempt") != attempt
                or item.get("head_sha") != run["head_sha"] or item.get("workflow_id") != run["workflow_id"]):
            raise ValueError
        sha = digest(item["head_sha"])
        prs = tuple(sorted({"pr:" + str(number(p["number"])) for p in item["pull_requests"]
                            if p["head"]["sha"] == sha and p["base"]["repo"]["id"] == 1435558901}))
        status = identifier(item["conclusion"] or item["status"]).upper()
        start, created = instant(item.get("run_started_at")), instant(item.get("created_at"))
        wait = int((start - created).total_seconds()) if attempt == 1 and start and created and start >= created else None
        yield Fact(path, "Verification", status, stamp(item["updated_at"]), sha, prs,
                   ci=(prs[0] if len(prs) == 1 else "", number(item["workflow_id"]), rid, attempt, latest),
                   queue_seconds=wait, link=path, detail="workflow " + str(item["workflow_id"]))


def github(fetch=gh_get):
    """Cap collections, fan-out and elapsed acquisition independently."""
    facts, branches, coverage = [], {}, {}
    deadline = time.monotonic() + 35
    calls = 0

    def get(path):
        nonlocal calls
        if calls >= 50 or time.monotonic() >= deadline or "rate" in coverage:
            coverage["budget"] = "TRUNCATED"
            return {}
        calls += 1
        try:
            return fetch(f"repos/{REPO}/{path}")
        except RuntimeError:
            coverage["rate"] = "RATE_LIMIT"
        except BAD + (OSError, subprocess.SubprocessError):
            coverage["API"] = "UNAVAILABLE"
        return {}

    def pages(path, key="", query=""):
        for page in (1, 2):
            data = get(f"{path}?{query}per_page=20&page={page}")
            items = data.get(key) if key and isinstance(data, dict) else data
            if not isinstance(items, list):
                coverage[path] = "UNAVAILABLE"
                return
            for item in items[:20]:
                if isinstance(item, dict):
                    yield item
                else:
                    coverage[path] = "MALFORMED"
            if len(items) < 20:
                return
        coverage[path] = "TRUNCATED"

    def collect(generator):
        try:
            facts.extend(list(generator))
        except BAD:
            coverage["records"] = "MALFORMED / incomplete"

    try:
        coverage["main"] = digest(get("git/ref/heads/main")["object"]["sha"])
    except BAD:
        coverage["main"] = "UNAVAILABLE"
    issues = list(pages("issues", query="state=all&sort=updated&direction=desc&"))
    pulls = list(pages("pulls", query="state=all&sort=updated&direction=desc&"))
    runs = list(pages("actions/runs", "workflow_runs"))
    for issue in issues:
        if "pull_request" in issue:
            continue
        try:
            n = number(issue["number"])
            if issue["user"]["login"] != "trung-via" or not (issue.get("body") or "").lstrip().startswith("{"):
                facts.append(Fact(f"issue:{n}", "Intent", "UNKNOWN", stamp(issue.get("updated_at")), link=f"issues/{n}"))
                continue
            data = parse(issue["body"])
            if (data.get("kind") != "AI_COMMERCE_REMOTE_ACTION_BATCH"
                    and data.get("schema") != "ai-commerce.personal-hostops.v1"):
                facts.append(Fact(f"issue:{n}", "Intent", "UNKNOWN", link=f"issues/{n}"))
                continue
            request = list(_request(issue, data))
            facts.extend(request)
            if data.get("kind") == "AI_COMMERCE_REMOTE_ACTION_BATCH":
                for a in data["actions"]:
                    branches.setdefault(_branch(a["attempt_id"]), set()).add(_attempt(data["batch_id"], a))
            if issue.get("comments"):
                for c in pages(f"issues/{n}/comments"):
                    if c.get("user", {}).get("login") == "github-actions[bot]" and c["user"].get("type") == "Bot":
                        collect(_comment(issue, data, c, pages))
        except BAD:
            coverage["issue records"] = "MALFORMED / incomplete"
    for p in pulls[:12]:
        try:
            n = number(p["number"])
            detail = get(f"pulls/{n}")
            if detail["number"] != n:
                raise ValueError
            collect(_pull(detail, branches))
        except BAD:
            coverage["PR details"] = "UNAVAILABLE"
    associated = [run for run in runs if run.get("pull_requests")]
    for run in associated[:12]:
        collect(_ci(run, get))
        if type(run.get("run_attempt")) is int and run["run_attempt"] > 2:
            coverage["attempts"] = "TRUNCATED"
    if len(pulls) > 12 or len(associated) > 12:
        coverage["details"] = "TRUNCATED"
    coverage["GitHub"] = (f"{calls} GET attempts · recent issues/PRs/PR-linked runs · "
                          "≤2 × 20 per list · ≤12 details · last two attempts · partial")
    return facts, coverage
