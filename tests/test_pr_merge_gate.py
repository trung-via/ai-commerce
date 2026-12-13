"""Contract tests for owner-backed Brain PASS -> protected auto-merge.

Mocks require no GitHub credentials or paid executor. Brain PASS is a pinned
decision distinct from ordinary Human approval. CI failure, changed HEAD/base,
HOLD and missing proof must never merge.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def gate():
    path = ROOT / ".github" / "scripts" / "pr-merge-gate.py"
    spec = importlib.util.spec_from_file_location("ai_commerce_merge_gate", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    # Unit mock has one synthetic owner; production loads reviewed main code.
    from ai_commerce.engineering.minimum_test import TestGroup
    module.approved_groups = lambda: (
        TestGroup("fixture", ("tests/test_minimum_test.py",), ("fixture.ac",),
                  ("src/ai_commerce/product/identity.py",)),)
    # The fixture intentionally tests a synthetic owner graph. Once main adds
    # committed MT01 component manifests, the production loader correctly
    # expects their real owners; they must not contaminate this synthetic fake.
    # Production protected_owner_groups() remains unchanged and is tested
    # independently with a real owner registry.
    module.protected_owner_groups = lambda: tuple(module.approved_groups())
    return module


class FakeGitHub:
    repo = "trung-via/ai-commerce"
    pr = 219
    head = "a" * 40
    base = "b" * 40

    def __init__(self, g, *, ci="in_progress", changed_head=False,
                 changed_base=False, jobs_ok=True, approval=True,
                 revoked=False, latest_failed=False, receipt_ok=True,
                 tampered_artifact=False, forged_collected_case=False,
                 extra_changed_path=None, source_test_path=None):
        self.g = g
        self.ci = ci
        self.changed_head = changed_head
        self.changed_base = changed_base
        self.jobs_ok = jobs_ok
        self.approval = approval
        self.revoked = revoked
        self.latest_failed = latest_failed
        self.receipt_ok = receipt_ok
        self.tampered_artifact = tampered_artifact
        self.forged_collected_case = forged_collected_case
        self.extra_changed_path = extra_changed_path
        self.source_test_path = source_test_path
        self.writes = []

    def read_artifact(self, artifact_id):
        import io
        import hashlib
        import json
        import zipfile
        if artifact_id not in (1000, 1001):
            raise ValueError("UNKNOWN_TEST_ARTIFACT")
        os_name = "windows-latest"
        test_path = self.source_test_path or "tests/test_minimum_test.py"
        test_module = test_path.removesuffix(".py").replace("/", ".")
        plan = {
            "version": 2, "base_sha": self.base, "candidate_sha": "c" * 40,
            "mode": "TARGETED", "changed_paths": ["src/ai_commerce/product/identity.py"],
            "selected_tests": [test_path],
        }
        plan_bytes = json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
        xml = (f'<testsuites><testsuite><testcase classname="{test_module}" '
               'name="test_ok"/></testsuite></testsuites>').encode()
        if self.forged_collected_case:
            xml = b'<testsuites><testsuite><testcase classname="tests.test_unrelated" name="test_ok"/></testsuite></testsuites>'
        receipt = {
            "schema": "MT01_VERIFICATION_EVIDENCE_V2", "source_sha": "c" * 40,
            "base_sha": self.base, "pr_head_sha": self.head,
            "platform": "Windows",
            "selection_mode": "TARGETED",
            "selected_test_files": [test_path],
            "plan_sha256": hashlib.sha256(plan_bytes).hexdigest(),
            "selector_sha256": "a" * 64, "registry_sha256": "b" * 64,
            "chunks": [{
                "test_files": [test_path], "exit_code": 0,
                "junit_sha256": hashlib.sha256(xml).hexdigest(),
                "testcases": 1, "counts": {"passed": 1, "skipped": 0, "failed": 0, "errors": 0},
                "observed_cases": [
                    "tests.test_unrelated::test_ok" if self.forged_collected_case
                    else test_module + "::test_ok"],
            }],
            "collected_count": 1, "executed_count": 1, "passed_count": 1,
            "skipped_count": 0, "failed_count": 0, "error_count": 0,
        }
        if getattr(self, "tampered_artifact", False):
            receipt["executed_count"] = 2
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("plan.json", json.dumps(plan))
            archive.writestr("evidence.json", json.dumps(receipt))
            archive.writestr("chunk-0.xml", xml)
        return buffer.getvalue()

    def __call__(self, path, method="GET", body=None):
        assert path.startswith("/repos/" + self.repo + "/")
        if method == "PUT":
            assert path == f"/repos/{self.repo}/pulls/{self.pr}/merge"
            self.writes.append(body)
            return {"merged": True, "sha": "c" * 40}
        if path == f"/repos/{self.repo}/pulls/{self.pr}":
            return {
                "number": self.pr, "state": "open", "merged": False,
                "draft": False, "mergeable": True,
                "head": {"sha": self.head if not self.changed_head else "d" * 40},
                "base": {"sha": self.base if not self.changed_base else "e" * 40,
                         "ref": "main"},
            }
        if path == f"/repos/{self.repo}/pulls/{self.pr}/files?per_page=100":
            paths = [{"filename": "src/ai_commerce/product/identity.py",
                      "status": "modified"}]
            if self.extra_changed_path:
                paths.append({"filename": self.extra_changed_path,
                              "status": "modified"})
            return paths
        if path == f"/repos/{self.repo}/branches/main":
            return {"commit": {"sha": self.base}}
        if path == f"/repos/{self.repo}/issues/{self.pr}/comments?per_page=100":
            if not self.approval:
                return []
            text = self.g.approval_text(self.pr, self.head, self.base, revoke=self.revoked)
            return [{"id": 123, "user": {"login": "trung-via"},
                     "author_association": "OWNER", "body": text}]
        if path.startswith(f"/repos/{self.repo}/actions/runs?"):
            if self.latest_failed:
                return {"workflow_runs": [
                    {"id": 100, "event": "pull_request", "status": "completed",
                     "conclusion": "success", "head_sha": self.head,
                     "created_at": "2026-11-02T00:00:00Z", "path": self.g.CI_WORKFLOW},
                    {"id": 200, "event": "pull_request", "status": "completed",
                     "conclusion": "failure", "head_sha": self.head,
                     "created_at": "2026-11-02T01:00:00Z", "path": self.g.CI_WORKFLOW},
                ]}
            return {"workflow_runs": [
                {"id": 200, "event": "pull_request", "status": self.ci,
                 "conclusion": "success" if self.ci == "completed" else None,
                 "head_sha": self.head, "created_at": "2026-11-02T01:00:00Z",
                 "path": self.g.CI_WORKFLOW}
            ]}
        if path == f"/repos/{self.repo}/actions/runs/200/jobs?per_page=100":
            jobs = []
            for os_name in ("windows-latest",):
                steps = [{"name": self.g.PYTEST_STEP, "conclusion": "success"},
                         {"name": self.g.RECEIPT_STEP, "conclusion": "success"},
                         {"name": self.g.ORACLE_STEP, "conclusion": "success"},
                         {"name": self.g.NODE_STEP,
                          "conclusion": "success" if self.jobs_ok else "skipped"}]
                jobs.append({"name": f"tests ({os_name})", "status": "completed",
                             "conclusion": "success", "steps": steps})
            return {"jobs": jobs}
        if path == f"/repos/{self.repo}/actions/runs/200/artifacts?per_page=100":
            artifacts = [
                {"id": 1000 + i, "name": f"mt01-v21-{os_name}-200",
                 "expired": False, "size_in_bytes": 1024,
                 "workflow_run": {"id": 200, "head_sha": self.head}}
                for i, os_name in enumerate(("windows-latest",))
            ]
            return {"artifacts": artifacts if self.receipt_ok else []}
        if path == f"/repos/{self.repo}/pulls?state=open&per_page=100":
            return [{"number": self.pr, "state": "open",
                     "base": {"ref": "main"}, "head": {"sha": self.head}}]
        raise AssertionError(f"Unexpected {method} {path}")


class EF02OriginalProofGitHub(FakeGitHub):
    """A source-bound, owner-authenticated, real-run-shaped EF02 fixture."""

    def __init__(self, gate, *, altered_bytes=False, bad_artifact=False):
        super().__init__(gate, ci="in_progress")
        import hashlib
        self.contents = b"source already tested by EF02"
        self.altered_bytes = altered_bytes
        self.bad_artifact = bad_artifact
        self.ci_hits = 0
        self.evidence = {
            "version": 1, "status": "CANDIDATE_READY",
            "scope_valid": True, "review_required": False,
            "out_of_scope_files": [],
            "changed_files": ["src/ai_commerce/product/identity.py"],
            "allowed_paths": ["src/ai_commerce/product/identity.py"],
            "candidate_file_sha256": {
                "src/ai_commerce/product/identity.py":
                    hashlib.sha256(self.contents).hexdigest()},
            "effective_source_sha": self.base, "source_sha": self.base,
            "action_id": "EXACT_SOURCE", "attempt_id": "exact-01",
            "verification": {
                "status": "BUILD_VERIFIED_FOR_SCOPE", "exit_code": 0,
                "argv": ["python", "-m", "pytest", "tests/test_minimum_test.py", "-q"],
                "evidence_sha256": {"mt01_0_evidence": "f" * 64},
                "report_sha256": "e" * 64,
            },
            "provenance": {"run_id": "401", "run_attempt": "1"},
        }

    def read_artifact(self, artifact_id):
        import io
        import json
        import zipfile
        if artifact_id != 501 or self.bad_artifact:
            return b"broken proof"
        report = {
            "status": "COMPLETE", "github_workflow_run_id": "401",
            "actions": [{
                "action_id": "EXACT_SOURCE", "attempt_id": "exact-01",
                "status": "CANDIDATE_READY", "candidate_sha": self.head,
                "candidate_evidence": self.evidence,
            }],
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("batch-id/batch_result.json", json.dumps(report))
        return buf.getvalue()

    def __call__(self, path, method="GET", body=None):
        import base64
        import json
        prefix = f"/repos/{self.repo}"
        if path == f"{prefix}/pulls/{self.pr}":
            obj = super().__call__(path, method, body)
            obj["head"]["ref"] = "ef02/candidate/exact-01"
            return obj
        if path == f"{prefix}/git/commits/{self.head}":
            return {
                "sha": self.head, "parents": [{"sha": self.base}],
                "message": "EF02 candidate attempt exact-01" + self.g.EF02_MARKER
                           + json.dumps(self.evidence, sort_keys=True,
                                        separators=(",", ":")),
            }
        if path == f"{prefix}/contents/src/ai_commerce/product/identity.py?ref={self.head}":
            raw = self.contents + (b" extra" if self.altered_bytes else b"")
            return {"encoding": "base64", "content": base64.b64encode(raw).decode()}
        if path == f"{prefix}/actions/runs/401":
            return {
                "id": 401, "run_attempt": 1,
                "path": ".github/workflows/issue-ingress.yml",
                "event": "issues", "head_sha": self.base,
                "actor": {"login": "trung-via"},
                "status": "completed", "conclusion": "success",
            }
        if path == f"{prefix}/actions/runs/401/attempts/1/jobs?per_page=100":
            return {"jobs": [{
                "name": "ef02 / execute", "conclusion": "success",
                "steps": [
                    {"name": "Execute bounded concurrent EF01 jobs",
                     "conclusion": "success"},
                    {"name": "Preserve all attempt evidence even when actions fail",
                     "conclusion": "success"},
                ],
            }]}
        if path == f"{prefix}/actions/runs/401/artifacts?per_page=100":
            return {"artifacts": [{
                "id": 501, "name": "ef02-results-401-1",
                "expired": False,
                "workflow_run": {"id": 401, "head_sha": self.base},
            }]}
        if path.startswith(f"{prefix}/actions/runs?"):
            self.ci_hits += 1
        return super().__call__(path, method, body)


class EF02OriginalProofMainAdvance(EF02OriginalProofGitHub):
    """Original EF02 receipt with independently observed protected-main drift."""
    live_main = "d" * 40

    def __init__(self, gate, *, drift_paths, comparison_ok=True,
                 altered_bytes=False):
        super().__init__(gate, altered_bytes=altered_bytes)
        self.drift_paths = drift_paths
        self.comparison_ok = comparison_ok

    def __call__(self, path, method="GET", body=None):
        prefix = f"/repos/{self.repo}"
        if path == f"{prefix}/branches/main":
            return {"commit": {"sha": self.live_main}}
        if path == f"{prefix}/compare/{self.base}...{self.live_main}":
            if not self.comparison_ok:
                return {"status": "diverged", "files": []}
            return {
                # A GitHub merge commit typically advances by two commits:
                # the PR head and its merge commit.
                "status": "ahead", "ahead_by": 2, "behind_by": 0,
                "total_commits": 2,
                "merge_base_commit": {"sha": self.base},
                "files": [{"filename": filename, "status": "modified"}
                          for filename in self.drift_paths],
            }
        return super().__call__(path, method, body)


def test_ef02_original_proof_merges_across_disjoint_trusted_control_update(gate):
    """Main's proof-gate repair cannot force a second EF02 Windows execution."""
    api = EF02OriginalProofMainAdvance(gate, drift_paths=[
        ".github/scripts/pr-merge-gate.py",
        ".github/workflows/brain-pass-auto-merge.yml",
        ".github/workflows/ef02-tests.yml",
        "tests/test_pr_merge_gate.py",
    ])
    verdict = gate.verify_one(api, api.repo, api.pr)
    assert verdict.status == "READY_FOR_MERGE"
    assert verdict.reason == "EF02_EXACT_SOURCE_PROOF_REUSED"
    assert api.ci_hits == 0
    assert gate.process(api, api.repo, _approval_event(gate))[0]["status"] == "MERGED"
    assert api.writes == [{"sha": api.head, "merge_method": "merge"}]


def test_ef02_proof_stage_trace_survives_historical_workflow_env(
    gate, monkeypatch, capsys,
):
    # The pull_request_review workflow is read from the old candidate ref,
    # which cannot be assumed to define EF02_PROOF_TRACE in its step env.
    monkeypatch.delenv("EF02_PROOF_TRACE", raising=False)
    api = EF02OriginalProofMainAdvance(
        gate, drift_paths=[".github/scripts/pr-merge-gate.py"])
    assert gate.verify_one(api, api.repo, api.pr).status == "READY_FOR_MERGE"
    output = capsys.readouterr().out
    assert "EF02_ORIGINAL_PROOF_STAGE=MAIN_CONTROL_DRIFT_VERIFIED" in output
    assert "EF02_ORIGINAL_PROOF_STAGE=FINAL_EXACT_EVIDENCE_MATCH" in output
    assert "Bearer " not in output
    monkeypatch.setenv("EF02_PROOF_TRACE", "0")
    gate.verify_one(api, api.repo, api.pr)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("unsafe_drift", [
    ["tests/test_minimum_test.py"],
    ["src/ai_commerce/product/identity.py"],
    [".github/workflows/issue-ingress.yml"],
    ["pyproject.toml"],
    [".github/scripts/pr-merge-gate.py", "tests/test_minimum_test.py"],
])
def test_ef02_proof_main_advance_refuses_source_and_consumer_drift(
    gate, unsafe_drift,
):
    api = EF02OriginalProofMainAdvance(gate, drift_paths=unsafe_drift)
    verdict = gate.verify_one(api, api.repo, api.pr)
    assert (verdict.status, verdict.reason) == ("WAIT_REBASE", "BASE_MAIN_CHANGED")
    assert api.ci_hits == 0
    assert api.writes == []


def test_ef02_proof_main_advance_refuses_invalid_bytes_or_divergent_history(gate):
    control = [".github/workflows/ef02-tests.yml"]
    bad_bytes = EF02OriginalProofMainAdvance(
        gate, drift_paths=control, altered_bytes=True)
    assert gate.verify_one(bad_bytes, bad_bytes.repo, bad_bytes.pr).status == "WAIT_REBASE"
    assert bad_bytes.ci_hits == 0
    divergent = EF02OriginalProofMainAdvance(
        gate, drift_paths=control, comparison_ok=False)
    assert gate.verify_one(divergent, divergent.repo, divergent.pr).status == "WAIT_REBASE"
    assert divergent.writes == []


class EF02JunitConsumerProof(EF02OriginalProofGitHub):
    """Focused argv omits consumers, but real hashed Windows JUnit covers them."""

    def __init__(self, gate, *, mutation=None):
        super().__init__(gate)
        import hashlib
        cases = ['<testcase classname="tests.test_minimum_test" name="test_owner"/>']
        if mutation != "missing_consumer":
            ending = '<failure message="bad"/>' if mutation == "failed_consumer" else ""
            cases.append('<testcase classname="tests.test_consumer" name="test_consumer">'
                         + ending + '</testcase>')
        failures = 1 if mutation == "failed_consumer" else 0
        self.junit = (f'<testsuites><testsuite tests="{len(cases)}" failures="{failures}" '
                      f'errors="0">{"".join(cases)}</testsuite></testsuites>').encode()
        digest = hashlib.sha256(self.junit).hexdigest()
        self.evidence["verification"]["evidence_sha256"]["mt01_0_junit"] = (
            "a" * 64 if mutation == "bad_hash" else digest)
        self.mutation = mutation

    def read_artifact(self, artifact_id):
        import io
        import zipfile
        original = super().read_artifact(artifact_id)
        output = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(original)) as old:
            with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as new:
                for name in old.namelist():
                    new.writestr(name, old.read(name))
                if self.mutation != "missing_xml":
                    new.writestr("batch/ef01/mt01.0.junit.xml", self.junit)
        return output.getvalue()


@pytest.mark.parametrize(("mutation", "expected"), [
    (None, "READY_FOR_MERGE"),
    ("bad_hash", "WAIT_CI"),
    ("missing_consumer", "WAIT_CI"),
    ("failed_consumer", "WAIT_CI"),
    ("missing_xml", "WAIT_CI"),
])
def test_ef02_hashed_original_junit_closes_consumer_tests_missing_from_argv(
    gate, monkeypatch, mutation, expected,
):
    monkeypatch.setattr(gate, "reviewed_coverage_for_changed_files",
                        lambda files: (
                            ("src/ai_commerce/product/identity.py",),
                            ("tests/test_minimum_test.py", "tests/test_consumer.py")))
    api = EF02JunitConsumerProof(gate, mutation=mutation)
    verdict = gate.verify_one(api, api.repo, api.pr)
    assert verdict.status == expected
    assert api.ci_hits == (0 if expected == "READY_FOR_MERGE" else 1)
    assert api.writes == []



@pytest.mark.parametrize(("mutation", "expected"), [
    (None, "READY_FOR_MERGE"),
    ("final_hash", "WAIT_CI"),
    ("final_failed", "WAIT_CI"),
    ("missing_final", "WAIT_CI"),
    ("duplicate_final", "WAIT_CI"),
    ("mixed_rounds", "WAIT_CI"),
    ("wrong_action", "WAIT_CI"),
    ("metadata_missing", "WAIT_CI"),
    ("result_mismatch", "WAIT_CI"),
    ("extra_round", "WAIT_CI"),
    ("wrong_mapping", "WAIT_CI"),
])
def test_ef02_verify_fix_reuses_only_candidate_bound_final_junit(
    gate, monkeypatch, mutation, expected,
):
    import hashlib
    import io
    import zipfile
    import json

    monkeypatch.setattr(gate, "reviewed_coverage_for_changed_files",
                        lambda files: (
                            ("src/ai_commerce/product/identity.py",),
                            ("tests/test_minimum_test.py", "tests/test_consumer.py")))
    api = EF02JunitConsumerProof(gate, mutation=(
        "failed_consumer" if mutation == "final_failed" else None))
    api.evidence["tracked_diff_sha256"] = "b" * 64
    owner = b'<testsuite tests="1" failures="0" errors="0"><testcase classname="tests.test_minimum_test" name="owner"/></testsuite>'
    consumer = (b'<testsuite tests="1" failures="0" errors="0"><testcase classname="tests.test_consumer" name="consumer"/></testsuite>'
                if mutation != "final_failed" else
                b'<testsuite tests="1" failures="1" errors="0"><testcase classname="tests.test_consumer" name="consumer"><failure/></testcase></testsuite>')
    hashes = api.evidence["verification"]["evidence_sha256"]
    hashes.update(mt01_0_junit=hashlib.sha256(owner).hexdigest(),
                  mt01_1_junit=hashlib.sha256(consumer).hexdigest())
    original = api.read_artifact

    def read(artifact_id):
        buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(original(artifact_id))) as old:
            report = json.loads(old.read("batch-id/batch_result.json"))
        action = report["actions"][0]
        rounds = [{"attempt_id": api.evidence["attempt_id"],
                   "invocation_id": f"exact-01:invocation-{i:03d}",
                   "evidence_dir": f"invocations/{i:03d}"}
                  for i in range(2)]
        final = rounds[-1]
        final.update(status="BUILD_VERIFIED_FOR_SCOPE", verify_exit_code=0,
                     evidence_sha256=dict(hashes),
                     candidate_file_sha256=api.evidence["candidate_file_sha256"],
                     tracked_diff_sha256=api.evidence["tracked_diff_sha256"],
                     evidence_files={f"mt01_{i}_junit": f"invocations/001/mt01.{i}.junit.xml"
                                     for i in range(2)})
        if mutation == "wrong_mapping":
            final["evidence_files"]["mt01_1_junit"] = "invocations/000/mt01.1.junit.xml"
        if mutation != "metadata_missing":
            action.update(ef01_invocations=rounds, invocation_count=2)
        root = "batch-id/EXACT_SOURCE-exact-01/ef01"
        if mutation == "wrong_action":
            root = "batch-id/OTHER-exact-01/ef01"
        first = root + "/invocations/000"
        last = root + "/invocations/001"
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("batch-id/batch_result.json", json.dumps(report))
            # The flat first-round alias is stale and must not be consulted.
            z.writestr(root + "/mt01.0.junit.xml", b"<failed/>")
            z.writestr(first + "/mt01.0.junit.xml", b"<failed/>")
            z.writestr(first + "/mt01.1.junit.xml", consumer)
            z.writestr(first + "/invocation_result.json", json.dumps(rounds[0]))
            z.writestr(last + "/invocation_result.json",
                       json.dumps({} if mutation == "result_mismatch" else final))
            z.writestr(last + "/mt01.0.junit.xml", b"<bad/>" if mutation == "final_hash" else owner)
            if mutation not in ("missing_final", "mixed_rounds"):
                z.writestr(last + "/mt01.1.junit.xml", consumer)
            if mutation == "duplicate_final":
                with pytest.warns(UserWarning, match="Duplicate name"):
                    z.writestr(last + "/mt01.1.junit.xml", consumer)
            if mutation == "extra_round":
                z.writestr(root + "/invocations/002/invocation_result.json", "{}")
        return buf.getvalue()

    api.read_artifact = read
    verdict = gate.verify_one(api, api.repo, api.pr)
    assert verdict.status == expected
    assert api.ci_hits == (0 if expected == "READY_FOR_MERGE" else 1)
    assert api.writes == []


def test_ef02_exact_proof_brain_merges_without_second_ci(gate):
    api = EF02OriginalProofGitHub(gate)
    decision = gate.verify_one(api, api.repo, api.pr)
    assert decision.status == "READY_FOR_MERGE"
    assert decision.reason == "EF02_EXACT_SOURCE_PROOF_REUSED"
    assert api.ci_hits == 0
    outcome = gate.process(api, api.repo, {
        "pull_request": {
            "number": api.pr, "head": {"sha": api.head},
            "base": {"sha": api.base}, "state": "open",
        },
        "action": "submitted",
        "review": {
            "state": "commented", "user": {"login": "trung-via"},
            "author_association": "OWNER", "commit_id": api.head,
            "body": gate.approval_text(api.pr, api.head, api.base),
        },
    })
    assert outcome[0]["status"] == "MERGED"
    assert api.ci_hits == 0


@pytest.mark.parametrize("failure", ("bytes", "artifact", "coverage"))
def test_ef02_changed_or_incomplete_proof_falls_back_to_ci(gate, monkeypatch, failure):
    api = EF02OriginalProofGitHub(
        gate, altered_bytes=failure == "bytes", bad_artifact=failure == "artifact")
    if failure == "coverage":
        monkeypatch.setattr(gate, "reviewed_coverage_for_changed_files",
                            lambda files: (
                                ("src/ai_commerce/product/identity.py",),
                                ("tests/test_minimum_test.py", "tests/test_consumer.py")))
    decision = gate.verify_one(api, api.repo, api.pr)
    assert decision.status == "WAIT_CI"
    assert api.ci_hits == 1
    assert not api.writes


def test_ef02_original_proof_private_pr_permissions_and_trace_wiring():
    workflow = (ROOT / ".github/workflows/ef02-tests.yml").read_text(encoding="utf-8")
    permissions = workflow.split("permissions:\n", 1)[1].split("concurrency:\n", 1)[0]
    assert "  contents: read" in permissions
    assert "  actions: read" in permissions
    # GitHub's private PR changed-files REST endpoint requires Pull requests: read.
    assert "  pull-requests: read" in permissions
    assert "EF02_PROOF_TRACE: '1'" in workflow
    trusted = (ROOT / ".github/workflows/brain-pass-auto-merge.yml").read_text(encoding="utf-8")
    assert "EF02_PROOF_TRACE: '1'" in trusted


def test_ef02_original_proof_trace_records_real_stage_without_secret(
    gate, monkeypatch, capsys,
):
    monkeypatch.setenv("EF02_PROOF_TRACE", "1")
    api = EF02OriginalProofGitHub(gate)
    verdict = gate.verify_one(api, api.repo, api.pr)
    assert verdict.status == "READY_FOR_MERGE"
    output = capsys.readouterr().out
    assert "EF02_ORIGINAL_PROOF_STAGE=ALL_SOURCE_HASHES_VERIFIED" in output
    assert "EF02_ORIGINAL_PROOF_STAGE=ARTIFACT_ZIP_DOWNLOADED" in output
    assert "EF02_ORIGINAL_PROOF_STAGE=FINAL_EXACT_EVIDENCE_MATCH" in output
    assert "Bearer " not in output


def test_ef02_original_proof_trace_fails_closed_with_sanitized_http_code(
    gate, monkeypatch, capsys,
):
    import urllib.error

    class DeniedArtifactMetadata(EF02OriginalProofGitHub):
        def __call__(self, path, method="GET", body=None):
            if "/actions/runs/401/artifacts?" in path:
                raise urllib.error.HTTPError(
                    "https://api.github.com/secret", 403, "TOKEN_SHOULD_NOT_LEAK",
                    None, None,
                )
            return super().__call__(path, method, body)

    monkeypatch.setenv("EF02_PROOF_TRACE", "1")
    api = DeniedArtifactMetadata(gate)
    verdict = gate.verify_one(api, api.repo, api.pr)
    assert verdict.status == "WAIT_CI"
    output = capsys.readouterr().out
    assert "EF02_ORIGINAL_PROOF_STAGE=GITHUB_HTTP_403" in output
    assert "TOKEN_SHOULD_NOT_LEAK" not in output
    assert "secret" not in output


@pytest.mark.parametrize(
    ("test_path", "expected"),
    [
        ("tests/test_minimum_test.py", True),
        ("src/ai_commerce/opportunity/trends/tests/test_m02.py", True),
        ("src/ai_commerce/opportunity/trends/tests/../test_m02.py", False),
        ("src/ai_commerce/opportunity/trends/tests/test_m02.py/evil", False),
        ("src/.github/anything/tests/test_evil.py", False),
        ("tests/subdir/test_unregistered.py", False),
    ],
)
def test_v21_artifact_test_paths_accept_registered_package_local_files(gate, test_path, expected):
    fake = FakeGitHub(gate, source_test_path=test_path)
    data = fake.read_artifact(1000)
    assert gate.validate_receipt_zip(
        data, expected_head=fake.head, expected_base=fake.base,
        os_name="windows-latest",
        expected_changed_paths=("src/ai_commerce/product/identity.py",),
        required_test_files=(test_path,),
    ) is expected


def test_v21_package_local_junit_module_impostor_rejected(gate):
    nested = "src/ai_commerce/opportunity/trends/tests/test_m02.py"
    fake = FakeGitHub(gate, source_test_path=nested, forged_collected_case=True)
    assert not gate.validate_receipt_zip(
        fake.read_artifact(1000), expected_head=fake.head, expected_base=fake.base,
        os_name="windows-latest",
        expected_changed_paths=("src/ai_commerce/product/identity.py",),
        required_test_files=(nested,),
    )

def _approval_event(g, owner=True):
    """Only a pinned COMMENT review wakes gate; PR Conversation is authority."""
    return {
        "action": "submitted",
        "pull_request": {
            "number": FakeGitHub.pr, "state": "open",
            "head": {"sha": FakeGitHub.head},
            "base": {"sha": FakeGitHub.base},
        },
        "review": {
            "body": g.approval_text(FakeGitHub.pr, FakeGitHub.head, FakeGitHub.base),
            "commit_id": FakeGitHub.head,
            "state": "commented",
            "user": {"login": "trung-via" if owner else "attacker"},
            "author_association": "OWNER" if owner else "NONE",
        },
    }


def _ci_event(g, conclusion="success", head=None):
    return {"workflow_run": {"name": "EF02 source tests",
                             "event": "pull_request", "status": "completed",
                             "conclusion": conclusion,
                             "head_sha": head or FakeGitHub.head}}


def test_merge_gate_canonical_approval_and_owner_authentication(gate):
    text = gate.approval_text(219, "a" * 40, "b" * 40)
    assert gate.parse_approval(text) == {
        "pr": 219, "head": "a" * 40, "base": "b" * 40, "revoke": False}
    assert gate.parse_approval(text + "\nexecute dangerous code") is None
    assert gate.parse_approval("AI_COMMERCE_BRAIN_REVIEW_PASS_V1\npr=219") is None
    assert gate.candidates(FakeGitHub(gate), FakeGitHub.repo, _approval_event(gate, False)) == []
    assert gate.candidates(FakeGitHub(gate), FakeGitHub.repo, _approval_event(gate)) == [(219, FakeGitHub.head)]


class _MainAdvanceGitHub(FakeGitHub):
    """A real GitHub ahead compare, preserving immutable old PR CI proof."""
    live_main = "d" * 40

    def __init__(self, gate, *, drift_path, comparison_ok=True):
        super().__init__(gate, ci="completed")
        self.drift_path = drift_path
        self.comparison_ok = comparison_ok

    def __call__(self, path, method="GET", body=None):
        base = f"/repos/{self.repo}"
        if path == f"{base}/branches/main":
            return {"commit": {"sha": self.live_main}}
        if path == f"{base}/compare/{self.base}...{self.live_main}":
            if not self.comparison_ok:
                return {"status": "diverged", "files": []}
            return {
                "status": "ahead", "ahead_by": 1, "behind_by": 0,
                "total_commits": 1,
                "merge_base_commit": {"sha": self.base},
                "files": [{"filename": self.drift_path, "status": "modified"}],
            }
        return super().__call__(path, method, body)


def _two_independent_owner_groups(gate, monkeypatch, *, shared_tests=False):
    from ai_commerce.engineering.minimum_test import TestGroup
    monkeypatch.setattr(gate, "_reviewed_main_advance", lambda *args: True)

    other_test = "tests/test_minimum_test.py" if shared_tests else "tests/test_creative_owner.py"
    monkeypatch.setattr(gate, "approved_groups", lambda: (
        TestGroup("fixture", ("tests/test_minimum_test.py",), ("fixture.ac",),
                  ("src/ai_commerce/product/identity.py",)),
        TestGroup("other", (other_test,), ("other.ac",),
                  ("src/ai_commerce/creative/independent.py",)),
    ))



def test_main_push_automatically_merges_prior_brain_pass_with_reusable_windows_ci(gate, monkeypatch):
    """A prior PASS is not retested just because an independent PR merged."""
    _two_independent_owner_groups(gate, monkeypatch)
    api = _MainAdvanceGitHub(gate, drift_path="src/ai_commerce/creative/independent.py")
    event = {"ref": "refs/heads/main", "after": api.live_main}
    result = gate.process(api, api.repo, event)
    assert result[0]["status"] == "MERGED"
    assert result[0]["ci_run"] == 200
    assert api.writes == [{"sha": api.head, "merge_method": "merge"}]


def test_main_push_never_bypasses_failed_ci_or_overlapping_main_change(gate, monkeypatch):
    _two_independent_owner_groups(gate, monkeypatch)
    event = {"ref": "refs/heads/main", "after": _MainAdvanceGitHub.live_main}
    failed = _MainAdvanceGitHub(gate, drift_path="src/ai_commerce/creative/independent.py")
    failed.latest_failed = True
    assert gate.process(failed, failed.repo, event)[0]["status"] == "WAIT_FIX"
    assert failed.writes == []
    overlapping = _MainAdvanceGitHub(gate, drift_path="src/ai_commerce/product/identity.py")
    assert gate.process(overlapping, overlapping.repo, event)[0]["status"] == "WAIT_REBASE"
    assert overlapping.writes == []


def test_main_push_ignores_stale_or_unrelated_events(gate):
    api = FakeGitHub(gate, ci="completed")
    for event in (
        {"ref": "refs/heads/dev", "after": api.base},
        {"ref": "refs/heads/main", "after": "f" * 40},
        {"ref": "refs/heads/main", "after": "invalid"},
    ):
        assert gate.candidates(api, api.repo, event) == []
    assert api.writes == []


def test_brain_pass_workflow_wakes_on_main_push_without_new_ci():
    workflow = (ROOT / ".github/workflows/brain-pass-auto-merge.yml").read_text(encoding="utf-8")
    assert "push:\\n    branches: [main]".replace("\\n", "\n") in workflow
    assert "github.event_name == 'push' && github.ref == 'refs/heads/main'" in workflow
    assert "Verify pinned Brain PASS and reusable EF02 or exact-head CI before merge" in workflow

def test_gate_reuses_old_ci_for_proven_noninterfering_base_advance(gate, monkeypatch):
    _two_independent_owner_groups(gate, monkeypatch)
    api = _MainAdvanceGitHub(gate, drift_path="src/ai_commerce/creative/independent.py")
    result = gate.process(api, api.repo, _approval_event(gate))
    assert result[0]["status"] == "MERGED"
    assert result[0]["ci_run"] == 200
    assert api.writes == [{"sha": api.head, "merge_method": "merge"}]


def test_gate_reuses_ci_for_disjoint_registered_main_test_and_remote_owner(gate, monkeypatch):
    """A disjoint source owner can update an existing test/remote file without rerunning PR tests."""
    monkeypatch.setattr(gate, "_reviewed_main_advance", lambda *args: True)
    from ai_commerce.engineering.minimum_test import TestGroup

    monkeypatch.setattr(gate, "approved_groups", lambda: (
        TestGroup("original", ("tests/test_fixture_owner.py",), ("fixture.ac",),
                  ("src/ai_commerce/product/identity.py",)),
        TestGroup("remote", ("tests/test_remote_owner.py",), ("remote.ac",),
                  ("src/ai_commerce/remote/independent.py",)),
        TestGroup("mt01", ("tests/test_minimum_test.py",), ("mt01.ac",),
                  ("src/ai_commerce/engineering/minimum_test.py",)),
    ))
    for drift in ("tests/test_remote_owner.py", "src/ai_commerce/remote/independent.py",
                  "tests/test_pr_merge_gate.py", "tests/test_minimum_test.py"):
        api = _MainAdvanceGitHub(gate, drift_path=drift)
        api.source_test_path = "tests/test_fixture_owner.py"
        result = gate.process(api, api.repo, _approval_event(gate))
        assert result[0]["status"] == "MERGED"
        assert result[0]["ci_run"] == 200
        assert api.writes == [{"sha": api.head, "merge_method": "merge"}]


def test_bao_r06_registered_independent_contract_reuses_exact_ci(gate, monkeypatch):
    monkeypatch.setattr(gate, "_reviewed_main_advance", lambda *args: True)
    from ai_commerce.engineering.minimum_test import TestGroup

    contract = "contracts/Independent.v1.schema.json"
    monkeypatch.setattr(gate, "approved_groups", lambda: (
        TestGroup("original", ("tests/test_minimum_test.py",), ("fixture.ac",),
                  ("src/ai_commerce/product/identity.py",)),
        TestGroup("other", ("tests/test_creative_owner.py",), ("other.ac",),
                  ("src/ai_commerce/creative/independent.py",), contracts=(contract,)),
    ))
    for path in (contract, ".github/workflows/brain-pass-auto-merge.yml"):
        api = _MainAdvanceGitHub(gate, drift_path=path)
        result = gate.process(api, api.repo, _approval_event(gate))[0]
        assert result["status"] == "MERGED"
        assert result["ci_run"] == 200
        assert len(api.writes) == 1

    api = _MainAdvanceGitHub(gate, drift_path="contracts/Unknown.v1.schema.json")
    assert gate.process(api, api.repo, _approval_event(gate))[0]["status"] == "WAIT_REBASE"
    assert api.writes == []


def test_bao_r06_shared_contract_or_shared_consumer_still_requires_fresh_proof(gate, monkeypatch):
    from ai_commerce.engineering.minimum_test import TestGroup

    contract = "contracts/Shared.v1.schema.json"
    monkeypatch.setattr(gate, "approved_groups", lambda: (
        TestGroup("original", ("tests/test_minimum_test.py",), ("fixture.ac",),
                  ("src/ai_commerce/product/identity.py",), contracts=(contract,)),
        TestGroup("other", ("tests/test_creative_owner.py",), ("other.ac",),
                  ("src/ai_commerce/creative/independent.py",), contracts=(contract,)),
    ))
    api = _MainAdvanceGitHub(gate, drift_path=contract)
    assert gate.process(api, api.repo, _approval_event(gate))[0]["status"] == "WAIT_REBASE"
    assert api.writes == []


@pytest.mark.parametrize("complete", (True, False))
def test_bao_r06_forward_distance_is_not_evidence_invalidation(gate, monkeypatch, complete):
    _two_independent_owner_groups(gate, monkeypatch)

    class LongAdvance(_MainAdvanceGitHub):
        def __call__(self, path, method="GET", body=None):
            result = super().__call__(path, method, body)
            if "/compare/" in path:
                result.update(ahead_by=35, total_commits=35 if complete else 34)
            return result

    api = LongAdvance(gate, drift_path="src/ai_commerce/creative/independent.py")
    decision = gate.process(api, api.repo, _approval_event(gate))[0]
    assert decision["status"] == ("MERGED" if complete else "WAIT_REBASE")
    assert len(api.writes) == int(complete)


@pytest.mark.parametrize("delta_ok, drift_ok, receipt_ok, expected", (
    (True, True, True, "MERGED"),
    (False, True, True, "WAIT_REBASE"),
    (True, False, True, "WAIT_REBASE"),
    (True, True, False, "WAIT_EVIDENCE"),
))
def test_bao_r06_refreshed_base_reuses_only_original_proven_head(
        gate, monkeypatch, delta_ok, drift_ok, receipt_ok, expected):
    _two_independent_owner_groups(gate, monkeypatch)

    class RefreshedBase(_MainAdvanceGitHub):
        def __call__(self, path, method="GET", body=None):
            if path == f"/repos/{self.repo}/compare/{self.base}...{self.head}":
                return {"status": "ahead", "ahead_by": 1, "behind_by": 0,
                        "total_commits": 1, "merge_base_commit": {"sha": self.base},
                        "files": [{"filename": "src/ai_commerce/product/identity.py",
                                   "status": "modified" if delta_ok else "added"}]}
            result = super().__call__(path, method, body)
            if path == f"/repos/{self.repo}/pulls/{self.pr}":
                result["base"]["sha"] = self.live_main
            return result

    api = RefreshedBase(gate, drift_path=(
        "src/ai_commerce/creative/independent.py" if drift_ok else
        "src/ai_commerce/product/identity.py"))
    api.receipt_ok = receipt_ok
    result = gate.process(api, api.repo, _approval_event(gate))[0]
    assert result["status"] == expected
    assert len(api.writes) == int(expected == "MERGED")


def test_gate_reuses_ci_after_trusted_main_merge_gate_upgrade(gate, monkeypatch):
    """The gate's own reviewed update must not invalidate unrelated old CI proof."""
    monkeypatch.setattr(gate, "_reviewed_main_advance", lambda *args: True)
    from ai_commerce.engineering.minimum_test import TestGroup

    monkeypatch.setattr(gate, "approved_groups", lambda: (
        TestGroup("original", ("tests/test_fixture_owner.py",), ("fixture.ac",),
                  ("src/ai_commerce/product/identity.py",)),
    ))
    api = _MainAdvanceGitHub(gate, drift_path=".github/scripts/pr-merge-gate.py")
    api.source_test_path = "tests/test_fixture_owner.py"
    result = gate.process(api, api.repo, _approval_event(gate))
    assert result[0]["status"] == "MERGED"
    assert result[0]["ci_run"] == 200
    assert api.writes == [{"sha": api.head, "merge_method": "merge"}]


def test_r06_owner_only_main_drift_cannot_merge(gate, monkeypatch):
    actual = gate._reviewed_main_advance
    _two_independent_owner_groups(gate, monkeypatch)
    monkeypatch.setattr(gate, "_reviewed_main_advance", actual)
    api = _MainAdvanceGitHub(gate, drift_path="src/ai_commerce/creative/independent.py")
    result = gate.process(api, api.repo, _approval_event(gate))[0]
    assert result["status"] == "WAIT_REBASE"
    assert result["reason"] == "R06_EXECUTION_SCOPE_UNPROVEN"
    assert api.writes == []


def test_gate_rejects_shared_registered_test_and_unregistered_main_test(gate, monkeypatch):
    """The old CI cannot be reused for a modified shared test or an unowned test."""
    from ai_commerce.engineering.minimum_test import TestGroup

    monkeypatch.setattr(gate, "approved_groups", lambda: (
        TestGroup("original", ("tests/test_shared_owner.py",), ("fixture.ac",),
                  ("src/ai_commerce/product/identity.py",)),
        TestGroup("other", ("tests/test_shared_owner.py",), ("other.ac",),
                  ("src/ai_commerce/remote/independent.py",)),
    ))
    for drift in ("tests/test_shared_owner.py", "tests/test_unregistered.py",
                  "tests/test_minimum_test.py", "src/ai_commerce/remote/not_registered.py"):
        api = _MainAdvanceGitHub(gate, drift_path=drift)
        result = gate.process(api, api.repo, _approval_event(gate))
        assert result[0]["status"] == "WAIT_REBASE"
        assert result[0]["reason"] == "BASE_MAIN_CHANGED"
        assert api.writes == []


@pytest.mark.parametrize("drift", (
    "tests/test_unregistered.py",
    ".github/workflows/ef02-tests.yml",
    "src/ai_commerce/remote/cdp_doorbell.py",
    "src/ai_commerce/product/identity.py",
    "src/ai_commerce/unregistered/new.py",
    "pyproject.toml",
))
def test_gate_rejects_unproven_or_impactful_base_advance(gate, monkeypatch, drift):
    _two_independent_owner_groups(gate, monkeypatch)
    api = _MainAdvanceGitHub(gate, drift_path=drift)
    result = gate.process(api, api.repo, _approval_event(gate))
    assert result[0]["status"] == "WAIT_REBASE"
    assert result[0]["reason"] == "BASE_MAIN_CHANGED"
    assert api.writes == []


def test_gate_rejects_shared_consumer_tests_and_divergent_main(gate, monkeypatch):
    _two_independent_owner_groups(gate, monkeypatch, shared_tests=True)
    api = _MainAdvanceGitHub(gate, drift_path="src/ai_commerce/creative/independent.py")
    assert gate.process(api, api.repo, _approval_event(gate))[0]["status"] == "WAIT_REBASE"
    api.comparison_ok = False
    assert gate.process(api, api.repo, _approval_event(gate))[0]["status"] == "WAIT_REBASE"
    assert api.writes == []


def test_mt01_fast_contract_preflight_prioritizes_affected_tests_without_replacing_suite():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "ci_contract_preflight", ROOT / ".github/scripts/ef02-pr-ci-tests.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    plan = {
        "selected_tests": [
            "tests/test_bq_01a_brief_causality.py",
            "tests/test_minimum_test.py", "tests/test_ef02.py",
            "tests/test_ef01_repair.py", "tests/test_ef01.py",
        ],
        "changed_paths": ["src/ai_commerce/engineering/runner.py"],
    }
    assert module.contract_preflight_targets(plan) == (
        "tests/test_ef01.py", "tests/test_ef01_repair.py",
        "tests/test_ef02.py", "tests/test_minimum_test.py",
    )
    plan["changed_paths"] = ["src/ai_commerce/bq/critic.py"]
    assert module.contract_preflight_targets(plan) == tuple(plan["selected_tests"][:4])
    plan["selected_tests"] = ["src/ai_commerce/opportunity/trends/tests/test_m02.py"]
    assert module.contract_preflight_targets(plan) == tuple(plan["selected_tests"])
    plan["selected_tests"] = ["tests/../escape.py"]
    with pytest.raises(ValueError, match="MT01_PREFLIGHT_SELECTED_PATH_INVALID"):
        module.contract_preflight_targets(plan)


def test_mt01_windows_ci_does_not_rerun_selected_files_in_preflight():
    """V2's attested run is the sole broad selection; no duplicate pytest pass."""
    workflow = (ROOT / ".github/workflows/ef02-tests.yml").read_text(encoding="utf-8")
    assert "run: python .github/scripts/ef02-pr-ci-tests.py --fast-contract-preflight" not in workflow
    assert workflow.count("name: MT-01 PR CI selective tests (full fallback)") == 1
    assert "run: python .github/scripts/ef02-pr-ci-tests.py" in workflow


def test_retired_pr940_native_job_does_not_generate_skipped_jobs():
    """Historical PR #940 proof remains in Git history, not in every PR run."""
    workflow = (ROOT / ".github/workflows/ef02-tests.yml").read_text(encoding="utf-8")
    assert "  atb-native-proof:" not in workflow
    assert "github.event.pull_request.number == 940" not in workflow
    assert "id-token: write" not in workflow
    assert "AI_COMMERCE_WINDOWS_NATIVE_PROOF" not in workflow
    assert "  tests:\n" in workflow
    assert "MT-01 baseline closure oracle" in workflow
    assert "MT-01 V2.1 upload verification receipt" in workflow
    assert "node --test tests/ef02-watch.test.cjs tests/ef02-reconcile.test.cjs" in workflow


def test_merge_queue_retains_same_approval_until_ci_finishes(gate):
    api = FakeGitHub(gate, ci="in_progress")
    first = gate.process(api, api.repo, _approval_event(gate))
    assert first[0]["status"] == "WAIT_CI"
    assert first[0]["reason"] == "EXACT_HEAD_CI_STILL_RUNNING"
    assert not api.writes

    # No fresh comment, no new Human prompt. The normal workflow_run completion
    # automatically resumes on the exact same approval and original SHA.
    api.ci = "completed"
    second = gate.process(api, api.repo, _ci_event(gate))
    assert second[0]["status"] == "MERGED"
    assert second[0]["ci_run"] == 200
    assert api.writes == [{"sha": FakeGitHub.head, "merge_method": "merge"}]


@pytest.mark.parametrize("kwargs,status,reason", [
    ({"jobs_ok": False, "ci": "completed"}, "WAIT_EVIDENCE",
     "WINDOWS_PYTEST_NODE_PROOF_MISSING"),
    ({"approval": False, "ci": "completed"}, "HOLD", "NO_ACTIVE_BRAIN_PASS"),
    ({"revoked": True, "ci": "completed"}, "HOLD", "NO_ACTIVE_BRAIN_PASS"),
    ({"changed_head": True, "ci": "completed"}, "HOLD",
     "BRAIN_PASS_BOUND_TO_DIFFERENT_REVISION"),
    ({"changed_base": True, "ci": "completed"}, "HOLD",
     "BRAIN_PASS_BOUND_TO_DIFFERENT_REVISION"),
    ({"latest_failed": True, "ci": "completed"}, "WAIT_FIX",
     "EXACT_HEAD_CI_NOT_SUCCESS"),
])
def test_merge_gate_fail_closed_and_never_invent_approval(gate, kwargs, status, reason):
    api = FakeGitHub(gate, **kwargs)
    event = _ci_event(gate)
    # For changed HEAD the prior CI event also has old SHA: event-head check
    # must refuse before even consulting stale approval.
    result = gate.process(api, api.repo, event)
    assert result[0]["status"] == status
    if "changed_head" not in kwargs:
        assert result[0]["reason"] == reason
    assert api.writes == []


def test_failed_ci_waits_for_fix_not_human_merge_resubmission(gate):
    api = FakeGitHub(gate, ci="completed", latest_failed=True)
    assert gate.process(api, api.repo, _ci_event(gate, conclusion="failure"))[0]["status"] == "WAIT_FIX"
    assert api.writes == []
    # Rerun of unchanged exact HEAD -> PASS automatically resumes.
    api.latest_failed = False
    assert gate.process(api, api.repo, _ci_event(gate))[0]["status"] == "MERGED"
    assert len(api.writes) == 1


def test_explicit_revoke_cancels_pending_merge(gate):
    api = FakeGitHub(gate, ci="completed", revoked=True)
    assert gate.process(api, api.repo, _ci_event(gate))[0]["status"] == "HOLD"
    assert not api.writes


def test_merge_gate_is_not_triggered_by_unrelated_workflow(gate):
    api = FakeGitHub(gate, ci="completed")
    assert gate.process(api, api.repo, {"workflow_run": {
        "name": "Unrelated", "event": "pull_request",
        "status": "completed", "conclusion": "success",
        "head_sha": api.head}}) == []
    assert not api.writes


def test_merge_gate_v21_missing_os_artifact_holds(gate):
    api = FakeGitHub(gate, ci="completed", receipt_ok=False)
    verdict = gate.process(api, api.repo, _ci_event(gate))
    assert verdict[0]["status"] == "WAIT_EVIDENCE"
    assert verdict[0]["reason"] == "V21_EXACT_RUN_WINDOWS_ARTIFACT_PROOF_MISSING"
    assert not api.writes


def test_merge_gate_v21_wrong_run_and_missing_artifact_denied(gate):
    correct = [
        {"id": i + 1, "name": f"mt01-v21-{system}-200",
         "expired": False, "size_in_bytes": 1024,
         "workflow_run": {"id": 200, "head_sha": "a" * 40}}
        for i, system in enumerate(("windows-latest",))
    ]
    assert gate.verified_v21_artifacts({"artifacts": correct}, 200, "a" * 40)
    assert not gate.verified_v21_artifacts({"artifacts": []}, 200, "a" * 40)
    bad = [dict(correct[0])]
    bad[0]["workflow_run"] = {"id": 199, "head_sha": "a" * 40}
    assert not gate.verified_v21_artifacts({"artifacts": bad}, 200, "a" * 40)


def test_mt01_junit_class_case_requires_exact_test_module_boundary(gate):
    """Real unittest/pytest classnames must count; prefix-collision forgery must not."""
    import io
    import json
    import hashlib
    import zipfile

    original = FakeGitHub(gate).read_artifact(1000)
    with zipfile.ZipFile(io.BytesIO(original)) as z:
        source = {n: z.read(n) for n in z.namelist()}

    def rewritten(class_name):
        payload = dict(source)
        receipt = json.loads(payload["evidence.json"])
        xml = payload["chunk-0.xml"].replace(
            b'classname="tests.test_minimum_test"',
            ('classname="' + class_name + '"').encode("ascii"))
        assert xml != source["chunk-0.xml"]
        receipt["chunks"][0]["junit_sha256"] = hashlib.sha256(xml).hexdigest()
        receipt["chunks"][0]["observed_cases"] = [class_name + "::test_ok"]
        payload["chunk-0.xml"] = xml
        payload["evidence.json"] = json.dumps(receipt).encode()
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
            for path, content in payload.items():
                z.writestr(path, content)
        return buffer.getvalue()

    kwargs = dict(expected_head="a" * 40, expected_base="b" * 40,
                  os_name="windows-latest",
                  expected_changed_paths=("src/ai_commerce/product/identity.py",),
                  required_test_files=("tests/test_minimum_test.py",))
    assert gate.validate_receipt_zip(
        rewritten("tests.test_minimum_test.TestRealClass"), **kwargs)
    assert not gate.validate_receipt_zip(
        rewritten("tests.test_minimum_test_evil.TestRealClass"), **kwargs)
    assert not gate.validate_receipt_zip(
        rewritten("tests.test_unrelated.TestRealClass"), **kwargs)




@pytest.mark.parametrize("scenario,expected", (
    ("independent", {"tests/test_c.py"}),
    ("same_tree", {"tests/test_a.py", "tests/test_b.py", "tests/test_c.py"}),
    ("shared_transitive", {"tests/test_c.py"}),
    ("unknown", set()),
    ("global", set()),
    ("fixture", set()),
    ("added", set()),
    ("mode", set()),
    ("bad_parent", set()),
    ("truncated", set()),
    ("wrong_tree", set()),
    ("unexecuted", {"tests/test_c.py"}),
))
def test_bao_r06_integrated_tree_delta_owner_closure(gate, monkeypatch, scenario, expected):
    from types import SimpleNamespace
    a, b, c = ("src/ai_commerce/a.py", "src/ai_commerce/b.py",
               "src/ai_commerce/c.py")
    shared = "contracts/shared.json"
    ta, tb, tc = ("tests/test_a.py", "tests/test_b.py", "tests/test_c.py")
    global_path, fixture, unknown = ("pyproject.toml", "tests/conftest.py",
                                     "src/ai_commerce/unowned.py")
    groups = (
        SimpleNamespace(paths=(a,), consumers=(), contracts=(shared,), tests=(ta,)),
        SimpleNamespace(paths=(b,), consumers=(), contracts=(shared,), tests=(tb,)),
        SimpleNamespace(paths=(c,), consumers=(), contracts=(), tests=(tc,)),
    )
    monkeypatch.setattr(gate, "protected_owner_groups", lambda: groups)
    old_src, new_src = "1" * 40, "2" * 40
    old_parents, new_parents = ("3" * 40, "4" * 40), ("5" * 40, "6" * 40)
    old_tree, new_tree = "7" * 40, "8" * 40
    paths = (a, b, c, shared, ta, tb, tc, global_path, fixture, unknown)
    old = {path: ("100644", "9" * 40) for path in paths}
    new = dict(old)
    changed = {"independent": a, "shared_transitive": shared, "unknown": unknown,
               "global": global_path, "fixture": fixture, "unexecuted": a}.get(scenario)
    if changed:
        new[changed] = ("100644", "a" * 40)
    if scenario == "added":
        new["src/ai_commerce/new.py"] = ("100644", "a" * 40)
    if scenario == "mode":
        new[a] = ("100755", "9" * 40)

    def tree_result(tree_sha, files):
        return {"sha": tree_sha, "truncated": False, "tree": [
            {"path": path, "type": "blob", "mode": mode, "sha": blob}
            for path, (mode, blob) in files.items()
        ]}

    def api(path):
        if path.endswith("/git/commits/" + old_src):
            return {"sha": old_src, "tree": {"sha": old_tree},
                    "parents": [{"sha": p} for p in old_parents]}
        if path.endswith("/git/commits/" + new_src):
            parents = old_parents if scenario == "bad_parent" else new_parents
            return {"sha": new_src, "tree": {"sha": new_tree},
                    "parents": [{"sha": p} for p in parents]}
        if path.endswith("/git/trees/" + old_tree + "?recursive=1"):
            return tree_result(old_tree, old)
        if path.endswith("/git/trees/" + new_tree + "?recursive=1"):
            result = tree_result(new_tree, new)
            if scenario == "truncated":
                result["truncated"] = True
            if scenario == "wrong_tree":
                result["sha"] = old_tree
            return result
        raise AssertionError(path)

    executed = frozenset((ta, tc)) if scenario == "unexecuted" else frozenset((ta, tb, tc))
    assert gate.reusable_modules_across_integrated_trees(
        api, "/repos/trung-via/ai-commerce", old_source=old_src,
        old_parents=old_parents, new_source=new_src, new_parents=new_parents,
        executed_modules=executed, required_modules=(ta, tb, tc)) == expected


@pytest.mark.parametrize("mode, expected", (
    ("both_pass", {"tests/test_minimum_test.py", "tests/test_pr_merge_gate.py"}),
    ("all_skipped_second", {"tests/test_minimum_test.py"}),
    ("part_skipped_second", {"tests/test_minimum_test.py"}),
    ("foreign_case", set()),
    ("duplicate_case", set()),
    ("wrong_source", None),
    ("tampered_junit", None),
))
def test_bao_r06_reuse_extracts_only_fully_executed_exact_tree_modules(gate, mode, expected):
    import hashlib
    import io
    import json
    import xml.etree.ElementTree as ET
    import zipfile
    from mt01_v21_proof import verified_reusable_test_files

    api = FakeGitHub(gate)
    with zipfile.ZipFile(io.BytesIO(api.read_artifact(1000))) as z:
        plan = json.loads(z.read("plan.json"))
        receipt = json.loads(z.read("evidence.json"))
    targets = ["tests/test_minimum_test.py", "tests/test_pr_merge_gate.py"]
    plan["selected_tests"] = targets
    receipt["selected_test_files"] = targets
    plan_bytes = json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
    receipt["plan_sha256"] = hashlib.sha256(plan_bytes).hexdigest()
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite")

    def case(module, name, skipped=False):
        result = ET.SubElement(suite, "testcase", classname=module, name=name)
        if skipped:
            ET.SubElement(result, "skipped")

    case("tests.test_minimum_test.TestOwner", "test_ok")
    case("tests.test_pr_merge_gate", "test_ok", mode == "all_skipped_second")
    if mode == "part_skipped_second":
        case("tests.test_pr_merge_gate", "test_optional", True)
    if mode == "foreign_case":
        case("tests.test_pr_merge_gate_evil", "test_unrelated")
    if mode == "duplicate_case":
        case("tests.test_pr_merge_gate", "test_ok")
    xml = ET.tostring(root)
    cases = list(root.iter("testcase"))
    skipped = sum(c.find("skipped") is not None for c in cases)
    passed = len(cases) - skipped
    receipt["chunks"] = [{
        "test_files": targets, "exit_code": 0,
        "junit_sha256": hashlib.sha256(xml).hexdigest(),
        "testcases": len(cases),
        "counts": {"passed": passed, "skipped": skipped, "failed": 0, "errors": 0},
        "observed_cases": sorted(c.get("classname") + "::" + c.get("name")
                                 for c in cases),
    }]
    receipt.update(collected_count=len(cases), executed_count=passed,
                   passed_count=passed, skipped_count=skipped)
    if mode == "tampered_junit":
        xml += b" "
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("plan.json", plan_bytes)
        z.writestr("evidence.json", json.dumps(receipt))
        z.writestr("chunk-0.xml", xml)
    kwargs = dict(expected_head=api.head, expected_base=api.base,
                  os_name="windows-latest",
                  expected_changed_paths=tuple(plan["changed_paths"]),
                  required_test_files=tuple(targets))
    # Preserve existing full-run acceptance; portable proof is stricter.
    assert gate.validate_receipt_zip(buffer.getvalue(), **kwargs) == (mode != "tampered_junit")
    actual = verified_reusable_test_files(
        buffer.getvalue(), expected_source="d" * 40 if mode == "wrong_source" else "c" * 40,
        **kwargs)
    assert actual == (None if expected is None else frozenset(expected))


def test_merge_gate_v21_rejects_uploaded_forged_receipt_bytes(gate):
    api = FakeGitHub(gate, ci="completed", tampered_artifact=True)
    verdict = gate.process(api, api.repo, _ci_event(gate))
    assert verdict[0]["status"] == "WAIT_EVIDENCE"
    assert verdict[0]["reason"] == "V21_CONTENT_PROOF_INVALID"
    assert not api.writes


def test_merge_gate_v21_rejects_corrupt_zip_payload(gate):
    api = FakeGitHub(gate, ci="completed")
    api.read_artifact = lambda artifact_id: b"corrupt"
    verdict = gate.process(api, api.repo, _ci_event(gate))
    assert verdict[0]["status"] == "WAIT_EVIDENCE"
    assert verdict[0]["reason"] == "V21_CONTENT_PROOF_INVALID"
    assert not api.writes


def test_v21_gate_rejects_self_consistent_fake_junit_omitting_selected_file(gate):
    api = FakeGitHub(gate, ci="completed", forged_collected_case=True)
    verdict = gate.process(api, api.repo, _ci_event(gate))
    assert verdict[0]["status"] == "WAIT_EVIDENCE"
    assert verdict[0]["reason"] == "V21_CONTENT_PROOF_INVALID"
    assert not api.writes


def test_v21_gate_rejects_candidate_plan_that_hides_real_github_diff(gate):
    api = FakeGitHub(gate, ci="completed",
                     extra_changed_path=".github/scripts/pr-merge-gate.py")
    verdict = gate.process(api, api.repo, _ci_event(gate))
    assert verdict[0]["status"] == "WAIT_EVIDENCE"
    assert verdict[0]["reason"] == "V21_CONTENT_PROOF_INVALID"
    assert not api.writes


def test_v21_independent_control_closure_rejects_unknown_github_controls(gate):
    assert gate.reviewed_coverage_for_changed_files([
        {"filename": ".github/workflows/unreviewed.yml", "status": "added"}
    ]) is None
    paths, required = gate.reviewed_coverage_for_changed_files([
        {"filename": ".github/scripts/mt01_v21_proof.py", "status": "modified"},
        {"filename": "tests/test_pr_merge_gate.py", "status": "modified"},
    ])
    assert "tests/test_mt01_v21.py" in required
    assert "tests/test_pr_merge_gate.py" in required
    assert len(paths) == 2



def test_v21_gate_allows_known_node_controls_but_blocks_unknown_control(gate):
    known = [
        {"filename": ".github/scripts/ef02-watch.cjs", "status": "modified"},
        {"filename": "tests/ef02-watch.test.cjs", "status": "modified"},
    ]
    reviewed = gate.reviewed_coverage_for_changed_files(known)
    assert reviewed is not None
    assert reviewed[0] == tuple(sorted(e["filename"] for e in known))
    assert reviewed[1] == ()
    assert gate.reviewed_coverage_for_changed_files([
        {"filename": ".github/scripts/unregistered.cjs", "status": "modified"},
    ]) is None



def test_generic_trusted_main_component_ownership_prevents_partial_receipt(gate, monkeypatch):
    from ai_commerce.engineering.minimum_test import approved_groups as real_groups
    monkeypatch.setattr(gate, "approved_groups", real_groups)
    changed = [{"filename": "src/ai_commerce/product/identity.py", "status": "modified"}]
    result = gate.reviewed_coverage_for_changed_files(changed)
    assert result is not None
    assert {"tests/test_a12_identity.py", "tests/test_a12_claims.py"} <= set(result[1])
    unknown = [{"filename": "src/ai_commerce/product/new_unreviewed_agent.py", "status": "added"}]
    assert gate.reviewed_coverage_for_changed_files(unknown) is None
    assert "tests/test_ef02.py" in gate.reviewed_coverage_for_changed_files([
        {"filename": "src/ai_commerce/remote/worker.py", "status": "modified"}
    ])[1]



def test_merge_gate_trusted_registry_loads_without_importing_app_package(gate):
    # Default merge workflow installs only setup-python, not project deps.
    # Load the explicitly reviewed main file, not ai_commerce.__init__.
    import importlib.util
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / ".github/scripts/pr-merge-gate.py").read_text()
    assert 'spec_from_file_location("_mt01_main_trusted_registry"' in src
    assert "from ai_commerce.engineering.minimum_test import approved_groups" not in src



def test_brain_pass_protocol_rejects_old_human_approval_and_freeform_pass(gate):
    assert gate.parse_approval(
        "AI_COMMERCE_HUMAN_MERGE_APPROVAL_V1\npr=219\nhead_sha=" +
        "a" * 40 + "\nbase_sha=" + "b" * 40
    ) is None
    assert gate.parse_approval("Brain review PASS") is None
    assert gate.parse_approval(gate.approval_text(219, "a" * 40, "b" * 40)
                               + "\nmerge_now=true") is None


def test_brain_pass_gate_workflow_replaces_old_queue():
    new = ROOT / ".github" / "workflows" / "brain-pass-auto-merge.yml"
    old = ROOT / ".github" / "workflows" / "human-merge-queue.yml"
    assert new.is_file()
    assert not old.exists()
    text = new.read_text(encoding="utf-8")
    assert "AI Commerce Brain PASS auto-merge" in text
    assert "  issue_comment:" not in text
    assert "  pull_request_review:" in text
    assert "    types: [submitted]" in text
    assert "github.event.review.state == 'commented'" in text
    assert "github.event.review.user.login == github.repository_owner" in text
    assert "workflow_run:" in text
    assert "ref: main" in text
    # The merge endpoint requires repository Contents(write), not only PR(write).
    assert "  contents: write" in text.splitlines()
    assert "  actions: read" in text.splitlines()
    assert "  issues: read" in text.splitlines()
    assert "  pull-requests: write" in text.splitlines()
    assert "  contents: read" not in text.splitlines()
    assert "persist-credentials: false" in text
    assert "python .github/scripts/pr-merge-gate.py" in text


def test_brain_pass_uses_one_native_queued_merge_lane():
    """Only merge jobs serialize; native multi-pending preserves sibling wakes."""
    workflow = (ROOT / ".github" / "workflows" /
                "brain-pass-auto-merge.yml").read_text(encoding="utf-8")
    groups = [line.strip() for line in workflow.splitlines()
              if line.strip().startswith("group: ai-commerce-brain-pass-merge-")]
    assert groups == ["group: ai-commerce-brain-pass-merge-${{ github.repository }}"]
    assert ("    concurrency:\n"
            "      group: ai-commerce-brain-pass-merge-${{ github.repository }}\n"
            "      queue: max\n"
            "      cancel-in-progress: false\n") in workflow
    assert "AI_COMMERCE_MERGE_SERIAL_LANE: 'v1'" in workflow
    assert "  pull_request_review:" in workflow
    assert "  workflow_run:" in workflow
    assert "ref: main" in workflow
    assert "python .github/scripts/pr-merge-gate.py" in workflow


@pytest.mark.parametrize("move_base", [False, True])
def test_gate_does_not_merge_if_main_moves_during_proof(gate, move_base):
    class RacingMain(FakeGitHub):
        def __init__(self, g):
            super().__init__(g, ci="completed")
            self.main_reads = 0

        def __call__(self, path, method="GET", body=None):
            if path == f"/repos/{self.repo}/branches/main":
                self.main_reads += 1
                return {"commit": {"sha": self.base if self.main_reads == 1 else "f" * 40}}
            value = super().__call__(path, method, body)
            if (move_base and self.main_reads and
                    path == f"/repos/{self.repo}/pulls/{self.pr}"):
                value["base"]["sha"] = "f" * 40
            return value

    api = RacingMain(gate)
    decision = gate.process(api, api.repo, _approval_event(gate))[0]
    assert decision["status"] == "WAIT_RECHECK"
    assert decision["reason"] == "PR_CHANGED_DURING_MERGE"
    assert api.writes == []


def test_legacy_merge_workflow_cannot_write_through_current_gate(gate, monkeypatch, tmp_path):
    import json

    api = FakeGitHub(gate, ci="completed")
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(_approval_event(gate)), encoding="utf-8")
    output_path = tmp_path / "output.txt"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("AI_COMMERCE_MERGE_SERIAL_LANE", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", api.repo)
    monkeypatch.setenv("GH_TOKEN", "fixture")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_path))
    monkeypatch.setattr(gate, "GitHubAPI", lambda *_: api)
    assert gate.main() == 0
    assert api.writes == []
    assert "wake_outcome=DECISION" in output_path.read_text()
    monkeypatch.setenv("AI_COMMERCE_MERGE_SERIAL_LANE", "v1")
    assert gate.main() == 0
    assert api.writes == [{"sha": api.head, "merge_method": "merge"}]


def test_brain_pass_exact_identity_and_revision(gate):
    g = FakeGitHub(gate, ci="completed")
    event = _approval_event(gate)
    assert gate.process(g, g.repo, event)[0]["status"] == "MERGED"
    assert len(g.writes) == 1
    bad = FakeGitHub(gate, ci="completed")
    event["review"]["user"]["login"] = "spoofed-reviewer"
    assert gate.candidates(bad, bad.repo, event) == []
    assert bad.writes == []




@pytest.mark.parametrize("tamper", (
    "issue_comment", "non_pr_comment", "missing_comment_body",
    "extra_comment_line", "reviewer_spoof", "wrong_commit", "wrong_head",
    "wrong_base", "stale_pr", "wrong_pr", "revoked", "review_approved",
    "edited_review", "missing_review_commit", "wrong_review_state",
))
def test_brain_wake_requires_exact_owner_comment_review(gate, tamper):
    from copy import deepcopy
    event = deepcopy(_approval_event(gate))
    if tamper == "issue_comment":
        event = {
            "action": "created", "issue": {"number": 219, "pull_request": {}},
            "comment": {"body": gate.approval_text(219, "a"*40, "b"*40),
                        "user": {"login": "trung-via"}, "author_association": "OWNER"}
        }
    elif tamper == "non_pr_comment":
        event = {"action": "created", "issue": {"number": 281},
                 "comment": {"body": "EF02_EXECUTION_SUMMARY_V1"}}
    elif tamper == "missing_comment_body":
        event["review"]["body"] = ""
    elif tamper == "extra_comment_line":
        event["review"]["body"] += "\\nnot-canonical"
    elif tamper == "reviewer_spoof":
        event["review"]["user"]["login"] = "attacker"
    elif tamper == "wrong_commit":
        event["review"]["commit_id"] = "d"*40
    elif tamper == "wrong_head":
        event["pull_request"]["head"]["sha"] = "d"*40
    elif tamper == "wrong_base":
        event["pull_request"]["base"]["sha"] = "d"*40
    elif tamper == "stale_pr":
        event["pull_request"]["state"] = "closed"
    elif tamper == "wrong_pr":
        event["pull_request"]["number"] = 220
    elif tamper == "revoked":
        event["review"]["body"] = gate.approval_text(219, "a"*40, "b"*40, revoke=True)
    elif tamper == "review_approved":
        event["review"]["state"] = "approved"
    elif tamper == "edited_review":
        event["action"] = "edited"
    elif tamper == "missing_review_commit":
        event["review"].pop("commit_id")
    elif tamper == "wrong_review_state":
        event["review"]["state"] = "dismissed"
    fake = FakeGitHub(gate, ci="completed")
    assert gate.candidates(fake, fake.repo, event) == []
    assert gate.process(fake, fake.repo, event) == []
    assert not fake.writes


def test_review_wake_without_prior_conversation_pass_cannot_merge(gate):
    fake = FakeGitHub(gate, ci="completed", approval=False)
    outcome = gate.process(fake, fake.repo, _approval_event(gate))
    assert outcome[0]["status"] == "HOLD"
    assert outcome[0]["reason"] == "NO_ACTIVE_BRAIN_PASS"
    assert not fake.writes

# New-component admission: protected main may inspect a pinned candidate's
# strictly additive declaration as DATA, but cannot execute candidate Python.
def _onboarding_fixture():
    import pathlib
    main = (ROOT / "src/ai_commerce/engineering/minimum_test.py").read_text(encoding="utf-8")
    insert = '''        TestGroup("a99", ("tests/test_a99_operations.py",),
                  ("A99.offline-operations",),
                  sources("operations", "new_component_fixture"),
                  consumers=("src/ai_commerce/operations/runner.py",),
                  contracts=("docs/engineering/A99_SYNTHETIC.md",)),
'''
    anchor = '        TestGroup("a05",'
    assert main.count(anchor) == 1
    candidate = main.replace(anchor, insert + anchor, 1)
    files = [
        {"filename": "src/ai_commerce/engineering/minimum_test.py", "status": "modified"},
        {"filename": "src/ai_commerce/operations/new_component_fixture.py", "status": "added"},
        {"filename": "tests/test_a99_operations.py", "status": "added"},
        {"filename": "docs/engineering/A99_SYNTHETIC.md", "status": "added"},
    ]
    return main, candidate, files


def test_new_component_generic_additive_owner_accepted_without_executing_candidate(gate, monkeypatch):
    from ai_commerce.engineering.minimum_test import approved_groups as trusted_groups
    main, candidate, changed = _onboarding_fixture()
    admitted = gate.review_new_component_registry(main, candidate, changed, trusted_groups())
    assert len(admitted) == 1
    assert admitted[0]["name"] == "a99"
    assert admitted[0]["paths"] == ("src/ai_commerce/operations/new_component_fixture.py",)
    monkeypatch.setattr(gate, "approved_groups", trusted_groups)
    assert gate.reviewed_coverage_for_changed_files(changed) is None  # main-only remains closed
    reviewed = gate.reviewed_coverage_for_changed_files(changed, onboarded_groups=admitted)
    assert reviewed is not None
    assert "tests/test_a99_operations.py" in reviewed[1]
    assert "tests/test_minimum_test.py" in reviewed[1]
    # Unowned second source cannot hide behind a legitimate owner declaration.
    assert gate.reviewed_coverage_for_changed_files(
        changed + [{"filename": "src/ai_commerce/operations/malicious.py", "status": "added"}],
        onboarded_groups=admitted) is None


def test_new_component_admission_rejects_changes_to_existing_owner_or_code(gate):
    from ai_commerce.engineering.minimum_test import approved_groups
    main, candidate, files = _onboarding_fixture()
    invalid = candidate.replace('TestGroup("a04"', 'TestGroup("a04-rewritten"', 1)
    with pytest.raises(ValueError, match="EXISTING_TRUSTED_REGISTRY_MUTATED|EXISTING_OWNER_ORDER_CHANGED"):
        gate.review_new_component_registry(main, invalid, files, approved_groups())
    injected = candidate.replace("return (", "import os\n    os.system('do-not-run')\n    return (", 1)
    with pytest.raises((ValueError, SyntaxError)):
        gate.review_new_component_registry(main, injected, files, approved_groups())


@pytest.mark.parametrize("broken", [
    "not_added_test",
    "not_added_source",
    "steal_base_test",
    "stolen_source",
    "malicious_group_expr",
    "no_registry_change",
])
def test_new_component_admission_fails_closed_negative_cases(gate, broken):
    from ai_commerce.engineering.minimum_test import approved_groups
    main, candidate, files = _onboarding_fixture()
    if broken == "not_added_test":
        files[2]["status"] = "modified"
    elif broken == "not_added_source":
        files[1]["status"] = "modified"
    elif broken == "steal_base_test":
        candidate = candidate.replace('"tests/test_a99_operations.py"',
                                      '"tests/test_a04_media_operations.py"', 1)
        files[2]["filename"] = "tests/test_a04_media_operations.py"
    elif broken == "stolen_source":
        candidate = candidate.replace('sources("operations", "new_component_fixture")',
                                      'sources("operations", "runner")', 1)
        files[1]["filename"] = "src/ai_commerce/operations/runner.py"
    elif broken == "malicious_group_expr":
        candidate = candidate.replace('sources("operations", "new_component_fixture")',
                                      '__import__("os").system("forbidden")', 1)
    else:
        files[0]["status"] = "removed"
    with pytest.raises(ValueError):
        gate.review_new_component_registry(main, candidate, files, approved_groups())


def test_candidate_registry_blob_identity_and_sha_must_match(gate):
    import base64
    import hashlib
    main, candidate, files = _onboarding_fixture()
    raw = candidate.encode()
    good_sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
    base = "/repos/trung-via/ai-commerce"
    suffix = base + "/contents/src/ai_commerce/engineering/minimum_test.py?ref=" + "a" * 40
    def api(path):
        assert path == suffix
        return {"type": "file", "encoding": "base64",
                "content": base64.b64encode(raw).decode(), "sha": good_sha}
    assert gate._read_candidate_registry(api, base, "a" * 40) == candidate
    def invalid(path):
        return {**api(path), "sha": "0" * 40}
    with pytest.raises(ValueError, match="BLOB_INTEGRITY"):
        gate._read_candidate_registry(invalid, base, "a" * 40)


def test_candidate_new_component_not_admitted_without_brain_review_or_all_required_junit(gate, monkeypatch):
    import base64
    import hashlib
    from ai_commerce.engineering.minimum_test import approved_groups
    main, candidate, changed = _onboarding_fixture()
    monkeypatch.setattr(gate, "approved_groups", approved_groups)
    raw = candidate.encode()
    sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
    class NewComponentAPI(FakeGitHub):
        def __call__(self, path, method="GET", body=None):
            if path == (f"/repos/{self.repo}/contents/"
                        f"src/ai_commerce/engineering/minimum_test.py?ref={self.head}"):
                return {"type": "file", "encoding": "base64",
                        "content": base64.b64encode(raw).decode(), "sha": sha}
            if path == f"/repos/{self.repo}/pulls/{self.pr}/files?per_page=100":
                return changed
            return super().__call__(path, method, body)
    api = NewComponentAPI(gate, ci="completed")
    # The main owner never imports candidate; onboarding is demonstrably
    # admitted, but existing self-consistent receipt omits required A99 cases.
    assert gate.onboarded_groups_for_pr(api, f"/repos/{api.repo}", api.head, changed)
    verdict = gate.process(api, api.repo, _ci_event(gate))
    assert verdict[0]["status"] == "WAIT_EVIDENCE"
    assert verdict[0]["reason"] == "V21_CONTENT_PROOF_INVALID"
    assert not api.writes
    no_brain = NewComponentAPI(gate, ci="completed", approval=False)
    assert gate.process(no_brain, no_brain.repo, _ci_event(gate))[0]["reason"] == "NO_ACTIVE_BRAIN_PASS"
    assert not no_brain.writes



def test_new_component_onboarding_end_to_end_complete_windows_junit_can_merge(gate, monkeypatch):
    """Synthetic only: assert base-trusted gate admits new code after ALL proofs.

    This exercises the full decision path, not just a helper-level happy path.
    Real GitHub artifacts and owner-backed comments remain separately required.
    """
    import base64
    import hashlib
    import io
    import json
    import zipfile
    from ai_commerce.engineering.minimum_test import approved_groups

    base_source, candidate, changed = _onboarding_fixture()
    monkeypatch.setattr(gate, "approved_groups", approved_groups)
    entries = gate.review_new_component_registry(
        base_source, candidate, changed, approved_groups())
    checked = gate.reviewed_coverage_for_changed_files(changed, onboarded_groups=entries)
    assert checked is not None
    changed_paths, required = checked
    assert "tests/test_a99_operations.py" in required
    assert "tests/test_minimum_test.py" in required
    raw = candidate.encode()
    sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()

    class CompleteNewComponentAPI(FakeGitHub):
        def __call__(self, path, method="GET", body=None):
            if path == (f"/repos/{self.repo}/contents/"
                        f"src/ai_commerce/engineering/minimum_test.py?ref={self.head}"):
                return {"type": "file", "encoding": "base64",
                        "content": base64.b64encode(raw).decode(), "sha": sha}
            if path == f"/repos/{self.repo}/pulls/{self.pr}/files?per_page=100":
                return changed
            return super().__call__(path, method, body)

        def read_artifact(self, artifact_id):
            os_name = {1000: "windows-latest"}[artifact_id]
            plan = {
                "version": 2, "base_sha": self.base,
                "candidate_sha": "c" * 40, "mode": "TARGETED",
                "changed_paths": list(changed_paths), "selected_tests": list(required),
            }
            plan_bytes = json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
            cases = [(path.removesuffix(".py").replace("/", ".") + "::test_new_component",
                      path.removesuffix(".py").replace("/", "."))
                     for path in required]
            xml = ("<testsuites><testsuite>" + "".join(
                f'<testcase classname="{cls}" name="test_new_component"/>'
                for _, cls in cases) + "</testsuite></testsuites>").encode()
            receipt = {
                "schema": "MT01_VERIFICATION_EVIDENCE_V2",
                "source_sha": "c" * 40, "base_sha": self.base,
                "pr_head_sha": self.head,
                "platform": "Windows",
                "selection_mode": "TARGETED", "selected_test_files": list(required),
                "plan_sha256": hashlib.sha256(plan_bytes).hexdigest(),
                "selector_sha256": "a" * 64, "registry_sha256": "b" * 64,
                "chunks": [{
                    "test_files": list(required), "exit_code": 0,
                    "junit_sha256": hashlib.sha256(xml).hexdigest(),
                    "testcases": len(cases),
                    "counts": {"passed": len(cases), "skipped": 0,
                               "failed": 0, "errors": 0},
                    "observed_cases": [name for name, _ in cases],
                }],
                "collected_count": len(cases), "executed_count": len(cases),
                "passed_count": len(cases), "skipped_count": 0,
                "failed_count": 0, "error_count": 0,
            }
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as output:
                output.writestr("plan.json", json.dumps(plan))
                output.writestr("evidence.json", json.dumps(receipt))
                output.writestr("chunk-0.xml", xml)
            return data.getvalue()

    api = CompleteNewComponentAPI(gate, ci="completed")
    verdict = gate.process(api, api.repo, _ci_event(gate))
    assert verdict[0]["status"] == "MERGED"
    assert len(api.writes) == 1



def test_artifact_download_uses_signed_storage_redirect_without_token_leak(gate, monkeypatch):
    import io
    import urllib.error
    import urllib.request

    signer = gate.GitHubAPI("trung-via/ai-commerce", "secret-token")
    download = "https://pipelines.actions.githubusercontent.com/download/signed?sig=abc"
    api_requests, signed_requests = [], []

    class ControlledOpener:
        def open(self, req, timeout):
            api_requests.append(req)
            raise urllib.error.HTTPError(req.full_url, 302, "Found",
                                         {"Location": download}, io.BytesIO(b""))

    class ZIPResponse:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self, length):
            return b"PK-valid-offline-fixture"

    def open_signed(req, timeout):
        signed_requests.append(req)
        return ZIPResponse()

    monkeypatch.setattr(gate.urllib.request, "build_opener", lambda *args: ControlledOpener())
    monkeypatch.setattr(gate.urllib.request, "urlopen", open_signed)
    assert signer.read_artifact(99) == b"PK-valid-offline-fixture"
    assert api_requests[0].headers["Authorization"] == "Bearer secret-token"
    assert len(signed_requests) == 1
    assert signed_requests[0].full_url == download
    assert not any(k.lower() == "authorization" for k in signed_requests[0].headers)


@pytest.mark.parametrize("redirect", [
    "http://pipelines.actions.githubusercontent.com/artifact",
    "https://evil.example.com/artifact",
    "https://pipelines.actions.githubusercontent.com.evil.example.com/x",
    "https://user:pass@pipelines.actions.githubusercontent.com/x",
    "https://pipelines.actions.githubusercontent.com/x#fragment",
])
def test_artifact_redirect_rejects_untrusted_location(gate, monkeypatch, redirect):
    import io
    import urllib.error
    client = gate.GitHubAPI("trung-via/ai-commerce", "token")

    class Opener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(request.full_url, 302, "Found",
                                         {"Location": redirect}, io.BytesIO(b""))
    monkeypatch.setattr(gate.urllib.request, "build_opener", lambda *args: Opener())
    monkeypatch.setattr(
        gate.urllib.request, "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("NOT_ALLOWED")))
    with pytest.raises(ValueError, match="ARTIFACT_REDIRECT_HOST_INVALID"):
        client.read_artifact(1)


def test_hostops_v3_queue_workflow_is_explicitly_trusted_gate_coverage(gate):
    """New workflow changes need exact signed queue and merge-gate tests."""
    path = ".github/workflows/hostops-v3.yml"
    reviewed = gate.reviewed_coverage_for_changed_files([
        {"filename": path, "status": "added"},
    ])
    assert reviewed is not None
    changed, required = reviewed
    assert changed == (path,)
    assert set(required) == {
        "tests/test_hostops_v3_integration.py", "tests/test_pr_merge_gate.py",
    }
    assert gate.reviewed_coverage_for_changed_files([
        {"filename": ".github/workflows/unreviewed-hostops.yml", "status": "added"},
    ]) is None


def _existing_owner_addition_fixture():
    """Two real shared-owner files; no candidate module is executed."""
    from ai_commerce.engineering.minimum_test import approved_groups
    main = (ROOT / "src/ai_commerce/engineering/minimum_test.py").read_text(encoding="utf-8")
    old_ef01 = 'eng + "model_defaults.py"),'
    new_ef01 = 'eng + "model_defaults.py", eng + "gate_fixture.py"),'
    old_repair = '(eng + "runner.py",), (rem + "worker.py", rem + "scheduler.py")),'
    new_repair = '(eng + "runner.py", eng + "gate_fixture.py"), (rem + "worker.py", rem + "scheduler.py")),'
    # Derive the MT-01 source tuple from the actual reviewed owner block,
    # instead of freezing an old literal. The protected gate still evaluates
    # whether the requested addition preserves every existing owner/consumer.
    candidate = main
    for old, new in ((old_ef01, new_ef01), (old_repair, new_repair)):
        assert candidate.count(old) == 1
        candidate = candidate.replace(old, new, 1)
    owner_start = candidate.index('TestGroup("mt01",')
    owner_end = candidate.index('TestGroup("ef01p",', owner_start)
    source_start = candidate.index('(eng + "minimum_test.py", eng + "verification.py"', owner_start, owner_end)
    consumer_start = candidate.index('(eng + "runner.py", rem + "worker.py"', source_start, owner_end)
    old_owner = candidate[source_start:consumer_start]
    assert old_owner.rstrip().endswith("),")
    assert 'eng + "gate_mt01_probe.py"' not in old_owner
    insertion = old_owner.rfind("),")
    new_owner = old_owner[:insertion] + ', eng + "gate_mt01_probe.py"' + old_owner[insertion:]
    candidate = candidate[:source_start] + new_owner + candidate[consumer_start:]
    files = [
        {"filename": "src/ai_commerce/engineering/minimum_test.py", "status": "modified"},
        {"filename": "src/ai_commerce/engineering/gate_fixture.py", "status": "added"},
        {"filename": "src/ai_commerce/engineering/gate_mt01_probe.py", "status": "added"},
        {"filename": "tests/test_pr_merge_gate.py", "status": "modified"},
    ]
    return main, candidate, files, approved_groups()


def test_existing_owner_additive_source_is_admitted_without_candidate_import(gate):
    main, candidate, files, groups = _existing_owner_addition_fixture()
    entries = gate.review_existing_owner_source_additions(main, candidate, files, groups)
    assert {e["name"] for e in entries} == {"ef01", "repair", "mt01"}
    assert gate.reviewed_coverage_for_changed_files(files) is None
    paths, required = gate.reviewed_coverage_for_changed_files(files, onboarded_groups=entries)
    assert set(paths) == {e["filename"] for e in files}
    # One new source owned by two groups must retain BOTH independent tests.
    assert {"tests/test_ef01.py", "tests/test_ef01_repair.py",
            "tests/test_minimum_test.py", "tests/test_pr_merge_gate.py"} <= set(required)
    assert "tests/test_hostops_v3.py" not in required


def test_existing_owner_addition_allows_modified_trusted_owner_test(gate):
    """An already-registered MT-01 test can evolve with a new owned source."""
    main, candidate, files, groups = _existing_owner_addition_fixture()
    files.append({"filename": "tests/test_minimum_test.py", "status": "modified"})
    admitted = gate.review_existing_owner_source_additions(main, candidate, files, groups)
    assert gate.reviewed_coverage_for_changed_files(files) is None
    paths, required = gate.reviewed_coverage_for_changed_files(
        files, onboarded_groups=admitted)
    assert "tests/test_minimum_test.py" in paths
    assert {"tests/test_minimum_test.py", "tests/test_ef01.py",
            "tests/test_ef01_repair.py"} <= set(required)


def test_unregistered_new_test_must_still_be_added(gate):
    """A fake modified test is not admitted as a new component test."""
    main, candidate, files, groups = _existing_owner_addition_fixture()
    admitted = gate.review_existing_owner_source_additions(main, candidate, files, groups)
    files.append({"filename": "tests/test_unregistered_new.py", "status": "modified"})
    injected = (*admitted, {"name": "unregistered", "paths": (),
                           "tests": ("tests/test_unregistered_new.py",),
                           "contracts": ()})
    assert gate.reviewed_coverage_for_changed_files(
        files, onboarded_groups=injected) is None


@pytest.mark.parametrize("corruption", [
    "removed_source", "modified_source", "replaced_old_owner_test",
    "modified_old_ac", "renamed_old_owner", "new_keyword",
    "unsafe_source_expr", "unknown_source", "unrelated_approved_groups_logic",
])
def test_existing_owner_extension_rejects_nonadditive_or_unreviewed(gate, corruption):
    main, candidate, files, groups = _existing_owner_addition_fixture()
    if corruption == "removed_source":
        files[1]["status"] = "removed"
    elif corruption == "modified_source":
        files[1]["status"] = "modified"
    elif corruption == "replaced_old_owner_test":
        candidate = candidate.replace('TestGroup("repair", ("tests/test_ef01_repair.py",)',
                                      'TestGroup("repair", ("tests/test_ef01.py",)', 1)
    elif corruption == "modified_old_ac":
        candidate = candidate.replace('("EF01.repair",)', '("EF01.repair_modified",)', 1)
    elif corruption == "renamed_old_owner":
        candidate = candidate.replace('TestGroup("repair"', 'TestGroup("repair2"', 1)
    elif corruption == "new_keyword":
        candidate = candidate.replace('eng + "gate_fixture.py"', 'eng + "gate_fixture.py", contracts=("secrets/test.key",)', 1)
    elif corruption == "unsafe_source_expr":
        candidate = candidate.replace('eng + "gate_fixture.py"', '__import__("os").system("unsafe")', 1)
    elif corruption == "unknown_source":
        candidate = candidate.replace('eng + "gate_fixture.py"', 'eng + "unregistered_extra.py"', 1)
    else:
        candidate = candidate.replace('    return (\n', '    print("candidate may not alter registry")\n    return (\n', 1)
    with pytest.raises((ValueError, SyntaxError)):
        gate.review_existing_owner_source_additions(main, candidate, files, groups)


def test_existing_owner_extension_does_not_approve_unrelated_unknown_changes(gate):
    main, candidate, files, groups = _existing_owner_addition_fixture()
    entries = gate.review_existing_owner_source_additions(main, candidate, files, groups)
    extra = {"filename": "src/ai_commerce/engineering/unknown.py", "status": "added"}
    assert gate.reviewed_coverage_for_changed_files(
        files + [extra], onboarded_groups=entries) is None
    assert gate.reviewed_coverage_for_changed_files(
        files + [{"filename": ".github/workflows/bypass.yml", "status": "added"}],
        onboarded_groups=entries) is None


def test_hostops_v4_install_plan_paths_have_independent_trusted_gate(gate):
    """One exact PLAN script/config is reviewed; arbitrary installers stay blocked."""
    reviewed = gate.reviewed_coverage_for_changed_files([
        {"filename": "scripts/HostOps-V4-InstallPlan.ps1", "status": "added"},
        {"filename": "config/hostops-v3/config-v4.example.json", "status": "added"},
    ])
    assert reviewed is not None
    changed, needed = reviewed
    assert set(changed) == {
        "scripts/HostOps-V4-InstallPlan.ps1",
        "config/hostops-v3/config-v4.example.json",
    }
    assert set(needed) == {
        "tests/test_hostops_v3_integration.py", "tests/test_minimum_test.py",
    }
    assert gate.reviewed_coverage_for_changed_files([
        {"filename": "scripts/HostOps-V4-Install-Apply.ps1", "status": "added"},
    ]) is None
    assert gate.reviewed_coverage_for_changed_files([
        {"filename": ".github/workflows/unreviewed-hostops-installer.yml", "status": "added"},
    ]) is None


def test_v22_manifest_owner_admitted_from_exact_github_blob(gate):
    import base64
    import hashlib
    import json

    payload = {
        "schema_version": "MT01ComponentOwner.v1",
        "component": "fresh",
        "sources": ["src/ai_commerce/fresh/service.py"],
        "tests": ["tests/test_fresh_service.py"],
        "acs": ["FRESH.offline"],
        "consumers": ["src/ai_commerce/product/identity.py"],
        "contracts": ["contracts/Fresh.v1.schema.json"],
    }
    manifest_path = "work_items/mt01-components/fresh.json"
    changed = [
        {"filename": path, "status": "added"} for path in (
            manifest_path, *payload["sources"], *payload["tests"], *payload["contracts"])]
    def read(path, method="GET", body=None):
        assert path.endswith(manifest_path + "?ref=" + "a" * 40)
        raw = json.dumps(payload).encode("utf-8")
        sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + bytes([0]) + raw).hexdigest()
        return {"type": "file", "encoding": "base64",
                "content": base64.b64encode(raw).decode("ascii"), "sha": sha}
    reviewed = gate.reviewed_manifest_groups_for_pr(
        read, "/repos/trung-via/ai-commerce", "a" * 40, changed)
    assert reviewed[0]["tests"] == ("tests/test_fresh_service.py",)
    closure = gate.reviewed_coverage_for_changed_files(
        changed, onboarded_groups=reviewed)
    assert closure is not None
    assert closure[1] == ("tests/test_fresh_service.py", "tests/test_minimum_test.py")


def test_v22_merge_gate_rejects_manifest_shell_and_owner_theft(gate):
    import base64
    import hashlib
    import json
    manifest_path = "work_items/mt01-components/fresh.json"
    payload = {
        "schema_version": "MT01ComponentOwner.v1",
        "component": "fresh",
        "sources": ["src/ai_commerce/fresh/service.py"],
        "tests": ["tests/test_fresh_service.py"],
        "acs": ["FRESH.offline"],
        "consumers": [],
        "contracts": [],
    }
    changed = [{"filename": manifest_path, "status": "added"},
               {"filename": "src/ai_commerce/fresh/service.py", "status": "added"},
               {"filename": "tests/test_fresh_service.py", "status": "added"}]
    def call(data, records=changed):
        def read(path, method="GET", body=None):
            raw = json.dumps(data).encode("utf-8")
            sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + bytes([0]) + raw).hexdigest()
            return {"type": "file", "encoding": "base64",
                    "content": base64.b64encode(raw).decode(), "sha": sha}
        return gate.reviewed_manifest_groups_for_pr(
            read, "/repos/trung-via/ai-commerce", "a" * 40, records)
    assert call(payload)[0]["name"] == "fresh"
    with pytest.raises(ValueError, match="UNTRUSTED_FIELDS"):
        call({**payload, "argv": ["python", "-m", "pytest", "tests"]})
    with pytest.raises(ValueError, match="COVERAGE_INCOMPLETE"):
        call({**payload, "sources": ["src/ai_commerce/product/identity.py"]})
    with pytest.raises(ValueError, match="MANIFEST_ONBOARDING_CHANGE_UNREVIEWED"):
        call(payload, [dict(changed[0], status="modified"), *changed[1:]])
    with pytest.raises(ValueError, match="BAD_TEST"):
        call({**payload, "tests": ["tests/../test_fresh_service.py"]})

def test_noise_cleanup_and_issue_router_are_independently_covered(gate):
    """Keep trusted merge-gate witnesses independent of candidate MT01 map."""
    expected = {
        ".github/workflows/issue-ingress.yml": {
            "tests/test_ef02.py", "tests/test_hostops_personal.py",
            "tests/test_mt01_v21.py",
        },
        ".github/workflows/actions-skipped-cleanup.yml": {
            "tests/test_pr_merge_gate.py", "tests/test_mt01_v21.py",
        },
        ".github/workflows/hostops-readonly.yml": {
            "tests/test_hostops_request.py", "tests/test_mt01_v21.py",
        },
        ".github/workflows/hostops-v2.yml": {
            "tests/test_hostops_v2.py", "tests/test_hostops_ef02_202_recovery.py",
            "tests/test_mt01_v21.py",
        },
    }
    # Historical mappings remain reviewed solely for removal and rollback.
    # None of these legacy workflow YAML files is present in the release.
    for retired in ("hostops-readonly.yml", "hostops-v2.yml",
                    "hostops-v3.yml", "hostops-ci.yml", "hostops-v2-ci.yml"):
        path = ".github/workflows/" + retired
        assert path in gate.REVIEWED_CONTROL_TESTS
        assert not (ROOT / path).exists()
    for path, required_tests in expected.items():
        assert set(gate.REVIEWED_CONTROL_TESTS[path]) == required_tests
        paths, witness = gate.reviewed_coverage_for_changed_files([
            {"filename": path, "status": "modified"}
        ])
        assert paths == (path,)
        assert required_tests <= set(witness)
    assert gate.reviewed_coverage_for_changed_files([
        {"filename": ".github/workflows/unsafe-not-reviewed.yml", "status": "added"}
    ]) is None


def test_all_active_ci_workflows_are_windows_only():
    workflows = sorted((ROOT / '.github' / 'workflows').glob('*.yml'))
    assert workflows
    for path in workflows:
        source = path.read_text(encoding='utf-8')
        assert 'ubuntu-latest' not in source, path
        assert 'shell: bash' not in source, path
        assert 'matrix.os' not in source, path



def test_repository_wide_windows_only_audit():
    """Audit ALL tracked text files, not just the CI workflow directory.

    Historical audit records remain intact. Only live Windows CI/merge
    contracts may gate the PR; archived Ubuntu evidence is informational.
    """
    import json
    import re
    import subprocess

    output = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    tracked = [p.decode("utf-8") for p in output.split(b"\x00") if p]
    assert len(tracked) >= 200, "INCOMPLETE_TRACKED_TREE"

    active_workflows = 0
    scanned_text = 0
    skipped_binary = 0
    blocking = []
    code_references = []
    historical_references = []
    marker = re.compile(
        r"ubuntu(?:[-_ ]latest)?|\blinux\b|both[_ -]?os|dual[_ -]?os|"
        r"\bapt-get\b|shell\s*:\s*bash|two[-_ ]os", re.IGNORECASE
    )
    forbidden_workflow = re.compile(
        r"ubuntu-latest|macos-latest|linux-latest|two[-_ ]os|"
        r"shell\s*:\s*bash|\bapt-get\b|runs-on:\s*(?:ubuntu|linux|macos)|"
        r"\$\{\{\s*matrix\.os\s*\}\}", re.IGNORECASE
    )
    forbidden_control = re.compile(
        r"tests\s*\(\s*ubuntu-latest\s*\)|"
        r"EXACT_HEAD_BOTH_OS|NO_BOTH_OS|BOTH_OS|two[-_ ]os",
        re.IGNORECASE
    )
    binary_extensions = {
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".svgz",
        ".docx", ".pdf", ".zip", ".7z", ".gz", ".mp4", ".mp3",
        ".woff", ".woff2", ".ttf", ".otf", ".exe", ".dll",
    }

    for name in tracked:
        file = ROOT / name
        if not file.is_file():
            continue
        if file.suffix.lower() in binary_extensions:
            skipped_binary += 1
            continue
        data = file.read_bytes()
        if b"\x00" in data[:4096]:
            skipped_binary += 1
            continue
        try:
            contents = data.decode("utf-8")
        except UnicodeDecodeError:
            skipped_binary += 1
            continue
        scanned_text += 1
        workflow = name.startswith(".github/workflows/") and name.endswith((".yml", ".yaml"))
        operational = (
            name.startswith((".github/scripts/", "src/", "scripts/", "config/"))
            or name in {"BOOTSTRAP_GITHUB.ps1", "pyproject.toml"}
        )
        if workflow:
            active_workflows += 1
        runner = ""
        for i, line in enumerate(contents.splitlines(), 1):
            text = line.strip()
            if workflow and "runs-on:" in line:
                runner = text
            if workflow and forbidden_workflow.search(line):
                blocking.append(f"{name}:{i}:{text[:160]}")
            elif operational and forbidden_control.search(line):
                blocking.append(f"{name}:{i}:{text[:160]}")
            if workflow and runner == "runs-on: windows-latest" and re.search(
                r"(?:^|\s)-n\s+12(?:\s|$)", line
            ):
                blocking.append(f"{name}:{i}:HOSTED_12_WORKERS")
            if marker.search(line):
                label = f"{name}:{i}:{text[:160]}"
                if name.startswith(("docs/", "work_items/", "examples/", "contracts/")) or name == "README.md":
                    historical_references.append(label)
                elif not workflow:
                    code_references.append(label)

    report = {
        "schema": "AI_COMMERCE_WINDOWS_ONLY_REPO_AUDIT_V1",
        "tracked_files": len(tracked),
        "scanned_text_files": scanned_text,
        "skipped_binary_files": skipped_binary,
        "active_workflow_files": active_workflows,
        "blocking_count": len(blocking),
        "blocking": blocking[:50],
        "code_reference_count": len(code_references),
        "code_reference_samples": code_references[:40],
        "historical_reference_count": len(historical_references),
        "historical_reference_samples": historical_references[:30],
    }
    print("WINDOWS_ONLY_REPO_AUDIT_V1=" + json.dumps(report, ensure_ascii=False))
    # Retiring obsolete workflows must not fail a hardcoded file-count floor.
    # Require the actual reviewed routing/CI contracts instead.
    essential = {
        ".github/workflows/ef02-tests.yml",
        ".github/workflows/ef02-batch.yml",
        ".github/workflows/issue-ingress.yml",
        ".github/workflows/brain-pass-auto-merge.yml",
        ".github/workflows/actions-skipped-cleanup.yml",
    }
    existing = {p for p in tracked if p.startswith(".github/workflows/")
                and p.endswith((".yml", ".yaml")) and (ROOT / p).is_file()}
    missing = sorted(essential - existing)
    assert not missing, "ESSENTIAL_WORKFLOW_MISSING: " + repr(missing)
    assert active_workflows >= len(essential), "ACTIVE_WORKFLOW_INVENTORY_INCOMPLETE"
    assert not blocking, "WINDOWS_ONLY_ACTIVE_DEPENDENCY_REMAINS: " + repr(blocking[:20])

def test_d5_attended_cdp_script_has_exact_protected_main_review_owner(gate):
    """Review only the one Human-attended no-Send script, not arbitrary .ps1."""
    exact = "scripts/AI-Commerce-D5-Attended-CDP.ps1"
    required = {
        "tests/test_ef02_d5_chrome_acquisition.py",
        "tests/test_minimum_test.py", "tests/test_mt01_v21.py",
        "tests/test_pr_merge_gate.py",
    }
    assert set(gate.REVIEWED_CONTROL_TESTS[exact]) == required
    reviewed = gate.reviewed_coverage_for_changed_files(
        [{"filename": exact, "status": "added"}])
    assert reviewed is not None
    paths, witness = reviewed
    assert paths == (exact,)
    assert required <= set(witness)
    # An unrelated operator shell script cannot piggyback on this contract.
    assert gate.reviewed_coverage_for_changed_files([
        {"filename": "scripts/AI-Commerce-D5-Arbitrary-Execute.ps1", "status": "added"}
    ]) is None
    assert gate.reviewed_coverage_for_changed_files([
        {"filename": exact, "status": "added"},
        {"filename": "scripts/AI-Commerce-D5-Arbitrary-Execute.ps1", "status": "added"},
    ]) is None


def test_d5_operator_bridge_script_has_independent_protected_main_review_owner(gate):
    """Source-only D5 adapter gets exact, narrow independent review coverage."""
    exact = "scripts/AI-Commerce-D5-Operator-Bridge.ps1"
    required = {
        "tests/test_hostops_d5_control.py",
        "tests/test_ef02_d5_chrome_acquisition.py",
        "tests/test_hostops_personal.py",
        "tests/test_hostops_v3.py",
    }
    assert set(gate.REVIEWED_CONTROL_TESTS[exact]) == required
    reviewed = gate.reviewed_coverage_for_changed_files([
        {"filename": exact, "status": "added"},
    ])
    assert reviewed is not None
    paths, tests = reviewed
    assert paths == (exact,)
    assert required <= set(tests)
    # No wildcard privilege for other scripts, chrome actions or Wake sends.
    assert gate.reviewed_coverage_for_changed_files([
        {"filename": "scripts/AI-Commerce-D5-Unreviewed-Launch.ps1", "status": "added"},
    ]) is None
    assert gate.reviewed_coverage_for_changed_files([
        {"filename": exact, "status": "added"},
        {"filename": "scripts/AI-Commerce-D5-Unreviewed-Launch.ps1", "status": "added"},
    ]) is None


class _AttemptScopedGitHub(FakeGitHub):
    """GitHub's generic jobs snapshot is stale; exact-attempt jobs are final."""

    def __init__(self, g, *, nodes_ok=True, bad_identity=False,
                 same_attempt_duplicate=False, no_current_artifact=False):
        super().__init__(g, ci="completed")
        self.nodes_ok = nodes_ok
        self.bad_identity = bad_identity
        self.same_attempt_duplicate = same_attempt_duplicate
        self.no_current_artifact = no_current_artifact
        self.read_ids = []

    def read_artifact(self, artifact_id):
        self.read_ids.append(artifact_id)
        return super().read_artifact(artifact_id)

    def __call__(self, path, method="GET", body=None):
        root = f"/repos/{self.repo}/actions/runs/200"
        if path.startswith(f"/repos/{self.repo}/actions/runs?"):
            data = super().__call__(path, method, body)
            data["workflow_runs"][0]["run_attempt"] = 2
            return data
        if path == root + "/attempts/2":
            return {
                "id": 999 if self.bad_identity else 200,
                "run_attempt": 2, "head_sha": self.head,
                "status": "completed", "conclusion": "success",
                "run_started_at": "2026-11-02T01:00:00Z",
                "updated_at": "2026-11-02T01:05:00Z",
            }
        if path == root + "/attempts/2/jobs?per_page=100":
            jobs = super().__call__(root + "/jobs?per_page=100", method, body)
            if not self.nodes_ok:
                jobs["jobs"][0]["steps"][-1]["conclusion"] = "skipped"
            return jobs
        if path == root + "/jobs?per_page=100":
            # Intentionally unreliable REST snapshot, as in real PR #651.
            jobs = super().__call__(path, method, body)
            jobs["jobs"][0]["steps"][-1]["conclusion"] = None
            return jobs
        if path == root + "/artifacts?per_page=100":
            old = {"id": 1000, "name": "mt01-v21-windows-latest-200",
                   "expired": False, "size_in_bytes": 1024,
                   "created_at": "2026-11-02T00:30:00Z",
                   "workflow_run": {"id": 200, "head_sha": self.head}}
            current = {"id": 1001, "name": "mt01-v21-windows-latest-200",
                       "expired": False, "size_in_bytes": 1024,
                       "created_at": "2026-11-02T01:03:00Z",
                       "workflow_run": {"id": 200, "head_sha": self.head}}
            if self.same_attempt_duplicate:
                duplicate = dict(current, id=1002, created_at="2026-11-02T01:04:00Z")
                return {"artifacts": [old, current, duplicate]}
            return {"artifacts": [old] if self.no_current_artifact else [old, current]}
        return super().__call__(path, method, body)


def test_merge_gate_uses_exact_attempt_jobs_and_artifact_after_rerun(gate):
    api = _AttemptScopedGitHub(gate)
    verdict = gate.verify_one(api, api.repo, api.pr)
    assert (verdict.status, verdict.reason) == (
        "READY_FOR_MERGE", "EXACT_HEAD_WINDOWS_CI_VERIFIED")
    # A prior attempt's identically named ZIP cannot stand in for this attempt.
    assert api.read_ids == [1001]


def test_merge_gate_latest_attempt_skipped_node_remains_blocked(gate):
    api = _AttemptScopedGitHub(gate, nodes_ok=False)
    verdict = gate.verify_one(api, api.repo, api.pr)
    assert (verdict.status, verdict.reason) == (
        "WAIT_EVIDENCE", "WINDOWS_PYTEST_NODE_PROOF_MISSING")
    assert api.read_ids == []


def test_merge_gate_latest_attempt_identity_mismatch_remains_blocked(gate):
    api = _AttemptScopedGitHub(gate, bad_identity=True)
    verdict = gate.verify_one(api, api.repo, api.pr)
    assert (verdict.status, verdict.reason) == (
        "WAIT_EVIDENCE", "CI_ATTEMPT_IDENTITY_UNPROVEN")
    assert api.read_ids == []


def test_merge_gate_duplicate_or_missing_same_attempt_artifact_remains_blocked(gate):
    for options in ({"same_attempt_duplicate": True}, {"no_current_artifact": True}):
        api = _AttemptScopedGitHub(gate, **options)
        verdict = gate.verify_one(api, api.repo, api.pr)
        assert (verdict.status, verdict.reason) == (
            "WAIT_EVIDENCE", "V21_EXACT_RUN_WINDOWS_ARTIFACT_PROOF_MISSING")
        assert api.read_ids == []

def test_710_g3_no_model_workflow_has_exact_protected_merge_review(gate):
    # Main review oracle is separate from candidate MT-01 impact mapping.
    path = ".github/workflows/ef02-antigravity-headless-preflight.yml"
    required = {"tests/test_ef02.py", "tests/test_ef02_scope_main_integration.py",
                "tests/test_mt01_v21.py"}
    assert set(gate.REVIEWED_CONTROL_TESTS[path]) == required
    assert not (ROOT / path).exists()
    for status in ("removed", "added", "modified"):
        reviewed = gate.reviewed_coverage_for_changed_files(
            [{"filename": path, "status": status}])
        assert reviewed is not None
        changed, witness = reviewed
        assert changed == (path,)
        assert required <= set(witness)
    assert gate.reviewed_coverage_for_changed_files(
        [{"filename": ".github/workflows/ef02-headless-unsafe.yml",
          "status": "added"}]) is None



def test_mcp_gateway_one_time_preflight_protected_control_is_explicit(gate):
    """Retirement and rollback retain exact protected control coverage."""
    path = ".github/workflows/mcp-gateway-bootstrap-preflight-once.yml"
    required = {
        "tests/test_hostops_personal.py",
        "tests/test_mt01_v21.py",
        "tests/test_pr_merge_gate.py",
    }
    assert set(gate.REVIEWED_CONTROL_TESTS[path]) == required
    assert not (ROOT / path).exists()
    for status in ("removed", "added", "modified"):
        reviewed = gate.reviewed_coverage_for_changed_files(
            [{"filename": path, "status": status}])
        assert reviewed is not None
        changed, witness = reviewed
        assert changed == (path,)
        assert required <= set(witness)
    assert gate.reviewed_coverage_for_changed_files(
        [{"filename": ".github/workflows/mcp-gateway-arbitrary-shell.yml",
          "status": "added"}]
    ) is None



def test_gha02_verified_noop_requires_complete_ci_inventory(gate):
    event = _ci_event(gate)
    audit = {}
    assert gate.candidates(lambda _: [], FakeGitHub.repo, event, audit=audit) == []
    assert gate._wake_outcome(event, [], audit) == "NOOP"
    for rows in (None, [{"number": 2}], [{"number": i} for i in range(100)]):
        audit = {}
        assert gate.candidates(lambda _: rows, FakeGitHub.repo, event, audit=audit) == []
        assert gate._wake_outcome(event, [], audit) == "UNKNOWN"
    review = _approval_event(gate)
    merged = {"status": "MERGED", "pr": FakeGitHub.pr, "head_sha": FakeGitHub.head, "merge_sha": "c" * 40}
    assert gate._wake_outcome(review, [merged], {}) == "MERGED"
    assert gate._wake_outcome(review, [dict(merged, head_sha="d" * 40)], {}) == "DECISION"
    assert gate._wake_outcome(event, [{"status": "HOLD"}], {}) == "DECISION"


def test_gha02_retired_observer_and_existing_reconciliation():
    assert not (ROOT / ".github/workflows/ef02-watch.yml").exists()
    assert not (ROOT / ".github/scripts/ef02-watch.cjs").exists()
    assert not (ROOT / "tests/ef02-watch.test.cjs").exists()
    assert (ROOT / ".github/scripts/ef02-reconcile.cjs").is_file()
    assert (ROOT / ".github/workflows/ef02-reconcile-evidence.yml").is_file()
    ci = (ROOT / ".github/workflows/ef02-tests.yml").read_text(encoding="utf-8")
    assert "run: node --test tests/ef02-reconcile.test.cjs" in ci
    assert "run: node --test tests/ef02-watch.test.cjs" not in ci
    assert "name: Run node --test tests/ef02-watch.test.cjs tests/ef02-reconcile.test.cjs" in ci
    gate = (ROOT / ".github/workflows/brain-pass-auto-merge.yml").read_text(encoding="utf-8")
    assert "github.event.workflow_run.id, github.event.workflow_run.run_attempt" in gate
    assert "WakeHub verified empty CI gate" in gate and "WakeHub verified PR merged" in gate
    assert "WakeHub decision available" in gate


class DeltaEvidenceGitHub(FakeGitHub):
    """Two actual-run-shaped ordinary PR receipts, one changed owner."""
    old_head = "e" * 40
    old_source = "c" * 40
    new_source = "d" * 40
    env = "f" * 64
    source_a = "src/ai_commerce/owner_a.py"
    source_b = "src/ai_commerce/owner_b.py"
    ta = "tests/test_owner_a.py"
    tb = "tests/test_owner_b.py"

    def __init__(self, gate):
        super().__init__(gate, ci="completed")
        self.current = self.make_run(200, self.head, "02")
        self.prior = self.make_run(100, self.old_head, "01")
        self.controls = {p: ("100644", "1" * 40) for p in gate.DELTA_CONTROLS}
        self.old_tree = {**self.controls, **{p: ("100644", "2" * 40)
                         for p in (self.source_a, self.source_b, self.ta, self.tb)}}
        self.new_tree = {**self.old_tree, self.source_a: ("100644", "3" * 40)}
        self.old_plan = self.plan(self.old_source)
        self.new_plan = self.plan(self.new_source)
        self.old_context = self.context(self.prior, self.old_plan, [])
        self.old_zip = self.zip(self.old_plan, self.old_context)
        self.old_observation = self.g._delta_observation_digest(self.repo, self.pr, self.old_context)
        self.current_observation = ""
        self.current_zip = b""
        self.old_digest_override = None
        self.newer = None
        self.prior_attempt_override = {}
        self.prior_job_override = {}
        self.checkout_source_override = {}

    def plan(self, source):
        return {"version": 2, "base_sha": self.base, "candidate_sha": source,
                "mode": "TARGETED", "changed_paths": [self.source_a, self.source_b],
                "selected_tests": [self.ta, self.tb]}

    def make_run(self, run_id, head, hour):
        repo = {"id": 77, "full_name": self.repo}
        return {
            "id": run_id, "run_attempt": 1, "event": "pull_request",
            "path": self.g.CI_WORKFLOW, "head_sha": head, "head_branch": "brain/delta",
            "repository": repo, "head_repository": repo,
            "pull_requests": [{"number": self.pr,
                               "head": {"sha": head, "ref": "brain/delta", "repo": repo},
                               "base": {"sha": self.base, "ref": "main", "repo": repo}}],
            "created_at": f"2026-12-13T{hour}:00:00Z",
            "run_started_at": f"2026-12-13T{hour}:00:01Z",
            "updated_at": f"2026-12-13T{hour}:10:00Z",
            "status": "completed", "conclusion": "success",
        }

    def context(self, run, plan, inherited, previous=None):
        return {
            "version": 1, "run_id": run["id"], "run_attempt": 1,
            "head_sha": run["head_sha"], "base_sha": self.base,
            "source_sha": plan["candidate_sha"], "plan_sha256": self.g._delta_plan_digest(plan),
            "environment_sha256": self.env, "inherited_test_files": inherited,
            "previous": previous,
        }

    def zip(self, plan, context, *, fresh=None, skipped=False, co_collected=False):
        import hashlib
        import io
        import json
        import zipfile
        import xml.etree.ElementTree as ET
        from mt01_v21_proof import execution_chunks
        inherited = set(context["inherited_test_files"])
        fresh = ([p for p in plan["selected_tests"] if p not in inherited] if fresh is None else fresh)
        chunks = [tuple(fresh)] if co_collected and fresh else [
            c for c in execution_chunks(plan["selected_tests"]) if set(c) <= set(fresh)]
        records, xmls = [], []
        for chunk in chunks:
            root = ET.Element("testsuite")
            names = []
            for p in chunk:
                name = p.removesuffix(".py").replace("/", ".")
                case = ET.SubElement(root, "testcase", classname=name, name="test_ok")
                names.append(name + "::test_ok")
                if skipped:
                    ET.SubElement(case, "skipped")
            xml = ET.tostring(root)
            count = len(chunk)
            passed = 0 if skipped else count
            records.append({"test_files": list(chunk), "exit_code": 0,
                            "junit_sha256": hashlib.sha256(xml).hexdigest(),
                            "testcases": count, "observed_cases": sorted(names),
                            "counts": {"passed": passed, "skipped": count-passed,
                                       "failed": 0, "errors": 0}})
            xmls.append(xml)
        count = sum(c["testcases"] for c in records)
        passed = 0 if skipped else count
        receipt = {
            "schema": "MT01_VERIFICATION_EVIDENCE_V2",
            "source_sha": plan["candidate_sha"], "base_sha": self.base,
            "pr_head_sha": context["head_sha"], "platform": "Windows",
            "selection_mode": plan["mode"], "selected_test_files": plan["selected_tests"],
            "plan_sha256": self.g._delta_plan_digest(plan),
            "selector_sha256": "a"*64, "registry_sha256": "b"*64,
            "inherited_test_files": context["inherited_test_files"], "delta_context": context,
            "chunks": records,
            "collected_count": count, "executed_count": passed, "passed_count": passed,
            "skipped_count": count-passed, "failed_count": 0, "error_count": 0,
        }
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("plan.json", json.dumps(plan))
            archive.writestr("evidence.json", json.dumps(receipt))
            archive.writestr("delta-context.json", json.dumps(context))
            for i, xml in enumerate(xmls):
                archive.writestr(f"chunk-{i}.xml", xml)
        return buffer.getvalue()

    def read_artifact(self, artifact_id):
        return {1000: self.old_zip, 1001: self.current_zip}[artifact_id]

    def read_job_logs(self, job_id):
        source = self.checkout_source_override.get(
            job_id, {100: self.old_source, 200: self.new_source}[job_id])
        return "\n".join((
            "##[group]Run actions/checkout@v4",
            f'[command]git fetch +{source}:refs/remotes/pull/{self.pr}/merge',
            '[command]git log -1 --format=%H',
            source,
            "##[group]Run actions/setup-python@v5",
            ("2026-12-13T01:02:00Z MT01_DELTA_OBSERVED_SHA256=" + self.old_observation
             if job_id == 100 else
             "2026-12-13T02:02:00Z MT01_DELTA_OBSERVED_SHA256=" + self.current_observation),
        ))

    def __call__(self, path, method="GET", body=None):
        import hashlib
        prefix = f"/repos/{self.repo}"
        if path.startswith(prefix + "/actions/workflows/ef02-tests.yml/runs?"):
            runs = [self.current, self.prior] + ([self.newer] if self.newer else [])
            return {"workflow_runs": runs, "total_count": len(runs)}
        if path.startswith(prefix + "/actions/runs?"):
            return {"workflow_runs": [self.current]}
        for run, source, tree_sha, files, artifact_id in (
                (self.prior, self.old_source, "4"*40, self.old_tree, 1000),
                (self.current, self.new_source, "5"*40, self.new_tree, 1001)):
            run_path = f"{prefix}/actions/runs/{run['id']}"
            if path == run_path + "/attempts/1":
                return {**run, **(self.prior_attempt_override if run is self.prior else {})}
            if path == run_path + "/attempts/1/jobs?per_page=100":
                return {"total_count": 1, "jobs": [{"name": "tests (windows-latest)",
                                  "id": run["id"], "run_id": run["id"], "run_attempt": 1,
                                  "head_sha": run["head_sha"], "status": "completed",
                                  "conclusion": "success",
                                  "started_at": run["run_started_at"],
                                  "completed_at": run["updated_at"],
                                  **(self.prior_job_override if run is self.prior else {}),
                                  "steps": [
                                      {"name": "Run actions/checkout@v4", "number": 2,
                                       "conclusion": "success"}] + [
                                      {"name": s, "conclusion": "success",
                                       "started_at": run["run_started_at"],
                                       "completed_at": run["updated_at"]} for s in
                                      (self.g.PYTEST_STEP, self.g.RECEIPT_STEP,
                                       self.g.ORACLE_STEP, self.g.NODE_STEP, self.g.DELTA_STEP)]}]}
            if path == run_path + "/artifacts?per_page=100":
                payload = self.read_artifact(artifact_id)
                digest = "sha256:" + hashlib.sha256(payload).hexdigest()
                if artifact_id == 1000 and self.old_digest_override:
                    digest = self.old_digest_override
                return {"total_count": 1, "artifacts": [{"id": artifact_id, "expired": False,
                                      "name": f"mt01-v21-windows-latest-{run['id']}",
                                      "size_in_bytes": len(payload), "digest": digest,
                                      "created_at": run["updated_at"],
                                      "workflow_run": {"id": run["id"], "head_sha": run["head_sha"]}}]}
            if path == f"{prefix}/git/commits/{source}":
                return {"sha": source, "parents": [{"sha": self.base}, {"sha": run["head_sha"]}],
                        "tree": {"sha": tree_sha}}
            if path == f"{prefix}/git/trees/{tree_sha}?recursive=1":
                return {"sha": tree_sha, "truncated": False, "tree": [
                    {"path": p, "mode": mode, "sha": sha, "type": "blob"}
                    for p, (mode, sha) in files.items()]}
            if path == f"{prefix}/compare/{self.base}...{source}":
                return {"status": "ahead", "ahead_by": 2, "behind_by": 0, "total_commits": 2,
                        "merge_base_commit": {"sha": self.base},
                        "files": [{"filename": p, "status": "modified"}
                                  for p in (self.source_a, self.source_b)]}
        if path == f"{prefix}/pulls/{self.pr}/files?per_page=100":
            return [{"filename": p, "status": "modified"} for p in (self.source_a, self.source_b)]
        return super().__call__(path, method, body)


@pytest.mark.parametrize("case", (
    "mixed", "missing_fresh", "skipped_fresh", "failed_predecessor",
    "wrong_environment", "tampered_predecessor", "changed_control",
    "changed_fixture", "later_failure", "recursive_predecessor",
    "late_exact_attempt", "late_exact_job", "missing_job_time",
    "wrong_old_checkout", "wrong_current_checkout", "co_collected", "forged_current_observation",
))
def test_bao_r06_composed_delta_receipt_gate(gate, monkeypatch, case):
    from ai_commerce.engineering.minimum_test import TestGroup
    from mt01_v21_proof import REVIEWED_REUSE_INPUTS
    monkeypatch.setitem(REVIEWED_REUSE_INPUTS, DeltaEvidenceGitHub.tb, {
        DeltaEvidenceGitHub.tb: "2"*40, DeltaEvidenceGitHub.source_b: "2"*40})
    api = DeltaEvidenceGitHub(gate)
    monkeypatch.setattr(gate, "protected_owner_groups", lambda: (
        TestGroup("a", (api.ta,), ("fixture.a",), (api.source_a,)),
        TestGroup("b", (api.tb,), ("fixture.b",), (api.source_b,)),
    ))
    monkeypatch.setattr(gate, "_delta_protected_tree", lambda: api.controls)
    context = gate._delta_compute(api, api.repo, api.pr, api.current, api.new_plan, api.env)
    api.current_observation = gate._delta_observation_digest(api.repo, api.pr, context)
    assert context["inherited_test_files"] == [api.tb]
    assert context["previous"]["run_id"] == 100
    if case == "failed_predecessor":
        api.prior["conclusion"] = "failure"
    elif case == "wrong_environment":
        api.old_context["environment_sha256"] = "0"*64
        api.old_zip = api.zip(api.old_plan, api.old_context)
    elif case == "tampered_predecessor":
        api.old_digest_override = "sha256:" + "0"*64
    elif case == "changed_control":
        api.new_tree[gate.CI_WORKFLOW] = ("100644", "6"*40)
    elif case == "changed_fixture":
        api.old_tree["tests/conftest.py"] = ("100644", "1"*40)
        api.new_tree["tests/conftest.py"] = ("100644", "2"*40)
    elif case == "later_failure":
        api.newer = api.make_run(300, "9"*40, "03")
        api.newer["conclusion"] = "failure"
    elif case == "late_exact_attempt":
        api.prior_attempt_override["updated_at"] = "2026-12-13T02:01:00Z"
    elif case == "late_exact_job":
        api.prior_job_override["completed_at"] = "2026-12-13T02:01:00Z"
    elif case == "missing_job_time":
        api.prior_job_override["completed_at"] = None
    elif case == "wrong_old_checkout":
        api.checkout_source_override[100] = "9"*40
    elif case == "wrong_current_checkout":
        api.checkout_source_override[200] = "9"*40
    elif case == "co_collected":
        api.old_zip = api.zip(api.old_plan, api.old_context, co_collected=True)
    elif case == "forged_current_observation":
        api.current_observation = "0"*64
    elif case == "recursive_predecessor":
        api.old_context["previous"] = {"run_id": 99}
        api.old_context["inherited_test_files"] = [api.tb]
        api.old_zip = api.zip(api.old_plan, api.old_context)
    api.current_zip = api.zip(api.new_plan, context,
                              fresh=[] if case == "missing_fresh" else None,
                              skipped=case == "skipped_fresh")
    from mt01_v21_proof import validate_receipt_zip
    assert not validate_receipt_zip(
        api.current_zip, expected_head=api.head, expected_base=api.base,
        os_name="windows-latest")
    verdict = gate.verify_one(api, api.repo, api.pr)
    assert verdict.status == ("READY_FOR_MERGE" if case == "mixed" else "WAIT_EVIDENCE")
    assert api.writes == []
    if case not in ("mixed", "missing_fresh", "skipped_fresh", "wrong_current_checkout",
                    "forged_current_observation"):
        fallback = gate._delta_compute(api, api.repo, api.pr, api.current, api.new_plan, api.env)
        assert fallback["inherited_test_files"] == []
        api.current_zip = api.zip(api.new_plan, fallback)
        assert gate.verify_one(api, api.repo, api.pr).status == "READY_FOR_MERGE"


def test_bao_r06_whole_reviewed_run_reuse_requires_observed_scope(gate, monkeypatch):
    import hashlib
    from mt01_v21_proof import REVIEWED_REUSE_INPUTS
    monkeypatch.setitem(REVIEWED_REUSE_INPUTS, DeltaEvidenceGitHub.tb, {
        DeltaEvidenceGitHub.tb: "2"*40, DeltaEvidenceGitHub.source_b: "2"*40})
    live = "9"*40

    class Advance(DeltaEvidenceGitHub):
        drift = DeltaEvidenceGitHub.source_a
        def __call__(self, path, method="GET", body=None):
            if path == f"/repos/{self.repo}/compare/{self.base}...{live}":
                return {"status": "ahead", "behind_by": 0, "ahead_by": 1,
                        "total_commits": 1, "merge_base_commit": {"sha": self.base},
                        "files": [{"filename": self.drift, "status": "modified"}]}
            return super().__call__(path, method, body)

    api = Advance(gate)
    api.old_plan["selected_tests"] = [api.tb]
    api.old_plan["changed_paths"] = [api.source_b]
    api.old_context = api.context(api.prior, api.old_plan, [])
    api.old_zip = api.zip(api.old_plan, api.old_context)
    api.old_observation = gate._delta_observation_digest(api.repo, api.pr, api.old_context)
    monkeypatch.setattr(gate, "_delta_protected_tree", lambda: api.controls)
    jobs = api(f"/repos/{api.repo}/actions/runs/100/attempts/1/jobs?per_page=100")["jobs"]
    record = {"digest": "sha256:" + hashlib.sha256(api.old_zip).hexdigest()}
    def reusable(complete=True):
        return gate._reviewed_main_advance(
            api, api.repo, api.pr, api.prior, jobs, record, api.old_zip,
            (api.source_b,), (api.tb,), live, complete)
    assert reusable()
    assert not reusable(False)
    api.drift = api.source_b
    assert not reusable()
    api.drift = api.source_a
    api.old_observation = "0"*64
    assert not reusable()


def test_bao_r06_reviewed_scope_uses_actual_non_import_inputs():
    from mt01_v21_proof import REVIEWED_REUSE_INPUTS, reviewed_chunk_unchanged, execution_chunks
    module = "tests/test_a02_contracts.py"
    scope = REVIEWED_REUSE_INPUTS[module]
    old = {p: ("100644", sha) for p, sha in scope.items()}
    old["src/ai_commerce/unrelated.py"] = ("100644", "9"*40)
    assert execution_chunks(("tests/test_a.py", module, "tests/test_b.py")) == (
        ("tests/test_a.py",), (module,), ("tests/test_b.py",))
    assert reviewed_chunk_unchanged((module,), old, {"src/ai_commerce/unrelated.py"})
    assert not reviewed_chunk_unchanged((module, "tests/test_a.py"), old, set())
    assert not reviewed_chunk_unchanged(("tests/test_a.py",), old, set())
    assert not reviewed_chunk_unchanged((module,), old, {"tests/fixtures/invalid_brief.json"})
    wrong = {**old, "tests/fixtures/invalid_brief.json": ("100644", "0"*40)}
    assert not reviewed_chunk_unchanged((module,), wrong, set())
    assert not reviewed_chunk_unchanged((module,), {**old, "tests/conftest.py": ("100644", "0"*40)}, set())


def test_bao_r06_checkout_log_initial_step_only(gate):
    sha, other = "a"*40, "b"*40
    log = "\n".join((
        "2026-12-13T03:27:55.1234567Z ##[group]Run actions/checkout@v4",
        f'2026-12-13T03:27:55.1234567Z [command]"C:\\Program Files\\Git\\bin\\git.exe" fetch +{sha}:refs/remotes/pull/2333/merge',
        '2026-12-13T03:28:02.4025435Z [command]"C:\\Program Files\\Git\\bin\\git.exe" log -1 --format=%H',
        f"2026-12-13T03:28:02.4230273Z {sha}",
        "2026-12-13T03:28:02.4537507Z ##[group]Run actions/setup-python@v5",
        '[command]git log -1 --format=%H', other,
    ))
    assert gate._delta_checkout_sha(log, 2333) == sha
    assert gate._delta_checkout_sha(log, 2334) is None
    assert gate._delta_checkout_sha(log.replace(f"+{sha}:", f"+{other}:"), 2333) is None
    assert gate._delta_checkout_sha(log.replace("##[group]Run actions/setup-python@v5", ""), 2333) is None
    assert gate._delta_checkout_sha(log.replace(sha, sha[:8]), 2333) is None


def test_bao_r06_delta_listing_completeness(gate):
    assert gate._delta_complete_listing({"total_count": 1, "jobs": [{}]}, "jobs")
    assert not gate._delta_complete_listing({"total_count": 2, "jobs": [{}]}, "jobs")
    assert not gate._delta_complete_listing({"jobs": [{}]}, "jobs")


def test_bao_r06_distribution_fingerprint_reads_installed_bytes(gate, tmp_path):
    from types import SimpleNamespace
    target = tmp_path / "package.py"
    target.write_bytes(b"value = 1\n")
    dist = SimpleNamespace(
        metadata={"Name": "Example"}, version="1",
        read_text=lambda name: "same claimed RECORD",
        files=["package.py"], locate_file=lambda entry: tmp_path / entry,
    )
    first = gate._delta_distribution_fingerprint(dist)
    assert first is not None
    assert gate._delta_distribution_fingerprint(dist) == first
    target.write_bytes(b"value = 2\n")
    assert gate._delta_distribution_fingerprint(dist) != first
    target.unlink()
    assert gate._delta_distribution_fingerprint(dist) is None
