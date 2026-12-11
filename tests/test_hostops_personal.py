"""Portable source tests; live effect requires existing AI Commerce Windows runner."""
import asyncio
import base64
import builtins
import importlib.util
import copy
import ctypes
from contextlib import ExitStack, closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import hashlib
from http.client import IncompleteRead
import io
from io import BytesIO
from itertools import count
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import stat
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, mock_open, patch
import tempfile
import unittest
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

from ai_commerce.remote import chrome_acquisition as acquisition
from ai_commerce.remote.completion_event import build_completion_event

MODULE = Path(__file__).resolve().parents[1] / "src" / "ai_commerce" / "hostops_v3" / "personal.py"
TEST_PWSH = r"C:\Program Files\PowerShell\7.7\pwsh.exe"
spec = importlib.util.spec_from_file_location("hostops_personal", MODULE)
hostops = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hostops)


def event(mode, operation, parameters, *, comment=None):
    number = 17
    result = {
        "repository": {
            "full_name": hostops.REPO,
            "private": False,
            "owner": {"login": hostops.OWNER},
        },
        "issue": {
            "number": number,
            "state": "open",
            "title": (hostops.READ_TITLE if mode == "read"
                      else hostops.WRITE_TITLE) + "test",
            "user": {"login": hostops.OWNER},
            "body": json.dumps({
                "schema": hostops.SCHEMA,
                "operation": operation,
                "parameters": parameters,
            }),
        },
        "sender": {"login": hostops.OWNER},
        "action": "opened" if mode == "read" else "created",
    }
    if mode == "write":
        result["comment"] = {
            "body": (comment if comment is not None else "APPROVE WRITE #17"),
            "user": {"login": hostops.OWNER},
        }
        if operation == hostops._SUPERVISOR_DEPLOY:
            result["comment"]["id"] = 101
    return result


class BoundPersonalReceiptTests(unittest.TestCase):
    REPO_ID = 1435558901
    OWNER_ID = 301941572
    SHA = "a" * 40
    APPROVED = "2026-12-05T01:02:03Z"
    SYNC_PARAMS = {"expected_local_sha": "b" * 40, "target_sha": "c" * 40}

    @classmethod
    @contextmanager
    def dispatch(cls, mode, operation, *, attempt="1"):
        payload = event(mode, operation, cls.SYNC_PARAMS if operation == "git_sync_main" else {})
        issue = payload["issue"]
        issue.update(id=97, url=f"https://api.github.com/repos/{hostops.REPO}/issues/17")
        issue["body"] = "\r\n" + issue["body"] + "\r\n"
        payload["repository"]["id"] = cls.REPO_ID
        for user in (payload["repository"]["owner"], issue["user"], payload["sender"]):
            user["id"] = cls.OWNER_ID
        if mode == "write":
            payload["comment"].update(id=43, issue_url=issue["url"], created_at=cls.APPROVED, updated_at=cls.APPROVED)
            payload["comment"]["user"]["id"] = cls.OWNER_ID

        with tempfile.TemporaryDirectory() as directory:
            runner = Path(directory).resolve()
            temp = runner / "_work/_temp"
            workspace = runner / "_work/ai-commerce/ai-commerce"
            event_path = temp / "_github_workflow/event.json"
            event_path.parent.mkdir(parents=True)
            env = {
                "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "issues" if mode == "read" else "issue_comment",
                "GITHUB_REPOSITORY": hostops.REPO, "GITHUB_REPOSITORY_OWNER": hostops.OWNER,
                "GITHUB_REPOSITORY_ID": str(cls.REPO_ID), "GITHUB_REPOSITORY_OWNER_ID": str(cls.OWNER_ID),
                "GITHUB_ACTOR": hostops.OWNER, "GITHUB_TRIGGERING_ACTOR": hostops.OWNER,
                "GITHUB_REF": "refs/heads/main",
                "GITHUB_WORKFLOW_REF": f"{hostops.REPO}/.github/workflows/issue-ingress.yml@refs/heads/main",
                "GITHUB_SHA": cls.SHA, "GITHUB_WORKFLOW_SHA": cls.SHA, "HOSTOPS_NATIVE_WORKFLOW_SHA": cls.SHA,
                "GITHUB_RUN_ID": "937", "GITHUB_RUN_ATTEMPT": attempt,
                "GITHUB_EVENT_PATH": str(event_path), "GITHUB_WORKSPACE": str(workspace), "RUNNER_TEMP": str(temp),
                "RUNNER_ENVIRONMENT": "self-hosted", "RUNNER_NAME": "AI-COMMERCE-HOSTOPS-01",
            }
            with patch.object(hostops, "os", SimpleNamespace(name="nt", environ=env)), \
                 patch.object(hostops, "_EXEC_V1_RUNNER_ROOT", runner), \
                 patch.object(hostops, "__file__", str(workspace / hostops._EXEC_V1_SOURCE_PATH)):
                yield payload, env, temp / f"personal-hostops-result-937-{attempt}.json"

    @staticmethod
    def run_main(mode, payload, output):
        event_path = hostops._exec_v1_runner_temp() / "_github_workflow/event.json"
        event_path.write_text(json.dumps(payload), encoding="utf-8")
        argv = ["personal", "--mode", mode, "--output", str(output)]
        with patch.object(hostops.sys, "argv", argv):
            return hostops.main()

    def test_read_and_write_receipts_bind_exact_context_and_native_outcomes(self):
        cases = (
            ("read", "wakehub_supervisor_task_probe", "1", "_probe_protected_supervisor_task", "OBSERVED", "TASK_READY"),
            ("write", "deploy_wakehub_supervisor", "1", "_deploy_protected_supervisor", "OBSERVED",
             "SUPERVISOR_STARTED_HEALTH_OBSERVED"),
            ("write", "deploy_wakehub_supervisor", "2", "_deploy_protected_supervisor", "HOLD", "SUPERVISOR_START_UNKNOWN"),
            ("write", "git_sync_main", "1", "_sync_main", "BLOCKED", "GIT_SYNC_LOCAL_SHA_DRIFT"),
        )
        for mode, operation, attempt, handler, status, code in cases:
            outcome = {"status": status, "code": code, "remote_shell_enabled": False}
            with self.subTest(operation=operation, attempt=attempt), \
                 self.dispatch(mode, operation, attempt=attempt) as (payload, env, output), \
                 patch.object(hostops, handler, return_value=outcome) as native:
                if status == "BLOCKED":
                    native.side_effect = hostops.Denied(code)
                self.assertEqual(self.run_main(mode, payload, output), 0 if status == "OBSERVED" else 2)
                native.assert_called_once_with(self.SYNC_PARAMS if operation == "git_sync_main" else payload)
                receipt = json.loads(output.read_text(encoding="utf-8"))
                approval = payload.get("comment", {})
                self.assertEqual(receipt, {
                    "status": status, "code": code, "operation": operation, "remote_shell_enabled": False,
                    "repository_id": self.REPO_ID, "repository_owner_id": self.OWNER_ID,
                    "issue_number": 17, "issue_id": 97, "workflow_ref": env["GITHUB_WORKFLOW_REF"],
                    "event_name": env["GITHUB_EVENT_NAME"], "workflow_sha": self.SHA, "source_sha": self.SHA,
                    "run_id": "937", "run_attempt": attempt,
                    "request_sha256": hashlib.sha256(payload["issue"]["body"].encode("utf-8")).hexdigest(),
                    "approval_comment_id": approval.get("id"), "approval_comment_created_at": approval.get("created_at"),
                    "approval_comment_updated_at": approval.get("updated_at"),
                    "approval_channel": "OWNER_GITHUB_COMMENT" if mode == "write" else "CHATGPT_TO_AI_COMMERCE_ISSUE",
                })

    def test_protected_snapshot_and_issue_config_pin_the_current_producer_pair(self):
        from ai_commerce.wakehub_runtime import runner

        def blob(path):
            source = path.read_bytes().replace(b"\r\n", b"\n")
            return hashlib.sha1(f"blob {len(source)}\0".encode("ascii") + source).hexdigest()

        workflow = blob(MODULE.parents[3] / runner._HOSTOPS_WORKFLOW)
        producer = blob(MODULE)
        changed = MODULE.read_bytes().replace(b"\r\n", b"\n") + b"\n# Unreviewed producer\n"
        mutated = hashlib.sha1(f"blob {len(changed)}\0".encode("ascii") + changed).hexdigest()
        self.assertEqual(workflow, "1f9edf5c3cf662f158bbaf7c988688590b039cb8")
        last_workflow = "33bb73dc6c236ebcc8eb5d83955896c1265880bf"
        previous_workflow = "da9b9c9e17c540fe0f2c9676d4fe6029e9888673"
        historical_workflow = "81cad912cf6d645629e5b56f7987a309120a0004"
        previous_producer = "e92cec77a2be9c07531afaeeecb9e4e9024cf42f"
        for pairs in (runner._HOSTOPS_SNAPSHOT_PRODUCER_PAIRS, runner._HOSTOPS_ISSUE_CONFIG_PRODUCER_PAIRS):
            self.assertIn((workflow, producer), pairs)
            self.assertIn((workflow, producer), runner._HOSTOPS_PRODUCER_PAIRS)
            self.assertIn((workflow, "0c3ffe8ab08b54f97b46d7a1f4b9d67d796463c7"), pairs)
            self.assertNotIn((historical_workflow, producer), pairs)
            self.assertNotIn((previous_workflow, producer), pairs)
            self.assertIn((last_workflow, previous_producer), pairs)
            self.assertIn((previous_workflow, previous_producer), pairs)
            self.assertIn((historical_workflow, previous_producer), pairs)
            self.assertNotIn((previous_workflow, "7fb5fe76180a4d4ca1aaefe5c5e7a768bc5edd9f"), pairs)
            self.assertNotIn((workflow, "7fb5fe76180a4d4ca1aaefe5c5e7a768bc5edd9f"), pairs)
            self.assertIn((historical_workflow, "7fb5fe76180a4d4ca1aaefe5c5e7a768bc5edd9f"), pairs)
            self.assertIn((historical_workflow, "7099ee603f4a3ab3241b0083430c86e2abbb67c1"), pairs)
            self.assertIn((historical_workflow, "352c0e06e915b1e721f33b546dac04ecfadebbfb"), pairs)
            self.assertIn((historical_workflow, "cb24b87c102bd629212fa416d5331d77211d7b9c"), pairs)
            self.assertIn((historical_workflow, "bf2c3619aabf2068910d7e639dba5e8626101068"), pairs)
            self.assertIn((historical_workflow, "e956b5ccd7b67f363513dbca364e76bc31137140"), pairs)
            self.assertIn((historical_workflow, "ce7955ed41c3b9cba5266ccf7037cd63d61862b1"), pairs)
            self.assertNotIn(("13fe5a097a60b2ad88061eed128468a688d28d64", producer), pairs)
            self.assertNotIn((workflow, mutated), pairs)

    def test_bound_native_receipts_through_actual_protected_workflow(self):
        import shutil

        node = shutil.which("node") or shutil.which("node.exe")
        if not node and os.name == "nt" and os.environ.get("RUNNER_TEMP"):
            runner_root = Path(os.environ["RUNNER_TEMP"]).parents[1]
            for version in ("node24", "node20"):
                candidate = runner_root / "externals" / version / "bin" / "node.exe"
                if candidate.is_file():
                    node = str(candidate)
                    break
        if not node:
            self.skipTest("Node CLI unavailable: hosted Windows JS sanitizer verification required")
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        workflow = workflow.split("  hostops-d5-carrier:", 1)[0]
        script = "\n".join(line[12:] if line.startswith("            ") else line
                           for line in workflow.split("          script: |\n", 1)[1].splitlines())
        cases = []
        encode = lambda row: json.dumps(row, ensure_ascii=True, separators=(",", ":"))
        for mode, operation, handler, outcome in (
            ("read", "wakehub_supervisor_task_probe", "_probe_protected_supervisor_task",
             {"status": "OBSERVED", "code": "TASK_INSTANCE_PRESENT", "remote_shell_enabled": False}),
            ("write", "deploy_wakehub_supervisor", "_deploy_protected_supervisor",
             {"status": "OBSERVED", "code": "PROJECT_EF02_SCOPE_CONFIGURED",
              "remote_shell_enabled": False, "arbitrary_shell_enabled": False,
              "exact_chat_verified": False, "wake_sent": False}),
            ("write", "deploy_wakehub_supervisor", "_deploy_protected_supervisor",
             {"status": "HOLD", "code": "PROJECT_EF02_READ_CREDENTIAL_MISSING",
              "remote_shell_enabled": False, "arbitrary_shell_enabled": False,
              "exact_chat_verified": False, "wake_sent": False}),
            ("write", "git_sync_main", "_sync_main",
             {"status": "OBSERVED", "operation": "git_sync_main", "branch": "main",
              "git_before_sha": self.SYNC_PARAMS["expected_local_sha"],
              "git_after_sha": self.SYNC_PARAMS["target_sha"], "target_sha": self.SYNC_PARAMS["target_sha"],
              "fast_forward_only": True, "sync_result": "FAST_FORWARDED"}),
        ):
            with self.dispatch(mode, operation) as (payload, env, output), \
                 patch.object(hostops, handler, return_value=outcome):
                if outcome.get("code") == "PROJECT_EF02_SCOPE_CONFIGURED":
                    payload["issue"]["body"] = event(mode, operation, {"standing_ef02": hostops._PROJECT_EF02_SELECTION})["issue"]["body"]
                self.assertEqual(self.run_main(mode, payload, output), 0 if outcome["status"] == "OBSERVED" else 2)
                raw = output.read_text(encoding="utf-8")
                row = json.loads(raw)
                ctx = {
                    "eventName": env["GITHUB_EVENT_NAME"], "actor": hostops.OWNER,
                    "ref": env["GITHUB_REF"], "sha": self.SHA,
                    "repo": {"owner": hostops.OWNER, "repo": "ai-commerce"},
                    "issue": {"number": 17}, "payload": payload,
                }
                case = {"name": operation + "_" + outcome["status"], "ctx": ctx,
                        "env": {**env, "HOSTOPS_BOUND_RECEIPT_FRESH": "true"},
                        "file": output.name, "raw": raw, "expected": row, "accept": True}
                cases.append(case)

                def reject_case(name, change):
                    bad = copy.deepcopy(case)
                    bad.update(name=case["name"] + "_" + name, accept=False)
                    change(bad)
                    cases.append(bad)

                for field, value in (("request_sha256", "0" * 64), ("issue_id", 98),
                                     ("run_id", "938"), ("run_attempt", "2"),
                                     ("source_sha", "0" * 40), ("repository_id", 42),
                                     ("approval_comment_id", 99), ("remote_shell_enabled", True),
                                     ("content_utf8", "unexpected private data")):
                    reject_case(field, lambda b, f=field, v=value:
                                b.update(raw=encode({**json.loads(b["raw"]), f: v})))
                reject_case("stale_file", lambda b: b.update(file="personal-hostops-result-936-1.json"))
                reject_case("no_fresh_witness", lambda b: b["env"].update(HOSTOPS_BOUND_RECEIPT_FRESH=""))
                reject_case("empty_file", lambda b: b.update(raw=""))
                reject_case("request_changed", lambda b: b["ctx"]["payload"]["issue"].update(
                    body=b["ctx"]["payload"]["issue"]["body"] + " "))
                if operation == "git_sync_main":
                    reject_case("wrong_git_after", lambda b: b.update(
                        raw=encode({**json.loads(b["raw"]), "git_after_sha": "0" * 40})))
                else:
                    reject_case("forged_observed", lambda b: b.update(
                        raw=encode({**json.loads(b["raw"]), "status": "OBSERVED", "code": "UNRELATED_HOLD"})))

        # Exercise the actual JS publisher for the new scope with a receipt
        # bound to the exact request bytes, including negative selector pairs.
        # Native broad-selector admission is separately covered by the deploy test.
        old_scope_case = next(c for c in cases if c["name"] == "deploy_wakehub_supervisor_OBSERVED")
        broad = dict(hostops._PROJECT_WORKFLOW_COMPLETION_SELECTION)
        for name, selection, accept in (
            ("completion", broad, True),
            ("clear_pending", dict(broad, clear_pending=True), True),
            ("clear_false", dict(broad, clear_pending=False), False),
            ("clear_numeric", dict(broad, clear_pending=1), False),
            ("clear_string", dict(broad, clear_pending="true"), False),
            ("clear_legacy", dict(hostops._PROJECT_EF02_SELECTION, clear_pending=True), False),
            ("clear_extra", dict(broad, clear_pending=True, unexpected=True), False),
            ("mixed_legacy_title", dict(broad, title_prefix="[EF02] [WAKE-01] "), False),
            ("mixed_legacy_batch", dict(broad, batch_prefix="wake_"), False),
            ("wrong_workflow", dict(broad, workflow_id=42), False),
            ("wrong_repository", dict(broad, repository_id=42), False),
            ("wrong_creator", dict(broad, creator_id=42), False),
            ("unexpected_key", dict(broad, completion_not_before="2026-12-10T00:00:00Z"), False),
            ("non_string_prefix", dict(broad, batch_prefix=None), False),
        ):
            case = copy.deepcopy(old_scope_case)
            body = event("write", "deploy_wakehub_supervisor", {"standing_ef02": selection})["issue"]["body"]
            case["ctx"]["payload"]["issue"]["body"] = body
            row = dict(json.loads(case["raw"]), request_sha256=hashlib.sha256(body.encode()).hexdigest())
            case.update(name="completion_publisher_" + name, accept=accept, raw=encode(row), expected=row)
            cases.append(case)
            if name == "clear_pending":
                bad = copy.deepcopy(case)
                bad.update(name="clear_pending_health_only", accept=False,
                           raw=encode(dict(row, code="SUPERVISOR_STARTED_HEALTH_OBSERVED")))
                cases.append(bad)

        # Actual protected publisher: exact new configuration shapes and outcomes.
        grant = {"standing_issue": {"repository_id": self.REPO_ID, "creator_id": self.OWNER_ID,
                                    "title_prefix": "[HOSTOPS WRITE] "}}
        binding = {"execution_id": "a" * 32, "issue_id": 99, "issue_number": 18,
                   "request_sha256": "b" * 64, "source_sha256": "c" * 64, "body_sha256": "d" * 64,
                   "continuation_consumer": None, "request_decision": False}
        append = {"owner_decision_ingress": {"schema": "WakeHubOwnerDecisionReceipt.v1",
                  "repository_id": self.REPO_ID, "owner_id": self.OWNER_ID, "bindings": [binding]}}
        for params, code in ((grant, "PROJECT_ISSUE_SCOPE_CONFIGURED"),
                             (append, "PROJECT_ISSUE_BINDINGS_CONFIGURED")):
            native = hostops._supervisor_receipt(code, 17, self.SHA)
            with self.dispatch("write", "deploy_wakehub_supervisor") as (payload, env, output), \
                 patch.object(hostops, "_deploy_protected_supervisor", return_value=native):
                payload["issue"]["body"] = event("write", "deploy_wakehub_supervisor", params)["issue"]["body"]
                self.assertEqual(self.run_main("write", payload, output), 0)
                raw = output.read_text(encoding="utf-8")
                row = json.loads(raw)
                ctx = {"eventName": "issue_comment", "actor": hostops.OWNER, "ref": env["GITHUB_REF"],
                       "sha": self.SHA, "repo": {"owner": hostops.OWNER, "repo": "ai-commerce"},
                       "issue": {"number": 17}, "payload": payload}
                case = {"name": code, "ctx": ctx, "env": {**env, "HOSTOPS_BOUND_RECEIPT_FRESH": "true",
                        "GITHUB_WORKSPACE": str(MODULE.parents[3])}, "file": output.name,
                        "raw": raw, "expected": row, "accept": True}
                cases.append(case)
                for other in ("SUPERVISOR_STARTED_HEALTH_OBSERVED", "PROJECT_EF02_SCOPE_CONFIGURED",
                              "PROJECT_ISSUE_BINDINGS_CONFIGURED" if params == grant else "PROJECT_ISSUE_SCOPE_CONFIGURED"):
                    bad = copy.deepcopy(case)
                    bad.update(name=code + "_wrong_" + other, accept=False, raw=encode(dict(row, code=other)))
                    cases.append(bad)
                bad = copy.deepcopy(case)
                bad.update(name=code + "_private", accept=False, raw=encode(dict(row, bindings=[binding])))
                cases.append(bad)
                bad = copy.deepcopy(case)
                bad.update(name=code + "_wrong_params", accept=False)
                body = event("write", "deploy_wakehub_supervisor",
                             dict(params, arbitrary_config=True))["issue"]["body"]
                bad["ctx"]["payload"]["issue"]["body"] = body
                bad["raw"] = encode(dict(row, request_sha256=hashlib.sha256(body.encode()).hexdigest()))
                cases.append(bad)
                bad = copy.deepcopy(case)
                bad.update(name=code + "_invalid_selection", accept=False)
                invalid = copy.deepcopy(params)
                next(iter(invalid.values()))["repository_id"] = 42
                body = event("write", "deploy_wakehub_supervisor", invalid)["issue"]["body"]
                bad["ctx"]["payload"]["issue"]["body"] = body
                bad["raw"] = encode(dict(row, request_sha256=hashlib.sha256(body.encode()).hexdigest()))
                cases.append(bad)

        # Preserve the complete pre-existing supervisor native outcome matrix.
        # These operations are no longer eligible for the legacy sanitizer.
        def append_migrated_case(mode, operation, handler, native, name):
            with self.dispatch(mode, operation) as (payload, env, output), \
                 patch.object(hostops, handler, return_value=native):
                self.assertEqual(self.run_main(mode, payload, output), 0 if native["status"] == "OBSERVED" else 2)
                raw = output.read_text(encoding="utf-8")
                row = json.loads(raw)
                for key, value in native.items():
                    if key not in ("issue_number", "source_sha", "approval_channel"):
                        self.assertEqual(row[key], value)
                ctx = {
                    "eventName": env["GITHUB_EVENT_NAME"], "actor": hostops.OWNER,
                    "ref": env["GITHUB_REF"], "sha": self.SHA,
                    "repo": {"owner": hostops.OWNER, "repo": "ai-commerce"},
                    "issue": {"number": 17}, "payload": payload,
                }
                case = {"name": name, "ctx": ctx, "env": {**env, "HOSTOPS_BOUND_RECEIPT_FRESH": "true"},
                        "file": output.name, "raw": raw, "expected": row, "accept": True}
                cases.append(case)
                for key in ("private_path", "pid", "config", "xml", "sddl", "sid", "instance_guid", "nonce"):
                    tampered = copy.deepcopy(case)
                    tampered.update(name=name + "_private_" + key, accept=False,
                                    raw=encode({**row, key: "PRIVATE_SECRET"}))
                    cases.append(tampered)
                legacy = copy.deepcopy(case)
                legacy.update(name=name + "_legacy_rejected", accept=False, file="personal-hostops-result.json",
                              raw=encode(native))
                cases.append(legacy)

        for code, status in (
            ("SUPERVISOR_STARTED_HEALTH_OBSERVED", "OBSERVED"),
            ("SUPERVISOR_REUSED_HEALTH_OBSERVED", "OBSERVED"),
            ("SUPERVISOR_CHROME_HEALTH_ONLY_OBSERVED", "OBSERVED"),
            ("SUPERVISOR_START_UNKNOWN", "HOLD"),
            ("SUPERVISOR_TASK_CONFLICT", "HOLD"),
            ("SUPERVISOR_START_NOT_ATTEMPTED", "HOLD"),
            ("CDP_PROTOCOL_UNAVAILABLE", "HOLD"),
            ("SUPERVISOR_STARTED_HEALTH_OBSERVED+PROFILE_LOCK_HOLD", "HOLD"),
            ("SUPERVISOR_REUSED_HEALTH_OBSERVED+FOREIGN_PORT_OWNER", "HOLD"),
            ("LOCAL_CONFIG_REQUIRED", "HOLD"),
            ("LOCAL_CONFIG_STALE", "HOLD"),
            ("LOCAL_CONFIG_AMBIGUOUS", "HOLD"),
            ("PRIVATE_CONFIG_PATH", "HOLD"),
        ):
            native = hostops._supervisor_receipt(code, 17, self.SHA)
            self.assertEqual(native["status"], status)
            self.assertEqual(native["code"], "SUPERVISOR_RUNTIME_UNAVAILABLE" if code.startswith("PRIVATE") else code)
            append_migrated_case("write", "deploy_wakehub_supervisor", "_deploy_protected_supervisor", native, "deploy_" + code)

        for status, code in (("OBSERVED", "TASK_READY"),
                             ("OBSERVED", "TASK_INSTANCE_PRESENT"),
                             ("OBSERVED", "TASK_INSTANCE_PRESENT+ACTIVE_READ_CHECKS_COMPLETE+RUN_MATCH+MUTEX_ACTIVE+HEALTH_MATCH_LIVE+UPGRADE_ABSENT+ACTIVE_CONFIG_MATCH+CHROME_OWNED+GIT_HISTORY_REHASHED+ACTIVE_CUSTODY_READ_ONLY+LP_ABSENT+TP_PRESENT+PS_REQUESTED+JL_UNKNOWN_EFFECT"),
                             ("OBSERVED", "TASK_INSTANCE_PRESENT+CHROME_OBSERVATION_HOLD+RUN_MATCH+MUTEX_ACTIVE+HEALTH_MATCH_LIVE+UPGRADE_ABSENT"),
                             ("OBSERVED", "TASK_INSTANCE_PRESENT+POWERSHELL_UNAVAILABLE+RUN_MATCH+MUTEX_ACTIVE+HEALTH_MATCH_LIVE+UPGRADE_ABSENT"),
                             ("OBSERVED", "TASK_INSTANCE_PRESENT+ACTIVE_SOURCE_BATCH_TIMEOUT+RUN_MATCH+MUTEX_ACTIVE+HEALTH_MATCH_LIVE+UPGRADE_ABSENT"),
                             ("HOLD", "TASK_MISSING"),
                             ("HOLD", "TASK_DACL_REPR_MISMATCH"),
                             ("HOLD", "TASK_PRIOR_BOOTSTRAP_READY"),
                             ("HOLD", "PENDING_INTENT_PRESENT_TASK_READY"),
                             ("HOLD", "PENDING_INTENT_PRESENT+TASK_EXITED_NO_HEALTH+TASK_READY+PEND_WITH_GUID_PRIOR_SRC+MUTEX_INACTIVE+HEALTH_ABSENT+RUN_ABSENT+HIST_EXIT_2+LOG_EXIT_2"),
                             ("HOLD", "PENDING_INTENT_PRESENT+RUNEX_RETURNED_EXIT_UNPROVEN+TASK_READY+PEND_WITH_GUID_PRIOR_SRC+MUTEX_INACTIVE+HEALTH_ABSENT+RUN_ABSENT+HIST_EXIT_2+LOG_NO_MATCH"),
                             ("HOLD", "PENDING_INTENT_PRESENT+RUNEX_RETURNED_EXIT_UNPROVEN+TASK_PRIOR_BOOTSTRAP_READY+PEND_WITH_GUID_PRIOR_SRC+MUTEX_INACTIVE+HEALTH_ABSENT+RUN_ABSENT+HIST_EXIT_2+LOG_DISABLED+STARTUP_UNCORRELATED_ARGV_NONCE_NONCE_UNSUBSTITUTED"),
                             ("HOLD", "PENDING_INTENT_PRESENT+RUNEX_RETURNED_EXIT_UNPROVEN+TASK_READY+PEND_WITH_GUID_SAME_SRC+MUTEX_INACTIVE+HEALTH_ABSENT+RUN_ABSENT+HIST_EXIT_2+LOG_DISABLED+STARTUP_MATCH_OWNER_CONFIG_WINDOWS_INTERACTIVE_REQUIRED"),
                             ("HOLD", "PENDING_INTENT_PRESENT+UNKNOWN_NO_GUID_WEAK_EVIDENCE+TASK_READY+PEND_NO_GUID_PRIOR_SRC+MUTEX_INACTIVE+HEALTH_ABSENT+RUN_ABSENT+HIST_NEVER_RAN+LOG_EMPTY"),
                             ("HOLD", "PENDING_INTENT_PRESENT+UNKNOWN_EVIDENCE_UNAVAILABLE+TASK_READY+PEND_WITH_GUID_PRIOR_SRC+MUTEX_INACTIVE+HEALTH_MATCH_PROCESS_UNVERIFIED+RUN_ABSENT+HIST_EXIT_2+LOG_NO_MATCH")):
            native = {"status": status, "code": code, "operation": "wakehub_supervisor_task_probe",
                      "issue_number": 17, "source_sha": self.SHA, "remote_shell_enabled": False,
                      "approval_channel": "CHATGPT_TO_AI_COMMERCE_ISSUE"}
            append_migrated_case("read", "wakehub_supervisor_task_probe", "_probe_protected_supervisor_task",
                                 native, "task_probe_" + code)

        # Consume actual bound native output and validate the nested contract in
        # the same publisher script; the diagnostic values are offline fixtures.
        fixture = WakeHubOperationalSnapshotTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.write_reservation("1" * 64, "2" * 64, "SEND_RESERVED",
                                  document="a" * 64, payload_sha256="b" * 64)
        snapshot = dict(fixture.collect(), source_sha=self.SHA)
        nested = snapshot["wakehub_snapshot"]
        journal = nested["journal"]
        journal["recent"][0].update(correlation="MATCHED", execution_id="a" * 32,
                                    checkpoint="b" * 64, operation_correlation="UNAVAILABLE")
        now = nested["observed_at_ms"]
        journal.update(project_timing="OBSERVED", project_agy="UNKNOWN", project_diagnostic={
            "producer": "WakeHubProjectDiagnostic.v1",
            "decision_id": "1" * 64, "packet_id": "2" * 64,
            "reservation_id": "3" * 64, "payload_sha256": "b" * 64,
            "phases": {
                "PREFLIGHT": {"observed_at_ms": now, "status": "READY",
                              "elapsed_ms": {"T05_COMPOSER_READY": 12}},
                "NATIVE_SEND": {"observed_at_ms": now, "status": "SEND_BUTTON_UNPROVEN",
                                "elapsed_ms": {"T06_INSERTED": 3583, "FIXED_SETTLE_RETURNED": 5084}},
            },
            "agy": {"call_boundary_at_ms": now - 1, "observed_at_ms": now,
                    "status": "UNKNOWN", "code": "AGY_TIMEOUT", "elapsed_ms": 12},
        })
        native_phase = journal["project_diagnostic"]["phases"]["NATIVE_SEND"]
        native_phase["status"] = "RETURNED"
        hostops._validate_wakehub_operational_snapshot(snapshot)
        native_phase["status"] = "SEND_BUTTON_UNPROVEN"
        hostops._validate_wakehub_operational_snapshot(snapshot)
        for name, native, status in (
            ("snapshot_observed", snapshot, "OBSERVED"),
            ("snapshot_blocked", dict(snapshot, source_sha="0" * 40), "BLOCKED"),
        ):
            with self.dispatch("read", "wakehub_operational_snapshot") as (payload, env, output), \
                 patch.object(hostops, "_collect_wakehub_operational_snapshot", return_value=copy.deepcopy(native)):
                self.assertEqual(self.run_main("read", payload, output), 0 if status == "OBSERVED" else 2)
                raw = output.read_text(encoding="utf-8")
                row = json.loads(raw)
                self.assertEqual(row["status"], status)
                ctx = {"eventName": "issues", "actor": hostops.OWNER,
                       "ref": env["GITHUB_REF"], "sha": self.SHA,
                       "repo": {"owner": hostops.OWNER, "repo": "ai-commerce"},
                       "issue": {"number": 17}, "payload": payload}
                case = {"name": name, "ctx": ctx,
                        "env": {**env, "HOSTOPS_BOUND_RECEIPT_FRESH": "true",
                                "GITHUB_WORKSPACE": str(MODULE.parents[3])},
                        "file": output.name, "raw": raw, "expected": row, "accept": True}
                cases.append(case)

                def reject_snapshot(suffix, mutate):
                    bad = copy.deepcopy(case)
                    bad.update(name=name + "_" + suffix, accept=False)
                    mutate(bad)
                    cases.append(bad)

                def change_row(bad, mutate):
                    changed = json.loads(bad["raw"])
                    mutate(changed)
                    bad["raw"] = encode(changed)

                reject_snapshot("legacy", lambda b: b.update(file="personal-hostops-result.json"))
                reject_snapshot("stale_run", lambda b: change_row(b, lambda x: x.update(run_id="938")))
                reject_snapshot("no_fresh", lambda b: b["env"].update(HOSTOPS_BOUND_RECEIPT_FRESH=""))
                reject_snapshot("unknown_top", lambda b: change_row(b, lambda x: x.update(content_utf8="SECRET")))
                reject_snapshot("oversize", lambda b: b.update(raw=b["raw"] + " " * 8192))
                if status == "OBSERVED":
                    reject_snapshot("unknown_nested", lambda b: change_row(b, lambda x:
                        x["wakehub_snapshot"]["journal"].update(raw="SECRET")))
                    reject_snapshot("private_reservation", lambda b: change_row(b, lambda x:
                        x["wakehub_snapshot"]["journal"]["recent"][0].update(chat_url="SECRET")))
                    reject_snapshot("false_invoked", lambda b: change_row(b, lambda x:
                        x["wakehub_snapshot"]["journal"].update(project_agy="INVOKED")))
                    reject_snapshot("invented_timing", lambda b: change_row(b, lambda x:
                        x["wakehub_snapshot"]["journal"]["project_diagnostic"]["phases"]["PREFLIGHT"]["elapsed_ms"].update(
                            T06_INSERTED=12)))
                    reject_snapshot("raw_native_reason", lambda b: change_row(b, lambda x:
                        x["wakehub_snapshot"]["journal"]["project_diagnostic"]["phases"]["NATIVE_SEND"].update(
                            status="PRIVATE DOM TEXT")))
                    reject_snapshot("false_native_completion", lambda b: change_row(b, lambda x:
                        x["wakehub_snapshot"]["journal"]["project_diagnostic"]["phases"]["NATIVE_SEND"][
                            "elapsed_ms"].update(T12_UI_FINISHED=5090)))
                    reject_snapshot("bad_validator_checkout", lambda b:
                        b["env"].update(GITHUB_WORKSPACE=str(output.parent / "absent")))
                else:
                    reject_snapshot("unapproved_code", lambda b: change_row(b, lambda x: x.update(code="PRIVATE_SECRET")))
                    reject_snapshot("blocked_nested", lambda b: change_row(b, lambda x:
                        x.update(wakehub_snapshot=snapshot["wakehub_snapshot"])))

        harness = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const path = require('path');
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
const run = new AsyncFunction('require', 'context', 'github', 'core', 'process', input.script);
(async () => {
  const results = [];
  for (const c of input.cases) {
    const posted = [], errors = [];
    const read = name => {
      if (name !== path.join(c.env.RUNNER_TEMP, c.file)) throw new Error('file absent');
      return c.raw;
    };
    const fakeRequire = name => name === 'fs' ? {
      lstatSync: p => ({isFile: () => true, nlink: 1, size: Buffer.byteLength(read(p), 'utf8')}),
      readFileSync: read,
    } : require(name);
    await run(fakeRequire, c.ctx, {rest: {issues: {createComment: async row => posted.push(row)}}},
      {setFailed: code => errors.push(code)}, {env: c.env});
    results.push({name: c.name, posted, errors});
  }
  console.log(JSON.stringify(results));
})().catch(() => { process.exitCode = 1; });
"""
        results = []
        chunk_size = 4
        for start in range(0, len(cases), chunk_size):
            batch = cases[start:start + chunk_size]
            result = subprocess.run([node, "-e", harness], input=encode({"script": script, "cases": batch}),
                                    capture_output=True, text=True, encoding="utf-8", timeout=60, check=True)
            batch_results = json.loads(result.stdout)
            self.assertEqual(len(batch_results), len(batch))
            results.extend(batch_results)
        self.assertEqual(len(results), len(cases))
        for case, observed in zip(cases, results):
            with self.subTest(case=case["name"]):
                self.assertEqual(observed["name"], case["name"])
                if case["accept"]:
                    self.assertEqual(observed["errors"], [])
                    self.assertEqual(len(observed["posted"]), 1)
                    post = observed["posted"][0]
                    self.assertEqual(post["issue_number"], 17)
                    header, body = post["body"].split("\n", 1)
                    self.assertEqual(header, "AI_COMMERCE_PERSONAL_HOSTOPS_RESULT_V1")
                    self.assertEqual(json.loads(body), case["expected"])
                else:
                    self.assertEqual(observed["posted"], [])
                    self.assertEqual(observed["errors"], ["INVALID_PUBLIC_BOUND_HOSTOPS_RECEIPT"])

    def test_invalid_output_and_missing_workflow_binding_stop_before_effect(self):
        mode = "write"
        with self.dispatch(mode, "git_sync_main") as (payload, env, output), patch.object(hostops, "_sync_main") as native:
            for name in ("personal-hostops-result-936-1.json", "personal-hostops-result-937-2.json"):
                stale = output.with_name(name)
                self.assertEqual(self.run_main(mode, payload, stale), 2)
                self.assertFalse(stale.exists())
            for key, value in (
                ("GITHUB_EVENT_NAME", "issues"), ("GITHUB_EVENT_PATH", str(output.parent / "event.json")),
                ("GITHUB_WORKFLOW_REF", "unreviewed"), ("GITHUB_RUN_ID", "0937"), ("GITHUB_RUN_ATTEMPT", "2"),
                ("HOSTOPS_NATIVE_WORKFLOW_SHA", "b" * 40), ("GITHUB_WORKFLOW_SHA", ""),
                ("GITHUB_SHA", "b" * 40), ("GITHUB_REPOSITORY_ID", ""), ("GITHUB_REPOSITORY_OWNER_ID", "42"),
            ):
                with self.subTest(key=key), patch.dict(env, {key: value}):
                    target = output.with_name("personal-hostops-result-937-2.json") if key == "GITHUB_RUN_ATTEMPT" else output
                    self.assertEqual(self.run_main(mode, payload, target), 2)
                    self.assertFalse(target.exists())
            with patch.object(hostops, "_exec_v1_no_reparse", side_effect=lambda path: path != output):
                self.assertEqual(self.run_main(mode, payload, output), 2)
            self.assertFalse(output.exists())
            with output.open("xb"):
                pass
            self.assertEqual(self.run_main(mode, payload, output), 2)
            self.assertEqual(output.read_bytes(), b"")
            native.assert_not_called()

    def test_forged_event_identity_request_and_approval_stop_before_effect(self):
        mode = "write"
        with self.dispatch(mode, "git_sync_main") as (payload, _, output), patch.object(hostops, "_sync_main") as native:
            for section, field, bad in (
                ("repository", "id", float(self.REPO_ID)), ("sender", "id", 42),
                ("issue", "id", None), ("issue", "number", 18), ("issue", "body", "{}"),
                ("comment", "id", True), ("comment", "body", "APPROVE WRITE #18"),
                ("comment", "user", {"id": 42, "login": hostops.OWNER}),
                ("comment", "issue_url", payload["issue"]["url"] + "0"),
                ("comment", "created_at", None), ("comment", "updated_at", "2026-12-05T01:02:04Z"),
            ):
                with self.subTest(section=section, field=field), patch.dict(payload[section], {field: bad}):
                    self.assertEqual(self.run_main(mode, payload, output), 2)
                    self.assertFalse(output.exists())
            native.assert_not_called()

        with self.dispatch("read", "wakehub_supervisor_task_probe") as (payload, _, output), \
             patch.object(hostops, "_probe_protected_supervisor_task") as native:
            payload["comment"] = {"id": 43}
            self.assertEqual(self.run_main("read", payload, output), 2)
            self.assertFalse(output.exists())
            native.assert_not_called()

    def test_legacy_receipts_keep_the_same_bytes_and_unrelated_ops_cannot_bind(self):
        for mode, operation in (("write", "git_sync_main"), ("read", "inventory")):
            with self.subTest(operation=operation), self.dispatch(mode, operation) as (payload, env, output), \
                 patch.object(hostops, "perform", return_value={"status": "OBSERVED", "operation": operation}) as native:
                legacy = output.with_name("personal-hostops-result.json")
                del env["GITHUB_REPOSITORY_ID"]
                channel = "OWNER_GITHUB_COMMENT" if mode == "write" else "CHATGPT_TO_AI_COMMERCE_ISSUE"
                self.assertEqual(self.run_main(mode, payload, legacy), 0)
                expected = (f'{{"status":"OBSERVED","operation":"{operation}","issue_number":17,'
                            f'"approval_channel":"{channel}","remote_shell_enabled":false,"source_sha":"{self.SHA}"}}')
                self.assertEqual(legacy.read_bytes(), (expected + os.linesep).encode("utf-8"))
                native.assert_called_once()
                if operation == "inventory":
                    env["GITHUB_REPOSITORY_ID"] = str(self.REPO_ID)
                    self.assertEqual(self.run_main(mode, payload, output), 2)
                    self.assertFalse(output.exists())
                    native.assert_called_once()


class WakeHubProjectActivationTests(unittest.TestCase):
    """Offline project dispatch using the protected workflow's event and receipt paths."""

    @contextmanager
    def dispatch(self, *, allow_start=False, allow_rebind=False):
        operation = "activate_wakehub_project"
        parameters = {"allow_setup_chrome_start": True} if allow_start else {}
        if allow_rebind:
            parameters["allow_demand_task_rebind"] = True
        payload = event("write", operation, parameters)
        now = "2026-11-29T01:02:03Z"
        payload["comment"].update(id=43, created_at=now, updated_at=now)
        payload["issue"]["id"] = 97
        owner_metadata = {"id": 31, "type": "User"}
        if allow_rebind:
            # Synthetic webhook metadata keeps the fixed Issue body small.
            def user_metadata(login, user_id):
                url = f"https://api.github.com/users/{login}"
                return dict(login=login, id=user_id, type="User", url=url, site_admin=False, gravatar_id="",
                            avatar_url=f"https://avatars.githubusercontent.com/u/{user_id}?v=4",
                            html_url=f"https://github.com/{login}", followers_url=f"{url}/followers",
                            following_url=f"{url}/following{{/other_user}}", gists_url=f"{url}/gists{{/gist_id}}",
                            starred_url=f"{url}/starred{{/owner}}{{/repo}}", subscriptions_url=f"{url}/subscriptions",
                            organizations_url=f"{url}/orgs", repos_url=f"{url}/repos",
                            events_url=f"{url}/events{{/privacy}}", received_events_url=f"{url}/received_events")

            owner_metadata = user_metadata(hostops.OWNER, 31)
            repo_url = f"https://api.github.com/repos/{hostops.REPO}"
            payload["repository"].update({
                f"{name}_url": f"{repo_url}/{name}"
                for name in ("assignees", "branches", "collaborators", "comments", "commits", "contents",
                             "deployments", "downloads", "events", "forks", "hooks", "issues", "keys", "labels",
                             "languages", "milestones", "pulls", "releases", "stargazers", "statuses", "tags",
                             "teams", "topics", "contributors", "subscribers", "subscription")
            })
            payload["issue"]["assignees"] = [
                user_metadata(f"fixture-contributor-{index}", 100 + index) for index in range(10)
            ]
        for user in (payload["repository"]["owner"], payload["issue"]["user"],
                     payload["comment"]["user"], payload["sender"]):
            user.update(owner_metadata)
        sha = "a" * 40
        env = {
            "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "issue_comment", "GITHUB_REPOSITORY": hostops.REPO,
            "GITHUB_REPOSITORY_OWNER": hostops.OWNER, "GITHUB_ACTOR": hostops.OWNER,
            "GITHUB_TRIGGERING_ACTOR": hostops.OWNER, "GITHUB_REF": "refs/heads/main",
            "GITHUB_WORKFLOW_REF": hostops.REPO + "/.github/workflows/issue-ingress.yml@refs/heads/main",
            "RUNNER_ENVIRONMENT": "self-hosted", "RUNNER_NAME": "AI-COMMERCE-HOSTOPS-01",
            "GITHUB_RUN_ID": "937", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": sha,
            "GITHUB_WORKFLOW_SHA": sha, "HOSTOPS_NATIVE_WORKFLOW_SHA": sha,
            "HOSTOPS_WAKEHUB_ENROLLMENT_DISPATCH": "WakeHubChatEnrollment.v1",
        }
        request = hostops.parse_event(payload, "write")
        with tempfile.TemporaryDirectory() as directory:
            runner = Path(directory).resolve()
            temp = runner / "_work/_temp"
            workspace = runner / "_work/ai-commerce/ai-commerce"
            event_path = temp / "_github_workflow/event.json"
            event_path.parent.mkdir(parents=True)
            event_path.write_bytes(json.dumps(payload, indent=2).encode("utf-8"))
            env.update(RUNNER_TEMP=str(temp), GITHUB_EVENT_PATH=str(event_path), GITHUB_WORKSPACE=str(workspace))
            with patch.object(hostops, "os", SimpleNamespace(name="nt", environ=env)), \
                 patch.object(hostops, "_EXEC_V1_RUNNER_ROOT", runner), \
                 patch.object(hostops, "__file__", str(workspace / hostops._EXEC_V1_SOURCE_PATH)):
                yield payload, env, hostops._project_activation_receipt(request, payload), temp

    def test_requires_exact_setup_grant_and_owner_comment(self):
        operation = "activate_wakehub_project"
        parsed = hostops.parse_event(event("write", operation, {}), "write")
        with self.assertRaisesRegex(hostops.Denied, "^PROTECTED_HOSTOPS_ONLY$"):
            hostops.perform(parsed)
        with self.assertRaisesRegex(hostops.Denied, "^INVALID_PARAMETERS$"):
            hostops.parse_event(event("write", operation, {"project_id": "private"}), "write")
        for parameter in ("allow_setup_chrome_start", "allow_demand_task_rebind"):
            for invalid in (False, 1, "true"):
                with self.assertRaisesRegex(hostops.Denied, "^INVALID_PARAMETERS$"):
                    hostops.parse_event(event("write", operation, {parameter: invalid}), "write")
        with self.assertRaisesRegex(hostops.Denied, "^INVALID_PARAMETERS$"):
            hostops.parse_event(event("write", operation, {
                "allow_setup_chrome_start": True, "allow_demand_task_rebind": True}), "write")
        with self.assertRaisesRegex(hostops.Denied, "^EXACT_WRITE_APPROVAL_REQUIRED$"):
            hostops.parse_event(event("write", operation, {}, comment="APPROVE WRITE #18"), "write")

    def test_generic_wrong_marker_and_wrong_binding_never_reach_native(self):
        with self.dispatch() as (payload, env, receipt, temp), \
             patch.object(hostops, "_project_activation_outcome") as native:
            output = temp / "personal-hostops-project-activation-937-1.json"
            for marker in (None, "WakeHubChatEnrollment.v1"):
                if marker is not None:
                    env[hostops._PROJECT_DISPATCH_ENV] = marker
                self.assertEqual(hostops._write_project_activation(payload, receipt, output), 2)
                self.assertEqual(receipt["code"], "PROTECTED_HOSTOPS_ONLY")
                self.assertFalse(output.exists())
            env[hostops._PROJECT_DISPATCH_ENV] = hostops._PROJECT_DISPATCH
            for bad_output in (temp / "personal-hostops-result.json",
                               temp / "personal-hostops-project-activation-937-2.json"):
                self.assertEqual(hostops._write_project_activation(payload, receipt, bad_output), 2)
                self.assertFalse(bad_output.exists())
            for key, bad in (("HOSTOPS_NATIVE_WORKFLOW_SHA", "b" * 40), ("GITHUB_RUN_ATTEMPT", "2"),
                             ("RUNNER_NAME", "AI-COMMERCE-EF02-02")):
                with patch.dict(env, {key: bad}):
                    self.assertEqual(hostops._write_project_activation(payload, receipt, output), 2)
            self.assertFalse(output.exists())
            native.assert_not_called()

    def test_verified_synthetic_dispatch_binds_receipt_and_excludes_replay(self):
        self.check_verified_dispatch(allow_start=False)

    def test_verified_synthetic_setup_start_keeps_unknown_receipt(self):
        self.check_verified_dispatch(allow_start=True)

    def test_verified_synthetic_dispatch_binds_rebind_only(self):
        self.check_verified_dispatch(allow_start=False, allow_rebind=True)

    def test_browser_observation_hold_allows_project_validation_and_rebind(self):
        health = "CHROME_OBSERVATION_HOLD"
        self.check_verified_dispatch(allow_start=False, allow_rebind=True, supervisor_health=health)
        self.check_verified_dispatch(allow_start=False, health_refresh={"health": health})

    def test_activation_uses_latest_coherent_heartbeat(self):
        for refresh, reason in (
            ({"health": "PROFILE_LOCK_HOLD"}, "HEALTH_STATUS_UNVERIFIED"),
            ({"pid": 6}, "HEALTH_IDENTITY_MISMATCH"),
            ({"created": 2}, "HEALTH_IDENTITY_MISMATCH"),
            ({"mode": "OPERATIONAL_TICK_V1"}, "HEALTH_IDENTITY_MISMATCH"),
            ({"nonce": "f" * 32}, "HEALTH_IDENTITY_MISMATCH"),
            ({"observed_ns": 99_999_999_899}, "HEALTH_TIME_REGRESSED"),
            ({"observed_ns": 100_000_000_001}, "HEALTH_TIME_FUTURE"),
        ):
            with self.subTest(reason=reason, refresh=refresh):
                self.check_verified_dispatch(allow_start=False, health_refresh=refresh,
                    hold="SUPERVISOR_ACTIVE_UNVERIFIED", reads=2, diagnostic=("SUPERVISOR_INITIAL", reason))

    def test_supervisor_predicates_fail_closed_with_fixed_diagnostics(self):
        for fault, reason in (
            ("run-absent", "RUN_ABSENT"), ("run-foreign", "RUN_PIN_MISMATCH"),
            ("health-absent", "HEALTH_ABSENT"), ("health-malformed", "HEALTH_MALFORMED"),
            ("health-stale", "HEALTH_STALE"), ("health-process", "HEALTH_PROCESS_UNVERIFIED"),
            ("health-process-exited", "HEALTH_PROCESS_UNVERIFIED"),
            ("mutex", "MUTEX_INACTIVE"), ("start-pending", "START_PENDING"),
            ("upgrade-pending", "UPGRADE_PENDING"), ("wrong-task", "TASK_INSTANCE_MISMATCH"),
            ("config-drift", "CONFIG_DRIFT"), ("config-error", "CONFIG_UNREADABLE"),
        ):
            with self.subTest(fault=fault):
                self.check_verified_dispatch(allow_start=False, fault=fault, hold="SUPERVISOR_ACTIVE_UNVERIFIED",
                                             reads=2, diagnostic=("SUPERVISOR_INITIAL", reason))
        for fault, reason in (("run-foreign", "RUN_DRIFT"), ("health-process", "HEALTH_PROCESS_UNVERIFIED"),
                              ("health-regressed", "HEALTH_TIME_REGRESSED"), ("config-drift", "CONFIG_DRIFT"),
                              ("upgrade-pending", "UPGRADE_PENDING")):
            with self.subTest(revalidation=fault):
                self.check_verified_dispatch(allow_start=False, fault=fault, final=True,
                    hold="SUPERVISOR_ACTIVE_UNVERIFIED", reads=2, diagnostic=("SUPERVISOR_AUTHORIZE", reason))

    def test_supervisor_slots_preserve_busy_and_preflight_holds(self):
        self.check_verified_dispatch(allow_start=False, fault="deploy-busy",
            preflight_hold=("SUPERVISOR_ACTIVE", "PROJECT_DEMAND_TASK_UNPROVEN"), reads=2,
            diagnostic=("SUPERVISOR_SLOT", "DEPLOY_SLOT_BUSY"))
        self.check_verified_dispatch(allow_start=False, fault="tick-unavailable", hold="SUPERVISOR_ACTIVE_UNVERIFIED",
                                     reads=2, diagnostic=("SUPERVISOR_SLOT", "TICK_SLOT_UNAVAILABLE"))

    def test_project_dispatch_distinguishes_enrollment_history_from_possible_send(self):
        for fault in ("enrollment-prepare", "enrollment-retired-prepare", "enrollment-orphan-terminal",
                      "enrollment-current-terminal", "enrollment-retired-verified"):
            with self.subTest(fault=fault):
                self.check_verified_dispatch(allow_start=False, fault=fault)
        for fault, reason in (
            ("enrollment-pending", "ENROLLMENT_SEND_PENDING"), ("enrollment-expired", "ENROLLMENT_SEND_UNRESOLVED"),
            ("enrollment-retired-pending", "ENROLLMENT_SEND_UNRESOLVED"),
            ("enrollment-wrong-pid", "ENROLLMENT_SEND_PENDING"),
            ("enrollment-orphan-unknown", "ENROLLMENT_UNKNOWN_EFFECT"),
            ("enrollment-malformed-intent", "ENROLLMENT_INTENT_MALFORMED"),
            ("enrollment-malformed-receipt", "ENROLLMENT_RECEIPT_MALFORMED"),
            ("enrollment-read-error", "ENROLLMENT_MAILBOX_UNREADABLE"),
        ):
            with self.subTest(fault=fault):
                self.check_verified_dispatch(allow_start=False, fault=fault, hold="SUPERVISOR_ACTIVE_UNVERIFIED",
                                             reads=2, diagnostic=("SUPERVISOR_INITIAL", reason))

    def test_verified_synthetic_dispatch_projects_preflight_holds(self):
        for internal in (
            "AUTOSTART_RUNTIME_UNAVAILABLE", "CHROME_DEMAND_TASK_BUSY",
            "PROJECT_DEMAND_DEFINITION_UNPROVEN", "PROJECT_DEMAND_ACTION_UNPROVEN",
            "PROJECT_DEMAND_TASK_CONFLICT", "PROJECT_DEMAND_CLAIM_UNRESOLVED",
            "PROJECT_DEMAND_SNAPSHOT_DRIFT", "PROJECT_CONFIG_CONFLICT", "WINDOWS_OWNER_CONTEXT_UNVERIFIED",
        ):
            with self.subTest(internal=internal):
                public = internal if internal in {"PROJECT_CONFIG_CONFLICT", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"} else (
                    "PROJECT_DEMAND_TASK_UNPROVEN"
                )
                for allow_rebind in (False, True):
                    self.check_verified_dispatch(allow_start=False, allow_rebind=allow_rebind,
                                                 preflight_hold=(internal, public))

    def test_verified_synthetic_dispatch_keeps_rebind_unknown(self):
        self.check_verified_dispatch(allow_start=False, allow_rebind=True,
                                     uncertain_code="PROJECT_DEMAND_REBIND_UNKNOWN")

    def test_exec_v1_event_reader_limit_is_exact(self):
        with self.dispatch() as (payload, env, _, _):
            event_path = Path(env["GITHUB_EVENT_PATH"])
            boundary = event_path.read_bytes().ljust(16_384, b" ")
            event_path.write_bytes(boundary)
            self.assertEqual(hostops._exec_v1_read_event(event_path), payload)
            event_path.write_bytes(boundary + b" ")
            with self.assertRaisesRegex(hostops.Denied, "^PAYLOAD_OVERSIZED_OR_INVALID$"):
                hostops._exec_v1_read_event(event_path)

    def test_project_activation_keeps_separate_webhook_limit(self):
        with self.dispatch() as (payload, env, _, _):
            event_path = Path(env["GITHUB_EVENT_PATH"])
            boundary = event_path.read_bytes().ljust(25 * 1024 * 1024, b" ")
            event_path.write_bytes(boundary)
            with self.assertRaisesRegex(hostops.Denied, "^PAYLOAD_OVERSIZED_OR_INVALID$"):
                hostops._exec_v1_read_event(event_path)
            limit = hostops._PROJECT_ACTIVATION_MAX_EVENT_BYTES
            self.assertEqual(hostops._exec_v1_read_event(event_path, max_bytes=limit), payload)
            event_path.write_bytes(boundary + b" ")
            with self.assertRaisesRegex(hostops.Denied, "^PAYLOAD_OVERSIZED_OR_INVALID$"):
                hostops._exec_v1_read_event(event_path, max_bytes=limit)

    def test_custody_and_approval_fail_closed(self):
        source = "SOURCE_CUSTODY_UNVERIFIED"
        approval = "WAKEHUB_PROJECT_APPROVAL_UNVERIFIED"
        expired = "WAKEHUB_PROJECT_APPROVAL_EXPIRED"
        for fault, final, code, reads in (
            ("wrong-path", False, "PROTECTED_HOSTOPS_ONLY", 2),
            ("wrong-path", True, "PROTECTED_HOSTOPS_ONLY", 2),
            ("reparse-parent", False, "PROTECTED_HOSTOPS_ONLY", 2),
            ("reparse-parent", True, "PROTECTED_HOSTOPS_ONLY", 2),
            ("missing-file", False, source, 2),
            ("hardlink", False, source, 2),
            ("hardlink", True, source, 2),
            ("oversized-event", False, source, 2),
            ("oversized-event", True, source, 2),
            ("empty-event", False, source, 2),
            ("empty-event", True, source, 2),
            ("invalid-json", False, source, 2),
            ("invalid-json", True, source, 2),
            ("invalid-utf8", False, source, 2),
            ("invalid-utf8", True, source, 2),
            ("duplicate-key", False, source, 2),
            ("duplicate-key", True, source, 2),
            ("changed-event", False, source, 2),
            ("missing-file", True, source, 2),
            ("changed-event", True, source, 2),
            ("source-drift", True, source, 2),
            ("wrong-owner", True, "WINDOWS_OWNER_CONTEXT_UNVERIFIED", 2),
            ("rest-unavailable", False, approval, 1),
            ("rest-incomplete", True, approval, 3),
            ("rest-grant-number", False, approval, 2),
            ("rest-edited-comment", True, approval, 4),
            ("expired", False, expired, 0),
            ("expired", True, expired, 2),
        ):
            with self.subTest(fault=fault, final=final):
                self.check_verified_dispatch(allow_start=False, allow_rebind=True, fault=fault,
                                             final=final, hold=code, reads=reads)

    def check_verified_dispatch(self, *, allow_start, allow_rebind=False, fault=None, final=False,
                                hold=None, reads=4, preflight_hold=None, uncertain_code=None, supervisor_health=None,
                                health_refresh=None, diagnostic=None):
        from ai_commerce.hostops_v3 import contract, security
        from ai_commerce.wakehub_runtime import runner as runtime

        with self.dispatch(allow_start=allow_start, allow_rebind=allow_rebind) as (
            payload, env, receipt, temp
        ), ExitStack() as stack:
            env[hostops._PROJECT_DISPATCH_ENV] = hostops._PROJECT_DISPATCH
            output = temp / "personal-hostops-project-activation-937-1.json"
            root = hostops.ROOTS["workspace"]
            sha = env["GITHUB_SHA"]
            owner = (temp, 7, "S-1-5-21-17")
            desktop = "d" * 64
            config, pin = temp / "chrome.json", "e" * 64
            run = dict(source_sha=sha, source_digest="b" * 64, desktop=desktop, session=owner[1], sid=owner[2],
                       config=str(config), config_digest=pin, nonce="c" * 32,
                       instance="12345678-1234-1234-1234-123456789abc")
            api = f"{runtime._API}/repos/{runtime.REPOSITORY}"
            issue_url = f"{api}/issues/17"
            comment_url = f"{api}/issues/comments/43"
            github = {issue_url: dict(payload["issue"], url=issue_url, repository_url=api),
                      comment_url: dict(payload["comment"], url=comment_url, issue_url=issue_url)}
            event_path = Path(env["GITHUB_EVENT_PATH"])
            if allow_rebind and fault is None:
                self.assertGreater(event_path.stat().st_size, 16_384)
                compact = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                self.assertLessEqual(len(compact), 16_384)
                self.assertLess(len(payload["issue"]["body"].encode("utf-8")), 12_000)
                with self.assertRaisesRegex(hostops.Denied, "^PAYLOAD_OVERSIZED_OR_INVALID$"):
                    hostops._exec_v1_read_event(event_path)
            acl = Mock(side_effect=contract.Denied("ACL_UNSAFE"))
            source_pin = Mock(return_value=run["source_digest"])
            native_owner = Mock(return_value=owner)
            owner_session = Mock(return_value=(owner, desktop))
            issued = int(runtime._timestamp(payload["comment"]["created_at"])) * 1000
            clock = Mock(return_value=issued * 1_000_000)
            now = 100_000_000_000
            health = supervisor_health or ("CHROME_ABSENT" if allow_start or allow_rebind else "CHROME_OWNED")
            health_row = {**{key: run[key] for key in (*runtime._ENROLLMENT_PINS, "config_digest")},
                          "pid": 5, "created": 1, "mode": runtime._CHROME_HEALTH_ONLY,
                          "health": health, "observed_ns": now - 100}
            deployment = {"Run": json.dumps(run), "Health": json.dumps(health_row)}
            health_reads = count()
            active = Mock(return_value=True)
            process = Mock(return_value=health_row["created"])
            task = Mock(return_value=run["instance"])
            resolved = Mock(return_value=(config, pin))
            entered, released = [], []

            @contextmanager
            def slot(name):
                entered.append(name)
                if fault == "deploy-busy" and name == runtime._SUPERVISOR_DEPLOY_MUTEX:
                    raise runtime.RuntimeHold("SUPERVISOR_ACTIVE")
                if fault == "tick-unavailable" and name == runtime._SUPERVISOR_TICK_MUTEX:
                    raise OSError("private slot details")
                try:
                    yield
                finally:
                    released.append(name)

            def registry(name):
                if name == "Health" and health_refresh is not None and next(health_reads) == 1:
                    deployment[name] = json.dumps(health_row | {"observed_ns": now - 1} | health_refresh)
                if name in (runtime._ENROLLMENT_INTENT, runtime._ENROLLMENT_RECEIPT):
                    self.assertFalse(allow_rebind, "task-only rebind read legacy enrollment")
                    if fault == "enrollment-read-error":
                        raise OSError("private enrollment details")
                return deployment.get(name)

            def enrollment(*, prepare=False, retired=False, expired=False, orphan=False, code=None, pid=5):
                start = issued - runtime._ENROLLMENT_LEASE_MS if expired else issued
                intent = {**{key: run[key] for key in runtime._ENROLLMENT_PINS},
                          "schema": runtime._ENROLLMENT_SCHEMA, "issue_number": 1, "comment_id": 2,
                          "selection_id": None if prepare else "f" * 64, "issued_ms": start,
                          "expires_ms": start + runtime._ENROLLMENT_LEASE_MS}
                if retired:
                    intent["nonce"] = "a" * 32
                if not orphan:
                    deployment[runtime._ENROLLMENT_INTENT] = json.dumps(intent)
                if code is not None:
                    deployment[runtime._ENROLLMENT_RECEIPT] = json.dumps(
                        {"intent": runtime.digest(intent), "pid": pid, "code": code})

            real_lstat = type(event_path).lstat

            def reparse_parent(path):
                if path == event_path.parent:
                    return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return real_lstat(path)

            def read_api(request, *, timeout):
                self.assertEqual((request.get_method(), timeout), ("GET", 4))
                self.assertIsNone(request.get_header("Authorization"))
                return BytesIO(json.dumps(github[request.full_url]).encode("utf-8"))

            rest_open = Mock(side_effect=read_api)
            numeric_grant = json.loads(payload["issue"]["body"])
            numeric_grant["parameters"]["allow_demand_task_rebind"] = 1

            def oversize_event():
                # Trailing JSON whitespace makes a valid webhook one byte over 25 MiB.
                with event_path.open("ab") as stream:
                    stream.write(b" " * (26_214_401 - stream.tell()))

            faults = {
                "wrong-path": lambda: env.update(GITHUB_EVENT_PATH=str(output)),
                "reparse-parent": lambda: stack.enter_context(patch.object(type(event_path), "lstat", reparse_parent)),
                "missing-file": event_path.unlink,
                "hardlink": lambda: os.link(event_path, event_path.with_name("second-link.json")),
                "oversized-event": oversize_event,
                "empty-event": lambda: event_path.write_bytes(b""),
                "invalid-json": lambda: event_path.write_bytes(b"{private fixture details"),
                "invalid-utf8": lambda: event_path.write_bytes(b"\xff" + event_path.read_bytes()),
                "duplicate-key": lambda: event_path.write_text(
                    '{"action":"created",' + json.dumps(payload)[1:], encoding="utf-8"),
                "changed-event": lambda: event_path.write_text(
                    json.dumps(dict(payload, changed="private fixture details")), encoding="utf-8"),
                "source-drift": lambda: setattr(source_pin, "return_value", "f" * 64),
                "wrong-owner": lambda: setattr(owner_session, "return_value", ((temp, 8, owner[2]), desktop)),
                "rest-unavailable": lambda: setattr(rest_open, "side_effect", URLError("private REST details")),
                "rest-incomplete": lambda: setattr(rest_open, "side_effect", IncompleteRead(b"private REST details")),
                "rest-grant-number": lambda: github[issue_url].update(body=json.dumps(numeric_grant)),
                "rest-edited-comment": lambda: github[comment_url].update(updated_at="2026-11-29T01:02:04Z"),
                "expired": lambda: setattr(clock, "return_value", (issued + runtime._ENROLLMENT_LEASE_MS) * 1_000_000),
                "run-absent": lambda: deployment.pop("Run"),
                "run-foreign": lambda: deployment.update(Run=json.dumps(dict(run, source_sha="0" * 40))),
                "health-absent": lambda: deployment.pop("Health"),
                "health-malformed": lambda: deployment.update(Health="private malformed health"),
                "health-stale": lambda: deployment.update(Health=json.dumps(dict(health_row, observed_ns=0))),
                "health-regressed": lambda: deployment.update(Health=json.dumps(dict(health_row, observed_ns=now - 101))),
                "health-process": lambda: setattr(process, "side_effect", OSError("private process details")),
                "health-process-exited": lambda: setattr(process, "side_effect", [1, OSError("private exit details")]),
                "mutex": lambda: setattr(active, "return_value", False),
                "start-pending": lambda: deployment.update(StartPending="private pending record"),
                "upgrade-pending": lambda: deployment.update(UpgradePending="private pending record"),
                "wrong-task": lambda: setattr(task, "return_value", "READY"),
                "config-drift": lambda: setattr(resolved, "return_value", (config, "f" * 64)),
                "config-error": lambda: setattr(resolved, "side_effect", OSError("private config details")),
                "enrollment-prepare": lambda: enrollment(prepare=True),
                "enrollment-retired-prepare": lambda: enrollment(prepare=True, retired=True, expired=True),
                "enrollment-current-terminal": lambda: enrollment(code="DRAFT_PRESENT"),
                "enrollment-orphan-terminal": lambda: enrollment(orphan=True, code="DRAFT_PRESENT"),
                "enrollment-retired-verified": lambda: enrollment(retired=True, pid=4, code="WAKEHUB_CHAT_ALREADY_ENROLLED"),
                "enrollment-pending": enrollment,
                "enrollment-expired": lambda: enrollment(expired=True),
                "enrollment-retired-pending": lambda: enrollment(retired=True),
                "enrollment-wrong-pid": lambda: enrollment(pid=4, code="WAKEHUB_CHAT_ALREADY_ENROLLED"),
                "enrollment-orphan-unknown": lambda: enrollment(orphan=True, code=runtime._ENROLLMENT_UNKNOWN),
                "enrollment-malformed-intent": lambda: deployment.update({runtime._ENROLLMENT_INTENT: "private"}),
                "enrollment-malformed-receipt": lambda: deployment.update({runtime._ENROLLMENT_RECEIPT: "private"}),
            }

            def activate(repo, actual_owner, actual_desktop, source_sha, authorize, *, allow_setup_chrome_start,
                         allow_demand_task_rebind=False, setup_source_history=None):
                self.assertEqual((repo, actual_owner, actual_desktop, source_sha), (root, owner, desktop, sha))
                self.assertIs(allow_setup_chrome_start, allow_start)
                self.assertIs(allow_demand_task_rebind, allow_rebind)
                self.assertTrue(callable(setup_source_history))
                if final:
                    faults[fault]()
                authorize()
                if preflight_hold:
                    raise runtime.RuntimeHold(preflight_hold[0])
                return effect()

            status, effect_code = (("UNKNOWN_EFFECT", runtime._LAUNCH_UNKNOWN) if allow_start else (
                "OBSERVED", runtime._PROJECT_DEMAND_REBOUND if allow_rebind else runtime._PROJECT_ACTIVATED))
            if hold or preflight_hold:
                status = "HOLD"
            if uncertain_code:
                status, effect_code = "UNKNOWN_EFFECT", uncertain_code
            effect = Mock(return_value=effect_code)
            native = Mock(side_effect=activate)
            for module, attribute, fake in (
                (hostops, "_supervisor_source", source_pin),
                (hostops, "_supervisor_expected_registration", Mock(return_value=(temp / "pythonw.exe", "args"))),
                (hostops, "_supervisor_task", task),
                (hostops, "_supervisor_upgrade_enrollment_pending",
                 Mock(side_effect=AssertionError("activation called the upgrade mailbox policy"))),
                (security, "windows_acl", acl),
                (acquisition, "_native_operator", native_owner),
                (runtime, "_supervisor_owner_session", owner_session),
                (runtime, "_supervisor_slot", slot),
                (runtime, "_supervisor_deployment_value", registry),
                (runtime, "_supervisor_process", process),
                (runtime, "_supervisor_active", active),
                (runtime, "monotonic_ns", Mock(return_value=now)),
                (runtime, "_resolve_runtime_config", resolved),
                (runtime, "_activate_project_config", native),
                (runtime, "time", SimpleNamespace(time_ns=clock)),
                (runtime, "build_opener", Mock(return_value=SimpleNamespace(open=rest_open))),
            ):
                stack.enter_context(patch.object(module, attribute, fake))
            if fault in faults and not final:
                faults[fault]()
            before = {key: deployment.get(key) for key in (runtime._ENROLLMENT_INTENT, runtime._ENROLLMENT_RECEIPT)}
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(hostops._write_project_activation(payload, receipt, output),
                                 0 if status == "OBSERVED" else 2)
                raw = output.read_bytes()
                self.assertEqual(hostops._write_project_activation(payload, receipt, output), 2)
            expected_diagnostic = (
                f"PROJECT_ACTIVATION {diagnostic[0]} SUPERVISOR_ACTIVE_UNVERIFIED {diagnostic[1]}\n"
                if diagnostic else "")
            if preflight_hold and preflight_hold[0] != preflight_hold[1]:
                if allow_rebind:
                    expected_diagnostic += f"PROJECT_REBIND PUBLIC_HOLD {preflight_hold[0]}\n"
                expected_diagnostic += f"PROJECT_ACTIVATION PUBLIC_HOLD {preflight_hold[0]}\n"
            self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", expected_diagnostic))
            public_code = preflight_hold[1] if preflight_hold else hold or effect_code
            self.assertEqual(json.loads(raw), {**receipt, "status": status, "code": public_code,
                "source_sha": sha, "workflow_sha": sha, "run_id": "937", "run_attempt": "1"})
            self.assertEqual(output.read_bytes(), raw)
            self.assertEqual({key: deployment.get(key) for key in before}, before)
            if fault == "deploy-busy":
                self.assertEqual((entered, released), ([runtime._SUPERVISOR_DEPLOY_MUTEX], []))
            if fault == "tick-unavailable":
                self.assertEqual((entered, released), (
                    [runtime._SUPERVISOR_DEPLOY_MUTEX, runtime._SUPERVISOR_TICK_MUTEX], [runtime._SUPERVISOR_DEPLOY_MUTEX]))
            self.assertEqual([item.args[0].full_url for item in rest_open.call_args_list],
                             ([issue_url, comment_url] * 2)[:reads])
            if hold or preflight_hold:
                effect.assert_not_called()
            else:
                effect.assert_called_once_with()
            acl.assert_not_called()
            if (hold and not final) or fault == "deploy-busy":
                native.assert_not_called()
            else:
                native.assert_called_once()
                native_owner.assert_not_called()
                if not allow_rebind:
                    owner_session.assert_called_once_with(project_run=run)


class WakeHubEnrollmentTests(unittest.TestCase):
    def test_selection_preparation_requires_owner_approval_and_has_no_input_fields(self):
        operation = "prepare_wakehub_chat_enrollment"
        payload = event("write", operation, {})
        self.assertEqual(hostops.parse_event(payload, "write")["parameters"], {})
        payload["comment"]["user"]["login"] = "someone-else"
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(payload, "write")
        with self.assertRaisesRegex(hostops.Denied, "^INVALID_PARAMETERS$"):
            hostops.parse_event(event("write", operation, {"chat_url": "private"}), "write")

    def test_enrollment_write_requires_exact_approval_and_opaque_selection(self):
        operation = "enroll_wakehub_chat"
        parameters = {"selection_id": "a" * 64}
        request = hostops.parse_event(event("write", operation, parameters), "write")
        self.assertEqual(request, {"issue_number": 17, "operation": operation, "parameters": parameters})
        with self.assertRaisesRegex(hostops.Denied, "^PROTECTED_HOSTOPS_ONLY$"):
            hostops.perform(request)
        for mode, params, comment, code in (
            ("read", parameters, None, "READ_OPERATION_DENIED"),
            ("write", {}, None, "INVALID_PARAMETERS"),
            ("write", {**parameters, "chat_url": "private"}, None, "INVALID_PARAMETERS"),
            ("write", {"selection_id": "https://example.invalid"}, None, "INVALID_PARAMETERS"),
            ("write", parameters, "APPROVE WRITE #18", "EXACT_WRITE_APPROVAL_REQUIRED"),
        ):
            with self.subTest(mode=mode, params=params, comment=comment):
                with self.assertRaisesRegex(hostops.Denied, f"^{code}$"):
                    hostops.parse_event(event(mode, operation, params, comment=comment), mode)

    def test_enrollment_rejects_other_runner_and_unreviewed_workflow_before_native_reads(self):
        from ai_commerce.wakehub_runtime import runner

        payload = event("write", "enroll_wakehub_chat", {"selection_id": "a" * 64})
        with patch.object(hostops, "_supervisor_source") as source, \
             patch.object(runner, "_supervisor_owner_session") as owner:
            with patch.dict(hostops.os.environ, {"RUNNER_NAME": "AI-COMMERCE-EF02-02"}):
                receipt = hostops._enroll_protected_supervisor_chat(payload)
                self.assertEqual(receipt["code"], "PROTECTED_HOSTOPS_ONLY")
            with patch.object(hostops, "_require_protected_clean_runner"), \
                 patch.object(hostops, "_protected_clean_workflow_sha", return_value="a" * 40), \
                 patch.dict(hostops.os.environ, {"HOSTOPS_WAKEHUB_ENROLLMENT_DISPATCH": ""}):
                receipt = hostops._enroll_protected_supervisor_chat(payload)
                self.assertEqual(receipt["code"], "PROTECTED_HOSTOPS_ONLY")
            source.assert_not_called()
            owner.assert_not_called()
        self.assertFalse(receipt["exact_chat_verified"])
        self.assertFalse(receipt["wake_sent"])
        self.assertEqual(receipt.keys(), hostops._WAKEHUB_ENROLLMENT_PUBLIC_FIELDS
                         - {"source_sha", "approval_comment_id"})

    def test_public_enrollment_contract_rejects_unbound_or_noncanonical_receipts(self):
        from ai_commerce.wakehub_runtime import runner

        sha = "b" * 40
        common = {"issue_number": 17, "source_sha": sha, "approval_comment_id": 23,
                  "approval_channel": "OWNER_GITHUB_COMMENT", "remote_shell_enabled": False,
                  "arbitrary_shell_enabled": False, "wake_sent": False}
        cases = (
            (runner._ENROLLMENT_PREPARE_OPERATION, "OBSERVED", runner._ENROLLMENT_PREPARED,
             False, {"selection_id": "a" * 64}),
            (runner._ENROLLMENT_OPERATION, "OBSERVED", "LOCAL_CHAT_REGISTERED_UI_EVIDENCE", True, {}),
            (runner._ENROLLMENT_OPERATION, "OBSERVED", "WAKEHUB_CHAT_ALREADY_ENROLLED", True, {}),
            (runner._ENROLLMENT_PREPARE_OPERATION, "HOLD", "EXACT_CHAT_ABSENT", False, {}),
            (runner._ENROLLMENT_OPERATION, "HOLD", runner._ENROLLMENT_UNKNOWN, False, {}),
        )
        for operation, status, code, verified, extra in cases:
            pins = {"operation": operation, "number": 17, "sha": sha, "comment_id": 23, "runtime": runner}
            valid = dict(common, operation=operation, status=status, code=code, exact_chat_verified=verified, **extra)
            hostops._check_wakehub_enrollment_public_receipt(valid, **pins)
            for key in valid:
                with self.subTest(code=code, missing=key), self.assertRaisesRegex(hostops.Denied, "^PUBLIC_TRANSPORT_GAP$"):
                    hostops._check_wakehub_enrollment_public_receipt({k: v for k, v in valid.items() if k != key}, **pins)
            changes = {"code": ["UNREVIEWED", []], "status": ["BLOCKED"], "issue_number": [18, 17.0],
                       "source_sha": ["c" * 40], "approval_comment_id": [24, 23.0],
                       "approval_channel": ["CHATGPT_TO_AI_COMMERCE_ISSUE"],
                       "remote_shell_enabled": [True], "arbitrary_shell_enabled": [0], "wake_sent": [True],
                       "exact_chat_verified": [not verified], "chat_url": ["private"], "content_utf8": ["private"],
                       "selection_id": ["https://example.invalid"] if extra else ["a" * 64],
                       "operation": [next(op for op in hostops._SUPERVISOR_CHAT_WRITES if op != operation)]}
            for key, values in changes.items():
                for value in values:
                    with self.subTest(code=code, invalid=key, value=value), self.assertRaisesRegex(
                            hostops.Denied, "^PUBLIC_TRANSPORT_GAP$"):
                        hostops._check_wakehub_enrollment_public_receipt(dict(valid, **{key: value}), **pins)

    def test_prepare_and_enroll_project_only_correlated_native_receipt(self):
        from ai_commerce.wakehub_runtime import runner

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        sha, source, desktop = "b" * 40, "c" * 64, "d" * 64
        owner = Path("Local"), 7, "S-1-5-21-4-5-6-1001"
        instance = "00000000-0000-0000-0000-000000000001"
        run = {"source_sha": sha, "source_digest": source, "config_digest": "e" * 64, "desktop": desktop,
               "session": owner[1], "sid": owner[2], "config": "private", "nonce": "f" * 32, "instance": instance}
        health = {"pid": 100, "created": 200}
        stored = {"Run": json.dumps(run)}

        def publish(key, raw):
            self.assertEqual(key, runner._ENROLLMENT_INTENT)
            intent = runner._parse_enrollment_intent(raw, run)
            self.assertEqual((intent["issue_number"], intent["comment_id"]), (17, 23))
            self.assertEqual(intent["selection_id"], selection)
            row = {"intent": runner.digest(intent), "pid": health["pid"], "code": code, **projection}
            self.assertIsNone(runner._enrollment_receipt(json.dumps(dict(row, leak="private")), intent, health["pid"]))
            self.assertIsNone(runner._enrollment_receipt(json.dumps(dict(row, pid=0)), intent, health["pid"]))
            stored[runner._ENROLLMENT_RECEIPT] = json.dumps(row)

        with ExitStack() as stack:
            stack.enter_context(patch.dict(hostops.os.environ, {"HOSTOPS_WAKEHUB_ENROLLMENT_DISPATCH": runner._ENROLLMENT_SCHEMA,
                                                                "GITHUB_RUN_ATTEMPT": "1"}))
            for target, name, method in (
                (hostops, "_require_protected_clean_runner", Mock()),
                (hostops, "_protected_clean_workflow_sha", Mock(return_value=sha)),
                (hostops, "_supervisor_source", Mock(return_value=source)),
                (hostops, "_supervisor_expected_registration", Mock(return_value=(Path("python.exe"), "fixed-bs"))),
                (hostops, "_read_supervisor_health", Mock(return_value=health)),
                (runner, "_supervisor_owner_session", Mock(return_value=(owner, desktop))),
                (runner, "_supervisor_slot", lambda name: nullcontext()),
                (runner, "_supervisor_deployment_value", stored.get),
                (runner, "_store_supervisor_deployment_value", publish),
            ):
                stack.enter_context(patch.object(target, name, method))
            task = stack.enter_context(patch.object(hostops, "_supervisor_task", return_value=instance))
            for operation, selection, code, projection in (
                (runner._ENROLLMENT_PREPARE_OPERATION, None, runner._ENROLLMENT_PREPARED, {"selection_id": "a" * 64}),
                (runner._ENROLLMENT_OPERATION, "a" * 64, "LOCAL_CHAT_REGISTERED_UI_EVIDENCE", {}),
            ):
                payload = event("write", operation, {"selection_id": selection} if selection else {})
                payload["comment"].update(id=23, created_at=now, updated_at=now)
                receipt = hostops._enroll_protected_supervisor_chat(payload)
                self.assertEqual(receipt, {"operation": operation, "status": "OBSERVED", "code": code,
                                          "exact_chat_verified": selection is not None,
                                          "issue_number": 17, "approval_comment_id": 23,
                                          "approval_channel": "OWNER_GITHUB_COMMENT",
                                          "remote_shell_enabled": False, "arbitrary_shell_enabled": False,
                                          "wake_sent": False, "source_sha": sha, **projection})
        self.assertEqual(len(task.call_args_list), 4)
        self.assertTrue(all(not attempt.kwargs for attempt in task.call_args_list))


class A10HostReadinessTests(unittest.TestCase):
    OP = "a10_codex_native_readiness"
    SCHEMA = "A10CodexHostReadiness.v1"
    SHA = "a" * 40
    ROOT_HELP = b"""Codex CLI

Usage: codex [OPTIONS] [PROMPT]
       codex [OPTIONS] <COMMAND> [ARGS]

Commands:
  exec  Run Codex non-interactively

Options:
  -c, --config <key=value>
          Override a configuration value
      --disable <FEATURE>
          Disable a feature
  -h, --help
"""
    EXEC_HELP = b"""Run Codex non-interactively

Usage: codex exec [OPTIONS] [PROMPT] [COMMAND]

Options:
  -c, --config <key=value>
          Private example: --ignore-user-config user@example.test
      --disable <FEATURE>
          Disable a feature
  -m, --model <MODEL>
  -s, --sandbox <SANDBOX_MODE>
      --json
      --output-schema <FILE>
      --skip-git-repo-check
  -h, --help
"""

    def _protected_env(self):
        return {
            "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "issues", "GITHUB_REPOSITORY": hostops.REPO,
            "GITHUB_REPOSITORY_OWNER": hostops.OWNER, "GITHUB_ACTOR": hostops.OWNER,
            "GITHUB_TRIGGERING_ACTOR": hostops.OWNER, "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_WORKFLOW_REF": hostops.REPO + "/.github/workflows/issue-ingress.yml@refs/heads/main",
            "RUNNER_ENVIRONMENT": "self-hosted", "RUNNER_NAME": "AI-COMMERCE-HOSTOPS-01",
            "GITHUB_SHA": self.SHA, "GITHUB_WORKFLOW_SHA": self.SHA,
            "HOSTOPS_A10_READINESS_DISPATCH": self.SCHEMA,
        }

    def _main(self, value, env, mode="read", *, os_name="nt"):
        raw = value if isinstance(value, str) else json.dumps(value)
        with (patch.object(hostops, "os", SimpleNamespace(name=os_name, environ={
                  **env, "GITHUB_EVENT_PATH": "fake-event.json"})),
              patch.object(hostops.sys, "argv", ["personal", "--mode", mode, "--output", "fake-result.json"]),
              patch.object(hostops, "open", mock_open(read_data=raw), create=True),
              patch.object(hostops.Path, "mkdir"), patch.object(hostops.Path, "write_text") as write,
              patch.object(hostops.subprocess, "Popen", side_effect=AssertionError("offline")) as spawn,
              patch.object(hostops.subprocess, "run", side_effect=AssertionError("offline")) as run):
            code = hostops.main()
        spawn.assert_not_called()
        run.assert_not_called()
        return code, json.loads(write.call_args.args[0])

    def test_malformed_owner_and_parameter_checks_precede_host_collection(self):
        wrong_sender = event("read", self.OP, {})
        wrong_sender["sender"]["login"] = "other"
        wrong_owner = event("read", self.OP, {})
        wrong_owner["issue"]["user"]["login"] = "other"
        bad_body = event("read", self.OP, {})
        bad_body["issue"]["body"] = '{"parameters":{},"parameters":{}}'
        cases = ["{", bad_body, wrong_owner, wrong_sender, event("read", self.OP, [])]
        cases.extend(event("read", self.OP, {key: "private"}) for key in (
            "executable", "path", "command", "model", "effort", "home", "env", "url", "args", "shell", "output",
        ))
        with (patch.object(hostops, "_a10_collect_r7_internal_evidence") as collect_r7,
              patch.object(hostops, "_a10_collect_readiness") as collect_legacy):
            for value in cases:
                with self.subTest(value=value):
                    code, result = self._main(value, self._protected_env())
                    self.assertEqual((code, result["status"]), (2, "BLOCKED"))
                    self.assertNotIn("a10_readiness", result)
            code, result = self._main(event("write", self.OP, {}), self._protected_env(), mode="write")
            self.assertEqual(result["code"], "WRITE_SCOPE_DENIED")
        collect_r7.assert_not_called()
        collect_legacy.assert_not_called()

    def test_guard_and_direct_perform_keep_source_only(self):
        value = event("read", self.OP, {})
        with (patch.object(hostops, "_a10_collect_r7_internal_evidence") as collect_r7,
              patch.object(hostops, "_a10_collect_readiness") as collect_legacy):
            result = hostops.perform(hostops.parse_event(value, "read"))
            self.assertEqual(result["a10_readiness"]["state"], "SOURCE_PRESENT")
            self.assertIsNone(result["a10_readiness"]["public_observation_sha256"])
            for key, update in (
                ("HOSTOPS_A10_READINESS_DISPATCH", ""), ("GITHUB_WORKFLOW_SHA", "b" * 40),
                ("GITHUB_REF", "refs/heads/feature"), ("GITHUB_RUN_ATTEMPT", "2"),
                ("RUNNER_NAME", "AI-COMMERCE-EF02-02"), ("RUNNER_ENVIRONMENT", "github-hosted"),
                ("PYTEST_CURRENT_TEST", "offline"),
                ("AI_COMMERCE_GIT_GUARD_ACTIVE", "1"),
            ):
                with self.subTest(key=key):
                    code, record = self._main(value, {**self._protected_env(), key: update})
                    self.assertEqual((code, record["code"]), (2, "A10_PROTECTED_WORKFLOW_REQUIRED"))
                    self.assertEqual(record["a10_readiness"]["state"], "SOURCE_PRESENT")
            code, record = self._main(value, self._protected_env(), os_name="posix")
            self.assertEqual((code, record["code"]), (2, "WINDOWS_ONLY"))
        collect_r7.assert_not_called()
        collect_legacy.assert_not_called()
        self.assertNotIn("a10_readiness", hostops.PERSONAL_PUBLIC_FIELDS)
        self.assertEqual(len(hostops.STANDING_READ_CATEGORIES), 16)

    def test_discovery_addresses_only_bounded_local_native_candidates(self):
        app_data = r"C:\Users\operator\AppData\Roaming"
        candidates = hostops._a10_install_candidates({
            "PATH": r'.;\\server\share;\\?\C:\private;C:\x\..\private;C:\private:stream;'
                    r'C:\Tools;"c:\TOOLS";C:\Users\operator\AppData\Local\Microsoft\WindowsApps',
            "APPDATA": app_data,
        })
        self.assertEqual(len(candidates), 14)
        self.assertEqual(candidates[:2], (PureWindowsPath("C:/Tools/codex.exe"), PureWindowsPath(
            "C:/Users/operator/AppData/Local/Microsoft/WindowsApps/codex.exe"
        )))
        self.assertIn(PureWindowsPath(
            "C:/Users/operator/AppData/Roaming/npm/node_modules/@openai/codex-win32-x64/"
            "vendor/x86_64-pc-windows-msvc/codex/codex.exe"
        ), candidates)
        for path in ("C:/Tools;" * 64 + "C:/Omitted", "C:/Tools;C:/" + "x" * 16384):
            with self.subTest(length=len(path)):
                bounded = hostops._a10_install_candidates({"PATH": path, "APPDATA": app_data})
                self.assertEqual(bounded, (candidates[0], *candidates[2:]))

    @staticmethod
    def _binary(path, raw=b"fake executable bytes", *, size=None):
        executable = MagicMock(spec=Path)
        executable.__str__.return_value = str(path)
        executable.name = path.name
        executable.stat.return_value = SimpleNamespace(
            st_mode=stat.S_IFREG, st_size=len(raw) if size is None else size,
        )
        executable.is_file.return_value = True
        executable.open.return_value = BytesIO(raw)
        return executable

    def test_rejected_and_unreadable_candidates_do_not_block_later_native_binary(self):
        candidates = tuple(map(PureWindowsPath, (
            "C:/early/codex.exe", "C:/valid/codex.exe", "C:/later/codex.exe",
        )))
        for early_is_native in (False, True):
            early, valid = [self._binary(path) for path in candidates[:2]]
            early.open.side_effect = PermissionError("private path")
            with (self.subTest(early_is_native=early_is_native),
                  patch.object(hostops, "Path", side_effect=[
                      Mock(resolve=Mock(return_value=executable)) for executable in (early, valid)
                  ]) as paths,
                  patch.object(hostops, "_a10_is_native_executable", side_effect=[early_is_native, True])):
                self.assertEqual(hostops._a10_find_executable(candidates), (
                    "OBSERVED", valid, hashlib.sha256(b"fake executable bytes").hexdigest(),
                ))
            self.assertEqual(paths.call_args_list, [call(candidate) for candidate in candidates[:2]])
            self.assertEqual(early.open.call_count, int(early_is_native))
            valid.open.assert_called_once_with("rb")

    def test_absent_inaccessible_oversized_and_growing_candidates_stay_categorical(self):
        from ai_commerce.opportunity.core import models

        candidates = tuple(map(PureWindowsPath, ("C:/one/codex.exe", "C:/two/codex.exe")))
        oversized = self._binary(candidates[0], size=513)
        growing = self._binary(candidates[1], raw=b"x" * 513, size=512)
        outside_scope = self._binary(PureWindowsPath("C:/profile/.codex/auth.json"))
        for outcome, expected, classification in (
            (FileNotFoundError, "NOT_FOUND_IN_SCOPE", []),
            (PermissionError, "UNSAFE", []),
            (outside_scope, "UNSAFE", []),
            (oversized, "UNSAFE", []),
            (growing, "UNSAFE", [call(growing)]),
        ):
            resolved = Mock(side_effect=[FileNotFoundError, outcome])
            with (self.subTest(outcome=outcome),
                  patch.object(hostops, "_a10_install_candidates", return_value=candidates),
                  patch.object(hostops, "Path", return_value=Mock(resolve=resolved)),
                  patch.object(hostops, "_a10_is_native_executable", return_value=True) as native,
                  patch.object(models, "AI_MAX_BYTES", 1),
                  patch.object(hostops, "_a10_isolated_cli") as launch):
                self.assertEqual(hostops._a10_collect_readiness(), {"binary": expected})
            self.assertEqual(native.call_args_list, classification)
            launch.assert_not_called()
        outside_scope.open.assert_not_called()
        oversized.open.assert_not_called()
        growing.open.assert_called_once_with("rb")

    def test_cache_attribute_pin_checks_fixed_drive_reparse_and_link_count(self):
        candidate = PureWindowsPath("C:/.codex/models_cache.json")
        directory = (stat.FILE_ATTRIBUTE_DIRECTORY, 1)
        reparse = (stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_REPARSE_POINT, 1)
        for drive, metadata, expected_opens in (
            (4, [], 0),
            (3, [directory, reparse], 2),
            (3, [directory, directory, (0, 2)], 3),
        ):
            def file_information(handle, pointer):
                pointer.contents.attributes, pointer.contents.links = metadata[handle - 1]
                return True

            kernel = Mock()
            kernel.GetDriveTypeW.return_value = drive
            kernel.CreateFileW.side_effect = [1, 2, 3]
            kernel.GetFileInformationByHandle.side_effect = file_information
            with (self.subTest(drive=drive, expected_opens=expected_opens),
                  patch.object(ctypes, "WinDLL", return_value=kernel, create=True),
                  self.assertRaises(OSError), hostops._a10_pin_local_path(candidate)):
                self.fail("unsafe cache path was pinned")
            self.assertEqual(kernel.CreateFileW.call_count, expected_opens)
            self.assertEqual(kernel.CloseHandle.call_count, expected_opens)
            for opened in kernel.CreateFileW.call_args_list:
                self.assertEqual(opened.args[2], 1)  # FILE_SHARE_READ

    def test_filesystem_alias_is_hashed_without_strict_drive_or_ancestor_checks(self):
        raw = b"fake executable bytes"
        digest = hashlib.sha256(raw).hexdigest()
        alias = PureWindowsPath("C:/Tools/alias/codex.exe")
        destination = PureWindowsPath("D:/Codex/codex.exe")
        executable = self._binary(destination, raw)
        profile = PureWindowsPath("C:/Users/operator")
        resolve = Mock(return_value=executable)
        with (patch.object(hostops, "os", SimpleNamespace(environ={"USERPROFILE": str(profile)})),
              patch.object(hostops, "_a10_install_candidates", return_value=(alias, destination)),
              patch.object(hostops, "Path", return_value=Mock(resolve=resolve)) as paths,
              patch.object(hostops, "_a10_is_native_executable", return_value=True) as native,
              patch.object(hostops, "_a10_pin_local_path", side_effect=OSError) as pin,
              patch.object(hostops, "_a10_isolated_cli", return_value=nullcontext(
                  Mock(return_value=self._output(b""))
              )) as launch):
            observed = hostops._a10_collect_readiness()
        self.assertEqual(observed, {
            "binary": "OBSERVED", "observed_binary_sha256": digest,
            "catalog": "UNKNOWN",
        })
        paths.assert_called_once_with(alias)
        resolve.assert_called_once_with(strict=True)
        native.assert_called_once_with(executable)
        executable.open.assert_called_once_with("rb")
        pin.assert_called_once_with(profile / ".codex/models_cache.json")
        launch.assert_called_once_with(executable, digest)

    @staticmethod
    def _output(stdout, *, returncode=0, stderr=b""):
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    def test_version_root_and_exec_help_have_distinct_observation_surfaces(self):
        version = self._output(b"codex-cli 0.164.0\r\n")
        root_help = self._output(self.ROOT_HELP)
        exec_help = self._output(self.EXEC_HELP)
        actual = {}
        run = Mock(side_effect=[version, root_help, exec_help])
        hostops._a10_observe_cli(run, actual)
        self.assertEqual(run.call_args_list, [call(("--version",)), call(("--help",)), call(("exec", "--help"))])
        self.assertEqual(actual, {
            "version": "MATCHES_SOURCE_VERSION", "root_help": "USAGE_OBSERVED", "root_flags": "DECLARED",
            "exec_help": "USAGE_OBSERVED", "exec_flags": "NOT_DECLARED",
            "config_override_flags": "NOT_DECLARED", "feature_disable_flag": "DECLARED",
        })
        self.assertNotIn("user@example.test", json.dumps(actual))
        absent_from_exec = self.EXEC_HELP.replace(b"      --disable <FEATURE>", b"          --disable <FEATURE>")
        actual = {}
        hostops._a10_observe_cli(Mock(side_effect=[version, root_help, self._output(absent_from_exec)]), actual)
        self.assertEqual(actual["feature_disable_flag"], "NOT_DECLARED")
        actual = {}
        hostops._a10_observe_cli(Mock(side_effect=[version, exec_help, root_help]), actual)
        self.assertEqual(actual, {"version": "MATCHES_SOURCE_VERSION"})
        actual = {}
        hostops._a10_observe_cli(Mock(side_effect=[
            version, subprocess.TimeoutExpired("root help", 5), exec_help,
        ]), actual)
        self.assertNotIn("root_help", actual)
        self.assertEqual(actual["exec_help"], "USAGE_OBSERVED")

    def test_invalid_version_output_is_discarded_without_launching_help(self):
        for response in (
            subprocess.TimeoutExpired("private command", 5), self._output(b"\xffsecret"),
            self._output(b"codex-cli private version"),
            self._output(b"codex-cli 0.1.0", returncode=3),
            self._output(b"codex-cli 0.1.0", stderr=b"private error"),
            self._output(b"codex-cli 0.1.0", stderr=b"warning: diagnostic\r\nprivate error"),
            self._output(b"codex-cli 0.1.0", stderr=b"warning: " + b"x" * hostops._A10_PROBE_MAX_BYTES),
            self._output(b"codex-cli private version", stderr=b"warning: diagnostic"),
            self._output(b"x" * (hostops._A10_PROBE_MAX_BYTES + 1)),
        ):
            with self.subTest(response=type(response)):
                actual = {}
                run = Mock(side_effect=[response])
                hostops._a10_observe_cli(run, actual)
                self.assertEqual(actual, {})
                run.assert_called_once_with(("--version",))
    def test_protected_owner_read_launches_fixed_metadata_without_sha_or_temp_pin(self):
        from ai_commerce.opportunity.core import models

        raw = b"observed fixture"
        digest = hashlib.sha256(raw).hexdigest()
        executable = self._binary(PureWindowsPath("D:/Codex/codex.exe"), raw)
        executable.resolve.return_value = executable
        executable.open.side_effect = lambda _: BytesIO(raw)
        temp_home = r"C:\Temp\a10-isolated"
        options = {"input": b"", "cwd": temp_home, "codex_home": temp_home, "shell": False,
                   "timeout": 5, "max_bytes": 32768}
        expected_calls = [call([str(executable), *args], **options) for args in (
            ("--version",), ("--help",), ("exec", "--help"),
        )]
        exec_help = self.EXEC_HELP.replace(
            b"      --json", b"      --ignore-user-config\n      --strict-config\n      --json"
        )
        for version, version_code in (
            ("0.164.0", "MATCHES_SOURCE_VERSION"),
            ("0.170.0", "DIFFERS_FROM_SOURCE_VERSION"),
        ):
            stderr = (
                b"2026-11-21T00:00:00Z WARN codex_cli: private warning detail\r\n"
                b"warning: other private warning detail\r\n"
                if version_code == "DIFFERS_FROM_SOURCE_VERSION" else b""
            )
            executable.reset_mock()
            with (self.subTest(version=version),
                  patch.object(hostops, "_a10_find_executable", return_value=("OBSERVED", executable, digest)),
                  patch.object(hostops, "_a10_is_native_executable", return_value=True) as native,
                  patch.object(hostops, "_a10_pin_local_path") as pin,
                  patch.object(hostops.tempfile, "TemporaryDirectory", return_value=nullcontext(temp_home)) as temp,
                  patch.object(models, "_bounded_native_codex", side_effect=[
                      self._output(f"codex-cli {version}".encode(), stderr=stderr),
                      self._output(self.ROOT_HELP, stderr=stderr), self._output(exec_help, stderr=stderr),
                  ]) as runner):
                code, result = self._main(event("read", self.OP, {}), self._protected_env())
                temp.assert_called_once_with(prefix="a10-readiness-")
                with hostops._a10_isolated_cli(executable, digest) as probe:
                    for args in (("exec",), ("exec", "--help", "prompt"), ("login", "status"), ("features", "list")):
                        with self.assertRaisesRegex(hostops.Denied, "A10_PROBE_DENIED"):
                            probe(args)
                self.assertEqual(runner.call_args_list, expected_calls)
                self.assertEqual(executable.open.call_args_list, [call("rb")] * 4)
                self.assertEqual(native.call_args_list, [call(executable)] * 4)
                pin.assert_not_called()
                self.assertEqual((code, result["status"], result["code"]), (2, "HOLD", "HOST_UNVERIFIED"))
                readiness = result["a10_readiness"]
                self.assertEqual(readiness["state"], "HOST_UNVERIFIED")
                self.assertEqual(readiness["version"], version_code)
                self.assertEqual(readiness["observed_binary_sha256"], digest)
                self.assertEqual(readiness["root_help"], "USAGE_OBSERVED")
                self.assertEqual(readiness["root_flags"], "DECLARED")
                self.assertEqual(readiness["exec_help"], "USAGE_OBSERVED")
                self.assertEqual(readiness["exec_flags"], "DECLARED")
                self.assertEqual(readiness["config_override_flags"], "DECLARED")
                self.assertEqual(readiness["feature_disable_flag"], "DECLARED")
                for field in ("system_config", "account_config", "disabled_features", "read_only_policy"):
                    self.assertEqual(readiness[field], "UNKNOWN")
                self.assertFalse(readiness["native_inference_executed"])
                public = json.dumps(result)
                for private in (str(executable), temp_home, "user@example.test", "Codex CLI", version,
                                "private warning detail"):
                    self.assertNotIn(json.dumps(private)[1:-1], public)

    def test_missing_replaced_or_mutated_binary_stops_probes_and_preserves_passive_hash(self):
        from ai_commerce.opportunity.core import models

        raw = b"discovered binary"
        digest = hashlib.sha256(raw).hexdigest()
        executable = self._binary(PureWindowsPath("C:/Tools/codex.exe"))
        alternative = self._binary(PureWindowsPath("C:/Other/alternative.exe"))
        version = self._output(b"codex-cli 0.164.0")
        for case, resolved, native, contents, version_observed in (
            ("missing", FileNotFoundError(), True, (), False),
            ("redirected", alternative, True, (), False),
            ("non-native", executable, False, (), False),
            ("changed", executable, True, (b"changed",), False),
            ("changed after version", executable, True, (raw, b"changed"), True),
        ):
            with (self.subTest(case=case),
                  patch.object(hostops, "os", SimpleNamespace(environ={})),
                  patch.object(hostops, "_a10_find_executable", return_value=("OBSERVED", executable, digest)),
                  patch.object(hostops, "_a10_is_native_executable", return_value=native),
                  patch.object(hostops.tempfile, "TemporaryDirectory", return_value=nullcontext("fake-temp")),
                  patch.object(executable, "resolve", side_effect=[resolved] * 2),
                  patch.object(executable, "open", side_effect=[BytesIO(data) for data in contents]),
                  patch.object(models, "_bounded_native_codex", return_value=version) as launch):
                self.assertEqual(hostops._a10_collect_readiness(), {
                    "binary": "OBSERVED", "observed_binary_sha256": digest, "catalog": "UNKNOWN",
                    **({"version": "MATCHES_SOURCE_VERSION"} if version_observed else {}),
                })
                self.assertEqual([invocation.args[0][1:] for invocation in launch.call_args_list],
                                 [["--version"]] if version_observed else [])

    def test_public_receipt_is_closed_and_digest_binds_observed_binary_issue_and_source(self):
        from ai_commerce.opportunity.core import models

        binary_sha = hashlib.sha256(b"observed executable").hexdigest()
        observed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        evidence = models.make_codex_effective_config_evidence(
            source_sha=self.SHA,
            observed_at=observed_at,
            binary={"state": "OBSERVED", "sha256": binary_sha, "version_status": "UNKNOWN",
                    "version": None, "help_sha256": None},
            cli_declarations=dict.fromkeys(
                ("root_help", "root_flags", "exec_help", "exec_flags",
                 "config_override_flags", "feature_disable_flag"),
                "UNKNOWN",
            ),
            system_config={"status": "UNKNOWN", "basis": "NOT_CHECKED", "known_paths_checked": 0},
            account_config={"status": "UNKNOWN", "basis": "REMOTE_ACCOUNT_POLICY_UNPROVABLE_OFFLINE"},
            windows_boundary=True,
        )
        with (patch.object(hostops, "_a10_collect_r7_internal_evidence", return_value=evidence) as collect,
              patch.object(hostops, "_a10_collect_readiness") as legacy_collect):
            code, result = self._main(event("read", self.OP, {}), self._protected_env())
        collect.assert_called_once_with(self.SHA)
        legacy_collect.assert_not_called()
        self.assertEqual(code, 2)
        self.assertEqual(result, {
            "status": "HOLD", "code": "HOST_UNVERIFIED", "operation": self.OP,
            "issue_number": 17, "source_sha": self.SHA, "approval_channel": "CHATGPT_TO_AI_COMMERCE_ISSUE",
            "remote_shell_enabled": False, "a10_readiness": result["a10_readiness"],
        })
        readiness = result["a10_readiness"]
        digest = readiness.pop("public_observation_sha256")
        self.assertEqual(readiness, {
            "schema_version": self.SCHEMA, "state": "HOST_UNVERIFIED", "binary": "OBSERVED",
            "observed_binary_sha256": binary_sha, "native_inference_executed": False,
            **dict.fromkeys(("version", "root_help", "exec_help", "root_flags", "exec_flags",
                             "config_override_flags", "feature_disable_flag", "catalog", "system_config",
                             "account_config", "disabled_features", "read_only_policy"), "UNKNOWN"),
        })
        canonical = json.dumps(result, sort_keys=True, separators=(",", ":")).encode("ascii")
        self.assertEqual(digest, hashlib.sha256(canonical).hexdigest())
        observed = {"binary": "OBSERVED", "observed_binary_sha256": binary_sha, "account_config": "secret",
                    "stdout": "private", "host_verification_sha256": "b" * 64}
        stripped = hostops._a10_readiness_receipt(17, self.SHA, observations=observed)
        self.assertEqual(stripped["a10_readiness"]["public_observation_sha256"], digest)
        self.assertEqual(stripped["a10_readiness"]["account_config"], "UNKNOWN")
        for issue, sha, bytes_sha in ((18, self.SHA, binary_sha), (17, "b" * 40, binary_sha),
                                      (17, self.SHA, "c" * 64)):
            changed = hostops._a10_readiness_receipt(
                issue, sha, observations={**observed, "observed_binary_sha256": bytes_sha}
            )
            self.assertNotEqual(changed["a10_readiness"]["public_observation_sha256"], digest)
        hold = hostops._a10_readiness_receipt(
            17, self.SHA, observations={**observed, "version": "DIFFERS_FROM_SOURCE_VERSION"}
        )
        self.assertEqual((hold["status"], hold["code"]), ("HOLD", "HOST_UNVERIFIED"))

    def test_r7_system_config_probe_metadata_only_and_fails_closed(self):
        with patch.object(hostops, "_a10_pin_local_path", side_effect=FileNotFoundError) as pin:
            result = hostops._a10_system_config_probe({"ProgramData": r"C:\ProgramData"})
        self.assertEqual(result, {
            "status": "UNKNOWN", "basis": "KNOWN_SYSTEM_PATHS_ABSENT_NOT_EXHAUSTIVE", "known_paths_checked": 3,
        })
        self.assertEqual(pin.call_args_list, [
            call(PureWindowsPath(r"C:\ProgramData\OpenAI\Codex\config.toml")),
            call(PureWindowsPath(r"C:\ProgramData\OpenAI\Codex\managed_config.toml")),
            call(PureWindowsPath(r"C:\ProgramData\OpenAI\Codex\requirements.toml")),
        ])

        with (patch.object(hostops, "_a10_pin_local_path",
                           side_effect=[FileNotFoundError, FileNotFoundError, nullcontext(Path("unused"))]),
              patch.object(Path, "read_bytes", side_effect=AssertionError("must not read policy bytes"))):
            conflict = hostops._a10_system_config_probe({"ProgramData": r"C:\ProgramData"})
        self.assertEqual(conflict, {
            "status": "CONFLICTING_POLICY_PRESENT", "basis": "KNOWN_SYSTEM_POLICY_FILE_PRESENT",
            "known_paths_checked": 3,
        })

        with patch.object(hostops, "_a10_pin_local_path", side_effect=[FileNotFoundError, OSError("reparse")]):
            unsafe = hostops._a10_system_config_probe({"ProgramData": r"C:\ProgramData"})
        self.assertEqual(unsafe, {"status": "UNSAFE", "basis": "SYSTEM_PATH_UNSAFE", "known_paths_checked": 2})

        for bad in ({}, {"ProgramData": r"\\server\share"}, {"ProgramData": "relative"},
                    {"ProgramData": r"C:\ProgramData:stream"}, {"ProgramData": r"C:\CON"}):
            with self.subTest(bad=bad), patch.object(hostops, "_a10_pin_local_path") as pin:
                self.assertEqual(hostops._a10_system_config_probe(bad), {
                    "status": "UNKNOWN", "basis": "NOT_CHECKED", "known_paths_checked": 0,
                })
                pin.assert_not_called()

    def test_r7_internal_evidence_dynamic_version_drift_conflicts_and_public_downgrade(self):
        from ai_commerce.opportunity.core import models

        raw = b"observed r7 binary"
        binary_sha = hashlib.sha256(raw).hexdigest()
        full_exec_help = self.EXEC_HELP.replace(
            b"      --json", b"      --ignore-user-config\n      --strict-config\n      --json"
        )
        as_of = "2026-11-21T08:00:00Z"

        with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
            hostops._a10_collect_r7_internal_evidence("not-a-sha", as_of=as_of)

        for version in ("0.164.0", "0.170.0", "2.3.4"):
            executable = self._binary(PureWindowsPath("D:/Codex/codex.exe"), raw)
            executable.resolve.return_value = executable
            executable.open.side_effect = lambda _: BytesIO(raw)
            with (self.subTest(version=version),
                  patch.object(hostops, "os", SimpleNamespace(name="nt", environ={"ProgramData": r"C:\ProgramData"})),
                  patch.object(hostops, "_a10_find_executable", return_value=("OBSERVED", executable, binary_sha)),
                  patch.object(hostops, "_a10_is_native_executable", return_value=True),
                  patch.object(hostops, "_a10_pin_local_path", side_effect=FileNotFoundError),
                  patch.object(hostops.tempfile, "TemporaryDirectory", return_value=nullcontext("fake-temp")),
                  patch.object(models, "_bounded_native_codex", side_effect=[
                      self._output(f"codex-cli {version}".encode()),
                      self._output(self.ROOT_HELP),
                      self._output(full_exec_help),
                  ])):
                ev = hostops._a10_collect_r7_internal_evidence(self.SHA, as_of=as_of)
            self.assertEqual(ev["readiness_verdict"], "HOLD_UNVERIFIED")
            self.assertEqual(ev["binary"], {
                "state": "OBSERVED", "sha256": binary_sha, "version_status": "STABLE_SEMVER",
                "version": version, "help_sha256": hashlib.sha256(full_exec_help).hexdigest(),
            })
            self.assertFalse(ev["native_inference_executed"])
            self.assertEqual(ev["layers"]["system_config"]["status"], "UNKNOWN")
            self.assertEqual(ev["layers"]["account_config"]["status"], "UNKNOWN")
            self.assertEqual(ev["layers"]["disabled_features"], {
                "status": "UNKNOWN", "basis": "HELP_DECLARATION_NOT_RUNTIME_PROOF",
            })
            self.assertEqual(ev["layers"]["read_only_policy"], {
                "status": "UNKNOWN", "basis": "HELP_DECLARATION_NOT_OS_ENFORCEMENT",
            })
            models.verify_codex_effective_config_binding(
                ev, source_sha=self.SHA, as_of="2026-11-21T08:10:00Z",
                binary_sha256=binary_sha, version=version, help_sha256=hashlib.sha256(full_exec_help).hexdigest(),
            )
            with self.assertRaisesRegex(models.SignalValidationError, "HOLD_DEPENDENCY_NATIVE_CODEX_EFFECTIVE_CONFIG_UNVERIFIED"):
                models.require_codex_effective_config_proven(ev)

            projected = hostops._a10_project_public_observations(ev, catalog="DEFAULT_CACHE_PRESENT")
            receipt = hostops._a10_readiness_receipt(17, self.SHA, observations=projected)
            self.assertEqual(receipt["a10_readiness"]["state"], "HOST_UNVERIFIED")
            self.assertEqual(receipt["a10_readiness"]["version"],
                             "MATCHES_SOURCE_VERSION" if version == "0.164.0" else "DIFFERS_FROM_SOURCE_VERSION")
            for layer in ("system_config", "account_config", "disabled_features", "read_only_policy"):
                self.assertEqual(receipt["a10_readiness"][layer], "UNKNOWN")
            self.assertNotIn(version, json.dumps(receipt))

        # Prerelease, missing flags, conflicting system policy, post-probe binary drift, and non-Windows boundary
        for case in ("prerelease", "missing-flags", "system-conflict", "post-probe-drift", "non-windows"):
            executable = self._binary(PureWindowsPath("D:/Codex/codex.exe"), raw)
            executable.resolve.return_value = executable
            if case == "post-probe-drift":
                executable.open.side_effect = [BytesIO(raw), BytesIO(raw), BytesIO(raw), BytesIO(b"swapped-binary")]
            else:
                executable.open.side_effect = lambda _: BytesIO(raw)
            ver_out = b"codex-cli 0.170.0-rc.1" if case == "prerelease" else b"codex-cli 0.170.0"
            help_out = self.EXEC_HELP if case == "missing-flags" else full_exec_help
            pin_effect = nullcontext(Path("unused")) if case == "system-conflict" else FileNotFoundError
            os_name = "posix" if case == "non-windows" else "nt"
            with (self.subTest(case=case),
                  patch.object(hostops, "os", SimpleNamespace(name=os_name, environ={"ProgramData": r"C:\ProgramData"})),
                  patch.object(hostops, "_a10_find_executable", return_value=("OBSERVED", executable, binary_sha)),
                  patch.object(hostops, "_a10_is_native_executable", return_value=True),
                  patch.object(hostops, "_a10_pin_local_path", side_effect=[pin_effect, FileNotFoundError, FileNotFoundError]),
                  patch.object(hostops.tempfile, "TemporaryDirectory", return_value=nullcontext("fake-temp")),
                  patch.object(models, "_bounded_native_codex", side_effect=[
                      self._output(ver_out), self._output(self.ROOT_HELP), self._output(help_out),
                  ])):
                ev = hostops._a10_collect_r7_internal_evidence(self.SHA, as_of=as_of)
            if case == "prerelease":
                self.assertEqual(ev["binary"]["version_status"], "PRERELEASE_UNSUPPORTED")
                self.assertIsNone(ev["binary"]["version"])
                self.assertEqual(ev["readiness_verdict"], "HOLD_UNSUPPORTED")
            elif case == "missing-flags":
                self.assertEqual(ev["cli_declarations"]["exec_flags"], "NOT_DECLARED")
                self.assertEqual(ev["layers"]["read_only_policy"], {
                    "status": "NOT_DECLARED", "basis": "SANDBOX_OR_CONFIG_FLAGS_NOT_DECLARED",
                })
                self.assertEqual(ev["readiness_verdict"], "HOLD_UNSUPPORTED")
            elif case == "system-conflict":
                self.assertEqual(ev["layers"]["system_config"]["status"], "CONFLICTING_POLICY_PRESENT")
                self.assertEqual(ev["readiness_verdict"], "HOLD_CONFLICT")
            elif case == "post-probe-drift":
                self.assertEqual(ev["binary"]["state"], "UNSAFE")
                self.assertIsNone(ev["binary"]["sha256"])
                self.assertTrue(all(v == "UNKNOWN" for v in ev["cli_declarations"].values()))
                self.assertEqual(ev["readiness_verdict"], "HOLD_CONFLICT")
            else:
                self.assertEqual(ev["layers"]["read_only_policy"], {
                    "status": "UNSAFE", "basis": "NON_WINDOWS_BOUNDARY",
                })
                self.assertEqual(ev["readiness_verdict"], "HOLD_CONFLICT")

    def test_r7_protected_a10_sanitizer_compatibility_and_negative_rejection(self):
        """Execute actual .github/workflows/issue-ingress.yml A10 JS sanitizer offline via Node."""
        import os
        import shutil

        node = shutil.which("node") or shutil.which("node.exe")
        if not node and os.name == "nt" and os.environ.get("RUNNER_TEMP"):
            runner_root = Path(os.environ["RUNNER_TEMP"]).parents[1]
            for version in ("node24", "node20"):
                candidate = runner_root / "externals" / version / "bin" / "node.exe"
                if candidate.is_file():
                    node = str(candidate)
                    break
        if not node:
            self.skipTest("Node CLI unavailable: hosted Windows JS sanitizer verification required")
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        workflow = workflow.split("  hostops-d5-carrier:", 1)[0]
        script = "\n".join(line[12:] if line.startswith("            ") else line
                           for line in workflow.split("          script: |\n", 1)[1].splitlines())
        encode = lambda x: json.dumps(x, ensure_ascii=True, separators=(",", ":"))

        def rehash_public(rec):
            copy = copy_mod.deepcopy(rec)
            copy["a10_readiness"].pop("public_observation_sha256", None)
            digest = hashlib.sha256(json.dumps(copy, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()
            copy["a10_readiness"]["public_observation_sha256"] = digest
            return copy

        copy_mod = copy
        sha = "f" * 40
        bin_sha = "b" * 64
        r1251_obs = {
            "binary": "OBSERVED", "observed_binary_sha256": bin_sha,
            "version": "DIFFERS_FROM_SOURCE_VERSION", "root_help": "USAGE_OBSERVED",
            "root_flags": "DECLARED", "exec_help": "USAGE_OBSERVED", "exec_flags": "DECLARED",
            "config_override_flags": "DECLARED", "feature_disable_flag": "DECLARED",
            "catalog": "DEFAULT_CACHE_PRESENT",
        }
        r1251 = hostops._a10_readiness_receipt(17, sha, observations=r1251_obs)
        matched = hostops._a10_readiness_receipt(17, sha, observations={**r1251_obs, "version": "MATCHES_SOURCE_VERSION"})
        absent = hostops._a10_readiness_receipt(17, sha, observations={"binary": "NOT_FOUND_IN_SCOPE"})
        source_only = hostops._a10_readiness_receipt(17, sha)
        base_ctx = {
            "eventName": "issues",
            "repo": {"owner": "trung-via", "repo": "ai-commerce"},
            "issue": {"number": 17},
            "sha": sha,
            "payload": {
                "action": "opened",
                "sender": {"login": "trung-via"},
                "issue": {
                    "user": {"login": "trung-via"},
                    "title": "[HOSTOPS READ] A10-O2b R7a readiness",
                    "body": encode({"schema": hostops.SCHEMA, "operation": self.OP, "parameters": {}}),
                },
            },
        }
        cases = [
            {"name": "r1251_compat", "body": encode(r1251), "ctx": base_ctx,
             "status": "HOLD", "code": "HOST_UNVERIFIED", "expected": r1251},
            {"name": "matches_version", "body": encode(matched), "ctx": base_ctx,
             "status": "HOLD", "code": "HOST_UNVERIFIED", "expected": matched},
            {"name": "binary_absent", "body": encode(absent), "ctx": base_ctx,
             "status": "HOLD", "code": "HOST_UNVERIFIED", "expected": absent},
            {"name": "source_present", "body": encode(source_only), "ctx": base_ctx,
             "status": "BLOCKED", "code": "A10_PROTECTED_WORKFLOW_REQUIRED", "expected": source_only},
        ]
        # Negative cases: forged positive enums, HOST_READINESS_VERIFIED, inference=True, wrong owner, extra fields
        for layer in ("system_config", "account_config", "disabled_features", "read_only_policy"):
            forged = copy.deepcopy(r1251)
            forged["a10_readiness"][layer] = "VERIFIED"
            cases.append({"name": f"forged_{layer}", "body": encode(rehash_public(forged)), "ctx": base_ctx,
                          "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})
        forged_state = copy.deepcopy(r1251)
        forged_state["code"] = "HOST_READINESS_VERIFIED"
        forged_state["a10_readiness"]["state"] = "HOST_READINESS_VERIFIED"
        cases.append({"name": "forged_verified_state", "body": encode(rehash_public(forged_state)), "ctx": base_ctx,
                      "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})
        forged_inf = copy.deepcopy(r1251)
        forged_inf["a10_readiness"]["native_inference_executed"] = True
        cases.append({"name": "forged_inference", "body": encode(rehash_public(forged_inf)), "ctx": base_ctx,
                      "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})
        leaked_internal = {**r1251, "a10_effective_config_evidence": {"secret": "PRIVATE_SECRET"}}
        cases.append({"name": "leaked_internal_field", "body": encode(leaked_internal), "ctx": base_ctx,
                      "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})
        tampered_digest = copy.deepcopy(r1251)
        tampered_digest["a10_readiness"]["public_observation_sha256"] = "0" * 64
        cases.append({"name": "tampered_digest", "body": encode(tampered_digest), "ctx": base_ctx,
                      "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})
        wrong_sha = copy.deepcopy(r1251)
        wrong_sha["source_sha"] = "0" * 40
        cases.append({"name": "wrong_source_sha", "body": encode(rehash_public(wrong_sha)), "ctx": base_ctx,
                      "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})
        bad_cli = copy.deepcopy(r1251)
        bad_cli["a10_readiness"]["exec_help"] = "UNKNOWN"
        cases.append({"name": "inconsistent_cli", "body": encode(rehash_public(bad_cli)), "ctx": base_ctx,
                      "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})
        wrong_sender_ctx = copy.deepcopy(base_ctx)
        wrong_sender_ctx["payload"]["sender"]["login"] = "attacker"
        cases.append({"name": "wrong_sender", "body": encode(r1251), "ctx": wrong_sender_ctx,
                      "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})
        injected_param_ctx = copy.deepcopy(base_ctx)
        injected_param_ctx["payload"]["issue"]["body"] = encode(
            {"schema": hostops.SCHEMA, "operation": self.OP, "parameters": {"path": "PRIVATE_SECRET"}}
        )
        cases.append({"name": "injected_param", "body": encode(r1251), "ctx": injected_param_ctx,
                      "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})

        harness = r"""
const fs = require('fs'), path = require('path'), vm = require('vm');
const cases = JSON.parse(fs.readFileSync(process.argv[1],'utf8'));
const script = fs.readFileSync(process.argv[2],'utf8');
(async () => {
  for (const item of cases) {
    fs.writeFileSync(path.join(process.env.RUNNER_TEMP,'personal-hostops-result.json'),item.body,'utf8');
    const comments = [];
    const github = {rest:{issues:{createComment:async args => { comments.push(args.body); }}}};
    await vm.runInNewContext('(async () => {\n'+script+'\n})()',
      {require,process,context:item.ctx,github,Buffer});
    if (comments.length !== 1 || !comments[0].startsWith('AI_COMMERCE_PERSONAL_HOSTOPS_RESULT_V1\n'))
      throw new Error(item.name+': missing result');
    const result = JSON.parse(comments[0].split('\n').slice(1).join('\n'));
    if (result.status !== item.status || result.code !== item.code)
      throw new Error(item.name+': unexpected '+JSON.stringify(result));
    if (item.expected) require('assert').deepStrictEqual(result,item.expected,item.name+': changed receipt');
    if (JSON.stringify(result).includes('PRIVATE_SECRET'))
      throw new Error(item.name+': private data leak');
  }
  process.stdout.write('A10_VERIFIED_CASES='+cases.length);
})().catch(error => { console.error(error); process.exitCode=1; });
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "cases.json").write_text(encode(cases), encoding="utf-8")
            (path / "workflow.js").write_text(script, encoding="utf-8")
            completed = subprocess.run(
                [node, "-e", harness, str(path / "cases.json"), str(path / "workflow.js")],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30, env={**os.environ, "RUNNER_TEMP": str(path)}, check=False,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr[-3000:])
        self.assertIn("A10_VERIFIED_CASES=" + str(len(cases)), completed.stdout)

    def _emit_r7c_public_receipt(
        self,
        *,
        sha=None,
        version="0.170.0",
        exec_help=None,
        pin_effects=None,
        binary_state="OBSERVED",
        post_probe_drift=False,
        program_data=r"C:\ProgramData",
        user_profile=None,
    ):
        from ai_commerce.opportunity.core import models

        target_sha = self.SHA if sha is None else sha
        raw = b"observed r7c binary"
        binary_sha = hashlib.sha256(raw).hexdigest()
        full_exec_help = self.EXEC_HELP.replace(
            b"      --json", b"      --ignore-user-config\n      --strict-config\n      --json"
        )
        chosen_exec_help = full_exec_help if exec_help is None else exec_help
        env = {**self._protected_env(), "GITHUB_SHA": target_sha, "GITHUB_WORKFLOW_SHA": target_sha}
        if program_data is not None:
            env["ProgramData"] = program_data
        if user_profile is not None:
            env["USERPROFILE"] = user_profile
        executable = self._binary(PureWindowsPath("D:/Codex/codex.exe"), raw)
        executable.resolve.return_value = executable
        if post_probe_drift:
            executable.open.side_effect = [BytesIO(raw), BytesIO(raw), BytesIO(raw), BytesIO(b"drifted-binary")]
        else:
            executable.open.side_effect = lambda _: BytesIO(raw)
        find_result = (
            ("OBSERVED", executable, binary_sha) if binary_state == "OBSERVED"
            else (binary_state, None, None)
        )
        pin_side_effect = FileNotFoundError if pin_effects is None else pin_effects
        with (patch.object(hostops, "_a10_find_executable", return_value=find_result),
              patch.object(hostops, "_a10_is_native_executable", return_value=True),
              patch.object(hostops, "_a10_pin_local_path", side_effect=pin_side_effect),
              patch.object(hostops.tempfile, "TemporaryDirectory", return_value=nullcontext(r"C:\Temp\a10-r7c")),
              patch.object(Path, "read_bytes", side_effect=AssertionError("must not read private files")),
              patch.object(Path, "read_text", side_effect=AssertionError("must not read private files")),
              patch.object(hostops, "_a10_collect_readiness") as legacy_collect,
              patch.object(models, "_bounded_native_codex", side_effect=[
                  self._output(f"codex-cli {version}".encode()),
                  self._output(self.ROOT_HELP),
                  self._output(chosen_exec_help),
              ]) as runner):
            code, receipt = self._main(event("read", self.OP, {}), env)
        legacy_collect.assert_not_called()
        if binary_state == "OBSERVED":
            self.assertEqual([c.args[0][1:] for c in runner.call_args_list],
                             [["--version"], ["--help"], ["exec", "--help"]])
        else:
            runner.assert_not_called()
        return code, receipt, binary_sha

    def test_r7c_check_codes_match_protected_r7b_negative_only_vocabulary(self):
        self.assertEqual(hostops._A10_CHECK_CODES["system_config"], ("CONFLICTING_POLICY_PRESENT", "UNSAFE"))
        self.assertEqual(hostops._A10_CHECK_CODES["account_config"],
                         ("MISSING_PRIVATE_CONFIG", "CONFLICTING_PRIVATE_CONFIG", "UNSAFE"))
        self.assertEqual(hostops._A10_CHECK_CODES["disabled_features"], ("NOT_DECLARED", "UNSAFE"))
        self.assertEqual(hostops._A10_CHECK_CODES["read_only_policy"], ("NOT_DECLARED", "UNSAFE"))
        all_codes = {c for codes in hostops._A10_CHECK_CODES.values() for c in codes}
        self.assertNotIn("VERIFIED", all_codes)
        self.assertNotIn("HOST_READINESS_VERIFIED", all_codes)

    def test_r7c_end_to_end_negative_observations_and_no_private_read_or_inference(self):
        full_exec_help = self.EXEC_HELP.replace(
            b"      --json", b"      --ignore-user-config\n      --strict-config\n      --json"
        )
        missing_disable_help = full_exec_help.replace(
            b"      --disable <FEATURE>", b"          --disable <FEATURE>"
        )

        # 1. System config present (metadata-only, no file read, no path leaked)
        code, rec, bin_sha = self._emit_r7c_public_receipt(
            pin_effects=[FileNotFoundError, nullcontext(Path("unused"))],
        )
        self.assertEqual((code, rec["status"], rec["code"]), (2, "HOLD", "HOST_UNVERIFIED"))
        row = rec["a10_readiness"]
        self.assertEqual(row["system_config"], "CONFLICTING_POLICY_PRESENT")
        self.assertEqual(row["account_config"], "UNKNOWN")
        self.assertEqual(row["disabled_features"], "UNKNOWN")
        self.assertEqual(row["read_only_policy"], "UNKNOWN")
        self.assertEqual(row["observed_binary_sha256"], bin_sha)
        self.assertFalse(row["native_inference_executed"])
        self.assertNotIn("ProgramData", json.dumps(rec))

        # 2. System config unsafe (reparse/access failure)
        code, rec, _ = self._emit_r7c_public_receipt(pin_effects=[OSError("reparse")])
        self.assertEqual((code, rec["status"], rec["code"]), (2, "HOLD", "HOST_UNVERIFIED"))
        self.assertEqual(rec["a10_readiness"]["system_config"], "UNSAFE")
        self.assertEqual(rec["a10_readiness"]["account_config"], "UNKNOWN")

        # 3. Missing config override flags -> read_only_policy NOT_DECLARED, disabled_features UNKNOWN
        code, rec, _ = self._emit_r7c_public_receipt(exec_help=self.EXEC_HELP)
        row = rec["a10_readiness"]
        self.assertEqual(row["exec_flags"], "NOT_DECLARED")
        self.assertEqual(row["config_override_flags"], "NOT_DECLARED")
        self.assertEqual(row["feature_disable_flag"], "DECLARED")
        self.assertEqual(row["read_only_policy"], "NOT_DECLARED")
        self.assertEqual(row["disabled_features"], "UNKNOWN")

        # 4. Missing --disable flag -> both disabled_features and read_only_policy NOT_DECLARED
        code, rec, _ = self._emit_r7c_public_receipt(exec_help=missing_disable_help)
        row = rec["a10_readiness"]
        self.assertEqual(row["feature_disable_flag"], "NOT_DECLARED")
        self.assertEqual(row["exec_flags"], "NOT_DECLARED")
        self.assertEqual(row["disabled_features"], "NOT_DECLARED")
        self.assertEqual(row["read_only_policy"], "NOT_DECLARED")

        # 5. Post-probe binary drift -> UNSAFE binary/disabled_features/read_only_policy, CLI UNKNOWN
        code, rec, _ = self._emit_r7c_public_receipt(post_probe_drift=True)
        row = rec["a10_readiness"]
        self.assertEqual(row["binary"], "UNSAFE")
        self.assertIsNone(row["observed_binary_sha256"])
        self.assertEqual(row["disabled_features"], "UNSAFE")
        self.assertEqual(row["read_only_policy"], "UNSAFE")
        for field in ("version", "root_help", "exec_help", "root_flags", "exec_flags",
                      "config_override_flags", "feature_disable_flag", "catalog", "account_config"):
            self.assertEqual(row[field], "UNKNOWN")

        # 6. Discovery-time unsafe binary + system conflict
        code, rec, _ = self._emit_r7c_public_receipt(
            binary_state="UNSAFE", pin_effects=[nullcontext(Path("unused"))],
        )
        row = rec["a10_readiness"]
        self.assertEqual(row["binary"], "UNSAFE")
        self.assertIsNone(row["observed_binary_sha256"])
        self.assertEqual(row["system_config"], "CONFLICTING_POLICY_PRESENT")
        self.assertEqual(row["disabled_features"], "UNSAFE")
        self.assertEqual(row["read_only_policy"], "UNSAFE")

        # 7. #1251 baseline with default cache present, all flags declared, all 4 layers UNKNOWN
        code, rec, _ = self._emit_r7c_public_receipt(
            user_profile=r"C:\Users\operator",
            pin_effects=[FileNotFoundError, FileNotFoundError, FileNotFoundError, nullcontext(Path("unused"))],
        )
        row = rec["a10_readiness"]
        self.assertEqual(row["catalog"], "DEFAULT_CACHE_PRESENT")
        for layer in ("system_config", "account_config", "disabled_features", "read_only_policy"):
            self.assertEqual(row[layer], "UNKNOWN")
        self.assertNotIn("operator", json.dumps(rec))

    def test_r7c_binding_tampering_downgrades_to_unknown_hold_without_leaks(self):
        from ai_commerce.opportunity.core import models

        bin_sha = "b" * 64
        help_sha = "c" * 64
        now = datetime.now(timezone.utc)
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        stale_iso = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        future_iso = (now + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def make_ev(*, source_sha=self.SHA, observed_at=now_iso, windows_boundary=True,
                    account_config=None):
            return models.make_codex_effective_config_evidence(
                source_sha=source_sha,
                observed_at=observed_at,
                binary={"state": "OBSERVED", "sha256": bin_sha, "version_status": "STABLE_SEMVER",
                        "version": "0.170.0", "help_sha256": help_sha},
                cli_declarations={
                    "root_help": "USAGE_OBSERVED", "root_flags": "DECLARED",
                    "exec_help": "USAGE_OBSERVED", "exec_flags": "DECLARED",
                    "config_override_flags": "DECLARED", "feature_disable_flag": "DECLARED",
                },
                system_config={"status": "CONFLICTING_POLICY_PRESENT",
                               "basis": "KNOWN_SYSTEM_POLICY_FILE_PRESENT", "known_paths_checked": 1},
                account_config=account_config or {
                    "status": "UNKNOWN", "basis": "REMOTE_ACCOUNT_POLICY_UNPROVABLE_OFFLINE",
                },
                windows_boundary=windows_boundary,
            )

        valid_ev = make_ev()
        # Direct binding checks fail closed on stale, future, source, policy, binary, version, help, digest drift
        for name, ev, kwargs, expected_code in (
            ("stale", make_ev(observed_at=stale_iso), {"source_sha": self.SHA, "as_of": now_iso}, "CODEX_EVIDENCE_STALE"),
            ("future", make_ev(observed_at=future_iso), {"source_sha": self.SHA, "as_of": now_iso}, "CODEX_EVIDENCE_FUTURE"),
            ("source_drift", make_ev(source_sha="e" * 40), {"source_sha": self.SHA, "as_of": now_iso}, "CODEX_EVIDENCE_SOURCE_MISMATCH"),
            ("policy_drift", valid_ev, {"source_sha": self.SHA, "as_of": now_iso, "policy_sha256": "0" * 64}, "CODEX_EVIDENCE_POLICY_MISMATCH"),
            ("binary_drift", valid_ev, {"source_sha": self.SHA, "as_of": now_iso, "binary_sha256": "0" * 64}, "CODEX_EVIDENCE_BINARY_MISMATCH"),
            ("version_drift", valid_ev, {"source_sha": self.SHA, "as_of": now_iso, "version": "0.164.0"}, "CODEX_EVIDENCE_VERSION_MISMATCH"),
            ("help_drift", valid_ev, {"source_sha": self.SHA, "as_of": now_iso, "help_sha256": "0" * 64}, "CODEX_EVIDENCE_HELP_MISMATCH"),
            ("grant_drift", valid_ev, {"source_sha": self.SHA, "as_of": now_iso, "host_verification_sha256": "0" * 64}, "CODEX_EVIDENCE_GRANT_MISMATCH"),
        ):
            with self.subTest(binding=name), self.assertRaisesRegex(models.SignalValidationError, expected_code):
                hostops._a10_project_public_observations(ev, **kwargs)

        # Non-Windows read_only_policy UNSAFE with observed binary downgrades to UNKNOWN (R7b requires binary=UNSAFE)
        non_win = make_ev(windows_boundary=False)
        projected_non_win = hostops._a10_project_public_observations(non_win, source_sha=self.SHA, as_of=now_iso)
        self.assertNotIn("read_only_policy", projected_non_win)

        # Dedicated-home negative account_config projects only for exact deterministic bases
        for acct_status, acct_basis in (
            ("MISSING_PRIVATE_CONFIG", "DEDICATED_HOME_AUTH_ABSENT"),
            ("CONFLICTING_PRIVATE_CONFIG", "DEDICATED_HOME_FORBIDDEN_CONFIG_PRESENT"),
            ("UNSAFE", "DEDICATED_HOME_UNSAFE"),
        ):
            ev_acct = make_ev(account_config={"status": acct_status, "basis": acct_basis})
            proj = hostops._a10_project_public_observations(ev_acct, source_sha=self.SHA, as_of=now_iso)
            self.assertEqual(proj["account_config"], acct_status)

        # Protected READ downgrades any tampered/stale/malformed/exception evidence to all-UNKNOWN HOLD
        tampered_policy = copy.deepcopy(valid_ev)
        tampered_policy["policy_sha256"] = "0" * 64
        tampered_digest = copy.deepcopy(valid_ev)
        tampered_digest["evidence_sha256"] = "0" * 64
        forged_verified = copy.deepcopy(valid_ev)
        forged_verified["layers"]["system_config"] = {"status": "VERIFIED", "basis": "KNOWN_SYSTEM_POLICY_FILE_PRESENT", "known_paths_checked": 1}
        forged_inf = copy.deepcopy(valid_ev)
        forged_inf["native_inference_executed"] = True
        contradictory = copy.deepcopy(valid_ev)
        contradictory["layers"]["disabled_features"] = {"status": "NOT_DECLARED", "basis": "DISABLE_FLAG_NOT_DECLARED"}

        bad_returns = [
            ("stale", make_ev(observed_at=stale_iso)),
            ("future", make_ev(observed_at=future_iso)),
            ("wrong_source", make_ev(source_sha="e" * 40)),
            ("tampered_policy", tampered_policy),
            ("tampered_digest", tampered_digest),
            ("forged_verified", forged_verified),
            ("forged_inference", forged_inf),
            ("contradictory_layer", contradictory),
            ("malformed_none", None),
            ("malformed_private", {"private_bytes": "PRIVATE_SECRET_BYTES"}),
            ("collector_exception", RuntimeError("PRIVATE_STACK_SECRET")),
        ]
        for name, bad in bad_returns:
            with self.subTest(tamper=name):
                mock_kwargs = {"side_effect": bad} if isinstance(bad, Exception) else {"return_value": bad}
                with patch.object(hostops, "_a10_collect_r7_internal_evidence", **mock_kwargs):
                    code, rec = self._main(event("read", self.OP, {}), self._protected_env())
                self.assertEqual((code, rec["status"], rec["code"]), (2, "HOLD", "HOST_UNVERIFIED"))
                row = rec["a10_readiness"]
                self.assertIsNone(row["observed_binary_sha256"])
                self.assertFalse(row["native_inference_executed"])
                for field in hostops._A10_CHECK_CODES:
                    self.assertEqual(row[field], "UNKNOWN")
                serialized = json.dumps(rec)
                self.assertNotIn("PRIVATE_SECRET_BYTES", serialized)
                self.assertNotIn("PRIVATE_STACK_SECRET", serialized)

        # Defense-in-depth receipt normalization strips contradictory negative claims
        contradictory_obs = {
            "binary": "OBSERVED", "observed_binary_sha256": bin_sha,
            "exec_help": "USAGE_OBSERVED", "exec_flags": "DECLARED",
            "config_override_flags": "DECLARED", "feature_disable_flag": "DECLARED",
            "disabled_features": "NOT_DECLARED", "read_only_policy": "NOT_DECLARED",
            "system_config": "VERIFIED", "account_config": "VERIFIED",
        }
        rec = hostops._a10_readiness_receipt(17, self.SHA, observations=contradictory_obs)
        for field in ("disabled_features", "read_only_policy", "system_config", "account_config"):
            self.assertEqual(rec["a10_readiness"][field], "UNKNOWN")
        unsafe_obs = {
            "binary": "OBSERVED", "observed_binary_sha256": bin_sha,
            "disabled_features": "UNSAFE", "read_only_policy": "UNSAFE",
        }
        rec2 = hostops._a10_readiness_receipt(17, self.SHA, observations=unsafe_obs)
        self.assertEqual(rec2["a10_readiness"]["disabled_features"], "UNKNOWN")
        self.assertEqual(rec2["a10_readiness"]["read_only_policy"], "UNKNOWN")

    def test_r7c_emitted_python_receipts_pass_actual_protected_r7b_js_sanitizer(self):
        """Run newly emitted R7c Python receipts through actual .github/workflows/issue-ingress.yml JS in Node."""
        import os
        import shutil
        from ai_commerce.opportunity.core import models

        node = shutil.which("node") or shutil.which("node.exe")
        if not node and os.name == "nt" and os.environ.get("RUNNER_TEMP"):
            runner_root = Path(os.environ["RUNNER_TEMP"]).parents[1]
            for version in ("node24", "node20"):
                candidate = runner_root / "externals" / version / "bin" / "node.exe"
                if candidate.is_file():
                    node = str(candidate)
                    break
        if not node:
            self.skipTest("Node CLI unavailable: hosted Windows JS sanitizer verification required")
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        workflow = workflow.split("  hostops-d5-carrier:", 1)[0]
        script = "\n".join(line[12:] if line.startswith("            ") else line
                           for line in workflow.split("          script: |\n", 1)[1].splitlines())
        encode = lambda x: json.dumps(x, ensure_ascii=True, separators=(",", ":"))

        def rehash_public(rec):
            cloned = copy.deepcopy(rec)
            cloned["a10_readiness"].pop("public_observation_sha256", None)
            digest = hashlib.sha256(
                json.dumps(cloned, sort_keys=True, separators=(",", ":")).encode("ascii")
            ).hexdigest()
            cloned["a10_readiness"]["public_observation_sha256"] = digest
            return cloned

        sha = "f" * 40
        full_exec_help = self.EXEC_HELP.replace(
            b"      --json", b"      --ignore-user-config\n      --strict-config\n      --json"
        )
        missing_disable_help = full_exec_help.replace(
            b"      --disable <FEATURE>", b"          --disable <FEATURE>"
        )
        _, rec_sys_conflict, _ = self._emit_r7c_public_receipt(
            sha=sha, pin_effects=[nullcontext(Path("unused"))],
        )
        _, rec_sys_unsafe, _ = self._emit_r7c_public_receipt(
            sha=sha, pin_effects=[OSError("reparse")],
        )
        _, rec_ro_not_declared, _ = self._emit_r7c_public_receipt(
            sha=sha, exec_help=self.EXEC_HELP,
        )
        _, rec_disable_not_declared, _ = self._emit_r7c_public_receipt(
            sha=sha, exec_help=missing_disable_help,
        )
        _, rec_unsafe_binary, _ = self._emit_r7c_public_receipt(
            sha=sha, post_probe_drift=True,
        )
        _, rec_baseline_1251, _ = self._emit_r7c_public_receipt(
            sha=sha, user_profile=r"C:\Users\operator",
            pin_effects=[FileNotFoundError, FileNotFoundError, FileNotFoundError, nullcontext(Path("unused"))],
        )
        stale_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale_ev = models.make_codex_effective_config_evidence(
            source_sha=sha, observed_at=stale_iso,
            binary={"state": "OBSERVED", "sha256": "b" * 64, "version_status": "STABLE_SEMVER",
                    "version": "0.170.0", "help_sha256": "c" * 64},
            cli_declarations={
                "root_help": "USAGE_OBSERVED", "root_flags": "DECLARED",
                "exec_help": "USAGE_OBSERVED", "exec_flags": "DECLARED",
                "config_override_flags": "DECLARED", "feature_disable_flag": "DECLARED",
            },
            system_config={"status": "CONFLICTING_POLICY_PRESENT",
                           "basis": "KNOWN_SYSTEM_POLICY_FILE_PRESENT", "known_paths_checked": 1},
            account_config={"status": "UNKNOWN", "basis": "REMOTE_ACCOUNT_POLICY_UNPROVABLE_OFFLINE"},
            windows_boundary=True,
        )
        with patch.object(hostops, "_a10_collect_r7_internal_evidence", return_value=stale_ev):
            _, rec_stale_downgraded = self._main(
                event("read", self.OP, {}),
                {**self._protected_env(), "GITHUB_SHA": sha, "GITHUB_WORKFLOW_SHA": sha},
            )

        base_ctx = {
            "eventName": "issues",
            "repo": {"owner": "trung-via", "repo": "ai-commerce"},
            "issue": {"number": 17},
            "sha": sha,
            "payload": {
                "action": "opened",
                "sender": {"login": "trung-via"},
                "issue": {
                    "user": {"login": "trung-via"},
                    "title": "[HOSTOPS READ] A10-O2b R7c readiness",
                    "body": encode({"schema": hostops.SCHEMA, "operation": self.OP, "parameters": {}}),
                },
            },
        }
        cases = [
            {"name": "r7c_system_conflict", "body": encode(rec_sys_conflict), "ctx": base_ctx,
             "status": "HOLD", "code": "HOST_UNVERIFIED", "expected": rec_sys_conflict},
            {"name": "r7c_system_unsafe", "body": encode(rec_sys_unsafe), "ctx": base_ctx,
             "status": "HOLD", "code": "HOST_UNVERIFIED", "expected": rec_sys_unsafe},
            {"name": "r7c_ro_not_declared", "body": encode(rec_ro_not_declared), "ctx": base_ctx,
             "status": "HOLD", "code": "HOST_UNVERIFIED", "expected": rec_ro_not_declared},
            {"name": "r7c_disable_not_declared", "body": encode(rec_disable_not_declared), "ctx": base_ctx,
             "status": "HOLD", "code": "HOST_UNVERIFIED", "expected": rec_disable_not_declared},
            {"name": "r7c_unsafe_binary", "body": encode(rec_unsafe_binary), "ctx": base_ctx,
             "status": "HOLD", "code": "HOST_UNVERIFIED", "expected": rec_unsafe_binary},
            {"name": "r7c_baseline_1251", "body": encode(rec_baseline_1251), "ctx": base_ctx,
             "status": "HOLD", "code": "HOST_UNVERIFIED", "expected": rec_baseline_1251},
            {"name": "r7c_stale_downgraded", "body": encode(rec_stale_downgraded), "ctx": base_ctx,
             "status": "HOLD", "code": "HOST_UNVERIFIED", "expected": rec_stale_downgraded},
        ]
        # Negative tampered receipts must be BLOCKED by actual protected R7b JS sanitizer
        for name, mutate in (
            ("contradictory_disabled_not_declared", lambda r: r["a10_readiness"].__setitem__("disabled_features", "NOT_DECLARED")),
            ("contradictory_ro_not_declared", lambda r: r["a10_readiness"].__setitem__("read_only_policy", "NOT_DECLARED")),
            ("contradictory_disabled_unsafe", lambda r: r["a10_readiness"].__setitem__("disabled_features", "UNSAFE")),
            ("contradictory_ro_unsafe", lambda r: r["a10_readiness"].__setitem__("read_only_policy", "UNSAFE")),
            ("forged_system_verified", lambda r: r["a10_readiness"].__setitem__("system_config", "VERIFIED")),
            ("forged_inference", lambda r: r["a10_readiness"].__setitem__("native_inference_executed", True)),
        ):
            bad = copy.deepcopy(rec_baseline_1251)
            mutate(bad)
            cases.append({"name": name, "body": encode(rehash_public(bad)), "ctx": base_ctx,
                          "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})
        bad_unsafe_cli = copy.deepcopy(rec_unsafe_binary)
        bad_unsafe_cli["a10_readiness"]["version"] = "DIFFERS_FROM_SOURCE_VERSION"
        cases.append({"name": "unsafe_binary_with_version", "body": encode(rehash_public(bad_unsafe_cli)),
                      "ctx": base_ctx, "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})
        wrong_owner_ctx = copy.deepcopy(base_ctx)
        wrong_owner_ctx["payload"]["issue"]["user"]["login"] = "attacker"
        cases.append({"name": "wrong_issue_owner", "body": encode(rec_sys_conflict), "ctx": wrong_owner_ctx,
                      "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})
        private_leak = {**rec_sys_conflict, "private_dump": "PRIVATE_SECRET"}
        cases.append({"name": "private_bytes_leak", "body": encode(private_leak), "ctx": base_ctx,
                      "status": "BLOCKED", "code": "INVALID_PUBLIC_A10_READINESS_RECEIPT"})

        harness = r"""
const fs = require('fs'), path = require('path'), vm = require('vm');
const cases = JSON.parse(fs.readFileSync(process.argv[1],'utf8'));
const script = fs.readFileSync(process.argv[2],'utf8');
(async () => {
  for (const item of cases) {
    fs.writeFileSync(path.join(process.env.RUNNER_TEMP,'personal-hostops-result.json'),item.body,'utf8');
    const comments = [];
    const github = {rest:{issues:{createComment:async args => { comments.push(args.body); }}}};
    await vm.runInNewContext('(async () => {\n'+script+'\n})()',
      {require,process,context:item.ctx,github,Buffer});
    if (comments.length !== 1 || !comments[0].startsWith('AI_COMMERCE_PERSONAL_HOSTOPS_RESULT_V1\n'))
      throw new Error(item.name+': missing result');
    const result = JSON.parse(comments[0].split('\n').slice(1).join('\n'));
    if (result.status !== item.status || result.code !== item.code)
      throw new Error(item.name+': unexpected '+JSON.stringify(result));
    if (item.expected) require('assert').deepStrictEqual(result,item.expected,item.name+': changed receipt');
    if (JSON.stringify(result).includes('PRIVATE_SECRET'))
      throw new Error(item.name+': private data leak');
  }
  process.stdout.write('R7C_VERIFIED_CASES='+cases.length);
})().catch(error => { console.error(error); process.exitCode=1; });
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "cases.json").write_text(encode(cases), encoding="utf-8")
            (path / "workflow.js").write_text(script, encoding="utf-8")
            completed = subprocess.run(
                [node, "-e", harness, str(path / "cases.json"), str(path / "workflow.js")],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30, env={**os.environ, "RUNNER_TEMP": str(path)}, check=False,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr[-3000:])
        self.assertIn("R7C_VERIFIED_CASES=" + str(len(cases)), completed.stdout)


class WakeHubOperationalSnapshotTests(unittest.TestCase):
    SHA = "4" * 40
    SECRET = "PRIVATE-SNAPSHOT-SENTINEL"
    OP = "wakehub_operational_snapshot"

    def setUp(self):
        from ai_commerce.wakehub_runtime import runner

        self.runtime = runner
        local = tempfile.TemporaryDirectory()
        self.addCleanup(local.cleanup)
        self.local = Path(local.name).resolve()
        self.path = self.local / "journal.sqlite3"
        self.root = self.local / "checkout"
        self.root.mkdir()
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute(f"PRAGMA application_id={runner._APP_ID}")
        self.db.execute("PRAGMA user_version=3")
        self.db.execute(runner._PROJECT_WAKE_TABLE)
        self.selection = runner.ProjectSelection("g-p-test-project", self.SECRET)

    def write_reservation(self, decision_id, packet_id, phase, **fields):
        saved = self.runtime._ProjectReservation(self.selection, phase, **fields)
        self.db.execute("INSERT INTO project_wakes VALUES (?, ?, ?, ?)",
                        (decision_id, packet_id, self.selection.chat_id(saved.chat_url), saved.record()))

    def collect(self, owner="owner"):
        from ai_commerce.hostops_v3 import security

        probes = {
            "task": "TASK_READY", "history": "HIST_NEVER_RAN", "log": "LOG_UNAVAILABLE",
            "health": "HEALTH_ABSENT", "status": "OBSERVED",
        }
        ef02 = dict(task_state="Ready", listener_process_count=1, task_interactive=True,
                    hidden_launcher_configured=True)
        cdp = {
            "status": "OBSERVED", "code": "NO_LISTENER", "listener_count": 0, "loopback_count": 0,
            "unexpected_binding_count": 0, "chrome_owned_loopback_count": 0, "same_session_chrome_count": 0,
            "devtools_protocol_ok": None, "infrastructure_ready": False,
        }
        with patch.object(security, "windows_identity", return_value=(owner, False)), \
             patch.object(acquisition, "_native_local_app_data", return_value=self.local), \
             patch.object(hostops, "_wake_project_journal_path", return_value=self.path), \
             patch.object(hostops, "ROOTS", {"workspace": self.root}), \
             patch.object(self.runtime, "_private_identity", return_value=owner), \
             patch.object(hostops, "_wake_supervisor_observation", return_value=probes), \
             patch.object(hostops, "_cdp_9444_topology", return_value=cdp), \
             patch.object(hostops, "_runner_runtime_inventory", return_value={"runners": [ef02] * 3}), \
             patch.object(hostops.time, "time_ns", return_value=1_800_000_000_000_000_000):
            return hostops._collect_wakehub_operational_snapshot(17, self.SHA)

    def test_live_wal_reads_recent_current_and_retained_without_writing(self):
        self.assertEqual(self.db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        self.db.execute("PRAGMA wal_autocheckpoint=0")
        chat = f"https://chatgpt.com/g/{self.selection.project_id}/c/00000000-0000-0000-0000-000000000017"
        self.write_reservation("1" * 64, "a" * 64, "CREATE_RESERVED")
        self.write_reservation("2" * 64, "b" * 64, "TARGET_BOUND", chat_url=chat)
        self.write_reservation("3" * 64, "c" * 64, "UI_TURN_OBSERVED", chat_url=chat.replace("17", "18"),
                               document="a" * 64, turn_ref=self.SECRET)
        self.write_reservation("4" * 64, "d" * 64, "SEND_RESERVED", document="b" * 64,
                               payload_sha256="c" * 64, native_staging=True)
        self.write_reservation("5" * 64, "e" * 64, "PRE_SEND", opening=True, payload_sha256="c" * 64)
        paths = (self.path, self.path.with_name("journal.sqlite3-wal"))
        before = tuple(path.read_bytes() for path in paths)
        names = {path.name for path in self.local.iterdir()}
        receipt = self.collect()
        journal = receipt["wakehub_snapshot"]["journal"]
        self.assertEqual(journal["status"], "OBSERVED")
        self.assertEqual(journal["tables"]["decision_demands"], "ABSENT")
        self.assertEqual([row["phase"] for row in journal["recent"]],
                         ["PRE_SEND", "SEND_RESERVED", "UI_TURN_OBSERVED", "TARGET_BOUND", "CREATE_RESERVED"])
        self.assertTrue(journal["recent"][0]["opening"])
        self.assertEqual(journal["recent"][1]["effect"], "SEND_FENCE")
        self.assertTrue(journal["recent"][1]["native_staging"])
        self.assertTrue(journal["recent"][2]["turn_ref_present"])
        self.assertEqual(journal["project_agy"], "NOT_OBSERVED")
        self.assertEqual(journal["project_timing"], "UNAVAILABLE")
        self.assertNotIn(self.SECRET, hostops._wake_json(receipt))
        self.assertNotIn(chat, hostops._wake_json(receipt))
        self.assertEqual(self.collect(), receipt)
        self.assertEqual(tuple(path.read_bytes() for path in paths), before)
        self.assertEqual({path.name for path in self.local.iterdir()}, names)

    def test_url_independent_final_is_read_as_completed(self):
        self.selection = self.runtime.ProjectSelection(self.runtime.cdp_doorbell._OWNER_PROJECT_ID)
        document, payload = "b" * 64, "c" * 64
        turn_ref = self.runtime.cdp_doorbell._local_project_turn_ref(document, None, payload)
        for number in range(23):
            phase = "PRE_SEND" if number < 3 else "SEND_RESERVED"
            self.write_reservation(f"{number:064x}", f"{number + 32:064x}", phase, document=document,
                                   payload_sha256=payload, opening=True, native_staging=True)
        self.write_reservation("d" * 64, "e" * 64, "UI_TURN_OBSERVED", document=document,
                               payload_sha256=payload, native_staging=True, turn_ref=turn_ref)
        original = self.path.read_bytes()
        receipt = self.collect()
        journal = receipt["wakehub_snapshot"]["journal"]
        self.assertEqual(journal["status"], "OBSERVED")
        self.assertEqual(journal["recent"][0]["phase"], "UI_TURN_OBSERVED")
        self.assertTrue(journal["recent"][0]["turn_ref_present"])
        self.assertEqual(journal["unresolved"], {
            "scanned": 24, "malformed": 0, "truncated": False,
            "counts": {"PRE_SEND": 3, "CREATE_RESERVED": 0, "TARGET_BOUND": 0, "SEND_RESERVED": 20},
        })
        public = hostops._wake_json(receipt)
        for value in (document, payload, turn_ref, self.selection.project_url):
            self.assertNotIn(value, public)
        self.assertEqual(self.path.read_bytes(), original)

    def test_exact_packet_decision_operation_and_source_event_correlation(self):
        r = self.runtime
        for ddl in (r._DECISION_TABLES["decision_demands"], r._DECISION_TABLES["decision_proposals"],
                    r._DECISION_TABLES["decision_outbox"], r._CONTINUITY_TABLES["continuity_packets"],
                    r._SOURCE_TABLE, r._TABLES["events"], r._EXECUTION_TABLES["execution_source_events"],
                    r._EXECUTION_TABLES["execution_requests"]):
            self.db.execute(ddl)
        identity = r.SourceIdentity(r._EF02, r.REPOSITORY, 102, 1)
        alias = r.ExecutionAlias("ef02_attempt", (r.REPOSITORY, "batch", "action", "attempt"))
        proof = {
            "repository": r.REPOSITORY, "run_id": 102, "run_attempt": 1, "batch_id": "batch",
            "actions": [{"action_id": "action", "attempt_id": "attempt", "status": "EXECUTION_UNKNOWN",
                         "private": self.SECRET}],
        }
        coverage = r.DecisionCoverage(identity, "7" * 64, alias, r.digest(proof))
        demand = r.DecisionDemand("a" * 32, "consumer", "obligation", "revision", (coverage,), "DECISION_NEEDED")
        operation = r.NextOperation("consumer", "scope", "child", self.SECRET,
                                    r.EffectIdentity("namespace", "resource", "scope"))
        intent = r.Journal._admit_decision_operation(self.db, operation)
        self.assertNotEqual(intent.execution_id, demand.execution_id)
        proposal = r.DecisionProposal(demand.decision_id, 1, "1" * 64, next_operation=operation)
        decision_sha, checkpoint = r.Journal._decision_commitments(demand, proposal)
        packet = r.ContinuityPacket(demand.execution_id, demand.decision_id, checkpoint,
                                    json.dumps({"private": self.SECRET}))
        self.db.execute("INSERT INTO decision_demands VALUES (?, ?, ?)",
                        (demand.decision_id, demand.obligation_key, json.dumps(asdict(demand), sort_keys=True)))
        self.db.execute("INSERT INTO continuity_packets VALUES (?, ?, ?, ?, ?)",
                        (packet.packet_id, packet.execution_id, packet.decision_id, packet.checkpoint, packet.context))
        self.db.execute("INSERT INTO decision_proposals VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (demand.decision_id, 1, checkpoint, None, proposal.proposal_sha256, decision_sha,
                         intent.operation_id))
        self.db.execute("UPDATE decision_outbox SET state='UNKNOWN' WHERE operation_id=?", (intent.operation_id,))
        self.db.execute("INSERT INTO source_identities VALUES (?, ?, ?)",
                        (identity.key, coverage.event_key, json.dumps(asdict(identity))))
        self.db.execute("INSERT INTO execution_source_events VALUES (?, ?)", (identity.key, json.dumps(proof)))
        record = {
            "event": {"payload_sha256": coverage.payload_sha256}, "status": "UNKNOWN_EFFECT",
            "code": "AGY_TIMEOUT", "evidence": {"local_send": {"agy_attempt": {"code": "AGY_TIMEOUT", "elapsed_ms": 50}}},
        }
        self.db.execute("INSERT INTO events VALUES (?, ?, ?, 1, 1, ?)",
                        (coverage.event_key, self.SECRET, self.SHA, json.dumps(record)))
        self.write_reservation(demand.decision_id, packet.packet_id, "SEND_RESERVED",
                               document="a" * 64, payload_sha256="b" * 64)

        receipt = self.collect()
        journal = receipt["wakehub_snapshot"]["journal"]
        row, = journal["recent"]
        self.assertEqual((row["correlation"], row["execution_id"], row["operation_correlation"], row["operation_id"],
                          row["operation_execution_id"], row["operation_state"]),
                         ("MATCHED", demand.execution_id, "MATCHED", intent.operation_id, intent.execution_id, "UNKNOWN"))
        source, = journal["events"]
        self.assertEqual((source["state"], source["ef02_action_state"], source["agy"], source["agy_elapsed_ms"]),
                         ("UNKNOWN_EFFECT", "EXECUTION_UNKNOWN", "UNKNOWN", 50))
        self.assertEqual(journal["project_agy"], "NOT_OBSERVED")
        self.assertNotIn(self.SECRET, hostops._wake_json(receipt))

        def assert_unproven(state):
            observed = self.collect()["wakehub_snapshot"]["journal"]
            current, = observed["recent"]
            self.assertEqual(current["operation_correlation"], state)
            self.assertIsNone(current["operation_id"])
            self.assertIsNone(current["operation_state"])
            self.assertEqual(current["correlation"], "MATCHED")
            self.assertEqual(observed["events"], [source])

        self.db.execute("UPDATE decision_outbox SET contract=? WHERE operation_id=?", (self.SECRET, intent.operation_id))
        assert_unproven("MALFORMED")
        self.db.execute("UPDATE decision_outbox SET contract=? WHERE operation_id=?",
                        (json.dumps(asdict(operation), sort_keys=True), intent.operation_id))
        unrelated = r.Journal._admit_decision_operation(
            self.db, r.NextOperation("consumer", "wrong-scope", "child", self.SECRET))
        self.db.execute("UPDATE decision_proposals SET operation_id=?", (unrelated.operation_id,))
        assert_unproven("MALFORMED")
        self.db.execute("UPDATE decision_proposals SET operation_id=?", (intent.operation_id,))
        self.db.execute("DELETE FROM execution_requests WHERE execution_id=?", (intent.execution_id,))
        assert_unproven("MISSING")
        self.db.execute("DROP TABLE execution_requests")
        assert_unproven("UNAVAILABLE")

        self.db.execute("UPDATE source_identities SET event_key=?", ("8" * 64,))
        journal = self.collect()["wakehub_snapshot"]["journal"]
        self.assertEqual(journal["recent"][0]["event_correlation"], "UNCORRELATED")
        self.assertEqual(journal["events"], [])

    def test_project_diagnostic_requires_exact_live_reservation_and_payload(self):
        from ai_commerce.remote import local_completion_handoff

        r = self.runtime
        owner = local_completion_handoff._windows_process_sid() if os.name == "nt" else "owner"
        self.selection = r.ProjectSelection(r.cdp_doorbell._OWNER_PROJECT_ID)
        self.db.execute(r._DECISION_TABLES["decision_demands"])
        self.db.execute(r._CONTINUITY_TABLES["continuity_packets"])
        identity = r.SourceIdentity(r._EF02, r.REPOSITORY, 102, 1)
        alias = r.ExecutionAlias("ef02_attempt", (r.REPOSITORY, "batch", "action", "attempt"))
        coverage = r.DecisionCoverage(identity, "7" * 64, alias, "8" * 64)
        demand = r.DecisionDemand("a" * 32, "consumer", "obligation", "revision", (coverage,), "DECISION_NEEDED")
        packet = r.ContinuityPacket(demand.execution_id, demand.decision_id, "b" * 64, json.dumps({"private": self.SECRET}))
        self.db.execute("INSERT INTO decision_demands VALUES (?, ?, ?)",
                        (demand.decision_id, demand.obligation_key, json.dumps(asdict(demand), sort_keys=True)))
        self.db.execute("INSERT INTO continuity_packets VALUES (?, ?, ?, ?, ?)",
                        (packet.packet_id, packet.execution_id, packet.decision_id, packet.checkpoint, packet.context))
        payload = r.bytes_digest(self.SECRET.encode("ascii"))
        self.write_reservation(demand.decision_id, packet.packet_id, "SEND_RESERVED",
                               document="d" * 64, payload_sha256=payload)
        reservation_id = r._ProjectReservation.id_for(packet, self.selection)
        request = r._ProjectDoorbell(None, self.selection, reservation_id, self.SECRET.encode("ascii"))
        saved = r._ProjectReservation(self.selection, "SEND_RESERVED", document="d" * 64, payload_sha256=payload)
        txn = SimpleNamespace(journal=r.Journal(self.path, self.root), owner=owner)
        diagnostic = r._ProjectWakeDiagnostic(txn, request, packet, saved)
        now = 1_800_000_000_000

        def observe():
            return self.collect(owner)["wakehub_snapshot"]["journal"]

        with redirect_stderr(io.StringIO()) as log:
            self.assertEqual(observe()["project_agy"], "NOT_OBSERVED")
        self.assertIn("PROJECT_WAKE_DIAGNOSTIC READ_ABSENT", log.getvalue())
        with patch.object(r, "_private_identity", return_value=owner), \
             patch.object(r, "time_ns", side_effect=((now - 2) * 10**6, (now - 1) * 10**6, now * 10**6)), \
             patch.object(r, "monotonic_ns", side_effect=(0, 12_000_000)):
            with r._project_wake_timing(request.event_key, "PREFLIGHT", diagnostic) as (note, finish):
                note("T05_COMPOSER_READY")
                finish("READY")
            diagnostic.record_agy(None)
            pending = observe()
            self.assertEqual(pending["project_agy"], "CALL_PENDING")
            self.assertIsNone(pending["project_diagnostic"]["agy"]["code"])
            diagnostic.record_agy(r._AgyOutcome("AGY_TIMEOUT", 123))

        journal = observe()
        evidence = journal["project_diagnostic"]
        self.assertEqual((evidence["reservation_id"], evidence["payload_sha256"]), (reservation_id, payload))
        self.assertEqual(evidence["phases"], {
            "PREFLIGHT": {"observed_at_ms": now - 2, "status": "READY", "elapsed_ms": {"T05_COMPOSER_READY": 12}},
        })
        self.assertEqual(evidence["agy"], {"call_boundary_at_ms": now - 1, "observed_at_ms": now,
                                          "status": "UNKNOWN", "code": "AGY_TIMEOUT", "elapsed_ms": 123})
        path = self.path.with_name(r._PROJECT_DIAGNOSTIC_NAME)
        self.assertNotIn(self.SECRET, path.read_text(encoding="ascii"))
        self.assertNotIn(self.SECRET, hostops._wake_json(journal))
        receipt = self.collect(owner)
        receipt["wakehub_snapshot"]["journal"]["project_agy"] = "INVOKED"
        receipt["wakehub_snapshot"]["journal"]["project_diagnostic"]["agy"]["status"] = "INVOKED"
        with self.assertRaisesRegex(hostops.Denied, "INVALID_WAKEHUB_OPERATIONAL_SNAPSHOT"):
            hostops._validate_wakehub_operational_snapshot(receipt)

        close_diagnostic = r._ProjectWakeDiagnostic(txn, request, packet, saved)
        send_steps = {"T08_CLICK_CALL": 100, "T08_CLICK_RETURNED": 120}
        close_steps = {"T13_CLOSE_CALL": 0, "T14_CLOSE_ACK": 5,
                       "T15_TARGET_ABSENT": 7, "T16_SURVIVOR_OBSERVED": 7}
        with patch.object(r, "_private_identity", return_value=owner), patch.object(r, "time_ns", return_value=now * 10**6):
            close_diagnostic.record_phase("NATIVE_SEND", "PROJECT_USER_TURN_UNVERIFIED", send_steps)
            close_diagnostic.record_phase("TAB_CLOSE", "CLOSED", close_steps)
        collected = hostops._validate_wakehub_operational_snapshot(self.collect(owner))
        after_close = collected["wakehub_snapshot"]["journal"]
        self.assertEqual(after_close["project_diagnostic"], close_diagnostic.value)
        self.assertEqual(after_close["project_diagnostic"]["phases"]["TAB_CLOSE"],
                         {"observed_at_ms": now, "status": "CLOSED", "elapsed_ms": close_steps})
        self.assertEqual(after_close["recent"][0]["effect"], "SEND_FENCE")
        self.assertFalse(after_close["recent"][0]["turn_ref_present"])

        for send_status, steps in (
            ("PROJECT_USER_TURN_UNVERIFIED", send_steps),
            ("UI_TURN_OBSERVED", dict(send_steps, T10_EXACT_USER=200, T12_UI_FINISHED=210)),
        ):
            for status in ("WAIT_USER_RECEIPT", "WAIT_DRAFT", "PROBE_ERROR"):
                with self.subTest(native_status=send_status, tab_status=status):
                    diagnostic = r._ProjectWakeDiagnostic(txn, request, packet, saved)
                    with patch.object(r, "_private_identity", return_value=owner), \
                         patch.object(r, "time_ns", return_value=now * 10**6):
                        diagnostic.record_phase("NATIVE_SEND", send_status, steps)
                        diagnostic.record_phase("TAB_CLOSE", status, {})
                    validated = hostops._validate_wakehub_operational_snapshot(self.collect(owner))
                    self.assertEqual(validated["wakehub_snapshot"]["journal"]["project_diagnostic"], diagnostic.value)

        for status, steps in (
            ("PROJECT_NATIVE_CLICK_TIMEOUT", {"T08_CLICK_CALL": 100, "T08_CLICK_TIMEOUT": 10100}),
            ("PROJECT_NATIVE_CLICK_ELEMENT_DETACHED", {"T08_CLICK_CALL": 100, "T08_CLICK_ELEMENT_DETACHED": 491}),
            ("PROJECT_NATIVE_CLICK_ERROR", {"T08_CLICK_CALL": 100, "T08_CLICK_ERROR": 250}),
            ("PROJECT_CDP_UNAVAILABLE", {"T08_CLICK_CALL": 100, "T08_CLICK_DISCONNECTED": 300}),
            ("UI_TURN_OBSERVED", {"T08_CLICK_CALL": 100, "T08_CLICK_TIMEOUT": 10100,
                                  "T09_SCOPED_URL": 10200, "T10_EXACT_USER": 10300, "T12_UI_FINISHED": 10350}),
        ):
            typed = copy.deepcopy(evidence)
            typed["agy"] = None
            typed["phases"]["NATIVE_SEND"] = {"observed_at_ms": now, "status": status, "elapsed_ms": steps}
            path.write_text(json.dumps(typed), encoding="ascii")
            with self.subTest(typed_click_status=status):
                collected = self.collect(owner)
                validated = hostops._validate_wakehub_operational_snapshot(collected)
                self.assertEqual(validated["wakehub_snapshot"]["journal"]["project_diagnostic"], typed)
        for label, bad_phase, bad_status, bad_steps in (
            ("duplicate-click-outcome", "NATIVE_SEND", "PROJECT_NATIVE_CLICK_TIMEOUT",
             {"T08_CLICK_RETURNED": 100, "T08_CLICK_TIMEOUT": 10100}),
            ("returned-with-click-failure", "NATIVE_SEND", "PROJECT_NATIVE_CLICK_TIMEOUT",
             {"T08_CLICK_CALL": 100, "T08_CLICK_RETURNED": 120}),
            ("disconnected-with-observed", "NATIVE_SEND", "UI_TURN_OBSERVED",
             {"T08_CLICK_CALL": 100, "T08_CLICK_DISCONNECTED": 120, "T12_UI_FINISHED": 150}),
            ("click-step-in-preflight", "PREFLIGHT", "READY",
             {"T05_COMPOSER_READY": 12, "T08_CLICK_TIMEOUT": 10100}),
            ("click-status-in-readback", "READBACK", "PROJECT_NATIVE_CLICK_TIMEOUT",
             {"T05_COMPOSER_READY": 12}),
            ("unknown-click-status", "NATIVE_SEND", "PROJECT_NATIVE_CLICK_ARBITRARY",
             {"T08_CLICK_CALL": 100, "T08_CLICK_ERROR": 250}),
            ("unknown-close-status", "TAB_CLOSE", "PROJECT_TAB_ARBITRARY", {}),
            ("close-with-native-timing", "TAB_CLOSE", "CLOSED", {"T02_CDP_CONNECTED": 12}),
            ("close-step-in-send", "NATIVE_SEND", "RETURNED", {"T13_CLOSE_CALL": 12}),
        ):
            bad_diag = copy.deepcopy(evidence)
            bad_diag["agy"] = None
            bad_diag["phases"][bad_phase] = {"observed_at_ms": now, "status": bad_status, "elapsed_ms": bad_steps}
            path.write_text(json.dumps(bad_diag), encoding="ascii")
            with self.subTest(invalid_typed_click=label), redirect_stderr(io.StringIO()) as log:
                rejected = observe()
                self.assertIn("PROJECT_WAKE_DIAGNOSTIC READ_STALE_OR_INVALID", log.getvalue())
                self.assertIsNone(rejected["project_diagnostic"])
            bad_receipt = copy.deepcopy(receipt)
            bad_receipt["wakehub_snapshot"]["journal"]["project_agy"] = "NOT_OBSERVED"
            bad_receipt["wakehub_snapshot"]["journal"]["project_timing"] = "OBSERVED"
            bad_receipt["wakehub_snapshot"]["journal"]["project_diagnostic"] = bad_diag
            with self.assertRaisesRegex(hostops.Denied, "INVALID_WAKEHUB_OPERATIONAL_SNAPSHOT"):
                hostops._validate_wakehub_operational_snapshot(bad_receipt)

        for field in ("decision_id", "packet_id", "reservation_id", "payload_sha256"):
            path.write_text(json.dumps(dict(evidence, **{field: "0" * 64})), encoding="ascii")
            with self.subTest(field=field), redirect_stderr(io.StringIO()) as log:
                unmatched = observe()
                self.assertIsNone(unmatched["project_diagnostic"])
                self.assertEqual(unmatched["project_agy"], "NOT_OBSERVED")
                self.assertIn("PROJECT_WAKE_DIAGNOSTIC FROZEN_IDENTITY_NOT_OBSERVED", log.getvalue())
        stale = copy.deepcopy(evidence)
        stale["phases"]["PREFLIGHT"]["observed_at_ms"] -= r._PROJECT_DIAGNOSTIC_MAX_AGE_MS + 1
        fabricated = copy.deepcopy(evidence)
        fabricated["phases"]["PREFLIGHT"]["elapsed_ms"]["T06_INSERTED"] = 13
        for raw in (json.dumps(stale), json.dumps(fabricated), json.dumps(evidence)[:-1], "null",
                    json.dumps(dict(evidence, raw=self.SECRET)), " " * (r._PROJECT_DIAGNOSTIC_LIMIT + 1)):
            path.write_text(raw, encoding="ascii")
            with redirect_stderr(io.StringIO()) as log:
                journal = observe()
            self.assertIn("PROJECT_WAKE_DIAGNOSTIC READ_STALE_OR_INVALID", log.getvalue())
            self.assertIsNone(journal["project_diagnostic"])
            self.assertEqual(journal["recent"][0]["effect"], "SEND_FENCE")
            self.assertEqual(journal["project_timing"], "UNAVAILABLE")

        path.write_text(json.dumps(evidence), encoding="ascii")
        with patch.object(r._Transaction, "read", side_effect=OSError(self.SECRET)), redirect_stderr(io.StringIO()) as log:
            unavailable = observe()
        self.assertIn("PROJECT_WAKE_DIAGNOSTIC READ_FAILED", log.getvalue())
        self.assertNotIn(self.SECRET, log.getvalue())
        self.assertIsNone(unavailable["project_diagnostic"])
        self.assertEqual(unavailable["project_agy"], "NOT_OBSERVED")
        self.assertEqual(unavailable["recent"][0]["effect"], "SEND_FENCE")

        path.write_text(json.dumps(close_diagnostic.value), encoding="ascii")
        newer = replace(demand, obligation="independent")
        newer_packet = replace(packet, decision_id=newer.decision_id)
        self.db.execute("INSERT INTO decision_demands VALUES (?, ?, ?)",
                        (newer.decision_id, newer.obligation_key, json.dumps(asdict(newer), sort_keys=True)))
        self.db.execute("INSERT INTO continuity_packets VALUES (?, ?, ?, ?, ?)",
                        (newer_packet.packet_id, newer_packet.execution_id, newer_packet.decision_id,
                         newer_packet.checkpoint, newer_packet.context))
        newer_saved = r._ProjectReservation(self.selection, "PRE_SEND", payload_sha256=payload)
        self.write_reservation(newer.decision_id, newer_packet.packet_id, "PRE_SEND", payload_sha256=payload)
        newer_request = replace(request, event_key=r._ProjectReservation.id_for(newer_packet, self.selection))
        latest = r._ProjectWakeDiagnostic(txn, newer_request, newer_packet, newer_saved)
        with patch.object(r, "_private_identity", return_value=owner), patch.object(r, "time_ns", return_value=now * 10**6):
            latest.record_phase("PREFLIGHT", "READY", {"T05_COMPOSER_READY": 12})
            old_readback = r._ProjectWakeDiagnostic(txn, request, packet, saved, readback=True)
            old_readback.record_phase("READBACK", "RETURNED", {})
        collected = hostops._validate_wakehub_operational_snapshot(self.collect(owner))
        self.assertEqual(collected["wakehub_snapshot"]["journal"]["project_diagnostic"], latest.value)

    def test_wal_without_sidecars_is_not_opened_or_repaired(self):
        self.assertEqual(self.db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        self.db.close()
        before = self.path.read_bytes()
        names = {item.name for item in self.local.iterdir()}
        self.assertEqual(self.collect()["wakehub_snapshot"]["journal"]["status"], "WAL_SIDECARS_UNAVAILABLE")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual({item.name for item in self.local.iterdir()}, names)

    def test_summary_bound_and_malformed_record_preserve_other_observations(self):
        for number in range(40):
            self.write_reservation(f"{number:064x}", f"{number + 80:064x}", "PRE_SEND", payload_sha256="c" * 64)
        self.db.execute("INSERT INTO project_wakes VALUES (?, ?, NULL, ?)", ("d" * 64, "e" * 64, self.SECRET))
        receipt = self.collect()
        snap = receipt["wakehub_snapshot"]
        self.assertEqual(len(snap["journal"]["recent"]), 4)
        self.assertEqual(snap["journal"]["unresolved"], {
            "scanned": 32, "malformed": 1, "truncated": True,
            "counts": {"PRE_SEND": 31, "CREATE_RESERVED": 0, "TARGET_BOUND": 0, "SEND_RESERVED": 0},
        })
        self.assertEqual(snap["supervisor"]["log"], "LOG_UNAVAILABLE")
        self.assertLessEqual(len(hostops._wake_json(receipt).encode("ascii")) + 1, 8192)
        self.assertNotIn(self.SECRET, hostops._wake_json(receipt))

    def test_absent_malformed_unsupported_and_locked_journal(self):
        self.db.execute("PRAGMA user_version=99")
        self.assertEqual(self.collect()["wakehub_snapshot"]["journal"]["status"], "UNSUPPORTED")
        self.db.execute("PRAGMA user_version=3")
        self.db.execute("BEGIN EXCLUSIVE")
        try:
            self.assertEqual(self.collect()["wakehub_snapshot"]["journal"]["status"], "LOCKED")
        finally:
            self.db.execute("ROLLBACK")
        self.db.close()
        self.path.write_text(self.SECRET, encoding="utf-8")
        self.assertEqual(self.collect()["wakehub_snapshot"]["journal"]["status"], "MALFORMED")
        self.path.unlink()
        receipt = self.collect()
        snap = receipt["wakehub_snapshot"]
        self.assertEqual(snap["journal"]["status"], "ABSENT")
        self.assertEqual(snap["cdp_9444"]["code"], "NO_LISTENER")
        self.assertEqual(snap["supervisor"]["health"], "HEALTH_ABSENT")
        self.assertEqual(snap["ef02"]["ef02_01"]["listener_count"], 1)
        self.assertFalse(self.path.exists())

    def test_valid_receipt_and_strict_negative_shapes(self):
        self.write_reservation("1" * 64, "2" * 64, "PRE_SEND", payload_sha256="a" * 64)
        receipt = self.collect()
        self.assertEqual(hostops._validate_wakehub_operational_snapshot(receipt), receipt)
        for section, field, value in (
            ("journal", "raw", self.SECRET), ("journal", "project_timing", "T06_INSERTED"),
            ("supervisor", "health", self.SECRET), ("cdp_9444", "listener_count", True),
            ("ef02", "manifest_9444", self.SECRET),
        ):
            forged = copy.deepcopy(receipt)
            forged["wakehub_snapshot"][section][field] = value
            with self.subTest(section=section, field=field), self.assertRaisesRegex(
                    hostops.Denied, "INVALID_WAKEHUB_OPERATIONAL_SNAPSHOT"):
                hostops._validate_wakehub_operational_snapshot(forged)
        receipt["wakehub_snapshot"]["journal"]["recent"][0]["effect"] = "SEND_FENCE"
        with self.assertRaisesRegex(hostops.Denied, "INVALID_WAKEHUB_OPERATIONAL_SNAPSHOT"):
            hostops._validate_wakehub_operational_snapshot(receipt)

    def test_operation_requires_empty_read_parameters_and_phase_b_dispatch(self):
        for params in ({"path": "C:/private"}, {"port": 9444}, {"limit": 5}):
            with self.subTest(params=params), self.assertRaisesRegex(hostops.Denied, "INVALID_PARAMETERS"):
                hostops.parse_event(event("read", self.OP, params), "read")
        payload = event("read", self.OP, {})
        request = hostops.parse_event(payload, "read")
        with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
            hostops.perform(request)
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(event("write", self.OP, {}), "write")
        event_path, output = self.local / "event.json", self.local / "receipt.json"
        event_path.write_text(json.dumps(payload), encoding="utf-8")
        with patch.object(hostops, "os", SimpleNamespace(name="nt", environ={"GITHUB_EVENT_PATH": str(event_path)})), \
             patch.object(hostops, "_collect_wakehub_operational_snapshot") as collect, ExitStack() as files:
            self.assertEqual(hostops._run_personal_operation(SimpleNamespace(mode="read", output=str(output)), files), 2)
        collect.assert_not_called()
        self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["code"], "PUBLIC_TRANSPORT_GAP")

        bound = BoundPersonalReceiptTests
        snapshot = dict(self.collect(), source_sha=bound.SHA)
        with bound.dispatch("read", self.OP) as (payload, env, output):
            def collect_after_create(issue_number, source_sha):
                self.assertEqual(output.read_bytes(), b"")
                return copy.deepcopy(snapshot)

            with patch.object(hostops, "_collect_wakehub_operational_snapshot", side_effect=collect_after_create) as collect:
                self.assertEqual(bound.run_main("read", payload, output), 0)
                collect.assert_called_once_with(17, bound.SHA)
            raw = output.read_bytes()
            self.assertLessEqual(len(raw), 8192)
            self.assertEqual(json.loads(raw), {
                **snapshot, "repository_id": bound.REPO_ID, "repository_owner_id": bound.OWNER_ID,
                "issue_id": 97, "request_sha256": hashlib.sha256(payload["issue"]["body"].encode("utf-8")).hexdigest(),
                "event_name": "issues", "workflow_ref": env["GITHUB_WORKFLOW_REF"], "workflow_sha": bound.SHA,
                "run_id": "937", "run_attempt": "1", "approval_comment_id": None,
                "approval_comment_created_at": None, "approval_comment_updated_at": None,
            })

    def test_invalid_bound_snapshot_dispatch_stops_before_collection(self):
        bound = BoundPersonalReceiptTests
        with bound.dispatch("read", self.OP) as (payload, env, output), \
             patch.object(hostops, "_collect_wakehub_operational_snapshot") as collect:
            wrong_output = output.with_name("personal-hostops-result-936-1.json")
            self.assertEqual(bound.run_main("read", payload, wrong_output), 2)
            self.assertFalse(wrong_output.exists())
            for fields, key, bad in (
                (payload, "action", "edited"), (payload, "comment", {"id": 43}),
                (payload["repository"], "id", 42), (payload["sender"], "id", 42),
                (env, "GITHUB_EVENT_NAME", "issue_comment"), (env, "GITHUB_ACTOR", "other"),
                (env, "HOSTOPS_NATIVE_WORKFLOW_SHA", "b" * 40), (env, "GITHUB_RUN_ATTEMPT", "2"),
            ):
                with self.subTest(key=key), patch.dict(fields, {key: bad}):
                    target = output.with_name("personal-hostops-result-937-2.json") if key == "GITHUB_RUN_ATTEMPT" else output
                    self.assertEqual(bound.run_main("read", payload, target), 2)
                    self.assertFalse(target.exists())
            output.write_bytes(b"existing receipt")
            self.assertEqual(bound.run_main("read", payload, output), 2)
            self.assertEqual(output.read_bytes(), b"existing receipt")
            collect.assert_not_called()
        with bound.dispatch("write", self.OP) as (payload, _, output), \
             patch.object(hostops, "_collect_wakehub_operational_snapshot") as collect:
            self.assertEqual(bound.run_main("write", payload, output), 2)
            self.assertFalse(output.exists())
            collect.assert_not_called()

    def test_bound_snapshot_blocks_invalid_collector_envelopes(self):
        bound = BoundPersonalReceiptTests
        snapshot = dict(self.collect(), source_sha=bound.SHA)
        for value in (
            dict(snapshot, issue_number=18), dict(snapshot, source_sha="b" * 40),
            dict(snapshot, wakehub_snapshot={**snapshot["wakehub_snapshot"], "raw": self.SECRET}),
        ):
            with bound.dispatch("read", self.OP) as (payload, _, output), \
                 patch.object(hostops, "_collect_wakehub_operational_snapshot", return_value=value):
                self.assertEqual(bound.run_main("read", payload, output), 2)
                receipt = json.loads(output.read_bytes())
                self.assertEqual(receipt["status"], "BLOCKED")
                self.assertEqual(receipt["code"], "INVALID_WAKEHUB_OPERATIONAL_SNAPSHOT")
                self.assertEqual((receipt["issue_number"], receipt["source_sha"]), (17, bound.SHA))
                self.assertNotIn("wakehub_snapshot", receipt)

    def test_bound_snapshot_trims_events_to_fit_binding_and_newline_or_blocks(self):
        bound = BoundPersonalReceiptTests
        self.write_reservation("1" * 64, "2" * 64, "PRE_SEND", payload_sha256="a" * 64)
        snapshot = dict(self.collect(), source_sha=bound.SHA)
        journal = snapshot["wakehub_snapshot"]["journal"]
        journal["recent"][0].update(correlation="MATCHED", execution_id="a" * 32, checkpoint="b" * 64,
                                    operation_correlation="UNAVAILABLE", event_correlation="MATCHED")
        with bound.dispatch("read", self.OP) as (payload, _, output), \
             patch.object(hostops, "_collect_wakehub_operational_snapshot", return_value=snapshot):
            self.assertEqual(bound.run_main("read", payload, output), 0)
            # With the event removed, true replaces false and frees one byte.
            trimmed_limit = len(output.read_bytes()) - 1
        journal["events"] = [{
            "decision_id": "1" * 64, "packet_id": "2" * 64, "event_key": "3" * 64,
            "source_sha": bound.SHA, "state": "PENDING", "reason": "EVENT_PENDING", "ef02_action_state": None,
            "agy": "NOT_OBSERVED", "agy_reason": None, "agy_elapsed_ms": None,
        }]
        self.assertLessEqual(len(hostops._wake_json(snapshot)) + 1, trimmed_limit - 1)
        for limit in (trimmed_limit, trimmed_limit - 1):
            with self.subTest(limit=limit), bound.dispatch("read", self.OP) as (payload, _, output), \
                 patch.object(hostops, "MAX_READ", limit), \
                 patch.object(hostops, "_collect_wakehub_operational_snapshot", return_value=copy.deepcopy(snapshot)):
                self.assertEqual(bound.run_main("read", payload, output), 0 if limit == trimmed_limit else 2)
                raw = output.read_bytes()
                receipt = json.loads(raw)
                if limit == trimmed_limit:
                    self.assertEqual(len(raw), limit)
                    self.assertTrue(raw.endswith(b"}\n"))
                    expected = copy.deepcopy(snapshot["wakehub_snapshot"])
                    expected["journal"].update(events=[], events_truncated=True)
                    self.assertEqual(receipt["wakehub_snapshot"], expected)
                else:
                    self.assertEqual(receipt["status"], "BLOCKED")
                    self.assertEqual(receipt["code"], "INVALID_WAKEHUB_OPERATIONAL_SNAPSHOT")
                    self.assertNotIn("wakehub_snapshot", receipt)


class PersonalHostOpsContractTests(unittest.TestCase):
    @staticmethod
    def _standing_snapshot():
        return {
            "status": "OBSERVED", "operation": "standing_read_diagnostics", "windows": True,
            "diagnostics": [{"category": category, "code": hostops._STANDING_CATEGORY_CODES[category][0]}
                            for category in hostops.STANDING_READ_CATEGORIES],
            "arbitrary_shell_enabled": False, "exact_chat_verified": False, "wake_sent": False,
        }

    def test_standing_read_uses_standing_consent_and_owner_event(self):
        value = event("read", "standing_read_diagnostics", {})
        self.assertNotIn("comment", value)
        self.assertEqual(hostops.parse_event(value, "read")["operation"], "standing_read_diagnostics")
        for location in ("sender", "issue"):
            bad = event("read", "standing_read_diagnostics", {})
            (bad["issue"]["user"] if location == "issue" else bad["sender"])["login"] = "other"
            with self.subTest(location=location), self.assertRaises(hostops.Denied):
                hostops.parse_event(bad, "read")
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(event("write", "standing_read_diagnostics", {}), "write")

    def test_standing_read_rejects_all_issue_selectors(self):
        for params in ({"path": "C:/private"}, {"port": 9222}, {"command": "Get-Process"},
                       {"category": "chrome_profile"}, {"pid": 1}, {"root_id": "scratch"}):
            with self.subTest(params=params), self.assertRaisesRegex(hostops.Denied, "INVALID_PARAMETERS"):
                hostops.parse_event(event("read", "standing_read_diagnostics", params), "read")

    def test_standing_read_uses_independently_approved_public_contract(self):
        request = hostops.parse_event(event("read", "standing_read_diagnostics", {}), "read")
        with patch.object(hostops, "_standing_read_snapshot", return_value=self._standing_snapshot()) as collect:
            result = hostops.perform(request)
            collect.assert_called_once_with()
        self.assertEqual(result["status"], "OBSERVED")
        self.assertEqual(result["operation"], "standing_read_diagnostics")
        self.assertEqual(len(result["diagnostics"]), 16)
        self.assertIn("diagnostics", hostops.PERSONAL_PUBLIC_FIELDS)

    def test_standing_read_public_fields_match_protected_workflow(self):
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        fields = re.search(r"const publicFields = \[(.*?)\];", workflow).group(1)
        self.assertEqual(hostops.PERSONAL_PUBLIC_FIELDS, set(re.findall(r"'([^']+)'", fields)) | {"runners"})

    def test_standing_read_protected_workflow_catalog_matches_python_contract(self):
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        match = re.search(r"const standingCatalog = (\[[^\n]+\]);", workflow)
        self.assertIsNotNone(match, "Missing independently reviewed, exact ordered sanitizer table")
        self.assertEqual(json.loads(match.group(1)),
                         [[category, list(codes)]
                          for category, codes in hostops._STANDING_CATEGORY_CODES.items()])
        self.assertIn("INVALID_PUBLIC_DIAGNOSTIC_RECEIPT", workflow)
        self.assertIn("rawNativeText.trim() === JSON.stringify(record)", workflow)
        self.assertIn("record.issue_number === context.issue.number", workflow)
        self.assertIn("record.source_sha === context.sha", workflow)
        self.assertIn("delete sanitized.diagnostics", workflow)

    def test_standing_read_protected_sanitizer_runtime_positive_and_negative(self):
        """Execute the actual GitHub workflow JS with Node, no GitHub or host effects."""
        import copy
        import os
        import shutil
        import subprocess
        node = shutil.which("node") or shutil.which("node.exe")
        if not node and os.name == "nt" and os.environ.get("RUNNER_TEMP"):
            runner_root = Path(os.environ["RUNNER_TEMP"]).parents[1]
            for version in ("node24", "node20"):
                candidate = runner_root / "externals" / version / "bin" / "node.exe"
                if candidate.is_file():
                    node = str(candidate)
                    break
        if not node:
            self.skipTest("Node CLI unavailable: hosted Windows JS sanitizer verification required")
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        # Keep this historical Personal sanitizer harness scoped to its
        # actual job: the new D5 carrier has a different independent JS receipt.
        workflow = workflow.split("  hostops-d5-carrier:", 1)[0]
        self.assertEqual(workflow.count("          script: |"), 1)
        script = "\n".join(line[12:] if line.startswith("            ") else line
                           for line in workflow.split("          script: |\n", 1)[1].splitlines())
        original = {**self._standing_snapshot(),
                    "issue_number": 17,
                    "approval_channel": "CHATGPT_TO_AI_COMMERCE_ISSUE",
                    "remote_shell_enabled": False,
                    "source_sha": "f" * 40}
        encode = lambda x: json.dumps(x, ensure_ascii=True, separators=(",", ":"))
        valid = encode(original)
        cases = [{"name": "valid", "body": valid, "status": "OBSERVED", "code": None}]
        for key, val in (
            ("extra_public_field", {**original, "content_utf8": "PRIVATE_SECRET"}),
            ("private_executor_receipt", {**original, "executors": [{"account": "PRIVATE_SECRET"}]}),
            ("private_bridge_snapshot", {**original, "snapshot": {"executors": [{"account": "PRIVATE_SECRET"}]}}),
            ("wrong_source_sha", {**original, "source_sha": "0" * 40}),
            ("wrong_issue", {**original, "issue_number": 99}),
            ("wrong_approval", {**original, "approval_channel": "OTHER"}),
            ("wrong_flag", {**original, "wake_sent": True}),
            ("wrong_windows", {**original, "windows": 1}),
            ("short_rows", {**original, "diagnostics": original["diagnostics"][:-1]}),
            ("reversed_rows", {**original, "diagnostics": list(reversed(original["diagnostics"]))}),
            ("raw_row", {**original, "diagnostics": [
                {**original["diagnostics"][0], "private_path": "PRIVATE_SECRET"},
                *original["diagnostics"][1:]]}),
            ("foreign_code", {**original, "diagnostics": [
                {"category": original["diagnostics"][0]["category"], "code": "PRIVATE_SECRET"},
                *original["diagnostics"][1:]]}),
        ):
            cases.append({"name": key, "body": encode(val), "status": "BLOCKED",
                          "code": "INVALID_PUBLIC_DIAGNOSTIC_RECEIPT"})
        duplicate_raw = valid.replace('"status":"OBSERVED"',
                                      '"status":"OBSERVED","status":"OBSERVED"', 1)
        cases.append({"name": "duplicate_json_key", "body": duplicate_raw, "status": "BLOCKED",
                      "code": "INVALID_PUBLIC_DIAGNOSTIC_RECEIPT"})
        cases.append({"name": "oversize", "body": valid[:-1] + (',"padding":"' + "x" * 8192 + '"}'),
                      "status": "BLOCKED", "code": "INVALID_PUBLIC_DIAGNOSTIC_RECEIPT"})
        cases.append({"name": "legacy_no_nested_leak",
                      "body": encode({"status": "OBSERVED", "operation": "inventory",
                                     "diagnostics": [{"private_path": "PRIVATE_SECRET"}]}),
                      "status": "OBSERVED", "code": None, "no_diagnostics": True})
        # Exercise the existing protected transport with an independent oracle
        # for every new topology stage code; no new public field is required.
        for code in sorted(PersonalCdp9444TopologyTests.NATIVE_FAILURE_CODES):
            topology = {
                "status": "UNKNOWN", "code": code, "operation": "cdp_9444_topology",
                "cdp_port": 9444, "listener_count": None, "loopback_count": None,
                "unexpected_binding_count": None, "chrome_owned_loopback_count": None,
                "same_session_chrome_count": None, "devtools_protocol_ok": None,
                "infrastructure_ready": False, "exact_chat_verified": False,
                "wake_sent": False, "arbitrary_shell_enabled": False,
                "issue_number": 17, "approval_channel": "CHATGPT_TO_AI_COMMERCE_ISSUE",
                "remote_shell_enabled": False, "source_sha": "f" * 40,
            }
            self.assertLessEqual(len(encode(topology).encode("utf-8")), 8192)
            cases.append({"name": code, "body": encode(topology), "status": "UNKNOWN", "code": code,
                          "no_diagnostics": True, "expected": topology})
            cases.append({"name": code + "_no_nested_leak",
                          "body": encode({**topology, "raw_native": {"path": "PRIVATE_SECRET"},
                                          "diagnostics": [{"message": "PRIVATE_SECRET"}]}),
                          "status": "UNKNOWN", "code": code,
                          "no_diagnostics": True, "expected": topology})
        harness = r"""
const fs = require('fs'), path = require('path'), vm = require('vm');
const cases = JSON.parse(fs.readFileSync(process.argv[1],'utf8'));
const script = fs.readFileSync(process.argv[2],'utf8');
(async () => {
  for (const item of cases) {
    fs.writeFileSync(path.join(process.env.RUNNER_TEMP,'personal-hostops-result.json'),item.body,'utf8');
    const comments = [];
    const context = {repo:{owner:'trung-via',repo:'ai-commerce'},issue:{number:17},sha:'f'.repeat(40)};
    const github = {rest:{issues:{createComment:async args => { comments.push(args.body); }}}};
    await vm.runInNewContext('(async () => {\n'+script+'\n})()',
      {require,process,context,github,Buffer});
    if (comments.length !== 1 || !comments[0].startsWith('AI_COMMERCE_PERSONAL_HOSTOPS_RESULT_V1\n'))
      throw new Error(item.name+': missing result');
    const result = JSON.parse(comments[0].split('\n').slice(1).join('\n'));
    if (result.status !== item.status ||
        (item.code && result.code !== item.code))
      throw new Error(item.name+': unexpected '+JSON.stringify(result));
    if (item.status === 'OBSERVED' && !item.no_diagnostics &&
        (!Array.isArray(result.diagnostics) || result.diagnostics.length !== 16))
      throw new Error(item.name+': diagnostics missing');
    if (item.no_diagnostics && Object.prototype.hasOwnProperty.call(result,'diagnostics'))
      throw new Error(item.name+': leaked legacy diagnostics');
    if (item.expected) require('assert').deepStrictEqual(result,item.expected,item.name+': changed receipt');
    if (JSON.stringify(result).includes('PRIVATE_SECRET'))
      throw new Error(item.name+': private data leak');
  }
  process.stdout.write('VERIFIED_CASES='+cases.length);
})().catch(error => { console.error(error); process.exitCode=1; });
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "cases.json").write_text(encode(cases), encoding="utf-8")
            (path / "workflow.js").write_text(script, encoding="utf-8")
            env = {**os.environ, "RUNNER_TEMP": str(path)}
            completed = subprocess.run(
                [node, "-e", harness, str(path / "cases.json"), str(path / "workflow.js")],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30, env=env, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr[-3000:])
        self.assertIn("VERIFIED_CASES=" + str(len(cases)), completed.stdout)

    def test_standing_read_snapshot_schema_is_fixed_bounded_and_copied(self):
        snapshot = self._standing_snapshot()
        result = hostops._validate_standing_snapshot(snapshot)
        self.assertEqual(len(result["diagnostics"]), 16)
        self.assertLessEqual(len(json.dumps(result).encode()), 8192)
        self.assertEqual(result, snapshot)
        self.assertIsNot(result["diagnostics"], snapshot["diagnostics"])
        self.assertIsNot(result["diagnostics"][0], snapshot["diagnostics"][0])

    def test_standing_read_schema_rejects_raw_fields_and_wrong_types(self):
        base = self._standing_snapshot()
        invalid = [None, [], {**base, "raw": "private"}, {**base, "windows": 1},
                   {**base, "wake_sent": 0}, {**base, "exact_chat_verified": True},
                   {**base, "arbitrary_shell_enabled": True}, {**base, "status": "READY"},
                   {**base, "operation": "read_text"}, {**base, "diagnostics": {}},
                   {**base, "content_utf8": "private"}]
        for value in invalid:
            with self.subTest(value=value), self.assertRaisesRegex(hostops.Denied, "INVALID_PUBLIC_DIAGNOSTIC_RECEIPT"):
                hostops._validate_standing_snapshot(value)

    def test_standing_read_schema_rejects_missing_duplicate_reordered_and_extra_rows(self):
        base = self._standing_snapshot()
        rows = base["diagnostics"]
        for invalid in (rows[:-1], rows + [rows[0]], [rows[0]] * 16, list(reversed(rows))):
            with self.subTest(rows=invalid), self.assertRaises(hostops.Denied):
                hostops._validate_standing_snapshot({**base, "diagnostics": invalid})

    def test_standing_read_schema_rejects_unknown_and_cross_category_codes(self):
        base = self._standing_snapshot()
        for row in (None, {"category": "chrome_profile", "code": "private-path"},
                    {"category": "chrome_profile", "code": "RUNNING"},
                    {"category": "chrome_profile", "code": True},
                    {"category": "chrome_profile", "code": "PRIVATE_READ_CHANNEL_REQUIRED", "path": "private"},
                    {"category": ["chrome_profile"], "code": "PRIVATE_READ_CHANNEL_REQUIRED"}):
            with self.subTest(row=row), self.assertRaises(hostops.Denied):
                hostops._validate_standing_snapshot({**base, "diagnostics": [row, *base["diagnostics"][1:]]})

    def test_fixed_private_metadata_without_content_or_manifest_following(self):
        # No manifest bytes are parsed and its chrome_config field is never
        # followed: the three reviewed literal Chrome config names are the
        # only candidates. No raw names/path/contents enter the public result.
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp)
            root = local / "AI-Commerce"
            root.mkdir()
            with patch.dict(hostops.os.environ, {"LOCALAPPDATA": str(local)}):
                result = hostops._private_d5_metadata_codes()
                self.assertEqual(result["chrome_config"], "KNOWN_CANDIDATES_ABSENT")
                self.assertEqual(result["chrome_profile"], "UNVERIFIED")
                self.assertEqual(result["chrome_markers"], "UNVERIFIED")
                self.assertEqual(result["d5_metadata"], "MANIFEST_ABSENT")
                (root / "wake-readiness.json").write_text(
                    '{"chrome_config":"C:/DO-NOT-FOLLOW/SECRET","private":"SECRET_TOKEN"}',
                    encoding="utf-8")
                with patch.object(hostops.Path, "read_text",
                                  side_effect=AssertionError("private manifest bytes read")):
                    result = hostops._private_d5_metadata_codes()
                self.assertEqual(result["d5_metadata"], "MANIFEST_PRESENT")
                self.assertEqual(result["chrome_config"], "KNOWN_CANDIDATES_ABSENT")
                self.assertNotIn("SECRET", json.dumps(result))

    def test_private_d5_config_profile_markers_locally_reduced_to_enums(self):
        # Existing real Chrome validator is used, but neither the input config
        # nor the manifest, profile paths, and lock-marker bytes are published.
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "Local"
            root = local / "AI-Commerce"
            config = root / "Chrome-Acquisition" / "config.json"
            config.parent.mkdir(parents=True)
            user_data = root / "Chrome-Doorbell"
            profile = user_data / "Default"
            profile.mkdir(parents=True)
            chrome = Path(temp) / "chrome.exe"
            chrome.write_bytes(b"fixture executable, not a signed Chrome proof")
            record = {
                "version": 1, "executable": str(chrome),
                "user_data_dir": str(user_data), "profile_directory": "Default",
                "cdp_endpoint": "http://127.0.0.1:9333",
                "allow_launch": False, "exclusive_user_data": True,
            }
            with patch.dict(hostops.os.environ, {"LOCALAPPDATA": str(local)}):
                config.write_text(json.dumps(record), encoding="utf-8")
                result = hostops._private_d5_metadata_codes()
                self.assertEqual(result["chrome_config"], "KNOWN_CONFIG_EXACT_9333")
                self.assertEqual(result["chrome_profile"], "DEDICATED_DIR_PRESENT")
                self.assertEqual(result["chrome_markers"], "LOCK_MARKERS_ABSENT")
                self.assertEqual(result["d5_metadata"], "MANIFEST_ABSENT")
                self.assertNotIn(str(local), json.dumps(result))
                (user_data / "SingletonLock").write_text("SECRET_MARKER_CONTENT", encoding="utf-8")
                result = hostops._private_d5_metadata_codes()
                self.assertEqual(result["chrome_markers"], "LOCK_MARKER_PRESENT")
                self.assertNotIn("SECRET_MARKER_CONTENT", json.dumps(result))
                record["cdp_endpoint"] = "http://127.0.0.1:9222"
                config.write_text(json.dumps(record), encoding="utf-8")
                self.assertEqual(hostops._private_d5_metadata_codes()["chrome_config"],
                                 "KNOWN_CONFIG_OTHER_PORT")
                (root / "chrome.json").write_text(json.dumps(record), encoding="utf-8")
                result = hostops._private_d5_metadata_codes()
                self.assertEqual(result["chrome_config"], "KNOWN_CANDIDATES_AMBIGUOUS")
                self.assertEqual(result["chrome_profile"], "UNVERIFIED")
                (root / "chrome.json").unlink()
                config.write_text('{"private_token":"VERY_SECRET"}', encoding="utf-8")
                result = hostops._private_d5_metadata_codes()
                self.assertEqual(result["chrome_config"], "KNOWN_CONFIG_NOT_VERIFIED")
                self.assertNotIn("VERY_SECRET", json.dumps(result))

    def test_private_metadata_missing_root_and_nonexistent_reparse_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "Missing"
            with patch.dict(hostops.os.environ, {"LOCALAPPDATA": str(local)}):
                result = hostops._private_d5_metadata_codes()
                self.assertEqual(result["chrome_config"], "KNOWN_CANDIDATES_ABSENT")
                self.assertEqual(result["d5_metadata"], "MANIFEST_ABSENT")
            with patch.dict(hostops.os.environ, {"LOCALAPPDATA": "relative-do-not-accept"}):
                result = hostops._private_d5_metadata_codes()
                self.assertEqual(result["chrome_config"], "UNAVAILABLE")
            self.assertEqual(hostops._fixed_private_metadata_kind(local / "not-found.json"),
                             "ABSENT")

    def test_standing_read_internal_snapshot_never_reads_private_files_or_mutates(self):
        cdp = {"listener_count": 1, "loopback_count": 1, "unexpected_binding_count": 0,
               "chrome_owned_loopback_count": 1, "same_session_chrome_count": 1, "devtools_protocol_ok": True}
        runners = {"runners": [{"task_state": "Running", "listener_process_count": count} for count in (0, 1, 1)]}
        with patch.object(hostops.os, "name", "nt"), patch.object(hostops, "_private_d5_metadata_codes",
            return_value={"chrome_profile": "DEDICATED_DIR_PRESENT",
                          "chrome_config": "KNOWN_CONFIG_EXACT_9333",
                          "chrome_markers": "LOCK_MARKERS_ABSENT",
                          "d5_metadata": "MANIFEST_PRESENT"}), patch.object(
            hostops, "_cdp_9333_status", return_value=cdp), patch.object(
            hostops, "_runner_runtime_inventory", return_value=runners
        ), patch.object(hostops, "_git", side_effect=["a" * 40, " M private-filename\n"]) as git, patch.object(
            hostops.Path, "read_bytes", side_effect=AssertionError("no private bytes")
        ), patch.object(hostops.Path, "read_text", side_effect=AssertionError("no private text")), patch.object(
            hostops, "_git_write", side_effect=AssertionError("no Git write")
        ), patch.object(hostops.subprocess, "run", side_effect=AssertionError("fixed probes mocked")):
            result = hostops._standing_read_snapshot()
        codes = {row["category"]: row["code"] for row in result["diagnostics"]}
        self.assertEqual(codes["ef02_01_task"], "RUNNING")
        self.assertEqual(codes["ef02_01_listener"], "ABSENT")
        self.assertEqual(codes["ef02_02_listener"], "PRESENT")
        self.assertEqual(codes["cdp_protocol"], "RESPONDING")
        self.assertEqual(codes["repo_git"], "TRACKED_CHANGES")
        self.assertEqual(codes["chrome_profile"], "DEDICATED_DIR_PRESENT")
        self.assertEqual(codes["chrome_config"], "KNOWN_CONFIG_EXACT_9333")
        self.assertEqual(codes["chrome_markers"], "LOCK_MARKERS_ABSENT")
        self.assertEqual(codes["d5_metadata"], "MANIFEST_PRESENT")
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(git.call_args_list[0].args, ("rev-parse", "HEAD"))
        self.assertEqual(git.call_args_list[1].args, ("status", "--porcelain=v1", "--untracked-files=no"))
        self.assertFalse(result["exact_chat_verified"])
        self.assertFalse(result["wake_sent"])

    def test_standing_read_probe_errors_stay_enum_unavailable(self):
        with patch.object(hostops.os, "name", "nt"), patch.object(
            hostops, "_private_d5_metadata_codes", side_effect=ValueError("private error")
        ), patch.object(hostops, "_cdp_9333_status", side_effect=hostops.Denied("private exception")
        ), patch.object(hostops, "_runner_runtime_inventory", side_effect=OSError("private path")), patch.object(
            hostops, "_git", side_effect=hostops.Denied("private output")
        ):
            result = hostops._standing_read_snapshot()
        codes = {row["category"]: row["code"] for row in result["diagnostics"]}
        self.assertEqual(codes["cdp_protocol"], "UNAVAILABLE")
        self.assertEqual(codes["repo_git"], "UNAVAILABLE")
        self.assertEqual(codes["hostops_01_task"], "UNAVAILABLE")
        self.assertNotIn("private", json.dumps(result))

    def test_standing_read_requires_windows_before_any_probe(self):
        with patch.object(hostops.os, "name", "posix"), patch.object(hostops, "_cdp_9333_status") as cdp:
            with self.assertRaisesRegex(hostops.Denied, "STANDING_READ_WINDOWS_ONLY"):
                hostops._standing_read_snapshot()
            cdp.assert_not_called()

    def test_standing_read_python_version_is_numeric(self):
        for version, expected in ((('3', '9', '9'), 'UNSUPPORTED'), (('3', '14', '0'), 'SUPPORTED')):
            with self.subTest(version=version), patch.object(hostops.os, "name", "nt"), patch.object(
                hostops.platform, "python_version_tuple", return_value=version
            ), patch.object(hostops, "_private_d5_metadata_codes",
                return_value={"chrome_profile": "UNVERIFIED",
                              "chrome_config": "UNAVAILABLE",
                              "chrome_markers": "UNVERIFIED",
                              "d5_metadata": "UNAVAILABLE"}), patch.object(
                hostops, "_cdp_9333_status", side_effect=hostops.Denied("unavailable")), patch.object(
                hostops, "_runner_runtime_inventory", side_effect=hostops.Denied("unavailable")
            ), patch.object(hostops, "_git", side_effect=hostops.Denied("unavailable")):
                rows = hostops._standing_read_snapshot()["diagnostics"]
            self.assertEqual(next(row["code"] for row in rows if row["category"] == "python_runtime"), expected)

    def test_inventory_read_auto_from_owner_chat_issue(self):
        request = hostops.parse_event(event("read", "inventory", {}), "read")
        self.assertEqual(request["operation"], "inventory")
        output = hostops.perform(request)
        self.assertEqual(output["status"], "OBSERVED")

    def test_runner_runtime_inventory_is_owner_only_exact_read(self):
        req = hostops.parse_event(event("read", "runner_runtime_inventory", {}), "read")
        self.assertEqual(req["operation"], "runner_runtime_inventory")
        for mode, params in (("read", {"command": "Get-Process"}),
                             ("read", {"task_name": "ALL"}),
                             ("write", {})):
            with self.subTest(mode=mode, params=params):
                with self.assertRaises(hostops.Denied):
                    hostops.parse_event(event(mode, "runner_runtime_inventory", params), mode)
        owner = event("read", "runner_runtime_inventory", {})
        owner["sender"]["login"] = "other-user"
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(owner, "read")

    def test_runner_runtime_inventory_sanitized_native_response(self):
        names = ["AI-COMMERCE-EF02-01", "AI-COMMERCE-EF02-02",
                 "AI-COMMERCE-HOSTOPS-01"]
        rows = [
            {"name": name, "task_state": "Running", "task_interactive": True,
             "hidden_launcher_configured": True,
             "hidden_launcher_process_count": 1,
             "listener_process_count": 1, "listener_session_ids": [1]}
            for name in names
        ]
        payload = {"all_listener_count": 4, "unmatched_listener_count": 1,
                   "runners": rows}
        req = hostops.parse_event(event("read", "runner_runtime_inventory", {}), "read")
        with patch.object(hostops.os, "name", "nt"), patch.object(
            hostops.subprocess, "run"
        ) as fake, patch.object(acquisition, "_powershell", return_value=TEST_PWSH):
            fake.return_value.returncode = 0
            fake.return_value.stdout = json.dumps(payload)
            result = hostops.perform(req)
            args, kwargs = fake.call_args
        self.assertEqual(result["status"], "OBSERVED")
        self.assertEqual(result["operation"], "runner_runtime_inventory")
        self.assertEqual(result["all_listener_count"], 4)
        self.assertEqual(result["unmatched_listener_count"], 1)
        self.assertEqual([x["name"] for x in result["runners"]], names)
        self.assertFalse(result["arbitrary_shell_enabled"])
        self.assertEqual(args[0][:4],
                         [TEST_PWSH, "-NoProfile", "-NonInteractive", "-Command"])
        self.assertNotIn("shell", kwargs)
        self.assertEqual(kwargs["encoding"], "utf-8")
        self.assertEqual(kwargs["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(kwargs["timeout"], 25)
        self.assertEqual(kwargs["check"], False)
        self.assertNotIn("COMMANDLINE", json.dumps(result).upper())
        self.assertNotIn("EXECUTABLEPATH", json.dumps(result).upper())

    def test_runner_runtime_inventory_rejects_native_unbounded_or_wrong_identity(self):
        names = ["AI-COMMERCE-EF02-01", "AI-COMMERCE-EF02-02",
                 "AI-COMMERCE-HOSTOPS-01"]
        records = [
            {"name": name, "task_state": "Running", "task_interactive": True,
             "hidden_launcher_configured": True,
             "hidden_launcher_process_count": 1,
             "listener_process_count": 1, "listener_session_ids": [1]}
            for name in names
        ]
        request = hostops.parse_event(event("read", "runner_runtime_inventory", {}), "read")
        samples = [
            {"all_listener_count": 3, "unmatched_listener_count": 0,
             "runners": records[:-1]},
            {"all_listener_count": 3, "unmatched_listener_count": 0,
             "runners": [{**records[0], "command_line": "secret"}, *records[1:]]},
            {"all_listener_count": 3, "unmatched_listener_count": 0,
             "runners": [{**records[0], "name": "OTHER-RUNNER"}, *records[1:]]},
            {"all_listener_count": 2, "unmatched_listener_count": 0,
             "runners": records},
        ]
        with patch.object(hostops.os, "name", "nt"), patch.object(
            hostops.subprocess, "run"
        ) as fake, patch.object(acquisition, "_powershell", return_value=TEST_PWSH):
            fake.return_value.returncode = 0
            for payload in samples:
                fake.return_value.stdout = json.dumps(payload)
                with self.assertRaises(hostops.Denied):
                    hostops.perform(request)
            fake.return_value.returncode = 1
            fake.return_value.stdout = ""
            with self.assertRaisesRegex(hostops.Denied, "RUNNER_RUNTIME_READ_FAILED"):
                hostops.perform(request)

    def test_cdp_9333_status_owner_only_bounded_read(self):
        request = hostops.parse_event(event("read", "cdp_9333_status", {}), "read")
        self.assertEqual(request["operation"], "cdp_9333_status")
        for params in ({"command": "Get-Process"},
                       {"port": 9222},
                       {"chat_url": "https://chatgpt.com/c/private"}):
            with self.subTest(params=params):
                with self.assertRaises(hostops.Denied):
                    hostops.parse_event(event("read", "cdp_9333_status", params), "read")
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(event("write", "cdp_9333_status", {}), "write")
        other = event("read", "cdp_9333_status", {})
        other["sender"]["login"] = "untrusted"
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(other, "read")

    def test_cdp_9333_status_absent_never_accesses_http(self):
        req = hostops.parse_event(event("read", "cdp_9333_status", {}), "read")
        record = {"listener_count": 0, "loopback_count": 0,
                  "unexpected_binding_count": 0,
                  "chrome_owned_loopback_count": 0,
                  "same_session_chrome_count": 0}
        with patch.object(hostops.os, "name", "nt"), patch.object(
            hostops.subprocess, "run"
        ) as native, patch.object(hostops, "build_opener") as opener, patch.object(
            acquisition, "_powershell", return_value=TEST_PWSH
        ):
            native.return_value.returncode = 0
            native.return_value.stdout = json.dumps(record)
            answer = hostops.perform(req)
            opener.assert_not_called()
            self.assertEqual(native.call_args.args[0][:4],
                             [TEST_PWSH, "-NoProfile", "-NonInteractive", "-Command"])
            self.assertEqual(native.call_args.kwargs["timeout"], 18)
            self.assertEqual(native.call_args.kwargs["creationflags"],
                             getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.assertNotIn("shell", native.call_args.kwargs)
        self.assertEqual(answer["status"], "OBSERVED")
        self.assertEqual(answer["cdp_port"], 9333)
        self.assertFalse(answer["infrastructure_ready"])
        self.assertFalse(answer["devtools_protocol_ok"])
        self.assertFalse(answer["wake_sent"])
        self.assertFalse(answer["exact_chat_verified"])

    def test_cdp_9333_status_exact_local_chrome_and_devtools(self):
        req = hostops.parse_event(event("read", "cdp_9333_status", {}), "read")
        record = {"listener_count": 1, "loopback_count": 1,
                  "unexpected_binding_count": 0,
                  "chrome_owned_loopback_count": 1,
                  "same_session_chrome_count": 1}
        with patch.object(hostops.os, "name", "nt"), patch.object(
            hostops.subprocess, "run"
        ) as native, patch.object(hostops, "build_opener") as opener, patch.object(
            acquisition, "_powershell", return_value=TEST_PWSH
        ):
            native.return_value.returncode = 0
            native.return_value.stdout = json.dumps(record)
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps({
                "Browser": "Chrome/153.0.0.0", "Protocol-Version": "1.3",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/PRIVATE",
            }).encode()
            answer = hostops.perform(req)
            self.assertEqual(opener.return_value.open.call_args.kwargs["timeout"], 2)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, "http://127.0.0.1:9333/json/version")
        self.assertTrue(answer["infrastructure_ready"])
        self.assertTrue(answer["devtools_protocol_ok"])
        self.assertFalse(answer["wake_sent"])
        self.assertFalse(answer["exact_chat_verified"])
        self.assertNotIn("PRIVATE", json.dumps(answer))
        self.assertNotIn("webSocketDebuggerUrl", json.dumps(answer))

    def test_cdp_9333_status_rejects_bad_native_evidence(self):
        req = hostops.parse_event(event("read", "cdp_9333_status", {}), "read")
        base = {"listener_count": 1, "loopback_count": 1,
                "unexpected_binding_count": 0,
                "chrome_owned_loopback_count": 1,
                "same_session_chrome_count": 1}
        invalid = [
            {**base, "chrome_owned_loopback_count": 2},
            {**base, "same_session_chrome_count": 2},
            {**base, "unexpected_binding_count": 1},
            {**base, "listener_count": True},
            {**base, "CommandLine": "secret"},
        ]
        with patch.object(hostops.os, "name", "nt"), patch.object(
            hostops.subprocess, "run"
        ) as native, patch.object(hostops, "build_opener") as opener, patch.object(
            acquisition, "_powershell", return_value=TEST_PWSH
        ):
            native.return_value.returncode = 0
            for obj in invalid:
                native.return_value.stdout = json.dumps(obj)
                with self.assertRaises(hostops.Denied):
                    hostops.perform(req)
            opener.assert_not_called()
            native.return_value.returncode = 1
            with self.assertRaisesRegex(hostops.Denied, "CDP_NATIVE_READ_FAILED"):
                hostops.perform(req)

    def test_fixed_native_reads_deny_when_powershell_is_unavailable(self):
        cases = (
            ("runner_runtime_inventory", "RUNNER_RUNTIME_READ_UNAVAILABLE"),
            ("cdp_9333_status", "CDP_NATIVE_READ_UNAVAILABLE"),
        )
        with patch.object(hostops.os, "name", "nt"), patch.object(
            acquisition, "_powershell", side_effect=acquisition.AcquisitionBlocked("PRIVATE_BINARY")
        ), patch.object(subprocess, "run") as native, patch.object(hostops, "build_opener") as opener:
            for operation, code in cases:
                with self.subTest(operation=operation), self.assertRaisesRegex(hostops.Denied, f"^{code}$"):
                    hostops.perform(hostops.parse_event(event("read", operation, {}), "read"))
            native.assert_not_called()
            opener.assert_not_called()

    def test_no_read_approval_comment_required(self):
        value = event("read", "inventory", {})
        self.assertNotIn("comment", value)
        self.assertEqual(hostops.parse_event(value, "read")["issue_number"], 17)

    def test_non_owner_and_public_fail_closed(self):
        value = event("read", "inventory", {})
        value["sender"]["login"] = "attacker"
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(value, "read")
        value = event("read", "inventory", {})
        value["repository"]["private"] = True
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(value, "read")

    def test_arbitrary_commands_and_write_on_read_are_denied(self):
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(event("read", "powershell", {"command": "dir"}), "read")
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(event("read", "read_text", {
                "root_id": "workspace", "relative_path": ".env"
            }), "read")
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(event("read", "create_text", {
                "root_id": "scratch", "relative_path": "hostops-personal-x.txt", "content_utf8": "x"
            }), "read")

    def test_write_requires_exact_owner_comment(self):
        params = {"root_id": "scratch", "relative_path": "hostops-personal-proof.txt", "content_utf8": "OK"}
        value = event("write", "create_text", params)
        self.assertEqual(hostops.parse_event(value, "write")["operation"], "create_text")
        for text in ("OK", "APPROVE WRITE #18", "APPROVE WRITE #17\n", "APPROVE WRITE #17 extra"):
            with self.subTest(text=text):
                with self.assertRaises(hostops.Denied):
                    hostops.parse_event(event("write", "create_text", params, comment=text), "write")
        value["comment"]["user"]["login"] = "attacker"
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(value, "write")

    def test_no_overwrite_delete_or_unsafe_path(self):
        for filename in ("../secret.txt", "/tmp/test.txt", "AUX.txt", "a\\b.txt",
                         "sub/file.txt", "hostops-personal-proof.py", "hostops-personal-test.txt:ads"):
            with self.subTest(filename=filename):
                with self.assertRaises(hostops.Denied):
                    hostops.parse_event(event("write", "create_text", {
                        "root_id": "scratch", "relative_path": filename, "content_utf8": "ok"
                    }), "write")
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(event("write", "delete", {"root_id": "scratch"}), "write")

    def test_duplicate_json_keys_and_oversized_data_denied(self):
        value = event("read", "inventory", {})
        value["issue"]["body"] = (
            '{"schema":"' + hostops.SCHEMA + '","operation":"inventory",'
            '"operation":"create_text","parameters":{}}'
        )
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(value, "read")
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(event("write", "create_text", {
                "root_id": "scratch", "relative_path": "hostops-personal-large.md",
                "content_utf8": "A" * (hostops.MAX_WRITE + 1),
            }), "write")

    def test_real_create_new_and_second_attempt_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = hostops.ROOTS["scratch"]
            hostops.ROOTS["scratch"] = Path(tmp)
            try:
                params = {"root_id": "scratch", "relative_path": "hostops-personal-probe.txt",
                          "content_utf8": "public safe proof"}
                request = hostops.parse_event(event("write", "create_text", params), "write")
                result = hostops.perform(request)
                self.assertEqual(result["status"], "OBSERVED")
                self.assertEqual((Path(tmp) / "hostops-personal-probe.txt").read_text(), "public safe proof")
                with self.assertRaisesRegex(hostops.Denied, "TARGET_ALREADY_EXISTS_NO_RETRY"):
                    hostops.perform(request)
            finally:
                hostops.ROOTS["scratch"] = old

    def test_bounded_workspace_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = hostops.ROOTS["workspace"]
            hostops.ROOTS["workspace"] = Path(tmp)
            try:
                (Path(tmp) / "docs").mkdir()
                (Path(tmp) / "docs" / "hello.md").write_text("hello world", encoding="utf-8")
                request = hostops.parse_event(event("read", "read_text", {
                    "root_id": "workspace", "relative_path": "docs/hello.md"
                }), "read")
                with patch.object(hostops.subprocess, "run") as git:
                    git.return_value.returncode = 0
                    result = hostops.perform(request)
                self.assertEqual(result["content_utf8"], "hello world")
                self.assertEqual(result["bytes"], 11)
            finally:
                hostops.ROOTS["workspace"] = old


    def test_extended_public_source_restrictions(self):
        for rel in (
            "src/ai_commerce/hostops_v3/personal.py",
            "tests/test_hostops_personal.py",
            ".github/workflows/issue-ingress.yml",
            "work_items/mt01-components/hostops-personal.json",
        ):
            with self.subTest(rel=rel):
                req = hostops.parse_event(event("read", "read_text", {
                    "root_id": "workspace", "relative_path": rel
                }), "read")
                self.assertEqual(req["operation"], "read_text")
        for rel in (".env", "secrets/data.json", ".github/private.env",
                    "src/ai_commerce/hidden.ps1", "../secrets.txt"):
            with self.subTest(rel=rel):
                with self.assertRaises(hostops.Denied):
                    hostops.parse_event(event("read", "read_text", {
                        "root_id": "workspace", "relative_path": rel
                    }), "read")

    def test_git_snapshot_does_not_return_untracked_paths(self):
        req = hostops.parse_event(event("read", "git_snapshot", {}), "read")
        with patch.object(hostops, "_git", side_effect=[
            "a" * 40 + "\n", "main\n", " M src/example.py\n"
        ]) as git:
            actual = hostops.perform(req)
        self.assertEqual(actual["git_head_sha"], "a" * 40)
        self.assertEqual(actual["tracked_changes"], 1)
        self.assertNotIn("src/example.py", json.dumps(actual))
        self.assertEqual(git.call_count, 3)
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(event("read", "git_snapshot", {"shell": "dir"}), "read")

    def test_tracked_paths_restricted_and_capped(self):
        req = hostops.parse_event(event("read", "tracked_paths", {
            "prefix": "src/ai_commerce/hostops_v3/"
        }), "read")
        with patch.object(hostops, "_git", return_value="\n".join(
                "src/ai_commerce/hostops_v3/f%03d.py" % i for i in range(65))):
            result = hostops.perform(req)
        self.assertEqual(result["total_tracked_in_scope"], 65)
        self.assertEqual(len(result["paths"]), 50)
        self.assertTrue(result["truncated"])
        for prefix in (".git/", "C:/", "secrets/", "src/ai_commerce/../", ".github/", "tests"):
            with self.subTest(prefix=prefix):
                with self.assertRaises(hostops.Denied):
                    hostops.parse_event(event("read", "tracked_paths", {
                        "prefix": prefix
                    }), "read")

    def test_digest_after_independent_read_and_workspace_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_scratch = hostops.ROOTS["scratch"]
            old_notes = hostops.ROOTS["workspace_notes"]
            hostops.ROOTS["scratch"] = Path(tmp)
            hostops.ROOTS["workspace_notes"] = Path(tmp)
            try:
                params = {"root_id": "workspace_notes", "relative_path": "hostops-personal-note.md",
                          "content_utf8": "approved notes"}
                write = hostops.parse_event(event("write", "create_text", params), "write")
                observed = hostops.perform(write)
                read = hostops.parse_event(event("read", "file_digest", {
                    "root_id": "workspace_notes", "relative_path": "hostops-personal-note.md"
                }), "read")
                receipt = hostops.perform(read)
                self.assertEqual(receipt["sha256"], observed["sha256"])
                self.assertEqual(receipt["bytes"], len("approved notes"))
                self.assertNotIn("content_utf8", receipt)
                self.assertFalse(observed["overwritten"])
                with self.assertRaisesRegex(hostops.Denied, "TARGET_ALREADY_EXISTS_NO_RETRY"):
                    hostops.perform(write)
            finally:
                hostops.ROOTS["scratch"] = old_scratch
                hostops.ROOTS["workspace_notes"] = old_notes
        for root in ("workspace", "private", "C:/"):
            with self.subTest(root=root):
                with self.assertRaises(hostops.Denied):
                    hostops.parse_event(event("read", "file_digest", {
                        "root_id": root, "relative_path": "hostops-personal-note.md"
                    }), "read")

    def test_public_dirty_worktree_file_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_root = hostops.ROOTS["workspace"]
            hostops.ROOTS["workspace"] = Path(tmp)
            try:
                (Path(tmp) / "docs").mkdir()
                (Path(tmp) / "docs" / "readme.md").write_text(
                    "maybe secret uncommitted edits", encoding="utf-8")
                req = hostops.parse_event(event("read", "read_text", {
                    "root_id": "workspace", "relative_path": "docs/readme.md"
                }), "read")
                with patch.object(hostops, "_git", side_effect=[
                    "", hostops.Denied("GIT_READ_FAILED")
                ]):
                    with self.assertRaises(hostops.Denied):
                        hostops.perform(req)
            finally:
                hostops.ROOTS["workspace"] = old_root


    def test_git_sync_requires_owner_approval_and_exact_pinned_commits(self):
        params = {"expected_local_sha": "a" * 40, "target_sha": "b" * 40}
        req = hostops.parse_event(event("write", "git_sync_main", params), "write")
        self.assertEqual(req["parameters"], params)
        for message in ("APPROVE WRITE #16", "APPROVE WRITE #17 ", "yes", ""):
            with self.subTest(message=message):
                with self.assertRaisesRegex(hostops.Denied, "EXACT_WRITE_APPROVAL_REQUIRED"):
                    hostops.parse_event(event("write", "git_sync_main", params,
                                            comment=message), "write")
        with self.assertRaisesRegex(hostops.Denied, "READ_OPERATION_DENIED"):
            hostops.parse_event(event("read", "git_sync_main", params), "read")
        for bad in (
            {"expected_local_sha": "a" * 39, "target_sha": "b" * 40},
            {"expected_local_sha": "a" * 40, "target_sha": "b" * 41},
            {"expected_local_sha": "a" * 40, "target_sha": "B" * 40},
            {"expected_local_sha": "a" * 40, "target_sha": "b" * 40, "cmd": "reset --hard"},
            {},
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(hostops.Denied, "GIT_SYNC_PIN_REQUIRED"):
                    hostops.parse_event(event("write", "git_sync_main", bad), "write")
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(event("write", "git_reset", params), "write")

    def test_git_sync_never_fetches_on_wrong_branch_origin_or_local_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_root = hostops.ROOTS["workspace"]
            hostops.ROOTS["workspace"] = root
            params = {"expected_local_sha": "a" * 40, "target_sha": "b" * 40}
            req = hostops.parse_event(event("write", "git_sync_main", params), "write")
            try:
                with patch.object(hostops, "_git", side_effect=[
                    str(root), "feature\n"
                ]), patch.object(hostops, "_git_write") as write:
                    with self.assertRaisesRegex(hostops.Denied, "GIT_SYNC_NOT_MAIN"):
                        hostops.perform(req)
                    write.assert_not_called()
                with patch.object(hostops, "_git", side_effect=[
                    str(root), "main\n", "https://untrusted.invalid/repo"
                ]), patch.object(hostops, "_git_write") as write:
                    with self.assertRaisesRegex(hostops.Denied, "GIT_SYNC_ORIGIN_DENIED"):
                        hostops.perform(req)
                    write.assert_not_called()
                with patch.object(hostops, "_git", side_effect=[
                    str(root), "main\n",
                    "https://github.com/trung-via/ai-commerce.git",
                    "c" * 40
                ]), patch.object(hostops, "_git_write") as write:
                    with self.assertRaisesRegex(hostops.Denied, "GIT_SYNC_LOCAL_SHA_DRIFT"):
                        hostops.perform(req)
                    write.assert_not_called()
            finally:
                hostops.ROOTS["workspace"] = old_root

    @staticmethod
    def _run_git(*args):
        import subprocess
        cp = subprocess.run(["git", *map(str, args)], capture_output=True,
                            text=True, check=True, timeout=20)
        return cp.stdout.strip()

    def _new_local_git_fixture(self, root):
        bare = root / "origin.git"
        producer = root / "producer"
        local = root / "workspace"
        self._run_git("init", "--bare", "-b", "main", bare)
        self._run_git("clone", bare, producer)
        self._run_git("-C", producer, "config", "user.name", "HostOps test")
        self._run_git("-C", producer, "config", "user.email", "hostops-test@example.invalid")
        (producer / "README.md").write_text("v1\n", encoding="utf-8")
        (producer / ".gitignore").write_text("*.ignored\n__pycache__/\n", encoding="utf-8")
        self._run_git("-C", producer, "add", "README.md", ".gitignore")
        self._run_git("-C", producer, "commit", "-m", "v1")
        self._run_git("-C", producer, "push", "origin", "main")
        self._run_git("clone", bare, local)
        local_before = self._run_git("-C", local, "rev-parse", "HEAD")
        (producer / "README.md").write_text("v2\n", encoding="utf-8")
        (producer / "notes").mkdir()
        (producer / "notes" / "from-main.txt").write_text("incoming\n", encoding="utf-8")
        self._run_git("-C", producer, "add", "notes/from-main.txt")
        self._run_git("-C", producer, "commit", "-am", "v2")
        self._run_git("-C", producer, "push", "origin", "main")
        target = self._run_git("-C", producer, "rev-parse", "HEAD")
        return bare, producer, local, local_before, target

    def test_git_sync_real_offline_fast_forward_and_no_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            bare, _, local, before, target = self._new_local_git_fixture(Path(tmp))
            operator_files = {
                "notes/local.bin": b"\x00\x80\xff\n",
                "notes/local.ignored": b"ignored operator data\r\n",
                "src/pkg/__pycache__/module.pyc": b"\x00cached bytecode",
            }
            for name, data in operator_files.items():
                path = local / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            params = {"expected_local_sha": before, "target_sha": target}
            req = hostops.parse_event(event("write", "git_sync_main", params), "write")
            old_root = hostops.ROOTS["workspace"]
            hostops.ROOTS["workspace"] = local
            try:
                with patch.object(hostops, "TRUSTED_ORIGIN_URLS",
                                  frozenset([str(bare)])), patch.object(
                    hostops, "_git_write", wraps=hostops._git_write
                ) as write:
                    result = hostops.perform(req)
                    self.assertEqual(result["git_before_sha"], before)
                    self.assertEqual(result["git_after_sha"], target)
                    self.assertEqual(result["sync_result"], "FAST_FORWARDED")
                    self.assertTrue(result["fast_forward_only"])
                    self.assertEqual(
                        self._run_git("-C", local, "rev-parse", "HEAD"), target)
                    self.assertEqual((local / "README.md").read_text(), "v2\n")
                    self.assertEqual((local / "notes/from-main.txt").read_text(), "incoming\n")
                    for name, data in operator_files.items():
                        self.assertEqual((local / name).read_bytes(), data)
                    write.assert_called_with("merge", "--ff-only", "--no-edit", "--no-autostash",
                                             "--no-overwrite-ignore", target)
                    with self.assertRaisesRegex(hostops.Denied, "GIT_SYNC_LOCAL_SHA_DRIFT"):
                        hostops.perform(req)
            finally:
                hostops.ROOTS["workspace"] = old_root

    def test_git_sync_holds_tracked_edits_and_runtime_source_before_fetch(self):
        for name, staged in (("README.md", False), ("README.md", True),
                             ("src/local.py", False), ("src/local.ignored", False)):
            with self.subTest(name=name, staged=staged), tempfile.TemporaryDirectory() as tmp:
                bare, _, local, before, target = self._new_local_git_fixture(Path(tmp))
                path = local / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"local modification\n")
                if staged:
                    self._run_git("-C", local, "add", name)
                status = self._run_git("-C", local, "status", "--porcelain", "--ignored")
                req = hostops.parse_event(event("write", "git_sync_main", {
                    "expected_local_sha": before, "target_sha": target,
                }), "write")
                with patch.dict(hostops.ROOTS, workspace=local), patch.object(
                    hostops, "TRUSTED_ORIGIN_URLS", frozenset([str(bare)])
                ), patch.object(hostops, "_git_write") as write:
                    with self.assertRaisesRegex(hostops.Denied, "GIT_SYNC_DIRTY_WORKTREE"):
                        hostops.perform(req)
                    write.assert_not_called()
                self.assertEqual(self._run_git("-C", local, "rev-parse", "HEAD"), before)
                self.assertEqual(self._run_git("-C", local, "status", "--porcelain", "--ignored"), status)
                self.assertEqual(path.read_bytes(), b"local modification\n")

    def test_git_sync_holds_incoming_conflicts_and_preserves_operator_bytes(self):
        cases = [
            ("local.bin", "local.bin"),
            ("local.ignored", "local.ignored"),
            ("local.bin", "local.bin/incoming.txt"),
            ("local.ignored/keep.bin", "local.ignored"),
        ]
        if os.name == "nt":
            cases += [("Local.bin", "local.bin"), ("Local.ignored/keep.bin", "local.ignored")]
        for existing, incoming in cases:
            with self.subTest(existing=existing, incoming=incoming), tempfile.TemporaryDirectory() as tmp:
                bare, producer, local, before, _ = self._new_local_git_fixture(Path(tmp))
                protected = local / existing
                protected.parent.mkdir(parents=True, exist_ok=True)
                protected.write_bytes(b"\x00\x80operator data\xff")
                added = producer / incoming
                added.parent.mkdir(parents=True, exist_ok=True)
                added.write_bytes(b"incoming data\n")
                self._run_git("-C", producer, "add", "-f", incoming)
                self._run_git("-C", producer, "commit", "-m", "incoming conflict")
                self._run_git("-C", producer, "push", "origin", "main")
                target = self._run_git("-C", producer, "rev-parse", "HEAD")
                req = hostops.parse_event(event("write", "git_sync_main", {
                    "expected_local_sha": before, "target_sha": target,
                }), "write")
                with patch.dict(hostops.ROOTS, workspace=local), patch.object(
                    hostops, "TRUSTED_ORIGIN_URLS", frozenset([str(bare)])
                ):
                    with self.assertRaisesRegex(hostops.Denied, "^GIT_SYNC_FAILED_CHECK_HEAD_NO_RETRY$"):
                        hostops.perform(req)
                self.assertEqual(self._run_git("-C", local, "rev-parse", "HEAD"), before)
                self.assertEqual((local / "README.md").read_text(), "v1\n")
                self.assertEqual(protected.read_bytes(), b"\x00\x80operator data\xff")

    def test_git_sync_target_drift_does_not_change_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            bare, _, local, before, target = self._new_local_git_fixture(Path(tmp))
            req = hostops.parse_event(event("write", "git_sync_main", {
                "expected_local_sha": before, "target_sha": "a" * 40
            }), "write")
            old = hostops.ROOTS["workspace"]
            hostops.ROOTS["workspace"] = local
            try:
                with patch.object(hostops, "TRUSTED_ORIGIN_URLS",
                                  frozenset([str(bare)])):
                    with self.assertRaisesRegex(hostops.Denied, "GIT_SYNC_TARGET_MOVED"):
                        hostops.perform(req)
                self.assertEqual(self._run_git("-C", local, "rev-parse", "HEAD"), before)
            finally:
                hostops.ROOTS["workspace"] = old

    def test_git_sync_real_divergence_is_denied_without_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            bare, _, local, _, target = self._new_local_git_fixture(Path(tmp))
            self._run_git("-C", local, "config", "user.name", "HostOps test")
            self._run_git("-C", local, "config", "user.email",
                          "hostops-test@example.invalid")
            (local / "local-note.txt").write_text("local commit\n", encoding="utf-8")
            self._run_git("-C", local, "add", "local-note.txt")
            self._run_git("-C", local, "commit", "-m", "local diverged")
            before = self._run_git("-C", local, "rev-parse", "HEAD")
            req = hostops.parse_event(event("write", "git_sync_main", {
                "expected_local_sha": before, "target_sha": target
            }), "write")
            old = hostops.ROOTS["workspace"]
            hostops.ROOTS["workspace"] = local
            try:
                with patch.object(hostops, "TRUSTED_ORIGIN_URLS",
                                  frozenset([str(bare)])):
                    with self.assertRaisesRegex(hostops.Denied, "GIT_SYNC_NON_FAST_FORWARD"):
                        hostops.perform(req)
                self.assertEqual(self._run_git("-C", local, "rev-parse", "HEAD"), before)
                self.assertEqual((local / "local-note.txt").read_text(), "local commit\n")
            finally:
                hostops.ROOTS["workspace"] = old




    def test_d5_carrier_is_only_signed_closed_ingress_and_off_by_default(self):
        """D5 workflow source has no unsigned, generic shell or automatic Wake route."""
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        assert workflow.count("  hostops-d5-carrier:") == 1
        d5 = workflow.split("  hostops-d5-carrier:", 1)[1]
        assert "vars.HOSTOPS_D5_PROTECTED_ENABLE == 'REVIEWED'" in d5
        assert "github.actor == github.repository_owner" in d5
        assert "github.event_name == 'issue_comment'" in d5
        assert "startsWith(github.event.issue.title, '[HOSTOPS D5] ')" in d5
        assert "runs-on: [self-hosted, Windows, ai-commerce-hostops]" in d5
        assert "persist-credentials: false" in d5
        assert "python -B -m ai_commerce.hostops_v3.d5_control --prepare-event" in d5
        assert "python -B -m ai_commerce.hostops_v3.d5_control --request" in d5
        assert "AI_COMMERCE_D5_RESULT_V1" in d5
        assert "wake_sent" in d5 and "signed.issue_number !== context.issue.number" in d5
        assert "START_OR_REUSE_D5_CHROME" in d5  # enum only, not a shell command
        assert "--serve" not in d5  # never start the private operator under Actions
        assert "script: |" in d5
        assert "Invoke-Expression" not in d5 and "iex " not in d5
        assert "permissions:\n      contents: read\n      issues: write" in d5

    def test_personal_d5_bootstrap_is_single_fixed_owner_only_chrome_operation(self):
        """Personal fallback remains Chrome-only, with no signed-bridge bypass for other operations."""
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        assert workflow.count("  hostops-d5-personal-bootstrap:") == 1
        boot = workflow.split("  hostops-d5-personal-bootstrap:", 1)[1]
        assert "github.repository == 'trung-via/ai-commerce'" in boot
        assert "github.actor == github.repository_owner" in boot
        assert "github.event_name == 'issues' && github.event.action == 'opened'" in boot
        assert "github.event.issue.user.login == github.repository_owner" in boot
        assert "startsWith(github.event.issue.title, '[HOSTOPS D5 BOOT] ')" in boot
        assert '{"schema":"ai-commerce.d5.personal.v1","operation":"START_CDP_9333","parameters":{}}' in boot
        assert '{"schema":"ai-commerce.d5.personal.v1","operation":"PROBE_CDP_9333","parameters":{}}' in boot
        assert "ai_commerce.remote.chrome_acquisition probe --config" in boot
        assert "if ($probeOnly)" in boot
        assert "CDP_9333_NOT_RUNNING" in boot
        assert "parsed.launched === false" in boot
        assert "runs-on: [self-hosted, Windows, ai-commerce-hostops]" in boot
        assert "persist-credentials: false" in boot
        assert "github.rest.issues.createComment" in boot
        assert "AI_COMMERCE_D5_PERSONAL_BOOT_RESULT_V1" in boot
        assert "source_sha:context.sha" in boot
        assert "cdp_verified=$verified" in boot
        assert "wake_sent=$false" in boot and "wake_sent !== false" in boot
        assert "CHROME_ACQUISITION_BLOCKED" in boot
        assert "ai_commerce.remote.chrome_acquisition launch --config" in boot
        assert "--checkout $root --opt-in" in boot
        assert "$root = $env:GITHUB_WORKSPACE" in boot
        assert "CONFIG_AMBIGUOUS_OR_ABSENT" in boot
        assert "SOURCE_DRIFT" in boot and "NO_INTERACTIVE_SESSION" in boot
        assert "Get-NetTCPConnection" not in boot  # delegated to source-owned native guard
        assert "Invoke-Expression" not in boot and "Start-Process" not in boot
        assert "Remove-Item" not in boot and "Stop-Process" not in boot
        assert "wake-readiness" not in boot and "SEND_WAKE" not in boot
        assert "Register-ScheduledTask" not in boot
        assert "contents: read" in boot and "issues: write" in boot
        assert "python -m pip install" not in boot and "curl " not in boot



    def test_d5_port_compare_is_bounded_loopback_only(self):
        """Bind-check 9333 versus 9444 without relaunch or removing any Chrome profile."""
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        assert workflow.count("  hostops-d5-compare-loopback:") == 1
        job = workflow.split("  hostops-d5-compare-loopback:", 1)[1].split(
            "  hostops-d5-isolated-9444-trial:", 1)[0]
        assert "github.actor == github.repository_owner" in job
        assert "github.event.issue.user.login == github.repository_owner" in job
        assert "github.event_name == 'issues' && github.event.action == 'opened'" in job
        assert "startsWith(github.event.issue.title, '[HOSTOPS D5 PORT TEST] ')" in job
        assert '{"schema":"ai-commerce.d5.port-test.v1","operation":"BIND_LOOPBACK_9333_9444","parameters":{}}' in job
        assert "runs-on: [self-hosted, Windows, ai-commerce-hostops]" in job
        assert "persist-credentials: false" in job
        assert "Test-ExactLoopbackBind 9333" in job
        assert "Test-ExactLoopbackBind 9444" in job
        assert "127.0.0.1" in job
        assert "ExclusiveAddressUse = $true" in job
        assert "$listener.Start(1)" in job
        assert "$listener.Stop()" in job
        assert "PORT_IN_USE" in job and "ACCESS_DENIED" in job
        assert "AI_COMMERCE_D5_PORT_COMPARE_V1" in job
        assert "value.source_sha !== context.sha" in job
        assert "chrome_touched:false,wake_sent:false" in job
        assert "Get-NetTCPConnection" not in job
        assert "Start-Process" not in job and "Stop-Process" not in job
        assert "Remove-Item" not in job and "Register-ScheduledTask" not in job
        assert "chrome_acquisition launch" not in job and "Invoke-Expression" not in job
        assert "SEND_WAKE" not in job



    def test_d5_isolated_9444_uses_new_profile_fixed_input_and_never_touches_old_chrome(self):
        """An independent empty 9444 user-data-dir must not reuse D5's occupied 9333 profile."""
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        assert workflow.count("  hostops-d5-isolated-9444-trial:") == 1
        job = workflow.split("  hostops-d5-isolated-9444-trial:", 1)[1].split(
            "  hostops-d5-9444-cdp-protocol:", 1)[0]
        assert "github.actor == github.repository_owner" in job
        assert "github.event.issue.user.login == github.repository_owner" in job
        assert "github.event_name == 'issues' && github.event.action == 'opened'" in job
        assert '{"schema":"ai-commerce.d5.isolated9444.v1","operation":"START_FRESH_9444","parameters":{}}' in job
        assert '{"schema":"ai-commerce.d5.isolated9444.v1","operation":"PROBE_FRESH_9444","parameters":{}}' in job
        assert "D5-Isolated-9444-Trial" in job
        assert "Join-Path $trial 'UserData'" in job
        assert "Join-Path $data 'Default'" in job
        assert "Join-Path $trial 'config.json'" in job
        assert "Test-Path -LiteralPath $trial" in job
        assert "TRIAL_ALREADY_EXISTS_HOLD" in job
        assert "ExclusiveAddressUse = $true" in job
        assert "127.0.0.1" in job and "9444" in job
        assert "Set-Acl -LiteralPath $profile -AclObject $dirAcl" in job
        assert "Set-Acl -LiteralPath $cfg -AclObject $configAcl" in job
        assert "[IO.FileMode]::CreateNew" in job
        assert "ai_commerce.remote.chrome_acquisition launch --config $cfg" in job
        assert "ai_commerce.remote.chrome_acquisition probe --config $cfg" in job
        assert "AI_COMMERCE_D5_ISOLATED_9444_V1" in job
        assert "r.source_sha !== context.sha" in job
        assert "r.wake_sent !== false" in job
        assert "lock_marker_present" in job and "profile_separate" in job
        assert "persist-credentials: false" in job
        assert "Stop-Process" not in job and "Remove-Item" not in job
        assert "Register-ScheduledTask" not in job and "Invoke-Expression" not in job
        assert "Copy-Item" not in job and "SEND_WAKE" not in job
        assert "User Data\\Default" not in job



    def test_d5_9444_http_only_checks_devtools_version_without_process_or_profile_access(self):
        """Bypass failing Windows CIM to prove local CDP protocol directly, read-only."""
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        assert workflow.count("  hostops-d5-9444-cdp-protocol:") == 1
        import re
        # Scope negative checks to this job, not unrelated later HostOps jobs.
        job = workflow.split("  hostops-d5-9444-cdp-protocol:", 1)[1]
        job = re.split(r"(?m)^  [a-z][a-z0-9-]*:\s*$", job, maxsplit=1)[0]
        assert "github.actor == github.repository_owner" in job
        assert "github.event.issue.user.login == github.repository_owner" in job
        assert "github.event_name == 'issues' && github.event.action == 'opened'" in job
        assert "PROBE_LOCAL_CDP_9444" in job
        assert "runs-on: [self-hosted, Windows, ai-commerce-hostops]" in job
        assert "persist-credentials: false" in job
        assert 'endpoint="http://127.0.0.1:9444", port=9444' in job
        assert "_probe_cdp(SimpleNamespace" in job
        assert "$script = @(" in job
        assert "$script = @'" not in job
        # Critical YAML regression: no unindented Python heredoc may escape the
        # PowerShell run: | block and disable the whole protected issue router.
        for line in workflow.splitlines():
            assert not line.startswith((
                "from types import", "from ai_commerce.", "except AcquisitionBlocked:",
                "try:", "'@",
            )), line
        assert "CDP_PROTOCOL_VERIFIED" in job
        assert "CDP_PROTOCOL_UNAVAILABLE" in job
        assert "AI_COMMERCE_D5_9444_HTTP_PROTOCOL_V1" in job
        assert "r.source_sha !== context.sha" in job
        assert "r.chrome_touched !== false || r.wake_sent !== false" in job
        assert "Get-NetTCPConnection" not in job
        assert "Get-CimInstance" not in job
        assert "Start-Process" not in job and "Stop-Process" not in job
        assert "Remove-Item" not in job and "Register-ScheduledTask" not in job
        assert "chrome_acquisition launch" not in job and "Invoke-Expression" not in job
        assert "SEND_WAKE" not in job and "Copy-Item" not in job



    def test_d5_9444_playwright_only_attaches_without_browser_or_chat_mutation(self):
        """Two connection-only Playwright clients preserve browser, profile, and user session."""
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        assert workflow.count("  hostops-d5-playwright-9444-read:") == 1
        job = workflow.split("  hostops-d5-playwright-9444-read:", 1)[1]
        assert "github.actor == github.repository_owner" in job
        assert "github.event.issue.user.login == github.repository_owner" in job
        assert "github.event_name == 'issues' && github.event.action == 'opened'" in job
        assert "ATTACH_READONLY_TWICE" in job
        assert '"schema":"ai-commerce.d5.playwright9444.v1"' in job
        assert "runs-on: [self-hosted, Windows, ai-commerce-hostops]" in job
        assert "persist-credentials: false" in job
        assert 'endpoint="http://127.0.0.1:9444", port=9444' in job
        assert "verify_playwright_attach(e)" in job
        assert "for i in range(2):" in job
        assert "PLAYWRIGHT_TWICE_VERIFIED" in job
        assert "PLAYWRIGHT_MODULE_UNAVAILABLE" in job
        assert "CDP_AFTER_ATTACH_UNAVAILABLE" in job
        assert "AI_COMMERCE_D5_PLAYWRIGHT_9444_READ_V1" in job
        assert "r.source_sha !== context.sha" in job
        assert "r.chat_verified !== false || r.browser_mutated !== false" in job
        assert "r.wake_sent !== false" in job
        assert "NO_INTERACTIVE_SESSION" in job and "ELEVATED" in job
        assert "$head -cne $env:GITHUB_SHA" in job
        assert "$script = @(" in job
        assert "browser.contexts" not in job.split("$script = @(", 1)[1].split(") -join", 1)[0]
        assert ".pages" not in job and ".cookies(" not in job
        assert "Get-CimInstance" not in job
        assert "Start-Process" not in job and "Stop-Process" not in job
        assert "Remove-Item" not in job and "Register-ScheduledTask" not in job
        assert "Invoke-Expression" not in job and "SEND_WAKE" not in job
        for line in workflow.splitlines():
            assert not line.startswith((
                "from ai_commerce.", "from types import", "except ImportError:",
                "try:", "for i in range(2):",
            )), line



class ExecutorHealthLocalTests(unittest.TestCase):
    """All CLI and trust results below are stubs, never live provider proof."""

    NOW = datetime(2026, 11, 7, 8, 0, tzinfo=timezone.utc)

    def setUp(self):
        self.codex = str(Path(tempfile.gettempdir()) / "codex.exe")
        self.agy = str(Path(tempfile.gettempdir()) / "agy.exe")
        self.defaults = {"state": "VALIDATED", "preferred": {
            "executor": "codex", "model": "gpt-6.1-sol", "effort": "xhigh"},
            "fallback": {"executor": "antigravity", "model": "gemini-3.8-flash", "effort": "high"},
            "recovery_probe_cooldown_seconds": 3600}
        for name, options in (
            ("platform", None), ("_executor_defaults", {"return_value": self.defaults}),
            ("_health_executable", {"side_effect": lambda executor: (
                "PRESENT", self.codex if executor == "codex" else self.agy)}),
        ):
            if name == "platform":
                patcher = patch.object(hostops.platform, "system", return_value="Windows")
            else:
                patcher = patch.object(hostops, name, **options)
            mock = patcher.start()
            self.addCleanup(patcher.stop)
            setattr(self, name + "_mock", mock)
        native_patcher = patch.object(hostops.subprocess, "run", side_effect=self.native_result)
        self.native = native_patcher.start()
        self.addCleanup(native_patcher.stop)

    def native_result(self, argv, **kwargs):
        if argv == [self.codex, "--version"]:
            return SimpleNamespace(returncode=0, stdout=b"codex-cli 0.1.2\n", stderr=b"")
        if argv == [self.codex, "login", "status"]:
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"Logged in using ChatGPT\n")
        if argv == [self.agy, "--version"]:
            return SimpleNamespace(returncode=0, stdout=b"agy 1.2.3\n", stderr=b"")
        raise AssertionError("Unexpected provider argv")

    def collect(self, **kwargs):
        return hostops.collect_executor_health_local(now=self.NOW, **kwargs)

    def report(self, *, status="QUOTA_EXHAUSTED", age=30, executor="codex"):
        finished = (self.NOW - timedelta(seconds=age)).isoformat()
        return {"executor": executor, "model": "gpt-6.1-sol" if executor == "codex" else "gemini-3.8-flash",
                "reasoning_effort": "xhigh" if executor == "codex" else "high",
                "started_at": (self.NOW - timedelta(seconds=age + 10)).isoformat(), "status": status,
                "invocations": [{"status": status, "executor_invoked": True,
                    "executor_exit_code": 1 if status == "QUOTA_EXHAUSTED" else 0,
                    "executor_finished_at": finished, "provider_return_determinate": status != "QUOTA_EXHAUSTED"}]}

    def test_fixed_catalog_exact_argv_timeout_no_shell_or_input_and_no_inference(self):
        result = self.collect()
        self.assertEqual([call.args[0] for call in self.native.call_args_list], [
            [self.codex, "--version"], [self.codex, "login", "status"], [self.agy, "--version"]])
        for call in self.native.call_args_list:
            self.assertIs(call.kwargs["shell"], False)
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(call.kwargs["timeout"], 5)
            self.assertIs(call.kwargs["check"], False)
            self.assertIs(call.kwargs["capture_output"], True)
        self.assertEqual(result["executors"][0]["authentication"], "LOGIN_REPORTED")
        self.assertEqual(result["executors"][1]["login_probe"], "NOT_SUPPORTED")
        for row in result["executors"]:
            self.assertEqual(row["provider_identity"], "UNKNOWN")
            self.assertEqual(row["account"], "UNKNOWN")
            self.assertEqual(row["quota"], "UNKNOWN")
            self.assertIsNone(row["remaining"])
            self.assertIsNone(row["reset_at"])
        self.assertEqual(result["visibility"], "LOCAL_PRIVATE")
        self.assertEqual(result["capability"], "SOURCE_ONLY")
        self.assertEqual(result["context_identity"], "UNKNOWN")

    def test_absent_cli_and_non_windows_do_not_invoke_any_provider(self):
        self._health_executable_mock.return_value = ("ABSENT", None)
        self._health_executable_mock.side_effect = None
        result = self.collect()
        self.assertTrue(all(row["executable"] == "ABSENT" for row in result["executors"]))
        self.native.assert_not_called()
        self.platform_mock.return_value = "Linux"
        self._health_executable_mock.reset_mock()
        self._executor_defaults_mock.reset_mock()
        result = self.collect()
        self.assertIs(result["windows"], False)
        self.assertTrue(all(row["executable"] == "UNKNOWN" for row in result["executors"]))
        self.assertEqual(result["defaults"]["state"], "UNKNOWN")
        self.native.assert_not_called()
        self._health_executable_mock.assert_not_called()
        self._executor_defaults_mock.assert_not_called()

    def test_discovery_uses_only_fixed_path_names_and_rejects_shell_wrapper(self):
        # Exercise the real discovery helper hidden by the default test stub.
        with patch.object(hostops.shutil, "which", side_effect=[None, "private/codex.cmd"]) as which:
            state, executable = self._discovery_original("codex")
        self.assertEqual((state, executable), ("UNSUPPORTED_LAUNCHER", None))
        self.assertEqual([c.args for c in which.call_args_list], [("codex.exe",), ("codex.cmd",)])
        with patch.object(hostops.shutil, "which", return_value=self.codex), patch.object(
                hostops, "_fixed_private_metadata_kind", return_value="PRESENT"):
            self.assertEqual(self._discovery_original("codex"), ("PRESENT", self.codex))
        for value in ("relative/codex.exe", str(Path(self.codex).with_name("cmd.exe"))):
            with patch.object(hostops.shutil, "which", return_value=value):
                self.assertEqual(self._discovery_original("codex"), ("UNAVAILABLE", None))
        self.native.assert_not_called()

    _discovery_original = staticmethod(hostops._health_executable)
    _defaults_original = staticmethod(hostops._executor_defaults)

    def test_generic_probe_and_executable_are_denied_before_subprocess(self):
        for probe, exe in (("/usage", self.agy), ("codex_exec", self.codex),
                           ("codex_version", str(Path(self.codex).with_name("cmd.exe"))),
                           ("codex_login", "codex.exe")):
            with self.subTest(probe=probe), self.assertRaisesRegex(hostops.Denied, "PROBE_DENIED"):
                hostops._health_probe(probe, exe)
        self.native.assert_not_called()

    def test_raw_stdout_stderr_and_account_secrets_never_escape(self):
        for stdout, stderr in ((b"Logged in using ChatGPT\nprivate@example.invalid", b""),
                               (b"", b"Logged in using an API key - PRIVATE_SECRET"),
                               (b"Logged in using ChatGPT", b"PRIVATE_SECRET"),
                               (b"\xffPRIVATE_SECRET", b""), (b"x" * 8193, b""),
                               (b'{"quota_percent":99,"reset":"today"}', b"")):
            with self.subTest(length=len(stdout)):
                def native(argv, **kw):
                    return (SimpleNamespace(returncode=0, stdout=stdout, stderr=stderr)
                            if argv[1:] == ["login", "status"] else self.native_result(argv, **kw))
                self.native.side_effect = native
                result = self.collect()
                row = result["executors"][0]
                self.assertEqual(row["login_probe"], "MALFORMED")
                self.assertEqual(row["authentication"], "UNKNOWN")
                self.assertNotIn("PRIVATE_SECRET", json.dumps(result))
                self.assertNotIn("private@example", json.dumps(result))
                self.assertNotIn("quota_percent", json.dumps(result))

    def test_failed_version_never_attempts_login_or_reuses_unverified_version(self):
        for response in (SimpleNamespace(returncode=1, stdout=b"codex-cli 0.1.2", stderr=b""),
                         SimpleNamespace(returncode=0, stdout=b"PRIVATE_SECRET", stderr=b""),
                         SimpleNamespace(returncode=0, stdout=b"codex-cli 0.1.2-PRIVATE_SECRET", stderr=b""),
                         SimpleNamespace(returncode=False, stdout=b"codex-cli 0.1.2", stderr=b""),
                         SimpleNamespace(returncode=0, stdout="codex-cli 0.1.2", stderr=b"")):
            self.native.reset_mock()
            self.native.side_effect = lambda argv, **kw: response if argv[0] == self.codex else self.native_result(argv, **kw)
            row = self.collect()["executors"][0]
            self.assertEqual(row["version_state"], "MALFORMED")
            self.assertIsNone(row["version"])
            self.assertEqual(row["login_probe"], "UNKNOWN")
            self.assertEqual(self.native.call_count, 2)

    def test_timeout_and_oserror_suppress_private_exception_text(self):
        for error, expected in ((subprocess.TimeoutExpired(["PRIVATE_SECRET"], 5, output=b"PRIVATE_SECRET"), "TIMEOUT"),
                                (OSError("PRIVATE_SECRET"), "UNAVAILABLE")):
            self.native.side_effect = error
            result = self.collect()
            self.assertTrue(all(row["version_state"] == expected for row in result["executors"]))
            self.assertNotIn("PRIVATE_SECRET", json.dumps(result))

    def test_not_logged_in_is_authentication_evidence_never_quota_failure(self):
        self.native.side_effect = lambda argv, **kw: (
            SimpleNamespace(returncode=1, stdout=b"", stderr=b"Not logged in\n")
            if argv[1:] == ["login", "status"] else self.native_result(argv, **kw))
        row = self.collect()["executors"][0]
        self.assertEqual(row["authentication"], "NOT_LOGGED_IN")
        self.assertEqual(row["quota"], "UNKNOWN")
        self.assertEqual(row["last_ef01"]["outcome"], "UNKNOWN")

    def test_trusted_historical_quota_and_success_never_measure_current_quota(self):
        for status, expected in (("QUOTA_EXHAUSTED", "QUOTA_EXHAUSTED"), ("UNPROVEN", "DETERMINATE_RETURN"),
                                 ("BUILD_VERIFIED_FOR_SCOPE", "DETERMINATE_RETURN")):
            raw = json.dumps(self.report(status=status)).encode()
            with patch.object(hostops, "_health_executable", return_value=("ABSENT", None)), patch(
                    "builtins.open", side_effect=AssertionError("No evidence file discovery")):
                verifier = unittest.mock.Mock(return_value=True)
                result = self.collect(ef01_report=raw, verify_ef01=verifier)
            verifier.assert_called_once_with(raw)
            row = result["executors"][0]
            self.assertEqual(row["last_ef01"]["outcome"], expected)
            self.assertEqual(row["last_ef01"]["state"], "FRESH")
            self.assertEqual(row["quota"], "UNKNOWN")
            self.assertIsNone(row["remaining"])
            self.assertIsNone(row["reset_at"])
            self.assertEqual(result["executors"][1]["last_ef01"]["state"], "UNKNOWN")

    def test_stale_future_untrusted_and_missing_evidence(self):
        raw = json.dumps(self.report(age=3601)).encode()
        self.assertEqual(self.collect(ef01_report=raw)["executors"][0]["last_ef01"]["state"], "UNTRUSTED")
        self.assertEqual(self.collect(ef01_report=raw, verify_ef01=lambda _: False)["executors"][0]["last_ef01"]["state"], "UNTRUSTED")
        row = self.collect(ef01_report=raw, verify_ef01=lambda _: True)["executors"][0]
        self.assertEqual(row["last_ef01"]["state"], "STALE")
        self.assertEqual(row["quota"], "UNKNOWN")
        for age, expected in ((3600, "FRESH"), (-1, "INVALID")):
            row = self.collect(ef01_report=json.dumps(self.report(age=age)).encode(), verify_ef01=lambda _: True)["executors"][0]
            self.assertEqual(row["last_ef01"]["state"], expected)
        self.assertEqual(self.collect()["executors"][0]["last_ef01"]["state"], "UNKNOWN")

    def test_auth_capacity_unknown_and_inconsistent_ef01_are_not_quota(self):
        for status in ("AUTHENTICATION_FAILED", "EXECUTOR_PERMISSION_DENIED", "EXECUTION_UNKNOWN", "MODEL_AT_CAPACITY"):
            report = self.report(status=status)
            row = self.collect(ef01_report=json.dumps(report).encode(), verify_ef01=lambda _: True)["executors"][0]
            self.assertEqual(row["last_ef01"]["outcome"], "UNKNOWN")
        report = self.report(status="QUOTA_EXHAUSTED")
        report["invocations"][0].update(status="UNPROVEN", executor_exit_code=0, provider_return_determinate=True)
        self.assertEqual(self.collect(ef01_report=json.dumps(report).encode(), verify_ef01=lambda _: True)["executors"][0]["last_ef01"]["outcome"], "UNKNOWN")

    def test_malformed_ef01_and_trust_verifier_fail_closed(self):
        bad = [b"[]", b"{}", b"\xff", b'{"executor":"codex","executor":"codex"}', b"x" * 131073]
        for field, value in (("executor_exit_code", True), ("executor_invoked", 1),
                             ("executor_finished_at", "2026-11-07T07:00:00")):
            report = self.report()
            report["invocations"][0][field] = value
            bad.append(json.dumps(report).encode())
        for raw in bad:
            row = self.collect(ef01_report=raw, verify_ef01=lambda _: True)["executors"][0]
            self.assertEqual(row["last_ef01"]["state"], "INVALID")
        def failed_verifier(raw):
            raise ValueError("PRIVATE_SECRET")
        result = self.collect(ef01_report=json.dumps(self.report()).encode(), verify_ef01=failed_verifier)
        self.assertEqual(result["executors"][0]["last_ef01"]["state"], "INVALID")
        self.assertNotIn("PRIVATE_SECRET", json.dumps(result))

    def test_antigravity_report_does_not_establish_codex_or_account_identity(self):
        raw = json.dumps(self.report(executor="antigravity")).encode()
        result = self.collect(ef01_report=raw, verify_ef01=lambda _: True)
        self.assertEqual(result["executors"][0]["last_ef01"]["state"], "UNKNOWN")
        self.assertEqual(result["executors"][1]["last_ef01"]["outcome"], "QUOTA_EXHAUSTED")
        self.assertEqual(result["executors"][1]["account"], "UNKNOWN")

    def test_policy_validation_matches_existing_defaults_without_mutating_state(self):
        from ai_commerce.engineering.model_defaults import _policy
        actual = self._defaults_original()
        primary, backup, seconds = _policy(MODULE.parents[3])
        self.assertEqual(actual["preferred"], {"executor": primary.executor, "model": primary.model, "effort": primary.effort})
        self.assertEqual(actual["fallback"], {"executor": backup.executor, "model": backup.model, "effort": backup.effort})
        self.assertEqual(actual["recovery_probe_cooldown_seconds"], seconds)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = root / "config/engineering/model-defaults.v1.json"
            policy.parent.mkdir(parents=True)
            valid = {"version": 1, "hard_default": False, "preferred": self.defaults["preferred"],
                     "fallback": self.defaults["fallback"], "recovery_probe_cooldown_seconds": 3600}
            raws = ["[]", json.dumps({**valid, "version": True}), json.dumps({**valid, "hard_default": True}),
                    json.dumps({**valid, "recovery_probe_cooldown_seconds": True}),
                    json.dumps({**valid, "preferred": self.defaults["fallback"]}),
                    json.dumps({**valid, "extra": "PRIVATE_SECRET"}),
                    json.dumps(valid).replace('"version": 1', '"version": 1, "version": 1'), "x" * 8193]
            with patch.object(hostops, "__file__", str(root / "src/ai_commerce/hostops_v3/personal.py")):
                for raw in [json.dumps(valid), *raws]:
                    policy.write_text(raw, encoding="utf-8")
                    before = policy.read_bytes()
                    result = self._defaults_original()
                    self.assertEqual(result["state"], "VALIDATED" if raw == json.dumps(valid) else "INVALID")
                    self.assertEqual(policy.read_bytes(), before)
                    self.assertFalse((root / ".local").exists())
                policy.unlink()
                self.assertEqual(self._defaults_original()["state"], "INVALID")
        self.native.assert_not_called()

    def test_strict_receipt_rejects_extra_raw_quota_identity_and_bad_types(self):
        valid = self.collect()
        invalid = [None, [], {**valid, "stdout": "PRIVATE_SECRET"}, {**valid, "schema_version": "v2"},
                   {**valid, "windows": 1}, {**valid, "observed_at": "today"}, {**valid, "context_identity": "PRIVATE_SECRET"},
                   {**valid, "executors": list(reversed(valid["executors"]))}]
        for field, value in (("remaining", 99), ("reset_at", "tomorrow"), ("account", "PRIVATE_SECRET"),
                             ("provider_identity", "PRIVATE_SECRET"),
                             ("stdout", "PRIVATE_SECRET"), ("version", "PRIVATE_SECRET"),
                             ("executable", True), ("quota", "AVAILABLE")):
            receipt = copy.deepcopy(valid)
            receipt["executors"][0][field] = value
            invalid.append(receipt)
        for receipt in invalid:
            with self.subTest(receipt_type=type(receipt)), self.assertRaisesRegex(hostops.Denied, "INVALID_EXECUTOR_HEALTH_LOCAL_RECEIPT"):
                hostops.validate_executor_health_local_receipt(receipt)
        self.assertEqual(hostops.validate_executor_health_local_receipt(valid), valid)
        self.assertIsNot(hostops.validate_executor_health_local_receipt(valid)["executors"][0], valid["executors"][0])

    def test_no_live_operation_or_public_field_and_standing_read_is_unchanged(self):
        before = tuple(hostops.STANDING_READ_CATEGORIES)
        with patch.object(hostops, "collect_executor_health_local", side_effect=AssertionError("No live routing")):
            for op in ("executor_health", "executor_health_local", "collect_executor_health_local"):
                with self.assertRaisesRegex(hostops.Denied, "READ_OPERATION_DENIED"):
                    hostops.parse_event(event("read", op, {}), "read")
            request = hostops.parse_event(event("read", "standing_read_diagnostics", {}), "read")
            with patch.object(hostops, "_standing_read_snapshot", return_value=PersonalHostOpsContractTests._standing_snapshot()):
                result = hostops.perform(request)
        self.assertEqual(len(result["diagnostics"]), 16)
        self.assertEqual(tuple(row["category"] for row in result["diagnostics"]), before)
        self.assertFalse({"executors", "defaults", "last_ef01", "provider_identity", "account", "remaining", "reset_at"} & hostops.PERSONAL_PUBLIC_FIELDS)
        self.native.assert_not_called()

    def test_naive_or_invalid_clock_rejected_before_native_reads(self):
        for value in (datetime(2026, 11, 7), "2026-11-07"):
            with self.assertRaisesRegex(hostops.Denied, "EXECUTOR_HEALTH_TIME_INVALID"):
                hostops.collect_executor_health_local(now=value)
        self.native.assert_not_called()


class ExecutorHealthPrivateBridgeTests(unittest.TestCase):
    """Host-owned tests only; all authorization, clock and native results are stubs."""

    NOW = ExecutorHealthLocalTests.NOW
    setUp = ExecutorHealthLocalTests.setUp
    native_result = ExecutorHealthLocalTests.native_result

    def request(self, **changes):
        return {"schema_version": "ExecutorHealthPrivateRequest.v1",
                "operation": "executor_health_snapshot", "visibility": "LOCAL_PRIVATE",
                "origin_id": "a" * 64, "chat_id": "b" * 64, "nonce": "c" * 32,
                "sequence": 1, "issued_at": "2026-11-07T08:00:00Z", "ttl_seconds": 60,
                "max_age_seconds": 60, "providers": ["codex", "antigravity"],
                "requested_fields": ["preferred", "fallback", "executors"], **changes}

    @staticmethod
    def wire(value):
        return json.dumps(value).encode("utf-8")

    def bridge(self, **changes):
        options = {"origin_id": "a" * 64, "chat_id": "b" * 64,
                   "authorize": lambda _: True, "clock": lambda: self.NOW, **changes}
        return hostops.ExecutorHealthPrivateBridge(**options)

    def assert_no_collection(self, raw, code, *, bridge=None):
        with patch.object(hostops, "collect_executor_health_local") as collector:
            with self.assertRaisesRegex(hostops.Denied, code):
                (bridge if bridge is not None else self.bridge()).read(raw)
        collector.assert_not_called()
        self.native.assert_not_called()
        self._health_executable_mock.assert_not_called()
        self._executor_defaults_mock.assert_not_called()

    def test_valid_request_reuses_single_local_collector_and_three_fixed_slots(self):
        raw = self.wire(self.request())
        verifier = unittest.mock.Mock(return_value=True)
        with patch.object(hostops, "collect_executor_health_local",
                          wraps=hostops.collect_executor_health_local) as collector:
            result = self.bridge(authorize=verifier).read(raw)
        collector.assert_called_once_with(now=self.NOW)
        expected = json.dumps(self.request(), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        verifier.assert_called_once_with(expected)
        self.assertEqual(result["request_sha256"], hostops.hashlib.sha256(expected).hexdigest())
        self.assertEqual(result["status"], "OBSERVED")
        self.assertEqual(result["code"], "LOCAL_OBSERVATION_ONLY")
        self.assertEqual(result["visibility"], "LOCAL_PRIVATE")
        self.assertEqual(result["capability"], "SOURCE_ONLY_NOT_DEPLOYED")
        self.assertEqual(result["freshness"], "FRESH")
        self.assertEqual(result["responded_at"], "2026-11-07T08:00:00Z")
        self.assertEqual(result["valid_until"], "2026-11-07T08:01:00Z")
        snapshot = result["snapshot"]
        self.assertEqual(snapshot["preferred"], "CODEX_GPT_6_1_SOL_XHIGH")
        self.assertEqual(snapshot["fallback"], "ANTIGRAVITY_GEMINI_3_8_FLASH_HIGH")
        self.assertEqual([row["executor"] for row in snapshot["executors"]], ["codex", "antigravity"])
        self.assertEqual([c.args[0] for c in self.native.call_args_list], [
            [self.codex, "--version"], [self.codex, "login", "status"], [self.agy, "--version"]])
        for call in self.native.call_args_list:
            self.assertEqual(call.kwargs["timeout"], 5)
            self.assertIs(call.kwargs["shell"], False)
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
        for row in snapshot["executors"]:
            for field in ("provider_identity", "account", "quota"):
                self.assertEqual(row[field], "UNKNOWN")
            for field in ("remaining", "reset_at", "percentage"):
                self.assertIsNone(row[field])
        self.assertEqual(snapshot["context_identity"], "UNKNOWN")
        self.assertEqual(hostops.validate_executor_health_private_response(result), result)
        self.assertIsNot(hostops.validate_executor_health_private_response(result)["snapshot"], snapshot)

    def test_closed_request_types_versions_and_selector_injection_before_reads(self):
        invalid = [None, [], {}, {**self.request(), "extra": "PRIVATE_SECRET"}]
        for field, values in (
            ("schema_version", ["ExecutorHealthPrivateRequest.v2", None]),
            ("operation", ["powershell", "codex exec", "executor_health_snapshot;whoami"]),
            ("visibility", ["PUBLIC", "REMOTE_PRIVATE"]),
            ("providers", [["codex"], ["antigravity", "codex"], ["codex", "codex"],
                           ["codex", "unknown"], ["C:/private/codex.exe", "antigravity"], "codex"]),
            ("requested_fields", [["account"], ["quota"], ["executors", "preferred", "fallback"],
                                  ["preferred", "fallback", "executors", "stdout"], []]),
            ("origin_id", ["https://chat.invalid/current", "../private", "A" * 64, "a" * 63, None]),
            ("chat_id", ["$(Get-Content secret)", "b" * 65, True]),
            ("nonce", ["../cache", "c" * 31, "c" * 33, "c" * 31 + "\n", 1]),
            ("sequence", [True, False, 0, -1, 1.0, "1", 2**53]),
            ("ttl_seconds", [True, 0, 61, 1.0, "60"]),
            ("max_age_seconds", [True, 0, 61, 1.0, "60"]),
            ("issued_at", ["2026-11-07T08:00:00", "2026-11-07T08:00:00+00:00",
                           "2026-11-07T15:00:00+07:00", "2026-11-31T08:00:00Z", None]),
        ):
            invalid.extend(self.request(**{field: value}) for value in values)
        for key in self.request():
            value = self.request()
            del value[key]
            invalid.append(value)
        for value in invalid:
            with self.subTest(value=value):
                self.assert_no_collection(self.wire(value), "PRIVATE_HEALTH_REQUEST_INVALID")
        for key in ("path", "shell", "command", "executable", "ef01_report", "verify_ef01", "authenticated"):
            self.assert_no_collection(self.wire({**self.request(), key: "PRIVATE_SECRET"}),
                                      "PRIVATE_HEALTH_REQUEST_INVALID")

    def test_duplicate_keys_malformed_oversized_nonbytes_before_reads(self):
        raw = self.wire(self.request())
        duplicate = raw.replace(b'"sequence": 1', b'"sequence": 1, "sequence": 2')
        self.assert_no_collection(duplicate, "DUPLICATE_JSON_KEY")
        for raw in (b"", b"\xff", b"{", b"x" * 4097, b"[" * 2000, "{}", bytearray(b"{}")):
            self.assert_no_collection(raw, "PRIVATE_HEALTH_REQUEST_INVALID")

    def test_stale_future_and_exact_expiry_rejected_before_authorization_or_reads(self):
        verifier = unittest.mock.Mock(return_value=True)
        for issued in ("2026-11-07T08:00:01Z", "2026-11-07T07:59:00Z", "2026-11-07T07:58:59Z",
                       "9999-12-31T23:59:59Z"):
            self.assert_no_collection(self.wire(self.request(issued_at=issued)),
                                      "PRIVATE_HEALTH_REQUEST_TIME_DENIED", bridge=self.bridge(authorize=verifier))
        verifier.assert_not_called()

    def test_missing_trust_and_false_or_exception_verifier_never_collect(self):
        def failed(_):
            raise RuntimeError("PRIVATE_SECRET")
        options = ({"origin_id": None}, {"chat_id": None}, {"authorize": None},
                   {"authorize": lambda _: False}, {"authorize": lambda _: 1},
                   {"authorize": lambda _: {"authenticated": True}}, {"authorize": failed})
        with patch.object(hostops, "collect_executor_health_local") as collector:
            for changes in options:
                result = self.bridge(**changes).read(self.wire(self.request()))
                self.assertEqual(result["status"], "UNAVAILABLE")
                self.assertIn(result["code"], ("TRUST_UNAVAILABLE", "AUTHORIZATION_UNPROVEN"))
                self.assertEqual(result["freshness"], "NOT_READY")
                self.assertIsNone(result["snapshot"])
                self.assertNotIn("PRIVATE_SECRET", json.dumps(result))
            result = hostops.ExecutorHealthPrivateBridge(clock=lambda: self.NOW).read(self.wire(self.request()))
            self.assertEqual(result["code"], "TRUST_UNAVAILABLE")
        collector.assert_not_called()
        self.native.assert_not_called()

    def test_exact_origin_and_current_chat_binding_before_authorization(self):
        verifier = unittest.mock.Mock(return_value=True)
        for changes in ({"origin_id": "d" * 64}, {"chat_id": "d" * 64}):
            self.assert_no_collection(self.wire(self.request(**changes)), "PRIVATE_HEALTH_ORIGIN_DENIED",
                                      bridge=self.bridge(authorize=verifier))
        verifier.assert_not_called()
        for changes in ({"origin_id": "../private"}, {"chat_id": True}):
            with self.assertRaisesRegex(hostops.Denied, "PRIVATE_HEALTH_ORIGIN_INVALID"):
                self.bridge(**changes)

    def test_replay_sequence_nonce_and_timestamp_order_before_any_collector(self):
        bridge = self.bridge()
        accepted = self.request(issued_at="2026-11-07T07:59:59Z", sequence=10)
        bridge.read(self.wire(accepted))
        self.native.reset_mock()
        self._health_executable_mock.reset_mock()
        self._executor_defaults_mock.reset_mock()
        for changes in ({}, {"sequence": 11}, {"nonce": "d" * 32},
                        {"sequence": 9, "nonce": "d" * 32},
                        {"sequence": 11, "nonce": "d" * 32, "issued_at": "2026-11-07T07:59:58Z"}):
            self.assert_no_collection(self.wire({**accepted, **changes}), "PRIVATE_HEALTH_REPLAY_DENIED", bridge=bridge)
        result = bridge.read(self.wire(self.request(sequence=11, nonce="d" * 32)))
        self.assertEqual(result["status"], "OBSERVED")
        self.assertEqual(self.native.call_count, 3)

    def test_failed_collector_consumes_nonce_and_suppresses_private_errors(self):
        bridge = self.bridge()
        with patch.object(hostops, "collect_executor_health_local", side_effect=OSError("PRIVATE_SECRET")) as collector:
            result = bridge.read(self.wire(self.request()))
            self.assertEqual(result["code"], "SOURCE_UNAVAILABLE")
            self.assertIsNone(result["snapshot"])
            self.assertNotIn("PRIVATE_SECRET", json.dumps(result))
            with self.assertRaisesRegex(hostops.Denied, "PRIVATE_HEALTH_REPLAY_DENIED"):
                bridge.read(self.wire(self.request()))
            self.assertEqual(collector.call_count, 1)
        self.native.assert_not_called()

    def test_replay_capacity_never_evicts_and_busy_never_collects(self):
        bridge = self.bridge()
        with patch.object(hostops, "_PRIVATE_HEALTH_REPLAY_LIMIT", 1):
            bridge.read(self.wire(self.request()))
            self.native.reset_mock()
            with patch.object(hostops, "collect_executor_health_local") as collector:
                result = bridge.read(self.wire(self.request(sequence=2, nonce="d" * 32)))
                self.assertEqual(result["code"], "REPLAY_CAPACITY")
                with self.assertRaisesRegex(hostops.Denied, "PRIVATE_HEALTH_REPLAY_DENIED"):
                    bridge.read(self.wire(self.request()))
                collector.assert_not_called()
        self.assertTrue(bridge._lock.acquire(blocking=False))
        try:
            with patch.object(hostops, "collect_executor_health_local") as collector:
                result = bridge.read(self.wire(self.request(sequence=2, nonce="d" * 32)))
                self.assertEqual(result["code"], "BUSY")
                collector.assert_not_called()
        finally:
            bridge._lock.release()
        self.native.assert_not_called()

    def test_expiry_during_authorization_rejected_before_collector(self):
        for admitted in (self.NOW + timedelta(seconds=60), self.NOW - timedelta(seconds=1)):
            clock = unittest.mock.Mock(side_effect=[self.NOW, admitted])
            self.assert_no_collection(self.wire(self.request()), "PRIVATE_HEALTH_REQUEST_TIME_DENIED",
                                      bridge=self.bridge(clock=clock))

    def test_collector_completion_freshness_and_clock_rollback(self):
        for changes, completion, expected in (
            ({"max_age_seconds": 5}, 5, "SNAPSHOT_NOT_READY"),
            ({"ttl_seconds": 5}, 5, "SNAPSHOT_NOT_READY"),
            ({}, -1, "SNAPSHOT_NOT_READY"),
            ({"max_age_seconds": 5}, 4, "LOCAL_OBSERVATION_ONLY"),
        ):
            with self.subTest(changes=changes, completion=completion):
                clock = unittest.mock.Mock(side_effect=[self.NOW, self.NOW, self.NOW + timedelta(seconds=completion)])
                result = self.bridge(clock=clock).read(self.wire(self.request(**changes)))
                self.assertEqual(result["code"], expected)
                if expected == "SNAPSHOT_NOT_READY":
                    self.assertEqual(result["status"], "UNKNOWN")
                    self.assertIsNone(result["snapshot"])
        clock = unittest.mock.Mock(return_value=self.NOW)
        bridge = self.bridge(clock=clock)
        bridge.read(self.wire(self.request(issued_at="2026-11-07T07:59:59Z")))
        self.native.reset_mock()
        self._health_executable_mock.reset_mock()
        self._executor_defaults_mock.reset_mock()
        clock.return_value = self.NOW - timedelta(seconds=1)
        self.assert_no_collection(self.wire(self.request(issued_at="2026-11-07T07:59:59Z", sequence=2, nonce="d" * 32)),
                                  "PRIVATE_HEALTH_REPLAY_DENIED", bridge=bridge)

    def test_invalid_clocks_never_collect(self):
        for now in (datetime(2026, 11, 7), "2026-11-07", self.NOW.astimezone(timezone(timedelta(hours=7)))):
            self.assert_no_collection(self.wire(self.request()), "PRIVATE_HEALTH_TIME_INVALID",
                                      bridge=self.bridge(clock=lambda: now))

    def test_non_windows_absent_source_and_unrecognized_policy_are_typed(self):
        self.platform_mock.return_value = "Linux"
        result = self.bridge().read(self.wire(self.request()))
        self.assertEqual(result["code"], "SOURCE_UNAVAILABLE")
        self.assertIsNone(result["snapshot"])
        self.native.assert_not_called()
        self.platform_mock.return_value = "Windows"
        self.defaults["preferred"]["model"] = "private-model-name"
        self.defaults["fallback"]["effort"] = "private-effort"
        result = self.bridge().read(self.wire(self.request()))
        self.assertEqual(result["snapshot"]["preferred"], "UNKNOWN")
        self.assertEqual(result["snapshot"]["fallback"], "UNKNOWN")
        self.assertNotIn("private-model-name", json.dumps(result))
        self.assertNotIn("private-effort", json.dumps(result))

    def test_malformed_stale_future_and_private_collector_values_never_escape(self):
        local = hostops.collect_executor_health_local(now=self.NOW)
        invalid = [None, {**local, "stdout": "PRIVATE_SECRET"},
                   {**local, "observed_at": "2026-11-07T07:59:59Z"},
                   {**local, "observed_at": "2026-11-07T08:00:01Z"},
                   {**local, "observed_at": "9999-12-31T23:59:59Z"}]
        for field, value in (("account", "PRIVATE_SECRET"), ("remaining", 99), ("percentage", 99)):
            receipt = copy.deepcopy(local)
            receipt["executors"][0][field] = value
            invalid.append(receipt)
        for receipt in invalid:
            with patch.object(hostops, "collect_executor_health_local", return_value=receipt):
                result = self.bridge().read(self.wire(self.request()))
            self.assertIn(result["code"], ("SOURCE_UNAVAILABLE", "SNAPSHOT_NOT_READY"))
            self.assertIsNone(result["snapshot"])
            self.assertNotIn("PRIVATE_SECRET", json.dumps(result))

    def test_response_schema_rejects_fields_quota_identity_time_and_status_forgery(self):
        valid = self.bridge().read(self.wire(self.request()))
        invalid = [None, {}, {**valid, "stdout": "PRIVATE_SECRET"}]
        for field, value in (("schema_version", "v2"), ("capability", "DEPLOYED"),
                             ("visibility", "PUBLIC"), ("request_sha256", "bad"),
                             ("status", "READY"), ("code", "LIVE_QUOTA"), ("freshness", "NOT_READY"),
                             ("responded_at", "2026-11-07T07:59:59Z"),
                             ("responded_at", "2026-11-07T08:01:00Z"),
                             ("valid_until", "2026-11-07T08:01:01Z"), ("max_age_seconds", True)):
            invalid.append({**valid, field: value})
        for field, value in (("preferred", "PRIVATE_SECRET"), ("fallback", "codex"),
                             ("context_identity", "PRIVATE_SECRET"), ("windows", 1)):
            receipt = copy.deepcopy(valid)
            receipt["snapshot"][field] = value
            invalid.append(receipt)
        for field, value in (("percentage", 1), ("quota", "AVAILABLE"), ("remaining", 1),
                             ("reset_at", "tomorrow"), ("account", "PRIVATE_SECRET"),
                             ("provider_identity", "PRIVATE_SECRET"), ("stdout", "PRIVATE_SECRET")):
            receipt = copy.deepcopy(valid)
            receipt["snapshot"]["executors"][0][field] = value
            invalid.append(receipt)
        for receipt in invalid:
            with self.subTest(receipt=receipt), self.assertRaisesRegex(hostops.Denied, "PRIVATE_HEALTH_RESPONSE_INVALID"):
                hostops.validate_executor_health_private_response(receipt)
        unavailable = self.bridge(authorize=None).read(self.wire(self.request()))
        with self.assertRaisesRegex(hostops.Denied, "PRIVATE_HEALTH_RESPONSE_INVALID"):
            hostops.validate_executor_health_private_response({**unavailable, "snapshot": valid["snapshot"]})

    def test_public_issue_deny_path_and_both_public_contracts_stay_closed(self):
        from ai_commerce.hostops_v3 import contract
        categories = ("chrome_profile", "chrome_config", "chrome_markers", "cdp_9333_listener",
                      "chrome_process", "chrome_session", "cdp_protocol", "ef02_01_task", "ef02_01_listener",
                      "ef02_02_task", "ef02_02_listener", "hostops_01_task", "hostops_01_listener",
                      "repo_git", "python_runtime", "d5_metadata")
        self.assertEqual(tuple(hostops.STANDING_READ_CATEGORIES), categories)
        with patch.object(hostops, "collect_executor_health_local") as collector:
            for operation in ("executor_health_snapshot", "executor_health_private", "executor_health",
                              "ExecutorHealthPrivateBridge", "collect_executor_health_local"):
                with self.assertRaisesRegex(hostops.Denied, "READ_OPERATION_DENIED"):
                    hostops.parse_event(event("read", operation, {}), "read")
                with self.assertRaisesRegex(hostops.Denied, "OPERATION_DENIED"):
                    hostops.perform({"operation": operation, "parameters": {}})
            request = hostops.parse_event(event("read", "standing_read_diagnostics", {}), "read")
            with patch.object(hostops, "_standing_read_snapshot", return_value=PersonalHostOpsContractTests._standing_snapshot()):
                result = hostops.perform(request)
            self.assertEqual(tuple(row["category"] for row in result["diagnostics"]), categories)
        collector.assert_not_called()
        self.native.assert_not_called()
        private_fields = {"snapshot", "executors", "preferred", "fallback", "account", "quota", "remaining",
                          "reset_at", "percentage", "request_sha256", "nonce", "origin_id", "chat_id"}
        self.assertFalse(private_fields & hostops.PERSONAL_PUBLIC_FIELDS)
        self.assertFalse(private_fields & contract.PUBLIC_FIELDS)
        old = contract.receipt(None, "UNKNOWN", result={"snapshot": {"account": "PRIVATE_SECRET"}})
        with self.assertRaisesRegex(contract.Denied, "PRIVATE_RECEIPT_FIELD"):
            contract.public_receipt(old)

    def test_persisted_owner_consumer_and_registered_downstream_present(self):
        root = MODULE.parents[3]
        owner = json.loads((root / "work_items/mt01-components/hostops-personal.json").read_text(encoding="utf-8"))
        self.assertEqual(owner["sources"], ["src/ai_commerce/hostops_v3/personal.py"])
        self.assertEqual(owner["tests"], ["tests/test_hostops_personal.py"])
        self.assertEqual(owner["consumers"], ["src/ai_commerce/hostops_v3/contract.py"])
        self.assertTrue((root / owner["consumers"][0]).is_file())
        registry = (root / "src/ai_commerce/engineering/minimum_test.py").read_text(encoding="utf-8")
        self.assertIn('TestGroup("hostops-v3"', registry)
        self.assertIn('"tests/test_hostops_v3.py"', registry)
        profiles = json.loads((root / ".github/ef02/verify-profiles.json").read_text(encoding="utf-8"))
        self.assertIn("mt01-component-onboarding", profiles)
        self.assertEqual(profiles["mt01-hostops-v3-tests"][-2:], ["-n", "12"])


class PersonalCdp9444ConfigRegistryTests(unittest.TestCase):
    """Mocked Windows metadata fixtures for the source-only operation."""

    OPERATION = "cdp_9444_config_registry"
    SLOT_IDS = ("SLOT_01", "SLOT_02", "SLOT_03", "SLOT_04", "SLOT_05", "SLOT_06")
    STATES = ("ABSENT", "PRESENT_FILE", "PRESENT_NONFILE", "UNAVAILABLE_OR_REPARSE")

    def setUp(self):
        from ai_commerce.remote import chrome_acquisition

        self.acquisition = chrome_acquisition
        self.local = PureWindowsPath("C:/Users/PRIVATE_OWNER/AppData/Local")
        self.root = self.local / "AI-Commerce"
        self.candidates = tuple(self.root / name for name in chrome_acquisition._CONFIG_9444_RELATIVE_PATHS)
        self.metadata = {path: self.info(stat.S_IFDIR) for path in (self.root, self.local, *self.local.parents)}
        self.native = self.enterContext(patch.object(chrome_acquisition, "_native_local_app_data", return_value=self.local))
        self.enterContext(patch.object(hostops, "os", new=SimpleNamespace(name="nt")))
        self.probe = Mock(side_effect=self.lstat)
        self.enterContext(patch.object(PureWindowsPath, "lstat", lambda path: self.probe(path), create=True))

    @staticmethod
    def info(mode, attributes=0):
        return SimpleNamespace(st_mode=mode, st_file_attributes=attributes)

    def lstat(self, path):
        value = self.metadata.get(path, FileNotFoundError(str(path)))
        if isinstance(value, OSError):
            raise value
        return value

    def observe(self):
        return hostops.perform(hostops.parse_event(event("read", self.OPERATION, {}), "read"))

    def assert_receipt(self, receipt, states, *, code="METADATA_ONLY"):
        self.assertEqual(receipt, {
            "status": "OBSERVED" if code == "METADATA_ONLY" else "UNKNOWN",
            "code": code, "operation": self.OPERATION, "cdp_port": 9444,
            "slots": [{"slot_id": slot, "status": state} for slot, state in zip(self.SLOT_IDS, states)],
            "counts": {state: states.count(state) for state in self.STATES},
            "no_shell_command_executed": True, "browser_attached": False, "chrome_launched": False,
            "config_written": False, "enrollment_performed": False, "send_performed": False, "grant_issued": False,
        })
        self.assertEqual(len(receipt["slots"]), 6)
        self.assertTrue(all(type(count) is int and 0 <= count <= 6 for count in receipt["counts"].values()))
        self.assertLess(len(json.dumps(receipt).encode("ascii")), 1024)

    def test_exact_parameterless_read_registration(self):
        self.assertEqual(hostops.parse_event(event("read", self.OPERATION, {}), "read"), {
            "issue_number": 17, "operation": self.OPERATION, "parameters": {},
        })
        for params in ({"port": 9444}, {"LOCALAPPDATA": str(self.local)}, {"command": "Get-Item"}):
            with self.subTest(params=params), self.assertRaisesRegex(hostops.Denied, "INVALID_PARAMETERS"):
                hostops.parse_event(event("read", self.OPERATION, params), "read")
            with self.assertRaisesRegex(hostops.Denied, "INVALID_PARAMETERS"):
                hostops.perform({"operation": self.OPERATION, "parameters": params})
        for params in (None, [], ""):
            with self.assertRaisesRegex(hostops.Denied, "INVALID_REQUEST"):
                hostops.parse_event(event("read", self.OPERATION, params), "read")
            with self.assertRaisesRegex(hostops.Denied, "INVALID_PARAMETERS"):
                hostops.perform({"operation": self.OPERATION, "parameters": params})
        for operation in (self.OPERATION.upper(), self.OPERATION + " "):
            with self.assertRaisesRegex(hostops.Denied, "READ_OPERATION_DENIED"):
                hostops.parse_event(event("read", operation, {}), "read")
        with self.assertRaisesRegex(hostops.Denied, "WRITE_SCOPE_DENIED"):
            hostops.parse_event(event("write", self.OPERATION, {}), "write")
        self.native.assert_not_called()

    def test_present_files_and_directory_stay_separate_with_no_effects(self):
        for index in (0, 1, 3):
            self.metadata[self.candidates[index].parent] = self.info(stat.S_IFDIR)
        self.metadata[self.candidates[0]] = self.info(stat.S_IFREG)
        self.metadata[self.candidates[3]] = self.info(stat.S_IFDIR)
        self.metadata[self.candidates[4]] = self.info(stat.S_IFREG)

        with (patch("sys.stdin", None), patch.object(builtins, "open") as open_file,
              patch.object(Path, "open") as path_open, patch.object(subprocess, "Popen") as popen,
              patch.object(self.acquisition, "load_environment") as load,
              patch.object(self.acquisition, "_interactive_session") as session,
              patch.object(self.acquisition, "_probe_cdp") as probe):
            result = self.observe()
            for effect in (open_file, path_open, popen, load, session, probe):
                effect.assert_not_called()
        self.native.assert_called_once_with()
        self.assert_receipt(result, ("PRESENT_FILE", "ABSENT", "ABSENT", "PRESENT_NONFILE", "PRESENT_FILE", "ABSENT"))
        self.assertEqual(result, self.observe())

    def test_unsafe_components_are_unavailable_and_their_children_are_unprobed(self):
        junction, symlink, nondirectory, unreadable, reparse, _ = self.candidates
        self.metadata[junction.parent] = self.info(stat.S_IFDIR, stat.FILE_ATTRIBUTE_REPARSE_POINT)
        self.metadata[symlink.parent] = self.info(stat.S_IFDIR)
        self.metadata[symlink] = self.info(stat.S_IFLNK)
        self.metadata[nondirectory.parent] = self.info(stat.S_IFREG)
        self.metadata[unreadable.parent] = self.info(stat.S_IFDIR)
        self.metadata[unreadable] = PermissionError("C:/PRIVATE_PATH credential=PRIVATE_TOKEN")
        self.metadata[reparse] = self.info(stat.S_IFREG, stat.FILE_ATTRIBUTE_REPARSE_POINT)

        self.assert_receipt(self.observe(), ("UNAVAILABLE_OR_REPARSE",) * 5 + ("ABSENT",),
                            code="CONFIG_CUSTODY_UNAVAILABLE")
        paths = [call.args[0] for call in self.probe.call_args_list]
        self.assertEqual(paths[:len(self.local.parts)], [*reversed(self.local.parents), self.local])
        self.assertNotIn(junction, paths)
        self.assertNotIn(nondirectory, paths)

    def test_missing_root_reports_six_absent_without_probing_slots(self):
        del self.metadata[self.root]
        self.assert_receipt(self.observe(), ("ABSENT",) * 6)
        self.assertEqual([call.args[0] for call in self.probe.call_args_list],
                         [*reversed(self.local.parents), self.local, self.root])

    def test_registry_drift_cannot_expand_the_metadata_probe(self):
        paths = self.acquisition._CONFIG_9444_RELATIVE_PATHS
        for registry in (paths + ("extra.json",), paths[:-1] + (paths[0].upper(),),
                         paths[:-1] + ("../private.json",), paths[:-1] + ("extra/subdir/config.json",)):
            with self.subTest(registry=registry), patch.object(self.acquisition, "_CONFIG_9444_RELATIVE_PATHS", registry):
                self.assert_receipt(self.observe(), ("UNAVAILABLE_OR_REPARSE",) * 6,
                                    code="REGISTRY_SOURCE_UNAVAILABLE")
        self.native.assert_not_called()
        self.probe.assert_not_called()

    def test_unavailable_known_folder_holds_without_falling_back(self):
        unavailable = ("UNAVAILABLE_OR_REPARSE",) * 6
        self.native.side_effect = self.acquisition._EnrollmentHold("PRIVATE_KNOWN_FOLDER_FAILURE")
        self.assert_receipt(self.observe(), unavailable, code="OWNER_KNOWN_FOLDER_UNAVAILABLE")
        self.probe.assert_not_called()
        self.native.side_effect = None
        for path in (None, PureWindowsPath("//PRIVATE_SERVER/share/Local")):
            with self.subTest(path=path):
                self.native.return_value = path
                self.assert_receipt(self.observe(), unavailable, code="OWNER_KNOWN_FOLDER_UNAVAILABLE")
        self.probe.assert_not_called()
        self.native.return_value = self.local
        self.metadata[self.local.parent] = PermissionError("PRIVATE_OWNER")
        self.assert_receipt(self.observe(), unavailable, code="OWNER_KNOWN_FOLDER_UNAVAILABLE")
        self.assertNotIn(self.local, [call.args[0] for call in self.probe.call_args_list])

    def test_public_issue_entrypoint_collects_only_metadata_after_protected_integration(self):
        payload = json.dumps(event("read", self.OPERATION, {}))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "receipt.json"
            args = SimpleNamespace(mode="read", output=str(output))
            with (patch.object(hostops, "os", new=SimpleNamespace(name="nt", environ={
                      "GITHUB_EVENT_PATH": "event.json", "GITHUB_SHA": "f" * 40})),
                  patch.object(hostops.argparse.ArgumentParser, "parse_args", return_value=args),
                  patch.object(builtins, "open", mock_open(read_data=payload))):
                self.assertEqual(hostops.main(), 0)
            record = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "OBSERVED")
        self.assertEqual(record["code"], "METADATA_ONLY")
        self.assertEqual(record["issue_number"], 17)
        self.assertEqual(record["source_sha"], "f" * 40)
        self.assertEqual(record["approval_channel"], "CHATGPT_TO_AI_COMMERCE_ISSUE")
        self.assertFalse(record["remote_shell_enabled"])
        self.assertEqual(record["slots"], [
            {"slot_id": slot, "status": "ABSENT"} for slot in self.SLOT_IDS])
        self.native.assert_called_once_with()
        self.probe.assert_called()

    def test_protected_registry_transport_matches_closed_source_contract(self):
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        ids = re.search(r"const registrySlotIds = (\[[^\n]+\]);", workflow)
        states = re.search(r"const registryStates = (\[[^\n]+\]);", workflow)
        self.assertIsNotNone(ids)
        self.assertIsNotNone(states)
        self.assertEqual(tuple(re.findall(r"'([^']+)'", ids.group(1))), self.SLOT_IDS)
        self.assertEqual(tuple(re.findall(r"'([^']+)'", states.group(1))), self.STATES)
        self.assertIn("INVALID_PUBLIC_CDP_REGISTRY_RECEIPT", workflow)
        self.assertIn("rawNativeText.trim() === JSON.stringify(record)", workflow)
        self.assertIn("record.issue_number === context.issue.number", workflow)
        self.assertIn("record.source_sha === context.sha", workflow)
        self.assertIn("registryRequested || record.operation === 'cdp_9444_config_registry'", workflow)
        self.assertNotIn("PUBLIC_RECEIPT_INTEGRATION_PENDING", MODULE.read_text(encoding="utf-8"))

    def test_protected_registry_sanitizer_runtime_positive_and_negative(self):
        """Execute the actual protected JavaScript against synthetic receipts; no host effects."""
        import os
        import shutil
        node = shutil.which("node") or shutil.which("node.exe")
        if not node and os.name == "nt" and os.environ.get("RUNNER_TEMP"):
            runner_root = Path(os.environ["RUNNER_TEMP"]).parents[1]
            for version in ("node24", "node20"):
                candidate = runner_root / "externals" / version / "bin" / "node.exe"
                if candidate.is_file():
                    node = str(candidate)
                    break
        if not node:
            self.skipTest("Node CLI unavailable: hosted Windows JS sanitizer verification required")
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        workflow = workflow.split("  hostops-d5-carrier:", 1)[0]
        self.assertEqual(workflow.count("          script: |"), 1)
        script = "\n".join(line[12:] if line.startswith("            ") else line
                           for line in workflow.split("          script: |\n", 1)[1].splitlines())
        source = {**self.observe(), "issue_number": 17,
                  "approval_channel": "CHATGPT_TO_AI_COMMERCE_ISSUE",
                  "remote_shell_enabled": False, "source_sha": "f" * 40}
        encode = lambda value: json.dumps(value, ensure_ascii=True, separators=(",", ":"))
        blocked = {"status": "BLOCKED", "operation": self.OPERATION,
                   "code": "INVALID_PUBLIC_CDP_REGISTRY_RECEIPT"}
        request = json.dumps({"schema": hostops.SCHEMA, "operation": self.OPERATION,
                              "parameters": {}}, separators=(",", ":"))
        cases = [{"name": "observed", "body": encode(source), "expected": source}]
        unknown = copy.deepcopy(source)
        unknown.update(status="UNKNOWN", code="CONFIG_CUSTODY_UNAVAILABLE")
        unknown["slots"][0]["status"] = "UNAVAILABLE_OR_REPARSE"
        unknown["counts"].update(ABSENT=5, UNAVAILABLE_OR_REPARSE=1)
        cases.append({"name": "partial_custody_unknown", "body": encode(unknown), "expected": unknown})
        all_unknown = copy.deepcopy(source)
        all_unknown.update(status="UNKNOWN", code="OWNER_KNOWN_FOLDER_UNAVAILABLE")
        for row in all_unknown["slots"]:
            row["status"] = "UNAVAILABLE_OR_REPARSE"
        all_unknown["counts"].update(ABSENT=0, UNAVAILABLE_OR_REPARSE=6)
        cases.append({"name": "known_folder_unknown", "body": encode(all_unknown),
                      "expected": all_unknown})
        source_unknown = {**all_unknown, "code": "REGISTRY_SOURCE_UNAVAILABLE"}
        cases.append({"name": "registry_source_unknown", "body": encode(source_unknown),
                      "expected": source_unknown})
        mutations = {
            "unexpected_private_path": {**source, "private_path": "PRIVATE_SECRET"},
            "nested_private_metadata": {**source, "config": {"token": "PRIVATE_SECRET"}},
            "wrong_source_sha": {**source, "source_sha": "0" * 40},
            "wrong_issue": {**source, "issue_number": 123},
            "wrong_approval": {**source, "approval_channel": "PRIVATE"},
            "wrong_port": {**source, "cdp_port": 9333},
            "wrong_no_shell": {**source, "no_shell_command_executed": False},
            "unsafe_browser_effect": {**source, "chrome_launched": True},
            "unsafe_send_effect": {**source, "send_performed": True},
            "unsafe_remote_shell": {**source, "remote_shell_enabled": True},
            "extra_slot": {**source, "slots": source["slots"] + [source["slots"][0]]},
            "missing_slot": {**source, "slots": source["slots"][:-1]},
            "reordered_slot": {**source, "slots": list(reversed(source["slots"]))},
            "duplicate_slot": {**source, "slots": [source["slots"][0]] * 6},
            "private_row": {**source, "slots": [
                {**source["slots"][0], "path": "PRIVATE_SECRET"}, *source["slots"][1:]]},
            "invalid_state": {**source, "slots": [
                {**source["slots"][0], "status": "PRIVATE_SECRET"}, *source["slots"][1:]]},
            "count_mismatch": {**source, "counts": {**source["counts"], "ABSENT": 5}},
            "count_extra": {**source, "counts": {**source["counts"], "PRIVATE": 0}},
            "count_type": {**source, "counts": {**source["counts"], "ABSENT": 6.5}},
            "unknown_code": {**source, "status": "UNKNOWN", "code": "PRIVATE_SECRET"},
            "false_observed": {**unknown, "status": "OBSERVED"},
            "false_unknown": {**source, "status": "UNKNOWN", "code": "CONFIG_CUSTODY_UNAVAILABLE"},
            "false_owner_unknown": {**unknown, "code": "OWNER_KNOWN_FOLDER_UNAVAILABLE"},
            "missing_field": {key: value for key, value in source.items() if key != "counts"},
        }
        cases.extend({"name": name, "body": encode(value), "expected": blocked}
                     for name, value in mutations.items())
        duplicate_raw = encode(source).replace('"status":"OBSERVED"',
                                               '"status":"OBSERVED","status":"OBSERVED"', 1)
        cases.extend([
            {"name": "duplicate_raw_json_key", "body": duplicate_raw, "expected": blocked},
            {"name": "malformed_json", "body": "{", "expected": blocked},
            {"name": "missing_receipt", "body": None, "expected": blocked},
            {"name": "oversize_receipt", "body": encode({**source, "padding": "P" * 8192}),
             "expected": blocked},
            {"name": "wrong_issue_body", "body": encode(source), "expected": blocked,
             "request": encode({"schema": hostops.SCHEMA, "operation": "inventory", "parameters": {}})},
        ])
        legacy = {"status": "OBSERVED", "operation": "inventory",
                  "slots": [{"path": "PRIVATE_SECRET"}], "counts": {"PRIVATE": 1}}
        cases.append({"name": "legacy_projection_isolation", "body": encode(legacy),
                      "request": encode({"schema": hostops.SCHEMA, "operation": "inventory", "parameters": {}}),
                      "expected": {"status": "OBSERVED", "operation": "inventory"}})
        config_probe = "wakehub_supervisor_config_probe"
        probe_request = encode({"schema": hostops.SCHEMA, "operation": config_probe, "parameters": {}})
        for status, code in (("OBSERVED", "LEGACY_9444_VERIFIED"),
                             ("HOLD", "LEGACY_9444_CONFIG_ROOT_CUSTODY")):
            expected = {"status": status, "code": code, "operation": config_probe,
                        "issue_number": 17, "source_sha": "f" * 40, "remote_shell_enabled": False,
                        "approval_channel": "CHATGPT_TO_AI_COMMERCE_ISSUE"}
            cases.append({"name": code, "body": encode(expected), "request": probe_request, "expected": expected})
        recover_op = "recover_wakehub_supervisor_health_only"
        recover_request = encode({"schema": hostops.SCHEMA, "operation": recover_op, "parameters": {}})
        for code, status in (
            ("SUPERVISOR_CHROME_HEALTH_ONLY_OBSERVED", "OBSERVED"),
            ("RECOVERY_PENDING_GUID_REQUIRED", "HOLD"),
            ("RECOVERY_PRIOR_HEALTH_ONLY_UNPROVEN", "HOLD"),
            ("RECOVERY_ARCHIVE_FAILED", "HOLD"),
            ("PRIVATE_RECOVERY_DETAIL", "HOLD"),
        ):
            native = hostops._supervisor_receipt(code, 17, "f" * 40, operation=recover_op)
            expected = {
                "status": status, "code": "SUPERVISOR_RUNTIME_UNAVAILABLE" if code.startswith("PRIVATE") else code,
                "operation": recover_op, "issue_number": 17, "source_sha": "f" * 40,
                "approval_channel": "OWNER_GITHUB_COMMENT", "remote_shell_enabled": False,
                "arbitrary_shell_enabled": False, "exact_chat_verified": False, "wake_sent": False,
            }
            self.assertEqual(native, expected)
            leaked = {**native, "pending_raw": "PRIVATE_SECRET", "prior_nonce": "PRIVATE_SECRET"}
            cases.append({"name": "recover_" + code, "body": encode(leaked),
                          "request": recover_request, "expected": expected})
        harness = r"""
const fs = require('fs'), path = require('path'), vm = require('vm');
const cases = JSON.parse(fs.readFileSync(process.argv[1],'utf8'));
const script = fs.readFileSync(process.argv[2],'utf8');
const assert = require('assert');
(async () => {
  for (const item of cases) {
    const receiptPath = path.join(process.env.RUNNER_TEMP,'personal-hostops-result.json');
    if (item.body === null) {
      try { fs.unlinkSync(receiptPath); } catch (_) {}
    } else {
      fs.writeFileSync(receiptPath,item.body,'utf8');
    }
    const comments = [];
    const context = {repo:{owner:'trung-via',repo:'ai-commerce'},issue:{number:17},
      sha:'f'.repeat(40),payload:{issue:{body:item.request || process.env.REGISTRY_REQUEST}}};
    const github = {rest:{issues:{createComment:async args => { comments.push(args.body); }}}};
    await vm.runInNewContext('(async () => {\n'+script+'\n})()',
      {require,process,context,github,Buffer});
    assert.strictEqual(comments.length,1,item.name+': missing result');
    assert.ok(comments[0].startsWith('AI_COMMERCE_PERSONAL_HOSTOPS_RESULT_V1\n'),item.name);
    const actual = JSON.parse(comments[0].split('\n').slice(1).join('\n'));
    assert.deepStrictEqual(actual,item.expected,item.name+': invalid projection');
    assert.ok(!JSON.stringify(actual).includes('PRIVATE_SECRET'),item.name+': private leak');
  }
  process.stdout.write('VERIFIED_REGISTRY_CASES='+cases.length);
})().catch(error => { console.error(error); process.exitCode=1; });
"""
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "cases.json").write_text(encode(cases), encoding="utf-8")
            (directory / "workflow.js").write_text(script, encoding="utf-8")
            completed = subprocess.run(
                [node, "-e", harness, str(directory / "cases.json"), str(directory / "workflow.js")],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30, env={**os.environ, "RUNNER_TEMP": str(directory),
                                 "REGISTRY_REQUEST": request}, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr[-3000:])
        self.assertIn("VERIFIED_REGISTRY_CASES=" + str(len(cases)), completed.stdout)

    def test_existing_reads_keep_their_dispatch_and_standing_rows(self):
        standing = PersonalHostOpsContractTests._standing_snapshot()
        topology = {"operation": "cdp_9444_topology", "cdp_port": 9444}
        with (patch.object(hostops, "_standing_read_snapshot", return_value=standing) as standing_read,
              patch.object(hostops, "_cdp_9444_topology", return_value=topology) as topology_read):
            for expected in (standing, topology):
                request = hostops.parse_event(event("read", expected["operation"], {}), "read")
                self.assertEqual(hostops.perform(request), expected)
        self.assertEqual(len(standing["diagnostics"]), 16)
        self.assertNotIn("slots", hostops.PERSONAL_PUBLIC_FIELDS)
        standing_read.assert_called_once_with()
        topology_read.assert_called_once_with()
        self.native.assert_not_called()


class ProtectedWakeHubSupervisorTests(unittest.TestCase):
    def setUp(self):
        from ai_commerce.wakehub_runtime import runner

        self.runtime = runner
        self.stack = self.enterContext(ExitStack())
        # Windows TEMP can use an 8.3 alias. Deployment intents pin the resolved path.
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve(strict=True)
        self.workspace = self.root / "checkout"
        self.workspace.mkdir()
        self.config = self.root / "existing-config.json"
        self.config.touch()
        self.executable = self.root / "pythonw.exe"
        self.executable.touch()
        (self.root / "Lib" / "site-packages").mkdir(parents=True)
        self.op = "deploy_wakehub_supervisor"
        self.sha, self.source, self.config_pin, self.desktop = "a" * 40, "b" * 64, "c" * 64, "d" * 64
        self.env = {
            "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "issue_comment", "GITHUB_REPOSITORY": hostops.REPO,
            "GITHUB_REPOSITORY_OWNER": hostops.OWNER, "GITHUB_ACTOR": hostops.OWNER,
            "GITHUB_TRIGGERING_ACTOR": hostops.OWNER, "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_WORKFLOW_REF": hostops.REPO + "/.github/workflows/issue-ingress.yml@refs/heads/main",
            "RUNNER_ENVIRONMENT": "self-hosted", "RUNNER_NAME": "AI-COMMERCE-HOSTOPS-01", "GITHUB_SHA": self.sha,
            "GITHUB_WORKSPACE": str(MODULE.parents[3]), "GITHUB_EVENT_PATH": str(self.root / "event.json"),
            "AI_COMMERCE_WAKEHUB_CONFIG": str(self.config),
        }
        self.approval = event("write", self.op, {})
        self.owner = (self.root, 7, "S-1-5-21-101-202-303-1001")
        self.values = {}
        self.instance = "8c7770e8-3c62-4163-9c9f-d75621d3ca52"
        self.nonce = "e" * 32
        self.state = "MISSING"
        self.recovery_states = None
        self.migrate_result = "MIGRATED"
        self.probe_state = "TASK_READY"
        self.probe_pending_state = None
        self.upgrade_process_matches = True
        self.upgrade_task_matches = True
        self.prior_task_definition = False
        self.launched_nonce = None
        self.recovery_start = False
        self.modes = []
        self.captured_task_envs = []
        self.captured_pending_guids = []
        self.git_run, self.git_popen = subprocess.run, subprocess.Popen
        self.source_commitment = {}
        clock = count()
        self.mock(hostops, "time", new=SimpleNamespace(monotonic=lambda: next(clock), sleep=Mock()))
        self.mock(hostops, "os", new=SimpleNamespace(name="nt", environ=self.env))
        self.mock(runner, "os", new=SimpleNamespace(name="nt", environ=self.env, path=os.path))
        self.mock(hostops.sys, "_base_executable", new=str(self.executable))
        self.mock(hostops.sys, "prefix", new=str(self.root))
        self.mock(hostops, "ROOTS", new={"workspace": self.workspace})
        self.mock(hostops, "_persistent_clean_source", return_value=self.source)
        self.mock(acquisition, "_native_operator", side_effect=AssertionError("HostOps has no desktop"))
        self.owner_session = self.mock(runner, "_supervisor_owner_session", return_value=(self.owner, self.desktop))
        self.user_config = self.mock(runner, "_user_runtime_config", return_value=None)
        self.read_observe_config = runner._observe_only_config
        self.config_read = self.mock(runner, "_observe_only_config", return_value=(None, self.config_pin))
        self.read_deployment_config = runner._deployment_config
        self.deploy_config = self.mock(runner, "_deployment_config", side_effect=lambda *_: (self.config_pin, True))
        self.read_retirement_custody = runner._supervisor_retirement_custody
        self.retirement_custody = self.mock(runner, "_supervisor_retirement_custody")
        self.active = self.mock(runner, "_supervisor_active", return_value=False)
        self.mock(runner, "_supervisor_deployment_value", side_effect=self.values.get)
        self.store = self.mock(runner, "_store_supervisor_deployment_value", side_effect=self.values.__setitem__)
        self.mock(runner, "_supervisor_slot", side_effect=lambda _: nullcontext())
        self.live_process = self.mock(runner, "_supervisor_process", side_effect=lambda pid, *_: 456 if pid == 123 else 999)
        self.mock(runner, "monotonic_ns", return_value=100_000_000_000)
        self.mock(acquisition, "_powershell", return_value=self.root / "pwsh.exe")
        self.mock(acquisition, "_commandline_argv", side_effect=lambda raw: [str(self.executable), raw])
        self.spawn = self.mock(hostops.subprocess, "Popen", side_effect=AssertionError("Detached launch"))
        self.mock(hostops.subprocess, "run", side_effect=self.task_transport)
        self.launch = Mock(side_effect=self.start_healthy)

    def mock(self, obj, name, **kwargs):
        return self.stack.enter_context(patch.object(obj, name, **kwargs))

    def task_transport(self, argv, *, env, **kwargs):
        self.assertIn("AI-Commerce-WakeHub-Supervisor", argv[-1])
        self.assertIn("TASK_LOGON_INTERACTIVE_TOKEN", argv[-1])
        self.assertNotIn("AI-Commerce-WakeHub-9444-Clean", argv[-1])
        self.assertEqual(env["AI_COMMERCE_SUPERVISOR_SID"], self.owner[2])
        self.assertEqual(env["AI_COMMERCE_SUPERVISOR_SESSION"], str(self.owner[1]))
        self.assertEqual(env["AI_COMMERCE_SUPERVISOR_IMAGE"], str(self.executable))
        action = env["AI_COMMERCE_SUPERVISOR_ARGUMENTS"]
        self.assertTrue(action.endswith(" $(Arg0)"))
        self.assertNotIn(str(self.config), action)
        mode = env["AI_COMMERCE_SUPERVISOR_MODE"]
        self.modes.append(mode)
        self.captured_task_envs.append({k: env[k] for k in (
            "AI_COMMERCE_SUPERVISOR_SID", "AI_COMMERCE_SUPERVISOR_SESSION",
            "AI_COMMERCE_SUPERVISOR_IMAGE", "AI_COMMERCE_SUPERVISOR_ARGUMENTS",
            "AI_COMMERCE_SUPERVISOR_ROOT",
        )})
        if mode in ("probe", "probe_pending"):
            self.assertTrue(argv[-1].endswith(hostops._SUPERVISOR_TASK_PROBE_SCRIPT))
            for forbidden in ("RegisterTaskDefinition", "RunEx", "DeleteTask", ".Stop("):
                self.assertNotIn(forbidden, argv[-1])
            self.assertEqual(env["AI_COMMERCE_SUPERVISOR_NONCE"], "")
            if mode == "probe_pending":
                self.captured_pending_guids.append(env.get("AI_COMMERCE_SUPERVISOR_PENDING_GUID", ""))
                out = (
                    self.probe_pending_state
                    if self.probe_pending_state is not None
                    else (
                        f"{self.probe_state}+HIST_NA+LOG_NA"
                        if self.probe_state in hostops._SUPERVISOR_TASK_MISMATCH_CODES
                        else f"{self.probe_state}+HIST_NEVER_RAN+LOG_EMPTY"
                    )
                )
                return SimpleNamespace(stdout=out.encode("ascii"))
            return SimpleNamespace(stdout=self.probe_state.encode("ascii"))
        self.assertTrue(argv[-1].endswith(hostops._SUPERVISOR_TASK_SCRIPT))
        self.assertIn("$task.RunEx($nonce, 12, $session, $sid)", argv[-1])
        if mode == "inspect_recovery":
            self.assertTrue(env.get("AI_COMMERCE_SUPERVISOR_PRIOR_ARGUMENTS", "").endswith(" $(Arg0)"))
            out = self.recovery_states.pop(0) if isinstance(self.recovery_states, list) else self.state
            return SimpleNamespace(stdout=out.encode("ascii"))
        if mode == "migrate":
            self.assertTrue(env.get("AI_COMMERCE_SUPERVISOR_PRIOR_ARGUMENTS", "").endswith(" $(Arg0)"))
            if self.migrate_result == "MIGRATED":
                self.state = "READY"
                self.prior_task_definition = False
            return SimpleNamespace(stdout=self.migrate_result.encode("ascii"))
        if mode == "prove_upgrade":
            guid = env["AI_COMMERCE_SUPERVISOR_PENDING_GUID"]
            requested_pid = int(env["AI_COMMERCE_SUPERVISOR_PROCESS_ID"])
            prior = getattr(self, "prior", None)
            nonce = prior["nonce"] if prior and guid == prior["instance"] else self.launched_nonce or self.nonce
            pid = 123 if guid == self.instance or self.recovery_start else 124
            if self.state != guid or not self.upgrade_task_matches or requested_pid not in (0, pid):
                return SimpleNamespace(stdout=b"CONFLICT")
            if not self.upgrade_process_matches:
                nonce = "0" * 32
            prefix = b""
            if self.prior_task_definition:
                action = env.get("AI_COMMERCE_SUPERVISOR_PRIOR_ARGUMENTS")
                if not action:
                    return SimpleNamespace(stdout=b"CONFLICT")
                prefix = b"PRIOR+"
            commandline = subprocess.list2cmdline([str(self.executable)]) + " " + action.replace("$(Arg0)", nonce)
            if not requested_pid:
                prefix += f"{pid}:".encode("ascii")
            return SimpleNamespace(stdout=prefix + base64.b64encode(commandline.encode("utf-8")))
        if mode == "inspect" and self.prior_task_definition:
            if not env.get("AI_COMMERCE_SUPERVISOR_PRIOR_ARGUMENTS"):
                return SimpleNamespace(stdout=b"CONFLICT")
            return SimpleNamespace(stdout=b"PRIOR_READY" if self.state == "READY" else self.state.encode("ascii"))
        if mode == "install":
            self.assertEqual(self.state, "MISSING")
            self.state = "READY"
        if mode == "start":
            nonce = env["AI_COMMERCE_SUPERVISOR_NONCE"]
            self.recovery_start = json.loads(self.approval["issue"]["body"])["operation"] != self.op
            expected = self.intent(nonce) if self.recovery_start else self.deployment_intent(nonce)
            self.assertEqual(json.loads(self.values["StartPending"]), expected)
            self.launched_nonce = nonce
            return SimpleNamespace(stdout=self.launch(nonce).encode("ascii"))
        return SimpleNamespace(stdout=self.state.encode("ascii"))

    def intent(self, nonce):
        return {"source_sha": self.sha, "source_digest": self.source, "config_digest": self.config_pin,
                "desktop": self.desktop, "session": self.owner[1], "sid": self.owner[2],
                "config": str(self.config), "nonce": nonce, **self.source_commitment}

    def deployment_intent(self, nonce):
        return {**self.intent(nonce), "comment": self.approval["comment"]["id"]}

    def start_healthy(self, nonce):
        self.state = self.instance
        self.publish_health(nonce=nonce, health="CHROME_OWNED")
        return self.instance

    def dispatch(self, *, mode="write"):
        Path(self.env["GITHUB_EVENT_PATH"]).write_text(json.dumps(self.approval), encoding="utf-8")
        output = self.root / "result.json"
        argv = ["personal", "--mode", mode, "--output", str(output)]
        with patch.object(hostops.sys, "argv", argv):
            exit_code = hostops.main()
        receipt = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(exit_code, 0 if receipt["status"] == "OBSERVED" else 2)
        self.assertLessEqual(receipt.keys(), hostops.PERSONAL_PUBLIC_FIELDS)
        for private in ("PRIVATE", str(self.config), self.source, self.config_pin, self.desktop):
            self.assertNotIn(private, json.dumps(receipt))
        return receipt

    def publish_health(self, **overrides):
        self.active.return_value = True
        self.values["Health"] = json.dumps({
            "source_sha": self.sha, "source_digest": self.source, "config_digest": self.config_pin,
            "desktop": self.desktop, "nonce": self.nonce, "session": self.owner[1], "pid": 123, "created": 456,
            "observed_ns": 99_000_000_000, "health": "CHROME_ABSENT", **overrides,
        })

    def dispatch_config_probe(self):
        self.env["GITHUB_EVENT_NAME"] = "issues"
        self.approval = event("read", "wakehub_supervisor_config_probe", {})
        return self.dispatch(mode="read")

    def assert_config_probe_has_no_effects(self):
        self.runtime._supervisor_active.assert_not_called()
        self.runtime._supervisor_deployment_value.assert_not_called()
        self.runtime._supervisor_slot.assert_not_called()
        self.store.assert_not_called()
        self.spawn.assert_not_called()
        self.launch.assert_not_called()
        self.assertEqual(self.modes, [])
        self.assertEqual(self.values, {})

    def test_config_probe_requires_protected_parameterless_owner_read(self):
        operation = "wakehub_supervisor_config_probe"
        with self.assertRaisesRegex(hostops.Denied, "WRITE_SCOPE_DENIED"):
            hostops.parse_event(event("write", operation, {}), "write")
        for parameters in ({"path": "PRIVATE"}, [], None):
            with self.subTest(parameters=parameters), self.assertRaises(hostops.Denied):
                hostops.parse_event(event("read", operation, parameters), "read")
        payload = event("read", operation, {})
        with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
            hostops.perform(hostops.parse_event(payload, "read"))
        payload["sender"]["login"] = "unexpected"
        with self.assertRaisesRegex(hostops.Denied, "NON_OWNER_EVENT"):
            hostops._probe_protected_supervisor_config(payload)
        for key, value in (("GITHUB_ACTOR", "unexpected"), ("GITHUB_WORKFLOW_SHA", "e" * 40),
                           ("GITHUB_RUN_ATTEMPT", "2"), ("AI_COMMERCE_GIT_GUARD_TEST", "1")):
            with self.subTest(key=key), patch.dict(self.env, {key: value}):
                receipt = self.dispatch_config_probe()
                self.assertEqual(receipt["code"], "PROTECTED_HOSTOPS_ONLY")
                self.assertNotIn("source_sha", receipt)
        hostops._persistent_clean_source.assert_not_called()
        self.owner_session.assert_not_called()
        self.config_read.assert_not_called()
        self.assert_config_probe_has_no_effects()

    def test_config_probe_reuses_preflight_and_emits_only_bound_scalar_status(self):
        receipt = self.dispatch_config_probe()
        self.assertEqual(receipt, {
            "status": "OBSERVED", "code": "PROCESS_OVERRIDE_VERIFIED", "source_sha": self.sha,
            "issue_number": 17, "operation": "wakehub_supervisor_config_probe",
            "approval_channel": "CHATGPT_TO_AI_COMMERCE_ISSUE", "remote_shell_enabled": False,
        })
        self.assertEqual(hostops._persistent_clean_source.call_args_list,
                         [call(acquisition, self.sha, pin_runtime=True, runtime_commitment=None)] * 2)
        self.assertEqual(self.owner_session.call_args_list, [call()] * 2)
        self.assertEqual([c.args[:3] for c in self.config_read.call_args_list],
                         [(self.config, self.workspace, self.owner)] * 2)
        self.assertTrue(all(c.kwargs == {"protected": True} for c in self.config_read.call_args_list))
        self.assert_config_probe_has_no_effects()

    def test_config_probe_holds_at_earliest_preflight_failure(self):
        hostops._persistent_clean_source.side_effect = OSError("PRIVATE checked-out path")
        self.assertEqual(self.dispatch_config_probe()["code"], "SOURCE_CUSTODY_UNVERIFIED")
        self.owner_session.assert_not_called()
        hostops._persistent_clean_source.side_effect = None
        self.owner_session.side_effect = self.runtime.RuntimeHold("WINDOWS_INTERACTIVE_REQUIRED")
        self.assertEqual(self.dispatch_config_probe()["code"], "WINDOWS_INTERACTIVE_REQUIRED")
        self.config_read.assert_not_called()
        self.owner_session.side_effect = [(self.owner, self.desktop), (self.owner, "f" * 64)]
        self.assertEqual(self.dispatch_config_probe()["code"], "WINDOWS_OWNER_CONTEXT_UNVERIFIED")
        self.owner_session.side_effect = None
        self.config_read.side_effect = [(None, self.config_pin), (None, "f" * 64)]
        self.assertEqual(self.dispatch_config_probe()["code"], "LOCAL_CONFIG_CHANGED")
        with patch.object(self.runtime, "_probe_supervisor_config", return_value=(None, "PRIVATE")):
            self.assertEqual(self.dispatch_config_probe()["code"], "SUPERVISOR_RUNTIME_UNAVAILABLE")
        self.assert_config_probe_has_no_effects()

    def test_config_probe_verifies_legacy_9444_when_broad_root_and_parent_acl_fail(self):
        from ai_commerce.remote import local_completion_handoff as handoff

        self.env.pop("AI_COMMERCE_WAKEHUB_CONFIG")
        local, _, sid = self.owner
        private = local / "AI-Commerce"
        d5 = private / "D5-Isolated-9444-Trial" / "config.json"
        profile = d5.parent / "UserData"
        (profile / "Default").mkdir(parents=True)
        executable = local / "chrome.exe"
        executable.touch()
        value = {"version": 1, "executable": str(executable), "user_data_dir": str(profile),
                 "profile_directory": "Default", "cdp_endpoint": "http://127.0.0.1:9444",
                 "allow_launch": True, "exclusive_user_data": True}
        d5.write_text(json.dumps(value), encoding="utf-8")
        self.mock(acquisition, "_verify_google_chrome")
        broad = {private, d5.parent}

        def identity(path):
            if path in broad:
                raise handoff.HandoffBlocked("HANDOFF_PERMISSIONS_INVALID")
            return sid

        self.mock(handoff, "_private_identity", side_effect=identity)
        self.mock(self.runtime, "_private_identity", side_effect=identity)
        receipt = self.dispatch_config_probe()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "LEGACY_9444_VERIFIED"))
        broad.add(d5)
        held = self.dispatch_config_probe()
        self.assertEqual((held["status"], held["code"]), ("HOLD", "LEGACY_9444_CONFIG_FILE_CUSTODY"))
        self.assert_config_probe_has_no_effects()

    def dispatch_task_probe(self):
        self.env["GITHUB_EVENT_NAME"] = "issues"
        self.approval = event("read", "wakehub_supervisor_task_probe", {})
        return self.dispatch(mode="read")

    def assert_task_probe_has_no_effects(self, *, pending_inspected=False, config_inspected=False,
                                         user_config_inspected=False):
        if not pending_inspected and not config_inspected:
            self.runtime._supervisor_active.assert_not_called()
        self.runtime._supervisor_slot.assert_not_called()
        if not config_inspected:
            self.config_read.assert_not_called()
        if user_config_inspected:
            self.user_config.assert_called()
            self.assertEqual(self.user_config.call_args_list, [call(self.owner[0])] * self.user_config.call_count)
        else:
            self.user_config.assert_not_called()
        self.store.assert_not_called()
        self.spawn.assert_not_called()
        self.launch.assert_not_called()
        self.assertNotIn("install", self.modes)
        self.assertNotIn("start", self.modes)

    def test_task_probe_requires_protected_parameterless_owner_read(self):
        operation = "wakehub_supervisor_task_probe"
        with self.assertRaisesRegex(hostops.Denied, "WRITE_SCOPE_DENIED"):
            hostops.parse_event(event("write", operation, {}), "write")
        for parameters in ({"task": "PRIVATE"}, [], None):
            with self.subTest(parameters=parameters), self.assertRaises(hostops.Denied):
                hostops.parse_event(event("read", operation, parameters), "read")
        payload = event("read", operation, {})
        with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
            hostops.perform(hostops.parse_event(payload, "read"))
        payload["sender"]["login"] = "unexpected"
        with self.assertRaisesRegex(hostops.Denied, "NON_OWNER_EVENT"):
            hostops._probe_protected_supervisor_task(payload)
        for key, value in (("GITHUB_ACTOR", "unexpected"), ("GITHUB_WORKFLOW_SHA", "e" * 40),
                           ("GITHUB_RUN_ATTEMPT", "2"), ("AI_COMMERCE_GIT_GUARD_TEST", "1")):
            with self.subTest(key=key), patch.dict(self.env, {key: value}):
                receipt = self.dispatch_task_probe()
                self.assertEqual(receipt["code"], "PROTECTED_HOSTOPS_ONLY")
                self.assertNotIn("source_sha", receipt)
        hostops._persistent_clean_source.assert_not_called()
        self.owner_session.assert_not_called()
        self.assertEqual(self.modes, [])
        self.assert_task_probe_has_no_effects()

    def test_task_probe_logs_fixed_configured_project_history_without_effects(self):
        runtime = self.runtime
        local, _, sid = self.owner
        env = acquisition.ChromeEnvironment(
            local / "PrivateChrome.exe", local / "PrivateProfile", "Default", "http://127.0.0.1:9444", 9444,
            False, self.config,
        )
        target = acquisition._ConfiguredDemandTarget(
            env.executable, env.user_data_dir, env.profile_directory, env.endpoint, env.port, env.config_path, "c" * 64,
        )
        shell, gui, args = local / "pwsh.exe", local / "pythonw.exe", "PrivatePinnedArgs"
        pin = acquisition._clean_demand_action_pin(gui, args)
        resolve_config = self.mock(runtime, "_resolve_runtime_config", return_value=(self.config, self.config_pin))
        self.mock(acquisition, "_supervisor_9444_config", return_value=(env, {}))
        self.mock(runtime, "_project_chrome_config_digest", return_value=target.config_sha256)
        self.mock(acquisition, "_demand_powershell", return_value=shell)
        self.mock(acquisition, "_clean_launcher", side_effect=lambda *_, previous_configured=False:
                  "PrivatePriorLauncher" if previous_configured else "PrivateLauncher")
        self.mock(acquisition, "_clean_demand_action", side_effect=lambda _, launcher:
                  (gui, args + "Prior") if launcher == "PrivatePriorLauncher" else (gui, args))
        self.mock(acquisition, "_clean_supervisor_task_pins", return_value={})
        self.mock(acquisition, "_clean_launch_pending", return_value=False)
        snapshot = Mock(return_value=("ABSENT", (*self.owner, env, ((), ()), self.desktop), False))
        self.mock(runtime, "NativeChrome9444", return_value=SimpleNamespace(lifecycle_snapshot=snapshot))
        first, after = "4" * 40, 134200000000000000
        channel_stamp = self.mock(acquisition, "_project_setup_history_channel_stamp")
        marker_pin = runtime.digest([first, runtime._chrome_scope(local, sid, env), self.desktop, pin])
        self.mock(hostops, "_project_setup_source_history", return_value=(first,))
        self.values[runtime._PROJECT_SETUP_START] = runtime._continuity_json(
            {"phase": "REQUESTED", "after": after, "pin": marker_pin},
        )
        native_reads = []

        def transport(argv, *, input=None, env, **kwargs):
            if input != acquisition._CLEAN_9444_PROJECT_TASK_READ.encode():
                return self.task_transport(argv, env=env, **kwargs)
            self.assertEqual(env["AI_COMMERCE_TASK_PROJECT_SETUP_AFTER"], str(after))
            self.assertEqual(env["AI_COMMERCE_TASK_CONFIGURED_PROFILE"], str(target.user_data_dir))
            self.assertEqual(env["AI_COMMERCE_TASK_ARGUMENTS"], args + "Prior" if previous else args)
            self.assertEqual(env.get("AI_COMMERCE_TASK_PREVIOUS_CONFIGURED_READ"), "1" if previous else None)
            self.assertEqual(env["AI_COMMERCE_TASK_START_SESSION"], "")
            self.assertEqual(env["AI_COMMERCE_TASK_INSTALL"], "0")
            native_reads.append(argv)
            return SimpleNamespace(returncode=0, stdout=f"READY {history} {native_outcome}\n".encode())

        self.mock(acquisition.subprocess, "run", side_effect=transport)
        for native_outcome, stamps, outcome, previous in (
            ("FAILED", (after - 1, after - 1), "FAILED", False),
            ("UNKNOWN", (after - 1,), "UNKNOWN", False),
            ("FAILED", (None,), "UNKNOWN", False),
            ("FAILED", (after - 1, after + 1), "UNKNOWN", False),
            ("PROFILE_LOCKED", (None,), "PROFILE_LOCKED", False),
            ("UNKNOWN", (after - 1,), "UNKNOWN", True),
        ):
            channel_stamp.side_effect = stamps
            history = "HIST_EXIT_0" if previous else "HIST_EXIT_OTHER" if native_outcome == "PROFILE_LOCKED" else "HIST_EXIT_1"
            shown_pin = "PIN_PREVIOUS_MATCH" if previous else "PIN_MATCH"
            if previous:
                previous_pin = acquisition._clean_demand_action_pin(gui, args + "Prior")
                marker_pin = runtime.digest([first, runtime._chrome_scope(local, sid, env), self.desktop, previous_pin])
                self.values[runtime._PROJECT_SETUP_START] = runtime._continuity_json(
                    {"phase": "REQUESTED", "after": after, "pin": marker_pin},
                )
            with self.subTest(native_outcome=native_outcome, stamps=stamps), redirect_stderr(io.StringIO()) as log:
                receipt = self.dispatch_task_probe()
                self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "TASK_READY"))
                self.assertEqual(log.getvalue(),
                                 f"PROJECT_SETUP_START READ PHASE=REQUESTED PIN={shown_pin} TASK=READY "
                                 f"LAST_RUN={history} OUTCOME={outcome} CHROME=ABSENT LAUNCH_PENDING=ABSENT\n")
        self.assertEqual(len(native_reads), 6)
        self.assertEqual(snapshot.call_count, 6)
        self.assertEqual(resolve_config.call_args_list, [
            call(self.workspace, owner=self.owner, observe_only=True, protected=True),
        ] * 12)
        self.assertEqual(self.active.call_args_list, [call()] * 6)
        self.assert_task_probe_has_no_effects(pending_inspected=True)

    def test_task_probe_shares_deploy_comparator_and_emits_finite_scalar_codes(self):
        shared_prefix = hostops._SUPERVISOR_TASK_REGISTRATION_FUNCTIONS + hostops._SUPERVISOR_TASK_SETUP_SCRIPT
        self.assertTrue(hostops._SUPERVISOR_TASK_PROBE_SCRIPT.startswith(shared_prefix))
        self.assertTrue(hostops._SUPERVISOR_TASK_SCRIPT.startswith(shared_prefix))
        for forbidden in ("RegisterTaskDefinition", "RunEx", "DeleteTask", ".Stop("):
            self.assertNotIn(forbidden, hostops._SUPERVISOR_TASK_PROBE_SCRIPT)

        receipt = self.dispatch_task_probe()
        self.assertEqual(receipt, {
            "status": "OBSERVED", "code": "TASK_READY", "source_sha": self.sha,
            "issue_number": 17, "operation": "wakehub_supervisor_task_probe",
            "approval_channel": "CHATGPT_TO_AI_COMMERCE_ISSUE", "remote_shell_enabled": False,
        })
        probe_env = self.captured_task_envs[-1]
        self.assertEqual(hostops._persistent_clean_source.call_args_list,
                         [call(acquisition, self.sha, pin_runtime=True, runtime_commitment=None)] * 2)
        self.assertEqual(self.owner_session.call_args_list, [call()] * 2)

        self.probe_state = "TASK_INSTANCE_PRESENT"
        receipt = self.dispatch_task_probe()
        self.assertEqual(
            (receipt["status"], receipt["code"]),
            ("OBSERVED", "TASK_INSTANCE_PRESENT+RUN_ABSENT+RUN_ABSENT+MUTEX_INACTIVE+HEALTH_ABSENT+UPGRADE_ABSENT"),
        )
        for code in sorted(hostops._SUPERVISOR_TASK_MISMATCH_CODES | {"TASK_BUSY"}):
            with self.subTest(code=code):
                self.probe_state = code
                observed = self.dispatch_task_probe()
                self.assertEqual((observed["status"], observed["code"]), ("HOLD", code))
        for raw in (self.instance, "O:S-1-5-21-101-202-303-1001", "PRIVATE_XML", ""):
            with self.subTest(raw=raw):
                self.probe_state = raw
                observed = self.dispatch_task_probe()
                self.assertEqual((observed["status"], observed["code"]), ("HOLD", "SUPERVISOR_RUNTIME_UNAVAILABLE"))
        self.assert_task_probe_has_no_effects(pending_inspected=True)
        self.assertEqual(set(self.modes), {"probe"})

        # Verify deploy passes the exact same owner, executable, arguments and root.
        self.env["GITHUB_EVENT_NAME"] = "issue_comment"
        self.approval = event("write", self.op, {})
        self.state = "CONFLICT"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_TASK_CONFLICT")
        self.assertEqual(self.captured_task_envs[-1], probe_env)

    def test_task_probe_reports_active_upgrade_stage_without_start_pending(self):
        self.probe_state = "TASK_INSTANCE_PRESENT"
        self.state = self.instance
        prior = {**self.intent(self.nonce), "instance": self.instance}
        self.values["Run"] = json.dumps(prior)
        self.publish_health(health="CHROME_OBSERVATION_HOLD", mode=self.runtime._CHROME_HEALTH_ONLY)
        browser = self.mock(hostops, "_supervisor_upgrade_chrome_pin", return_value="PROFILE_LOCK_HOLD")

        receipt = self.dispatch_task_probe()
        self.assertEqual((receipt["status"], receipt["code"]), (
            "OBSERVED", self.active_probe_code("ACTIVE_READ_CHECKS_COMPLETE", "PROFILE_LOCK_HOLD",
                                               "CURRENT_SOURCE_EXACT", custody="ACTIVE_CUSTODY_CHECK_SKIPPED"),
        ))

        self.state = "8c7770e8-3c62-4163-9c9f-d75621d3ca53"
        self.assertEqual(self.dispatch_task_probe()["code"],
                         "TASK_INSTANCE_PRESENT+ACTIVE_TASK_INSTANCE_MISMATCH+RUN_UNCORRELATED+MUTEX_ACTIVE"
                         "+HEALTH_MATCH_LIVE+UPGRADE_ABSENT")
        self.config_read.assert_called_once()

        self.state = self.instance
        self.values["UpgradePending"] = json.dumps({
            "issue": 17, "comment": 1, "start_comment": 1, "run": self.values["Run"],
            "pid": 123, "created": 456, "target": "a" * 64, "chrome": "b" * 64,
        })
        self.assertEqual(self.dispatch_task_probe()["code"],
                         self.active_probe_code("UPGRADE_MATCH_RUN", "PROFILE_LOCK_HOLD", "CURRENT_SOURCE_EXACT",
                                                custody="ACTIVE_CUSTODY_CHECK_SKIPPED", upgrade="UPGRADE_MATCH_RUN"))

        self.probe_state = "TASK_BUSY"
        receipt = self.dispatch_task_probe()
        self.assertEqual((receipt["status"], receipt["code"]), (
            "HOLD", "TASK_BUSY+ACTIVE_TASK_UNVERIFIED+RUN_UNCORRELATED+MUTEX_ACTIVE"
            "+HEALTH_MATCH_LIVE+UPGRADE_MATCH_RUN",
        ))
        self.assertNotIn("StartPending", self.values)
        self.assertEqual(set(self.modes), {"probe", "inspect"})
        self.assertEqual(browser.call_count, 2)
        self.assert_task_probe_has_no_effects(config_inspected=True)

    def stage_active_project_task_probe(self):
        env, chrome_config = self.setup_legacy_health_only_config()
        self.config = self.owner[0] / "AI-Commerce/WakeHub/runtime-config.json"
        self.config.parent.mkdir()
        self.env["AI_COMMERCE_WAKEHUB_CONFIG"] = str(self.config)
        self.stage_project_config_observation(env, browser_absent=False)
        self.probe_state = "TASK_INSTANCE_PRESENT"
        self.state = self.instance
        self.values["Run"] = json.dumps({**self.deployment_intent(self.nonce), "instance": self.instance})
        self.publish_health(mode=self.runtime._OPERATIONAL_TICK_V1, health="CHROME_OWNED")
        self.launch_marker = self.mock(acquisition, "_clean_pending_marker", return_value="ABSENT")
        self.autostart_marker = self.mock(acquisition, "_clean_autostart_marker", return_value="ABSENT")
        return env, chrome_config

    def assert_active_task_probe_browser(self, browser, *, stage="ACTIVE_READ_CHECKS_COMPLETE", project_read=False):
        before = dict(self.values)
        receipt = self.dispatch_task_probe()
        code = self.active_probe_code(stage, browser, "CURRENT_SOURCE_EXACT", custody=(
            "ACTIVE_CUSTODY_READ_ONLY" if project_read else "ACTIVE_CUSTODY_CHECK_SKIPPED"))
        if project_read:
            code += "+LP_ABSENT+TP_ABSENT+PS_ABSENT+JL_ABSENT"
        self.assertEqual((receipt["status"], receipt["code"]), (
            "OBSERVED", code,
        ))
        self.assertEqual(self.values, before)
        self.assertEqual(set(self.modes), {"probe", "inspect"})
        self.assert_task_probe_has_no_effects(config_inspected=True)

    def test_task_probe_comment_bound_run_reports_heartbeat_mode_and_hold(self):
        self.stage_active_project_task_probe()
        runtime = self.runtime
        for mode, health, stage in (
            (runtime._CHROME_HEALTH_ONLY, "CHROME_OWNED", "SUPERVISOR_CHROME_HEALTH_ONLY_OBSERVED"),
            (None, "CHROME_OWNED", "ACTIVE_HEALTH_MODE_UNVERIFIED"),
            (runtime._OPERATIONAL_TICK_V1, "CHROME_OBSERVATION_HOLD", "CHROME_OBSERVATION_HOLD"),
        ):
            with self.subTest(stage=stage):
                self.publish_health(health=health, **({"mode": mode} if mode is not None else {}))
                self.assert_active_task_probe_browser("CHROME_OWNED", stage=stage,
                                                      project_read=mode == runtime._OPERATIONAL_TICK_V1)

    def test_task_probe_comment_bound_run_uses_separate_deployment_and_observation_pins(self):
        env, _ = self.stage_active_project_task_probe()
        _, observation_pin = self.read_observe_config(
            self.config, self.workspace, self.owner, lambda: False, protected=True,
        )
        self.assertNotEqual(observation_pin, self.config_pin)
        snapshot = self.runtime.NativeChrome9444.lifecycle_snapshot
        local, session, sid = self.owner
        listener = (("127.0.0.1", env.port, 700),)
        process = (700, str(env.executable), json.dumps(env.command()), session, sid, "2026-11-20T00:00:00Z")
        owned = (*self.owner, env, (listener, (process,)), self.desktop)
        moved_process = (*process[:3], session + 1, *process[4:])
        session_drift = (local, session + 1, sid, env, (listener, (moved_process,)), self.desktop)
        absent = (*self.owner, env, ((), ()), self.desktop)
        unproven = "CHROME_OWNER_UNPROVEN"
        for case, state, provenance, pending, browser in (
            ("healthy", "OWNED", owned, False, "CHROME_OWNED"),
            ("live session drift", "OWNED", session_drift, False, "CHROME_OWNED"),
            ("foreign SID", "OWNED", (*owned[:2], "S-1-5-21-101-202-303-1002", *owned[3:]), False, unproven),
            ("foreign profile", "OWNED", (*owned[:3], replace(env, profile_directory="Other"), *owned[4:]),
             False, unproven),
            ("foreign local root", "OWNED", (local / "foreign", *owned[1:]), False, unproven),
            ("pending marker", "OWNED", owned, True, unproven),
            ("unproven state", "UNPROVEN", absent, False, unproven),
            ("absent", "ABSENT", absent, False, "CHROME_ABSENT"),
            ("absent session drift", "ABSENT", (local, session + 1, *absent[2:]), False, unproven),
            ("absent desktop drift", "ABSENT", (*absent[:5], "e" * 64), False, unproven),
        ):
            with self.subTest(case=case):
                snapshot.reset_mock()
                snapshot.return_value = (state, provenance, pending)
                self.assert_active_task_probe_browser(browser, project_read=True)
                snapshot.assert_called_once_with(hostops=True)

    def create_project_task_probe_journal(self):
        runtime = self.runtime
        path = self.config.with_name("journal.sqlite3")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(f"PRAGMA application_id={runtime._APP_ID}")
            db.execute("PRAGMA user_version=3")
            db.execute(runtime._TABLES["identity"])
            db.execute(runtime._TABLES["events"])
            db.execute("INSERT INTO identity VALUES (1, ?, ?)",
                       (self.owner[2], json.dumps(asdict(self.project_registration))))
            db.execute(runtime._CHROME_TABLE)
            db.execute("INSERT INTO chrome_lifecycle VALUES (1, ?)",
                       (json.dumps({"scope": "1" * 64, "process": None, "launch": None}),))
        return path

    def test_project_active_task_probe_reads_independent_custody_for_both_sources(self):
        self.stage_active_project_task_probe()
        runtime = self.runtime
        path = self.create_project_task_probe_journal()
        snapshot = runtime.NativeChrome9444.lifecycle_snapshot
        reconcile = self.mock(runtime._SupervisorChrome, "_reconcile_chrome")
        stop = self.mock(runtime, "_stop_verified_supervisor")
        self.mock(runtime, "_demand_target", side_effect=runtime.RuntimeHold("PROJECT_CHROME_UNVERIFIED"))
        history = self.mock(hostops, "_verify_prior_supervisor_source", return_value="GIT_HISTORY_REHASHED")
        for prior, launch_marker, task_marker, setup, launch, expected in (
            (False, "ABSENT", "ABSENT", None, "UNKNOWN", "LP_ABSENT+TP_ABSENT+PS_ABSENT+JL_UNKNOWN_EFFECT"),
            (False, "PRESENT", "ABSENT", None, "REQUESTED", "LP_PRESENT+TP_ABSENT+PS_ABSENT+JL_REQUESTED"),
            (False, "ABSENT", "PRESENT", None, "REPORTED", "LP_ABSENT+TP_PRESENT+PS_ABSENT+JL_REPORTED"),
            (False, "ABSENT", "ABSENT", "RESERVED", None, "LP_ABSENT+TP_ABSENT+PS_RESERVED+JL_CLEAR"),
            (False, "ABSENT", "ABSENT", "REQUESTED", "UNKNOWN", "LP_ABSENT+TP_ABSENT+PS_REQUESTED+JL_UNKNOWN_EFFECT"),
            (True, "ABSENT", "ABSENT", None, None, "LP_ABSENT+TP_ABSENT+PS_ABSENT+JL_CLEAR"),
            (True, "PRESENT", "PRESENT", None, "UNKNOWN", "LP_PRESENT+TP_PRESENT+PS_ABSENT+JL_UNKNOWN_EFFECT"),
        ):
            with self.subTest(prior=prior, markers=expected):
                run = json.loads(self.values["Run"])
                run.update(source_sha="2" * 40 if prior else self.sha)
                self.values["Run"] = json.dumps(run)
                self.publish_health(mode=runtime._OPERATIONAL_TICK_V1, source_sha=run["source_sha"], health="CHROME_OWNED")
                self.launch_marker.reset_mock(return_value=True)
                self.launch_marker.return_value = launch_marker
                self.autostart_marker.reset_mock(return_value=True)
                self.autostart_marker.return_value = task_marker
                if setup is None:
                    self.values.pop(runtime._PROJECT_SETUP_START, None)
                else:
                    self.values[runtime._PROJECT_SETUP_START] = json.dumps({"pin": "3" * 64, "phase": setup, "after": 7})
                record = {"scope": "1" * 64, "process": None, "launch": launch}
                if launch == "REQUESTED":
                    record["request"] = {"desktop": "2" * 64, "task": "3" * 64, "after": 7}
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("UPDATE chrome_lifecycle SET record=?", (json.dumps(record),))
                before, values = path.read_bytes(), dict(self.values)
                snapshot.reset_mock()
                self.modes.clear()
                receipt = self.dispatch_task_probe()
                source = "GIT_HISTORY_REHASHED" if prior else "CURRENT_SOURCE_EXACT"
                code = self.active_probe_code("ACTIVE_READ_CHECKS_COMPLETE", "CHROME_OWNED", source,
                                              custody="ACTIVE_CUSTODY_READ_ONLY")
                self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", code + "+" + expected))
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(self.values, values)
                self.assertEqual(self.state, self.instance)
                self.assertEqual(self.modes, ["probe", "inspect"] + (["prove_upgrade"] if prior else []))
                self.assertEqual(self.launch_marker.call_args_list, [call("LaunchPending")] * 2)
                self.assertEqual(self.autostart_marker.call_args_list, [call()] * 2)
                observed = [call(hostops=True)]
                if setup is not None:
                    observed.insert(0, call(hostops=True, require_launch_identity=True, allow_starting=True))
                self.assertEqual(snapshot.call_args_list, observed)

        self.values[runtime._ENROLLMENT_RECEIPT] = "unmatched prior mailbox"
        code = self.dispatch_task_probe()["code"]
        self.assertEqual(code, self.active_probe_code("ACTIVE_ENROLLMENT_UNVERIFIED", "CHROME_OWNED",
                          "GIT_HISTORY_REHASHED", custody="ACTIVE_ENROLLMENT_UNVERIFIED") + "+" + expected)
        self.assertEqual(history.call_count, 3)
        self.values.pop(runtime._ENROLLMENT_RECEIPT)
        with closing(sqlite3.connect(path, timeout=0)) as db:
            db.execute("BEGIN EXCLUSIVE")
            before = self.values.copy()
            self.assertTrue(self.dispatch_task_probe()["code"].endswith(
                "+ACTIVE_CUSTODY_READ_ONLY+LP_PRESENT+TP_PRESENT+PS_ABSENT+JL_UNKNOWN"))
            self.assertEqual(self.values, before)
        self.deploy_config.side_effect = runtime.RuntimeHold("LOCAL_CONFIG_INVALID")
        code = self.dispatch_task_probe()["code"]
        self.assertEqual(code, self.active_probe_code("ACTIVE_CONFIG_UNVERIFIED", "CHROME_CHECK_SKIPPED",
                          "GIT_HISTORY_REHASHED", config="ACTIVE_CONFIG_UNVERIFIED",
                          custody="ACTIVE_CUSTODY_CHECK_SKIPPED"))
        self.assert_task_probe_has_no_effects(config_inspected=True)
        reconcile.assert_not_called()
        stop.assert_not_called()

    def test_project_active_task_probe_suppresses_drift_without_retrying(self):
        self.stage_active_project_task_probe()
        runtime = self.runtime
        path = self.create_project_task_probe_journal()
        observe = runtime.Journal._chrome_launch_observation
        config_before, journal_before, values_before = self.config.read_bytes(), path.read_bytes(), self.values.copy()
        for drift in ("markers", "config", "run"):
            with self.subTest(drift=drift):
                self.config.write_bytes(config_before)
                self.values.clear()
                self.values.update(values_before)
                self.launch_marker.side_effect = ["ABSENT", "PRESENT"] if drift == "markers" else None
                self.autostart_marker.side_effect = OSError("PRIVATE") if drift == "markers" else None

                def change(journal, registration, principal):
                    state = observe(journal, registration, principal)
                    if drift == "config":
                        self.config.write_text(json.dumps({**json.loads(config_before), "chrome_lifecycle": "paused"}),
                                               encoding="utf-8")
                    elif drift == "run":
                        self.values["Run"] += " "
                    else:
                        self.values[runtime._PROJECT_SETUP_START] = json.dumps({"pin": "3" * 64, "phase": "RESERVED",
                                                                               "after": 7})
                    return state

                with patch.object(runtime.Journal, "_chrome_launch_observation", autospec=True, side_effect=change) as read:
                    receipt = self.dispatch_task_probe()
                read.assert_called_once()
                self.assertEqual(receipt["status"], "OBSERVED")
                parts = receipt["code"].split("+")
                if drift == "markers":
                    self.assertEqual(parts[9:], ["ACTIVE_CUSTODY_READ_ONLY", "LP_UNKNOWN", "TP_UNKNOWN", "PS_UNKNOWN",
                                                 "JL_CLEAR"])
                else:
                    self.assertEqual(parts[1], "ACTIVE_READ_STATE_CHANGED")
                    self.assertEqual((len(parts), parts[9]), (10, "ACTIVE_CUSTODY_CHECK_SKIPPED"))
                self.assertEqual(path.read_bytes(), journal_before)
        self.assert_task_probe_has_no_effects(config_inspected=True)

    def test_project_active_task_probe_code_accepts_only_bounded_positional_enums(self):
        browser = max(hostops._SUPERVISOR_BROWSER_RESULTS - {"LOCAL_CONFIG_CHANGED"}, key=len)
        code = self.active_probe_code("ACTIVE_READ_CHECKS_COMPLETE", browser, "CURRENT_SOURCE_EXACT",
                                      health=max(hostops._SUPERVISOR_PENDING_HEALTH_CODES, key=len),
                                      custody="ACTIVE_CUSTODY_READ_ONLY") + "+LP_PRESENT+TP_PRESENT+PS_REQUESTED+JL_UNKNOWN_EFFECT"
        self.assertLessEqual(len(code.encode("ascii")), 512)
        self.assertTrue(hostops._is_valid_supervisor_task_probe_code(code))
        for rejected in (
            code.replace("+LP_PRESENT+TP_PRESENT", "+TP_PRESENT+LP_PRESENT"), code.replace("+TP_PRESENT", ""),
            code.replace("JL_UNKNOWN_EFFECT", "JL_PRIVATE"), code.replace("RUN_MATCH", "RUN_ABSENT"),
            code.replace("TASK_INSTANCE_PRESENT", "TASK_READY"), code.replace("CURRENT_SOURCE_EXACT", "ACTIVE_SOURCE_CHECK_SKIPPED"),
            code.replace("ACTIVE_CUSTODY_READ_ONLY", "ACTIVE_CUSTODY_CLEAR"), code + "+JL_CLEAR",
            code.replace("ACTIVE_CONFIG_MATCH", "ACTIVE_CONFIG_UNVERIFIED"),
        ):
            self.assertFalse(hostops._is_valid_supervisor_task_probe_code(rejected), rejected)

    def test_task_probe_comment_bound_run_detects_runtime_and_chrome_config_drift(self):
        env, chrome_config = self.stage_active_project_task_probe()
        snapshot = self.runtime.NativeChrome9444.lifecycle_snapshot
        runtime_before = self.config.read_bytes()
        chrome_before = env.config_path.read_bytes()
        changed_runtime = {**json.loads(runtime_before), "chrome_lifecycle": "paused"}
        changed_chrome = {**chrome_config, "allow_launch": not chrome_config["allow_launch"]}
        provenance = (*self.owner, env, ((), ()), self.desktop)

        def change_before_observation(path, root, owner):
            result = self.read_deployment_config(path, root, owner)
            if self.deploy_config.call_count == 1:
                path.write_text(json.dumps(changed_runtime), encoding="utf-8")
            return result

        def change_during_observation(path, config):
            path.write_text(json.dumps(config), encoding="utf-8")
            return "OWNED", provenance, False

        self.deploy_config.reset_mock()
        self.deploy_config.side_effect = change_before_observation
        self.assert_active_task_probe_browser("LOCAL_CONFIG_CHANGED")
        self.assertEqual(self.deploy_config.call_count, 2)
        snapshot.assert_not_called()

        self.deploy_config.side_effect = self.read_deployment_config
        for path, changed in ((self.config, changed_runtime), (env.config_path, changed_chrome)):
            with self.subTest(path=path):
                self.config.write_bytes(runtime_before)
                env.config_path.write_bytes(chrome_before)
                self.deploy_config.reset_mock()
                snapshot.reset_mock()
                snapshot.side_effect = lambda **_: change_during_observation(path, changed)
                self.assert_active_task_probe_browser("LOCAL_CONFIG_CHANGED")
                snapshot.assert_called_once_with(hostops=True)
                self.assertEqual(self.deploy_config.call_count, 3)
                pin, _ = self.read_deployment_config(self.config, self.workspace, self.owner)
                self.assertEqual(pin == self.config_pin, path == env.config_path)

    def test_task_probe_observation_only_legacy_run_detects_real_pin_drift(self):
        runtime = self.runtime
        env, _ = self.setup_legacy_health_only_config()
        self.env["AI_COMMERCE_WAKEHUB_CONFIG"] = str(self.config)
        self.mock(acquisition, "_read_pinned_legacy_json", side_effect=lambda path, *_: json.loads(path.read_bytes()))
        self.config_read.side_effect = self.read_observe_config
        self.probe_state = "TASK_INSTANCE_PRESENT"
        self.state = self.instance
        self.values["Run"] = json.dumps({**self.intent(self.nonce), "instance": self.instance})
        self.publish_health(mode=runtime._CHROME_HEALTH_ONLY)
        owned = ("OWNED", (*self.owner, env, ((), ()), self.desktop), False)
        snapshot = self.mock(runtime.NativeChrome9444, "lifecycle_snapshot", return_value=owned)
        self.assert_active_task_probe_browser("CHROME_OWNED")
        snapshot.assert_called_once_with(hostops=True)

        canonical = self.owner[0] / "AI-Commerce" / runtime._RUNTIME_CONFIG_LOCATIONS[0]
        canonical.parent.mkdir(parents=True, exist_ok=True)

        def install_canonical_during_observation(**_):
            canonical.touch()
            return owned

        snapshot.reset_mock()
        snapshot.side_effect = install_canonical_during_observation
        self.assert_active_task_probe_browser("LOCAL_CONFIG_CHANGED")
        snapshot.assert_called_once_with(hostops=True)
        self.deploy_config.assert_not_called()

    def test_task_probe_reports_source_failures_alongside_browser_hold(self):
        self.probe_state = "TASK_INSTANCE_PRESENT"
        self.state = self.instance
        browser = self.mock(hostops, "_supervisor_upgrade_chrome_pin", return_value="PROFILE_LOCK_HOLD")
        task_run = hostops.subprocess.run
        git_run = Mock()
        self.mock(hostops.subprocess, "run", side_effect=lambda argv, **kwargs: (
            git_run(argv, **kwargs) if argv[0] == "git" else task_run(argv, **kwargs)
        ))

        def check(stage, *, custody="ACTIVE_CUSTODY_CLEAR"):
            before = dict(self.values)
            receipt = self.dispatch_task_probe()
            self.assertEqual((receipt["status"], receipt["code"]), (
                "OBSERVED", self.active_probe_code(stage, "PROFILE_LOCK_HOLD", stage, custody=custody),
            ))
            self.assertEqual(self.values, before)

        wrong_digest = "1" * 64
        intent = {**self.intent(self.nonce), "instance": self.instance, "source_digest": wrong_digest}
        self.values["Run"] = json.dumps(intent)
        self.publish_health(source_digest=wrong_digest, health="CHROME_OWNED")
        check("ACTIVE_SOURCE_CURRENT_DIGEST_MISMATCH", custody="ACTIVE_CUSTODY_CHECK_SKIPPED")
        git_run.assert_not_called()

        prior = "2" * 40
        self.values["Run"] = json.dumps({**intent, "source_sha": prior})
        self.publish_health(source_sha=prior, source_digest=wrong_digest, health="ENROLLMENT_PROFILE_LOCK_UNPROVEN",
                            mode=self.runtime._CHROME_HEALTH_ONLY)
        oid = b"3" * 40

        def output(stdout):
            return subprocess.CompletedProcess([], 0, stdout=stdout)

        prior_reads = [output(prior.encode() + b"\n"), output(b""),
                       output(b"100644 blob " + oid + b"\tsrc/ai_commerce/wakehub_runtime/runner.py\0")]
        self.publish_health(mode=self.runtime._OPERATIONAL_TICK_V1, source_sha=prior,
                            source_digest=wrong_digest, health="CHROME_OWNED")
        for batch, stage in (
            (subprocess.TimeoutExpired("PRIVATE", 15), "ACTIVE_SOURCE_BATCH_TIMEOUT"),
            (FileNotFoundError("PRIVATE"), "ACTIVE_SOURCE_BATCH_UNAVAILABLE"),
            (output(oid + b" missing\n"), "ACTIVE_SOURCE_BATCH_OBJECT_MISSING"),
            (output(oid + b" blob 10\nshort"), "ACTIVE_SOURCE_BATCH_TRUNCATED"),
            (output(oid + b" blob not-a-size\n"), "ACTIVE_SOURCE_BATCH_INVALID"),
        ):
            with self.subTest(stage=stage):
                git_run.side_effect = [*prior_reads, batch]
                check(stage)

        self.assertEqual(browser.call_count, 6)
        self.publish_health(mode=self.runtime._CHROME_HEALTH_ONLY, source_sha=prior,
                            source_digest=wrong_digest, health="ENROLLMENT_PROFILE_LOCK_UNPROVEN")
        git_run.side_effect = [*prior_reads[:2], subprocess.TimeoutExpired("PRIVATE", 15)]
        check("ACTIVE_SOURCE_RUNNER_TIMEOUT")
        self.assertFalse(hostops._is_valid_supervisor_task_probe_code(
            "TASK_INSTANCE_PRESENT+ACTIVE_SOURCE_BATCH_PRIVATE+RUN_MATCH+MUTEX_ACTIVE+HEALTH_MATCH_LIVE+UPGRADE_ABSENT",
        ))
        self.assert_task_probe_has_no_effects(config_inspected=True)

    def test_task_probe_reports_pending_intent_states_and_preflight_holds(self):
        self.values["StartPending"] = json.dumps(self.intent(self.nonce))
        for task_code, expected_verdict, expected_hist, expected_log in (
            ("TASK_READY", "UNKNOWN_NO_GUID_WEAK_EVIDENCE", "HIST_NEVER_RAN", "LOG_EMPTY"),
            ("TASK_INSTANCE_PRESENT", "STARTUP_HEALTH_MISSING", "HIST_NEVER_RAN", "LOG_EMPTY"),
            ("TASK_MISSING", "UNKNOWN_TASK_DRIFT", "HIST_NA", "LOG_NA"),
            ("TASK_DACL_SEMANTIC_MISMATCH", "UNKNOWN_TASK_DRIFT", "HIST_NA", "LOG_NA"),
        ):
            with self.subTest(pending="present", task_code=task_code):
                self.probe_state = task_code
                receipt = self.dispatch_task_probe()
                self.assertEqual(
                    (receipt["status"], receipt["code"]),
                    ("HOLD", "+".join((
                        "PENDING_INTENT_PRESENT", expected_verdict, task_code,
                        "PEND_NO_GUID_SAME_SRC", "MUTEX_INACTIVE", "HEALTH_ABSENT",
                        "RUN_ABSENT", expected_hist, expected_log,
                    ))),
                )
                self.assertNotIn(self.nonce, json.dumps(receipt))

        self.values.clear()
        self.probe_pending_state = None
        for task_code, error in (
            ("TASK_READY", self.runtime.RuntimeHold("SUPERVISOR_EVIDENCE_INVALID")),
            ("TASK_MISSING", OSError("PRIVATE reg error")),
        ):
            def read_with_pending_error(name):
                if name == "StartPending":
                    raise error
                return self.values.get(name)

            with self.subTest(task_code=task_code), patch.object(
                self.runtime, "_supervisor_deployment_value", side_effect=read_with_pending_error,
            ):
                self.probe_state = task_code
                receipt = self.dispatch_task_probe()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "PENDING_INTENT_UNKNOWN_" + task_code))
        pending_reads = iter((None, json.dumps(self.intent(self.nonce))))
        with patch.object(self.runtime, "_supervisor_deployment_value", side_effect=(
            lambda name: next(pending_reads) if name == "StartPending" else self.values.get(name)
        )):
            self.probe_state = "TASK_READY"
            receipt = self.dispatch_task_probe()
            self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "PENDING_INTENT_CHANGED"))

        hostops._persistent_clean_source.side_effect = OSError("PRIVATE checkout")
        self.assertEqual(self.dispatch_task_probe()["code"], "SOURCE_CUSTODY_UNVERIFIED")
        hostops._persistent_clean_source.side_effect = [self.source, "f" * 64]
        self.assertEqual(self.dispatch_task_probe()["code"], "SOURCE_CUSTODY_UNVERIFIED")
        hostops._persistent_clean_source.side_effect = None
        self.owner_session.side_effect = self.runtime.RuntimeHold("WINDOWS_INTERACTIVE_REQUIRED")
        self.assertEqual(self.dispatch_task_probe()["code"], "WINDOWS_INTERACTIVE_REQUIRED")
        self.owner_session.side_effect = [(self.owner, self.desktop), (self.owner, "f" * 64)]
        self.assertEqual(self.dispatch_task_probe()["code"], "WINDOWS_OWNER_CONTEXT_UNVERIFIED")
        self.owner_session.side_effect = None
        self.assert_task_probe_has_no_effects(pending_inspected=True)

    def test_task_probe_pending_original_ready_with_and_without_guid(self):
        prior_intent = {**self.intent(self.nonce), "source_sha": "1" * 40, "source_digest": "2" * 64}
        cases = (
            ("with_guid_exit_2", {**prior_intent, "instance": self.instance},
             "TASK_READY+HIST_EXIT_2+LOG_EXIT_2",
             "TASK_EXITED_NO_HEALTH", "PEND_WITH_GUID_PRIOR_SRC", "HIST_EXIT_2", "LOG_EXIT_2", self.instance),
            ("with_guid_action_start_failed", {**prior_intent, "instance": self.instance},
             "TASK_READY+HIST_ERR_FILE_NOT_FOUND+LOG_ACTION_START_FAILED",
             "ACTION_START_FAILED", "PEND_WITH_GUID_PRIOR_SRC", "HIST_ERR_FILE_NOT_FOUND", "LOG_ACTION_START_FAILED", self.instance),
            ("with_guid_log_denied", {**prior_intent, "instance": self.instance},
             "TASK_READY+HIST_EXIT_2+LOG_DENIED",
             "RUNEX_RETURNED_EXIT_UNPROVEN", "PEND_WITH_GUID_PRIOR_SRC", "HIST_EXIT_2", "LOG_DENIED", self.instance),
            ("with_guid_log_no_match", {**prior_intent, "instance": self.instance},
             "TASK_READY+HIST_EXIT_1+LOG_NO_MATCH",
             "RUNEX_RETURNED_EXIT_UNPROVEN", "PEND_WITH_GUID_PRIOR_SRC", "HIST_EXIT_1", "LOG_NO_MATCH", self.instance),
            ("with_guid_log_empty", {**prior_intent, "instance": self.instance},
             "TASK_READY+HIST_NEVER_RAN+LOG_EMPTY",
             "RUNEX_RETURNED_EXIT_UNPROVEN", "PEND_WITH_GUID_PRIOR_SRC", "HIST_NEVER_RAN", "LOG_EMPTY", self.instance),
            ("with_guid_log_started_no_exit", {**prior_intent, "instance": self.instance},
             "TASK_READY+HIST_RUNNING+LOG_STARTED_NO_EXIT",
             "RUNEX_RETURNED_EXIT_UNPROVEN", "PEND_WITH_GUID_PRIOR_SRC", "HIST_RUNNING", "LOG_STARTED_NO_EXIT", self.instance),
            ("with_guid_hist_unavailable", {**prior_intent, "instance": self.instance},
             "TASK_READY+HIST_UNAVAILABLE+LOG_UNAVAILABLE",
             "RUNEX_RETURNED_EXIT_UNPROVEN", "PEND_WITH_GUID_PRIOR_SRC", "HIST_UNAVAILABLE", "LOG_UNAVAILABLE", self.instance),
            ("no_guid_never_ran_empty_log_weak_history", prior_intent,
             "TASK_READY+HIST_NEVER_RAN+LOG_EMPTY",
             "UNKNOWN_NO_GUID_WEAK_EVIDENCE", "PEND_NO_GUID_PRIOR_SRC", "HIST_NEVER_RAN", "LOG_EMPTY", ""),
            ("no_guid_never_ran_log_denied", prior_intent,
             "TASK_READY+HIST_NEVER_RAN+LOG_DENIED",
             "UNKNOWN_NO_GUID_LOG_UNAVAILABLE", "PEND_NO_GUID_PRIOR_SRC", "HIST_NEVER_RAN", "LOG_DENIED", ""),
            ("no_guid_historic_uncorrelated", prior_intent,
             "TASK_READY+HIST_EXIT_2+LOG_UNCORRELATED_NO_GUID",
             "UNKNOWN_NO_GUID_UNCORRELATED", "PEND_NO_GUID_PRIOR_SRC", "HIST_EXIT_2", "LOG_UNCORRELATED_NO_GUID", ""),
            ("no_guid_hist_unavailable", prior_intent,
             "TASK_READY+HIST_UNAVAILABLE+LOG_UNAVAILABLE",
             "UNKNOWN_EVIDENCE_UNAVAILABLE", "PEND_NO_GUID_PRIOR_SRC", "HIST_UNAVAILABLE", "LOG_UNAVAILABLE", ""),
        )
        for name, record, native_out, verdict, shape, hist, log_code, want_guid in cases:
            with self.subTest(name=name):
                raw_pending = json.dumps(record)
                self.values.clear()
                self.values["StartPending"] = raw_pending
                self.captured_pending_guids.clear()
                self.probe_pending_state = native_out
                receipt = self.dispatch_task_probe()
                self.assertEqual(receipt["status"], "HOLD")
                self.assertEqual(receipt["code"], "+".join((
                    "PENDING_INTENT_PRESENT", verdict, "TASK_READY", shape,
                    "MUTEX_INACTIVE", "HEALTH_ABSENT", "RUN_ABSENT", hist, log_code,
                )))
                self.assertEqual(self.captured_pending_guids, [want_guid])
                self.assertEqual(self.values, {"StartPending": raw_pending})
                public = json.dumps(receipt)
                for secret in (self.instance, self.nonce, prior_intent["source_sha"], prior_intent["source_digest"]):
                    self.assertNotIn(secret, public)

        # Invalid native probe_pending responses fail closed without leaking raw output.
        for bad in ("TASK_READY", "TASK_READY+HIST_EXIT_2", "TASK_READY+HIST_EXIT_2+PRIVATE_LOG",
                    f"{self.instance}+HIST_EXIT_0+LOG_EXIT_0"):
            with self.subTest(bad=bad):
                self.probe_pending_state = bad
                receipt = self.dispatch_task_probe()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "SUPERVISOR_RUNTIME_UNAVAILABLE"))
                self.assertNotIn("PRIVATE", json.dumps(receipt))
                self.assertNotIn(self.instance, json.dumps(receipt))
        self.assert_task_probe_has_no_effects(pending_inspected=True)

    def test_task_probe_pending_malformed_identity_drift_and_mutation_detection(self):
        base = self.intent(self.nonce)
        self.probe_pending_state = "TASK_READY+HIST_EXIT_2+LOG_UNCORRELATED_NO_GUID"
        malformed_cases = (
            "{not-json",
            '{"nonce":"' + self.nonce + '","nonce":"' + self.nonce + '"}',
            "[]",
            json.dumps({k: v for k, v in base.items() if k != "nonce"}),
            json.dumps({**base, "extra": "PRIVATE"}),
            json.dumps({**base, "nonce": "BAD"}),
            json.dumps({**base, "instance": "not-a-guid"}),
            json.dumps({**base, "session": True}),
            json.dumps({**base, "config": "C:\\bad\npath"}),
        )
        for raw in malformed_cases:
            with self.subTest(raw=raw[:24]):
                self.values.clear()
                self.values["StartPending"] = raw
                self.publish_health(nonce=self.nonce)
                self.active.return_value = False
                self.values["Run"] = json.dumps({**base, "instance": self.instance})
                receipt = self.dispatch_task_probe()
                self.assertEqual(receipt["status"], "HOLD")
                self.assertEqual(receipt["code"], "+".join((
                    "PENDING_INTENT_PRESENT", "UNKNOWN_PENDING_MALFORMED", "TASK_READY",
                    "PEND_MALFORMED", "MUTEX_INACTIVE", "HEALTH_UNCORRELATED",
                    "RUN_UNCORRELATED", "HIST_EXIT_2", "LOG_NA",
                )))
                self.assertEqual(self.values["StartPending"], raw)

        # Owner SID drift never correlates Health/Run/Log to the current owner.
        self.values.clear()
        self.values["StartPending"] = json.dumps({**base, "sid": "S-1-5-21-9-9-9-9999", "instance": self.instance})
        self.publish_health(nonce=self.nonce)
        self.active.return_value = False
        receipt = self.dispatch_task_probe()
        self.assertEqual(receipt["code"], "+".join((
            "PENDING_INTENT_PRESENT", "UNKNOWN_OWNER_DRIFT", "TASK_READY",
            "PEND_OWNER_DRIFT", "MUTEX_INACTIVE", "HEALTH_UNCORRELATED",
            "RUN_ABSENT", "HIST_EXIT_2", "LOG_NA",
        )))

        # Session/desktop drift is surfaced explicitly while still inspecting history/log.
        self.values.clear()
        self.values["StartPending"] = json.dumps({**base, "desktop": "9" * 64, "instance": self.instance})
        self.probe_pending_state = "TASK_READY+HIST_EXIT_2+LOG_EXIT_2"
        receipt = self.dispatch_task_probe()
        self.assertEqual(receipt["code"], "+".join((
            "PENDING_INTENT_PRESENT", "TASK_EXITED_NO_HEALTH", "TASK_READY",
            "PEND_WITH_GUID_SESSION_DRIFT", "MUTEX_INACTIVE", "HEALTH_ABSENT",
            "RUN_ABSENT", "HIST_EXIT_2", "LOG_EXIT_2",
        )))

        # Exact StartPending value change between before and after (e.g. GUID added) yields PENDING_INTENT_CHANGED.
        before_raw = json.dumps(base)
        after_raw = json.dumps({**base, "instance": self.instance})
        reads = {"StartPending": iter([before_raw, after_raw])}

        def changing_reg(name):
            if name == "StartPending":
                return next(reads[name])
            return None

        with patch.object(self.runtime, "_supervisor_deployment_value", side_effect=changing_reg):
            receipt = self.dispatch_task_probe()
            self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "PENDING_INTENT_CHANGED"))

        # Expected registration drift mid-probe fails closed.
        self.values.clear()
        self.values["StartPending"] = after_raw
        with patch.object(hostops, "_supervisor_expected_registration",
                          side_effect=[(self.executable, "args-1"), (self.executable, "args-2")]):
            receipt = self.dispatch_task_probe()
            self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "SUPERVISOR_RUNTIME_UNAVAILABLE"))
        self.assert_task_probe_has_no_effects(pending_inspected=True)

    def test_task_probe_pending_health_run_mutex_and_instance_matrix(self):
        with_guid = {**self.intent(self.nonce), "instance": self.instance}
        no_guid = self.intent(self.nonce)

        # 1. Matching live health + matching running instance + active mutex -> ACTIVE_HEALTH_UNRESOLVED.
        self.values.clear()
        self.values["StartPending"] = json.dumps(with_guid)
        self.publish_health(nonce=self.nonce, health="CHROME_OWNED")
        self.values["Run"] = json.dumps(with_guid)
        self.probe_pending_state = "TASK_INSTANCE_MATCH+HIST_RUNNING+LOG_STARTED_NO_EXIT"
        receipt = self.dispatch_task_probe()
        self.assertEqual(receipt["code"], "+".join((
            "PENDING_INTENT_PRESENT", "ACTIVE_HEALTH_UNRESOLVED", "TASK_INSTANCE_MATCH",
            "PEND_WITH_GUID_SAME_SRC", "MUTEX_ACTIVE", "HEALTH_MATCH_LIVE",
            "RUN_MATCH", "HIST_RUNNING", "LOG_STARTED_NO_EXIT",
        )))
        self.live_process.assert_called_with(123, self.executable, self.owner)

        # 2. NO_GUID + running instance + matching live health -> ACTIVE_HEALTH_UNRESOLVED.
        self.values.clear()
        self.values["StartPending"] = json.dumps(no_guid)
        self.publish_health(nonce=self.nonce, health="CHROME_ABSENT")
        self.probe_pending_state = "TASK_INSTANCE_PRESENT+HIST_RUNNING+LOG_UNCORRELATED_NO_GUID"
        receipt = self.dispatch_task_probe()
        self.assertEqual(receipt["code"], "+".join((
            "PENDING_INTENT_PRESENT", "ACTIVE_HEALTH_UNRESOLVED", "TASK_INSTANCE_PRESENT",
            "PEND_NO_GUID_SAME_SRC", "MUTEX_ACTIVE", "HEALTH_MATCH_LIVE",
            "RUN_ABSENT", "HIST_RUNNING", "LOG_UNCORRELATED_NO_GUID",
        )))

        # 3. Matching running instance without fresh verified matching health -> STARTUP_HEALTH_MISSING.
        for label, setup_health, want_health, mutex_val in (
            ("absent", lambda: None, "HEALTH_ABSENT", False),
            ("foreign", lambda: self.publish_health(nonce="f" * 32), "HEALTH_FOREIGN", True),
            ("stale", lambda: self.publish_health(nonce=self.nonce, observed_ns=0), "HEALTH_MATCH_STALE", True),
            ("unverified_proc", lambda: self.publish_health(nonce=self.nonce, pid=999), "HEALTH_MATCH_PROCESS_UNVERIFIED", True),
            ("malformed", lambda: self.values.__setitem__("Health", "{bad"), "HEALTH_MALFORMED", False),
        ):
            with self.subTest(startup_missing=label):
                self.values.clear()
                self.values["StartPending"] = json.dumps(with_guid)
                self.active.return_value = False
                setup_health()
                self.active.return_value = mutex_val
                self.probe_pending_state = "TASK_INSTANCE_MATCH+HIST_RUNNING+LOG_STARTED_NO_EXIT"
                receipt = self.dispatch_task_probe()
                self.assertEqual(receipt["code"], "+".join((
                    "PENDING_INTENT_PRESENT", "STARTUP_HEALTH_MISSING", "TASK_INSTANCE_MATCH",
                    "PEND_WITH_GUID_SAME_SRC", "MUTEX_ACTIVE" if mutex_val else "MUTEX_INACTIVE",
                    want_health, "RUN_ABSENT", "HIST_RUNNING", "LOG_STARTED_NO_EXIT",
                )))

        # 4. Active/conflicting states when task is READY or another instance/busy -> ACTIVE_UNRESOLVED.
        for label, probe_out, setup_state, want_mutex, want_health, want_run in (
            ("other_instance", "TASK_INSTANCE_OTHER+HIST_RUNNING+LOG_NO_MATCH",
             lambda: self.active.__setattr__("return_value", True), "MUTEX_ACTIVE", "HEALTH_ABSENT", "RUN_ABSENT"),
            ("busy", "TASK_BUSY+HIST_QUEUED+LOG_NO_MATCH",
             lambda: self.active.__setattr__("return_value", False), "MUTEX_INACTIVE", "HEALTH_ABSENT", "RUN_ABSENT"),
            ("ready_mutex_active", "TASK_READY+HIST_EXIT_0+LOG_NO_MATCH",
             lambda: self.active.__setattr__("return_value", True), "MUTEX_ACTIVE", "HEALTH_ABSENT", "RUN_ABSENT"),
            ("ready_stale_health", "TASK_READY+HIST_EXIT_0+LOG_NO_MATCH",
             lambda: (self.publish_health(nonce=self.nonce, observed_ns=0),
                      self.active.__setattr__("return_value", False)),
             "MUTEX_INACTIVE", "HEALTH_MATCH_STALE", "RUN_ABSENT"),
            ("ready_run_match", "TASK_READY+HIST_EXIT_0+LOG_NO_MATCH",
             lambda: (self.values.__setitem__("Run", json.dumps(with_guid)),
                      self.active.__setattr__("return_value", False)),
             "MUTEX_INACTIVE", "HEALTH_ABSENT", "RUN_MATCH"),
        ):
            with self.subTest(unresolved=label):
                self.values.clear()
                self.values["StartPending"] = json.dumps(with_guid)
                self.active.return_value = False
                setup_state()
                self.probe_pending_state = probe_out
                receipt = self.dispatch_task_probe()
                parts = receipt["code"].split("+")
                self.assertEqual(parts[1], "ACTIVE_UNRESOLVED")
                self.assertEqual((parts[4], parts[5], parts[6]), (want_mutex, want_health, want_run))

        # 5. Process verifier failures (permission/API/owner/session RuntimeHold) and PID reuse
        #    (creation mismatch) map to HEALTH_MATCH_PROCESS_UNVERIFIED and NEVER infer death.
        verifier_failures = (
            ("runtime_hold_owner_session_or_api",
             self.runtime.RuntimeHold("SUPERVISOR_PROCESS_UNVERIFIED")),
            ("permission_error", PermissionError("PRIVATE access denied")),
            ("os_api_error", OSError("PRIVATE OpenProcess failed")),
            ("pid_reuse_creation_mismatch", lambda pid, *_: 999),
            ("non_int_creation_bool", lambda pid, *_: True),
        )
        for label, effect in verifier_failures:
            for shape_name, pending_rec, shape_code, probe_out, want_hist, want_log in (
                ("no_guid_uncorrelated", no_guid, "PEND_NO_GUID_SAME_SRC",
                 "TASK_READY+HIST_EXIT_2+LOG_UNCORRELATED_NO_GUID", "HIST_EXIT_2", "LOG_UNCORRELATED_NO_GUID"),
                ("no_guid_weak_history", no_guid, "PEND_NO_GUID_SAME_SRC",
                 "TASK_READY+HIST_NEVER_RAN+LOG_EMPTY", "HIST_NEVER_RAN", "LOG_EMPTY"),
                ("with_guid_no_match", with_guid, "PEND_WITH_GUID_SAME_SRC",
                 "TASK_READY+HIST_EXIT_2+LOG_NO_MATCH", "HIST_EXIT_2", "LOG_NO_MATCH"),
                ("with_guid_exact_terminal_contradicts_unverified_proc", with_guid, "PEND_WITH_GUID_SAME_SRC",
                 "TASK_READY+HIST_EXIT_2+LOG_EXIT_2", "HIST_EXIT_2", "LOG_EXIT_2"),
                ("with_guid_start_failed_contradicts_matching_health", with_guid, "PEND_WITH_GUID_SAME_SRC",
                 "TASK_READY+HIST_ERR_FILE_NOT_FOUND+LOG_ACTION_START_FAILED", "HIST_ERR_FILE_NOT_FOUND", "LOG_ACTION_START_FAILED"),
            ):
                with self.subTest(verifier=label, shape=shape_name):
                    self.values.clear()
                    self.values["StartPending"] = json.dumps(pending_rec)
                    self.publish_health(nonce=self.nonce, pid=123, created=456)
                    self.active.return_value = False
                    self.values["Run"] = json.dumps({
                        **self.intent("1" * 32), "instance": "baada257-28df-48ab-8af9-c61e1d86d41a",
                    })
                    self.probe_pending_state = probe_out
                    with patch.object(self.runtime, "_supervisor_process", side_effect=effect):
                        receipt = self.dispatch_task_probe()
                    self.assertEqual(receipt["status"], "HOLD")
                    self.assertEqual(receipt["code"], "+".join((
                        "PENDING_INTENT_PRESENT", "UNKNOWN_EVIDENCE_UNAVAILABLE", "TASK_READY",
                        shape_code, "MUTEX_INACTIVE", "HEALTH_MATCH_PROCESS_UNVERIFIED",
                        "RUN_PRIOR", want_hist, want_log,
                    )))

        # 5b. Malformed health (including unhashable list/dict health enums) and malformed Run
        #     fail safely to HEALTH_MALFORMED/RUN_MALFORMED and UNKNOWN_EVIDENCE_UNAVAILABLE.
        malformed_health_payloads = (
            ("unhashable_list", json.dumps({**json.loads(self.values["Health"]), "health": ["CHROME_OWNED"]})),
            ("unhashable_dict", json.dumps({**json.loads(self.values["Health"]), "health": {"k": "v"}})),
            ("non_string_int", json.dumps({**json.loads(self.values["Health"]), "health": 1})),
            ("non_string_bool", json.dumps({**json.loads(self.values["Health"]), "health": True})),
            ("non_string_null", json.dumps({**json.loads(self.values["Health"]), "health": None})),
            ("unknown_enum", json.dumps({**json.loads(self.values["Health"]), "health": "PRIVATE_STATE"})),
            ("invalid_json", "{not-json"),
        )
        for label, bad_health_raw in malformed_health_payloads:
            with self.subTest(malformed_health=label):
                self.values.clear()
                self.values["StartPending"] = json.dumps(with_guid)
                self.values["Health"] = bad_health_raw
                self.active.return_value = False
                self.probe_pending_state = "TASK_READY+HIST_EXIT_2+LOG_EXIT_2"
                receipt = self.dispatch_task_probe()
                self.assertEqual(receipt["status"], "HOLD")
                self.assertEqual(receipt["code"], "+".join((
                    "PENDING_INTENT_PRESENT", "UNKNOWN_EVIDENCE_UNAVAILABLE", "TASK_READY",
                    "PEND_WITH_GUID_SAME_SRC", "MUTEX_INACTIVE", "HEALTH_MALFORMED",
                    "RUN_ABSENT", "HIST_EXIT_2", "LOG_EXIT_2",
                )))

        self.values.clear()
        self.values["StartPending"] = json.dumps(with_guid)
        self.values["Run"] = "{malformed-run"
        self.active.return_value = False
        self.probe_pending_state = "TASK_READY+HIST_EXIT_2+LOG_EXIT_2"
        receipt = self.dispatch_task_probe()
        self.assertEqual(receipt["status"], "HOLD")
        self.assertEqual(receipt["code"], "+".join((
            "PENDING_INTENT_PRESENT", "UNKNOWN_EVIDENCE_UNAVAILABLE", "TASK_READY",
            "PEND_WITH_GUID_SAME_SRC", "MUTEX_INACTIVE", "HEALTH_ABSENT",
            "RUN_MALFORMED", "HIST_EXIT_2", "LOG_EXIT_2",
        )))

        # Retired overly-strong / dead-inference codes are rejected by the validator.
        for rejected in (
            "PENDING_INTENT_PRESENT+TASK_EXITED_NO_HEALTH+TASK_READY+PEND_NO_GUID_SAME_SRC+MUTEX_INACTIVE+HEALTH_MATCH_DEAD+RUN_ABSENT+HIST_EXIT_2+LOG_UNCORRELATED_NO_GUID",
            "PENDING_INTENT_PRESENT+ACTION_NOT_ATTEMPTED_EVIDENCE+TASK_READY+PEND_NO_GUID_SAME_SRC+MUTEX_INACTIVE+HEALTH_ABSENT+RUN_ABSENT+HIST_NEVER_RAN+LOG_EMPTY",
            "PENDING_INTENT_PRESENT+RUNEX_RETURNED_EXITED_UNCORRELATED+TASK_READY+PEND_WITH_GUID_SAME_SRC+MUTEX_INACTIVE+HEALTH_ABSENT+RUN_ABSENT+HIST_EXIT_2+LOG_NO_MATCH",
        ):
            self.assertFalse(hostops._is_valid_supervisor_task_probe_code(rejected))

        # 6. Foreign health on READY task with exact-GUID terminal log supports TASK_EXITED_NO_HEALTH.
        self.values.clear()
        self.values["StartPending"] = json.dumps(with_guid)
        self.publish_health(nonce="f" * 32)
        self.active.return_value = False
        self.probe_pending_state = "TASK_READY+HIST_EXIT_2+LOG_EXIT_2"
        receipt = self.dispatch_task_probe()
        self.assertEqual(receipt["code"], "+".join((
            "PENDING_INTENT_PRESENT", "TASK_EXITED_NO_HEALTH", "TASK_READY",
            "PEND_WITH_GUID_SAME_SRC", "MUTEX_INACTIVE", "HEALTH_FOREIGN",
            "RUN_ABSENT", "HIST_EXIT_2", "LOG_EXIT_2",
        )))

        # 7. Unreadable mutex / Health / Run fail closed to UNKNOWN_EVIDENCE_UNAVAILABLE.
        self.values.clear()
        self.values["StartPending"] = json.dumps(with_guid)
        self.probe_pending_state = "TASK_READY+HIST_EXIT_2+LOG_EXIT_2"
        self.active.side_effect = OSError("PRIVATE mutex")
        receipt = self.dispatch_task_probe()
        self.assertEqual(receipt["code"].split("+")[1], "UNKNOWN_EVIDENCE_UNAVAILABLE")
        self.assertEqual(receipt["code"].split("+")[4], "MUTEX_UNKNOWN")
        self.active.side_effect = None
        self.active.return_value = False

        def bad_health(name):
            if name == "Health":
                raise OSError("PRIVATE reg")
            return self.values.get(name)

        with patch.object(self.runtime, "_supervisor_deployment_value", side_effect=bad_health):
            receipt = self.dispatch_task_probe()
            self.assertEqual(receipt["code"].split("+")[1], "UNKNOWN_EVIDENCE_UNAVAILABLE")
            self.assertEqual(receipt["code"].split("+")[5], "HEALTH_UNREADABLE")

        def bad_run(name):
            if name == "Run":
                raise OSError("PRIVATE reg")
            return self.values.get(name)

        with patch.object(self.runtime, "_supervisor_deployment_value", side_effect=bad_run):
            receipt = self.dispatch_task_probe()
            self.assertEqual(receipt["code"].split("+")[1], "UNKNOWN_EVIDENCE_UNAVAILABLE")
            self.assertEqual(receipt["code"].split("+")[6], "RUN_UNREADABLE")
        self.assert_task_probe_has_no_effects(pending_inspected=True)

    def test_supervisor_pending_powershell_history_and_log_correlation_matrix(self):
        """Exercise exact PowerShell history & Operational log correlation helpers offline (no COM/EventLog)."""
        import os
        import shutil

        if os.name != "nt":
            self.skipTest("Windows PowerShell required for pending diagnostic helper matrix")
        shell = shutil.which("pwsh") or shutil.which("pwsh.exe") or shutil.which("powershell.exe")
        if not shell:
            self.skipTest("PowerShell CLI unavailable for offline pending diagnostic matrix")

        self.stack.close()
        harness = hostops._SUPERVISOR_PENDING_DIAGNOSTIC_FUNCTIONS + r"""
$taskPath = '\AI-Commerce-WakeHub-Supervisor'
$otherTask = '\Other-Task'
$target = '8c7770e8-3c62-4163-9c9f-d75621d3ca52'
$historic = '11111111-2222-3333-4444-555555555555'
$recent = [DateTime]::new(2026, 11, 26, 8, 0, 0)
$sentinel = [DateTime]::new(1899, 12, 30, 0, 0, 0)

$histCases = @(
    @{ name = 'never_ran_code'; t = $sentinel; r = 267011; want = 'HIST_NEVER_RAN' },
    @{ name = 'never_ran_zero'; t = $sentinel; r = 0; want = 'HIST_NEVER_RAN' },
    @{ name = 'sentinel_weird'; t = $sentinel; r = 2; want = 'HIST_UNAVAILABLE' },
    @{ name = 'null_result'; t = $recent; r = $null; want = 'HIST_UNAVAILABLE' },
    @{ name = 'bool_result'; t = $recent; r = $true; want = 'HIST_UNAVAILABLE' },
    @{ name = 'str_result'; t = $recent; r = '0'; want = 'HIST_UNAVAILABLE' },
    @{ name = 'null_time'; t = $null; r = 2; want = 'HIST_UNAVAILABLE' },
    @{ name = 'exit_0'; t = $recent; r = 0; want = 'HIST_EXIT_0' },
    @{ name = 'exit_1'; t = $recent; r = 1; want = 'HIST_EXIT_1' },
    @{ name = 'exit_2'; t = $recent; r = 2; want = 'HIST_EXIT_2' },
    @{ name = 'exit_other'; t = $recent; r = 42; want = 'HIST_EXIT_OTHER' },
    @{ name = 'running'; t = $recent; r = 267009; want = 'HIST_RUNNING' },
    @{ name = 'terminated'; t = $recent; r = 267014; want = 'HIST_TERMINATED' },
    @{ name = 'queued'; t = $recent; r = 267045; want = 'HIST_QUEUED' },
    @{ name = 'file_not_found'; t = $recent; r = -2147024894; want = 'HIST_ERR_FILE_NOT_FOUND' },
    @{ name = 'access_denied'; t = $recent; r = -2147024891; want = 'HIST_ERR_ACCESS_DENIED' },
    @{ name = 'dir_invalid'; t = $recent; r = -2147024629; want = 'HIST_ERR_DIR_INVALID' },
    @{ name = 'cancelled_ntstatus'; t = $recent; r = -1073741510; want = 'HIST_ERR_CANCELLED' },
    @{ name = 'err_system'; t = $recent; r = -1073741819; want = 'HIST_ERR_SYSTEM' }
)

function New-Ev($id, $task, $inst, $act, $res) {
    [pscustomobject]@{ Id = $id; TaskName = $task; InstanceId = $inst; ActivityId = $act; ResultCode = $res }
}

$logCases = @(
    @{ name = 'no_guid_empty'; guid = ''; events = @(); want = 'LOG_EMPTY' },
    @{ name = 'no_guid_other_task_only'; guid = ''; events = @(
        (New-Ev 201 $otherTask ('{' + $target + '}') $null '2')
    ); want = 'LOG_EMPTY' },
    @{ name = 'no_guid_historic_event'; guid = ''; events = @(
        (New-Ev 201 $taskPath ('{' + $historic + '}') $null '2')
    ); want = 'LOG_UNCORRELATED_NO_GUID' },
    @{ name = 'no_guid_start_failed_101'; guid = ''; events = @(
        (New-Ev 101 $taskPath '' $null '0x80070005')
    ); want = 'LOG_UNCORRELATED_NO_GUID' },
    @{ name = 'guid_empty_log'; guid = $target; events = @(); want = 'LOG_EMPTY' },
    @{ name = 'guid_unrelated_historic_only'; guid = $target; events = @(
        (New-Ev 201 $taskPath ('{' + $historic + '}') $null '1'),
        (New-Ev 103 $taskPath ('{' + $historic + '}') $null '0x80070002')
    ); want = 'LOG_NO_MATCH' },
    @{ name = 'guid_other_task_same_guid_ignored'; guid = $target; events = @(
        (New-Ev 201 $otherTask ('{' + $target + '}') ([Guid]::Parse($target)) '2')
    ); want = 'LOG_EMPTY' },
    @{ name = 'guid_match_exit_2_ignores_historic_exit_0'; guid = $target; events = @(
        (New-Ev 201 $taskPath ('{' + $historic + '}') $null '0'),
        (New-Ev 201 $taskPath ('{' + $target.ToUpper() + '}') $null '2'),
        (New-Ev 200 $taskPath ('{' + $target + '}') $null $null)
    ); want = 'LOG_EXIT_2' },
    @{ name = 'guid_match_exit_1_hex'; guid = $target; events = @(
        (New-Ev 201 $taskPath ('{' + $target + '}') $null '0x1')
    ); want = 'LOG_EXIT_1' },
    @{ name = 'guid_match_exit_0'; guid = $target; events = @(
        (New-Ev 201 $taskPath ('{' + $target + '}') $null '0')
    ); want = 'LOG_EXIT_0' },
    @{ name = 'guid_match_exit_other'; guid = $target; events = @(
        (New-Ev 201 $taskPath ('{' + $target + '}') $null '99')
    ); want = 'LOG_EXIT_OTHER' },
    @{ name = 'guid_match_err_system'; guid = $target; events = @(
        (New-Ev 201 $taskPath ('{' + $target + '}') $null '0x80070005')
    ); want = 'LOG_ERR_SYSTEM' },
    @{ name = 'guid_match_103_ignores_historic_201'; guid = $target; events = @(
        (New-Ev 201 $taskPath ('{' + $historic + '}') $null '2'),
        (New-Ev 103 $taskPath '' ([Guid]::Parse($target)) '0x80070002')
    ); want = 'LOG_ACTION_START_FAILED' },
    @{ name = 'guid_match_terminated'; guid = $target; events = @(
        (New-Ev 111 $taskPath ('{' + $target + '}') $null $null)
    ); want = 'LOG_TERMINATED' },
    @{ name = 'guid_match_completed_no_201'; guid = $target; events = @(
        (New-Ev 102 $taskPath ('{' + $target + '}') $null $null)
    ); want = 'LOG_COMPLETED' },
    @{ name = 'guid_match_129_via_activity_id'; guid = $target; events = @(
        (New-Ev 129 $taskPath '' ([Guid]::Parse($target)) $null)
    ); want = 'LOG_STARTED_NO_EXIT' }
)

$histOut = foreach ($c in $histCases) {
    [pscustomobject]@{ name = $c.name; want = $c.want; got = (Get-SupervisorHistoryCode $c.t $c.r) }
}
$logOut = foreach ($c in $logCases) {
    [pscustomobject]@{ name = $c.name; want = $c.want; got = (Get-SupervisorOperationalLogCode $c.events $taskPath $c.guid) }
}
[pscustomobject]@{ hist = @($histOut); log = @($logOut) } | ConvertTo-Json -Compress -Depth 4
"""
        completed = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", harness],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr[-3000:])
        payload = json.loads(completed.stdout)
        for row in payload["hist"]:
            with self.subTest(hist=row["name"]):
                self.assertEqual(row["got"], row["want"])
                self.assertIn(row["got"], hostops._SUPERVISOR_PENDING_HISTORY_CODES)
        for row in payload["log"]:
            with self.subTest(log=row["name"]):
                self.assertEqual(row["got"], row["want"])
                self.assertIn(row["got"], hostops._SUPERVISOR_PENDING_LOG_CODES)

    def test_supervisor_task_comparator_matrix_equivalent_and_strict_negatives(self):
        """Exercise the exact shared PowerShell comparator on controlled in-memory fixtures (no COM)."""
        import os
        import shutil

        if os.name != "nt":
            self.skipTest("Windows PowerShell .NET ACL/XmlConvert required for comparator matrix")
        shell = shutil.which("pwsh") or shutil.which("pwsh.exe") or shutil.which("powershell.exe")
        if not shell:
            self.skipTest("PowerShell CLI unavailable for offline comparator matrix")

        # Unpatch setUp mocks so this offline in-memory PowerShell check runs real pwsh.
        self.stack.close()
        harness = hostops._SUPERVISOR_TASK_REGISTRATION_FUNCTIONS + r"""
$sid = 'S-1-5-21-101-202-303-1001'
$otherSid = 'S-1-5-21-999-888-777-1002'
$name = 'AI-Commerce-WakeHub-Supervisor'
$expected = [pscustomobject]@{
    Principal = [pscustomobject]@{ Id = 'WakeHubSupervisorOwner' }
    Actions = [pscustomobject]@{ Context = 'WakeHubSupervisorOwner' }
}
$expectedAction = [pscustomobject]@{
    Path = 'C:\Python311\pythonw.exe'
    Arguments = '-I -B -S -c "import base64;exec(base64.b64decode(''QWJj''))" C:\TOOL\ai-commerce C:\venv\Lib\site-packages $(Arg0)'
    WorkingDirectory = 'C:\TOOL\ai-commerce'
}

function New-FakeTask {
    param(
        [object]$Enabled = $true,
        [object]$Path = '\AI-Commerce-WakeHub-Supervisor',
        [object]$Sddl = ('O:' + $sid + 'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;' + $sid + ')'),
        [bool]$ThrowSd = $false,
        [bool]$NullDefinition = $false,
        [object]$UserId = $sid,
        [object]$GroupId = '',
        [object]$PrincipalId = 'WakeHubSupervisorOwner',
        [object]$LogonType = 3,
        [object]$RunLevel = 0,
        [object]$ActionsContext = 'WakeHubSupervisorOwner',
        [object]$TriggerCount = 0,
        [object]$ActionCount = 1,
        [object]$ActionType = 0,
        [object]$ActionPath = $expectedAction.Path,
        [object]$ActionArguments = $expectedAction.Arguments,
        [object]$ActionCwd = $expectedAction.WorkingDirectory,
        [object]$AllowDemandStart = $true,
        [object]$MultipleInstances = 2,
        [object]$DisallowStartIfOnBatteries = $false,
        [object]$StopIfGoingOnBatteries = $false,
        [object]$ExecutionTimeLimit = 'PT0S',
        [object]$AllowHardTerminate = $true,
        [object]$RestartCount = 0,
        [object]$RestartInterval = '',
        [object]$RunOnlyIfIdle = $false,
        [object]$RunOnlyIfNetworkAvailable = $false,
        [object]$StartWhenAvailable = $false,
        [object]$WakeToRun = $false,
        [object]$DeleteExpiredTaskAfter = '',
        [object]$Hidden = $false,
        [object]$Compatibility = 2,
        [object]$SettingsEnabled = $true,
        [object]$Priority = 7
    )
    $actItem = [pscustomobject]@{
        Type = $ActionType
        Path = $ActionPath
        Arguments = $ActionArguments
        WorkingDirectory = $ActionCwd
    }
    $actions = [pscustomobject]@{
        Context = $ActionsContext
        Count = $ActionCount
    }
    $actions | Add-Member -MemberType ScriptMethod -Name Item -Value { param($idx) if ($idx -eq 1) { return $actItem } return $null }.GetNewClosure()
    $definition = if ($NullDefinition) { $null } else {
        [pscustomobject]@{
            Principal = [pscustomobject]@{
                UserId = $UserId
                GroupId = $GroupId
                Id = $PrincipalId
                LogonType = $LogonType
                RunLevel = $RunLevel
            }
            Triggers = [pscustomobject]@{ Count = $TriggerCount }
            Actions = $actions
            Settings = [pscustomobject]@{
                Enabled = $SettingsEnabled
                AllowDemandStart = $AllowDemandStart
                MultipleInstances = $MultipleInstances
                DisallowStartIfOnBatteries = $DisallowStartIfOnBatteries
                StopIfGoingOnBatteries = $StopIfGoingOnBatteries
                ExecutionTimeLimit = $ExecutionTimeLimit
                AllowHardTerminate = $AllowHardTerminate
                RestartCount = $RestartCount
                RestartInterval = $RestartInterval
                RunOnlyIfIdle = $RunOnlyIfIdle
                RunOnlyIfNetworkAvailable = $RunOnlyIfNetworkAvailable
                StartWhenAvailable = $StartWhenAvailable
                WakeToRun = $WakeToRun
                DeleteExpiredTaskAfter = $DeleteExpiredTaskAfter
                Hidden = $Hidden
                Compatibility = $Compatibility
                Priority = $Priority
            }
        }
    }
    $task = [pscustomobject]@{
        Enabled = $Enabled
        Path = $Path
        Definition = $definition
    }
    $task | Add-Member -MemberType ScriptMethod -Name GetSecurityDescriptor -Value {
        param($info)
        if ($ThrowSd) { throw 'SD read denied' }
        return $Sddl
    }.GetNewClosure()
    return $task
}

$cases = @(
    @{ name = 'canonical_exact'; task = (New-FakeTask); want = 'OK' },
    @{ name = 'equiv_dacl_fa'; task = (New-FakeTask -Sddl ('O:' + $sid + 'D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;' + $sid + ')')); want = 'OK' },
    @{ name = 'equiv_dacl_pai_reordered'; task = (New-FakeTask -Sddl ('O:' + $sid + 'D:PAI(A;;FA;;;BA)(A;;GA;;;SY)(A;;FA;;;' + $sid + ')')); want = 'OK' },
    @{ name = 'equiv_zero_duration_p0d'; task = (New-FakeTask -ExecutionTimeLimit 'P0D'); want = 'OK' },
    @{ name = 'equiv_zero_duration_pt0m'; task = (New-FakeTask -ExecutionTimeLimit 'PT0M'); want = 'OK' },
    @{ name = 'equiv_null_empty_settings'; task = (New-FakeTask -RestartInterval $null -DeleteExpiredTaskAfter $null); want = 'OK' },
    @{ name = 'equiv_compat_v2_4'; task = (New-FakeTask -Compatibility 6); want = 'OK' },
    @{ name = 'ignored_principal_user_alias'; task = (New-FakeTask -UserId 'AzureAD\FixtureOwner' -Priority 4); want = 'OK' },
    @{ name = 'dropped_dup_settings_enabled'; task = (New-FakeTask -SettingsEnabled $false); want = 'OK' },
    @{ name = 'equiv_path_case'; task = (New-FakeTask -ActionPath 'c:\python311\PYTHONW.EXE' -ActionCwd 'c:\tool\AI-COMMERCE'); want = 'OK' },

    @{ name = 'neg_disabled'; task = (New-FakeTask -Enabled $false); want = 'TASK_DISABLED' },
    @{ name = 'neg_path'; task = (New-FakeTask -Path '\Other\AI-Commerce-WakeHub-Supervisor'); want = 'TASK_PATH_MISMATCH' },
    @{ name = 'ignored_sd_throw'; task = (New-FakeTask -ThrowSd $true); want = 'OK' },
    @{ name = 'ignored_sd_invalid'; task = (New-FakeTask -Sddl 'NOT-VALID-SDDL'); want = 'OK' },
    @{ name = 'ignored_owner'; task = (New-FakeTask -Sddl ('O:' + $otherSid + 'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;' + $sid + ')')); want = 'OK' },
    @{ name = 'ignored_dacl_unprotected'; task = (New-FakeTask -Sddl ('O:' + $sid + 'D:(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;' + $sid + ')')); want = 'OK' },
    @{ name = 'ignored_dacl_foreign_trustee'; task = (New-FakeTask -Sddl ('O:' + $sid + 'D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;' + $sid + ')(A;;FR;;;WD)')); want = 'OK' },
    @{ name = 'ignored_dacl_missing_ba'; task = (New-FakeTask -Sddl ('O:' + $sid + 'D:P(A;;FA;;;SY)(A;;FA;;;' + $sid + ')')); want = 'OK' },
    @{ name = 'ignored_dacl_inherited_ace'; task = (New-FakeTask -Sddl ('O:' + $sid + 'D:P(A;ID;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;' + $sid + ')')); want = 'OK' },
    @{ name = 'ignored_dacl_deny_ace'; task = (New-FakeTask -Sddl ('O:' + $sid + 'D:P(D;;GA;;;WD)(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;' + $sid + ')')); want = 'OK' },
    @{ name = 'ignored_dacl_weak_rights'; task = (New-FakeTask -Sddl ('O:' + $sid + 'D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FR;;;' + $sid + ')')); want = 'OK' },
    @{ name = 'ignored_dacl_repr_flags'; task = (New-FakeTask -Sddl ('O:' + $sid + 'D:P(A;OICI;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;' + $sid + ')')); want = 'OK' },
    @{ name = 'ignored_dacl_repr_dup'; task = (New-FakeTask -Sddl ('O:' + $sid + 'D:P(A;;FA;;;SY)(A;;GA;;;SY)(A;;FA;;;BA)(A;;FA;;;' + $sid + ')')); want = 'OK' },
    @{ name = 'ignored_dacl_repr_combined_mask'; task = (New-FakeTask -Sddl ('O:' + $sid + 'D:P(A;;0x101f01ff;;;SY)(A;;FA;;;BA)(A;;FA;;;' + $sid + ')')); want = 'OK' },
    @{ name = 'neg_null_def'; task = (New-FakeTask -NullDefinition $true); want = 'TASK_DEFINITION_UNVERIFIED' },
    @{ name = 'ignored_principal_user_sid'; task = (New-FakeTask -UserId $otherSid); want = 'OK' },
    @{ name = 'neg_principal_group'; task = (New-FakeTask -GroupId 'S-1-5-32-544'); want = 'TASK_PRINCIPAL_GROUP_MISMATCH' },
    @{ name = 'neg_principal_id'; task = (New-FakeTask -PrincipalId 'Author'); want = 'TASK_PRINCIPAL_ID_MISMATCH' },
    @{ name = 'neg_principal_logon'; task = (New-FakeTask -LogonType 2); want = 'TASK_PRINCIPAL_LOGON_MISMATCH' },
    @{ name = 'neg_principal_runlevel'; task = (New-FakeTask -RunLevel 1); want = 'TASK_PRINCIPAL_RUNLEVEL_MISMATCH' },
    @{ name = 'neg_actions_context'; task = (New-FakeTask -ActionsContext 'Author'); want = 'TASK_ACTIONS_CONTEXT_MISMATCH' },
    @{ name = 'neg_triggers'; task = (New-FakeTask -TriggerCount 1); want = 'TASK_TRIGGERS_PRESENT' },
    @{ name = 'neg_action_count'; task = (New-FakeTask -ActionCount 2); want = 'TASK_ACTION_COUNT_MISMATCH' },
    @{ name = 'neg_action_type'; task = (New-FakeTask -ActionType 5); want = 'TASK_ACTION_TYPE_MISMATCH' },
    @{ name = 'neg_action_path'; task = (New-FakeTask -ActionPath 'C:\Windows\System32\cmd.exe'); want = 'TASK_ACTION_PATH_MISMATCH' },
    @{ name = 'neg_action_args_case'; task = (New-FakeTask -ActionArguments ($expectedAction.Arguments.ToLower())); want = 'TASK_ACTION_ARGS_MISMATCH' },
    @{ name = 'neg_action_cwd'; task = (New-FakeTask -ActionCwd 'C:\Other'); want = 'TASK_ACTION_CWD_MISMATCH' },
    @{ name = 'neg_allow_demand'; task = (New-FakeTask -AllowDemandStart $false); want = 'TASK_SETTING_ALLOW_DEMAND_START' },
    @{ name = 'neg_multi_inst'; task = (New-FakeTask -MultipleInstances 0); want = 'TASK_SETTING_MULTIPLE_INSTANCES' },
    @{ name = 'neg_disallow_batt'; task = (New-FakeTask -DisallowStartIfOnBatteries $true); want = 'TASK_SETTING_DISALLOW_ON_BATTERIES' },
    @{ name = 'neg_stop_batt'; task = (New-FakeTask -StopIfGoingOnBatteries $true); want = 'TASK_SETTING_STOP_ON_BATTERIES' },
    @{ name = 'neg_exec_limit_72h'; task = (New-FakeTask -ExecutionTimeLimit 'PT72H'); want = 'TASK_SETTING_EXEC_TIME_LIMIT' },
    @{ name = 'neg_exec_limit_empty'; task = (New-FakeTask -ExecutionTimeLimit ''); want = 'TASK_SETTING_EXEC_TIME_LIMIT' },
    @{ name = 'neg_hard_term'; task = (New-FakeTask -AllowHardTerminate $false); want = 'TASK_SETTING_ALLOW_HARD_TERMINATE' },
    @{ name = 'neg_restart_count'; task = (New-FakeTask -RestartCount 1); want = 'TASK_SETTING_RESTART_COUNT' },
    @{ name = 'neg_restart_interval'; task = (New-FakeTask -RestartInterval 'PT1M'); want = 'TASK_SETTING_RESTART_INTERVAL' },
    @{ name = 'neg_idle'; task = (New-FakeTask -RunOnlyIfIdle $true); want = 'TASK_SETTING_RUN_ONLY_IF_IDLE' },
    @{ name = 'neg_network'; task = (New-FakeTask -RunOnlyIfNetworkAvailable $true); want = 'TASK_SETTING_RUN_ONLY_IF_NETWORK' },
    @{ name = 'neg_start_avail'; task = (New-FakeTask -StartWhenAvailable $true); want = 'TASK_SETTING_START_WHEN_AVAILABLE' },
    @{ name = 'neg_wake'; task = (New-FakeTask -WakeToRun $true); want = 'TASK_SETTING_WAKE_TO_RUN' },
    @{ name = 'neg_delete_exp'; task = (New-FakeTask -DeleteExpiredTaskAfter 'P1D'); want = 'TASK_SETTING_DELETE_EXPIRED' },
    @{ name = 'neg_hidden'; task = (New-FakeTask -Hidden $true); want = 'TASK_SETTING_HIDDEN' },
    @{ name = 'neg_compat_v1'; task = (New-FakeTask -Compatibility 1); want = 'TASK_SETTING_COMPATIBILITY' }
)

$out = foreach ($c in $cases) {
    $got = Get-SupervisorRegistrationStatus $c.task $expected $expectedAction $name
    [pscustomobject]@{ name = $c.name; want = $c.want; got = $got }
}
$out | ConvertTo-Json -Compress
"""
        completed = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", harness],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr[-3000:])
        rows = json.loads(completed.stdout)
        observed_mismatches = set()
        for row in rows:
            with self.subTest(case=row["name"]):
                self.assertEqual(row["got"], row["want"])
            if row["got"] != "OK":
                observed_mismatches.add(row["got"])
        historical_codes = {
            "TASK_SD_UNVERIFIED", "TASK_OWNER_MISMATCH", "TASK_DACL_SEMANTIC_MISMATCH",
            "TASK_DACL_REPR_MISMATCH", "TASK_PRINCIPAL_USER_MISMATCH",
        }
        self.assertEqual(observed_mismatches, hostops._SUPERVISOR_TASK_MISMATCH_CODES - historical_codes - {"TASK_MISSING"})

    def test_authorization_and_parameters_are_fixed(self):
        with self.assertRaisesRegex(hostops.Denied, "READ_OPERATION_DENIED"):
            hostops.parse_event(event("read", self.op, {}), "read")
        with self.assertRaisesRegex(hostops.Denied, "INVALID_PARAMETERS"):
            hostops.parse_event(event("write", self.op, {"config": "PRIVATE"}), "write")
        with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
            hostops.perform(hostops.parse_event(self.approval, "write"))
        self.approval["comment"]["body"] = "APPROVE WRITE #18"
        self.assertEqual(self.dispatch()["code"], "EXACT_WRITE_APPROVAL_REQUIRED")
        self.approval = event("write", self.op, {})
        self.env["AI_COMMERCE_GIT_GUARD_TEST"] = "1"
        self.assertEqual(self.dispatch()["code"], "PROTECTED_HOSTOPS_ONLY")
        del self.env["AI_COMMERCE_GIT_GUARD_TEST"]
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        for state in ("MISSING", "READY"):
            with self.subTest(state=state):
                self.state = state
                self.assertEqual(self.dispatch()["code"], "PROTECTED_HOSTOPS_ONLY")
        self.owner_session.assert_not_called()
        self.config_read.assert_not_called()
        self.spawn.assert_not_called()
        self.launch.assert_not_called()
        self.store.assert_not_called()
        self.assertEqual(self.modes, [])
        self.assertEqual(self.values, {})

    def test_missing_changed_or_unavailable_config_holds_before_launch(self):
        self.env.pop("AI_COMMERCE_WAKEHUB_CONFIG")
        self.assertEqual(self.dispatch()["code"], "LOCAL_CONFIG_REQUIRED")
        self.env["AI_COMMERCE_WAKEHUB_CONFIG"] = str(self.root / "missing-runtime.json")
        self.user_config.return_value = str(self.config)
        self.assertEqual(self.dispatch()["code"], "LOCAL_CONFIG_STALE")
        self.user_config.assert_called_once_with(self.owner[0])
        self.assertEqual(self.modes, [])
        self.env["AI_COMMERCE_WAKEHUB_CONFIG"] = str(self.config)
        self.deploy_config.side_effect = self.runtime.RuntimeHold("LOCAL_CONFIG_OBSERVE_ONLY_REQUIRED")
        self.assertEqual(self.dispatch()["code"], "LOCAL_CONFIG_OBSERVE_ONLY_REQUIRED")
        self.deploy_config.side_effect = [(self.config_pin, True), ("f" * 64, True)]
        self.assertEqual(self.dispatch()["code"], "LOCAL_CONFIG_CHANGED")
        self.deploy_config.side_effect = lambda *_: (self.config_pin, True)
        self.active.side_effect = OSError("PRIVATE probe unavailable")
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.spawn.assert_not_called()
        self.assertNotIn("start", self.modes)
        self.assertNotIn("install", self.modes)
        self.assertEqual(self.values, {})

    def test_persisted_config_supplies_the_pinned_task_intent(self):
        self.env.pop("AI_COMMERCE_WAKEHUB_CONFIG")
        self.user_config.return_value = str(self.config)
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.assertEqual(json.loads(self.values["Run"])["config"], str(self.config))
        self.assertEqual({call.args[0] for call in self.deploy_config.call_args_list}, {self.config})
        self.assertEqual(self.modes.count("start"), 1)

    def test_legacy_config_starts_and_reuses_one_health_only_task(self):
        _, value = self.setup_legacy_health_only_config()
        before = self.config.read_bytes()
        self.deploy_config.side_effect = self.read_deployment_config
        selected = self.mock(acquisition, "_read_pinned_legacy_json", return_value=value)
        verify = self.mock(acquisition, "_verify_google_chrome")
        demand = self.mock(acquisition, "_clean_task")
        chrome_probe = self.mock(acquisition, "_probe_cdp")

        def start(nonce):
            self.state = self.instance
            self.publish_health(nonce=nonce, mode=self.runtime._CHROME_HEALTH_ONLY, health="CDP_PROTOCOL_UNAVAILABLE")
            return self.instance

        self.launch.side_effect = start
        started = self.dispatch()
        self.assertEqual((started["status"], started["code"]), ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED"))
        self.assertIsNone(self.values["StartPending"])
        intent = json.loads(self.values["Run"])
        self.assertEqual(intent["config"], str(self.config))
        self.values[self.runtime._PROJECT_SETUP_START] = "original unresolved launch"
        for health in ("CHROME_ABSENT", "CHROME_OWNED", "CHROME_OBSERVATION_HOLD"):
            with self.subTest(health=health):
                self.publish_health(nonce=intent["nonce"], mode=self.runtime._CHROME_HEALTH_ONLY, health=health)
                reused = self.dispatch()
                self.assertEqual((reused["status"], reused["code"]), ("OBSERVED", "SUPERVISOR_REUSED_HEALTH_OBSERVED"))
                self.assertFalse(reused["wake_sent"])
                self.assertFalse(reused["exact_chat_verified"])
        self.assertEqual(self.values[self.runtime._PROJECT_SETUP_START], "original unresolved launch")
        self.assertTrue(selected.called)
        verify.assert_not_called()
        demand.assert_not_called()
        chrome_probe.assert_not_called()
        self.assertEqual(self.config.read_bytes(), before)
        self.assertCountEqual([mode for mode in self.modes if mode in ("install", "start", "migrate")], ["install", "start"])

    def test_selected_config_drift_after_task_inspection_holds_before_start(self):
        self.state = "READY"
        self.env.pop("AI_COMMERCE_WAKEHUB_CONFIG")
        other = self.root / "other-config.json"
        other.touch()
        self.user_config.side_effect = [str(self.config), str(other)]
        self.assertEqual(self.dispatch()["code"], "LOCAL_CONFIG_CHANGED")
        self.assertEqual(self.modes, ["inspect"])
        self.assertEqual(self.values, {})
        self.launch.assert_not_called()

    def test_reuse_needs_matching_live_source_owner_and_fresh_health(self):
        self.state = self.instance
        self.values["Run"] = json.dumps({**self.intent(self.nonce), "instance": self.instance})
        self.publish_health(health="CHROME_OWNED")
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"], receipt["source_sha"]),
                         ("OBSERVED", "SUPERVISOR_REUSED_HEALTH_OBSERVED", self.sha))
        self.live_process.assert_called_with(123, self.executable, self.owner)
        for bad in ({"desktop": "f" * 64}, {"source_sha": "f" * 40}, {"source_digest": "f" * 64},
                    {"config_digest": "f" * 64}, {"session": 8}, {"nonce": "f" * 32}, {"pid": 124},
                    {"observed_ns": 0}, {"created": 789}, {"health": "PRIVATE"}):
            with self.subTest(bad=bad):
                self.publish_health(**bad)
                self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.values.pop("Health")
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.publish_health()
        self.state = "baada257-28df-48ab-8af9-c61e1d86d41a"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.assertEqual(set(self.modes), {"inspect", "prove_upgrade"})

    def prior_startup(self, **changes):
        pins = {key: self.prior[key] for key in (*self.runtime._ENROLLMENT_PINS, "config_digest")}
        row = {**pins, "schema": "WakeHubSupervisorStartupReceipt.v1", "stage": "FIRST_HEALTH",
               "reason": "HEALTH_PUBLISHED", "correlated": True, "pid": 123, "observed_ns": 98_000_000_000}
        self.values["StartupReceipt"] = json.dumps({**row, **changes})

    @staticmethod
    def active_probe_code(stage, browser, source, *, config="ACTIVE_CONFIG_MATCH", custody="ACTIVE_CUSTODY_CLEAR",
                          health="HEALTH_MATCH_LIVE", upgrade="UPGRADE_ABSENT"):
        return "+".join(("TASK_INSTANCE_PRESENT", stage, "RUN_MATCH", "MUTEX_ACTIVE", health, upgrade,
                         config, browser, source, custody))

    def stale_supervisor(self, *, operational=False, health="CHROME_OWNED", mock_browser=True, mock_history=True):
        self.approval["comment"]["id"] = 1001
        self.state = self.instance
        self.prior = {**self.intent(self.nonce), "instance": self.instance,
                      "source_sha": "29102f576539c148fef7cb0de997991ff8dd871d", "source_digest": "1" * 64}
        self.values["Run"] = json.dumps(self.prior)
        self.supervisor_mode = self.runtime._OPERATIONAL_TICK_V1 if operational else self.runtime._CHROME_HEALTH_ONLY
        self.publish_health(source_sha=self.prior["source_sha"], source_digest=self.prior["source_digest"],
                            mode=self.supervisor_mode, health=health)
        if mock_history:
            self.history = self.mock(hostops, "_verify_prior_supervisor_source", return_value="GIT_HISTORY_REHASHED")
        if mock_browser:
            self.browser = self.mock(hostops, "_supervisor_upgrade_chrome_pin", return_value="2" * 64)
        self.mock(acquisition, "_commandline_argv", side_effect=lambda raw: (
            json.loads(raw) if raw.startswith("[") else [str(self.executable), raw]
        ))
        self.stop_effect = Mock()
        self.stop = self.mock(self.runtime, "_stop_verified_supervisor", side_effect=self.stop_stale_supervisor)
        self.exited = self.mock(self.runtime, "_supervisor_process_exited", side_effect=lambda *_: self.state != self.instance)
        self.launch.side_effect = self.start_replacement

    def stop_stale_supervisor(self, pid, created, executable, owner, checkpoint):
        self.assertEqual((pid, created, executable, owner), (123, 456, self.executable, self.owner))
        checkpoint()
        reserved = json.loads(self.values["UpgradePending"])
        self.assertEqual((reserved["issue"], reserved["comment"], reserved["pid"], reserved["created"]),
                         (17, 1001, 123, 456))
        self.assertEqual(json.loads(reserved["run"]), self.prior)
        self.assertNotIn("archive", reserved)
        self.assertNotIn("chrome", reserved)
        self.assertEqual(self.values["Run"], reserved["run"])
        self.assertIsNone(self.values.get("StartPending"))
        self.stop_effect(pid, created)
        self.state = "READY"
        self.active.return_value = False

    def start_replacement(self, nonce):
        self.assertEqual(self.state, "READY")
        self.assertFalse(self.active.return_value)
        self.assertNotEqual(nonce, self.prior["nonce"])
        self.assertIsNone(self.values["Run"])
        self.assertIsNone(self.values.get("Health"))
        self.assertIsNotNone(self.values["UpgradePending"])
        self.state = "baada257-28df-48ab-8af9-c61e1d86d41a"
        self.replacement_nonce = nonce
        self.publish_health(nonce=nonce, pid=124, created=999, mode=self.supervisor_mode, health="CHROME_OWNED")
        return self.state

    def stage_project_config_observation(self, env, *, browser_absent, project_account=None):
        runtime = self.runtime
        selected = runtime.ProjectSelection(runtime.cdp_doorbell._OWNER_PROJECT_ID, project_account)
        journal = self.config.with_name("journal.sqlite3")
        self.project_registration = runtime.Registration(
            runtime.ResolvedBinding(runtime._PROJECT_ROUTE, 1, selected.project_url, env.endpoint),
            self.sha, "GITHUB_AUTHENTICATED")
        agy = {"executable": str(self.root / "agy.exe"), "workspace": str(self.root),
               "executable_sha256": "1" * 64, "skill_sha256": "2" * 64}
        raw = {"schema": "WakeHubRuntimeR1.v1", "registration": asdict(self.project_registration),
               "journal": str(journal), "chrome_config": str(env.config_path),
               "chrome_lifecycle": "demand-start", "ui_delivery": runtime._project_agy_consent(agy),
               runtime._PROJECT_WAKE: {"schema": runtime._PROJECT_WAKE_SCHEMA, **selected.identity(),
                                       "agy_skill_sha256": agy["skill_sha256"]}}
        self.config.write_text(json.dumps(raw), encoding="utf-8")
        self.env["LOCALAPPDATA"] = str(self.owner[0])
        self.mock(runtime, "_read_owned_json", side_effect=lambda path, *_a, **_k: json.loads(path.read_bytes()))
        self.mock(runtime, "_private_path")
        self.mock(runtime, "_private_identity", return_value=self.owner[2])
        self.mock(runtime, "_private_access", side_effect=lambda *_: nullcontext((self.owner[2], None)))
        self.deploy_config.side_effect = self.read_deployment_config
        self.config_read.side_effect = self.read_observe_config
        self.config_pin = self.read_deployment_config(self.config, self.workspace, self.owner)[0]

        def selected_chrome(path, local, root, sid, *, with_digest=False):
            self.assertEqual((path, local, root, sid), (env.config_path, self.root, self.workspace, self.owner[2]))
            payload = path.read_bytes()
            observed = env, json.loads(payload)
            return (*observed, hashlib.sha256(payload).hexdigest()) if with_digest else observed

        self.mock(acquisition, "_read_project_9444_config", side_effect=selected_chrome)
        self.mock(acquisition, "_clean_launch_pending", return_value=False)
        self.mock(acquisition, "_clean_pending", return_value=False)
        self.mock(acquisition, "_configured_9444_listener", return_value=(700, 800))
        self.mock(runtime.NativeChrome9444, "lifecycle_snapshot", return_value=(
            "ABSENT" if browser_absent else "OWNED", (*self.owner, env, ((), ()), self.desktop), False))
        return journal

    def run_supervisor_to_normal_stop(self, *, interrupt_cleanup=False):
        runtime = self.runtime
        raw_run = self.values["Run"]
        run = json.loads(raw_run)
        deployment = {key: value for key, value in run.items() if key != "instance"}
        self.env["LOCALAPPDATA"] = str(self.owner[0])
        stop_marker = runtime.StopEvent()
        held_slots = set()

        @contextmanager
        def slot(name=runtime._SUPERVISOR_MUTEX):
            self.assertNotIn(name, held_slots)
            held_slots.add(name)
            try:
                yield
            finally:
                held_slots.remove(name)

        key = f"RetiredRun_{run['nonce']}"
        self.values.pop("Health", None)

        def store(name, value):
            self.assertIn(runtime._SUPERVISOR_MUTEX, held_slots)
            if name == key or (name == "Health" and value is None):
                self.assertIn(runtime._SUPERVISOR_DEPLOY_MUTEX, held_slots)
            if interrupt_cleanup and name == "Health" and value is None:
                raise OSError("Interrupted after archive")
            self.values[name] = value

        with (patch.object(runtime, "StopEvent", return_value=stop_marker),
              patch.object(runtime.os, "getpid", return_value=123, create=True),
              patch.object(runtime, "_supervised_desktop", return_value=self.desktop),
              patch.object(acquisition, "_enrollment_operator", return_value=self.owner),
              patch.object(runtime, "_supervisor_slot", side_effect=slot),
              patch.object(runtime, "_receive_enrollment"),
              patch.object(runtime, "_store_supervisor_deployment_value", side_effect=store)):
            result = runtime.run_supervisor(
                self.config, self.workspace, _deployment=deployment, on_health=lambda _: stop_marker.set(),
            )
        self.assertEqual(result.code, "SUPERVISOR_STOPPED")
        record = json.loads(self.values[key])
        self.assertEqual(record["run"], raw_run)
        self.assertEqual(record["startup"], self.values.get("StartupReceipt"))
        health = json.loads(record["health"])
        self.assertEqual((health["nonce"], health["pid"], health["created"]), (run["nonce"], 123, 456))
        self.assertEqual(self.values.get("Health"), record["health"] if interrupt_cleanup else None)
        self.assertEqual(self.values["Run"], raw_run)
        self.assertFalse(held_slots)
        self.state = "READY"
        self.active.return_value = False
        return key

    def stage_clean_restart(self, *, operational, older=False, interrupt_cleanup=False):
        runtime = self.runtime
        env, chrome_config = self.setup_legacy_health_only_config()
        self.stale_supervisor(operational=operational, mock_browser=False, mock_history=older)
        journal = self.root / "existing.sqlite3"
        journal.write_bytes(b"existing journal")
        sender = self.config_read.return_value[0]
        if operational:
            self.config = self.root / "existing-config.json"
            self.env["AI_COMMERCE_WAKEHUB_CONFIG"] = str(self.config)
            registration = SimpleNamespace(evidence_type="GITHUB_AUTHENTICATED", project_only=False)
            journal_view = SimpleNamespace(path=journal, enrolled_origin=Mock(return_value=None))
            running = SimpleNamespace(
                direct=True, project=None, targets=[{"kind": runtime._STANDING_ISSUE}], raw={},
                registration=registration, journal=journal_view,
            )
            sender = runtime.NativeChrome9444(self.workspace, env, supervised=True, adopted_config=chrome_config)
            chrome = runtime._SupervisorChrome(running, sender, chrome_config, lambda: False)
            self.config_read.return_value = chrome, self.config_pin
            self.mock(chrome, "run_once", return_value=runtime.Result("HOLD", "CHROME_OWNED", "SOURCE_ONLY"))
            source = Mock(return_value=runtime.Result("HOLD", "NO_EVENT", "SOURCE_ONLY"))
            self.mock(runtime, "_compose_target", return_value=SimpleNamespace(_run_supervised_event=source))
        self.listener = self.mock(acquisition, "_configured_9444_listener", return_value=(700, 800))
        self.mock(sender, "lifecycle_snapshot", return_value=("OWNED", (*self.owner, env, ((), ()), self.desktop), False))
        self.prior.update(config=str(self.config))
        if not older:
            self.prior.update(source_sha=self.sha, source_digest=self.source)
        self.values["Run"] = json.dumps(self.prior)
        self.prior_startup()
        archive = self.run_supervisor_to_normal_stop(interrupt_cleanup=interrupt_cleanup)

        def start(nonce):
            self.assertIsNone(self.values["Run"])
            self.assertIsNone(self.values.get("Health"))
            self.assertNotEqual(nonce, self.prior["nonce"])
            self.state = "baada257-28df-48ab-8af9-c61e1d86d41a"
            self.replacement_nonce = nonce
            self.publish_health(nonce=nonce, pid=124, created=999, mode=self.supervisor_mode, health="CHROME_OWNED")
            return self.state

        self.launch.side_effect = start
        return archive, journal

    def assert_restarted_clean_supervisor(self, journal):
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED"))
        self.assertFalse(receipt["wake_sent"])
        run = json.loads(self.values["Run"])
        self.assertNotEqual(run["nonce"], self.prior["nonce"])
        self.assertNotEqual(run["instance"], self.prior["instance"])
        self.assertEqual((run["config"], run["config_digest"], run["source_sha"]),
                         (str(self.config), self.config_pin, self.sha))
        self.assertIsNone(self.values.get("StartPending"))
        self.assertIsNone(self.values.get("UpgradePending"))
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        self.launch.assert_called_once()
        self.stop.assert_not_called()
        self.spawn.assert_not_called()
        self.assertNotIn("install", self.modes)
        self.assertEqual(journal.read_bytes(), b"existing journal")
        self.listener.assert_not_called()

    def test_normal_health_only_cleanup_allows_exact_restart(self):
        _, journal = self.stage_clean_restart(operational=False)
        self.assert_restarted_clean_supervisor(journal)

    def test_normal_operational_cleanup_allows_exact_restart(self):
        _, journal = self.stage_clean_restart(operational=True)
        self.assert_restarted_clean_supervisor(journal)

    def test_restart_after_interrupted_cleanup_uses_exact_durable_archive(self):
        _, journal = self.stage_clean_restart(operational=True, interrupt_cleanup=True)
        self.assert_restarted_clean_supervisor(journal)

    def test_exact_idle_restart_needs_no_historical_health_startup_or_exit_log(self):
        archive, journal = self.stage_clean_restart(operational=False)
        self.values.pop(archive)
        self.values.pop("StartupReceipt")
        self.probe_pending_state = "TASK_READY+HIST_EXIT_0+LOG_NO_MATCH"
        self.assert_restarted_clean_supervisor(journal)
        self.assertEqual(self.captured_pending_guids, [])

    def test_older_clean_observer_restarts_without_verified_source_lineage(self):
        _, journal = self.stage_clean_restart(operational=False, older=True)
        self.history.side_effect = AssertionError("Historical Git must be unused")
        self.assert_restarted_clean_supervisor(journal)
        self.history.assert_not_called()

    def test_older_clean_operational_run_resumes_after_durable_retirement(self):
        archive, journal = self.stage_clean_restart(operational=True, older=True)
        archived = self.values[archive]

        def lose_reply(name, value):
            self.values[name] = value
            if name == "Run" and value is None:
                raise OSError("Interrupted after retiring a proven idle Run")

        with patch.object(self.runtime, "_store_supervisor_deployment_value", side_effect=lose_reply):
            self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.launch.assert_not_called()
        self.assertIsNone(self.values["Run"])
        self.assertNotIn("UpgradePending", self.values)
        self.assert_restarted_clean_supervisor(journal)
        self.assertEqual(self.values[archive], archived)

    def test_clean_archive_cannot_override_conflicting_evidence(self):
        _, _journal = self.stage_clean_restart(operational=True)
        original = dict(self.values)
        for changes in (
            {"StartPending": json.dumps(self.intent(self.nonce))},
            {"UpgradePending": "unreadable"},
            {"Run": "unreadable"},
        ):
            with self.subTest(fields=list(changes)):
                self.values.clear()
                self.values.update(original, **changes)
                before = dict(self.values)
                self.assertEqual(self.dispatch()["status"], "HOLD")
                self.assertEqual(self.values, before)
        self.values.clear()
        self.values.update(original)
        self.active.return_value = True
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.assertEqual(self.values, original)
        self.launch.assert_not_called()
        self.stop.assert_not_called()

    def stage_same_source_project_transition(self, *, idle=False, archived=False, stale=False, clean=False,
                                             browser_absent=False, project_account=None):
        env, _ = self.setup_legacy_health_only_config()
        self.stale_supervisor(mock_browser=False, mock_history=False)
        self.prior.update(source_sha=self.sha, source_digest=self.source)
        if stale:
            self.prior["config_digest"] = "0" * 64
        self.values["Run"] = json.dumps(self.prior)
        self.publish_health(config_digest=self.prior["config_digest"], mode=self.supervisor_mode)
        history_key = f"RetiredRun_{self.prior['nonce']}"
        if archived:
            self.values[history_key] = "original historical archive"
            self.values["Health"] = None
        if clean:
            sender = self.config_read.return_value[0]
            self.mock(sender, "lifecycle_snapshot", return_value=("OWNED", (*self.owner, env, ((), ()), self.desktop), False))
            self.run_supervisor_to_normal_stop()
        elif idle:
            self.state = "READY"
            self.active.return_value = False
        historical_archive = self.values.get(history_key)
        self.config = self.owner[0] / "AI-Commerce/WakeHub/runtime-config.json"
        self.config.parent.mkdir()
        journal = self.stage_project_config_observation(
            env, browser_absent=browser_absent, project_account=project_account)

        def start(nonce):
            self.state = "baada257-28df-48ab-8af9-c61e1d86d41a"
            self.publish_health(nonce=nonce, pid=124, created=999, mode=self.runtime._OPERATIONAL_TICK_V1,
                                health="CHROME_ABSENT" if browser_absent else "CHROME_OBSERVATION_HOLD")
            return self.state

        self.launch.side_effect = start
        return journal, history_key, historical_archive

    def check_same_source_project_transition(self, *, idle=False, **options):
        journal, history_key, historical_archive = self.stage_same_source_project_transition(idle=idle, **options)
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED"))
        self.assertFalse(receipt["wake_sent"])
        self.assertEqual(self.stop.call_count, int(not idle))
        self.assertNotIn("install", self.modes)
        self.assertIsNone(self.values.get("UpgradePending"))
        self.assertIsNone(self.values["StartPending"])
        self.assertEqual(json.loads(self.values["Run"])["config"], str(self.config))
        self.assertEqual(self.values.get(history_key), historical_archive)
        self.assertFalse(journal.exists())
        reused = self.dispatch()
        self.assertEqual((reused["status"], reused["code"]), ("OBSERVED", "SUPERVISOR_REUSED_HEALTH_OBSERVED"))
        self.assertFalse(reused["wake_sent"])
        self.launch.assert_called_once()

    def test_project_transition_replaces_live_same_source_observer(self):
        self.check_same_source_project_transition()

    def test_project_transition_observes_operational_supervisor_with_chrome_absent(self):
        self.check_same_source_project_transition(browser_absent=True)

    def test_project_transition_reuses_idle_run_and_health(self):
        self.check_same_source_project_transition(idle=True)

    def test_project_transition_reuses_exact_idle_archive(self):
        self.check_same_source_project_transition(idle=True, archived=True)

    def test_project_transition_reuses_idle_run_after_normal_cleanup(self):
        self.check_same_source_project_transition(idle=True, clean=True)

    def test_project_transition_restarts_idle_run_with_stale_config_pin(self):
        self.check_same_source_project_transition(idle=True, stale=True)

    def stage_project_transition_journals(self, journal):
        runtime = self.runtime
        # The explicit historical registration must be inspected at its original path.
        enrollment = self.config.parent.parent / "WakeHub-Enrollment-original/registration.json"
        enrollment.parent.mkdir()
        legacy = enrollment.with_name("original.sqlite3")
        registration = runtime.Registration(
            runtime.ResolvedBinding("legacy-exact", 1, "https://chatgpt.com/c/11111111-1111-1111-1111-111111111111",
                                    self.project_registration.binding.cdp_endpoint),
            self.sha, "GITHUB_AUTHENTICATED")
        enrollment.write_text(json.dumps({"schema": "WakeHubRuntimeR1.v1", "registration": asdict(registration),
                                          "journal": str(legacy), "marker": registration.marker}), encoding="utf-8")
        self.env["AI_COMMERCE_WAKEHUB_PROJECT_LEGACY_REGISTRATION"] = str(enrollment)
        for path, registered in ((legacy, registration), (journal, self.project_registration)):
            with closing(sqlite3.connect(path)) as db, db:
                for sql in runtime._TABLES.values():
                    db.execute(sql)
                db.execute("INSERT INTO identity VALUES (1, ?, ?)",
                           (self.owner[2], json.dumps(asdict(registered), sort_keys=True)))
                db.execute("PRAGMA user_version=2")
                db.execute(f"PRAGMA application_id={runtime._APP_ID}")
        return enrollment, legacy

    def stage_project_transition_packet(self, config, db):
        runtime = self.runtime
        journal, registration = config.journal, config.registration
        db.execute("PRAGMA foreign_keys=ON")
        txn = runtime._SQLiteTransaction(
            db, journal, registration, config.principal, source_table=False, execution_tables=False,
            decision_tables=False, continuity_tables=False, owner_decision_tables=False)

        action = {"action_id": "fixture-action", "attempt_id": "fixture-attempt", "status": "EXECUTOR_FAILED"}
        source = build_completion_event({
            "kind": "AI_COMMERCE_REMOTE_BATCH_RESULT", "version": 1, "batch_id": "fixture-batch",
            "source_sha": registration.source_sha, "status": "PARTIAL_OR_FAILED",
            "actions": [action], "total": 1, "succeeded": 0,
        }, repository=runtime.REPOSITORY, run_id=17, run_attempt=1, issue_number=23)
        identity = runtime.SourceIdentity("ef02-completion", source["repository"],
                                          source["run_id"], source["run_attempt"])
        event = runtime.Event(source["event_id"], source["source_sha"], identity.attempt,
                              runtime.digest(source), registration.evidence_type)
        key = event.key(registration)
        data = {
            "events": {key: {"event": asdict(event), "status": "PENDING", "code": "EVENT_PENDING",
                             "history": ["PENDING"], "evidence": {}}},
            "source_identities": {identity.key: (key, asdict(identity))},
        }
        txn.stage_execution_source(data, runtime.SourceEvent(identity, event.payload_sha256, event), source)
        txn.write(data)

        request = runtime.ExecutionRequest("fixture-request", "Review fixture evidence", "ef02", "verify")
        with txn.execution_write(decisions=True, continuity=True):
            execution_id = journal._insert_execution(db, request)
            db.execute("INSERT INTO execution_attempts VALUES (?, 1, ?, ?, ?, ?, ?, ?)",
                       (execution_id, identity.repository, source["batch_id"], action["action_id"],
                        action["attempt_id"], identity.object_id, identity.attempt))
            evidence, = journal._decision_evidence(db, identity, registration)
            demand = runtime.DecisionDemand(execution_id, request.consumer, "review-evidence", "rev-1",
                                            (evidence.coverage,), "DECISION_NEEDED")
            db.execute("INSERT INTO decision_demands VALUES (?, ?, ?)",
                       (demand.decision_id, demand.obligation_key, json.dumps(asdict(demand), sort_keys=True)))
            packet, _ = journal._continuity_projection(db, registration, execution_id, demand.decision_id, True)
            journal._save_continuity_packet(db, packet)
            db.execute(runtime._PROJECT_WAKE_TABLE)
        return txn, packet

    def project_transition_mailbox(self, case):
        runtime = self.runtime
        pins = {key: self.prior[key] for key in runtime._ENROLLMENT_PINS}
        issued = runtime.time.time_ns() // 1_000_000 if case == "pending" else 0
        intent = {**pins, "schema": runtime._ENROLLMENT_SCHEMA, "issue_number": 16, "comment_id": 1000,
                  "selection_id": "1" * 64, "issued_ms": issued,
                  "expires_ms": issued + runtime._ENROLLMENT_LEASE_MS}
        if case == "retired-preparation":
            intent.update(nonce="9" * 32, selection_id=None)
        receipt = {"intent": runtime.digest(intent), "pid": 123, "code": "LOCAL_CHAT_REGISTERED_UI_EVIDENCE"}
        if case == "orphan-unknown":
            receipt["code"] = runtime._ENROLLMENT_UNKNOWN
        raw_receipt = json.dumps(receipt) if case in ("orphan-terminal", "orphan-unknown", "matched-terminal") else None
        return {
            runtime._ENROLLMENT_INTENT: (
                None if case.startswith("orphan-") else "malformed" if case == "malformed" else json.dumps(intent)),
            runtime._ENROLLMENT_RECEIPT: "malformed" if case == "malformed-receipt" else raw_receipt,
        }

    def check_project_transition_enrollment_history(self, *, idle):
        journal, _, _ = self.stage_same_source_project_transition(idle=idle)
        self.prior["comment"] = 1000
        self.values["Run"] = json.dumps(self.prior)
        enrollment, legacy = self.stage_project_transition_journals(journal)
        runtime = self.runtime
        protected = {path: path.read_bytes() for path in (self.config, Path(self.prior["config"]),
                                                         enrollment, legacy, journal)}
        send = self.mock(runtime.LocalChromeDoorbellAdapter, "send_wake")
        project_send = self.mock(runtime.LocalChromeDoorbellAdapter, "project_decision_ui")
        chrome_start = self.mock(runtime._SupervisorChrome, "_acquire_chrome")
        effects = Mock()
        effects.attach_mock(self.stop_effect, "stop")
        effects.attach_mock(self.launch, "start")
        before = dict(self.values)

        for case in ("retired-preparation", "orphan-terminal", "matched-terminal"):
            with self.subTest(case=case, idle=idle):
                self.values.clear()
                self.values.update(before)
                self.state = "READY" if idle else self.instance
                self.active.return_value = not idle
                if idle and case == "matched-terminal":
                    self.values.pop("Health")
                self.modes.clear()
                effects.reset_mock()
                mailbox = self.project_transition_mailbox(case)
                self.values.update(mailbox)
                receipt = self.dispatch()
                self.assertEqual(receipt["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
                self.assertFalse(receipt["wake_sent"])
                run = json.loads(self.values["Run"])
                self.assertEqual((run["config"], run["config_digest"]), (str(self.config), self.config_pin))
                self.assertEqual(json.loads(self.values["Health"])["mode"], runtime._OPERATIONAL_TICK_V1)
                self.assertEqual(effects.mock_calls, ([] if idle else [call.stop(123, 456)]) + [call.start(run["nonce"])])
                self.assertEqual([mode for mode in self.modes if mode in {"install", "migrate", "start"}], ["start"])
                self.assertEqual({key: self.values[key] for key in mailbox}, mailbox)
                self.assertEqual({path: path.read_bytes() for path in protected}, protected)
        send.assert_not_called()
        project_send.assert_not_called()
        chrome_start.assert_not_called()
        self.spawn.assert_not_called()

    def test_project_transition_deploys_past_resolved_enrollment_with_active_observer(self):
        self.check_project_transition_enrollment_history(idle=False)

    def test_project_transition_deploys_past_resolved_enrollment_with_stopped_observer(self):
        self.check_project_transition_enrollment_history(idle=True)

    def test_project_transition_deploy_preserves_enrollment_and_journal_holds(self):
        journal, _, _ = self.stage_same_source_project_transition()
        _, legacy = self.stage_project_transition_journals(journal)
        runtime = self.runtime
        before = dict(self.values)
        for case, reason in (
            ("pending", "ENROLLMENT_SEND_PENDING"), ("expired", "ENROLLMENT_SEND_UNRESOLVED"),
            ("orphan-unknown", "ENROLLMENT_UNKNOWN_EFFECT"), ("malformed", "ENROLLMENT_INTENT_MALFORMED"),
            ("malformed-receipt", "ENROLLMENT_RECEIPT_MALFORMED"),
        ):
            with self.subTest(case=case), redirect_stderr(io.StringIO()) as log:
                mailbox = self.project_transition_mailbox(case)
                self.values.update(mailbox)
                self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ENROLLMENT_UNRESOLVED")
                self.assertIn(reason, log.getvalue())
                self.assertEqual(self.values, before | mailbox)

        def unreadable(key):
            if key == runtime._ENROLLMENT_RECEIPT:
                raise OSError("Unreadable offline fixture")
            return self.values.get(key)

        with (patch.object(runtime, "_supervisor_deployment_value", side_effect=unreadable),
              redirect_stderr(io.StringIO()) as log):
            self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ENROLLMENT_UNRESOLVED")
        self.assertIn("ENROLLMENT_MAILBOX_UNREADABLE", log.getvalue())

        mailbox = self.project_transition_mailbox("orphan-terminal")
        self.values.update(mailbox)
        legacy_bytes, project_bytes = legacy.read_bytes(), journal.read_bytes()
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute(runtime._CHROME_TABLE)
            db.execute("PRAGMA user_version=3")
            db.execute("INSERT INTO chrome_lifecycle VALUES (1, ?)",
                       (json.dumps({"scope": None, "process": None, "launch": "UNKNOWN"}),))
        unresolved = legacy.read_bytes()
        with redirect_stderr(io.StringIO()) as log:
            self.assertEqual(self.dispatch()["code"], runtime._LAUNCH_UNKNOWN)
        self.assertIn("LEGACY_ENROLLMENT", log.getvalue())
        self.assertEqual((legacy.read_bytes(), journal.read_bytes()), (unresolved, project_bytes))
        legacy.write_bytes(legacy_bytes)

        config = runtime._read_runtime_config(self.config, self.workspace)
        with closing(sqlite3.connect(journal)) as db:
            txn, packet = self.stage_project_transition_packet(config, db)
            baseline = journal.read_bytes()
            runtime._verify_project_journal(config)
            self.assertEqual(journal.read_bytes(), baseline)

            reservation = runtime._ProjectReservation(config.project, "CREATE_RESERVED")
            runtime._write_project_wake(txn, packet, reservation, start=True)
        unresolved = journal.read_bytes()
        with redirect_stderr(io.StringIO()) as log:
            self.assertEqual(self.dispatch()["code"], "SUPERVISOR_RETIREMENT_CUSTODY_UNVERIFIED")
        self.assertIn("SUPERVISOR_PROJECT_CUSTODY PROJECT_JOURNAL_CONFLICT", log.getvalue().splitlines())
        self.assertEqual((legacy.read_bytes(), journal.read_bytes()), (legacy_bytes, unresolved))
        self.assertEqual(self.values, before | mailbox)
        self.store.assert_not_called()
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()

    def test_project_upgrade_retires_operational_run_with_verified_enrollment_history(self):
        journal, _, _ = self.stage_same_source_project_transition()
        _, legacy = self.stage_project_transition_journals(journal)
        runtime = self.runtime
        self.prior.update(config=str(self.config), config_digest=self.config_pin, comment=1000)
        self.values["Run"] = json.dumps(self.prior)
        self.publish_health(mode=runtime._OPERATIONAL_TICK_V1)
        self.sha = self.env["GITHUB_SHA"] = "f" * 40
        self.source = hostops._persistent_clean_source.return_value = "f" * 64
        history = self.mock(hostops, "_verify_prior_supervisor_source", return_value="GIT_HISTORY_REHASHED")
        mailbox = self.project_transition_mailbox("orphan-terminal")
        self.values.update(mailbox)
        before = journal.read_bytes(), legacy.read_bytes()
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.assertEqual(history.call_args_list, [call(
            self.workspace, self.prior["source_sha"], self.prior["source_digest"],
            self.sha, self.source, require_rehashed=True, require_tick=True,
        )] * 2)
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()
        self.retirement_custody.assert_not_called()
        self.assertEqual((journal.read_bytes(), legacy.read_bytes()), before)
        self.assertEqual({key: self.values[key] for key in mailbox}, mailbox)

    def stage_stopped_direct_project(self, *, new_desktop=False, new_session=False, cross_source=False,
                                     frozen_count=19, prior_source=None, target_source=None, standing_ef02=None,
                                     row_plan=None, chrome_owned=False):
        if cross_source:
            if prior_source is None:
                # #2105's original Git tree and LF source manifest.
                self.sha = "159627b732b465146d57b4555249769dbd13fad6"
                self.source = "487faaa5c733a444e98d3819cb167bc30a23770d3e04a10a23a6ca1606b200af"
            else:
                self.sha, self.source = prior_source
        journal, _, _ = self.stage_same_source_project_transition(idle=True, browser_absent=True)
        _, legacy = self.stage_project_transition_journals(journal)
        runtime = self.runtime
        if standing_ef02 is not None:
            raw = json.loads(self.config.read_bytes())
            raw["ui_delivery"]["standing_ef02"] = dict(standing_ef02)
            # Use non-normalized pretty JSON to prove unrelated bytes stay untouched across cutoff splice.
            self.config.write_bytes(json.dumps(raw, indent=2, sort_keys=False).encode("utf-8") + b"\n")
            self.config_pin = self.read_deployment_config(self.config, self.workspace, self.owner)[0]
        self.prior.update(config=str(self.config), config_digest=self.config_pin, comment=1000)
        self.values["Run"] = json.dumps(self.prior)
        self.publish_health(mode=runtime._OPERATIONAL_TICK_V1, observed_ns=1,
                            health="CHROME_OWNED" if chrome_owned else "CHROME_ABSENT")
        self.prior_startup()
        self.active.return_value = False
        self.values.update(self.project_transition_mailbox("orphan-terminal"))
        chrome, _ = self.read_observe_config(self.config, self.workspace, self.owner, lambda: False, protected=True)
        config = chrome.runtime
        self.assertTrue(config.project.direct_project)
        env = chrome.sender.environment
        scope = runtime._chrome_scope(self.owner[0], self.owner[2], env)
        if chrome_owned:
            _, (local, session, sid, snap_env, _, snap_desktop), pending = (
                runtime.NativeChrome9444.lifecycle_snapshot.return_value
            )
            inventory = ((("127.0.0.1", 9444, 700),), ((700, "2026-12-07T07:00:00Z"),))
            runtime.NativeChrome9444.lifecycle_snapshot.return_value = (
                "OWNED", (local, session, sid, snap_env, inventory, snap_desktop), pending,
            )
            chrome_process, current_created = runtime._owned_chrome_process(inventory, snap_desktop)
            same_browser = (runtime.digest([scope, self.desktop]), chrome_process, current_created)
            historical_browser = (runtime.digest([scope, self.desktop]), "a" * 64, 125)
        else:
            chrome_process = "b" * 64
            same_browser = (runtime.digest([scope, self.desktop]), chrome_process, 125)
            historical_browser = (runtime.digest([scope, self.desktop]), "a" * 64, 124)
        self.same_browser = same_browser
        self.historical_browser = historical_browser
        browser = same_browser
        total_rows = len(row_plan) if row_plan is not None else frozen_count
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)

        def read_diagnostic(default):
            try:
                return json.loads(diagnostic.read_bytes())
            except FileNotFoundError:
                return default

        diagnostic_files = SimpleNamespace(
            read=read_diagnostic,
            write=lambda value: diagnostic.write_bytes(runtime._continuity_json(value).encode("ascii")),
        )
        with closing(sqlite3.connect(journal)) as db:
            txn, first = self.stage_project_transition_packet(config, db)
            txn.write_chrome({"scope": scope, "process": chrome_process, "launch": None}, migrate=True)
            demand = config.journal._read_decision_demand(db, first.decision_id)
            for index in range(total_rows):
                packet = first
                if index:
                    with txn.execution_write(decisions=True, continuity=True):
                        related = replace(demand, obligation=f"historical-review-{index}")
                        config.journal._record_decision_demand(db, config.registration, related)
                        packet, _ = config.journal._continuity_projection(
                            db, config.registration, first.execution_id, related.decision_id, True)
                if row_plan is not None:
                    stage, browser_kind = row_plan[index]
                    row_browser = same_browser if browser_kind == "same" else historical_browser
                    doc = runtime.digest(index)

                    class PlanAdapter:
                        def __init__(self):
                            self.calls = 0

                        def project_decision_ui(self, **kwargs):
                            self.calls += 1
                            if self.calls == 1:
                                if stage == "plain_pre_send":
                                    return runtime.cdp_doorbell.LocalUISendResult("PROJECT_SURFACE_UNVERIFIED")
                                kwargs["before_open"]()
                                if stage == "before_open":
                                    return runtime.cdp_doorbell.LocalUISendResult("PROJECT_SURFACE_UNVERIFIED")
                                kwargs["capture"](runtime.cdp_doorbell.LocalUISurface(doc, 1.0, ()))
                                return runtime.cdp_doorbell.LocalUISendResult("READY")
                            if stage == "pinned_unstaged":
                                return runtime.cdp_doorbell.LocalUISendResult("PROJECT_SURFACE_UNVERIFIED")
                            kwargs["before_stage"]()
                            if stage == "pinned_staged":
                                return runtime.cdp_doorbell.LocalUISendResult("PROJECT_SURFACE_UNVERIFIED")
                            kwargs["before_send"]()
                            if stage == "send_reserved":
                                return runtime.cdp_doorbell.LocalUISendResult(
                                    "PROJECT_POST_SEND_ROUTE_UNPROVEN", staged=True)
                            turn_ref = runtime.cdp_doorbell._local_project_turn_ref(
                                doc, None, kwargs["reserved_payload_sha256"])
                            return runtime.cdp_doorbell.LocalUISendResult(
                                runtime._UI_TURN_OBSERVED, staged=True, turn_ref=turn_ref)

                    with patch.object(runtime, "_private_access",
                                      return_value=nullcontext((self.owner[2], diagnostic_files))):
                        runtime._deliver_project_wake(
                            txn, PlanAdapter(), config.project, packet, None, lambda: None,
                            row_browser, True, frozenset(),
                        )
                    continue
                doorbell = runtime._ProjectDoorbell.compact_for_packet(
                    config.registration.binding, config.project, runtime._ProjectReservation.id_for(packet, config.project),
                    packet, continuation=runtime._project_wake_preview(db, config.registration, packet))
                row = runtime._ProjectReservation(
                    config.project, "PRE_SEND" if 11 <= index < 14 else "SEND_RESERVED",
                    document=runtime.digest(index), opening=True, native_staging=True, browser=browser,
                    payload_sha256=runtime.bytes_digest(doorbell.canonical_bytes))
                runtime._write_project_wake(txn, packet, row, start=True)
                if index == frozen_count - 1:
                    with patch.object(runtime, "_private_access",
                                      return_value=nullcontext((self.owner[2], diagnostic_files))):
                        runtime._ProjectWakeDiagnostic(txn, doorbell, packet, row).record_phase(
                            "NATIVE_SEND", "PROJECT_POST_SEND_ROUTE_UNPROVEN", {"T08_CLICK_RETURNED": 8150})
        if cross_source:
            if target_source is None:
                self.sha = self.env["GITHUB_SHA"] = "c1ceff3027b4748cb1f05f505c45fd765a58b9a6"
                self.source = hostops._persistent_clean_source.return_value = (
                    "83e9729e8ce8d0170667b7ed3bd9e7e39aad1ceb4de7965d6e17e93b5a295cbe")
            else:
                self.sha = self.env["GITHUB_SHA"] = target_source[0]
                self.source = hostops._persistent_clean_source.return_value = target_source[1]
            subprocess.run.side_effect = self.project_history_transport
        if new_session:
            self.owner = self.owner[0], self.owner[1] + 1, self.owner[2]
        if new_desktop or new_session:
            self.desktop = "9" * 64
            self.owner_session.return_value = self.owner, self.desktop
            runtime.NativeChrome9444.lifecycle_snapshot.return_value = (
                "ABSENT", (*self.owner, env, ((), ()), self.desktop), False)
        return journal, legacy

    def project_history_transport(self, argv, **kwargs):
        if argv[0] != "git":
            return self.task_transport(argv, **kwargs)
        self.assertEqual(argv[1:4], ["--no-replace-objects", "-C", str(self.workspace)])
        kwargs["env"] = {**os.environ, **kwargs["env"]}
        with patch.object(subprocess, "Popen", self.git_popen):
            return self.git_run(
                ["git", "--no-replace-objects", "--no-lazy-fetch", "-C", str(MODULE.parents[3]), *argv[4:]],
                **kwargs,
            )

    # Reviewed #2246 predecessor and #2252 target, with LF source manifests.
    DIRECT_PROJECT_PRIOR_SOURCE = (
        "b06ca4c883326e6543a546192100bc66126b9951",
        "59b20da60dbdcc39f5342f3320e25fe48e0b58b49e953a983c42811d8b0c297f",
    )
    DIRECT_PROJECT_TARGET_SOURCE = (
        "e5e4fee5105964e4b800bafcadbd21b136ed8ec1",
        "ef87eae158205bc7c7215621fa40e91be48aba3dc64af9178cb1f722a182845d",
    )

    def stage_live_direct_project_replacement(self, *, chrome_owned=False, frozen_count=19,
                                              prior_source=None, target_source=None):
        # Exact #2118 predecessor and #2123 target Git history, using LF manifests.
        if prior_source is None:
            prior_source = ("ff16e2987cfd5d3573ae1ce5ad879fbfe35d0db7",
                            "2c8b953fc8e8c59e57340ba66e1c81b187a72609529af9a0363fd76750f9ef01")
        if target_source is None:
            target_source = ("2f463517c4ced2a0901c99a19e5f96270d2b0196",
                             "aa0d281e68b9e2266745d8b0499447e18ff67df6d6c0c4cb449e0d1dc12d3ff2")
        journal, legacy = self.stage_stopped_direct_project(
            cross_source=True, frozen_count=frozen_count, prior_source=prior_source, target_source=target_source)
        runtime = self.runtime
        snapshot = runtime.NativeChrome9444.lifecycle_snapshot
        with closing(sqlite3.connect(journal)) as db, db:
            raw, = db.execute("SELECT record FROM chrome_lifecycle").fetchone()
            lifecycle = dict(json.loads(raw), request=None)
            if chrome_owned:
                _, (local, session, sid, env, _, desktop), pending = snapshot.return_value
                inventory = ((("127.0.0.1", 9444, 700),), ((700, "2026-12-07T07:00:00Z"),))
                snapshot.return_value = "OWNED", (local, session, sid, env, inventory, desktop), pending
                lifecycle["process"], _ = runtime._owned_chrome_process(inventory, desktop)
            db.execute("UPDATE chrome_lifecycle SET record=?", (json.dumps(lifecycle, sort_keys=True),))
        self.state = self.instance
        self.supervisor_mode = runtime._OPERATIONAL_TICK_V1
        self.publish_health(mode=self.supervisor_mode, health="CHROME_OWNED" if chrome_owned else "CHROME_ABSENT",
                            source_sha=self.prior["source_sha"], source_digest=self.prior["source_digest"])
        self.retirement_custody.side_effect = self.read_retirement_custody
        self.mock(acquisition, "_clean_supervisor_slot", side_effect=nullcontext)
        return journal, legacy

    def test_live_direct_project_replacement_carries_32_frozen_rows_with_chrome_absent(self):
        self.check_live_direct_project_replacement(
            frozen_count=35, prior_source=self.DIRECT_PROJECT_PRIOR_SOURCE,
            target_source=self.DIRECT_PROJECT_TARGET_SOURCE)

    def test_live_direct_project_replacement_carries_frozen_rows_with_different_owned_chrome(self):
        self.check_live_direct_project_replacement(chrome_owned=True)

    def check_live_direct_project_replacement(self, *, chrome_owned=False, frozen_count=19, **sources):
        journal, legacy = self.stage_live_direct_project_replacement(
            chrome_owned=chrome_owned, frozen_count=frozen_count, **sources)
        runtime = self.runtime
        browser_health = "CHROME_OWNED" if chrome_owned else "CHROME_ABSENT"
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before = {path: path.read_bytes() for path in (journal, legacy, diagnostic)}
        with closing(sqlite3.connect(journal)) as db:
            rows = db.execute("SELECT record FROM project_wakes ORDER BY rowid").fetchall()
            saved = [runtime._ProjectReservation.read(record, None) for record, in rows]
            lifecycle, = db.execute("SELECT record FROM chrome_lifecycle").fetchone()
        self.assertEqual(sorted(row.phase for row in saved), ["PRE_SEND"] * 3 + ["SEND_RESERVED"] * (frozen_count - 3))
        self.assertTrue(all(row.native_staging and row.opening and row.browser and row.payload_sha256 for row in saved))
        if chrome_owned:
            current_process = json.loads(lifecycle)["process"]
            self.assertTrue(all(row.browser[1] != current_process for row in saved))
        self.assertEqual(json.loads(before[diagnostic])["phases"]["NATIVE_SEND"]["status"],
                         "PROJECT_POST_SEND_ROUTE_UNPROVEN")

        held = set()

        @contextmanager
        def slot(name=runtime._SUPERVISOR_MUTEX):
            if name in held:
                raise runtime.RuntimeHold("SUPERVISOR_ACTIVE")
            held.add(name)
            try:
                yield
            finally:
                held.remove(name)

        runtime._supervisor_slot.side_effect = slot
        tick_fence = hostops._prior_operational_tick_fence
        proof_states = []

        def prove(runner_bytes):
            self.assertEqual(held, {runtime._SUPERVISOR_DEPLOY_MUTEX, runtime._SUPERVISOR_TICK_MUTEX})
            proof_states.append(self.state)
            return tick_fence(runner_bytes)

        self.mock(hostops, "_prior_operational_tick_fence", side_effect=prove)
        sender_proof = self.mock(hostops, "_prior_project_agy_job", side_effect=AssertionError("Sender fingerprint"))
        acquire = self.mock(runtime._SupervisorChrome, "_acquire_chrome", side_effect=AssertionError("Chrome launch"))
        ui = self.mock(runtime.LocalChromeDoorbellAdapter, "project_decision_ui", side_effect=AssertionError("CDP"))
        send = self.mock(runtime, "_deliver_project_wake", side_effect=AssertionError("Project delivery"))
        agy = self.mock(runtime, "_launch_agy", side_effect=AssertionError("AGY"))
        self.mock(acquisition, "_enrollment_operator", return_value=self.owner)
        self.mock(runtime, "_supervised_desktop", return_value=self.desktop)
        self.mock(runtime, "_deployment_health", return_value=(Mock(), Mock()))

        def start(nonce):
            self.assertEqual(proof_states, [self.instance, "READY"])
            self.assertEqual(held, {runtime._SUPERVISOR_DEPLOY_MUTEX})
            self.exited.assert_any_call(123, 456)
            state = self.start_replacement(nonce)
            self.publish_health(nonce=nonce, pid=124, created=999, mode=self.supervisor_mode, health=browser_health)
            return state

        self.launch.side_effect = start
        elapsed = 0.0
        with ExitStack() as predecessor, redirect_stderr(io.StringIO()) as log:
            predecessor.enter_context(slot(runtime._SUPERVISOR_TICK_MUTEX))

            def wait_for_predecessor(seconds):
                nonlocal elapsed
                self.assertEqual(seconds, 0.25)
                self.assertEqual(held, {runtime._SUPERVISOR_DEPLOY_MUTEX, runtime._SUPERVISOR_TICK_MUTEX})
                self.store.assert_not_called()
                self.stop.assert_not_called()
                self.launch.assert_not_called()
                elapsed += seconds
                if elapsed == 0.5:
                    predecessor.close()

            with patch.object(hostops, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=wait_for_predecessor)):
                receipt = self.dispatch()
        self.assertEqual(elapsed, 0.5)
        self.assertEqual(receipt["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED",
                         f"{log.getvalue()} Stop={self.stop_effect.call_count}, RunEx={self.launch.call_count}")
        self.assertFalse(receipt["wake_sent"])
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()
        self.assertEqual([mode for mode in self.modes if mode in {"install", "migrate", "start"}], ["start"])
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        run = json.loads(self.values["Run"])
        health = json.loads(self.values["Health"])
        for key in ("source_sha", "source_digest", "session", "desktop", "nonce"):
            self.assertEqual(run[key], health[key])
        self.assertEqual((run["source_sha"], health["pid"], health["health"]), (self.sha, 124, browser_health))
        self.assertEqual({path: path.read_bytes() for path in before}, before)

        def open_fixture_file(name, flags):
            return os.open(journal.parent / name, flags | getattr(os, "O_BINARY", 0))

        files = SimpleNamespace(open=open_fixture_file)
        fixture_os = SimpleNamespace(**dict(vars(os), environ=self.env))
        run.pop("instance")
        with (patch.object(runtime, "os", fixture_os),
              patch.object(runtime, "_private_access", return_value=nullcontext((self.owner[2], files)))):
            outcome = runtime.run_supervisor(self.config, self.workspace, max_ticks=1, _deployment=run)
        self.assertEqual((outcome.status, outcome.code, outcome.chrome_health), (
            "HOLD", "PROJECT_DRAFT_RECONCILE_REQUIRED", browser_health))
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        with closing(sqlite3.connect(journal)) as db:
            self.assertEqual(db.execute("SELECT record FROM project_wakes ORDER BY rowid").fetchall(), rows)
            self.assertEqual(db.execute("SELECT count(*) FROM decision_demands").fetchone(), (frozen_count,))
        sender_proof.assert_not_called()
        acquire.assert_not_called()
        ui.assert_not_called()
        send.assert_not_called()
        agy.assert_not_called()
        self.spawn.assert_not_called()

    def test_live_direct_project_replacement_holds_when_source_history_is_lost(self):
        journal, legacy = self.stage_live_direct_project_replacement(
            frozen_count=35, prior_source=self.DIRECT_PROJECT_PRIOR_SOURCE,
            target_source=self.DIRECT_PROJECT_TARGET_SOURCE)
        runtime = self.runtime
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before = {path: path.read_bytes() for path in (journal, legacy, diagnostic)}
        registry = dict(self.values)
        read_history = hostops._git_bytes
        for fault in ("missing-before-stop", "missing-after-stop"):
            def history(root, args, **kwargs):
                if args == ("cat-file", "--batch") and (fault == "missing-before-stop" or self.state == "READY"):
                    raise hostops.Denied("GIT_READ_FAILED")
                return read_history(root, args, **kwargs)

            with self.subTest(fault=fault), patch.object(hostops, "_git_bytes", side_effect=history):
                self.assertEqual(self.dispatch()["code"], "SOURCE_CUSTODY_UNVERIFIED")
                self.assertEqual({path: path.read_bytes() for path in before}, before)
                self.launch.assert_not_called()
                if fault == "missing-after-stop":
                    self.stop_effect.assert_called_once_with(123, 456)
                    self.exited.assert_any_call(123, 456)
                    self.assertIsNone(self.values.get("StartPending"))
                    pending = self.values["UpgradePending"]
                    self.store.assert_called_once_with("UpgradePending", pending)
                    upgrade = json.loads(pending)
                    self.assertEqual((upgrade["pid"], upgrade["created"], upgrade["run"], upgrade["target_sha"]),
                                     (123, 456, registry["Run"], self.sha))
                    self.assertEqual(self.values, registry | {"UpgradePending": pending})
                else:
                    self.stop_effect.assert_not_called()
                    self.store.assert_not_called()
                    self.assertEqual(self.values, registry)

    def test_live_direct_project_replacement_rejects_incomplete_reservation_and_conflicting_lifecycle(self):
        journal, _ = self.stage_live_direct_project_replacement()
        runtime = self.runtime
        config = runtime._read_runtime_config(self.config, self.workspace)
        original = journal.read_bytes()
        registry = dict(self.values)
        with self.assertRaisesRegex(runtime.RuntimeHold, "^PROJECT_JOURNAL_CONFLICT$"):
            runtime._verify_project_journal(config)
        with closing(sqlite3.connect(journal)) as db:
            decision_id, raw = db.execute("SELECT decision_id, record FROM project_wakes ORDER BY rowid").fetchone()
            lifecycle, = db.execute("SELECT record FROM chrome_lifecycle").fetchone()
        saved = runtime._ProjectReservation.read(raw, None)
        rows = "UPDATE project_wakes SET record=? WHERE decision_id=?"
        invalid = "PROJECT_RESERVATION_INVALID"
        for statement, args, reason, code in (
            (rows, (replace(saved, selection=runtime.ProjectSelection("g-p-other")).record(), decision_id),
             "PROJECT_JOURNAL_CONFLICT", "SUPERVISOR_RETIREMENT_CUSTODY_UNVERIFIED"),
            (rows, (replace(saved, payload_sha256="f" * 64).record(), decision_id),
             invalid, "SUPERVISOR_RETIREMENT_CUSTODY_UNVERIFIED"),
            (rows, (runtime._continuity_json(dict(json.loads(raw), document="invalid")), decision_id),
             invalid, "SUPERVISOR_RETIREMENT_CUSTODY_UNVERIFIED"),
            (rows, (runtime._continuity_json(dict(json.loads(raw), payload_sha256=None)), decision_id),
             invalid, "SUPERVISOR_RETIREMENT_CUSTODY_UNVERIFIED"),
            (rows, (replace(saved, browser=None).record(), decision_id),
             "PROJECT_JOURNAL_CONFLICT", "SUPERVISOR_RETIREMENT_CUSTODY_UNVERIFIED"),
            ("UPDATE chrome_lifecycle SET record=?", (json.dumps(dict(json.loads(lifecycle), launch="UNKNOWN")),),
             None, runtime._LAUNCH_UNKNOWN),
        ):
            with self.subTest(reason=reason, args=args):
                with closing(sqlite3.connect(journal)) as db, db:
                    db.execute(statement, args)
                modified = journal.read_bytes()
                with redirect_stderr(io.StringIO()) as log:
                    self.assertEqual(self.dispatch()["code"], code, log.getvalue())
                if reason is not None:
                    self.assertIn(f"SUPERVISOR_PROJECT_CUSTODY {reason}", log.getvalue().splitlines())
                self.assertEqual(journal.read_bytes(), modified)
                self.assertEqual(self.values, registry)
                journal.write_bytes(original)

        with patch.object(acquisition, "_clean_launch_pending", return_value=True):
            self.assertEqual(self.dispatch()["code"], runtime._LAUNCH_UNKNOWN)
        snapshot = runtime.NativeChrome9444.lifecycle_snapshot
        with patch.object(snapshot, "return_value", ("CONFLICT", *snapshot.return_value[1:])):
            with redirect_stderr(io.StringIO()) as log:
                self.assertEqual(self.dispatch()["code"], "SUPERVISOR_RETIREMENT_CUSTODY_UNVERIFIED")
            self.assertIn("SUPERVISOR_PROJECT_CUSTODY PROJECT_CHROME_UNVERIFIED", log.getvalue().splitlines())
        config_bytes = self.config.read_bytes()
        self.config.write_text(json.dumps(dict(json.loads(config_bytes), chrome_lifecycle="paused")), encoding="utf-8")
        with patch.dict(self.values, {runtime._ENROLLMENT_RECEIPT: None}):
            self.assertEqual(self.dispatch()["code"], "SUPERVISOR_RETIREMENT_MODE_UNVERIFIED")
            self.assertIsNone(self.values[runtime._ENROLLMENT_RECEIPT])
        self.assertEqual(self.values, registry)
        self.assertEqual(journal.read_bytes(), original)
        self.store.assert_not_called()
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()

    def test_live_direct_project_journal_retains_browser_matching_for_nonopening_native_row(self):
        journal, _ = self.stage_live_direct_project_replacement()
        runtime = self.runtime
        config = runtime._read_runtime_config(self.config, self.workspace)
        with closing(sqlite3.connect(journal)) as db, db:
            decision_id, raw = db.execute("SELECT decision_id, record FROM project_wakes ORDER BY rowid").fetchone()
            saved = runtime._ProjectReservation.read(raw, None)
            db.execute("UPDATE project_wakes SET record=? WHERE decision_id=?",
                       (replace(saved, opening=False).record(), decision_id))
        before = journal.read_bytes()
        proof = Mock(return_value=True)
        with self.assertRaisesRegex(runtime.RuntimeHold, "^PROJECT_JOURNAL_CONFLICT$"):
            runtime._verify_project_journal(config, frozen_send_custody=proof)
        proof.assert_not_called()
        matching_browser = Mock(return_value=saved.browser)
        runtime._verify_project_journal(config, replacement_browser=matching_browser, frozen_send_custody=proof)
        matching_browser.assert_called_once_with()
        proof.assert_called_once_with()
        self.assertEqual(journal.read_bytes(), before)

    def stopped_direct_project_archive(self, *, provenance="CURRENT_SOURCE_EXACT"):
        archive = json.dumps({
            "schema": "WakeHubSupervisorRetiredRun.v1", "run": self.values["Run"], "pid": 123, "created": 456,
            "mode": self.runtime._OPERATIONAL_TICK_V1, "source_provenance": provenance,
            "health": self.values["Health"], "startup": self.values["StartupReceipt"],
        }, separators=(",", ":"))
        return f"RetiredRun_{self.prior['nonce']}", archive

    def check_stopped_direct_project_start(self, *, new_desktop=False, new_session=False, cross_source=False):
        runtime = self.runtime
        process_exited = runtime._supervisor_process_exited
        journal, legacy = self.stage_stopped_direct_project(
            new_desktop=new_desktop, new_session=new_session, cross_source=cross_source)
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before = {path: path.read_bytes() for path in (journal, legacy, diagnostic)}
        old_run, old_health = (self.values[key] for key in ("Run", "Health"))
        archive_key, archive = self.stopped_direct_project_archive(
            provenance="GIT_HISTORY_REHASHED" if cross_source else "CURRENT_SOURCE_EXACT")
        if cross_source:
            self.assertNotEqual(self.prior["source_sha"], self.sha)
            self.assertNotEqual(self.prior["source_digest"], self.source)
            self.assertEqual(self.prior["sid"], self.owner[2])
            with closing(sqlite3.connect(journal)) as db:
                rows = [runtime._ProjectReservation.read(raw, None) for raw, in db.execute(
                    "SELECT record FROM project_wakes")]
            self.assertEqual(sorted(row.phase for row in rows), ["PRE_SEND"] * 3 + ["SEND_RESERVED"] * 16)
            self.assertTrue(all(row.native_staging and row.payload_sha256 for row in rows))
            self.assertEqual(json.loads(before[diagnostic])["phases"]["NATIVE_SEND"]["status"],
                             "PROJECT_POST_SEND_ROUTE_UNPROVEN")
        else:
            # Reuse the immutable archive even when the mailbox now has a later observation.
            self.values[archive_key] = archive
            self.prior_startup(observed_ns=99_000_000_000)
        send = self.mock(runtime.LocalChromeDoorbellAdapter, "project_decision_ui", side_effect=AssertionError)
        acquire = self.mock(runtime._SupervisorChrome, "_acquire_chrome", side_effect=AssertionError)
        held = set()

        @contextmanager
        def slot(name):
            self.assertNotIn(name, held)
            held.add(name)
            try:
                yield
            finally:
                held.remove(name)

        runtime._supervisor_slot.side_effect = slot
        original_start = self.launch.side_effect

        def start(nonce):
            self.assertEqual(held, {runtime._SUPERVISOR_DEPLOY_MUTEX})
            self.assertIsNone(self.values["Run"])
            self.assertIsNone(self.values["Health"])
            self.assertIsNone(self.values.get("UpgradePending"))
            self.assertEqual(self.values[archive_key], archive)
            self.assertNotEqual(nonce, self.prior["nonce"])
            return original_start(nonce)

        self.launch.side_effect = start
        original_store = self.store.side_effect

        def store(key, value):
            if key == "StartPending" and value is not None and "instance" not in json.loads(value):
                self.assertEqual(held, {runtime._SUPERVISOR_DEPLOY_MUTEX, runtime._SUPERVISOR_TICK_MUTEX})
                self.assertEqual((self.values[archive_key], self.values["Run"], self.values["Health"]),
                                 (archive, old_run, old_health))
            if key == archive_key:
                self.assertTrue(cross_source)
                self.assertEqual(held, {runtime._SUPERVISOR_DEPLOY_MUTEX, runtime._SUPERVISOR_TICK_MUTEX})
            original_store(key, value)

        self.store.side_effect = store
        if new_session:
            # The old PID now names a different process. Exercise the production identity comparison.
            kernel = SimpleNamespace(WaitForSingleObject=Mock(side_effect=AssertionError("Different process")))
            handle = self.mock(runtime, "_supervisor_process_handle", side_effect=lambda _: nullcontext((kernel, 1, 457)))
            self.exited.side_effect = process_exited
        with redirect_stderr(io.StringIO()) as log:
            receipt = self.dispatch()
        self.assertEqual(receipt["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED", log.getvalue())
        self.assertFalse(receipt["wake_sent"])
        self.assertEqual([mode for mode in self.modes if mode in {"install", "migrate", "start"}], ["start"])
        self.launch.assert_called_once()
        self.stop.assert_not_called()
        self.spawn.assert_not_called()
        send.assert_not_called()
        acquire.assert_not_called()
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertIsNone(self.values["StartPending"])
        run = json.loads(self.values["Run"])
        health = json.loads(self.values["Health"])
        self.assertEqual((run["session"], run["desktop"], run["sid"]), (self.owner[1], self.desktop, self.owner[2]))
        for key in ("source_sha", "source_digest", "session", "desktop", "nonce"):
            self.assertEqual(run[key], health[key])
        self.assertEqual((run["source_sha"], run["source_digest"], health["health"], health["pid"]),
                         (self.sha, self.source, "CHROME_ABSENT", 124))
        self.assertEqual(self.values[archive_key], archive)
        self.assertEqual(self.exited.call_args_list, [call(123, 456)] * 3)
        if new_session:
            self.assertEqual(handle.call_args_list, [call(123)] * 3)
            kernel.WaitForSingleObject.assert_not_called()
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        self.launch.assert_called_once()

    def test_stopped_direct_project_retains_native_send_custody_with_new_logon(self):
        self.check_stopped_direct_project_start(new_desktop=True)

    def test_stopped_direct_project_retains_native_send_custody_with_chrome_absent(self):
        self.check_stopped_direct_project_start()

    def test_stopped_direct_project_retains_native_send_custody_after_pid_reuse(self):
        self.check_stopped_direct_project_start(new_session=True)

    def test_stopped_direct_project_rehashes_native_predecessor_across_source_and_session(self):
        self.check_stopped_direct_project_start(new_session=True, cross_source=True)

    def test_stopped_direct_project_rejects_unproved_native_predecessor(self):
        journal, legacy = self.stage_stopped_direct_project(
            new_session=True, cross_source=True, prior_source=self.DIRECT_PROJECT_PRIOR_SOURCE,
            target_source=self.DIRECT_PROJECT_TARGET_SOURCE)
        runtime = self.runtime
        paths = (journal, legacy, journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME))
        before = {path: path.read_bytes() for path in paths}
        original = dict(self.values)
        send = self.mock(runtime.LocalChromeDoorbellAdapter, "project_decision_ui", side_effect=AssertionError)
        acquire = self.mock(runtime._SupervisorChrome, "_acquire_chrome", side_effect=AssertionError)
        for key in ("Run", "Health"):
            self.values[key] = json.dumps(dict(json.loads(original[key]), source_digest="0" * 64))
        wrong_pin = dict(self.values)
        self.assertEqual(self.dispatch()["code"], "SOURCE_CUSTODY_UNVERIFIED")
        self.assertEqual(self.values, wrong_pin)

        # The exact historical tree before the protected tick fence was introduced.
        for key in ("Run", "Health"):
            self.values[key] = json.dumps(dict(
                json.loads(original[key]), source_sha="3f07dddb9ba785875639eedf2d30e121989c27e2",
                source_digest="1e1cb37521fbf02bb84e85d429a76239f2d7d2cda6aa64662339feace50d3a8f"))
        unfenced = dict(self.values)
        tick_fence = self.mock(hostops, "_prior_operational_tick_fence", wraps=hostops._prior_operational_tick_fence)
        self.assertEqual(self.dispatch()["code"], "SOURCE_CUSTODY_UNVERIFIED")
        tick_fence.assert_called_once()
        self.assertEqual(self.values, unfenced)
        self.assertEqual({path: path.read_bytes() for path in paths}, before)
        self.store.assert_not_called()
        self.stop.assert_not_called()
        self.launch.assert_not_called()
        self.spawn.assert_not_called()
        send.assert_not_called()
        acquire.assert_not_called()

    def test_cold_start_registry_faults_preserve_predecessor_and_pending(self):
        journal, legacy = self.stage_stopped_direct_project()
        runtime = self.runtime
        original = dict(self.values)
        archive_key, archive = self.stopped_direct_project_archive()
        nonce = "1" * 32
        # Assert the exact registry bytes written for the initial reservation.
        pending_pins = {
            "source_sha": self.sha, "source_digest": self.source, "config_digest": self.config_pin,
            "config": str(self.config), "desktop": self.desktop, "session": self.owner[1], "sid": self.owner[2],
            "comment": self.approval["comment"]["id"], "nonce": nonce,
        }
        writes = [
            (archive_key, archive), ("StartPending", json.dumps(pending_pins)), ("Health", None), ("Run", None),
            ("Health", original["Health"]), ("Run", original["Run"]), ("StartPending", None),
        ]
        readbacks = {
            0: (archive_key, "StartupReceipt"),
            1: (archive_key, "StartPending", "Run", "Health", "UpgradePending"),
            2: ("StartPending", archive_key, "Run", "Health", "UpgradePending"),
            3: ("Health", "Run", "StartPending", "UpgradePending", archive_key),
            4: ("StartPending", "Run", "Health", "UpgradePending", archive_key),
            5: ("Health", "Run", "StartPending", "UpgradePending", archive_key),
            6: ("Run", "Health", archive_key, "StartPending", "UpgradePending"),
            7: ("StartPending",),
        }
        boundaries = [("store", step, key) for step, (key, _) in enumerate(writes, 1)]
        boundaries += [("read", step, key) for step, keys in readbacks.items() for key in keys]
        files = (journal, legacy, journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME))
        before = {path: path.read_bytes() for path in files}
        self.mock(hostops.secrets, "token_hex", return_value=nonce)
        self.launch.side_effect = None
        self.launch.return_value = "NOT_ATTEMPTED"

        for boundary in boundaries:
            edges = ("before", "after", "mismatch") if boundary[0] == "read" and boundary[1] else ("before", "after")
            for edge in edges:
                with self.subTest(boundary=boundary, edge=edge):
                    self.values.clear()
                    self.values.update(original)
                    self.modes.clear()
                    self.launch.reset_mock()
                    persisted = []
                    fault_reached = False

                    def interrupt(operation, step, key, position):
                        nonlocal fault_reached
                        if (operation, step, key) == boundary and position == edge:
                            fault_reached = True
                            raise OSError("Cold start registry fault")

                    def store(key, value):
                        step = len(persisted) + 1
                        interrupt("store", step, key, "before")
                        self.values[key] = value
                        persisted.append((key, value))
                        interrupt("store", step, key, "after")

                    def read(key):
                        nonlocal fault_reached
                        step = len(persisted)
                        interrupt("read", step, key, "before")
                        value = self.values.get(key)
                        interrupt("read", step, key, "after")
                        if boundary == ("read", step, key) and edge == "mismatch":
                            fault_reached = True
                            return "Stale readback" if value is None else None
                        return value

                    with (patch.object(runtime, "_store_supervisor_deployment_value", side_effect=store),
                          patch.object(runtime, "_supervisor_deployment_value", side_effect=read)):
                        self.assertEqual(self.dispatch()["status"], "HOLD")
                    self.assertTrue(fault_reached)
                    kind, step, _ = boundary
                    committed = step - int(kind == "store" and edge == "before")
                    self.assertEqual(persisted, writes[:committed])
                    self.assertEqual(self.values, original | dict(writes[:committed]))
                    for prefix in range(committed + 1):
                        snapshot = original | dict(persisted[:prefix])
                        if snapshot["Run"] != original["Run"] or snapshot["Health"] != original["Health"]:
                            self.assertEqual(snapshot[archive_key], archive)
                            self.assertEqual(snapshot["StartPending"], writes[1][1])
                    starts = int(step > 4)
                    self.assertEqual(self.modes.count("start"), starts)
                    self.assertEqual(self.launch.call_count, starts)
                    if self.values.get("StartPending") is not None:
                        held = dict(self.values)
                        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
                        self.assertEqual(self.values, held)
                        self.assertEqual(self.modes.count("start"), starts)
                    self.assertEqual({path: path.read_bytes() for path in files}, before)
        self.stop.assert_not_called()
        self.spawn.assert_not_called()

    def test_cold_start_archive_conflict_keeps_original_registry_values(self):
        self.stage_stopped_direct_project()
        archive_key, archive = self.stopped_direct_project_archive()
        for field, value in (("run", "{}"), ("health", "{}"), ("source_provenance", "GIT_HISTORY_REHASHED"),
                             ("startup", {}), ("pid", 124), ("created", 457), ("mode", "invalid")):
            with self.subTest(field=field):
                self.values[archive_key] = json.dumps(dict(json.loads(archive), **{field: value}),
                                                      separators=(",", ":"))
                before = dict(self.values)
                self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
                self.assertEqual(self.values, before)
        self.values[archive_key] = "{"
        before = dict(self.values)
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        self.assertEqual(self.values, before)
        self.store.assert_not_called()
        self.launch.assert_not_called()
        self.stop.assert_not_called()

    def test_cold_start_restores_only_determinate_no_attempt_with_quiescent_task(self):
        self.stage_stopped_direct_project()
        archive_key, archive = self.stopped_direct_project_archive()
        original = dict(self.values)
        for reply, state, drift, code in (
            ("NOT_ATTEMPTED", "READY", {}, "SUPERVISOR_START_NOT_ATTEMPTED"),
            ("MISSING", "MISSING", {}, "SUPERVISOR_START_NOT_ATTEMPTED"),
            ("CONFLICT", "READY", {}, "SUPERVISOR_TASK_CONFLICT"),
            ("CONFLICT", "CONFLICT", {}, "SUPERVISOR_ACTIVE_UNVERIFIED"),
            ("NOT_ATTEMPTED", "BUSY", {}, "SUPERVISOR_ACTIVE_UNVERIFIED"),
            ("NOT_ATTEMPTED", self.instance, {}, "SUPERVISOR_ACTIVE_UNVERIFIED"),
            ("NOT_ATTEMPTED", "READY", {"Run": "new evidence"}, "SUPERVISOR_START_UNKNOWN"),
            ("NOT_ATTEMPTED", "READY", {"Health": "new evidence"}, "SUPERVISOR_START_UNKNOWN"),
            ("NOT_ATTEMPTED", "READY", {archive_key: "changed archive"}, "SUPERVISOR_START_UNKNOWN"),
            ("lost reply", "READY", {}, "SUPERVISOR_START_UNKNOWN"),
            ("invalid GUID", "READY", {}, "SUPERVISOR_RUNTIME_UNAVAILABLE"),
        ):
            with self.subTest(reply=reply, state=state, drift=drift):
                self.values.clear()
                self.values.update(original)
                self.state = "READY"
                self.modes.clear()
                self.launch.reset_mock()
                self.store.reset_mock()
                pending = None

                def start(nonce):
                    nonlocal pending
                    pending = self.values["StartPending"]
                    self.state = state
                    self.values.update(drift)
                    if reply == "lost reply":
                        raise OSError("RunEx reply lost")
                    return reply

                self.launch.side_effect = start
                self.assertEqual(self.dispatch()["code"], code)
                self.launch.assert_called_once()
                if reply in {"NOT_ATTEMPTED", "MISSING", "CONFLICT"} and state in {"READY", "MISSING"} and not drift:
                    self.assertEqual(self.values, original | {archive_key: archive, "StartPending": None})
                    self.assertEqual(self.store.call_args_list[-3:], [
                        call("Health", original["Health"]), call("Run", original["Run"]), call("StartPending", None),
                    ])
                else:
                    self.assertIsNotNone(pending)
                    self.assertEqual(self.values, original | {
                        archive_key: archive, "Run": None, "Health": None, "StartPending": pending,
                    } | drift)
                    self.assertNotIn(call("StartPending", None), self.store.call_args_list)
                    self.assertEqual(self.dispatch()["status"], "HOLD")
                    self.launch.assert_called_once()
                self.assertEqual(self.modes.count("start"), 1)
        self.stop.assert_not_called()
        self.spawn.assert_not_called()

    def test_direct_project_live_predecessor_cannot_retire_across_sessions(self):
        journal, _ = self.stage_stopped_direct_project(new_session=True)
        self.state = self.instance
        self.active.return_value = True
        self.values.pop(self.runtime._ENROLLMENT_INTENT)
        self.values.pop(self.runtime._ENROLLMENT_RECEIPT)
        before, registry = journal.read_bytes(), dict(self.values)

        def stop(pid, created, executable, owner, reserve):
            self.assertEqual((pid, created, executable, owner), (
                123, 456, self.executable, (self.owner[0], self.prior["session"], self.owner[2])))
            reserve()
            self.stop_effect(pid, created)

        self.stop.side_effect = stop
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.stop.assert_called_once()
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()
        self.store.assert_not_called()
        self.assertEqual((journal.read_bytes(), self.values), (before, registry))

    def test_stopped_direct_project_holds_when_predecessor_or_authority_is_unproven(self):
        journal, _ = self.stage_stopped_direct_project(new_desktop=True)
        runtime = self.runtime
        before = dict(self.values)
        original = journal.read_bytes()
        health = json.loads(before["Health"])
        registry_faults = {
            "missing health": {"Health": None},
            "malformed health": {"Health": "{"},
            "foreign health": {"Health": json.dumps(dict(health, nonce="0" * 32))},
            "wrong pin": {"Health": json.dumps(dict(health, desktop=self.desktop))},
            "foreign SID": {"Run": json.dumps(dict(self.prior, sid=self.owner[2] + "5"))},
            "pending start": {"StartPending": json.dumps(self.deployment_intent("1" * 32))},
            "malformed upgrade": {"UpgradePending": "{"},
            "unresolved enrollment": self.project_transition_mailbox("orphan-unknown"),
            "project setup": {runtime._PROJECT_SETUP_START: "unresolved"},
        }
        for fault, changes in registry_faults.items():
            with self.subTest(fault=fault):
                self.values.clear()
                self.values.update(before | changes)
                self.assertEqual(self.dispatch()["status"], "HOLD")
                self.assertEqual(self.values, before | changes)

        self.values.clear()
        self.values.update(before)
        for mock, values in (
            (self.exited, [False, [True, False]]),
            (self.active, [True]),
            (self.owner_session, [[(self.owner, self.desktop)] * 2 + [(self.owner, "8" * 64)]]),
            (acquisition._clean_launch_pending, [True]),
            (acquisition._clean_pending, [True]),
            (hostops._persistent_clean_source, [[self.source] * 3 + ["8" * 64]]),
        ):
            for value in values:
                with self.subTest(probe=mock._mock_name, value=value):
                    previous = mock.side_effect
                    try:
                        mock.side_effect = value if isinstance(value, list) else lambda *_a, **_k: value
                        self.assertEqual(self.dispatch()["status"], "HOLD")
                    finally:
                        mock.side_effect = previous
                    self.assertEqual(self.values, before)
        self.state = "BUSY"
        self.assertEqual(self.dispatch()["status"], "HOLD")
        self.state = "READY"

        @contextmanager
        def busy_tick(name):
            if name == runtime._SUPERVISOR_TICK_MUTEX:
                raise runtime.RuntimeHold("SUPERVISOR_ACTIVE")
            yield

        with patch.object(runtime, "_supervisor_slot", side_effect=busy_tick):
            self.assertEqual(self.dispatch()["status"], "HOLD")
        # Change the selected configuration after the initial custody read.
        deployments = count()

        def drifting_config(*args):
            if next(deployments) >= 3:
                return "8" * 64, True
            return self.read_deployment_config(*args)

        with patch.object(runtime, "_deployment_config", side_effect=drifting_config):
            self.assertEqual(self.dispatch()["code"], "LOCAL_CONFIG_CHANGED")
        self.approval["comment"]["user"]["login"] = "different-user"
        self.assertEqual(self.dispatch()["status"], "BLOCKED")
        self.assertEqual(self.values, before)
        self.assertEqual(journal.read_bytes(), original)
        self.store.assert_not_called()
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()

    def test_stopped_direct_project_holds_for_journal_or_launch_custody_conflicts(self):
        journal, _ = self.stage_stopped_direct_project()
        runtime = self.runtime
        before = dict(self.values)
        original = journal.read_bytes()
        with closing(sqlite3.connect(journal)) as db:
            decision_id, raw = db.execute("SELECT decision_id, record FROM project_wakes ORDER BY rowid").fetchone()
            execution_id, = db.execute("SELECT execution_id FROM execution_requests").fetchone()
            chrome, = db.execute("SELECT record FROM chrome_lifecycle").fetchone()
        saved = runtime._ProjectReservation.read(raw, None)
        config = runtime._read_runtime_config(self.config, self.workspace)
        with self.assertRaisesRegex(runtime.RuntimeHold, "^PROJECT_JOURNAL_CONFLICT$"):
            runtime._verify_project_journal(config, replacement_browser=lambda: ("1" * 64, "2" * 64, 125))
        target = saved.selection.project_url.removesuffix("/project") + "/c/00000000-0000-0000-0000-000000000099"
        mutations = [
            ("UPDATE project_wakes SET record=? WHERE decision_id=?", (record, decision_id))
            for record in (
                replace(saved, payload_sha256="f" * 64).record(),
                replace(saved, selection=runtime.ProjectSelection("g-p-other")).record(),
                replace(saved, opening=False).record(),
                replace(saved, browser=None).record(),
                runtime._ProjectReservation(saved.selection, "CREATE_RESERVED").record(),
                json.dumps(dict(json.loads(raw), document="invalid")),
            )
        ] + [
            ("UPDATE project_wakes SET record=?, chat_id=? WHERE decision_id=?", (
                runtime._ProjectReservation(saved.selection, "TARGET_BOUND", chat_url=target).record(),
                saved.selection.chat_id(target), decision_id)),
            ("UPDATE project_wakes SET packet_id=? WHERE decision_id=?", ("0" * 64, decision_id)),
            ("DELETE FROM decision_demands WHERE decision_id=?", (decision_id,)),
            ("UPDATE identity SET registration=?", (json.dumps(asdict(replace(
                self.project_registration, source_sha="f" * 40)), sort_keys=True),)),
            ("UPDATE chrome_lifecycle SET record=?", (json.dumps(dict(
                json.loads(chrome), process=None, launch="REQUESTED",
                request={"desktop": self.desktop, "task": "f" * 64, "after": 1})),)),
            ("INSERT INTO decision_outbox VALUES (?, ?, NULL, ?, 'UNKNOWN')", ("fixture", execution_id, "{}")),
        ]
        for statement, args in mutations:
            with self.subTest(statement=statement, args=args):
                with closing(sqlite3.connect(journal)) as db, db:
                    db.execute(statement, args)
                modified = journal.read_bytes()
                self.assertEqual(self.dispatch()["status"], "HOLD")
                self.assertEqual(self.values, before)
                self.assertEqual(journal.read_bytes(), modified)
                journal.write_bytes(original)
        self.store.assert_not_called()
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()

    def stage_project_ef02_deployment(self):
        journal, _, _ = self.stage_same_source_project_transition()
        self.stage_project_transition_journals(journal)
        runtime = self.runtime
        self.prior.update(config=str(self.config), config_digest=self.config_pin, comment=1000)
        self.values["Run"] = json.dumps(self.prior)
        self.publish_health(mode=runtime._OPERATIONAL_TICK_V1)
        scope = dict(hostops._PROJECT_EF02_SELECTION)
        approval = self.approval = event("write", self.op, {"standing_ef02": scope})
        owner = scope["creator_id"]
        approval["repository"].update(id=scope["repository_id"], default_branch="main")
        approval["repository"]["owner"]["id"] = owner
        approval["issue"]["id"] = 77
        for user in (approval["issue"]["user"], approval["comment"]["user"], approval["sender"]):
            user["id"] = owner
        approved = "2026-12-04T00:00:01Z"
        approval["comment"].update(id=1001, created_at=approved, updated_at=approved)
        self.approval_proof = self.mock(runtime, "_verify_owner_write_issue")
        self.env["AI_COMMERCE_GITHUB_READ_TOKEN"] = "PRIVATE fixture credential"
        repo = f"{runtime._API}/repos/{runtime.REPOSITORY}"
        self.provider = self.mock(runtime.GitHubRestArtifactAuthority, "_read_json", side_effect=lambda url, *_a, **_k: {
            repo: {"id": scope["repository_id"], "owner": {"id": owner, "login": hostops.OWNER},
                   "full_name": runtime.REPOSITORY, "default_branch": "main"},
            f"{repo}/actions/workflows/{scope['workflow_id']}": {
                "id": scope["workflow_id"], "state": "active", "path": ".github/workflows/issue-ingress.yml"},
        }[url])

        def snapshot(path, *_):
            content = path.read_bytes()
            return json.loads(content), content

        self.mock(runtime, "_read_owned_json_snapshot", side_effect=snapshot)
        self.held = set()

        @contextmanager
        def slot(name):
            self.assertNotIn(name, self.held)
            self.held.add(name)
            try:
                yield
            finally:
                self.held.remove(name)

        runtime._supervisor_slot.side_effect = slot
        self.publish_delta = self.mock(runtime, "_install_project_file", side_effect=self.publish_project_ef02_delta)
        return journal, dict(scope, not_before=approved)

    def publish_project_ef02_delta(self, path, root, sid, payload, authorize, *, expected_standing_ef02_predecessor):
        runtime = self.runtime
        self.assertEqual(self.held, {runtime._SUPERVISOR_DEPLOY_MUTEX, runtime._SUPERVISOR_TICK_MUTEX})
        self.assertEqual((path, root, sid), (self.config, self.workspace, self.owner[2]))
        upgrade = hostops._parse_supervisor_upgrade(runtime, self.values["UpgradePending"])
        self.assertEqual(upgrade["run"], self.values["Run"])
        self.assertEqual(upgrade["project_ef02_before"], runtime.bytes_digest(expected_standing_ef02_predecessor))
        self.assertEqual(self.state, "READY")
        self.assertIsNone(self.values.get("StartPending"))
        authorize()
        self.assertEqual(path.read_bytes(), expected_standing_ef02_predecessor)
        path.write_bytes(payload)
        self.config_pin = self.read_deployment_config(self.config, self.workspace, self.owner)[0]

    def test_project_ef02_uses_original_scope_after_interrupted_publication(self):
        journal, scope = self.stage_project_ef02_deployment()
        runtime = self.runtime
        current = runtime._read_runtime_config(self.config, self.workspace)
        self.mock(runtime, "_owned_chrome_process", return_value=("b" * 64, 125))
        chrome, _ = runtime._observe_only_config(self.config, self.workspace, self.owner, lambda: False, protected=True)
        browser = runtime.digest([runtime._chrome_scope(self.owner[0], self.owner[2], chrome.sender.environment),
                                  self.desktop]), "b" * 64, 125
        with closing(sqlite3.connect(journal)) as db, db:
            txn, packet = self.stage_project_transition_packet(current, db)
            request = runtime._ProjectDoorbell.for_packet(
                replace(current.registration.binding, chat_url=current.project.project_url),
                current.project, runtime._ProjectReservation.id_for(packet, current.project), packet,
                continuation=runtime._project_wake_preview(db, current.registration, packet))
            saved = runtime._ProjectReservation(current.project, "SEND_RESERVED", document="d" * 64,
                                               payload_sha256=runtime.bytes_digest(request.canonical_bytes),
                                               opening=True, browser=browser, native_staging=True)
            runtime._write_project_wake(txn, packet, saved, start=True)
        before = self.config.read_bytes(), journal.read_bytes()

        def interrupt(*args, **kwargs):
            self.publish_project_ef02_delta(*args, **kwargs)
            raise OSError("offline fixture interruption after publication")

        self.publish_delta.side_effect = interrupt
        self.assertNotEqual(self.dispatch()["status"], "OBSERVED")
        target = dict(json.loads(before[0]))
        target["ui_delivery"]["standing_ef02"] = scope
        published = self.config.read_bytes()
        self.assertEqual(json.loads(published), target)
        self.assertEqual(journal.read_bytes(), before[1])
        self.launch.assert_not_called()

        reserved = dict(self.values)
        self.approval["comment"]["id"] += 1
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_APPROVAL_UNVERIFIED")
        self.assertEqual(self.values, reserved)
        self.approval["comment"]["id"] -= 1
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFIGURED")
        self.assertEqual(json.loads(self.values["Run"])["config_digest"], self.config_pin)
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.approval["comment"].update(id=1002, created_at="2026-12-04T00:03:01Z", updated_at="2026-12-04T00:03:01Z")
        self.env["GITHUB_RUN_ATTEMPT"] = "1"
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFIGURED")
        self.assertEqual((self.config.read_bytes(), journal.read_bytes()), (published, before[1]))
        self.stop_effect.assert_called_once()
        self.publish_delta.assert_called_once()
        self.launch.assert_called_once()
        self.assertTrue({"install", "migrate"}.isdisjoint(self.modes))

    def select_project_issue_grant(self):
        journal, _ = self.stage_project_ef02_deployment()
        self.issue_params = {"standing_issue": {
            "repository_id": 1435558901, "creator_id": 301941572, "title_prefix": "[WAKEHUB REVIEW] ",
        }}
        self.approval["issue"]["body"] = event("write", self.op, self.issue_params)["issue"]["body"]
        return journal

    def publish_issue_config_fixture(self, path, root, sid, payload, authorize, *, authorize_prepare,
                                     expected_issue_config_predecessor):
        runtime = self.runtime
        self.assertEqual(self.held, {runtime._SUPERVISOR_DEPLOY_MUTEX, runtime._SUPERVISOR_TICK_MUTEX})
        self.assertEqual((path, root, sid), (self.config, self.workspace, self.owner[2]))
        self.assertIsNone(self.values.get("StartPending"))
        self.assertIsNone(self.values.get("UpgradePending"))
        predecessor, params, approved = expected_issue_config_predecessor
        self.assertEqual(params, self.issue_params)
        self.assertEqual(approved, self.approval["comment"]["created_at"])
        authorize_prepare()
        authorize()
        self.assertEqual(path.read_bytes(), predecessor)
        pending = json.loads(self.values["Run"])["project_issue_config"]
        self.assertEqual(pending["before"], runtime.bytes_digest(predecessor))
        self.assertEqual(pending["after"], runtime.bytes_digest(payload))
        path.write_bytes(payload)

    def test_live_project_issue_grant_reconciles_exact_target_without_restarting(self):
        journal = self.select_project_issue_grant()
        original = self.config.read_bytes(), journal.read_bytes(), dict(self.values)

        def lose_publication_reply(*args, **kwargs):
            self.publish_issue_config_fixture(*args, **kwargs)
            raise OSError("offline lost reply")

        self.publish_delta.side_effect = lose_publication_reply
        self.approval["comment"]["updated_at"] = "2026-12-04T00:00:02Z"
        self.assertEqual(self.dispatch()["code"], "PROJECT_ISSUE_APPROVAL_UNVERIFIED")
        self.assertEqual((self.config.read_bytes(), journal.read_bytes(), self.values), original)
        self.approval["comment"]["updated_at"] = self.approval["comment"]["created_at"]
        self.assertEqual(self.dispatch()["code"], "PROJECT_ISSUE_CONFIG_PUBLICATION_UNVERIFIED")
        target = self.config.read_bytes()
        source = json.loads(target)
        self.assertEqual(source["ui_delivery"]["standing_issue"], dict(
            self.issue_params["standing_issue"], not_before=self.approval["comment"]["created_at"]))
        self.assertNotIn("owner_decision_ingress", source)

        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.config.write_bytes(target + b" ")
        self.assertEqual(self.dispatch()["code"], "PROJECT_ISSUE_CONFIG_PUBLICATION_UNVERIFIED")
        self.config.write_bytes(target)
        receipt = self.dispatch()
        self.assertEqual(receipt["code"], "PROJECT_ISSUE_SCOPE_CONFIGURED")
        self.assertFalse(receipt["wake_sent"])
        self.assertFalse(receipt["exact_chat_verified"])
        run = json.loads(self.values["Run"])
        settled = run.pop("project_issue_config")
        self.assertEqual(settled["sha256"], self.runtime.bytes_digest(target))
        self.assertEqual(run, json.loads(original[2]["Run"]))
        self.assertEqual(self.values["Health"], original[2]["Health"])
        self.assertEqual(self.dispatch()["code"], "PROJECT_ISSUE_SCOPE_CONFIGURED")
        self.assertEqual((self.config.read_bytes(), journal.read_bytes()), (target, original[1]))
        self.publish_delta.assert_called_once()
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()

    def test_first_project_issue_grant_uses_existing_source_replacement_before_publication(self):
        journal = self.select_project_issue_grant()
        original = self.config.read_bytes(), journal.read_bytes()
        self.sha = self.env["GITHUB_SHA"] = "f" * 40
        self.source = hostops._persistent_clean_source.return_value = "f" * 64
        self.mock(hostops, "_verify_prior_supervisor_source", return_value="GIT_HISTORY_REHASHED")
        self.publish_delta.side_effect = self.publish_issue_config_fixture

        def start(nonce):
            self.assertEqual(self.config.read_bytes(), original[0])
            self.state = "baada257-28df-48ab-8af9-c61e1d86d41a"
            self.publish_health(nonce=nonce, pid=124, created=999, mode=self.runtime._OPERATIONAL_TICK_V1)
            return self.state

        self.launch.side_effect = start
        self.assertEqual(self.dispatch()["code"], "PROJECT_ISSUE_SCOPE_CONFIGURED")
        run = json.loads(self.values["Run"])
        self.assertEqual(run["source_sha"], self.sha)
        self.assertEqual(self.runtime.digest([str(self.config), json.loads(original[0])]), run["config_digest"])
        self.assertEqual(json.loads(self.values["Health"])["config_digest"], run["config_digest"])
        self.assertEqual(journal.read_bytes(), original[1])
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()
        self.publish_delta.assert_called_once()

    def test_project_ef02_resume_rejects_old_byte_drift_and_reconciles_lost_start_reply(self):
        journal, scope = self.stage_project_ef02_deployment()
        old, journal_bytes = self.config.read_bytes(), journal.read_bytes()
        self.publish_delta.side_effect = OSError("offline fixture interruption before publishing")
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_CONFIG_PUBLICATION_UNVERIFIED")
        self.assertEqual(self.config.read_bytes(), old)

        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.config.write_bytes(old + b" ")
        self.assertEqual(self.dispatch()["code"], "LOCAL_CONFIG_CHANGED")
        self.launch.assert_not_called()
        self.config.write_bytes(old)
        self.publish_delta.side_effect = self.publish_project_ef02_delta
        start = self.launch.side_effect

        def lose_start_reply(nonce):
            start(nonce)
            raise OSError("offline fixture interruption after starting")

        self.launch.side_effect = lose_start_reply
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        self.assertIsNotNone(self.values["StartPending"])
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFIGURED")
        self.assertEqual(json.loads(self.config.read_bytes())["ui_delivery"]["standing_ef02"], scope)
        self.assertEqual(journal.read_bytes(), journal_bytes)
        self.stop_effect.assert_called_once()
        self.launch.assert_called_once()

    def test_project_ef02_holds_without_writing_on_approval_scope_or_source_failure(self):
        journal, scope = self.stage_project_ef02_deployment()
        before = self.config.read_bytes(), journal.read_bytes(), dict(self.values)
        self.approval_proof.side_effect = self.runtime.RuntimeHold("PROJECT_EF02_APPROVAL_UNVERIFIED")
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_APPROVAL_UNVERIFIED")
        self.approval_proof.side_effect = None
        for field, value in (("repository_id", 1), ("creator_id", 1), ("workflow_id", 1), ("batch_prefix", "any_"),
                             ("title_prefix", "[EF02] "), ("not_before", scope["not_before"])):
            params = dict(hostops._PROJECT_EF02_SELECTION, **{field: value})
            with self.subTest(field=field), self.assertRaisesRegex(hostops.Denied, "INVALID_PARAMETERS"):
                hostops.parse_event(event("write", self.op, {"standing_ef02": params}), "write")
        token = self.env.pop("AI_COMMERCE_GITHUB_READ_TOKEN")
        with patch.object(self.runtime, "_project_user_env", return_value=None):
            self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_READ_CREDENTIAL_MISSING")
        self.provider.assert_not_called()
        self.env["AI_COMMERCE_GITHUB_READ_TOKEN"] = token
        self.provider.side_effect = TimeoutError("PRIVATE provider details")
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_PROVIDER_READ_BLOCKED")
        self.assertEqual((self.config.read_bytes(), journal.read_bytes(), self.values), before)
        journal.unlink()
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_JOURNAL_ABSENT")
        self.assertFalse(journal.exists())

        conflicting = json.loads(before[0])
        conflicting["ui_delivery"]["standing_ef02"] = dict(scope, batch_prefix="other_")
        self.config.write_text(json.dumps(conflicting), encoding="utf-8")
        conflict = self.config.read_bytes()
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFLICT")
        self.assertEqual((self.config.read_bytes(), self.values), (conflict, before[2]))
        self.store.assert_not_called()
        self.stop.assert_not_called()
        self.publish_delta.assert_not_called()
        self.launch.assert_not_called()

    def test_project_workflow_completion_selector_parse_event_and_deploy_lifecycle(self):
        journal, legacy_scope = self.stage_project_ef02_deployment()
        generic_sel = dict(hostops._PROJECT_WORKFLOW_COMPLETION_SELECTION)

        # 1. Source-level parse_event accepts exact legacy and exact broad selector, rejects all invalid variants.
        for valid_sel in (hostops._PROJECT_EF02_SELECTION, generic_sel, dict(generic_sel, clear_pending=True)):
            parsed = hostops.parse_event(event("write", self.op, {"standing_ef02": valid_sel}), "write")
            self.assertEqual(parsed["parameters"], {"standing_ef02": valid_sel})
        for bad_params in (
            {"standing_ef02": dict(hostops._PROJECT_EF02_SELECTION, title_prefix="[EF02] ")},
            {"standing_ef02": dict(hostops._PROJECT_EF02_SELECTION, batch_prefix="")},
            {"standing_ef02": dict(generic_sel, batch_prefix="any_")},
            {"standing_ef02": dict(generic_sel, title_prefix="[EF02] [OTHER] ")},
            {"standing_ef02": dict(generic_sel, repository_id=1)},
            {"standing_ef02": dict(generic_sel, creator_id=1)},
            {"standing_ef02": dict(generic_sel, workflow_id=1)},
            {"standing_ef02": dict(generic_sel, workflow_id=True)},
            {"standing_ef02": dict(generic_sel, completion_not_before="2026-12-09T00:00:01Z")},
            {"standing_ef02": {k: v for k, v in generic_sel.items() if k != "batch_prefix"}},
            {"standing_ef02": generic_sel, "extra": True},
            {"standing_ef02": "invalid"},
            {"standing_ef02": dict(hostops._PROJECT_EF02_SELECTION, clear_pending=True)},
            {"standing_ef02": dict(generic_sel, clear_pending=False)},
            {"standing_ef02": dict(generic_sel, clear_pending=1)},
            {"standing_ef02": dict(generic_sel, clear_pending="true")},
            {"standing_ef02": dict(generic_sel, clear_pending=True, extra=True)},
        ):
            with self.subTest(bad_params=bad_params), self.assertRaisesRegex(hostops.Denied, "INVALID_PARAMETERS"):
                hostops.parse_event(event("write", self.op, bad_params), "write")

        # 2. Generic activation before legacy standing_ef02 exists is rejected without mutating config.
        before_no_legacy = self.config.read_bytes(), journal.read_bytes(), dict(self.values)
        self.approval["issue"]["body"] = event("write", self.op, {"standing_ef02": generic_sel})["issue"]["body"]
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_EXISTING_PROJECT_REQUIRED")
        self.assertEqual((self.config.read_bytes(), journal.read_bytes(), self.values), before_no_legacy)

        # 3. Install legacy standing_ef02 with non-normalized formatting to verify unrelated bytes are preserved.
        legacy_raw = json.loads(self.config.read_bytes())
        legacy_raw["ui_delivery"]["standing_ef02"] = legacy_scope
        pretty_legacy = json.dumps(legacy_raw, indent=2, sort_keys=False).encode("utf-8") + b"\n"
        self.config.write_bytes(pretty_legacy)
        self.config_pin = self.read_deployment_config(self.config, self.workspace, self.owner)[0]
        self.prior.update(config=str(self.config), config_digest=self.config_pin, comment=1000)
        self.values["Run"] = json.dumps(self.prior)
        self.publish_health(mode=self.runtime._OPERATIONAL_TICK_V1)

        # 4. Old/equal cutoff (<= legacy not_before) is rejected without mutating config.
        self.approval["comment"].update(id=1001, created_at=legacy_scope["not_before"],
                                        updated_at=legacy_scope["not_before"])
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFLICT")
        self.assertEqual(self.config.read_bytes(), pretty_legacy)

        # 5. Fresh explicit generic activation: interrupted publication -> rejected wrong comment -> attempt 2 recovery.
        cutoff = "2026-12-09T00:00:01Z"
        self.approval["comment"].update(id=1001, created_at=cutoff, updated_at=cutoff)
        journal_before = journal.read_bytes()

        def interrupt(*args, **kwargs):
            self.publish_project_ef02_delta(*args, **kwargs)
            raise OSError("offline interruption after generic config publication")

        self.publish_delta.side_effect = interrupt
        self.assertNotEqual(self.dispatch()["status"], "OBSERVED")
        published = self.config.read_bytes()
        self.assertIn(b'\n  "schema": "WakeHubRuntimeR1.v1"', published)
        self.assertEqual(json.loads(published)["ui_delivery"]["standing_ef02"],
                         dict(legacy_scope, completion_not_before=cutoff))
        self.assertEqual(journal.read_bytes(), journal_before)
        self.launch.assert_not_called()

        reserved = dict(self.values)
        self.approval["comment"]["id"] += 1
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_APPROVAL_UNVERIFIED")
        self.assertEqual(self.values, reserved)
        self.approval["comment"]["id"] -= 1
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFIGURED")
        self.assertEqual(json.loads(self.values["Run"])["config_digest"], self.config_pin)
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])

        # 6. Repeated generic selection retains original cutoff; legacy selection never downgrades it.
        self.env["GITHUB_RUN_ATTEMPT"] = "1"
        self.approval["comment"].update(id=1002, created_at="2026-12-10T00:00:01Z", updated_at="2026-12-10T00:00:01Z")
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFIGURED")
        self.assertEqual((self.config.read_bytes(), journal.read_bytes()), (published, journal_before))

        self.approval["issue"]["body"] = event(
            "write", self.op, {"standing_ef02": hostops._PROJECT_EF02_SELECTION})["issue"]["body"]
        self.approval["comment"].update(id=1003, created_at="2026-12-10T01:00:01Z", updated_at="2026-12-10T01:00:01Z")
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFIGURED")
        self.assertEqual(self.config.read_bytes(), published)
        self.assertEqual(json.loads(self.config.read_bytes())["ui_delivery"]["standing_ef02"]["completion_not_before"],
                         cutoff)
        self.stop_effect.assert_called_once()
        self.publish_delta.assert_called_once()
        self.launch.assert_called_once()

    def stage_stopped_direct_project_broad_ef02(self, *, already_broad=False, with_legacy=True,
                                                new_session=True, cross_source=True, frozen_count=23,
                                                cutoff="2026-12-09T00:00:01Z", prior_source=None,
                                                target_source=None, row_plan=None, chrome_owned=False):
        runtime = self.runtime
        legacy_scope = dict(hostops._PROJECT_EF02_SELECTION, not_before="2026-12-04T00:00:01Z")
        existing_scope = None
        if with_legacy:
            existing_scope = dict(legacy_scope)
            if already_broad:
                existing_scope["completion_not_before"] = "2026-12-08T12:00:00Z"
        # Default reviewed historical 75af63a1 predecessor -> e6a0a3cb target with LF .py manifests.
        if prior_source is None:
            prior_source = (
                "75af63a1b0e092682a8a18c5bc7eae0c6c3cbccd",
                "bd352c3901c214e92805bdc002a9be058a6c4afb2e55acfbb1e5df5dd07f0e36",
            )
        if target_source is None:
            target_source = (
                "e6a0a3cbb9496dabcb65c1ac76182a33be9a1304",
                "cbdb6cc39aad75a4081cd3cf80aed366eecfb6c745d36b115f9ebf7458c2f570",
            )
        journal, legacy = self.stage_stopped_direct_project(
            new_session=new_session, cross_source=cross_source, frozen_count=frozen_count,
            prior_source=prior_source if cross_source else None,
            target_source=target_source if cross_source else None,
            standing_ef02=existing_scope, row_plan=row_plan, chrome_owned=chrome_owned,
        )
        generic_sel = dict(hostops._PROJECT_WORKFLOW_COMPLETION_SELECTION)
        approval = self.approval = event("write", self.op, {"standing_ef02": generic_sel})
        owner = generic_sel["creator_id"]
        approval["repository"].update(id=generic_sel["repository_id"], default_branch="main")
        approval["repository"]["owner"]["id"] = owner
        approval["issue"]["id"] = 77
        for user in (approval["issue"]["user"], approval["comment"]["user"], approval["sender"]):
            user["id"] = owner
        approval["comment"].update(id=1001, created_at=cutoff, updated_at=cutoff)
        self.approval_proof = self.mock(runtime, "_verify_owner_write_issue")
        self.env["AI_COMMERCE_GITHUB_READ_TOKEN"] = "PRIVATE fixture credential"
        repo = f"{runtime._API}/repos/{runtime.REPOSITORY}"
        self.provider = self.mock(runtime.GitHubRestArtifactAuthority, "_read_json", side_effect=lambda url, *_a, **_k: {
            repo: {"id": generic_sel["repository_id"], "owner": {"id": owner, "login": hostops.OWNER},
                   "full_name": runtime.REPOSITORY, "default_branch": "main"},
            f"{repo}/actions/workflows/{generic_sel['workflow_id']}": {
                "id": generic_sel["workflow_id"], "state": "active", "path": ".github/workflows/issue-ingress.yml"},
        }[url])

        def snapshot(path, *_):
            content = path.read_bytes()
            return json.loads(content), content

        self.mock(runtime, "_read_owned_json_snapshot", side_effect=snapshot)
        self.held = set()

        @contextmanager
        def slot(name):
            self.assertNotIn(name, self.held)
            self.held.add(name)
            try:
                yield
            finally:
                self.held.remove(name)

        runtime._supervisor_slot.side_effect = slot
        real_install = runtime._install_project_file
        self.published_installs = []

        def install_project_file(path, root, sid, payload, authorize, **kwargs):
            self.assertEqual(self.held, {runtime._SUPERVISOR_DEPLOY_MUTEX, runtime._SUPERVISOR_TICK_MUTEX})
            for attr in ("O_WRONLY", "O_CREAT", "O_EXCL", "fdopen", "fstat", "fsync", "stat", "replace"):
                self.assertTrue(hasattr(os, attr), f"missing os.{attr}")
            prior_access = runtime._private_access
            prior_identity = runtime._private_identity
            prior_os = runtime.os
            opened_temps = []
            fsynced = []
            replaced = []
            authorize_calls = 0

            def open_file(name, flags):
                self.assertTrue(name.startswith(f"{path.name}.") and name.endswith(".part"))
                self.assertEqual(flags, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
                temp = path.parent / name
                opened_temps.append(temp)
                return os.open(temp, flags | getattr(os, "O_BINARY", 0))

            def real_fsync(fd):
                fsynced.append(fd)
                return os.fsync(fd)

            def real_replace(src, dst, *args, **replace_kwargs):
                replaced.append((src, dst))
                return os.replace(src, dst, *args, **replace_kwargs)

            def checked_authorize():
                nonlocal authorize_calls
                authorize_calls += 1
                if opened_temps:
                    self.assertEqual(len(opened_temps), 1)
                    self.assertTrue(opened_temps[0].is_file())
                    self.assertEqual(opened_temps[0].read_bytes(), payload)
                    self.assertEqual(replaced, [])
                return authorize()

            def private_access(target, access_root, *args, **access_kwargs):
                if target == path and access_root == root:
                    return nullcontext((sid, files))
                return prior_access(target, access_root, *args, **access_kwargs)

            def private_identity(target, *args, **identity_kwargs):
                if target in opened_temps:
                    return sid
                return prior_identity(target, *args, **identity_kwargs)

            files = SimpleNamespace(open=open_file, directory_fd=None)
            install_os = SimpleNamespace(**{
                **vars(os), "name": prior_os.name, "environ": self.env,
                "fsync": real_fsync, "replace": real_replace,
            })
            self.assertEqual(install_os.name, "nt")
            self.assertIs(install_os.environ, self.env)
            self.assertIsNot(install_os.environ, os.environ)
            with (patch.object(runtime, "os", new=install_os),
                  patch.object(runtime, "_private_access", side_effect=private_access),
                  patch.object(runtime, "_private_identity", side_effect=private_identity)):
                real_install(path, root, sid, payload, checked_authorize, **kwargs)
            self.assertIs(runtime.os, prior_os)
            self.assertEqual(len(opened_temps), 1)
            temp = opened_temps[0]
            self.assertEqual(len(fsynced), 1)
            self.assertEqual(replaced, [(temp, path)])
            self.assertEqual(authorize_calls, 1 if kwargs.get("authorize_prepare") is not None else 2)
            self.assertFalse(temp.exists())
            self.assertEqual(path.read_bytes(), payload)
            self.published_installs.append((temp, path))
            self.config_pin = self.read_deployment_config(self.config, self.workspace, self.owner)[0]

        self.publish_delta = self.mock(runtime, "_install_project_file", side_effect=install_project_file)
        self.cold_acquire = self.mock(runtime._SupervisorChrome, "_acquire_chrome", side_effect=AssertionError("Chrome"))
        self.cold_ui = self.mock(runtime.LocalChromeDoorbellAdapter, "project_decision_ui", side_effect=AssertionError("CDP"))
        self.cold_send = self.mock(runtime, "_deliver_project_wake", side_effect=AssertionError("Send"))
        return journal, legacy, legacy_scope

    def test_cold_stopped_direct_project_broad_activation_with_32_frozen_rows_and_pid_reuse(self):
        runtime = self.runtime
        process_exited = runtime._supervisor_process_exited
        cutoff = "2026-12-09T00:00:01Z"
        journal, legacy, legacy_scope = self.stage_stopped_direct_project_broad_ef02(
            frozen_count=35, cutoff=cutoff, prior_source=self.DIRECT_PROJECT_PRIOR_SOURCE,
            target_source=self.DIRECT_PROJECT_TARGET_SOURCE)
        sender_proof = self.mock(hostops, "_prior_project_agy_job", side_effect=AssertionError("Sender fingerprint"))
        agy = self.mock(runtime, "_launch_agy", side_effect=AssertionError("AGY"))
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before_config = self.config.read_bytes()
        before_files = {path: path.read_bytes() for path in (journal, legacy, diagnostic)}
        archive_key, archive = self.stopped_direct_project_archive(provenance="GIT_HISTORY_REHASHED")

        with closing(sqlite3.connect(journal)) as db:
            rows = [runtime._ProjectReservation.read(raw, None)
                    for raw, in db.execute("SELECT record FROM project_wakes ORDER BY rowid")]
        self.assertEqual(sorted(row.phase for row in rows), ["PRE_SEND"] * 3 + ["SEND_RESERVED"] * 32)
        self.assertEqual(json.loads(before_files[diagnostic])["phases"]["NATIVE_SEND"]["status"],
                         "PROJECT_POST_SEND_ROUTE_UNPROVEN")

        # Exercise production PID-reuse identity comparison (old PID now belongs to created=457 != 456).
        kernel = SimpleNamespace(WaitForSingleObject=Mock(side_effect=AssertionError("Different process")))
        handle = self.mock(runtime, "_supervisor_process_handle", side_effect=lambda _: nullcontext((kernel, 1, 457)))
        self.exited.side_effect = process_exited

        original_start = self.launch.side_effect

        def start(nonce):
            self.assertEqual(self.held, {runtime._SUPERVISOR_DEPLOY_MUTEX})
            self.assertIsNone(self.values["Run"])
            self.assertIsNone(self.values["Health"])
            self.assertEqual(self.values[archive_key], archive)
            self.assertEqual(json.loads(self.config.read_bytes())["ui_delivery"]["standing_ef02"],
                             dict(legacy_scope, completion_not_before=cutoff))
            upgrade = hostops._parse_supervisor_upgrade(runtime, self.values["UpgradePending"])
            self.assertEqual(upgrade["nonce"], nonce)
            self.assertEqual(upgrade["project_ef02_before"], runtime.bytes_digest(before_config))
            return original_start(nonce)

        self.launch.side_effect = start
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "PROJECT_EF02_SCOPE_CONFIGURED"))
        self.assertFalse(receipt["wake_sent"])
        published = self.config.read_bytes()
        self.assertNotEqual(published, before_config)
        self.assertIn(b'\n  "schema": "WakeHubRuntimeR1.v1"', published)
        self.assertEqual(json.loads(published)["ui_delivery"]["standing_ef02"],
                         dict(legacy_scope, completion_not_before=cutoff))
        self.publish_delta.assert_called_once()
        self.assertEqual(len(self.published_installs), 1)
        self.assertEqual(self.published_installs[0][1], self.config)
        self.assertEqual(list(self.config.parent.glob(f"{self.config.name}.*.part")), [])
        self.stop.assert_not_called()
        self.stop_effect.assert_not_called()
        self.launch.assert_called_once()
        self.spawn.assert_not_called()
        self.cold_acquire.assert_not_called()
        self.cold_ui.assert_not_called()
        self.cold_send.assert_not_called()
        sender_proof.assert_not_called()
        agy.assert_not_called()
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.assertEqual(self.values[archive_key], archive)
        run = json.loads(self.values["Run"])
        health = json.loads(self.values["Health"])
        self.assertEqual((run["source_sha"], run["config_digest"], run["comment"]),
                         (self.sha, self.config_pin, 1001))
        self.assertEqual((run["session"], run["desktop"], run["sid"]), (self.owner[1], self.desktop, self.owner[2]))
        for key in ("source_sha", "source_digest", "config_digest", "session", "desktop", "nonce"):
            self.assertEqual(run[key], health[key])
        self.assertEqual({path: path.read_bytes() for path in before_files}, before_files)
        self.assertGreaterEqual(handle.call_count, 3)
        kernel.WaitForSingleObject.assert_not_called()

        # Repeated broad request on the now-live supervisor reuses without rewriting config or restarting.
        self.approval["comment"].update(id=1002, created_at="2026-12-10T00:00:01Z", updated_at="2026-12-10T00:00:01Z")
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFIGURED")
        self.assertEqual(self.config.read_bytes(), published)
        self.assertEqual(json.loads(self.config.read_bytes())["ui_delivery"]["standing_ef02"]["completion_not_before"],
                         cutoff)
        self.publish_delta.assert_called_once()
        self.launch.assert_called_once()

    def test_cold_stopped_direct_project_broad_no_delta_preserves_cutoff_and_archives_without_upgrade(self):
        runtime = self.runtime
        journal, legacy, legacy_scope = self.stage_stopped_direct_project_broad_ef02(
            already_broad=True, cutoff="2026-12-10T00:00:01Z")
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before_config = self.config.read_bytes()
        before_files = {path: path.read_bytes() for path in (journal, legacy, diagnostic)}
        archive_key, archive = self.stopped_direct_project_archive(provenance="GIT_HISTORY_REHASHED")

        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "PROJECT_EF02_SCOPE_CONFIGURED"))
        self.assertFalse(receipt["wake_sent"])
        self.publish_delta.assert_not_called()
        self.stop.assert_not_called()
        self.launch.assert_called_once()
        self.assertEqual(self.config.read_bytes(), before_config)
        self.assertEqual(json.loads(self.config.read_bytes())["ui_delivery"]["standing_ef02"],
                         dict(legacy_scope, completion_not_before="2026-12-08T12:00:00Z"))
        self.assertNotIn("UpgradePending", self.values)
        self.assertIsNone(self.values["StartPending"])
        self.assertEqual(self.values[archive_key], archive)
        self.assertEqual({path: path.read_bytes() for path in before_files}, before_files)
        self.cold_acquire.assert_not_called()
        self.cold_ui.assert_not_called()
        self.cold_send.assert_not_called()

    def test_cold_stopped_direct_project_legacy_selector_delta_still_requires_live_supervisor(self):
        self.stage_stopped_direct_project_broad_ef02(with_legacy=False, new_session=False, cross_source=False)
        self.approval["issue"]["body"] = event(
            "write", self.op, {"standing_ef02": hostops._PROJECT_EF02_SELECTION})["issue"]["body"]
        legacy_before = self.config.read_bytes(), dict(self.values)
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_EXISTING_PROJECT_REQUIRED")
        self.assertEqual((self.config.read_bytes(), self.values), legacy_before)
        self.publish_delta.assert_not_called()
        self.launch.assert_not_called()

    def test_cold_stopped_direct_project_broad_fault_before_publication_recovers_only_original_approval(self):
        runtime = self.runtime
        cutoff = "2026-12-09T00:00:01Z"
        journal, legacy, legacy_scope = self.stage_stopped_direct_project_broad_ef02(cutoff=cutoff)
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before_config = self.config.read_bytes()
        before_files = {path: path.read_bytes() for path in (journal, legacy, diagnostic)}
        real_publish = self.publish_delta.side_effect
        self.publish_delta.side_effect = OSError("interrupted before publication")
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_CONFIG_PUBLICATION_UNVERIFIED")
        self.assertEqual(self.config.read_bytes(), before_config)
        self.assertIsNotNone(self.values.get("UpgradePending"))
        self.assertIsNone(self.values.get("StartPending"))
        self.launch.assert_not_called()

        held_values = dict(self.values)
        self.approval["comment"]["id"] += 1
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_APPROVAL_UNVERIFIED")
        self.assertEqual(self.values, held_values)
        self.approval["comment"]["id"] -= 1
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.config.write_bytes(before_config + b" ")
        self.assertEqual(self.dispatch()["code"], "LOCAL_CONFIG_CHANGED")
        self.config.write_bytes(before_config)
        self.publish_delta.side_effect = real_publish
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFIGURED")
        self.assertEqual(json.loads(self.config.read_bytes())["ui_delivery"]["standing_ef02"],
                         dict(legacy_scope, completion_not_before=cutoff))
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.assertEqual({path: path.read_bytes() for path in before_files}, before_files)
        self.stop.assert_not_called()
        self.launch.assert_called_once()

    def test_cold_stopped_direct_project_broad_fault_after_publication_not_attempted_and_lost_start_reply(self):
        runtime = self.runtime
        cutoff = "2026-12-09T00:00:01Z"
        journal, legacy, legacy_scope = self.stage_stopped_direct_project_broad_ef02(cutoff=cutoff)
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before_files = {path: path.read_bytes() for path in (journal, legacy, diagnostic)}
        archive_key, archive = self.stopped_direct_project_archive(provenance="GIT_HISTORY_REHASHED")
        real_publish = self.publish_delta.side_effect

        def interrupt_after_publish(*args, **kwargs):
            real_publish(*args, **kwargs)
            raise OSError("interrupted after publication before reserve_start")

        self.publish_delta.side_effect = interrupt_after_publish
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_CONFIG_PUBLICATION_UNVERIFIED")
        published = self.config.read_bytes()
        self.assertEqual(json.loads(published)["ui_delivery"]["standing_ef02"],
                         dict(legacy_scope, completion_not_before=cutoff))
        self.assertIsNotNone(self.values.get("UpgradePending"))
        self.assertIsNone(self.values.get("StartPending"))
        self.assertIsNotNone(self.values.get("Run"))
        self.assertIsNotNone(self.values.get("Health"))
        self.launch.assert_not_called()

        reserved = dict(self.values)
        self.approval["comment"]["id"] += 1
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_APPROVAL_UNVERIFIED")
        self.assertEqual(self.values, reserved)
        self.approval["comment"]["id"] -= 1
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.values["Health"] = json.dumps(dict(json.loads(reserved["Health"]), pid=999))
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.values["Health"] = reserved["Health"]

        # Definite NOT_ATTEMPTED after reserve_start restores Run & Health, keeps UpgradePending & archive.
        real_start = self.launch.side_effect
        self.launch.side_effect = lambda _nonce: "NOT_ATTEMPTED"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_NOT_ATTEMPTED")
        self.assertEqual(self.values["Run"], reserved["Run"])
        self.assertEqual(self.values["Health"], reserved["Health"])
        self.assertEqual(self.values[archive_key], archive)
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNotNone(self.values["UpgradePending"])
        self.publish_delta.assert_called_once()
        self.launch.assert_called_once()

        # Exact original approval retries once, reuses archive without rewriting, and reconciles lost RunEx reply.
        def lose_reply(nonce):
            real_start(nonce)
            raise OSError("lost RunEx reply after start")

        self.launch.side_effect = lose_reply
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        self.assertIsNotNone(self.values["StartPending"])
        self.assertIsNotNone(self.values["UpgradePending"])
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFIGURED")
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.assertEqual(self.values[archive_key], archive)
        self.assertEqual(self.config.read_bytes(), published)
        self.assertEqual({path: path.read_bytes() for path in before_files}, before_files)
        self.publish_delta.assert_called_once()
        self.assertEqual(self.launch.call_count, 2)
        self.stop.assert_not_called()

    def test_cold_stopped_direct_project_broad_uncertain_start_holds_without_extra_launch(self):
        self.stage_stopped_direct_project_broad_ef02(cutoff="2026-12-09T00:00:01Z")
        self.launch.side_effect = OSError("uncertain RunEx")
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        self.assertIsNotNone(self.values["StartPending"])
        held = dict(self.values)
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        self.assertEqual(self.values, held)
        self.launch.assert_called_once()
        self.stop.assert_not_called()

    def test_cold_stopped_direct_project_broad_rejects_missing_legacy_scope(self):
        self.stage_stopped_direct_project_broad_ef02(with_legacy=False)
        before_config, before_values = self.config.read_bytes(), dict(self.values)
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_EXISTING_PROJECT_REQUIRED")
        self.assertEqual((self.config.read_bytes(), self.values), (before_config, before_values))
        self.publish_delta.assert_not_called()
        self.launch.assert_not_called()

    def test_cold_stopped_direct_project_broad_rejects_stale_cutoff(self):
        self.stage_stopped_direct_project_broad_ef02(cutoff="2026-12-04T00:00:01Z")
        before_config, before_values = self.config.read_bytes(), dict(self.values)
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFLICT")
        self.assertEqual((self.config.read_bytes(), self.values), (before_config, before_values))
        self.publish_delta.assert_not_called()
        self.launch.assert_not_called()

    def test_cold_stopped_direct_project_broad_no_delta_same_logon_rejects_missing_health(self):
        runtime = self.runtime
        self.stage_stopped_direct_project_broad_ef02(already_broad=True, new_session=False, cross_source=False)
        self.values["Health"] = None
        before_config, before_values = self.config.read_bytes(), dict(self.values)
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ENROLLMENT_UNRESOLVED")
        self.assertEqual((self.config.read_bytes(), self.values), (before_config, before_values))
        self.values[runtime._ENROLLMENT_RECEIPT] = None
        clean_values = dict(self.values)
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.assertEqual((self.config.read_bytes(), self.values), (before_config, clean_values))
        self.publish_delta.assert_not_called()
        self.launch.assert_not_called()

    def test_cold_stopped_direct_project_broad_rejects_unproved_predecessor_and_conflicts(self):
        runtime = self.runtime
        journal, legacy, _ = self.stage_stopped_direct_project_broad_ef02()
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before_config = self.config.read_bytes()
        before_files = {path: path.read_bytes() for path in (journal, legacy, diagnostic)}
        original = dict(self.values)
        health = json.loads(original["Health"])
        for fault, changes, expected in (
            ("missing health", {"Health": None}, "SUPERVISOR_ENROLLMENT_UNRESOLVED"),
            ("missing health clean mailbox", {"Health": None, runtime._ENROLLMENT_RECEIPT: None},
             "SUPERVISOR_ACTIVE_UNVERIFIED"),
            ("wrong health pin", {"Health": json.dumps(dict(health, desktop=self.desktop))},
             "SUPERVISOR_ENROLLMENT_UNRESOLVED"),
            ("wrong health pin clean mailbox", {
                "Health": json.dumps(dict(health, desktop=self.desktop)),
                runtime._ENROLLMENT_RECEIPT: None,
            }, "SUPERVISOR_ACTIVE_UNVERIFIED"),
            ("wrong project", {"Run": json.dumps(dict(self.prior, config=str(self.config.with_name("other.json"))))},
             "PROJECT_EF02_EXISTING_PROJECT_REQUIRED"),
            ("wrong sid", {"Run": json.dumps(dict(self.prior, sid=self.owner[2] + "9"))},
             "PROJECT_EF02_EXISTING_PROJECT_REQUIRED"),
            ("old source digest mismatch", {
                "Run": json.dumps(dict(self.prior, source_digest="0" * 64)),
                "Health": json.dumps(dict(health, source_digest="0" * 64)),
            }, "SOURCE_CUSTODY_UNVERIFIED"),
            ("preexisting pending", {"StartPending": json.dumps(self.deployment_intent("1" * 32))},
             "PROJECT_EF02_EXISTING_PROJECT_REQUIRED"),
            ("preexisting unrelated upgrade", {"UpgradePending": json.dumps({
                "issue": 1, "comment": 1, "start_comment": 1, "run": original["Run"],
                "pid": 123, "created": 456, "target": "0" * 64, "target_sha": self.sha,
            })}, "SUPERVISOR_ACTIVE_UNVERIFIED"),
        ):
            with self.subTest(fault=fault):
                self.values.clear()
                self.values.update(original | changes)
                self.assertEqual(self.dispatch()["code"], expected)
                self.assertEqual(self.values, original | changes)
                self.assertEqual(self.config.read_bytes(), before_config)

        self.values.clear()
        self.values.update(original)
        self.state = "BUSY"
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_EXISTING_PROJECT_REQUIRED")
        self.state = "READY"
        previous_exited = self.exited.side_effect
        self.exited.side_effect = lambda *_: False
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.exited.side_effect = previous_exited

        read_history = hostops._git_bytes

        def missing_history(root, args, **kwargs):
            if args == ("cat-file", "--batch"):
                raise hostops.Denied("GIT_READ_FAILED")
            return read_history(root, args, **kwargs)

        with patch.object(hostops, "_git_bytes", side_effect=missing_history):
            self.assertEqual(self.dispatch()["code"], "SOURCE_CUSTODY_UNVERIFIED")

        with closing(sqlite3.connect(journal)) as db, db:
            chrome_raw, = db.execute("SELECT record FROM chrome_lifecycle").fetchone()
            db.execute("UPDATE chrome_lifecycle SET record=?", (json.dumps(dict(
                json.loads(chrome_raw), process=None, launch="REQUESTED",
                request={"desktop": self.desktop, "task": "f" * 64, "after": 1})),))
        self.assertEqual(self.dispatch()["status"], "HOLD")
        journal.write_bytes(before_files[journal])
        self.assertEqual(self.config.read_bytes(), before_config)
        self.assertEqual(self.values, original)
        self.assertEqual({path: path.read_bytes() for path in before_files}, before_files)
        self.publish_delta.assert_not_called()
        self.stop.assert_not_called()
        self.launch.assert_not_called()
        self.cold_acquire.assert_not_called()
        self.cold_ui.assert_not_called()
        self.cold_send.assert_not_called()

    def test_live_direct_project_already_broad_replacement_with_32_frozen_rows(self):
        runtime = self.runtime
        cutoff = "2026-12-09T00:00:01Z"
        journal, legacy, legacy_scope = self.stage_stopped_direct_project_broad_ef02(
            already_broad=True, new_session=False, frozen_count=35, cutoff=cutoff,
            prior_source=self.DIRECT_PROJECT_PRIOR_SOURCE, target_source=self.DIRECT_PROJECT_TARGET_SOURCE)
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before_files = {path: path.read_bytes() for path in (journal, legacy, diagnostic, self.config)}
        with closing(sqlite3.connect(journal)) as db:
            rows = [runtime._ProjectReservation.read(raw, None)
                    for raw, in db.execute("SELECT record FROM project_wakes ORDER BY rowid")]
        self.assertEqual(sorted(row.phase for row in rows), ["PRE_SEND"] * 3 + ["SEND_RESERVED"] * 32)
        self.state = self.instance
        self.active.return_value = True
        self.mock(acquisition, "_clean_supervisor_slot", side_effect=nullcontext)
        sender_proof = self.mock(hostops, "_prior_project_agy_job", side_effect=AssertionError("Sender fingerprint"))
        agy = self.mock(runtime, "_launch_agy", side_effect=AssertionError("AGY"))

        def stop(pid, created, executable, owner, reserve):
            self.assertEqual((pid, created), (123, 456))
            reserve()
            self.stop_effect(pid, created)
            self.state = "READY"
            self.active.return_value = False

        self.stop.side_effect = stop
        original_start = self.launch.side_effect

        def start(nonce):
            self.stop_effect.assert_called_once_with(123, 456)
            self.exited.assert_any_call(123, 456)
            return original_start(nonce)

        self.launch.side_effect = start
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "PROJECT_EF02_SCOPE_CONFIGURED"))
        self.assertFalse(receipt["wake_sent"])
        self.assertEqual(json.loads(self.config.read_bytes())["ui_delivery"]["standing_ef02"],
                         dict(legacy_scope, completion_not_before="2026-12-08T12:00:00Z"))
        self.stop_effect.assert_called_once_with(123, 456)
        self.publish_delta.assert_not_called()
        self.launch.assert_called_once()
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.assertEqual({path: path.read_bytes() for path in before_files}, before_files)
        self.cold_acquire.assert_not_called()
        self.cold_ui.assert_not_called()
        self.cold_send.assert_not_called()
        self.spawn.assert_not_called()
        sender_proof.assert_not_called()
        agy.assert_not_called()

    def stage_approved_project_queue_clear(self, *, replacement):
        runtime = self.runtime
        verify = runtime._verify_owner_write_issue
        journal, legacy, _ = self.stage_stopped_direct_project_broad_ef02(
            already_broad=True, new_session=False, cross_source=replacement, frozen_count=35,
            prior_source=self.DIRECT_PROJECT_PRIOR_SOURCE, target_source=self.DIRECT_PROJECT_TARGET_SOURCE)
        self.state = self.instance
        self.active.return_value = True
        selected = dict(hostops._PROJECT_WORKFLOW_COMPLETION_SELECTION, clear_pending=True)
        params = {"standing_ef02": selected}
        self.approval["issue"]["body"] = event("write", self.op, params)["issue"]["body"]
        self.approval_proof.side_effect = verify
        api = f"{runtime._API}/repos/{runtime.REPOSITORY}"

        def read_approval(url, _token, *, timeout):
            issue, comment = self.approval["issue"], self.approval["comment"]
            issue_url = f"{api}/issues/{issue['number']}"
            comment_url = f"{api}/issues/comments/{comment['id']}"
            self.assertEqual(timeout, 4)
            if url == issue_url:
                return dict(issue, url=url, repository_url=api, user=dict(issue["user"], type="User"))
            self.assertEqual(url, comment_url)
            return dict(comment, url=url, issue_url=issue_url, user=dict(comment["user"], type="User"))

        self.mock(runtime.GitHubIssueCreatedSource, "_read_json", side_effect=read_approval)
        fixture_os = SimpleNamespace(**dict(vars(os), environ=self.env))
        self.mock(runtime, "os", new=fixture_os)
        prior_access = runtime._private_access

        def open_fixture_file(name, flags):
            return os.open(journal.parent / name, flags | getattr(os, "O_BINARY", 0))

        def journal_access(path, *args, **kwargs):
            if path == journal:
                files = SimpleNamespace(open=open_fixture_file, directory_fd=None)
                return nullcontext((self.owner[2], files))
            return prior_access(path, *args, **kwargs)

        self.mock(runtime, "_private_access", side_effect=journal_access)
        self.mock(acquisition, "_clean_supervisor_slot", side_effect=nullcontext)
        project = runtime._read_runtime_config(self.config, self.workspace, registration_only=True)
        return project, legacy, params

    def test_current_project_queue_clear_requires_a_persisted_marker(self):
        runtime = self.runtime
        project, _, params = self.stage_approved_project_queue_clear(replacement=False)
        self.publish_health(mode=runtime._OPERATIONAL_TICK_V1)
        journal = project.journal.path
        with patch.object(runtime._SQLiteTransaction, "write_standing_cursor", side_effect=OSError("blocked write")):
            receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "PROJECT_EF02_CONFIG_PUBLICATION_UNVERIFIED"))
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_CONFIG_PUBLICATION_UNVERIFIED")
        with closing(sqlite3.connect(journal)) as db:
            self.assertEqual(runtime._saved_standing_cursor(db), {})

        self.env["GITHUB_RUN_ATTEMPT"] = "1"
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFIGURED")
        scope = project.raw["ui_delivery"][runtime._STANDING_EF02]
        with closing(sqlite3.connect(journal)) as db:
            self.assertEqual(runtime._read_standing_cursor(db), {
                "scope": runtime._project_workflow_completion_scope(project.registration, scope),
                "page": 1, "offset": 0, "clear": {"through": 35, "approval_comment_id": 1001},
            })
        self.assertEqual(self.approval_proof.call_args.args[1:3], (self.op, params))
        self.stop.assert_not_called()
        self.launch.assert_not_called()
        self.publish_delta.assert_not_called()

    def test_project_replacement_clears_once_before_start_and_reconciles_lost_reply(self):
        runtime = self.runtime
        project, legacy, params = self.stage_approved_project_queue_clear(replacement=True)
        journal, registration, owner = project.journal, project.registration, project.principal
        with journal.locked(registration, execution_owner=owner) as (txn, _):
            db = txn.connection
            decision, = db.execute("SELECT decision_id FROM decision_demands ORDER BY rowid LIMIT 1").fetchone()
            seed = journal._read_decision_demand(db, decision)
            with txn.execution_write(decisions=True):
                journal._record_decision_demand(db, registration, replace(seed, obligation="clear-unreserved"))
        config_bytes, legacy_bytes = self.config.read_bytes(), legacy.read_bytes()

        def records():
            with closing(sqlite3.connect(journal.path)) as db:
                return {table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                        for table in ("decision_demands", "events", "source_identities", "execution_source_events",
                                      "execution_attempts", "execution_requests", "project_wakes", "continuity_packets")}

        original = records()
        self.assertEqual(sum(json.loads(row[-1])["phase"] == "SEND_RESERVED" for row in original["project_wakes"]), 32)
        marker = {"through": 36, "approval_comment_id": 1001}

        def stop(pid, created, executable, owner, reserve):
            reserve()
            self.stop_effect(pid, created)
            self.state = "READY"
            self.active.return_value = False

        self.stop.side_effect = stop
        real_start = self.launch.side_effect

        def lost_reply(nonce):
            self.stop_effect.assert_called_once_with(123, 456)
            with closing(sqlite3.connect(journal.path)) as db:
                self.assertEqual(runtime._read_standing_cursor(db)["clear"], marker)
                self.assertEqual(list(runtime._unfinished_project_wakes(db, through=36)), [])
                self.assertEqual(list(runtime._unreserved_project_demands(db, True, through=36, project_only=True)), [])
            self.assertEqual(records(), original)
            real_start(nonce)
            raise OSError("lost RunEx reply")

        self.launch.side_effect = lost_reply
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        self.assertIsNotNone(self.values["StartPending"])
        fresh = replace(seed, obligation="post-clear-independent")
        journal.record_decision_demand(registration, fresh, principal=owner)
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFIGURED")
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.approval["comment"]["id"] = 1000
        self.assertEqual(self.dispatch()["code"], "PROJECT_EF02_SCOPE_CONFIGURED")
        with closing(sqlite3.connect(journal.path)) as db:
            self.assertEqual(runtime._read_standing_cursor(db)["clear"], marker)
            self.assertEqual(list(runtime._unreserved_project_demands(db, True, through=36, project_only=True)),
                             [(fresh.decision_id,)])
        self.assertEqual({table: rows[:len(original[table])] for table, rows in records().items()}, original)
        self.assertEqual((self.config.read_bytes(), legacy.read_bytes()), (config_bytes, legacy_bytes))
        self.assertEqual(self.approval_proof.call_args.args[1:3], (self.op, params))
        self.launch.assert_called_once()
        self.cold_acquire.assert_not_called()
        self.cold_ui.assert_not_called()
        self.cold_send.assert_not_called()

    def test_live_direct_project_already_broad_replacement_carries_31_mixed_rows_with_before_open(self):
        runtime = self.runtime
        # Exact 97149ed5 predecessor -> bb07ae97 target with LF .py manifests.
        prior_source = (
            "97149ed5278df725fa1a38b69465e2645dbe8a60",
            "ce798e5f9cc19725f0ee770db33c1bad93bd78762b00bf9b5606c387cb8c7325",
        )
        target_source = (
            "bb07ae973fb7d2aedcaf07242ef9bfd111dd418b",
            "e4e557e2341afa599a609a3ce168b69219b636be9b8661bb91b9810511f21819",
        )
        # 31 rows matching real journal cardinality: 8 PRE_SEND (3 before_open, 2 pinned unstaged,
        # 2 pinned staged, 1 plain non-opening) + 22 SEND_RESERVED + 1 UI_TURN_OBSERVED.
        row_plan = (
            [("observed", "historical")]
            + [("send_reserved", "historical" if i % 2 == 0 else "same") for i in range(22)]
            + [
                ("plain_pre_send", "same"),
                ("pinned_staged", "historical"),
                ("pinned_staged", "same"),
                ("pinned_unstaged", "historical"),
                ("pinned_unstaged", "same"),
                ("before_open", "historical"),
                ("before_open", "same"),
                ("before_open", "historical"),
            ]
        )
        self.assertEqual(len(row_plan), 31)
        journal, legacy, legacy_scope = self.stage_stopped_direct_project_broad_ef02(
            already_broad=True, new_session=False, cross_source=True,
            cutoff="2026-12-10T00:00:01Z", prior_source=prior_source, target_source=target_source,
            row_plan=row_plan, chrome_owned=True,
        )
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before_config = self.config.read_bytes()
        before_files = {path: path.read_bytes() for path in (journal, legacy, diagnostic)}
        with closing(sqlite3.connect(journal)) as db:
            rows = [runtime._ProjectReservation.read(raw, chat_id)
                    for chat_id, raw in db.execute("SELECT chat_id, record FROM project_wakes ORDER BY rowid")]
        self.assertEqual(len(rows), 31)
        pre_send = [row for row in rows if row.phase == "PRE_SEND"]
        before_open = [row for row in pre_send if row.opening and row.document is None and not row.native_staging]
        self.assertEqual(len(pre_send), 8)
        self.assertEqual(len(before_open), 3)
        self.assertTrue(all(row.browser is not None and row.payload_sha256 is not None for row in before_open))
        self.assertEqual({row.browser for row in before_open}, {self.same_browser, self.historical_browser})
        self.assertEqual(sum(row.phase == "SEND_RESERVED" for row in rows), 22)
        self.assertEqual(sum(row.phase == "UI_TURN_OBSERVED" for row in rows), 1)
        self.assertEqual(json.loads(before_config)["ui_delivery"]["standing_ef02"],
                         dict(legacy_scope, completion_not_before="2026-12-08T12:00:00Z"))

        self.state = self.instance
        self.active.return_value = True
        self.mock(acquisition, "_clean_supervisor_slot", side_effect=nullcontext)
        custody_states = []
        real_verify = runtime._verify_project_journal

        def spy_verify(*args, **kwargs):
            custody_states.append(self.state)
            return real_verify(*args, **kwargs)

        self.mock(runtime, "_verify_project_journal", side_effect=spy_verify)

        def stop(pid, created, executable, owner, reserve):
            self.assertEqual((pid, created), (123, 456))
            reserve()
            self.stop_effect(pid, created)
            self.state = "READY"
            self.active.return_value = False

        self.stop.side_effect = stop
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "PROJECT_EF02_SCOPE_CONFIGURED"))
        self.assertEqual(custody_states, [self.instance, "READY"])
        self.stop_effect.assert_called_once_with(123, 456)
        self.publish_delta.assert_not_called()
        self.launch.assert_called_once()
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.assertEqual(self.config.read_bytes(), before_config)
        self.assertEqual({path: path.read_bytes() for path in before_files}, before_files)
        self.cold_acquire.assert_not_called()
        self.cold_ui.assert_not_called()
        self.cold_send.assert_not_called()

    def test_live_direct_project_replacement_with_before_open_small_mixed_plain_deploy(self):
        runtime = self.runtime
        prior_source = (
            "97149ed5278df725fa1a38b69465e2645dbe8a60",
            "ce798e5f9cc19725f0ee770db33c1bad93bd78762b00bf9b5606c387cb8c7325",
        )
        target_source = (
            "bb07ae973fb7d2aedcaf07242ef9bfd111dd418b",
            "e4e557e2341afa599a609a3ce168b69219b636be9b8661bb91b9810511f21819",
        )
        small_plan = [
            ("observed", "historical"),
            ("send_reserved", "historical"),
            ("send_reserved", "same"),
            ("plain_pre_send", "same"),
            ("pinned_staged", "historical"),
            ("pinned_unstaged", "same"),
            ("before_open", "historical"),
            ("before_open", "same"),
        ]
        journal, legacy, _ = self.stage_stopped_direct_project_broad_ef02(
            already_broad=True, new_session=False, cross_source=True,
            prior_source=prior_source, target_source=target_source, row_plan=small_plan, chrome_owned=False,
        )
        self.approval = event("write", self.op, {})
        self.approval["comment"]["id"] = 1001
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before_config = self.config.read_bytes()
        before_files = {path: path.read_bytes() for path in (journal, legacy, diagnostic)}
        self.state = self.instance
        self.active.return_value = True
        self.mock(acquisition, "_clean_supervisor_slot", side_effect=nullcontext)
        custody_states = []
        real_verify = runtime._verify_project_journal

        def spy_verify(*args, **kwargs):
            custody_states.append(self.state)
            return real_verify(*args, **kwargs)

        self.mock(runtime, "_verify_project_journal", side_effect=spy_verify)

        def stop(pid, created, executable, owner, reserve):
            self.assertEqual((pid, created), (123, 456))
            reserve()
            self.stop_effect(pid, created)
            self.state = "READY"
            self.active.return_value = False

        self.stop.side_effect = stop
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED"))
        self.assertEqual(custody_states, [self.instance, "READY"])
        self.stop_effect.assert_called_once_with(123, 456)
        self.publish_delta.assert_not_called()
        self.launch.assert_called_once()
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.assertEqual(self.config.read_bytes(), before_config)
        self.assertEqual({path: path.read_bytes() for path in before_files}, before_files)
        self.cold_acquire.assert_not_called()
        self.cold_ui.assert_not_called()
        self.cold_send.assert_not_called()

    def test_live_direct_project_first_broad_activation_carries_before_open_small_mixed(self):
        runtime = self.runtime
        prior_source = (
            "97149ed5278df725fa1a38b69465e2645dbe8a60",
            "ce798e5f9cc19725f0ee770db33c1bad93bd78762b00bf9b5606c387cb8c7325",
        )
        target_source = (
            "bb07ae973fb7d2aedcaf07242ef9bfd111dd418b",
            "e4e557e2341afa599a609a3ce168b69219b636be9b8661bb91b9810511f21819",
        )
        small_plan = [
            ("observed", "historical"),
            ("send_reserved", "historical"),
            ("send_reserved", "same"),
            ("plain_pre_send", "same"),
            ("pinned_staged", "historical"),
            ("pinned_unstaged", "same"),
            ("before_open", "historical"),
            ("before_open", "same"),
        ]
        cutoff = "2026-12-10T00:00:01Z"
        journal, legacy, legacy_scope = self.stage_stopped_direct_project_broad_ef02(
            already_broad=False, new_session=False, cross_source=True, cutoff=cutoff,
            prior_source=prior_source, target_source=target_source, row_plan=small_plan, chrome_owned=True,
        )
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before_files = {path: path.read_bytes() for path in (journal, legacy, diagnostic)}
        self.state = self.instance
        self.active.return_value = True
        self.mock(acquisition, "_clean_supervisor_slot", side_effect=nullcontext)
        custody_states = []
        real_verify = runtime._verify_project_journal

        def spy_verify(*args, **kwargs):
            custody_states.append(self.state)
            return real_verify(*args, **kwargs)

        self.mock(runtime, "_verify_project_journal", side_effect=spy_verify)

        def stop(pid, created, executable, owner, reserve):
            self.assertEqual((pid, created), (123, 456))
            reserve()
            self.stop_effect(pid, created)
            self.state = "READY"
            self.active.return_value = False

        self.stop.side_effect = stop
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "PROJECT_EF02_SCOPE_CONFIGURED"))
        self.assertEqual(custody_states, [self.instance, "READY", "READY", "READY"])
        self.assertEqual(json.loads(self.config.read_bytes())["ui_delivery"]["standing_ef02"],
                         dict(legacy_scope, completion_not_before=cutoff))
        self.stop_effect.assert_called_once_with(123, 456)
        self.publish_delta.assert_called_once()
        self.launch.assert_called_once()
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.assertEqual({path: path.read_bytes() for path in before_files}, before_files)
        self.cold_acquire.assert_not_called()
        self.cold_ui.assert_not_called()
        self.cold_send.assert_not_called()

    def test_project_next_source_preserves_native_reservation_and_unrelated_unknown_history(self):
        journal, _, _ = self.stage_same_source_project_transition()
        _, legacy = self.stage_project_transition_journals(journal)
        runtime = self.runtime
        current = runtime._read_runtime_config(self.config, self.workspace)
        prior_sha = "d" * 40  # The installed registration predates the running source.
        self.prior.update(config=str(self.config), config_digest=self.config_pin, comment=1000,
                          source_sha=prior_sha, source_digest="d" * 64)
        self.values["Run"] = json.dumps(self.prior)
        self.publish_health(mode=runtime._OPERATIONAL_TICK_V1, source_sha=prior_sha, source_digest="d" * 64)
        self.sha = self.env["GITHUB_SHA"] = "f" * 40
        self.source = hostops._persistent_clean_source.return_value = "f" * 64
        history = self.mock(hostops, "_verify_prior_supervisor_source", return_value="GIT_HISTORY_REHASHED")
        sender_proof = self.mock(hostops, "_prior_project_agy_job", side_effect=AssertionError("Sender fingerprint"))
        self.mock(runtime, "_owned_chrome_process", return_value=("b" * 64, 125))
        chrome, _ = runtime._observe_only_config(self.config, self.workspace, self.owner, lambda: False,
                                                 protected=True)
        scope = runtime._chrome_scope(self.owner[0], self.owner[2], chrome.sender.environment)
        browser = runtime.digest([scope, self.desktop]), "b" * 64, 125
        with closing(sqlite3.connect(journal)) as db:
            txn, packet = self.stage_project_transition_packet(current, db)
            request = runtime._ProjectDoorbell.for_packet(
                current.registration.binding, current.project, runtime._ProjectReservation.id_for(packet, current.project),
                packet)
            row = runtime._ProjectReservation(
                current.project, "SEND_RESERVED", document="d" * 64,
                payload_sha256=runtime.bytes_digest(request.canonical_bytes), opening=True, browser=browser,
                native_staging=True)
            runtime._write_project_wake(txn, packet, row, start=True)
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute(runtime._CHROME_TABLE)
            db.execute("PRAGMA user_version=3")
            db.execute("INSERT INTO chrome_lifecycle VALUES (1, ?)",
                       (json.dumps({"scope": None, "process": None, "launch": "UNKNOWN"}),))
        before = journal.read_bytes(), legacy.read_bytes()
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        history.assert_called_with(self.workspace, prior_sha, "d" * 64, self.sha, self.source,
                                   require_rehashed=True, require_tick=True)
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()
        self.assertEqual((journal.read_bytes(), legacy.read_bytes()), before)
        sender_proof.assert_not_called()

    def test_project_deploy_retains_two_frozen_agy_rows_before_and_after_exact_stop(self):
        self._assert_project_deploy_retains_frozen_agy_rows("historical")

    def test_project_deploy_retains_frozen_rows_from_the_deployed_base(self):
        self._assert_project_deploy_retains_frozen_agy_rows("base")

    def test_project_deploy_retains_frozen_rows_from_the_bound_main(self):
        self._assert_project_deploy_retains_frozen_agy_rows("bound-main")

    def test_project_deploy_retains_frozen_rows_from_the_final_sender(self):
        self._assert_project_deploy_retains_frozen_agy_rows("final")

    def test_project_deploy_retains_frozen_rows_from_the_deployed_native_sender(self):
        self._assert_project_deploy_retains_frozen_agy_rows("deployed-native")

    def stage_requested_launch_replacement(self, *, task_probe=False, owned_pending=False):
        runtime = self.runtime
        if owned_pending:
            # Reuse the exact Git predecessor/target fixture and its real source proof.
            lifecycle_snapshot = runtime.NativeChrome9444.lifecycle_snapshot
            journal, _ = self.stage_live_direct_project_replacement(chrome_owned=True)
            snapshot = runtime.NativeChrome9444.lifecycle_snapshot.return_value
            self.mock(runtime.NativeChrome9444, "lifecycle_snapshot", new=lifecycle_snapshot)
            self.chrome_owner = self.mock(runtime.NativeChrome9444, "_owner_snapshot", return_value=snapshot[:2])
            self.launch_pending = True
            acquisition._clean_launch_pending.side_effect = lambda: self.launch_pending
            self.launch_marker = self.mock(acquisition, "_clean_pending_marker", side_effect=lambda name: (
                "PRESENT" if self.launch_pending else "ABSENT") if name == "LaunchPending" else "ABSENT")
            self.publish_health(mode=runtime._OPERATIONAL_TICK_V1, health="CHROME_OBSERVATION_HOLD",
                                source_sha=self.prior["source_sha"], source_digest=self.prior["source_digest"])
        else:
            journal, _, _ = self.stage_same_source_project_transition(browser_absent=True)
            self.stage_project_transition_journals(journal)
            self.prior.update(config=str(self.config), config_digest=self.config_pin, comment=1000,
                              source_sha="f" * 40, source_digest="1" * 64)
            self.values["Run"] = json.dumps(self.prior)
            self.publish_health(mode=runtime._OPERATIONAL_TICK_V1, source_sha=self.prior["source_sha"],
                                source_digest=self.prior["source_digest"])
            self.mock(hostops, "_verify_prior_supervisor_source", return_value="GIT_HISTORY_REHASHED")
            self.mock(acquisition, "_clean_pending_marker", return_value="ABSENT")
        frozen = self.mock(hostops, "_prior_project_agy_job", side_effect=AssertionError("Sender fingerprint"))
        chrome, _ = runtime._observe_only_config(self.config, self.workspace, self.owner, lambda: False,
                                                 protected=True)
        env = chrome.sender.environment
        shell, gui, arguments = self.root / "pwsh.exe", self.root / "pythonw.exe", "PinnedConfiguredAction"
        self.mock(acquisition, "_demand_powershell", return_value=shell)
        self.mock(acquisition, "_clean_launcher", return_value="PinnedConfiguredLauncher")
        self.mock(acquisition, "_clean_demand_action", return_value=(gui, arguments))
        self.mock(acquisition, "_clean_supervisor_task_pins", return_value={})
        pin = acquisition._clean_demand_action_pin(gui, arguments)
        after = runtime.time_ns() // 100 + 116444736000000000 - 10_000_000
        if owned_pending:
            _, created = runtime._owned_chrome_process(snapshot[1][4], self.desktop)
            after = created - 10_000_000
            self.mock(runtime, "time_ns", return_value=(created + 10_000_000 - 116444736000000000) * 100)
        scope = runtime._chrome_scope(self.owner[0], self.owner[2], env)
        saved = {"scope": scope, "process": None, "launch": "REQUESTED",
                 "request": {"desktop": self.desktop, "task": pin, "after": after}}
        slots = set()

        @contextmanager
        def slot(name=runtime._SUPERVISOR_MUTEX):
            self.assertNotIn(name, slots)
            slots.add(name)
            try:
                yield
            finally:
                slots.remove(name)

        @contextmanager
        def launch_slot():
            self.assertEqual(runtime._SUPERVISOR_TICK_MUTEX in slots, not task_probe)
            with slot("chrome-launch"):
                yield

        runtime._supervisor_slot.side_effect = slot
        self.mock(acquisition, "_clean_supervisor_slot", side_effect=launch_slot)
        task_read = Mock(return_value=b"READY HIST_EXIT_0 SUCCESS")

        def transport(argv, *, input=None, env, **kwargs):
            if argv[0] == "git" and owned_pending:
                return self.project_history_transport(argv, input=input, env=env, **kwargs)
            if input == acquisition._CLEAN_9444_PROJECT_TASK_READ.encode():
                self.assertIn("chrome-launch", slots)
                self.assertEqual(argv[0], str(shell))
                self.assertEqual(env["AI_COMMERCE_TASK_ARGUMENTS"], arguments)
                self.assertEqual(acquisition._clean_demand_action_pin(
                    Path(env["AI_COMMERCE_TASK_GUI"]), env["AI_COMMERCE_TASK_ARGUMENTS"]), pin)
                self.assertEqual(env["AI_COMMERCE_TASK_PROJECT_SETUP_AFTER"], str(after))
                self.assertEqual(env["AI_COMMERCE_TASK_PROJECT_LAUNCHER_RESULT_ONLY"], "1")
                self.assertEqual(env["AI_COMMERCE_TASK_PROJECT_OWNED_RECONCILE"], "1")
                self.assertEqual((env["AI_COMMERCE_TASK_INSTALL"], env["AI_COMMERCE_TASK_START_SESSION"]), ("0", ""))
                return SimpleNamespace(returncode=0, stdout=task_read(self.state))
            self.assertIsNone(input)
            return self.task_transport(argv, env=env, **kwargs)

        self.mock(acquisition.subprocess, "run", side_effect=transport)
        with closing(sqlite3.connect(journal)) as db:
            config = chrome.runtime
            if owned_pending:
                # Carry a separate admitted demand whose fixture source has no current standing scope.
                txn = runtime._SQLiteTransaction(db, config.journal, config.registration, config.principal,
                                                True, True, True, True, False)
                first, = db.execute("SELECT decision_id FROM decision_demands ORDER BY rowid LIMIT 1").fetchone()
                demand = replace(config.journal._read_decision_demand(db, first),
                                 obligation=runtime._PROJECT_EF02_OBLIGATION, revision="retained-request")
                with txn.execution_write(decisions=True):
                    config.journal._record_decision_demand(db, config.registration, demand)
                saved["attribution"] = {"decision_id": demand.decision_id, "obligation_key": demand.obligation_key}
                txn.write_chrome(saved)
                return journal, task_read, frozen
            txn, first = self.stage_project_transition_packet(config, db)
            txn.write_chrome(saved, migrate=True)
            demand = config.journal._read_decision_demand(db, first.decision_id)
            for index in range(14):
                packet = first
                if index:
                    with txn.execution_write(decisions=True, continuity=True):
                        exact = replace(demand, obligation=f"retained-review-{index}")
                        config.journal._record_decision_demand(db, config.registration, exact)
                        packet, _ = config.journal._continuity_projection(
                            db, config.registration, first.execution_id, exact.decision_id, True)
                staged = index >= 11
                doorbell = runtime._ProjectDoorbell.for_packet(
                    config.registration.binding, config.project, runtime._ProjectReservation.id_for(packet, config.project),
                    packet, continuation=runtime._project_wake_preview(db, config.registration, packet))
                row = runtime._ProjectReservation(
                    config.project, "PRE_SEND" if staged else "SEND_RESERVED", document=runtime.digest(index),
                    opening=True, browser=(runtime.digest([scope, self.desktop]), "b" * 64, 125),
                    native_staging=staged, payload_sha256=runtime.bytes_digest(doorbell.canonical_bytes))
                runtime._write_project_wake(txn, packet, row, start=True)
        return journal, task_read, frozen

    def stage_requested_launch_task_probe(self):
        runtime = self.runtime
        lifecycle_snapshot = runtime.NativeChrome9444.lifecycle_snapshot
        journal, task_read, frozen = self.stage_requested_launch_replacement(task_probe=True)
        absent = runtime.NativeChrome9444.lifecycle_snapshot.return_value[:2]
        self.mock(runtime.NativeChrome9444, "lifecycle_snapshot", new=lifecycle_snapshot)
        self.mock(runtime.NativeChrome9444, "_owner_snapshot", return_value=absent)
        self.probe_state = "TASK_INSTANCE_PRESENT"
        self.launch_marker = self.mock(acquisition, "_clean_pending_marker", return_value="ABSENT")
        self.mock(acquisition, "_clean_autostart_marker", return_value="ABSENT")
        for owner, names in (
            (runtime, ("_ready_demand_task", "_run_project_wake", "_verify_project_journal")),
            (runtime._SupervisorChrome, ("_acquire_chrome", "_reconcile_chrome")),
            (runtime.LocalChromeDoorbellAdapter, ("project_decision_ui",)),
            (runtime.Journal, ("locked", "_record_decision_demand")),
            (acquisition, ("_clean_record_pending",)),
        ):
            for name in names:
                forbidden = self.mock(owner, name, side_effect=AssertionError(name))
                self.addCleanup(forbidden.assert_not_called)
        self.addCleanup(frozen.assert_not_called)
        self.addCleanup(self.stop.assert_not_called)
        self.addCleanup(self.assert_task_probe_has_no_effects, config_inspected=True, user_config_inspected=True)
        return journal, task_read

    def test_project_task_probe_projects_stable_requested_launcher_history(self):
        journal, task_read = self.stage_requested_launch_task_probe()
        runtime = self.runtime
        _, observation_pin = self.read_observe_config(self.config, self.workspace, self.owner, lambda: False,
                                                      protected=True)
        self.assertNotEqual(observation_pin, self.config_pin)
        with closing(sqlite3.connect(journal)) as db, db:
            db.execute("UPDATE chrome_lifecycle SET record = record || ' '")
            raw, = db.execute("SELECT CAST(record AS BLOB) FROM chrome_lifecycle").fetchone()
            rows = db.execute("SELECT record FROM project_wakes").fetchall()
        self.assertEqual(len(rows), 14)
        digest = hashlib.sha256(raw).hexdigest().upper()
        before = journal.read_bytes()
        for native, outcome, historical, health, reads in (
            (b"READY HIST_EXIT_0 SUCCESS", f"LH_SUCCESS+LR_{digest}", False, "CHROME_ABSENT", 2),
            (b"READY HIST_EXIT_OTHER PROJECT_LAUNCHER_UNKNOWN_EFFECT", f"LH_UNKNOWN_EFFECT+LR_{digest}", True,
             "CHROME_ABSENT", 2),
            (b"ACTIVE HIST_RUNNING UNKNOWN", f"LH_ACTIVE+LR_{digest}", False, "CHROME_OBSERVATION_HOLD", 2),
            (b"READY HIST_EXIT_OTHER PROFILE_LOCKED", "LH_UNVERIFIED+LR_UNVERIFIED", False, "CHROME_ABSENT", 1),
            (b"ACTIVE HIST_UNAVAILABLE UNKNOWN", "LH_UNVERIFIED+LR_UNVERIFIED", False, "CHROME_ABSENT", 1),
        ):
            with self.subTest(outcome=outcome):
                run = self.prior if historical else dict(self.prior, source_sha=self.sha, source_digest=self.source)
                self.values["Run"] = json.dumps(run)
                self.publish_health(source_sha=run["source_sha"], source_digest=run["source_digest"],
                                    mode=runtime._OPERATIONAL_TICK_V1, health=health)
                task_read.reset_mock()
                task_read.return_value = native
                values = self.values.copy()
                result = self.dispatch_task_probe()
                stage = "CHROME_OBSERVATION_HOLD" if health == "CHROME_OBSERVATION_HOLD" else "ACTIVE_READ_CHECKS_COMPLETE"
                source = "GIT_HISTORY_REHASHED" if historical else "CURRENT_SOURCE_EXACT"
                prefix = self.active_probe_code(stage, "CHROME_ABSENT", source, custody="ACTIVE_CUSTODY_READ_ONLY")
                self.assertEqual((result["status"], result["code"]), (
                    "OBSERVED", f"{prefix}+LP_ABSENT+TP_ABSENT+PS_ABSENT+JL_REQUESTED+{outcome}",
                ))
                self.assertEqual(task_read.call_args_list, [call(self.instance)] * reads)
                self.assertEqual(self.values, values)
                self.assertNotIn(json.loads(raw)["request"]["task"], json.dumps(result))
                self.assertEqual(journal.read_bytes(), before)

    def test_project_task_probe_refuses_unstable_or_unavailable_launcher_history(self):
        journal, task_read = self.stage_requested_launch_task_probe()
        browser = self.runtime.NativeChrome9444._owner_snapshot
        absent = browser.return_value
        config_path = absent[1][3].config_path
        config, chrome_config, database = self.config.read_bytes(), config_path.read_bytes(), journal.read_bytes()
        values = self.values.copy()
        slot = acquisition._clean_supervisor_slot.side_effect
        with closing(sqlite3.connect(journal)) as db:
            saved = json.loads(db.execute("SELECT record FROM chrome_lifecycle").fetchone()[0])

        def change_record(raw):
            with closing(sqlite3.connect(journal)) as db, db:
                db.execute("UPDATE chrome_lifecycle SET record=?", (raw,))

        for fault, suffix, reads in (
            ("owned", "+JL_REQUESTED", 0), ("marker-before", "+JL_REQUESTED", 0),
            ("missing", "+JL_ABSENT", 0), ("corrupt", "+JL_UNKNOWN", 0), ("wal", "+JL_UNKNOWN", 0),
            ("pin", "+LH_UNVERIFIED+LR_UNVERIFIED", 0), ("busy", "+LH_UNVERIFIED+LR_UNVERIFIED", 0),
            ("timeout", "+LH_UNVERIFIED+LR_UNVERIFIED", 1), ("history", "+LH_UNVERIFIED+LR_UNVERIFIED", 2),
            ("marker", "+LH_UNVERIFIED+LR_UNVERIFIED", 2), ("snapshot", "+LH_UNVERIFIED+LR_UNVERIFIED", 2),
            ("record", "+LH_UNVERIFIED+LR_UNVERIFIED", 2), ("observation-pin", "+LH_UNVERIFIED+LR_UNVERIFIED", 2),
            ("deployment-pin", None, 2), ("run", None, 2), ("upgrade", None, 2), ("start", None, 2),
        ):
            with self.subTest(fault=fault):
                self.values.clear()
                self.values.update(values)
                self.config.write_bytes(config)
                config_path.write_bytes(chrome_config)
                journal.write_bytes(database)
                browser.return_value = absent
                self.launch_marker.side_effect = None
                self.launch_marker.return_value = "ABSENT"
                acquisition._clean_supervisor_slot.side_effect = slot
                task_read.reset_mock()
                if fault == "owned":
                    browser.return_value = ("OWNED", *absent[1:])
                elif fault == "marker-before":
                    self.launch_marker.side_effect = ["ABSENT", "PRESENT"]
                elif fault == "missing":
                    journal.unlink()
                elif fault == "corrupt":
                    change_record("{")
                elif fault == "wal":
                    journal.write_bytes(database[:18] + b"\x02\x02" + database[20:])
                elif fault == "pin":
                    change_record(json.dumps(dict(saved, request=dict(saved["request"], task="0" * 64))))
                elif fault == "busy":
                    acquisition._clean_supervisor_slot.side_effect = acquisition._Clean9444Hold("SUPERVISOR_ACTIVE")

                def task_response(_):
                    if task_read.call_count == 1:
                        if fault == "timeout":
                            raise subprocess.TimeoutExpired("PRIVATE", 25)
                        if fault == "marker":
                            self.launch_marker.return_value = "PRESENT"
                        elif fault == "record":
                            change_record(json.dumps(saved) + "  ")
                        elif fault == "snapshot":
                            browser.return_value = ("ABSENT", (*absent[1][:-1], "b" * 64))
                        elif fault == "observation-pin":
                            raw = json.loads(chrome_config)
                            config_path.write_text(json.dumps(dict(raw, allow_launch=not raw["allow_launch"])),
                                                   encoding="utf-8")
                        elif fault == "deployment-pin":
                            self.config.write_text(json.dumps(dict(json.loads(config), chrome_lifecycle="paused")),
                                                   encoding="utf-8")
                        elif fault == "run":
                            self.values["Run"] += " "
                        elif fault == "upgrade":
                            self.values["UpgradePending"] = "changed"
                        elif fault == "start":
                            self.values["StartPending"] = "changed"
                    elif fault == "history":
                        return b"READY HIST_EXIT_OTHER PROJECT_LAUNCHER_UNKNOWN_EFFECT"
                    return b"READY HIST_EXIT_0 SUCCESS"

                task_read.side_effect = task_response
                result = self.dispatch_task_probe()["code"]
                if suffix is None:
                    self.assertNotIn("+JL_", result)
                else:
                    self.assertTrue(result.endswith(suffix), result)
                self.assertEqual(task_read.call_count, reads)
                self.assertFalse(journal.with_name(journal.name + "-wal").exists())
                self.assertFalse(journal.with_name(journal.name + "-shm").exists())

    def test_project_deploy_carries_requested_launch_and_fourteen_frozen_rows(self):
        journal, task_read, _ = self.stage_requested_launch_replacement()
        runtime = self.runtime
        before = journal.read_bytes()
        self.mock(acquisition, "_enrollment_operator", return_value=self.owner)
        self.mock(runtime, "_supervised_desktop", return_value=self.desktop)
        self.mock(runtime, "_deployment_health", return_value=(Mock(), Mock()))
        acquire = self.mock(runtime._SupervisorChrome, "_acquire_chrome", side_effect=AssertionError("Chrome launch"))
        ui = self.mock(runtime.LocalChromeDoorbellAdapter, "project_decision_ui", side_effect=AssertionError("CDP"))
        wake = self.mock(runtime, "_run_project_wake", wraps=runtime._run_project_wake)

        def start(nonce):
            self.assertEqual(task_read.call_args_list, [call(self.instance)] * 2 + [call("READY")] * 2)
            self.assertIsNotNone(self.values["UpgradePending"])
            intent = json.loads(self.values["StartPending"])
            observed = runtime.run_supervisor(self.config, self.workspace, max_ticks=1, _deployment=intent)
            self.assertEqual(observed.code, "CHROME_ABSENT")
            wake.assert_not_called()
            return self.start_replacement(nonce)

        self.launch.side_effect = start
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.assertIsNone(self.values["UpgradePending"])
        run = json.loads(self.values["Run"])
        run.pop("instance")
        self.assertEqual(journal.read_bytes(), before)

        # The operational tick uses the real SQLite journal lock and file reads.
        def open_fixture_file(name, flags):
            return os.open(journal.parent / name, flags | getattr(os, "O_BINARY", 0))

        files = SimpleNamespace(open=open_fixture_file)
        fixture_os = SimpleNamespace(**dict(vars(os), environ=self.env))
        with (patch.object(runtime, "os", fixture_os),
              patch.object(runtime, "_private_access", return_value=nullcontext((self.owner[2], files)))):
            outcome = runtime.run_supervisor(self.config, self.workspace, max_ticks=1, _deployment=run)
        self.assertEqual((outcome.status, outcome.code, outcome.chrome_health), (
            "HOLD", "PROJECT_DRAFT_RECONCILE_REQUIRED", "CHROME_ACQUISITION_NOT_READY"))
        wake.assert_called_once()
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()
        acquire.assert_not_called()
        ui.assert_not_called()
        self.assertEqual(journal.read_bytes(), before)

    def test_project_deploy_carries_owned_requested_launch_and_nineteen_native_rows(self):
        self.check_owned_requested_launch_replacement()

    def test_project_deploy_resumes_owned_requested_launch_after_ambiguous_stop(self):
        self.check_owned_requested_launch_replacement(ambiguous_stop=True)

    def check_owned_requested_launch_replacement(self, *, ambiguous_stop=False):
        journal, task_read, frozen = self.stage_requested_launch_replacement(owned_pending=True)
        runtime = self.runtime
        diagnostic = journal.with_name(runtime._PROJECT_DIAGNOSTIC_NAME)
        before = journal.read_bytes(), diagnostic.read_bytes()
        chrome, _ = runtime._observe_only_config(self.config, self.workspace, self.owner, lambda: False, protected=True)

        def records():
            with closing(sqlite3.connect(journal)) as db:
                raw, = db.execute("SELECT CAST(record AS BLOB) FROM chrome_lifecycle").fetchone()
                history = db.execute("SELECT * FROM project_wakes ORDER BY rowid").fetchall()
                payloads = [runtime._project_request(
                    db, chrome.runtime.registration, chrome.runtime.journal._read_continuity_packet(db, packet_id),
                    runtime._ProjectReservation.read(record, chat_id)).canonical_bytes
                    for _, packet_id, chat_id, record in history]
                return raw, (history, payloads,
                             db.execute("SELECT * FROM continuity_packets ORDER BY rowid").fetchall(),
                             db.execute("SELECT * FROM decision_demands ORDER BY rowid").fetchall())

        original_raw, original_rows = records()
        requested = json.loads(original_raw)
        rows = [json.loads(row[3]) for row in original_rows[0]]
        self.assertEqual(sorted(row["phase"] for row in rows), ["PRE_SEND"] * 3 + ["SEND_RESERVED"] * 16)
        self.assertTrue(all(row["native_staging"] for row in rows))
        self.assertEqual(len(original_rows[-1]), 20)
        self.mock(acquisition, "_enrollment_operator", return_value=self.owner)
        self.mock(runtime, "_supervised_desktop", return_value=self.desktop)
        acquire = self.mock(runtime._SupervisorChrome, "_acquire_chrome", side_effect=AssertionError("Chrome launch"))
        ui = self.mock(runtime.LocalChromeDoorbellAdapter, "project_decision_ui", side_effect=AssertionError("CDP"))
        wake = self.mock(runtime, "_run_project_wake", wraps=runtime._run_project_wake)
        held_proof = self.mock(runtime, "_verify_retained_requested_launch", wraps=runtime._verify_retained_requested_launch)
        publish_health = runtime._deployment_health

        def running_process_health(intent):
            publish, _ = publish_health(intent)
            return publish, lambda *_: None  # The simulated new process remains alive after its first tick.

        self.mock(runtime, "_deployment_health", side_effect=running_process_health)
        fixture_os = SimpleNamespace(**dict(vars(os), environ=self.env, getpid=lambda: 124))

        def clear(name, value):
            self.assertEqual((name, value, self.launch_pending), ("LaunchPending", False, True))
            self.assertIsNone(self.values["UpgradePending"])
            self.assertIsNone(self.values["StartPending"])
            self.assertEqual(records(), (original_raw, original_rows))
            self.launch_pending = False

        clear_marker = self.mock(acquisition, "_clean_record_pending", side_effect=clear)

        def start(nonce):
            self.assertEqual(task_read.call_args_list, [call(self.instance)] * 2 + [call("READY")] * 2)
            self.assertEqual(held_proof.call_count, 2)
            frozen.assert_not_called()
            self.assertIsNotNone(self.values["UpgradePending"])
            self.assertIsNone(self.values["Run"])
            intent = json.loads(self.values["StartPending"])
            self.assertEqual(intent["nonce"], nonce)
            self.state = "baada257-28df-48ab-8af9-c61e1d86d41a"
            self.active.return_value = True
            with patch.object(runtime, "os", fixture_os):
                observed = runtime.run_supervisor(self.config, self.workspace, max_ticks=1, _deployment=intent)
            self.assertEqual((observed.status, observed.code), ("HOLD", runtime._LAUNCH_UNKNOWN))
            health = json.loads(self.values["Health"])
            self.assertEqual((health["nonce"], health["pid"], health["health"]), (nonce, 124, "CHROME_OBSERVATION_HOLD"))
            self.assertTrue(self.launch_pending)
            self.assertEqual((journal.read_bytes(), diagnostic.read_bytes()), before)
            wake.assert_not_called()
            clear_marker.assert_not_called()
            return self.state

        self.launch.side_effect = start
        if ambiguous_stop:
            native_exit = self.exited.side_effect
            self.exited.side_effect = lambda *_: False

            def lost_stop(*args):
                self.stop_stale_supervisor(*args)
                raise OSError("Lost stop reply")

            self.stop.side_effect = lost_stop
            self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STOP_UNKNOWN")
            self.launch.assert_not_called()
            self.assertTrue(self.launch_pending)
            self.assertEqual((journal.read_bytes(), diagnostic.read_bytes()), before)
            self.exited.side_effect = native_exit
            self.approval["comment"]["id"] += 1

        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.assertTrue(self.launch_pending)
        self.assertEqual((journal.read_bytes(), diagnostic.read_bytes()), before)
        run = json.loads(self.values["Run"])
        self.assertEqual(run.pop("instance"), self.state)

        def open_fixture_file(name, flags):
            return os.open(journal.parent / name, flags | getattr(os, "O_BINARY", 0))

        files = SimpleNamespace(open=open_fixture_file)
        with (patch.object(runtime, "os", fixture_os),
              patch.object(runtime, "_private_access", return_value=nullcontext((self.owner[2], files)))):
            outcome = runtime.run_supervisor(self.config, self.workspace, max_ticks=1, _deployment=run)
        self.assertEqual((outcome.code, outcome.chrome_health), ("PROJECT_DRAFT_RECONCILE_REQUIRED", "CHROME_OWNED"))
        clear_marker.assert_called_once_with("LaunchPending", False)
        self.assertFalse(self.launch_pending)
        final_raw, final_rows = records()
        final = json.loads(final_raw)
        self.assertEqual(final_rows, original_rows)
        self.assertEqual(final["retired"], [{"core": requested, "sha256": runtime.bytes_digest(
            runtime._continuity_json(requested).encode("ascii")), "outcome": ["READY", "HIST_EXIT_0", "SUCCESS"]}])
        self.assertEqual(json.dumps(final["retired"][0]["core"], sort_keys=True).encode("ascii"), original_raw)
        self.assertIsNone(final["launch"])
        self.assertEqual(diagnostic.read_bytes(), before[1])
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()
        acquire.assert_not_called()
        ui.assert_not_called()

    def test_project_deploy_holds_owned_requested_launch_when_custody_is_unproven(self):
        journal, task_read, _ = self.stage_requested_launch_replacement(owned_pending=True)
        runtime = self.runtime
        original, config_bytes = journal.read_bytes(), self.config.read_bytes()
        observed = self.chrome_owner.return_value
        state, provenance = observed
        history = task_read.return_value
        clear = self.mock(acquisition, "_clean_record_pending", side_effect=AssertionError("LaunchPending was cleared"))
        ui = self.mock(runtime.LocalChromeDoorbellAdapter, "project_decision_ui", side_effect=AssertionError("CDP"))

        for fault in ("missing-history", "active-task", "changed-history", "changed-marker", "task-pending", "setup-pending",
                      "absent", "wrong-session", "wrong-owner", "wrong-process-age", "changed-process", "unknown-launch",
                      "missing-attribution", "wrong-attribution", "wrong-task", "malformed-row", "wrong-payload",
                      "missing-opening", "changed-raw", "changed-config"):
            with self.subTest(fault=fault):
                registry = dict(self.values)
                if fault == "missing-history":
                    task_read.return_value = b"READY HIST_NEVER_RAN UNKNOWN"
                elif fault == "active-task":
                    task_read.return_value = b"ACTIVE HIST_RUNNING UNKNOWN"
                elif fault == "changed-history":
                    task_read.side_effect = [history, b"READY HIST_EXIT_OTHER PROJECT_LAUNCHER_UNKNOWN_EFFECT"]
                elif fault == "changed-marker":
                    self.launch_marker.side_effect = ["PRESENT", "UNVERIFIED"]
                elif fault == "task-pending":
                    acquisition._clean_pending.return_value = True
                elif fault == "setup-pending":
                    self.values[runtime._PROJECT_SETUP_START] = "pending"
                elif fault == "absent":
                    self.chrome_owner.return_value = ("ABSENT", provenance)
                elif fault == "wrong-session":
                    self.chrome_owner.return_value = (state, (provenance[0], provenance[1] + 1, *provenance[2:]))
                elif fault == "wrong-owner":
                    self.chrome_owner.return_value = (state, (*provenance[:2], "S-1-5-18", *provenance[3:]))
                elif fault in {"wrong-process-age", "changed-process"}:
                    listeners, _ = provenance[4]
                    stamp = "2026-12-07T06:59:58Z" if fault == "wrong-process-age" else "2026-12-07T07:00:00.5Z"
                    inventory = (listeners, ((700, stamp),))
                    changed = (state, (*provenance[:4], inventory, provenance[5]))
                    if fault == "wrong-process-age":
                        self.chrome_owner.return_value = changed
                    else:
                        self.chrome_owner.side_effect = [observed, observed, changed, changed]
                elif fault in {"unknown-launch", "missing-attribution", "wrong-attribution", "wrong-task"}:
                    with closing(sqlite3.connect(journal)) as db, db:
                        raw, = db.execute("SELECT record FROM chrome_lifecycle").fetchone()
                        saved = json.loads(raw)
                        if fault == "unknown-launch":
                            saved["launch"] = "UNKNOWN"
                        elif fault == "missing-attribution":
                            del saved["attribution"]
                        elif fault == "wrong-attribution":
                            saved["attribution"]["obligation_key"] = "f" * 64
                        else:
                            saved["request"]["task"] = "f" * 64
                        db.execute("UPDATE chrome_lifecycle SET record=?", (json.dumps(saved, sort_keys=True),))
                elif fault in {"malformed-row", "wrong-payload", "missing-opening"}:
                    with closing(sqlite3.connect(journal)) as db, db:
                        decision, raw = db.execute("SELECT decision_id, record FROM project_wakes ORDER BY rowid").fetchone()
                        row = json.loads(raw)
                        row.update({"malformed-row": {"document": None}, "wrong-payload": {"payload_sha256": "f" * 64},
                                    "missing-opening": {"opening": False}}[fault])
                        db.execute("UPDATE project_wakes SET record=? WHERE decision_id=?", (json.dumps(row), decision))
                else:
                    def drift(_):
                        if fault == "changed-raw":
                            # Change the bytes on the repeated read while retaining the same decoded record.
                            if task_read.call_count == 2:
                                with closing(sqlite3.connect(journal)) as db, db:
                                    db.execute("UPDATE chrome_lifecycle SET record=record || ' '")
                        else:
                            self.config.write_text(json.dumps(dict(json.loads(config_bytes), chrome_lifecycle="paused")),
                                                   encoding="utf-8")
                        return history

                    task_read.side_effect = drift

                receipt = self.dispatch()
                self.assertNotEqual(receipt["status"], "OBSERVED")
                self.assertFalse(receipt["wake_sent"])
                self.assertIsNone(self.values.get("UpgradePending"))
                self.stop_effect.assert_not_called()
                self.launch.assert_not_called()
                clear.assert_not_called()
                ui.assert_not_called()
                self.assertTrue(self.launch_pending)
                journal.write_bytes(original)
                self.config.write_bytes(config_bytes)
                self.values.clear()
                self.values.update(registry)
                self.chrome_owner.side_effect = None
                self.chrome_owner.return_value = observed
                self.launch_marker.side_effect = lambda _: "PRESENT"
                acquisition._clean_pending.return_value = False
                task_read.reset_mock(side_effect=True)
                task_read.return_value = history

        chrome, _ = runtime._observe_only_config(self.config, self.workspace, self.owner, lambda: False, protected=True)
        with runtime._supervisor_slot(runtime._SUPERVISOR_TICK_MUTEX):
            with self.assertRaisesRegex(runtime.RuntimeHold, f"^{runtime._LAUNCH_UNKNOWN}$"):
                runtime._project_supervisor_custody(self.workspace, self.owner, self.desktop, chrome, same_journal=True,
                                                    frozen_send_custody=lambda: True)
        task_read.assert_not_called()
        self.assertEqual(journal.read_bytes(), original)

        # An already-absent marker still requires the exact owned REQUESTED proof.
        self.launch_pending = False
        self.launch_marker.side_effect = lambda _: "ABSENT"
        with runtime._supervisor_slot(runtime._SUPERVISOR_TICK_MUTEX):
            runtime._project_supervisor_custody(self.workspace, self.owner, self.desktop, chrome, same_journal=True,
                                                frozen_send_custody=lambda: True, allow_retained_requested_launch=True)
        self.assertEqual(task_read.call_args_list, [call(self.instance)] * 2)
        self.assertEqual(journal.read_bytes(), original)
        clear.assert_not_called()

    def test_requested_launch_deploy_holds_before_stop_and_after_ambiguous_stop(self):
        journal, task_read, frozen = self.stage_requested_launch_replacement()
        runtime = self.runtime
        before = journal.read_bytes()
        unproved = (b"ACTIVE HIST_RUNNING UNKNOWN", b"READY HIST_QUEUED UNKNOWN", b"READY HIST_EXIT_0 UNKNOWN")
        for terminal in unproved:
            with self.subTest(terminal=terminal):
                task_read.return_value = terminal
                self.assertEqual(self.dispatch()["code"], runtime._LAUNCH_UNKNOWN)
                self.assertIsNone(self.values.get("UpgradePending"))
                self.stop_effect.assert_not_called()
                self.launch.assert_not_called()

        task_read.return_value = b"READY HIST_EXIT_0 SUCCESS"
        with patch.object(hostops, "_verify_prior_supervisor_source", return_value=None):
            self.assertEqual(self.dispatch()["code"], "SOURCE_CUSTODY_UNVERIFIED")
        self.assertIsNone(self.values.get("UpgradePending"))
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()
        frozen.assert_not_called()
        config, _ = runtime._observe_only_config(self.config, self.workspace, self.owner, lambda: False,
                                                 protected=True)
        with closing(sqlite3.connect(journal)) as db, db:
            decision_id, raw = db.execute("SELECT decision_id, record FROM project_wakes ORDER BY rowid").fetchone()
            row = runtime._ProjectReservation.read(raw, None)
            db.execute("UPDATE project_wakes SET record=? WHERE decision_id=?",
                       (replace(row, native_staging=True, opening=False).record(), decision_id))
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_RETIREMENT_CUSTODY_UNVERIFIED")
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()
        journal.write_bytes(before)
        with closing(sqlite3.connect(journal)) as db:
            saved = json.loads(db.execute("SELECT record FROM chrome_lifecycle").fetchone()[0])
        with self.assertRaisesRegex(runtime.RuntimeHold, "^PROJECT_JOURNAL_CONFLICT$"):
            runtime._verify_project_journal(config.runtime, requested_chrome=saved)

        native_exit = self.exited.side_effect
        self.exited.side_effect = lambda *_: False

        def lost_stop(*args):
            self.stop_stale_supervisor(*args)
            raise OSError("Lost stop reply")

        self.stop.side_effect = lost_stop
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STOP_UNKNOWN")
        original_upgrade = self.values["UpgradePending"]
        self.launch.assert_not_called()

        self.exited.side_effect = native_exit
        self.approval["comment"]["id"] += 1
        task_read.return_value = b"READY HIST_EXIT_0 UNKNOWN"
        self.assertEqual(self.dispatch()["code"], runtime._LAUNCH_UNKNOWN)
        self.assertEqual(self.values["UpgradePending"], original_upgrade)
        self.launch.assert_not_called()

        task_read.return_value = b"READY HIST_EXIT_OTHER PROJECT_LAUNCHER_UNKNOWN_EFFECT"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()
        self.assertEqual(journal.read_bytes(), before)

    def test_requested_launch_deploy_cannot_carry_into_config_or_scope_changes(self):
        journal, task_read, _ = self.stage_requested_launch_replacement()
        runtime = self.runtime
        baseline = self.config.read_bytes(), journal.read_bytes(), dict(self.values)
        changed = json.loads(baseline[0])
        changed["chrome_lifecycle"] = "paused"
        self.config.write_text(json.dumps(changed), encoding="utf-8")
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.config.write_bytes(baseline[0])

        scope = dict(hostops._PROJECT_EF02_SELECTION)
        self.approval["issue"]["body"] = event("write", self.op, {"standing_ef02": scope})["issue"]["body"]
        self.mock(hostops, "_project_ef02_deploy_scope", return_value=dict(scope, not_before="2026-12-04T00:00:01Z"))
        self.env["AI_COMMERCE_GITHUB_READ_TOKEN"] = "PRIVATE fixture credential"
        workflow = self.mock(runtime.GitHubEventSource, "_standing_workflow")

        def config_snapshot(path, _):
            payload = path.read_bytes()
            return json.loads(payload), payload

        self.mock(runtime, "_read_owned_json_snapshot", side_effect=config_snapshot)
        self.assertEqual(self.dispatch()["code"], runtime._LAUNCH_UNKNOWN)
        workflow.assert_called_once_with(project_ingress=True)
        task_read.assert_not_called()
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()
        self.assertEqual((self.config.read_bytes(), journal.read_bytes(), self.values), baseline)

    def _assert_project_deploy_retains_frozen_agy_rows(self, predecessor):
        project_account = None if predecessor == "deployed-native" else "fixture-account"
        journal, _, _ = self.stage_same_source_project_transition(project_account=project_account)
        self.stage_project_transition_journals(journal)
        runtime = self.runtime
        config = runtime._read_runtime_config(self.config, self.workspace)
        self.assertEqual(config.project.direct_project, project_account is None)
        prior_sha = "27b5b26e1c1fc53abf4fffba4e7a0f0aa0a2df43"
        prior_digest = "d9af27afdf7f0d533217f548495dc7c3d9672142ede3602d131be64af344d138"
        event_sha = "5b644f94d556606e6f8f142999ee5468a1b4e3c5"
        event_digest = "a7b8a439d9609d2181ffd5f0e772ba4c9e52fcdb56158149b43041892fd4d1da"
        if predecessor != "historical":
            prior_sha = {
                "base": "2b01adad7d85c2985e6e0fdd32b605262b755e02",
                "bound-main": "2f17e3c73a55696a14601553a567af35710bd680",
                "deployed-native": "056952b06077957618793bbf25994a888986b751",
                "final": "6ba44bec0ccee6c4793deb79f18bbf44e752ff63",
            }[predecessor]
            prior_digest = "d" * 64
        self.prior.update(config=str(self.config), config_digest=self.config_pin, comment=1000,
                          source_sha=prior_sha, source_digest=prior_digest)
        self.values["Run"] = json.dumps(self.prior)
        self.publish_health(mode=runtime._OPERATIONAL_TICK_V1, source_sha=prior_sha, source_digest=prior_digest)
        self.sha = self.env["GITHUB_SHA"] = "e05c7958c5a197512b5213db3e660f414bf5f4f4"
        self.source = hostops._persistent_clean_source.return_value = (
            "ff63a7cbcc984c19f6f5e3b4345ac4ee6f7c5622fc2f5fb4a816f47175201aad")
        if predecessor != "historical":
            self.sha = self.env["GITHUB_SHA"] = "e" * 40

            def verified_history(root, old_sha, old_digest, new_sha, new_digest, **options):
                if ((root, old_sha, old_digest, new_sha, new_digest) ==
                        (self.workspace, prior_sha, prior_digest, self.sha, self.source)
                        and options.get("require_rehashed") and options.get("require_tick")):
                    return "GIT_HISTORY_REHASHED"
                return None

            self.mock(hostops, "_verify_prior_supervisor_source", side_effect=verified_history)

        def read_history(root, args, *, stdin_bytes=None):
            self.assertEqual(root, self.workspace)
            with patch.object(subprocess, "Popen", self.git_popen):
                return self.git_run(
                    ["git", "--no-replace-objects", "--no-lazy-fetch", "-C", str(MODULE.parents[3]), *args],
                    input=stdin_bytes, capture_output=True, check=True, timeout=15,
                ).stdout

        history = self.mock(hostops, "_git_bytes", side_effect=read_history)
        for reviewed in ((event_sha, self.sha) if predecessor == "historical" else (prior_sha,)):
            self.assertTrue(hostops._prior_project_agy_job(self.workspace, reviewed))
        if predecessor == "final":
            for prior_main in ("2abf507437e3e778d2b0d925a04698da15c8265f",
                               "1da6df8e946e08c513e70cbe422368de13962a56",
                               "86d831db5040686fbb94cdd1c8fcc31ef3d0cab8",
                               "2bb10ca3e771fe804058158cfd17036d5b229c43"):
                self.assertTrue(hostops._prior_project_agy_job(self.workspace, prior_main))
            deployed = "056952b06077957618793bbf25994a888986b751"
            for path in ("wakehub_runtime/runner.py", "remote/cdp_doorbell.py"):
                def mixed_history(root, args, *, stdin_bytes=None):
                    if args == ("cat-file", "blob", f"{prior_sha}:src/ai_commerce/{path}"):
                        args = (*args[:2], f"{deployed}:src/ai_commerce/{path}")
                    return read_history(root, args, stdin_bytes=stdin_bytes)

                history.side_effect = mixed_history
                with self.subTest(unpaired=path):
                    self.assertFalse(hostops._prior_project_agy_job(self.workspace, prior_sha))
            for path, old_text, new_text in (
                ("remote/cdp_doorbell.py", b"button.click(timeout=_PROJECT_NATIVE_CLICK_MS)",
                 b"button.click(timeout=_PROJECT_NATIVE_CLICK_MS, force=True)"),
                ("wakehub_runtime/runner.py", b'update(phase="SEND_RESERVED")',
                 b'update(phase="PRE_SEND")'),
                ("remote/worker.py", b"from ctypes import wintypes as wt",
                 b"from ctypes import wintypes as wt  # mutated"),
            ):
                def mutated_history(root, args, *, stdin_bytes=None, target=path, src=old_text, dst=new_text):
                    raw = read_history(root, args, stdin_bytes=stdin_bytes)
                    if args == ("cat-file", "blob", f"{prior_sha}:src/ai_commerce/{target}"):
                        self.assertIn(src, raw)
                        return raw.replace(src, dst, 1)
                    return raw

                history.side_effect = mutated_history
                with self.subTest(mutated=path):
                    self.assertFalse(hostops._prior_project_agy_job(self.workspace, prior_sha))
            history.side_effect = read_history
        chrome, _ = runtime._observe_only_config(self.config, self.workspace, self.owner, lambda: False,
                                                 protected=True)
        scope = runtime._chrome_scope(self.owner[0], self.owner[2], chrome.sender.environment)
        self.mock(runtime, "_owned_chrome_process", return_value=("b" * 64, 125))
        browser = runtime.digest([scope, self.desktop]), "b" * 64, 125
        with closing(sqlite3.connect(journal)) as db:
            txn, first = self.stage_project_transition_packet(config, db)
            demand = config.journal._read_decision_demand(db, first.decision_id)
            with txn.execution_write(decisions=True, continuity=True):
                second_demand = replace(demand, obligation="another-frozen-review")
                config.journal._record_decision_demand(db, config.registration, second_demand)
                second, _ = config.journal._continuity_projection(
                    db, config.registration, first.execution_id, second_demand.decision_id, True)
                config.journal._save_continuity_packet(db, second)
            for packet, document in ((first, "d" * 64), (second, "e" * 64)):
                request = runtime._ProjectDoorbell.for_packet(
                    config.registration.binding, config.project, runtime._ProjectReservation.id_for(packet, config.project),
                    packet, continuation=runtime._project_wake_preview(db, config.registration, packet))
                staged = predecessor == "deployed-native" and packet == second
                row = runtime._ProjectReservation(
                    config.project, "PRE_SEND" if staged else "SEND_RESERVED",
                    document=document, opening=True, browser=browser, native_staging=staged,
                    payload_sha256=runtime.bytes_digest(request.canonical_bytes))
                runtime._write_project_wake(txn, packet, row, start=True)

        agy = self.mock(runtime, "_launch_agy", side_effect=AssertionError("retirement called AGY"))
        ui = self.mock(runtime.LocalChromeDoorbellAdapter, "project_decision_ui",
                       side_effect=AssertionError("retirement called Project UI"))
        before = journal.read_bytes()
        live_values = dict(self.values)
        self.values["Run"] = json.dumps({**self.prior, "source_digest": event_digest})
        self.publish_health(mode=runtime._OPERATIONAL_TICK_V1, source_sha=prior_sha, source_digest=event_digest)
        self.assertEqual(self.dispatch()["code"], "SOURCE_CUSTODY_UNVERIFIED")
        self.assertIsNone(self.values.get("UpgradePending"))
        self.values.update(live_values)

        tampered_sections = (
            ("wakehub_runtime/runner.py", b"return observe() if pending else tick()", b"return tick()"),
            ("remote/worker.py", b"limits.basic.flags = 0x2000", b"limits.basic.flags = 0x0800"),
        )
        if predecessor in ("final", "deployed-native"):
            tampered_sections += (
                ("wakehub_runtime/runner.py", b'args["native_send"] = True', b'args["native_send"] = False'),
                ("wakehub_runtime/runner.py", b"before_send=before_send, document=surface.document,",
                 b"before_send=lambda: None, document=surface.document,"),
                ("remote/cdp_doorbell.py", b"button.click(timeout=", b"button.click(force=True, timeout="),
            )
        else:
            tampered_sections += (
                ("wakehub_runtime/runner.py", b"agy = _launch_agy(chrome.runtime,",
                 b"agy = _other_sender(chrome.runtime,"),
            )
        for path, old, new in tampered_sections:
            with self.subTest(tampered=old):
                spec = ("cat-file", "blob", f"{prior_sha}:src/ai_commerce/{path}")

                def tampered_history(root, args, **options):
                    source = read_history(root, args, **options)
                    if args == spec:
                        self.assertEqual(source.count(old), 1)
                        return source.replace(old, new, 1)
                    return source

                with patch.object(hostops, "_git_bytes", side_effect=tampered_history) as history:
                    if config.project.direct_project:
                        self.assertFalse(hostops._prior_project_agy_job(self.workspace, prior_sha))
                    else:
                        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_DELIVERY_UNRESOLVED")
                    history.assert_any_call(self.workspace, spec)
                self.assertEqual(self.values, live_values)
                self.assertEqual(journal.read_bytes(), before)
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()

        for column, value, reason in (
            ("record", "{", None),
            ("record", replace(row, payload_sha256="f" * 64).record(), "PROJECT_RESERVATION_INVALID"),
            ("record", replace(row, selection=runtime.ProjectSelection("g-p-other", "fixture")).record(),
             "PROJECT_JOURNAL_CONFLICT"),
            ("packet_id", first.packet_id, "PROJECT_RESERVATION_INVALID"),
            ("packet_id", "0" * 64, "PROJECT_RESERVATION_INVALID"),
        ):
            with self.subTest(column=column, reason=reason):
                with closing(sqlite3.connect(journal)) as db, db:
                    db.execute(f"UPDATE project_wakes SET {column}=? WHERE decision_id=?",
                               (value, second.decision_id))
                with redirect_stderr(io.StringIO()) as log:
                    self.assertEqual(self.dispatch()["code"], "SUPERVISOR_RETIREMENT_CUSTODY_UNVERIFIED")
                if reason is not None:
                    self.assertIn(f"SUPERVISOR_PROJECT_CUSTODY {reason}", log.getvalue())
                self.stop_effect.assert_not_called()
                self.launch.assert_not_called()
                journal.write_bytes(before)
        with self.assertRaisesRegex(runtime.RuntimeHold, "PROJECT_JOURNAL_CONFLICT"):
            runtime._verify_project_journal(config, rebind=True)

        observed = self.mock(runtime, "_verify_project_journal", wraps=runtime._verify_project_journal)
        native_exit = self.exited.side_effect
        self.exited.side_effect = lambda *_: False
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STOP_UNKNOWN")
        self.launch.assert_not_called()
        self.assertEqual(journal.read_bytes(), before)
        self.assertEqual(observed.call_count, 1)

        # A new approval can resume the exact stopped instance. The old
        # records survive both checks and a subsequent already-current read.
        self.exited.side_effect = native_exit
        self.approval["comment"]["id"] += 1
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.assertEqual(observed.call_count, 2)
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        self.assertEqual(observed.call_count, 2)
        self.assertEqual(journal.read_bytes(), before)
        self.exited.assert_any_call(123, 456)
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()
        agy.assert_not_called()
        ui.assert_not_called()

    def test_operational_prior_source_checks_tick_fence_independent_of_legacy_dispatch(self):
        source = Path(self.runtime.__file__).read_bytes()
        self.assertTrue(hostops._prior_operational_tick_fence(source))
        self.assertFalse(hostops._prior_legacy_retirement_guards(source))
        self.assertFalse(hostops._prior_operational_tick_fence(source.replace(
            b"stack.enter_context(_supervisor_slot(_SUPERVISOR_TICK_MUTEX))", b"pass")))
        self.assertFalse(hostops._prior_operational_tick_fence(source.replace(
            b"return observe() if pending else tick()", b"return tick()")))

        prior, current, blob = "a" * 40, "b" * 40, "c" * 40
        name = "ai_commerce/wakehub_runtime/runner.py"
        manifest = [[name, hashlib.sha256(source).hexdigest()]]
        pin = hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode("ascii")).hexdigest()
        output = {
            ("rev-parse", "--verify", f"{prior}^{{commit}}"): f"{prior}\n".encode("ascii"),
            ("merge-base", "--is-ancestor", prior, current): b"",
            ("ls-tree", "-r", "-z", prior, "--", "src/ai_commerce"):
                f"100644 blob {blob}\tsrc/{name}\0".encode("ascii"),
            ("cat-file", "--batch"): f"{blob} blob {len(source)}\n".encode("ascii") + source + b"\n",
        }
        self.mock(hostops, "_git_bytes", side_effect=lambda _root, args, **_options: output[args])
        self.assertEqual(hostops._verify_prior_supervisor_source(
            self.workspace, prior, pin, current, "f" * 64, require_tick=True), "GIT_HISTORY_REHASHED")
        self.assertEqual(hostops._verify_prior_supervisor_source(
            self.workspace, prior, "0" * 64, current, "f" * 64, require_tick=True, report_failure=True),
            "ACTIVE_SOURCE_DIGEST_MISMATCH")

    def test_project_transition_deploy_requires_project_config_source_and_chrome_pins(self):
        self.stage_same_source_project_transition()
        runtime = self.runtime
        mailbox = self.project_transition_mailbox("orphan-terminal")
        self.values.update(mailbox)
        before, config = dict(self.values), self.config.read_bytes()
        for case in ("project", "source", "chrome", "legacy-only", "config-pin"):
            with self.subTest(case=case), ExitStack() as stack:
                raw = json.loads(config)
                if case == "project":
                    selection = runtime.ProjectSelection("g-p-" + "a" * 32)
                    raw[runtime._PROJECT_WAKE]["project_id"] = selection.project_id
                    raw["registration"]["binding"]["chat_url"] = selection.project_url
                elif case == "source":
                    raw["registration"]["source_sha"] = "f" * 40
                elif case == "chrome":
                    env, value = acquisition._supervisor_9444_config.return_value
                    stack.enter_context(patch.object(acquisition._supervisor_9444_config, "return_value",
                                                     (env, {**value, "allow_launch": False})))
                elif case == "legacy-only":
                    stack.enter_context(patch.dict(self.env, {
                        "AI_COMMERCE_WAKEHUB_CONFIG": self.prior["config"]}))
                    stack.enter_context(patch.object(acquisition, "_read_pinned_legacy_json",
                                                     return_value=json.loads(Path(self.prior["config"]).read_bytes())))
                else:
                    stack.enter_context(patch.object(self.deploy_config, "side_effect", lambda *_: ("f" * 64, True)))
                self.config.write_text(json.dumps(raw), encoding="utf-8")
                self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ENROLLMENT_UNRESOLVED")
                self.assertEqual(self.values, before)
        self.store.assert_not_called()
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()

    def test_upgrades_one_proven_legacy_instance_after_main_sync(self):
        self.stale_supervisor()
        self.config.write_bytes(b"existing Chrome config")
        health = self.values.pop("Health")
        self.values["RetiredPending_old"] = "original historical UNKNOWN"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()
        self.values["Health"] = health
        self.stop.reset_mock()
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"], receipt["source_sha"]),
                         ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED", self.sha))
        self.assertFalse(receipt["wake_sent"])
        self.assertFalse(receipt["exact_chat_verified"])
        self.assertNotIn(self.prior["instance"], json.dumps(receipt))
        self.history.assert_not_called()
        self.browser.assert_not_called()
        self.assertEqual(self.config.read_bytes(), b"existing Chrome config")
        self.assertEqual(self.values["RetiredPending_old"], "original historical UNKNOWN")
        self.assertEqual(json.loads(self.values["Run"]), {**self.deployment_intent(self.replacement_nonce),
                                                          "instance": self.state})
        self.assertIsNone(self.values["UpgradePending"])
        self.assertIsNone(self.values["StartPending"])
        self.assertFalse(any(key.startswith("RetiredRun_") for key in self.values))
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        self.stop.assert_called_once()
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()
        self.assertNotIn("install", self.modes)
        self.spawn.assert_not_called()

    def test_observer_replacement_preserves_resolved_old_enrollment_and_holds_unknown(self):
        from ai_commerce.production_orchestration.contracts import digest

        self.stale_supervisor()
        runtime = self.runtime
        intent = {key: self.prior[key] for key in runtime._ENROLLMENT_PINS}
        intent.update(schema=runtime._ENROLLMENT_SCHEMA, nonce="9" * 32, issue_number=16, comment_id=1000,
                      selection_id="1" * 64, issued_ms=0, expires_ms=runtime._ENROLLMENT_LEASE_MS)
        raw = self.values[runtime._ENROLLMENT_INTENT] = json.dumps(intent)
        receipt = {"intent": digest(intent), "pid": 700, "code": runtime._ENROLLMENT_UNKNOWN}
        self.values[runtime._ENROLLMENT_RECEIPT] = json.dumps(receipt)
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ENROLLMENT_UNRESOLVED")
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()
        receipt["code"] = "LOCAL_CHAT_REGISTERED_UI_EVIDENCE"
        terminal = self.values[runtime._ENROLLMENT_RECEIPT] = json.dumps(receipt)
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.assertEqual(self.values[runtime._ENROLLMENT_INTENT], raw)
        self.assertEqual(self.values[runtime._ENROLLMENT_RECEIPT], terminal)
        self.stop_effect.assert_called_once()

    def mock_owned_legacy_chrome(self, env):
        marker = env.user_data_dir / "lockfile"
        marker.write_bytes(b"opaque marker")
        created = "2026-11-26T01:00:00Z"
        proc = {"ProcessId": 700, "ExecutablePath": str(env.executable), "CommandLine": json.dumps(env.command()),
                "SessionId": self.owner[1], "OwnerSid": self.owner[2], "CreationDate": created,
                "CreatedTicks": acquisition._creation_ticks(created)}
        inventory = {"listeners": [{"OwningProcess": 700, "LocalAddress": "127.0.0.1", "LocalPort": 9444}],
                     "processes": [proc]}
        expected = acquisition._legacy_health_inventory(env, inventory, session=self.owner[1], sid=self.owner[2])
        query = self.mock(acquisition, "_query_windows", return_value=inventory)
        self.mock(acquisition, "_require_operator_control")
        holder = Mock(return_value=True)
        native = self.mock(acquisition, "_NativeEnrollment", return_value=SimpleNamespace(observe_marker=holder))
        observed = []
        self.mock(acquisition, "_probe_cdp", side_effect=lambda _: observed.append(self.state))
        return marker, expected, query, native, holder, observed

    def test_legacy_chrome_and_history_checks_remain_read_diagnostics(self):
        env, _ = self.setup_legacy_health_only_config()
        self.stale_supervisor(health="CHROME_OBSERVATION_HOLD", mock_browser=False)
        prior_guid = self.state
        marker, _, query, native, holder, observed = self.mock_owned_legacy_chrome(env)
        config_bytes = self.config.read_bytes()
        self.prior_startup()
        self.probe_state = "TASK_INSTANCE_PRESENT"
        before = dict(self.values)
        approval = self.approval
        self.assertEqual(self.dispatch_task_probe()["code"],
                         self.active_probe_code("ACTIVE_LEGACY_RETIREMENT_ELIGIBLE", "CHROME_OWNED",
                                                "GIT_HISTORY_REHASHED"))
        self.assertEqual(self.values, before)
        self.store.assert_not_called()
        self.stop.assert_not_called()
        self.assertEqual(observed, [prior_guid, prior_guid])
        self.approval = approval
        self.env["GITHUB_EVENT_NAME"] = "issue_comment"
        self.history.reset_mock()
        query.reset_mock()
        native.reset_mock()
        holder.reset_mock()
        observed.clear()

        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED"))
        self.history.assert_not_called()
        query.assert_not_called()
        native.assert_not_called()
        holder.assert_not_called()
        self.assertEqual(observed, [])
        self.assertEqual((self.config.read_bytes(), marker.read_bytes()), (config_bytes, b"opaque marker"))
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()
        self.spawn.assert_not_called()

    def test_legacy_retirement_migrates_only_exact_obsolete_registration_after_exit(self):
        self.stale_supervisor(health="ENROLLMENT_PROFILE_LOCK_UNPROVEN")
        self.prior_task_definition = True

        def start(nonce):
            self.stop_effect.assert_called_once()
            self.assertFalse(self.prior_task_definition)
            self.assertEqual(self.modes.count("migrate"), 1)
            return self.start_replacement(nonce)

        self.launch.side_effect = start
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.assertNotIn("install", self.modes)
        self.launch.assert_called_once()

    def test_replacement_does_not_compare_browser_pid_or_creation_time(self):
        env, _ = self.setup_legacy_health_only_config()
        self.stale_supervisor(mock_browser=False)
        marker, _, query, _, holder, observed = self.mock_owned_legacy_chrome(env)
        config_before = self.config.read_bytes()
        query.side_effect = AssertionError("No listener PID or creation time comparison belongs in Deploy")
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED"))
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.assertEqual((self.config.read_bytes(), marker.read_bytes()), (config_before, b"opaque marker"))
        query.assert_not_called()
        holder.assert_not_called()
        self.assertEqual(observed, [])
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()

    def test_replacement_does_not_require_browser_observation(self):
        self.stale_supervisor()
        self.browser.side_effect = acquisition.AcquisitionBlocked("WINDOWS_PROBE_UNAVAILABLE")
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED"))
        self.assertFalse(receipt["wake_sent"])
        self.assertIsNone(self.values["UpgradePending"])
        self.assertIsNone(self.values["StartPending"])
        self.browser.assert_not_called()
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()

    def test_replacement_refuses_unidentified_supervisor_process(self):
        self.stale_supervisor()
        self.browser.side_effect = acquisition.AcquisitionBlocked("FOREIGN_PORT_OWNER")
        before = dict(self.values)
        self.upgrade_process_matches = False
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.assertEqual(self.values, before)
        self.browser.assert_not_called()
        self.store.assert_not_called()
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()

    def test_native_task_process_proof_requires_correlated_health_mode_for_replacement(self):
        self.stale_supervisor()
        foreign_health = json.loads(self.values["Health"])
        foreign_health["nonce"] = "f" * 32
        for health in (None, json.dumps(foreign_health)):
            with self.subTest(health_present=health is not None):
                self.values["Health"] = health
                before = dict(self.values)
                self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
                self.assertEqual(self.values, before)
        self.history.assert_not_called()
        self.retirement_custody.assert_not_called()
        self.store.assert_not_called()
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()

    def test_retirement_with_lost_reservation_starts_nothing(self):
        self.stale_supervisor()

        def stop_then_lose_reservation(*args):
            self.stop_stale_supervisor(*args)
            self.values["UpgradePending"] = "unreadable after observed exit"

        self.stop.side_effect = stop_then_lose_reservation
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.assertEqual(self.values["UpgradePending"], "unreadable after observed exit")
        self.assertEqual(json.loads(self.values["Run"]), self.prior)
        self.stop_effect.assert_called_once()
        self.launch.assert_not_called()

    def test_replacement_rechecks_exact_action_before_terminating_held_handle(self):
        self.stale_supervisor(health="PROFILE_LOCK_HOLD")
        before = dict(self.values)

        def change_action(pid, created, executable, owner, checkpoint):
            self.upgrade_process_matches = False
            self.stop_stale_supervisor(pid, created, executable, owner, checkpoint)

        self.stop.side_effect = change_action
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.assertEqual(self.values, before)
        self.stop.assert_called_once()
        self.live_process.assert_any_call(123, self.executable, self.owner)
        self.browser.assert_not_called()
        self.store.assert_not_called()
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()

    def test_protected_legacy_read_keeps_exact_chrome_failure_stage(self):
        env, value = self.setup_legacy_health_only_config()
        self.stale_supervisor(health="CHROME_OBSERVATION_HOLD", mock_browser=False)
        marker, _, query, _, holder, _ = self.mock_owned_legacy_chrome(env)
        self.env["AI_COMMERCE_WAKEHUB_CONFIG"] = str(self.config)
        self.probe_state = "TASK_INSTANCE_PRESENT"
        inventory = query.return_value
        listener, = inventory["listeners"]
        process, = inventory["processes"]
        changed = {**inventory, "processes": [{**process, "CreationDate": "2026-11-26T01:00:01Z"}]}
        foreign = {**inventory, "listeners": [{**listener, "OwningProcess": 699}]}
        absent = {"listeners": [], "processes": []}
        before = dict(self.values)

        def check(code):
            receipt = self.dispatch_task_probe()
            self.assertEqual((receipt["status"], receipt["code"]), (
                "OBSERVED", self.active_probe_code("ACTIVE_LEGACY_RETIREMENT_ELIGIBLE", code,
                                                   "GIT_HISTORY_REHASHED"),
            ))
            self.assertEqual(self.values, before)

        for error, code in (
            (acquisition.AcquisitionBlocked("POWERSHELL_UNAVAILABLE"), "POWERSHELL_UNAVAILABLE"),
            (acquisition.AcquisitionBlocked("PROCESS_IDENTITY_UNKNOWN"), "PROCESS_IDENTITY_UNKNOWN"),
            *((acquisition.AcquisitionBlocked(code), code)
              for code in sorted(acquisition._WINDOWS_PROBE_FAILURE_CODES)),
            (RuntimeError("PRIVATE_NATIVE_INVENTORY"), "WINDOWS_PROBE_UNAVAILABLE"),
            (acquisition.AcquisitionBlocked("PRIVATE_NATIVE_INVENTORY"), "WINDOWS_PROBE_UNAVAILABLE"),
        ):
            with self.subTest(code=code):
                query.side_effect = error
                check(code)
        query.side_effect = [inventory, changed]
        check("CHROME_OBSERVATION_CHANGED")
        query.side_effect = [foreign]
        check("BROWSER_OWNERSHIP_UNPROVEN")
        query.side_effect = None
        for code in sorted(acquisition._LEGACY_MARKER_HOLDS):
            with self.subTest(code=code):
                holder.side_effect = acquisition._EnrollmentHold(code)
                check(code)
        holder.side_effect = OSError("PRIVATE_MARKER_DETAIL")
        check("LEGACY_MARKER_ACCESS_UNPROVEN")
        holder.side_effect = None
        with patch.object(acquisition, "_probe_cdp", side_effect=RuntimeError("PRIVATE_CDP")):
            check("CDP_PROTOCOL_UNAVAILABLE")
        with patch.object(acquisition, "_supervisor_9444_config", side_effect=OSError("PRIVATE_CONFIG")):
            check("LOCAL_CONFIG_INVALID")
        with patch.object(self.config_read.return_value[0], "_owner_context", side_effect=OSError("PRIVATE_OWNER")):
            check("WINDOWS_OWNER_CONTEXT_UNVERIFIED")
        query.return_value = absent
        check("ENROLLMENT_PROFILE_LOCK_UNPROVEN")
        marker.unlink()
        check("CHROME_ABSENT")
        self.assertEqual(json.loads(self.config.read_bytes()), value)
        self.assert_task_probe_has_no_effects(config_inspected=True)


    def test_historical_continuity_unknown_reconciles_only_the_proven_supervisor_start(self):
        self.stale_supervisor(operational=True)
        raw_prior = self.values["Run"]
        self.state = "baada257-28df-48ab-8af9-c61e1d86d41a"
        self.launched_nonce = "f" * 32
        intent = self.intent(self.launched_nonce)
        target = hashlib.sha256(json.dumps({key: value for key, value in intent.items() if key != "nonce"},
                                          sort_keys=True).encode()).hexdigest()
        history_key = f"RetiredRun_{self.prior['nonce']}"
        preserved = {self.runtime._PROJECT_SETUP_START: "pending browser effect", history_key: "existing archive"}
        self.values.update(preserved)
        self.values.update(Run=None, StartPending=json.dumps({**intent, "instance": self.state}),
                           UpgradePending=json.dumps({
                               "issue": 17, "comment": 1001, "start_comment": 1001, "run": raw_prior,
                               "pid": 123, "created": 456, "mode": self.runtime._CHROME_HEALTH_ONLY,
                               "target": target, "target_sha": self.sha, "nonce": self.launched_nonce,
                               "archive": "9" * 64, "prior_source_provenance": "CURRENT_SOURCE_EXACT",
                               "chrome_before": None,
                           }))
        self.publish_health(nonce=self.launched_nonce, pid=124, created=999,
                            mode=self.runtime._OPERATIONAL_TICK_V1, health="CHROME_ABSENT")
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        original = dict(self.values)
        for moved_main in (False, True):
            with self.subTest(moved_main=moved_main):
                self.values.clear()
                self.values.update(original)
                if moved_main:
                    self.sha = self.env["GITHUB_SHA"] = "6" * 40
                    self.source = "7" * 64
                    hostops._persistent_clean_source.return_value = self.source
                receipt = self.dispatch()
                expected = (("HOLD", "SUPERVISOR_START_NOT_ATTEMPTED") if moved_main
                            else ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED"))
                self.assertEqual((receipt["status"], receipt["code"]), expected)
                self.assertFalse(receipt["wake_sent"])
                self.assertIsNone(self.values["StartPending"])
                self.assertIsNone(self.values["UpgradePending"])
                self.assertEqual({key: self.values[key] for key in preserved}, preserved)
                self.assertEqual(json.loads(self.values["Run"]), {**intent, "instance": self.state})
        self.browser.assert_not_called()
        self.stop.assert_not_called()
        self.launch.assert_not_called()

    def test_current_health_reuses_liveness_with_a_browser_hold_but_rejects_invalid_health(self):
        self.stale_supervisor()
        self.values["Run"] = json.dumps({**self.intent(self.nonce), "instance": self.instance})
        for mode in (self.runtime._OPERATIONAL_TICK_V1, self.runtime._CHROME_HEALTH_ONLY):
            self.publish_health(mode=mode, health="CHROME_OBSERVATION_HOLD")
            before = dict(self.values)
            self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
            self.assertEqual(self.values, before)
        self.publish_health(mode=self.runtime._OPERATIONAL_TICK_V1, health="UNKNOWN")
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_ACTIVE_UNVERIFIED")
        self.history.assert_not_called()
        self.browser.assert_not_called()
        self.store.assert_not_called()
        self.stop.assert_not_called()
        self.launch.assert_not_called()

    def test_legacy_lock_upgrade_commits_current_run_while_browser_holds(self):
        self.stale_supervisor(health="ENROLLMENT_PROFILE_LOCK_UNPROVEN")

        def start_held(nonce):
            instance = self.start_replacement(nonce)
            health = json.loads(self.values["Health"])
            self.publish_health(**dict(health, health="LEGACY_MARKER_HOLDER_UNPROVEN"))
            return instance

        self.launch.side_effect = start_held
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED"))
        self.assertIsNone(self.values["UpgradePending"])
        self.assertIsNone(self.values["StartPending"])
        self.assertEqual(json.loads(self.values["Run"])["nonce"], self.replacement_nonce)
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()

    def test_operational_upgrade_fences_delivery_and_uses_read_only_target_ticks(self):
        self.stale_supervisor(operational=True)
        slots = set()

        @contextmanager
        def slot(name):
            if name in slots:
                raise self.runtime.RuntimeHold("SUPERVISOR_ACTIVE")
            slots.add(name)
            try:
                yield
            finally:
                slots.remove(name)

        self.runtime._supervisor_slot.side_effect = slot
        active = Mock(side_effect=lambda: self.dispatch()["code"])
        observe = Mock(return_value="read-only")
        elapsed = 0.0

        def wait_for_tick(seconds):
            nonlocal elapsed
            self.assertLessEqual(seconds, 0.25)
            self.assertGreater(seconds, 0)
            self.assertLessEqual(elapsed + seconds, 120)
            elapsed += seconds

        with patch.object(hostops, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=wait_for_tick)):
            self.assertEqual(self.runtime._protected_operational_tick(active, observe),
                             "SUPERVISOR_OPERATIONAL_TICK_ACTIVE")
        self.assertEqual(elapsed, 120)
        self.store.assert_not_called()
        self.stop.assert_not_called()
        self.launch.assert_not_called()

        def stop_with_fence(*args):
            self.assertEqual(self.runtime._protected_operational_tick(active, observe).code, "SUPERVISOR_ACTIVE")
            self.stop_stale_supervisor(*args)

        def start_with_fence(nonce):
            self.assertEqual(self.runtime._protected_operational_tick(active, observe), "read-only")
            return self.start_replacement(nonce)

        self.stop.side_effect = stop_with_fence
        self.launch.side_effect = start_with_fence
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        hostops.time.sleep.assert_not_called()
        self.history.assert_not_called()
        self.browser.assert_not_called()
        active.assert_called_once()
        observe.assert_called_once()
        self.stop_effect.assert_called_once()
        self.launch.assert_called_once()

    def test_live_upgrade_rechecks_custody_after_waiting_for_tick_slot(self):
        self.stale_supervisor(operational=True)
        runtime = self.runtime
        original = dict(self.values)
        config_pin = self.config_pin
        for fault, code in (
            ("slot", "SUPERVISOR_OPERATIONAL_TICK_ACTIVE"),
            ("instance", "SUPERVISOR_ACTIVE_UNVERIFIED"),
            ("config", "LOCAL_CONFIG_CHANGED"),
            ("Run", "SUPERVISOR_ACTIVE_UNVERIFIED"),
            ("StartPending", "SUPERVISOR_ACTIVE_UNVERIFIED"),
            ("UpgradePending", "SUPERVISOR_ACTIVE_UNVERIFIED"),
        ):
            with self.subTest(fault=fault):
                self.values.clear()
                self.values.update(original)
                self.state = self.instance
                self.config_pin = config_pin
                elapsed = 0.0
                expected = dict(original)

                @contextmanager
                def slot(name):
                    if name == runtime._SUPERVISOR_TICK_MUTEX and elapsed == 0:
                        reason = "SUPERVISOR_SLOT_UNAVAILABLE" if fault == "slot" else "SUPERVISOR_ACTIVE"
                        raise runtime.RuntimeHold(reason)
                    yield

                def wait(seconds):
                    nonlocal elapsed
                    self.assertNotEqual(fault, "slot")
                    self.assertEqual(seconds, 0.25)
                    self.assertEqual(elapsed, 0)
                    self.store.assert_not_called()
                    self.stop.assert_not_called()
                    elapsed += seconds
                    if fault == "instance":
                        self.state = "baada257-28df-48ab-8af9-c61e1d86d41a"
                    elif fault == "config":
                        self.config_pin = "8" * 64
                    else:
                        expected[fault] = self.values[fault] = json.dumps(dict(self.prior, nonce="f" * 32))

                with (patch.object(runtime, "_supervisor_slot", side_effect=slot),
                      patch.object(hostops, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=wait))):
                    receipt = self.dispatch()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", code))
                self.assertEqual(elapsed, 0 if fault == "slot" else 0.25)
                self.assertEqual(self.values, expected)
                self.store.assert_not_called()
                self.stop_effect.assert_not_called()
                self.launch.assert_not_called()
                self.stop.reset_mock()

    def test_upgrade_rejects_unproven_process_or_inflight_effects_but_allows_enrollment_preparation(self):
        self.stale_supervisor(health="CHROME_OBSERVATION_HOLD")
        clean = dict(self.values)
        def enrollment(selection):
            return json.dumps({"schema": self.runtime._ENROLLMENT_SCHEMA, "issue_number": 17, "comment_id": 1001,
                               "selection_id": selection, "issued_ms": 0, "expires_ms": self.runtime._ENROLLMENT_LEASE_MS,
                               **{key: self.prior[key] for key in self.runtime._ENROLLMENT_PINS}})

        for fault in ("instance", "owner", "task_changed", "commandline", "enrollment", "start_pending", "upgrade_pending"):
            with self.subTest(fault=fault):
                self.values.clear()
                self.values.update(clean)
                self.state = self.instance
                run = json.loads(self.values["Run"])
                if fault == "instance":
                    run["instance"] = "baada257-28df-48ab-8af9-c61e1d86d41a"
                self.live_process.side_effect = (
                    self.runtime.RuntimeHold("SUPERVISOR_PROCESS_UNVERIFIED") if fault == "owner" else None)
                self.live_process.return_value = 456
                self.upgrade_task_matches = fault != "task_changed"
                self.upgrade_process_matches = fault != "commandline"
                if fault == "enrollment":
                    self.values[self.runtime._ENROLLMENT_INTENT] = enrollment("1" * 64)
                if fault == "start_pending":
                    self.values["StartPending"] = json.dumps(run)
                self.values["Run"] = json.dumps(run)
                if fault == "upgrade_pending":
                    self.values["UpgradePending"] = json.dumps({
                        "issue": 17, "comment": 1001, "start_comment": 1001, "run": self.values["Run"],
                        "pid": 123, "created": 456, "target": "a" * 64, "chrome": "b" * 64,
                    })
                before = dict(self.values)
                self.assertEqual(self.dispatch()["status"], "HOLD")
                self.assertEqual(self.values, before)
        self.store.assert_not_called()
        self.stop_effect.assert_not_called()
        self.launch.assert_not_called()

        self.values.clear()
        self.values.update(clean)
        self.values[self.runtime._ENROLLMENT_INTENT] = enrollment(None)
        self.live_process.side_effect = lambda pid, *_: 456 if pid == 123 else 999
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.assertEqual(self.values[self.runtime._ENROLLMENT_INTENT], enrollment(None))
        self.stop_effect.assert_called_once()
        self.launch.assert_called_once()

    def test_upgrade_lost_stop_reply_observes_and_never_retries_the_stop(self):
        self.stale_supervisor()

        def lose_stop(*args):
            args[-1]()  # The stop reservation is durable, but no exit is observed yet.
            raise OSError("PRIVATE stop reply lost")

        self.stop.side_effect = lose_stop
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STOP_UNKNOWN")
        reserved = self.values["UpgradePending"]
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STOP_UNKNOWN")
        self.state = "READY"
        self.active.return_value = False
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_NOT_ATTEMPTED")
        self.assertEqual(self.values["UpgradePending"], reserved)
        self.launch.assert_not_called()
        self.env["GITHUB_RUN_ATTEMPT"] = "1"
        self.approval["comment"]["id"] = 1002
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.stop.assert_called_once()
        self.launch.assert_called_once()

    def test_upgrade_lost_start_reply_reconciles_the_new_nonce(self):
        self.stale_supervisor()
        self.launch.side_effect = OSError("PRIVATE start reply lost")
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        pending = self.values["StartPending"]
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        self.assertEqual(self.values["StartPending"], pending)
        self.start_replacement(json.loads(pending)["nonce"])
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.stop.assert_called_once()
        self.launch.assert_called_once()

    def test_legacy_recovery_leaves_matching_and_unrelated_upgrade_evidence_for_deploy(self):
        self.stale_supervisor()
        approval = self.approval
        self.launch.side_effect = OSError("PRIVATE start reply lost")
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        pending = self.values["StartPending"]
        self.start_replacement(json.loads(pending)["nonce"])
        for nonce in (self.replacement_nonce, "0" * 32):
            self.values["StartPending"] = json.dumps(dict(json.loads(pending), nonce=nonce))
            before = dict(self.values)
            self.assertEqual(self.dispatch_recovery()["code"], "SUPERVISOR_START_UNKNOWN")
            self.assertEqual(self.values, before)
        self.approval = approval
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        self.assertEqual(self.values, before)
        self.values["StartPending"] = pending
        before = dict(self.values)
        self.upgrade_process_matches = False
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        self.assertEqual(self.values, before)
        self.upgrade_process_matches = True
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.stop_effect.assert_called_once()
        self.launch.assert_called_once()

    def assert_upgrade_finishes_after_registry_interruption(self, interrupted_key):
        self.stale_supervisor()

        def interrupt(name, value):
            self.values[name] = value
            if name == interrupted_key and (name == "Run") == (value is not None):
                raise OSError("PRIVATE interrupted after durable write")

        self.store.side_effect = interrupt
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        self.assertEqual(json.loads(self.values["Run"])["nonce"], self.replacement_nonce)
        self.store.side_effect = self.values.__setitem__
        code = ("SUPERVISOR_STARTED_HEALTH_OBSERVED" if interrupted_key == "Run"
                else "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        self.assertEqual(self.dispatch()["code"], code)
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNone(self.values["UpgradePending"])
        self.stop_effect.assert_called_once()
        self.launch.assert_called_once()

    def test_upgrade_resumes_after_committing_run(self):
        self.assert_upgrade_finishes_after_registry_interruption("Run")

    def test_upgrade_resumes_after_retiring_start_pending(self):
        self.assert_upgrade_finishes_after_registry_interruption("StartPending")

    def test_upgrade_reuses_committed_run_after_retiring_the_upgrade(self):
        self.assert_upgrade_finishes_after_registry_interruption("UpgradePending")

    def test_upgrade_lost_stop_reply_can_continue_after_observed_exit(self):
        self.stale_supervisor()

        def stop_then_lose_reply(*args):
            self.stop_stale_supervisor(*args)
            raise OSError("PRIVATE stop reply lost")

        self.stop.side_effect = stop_then_lose_reply
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.stop.assert_called_once()
        self.stop_effect.assert_called_once_with(123, 456)
        self.launch.assert_called_once()

    def test_upgrade_known_start_failure_requires_a_fresh_approval(self):
        self.stale_supervisor()
        self.launch.side_effect = lambda _: "NOT_ATTEMPTED"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_NOT_ATTEMPTED")
        self.assertIsNone(self.values["StartPending"])
        self.assertIsNotNone(self.values["UpgradePending"])
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_NOT_ATTEMPTED")
        self.launch.assert_called_once()
        self.approval["comment"]["id"] = 1002
        self.launch.side_effect = self.start_replacement
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.assertEqual(self.launch.call_count, 2)
        self.stop.assert_called_once()

    def test_upgrade_can_continue_on_a_verified_newer_main_after_observed_exit(self):
        self.stale_supervisor()
        self.launch.side_effect = lambda _: "NOT_ATTEMPTED"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_NOT_ATTEMPTED")
        prior = json.loads(self.values["UpgradePending"])
        self.sha = self.env["GITHUB_SHA"] = "f" * 40
        self.source = "5" * 64
        hostops._persistent_clean_source.return_value = self.source
        ancestry = self.mock(hostops, "_git_bytes", side_effect=AssertionError("Historical ancestry must be unused"))
        self.approval["comment"]["id"] = 1002

        def start_newer(nonce):
            reserved = json.loads(self.values["UpgradePending"])
            self.assertEqual((reserved["target_sha"], reserved["start_comment"], reserved["nonce"]),
                             (self.sha, 1002, nonce))
            for key in ("run", "pid", "created", "comment"):
                self.assertEqual(reserved[key], prior[key])
            return self.start_replacement(nonce)

        self.launch.side_effect = start_newer
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        ancestry.assert_not_called()
        self.stop.assert_called_once()
        self.assertEqual(self.launch.call_count, 2)

    def test_upgrade_never_rekeys_an_unresolved_start_on_newer_main(self):
        self.stale_supervisor()
        self.launch.side_effect = OSError("PRIVATE start reply lost")
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        before = dict(self.values)
        self.sha = self.env["GITHUB_SHA"] = "f" * 40
        self.approval["comment"]["id"] = 1002
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
        self.assertEqual(self.values, before)
        self.stop.assert_called_once()
        self.launch.assert_called_once()

    def test_operational_upgrade_holds_after_stop_if_current_source_or_config_changes(self):
        self.stale_supervisor(operational=True)
        self.browser.side_effect = ["2" * 64, "3" * 64]
        before = dict(self.values)
        config_pin = self.config_pin
        source = hostops._persistent_clean_source

        def stop_then_drift(*args):
            self.stop_stale_supervisor(*args)
            if drift == "config":
                self.config_pin = "f" * 64
            else:
                source.return_value = "f" * 64

        self.stop.side_effect = stop_then_drift
        for drift, code in (("config", "LOCAL_CONFIG_CHANGED"), ("source", "SOURCE_CUSTODY_UNVERIFIED")):
            with self.subTest(drift=drift):
                self.values.clear()
                self.values.update(before)
                self.state = self.instance
                self.active.return_value = True
                self.config_pin = config_pin
                source.return_value = self.source
                self.assertEqual(self.dispatch()["code"], code)
                self.assertIsNotNone(self.values["UpgradePending"])
                self.assertEqual(json.loads(self.values["Run"]), self.prior)
        self.browser.assert_not_called()
        self.assertEqual(self.stop.call_count, 2)
        self.launch.assert_not_called()

    def test_pre_start_desktop_failure_reports_only_closed_codes(self):
        hold = self.runtime.RuntimeHold
        for code, expected in (
            ("WINDOWS_INTERACTIVE_REQUIRED", "WINDOWS_INTERACTIVE_REQUIRED"),
            ("CHROME_INTERACTIVE_SESSION_CONFLICT", "CHROME_INTERACTIVE_SESSION_CONFLICT"),
            ("PRIVATE native desktop detail", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"),
        ):
            for before_recheck in ([], [(self.owner, self.desktop)]):
                with self.subTest(expected=expected, recheck=bool(before_recheck)):
                    self.owner_session.side_effect = [*before_recheck, hold(code)]
                    receipt = self.dispatch()
                    self.assertEqual((receipt["status"], receipt["code"], receipt["source_sha"]),
                                     ("HOLD", expected, self.sha))
        self.spawn.assert_not_called()
        self.assertNotIn("install", self.modes)
        self.assertNotIn("start", self.modes)
        self.assertEqual(self.values, {})

    def test_noninteractive_hostops_starts_and_reuses_the_canonical_task(self):
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"], receipt["source_sha"]),
                         ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED", self.sha))
        self.assertIsNone(self.values["StartPending"])
        self.assertEqual(json.loads(self.values["Run"])["instance"], self.instance)
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        self.assertEqual(self.modes.count("install"), 1)
        self.assertEqual(self.modes.count("start"), 1)
        self.spawn.assert_not_called()

    def test_matching_idle_task_is_started_without_registration(self):
        self.state = "READY"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        self.assertNotIn("install", self.modes)

    def test_standard_deploy_preserves_source_layout_and_comment_across_start_and_reuse(self):
        # Two sorted runtime files, the first LF and the second CRLF.
        self.source_commitment = {"source_eols": "CQ"}

        def source_probe(acq, sha, *, pin_runtime, runtime_commitment=None):
            self.assertEqual((acq, sha, pin_runtime), (acquisition, self.sha, True))
            if runtime_commitment is not None:
                runtime_commitment.update(self.source_commitment)
            return self.source

        self.mock(hostops, "_persistent_clean_source", side_effect=source_probe)
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        pending = [raw for name, raw in (entry.args for entry in self.store.call_args_list)
                   if name == "StartPending" and raw is not None]
        start, settled = map(hostops._parse_supervisor_intent, pending)
        self.assertEqual(start, self.deployment_intent(start["nonce"]))
        self.assertEqual(settled, {**start, "instance": self.instance})
        raw_run = self.values["Run"]
        self.assertEqual(hostops._parse_supervisor_intent(raw_run, require_instance=True), settled)
        self.assertEqual(hostops._decode_supervisor_eols(settled["source_eols"]), b"\x09")
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        self.assertEqual(self.values["Run"], raw_run)
        self.launch.assert_called_once()

    def test_protected_rerun_reconciles_live_task_and_preserves_a_stopped_run(self):
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_STARTED_HEALTH_OBSERVED")
        values = self.values.copy()
        self.modes.clear()
        self.store.reset_mock()
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
        self.active.return_value = False
        for state in ("READY", "MISSING"):
            with self.subTest(state=state):
                self.state = state
                self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_NOT_ATTEMPTED")
        self.state = "READY"
        self.env["GITHUB_RUN_ATTEMPT"] = "1"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_NOT_ATTEMPTED")
        self.assertEqual(self.values, values)
        self.assertEqual(set(self.modes), {"inspect", "prove_upgrade"})
        self.store.assert_not_called()
        self.spawn.assert_not_called()
        self.launch.assert_called_once()

    def test_conflicting_task_is_never_repurposed(self):
        self.state = "CONFLICT"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_TASK_CONFLICT")
        self.assertEqual(self.modes, ["inspect"])
        self.assertEqual(self.values, {})

    def test_missing_or_ambiguous_child_health_keeps_unknown_and_never_retries(self):
        for publish in (False, True):
            with self.subTest(ambiguous=publish):
                self.values.clear()
                self.active.return_value = False
                self.state = "READY"
                self.launch.reset_mock()

                def launch(nonce):
                    self.state = self.instance
                    if publish:
                        self.publish_health(nonce=nonce, pid=999)
                    return self.instance

                self.launch.side_effect = launch
                self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
                pending = self.values["StartPending"]
                self.assertRegex(json.loads(pending)["nonce"], r"^[a-f0-9]{32}$")
                self.active.return_value = False
                self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_UNKNOWN")
                self.assertEqual(self.values["StartPending"], pending)
                self.launch.assert_called_once()

    def test_failed_start_before_runex_clears_the_pending_fence(self):
        self.launch.side_effect = lambda _: "NOT_ATTEMPTED"
        self.assertEqual(self.dispatch()["code"], "SUPERVISOR_START_NOT_ATTEMPTED")
        self.assertIsNone(self.values["StartPending"])
        self.launch.assert_called_once()

    def test_lost_start_reply_holds_then_reconciles_without_relaunch(self):
        self.launch.side_effect = OSError("PRIVATE task start result unknown")
        receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "SUPERVISOR_START_UNKNOWN"))
        pending = self.values["StartPending"]
        self.modes.clear()
        self.store.reset_mock()
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.assertEqual(self.dispatch(), receipt)
        self.assertEqual(self.values, {"StartPending": pending})
        nonce = json.loads(pending)["nonce"]
        self.assertEqual(self.launch.call_args.args, (nonce,))
        self.state = self.instance
        self.publish_health()
        self.assertEqual(self.dispatch(), receipt)
        self.store.assert_not_called()
        self.publish_health(nonce=nonce)
        reconciled = self.dispatch()
        self.assertEqual((reconciled["status"], reconciled["code"]),
                         ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED"))
        self.assertIsNone(self.values["StartPending"])
        self.assertEqual(json.loads(self.values["Run"]), {**self.deployment_intent(nonce), "instance": self.instance})
        self.assertEqual(set(self.modes), {"inspect", "prove_upgrade"})
        self.spawn.assert_not_called()
        self.launch.assert_called_once()

    def test_child_desktop_hold_preserves_pending_until_health(self):
        def launch(nonce):
            self.state = self.instance
            self.publish_health(nonce=nonce, health="WINDOWS_INTERACTIVE_REQUIRED")
            return self.instance

        self.launch.side_effect = launch
        self.assertEqual(self.dispatch()["code"], "WINDOWS_INTERACTIVE_REQUIRED")
        nonce = json.loads(self.values["StartPending"])["nonce"]
        self.publish_health(nonce=nonce)
        reconciled = self.dispatch()
        self.assertEqual((reconciled["status"], reconciled["code"]),
                         ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED"))
        self.assertIsNone(self.values["StartPending"])
        self.launch.assert_called_once()

    def dispatch_recovery(self):
        self.env["GITHUB_EVENT_NAME"] = "issue_comment"
        self.approval = event("write", hostops._SUPERVISOR_RECOVER_HEALTH_ONLY, {})
        return self.dispatch(mode="write")

    def setup_legacy_health_only_config(self):
        self.env.pop("AI_COMMERCE_WAKEHUB_CONFIG", None)
        local = self.owner[0]
        private = local / "AI-Commerce"
        self.config = private / "D5-Isolated-9444-Trial" / "config.json"
        profile = self.config.parent / "UserData"
        (profile / "Default").mkdir(parents=True, exist_ok=True)
        chrome_exe = local / "chrome.exe"
        chrome_exe.touch()
        value = {
            "version": 1, "executable": str(chrome_exe), "user_data_dir": str(profile),
            "profile_directory": "Default", "cdp_endpoint": "http://127.0.0.1:9444",
            "allow_launch": True, "exclusive_user_data": True,
        }
        self.config.write_text(json.dumps(value), encoding="utf-8")
        env = acquisition.load_environment(self.config, self.workspace, local_app_data=local)
        self.mock(acquisition, "_supervisor_9444_config", return_value=(env, value))
        self.mock(acquisition, "_verify_google_chrome")
        self.config_pin = self.runtime._legacy_health_config(self.workspace, self.owner)[1]
        legacy_sender = self.runtime.NativeChrome9444(
            self.workspace, env, supervised=True, legacy_health_only=True,
        )
        self.config_read.return_value = (legacy_sender, self.config_pin)
        return env, value

    def test_task_probe_startup_receipt_correlation_and_prior_bootstrap_codes(self):
        prior_intent = {
            **self.intent(self.nonce), "source_sha": "1" * 40, "source_digest": "2" * 64,
            "instance": self.instance,
        }
        self.values["StartPending"] = json.dumps(prior_intent)
        self.probe_pending_state = "TASK_PRIOR_BOOTSTRAP_READY+HIST_EXIT_2+LOG_DISABLED"

        # 1. Exact #1485 shape with prior bootstrap and no StartupReceipt -> 9-part code.
        receipt = self.dispatch_task_probe()
        self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "+".join((
            "PENDING_INTENT_PRESENT", "RUNEX_RETURNED_EXIT_UNPROVEN", "TASK_PRIOR_BOOTSTRAP_READY",
            "PEND_WITH_GUID_PRIOR_SRC", "MUTEX_INACTIVE", "HEALTH_ABSENT",
            "RUN_ABSENT", "HIST_EXIT_2", "LOG_DISABLED",
        ))))

        # 2. Uncorrelated pre-nonce StartupReceipt stays UNCORRELATED (never assigned as correlated proof).
        self.values["StartupReceipt"] = json.dumps({
            "schema": "WakeHubSupervisorStartupReceipt.v1",
            "stage": "ARGV_NONCE", "reason": "NONCE_UNSUBSTITUTED", "correlated": False,
            "source_sha": None, "source_digest": None, "config_digest": None,
            "desktop": None, "session": None, "nonce": None, "pid": 321, "observed_ns": 100,
        })
        receipt = self.dispatch_task_probe()
        self.assertTrue(receipt["code"].endswith("+STARTUP_UNCORRELATED_ARGV_NONCE_NONCE_UNSUBSTITUTED"))
        self.assertEqual(receipt["code"].split("+")[1], "RUNEX_RETURNED_EXIT_UNPROVEN")

        # 3. Correlated matching StartupReceipt reports exact stage/reason without leaking pins.
        self.values["StartupReceipt"] = json.dumps({
            "schema": "WakeHubSupervisorStartupReceipt.v1",
            "stage": "OWNER_CONFIG", "reason": "WINDOWS_INTERACTIVE_REQUIRED", "correlated": True,
            "source_sha": prior_intent["source_sha"], "source_digest": prior_intent["source_digest"],
            "config_digest": prior_intent["config_digest"], "desktop": prior_intent["desktop"],
            "session": prior_intent["session"], "nonce": prior_intent["nonce"],
            "pid": 321, "observed_ns": 100,
        })
        receipt = self.dispatch_task_probe()
        self.assertTrue(receipt["code"].endswith("+STARTUP_MATCH_OWNER_CONFIG_WINDOWS_INTERACTIVE_REQUIRED"))
        self.assertNotIn(self.nonce, json.dumps(receipt))

        # 4. Foreign, malformed, and unreadable StartupReceipt fail closed.
        self.values["StartupReceipt"] = json.dumps({
            "schema": "WakeHubSupervisorStartupReceipt.v1",
            "stage": "CLI_ENTRY", "reason": "IMPORT_FAILED", "correlated": True,
            "source_sha": prior_intent["source_sha"], "source_digest": prior_intent["source_digest"],
            "config_digest": prior_intent["config_digest"], "desktop": prior_intent["desktop"],
            "session": prior_intent["session"], "nonce": "f" * 32,
            "pid": 321, "observed_ns": 100,
        })
        self.assertTrue(self.dispatch_task_probe()["code"].endswith("+STARTUP_FOREIGN"))

        self.values["StartupReceipt"] = "{bad-json"
        self.assertTrue(self.dispatch_task_probe()["code"].endswith("+STARTUP_MALFORMED"))

        # Uncorrelated flag with non-null pins is rejected as malformed.
        self.values["StartupReceipt"] = json.dumps({
            "schema": "WakeHubSupervisorStartupReceipt.v1",
            "stage": "ARGV_NONCE", "reason": "NONCE_UNSUBSTITUTED", "correlated": False,
            "source_sha": prior_intent["source_sha"], "source_digest": None, "config_digest": None,
            "desktop": None, "session": None, "nonce": None, "pid": 321, "observed_ns": 100,
        })
        self.assertTrue(self.dispatch_task_probe()["code"].endswith("+STARTUP_MALFORMED"))

        def unreadable_startup(name):
            if name == "StartupReceipt":
                raise OSError("PRIVATE reg failure")
            return self.values.get(name)

        with patch.object(self.runtime, "_supervisor_deployment_value", side_effect=unreadable_startup):
            self.assertTrue(self.dispatch_task_probe()["code"].endswith("+STARTUP_UNREADABLE"))

        # 5. Prior bootstrap busy task classifies as ACTIVE_UNRESOLVED.
        self.values.pop("StartupReceipt", None)
        self.probe_pending_state = "TASK_PRIOR_BOOTSTRAP_BUSY+HIST_RUNNING+LOG_DISABLED"
        receipt = self.dispatch_task_probe()
        self.assertEqual(receipt["code"].split("+")[1], "ACTIVE_UNRESOLVED")
        self.assertEqual(receipt["code"].split("+")[2], "TASK_PRIOR_BOOTSTRAP_BUSY")
        self.assert_task_probe_has_no_effects(pending_inspected=True)

    def test_recovery_write_authorization_and_no_automatic_replay(self):
        op = hostops._SUPERVISOR_RECOVER_HEALTH_ONLY
        with self.assertRaisesRegex(hostops.Denied, "READ_OPERATION_DENIED"):
            hostops.parse_event(event("read", op, {}), "read")
        with self.assertRaisesRegex(hostops.Denied, "INVALID_PARAMETERS"):
            hostops.parse_event(event("write", op, {"force": True}), "write")
        with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
            hostops.perform(hostops.parse_event(event("write", op, {}), "write"))

        self.approval = event("write", op, {})
        self.approval["comment"]["body"] = "APPROVE WRITE #99"
        self.assertEqual(self.dispatch()["code"], "EXACT_WRITE_APPROVAL_REQUIRED")

        for key, value in (("AI_COMMERCE_GIT_GUARD_TEST", "1"), ("GITHUB_RUN_ATTEMPT", "2"),
                           ("GITHUB_ACTOR", "other")):
            with self.subTest(key=key), patch.dict(self.env, {key: value}):
                receipt = self.dispatch_recovery()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "PROTECTED_HOSTOPS_ONLY"))
        self.store.assert_not_called()
        self.launch.assert_not_called()
        self.assertEqual(self.modes, [])

    def test_recovery_write_exact_1485_case_archives_migrates_and_starts_fresh_health_only(self):
        # Exact #1488/#1489 regression: current main f2a0e98f..., prior #1479 pending
        # from exact reviewed immutable commit a74e90f3... with recorded GUID and
        # PRIOR_READY task, absent old Git history, and un-rehashed mixed-EOL digest.
        self.sha = "f2a0e98f73e1b1c7219085a23fcba88f1ad35e86"
        self.env["GITHUB_SHA"] = self.sha
        self.setup_legacy_health_only_config()
        prior_sha = "a74e90f3799938e9c564d6c0fcc5e3bd3583a7b7"
        prior_digest = "2" * 64
        prior_nonce = "e" * 32
        prior_guid = "8c7770e8-3c62-4163-9c9f-d75621d3ca52"
        fresh_guid = "baada257-28df-48ab-8af9-c61e1d86d41a"
        prior_intent = {
            **self.intent(prior_nonce), "source_sha": prior_sha, "source_digest": prior_digest,
            "instance": prior_guid,
        }
        raw_prior = json.dumps(prior_intent)
        self.values["StartPending"] = raw_prior
        self.state = "PRIOR_READY"
        # Do NOT mock _verify_prior_supervisor_source; prove Git object graph is not required.
        self.mock(
            hostops, "_git_bytes",
            side_effect=AssertionError("must not require old Git history for reviewed prior SHA"),
        )

        archive_key = f"RetiredPending_{prior_nonce}"
        observed_order = []
        orig_store = self.values.__setitem__

        def tracking_store(name, value):
            observed_order.append(("store", name))
            if value is None:
                self.values.pop(name, None)
            else:
                orig_store(name, value)

        self.store.side_effect = tracking_store

        def start_fresh(nonce):
            observed_order.append(("start", nonce))
            # Prior archive MUST already exist before RunEx and new nonce MUST be distinct.
            self.assertIn(archive_key, self.values)
            self.assertNotEqual(nonce, prior_nonce)
            self.state = fresh_guid
            self.publish_health(nonce=nonce, mode=self.runtime._CHROME_HEALTH_ONLY, health="CHROME_OWNED")
            return fresh_guid

        self.launch.side_effect = start_fresh
        receipt = self.dispatch_recovery()
        self.assertEqual(receipt, {
            "status": "OBSERVED", "code": "SUPERVISOR_CHROME_HEALTH_ONLY_OBSERVED",
            "operation": hostops._SUPERVISOR_RECOVER_HEALTH_ONLY, "issue_number": 17,
            "source_sha": self.sha, "approval_channel": "OWNER_GITHUB_COMMENT",
            "remote_shell_enabled": False, "arbitrary_shell_enabled": False,
            "exact_chat_verified": False, "wake_sent": False,
        })
        # Repeated inspect_recovery -> migrate -> start -> inspect confirmation.
        self.assertEqual(self.modes[:4], ["inspect_recovery", "inspect_recovery", "migrate", "start"])
        self.launch.assert_called_once()
        # Original pending bytes, HISTORICAL_UNKNOWN classification, verbatim old digest,
        # and honest reviewed-compatibility provenance preserved durably.
        archive = json.loads(self.values[archive_key])
        self.assertEqual(archive["schema"], "WakeHubSupervisorRetiredPending.v1")
        self.assertEqual(archive["classification"], "HISTORICAL_UNKNOWN")
        self.assertEqual(archive["pending_raw"], raw_prior)
        self.assertEqual(archive["prior_nonce"], prior_nonce)
        self.assertEqual(archive["prior_instance"], prior_guid)
        self.assertEqual(archive["prior_source_sha"], prior_sha)
        self.assertEqual(archive["prior_source_digest"], prior_digest)
        self.assertEqual(archive["prior_source_provenance"], "REVIEWED_PRIOR_SHA_COMPATIBILITY")
        self.assertIs(archive["prior_source_digest_rehashed"], False)
        self.assertEqual(archive["prior_mode"], "LEGACY_CHROME_HEALTH_ONLY")
        # New Run has fresh identity and StartPending was promoted.
        self.assertIsNone(self.values.get("StartPending"))
        run_record = json.loads(self.values["Run"])
        self.assertNotEqual(run_record["nonce"], prior_nonce)
        self.assertEqual(run_record["instance"], fresh_guid)
        self.assertEqual(run_record["source_sha"], self.sha)
        self.assertEqual(run_record["source_digest"], self.source)
        # Archive write preceded StartPending replacement.
        store_names = [item[1] for item in observed_order if item[0] == "store"]
        self.assertLess(store_names.index(archive_key), store_names.index("StartPending"))

        # Same-SHA exact recovery on READY task records CURRENT_SOURCE_EXACT without migrate.
        self.values.clear()
        self.modes.clear()
        self.launch.reset_mock()
        self.active.return_value = False
        same_nonce = "d" * 32
        same_prior = {**self.intent(same_nonce), "instance": prior_guid}
        self.values["StartPending"] = json.dumps(same_prior)
        self.state = "READY"
        archive_key = f"RetiredPending_{same_nonce}"
        receipt = self.dispatch_recovery()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "SUPERVISOR_CHROME_HEALTH_ONLY_OBSERVED"))
        self.assertEqual(self.modes[:3], ["inspect_recovery", "inspect_recovery", "start"])
        same_archive = json.loads(self.values[archive_key])
        self.assertEqual(same_archive["prior_source_provenance"], "CURRENT_SOURCE_EXACT")
        self.assertIs(same_archive["prior_source_digest_rehashed"], True)

    def test_recovery_write_fail_closed_matrix(self):
        self.setup_legacy_health_only_config()
        prior_sha, prior_digest, prior_nonce = "a74e90f3799938e9c564d6c0fcc5e3bd3583a7b7", "2" * 64, "e" * 32
        prior_guid = "8c7770e8-3c62-4163-9c9f-d75621d3ca52"
        valid_prior = {
            **self.intent(prior_nonce), "source_sha": prior_sha, "source_digest": prior_digest,
            "instance": prior_guid,
        }
        raw_prior = json.dumps(valid_prior)
        # Exercise real _verify_prior_supervisor_source under absent Git history (no proof mock).
        self.mock(hostops, "_git_bytes", side_effect=hostops.Denied("GIT_READ_FAILED"))

        def reset_clean():
            self.values.clear()
            self.values["StartPending"] = raw_prior
            self.state = "READY"
            self.recovery_states = None
            self.migrate_result = "MIGRATED"
            self.active.side_effect = None
            self.active.return_value = False
            self.modes.clear()
            self.launch.reset_mock()
            self.store.reset_mock()
            self.store.side_effect = lambda k, v: self.values.pop(k, None) if v is None else self.values.__setitem__(k, v)

        # 1. Absent, no-GUID, malformed, foreign-owner pending -> zero mutations.
        for label, pending_val, want in (
            ("absent", None, "RECOVERY_PENDING_ABSENT"),
            ("no_guid", json.dumps({k: v for k, v in valid_prior.items() if k != "instance"}), "RECOVERY_PENDING_GUID_REQUIRED"),
            ("malformed", "{bad", "RECOVERY_PENDING_MALFORMED"),
            ("foreign_owner", json.dumps({**valid_prior, "sid": "S-1-5-21-9-9-9-9999"}), "RECOVERY_PENDING_OWNER_MISMATCH"),
        ):
            with self.subTest(pending=label):
                reset_clean()
                if pending_val is None:
                    self.values.pop("StartPending")
                else:
                    self.values["StartPending"] = pending_val
                self.assertEqual(self.dispatch_recovery()["code"], want)
                self.store.assert_not_called()
                self.launch.assert_not_called()

        # 2. Wrong/arbitrary prior SHA, config path/digest mismatch, non-health-only config -> zero mutations.
        for bad_sha in ("1" * 40, "a74e90f3799938e9c564d6c0fcc5e3bd3583a7b8"):
            with self.subTest(bad_prior_sha=bad_sha):
                reset_clean()
                bad_raw = json.dumps({**valid_prior, "source_sha": bad_sha})
                self.values["StartPending"] = bad_raw
                self.assertEqual(self.dispatch_recovery()["code"], "RECOVERY_PRIOR_SOURCE_UNPROVEN")
                self.assertEqual(self.values, {"StartPending": bad_raw})
                self.store.assert_not_called()
                self.launch.assert_not_called()

        for label, override in (
            ("wrong_config_digest", {"config_digest": "9" * 64}),
            ("wrong_config_path", {"config": str(self.config.with_name("other.json"))}),
        ):
            with self.subTest(config=label):
                reset_clean()
                bad_raw = json.dumps({**valid_prior, **override})
                self.values["StartPending"] = bad_raw
                self.assertEqual(self.dispatch_recovery()["code"], "RECOVERY_PRIOR_HEALTH_ONLY_UNPROVEN")
                self.assertEqual(self.values, {"StartPending": bad_raw})
                self.store.assert_not_called()
                self.launch.assert_not_called()

        reset_clean()
        saved_config_rv = self.config_read.return_value
        try:
            self.config_read.return_value = (SimpleNamespace(legacy_health_only=False), self.config_pin)
            self.assertEqual(self.dispatch_recovery()["code"], "RECOVERY_HEALTH_ONLY_REQUIRED")
            self.assertEqual(self.values, {"StartPending": raw_prior})
            self.store.assert_not_called()
            self.launch.assert_not_called()
        finally:
            self.config_read.return_value = saved_config_rv

        # 3. Active/unknown mutex, busy/queued/conflicting/drifted task -> zero mutations.
        for label, setup_fn, want in (
            ("mutex_active", lambda: setattr(self.active, "return_value", True), "SUPERVISOR_ACTIVE_UNVERIFIED"),
            ("mutex_unknown", lambda: setattr(self.active, "side_effect", OSError("PRIVATE")), "RECOVERY_EVIDENCE_UNAVAILABLE"),
            ("task_busy", lambda: setattr(self, "state", "BUSY"), "SUPERVISOR_ACTIVE_UNVERIFIED"),
            ("task_conflict", lambda: setattr(self, "state", "CONFLICT"), "SUPERVISOR_TASK_CONFLICT"),
            ("task_missing", lambda: setattr(self, "state", "MISSING"), "SUPERVISOR_TASK_CONFLICT"),
            ("task_drifted_second_check", lambda: setattr(self, "recovery_states", ["PRIOR_READY", "BUSY"]), "SUPERVISOR_ACTIVE_UNVERIFIED"),
            ("task_changed_second_check", lambda: setattr(self, "recovery_states", ["PRIOR_READY", "CONFLICT"]), "RECOVERY_STATE_CHANGED"),
        ):
            with self.subTest(quiescence=label):
                reset_clean()
                setup_fn()
                self.assertEqual(self.dispatch_recovery()["code"], want)
                self.assertEqual(self.values, {"StartPending": raw_prior})
                self.store.assert_not_called()
                self.launch.assert_not_called()

        # 4. Stale / foreign / contradictory Run, Health, StartupReceipt records -> zero mutations.
        for label, key, bad_val, want in (
            ("run_prior", "Run", json.dumps({**self.intent("1" * 32), "instance": "baada257-28df-48ab-8af9-c61e1d86d41a"}), "RECOVERY_CONFLICTING_RUN"),
            ("run_match", "Run", raw_prior, "RECOVERY_CONFLICTING_RUN"),
            ("run_malformed", "Run", "{bad", "RECOVERY_CONFLICTING_RUN"),
            ("health_foreign", "Health", json.dumps({"source_sha": self.sha, "source_digest": self.source, "config_digest": self.config_pin, "desktop": self.desktop, "nonce": "f" * 32, "session": 7, "pid": 123, "created": 456, "observed_ns": 99_000_000_000, "health": "CHROME_OWNED"}), "RECOVERY_CONFLICTING_HEALTH"),
            ("health_malformed", "Health", "{bad", "RECOVERY_CONFLICTING_HEALTH"),
            ("startup_published", "StartupReceipt", json.dumps({"schema": "WakeHubSupervisorStartupReceipt.v1", "stage": "FIRST_HEALTH", "reason": "HEALTH_PUBLISHED", "correlated": True, "source_sha": prior_sha, "source_digest": prior_digest, "config_digest": self.config_pin, "desktop": self.desktop, "session": 7, "nonce": prior_nonce, "pid": 123, "observed_ns": 100}), "RECOVERY_CONFLICTING_HEALTH"),
        ):
            with self.subTest(record=label):
                reset_clean()
                self.values[key] = bad_val
                self.assertEqual(self.dispatch_recovery()["code"], want)
                self.assertEqual(self.values["StartPending"], raw_prior)
                self.store.assert_not_called()
                self.launch.assert_not_called()

        # 5. Pending changed mid-recovery -> RECOVERY_STATE_CHANGED, no mutation.
        reset_clean()
        reads = {"StartPending": iter([raw_prior, json.dumps({**valid_prior, "nonce": "9" * 32})])}
        with patch.object(self.runtime, "_supervisor_deployment_value",
                          side_effect=lambda k: next(reads[k]) if k in reads else self.values.get(k)):
            self.assertEqual(self.dispatch_recovery()["code"], "RECOVERY_STATE_CHANGED")
            self.store.assert_not_called()
            self.launch.assert_not_called()

        # 6. Archive write failure / crash / conflict (including dishonest provenance) leaves StartPending untouched.
        reset_clean()
        self.store.side_effect = OSError("PRIVATE disk full")
        self.assertEqual(self.dispatch_recovery()["code"], "RECOVERY_ARCHIVE_FAILED")
        self.assertEqual(self.values["StartPending"], raw_prior)
        self.launch.assert_not_called()

        for bad_archive in (
            {"schema": "WakeHubSupervisorRetiredPending.v1", "classification": "FAILED", "pending_raw": "corrupted"},
            {
                "schema": "WakeHubSupervisorRetiredPending.v1", "classification": "HISTORICAL_UNKNOWN",
                "prior_nonce": prior_nonce, "prior_instance": prior_guid,
                "prior_source_sha": prior_sha, "prior_source_digest": prior_digest,
                "prior_source_provenance": "REVIEWED_PRIOR_SHA_COMPATIBILITY",
                "prior_source_digest_rehashed": True,
                "pending_sha256": hashlib.sha256(raw_prior.encode("utf-8")).hexdigest(),
                "pending_raw": raw_prior,
            },
        ):
            reset_clean()
            self.values[f"RetiredPending_{prior_nonce}"] = json.dumps(bad_archive)
            self.assertEqual(self.dispatch_recovery()["code"], "RECOVERY_ARCHIVE_CONFLICT")
            self.assertEqual(self.values["StartPending"], raw_prior)
            self.store.assert_not_called()
            self.launch.assert_not_called()

        # 7. Migration conflict preserves archive AND original StartPending without calling RunEx.
        reset_clean()
        self.state = "PRIOR_READY"
        self.migrate_result = "CONFLICT"
        self.assertEqual(self.dispatch_recovery()["code"], "SUPERVISOR_TASK_CONFLICT")
        self.assertEqual(self.values["StartPending"], raw_prior)
        self.assertIn(f"RetiredPending_{prior_nonce}", self.values)
        self.launch.assert_not_called()

        # 8. New attempt correlated startup failure returns SUPERVISOR_START_UNKNOWN with zero replay.
        reset_clean()
        fresh_guid = "baada257-28df-48ab-8af9-c61e1d86d41a"

        def start_and_fail(nonce):
            self.state = "READY"
            self.values["StartupReceipt"] = json.dumps({
                "schema": "WakeHubSupervisorStartupReceipt.v1",
                "stage": "OWNER_CONFIG", "reason": "WINDOWS_INTERACTIVE_REQUIRED", "correlated": True,
                "source_sha": self.sha, "source_digest": self.source, "config_digest": self.config_pin,
                "desktop": self.desktop, "session": 7, "nonce": nonce, "pid": 555, "observed_ns": 200,
            })
            return fresh_guid

        self.launch.side_effect = start_and_fail
        self.assertEqual(self.dispatch_recovery()["code"], "SUPERVISOR_START_UNKNOWN")
        self.launch.assert_called_once()
        archive = json.loads(self.values[f"RetiredPending_{prior_nonce}"])
        self.assertEqual(archive["prior_source_provenance"], "REVIEWED_PRIOR_SHA_COMPATIBILITY")
        self.assertIs(archive["prior_source_digest_rehashed"], False)
        new_pending = json.loads(self.values["StartPending"])
        self.assertEqual(new_pending["instance"], fresh_guid)
        self.assertNotEqual(new_pending["nonce"], prior_nonce)

    def test_recovery_powershell_inspect_and_in_place_migrate_matrix(self):
        """Exercise real PowerShell inspect_recovery, migrate, and probe prior-bootstrap branches offline."""
        import os
        import shutil

        if os.name != "nt":
            self.skipTest("Windows PowerShell required for recovery task migration matrix")
        shell = shutil.which("pwsh") or shutil.which("pwsh.exe") or shutil.which("powershell.exe")
        if not shell:
            self.skipTest("PowerShell CLI unavailable")

        for forbidden in ("DeleteTask", ".Stop("):
            self.assertNotIn(forbidden, hostops._SUPERVISOR_TASK_SCRIPT)
            self.assertNotIn(forbidden, hostops._SUPERVISOR_TASK_PROBE_SCRIPT)

        self.stack.close()
        harness = hostops._SUPERVISOR_TASK_REGISTRATION_FUNCTIONS + r"""
$sid = 'S-1-5-21-101-202-303-1001'
$name = 'AI-Commerce-WakeHub-Supervisor'
$sddl = 'O:' + $sid + 'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;' + $sid + ')'
$expected = [pscustomobject]@{
    Principal = [pscustomobject]@{ Id = 'WakeHubSupervisorOwner' }
    Actions = [pscustomobject]@{ Context = 'WakeHubSupervisorOwner' }
}
$newArgs = '-I -B -S -c "import base64;exec(base64.b64decode(''TkVX''))" C:\TOOL\ai-commerce C:\venv\Lib\site-packages $(Arg0)'
$priorArgs = '-I -B -S -c "import base64;exec(base64.b64decode(''T0xE''))" C:\TOOL\ai-commerce C:\venv\Lib\site-packages $(Arg0)'
$unknownArgs = '-I -B -S -c "import base64;exec(base64.b64decode(''QkFE''))" C:\TOOL\ai-commerce C:\venv\Lib\site-packages $(Arg0)'
$expectedAction = [pscustomobject]@{
    Path = 'C:\Python311\pythonw.exe'
    Arguments = $newArgs
    WorkingDirectory = 'C:\TOOL\ai-commerce'
}
$priorAction = [pscustomobject]@{
    Path = 'C:\Python311\pythonw.exe'
    Arguments = $priorArgs
    WorkingDirectory = 'C:\TOOL\ai-commerce'
}

function New-Task([string]$argsText, [int]$state, [int]$instCount) {
    $actItem = [pscustomobject]@{ Type = 0; Path = $expectedAction.Path; Arguments = $argsText; WorkingDirectory = $expectedAction.WorkingDirectory }
    $actions = [pscustomobject]@{ Context = 'WakeHubSupervisorOwner'; Count = 1 }
    $actions | Add-Member -MemberType ScriptMethod -Name Item -Value { param($i) if ($i -eq 1) { return $actItem } return $null }.GetNewClosure()
    $def = [pscustomobject]@{
        Principal = [pscustomobject]@{ UserId = $sid; GroupId = ''; Id = 'WakeHubSupervisorOwner'; LogonType = 3; RunLevel = 0 }
        Triggers = [pscustomobject]@{ Count = 0 }
        Actions = $actions
        Settings = [pscustomobject]@{
            AllowDemandStart = $true; MultipleInstances = 2; DisallowStartIfOnBatteries = $false; StopIfGoingOnBatteries = $false;
            ExecutionTimeLimit = 'PT0S'; AllowHardTerminate = $true; RestartCount = 0; RestartInterval = '';
            RunOnlyIfIdle = $false; RunOnlyIfNetworkAvailable = $false; StartWhenAvailable = $false; WakeToRun = $false;
            DeleteExpiredTaskAfter = ''; Hidden = $false; Compatibility = 2
        }
    }
    $task = [pscustomobject]@{ Enabled = $true; Path = ('\' + $name); State = $state; Definition = $def }
    $task | Add-Member -MemberType ScriptMethod -Name GetSecurityDescriptor -Value { param($i) return $sddl }.GetNewClosure()
    $task | Add-Member -MemberType ScriptMethod -Name GetInstances -Value { param($f) return [pscustomobject]@{ Count = $instCount } }.GetNewClosure()
    return $task
}

function Run-Migrate($task, [string]$mode) {
    $regCalls = [System.Collections.Generic.List[int]]::new()
    $state = [pscustomobject]@{ current = $task }
    $status = Get-SupervisorRegistrationStatus $state.current $expected $expectedAction $name
    $isPrior = ($status -ceq 'TASK_ACTION_ARGS_MISMATCH' -and (Get-SupervisorRegistrationStatus $state.current $expected $priorAction $name) -ceq 'OK')
    if ($mode -ceq 'inspect_recovery') {
        if ($status -cne 'OK' -and !$isPrior) { return @{ out = 'CONFLICT'; calls = @($regCalls) } }
        $inst = $state.current.GetInstances(0)
        if ($state.current.State -eq 3 -and $inst.Count -eq 0) {
            return @{ out = $(if ($isPrior) { 'PRIOR_READY' } else { 'READY' }); calls = @($regCalls) }
        }
        return @{ out = 'BUSY'; calls = @($regCalls) }
    }
    if (!$isPrior) { return @{ out = 'CONFLICT'; calls = @($regCalls) } }
    $inst = $state.current.GetInstances(0)
    if ($state.current.State -ne 3 -or $inst.Count -ne 0) { return @{ out = 'BUSY'; calls = @($regCalls) } }
    $regCalls.Add(52)
    $state.current = New-Task $newArgs 3 0
    if ((Get-SupervisorRegistrationStatus $state.current $expected $expectedAction $name) -cne 'OK') {
        return @{ out = 'CONFLICT'; calls = @($regCalls) }
    }
    return @{ out = 'MIGRATED'; calls = @($regCalls) }
}

$results = [ordered]@{
    inspect_prior_ready = Run-Migrate (New-Task $priorArgs 3 0) 'inspect_recovery'
    inspect_new_ready = Run-Migrate (New-Task $newArgs 3 0) 'inspect_recovery'
    inspect_unknown = Run-Migrate (New-Task $unknownArgs 3 0) 'inspect_recovery'
    inspect_busy = Run-Migrate (New-Task $priorArgs 4 1) 'inspect_recovery'
    migrate_prior_idle = Run-Migrate (New-Task $priorArgs 3 0) 'migrate'
    migrate_unknown_blocked = Run-Migrate (New-Task $unknownArgs 3 0) 'migrate'
    migrate_busy_blocked = Run-Migrate (New-Task $priorArgs 4 1) 'migrate'
}
$results | ConvertTo-Json -Compress -Depth 4
"""
        completed = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", harness],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr[-3000:])
        data = json.loads(completed.stdout)
        self.assertEqual(data["inspect_prior_ready"], {"out": "PRIOR_READY", "calls": []})
        self.assertEqual(data["inspect_new_ready"], {"out": "READY", "calls": []})
        self.assertEqual(data["inspect_unknown"], {"out": "CONFLICT", "calls": []})
        self.assertEqual(data["inspect_busy"], {"out": "BUSY", "calls": []})
        self.assertEqual(data["migrate_prior_idle"], {"out": "MIGRATED", "calls": [52]})
        self.assertEqual(data["migrate_unknown_blocked"], {"out": "CONFLICT", "calls": []})
        self.assertEqual(data["migrate_busy_blocked"], {"out": "BUSY", "calls": []})

    def test_verify_prior_supervisor_source_against_real_git_checkout(self):
        def transport(argv, **kwargs):
            if argv[0] != "git":
                return self.task_transport(argv, **kwargs)
            if "env" in kwargs:
                kwargs["env"] = {**os.environ, **kwargs["env"]}
            with patch.object(subprocess, "Popen", self.git_popen):
                return self.git_run(argv, **kwargs)

        subprocess.run.side_effect = transport

        def run_git(repo_dir, *args):
            return subprocess.check_output(
                ["git", "-C", str(repo_dir), "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
                text=True, stderr=subprocess.PIPE,
            ).strip()

        def manifest_digest(file_map):
            manifest = [[name, hashlib.sha256(raw).hexdigest()] for name, raw in sorted(file_map.items())]
            return hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode("ascii")).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            subprocess.check_output(["git", "init", "-b", "main", str(repo)], text=True, stderr=subprocess.PIPE)
            run_git(repo, "config", "user.name", "HostOps test")
            run_git(repo, "config", "user.email", "hostops-test@example.invalid")

            runner_path = repo / "src" / "ai_commerce" / "wakehub_runtime" / "runner.py"
            helper_path = repo / "src" / "ai_commerce" / "helper.py"
            runner_path.parent.mkdir(parents=True)

            # Commit 1: distinct ancestor lacking legacy health-only guards -> rejected.
            bad_runner = b"# missing legacy health-only guards\n"
            runner_path.write_bytes(bad_runner)
            run_git(repo, "add", "src")
            run_git(repo, "commit", "-m", "bad prior")
            bad_prior_sha = run_git(repo, "rev-parse", "HEAD")
            bad_prior_digest = manifest_digest({"ai_commerce/wakehub_runtime/runner.py": bad_runner})

            # Commit 2: distinct ancestor enforcing legacy health-only guards.
            good_runner = (
                b"\ndef _observe_only_config():\n    return NativeChrome9444(legacy_health_only=True)\n\n\n"
                b"def _observe_only_supervisor():\n    _deployment_health(deployment, health_only=True)\n"
                b"    def observe():\n        state, provenance, pending = sender.lifecycle_snapshot()\n"
                b"    result = _registered_result(observe)\n    return result\n\n\n"
                b"def run_supervisor():\n    observe_only = not isinstance(chrome, _SupervisorChrome)\n"
                b"    if observe_only:\n        return _observe_only_supervisor()\n"
            )
            helper_v1 = b"VALUE = 1\n"
            runner_path.write_bytes(good_runner)
            helper_path.write_bytes(helper_v1)
            run_git(repo, "add", "src")
            run_git(repo, "commit", "-m", "good prior")
            good_prior_sha = run_git(repo, "rev-parse", "HEAD")
            good_lf_digest = manifest_digest({
                "ai_commerce/wakehub_runtime/runner.py": good_runner,
                "ai_commerce/helper.py": helper_v1,
            })
            good_crlf_digest = manifest_digest({
                "ai_commerce/wakehub_runtime/runner.py": good_runner.replace(b"\n", b"\r\n"),
                "ai_commerce/helper.py": helper_v1.replace(b"\n", b"\r\n"),
            })
            good_mixed_digest = manifest_digest({
                "ai_commerce/wakehub_runtime/runner.py": good_runner.replace(b"\n", b"\r\n"),
                "ai_commerce/helper.py": helper_v1,
            })

            # Commit 3: current HEAD distinct from good_prior_sha.
            helper_v2 = b"VALUE = 2\n"
            helper_path.write_bytes(helper_v2)
            run_git(repo, "add", "src")
            run_git(repo, "commit", "-m", "current")
            current_sha = run_git(repo, "rev-parse", "HEAD")
            current_digest = manifest_digest({
                "ai_commerce/wakehub_runtime/runner.py": good_runner,
                "ai_commerce/helper.py": helper_v2,
            })

            # Non-ancestor orphan commit with valid runner.py -> rejected.
            run_git(repo, "checkout", "--orphan", "unrelated")
            run_git(repo, "rm", "-rf", "src")
            runner_path.parent.mkdir(parents=True, exist_ok=True)
            runner_path.write_bytes(good_runner)
            helper_path.write_bytes(helper_v1)
            run_git(repo, "add", "src")
            run_git(repo, "commit", "-m", "unrelated")
            unrelated_sha = run_git(repo, "rev-parse", "HEAD")
            run_git(repo, "checkout", "main")

            # 1. Same-SHA shortcut requires exact runtime digest equality.
            self.assertEqual(
                hostops._verify_prior_supervisor_source(repo, current_sha, current_digest, current_sha, current_digest),
                "CURRENT_SOURCE_EXACT",
            )
            self.assertIsNone(
                hostops._verify_prior_supervisor_source(repo, current_sha, "0" * 64, current_sha, current_digest),
            )

            # 2. Real distinct-commit non-shortcut Git proof (LF and CRLF accepted; mixed/wrong/non-ancestor/unguarded rejected).
            self.assertEqual(
                hostops._verify_prior_supervisor_source(repo, good_prior_sha, good_lf_digest, current_sha, current_digest),
                "GIT_HISTORY_REHASHED",
            )
            self.assertEqual(
                hostops._verify_prior_supervisor_source(repo, good_prior_sha, good_lf_digest, current_sha, current_digest,
                                                        require_rehashed=True, report_failure=True),
                "GIT_HISTORY_REHASHED",
            )
            self.assertEqual(
                hostops._verify_prior_supervisor_source(repo, good_prior_sha, good_crlf_digest, current_sha, current_digest),
                "GIT_HISTORY_REHASHED",
            )
            self.assertIsNone(
                hostops._verify_prior_supervisor_source(repo, good_prior_sha, good_mixed_digest, current_sha, current_digest),
            )
            self.assertIsNone(
                hostops._verify_prior_supervisor_source(repo, good_prior_sha, "0" * 64, current_sha, current_digest),
            )
            self.assertIsNone(
                hostops._verify_prior_supervisor_source(repo, bad_prior_sha, bad_prior_digest, current_sha, current_digest),
            )
            self.assertIsNone(
                hostops._verify_prior_supervisor_source(repo, unrelated_sha, good_lf_digest, current_sha, current_digest),
            )
            self.assertIsNone(
                hostops._verify_prior_supervisor_source(repo, unrelated_sha, good_lf_digest, current_sha, current_digest,
                                                        require_rehashed=True),
            )
            self.assertIsNone(hostops._verify_prior_supervisor_source(
                repo, good_prior_sha, good_lf_digest, current_sha, current_digest, require_tick=True,
            ))
            for prior, digest, tick, stage in (
                (good_prior_sha, good_mixed_digest, False, "ACTIVE_SOURCE_DIGEST_MISMATCH"),
                (bad_prior_sha, bad_prior_digest, False, "ACTIVE_SOURCE_LEGACY_GUARD_MISSING"),
                (unrelated_sha, good_lf_digest, False, "ACTIVE_SOURCE_ANCESTRY_FAILED"),
                ("0" * 40, good_lf_digest, False, "ACTIVE_SOURCE_PRIOR_OBJECT_FAILED"),
                (good_prior_sha, good_lf_digest, True, "ACTIVE_SOURCE_TICK_FENCE_MISSING"),
            ):
                with self.subTest(stage=stage):
                    self.assertEqual(hostops._verify_prior_supervisor_source(
                        repo, prior, digest, current_sha, current_digest,
                        require_rehashed=True, require_tick=tick, report_failure=True,
                    ), stage)
            self.assertIsNone(
                hostops._verify_prior_supervisor_source(
                    repo, "a74e90f3799938e9c564d6c0fcc5e3bd3583a7b8", good_mixed_digest, current_sha, current_digest,
                ),
            )

            # 3. Exact reviewed prior SHA compatibility witness under absent Git history and mixed LF/CRLF.
            known_sha = "a74e90f3799938e9c564d6c0fcc5e3bd3583a7b7"
            self.assertEqual(
                hostops._verify_prior_supervisor_source(repo, known_sha, good_mixed_digest, current_sha, current_digest),
                "REVIEWED_PRIOR_SHA_COMPATIBILITY",
            )
            no_git = tmp_path / "absent-history"
            no_git.mkdir()
            self.assertEqual(
                hostops._verify_prior_supervisor_source(no_git, known_sha, good_mixed_digest, current_sha, current_digest),
                "REVIEWED_PRIOR_SHA_COMPATIBILITY",
            )
            # Same-SHA exact digest guard is NEVER weakened even when current_sha equals known_sha.
            self.assertEqual(
                hostops._verify_prior_supervisor_source(no_git, known_sha, current_digest, known_sha, current_digest),
                "CURRENT_SOURCE_EXACT",
            )
            self.assertIsNone(
                hostops._verify_prior_supervisor_source(no_git, known_sha, "0" * 64, known_sha, current_digest),
            )
            self.assertIsNone(
                hostops._verify_prior_supervisor_source(no_git, known_sha.upper(), good_mixed_digest, current_sha, current_digest),
            )
            self.assertIsNone(
                hostops._verify_prior_supervisor_source(no_git, known_sha, "not-a-digest", current_sha, current_digest),
            )

            for ancestor, digest, options, outcome in (
                (good_prior_sha, good_mixed_digest, {}, hostops._SUPERVISOR_LEGACY_RETIREMENT),
                (good_prior_sha, good_mixed_digest, {"require_tick": True}, None),
                (bad_prior_sha, good_mixed_digest, {}, None),
                (unrelated_sha, good_mixed_digest, {}, None),
                (known_sha, good_mixed_digest, {}, None),
                (good_prior_sha, good_mixed_digest, {"source_eols": "CQ"}, "GIT_HISTORY_REHASHED"),
                (good_prior_sha, good_mixed_digest, {"source_eols": "BQ"}, None),
            ):
                with self.subTest(ancestor=ancestor, options=options):
                    self.assertEqual(hostops._verify_prior_supervisor_source(
                        repo, ancestor, digest, current_sha, current_digest,
                        require_rehashed=True, allow_legacy_retirement=True, **options,
                    ), outcome)

            self.assertFalse(hostops._prior_legacy_retirement_guards(
                good_runner + b"\n\ndef _receive_enrollment():\n    launch()\n",
            ))

            self.workspace = hostops.ROOTS["workspace"] = repo
            self.sha = self.env["GITHUB_SHA"] = current_sha
            self.source = current_digest
            hostops._persistent_clean_source.return_value = self.source
            env, _ = self.setup_legacy_health_only_config()
            self.retirement_custody.side_effect = self.read_retirement_custody
            self.mock(acquisition, "_clean_launch_pending", return_value=False)
            self.stale_supervisor(mock_history=False, mock_browser=False)
            self.prior.update(source_sha=good_prior_sha, source_digest=good_mixed_digest, config_digest="1" * 64)
            self.values["Run"] = json.dumps(self.prior)
            self.publish_health(source_sha=good_prior_sha, source_digest=good_mixed_digest,
                                config_digest=self.prior["config_digest"], observed_ns=0,
                                mode=self.supervisor_mode, health="ENROLLMENT_PROFILE_LOCK_UNPROVEN")
            marker, _, _, _, holder, observed = self.mock_owned_legacy_chrome(env)
            config_bytes = self.config.read_bytes()
            startup = {key: self.prior[key] for key in (*self.runtime._ENROLLMENT_PINS, "config_digest")}
            startup.update(schema="WakeHubSupervisorStartupReceipt.v1", stage="FIRST_HEALTH",
                           reason="ENROLLMENT_PROFILE_LOCK_UNPROVEN", correlated=True, pid=123, observed_ns=98_000_000_000)
            self.values["StartupReceipt"] = json.dumps(startup)

            approval = self.approval
            self.probe_state = "TASK_INSTANCE_PRESENT"
            self.env["AI_COMMERCE_WAKEHUB_CONFIG"] = str(self.config)
            holder.side_effect = acquisition._EnrollmentHold("LEGACY_MARKER_HOLDER_UNPROVEN")
            self.assertEqual(self.dispatch_task_probe()["code"], self.active_probe_code(
                "ACTIVE_LEGACY_RETIREMENT_ELIGIBLE", "LEGACY_MARKER_HOLDER_UNPROVEN",
                hostops._SUPERVISOR_LEGACY_RETIREMENT, config="ACTIVE_CONFIG_DIGEST_MISMATCH",
                health="HEALTH_MATCH_STALE",
            ))
            self.assertEqual(observed, [])
            self.store.assert_not_called()
            self.approval = approval
            self.env["GITHUB_EVENT_NAME"] = "issue_comment"
            self.values["StartupReceipt"] = json.dumps({**startup, "pid": 999})
            observer_health = self.values["Health"]
            old_health = json.loads(observer_health)
            old_health.update(mode=self.runtime._OPERATIONAL_TICK_V1, health="CHROME_OBSERVATION_HOLD")
            self.values["Health"] = json.dumps(old_health)
            prior_source = self.mock(hostops, "_verify_prior_supervisor_source",
                                     side_effect=AssertionError("Historical source was consulted by Deploy"))
            holder.reset_mock()
            before = dict(self.values)
            receipt = self.dispatch()
            self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "SUPERVISOR_RETIREMENT_MODE_UNVERIFIED"))
            self.assertEqual(self.values, before)
            self.store.assert_not_called()
            self.stop_effect.assert_not_called()
            self.launch.assert_not_called()

            # A correlated health-only receiver can be replaced without rehashing its old source.
            self.values["Health"] = observer_health
            receipt = self.dispatch()
            self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "SUPERVISOR_STARTED_HEALTH_OBSERVED"))
            prior_source.assert_not_called()
            holder.assert_not_called()
            self.assertEqual(observed, [])
            self.assertNotIn(f"RetiredRun_{self.prior['nonce']}", self.values)
            self.assertEqual(json.loads(self.values["Run"]),
                             {**self.deployment_intent(self.replacement_nonce), "instance": self.state})
            health = json.loads(self.values["Health"])
            self.assertEqual((health["source_sha"], health["source_digest"], health["health"]),
                             (current_sha, current_digest, "CHROME_OWNED"))
            self.assertIsNone(self.values["UpgradePending"])
            self.assertEqual((self.config.read_bytes(), marker.read_bytes()), (config_bytes, b"opaque marker"))
            self.assertEqual(self.dispatch()["code"], "SUPERVISOR_REUSED_HEALTH_OBSERVED")
            self.stop_effect.assert_called_once_with(123, 456)
            self.launch.assert_called_once()
            self.spawn.assert_not_called()


    def test_recovery_exact_1493_1494_c8d77c15_and_observation_hold_classification(self):
        """Exact #1493/#1494 regression, c8d77c15 compatibility, and CHROME_OBSERVATION_HOLD HostOps receipt."""
        from ai_commerce.wakehub_runtime import runner as runtime

        # Parity between runtime and HostOps closed enums.
        self.assertEqual(runtime._SUPERVISOR_CHROME_HOLDS, hostops._SUPERVISOR_CHROME_HOLDS)
        self.assertEqual(runtime._STARTUP_STAGE_REASONS, hostops._SUPERVISOR_STARTUP_STAGE_REASONS)
        self.assertIn("CHROME_OBSERVATION_HOLD", hostops._SUPERVISOR_CHROME_HOLDS)
        self.assertNotIn("CHROME_OBSERVATION_HOLD", hostops._SUPERVISOR_OBSERVED)
        self.assertNotIn("CHROME_OBSERVATION_HOLD", hostops._SUPERVISOR_RECOVERY_OBSERVED)

        # 1. Exact #1494 task-probe regression + distinct non-masked FIRST_HEALTH reason projection.
        prior_sha = "c8d77c15cf8e937ea395c677ccd0ac8e20a2a1e5"
        prior_digest = "3" * 64
        prior_nonce = "d" * 32
        prior_guid = "7b665f19-4c22-4191-8b42-9c2d3e4f5a6b"
        self.sha = "e" * 40
        self.env["GITHUB_SHA"] = self.sha
        self.setup_legacy_health_only_config()
        prior_intent = {
            **self.intent(prior_nonce), "source_sha": prior_sha, "source_digest": prior_digest,
            "instance": prior_guid,
        }
        raw_prior = json.dumps(prior_intent)
        self.values["StartPending"] = raw_prior
        self.values["StartupReceipt"] = json.dumps({
            "schema": "WakeHubSupervisorStartupReceipt.v1",
            "stage": "FIRST_HEALTH", "reason": "FIRST_HEALTH_HOLD", "correlated": True,
            "source_sha": prior_sha, "source_digest": prior_digest, "config_digest": self.config_pin,
            "desktop": self.desktop, "session": 7, "nonce": prior_nonce, "pid": 411, "observed_ns": 100,
        })
        self.probe_pending_state = "TASK_READY+HIST_EXIT_2+LOG_DISABLED"
        receipt_1494 = self.dispatch_task_probe()
        self.assertEqual((receipt_1494["status"], receipt_1494["code"]), ("HOLD", "+".join((
            "PENDING_INTENT_PRESENT", "RUNEX_RETURNED_EXIT_UNPROVEN", "TASK_READY",
            "PEND_WITH_GUID_PRIOR_SRC", "MUTEX_INACTIVE", "HEALTH_ABSENT",
            "RUN_ABSENT", "HIST_EXIT_2", "LOG_DISABLED",
            "STARTUP_MATCH_FIRST_HEALTH_FIRST_HEALTH_HOLD",
        ))))
        for reason in ("PROCESS_IDENTITY_UNKNOWN", "POWERSHELL_UNAVAILABLE", "CDP_NOT_LOOPBACK_OWNED"):
            self.values["StartupReceipt"] = json.dumps({
                "schema": "WakeHubSupervisorStartupReceipt.v1",
                "stage": "FIRST_HEALTH", "reason": reason, "correlated": True,
                "source_sha": prior_sha, "source_digest": prior_digest, "config_digest": self.config_pin,
                "desktop": self.desktop, "session": 7, "nonce": prior_nonce, "pid": 411, "observed_ns": 101,
            })
            self.assertTrue(self.dispatch_task_probe()["code"].endswith(f"+STARTUP_MATCH_FIRST_HEALTH_{reason}"))

        # 2. Exact c8d77c15 recovery: no git rehash required, preserves old hash/provenance/archive,
        #    clears stale StartupReceipt, promotes live receiver on CHROME_OBSERVATION_HOLD with HOLD status.
        self.values["StartupReceipt"] = json.dumps({
            "schema": "WakeHubSupervisorStartupReceipt.v1",
            "stage": "FIRST_HEALTH", "reason": "FIRST_HEALTH_HOLD", "correlated": True,
            "source_sha": prior_sha, "source_digest": prior_digest, "config_digest": self.config_pin,
            "desktop": self.desktop, "session": 7, "nonce": prior_nonce, "pid": 411, "observed_ns": 100,
        })
        self.state = "READY"
        self.modes.clear()
        fresh_guid = "baada257-28df-48ab-8af9-c61e1d86d41a"
        self.mock(
            hostops, "_git_bytes",
            side_effect=AssertionError("must not require old Git history for reviewed c8d77c15 SHA"),
        )

        def start_observation_hold(nonce):
            self.assertNotEqual(nonce, prior_nonce)
            self.assertIn(f"RetiredPending_{prior_nonce}", self.values)
            self.state = fresh_guid
            self.publish_health(nonce=nonce, mode=self.runtime._CHROME_HEALTH_ONLY, health="CHROME_OBSERVATION_HOLD")
            return fresh_guid

        self.launch.side_effect = start_observation_hold
        recovered = self.dispatch_recovery()
        self.assertEqual((recovered["status"], recovered["code"]), ("HOLD", "CHROME_OBSERVATION_HOLD"))
        self.assertFalse(recovered["wake_sent"])
        self.assertFalse(recovered["exact_chat_verified"])
        self.assertIsNone(self.values.get("StartPending"))
        run_record = json.loads(self.values["Run"])
        self.assertEqual(run_record["instance"], fresh_guid)
        self.assertNotEqual(run_record["nonce"], prior_nonce)
        archive = json.loads(self.values[f"RetiredPending_{prior_nonce}"])
        self.assertEqual(archive["classification"], "HISTORICAL_UNKNOWN")
        self.assertEqual(archive["prior_source_sha"], prior_sha)
        self.assertEqual(archive["prior_source_digest"], prior_digest)
        self.assertEqual(archive["prior_source_provenance"], "REVIEWED_PRIOR_SHA_COMPATIBILITY")
        self.assertIs(archive["prior_source_digest_rehashed"], False)
        self.assertEqual(archive["pending_raw"], raw_prior)
        self.assertEqual(self.modes[:3], ["inspect_recovery", "inspect_recovery", "start"])
        self.launch.assert_called_once()

        # The same proven Supervisor is reusable across both browser observations.
        self.approval = event("write", hostops._SUPERVISOR_DEPLOY, {})
        reused = self.dispatch()
        self.assertEqual((reused["status"], reused["code"]), ("OBSERVED", "SUPERVISOR_REUSED_HEALTH_OBSERVED"))
        self.launch.assert_called_once()
        self.publish_health(nonce=run_record["nonce"], mode=self.runtime._CHROME_HEALTH_ONLY, health="CHROME_OWNED")
        self.assertEqual(self.dispatch(), reused)
        self.launch.assert_called_once()

        # 3. Unverified process or non-health-only mode with CHROME_OBSERVATION_HOLD MUST NOT promote to Run.
        for label, bad_health_kwargs in (
            ("unverified_pid", {"mode": self.runtime._CHROME_HEALTH_ONLY, "health": "CHROME_OBSERVATION_HOLD", "pid": 999}),
            ("missing_health_only_mode", {"health": "CHROME_OBSERVATION_HOLD"}),
        ):
            with self.subTest(unproven=label):
                self.values.clear()
                self.active.return_value = False
                self.state = "READY"
                self.launch.reset_mock()

                def launch_bad(nonce, kw=bad_health_kwargs):
                    self.state = fresh_guid
                    self.publish_health(nonce=nonce, **kw)
                    return fresh_guid

                self.launch.side_effect = launch_bad
                self.approval = event("write", hostops._SUPERVISOR_DEPLOY, {})
                res = self.dispatch()
                self.assertEqual((res["status"], res["code"]), ("HOLD", "SUPERVISOR_START_UNKNOWN"))
                self.assertNotIn("Run", self.values)
                self.assertIn("StartPending", self.values)

        # 4. Arbitrary unreviewed SHA and config mismatch for c8d77c15 still fail closed with zero mutations.
        self.mock(hostops, "_git_bytes", side_effect=hostops.Denied("GIT_READ_FAILED"))
        for bad_label, bad_pending, want_code in (
            ("unreviewed_sha", {**prior_intent, "source_sha": "c8d77c15cf8e937ea395c677ccd0ac8e20a2a1e6"},
             "RECOVERY_PRIOR_SOURCE_UNPROVEN"),
            ("config_digest_drift", {**prior_intent, "config_digest": "9" * 64},
             "RECOVERY_PRIOR_HEALTH_ONLY_UNPROVEN"),
        ):
            with self.subTest(fail_closed=bad_label):
                self.values.clear()
                raw_bad = json.dumps(bad_pending)
                self.values["StartPending"] = raw_bad
                self.active.return_value = False
                self.state = "READY"
                self.store.reset_mock()
                self.launch.reset_mock()
                res = self.dispatch_recovery()
                self.assertEqual((res["status"], res["code"]), ("HOLD", want_code))
                self.assertEqual(self.values, {"StartPending": raw_bad})
                self.store.assert_not_called()
                self.launch.assert_not_called()

    def test_real_bootstrap_controlled_offline_windows_fixture_boundaries(self):
        """Exercise real _SUPERVISOR_BOOTSTRAP + canonical CLI with fake winreg and isolated legacy 9444 data."""
        import os
        import sys
        from ai_commerce.production_orchestration.contracts import digest

        if os.name != "nt":
            self.skipTest("Windows python/pythonw bootstrap fixture requires Windows")
        self.stack.close()
        root = Path(__file__).resolve().parents[1]
        src_root = root / "src"
        files = {
            path.relative_to(src_root).as_posix(): path.read_bytes()
            for path in (src_root / "ai_commerce").rglob("*.py")
        }
        manifest = [[name, hashlib.sha256(raw).hexdigest()] for name, raw in sorted(files.items())]
        src_digest = hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode("ascii")).hexdigest()
        deps = Path(sys.prefix) / "Lib" / "site-packages"
        python_exe = Path(sys._base_executable).with_name("python.exe")
        pythonw_exe = Path(sys._base_executable).with_name("pythonw.exe")

        with tempfile.TemporaryDirectory() as tmp:
            # Match the canonical config path and digest persisted by deployment.
            tmp_path = Path(tmp).resolve(strict=True)
            local = tmp_path / "LocalAppData"
            cfg_dir = local / "AI-Commerce" / "D5-Isolated-9444-Trial"
            profile = cfg_dir / "UserData"
            (profile / "Default").mkdir(parents=True)
            chrome_exe = tmp_path / "chrome.exe"
            chrome_exe.write_bytes(b"MZ")
            cfg = cfg_dir / "config.json"
            cfg_data = {
                "version": 1, "executable": str(chrome_exe), "user_data_dir": str(profile),
                "profile_directory": "Default", "cdp_endpoint": "http://127.0.0.1:9444",
                "allow_launch": True, "exclusive_user_data": True,
            }
            cfg.write_text(json.dumps(cfg_data), encoding="utf-8")
            cfg_pin = digest([str(cfg), cfg_data, False])
            sid = "S-1-5-21-101-202-303-1001"
            nonce = "a" * 32
            desktop = "d" * 64
            base_intent = {
                "source_sha": "1" * 40, "source_digest": src_digest, "config_digest": cfg_pin,
                "desktop": desktop, "session": 7, "sid": sid, "config": str(cfg), "nonce": nonce,
            }

            def run_fixture(
                *,
                exe=python_exe,
                argv_tail=None,
                pending_raw=None,
                pending_kind=1,
                pending_absent=False,
                omit_localappdata=False,
                cli_fault=None,
                case_label=None,
            ):
                out_file = tmp_path / f"store_{os.urandom(4).hex()}.json"
                initial_store = {} if pending_absent else {
                    "StartPending": json.dumps(base_intent) if pending_raw is None else pending_raw,
                }
                prelude = f"""
import contextlib, json, os, sys, types
from pathlib import Path
STORE = {initial_store!r}
KINDS = {{'StartPending': {pending_kind!r}}}
OUT = {str(out_file)!r}
fake_winreg = types.ModuleType('winreg')
fake_winreg.HKEY_CURRENT_USER = 1
fake_winreg.REG_SZ = 1
fake_winreg.REG_EXPAND_SZ = 2
fake_winreg.KEY_SET_VALUE = 2
fake_winreg.KEY_QUERY_VALUE = 1
class FakeKey:
    def __enter__(self): return self
    def __exit__(self, *a): pass
fake_winreg.OpenKey = lambda *a, **k: FakeKey()
fake_winreg.CreateKeyEx = lambda *a, **k: FakeKey()
def qv(k, n):
    if n not in STORE or STORE[n] is None:
        raise FileNotFoundError(n)
    return (STORE[n], KINDS.get(n, 1))
def sv(k, n, r, kind, val):
    STORE[n] = val
    KINDS[n] = kind
    Path(OUT).write_text(json.dumps(STORE), encoding='utf-8')
def dv(k, n):
    STORE.pop(n, None)
    Path(OUT).write_text(json.dumps(STORE), encoding='utf-8')
fake_winreg.QueryValueEx = qv
fake_winreg.SetValueEx = sv
fake_winreg.DeleteValue = dv
fake_winreg.FlushKey = lambda k: None
sys.modules['winreg'] = fake_winreg
if {omit_localappdata!r}:
    os.environ.pop('LOCALAPPDATA', None)
else:
    os.environ['LOCALAPPDATA'] = {str(local)!r}
for k in list(os.environ):
    if k in ('CI', 'GITHUB_ACTIONS', 'GITHUB_RUN_ID', 'GITHUB_EVENT_PATH', 'TF_BUILD', 'BUILD_BUILDID') or k.startswith('AI_COMMERCE_GIT_GUARD_'):
        os.environ.pop(k, None)
"""
                hook = f"""
orig_run_module = runpy.run_module
def wrapped_run_module(mod_name, **kw):
    fault = {cli_fault!r}
    if fault == 'import_error':
        raise ImportError('synthetic missing module')
    if fault == 'cli_exit_2':
        raise SystemExit(2)
    import ai_commerce.remote.chrome_acquisition as acq
    import ai_commerce.remote.local_completion_handoff as handoff
    import ai_commerce.wakehub_runtime.runner as runner
    local_p = Path({str(local)!r})
    owner = (local_p, 7, {sid!r})
    acq._native_local_app_data = lambda: local_p
    if fault == 'owner_interactive':
        acq._enrollment_operator = lambda **k: (_ for _ in ()).throw(acq._EnrollmentHold('WINDOWS_INTERACTIVE_REQUIRED'))
    else:
        acq._enrollment_operator = lambda **k: owner
    if fault == 'chrome_sig':
        acq._verify_google_chrome = lambda env: (_ for _ in ()).throw(acq.AcquisitionBlocked('CHROME_EXECUTABLE_UNTRUSTED'))
    else:
        acq._verify_google_chrome = lambda env: None
    if fault == 'powershell_unavailable':
        def query_windows(port):
            raise acq.AcquisitionBlocked('POWERSHELL_UNAVAILABLE')
        acq._query_windows = query_windows
    else:
        acq._query_windows = lambda port: {{'listeners': [], 'processes': []}}
    acq._clean_launch_pending = lambda: False
    handoff._private_identity = lambda path: {sid!r}
    runner._private_identity = lambda path: {sid!r}
    runner._supervised_desktop = lambda s, sid_: {desktop!r}
    runner._supervisor_process = lambda pid, exe, own: 123456
    if fault == 'slot_active':
        def busy(name='x'):
            raise runner.RuntimeHold('SUPERVISOR_ACTIVE')
        runner._supervisor_slot = busy
    else:
        runner._supervisor_slot = lambda name='x': contextlib.nullcontext()
    orig_rs = runner.run_supervisor
    runner.run_supervisor = lambda *a, **k: orig_rs(*a, **{{**k, 'max_ticks': 1}})
    return orig_run_module(mod_name, **kw)
runpy.run_module = wrapped_run_module
"""
                bootstrap_code = hostops._SUPERVISOR_BOOTSTRAP.replace(
                    "try:\n    runpy.run_module(", hook + "\ntry:\n    runpy.run_module(",
                )
                args = [str(exe), "-I", "-B", "-S", "-c", prelude + bootstrap_code] + (
                    [str(root), str(deps), nonce] if argv_tail is None else argv_tail
                )
                try:
                    completed = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)
                except subprocess.TimeoutExpired as exc:
                    raise AssertionError(
                        f"bootstrap fixture subprocess timed out after 60s (case={case_label!r})"
                    ) from exc
                store = json.loads(out_file.read_text(encoding="utf-8")) if out_file.exists() else {}
                receipt = json.loads(store["StartupReceipt"]) if "StartupReceipt" in store else None
                return completed.returncode, receipt, store

            # 1. Pre-nonce / argv / pending-read failures MUST stay uncorrelated with null pins.
            uncorrelated_cases = [
                ("argv_short", dict(argv_tail=[str(root), str(deps)]), "ARGV_NONCE", "ARGV_COUNT_INVALID"),
                ("nonce_unsubstituted", dict(argv_tail=[str(root), str(deps), "$(Arg0)"]), "ARGV_NONCE", "NONCE_UNSUBSTITUTED"),
                ("nonce_bad_format", dict(argv_tail=[str(root), str(deps), "not-hex"]), "ARGV_NONCE", "NONCE_FORMAT_INVALID"),
                ("pending_absent", dict(pending_absent=True), "PENDING_READ", "PENDING_ABSENT"),
                ("pending_wrong_kind", dict(pending_kind=2), "PENDING_READ", "PENDING_KIND_OR_SIZE_INVALID"),
                ("pending_malformed", dict(pending_raw="{bad"), "PENDING_READ", "PENDING_MALFORMED"),
                ("pending_nonce_mismatch", dict(pending_raw=json.dumps({**base_intent, "nonce": "f" * 32})),
                 "PENDING_READ", "PENDING_NONCE_MISMATCH"),
            ]
            for label, kwargs, want_stage, want_reason in uncorrelated_cases:
                with self.subTest(uncorrelated=label):
                    rc, rec, _ = run_fixture(case_label=f"uncorrelated:{label}", **kwargs)
                    self.assertEqual(rc, 2, label)
                    self.assertIsNotNone(rec, label)
                    self.assertEqual(rec["schema"], "WakeHubSupervisorStartupReceipt.v1", label)
                    self.assertEqual((rec["stage"], rec["reason"], rec["correlated"]), (want_stage, want_reason, False), label)
                    self.assertTrue(all(rec[k] is None for k in ("nonce", "source_sha", "source_digest", "config_digest", "desktop", "session")), label)
                    self.assertNotIn(str(cfg), json.dumps(rec), label)
                    self.assertNotIn("$(Arg0)", json.dumps(rec), label)

            # 2. Post-nonce failures MUST carry correlated=True and exact verified pins.
            correlated_cases = [
                ("source_digest_mismatch", dict(pending_raw=json.dumps({**base_intent, "source_digest": "0" * 64})),
                 "SOURCE_DIGEST", "SOURCE_DIGEST_MISMATCH"),
                ("import_failed", dict(cli_fault="import_error"), "CLI_ENTRY", "IMPORT_FAILED"),
                ("cli_exit_nonzero", dict(cli_fault="cli_exit_2"), "CLI_ENTRY", "CLI_EXIT_NONZERO"),
                ("owner_interactive", dict(cli_fault="owner_interactive"), "OWNER_CONFIG", "WINDOWS_INTERACTIVE_REQUIRED"),
                ("config_changed", dict(pending_raw=json.dumps({**base_intent, "config_digest": "9" * 64})),
                 "OWNER_CONFIG", "LOCAL_CONFIG_CHANGED"),
                ("slot_active", dict(cli_fault="slot_active"), "FIRST_HEALTH", "SUPERVISOR_ACTIVE"),
                ("chrome_sig", dict(cli_fault="chrome_sig"), "FIRST_HEALTH", "CHROME_EXECUTABLE_UNTRUSTED"),
            ]
            for label, kwargs, want_stage, want_reason in correlated_cases:
                with self.subTest(correlated=label):
                    rc, rec, _ = run_fixture(case_label=f"correlated:{label}", **kwargs)
                    self.assertEqual(rc, 2, label)
                    self.assertIsNotNone(rec, label)
                    self.assertEqual((rec["stage"], rec["reason"], rec["correlated"]), (want_stage, want_reason, True), label)
                    self.assertEqual(rec["nonce"], nonce, label)
                    self.assertEqual(rec["source_sha"], base_intent["source_sha"], label)
                    self.assertNotIn(str(cfg), json.dumps(rec), label)

            rc, _, store = run_fixture(cli_fault="powershell_unavailable", case_label="powershell_unavailable")
            self.assertEqual(rc, 2)
            self.assertNotIn("Health", store)
            runtime = SimpleNamespace(_supervisor_deployment_value=store.get)
            self.assertEqual(
                hostops._probe_supervisor_startup_receipt(runtime, base_intent),
                "STARTUP_MATCH_FIRST_HEALTH_POWERSHELL_UNAVAILABLE",
            )

            # 3. Healthy legacy health-only path under real pythonw.exe -I -B -S (even without LOCALAPPDATA env).
            rc, rec, store = run_fixture(
                exe=pythonw_exe,
                omit_localappdata=True,
                case_label="healthy_pythonw_omit_localappdata",
            )
            self.assertEqual(rc, 2)  # max_ticks=1 HOLD CHROME_ABSENT returns 2
            self.assertIsNotNone(rec)
            self.assertEqual((rec["stage"], rec["reason"], rec["correlated"]), ("FIRST_HEALTH", "HEALTH_PUBLISHED", True))
            self.assertNotIn("Health", store)  # cleared cleanly on slot exit after publishing health


class PersonalClean9444AutostartTests(unittest.TestCase):
    def setUp(self):
        from ai_commerce.remote import chrome_acquisition, local_completion_handoff, local_wake_entry

        self.acq = chrome_acquisition
        self.handoff = local_completion_handoff
        self.wake = local_wake_entry
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.local = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.sid = "S-1-5-21-101-202-303-1001"
        self.op = "install_clean_9444_autostart"
        self.event = event("write", self.op, {})
        self.sha = "a" * 40
        self.env = {
            "CI": "true", "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "issue_comment",
            "GITHUB_REPOSITORY": hostops.REPO, "GITHUB_REPOSITORY_OWNER": hostops.OWNER,
            "GITHUB_ACTOR": hostops.OWNER, "GITHUB_TRIGGERING_ACTOR": hostops.OWNER,
            "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REF": "refs/heads/main",
            "GITHUB_WORKFLOW_REF": hostops.REPO + "/.github/workflows/issue-ingress.yml@refs/heads/main",
            "RUNNER_ENVIRONMENT": "self-hosted", "RUNNER_NAME": "AI-COMMERCE-HOSTOPS-01",
            "GITHUB_SHA": self.sha, "GITHUB_WORKFLOW_SHA": self.sha,
            "GITHUB_WORKSPACE": str(self.local / "runner" / "_work"),
            "GITHUB_EVENT_PATH": str(self.local / "event.json"),
        }
        self.mock(hostops, "os", new=SimpleNamespace(name="nt", environ=self.env, walk=hostops.os.walk))
        self.session = self.mock(self.acq, "_interactive_session", return_value=7)
        self.mock(self.wake, "_windows_process_sid", return_value=self.sid)
        self.mock(self.acq, "_native_local_app_data", return_value=self.local)
        self.real_source = hostops._persistent_clean_source
        self.source = self.mock(hostops, "_persistent_clean_source", return_value=self.local / "stable.py")
        self.real_task = self.acq._clean_task
        self.real_target = self.acq._clean_target
        self.target = self.acq._ChromeTarget(self.local / "chrome.exe", self.local / "WakeHub-9444-Clean",
                                            "Default", "http://127.0.0.1:9444", 9444)
        self.owner = (self.local, 7, self.sid)
        self.candidates = (self.target.executable,)
        self.target_read = self.mock(self.acq, "_clean_target", return_value=(self.target, self.candidates))
        self.inventory = self.mock(self.acq, "_clean_inventory", return_value=("ABSENT", None))
        self.mock(self.acq, "_verify_google_chrome")
        self.mock(self.acq, "_clean_require_unlocked")
        self.launch_pending = self.mock(self.acq, "_clean_launch_pending", return_value=False)
        self.pending = set()
        self.mock(self.acq, "_clean_pending", side_effect=self.pending.__contains__)
        self.record = self.mock(self.acq, "_clean_record_pending", side_effect=self.record_pending)
        self.task = self.mock(self.acq, "_clean_task", return_value="ALREADY_ENROLLED")
        self.reconcile = self.mock(
            self.acq,
            "_clean_reconcile_read",
            return_value={"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED"},
        )
        self.probe = self.mock(self.acq, "_probe_cdp")
        self.spawn = self.mock(self.acq.subprocess, "Popen", side_effect=AssertionError("direct spawn"))
        self.native_run = self.mock(self.acq.subprocess, "run", side_effect=AssertionError("native subprocess"))
        self.slot = False
        self.mock(self.acq, "_clean_supervisor_slot", new=self.supervisor_slot)

    def mock(self, obj, name, **kwargs):
        return self.stack.enter_context(patch.object(obj, name, **kwargs))

    @contextmanager
    def supervisor_slot(self):
        self.assertFalse(self.slot)
        self.slot = True
        try:
            yield
        finally:
            self.slot = False

    def record_pending(self, name, pending):
        (self.pending.add if pending else self.pending.remove)(name)

    def invoke(self, payload=None, *, mode="write"):
        event_file = Path(self.env["GITHUB_EVENT_PATH"])
        event_file.write_text(json.dumps(payload or self.event), encoding="utf-8")
        output = self.local / "receipt.json"
        with patch.object(hostops.sys, "argv", ["personal", "--mode", mode, "--output", str(output)]):
            code = hostops.main()
        result = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(code, 0 if result["status"] == "OBSERVED" else 2)
        self.assertLessEqual(result.keys(), hostops.PERSONAL_PUBLIC_FIELDS)
        for private in (str(self.local), self.sid, "CommandLine", "RunEx", "PRIVATE"):
            self.assertNotIn(private, json.dumps(result))
        self.spawn.assert_not_called()
        self.native_run.assert_not_called()
        return result

    def invoke_probe(self, payload=None):
        with patch.dict(self.env, GITHUB_EVENT_NAME="issues"):
            return self.invoke(payload or event("read", "clean_9444_runtime_probe", {}), mode="read")

    def invoke_forensic(self, payload=None):
        with patch.dict(self.env, GITHUB_EVENT_NAME="issues"):
            return self.invoke(payload or event("read", "clean_9444_1270_forensic_read", {}), mode="read")

    def test_forensic_read_requires_exact_protected_owner_request(self):
        op = "clean_9444_1270_forensic_read"
        request = hostops.parse_event(event("read", op, {}), "read")
        with self.assertRaisesRegex(hostops.Denied, "OPERATION_DENIED"):
            hostops.perform(request)
        self.assertEqual(self.invoke(event("write", op, {}))["code"], "WRITE_SCOPE_DENIED")
        payload = event("read", op, {})
        payload["sender"]["login"] = "another-account"
        self.assertEqual(self.invoke_forensic(payload)["code"], "NON_OWNER_EVENT")
        for params in (None, [], "{}"):
            with self.subTest(params=params):
                self.assertEqual(self.invoke_forensic(event("read", op, params))["code"], "INVALID_REQUEST")
        for key in ("path", "registry", "command", "task", "sid", "sddl", "executable", "url", "wildcard"):
            with self.subTest(key=key):
                payload = event("read", op, {key: "PRIVATE"})
                self.assertEqual(self.invoke_forensic(payload)["code"], "INVALID_PARAMETERS")
        for key, value, expected in (
            ("GITHUB_ACTOR", "another-account", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"),
            ("GITHUB_WORKFLOW_SHA", "b" * 40, "SOURCE_CUSTODY_UNVERIFIED"),
        ):
            with self.subTest(key=key), patch.dict(self.env, {key: value}):
                receipt = self.invoke_forensic()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", expected))
                self.assertNotIn("source_sha", receipt)
        self.session.assert_not_called()
        self.source.assert_not_called()
        self.reconcile.assert_not_called()

    def test_forensic_read_checks_session_source_and_target_before_access(self):
        self.session.side_effect = (7, 8)
        self.assertEqual(self.invoke_forensic()["code"], "WINDOWS_OWNER_CONTEXT_UNVERIFIED")
        self.session.side_effect = None
        self.source.side_effect = hostops.Denied("LOCAL_MAIN_SYNC_REQUIRED")
        self.assertEqual(self.invoke_forensic()["code"], "SOURCE_CUSTODY_UNVERIFIED")
        self.target_read.assert_not_called()
        self.source.side_effect = None
        self.target_read.side_effect = self.real_target
        profile_parent = self.local / "AI-Commerce"
        lstat = type(profile_parent).lstat

        def junction(path):
            self.assertNotIn(profile_parent, path.parents)
            if path == profile_parent:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return lstat(path)

        with patch.object(type(profile_parent), "lstat", junction):
            self.assertEqual(self.invoke_forensic()["code"], "PROFILE_UNAVAILABLE")
        self.reconcile.assert_not_called()

    def test_forensic_read_projects_backup_separately_from_history_and_runtime(self):
        for raw, expected, status in (
            (("DEMAND_READY", "COMPLETE", "ENABLED_ATTESTED", "VALID_BUT_UNBOUND"),
             "VALID_BUT_UNBOUND+DEMAND_READY+D5_ENABLED+JOURNAL_COMPLETE", "OBSERVED"),
            (("DEMAND_READY", "FRESH", "UNVERIFIED_EXE", "JOURNAL_ABSENT"),
             "JOURNAL_ABSENT+DEMAND_READY+D5_UNVERIFIED_EXE+JOURNAL_FRESH", "HOLD"),
            (("CONFLICT_BASE_ACL", "COMPLETE", "ENABLED_ATTESTED", "VALID_BUT_UNBOUND"),
             "VALID_BUT_UNBOUND+TASK_CONFLICT_ACL+D5_ENABLED+JOURNAL_MISMATCH", "HOLD"),
            (("SD_UNVERIFIED", "COMPLETE", "ENABLED_ATTESTED", "VALID_BUT_UNBOUND"),
             "VALID_BUT_UNBOUND+TASK_SD_UNVERIFIED+D5_ENABLED+JOURNAL_MISMATCH", "HOLD"),
            (("DEMAND_READY", "COMPLETE", "UNVERIFIED_EXE_PATH", "VALID_BUT_UNBOUND"),
             "VALID_BUT_UNBOUND+DEMAND_READY+D5_UNVERIFIED_EXE_PATH+JOURNAL_COMPLETE", "HOLD"),
            (("MULTIPLE_CANDIDATES", "ROLLBACK_ONLY", "ENABLED_ATTESTED", "VALID_BUT_UNBOUND"),
             "VALID_BUT_UNBOUND+TASK_MULTIPLE+D5_ENABLED+ROLLBACK_ONLY", "HOLD"),
            (("FOREIGN_CANDIDATE", "MISMATCH", "ABSENT", "NO_TRUSTED_1270_CUSTODY"),
             "NO_TRUSTED_1270_CUSTODY+TASK_FOREIGN+D5_ABSENT+JOURNAL_MISMATCH", "HOLD"),
            (("DEMAND_READY", "COMPLETE", "ENABLED_ATTESTED", "PRIVATE <Task />"),
             "NO_TRUSTED_1270_CUSTODY+TASK_UNAVAILABLE+D5_UNVERIFIED+JOURNAL_UNVERIFIED", "HOLD"),
        ):
            with self.subTest(raw=raw):
                self.reconcile.reset_mock()
                self.reconcile.return_value = dict(zip(("task", "journal", "d5", "backup"), raw))
                receipt = self.invoke_forensic()
                self.assertEqual(receipt["status"], status)
                self.assertEqual(receipt["code"], f"UNKNOWN_EFFECT+{expected}+PENDING_CLEAR")
                self.assertRegex(receipt["code"], r"^[A-Z0-9_]+(?:\+[A-Z0-9_]+){5}$")
                self.assertEqual(receipt["source_sha"], self.sha)
                self.assertEqual(receipt["issue_number"], 17)
                self.assertFalse(receipt["wake_sent"])
                self.assertFalse(receipt["remote_shell_enabled"])
                self.reconcile.assert_called_once_with(self.owner, self.target, self.candidates, forensic=True)
        self.task.assert_not_called()
        self.record.assert_not_called()
        self.probe.assert_not_called()

    def test_forensic_read_requires_stable_process_identity_for_observed(self):
        self.reconcile.return_value = {
            "task": "DEMAND_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED", "backup": "VALID_BUT_UNBOUND",
        }
        identity = (17, self.target.executable, "created", "PRIVATE")
        for second, status, observation in (
            (("OWNED", identity), "OBSERVED", "PENDING_CLEAR"),
            (("OWNED", (18, *identity[1:])), "HOLD", "PROCESS_IDENTITY_UNVERIFIED"),
            (self.acq._Clean9444Hold("BROWSER_OWNERSHIP_UNPROVEN"), "HOLD", "PROCESS_IDENTITY_UNVERIFIED"),
        ):
            with self.subTest(status=status, second=second):
                self.inventory.reset_mock()
                self.inventory.side_effect = (("OWNED", identity), second)
                receipt = self.invoke_forensic()
                self.assertEqual(receipt["status"], status)
                self.assertEqual(receipt["code"], (
                    "UNKNOWN_EFFECT+VALID_BUT_UNBOUND+DEMAND_READY+D5_ENABLED+JOURNAL_COMPLETE+" + observation
                ))
                self.assertEqual(receipt["source_sha"], self.sha)
                self.assertEqual(self.inventory.call_args_list, [
                    call(self.target, self.candidates, self.owner[1], self.owner[2]),
                ] * 2)
        self.record.assert_not_called()
        self.task.assert_not_called()
        self.probe.assert_not_called()

    def test_forensic_read_holds_when_pending_markers_or_owner_change(self):
        self.reconcile.return_value = {
            "task": "DEMAND_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED", "backup": "VALID_BUT_UNBOUND",
        }
        self.pending.add("AutostartPending")
        receipt = self.invoke_forensic()
        self.assertEqual(receipt["status"], "HOLD")
        self.assertTrue(receipt["code"].endswith("+AUTOSTART_PENDING"))
        self.launch_pending.side_effect = (False, True)
        receipt = self.invoke_forensic()
        self.assertEqual(receipt["status"], "HOLD")
        self.assertEqual(receipt["code"], (
            "UNKNOWN_EFFECT+NO_TRUSTED_1270_CUSTODY+TASK_UNAVAILABLE+D5_UNVERIFIED"
            "+JOURNAL_UNVERIFIED+PENDING_STATE_CHANGED"
        ))
        self.launch_pending.side_effect = None
        self.session.side_effect = (7, 7, 8)
        self.assertEqual(self.invoke_forensic()["code"], "WINDOWS_OWNER_CONTEXT_UNVERIFIED")
        self.assertEqual(self.pending, {"AutostartPending"})
        self.record.assert_not_called()
        self.task.assert_not_called()
        self.probe.assert_not_called()

    def test_runtime_probe_rejects_unapproved_events_and_nonempty_parameters(self):
        op = "clean_9444_runtime_probe"
        request = hostops.parse_event(event("read", op, {}), "read")
        with self.assertRaisesRegex(hostops.Denied, "OPERATION_DENIED"):
            hostops.perform(request)
        self.assertEqual(self.invoke(event("write", op, {}))["code"], "WRITE_SCOPE_DENIED")
        payload = event("read", op, {})
        payload["sender"]["login"] = "another-account"
        self.assertEqual(self.invoke_probe(payload)["code"], "NON_OWNER_EVENT")
        for params in (None, [], {"cdp_port": 9333}, {"cdp_port": 9444}, {"command": "PRIVATE"}):
            with self.subTest(params=params):
                self.assertEqual(self.invoke_probe(event("read", op, params))["status"], "BLOCKED")
        self.session.assert_not_called()
        self.task.assert_not_called()

    def test_runtime_probe_checks_runner_actor_and_sha_before_native_access(self):
        for name, value, code in (
            ("RUNNER_NAME", "AI-COMMERCE-EF02-01", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"),
            ("GITHUB_ACTOR", "another-account", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"),
            ("GITHUB_RUN_ATTEMPT", "2", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"),
            ("AI_COMMERCE_GIT_GUARD_ACTIVE", "1", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"),
            ("GITHUB_SHA", "PRIVATE", "SOURCE_CUSTODY_UNVERIFIED"),
            ("GITHUB_WORKFLOW_SHA", "b" * 40, "SOURCE_CUSTODY_UNVERIFIED"),
        ):
            with self.subTest(name=name), patch.dict(self.env, {name: value}):
                receipt = self.invoke_probe()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", code))
                self.assertNotIn("source_sha", receipt)
        with patch.object(hostops, "PERSONAL_PUBLIC_FIELDS", hostops.PERSONAL_PUBLIC_FIELDS - {"source_sha"}):
            self.assertEqual(self.invoke_probe()["code"], "PUBLIC_TRANSPORT_GAP")
        self.session.assert_not_called()
        self.source.assert_not_called()
        self.reconcile.assert_not_called()
        self.task.assert_not_called()

    def test_runtime_probe_allows_blank_workflow_sha_without_weakening_a10_or_source_custody(self):
        root, workflow, source, peer, git = self._clean_source_fixture()
        self.source.side_effect = self.real_source
        with patch.dict(hostops.ROOTS, workspace=root), \
                patch.dict(self.env, GITHUB_WORKFLOW_SHA=""), \
                patch.object(hostops, "__file__", workflow / "src/ai_commerce/hostops_v3/personal.py"), \
                patch.object(self.acq, "__file__", peer), \
                patch.object(hostops, "_git", side_effect=lambda *args: git[args]):
            receipt = self.invoke_probe()
            self.assertEqual(receipt, {
                "status": "OBSERVED",
                "code": "DEMAND_READY_JOURNAL_COMPLETE_D5_ENABLED",
                "operation": "clean_9444_runtime_probe",
                "cdp_port": 9444,
                "source_sha": self.sha,
                "exact_chat_verified": False,
                "wake_sent": False,
                "arbitrary_shell_enabled": False,
                "remote_shell_enabled": False,
            })
            # A10-O2b still rejects blank GITHUB_WORKFLOW_SHA.
            with self.assertRaisesRegex(hostops.Denied, "^PROTECTED_HOSTOPS_ONLY$"):
                hostops._protected_clean_workflow_sha()
            a10 = hostops._protected_a10_readiness(17)
            self.assertEqual((a10["status"], a10["code"]), ("BLOCKED", "A10_PROTECTED_WORKFLOW_REQUIRED"))
        self.reconcile.assert_called_once_with(self.owner, self.target, self.candidates, inspect_reset=True)
        self.task.assert_not_called()
        self.record.assert_not_called()

    def test_runtime_probe_reuses_source_custody_and_only_reads_task(self):
        root, workflow, source, peer, git = self._clean_source_fixture()
        self.source.side_effect = self.real_source
        full_status = ("status", "--porcelain=v1", "--untracked-files=all")
        tracked_status = ("status", "--porcelain=v1", "--untracked-files=no")
        scoped_status = (*full_status, "--", "src")
        (root / "notes.md").write_bytes(b"untracked operator notes\n")
        git[full_status] = "?? notes.md\n"
        with patch.dict(hostops.ROOTS, workspace=root), \
                patch.object(hostops, "__file__", workflow / "src/ai_commerce/hostops_v3/personal.py"), \
                patch.object(self.acq, "__file__", peer), \
                patch.object(hostops, "_git", side_effect=lambda *args: git[args]):
            for args, value in (
                (("rev-parse", "HEAD", "refs/remotes/origin/main"), "b" * 40 + "\n" + self.sha),
                (tracked_status, " M src/PRIVATE.py"),
                (tracked_status, " M pyproject.toml"),
                (scoped_status, "?? src/PRIVATE.py"),
            ):
                with self.subTest(status=value), patch.dict(git, {args: value}):
                    for invoke in (self.invoke_probe, self.invoke_forensic):
                        receipt = invoke()
                        self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "SOURCE_CUSTODY_UNVERIFIED"))
            for fault in (patch.object(hostops, "_is_reparse", side_effect=lambda path: path == source),
                          patch.object(self.acq, "__file__", source)):
                with fault:
                    receipt = self.invoke_probe()
                    self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "SOURCE_CUSTODY_UNVERIFIED"))
            self.launch_pending.assert_not_called()
            self.target_read.assert_not_called()
            self.reconcile.assert_not_called()
            self.task.assert_not_called()

            self.assertEqual(self.invoke_probe(), {
                "status": "OBSERVED",
                "code": "DEMAND_READY_JOURNAL_COMPLETE_D5_ENABLED",
                "operation": "clean_9444_runtime_probe",
                "cdp_port": 9444,
                "source_sha": self.sha,
                "exact_chat_verified": False,
                "wake_sent": False,
                "arbitrary_shell_enabled": False,
                "remote_shell_enabled": False,
            })
            self.reconcile.assert_called_once_with(self.owner, self.target, self.candidates, inspect_reset=True)

            self.reconcile.reset_mock()
            self.reconcile.return_value["backup"] = "VALID_BUT_UNBOUND"
            self.pending.add("AutostartPending")
            receipt = self.invoke_forensic()
            self.assertEqual((receipt["status"], receipt["code"]), (
                "HOLD", "UNKNOWN_EFFECT+VALID_BUT_UNBOUND+DEMAND_READY+D5_ENABLED+JOURNAL_COMPLETE+AUTOSTART_PENDING",
            ))
            self.reconcile.assert_called_once_with(self.owner, self.target, self.candidates, forensic=True)
            self.assertEqual(self.pending, {"AutostartPending"})
        self.task.assert_not_called()
        self.inventory.assert_not_called()
        self.record.assert_not_called()
        self.probe.assert_not_called()

    def test_runtime_probe_distinguishes_demand_legacy_journal_d5_and_holds_on_ambiguity(self):
        self.assertFalse(any(code.endswith("_D5_ABSENT") for code in hostops._CLEAN_RUNTIME_PROBE_OBSERVED_CODES))
        self.assertFalse(any(code.endswith("_D5_UNVERIFIED") for code in hostops._CLEAN_RUNTIME_PROBE_OBSERVED_CODES))
        self.session.return_value = 0
        receipt = self.invoke_probe()
        self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"))
        self.source.assert_not_called()
        self.reconcile.assert_not_called()
        self.session.return_value = 7

        cases = (
            ({"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED"},
             "OBSERVED", "DEMAND_READY_JOURNAL_COMPLETE_D5_ENABLED"),
            ({"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "DISABLED_ATTESTED"},
             "OBSERVED", "DEMAND_READY_JOURNAL_COMPLETE_D5_DISABLED"),
            ({"task": "DEMAND_READY", "journal": "FRESH", "d5": "ENABLED_ATTESTED"},
             "OBSERVED", "DEMAND_READY_JOURNAL_FRESH_D5_ENABLED"),
            ({"task": "DEMAND_READY", "journal": "FRESH", "d5": "DISABLED_ATTESTED"},
             "OBSERVED", "DEMAND_READY_JOURNAL_FRESH_D5_DISABLED"),
            ({"task": "LEGACY_PT1M_READY", "journal": "FRESH", "d5": "ENABLED_ATTESTED"},
             "OBSERVED", "LEGACY_PT1M_READY_JOURNAL_FRESH_D5_ENABLED"),
            ({"task": "LEGACY_PT1M_READY", "journal": "FRESH", "d5": "DISABLED_ATTESTED"},
             "OBSERVED", "LEGACY_PT1M_READY_JOURNAL_FRESH_D5_DISABLED"),
            # D5_ABSENT must HOLD while retaining explicit factual visibility.
            ({"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "ABSENT"},
             "HOLD", "DEMAND_READY_JOURNAL_COMPLETE_D5_ABSENT"),
            ({"task": "DEMAND_READY", "journal": "FRESH", "d5": "ABSENT"},
             "HOLD", "DEMAND_READY_JOURNAL_FRESH_D5_ABSENT"),
            ({"task": "LEGACY_PT1M_READY", "journal": "FRESH", "d5": "ABSENT"},
             "HOLD", "LEGACY_PT1M_READY_JOURNAL_FRESH_D5_ABSENT"),
            # Partial/ambiguous/mismatched/unverified journal and unverified D5 must HOLD.
            ({"task": "DEMAND_READY", "journal": "ROLLBACK_ONLY", "d5": "ENABLED_ATTESTED"},
             "HOLD", "DEMAND_READY_ROLLBACK_ONLY_D5_ENABLED"),
            ({"task": "DEMAND_READY", "journal": "COMPLETE_ONLY", "d5": "ENABLED_ATTESTED"},
             "HOLD", "DEMAND_READY_COMPLETE_ONLY_D5_ENABLED"),
            ({"task": "DEMAND_READY", "journal": "UNVERIFIED", "d5": "ENABLED_ATTESTED"},
             "HOLD", "DEMAND_READY_JOURNAL_UNVERIFIED_D5_ENABLED"),
            ({"task": "DEMAND_READY", "journal": "MISMATCH", "d5": "ENABLED_ATTESTED"},
             "HOLD", "DEMAND_READY_JOURNAL_MISMATCH_D5_ENABLED"),
            ({"task": "LEGACY_PT1M_READY", "journal": "ROLLBACK_ONLY", "d5": "ENABLED_ATTESTED"},
             "HOLD", "LEGACY_PT1M_READY_ROLLBACK_ONLY_D5_ENABLED"),
            ({"task": "LEGACY_PT1M_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED"},
             "HOLD", "LEGACY_PT1M_READY_JOURNAL_MISMATCH_D5_ENABLED"),
            ({"task": "ABSENT", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED"},
             "HOLD", "TASK_ABSENT_JOURNAL_MISMATCH_D5_ENABLED"),
            ({"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "UNVERIFIED"},
             "HOLD", "DEMAND_READY_JOURNAL_COMPLETE_D5_UNVERIFIED"),
            ({"task": "LEGACY_PT1M_READY", "journal": "FRESH", "d5": "UNVERIFIED"},
             "HOLD", "LEGACY_PT1M_READY_JOURNAL_FRESH_D5_UNVERIFIED"),
            # Absent/disabled/not-ready/runtime-bad/multiple/conflict/unavailable must HOLD.
            ({"task": "DEMAND_DISABLED", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED"},
             "HOLD", "DEMAND_DISABLED_JOURNAL_COMPLETE_D5_ENABLED"),
            ({"task": "DEMAND_NOT_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED"},
             "HOLD", "DEMAND_NOT_READY_JOURNAL_COMPLETE_D5_ENABLED"),
            ({"task": "DEMAND_RUNTIME_BAD", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED"},
             "HOLD", "DEMAND_RUNTIME_BAD_JOURNAL_COMPLETE_D5_ENABLED"),
            ({"task": "LEGACY_PT1M_DISABLED", "journal": "FRESH", "d5": "ENABLED_ATTESTED"},
             "HOLD", "LEGACY_PT1M_DISABLED_JOURNAL_FRESH_D5_ENABLED"),
            ({"task": "LEGACY_PT1M_NOT_READY", "journal": "FRESH", "d5": "ENABLED_ATTESTED"},
             "HOLD", "LEGACY_PT1M_NOT_READY_JOURNAL_FRESH_D5_ENABLED"),
            ({"task": "ABSENT", "journal": "FRESH", "d5": "ENABLED_ATTESTED"},
             "HOLD", "TASK_ABSENT_JOURNAL_FRESH_D5_ENABLED"),
            ({"task": "MULTIPLE_CANDIDATES", "journal": "FRESH", "d5": "ENABLED_ATTESTED"},
             "HOLD", "TASK_MULTIPLE_JOURNAL_FRESH_D5_ENABLED"),
            ({"task": "CONFLICT", "journal": "FRESH", "d5": "ENABLED_ATTESTED"},
             "HOLD", "TASK_CONFLICT_JOURNAL_FRESH_D5_ENABLED"),
            ({"task": "UNAVAILABLE", "journal": "UNVERIFIED", "d5": "UNVERIFIED"},
             "HOLD", "TASK_UNAVAILABLE_JOURNAL_UNVERIFIED_D5_UNVERIFIED"),
            ({"error": "WINDOWS_OWNER_CONTEXT_UNVERIFIED"},
             "HOLD", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"),
            ({"task": "PRIVATE", "journal": "FRESH", "d5": "ABSENT"},
             "HOLD", "UNKNOWN"),
            ("PRIVATE", "HOLD", "UNKNOWN"),
        )
        for reply, expected_status, expected_code in cases:
            with self.subTest(reply=reply):
                self.reconcile.reset_mock()
                self.reconcile.return_value = reply
                receipt = self.invoke_probe()
                self.assertEqual((receipt["status"], receipt["code"]), (expected_status, expected_code))
                self.assertIn(receipt["code"], hostops._CLEAN_RUNTIME_PROBE_CODES)
                self.assertRegex(receipt["code"], r"^[A-Z0-9_]{2,96}$")
                self.reconcile.assert_called_once_with(self.owner, self.target, self.candidates, inspect_reset=True)

        self.reconcile.return_value = {"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED"}
        self.session.side_effect = (7, 7, 8)
        receipt = self.invoke_probe()
        self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"))
        self.task.assert_not_called()
        self.record.assert_not_called()
        self.inventory.assert_not_called()
        self.probe.assert_not_called()

    def test_runtime_probe_distinguishes_conflict_and_d5_unverified_leaf_reasons(self):
        self.assertEqual(set(hostops._CLEAN_RECONCILE_TASK_MAP), set(self.acq._CLEAN_RECONCILE_TASK_VALUES))
        self.assertEqual(set(hostops._CLEAN_RECONCILE_TASK_MAP.values()), set(hostops._CLEAN_RUNTIME_TASK_CODES))
        self.assertEqual(set(hostops._CLEAN_RECONCILE_JOURNAL_MAP), set(self.acq._CLEAN_RECONCILE_JOURNAL_VALUES))
        self.assertEqual(set(hostops._CLEAN_RECONCILE_JOURNAL_MAP.values()), set(hostops._CLEAN_RUNTIME_JOURNAL_CODES))
        self.assertEqual(set(hostops._CLEAN_RECONCILE_D5_MAP), set(self.acq._CLEAN_RECONCILE_D5_VALUES))
        self.assertEqual(set(hostops._CLEAN_RECONCILE_D5_MAP.values()), set(hostops._CLEAN_RUNTIME_D5_CODES))
        for code in hostops._CLEAN_RUNTIME_PROBE_CODES:
            self.assertRegex(code, r"^[A-Z0-9_]{2,96}$")
        for forbidden in ("TASK_CONFLICT", "TASK_FOREIGN", "D5_ABSENT", "D5_UNVERIFIED"):
            self.assertFalse(any(forbidden in code for code in hostops._CLEAN_RUNTIME_PROBE_OBSERVED_CODES))

        expected_keys = {
            "status", "code", "operation", "cdp_port", "source_sha",
            "exact_chat_verified", "wake_sent", "arbitrary_shell_enabled", "remote_shell_enabled",
        }
        cases = (
            (set(), {"task": "CONFLICT_LEGACY_ARGS", "journal": "FRESH", "d5": "UNVERIFIED_EXE"},
             "TASK_CONFLICT_PT1M_ARGS_JOURNAL_FRESH_D5_UNVERIFIED_EXE"),
            ({"AutostartPending"}, {"task": "CONFLICT_LEGACY_ARGS", "journal": "FRESH", "d5": "UNVERIFIED_EXE"},
             "AUTOSTART_PENDING_TASK_CONFLICT_PT1M_ARGS_JOURNAL_FRESH_D5_UNVERIFIED_EXE"),
            ({"AutostartPending"}, {"task": "CONFLICT_DEMAND_PWSH_PATH", "journal": "COMPLETE", "d5": "UNVERIFIED_SCRIPT"},
             "AUTOSTART_PENDING_TASK_CONFLICT_DEMAND_PWSH_PATH_JOURNAL_MISMATCH_D5_UNVERIFIED_SCRIPT"),
            (set(), {"task": "CONFLICT_BASE_OWNER", "journal": "FRESH", "d5": "UNVERIFIED_ACL"},
             "TASK_CONFLICT_OWNER_JOURNAL_FRESH_D5_UNVERIFIED_ACL"),
            (set(), {"task": "CONFLICT_BASE_SETTINGS", "journal": "ROLLBACK_ONLY", "d5": "UNVERIFIED_CUSTODY"},
             "TASK_CONFLICT_SETTINGS_ROLLBACK_ONLY_D5_UNVERIFIED_CUSTODY"),
            (set(), {"task": "CONFLICT_LEGACY_PATH", "journal": "FRESH", "d5": "UNVERIFIED_PRINCIPAL"},
             "TASK_CONFLICT_PT1M_PATH_JOURNAL_FRESH_D5_UNVERIFIED_PRINCIPAL"),
            (set(), {"task": "CONFLICT_LEGACY_WORKDIR", "journal": "FRESH", "d5": "UNVERIFIED_ACTION"},
             "TASK_CONFLICT_PT1M_WORKDIR_JOURNAL_FRESH_D5_UNVERIFIED_ACTION"),
            (set(), {"task": "FOREIGN_CANDIDATE", "journal": "FRESH", "d5": "UNVERIFIED_MOVED"},
             "TASK_FOREIGN_JOURNAL_FRESH_D5_UNVERIFIED_MOVED"),
            (set(), {"task": "CONFLICT_TRIGGER_COUNT", "journal": "FRESH", "d5": "UNVERIFIED_MULTIPLE"},
             "TASK_CONFLICT_TRIGGERS_JOURNAL_FRESH_D5_UNVERIFIED_MULTIPLE"),
            (set(), {"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "UNVERIFIED_TRIGGER"},
             "DEMAND_READY_JOURNAL_COMPLETE_D5_UNVERIFIED_TRIGGER"),
            (set(), {"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "UNVERIFIED_STATE"},
             "DEMAND_READY_JOURNAL_COMPLETE_D5_UNVERIFIED_STATE"),
            (set(), {"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "UNVERIFIED_BASE"},
             "DEMAND_READY_JOURNAL_COMPLETE_D5_UNVERIFIED_BASE"),
        )
        for pending_set, reply, expected_code in cases:
            with self.subTest(pending=sorted(pending_set), reply=reply):
                self.pending.clear()
                self.pending.update(pending_set)
                self.launch_pending.return_value = False
                self.reconcile.reset_mock()
                self.reconcile.return_value = reply
                receipt = self.invoke_probe()
                self.assertEqual(set(receipt), expected_keys)
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", expected_code))
                self.assertIn(receipt["code"], hostops._CLEAN_RUNTIME_PROBE_CODES)
                self.assertRegex(receipt["code"], r"^[A-Z0-9_]{2,96}$")
                self.assertEqual(self.pending, pending_set)
                self.reconcile.assert_called_once_with(self.owner, self.target, self.candidates, inspect_reset=True)

        self.pending.clear()
        self.pending.add("AutostartPending")
        for state in ("RESET_ABSENT", "RESET_INCOMPLETE_IMAGE_MATCH", "RESET_COMPLETE_IMAGE_DRIFT", "RESET_UNVERIFIED"):
            with self.subTest(reset=state):
                self.reconcile.return_value = {
                    "task": "CONFLICT_BASE_ACL", "journal": f"FRESH+{state}", "d5": "UNVERIFIED_EXE_PATH",
                }
                receipt = self.invoke_probe()
                self.assertEqual(set(receipt), expected_keys)
                self.assertEqual((receipt["status"], receipt["code"]), (
                    "HOLD", f"AUTOSTART_PENDING_TASK_CONFLICT_ACL_JOURNAL_FRESH_D5_UNVERIFIED_EXE_PATH+{state}",
                ))
                self.assertEqual(self.pending, {"AutostartPending"})
        self.pending.clear()
        self.reconcile.return_value = {
            "task": "DEMAND_READY", "journal": "FRESH+RESET_COMPLETE_IMAGE_DRIFT", "d5": "UNVERIFIED_EXE_PATH",
        }
        receipt = self.invoke_probe()
        self.assertEqual((receipt["status"], receipt["code"]), (
            "HOLD", "DEMAND_READY_JOURNAL_FRESH_D5_UNVERIFIED_EXE_PATH+RESET_COMPLETE_IMAGE_DRIFT",
        ))
        self.assertFalse(self.pending)
        for journal, status, suffix in (
            ("COMPLETE+RESET_ABSENT", "OBSERVED", ""),
            ("COMPLETE+RESET_COMPLETE_IMAGE_MATCH_MARKER_DRIFT", "HOLD", "+RESET_COMPLETE_IMAGE_MATCH_MARKER_DRIFT"),
        ):
            with self.subTest(journal=journal):
                self.reconcile.return_value = {"task": "DEMAND_READY", "journal": journal, "d5": "ENABLED_ATTESTED"}
                receipt = self.invoke_probe()
                self.assertEqual((receipt["status"], receipt["code"]), (status, f"DEMAND_READY_JOURNAL_COMPLETE_D5_ENABLED{suffix}"))
        self.task.assert_not_called()
        self.record.assert_not_called()
        self.inventory.assert_not_called()
        self.probe.assert_not_called()

    def test_runtime_probe_separates_pending_markers_and_reconciled_states_read_only(self):
        expected_keys = {
            "status", "code", "operation", "cdp_port", "source_sha",
            "exact_chat_verified", "wake_sent", "arbitrary_shell_enabled", "remote_shell_enabled",
        }
        reconcile_cases = (
            ({"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED"},
             None, "DEMAND_READY_JOURNAL_COMPLETE_D5_ENABLED"),
            ({"task": "LEGACY_PT1M_READY", "journal": "ROLLBACK_ONLY", "d5": "DISABLED_ATTESTED"},
             None, "LEGACY_PT1M_READY_ROLLBACK_ONLY_D5_DISABLED"),
            ({"task": "ABSENT", "journal": "FRESH", "d5": "ABSENT"},
             None, "TASK_ABSENT_JOURNAL_FRESH_D5_ABSENT"),
            ({"task": "CONFLICT", "journal": "COMPLETE_ONLY", "d5": "UNVERIFIED"},
             None, "TASK_CONFLICT_COMPLETE_ONLY_D5_UNVERIFIED"),
            ("PRIVATE task reply", None, "TASK_UNAVAILABLE_JOURNAL_UNVERIFIED_D5_UNVERIFIED"),
            (None, OSError("PRIVATE Schedule.Service error"), "TASK_UNAVAILABLE_JOURNAL_UNVERIFIED_D5_UNVERIFIED"),
            (None, self.acq._Clean9444Hold("PRIVATE task hold"), "TASK_UNAVAILABLE_JOURNAL_UNVERIFIED_D5_UNVERIFIED"),
        )
        marker_cases = (
            ("autostart_only", {"AutostartPending"}, False, "AUTOSTART_PENDING"),
            ("launch_only", set(), True, "LAUNCH_PENDING"),
            ("both_markers", {"AutostartPending"}, True, "BOTH_PENDING"),
        )
        for label, autostart_set, launch_value, prefix in marker_cases:
            for reply, error, suffix in reconcile_cases:
                with self.subTest(marker=label, reply=reply, error=type(error).__name__ if error else None):
                    self.pending.clear()
                    self.pending.update(autostart_set)
                    self.launch_pending.return_value = launch_value
                    self.reconcile.reset_mock()
                    self.reconcile.side_effect = error
                    self.reconcile.return_value = reply
                    receipt = self.invoke_probe()
                    expected_code = f"{prefix}_{suffix}"
                    self.assertEqual(set(receipt), expected_keys)
                    self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", expected_code))
                    self.assertIn(receipt["code"], hostops._CLEAN_RUNTIME_PROBE_CODES)
                    self.assertRegex(receipt["code"], r"^[A-Z0-9_]{2,96}$")
                    self.assertEqual(receipt["cdp_port"], 9444)
                    self.assertEqual(receipt["source_sha"], self.sha)
                    self.assertFalse(receipt["exact_chat_verified"])
                    self.assertFalse(receipt["wake_sent"])
                    self.assertFalse(receipt["arbitrary_shell_enabled"])
                    self.assertFalse(receipt["remote_shell_enabled"])
                    self.reconcile.assert_called_once_with(self.owner, self.target, self.candidates, inspect_reset=True)
                    # Read-only guarantee: markers stay intact and WRITE still HOLDs.
                    self.assertEqual(self.pending, autostart_set)
        self.pending.clear()
        self.pending.add("AutostartPending")
        self.launch_pending.return_value = False
        self.reconcile.side_effect = None
        self.task.return_value = "ALREADY_ENROLLED"
        self.assertEqual(self.invoke()["code"], "UNKNOWN_EFFECT")
        self.record.assert_not_called()
        self.inventory.assert_not_called()
        self.probe.assert_not_called()

    def test_runtime_probe_handles_marker_read_failures_target_errors_and_state_changes(self):
        # Marker read failure still observes task/journal/D5 read-only and HOLDs.
        for reply, expected in (
            ({"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED"},
             "MARKER_UNVERIFIED_DEMAND_READY_JOURNAL_COMPLETE_D5_ENABLED"),
            ({"task": "ABSENT", "journal": "FRESH", "d5": "ABSENT"},
             "MARKER_UNVERIFIED_TASK_ABSENT_JOURNAL_FRESH_D5_ABSENT"),
            ({"task": "CONFLICT", "journal": "ROLLBACK_ONLY", "d5": "UNVERIFIED"},
             "MARKER_UNVERIFIED_TASK_CONFLICT_ROLLBACK_ONLY_D5_UNVERIFIED"),
            ({"task": "UNAVAILABLE", "journal": "UNVERIFIED", "d5": "UNVERIFIED"},
             "MARKER_UNVERIFIED_TASK_UNAVAILABLE_JOURNAL_UNVERIFIED_D5_UNVERIFIED"),
        ):
            with self.subTest(reply=reply), patch.object(
                self.acq, "_clean_pending", side_effect=PermissionError("PRIVATE HKCU\\Software\\AI-Commerce")
            ):
                self.reconcile.reset_mock()
                self.reconcile.return_value = reply
                receipt = self.invoke_probe()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", expected))
                self.assertIn(receipt["code"], hostops._CLEAN_RUNTIME_PROBE_CODES)
                self.assertNotIn("HKCU", json.dumps(receipt))
                self.reconcile.assert_called_once_with(self.owner, self.target, self.candidates, inspect_reset=True)

        # Pending marker with target/profile unavailable skips task read and preserves marker visibility.
        self.pending.add("AutostartPending")
        for exc, expected in (
            (self.acq._Clean9444Hold("PROFILE_UNAVAILABLE"), "AUTOSTART_PENDING_PROFILE_UNAVAILABLE"),
            (self.acq._Clean9444Hold("CHROME_PATH_INVALID"), "AUTOSTART_PENDING_TARGET_UNAVAILABLE"),
            (OSError("PRIVATE profile path"), "AUTOSTART_PENDING_TARGET_UNAVAILABLE"),
        ):
            with self.subTest(expected=expected):
                self.reconcile.reset_mock()
                self.target_read.side_effect = exc
                receipt = self.invoke_probe()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", expected))
                self.reconcile.assert_not_called()
        self.target_read.side_effect = None

        # Wrong session overrides pending markers before and after task read.
        self.reconcile.return_value = {"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED"}
        for session_seq in ((0,), (7, 8), (7, 7, 8)):
            with self.subTest(session_seq=session_seq):
                self.session.side_effect = session_seq
                receipt = self.invoke_probe()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"))
        self.session.side_effect = None
        self.session.return_value = 7
        self.reconcile.return_value = {"error": "WINDOWS_OWNER_CONTEXT_UNVERIFIED"}
        receipt = self.invoke_probe()
        self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"))

        # Concurrent marker transition during probe HOLDs and never reports OBSERVED.
        self.pending.clear()
        self.reconcile.return_value = {"task": "DEMAND_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED"}
        for seq in ((False, True), (True, False)):
            with self.subTest(seq=seq), patch.object(self.acq, "_clean_pending", side_effect=seq):
                receipt = self.invoke_probe()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "PENDING_STATE_CHANGED"))
        self.task.assert_not_called()
        self.record.assert_not_called()
        self.inventory.assert_not_called()
        self.probe.assert_not_called()

    def test_runtime_probe_maps_native_exceptions_to_closed_sanitized_codes(self):
        private_detail = (
            f"PRIVATE {self.local} {self.sid} HKCU\\Software\\AI-Commerce\\WakeHub-9444-Clean "
            "https://chatgpt.com/c/secret-chat-id credential=secret-token --user-data-dir=C:\\secret"
        )
        cases = (
            (ImportError(private_detail), "PROBE_EXCEPTION_IMPORT"),
            (PermissionError(private_detail), "PROBE_EXCEPTION_PERMISSION"),
            (subprocess.TimeoutExpired(["powershell.exe", private_detail], 15), "PROBE_EXCEPTION_TIMEOUT"),
            (OSError(private_detail), "PROBE_EXCEPTION_OS"),
            (ValueError(private_detail), "PROBE_EXCEPTION_DATA"),
            (TypeError(private_detail), "PROBE_EXCEPTION_DATA"),
            (KeyError(private_detail), "PROBE_EXCEPTION_DATA"),
            (AttributeError(private_detail), "PROBE_EXCEPTION_DATA"),
            (RuntimeError(private_detail), "PROBE_EXCEPTION_RUNTIME"),
            (LookupError(private_detail), "PROBE_EXCEPTION_OTHER"),
        )
        for error, expected in cases:
            with self.subTest(error=type(error).__name__), \
                    patch.object(hostops, "_observe_clean_runtime", side_effect=error):
                receipt = self.invoke_probe()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", expected))
                self.assertIn(receipt["code"], hostops._CLEAN_RUNTIME_PROBE_CODES)
                self.assertRegex(receipt["code"], r"^[A-Z0-9_]{2,96}$")
                raw = json.dumps(receipt)
                for secret in ("PRIVATE", "HKCU", "WakeHub", "chatgpt.com", "secret-chat-id",
                               "credential", "secret-token", "--user-data-dir", self.sid, str(self.local)):
                    self.assertNotIn(secret, raw)
        # Non-allowlisted return value from _observe_clean_runtime fails closed to HOLD/UNKNOWN.
        for code in (private_detail, f"DEMAND_READY_JOURNAL_FRESH_D5_ENABLED+{private_detail}", "UNKNOWN+RESET_COMPLETE"):
            with self.subTest(code=code), patch.object(hostops, "_observe_clean_runtime", return_value=code):
                receipt = self.invoke_probe()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "UNKNOWN"))
                self.assertNotIn("PRIVATE", json.dumps(receipt))
        self.task.assert_not_called()
        self.record.assert_not_called()
        self.inventory.assert_not_called()
        self.probe.assert_not_called()

    def test_runtime_probe_reports_unavailable_profile_before_task_read(self):
        for code, expected in (
            ("PROFILE_UNAVAILABLE", "PROFILE_UNAVAILABLE"),
            ("PRIVATE path and SID", "TARGET_READ_UNVERIFIED"),
        ):
            with self.subTest(code=code):
                self.target_read.side_effect = self.acq._Clean9444Hold(code)
                receipt = self.invoke_probe()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", expected))
                self.target_read.assert_called_with(self.owner)
        self.reconcile.assert_not_called()
        self.task.assert_not_called()
        self.inventory.assert_not_called()
        self.record.assert_not_called()

    def test_exact_grant_and_parameters_required_before_any_native_call(self):
        read = event("read", self.op, {})
        with self.assertRaisesRegex(hostops.Denied, "READ_OPERATION_DENIED"):
            hostops.parse_event(read, "read")
        request = hostops.parse_event(self.event, "write")
        self.assertEqual(hostops.perform(request)["code"], "PROTECTED_HOSTOPS_ONLY")
        for payload, expected in (
            (event("write", self.op, {}, comment="APPROVE WRITE #17 "), "EXACT_WRITE_APPROVAL_REQUIRED"),
            (event("write", self.op, {"port": 9444}), "INVALID_PARAMETERS"),
            (event("write", self.op, None), "INVALID_REQUEST"),
        ):
            self.assertEqual(self.invoke(payload)["code"], expected)
        for section in ("issue", "comment", "sender"):
            payload = copy.deepcopy(self.event)
            user = payload[section] if section == "sender" else payload[section]["user"]
            user["login"] = "another-account"
            self.assertEqual(self.invoke(payload)["status"], "BLOCKED")
        self.session.assert_not_called()
        self.task.assert_not_called()

    def test_source_executor_and_unprotected_or_replayed_events_have_no_effect(self):
        for name, value in (("RUNNER_NAME", "AI-COMMERCE-EF02-01"), ("GITHUB_EVENT_NAME", "pull_request"),
                            ("GITHUB_RUN_ATTEMPT", "2"), ("GITHUB_WORKFLOW_SHA", "b" * 40),
                            ("AI_COMMERCE_GIT_GUARD_ACTIVE", "1")):
            with patch.dict(self.env, {name: value}):
                self.assertEqual(self.invoke()["code"], "PROTECTED_HOSTOPS_ONLY")
        self.session.assert_not_called()
        self.task.assert_not_called()

    def test_session_owner_profile_and_custody_fail_before_task_access(self):
        with patch.object(self.acq, "_interactive_session", return_value=0):
            self.assertEqual(self.invoke()["code"], "ENROLLMENT_IDENTITY_UNPROVEN")
        for owner, name, error, expected in (
            (self.acq, "_interactive_session", self.acq.AcquisitionBlocked, "ELEVATED_CHROME_DISALLOWED"),
            (self.acq, "_interactive_session", self.acq.AcquisitionBlocked, "WINDOWS_INTERACTIVE_REQUIRED"),
            (hostops, "_persistent_clean_source", hostops.Denied, "LOCAL_MAIN_SYNC_REQUIRED"),
            (self.acq, "_clean_target", self.acq._Clean9444Hold, "PROFILE_UNAVAILABLE"),
            (self.acq, "_clean_inventory", self.acq._Clean9444Hold, "FOREIGN_PORT_OWNER"),
            (self.acq, "_clean_inventory", self.acq._Clean9444Hold, "BROWSER_OWNERSHIP_UNPROVEN"),
        ):
            with patch.object(owner, name, side_effect=error(expected)):
                self.assertEqual(self.invoke()["code"], expected)
        self.task.assert_not_called()
        self.record.assert_not_called()
        self.probe.assert_not_called()

    def test_pending_already_conflict_and_unavailable_are_no_op(self):
        for code, expected in (("ALREADY_ENROLLED", "INSTALLED_BUT_NOT_RUNNING"),
                               ("AUTOSTART_CONFLICT", "AUTOSTART_CONFLICT"),
                               ("AUTOSTART_RUNTIME_UNAVAILABLE", "AUTOSTART_RUNTIME_UNAVAILABLE"),
                               ("PRIVATE path and SID", "AUTOSTART_RUNTIME_UNAVAILABLE")):
            self.task.return_value = code
            self.task.reset_mock()
            self.assertEqual(self.invoke()["code"], expected)
            self.task.assert_called_once_with(self.owner, self.target, self.candidates, install=False)
        self.pending.add("AutostartPending")
        self.task.reset_mock()
        self.assertEqual(self.invoke()["code"], "UNKNOWN_EFFECT")
        self.task.assert_not_called()
        self.record.assert_not_called()

    def test_existing_browser_prevents_first_task_registration(self):
        self.task.return_value = "AUTOSTART_NOT_ENROLLED"
        self.inventory.return_value = ("OWNED", (5, self.target.executable, "created", "PRIVATE"))
        self.assertEqual(self.invoke()["code"], "PROFILE_IN_USE")
        self.task.assert_called_once_with(self.owner, self.target, self.candidates, install=False)
        self.record.assert_not_called()
        self.probe.assert_not_called()

    def test_create_then_independent_readback_leaves_chrome_idle(self):
        directory = self.local / "AI-Commerce" / self.acq._CLEAN_9444_PROFILE
        (directory / "Default").mkdir(parents=True)
        executable = self.local / "Google" / "Chrome" / "Application" / "chrome.exe"
        executable.parent.mkdir(parents=True)
        executable.touch()
        self.target = self.acq._ChromeTarget(executable.resolve(), directory, "Default", "http://127.0.0.1:9444", 9444)
        self.candidates = (self.target.executable,)
        self.mock(self.acq, "_native_known_folder", return_value=self.local / "Program Files")
        self.target_read.side_effect = self.real_target
        windows_acl = self.mock(self.handoff, "_windows_acl", return_value=("S-1-5-18", (("allow", self.sid),)))
        private_id = self.mock(self.handoff, "_private_identity", return_value="S-1-5-18")
        self.reconcile.return_value = {"task": "ABSENT", "journal": "FRESH", "d5": "ENABLED_ATTESTED"}
        receipt = self.invoke_probe()
        self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "TASK_ABSENT_JOURNAL_FRESH_D5_ENABLED"))
        self.reconcile.assert_called_once_with(self.owner, self.target, self.candidates, inspect_reset=True)
        self.task.assert_not_called()

        responses = iter(("AUTOSTART_NOT_ENROLLED", "ENROLLED", "ALREADY_ENROLLED"))

        def scheduler(owner, target, candidates, *, install, start=False):
            self.assertEqual((owner, target, candidates), (self.owner, self.target, self.candidates))
            self.assertFalse(start)
            self.assertEqual(self.slot, self.task.call_count != 1)
            return next(responses)

        self.task.side_effect = scheduler
        with patch.object(hostops.time, "sleep") as wait:
            receipt = self.invoke()
        wait.assert_not_called()
        self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "INSTALLED_BUT_NOT_RUNNING"))
        self.assertIs(receipt["devtools_protocol_ok"], False)
        for key in ("exact_chat_verified", "wake_sent", "arbitrary_shell_enabled"):
            self.assertIs(receipt[key], False)
        self.assertEqual(self.task.call_args_list, [
            call(self.owner, self.target, self.candidates, install=False),
            call(self.owner, self.target, self.candidates, install=True),
            call(self.owner, self.target, self.candidates, install=False),
        ])
        self.probe.assert_not_called()
        self.assertFalse(self.pending)
        windows_acl.assert_not_called()
        private_id.assert_not_called()

    def test_uncertain_registration_persists_and_never_replays(self):
        for responses in (("AUTOSTART_NOT_ENROLLED", "UNKNOWN_EFFECT"),
                          ("AUTOSTART_NOT_ENROLLED", "ENROLLED", "AUTOSTART_CONFLICT")):
            self.pending.clear()
            self.task.reset_mock()
            self.task.side_effect = responses
            self.assertEqual(self.invoke()["code"], "UNKNOWN_EFFECT")
            self.assertEqual(self.task.call_count, len(responses))
            self.assertEqual(self.pending, {"AutostartPending"})
            self.assertEqual(self.invoke()["code"], "UNKNOWN_EFFECT")
            self.assertEqual(self.task.call_count, len(responses))
        self.probe.assert_not_called()

    def test_migration_uses_only_the_protected_owner_write_and_leaves_browser_untouched(self):
        op = "migrate_clean_9444_demand_task"
        request = event("write", op, {})
        self.assertEqual(hostops.perform(hostops.parse_event(request, "write"))["code"],
                         "PROTECTED_HOSTOPS_ONLY")
        for payload, expected in (
            (event("write", op, {"command": "PRIVATE"}), "INVALID_PARAMETERS"),
            (event("write", op, {}, comment="APPROVE WRITE #17 "), "EXACT_WRITE_APPROVAL_REQUIRED"),
        ):
            self.assertEqual(self.invoke(payload)["code"], expected)
        with patch.dict(self.env, GITHUB_RUN_ATTEMPT="2"):
            self.assertEqual(self.invoke(request)["code"], "PROTECTED_HOSTOPS_ONLY")
        self.task.assert_not_called()

        def scheduler(owner, target, candidates, *, install, migrate):
            self.assertTrue(self.slot)
            self.assertEqual((owner, target, candidates), (self.owner, self.target, self.candidates))
            self.assertFalse(install)
            self.assertTrue(migrate)
            return "DEMAND_MIGRATED"

        self.task.side_effect = scheduler
        with patch.dict(self.env, GITHUB_WORKFLOW_SHA=""):
            receipt = self.invoke(request)
        self.assertEqual((receipt["operation"], receipt["code"], receipt["status"]),
                         (op, "DEMAND_MIGRATED", "OBSERVED"))
        self.assertNotIn("devtools_protocol_ok", receipt)
        self.task.assert_called_once()
        self.source.assert_called_once_with(self.acq, self.sha, allow_untracked_outside_src=False)
        self.inventory.assert_not_called()
        self.probe.assert_not_called()
        self.record.assert_not_called()

    def test_migration_projects_ambiguity_replay_and_unknown_effect_without_retry(self):
        request = event("write", "migrate_clean_9444_demand_task", {})
        for code in ("AUTOSTART_CONFLICT", "TASK_MIGRATION_AMBIGUOUS", "TASK_MIGRATION_NOT_READY",
                     "TASK_MIGRATION_REPLAY", "UNKNOWN_EFFECT", "PRIVATE native details"):
            with self.subTest(code=code):
                self.task.reset_mock()
                self.task.return_value = code
                receipt = self.invoke(request)
                self.assertEqual(receipt["status"], "HOLD")
                self.assertEqual(receipt["code"], "UNKNOWN_EFFECT" if code.startswith("PRIVATE") else code)
                self.task.assert_called_once_with(self.owner, self.target, self.candidates,
                                                  install=False, migrate=True)
        self.inventory.assert_not_called()
        self.probe.assert_not_called()

    def test_reset_write_requires_fixed_operation_and_exact_owner_comment(self):
        op = "reset_clean_9444_tasks"
        approved = event("write", op, {})
        request = hostops.parse_event(approved, "write")
        self.assertEqual(request, {"issue_number": 17, "operation": op, "parameters": {}})
        self.assertEqual(hostops.perform(request)["code"], "PROTECTED_HOSTOPS_ONLY")
        for payload, mode, expected in (
            (event("read", op, {}), "read", "READ_OPERATION_DENIED"),
            (event("write", "reset_clean_9444_tasks_other", {}), "write", "WRITE_SCOPE_DENIED"),
            (event("write", op, {"task": "arbitrary"}), "write", "INVALID_PARAMETERS"),
            (event("write", op, {}, comment="APPROVE WRITE #18"), "write", "EXACT_WRITE_APPROVAL_REQUIRED"),
            ({**approved, "action": "edited"}, "write", "WRITE_EVENT_DENIED"),
        ):
            with self.subTest(expected=expected), self.assertRaisesRegex(hostops.Denied, f"^{expected}$"):
                hostops.parse_event(payload, mode)
        for section, expected in (
            ("issue", "ISSUE_OWNER_OR_STATE_DENIED"),
            ("sender", "NON_OWNER_EVENT"),
            ("comment", "EXACT_WRITE_APPROVAL_REQUIRED"),
        ):
            payload = copy.deepcopy(approved)
            actor = payload[section] if section == "sender" else payload[section]["user"]
            actor["login"] = "another-account"
            with self.subTest(section=section), self.assertRaisesRegex(hostops.Denied, f"^{expected}$"):
                hostops.parse_event(payload, "write")
        self.task.assert_not_called()

    def test_reset_dispatches_once_and_projects_only_verified_reset_success(self):
        op = "reset_clean_9444_tasks"
        approved = event("write", op, {})
        with patch.object(hostops, "_install_protected_clean_autostart") as install:
            for reply, code, status in (
                ("TASK_RESET_VERIFIED", "TASK_RESET_VERIFIED", "OBSERVED"),
                ("TASK_RESET_ALREADY_READY", "TASK_RESET_ALREADY_READY", "OBSERVED"),
                ("AUTOSTART_CONFLICT", "AUTOSTART_CONFLICT", "HOLD"),
                ("TASK_RESET_NOT_READY", "TASK_RESET_NOT_READY", "HOLD"),
                ("TASK_RESET_DRIFT", "TASK_RESET_DRIFT", "HOLD"),
                ("TASK_RESET_D5_UNVERIFIED", "TASK_RESET_D5_UNVERIFIED", "HOLD"),
                ("PRIVATE result", "UNKNOWN_EFFECT", "HOLD"),
                ("DEMAND_MIGRATED", "UNKNOWN_EFFECT", "HOLD"),
                ("UNKNOWN_EFFECT", "UNKNOWN_EFFECT", "HOLD"),
            ):
                with self.subTest(reply=reply):
                    self.source.reset_mock()
                    self.task.reset_mock()
                    self.task.return_value = reply
                    receipt = self.invoke(approved)
                    self.assertEqual((receipt["operation"], receipt["code"], receipt["status"]), (op, code, status))
                    self.assertEqual(receipt["cdp_port"], 9444)
                    self.assertEqual(receipt["approval_channel"], "OWNER_GITHUB_COMMENT")
                    self.assertEqual(receipt["source_sha"], self.sha)
                    self.assertFalse(receipt["wake_sent"])
                    self.source.assert_called_once_with(self.acq, self.sha, allow_untracked_outside_src=True)
                    self.task.assert_called_once_with(self.owner, self.target, self.candidates,
                                                      install=False, reset=True)
        install.assert_not_called()
        self.inventory.assert_not_called()
        self.record.assert_not_called()
        self.probe.assert_not_called()

    def _clean_source_fixture(self):
        root = self.local / "persistent"
        (root / ".git").mkdir(parents=True, exist_ok=True)
        workflow = Path(self.env["GITHUB_WORKSPACE"])
        source, peer = (checkout / hostops._ACQUISITION_SOURCE for checkout in (root, workflow))
        for path in (source, peer):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"same reviewed source")
        git = {
            ("rev-parse", "--show-toplevel"): str(root),
            ("rev-parse", "--abbrev-ref", "HEAD"): "main",
            ("config", "--get", "remote.origin.url"): "https://github.com/trung-via/ai-commerce.git",
            ("rev-parse", "HEAD", "refs/remotes/origin/main"): f"{self.sha}\n{self.sha}\n",
            ("status", "--porcelain=v1", "--untracked-files=all"): "",
            ("status", "--porcelain=v1", "--untracked-files=no"): "",
            ("status", "--porcelain=v1", "--untracked-files=all", "--", "src"): "",
            ("ls-files", "-v", "-z", "--", "src"): "H " + hostops._ACQUISITION_SOURCE.as_posix() + "\0",
        }
        return root, workflow, source, peer, git

    def test_persistent_source_refuses_stale_dirty_reparse_and_byte_mismatch(self):
        root, workflow, source, peer, git = self._clean_source_fixture()
        real_source = self.real_source
        self.source.side_effect = real_source
        reset_request = event("write", "reset_clean_9444_tasks", {})
        all_status = ("status", "--porcelain=v1", "--untracked-files=all")
        tracked_status = ("status", "--porcelain=v1", "--untracked-files=no")
        src_status = (*all_status, "--", "src")
        sha_pins = ("rev-parse", "HEAD", "refs/remotes/origin/main")
        src_drift = f" M {hostops._ACQUISITION_SOURCE.as_posix()}"

        def assert_custody_rejected(code):
            with self.assertRaisesRegex(hostops.Denied, f"^{code}$"):
                real_source(self.acq, self.sha)
            receipt = self.invoke(reset_request)
            self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", code))
            self.target_read.assert_not_called()
            self.task.assert_not_called()

        with patch.dict(hostops.ROOTS, workspace=root), \
                patch.object(hostops, "__file__", workflow / "src/ai_commerce/hostops_v3/personal.py"), \
                patch.object(self.acq, "__file__", peer), \
                patch.object(self.handoff, "_private_identity", side_effect=AssertionError("no public ACL check")), \
                patch.object(self.handoff, "_windows_acl", side_effect=AssertionError("no public ACL check")), \
                patch.object(hostops, "_git", side_effect=lambda *args: git[args]):
            self.assertEqual(real_source(self.acq, self.sha), source)
            # Benign setuptools editable metadata under src/ is allowed only with fixed non-code names.
            egg = root / "src" / "ai_commerce.egg-info"
            egg.mkdir()
            (egg / "PKG-INFO").write_bytes(b"Metadata-Version: 2.1\n")
            self.assertEqual(real_source(self.acq, self.sha), source)
            (egg / "evil.py").write_bytes(b"print('untracked')")
            assert_custody_rejected("SOURCE_UNTRACKED_FILE")
            (egg / "evil.py").unlink()
            other_sha = "b" * 40
            for overrides, expected in (
                ({("rev-parse", "--abbrev-ref", "HEAD"): "other"}, "LOCAL_MAIN_SYNC_REQUIRED"),
                ({("config", "--get", "remote.origin.url"): "https://evil.invalid/repo.git"},
                 "LOCAL_MAIN_SYNC_REQUIRED"),
                ({sha_pins: f"{other_sha}\n{self.sha}\n"}, "LOCAL_MAIN_SYNC_REQUIRED"),
                ({sha_pins: f"{self.sha}\n{other_sha}\n"}, "LOCAL_MAIN_SYNC_REQUIRED"),
                ({all_status: " M README.md", tracked_status: " M README.md"}, "LOCAL_MAIN_SYNC_REQUIRED"),
                ({all_status: src_drift, tracked_status: src_drift, src_status: src_drift},
                 "LOCAL_MAIN_SYNC_REQUIRED"),
                ({all_status: "?? src/evil.py", src_status: "?? src/evil.py"}, "SOURCE_UNTRACKED_FILE"),
                ({("ls-files", "-v", "-z", "--", "src"): "h " + hostops._ACQUISITION_SOURCE.as_posix() + "\0"},
                 "SOURCE_INDEX_UNVERIFIED"),
            ):
                with self.subTest(overrides=overrides), patch.dict(git, overrides):
                    assert_custody_rejected(expected)
            untracked_py = source.with_name("untracked.py")
            untracked_py.write_bytes(b"untracked executable source")
            assert_custody_rejected("SOURCE_UNTRACKED_FILE")
            untracked_py.unlink()
            with patch.object(hostops, "_is_reparse", side_effect=lambda path: path == source):
                assert_custody_rejected("SOURCE_PATH_UNTRUSTED")
            with patch.object(self.acq, "_no_links", side_effect=lambda path: path != root):
                assert_custody_rejected("SOURCE_PATH_UNTRUSTED")
            with patch.object(self.acq, "_no_links", side_effect=lambda path: path != peer):
                assert_custody_rejected("SOURCE_PATH_UNTRUSTED")
            with patch.object(hostops, "__file__", root / "src/ai_commerce/hostops_v3/personal.py"):
                assert_custody_rejected("SOURCE_WORKFLOW_PATH_MISMATCH")
            with patch.object(self.acq, "__file__", source):
                assert_custody_rejected("SOURCE_WORKFLOW_PATH_MISMATCH")
            source.write_bytes(b"index-hidden edit")
            assert_custody_rejected("SOURCE_BYTES_MISMATCH")

    def test_public_checkout_skips_windows_acl_while_private_handoff_remains_strict(self):
        # Unused public-checkout Windows ACL verifiers are removed.
        for removed in ("_windows_checkout_acl", "_check_public_checkout_acl", "_verify_checkout_acl"):
            self.assertFalse(hasattr(hostops, removed))
        self.assertNotIn("SOURCE_ACL_UNTRUSTED", hostops._CLEAN_PUBLIC_CODES)

        root, workflow, source, peer, git = self._clean_source_fixture()
        # Normal inherited read ACLs and formerly-rejected public-checkout ACL fixtures
        # (e.g. Authenticated Users modify, Everyone, foreign principal/owner, empty DACL).
        simulated_acls = (
            ("inherited_users_read", (self.sid, (("allow", self.sid), ("allow", "S-1-5-32-545")))),
            ("inherited_auth_users_modify", (self.sid, (("allow", self.sid), ("allow", "S-1-5-11")))),
            ("inherited_everyone", (self.sid, (("allow", self.sid), ("allow", "S-1-1-0")))),
            ("foreign_principal", (self.sid, (("allow", self.sid), ("allow", "S-1-5-21-999-1002")))),
            ("foreign_owner", ("S-1-5-21-999-1002", (("allow", self.sid),))),
            ("empty_dacl", (self.sid, ())),
        )
        for label, acl in simulated_acls:
            with self.subTest(label=label):
                with patch.dict(hostops.ROOTS, workspace=root), \
                        patch.object(hostops, "__file__", workflow / "src/ai_commerce/hostops_v3/personal.py"), \
                        patch.object(self.acq, "__file__", peer), \
                        patch.object(hostops, "_git", side_effect=lambda *args: git[args]), \
                        patch.object(self.handoff, "_windows_acl", return_value=acl) as windows_acl, \
                        patch.object(self.handoff, "_private_identity", return_value="FOREIGN") as private_id:
                    self.assertEqual(self.real_source(self.acq, self.sha), source)
                    windows_acl.assert_not_called()
                    private_id.assert_not_called()

                owner, private_aces = acl
                with self.assertRaisesRegex(self.handoff.HandoffBlocked, "HANDOFF_PERMISSIONS_INVALID"):
                    self.handoff._check_windows_acl(owner, private_aces, self.sid)

    def test_clean_checkout_proceeds_to_task_without_source_acl_verifier(self):
        root, workflow, source, peer, git = self._clean_source_fixture()
        normal_acl = (self.sid, (("allow", self.sid), ("allow", "S-1-5-32-545")))
        formerly_rejected_acl = (self.sid, (("allow", self.sid), ("allow", "S-1-5-11"), ("allow", "S-1-1-0")))
        self.source.side_effect = self.real_source
        with patch.dict(hostops.ROOTS, workspace=root), \
                patch.object(hostops, "__file__", workflow / "src/ai_commerce/hostops_v3/personal.py"), \
                patch.object(self.acq, "__file__", peer), \
                patch.object(hostops, "_git", side_effect=lambda *args: git[args]):
            for label, acl in (("normal_inherited_acl", normal_acl),
                               ("formerly_rejected_public_acl", formerly_rejected_acl)):
                with self.subTest(label=label), \
                        patch.object(self.handoff, "_windows_acl", return_value=acl) as windows_acl, \
                        patch.object(self.handoff, "_private_identity",
                                     side_effect=AssertionError("public checkout must not invoke ACL verifier")):
                    self.task.reset_mock()
                    receipt = self.invoke()
                    self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "INSTALLED_BUT_NOT_RUNNING"))
                    self.task.assert_called_once_with(self.owner, self.target, self.candidates, install=False)
                    windows_acl.assert_not_called()

            (root / "operator-notes.txt").write_text("unrelated local data", encoding="utf-8")
            git[("status", "--porcelain=v1", "--untracked-files=all")] = "?? operator-notes.txt"
            self.target_read.reset_mock()
            self.task.reset_mock()
            self.source.reset_mock()
            op = "reset_clean_9444_tasks"
            bad_comment = event("write", op, {}, comment="APPROVE WRITE #18")
            no_owner = event("write", op, {})
            no_owner["comment"]["user"]["login"] = "another-account"
            for payload in (bad_comment, no_owner):
                self.assertEqual(self.invoke(payload)["code"], "EXACT_WRITE_APPROVAL_REQUIRED")
            self.source.assert_not_called()

            for request in (self.event, event("write", "migrate_clean_9444_demand_task", {})):
                receipt = self.invoke(request)
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "SOURCE_UNTRACKED_FILE"))
            self.target_read.assert_not_called()
            self.task.assert_not_called()

            self.task.return_value = "TASK_RESET_VERIFIED"
            reset_receipt = self.invoke(event("write", op, {}))
            self.assertEqual((reset_receipt["status"], reset_receipt["code"]), ("OBSERVED", "TASK_RESET_VERIFIED"))
            self.task.assert_called_once_with(self.owner, self.target, self.candidates, install=False, reset=True)

            for expected in (
                "LOCAL_MAIN_SYNC_REQUIRED", "SOURCE_WORKFLOW_PATH_MISMATCH", "SOURCE_PATH_UNTRUSTED",
                "SOURCE_INDEX_UNVERIFIED", "SOURCE_UNTRACKED_FILE", "SOURCE_BYTES_MISMATCH",
            ):
                self.assertIn(expected, hostops._CLEAN_PUBLIC_CODES)
                self.assertEqual(hostops._clean_autostart_receipt(expected)["code"], expected)

    def _clean_source_case(self, label, files):
        base = self.local / f"case_{label}"
        root = base / "persistent"
        workflow = base / "workflow"
        (root / ".git").mkdir(parents=True, exist_ok=True)
        source = root / hostops._ACQUISITION_SOURCE
        peer = workflow / hostops._ACQUISITION_SOURCE
        all_files = {hostops._ACQUISITION_SOURCE.as_posix(): (b"same reviewed source\n", b"same reviewed source\n")}
        all_files.update(files)
        tracked_entries = []
        for rel, (worktree_bytes, pinned_bytes) in all_files.items():
            work_path = root / rel
            pin_path = workflow / rel
            work_path.parent.mkdir(parents=True, exist_ok=True)
            pin_path.parent.mkdir(parents=True, exist_ok=True)
            work_path.write_bytes(worktree_bytes)
            pin_path.write_bytes(pinned_bytes)
            tracked_entries.append("H " + rel)
        git = {
            ("rev-parse", "--show-toplevel"): str(root),
            ("rev-parse", "--abbrev-ref", "HEAD"): "main",
            ("config", "--get", "remote.origin.url"): "https://github.com/trung-via/ai-commerce.git",
            ("rev-parse", "HEAD", "refs/remotes/origin/main"): f"{self.sha}\n{self.sha}\n",
            ("status", "--porcelain=v1", "--untracked-files=all"): "",
            ("status", "--porcelain=v1", "--untracked-files=all", "--", "src"): "",
            ("ls-files", "-v", "-z", "--", "src"): "\0".join(tracked_entries) + "\0",
        }
        return root, workflow, source, peer, git

    def test_supervisor_source_pin_hashes_exact_bytes_of_verified_checkout(self):
        runtime = "src/ai_commerce/wakehub_runtime/runner.py"
        raw = b"reviewed_runtime = True\r\n"
        root, workflow, source, peer, git = self._clean_source_case(
            "supervisor_pin", {runtime: (raw, raw.replace(b"\r\n", b"\n"))})
        paths = (source, root / runtime)
        manifest = sorted([path.relative_to(root / "src").as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()]
                          for path in paths)
        expected = hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode("ascii")).hexdigest()
        full_status = ("status", "--porcelain=v1", "--untracked-files=all")
        scoped_status = (*full_status, "--", "src")
        (root / "notes.md").write_bytes(b"untracked operator notes\n")
        git[full_status] = "?? notes.md\n"
        with patch.dict(hostops.ROOTS, workspace=root), patch.dict(self.env, GITHUB_WORKSPACE=str(workflow)), \
                patch.object(hostops, "__file__", workflow / "src/ai_commerce/hostops_v3/personal.py"), \
                patch.object(self.acq, "__file__", peer), \
                patch.object(hostops, "_git", side_effect=lambda *args: git[args]) as git_call:
            commitment = {}
            self.assertEqual(self.real_source(self.acq, self.sha, pin_runtime=True, runtime_commitment=commitment),
                             expected)
            self.assertEqual(commitment, {"source_eols": "CQ"})
            self.assertEqual([call.args for call in git_call.call_args_list if call.args[0] == "status"],
                             [scoped_status])
            git_call.reset_mock()
            with self.assertRaisesRegex(hostops.Denied, "SOURCE_UNTRACKED_FILE"):
                self.real_source(self.acq, self.sha)
            git_call.assert_called_with(*full_status)

            (root / runtime).write_bytes(b"reviewed_runtime = False\r\n")
            git[scoped_status] = f" M {runtime}\n"
            with self.assertRaisesRegex(hostops.Denied, "LOCAL_MAIN_SYNC_REQUIRED"):
                self.real_source(self.acq, self.sha, pin_runtime=True)
            git[scoped_status] = ""
            with self.assertRaisesRegex(hostops.Denied, "SOURCE_BYTES_MISMATCH"):
                self.real_source(self.acq, self.sha, pin_runtime=True)
            (root / runtime).write_bytes(raw)

            untracked = "src/ai_commerce/wakehub_runtime/extra.py"
            (root / untracked).write_bytes(b"untracked_runtime = True\n")
            git[scoped_status] = f"?? {untracked}\n"
            with self.assertRaisesRegex(hostops.Denied, "SOURCE_UNTRACKED_FILE"):
                self.real_source(self.acq, self.sha, pin_runtime=True)
            git[scoped_status] = ""
            with self.assertRaisesRegex(hostops.Denied, "SOURCE_UNTRACKED_FILE"):
                self.real_source(self.acq, self.sha, pin_runtime=True)

    def test_persistent_source_allows_crlf_equivalence_for_recognized_text_suffixes_and_reaches_runtime(self):
        # Exact-byte fast path passes for both text and binary tracked files without normalization.
        exact_bin = b"\x89PNG\r\n\x1a\n\x00\xffexact"
        root, workflow, source, peer, git = self._clean_source_case("exact_fast_path", {
            "src/ai_commerce/__init__.py": (b'"""pkg"""\n__all__ = []\n', b'"""pkg"""\n__all__ = []\n'),
            "src/ai_commerce/asset.bin": (exact_bin, exact_bin),
        })
        with patch.dict(hostops.ROOTS, workspace=root), \
                patch.dict(self.env, GITHUB_WORKSPACE=str(workflow)), \
                patch.object(hostops, "__file__", workflow / "src/ai_commerce/hostops_v3/personal.py"), \
                patch.object(self.acq, "__file__", peer), \
                patch.object(hostops, "_git", side_effect=lambda *args: git[args]), \
                patch.object(hostops, "_normalize_crlf_text",
                             side_effect=AssertionError("exact-byte fast path must not normalize")):
            self.assertEqual(self.real_source(self.acq, self.sha), source)

        # Observed HostOps #1126 LF-vs-CRLF checkout equivalence across reviewed text suffixes.
        suffix_cases = (
            ("py_init_crlf", "src/ai_commerce/__init__.py",
             b'"""AI Commerce package."""\r\n\r\n__version__ = "0.1.0"\r\n',
             b'"""AI Commerce package."""\n\n__version__ = "0.1.0"\n'),
            ("py_reverse_lf", "src/ai_commerce/module.py",
             b"a = 1\nb = 2\n", b"a = 1\r\nb = 2\r\n"),
            ("py_mixed_pinned_pure_crlf", "src/ai_commerce/product/core.py",
             b"a = 1\r\nb = 2\r\nc = 3\r\n", b"a = 1\r\nb = 2\nc = 3\n"),
            ("json_crlf", "src/ai_commerce/contracts/sample.json",
             b'{\r\n  "ok": true\r\n}\r\n', b'{\n  "ok": true\n}\n'),
            ("md_crlf", "src/ai_commerce/README.md",
             b"# Title\r\n\r\nBody\r\n", b"# Title\n\nBody\n"),
            ("txt_crlf", "src/ai_commerce/verification/notes.txt",
             b"line 1\r\nline 2\r\n", b"line 1\nline 2\n"),
            ("patch_crlf", "src/ai_commerce/repair/fix.patch",
             b"--- a/x.py\r\n+++ b/x.py\r\n", b"--- a/x.py\n+++ b/x.py\n"),
            ("yaml_crlf", "src/ai_commerce/config.yaml",
             b"key: value\r\n", b"key: value\n"),
            ("toml_crlf", "src/ai_commerce/config.toml",
             b'key = "value"\r\n', b'key = "value"\n'),
        )
        for label, rel, work_bytes, pin_bytes in suffix_cases:
            with self.subTest(label=label, rel=rel):
                root, workflow, source, peer, git = self._clean_source_case(label, {
                    rel: (work_bytes, pin_bytes),
                })
                with patch.dict(hostops.ROOTS, workspace=root), \
                        patch.dict(self.env, GITHUB_WORKSPACE=str(workflow)), \
                        patch.object(hostops, "__file__", workflow / "src/ai_commerce/hostops_v3/personal.py"), \
                        patch.object(self.acq, "__file__", peer), \
                        patch.object(hostops, "_git", side_effect=lambda *args: git[args]):
                    self.assertEqual(self.real_source(self.acq, self.sha), source)

        # End-to-end offline invoke with CRLF persistent .py/.json/.md/.txt/.patch reaches the fixed task.
        init_lf = b'"""AI Commerce runtime package."""\n\n# Canonical LF source for HostOps custody check.\n__all__ = []\n'
        init_crlf = init_lf.replace(b"\n", b"\r\n")
        acq_lf = b"def monitor():\n    return 9444\n"
        acq_crlf = acq_lf.replace(b"\n", b"\r\n")
        root, workflow, source, peer, git = self._clean_source_case("e2e_crlf", {
            hostops._ACQUISITION_SOURCE.as_posix(): (acq_crlf, acq_lf),
            "src/ai_commerce/__init__.py": (init_crlf, init_lf),
            "src/ai_commerce/contracts/sample.json": (b'{\r\n  "k": 1\r\n}\r\n', b'{\n  "k": 1\n}\n'),
            "src/ai_commerce/README.md": (b"# Docs\r\n", b"# Docs\n"),
            "src/ai_commerce/notes.txt": (b"one\r\ntwo\r\n", b"one\ntwo\n"),
            "src/ai_commerce/fix.patch": (b"@@ -1 +1 @@\r\n", b"@@ -1 +1 @@\n"),
        })
        self.source.side_effect = self.real_source
        with patch.dict(hostops.ROOTS, workspace=root), \
                patch.dict(self.env, GITHUB_WORKSPACE=str(workflow)), \
                patch.object(hostops, "__file__", workflow / "src/ai_commerce/hostops_v3/personal.py"), \
                patch.object(self.acq, "__file__", peer), \
                patch.object(hostops, "_git", side_effect=lambda *args: git[args]):
            self.task.reset_mock()
            receipt = self.invoke()
            self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "INSTALLED_BUT_NOT_RUNNING"))
            self.task.assert_called_once_with(self.owner, self.target, self.candidates, install=False)

            # Profile access and task identity are checked after source custody.
            self.task.reset_mock()
            with patch.object(self.acq, "_clean_target",
                              side_effect=self.acq._Clean9444Hold("PROFILE_UNAVAILABLE")):
                held = self.invoke()
            self.assertEqual((held["status"], held["code"]), ("HOLD", "PROFILE_UNAVAILABLE"))
            self.task.assert_not_called()

            self.task.return_value = "AUTOSTART_CONFLICT"
            self.task.reset_mock()
            conflict = self.invoke()
            self.assertEqual((conflict["status"], conflict["code"]), ("HOLD", "AUTOSTART_CONFLICT"))
            self.task.assert_called_once_with(self.owner, self.target, self.candidates, install=False)

    def test_persistent_source_rejects_content_binary_rogue_newline_and_custody_violations(self):
        base_lf = b"alpha = 1\nbeta = 2\n"
        negative_byte_cases = (
            ("content_edit", "src/ai_commerce/__init__.py", b"alpha = 1\r\nbeta = 3\r\n", base_lf),
            ("extra_char", "src/ai_commerce/__init__.py", b"alpha = 1 \r\nbeta = 2\r\n", base_lf),
            ("missing_char", "src/ai_commerce/__init__.py", b"alpha = 1\r\nbeta = \r\n", base_lf),
            ("missing_trailing_nl", "src/ai_commerce/__init__.py", b"alpha = 1\r\nbeta = 2", base_lf),
            ("extra_trailing_nl", "src/ai_commerce/__init__.py", b"alpha = 1\r\nbeta = 2\r\n\r\n", base_lf),
            ("bom_added", "src/ai_commerce/__init__.py", b"\xef\xbb\xbfalpha = 1\r\nbeta = 2\r\n", base_lf),
            ("lone_cr", "src/ai_commerce/__init__.py", b"alpha = 1\rbeta = 2\r", base_lf),
            ("trailing_lone_cr", "src/ai_commerce/__init__.py", b"alpha = 1\r\nbeta = 2\r", base_lf),
            ("double_cr_lf", "src/ai_commerce/__init__.py", b"alpha = 1\r\r\nbeta = 2\r\n", base_lf),
            ("lfcr_reversed", "src/ai_commerce/__init__.py", b"alpha = 1\n\rbeta = 2\n\r", base_lf),
            ("mixed_worktree_crlf_lf", "src/ai_commerce/__init__.py", b"alpha = 1\r\nbeta = 2\n", base_lf),
            ("unicode_nel", "src/ai_commerce/__init__.py", b"alpha = 1\xc2\x85beta = 2\xc2\x85", base_lf),
            ("unicode_ls", "src/ai_commerce/__init__.py", b"alpha = 1\xe2\x80\xa8beta = 2\xe2\x80\xa8", base_lf),
            ("nul_in_py", "src/ai_commerce/__init__.py", b"alpha\x00\r\nbeta\r\n", b"alpha\x00\nbeta\n"),
            ("invalid_utf8_in_py", "src/ai_commerce/__init__.py", b"\xff\r\nbeta\r\n", b"\xff\nbeta\n"),
            ("binary_crlf_bin", "src/ai_commerce/blob.bin", b"line1\r\nline2\r\n", b"line1\nline2\n"),
            ("binary_crlf_png", "src/ai_commerce/img.png", b"\x89PNG\r\n\x1a\n", b"\x89PNG\n\x1a\n"),
            ("binary_edit_png", "src/ai_commerce/img.png", b"\x89PNG\r\n\x1a\n\x01", b"\x89PNG\r\n\x1a\n\x00"),
            ("disallowed_ps1_crlf", "src/ai_commerce/helper.ps1", b"Write-Host 1\r\n", b"Write-Host 1\n"),
            ("disallowed_noext_crlf", "src/ai_commerce/BLOB", b"line1\r\n", b"line1\n"),
        )
        self.source.side_effect = self.real_source
        for label, rel, work_bytes, pin_bytes in negative_byte_cases:
            with self.subTest(label=label, rel=rel):
                root, workflow, _source, peer, git = self._clean_source_case(label, {
                    rel: (work_bytes, pin_bytes),
                })
                with patch.dict(hostops.ROOTS, workspace=root), \
                        patch.dict(self.env, GITHUB_WORKSPACE=str(workflow)), \
                        patch.object(hostops, "__file__", workflow / "src/ai_commerce/hostops_v3/personal.py"), \
                        patch.object(self.acq, "__file__", peer), \
                        patch.object(hostops, "_git", side_effect=lambda *args: git[args]):
                    self.task.reset_mock()
                    with self.assertRaisesRegex(hostops.Denied, "^SOURCE_BYTES_MISMATCH$"):
                        self.real_source(self.acq, self.sha)
                    receipt = self.invoke()
                    self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "SOURCE_BYTES_MISMATCH"))
                    self.task.assert_not_called()

        # Custody violations still determinately HOLD even when tracked .py has valid CRLF equivalence.
        root, workflow, source, peer, git = self._clean_source_case("custody_with_crlf", {
            "src/ai_commerce/__init__.py": (b"alpha = 1\r\nbeta = 2\r\n", base_lf),
        })
        with patch.dict(hostops.ROOTS, workspace=root), \
                patch.dict(self.env, GITHUB_WORKSPACE=str(workflow)), \
                patch.object(hostops, "__file__", workflow / "src/ai_commerce/hostops_v3/personal.py"), \
                patch.object(self.acq, "__file__", peer), \
                patch.object(hostops, "_git", side_effect=lambda *args: git[args]):
            for args, bad, expected in (
                (("rev-parse", "--abbrev-ref", "HEAD"), "feature", "LOCAL_MAIN_SYNC_REQUIRED"),
                (("config", "--get", "remote.origin.url"), "https://evil.invalid/repo.git", "LOCAL_MAIN_SYNC_REQUIRED"),
                (("rev-parse", "HEAD", "refs/remotes/origin/main"), "b" * 40 + "\n" + "b" * 40 + "\n",
                 "LOCAL_MAIN_SYNC_REQUIRED"),
                (("status", "--porcelain=v1", "--untracked-files=all"), " M src/ai_commerce/__init__.py",
                 "LOCAL_MAIN_SYNC_REQUIRED"),
                (("status", "--porcelain=v1", "--untracked-files=all"), "?? src/evil.py", "SOURCE_UNTRACKED_FILE"),
                (("ls-files", "-v", "-z", "--", "src"),
                 "h " + hostops._ACQUISITION_SOURCE.as_posix() + "\0H src/ai_commerce/__init__.py\0",
                 "SOURCE_INDEX_UNVERIFIED"),
            ):
                with self.subTest(git_args=args, expected=expected), patch.dict(git, {args: bad}):
                    self.task.reset_mock()
                    receipt = self.invoke()
                    self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", expected))
                    self.task.assert_not_called()

            untracked = root / "src" / "ai_commerce" / "extra.py"
            untracked.write_bytes(b"untracked\r\n")
            try:
                self.task.reset_mock()
                receipt = self.invoke()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "SOURCE_UNTRACKED_FILE"))
                self.task.assert_not_called()
            finally:
                untracked.unlink()

            with patch.object(hostops, "_is_reparse", side_effect=lambda p: p == root / "src/ai_commerce/__init__.py"):
                self.task.reset_mock()
                receipt = self.invoke()
                self.assertEqual((receipt["status"], receipt["code"]), ("HOLD", "SOURCE_PATH_UNTRUSTED"))
                self.task.assert_not_called()

    def test_start_requests_only_the_exact_demand_task_in_owner_session(self):
        powershell = self.local / "PowerShell" / "7" / "pwsh.exe"
        launcher = self.acq._clean_launcher(self.owner, self.target, self.candidates)
        gui, arguments = self.acq._clean_demand_action(powershell, launcher)
        pin = self.acq._clean_demand_action_pin(gui, arguments)
        with patch.object(self.acq, "_powershell", return_value=powershell):
            self.assertEqual(self.real_task(self.owner, self.target, self.candidates,
                                            install=False, start=True), "START_NOT_ATTEMPTED")
            self.native_run.assert_not_called()
            self.native_run.side_effect = None
            self.native_run.return_value = SimpleNamespace(returncode=0, stdout=b"START_REQUESTED")
            self.assertEqual(self.real_task(self.owner, self.target, self.candidates,
                                            install=False, start=True, action_pin=pin), "START_REQUESTED")
        self.native_run.assert_called_once()
        task_call = self.native_run.call_args
        script, env = task_call.args[0][-1], task_call.kwargs["env"]
        self.assertEqual(env["AI_COMMERCE_TASK_POWERSHELL"], str(powershell))
        self.assertEqual(Path(env["AI_COMMERCE_TASK_GUI"]).name, "pythonw.exe")
        self.assertEqual(env["AI_COMMERCE_TASK_SESSION"], "7")
        self.assertEqual(env["AI_COMMERCE_TASK_START_SESSION"], "7")
        self.assertEqual(env["AI_COMMERCE_TASK_INSTALL"], "0")
        self.assertIn("-Command", env["AI_COMMERCE_TASK_ARGUMENTS"])
        self.assertIn(".RunEx($null, 12, $session, $sid)", script)
        self.assertIn(".RegisterTaskDefinition($name, $expected, 50, $sid, $null, 3, $null)", script)
        self.assertNotIn("Triggers.Create", script)
        self.assertNotIn("PT1M", script)
        self.assertNotRegex(script, r"Stop-Process|\.Stop\(|DeleteTask|TerminateProcess")


class PersonalCdp9444TopologyTests(unittest.TestCase):
    """Offline fixtures only: no real CIM, token, signature, browser or sends."""

    NATIVE_FAILURE_CODES = frozenset({
        "NATIVE_IMPORT_FAILED", "NATIVE_QUERY_FAILED", "NATIVE_NORMALIZATION_FAILED",
        "NATIVE_RECHECK_QUERY_FAILED", "NATIVE_RECHECK_NORMALIZATION_FAILED", "NATIVE_RECHECK_FAILED",
    })
    PUBLIC_CODES = NATIVE_FAILURE_CODES | {
        "NO_LISTENER", "CLAIMANT_WITHOUT_LISTENER", "UNTRUSTED_BIND", "UNTRUSTED_OWNER",
        "OWNER_SESSION_UNATTESTED", "TOPOLOGY_CHANGED", "CDP_PROTOCOL_FAILED", "CDP_PROTOCOL_HEALTHY",
    }
    COUNT_FIELDS = ("listener_count", "loopback_count", "unexpected_binding_count",
                    "chrome_owned_loopback_count", "same_session_chrome_count")

    def setUp(self):
        from ai_commerce.remote import chrome_acquisition, local_completion_handoff, local_wake_entry
        self.acquisition = chrome_acquisition
        self.native_query = chrome_acquisition._query_windows
        self.strict_probe = chrome_acquisition._probe_cdp
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.local = Path(temp.name) / "PRIVATE_LOCAL"
        self.root = self.local / "AI-Commerce"
        self.config = self.root / "Chrome-Acquisition" / "config.json"
        self.config.parent.mkdir(parents=True)
        self.directory = self.root / "PRIVATE_PROFILE"
        (self.directory / "Default").mkdir(parents=True)
        self.executable = Path(temp.name) / "chrome.exe"
        self.executable.write_bytes(b"offline fixture, signature mocked")
        self.sid, self.session = "S-1-5-21-101-202-303-1001", 7
        self.config_value = {
            "version": 1, "executable": str(self.executable), "user_data_dir": str(self.directory),
            "profile_directory": "Default", "cdp_endpoint": "http://127.0.0.1:9444",
            "allow_launch": False, "exclusive_user_data": True,
        }
        self.config.write_text(json.dumps(self.config_value), encoding="utf-8")
        self.argv = [str(self.executable), "--user-data-dir=" + str(self.directory),
                     "--profile-directory=Default", "--remote-debugging-address=127.0.0.1",
                     "--remote-debugging-port=9444"]
        self.proc = {"ProcessId": 4100, "ParentProcessId": 410, "ExecutablePath": str(self.executable),
                     "CommandLine": json.dumps(self.argv), "SessionId": self.session, "OwnerSid": self.sid,
                     "CreationDate": "2026-11-15T08:00:00.0000000Z"}
        self.listener = {"LocalAddress": "127.0.0.1", "LocalPort": 9444, "OwningProcess": 4100}
        self.inventory = {"listeners": [self.listener], "processes": [self.proc]}

        def mocked(obj, name, **kwargs):
            pending = patch.object(obj, name, **kwargs)
            result = pending.start()
            self.addCleanup(pending.stop)
            return result

        # Patch this module's OS reference, leaving pathlib and other modules intact.
        mocked(hostops, "os", new=SimpleNamespace(name="nt"))
        self.native = mocked(chrome_acquisition, "_query_windows", return_value=self.inventory)
        mocked(chrome_acquisition, "_commandline_argv", side_effect=json.loads)
        self.local_identity = mocked(chrome_acquisition, "_native_local_app_data", return_value=self.local)
        self.session_identity = mocked(chrome_acquisition, "_current_process_session", return_value=self.session)
        self.interactive = mocked(chrome_acquisition, "_interactive_session",
                                  side_effect=AssertionError("topology opened the input desktop"))
        self.token_identity = mocked(local_wake_entry, "_windows_process_sid", return_value=self.sid)
        self.private_identity = mocked(local_completion_handoff, "_private_identity", return_value=self.sid)
        self.signature = mocked(chrome_acquisition, "_verify_google_chrome")
        self.protocol = mocked(chrome_acquisition, "_probe_cdp")

    def observe(self, inventory=None):
        if inventory is not None:
            self.native.return_value = inventory
        request = hostops.parse_event(event("read", "cdp_9444_topology", {}), "read")
        return hostops.perform(request)

    def test_wakehub_project_topology_uses_verified_owner_with_independent_counts(self):
        from ai_commerce.wakehub_runtime import runner as runtime

        local = self.local.resolve()
        env = self.acquisition.ChromeEnvironment(
            self.executable.resolve(), self.directory.resolve(), "Default", "http://127.0.0.1:9444",
            9444, False, self.config)
        # The Project-live predicate accepts ordinary browser startup arguments.
        self.proc["CommandLine"] = json.dumps([*env.command(), "--start-maximized", "https://chatgpt.com/"])
        config = local / "AI-Commerce" / runtime._RUNTIME_CONFIG_LOCATIONS[0]
        config.parent.mkdir(parents=True)
        config.touch()
        journal = config.with_name("journal.sqlite3")
        project = runtime.ProjectSelection(runtime.cdp_doorbell._OWNER_PROJECT_ID)
        selected = SimpleNamespace(principal=self.sid, registration=SimpleNamespace(project_only=True),
                                   project=project, chrome_lifecycle="demand-start",
                                   journal=SimpleNamespace(path=journal),
                                   raw={"journal": str(journal), "chrome_config": str(self.config)})

        self.session_identity.return_value = 0
        self.token_identity.return_value = "S-1-5-18"
        owner = local, self.session, self.sid
        with (patch.object(runtime, "_supervisor_owner_session", return_value=(owner, "desktop")) as session,
              patch.object(runtime, "_user_runtime_config", return_value=None),
              patch.object(runtime, "_private_identity", return_value=self.sid),
              patch.object(runtime, "_read_runtime_config", return_value=selected),
              patch.object(hostops.os, "environ", {runtime._RUNTIME_CONFIG_ENV: str(config)}, create=True),
              patch.object(self.acquisition, "_read_project_9444_config",
                           return_value=(env, self.config_value)) as read_config):
            receipt = hostops._wake_cdp_observation(runtime, self.acquisition, self.root)
            self.assertEqual((receipt["code"], receipt["same_session_chrome_count"],
                              receipt["infrastructure_ready"]), ("CDP_PROTOCOL_HEALTHY", 1, True))
            self.assertEqual(self.native.call_count, 2)
            self.native.assert_called_with(9444, demand_claims=True, project_profile=env.user_data_dir)
            read_config.assert_called_with(self.config, local, self.root, self.sid)
            self.session_identity.assert_not_called()
            self.token_identity.assert_not_called()

            self.native.return_value = {**self.inventory, "processes": [{**self.proc, "SessionId": self.session + 1}]}
            receipt = hostops._wake_cdp_observation(runtime, self.acquisition, self.root)
            self.assertEqual((receipt["code"], receipt["same_session_chrome_count"],
                              receipt["infrastructure_ready"]), ("CDP_PROTOCOL_HEALTHY", 0, True))

            self.protocol.reset_mock()
            foreign = self.directory.parent / "FOREIGN_PROFILE"
            foreign.mkdir()
            foreign_argv = [arg.replace(str(env.user_data_dir), str(foreign)) for arg in env.command()]
            for process in ({**self.proc, "OwnerSid": "S-1-5-18"},
                            {**self.proc, "ExecutablePath": str(self.config)},
                            {**self.proc, "CommandLine": json.dumps(foreign_argv)},
                            {**self.proc, "CommandLine": self.proc["CommandLine"].replace("9444", "9333")}):
                self.native.return_value = {**self.inventory, "processes": [process]}
                receipt = hostops._wake_cdp_observation(runtime, self.acquisition, self.root)
                self.assertEqual((receipt["code"], receipt["loopback_count"], receipt["infrastructure_ready"]),
                                 ("UNTRUSTED_OWNER", 1, False))
            self.native.return_value = {**self.inventory, "listeners": [{**self.listener, "LocalAddress": "0.0.0.0"}]}
            receipt = hostops._wake_cdp_observation(runtime, self.acquisition, self.root)
            self.assertEqual((receipt["code"], receipt["unexpected_binding_count"], receipt["infrastructure_ready"]),
                             ("UNTRUSTED_BIND", 1, False))
            self.native.return_value = {"listeners": [], "processes": []}
            receipt = hostops._wake_cdp_observation(runtime, self.acquisition, self.root)
            self.assertEqual((receipt["code"], receipt["listener_count"]), ("NO_LISTENER", 0))
            self.protocol.assert_not_called()

            self.native.return_value = self.inventory
            self.protocol.side_effect = OSError("fixture protocol failure")
            receipt = hostops._wake_cdp_observation(runtime, self.acquisition, self.root)
            self.assertEqual((receipt["code"], receipt["devtools_protocol_ok"], receipt["infrastructure_ready"]),
                             ("CDP_PROTOCOL_FAILED", False, False))
            session.side_effect = runtime.RuntimeHold("WINDOWS_OWNER_CONTEXT_UNVERIFIED")
            receipt = hostops._wake_cdp_observation(runtime, self.acquisition, self.root)
            self.assertEqual((receipt["status"], receipt["code"], receipt["loopback_count"]),
                             ("UNKNOWN", "OWNER_SESSION_UNATTESTED", None))

    def assert_public(self, result):
        self.assertEqual(set(result), {
            "status", "code", "operation", "cdp_port", *self.COUNT_FIELDS,
            "devtools_protocol_ok", "infrastructure_ready", "exact_chat_verified", "wake_sent",
            "arbitrary_shell_enabled",
        })
        self.assertLessEqual(set(result), hostops.PERSONAL_PUBLIC_FIELDS)
        self.assertIn(result["code"], self.PUBLIC_CODES)
        self.assertRegex(result["code"], r"^[A-Z_]{2,64}$")
        self.assertIn(result["status"], ("UNKNOWN", "OBSERVED"))
        self.assertEqual(result["operation"], "cdp_9444_topology")
        self.assertEqual(result["cdp_port"], 9444)
        for field in self.COUNT_FIELDS:
            self.assertTrue(result[field] is None or
                            type(result[field]) is int and 0 <= result[field] <= 16)
        self.assertEqual(result["infrastructure_ready"], result["code"] == "CDP_PROTOCOL_HEALTHY")
        self.assertFalse(result["exact_chat_verified"])
        self.assertFalse(result["wake_sent"])
        self.assertFalse(result["arbitrary_shell_enabled"])
        raw = json.dumps(result)
        self.assertLessEqual(len(raw.encode("utf-8")), 8192)
        for private in (self.sid, str(self.local), str(self.executable), "PRIVATE", "4100",
                        "CommandLine", "ProcessId", "OwnerSid", "SessionId", "webSocketDebuggerUrl",
                        "enrolled", "profile_directory", "S-1-", "ws://", "http://", "token", "argv"):
            self.assertNotIn(private, raw)

    def assert_native_unknown(self, result, code):
        self.assertEqual((result["status"], result["code"]), ("UNKNOWN", code))
        for field in (*self.COUNT_FIELDS, "devtools_protocol_ok"):
            self.assertIsNone(result[field])
        self.assertFalse(result["infrastructure_ready"])
        self.assert_public(result)

    def test_import_failure_is_independent_of_native_query_and_normalization(self):
        original_import = builtins.__import__
        for error in (ImportError("PRIVATE import"), OSError("PRIVATE dependency"),
                      RuntimeError("PRIVATE initialization")):
            def unavailable(name, globals=None, locals=None, fromlist=(), level=0):
                if name == "ai_commerce.remote" and "chrome_acquisition" in fromlist:
                    raise error
                return original_import(name, globals, locals, fromlist, level)

            with self.subTest(error=type(error).__name__), \
                    patch("builtins.__import__", side_effect=unavailable), \
                    patch.object(hostops, "_cdp_9444_inventory") as normalize:
                result = self.observe()
            self.assert_native_unknown(result, "NATIVE_IMPORT_FAILED")
            normalize.assert_not_called()
        self.native.assert_not_called()
        self.private_identity.assert_not_called()
        self.protocol.assert_not_called()

    def test_exact_owner_open_read_and_empty_parameters_only(self):
        value = event("read", "cdp_9444_topology", {})
        self.assertEqual(hostops.parse_event(value, "read")["operation"], "cdp_9444_topology")
        mutations = (
            lambda v: v["issue"]["user"].update(login="forged"),
            lambda v: v["sender"].update(login="forged"),
            lambda v: v["repository"]["owner"].update(login="forged"),
            lambda v: v["repository"].update(private=True),
            lambda v: v["issue"].update(title="[HOSTOPS WRITE] cdp_9444_topology"),
            lambda v: v["issue"].update(title="cdp_9444_topology"),
            lambda v: v["issue"].update(state="closed"),
            lambda v: v["issue"].update(pull_request={}),
            lambda v: v.update(action="edited"),
        )
        for mutate in mutations:
            bad = copy.deepcopy(value)
            mutate(bad)
            with self.subTest(event=bad), self.assertRaises(hostops.Denied):
                hostops.parse_event(bad, "read")
        for params in ({"port": 9444}, {"pid": 4100}, {"owner_sid": self.sid},
                       {"session_id": self.session}, {"config": str(self.config)},
                       {"command": "Get-Process"}, {"chat_url": "PRIVATE"}, [], None):
            with self.subTest(params=params), self.assertRaises(hostops.Denied):
                hostops.parse_event(event("read", "cdp_9444_topology", params), "read")
            with self.assertRaises(hostops.Denied):
                hostops.perform({"operation": "cdp_9444_topology", "parameters": params})
        for operation in ("CDP_9444_TOPOLOGY", "cdp_9444_topology ", "cdp_9444_launch", "cdp_9444_enroll"):
            with self.assertRaises(hostops.Denied):
                hostops.parse_event(event("read", operation, {}), "read")
        with self.assertRaises(hostops.Denied):
            hostops.parse_event(event("write", "cdp_9444_topology", {}), "write")
        self.native.assert_not_called()

    def test_absent_and_unrelated_chrome_are_observed_zero_without_http(self):
        unrelated = {**self.proc, "CommandLine": json.dumps([str(self.executable)])}
        child = {**unrelated, "ProcessId": 4101, "ParentProcessId": 4100,
                 "CommandLine": json.dumps([str(self.executable), "--type=new-chrome-helper",
                                            "--remote-debugging-port=0"])}
        for processes in ([], [unrelated, child]):
            result = self.observe({"listeners": [], "processes": processes})
            self.assertEqual((result["status"], result["code"]), ("OBSERVED", "NO_LISTENER"))
            for name in ("listener_count", "loopback_count", "unexpected_binding_count",
                         "chrome_owned_loopback_count", "same_session_chrome_count"):
                self.assertEqual(result[name], 0)
            self.assertIsNone(result["devtools_protocol_ok"])
            self.assert_public(result)
        self.protocol.assert_not_called()
        self.private_identity.assert_not_called()

    def test_commandline_9444_without_listener_is_a_claim_only(self):
        result = self.observe({"listeners": [], "processes": [self.proc]})
        self.assertEqual(result["code"], "CLAIMANT_WITHOUT_LISTENER")
        self.assertEqual(result["listener_count"], 0)
        self.assertFalse(result["infrastructure_ready"])
        self.protocol.assert_not_called()
        self.assert_public(result)

    def test_child_chrome_is_neither_claimant_nor_listener_owner(self):
        child = {**self.proc, "ParentProcessId": 4100,
                 "CommandLine": json.dumps(self.argv + ["--type=new-chrome-helper"])}
        result = self.observe({"listeners": [], "processes": [child]})
        self.assertEqual(result["code"], "NO_LISTENER")
        result = self.observe({"listeners": [self.listener], "processes": [child]})
        self.assertEqual(result["code"], "UNTRUSTED_OWNER")
        # An ordinary child alongside the owning browser does not add a claimant.
        result = self.observe({"listeners": [self.listener], "processes": [self.proc, {**child, "ProcessId": 4101}]})
        self.assertEqual(result["code"], "CDP_PROTOCOL_HEALTHY")

    def test_unsafe_or_multiple_bindings_never_probe(self):
        for address in ("0.0.0.0", "::", "::1", "127.0.0.2", "localhost"):
            result = self.observe({"listeners": [{**self.listener, "LocalAddress": address}], "processes": [self.proc]})
            self.assertEqual((result["status"], result["code"]), ("OBSERVED", "UNTRUSTED_BIND"))
            self.assertEqual(result["unexpected_binding_count"], 1)
            self.assert_public(result)
        result = self.observe({"listeners": [self.listener, self.listener], "processes": [self.proc]})
        self.assertEqual(result["code"], "UNTRUSTED_BIND")
        self.protocol.assert_not_called()
        self.private_identity.assert_not_called()

    def test_listener_pid_and_competing_claimants_fail_closed(self):
        for processes in ([], [{**self.proc, "ProcessId": 4101}],
                          [self.proc, {**self.proc, "ProcessId": 4101}]):
            result = self.observe({"listeners": [self.listener], "processes": processes})
            self.assertEqual(result["code"], "UNTRUSTED_OWNER")
            self.assertFalse(result["infrastructure_ready"])
        self.protocol.assert_not_called()

    def test_wrong_native_owner_never_probes(self):
        process = {**self.proc, "OwnerSid": "S-1-5-21-999-1001"}
        result = self.observe({**self.inventory, "processes": [process]})
        self.assertEqual((result["status"], result["code"]), ("OBSERVED", "UNTRUSTED_OWNER"))
        self.assertIsNone(result["chrome_owned_loopback_count"])
        self.assertIsNone(result["devtools_protocol_ok"])
        self.protocol.assert_not_called()
        self.signature.assert_not_called()
        self.assert_public(result)

    def test_same_native_owner_with_session_drift_allows_read_only_protocol_probe(self):
        for session in (0, self.session + 1):
            with self.subTest(session=session):
                self.native.reset_mock()
                self.protocol.reset_mock()
                self.signature.reset_mock()
                process = {**self.proc, "SessionId": session}
                result = self.observe({**self.inventory, "processes": [process]})
                self.assertEqual((result["status"], result["code"]), ("OBSERVED", "OWNER_SESSION_UNATTESTED"))
                self.assertEqual(result["chrome_owned_loopback_count"], 1)
                self.assertEqual(result["same_session_chrome_count"], 0)
                self.assertTrue(result["devtools_protocol_ok"])
                self.assertFalse(result["infrastructure_ready"])
                self.assertEqual(self.native.call_args_list, [call(9444), call(9444)])
                self.signature.assert_called_once()
                self.protocol.assert_called_once_with(self.signature.call_args.args[0])
                self.assert_public(result)
        self.interactive.assert_not_called()

    def test_real_producer_rows_reach_topology_and_ignore_unrelated_process_churn(self):
        self.native.side_effect = self.native_query
        browser = {key: value for key, value in self.proc.items() if key != "OwnerSid"}
        unrelated = {**browser, "ProcessId": 4102, "ParentProcessId": 0,
                     "CommandLine": json.dumps([str(self.executable), "--remote-debugging-port=9333",
                                                "--user-data-dir=" + str(self.root / "unrelated")])}

        def attest_owners(rows):
            for row in rows:
                row["OwnerSid"] = self.sid

        results = [SimpleNamespace(returncode=0, stdout=json.dumps({"processes": rows}).encode())
                   for rows in ([browser], [browser, unrelated])]
        with patch.object(self.acquisition, "_powershell", return_value=Path("PRIVATE_POWERSHELL")), \
                patch.object(self.acquisition, "_windows_tcp_listeners", return_value=[self.listener]), \
                patch.object(self.acquisition, "_windows_process_owners", side_effect=attest_owners), \
                patch.object(self.acquisition.subprocess, "run", side_effect=results):
            result = self.observe()
        self.assertEqual((result["status"], result["code"]), ("OBSERVED", "CDP_PROTOCOL_HEALTHY"))
        self.protocol.assert_called_once()
        self.assert_public(result)

    def test_wrong_executable_profile_or_debug_switches_never_probe(self):
        variants = [self.argv + ["--user-data-dir=" + str(self.directory)],
                    self.argv + ["--remote-debugging-port=9444"],
                    [*self.argv[:2], "--profile-directory=Other", *self.argv[3:]],
                    [*self.argv[:3], "--remote-debugging-address=0.0.0.0", self.argv[4]],
                    [*self.argv[:4], "--remote-debugging-port=9333"],
                    [str(self.executable.parent / "other.exe"), *self.argv[1:]],
                    [self.argv[0], "--user-data-dir=" + str(self.root), *self.argv[2:]]]
        for argv in variants:
            result = self.observe({"listeners": [self.listener],
                                   "processes": [{**self.proc, "CommandLine": json.dumps(argv)}]})
            self.assertIn(result["code"], ("UNTRUSTED_OWNER", "NATIVE_NORMALIZATION_FAILED"))
            self.assertFalse(result["infrastructure_ready"])
        result = self.observe({"listeners": [self.listener],
                               "processes": [{**self.proc, "ExecutablePath": str(self.executable.parent / "other.exe")}]})
        self.assertEqual(result["code"], "UNTRUSTED_OWNER")
        self.signature.assert_not_called()
        self.protocol.assert_not_called()

    def test_cim_timeouts_json_errors_and_native_failures_are_unknown_not_zero(self):
        errors = [self.acquisition.AcquisitionBlocked("CIM PRIVATE"), OSError("PRIVATE"),
                  subprocess.TimeoutExpired("PRIVATE", 8), json.JSONDecodeError("PRIVATE", "x", 0),
                  UnicodeError("PRIVATE")]
        for error in errors:
            self.native.reset_mock()
            self.native.side_effect = error
            with patch.object(hostops, "_cdp_9444_inventory") as normalize:
                result = self.observe()
            self.assert_native_unknown(result, "NATIVE_QUERY_FAILED")
            self.native.assert_called_once_with(9444)
            normalize.assert_not_called()
        self.private_identity.assert_not_called()
        self.protocol.assert_not_called()

    def test_real_query_with_offline_subprocess_distinguishes_raw_failure_from_inventory(self):
        self.native.side_effect = self.native_query
        # Run the real query/parser with TCP and subprocess I/O replaced.
        cases = [
            (SimpleNamespace(returncode=1, stdout=b"PRIVATE CIM"), "NATIVE_QUERY_FAILED"),
            (OSError("PRIVATE process"), "NATIVE_QUERY_FAILED"),
            (subprocess.TimeoutExpired("PRIVATE", 8), "NATIVE_QUERY_FAILED"),
            (SimpleNamespace(returncode=0, stdout=b"PRIVATE invalid JSON"), "NATIVE_QUERY_FAILED"),
            (SimpleNamespace(returncode=0, stdout=b"\xff"), "NATIVE_QUERY_FAILED"),
            (SimpleNamespace(returncode=0, stdout=b"x" * 262145), "NATIVE_QUERY_FAILED"),
            (SimpleNamespace(returncode=0, stdout=b"{}"), "NATIVE_QUERY_FAILED"),
            (SimpleNamespace(returncode=0, stdout=b'{"processes":[]}'), "NO_LISTENER"),
        ]
        with patch.object(self.acquisition, "_powershell", return_value=Path("PRIVATE_POWERSHELL")), \
                patch.object(self.acquisition, "_windows_tcp_listeners", return_value=[]), \
                patch.object(self.acquisition, "_child_environment", return_value={}):
            for response, code in cases:
                self.native.reset_mock()
                with patch.object(self.acquisition.subprocess, "run") as run:
                    if isinstance(response, Exception):
                        run.side_effect = response
                    else:
                        run.return_value = response
                    result = self.observe()
                if code == "NO_LISTENER":
                    self.assertEqual((result["status"], result["code"]), ("OBSERVED", code))
                    self.assertTrue(all(result[field] == 0 for field in self.COUNT_FIELDS))
                    self.assert_public(result)
                else:
                    self.assert_native_unknown(result, code)
                self.native.assert_called_once_with(9444)
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs["timeout"], 8)
                self.assertEqual(run.call_args.kwargs["env"], {})
        self.private_identity.assert_not_called()
        self.protocol.assert_not_called()

    def test_malformed_inventory_never_becomes_observed_absence(self):
        invalid = [None, {}, Mock(), {"listeners": Mock(), "processes": []},
                   {"listeners": None, "processes": []}, {"listeners": [], "processes": None},
                   {"listeners": {}, "processes": []}, {**self.inventory, "PRIVATE": "secret"},
                   {"listeners": [self.listener] * 17, "processes": []},
                   {"listeners": [], "processes": [self.proc] * 257}]
        for field, value in (("LocalPort", 9333), ("LocalPort", True), ("OwningProcess", 0),
                             ("OwningProcess", True), ("LocalAddress", None)):
            invalid.append({"listeners": [{**self.listener, field: value}], "processes": [self.proc]})
        for field, value in (("ProcessId", True), ("ParentProcessId", True), ("ParentProcessId", -1),
                             ("ParentProcessId", 2**32), ("SessionId", True), ("CommandLine", None),
                             ("CommandLine", "not JSON fixture argv"), ("OwnerSid", None), ("OwnerSid", "PRIVATE"),
                             ("CreationDate", ""), ("CreationDate", "PRIVATE"), ("CreationDate", "2026-99-99T00:00:00Z")):
            invalid.append({"listeners": [], "processes": [{**self.proc, field: value}]})
        invalid.extend([{"listeners": [], "processes": [self.proc, self.proc]},
                        {"listeners": [], "processes": [{**self.proc, "PRIVATE": "raw"}]}])
        for value in invalid:
            self.native.reset_mock()
            self.native.return_value = value
            result = self.observe()
            self.assert_native_unknown(result, "NATIVE_NORMALIZATION_FAILED")
            self.native.assert_called_once_with(9444)
        self.private_identity.assert_not_called()
        self.protocol.assert_not_called()

    def test_normalizer_exceptions_are_distinct_from_raw_query_failure(self):
        for error in (ValueError("PRIVATE argv"), OSError("PRIVATE normalization"),
                      RuntimeError("PRIVATE " * 8192)):
            self.native.reset_mock()
            with patch.object(hostops, "_cdp_9444_inventory", side_effect=error) as normalize:
                result = self.observe()
            self.assert_native_unknown(result, "NATIVE_NORMALIZATION_FAILED")
            self.native.assert_called_once_with(9444)
            normalize.assert_called_once_with(self.acquisition, self.inventory)
        self.private_identity.assert_not_called()
        self.protocol.assert_not_called()

    def test_unavailable_or_service_identity_cannot_attest_owner(self):
        for mock, values in ((self.token_identity, (None, "", "forged", "S-1-5-18")),
                             (self.private_identity, (None, "S-1-5-21-999-1001"))):
            original = mock.return_value
            for value in values:
                mock.return_value = value
                result = self.observe()
                self.assertEqual((result["status"], result["code"]), ("UNKNOWN", "OWNER_SESSION_UNATTESTED"))
                self.assertEqual(result["listener_count"], 1)
                self.assertIsNone(result["same_session_chrome_count"])
                self.assert_public(result)
            mock.return_value = original
        self.private_identity.side_effect = OSError("PRIVATE ACL")
        with patch.object(self.acquisition, "load_environment") as load:
            self.assertEqual(self.observe()["code"], "OWNER_SESSION_UNATTESTED")
            load.assert_not_called()
        self.protocol.assert_not_called()

    def test_protocol_observation_survives_missing_or_different_caller_session(self):
        for session, count in ((None, None), (True, None), (0, 0), (self.session + 1, 0)):
            with self.subTest(session=session):
                self.session_identity.return_value = session
                self.protocol.reset_mock()
                result = self.observe()
                self.assertEqual((result["status"], result["code"]), ("OBSERVED", "OWNER_SESSION_UNATTESTED"))
                self.assertEqual(result["same_session_chrome_count"], count)
                self.assertEqual(result["chrome_owned_loopback_count"], 1)
                self.assertTrue(result["devtools_protocol_ok"])
                self.assertFalse(result["infrastructure_ready"])
                self.protocol.assert_called_once()
                self.assert_public(result)
        self.interactive.assert_not_called()

    def test_missing_ambiguous_or_wrong_config_is_not_enrollment(self):
        self.config.unlink()
        self.assertEqual(self.observe()["code"], "UNTRUSTED_OWNER")
        self.config.write_text(json.dumps(self.config_value), encoding="utf-8")
        second = self.root / "chrome.json"
        second.write_text(json.dumps(self.config_value), encoding="utf-8")
        self.assertEqual(self.observe()["code"], "UNTRUSTED_OWNER")
        second.unlink()
        for changes in ({"cdp_endpoint": "http://127.0.0.1:9333"}, {"profile_directory": "Missing"},
                        {"exclusive_user_data": False}, {"user_data_dir": str(self.local)},
                        {"executable": "PRIVATE"}):
            self.config.write_text(json.dumps({**self.config_value, **changes}), encoding="utf-8")
            result = self.observe()
            self.assertEqual((result["status"], result["code"]), ("UNKNOWN", "UNTRUSTED_OWNER"))
            self.assert_public(result)
        for raw in ('PRIVATE invalid JSON', '{"version":1,"version":1}'):
            self.config.write_text(raw, encoding="utf-8")
            self.assertEqual(self.observe()["code"], "UNTRUSTED_OWNER")
        self.protocol.assert_not_called()

    def test_unsigned_chrome_never_reaches_protocol_read(self):
        self.signature.side_effect = self.acquisition.AcquisitionBlocked("PRIVATE signature")
        result = self.observe()
        self.assertEqual(result["code"], "UNTRUSTED_OWNER")
        self.assertIsNone(result["chrome_owned_loopback_count"])
        self.protocol.assert_not_called()
        self.assert_public(result)

    def test_verified_protocol_is_not_chat_a_or_send_proof(self):
        result = self.observe()
        self.assertEqual((result["status"], result["code"]), ("OBSERVED", "CDP_PROTOCOL_HEALTHY"))
        self.assertTrue(result["devtools_protocol_ok"])
        self.assertTrue(result["infrastructure_ready"])
        self.assertEqual(result["chrome_owned_loopback_count"], 1)
        self.assertEqual(result["same_session_chrome_count"], 1)
        self.assertEqual(self.native.call_count, 2)
        self.assertTrue(all(call.args == (9444,) for call in self.native.call_args_list))
        self.signature.assert_called_once()
        self.protocol.assert_called_once_with(self.signature.call_args.args[0])
        self.assert_public(result)

    def test_fixed_clean_profile_uses_ordinary_access_without_legacy_config(self):
        self.config.unlink()
        # Resolve the known-folder root so it matches the canonical fixture paths.
        self.local = self.local.resolve(strict=True)
        self.local_identity.return_value = self.local
        self.private_identity.return_value = "S-1-5-18"
        self.root = self.local / "AI-Commerce"
        clean = self.root / "WakeHub-9444-Clean"
        (clean / "Default").mkdir(parents=True)
        # Windows realpaths may differ from the spelling used to create a fixture.
        # CDP identity compares the native target against exact canonical paths.
        clean = clean.resolve(strict=True)
        binary = self.local / "Google" / "Chrome" / "Application" / "chrome.exe"
        binary.parent.mkdir(parents=True)
        binary.touch()
        binary = binary.resolve(strict=True)
        self.proc.update(ExecutablePath=str(binary), CommandLine=json.dumps([
            str(binary), "--user-data-dir=" + str(clean), "--profile-directory=Default",
            "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=9444",
        ]))
        with patch.object(self.acquisition, "_native_known_folder", return_value=self.local / "Program Files"), \
                patch.object(self.acquisition, "load_environment") as legacy:
            context = hostops._cdp_9444_private_context(
                self.acquisition, json.loads(self.proc["CommandLine"]))
            self.assertIsInstance(context[0], tuple)
            state, identity = self.acquisition._clean_inventory(
                *context[0], self.session, self.sid, inventory=self.inventory)
            self.assertEqual(state, "OWNED")
            self.assertEqual(identity[0], self.proc["ProcessId"])
            receipt = self.observe()
            self.assertEqual(receipt["code"], "CDP_PROTOCOL_HEALTHY")
            self.assert_public(receipt)
            self.assertEqual(self.protocol.call_args.args[0].user_data_dir, clean)

            self.native.reset_mock()
            self.signature.reset_mock()
            self.protocol.reset_mock()
            moved = {**self.proc, "SessionId": self.session + 1}
            receipt = self.observe({**self.inventory, "processes": [moved]})
            self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "OWNER_SESSION_UNATTESTED"))
            self.assertEqual(receipt["chrome_owned_loopback_count"], 1)
            self.assertEqual(receipt["same_session_chrome_count"], 0)
            self.assertTrue(receipt["devtools_protocol_ok"])
            self.assertFalse(receipt["infrastructure_ready"])
            self.assertEqual(self.native.call_args_list, [call(9444), call(9444)])
            self.signature.assert_called_once()
            self.protocol.assert_called_once_with(self.signature.call_args.args[0])
            self.assert_public(receipt)

            self.native.reset_mock()
            self.signature.reset_mock()
            self.protocol.reset_mock()
            foreign = {**moved, "OwnerSid": "S-1-5-21-999-1001"}
            receipt = self.observe({**self.inventory, "processes": [foreign]})
            self.assertEqual((receipt["status"], receipt["code"]), ("OBSERVED", "UNTRUSTED_OWNER"))
            self.assertIsNone(receipt["chrome_owned_loopback_count"])
            self.assertIsNone(receipt["devtools_protocol_ok"])
            self.assertFalse(receipt["infrastructure_ready"])
            self.native.assert_called_once_with(9444)
            self.signature.assert_not_called()
            self.protocol.assert_not_called()
            self.assert_public(receipt)

            self.native.reset_mock()
            self.token_identity.return_value = None
            receipt = self.observe(self.inventory)
            self.assertEqual((receipt["status"], receipt["code"]), ("UNKNOWN", "OWNER_SESSION_UNATTESTED"))
            self.assertIsNone(receipt["chrome_owned_loopback_count"])
            self.assertIsNone(receipt["devtools_protocol_ok"])
            self.assertFalse(receipt["infrastructure_ready"])
            self.native.assert_called_once_with(9444)
            self.signature.assert_not_called()
            self.protocol.assert_not_called()
            self.assert_public(receipt)
            self.private_identity.assert_not_called()
            legacy.assert_not_called()
        self.interactive.assert_not_called()

    def test_real_strict_protocol_checks_browser_protocol_and_websocket_without_attaching(self):
        valid = {"Browser": "Chrome/153.0", "Protocol-Version": "1.3",
                 "webSocketDebuggerUrl": "ws://127.0.0.1:9444/devtools/browser/PRIVATE"}
        self.protocol.side_effect = self.strict_probe
        invalid = [{}, {**valid, "Browser": "Other/1"}, {**valid, "Protocol-Version": "PRIVATE"},
                   {**valid, "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/PRIVATE"},
                   {**valid, "webSocketDebuggerUrl": "ws://evil.invalid:9444/devtools/browser/PRIVATE"}]
        with patch.object(self.acquisition, "build_opener") as opener:
            reply = opener.return_value.open.return_value.__enter__.return_value
            reply.status = 200
            for value in [valid, *invalid]:
                reply.read.return_value = json.dumps(value).encode()
                result = self.observe()
                self.assertEqual(result["code"], "CDP_PROTOCOL_HEALTHY" if value == valid else "CDP_PROTOCOL_FAILED")
                self.assert_public(result)
            for body in (b"bad JSON PRIVATE", b"x" * 8193):
                reply.read.return_value = body
                self.assertEqual(self.observe()["status"], "UNKNOWN")
            self.assertEqual(opener.return_value.open.call_args.args[0].full_url,
                             "http://127.0.0.1:9444/json/version")
            self.assertEqual(opener.return_value.open.call_args.args[0].get_method(), "GET")
            self.assertEqual(opener.return_value.open.call_args.kwargs["timeout"], 2)
            self.assertEqual(opener.call_args.args[0].proxies, {})
            self.assertIsInstance(opener.call_args.args[1], self.acquisition._NoRedirect)

    def test_protocol_failure_timeout_or_exception_is_unknown_without_retry(self):
        for error in (self.acquisition.AcquisitionBlocked("PRIVATE WS"), OSError("PRIVATE"),
                      subprocess.TimeoutExpired("PRIVATE", 2), ValueError("PRIVATE JSON")):
            self.protocol.reset_mock()
            self.protocol.side_effect = error
            result = self.observe()
            self.assertEqual((result["status"], result["code"]), ("UNKNOWN", "CDP_PROTOCOL_FAILED"))
            self.assertFalse(result["devtools_protocol_ok"])
            self.assertFalse(result["infrastructure_ready"])
            self.protocol.assert_called_once()
            self.assert_public(result)

    def test_observation_drift_prevents_http(self):
        same_profile = {**self.proc, "ProcessId": 4101, "CommandLine": json.dumps(self.argv[:3])}
        changed = [
            {"listeners": [], "processes": []},
            {"listeners": [self.listener], "processes": [{**self.proc, "CreationDate": "2026-11-15T09:00:00Z"}]},
            {"listeners": [self.listener], "processes": [self.proc, same_profile]},
        ]
        for case, current in enumerate(changed):
            self.native.reset_mock()
            self.native.side_effect = [self.inventory, current]
            with self.subTest(case=case), \
                    patch.object(self.acquisition, "evaluate", wraps=self.acquisition.evaluate) as evaluate:
                result = self.observe()
                self.assertEqual(result["status"], "UNKNOWN")
                self.assertEqual(result["code"], "TOPOLOGY_CHANGED")
                self.assertFalse(result["infrastructure_ready"])
                self.assert_public(result)
                self.assertEqual(self.native.call_count, 2)
                evaluate.assert_called_once()
        self.protocol.assert_not_called()

    def test_recheck_query_failure_is_unknown_without_stale_counts_or_retry(self):
        for error in (self.acquisition.AcquisitionBlocked("PRIVATE CIM"), OSError("PRIVATE"),
                      subprocess.TimeoutExpired("PRIVATE", 8), json.JSONDecodeError("PRIVATE", "x", 0),
                      UnicodeError("PRIVATE")):
            self.native.reset_mock()
            self.native.side_effect = [self.inventory, error]
            result = self.observe()
            self.assert_native_unknown(result, "NATIVE_RECHECK_QUERY_FAILED")
            self.assertEqual([call.args for call in self.native.call_args_list], [(9444,), (9444,)])
        self.protocol.assert_not_called()

    def test_recheck_malformed_inventory_is_distinct_from_query_failure(self):
        invalid = [None, {}, Mock(), {"listeners": [], "processes": None},
                   {"listeners": [{**self.listener, "LocalPort": 9333}], "processes": [self.proc]},
                   {"listeners": [], "processes": [{**self.proc, "CommandLine": "PRIVATE invalid JSON"}]},
                   {"listeners": [], "processes": [self.proc, self.proc]}]
        for value in invalid:
            self.native.reset_mock()
            self.native.side_effect = [self.inventory, value]
            result = self.observe()
            self.assert_native_unknown(result, "NATIVE_RECHECK_NORMALIZATION_FAILED")
            self.assertEqual([call.args for call in self.native.call_args_list], [(9444,), (9444,)])
        self.protocol.assert_not_called()

    def test_recheck_normalizer_failure_does_not_reuse_first_observation(self):
        normalize = hostops._cdp_9444_inventory
        initial = normalize(self.acquisition, self.inventory)
        with patch.object(hostops, "_cdp_9444_inventory",
                          side_effect=[initial, RuntimeError("PRIVATE " * 8192)]):
            result = self.observe()
        self.assert_native_unknown(result, "NATIVE_RECHECK_NORMALIZATION_FAILED")
        self.assertEqual(self.native.call_count, 2)
        self.protocol.assert_not_called()

    def test_recheck_identity_or_evaluation_failure_is_stage_only(self):
        for target, name, initial in (
            (hostops, "_cdp_9444_config_pin", hostops._cdp_9444_config_pin(self.config)),
            (self.acquisition, "evaluate", ("OWNED", self.proc["ProcessId"])),
        ):
            for error in (OSError("PRIVATE SID/path/token"), self.acquisition.AcquisitionBlocked("PRIVATE")):
                self.native.reset_mock()
                with patch.object(target, name, side_effect=[initial, error]) as recheck:
                    result = self.observe()
                self.assert_native_unknown(result, "NATIVE_RECHECK_FAILED")
                self.assertEqual(recheck.call_count, 2)
                self.assertEqual(self.native.call_count, 2)
        self.protocol.assert_not_called()

    def test_recheck_session_or_ownership_drift_retains_topology_changed(self):
        changed = {**self.inventory, "processes": [{**self.proc, "SessionId": self.session + 1}]}
        self.native.side_effect = [self.inventory, changed]
        result = self.observe()
        self.assertEqual((result["status"], result["code"]), ("UNKNOWN", "TOPOLOGY_CHANGED"))
        self.assert_public(result)
        self.native.side_effect = None
        with patch.object(self.acquisition, "evaluate", side_effect=[("OWNED", 4100), ("ABSENT", None)]):
            result = self.observe()
        self.assertEqual((result["status"], result["code"]), ("UNKNOWN", "TOPOLOGY_CHANGED"))
        self.assert_public(result)
        self.protocol.assert_not_called()

    def test_source_public_field_tamper_and_non_windows_fail_before_reads(self):
        for field in ("code", "listener_count", "devtools_protocol_ok", "exact_chat_verified", "wake_sent"):
            with patch.object(hostops, "PERSONAL_PUBLIC_FIELDS", hostops.PERSONAL_PUBLIC_FIELDS - {field}):
                with self.assertRaisesRegex(hostops.Denied, "PUBLIC_TRANSPORT_GAP"):
                    self.observe()
        with patch.object(hostops, "os", SimpleNamespace(name="posix")):
            with self.assertRaisesRegex(hostops.Denied, "CDP_TOPOLOGY_WINDOWS_ONLY"):
                self.observe()
        self.native.assert_not_called()
        self.protocol.assert_not_called()

    def test_read_never_calls_native_writes_launch_enrollment_or_send(self):
        from ai_commerce.remote import local_wake_entry
        with patch.object(hostops.subprocess, "run") as run, patch.object(hostops.subprocess, "Popen") as launch, \
                patch.object(hostops, "_git_write") as git_write, patch.object(hostops, "_git") as git_read, \
                patch.object(hostops.Path, "write_text") as write_text, patch.object(hostops.Path, "write_bytes") as write_bytes, \
                patch.object(self.acquisition, "run") as acquire, \
                patch.object(self.acquisition, "enroll_existing_9444") as enroll, \
                patch.object(self.acquisition, "verify_playwright_attach") as attach, \
                patch.object(local_wake_entry, "send_one") as send:
            self.assertEqual(self.observe()["code"], "CDP_PROTOCOL_HEALTHY")
            for forbidden in (run, launch, git_write, git_read, write_text, write_bytes, acquire, enroll, attach, send):
                forbidden.assert_not_called()


class HostOpsExecV1CaptureTests(unittest.IsolatedAsyncioTestCase):
    """Drive subprocess callbacks and cleanup without launching a process."""

    ARGV = ("test-powershell", "-Command", "-")
    SCRIPT = b"private script"

    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.calls = Mock()
        self.stdin = self.calls.stdin
        self.transport = self.calls.transport
        self.transport.get_pid.return_value = 42
        self.transport.get_pipe_transport.return_value = self.stdin
        self.transport.get_returncode.return_value = 23
        self.transport.close.side_effect = lambda: self.loop.call_soon(self.capture.connection_lost, None)
        self.calls.has_live_processes.return_value = False

        @contextmanager
        def job():
            try:
                yield self.calls.attach, self.calls.has_live_processes
            finally:
                self.calls.close_job()

        async def spawn(factory, *argv, **options):
            self.assertEqual(argv, self.ARGV)
            for name in ("stdin", "stdout", "stderr"):
                self.assertEqual(options[name], subprocess.PIPE)
            self.capture = factory()
            return self.transport, self.capture

        self.enterContext(patch.object(hostops, "_exec_v1_windows_job", job))
        self.enterContext(patch.object(self.loop, "subprocess_exec", spawn))
        self.enterContext(patch.object(hostops.subprocess, "Popen", side_effect=AssertionError("no native process")))

    async def test_streams_drain_past_combined_cap_with_bounded_retention(self):
        limit = 128
        stderr_chunk = b"E" * 4096
        stdout_prefix = b"small stdout"

        def produce():
            self.capture.pipe_data_received(2, stderr_chunk)
            self.assertEqual(len(self.capture.stderr), limit)
            self.capture.pipe_data_received(1, stdout_prefix)
            for _ in range(2000):
                self.capture.pipe_data_received(2, stderr_chunk)
                self.assertEqual(len(self.capture.stdout) + len(self.capture.stderr), limit)
            self.capture.connection_lost(None)

        self.stdin.close.side_effect = lambda: self.loop.call_soon(produce)
        result = await hostops._capture_hostops_exec_v1(self.ARGV, self.SCRIPT, 5, limit)
        self.assertEqual(result, hostops.HostOpsExecV1ProcessResult(
            23, stdout_prefix, b"E" * (limit - len(stdout_prefix)), True,
        ))
        self.assertLess(self.calls.mock_calls.index(call.attach(42)),
                        self.calls.mock_calls.index(call.stdin.write(self.SCRIPT)))
        self.calls.close_job.assert_called_once_with()
        self.transport.close.assert_called_once_with()
        self.stdin.abort.assert_not_called()

    async def test_exact_cap_and_stdout_overflow_after_stderr(self):
        for stdout, expected_stderr, truncated in ((b"aaa", b"bb", False), (b"aaaaaa", b"", True)):
            with self.subTest(stdout=stdout):
                def produce():
                    self.capture.pipe_data_received(2, b"bb")
                    self.capture.pipe_data_received(1, stdout)
                    self.capture.connection_lost(None)

                self.stdin.close.side_effect = produce
                result = await hostops._capture_hostops_exec_v1(self.ARGV, self.SCRIPT, 5, 5)
                self.assertEqual(result, hostops.HostOpsExecV1ProcessResult(
                    23, stdout[:5], expected_stderr, truncated,
                ))

    async def test_timeout_closes_job_and_reaps_transport_with_open_pipes(self):
        timeout = asyncio.timeout(None)

        def produce_without_eof():
            self.capture.pipe_data_received(2, b"busy child" * 20)
            timeout.reschedule(self.loop.time())

        self.stdin.close.side_effect = produce_without_eof
        with patch.object(hostops.asyncio, "timeout_at", return_value=timeout):
            with self.assertRaises(subprocess.TimeoutExpired) as expired:
                await hostops._capture_hostops_exec_v1(self.ARGV, self.SCRIPT, 5, 128)
        self.assertEqual(expired.exception.timeout, 5)
        self.assertEqual(self.calls.mock_calls[-3:], [
            call.close_job(), call.stdin.abort(), call.transport.close(),
        ])
        self.assertTrue(self.capture.closed.is_set())
        self.transport.get_returncode.assert_not_called()

    async def test_closed_pipes_with_live_child_still_hit_deadline(self):
        timeout = asyncio.timeout(None)
        self.stdin.close.side_effect = lambda: self.capture.connection_lost(None)

        def child_stays_alive():
            timeout.reschedule(self.loop.time())
            return True

        self.calls.has_live_processes.side_effect = child_stays_alive
        with patch.object(hostops.asyncio, "timeout_at", return_value=timeout):
            with self.assertRaises(subprocess.TimeoutExpired):
                await hostops._capture_hostops_exec_v1(self.ARGV, self.SCRIPT, 5, 128)
        self.assertEqual(self.calls.mock_calls[-3:], [
            call.transport.close(), call.has_live_processes(), call.close_job(),
        ])
        self.stdin.abort.assert_not_called()

    async def test_failed_job_attachment_closes_transport_without_writing(self):
        self.calls.attach.side_effect = OSError("job assignment failed")
        with self.assertRaisesRegex(OSError, "job assignment failed"):
            await hostops._capture_hostops_exec_v1(self.ARGV, self.SCRIPT, 5, 128)
        self.stdin.write.assert_not_called()
        self.assertEqual(self.calls.mock_calls[-3:], [
            call.close_job(), call.stdin.abort(), call.transport.close(),
        ])
        self.assertTrue(self.capture.closed.is_set())

    async def test_pipe_error_cannot_report_completion(self):
        def broken_pipe():
            self.capture.pipe_connection_lost(2, OSError("pipe read failed"))
            self.capture.connection_lost(None)

        self.stdin.close.side_effect = broken_pipe
        with self.assertRaisesRegex(OSError, "HOSTOPS_EXEC_PIPE_FAILED"):
            await hostops._capture_hostops_exec_v1(self.ARGV, self.SCRIPT, 5, 128)
        self.transport.get_returncode.assert_not_called()
        self.transport.close.assert_called_once_with()


class HostOpsExecV1Tests(unittest.TestCase):
    """Offline source-only tests for HOSTOPS_EXEC_V1; never invokes real PowerShell."""

    NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)
    SHA = "503e6085a0151c3de3af940d570a623f7210a81e"
    SID = "S-1-5-21-1000000001-2000000002-3000000003-1001"
    KEY = b"owner-private-hmac-key-0123456789abcdef"
    NATIVE_KEY = bytes(range(1, 33))

    def _runtime(self, **overrides):
        base = {
            "os_name": "nt",
            "runner_name": hostops.HOSTOPS_EXEC_V1_RUNNER_NAME,
            "session_id": 1,
            "elevated": False,
            "owner_sid": self.SID,
            "env": {"RUNNER_NAME": hostops.HOSTOPS_EXEC_V1_RUNNER_NAME},
        }
        base.update(overrides)
        return hostops.HostOpsExecV1RuntimeContext(**base)

    def _protected_actions_env(self, **overrides):
        env = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_EVENT_NAME": "issues",
            "GITHUB_REPOSITORY": hostops.REPO,
            "GITHUB_REPOSITORY_OWNER": hostops.OWNER,
            "GITHUB_ACTOR": hostops.OWNER,
            "GITHUB_TRIGGERING_ACTOR": hostops.OWNER,
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_WORKFLOW_REF": hostops.HOSTOPS_EXEC_V1_WORKFLOW_REF,
            "GITHUB_SHA": self.SHA,
            "GITHUB_WORKFLOW_SHA": self.SHA,
            "RUNNER_ENVIRONMENT": "self-hosted",
            "RUNNER_NAME": hostops.HOSTOPS_EXEC_V1_RUNNER_NAME,
            "HOSTOPS_EXEC_V1_PROTECTED_DISPATCH": "ENABLED",
        }
        env.update(overrides)
        return env

    def _enroll(self, state_root: Path):
        return hostops.enroll_hostops_exec_v1(
            enrollment_id="enroll-owner-01",
            source_sha=self.SHA,
            state_root=state_root,
            auth_key=self.KEY,
            runtime=self._runtime(),
            now=self.NOW,
        )

    def _issue_event(self, body, *, private=False, action="opened", state="open",
                     repo_name=hostops.REPO, repo_owner=hostops.OWNER,
                     sender=hostops.OWNER, issue_user=hostops.OWNER,
                     title=None, number=1201, extra_issue=None):
        issue = {
            "number": number,
            "state": state,
            "title": (hostops.HOSTOPS_EXEC_V1_TITLE + "routine task") if title is None else title,
            "user": {"login": issue_user},
            "body": body if type(body) is str else json.dumps(body),
        }
        if extra_issue:
            issue.update(extra_issue)
        return {
            "action": action,
            "repository": {
                "full_name": repo_name,
                "private": private,
                "owner": {"login": repo_owner},
            },
            "sender": {"login": sender},
            "issue": issue,
        }

    def _store_payload(self, enrollment, script_utf8: str) -> str:
        raw = script_utf8.encode("utf-8")
        digest = hostops._exec_v1_sha256(raw)
        (enrollment.payload_root / f"{digest}.ps1").write_bytes(raw)
        return digest

    def test_varied_benign_powershell_commands_run_after_enrollment_without_source_changes(self):
        self.assertIs(hostops.HOSTOPS_EXEC_V1_ENABLED_BY_DEFAULT, False)
        self.assertIs(hostops.HOSTOPS_EXEC_V1_DENYLIST_IS_SECURITY_BOUNDARY, False)
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "hostops-exec-state"
            enrollment, enroll_receipt = self._enroll(state_root)
            self.assertEqual((enroll_receipt["status"], enroll_receipt["code"]), ("ENROLLED", "ENROLLMENT_RECORDED"))
            self.assertTrue(enroll_receipt["enrolled"])
            self.assertFalse(enroll_receipt["executed"])
            self.assertFalse(enroll_receipt["denylist_security_claim"])
            self.assertNotIn(str(state_root), json.dumps(enroll_receipt))
            self.assertNotIn(self.KEY.decode("ascii"), json.dumps(enroll_receipt))

            loaded = hostops.load_hostops_exec_v1_enrollment(
                state_root / hostops.HOSTOPS_EXEC_V1_ENROLLMENT_FILENAME
            )
            self.assertEqual(loaded, enrollment)

            executed_scripts = []
            def fake_runner(script_utf8, timeout_seconds, max_output_bytes):
                executed_scripts.append((script_utf8, timeout_seconds, max_output_bytes))
                rc = 0 if "exit 3" not in script_utf8 else 3
                return hostops.HostOpsExecV1ProcessResult(
                    exit_code=rc,
                    stdout=f"OK:{script_utf8}".encode("utf-8"),
                    stderr=b"",
                )

            broker = hostops.HostOpsExecV1Broker(
                enrollment=loaded,
                runtime_inspector=self._runtime,
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=fake_runner,
                clock=lambda: self.NOW,
            )

            commands = [
                ("job-date-0001", "1" * 32, "PRIVATE_INLINE_UTF8", "Get-Date -Format o", 0, "EXECUTION_COMPLETED"),
                ("job-task-0002", "2" * 32, "PRIVATE_DIGEST", "Get-ScheduledTask -TaskName 'AI-Commerce-*'", 0, "EXECUTION_COMPLETED"),
                ("job-proc-0003", "3" * 32, "PRIVATE_DIGEST", "Get-Process chrome -ErrorAction SilentlyContinue", 0, "EXECUTION_COMPLETED"),
                ("job-exit-0004", "4" * 32, "PRIVATE_INLINE_UTF8", "Write-Output 'diag'; exit 3", 3, "EXECUTION_NONZERO_EXIT"),
            ]
            for job_id, nonce, mode, script, expected_rc, expected_code in commands:
                if mode == "PRIVATE_DIGEST":
                    digest = self._store_payload(enrollment, script)
                    req = hostops.build_hostops_exec_v1_request(
                        job_id=job_id, nonce=nonce, payload_mode=mode, script_sha256=digest, timeout_seconds=15
                    )
                else:
                    req = hostops.build_hostops_exec_v1_request(
                        job_id=job_id, nonce=nonce, payload_mode=mode, script_utf8=script, timeout_seconds=15
                    )
                token = hostops.sign_hostops_exec_v1_request(req, self.KEY)
                plan_receipt = broker.plan(req, auth_token=token)
                self.assertEqual((plan_receipt["status"], plan_receipt["code"]), ("PLANNED", "READY_TO_EXECUTE"))
                exec_receipt = broker.execute(req, auth_token=token)
                self.assertEqual((exec_receipt["status"], exec_receipt["code"]), ("EXECUTED", expected_code))
                self.assertTrue(exec_receipt["executed"])
                self.assertTrue(exec_receipt["readback_verified"])
                self.assertFalse(exec_receipt["cancelled"])
                self.assertEqual(exec_receipt["exit_code"], expected_rc)
                self.assertFalse(exec_receipt["public_script_echoed"])
                self.assertFalse(exec_receipt["public_output_echoed"])
                self.assertFalse(exec_receipt["denylist_security_claim"])
                self.assertNotIn(script, json.dumps(exec_receipt))

            self.assertEqual([item[0] for item in executed_scripts], [c[3] for c in commands])
            journal_bytes = enrollment.journal_path.read_bytes()
            for _, _, _, script, _, _ in commands:
                self.assertNotIn(script.encode("utf-8"), journal_bytes)

    def test_disabled_by_default_and_missing_or_revoked_enrollment_truthful_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "state"
            self.assertIsNone(
                hostops.load_hostops_exec_v1_enrollment(state_root / hostops.HOSTOPS_EXEC_V1_ENROLLMENT_FILENAME)
            )
            runner = Mock(side_effect=AssertionError("runner must not be called"))
            req = hostops.build_hostops_exec_v1_request(
                job_id="job-unenrolled-1", nonce="a" * 32, payload_mode="PRIVATE_DIGEST", script_sha256="b" * 64
            )
            unenrolled = hostops.HostOpsExecV1Broker(
                enrollment=None,
                runtime_inspector=self._runtime,
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=runner,
                clock=lambda: self.NOW,
            )
            token = hostops.sign_hostops_exec_v1_request(req, self.KEY)
            for receipt in (unenrolled.plan(req, auth_token=token), unenrolled.execute(req, auth_token=token)):
                self.assertEqual((receipt["status"], receipt["code"]), ("DISABLED", "BLOCKED_NOT_ENROLLED"))
                self.assertFalse(receipt["enrolled"])
                self.assertFalse(receipt["executed"])

            enrollment, _ = self._enroll(state_root)
            with self.assertRaisesRegex(hostops.Denied, "ALREADY_ENROLLED_NO_OVERWRITE"):
                self._enroll(state_root)

            disabled_enrollment = enrollment._replace(enabled=False)
            revoked_enrollment = enrollment._replace(revoked=True)
            for enr, expected_code in (
                (disabled_enrollment, "ENROLLMENT_DISABLED"),
                (revoked_enrollment, "ENROLLMENT_REVOKED"),
            ):
                broker = hostops.HostOpsExecV1Broker(
                    enrollment=enr,
                    runtime_inspector=self._runtime,
                    authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                    runner=runner,
                    clock=lambda: self.NOW,
                )
                receipt = broker.execute(req, auth_token=token)
                self.assertEqual((receipt["status"], receipt["code"]), ("DISABLED", expected_code))

            # Enrolled but missing local private payload must fail closed, never fall back.
            enrolled_broker = hostops.HostOpsExecV1Broker(
                enrollment=enrollment,
                runtime_inspector=self._runtime,
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=runner,
                clock=lambda: self.NOW,
            )
            missing_payload = enrolled_broker.execute(req, public_issue=True, issue_number=1201, auth_token=token)
            self.assertEqual((missing_payload["status"], missing_payload["code"]), ("REJECTED", "PRIVATE_PAYLOAD_UNAVAILABLE"))
            runner.assert_not_called()

    def test_owner_vs_foreign_actor_and_event_spoof_rejected(self):
        digest = hostops._exec_v1_sha256(b"Get-Date")
        valid_req = hostops.build_hostops_exec_v1_request(
            job_id="job-event-0001", nonce="c" * 32, payload_mode="PRIVATE_DIGEST", script_sha256=digest
        )
        ok_event = self._issue_event(valid_req, private=False)
        parsed = hostops.parse_hostops_exec_v1_event(ok_event)
        self.assertEqual(parsed["issue_number"], 1201)
        self.assertTrue(parsed["public_issue"])

        # Raw script in a public repository Issue is strictly forbidden.
        inline_req = hostops.build_hostops_exec_v1_request(
            job_id="job-inline-0001", nonce="d" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
        )
        with self.assertRaisesRegex(hostops.Denied, "PUBLIC_ISSUE_RAW_SCRIPT_DENIED"):
            hostops.parse_hostops_exec_v1_event(self._issue_event(inline_req, private=False))

        bad_events = [
            (self._issue_event(valid_req, sender="attacker"), "EVENT_OWNER_OR_REPO_DENIED"),
            (self._issue_event(valid_req, issue_user="attacker"), "EVENT_OWNER_OR_REPO_DENIED"),
            (self._issue_event(valid_req, repo_name="attacker/ai-commerce"), "EVENT_OWNER_OR_REPO_DENIED"),
            (self._issue_event(valid_req, repo_owner="attacker"), "EVENT_OWNER_OR_REPO_DENIED"),
            (self._issue_event(valid_req, action="edited"), "EVENT_SHAPE_OR_STATE_DENIED"),
            (self._issue_event(valid_req, state="closed"), "EVENT_SHAPE_OR_STATE_DENIED"),
            (self._issue_event(valid_req, title="[HOSTOPS WRITE] spoof"), "EVENT_SHAPE_OR_STATE_DENIED"),
            (self._issue_event(valid_req, extra_issue={"pull_request": {}}), "EVENT_SHAPE_OR_STATE_DENIED"),
            (self._issue_event({**valid_req, "command": "Get-Date"}), "REQUEST_INVALID"),
            (self._issue_event({**valid_req, "path": "payload.ps1"}), "REQUEST_INVALID"),
            (self._issue_event({**valid_req, "args": []}), "REQUEST_INVALID"),
            (self._issue_event('{"schema":"HOSTOPS_EXEC_V1","schema":"HOSTOPS_EXEC_V1"}'), "DUPLICATE_JSON_KEY"),
        ]
        for ev, expected_code in bad_events:
            with self.subTest(expected_code=expected_code):
                with self.assertRaisesRegex(hostops.Denied, expected_code):
                    hostops.parse_hostops_exec_v1_event(ev)

        with tempfile.TemporaryDirectory() as tmp:
            enrollment, _ = self._enroll(Path(tmp) / "state")
            self._store_payload(enrollment, "Get-Date")
            runner = Mock(side_effect=AssertionError("runner must not be called"))
            # Missing authenticator or wrong token fails closed.
            for authenticator, token in (
                (None, hostops.sign_hostops_exec_v1_request(valid_req, self.KEY)),
                (hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY), "0" * 64),
                (hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY), None),
                (hostops.make_hostops_exec_v1_hmac_authenticator(b"wrong-key-" + b"x" * 32),
                 hostops.sign_hostops_exec_v1_request(valid_req, self.KEY)),
            ):
                broker = hostops.HostOpsExecV1Broker(
                    enrollment=enrollment,
                    runtime_inspector=self._runtime,
                    authenticator=authenticator,
                    runner=runner,
                    clock=lambda: self.NOW,
                )
                receipt = broker.handle_event(ok_event, action="execute", auth_token=token)
                self.assertEqual((receipt["status"], receipt["code"]), ("REJECTED", "AUTHENTICATION_UNPROVEN"))
            runner.assert_not_called()

    def test_replay_duplicate_job_and_digest_tampering_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "state"
            enrollment, _ = self._enroll(state_root)
            calls = []
            def fake_runner(script_utf8, timeout_seconds, max_output_bytes):
                calls.append(script_utf8)
                return hostops.HostOpsExecV1ProcessResult(0, b"ok", b"")

            broker = hostops.HostOpsExecV1Broker(
                enrollment=enrollment,
                runtime_inspector=self._runtime,
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=fake_runner,
                clock=lambda: self.NOW,
            )
            req1 = hostops.build_hostops_exec_v1_request(
                job_id="job-unique-001", nonce="1" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
            )
            tok1 = hostops.sign_hostops_exec_v1_request(req1, self.KEY)
            self.assertEqual(broker.execute(req1, auth_token=tok1)["status"], "EXECUTED")
            self.assertEqual(len(calls), 1)

            # Duplicate job_id with fresh nonce rejected.
            dup_job = hostops.build_hostops_exec_v1_request(
                job_id="job-unique-001", nonce="2" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
            )
            dup_receipt = broker.execute(dup_job, auth_token=hostops.sign_hostops_exec_v1_request(dup_job, self.KEY))
            self.assertEqual((dup_receipt["status"], dup_receipt["code"]), ("REJECTED", "DUPLICATE_JOB_ID"))

            # Replayed nonce with new job_id rejected.
            replay_nonce = hostops.build_hostops_exec_v1_request(
                job_id="job-unique-002", nonce="1" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
            )
            rep_receipt = broker.execute(
                replay_nonce, auth_token=hostops.sign_hostops_exec_v1_request(replay_nonce, self.KEY)
            )
            self.assertEqual((rep_receipt["status"], rep_receipt["code"]), ("REJECTED", "REPLAY_DENIED"))

            # Tampered field breaks request_digest.
            tampered = {**req1, "timeout_seconds": 60}
            tampered_receipt = broker.execute(tampered, auth_token=tok1)
            self.assertEqual((tampered_receipt["status"], tampered_receipt["code"]), ("REJECTED", "REQUEST_DIGEST_MISMATCH"))

            # Mismatched enrollment pin on existing journal rejected.
            other_enrollment = enrollment._replace(enrollment_id="enroll-other-02")
            other_broker = hostops.HostOpsExecV1Broker(
                enrollment=other_enrollment,
                runtime_inspector=self._runtime,
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=fake_runner,
                clock=lambda: self.NOW,
            )
            fresh_req = hostops.build_hostops_exec_v1_request(
                job_id="job-unique-003", nonce="3" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
            )
            pin_receipt = other_broker.execute(
                fresh_req, auth_token=hostops.sign_hostops_exec_v1_request(fresh_req, self.KEY)
            )
            self.assertEqual((pin_receipt["status"], pin_receipt["code"]), ("REJECTED", "ENROLLMENT_PIN_MISMATCH"))
            self.assertEqual(len(calls), 1)

    def test_wrong_session_elevated_non_windows_and_ef02_runner_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "state"
            # Enrollment itself refuses CI, EF02, Session 0, elevation, and service SIDs.
            for bad_runtime, expected_code in (
                (self._runtime(os_name="posix"), "WINDOWS_ONLY"),
                (self._runtime(runner_name="AI-COMMERCE-EF02-01"), "WRONG_RUNNER_FORBIDDEN"),
                (self._runtime(runner_name="AI-COMMERCE-EF02-02"), "WRONG_RUNNER_FORBIDDEN"),
                (self._runtime(session_id=0), "WRONG_SESSION_OR_ELEVATED"),
                (self._runtime(elevated=True), "WRONG_SESSION_OR_ELEVATED"),
                (self._runtime(owner_sid="S-1-5-18"), "OWNER_SID_MISMATCH"),
                (self._runtime(env={"GITHUB_ACTIONS": "true", "RUNNER_NAME": hostops.HOSTOPS_EXEC_V1_RUNNER_NAME}),
                 "SOURCE_CI_EXECUTION_FORBIDDEN"),
                (self._runtime(env={"AI_COMMERCE_GIT_GUARD_ACTIVE": "1", "RUNNER_NAME": hostops.HOSTOPS_EXEC_V1_RUNNER_NAME}),
                 "SOURCE_CI_EXECUTION_FORBIDDEN"),
            ):
                with self.subTest(enroll_code=expected_code):
                    with self.assertRaisesRegex(hostops.Denied, expected_code):
                        hostops.enroll_hostops_exec_v1(
                            enrollment_id="enroll-bad-01",
                            source_sha=self.SHA,
                            state_root=state_root,
                            auth_key=self.KEY,
                            runtime=bad_runtime,
                            now=self.NOW,
                        )

            enrollment, _ = self._enroll(state_root)
            req = hostops.build_hostops_exec_v1_request(
                job_id="job-session-01", nonce="a" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
            )
            token = hostops.sign_hostops_exec_v1_request(req, self.KEY)
            runner = Mock(side_effect=AssertionError("runner must not execute"))
            for bad_runtime, expected_code in (
                (self._runtime(os_name="posix"), "WINDOWS_ONLY"),
                (self._runtime(runner_name="AI-COMMERCE-EF02-02"), "WRONG_RUNNER_FORBIDDEN"),
                (self._runtime(session_id=0), "WRONG_SESSION_OR_ELEVATED"),
                (self._runtime(elevated=True), "WRONG_SESSION_OR_ELEVATED"),
                (self._runtime(owner_sid="S-1-5-21-9-9-9-1001"), "OWNER_SID_MISMATCH"),
                (self._runtime(env={"PYTEST_CURRENT_TEST": "tests/test_hostops_personal.py"}),
                 "SOURCE_CI_EXECUTION_FORBIDDEN"),
            ):
                broker = hostops.HostOpsExecV1Broker(
                    enrollment=enrollment,
                    runtime_inspector=lambda rt=bad_runtime: rt,
                    authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                    runner=runner,
                    clock=lambda: self.NOW,
                )
                receipt = broker.execute(req, auth_token=token)
                self.assertEqual((receipt["status"], receipt["code"]), ("REJECTED", expected_code))
            runner.assert_not_called()

    def test_malformed_and_oversized_payloads_rejected_and_output_bounded(self):
        with self.assertRaisesRegex(hostops.Denied, "PAYLOAD_OVERSIZED_OR_INVALID"):
            hostops.build_hostops_exec_v1_request(
                job_id="job-oversize-1", nonce="a" * 32, payload_mode="PRIVATE_INLINE_UTF8",
                script_utf8="A" * (hostops.HOSTOPS_EXEC_V1_MAX_SCRIPT_BYTES + 1),
            )
        with self.assertRaisesRegex(hostops.Denied, "PAYLOAD_OVERSIZED_OR_INVALID"):
            hostops.build_hostops_exec_v1_request(
                job_id="job-nulbyte-1", nonce="a" * 32, payload_mode="PRIVATE_INLINE_UTF8",
                script_utf8="Get-Date\x00",
            )
        with self.assertRaisesRegex(hostops.Denied, "PAYLOAD_DIGEST_MISMATCH"):
            hostops.build_hostops_exec_v1_request(
                job_id="job-digest-01", nonce="a" * 32, payload_mode="PRIVATE_INLINE_UTF8",
                script_utf8="Get-Date", script_sha256="0" * 64,
            )
        for bad_timeout in (0, -5, 121, True):
            with self.assertRaisesRegex(hostops.Denied, "REQUEST_INVALID"):
                hostops.build_hostops_exec_v1_request(
                    job_id="job-timeout-1", nonce="a" * 32, payload_mode="PRIVATE_DIGEST",
                    script_sha256="a" * 64, timeout_seconds=bad_timeout,
                )
        with self.assertRaisesRegex(hostops.Denied, "AUTHORITY_TIER_DENIED"):
            hostops.build_hostops_exec_v1_request(
                job_id="job-tier2-001", nonce="a" * 32, payload_mode="PRIVATE_DIGEST",
                script_sha256="a" * 64, authority_tier=hostops.HOSTOPS_EXEC_V1_AUTHORITY_TIER_EXTERNAL,
            )
        with self.assertRaisesRegex(hostops.Denied, "WRONG_SESSION_OR_ELEVATED"):
            hostops.build_hostops_exec_v1_request(
                job_id="job-sess0-001", nonce="a" * 32, payload_mode="PRIVATE_DIGEST",
                script_sha256="a" * 64, intended_session="SESSION_0",
            )
        with self.assertRaisesRegex(hostops.Denied, "PAYLOAD_OVERSIZED_OR_INVALID"):
            hostops.parse_hostops_exec_v1_request(b"{" + b" " * (hostops.HOSTOPS_EXEC_V1_MAX_EVENT_BYTES + 5) + b"}")

        # Verify bounded output truncation on oversized stdout.
        with tempfile.TemporaryDirectory() as tmp:
            enrollment, _ = self._enroll(Path(tmp) / "state")
            huge_stdout = b"S" * (hostops.HOSTOPS_EXEC_V1_MAX_OUTPUT_BYTES + 1024)
            broker = hostops.HostOpsExecV1Broker(
                enrollment=enrollment,
                runtime_inspector=self._runtime,
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=lambda *_: hostops.HostOpsExecV1ProcessResult(0, huge_stdout, b"stderr-data"),
                clock=lambda: self.NOW,
            )
            req = hostops.build_hostops_exec_v1_request(
                job_id="job-bounded-01", nonce="b" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
            )
            receipt = broker.execute(req, auth_token=hostops.sign_hostops_exec_v1_request(req, self.KEY))
            self.assertEqual(receipt["status"], "EXECUTED")
            self.assertEqual(receipt["output_bytes"], hostops.HOSTOPS_EXEC_V1_MAX_OUTPUT_BYTES)
            self.assertTrue(receipt["output_truncated"])

    def test_runner_truncation_metadata_survives_in_closed_code_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            enrollment, _ = self._enroll(Path(tmp) / "state")
            stdout = b"private stdout"
            stderr = b"E" * (hostops.HOSTOPS_EXEC_V1_MAX_OUTPUT_BYTES - len(stdout))
            runner = Mock(return_value=hostops.HostOpsExecV1ProcessResult(23, stdout, stderr, True))
            broker = hostops.HostOpsExecV1Broker(
                enrollment=enrollment,
                runtime_inspector=self._runtime,
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=runner,
                clock=lambda: self.NOW,
            )
            req = hostops.build_hostops_exec_v1_request(
                job_id="job-runner-cap-01", nonce="b" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
            )
            receipt = broker.execute(req, auth_token=hostops.sign_hostops_exec_v1_request(req, self.KEY))
            self.assertEqual((receipt["status"], receipt["code"], receipt["exit_code"]),
                             ("EXECUTED", "EXECUTION_NONZERO_EXIT", 23))
            self.assertEqual(receipt["output_bytes"], hostops.HOSTOPS_EXEC_V1_MAX_OUTPUT_BYTES)
            self.assertTrue(receipt["output_truncated"])
            self.assertEqual(receipt["stdout_sha256"], hashlib.sha256(stdout).hexdigest())
            self.assertEqual(receipt["stderr_sha256"], hashlib.sha256(stderr).hexdigest())
            self.assertNotIn(stdout.decode(), json.dumps(receipt))

    def test_malformed_capture_metadata_holds_without_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            enrollment, _ = self._enroll(Path(tmp) / "state")
            runner = Mock(return_value=hostops.HostOpsExecV1ProcessResult(0, b"private", b"", 1))
            broker = hostops.HostOpsExecV1Broker(
                enrollment=enrollment,
                runtime_inspector=self._runtime,
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=runner,
                clock=lambda: self.NOW,
            )
            req = hostops.build_hostops_exec_v1_request(
                job_id="job-malformed-01", nonce="b" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
            )
            token = hostops.sign_hostops_exec_v1_request(req, self.KEY)
            receipt = broker.execute(req, auth_token=token)
            self.assertEqual((receipt["status"], receipt["code"]),
                             ("UNKNOWN_EFFECT", "READBACK_UNVERIFIED_UNKNOWN_EFFECT"))
            for field in ("exit_code", "stdout_sha256", "stderr_sha256"):
                self.assertIsNone(receipt[field])
            self.assertEqual(broker.execute(req, auth_token=token)["code"], "UNKNOWN_EFFECT_HOLD")
            runner.assert_called_once()

    def test_unknown_effect_cancellation_readback_distinction_and_no_auto_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Case 1: Pre-spawn cancellation -> REJECTED (cancelled=True), no runner call, no UNKNOWN_EFFECT poison.
            state1 = Path(tmp) / "state1"
            enr1, _ = self._enroll(state1)
            runner1 = Mock(side_effect=subprocess.TimeoutExpired(["powershell.exe"], 5))
            broker1 = hostops.HostOpsExecV1Broker(
                enrollment=enr1,
                runtime_inspector=self._runtime,
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=runner1,
                clock=lambda: self.NOW,
            )
            req_pre = hostops.build_hostops_exec_v1_request(
                job_id="job-cancel-pre", nonce="1" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
            )
            pre_receipt = broker1.execute(
                req_pre, auth_token=hostops.sign_hostops_exec_v1_request(req_pre, self.KEY), cancel_before_spawn=True
            )
            self.assertEqual((pre_receipt["status"], pre_receipt["code"]), ("REJECTED", "CANCELLED_BEFORE_EXECUTION"))
            self.assertTrue(pre_receipt["cancelled"])
            self.assertFalse(pre_receipt["executed"])
            self.assertFalse(pre_receipt["readback_verified"])
            runner1.assert_not_called()

            # Case 2: Post-spawn timeout -> UNKNOWN_EFFECT (cancelled=True, readback_verified=False).
            req_to = hostops.build_hostops_exec_v1_request(
                job_id="job-timeout-02", nonce="2" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Start-Sleep 99"
            )
            to_receipt = broker1.execute(req_to, auth_token=hostops.sign_hostops_exec_v1_request(req_to, self.KEY))
            self.assertEqual(
                (to_receipt["status"], to_receipt["code"]),
                ("UNKNOWN_EFFECT", "EXECUTION_CANCELLED_OR_TIMED_OUT_UNKNOWN_EFFECT"),
            )
            self.assertTrue(to_receipt["cancelled"])
            self.assertFalse(to_receipt["readback_verified"])
            self.assertEqual(runner1.call_count, 1)

            # Subsequent job must NOT auto-replay or proceed past UNKNOWN_EFFECT.
            req_after = hostops.build_hostops_exec_v1_request(
                job_id="job-after-unk1", nonce="3" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
            )
            hold_receipt = broker1.execute(req_after, auth_token=hostops.sign_hostops_exec_v1_request(req_after, self.KEY))
            self.assertEqual((hold_receipt["status"], hold_receipt["code"]), ("UNKNOWN_EFFECT", "UNKNOWN_EFFECT_HOLD"))
            self.assertEqual(runner1.call_count, 1)

            # Case 3: Post-execution readback failure -> UNKNOWN_EFFECT (cancelled=False, readback_verified=False).
            state2 = Path(tmp) / "state2"
            enr2, _ = self._enroll(state2)
            runner2 = Mock(return_value=hostops.HostOpsExecV1ProcessResult(0, b"done", b""))
            broker2 = hostops.HostOpsExecV1Broker(
                enrollment=enr2,
                runtime_inspector=self._runtime,
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=runner2,
                readback_verifier=lambda _: False,
                clock=lambda: self.NOW,
            )
            req_rb = hostops.build_hostops_exec_v1_request(
                job_id="job-readback-1", nonce="4" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
            )
            rb_receipt = broker2.execute(req_rb, auth_token=hostops.sign_hostops_exec_v1_request(req_rb, self.KEY))
            self.assertEqual((rb_receipt["status"], rb_receipt["code"]), ("UNKNOWN_EFFECT", "READBACK_UNVERIFIED_UNKNOWN_EFFECT"))
            self.assertFalse(rb_receipt["cancelled"])
            self.assertFalse(rb_receipt["readback_verified"])
            # Next job blocked by UNKNOWN_EFFECT_HOLD.
            req_rb2 = hostops.build_hostops_exec_v1_request(
                job_id="job-readback-2", nonce="5" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8="Get-Date"
            )
            hold2 = broker2.execute(req_rb2, auth_token=hostops.sign_hostops_exec_v1_request(req_rb2, self.KEY))
            self.assertEqual((hold2["status"], hold2["code"]), ("UNKNOWN_EFFECT", "UNKNOWN_EFFECT_HOLD"))
            self.assertEqual(runner2.call_count, 1)

    def test_no_raw_secret_log_profile_websocket_or_trace_leakage(self):
        secrets_list = [
            "SECRET_PS_SCRIPT_BODY",
            "SECRET_STDOUT_CREDENTIAL",
            "SECRET_STDERR_STACKTRACE",
            "ws://127.0.0.1:9444/devtools/browser/PRIVATE_WS_ID",
            "C:\\Users\\Owner\\AppData\\Local\\Google\\Chrome\\User Data",
            self.KEY.decode("ascii"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "private-hostops-state"
            enrollment, enroll_receipt = self._enroll(state_root)
            script = f"# {secrets_list[0]} {secrets_list[3]} {secrets_list[4]}"
            broker = hostops.HostOpsExecV1Broker(
                enrollment=enrollment,
                runtime_inspector=self._runtime,
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=lambda *_: hostops.HostOpsExecV1ProcessResult(
                    0,
                    (secrets_list[1] + " " + secrets_list[3]).encode("utf-8"),
                    (secrets_list[2] + " " + secrets_list[4]).encode("utf-8"),
                ),
                clock=lambda: self.NOW,
            )
            req = hostops.build_hostops_exec_v1_request(
                job_id="job-secret-001", nonce="e" * 32, payload_mode="PRIVATE_INLINE_UTF8", script_utf8=script
            )
            exec_receipt = broker.execute(req, auth_token=hostops.sign_hostops_exec_v1_request(req, self.KEY))
            # Also test exception path does not leak traceback/exception string.
            state_err = Path(tmp) / "private-hostops-err"
            enr_err, _ = self._enroll(state_err)
            err_broker = hostops.HostOpsExecV1Broker(
                enrollment=enr_err,
                runtime_inspector=self._runtime,
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=Mock(side_effect=RuntimeError(" ".join(secrets_list))),
                clock=lambda: self.NOW,
            )
            err_receipt = err_broker.execute(req, auth_token=hostops.sign_hostops_exec_v1_request(req, self.KEY))
            for receipt in (enroll_receipt, exec_receipt, err_receipt):
                wire = json.dumps(receipt)
                for marker in secrets_list:
                    self.assertNotIn(marker, wire)
                self.assertNotIn(str(state_root), wire)
                self.assertNotIn(self.SID, wire)
            journal_bytes = enrollment.journal_path.read_bytes()
            for marker in secrets_list:
                self.assertNotIn(marker.encode("utf-8"), journal_bytes)

            # Validator rejects tampered receipts claiming denylist security or echoing script/output.
            for bad_patch in (
                {"denylist_security_claim": True},
                {"public_script_echoed": True},
                {"public_output_echoed": True},
                {"elevated_token": True},
                {"stdout": "raw"},
                {"script_utf8": "raw"},
            ):
                with self.assertRaisesRegex(hostops.Denied, "REQUEST_INVALID"):
                    hostops.validate_hostops_exec_v1_receipt({**exec_receipt, **bad_patch})

    def test_old_read_write_backward_compatibility_and_dispatch_isolation(self):
        # Legacy READ and WRITE parsing remains unchanged.
        self.assertEqual(hostops.parse_event(event("read", "inventory", {}), "read")["operation"], "inventory")
        self.assertEqual(
            hostops.parse_event(event("read", "standing_read_diagnostics", {}), "read")["operation"],
            "standing_read_diagnostics",
        )
        self.assertEqual(
            hostops.parse_event(
                event("write", "create_text", {
                    "root_id": "scratch", "relative_path": "hostops-personal-r7.txt", "content_utf8": "ok"
                }),
                "write",
            )["operation"],
            "create_text",
        )
        # Legacy parse_event rejects HOSTOPS_EXEC_V1 events/operations in both read and write modes.
        for mode in ("read", "write"):
            with self.assertRaises(hostops.Denied):
                hostops.parse_event(event(mode, "HOSTOPS_EXEC_V1", {}), mode)
        # Legacy main() CLI does not accept exec mode.
        with patch.object(hostops.sys, "argv", ["personal.py", "--mode", "exec", "--output", "out.json"]):
            with self.assertRaises(SystemExit) as exited:
                hostops.main()
            self.assertNotEqual(exited.exception.code, 0)
        # Any separate Exec job must keep its dispatch out of the legacy job.
        workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
        legacy_job = re.search(r"(?ms)^  hostops-personal:\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)", workflow).group(1)
        for marker in ("[HOSTOPS EXEC]", "HOSTOPS_EXEC_V1", "--hostops-exec-v1", "hostops_exec_v1_cli"):
            self.assertNotIn(marker, legacy_job)

    def test_exec_v1_selects_verified_powershell_with_utf8_after_runtime_gates(self):
        env = {"RUNNER_NAME": hostops.HOSTOPS_EXEC_V1_RUNNER_NAME, "GITHUB_TOKEN": "PRIVATE"}
        result = hostops.HostOpsExecV1ProcessResult(0, b"", b"", False)
        script = "Write-Output 'Việt'"
        with patch.object(hostops, "os", SimpleNamespace(name="nt", environ=env)), patch.object(
            hostops, "_exec_v1_source_ci", return_value=False
        ), patch.object(hostops, "_default_hostops_exec_v1_runtime") as runtime, patch.object(
            hostops, "_verify_hostops_exec_v1_runtime"
        ) as verify, patch.object(acquisition, "_powershell", return_value=TEST_PWSH) as resolve, patch.object(
            hostops.asyncio, "Runner", create=True
        ) as runner, patch.object(hostops.asyncio, "ProactorEventLoop", create=True), patch.object(
            hostops, "_capture_hostops_exec_v1", new=Mock(return_value=result)
        ) as capture:
            runner.return_value.__enter__.return_value.run.return_value = result
            self.assertIs(hostops._default_hostops_exec_v1_runner(script, 5, 1024), result)
            verify.assert_called_once_with(runtime.return_value, require_protected_workflow=True)
            argv, stdin, timeout, limit = capture.call_args.args
            self.assertEqual(argv[:4], (TEST_PWSH, "-NoProfile", "-NonInteractive", "-Command"))
            self.assertIn("[Console]::InputEncoding", argv[4])
            self.assertIn("[Console]::OutputEncoding", argv[4])
            self.assertEqual((stdin, timeout, limit), (script.encode("utf-8"), 5, 1024))
            self.assertEqual(capture.call_args.kwargs["child_env"], {})
            resolve.side_effect = acquisition.AcquisitionBlocked("PRIVATE_BINARY")
            runner.reset_mock()
            with self.assertRaisesRegex(hostops.Denied, "^PROTECTED_HOSTOPS_ONLY$"):
                hostops._default_hostops_exec_v1_runner(script, 5, 1024)
            runner.assert_not_called()
            capture.assert_called_once()

    def test_source_ci_no_native_effect_and_future_cli_interface_contract(self):
        # Exercise each guard without modifying the executor's real environment.
        with patch.object(hostops.asyncio, "Runner", side_effect=AssertionError("no native event loop")) as native:
            for bad_env, code in (
                ({"AI_COMMERCE_GIT_GUARD_ENABLED": "1", "RUNNER_NAME": hostops.HOSTOPS_EXEC_V1_RUNNER_NAME},
                 "SOURCE_CI_EXECUTION_FORBIDDEN"),
                ({"PYTEST_CURRENT_TEST": "x", "RUNNER_NAME": hostops.HOSTOPS_EXEC_V1_RUNNER_NAME},
                 "SOURCE_CI_EXECUTION_FORBIDDEN"),
                ({"RUNNER_NAME": "AI-COMMERCE-EF02-02"}, "SOURCE_CI_EXECUTION_FORBIDDEN"),
                ({"GITHUB_ACTIONS": "true", "RUNNER_NAME": hostops.HOSTOPS_EXEC_V1_RUNNER_NAME},
                 "PROTECTED_WORKFLOW_DISPATCH_DISABLED"),
            ):
                with patch.object(hostops, "os", SimpleNamespace(name="nt", environ=bad_env)):
                    with patch.object(hostops, "sys", SimpleNamespace(modules={})):
                        with self.assertRaisesRegex(hostops.Denied, code):
                            hostops._default_hostops_exec_v1_runner("Get-Date", 5, 1024)
            native.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            enrollment, _ = self._enroll(state_root)
            digest = self._store_payload(enrollment, "Get-Date -Format o")
            req = hostops.build_hostops_exec_v1_request(
                job_id="job-cli-00001", nonce="f" * 32, payload_mode="PRIVATE_DIGEST", script_sha256=digest
            )
            token = hostops.sign_hostops_exec_v1_request(req, self.KEY)
            event_file = root / "event.json"
            event_file.write_text(json.dumps(self._issue_event(req, private=False)), encoding="utf-8")
            out_file = root / "receipt.json"

            # Source CI is refused before output paths, enrollment or the event are touched.
            with redirect_stdout(io.StringIO()) as stdout:
                rc = hostops.hostops_exec_v1_cli(
                    ["--action", "execute", "--event", str(event_file), "--output", str(out_file)],
                    env={"RUNNER_NAME": "AI-COMMERCE-EF02-02"},
                )
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(stdout.getvalue())["code"], "SOURCE_CI_EXECUTION_FORBIDDEN")
            self.assertFalse(out_file.exists())

            # GitHub Actions without protected dispatch flag fails closed with DISABLED.
            no_dispatch_env = self._protected_actions_env(HOSTOPS_EXEC_V1_PROTECTED_DISPATCH="OFF")
            blocked_broker = hostops.HostOpsExecV1Broker(
                enrollment=enrollment,
                runtime_inspector=lambda: self._runtime(env=no_dispatch_env),
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=Mock(side_effect=AssertionError("must not execute")),
                clock=lambda: self.NOW,
                require_protected_workflow=True,
            )
            rc = hostops.hostops_exec_v1_cli(
                ["--action", "execute", "--event", str(event_file), "--output", str(out_file)],
                env={**no_dispatch_env, "HOSTOPS_EXEC_V1_AUTH_TOKEN": token},
                broker=blocked_broker,
            )
            self.assertEqual(rc, 2)
            blocked_receipt = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(
                (blocked_receipt["status"], blocked_receipt["code"]),
                ("DISABLED", "PROTECTED_WORKFLOW_DISPATCH_DISABLED"),
            )

            # Future protected workflow env + enrolled broker + valid HMAC plans and executes cleanly.
            dispatch_env = self._protected_actions_env(HOSTOPS_EXEC_V1_AUTH_TOKEN=token)
            source = self.enterContext(patch.object(hostops, "_exec_v1_verify_source"))
            runner = Mock(return_value=hostops.HostOpsExecV1ProcessResult(0, b"2026-11-20T10:00:00Z", b""))
            ready_broker = hostops.HostOpsExecV1Broker(
                enrollment=enrollment,
                runtime_inspector=lambda: self._runtime(env=dispatch_env),
                authenticator=hostops.make_hostops_exec_v1_hmac_authenticator(self.KEY),
                runner=runner,
                clock=lambda: self.NOW,
                require_protected_workflow=True,
            )
            rc_plan = hostops.hostops_exec_v1_cli(
                ["--action", "plan", "--event", str(event_file), "--output", str(out_file)],
                env=dispatch_env,
                broker=ready_broker,
            )
            self.assertEqual(rc_plan, 0)
            self.assertEqual(json.loads(out_file.read_text(encoding="utf-8"))["status"], "PLANNED")
            runner.assert_not_called()

            rc_exec = hostops.hostops_exec_v1_cli(
                ["--action", "execute", "--event", str(event_file), "--output", str(out_file)],
                env=dispatch_env,
                broker=ready_broker,
            )
            self.assertEqual(rc_exec, 0)
            done = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual((done["status"], done["code"]), ("EXECUTED", "EXECUTION_COMPLETED"))
            self.assertEqual(done["issue_number"], 1201)
            self.assertEqual(source.call_args_list, [call(self.SHA, enrollment_sha=self.SHA)] * 2)
            runner.assert_called_once_with("Get-Date -Format o", 30, hostops.HOSTOPS_EXEC_V1_MAX_OUTPUT_BYTES)

    def _exec_cli_receipt(self, argv, *, via_main=False, **kwargs):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            if via_main:
                with patch.object(hostops.sys, "argv", ["personal.py", "--hostops-exec-v1", *argv]):
                    code = hostops.main()
            else:
                code = hostops.hostops_exec_v1_cli(argv, **kwargs)
        self.assertEqual(stderr.getvalue(), "")
        receipt = hostops.validate_hostops_exec_v1_receipt(json.loads(stdout.getvalue()))
        self.assertEqual(stdout.getvalue(), hostops._exec_v1_canonical(receipt).decode("ascii") + "\n")
        return code, receipt

    def _attended_exec_cli(self, action, extra=(), data=None):
        output = io.StringIO()
        stdin = SimpleNamespace(isatty=lambda: data is None, buffer=io.BytesIO(data or b""))
        with (redirect_stdout(output), patch.object(hostops.sys, "stdin", stdin),
              patch.object(output, "isatty", return_value=True)):
            rc = hostops.hostops_exec_v1_cli(["--action", action, *extra], env={})
        return rc, hostops.validate_hostops_exec_v1_receipt(json.loads(output.getvalue()))

    def _enroll_legacy_native(self, root, state):
        enrollment, _ = hostops.enroll_hostops_exec_v1(
            enrollment_id="a" * 32, source_sha=self.SHA, state_root=root, auth_key=self.NATIVE_KEY, runtime=state,
        )
        (root / hostops._EXEC_V1_KEY_FILENAME).write_bytes(self.NATIVE_KEY)
        journal = hostops.HostOpsExecV1Journal(enrollment.journal_path)
        with journal._session() as db:
            db.execute("INSERT INTO enrollment_pin VALUES (1,?,?,?)",
                       (enrollment.enrollment_id, enrollment.owner_sid, self.SHA))
        return enrollment, journal

    def test_native_runtime_disregards_spoofed_token_and_runner_environment(self):
        env = self._protected_actions_env(USER_SID=self.SID, SESSIONNAME="Console", HOSTOPS_ELEVATED="false")
        sid = self.SID
        with (patch.object(hostops, "os", SimpleNamespace(name="nt", environ=env)),
              patch.object(hostops.sys, "version_info", (3, 14)),
              patch.object(hostops, "_exec_v1_source_ci", return_value=False),
              patch.object(hostops, "_exec_v1_interactive_token", return_value=(4, False, sid, sid)) as token,
              patch.object(hostops, "_exec_v1_runner_lineage", return_value=hostops.HOSTOPS_EXEC_V1_RUNNER_NAME) as lineage):
            ctx = hostops._default_hostops_exec_v1_runtime(env)
            hostops._verify_hostops_exec_v1_runtime(ctx, expected_owner_sid=sid, require_protected_workflow=True)
            lineage.assert_called_once_with(4, sid)

            for facts, code in (
                ((0, False, sid, sid), "WRONG_SESSION_OR_ELEVATED"),
                ((4, True, sid, sid), "WRONG_SESSION_OR_ELEVATED"),
                ((4, False, sid, sid + "9"), "OWNER_SID_MISMATCH"),
                ((4, False, "", ""), "OWNER_SID_MISMATCH"),
            ):
                with self.subTest(facts=facts), self.assertRaisesRegex(hostops.Denied, code):
                    token.return_value = facts
                    hostops._default_hostops_exec_v1_runtime(env)
            token.side_effect = OSError("native token required")
            with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
                hostops._default_hostops_exec_v1_runtime(env)
            token.side_effect = None
            token.return_value = (4, False, sid, sid)
            lineage.return_value = "OTHER"
            with self.assertRaisesRegex(hostops.Denied, "WRONG_RUNNER_FORBIDDEN"):
                hostops._verify_hostops_exec_v1_runtime(hostops._default_hostops_exec_v1_runtime(env),
                                                       require_protected_workflow=True)
            with self.assertRaisesRegex(hostops.Denied, "SOURCE_CI_EXECUTION_FORBIDDEN"):
                hostops._default_hostops_exec_v1_runtime({})

    def test_native_enrollment_staging_dispatch_and_revocation(self):
        from ai_commerce.remote import local_completion_handoff as private_acl

        key = self.NATIVE_KEY
        script = "Write-Output 'private-é'\r\n".encode("utf-8")
        later_sha = "b" * 40
        rotated_sha = "c" * 40
        active_head = self.SHA
        env = self._protected_actions_env(GITHUB_SHA=later_sha, GITHUB_WORKFLOW_SHA=later_sha)
        approved = b"# enrolled source\n"
        rotated = b"# reviewed upgrade\n"
        revisions = {self.SHA: approved, later_sha: approved, rotated_sha: rotated}

        def read_source(git_dir, sha, *, head=False):
            self.assertEqual(git_dir, workspace / ".git")
            selected = active_head if head else sha
            if (sha is not None and selected != sha) or selected not in revisions:
                hostops.deny("SOURCE_REVISION_MISMATCH")
            return selected, revisions[selected]

        state = self._runtime(env={})
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(hostops, "_exec_v1_source_ci", return_value=False),
              patch.object(hostops, "_default_hostops_exec_v1_runtime", return_value=state) as runtime,
              patch.object(hostops, "_exec_v1_pinned_source", side_effect=read_source) as source,
              patch.object(hostops, "_exec_v1_https_read", side_effect=OSError(11001, "DNS offline")) as network,
              patch.object(hostops, "_exec_v1_check_oidc") as oidc,
              patch.object(hostops, "_default_hostops_exec_v1_runner", return_value=hostops.HostOpsExecV1ProcessResult(
                  0, b"private output", b"")) as runner,
              patch.object(hostops.secrets, "token_bytes", return_value=key) as random_key,
              patch.object(hostops.secrets, "token_hex", return_value="a" * 32) as random_enrollment_id,
              patch.object(private_acl, "_windows_acl", return_value=(self.SID, (("allow", self.SID),))) as acl):
            root = Path(tmp) / "private"
            workspace = Path(tmp) / "workspace"
            (workspace / ".git/objects").mkdir(parents=True)
            module = workspace / hostops._EXEC_V1_SOURCE_PATH
            module.parent.mkdir(parents=True)
            module.write_bytes(approved.replace(b"\n", b"\r\n"))
            with (patch.object(hostops, "_exec_v1_native_state_root", return_value=root),
                  patch.object(hostops, "__file__", str(module)),
                  patch.object(hostops.sys, "stdin", SimpleNamespace(isatty=lambda: True))):
                # Enrollment is only available when stdout is also attended.
                rc, result = self._exec_cli_receipt(["--action", "enroll", "--source-sha", self.SHA], env={})
                self.assertEqual((rc, result["code"]), (2, "ATTENDED_OWNER_REQUIRED"))
                self.assertFalse(root.exists())

                attended = self._attended_exec_cli
                rc, receipt = attended("enroll", ["--source-sha", self.SHA])
                self.assertEqual((rc, receipt["code"], receipt["readback_verified"]), (0, "ENROLLMENT_RECORDED", True))
                self.assertNotIn(str(root), json.dumps(receipt))
                random_key.assert_called_once_with(32)
                key_path = root / hostops._EXEC_V1_KEY_FILENAME
                record = root / hostops.HOSTOPS_EXEC_V1_ENROLLMENT_FILENAME
                self.assertEqual(key_path.read_bytes(), key)
                original_record = record.read_bytes()
                self.assertNotIn(key.hex().encode("ascii"), original_record)
                self.assertEqual(attended("enroll", ["--source-sha", self.SHA])[1]["code"], "ALREADY_ENROLLED_NO_OVERWRITE")
                random_key.assert_called_once_with(32)
                random_enrollment_id.assert_called_once_with(16)
                journal = hostops.HostOpsExecV1Journal(root / hostops.HOSTOPS_EXEC_V1_JOURNAL_FILENAME, existing=True)
                enrollment = hostops.load_hostops_exec_v1_enrollment(record)
                first_approval = self.SHA, hashlib.sha256(approved).hexdigest()
                self.assertEqual(journal.source_approval(enrollment, key), first_approval)
                self.assertEqual(attended("rotate-source", ["--source-sha", self.SHA])[1]["code"],
                                 "SOURCE_ALREADY_APPROVED")
                with journal._session() as db:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))

                self.assertEqual(attended("stage", data=b"\xff")[1]["code"], "PAYLOAD_OVERSIZED_OR_INVALID")
                rc, staged = attended("stage", data=script)
                digest = hashlib.sha256(script).hexdigest()
                self.assertEqual((rc, staged["code"], staged["script_sha256"]), (0, "PAYLOAD_STAGED", digest))
                self.assertNotIn("private-", json.dumps(staged))
                self.assertEqual(attended("stage", data=script)[1]["code"], "PAYLOAD_ALREADY_STAGED")

                request = hostops.build_hostops_exec_v1_request(job_id="job-native-001", nonce="f" * 32, script_sha256=digest)
                event_file = Path(tmp) / "event.json"
                event_file.write_text(json.dumps(self._issue_event(request)), encoding="utf-8")
                env["GITHUB_EVENT_PATH"] = str(event_file)
                active_head = later_sha
                del revisions[self.SHA]
                runtime.return_value = self._runtime(env=env)
                with patch.object(hostops, "_exec_v1_event_path", return_value=event_file) as checked_path:
                    source.reset_mock()
                    rc, plan = self._exec_cli_receipt(["--action", "plan"], env=env)
                    self.assertEqual((rc, plan["code"], plan["source_sha"]), (0, "READY_TO_EXECUTE", later_sha))
                    runner.assert_not_called()
                    checked_path.assert_called_once_with(str(event_file), runtime.return_value)
                    oidc.assert_called_once_with(env, request["request_digest"], action="plan")
                    source.assert_called_once_with(workspace / ".git", later_sha, head=True)
                    self.assertIsNone(journal.record(request["job_id"]))
                    with patch.object(hostops, "_exec_v1_check_oidc",
                                      side_effect=hostops.Denied("PROTECTED_HOSTOPS_ONLY")):
                        rc, rejected = self._exec_cli_receipt(["--action", "execute"], env=env)
                        self.assertEqual((rc, rejected["code"]), (2, "PROTECTED_HOSTOPS_ONLY"))
                    self.assertIsNone(journal.record(request["job_id"]))
                    tampered = b"# changed source\n"
                    for action in ("plan", "execute"):
                        for committed in (approved, tampered, approved.replace(b"\n", b"\r\n")):
                            with self.subTest(action=action, committed=committed):
                                module.write_bytes(tampered)
                                if committed.endswith(b"\r\n"):
                                    module.write_bytes(approved)
                                with patch.dict(revisions, {later_sha: committed}):
                                    rc, rejected = self._exec_cli_receipt(["--action", action], env=env)
                                self.assertEqual((rc, rejected["code"]), (2, "SOURCE_REVISION_MISMATCH"))
                                self.assertIsNone(rejected["source_sha"])
                                self.assertIsNone(journal.record(request["job_id"]))
                    runner.assert_not_called()
                    module.write_bytes(approved)

                    payload = root / hostops.HOSTOPS_EXEC_V1_PAYLOAD_DIRNAME / (digest + ".ps1")
                    self.assertEqual(payload.read_bytes(), script)
                    payload.write_bytes(b"Different bytes")
                    rc, mismatch = self._exec_cli_receipt(["--action", "execute", "--event", str(event_file)], env=env)
                    self.assertEqual((rc, mismatch["code"]), (2, "PAYLOAD_DIGEST_MISMATCH"))
                    payload.write_bytes(script)
                    runner.assert_not_called()
                    rc, done = self._exec_cli_receipt(["--action", "execute"], env=env)
                    self.assertEqual((rc, done["code"], done["source_sha"]), (0, "EXECUTION_COMPLETED", later_sha))
                    self.assertNotIn("private output", json.dumps(done))
                    self.assertNotIn(str(root), json.dumps(done))
                    runner.assert_called_once_with(script.decode("utf-8"), 30, hostops.HOSTOPS_EXEC_V1_MAX_OUTPUT_BYTES)
                    self.assertEqual(self._exec_cli_receipt(["--action", "execute"], env=env)[1]["code"], "DUPLICATE_JOB_ID")
                    runner.assert_called_once()

                    original_job = journal.record(request["job_id"])
                    active_head = rotated_sha
                    module.write_bytes(rotated)
                    request_c = hostops.build_hostops_exec_v1_request(
                        job_id="job-native-002", nonce="e" * 32, script_sha256=digest,
                    )
                    event_file.write_text(json.dumps(self._issue_event(request_c)), encoding="utf-8")
                    env_c = {**env, "GITHUB_SHA": rotated_sha, "GITHUB_WORKFLOW_SHA": rotated_sha}
                    runtime.return_value = self._runtime(env=env_c)
                    for dispatch_env in (env, env_c):
                        runtime.return_value = self._runtime(env=dispatch_env)
                        self.assertEqual(self._exec_cli_receipt(["--action", "execute"], env=dispatch_env)[1]["code"],
                                         "SOURCE_REVISION_MISMATCH")
                    self.assertIsNone(journal.record(request_c["job_id"]))
                    runner.assert_called_once()

                    runtime.return_value = self._runtime(env={}, owner_sid=self.SID + "9")
                    rotation_args = ["--source-sha", rotated_sha]
                    self.assertNotEqual(attended("rotate-source", rotation_args)[0], 0)
                    self.assertEqual(journal.source_approval(enrollment, key), first_approval)
                    runtime.return_value = state
                    rc, no_tty = self._exec_cli_receipt(["--action", "rotate-source", *rotation_args], env={})
                    self.assertEqual((rc, no_tty["code"]), (2, "ATTENDED_OWNER_REQUIRED"))
                    self.assertEqual(attended("rotate-source", ["--source-sha", later_sha])[1]["code"],
                                     "SOURCE_REVISION_MISMATCH")
                    rc, approval = attended("rotate-source", rotation_args)
                    self.assertEqual((rc, approval["code"], approval["source_sha"], approval["readback_verified"]),
                                     (0, "SOURCE_ROTATION_RECORDED", rotated_sha, True))
                    self.assertEqual(attended("rotate-source", rotation_args)[1]["code"], "SOURCE_ALREADY_APPROVED")
                    self.assertEqual(journal.source_approval(enrollment, key), (rotated_sha, hashlib.sha256(rotated).hexdigest()))
                    self.assertEqual(journal.record(request["job_id"]), original_job)
                    self.assertEqual(key_path.read_bytes(), key)
                    self.assertEqual(record.read_bytes(), original_record)
                    stale_journal = hostops.HostOpsExecV1Journal(
                        enrollment.journal_path, existing=True, native_source=(key, first_approval),
                    )
                    with self.assertRaisesRegex(hostops.Denied, "SOURCE_REVISION_MISMATCH"):
                        stale_journal.reserve(request_c, enrollment, hostops._exec_v1_stamp(self.NOW))
                    self.assertIsNone(journal.record(request_c["job_id"]))

                    runtime.return_value = self._runtime(env=env_c)
                    replay = hostops.build_hostops_exec_v1_request(
                        job_id="job-native-003", nonce=request["nonce"], script_sha256=digest,
                    )
                    event_file.write_text(json.dumps(self._issue_event(replay)), encoding="utf-8")
                    self.assertEqual(self._exec_cli_receipt(["--action", "execute"], env=env_c)[1]["code"], "REPLAY_DENIED")
                    self.assertIsNone(journal.record(replay["job_id"]))
                    event_file.write_text(json.dumps(self._issue_event(request_c)), encoding="utf-8")
                    rc, planned = self._exec_cli_receipt(["--action", "plan"], env=env_c)
                    self.assertEqual((rc, planned["code"], planned["source_sha"]), (0, "READY_TO_EXECUTE", rotated_sha))
                    with patch.dict(revisions, clear=True):
                        self.assertEqual(self._exec_cli_receipt(["--action", "execute"], env=env_c)[1]["code"],
                                         "SOURCE_REVISION_MISMATCH")
                    self.assertIsNone(journal.record(request_c["job_id"]))
                    runner.assert_called_once()
                    rc, completed = self._exec_cli_receipt(["--action", "execute"], env=env_c)
                    self.assertEqual((rc, completed["code"], completed["source_sha"]),
                                     (0, "EXECUTION_COMPLETED", rotated_sha))
                    self.assertEqual(runner.call_count, 2)

                    runtime.return_value = state
                    self.assertEqual(attended("revoke")[0], 0)
                    self.assertEqual(attended("rotate-source", rotation_args)[1]["code"], "ENROLLMENT_REVOKED")
                    self.assertEqual(attended("unenroll")[1]["code"], "REQUEST_INVALID")
                    self.assertEqual(attended("enroll", ["--source-sha", later_sha])[1]["code"], "ALREADY_ENROLLED_NO_OVERWRITE")
                    self.assertEqual(key_path.read_bytes(), key)
                    self.assertEqual(record.read_bytes(), original_record)
                    self.assertEqual(journal.record(request["job_id"])["state"], "EXECUTED")
                    self.assertEqual((root / hostops._EXEC_V1_REVOKED_FILENAME).read_bytes(), b"revoked\n")
                    random_key.assert_called_once_with(32)
                    runtime.return_value = self._runtime(env=env_c)
                    acl.reset_mock()
                    self.assertEqual(self._exec_cli_receipt(["--action", "execute"], env=env_c)[1]["code"], "ENROLLMENT_REVOKED")
                    self.assertNotIn(call(key_path), acl.call_args_list)
                    (root / hostops._EXEC_V1_REVOKED_FILENAME).unlink()
                    self.assertEqual(self._exec_cli_receipt(["--action", "execute"], env=env_c)[1]["code"], "ENROLLMENT_REVOKED")
                    runtime.return_value = state
                    self.assertEqual(attended("rotate-source", rotation_args)[1]["code"], "ENROLLMENT_REVOKED")
                    self.assertEqual(runner.call_count, 2)
                    network.assert_not_called()

    def test_native_state_rejects_foreign_acl_and_key_tampering(self):
        from ai_commerce.remote import local_completion_handoff as private_acl

        state = self._runtime(env={})
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(hostops, "_exec_v1_verify_source", return_value="0" * 64),
              patch.object(private_acl, "_windows_acl", return_value=(self.SID, (("allow", self.SID),))) as acl,
              patch.object(hostops.secrets, "token_bytes", return_value=b"X" * 32)):
            root = Path(tmp) / "private"
            hostops._exec_v1_enroll_native(root, state, self.SHA)
            record = root / hostops.HOSTOPS_EXEC_V1_ENROLLMENT_FILENAME
            original = record.read_bytes()
            record.write_text(json.dumps({**json.loads(original), "enabled": False}), encoding="utf-8")
            with self.assertRaisesRegex(hostops.Denied, "ENROLLMENT_DISABLED"):
                hostops._exec_v1_load_native(root, state)
            record.write_bytes(original)
            key = root / hostops._EXEC_V1_KEY_FILENAME
            key.write_bytes(b"Y" * 32)
            with self.assertRaisesRegex(hostops.Denied, "AUTHENTICATION_UNPROVEN"):
                hostops._exec_v1_load_native(root, state)
            key.unlink()
            with self.assertRaisesRegex(hostops.Denied, "PRIVATE_STATE_UNSAFE"):
                hostops._exec_v1_load_native(root, state)
            key.write_bytes(b"X" * 32)
            acl.return_value = self.SID, (("allow", self.SID), ("allow", "S-1-1-0"))
            with self.assertRaisesRegex(hostops.Denied, "PRIVATE_STATE_UNSAFE"):
                hostops._exec_v1_load_native(root, state)
            denied_root = Path(tmp) / "foreign-acl"
            with self.assertRaisesRegex(hostops.Denied, "PRIVATE_STATE_UNSAFE"):
                hostops._exec_v1_enroll_native(denied_root, state, self.SHA)
            self.assertFalse((denied_root / hostops._EXEC_V1_KEY_FILENAME).exists())

    def test_legacy_shallow_checkout_requires_attended_migration(self):
        from ai_commerce.remote import local_completion_handoff as private_acl

        state = self._runtime(env={})
        later_sha = "b" * 40
        blob = b"# unchanged source\n"
        revisions = {self.SHA: blob, later_sha: blob}

        def read_source(git_dir, sha, *, head=False):
            if (head and sha != later_sha) or sha not in revisions:
                hostops.deny("SOURCE_REVISION_MISMATCH")
            return sha, revisions[sha]

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(hostops, "_exec_v1_source_ci", return_value=False),
              patch.object(hostops, "_default_hostops_exec_v1_runtime") as runtime,
              patch.object(hostops, "_exec_v1_pinned_source", side_effect=read_source) as source,
              patch.object(hostops, "_exec_v1_check_oidc"),
              patch.object(hostops, "_exec_v1_https_read", side_effect=AssertionError("network forbidden")) as network,
              patch.object(hostops, "_default_hostops_exec_v1_runner") as runner,
              patch.object(private_acl, "_windows_acl", return_value=(self.SID, (("allow", self.SID),)))):
            root = Path(tmp) / "private"
            enrollment, journal = self._enroll_legacy_native(root, state)
            record = root / hostops.HOSTOPS_EXEC_V1_ENROLLMENT_FILENAME
            original_record = record.read_bytes()
            digest = self._store_payload(enrollment, "Write-Output 'fixture'")
            previous = hostops.build_hostops_exec_v1_request(
                job_id="job-legacy-001", nonce="e" * 32, script_sha256=digest,
            )
            journal.reserve(previous, enrollment, hostops._exec_v1_stamp(self.NOW))
            journal.finalize(previous["job_id"], hostops.HostOpsExecV1Broker()._receipt(
                status="EXECUTED", code="EXECUTION_COMPLETED", request=previous, enrolled=True,
                executed=True, readback_verified=True, exit_code=0, stdout_sha256="a" * 64, stderr_sha256="b" * 64,
            ))
            history = journal.record(previous["job_id"])
            request = hostops.build_hostops_exec_v1_request(
                job_id="job-legacy-002", nonce="f" * 32, script_sha256=digest,
            )
            event = Path(tmp) / "event.json"
            event.write_text(json.dumps(self._issue_event(request)), encoding="utf-8")
            env = self._protected_actions_env(GITHUB_SHA=later_sha, GITHUB_WORKFLOW_SHA=later_sha,
                                              GITHUB_EVENT_PATH=str(event))
            module = Path(tmp) / "personal.py"
            module.write_bytes(blob)
            git_dir = Path(tmp) / ".git"
            with (patch.object(hostops, "_exec_v1_source_checkout", return_value=(module, git_dir)),
                  patch.object(hostops, "_exec_v1_native_state_root", return_value=root),
                  patch.object(hostops, "_exec_v1_event_path", return_value=event)):
                runtime.return_value = self._runtime(env=env)
                self.assertEqual(self._exec_cli_receipt(["--action", "plan"], env=env)[1]["code"],
                                 "READY_TO_EXECUTE")
                self.assertIsNone(journal.source_approval(enrollment, self.NATIVE_KEY))
                del revisions[self.SHA]
                for action in ("plan", "execute"):
                    rc, receipt = self._exec_cli_receipt(["--action", action], env=env)
                    self.assertEqual((rc, receipt["code"]), (2, "SOURCE_REVISION_MISMATCH"))
                self.assertIsNone(journal.record(request["job_id"]))
                self.assertIsNone(journal.source_approval(enrollment, self.NATIVE_KEY))

                runtime.return_value = state
                source.reset_mock()
                args = ["--source-sha", later_sha]
                rc, receipt = self._attended_exec_cli("rotate-source", args)
                self.assertEqual((rc, receipt["code"], receipt["readback_verified"]),
                                 (0, "SOURCE_ROTATION_RECORDED", True))
                source.assert_called_once_with(git_dir, later_sha, head=True)
                self.assertEqual(journal.source_approval(enrollment, self.NATIVE_KEY),
                                 (later_sha, hashlib.sha256(blob).hexdigest()))
                self.assertEqual(self._attended_exec_cli("rotate-source", args)[1]["code"], "SOURCE_ALREADY_APPROVED")
                self.assertEqual(record.read_bytes(), original_record)
                self.assertEqual((root / hostops._EXEC_V1_KEY_FILENAME).read_bytes(), self.NATIVE_KEY)
                self.assertEqual(journal.record(previous["job_id"]), history)

                runtime.return_value = self._runtime(env=env)
                rc, receipt = self._exec_cli_receipt(["--action", "plan"], env=env)
                self.assertEqual((rc, receipt["code"], receipt["source_sha"]), (0, "READY_TO_EXECUTE", later_sha))
                event.write_text(json.dumps(self._issue_event(previous)), encoding="utf-8")
                self.assertEqual(self._exec_cli_receipt(["--action", "execute"], env=env)[1]["code"], "DUPLICATE_JOB_ID")
                runner.assert_not_called()
                network.assert_not_called()

    def test_new_enrollment_pin_rolls_back_with_interrupted_approval(self):
        from ai_commerce.remote import local_completion_handoff as private_acl

        append = hostops.HostOpsExecV1Journal._append_source_approval

        def interrupt(*args):
            append(*args)
            raise KeyboardInterrupt

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(private_acl, "_windows_acl", return_value=(self.SID, (("allow", self.SID),))),
              patch.object(hostops, "_exec_v1_verify_source", return_value="0" * 64),
              patch.object(hostops.HostOpsExecV1Journal, "_append_source_approval", new=interrupt)):
            root = Path(tmp) / "private"
            with self.assertRaises(KeyboardInterrupt):
                hostops._exec_v1_enroll_native(root, self._runtime(env={}), self.SHA)
            journal = hostops.HostOpsExecV1Journal(root / hostops.HOSTOPS_EXEC_V1_JOURNAL_FILENAME, existing=True)
            with journal._session() as db:
                self.assertFalse(db.execute("SELECT 1 FROM enrollment_pin").fetchall())
                self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (0,))
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='source_approvals'").fetchone())
            enrollment, key = hostops._exec_v1_load_native(root, self._runtime(env={}))
            with self.assertRaisesRegex(hostops.Denied, "ENROLLMENT_PIN_MISMATCH"):
                journal.source_approval(enrollment, key)

    def test_rotation_transaction_recovery_and_unknown_effect_hold(self):
        state = self._runtime(env={})
        c_sha, d_sha = "c" * 40, "d" * 40
        c_digest, d_digest = "1" * 64, "2" * 64
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(hostops, "_exec_v1_verify_source", return_value=c_digest) as verify,
              patch.object(hostops, "_exec_v1_legacy_source_digest") as legacy_digest):
            root = Path(tmp) / "private"
            enrollment, _ = self._enroll_legacy_native(root, state)
            key = self.NATIVE_KEY
            journal = hostops.HostOpsExecV1Journal(enrollment.journal_path, existing=True)
            session = journal._session

            @contextmanager
            def interrupt_before_commit():
                with session() as db:
                    yield db
                    raise KeyboardInterrupt

            with patch.object(journal, "_session", side_effect=interrupt_before_commit):
                with self.assertRaises(KeyboardInterrupt):
                    journal.rotate_source(enrollment, key, c_sha)
            self.assertIsNone(journal.source_approval(enrollment, key))
            with session() as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (0,))
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='source_approvals'").fetchone())

            with patch.object(journal, "source_approval", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    journal.rotate_source(enrollment, key, c_sha)
            self.assertEqual(journal.source_approval(enrollment, key), (c_sha, c_digest))
            self.assertEqual(journal.rotate_source(enrollment, key, c_sha), "SOURCE_ALREADY_APPROVED")

            request = hostops.build_hostops_exec_v1_request(job_id="job-hold-001", nonce="f" * 32, script_sha256="a" * 64)
            journal.reserve(request, enrollment, hostops._exec_v1_stamp(self.NOW))
            verify.reset_mock()
            verify.return_value = d_digest
            with self.assertRaisesRegex(hostops.Denied, "UNKNOWN_EFFECT_HOLD"):
                journal.rotate_source(enrollment, key, d_sha)
            journal.finalize(request["job_id"], hostops.HostOpsExecV1Broker()._error_receipt("UNKNOWN_EFFECT_HOLD"))
            prior = journal.record(request["job_id"])
            self.assertEqual(prior["state"], "UNKNOWN_EFFECT")
            with self.assertRaisesRegex(hostops.Denied, "UNKNOWN_EFFECT_HOLD"):
                journal.rotate_source(enrollment, key, d_sha)
            other = hostops.build_hostops_exec_v1_request(job_id="job-hold-002", nonce="e" * 32, script_sha256="a" * 64)
            with self.assertRaisesRegex(hostops.Denied, "UNKNOWN_EFFECT_HOLD"):
                journal.reserve(other, enrollment, hostops._exec_v1_stamp(self.NOW))
            self.assertIsNone(journal.record(other["job_id"]))
            self.assertEqual(journal.record(request["job_id"]), prior)
            self.assertEqual(journal.source_approval(enrollment, key), (c_sha, c_digest))
            verify.assert_not_called()
            legacy_digest.assert_not_called()

            with session() as db:
                db.execute("UPDATE source_approvals SET source_sha256=?", (d_digest,))
            with self.assertRaisesRegex(hostops.Denied, "JOURNAL_UNAVAILABLE"):
                journal.source_approval(enrollment, key)
            with session() as db:
                db.execute("DELETE FROM source_approvals")
            with self.assertRaisesRegex(hostops.Denied, "JOURNAL_UNAVAILABLE"):
                journal.rotate_source(enrollment, key, d_sha)
            self.assertEqual(journal.record(request["job_id"]), prior)

    def test_native_source_and_event_are_bound_to_the_fixed_runner_paths(self):
        from ai_commerce.hostops_v3 import contract, security

        with tempfile.TemporaryDirectory() as tmp:
            runner = Path(tmp) / "runner"
            workspace = runner / "_work/ai-commerce/ai-commerce"
            (workspace / ".git/objects").mkdir(parents=True)
            module = workspace / hostops._EXEC_V1_SOURCE_PATH
            module.parent.mkdir(parents=True)
            module.write_bytes(b"pass\n")
            event_file = runner / "_work/_temp/_github_workflow/event.json"
            event_file.parent.mkdir(parents=True)
            event_file.write_bytes(b"{}")
            ctx = self._runtime(env=self._protected_actions_env(GITHUB_EVENT_PATH=str(event_file), GITHUB_WORKSPACE=str(workspace)))
            with (patch.object(hostops, "_EXEC_V1_RUNNER_ROOT", runner),
                  patch.object(hostops, "__file__", str(module)),
                  patch.object(security, "windows_acl") as acl,
                  patch.object(hostops, "_exec_v1_pinned_source", return_value=(self.SHA, b"pass\n")) as source):
                self.assertEqual(hostops._exec_v1_event_path(str(event_file), ctx), event_file)
                trusted = {ctx.owner_sid, "S-1-5-18", "S-1-5-32-544"}
                checks = [call(path, trusted) for path in (event_file, event_file.parent, event_file.parent.parent)]
                self.assertEqual(acl.call_args_list, checks)
                for index, check in enumerate(checks):
                    with self.subTest(denied_path=check.args[0]):
                        acl.reset_mock()
                        acl.side_effect = [None] * index + [contract.Denied("ACL_UNSAFE")]
                        with self.assertRaisesRegex(contract.Denied, "^ACL_UNSAFE$"):
                            hostops._exec_v1_event_path(str(event_file), ctx)
                        self.assertEqual(acl.call_args_list, checks[:index + 1])
                acl.side_effect = None
                with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
                    hostops._exec_v1_event_path(str(event_file.with_name("other.json")), ctx)
                hostops._exec_v1_verify_source(self.SHA)
                source.assert_called_once_with(workspace / ".git", self.SHA, head=True)
                source.return_value = self.SHA, b"raise RuntimeError\n"
                with self.assertRaisesRegex(hostops.Denied, "SOURCE_REVISION_MISMATCH"):
                    hostops._exec_v1_verify_source(self.SHA)

                real_lstat = type(event_file).lstat

                def marked_lstat(path):
                    if path == event_file.parent:
                        return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
                    return real_lstat(path)

                with patch.object(type(event_file), "lstat", marked_lstat):
                    with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
                        hostops._exec_v1_event_path(str(event_file), ctx)

    def test_source_adapter_rehashes_commit_trees_and_blob_using_offline_cat_file(self):
        objects = {}

        def save(kind, raw):
            oid = hashlib.sha1(f"{kind} {len(raw)}\0".encode("ascii") + raw).hexdigest()
            objects[oid] = kind, raw
            return oid

        blob = b"# pinned first line\n# pinned second line\n"
        blob_oid = save("blob", blob)
        tree_oid = blob_oid
        for entry in reversed(hostops._EXEC_V1_SOURCE_PATH.parts):
            mode = b"100644" if entry == hostops._EXEC_V1_SOURCE_PATH.name else b"40000"
            tree_oid = save("tree", mode + b" " + entry.encode("ascii") + b"\0" + bytes.fromhex(tree_oid))
        enrollment_oid = save("commit", f"tree {tree_oid}\n\nEnrollment commit\n".encode("ascii"))
        commit_oid = save("commit", f"tree {tree_oid}\nparent {enrollment_oid}\n\nShallow HEAD\n".encode("ascii"))
        del objects[enrollment_oid]

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            git_dir = workspace / ".git"
            (git_dir / "objects").mkdir(parents=True)
            module = workspace / hostops._EXEC_V1_SOURCE_PATH
            module.parent.mkdir(parents=True)
            module.write_bytes(blob.replace(b"\n", b"\r\n"))

            def git(argv, **kwargs):
                self.assertEqual(argv[:5], ["git", "--no-replace-objects", "--no-lazy-fetch",
                                           f"--git-dir={git_dir}", "cat-file"])
                self.assertEqual(kwargs, {"cwd": workspace, "stdin": subprocess.DEVNULL,
                                          "capture_output": True, "check": True, "timeout": 5})
                operation, ref = argv[5:]
                if ref == "HEAD":
                    ref = commit_oid
                if ref not in objects:
                    raise subprocess.CalledProcessError(128, argv, stderr=b"missing object")
                kind, raw = objects[ref]
                if operation == "-s":
                    return subprocess.CompletedProcess(argv, 0, str(len(raw)).encode("ascii") + b"\n")
                self.assertEqual(operation, kind)
                return subprocess.CompletedProcess(argv, 0, raw)

            with (patch.object(hostops, "__file__", str(module)),
                  patch.object(hostops.subprocess, "run", side_effect=git) as adapter):
                fingerprint = hashlib.sha256(blob).hexdigest()

                def verify():
                    return hostops._exec_v1_verify_source(
                        commit_oid, enrollment_sha=enrollment_oid, approved_digest=fingerprint,
                    )

                self.assertEqual(verify(), fingerprint)
                self.assertTrue(all(invocation.args[0][-1] != enrollment_oid for invocation in adapter.call_args_list))
                with self.assertRaisesRegex(hostops.Denied, "SOURCE_REVISION_MISMATCH"):
                    hostops._exec_v1_verify_source(commit_oid, enrollment_sha=enrollment_oid)
                for oid in (commit_oid, tree_oid, blob_oid):
                    kind, raw = objects[oid]
                    corrupted = raw[:-1] + bytes([raw[-1] ^ 1])
                    with self.subTest(kind=kind), patch.dict(objects, {oid: (kind, corrupted)}):
                        with self.assertRaisesRegex(hostops.Denied, "SOURCE_REVISION_MISMATCH"):
                            verify()
                with self.assertRaisesRegex(hostops.Denied, "SOURCE_REVISION_MISMATCH"):
                    hostops._exec_v1_verify_source(self.SHA)
                del objects[blob_oid]
                with self.assertRaisesRegex(hostops.Denied, "SOURCE_REVISION_MISMATCH"):
                    verify()
                adapter.side_effect = subprocess.TimeoutExpired("git", 5)
                with self.assertRaisesRegex(hostops.Denied, "SOURCE_REVISION_MISMATCH"):
                    hostops._exec_v1_verify_source(commit_oid)

    def test_native_dispatch_rejects_malformed_or_public_raw_events_and_suppresses_errors(self):
        ctx = self._runtime(env=self._protected_actions_env())
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(hostops, "_exec_v1_source_ci", return_value=False),
              patch.object(hostops, "_default_hostops_exec_v1_runtime", return_value=ctx),
              patch.object(hostops, "_exec_v1_event_path") as checked_path,
              patch.object(hostops, "_exec_v1_native_state_root") as state,
              patch.object(hostops, "_exec_v1_check_oidc") as oidc):
            path = Path(tmp) / "event.json"
            checked_path.return_value = path
            inline = hostops.build_hostops_exec_v1_request(job_id="job-inline-001", nonce="e" * 32,
                                                          payload_mode="PRIVATE_INLINE_UTF8", script_utf8="private-body")
            for raw, code in (
                (b"{PRIVATE-ERROR", "EVENT_SHAPE_OR_STATE_DENIED"),
                (json.dumps(self._issue_event(inline)).encode(), "PUBLIC_ISSUE_RAW_SCRIPT_DENIED"),
                (json.dumps(self._issue_event(inline, sender="foreign")).encode(), "EVENT_OWNER_OR_REPO_DENIED"),
            ):
                path.write_bytes(raw)
                rc, receipt = self._exec_cli_receipt(["--action", "execute"], via_main=True)
                self.assertEqual((rc, receipt["code"]), (2, code))
                self.assertNotIn("private-body", json.dumps(receipt))
            oidc.assert_not_called()
            checked_path.side_effect = OSError("SECRET native credential and path")
            self.assertEqual(self._exec_cli_receipt(["--action", "execute"], via_main=True)[1]["code"], "PROTECTED_HOSTOPS_ONLY")
            self.assertEqual(self._exec_cli_receipt(["--secret-value"], via_main=True)[1]["code"], "REQUEST_INVALID")
            state.assert_not_called()

    def test_protected_job_checks_signed_claims_and_authority_before_loading_state(self):
        later_sha = "b" * 40
        env = self._protected_actions_env(
            GITHUB_SHA=later_sha,
            GITHUB_WORKFLOW_SHA=later_sha,
            ACTIONS_ID_TOKEN_REQUEST_URL="https://pipelinesghubeus10.actions.githubusercontent.com/scope/idtoken?api-version=2.0",
            ACTIONS_ID_TOKEN_REQUEST_TOKEN="fixture-oidc-job-token",
            GITHUB_RUN_ID="1234567",
        )
        now = int(self.NOW.timestamp())
        expected = {
            "iss": hostops._EXEC_V1_OIDC_ISSUER, "environment": "hostops-exec-v1",
            "repository": hostops.REPO, "repository_owner": hostops.OWNER, "repository_visibility": "public",
            "actor": hostops.OWNER, "event_name": "issues", "ref": "refs/heads/main", "ref_type": "branch",
            "ref_protected": "true", "workflow_ref": hostops.HOSTOPS_EXEC_V1_WORKFLOW_REF, "workflow_sha": later_sha,
            "sha": later_sha, "runner_environment": "self-hosted", "run_attempt": "1", "run_id": "1234567",
            "iat": now, "nbf": now, "exp": now + 300,
        }
        script = "Get-Date"
        request = hostops.build_hostops_exec_v1_request(
            job_id="job-oidc-001", nonce="f" * 32, script_sha256=hashlib.sha256(script.encode()).hexdigest(),
        )
        digest = request["request_digest"]
        ctx = self._runtime(env=env)
        args = SimpleNamespace(event=None, action="execute")

        def b64(value):
            return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")

        def fake_read(url, _limit, *, bearer=None):
            if bearer is None:
                self.assertEqual(url, hostops._EXEC_V1_OIDC_ISSUER + "/.well-known/jwks")
                return b'{"keys":[{"kid":"test","kty":"RSA","alg":"RS256"}]}'
            self.assertEqual(bearer, env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"])
            audience = parse_qs(urlsplit(url).query)["audience"][0]
            self.assertEqual(audience, f"ai-commerce:hostops-exec-v1:{args.action}:{digest}:" + "b" * 32)
            header = b64(b'{"kid":"test","alg":"RS256"}')
            claims = b64(json.dumps({"aud": audience, **expected}).encode())
            return json.dumps({"value": f"{header}.{claims}.{b64(b'fixture-signature')}"}).encode()

        with (patch.object(hostops, "_exec_v1_https_read", side_effect=fake_read) as fetch,
              patch.object(hostops, "_exec_v1_verify_rs256") as verify,
              patch.object(hostops, "_exec_v1_event_path"),
              patch.object(hostops, "_exec_v1_read_event", return_value=self._issue_event(request)),
              patch.object(hostops, "_exec_v1_native_state_root") as state,
              patch.object(hostops.secrets, "token_hex", return_value="b" * 32),
              patch.object(hostops.time, "time", return_value=now)):
            hostops._exec_v1_check_oidc(env, digest, action="execute")
            verify.assert_called_once()
            for claim, denied in (("actor", "foreign"), ("repository_owner", "foreign"), ("event_name", "push"),
                                  ("ref", "refs/heads/topic"), ("sha", self.SHA), ("workflow_sha", self.SHA),
                                  ("workflow_ref", "other"), ("iss", "https://example.invalid"),
                                  ("ref_protected", "false"), ("ref_protected", None), ("environment", "other"),
                                  ("iat", now - 121), ("exp", now - 1), ("aud", "replay")):
                with self.subTest(claim=claim), patch.dict(expected, {claim: denied}):
                    with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
                        hostops._exec_v1_protected_dispatch(args, ctx)
            verify.side_effect = hostops.Denied("PROTECTED_HOSTOPS_ONLY")
            with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
                hostops._exec_v1_protected_dispatch(args, ctx)
            state.assert_not_called()
            fetch.reset_mock()
            for env_override in ({"ACTIONS_ID_TOKEN_REQUEST_TOKEN": ""}, {"GITHUB_WORKFLOW_SHA": self.SHA}):
                with self.subTest(env_override=env_override):
                    bad_ctx = ctx._replace(env={**env, **env_override})
                    with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
                        hostops._exec_v1_protected_dispatch(args, bad_ctx)
            spoofed = {**env, "ACTIONS_ID_TOKEN_REQUEST_URL": "https://example.invalid/idtoken"}
            with self.assertRaisesRegex(hostops.Denied, "PROTECTED_HOSTOPS_ONLY"):
                hostops._exec_v1_check_oidc(spoofed, digest, action="execute")
            fetch.assert_not_called()
            fetch.side_effect = OSError(11001, "DNS unavailable")
            with (patch.object(hostops, "_exec_v1_source_ci", return_value=False),
                  patch.object(hostops, "_default_hostops_exec_v1_runtime", return_value=ctx)):
                rc, receipt = self._exec_cli_receipt(["--action", "execute"], env=env)
            self.assertEqual((rc, receipt["code"]), (2, "PROTECTED_HOSTOPS_ONLY"))
            self.assertFalse(receipt["executed"])
            state.assert_not_called()

            # Run the real dispatch and broker with offline OIDC and native boundaries mocked.
            verify.side_effect = None
            fetch.side_effect = fake_read
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "state"
                enrollment, journal = self._enroll_legacy_native(root, self._runtime())
                self._store_payload(enrollment, script)
                state.return_value = root

                def run(script_utf8, timeout, output_limit):
                    self.assertEqual((script_utf8, timeout, output_limit),
                                     (script, 30, hostops.HOSTOPS_EXEC_V1_MAX_OUTPUT_BYTES))
                    self.assertEqual(journal.record(request["job_id"])["state"], "INTENT")
                    return hostops.HostOpsExecV1ProcessResult(0, b"private output", b"")

                with (patch.object(hostops, "_exec_v1_load_native", return_value=(enrollment, self.NATIVE_KEY)),
                      patch.object(hostops, "_exec_v1_private_path"),
                      patch.object(hostops, "_exec_v1_verify_source") as source,
                      patch.object(hostops, "_default_hostops_exec_v1_runner", side_effect=run) as runner):
                    args.action = "plan"
                    plan = hostops._exec_v1_protected_dispatch(args, ctx)
                    self.assertEqual((plan["status"], plan["source_sha"]), ("PLANNED", later_sha))
                    source.assert_called_once_with(later_sha, enrollment_sha=self.SHA, approved_digest=None)
                    self.assertIsNone(journal.record(request["job_id"]))
                    runner.assert_not_called()
                    args.action = "execute"
                    result = hostops._exec_v1_protected_dispatch(args, ctx)
                    self.assertEqual((result["status"], result["source_sha"]), ("EXECUTED", later_sha))
                    self.assertEqual(result["issue_number"], 1201)
                    self.assertNotIn("private output", json.dumps(result))
                    self.assertEqual(source.call_count, 2)
                    runner.assert_called_once()

    def test_native_cli_ci_guard_precedes_all_private_and_process_effects(self):
        with (patch.object(hostops, "_default_hostops_exec_v1_runtime") as runtime,
              patch.object(hostops, "_exec_v1_native_state_root") as state,
              patch.object(hostops, "_exec_v1_check_oidc") as oidc,
              patch.object(hostops, "_exec_v1_verify_source") as source,
              patch.object(hostops, "_default_hostops_exec_v1_runner") as runner):
            for env in ({"GITHUB_ACTIONS": "true"}, {"PYTEST_CURRENT_TEST": "offline"},
                        {"AI_COMMERCE_GIT_GUARD_ACTIVE": "1"}, {"CI": "true"}):
                for action in ("enroll", "rotate-source"):
                    with self.subTest(env=env, action=action):
                        rc, receipt = self._exec_cli_receipt(["--action", action, "--source-sha", self.SHA], env=env)
                        self.assertEqual((rc, receipt["code"]), (2, "SOURCE_CI_EXECUTION_FORBIDDEN"))
            env = self._protected_actions_env(AI_COMMERCE_GIT_GUARD_ACTIVE="1")
            for action in ("plan", "execute"):
                rc, receipt = self._exec_cli_receipt(["--action", action], env=env)
                self.assertEqual((rc, receipt["code"]), (2, "SOURCE_CI_EXECUTION_FORBIDDEN"))
            runtime.assert_not_called()
            state.assert_not_called()
            oidc.assert_not_called()
            source.assert_not_called()
            runner.assert_not_called()



def test_project_activation_protected_workflow_sanitizer_offline(tmp_path):
    """Run the real protected JS with closed receipts; no Windows or browser effects."""
    import os
    import shutil
    import subprocess

    node = shutil.which("node") or shutil.which("node.exe")
    if not node and os.name == "nt" and os.environ.get("RUNNER_TEMP"):
        runner_root = Path(os.environ["RUNNER_TEMP"]).parents[1]
        for version in ("node24", "node20"):
            candidate = runner_root / "externals" / version / "bin" / "node.exe"
            if candidate.is_file():
                node = str(candidate)
                break
    assert node, "Node required for protected workflow sanitizer proof"
    workflow = (MODULE.parents[3] / ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
    host = workflow.split("  hostops-d5-carrier:", 1)[0]
    assert host.count("          script: |") == 1
    assert "HOSTOPS_WAKEHUB_PROJECT_ACTIVATION_DISPATCH: ''" in host
    assert "$env:HOSTOPS_WAKEHUB_PROJECT_ACTIVATION_DISPATCH = 'WakeHubProjectActivation.v1'" in host
    assert "$operation -ceq 'activate_wakehub_project' -and $env:GITHUB_RUN_ATTEMPT -ceq '1'" in host
    script = "\n".join(line[12:] if line.startswith("            ") else line
                       for line in host.split("          script: |\n", 1)[1].splitlines())
    owner = {"login": "trung-via", "id": 17}
    sha = "a" * 40
    operation = "activate_wakehub_project"
    encode = lambda value: json.dumps(value, ensure_ascii=True, separators=(",", ":"))

    def context(params):
        return {"eventName": "issue_comment", "ref": "refs/heads/main", "actor": owner["login"],
                "repo": {"owner": owner["login"], "repo": "ai-commerce"}, "sha": sha,
                "issue": {"number": 19}, "payload": {"action": "created", "sender": owner,
                "repository": {"full_name": "trung-via/ai-commerce", "private": False, "owner": owner},
                "issue": {"number": 19, "user": owner, "state": "open", "title": "[HOSTOPS WRITE] test",
                          "body": encode({"schema": hostops.SCHEMA, "operation": operation, "parameters": params})},
                "comment": {"id": 23, "user": owner, "body": "APPROVE WRITE #19",
                            "created_at": "2026-11-29T00:00:00Z", "updated_at": "2026-11-29T00:00:00Z"}}}

    receipt = {"status": "OBSERVED", "code": "PROJECT_CONFIG_INSTALLED", "operation": operation,
               "issue_number": 19, "approval_comment_id": 23, "approval_channel": "OWNER_GITHUB_COMMENT",
               "source_sha": sha, "workflow_sha": sha, "run_id": "42", "run_attempt": "1",
               "remote_shell_enabled": False, "arbitrary_shell_enabled": False, "wake_sent": False}
    cases = []
    def add(ctx, row, accepted, **env):
        cases.append({"ctx": ctx, "row": row, "accepted": accepted, "env": env})
    add(context({}), receipt, True)
    add(context({"allow_setup_chrome_start": True}), receipt, True)
    add(context({"allow_demand_task_rebind": True}), dict(receipt, code="PROJECT_DEMAND_TASK_REBOUND"), True)
    add(context({"allow_demand_task_rebind": True}), dict(receipt, code="PROJECT_DEMAND_TASK_ALREADY_READY"), True)
    add(context({}), dict(receipt, status="HOLD", code="PROJECT_SELECTION_UNPROVEN"), True)
    rebind = context({"allow_demand_task_rebind": True})
    for code in ("PROJECT_DEMAND_TASK_UNPROVEN", "PROJECT_CONFIG_CONFLICT", "WINDOWS_OWNER_CONTEXT_UNVERIFIED"):
        add(rebind, dict(receipt, status="HOLD", code=code), True)
    add(rebind, dict(receipt, status="HOLD", code="PROJECT_DEMAND_CLAIM_UNRESOLVED"), False)
    add(rebind, dict(receipt, status="UNKNOWN_EFFECT", code="PROJECT_DEMAND_REBIND_UNKNOWN"), True)
    add(rebind, dict(receipt, status="HOLD", code="PROJECT_DEMAND_REBIND_UNKNOWN"), False)
    for mutation in ({"wake_sent": True}, {"run_id": "43"}, {"run_attempt": "2"}, {"workflow_sha": "b"*40},
                     {"source_sha": "b"*40}, {"approval_comment_id": 24}, {"issue_number": 20},
                     {"status": "HOLD"}, {"code": "ARBITRARY_PRIVATE_DETAIL"}, {"private_path": "SECRET"},
                     {"remote_shell_enabled": True}, {"arbitrary_shell_enabled": True}):
        add(context({}), dict(receipt, **mutation), False)
    add(context({"allow_demand_task_rebind": True}), receipt, False)
    add(context({}), dict(receipt, code="PROJECT_DEMAND_TASK_REBOUND"), False)
    add(context({"allow_setup_chrome_start": True, "allow_demand_task_rebind": True}), receipt, False)
    add(context({"allow_demand_task_rebind": False}), receipt, False)
    add(context({}), None, False)
    add(context({}), receipt, GITHUB_RUN_ATTEMPT="2", accepted=False)
    add(context({}), receipt, HOSTOPS_NATIVE_WORKFLOW_SHA="b"*40, accepted=False)
    ctx = copy.deepcopy(context({}))
    ctx["payload"]["comment"]["updated_at"] = "2026-11-29T00:01:00Z"
    add(ctx, receipt, False)
    ctx = copy.deepcopy(context({}))
    ctx["payload"]["sender"] = {"login": owner["login"], "id": 99}
    add(ctx, receipt, False)
    ctx = copy.deepcopy(context({}))
    ctx["payload"]["comment"]["body"] = "APPROVE WRITE #20"
    add(ctx, receipt, False)
    harness = r"""
const fs = require('fs'), path = require('path');
const data = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
(async () => {
  const run = new AsyncFunction('context','github','core','require',data.script);
  const dir = process.argv[3], file = path.join(dir,'personal-hostops-project-activation-42-1.json');
  for (const [i,c] of data.cases.entries()) {
    Object.assign(process.env, {RUNNER_TEMP:dir,GITHUB_RUN_ID:'42',GITHUB_RUN_ATTEMPT:'1',
      GITHUB_TRIGGERING_ACTOR:'trung-via',HOSTOPS_NATIVE_WORKFLOW_SHA:'a'.repeat(40)},c.env);
    if (fs.existsSync(file)) fs.unlinkSync(file);
    if (c.row !== null) fs.writeFileSync(file,JSON.stringify(c.row)+'\n');
    const comments = [], failures = [];
    await run(c.ctx,{rest:{issues:{createComment:async x=>comments.push(x)}}},
      {setFailed:x=>failures.push(x)},require);
    if (c.accepted) {
      if (failures.length || comments.length !== 1 || comments[0].issue_number !== 19 ||
          comments[0].body !== 'AI_COMMERCE_PERSONAL_HOSTOPS_RESULT_V1\n'+JSON.stringify(c.row))
        throw new Error('accepted case '+i+' failed');
    } else if (comments.length || failures.length !== 1 ||
               failures[0] !== 'INVALID_PUBLIC_WAKEHUB_PROJECT_ACTIVATION_RECEIPT')
      throw new Error('negative case '+i+' failed');
  }
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    js = tmp_path / "verify.cjs"
    data = tmp_path / "cases.json"
    js.write_text(harness, encoding="utf-8")
    data.write_text(encode({"script": script, "cases": cases}), encoding="utf-8")
    result = subprocess.run([node, str(js), str(data), str(tmp_path)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


if __name__ == "__main__":
    unittest.main()
