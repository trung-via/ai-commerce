"""M04 acceptance on real M01/M02/M03 APIs; all fixtures are synthetic/offline."""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
from ai_commerce.opportunity.audience import AudienceLedger, signal_evidence_ref
from ai_commerce.opportunity.core.models import digest
from ai_commerce.opportunity.core.schemas import SOURCE_STATUS
from ai_commerce.opportunity.proposals import (
    ProposalError, propose_opportunities, schema, validate_proposal,
)
from ai_commerce.opportunity.proposals.schemas import MAX_INSIGHTS, MAX_SERIES
from ai_commerce.opportunity.signals import SignalLedger
from ai_commerce.opportunity.trends import TrendRule, build_series, evaluate_trend, validate_series

AS_OF = "2026-10-29T12:00:00Z"


def research_task(profile="codex-cli", stage="OPPORTUNITY_ASSESSMENT", **selector):
    from ai_commerce.opportunity import make_ai_research_task
    return make_ai_research_task(stage=stage, sources=[{"ref": "sha256:" + "a" * 64, "sha256": "a" * 64}],
                                source_sha="b" * 40, provider=profile, context={"synthetic": True}, **selector)


def research_capability(task):
    selector = task["provider"]
    executable = "codex" if selector["profile"] == "codex-cli" else "antigravity"
    return {"argv": [executable, "exec", "--model", selector["model"], "--effort", selector["effort"]],
            "model": selector["model"], "effort": selector["effort"],
            "structured_json_stdio": True, "read_only": True, "no_tools": True}


def research_output(task, **changes):
    value = {"schema_version": "A10AIResearchOutput.v1", "task_id": task["task_id"], "task_sha256": digest(task),
             "provider": task["provider"], "reported_model": task["provider"]["model"],
             "reported_effort": task["provider"]["effort"], "status": "OK", "effects": [],
             "claims": [{"kind": "MODEL_INFERENCE", "origin": "MODEL", "text": "SYNTHETIC creative interpretation.",
                         "citations": task["sources"]}]}
    value.update(changes)
    return canonical_bytes(value)


@pytest.mark.parametrize("profile,model", [("codex-cli", "gpt-6.1-sol"), ("antigravity-cli", "gemini-4-hydrogen-xhigh")])
def test_ai_provider_exact_selection_uses_only_fake_subprocess(profile, model):
    from types import SimpleNamespace
    from ai_commerce.opportunity import run_ai_research, validate_ai_research_receipt
    task = research_task(profile)
    seen = []

    def fake(argv, **kwargs):
        seen.append((argv, kwargs))
        packet = json.loads(kwargs["input"])
        assert packet["task"] == task and packet["send_performed"] is False
        return SimpleNamespace(stdout=research_output(task), returncode=0)

    receipt = run_ai_research(task, permissions=["AI_RESEARCH"], capability=research_capability(task), runner=fake)
    assert len(seen) == 1 and model in seen[0][0]
    assert seen[0][1]["shell"] is False and seen[0][1]["timeout"] == 60
    assert receipt["status"] == "OK" and receipt["reported_model"] == model and receipt["reported_effort"] == "xhigh"
    assert [c["kind"] for c in receipt["claims"]] == ["OBSERVED_EVIDENCE", "MODEL_INFERENCE"]
    assert validate_ai_research_receipt(receipt, task) == receipt


def test_ai_permissions_capabilities_and_attended_handoff_never_fallback():
    from ai_commerce.opportunity import ai_handoff_packet, ai_provider_profile, run_ai_research
    from ai_commerce.opportunity.core.models import OpportunityError
    def forbidden(*args, **kwargs):
        raise AssertionError("Unexpected provider process")
    task = research_task()
    assert run_ai_research(task, runner=forbidden)["reason"] == "PERMISSION_DENIED"
    assert run_ai_research(task, permissions=["AI_RESEARCH"], runner=forbidden)["status"] == "UNSUPPORTED"
    bad = research_capability(task)
    bad["model"] = "another-model"
    assert run_ai_research(task, permissions=["AI_RESEARCH"], capability=bad, runner=forbidden)["status"] == "UNSUPPORTED"
    attended = research_task("chatgpt-attended")
    assert run_ai_research(attended, permissions=["AI_RESEARCH"], runner=forbidden)["status"] == "NEEDS_HUMAN"
    assert ai_handoff_packet(attended)["send_performed"] is False
    with pytest.raises(OpportunityError, match="AI_PROVIDER_UNSUPPORTED"):
        ai_provider_profile("implicit-default")


@pytest.mark.parametrize("change", ["observation", "rights", "effect", "citation", "model", "effort", "quota-with-claims", "duplicate-json"])
def test_ai_output_cannot_promote_provenance_or_authorize_effects(change):
    from ai_commerce.opportunity import parse_ai_research_output
    task = research_task()
    value = json.loads(research_output(task))
    if change == "observation":
        value["claims"][0]["kind"] = "OBSERVED_EVIDENCE"
    elif change == "rights":
        value["rights_status"] = "VERIFIED"
    elif change == "effect":
        value["effects"] = ["PUBLISH"]
    elif change == "citation":
        value["claims"][0]["citations"][0]["sha256"] = "c" * 64
    elif change == "model":
        value["reported_model"] = "fallback-model"
    elif change == "effort":
        value["reported_effort"] = "medium"
    elif change == "quota-with-claims":
        value["status"] = "QUOTA"
    raw = canonical_bytes(value) if change != "duplicate-json" else b'{"task_id":"one","task_id":"two"}'
    receipt = parse_ai_research_output(task, raw, effect="PROCESS_INVOKED")
    assert receipt["status"] == "UNKNOWN_EFFECT" and receipt["effect"] == "UNKNOWN"
    assert all(c["origin"] == "LOCAL_SNAPSHOT" for c in receipt["claims"])
    assert receipt["raw_output_sha256"] == sha256_bytes(raw)


@pytest.mark.parametrize("status", ["UNSUPPORTED", "NEEDS_HUMAN", "QUOTA", "FAILED", "UNKNOWN_EFFECT"])
def test_ai_non_success_is_typed_and_has_no_machine_claims(status):
    from ai_commerce.opportunity import parse_ai_research_output
    task = research_task()
    receipt = parse_ai_research_output(task, research_output(task, status=status, claims=[]), effect="PROCESS_INVOKED")
    assert receipt["status"] == status and len(receipt["claims"]) == len(task["sources"])


def test_ai_ambiguous_process_returns_once_without_retry():
    import subprocess
    from ai_commerce.opportunity import run_ai_research
    task, calls = research_task(), []
    def fake(argv, **kwargs):
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv, 60)
    receipt = run_ai_research(task, permissions=["AI_RESEARCH"], capability=research_capability(task), runner=fake)
    assert len(calls) == 1 and receipt["status"] == "UNKNOWN_EFFECT"


@pytest.mark.parametrize("stage", ["SIGNAL_RESEARCH", "AUDIENCE_DRAFT", "OPPORTUNITY_ASSESSMENT"])
def test_ai_task_version_effects_identity_and_receipt_are_strict(stage):
    from ai_commerce.opportunity import run_ai_research, validate_ai_research_task, validate_ai_research_receipt
    from ai_commerce.opportunity.core.models import OpportunityError
    task = research_task(stage=stage)
    original = deepcopy(task)
    receipt = run_ai_research(task)
    assert task == original and validate_ai_research_task(task) == task
    bad = deepcopy(task)
    bad["allowed_effects"] = ["PUBLISH"]
    bad["task_id"] = "aitask-" + digest({k: v for k, v in bad.items() if k != "task_id"})
    with pytest.raises(OpportunityError, match="AI_EFFECT_NOT_ALLOWED"):
        validate_ai_research_task(bad)
    bad_receipt = deepcopy(receipt)
    bad_receipt["source_sha"] = "c" * 40
    with pytest.raises(OpportunityError, match="AI_RECEIPT_BINDING_MISMATCH"):
        validate_ai_research_receipt(bad_receipt, task)


@pytest.mark.parametrize("failure,status", [("missing", "UNSUPPORTED"), ("denied", "FAILED"), ("nonzero", "UNKNOWN_EFFECT")])
def test_ai_process_failures_do_not_fallback(failure, status):
    from types import SimpleNamespace
    from ai_commerce.opportunity import run_ai_research
    task, calls = research_task(), []
    def fake(argv, **kwargs):
        calls.append(argv)
        if failure == "missing":
            raise FileNotFoundError
        if failure == "denied":
            raise PermissionError
        return SimpleNamespace(returncode=1, stdout=research_output(task))
    receipt = run_ai_research(task, permissions=["AI_RESEARCH"], capability=research_capability(task), runner=fake)
    assert receipt["status"] == status and len(calls) == 1


def test_real_ai_process_requires_exact_installed_authentication_probe(monkeypatch):
    from ai_commerce.opportunity import run_ai_research
    def forbidden(*args, **kwargs):
        raise AssertionError("Unprobed CLI must not start")
    monkeypatch.setattr(subprocess, "run", forbidden)
    task = research_task()
    receipt = run_ai_research(task, permissions=["AI_RESEARCH"], capability=research_capability(task))
    assert receipt["status"] == "UNSUPPORTED"
    assert receipt["reason"] == "INSTALLED_CAPABILITY_OR_AUTHENTICATION_UNAVAILABLE"
    assert receipt["effect"] == "NOT_ATTEMPTED" and receipt["execution"] is None


def test_legacy_arbitrary_probe_capability_is_inert(monkeypatch):
    from ai_commerce.opportunity import run_ai_research

    def forbidden(*args, **kwargs):
        raise AssertionError("Legacy capability cannot run probes or inference")

    monkeypatch.setattr(subprocess, "run", forbidden)
    task = research_task()
    capability = research_capability(task)
    capability["installed_probe"] = {
        "executable_sha256": "a" * 64,
        "capability": {"argv": ["codex", "exec", "injected"], "stdout_sha256": "b" * 64},
        "authentication": {"argv": ["codex", "login", "status"], "stdout_sha256": "c" * 64},
    }
    receipt = run_ai_research(task, permissions=["AI_RESEARCH"], capability=capability, before_invoke=forbidden)
    assert receipt["status"] == "UNSUPPORTED" and receipt["effect"] == "NOT_ATTEMPTED"
    assert receipt["execution"] is None


@pytest.mark.parametrize("profile,model", [("codex-cli", "gpt-6.2-sol"), ("antigravity-cli", "gemini-4-hydrogen")])
def test_ai_operator_selector_is_explicit_and_content_addressed(profile, model):
    from ai_commerce.opportunity import SignalValidationError, ai_provider_profile, validate_ai_research_task

    historical = research_task(profile)
    explicit = research_task(profile, model=model, effort="high")
    assert historical["provider"] == ai_provider_profile(profile)
    assert historical == research_task(profile, model=historical["provider"]["model"], effort="xhigh")
    assert explicit["provider"] == {"profile": profile, "model": model, "effort": "high"}
    assert historical["task_id"] != explicit["task_id"]
    changed = deepcopy(explicit)
    changed["provider"]["effort"] = "low"
    with pytest.raises(SignalValidationError, match="AI_TASK_ID_MISMATCH"):
        validate_ai_research_task(changed)
    for invalid in ({"model": "--config", "effort": "high"}, {"model": model, "effort": "high\nfoo"},
                    {"model": model}, {"effort": "high"}):
        with pytest.raises(SignalValidationError, match="AI_SELECTOR_INVALID"):
            research_task(profile, **invalid)


@pytest.fixture
def native_codex(tmp_path):
    from ai_commerce.opportunity import NATIVE_CODEX_TRANSPORT, codex_research_argv

    tmp_path = tmp_path.resolve()
    executable = tmp_path / "codex.exe"
    executable.write_bytes(b"SYNTHETIC, never an executable")
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "auth.json").write_bytes(b"SYNTHETIC, never read as credentials")
    task = research_task(model="synthetic-research-model", effort="medium")
    argv = codex_research_argv(str(executable), model=task["provider"]["model"], effort=task["provider"]["effort"])
    help_bytes = " ".join(argv[1:]).encode()
    version = "0.170.0"
    catalog = {"client_version": version, "models": [{"slug": task["provider"]["model"],
               "supported_reasoning_levels": [{"effort": task["provider"]["effort"]}]}]}
    catalog_path = home / "models_cache.json"
    catalog_path.write_bytes(canonical_bytes(catalog))
    cap = {"transport": NATIVE_CODEX_TRANSPORT, "argv": argv, "model": task["provider"]["model"],
           "effort": task["provider"]["effort"], "boundary": "WINDOWS_JOB_READ_ONLY_V1",
           "host_verification_sha256": sha256_bytes(b"SYNTHETIC host review"),
           "executable_sha256": sha256_bytes(executable.read_bytes()), "version": version,
           "help_sha256": sha256_bytes(help_bytes), "model_catalog_sha256": sha256_bytes(catalog_path.read_bytes()),
           "codex_home": str(home)}
    return task, cap, help_bytes, catalog_path


@pytest.mark.parametrize("fault,reason", [("wrong-provider", "NATIVE_PROVIDER_UNSUPPORTED"),
                                         ("selector-mismatch", "AI_CAPABILITY_SELECTOR")])
def test_native_codex_grant_cannot_attach_to_another_task(native_codex, fault, reason):
    from ai_commerce.opportunity import run_ai_research

    task, cap, _, _ = native_codex
    if fault == "wrong-provider":
        task = research_task("antigravity-cli", model=cap["model"], effort=cap["effort"])
    else:
        task = research_task(model=cap["model"], effort="low")

    def forbidden(*args, **kwargs):
        raise AssertionError("Mismatched capability cannot reach the runner or journal")

    receipt = run_ai_research(task, permissions=["AI_RESEARCH"], capability=cap, runner=forbidden,
                              before_invoke=forbidden)
    assert (receipt["status"], receipt["reason"], receipt["effect"]) == ("UNSUPPORTED", reason, "NOT_ATTEMPTED")


@pytest.mark.parametrize("fault,probe_count", [
    (None, 2), ("quota", 2), ("model-unavailable", 2), ("effort-unsupported", 2),
    ("provider-unavailable", 2), ("expired-auth", 2),
    ("flag", 0), ("binary", 0), ("no-cache", 2), ("catalog-version", 2),
    ("different-version", 2), ("prerelease", 2), ("unknown-version", 2), ("no-version", 2),
    ("help", 2), ("help-flags", 1), ("help-unavailable", 1), ("no-host-verification", 2),
    ("private-config", 0), ("login", 2), ("login-nonzero", 2), ("no-auth-file", 0),
    ("jsonl", 2), ("duplicate-key", 2), ("duplicate-message", 2), ("tool", 2),
    ("session-tool", 2), ("no-session", 2), ("session-prompt", 2), ("session-output", 2),
    ("session-clock-skew", 2),
    ("session-model", 2), ("session-effort", 2), ("session-sandbox", 2),
    ("managed-read-only", 2), ("managed-write", 2), ("task-sha", 2),
    ("repin", 2), ("reported-model", 2), ("rights", 2), ("nonzero", 2), ("timeout", 2),
    ("stderr-limit", 2), ("self-reported-quota", 2), ("untyped-quota", 2),
])
def test_native_codex_probes_and_session_are_bound_before_output_is_accepted(native_codex, fault, probe_count):
    from ai_commerce.opportunity import run_ai_research, validate_ai_research_receipt

    task, cap, help_bytes, catalog_path = native_codex
    installed_version = {
        "different-version": "9.1.3", "prerelease": "9.1.3-rc.1", "unknown-version": "custom build",
        "no-version": None,
    }.get(fault, cap["version"])
    if fault == "flag":
        cap["argv"].insert(-1, "--dangerously-bypass-approvals-and-sandbox")
    if fault == "binary":
        Path(cap["argv"][0]).unlink()
    if fault == "no-cache":
        catalog_path.unlink()
    if fault == "catalog-version":
        catalog_path.write_bytes(b'{"client_version":"other","models":[]}')
    if fault == "help-flags":
        help_bytes = help_bytes.replace(b" --strict-config", b"")
    if fault == "no-host-verification":
        del cap["host_verification_sha256"]
    if fault == "private-config":
        (catalog_path.parent / "config.toml").write_text("# unexpected configuration", encoding="utf-8")
    if fault == "no-auth-file":
        (catalog_path.parent / "auth.json").unlink()

    terminal_codes = {"quota": "usage_limit_exceeded", "model-unavailable": "model_not_found",
                      "effort-unsupported": "bad_request", "provider-unavailable": "server_overloaded",
                      "expired-auth": "unauthorized", "untyped-quota": "other"}
    terminal_code = terminal_codes.get(fault)
    terminal_message = "synthetic provider error"
    if fault == "effort-unsupported":
        terminal_message = (f"Unsupported value: '{cap['effort']}' is not supported with the '{cap['model']}' model. "
                            "Supported values are: 'low', 'high'.")
    probes, invocations, reserved = [], [], []
    proof = {}
    thread = "1a2b3c4d-0000-0000-0000-0123456789ab"

    def reserve(execution):
        reserved.append(execution)
        if fault == "repin":
            Path(cap["argv"][0]).write_bytes(b"changed after reservation")

    def fake(argv, *, input, cwd, codex_home, shell, timeout, max_bytes):
        assert not shell and argv[0] == cap["argv"][0]
        assert codex_home == cap["codex_home"] and cwd != codex_home
        assert max_bytes == 1024 * 1024 and Path(cwd).is_dir()
        args = argv[1:]
        if args in (["exec", "--help"], ["login", "status"]):
            assert input == b"" and timeout == 15 and not reserved
            probes.append(args)
            if args == ["exec", "--help"]:
                value = help_bytes + b"\nchanged help" if fault == "help" else help_bytes
                return subprocess.CompletedProcess(argv, int(fault == "help-unavailable"), value, b"")
            auth = b"Logged in using API key" if fault == "login" else b"Logged in using ChatGPT"
            return subprocess.CompletedProcess(argv, int(fault == "login-nonzero"), b"", auth)

        assert timeout == 60 and len(reserved) == 1
        packet = json.loads(input)
        assert packet["task"] == task and packet["task_sha256"] == digest(task)
        assert "Invocation ID " in packet["instruction"]
        expected = [str(Path(cwd) / "output-schema.json") if arg == "{schema}" else arg for arg in cap["argv"]]
        assert argv == expected
        schema = json.loads(Path(expected[-3]).read_bytes())
        Draft202012Validator.check_schema(schema)
        assert schema["properties"]["task_sha256"]["enum"] == [digest(task)]
        assert schema["additionalProperties"] is False
        invocations.append(None)
        if fault == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        value = json.loads(research_output(task))
        if fault == "task-sha":
            value["task_sha256"] = "c" * 64
        elif fault == "reported-model":
            value["reported_model"] = "self-reported-fallback"
        elif fault == "rights":
            value["rights_status"] = "VERIFIED"
        elif fault == "self-reported-quota":
            value.update(status="QUOTA", claims=[])
        output = canonical_bytes(value).decode()
        records = [
            {"type": "session_meta", "payload": {"id": thread, "session_id": thread, "source": "exec", "cwd": cwd,
                "model_provider": "openai"}},
            {"type": "turn_context", "payload": {"model": "fallback" if fault == "session-model" else cap["model"],
                "effort": "low" if fault == "session-effort" else cap["effort"], "cwd": cwd, "approval_policy": "never",
                "sandbox_policy": {"type": "danger-full-access" if fault == "session-sandbox" else "read-only"}}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                "content": [{"type": "input_text", "text": input.decode()}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "{}" if fault == "session-output" else output}]}},
        ]
        if installed_version is not None:
            records[0]["payload"]["cli_version"] = installed_version
        if fault in ("managed-read-only", "managed-write"):
            context = records[1]["payload"]
            if fault == "managed-read-only":
                del context["sandbox_policy"]
            context["permission_profile"] = {"type": "managed", "network": "restricted",
                "file_system": {"type": "restricted", "entries": [
                    {"access": "read" if fault == "managed-read-only" else "write",
                     "path": {"type": "special", "value": {"kind": "root"}}},
                ]}}
        if terminal_code is not None:
            records[-1] = {"type": "event_msg", "payload": {
                "type": "task_complete", "error": {"message": terminal_message,
                                                   "codex_error_info": terminal_code}}}
        if fault == "session-tool":
            records.append({"type": "response_item", "payload": {"type": "function_call"}})
        if fault != "no-session":
            directory = Path(codex_home) / "sessions" / datetime.now(timezone.utc).strftime("%Y/%m/%d")
            directory.mkdir(parents=True)
            path = directory / ("rollout-fixture-" + thread + ".jsonl")
            rollout = b"\n".join(canonical_bytes(record) for record in records) + b"\n"
            if fault == "session-prompt":
                # A recent rollout from a different invocation still fails input binding.
                replay = deepcopy(packet)
                replay["instruction"] = replay["instruction"].split(" Invocation ID ")[0] + " Invocation ID " + "0" * 32 + "."
                records[2]["payload"]["content"][0]["text"] = canonical_bytes(replay).decode()
                rollout = b"\n".join(canonical_bytes(record) for record in records) + b"\n"
            path.write_bytes(rollout)
            if fault in ("session-clock-skew", "effort-unsupported"):
                earlier_ns = before_invocation_ns - 10_000_000
                os.utime(path, ns=(earlier_ns, earlier_ns))
                assert path.stat().st_mtime_ns < before_invocation_ns
            proof.update(rollout_sha256=sha256_bytes(rollout), output_sha256=sha256_bytes(output.encode()))

        item = {"id": "item_0", "type": "agent_message", "text": output}
        events = [{"type": "thread.started", "thread_id": thread}, {"type": "turn.started"},
                  {"type": "item.completed", "item": item}]
        if fault == "duplicate-message":
            events.append({"type": "item.completed", "item": {**item, "id": "item_1"}})
        elif fault == "tool":
            events.append({"type": "item.completed", "item": {"id": "tool", "type": "command_execution", "text": "fixture"}})
        events.append({"type": "turn.completed", "usage": {"input_tokens": 5, "cached_input_tokens": 0,
            "cache_write_input_tokens": 0, "output_tokens": 5, "reasoning_output_tokens": 0}})
        if terminal_code is not None:
            events[2:] = [{"type": "turn.failed", "error": {"message": terminal_message}}]
        stdout = b"\n".join(canonical_bytes(event) for event in events) + b"\n"
        if fault == "jsonl":
            stdout = canonical_bytes(value)
        elif fault == "duplicate-key":
            stdout = stdout.replace(b'"type":"turn.started"', b'"type":"turn.started","type":"turn.started"')
        invocations[-1] = stdout
        return subprocess.CompletedProcess(argv, int(fault == "nonzero" or terminal_code is not None), stdout,
                                           b"x" * (max_bytes + 1) if fault == "stderr-limit" else b"")

    before_invocation_ns = time.time_ns()
    receipt = run_ai_research(task, permissions=["AI_RESEARCH"], capability=cap,
                              runner=fake, before_invoke=reserve)
    assert len(probes) == probe_count
    assert validate_ai_research_receipt(receipt, task) == receipt
    success = {None, "no-cache", "catalog-version", "different-version", "prerelease",
               "unknown-version", "no-version", "help", "no-host-verification", "managed-read-only",
               "session-clock-skew"}
    preflight_failures = {
        "flag": ("UNSUPPORTED", "AI_ARGV_INVALID"),
        "binary": ("UNSUPPORTED", "NATIVE_CODEX_BINARY_UNAVAILABLE"),
        "help-flags": ("UNSUPPORTED", "HOLD_DEPENDENCY_NATIVE_CODEX_EXEC_FLAGS"),
        "help-unavailable": ("UNSUPPORTED", "NATIVE_CODEX_HELP_UNAVAILABLE"),
        "private-config": ("UNSUPPORTED", "HOLD_DEPENDENCY_NATIVE_CODEX_DEDICATED_HOME"),
        "login": ("NEEDS_HUMAN", "NATIVE_CODEX_LOGIN_UNVERIFIED"),
        "login-nonzero": ("NEEDS_HUMAN", "NATIVE_CODEX_LOGIN_UNVERIFIED"),
        "no-auth-file": ("NEEDS_HUMAN", "NATIVE_CODEX_LOGIN_UNVERIFIED"),
    }
    provider_rejections = {
        "quota": ("QUOTA", "NATIVE_CODEX_QUOTA"),
        "model-unavailable": ("UNSUPPORTED", "NATIVE_CODEX_MODEL_UNSUPPORTED"),
        "effort-unsupported": ("UNSUPPORTED", "NATIVE_CODEX_EFFORT_UNSUPPORTED"),
        "provider-unavailable": ("UNSUPPORTED", "NATIVE_CODEX_PROVIDER_UNAVAILABLE"),
        "expired-auth": ("NEEDS_HUMAN", "NATIVE_CODEX_LOGIN_UNVERIFIED"),
    }
    if fault in success:
        assert len(invocations) == len(reserved) == 1
        assert (receipt["status"], receipt["reason"]) == ("OK", "CONNECTOR_MOCK_VERIFIED")
        assert receipt["reported_model"] == cap["model"] and receipt["reported_effort"] == cap["effort"]
        execution = receipt["execution"].copy()
        assert execution["kind"] == "MOCK_AUTHENTICATED_RUNNER"
        assert execution["capability_sha256"] == digest(cap)
        assert receipt["raw_output_sha256"] == sha256_bytes(invocations[0])
        proof_sha = digest({**proof, "thread_id": thread, "stdout_sha256": receipt["raw_output_sha256"]})
        assert execution.pop("session_sha256") == digest({"task_sha256": digest(task),
            "probe_sha256": execution["probe_sha256"], "transport_sha256": proof_sha})
        assert reserved == [execution]
    else:
        assert receipt["execution"] is None and receipt["decision"] is None
        assert all(claim["origin"] == "LOCAL_SNAPSHOT" for claim in receipt["claims"])
        outcome = (receipt["status"], receipt["reason"])
        if fault in preflight_failures:
            assert not reserved and not invocations
            assert outcome == preflight_failures[fault] and receipt["effect"] == "NOT_ATTEMPTED"
        elif fault in provider_rejections:
            assert len(reserved) == len(invocations) == 1
            assert outcome == provider_rejections[fault] and receipt["effect"] == "PROCESS_INVOKED"
        else:
            assert len(reserved) == 1 and len(invocations) == (0 if fault == "repin" else 1)
            assert (receipt["status"], receipt["effect"]) == ("UNKNOWN_EFFECT", "UNKNOWN")
            reasons = {"repin": "NATIVE_CODEX_BINARY_MISMATCH", "session-model": "NATIVE_CODEX_SESSION_MODEL_MISMATCH",
                       "session-effort": "NATIVE_CODEX_SESSION_EFFORT_MISMATCH"}
            if fault in reasons:
                assert receipt["reason"] == reasons[fault]


def test_native_codex_requires_reservation_even_with_a_trusted_capability(native_codex, monkeypatch):
    from ai_commerce.opportunity import run_ai_research
    from ai_commerce.opportunity.core import models

    def forbidden(*args, **kwargs):
        pytest.fail("Native probes require an independent reservation owner")

    monkeypatch.setattr(models, "_bounded_native_codex", forbidden)
    task, cap, _, _ = native_codex
    receipt = run_ai_research(task, capability=cap, before_invoke=forbidden)
    assert (receipt["status"], receipt["reason"], receipt["effect"]) == (
        "NEEDS_HUMAN", "PERMISSION_DENIED", "NOT_ATTEMPTED")
    receipt = run_ai_research(task, permissions=["AI_RESEARCH"], capability=cap)
    assert (receipt["status"], receipt["reason"], receipt["effect"]) == (
        "UNSUPPORTED", "AI_CONNECTOR_RESERVATION_REQUIRED", "NOT_ATTEMPTED")


@pytest.mark.parametrize(("fault", "elapsed", "remaining"), [
    (None, 0, 15), (None, 2, 13), ("stdout", 0, 15), ("stderr", 0, 15), ("timeout", 16, 0),
])
def test_native_process_bounds_pipes_and_closes_job(fault, elapsed, remaining, tmp_path, monkeypatch):
    from contextlib import contextmanager
    from io import BytesIO
    import math
    import queue
    from types import SimpleNamespace

    from ai_commerce.opportunity.core import models

    argv = [str(tmp_path / "codex.exe"), "exec"]
    cwd, home = str(tmp_path / "work"), str(tmp_path / "home")
    stages = []
    stdin = BytesIO()
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic value that must stay outside the child")

    # At this representable time, (start + 15) - start rounds above 15.
    start = math.nextafter(242.0, -math.inf)
    ticks = iter([start])
    observed = {"queue": [], "wait": []}

    def monotonic():
        # Let the actual pipe workers finish before expiring the wait budget.
        now = start if fault == "timeout" and len(observed["queue"]) < 3 else start + elapsed
        return next(ticks, now)

    monkeypatch.setattr(models, "time", SimpleNamespace(monotonic=monotonic))

    class TracedQueue(queue.Queue):
        def get(self, *, timeout):
            assert 0 <= timeout <= 15
            observed["queue"].append(timeout)
            return super().get(timeout=timeout)

    monkeypatch.setattr(models, "queue", SimpleNamespace(Queue=TracedQueue, Empty=queue.Empty))

    def wait(*, timeout):
        assert 0 <= timeout <= 15
        observed["wait"].append(timeout)
        if fault == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        return 0

    @contextmanager
    def launch(command, *, cwd, env):
        assert command == argv and cwd == str(tmp_path / "work")
        assert env == {"CODEX_HOME": home, **{key: cwd for key in (
            "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")}}
        stages.append("started")
        try:
            yield SimpleNamespace(stdin=stdin, stdout=BytesIO(b"x" * (17 if fault == "stdout" else 16)),
                                  stderr=BytesIO(b"x" * (17 if fault == "stderr" else 16)), wait=wait)
        finally:
            stages.append("closed")

    monkeypatch.setattr(models, "_launch_native_codex", launch)
    options = {"input": b"synthetic", "cwd": cwd, "codex_home": home, "shell": False, "timeout": 15, "max_bytes": 16}
    if fault == "timeout":
        with pytest.raises(subprocess.TimeoutExpired):
            models._bounded_native_codex(argv, **options)
    elif fault:
        with pytest.raises(models.OpportunityError, match="NATIVE_CODEX_PROCESS_LIMIT"):
            models._bounded_native_codex(argv, **options)
    else:
        result = models._bounded_native_codex(argv, **options)
        assert (result.returncode, result.stdout, result.stderr) == (0, b"x" * 16, b"x" * 16)
        assert stdin.closed
    if fault in (None, "timeout"):
        assert observed["queue"] == pytest.approx([15 if fault else remaining] * 3)
        assert observed["wait"] == pytest.approx([remaining])
    assert stages == ["started", "closed"]


def test_model_identity_text_cannot_authenticate_an_attended_or_parsed_receipt():
    from ai_commerce.opportunity import parse_ai_research_output
    task = research_task()
    receipt = parse_ai_research_output(task, research_output(task), effect="PROCESS_INVOKED")
    assert receipt["status"] == "OK" and receipt["execution"] is None
    forged = deepcopy(receipt)
    forged["execution"] = {"kind": "MODEL_SELF_REPORTED", "capability_sha256": "a" * 64, "probe_sha256": "b" * 64}
    forged["receipt_id"] = "aireceipt-" + digest({k: v for k, v in forged.items() if k != "receipt_id"})
    from ai_commerce.opportunity import validate_ai_research_receipt
    from ai_commerce.opportunity.core.models import OpportunityError
    with pytest.raises(OpportunityError, match="AI_EXECUTION_INVALID"):
        validate_ai_research_receipt(forged, task)
    legacy_probe = {**forged["execution"], "kind": "AUTHENTICATED_CLI_PROBE"}
    rejected = parse_ai_research_output(task, research_output(task), effect="PROCESS_INVOKED", execution=legacy_probe)
    assert rejected["status"] == "UNKNOWN_EFFECT" and rejected["execution"] is None


def test_historical_native_receipt_still_validates_without_connector_provenance():
    from ai_commerce.opportunity import validate_ai_research_receipt
    from ai_commerce.opportunity.core.models import OpportunityError, ai_research_receipt

    task = research_task()
    execution = {"kind": "AUTHENTICATED_CLI_PROBE", "capability_sha256": "a" * 64,
                 "probe_sha256": "b" * 64, "session_sha256": "c" * 64}
    historical = ai_research_receipt(task, status="OK", reason="NATIVE_CODEX_VERIFIED",
                                     effect="PROCESS_INVOKED", raw=research_output(task), execution=execution,
                                     reported_model=task["provider"]["model"], reported_effort=task["provider"]["effort"])
    assert validate_ai_research_receipt(historical, task) == historical
    with pytest.raises(OpportunityError, match="AI_EXECUTION_INVALID"):
        ai_research_receipt(task, status="OK", reason="CONNECTOR_VERIFIED", execution=execution,
                            effect="PROCESS_INVOKED", raw=research_output(task),
                            reported_model=task["provider"]["model"], reported_effort=task["provider"]["effort"])


def test_antigravity_selection_does_not_imply_native_transport():
    from ai_commerce.opportunity import run_ai_research

    task = research_task("antigravity-cli", model="gemini-synthetic", effort="custom-depth")
    capability = {"transport": "AntigravityUnregistered", "selector": {
        "provider": "antigravity-cli", "model": "gemini-synthetic", "effort": "custom-depth"}}
    receipt = run_ai_research(task, permissions=["AI_RESEARCH"], capability=capability)
    assert (receipt["status"], receipt["reason"], receipt["effect"], receipt["execution"]) == (
        "UNSUPPORTED", "NATIVE_PROVIDER_UNSUPPORTED", "NOT_ATTEMPTED", None)


@pytest.mark.parametrize("fault,reason", [
    ("missing-ack", "AI_TRANSPORT_ACK_REQUIRED"),
    ("cross-selector", "AI_ATTESTED_SELECTOR_MISMATCH"),
    ("cross-task", "OUTPUT_REJECTED"),
    ("malformed", "OUTPUT_REJECTED"),
])
def test_connector_rejects_unverified_responses_without_retry(monkeypatch, fault, reason):
    from contextlib import contextmanager

    from ai_commerce.opportunity import AIConnectorCall, AIConnectorResponse, run_ai_research
    from ai_commerce.opportunity.core import models

    task = research_task("fake-gemini", model="synthetic", effort="deep")
    capability = {"transport": "Synthetic.v1", "selector": {
        "provider": "fake-gemini", "model": "synthetic", "effort": "deep"}}
    calls = []

    class FakeConnector:
        simulated = True

        @contextmanager
        def probe(self, task, capability):
            def invoke():
                calls.append("invoke")
                if fault == "malformed":
                    return b"{"
                if fault == "cross-task":
                    return research_output(task, task_id="aitask-" + "f" * 64)
                return research_output(task)

            def normalize(raw):
                selector = task["provider"]
                if fault == "cross-selector":
                    selector = {**selector, "model": "fallback"}
                return AIConnectorResponse(raw, "" if fault == "missing-ack" else sha256_bytes(raw), selector)

            yield AIConnectorCall(digest({"simulated": True}), invoke, normalize)

    monkeypatch.setitem(models._AI_CONNECTOR_ADAPTERS, ("fake-gemini", "Synthetic.v1"), lambda _: FakeConnector())
    receipt = run_ai_research(task, permissions=["AI_RESEARCH"], capability=capability,
                              before_invoke=lambda _: calls.append("reserve"))
    assert calls == ["reserve", "invoke"]
    assert (receipt["status"], receipt["reason"], receipt["effect"], receipt["execution"]) == (
        "UNKNOWN_EFFECT", reason, "UNKNOWN", None)


def test_native_codex_policy_contract_has_no_static_version_pin():
    from ai_commerce.opportunity.core import models

    policy = models.native_codex_policy_contract()
    assert policy["schema_version"] == "A10CodexPolicyContract.v1"
    assert policy["transport"] == models.NATIVE_CODEX_TRANSPORT
    assert policy["boundary"] == models._NATIVE_CODEX_BOUNDARY
    assert "version" not in policy and "0.164.0" not in json.dumps(policy)
    assert policy["disabled_features"] == list(models._NATIVE_DISABLED_FEATURES)
    assert policy["config_overrides"] == list(models._NATIVE_CODEX_CONFIG_OVERRIDES)
    assert policy["forbidden_home_entries"] == sorted(models._NATIVE_CODEX_FORBIDDEN_HOME_ENTRIES)
    selector = models.ai_provider_profile("codex-cli")
    argv = models.codex_research_argv("codex.exe", model=selector["model"], effort=selector["effort"])
    assert policy["required_exec_flags"] == sorted({arg for arg in argv[2:] if arg.startswith("--")})
    assert policy["policy_sha256"] == digest({k: v for k, v in policy.items() if k != "policy_sha256"})
    assert not hasattr(models, "_NATIVE_CODEX_VERSION")


def _sample_codex_evidence(**overrides):
    from ai_commerce.opportunity.core import models

    defaults = {
        "source_sha": "a" * 40,
        "observed_at": "2026-11-21T08:00:00Z",
        "max_age_seconds": 3600,
        "binary": {
            "state": "OBSERVED",
            "sha256": "b" * 64,
            "version_status": "STABLE_SEMVER",
            "version": "0.170.0",
            "help_sha256": "c" * 64,
        },
        "cli_declarations": {
            "root_help": "USAGE_OBSERVED",
            "root_flags": "DECLARED",
            "exec_help": "USAGE_OBSERVED",
            "exec_flags": "DECLARED",
            "config_override_flags": "DECLARED",
            "feature_disable_flag": "DECLARED",
        },
        "system_config": {
            "status": "UNKNOWN",
            "basis": "KNOWN_SYSTEM_PATHS_ABSENT_NOT_EXHAUSTIVE",
            "known_paths_checked": 3,
        },
        "account_config": {
            "status": "UNKNOWN",
            "basis": "REMOTE_ACCOUNT_POLICY_UNPROVABLE_OFFLINE",
        },
        "windows_boundary": True,
    }
    defaults.update(overrides)
    return models.make_codex_effective_config_evidence(**defaults)


@pytest.mark.parametrize("version", ["0.164.0", "0.170.0", "1.2.3", "2.10.4"])
def test_codex_effective_config_evidence_dynamic_versions_and_strict_binding(version):
    from ai_commerce.opportunity.core import models

    ev = _sample_codex_evidence(binary={
        "state": "OBSERVED", "sha256": "b" * 64, "version_status": "STABLE_SEMVER",
        "version": version, "help_sha256": "c" * 64,
    })
    assert ev["readiness_verdict"] == "HOLD_UNVERIFIED"
    assert ev["native_inference_executed"] is False
    assert ev["layers"]["disabled_features"] == {"status": "UNKNOWN", "basis": "HELP_DECLARATION_NOT_RUNTIME_PROOF"}
    assert ev["layers"]["read_only_policy"] == {"status": "UNKNOWN", "basis": "HELP_DECLARATION_NOT_OS_ENFORCEMENT"}
    assert models.verify_codex_effective_config_binding(
        ev, source_sha="a" * 40, as_of="2026-11-21T09:00:00Z", binary_sha256="b" * 64,
        version=version, help_sha256="c" * 64, host_verification_sha256=ev["evidence_sha256"],
    ) == ev

    with pytest.raises(models.SignalValidationError, match="HOLD_DEPENDENCY_NATIVE_CODEX_EFFECTIVE_CONFIG_UNVERIFIED"):
        models.require_codex_effective_config_proven(ev)

    for kwargs, code in (
        ({"as_of": "2026-11-21T09:00:01Z"}, "CODEX_EVIDENCE_STALE"),
        ({"as_of": "2026-11-21T07:59:59Z"}, "CODEX_EVIDENCE_FUTURE"),
        ({"as_of": "2026-11-21T08:00:00"}, "CODEX_EVIDENCE_CLOCK_INVALID"),
        ({"source_sha": "f" * 40}, "CODEX_EVIDENCE_SOURCE_MISMATCH"),
        ({"policy_sha256": "f" * 64}, "CODEX_EVIDENCE_POLICY_MISMATCH"),
        ({"binary_sha256": "f" * 64}, "CODEX_EVIDENCE_BINARY_MISMATCH"),
        ({"version": "9.9.9"}, "CODEX_EVIDENCE_VERSION_MISMATCH"),
        ({"help_sha256": "f" * 64}, "CODEX_EVIDENCE_HELP_MISMATCH"),
        ({"host_verification_sha256": "f" * 64}, "CODEX_EVIDENCE_GRANT_MISMATCH"),
    ):
        call = {"source_sha": "a" * 40, "as_of": "2026-11-21T08:30:00Z", **kwargs}
        with pytest.raises(models.SignalValidationError, match=code):
            models.verify_codex_effective_config_binding(ev, **call)


def test_codex_effective_config_evidence_rejects_forged_positive_and_false_sandbox_assurance():
    from ai_commerce.opportunity.core import models

    def rehash(record):
        record["evidence_sha256"] = digest({k: v for k, v in record.items() if k != "evidence_sha256"})
        return record

    base = _sample_codex_evidence()
    forged_verdict = deepcopy(base)
    forged_verdict["readiness_verdict"] = "HOST_READINESS_VERIFIED"
    with pytest.raises(models.SignalValidationError, match="CODEX_EVIDENCE_VERDICT_MISMATCH"):
        models.validate_codex_effective_config_evidence(rehash(forged_verdict))

    for layer_name in ("system_config", "account_config", "disabled_features", "read_only_policy"):
        for status in ("VERIFIED", "CLEAN", "ENFORCED", "HOST_READINESS_VERIFIED"):
            tampered = deepcopy(base)
            tampered["layers"][layer_name]["status"] = status
            with pytest.raises(models.SignalValidationError, match="CODEX_EVIDENCE_LAYER_INVALID"):
                models.validate_codex_effective_config_evidence(rehash(tampered))

    false_sandbox = deepcopy(base)
    false_sandbox["cli_declarations"]["exec_flags"] = "NOT_DECLARED"
    false_sandbox["readiness_verdict"] = "HOLD_UNSUPPORTED"
    with pytest.raises(models.SignalValidationError, match="CODEX_EVIDENCE_FALSE_ASSURANCE"):
        models.validate_codex_effective_config_evidence(rehash(false_sandbox))

    forged_inference = deepcopy(base)
    forged_inference["native_inference_executed"] = True
    with pytest.raises(models.SignalValidationError, match="CODEX_EVIDENCE_INFERENCE_FORBIDDEN"):
        models.validate_codex_effective_config_evidence(rehash(forged_inference))

    inconsistent_cli = deepcopy(base)
    inconsistent_cli["cli_declarations"]["config_override_flags"] = "NOT_DECLARED"
    inconsistent_cli["layers"]["read_only_policy"] = {"status": "NOT_DECLARED", "basis": "SANDBOX_OR_CONFIG_FLAGS_NOT_DECLARED"}
    inconsistent_cli["readiness_verdict"] = "HOLD_UNSUPPORTED"
    with pytest.raises(models.SignalValidationError, match="CODEX_EVIDENCE_CLI_INCONSISTENT"):
        models.validate_codex_effective_config_evidence(rehash(inconsistent_cli))

    missing_help = deepcopy(base)
    missing_help["binary"]["help_sha256"] = None
    with pytest.raises(models.SignalValidationError, match="CODEX_EVIDENCE_HELP_INVALID"):
        models.validate_codex_effective_config_evidence(rehash(missing_help))

    bad_digest = deepcopy(base)
    bad_digest["source_sha"] = "f" * 40
    with pytest.raises(models.SignalValidationError, match="CODEX_EVIDENCE_DIGEST_MISMATCH"):
        models.validate_codex_effective_config_evidence(bad_digest)

    prerelease_as_stable = deepcopy(base)
    prerelease_as_stable["binary"]["version"] = "0.170.0-rc.1"
    with pytest.raises(models.SignalValidationError, match="CODEX_EVIDENCE_VERSION_INVALID"):
        models.validate_codex_effective_config_evidence(rehash(prerelease_as_stable))

    for bad_age in (True, -1, models.CODEX_EVIDENCE_MAX_AGE_LIMIT + 1):
        bad_fresh = deepcopy(base)
        bad_fresh["max_age_seconds"] = bad_age
        with pytest.raises(models.SignalValidationError, match="CODEX_EVIDENCE_FRESHNESS_INVALID"):
            models.validate_codex_effective_config_evidence(rehash(bad_fresh))


def test_codex_effective_config_conflicts_and_dedicated_home_inspection(tmp_path, monkeypatch):
    from ai_commerce.opportunity.core import models

    home = tmp_path.resolve() / "codex-home"
    home.mkdir()
    assert models.inspect_dedicated_codex_home_evidence(home) == {
        "status": "MISSING_PRIVATE_CONFIG", "basis": "DEDICATED_HOME_AUTH_ABSENT",
    }
    (home / "config.toml").write_text("# forbidden", encoding="utf-8")
    assert models.inspect_dedicated_codex_home_evidence(home) == {
        "status": "CONFLICTING_PRIVATE_CONFIG", "basis": "DEDICATED_HOME_FORBIDDEN_CONFIG_PRESENT",
    }
    (home / "config.toml").unlink()
    (home / "auth.json").write_bytes(b"SECRET_NEVER_READ")
    monkeypatch.setattr(Path, "open", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("auth must not be read")))
    assert models.inspect_dedicated_codex_home_evidence(home) == {
        "status": "UNKNOWN", "basis": "REMOTE_ACCOUNT_POLICY_UNPROVABLE_OFFLINE",
    }
    for unsafe_home in (Path("relative/home"), Path(r"\\server\share\codex"), tmp_path / "missing"):
        assert models.inspect_dedicated_codex_home_evidence(unsafe_home) == {
            "status": "UNSAFE", "basis": "DEDICATED_HOME_UNSAFE",
        }

    cases = [
        ({"system_config": {"status": "CONFLICTING_POLICY_PRESENT",
                            "basis": "KNOWN_SYSTEM_POLICY_FILE_PRESENT", "known_paths_checked": 1}},
         "HOLD_CONFLICT", "HOLD_DEPENDENCY_NATIVE_CODEX_SYSTEM_CONFIG"),
        ({"account_config": {"status": "MISSING_PRIVATE_CONFIG", "basis": "DEDICATED_HOME_AUTH_ABSENT"}},
         "HOLD_CONFLICT", "HOLD_DEPENDENCY_NATIVE_CODEX_ACCOUNT_CONFIG"),
        ({"binary": {"state": "OBSERVED", "sha256": "b" * 64, "version_status": "PRERELEASE_UNSUPPORTED",
                     "version": None, "help_sha256": "c" * 64}},
         "HOLD_UNSUPPORTED", "HOLD_DEPENDENCY_NATIVE_CODEX_BINARY"),
        ({"cli_declarations": {"root_help": "USAGE_OBSERVED", "root_flags": "DECLARED",
                               "exec_help": "USAGE_OBSERVED", "exec_flags": "NOT_DECLARED",
                               "config_override_flags": "NOT_DECLARED", "feature_disable_flag": "DECLARED"}},
         "HOLD_UNSUPPORTED", "HOLD_DEPENDENCY_NATIVE_CODEX_EXEC_FLAGS"),
        ({"windows_boundary": False},
         "HOLD_CONFLICT", "HOLD_DEPENDENCY_NATIVE_CODEX_READ_ONLY_BOUNDARY"),
    ]
    for overrides, verdict, hold_code in cases:
        ev = _sample_codex_evidence(**overrides)
        assert ev["readiness_verdict"] == verdict
        with pytest.raises(models.SignalValidationError, match=hold_code):
            models.require_codex_effective_config_proven(ev)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("Network access attempted")
    monkeypatch.setattr(socket, "socket", deny)
    monkeypatch.setattr(socket, "create_connection", deny)


@pytest.fixture
def signals(tmp_path):
    return SignalLedger(tmp_path / "signals.sqlite")


def add_series(signals, values=(10, 10, 20), *, topic="SYNTHETIC quiet break", locale="vi-VN", geo="VN",
               source_id="synthetic-m04", context_changes=None, snapshot_changes=None, row_changes=None,
               correction_of=None):
    rows = []
    for index, value in enumerate(values):
        when = datetime(2026, 10, 27, tzinfo=timezone.utc) + timedelta(days=index)
        rows.append({
            "topic": topic, "signal_type": "TOPIC", "source_type": "MANUAL_NOTES",
            "locale": locale, "geo": geo, "query_context": "synthetic:manual-observations",
            "observed_at": when.isoformat(), "collected_at": AS_OF, "timezone": "UTC",
            "unit": "count", "denominator": None, "observation_window": None,
            "status": "NOT_AVAILABLE" if value is None else "AVAILABLE", "value": value,
            "rights_status": "UNKNOWN", "evidence_refs": ["synthetic://local-source"],
            **(row_changes or {}),
        })
    raw = b"\xef\xbb\xbf" + canonical_bytes({"schema_version": "ManualSignalRows.v1", "rows": rows})
    snapshot = {
        "schema_version": "SignalSourceSnapshot.v1", "source_id": source_id,
        "source_kind": "SYNTHETIC_FIXTURE", "source_ref": "synthetic://signals.json",
        "captured_at": AS_OF, "collected_at": AS_OF, "sha256": sha256_bytes(raw),
        "rights_status": "UNKNOWN", "verification_status": SOURCE_STATUS, "geo": geo, "locale": locale,
        "notes": "Synthetic fixtures only; no provider facts.", **(snapshot_changes or {}),
    }
    imported = signals.import_bytes(raw, source_snapshot=snapshot, file_format="json", correction_of=correction_of)
    import_id = imported["import"]["import_id"]
    context = {
        "schema_version": "TrendComparisonContext.v1", "metric": "manual_mentions", "metric_kind": "COUNT",
        "baseline_id": "synthetic-protocol.v1", "normalization_id": "raw-count.v1", "query_batch": None,
        "relative_scale": None, "window_kind": "POINT", "evidence_refs": ["synthetic://comparison-note"],
        "source_status": SOURCE_STATUS, **(context_changes or {}),
    }
    series = build_series(signals, import_ids=[import_id], topic=topic,
                          signal_type=rows[0]["signal_type"], comparison_contexts={import_id: context})
    return series, imported, raw


def notes_document():
    return {
        "schema_version": "AudienceNotes.v1", "data_kind": "SYNTHETIC_FIXTURE",
        "source_note": "  Synthetic workshop; no real participants.\r\n  ",
        "noted_at": "2026-10-28T00:00:00Z", "audience_segment": None,
        "statements": [
            {"kind": "JOB_TO_BE_DONE", "status": "OBSERVED_USER_SUPPLIED", "text": "A supplied note asks for a quiet break."},
            {"kind": "CONTENT_CONTEXT", "status": "INFERRED", "text": "A silent imagined story might fit.", "uncertainty": "Untested interpretation."},
            {"kind": "COUNTEREXAMPLE", "status": "OBSERVED_USER_SUPPLIED", "text": "Another supplied note prefers lively sound."},
            {"kind": "ALTERNATIVE", "status": "UNKNOWN", "text": "A poem is an alternative."},
        ],
    }


def append_notes(tmp_path, signals=None, imported=None, *, document=None, store=None, revision_of=None):
    document = deepcopy(notes_document() if document is None else document)
    if imported is not None:
        ref = signal_evidence_ref(signals, imported["import"]["import_id"], imported["signals"][0]["signal_id"])
        document["statements"][0]["evidence_refs"] = [ref]
    raw = b"\xef\xbb\xbf" + (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    store = store or AudienceLedger(tmp_path / "audience.sqlite")
    insight = store.append_bytes(raw, signal_ledger=signals, revision_of=revision_of)["insight"]
    return store, insight, raw


def propose(signals, series, **kwargs):
    return propose_opportunities(trend_series=[series], signal_ledger=signals, as_of=AS_OF, **kwargs)


def reidentify_series(series):
    series["series_id"] = "series-" + digest({k: v for k, v in series.items() if k != "series_id"})
    return series


def reidentify_proposal(record):
    record["proposal_id"] = "opp-" + digest({k: v for k, v in record.items() if k != "proposal_id"})
    return record


def test_genuine_fan_in_replays_sources_and_preserves_negative_evidence(tmp_path, signals):
    series, imported, raw = add_series(signals)
    audience, insight, note_raw = append_notes(tmp_path, signals, imported)
    signals_before, notes_before = Path(signals.path).read_bytes(), Path(audience.path).read_bytes()
    original_series, original_insight = deepcopy(series), deepcopy(insight)
    proposal, = propose(signals, series, audience_ledger=audience, audience_insight_ids=[insight["insight_id"]])
    assert proposal["kind"] == "TREND_CONTENT"
    assert proposal["status"] == "HYPOTHESIS" and proposal["epistemic_status"] == "INFERRED"
    assert proposal["trend"]["series_id"] == series["series_id"]
    assert proposal["trend"]["series_sha256"] == digest(series)
    assert proposal["trend"]["hypothesis_sha256"] == digest(evaluate_trend(series, as_of=AS_OF))
    assert proposal["trend"]["status"] == "GROWING"
    assert insight["statements"][0]["text"] in proposal["creative"]["objective"]
    trace, = proposal["audience_insights"]
    assert trace["record_sha256"] == digest(insight)
    assert trace["source_sha256"] == sha256_bytes(note_raw)
    assert trace["statements"][0]["relation_to_trend"] == "MATCHED_SIGNAL"
    assert trace["statements"][1]["status"] == "INFERRED"
    assert trace["statements"][1]["relation_to_trend"] == "UNLINKED_CONTEXT"
    assert trace["statements"][1]["uncertainty"] == "Untested interpretation."
    negative, = [r for r in proposal["reasons"] if r["code"] == "AUDIENCE_COUNTEREXAMPLE"]
    assert negative["polarity"] == "COUNTEREVIDENCE"
    assert negative["epistemic_status"] == "OBSERVED_USER_SUPPLIED"
    assert insight["statements"][2]["text"] == negative["text"]
    assert insight["statements"][3]["text"] in proposal["alternatives"]
    assert {r["raw_sha256"] for r in proposal["signal_evidence"]} == {sha256_bytes(raw)}
    assert all(r["source_rights_status"] == r["signal_rights_status"] == "UNKNOWN" for r in proposal["signal_evidence"])
    assert proposal["rights_status"] == "UNKNOWN" and proposal["suggestion_only"] is True
    assert proposal["publication_status"] == "NOT_ATTEMPTED"
    assert all(proposal["creative"][key] is None for key in ("audience", "product_ref", "cta", "media_hint"))
    assert series == original_series and insight == original_insight
    assert Path(signals.path).read_bytes() == signals_before
    assert Path(audience.path).read_bytes() == notes_before
    assert validate_proposal(proposal) == proposal


def test_empty_inputs_and_empty_components_do_not_create_evidence(tmp_path, signals):
    assert propose_opportunities(as_of=AS_OF) == []
    empty = build_series(signals, import_ids=[], topic="SYNTHETIC empty")
    document = notes_document()
    document["statements"] = []
    audience, insight, _ = append_notes(tmp_path, document=document)
    assert propose_opportunities(trend_series=[empty], audience_ledger=audience,
                                 audience_insight_ids=[insight["insight_id"]], as_of=AS_OF) == []
    assert not Path(signals.path).exists()


@pytest.mark.parametrize("values", [(10,), (10, 20), (None,), (0, None, 0)], ids=["single", "two", "missing", "zero-missing"])
def test_sparse_or_missing_history_is_never_a_positive_trend(signals, values):
    series, _, _ = add_series(signals, values)
    proposal, = propose(signals, series)
    assert "INSUFFICIENT_HISTORY" in proposal["trend"]["conditions"]
    assert proposal["trend"]["direction"] is None
    assert not [r for r in proposal["reasons"] if r["polarity"] == "SUPPORT"]
    assert len(proposal["signal_evidence"]) == len(values)
    actual = sorted(proposal["signal_evidence"], key=lambda r: r["observed_at"])
    assert [r["value"] for r in actual] == list(values)
    assert all((r["signal_status"] == "NOT_AVAILABLE") == (r["value"] is None) for r in actual)


def test_zero_baseline_does_not_invent_percentage_or_demand(signals):
    series, _, _ = add_series(signals, (0, 0, 10))
    proposal, = propose(signals, series)
    assert proposal["trend"]["comparison"]["baseline_median"] == 0
    assert proposal["trend"]["comparison"]["relative_change"] is None
    assert "ZERO_BASELINE_RELATIVE_CHANGE_UNDEFINED" in proposal["trend"]["reason_codes"]
    assert "priority" not in proposal and "score" not in proposal and "probability" not in proposal


@pytest.mark.parametrize(("values", "expected"), [((10, 30, 5), "CONTRADICTORY"), ((30, 20, 10), "DROPPING")])
def test_contradictory_and_negative_history_retains_counterevidence(signals, values, expected):
    series, _, _ = add_series(signals, values)
    proposal, = propose(signals, series)
    assert proposal["trend"]["status"] == expected
    assert any(r["polarity"] == "COUNTEREVIDENCE" for r in proposal["reasons"])
    assert not [r for r in proposal["reasons"] if r["polarity"] == "SUPPORT"]
    if expected == "CONTRADICTORY":
        assert proposal["trend"]["direction"] is None
        assert proposal["trend"]["counterevidence_signal_ids"]


def test_stale_sources_are_explicit_and_note_age_is_not_refreshed(tmp_path, signals):
    series, imported, _ = add_series(signals)
    audience, insight, _ = append_notes(tmp_path, signals, imported)
    proposal, = propose_opportunities(trend_series=[series], signal_ledger=signals,
        audience_ledger=audience, audience_insight_ids=[insight["insight_id"]], as_of="2026-11-10T12:00:00Z")
    assert "STALE" in proposal["trend"]["conditions"]
    assert all(r["freshness"] == "STALE" for r in proposal["signal_evidence"])
    assert proposal["audience_insights"][0]["freshness"] == "STALE"
    assert insight["statements"][0]["text"] not in proposal["creative"]["objective"]
    assert not [r for r in proposal["reasons"] if r["polarity"] == "SUPPORT"]


def test_freshness_rule_is_explicit_and_adjustable(signals):
    series, _, _ = add_series(signals)
    default, = propose(signals, series)
    strict, = propose(signals, series, trend_rule=TrendRule(max_age_seconds=0))
    assert default["proposal_id"] != strict["proposal_id"]
    assert strict["freshness_max_age_seconds"] == 0 and strict["trend"]["rule"]["max_age_seconds"] == 0
    assert strict["trend"]["status"] == "STALE"


def test_future_evidence_cannot_supply_positive_direction(tmp_path, signals):
    series, imported, _ = add_series(signals)
    document = notes_document()
    document["noted_at"] = "2026-10-30T00:00:00Z"
    audience, insight, _ = append_notes(tmp_path, signals, imported, document=document)
    proposal, = propose_opportunities(trend_series=[series], signal_ledger=signals, audience_ledger=audience,
        audience_insight_ids=[insight["insight_id"]], as_of="2026-10-28T12:00:00Z")
    assert "UNKNOWN" in proposal["trend"]["conditions"]
    assert proposal["audience_insights"][0]["freshness"] == "FUTURE"
    assert insight["statements"][0]["text"] not in proposal["creative"]["objective"]
    assert all(r["freshness"] == "FUTURE" for r in proposal["signal_evidence"])
    assert not [r for r in proposal["reasons"] if r["polarity"] == "SUPPORT"]


def test_unknown_comparison_metadata_stays_unknown(signals):
    series, _, _ = add_series(signals, context_changes={"baseline_id": None})
    proposal, = propose(signals, series)
    assert proposal["trend"]["status"] == "UNKNOWN"
    assert proposal["trend"]["comparison_status"] == "UNKNOWN"
    assert "MISSING_BASELINE_ID" in proposal["trend"]["reason_codes"]


def test_saved_series_requires_actual_m01_replay(signals):
    series, _, _ = add_series(signals)
    with pytest.raises(ProposalError, match="PROPOSAL_M01_EVIDENCE_REQUIRED"):
        propose_opportunities(trend_series=[series], as_of=AS_OF)


def test_valid_content_hash_cannot_launder_omitted_signal(signals):
    series, _, _ = add_series(signals)
    forged = deepcopy(series)
    removed = forged["points"].pop()["signal"]["signal_id"]
    forged["cohorts"][0]["signal_ids"].remove(removed)
    reidentify_series(forged)
    validate_series(forged)  # Content consistency alone is deliberately insufficient.
    with pytest.raises(ProposalError, match="PROPOSAL_TREND_REPLAY_MISMATCH"):
        propose(signals, forged)


def test_valid_content_hash_cannot_launder_forged_raw_provenance(signals):
    series, _, _ = add_series(signals)
    forged = deepcopy(series)
    forged["imports"][0]["raw_sha256"] = "f" * 64
    forged["imports"][0]["raw_ref"] = "sha256:" + "f" * 64
    forged["imports"][0]["source_snapshot"]["sha256"] = "f" * 64
    reidentify_series(forged)
    validate_series(forged)
    with pytest.raises(ProposalError, match="PROPOSAL_TREND_REPLAY_MISMATCH"):
        propose(signals, forged)


def test_series_identity_mismatch_is_rejected(signals):
    series, _, _ = add_series(signals)
    series["series_id"] = "series-" + "f" * 64
    with pytest.raises(ProposalError, match="PROPOSAL_TREND_SERIES_INVALID"):
        propose(signals, series)


def test_source_hash_declaration_mismatch_is_not_promoted(signals):
    series, _, _ = add_series(signals, snapshot_changes={"sha256": "f" * 64})
    with pytest.raises(ProposalError, match="PROPOSAL_SOURCE_HASH_MISMATCH"):
        propose(signals, series)


def test_corrupted_m01_evidence_is_rejected(signals):
    series, _, _ = add_series(signals)
    with sqlite3.connect(signals.path) as db:
        db.execute("DROP TRIGGER raw_evidence_no_update")
        raw = db.execute("SELECT payload FROM raw_evidence").fetchone()[0]
        db.execute("UPDATE raw_evidence SET payload=?", (b"x" * len(raw),))
    with pytest.raises(ProposalError, match="PROPOSAL_M01_EVIDENCE_INVALID"):
        propose(signals, series)


def test_missing_and_corrupted_audience_evidence_is_rejected(tmp_path, signals):
    series, imported, _ = add_series(signals)
    audience, insight, _ = append_notes(tmp_path, signals, imported)
    with pytest.raises(ProposalError, match="PROPOSAL_AUDIENCE_LEDGER_REQUIRED"):
        propose(signals, series, audience_insight_ids=[insight["insight_id"]])
    with pytest.raises(ProposalError, match="PROPOSAL_AUDIENCE_EVIDENCE_INVALID"):
        propose(signals, series, audience_ledger=audience, audience_insight_ids=["aud-" + "f" * 64])
    with sqlite3.connect(audience.path) as db:
        db.execute("DROP TRIGGER audience_raw_no_update")
        raw = db.execute("SELECT payload FROM audience_raw").fetchone()[0]
        db.execute("UPDATE audience_raw SET payload=?", (b"x" * len(raw),))
    with pytest.raises(ProposalError, match="PROPOSAL_AUDIENCE_EVIDENCE_INVALID"):
        propose(signals, series, audience_ledger=audience, audience_insight_ids=[insight["insight_id"]])


def test_unrelated_identities_never_join_by_topic_or_source_label(tmp_path, signals):
    vn, _, _ = add_series(signals)
    us, imported_us, _ = add_series(signals, locale="en-US", geo="US")
    audience, insight, _ = append_notes(tmp_path, signals, imported_us)
    result = propose(signals, vn, audience_ledger=audience, audience_insight_ids=[insight["insight_id"]])
    assert len(result) == 2
    trend = next(p for p in result if p["trend"] is not None)
    assert trend["audience_insights"] == []
    assert insight["statements"][0]["text"] not in trend["creative"]["objective"]
    standalone = next(p for p in result if p["trend"] is None)
    assert standalone["kind"] == "AUDIENCE_CONTENT" and standalone["audience_insights"][0]["insight_id"] == insight["insight_id"]
    assert {r["locale"] for r in standalone["signal_evidence"]} == {"en-US"}
    both = propose_opportunities(trend_series=[us, vn], signal_ledger=signals, audience_ledger=audience,
        audience_insight_ids=[insight["insight_id"]], as_of=AS_OF)
    assert len(both) == 2
    assert next(p for p in both if p["trend"]["series_id"] == us["series_id"])["audience_insights"]
    assert next(p for p in both if p["trend"]["series_id"] == vn["series_id"])["audience_insights"] == []


def test_note_only_audience_is_optional_and_freshness_unknown_is_explicit(tmp_path):
    document = notes_document()
    document.pop("noted_at")
    audience, insight, _ = append_notes(tmp_path, document=document)
    proposal, = propose_opportunities(audience_ledger=audience, audience_insight_ids=[insight["insight_id"]], as_of=AS_OF)
    assert proposal["kind"] == "AUDIENCE_CONTENT" and proposal["trend"] is None
    assert proposal["signal_evidence"] == []
    assert proposal["audience_insights"][0]["freshness"] == "UNKNOWN"
    assert all(s["relation_to_trend"] == "NO_TREND" for s in proposal["audience_insights"][0]["statements"])
    assert any(r["code"] == "AUDIENCE_FRESHNESS_UNKNOWN" for r in proposal["reasons"])
    assert insight["statements"][0]["text"] in proposal["creative"]["objective"]


def test_linked_note_changes_the_creative_hypothesis_without_claiming_demand(tmp_path, signals):
    series, imported, _ = add_series(signals)
    audience, first, _ = append_notes(tmp_path, signals, imported)
    first_proposal, = propose(signals, series, audience_ledger=audience, audience_insight_ids=[first["insight_id"]])
    document = notes_document()
    document["statements"][0]["text"] = "A supplied note asks for an imaginative surprise."
    _, revised, _ = append_notes(tmp_path, signals, imported, document=document, store=audience, revision_of=first["insight_id"])
    revised_proposal, = propose(signals, series, audience_ledger=audience, audience_insight_ids=[revised["insight_id"]])
    assert first_proposal["creative"]["objective"] != revised_proposal["creative"]["objective"]
    assert document["statements"][0]["text"] in revised_proposal["creative"]["objective"]
    assert revised_proposal["trend"] == first_proposal["trend"]
    assert revised_proposal["status"] == "HYPOTHESIS" and revised_proposal["epistemic_status"] == "INFERRED"


def test_creative_format_is_an_optional_exploration_without_mandatory_media(signals):
    series, _, _ = add_series(signals, topic="SYNTHETIC silent vignette", row_changes={"signal_type": "CREATIVE_FORMAT"})
    proposal, = propose(signals, series)
    assert proposal["trend"]["category"] == "CREATIVE_FORMAT"
    assert "one optional direction" in proposal["creative"]["objective"]
    assert proposal["creative"]["media_hint"] is None


def test_correction_and_note_revision_lineage_are_preserved(tmp_path, signals):
    _, original, _ = add_series(signals, (0, 0, 10))
    corrected_series, corrected, _ = add_series(signals, (0, 1, 10), correction_of=original["import"]["import_id"])
    audience, parent, parent_raw = append_notes(tmp_path, signals, corrected)
    doc = notes_document()
    doc["source_note"] += " Caller revision."
    _, revised, _ = append_notes(tmp_path, signals, corrected, document=doc, store=audience, revision_of=parent["insight_id"])
    proposal, = propose(signals, corrected_series, audience_ledger=audience,
        audience_insight_ids=[revised["insight_id"], parent["insight_id"]])
    assert {r["lineage"]["parent_import_id"] for r in proposal["signal_evidence"]} == {original["import"]["import_id"]}
    assert {r["lineage"]["relationship"] for r in proposal["signal_evidence"]} == {"CORRECTION"}
    traces = {i["insight_id"]: i for i in proposal["audience_insights"]}
    assert traces[revised["insight_id"]]["lineage"]["parent_insight_id"] == parent["insight_id"]
    assert traces[parent["insight_id"]]["source_sha256"] == sha256_bytes(parent_raw)
    assert signals.get(original["import"]["import_id"])["signals"][1]["value"] == 0


def test_stable_order_deduplication_and_caller_inputs_do_not_mutate(tmp_path, signals):
    first, imported, _ = add_series(signals)
    second, _, _ = add_series(signals, topic="SYNTHETIC paper clouds")
    audience, insight, _ = append_notes(tmp_path, signals, imported)
    originals = deepcopy([first, second])
    options = {"product_ref": None, "cta": None, "media_hint": None, "objective": "Human creative direction"}
    common = dict(signal_ledger=signals, audience_ledger=audience, as_of=AS_OF, manual_idea="  A cloud learns to whisper.\r\n ")
    result = propose_opportunities(trend_series=[second, first, second], audience_insight_ids=[insight["insight_id"]] * 2,
                                   creative_overrides=options, **common)
    reordered = propose_opportunities(trend_series=[first, second], audience_insight_ids=[insight["insight_id"]],
                                      creative_overrides=dict(reversed(list(options.items()))), **common)
    assert canonical_bytes({"proposals": result}) == canonical_bytes({"proposals": reordered})
    assert [p["proposal_id"] for p in result] == sorted(p["proposal_id"] for p in result)
    assert len(result) == 3 and [first, second] == originals
    assert options["objective"] == "Human creative direction"
    manual = next(p for p in result if p["kind"] == "MANUAL_CONTENT")
    assert manual["signal_evidence"] == manual["audience_insights"] == [] and manual["trend"] is None


def test_manual_idea_is_exact_optional_and_content_only():
    text = "  Một đám mây kể chuyện không lời.\r\n  "
    proposal, = propose_opportunities(as_of=AS_OF, manual_idea=text)
    assert proposal["creative"]["objective"] == text
    assert proposal["manual_input"] == {"text": text, "text_sha256": sha256_bytes(text.encode("utf-8"))}
    assert all(proposal["creative"][key] is None for key in ("product_ref", "audience", "cta", "media_hint"))
    assert proposal["source_refs"] == ["sha256:" + sha256_bytes(text.encode("utf-8"))]
    assert propose_opportunities(as_of=AS_OF, manual_idea=text)[0] == proposal
    assert propose_opportunities(as_of=AS_OF, manual_idea=text + "\n")[0]["proposal_id"] != proposal["proposal_id"]
    edited, = propose_opportunities(as_of=AS_OF, manual_idea=text, creative_overrides={"objective": "An editable Human override", "product_ref": "product:synthetic"})
    assert edited["manual_input"] == proposal["manual_input"]
    assert edited["creative"]["objective"] == "An editable Human override"
    assert edited["creative_overrides"]["product_ref"] == "product:synthetic"
    assert edited["status"] == "HYPOTHESIS" and edited["rights_status"] == "UNKNOWN"


@pytest.mark.parametrize("field", ["status", "rights_status", "trend", "score", "spend_authorized", "publish"])
def test_creative_override_cannot_change_evidence_or_authority(field):
    with pytest.raises(ProposalError, match="INVALID_PROPOSAL_OVERRIDES"):
        propose_opportunities(as_of=AS_OF, manual_idea="A fictional story", creative_overrides={field: "verified"})


@pytest.mark.parametrize("contact", ["person@example.test", "Call +84 912 345 678", "Call ０９１２３４５６７８",
    "p\u200berson@example.test", "mailto:someone", "tel:+84912345678"],
    ids=["email", "phone", "fullwidth", "obfuscated", "mailto", "tel"])
@pytest.mark.parametrize("field", ["manual", "objective", "audience", "product_ref", "cta", "media_hint"])
def test_personal_contacts_are_rejected_with_bounded_errors(field, contact):
    kwargs = {"manual_idea": contact} if field == "manual" else {"manual_idea": "A fictional story", "creative_overrides": {field: contact}}
    with pytest.raises(ProposalError) as error:
        propose_opportunities(as_of=AS_OF, **kwargs)
    assert str(error.value) == "PROPOSAL_CONTACT_OR_IDENTIFIER_NOT_ALLOWED"
    assert contact not in str(error.value)


@pytest.mark.parametrize("field", ["manual", "objective", "audience", "product_ref", "cta", "media_hint"])
def test_human_creative_url_handle_and_numeric_product_url_are_permitted(field):
    public = "See https://shop.example.invalid/item/1731381331718341815 and @creator"
    kwargs = {"manual_idea": public} if field == "manual" else {
        "manual_idea": "A fictional story", "creative_overrides": {field: public},
    }
    proposal, = propose_opportunities(as_of=AS_OF, **kwargs)
    assert proposal["status"] == "HYPOTHESIS"
    assert proposal["rights_status"] == "UNKNOWN" and proposal["publication_status"] == "NOT_ATTEMPTED"
    assert (proposal["manual_input"]["text"] if field == "manual"
            else proposal["creative"][field]) == public
    assert validate_proposal(proposal) is proposal


def test_private_source_metadata_is_not_copied_or_laundered(signals):
    series, _, raw = add_series(signals, snapshot_changes={"source_ref": "https://example.test/person@example.test", "notes": "person@example.test"})
    proposal, = propose(signals, series)
    assert "person@example.test" not in json.dumps(proposal)
    assert {r["raw_sha256"] for r in proposal["signal_evidence"]} == {sha256_bytes(raw)}
    assert proposal["trend"]["series_sha256"] == digest(series)


def test_contact_in_topic_is_rejected_without_echo(signals):
    series, _, _ = add_series(signals, topic="Contact person@example.test")
    with pytest.raises(ProposalError, match="^PROPOSAL_CONTACT_OR_IDENTIFIER_NOT_ALLOWED$"):
        propose(signals, series)


def test_saved_proposal_tamper_and_forged_internal_references_are_detected():
    proposal, = propose_opportunities(as_of=AS_OF, manual_idea="An original imagined story")
    changed = deepcopy(proposal)
    changed["creative"]["objective"] += " changed"
    with pytest.raises(ProposalError, match="PROPOSAL_IDENTITY_MISMATCH"):
        validate_proposal(changed)
    changed = deepcopy(proposal)
    changed["manual_input"]["text"] += " changed"
    with pytest.raises(ProposalError, match="PROPOSAL_MANUAL_HASH_MISMATCH"):
        validate_proposal(reidentify_proposal(changed))
    changed = deepcopy(proposal)
    changed["reasons"][0]["source_refs"] = ["sig-" + "f" * 64]
    with pytest.raises(ProposalError, match="PROPOSAL_REASON_REFERENCE_MISMATCH"):
        validate_proposal(reidentify_proposal(changed))
    changed = deepcopy(proposal)
    changed["source_refs"].append("sha256:" + "f" * 64)
    with pytest.raises(ProposalError, match="PROPOSAL_SOURCE_REFERENCES_MISMATCH"):
        validate_proposal(reidentify_proposal(changed))


@pytest.mark.parametrize(("key", "value"), [("status", "VALIDATED_DEMAND"), ("rights_status", "VERIFIED"),
    ("publication_status", "PUBLISHED"), ("suggestion_only", False), ("budget", 1), ("email", "private")])
def test_proposal_schema_prevents_fact_and_authority_promotion(key, value):
    proposal, = propose_opportunities(as_of=AS_OF, manual_idea="An original imagined story")
    proposal[key] = value
    with pytest.raises(ProposalError, match="INVALID_OPPORTUNITY_PROPOSAL"):
        validate_proposal(reidentify_proposal(proposal))


@pytest.mark.parametrize("clock", ["2026-10-29", "2026-10-29T12:00:00", "garbage", None, "x" * 65], ids=["date", "naive", "invalid", "null", "long"])
def test_clock_is_explicit_and_timezone_aware(clock):
    with pytest.raises(ProposalError, match="INVALID_PROPOSAL_CLOCK"):
        propose_opportunities(as_of=clock)


@pytest.mark.parametrize("idea", ["", "  ", "x" * 8193, 4], ids=["empty", "blank", "oversize", "number"])
def test_manual_idea_validation_is_bounded(idea):
    with pytest.raises(ProposalError):
        propose_opportunities(as_of=AS_OF, manual_idea=idea)


def test_selection_limits_and_no_implicit_ledger_queries():
    with pytest.raises(ProposalError, match="TOO_MANY_PROPOSAL_INPUTS"):
        propose_opportunities(as_of=AS_OF, trend_series=(None for _ in range(MAX_SERIES + 1)))
    with pytest.raises(ProposalError, match="TOO_MANY_PROPOSAL_INPUTS"):
        propose_opportunities(as_of=AS_OF, audience_insight_ids=["aud-" + "a" * 64] * (MAX_INSIGHTS + 1))
    with pytest.raises(ProposalError, match="PROPOSAL_SELECTION_ARRAY_REQUIRED"):
        propose_opportunities(as_of=AS_OF, trend_series={})
    with pytest.raises(ProposalError, match="INVALID_PROPOSAL_INSIGHT_ID"):
        propose_opportunities(as_of=AS_OF, audience_insight_ids=[{}])


def test_schema_mirror_is_lf_self_contained_and_valid():
    path = Path(__file__).resolve().parents[1] / "contracts/OpportunityProposal.v1.schema.json"
    assert json.loads(path.read_bytes()) == schema()
    assert b"\r\n" not in path.read_bytes()
    assert '"$ref"' not in json.dumps(schema())
    Draft202012Validator.check_schema(schema())
    proposal, = propose_opportunities(as_of=AS_OF, manual_idea="A story with no required format")
    assert Draft202012Validator(schema()).is_valid(proposal)


def test_m00_brain_research_multi_candidate_proposals_and_ac3_negative_gates(tmp_path):
    from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
    from ai_commerce.opportunity.core.models import (
        OpportunityError,
        build_research_input_manifest,
        digest,
        make_a10_research_receipt,
        make_opportunity_decision,
        opportunity_policy_scores,
        validate_research_request,
        validate_research_result_bytes,
    )
    from ai_commerce.opportunity.core.schemas import BRAIN_RESEARCH_SOURCE_STATUS
    from ai_commerce.opportunity.signals import SignalLedger
    from ai_commerce.opportunity.signals.importer import prepare_pinned_source
    from ai_commerce.opportunity.trends import build_series

    req = validate_research_request({
        "schema_version": "A10ResearchRequest.v1",
        "job_id": "m00-ac3-job",
        "source_sha": "ee363d51b3713a326275e26259c02f8e69cca148",
        "objective": "Synthetic market discovery for home coffee tools",
        "market": "VN",
        "locale": "vi-VN",
        "as_of": "2026-12-14T00:00:00Z",
        "lookback_days": 30,
        "topic": None,
        "allowed_effects": ["IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF"],
    })
    req_sha = digest(req)
    res_id = "a" * 64

    def _source(key, **overrides):
        base = {
            "source_key": key,
            "url": f"https://example.org/synthetic/{key}",
            "publisher": "Synthetic Observatory",
            "retrieved_at": "2026-12-13T12:00:00Z",
            "published_at": "2026-12-13T00:00:00Z",
            "excerpt": f"Synthetic captured excerpt for {key}.",
            "metric": "search_interest",
            "metric_kind": "RELATIVE_INDEX",
            "unit": "index",
            "denominator": None,
            "query_context": "synthetic query",
            "geo": "VN",
            "locale": "vi-VN",
            "timezone": "UTC",
            "baseline_id": "base-2026-12",
            "normalization_id": "norm-0-100",
            "query_batch": "batch-synth-1",
            "relative_scale": [0, 100],
            "window_kind": "POINT",
        }
        base.update(overrides)
        return base

    def _cand(key, topic, skey, obs):
        return {
            "candidate_key": key,
            "topic": topic,
            "primary_source_key": skey,
            "observations": obs,
            "evidence_source_keys": [skey],
            "audience_findings": {"text": f"Synthetic inference for {key}", "source_keys": [skey]},
            "rationale": {"text": f"Synthetic rationale for {key}", "source_keys": [skey]},
            "counterevidence": {"text": f"Synthetic counterevidence for {key}", "source_keys": [skey]},
        }

    def _obs(ts, val, status="AVAILABLE", window=None):
        return {
            "observed_at": ts,
            "observation_window": window,
            "status": status,
            "value": val,
            "evidence_excerpt": f"Synthetic obs at {ts}",
        }

    # AC3: URL without excerpt, unbound inference, or null-as-available are rejected at parse boundary.
    bad_no_excerpt = {
        "schema_version": "A10ResearchResult.v1",
        "request_sha256": req_sha,
        "reservation_id": res_id,
        "outcome": "INSUFFICIENT_EVIDENCE",
        "sources": [_source("s1", excerpt="   ")],
        "candidates": [],
        "selected_candidate_key": None,
        "limitations": ["missing excerpt"],
    }
    with pytest.raises(OpportunityError, match="A10_RESEARCH_RESPONSE_INVALID"):
        validate_research_result_bytes(json.dumps(bad_no_excerpt), expected_request_sha256=req_sha, expected_reservation_id=res_id)

    bad_unbound = {
        "schema_version": "A10ResearchResult.v1",
        "request_sha256": req_sha,
        "reservation_id": res_id,
        "outcome": "SELECT",
        "sources": [_source("s1")],
        "candidates": [{
            **_cand("c1", "synthetic dripper", "s1", [_obs("2026-12-12T00:00:00Z", 50)]),
            "rationale": {"text": "Invented ref", "source_keys": ["s_invented"]},
        }],
        "selected_candidate_key": "c1",
        "limitations": [],
    }
    with pytest.raises(OpportunityError, match="A10_RESEARCH_RESPONSE_INVALID"):
        validate_research_result_bytes(json.dumps(bad_unbound), expected_request_sha256=req_sha, expected_reservation_id=res_id)

    # Multi-candidate fixture testing AC3 eligibility gates:
    # - c_good: 3 fresh comparable observations (0 -> 20 -> 80, verifying 0 != null)
    # - c_stale: retrieved_at is fresh, but observed_at is stale (>7d old)
    # - c_future: observed_at in the future relative to as_of
    # - c_one: single observation only (insufficient history)
    # - c_null: NOT_AVAILABLE / null values only
    # - c_incompat: metric_kind=COUNT with unit=index (incompatible metric/unit)
    good_payload = {
        "schema_version": "A10ResearchResult.v1",
        "request_sha256": req_sha,
        "reservation_id": res_id,
        "outcome": "SELECT",
        "sources": [
            _source("s_good"),
            _source("s_stale"),
            _source("s_future"),
            _source("s_one"),
            _source("s_null"),
            _source("s_incompat", metric_kind="COUNT", unit="index", relative_scale=None, query_batch=None),
        ],
        "candidates": [
            _cand("c_good", "synthetic cold brew carafe", "s_good", [
                _obs("2026-12-08T00:00:00Z", 0),
                _obs("2026-12-10T00:00:00Z", 20),
                _obs("2026-12-12T00:00:00Z", 80),
            ]),
            _cand("c_stale", "synthetic stale topic", "s_stale", [
                _obs("2026-11-01T00:00:00Z", 10),
                _obs("2026-11-10T00:00:00Z", 20),
                _obs("2026-11-20T00:00:00Z", 60),
            ]),
            _cand("c_future", "synthetic future topic", "s_future", [
                _obs("2026-12-08T00:00:00Z", 10),
                _obs("2026-12-10T00:00:00Z", 20),
                _obs("2026-12-20T00:00:00Z", 60),
            ]),
            _cand("c_one", "synthetic single point", "s_one", [
                _obs("2026-12-12T00:00:00Z", 90),
            ]),
            _cand("c_null", "synthetic null series", "s_null", [
                _obs("2026-12-08T00:00:00Z", None, status="NOT_AVAILABLE"),
                _obs("2026-12-10T00:00:00Z", None, status="NOT_AVAILABLE"),
                _obs("2026-12-12T00:00:00Z", None, status="NOT_AVAILABLE"),
            ]),
            _cand("c_incompat", "synthetic incompatible metric", "s_incompat", [
                _obs("2026-12-08T00:00:00Z", 10),
                _obs("2026-12-10T00:00:00Z", 20),
                _obs("2026-12-12T00:00:00Z", 80),
            ]),
        ],
        "selected_candidate_key": "c_good",
        "limitations": ["Synthetic multi-candidate test"],
    }
    raw_resp = json.dumps(good_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    resp_sha = sha256_bytes(raw_resp)
    receipt = make_a10_research_receipt(
        request_sha256=req_sha,
        journey_id="journey:" + "1" * 32,
        cycle_id="cycle-1",
        job_id=req["job_id"],
        source_sha=req["source_sha"],
        authorization_ref="grant:m00-ac3",
        reservation_id=res_id,
        local_correlation={
            "document": "b" * 64,
            "turn_ref": "turn-ac3",
            "chat_url": None,
            "assistant_sha256": resp_sha,
            "reservation_id": res_id,
        },
        response_bytes=raw_resp,
        response_ref=str(tmp_path / "research_response.json"),
    )
    assert receipt["source_status"] == BRAIN_RESEARCH_SOURCE_STATUS
    assert "accepted_at" not in receipt
    assert receipt["reported_model"] == "UNKNOWN" and receipt["reported_effort"] == "UNKNOWN"

    def timed_manifest(observation, **source_fields):
        payload = dict(good_payload, sources=[_source("s_good", **source_fields)],
                       candidates=[_cand("c_good", "coffee", "s_good", [observation])])
        raw = canonical_bytes(payload)
        timed = make_a10_research_receipt(
            **{key: receipt[key] for key in ("request_sha256", "journey_id", "cycle_id", "job_id", "source_sha",
                                             "authorization_ref", "reservation_id", "response_ref")},
            local_correlation=dict(receipt["local_correlation"], assistant_sha256=sha256_bytes(raw)),
            response_bytes=raw, accepted_at="2026-12-14T14:00:00Z")
        return build_research_input_manifest(req, request_sha256=req_sha, research_receipt=timed, response_bytes=raw)

    start = "2026-11-14T07:00:00+07:00"
    early = "2026-11-14T06:59:59.999999+07:00"
    cutoff = req["as_of"]
    late = "2026-12-14T00:00:00.0000001Z"
    capture = "2026-12-14T12:00:00Z"
    valid, rows = timed_manifest(_obs(cutoff, 0, window=[start, cutoff]), retrieved_at=capture, window_kind="INTERVAL")
    row = json.loads(rows[valid["sources"][0]["file"]])["rows"][0]
    assert row["observation_window"] == [start, cutoff] and row["collected_at"] == capture
    assert row["value"] == 0 and valid["as_of"] == cutoff
    for stamp, window, retrieval, published in [
        (early, None, capture, None), (late, None, capture, None),
        (cutoff, [early, cutoff], capture, None), (cutoff, [start, late], capture, None),
        (cutoff, None, "2026-12-13T23:59:59Z", None),
        (cutoff, None, "2026-12-14T14:00:01Z", None),
        (cutoff, None, capture, "2026-12-14T12:00:01Z"),
    ]:
        with pytest.raises(OpportunityError, match="M00_DECISION_CONFLICT"):
            timed_manifest(_obs(stamp, 10, window=window), retrieved_at=retrieval, published_at=published)

    assert receipt["cli_execution_receipt"] is None

    manifest, files = build_research_input_manifest(
        req, request_sha256=req_sha, research_receipt=receipt, response_bytes=raw_resp,
    )
    ledger = SignalLedger(tmp_path / "signals.sqlite")
    series_list = []
    for src in manifest["sources"]:
        raw_bytes = files[src["file"]]
        item = prepare_pinned_source(raw_bytes, expected_sha256=src["sha256"], source_snapshot=src["snapshot"], file_format="json")
        ledger.import_bytes(item.raw, source_snapshot=src["snapshot"], file_format="json")
        series_list.append(build_series(
            ledger, import_ids=[item.record["import_id"]], topic=src["topic"],
            comparison_contexts={item.record["import_id"]: src["comparison_context"]},
        ))
    proposals = propose_opportunities(trend_series=series_list, signal_ledger=ledger, as_of=req["as_of"])
    assert len(proposals) == 6
    assert all(p["source_status"] == BRAIN_RESEARCH_SOURCE_STATUS and p["rights_status"] == "UNKNOWN" for p in proposals)
    scores_by_topic = {
        next(p["topic"] for p in proposals if p["proposal_id"] == s["proposal_id"]): s
        for s in opportunity_policy_scores(proposals)
    }
    assert scores_by_topic["synthetic cold brew carafe"]["eligible"] is True
    for bad_topic in (
        "synthetic stale topic",
        "synthetic future topic",
        "synthetic single point",
        "synthetic null series",
        "synthetic incompatible metric",
    ):
        assert scores_by_topic[bad_topic]["eligible"] is False, bad_topic

    # Forged HUMAN identity / forged CLI assessment cannot hijack Brain research context.
    with pytest.raises(OpportunityError, match="DECISION_ACTOR_INVALID"):
        make_opportunity_decision(
            actor="HUMAN",
            proposals=proposals,
            job_id=req["job_id"],
            manifest_sha256=digest(manifest),
            source_sha=req["source_sha"],
            research_context={"forged": True},
        )

