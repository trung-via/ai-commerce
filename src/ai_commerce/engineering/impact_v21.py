"""MT-01 V2.1 deterministic, bounded test-impact planner.

This planner does not execute tests, grant candidate scope, or attest a PASS.
Callers must use a trusted runner, verify actual collection/execution and
retain Human approval / immutable candidate provenance.
"""
from __future__ import annotations

import ast
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence
import re
import subprocess


# Same exact retirement inventory as the independent protected merge gate.
# Impact inputs are candidate paths, not GitHub status records: enforce the
# candidate-tree shape; the gate independently verifies removed/modified.
REVIEWED_RETIREMENT_STATUS = {
    ".github/workflows/ef02-codex-msi-shell-probe.yml": "removed",
    ".github/workflows/ef02-codex-sandbox-probe.yml": "removed",
    ".github/workflows/ef02-a12-worktree-preflight.yml": "removed",
    ".github/workflows/ef02-agy-headless-diagnostic.yml": "removed",
    "scripts/EF02-Interactive-Runner-Task.ps1": "modified",
}

CONTROL_TESTS = {
    # Human-approved WS3 retirement only; preserve review of both controls.
    **{path: ("tests/test_pr_merge_gate.py", "tests/test_mt01_v21.py")
       for path in REVIEWED_RETIREMENT_STATUS},
    ".github/scripts/ef02-pr-ci-tests.py": (
        "tests/test_minimum_test.py", "tests/test_ef02_mt01_registry.py",
    ),
    # Historical #710/#745 control: mirror the existing independent oracle
    # and merge gate for retirement/rollback, without restoring its trigger.
    ".github/workflows/ef02-antigravity-headless-preflight.yml": (
        "tests/test_ef02.py", "tests/test_ef02_scope_main_integration.py",
        "tests/test_mt01_v21.py",
    ),
    ".github/workflows/ef02-batch.yml": ("tests/test_ef02.py", "tests/test_minimum_test.py"),
    ".github/workflows/ef02-tests.yml": (
        "tests/test_minimum_test.py", "tests/test_pr_merge_gate.py",
    ),
    ".github/workflows/a06-e01.yml": ("tests/test_a06_e01.py",),
    ".github/workflows/a07-capability.yml": ("tests/test_a07_capability.py",),
    ".github/workflows/a08-distribution.yml": ("tests/test_a08_distribution.py",),
    ".github/workflows/a10-opportunity.yml": ("tests/test_a10_m01.py",),
    ".github/workflows/ef02-reconcile-evidence.yml": ("tests/test_ef02.py",),
    ".github/workflows/ef02-watch.yml": ("tests/test_ef02.py",),
    # Retired legacy targeted CI files remain in reviewed historical path map
    # so deletion attempts are audited; EF02 Windows MT-01 runs live tests.
    ".github/workflows/hostops-ci.yml": ("tests/test_hostops_request.py",),
    ".github/workflows/hostops-v2-ci.yml": ("tests/test_hostops_v2.py",),
    ".github/scripts/mt01_v21_proof.py": (
        "tests/test_pr_merge_gate.py", "tests/test_mt01_v21.py",
    ),
    ".github/scripts/mt01_v21_oracle.py": ("tests/test_mt01_v21.py",),
    ".github/scripts/pr-merge-gate.py": (
        "tests/test_pr_merge_gate.py", "tests/test_minimum_test.py",
    ),
    ".github/workflows/human-merge-queue.yml": ("tests/test_pr_merge_gate.py",),
    ".github/workflows/brain-pass-auto-merge.yml": ("tests/test_pr_merge_gate.py",),
    # Reviewed workflow ingress/cleanup controls: select affected authorization,
    # CI/Merge and MT01 oracle regression tests, not a blanket full-suite.
    ".github/workflows/issue-ingress.yml": (
        "tests/test_ef02.py", "tests/test_hostops_personal.py",
        "tests/test_mt01_v21.py",
    ),
    # Owner-only one-time MCP runner bootstrap preflight; no Windows write.
    ".github/workflows/mcp-gateway-bootstrap-preflight-once.yml": (
        "tests/test_hostops_personal.py", "tests/test_mt01_v21.py",
        "tests/test_pr_merge_gate.py",
    ),
    ".github/workflows/actions-skipped-cleanup.yml": (
        "tests/test_mt01_v21.py", "tests/test_pr_merge_gate.py",
    ),
    # RETIRED 2026-11-04: leave historical path review mappings for the
    # delete/rollback boundary; none is an active GitHub Actions workflow.
    ".github/workflows/hostops-readonly.yml": (
        "tests/test_hostops_request.py", "tests/test_mt01_v21.py",
    ),
    ".github/workflows/hostops-v2.yml": (
        "tests/test_hostops_v2.py", "tests/test_hostops_ef02_202_recovery.py",
        "tests/test_mt01_v21.py",
    ),
    # HostOps v3 hosted-only signed queue; never authorize unreviewed CI paths.
    ".github/workflows/hostops-v3.yml": (
        "tests/test_hostops_v3_integration.py", "tests/test_pr_merge_gate.py",
        "tests/test_mt01_v21.py",
    ),
    ".github/ef02/verify-profiles.json": (
        "tests/test_minimum_test.py", "tests/test_ef02_mt01_registry.py",
    ),
    "src/ai_commerce/engineering/minimum_test.py": (
        "tests/test_minimum_test.py", "tests/test_ef02.py",
        "tests/test_ef02_mt01_registry.py",
    ),
    "src/ai_commerce/engineering/impact_v21.py": (
        "tests/test_mt01_v21.py", "tests/test_minimum_test.py",
    ),
    # Exact planned native collection source; bytes must be recovered separately
    # before it can join the static owner inventory. Other new modules HOLD.
    "src/ai_commerce/engineering/windows_collection_sandbox.py": (
        "tests/test_minimum_test.py", "tests/test_mt01_v21.py",
    ),
    # #904 fixed-origin #897 source snapshot operator: source/test closure ONLY.
    # No EF02-01 worktree read, HostOps grant, untracked bytes or native receipt.
    "src/ai_commerce/hostops_v3/ef02_897_snapshot.py": (
        "tests/test_hostops_personal.py", "tests/test_minimum_test.py",
        "tests/test_mt01_v21.py",
    ),
    # Approved exact D5 operator PowerShell source, narrow reviewed test
    # closure only; unexpected script paths remain unowned and HOLD.
    "scripts/AI-Commerce-D5-Attended-CDP.ps1": (
        "tests/test_ef02_d5_chrome_acquisition.py", "tests/test_minimum_test.py",
        "tests/test_mt01_v21.py", "tests/test_pr_merge_gate.py",
    ),
    # Keep candidate MT-01 selection aligned with trusted main's Brain merge
    # gate for the reviewed D5 operator bridge PowerShell source. In particular,
    # the existing HostOps Personal consumer MUST run in hosted Windows CI.
    "scripts/AI-Commerce-D5-Operator-Bridge.ps1": (
        "tests/test_hostops_d5_control.py",
        "tests/test_ef02_d5_chrome_acquisition.py",
        "tests/test_hostops_personal.py",
        "tests/test_hostops_v3.py",
    ),
    "src/ai_commerce/remote/validation.py": (
        "tests/test_minimum_test.py", "tests/test_ef02.py",
    ),
}
# Reviewed Node sources have mandatory GitHub-hosted `node --test` evidence.
# No pytest test file is invented; unrelated JavaScript remains HOLD.
REVIEWED_NODE_CONTROL_FILES = frozenset(["tests/ef02-watch.test.cjs","tests/ef02-reconcile.test.cjs",".github/scripts/ef02-watch.cjs",".github/scripts/ef02-reconcile.cjs"])

COLLECTION_FILES = {
    "pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg", "setup.py",
}
LEGACY_UNMAPPED = frozenset({"tests/test_ef02_mt01_registry.py"})


@dataclass(frozen=True)
class ImpactPlan:
    version: int
    mode: str
    changed_paths: tuple[str, ...]
    selected_groups: tuple[str, ...]
    selected_tests: tuple[str, ...]
    reason_codes: tuple[str, ...]
    missing_mapping: tuple[str, ...]
    inventory_warnings: tuple[str, ...]
    affected_paths: tuple[str, ...]
    base_sha: str
    candidate_sha: str

    def as_dict(self) -> dict:
        return asdict(self)

    @property
    def runnable(self) -> bool:
        return self.mode in {"TARGETED", "AFFECTED", "BOUNDED_BROAD", "NO_PYTEST_APPLICABLE"}


def _valid(path: str) -> bool:
    return (
        isinstance(path, str) and path
        and "\\" not in path and "\x00" not in path
        and not path.startswith("/") and ":" not in path
        and all(p not in ("", ".", "..") for p in path.split("/"))
    )


def _python_paths(root: Path) -> tuple[str, ...]:
    return tuple(sorted(
        p.relative_to(root).as_posix()
        for branch in ("src/ai_commerce", "tests")
        if (root / branch).is_dir()
        for p in (root / branch).rglob("*.py")
        if p.is_file()
    ))


def _package_facade(tree: ast.Module) -> tuple[tuple, tuple[str, ...]] | None:
    """Static re-export facade signature; executable package code is NOT benign."""
    imports: list[tuple] = []
    exports: list[str] = []
    structure: list[tuple] = []
    for node in tree.body:
        if (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            structure.append(("docstring", node.value.value))
        elif isinstance(node, ast.ImportFrom) and all(n.name != "*" for n in node.names):
            structure.append(("import", node.level, node.module))
            imports.append(tuple((n.name, n.asname) for n in node.names))
        elif (isinstance(node, ast.Assign) and len(node.targets) == 1
              and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "__all__"):
            values = node.value
            if not isinstance(values, (ast.List, ast.Tuple)) or any(
                    not isinstance(v, ast.Constant) or type(v.value) is not str for v in values.elts):
                return None
            exports.extend(v.value for v in values.elts)
            structure.append(("all",))
        elif (isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name)
              and node.target.id == "__all__" and isinstance(node.op, ast.Add)):
            values = node.value
            if not isinstance(values, (ast.List, ast.Tuple)) or any(
                    not isinstance(v, ast.Constant) or type(v.value) is not str for v in values.elts):
                return None
            exports.extend(v.value for v in values.elts)
            structure.append(("all-add",))
        else:
            return None
    return (tuple(structure), tuple(imports)), tuple(exports)


def _additive_package_exports(root: Path, path: str, base_sha: str) -> bool:
    """Ignore only proven additions to existing exports on an immutable base.

    Never infer safety from the candidate's code alone: removed/rebound exports,
    a new import target, runtime package statements or an unavailable Git base
    retain the conservative consumer scope.
    """
    if (not path.endswith("/__init__.py") or
            not re.fullmatch(r"[0-9a-f]{40}", base_sha) or
            not (root / ".git").exists()):
        return False
    try:
        base = subprocess.run(["git", "show", f"{base_sha}:{path}"], cwd=root,
                              capture_output=True, check=False, timeout=10)
        if base.returncode:
            return False
        previous = _package_facade(ast.parse(base.stdout.decode("utf-8-sig")))
        current = _package_facade(ast.parse((root / path).read_text(encoding="utf-8-sig")))
    except (OSError, UnicodeError, SyntaxError, KeyError, subprocess.TimeoutExpired):
        return False
    if previous is None or current is None:
        return False
    (old_structure, old_imports), old_exports = previous
    (new_structure, new_imports), new_exports = current
    if old_structure != new_structure or len(old_imports) != len(new_imports):
        return False
    # Preserve every old binding, including aliases and order. A newly added
    # name must not shadow any existing import or advertised __all__ entry.
    existing = {alias or name for clause in old_imports for name, alias in clause}
    for old, new in zip(old_imports, new_imports):
        added = [v for v in new if v not in old]
        if any((alias or name) in existing for name, alias in added):
            return False
        seq = iter(new)
        if any(not any(value == candidate for candidate in seq) for value in old):
            return False
    seq = iter(new_exports)
    if any(not any(value == candidate for candidate in seq) for value in old_exports):
        return False
    return any(old != new for old, new in zip(old_imports, new_imports)) or old_exports != new_exports


def _changed_module_symbols(root: Path, path: str, base_sha: str) -> set[str] | None:
    """Compare immutable top-level bindings, or return None to stay conservative.

    Purely additive classes/functions need not invalidate consumers importing
    unchanged public symbols. A changed existing class includes *all* of its
    methods; we never guess that a method change is harmless.
    """
    if not re.fullmatch(r"[0-9a-f]{40}", base_sha) or not (root / ".git").exists():
        return None
    try:
        base = subprocess.run(["git", "show", f"{base_sha}:{path}"], cwd=root,
                              capture_output=True, check=False, timeout=10)
        if base.returncode:
            return None
        before = ast.parse(base.stdout.decode("utf-8-sig"))
        after = ast.parse((root / path).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, SyntaxError, KeyError, subprocess.TimeoutExpired):
        return None

    def bindings(tree: ast.Module) -> tuple[dict[str, str], tuple[str, ...]] | None:
        named: dict[str, str] = {}
        controls: list[str] = []
        for node in tree.body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                named[node.name] = ast.dump(node, include_attributes=False)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    named[alias.asname or alias.name] = repr((node.module, node.level, alias.name))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    named[alias.asname or alias.name.split(".")[0]] = repr(alias.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(not isinstance(t, ast.Name) for t in targets):
                    return None
                for target in targets:
                    named[target.id] = ast.dump(node, include_attributes=False)
            elif (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                  and type(node.value.value) is str):
                controls.append(ast.dump(node, include_attributes=False))
            elif isinstance(node, ast.If):
                # A module-level conditional may have live side effects. Its
                # exact AST must remain identical before symbol narrowing.
                controls.append(ast.dump(node, include_attributes=False))
            else:
                return None
        return named, tuple(controls)

    old, new = bindings(before), bindings(after)
    if old is None or new is None or old[1] != new[1]:
        return None
    return {name for name in old[0].keys() | new[0].keys()
            if old[0].get(name) != new[0].get(name)}


def _reverse_import_graph(root: Path, paths: Iterable[str],
                          *, changed_symbols: Mapping[str, set[str]] | None = None,
                          wildcard_packages: set[str] | None = None,
                          ) -> tuple[dict[str, set[str]], set[str]]:
    """Static local-import edges; unresolved dynamic imports are tracked per file."""
    paths = tuple(paths)
    lookup = {}
    for path in paths:
        if path.startswith("src/"):
            module = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
            lookup[module.removesuffix(".__init__")] = path
        elif path.startswith("tests/"):
            lookup[Path(path).stem] = path
    reverse: dict[str, set[str]] = {}
    uncertain: set[str] = set()
    changed_symbols = changed_symbols or {}
    def parse(path: str) -> ast.Module | None:
        try:
            return ast.parse((root / path).read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, SyntaxError):
            uncertain.add(path)
            return None

    # Discover package re-exports before resolving consumers, but keep only
    # package ASTs between passes. Ordinary files are parsed once on demand
    # and do not keep a repository's worth of syntax trees live.
    packages = {path: parse(path) for path in paths if path.endswith("/__init__.py")}
    # Map a package's explicit re-exported names back to their real owners.
    # Importing CreativeStore must not imply dependence on every unrelated
    # class later added to the creative/__init__.py facade.
    reexports: dict[str, dict[str, str]] = {}
    facades: set[str] = set()
    for path, tree in packages.items():
        if tree is None or _package_facade(tree) is None:
            continue
        facades.add(path)
        package = path.removeprefix("src/").removesuffix("/__init__.py").replace("/", ".")
        symbols: dict[str, str] = {}
        for node in tree.body:
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.level:
                parts = package.split(".")
                prefix = ".".join(parts[:len(parts) - node.level + 1] +
                                  ([node.module] if node.module else []))
            else:
                prefix = node.module or ""
            target = lookup.get(prefix)
            if target:
                symbols.update({n.asname or n.name: target for n in node.names})
        reexports[path] = symbols
    for path in paths:
        tree = packages[path] if path in packages else parse(path)
        if tree is None:
            continue
        module = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
        package = module.removesuffix(".__init__") if path.endswith("/__init__.py") else module.rpartition(".")[0]
        aliases = {"__import__"}
        import_nodes = []
        # Discover aliases across the entire module before resolving calls,
        # including aliases declared later or inside nested scopes.
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                import_nodes.append(node)
                if node.module in ("importlib", "builtins"):
                    aliases.update(a.asname or a.name for a in node.names
                                   if a.name in ("import_module", "__import__"))
            elif isinstance(node, (ast.Import, ast.Call)):
                import_nodes.append(node)
        deps = set()
        for node in import_nodes:
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                prefix = node.module or ""
                if node.level:
                    parts = package.split(".")
                    prefix = ".".join(parts[:len(parts) - node.level + 1] + ([prefix] if prefix else []))
                names = [prefix] + [prefix + "." + a.name for a in node.names]
                if (wildcard_packages is not None and
                        any(a.name == "*" for a in node.names) and prefix in lookup):
                    wildcard_packages.add(lookup[prefix])
            elif isinstance(node, ast.Call) and (
                isinstance(node.func, ast.Name) and node.func.id in aliases
                or isinstance(node.func, ast.Attribute) and node.func.attr in ("import_module", "__import__")
            ):
                if (node.args and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                        and not node.args[0].value.startswith(".")):
                    names = [node.args[0].value]
                else:
                    uncertain.add(path)
            for name in names:
                # Python executes ancestor package initializers for submodule
                # imports. Retain those paths unless their individual export
                # delta is independently proven additive below.
                while name:
                    # An explicit from-import names the symbols used. If the
                    # immutable base proves they have not changed, the import
                    # is not a regression dependency for this source delta.
                    if (isinstance(node, ast.ImportFrom) and name == names[0]
                            and name in lookup
                            and changed_symbols.get(lookup[name]) and
                            all(a.name != "*" for a in node.names) and
                            not any(a.name in changed_symbols[lookup[name]]
                                    for a in node.names)):
                        name = name.rpartition(".")[0]
                        continue
                    if name in lookup:
                        deps.add(lookup[name])
                    name = name.rpartition(".")[0]
            if isinstance(node, ast.ImportFrom) and names:
                # A consumer of a public re-export also depends directly on
                # its source. The facade is not a transitive fan-out hub.
                package_file = lookup.get(names[0])
                if package_file in reexports:
                    for alias in node.names:
                        origin = reexports[package_file].get(alias.name)
                        if origin and (origin not in changed_symbols or
                                       alias.name in changed_symbols[origin]):
                            deps.add(origin)
        if path in facades:
            # Only narrow a facade's source dependencies when the immutable
            # base proves which symbols changed. Unproven modules must retain
            # their normal package/consumer closure (e.g. remote Doorbell).
            # Named consumers of proven changed symbols already have direct
            # source edges above, avoiding unrelated facade fan-out.
            deps.difference_update(origin for origin in reexports[path].values()
                                   if changed_symbols.get(origin))
        for dep in deps:
            reverse.setdefault(dep, set()).add(path)
    return reverse, uncertain


def _consumers(paths: Iterable[str], reverse: dict[str, set[str]],
               *, max_depth: int | None = None) -> set[str]:
    result = set(paths)
    # Breadth-first traversal is essential when a module is reachable by both
    # short and long import routes: only its shortest depth can bound callers.
    pending = deque((path, 0) for path in sorted(result))
    while pending:
        path, depth = pending.popleft()
        if max_depth is not None and depth >= max_depth:
            continue
        for child in sorted(reverse.get(path, ())):
            if child not in result:
                result.add(child)
                pending.append((child, depth + 1))
    return result


def select_impact(
    *, root: Path, changed_paths: Sequence[str], groups: Sequence,
    base_sha: str = "", candidate_sha: str = "", previous_tests: Iterable[str] = (),
    additional_control_tests: dict[str, Sequence[str]] | None = None,
) -> ImpactPlan:
    """Select only impacted groups/tests; unknown scope holds, never expands to full.

    previous_tests are immutable base-tree test paths, if known. Unrelated
    orphan files in a dirty worktree are independently reported, not gates on
    an unrelated component. New changed tests cannot be silently skipped.
    """
    changed = tuple(sorted(set(changed_paths)))
    def decision(mode, tests=(), selected=(), reasons=(), missing=(), warnings=(), affected=()):
        return ImpactPlan(
            2, mode, changed, tuple(sorted(set(selected))), tuple(sorted(set(tests))),
            tuple(sorted(set(reasons))), tuple(sorted(set(missing))),
            tuple(sorted(set(warnings))), tuple(sorted(set(affected))), base_sha, candidate_sha,
        )
    if not changed or any(not _valid(p) for p in changed):
        return decision("HOLD_PROOF", reasons=("EMPTY_OR_UNSAFE_DIFF",))
    root = root.resolve()
    current_tests = {p.relative_to(root).as_posix() for p in (root / "tests").glob("test_*.py")} \
        if (root / "tests").is_dir() else set()
    python = _python_paths(root)
    changed_symbols: dict[str, set[str]] = {}
    for path in changed:
        if (path.startswith("src/ai_commerce/") and path.endswith(".py") and
                not path.endswith("/__init__.py") and (root / path).is_file()):
            symbols = _changed_module_symbols(root, path, base_sha)
            if symbols is not None:
                changed_symbols[path] = symbols
    wildcard_packages: set[str] = set()
    reverse, uncertain = _reverse_import_graph(
        root, python, changed_symbols=changed_symbols,
        wildcard_packages=wildcard_packages)
    extra_controls = dict(CONTROL_TESTS)
    if additional_control_tests:
        extra_controls.update(additional_control_tests)
    # Control files have finite reviewed test closure; do not fan out through
    # transitive Python imports of the verification infrastructure itself.
    export_additions = {
        p for p in changed if p not in wildcard_packages
        and _additive_package_exports(root, p, base_sha)
    }
    component_changed = tuple(p for p in changed
                              if p not in extra_controls and p not in export_additions)
    # Two import edges cover the owner, its direct callers, and a caller's
    # immediate integration contract. Further transitive imports are recorded
    # for review, not silently promoted into mandatory test groups. Previously
    # changes to creative/v2.py selected 50 unrelated A/BQ/WakeHub groups via
    # generic CLI and test harnesses, timing out A03 R2 Issue #1075.
    affected = _consumers(component_changed, reverse, max_depth=2)
    deferred = _consumers(component_changed, reverse) - affected
    changed_tests = {p for p in changed if p.startswith("tests/test_")}
    direct_test_consumers = changed_tests | {
        p for source in component_changed for p in reverse.get(source, ())
        if p.startswith("tests/test_")
    }
    group_tests = {t for g in groups for t in g.tests}
    registered = set(group_tests) | LEGACY_UNMAPPED
    selected_tests: set[str] = set()
    selected_groups: set[str] = set()
    missing: set[str] = set()
    reasons: set[str] = set()
    related: set[str] = set()
    for group in groups:
        coverage = set(group.paths) | set(group.tests) | set(group.consumers) | set(group.contracts)
        # A test importing a generic CLI/orchestrator is not by itself proof
        # that this test's entire owner profile consumes the changed feature.
        # Direct source/test changes and explicit test imports remain covered.
        source_coverage = set(group.paths) | set(group.consumers) | set(group.contracts)
        # Changed source explicitly named in a reviewed consumer map is still
        # selected at any import depth via `changed & coverage` below. An
        # indirect importer several hops away needs that explicit declaration
        # before it becomes a mandatory suite; generic shared packages do not
        # grant transitive verification authority to every downstream owner.
        if (affected & source_coverage or
                affected & set(group.tests) & direct_test_consumers or
                set(changed) & coverage):
            selected_groups.add(group.name)
            selected_tests.update(group.tests)
            related.update(coverage)
    # A component's declared legacy consumers need their owner tests when
    # its source or contract changes, even if the consumer source is unchanged.
    # Test-only edits do not change that production interface; changed test
    # owners and actual test import consumers are already selected above.
    # New onboarding still changes the manifest/source and takes this path.
    for group in groups:
        if not any(p.startswith("work_items/mt01-components/") for p in group.contracts):
            continue
        if not set(changed) & (set(group.paths) | set(group.contracts)):
            continue
        for old in groups:
            if old is group or not (set(group.consumers) & set(old.paths)):
                continue
            selected_groups.add(old.name)
            selected_tests.update(old.tests)
            related.update((*old.paths, *old.tests, *old.consumers, *old.contracts))
            reasons.add("ONBOARD_CONSUMER_OWNER_CLOSURE")
    for path in changed:
        retirement = REVIEWED_RETIREMENT_STATUS.get(path)
        if retirement == "removed" and ((root / path).exists() or (root / path).is_symlink()):
            missing.add(path + ":RETIREMENT_DELETION_REQUIRED")
        elif retirement == "modified" and (not (root / path).is_file() or (root / path).is_symlink()):
            missing.add(path + ":RETIREMENT_INSTALLER_REQUIRED")
        if path in extra_controls:
            selected_tests.update(extra_controls[path])
            reasons.add("REVIEWED_CONTROL_CLOSURE")
            related.add(path)
        if path in COLLECTION_FILES or Path(path).name in {"conftest.py", ".coveragerc"} \
                or Path(path).name.startswith(("requirements", "constraints")) \
                or path.endswith((".lock", ".pth")):
            missing.add(path + ":SHARED_COLLECTION_OR_ENVIRONMENT")
        if path in REVIEWED_NODE_CONTROL_FILES:
            reasons.add("REVIEWED_NODE_TEST_STEP_REQUIRED")
            related.add(path)
        elif path.startswith(".github/") and path not in extra_controls:
            missing.add(path + ":UNREVIEWED_CI_CONTROL")
        if path.startswith("tests/test_") and path.endswith(".py"):
            if path not in registered:
                missing.add(path + ":TEST_REGISTRATION_REQUIRED")
                if (root / path).is_file():
                    selected_tests.add(path)
            elif path in group_tests:
                selected_tests.add(path)
        elif path.startswith("src/ai_commerce/") and path.endswith(".py") \
                and path not in related and path not in extra_controls:
            missing.add(path + ":SOURCE_OWNERSHIP_REQUIRED")
        elif path.startswith("contracts/") and path not in related:
            missing.add(path + ":CONTRACT_CONSUMER_REQUIRED")
    pending = current_tests - registered
    changed_test_paths = {p for p in changed if p.startswith("tests/test_")}
    warnings = {
        p + ":UNRELATED_UNMAPPED_TEST" for p in pending
        if p not in changed_test_paths
    }
    if deferred:
        warnings.add(f"DEFERRED_TRANSITIVE_IMPORT_PATHS:{len(deferred)}")
    if export_additions:
        warnings.add(f"ADDITIVE_PACKAGE_EXPORTS:{len(export_additions)}")
    previous = set(previous_tests)
    for path in changed_test_paths & previous:
        if path not in registered:
            missing.add(path + ":EXISTING_TEST_OWNER_REQUIRED")
    # Unrelated import uncertainty is never a repository-global veto.
    involved = uncertain & (set(changed) | affected | related)
    if involved:
        missing.update(p + ":UNRESOLVED_IMPORT" for p in involved)
    for path in sorted(selected_tests):
        p = root / path
        if not p.is_file() or p.is_symlink():
            missing.add(path + ":REQUIRED_TEST_MISSING_OR_UNSAFE")
    if missing:
        mode = "HOLD_COVERAGE" if any(s.endswith((":UNRESOLVED_IMPORT", ":SHARED_COLLECTION_OR_ENVIRONMENT"))
                                          for s in missing) else "HOLD_MAPPING"
        return decision(mode, selected_tests, selected_groups, reasons, missing, warnings, affected)
    if not selected_tests:
        if all(p in REVIEWED_NODE_CONTROL_FILES or p.startswith(("docs/", ".github/ISSUE_TEMPLATE/"))
               or p.endswith(".md") for p in changed):
            reason = "REVIEWED_NODE_TEST_STEP_REQUIRED" if any(
                p in REVIEWED_NODE_CONTROL_FILES for p in changed) else "REVIEWED_DOCUMENT_ONLY"
            return decision("NO_PYTEST_APPLICABLE", reasons=(reason,),
                            warnings=warnings, affected=affected)
        return decision("HOLD_MAPPING", reasons=("NO_RELEVANT_TEST_PROOF",),
                        missing=tuple(p + ":UNMAPPED" for p in changed), warnings=warnings, affected=affected)
    if all(t.startswith("tests/") or t.startswith("src/ai_commerce/") for t in selected_tests):
        return decision("AFFECTED" if len(selected_groups) > 1 else "TARGETED",
                        selected_tests, selected_groups, reasons or ("SCOPED_CONSUMER_CLOSURE",),
                        warnings=warnings, affected=affected)
    return decision("HOLD_MAPPING", reasons=("UNSUPPORTED_TEST_PATH",),
                    missing=tuple(sorted(selected_tests)), warnings=warnings, affected=affected)




def validate_component_onboarding_manifest(
    data: object, *, manifest_path: str, changed_paths: Sequence[str],
    base_paths: Sequence[str], existing_groups: Sequence,
    allowed_paths: Sequence[str], root: Path,
) -> dict:
    """V2.2 foundation: DATA-ONLY new-owner admission, not test execution authority.

    Every newly owned source/test and its manifest must be added inside the
    signed EF02 allowed_paths. An existing consumer can be referenced but
    NEVER re-owned. No argv, import, glob, env or executable value is accepted.
    CI/merge must independently replay these checks against an immutable base.
    """
    import hashlib
    import json
    import re

    fields = {"schema_version", "component", "sources", "tests", "acs",
              "consumers", "contracts"}
    if type(data) is not dict or set(data) != fields:
        raise ValueError("ONBOARD_MANIFEST_SHAPE")
    if data["schema_version"] != "MT01ComponentOwner.v1":
        raise ValueError("ONBOARD_SCHEMA_VERSION")
    name = data["component"]
    if type(name) is not str or not re.fullmatch(r"[a-z][a-z0-9_-]{1,63}", name):
        raise ValueError("ONBOARD_COMPONENT_ID")
    if manifest_path != f"work_items/mt01-components/{name}.json":
        raise ValueError("ONBOARD_MANIFEST_LOCATION")
    existing_names = {g.name for g in existing_groups}
    if name in existing_names:
        raise ValueError("ONBOARD_COMPONENT_ALREADY_OWNED")
    changed, base, allowed = map(set, (changed_paths, base_paths, allowed_paths))
    def in_scope(path: str) -> bool:
        # Match the already-authorized EF01 directory-prefix semantics, not
        # an Issue-supplied glob. Every path must also pass its family guard.
        return any(path == prefix or path.startswith(prefix.rstrip("/") + "/")
                   for prefix in allowed)
    if manifest_path not in changed or manifest_path in base or not in_scope(manifest_path):
        raise ValueError("ONBOARD_MANIFEST_NOT_NEW_AND_AUTHORIZED")
    if len(changed) != len(set(changed_paths)) or len(allowed) != len(allowed_paths):
        raise ValueError("ONBOARD_DUPLICATE_PATH")
    if not all(in_scope(path) for path in changed):
        raise ValueError("ONBOARD_CHANGED_OUT_OF_SCOPE")

    items = {}
    for key in ("sources", "tests", "acs", "consumers", "contracts"):
        values = data[key]
        minimum = 1 if key in {"sources", "tests", "acs"} else 0
        if (type(values) is not list or not minimum <= len(values) <= 40
                or any(type(v) is not str or not v or len(v) > 240 for v in values)
                or len(values) != len(set(values))):
            raise ValueError("ONBOARD_INVALID_" + key.upper())
        items[key] = tuple(values)
    sources, tests, acs = (items[key] for key in ("sources", "tests", "acs"))
    consumers, contracts = items["consumers"], items["contracts"]
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", ac) for ac in acs):
        raise ValueError("ONBOARD_INVALID_AC")
    for path in (*sources, *tests, *consumers, *contracts):
        if not _valid(path):
            raise ValueError("ONBOARD_UNSAFE_PATH")
    if any(not (p.startswith("src/ai_commerce/") and p.endswith(".py")
                and not p.startswith(("src/ai_commerce/engineering/",
                                      "src/ai_commerce/remote/"))) for p in sources):
        raise ValueError("ONBOARD_UNSAFE_SOURCE_FAMILY")
    if any(not re.fullmatch(r"tests/test_[A-Za-z0-9_]+\.py", p) for p in tests):
        raise ValueError("ONBOARD_UNSAFE_TEST_FAMILY")
    if any(not p.startswith("contracts/") or not p.endswith(".schema.json")
           for p in contracts):
        raise ValueError("ONBOARD_UNSAFE_CONTRACT_FAMILY")
    if any(not p.startswith("src/ai_commerce/") or not p.endswith(".py")
           for p in consumers):
        raise ValueError("ONBOARD_UNSAFE_CONSUMER_FAMILY")
    existing_owned = set()
    existing_tests = set()
    existing_acs = set()
    for group in existing_groups:
        existing_owned.update((*group.paths, *group.tests, *group.consumers, *group.contracts))
        existing_tests.update(group.tests)
        existing_acs.update(group.acs)
    fresh = set(sources) | set(tests)
    if fresh & (existing_owned | base) or not fresh <= changed or not all(in_scope(p) for p in fresh):
        raise ValueError("ONBOARD_REOWN_OR_NOT_ADDED")
    if set(tests) & existing_tests:
        raise ValueError("ONBOARD_EXISTING_TEST")
    if set(acs) & existing_acs:
        raise ValueError("ONBOARD_DUPLICATE_AC")
    if any(p not in existing_owned and p not in sources for p in consumers):
        raise ValueError("ONBOARD_CONSUMER_UNPROVEN")
    if any(p not in existing_owned and (p not in changed or p in base or not in_scope(p))
           for p in contracts):
        raise ValueError("ONBOARD_CONTRACT_UNPROVEN")
    root = root.resolve()
    for path in (manifest_path, *fresh, *contracts):
        target = root / path
        if (not target.is_file() or target.is_symlink()
                or root not in target.resolve().parents):
            raise ValueError("ONBOARD_FILE_MISSING_OR_LINK")
        ancestor = target.parent
        while ancestor != root:
            if ancestor.is_symlink():
                raise ValueError("ONBOARD_UNSAFE_PARENT_LINK")
            ancestor = ancestor.parent
    try:
        payload = (root / manifest_path).read_bytes()
        observed = json.loads(payload.decode("utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError("ONBOARD_MANIFEST_BYTES_UNPROVEN") from exc
    if observed != data:
        raise ValueError("ONBOARD_MANIFEST_BYTES_MISMATCH")
    return {
        "name": name, "manifest_path": manifest_path,
        "manifest_sha256": hashlib.sha256(payload).hexdigest(),
        "paths": sources, "tests": tests, "acs": acs,
        "consumers": consumers, "contracts": contracts,
        "status": "VALIDATED_DATA_ONLY_NOT_VERIFICATION_PASS",
    }



def verified_onboarding_binding(
    *, workspace: Path, binding: dict, changed_paths: Sequence[str],
    allowed_paths: Sequence[str], base_sha: str, registered_profiles: dict,
    expected_group: str | None = None,
) -> bool:
    """Independently rebuild the one candidate-generated test argv in trusted code.

    The EF02 worker invokes this after EF01 exits, not on self-reported PASS
    alone. All existing group commands remain byte-identical to the registry.
    """
    import hashlib
    import json
    import subprocess
    from .minimum_test import TestGroup, approved_groups

    try:
        capability = registered_profiles.get("mt01-component-onboarding")
        if (not isinstance(capability, list) or len(capability) < 5
                or capability[:3] not in (["python", "-m", "pytest"], ["py", "-m", "pytest"])
                or capability[-2:] != ["-n", "12"]
                or binding.get("registered_profile") != "mt01-component-onboarding"
                or binding.get("onboarding_data_only") is not True
                or binding.get("base_sha") != base_sha):
            return False
        if (not changed_paths or not allowed_paths
                or not all(any(p == prefix or p.startswith(prefix.rstrip("/") + "/")
                               for prefix in allowed_paths)
                           for p in changed_paths)):
            return False
        path = binding["onboarding_manifest_path"]
        if (not isinstance(path, str)
                or not path.startswith("work_items/mt01-components/")
                or not path.endswith(".json")):
            return False
        original = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "-z", base_sha],
            cwd=workspace, capture_output=True, check=False, timeout=30)
        if original.returncode:
            return False
        base_paths = [x.decode("utf-8") for x in original.stdout.split(bytes([0])) if x]
        old_groups = approved_groups()
        baseline_records = load_baseline_component_owner_records(
            root=workspace, base_sha=base_sha, existing_groups=old_groups)
        baseline_by_path = {item["manifest_path"]: item for item in baseline_records}
        baseline_groups = tuple(item["group"] for item in baseline_records)
        # Replay the SAME post-executor owner graph used by the trusted MT-01
        # planner, even when verifying a previously committed owner. Otherwise
        # an A17.2 binding produced alongside a newly onboarded A17.3 owner
        # fails its selected_impact_tests comparison on the same tested bytes.
        # The candidate manifest remains data-only, independently validated
        # against the immutable base and Human-authorized changed paths.
        changed_manifests = sorted(p for p in changed_paths
                                   if p.startswith("work_items/mt01-components/"))
        new_manifests = [p for p in changed_manifests if p.endswith(".json")]
        if len(changed_manifests) > 1 or len(new_manifests) != len(changed_manifests):
            return False
        new_groups = candidate_onboarding_groups(
            root=workspace, changed_paths=changed_paths,
            base_paths=base_paths, existing_groups=(*old_groups, *baseline_groups),
            allowed_paths=allowed_paths)
        if path in baseline_by_path:
            if path in changed_paths:
                return False
            record = baseline_by_path[path]
            group = record["group"]
            digest = record["manifest_sha256"]
        else:
            if new_manifests != [path] or len(new_groups) != 1:
                return False
            group = new_groups[0]
            candidate = json.loads((workspace / path).read_text(encoding="utf-8"))
            admission = validate_component_onboarding_manifest(
                candidate, manifest_path=path,
                changed_paths=changed_paths, base_paths=base_paths,
                existing_groups=(*old_groups, *baseline_groups),
                allowed_paths=allowed_paths, root=workspace)
            digest = admission["manifest_sha256"]
        if binding.get("onboarding_manifest_sha256") != digest:
            return False
        if expected_group is not None and expected_group != group.name:
            return False
        root = workspace.resolve()
        candidate_hashes = binding.get("candidate_files")
        if not isinstance(candidate_hashes, dict):
            return False
        for member in (*group.paths, *group.tests):
            target = root / member
            if (not target.is_file() or target.is_symlink()
                    or root not in target.resolve().parents):
                return False
            ancestor = target.parent
            while ancestor != root:
                if ancestor.is_symlink():
                    return False
                ancestor = ancestor.parent
            if candidate_hashes.get(member) != hashlib.sha256(target.read_bytes()).hexdigest():
                return False
        groups = (*old_groups, *baseline_groups, *new_groups)
        plan = select_impact(
            root=workspace, changed_paths=changed_paths, groups=groups,
            base_sha=base_sha)
        if not plan.runnable or group.name not in plan.selected_groups:
            return False
        if binding.get("mapping") != group.mapping():
            return False
        if binding.get("selected_impact_tests") != list(plan.selected_tests):
            return False
        return binding.get("argv") == [
            "python", "-m", "pytest", *group.tests, "-q", "-n", "12"]
    except (OSError, ValueError, TypeError, UnicodeError, KeyError,
            subprocess.TimeoutExpired):
        return False


def candidate_onboarding_groups(
    *, root: Path, changed_paths: Sequence[str], base_paths: Sequence[str],
    existing_groups: Sequence, allowed_paths: Sequence[str],
) -> tuple:
    """Construct CI's finite new-owner map from changed manifest data, not code.

    GitHub merge gate independently revalidates source blobs and obligations;
    this helper does not approve a merge or any on-host EF02 action.
    """
    import json
    from .minimum_test import TestGroup

    paths = sorted(p for p in changed_paths if
                   p.startswith("work_items/mt01-components/") and p.endswith(".json"))
    if len(paths) > 8:
        raise ValueError("ONBOARD_TOO_MANY_MANIFESTS")
    results = []
    groups = tuple(existing_groups)
    for path in paths:
        item = json.loads((root / path).read_text(encoding="utf-8"))
        checked = validate_component_onboarding_manifest(
            item, manifest_path=path, changed_paths=changed_paths,
            base_paths=base_paths, existing_groups=groups,
            allowed_paths=allowed_paths, root=root)
        group = TestGroup(
            checked["name"], checked["tests"], checked["acs"], checked["paths"],
            checked["consumers"], (*checked["contracts"], path))
        groups = (*groups, group)
        results.append(group)
    return tuple(results)



def _trusted_baseline_manifest_dependency_order(paths, read_raw):
    """Order committed owner manifests by source/consumer dependencies.

    Independent manifests stay lexically ordered. If a consumer belongs to a
    later named manifest, read that owner FIRST. Never bypass validation:
    duplicate owners, malformed dependency data and cycles all stop admission.
    Manifest bytes come only from the immutable base Git tree.
    """
    import json
    owner_by_source = {}
    consumer_paths = {}
    for path in paths:
        raw = read_raw(path)
        if len(raw) > 32768:
            raise ValueError("ONBOARD_BASELINE_MANIFEST_TOO_LARGE")
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeError) as exc:
            raise ValueError("ONBOARD_BASELINE_MANIFEST_INVALID") from exc
        if (type(data) is not dict or
                type(data.get("sources")) is not list or
                type(data.get("consumers")) is not list or
                any(type(s) is not str for s in data["sources"]) or
                any(type(s) is not str for s in data["consumers"])):
            raise ValueError("ONBOARD_BASELINE_DEPENDENCY_SHAPE")
        for source in data["sources"]:
            if source in owner_by_source:
                raise ValueError("ONBOARD_BASELINE_DUPLICATE_SOURCE_OWNER")
            owner_by_source[source] = path
        consumer_paths[path] = data["consumers"]
    dependencies = {
        path: {
            owner_by_source[c] for c in consumer_paths[path]
            if c in owner_by_source and owner_by_source[c] != path
        } for path in paths
    }
    pending = set(paths)
    ordered = []
    while pending:
        ready = sorted(p for p in pending if not (dependencies[p] & pending))
        if not ready:
            raise ValueError("ONBOARD_BASELINE_DEPENDENCY_CYCLE")
        chosen = ready[0]
        ordered.append(chosen)
        pending.remove(chosen)
    return tuple(ordered)


def load_baseline_component_owner_records(
    *, root: Path, base_sha: str, existing_groups: Sequence,
) -> tuple[dict, ...]:
    """Load persisted reviewed owners ONLY from immutable Git base, never
    newly supplied candidate manifest declarations.

    A component's first PR must pass protected manifest admission. In later
    PRs its committed owner remains available for scoped tests without a
    second preregistration PR or mutable Python registry modification.
    """
    import json
    import re
    import subprocess
    from .minimum_test import TestGroup

    root = root.resolve()
    if not (root / ".git").exists():
        return ()
    if type(base_sha) is not str or not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        raise ValueError("ONBOARD_BASE_SHA_UNPROVEN")
    def git(*argv: str, stdin: bytes | None = None) -> bytes:
        try:
            process = subprocess.run(["git", *argv], cwd=root, timeout=30,
                                     check=False, capture_output=True, input=stdin)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("ONBOARD_BASE_TREE_UNAVAILABLE") from exc
        if process.returncode:
            raise ValueError("ONBOARD_BASE_TREE_UNAVAILABLE")
        return process.stdout
    # Resolve each immutable blob and its size in one tree walk, then read
    # the bounded manifest set in one Git process. No cache survives this call.
    base_paths = set()
    manifest_blobs = {}
    for entry in git("ls-tree", "-r", "-l", "-z", base_sha).split(bytes([0])):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        _, kind, oid, size = metadata.split()
        path = name.decode("utf-8")
        base_paths.add(path)
        if not path.startswith("work_items/mt01-components/"):
            continue
        if len(manifest_blobs) >= 256:
            raise ValueError("ONBOARD_BASELINE_OWNER_LIMIT")
        if kind != b"blob" or not re.fullmatch(rb"[0-9a-f]{40}", oid) or not size.isdigit():
            raise ValueError("ONBOARD_BASE_TREE_UNAVAILABLE")
        if int(size) > 32768:
            raise ValueError("ONBOARD_BASELINE_MANIFEST_TOO_LARGE")
        manifest_blobs[path] = (oid, int(size))
    paths = sorted(manifest_blobs)
    raw_by_path = {}
    if paths:
        payload = git("cat-file", "--batch", stdin=b"".join(
            manifest_blobs[path][0] + b"\n" for path in paths))
        cursor = 0
        for path in paths:
            oid, size = manifest_blobs[path]
            header = oid + b" blob " + str(size).encode("ascii") + b"\n"
            if not payload.startswith(header, cursor):
                raise ValueError("ONBOARD_BASE_TREE_UNAVAILABLE")
            start = cursor + len(header)
            end = start + size
            if payload[end:end + 1] != b"\n":
                raise ValueError("ONBOARD_BASE_TREE_UNAVAILABLE")
            raw_by_path[path] = payload[start:end]
            cursor = end + 1
        if cursor != len(payload):
            raise ValueError("ONBOARD_BASE_TREE_UNAVAILABLE")
    manifests = _trusted_baseline_manifest_dependency_order(paths, raw_by_path.__getitem__)
    accepted = []
    groups = tuple(existing_groups)
    for path in manifests:
        if not path.endswith(".json"):
            raise ValueError("ONBOARD_BASELINE_UNKNOWN_OWNER_FILE")
        raw = raw_by_path[path]
        target = root / path
        if (not target.is_file() or target.is_symlink()
                or root not in target.resolve().parents):
            raise ValueError("ONBOARD_BASELINE_MANIFEST_MISSING")
        ancestor = target.parent
        while ancestor != root:
            if ancestor.is_symlink():
                raise ValueError("ONBOARD_UNSAFE_PARENT_LINK")
            ancestor = ancestor.parent
        actual = target.read_bytes()
        if raw != actual:
            raise ValueError("ONBOARD_BASELINE_MANIFEST_DRIFT")
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeError) as exc:
            raise ValueError("ONBOARD_BASELINE_MANIFEST_INVALID") from exc
        expected_keys = {"schema_version", "component", "sources", "tests",
                         "acs", "consumers", "contracts"}
        if (type(data) is not dict or set(data) != expected_keys
                or any(type(data[k]) is not list
                       for k in ("sources", "tests", "acs", "consumers", "contracts"))):
            raise ValueError("ONBOARD_BASELINE_MANIFEST_SHAPE")
        owned = (path, *data["sources"], *data["tests"], *data["contracts"])
        if not set(owned) <= base_paths:
            raise ValueError("ONBOARD_BASELINE_OWNER_FILES_NOT_COMMITTED")
        # Reuse the same strict data parser on a synthetic *baseline*
        # registration review. No candidate-changed path is introduced.
        checked = validate_component_onboarding_manifest(
            data, manifest_path=path, changed_paths=owned,
            base_paths=tuple(p for g in groups for p in
                             (*g.paths, *g.tests, *g.consumers, *g.contracts)),
            existing_groups=groups, allowed_paths=owned, root=root)
        group = TestGroup(
            checked["name"], checked["tests"], checked["acs"],
            checked["paths"], checked["consumers"],
            (*checked["contracts"], path))
        accepted.append({"group": group, "manifest_path": path,
                         "manifest_sha256": checked["manifest_sha256"]})
        groups = (*groups, group)
    return tuple(accepted)


def canonical_registered_profile(
    profiles: dict[str, list[str]], expected: Sequence[str], *,
    group_name: str, onboarding: bool,
) -> str | None:
    """Select the *name* of an authorized command, not just matching argv.

    Onboarding is a reserved, separately attested capability. Its argv may
    coincide with an ordinary test group's registered command; lexical order
    must never turn a normal MT-01 group into an onboarding claim.
    Ambiguous non-onboarding aliases without a matching owner name fail closed.
    """
    if onboarding:
        # The registered onboarding entry is a capability, NOT the runtime
        # command for the candidate's validated manifest. The separate EF02
        # verified_onboarding_binding check reconstructs dynamic argv.
        return "mt01-component-onboarding" if "mt01-component-onboarding" in profiles else None
    names = sorted(name for name, command in profiles.items()
                   if name != "mt01-component-onboarding" and list(command) == list(expected))
    preferred = f"mt01-{group_name}-tests"
    if preferred in names:
        return preferred
    return names[0] if len(names) == 1 else None


def registered_action_plan(
    *, repo: Path, base_sha: str, base_files, candidate_files,
    changed_paths: Sequence[str], required_acs: Sequence[str], fallback_argv,
    groups: Sequence, registered_profiles: dict | None, aggregate_sources=(), env=None,
    allowed_paths: Sequence[str] = (),
) -> dict:
    """Translate V2 selected impact to the existing immutable EF01/EF02 evidence contract.

    No new Issue-controlled argv and no broad implicit fallback. Invalid mapping
    produces an UNPROVEN group, causing the trusted runner to stop with a
    verifiable nonzero status, not a silently successful verification.
    """
    import shutil
    import sys
    from .minimum_test import TestGroup, canonical, digest
    import json

    # A fixed ingress profile is a permission to ATTEMPT onboarding, never an
    # authority to use candidate-supplied shell/pytest argv. Load one manifest
    # as data AFTER Codex edits; verify it against the immutable base and the
    # Human-approved allowed_paths. The trusted planner constructs test argv.
    profiles = registered_profiles or {}
    onboarding = (
        profiles.get("mt01-component-onboarding") == list(fallback_argv)
        and bool(allowed_paths)
    )
    admission, onboarding_error, baseline_error = None, None, None
    persisted_records = ()
    if (repo / ".git").exists():
        try:
            persisted_records = load_baseline_component_owner_records(
                root=repo, base_sha=base_sha, existing_groups=groups)
        except (ValueError, OSError, UnicodeError, TypeError) as exc:
            baseline_error = "ONBOARD_INVALID_BASELINE:" + str(exc)[:128]
    persisted_by_name = {item["group"].name: item for item in persisted_records}
    if persisted_records:
        groups = (*groups, *(item["group"] for item in persisted_records))
    changed_manifests = [p for p in changed_paths
                         if p.startswith("work_items/mt01-components/")]
    if onboarding:
        candidates = sorted(p for p in changed_manifests if p.endswith(".json"))
        if len(candidates) != 1 or len(changed_manifests) != 1:
            if changed_manifests or not persisted_records:
                onboarding_error = "ONBOARD_EXACTLY_ONE_NEW_MANIFEST_REQUIRED"
        else:
            try:
                data = json.loads((repo / candidates[0]).read_text(encoding="utf-8"))
                admission = validate_component_onboarding_manifest(
                    data, manifest_path=candidates[0], changed_paths=changed_paths,
                    base_paths=tuple(base_files), existing_groups=groups,
                    allowed_paths=allowed_paths, root=repo)
            except (ValueError, OSError, UnicodeError, TypeError) as exc:
                onboarding_error = "ONBOARD_INVALID_MANIFEST:" + str(exc)[:128]
        if admission is not None:
            groups = (*groups, TestGroup(
                admission["name"], admission["tests"], admission["acs"],
                admission["paths"], admission["consumers"],
                (*admission["contracts"], admission["manifest_path"])))
    elif changed_manifests:
        onboarding_error = "ONBOARD_EXPLICIT_INGRESS_REQUIRED"
    impact = select_impact(
        root=repo, changed_paths=changed_paths, groups=groups,
        base_sha=base_sha,
    )
    by_name = {g.name: g for g in groups}
    entries = []
    # Keep impact.missing_mapping separate from planner-level coverage holds
    # so unmapped sources/tests preserve their canonical HOLD_MAPPING mode.
    extra_problems: list[str] = []
    if baseline_error:
        extra_problems.append(baseline_error)
    if onboarding_error:
        extra_problems.append(onboarding_error)
    if admission is not None and aggregate_sources:
        # A candidate manifest can prove one new owner, but it cannot
        # silently inherit sibling verification from a different tree.
        extra_problems.append("ONBOARD_AGGREGATE_NEEDS_INDEPENDENT_FANIN_PROOF")
    known_acs = {ac for group in groups for ac in group.acs}
    # A globally known AC is NOT verified unless its owning group is selected.
    # Do not expand silently: an unrelated action requirement needs a new
    # explicit impact plan or a precise HOLD_COVERAGE witness.
    selected_acs = {ac for name in impact.selected_groups for ac in by_name[name].acs}
    required = set(required_acs)
    unknown_acs = sorted(required - known_acs)
    unselected_acs = sorted((required & known_acs) - selected_acs)
    manifest_selected = (
        admission is not None
        or bool(set(impact.selected_groups) & persisted_by_name.keys())
    )
    # A previously unregistered AC is a product-review question for static
    # components only; data-only manifest owners cannot waive unexpected ACs.
    pending_brain_acs = [] if manifest_selected else list(unknown_acs)
    if unknown_acs and manifest_selected:
        extra_problems.extend("ONBOARD_UNKNOWN_AC:" + ac for ac in unknown_acs)
    if unselected_acs:
        extra_problems.extend("AC_REQUIRED_GROUP_NOT_SELECTED:" + ac for ac in unselected_acs)
    select_parallel = list(fallback_argv[-2:]) == ["-n", "12"]
    for name in impact.selected_groups:
        group = by_name[name]
        expected = ["python", "-m", "pytest", *group.tests, "-q"]
        if select_parallel:
            expected.extend(["-n", "12"])
        manifest_owner = bool((admission is not None and name == admission["name"])
                              or name in persisted_by_name)
        verified_owner = (admission if admission is not None and name == admission["name"]
                          else persisted_by_name.get(name))
        if manifest_owner and not select_parallel:
            extra_problems.append(name + ":SERIAL_MANIFEST_OWNER_PROFILE_UNPROVEN")
        matched = canonical_registered_profile(
            profiles, expected, group_name=name, onboarding=manifest_owner)
        if matched is None:
            extra_problems.append(name + ":REGISTERED_PROFILE_REQUIRED")
        capability = profiles.get("mt01-component-onboarding")
        if manifest_owner and (
            not isinstance(capability, list) or len(capability) < 5
            or capability[:3] not in (["python", "-m", "pytest"], ["py", "-m", "pytest"])
            or capability[-2:] != ["-n", "12"]
        ):
            if name + ":REGISTERED_PROFILE_REQUIRED" not in extra_problems:
                extra_problems.append(name + ":ONBOARD_CAPABILITY_INVALID")
            matched = None
        # The only dynamic command is generated from a VALIDATED bounded
        # manifest; all original components still use exact registry argv.
        argv = expected if manifest_owner else list(profiles[matched]) if matched is not None else list(fallback_argv)
        executable = shutil.which(argv[0]) if argv else None
        paths = (set(group.tests) | set(group.paths) | set(group.consumers) |
                 set(group.contracts) | (set(changed_paths) & set(impact.affected_paths)))
        if manifest_owner:
            # Nonexecutable review documents and work-item records are still
            # changed candidate bytes: include them in immutable evidence so
            # EF02's all-changed-files coverage check cannot be bypassed.
            reviewed_auxiliary = {p for p in changed_paths
                if any(p == prefix or p.startswith(prefix.rstrip("/") + "/")
                       for prefix in allowed_paths)
                and ((p.startswith("docs/engineering/") and p.endswith(".md"))
                     or (p.startswith("work_items/") and p.endswith(".json")))}
            paths.update(reviewed_auxiliary)
        if aggregate_sources:
            # Current composed-source hashes are required by aggregate receipt verification.
            paths.update(candidate_files)
        files = sorted(paths)
        binding = {
            "version": 2, "base_sha": base_sha,
            "aggregate_sources": list(aggregate_sources),
            "workspace": str(repo.resolve()),
            "base_files": {p: base_files.get(p) for p in files},
            "candidate_files": {p: candidate_files.get(p) for p in files},
            "argv": argv, "mapping": group.mapping(), "environment": env or {},
            "executable_sha256": digest(Path(executable).read_bytes()) if executable else None,
            "environment_proven": bool(executable and Path(executable).resolve() == Path(sys.executable).resolve()),
            "registered_profile": matched,
            "selected_impact_tests": list(impact.selected_tests),
            **({"onboarding_manifest_path": verified_owner["manifest_path"],
                "onboarding_manifest_sha256": verified_owner["manifest_sha256"],
                "onboarding_data_only": True} if manifest_owner else {}),
        }
        executable_scope = bool(impact.runnable and matched and not impact.missing_mapping and not extra_problems)
        entries.append({
            "group": name, "state": "EXECUTE" if executable_scope else "UNPROVEN",
            "execute": executable_scope, "acs": list(group.acs),
            "binding": __import__("json").loads(canonical(binding)),
            "selected_profile": matched,
            "test_files_count": len(group.tests),
            "explanation": ["MT01_V21_SCOPED_ACTUAL_CHANGED_PATHS"] if executable_scope else
                           ["MT01_V21_HOLD_MISSING_VERIFICATION_PROOF"],
        })
    problems = [*impact.missing_mapping, *extra_problems]
    if problems:
        # No partial green subset when a mandatory AC or profile is unproven.
        # The whole action is HOLD, not a sequence of successful groups plus
        # a late warning. Avoid running expensive incomplete pytest groups.
        for entry in entries:
            entry["state"] = "UNPROVEN"
            entry["execute"] = False
            entry["explanation"] = sorted(set(entry["explanation"]) |
                                          {"MT01_V21_COVERAGE_HOLD"})
    if not entries or problems:
        # One explicit refusal record at the end; no all-tests substitution.
        entries.append({
            "group": "v21-coverage-hold", "state": "UNPROVEN", "execute": False,
            "acs": [], "selected_profile": None, "test_files_count": 0,
            "explanation": list(problems or ["NO_SCOPED_VERIFICATION_GROUP"]),
            "binding": {
                "version": 2, "base_sha": base_sha, "aggregate_sources": list(aggregate_sources),
                "workspace": str(repo.resolve()), "base_files": {}, "candidate_files": {},
                "argv": list(fallback_argv), "mapping": {
                    "tests": [], "acs": [], "paths": [], "consumers": [], "contracts": []},
                "environment": env or {}, "executable_sha256": None,
                "environment_proven": False, "registered_profile": None,
                "selected_impact_tests": list(impact.selected_tests),
            },
        })
    impact_receipt = impact.as_dict()
    if extra_problems:
        if impact_receipt["mode"] != "HOLD_PROOF":
            impact_receipt["mode"] = "HOLD_COVERAGE"
        impact_receipt["missing_mapping"] = sorted(
            set(impact_receipt["missing_mapping"]) | set(extra_problems))
    return {
        "kind": "AI_COMMERCE_MT01_PLAN", "version": 2,
        "required_acs": sorted(set(required_acs)),
        "changed_paths": sorted(set(changed_paths)),
        "affected_paths": list(impact.affected_paths),
        "unknown_acs": unknown_acs,
        "pending_brain_acs": pending_brain_acs,
        "ac_adoption_state": "PENDING_BRAIN_REVIEW" if pending_brain_acs else "REGISTERED",
        "unknown_tests": [p for p in impact.missing_mapping if "TEST" in p],
        "unknown_consumers": [p for p in impact.missing_mapping if "SOURCE" in p or "IMPORT" in p],
        "reason_codes": list(impact.reason_codes) + list(problems) +
                        ["AC_PENDING_BRAIN_REVIEW:" + ac for ac in pending_brain_acs],
        "unsupported_paths": [],
        "consumer_map": {g.name: g.mapping() for g in groups if g.name in impact.selected_groups},
        "selected_groups": list(impact.selected_groups),
        "selected_profiles": [e["selected_profile"] for e in entries if e["selected_profile"]],
        "fallback_profile": None, "fallback_argv": list(fallback_argv),
        "narrow_execution_observed": False, "fallback": False,
        "aggregate_sources": list(aggregate_sources), "groups": entries,
        "impact_v21": impact_receipt,
    }
