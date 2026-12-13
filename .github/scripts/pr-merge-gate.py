"""AI Commerce automated merge gate for a pinned, owner-backed Brain PASS.

This runs from protected main, not candidate-controlled PR code. A canonical
AI Commerce Brain PASS decision must have been emitted to GitHub through the
owner's authenticated connector after actual review; no generic CI success
or free-form 'PASS' text authorizes the merge.
The GitHub identity authenticates the emitter, not the underlying model:
model provenance is an explicit limitation of owner-backed review comments.
"""
from __future__ import annotations

import ast
import base64
import binascii
import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

# This module is loaded by filename during auto-merge unit tests as well as CI.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from mt01_v21_proof import (validate_receipt_zip, verified_reusable_test_files,
                            receipt_metadata, execution_chunks, inherited_whole_chunks,
                            reviewed_chunk_unchanged, REVIEWED_REUSE_INPUTS)
from mt01_v21_oracle import trusted_baseline_manifest_groups
import subprocess

# Brain PASS auto-merge workflow checks out protected main. Load only its reviewed registry source:
# no package __init__, pip dependencies or PR-controlled Python imports.
import importlib.util

def _trusted_registry_module():
    trusted_path = (Path(__file__).resolve().parents[2] /
                    "src/ai_commerce/engineering/minimum_test.py")
    spec = importlib.util.spec_from_file_location("_mt01_main_trusted_registry", trusted_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("TRUSTED_MAIN_REGISTRY_UNAVAILABLE")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def approved_groups():
    return _trusted_registry_module().approved_groups()


def protected_owner_groups():
    """Main-branch registry plus previously merged declarative manifests.

    Reads only the protected checkout's pinned Git HEAD, never PR-controlled
    source, to preserve ownership in every subsequent component update.
    """
    groups = tuple(approved_groups())
    repo = Path(__file__).resolve().parents[2]
    manifest_dir = repo / "work_items" / "mt01-components"
    if not manifest_dir.exists():
        return groups
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo,
        capture_output=True, text=True, timeout=20, check=False)
    if proc.returncode or not re.fullmatch(r"[0-9a-f]{40}", proc.stdout.strip()):
        raise ValueError("PROTECTED_BASELINE_SHA_UNPROVEN")
    return (*groups, *trusted_baseline_manifest_groups(
        repo=repo, base_sha=proc.stdout.strip(), base_groups=groups))


SHA = re.compile(r"[0-9a-f]{40}\Z")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
APPROVAL = "AI_COMMERCE_BRAIN_REVIEW_PASS_V1"
REVOKE = "AI_COMMERCE_BRAIN_REVIEW_HOLD_V1"
CI_WORKFLOW = ".github/workflows/ef02-tests.yml"
PYTEST_STEP = "MT-01 PR CI selective tests (full fallback)"
NODE_STEP = "Run node --test tests/ef02-watch.test.cjs tests/ef02-reconcile.test.cjs"
RECEIPT_STEP = "MT-01 V2.1 upload verification receipt"
ORACLE_STEP = "MT-01 baseline closure oracle"

# Conservative independently authored reviewed control closure. This table is
# separate from impact_v21.select_impact and from the candidate receipt. The
# default-branch merge-queue script uses GitHub's PR changed-file endpoint.
# Any unreviewed control or rename fails closed instead of accepting a claim.
REVIEWED_CONTROL_TESTS = {
    ".github/ef02/verify-profiles.json": (
        "tests/test_minimum_test.py", "tests/test_ef02_mt01_registry.py"),
    ".github/scripts/ef02-pr-ci-tests.py": (
        "tests/test_minimum_test.py", "tests/test_ef02_mt01_registry.py"),
    ".github/scripts/mt01_v21_proof.py": (
        "tests/test_pr_merge_gate.py", "tests/test_mt01_v21.py"),
    ".github/scripts/mt01_v21_oracle.py": ("tests/test_mt01_v21.py",),
    ".github/scripts/pr-merge-gate.py": (
        "tests/test_pr_merge_gate.py", "tests/test_minimum_test.py"),
    ".github/workflows/brain-pass-auto-merge.yml": ("tests/test_pr_merge_gate.py",),
    # Reviewed hosted queue ONLY: no broker token, checkout or laptop job.
    ".github/workflows/hostops-v3.yml":
        ("tests/test_hostops_v3_integration.py", "tests/test_pr_merge_gate.py"),
    # Retired workflow must remain recognized for this one deletion diff.
    ".github/workflows/human-merge-queue.yml": ("tests/test_pr_merge_gate.py",),
    # Reviewed single-ingress and artifact-free cleanup controls. These
    # require independent owner/consumer tests; unknown .github files HOLD.
    ".github/workflows/issue-ingress.yml": (
        "tests/test_ef02.py", "tests/test_hostops_personal.py",
        "tests/test_mt01_v21.py"),
    # Owner-only, one-time MCP Gateway bootstrap *read-only* control.
    # This first protected-main mapping can be reviewed before workflow exists.
    ".github/workflows/mcp-gateway-bootstrap-preflight-once.yml": (
        "tests/test_hostops_personal.py", "tests/test_mt01_v21.py",
        "tests/test_pr_merge_gate.py"),
    ".github/workflows/actions-skipped-cleanup.yml": (
        "tests/test_mt01_v21.py", "tests/test_pr_merge_gate.py"),
    ".github/workflows/hostops-readonly.yml": (
        "tests/test_hostops_request.py", "tests/test_mt01_v21.py"),
    ".github/workflows/hostops-v2.yml": (
        "tests/test_hostops_v2.py", "tests/test_hostops_ef02_202_recovery.py",
        "tests/test_mt01_v21.py"),
    # #710 G3 no-model static probe: exactly this trusted workflow in main,
    # with reviewed Python consumers. All unlisted controls continue HOLD.
    ".github/workflows/ef02-antigravity-headless-preflight.yml": (
        "tests/test_ef02.py", "tests/test_ef02_scope_main_integration.py",
        "tests/test_mt01_v21.py"),
    ".github/workflows/ef02-batch.yml": (
        "tests/test_ef02.py", "tests/test_minimum_test.py"),
    ".github/workflows/ef02-tests.yml": (
        "tests/test_minimum_test.py", "tests/test_pr_merge_gate.py"),
    ".github/workflows/a06-e01.yml": ("tests/test_a06_e01.py",),
    ".github/workflows/a07-capability.yml": ("tests/test_a07_capability.py",),
    ".github/workflows/a08-distribution.yml": ("tests/test_a08_distribution.py",),
    ".github/workflows/a10-opportunity.yml": ("tests/test_a10_m01.py",),
    ".github/workflows/ef02-reconcile-evidence.yml": ("tests/test_ef02.py",),
    ".github/workflows/ef02-watch.yml": ("tests/test_ef02.py",),
    ".github/workflows/hostops-ci.yml": ("tests/test_hostops_request.py",),
    ".github/workflows/hostops-v2-ci.yml": ("tests/test_hostops_v2.py",),
    "src/ai_commerce/engineering/impact_v21.py": (
        "tests/test_mt01_v21.py", "tests/test_minimum_test.py"),
    "src/ai_commerce/engineering/minimum_test.py": (
        "tests/test_minimum_test.py", "tests/test_ef02.py",
        "tests/test_ef02_mt01_registry.py"),
    # Explicit offline-only HostOps v4 Windows PLAN bootstrap. No service,
    # broker token, signed write, ACL mutation or installer execution path.
    "scripts/HostOps-V4-InstallPlan.ps1": (
        "tests/test_hostops_v3_integration.py", "tests/test_minimum_test.py"),
    # Independently reviewed operator-ATTENDED D5 script path only. Never
    # authorize arbitrary PowerShell, service creation or a Send/Wake command.
    "scripts/AI-Commerce-D5-Attended-CDP.ps1": (
        "tests/test_ef02_d5_chrome_acquisition.py", "tests/test_minimum_test.py",
        "tests/test_mt01_v21.py", "tests/test_pr_merge_gate.py"),
    # Independently reviewed exact D5 operator-bridge script path (source-only).
    # This mapping is NOT permission to enroll private receiver, call HostOps,
    # operate Chrome, mutate task scheduler, or send an existing Wake event.
    "scripts/AI-Commerce-D5-Operator-Bridge.ps1": (
        "tests/test_hostops_d5_control.py",
        "tests/test_ef02_d5_chrome_acquisition.py",
        "tests/test_hostops_personal.py",
        "tests/test_hostops_v3.py"),
    "config/hostops-v3/config-v4.example.json": (
        "tests/test_hostops_v3_integration.py", "tests/test_minimum_test.py"),
    "src/ai_commerce/remote/validation.py": (
        "tests/test_minimum_test.py", "tests/test_ef02.py"),
    "tests/test_mt01_v21.py": ("tests/test_mt01_v21.py",),
    "tests/test_pr_merge_gate.py": ("tests/test_pr_merge_gate.py",),
    # The merge gate also requires the real Node step PASS on Windows.
    "tests/ef02-watch.test.cjs": (),
    "tests/ef02-reconcile.test.cjs": (),
    ".github/scripts/ef02-watch.cjs": (),
    ".github/scripts/ef02-reconcile.cjs": (),
}


# A newly introduced component cannot exist in main's owner registry yet.
# Promote ONLY a declarative, additive TestGroup from the pinned PR HEAD.
# A candidate is never imported/executed, and cannot amend any existing owner,
# baseline logic, or privileged .github paths.
ONBOARDING_REGISTRY_PATH = "src/ai_commerce/engineering/minimum_test.py"
NEW_COMPONENT_MAX_GROUPS = 8
NEW_COMPONENT_MAX_SOURCE_BYTES = 256 * 1024
SAFE_COMPONENT = re.compile(r"[a-z][a-z0-9_-]{1,63}\Z")
SAFE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
SAFE_PACKAGE = re.compile(r"[a-z][a-z0-9_]*(?:/[a-z][a-z0-9_]*)*\Z")


def _registrations(source: str):
    tree = ast.parse(source)
    found = [node for node in tree.body if isinstance(node, ast.FunctionDef)
             and node.name == "approved_groups"]
    if len(found) != 1 or not isinstance(found[0].body[-1], ast.Return):
        raise ValueError("REGISTRY_FUNCTION_INVALID")
    returned = found[0].body[-1].value
    if not isinstance(returned, ast.Tuple):
        raise ValueError("REGISTRY_STATIC_RETURN_REQUIRED")
    by_name = {}
    for item in returned.elts:
        if (not isinstance(item, ast.Call) or not isinstance(item.func, ast.Name)
                or item.func.id != "TestGroup" or not item.args
                or not isinstance(item.args[0], ast.Constant)
                or not isinstance(item.args[0].value, str)):
            raise ValueError("REGISTRY_GROUP_SHAPE_INVALID")
        name = item.args[0].value
        if name in by_name:
            raise ValueError("DUPLICATE_REGISTRY_OWNER")
        by_name[name] = item
    return tree, returned, by_name


def _static_strings(node: ast.AST) -> tuple[str, ...]:
    if not isinstance(node, (ast.Tuple, ast.List)):
        raise ValueError("NEW_GROUP_REQUIRES_LITERAL_LIST")
    if any(not isinstance(item, ast.Constant) or type(item.value) is not str
           for item in node.elts):
        raise ValueError("NEW_GROUP_NONLITERAL_PATH")
    values = tuple(item.value for item in node.elts)
    if len(values) != len(set(values)) or len(values) > 40:
        raise ValueError("NEW_GROUP_DUPLICATE_OR_OVERSIZED_PATHS")
    return values


def _declared_paths(node: ast.AST) -> tuple[str, ...]:
    if isinstance(node, (ast.Tuple, ast.List)):
        return _static_strings(node)
    if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)):
        return _declared_paths(node.left) + _declared_paths(node.right)
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in {"sources", "contracts"} and not node.keywords
            and len(node.args) == (2 if node.func.id == "sources" else 1)
            and all(isinstance(x, ast.Constant) and type(x.value) is str for x in node.args)):
        if node.func.id == "sources":
            package, names = (x.value for x in node.args)
            if not SAFE_PACKAGE.fullmatch(package):
                raise ValueError("NEW_GROUP_BAD_PACKAGE")
            prefix, suffix = "src/ai_commerce/" + package + "/", ".py"
        else:
            names = node.args[0].value
            prefix, suffix = "contracts/", ".schema.json"
        values = names.split()
        if not values or len(values) > 40 or any(not SAFE_NAME.fullmatch(x) for x in values):
            raise ValueError("NEW_GROUP_BAD_STATIC_SOURCE_NAMES")
        return tuple(prefix + name + suffix for name in values)
    raise ValueError("NEW_GROUP_UNSUPPORTED_DECLARATION")


def _new_group(node: ast.Call):
    if len(node.args) != 4:
        raise ValueError("NEW_GROUP_INVALID_ARGUMENTS")
    name = node.args[0].value
    if not SAFE_COMPONENT.fullmatch(name):
        raise ValueError("NEW_GROUP_BAD_NAME")
    tests, acs, paths = (_declared_paths(node.args[i]) for i in (1, 2, 3))
    kwargs = {}
    for item in node.keywords:
        if item.arg not in {"consumers", "contracts"} or item.arg in kwargs:
            raise ValueError("NEW_GROUP_UNSUPPORTED_KEYWORD")
        kwargs[item.arg] = _declared_paths(item.value)
    if (not tests or not acs or not paths or len(paths) != len(set(paths))
            or any(not p.startswith("tests/test_") or not p.endswith(".py") for p in tests)
            or any(not p.startswith("src/ai_commerce/") or not p.endswith(".py") for p in paths)):
        raise ValueError("NEW_GROUP_INVALID_TEST_OR_SOURCE")
    for part in (tests, paths, kwargs.get("consumers", ()), kwargs.get("contracts", ())):
        if any(not p or p.startswith("/") or "\\" in p or ".." in p.split("/") for p in part):
            raise ValueError("NEW_GROUP_UNSAFE_PATH")
    return {"name": name, "tests": tests, "acs": acs, "paths": paths,
            "consumers": kwargs.get("consumers", ()),
            "contracts": kwargs.get("contracts", ())}


def review_new_component_registry(main_source: str, candidate_source: str,
                                  changed_files: list, existing_groups: tuple) -> tuple[dict, ...]:
    """Review added owner declarations as data; absolutely no candidate Python exec."""
    if len(candidate_source.encode("utf-8")) > NEW_COMPONENT_MAX_SOURCE_BYTES:
        raise ValueError("NEW_COMPONENT_REGISTRY_TOO_LARGE")
    main_tree, main_return, original = _registrations(main_source)
    candidate_tree, new_return, updated = _registrations(candidate_source)
    old_names = list(original)
    if [name for name in updated if name in original] != old_names:
        raise ValueError("EXISTING_OWNER_ORDER_CHANGED")
    additions = [name for name in updated if name not in original]
    if not additions or len(additions) > NEW_COMPONENT_MAX_GROUPS:
        raise ValueError("NO_BOUNDED_NEW_COMPONENT_OWNERS")
    # Remove ONLY the new owner calls, then AST equality proves no modification
    # to any old registration or to the rest of the protected MT-01 code.
    new_return.elts = [item for item in new_return.elts if item.args[0].value in original]
    if ast.dump(main_tree, include_attributes=False) != ast.dump(candidate_tree, include_attributes=False):
        raise ValueError("EXISTING_TRUSTED_REGISTRY_MUTATED")
    changes = {f["filename"]: f["status"] for f in changed_files}
    if changes.get(ONBOARDING_REGISTRY_PATH) != "modified":
        raise ValueError("CANDIDATE_OWNER_REGISTRY_NOT_CHANGED")
    existing_tests = {path for group in existing_groups for path in group.tests}
    existing_owned = {path for group in existing_groups
                      for path in (*group.paths, *group.tests, *group.consumers, *group.contracts)}
    fresh_tests, fresh_paths = set(), set()
    entries = []
    for name in additions:
        entry = _new_group(updated[name])
        if (set(entry["tests"]) & (existing_tests | fresh_tests)
                or set(entry["paths"]) & (existing_owned | fresh_paths)):
            raise ValueError("NEW_GROUP_STEALS_EXISTING_OWNER")
        if any(changes.get(path) != "added" for path in (*entry["tests"], *entry["paths"])):
            raise ValueError("NEW_GROUP_TEST_OR_SOURCE_NOT_ADDED")
        # Existing consumers must be backed by the reviewed main registry;
        # new consumers/contracts must be explicitly added with the candidate.
        if any(path not in existing_owned and changes.get(path) != "added"
               for path in (*entry["consumers"], *entry["contracts"])):
            raise ValueError("NEW_GROUP_UNPROVEN_CONSUMER_OR_CONTRACT")
        fresh_tests.update(entry["tests"])
        fresh_paths.update(entry["paths"])
        entries.append(entry)
    return tuple(entries)


def review_existing_owner_source_additions(main_source: str, candidate_source: str,
                                           changed_files: list,
                                           existing_groups: tuple) -> tuple[dict, ...]:
    """Admit ONLY appended, newly added engineering Python source in an old owner.

    The candidate is AST-parsed but never imported. All old owner tests, ACs,
    consumers and contracts must remain byte-for-AST unchanged. This is a
    generic owner extension, not a one-off exception for an Issue or path.
    """
    if len(candidate_source.encode("utf-8")) > NEW_COMPONENT_MAX_SOURCE_BYTES:
        raise ValueError("EXISTING_OWNER_REGISTRY_TOO_LARGE")
    original_tree, _, originals = _registrations(main_source)
    candidate_tree, _, updated = _registrations(candidate_source)
    if list(originals) != list(updated):
        raise ValueError("EXISTING_OWNER_IDENTITY_OR_ORDER_CHANGED")
    changes = {f.get("filename"): f.get("status") for f in changed_files
               if isinstance(f, dict)}
    if changes.get(ONBOARDING_REGISTRY_PATH) != "modified":
        raise ValueError("EXISTING_OWNER_REGISTRY_NOT_CHANGED")
    trusted = {g.name: g for g in existing_groups}
    owned = {p for g in existing_groups
             for p in (*g.paths, *g.tests, *g.consumers, *g.contracts)}
    if set(trusted) != set(originals):
        raise ValueError("TRUSTED_OWNER_MAP_MISMATCH")
    entries = []
    additions = set()
    for name, before in originals.items():
        after = updated[name]
        if ast.dump(before, include_attributes=False) == ast.dump(after, include_attributes=False):
            continue
        if (len(before.args) != len(after.args)
                or len(before.args) < 4
                or [ast.dump(x, include_attributes=False) for x in before.keywords] !=
                   [ast.dump(x, include_attributes=False) for x in after.keywords]
                or any(ast.dump(x, include_attributes=False) !=
                       ast.dump(y, include_attributes=False)
                       for i, (x, y) in enumerate(zip(before.args, after.args)) if i != 3)):
            raise ValueError("EXISTING_OWNER_TEST_AC_OR_CONSUMER_CHANGED")
        old_paths, new_paths = before.args[3], after.args[3]
        if (not isinstance(old_paths, ast.Tuple) or not isinstance(new_paths, ast.Tuple)
                or len(new_paths.elts) <= len(old_paths.elts)
                or any(ast.dump(x, include_attributes=False) != ast.dump(y, include_attributes=False)
                       for x, y in zip(old_paths.elts, new_paths.elts))):
            raise ValueError("EXISTING_OWNER_PATHS_NOT_APPEND_ONLY")
        fresh = []
        for node in new_paths.elts[len(old_paths.elts):]:
            if (not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Add)
                    or not isinstance(node.left, ast.Name) or node.left.id != "eng"
                    or not isinstance(node.right, ast.Constant)
                    or type(node.right.value) is not str
                    or not SAFE_NAME.fullmatch(node.right.value.removesuffix(".py"))
                    or not node.right.value.endswith(".py")):
                raise ValueError("EXISTING_OWNER_NEW_SOURCE_NOT_STATIC_ENGINEERING_PYTHON")
            path = "src/ai_commerce/engineering/" + node.right.value
            if path in owned or changes.get(path) != "added":
                raise ValueError("EXISTING_OWNER_SOURCE_NOT_NEWLY_ADDED")
            fresh.append(path)
            additions.add(path)
        if len(fresh) != len(set(fresh)) or not fresh:
            raise ValueError("EXISTING_OWNER_DUPLICATE_NEW_SOURCE")
        entries.append({"name": name, "paths": tuple(fresh),
                        "tests": tuple(trusted[name].tests), "contracts": ()})
        # Undo only trusted additive owner-path edits; every other statement
        # in approved_groups must remain exactly the same AST.
        after.args[3] = old_paths
    if not entries or len(entries) > NEW_COMPONENT_MAX_GROUPS or len(additions) > 16:
        raise ValueError("NO_BOUNDED_EXISTING_OWNER_ADDITIONS")
    main_fn = next(n for n in original_tree.body if isinstance(n, ast.FunctionDef)
                   and n.name == "approved_groups")
    candidate_fn = next(n for n in candidate_tree.body if isinstance(n, ast.FunctionDef)
                        and n.name == "approved_groups")
    if ast.dump(main_fn, include_attributes=False) != ast.dump(candidate_fn, include_attributes=False):
        raise ValueError("EXISTING_OWNER_UNRELATED_REGISTRY_MUTATION")
    return tuple(entries)


def _read_candidate_registry(api: Callable, base: str, head: str) -> str:
    path = f"{base}/contents/{ONBOARDING_REGISTRY_PATH}?ref={head}"
    response = api(path)
    if (not isinstance(response, dict) or response.get("type") != "file"
            or response.get("encoding") != "base64"
            or not isinstance(response.get("content"), str)
            or not isinstance(response.get("sha"), str)):
        raise ValueError("NEW_GROUP_GITHUB_FILE_UNPROVEN")
    try:
        data = base64.b64decode(response["content"], validate=False)
        if len(data) > NEW_COMPONENT_MAX_SOURCE_BYTES:
            raise ValueError("NEW_GROUP_SOURCE_TOO_LARGE")
        # A real Git blob hash, not merely a self-described file label.
        expected = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        if expected != response["sha"]:
            raise ValueError("NEW_GROUP_GITHUB_BLOB_INTEGRITY_FAILED")
        return data.decode("utf-8")
    except (binascii.Error, UnicodeError) as exc:
        raise ValueError("NEW_GROUP_GITHUB_FILE_INVALID") from exc


def onboarded_groups_for_pr(api: Callable, base: str, head: str, changed_files: list):
    changes = {f.get("filename"): f.get("status") for f in changed_files
               if isinstance(f, dict)}
    if (changes.get(ONBOARDING_REGISTRY_PATH) != "modified"
            or not any(status == "added" and isinstance(path, str)
                       and path.startswith("src/ai_commerce/") and path.endswith(".py")
                       for path, status in changes.items())):
        return ()
    main_source = (Path(__file__).resolve().parents[2] / ONBOARDING_REGISTRY_PATH).read_text(encoding="utf-8")
    candidate_source = _read_candidate_registry(api, base, head)
    try:
        return review_new_component_registry(main_source, candidate_source,
                                             changed_files, approved_groups())
    except ValueError:
        return review_existing_owner_source_additions(
            main_source, candidate_source, changed_files, approved_groups())


def reviewed_manifest_groups_for_pr(api: Callable, base: str, head: str,
                                    changed_files: list) -> tuple[dict, ...]:
    """Trusted, GitHub-blob-backed owner admission for V2.2 one-PR components.

    Runs from protected main. Candidate Python, manifests as instructions,
    unregistered shell commands and existing owner overrides are never run.
    """
    changes = {f.get("filename"): f.get("status") for f in changed_files
               if isinstance(f, dict)}
    paths = sorted(p for p, status in changes.items() if
                   isinstance(p, str) and
                   p.startswith("work_items/mt01-components/") and p.endswith(".json"))
    if not paths:
        return ()
    if (len(paths) > NEW_COMPONENT_MAX_GROUPS
            or ONBOARDING_REGISTRY_PATH in changes
            or any(changes[p] != "added" for p in paths)):
        raise ValueError("MANIFEST_ONBOARDING_CHANGE_UNREVIEWED")
    current = protected_owner_groups()
    existing_names = {g.name for g in current}
    owned = {p for g in current for p in
             (*g.paths, *g.tests, *g.consumers, *g.contracts)}
    accepted = []
    new_owned = set()
    for path in paths:
        response = api(f"{base}/contents/{path}?ref={head}")
        if (not isinstance(response, dict) or response.get("type") != "file"
                or response.get("encoding") != "base64"
                or not isinstance(response.get("sha"), str)
                or not isinstance(response.get("content"), str)):
            raise ValueError("ONBOARD_GITHUB_BLOB_UNPROVEN")
        raw = base64.b64decode(response["content"])
        if len(raw) > 32768:
            raise ValueError("ONBOARD_MANIFEST_TOO_LARGE")
        actual_sha = hashlib.sha1(
            b"blob " + str(len(raw)).encode() + bytes([0]) + raw).hexdigest()
        if response["sha"] != actual_sha:
            raise ValueError("ONBOARD_MANIFEST_BLOB_MISMATCH")
        data = json.loads(raw.decode("utf-8"))
        fields = {"schema_version", "component", "sources", "tests",
                  "acs", "consumers", "contracts"}
        if not isinstance(data, dict) or set(data) != fields:
            raise ValueError("ONBOARD_MANIFEST_UNTRUSTED_FIELDS")
        name = data["component"]
        if (data["schema_version"] != "MT01ComponentOwner.v1"
                or not isinstance(name, str) or not SAFE_COMPONENT.fullmatch(name)
                or path != f"work_items/mt01-components/{name}.json"
                or name in existing_names):
            raise ValueError("ONBOARD_MANIFEST_OWNER_ID_INVALID")
        records = {}
        for key in ("sources", "tests", "acs", "consumers", "contracts"):
            values = data[key]
            if (not isinstance(values, list) or len(values) > 40
                    or (key in ("sources", "tests", "acs") and not values)
                    or any(type(v) is not str or not v or len(v) > 240 for v in values)
                    or len(values) != len(set(values))):
                raise ValueError("ONBOARD_MANIFEST_INVALID_" + key)
            records[key] = tuple(values)
        sources, tests, acs = (records[k] for k in ("sources", "tests", "acs"))
        consumers, contracts = records["consumers"], records["contracts"]
        if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", ac) for ac in acs):
            raise ValueError("ONBOARD_MANIFEST_INVALID_AC")
        if any(not (p.startswith("src/ai_commerce/") and p.endswith(".py")
                     and not p.startswith(("src/ai_commerce/engineering/",
                                           "src/ai_commerce/remote/"))
                     and re.fullmatch(r"[A-Za-z0-9_/-]+\.py", p))
               for p in sources):
            raise ValueError("ONBOARD_MANIFEST_BAD_SOURCE")
        if any(not re.fullmatch(r"tests/test_[A-Za-z0-9_]+\.py", p) for p in tests):
            raise ValueError("ONBOARD_MANIFEST_BAD_TEST")
        if any(not (p.startswith("src/ai_commerce/") and p.endswith(".py")
                     and re.fullmatch(r"[A-Za-z0-9_/-]+\.py", p))
               for p in consumers):
            raise ValueError("ONBOARD_MANIFEST_BAD_CONSUMER")
        if any(not (p.startswith("contracts/") and p.endswith(".schema.json")
                     and re.fullmatch(r"[A-Za-z0-9_./-]+", p)
                     and ".." not in p.split("/"))
               for p in contracts):
            raise ValueError("ONBOARD_MANIFEST_BAD_CONTRACT")
        fresh = set(sources) | set(tests)
        if (fresh & (owned | new_owned)
                or any(changes.get(p) != "added" for p in fresh)
                or any(p not in owned and p not in sources for p in consumers)
                or any(p not in owned and changes.get(p) != "added" for p in contracts)):
            raise ValueError("ONBOARD_MANIFEST_COVERAGE_INCOMPLETE")
        new_owned.update(fresh)
        existing_names.add(name)
        accepted.append({"name": name, "paths": sources, "tests": tests,
                         "consumers": consumers, "acs": acs,
                         "contracts": (*contracts, path)})
    return tuple(accepted)


def reviewed_coverage_for_changed_files(files: object, *, onboarded_groups=()):
    """Return authoritative changed paths + minimal reviewed control witness.

    This is a conservative control-file policy, not yet a global trusted
    consumer-graph oracle for arbitrary new product components.
    """
    if not isinstance(files, list) or not files or len(files) >= 100:
        return None
    changed = set()
    required = set()
    for entry in files:
        if not isinstance(entry, dict):
            return None
        name, status = entry.get("filename"), entry.get("status")
        if (not isinstance(name, str) or not name or name.startswith("/") or
            "\\" in name or ".." in name.split("/") or
            status not in ("added", "modified", "removed", "changed")):
            return None
        changed.add(name)
        if name in REVIEWED_CONTROL_TESTS:
            required.update(REVIEWED_CONTROL_TESTS[name])
        elif name.startswith(".github/"):
            return None
        elif name.startswith("tests/test_") and name.endswith(".py"):
            required.add(name)
    if len(changed) != len(files):
        return None
    # The merge gate's main-tree owner map is independent of candidate plans.
    # Existing components inherit full reviewed owner/consumer obligations.
    groups = protected_owner_groups()
    trusted_test_paths = {test for group in groups for test in group.tests}
    newly_owned = {}
    for admission in onboarded_groups:
        for consumer in admission.get("consumers", ()):
            if consumer in admission["paths"]:
                continue
            owners = [g for g in groups if consumer in g.paths]
            if not owners:
                return None
            for owner in owners:
                required.update(owner.tests)
    for group in onboarded_groups:
        # An additive source in an existing owner reuses its already-registered
        # tests. Those test files may be MODIFIED by the same PR; only truly
        # new tests and source/contract paths must have GitHub status ADDED.
        # The onboarding oracle independently rejects replacing old owner tests.
        required.update(group["tests"])
        fresh_tests = (test for test in group["tests"] if test not in trusted_test_paths)
        for path in (*group["paths"], *fresh_tests, *group["contracts"]):
            newly_owned.setdefault(path, set()).update(group["tests"])
    for path in changed:
        owning = [g for g in groups if path in
                  (set(g.paths) | set(g.tests) | set(g.consumers) | set(g.contracts))]
        for group in owning:
            required.update(group.tests)
        new_group_tests = newly_owned.get(path)
        if new_group_tests is not None:
            if next((e["status"] for e in files if e["filename"] == path), None) != "added":
                return None
            required.update(new_group_tests)
        if (not owning and new_group_tests is None and path not in REVIEWED_CONTROL_TESTS and
                (path.startswith(("src/ai_commerce/", "contracts/", "scripts/")) or
                 path.endswith((".py", ".cjs", ".ps1", ".sh", ".ts", ".tsx", ".js")))):
            return None
    return tuple(sorted(changed)), tuple(sorted(required))




@dataclass(frozen=True)
class Verdict:
    status: str
    reason: str
    pr: int | None = None
    head: str = ""
    ci_run: int | None = None
    # Internal preflight binding, not a change to the notification receipt.
    verified_main: str = ""
    verified_base: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason,
                "pr": self.pr, "head_sha": self.head, "ci_run": self.ci_run}


def approval_text(pr: int, head: str, base: str, *, revoke: bool = False) -> str:
    if type(pr) is not int or pr <= 0 or not SHA.fullmatch(head) or not SHA.fullmatch(base):
        raise ValueError("INVALID_APPROVAL_BINDING")
    directive = REVOKE if revoke else APPROVAL
    return f"{directive}\npr={pr}\nhead_sha={head}\nbase_sha={base}"


def parse_approval(text: object) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    lines = text.strip().splitlines()
    if len(lines) != 4 or lines[0] not in (APPROVAL, REVOKE):
        return None
    try:
        pr = int(lines[1].removeprefix("pr="))
        head = lines[2].removeprefix("head_sha=")
        base = lines[3].removeprefix("base_sha=")
        if text.strip() != approval_text(pr, head, base, revoke=lines[0] == REVOKE):
            return None
    except ValueError:
        return None
    return {"pr": pr, "head": head, "base": base, "revoke": lines[0] == REVOKE}


def owner_directive(comments: list, owner: str) -> dict | None:
    """Latest owner-backed Brain decision wins. No old Human token accepted."""
    directives = []
    for item in comments:
        if (not isinstance(item, dict) or not isinstance(item.get("user"), dict) or
                item["user"].get("login") != owner):
            continue
        if item.get("author_association") != "OWNER":
            continue
        parsed = parse_approval(item.get("body"))
        if parsed and type(item.get("id")) is int:
            directives.append((item["id"], parsed))
    return max(directives, key=lambda pair: pair[0])[1] if directives else None


def latest_exact_ci(runs: list, head: str) -> dict | None:
    valid = [r for r in runs if isinstance(r, dict) and
             r.get("event") == "pull_request" and r.get("head_sha") == head and
             str(r.get("path", "")).split("@")[0] == CI_WORKFLOW and
             type(r.get("id")) is int]
    return max(valid, key=lambda r: (str(r.get("created_at") or ""), r["id"])) if valid else None


def verified_jobs(jobs: list) -> bool:
    """A successful wrapper or skipped pytest is not proof of verified code."""
    if not isinstance(jobs, list):
        return False
    needed = {"tests (windows-latest)"}
    observed = set()
    for job in jobs:
        if not isinstance(job, dict) or job.get("name") not in needed:
            continue
        if job.get("status") != "completed" or job.get("conclusion") != "success":
            continue
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        steps_by_name = {s.get("name"): s.get("conclusion") for s in steps
                         if isinstance(s, dict) and isinstance(s.get("name"), str)}
        if (steps_by_name.get(PYTEST_STEP) == "success" and
                steps_by_name.get(NODE_STEP) == "success" and
                steps_by_name.get(RECEIPT_STEP) == "success" and
                steps_by_name.get(ORACLE_STEP) == "success"):
            observed.add(job["name"])
    return observed == needed


def verified_v21_artifacts(value: object, run_id: int, expected_head: str) -> bool:
    """Ensure the Windows CI job uploaded authentic GitHub run metadata.

    The GitHub metadata is externally attestable; candidate-supplied receipt
    bytes require a separate independent coverage oracle before final rollout.
    """
    if not isinstance(value, dict) or not isinstance(value.get("artifacts"), list):
        return False
    artifacts = value["artifacts"]
    if len(artifacts) >= 100 or any(not isinstance(a, dict) for a in artifacts):
        return False
    for os_name in ("windows-latest",):
        matches = [a for a in artifacts if a.get("name") == f"mt01-v21-{os_name}-{run_id}"]
        if len(matches) != 1:
            return False
        record = matches[0]
        provenance = record.get("workflow_run")
        if (type(record.get("id")) is not int or record["id"] < 1 or
                record.get("expired") is not False or
                type(record.get("size_in_bytes")) is not int or
                record["size_in_bytes"] <= 100 or not isinstance(provenance, dict) or
                provenance.get("id") != run_id or provenance.get("head_sha") != expected_head):
            return False
    return True


def _github_utc_epoch(value: object) -> float | None:
    """Parse independently returned UTC GitHub timestamps; fail closed."""
    if type(value) is not str or not value.endswith("Z"):
        return None
    try:
        value = datetime.fromisoformat(value[:-1] + "+00:00")
        return value.timestamp()
    except (ValueError, OverflowError):
        return None


def _artifacts_in_attempt(proof: object, *, started: str,
                          finished: str) -> dict | None:
    """Discard previous attempts' identically named uploaded artifacts.

    The API proves the attempt's start/end, and GitHub owns artifact creation
    timestamps. Normal per-run provenance and receipt ZIP validation still apply.
    """
    if not isinstance(proof, dict) or not isinstance(proof.get("artifacts"), list):
        return None
    start, end = _github_utc_epoch(started), _github_utc_epoch(finished)
    if start is None or end is None or start > end:
        return None
    selected = []
    for record in proof["artifacts"]:
        if not isinstance(record, dict):
            return None
        created = _github_utc_epoch(record.get("created_at"))
        if created is None:
            return None
        if start <= created <= end:
            selected.append(record)
    return {"artifacts": selected}


EF02_MARKER = "\n\nEF02-CANDIDATE-EVIDENCE-V1\n"
EF02_SOURCE_WORKFLOWS = {
    ".github/workflows/issue-ingress.yml",
    ".github/workflows/ef02-batch.yml",
}


def _ef02_proof_trace(stage: str) -> None:
    """Emit bounded diagnostic stages, never URLs, bearer tokens or artifact data."""
    # Old EF02 candidate branches carry their historical review workflow YAML;
    # that event can lack the new EF02_PROOF_TRACE env despite checkout of the
    # current protected-main script. Default to safe stage-only diagnostics.
    if os.environ.get("EF02_PROOF_TRACE", "1") == "1":
        print("EF02_ORIGINAL_PROOF_STAGE=" + stage, flush=True)


def _ef02_final_junit_root(archive: zipfile.ZipFile, report_name: str,
                           action: dict, evidence: dict) -> str | None:
    """Select the candidate-bound final Verify–Fix invocation, never mix rounds."""
    attempt = evidence["attempt_id"]
    action_id = evidence["action_id"]
    if not all(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value)
               for value in (attempt, action_id)):
        raise ValueError("Invalid EF02 action identity")
    root = report_name.removesuffix("/batch_result.json") + "/" + action_id + "-" + attempt + "/ef01"
    invocations = action.get("ef01_invocations")
    if invocations is None and "invocation_count" not in action:
        # Historic flat archives are still supported. A modern archive must
        # not silently downgrade to stale flat evidence if metadata is absent.
        if any(re.fullmatch(r".+/ef01/invocations/.*", name)
               for name in archive.namelist()):
            raise ValueError("Missing invocation metadata")
        return None
    if (not isinstance(invocations, list) or not 1 <= len(invocations) <= 100
            or type(action.get("invocation_count")) is not int
            or action["invocation_count"] != len(invocations)):
        raise ValueError("Invalid invocation inventory")
    for index, invocation in enumerate(invocations):
        if (not isinstance(invocation, dict)
                or invocation.get("attempt_id") != attempt
                or invocation.get("invocation_id") != f"{attempt}:invocation-{index:03d}"
                or invocation.get("evidence_dir") != f"invocations/{index:03d}"):
            raise ValueError("Invalid invocation identity")
    final = invocations[-1]
    hashes = evidence["verification"]["evidence_sha256"]
    if (final.get("status") != "BUILD_VERIFIED_FOR_SCOPE"
            or type(final.get("verify_exit_code")) is not int
            or final["verify_exit_code"] != 0
            or final.get("evidence_sha256") != hashes
            or final.get("candidate_file_sha256") != evidence["candidate_file_sha256"]
            or final.get("tracked_diff_sha256") != evidence.get("tracked_diff_sha256")):
        raise ValueError("Final invocation does not match candidate")
    final_root = root + "/" + final["evidence_dir"]
    observed_dirs = {match.group(1) for name in archive.namelist()
                     if (match := re.fullmatch(re.escape(root) + r"/(invocations/\d{3})/.+", name))}
    if observed_dirs != {f"invocations/{i:03d}" for i in range(len(invocations))}:
        raise ValueError("Incomplete or unexpected invocation directories")
    name = final_root + "/invocation_result.json"
    if archive.namelist().count(name) != 1 or archive.getinfo(name).file_size > 2 * 1024 * 1024:
        raise ValueError("Missing or ambiguous invocation result")
    if json.loads(archive.read(name)) != final:
        raise ValueError("Invocation result mismatch")
    files = final.get("evidence_files")
    if not isinstance(files, dict) or any(
            files.get(key) != final["evidence_dir"] + f"/mt01.{match.group(1)}.junit.xml"
            for key in hashes if (match := re.fullmatch(r"mt01_(\d+)_junit", key))):
        raise ValueError("Invalid final JUnit path mapping")
    return final_root


def _ef02_verified_junit_closure(archive: zipfile.ZipFile,
                                 hashes: dict[str, str],
                                 required_tests: set[str], *,
                                 invocation_root: str | None = None) -> bool:
    """Prove registered consumers from original hashed Windows MT-01 JUnit.

    EF01 may run a focused verification.argv plus a separate registered MT-01
    owner/consumer closure. The argv alone is not the executed test inventory.
    Only the run-custodied EF02 ZIP with exact candidate-bound SHA256 hashes
    can attest the additional Windows cases; no synthetic filename list counts.
    """
    expected = {}
    for key, digest in hashes.items():
        matched = re.fullmatch(r"mt01_(\d+)_junit", key)
        if not matched:
            continue
        index = int(matched.group(1))
        if (index in expected or not re.fullmatch(r"[0-9a-f]{64}", str(digest))):
            return False
        expected[index] = digest
    if not 1 <= len(expected) <= 100:
        return False
    actual = {}
    for name in archive.namelist():
        pattern = (re.escape(invocation_root) + r"/mt01\.(\d+)\.junit\.xml"
                   if invocation_root is not None else r".+/ef01/mt01\.(\d+)\.junit\.xml")
        matched = re.fullmatch(pattern, name)
        if not matched:
            continue
        index = int(matched.group(1))
        if index in actual:
            return False
        actual[index] = name
    if set(actual) != set(expected):
        return False
    required_modules = {p: p.removesuffix(".py").replace("/", ".")
                        for p in required_tests}
    observed_pass = set()
    try:
        for index, name in actual.items():
            if archive.getinfo(name).file_size > 2 * 1024 * 1024:
                return False
            raw = archive.read(name)
            if hashlib.sha256(raw).hexdigest() != expected[index]:
                return False
            root = ET.fromstring(raw)
            if root.tag not in ("testsuites", "testsuite"):
                return False
            suites = (root,) if root.tag == "testsuite" else root.findall("testsuite")
            if not suites or any(s.get("failures") != "0" or s.get("errors") != "0"
                                 for s in suites):
                return False
            for case in root.iter("testcase"):
                if any(child.tag in ("failure", "error") for child in case):
                    return False
                if case.find("skipped") is not None:
                    continue
                classname = case.get("classname", "")
                for path, module in required_modules.items():
                    if classname == module or classname.startswith(module + "."):
                        observed_pass.add(path)
    except (ET.ParseError, KeyError, ValueError, OSError, RuntimeError):
        return False
    return required_tests <= observed_pass


def verified_ef02_candidate(api: Callable[[str], Any], repository: str,
                            head: str, changed_files: object) -> bool:
    """Reuse a genuine EF02 Windows PASS on unchanged candidate bytes.

    This is independent of candidate-supplied CI flags. A later edited or
    rebased candidate, missing owner/consumer coverage, failed/expired run or
    incomplete artifact MUST go through regular PR CI. Only protected-main
    code calls this function. A canonical independent Brain PASS is separate.
    """
    _ef02_proof_trace("START")
    if (not SHA.fullmatch(head) or not isinstance(changed_files, list)
            or not 1 <= len(changed_files) < 100
            or not callable(getattr(api, "read_artifact", None))):
        _ef02_proof_trace("INVALID_INPUT")
        return False
    base = f"/repos/{repository}"
    try:
        paths = [item["filename"] for item in changed_files]
        if (any(not isinstance(item, dict) or item.get("status") not in
                ("added", "modified") for item in changed_files)
                or len(paths) != len(set(paths))
                or any(not isinstance(p, str) or p.startswith(".github/")
                       or ".." in p.split("/") for p in paths)):
            return False
        coverage = reviewed_coverage_for_changed_files(changed_files)
        if coverage is None:
            _ef02_proof_trace("UNREVIEWED_SCOPE")
            return False
        _, required_tests = coverage
        _ef02_proof_trace("SCOPE_AND_COVERAGE_VERIFIED")
        commit = api(f"{base}/git/commits/{head}")
        if not isinstance(commit, dict) or commit.get("sha") != head:
            return False
        message = commit.get("message")
        if not isinstance(message, str) or message.count(EF02_MARKER) != 1:
            return False
        title, payload = message.split(EF02_MARKER)
        evidence = json.loads(payload)
        if (not isinstance(evidence, dict) or
                title != "EF02 candidate attempt " + str(evidence.get("attempt_id")) or
                payload != json.dumps(evidence, sort_keys=True, separators=(",", ":"),
                                      ensure_ascii=True, allow_nan=False) or
                evidence.get("version") != 1 or evidence.get("status") != "CANDIDATE_READY" or
                evidence.get("scope_valid") is not True or
                evidence.get("review_required") is not False or
                evidence.get("out_of_scope_files") != [] or
                evidence.get("changed_files") != sorted(paths) or
                not set(paths) <= set(evidence.get("allowed_paths", [])) or
                set(evidence.get("candidate_file_sha256", {})) != set(paths)):
            return False
        parent = evidence.get("effective_source_sha")
        if (not isinstance(parent, str) or not SHA.fullmatch(parent)
                or [p.get("sha") for p in commit.get("parents", [])] != [parent]):
            return False
        verify = evidence.get("verification")
        origin = evidence.get("provenance")
        if not isinstance(verify, dict) or not isinstance(origin, dict):
            return False
        argv = verify.get("argv")
        if (verify.get("status") != "BUILD_VERIFIED_FOR_SCOPE" or
                verify.get("exit_code") != 0 or
                not isinstance(argv, list) or
                not all(isinstance(t, str) for t in argv) or
                not isinstance(verify.get("evidence_sha256"), dict) or
                not verify["evidence_sha256"] or
                not isinstance(verify.get("report_sha256"), str) or
                not re.fullmatch(r"[0-9a-f]{64}", verify["report_sha256"])):
            return False
        _ef02_proof_trace("COMMIT_AND_VERIFICATION_VERIFIED")
        run_id = int(origin.get("run_id", ""))
        run_attempt = int(origin.get("run_attempt", ""))
        if not 1 <= run_id or not 1 <= run_attempt <= 100:
            return False
        # Verify each changed blob directly from GitHub; a no-change branch
        # rewrite or synthetic commit-message PASS is not sufficient.
        for path in paths:
            item = api(f"{base}/contents/{urllib.parse.quote(path, safe='/')}?ref={head}")
            if (not isinstance(item, dict) or item.get("encoding") != "base64"
                    or not isinstance(item.get("content"), str)):
                return False
            raw = base64.b64decode(item["content"], validate=False)
            if (len(raw) > 2 * 1024 * 1024 or
                    hashlib.sha256(raw).hexdigest() != evidence["candidate_file_sha256"][path]):
                return False
        _ef02_proof_trace("ALL_SOURCE_HASHES_VERIFIED")
        run = api(f"{base}/actions/runs/{run_id}")
        if (not isinstance(run, dict) or run.get("id") != run_id or
                run.get("run_attempt") != run_attempt or
                run.get("path") not in EF02_SOURCE_WORKFLOWS or
                run.get("event") not in ("issues", "workflow_dispatch") or
                run.get("head_sha") != evidence.get("source_sha") or
                run.get("actor", {}).get("login") != repository.split("/")[0] or
                run.get("status") != "completed" or run.get("conclusion") != "success"):
            return False
        jobs = api(f"{base}/actions/runs/{run_id}/attempts/{run_attempt}/jobs?per_page=100")
        if not isinstance(jobs, dict) or not isinstance(jobs.get("jobs"), list):
            return False
        executors = [j for j in jobs["jobs"] if isinstance(j, dict)
                     and j.get("name") in ("ef02 / execute", "execute")]
        if len(executors) != 1 or executors[0].get("conclusion") != "success":
            return False
        steps = {s.get("name"): s.get("conclusion")
                 for s in executors[0].get("steps", []) if isinstance(s, dict)}
        if (steps.get("Execute bounded concurrent EF01 jobs") != "success" or
                steps.get("Preserve all attempt evidence even when actions fail") != "success"):
            return False
        _ef02_proof_trace("ORIGINAL_WINDOWS_RUN_AND_JOB_VERIFIED")
        listed = api(f"{base}/actions/runs/{run_id}/artifacts?per_page=100")
        if not isinstance(listed, dict) or not isinstance(listed.get("artifacts"), list):
            return False
        matches = [a for a in listed["artifacts"] if isinstance(a, dict)
                   and a.get("name") == f"ef02-results-{run_id}-{run_attempt}"]
        if len(matches) != 1:
            return False
        artifact = matches[0]
        custody = artifact.get("workflow_run")
        if (artifact.get("expired") is not False or
                type(artifact.get("id")) is not int or
                not isinstance(custody, dict) or
                custody.get("id") != run_id or
                custody.get("head_sha") != evidence["source_sha"]):
            return False
        _ef02_proof_trace("ARTIFACT_CUSTODY_VERIFIED")
        data = api.read_artifact(artifact["id"])
        _ef02_proof_trace("ARTIFACT_ZIP_DOWNLOADED")
        if not isinstance(data, bytes) or len(data) > 24 * 1024 * 1024:
            return False
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = [n for n in archive.namelist() if n.endswith("/batch_result.json")]
            if len(names) != 1 or archive.getinfo(names[0]).file_size > 2 * 1024 * 1024:
                return False
            report = json.loads(archive.read(names[0]))
            if (not isinstance(report, dict) or report.get("status") != "COMPLETE" or
                    str(report.get("github_workflow_run_id")) != str(run_id) or
                    not isinstance(report.get("actions"), list)):
                return False
            _ef02_proof_trace("BATCH_REPORT_VERIFIED")
            matching = [a for a in report["actions"] if isinstance(a, dict) and
                        a.get("attempt_id") == evidence["attempt_id"] and
                        a.get("action_id") == evidence["action_id"]]
            verified = (len(matching) == 1 and matching[0].get("status") == "CANDIDATE_READY"
                        and matching[0].get("candidate_sha") == head
                        and matching[0].get("candidate_evidence") == evidence)
            if not verified:
                _ef02_proof_trace("FINAL_EVIDENCE_MISMATCH")
                return False
            if not set(required_tests) <= set(argv):
                invocation_root = _ef02_final_junit_root(archive, names[0], matching[0], evidence)
                if not _ef02_verified_junit_closure(
                        archive, verify["evidence_sha256"], set(required_tests),
                        invocation_root=invocation_root):
                    _ef02_proof_trace("REQUIRED_CONSUMER_JUNIT_UNPROVEN")
                    return False
                _ef02_proof_trace("REQUIRED_CONSUMER_JUNIT_VERIFIED")
        _ef02_proof_trace("FINAL_EXACT_EVIDENCE_MATCH" if verified else "FINAL_EVIDENCE_MISMATCH")
        return verified
    except urllib.error.HTTPError as exc:
        _ef02_proof_trace("GITHUB_HTTP_" + str(exc.code))
        return False
    except (KeyError, ValueError, TypeError, AttributeError, OSError, OverflowError,
            binascii.Error, zipfile.BadZipFile, urllib.error.URLError) as exc:
        _ef02_proof_trace("EVIDENCE_ERROR_" + type(exc).__name__)
        return False


def noninterfering_main_advance(api: Callable[[str], Any], base: str,
                                  pinned_base: str, current_main: str,
                                  pr_files: object, *, legacy=False) -> bool:
    """Screen owner/consumer drift; ordinary R06 also requires reviewed execution proof.

    A registered independent owner may change its own existing source and
    tests without invalidating another owner's exact-head Windows receipt.
    Unregistered tests, shared owner/consumer tests, protected CI controls,
    dependencies, divergent history and incomplete comparisons remain HOLD.
    This never substitutes a passing CI run or artifact.
    """
    if (not SHA.fullmatch(pinned_base) or not SHA.fullmatch(current_main) or
            pinned_base == current_main):
        return False
    original = reviewed_coverage_for_changed_files(pr_files)
    if original is None:
        return False
    compare = api(f"{base}/compare/{pinned_base}...{current_main}")
    if not isinstance(compare, dict):
        return False
    merge_base = compare.get("merge_base_commit")
    if (compare.get("status") != "ahead" or
            not isinstance(merge_base, dict) or
            merge_base.get("sha") != pinned_base or
            type(compare.get("ahead_by")) is not int or
            compare["ahead_by"] < 1 or
            (legacy and compare["ahead_by"] > 20) or
            compare.get("behind_by") != 0 or
            type(compare.get("total_commits")) is not int or
            compare["total_commits"] != compare["ahead_by"]):
        return False
    drift_files = compare.get("files")
    if not isinstance(drift_files, list) or not drift_files or len(drift_files) >= 100:
        return False
    # Trust only current protected-main component registrations. A test file
    # that merely follows tests/test_*.py naming is not sufficient evidence.
    # The remote/ owner is also eligible only for a previously registered
    # modification; arbitrary remote paths remain fail-closed.
    groups = protected_owner_groups()
    registered_tests = {test for group in groups for test in group.tests}
    registered_remote = {path for group in groups for path in (*group.paths, *group.consumers)
                         if path.startswith("src/ai_commerce/remote/")}
    registered_contracts = {path for group in groups for path in group.contracts
                            if path.startswith("contracts/")}
    # The MT-01 test module is a registered test-only change: a previously
    # passed unrelated PR never consumed its assertions. Require owner/test
    # disjointness below as for any other registered test. Actual selector,
    # oracle and registry *source* still fail closed.
    protected_tests = {
        "tests/test_mt01_v21.py", "tests/test_ef02_mt01_registry.py",
    }
    # An already-protected-main upgrade of this very gate and its own
    # regression tests is verified by the currently executing trusted script.
    # It does not change the PR source nor its recorded Windows test bytes.
    # Keep CI workflows, registry/proof oracle and other controls forbidden.
    trusted_gate_upgrade = {
        ".github/scripts/pr-merge-gate.py", "tests/test_pr_merge_gate.py",
        ".github/workflows/brain-pass-auto-merge.yml",
    }
    for item in drift_files:
        if not isinstance(item, dict) or item.get("status") not in ("added", "modified", "removed"):
            return False
        path = item.get("filename")
        if not isinstance(path, str):
            return False
        if path in trusted_gate_upgrade and item["status"] == "modified":
            if legacy and path == ".github/workflows/brain-pass-auto-merge.yml":
                return False
            continue
        # New, deleted and unowned tests cannot inherit old evidence. Existing
        # registered component tests are allowed only if the independent
        # owner+consumer closure below is disjoint from the reviewed PR.
        if (path.startswith("tests/") and
                (item["status"] != "modified" or path not in registered_tests
                 or path in protected_tests)):
            return False
        if (path.startswith("src/ai_commerce/remote/") and
                (item["status"] != "modified" or path not in registered_remote)):
            return False
        # A contract belonging to an independently registered owner need not
        # invalidate another owner's proof. Never infer ownership from its
        # filename: only an existing modified contract and the closure check
        # below are eligible. Proof/selector controls remain fail-closed.
        if path.startswith("contracts/"):
            if legacy or item["status"] != "modified" or path not in registered_contracts:
                return False
            continue
        if (path.startswith((".github/", "config/", "scripts/"))
                or "/tests/" in path or
                path.endswith((".test.cjs", ".spec.ts", ".spec.js")) or path in
                ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg",
                 "tox.ini", "pytest.ini") or
                path.startswith("src/ai_commerce/engineering/")):
            return False
    advanced = reviewed_coverage_for_changed_files(drift_files)
    if advanced is None:
        return False
    old_paths, old_tests = map(set, original)
    other_paths, other_tests = map(set, advanced)
    return not (old_paths & other_paths or old_tests & other_tests)


EF02_PROOF_CONTROL_DRIFT = frozenset({
    ".github/scripts/pr-merge-gate.py",
    ".github/workflows/brain-pass-auto-merge.yml",
    ".github/workflows/ef02-tests.yml",
    "tests/test_pr_merge_gate.py",
})


def noninterfering_ef02_proof_control_advance(api: Callable[[str], Any], base: str,
                                               pinned_base: str, current_main: str,
                                               pr_files: object) -> bool:
    """Allow an original EF02 proof across *only* trusted proof-control edits.

    Normal exact-tree CI reuse still rejects all test and control changes.
    An unchanged EF02 candidate is different: its original Windows execution
    and candidate bytes are verified independently by the current main oracle.
    Never accept a source, owner/consumer test, dependency or unknown workflow
    drift, missing compare evidence, or a divergent main history here.
    """
    if (not SHA.fullmatch(pinned_base) or not SHA.fullmatch(current_main)
            or pinned_base == current_main):
        return False
    coverage = reviewed_coverage_for_changed_files(pr_files)
    if coverage is None:
        return False
    changed_paths, required_tests = map(set, coverage)
    compare = api(f"{base}/compare/{pinned_base}...{current_main}")
    if not isinstance(compare, dict):
        return False
    merge_base = compare.get("merge_base_commit")
    if (compare.get("status") != "ahead" or
            not isinstance(merge_base, dict) or
            merge_base.get("sha") != pinned_base or
            type(compare.get("ahead_by")) is not int or
            compare["ahead_by"] < 1 or
            compare.get("behind_by") != 0 or
            type(compare.get("total_commits")) is not int or
            compare["total_commits"] != compare["ahead_by"]):
        return False
    files = compare.get("files")
    if not isinstance(files, list) or not 1 <= len(files) < 100:
        return False
    paths = [item.get("filename") for item in files if isinstance(item, dict)]
    return (len(paths) == len(files) == len(set(paths)) and
            all(item.get("status") == "modified" for item in files) and
            set(paths) <= EF02_PROOF_CONTROL_DRIFT and
            not (set(paths) & (changed_paths | required_tests)))


def _integrated_tree_files(api: Callable, repo_path: str, source: str,
                           parents: tuple[str, str]):
    """Read exact integrated commit/tree identities; reject incomplete trees."""
    if (type(source) is not str or not SHA.fullmatch(source) or
            type(parents) is not tuple or len(parents) != 2 or
            any(type(x) is not str or not SHA.fullmatch(x) for x in parents) or
            len(set(parents)) != 2):
        return None
    commit = api(f"{repo_path}/git/commits/{source}")
    if not isinstance(commit, dict) or commit.get("sha") != source:
        return None
    actual = commit.get("parents")
    tree = commit.get("tree")
    if (not isinstance(actual, list) or
            any(not isinstance(p, dict) for p in actual) or
            tuple(p.get("sha") for p in actual) != parents or
            not isinstance(tree, dict) or type(tree.get("sha")) is not str or
            not SHA.fullmatch(tree["sha"])):
        return None
    tree_sha = tree["sha"]
    result = api(f"{repo_path}/git/trees/{tree_sha}?recursive=1")
    if (not isinstance(result, dict) or result.get("sha") != tree_sha or
            result.get("truncated") is not False or
            not isinstance(result.get("tree"), list)):
        return None
    files, seen = {}, set()
    for item in result["tree"]:
        if not isinstance(item, dict):
            return None
        path, mode, kind, sha = (item.get(k) for k in ("path", "mode", "type", "sha"))
        if (type(path) is not str or not path or "\\" in path or
                any(not part or part in (".", "..") for part in path.split("/")) or
                path.casefold() in seen or type(sha) is not str or not SHA.fullmatch(sha)):
            return None
        seen.add(path.casefold())
        if kind == "tree" and mode == "040000":
            continue
        if kind != "blob" or mode not in ("100644", "100755"):
            return None
        files[path] = (mode, sha)
    return files or None


def reusable_modules_across_integrated_trees(
        api: Callable, repo_path: str, *, old_source: str,
        old_parents: tuple[str, str], new_source: str,
        new_parents: tuple[str, str], executed_modules: frozenset[str],
        required_modules: tuple[str, ...], _verified_trees=None) -> frozenset[str]:
    """Conservative owner-closure component of BAO-R06 DELTA proof.

    Caller must separately authenticate historical run/attempt/artifact,
    actual tested source, toolchain policy and current required test plan.
    This helper does not authorize CI skipping or merge by itself.
    Unknown/shared/global input drift invalidates reuse, never the fresh plan.
    """
    try:
        if _verified_trees is None:
            old = _integrated_tree_files(api, repo_path, old_source, old_parents)
            new = _integrated_tree_files(api, repo_path, new_source, new_parents)
        else:
            old, new = _verified_trees
        if old is None or new is None or old.keys() != new.keys():
            return frozenset()
        groups = protected_owner_groups()
        scopes = [(set(g.paths) | set(g.consumers) | set(g.contracts) | set(g.tests),
                   set(g.tests)) for g in groups]
        registered_tests = set().union(*(tests for _, tests in scopes))
        eligible = set(executed_modules) & set(required_modules) & registered_tests
        eligible = {p for p in eligible if p in old and p in new}
        changed = {path for path in old if old[path] != new[path]}
        registered_inputs = set().union(*(paths for paths, _ in scopes))
        for path in changed:
            # Only known existing owner code, tests and contracts. No implicit
            # package initializer, fixture, global config or control change.
            if (path not in registered_inputs or old[path][0] != new[path][0] or
                    path.startswith((".github/", "config/", "scripts/",
                                     "src/ai_commerce/engineering/")) or
                    path.endswith(("/__init__.py", "/conftest.py")) or
                    not (path in registered_tests or path.startswith(
                        ("src/ai_commerce/", "contracts/")))):
                return frozenset()
        # Compute the fixed point of the protected owner/consumer graph,
        # not impact_v21's bounded selection or a filename-only comparison.
        affected = set(changed)
        pending = list(scopes)
        while pending:
            remaining = []
            grew = False
            for paths, tests in pending:
                if paths & affected:
                    affected.update(paths)
                    eligible.difference_update(tests)
                    grew = True
                else:
                    remaining.append((paths, tests))
            if not grew:
                break
            pending = remaining
        return frozenset(eligible)
    except (ValueError, TypeError, KeyError, AttributeError, OSError,
            urllib.error.URLError):
        return frozenset()


def unchanged_reviewed_delta(api: Callable[[str], Any], base: str,
                             reviewed_base: str, head: str, pr_files: object) -> bool:
    """Prove that a refreshed PR base has not changed the reviewed candidate delta.

    Immutable HEAD plus an exact forward comparison from the reviewed base,
    and the separate noninterference proof to live main, preserve both the
    candidate bytes and the owner/consumer test obligation. No receipt is
    rewritten, and a changed HEAD cannot use this route.
    """
    if not isinstance(pr_files, list):
        return False
    compare = api(f"{base}/compare/{reviewed_base}...{head}")
    if not isinstance(compare, dict):
        return False
    merge_base = compare.get("merge_base_commit")
    if (compare.get("status") != "ahead" or
            not isinstance(merge_base, dict) or
            merge_base.get("sha") != reviewed_base or
            type(compare.get("ahead_by")) is not int or
            compare["ahead_by"] < 1 or
            compare.get("behind_by") != 0 or
            type(compare.get("total_commits")) is not int or
            compare["total_commits"] != compare["ahead_by"]):
        return False
    historical = compare.get("files")
    if (reviewed_coverage_for_changed_files(historical) is None or
            reviewed_coverage_for_changed_files(pr_files) is None):
        return False
    # Coverage validates canonical paths/status and uniqueness. A rename,
    # added/deleted path or changed delta cannot silently inherit acceptance.
    def signature(files):
        return sorted((item["filename"], item["status"]) for item in files)
    return signature(historical) == signature(pr_files)



# BAO-R06: reuse one independently authenticated, ordinary complete predecessor.
# No recursive receipt chains, candidate-generated dependency claims or cache.
DELTA_STEP = "MT-01 trusted DELTA evidence preflight"
DELTA_CONTROLS = frozenset({
    CI_WORKFLOW, ".github/scripts/pr-merge-gate.py",
    ".github/scripts/mt01_v21_proof.py", ".github/scripts/mt01_v21_oracle.py",
    ".github/scripts/ef02-pr-ci-tests.py", ".github/ef02/verify-profiles.json",
    "src/ai_commerce/engineering/minimum_test.py",
    "src/ai_commerce/engineering/impact_v21.py", "pyproject.toml",
})


def _delta_plan_digest(plan: dict) -> str:
    return hashlib.sha256(json.dumps(
        plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _delta_run_identity(run: dict, repository: str, number: int):
    """Return (head, base, branch) only for the exact same-repository PR."""
    try:
        links = run["pull_requests"]
        link = links[0]
        head, base = link["head"]["sha"], link["base"]["sha"]
        repo_id = run["repository"]["id"]
        branch = link["head"]["ref"]
        if (type(run["id"]) is not int or run["id"] <= 0 or
                type(run["run_attempt"]) is not int or run["run_attempt"] < 1 or
                run["event"] != "pull_request" or
                str(run["path"]).split("@")[0] != CI_WORKFLOW or
                len(links) != 1 or link["number"] != number or
                run["repository"]["full_name"] != repository or
                run["head_repository"]["id"] != repo_id or
                link["head"]["repo"]["id"] != repo_id or
                link["base"]["repo"]["id"] != repo_id or
                link["base"]["ref"] != "main" or
                run["head_sha"] != head or run["head_branch"] != branch or
                not isinstance(branch, str) or not branch or
                not SHA.fullmatch(head) or not SHA.fullmatch(base) or
                _github_utc_epoch(run["created_at"]) is None):
            return None
        return head, base, branch
    except (KeyError, TypeError, IndexError, AttributeError):
        return None


def _delta_previous_run(api, repository, number, current):
    identity = _delta_run_identity(current, repository, number)
    if identity is None:
        return None
    query = urllib.parse.urlencode(
        {"event": "pull_request", "branch": identity[2], "per_page": 100})
    history = api(f"/repos/{repository}/actions/workflows/ef02-tests.yml/runs?{query}")
    runs = history.get("workflow_runs")
    if (not isinstance(runs, list) or len(runs) >= 100 or
            type(history.get("total_count")) is not int or history["total_count"] != len(runs) or
            any(type(r) is not dict for r in runs)):
        return None
    current_order = (_github_utc_epoch(current["created_at"]), current["id"])
    older = []
    current_seen = False
    for run in runs:
        created = _github_utc_epoch(run.get("created_at"))
        if created is None or type(run.get("id")) is not int:
            return None
        if run["id"] == current["id"]:
            current_seen = (_delta_run_identity(run, repository, number) == identity and
                            run.get("run_attempt") == current["run_attempt"])
            continue
        if (created, run["id"]) > current_order:
            # A later revision/attempt is not evidence for this frozen predecessor.
            return None
        if (created, run["id"]) < current_order:
            older.append((created, run["id"], run))
    if not current_seen or not older:
        return None
    prior = max(older, key=lambda entry: entry[:2])[2]
    # Do not jump across an unresolved or failed previous attempt to an older green one.
    ended = _github_utc_epoch(prior.get("updated_at"))
    if (_delta_run_identity(prior, repository, number) is None or
            prior.get("status") != "completed" or prior.get("conclusion") != "success" or
            ended is None or ended > current_order[0]):
        return None
    return prior


def _delta_step_verified(jobs: list) -> bool:
    matches = [job for job in jobs if isinstance(job, dict) and
               job.get("name") == "tests (windows-latest)"]
    return (len(matches) == 1 and
            sum(isinstance(step, dict) and step.get("name") == DELTA_STEP and
                step.get("conclusion") == "success"
                for step in matches[0].get("steps", [])) == 1)


def _delta_checkout_sha(log: str, number: int) -> str | None:
    """Read only the initial checkout step, before candidate commands run."""
    if not isinstance(log, str):
        return None
    lines = [re.sub(r"^\d{4}-\d\d-\d\dT\S+Z ", "", line)
             for line in log.splitlines()]
    start = "##[group]Run actions/checkout@v4"
    end = "##[group]Run actions/setup-python@v5"
    try:
        i = lines.index(start)
        j = lines.index(end, i + 1)
    except ValueError:
        return None
    block = lines[i:j]
    if block.count(start) != 1:
        return None
    commits = []
    fetched = []
    for k, line in enumerate(block):
        if line.startswith("[command]") and re.search(r'\bgit(?:\.exe)?"? log -1 --format=%H$', line):
            if k + 1 >= len(block) or not SHA.fullmatch(block[k + 1]):
                return None
            commits.append(block[k + 1])
        if line.startswith("[command]") and " fetch " in line:
            fetched.extend(re.findall(r"\+([0-9a-f]{40}):refs/remotes/pull/" +
                                      str(number) + r"/merge(?:\s|$)", line))
    return commits[0] if len(commits) == 1 and fetched == commits else None


def _delta_observation_digest(repository, number, context):
    # The protected preflight only emits this after observing the actual
    # integrated HEAD, trusted base checkout, plan and environment locally.
    return _delta_plan_digest({"repository": repository, "pr": number,
                               "protected_sha": context["base_sha"],
                               "context": context})


def _delta_observation_matches(log, steps, repository, number, context):
    matching = [s for s in steps if type(s) is dict and s.get("name") == DELTA_STEP]
    if len(matching) != 1 or matching[0].get("conclusion") != "success":
        return False
    start = _github_utc_epoch(matching[0].get("started_at"))
    end = _github_utc_epoch(matching[0].get("completed_at"))
    if start is None or end is None or start > end:
        return False
    marker = "MT01_DELTA_OBSERVED_SHA256="
    lines = [line for line in log.splitlines() if marker in line]
    if len(lines) != 1:
        return False
    match = re.fullmatch(r"(\S+Z) " + marker + r"([0-9a-f]{64})", lines[0])
    if match is None:
        return False
    stamp = _github_utc_epoch(match.group(1))
    return (stamp is not None and start <= stamp < end + 1 and
            match.group(2) == _delta_observation_digest(repository, number, context))


def _delta_checkout_source(api, jobs, run, number, *, repository=None, context=None):
    """Bind the terminal GitHub job ID to its checkout log, not the receipt."""
    matches = [j for j in jobs if isinstance(j, dict) and
               j.get("name") == "tests (windows-latest)"]
    if len(matches) != 1:
        return None
    job = matches[0]
    steps = job.get("steps", [])
    if (type(job.get("id")) is not int or job["id"] < 1 or
            job.get("run_id") != run["id"] or
            job.get("run_attempt") != run["run_attempt"] or
            job.get("head_sha") != run["head_sha"] or
            job.get("status") != "completed" or job.get("conclusion") != "success" or
            not isinstance(steps, list) or
            not any(x.get("name") == "Run actions/checkout@v4" and
                    x.get("number") == 2 and x.get("conclusion") == "success"
                    for x in steps if isinstance(x, dict)) or
            not callable(getattr(api, "read_job_logs", None))):
        return None
    try:
        log = api.read_job_logs(job["id"])
        if context is not None and not _delta_observation_matches(
                log, steps, repository, number, context):
            return None
        return _delta_checkout_sha(log, number)
    except (ValueError, TypeError, OSError, UnicodeError, urllib.error.URLError):
        return None


def _delta_complete_listing(value, key):
    return (isinstance(value, dict) and isinstance(value.get(key), list) and
            type(value.get("total_count")) is int and
            value["total_count"] == len(value[key]) < 100)


def _delta_artifact(api, repository, number, run, *, before):
    identity = _delta_run_identity(run, repository, number)
    if identity is None:
        return None
    path = f"/repos/{repository}/actions/runs/{run['id']}"
    attempt = api(f"{path}/attempts/{run['run_attempt']}")
    if (attempt.get("id") != run["id"] or
            attempt.get("run_attempt") != run["run_attempt"] or
            _delta_run_identity(attempt, repository, number) != identity or
            attempt.get("status") != "completed" or attempt.get("conclusion") != "success"):
        return None
    # The exact attempt, not the mutable run summary, must have finished
    # before the current run was created.
    started = _github_utc_epoch(attempt.get("run_started_at"))
    finished = _github_utc_epoch(attempt.get("updated_at"))
    if (started is None or finished is None or before is None or
            not started <= finished <= before):
        return None
    job_listing = api(f"{path}/attempts/{run['run_attempt']}/jobs?per_page=100")
    if not _delta_complete_listing(job_listing, "jobs"):
        return None
    jobs = job_listing["jobs"]
    if not verified_jobs(jobs) or not _delta_step_verified(jobs):
        return None
    for job in jobs:
        job_start = _github_utc_epoch(job.get("started_at"))
        job_end = _github_utc_epoch(job.get("completed_at"))
        if (job_start is None or job_end is None or
                not started <= job_start <= job_end <= finished):
            return None
    listing = api(f"{path}/artifacts?per_page=100")
    if not _delta_complete_listing(listing, "artifacts"):
        return None
    artifacts = _artifacts_in_attempt(
        listing,
        started=attempt.get("run_started_at"), finished=attempt.get("updated_at"))
    if not verified_v21_artifacts(artifacts, run["id"], identity[0]):
        return None
    record = next(a for a in artifacts["artifacts"]
                  if a["name"] == f"mt01-v21-windows-latest-{run['id']}")
    data = api.read_artifact(record["id"])
    if record.get("digest") != "sha256:" + hashlib.sha256(data).hexdigest():
        return None
    metadata = receipt_metadata(data)
    if metadata is None or not isinstance(metadata[2], dict):
        return None
    source = _delta_checkout_source(api, jobs, attempt, number,
                                    repository=repository, context=metadata[2])
    if source is None or metadata[2].get("source_sha") != source:
        return None
    return record["id"], data


def _delta_context_valid(context, run, identity, plan):
    if type(context) is not dict or identity is None:
        return False
    required = {"version", "run_id", "run_attempt", "head_sha", "base_sha",
                "source_sha", "plan_sha256", "environment_sha256",
                "inherited_test_files", "previous"}
    selected = plan.get("selected_tests")
    inherited = context.get("inherited_test_files")
    return (set(context) == required and context["version"] == 1 and
            context["run_id"] == run["id"] and
            context["run_attempt"] == run["run_attempt"] and
            context["head_sha"] == identity[0] and context["base_sha"] == identity[1] and
            plan.get("base_sha") == identity[1] and
            isinstance(context["source_sha"], str) and SHA.fullmatch(context["source_sha"]) and
            context["source_sha"] == plan.get("candidate_sha") and
            context["plan_sha256"] == _delta_plan_digest(plan) and
            isinstance(context["environment_sha256"], str) and
            re.fullmatch(r"[0-9a-f]{64}", context["environment_sha256"]) and
            type(selected) is list and all(isinstance(t, str) for t in selected) and
            type(inherited) is list and all(isinstance(t, str) for t in inherited) and
            len(set(inherited)) == len(inherited) and
            inherited == [t for t in selected if t in set(inherited)] and
            inherited_whole_chunks(selected, inherited) and
            ((type(context["previous"]) is dict) if inherited else context["previous"] is None))


def _delta_protected_tree():
    root = Path(__file__).resolve().parents[2]
    raw = subprocess.check_output(
        ["git", "-C", str(root), "ls-tree", "-r", "-z", "HEAD"], timeout=30)
    result = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, name = record.split(b"\t", 1)
        mode, kind, sha = meta.decode("ascii").split()
        path = name.decode("utf-8")
        if kind == "blob" and mode in ("100644", "100755"):
            result[path] = (mode, sha)
    return result


def _delta_controls_match(protected, old, new):
    keys = set(DELTA_CONTROLS)
    keys.update(p for tree in (protected, old, new) for p in tree
                if p.startswith("work_items/mt01-components/"))
    return all(p in protected and old.get(p) == protected[p] == new.get(p) for p in keys)


def _delta_compare_coverage(api, repository, source, base):
    compare = api(f"/repos/{repository}/compare/{base}...{source}")
    if (compare.get("status") != "ahead" or compare.get("behind_by") != 0 or
            type(compare.get("ahead_by")) is not int or compare["ahead_by"] < 1 or
            compare.get("total_commits") != compare["ahead_by"] or
            compare.get("merge_base_commit", {}).get("sha") != base):
        return None
    return reviewed_coverage_for_changed_files(compare.get("files"))


def _delta_reviewed_chunks(receipt, old_plan, plan, old, new, eligible):
    # The old receipt must describe actual complete execution units, not just
    # a flattened set of modules. A proper subset of a co-collected chunk
    # can never become an independently executed historical proof.
    old_chunks = execution_chunks(old_plan["selected_tests"])
    if [c.get("test_files") for c in receipt["chunks"]] != [list(c) for c in old_chunks]:
        return frozenset()
    changed = {p for p in old if old[p] != new[p]}
    return frozenset(t for chunk in execution_chunks(plan["selected_tests"])
                     if chunk in old_chunks and set(chunk) <= eligible and
                     reviewed_chunk_unchanged(chunk, old, changed)
                     for t in chunk)


def _delta_compute(api, repository, number, current, plan, environment_sha256):
    """One-hop computation shared by trusted CI preflight and final gate."""
    identity = _delta_run_identity(current, repository, number)
    if identity is None:
        return None
    context = {
        "version": 1, "run_id": current["id"], "run_attempt": current["run_attempt"],
        "head_sha": identity[0], "base_sha": identity[1],
        "source_sha": plan.get("candidate_sha"), "plan_sha256": _delta_plan_digest(plan),
        "environment_sha256": environment_sha256,
        "inherited_test_files": [], "previous": None,
    }
    if not _delta_context_valid(context, current, identity, plan):
        return None
    if not plan["selected_tests"]:
        return context
    try:
        prior = _delta_previous_run(api, repository, number, current)
        if prior is None:
            return context
        previous_identity = _delta_run_identity(prior, repository, number)
        artifact = _delta_artifact(
            api, repository, number, prior,
            before=_github_utc_epoch(current.get("created_at")))
        if artifact is None:
            return context
        artifact_id, data = artifact
        metadata = receipt_metadata(data)
        if metadata is None:
            return context
        receipt, old_plan, old_context = metadata
        if (not _delta_context_valid(old_context, prior, previous_identity, old_plan) or
                old_context["previous"] is not None or old_context["inherited_test_files"] or
                old_context["environment_sha256"] != environment_sha256):
            return context
        repo_path = f"/repos/{repository}"
        old_source, new_source = old_context["source_sha"], context["source_sha"]
        old_parents = (previous_identity[1], previous_identity[0])
        new_parents = (identity[1], identity[0])
        old = _integrated_tree_files(api, repo_path, old_source, old_parents)
        new = _integrated_tree_files(api, repo_path, new_source, new_parents)
        if old is None or new is None:
            return context
        protected = _delta_protected_tree()
        if not _delta_controls_match(protected, old, new):
            return context
        old_coverage = _delta_compare_coverage(api, repository, old_source, old_parents[0])
        new_coverage = _delta_compare_coverage(api, repository, new_source, new_parents[0])
        if (old_coverage is None or new_coverage is None or
                set(new_coverage[0]) != set(plan.get("changed_paths", ())) or
                not set(new_coverage[1]) <= set(plan["selected_tests"])):
            return context
        executed = verified_reusable_test_files(
            data, expected_head=previous_identity[0], expected_base=previous_identity[1],
            expected_source=old_source, os_name="windows-latest",
            expected_changed_paths=old_coverage[0], required_test_files=old_coverage[1])
        if not executed:
            return context
        eligible = reusable_modules_across_integrated_trees(
            api, repo_path, old_source=old_source, old_parents=old_parents,
            new_source=new_source, new_parents=new_parents,
            executed_modules=executed, required_modules=tuple(plan["selected_tests"]),
            _verified_trees=(old, new))
        eligible = _delta_reviewed_chunks(receipt, old_plan, plan, old, new, eligible)
        if eligible:
            context["inherited_test_files"] = [t for t in plan["selected_tests"] if t in eligible]
            context["previous"] = {
                "run_id": prior["id"], "run_attempt": prior["run_attempt"],
                "artifact_id": artifact_id, "source_sha": old_source,
                "head_sha": previous_identity[0], "base_sha": previous_identity[1],
            }
        return context
    except (ValueError, TypeError, KeyError, AttributeError, OSError, RuntimeError,
            subprocess.SubprocessError, urllib.error.URLError):
        return context


def _delta_distribution_fingerprint(dist):
    """Bind actual installed bytes, not just the package's claimed RECORD."""
    name, record, files = dist.metadata.get("Name"), dist.read_text("RECORD"), dist.files
    if not name or record is None or not files:
        return None
    entries = {}
    for entry in files:
        key = str(entry)
        if key in entries:
            return None
        path = Path(dist.locate_file(entry))
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            entries[key] = hashlib.file_digest(stream, "sha256").hexdigest()
    return (name.lower(), dist.version, hashlib.sha256(record.encode()).hexdigest(),
            sorted(entries.items()))


def _delta_environment_sha256():
    """Stable observed toolchain inputs, no secrets or run-specific environment."""
    import importlib.metadata
    import platform
    import shutil
    if (os.environ.get("RUNNER_OS") != "Windows" or
            not os.environ.get("ImageOS") or not os.environ.get("ImageVersion") or
            not os.environ.get("RUNNER_ARCH") or
            os.environ.get("MT01_CI_XDIST_WORKERS") != "4" or
            any(os.environ.get(k) for k in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS",
                                            "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "PYTHONPATH"))):
        return None
    plugins = {p.value for p in importlib.metadata.entry_points(group="pytest11")}
    if "xdist.plugin" not in plugins or not plugins <= {"xdist.plugin", "xdist.looponfail"}:
        return None
    distributions = []
    for dist in importlib.metadata.distributions():
        fingerprint = _delta_distribution_fingerprint(dist)
        if fingerprint is None:
            return None
        distributions.append(fingerprint)
    if len({d[0] for d in distributions}) != len(distributions):
        return None
    tools = {}
    for name in ("ffmpeg", "ffprobe"):
        path = shutil.which(name)
        tools[name] = hashlib.sha256(Path(path).read_bytes()).hexdigest() if path else None
    data = {
        "python": sys.version, "executable": hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
        "fingerprint_version": 2,
        "platform": platform.platform(), "flags": repr(sys.flags),
        "image_os": os.environ["ImageOS"], "image_version": os.environ["ImageVersion"],
        "arch": os.environ["RUNNER_ARCH"], "dependencies": sorted(distributions),
        "pytest_entrypoints": sorted(plugins),
        "tools": tools, "pytest_addopts": os.environ.get("PYTEST_ADDOPTS", ""),
        "pytest_plugins": os.environ.get("PYTEST_PLUGINS", ""),
        "pytest_disable_plugin_autoload": os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD", ""),
        "python_no_user_site": os.environ.get("PYTHONNOUSERSITE", ""),
        "pythonpath": os.environ.get("PYTHONPATH", ""),
        "workers": os.environ.get("MT01_CI_XDIST_WORKERS", ""),
    }
    return _delta_plan_digest(data)


def delta_preflight():
    """Existing Windows CI, before pytest. Missing proof always executes full plan."""
    target = Path.cwd() / ".local" / "mt01-v21" / "delta-context.json"
    target.unlink(missing_ok=True)
    try:
        repository = os.environ["GITHUB_REPOSITORY"]
        number = int(os.environ["DELTA_PR_NUMBER"])
        api = GitHubAPI(repository, os.environ["GH_TOKEN"])
        run_id = int(os.environ["GITHUB_RUN_ID"])
        current = api(f"/repos/{repository}/actions/runs/{run_id}")
        if (current.get("id") != run_id or
                current.get("run_attempt") != int(os.environ["GITHUB_RUN_ATTEMPT"])):
            return 0
        plan = json.loads(target.with_name("plan.json").read_text(encoding="utf-8"))
        source = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], timeout=20).decode().strip()
        if source != plan.get("candidate_sha"):
            return 0
        identity = _delta_run_identity(current, repository, number)
        live = api(f"/repos/{repository}/branches/main").get("commit", {}).get("sha")
        if identity is None or identity[1] != live:
            return 0
        trusted = Path(__file__).resolve().parents[2]
        trusted_head = subprocess.check_output(
            ["git", "-C", str(trusted), "rev-parse", "HEAD"], timeout=20).decode().strip()
        if trusted_head != live or any(subprocess.run(
                ["git", "-C", str(root), "diff", "--quiet", "HEAD", "--"], timeout=20,
                check=False).returncode for root in (trusted, Path.cwd())):
            return 0
        # No reviewed execution scope -> no expensive fingerprint work.
        if not any(len(c) == 1 and c[0] in REVIEWED_REUSE_INPUTS
                   for c in execution_chunks(plan["selected_tests"])):
            return 0
        environment = _delta_environment_sha256()
        if environment is None:
            return 0
        context = _delta_compute(api, repository, number, current, plan, environment)
        if context is not None:
            target.write_text(json.dumps(context, sort_keys=True, separators=(",", ":")),
                              encoding="utf-8")
            print("MT01_DELTA_OBSERVED_SHA256=" +
                  _delta_observation_digest(repository, number, context), flush=True)
            print("MT01_DELTA_INHERITED=" + json.dumps(context["inherited_test_files"]), flush=True)
    except (KeyError, ValueError, TypeError, AttributeError, OSError, RuntimeError,
            subprocess.SubprocessError, urllib.error.URLError):
        target.unlink(missing_ok=True)
    return 0


def _delta_verify_current(api, repository, number, latest, jobs, record, data,
                          actual_changed, required_tests, live_sha):
    """Independently reconstruct union; a partial receipt alone never passes."""
    try:
        if not _delta_step_verified(jobs):
            return False
        if record.get("digest") != "sha256:" + hashlib.sha256(data).hexdigest():
            return False
        metadata = receipt_metadata(data)
        if metadata is None:
            return False
        receipt, plan, context = metadata
        identity = _delta_run_identity(latest, repository, number)
        if (not _delta_context_valid(context, latest, identity, plan) or
                identity[1] != live_sha or not context["inherited_test_files"]):
            return False
        if _delta_checkout_source(api, jobs, latest, number,
                                  repository=repository, context=context) != context["source_sha"]:
            return False
        expected = _delta_compute(api, repository, number, latest, plan,
                                  context["environment_sha256"])
        if expected != context:
            return False
        return validate_receipt_zip(
            data, expected_head=identity[0], expected_base=identity[1],
            expected_source=context["source_sha"], os_name="windows-latest",
            expected_changed_paths=actual_changed, required_test_files=required_tests,
            inherited_test_files=tuple(context["inherited_test_files"]))
    except (ValueError, TypeError, KeyError, AttributeError, OSError, RuntimeError,
            subprocess.SubprocessError, urllib.error.URLError):
        return False


def _reviewed_main_advance(api, repository, number, latest, jobs, record, data,
                           actual_changed, required_tests, live_sha, proof_complete):
    """REUSE across a changed base needs the same reviewed scope as DELTA."""
    if not proof_complete:
        return False
    try:
        metadata = receipt_metadata(data)
        if metadata is None:
            return False
        receipt, plan, context = metadata
        identity = _delta_run_identity(latest, repository, number)
        if (not _delta_context_valid(context, latest, identity, plan) or
                context["inherited_test_files"] or context["previous"] is not None or
                record.get("digest") != "sha256:" + hashlib.sha256(data).hexdigest() or
                _delta_checkout_source(api, jobs, latest, number,
                                       repository=repository, context=context) != context["source_sha"]):
            return False
        executed = verified_reusable_test_files(
            data, expected_head=identity[0], expected_base=identity[1],
            expected_source=context["source_sha"], os_name="windows-latest",
            expected_changed_paths=actual_changed, required_test_files=required_tests)
        chunks = execution_chunks(plan["selected_tests"])
        if (not chunks or executed != frozenset(plan["selected_tests"]) or
                [c.get("test_files") for c in receipt["chunks"]] != [list(c) for c in chunks]):
            return False
        repo_path = f"/repos/{repository}"
        old = _integrated_tree_files(api, repo_path, context["source_sha"],
                                     (identity[1], identity[0]))
        if old is None:
            return False
        protected = _delta_protected_tree()
        if not _delta_controls_match(protected, old, old):
            return False
        compare = api(f"{repo_path}/compare/{identity[1]}...{live_sha}")
        drift = compare.get("files")
        if (compare.get("status") != "ahead" or compare.get("behind_by") != 0 or
                compare.get("merge_base_commit", {}).get("sha") != identity[1] or
                type(compare.get("ahead_by")) is not int or
                compare["ahead_by"] < 1 or compare.get("total_commits") != compare["ahead_by"] or
                not isinstance(drift, list) or not 0 < len(drift) < 100 or
                any(type(item) is not dict or item.get("status") != "modified" or
                    item.get("filename") not in old for item in drift)):
            return False
        changed = {item["filename"] for item in drift}
        # Node reconciliation is a separate fresh/legacy witness; its actual
        # two source files and the verified workflow cannot drift for REUSE.
        if (len(changed) != len(drift) or changed.intersection(DELTA_CONTROLS) or
                changed.intersection((".github/scripts/ef02-reconcile.cjs",
                                      "tests/ef02-reconcile.test.cjs"))):
            return False
        return all(reviewed_chunk_unchanged(c, old, changed) for c in chunks)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, RuntimeError,
            subprocess.SubprocessError, urllib.error.URLError):
        return False


def verify_one(api: Callable[[str], Any], repository: str, number: int,
               *, event_head: str | None = None) -> Verdict:
    """Read-only preflight. All missing or stale evidence holds the merge."""
    owner = repository.partition("/")[0]
    base = f"/repos/{repository}"
    pr = api(f"{base}/pulls/{number}")
    if not isinstance(pr, dict) or pr.get("state") != "open" or pr.get("merged") or pr.get("draft"):
        return Verdict("WAIT_REVIEW", "PR_NOT_OPEN_AND_READY", number)
    if not isinstance(pr.get("number"), int) or pr["number"] != number:
        return Verdict("HOLD", "PR_ID_MISMATCH", number)
    head = pr.get("head", {}).get("sha")
    base_sha = pr.get("base", {}).get("sha")
    if (not isinstance(head, str) or not SHA.fullmatch(head) or
            not isinstance(base_sha, str) or not SHA.fullmatch(base_sha) or
            pr.get("base", {}).get("ref") != "main"):
        return Verdict("HOLD", "PR_HEAD_OR_BASE_INVALID", number)
    if event_head and event_head != head:
        return Verdict("HOLD", "EVENT_HEAD_MISMATCH", number, head)

    # Only a canonical Brain PASS issued by authenticated owner GitHub access
    # binds this exact PR, HEAD and reviewed base; prose/CI alone never passes.
    # A refreshed live base requires independent noninterference proof.
    comments = api(f"{base}/issues/{number}/comments?per_page=100")
    if not isinstance(comments, list) or len(comments) == 100:
        return Verdict("HOLD", "BRAIN_DECISION_COMMENTS_UNPROVEN", number, head)
    approval = owner_directive(comments, owner)
    if not approval or approval["revoke"]:
        return Verdict("HOLD", "NO_ACTIVE_BRAIN_PASS", number, head)
    if (approval["pr"], approval["head"]) != (number, head):
        return Verdict("HOLD", "BRAIN_PASS_BOUND_TO_DIFFERENT_REVISION", number, head)
    proof_base = approval["base"]

    original_candidate = str(pr.get("head", {}).get("ref", "")).startswith(
        "ef02/candidate/")
    candidate_files = None
    original_proof_after_control_advance = False
    live = api(f"{base}/branches/main")
    live_sha = live.get("commit", {}).get("sha")
    if proof_base != base_sha:
        # GitHub can refresh the base SHA while the PR HEAD stays immutable.
        # Retain the authenticated reviewed base and original receipt only
        # when the new base is the observed main and the exact historical
        # candidate delta and noninterference are independently established.
        if base_sha != live_sha:
            return Verdict("HOLD", "BRAIN_PASS_BOUND_TO_DIFFERENT_REVISION", number, head)
        candidate_files = api(f"{base}/pulls/{number}/files?per_page=100")
        if (not unchanged_reviewed_delta(api, base, proof_base, head, candidate_files)
                or not noninterfering_main_advance(
                    api, base, proof_base, live_sha, candidate_files, legacy=original_candidate)):
            return Verdict("WAIT_REBASE", "BASE_MAIN_CHANGED", number, head)
    if live_sha != base_sha:
        candidate_files = api(f"{base}/pulls/{number}/files?per_page=100")
        if not noninterfering_main_advance(api, base, proof_base, live_sha,
                                            candidate_files, legacy=original_candidate):
            if not original_candidate:
                return Verdict("WAIT_REBASE", "BASE_MAIN_CHANGED", number, head)
            if not noninterfering_ef02_proof_control_advance(
                    api, base, proof_base, live_sha, candidate_files):
                _ef02_proof_trace("MAIN_CONTROL_DRIFT_REJECTED")
                return Verdict("WAIT_REBASE", "BASE_MAIN_CHANGED", number, head)
            _ef02_proof_trace("MAIN_CONTROL_DRIFT_VERIFIED")
            if not verified_ef02_candidate(api, repository, head,
                                           candidate_files):
                _ef02_proof_trace("MAIN_CONTROL_ORIGINAL_PROOF_REJECTED")
                return Verdict("WAIT_REBASE", "BASE_MAIN_CHANGED", number, head)
            original_proof_after_control_advance = True
    if pr.get("mergeable") is not True:
        return Verdict("WAIT_MERGEABILITY", "PR_NOT_MERGEABLE", number, head)

    # An exact, already-verified EF02 Windows candidate needs independent
    # Brain review and this source/provenance oracle, NOT another pytest/Node
    # execution. A changed candidate or inadequate owner/consumer closure
    # simply falls through to ordinary PR CI.
    if original_candidate:
        if candidate_files is None:
            candidate_files = api(f"{base}/pulls/{number}/files?per_page=100")
        if (original_proof_after_control_advance or
                verified_ef02_candidate(api, repository, head, candidate_files)):
            return Verdict("READY_FOR_MERGE", "EF02_EXACT_SOURCE_PROOF_REUSED", number, head,
                           verified_main=live_sha, verified_base=base_sha)

    q = urllib.parse.urlencode({"event": "pull_request", "head_sha": head, "per_page": 100})
    obj = api(f"{base}/actions/runs?{q}")
    if not isinstance(obj, dict) or not isinstance(obj.get("workflow_runs"), list) or len(obj["workflow_runs"]) == 100:
        return Verdict("HOLD", "CI_RUN_LIST_UNPROVEN", number, head)
    latest = latest_exact_ci(obj["workflow_runs"], head)
    if latest is None:
        return Verdict("WAIT_CI", "NO_EXACT_HEAD_PR_CI", number, head)
    if latest.get("status") != "completed":
        return Verdict("WAIT_CI", "EXACT_HEAD_CI_STILL_RUNNING", number, head, latest["id"])
    if latest.get("conclusion") != "success":
        return Verdict("WAIT_FIX", "EXACT_HEAD_CI_NOT_SUCCESS", number, head, latest["id"])
    # GitHub's generic /runs/{id}/jobs can serve stale per-step snapshots even
    # AFTER a job is completed SUCCESS. The run-attempt-scoped jobs endpoint
    # provides the actual immutable steps for that specific execution.
    attempt = latest.get("run_attempt")
    jobs_path = f"{base}/actions/runs/{latest['id']}/jobs?per_page=100"
    attempt_bounds = None
    proof_run = latest
    if attempt is not None:
        if type(attempt) is not int or not 1 <= attempt <= 100:
            return Verdict("HOLD", "CI_RUN_ATTEMPT_INVALID", number, head, latest["id"])
        attempt_info = api(f"{base}/actions/runs/{latest['id']}/attempts/{attempt}")
        if (not isinstance(attempt_info, dict) or
                attempt_info.get("id") != latest["id"] or
                attempt_info.get("run_attempt") != attempt or
                attempt_info.get("head_sha") != head or
                attempt_info.get("status") != "completed" or
                attempt_info.get("conclusion") != "success"):
            return Verdict("WAIT_EVIDENCE", "CI_ATTEMPT_IDENTITY_UNPROVEN",
                           number, head, latest["id"])
        started, finished = (attempt_info.get("run_started_at"),
                             attempt_info.get("updated_at"))
        if (_github_utc_epoch(started) is None or
                _github_utc_epoch(finished) is None or
                _github_utc_epoch(started) > _github_utc_epoch(finished)):
            return Verdict("WAIT_EVIDENCE", "CI_ATTEMPT_TIME_UNPROVEN",
                           number, head, latest["id"])
        attempt_bounds = (started, finished)
        proof_run = attempt_info
        jobs_path = (f"{base}/actions/runs/{latest['id']}"
                     f"/attempts/{attempt}/jobs?per_page=100")
    jobs = api(jobs_path)
    if not isinstance(jobs, dict) or not isinstance(jobs.get("jobs"), list) or len(jobs["jobs"]) == 100:
        return Verdict("HOLD", "CI_JOBS_UNPROVEN", number, head, latest["id"])
    if not verified_jobs(jobs["jobs"]):
        return Verdict("WAIT_EVIDENCE", "WINDOWS_PYTEST_NODE_PROOF_MISSING", number, head, latest["id"])
    artifact_proof = api(f"{base}/actions/runs/{latest['id']}/artifacts?per_page=100")
    delta_listings_complete = (_delta_complete_listing(jobs, "jobs") and
                               _delta_complete_listing(artifact_proof, "artifacts"))
    proof_identity = _delta_run_identity(proof_run, repository, number)
    r06_proof_complete = (attempt_bounds is not None and delta_listings_complete and
                          proof_identity is not None and
                          proof_identity == _delta_run_identity(latest, repository, number))
    if attempt_bounds is not None:
        artifact_proof = _artifacts_in_attempt(
            artifact_proof, started=attempt_bounds[0], finished=attempt_bounds[1])
    if not verified_v21_artifacts(artifact_proof, latest["id"], head):
        return Verdict("WAIT_EVIDENCE", "V21_EXACT_RUN_WINDOWS_ARTIFACT_PROOF_MISSING", number, head, latest["id"])
    # The GitHub diff is an external, exact-PR source independent of the
    # candidate-created impact plan and its recorded changed_paths.
    changed_files = api(f"{base}/pulls/{number}/files?per_page=100")
    reviewed = reviewed_coverage_for_changed_files(changed_files)
    if isinstance(changed_files, list):
        # A changed manifest MUST be authenticated even if all changed paths
        # appear non-code or the old owner map would otherwise have returned a
        # non-None coverage witness. Never allow a new owner to self-approve.
        has_manifest = any(isinstance(item, dict) and
                           isinstance(item.get("filename"), str) and
                           item["filename"].startswith("work_items/mt01-components/")
                           for item in changed_files)
        if reviewed is None or has_manifest:
            try:
                onboarded = (reviewed_manifest_groups_for_pr(api, base, head, changed_files)
                             if has_manifest else
                             onboarded_groups_for_pr(api, base, head, changed_files))
                if onboarded:
                    reviewed = reviewed_coverage_for_changed_files(
                        changed_files, onboarded_groups=onboarded)
                elif has_manifest:
                    reviewed = None
            except (ValueError, SyntaxError, OSError, TypeError, KeyError,
                    UnicodeError, binascii.Error, urllib.error.URLError):
                reviewed = None
    if reviewed is None:
        return Verdict("WAIT_EVIDENCE", "V21_REVIEWED_CHANGED_PATH_ORACLE_MISSING", number, head, latest["id"])
    actual_changed, required_tests = reviewed
    if not callable(getattr(api, "read_artifact", None)):
        return Verdict("WAIT_EVIDENCE", "V21_ARTIFACT_CONTENT_READER_MISSING", number, head, latest["id"])
    for os_name in ("windows-latest",):
        record = next(a for a in artifact_proof["artifacts"]
                      if a["name"] == f"mt01-v21-{os_name}-{latest['id']}")
        try:
            data = api.read_artifact(record["id"])
        except urllib.error.HTTPError as exc:
            return Verdict("WAIT_EVIDENCE", f"V21_ARTIFACT_HTTP_{exc.code}", number, head, latest["id"])
        except (ValueError, TypeError, OSError, TimeoutError, urllib.error.URLError):
            return Verdict("WAIT_EVIDENCE", "V21_ARTIFACT_BYTES_UNAVAILABLE", number, head, latest["id"])
        # Bind to the original authenticated review/receipt base. If GitHub
        # refreshed the base and the latest run actually tested that new base,
        # it is also eligible after the independent delta/impact proof above.
        eligible_bases = tuple(dict.fromkeys((proof_base, base_sha)))
        complete_base = next((eligible_base for eligible_base in eligible_bases
                              if validate_receipt_zip(
                                  data, expected_head=head, expected_base=eligible_base,
                                  os_name=os_name, expected_changed_paths=actual_changed,
                                  required_test_files=required_tests)), None)
        if complete_base is None:
            if not r06_proof_complete or not _delta_verify_current(
                    api, repository, number, proof_run, jobs["jobs"], record, data,
                    actual_changed, required_tests, live_sha):
                return Verdict("WAIT_EVIDENCE", "V21_CONTENT_PROOF_INVALID", number, head, latest["id"])
        elif complete_base != live_sha and not _reviewed_main_advance(
                api, repository, number, proof_run, jobs["jobs"], record, data,
                actual_changed, required_tests, live_sha, r06_proof_complete):
            return Verdict("WAIT_REBASE", "R06_EXECUTION_SCOPE_UNPROVEN", number, head, latest["id"])
    return Verdict("READY_FOR_MERGE", "EXACT_HEAD_WINDOWS_CI_VERIFIED", number, head,
                   latest["id"], verified_main=live_sha, verified_base=base_sha)


class GitHubAPI:
    def __init__(self, repository: str, token: str):
        if not REPO.fullmatch(repository) or not token:
            raise ValueError("MERGE_GATE_REPOSITORY_OR_TOKEN_MISSING")
        self.repository = repository
        self.token = token

    def read_artifact(self, artifact_id: int) -> bytes:
        """Require GitHub's exact ZIP redirect; never forward the token to storage.

        GitHub serves Actions artifact bytes from temporary signed storage,
        not from api.github.com. Python's default redirect handling can carry
        Authorization across hosts. We follow one strictly allowlisted HTTPS
        storage redirect without any bearer token, preserving artifact bytes.
        """
        if type(artifact_id) is not int or artifact_id < 1:
            raise ValueError("INVALID_ARTIFACT_ID")
        path = f"/repos/{self.repository}/actions/artifacts/{artifact_id}/zip"
        content = self._read_signed_download(path, "application/zip")
        if not content.startswith(b"PK"):
            raise ValueError("ARTIFACT_NOT_A_ZIP")
        return content

    def read_job_logs(self, job_id: int) -> str:
        if type(job_id) is not int or job_id < 1:
            raise ValueError("INVALID_JOB_ID")
        path = f"/repos/{self.repository}/actions/jobs/{job_id}/logs"
        return self._read_signed_download(path, "text/plain").decode("utf-8-sig")

    def _read_signed_download(self, path: str, accept: str) -> bytes:
        req = urllib.request.Request(
            "https://api.github.com" + path,
            headers={"Authorization": "Bearer " + self.token,
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})
        class NoFollow(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, request, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(NoFollow)
        try:
            with opener.open(req, timeout=30) as response:
                # An unexpected direct body is not proof of an artifact ZIP.
                raise ValueError("ARTIFACT_SIGNED_REDIRECT_MISSING")
        except urllib.error.HTTPError as exc:
            if exc.code not in (302, 303, 307):
                raise
            signed = exc.headers.get("Location")
        if not isinstance(signed, str):
            raise ValueError("ARTIFACT_REDIRECT_MISSING")
        parts = urllib.parse.urlsplit(signed)
        host = (parts.hostname or "").lower()
        approved = (
            host == "actions.githubusercontent.com" or
            host.endswith(".actions.githubusercontent.com") or
            host == "objects.githubusercontent.com" or
            host.endswith(".blob.core.windows.net")
        )
        if (parts.scheme != "https" or not approved or not parts.path
                or parts.username is not None or parts.password is not None
                or parts.fragment):
            raise ValueError("ARTIFACT_REDIRECT_HOST_INVALID")
        # A signed download URL must never inherit an API credential.
        signed_req = urllib.request.Request(
            signed, headers={"Accept": accept,
                             "User-Agent": "AI-Commerce-Merge-Gate/1.0"})
        with urllib.request.urlopen(signed_req, timeout=45) as response:
            content = response.read(24 * 1024 * 1024 + 1)
        if len(content) > 24 * 1024 * 1024:
            raise ValueError("ARTIFACT_TOO_LARGE")
        return content

    def __call__(self, path: str, method: str = "GET", body: dict | None = None) -> Any:
        if not path.startswith(f"/repos/{self.repository}/"):
            raise ValueError("CROSS_REPOSITORY_API_DENIED")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            "https://api.github.com" + path, data=data, method=method,
            headers={"Authorization": "Bearer " + self.token,
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=25) as response:
            return json.load(response)


def candidates(api: Callable, repo: str, event: dict, *, audit: dict | None = None) -> list[tuple[int, str | None]]:
    """Only a canonical owner PR review wake or matching PR CI completion.

    Review is a SIGNAL, not an approval source. verify_one() independently
    re-fetches the latest exact owner-authenticated PR Conversation PASS/HOLD
    and exact-head/base/CI oracle before any merge side effect.
    """
    pr, review = event.get("pull_request"), event.get("review")
    if isinstance(pr, dict) and isinstance(review, dict):
        directive = parse_approval(review.get("body"))
        number = pr.get("number")
        head = pr.get("head", {}).get("sha")
        base = pr.get("base", {}).get("sha")
        if (event.get("action") != "submitted" or
                review.get("state") != "commented" or
                not isinstance(review.get("user"), dict) or
                review["user"].get("login") != repo.partition("/")[0] or
                review.get("author_association") != "OWNER" or
                type(number) is not int or not SHA.fullmatch(str(head)) or
                not SHA.fullmatch(str(base)) or pr.get("state") != "open" or
                review.get("commit_id") != head or
                not directive or directive["revoke"] or
                (directive["pr"], directive["head"], directive["base"]) !=
                    (number, head, base)):
            return []
        return [(number, head)]
    # Main advancement can leave an already-accepted PR waiting indefinitely:
    # the original CI did not change and no PR review/CI event will fire again.
    # Wake it without changing the candidate HEAD. verify_one() checks the
    # authenticated Brain PASS, original completed Windows JUnit/Node/MT01
    # receipt, exact source, and disjoint owner+consumer paths on updated main.
    # A failed CI, shared test change or overlapping fix still cannot merge.
    if event.get("ref") == "refs/heads/main" and isinstance(event.get("after"), str):
        after = event["after"]
        if not SHA.fullmatch(after):
            return []
        live = api(f"/repos/{repo}/branches/main")
        if not isinstance(live, dict) or live.get("commit", {}).get("sha") != after:
            return []
        prs = api(f"/repos/{repo}/pulls?state=open&per_page=100")
        if not isinstance(prs, list) or len(prs) == 100:
            return []
        return [(p["number"], p["head"]["sha"]) for p in prs if (
            isinstance(p, dict) and type(p.get("number")) is int and
            p.get("state") == "open" and
            isinstance(p.get("head"), dict) and
            isinstance(p["head"].get("sha"), str) and SHA.fullmatch(p["head"]["sha"]) and
            isinstance(p.get("base"), dict) and p["base"].get("ref") == "main")]
    # Ordinary Issue comments are intentionally NOT a trigger. GitHub would
    # otherwise create one Skipped workflow run per EF02/HostOps comment.
    run = event.get("workflow_run")
    if not isinstance(run, dict) or run.get("name") != "EF02 source tests" or run.get("event") != "pull_request":
        return []
    if run.get("status") != "completed":
        return []
    head = run.get("head_sha")
    if not isinstance(head, str) or not SHA.fullmatch(head):
        return []
    prs = api(f"/repos/{repo}/pulls?state=open&per_page=100")
    if not isinstance(prs, list) or len(prs) >= 100:
        return []
    matches = [(p["number"], head) for p in prs if isinstance(p, dict) and
               type(p.get("number")) is int and p.get("head", {}).get("sha") == head]
    # Empty is a notification no-op only after a complete, well-formed open PR inventory.
    # Missing/malformed/capped evidence must remain visible to Brain.
    if audit is not None and not matches and all(
            isinstance(p, dict) and type(p.get("number")) is int and p["number"] > 0
            and p.get("state") == "open" and isinstance(p.get("head"), dict)
            and SHA.fullmatch(str(p["head"].get("sha"))) for p in prs):
        audit["verified_empty_ci"] = True
    return matches


def process(api: GitHubAPI, repository: str, event: dict, *, audit: dict | None = None) -> list[dict]:
    results: list[dict] = []
    for number, event_head in candidates(api, repository, event, audit=audit):
        try:
            decision = verify_one(api, repository, number, event_head=event_head)
            outcome = decision.as_dict()
            if decision.status == "READY_FOR_MERGE":
                # Recheck source SHA and main before write. The same Brain PASS
                # persists through WAIT_CI -> PASS only for unchanged HEAD/base.
                fresh = api(f"/repos/{repository}/pulls/{number}")
                current_main = api(f"/repos/{repository}/branches/main")
                fresh_base = fresh.get("base", {}).get("sha")
                current_main_sha = current_main.get("commit", {}).get("sha")
                # The job-level native concurrency lane serializes trusted
                # gate writers. Also reject any main/base movement during
                # verification (including an outside writer); a new live
                # base must never retroactively authorize an old proof.
                safe_main = (current_main_sha == decision.verified_main
                             and fresh_base == decision.verified_base)
                if (fresh.get("head", {}).get("sha") != decision.head or
                    not safe_main or
                    fresh.get("mergeable") is not True or fresh.get("draft") or
                    fresh.get("state") != "open"):
                    outcome["status"] = "WAIT_RECHECK"
                    outcome["reason"] = "PR_CHANGED_DURING_MERGE"
                    results.append(outcome)
                    continue
                # The GitHub merge endpoint's SHA compare prevents PR HEAD races.
                # A second worker is idempotently refused after the first merge.
                result = api(f"/repos/{repository}/pulls/{number}/merge", method="PUT",
                             body={"sha": decision.head, "merge_method": "merge"})
                outcome["status"] = "MERGED" if result.get("merged") is True else "HOLD"
                outcome["reason"] = "GITHUB_MERGED_EXACT_BRAIN_PASSED_HEAD" if result.get("merged") is True else "GITHUB_MERGE_DENIED"
                outcome["merge_sha"] = result.get("sha") if result.get("merged") else None
            results.append(outcome)
        except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError,
                TypeError, KeyError, AttributeError) as exc:
            # Fail closed; expose class only, not provider response/token.
            results.append({"status": "HOLD", "reason": "GITHUB_PROOF_OR_MERGE_ERROR_" + type(exc).__name__,
                            "pr": number})
    return results


def _wake_outcome(event: dict, decisions: list[dict], audit: dict) -> str:
    """Notification only: never substitute for canonical Brain PASS or merge proof."""
    if not decisions:
        return "NOOP" if audit.get("verified_empty_ci") is True else "UNKNOWN"
    pr = event.get("pull_request")
    if isinstance(pr, dict) and len(decisions) == 1:
        decision = decisions[0]
        if (decision.get("status") == "MERGED" and decision.get("pr") == pr.get("number")
                and decision.get("head_sha") == pr.get("head", {}).get("sha")
                and SHA.fullmatch(str(decision.get("merge_sha")))):
            return "MERGED"
    return "DECISION"


def main() -> int:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GH_TOKEN", "")
    try:
        api = GitHubAPI(repo, token)
        event_path = Path(os.environ["GITHUB_EVENT_PATH"])
        event = json.loads(event_path.read_text(encoding="utf-8"))
        audit = {}
        # A historical PR-review workflow revision/rerun may still use the
        # old per-HEAD lane while checking out current main. It cannot write
        # through the new gate; report a real decision for reconciliation.
        if (os.environ.get("GITHUB_ACTIONS") == "true"
                and os.environ.get("AI_COMMERCE_MERGE_SERIAL_LANE") != "v1"):
            pr = event.get("pull_request") or {}
            run = event.get("workflow_run") or {}
            head = pr.get("head", {}).get("sha") or run.get("head_sha") or ""
            decisions = [Verdict("WAIT_RECHECK", "LEGACY_MERGE_WORKFLOW_LANE",
                                 pr.get("number"), head).as_dict()]
        else:
            decisions = process(api, repo, event, audit=audit)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "HOLD", "reason": "MERGE_GATE_INPUT_UNPROVEN_" + type(exc).__name__}))
        return 1
    for decision in decisions:
        print("AI_COMMERCE_MERGE_GATE=" + json.dumps(decision, sort_keys=True))
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as stream:
            stream.write("wake_outcome=" + _wake_outcome(event, decisions, audit) + "\n")
    return 0


def ef02_reuse_preflight() -> int:
    """Read-only fast PR CI branch. Missing proof runs normal CI, never PASS."""
    verified = False
    try:
        repo = os.environ["GITHUB_REPOSITORY"]
        number = int(os.environ["EF02_REUSE_PR_NUMBER"])
        api = GitHubAPI(repo, os.environ["GH_TOKEN"])
        if number > 0:
            pr = api(f"/repos/{repo}/pulls/{number}")
            head = pr.get("head", {}).get("sha")
            if str(pr.get("head", {}).get("ref", "")).startswith("ef02/candidate/"):
                files = api(f"/repos/{repo}/pulls/{number}/files?per_page=100")
                verified = verified_ef02_candidate(api, repo, head, files)
    except urllib.error.HTTPError as exc:
        _ef02_proof_trace("PREFLIGHT_HTTP_" + str(exc.code))
        verified = False
    except (KeyError, ValueError, TypeError, OSError, urllib.error.URLError) as exc:
        _ef02_proof_trace("PREFLIGHT_ERROR_" + type(exc).__name__)
        verified = False
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as stream:
            stream.write("verified=" + str(verified).lower() + "\n")
    print("EF02_ORIGINAL_WINDOWS_PROOF_REUSED=" + str(verified).lower())
    return 0


if __name__ == "__main__":
    sys.exit(ef02_reuse_preflight() if sys.argv[1:] == ["--ef02-reuse-preflight"]
             else delta_preflight() if sys.argv[1:] == ["--delta-preflight"]
             else main())
