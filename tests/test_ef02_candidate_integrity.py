"""Verify-first publication retains immutable scope review; no live providers/API."""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import shutil
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from ai_commerce.engineering import runner
from ai_commerce.engineering import minimum_test as mt
from ai_commerce.engineering.git_byte_consistency import (
    GitByteConsistencyError, assert_candidate_git_filter_consistency,
)
from ai_commerce.remote import transport
from ai_commerce.remote import worker as remote_worker
from ai_commerce.remote.candidate_policy import (
    EVIDENCE_MARKER, REVIEW_STATUS, canonical, candidate_accepted, commit_evidence,
    evidence_digest, validate_candidate_evidence,
)
from ai_commerce.remote.completion_event import (
    CompletionEventError, build_completion_event, validate_completion_event,
)
from ai_commerce.remote.reuse import approve_reuse
from ai_commerce.remote.scheduler import run_schedule
from ai_commerce.remote.validation import RemoteRequestError
from ai_commerce.remote.wake_adapter import GitHubArtifactProvenance, ProvenanceError, verify_provenance
from test_ef01_repair import _action, _worker_fixture, _files, _snapshot_fake, build_parser, remote
from test_ef01_ef02_integrity import RecordingTransport, candidate_evidence
from test_ef02 import SCHEMA, brain_patch_batch


def _sha256(raw):
    return hashlib.sha256(raw).hexdigest()


class _SnapshotGitHub(transport.GitHubTransport):
    def __init__(self, git):
        super().__init__("owner/repo", "fixture-token")
        source = git("rev-parse", "HEAD").strip().decode()
        tree = git("rev-parse", "HEAD^{tree}").strip().decode()
        self.refs, self.blobs, self.calls, self.comments = {}, {}, [], []
        self.commits = {source: {"sha": source, "tree": {"sha": tree}, "parents": []}}
        self.trees = {tree: {}}
        self.source = source
        self.archive = None
        self.recovery_reads = 0
        self.lose_snapshot_response = False
        for row in git("ls-tree", "-z", "HEAD").split(b"\0")[:-1]:
            header, relative = row.split(b"\t")
            mode, _, sha = header.decode().split()
            self.trees[tree][relative.decode()] = (mode, sha)
            self.blobs[sha] = git("cat-file", "blob", sha)

    def recovery_archive(self, operation):
        self.recovery_reads += 1
        return self.archive

    def comment(self, issue_number, text):
        self.comments.append((issue_number, text))

    def api(self, method, path, data=None):
        self.calls.append((method, path))
        if method == "GET" and path.startswith("/git/ref/"):
            ref = "refs/" + path.removeprefix("/git/ref/")
            if ref not in self.refs:
                raise transport.RemoteTransportError("GITHUB_HTTP_404")
            return {"ref": ref, "object": {"type": "commit", "sha": self.refs[ref]}}
        if method == "GET" and path.startswith("/git/commits/"):
            return self.commits[path.rsplit("/", 1)[1]]
        if method == "GET" and path.startswith("/git/trees/"):
            sha = path.rsplit("/", 1)[1].split("?")[0]
            return {"sha": sha, "truncated": False, "tree": [
                {"path": p, "mode": mode, "type": "blob", "sha": blob}
                for p, (mode, blob) in sorted(self.trees[sha].items())]}
        if method == "GET" and path.startswith("/git/blobs/"):
            sha = path.rsplit("/", 1)[1]
            raw = self.blobs[sha]
            return {"sha": sha, "size": len(raw), "encoding": "base64",
                    "content": base64.encodebytes(raw).decode()}
        if method == "POST" and path == "/git/blobs":
            raw = base64.b64decode(data["content"], validate=True)
            return {"sha": self.store_blob(raw)}
        if method == "POST" and path == "/git/trees":
            tree = dict(self.trees[data["base_tree"]])
            for item in data["tree"]:
                if item["sha"] is None:
                    del tree[item["path"]]
                else:
                    tree[item["path"]] = (item["mode"], item["sha"])
            sha = self.tree_sha(tree)
            self.trees[sha] = tree
            return {"sha": sha}
        if method == "POST" and path == "/git/commits":
            sha = hashlib.sha1(canonical(data).encode()).hexdigest()
            self.commits[sha] = {**data, "sha": sha, "tree": {"sha": data["tree"]},
                                 "parents": [{"sha": p} for p in data["parents"]]}
            return {"sha": sha}
        if method == "POST" and path == "/git/refs":
            ref = data["ref"]
            if ref in self.refs:
                raise transport.RemoteTransportError("GITHUB_HTTP_422")
            self.refs[ref] = data["sha"]
            if self.lose_snapshot_response and ref.startswith("refs/heads/ef02/snapshot/"):
                raise transport.RemoteTransportError("GITHUB_TRANSPORT_UNKNOWN")
            return {}
        raise AssertionError((method, path))

    @staticmethod
    def tree_sha(tree):
        raw = b"".join(mode.encode() + b" " + p.encode() + b"\0" + bytes.fromhex(blob)
                       for p, (mode, blob) in sorted(tree.items()))
        return hashlib.sha1(b"tree " + str(len(raw)).encode() + b"\0" + raw).hexdigest()

    def store_blob(self, raw):
        sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        self.blobs[sha] = raw
        return sha


@pytest.fixture
def brain_git_source(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout

    git("init", "-q")
    git("config", "user.name", "Offline Fixture")
    git("config", "user.email", "offline@example.invalid")
    git("config", "core.autocrlf", "false")
    (repo / ".gitattributes").write_bytes(b"*.txt -text\n")
    initial = {"edit.txt": b"before\r\n", "delete.txt": b"remove\r\n", "extra.txt": b"other\n"}
    for name, raw in initial.items():
        (repo / name).write_bytes(raw)
    git("add", "--", ".gitattributes", *initial)
    git("commit", "-qm", "fixture source")
    (repo / "contracts").mkdir()
    shutil.copyfile(SCHEMA, repo / "contracts" / SCHEMA.name)
    return SimpleNamespace(repo=repo, git=git, base=initial, github=_SnapshotGitHub(git))


def _prepare_brain(source, packet):
    return remote_worker.execute_brain_patch_batch(
        checkout=source.repo, batch=packet, issuer_login="brain", owner_login="owner",
        brain_issuers=("brain",), github=source.github)


def _source_patch(source, *, edit=b"after\r\n", remove=False):
    (source.repo / "edit.txt").write_bytes(edit)
    if remove:
        (source.repo / "delete.txt").unlink()
    raw = source.git("diff", "--binary", "HEAD")
    for p, content in source.base.items():
        (source.repo / p).write_bytes(content)
    return raw


def _snapshot_refs(github):
    return [ref for ref in github.refs if ref.startswith("refs/heads/ef02/snapshot/")]


def test_brain_patch_exact_bytes_cli_response_loss_and_restart(brain_git_source, monkeypatch, capsys):
    from ai_commerce.remote import __main__ as cli

    fixture = brain_git_source
    github = fixture.github
    diff = _source_patch(fixture, remove=True)
    packet = brain_patch_batch(diff.decode(), paths=("edit.txt", "delete.txt"), source=github.source)
    request = fixture.repo / "request.json"
    # newline translation must not change the escaped CRLF in the JSON payload
    request.write_text(json.dumps(packet), encoding="utf-8")
    github.lose_snapshot_response = True
    monkeypatch.setattr(cli, "GitHubTransport", lambda *_: github)

    def unexpected(*args, **kwargs):
        pytest.fail("The no-model path reached a legacy dispatch or completion route")

    for name in ("LocalBatchWorker", "run_schedule", "build_completion_event", "start_worker_signal"):
        monkeypatch.setattr(cli, name, unexpected)
    args = ["--request-file", str(request), "--checkout", str(fixture.repo), "--issuer-login", "brain",
            "--owner-login", "owner", "--brain-issuers", "brain", "--issue-number", "42"]
    assert cli.main(["validate", *args]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["acceptance_scope"]["coverage_status"] == "NOT_EVALUATED"
    assert checked["acceptance_scope"]["next_gate"] == "NORMAL_PR_CI_REQUIRED"
    assert not github.calls
    assert cli.main(["run", *args]) == 0
    result = json.loads(capsys.readouterr().out)["actions"][0]
    assert result["status"] == "SOURCE_SNAPSHOT_READY" and result["executor_invoked"] is False
    assert github.comments[0][0] == 42
    assert not candidate_accepted(result)
    assert _snapshot_refs(github) == [result["snapshot_ref"]]
    commit = github.commits[result["snapshot_sha"]]
    assert commit["parents"] == [{"sha": github.source}]
    assert commit["tree"]["sha"] == result["snapshot_tree_sha"]
    with pytest.raises(ValueError, match="CANDIDATE_COMMIT_UNPROVEN"):
        commit_evidence(commit["message"])
    assert result["snapshot_proof"]["manifest"] == {
        "edit.txt": {"mode": "100644", "sha256": _sha256(b"after\r\n")},
        "delete.txt": {"mode": None, "sha256": None}}
    assert (fixture.repo / "edit.txt").read_bytes() == fixture.base["edit.txt"]
    assert not list((fixture.repo / ".local" / "ef02").rglob("completion_event.json"))
    assert [p.read_bytes() for p in (fixture.repo / ".local" / "ef02").rglob("source.diff.patch")] == [diff]
    github.calls.clear()
    monkeypatch.setattr(remote_worker, "_new_worktree_path", unexpected)
    replay, _ = _prepare_brain(fixture, packet)
    assert replay["actions"][0]["reconciled"] is True
    assert replay["actions"][0]["snapshot_sha"] == result["snapshot_sha"]
    assert all(method == "GET" for method, _ in github.calls)
    github.refs[result["snapshot_ref"]] = github.source
    stale, _ = _prepare_brain(fixture, packet)
    assert stale["actions"][0]["error_code"] == "SNAPSHOT_REF_CONFLICT"
    assert all(method == "GET" for method, _ in github.calls)


@pytest.mark.parametrize("problem", ["scope", "wrong-base", ".github/unsafe.yml", ".git/config", "../escape"])
def test_brain_patch_holds_unsafe_diff_before_claim(brain_git_source, problem):
    fixture = brain_git_source
    diff = _source_patch(fixture).decode()
    paths = ("edit.txt",)
    if problem == "scope":
        paths = ("extra.txt",)
    elif problem == "wrong-base":
        diff = diff.replace("\nindex ", "\nindex 0000", 1)
    else:
        diff = diff.replace("edit.txt", problem)
    report, _ = _prepare_brain(fixture, brain_patch_batch(diff, source=fixture.github.source, paths=paths))
    assert report["status"] == "SOURCE_PREPARATION_HELD"
    assert not fixture.github.refs
    assert all(method == "GET" for method, _ in fixture.github.calls)


@pytest.mark.parametrize("conflict", [False, True])
def test_brain_patch_existing_claim_without_snapshot_stays_held(brain_git_source, monkeypatch, conflict):
    from ai_commerce.remote.validation import fingerprint

    fixture = brain_git_source
    packet = brain_patch_batch(_source_patch(fixture).decode(), source=fixture.github.source)
    fixture.github.claim(source_sha=fixture.github.source, attempt_id="prepare-001",
                        fingerprint="0" * 64 if conflict else fingerprint(packet),
                        snapshot_proof_sha256="7" * 64)
    fixture.github.calls.clear()

    def unexpected(*args):
        pytest.fail("An existing claim must be reconciled before another worktree is allocated")

    monkeypatch.setattr(remote_worker, "_new_worktree_path", unexpected)
    report, _ = _prepare_brain(fixture, packet)
    assert report["status"] == "SOURCE_PREPARATION_HELD"
    assert report["actions"][0]["error_code"] == (
        "SNAPSHOT_CLAIM_CONFLICT" if conflict else "SNAPSHOT_EXISTING_CLAIM_HOLD")
    assert not _snapshot_refs(fixture.github)
    assert all(method == "GET" for method, _ in fixture.github.calls)


@pytest.mark.parametrize("shape", ["alias", "tree", "link", "gitlink", "unauthorized"])
def test_brain_patch_direct_route_authenticates_and_checks_pinned_paths(brain_git_source, shape):
    fixture = brain_git_source
    paths = {"alias": ("EDIT.txt",), "tree": ("directory",), "link": ("linked/file.txt",),
             "gitlink": ("nested/file.txt",), "unauthorized": ("edit.txt",)}[shape]
    source = fixture.github.source
    if shape in ("tree", "link", "gitlink"):
        oid = fixture.git("hash-object", "-w", "--", "edit.txt").strip().decode()
        mode, path = {"tree": ("100644", "directory/file.txt"), "link": ("120000", "linked"),
                      "gitlink": ("160000", "nested")}[shape]
        fixture.git("update-index", "--add", "--cacheinfo", mode, source if shape == "gitlink" else oid, path)
        fixture.git("commit", "-qm", "pinned special entry")
        source = fixture.git("rev-parse", "HEAD").strip().decode()
    diff = "--- a/edit.txt\n+++ b/edit.txt\n@@ -1 +1 @@\n-before\n+after\n"
    packet = brain_patch_batch(diff, source=source, paths=paths)
    with pytest.raises(RemoteRequestError):
        remote_worker.execute_brain_patch_batch(
            checkout=fixture.repo, batch=packet, issuer_login="stranger" if shape == "unauthorized" else "brain",
            owner_login="owner", brain_issuers=("brain",), github=fixture.github)
    assert not fixture.github.calls


def _recovery_fixture(fixture, *, damage=None, status="EXECUTION_UNKNOWN", git_dir="original-git-dir"):
    github = fixture.github
    raw = _source_patch(fixture, remove=True)
    original, action = "original-001", "build-source"
    batch_id = "original-batch"
    attempt_root = f"{batch_id}/{action}-{original}"
    final_round = "invocations/001"
    snapshot = {"git_head_after": github.source, "git_dir": git_dir, "scope_valid": True,
                "changed_files": ["delete.txt", "edit.txt"],
                "candidate_file_sha256": {"delete.txt": None, "edit.txt": _sha256(b"after\r\n")},
                "tracked_diff_sha256": _sha256(raw)}
    if damage == "postimage":
        snapshot["candidate_file_sha256"]["edit.txt"] = "0" * 64
    source_bytes = json.dumps(snapshot).encode()
    returned = json.dumps({
        "kind": "AI_COMMERCE_EF01_PROVIDER_BOUNDARY", "version": 1,
        "stage": "EXECUTOR_SUBPROCESS_RETURNED", "executor_process_return_observed": True,
        "executor_exit_code": 0, "work_id": batch_id + ":" + action, "attempt_id": original,
        "invocation_id": original + ":invocation-001", "replay_authorized": False,
    }).encode()
    end = {"repair_round": 1, "invocation_id": original + ":invocation-001",
           "result_file": final_round + "/invocation_result.json", "evidence_dir": final_round,
           "finished_at": "original-finish", "work_id": batch_id + ":" + action, "attempt_id": original,
           "source_base_sha": github.source, "executor_invoked": True, "replay_authorized": False,
           "denied_actions": [], "out_of_scope_files": [],
           "status": status, "executor_exit_code": 0, "provider_return_determinate": status != "EXECUTION_UNKNOWN",
           "final_snapshot": snapshot, **snapshot,
           "evidence_files": {"source_after_verify": final_round + "/source.after_verify.json",
                              "tracked_diff": final_round + "/git.after_verify.diff.patch",
                              "provider_return_observed": final_round + "/provider_return_observed.json"},
           "evidence_sha256": {"source_after_verify": _sha256(source_bytes), "tracked_diff": _sha256(raw),
                               "provider_return_observed": _sha256(returned)}}
    rounds = [{"repair_round": 0, "invocation_id": original + ":invocation-000"}, end]
    ef01 = {**end, "kind": "AI_COMMERCE_ENGINEERING_RESULT", "version": 1, "invocations": rounds,
            "invocation_count": 2, "allowed_prefixes": ["delete.txt", "edit.txt"]}
    action_result = {"source_sha": github.source, "effective_source_sha": github.source,
                     "action_id": action, "attempt_id": original, "status": status, "ef01_status": status,
                     "executor_invoked": True, "ef01_invocations": rounds, "invocation_count": 2,
                     "fingerprint": "a" * 64, "error_code": status, **snapshot}
    batch_result = {"kind": "AI_COMMERCE_REMOTE_BATCH_RESULT", "version": 1, "batch_id": batch_id,
                    "github_workflow_run_id": "123", "source_sha": github.source, "actions": [action_result]}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(batch_id + "/batch_result.json", json.dumps(batch_result))
        z.writestr(attempt_root + "/action_result.json", json.dumps(action_result))
        z.writestr(attempt_root + "/ef01/engineering_result.json", json.dumps(ef01))
        if damage != "missing":
            z.writestr(attempt_root + "/ef01/" + end["result_file"], json.dumps(end))
        z.writestr(attempt_root + "/ef01/" + end["evidence_files"]["source_after_verify"], source_bytes)
        z.writestr(attempt_root + "/ef01/" + end["evidence_files"]["tracked_diff"], raw)
        z.writestr(attempt_root + "/ef01/" + end["evidence_files"]["provider_return_observed"], returned)
        # The previous round's diff is deliberately unrelated.
        z.writestr(attempt_root + "/ef01/invocations/000/git.after_verify.diff.patch", b"stale first round")
        if damage == "unsafe-zip":
            z.writestr("../escape.txt", b"do not extract")
        elif damage == "duplicate":
            z.writestr(batch_id.upper() + "/BATCH_RESULT.JSON", "{}")
    github.archive = archive.getvalue()
    dummy = "--- a/extra.txt\n+++ b/extra.txt\n@@ -1 +1 @@\n-other\n+brain\n"
    packet = brain_patch_batch(dummy, source=github.source, paths=("delete.txt", "edit.txt", "extra.txt"))
    op = packet["actions"][0]["operation"]
    op.update(kind="RECOVER", run_id=123, run_attempt=1, artifact_id=456, archive_sha256=_sha256(github.archive),
              original_action_id=action, original_attempt_id=original,
              final_invocation=0 if damage == "nonfinal" else 1,
              tracked_diff_sha256="0" * 64 if damage == "digest" else _sha256(raw))
    return packet, action_result


@pytest.mark.parametrize("damage", [None, "nonfinal", "missing", "digest", "postimage", "unsafe-zip", "duplicate"])
def test_brain_recovery_uses_final_receipt_postimages_and_optional_patch(brain_git_source, damage):
    fixture = brain_git_source
    packet, original = _recovery_fixture(fixture, damage=damage)
    archive = fixture.github.archive
    report, _ = _prepare_brain(fixture, packet)
    assert fixture.github.archive == archive
    assert original["status"] == "EXECUTION_UNKNOWN"
    assert fixture.github.recovery_reads == 1
    result = report["actions"][0]
    if damage:
        assert result["status"] == "SOURCE_PREPARATION_HELD"
        assert not fixture.github.refs
        assert all(method == "GET" for method, _ in fixture.github.calls)
    else:
        assert result["status"] == "SOURCE_SNAPSHOT_READY"
        proof = result["snapshot_proof"]
        assert proof["source_evidence"]["original_status"] == "EXECUTION_UNKNOWN"
        assert proof["source_evidence"]["provider_return_determinate"] is False
        assert proof["source_evidence"]["replay_authorized"] is False
        assert proof["source_evidence"]["final_invocation"] == 1
        assert proof["manifest"]["delete.txt"] == {"mode": None, "sha256": None}
        assert proof["manifest"]["edit.txt"]["sha256"] == _sha256(b"after\r\n")
        assert proof["manifest"]["extra.txt"]["sha256"] == _sha256(b"brain\n")
        assert not candidate_accepted(result)


@pytest.mark.parametrize("damage", [None, "missing", "outside", "publication"])
def test_failed_ef02_source_snapshot_preserves_original_receipts(brain_git_source, tmp_path, monkeypatch, damage):
    fixture = brain_git_source
    github = fixture.github
    git_dir = fixture.git("rev-parse", "--absolute-git-dir").strip().decode()
    _, outcome = _recovery_fixture(fixture, status="VERIFICATION_FAILED", git_dir=git_dir,
                                   damage=damage if damage == "missing" else None)
    evidence = tmp_path / "original-evidence"
    evidence.mkdir()
    original_root = "original-batch/build-source-original-001/"
    with zipfile.ZipFile(io.BytesIO(github.archive)) as archive:
        for name in archive.namelist():
            if name.startswith(original_root):
                local = evidence / name.removeprefix(original_root)
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_bytes(archive.read(name))
    receipts = {str(p): p.read_bytes() for p in evidence.rglob("*") if p.is_file()}
    report = json.loads(receipts[str(evidence / "ef01" / "engineering_result.json")])
    (fixture.repo / "edit.txt").write_bytes(b"after\r\n")
    (fixture.repo / "delete.txt").unlink()
    (fixture.repo / "contracts" / SCHEMA.name).unlink()
    github.claim(source_sha=github.source, attempt_id=outcome["attempt_id"], fingerprint=outcome["fingerprint"])
    claim = dict(github.refs)
    if damage == "publication":
        def unavailable(**kwargs):
            raise transport.RemoteTransportError("GITHUB_TRANSPORT_UNKNOWN")

        monkeypatch.setattr(github, "source_snapshot", unavailable)
    original = copy.deepcopy(outcome)
    remote_worker._retain_failed_source(
        github=github, outcome=outcome, report=report, batch={"batch_id": "original-batch"},
        action={"allowed_paths": ["edit.txt"] if damage == "outside" else ["delete.txt", "edit.txt"]},
        workspace=fixture.repo, evidence=evidence, git_executable=None)
    assert outcome == original and not candidate_accepted(outcome)
    assert all(Path(p).read_bytes() == raw for p, raw in receipts.items())
    assert all(github.refs[k] == v for k, v in claim.items())
    delivery = json.loads((evidence / "source_snapshot_result.json").read_bytes())
    if damage:
        assert delivery["status"] == ("SOURCE_SNAPSHOT_PUBLICATION_HELD" if damage == "publication"
                                      else "SOURCE_SNAPSHOT_UNPROVEN")
        assert not _snapshot_refs(github)
    else:
        assert delivery["status"] == "SOURCE_SNAPSHOT_READY"
        assert delivery["snapshot_proof"]["source_evidence"]["original_status"] == "VERIFICATION_FAILED"
        assert _snapshot_refs(github) == [delivery["snapshot_ref"]]
        with pytest.raises(ValueError, match="CANDIDATE_COMMIT_UNPROVEN"):
            commit_evidence(github.commits[delivery["snapshot_sha"]]["message"])


def _compose_sibling(fixture, *, path, value, attempt, legacy=False):
    github = fixture.github
    source = github.source
    root_tree = github.commits[source]["tree"]["sha"]
    tree = {**github.trees[root_tree], path: ("100644", github.store_blob(value))}
    target = github.tree_sha(tree)
    github.trees[target] = tree
    proof = {"version": 1, "status": "CANDIDATE_READY", "review_required": False,
             "scope_valid": True, "out_of_scope_files": [], "changed_files": [path], "allowed_paths": [path],
             "candidate_file_sha256": {path: _sha256(value)}, "tracked_diff_sha256": "c" * 64,
             "source_sha": source, "effective_source_sha": source, "action_id": "sibling", "attempt_id": attempt,
             "fingerprint": "e" * 64, "verification": {"status": "BUILD_VERIFIED_FOR_SCOPE", "exit_code": 0,
                 "profile": "project-tests", "argv": ["python", "-m", "pytest", "tests", "-q", "-n", "12"],
                 "evidence_sha256": {"tracked_diff": "c" * 64}, "report_sha256": "d" * 64},
             "provenance": {"executor": "codex", "model": "fixture", "effort": "high",
                            "dependency_candidates": [], "run_id": "123", "run_attempt": "1"}}
    message = "EF02 candidate attempt " + attempt
    if not legacy:
        message += EVIDENCE_MARKER + canonical(proof)
    sha = github.api("POST", "/git/commits", {"message": message, "tree": target, "parents": [source]})["sha"]
    github.refs["refs/heads/ef02/candidate/" + github.attempt_key(attempt)] = sha
    return {"candidate_sha": sha, "candidate_evidence_sha256": evidence_digest(proof)}


@pytest.mark.parametrize("problem", [None, "identical", "conflict", "missing-proof", "scope"])
def test_brain_compose_requires_verified_same_base_nonconflicting_siblings(brain_git_source, problem):
    fixture = brain_git_source
    first = _compose_sibling(fixture, path="edit.txt", value=b"sibling\r\n", attempt="compose-left")
    same_path = problem in ("identical", "conflict")
    second = _compose_sibling(fixture, path="edit.txt" if same_path else "extra.txt",
                              value=b"sibling\r\n" if problem == "identical" else b"different\n",
                              attempt="compose-right", legacy=problem == "missing-proof")
    packet = brain_patch_batch("unused", source=fixture.github.source,
                              paths=("edit.txt",) if problem == "scope" else ("edit.txt", "extra.txt"))
    packet["actions"][0]["operation"] = {"kind": "COMPOSE", "candidates": [first, second]}
    fixture.github.calls.clear()
    report, _ = _prepare_brain(fixture, packet)
    result = report["actions"][0]
    if problem in (None, "identical"):
        assert result["status"] == "SOURCE_SNAPSHOT_READY"
        assert set(result["snapshot_proof"]["manifest"]) == ({"edit.txt"} if same_path else {"edit.txt", "extra.txt"})
        assert not any("/ef02/integrated/" in ref for ref in fixture.github.refs)
    else:
        assert result["status"] == "SOURCE_PREPARATION_HELD"
        assert not _snapshot_refs(fixture.github)
        assert all(method == "GET" for method, _ in fixture.github.calls)


def test_repository_markdown_clean_filter_requires_lf_before_verification():
    """Reproduce #149 using real repository attributes without Git writes."""
    repo = Path(__file__).resolve().parents[1]
    relative = "docs/engineering/EF02_SCOPE_PUBLISH_IMPLEMENTATION_2026-10-30.md"
    attrs = subprocess.run(
        ["git", "-C", str(repo), "check-attr", "text", "eol", "filter", "working-tree-encoding", "--", relative],
        capture_output=True, check=True, text=True,
    ).stdout
    assert relative + ": text: set" in attrs
    assert relative + ": eol: lf" in attrs
    assert relative + ": filter: unspecified" in attrs
    assert relative + ": working-tree-encoding: unspecified" in attrs
    raw = b"# Verified generated documentation\r\n\r\nPreserve byte integrity.\r\n"
    with pytest.raises(GitByteConsistencyError, match="CANDIDATE_GIT_FILTER_MISMATCH"):
        assert_candidate_git_filter_consistency(repo, [(relative, raw, "100644")])
    canonical_bytes = raw.replace(b"\r\n", b"\n")
    assert_candidate_git_filter_consistency(repo, [(relative, canonical_bytes, "100644")])


def _candidate_repo(tmp_path, monkeypatch):
    """Real candidate bytes with modeled Git observations; no fixture Git writes.

    Real Git snapshot/rename/filter behavior remains covered by the existing
    integration and byte-consistency tests. These cases exercise publication.
    """
    repo = tmp_path / "candidate"
    repo.mkdir()
    (repo / "old.txt").write_bytes(b"original\n")
    baseline = _files(repo)
    snapshot = lambda root, scope, deadline: _snapshot_fake(root, baseline, {"scope": scope})
    monkeypatch.setattr(runner, "_snapshot", snapshot)
    monkeypatch.setattr(transport, "_snapshot", snapshot)
    monkeypatch.setattr(transport, "assert_candidate_git_filter_consistency", lambda *a: None)
    return repo


def _ordinary_candidate(tmp_path, monkeypatch):
    context = _worker_fixture(tmp_path, monkeypatch, real_git=False, drift="src/ordinary.py")
    result = context.worker.execute_action(_action("a"))
    return context, result


def test_ordinary_drift_pass_publishes_once_with_immutable_review_evidence(tmp_path, monkeypatch):
    context, result = _ordinary_candidate(tmp_path, monkeypatch)
    assert result["status"] == REVIEW_STATUS
    assert result["review_required"] is result["scope_review_required"] is True
    assert result["scope_valid"] is False
    assert result["out_of_scope_files"] == ["src/ordinary.py"]
    assert result["candidate_sha"] and len(context.candidates) == 1
    assert len(context.calls) == 2 and result["repair_rounds_used"] == 1
    proof = result["candidate_evidence"]
    assert proof == context.candidates[0]["evidence"]
    assert proof["allowed_paths"] == _action("a")["allowed_paths"]
    assert proof["verification"]["status"] == "VERIFIED_SCOPE_REVIEW_REQUIRED"
    assert proof["verification"]["exit_code"] == 0
    assert result["candidate_evidence_sha256"] == evidence_digest(proof)
    assert result["tracked_diff_sha256"] == proof["tracked_diff_sha256"]
    assert result["candidate_file_sha256"] == proof["candidate_file_sha256"]
    report = Path(result["evidence_path"]) / "ef01" / "engineering_result.json"
    assert hashlib.sha256(report.read_bytes()).hexdigest() == proof["verification"]["report_sha256"]
    schema = json.loads((Path(__file__).parents[1] / "contracts/RemoteCandidateEvidence.v1.schema.json").read_text())
    Draft202012Validator(schema).validate(proof)
    assert not candidate_accepted(result)
    assert context.worker.execute_action(_action("a"))["status"] == "DUPLICATE_CLAIM_NO_REEXECUTION"
    assert len(context.candidates) == 1


def test_allowed_pass_preserves_normal_candidate_status(tmp_path, monkeypatch):
    context = _worker_fixture(tmp_path, monkeypatch, real_git=False)
    result = context.worker.execute_action(_action("a"))
    assert result["status"] == "CANDIDATE_READY" and candidate_accepted(result)
    assert result["scope_valid"] is True and result["review_required"] is False
    assert result["out_of_scope_files"] == [] and len(context.candidates) == 1
    validate_candidate_evidence(result["candidate_evidence"])


def test_review_requires_fresh_broad_run_even_with_registered_narrow_group(tmp_path, monkeypatch):
    context = _worker_fixture(tmp_path, monkeypatch, real_git=False, drift="src/ordinary.py")
    monkeypatch.setattr(mt, "approved_groups", lambda: (
        mt.TestGroup("mapped", ("tests/test_scope.py",), (), ("impl.py", "kept.txt", "src/ordinary.py")),))
    context.worker.profiles["mapped-narrow"] = ["python", "-m", "pytest", "tests/test_scope.py", "-q"]
    result = context.worker.execute_action(_action("a"))
    assert result["status"] == REVIEW_STATUS
    groups = result["ef01_invocations"][-1]["minimum_test"]["groups"]
    assert len(groups) == 1 and groups[0]["group"] == "registered-fallback"
    assert groups[0]["state"] == "EXECUTE"
    assert groups[0]["binding"]["argv"] == context.worker.profiles["project-tests"]


@pytest.mark.parametrize("drift", [".github/workflows/blocked.yml", "credentials/token.json", ".env.production", ".gitignore"])
def test_protected_drift_stops_before_verification_and_publication(tmp_path, monkeypatch, drift):
    context = _worker_fixture(tmp_path, monkeypatch, real_git=False, drift=drift)
    result = context.worker.execute_action(_action("a"))
    assert result["status"] == "SCOPE_VIOLATION"
    assert result["verify_exit_code"] is None and result["candidate_sha"] is None
    assert not context.candidates and len(context.calls) == 1


@pytest.mark.parametrize("kind", ["fail", "unknown", "child-nonzero", "nonordinary"])
def test_failed_unknown_and_nonordinary_drift_never_publish(tmp_path, monkeypatch, kind):
    drift = "payload.exe" if kind == "nonordinary" else "src/ordinary.py"
    context = _worker_fixture(tmp_path, monkeypatch, real_git=False, drift=drift,
                              fail=("a",) if kind == "fail" else ())
    if kind in ("unknown", "child-nonzero"):
        child = remote.subprocess.Popen

        class Unknown(child):
            def communicate(self, timeout=None):
                output = super().communicate(timeout)
                if kind == "child-nonzero":
                    self.returncode = 1
                else:
                    args = build_parser().parse_args(self.argv[3:])
                    path = args.out_dir / "engineering_result.json"
                    report = json.loads(path.read_text())
                    report["status"] = "EXECUTION_UNKNOWN"
                    path.write_text(json.dumps(report))
                return output

        monkeypatch.setattr(remote.subprocess, "Popen", Unknown)
    result = context.worker.execute_action(_action("a"))
    assert result["status"] in ("VERIFICATION_FAILED", "EXECUTION_UNKNOWN", "CANDIDATE_INTEGRITY_FAILED")
    assert result["candidate_sha"] is None and not context.candidates


@pytest.mark.parametrize("kind", ["proof-missing", "proof-tamper", "log-tamper", "flag", "outside", "exit"])
def test_review_publication_requires_intact_registered_proof_and_honest_scope(tmp_path, monkeypatch, kind):
    context = _worker_fixture(tmp_path, monkeypatch, real_git=False, drift="src/ordinary.py")
    child = remote.subprocess.Popen

    class Tamper(child):
        def communicate(self, timeout=None):
            output = super().communicate(timeout)
            args = build_parser().parse_args(self.argv[3:])
            path = args.out_dir / "engineering_result.json"
            report = json.loads(path.read_text())
            if kind == "proof-missing":
                report.pop("minimum_test")
            elif kind == "proof-tamper":
                report["minimum_test"]["groups"][0]["evidence_sha256"] = "0" * 64
            elif kind == "log-tamper":
                (args.out_dir / report["evidence_files"]["verify_stdout"]).write_text("tampered")
            elif kind == "flag":
                report["scope_valid"] = True
            elif kind == "outside":
                report["out_of_scope_files"] = []
            else:
                report["verify_exit_code"] = 1
            path.write_text(json.dumps(report))
            return output

    monkeypatch.setattr(remote.subprocess, "Popen", Tamper)
    result = context.worker.execute_action(_action("a"))
    assert result["status"] in ("UNPROVEN", "CANDIDATE_INTEGRITY_FAILED", "VERIFICATION_FAILED")
    assert result["candidate_sha"] is None and not context.candidates


def test_transport_commit_binds_review_and_exact_manifest_with_create_only_ref(tmp_path, monkeypatch):
    repo = _candidate_repo(tmp_path, monkeypatch)
    (repo / "ordinary.py").write_bytes(b"verified\n")
    proof = candidate_evidence(repo, "scope-001", ["old.txt"])
    github = RecordingTransport()
    result = github.candidate(source_sha=proof["effective_source_sha"], attempt_id=proof["attempt_id"],
                              workspace=repo, paths=proof["changed_files"],
                              expected_hashes=proof["candidate_file_sha256"], evidence=proof)
    assert result["status"] == REVIEW_STATUS and result["review_required"] is True
    assert commit_evidence(github.commit_data["message"]) == proof
    assert github.commit_data["parents"] == [proof["effective_source_sha"]]
    assert result["candidate_ref"].startswith("refs/heads/ef02/candidate/")
    assert result["candidate_evidence_sha256"] == evidence_digest(proof)
    assert all(method in ("GET", "POST") for method, _ in github.calls)
    assert github.calls[-1] == ("POST", "/git/refs")


@pytest.mark.parametrize("kind", ["missing", "status", "hash", "source", "unexpected-file", "patch"])
def test_transport_rejects_missing_or_altered_proof_before_any_api(tmp_path, monkeypatch, kind):
    repo = _candidate_repo(tmp_path, monkeypatch)
    (repo / "ordinary.py").write_bytes(b"verified\n")
    proof = candidate_evidence(repo, "scope-002", ["old.txt"])
    source, paths, hashes = proof["effective_source_sha"], list(proof["changed_files"]), dict(proof["candidate_file_sha256"])
    if kind == "missing":
        proof = None
    elif kind == "status":
        proof["status"] = "CANDIDATE_READY"
    elif kind == "hash":
        proof["candidate_file_sha256"]["ordinary.py"] = "0" * 64
    elif kind == "source":
        proof["effective_source_sha"] = "b" * 40
    elif kind == "unexpected-file":
        (repo / "unexpected.txt").write_text("unverified")
    else:
        proof["tracked_diff_sha256"] = "0" * 64
        proof["verification"]["evidence_sha256"]["tracked_diff"] = "0" * 64
    github = RecordingTransport()
    with pytest.raises(transport.CandidateIntegrityError):
        github.candidate(source_sha=source, attempt_id="scope-002", workspace=repo,
                         paths=paths, expected_hashes=hashes, evidence=proof)
    assert not github.calls


@pytest.mark.parametrize("path", [".git/config", ".github/unsafe", "secrets/token", "../escape", "C:/escape", "nested/../../escape", "private.pem"])
def test_transport_unsafe_paths_never_read_or_publish(tmp_path, path):
    github = RecordingTransport()
    with pytest.raises(transport.CandidateIntegrityError, match="CANDIDATE_UNSAFE_PATH"):
        github.candidate(source_sha="a" * 40, attempt_id="unsafe", workspace=tmp_path,
                         paths=[path], expected_hashes={path: None})
    assert not github.calls


def test_symlink_ancestor_rejected_before_hashing_or_transport(tmp_path, monkeypatch):
    # Deterministic Windows regression without requiring symlink privileges.
    original = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda p: p.name == "link" or original(p))
    path = "link/secret.txt"
    assert runner._candidate_hashes(tmp_path, [path])[path].startswith("UNSAFE_PATH:")
    github = RecordingTransport()
    with pytest.raises(transport.CandidateIntegrityError, match="CANDIDATE_UNSAFE_PATH"):
        github.candidate(source_sha="a" * 40, attempt_id="unsafe", workspace=tmp_path,
                         paths=[path], expected_hashes={path: None})
    assert not github.calls


@pytest.mark.parametrize("directory", ["build", "__pycache__", ".local"])
def test_ignored_unsafe_untracked_content_cannot_hide_behind_gitignore(tmp_path, monkeypatch, directory):
    unsafe = tmp_path / directory / "nested" / ".env.production"
    unsafe.parent.mkdir(parents=True)
    unsafe.write_text("fixture-only")
    (tmp_path / directory / "ordinary.txt").write_text("cache/evidence")
    def status(argv, **kwargs):
        assert "--ignored=matching" in argv and "status" in argv
        return subprocess.CompletedProcess(argv, 0, f"!! {directory}/\0".encode(), b"")
    monkeypatch.setattr(runner.subprocess, "run", status)
    changed = runner._changes(tmp_path)
    assert changed == [f"{directory}/nested/.env.production"]
    assert runner._protected_change(changed)


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_generated_pytest_and_script_bytecode_caches_are_not_source_drift(tmp_path, monkeypatch, newline):
    cache = tmp_path / ".pytest_cache"
    cache.mkdir()
    (cache / ".gitignore").write_bytes(newline.join([b"# Created by pytest automatically.", b"*", b""]))
    (cache / "README.md").write_text("pytest cache")
    scripts = tmp_path / ".github/scripts"
    (scripts / "__pycache__").mkdir(parents=True)
    (scripts / "probe.py").write_text("# tracked helper fixture")
    (scripts / "__pycache__/probe.cpython-314.pyc").write_bytes(b"bytecode fixture")
    monkeypatch.setattr(runner.subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(
        argv, 0, b"!! .pytest_cache/\0!! .github/scripts/__pycache__/\0", b""))
    assert runner._changes(tmp_path) == []


@pytest.mark.parametrize("path,content", [
    (".pytest_cache/.gitignore", b"altered control file\n"),
    (".pytest_cache/.env.production", b"fixture-only"),
    (".github/scripts/__pycache__/credentials.json", b"fixture-only"),
    (".github/scripts/__pycache__/unknown.cpython-314.pyc", b"unmatched bytecode"),
    (".github/workflows/ignored.yml", b"unsafe control change"),
])
def test_generated_cache_exceptions_do_not_hide_unsafe_ignored_changes(tmp_path, monkeypatch, path, content):
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_bytes(content)
    ignored = (".pytest_cache/" if path.startswith(".pytest_cache/") else
               ".github/scripts/__pycache__/" if path.startswith(".github/scripts/") else path)
    monkeypatch.setattr(runner.subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(
        argv, 0, f"!! {ignored}\0".encode(), b""))
    changed = runner._changes(tmp_path)
    assert changed == [path]
    assert runner._protected_change(changed)


@pytest.mark.parametrize("forged_status", [REVIEW_STATUS, "CANDIDATE_READY"])
def test_scheduler_scope_review_blocks_fanin_even_if_status_is_renamed(forged_status):
    called = []
    batch = {"batch_id": "scope", "source_sha": "a" * 40,
             "actions": [_action("a"), _action("b", ("a",))]}

    def work(action):
        called.append(action["action_id"])
        return {"status": forged_status, "review_required": True, "candidate_sha": "b" * 40}

    report = run_schedule(batch, work)
    assert called == ["a"] and report["succeeded"] == 0
    assert report["status"] == "PARTIAL_OR_FAILED"
    assert report["actions"][0]["review_required"] is True
    assert report["actions"][1]["status"] == "BLOCKED_DEPENDENCY"


def test_raw_commit_prevents_transport_and_reuse_from_laundering_review(tmp_path, monkeypatch):
    repo = _candidate_repo(tmp_path, monkeypatch)
    (repo / "ordinary.py").write_text("verified")
    proof = candidate_evidence(repo, "original", ["old.txt"])

    class ImmutableReview(RecordingTransport):
        def api(self, method, path, data=None):
            self.calls.append((method, path))
            assert method == "GET"  # No composition writes before Brain assessment.
            if "/git/ref/" in path:
                return {"object": {"sha": "b" * 40}}
            if path.endswith("b" * 40):
                return {"message": "EF02 candidate attempt original" + EVIDENCE_MARKER + canonical(proof),
                        "tree": {"sha": "c" * 40}, "parents": [{"sha": proof["source_sha"]}]}
            if "/git/trees/" in path:
                return {"tree": [], "truncated": False}
            return {"tree": {"sha": "d" * 40}}

    github = ImmutableReview()
    # All mutable result flags are stripped/rewritten; the pinned commit retains truth.
    with pytest.raises(transport.RemoteTransportError, match="DEPENDENCY_BRAIN_SCOPE_REVIEW_REQUIRED"):
        github.integrated_source(source_sha=proof["source_sha"], attempt_id="consumer", dependencies=[{
            "status": "CANDIDATE_READY", "candidate_sha": "b" * 40,
            "review_required": False, "candidate_evidence_sha256": evidence_digest(proof)}])
    with pytest.raises(transport.RemoteTransportError, match="REUSE_BRAIN_SCOPE_REVIEW_REQUIRED"):
        github.verify_reused_candidate({"attempt_id": "original", "candidate_sha": "b" * 40,
            "candidate_ref": "refs/heads/ef02/candidate/" + github.attempt_key("original")})


@pytest.mark.parametrize("metadata", [{"review_required": True}, {"scope_review_required": True},
    {"out_of_scope_files": ["ordinary.py"]}, {"candidate_evidence": {"status": REVIEW_STATUS}}])
def test_approved_registry_cannot_erase_unreviewed_candidate(metadata):
    entry = {"attempt_id": "original", **metadata}
    with pytest.raises(RemoteRequestError, match="REUSE_BRAIN_SCOPE_REVIEW_REQUIRED"):
        approve_reuse({"source_sha": "a" * 40}, {"attempt_id": "original"}, {"candidates": {"original": entry}})


def test_completion_roundtrip_and_provenance_preserve_review_digest(tmp_path, monkeypatch):
    _, result = _ordinary_candidate(tmp_path, monkeypatch)
    report = {"kind": "AI_COMMERCE_REMOTE_BATCH_RESULT", "version": 1, "batch_id": "scope",
              "source_sha": result["source_sha"], "status": "PARTIAL_OR_FAILED",
              "actions": [result], "total": 1, "succeeded": 0,
              "github_workflow_run_id": "42", "github_issue_number": 12,
              "wake_event_status": "RECORDED_UNBOUND"}
    event = build_completion_event(report, repository="owner/repo", run_id=42, run_attempt=1, issue_number=12)
    report["wake_event_id"] = event["event_id"]
    assert validate_completion_event(event) == event
    assert event["actions"][0]["review_required"] is True
    assert event["actions"][0]["candidate_evidence_sha256"] == result["candidate_evidence_sha256"]
    provenance = GitHubArtifactProvenance("owner/repo", 42, 1, "ef02-evidence", "completed", attestation_verified=True)
    authority = SimpleNamespace(verify_artifact=lambda *a, **k: True)
    verify_provenance(event, report, provenance, authority=authority)
    report["actions"][0]["candidate_evidence_sha256"] = "0" * 64
    with pytest.raises(ProvenanceError, match="ACTIONS_REVIEW_METADATA_MISMATCH"):
        verify_provenance(event, report, provenance, authority=authority)


def test_completion_cannot_turn_review_candidate_into_success(tmp_path, monkeypatch):
    _, result = _ordinary_candidate(tmp_path, monkeypatch)
    result["status"] = "CANDIDATE_READY"
    report = {"kind": "AI_COMMERCE_REMOTE_BATCH_RESULT", "version": 1, "batch_id": "scope",
              "source_sha": result["source_sha"], "status": "COMPLETE", "actions": [result], "total": 1, "succeeded": 1}
    with pytest.raises(CompletionEventError, match="CANDIDATE_SCOPE_REVIEW_LAUNDERED"):
        build_completion_event(report, repository="owner/repo", run_id=42, run_attempt=1, issue_number=12)


@pytest.mark.parametrize("drift", [None, "src/ordinary.py"])
def test_v21_strict_mode_holds_unowned_worker_fixture_without_candidate(tmp_path, monkeypatch, drift):
    context = _worker_fixture(tmp_path, monkeypatch, real_git=False, drift=drift, legacy_selector=False)
    monkeypatch.setenv("MT01_V21_ENABLED", "1")
    result = context.worker.execute_action(_action("a"))
    assert result["status"] == "UNPROVEN"
    assert result["candidate_sha"] is None and not context.candidates
    assert not candidate_accepted(result)
    assert result["ef01_invocations"][-1]["minimum_test"]["impact_v21"]["mode"] == "HOLD_MAPPING"


def test_worker_fixture_pins_python_executable_under_xdist_base_interpreter(tmp_path, monkeypatch):
    import shutil
    import sys

    wrapper = tmp_path / ("python_wrapper.exe" if sys.platform == "win32" else "python_wrapper")
    wrapper.write_bytes(b"wrapper")
    monkeypatch.setattr(shutil, "which", lambda cmd, *_a, **_kw: str(wrapper) if cmd == "python" else None)
    monkeypatch.setattr(sys, "executable", getattr(sys, "_base_executable", sys.executable))
    context = _worker_fixture(tmp_path, monkeypatch, real_git=False)
    assert Path(shutil.which("python")).resolve() == Path(sys.executable).resolve()
    result = context.worker.execute_action(_action("a"))
    assert result["status"] == "CANDIDATE_READY"
    assert result["ef01_invocations"][-1]["minimum_test"]["groups"][0]["binding"]["environment_proven"] is True
