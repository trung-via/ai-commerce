"""EF02 command line: validate trusted batch and execute on Windows."""
from __future__ import annotations
import argparse
import json
import os
import sys
import time
from pathlib import Path
from ai_commerce.engineering.runner import _strict_reasoning_json
from .validation import (RemoteRequestError, validate_batch, verify_registry,
                         check_source, validate_acceptance_scope, is_diagnostic_batch,
                         is_reasoning_batch, REASONING_DELIVERY, has_brain_patch_action,
                         BRAIN_PATCH_DELIVERY)
from .transport import GitHubTransport, SNAPSHOT_STATUS
from .worker import (LocalBatchWorker, _write_json, execute_diagnostic_batch, _diagnostic_root,
                     execute_brain_patch_batch, _source_error)
from .reuse import load_approved_candidates
from .scheduler import run_schedule
from .completion_event import build_completion_event
from .local_completion_handoff import start_worker_signal


def _run_diagnostic(args, checkout: Path, batch: dict) -> int:
    """Separate result/feedback tier; no scheduler, claim, model or wake path."""
    report = execute_diagnostic_batch(
        checkout=checkout, batch=batch, issuer_login=args.issuer_login,
        owner_login=args.owner_login, issue_number=args.issue_number,
        git_executable=args.git_bin)
    report.update(github_issue_number=args.issue_number or None,
                  github_workflow_run_id=os.environ.get("GITHUB_RUN_ID"),
                  feedback_status="NOT_ATTEMPTED")
    if args.issue_number > 0:
        try:
            github = GitHubTransport(os.environ.get("GITHUB_REPOSITORY", ""),
                                     os.environ.get("GITHUB_TOKEN", ""))
            summary = ["EF02 diagnostic batch " + batch["batch_id"] + ": " + report["status"],
                       "Native proof: " + report["native_proof"],
                       "Workflow run: " + str(report["github_workflow_run_id"] or "UNKNOWN"),
                       "Reason: " + (report["error_code"] or "NONE"),
                       "Serial and xdist receipts are in this workflow's ef02-results artifact."]
            github.comment(args.issue_number, "\n".join(summary))
            report["feedback_status"] = "GITHUB_ISSUE_COMMENT_PUBLISHED"
        except Exception:
            report["feedback_status"] = "FEEDBACK_PUBLICATION_FAILED"
    try:
        _write_json(_diagnostic_root(checkout) / "batch_result.json", report)
    except Exception:
        print("EF02_DIAGNOSTIC_FAILED: DIAGNOSTIC_RESULT_UNAVAILABLE", file=sys.stderr)
        return 1
    print(json.dumps(report))
    return 0 if (report["status"] == "DIAGNOSTIC_COMPLETE" and
                 report["feedback_status"] == "GITHUB_ISSUE_COMMENT_PUBLISHED") else 1


def _run_brain_patch(args, checkout: Path, batch: dict, brain_issuers: tuple[str, ...]) -> int:
    try:
        github = GitHubTransport(os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", ""))
        report, root = execute_brain_patch_batch(
            checkout=checkout, batch=batch, issuer_login=args.issuer_login, owner_login=args.owner_login,
            brain_issuers=brain_issuers, github=github, git_executable=args.git_bin)
        report.update(github_issue_number=args.issue_number or None,
                      github_workflow_run_id=os.environ.get("GITHUB_RUN_ID"),
                      github_workflow_run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT"),
                      feedback_status="NOT_ATTEMPTED")
        if args.issue_number > 0:
            action = report["actions"][0]
            summary = ["EF02 source preparation " + batch["batch_id"] + ": " + report["status"]]
            if report["status"] == SNAPSHOT_STATUS:
                summary.extend(["Snapshot: " + action["snapshot_ref"] + " at " + action["snapshot_sha"],
                                "Normal PR CI is required after integration."])
            else:
                summary.append("Reason: " + action["error_code"])
            try:
                github.comment(args.issue_number, "\n".join(summary))
                report["feedback_status"] = "GITHUB_ISSUE_COMMENT_PUBLISHED"
            except Exception:
                report["feedback_status"] = "FEEDBACK_PUBLICATION_FAILED"
        _write_json(root / "batch_result.json", report)
        print(json.dumps(report))
        return 0 if (report["status"] == SNAPSHOT_STATUS and
                     report["feedback_status"] != "FEEDBACK_PUBLICATION_FAILED") else 1
    except Exception as exc:
        print("EF02_SOURCE_PREPARATION_HELD: " + _source_error(exc), file=sys.stderr)
        return 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ai_commerce.remote")
    parser.add_argument("command", choices=["validate", "run"])
    parser.add_argument("--request-file", type=Path, required=True)
    parser.add_argument("--checkout", type=Path, default=Path("."))
    parser.add_argument("--issuer-login", required=True)
    parser.add_argument("--owner-login", required=True)
    parser.add_argument("--brain-issuers", default="")
    parser.add_argument("--issue-number", type=int, default=0)
    parser.add_argument("--max-parallel", type=int, default=0)
    parser.add_argument("--git-bin", default=None)
    args = parser.parse_args(argv)
    checkout = args.checkout.resolve()
    brain_issuers = tuple(v.strip() for v in args.brain_issuers.split(",") if v.strip())
    try:
        request_text = args.request_file.read_text(encoding="utf-8-sig")
        packet = json.loads(request_text)
        brain_patch = has_brain_patch_action(packet)
        if brain_patch:
            packet = _strict_reasoning_json(request_text)
        profiles = {} if brain_patch else verify_registry(checkout / ".github" / "ef02" / "verify-profiles.json")
        approved_reuse = (None if brain_patch else
                          load_approved_candidates(checkout / ".github" / "ef02" / "approved-candidates.v1.json"))
        batch = validate_batch(packet, approved_reuse=approved_reuse,
                               schema=checkout / "contracts" /
                               "RemoteActionBatch.v1.schema.json",
                               registry=profiles, issuer_login=args.issuer_login,
                               owner_login=args.owner_login,
                               brain_issuers=brain_issuers)
        if not brain_patch:
            check_source(checkout, batch["source_sha"],
                         **({"git_executable": args.git_bin} if args.git_bin is not None else {}))
        diagnostic = is_diagnostic_batch(batch)
        reasoning = is_reasoning_batch(batch)
        if not diagnostic:
            acceptance_scope = validate_acceptance_scope(
                batch, repo=checkout,
                **({"git_executable": args.git_bin} if args.git_bin is not None else {}))
    except RemoteRequestError as exc:
        # Fixed source-owned codes only; never echo instruction/schema/Git bytes.
        code = str(exc).split(":", 1)[0]
        if not code or len(code) > 80 or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for c in code):
            code = "REQUEST_VALIDATION_FAILED"
        label = "EF02_REQUEST_HELD" if code == "SOURCE_COMMIT_UNAVAILABLE" else "EF02_REQUEST_REJECTED"
        print(label + ": " + code, file=sys.stderr)
        return 2
    except Exception:
        print("EF02_REQUEST_REJECTED: REQUEST_VALIDATION_FAILED", file=sys.stderr)
        return 2
    if diagnostic:
        if args.command == "validate":
            print(json.dumps({"status": "VALIDATED", "batch_id": batch["batch_id"],
                              "count": 1, "delivery": "DIAGNOSTIC_ONLY",
                              "native_proof": "NOT_YET_RUN"}))
            return 0
        return _run_diagnostic(args, checkout, batch)
    if brain_patch:
        if args.command == "validate":
            print(json.dumps({"status": "VALIDATED", "batch_id": batch["batch_id"], "count": 1,
                              "delivery": BRAIN_PATCH_DELIVERY, "acceptance_scope": acceptance_scope}))
            return 0
        return _run_brain_patch(args, checkout, batch, brain_issuers)
    if acceptance_scope["status"] != "PRE_EXECUTOR_COMPATIBLE":
        print(json.dumps({"status": "EF02_REQUEST_HELD",
                          "error_code": "AC_SCOPE_UNDETERMINED_PRE_EXECUTOR",
                          "acceptance_scope": acceptance_scope}))
        return 2
    if args.command == "validate":
        validated = {"status": "VALIDATED", "batch_id": batch["batch_id"],
                     "count": len(batch["actions"]), "acceptance_scope": acceptance_scope}
        if reasoning:
            validated["delivery"] = REASONING_DELIVERY
        print(json.dumps(validated))
        return 0
    try:
        token = os.environ.get("GITHUB_TOKEN", "")
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        github = GitHubTransport(repo, token)
        worker = LocalBatchWorker(checkout=checkout, batch=batch, profiles=profiles,
                                  github=github, **({"git_executable": args.git_bin} if args.git_bin is not None else {}))
        host_slots = int(os.environ.get("EF02_HOST_SLOTS", "3"))
        if host_slots < 1 or host_slots > 128:
            raise ValueError("EF02_HOST_SLOTS must be in 1..128")
        requested = args.max_parallel or batch.get("max_parallel", 3)
        if requested < 1:
            raise ValueError("INVALID_MAX_PARALLEL")
        report = run_schedule(batch, worker.execute_action,
                              max_workers=min(host_slots, requested))
        report["host_parallel_slots"] = host_slots
        report["github_workflow_run_id"] = os.environ.get("GITHUB_RUN_ID")
        report["github_issue_number"] = args.issue_number or None
        report["feedback_status"] = "NOT_ATTEMPTED"
        result_path = worker.root / "batch_result.json"
        parallelism = ("Parallelism: host_slots=" + str(host_slots)
                       + ", max_active=" + str(report["scheduler_max_active"])
                       + ", requested=" + str(requested)
                       + ", effective_limit=" + str(min(host_slots, requested)))
        # This deliberately reports delivery uncertainty without rerunning model calls.
        if args.issue_number:
            if reasoning:
                summary = [
                    "EF02 reasoning batch " + batch["batch_id"] + ": " + report["status"],
                    "GitHub workflow run: " + str(report["github_workflow_run_id"] or "UNKNOWN"),
                    "Results: " + str(report["succeeded"]) + "/" + str(report["total"]),
                    parallelism,
                ]
                for item in report["actions"]:
                    ref = item.get("reasoning_result_ref")
                    sha = item.get("reasoning_result_sha256")
                    detail = (f" ({ref}, sha256={sha[:12]})"
                              if isinstance(ref, str) and ref and isinstance(sha, str) and len(sha) >= 12
                              else "")
                    summary.append("- " + item["action_id"] + ": " + item["status"] + detail)
                summary.append("Reasoning outputs and receipts are in this workflow's artifact (not published in comments).")
            else:
                summary = ["EF02 batch " + batch["batch_id"] + ": " + report["status"],
                           "GitHub workflow run: " + str(report["github_workflow_run_id"] or "UNKNOWN"),
                           "Results: " + str(report["succeeded"]) + "/" + str(report["total"]),
                           parallelism]
                for item in report["actions"]:
                    summary.append("- " + item["action_id"] + ": " + item["status"] +
                                   (" (" + item.get("candidate_ref", "") + ")" if item.get("candidate_ref") else ""))
                summary.append("Full per-attempt diagnostics are in this workflow's artifact.")
            try:
                github.comment(args.issue_number, "\n".join(summary))
                report["feedback_status"] = "GITHUB_ISSUE_COMMENT_PUBLISHED"
            except Exception as exc:
                report["feedback_status"] = "FEEDBACK_PUBLICATION_FAILED"
                report["feedback_error_code"] = type(exc).__name__
        # D1 is passive only: event emission is not a ChatGPT wake/ack.
        # Keep EF02's executor/feedback outcome independent from wake evidence.
        # Homogeneous reasoning batches rely solely on generic GitHub workflow
        # completion WakeHub; never emit candidate-centric D1 or local hints.
        completion_path = worker.root / "completion_event.json"
        completed_at = time.time()
        completion = None
        if reasoning:
            report["wake_event_status"] = "NOT_RECORDED"
            report["wake_event_reason"] = "REASONING_GENERIC_WORKFLOW_ONLY"
            try:
                completion_path.unlink(missing_ok=True)
            except OSError:
                report["wake_event_residual"] = "STALE_EVENT_FILE_UNCERTAIN"
        else:
            try:
                completion = build_completion_event(
                    report, repository=repo, run_id=int(os.environ.get("GITHUB_RUN_ID", "0")),
                    run_attempt=int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")),
                    issue_number=args.issue_number or None)
                _write_json(completion_path, completion)
                report["wake_event_status"] = "RECORDED_UNBOUND"
                report["wake_event_id"] = completion["event_id"]
            except Exception as exc:
                report["wake_event_status"] = "NOT_RECORDED"
                report["wake_event_error_code"] = type(exc).__name__
                # Never leave an older completion event looking like this run's output.
                # Do not conceal cleanup uncertainty or affect EF02's batch result.
                try:
                    completion_path.unlink(missing_ok=True)
                except OSError:
                    report["wake_event_residual"] = "STALE_EVENT_FILE_UNCERTAIN"
        _write_json(result_path, report)
        # D5.4: optional local hint only AFTER both final files exist. A dropped
        # hint must not change EF02 feedback, report, exit, or wait for upload.
        if not reasoning and report["wake_event_status"] == "RECORDED_UNBOUND":
            try:
                start_worker_signal(batch=batch, event=completion, report=report,
                    repository_root=checkout, issuer_login=args.issuer_login,
                    completed_at=completed_at)
            except Exception:
                pass
        print(json.dumps({"batch_id": report["batch_id"], "status": report["status"],
                          "succeeded": report["succeeded"], "total": report["total"],
                          "host_parallel_slots": report["host_parallel_slots"],
                          "scheduler_max_active": report["scheduler_max_active"],
                          "feedback_status": report["feedback_status"],
                          "wake_event_status": report["wake_event_status"],
                          **({"wake_event_reason": report["wake_event_reason"]}
                             if "wake_event_reason" in report else {})}))
        return 0 if report["status"] == "COMPLETE" and report["feedback_status"] != "FEEDBACK_PUBLICATION_FAILED" else 1
    except Exception as exc:
        print("EF02_EXECUTION_ERROR: " + type(exc).__name__ + ": " + str(exc),
              file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
