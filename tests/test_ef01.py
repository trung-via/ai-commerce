"""EF01 deterministic real subprocess smoke, git attribution, and negative cases."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ai_commerce.engineering.adapters import command_for
from ai_commerce.engineering.profile import ExecutorSelection, SelectionError
from ai_commerce.engineering.runner import execute_attempt, _observe_usage


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "local@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "EF test"], check=True)
    (repo / "README.md").write_text("start\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    return repo


def test_default_verification_budget_is_90_minutes_and_cli_matches_runner():
    from ai_commerce.engineering.cli import build_parser
    from ai_commerce.engineering.runner import (DEFAULT_ACTION_TIMEOUT_SECONDS,
                                                 DEFAULT_VERIFY_TIMEOUT_SECONDS)

    assert DEFAULT_VERIFY_TIMEOUT_SECONDS == 5400
    assert DEFAULT_ACTION_TIMEOUT_SECONDS == 7200 + DEFAULT_VERIFY_TIMEOUT_SECONDS
    parser = build_parser()
    assert parser.get_default("timeout_seconds") == 7200
    assert parser.get_default("verify_timeout_seconds") == DEFAULT_VERIFY_TIMEOUT_SECONDS
    assert parser.get_default("action_timeout_seconds") == DEFAULT_ACTION_TIMEOUT_SECONDS


def _fake_binary(tmp_path, name, code):
    """Create a test-only CLI runnable through subprocess on Windows and POSIX.

    Windows CreateProcess cannot execute a shebang-only script (WinError 193).
    A .cmd shim launches the exact test Python interpreter; POSIX uses the
    original executable shebang script. This never affects production adapters.
    """
    if os.name == "nt":
        script = tmp_path / (name + ".py")
        script.write_text(code, encoding="utf-8")
        launcher = tmp_path / (name + ".cmd")
        launcher.write_bytes(
            ("@echo off\r\n"
             + f'"{sys.executable}" "{script}"\r\n'
             + "exit /b %errorlevel%\r\n").encode("utf-8")
        )
        return str(launcher)
    p = tmp_path / name
    p.write_text("#!" + sys.executable + "\n" + code, encoding="utf-8")
    p.chmod(0o755)
    return str(p)


def test_selection_mandatory_and_no_inferred_model():
    with pytest.raises(SelectionError):
        ExecutorSelection("", "model", "high")
    with pytest.raises(SelectionError):
        ExecutorSelection("codex", "", "high")
    with pytest.raises(SelectionError):
        ExecutorSelection("antigravity", "arg with space", "high")
    assert ExecutorSelection("codex", "gpt-6.1", "max").effort == "max"


def test_commands_exact_and_no_automatic_fallback(tmp_path):
    c, stdin = command_for(ExecutorSelection("codex", "gpt-6.1", "max"), tmp_path, "change this")
    assert c[:2] == ["codex", "exec"] and c[c.index("-m") + 1] == "gpt-6.1"
    assert 'model_reasoning_effort="max"' in c and stdin == "change this"
    a, stdin = command_for(ExecutorSelection("antigravity", "gemini-4-argon", "high"), tmp_path, "change this")
    assert a[0] == "agy" and "--print" in a and a[a.index("--effort") + 1] == "high" and stdin is None


@pytest.mark.parametrize("model,effort", [
    ("gemini-4-neon-high", "high"),
    ("gemini-4-neon-xhigh", "xhigh"),
    ("gemini-4-neon-medium", "medium"),
    ("gemini-4-neon-low", "low"),
    ("gemini-4-carbon-medium", "medium"),
    ("gemini-4-hydrogen-xhigh", "xhigh"),
    ("claude-opus-5-5-high", "high"),
])
def test_agy_effort_qualified_model_uses_exact_selector(tmp_path, model, effort):
    argv, stdin = command_for(ExecutorSelection("antigravity", model, effort), tmp_path, "change")
    assert argv[argv.index("--model") + 1] == model
    assert "--effort" not in argv
    assert argv[argv.index("--mode") + 1] == "accept-edits"
    assert argv[argv.index("--output-format") + 1] == "json"
    assert stdin is None


def test_agy_qualified_selector_mismatched_effort_rejected(tmp_path):
    with pytest.raises(ValueError, match="AGY_MODEL_EFFORT_MISMATCH"):
        command_for(ExecutorSelection("antigravity", "gemini-4-neon-high", "low"),
                    tmp_path, "change")


@pytest.mark.parametrize("case,expected", [
    ("exact", "MODEL_UNSUPPORTED"),
    ("changed_source", "EXECUTION_UNKNOWN"),
    ("nonzero_usage", "EXECUTION_UNKNOWN"),
    ("mismatched_selector", "EXECUTION_UNKNOWN"),
    ("interrupted", "EXECUTION_UNKNOWN"),
])
def test_agy_effort_rejection_requires_matching_zero_turn_and_unchanged_source(tmp_path, monkeypatch, case, expected):
    monkeypatch.delenv("AI_COMMERCE_EF01_AGY_STREAM_PROFILE", raising=False)
    repo = _repo(tmp_path)
    model = "gemini-4-neon"
    error_model = "other-model" if case == "mismatched_selector" else model
    message = (f'invalid model selection (--model "{error_model}" --effort "high"): '
               f'--effort is not supported for model "{error_model}"')
    usage = dict(input_tokens=0, output_tokens=0, thinking_tokens=0,
                 cache_read_tokens=0, total_tokens=0)
    if case == "nonzero_usage":
        usage.update(input_tokens=1, total_tokens=1)
    payload = dict(conversation_id="", status="ERROR", response="", error=message,
                   duration_seconds=0, num_turns=0, usage=usage, finished_reason="error")
    mutate = "Path('README.md').write_text('partial', encoding='utf-8')" if case == "changed_source" else ""
    binary = _fake_binary(tmp_path, "mock-agy-rejected", "\n".join([
        "import sys",
        "from pathlib import Path",
        mutate,
        f"print({json.dumps(payload)!r})",
        f"print({'error: ' + message!r}, file=sys.stderr)",
        f"sys.exit({130 if case == 'interrupted' else 1})",
    ]))
    result = execute_attempt(repo=repo, output_dir=tmp_path / "evidence",
                             work_id="EF01-test", attempt_id="agy-rejected",
                             selection=ExecutorSelection("antigravity", model, "high"),
                             instruction="change README.md",
                             verify_argv=[sys.executable, "-c", "raise AssertionError('must not verify')"],
                             allowed_prefixes=["README.md"], antigravity_bin=binary)
    assert result["status"] == expected
    assert result["verify_completed"] is False
    if case == "exact":
        assert result["error_code"] == "AGY_MODEL_EFFORT_UNSUPPORTED"
        assert result["changed_files"] == []
    assert result["provider_return_determinate"] is False
    boundary = json.loads((tmp_path / "evidence" / "provider_boundary.json").read_text())
    assert boundary["replay_authorized"] is False


@pytest.mark.parametrize("executor", ["codex", "antigravity"])
def test_both_executor_subprocesses_and_normalized_result(tmp_path, executor):
    repo = _repo(tmp_path)
    binary = _fake_binary(tmp_path, "mock-" + executor, """import json
from pathlib import Path
Path('changed.txt').write_text('ok\\n', encoding='utf-8')
print(json.dumps({'type':'turn.completed','usage':{'input_tokens':10,'cached_input_tokens':2,'output_tokens':3}}))
""")
    kwargs = {"codex_bin" if executor == "codex" else "antigravity_bin": binary}
    out = execute_attempt(repo=repo, output_dir=tmp_path / "evidence", work_id="EF01-test",
                          attempt_id="test-1", selection=ExecutorSelection(executor, "model-x", "high"),
                          instruction="create changed.txt", verify_argv=[sys.executable, "-c", "from pathlib import Path; assert Path('changed.txt').read_text() == 'ok\\n'"],
                          allowed_prefixes=["changed.txt"], **kwargs)
    assert out["status"] == "BUILD_VERIFIED_FOR_SCOPE"
    assert out["changed_files"] == ["changed.txt"]
    assert out["source_base_sha"] == out["git_head_after"]
    assert out["candidate_file_sha256"]["changed.txt"]
    assert out["tracked_diff_sha256"] is not None
    assert out["git_delivery"] == "LOCAL_DIFF_ONLY_NO_COMMIT_NO_PUSH"
    assert (tmp_path / "evidence" / "engineering_result.json").is_file()
    assert set(out) == set(json.loads((tmp_path / "evidence" / "engineering_result.json").read_text()))
    boundary = json.loads((tmp_path / "evidence" / "provider_boundary.json").read_text())
    returned = json.loads((tmp_path / "evidence" / "provider_return_observed.json").read_text())
    assert boundary["stage"] == "BEFORE_EXECUTOR_SUBPROCESS"
    assert boundary["status"] == "EXECUTION_UNKNOWN"
    assert boundary["provider_invocation_proven"] is False
    assert boundary["replay_authorized"] is False
    assert returned["stage"] == "EXECUTOR_SUBPROCESS_RETURNED"
    assert returned["executor_process_return_observed"] is True
    assert returned["executor_exit_code"] == 0
    assert returned["provider_effects_reconciled"] is False

    # Numeric-only first-party phase timing; no extra model or provider call.
    invocation = out["invocations"][0]
    for phase in (
        "source_preflight_seconds", "prelaunch_seconds", "executor_wall_seconds",
        "post_executor_snapshot_seconds", "git_filter_seconds",
        "verify_wall_seconds", "post_verify_snapshot_seconds",
    ):
        assert isinstance(invocation[phase], (int, float))
        assert invocation[phase] >= 0
    assert invocation["prelaunch_seconds"] >= invocation["source_preflight_seconds"]
    assert invocation["git_guard_cleanup"] == "RETAINED_UNTIL_QUIESCENT"


@pytest.mark.parametrize("post_timeout_snapshot_fails", [False, True])
def test_agy_timeout_preserves_boundary_and_readonly_reconciliation(
        tmp_path, monkeypatch, post_timeout_snapshot_fails):
    """A hung provider cannot erase the original timeout or authorize its replay."""
    import time
    from ai_commerce.engineering import runner as runner_module

    repo = _repo(tmp_path)
    monkeypatch.setenv("AI_COMMERCE_EF01_AGY_STREAM_PROFILE", "1")

    def blocked_agy(command, *, repo, timeout_seconds, env, profile, progress_path=None):
        (repo / "partial.txt").write_text("untrusted\\n", encoding="utf-8")
        time.sleep(timeout_seconds + 0.15)
        raise subprocess.TimeoutExpired(command, timeout_seconds)

    monkeypatch.setattr(runner_module, "run_agy_stream_profile", blocked_agy)
    original_snapshot = runner_module._snapshot
    calls = [0]

    def read_only_snapshot(*args, **kwargs):
        calls[0] += 1
        if post_timeout_snapshot_fails and calls[0] >= 3:
            raise RuntimeError("SYNTHETIC_POST_TIMEOUT_SNAPSHOT_FAILED")
        return original_snapshot(*args, **kwargs)

    monkeypatch.setattr(runner_module, "_snapshot", read_only_snapshot)
    evidence = tmp_path / "timeout-evidence"
    result = execute_attempt(
        repo=repo, output_dir=evidence, work_id="AGY-timeout-fixture",
        attempt_id="single-invocation", selection=ExecutorSelection(
            "antigravity", "synthetic-model", "high"),
        instruction="No live provider in this fixture",
        verify_argv=[sys.executable, "-c", "assert False"],
        allowed_prefixes=["partial.txt"], timeout_seconds=1,
        action_timeout_seconds=30, max_repair_rounds=0)
    invocation = result["invocations"][0]
    assert result["status"] == "EXECUTION_UNKNOWN"
    assert result["error_code"] == "EXECUTOR_TIMEOUT"
    assert invocation["error_code"] == "EXECUTOR_TIMEOUT"
    assert invocation["replay_authorized"] is False
    assert invocation["verify_completed"] is False
    assert result["repair_rounds_used"] == 0
    assert (evidence / "provider_timeout.json").is_file()
    artifact = evidence / "invocations" / "000" / "timeout.snap.json"
    if post_timeout_snapshot_fails:
        assert invocation["post_timeout_snapshot_status"] == "UNVERIFIED"
        assert invocation["post_timeout_snapshot_error_type"] == "RuntimeError"
        assert not artifact.exists()
    else:
        assert invocation["post_timeout_snapshot_status"] == "OBSERVED_UNTRUSTED"
        observed = json.loads(artifact.read_text(encoding="utf-8"))
        assert observed["quiescence_proven"] is False
        assert observed["changed_files"] == ["partial.txt"]
        assert "untrusted" not in json.dumps(observed)
        assert result["candidate_file_sha256"] == {}


def test_missing_binary_returns_non_pass_and_no_verification(tmp_path):
    repo = _repo(tmp_path)
    o = execute_attempt(repo=repo, output_dir=tmp_path / "evidence", work_id="w", attempt_id="a",
                        selection=ExecutorSelection("codex", "gpt-6", "max"), instruction="something",
                        verify_argv=[sys.executable, "-c", "assert False"], codex_bin="no-such-ef01-binary-9182")
    assert o["status"] == "EXECUTOR_UNAVAILABLE" and o["verify_exit_code"] is None


def test_scope_violation_cannot_pass(tmp_path):
    repo = _repo(tmp_path)
    binary = _fake_binary(tmp_path, "other", "from pathlib import Path\nPath('wrong.txt').write_text('x')\n")
    o = execute_attempt(repo=repo, output_dir=tmp_path / "evidence", work_id="w", attempt_id="a",
                        selection=ExecutorSelection("antigravity", "gemini-x", "medium"), instruction="x",
                        verify_argv=[sys.executable, "-c", "print('success')"],
                        allowed_prefixes=["src"], antigravity_bin=binary)
    # Scope drift does not block pytest; an unconfirmed provider still cannot PASS.
    assert o["status"] == "EXECUTION_UNKNOWN" and o["verify_exit_code"] == 0
    assert o["scope_valid"] is False and o["out_of_scope_files"] == ["wrong.txt"]
    assert o["scope_review_required"] is False


def test_dirty_worktree_rejected(tmp_path):
    repo = _repo(tmp_path)
    (repo / "README.md").write_text("dirty\n")
    with pytest.raises(ValueError, match="WORKTREE_DIRTY"):
        execute_attempt(repo=repo, output_dir=tmp_path / "evidence", work_id="w", attempt_id="a",
                        selection=ExecutorSelection("codex", "m", "high"), instruction="x",
                        verify_argv=[sys.executable, "-c", "pass"])


def test_untrusted_partial_usage_not_fabricated():
    assert _observe_usage(b'{"type":"turn.completed","usage":{"input_tokens":10}}', "codex") is None
    assert _observe_usage(b'not json', "antigravity") is None


def test_antigravity_headless_usage_preserves_real_provider_counters():
    # Exact shape observed in #1114: AGY uses cache_read_tokens, not cached_input_tokens.
    usage = {"input_tokens": 6733358, "output_tokens": 113246,
             "thinking_tokens": 54541, "cache_read_tokens": 4359716,
             "total_tokens": 6846604}
    payload = json.dumps({"status": "SUCCESS", "usage": usage}).encode()
    assert _observe_usage(payload, "antigravity") == {
        "input_tokens": 6733358, "cached_input_tokens": 4359716,
        "cache_read_tokens": 4359716, "output_tokens": 113246,
        "thinking_tokens": 54541, "total_tokens": 6846604}


@pytest.mark.parametrize("alter", [
    {"cache_read_tokens": 11},
    {"cache_read_tokens": True},
    {"thinking_tokens": -1},
    {"thinking_tokens": 4},
    {"total_tokens": 20},
    {"cached_input_tokens": 1},
])
def test_antigravity_usage_rejects_contradictory_or_untrusted_counters(alter):
    usage = {"input_tokens": 10, "output_tokens": 3, "thinking_tokens": 2,
             "cache_read_tokens": 4, "total_tokens": 13}
    usage.update(alter)
    payload = json.dumps({"status": "SUCCESS", "usage": usage}).encode()
    assert _observe_usage(payload, "antigravity") is None


def test_cli_help_and_missing_parameters(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    cmd = [sys.executable, "-m", "ai_commerce.engineering"]
    ok = subprocess.run(cmd + ["--help"], env=env, capture_output=True, text=True)
    bad = subprocess.run(cmd + ["--model", "x"], env=env, capture_output=True, text=True)
    assert ok.returncode == 0 and "--executor" in ok.stdout
    assert bad.returncode != 0


def test_cli_full_path_negative_missing_binary(tmp_path):
    repo = _repo(tmp_path)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Implement one file")
    verify = tmp_path / "verify.json"
    verify.write_text(json.dumps([sys.executable, "-c", "pass"]))
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    cmd = [sys.executable, "-m", "ai_commerce.engineering", "--repo", str(repo),
           "--work-id", "EF01-s", "--attempt-id", "s-1", "--executor", "codex",
           "--model", "gpt-6", "--effort", "max", "--instruction-file", str(prompt),
           "--verify-json", str(verify), "--out-dir", str(tmp_path / "out"),
           "--codex-bin", "definitely-missing-binary-EF"]
    p = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert p.returncode == 1
    assert json.loads(p.stdout)["status"] == "EXECUTOR_UNAVAILABLE"


def test_verify_out_of_scope_mutation_is_failure(tmp_path):
    repo = _repo(tmp_path)
    binary = _fake_binary(tmp_path, "write-good", "from pathlib import Path\nPath('src.txt').write_text('content')\n")
    o = execute_attempt(repo=repo, output_dir=tmp_path / "evidence", work_id="w", attempt_id="a",
                        selection=ExecutorSelection("codex", "m", "max"), instruction="x",
                        verify_argv=[sys.executable, "-c", "from pathlib import Path; Path('bad.txt').write_text('oops')"],
                        allowed_prefixes=["src.txt"], codex_bin=binary)
    assert o["status"] == "SOURCE_DRIFT"
    assert o["verify_exit_code"] == 0
    assert "bad.txt" in o["changed_files"]


def test_cli_accepts_windows_utf8_bom_verify_json(tmp_path):
    repo = _repo(tmp_path)
    prompt = tmp_path / "prompt.txt"
    prompt.write_bytes(b"\xef\xbb\xbfDo a code change")
    verify = tmp_path / "verify.json"
    verify.write_bytes(b"\xef\xbb\xbf" + json.dumps([sys.executable, "-c", "pass"]).encode())
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    cmd = [sys.executable, "-m", "ai_commerce.engineering", "--repo", str(repo),
           "--work-id", "EF01-s", "--attempt-id", "s-1", "--executor", "codex",
           "--model", "gpt-6", "--effort", "max", "--instruction-file", str(prompt),
           "--verify-json", str(verify), "--out-dir", str(tmp_path / "out"),
           "--codex-bin", "definitely-missing-binary-EF"]
    p = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert p.returncode == 1
    assert json.loads(p.stdout)["status"] == "EXECUTOR_UNAVAILABLE"

def test_codex_windows_service_mxc_override_and_unchanged_antigravity(tmp_path):
    codex = ExecutorSelection("codex", "gpt-6.1-sol", "max")
    plain, stdin = command_for(codex, tmp_path, "code change")
    mxc, other_stdin = command_for(codex, tmp_path, "code change", codex_windows_sandbox="mxc")
    assert plain[:2] == ["codex", "exec"]
    assert mxc[:4] == ["codex", "-c", "windows.sandbox=mxc", "exec"]
    assert mxc[4:] == plain[2:]
    assert "--sandbox" in mxc and mxc[mxc.index("--sandbox") + 1] == "workspace-write"
    assert '-c' in mxc and 'model_reasoning_effort="max"' in mxc
    assert stdin == other_stdin == "code change"

    antigravity = ExecutorSelection("antigravity", "gemini-3.8-flash", "medium")
    before, no_stdin = command_for(antigravity, tmp_path, "change")
    after, after_stdin = command_for(antigravity, tmp_path, "change")
    assert before == after and before[0] == "agy" and no_stdin is after_stdin is None
    assert "--mode" in before and before[before.index("--mode") + 1] == "accept-edits"
    assert "windows.sandbox=mxc" not in before
    with pytest.raises(ValueError, match="CODEX_SANDBOX_WITH_NON_CODEX_EXECUTOR"):
        command_for(antigravity, tmp_path, "change", codex_windows_sandbox="mxc")
    with pytest.raises(ValueError, match="UNSUPPORTED_CODEX_WINDOWS_SANDBOX"):
        command_for(codex, tmp_path, "change", codex_windows_sandbox="none")

def test_agy_headless_soft_denial_is_explicit_nonpass(tmp_path):
    repo = _repo(tmp_path)
    mock = _fake_binary(tmp_path, "agy-denied", """import json,sys
print(json.dumps({"status":"SUCCESS","response":"","denied_actions":[{"action":"read_file","display_name":"ReadFile"}]}))
print('jetski: headless read_file permission was auto-denied', file=sys.stderr)
""")
    result = execute_attempt(repo=repo, output_dir=tmp_path / "evidence",
        work_id="EF02-AGY", attempt_id="agy-denied-01",
        selection=ExecutorSelection("antigravity","gemini-3.8-flash","medium"),
        instruction="create one file", verify_argv=[sys.executable,"-c","assert False"],
        antigravity_bin=mock, allowed_prefixes=["tests/"])
    assert result["status"] == "EXECUTOR_PERMISSION_DENIED"
    assert result["error_code"] == "HEADLESS_TOOL_PERMISSION_DENIED"
    assert result["denied_actions"] == ["read_file"]
    assert result["verify_exit_code"] is None
    assert result["changed_files"] == []
    assert result["executor_exit_code"] == 0

def test_agy_headless_denied_actions_are_not_ignored_even_after_write(tmp_path):
    repo = _repo(tmp_path)
    mock = _fake_binary(tmp_path, "agy-partial", """import json
from pathlib import Path
Path('one.txt').write_text('partial')
print(json.dumps({"status":"SUCCESS","denied_actions":[{"action":"command"}]}))
""")
    result = execute_attempt(repo=repo, output_dir=tmp_path / "evidence",
        work_id="EF02-AGY", attempt_id="agy-partial-01",
        selection=ExecutorSelection("antigravity","gemini-3.8-flash","medium"),
        instruction="create one file", verify_argv=[sys.executable,"-c","assert False"],
        antigravity_bin=mock, allowed_prefixes=["one.txt"])
    assert result["status"] == "EXECUTOR_PERMISSION_DENIED"
    assert result["denied_actions"] == ["command"]
    assert result["changed_files"] == ["one.txt"]


def test_real_mock_executor_timeout_is_unknown_and_no_verification(tmp_path):
    """A real OS child timeout is not proof that provider side effects failed."""
    repo = _repo(tmp_path)
    binary = _fake_binary(tmp_path, "mock-sleeping-cli",
                          "import time\ntime.sleep(3)\n")
    outdir = tmp_path / "timeout-evidence"
    result = execute_attempt(
        repo=repo, output_dir=outdir, work_id="M0R-timeout",
        attempt_id="timeout-001",
        selection=ExecutorSelection("codex", "mock-model-no-network", "high"),
        instruction="fixture only", verify_argv=[sys.executable, "-c", "assert False"],
        timeout_seconds=1, codex_bin=binary)
    assert result["status"] == "EXECUTION_UNKNOWN"
    assert result["error_code"] == "EXECUTOR_TIMEOUT"
    assert result["replay_authorized"] is False
    assert result["executor_invoked"] is True
    assert result["verify_exit_code"] is None
    assert result["usage_status"] == "UNKNOWN"
    assert result["cost_status"] == "UNKNOWN"
    assert not (outdir / "provider_return_observed.json").exists()
    assert not (outdir / "verify.stdout.log").exists()
    boundary = json.loads((outdir / "provider_boundary.json").read_text())
    timeout = json.loads((outdir / "provider_timeout.json").read_text())
    assert boundary["stage"] == "BEFORE_EXECUTOR_SUBPROCESS"
    assert boundary["replay_authorized"] is False
    assert timeout["stage"] == "EXECUTOR_TIMEOUT_OBSERVED"
    assert timeout["provider_effects_reconciled"] is False
    assert json.loads((outdir / "engineering_result.json").read_text())["status"] == "EXECUTION_UNKNOWN"


def test_parent_lost_around_provider_boundary_remains_unknown(tmp_path, monkeypatch):
    """Simulate abrupt parent loss; no actual provider or runner crash."""
    from ai_commerce.engineering import runner as ef01_runner

    repo = _repo(tmp_path)
    actual_run = subprocess.run
    def interrupted_run(argv, **kwargs):
        if isinstance(argv, list) and argv and argv[0] == "never-run-codex":
            raise SystemExit("SIMULATED_PARENT_DISAPPEARED_AFTER_BOUNDARY")
        return actual_run(argv, **kwargs)
    monkeypatch.setattr(ef01_runner.subprocess, "run", interrupted_run)
    outdir = tmp_path / "interrupted"
    with pytest.raises(SystemExit, match="SIMULATED_PARENT_DISAPPEARED_AFTER_BOUNDARY"):
        execute_attempt(
            repo=repo, output_dir=outdir, work_id="M0R-interruption",
            attempt_id="interruption-001",
            selection=ExecutorSelection("codex", "fixture-no-model", "max"),
            instruction="do not run", verify_argv=[sys.executable, "-c", "assert False"],
            codex_bin="never-run-codex")
    boundary = json.loads((outdir / "provider_boundary.json").read_text())
    report = json.loads((outdir / "engineering_result.json").read_text())
    assert boundary["status"] == "EXECUTION_UNKNOWN"
    assert boundary["provider_invocation_proven"] is False
    assert boundary["replay_authorized"] is False
    assert report["status"] == "EXECUTION_UNKNOWN"
    assert report["verify_exit_code"] is None
    assert not (outdir / "provider_return_observed.json").exists()



def test_codex_live_event_mirror_streams_before_process_exit(tmp_path):
    """Real Python child, no provider: JSONL is visible while subprocess lives."""
    import threading
    import time
    from ai_commerce.engineering.runner import _run_codex_with_live_event_mirror
    logfile = tmp_path / "codex.events.live.jsonl"
    fake = ("import json,time; print(json.dumps("
            "{'type':'item.started','item':{'type':'command_execution',"
            "'command':'python -V'}}), flush=True); time.sleep(0.8)")
    done = {}
    def execute():
        done["result"] = _run_codex_with_live_event_mirror(
            [sys.executable, "-c", fake], repo=tmp_path, stdin_text=None,
            timeout_seconds=5, live_path=logfile)
    t = threading.Thread(target=execute)
    t.start()
    try:
        deadline = time.monotonic() + 3
        while not logfile.is_file() or "item.started" not in logfile.read_text():
            assert time.monotonic() < deadline, "LIVE_EVENT_NOT_VISIBLE_BEFORE_EXIT"
            time.sleep(0.03)
        assert t.is_alive(), "EVENT_ONLY_VISIBLE_AFTER_EXIT"
    finally:
        t.join(timeout=4)
    assert done["result"].returncode == 0
    assert "command_execution" in done["result"].stdout
    assert logfile.read_text() == done["result"].stdout


def test_codex_live_event_mirror_timeout_cannot_become_pass(tmp_path):
    from ai_commerce.engineering.runner import _run_codex_with_live_event_mirror
    live = tmp_path / "partial.jsonl"
    with pytest.raises(subprocess.TimeoutExpired):
        _run_codex_with_live_event_mirror(
            [sys.executable, "-c",
             "import time; print('{\"type\":\"turn.started\"}', flush=True); time.sleep(4)"],
            repo=tmp_path, stdin_text=None, timeout_seconds=1,
            live_path=live)
    assert "turn.started" in live.read_text()


def test_agy_headless_evidence_scope_registers_only_prepared_directory(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    evidence = tmp_path / "attempt-evidence" / "invocations" / "000"
    evidence.mkdir(parents=True)
    (evidence / "instruction.txt").write_text("trusted task", encoding="utf-8")
    selection = ExecutorSelection("antigravity", "gemini-3.8-flash", "high")

    argv, stdin = command_for(selection, repo, "do scoped task",
                              antigravity_evidence_dir=evidence)
    roots = [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == "--add-dir"]
    assert stdin is None
    assert roots == [str(evidence.resolve()), str(repo)]
    assert "--mode" in argv and argv[argv.index("--mode") + 1] == "accept-edits"
    assert "--dangerously-skip-permissions" not in argv
    assert "--yolo" not in argv

    with pytest.raises(ValueError, match="AGY_EVIDENCE_DIR_NOT_PREPARED"):
        command_for(selection, repo, "task", antigravity_evidence_dir=tmp_path)
    with pytest.raises(FileNotFoundError):
        command_for(selection, repo, "task", antigravity_evidence_dir=tmp_path / "missing")
    with pytest.raises(ValueError, match="AGY_EVIDENCE_WITH_NON_AGY_EXECUTOR"):
        command_for(ExecutorSelection("codex", "gpt-6", "max"), repo, "task",
                    antigravity_evidence_dir=evidence)


def test_agy_ef01_passes_attempt_evidence_scope_to_adapter(tmp_path, monkeypatch):
    import ai_commerce.engineering.runner as runner_module

    repo = _repo(tmp_path)
    binary = _fake_binary(tmp_path, "agy-scope-fake", """import json
from pathlib import Path
Path('changed.txt').write_text('scoped\\n', encoding='utf-8')
print(json.dumps({'status': 'SUCCESS', 'denied_actions': []}))
""")
    real = runner_module.command_for
    seen = []

    def capture(selection, path, instruction, **kwargs):
        mirror = kwargs.get("antigravity_evidence_dir")
        seen.append((selection.executor, mirror, mirror.is_dir() if mirror else None,
                     (mirror / "instruction.txt").is_file() if mirror else None,
                     (mirror / "provider_boundary.json").exists() if mirror else None))
        return real(selection, path, instruction, **kwargs)

    monkeypatch.setattr(runner_module, "command_for", capture)
    outdir = tmp_path / "evidence"
    result = execute_attempt(
        repo=repo, output_dir=outdir, work_id="agy-scope-smoke",
        attempt_id="new-attempt", selection=ExecutorSelection("antigravity", "gemini-test", "high"),
        instruction="create changed.txt", verify_argv=[sys.executable, "-c", "assert True"],
        allowed_prefixes=["changed.txt"], antigravity_bin=binary,
    )
    assert result["status"] == "BUILD_VERIFIED_FOR_SCOPE"
    assert (outdir / "invocations" / "000" / "instruction.txt").is_file()
    assert seen[-1][0] == "antigravity"
    assert seen[-1][2:] == (True, True, False)
    assert outdir not in seen[-1][1].parents
    assert not seen[-1][1].exists()  # disposable mirror removed after CLI return
    assert result["invocations"][0]["agy_input_cleanup"] == "CLEANED"
    assert result["denied_actions"] == []


# Human-selected project soft default: no unapproved within-attempt switch.
from datetime import datetime, timedelta, timezone

from ai_commerce.engineering.model_defaults import resolve_model, observe_result, EF02_POLICY_PATH, STATE_PATH


def _soft_default_repo(tmp_path):
    p = tmp_path / "config" / "engineering" / "model-defaults.v1.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "version": 1, "hard_default": False,
        "preferred": {"executor": "codex", "model": "gpt-6.1-sol", "effort": "max"},
        "fallback": {"executor": "antigravity", "model": "gemini-3.8-flash", "effort": "high"},
        "recovery_probe_cooldown_seconds": 3600,
    }), encoding="utf-8")
    return tmp_path


def _soft_default_report(when, *, status, completed=False, attempt="a"):
    return {
        "executor": "codex", "model": "gpt-6.1-sol", "reasoning_effort": "max",
        "started_at": when.isoformat(), "attempt_id": attempt, "status": status,
        "invocations": [{"executor_invoked": True, "executor_exit_code": 1 if not completed else 0,
                         "status": status, "provider_return_determinate": completed}],
    }


def test_project_soft_default_and_manual_override(tmp_path):
    repo = _soft_default_repo(tmp_path)
    now = datetime(2026, 11, 2, tzinfo=timezone.utc)
    decision = resolve_model(repo, now=now)
    assert decision.as_dict() == {
        "executor": "codex", "model": "gpt-6.1-sol", "effort": "max",
        "selection_source": "PROJECT_SOFT_DEFAULT", "quota_mode": "PREFERRED",
        "retry_after": None,
    }
    other = ExecutorSelection("antigravity", "human-other-model", "medium")
    human = resolve_model(repo, override=other, now=now)
    assert human.selection == other and human.source == "HUMAN_EXPLICIT"
    assert not (repo / STATE_PATH).exists()


def test_quota_fallback_then_recovery_check_then_verified_restoration(tmp_path):
    repo = _soft_default_repo(tmp_path)
    now = datetime(2026, 11, 2, tzinfo=timezone.utc)
    assert observe_result(repo, _soft_default_report(now, status="QUOTA_EXHAUSTED"),
                          now=now) == "QUOTA_FALLBACK_RECORDED"
    fallback = resolve_model(repo, now=now + timedelta(minutes=2))
    assert (fallback.selection.executor, fallback.selection.model, fallback.selection.effort) == (
        "antigravity", "gemini-3.8-flash", "high")
    assert fallback.source == "PROJECT_QUOTA_FALLBACK"
    due = resolve_model(repo, now=now + timedelta(hours=1, minutes=1))
    assert due.source == "PROJECT_CODEX_RECOVERY_CHECK"
    assert due.selection == ExecutorSelection("codex", "gpt-6.1-sol", "max")
    # A test failure *after* a confirmed Codex completion still proves quota is available.
    later = now + timedelta(hours=1, minutes=2)
    assert observe_result(repo, _soft_default_report(
        later, status="VERIFICATION_FAILED", completed=True, attempt="recovered"),
        now=later) == "CODEX_PREFERENCE_RESTORED"
    assert resolve_model(repo, now=later).source == "PROJECT_SOFT_DEFAULT"


def test_recovery_probe_still_quota_switches_future_action_only(tmp_path):
    repo = _soft_default_repo(tmp_path)
    now = datetime(2026, 11, 2, tzinfo=timezone.utc)
    observe_result(repo, _soft_default_report(now, status="QUOTA_EXHAUSTED"), now=now)
    later = now + timedelta(hours=2)
    assert resolve_model(repo, now=later).source == "PROJECT_CODEX_RECOVERY_CHECK"
    observe_result(repo, _soft_default_report(
        later, status="QUOTA_EXHAUSTED", attempt="again"), now=later)
    assert resolve_model(repo, now=later + timedelta(minutes=1)).selection.executor == "antigravity"


@pytest.mark.parametrize("problem", [
    "EXECUTION_UNKNOWN", "MODEL_AT_CAPACITY", "EXECUTOR_PERMISSION_DENIED",
    "MODEL_UNSUPPORTED", "EXECUTOR_FAILED",
])
def test_unverified_or_unrelated_errors_do_not_infer_quota(tmp_path, problem):
    repo = _soft_default_repo(tmp_path)
    now = datetime(2026, 11, 2, tzinfo=timezone.utc)
    assert observe_result(repo, _soft_default_report(now, status=problem),
                          now=now) == "IGNORED_UNPROVEN"
    assert resolve_model(repo, now=now).source == "PROJECT_SOFT_DEFAULT"


def test_missing_provider_process_evidence_does_not_flip(tmp_path):
    repo = _soft_default_repo(tmp_path)
    now = datetime(2026, 11, 2, tzinfo=timezone.utc)
    report = _soft_default_report(now, status="QUOTA_EXHAUSTED")
    report["invocations"][0]["executor_exit_code"] = None
    assert observe_result(repo, report, now=now) == "IGNORED_UNPROVEN"
    assert resolve_model(repo, now=now).selection.executor == "codex"


def test_stale_older_success_does_not_cancel_newer_quota(tmp_path):
    repo = _soft_default_repo(tmp_path)
    now = datetime(2026, 11, 2, tzinfo=timezone.utc)
    observe_result(repo, _soft_default_report(
        now + timedelta(minutes=10), status="QUOTA_EXHAUSTED"), now=now + timedelta(minutes=10))
    result = observe_result(repo, _soft_default_report(
        now, status="BUILD_VERIFIED_FOR_SCOPE", completed=True), now=now + timedelta(minutes=11))
    assert result == "IGNORED_STALE_ATTEMPT"
    assert resolve_model(repo, now=now + timedelta(minutes=11)).selection.executor == "antigravity"


def test_explicit_nonpreferred_human_model_does_not_change_quota_state(tmp_path):
    repo = _soft_default_repo(tmp_path)
    now = datetime(2026, 11, 2, tzinfo=timezone.utc)
    result = _soft_default_report(now, status="QUOTA_EXHAUSTED")
    result["model"] = "human-chosen-codex-model"
    assert observe_result(repo, result, now=now) == "IGNORED_OTHER_SELECTION"
    assert resolve_model(repo, now=now).selection.executor == "codex"


def test_corrupted_policy_state_fails_closed(tmp_path):
    repo = _soft_default_repo(tmp_path)
    state = repo / STATE_PATH
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text('{"mode":"BAD","version":1}', encoding="utf-8")
    with pytest.raises(SelectionError, match="MODEL_DEFAULTS_STATE_INVALID"):
        resolve_model(repo)
    explicit = ExecutorSelection("antigravity", "human", "high")
    assert resolve_model(repo, override=explicit).selection == explicit


def test_project_policy_prefers_neon_xhigh_and_codex_62_high():
    policy_path = (Path(__file__).resolve().parents[1]
                   / "config" / "engineering" / "model-defaults.v1.json")
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    assert policy["hard_default"] is False
    assert policy["preferred"] == {
        "executor": "antigravity", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
    assert policy["fallback"] == {
        "executor": "codex", "model": "gpt-6.2-sol", "effort": "high"}


def test_new_preferred_model_ignores_legacy_or_previous_quota(tmp_path):
    repo = _soft_default_repo(tmp_path)
    now = datetime(2026, 11, 18, tzinfo=timezone.utc)
    observe_result(repo, _soft_default_report(now, status="QUOTA_EXHAUSTED"), now=now)
    assert resolve_model(repo, now=now + timedelta(minutes=1)).selection.executor == "antigravity"

    path = repo / "config" / "engineering" / "model-defaults.v1.json"
    policy = json.loads(path.read_text(encoding="utf-8"))
    policy["preferred"] = {
        "executor": "codex", "model": "gpt-6.3-astra", "effort": "medium"}
    policy["fallback"] = {
        "executor": "antigravity", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
    path.write_text(json.dumps(policy), encoding="utf-8")
    updated = resolve_model(repo, now=now + timedelta(minutes=2))
    assert updated.selection == ExecutorSelection("codex", "gpt-6.3-astra", "medium")
    assert updated.source == "PROJECT_SOFT_DEFAULT"

    # A real quota result for the NEW exact profile is needed to select Neon XHigh.
    quota_report = _soft_default_report(
        now + timedelta(minutes=3), status="QUOTA_EXHAUSTED")
    quota_report["model"] = "gpt-6.3-astra"
    quota_report["reasoning_effort"] = "medium"
    assert observe_result(repo, quota_report, now=now + timedelta(minutes=3)) == (
        "QUOTA_FALLBACK_RECORDED")
    assert resolve_model(repo, now=now + timedelta(minutes=4)).selection == (
        ExecutorSelection("antigravity", "gemini-4-neon-xhigh", "xhigh"))

    # Legacy pre-binding quota state cannot demote the new model either.
    legacy = {
        "version": 1, "mode": "QUOTA_FALLBACK",
        "retry_after": (now + timedelta(hours=2)).isoformat()}
    (repo / STATE_PATH).write_text(json.dumps(legacy), encoding="utf-8")
    assert resolve_model(repo, now=now + timedelta(minutes=5)).selection.executor == "codex"


def test_neon_xhigh_default_quota_fallback_and_verified_recovery(tmp_path):
    repo = _soft_default_repo(tmp_path)
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    observe_result(repo, _soft_default_report(now, status="QUOTA_EXHAUSTED"), now=now)
    policy_path = repo / "config/engineering/model-defaults.v1.json"
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    policy["preferred"] = {"executor": "antigravity", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
    policy["fallback"] = {"executor": "codex", "model": "gpt-6.2-sol", "effort": "high"}
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    primary = ExecutorSelection(**policy["preferred"])
    backup = ExecutorSelection(**policy["fallback"])
    # Previous Codex quota cannot demote the newly selected Gemini profile.
    assert resolve_model(repo, now=now).selection == primary
    override = ExecutorSelection("codex", "human-selected", "medium")
    assert resolve_model(repo, override=override, now=now).selection == override

    quota = _soft_default_report(now + timedelta(minutes=1), status="QUOTA_EXHAUSTED")
    quota.update(executor=primary.executor, model=primary.model, reasoning_effort=primary.effort)
    assert observe_result(repo, quota, now=now + timedelta(minutes=1)) == "QUOTA_FALLBACK_RECORDED"
    on_cooldown = now + timedelta(minutes=2)
    assert resolve_model(repo, now=on_cooldown, lane="ef01").selection == backup
    ef02 = resolve_model(repo, now=on_cooldown, lane="ef02")
    assert ef02.selection == primary and ef02.mode == "QUOTA_HOLD" and ef02.retry_after
    assert resolve_model(repo, override=override, now=on_cooldown).selection == override
    assert resolve_model(repo, override=override, now=on_cooldown, lane="ef02").selection == override
    due = resolve_model(repo, now=now + timedelta(hours=2), lane="ef02")
    assert due.mode == "RECOVERY_DUE"
    assert due.selection == primary and due.source == "PROJECT_ANTIGRAVITY_RECOVERY_CHECK"
    # The cooldown permits a check; it does not fabricate quota recovery.
    assert json.loads((repo / STATE_PATH).read_text())["mode"] == "QUOTA_FALLBACK"
    recovered = _soft_default_report(now + timedelta(hours=2), status="VERIFICATION_FAILED", completed=True)
    recovered.update(executor=primary.executor, model=primary.model, reasoning_effort=primary.effort)
    assert observe_result(repo, recovered, now=now + timedelta(hours=2)) == "ANTIGRAVITY_PREFERENCE_RESTORED"
    assert resolve_model(repo, now=now + timedelta(hours=2)).selection == primary
    assert json.loads((repo / STATE_PATH).read_text())["evidence"] == "DETERMINATE_ANTIGRAVITY_RETURN"


@pytest.mark.parametrize("status", [
    "EXECUTION_UNKNOWN", "MODEL_AT_CAPACITY", "EXECUTOR_PERMISSION_DENIED",
    "MODEL_UNSUPPORTED", "EXECUTOR_FAILED",
])
def test_neon_xhigh_nonquota_failures_do_not_switch_provider(tmp_path, status):
    repo = _soft_default_repo(tmp_path)
    policy_path = repo / "config/engineering/model-defaults.v1.json"
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    policy["preferred"] = {"executor": "antigravity", "model": "gemini-4-neon-xhigh", "effort": "xhigh"}
    policy["fallback"] = {"executor": "codex", "model": "gpt-6.2-sol", "effort": "high"}
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    report = _soft_default_report(now, status=status)
    report.update(executor="antigravity", model="gemini-4-neon-xhigh", reasoning_effort="xhigh")
    assert observe_result(repo, report, now=now) == "IGNORED_UNPROVEN"
    assert resolve_model(repo, now=now).selection == ExecutorSelection(**policy["preferred"])
    # Quota for the wrong effort also cannot trigger a provider switch.
    report.update(status="QUOTA_EXHAUSTED", reasoning_effort="high")
    report["invocations"][0]["status"] = "QUOTA_EXHAUSTED"
    assert observe_result(repo, report, now=now) == "IGNORED_OTHER_SELECTION"


def test_project_default_resolver_cli_does_not_call_executor(tmp_path):
    repo = _soft_default_repo(tmp_path)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    p = subprocess.run([sys.executable, "-m", "ai_commerce.engineering.model_defaults",
                        "--repo", str(repo)], env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    obj = json.loads(p.stdout)
    assert obj["executor"] == "codex" and obj["effort"] == "max"


def test_model_resolver_cli_defaults_to_ef02_with_no_quota_fallback(tmp_path):
    repo = _soft_default_repo(tmp_path)
    now = datetime.now(timezone.utc)
    assert observe_result(repo, _soft_default_report(now, status="QUOTA_EXHAUSTED"),
                          now=now) == "QUOTA_FALLBACK_RECORDED"
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    argv = [sys.executable, "-m", "ai_commerce.engineering.model_defaults", "--repo", str(repo)]
    ef02 = json.loads(subprocess.check_output(argv, env=env, text=True))
    ef01 = json.loads(subprocess.check_output([*argv, "--lane", "ef01"], env=env, text=True))
    assert (ef02["executor"], ef02["quota_mode"]) == ("codex", "QUOTA_HOLD")
    assert (ef01["executor"], ef01["quota_mode"]) == ("antigravity", "QUOTA_FALLBACK")


def test_ef01_cli_prefers_soft_default_but_human_override_wins(tmp_path, monkeypatch):
    from ai_commerce.engineering import cli as efcli
    repo = _soft_default_repo(tmp_path)
    instruction = tmp_path / "instruction.txt"
    verify = tmp_path / "verify.json"
    instruction.write_text("Safe bounded test", encoding="utf-8")
    verify.write_text(json.dumps(["python", "-m", "pytest", "tests/test_ef01.py", "-q"]))
    captured = []

    def fake_execute(**kw):
        captured.append((kw["selection"], kw["selection_source"]))
        return {"work_id": "x", "attempt_id": "a", "executor": kw["selection"].executor,
                "model": kw["selection"].model, "reasoning_effort": kw["selection"].effort,
                "status": "VERIFICATION_FAILED", "error_code": "TEST", "invocations": []}

    monkeypatch.setattr(efcli, "execute_attempt", fake_execute)
    monkeypatch.setattr(efcli, "observe_result", lambda *_: "IGNORED_UNPROVEN")
    args = ["--repo", str(repo), "--work-id", "x", "--attempt-id", "a",
            "--instruction-file", str(instruction), "--verify-json", str(verify),
            "--out-dir", str(tmp_path / "out")]
    assert efcli.main(args) == 1
    assert captured[-1] == (ExecutorSelection("codex", "gpt-6.1-sol", "max"),
                            "PROJECT_SOFT_DEFAULT")
    assert efcli.main(args + ["--executor", "antigravity", "--model", "other",
                              "--effort", "high"]) == 1
    assert captured[-1] == (ExecutorSelection("antigravity", "other", "high"),
                            "HUMAN_EXPLICIT")
    assert efcli.main(args + ["--model", "partial"]) == 2

    now = datetime.now(timezone.utc)
    observe_result(repo, _soft_default_report(now, status="QUOTA_EXHAUSTED"), now=now)
    before = list(captured)
    assert efcli.main(args + ["--registered-only"]) == 2
    assert captured == before
    assert efcli.main(args + ["--registered-only", "--executor", "antigravity",
                              "--model", "other", "--effort", "high"]) == 1
    assert captured[-1] == (ExecutorSelection("antigravity", "other", "high"),
                            "HUMAN_EXPLICIT")


def test_new_crlf_txt_normalized_before_actual_verify(tmp_path):
    """#202: EF01 seals hashes only after Git-clean-stable text is produced."""
    import hashlib

    repo = _repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "config", "core.autocrlf", "true"], check=True)
    (repo / ".gitattributes").write_text("* text=auto\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", ".gitattributes"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "text rules"], check=True)
    fake = _fake_binary(tmp_path, "write-crlf-202", (
        "from pathlib import Path\n"
        "Path('consumer-tests.txt').write_bytes(bytes.fromhex('636f6e73756d65720d0a'))\n"
        "print('{\"type\":\"turn.completed\"}')\n"
    ))
    result = execute_attempt(
        repo=repo, output_dir=tmp_path / "evidence", work_id="EF02-202-regression",
        attempt_id="new-immutable-id", selection=ExecutorSelection("codex", "model", "high"),
        instruction="write text", allowed_prefixes=["consumer-tests.txt"], codex_bin=fake,
        verify_argv=[sys.executable, "-c", (
            "from pathlib import Path; "
            "assert Path('consumer-tests.txt').read_bytes() == bytes.fromhex('636f6e73756d65720a')"
        )],
    )
    assert result["status"] == "BUILD_VERIFIED_FOR_SCOPE"
    assert result["verify_exit_code"] == 0
    normalized = (repo / "consumer-tests.txt").read_bytes()
    assert normalized == b"consumer\n"
    assert result["candidate_file_sha256"]["consumer-tests.txt"] == hashlib.sha256(normalized).hexdigest()
    assert "git_filter_preverify" in result["evidence_files"]
    assert (tmp_path / "evidence" / "git_filter.preverify.json").is_file()


def test_reasoning_adapter_commands_and_no_fallback(tmp_path):
    evidence = tmp_path / "agy-input"
    evidence.mkdir()
    (evidence / "instruction.txt").write_text("analyze", encoding="utf-8")

    # Default engineering argv stays byte-compatible.
    c_eng, c_stdin = command_for(ExecutorSelection("codex", "gpt-6.2-sol", "high"), tmp_path, "edit",
                                 codex_windows_sandbox="mxc")
    assert c_eng[c_eng.index("--sandbox") + 1] == "workspace-write"
    assert c_eng[1:3] == ["-c", "windows.sandbox=mxc"] and c_stdin == "edit"
    a_eng, a_stdin = command_for(ExecutorSelection("antigravity", "gemini-4-neon-high", "high"), tmp_path, "edit")
    assert a_eng[a_eng.index("--mode") + 1] == "accept-edits" and "--sandbox" not in a_eng and a_stdin is None

    # Explicit reasoning mode uses read-only / plan+sandbox without fallback.
    c_rea, c_rstdin = command_for(ExecutorSelection("codex", "gpt-6.2-sol", "high"), tmp_path, "reason",
                                  codex_windows_sandbox="mxc", reasoning_artifact=True)
    assert c_rea[c_rea.index("--sandbox") + 1] == "read-only"
    assert c_rea[1:3] == ["-c", "windows.sandbox=mxc"]
    assert c_rea[c_rea.index("-m") + 1] == "gpt-6.2-sol"
    assert 'model_reasoning_effort="high"' in c_rea and c_rstdin == "reason"

    a_rea, a_rstdin = command_for(ExecutorSelection("antigravity", "gemini-4-neon-high", "high"), tmp_path, "reason",
                                  antigravity_evidence_dir=evidence, reasoning_artifact=True)
    assert a_rstdin is None
    assert a_rea[a_rea.index("--mode") + 1] == "plan"
    assert "--sandbox" in a_rea
    assert "accept-edits" not in a_rea
    assert "--effort" not in a_rea
    assert a_rea[a_rea.index("--model") + 1] == "gemini-4-neon-high"
    roots = [a_rea[i + 1] for i, arg in enumerate(a_rea[:-1]) if arg == "--add-dir"]
    assert roots == [str(evidence.resolve()), str(tmp_path)]

    a_unq, _ = command_for(ExecutorSelection("antigravity", "gemini-4-argon", "medium"), tmp_path, "reason",
                           reasoning_artifact=True)
    assert a_unq[a_unq.index("--effort") + 1] == "medium"
    assert a_unq[a_unq.index("--mode") + 1] == "plan" and "--sandbox" in a_unq

    with pytest.raises(ValueError, match="AGY_MODEL_EFFORT_MISMATCH"):
        command_for(ExecutorSelection("antigravity", "gemini-4-neon-high", "low"), tmp_path, "reason",
                    reasoning_artifact=True)
    with pytest.raises(ValueError, match="UNSUPPORTED_EXECUTION_MODE"):
        command_for(ExecutorSelection("codex", "gpt-6.2-sol", "high"), tmp_path, "reason",
                    reasoning_artifact="yes")  # type: ignore[arg-type]


def test_reasoning_cli_and_runner_reject_invalid_flags(tmp_path):
    from ai_commerce.engineering import cli as efcli

    repo = _repo(tmp_path)
    base = dict(repo=repo, output_dir=tmp_path / "ev0", work_id="w", attempt_id="a",
                selection=ExecutorSelection("codex", "gpt-6.2-sol", "high"),
                instruction="Analyze architecture", verify_argv=[], max_repair_rounds=0,
                reasoning_artifact=True)
    for idx, override in enumerate([
        {"verify_argv": ["python", "-m", "pytest", "tests/test_ef01.py"]},
        {"max_repair_rounds": 1},
        {"allowed_prefixes": ["README.md"]},
        {"minimum_test": True},
        {"registered_only": True},
        {"acceptance_ids": ["EF01.execution"]},
        {"aggregate_sources": ["a" * 40]},
        {"registered_profiles": {"p": ["python", "-m", "pytest", "tests", "-q"]}},
        {"human_full_suite_authorized": True},
    ], start=1):
        with pytest.raises(ValueError):
            execute_attempt(**{**base, "output_dir": tmp_path / f"ev{idx}", **override})

    # Legacy mode without reasoning_artifact still rejects empty verify_argv.
    with pytest.raises(ValueError, match="argv-array verification"):
        execute_attempt(**{**base, "output_dir": tmp_path / "ev_legacy", "reasoning_artifact": False})

    # CLI rejects --reasoning-artifact with default repair rounds (2) or nonempty verify.
    instruction = tmp_path / "instruction.txt"
    instruction.write_text("Reason only", encoding="utf-8")
    verify = tmp_path / "verify.json"
    verify.write_text("[]", encoding="utf-8")
    assert efcli.main([
        "--repo", str(repo), "--work-id", "w", "--attempt-id", "a",
        "--executor", "codex", "--model", "gpt-6.2-sol", "--effort", "high",
        "--instruction-file", str(instruction), "--verify-json", str(verify),
        "--out-dir", str(tmp_path / "cli_bad"), "--reasoning-artifact",
    ]) == 2


@pytest.mark.parametrize("executor", ["codex", "antigravity"])
def test_reasoning_attempt_codex_and_antigravity_end_to_end(tmp_path, monkeypatch, executor, capsys):
    import hashlib
    from ai_commerce.engineering import cli as efcli
    from ai_commerce.engineering import runner as runner_module

    repo = _repo(tmp_path)
    monkeypatch.delenv("AI_COMMERCE_EF01_AGY_STREAM_PROFILE", raising=False)
    monkeypatch.delenv("AI_COMMERCE_EF01_CODEX_STREAM_EVENTS", raising=False)
    captured_commands = []
    real_command_for = runner_module.command_for

    def spy_command_for(selection, path, instruction, **kwargs):
        argv, stdin_val = real_command_for(selection, path, instruction, **kwargs)
        captured_commands.append((argv, stdin_val, instruction, kwargs.get("reasoning_artifact")))
        return argv, stdin_val

    monkeypatch.setattr(runner_module, "command_for", spy_command_for)
    def forbidden_model_state_update(*args, **kwargs):
        raise AssertionError("reasoning must not write model selection state")
    monkeypatch.setattr(efcli, "observe_result", forbidden_model_state_update)
    if executor == "codex":
        code = """import json, sys
_ = sys.stdin.read()
print(json.dumps({'type': 'thread.started', 'thread_id': '00000000-0000-0000-0000-000000000001'}))
print(json.dumps({'type': 'turn.started'}))
print(json.dumps({'type': 'item.completed', 'item': {'id': 'r1', 'type': 'reasoning', 'text': 'internal thought'}}))
print(json.dumps({'type': 'item.completed', 'item': {'id': 'c1', 'type': 'agent_message', 'phase': 'commentary', 'text': 'working note'}}))
print(json.dumps({'type': 'item.completed', 'item': {'id': 'm1', 'type': 'agent_message', 'phase': 'final_answer', 'text': 'Final Codex reasoning conclusion.'}}))
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 42, 'cached_input_tokens': 10, 'output_tokens': 15}}))
"""
        expected_text = "Final Codex reasoning conclusion."
    else:
        code = """import json
print(json.dumps({
    'conversation_id': 'conv-001',
    'status': 'SUCCESS',
    'response': 'Final AGY reasoning conclusion.',
    'num_turns': 1,
    'denied_actions': [],
    'usage': {'input_tokens': 50, 'output_tokens': 20, 'thinking_tokens': 5, 'cache_read_tokens': 12, 'total_tokens': 70},
}))
"""
        expected_text = "Final AGY reasoning conclusion."
    binary = _fake_binary(tmp_path, "mock-reasoning-" + executor, code)
    instruction_file = tmp_path / "instruction.txt"
    instruction_file.write_text("Evaluate architecture tradeoffs read-only.", encoding="utf-8")
    verify_file = tmp_path / "verify.json"
    verify_file.write_text("[]", encoding="utf-8")
    out_dir = tmp_path / "reasoning-evidence"
    bin_flag = "--codex-bin" if executor == "codex" else "--antigravity-bin"
    rc = efcli.main([
        "--repo", str(repo), "--work-id", "BAO-R01:agent-1", "--attempt-id", "att-001",
        "--executor", executor, "--model", "model-x", "--effort", "high",
        "--instruction-file", str(instruction_file), "--verify-json", str(verify_file),
        "--out-dir", str(out_dir), "--max-repair-rounds", "0",
        bin_flag, binary, "--reasoning-artifact",
    ])
    assert rc == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["model_state_event"] == "NOT_RECORDED_READ_ONLY_REASONING"
    result = json.loads((out_dir / "engineering_result.json").read_text(encoding="utf-8"))
    assert result["status"] == "REASONING_READY"
    assert result["delivery"] == "REASONING_ARTIFACT"
    assert result["git_delivery"] == "REASONING_ARTIFACT_READ_ONLY_NO_CANDIDATE"
    assert result["sandbox_policy"] == ("read-only" if executor == "codex" else "plan+sandbox")
    assert result["verify_completed"] is False and result["verify_exit_code"] is None
    assert result["changed_files"] == [] and result["repair_rounds_used"] == 0 and result["invocation_count"] == 1
    assert result["provider_return_determinate"] is True

    last_argv, last_stdin, sent_prompt, flag = captured_commands[-1]
    assert flag is True
    if executor == "codex":
        assert last_argv[last_argv.index("--sandbox") + 1] == "read-only"
        assert last_stdin == sent_prompt
    else:
        assert last_argv[last_argv.index("--mode") + 1] == "plan" and "--sandbox" in last_argv
        assert last_stdin is None
    assert "AI COMMERCE READ-ONLY REASONING EXECUTION BRIEF V1" in sent_prompt
    assert "AI COMMERCE FOCUSED EXECUTION BRIEF V1" not in sent_prompt
    assert "Edit ordinary allowed worktree files only" not in sent_prompt

    output_path = out_dir / result["reasoning_output_file"]
    assert output_path.read_text(encoding="utf-8") == expected_text
    assert "internal thought" not in output_path.read_text(encoding="utf-8")
    assert "working note" not in output_path.read_text(encoding="utf-8")
    expected_sha = hashlib.sha256(expected_text.encode("utf-8")).hexdigest()
    assert result["reasoning_output_sha256"] == expected_sha
    assert result["reasoning_output_bytes"] == len(expected_text.encode("utf-8"))

    receipt = result["reasoning_receipt"]
    assert receipt["kind"] == "AI_COMMERCE_EF01_REASONING_RECEIPT"
    assert receipt["authority"] == "EXECUTION_AND_RESULT_INTEGRITY_ONLY"
    assert receipt["source_unchanged"] is True and receipt["replay_authorized"] is False
    assert receipt["model_state_sha256_before"] is None
    assert receipt["model_state_sha256_after"] is None
    assert receipt["requested_selector"] == {"executor": executor, "model": "model-x", "effort": "high"}
    assert receipt["observed_selector"]["status"] == "UNVERIFIED"
    assert receipt["observed_selector"]["model"] == "UNVERIFIED"
    assert receipt["observed_selector"]["effort"] == "UNVERIFIED"
    assert receipt["observed_selector"]["model_attested"] is False
    assert receipt["output"]["sha256"] == expected_sha
    assert receipt["output"]["size_bytes"] == len(expected_text.encode("utf-8"))
    assert receipt["transport"]["raw_stdout_sha256"] == result["evidence_sha256"]["executor_stdout"]
    assert receipt["transport"]["terminal_event_sha256"] == result["evidence_sha256"]["reasoning_terminal"]
    assert (out_dir / result["evidence_files"]["reasoning_receipt"]).is_file()


@pytest.mark.parametrize("executor", ["codex", "antigravity"])
@pytest.mark.parametrize("invalid_utf8", [False, True])
def test_reasoning_transport_preserves_exact_bytes(tmp_path, monkeypatch, executor, invalid_utf8):
    import hashlib

    # Source engineering stream opt-ins must not transform reasoning transport.
    monkeypatch.setenv("AI_COMMERCE_EF01_AGY_STREAM_PROFILE", "1")
    monkeypatch.setenv("AI_COMMERCE_EF01_CODEX_STREAM_EVENTS", "1")
    repo = _repo(tmp_path)
    if executor == "codex":
        raw = (b'{"type":"item.completed","item":{"id":"m1","type":"agent_message",'
               b'"phase":"final_answer","text":"result"}}\r\n'
               b'{"type":"turn.completed"}\r\n')
    else:
        raw = b'{"status":"SUCCESS","response":"result","num_turns":1}\r\n'
    if invalid_utf8:
        raw = raw.replace(b"result", b"res\xffult")
    err = b"diagnostic\r\n"
    binary = _fake_binary(tmp_path, "raw-reasoning", (
        "import sys\n"
        f"sys.stdout.buffer.write({raw!r})\n"
        f"sys.stderr.buffer.write({err!r})\n"
    ))
    result = execute_attempt(
        repo=repo, output_dir=tmp_path / "ev", work_id="raw", attempt_id="raw-1",
        selection=ExecutorSelection(executor, "model-x", "high"),
        instruction="Read only", verify_argv=[], max_repair_rounds=0,
        reasoning_artifact=True,
        **{"codex_bin" if executor == "codex" else "antigravity_bin": binary},
    )
    for key, expected in (("executor_stdout", raw), ("executor_stderr", err)):
        assert (tmp_path / "ev" / result["evidence_files"][key]).read_bytes() == expected
        assert result["evidence_sha256"][key] == hashlib.sha256(expected).hexdigest()
    if invalid_utf8:
        assert result["status"] == "EXECUTION_UNKNOWN"
        assert result["error_code"] == "REASONING_TRANSPORT_NON_UTF8"
        assert "reasoning_receipt" not in result
        assert result["replay_authorized"] is False
    else:
        assert result["status"] == "REASONING_READY"
        assert result["reasoning_receipt"]["transport"]["raw_stdout_sha256"] == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("case,executor,expected_status,expected_code", [
    ("source_mutation", "codex", "SCOPE_VIOLATION", "REASONING_SOURCE_MUTATED"),
    ("missing_terminal", "codex", "EXECUTION_UNKNOWN", "REASONING_TERMINAL_MISSING"),
    ("partial_json", "codex", "EXECUTION_UNKNOWN", "REASONING_TERMINAL_INVALID"),
    ("plain_stdout", "codex", "EXECUTION_UNKNOWN", "REASONING_TERMINAL_INVALID"),
    ("reasoning_only", "codex", "EXECUTION_UNKNOWN", "REASONING_ASSISTANT_MESSAGE_MISSING"),
    ("ambiguous_messages", "codex", "EXECUTION_UNKNOWN", "REASONING_ASSISTANT_MESSAGE_AMBIGUOUS"),
    ("empty_response", "antigravity", "EXECUTION_UNKNOWN", "REASONING_OUTPUT_EMPTY_OR_INVALID"),
    ("selector_mismatch", "antigravity", "EXECUTION_UNKNOWN", "REASONING_SELECTOR_MISMATCH"),
    ("disallowed_file_change", "codex", "EXECUTOR_DISALLOWED_TOOL", "REASONING_DISALLOWED_TOOL_ACTION"),
    ("disallowed_pytest", "codex", "EXECUTOR_DISALLOWED_TOOL", "REASONING_DISALLOWED_TOOL_ACTION"),
    ("capability_unsupported", "antigravity", "EXECUTOR_CAPABILITY_UNSUPPORTED", "REASONING_CLI_CAPABILITY_UNSUPPORTED"),
    ("nonzero_exit", "codex", "EXECUTOR_FAILED", "EXECUTOR_NONZERO"),
    ("timeout", "codex", "EXECUTION_UNKNOWN", "EXECUTOR_TIMEOUT"),
])
def test_reasoning_attempt_rejects_failure_and_integrity_violations(
        tmp_path, monkeypatch, case, executor, expected_status, expected_code):
    monkeypatch.delenv("AI_COMMERCE_EF01_AGY_STREAM_PROFILE", raising=False)
    monkeypatch.delenv("AI_COMMERCE_EF01_CODEX_STREAM_EVENTS", raising=False)
    repo = _repo(tmp_path)
    scripts = {
        "source_mutation": (
            "import json; from pathlib import Path\n"
            "Path('README.md').write_text('mutated\\n', encoding='utf-8')\n"
            "print(json.dumps({'type':'item.completed','item':{'id':'m1','type':'agent_message','text':'done'}}))\n"
            "print(json.dumps({'type':'turn.completed'}))\n"
        ),
        "missing_terminal": (
            "import json\n"
            "print(json.dumps({'type':'item.completed','item':{'id':'m1','type':'agent_message','text':'partial'}}))\n"
        ),
        "partial_json": "print('{\"type\":\"turn.completed\"')\n",
        "plain_stdout": "print('Here is plain unframed assistant text')\n",
        "reasoning_only": (
            "import json\n"
            "print(json.dumps({'type':'item.completed','item':{'id':'r1','type':'reasoning','text':'only thoughts'}}))\n"
            "print(json.dumps({'type':'turn.completed'}))\n"
        ),
        "ambiguous_messages": (
            "import json\n"
            "print(json.dumps({'type':'item.completed','item':{'id':'m1','type':'agent_message','text':'first'}}))\n"
            "print(json.dumps({'type':'item.completed','item':{'id':'m2','type':'agent_message','text':'second'}}))\n"
            "print(json.dumps({'type':'turn.completed'}))\n"
        ),
        "empty_response": "import json; print(json.dumps({'status':'SUCCESS','response':'   ','num_turns':1}))\n",
        "selector_mismatch": "import json; print(json.dumps({'status':'SUCCESS','model':'other-model','response':'ok','num_turns':1}))\n",
        "disallowed_file_change": (
            "import json\n"
            "print(json.dumps({'type':'item.completed','item':{'id':'f1','type':'file_change','status':'completed'}}))\n"
            "print(json.dumps({'type':'item.completed','item':{'id':'m1','type':'agent_message','text':'ok'}}))\n"
            "print(json.dumps({'type':'turn.completed'}))\n"
        ),
        "disallowed_pytest": (
            "import json\n"
            "print(json.dumps({'type':'item.completed','item':{'id':'c1','type':'command_execution','command':'python -m pytest tests/test_ef01.py','exit_code':0}}))\n"
            "print(json.dumps({'type':'item.completed','item':{'id':'m1','type':'agent_message','text':'ok'}}))\n"
            "print(json.dumps({'type':'turn.completed'}))\n"
        ),
        "capability_unsupported": "import sys; print(\"unknown option '--sandbox'\", file=sys.stderr); sys.exit(1)\n",
        "nonzero_exit": "import sys; print('boom', file=sys.stderr); sys.exit(1)\n",
        "timeout": "import time; time.sleep(3)\n",
    }
    binary = _fake_binary(tmp_path, "mock-" + case, scripts[case])
    kwargs = {"codex_bin" if executor == "codex" else "antigravity_bin": binary}
    result = execute_attempt(
        repo=repo, output_dir=tmp_path / "ev", work_id="w", attempt_id="a-" + case,
        selection=ExecutorSelection(executor, "model-x", "high"),
        instruction="Analyze read-only", verify_argv=[], max_repair_rounds=0,
        timeout_seconds=1 if case == "timeout" else 30,
        action_timeout_seconds=30, reasoning_artifact=True, **kwargs,
    )
    assert result["status"] == expected_status
    assert result["error_code"] == expected_code
    assert result["invocation_count"] == 1
    assert result["repair_rounds_used"] == 0
    assert result["verify_completed"] is False
    assert result["replay_authorized"] is False
    assert "reasoning_receipt" not in result


def test_reasoning_attempt_preserves_unknown_usage_and_matched_transport_selector(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_COMMERCE_EF01_AGY_STREAM_PROFILE", raising=False)
    repo = _repo(tmp_path)
    binary = _fake_binary(tmp_path, "mock-agy-observed", """import json
print(json.dumps({'status': 'SUCCESS', 'model': 'gemini-4-neon-high', 'response': 'Verified transport model match.'}))
""")
    result = execute_attempt(
        repo=repo, output_dir=tmp_path / "ev", work_id="w", attempt_id="att-u",
        selection=ExecutorSelection("antigravity", "gemini-4-neon-high", "high"),
        instruction="Reason only", verify_argv=[], max_repair_rounds=0,
        antigravity_bin=binary, reasoning_artifact=True,
    )
    assert result["status"] == "REASONING_READY"
    assert result["usage"] is None and result["usage_status"] == "UNKNOWN"
    assert result["cost"] is None and result["cost_status"] == "UNKNOWN"
    obs = result["reasoning_receipt"]["observed_selector"]
    assert obs["model"] == "gemini-4-neon-high"
    assert obs["effort"] == "UNVERIFIED"
    assert obs["status"] == "PARTIAL_UNVERIFIED"
    assert obs["model_attested"] is False


@pytest.mark.parametrize("executor,raw", [
    ("codex", b'{"type":"item.completed","item":{"type":"agent_message","text":"first","text":"last"}}\n{"type":"turn.completed"}'),
    ("codex", b'{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n{"type":"turn.completed","usage":{"input_tokens":NaN}}'),
    ("antigravity", b'{"status":"ERROR","status":"SUCCESS","response":"ok"}'),
    ("antigravity", b'{"status":"SUCCESS","response":"ok","usage":{"total_tokens":Infinity}}'),
    ("antigravity", b'{"status":"SUCCESS","response":"ok","usage":{"total_tokens":1e999}}'),
])
def test_reasoning_terminal_rejects_ambiguous_json(executor, raw):
    from ai_commerce.engineering.runner import extract_reasoning_terminal
    value, status, error = extract_reasoning_terminal(
        raw, executor=executor, selection=ExecutorSelection(executor, "model-x", "high"))
    assert value is None and status == "EXECUTION_UNKNOWN"
    assert error == "REASONING_TERMINAL_INVALID"


@pytest.mark.parametrize("existing,mutate", [(False, True), (True, True), (True, False)])
def test_reasoning_model_state_custody(tmp_path, monkeypatch, existing, mutate):
    from ai_commerce.engineering.model_defaults import STATE_PATH
    from ai_commerce.engineering.runner import _reasoning_model_state_sha256
    monkeypatch.delenv("AI_COMMERCE_EF01_CODEX_STREAM_EVENTS", raising=False)
    repo = _repo(tmp_path)
    # Keep this file Git-ignored as in the real checkout.
    (repo / ".git" / "info" / "exclude").write_text(".local/\n", encoding="utf-8")
    state = repo / STATE_PATH
    if existing:
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_bytes(b'{"version":1,"mode":"PREFERRED"}')
    before = _reasoning_model_state_sha256(repo)
    script = "import json, sys; from pathlib import Path\n_ = sys.stdin.read()\n"
    if mutate:
        script += ("p = Path('.local/engineering/model-defaults-state.v1.json')\n"
                   "p.parent.mkdir(parents=True, exist_ok=True)\n"
                   "p.write_bytes(b'changed')\n")
    script += ("print(json.dumps({'type':'item.completed','item':{'id':'m1','type':'agent_message','text':'ok'}}))\n"
               "print(json.dumps({'type':'turn.completed'}))\n")
    binary = _fake_binary(tmp_path, "mock-state", script)
    result = execute_attempt(
        repo=repo, output_dir=tmp_path / "state-ev", work_id="w", attempt_id="a",
        selection=ExecutorSelection("codex", "model-x", "high"), instruction="Read only",
        verify_argv=[], max_repair_rounds=0, reasoning_artifact=True, codex_bin=binary)
    if mutate:
        assert result["status"] == "SCOPE_VIOLATION"
        assert result["error_code"] == "REASONING_MODEL_STATE_MUTATED"
        assert "reasoning_receipt" not in result
    else:
        assert result["status"] == "REASONING_READY"
        assert result["reasoning_receipt"]["model_state_sha256_before"] == before
        assert result["reasoning_receipt"]["model_state_sha256_after"] == before


def test_lane_specific_ef02_default_does_not_change_ef01_or_an_explicit_override(tmp_path):
    repo = _soft_default_repo(tmp_path)
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    shared_path = repo / "config/engineering/model-defaults.v1.json"
    shared_bytes = shared_path.read_bytes()
    policy = json.loads(shared_bytes)
    shared = ExecutorSelection(**policy["preferred"])
    backup = ExecutorSelection(**policy["fallback"])
    high = ExecutorSelection("antigravity", "gemini-4-neon-high", "high")
    explicit = ExecutorSelection("antigravity", "claude-sonnet-5-5-medium", "medium")
    lane_path = repo / EF02_POLICY_PATH

    assert resolve_model(repo, now=now, lane="ef02").selection == shared
    lane_policy = {"version": 1, "preferred": {"executor": high.executor, "model": high.model,
                                               "effort": high.effort}}
    lane_path.write_text(json.dumps(lane_policy), encoding="utf-8")
    assert resolve_model(repo, now=now, lane="ef01").selection == shared
    assert resolve_model(repo, now=now, lane="ef02").selection == high
    assert resolve_model(repo, now=now, lane="ef02", override=explicit).selection == explicit

    quota = _soft_default_report(now, status="QUOTA_EXHAUSTED")
    quota.update(executor=shared.executor, model=shared.model, reasoning_effort=shared.effort)
    assert observe_result(repo, quota, now=now) == "QUOTA_FALLBACK_RECORDED"
    assert resolve_model(repo, now=now, lane="ef01").selection == backup
    assert resolve_model(repo, now=now, lane="ef02").selection == high
    assert shared_path.read_bytes() == shared_bytes

    for bad in ({**lane_policy, "version": True}, {**lane_policy, "unexpected": True},
                {**lane_policy, "preferred": {**lane_policy["preferred"], "model": "?"}}):
        lane_path.write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(SelectionError, match="EF02_MODEL_DEFAULT_POLICY_INVALID"):
            resolve_model(repo, now=now, lane="ef02")
        assert resolve_model(repo, now=now, lane="ef01").selection == backup
        assert resolve_model(repo, now=now, lane="ef02", override=explicit).selection == explicit
