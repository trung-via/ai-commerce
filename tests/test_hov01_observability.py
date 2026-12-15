"""HOV01.read-only-observation · offline, synthetic evidence only."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import pytest

from ai_commerce.observability import readers
from ai_commerce.observability.__main__ import main
from ai_commerce.observability.dashboard import render
from ai_commerce.observability.projection import Fact, project

NOW = "2026-12-01T10:00:00Z"
OLD = "2026-10-01T10:00:00Z"
SHA = "a" * 40
HEAD = "b" * 40
OWNER = {"login": "trung-via"}
BOT = {"login": "github-actions[bot]", "type": "Bot"}
ROOT = Path(__file__).resolve().parents[1]


def issue(n, data):
    return dict(number=n, id=n + 900, user=OWNER, body=json.dumps(data), created_at=OLD, comments=1)


def batch(name, **extra):
    return dict(kind="AI_COMMERCE_REMOTE_ACTION_BATCH", version=1, source_sha=SHA,
                batch_id=name, actions=[dict(action_id="build", attempt_id=name + "-1",
                                             instruction="<script>private</script>")], **extra)


def comment(n, text):
    return dict(user=BOT, id=n, created_at=NOW, updated_at=NOW, body=text)


def pull(n, attempt, state, merged=False):
    key = sha256(f"{readers.REPO}:{attempt}".encode()).hexdigest()[:32]
    return dict(number=n, head=dict(ref="ef02/candidate/" + key, sha=HEAD,
                                    repo=dict(full_name=readers.REPO)),
                state=state, merged_at=NOW if merged else None, merge_commit_sha=SHA,
                user=OWNER, updated_at=OLD)


def run(attempt, head, conclusion):
    return dict(id=51, workflow_id=9, run_attempt=attempt, head_sha=head,
                pull_requests=[dict(number=7, head=dict(sha=head), base=dict(repo=dict(id=1435558901)))],
                conclusion=conclusion, updated_at=NOW, created_at=OLD, run_started_at=None,
                status="completed" if conclusion else "queued")


def acquire(routes):
    def fetch(path):
        assert path.startswith("repos/trung-via/ai-commerce/")
        key = path.split("/", 3)[3].split("?")[0]
        return routes.get(key, [])
    return readers.github(fetch)


def test_lineage_ci_merge_and_age():
    a = batch("one", scope="SOURCE_ONLY", objective_id="first", package_id="A03")
    b = batch("two", scope="NATIVE_REQUIRED", objective_id="second")
    newest = run(2, HEAD, "failure")
    prs = [pull(7, "one-1", "open"), pull(8, "two-1", "closed"),
           pull(9, "two-1", "closed", True)]
    routes = {"issues": [issue(1, a), issue(2, b)], "pulls": prs,
              "git/ref/heads/main": {"object": {"sha": SHA}},
              "actions/runs": {"workflow_runs": [newest, newest]},
              "actions/runs/51/attempts/1": run(1, HEAD, "success"),
              "actions/runs/51/attempts/2": newest,
              **{f"pulls/{p['number']}": p for p in prs}}
    facts, coverage = acquire(routes)
    model = project(facts, NOW)
    assert model == project(reversed(facts), NOW)
    first, second = model["streams"]
    assert first["attention"] == ["FAILURE"] and first["stale"] == ["pr:7"]
    assert len(first["stages"]["Verification"]) == 2
    assert any(label.startswith("OLD") and f.state == "SUCCESS"
               for label, f in first["stages"]["Verification"])
    assert first["packages"] == ["A03"]
    assert [f.ref for _, f in second["stages"]["Protected Merge"]] == ["pr:9:merge"]
    assert second["brain"] == "UNKNOWN" and "Native" not in second["stages"]
    html = render(model, {}, coverage)
    assert "N/A · source only" in html and "NATIVE_REQUIRED" in html
    assert "private" not in html and "UNKNOWN" in html and NOW in html
    routes["actions/runs/51/attempts/2"] = run(2, HEAD, None)
    assert project(acquire(routes)[0], NOW)["streams"][0]["attention"] == ["QUEUED"]
    prs[0]["head"]["sha"] = SHA
    assert not project(acquire(routes)[0], NOW)["streams"][0]["attention"]


def test_explicit_successor_and_artifact_only_lineage():
    a, b = batch("old"), batch("new")
    b["actions"][0].update(operation=dict(run_id=44, run_attempt=1, artifact_id=88),
                           supersedes=dict(batch_id="old", action_id="build", attempt_id="old-1"))
    summary = "EF02 batch old: FAILED\nGitHub workflow run: 44\nResults: 0/1\n- build: FAILED"
    meta = dict(id=44, run_attempt=1, workflow_id=405242924, status="completed",
                head_sha=SHA, event="issues", path=".github/workflows/issue-ingress.yml",
                repository=dict(id=1435558901, full_name=readers.REPO))
    routes = {"issues": [issue(4, a), issue(5, b)],
              "actions/runs/44": meta, "actions/runs/44/attempts/1": meta,
              "issues/4/comments": [comment(800, summary)],
              "actions/runs/44/artifacts": {"artifacts": [dict(
                  name="ef02-results-44-1", id=88, expired=False, created_at=OLD,
                  workflow_run=dict(id=44, head_sha=SHA))]}}
    stream, = project(acquire(routes)[0], NOW)["streams"]
    assert stream["name"] == "issue:4" and not stream["attention"]
    assert any(label == "SUPERSEDED" and f.state == "FAILED"
               for label, f in stream["stages"]["Implementation"])
    del b["actions"][0]["supersedes"]
    routes["issues"][1] = issue(5, b)
    assert project(acquire(routes)[0], NOW)["streams"][0]["attention"] == ["FAILED"]


def test_inventory_pages_are_reads(tmp_path):
    routes = {"issues": []}
    path = tmp_path / "wake.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("PRAGMA application_id=0x57485231; PRAGMA user_version=3;"
                         "CREATE TABLE project_wakes(decision_id,packet_id,record);"
                         "CREATE TABLE events(event_id,source_sha,attempt,record);"
                         "CREATE TABLE source_identities(source_key,identity);"
                         "CREATE TABLE execution_source_events(source_key,source_event);"
                         "CREATE TABLE execution_requests(execution_id);")
        db.execute("INSERT INTO execution_requests VALUES(?)", ("a" * 32,))
        db.commit()
    cursors = [0, 218, 213, 208, 203, 198, 193]
    for n, (before, end) in enumerate(zip(cursors, cursors[1:]), 11):
        op = "wakehub_operational_snapshot"
        req = issue(n, dict(schema="ai-commerce.personal-hostops.v1", operation=op,
                            parameters={"reservation_before": before}))
        with closing(sqlite3.connect(path)) as db:
            identity = dict(object_id=req["id"], kind="github-issue-created", repository_id=1435558901)
            proof = dict(schema="project-issue.v1", execution_id="a" * 32, admitted_at=1,
                         body_sha256=sha256(req["body"].encode()).hexdigest())
            db.execute("INSERT INTO source_identities VALUES(?,?)", (n, json.dumps(identity)))
            db.execute("INSERT INTO execution_source_events VALUES(?,?)", (n, json.dumps(proof)))
            db.commit()
        routes["issues"].append(req)
        page = dict(status="OBSERVED", before=before, next_before=end,
                    rows=[dict(rowid=end + i, phase="SEND_RESERVED" if i == 0 else "UI_TURN_OBSERVED")
                          for i in reversed(range(5))])
        row = dict(operation=op, issue_number=n, issue_id=req["id"], source_sha=SHA,
                   request_sha256=sha256(req["body"].encode()).hexdigest(), remote_shell_enabled=False,
                   repository_id=1435558901, repository_owner_id=301941572, workflow_sha=SHA,
                   workflow_ref=readers.REPO + "/.github/workflows/issue-ingress.yml@refs/heads/main",
                   event_name="issues", approval_channel="CHATGPT_TO_AI_COMMERCE_ISSUE",
                   run_id=str(700 + n), run_attempt="1", status="OBSERVED",
                   wakehub_snapshot=dict(schema="WakeHubOperationalSnapshot.v1", observed_at_ms=1796100000000,
                                         journal={"reservation_inventory": page}))
        text = "AI_COMMERCE_PERSONAL_HOSTOPS_RESULT_V1\n" + json.dumps(row)
        routes[f"issues/{n}/comments"] = [comment(100 + n, text), dict(comment(200 + n, text), user=OWNER)]
    remote = acquire(routes)[0]
    assert len(project(remote, NOW)["streams"]) == 6
    stream, = project(remote + readers.local(path, "wakehub", NOW)[1], NOW)["streams"]
    states = [f.state for _, f in stream["stages"]["Native"]]
    assert states.count("PAGE READ") == states.count("UNRESOLVED") == 6
    assert stream["brain"] == "UNKNOWN" and "UNRESOLVED" in stream["attention"]
    assert any("198 → 193" in f.detail for _, f in stream["stages"]["Native"])


def test_conflicts_privacy_and_metrics():
    facts = [Fact("a", "Intent", "REQUEST", root="x"), Fact("b", "Intent", "REQUEST", root="y"),
             Fact("c", "Native", "OBSERVED", parents=("a", "b")),
             Fact("<script>", "Intent", "UNKNOWN", link="https://example.org")]
    model = project(facts, NOW)
    assert {k for k, _ in model["loose"]} == {"CONFLICT", "UNLINKED"}
    html = render(model, {}, {})
    assert "<script>" not in html and "&lt;script&gt;" in html and "example.org" not in html
    assert "Mean queue wait for linked current CI attempts · UNKNOWN" in html
    bad = issue(1, batch("github_pat_private"))
    assert not acquire({"issues": [bad]})[0]


def test_get_only_and_budget(monkeypatch):
    calls = []

    def fake(args, **kwargs):
        assert args[:6] == ["gh", "api", "--hostname", "github.com", "--method", "GET"]
        assert kwargs["shell"] is False and kwargs["timeout"] <= 6
        calls.append(args[-1])
        raise FileNotFoundError

    monkeypatch.setattr(readers.subprocess, "run", fake)
    assert readers.github()[1]["API"] == "UNAVAILABLE" and calls
    _, coverage = acquire({"issues": [{}] * 20})
    assert coverage["issues"] == "TRUNCATED"
    assert coverage["issue records"] == "MALFORMED / incomplete"

    def rate_limit(path):
        raise RuntimeError("RATE_LIMIT")

    assert readers.github(rate_limit)[1]["rate"] == "RATE_LIMIT"


def snapshot(folder):
    return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.iterdir() if p.is_file()}


def test_pulse_and_store_safety(tmp_path):
    path = tmp_path / "journal.sqlite"
    assert readers.local(path, "pulse", NOW) == ("UNAVAILABLE", [])
    assert not list(tmp_path.iterdir())
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE metadata(source_sha)")
        db.execute("INSERT INTO metadata VALUES(?)", (SHA,))
        db.execute("CREATE TABLE records(position,event_id,journey_id,at,kind,payload)")
        db.executemany("INSERT INTO records VALUES(?,?,?,?,?,?)", [
            (1, "qa", "j1", 1796100000, "TRANSITION", '{"kind":"QA_PASSED"}'),
            (2, "reserve", "j2", 1796100001, "EFFECT_RESERVED", "{}")])
        db.commit()
        before = snapshot(tmp_path)
        status, facts = readers.local(path, "pulse", NOW)
        assert status == "OBSERVED" and {f.state for f in facts} == {"WAIT_BRAIN", "UNKNOWN_EFFECT"}
        assert snapshot(tmp_path) == before
        db.execute("BEGIN EXCLUSIVE")
        assert readers.local(path, "pulse", NOW)[0] == "LOCKED"
        db.rollback()
        assert snapshot(tmp_path) == before
        db.execute("PRAGMA journal_mode=WAL").fetchone()
        db.execute("INSERT INTO metadata VALUES(?)", (SHA,))
        db.commit()
        before = snapshot(tmp_path)
        readers.local(path, "pulse", NOW)
        assert snapshot(tmp_path) == before
    before = snapshot(tmp_path)
    assert readers.local(path, "pulse", NOW)[0] == "UNAVAILABLE"
    assert snapshot(tmp_path) == before
    path.write_bytes(b"invalid")
    before = snapshot(tmp_path)
    assert readers.local(path, "pulse", NOW)[0] == "UNAVAILABLE"
    assert snapshot(tmp_path) == before


def test_local_receipt_and_wake(tmp_path):
    path = tmp_path / "production.sqlite"
    hand = dict(journey_id="alpha", cycle_id="cy1", job_id="job1", source_sha=SHA, route_id="a03-to-a04")
    spec = dict(idempotency_key="k", stage_id="A03.creative", package_handoff=hand,
                consumer_id="consumer", output_sha256="b" * 64)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE journal(seq,key,kind,body)")
        db.execute("CREATE TABLE outbox(key,completed)")
        completed = json.dumps(dict(spec=spec))
        db.execute("INSERT INTO outbox VALUES('k',?)", (completed,))
        for i, kind in enumerate(["ProductionStageDispatched.v1", "ProductionStageReceipt.v1"], 1):
            body = dict(spec=spec, schema_version=kind, completed_sha256=sha256(completed.encode()).hexdigest())
            if i == 2:
                body.update(outcome="SUCCESS", consumer_executed=True, consumer_id="consumer",
                            receipt_ref="r1", output_sha256="b" * 64)
            db.execute("INSERT INTO journal VALUES(?,'k',?,?)", (i, kind, json.dumps(body)))
        db.commit()
    facts = readers.local(path, "production", NOW)[1]
    stream, = project(facts, NOW)["streams"]
    assert {f.state for _, f in stream["stages"]["A04"]} == {"CONSUMER_RECEIPT", "DISPATCHED"}
    assert "Distribution" not in stream["stages"]
    wake = tmp_path / "wake.sqlite"
    with closing(sqlite3.connect(wake)) as db:
        db.executescript("PRAGMA application_id=0x57485231; PRAGMA user_version=3;"
                         "CREATE TABLE project_wakes(decision_id,packet_id,record);"
                         "CREATE TABLE events(event_id,source_sha,attempt,record);")
        db.execute("INSERT INTO project_wakes VALUES(?,?,?)",
                   ("a" * 64, "b" * 64, '{"phase":"SEND_RESERVED","chat_url":"private"}'))
        db.commit()
    before = snapshot(tmp_path)
    status, facts = readers.local(wake, "wakehub", NOW)
    assert status == "OBSERVED" and facts[0].state == "UNRESOLVED" and "private" not in str(facts)
    assert snapshot(tmp_path) == before


def test_real_plans_and_cli_outside_repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(readers.subprocess, "run", lambda *a, **k: pytest.fail("unexpected command"))
    plans = readers.roadmap(ROOT)
    folder = ROOT / "docs/roadmap"
    wbs = json.loads((folder / readers.PLANS["WBS"]).read_text(encoding="utf-8"))
    assert plans["WBS"][1] == [i["id"] for stream in wbs["workstreams"] for i in stream["work_items"]]
    assert len(set(plans["WBS"][1])) == 63
    assert plans["BQ"][1] == [f"BQ-{i:02}" for i in range(7)]
    assert len(plans["Register"][1]) == 42 and "2026-11-11" in plans["Register"][0]
    assert all(items for note, items, labels in plans.values())
    args = ["--offline", "--repo", str(ROOT), "--output", "report.html"]
    assert main(args) == main(args) == 0
    report = tmp_path / "report.html"
    assert list(tmp_path.iterdir()) == [report]
    html = report.read_text(encoding="utf-8")
    assert "Historical package/lane snapshot" in html and "OFFLINE" in html
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit):
        main(args + ["--pulse", str(report)])
    assert snapshot(tmp_path) == before
    report.write_text("unrelated")
    with pytest.raises(SystemExit):
        main(args)
    assert report.read_text() == "unrelated"


@pytest.fixture
def persistent(tmp_path):
    path = tmp_path / "journal.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=PERSIST").fetchone() == ("persist",)
        db.executescript("PRAGMA application_id=0x57485231; PRAGMA user_version=3;"
                         "CREATE TABLE project_wakes(decision_id,packet_id,record);"
                         "CREATE TABLE events(event_id,source_sha,attempt,record);")
        db.execute("INSERT INTO events VALUES(?,?,?,?)", ("wake1", SHA, 1, '{"status":"REGISTERED"}'))
        db.commit()
    assert Path(str(path) + "-journal").read_bytes()[:28] == bytes(28)
    return path


def test_persistent_sidecar_safety(persistent):
    side = Path(str(persistent) + "-journal")
    with closing(sqlite3.connect(persistent)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        before = snapshot(side.parent)
        assert readers.local(persistent, "wakehub", NOW) == ("LOCKED", [])
        assert snapshot(side.parent) == before
        writer.rollback()
    for raw in (b"", bytes(28), bytes(10), b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + bytes(1024),
                bytes(27) + b"x"):
        side.write_bytes(raw)
        before = snapshot(side.parent)
        status, facts = readers.local(persistent, "wakehub", NOW)
        assert bool(facts) == (raw in (b"", bytes(28)))
        assert status == ("OBSERVED" if facts else "LOCKED")
        assert snapshot(side.parent) == before


def directive(i, state, head=HEAD, base=SHA):
    return dict(id=i, user=OWNER, author_association="OWNER", created_at=NOW,
                body=f"AI_COMMERCE_BRAIN_REVIEW_{state}_V1\npr=2345\nhead_sha={head}\nbase_sha={base}")


def direct_routes():
    pr = dict(pull(2345, "unused", "open"), title="Brain Direct reporting",
              base=dict(ref="main", sha=SHA), body="See issue 2353. SOURCE_ONLY private prose")
    pr["head"]["ref"] = "brain/reporting"
    red, green = run(2, HEAD, "failure"), run(1, HEAD, "success")
    for item in (red, green):
        item["pull_requests"][0]["number"] = 2345
    return {"pulls": [pr], "pulls/2345": pr, "git/ref/heads/main": {"object": {"sha": SHA}},
            "actions/runs": {"workflow_runs": [red]}, "actions/runs/51/attempts/2": red,
            "actions/runs/51/attempts/1": green,
            "issues/2345/comments": [directive(1, "PASS", SHA), directive(7666971076, "PASS")],
            "pulls/2345/reviews": [dict(directive(6318193439, "PASS"), state="COMMENTED",
                                       submitted_at=NOW, commit_id=HEAD)]}


def test_busy_dashboard(persistent):
    routes = direct_routes()
    routes["issues/2345/comments"].append(directive(7666971077, "HOLD"))
    issues = []
    for n in range(2353, 2383):
        data = batch(f"task{n}")
        data["actions"][0].update(delivery="CANDIDATE_BRANCH", instruction="SOURCE_ONLY private")
        issues.append(dict(issue(n, data), title=f"[EF02] Observation {n}"))
        routes[f"issues/{n}/comments"] = [comment(n, f"EF02 batch task{n}: FAILED\n"
                                                   f"GitHub workflow run: {n}\nResults: 0/1\n- build: FAILED")]
    calls = []

    def fetch(path):
        calls.append(path)
        key, _, params = path.split("/", 3)[3].partition("?")
        if key == "issues":
            return issues[:20] if params.endswith("page=1") else issues[20:]
        return routes.get(key, [])

    remote, coverage = readers.github(fetch)
    assert len(calls) == 50 and "TRUNCATED" in coverage["Issues detail coverage"]
    before = snapshot(persistent.parent)
    status, local = readers.local(persistent, "wakehub", NOW)
    assert status == "OBSERVED" and local[0].ref == "wake1" and snapshot(persistent.parent) == before
    for facts in (remote, remote + local):
        model = project(facts, NOW)
        streams = {s["name"]: s for s in model["streams"]}
        assert len(streams) == 31 and streams["issue:2353"]["scope"] == "UNKNOWN"
        assert streams["pr:2345"]["attention"] == ["FAILURE", "HOLD"]
        html = render(model, {}, coverage)
        for phrase in ("Current owner directive HOLD", "Historical / unmatched directive PASS",
                       "Review signal PASS", "OLD / unmatched", "SUCCESS", "CURRENT HEAD",
                       "Observation 2353", "Brain Direct reporting", "UNLINKED to roadmap",
                       "CANDIDATE_BRANCH", "FAILURE", "protected gate UNKNOWN"):
            assert phrase in html
        assert "private" not in html and "SOURCE_ONLY" not in html
    def offline(path):
        raise FileNotFoundError
    missing, coverage = readers.github(offline)
    assert "wake1" in render(project(missing + local, NOW), {}, coverage)


def test_owner_directive_and_ci_coverage():
    routes = direct_routes()

    def decision():
        return next(f.state for f in acquire(routes)[0] if f.ref == "pr:2345:brain")

    comments = routes["issues/2345/comments"]
    assert decision() == "PASS"
    comments.extend([dict(directive(8000000000, "HOLD"), user=BOT),
                     dict(directive(8000000001, "HOLD"), author_association="MEMBER")])
    assert decision() == "PASS"
    comments.append(directive(8000000002, "PASS", base=HEAD))
    assert decision() == "UNKNOWN"
    comments.clear()
    assert decision() == "UNKNOWN"
    comments.extend([directive(1, "PASS")] * 20)
    assert decision() == "UNKNOWN"
    comments[:] = [directive(1, "PASS"), directive(1, "HOLD")]
    assert decision() == "UNKNOWN"
    routes["pulls/2345/reviews"][0]["commit_id"] = SHA
    routes["actions/runs/51/attempts/2"].pop("pull_requests")
    facts, coverage = acquire(routes)
    assert "UNLINKED" in coverage["CI linkage"]
    assert any(f.state == "Historical / unmatched review PASS" for f in facts)
    assert any(not f.parents and f.state == "FAILURE" for f in facts)
    del routes["pulls/2345"], routes["actions/runs/51/attempts/1"]
    facts, coverage = acquire(routes)
    assert any(f.ref == "pr:2345" and "PARTIAL" in f.tier for f in facts)
    assert any(f.ci and "PARTIAL" in f.tier for f in facts)


def test_summary_ambiguous_and_titles():
    req = dict(issue(3, batch("one")), title="prompt private text")
    summary = "EF02 batch one: SUCCESS\nGitHub workflow run: 44\nResults: 1/1\n- build: CANDIDATE_READY"
    routes = {"issues": [req], "issues/3/comments": [comment(800, summary)],
              "actions/runs/44": dict(id=44, run_attempt=2, head_sha=SHA, event="issues",
                                      path=".github/workflows/issue-ingress.yml",
                                      repository=dict(id=1435558901, full_name=readers.REPO))}
    for title in ("prompt private text", "github_pat_private", "https://private", "<script>private"):
        req["title"] = title
        facts, coverage = acquire(routes)
        assert any(f.state == "CANDIDATE_READY" and not f.parents for f in facts)
        assert "private" not in render(project(facts, NOW), {}, coverage)


def test_workflows_and_head_are_independent():
    routes = direct_routes()
    runs = routes["actions/runs"]["workflow_runs"]
    for rid, workflow, head in ((49, 9, HEAD), (53, 10, HEAD), (54, 9, SHA)):
        item = dict(run(1, head, "success"), id=rid, workflow_id=workflow)
        item["pull_requests"][0]["number"] = 2345
        runs.append(item)
        routes[f"actions/runs/{rid}/attempts/1"] = item
    stream, = project(acquire(routes)[0], NOW)["streams"]
    current = {(f.ci[1], f.state) for label, f in stream["stages"]["Verification"]
               if label == "CURRENT HEAD"}
    assert current == {(9, "FAILURE"), (10, "SUCCESS")}
    assert stream["attention"] == ["FAILURE"]


def test_real_title_shape_and_exact_summary_attempt():
    req = dict(issue(2354, batch("one")),
               title="[EF02] [HOV-01] R2 · exact #2353 candidate recovery and composed observability corrections")
    summary = "EF02 batch one: SUCCESS\nGitHub workflow run: 44\nResults: 1/1\n- build: CANDIDATE_READY"
    meta = dict(id=44, run_attempt=1, workflow_id=405242924, status="completed",
                head_sha=SHA, event="issues", path=".github/workflows/issue-ingress.yml",
                repository=dict(id=1435558901, full_name=readers.REPO))
    routes = {"issues": [req], "issues/2354/comments": [comment(800, summary)],
              "actions/runs/44": meta, "actions/runs/44/attempts/1": dict(meta)}
    facts, coverage = acquire(routes)
    assert req["title"] in render(project(facts, NOW), {}, coverage)
    assert any(f.state == "CANDIDATE_READY" and f.parents for f in facts)
    for invalid in (dict(meta, run_attempt=2), dict(meta, status="in_progress"),
                    dict(meta, workflow_id=1), dict(meta, head_sha=HEAD), {}):
        routes["actions/runs/44/attempts/1"] = invalid
        facts, _ = acquire(routes)
        assert any(f.state == "CANDIDATE_READY" and not f.parents for f in facts)


def test_overview_cli_composed(tmp_path, monkeypatch):
    from ai_commerce.cli import main as cli_main
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(readers.subprocess, "run", lambda *a, **k: pytest.fail("unexpected command"))
    args = ["overview", "--offline", "--repo", str(ROOT), "--output", "report.html"]
    assert cli_main(args) == 0
    report = tmp_path / "report.html"
    assert "Mission control" in report.read_text(encoding="utf-8")
    before = snapshot(tmp_path)
    assert cli_main(args + ["--pulse", str(report)]) == 2
    assert snapshot(tmp_path) == before


def test_pulse_current_obligation_by_position_and_unresolved_effect(tmp_path):
    path = tmp_path / "journal.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE metadata(source_sha)")
        db.execute("INSERT INTO metadata VALUES(?)", (SHA,))
        db.execute("CREATE TABLE records(position,event_id,journey_id,at,kind,payload)")
        at = 1796100000
        db.executemany("INSERT INTO records VALUES(?,?,?,?,?,?)", [
            (1, "z-qa", "held", at, "TRANSITION", '{"kind":"QA_PASSED"}'),
            (2, "qa-effect", "effect", at, "TRANSITION", '{"kind":"QA_PASSED"}'),
            (3, "a-hold", "held", at, "TRANSITION", '{"kind":"HOLD"}'),
            (4, "reserve", "effect", at, "EFFECT_RESERVED", "{}"),
            (5, "qa-wait", "waiting", at, "TRANSITION", '{"kind":"QA_PASSED"}'),
            (6, "observation", "effect", at, "MODELED_OBSERVATION", '{"outcome":"CONFIRMED"}'),
        ])
        db.commit()
        before = snapshot(tmp_path)
        status, facts = readers.local(path, "pulse", NOW)
        assert status == "OBSERVED"
        assert snapshot(tmp_path) == before
        model = project(facts, NOW)
        assert model == project(reversed(facts), NOW)
        streams = {s["name"]: s for s in model["streams"]}
        held, effect, waiting = (streams["journey:" + key] for key in ("held", "effect", "waiting"))
        assert held["attention"] == ["HOLD"] and held["brain"] == "UNKNOWN"
        assert effect["attention"] == ["UNKNOWN_EFFECT"] and effect["brain"] == "UNKNOWN"
        assert waiting["attention"] == ["WAIT_BRAIN"] and "Waiting" in waiting["brain"]
        assert any(label == "HISTORICAL" and f.ref == "z-qa" for label, f in held["stages"]["PULSE"])
        assert any(label == "" and f.ref == "observation" and f.state == "UNKNOWN_EFFECT"
                   for label, f in effect["stages"]["PULSE"])
        # A bounded slice can omit the reserve and still include its modeled
        # observation. Never infer a real effect or mark that journey complete.
        db.executemany("INSERT INTO records VALUES(?,?,?,?,?,?)", [
            (i, "extra-" + str(i), "extra", at, "TRANSITION", '{"kind":"START"}')
            for i in range(7, 206)])
        db.commit()
        before = snapshot(tmp_path)
        status, facts = readers.local(path, "pulse", NOW)
        assert status == "TRUNCATED" and len(facts) == 200
        assert not any(f.ref == "reserve" for f in facts)
        stream = next(s for s in project(facts, NOW)["streams"] if s["name"] == "journey:effect")
        assert stream["attention"] == ["UNKNOWN_EFFECT"]
        assert snapshot(tmp_path) == before



def test_brain_json_shared_snapshot_and_stdout_only(tmp_path, monkeypatch, capsys):
    import ai_commerce.observability.__main__ as overview
    from ai_commerce.cli import main as cli_main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(readers.subprocess, "run", lambda *a, **k: pytest.fail("unexpected command"))
    monkeypatch.setattr(overview.time, "time", lambda: 1796100000)
    observation = Fact("pr:88", "Intent", "OPEN", NOW, SHA, root="pr:88", link="pull/88")
    monkeypatch.setattr(overview, "github", lambda: ([observation], {"GitHub": "partial"}))
    args = ["--repo", str(ROOT), "--format", "json"]
    assert main(args) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema"] == "HOVOverview.v1"
    assert len(data["plans"]["WBS"][1]) == 63 and len(data["plans"]["BQ"][1]) == 7
    assert data["coverage"]["GitHub"] == "partial"
    assert data["coverage"]["production"].startswith("UNAVAILABLE")
    assert data["coverage"]["pulse"].startswith("UNAVAILABLE")
    fact = data["projection"]["streams"][0]["stages"]["Intent"][0][1]
    assert fact["ref"] == "pr:88" and fact["sha"] == SHA and fact["link"] == "pull/88"
    assert fact["state"] == "OPEN" and data["projection"]["streams"][0]["brain"] == "UNKNOWN"
    assert cli_main(["overview", *args]) == 0
    assert json.loads(capsys.readouterr().out) == data
    assert list(tmp_path.iterdir()) == []
    for extra in (["--open"], ["--output", "unrelated.json"]):
        with pytest.raises(SystemExit):
            main(args + extra)
        assert cli_main(["overview", *args, *extra]) == 2
    assert list(tmp_path.iterdir()) == []
    assert main([*args, "--offline"]) == 0
    offline = json.loads(capsys.readouterr().out)
    assert offline["coverage"]["GitHub"] == "OFFLINE"
    assert not offline["projection"]["streams"]


def test_brain_reads_existing_native_receipt_without_claiming_full_inventory():
    req = issue(88, dict(schema="ai-commerce.personal-hostops.v1",
                         operation="wakehub_operational_snapshot", parameters={}))
    counts = dict.fromkeys(readers.PHASES[:-1], 0)
    counts["SEND_RESERVED"] = 1
    row = dict(operation="wakehub_operational_snapshot", issue_number=88, issue_id=req["id"],
               source_sha=SHA, request_sha256=sha256(req["body"].encode()).hexdigest(),
               remote_shell_enabled=False, repository_id=1435558901, repository_owner_id=301941572,
               workflow_sha=SHA, workflow_ref=readers.REPO + "/.github/workflows/issue-ingress.yml@refs/heads/main",
               event_name="issues", approval_channel="CHATGPT_TO_AI_COMMERCE_ISSUE",
               run_id="701", run_attempt="1", status="OBSERVED",
               wakehub_snapshot=dict(schema="WakeHubOperationalSnapshot.v1", observed_at_ms=1796100000000,
                   journal=dict(status="OBSERVED", tables={"project_wakes": "OBSERVED"},
                       unresolved=dict(scanned=3, malformed=0, counts=counts, truncated=True)),
                   supervisor=dict(status="OBSERVED", health="HEALTH_MATCH_LIVE"),
                   cdp_9444=dict(status="OBSERVED", infrastructure_ready=True,
                       code="CDP_PROTOCOL_HEALTHY", devtools_protocol_ok=True, listener_count=1),
                   ef02=dict(status="OBSERVED", ef02_01=dict(task="RUNNING", listener_count=1),
                       ef02_02=dict(task="READY", listener_count=0))))
    def text():
        return "AI_COMMERCE_PERSONAL_HOSTOPS_RESULT_V1\n" + json.dumps(row)

    facts = acquire({"issues": [req], "issues/88/comments": [comment(188, text())]})[0]
    native = {f.ref.rsplit(":", 1)[-1]: f for f in facts if f.stage == "Native" and ":" in f.ref}
    assert native["journal"].state == "UNKNOWN"
    assert "historical" in native["journal"].detail and "active backlog UNKNOWN" in native["journal"].detail
    assert "SEND_RESERVED=1" in native["journal"].detail
    assert "not a complete inventory" in native["journal"].detail
    assert native["supervisor"].state == "HEALTH_MATCH_LIVE"
    assert native["cdp9444"].state == "INFRASTRUCTURE_READY"
    assert "exact chat/Send not inferred" in native["cdp9444"].detail
    assert native["ef02_02"].state == "READY"
    summary = row["wakehub_snapshot"]["journal"]["unresolved"]
    summary.update(scanned=401, malformed=1, truncated=False, reconciliation=dict(
        watermark_verified=False, clear_through=None, clear_approval_comment_id=None,
        demand_high_watermark=None, unreserved_eligible=None, exceptions_truncated=True,
        exceptions=[dict(rowid=350, decision_id="a" * 64, packet_id="b" * 64, phase="SEND_RESERVED")]))
    facts = acquire({"issues": [req], "issues/88/comments": [comment(188, text())]})[0]
    journal = next(f for f in facts if f.ref.endswith(":journal"))
    assert journal.state == "UNKNOWN" and "complete phase census" in journal.detail
    assert "malformed=1" in journal.detail and "exceptions_truncated=True" in journal.detail
    del summary["reconciliation"]
    summary.update(scanned=3, malformed=0, truncated=True)
    row["wakehub_snapshot"]["journal"]["status"] = "LOCKED"
    facts = acquire({"issues": [req], "issues/88/comments": [comment(188, text())]})[0]
    journal = next(f for f in facts if f.ref.endswith(":journal"))
    assert journal.state == "UNKNOWN" and "SEND_RESERVED" not in journal.detail
    row["wakehub_snapshot"]["supervisor"]["health"] = "arbitrary private text"
    facts = acquire({"issues": [req], "issues/88/comments": [comment(188, text())]})[0]
    assert not any(f.stage == "Native" for f in facts)


def test_archive_is_distinct_from_possible_production_readback_and_unreserved_work():
    from ai_commerce.hostops_v3 import personal

    partition = personal._wake_partition()
    partition["retired_one_shot"]["SEND_RESERVED"] = 1
    rec = dict(watermark_verified=True, clear_through=306, clear_approval_comment_id=17,
               demand_high_watermark=632, unreserved_eligible=False, exceptions=[], exceptions_truncated=True,
               partition=partition, archive_reasons={
                   phase: dict(unknown=int(phase == "SEND_RESERVED"), codes={}, other=0)
                   for phase in ("PRE_SEND", "SEND_RESERVED")})
    summary = dict(scanned=1, malformed=0, truncated=False, reconciliation=rec,
                   counts=dict.fromkeys(readers.PHASES[:-1], 0))
    summary["counts"]["SEND_RESERVED"] = 1
    journal = dict(status="OBSERVED", unresolved=summary, tables=dict.fromkeys(
        ("project_wakes", "decision_demands", "continuity_packets"), "OBSERVED"))

    def fact():
        return next(readers._wake_snapshot_facts({"journal": journal}, "receipt", {}))

    assert fact().state == "OBSERVED" and "active backlog none observed" in fact().detail
    assert "retired_one_shot=1" in fact().detail
    summary["truncated"] = True
    assert fact().state == "UNKNOWN" and "unreserved_eligible=UNKNOWN" in fact().detail
    summary["truncated"] = False
    rec["unreserved_eligible"] = True
    assert "unreserved_eligible=True" in fact().detail and "none observed" not in fact().detail
    rec["unreserved_eligible"] = False
    partition["production_reconciliation_candidate"]["SEND_RESERVED"] = 1
    with pytest.raises(ValueError):
        fact()
    summary["scanned"] = summary["counts"]["SEND_RESERVED"] = 2
    assert fact().state == "UNKNOWN" and "production_reconciliation_candidate=1" in fact().detail
    assert "unreserved_eligible=False" in fact().detail and "production scope UNKNOWN" in fact().detail


def test_page_zero_is_unknown_and_partial_census_never_implies_completion():
    summary = dict(scanned=0, malformed=0, truncated=False, counts=dict.fromkeys(readers.PHASES[:-1], 0))
    journal = dict(status="OBSERVED", tables={"project_wakes": "OBSERVED"}, unresolved=summary,
                   reservation_inventory={"status": "OBSERVED"})

    def fact():
        return next(readers._wake_snapshot_facts({"journal": journal}, "receipt", {}))

    page = fact()
    assert page.state == "UNKNOWN" and "completeness UNKNOWN" in page.detail
    assert "bounded scan" not in page.detail and "SEND_RESERVED=0" not in page.detail
    summary["reconciliation"] = dict(watermark_verified=False, clear_through=None,
                                     clear_approval_comment_id=None, demand_high_watermark=None,
                                     unreserved_eligible=None, exceptions=[], exceptions_truncated=False)
    with pytest.raises(ValueError):
        fact()
    del journal["reservation_inventory"]
    summary.update(scanned=4096, truncated=True)
    for status in ("OBSERVED", "TIMEOUT"):
        journal["status"] = status
        partial = fact()
        assert partial.state == "UNKNOWN" and "partial phase census" in partial.detail
        assert "complete phase census" not in partial.detail
    journal["status"] = "OBSERVED"
    for invalid in (4097, True, -1):
        summary["scanned"] = invalid
        with pytest.raises(ValueError):
            fact()
    summary.update(scanned=1, malformed=1)
    with pytest.raises(ValueError):
        fact()
    del summary["reconciliation"]
    summary.update(scanned=33, malformed=0)
    with pytest.raises(ValueError):
        fact()
