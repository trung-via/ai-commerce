"""Offline verification of MT-01 v2.1 GitHub artifact bytes.

This validates internal integrity against an exact-head workflow run, not the
independent affected-test selection oracle. Caller must additionally require
trusted CI jobs and a separately approved coverage policy before merging.
"""
from __future__ import annotations

import hashlib
import io
import json
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile

MAX_ZIP_BYTES = 24 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 80 * 1024 * 1024

# MT-01 has registered tests in both root tests/ and package-local src/**/tests/.
# Strict canonical paths are required; the protected main owner oracle separately
# proves that every required test is registered and genuinely executed.
_PYTEST_FILE = re.compile(
    r"(?:tests/test_[A-Za-z0-9_]+|src/(?:[A-Za-z0-9_]+/)+tests/test_[A-Za-z0-9_]+)\.py\Z"
)


# BAO-R06: explicitly audited, independently executed test scopes.
# These are Git blob identities of the reviewed test code AND non-import inputs.
# A change to any of these bytes requires scope re-review; unlisted scopes are
# never transferable. This is not a general dependency graph or a new registry.
REVIEWED_REUSE_INPUTS = {
    "tests/test_a02_contracts.py": {
        "pyproject.toml": "b611c1766c12bd32a813f9d224cf9353bad8ea49",
        "src/ai_commerce/__init__.py": "dd9a632036c92b5ee819680b627531b0fe27853d",
        "src/ai_commerce/contracts/__init__.py": "18dec6f64a92c98953469cfb0fc1cdf49a4f61b7",
        "src/ai_commerce/contracts/schema.py": "72d975a40445af9961ded8e96be8b5e25c42b7f6",
        "src/ai_commerce/contracts/schemas/ContentBrief.v0.1.schema.json": "a811c4b78837c0fb0b8c36ca26158cd698b694dc",
        "src/ai_commerce/contracts/schemas/EvidenceRef.v0.1.schema.json": "e117f18a5140eb22c7dea18530240c5370746bd4",
        "src/ai_commerce/contracts/schemas/JobResult.v0.1.schema.json": "fb45af668899768d5caa063a3f17baf45940a7fb",
        "src/ai_commerce/contracts/schemas/MediaArtifact.v0.1.schema.json": "a9eca52c652829738cf70b9eb4ed16a44172097a",
        "src/ai_commerce/contracts/schemas/SourceSnapshot.v0.1.schema.json": "1fcb3014d99d2590cef3d3272e5795dc152370a2",
        "src/ai_commerce/core/__init__.py": "03379aefbcb11be37c955ef0d5865b628acc0628",
        "src/ai_commerce/core/provenance.py": "fa0204bf4aa40f694d622d87e11673c705ff919c",
        "tests/fixtures/creative_only_brief.json": "cc13c23ddf5e5d19b62790b9436019dc7e105a5c",
        "tests/fixtures/invalid_brief.json": "8161da7f7d202fa530baa98c40df9387c574b418",
        "tests/test_a02_contracts.py": "ed044398aec16db8262f60861eb0cf1f12fa9424",
    },
}


def execution_chunks(selected):
    """Keep reviewed isolated scopes separate; otherwise retain 40-file chunks."""
    chunks, pending = [], []
    for test in selected:
        if test in REVIEWED_REUSE_INPUTS:
            if pending:
                chunks.append(tuple(pending))
                pending = []
            chunks.append((test,))
        else:
            pending.append(test)
            if len(pending) == 40:
                chunks.append(tuple(pending))
                pending = []
    if pending:
        chunks.append(tuple(pending))
    return tuple(chunks)


def inherited_whole_chunks(selected, inherited):
    inherited = set(inherited)
    return inherited <= set(selected) and all(
        not inherited.intersection(chunk) or set(chunk) <= inherited
        for chunk in execution_chunks(selected))


def reviewed_chunk_unchanged(chunk, old, changed):
    """Shared REUSE/DELTA predicate; unknown actual inputs always deny transfer."""
    if len(chunk) != 1:
        return False
    inputs = REVIEWED_REUSE_INPUTS.get(chunk[0])
    if not inputs or set(inputs).intersection(changed):
        return False
    # The audited scope assumes no repository-level collection/customization hook.
    if any(posixpath.basename(p) in (
            "conftest.py", "sitecustomize.py", "usercustomize.py", "pytest.ini",
            "setup.cfg", "tox.ini", "setup.py") or p.endswith(".pth")
            for p in old):
        return False
    return all(old.get(p) == ("100644", sha) for p, sha in inputs.items())


def _valid_pytest_file(path: object) -> bool:
    return type(path) is str and _PYTEST_FILE.fullmatch(path) is not None


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _receipt_files(payload: bytes) -> dict[str, bytes]:
    if not isinstance(payload, bytes) or not 64 < len(payload) <= MAX_ZIP_BYTES:
        raise ValueError("INVALID_RECEIPT_ZIP")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        files = {}
        names = archive.namelist()
        if len(names) > 100 or len(names) != len(set(names)):
            raise ValueError("INVALID_RECEIPT_ZIP")
        if sum(info.file_size for info in archive.infolist()) > MAX_UNCOMPRESSED_BYTES:
            raise ValueError("INVALID_RECEIPT_ZIP")
        for info in archive.infolist():
            name = info.filename
            if (info.is_dir() or "\\" in name or name.startswith("/") or
                posixpath.normpath(name) != name or
                ".." in name.split("/") or info.file_size > MAX_UNCOMPRESSED_BYTES or
                ((info.external_attr >> 16) & 0o170000) == 0o120000):
                raise ValueError("INVALID_RECEIPT_ZIP")
            basename = name.rsplit("/", 1)[-1]
            if basename in files:
                raise ValueError("INVALID_RECEIPT_ZIP")
            files[basename] = archive.read(info)
    return files


def receipt_metadata(payload: bytes) -> tuple[dict, dict, dict | None] | None:
    """Read bounded archive metadata; this is not acceptance or provenance."""
    try:
        files = _receipt_files(payload)
        receipt = json.loads(files["evidence.json"])
        plan = json.loads(files["plan.json"])
        context = (json.loads(files["delta-context.json"])
                   if "delta-context.json" in files else None)
        if (type(receipt) is not dict or type(plan) is not dict or
                (context is not None and type(context) is not dict) or
                receipt.get("delta_context") != context):
            return None
        return receipt, plan, context
    except (ValueError, TypeError, KeyError, OSError, zipfile.BadZipFile,
            RuntimeError, OverflowError, MemoryError):
        return None


def _validated_receipt_test_files(
    payload: bytes, *, expected_head: str, expected_base: str, os_name: str,
    expected_changed_paths: tuple[str, ...] | None = None,
    required_test_files: tuple[str, ...] = (),
    expected_source: str | None = None,
    inherited_test_files: tuple[str, ...] = (),
) -> frozenset[str] | None:
    """Validate once; return fully executed, uniquely attributed test modules."""
    try:
        files = _receipt_files(payload)
        if not {"evidence.json", "plan.json"} <= set(files):
            return None
        receipt = json.loads(files["evidence.json"])
        plan = json.loads(files["plan.json"])
        if not isinstance(receipt, dict) or not isinstance(plan, dict):
            return None
        expected_platform = {"windows-latest": "Windows"}.get(os_name)
        if (receipt.get("schema") != "MT01_VERIFICATION_EVIDENCE_V2" or
            receipt.get("base_sha") != expected_base or
            receipt.get("pr_head_sha") != expected_head or
            receipt.get("platform") != expected_platform or
            receipt.get("source_sha") != plan.get("candidate_sha") or
            receipt.get("base_sha") != plan.get("base_sha") or
            receipt.get("selection_mode") != plan.get("mode") or
            plan.get("mode") not in ("TARGETED", "AFFECTED", "BOUNDED_BROAD",
                                   "NO_PYTEST_APPLICABLE")):
            return None
        if expected_source is not None and (
                re.fullmatch(r"[0-9a-f]{40}", expected_source) is None or
                receipt.get("source_sha") != expected_source):
            return None
        canonical = json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
        if receipt.get("plan_sha256") != _sha(canonical):
            return None
        tests = receipt.get("selected_test_files")
        if (not isinstance(tests, list) or tests != plan.get("selected_tests") or
            len(tests) != len(set(tests)) or
            any(not _valid_pytest_file(t) for t in tests)):
            return None
        inherited = receipt.get("inherited_test_files", [])
        expected_inherited = set(inherited_test_files)
        if (type(inherited) is not list or
                len(expected_inherited) != len(inherited_test_files) or
                not expected_inherited <= set(tests) or
                inherited != [t for t in tests if t in expected_inherited]):
            return None
        fresh_tests = [t for t in tests if t not in expected_inherited]
        if expected_inherited and not inherited_whole_chunks(tests, expected_inherited):
            return None
        if expected_inherited:
            context = json.loads(files["delta-context.json"])
            if (type(context) is not dict or
                    context != receipt.get("delta_context") or
                    context.get("inherited_test_files") != inherited or
                    context.get("source_sha") != receipt.get("source_sha") or
                    context.get("plan_sha256") != receipt.get("plan_sha256")):
                return None
        changed = plan.get("changed_paths")
        if (not isinstance(changed, list) or not changed or
            len(changed) != len(set(changed)) or
            any(not isinstance(p, str) or not p or p.startswith("/") or
                ".." in p.split("/") for p in changed)):
            return None
        if expected_changed_paths is not None and set(changed) != set(expected_changed_paths):
            # Candidate-supplied plan is not authoritative over the GitHub PR diff.
            return None
        if not set(required_test_files) <= set(tests):
            # Independently reviewed control-test closure; a self-consistent
            # receipt that drops a required test file cannot satisfy the gate.
            return None
        if not all(isinstance(receipt.get(k), str) and len(receipt[k]) == 64
                   for k in ("selector_sha256", "registry_sha256")):
            return None
        chunks = receipt.get("chunks")
        if not isinstance(chunks, list):
            return None
        if expected_inherited:
            expected_chunks = [list(c) for c in execution_chunks(tests)
                               if not set(c) <= expected_inherited]
            if any(type(c) is not dict for c in chunks) or [
                    c.get("test_files") for c in chunks] != expected_chunks:
                return None
        if plan.get("mode") == "NO_PYTEST_APPLICABLE":
            valid = not expected_inherited and tests == [] and chunks == [] and all(
                receipt.get(k) == 0 for k in
                ("collected_count", "executed_count", "passed_count", "failed_count",
                 "error_count", "skipped_count"))
            return frozenset() if valid else None
        if not tests or len(chunks) > 100 or bool(chunks) != bool(fresh_tests):
            return None
        covered = []
        reusable = set()
        fresh_passed = set()
        attribution_complete = True
        totals = dict(collected_count=0, executed_count=0, passed_count=0,
                      failed_count=0, error_count=0, skipped_count=0)
        for i, chunk in enumerate(chunks):
            targets = chunk.get("test_files")
            if (not isinstance(targets, list) or not targets or len(targets) > 40 or
                any(not isinstance(t, str) for t in targets) or
                chunk.get("exit_code") != 0):
                return None
            covered.extend(targets)
            xml_name = f"chunk-{i}.xml"
            if xml_name not in files or chunk.get("junit_sha256") != _sha(files[xml_name]):
                return None
            cases = list(ET.fromstring(files[xml_name]).iter("testcase"))
            if not cases or chunk.get("testcases") != len(cases):
                return None
            observed = sorted(str(case.get("classname", "")) + "::" +
                              str(case.get("name", "")) for case in cases)
            if chunk.get("observed_cases") != observed:
                return None
            for target in targets:
                source_module = target.removesuffix(".py").replace("/", ".")
                # pytest module functions: classname=tests.test_file
                # unittest/pytest class methods: classname=tests.test_file.TestClass
                # Match the module boundary exactly; test_file_evil is NOT test_file.
                if not any(
                    case.partition("::")[0] == source_module or
                    case.partition("::")[0].startswith(source_module + ".")
                    for case in observed
                ):
                    # Every selected file must contribute real collected JUnit
                    # cases; a similarly named unrelated module cannot count.
                    return None
            # The legacy complete-run verdict remains unchanged. Reuse
            # requires stronger per-file proof: every case in the chunk has
            # one exact target module, a unique identity and no skipped case
            # in the inherited module. Never infer execution from collection.
            modules = {target: target.removesuffix(".py").replace("/", ".")
                       for target in targets}
            passed_by_file = {target: 0 for target in targets}
            skipped_files = set()
            identities = set()
            for case in cases:
                classname = str(case.get("classname", ""))
                identity = (classname, str(case.get("name", "")))
                owners = [target for target, module in modules.items()
                          if classname == module or classname.startswith(module + ".")]
                if len(owners) != 1 or not identity[1] or identity in identities:
                    attribution_complete = False
                    continue
                identities.add(identity)
                target = owners[0]
                if case.find("skipped") is not None:
                    skipped_files.add(target)
                elif case.find("failure") is None and case.find("error") is None:
                    passed_by_file[target] += 1
            fresh_passed.update(target for target, count in passed_by_file.items()
                                if count > 0)
            reusable.update(target for target, count in passed_by_file.items()
                            if count > 0 and target not in skipped_files)
            observed_counts = dict(passed=0, skipped=0, failed=0, errors=0)
            for case in cases:
                if case.find("failure") is not None:
                    observed_counts["failed"] += 1
                elif case.find("error") is not None:
                    observed_counts["errors"] += 1
                elif case.find("skipped") is not None:
                    observed_counts["skipped"] += 1
                else:
                    observed_counts["passed"] += 1
            if (chunk.get("counts") != observed_counts or
                observed_counts["failed"] or observed_counts["errors"]):
                return None
            totals["collected_count"] += len(cases)
            totals["executed_count"] += len(cases) - observed_counts["skipped"]
            for category, total_name in (("passed", "passed_count"),
                                         ("skipped", "skipped_count"),
                                         ("failed", "failed_count"), ("errors", "error_count")):
                totals[total_name] += observed_counts[category]
        if covered != fresh_tests or len(covered) != len(set(covered)):
            return None
        if (fresh_tests and totals["executed_count"] <= 0) or not all(
                receipt.get(name) == value for name, value in totals.items()):
            return None
        if expected_inherited and (not attribution_complete or
                                   fresh_passed != set(fresh_tests)):
            return None
        return frozenset(reusable) if attribution_complete else frozenset()
    except (ValueError, TypeError, KeyError, OSError, ET.ParseError, zipfile.BadZipFile,
            RuntimeError, OverflowError, MemoryError):
        return None


def validate_receipt_zip(
    payload: bytes, *, expected_head: str, expected_base: str, os_name: str,
    expected_changed_paths: tuple[str, ...] | None = None,
    required_test_files: tuple[str, ...] = (),
    expected_source: str | None = None,
    inherited_test_files: tuple[str, ...] = (),
) -> bool:
    """Default to complete-run proof; only the trusted caller may supply inheritance."""
    return _validated_receipt_test_files(
        payload, expected_head=expected_head, expected_base=expected_base,
        os_name=os_name, expected_changed_paths=expected_changed_paths,
        required_test_files=required_test_files, expected_source=expected_source,
        inherited_test_files=inherited_test_files) is not None


def verified_reusable_test_files(
    payload: bytes, *, expected_head: str, expected_base: str,
    expected_source: str, os_name: str,
    expected_changed_paths: tuple[str, ...],
    required_test_files: tuple[str, ...],
) -> frozenset[str] | None:
    """Return only fully executed modules from a validated historical receipt.

    The caller must independently authenticate the exact run/attempt, artifact,
    tested integrated source, owner/consumer scope and unchanged test inputs.
    This is evidence extraction, not permission to inherit proof. None means
    invalid receipt; an empty set means no module qualifies for reuse. Neither
    the old receipt nor its original source identity is rewritten.
    """
    if (not isinstance(expected_source, str) or
            re.fullmatch(r"[0-9a-f]{40}", expected_source) is None or
            not expected_changed_paths or not required_test_files):
        return None
    return _validated_receipt_test_files(
        payload, expected_head=expected_head, expected_base=expected_base,
        expected_source=expected_source, os_name=os_name,
        expected_changed_paths=expected_changed_paths,
        required_test_files=required_test_files)
