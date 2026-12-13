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
    routes = {"issues": [issue(4, a), issue(5, b)],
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
