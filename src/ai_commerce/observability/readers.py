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
        # A journal position, not a timestamp or event name, orders a journey.
        # The bounded descending slice contains the newest row of every included
        # journey. Keep older observations as evidence, not current obligations.
        recent = list(rows(
            "SELECT event_id,journey_id,at,kind,json_extract(payload,'$.kind') "
            "FROM records WHERE journey_id IS NOT NULL ORDER BY position DESC"))
        previous = {}
        reserved = set()
        facts = []
        for event, journey, at, kind, transition in reversed(recent):
            root = "journey:" + identifier(journey)
            ref = identifier(event)
            state = kind
            if kind == "TRANSITION":
                state = {"QA_PASSED": "WAIT_BRAIN", "START": "RUNNING",
                         "OUTPUT_READY": "TECHNICAL_QA", "STOP": "STOPPED"}.get(
                             identifier(transition), transition)
            elif kind == "JOURNEY_CREATED":
                state = "INPUT_VALIDATED"
            elif kind in ("EFFECT_RESERVED", "MODELED_OBSERVATION"):
                # Offline modeled observations, even CONFIRMED, never prove
                # provider effects. The reservation remains unresolved.
                reserved.add(root)
            if root in reserved:
                state = "UNKNOWN_EFFECT"
            detail = identifier(transition) if kind == "TRANSITION" else identifier(kind)
            facts.append(Fact(ref, "PULSE", identifier(state), utc(at), sha,
                              root=root, tier="PULSE offline", detail=detail,
                              replaces=previous.get(root, "")))
            previous[root] = ref
        yield from reversed(facts)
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
            journal = Path(str(path) + "-journal")
            if os.path.lexists(journal):
                # PERSIST invalidates the first 28 bytes at commit. Never request recovery.
                prefix = pin(journal).read(28)
                if prefix not in (b"", bytes(28)) or header[18:20] != b"\x01\x01":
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


def _title(item):
    title = item.get("title")
    if (not isinstance(title, str) or item.get("user", {}).get("login") != "trung-via"
            or not re.fullmatch(r"[\w .,:+#()\[\]·–—-]{1,120}", title)
            or re.search(r"(?i)gh[pours]_|github_pat_|sk-|bearer|token|password|secret|credential|"
                         r"prompt|instruction|private|api[ _-]?key|https?:|www\.|\w\.[a-z]{2,}\b|"
                         r"[a-z0-9_-]{32,}", title)):
        return ""
    return title.strip()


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
                   title=_title(issue), package=identifier(data["package_id"]) if data.get("package_id") else "", scope=scope)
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
                       at, sha, (ref,), link=f"issues/{n}", replaces=replaces,
                       detail="Delivery requested CANDIDATE_BRANCH"
                       if action.get("delivery") == "CANDIDATE_BRANCH" else "")


def _wake_snapshot_facts(snap, link, kwargs):
    """Project closed public receipt fields, never local paths or arbitrary payloads.

    The existing protected HostOps publisher owns receipt sanitization and event
    binding. A bounded journal scan is not a complete reservation inventory.
    Older receipts may only carry a page, so leave absent sections unobserved.
    """
    journal = snap["journal"]
    if "status" in journal:
        status = journal["status"]
        if status not in ("OBSERVED", "ABSENT", "LOCKED", "MALFORMED", "UNSUPPORTED",
                          "UNAVAILABLE", "TIMEOUT", "WAL_SIDECARS_UNAVAILABLE", "CONFIG_UNVERIFIED"):
            raise ValueError
        detail = "WakeHub journal · " + status + " · inventory completeness UNKNOWN"
        state = "UNKNOWN"
        observed = status == "OBSERVED" and journal.get("tables", {}).get("project_wakes") == "OBSERVED"
        summary = journal.get("unresolved", {})
        if "reservation_inventory" in journal:
            if "reconciliation" in summary:
                raise ValueError
            detail = "WakeHub journal · reservation page · inventory completeness UNKNOWN"
        elif observed or "reconciliation" in summary:
            from ai_commerce.hostops_v3.personal import _valid_wake_census_context, _valid_wake_summary

            if not _valid_wake_summary(summary):
                raise ValueError
            counts = summary["counts"]
            scanned, malformed = summary["scanned"], summary["malformed"]
            active = "UNKNOWN"
            detail = ("WakeHub journal · historical bounded scan " + str(scanned)
                      + " · " + ", ".join(f"{phase}={counts[phase]}" for phase in PHASES[:-1])
                      + f" · malformed={malformed} · truncated={summary['truncated']}")
            if "reconciliation" in summary:
                rec = summary["reconciliation"]
                complete = observed and not summary["truncated"]
                if complete:
                    detail += " · complete phase census"
                else:
                    detail += f" · {status} · partial phase census · completeness UNKNOWN"
                if "partition" in rec:
                    if not _valid_wake_census_context(journal):
                        raise ValueError
                    totals = {k: sum(v.values()) for k, v in rec["partition"].items()}
                    detail += " · " + ", ".join(f"{k}={n}" for k, n in totals.items())
                    eligible = rec["unreserved_eligible"] if complete else None
                    detail += f" · unreserved_eligible={eligible if eligible is not None else 'UNKNOWN'}"
                    if totals["production_reconciliation_candidate"]:
                        detail += " · production scope UNKNOWN"
                    elif eligible is False and not totals["unclassified"]:
                        active = "none observed"
                        state = "OBSERVED"
                detail += f" · exceptions_truncated={rec['exceptions_truncated']}"
            else:
                detail += " · not a complete inventory"
            detail += " · active backlog " + active
        yield Fact(link + ":journal", "Native", state, parents=(link,), detail=detail, **kwargs)
    if "supervisor" in snap:
        section = snap["supervisor"]
        status = section["status"]
        health = section["health"]
        if status not in ("OBSERVED", "UNAVAILABLE", "CHANGED"):
            raise ValueError
        if health not in (None, "HEALTH_ABSENT", "HEALTH_MATCH_LIVE", "HEALTH_MATCH_STALE",
                          "HEALTH_MATCH_PROCESS_UNVERIFIED", "HEALTH_FOREIGN", "HEALTH_UNCORRELATED",
                          "HEALTH_MALFORMED", "HEALTH_UNREADABLE"):
            raise ValueError
        if (health is not None) != (status == "OBSERVED"):
            raise ValueError
        yield Fact(link + ":supervisor", "Native", health or "UNKNOWN", parents=(link,),
                   detail="Supervisor · " + status, **kwargs)
    if "cdp_9444" in snap:
        section = snap["cdp_9444"]
        status, ready = section["status"], section["infrastructure_ready"]
        if status not in ("OBSERVED", "UNKNOWN") or type(ready) is not bool:
            raise ValueError
        if ready and (status != "OBSERVED" or section["code"] != "CDP_PROTOCOL_HEALTHY"
                      or section["devtools_protocol_ok"] is not True
                      or type(section["listener_count"]) is not int or section["listener_count"] != 1):
            raise ValueError
        yield Fact(link + ":cdp9444", "Native", "INFRASTRUCTURE_READY" if ready else "UNKNOWN",
                   parents=(link,), detail="CDP 9444 · " + status + " · exact chat/Send not inferred", **kwargs)
    if "ef02" in snap:
        section = snap["ef02"]
        status = section["status"]
        if status not in ("OBSERVED", "UNAVAILABLE"):
            raise ValueError
        for name in ("ef02_01", "ef02_02"):
            item = section[name]
            if (item is not None) != (status == "OBSERVED"):
                raise ValueError
            task = "UNKNOWN"
            detail = name + " · " + status
            if item is not None:
                task, count = item["task"], item["listener_count"]
                if (task not in ("RUNNING", "READY", "DISABLED", "QUEUED", "NOT_REGISTERED")
                        or type(count) is not int or not 0 <= count <= 10):
                    raise ValueError
                detail += " · listeners=" + str(count) + " · model availability not inferred"
            yield Fact(link + ":" + name, "Native", task, parents=(link,), detail=detail, **kwargs)


def _comment(issue, data, comment, pages, get):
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
            yield from _wake_snapshot_facts(snap, link, kwargs)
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
                       at, data["source_sha"], (_attempt(batch, action),), link=link,
                       tier="Typed status summary · artifact contents unverified")
        return
    lines = text.splitlines()
    if not lines or not re.fullmatch(r"EF02 (?:reasoning )?batch " + re.escape(batch) + r": [A-Z_0-9]+", lines[0]):
        return
    run = number(int(re.fullmatch(r"GitHub workflow run: (\d+)", lines[1])[1]))
    # The text carries a run ID but no attempt. A rerun is ambiguous.
    latest = get(f"actions/runs/{run}")
    meta = (get(f"actions/runs/{run}/attempts/1")
            if isinstance(latest, dict) and type(latest.get("run_attempt")) is int
            and latest["run_attempt"] == 1 else {})
    bound = (isinstance(meta, dict) and type(meta.get("id")) is int and meta["id"] == run
             and latest.get("id") == run and latest.get("head_sha") == data["source_sha"]
             and meta.get("run_attempt") == 1 and type(meta.get("run_attempt")) is int
             and meta.get("head_sha") == data["source_sha"]
             and meta.get("status") == "completed"
             and meta.get("workflow_id") == latest.get("workflow_id")
             and type(meta.get("workflow_id")) is int
             and meta.get("path") == latest.get("path")
             and meta.get("event") == latest.get("event")
             and isinstance(meta.get("repository"), dict)
             and meta["repository"].get("full_name") == REPO
             and meta.get("repository", {}).get("id") == 1435558901
             and (meta.get("path"), meta.get("event")) in {
                 (".github/workflows/issue-ingress.yml", "issues"),
                 (".github/workflows/ef02-batch.yml", "workflow_dispatch")})
    matched = False
    for line in lines[3:36]:
        match = re.fullmatch(r"- ([\w.-]+): ([A-Z_0-9]+)(?: \(refs/heads/(ef02/candidate/[a-f0-9]{32})\))?", line)
        if match:
            action = actions[match[1]]
            if match[3] and match[3] != _branch(action["attempt_id"]):
                raise ValueError
            matched = True
            yield Fact(link + ":" + match[1], "Implementation", identifier(match[2]), at,
                       data["source_sha"], (_attempt(batch, action),) if bound else (),
                       detail=f"run {run}" + ("/1" if bound else " · attempt UNKNOWN"), link=link,
                       tier="Bot status summary · artifact contents unverified")
    if not bound or not matched:
        return
    for art in pages(f"actions/runs/{run}/artifacts", "artifacts"):
        workflow = art["workflow_run"]
        if (art["name"] == f"ef02-results-{run}-1" and workflow["id"] == run
                and workflow["head_sha"] == data["source_sha"]
                and workflow.get("repository_id", 1435558901) == 1435558901
                and workflow.get("run_attempt", 1) == 1
                and type(art["expired"]) is bool):
            yield Fact(f"artifact:{number(art['id'])}:{run}:1", "Implementation",
                       "EXPIRED" if art["expired"] else "METADATA ONLY", stamp(art["created_at"]),
                       data["source_sha"], (parent,), detail="Contents unverified",
                       link=f"actions/runs/{run}/attempts/1")


def _pull(pr, branches, partial=False):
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
               head=head, link=f"pull/{n}", root="" if inputs else ref, title=_title(pr),
               tier="GitHub PR list · PARTIAL" if partial else "GitHub")
    if not partial and stamp(pr.get("merged_at")) and pr.get("merge_commit_sha"):
        yield Fact(ref + ":merge", "Protected Merge", "MERGED · protection UNKNOWN",
                   pr["merged_at"], digest(pr["merge_commit_sha"]), (ref,), link=f"pull/{n}")


def _decision(pr, pages, coverage):
    n = pr["number"]
    ref = f"pr:{n}"
    head = pr["head"]["sha"]
    base = pr.get("base") or {}
    current = (pr["state"] == "open" and base.get("ref") == "main"
               and (base.get("repo") or {}).get("full_name", REPO) == REPO
               and (base.get("repo") or {}).get("id", 1435558901) == 1435558901
               and base.get("sha") == coverage.get("main") and len(head) == 40
               and len(base.get("sha") or "") == 40)
    pattern = r"AI_COMMERCE_BRAIN_REVIEW_(PASS|HOLD)_V1\npr=([1-9]\d*)\nhead_sha=([a-f0-9]{40})\nbase_sha=([a-f0-9]{40})"
    records = {}
    for review, path in enumerate((f"issues/{n}/comments", f"pulls/{n}/reviews")):
        for row in pages(path):
            if (row.get("user", {}).get("login") != "trung-via"
                    or row.get("author_association") != "OWNER"):
                continue
            match = re.fullmatch(pattern, (row.get("body") or "").strip())
            if not match:
                continue
            state, target, revision, baseline = match.groups()
            key = (review, number(row["id"]))
            exact = (current and target == str(n) and revision == head and baseline == base["sha"])
            if review:
                if row.get("state") != "COMMENTED":
                    continue
                exact = exact and row.get("commit_id") == revision
            value = (state, exact, revision, baseline, stamp(row.get("submitted_at" if review else "created_at")))
            if key in records and records[key] != value:
                coverage[path] = "CONFLICT"
            records[key] = value
        if path in coverage:
            current = False
    last = max((i for r, i in records if not r), default=None)
    decision = "UNKNOWN"
    for (review, i), (state, exact, revision, baseline, at) in records.items():
        if review:
            label = "Review signal" if exact else "Historical / unmatched review"
            link = f"pull/{n}#pullrequestreview-{i}"
        else:
            label = "Historical / unmatched directive"
            if i == last and exact and current:
                decision = state
                label = "Current owner directive"
            link = f"issues/{n}#issuecomment-{i}"
        yield Fact(link, "Brain Review", label + " " + state, at, revision, (ref,),
                   detail="base " + baseline, link=link)
    yield Fact(ref + ":brain", "Brain Review", decision, sha=head, parents=(ref,),
               detail="Owner decision · protected gate UNKNOWN", link=f"pull/{n}")


def _ci_fact(item, latest, partial=False):
    rid, attempt = number(item["id"]), number(item["run_attempt"])
    path = f"actions/runs/{rid}/attempts/{attempt}"
    sha = digest(item["head_sha"])
    prs = {number(p["number"]) for p in item.get("pull_requests") or []
           if p["head"]["sha"] == sha and p["base"]["repo"]["id"] == 1435558901}
    parent = f"pr:{prs.pop()}" if len(prs) == 1 and len(sha) == 40 else ""
    status = identifier(item["conclusion"] or item["status"]).upper()
    start, created = instant(item.get("run_started_at")), instant(item.get("created_at"))
    wait = int((start - created).total_seconds()) if attempt == 1 and start and created and start >= created else None
    return Fact(path, "Verification", status, stamp(item["updated_at"]), sha,
                (parent,) if parent else (), ci=(parent, number(item["workflow_id"]), rid, attempt, latest),
                queue_seconds=wait, link=path, detail="workflow " + str(item["workflow_id"]),
                tier="GitHub CI list · PARTIAL" if partial else "GitHub")


def _ci(run, get, coverage):
    rid, latest = number(run["id"]), number(run["run_attempt"])
    for attempt in range(latest, max(0, latest - 2), -1):
        item = get(f"actions/runs/{rid}/attempts/{attempt}")
        if (not isinstance(item, dict) or item.get("id") != rid or item.get("run_attempt") != attempt
                or not item.get("status") or "conclusion" not in item
                or item.get("head_sha") != run["head_sha"] or item.get("workflow_id") != run["workflow_id"]):
            coverage["CI attempts"] = "PARTIAL · detail unavailable or mismatched"
            if attempt == latest:
                yield _ci_fact(run, latest, True)
            continue
        fact = _ci_fact(item, latest)
        if fact.parents and fact.parents != _ci_fact(run, latest).parents:
            coverage["CI linkage"] = "UNLINKED · conflicting PR metadata"
            fact = _ci_fact(dict(item, pull_requests=[]), latest)
        if not fact.parents:
            coverage["CI linkage"] = "UNLINKED · missing exact PR/head"
        yield fact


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
            return True
        except BAD:
            coverage["records"] = "MALFORMED / incomplete"
            return False

    try:
        coverage["main"] = digest(get("git/ref/heads/main")["object"]["sha"])
    except BAD:
        coverage["main"] = "UNAVAILABLE"
    issues = list(pages("issues", query="state=all&sort=updated&direction=desc&"))
    pulls = list(pages("pulls", query="state=all&sort=updated&direction=desc&"))
    runs = list(pages("actions/runs", "workflow_runs"))
    pending = []
    for issue in issues:
        if "pull_request" in issue:
            continue
        try:
            n = number(issue["number"])
            if issue["user"]["login"] != "trung-via" or not (issue.get("body") or "").lstrip().startswith("{"):
                facts.append(Fact(f"issue:{n}", "Intent", "UNKNOWN", stamp(issue.get("updated_at")), link=f"issues/{n}", title=_title(issue)))
                continue
            data = parse(issue["body"])
            if (data.get("kind") != "AI_COMMERCE_REMOTE_ACTION_BATCH"
                    and data.get("schema") != "ai-commerce.personal-hostops.v1"):
                facts.append(Fact(f"issue:{n}", "Intent", "UNKNOWN", link=f"issues/{n}", title=_title(issue)))
                continue
            request = list(_request(issue, data))
            facts.extend(request)
            if data.get("kind") == "AI_COMMERCE_REMOTE_ACTION_BATCH":
                for a in data["actions"]:
                    branches.setdefault(_branch(a["attempt_id"]), set()).add(_attempt(data["batch_id"], a))
            if issue.get("comments"):
                pending.append((issue, data))
        except BAD:
            coverage["issue records"] = "MALFORMED / incomplete"

    # Round-robin detail lanes. List observations survive a depleted detail budget.
    associated = []
    for run in runs:
        if run.get("pull_requests"):
            associated.append(run)
        else:
            coverage["CI linkage"] = "UNLINKED · missing exact PR/head"
            try:
                facts.append(_ci_fact(run, run["run_attempt"], True))
            except BAD:
                coverage["CI records"] = "MALFORMED / incomplete"
    counts = dict(PR=0, CI=0, Brain=0, Issues=0)
    for index in range(max(len(pulls), len(associated), len(pending), 0)):
        detail = None
        if index < len(pulls):
            p = pulls[index]
            try:
                n = number(p["number"])
                candidate = get(f"pulls/{n}") if index < 12 else {}
                if (isinstance(candidate, dict) and candidate.get("number") == n
                        and candidate.get("head", {}).get("sha") == p.get("head", {}).get("sha")):
                    detail = candidate
                    counts["PR"] += 1
                else:
                    coverage["PR details"] = "PARTIAL · list only"
                facts.extend(list(_pull(detail or p, branches, detail is None)))
            except BAD:
                coverage["PR records"] = "MALFORMED / incomplete"
                if detail:
                    counts["PR"] -= 1
                    collect(_pull(p, branches, True))
                detail = None
        if index < len(associated):
            run = associated[index]
            if index < 12 and calls < 50 and time.monotonic() < deadline:
                if collect(_ci(run, get, coverage)):
                    counts["CI"] += 1
            else:
                try:
                    facts.append(_ci_fact(run, run["run_attempt"], True))
                except BAD:
                    coverage["CI records"] = "MALFORMED / incomplete"
            if type(run.get("run_attempt")) is int and run["run_attempt"] > 2:
                coverage["attempts"] = "TRUNCATED"
        if detail:
            complete = collect(_decision(detail, pages, coverage))
            if complete and f"issues/{n}/comments" not in coverage and f"pulls/{n}/reviews" not in coverage:
                counts["Brain"] += 1
        if index < len(pending):
            issue, data = pending[index]
            path = f"issues/{issue['number']}/comments"
            for c in pages(path):
                user = c.get("user") or {}
                if isinstance(user, dict) and user.get("login") == "github-actions[bot]" and user.get("type") == "Bot":
                    collect(_comment(issue, data, c, pages, get))
            if path not in coverage:
                counts["Issues"] += 1
    for lane, total in (("PR", len(pulls)), ("CI", len(associated)), ("Brain", len(pulls)),
                        ("Issues", len(pending))):
        coverage[lane + " detail coverage"] = (f"{counts[lane]}/{total} sampled · " +
                                              ("TRUNCATED" if counts[lane] < total else "partial"))
    coverage["GitHub"] = (f"{calls} GET attempts · recent issues/PRs/runs · "
                          "≤2 × 20 per list · ≤12 PR and CI details · last two attempts · partial")
    return facts, coverage
