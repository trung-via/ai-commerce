"""MT-01 V2.1 adversarial selection contract. No model, network or host effects."""
from pathlib import Path
from ai_commerce.engineering.minimum_test import TestGroup, file_hashes
from ai_commerce.engineering.impact_v21 import registered_action_plan

from ai_commerce.engineering.impact_v21 import select_impact


def mk(repo: Path, path: str, data: str = "# test\n"):
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(data, encoding="utf-8")
    return f


def group(name, tests, paths, consumers=(), contracts=()):
    return TestGroup(name, tuple(tests), ("MT01.test",), tuple(paths),
                     tuple(consumers), tuple(contracts))


def fixture(tmp_path):
    a12 = "tests/test_a12_identity.py"
    a14 = "tests/test_a14_attribution.py"
    mk(tmp_path, "src/ai_commerce/product/identity.py")
    mk(tmp_path, "src/ai_commerce/affiliate_attribution/evidence.py")
    mk(tmp_path, a12, "from ai_commerce.product import identity\n")
    mk(tmp_path, a14)
    groups = (
        group("a12", (a12,), ("src/ai_commerce/product/identity.py",)),
        group("a14", (a14,), ("src/ai_commerce/affiliate_attribution/evidence.py",)),
    )
    return groups, a12, a14


def test_a12_narrow_unaffected_by_unrelated_new_e04_test(tmp_path):
    groups, a12, a14 = fixture(tmp_path)
    clean = select_impact(root=tmp_path, groups=groups,
                          changed_paths=["src/ai_commerce/product/identity.py"])
    assert clean.runnable and clean.selected_tests == (a12,)
    mk(tmp_path, "tests/test_a14_e04.py")
    polluted = select_impact(root=tmp_path, groups=groups,
                             changed_paths=["src/ai_commerce/product/identity.py"])
    assert polluted.mode == clean.mode
    assert polluted.selected_tests == clean.selected_tests
    assert "tests/test_a14_e04.py:UNRELATED_UNMAPPED_TEST" in polluted.inventory_warnings


def test_established_component_test_only_does_not_expand_legacy_source_consumers(tmp_path):
    fresh = "src/ai_commerce/fresh/service.py"
    prior = "src/ai_commerce/prior/service.py"
    fresh_test = "tests/test_fresh.py"
    prior_test = "tests/test_prior.py"
    manifest = "work_items/mt01-components/fresh.json"
    for path in (fresh, prior, fresh_test, prior_test, manifest):
        mk(tmp_path, path)
    groups = (
        group("fresh", (fresh_test,), (fresh,), (prior,), (manifest,)),
        group("prior", (prior_test,), (prior,)),
    )
    plan = select_impact(root=tmp_path, groups=groups, changed_paths=(fresh_test,))
    assert plan.runnable and plan.selected_tests == (fresh_test,)
    assert "ONBOARD_CONSUMER_OWNER_CLOSURE" not in plan.reason_codes
    for changed in (fresh, manifest):
        plan = select_impact(root=tmp_path, groups=groups, changed_paths=(changed,))
        assert plan.runnable and plan.selected_tests == (fresh_test, prior_test)
        assert "ONBOARD_CONSUMER_OWNER_CLOSURE" in plan.reason_codes
    # Real dependency on a changed test helper is still selected, even though
    # the declared production interface did not change.
    mk(tmp_path, prior_test, "from test_fresh import helper\n")
    plan = select_impact(root=tmp_path, groups=groups, changed_paths=(fresh_test,))
    assert plan.runnable and plan.selected_tests == (fresh_test, prior_test)


def test_indirect_test_harness_import_does_not_fan_out(tmp_path):
    """A03 R2: a CLI test for another product must not select its whole suite."""
    v2 = "src/ai_commerce/creative/v2.py"
    init = "src/ai_commerce/creative/__init__.py"
    cli = "src/ai_commerce/cli.py"
    ui = "src/ai_commerce/ui/workflow.py"
    product_test = "tests/test_product_cli.py"
    mk(tmp_path, v2, "def new_export(): return 1\n")
    mk(tmp_path, init, "from .v2 import new_export\n")
    mk(tmp_path, cli, "from ai_commerce.creative import new_export\n")
    mk(tmp_path, ui, "from ai_commerce.cli import main\n")
    mk(tmp_path, "tests/test_creative.py")
    mk(tmp_path, "tests/test_cli.py")
    mk(tmp_path, product_test, "from ai_commerce.ui.workflow import main\n")
    groups = (
        group("creative", ("tests/test_creative.py",), (v2, init)),
        group("cli", ("tests/test_cli.py",), (cli,)),
        group("product", (product_test,), ("src/ai_commerce/product/demo.py",)),
    )
    impact = select_impact(root=tmp_path, changed_paths=(v2, init), groups=groups)
    assert impact.mode == "AFFECTED"
    assert impact.selected_groups == ("cli", "creative")
    assert product_test not in impact.selected_tests
    assert "DEFERRED_TRANSITIVE_IMPORT_PATHS:1" in impact.inventory_warnings


def test_explicit_package_import_keeps_real_consumer_and_multihop(tmp_path):
    """Narrowing implicit ancestor edges must retain genuine package users."""
    init = "src/ai_commerce/creative/__init__.py"
    bridge = "src/ai_commerce/bridge/store.py"
    consumer = "src/ai_commerce/commerce/service.py"
    mk(tmp_path, init, "class CreativeStore: pass\n")
    mk(tmp_path, bridge, "from ai_commerce.creative import CreativeStore\n")
    mk(tmp_path, consumer, "from ai_commerce.bridge.store import CreativeStore\n")
    for p in ("tests/test_creative.py", "tests/test_bridge.py", "tests/test_commerce.py"):
        mk(tmp_path, p)
    groups = (
        group("creative", ("tests/test_creative.py",), (init,)),
        group("bridge", ("tests/test_bridge.py",), (bridge,)),
        group("commerce", ("tests/test_commerce.py",), (consumer,)),
    )
    impact = select_impact(root=tmp_path, changed_paths=(init,), groups=groups)
    assert impact.mode == "AFFECTED"
    assert impact.selected_groups == ("bridge", "commerce", "creative")


def test_proven_bridge_symbol_change_narrows_ancestor_import_coverage(tmp_path, monkeypatch):
    from ai_commerce.engineering import impact_v21

    bridge = "src/ai_commerce/opportunity/bridge/briefs.py"
    personal = "src/ai_commerce/hostops_v3/personal.py"
    handoff = "src/ai_commerce/creative/v2.py"
    mk(tmp_path, bridge, "def validate_bridge(): pass\ndef format_brief(): pass\n")
    mk(tmp_path, "src/ai_commerce/opportunity/__init__.py",
       "from .bridge.briefs import format_brief\n")
    mk(tmp_path, "src/ai_commerce/opportunity/core/models.py", "class Signal: pass\n")
    mk(tmp_path, personal, "from ai_commerce.opportunity.core.models import Signal\n")
    mk(tmp_path, "src/ai_commerce/production_orchestration/orchestrator.py",
       "from ai_commerce.opportunity.bridge.briefs import validate_bridge\n")
    mk(tmp_path, handoff, "from ai_commerce.production_orchestration.orchestrator import validate_bridge\n")
    groups = (
        group("bridge", ("tests/test_brief.py",), (bridge,)),
        group("media", ("tests/test_media.py",), (), contracts=(handoff,)),
        group("personal", ("tests/test_personal.py",), (personal,)),
        group("reconcile", ("tests/test_reconcile.py",), (), consumers=(personal,)),
    )
    for owner in groups:
        mk(tmp_path, owner.tests[0])

    uncertain = select_impact(root=tmp_path, changed_paths=(bridge,), groups=groups)
    assert uncertain.selected_groups == ("bridge", "media", "personal", "reconcile")
    assert uncertain.mode == "AFFECTED"
    # Inject only the binding delta normally read from an immutable baseline.
    # The imports and reviewed A04/HostOps coverage are resolved from disk.
    monkeypatch.setattr(impact_v21, "_changed_module_symbols", lambda *_: {"validate_bridge"})
    proven = select_impact(root=tmp_path, changed_paths=(bridge,), groups=groups)
    assert proven.mode == "AFFECTED"
    assert proven.selected_groups == ("bridge", "media")
    assert proven.selected_tests == ("tests/test_brief.py", "tests/test_media.py")
    assert personal not in proven.affected_paths


def test_r3_additive_facade_selects_changed_symbols_not_unchanged_importers(tmp_path):
    """#1096 regression: A03/A04 remain covered without unrelated WakeHub/BQ."""
    import subprocess

    init = "src/ai_commerce/creative/__init__.py"
    v2 = "src/ai_commerce/creative/v2.py"
    media = "src/ai_commerce/media/consumer.py"
    wake = "src/ai_commerce/wakehub_runtime/runner.py"
    bq = "src/ai_commerce/creative_quality/brief.py"
    mk(tmp_path, v2, "class Existing:\n    def value(self): return 1\nclass Stable: pass\n")
    mk(tmp_path, init, "from .v2 import Existing, Stable\n__all__ = ['Existing', 'Stable']\n")
    mk(tmp_path, media, "from ai_commerce.creative import Existing\n")
    mk(tmp_path, wake, "from ai_commerce.creative import Stable\n")
    mk(tmp_path, bq, "from ai_commerce.creative import Stable\n")
    for p in ("tests/test_creative.py", "tests/test_media.py", "tests/test_wake.py", "tests/test_bq.py"):
        mk(tmp_path, p)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=MT01 Test", "-c", "user.email=mt01@test.invalid",
                    "commit", "-qm", "baseline"], cwd=tmp_path, check=True)
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True,
                          capture_output=True, text=True).stdout.strip()
    # New R3 API and a change to Existing: the A04 consumer still runs.
    mk(tmp_path, v2, "class Existing:\n    def value(self): return 2\nclass Stable: pass\n"
                     "class NewProductionPackage: pass\n")
    mk(tmp_path, init, "from .v2 import Existing, Stable, NewProductionPackage\n"
                       "__all__ = ['Existing', 'Stable', 'NewProductionPackage']\n")
    groups = (
        group("creative", ("tests/test_creative.py",), (v2, init)),
        group("a04", ("tests/test_media.py",), (media,)),
        group("wakehub", ("tests/test_wake.py",), (wake,)),
        group("bq", ("tests/test_bq.py",), (bq,)),
    )
    result = select_impact(root=tmp_path, changed_paths=(v2, init),
                           base_sha=base, groups=groups)
    assert result.mode == "AFFECTED"
    assert result.selected_groups == ("a04", "creative")
    assert result.selected_tests == ("tests/test_creative.py", "tests/test_media.py")
    assert "ADDITIVE_PACKAGE_EXPORTS:1" in result.inventory_warnings

    # A changed binding (or package startup side effect) is not an additive
    # export and MUST retain its conservative direct-import consumer closure.
    mk(tmp_path, init, "from .v2 import Existing, NewProductionPackage\n"
                       "__all__ = ['Existing', 'NewProductionPackage']\n")
    unsafe = select_impact(root=tmp_path, changed_paths=(init,), base_sha=base, groups=groups)
    assert "wakehub" in unsafe.selected_groups and "bq" in unsafe.selected_groups
    assert "ADDITIVE_PACKAGE_EXPORTS:1" not in unsafe.inventory_warnings

    # ``from package import *`` consumes __all__ itself: an additive export
    # is not safe to discard while a wildcard reader remains registered.
    wildcard = "src/ai_commerce/consumer/wildcard.py"
    mk(tmp_path, wildcard, "from ai_commerce.creative import *\n")
    mk(tmp_path, "tests/test_wildcard.py")
    mk(tmp_path, init, "from .v2 import Existing, Stable, NewProductionPackage\n"
                       "__all__ = ['Existing', 'Stable', 'NewProductionPackage']\n")
    with_wildcard = select_impact(
        root=tmp_path, changed_paths=(init,), base_sha=base,
        groups=(*groups, group("wildcard", ("tests/test_wildcard.py",), (wildcard,))))
    assert "wildcard" in with_wildcard.selected_groups
    assert "ADDITIVE_PACKAGE_EXPORTS:1" not in with_wildcard.inventory_warnings


def test_r3_unproven_base_never_claims_safe_export_delta(tmp_path):
    """Without an immutable baseline, MT-01 must not silently narrow scope."""
    init = "src/ai_commerce/creative/__init__.py"
    reader = "src/ai_commerce/consumer/reader.py"
    mk(tmp_path, init, "from .v2 import Symbol\n__all__ = ['Symbol']\n")
    mk(tmp_path, reader, "from ai_commerce.creative import Symbol\n")
    mk(tmp_path, "src/ai_commerce/creative/v2.py", "class Symbol: pass\n")
    mk(tmp_path, "tests/test_creative.py")
    mk(tmp_path, "tests/test_consumer.py")
    impact = select_impact(root=tmp_path, changed_paths=(init,), groups=(
        group("creative", ("tests/test_creative.py",), (init,)),
        group("consumer", ("tests/test_consumer.py",), (reader,)),
    ))
    assert impact.selected_groups == ("consumer", "creative")


def test_distant_consumer_requires_explicit_changed_source_contract(tmp_path):
    """Deep import reach alone is not proof; an exact source contract is."""
    producer = "src/ai_commerce/opportunity/bridge/briefs.py"
    middle_a = "src/ai_commerce/production_orchestration/orchestrator.py"
    middle_b = "src/ai_commerce/wakehub_runtime/runner.py"
    middle_c = "src/ai_commerce/wakehub_runtime/native_bridge.py"
    distant = "src/ai_commerce/wakehub/cdp_native.py"
    mk(tmp_path, producer, "class Brief: pass\n")
    mk(tmp_path, middle_a, "from ai_commerce.opportunity.bridge.briefs import Brief\n")
    mk(tmp_path, middle_b, "from ai_commerce.production_orchestration.orchestrator import Brief\n")
    mk(tmp_path, middle_c, "from ai_commerce.wakehub_runtime.runner import Brief\n")
    mk(tmp_path, distant, "from ai_commerce.wakehub_runtime.native_bridge import Brief\n")
    for test in ("tests/test_brief.py", "tests/test_native.py"):
        mk(tmp_path, test)
    groups = (
        group("brief", ("tests/test_brief.py",), (producer,)),
        group("native", ("tests/test_native.py",), (distant,), consumers=(middle_c,)),
    )
    impact = select_impact(root=tmp_path, changed_paths=(producer,), groups=groups)
    assert impact.selected_groups == ("brief",)
    assert middle_c not in impact.affected_paths
    assert "DEFERRED_TRANSITIVE_IMPORT_PATHS:2" in impact.inventory_warnings
    # The owner can opt in to this exact upstream source dependency in the
    # reviewed map; a generic transitive import cannot do so on its behalf.
    reviewed = (groups[0], group("native", ("tests/test_native.py",), (distant,),
                                 consumers=(middle_c, producer)))
    explicit = select_impact(root=tmp_path, changed_paths=(producer,), groups=reviewed)
    assert explicit.selected_groups == ("brief", "native")


def test_new_e04_test_is_held_but_always_in_selected_plan(tmp_path):
    groups, _, _ = fixture(tmp_path)
    mk(tmp_path, "tests/test_a14_e04.py")
    decision = select_impact(
        root=tmp_path, groups=groups,
        changed_paths=["tests/test_a14_e04.py", "src/ai_commerce/affiliate_attribution/evidence.py"])
    assert decision.mode == "HOLD_MAPPING"
    assert "tests/test_a14_e04.py" in decision.selected_tests
    assert "tests/test_a14_e04.py:TEST_REGISTRATION_REQUIRED" in decision.missing_mapping


def test_unknown_source_holds_instead_of_full(tmp_path):
    groups, _, _ = fixture(tmp_path)
    mk(tmp_path, "src/ai_commerce/affiliate_commerce/service.py")
    decision = select_impact(root=tmp_path, groups=groups,
                             changed_paths=["src/ai_commerce/affiliate_commerce/service.py"])
    assert decision.mode == "HOLD_MAPPING"
    assert any("SOURCE_OWNERSHIP_REQUIRED" in m for m in decision.missing_mapping)
    assert "tests" not in decision.selected_tests


def test_control_change_uses_reviewed_regressions(tmp_path):
    groups, _, _ = fixture(tmp_path)
    for t in ("tests/test_pr_merge_gate.py", "tests/test_minimum_test.py"):
        mk(tmp_path, t)
    decision = select_impact(root=tmp_path, groups=groups,
                             changed_paths=[".github/scripts/pr-merge-gate.py"])
    assert decision.runnable
    assert set(decision.selected_tests) == {
        "tests/test_pr_merge_gate.py", "tests/test_minimum_test.py"}


def test_missing_control_regression_holds(tmp_path):
    groups, _, _ = fixture(tmp_path)
    decision = select_impact(root=tmp_path, groups=groups,
                             changed_paths=[".github/scripts/pr-merge-gate.py"])
    assert decision.mode == "HOLD_MAPPING"
    assert "tests/test_pr_merge_gate.py:REQUIRED_TEST_MISSING_OR_UNSAFE" in decision.missing_mapping


def test_shared_collection_config_holds_not_full(tmp_path):
    groups, _, _ = fixture(tmp_path)
    decision = select_impact(root=tmp_path, groups=groups, changed_paths=["pyproject.toml"])
    assert decision.mode == "HOLD_COVERAGE"


def test_unrelated_dynamic_import_does_not_poison_a12(tmp_path):
    groups, a12, _ = fixture(tmp_path)
    mk(tmp_path, "src/ai_commerce/other/unknown.py", 'import importlib\nimportlib.import_module(name)\n')
    decision = select_impact(root=tmp_path, groups=groups,
                             changed_paths=["src/ai_commerce/product/identity.py"])
    assert decision.runnable
    assert a12 in decision.selected_tests


def test_import_graph_keeps_calls_before_aliases_and_unresolved_edges(tmp_path):
    from ai_commerce.engineering.impact_v21 import _reverse_import_graph

    package = "src/ai_commerce/graph_probe/__init__.py"
    dependency = "src/ai_commerce/graph_probe/dependency.py"
    consumer = "tests/test_graph_probe.py"
    unknown = "tests/test_unknown_probe.py"
    invalid = "tests/test_invalid_probe.py"
    mk(tmp_path, package, "")
    mk(tmp_path, dependency, "")
    mk(tmp_path, consumer,
       'load("ai_commerce.graph_probe.dependency")\n'
       'from importlib import import_module as load\n'
       'from ai_commerce.graph_probe import *\n')
    mk(tmp_path, unknown,
       'def run(name):\n    resolve(name)\n'
       'from builtins import __import__ as resolve\n')
    mk(tmp_path, invalid, 'def missing_colon()\n')
    wildcard_packages = set()
    reverse, uncertain = _reverse_import_graph(
        tmp_path, (package, dependency, consumer, unknown, invalid),
        wildcard_packages=wildcard_packages)
    assert reverse[dependency] == {consumer}
    assert reverse[package] == {consumer}
    assert uncertain == {unknown, invalid}
    assert wildcard_packages == {package}


def test_import_graph_prepares_package_reexports_once_before_streaming_consumers(tmp_path, monkeypatch):
    from collections import Counter

    from ai_commerce.engineering.impact_v21 import _reverse_import_graph

    package = "src/ai_commerce/graph_probe/__init__.py"
    origin = "src/ai_commerce/graph_probe/origin.py"
    broken_package = "src/ai_commerce/broken_probe/__init__.py"
    explicit = "tests/test_explicit_probe.py"
    unrelated_export = "tests/test_unrelated_export_probe.py"
    paths = (explicit, unrelated_export, origin, broken_package, package)
    mk(tmp_path, package, "from .origin import Bound, Other\n")
    mk(tmp_path, origin, "class Bound: pass\nclass Other: pass\n")
    mk(tmp_path, explicit, "from ai_commerce.graph_probe import Bound\n")
    mk(tmp_path, unrelated_export, "from ai_commerce.graph_probe import Other\n")
    mk(tmp_path, broken_package, "def missing_colon()\n")

    reads = Counter()
    original = Path.read_text

    def record_read(path, *args, **kwargs):
        if path.is_relative_to(tmp_path):
            reads[path.relative_to(tmp_path).as_posix()] += 1
        return original(path, *args, **kwargs)

    with monkeypatch.context() as local:
        local.setattr(Path, "read_text", record_read)
        reverse, uncertain = _reverse_import_graph(
            tmp_path, paths, changed_symbols={origin: {"Bound"}})
    assert reads == Counter(paths)
    assert reverse[origin] == {explicit}
    assert reverse[package] == {package, explicit, unrelated_export}
    assert uncertain == {broken_package}


def test_related_dynamic_import_requires_coverage_proof(tmp_path):
    groups, _, _ = fixture(tmp_path)
    mk(tmp_path, "src/ai_commerce/product/identity.py", 'import importlib\nimportlib.import_module(name)\n')
    decision = select_impact(root=tmp_path, groups=groups,
                             changed_paths=["src/ai_commerce/product/identity.py"])
    assert decision.mode == "HOLD_COVERAGE"
    assert any(m.endswith(":UNRESOLVED_IMPORT") for m in decision.missing_mapping)


def test_101_selected_files_do_not_trigger_full(tmp_path):
    test_files = [f"tests/test_component_{i:03d}.py" for i in range(101)]
    for path in test_files:
        mk(tmp_path, path)
    src = "src/ai_commerce/component/service.py"
    mk(tmp_path, src)
    groups = (group("component", test_files, [src]),)
    decision = select_impact(root=tmp_path, groups=groups, changed_paths=[src])
    assert decision.runnable and len(decision.selected_tests) == 101


def test_docs_only_does_not_claim_pytest_pass(tmp_path):
    mk(tmp_path, "docs/engineering/REVIEW.md")
    decision = select_impact(root=tmp_path, groups=(), changed_paths=["docs/engineering/REVIEW.md"])
    assert decision.mode == "NO_PYTEST_APPLICABLE"
    assert not decision.selected_tests


def test_traversal_cannot_choose_tests(tmp_path):
    decision = select_impact(root=tmp_path, groups=(), changed_paths=["../secrets"])
    assert decision.mode == "HOLD_PROOF"


def test_exact_new_orphan_file_is_not_implicitly_exempt(tmp_path):
    groups, _, _ = fixture(tmp_path)
    mk(tmp_path, "tests/test_a14_e04.py")
    decision = select_impact(root=tmp_path, groups=groups, changed_paths=["tests/test_a14_e04.py"],
                             previous_tests=["tests/test_a14_e04.py"])
    assert decision.mode == "HOLD_MAPPING"
    assert any("TEST_REGISTRATION_REQUIRED" in p for p in decision.missing_mapping)


def test_ef02_v21_exact_registered_profile_and_affected_group(tmp_path):
    groups, a12, _ = fixture(tmp_path)
    files = file_hashes(tmp_path)
    command = ["python", "-m", "pytest", a12, "-q", "-n", "12"]
    plan = registered_action_plan(
        repo=tmp_path, base_sha="a" * 40, base_files=files,
        candidate_files=files, changed_paths=["src/ai_commerce/product/identity.py"],
        required_acs=(), fallback_argv=command, groups=groups,
        registered_profiles={"mt01-a12-tests": command}, env={},
    )
    assert not plan["fallback"]
    assert plan["selected_groups"] == ["a12"]
    assert plan["groups"][0]["state"] == "EXECUTE"
    assert plan["groups"][0]["binding"]["argv"] == command


def test_ef02_v21_missing_profile_is_unproven_not_full(tmp_path):
    groups, a12, _ = fixture(tmp_path)
    files = file_hashes(tmp_path)
    command = ["python", "-m", "pytest", a12, "-q", "-n", "12"]
    plan = registered_action_plan(
        repo=tmp_path, base_sha="a" * 40, base_files=files,
        candidate_files=files, changed_paths=["src/ai_commerce/product/identity.py"],
        required_acs=(), fallback_argv=command, groups=groups,
        registered_profiles={}, env={},
    )
    assert plan["fallback"] is False
    assert not any(g["execute"] for g in plan["groups"])
    assert "a12:REGISTERED_PROFILE_REQUIRED" in plan["reason_codes"]


def test_ef02_v21_preserves_authorized_narrow_profile(monkeypatch):
    from ai_commerce.remote.validation import approved_verification_plan
    monkeypatch.setenv("MT01_V21_ENABLED", "1")
    narrow = ["python", "-m", "pytest", "tests/test_a12_identity.py", "-q", "-n", "12"]
    registry = {
        "mt01-a12-tests": narrow,
        "project-tests": ["python", "-m", "pytest", "tests", "-q", "-n", "12"],
    }
    plan = approved_verification_plan(
        {"verification_profile": "mt01-a12-tests", "depends_on": []}, registry)
    assert plan["profile"] == "mt01-a12-tests"
    assert plan["argv"] == narrow
    assert plan["coverage"] == "V21_REQUIRES_POST_EXECUTOR_IMPACT_PROOF"


def test_v21_junit_errors_use_singular_receipt_counter():
    import importlib.util
    import sys
    script = Path(__file__).resolve().parents[1] / ".github/scripts/ef02-pr-ci-tests.py"
    spec = importlib.util.spec_from_file_location("mt01_ci_v21_audit", script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    receipt = {"passed_count": 0, "skipped_count": 0,
               "failed_count": 0, "error_count": 0}
    module._add_junit_counts(receipt, {
        "passed": 11, "skipped": 2, "failed": 3, "errors": 4})
    assert receipt == {"passed_count": 11, "skipped_count": 2,
                       "failed_count": 3, "error_count": 4}


def test_v21_registered_full_packet_does_not_disarm_impact_planner(tmp_path, monkeypatch):
    from ai_commerce.engineering.minimum_test import select_plan
    groups, a12, _ = fixture(tmp_path)
    files = file_hashes(tmp_path)
    monkeypatch.setenv("MT01_V21_ENABLED", "1")
    broad = ["python", "-m", "pytest", "tests", "-q", "-n", "12"]
    narrow = ["python", "-m", "pytest", a12, "-q", "-n", "12"]
    plan = select_plan(
        repo=tmp_path, base_sha="a" * 40, base_files=files,
        candidate_files=files, changed_paths=["src/ai_commerce/product/identity.py"],
        required_acs=(), fallback_argv=broad, groups=groups,
        registered_only=True,
        registered_profiles={"project-tests": broad, "mt01-a12-tests": narrow},
    )
    assert plan["version"] == 2
    assert not plan["fallback"]
    assert plan["selected_groups"] == ["a12"]
    assert plan["groups"][0]["binding"]["argv"] == narrow
    assert all("tests" not in e["binding"]["argv"][3:5] for e in plan["groups"])


def test_v21_unknown_acceptance_runs_tests_but_requires_brain_review(tmp_path):
    """Unregistered AC cannot claim coverage, but must not suppress mapped tests."""
    groups, a12, _ = fixture(tmp_path)
    files = file_hashes(tmp_path)
    narrow = ["python", "-m", "pytest", a12, "-q", "-n", "12"]
    plan = registered_action_plan(
        repo=tmp_path, base_sha="a" * 40, base_files=files,
        candidate_files=files, changed_paths=["src/ai_commerce/product/identity.py"],
        required_acs=("UNKNOWN_AC",), fallback_argv=narrow, groups=groups,
        registered_profiles={"mt01-a12-tests": narrow}, env={},
    )
    assert plan["unknown_acs"] == plan["pending_brain_acs"] == ["UNKNOWN_AC"]
    assert plan["ac_adoption_state"] == "PENDING_BRAIN_REVIEW"
    assert "AC_PENDING_BRAIN_REVIEW:UNKNOWN_AC" in plan["reason_codes"]
    assert plan["groups"][0]["state"] == "EXECUTE"
    assert plan["groups"][0]["execute"] is True
    assert "UNKNOWN_AC" not in plan["groups"][0]["acs"]


def test_v21_unknown_acceptance_does_not_waive_unmapped_source(tmp_path):
    groups, a12, _ = fixture(tmp_path)
    unknown_source = "src/ai_commerce/other/new_component.py"
    mk(tmp_path, unknown_source)
    files = file_hashes(tmp_path)
    narrow = ["python", "-m", "pytest", a12, "-q", "-n", "12"]
    plan = registered_action_plan(
        repo=tmp_path, base_sha="a" * 40, base_files=files,
        candidate_files=files, changed_paths=[unknown_source],
        required_acs=("UNKNOWN_AC",), fallback_argv=narrow, groups=groups,
        registered_profiles={"mt01-a12-tests": narrow}, env={},
    )
    assert plan["pending_brain_acs"] == ["UNKNOWN_AC"]
    assert all(not g["execute"] for g in plan["groups"])
    assert plan["impact_v21"]["mode"] == "HOLD_MAPPING"


def test_v21_postmerge_disables_unproven_reuse_without_full(monkeypatch, tmp_path):
    import importlib.util
    import sys
    script = Path(__file__).resolve().parents[1] / ".github/scripts/ef02-pr-ci-tests.py"
    spec = importlib.util.spec_from_file_location("mt01_v21_postmerge_guard", script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setenv("MT01_V21_ENABLED", "1")
    monkeypatch.setenv("MT01_CI_EVENT", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    output = tmp_path / "github-output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    def should_not_reuse(**kwargs):
        raise AssertionError("V2 postmerge must not trust old V1 selector")
    monkeypatch.setattr(module, "postmerge_reuse", should_not_reuse)
    assert module.postmerge_preflight() == 0
    assert "skip_pytest=false" in output.read_text()


def test_required_ac_on_unselected_registered_component_holds(tmp_path):
    """Regression #229: global AC registration is not selected test coverage."""
    groups, a12, a14 = fixture(tmp_path)
    # The original fixture groups share a test-only generic AC; bind distinct
    # accepted AC identities to expose cross-component leakage.
    groups = (
        TestGroup("a12", (a12,), ("A12.product-evidence",),
                  ("src/ai_commerce/product/identity.py",)),
        TestGroup("a14", (a14,), ("A14.L04.offline-attribution-evidence",),
                  ("src/ai_commerce/affiliate_attribution/evidence.py",)),
    )
    files = file_hashes(tmp_path)
    fallback = ["python", "-m", "pytest", "tests", "-q", "-n", "12"]
    profiles = {
        "mt01-a12-tests": ["python", "-m", "pytest", a12, "-q", "-n", "12"],
        "mt01-a14-tests": ["python", "-m", "pytest", a14, "-q", "-n", "12"],
    }
    plan = registered_action_plan(
        repo=tmp_path, base_sha="a" * 40, base_files=files,
        candidate_files=files,
        changed_paths=["src/ai_commerce/affiliate_attribution/evidence.py"],
        required_acs=("A12.product-evidence",), fallback_argv=fallback,
        groups=groups, registered_profiles=profiles, env={},
    )
    assert plan["selected_groups"] == ["a14"]
    assert not plan["unknown_acs"]
    assert "AC_REQUIRED_GROUP_NOT_SELECTED:A12.product-evidence" in plan["reason_codes"]
    assert all(not g["execute"] and g["state"] == "UNPROVEN"
               for g in plan["groups"])
    assert plan["impact_v21"]["mode"] == "HOLD_COVERAGE"


def test_required_ac_covered_by_selected_component_is_proven(tmp_path):
    """Positive: the required AC's own group is selected and registered."""
    groups, a12, a14 = fixture(tmp_path)
    groups = (
        TestGroup("a12", (a12,), ("A12.product-evidence",),
                  ("src/ai_commerce/product/identity.py",)),
        TestGroup("a14", (a14,), ("A14.L04.offline-attribution-evidence",),
                  ("src/ai_commerce/affiliate_attribution/evidence.py",)),
    )
    files = file_hashes(tmp_path)
    narrow = ["python", "-m", "pytest", a12, "-q", "-n", "12"]
    plan = registered_action_plan(
        repo=tmp_path, base_sha="a" * 40, base_files=files,
        candidate_files=files,
        changed_paths=["src/ai_commerce/product/identity.py"],
        required_acs=("A12.product-evidence",), fallback_argv=narrow,
        groups=groups, registered_profiles={"mt01-a12-tests": narrow}, env={},
    )
    assert plan["selected_groups"] == ["a12"]
    assert not any(code.startswith("AC_") for code in plan["reason_codes"])
    assert plan["groups"][0]["state"] == "EXECUTE"

def test_required_cross_component_ac_with_both_groups_selected(tmp_path):
    """Positive fan-in: A12 required AC is covered by an actually selected A12."""
    groups, a12, a14 = fixture(tmp_path)
    groups = (
        TestGroup("a12", (a12,), ("A12.product-evidence",),
                  ("src/ai_commerce/product/identity.py",)),
        TestGroup("a14", (a14,), ("A14.L04.offline-attribution-evidence",),
                  ("src/ai_commerce/affiliate_attribution/evidence.py",)),
    )
    files = file_hashes(tmp_path)
    broad = ["python", "-m", "pytest", "tests", "-q", "-n", "12"]
    profiles = {
        "mt01-a12-tests": ["python", "-m", "pytest", a12, "-q", "-n", "12"],
        "mt01-a14-tests": ["python", "-m", "pytest", a14, "-q", "-n", "12"],
    }
    plan = registered_action_plan(
        repo=tmp_path, base_sha="a" * 40, base_files=files,
        candidate_files=files,
        changed_paths=["src/ai_commerce/product/identity.py",
                       "src/ai_commerce/affiliate_attribution/evidence.py"],
        required_acs=("A12.product-evidence",), fallback_argv=broad,
        groups=groups, registered_profiles=profiles, env={},
    )
    assert plan["selected_groups"] == ["a12", "a14"]
    assert not any(code.startswith("AC_") for code in plan["reason_codes"])
    assert all(g["state"] == "EXECUTE" for g in plan["groups"])



def test_independent_baseline_oracle_rejects_self_selected_omissions(tmp_path):
    import importlib.util
    import sys
    script = Path(__file__).resolve().parents[1] / ".github/scripts/mt01_v21_oracle.py"
    spec = importlib.util.spec_from_file_location("mt01_impact_independent_oracle", script)
    oracle = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = oracle
    spec.loader.exec_module(oracle)
    groups, a12, a14 = fixture(tmp_path)
    src_a12 = "src/ai_commerce/product/identity.py"
    selected = {"version": 2, "changed_paths": [src_a12],
                "selected_tests": [a14], "selected_groups": ["a14"]}
    present = {a12, a14}
    ok, reasons = oracle.check_selection(
        selected, base_groups=groups, candidate_groups=groups,
        changed_paths={src_a12}, present_paths=present)
    assert not ok
    assert "REQUIRED_GROUP_OMITTED:a12" in reasons
    assert "REQUIRED_TEST_OMITTED:" + a12 in reasons
    # Even self-consistent JUnit receipts cannot authorize an omitted group.
    selected.update(selected_tests=[a12, a14], selected_groups=["a12", "a14"])
    ok, reasons = oracle.check_selection(
        selected, base_groups=groups, candidate_groups=groups,
        changed_paths={src_a12}, present_paths=present)
    assert ok, reasons


def test_independent_baseline_oracle_preserves_prior_owner_after_group_removal(tmp_path):
    import importlib.util
    import sys
    script = Path(__file__).resolve().parents[1] / ".github/scripts/mt01_v21_oracle.py"
    spec = importlib.util.spec_from_file_location("mt01_baseline_ownership_oracle", script)
    oracle = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = oracle
    spec.loader.exec_module(oracle)
    groups, a12, a14 = fixture(tmp_path)
    src_a12 = "src/ai_commerce/product/identity.py"
    # Candidate removes an owner. A base-trusted registry must still demand it.
    selected = {"version": 2, "changed_paths": [src_a12],
                "selected_tests": [a14], "selected_groups": ["a14"]}
    ok, reasons = oracle.check_selection(
        selected, base_groups=groups, candidate_groups=(groups[1],),
        changed_paths={src_a12}, present_paths={a12, a14})
    assert not ok and "REQUIRED_TEST_OMITTED:" + a12 in reasons



def test_oracle_base_resolution_restricts_push_to_main(monkeypatch, tmp_path):
    import importlib.util
    import sys
    script = Path(__file__).resolve().parents[1] / ".github/scripts/mt01_v21_oracle.py"
    spec = importlib.util.spec_from_file_location("mt01_base_event_guard", script)
    oracle = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = oracle
    spec.loader.exec_module(oracle)
    # A missing base on arbitrary events must not be inferred from HEAD^.
    monkeypatch.delenv("MT01_CI_EVENT", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)
    monkeypatch.setattr(sys, "argv", ["oracle", "--repo", str(tmp_path),
                                       "--plan", str(tmp_path / "plan.json")])
    assert oracle.main() == 3



def test_closure_oracle_exports_digest_only_for_the_bytes_it_approved(tmp_path, monkeypatch):
    import hashlib
    import importlib.util
    import json
    import sys

    script = Path(__file__).resolve().parents[1] / ".github/scripts/mt01_v21_oracle.py"
    spec = importlib.util.spec_from_file_location("mt01_oracle_plan_handoff", script)
    oracle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(oracle)
    spool = tmp_path / "plan.json"
    output = tmp_path / "github-output.txt"
    base, head = "a" * 40, "b" * 40
    approved = json.dumps({"candidate_sha": head, "base_sha": base, "selected_tests": ["tests/test_ci.py"]}).encode()
    monkeypatch.setattr(sys, "argv", ["oracle", "--repo", str(tmp_path),
                                       "--base", base, "--plan", str(spool)])
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(oracle, "_git", lambda repo, *a: head.encode() if a[0] == "rev-parse" else b"")
    monkeypatch.setattr(oracle, "baseline_groups", lambda _: ())
    monkeypatch.setattr(oracle, "trusted_baseline_manifest_groups", lambda **_: ())
    monkeypatch.setattr(oracle, "verify_committed_owner_runtime_canary", lambda **_: None)
    monkeypatch.setattr(oracle, "independently_reviewed_manifest_groups", lambda **_: ())

    def check(plan, **kwargs):
        # A later file rewrite must not affect the digest published by the oracle.
        spool.write_bytes(b"{}\n")
        good = plan["selected_tests"] == ["tests/test_ci.py"]
        return good, () if good else ("HOLD",)

    monkeypatch.setattr(oracle, "check_selection", check)
    spool.write_bytes(approved + b"\n")
    assert oracle.main() == 0
    assert output.read_text(encoding="utf-8") == f"checked_plan_sha256={hashlib.sha256(approved).hexdigest()}\n"
    output.unlink()
    spool.write_bytes(approved.replace(b"test_ci.py", b"test_other.py") + b"\n")
    assert oracle.main() == 3
    assert not output.exists()


def test_v21_only_reviewed_node_files_skip_python_with_real_node_step_obligation(tmp_path):
    from ai_commerce.engineering.impact_v21 import select_impact
    for p in (".github/scripts/ef02-watch.cjs", "tests/ef02-watch.test.cjs"):
        mk(tmp_path, p, "module.exports = {};\n")
    plan = select_impact(
        root=tmp_path,
        changed_paths=[".github/scripts/ef02-watch.cjs", "tests/ef02-watch.test.cjs"],
        groups=())
    assert plan.mode == "NO_PYTEST_APPLICABLE"
    assert "REVIEWED_NODE_TEST_STEP_REQUIRED" in plan.reason_codes
    assert not plan.selected_tests
    assert not plan.missing_mapping


def test_v21_unknown_node_control_and_powershell_hold_without_full(tmp_path):
    from ai_commerce.engineering.impact_v21 import select_impact
    for path in (".github/scripts/new-service.cjs", ".github/scripts/unsafe.ps1"):
        mk(tmp_path, path, "unreviewed")
        result = select_impact(root=tmp_path, changed_paths=[path], groups=())
        assert result.mode == "HOLD_MAPPING"
        assert result.selected_tests == ()
        assert path + ":UNREVIEWED_CI_CONTROL" in result.missing_mapping


def test_v21_mixed_node_and_python_keeps_python_consumers(tmp_path):
    from ai_commerce.engineering.impact_v21 import select_impact
    groups, a12, _ = fixture(tmp_path)
    mk(tmp_path, ".github/scripts/ef02-watch.cjs", "module.exports = {};\n")
    result = select_impact(
        root=tmp_path,
        changed_paths=["src/ai_commerce/product/identity.py", ".github/scripts/ef02-watch.cjs"],
        groups=groups)
    assert result.runnable and a12 in result.selected_tests
    assert "REVIEWED_NODE_TEST_STEP_REQUIRED" in result.reason_codes


# OFFLINE E2E: real local git and pytest; the executor is a deterministic file
# writer, and GitHub candidate publication is deliberately NOT simulated as live.
def _v21_make_git_sandbox(tmp_path):
    import subprocess

    root = tmp_path / "ef02-local-git"
    root.mkdir()
    alpha = "src/ai_commerce/product/alpha.py"
    beta = "src/ai_commerce/product/beta.py"
    mk(root, "src/ai_commerce/__init__.py", "")
    mk(root, "src/ai_commerce/product/__init__.py", "")
    mk(root, alpha, "def value():\n    return 0\n")
    mk(root, beta, "def value():\n    return 0\n")
    mk(root, "tests/test_alpha.py",
       "from ai_commerce.product.alpha import value\n"
       "def test_alpha():\n    assert value() == 1\n")
    mk(root, "tests/test_beta.py",
       "from ai_commerce.product.beta import value\n"
       "def test_beta():\n    assert value() == 2\n")
    mk(root, "tests/test_aggregate.py",
       "from ai_commerce.product.alpha import value as a\n"
       "from ai_commerce.product.beta import value as b\n"
       "def test_aggregate():\n    assert b() in (0, 2)\n    if b() == 2:\n        assert a() == 1\n")
    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args],
                                       stderr=subprocess.STDOUT).decode().strip()
    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=MT01 Test", "-c", "user.email=mt01@example.invalid",
        "commit", "-qm", "fixture baseline")
    return root, git, git("rev-parse", "HEAD")


def test_v21_offline_ef02_two_action_fanin_real_git_pytest_verify_fix(tmp_path, monkeypatch):
    """Actual diff -> MT-01 -> real pytest -> bounded fix -> local candidate SHA.

    This proves local integration behavior only. No LocalBatchWorker GitHub
    checkpoint, provider API, remote Windows runner or published EF02 candidate.
    """
    import os
    import subprocess
    import sys
    from ai_commerce.remote.scheduler import run_schedule
    from ai_commerce.engineering.minimum_test import select_plan, file_hashes
    from ai_commerce.engineering.runner import _outside_scope

    root, git, source = _v21_make_git_sandbox(tmp_path)
    monkeypatch.setenv("MT01_V21_ENABLED", "1")
    alpha = "src/ai_commerce/product/alpha.py"
    beta = "src/ai_commerce/product/beta.py"
    groups = (
        group("alpha", ("tests/test_alpha.py",), (alpha,)),
        group("beta", ("tests/test_beta.py",), (beta,)),
        group("aggregate", ("tests/test_aggregate.py",), (alpha, beta)),
    )
    # The existing group() fixture uses the common AC label MT01.test.
    # Keep distinct ACs, as they would be in a reviewed registered batch.
    from ai_commerce.engineering.minimum_test import TestGroup
    groups = tuple(TestGroup(g.name, g.tests, ("AC." + g.name,),
                             g.paths, g.consumers, g.contracts) for g in groups)
    profiles = {
        "local-" + g.name: ["python", "-m", "pytest", *g.tests, "-q"]
        for g in groups
    }
    broad = ["python", "-m", "pytest", "tests", "-q"]
    profiles["project-tests"] = broad
    source_files = file_hashes(root)
    trace = []

    def work(action):
        aid = action["action_id"]
        parents = action.get("resolved_dependencies", [])
        assert git("rev-parse", "HEAD") == (parents[-1]["candidate_sha"] if parents else source)
        path = alpha if aid == "a" else beta
        # The executor substitute really edits a tracked file.
        mk(root, path, "def value():\n    return " + ("1" if aid == "a" else "99") + "\n")
        changed = git("diff", "--name-only", source).splitlines()
        required = ("AC.alpha",) if aid == "a" else ("AC.beta",)
        plan = select_plan(
            repo=root, base_sha=source, base_files=source_files,
            candidate_files=file_hashes(root), changed_paths=changed,
            required_acs=required, fallback_argv=broad,
            groups=groups, registered_only=True, registered_profiles=profiles,
            aggregate_sources=tuple(p["candidate_sha"] for p in parents),
        )
        assert plan["version"] == 2 and not plan["fallback"]
        assert all(x["state"] == "EXECUTE" for x in plan["groups"])
        assert set(plan["selected_groups"]) >= ({"alpha", "aggregate"} if aid == "a"
                                                else {"alpha", "beta", "aggregate"})
        assert all(x["binding"]["argv"] != broad for x in plan["groups"])
        assert not _outside_scope([path], action["allowed_paths"])
        selected = sorted({p for g in plan["groups"] for p in g["binding"]["mapping"]["tests"]})
        assert selected
        def verify():
            env = dict(os.environ)
            # Isolate the synthetic sandbox pytest from outer MT-01 runner plugins
            # (e.g. PYTEST_PLUGINS / JUnit capture) since PYTHONPATH points only
            # at the sandbox's src/ tree.
            for key in ("PYTEST_PLUGINS", "AI_COMMERCE_MT01_JUNIT_PATH", "PYTEST_ADDOPTS",
                        "COV_CORE_SOURCE", "COV_CORE_CONFIG", "COV_CORE_DATAFILE"):
                env.pop(key, None)
            env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
            env["PYTHONPATH"] = str(root / "src")
            return subprocess.run([sys.executable, "-m", "pytest", *selected,
                                   "-q", "-p", "no:cacheprovider"],
                                  cwd=root, capture_output=True, text=True,
                                  timeout=90, check=False, env=env)
        first = verify()
        if aid == "a":
            assert first.returncode == 0, first.stdout + first.stderr
            attempts = [first.returncode]
        else:
            assert first.returncode != 0 and "failed" in first.stdout.lower()
            # Deterministic Verify-Fix: change the *cause*, rerun exact selection.
            mk(root, beta, "def value():\n    return 2\n")
            second = verify()
            assert second.returncode == 0, second.stdout + second.stderr
            attempts = [first.returncode, second.returncode]
        git("add", path)
        git("-c", "user.name=MT01 Test", "-c", "user.email=mt01@example.invalid",
            "commit", "-qm", "offline fake executor " + aid)
        candidate = git("rev-parse", "HEAD")
        trace.append({"action_id": aid, "effective_source_sha": parents[-1]["candidate_sha"]
                      if parents else source, "candidate_sha": candidate,
                      "attempt_exits": attempts, "selected_groups": plan["selected_groups"],
                      "selected_tests": selected, "aggregate_sources": plan["aggregate_sources"]})
        return {"status": "CANDIDATE_READY", "candidate_sha": candidate,
                "scope_valid": True, "review_required": False,
                "out_of_scope_files": []}

    actions = [
        {"action_id": "a", "attempt_id": "offline-a-001", "depends_on": [],
         "allowed_paths": [alpha], "resources": []},
        {"action_id": "b", "attempt_id": "offline-b-001", "depends_on": ["a"],
         "allowed_paths": [beta], "resources": []},
    ]
    result = run_schedule({"batch_id": "mt01-v21-offline-fanin",
                           "source_sha": source, "max_parallel": 1,
                           "actions": actions}, work, max_workers=1)
    if result["status"] != "COMPLETE":
        import pytest
        details = [
            f"{item.get('action_id')}: status={item.get('status')} "
            f"error={item.get('error_code')} diag={(item.get('diagnostic') or '')[-1200:]}"
            for item in result.get("actions", [])
        ]
        pytest.fail(f"expected COMPLETE, got {result['status']}: " + " | ".join(details))
    assert result["succeeded"] == 2
    assert len(trace) == 2
    assert trace[0]["attempt_exits"] == [0]
    assert trace[1]["attempt_exits"][0] != 0
    assert trace[1]["attempt_exits"][1] == 0
    assert trace[1]["aggregate_sources"] == [trace[0]["candidate_sha"]]
    assert trace[0]["candidate_sha"] != trace[1]["candidate_sha"] != source
    assert git("rev-parse", "HEAD") == trace[1]["candidate_sha"]


def test_v21_offline_ef02_scope_review_blocks_downstream_without_provider(tmp_path):
    """Never promote an out-of-scope file into a schedulable PASS."""
    from ai_commerce.remote.scheduler import run_schedule
    from ai_commerce.engineering.runner import _outside_scope
    root, git, source = _v21_make_git_sandbox(tmp_path)
    attempted = []
    actions = [
        {"action_id": "a", "attempt_id": "offline-scope-001",
         "depends_on": [], "resources": [],
         "allowed_paths": ["src/ai_commerce/product/alpha.py"]},
        {"action_id": "b", "attempt_id": "offline-dependent-001",
         "depends_on": ["a"], "resources": [],
         "allowed_paths": ["src/ai_commerce/product/beta.py"]},
    ]
    def work(action):
        attempted.append(action["action_id"])
        assert action["action_id"] == "a"
        bad = "src/ai_commerce/product/beta.py"
        mk(root, bad, "def value():\n    return 9\n")
        changed = git("diff", "--name-only", source).splitlines()
        outside = _outside_scope(changed, action["allowed_paths"])
        assert outside == [bad]
        return {"status": "CANDIDATE_READY_SCOPE_REVIEW",
                "scope_valid": False, "review_required": True,
                "out_of_scope_files": outside, "candidate_sha": None}
    result = run_schedule({"batch_id": "mt01-v21-offline-scope",
                           "source_sha": source, "max_parallel": 1,
                           "actions": actions}, work, max_workers=1)
    assert attempted == ["a"]
    assert result["status"] == "PARTIAL_OR_FAILED"
    assert result["actions"][0]["status"] == "CANDIDATE_READY_SCOPE_REVIEW"
    assert result["actions"][1]["status"] == "BLOCKED_DEPENDENCY"


def test_v21_offline_ef02_failed_dependency_blocks_downstream():
    """Verification failure in prerequisite blocks fan-in dependent without invoking it."""
    from ai_commerce.remote.scheduler import run_schedule
    attempted = []
    actions = [
        {"action_id": "a", "attempt_id": "offline-fail-001",
         "depends_on": [], "resources": [],
         "allowed_paths": ["src/ai_commerce/product/alpha.py"]},
        {"action_id": "b", "attempt_id": "offline-blocked-001",
         "depends_on": ["a"], "resources": [],
         "allowed_paths": ["src/ai_commerce/product/beta.py"]},
    ]
    def work(action):
        attempted.append(action["action_id"])
        assert action["action_id"] == "a"
        return {"status": "VERIFICATION_FAILED", "error_code": "TARGETED_VERIFY_NONZERO_OR_UNAVAILABLE",
                "candidate_sha": None}
    result = run_schedule({"batch_id": "mt01-v21-offline-fail-dep",
                           "source_sha": "a" * 40, "max_parallel": 1,
                           "actions": actions}, work, max_workers=1)
    assert attempted == ["a"]
    assert result["status"] == "PARTIAL_OR_FAILED"
    assert result["succeeded"] == 0
    assert result["actions"][0]["status"] == "VERIFICATION_FAILED"
    assert result["actions"][1]["status"] == "BLOCKED_DEPENDENCY"
    assert result["actions"][1]["error_code"] == "PREREQUISITE_NOT_SUCCESSFUL"



def test_oracle_postmerge_resolves_real_github_push_context_only(monkeypatch, tmp_path):
    import importlib.util
    import sys
    path = Path(__file__).resolve().parents[1] / ".github/scripts/mt01_v21_oracle.py"
    spec = importlib.util.spec_from_file_location("mt01_oracle_github_push_regression", path)
    oracle = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = oracle
    spec.loader.exec_module(oracle)
    calls = []

    def git(root, *argv):
        calls.append(tuple(argv))
        assert tuple(argv) == ("rev-parse", "HEAD^")
        return (b"a" * 40) + b"\n"

    monkeypatch.setattr(oracle, "_git", git)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    assert oracle.resolve_base(tmp_path, "") == "a" * 40
    assert calls == [("rev-parse", "HEAD^")]
    assert oracle.resolve_base(tmp_path, "b" * 40) == "b" * 40
    assert len(calls) == 1
    monkeypatch.setenv("GITHUB_REF", "refs/heads/other")
    assert oracle.resolve_base(tmp_path, "") == ""
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    assert oracle.resolve_base(tmp_path, "") == ""
    assert len(calls) == 1



def test_postmerge_v21_workflow_does_not_repeat_pr_verification_on_main():
    # The verified source artifact is already accepted before merge; the
    # postmerge main push must not rerun the same long MT-01/pytest suite.
    workflow = (Path(__file__).resolve().parents[1] /
                ".github/workflows/ef02-tests.yml").read_text(encoding="utf-8")
    push = workflow.split("  push:\n", 1)[1].split("  pull_request:\n", 1)[0]
    assert "branches: [ef02-multi-action-implementation]" in push
    assert "main]" not in push
    assert "paths:" not in push



def test_hostops_v3_hosted_queue_is_reviewed_control_not_generic_ci_escape(tmp_path):
    """Permit only the pinned queue YAML and demand exact independent test closure."""
    groups, _, _ = fixture(tmp_path)
    expected = (
        "tests/test_hostops_v3_integration.py",
        "tests/test_pr_merge_gate.py",
        "tests/test_mt01_v21.py",
    )
    for path in expected:
        mk(tmp_path, path)
    decision = select_impact(
        root=tmp_path, groups=groups,
        changed_paths=[".github/workflows/hostops-v3.yml"],
    )
    assert decision.runnable, decision
    assert not decision.missing_mapping
    assert set(decision.selected_tests) == set(expected)
    denied = select_impact(
        root=tmp_path, groups=groups,
        changed_paths=[".github/workflows/unknown-host-ops.yml"],
    )
    assert denied.mode == "HOLD_MAPPING"
    assert ".github/workflows/unknown-host-ops.yml:UNREVIEWED_CI_CONTROL" in denied.missing_mapping


def _v22_manifest_fixture(tmp_path):
    import json
    from ai_commerce.engineering.impact_v21 import validate_component_onboarding_manifest
    old_source = "src/ai_commerce/learning/export.py"
    old_test = "tests/test_prior.py"
    new_source = "src/ai_commerce/fresh/svc.py"
    new_test = "tests/test_fresh_svc.py"
    contract = "contracts/FreshRun.v1.schema.json"
    manifest = "work_items/mt01-components/fresh.json"
    for path in (old_source, old_test, new_source, new_test, contract):
        mk(tmp_path, path)
    values = {
        "schema_version": "MT01ComponentOwner.v1",
        "component": "fresh",
        "sources": [new_source],
        "tests": [new_test],
        "acs": ["FRESH.offline"],
        "consumers": [old_source],
        "contracts": [contract],
    }
    mk(tmp_path, manifest, json.dumps(values))
    change = (new_source, new_test, contract, manifest)
    original = (group("prior", [old_test], [old_source]),)
    context = {
        "manifest_path": manifest,
        "changed_paths": change,
        "base_paths": (old_source, old_test),
        "existing_groups": original,
        "allowed_paths": change,
        "root": tmp_path,
    }
    return validate_component_onboarding_manifest, values, context


def test_v22_manifest_data_only_admission(tmp_path):
    validator, values, context = _v22_manifest_fixture(tmp_path)
    admission = validator(values, **context)
    assert admission["name"] == "fresh"
    assert admission["tests"] == ("tests/test_fresh_svc.py",)
    assert admission["acs"] == ("FRESH.offline",)
    assert len(admission["manifest_sha256"]) == 64
    assert admission["status"] == "VALIDATED_DATA_ONLY_NOT_VERIFICATION_PASS"


def test_v22_manifest_rejects_owner_theft_and_unsafe_changes(tmp_path):
    import copy
    import pytest
    validator, original, ctx = _v22_manifest_fixture(tmp_path)
    for mutate, keyword, code in (
        (lambda p: p.update(component="prior"), {}, "ONBOARD_MANIFEST_LOCATION"),
        (lambda p: p.update(tests=["tests/test_prior.py"]), {}, "ONBOARD_REOWN_OR_NOT_ADDED"),
        (lambda p: p.update(sources=["src/ai_commerce/engineering/worker.py"]), {}, "ONBOARD_UNSAFE_SOURCE_FAMILY"),
        (lambda p: p.update(tests=["tests/../../secrets.py"]), {}, "ONBOARD_UNSAFE_PATH"),
        (lambda p: p.update(acs=["FRESH.offline", "FRESH.offline"]), {}, "ONBOARD_INVALID_ACS"),
        (lambda p: p.update(consumers=["src/ai_commerce/other/hidden.py"]), {}, "ONBOARD_CONSUMER_UNPROVEN"),
        (lambda p: p.update(sources=["src/ai_commerce/fresh/svc.py"]*2), {}, "ONBOARD_INVALID_SOURCES"),
        (lambda p: p.update(argv=["python", "-m", "pytest"]), {}, "ONBOARD_MANIFEST_SHAPE"),
        (lambda p: p.update(schema_version="v999"), {}, "ONBOARD_SCHEMA_VERSION"),
        (lambda p: None, {"allowed_paths": ["src/ai_commerce/fresh/svc.py"]}, "ONBOARD_MANIFEST_NOT_NEW_AND_AUTHORIZED"),
        (lambda p: None, {"base_paths": list(ctx["base_paths"]) + ["tests/test_fresh_svc.py"]}, "ONBOARD_REOWN_OR_NOT_ADDED"),
    ):
        candidate = copy.deepcopy(original)
        mutate(candidate)
        args = dict(ctx)
        args.update(keyword)
        with pytest.raises(ValueError, match=code):
            validator(candidate, **args)


def test_v22_manifest_rejects_missing_or_linked_source(tmp_path, monkeypatch):
    import pytest
    validator, values, ctx = _v22_manifest_fixture(tmp_path)
    source = tmp_path / values["sources"][0]
    source.unlink()
    with pytest.raises(ValueError, match="ONBOARD_FILE_MISSING_OR_LINK"):
        validator(values, **ctx)
    # Cross-platform privilege-independent symlink check (no SeCreateSymbolicLink needed).
    mk(tmp_path, values["sources"][0])
    resolved_source = tmp_path.resolve() / values["sources"][0]
    original_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path, "is_symlink",
        lambda p: p in (source, resolved_source) or original_is_symlink(p),
    )
    with pytest.raises(ValueError, match="ONBOARD_FILE_MISSING_OR_LINK"):
        validator(values, **ctx)
    monkeypatch.setattr(
        Path, "is_symlink",
        lambda p: p in (source.parent, resolved_source.parent) or original_is_symlink(p),
    )
    with pytest.raises(ValueError, match="ONBOARD_UNSAFE_PARENT_LINK"):
        validator(values, **ctx)


def test_v22_manifest_rejects_native_symlink_when_supported(tmp_path, record_property):
    import os
    import pytest
    validator, values, ctx = _v22_manifest_fixture(tmp_path)
    source = tmp_path / values["sources"][0]
    source.unlink()
    try:
        source.symlink_to(tmp_path / "tests/test_prior.py")
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            record_property("NATIVE_SYMLINK_CREATION_UNPROVEN", True)
            pytest.skip("NATIVE_SYMLINK_CREATION_UNPROVEN")
        raise
    with pytest.raises(ValueError, match="ONBOARD_FILE_MISSING_OR_LINK"):
        validator(values, **ctx)


def test_v22_manifest_binding_rejects_untrusted_in_memory_owner(tmp_path):
    import pytest
    validator, values, ctx = _v22_manifest_fixture(tmp_path)
    path = tmp_path / ctx["manifest_path"]
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="ONBOARD_MANIFEST_BYTES_MISMATCH"):
        validator(values, **ctx)


def test_v22_registered_action_onboards_new_component_without_companion_pr(tmp_path):
    from ai_commerce.engineering.minimum_test import file_hashes
    from ai_commerce.engineering.impact_v21 import registered_action_plan
    validator, values, ctx = _v22_manifest_fixture(tmp_path)
    profile = ["python", "-m", "pytest", "tests/test_mt01_v21.py", "-q", "-n", "12"]
    result = registered_action_plan(
        repo=tmp_path, base_sha="a" * 40,
        base_files={p: "baseline" for p in ctx["base_paths"]},
        candidate_files=file_hashes(tmp_path),
        changed_paths=ctx["changed_paths"],
        required_acs=values["acs"], fallback_argv=profile,
        groups=ctx["existing_groups"],
        registered_profiles={
            "mt01-component-onboarding": profile,
            "mt01-prior-tests": ["python", "-m", "pytest",
                                "tests/test_prior.py", "-q", "-n", "12"]},
        allowed_paths=ctx["allowed_paths"])
    assert result["selected_groups"] == ["fresh", "prior"]
    assert result["unknown_acs"] == []
    assert "ONBOARD_CONSUMER_OWNER_CLOSURE" in result["reason_codes"]
    assert all(g["execute"] for g in result["groups"])
    selected = [g for g in result["groups"] if g["group"] == "fresh"]
    assert len(selected) == 1 and selected[0]["execute"]
    binding = selected[0]["binding"]
    assert binding["registered_profile"] == "mt01-component-onboarding"
    assert binding["argv"] == ["python", "-m", "pytest", "tests/test_fresh_svc.py", "-q", "-n", "12"]
    assert len(binding["onboarding_manifest_sha256"]) == 64


def test_v22_onboarding_without_manifest_never_passes(tmp_path):
    from ai_commerce.engineering.minimum_test import file_hashes
    from ai_commerce.engineering.impact_v21 import registered_action_plan
    _, values, ctx = _v22_manifest_fixture(tmp_path)
    (tmp_path / ctx["manifest_path"]).unlink()
    paths = tuple(x for x in ctx["changed_paths"] if x != ctx["manifest_path"])
    profile = ["python", "-m", "pytest", "tests/test_mt01_v21.py", "-q", "-n", "12"]
    plan = registered_action_plan(
        repo=tmp_path, base_sha="b" * 40,
        base_files={p: "baseline" for p in ctx["base_paths"]},
        candidate_files=file_hashes(tmp_path), changed_paths=paths,
        required_acs=values["acs"], fallback_argv=profile,
        groups=ctx["existing_groups"],
        registered_profiles={"mt01-component-onboarding": profile},
        allowed_paths=ctx["allowed_paths"])
    assert any("ONBOARD_EXACTLY_ONE_NEW_MANIFEST_REQUIRED" in x for x in plan["reason_codes"])
    assert all(not entry["execute"] for entry in plan["groups"])


def test_v22_independent_baseline_oracle_requires_new_owner_tests(tmp_path):
    import runpy
    oracle = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                        ".github/scripts/mt01_v21_oracle.py"))
    _, values, ctx = _v22_manifest_fixture(tmp_path)
    new_groups = oracle["independently_reviewed_manifest_groups"](
        repo=tmp_path, changed_paths=set(ctx["changed_paths"]),
        base_paths=set(ctx["base_paths"]),
        base_groups=ctx["existing_groups"])
    assert len(new_groups) == 1 and new_groups[0].name == "fresh"
    present = set(ctx["changed_paths"]) | set(ctx["base_paths"])
    plan = {
        "version": 2, "changed_paths": sorted(ctx["changed_paths"]),
        "selected_groups": ["fresh", "prior"],
        "selected_tests": ["tests/test_fresh_svc.py", "tests/test_prior.py"],
    }
    good, reasons = oracle["check_selection"](
        plan, base_groups=ctx["existing_groups"],
        candidate_groups=new_groups, changed_paths=set(ctx["changed_paths"]),
        present_paths=present)
    assert good, reasons
    plan["selected_tests"] = ["tests/test_fresh_svc.py"]
    good, reasons = oracle["check_selection"](
        plan, base_groups=ctx["existing_groups"],
        candidate_groups=new_groups, changed_paths=set(ctx["changed_paths"]),
        present_paths=present)
    assert not good
    assert "REQUIRED_TEST_OMITTED:tests/test_prior.py" in reasons


def test_v22_independent_baseline_oracle_rejects_manifest_argv(tmp_path):
    import json
    import runpy
    import pytest
    oracle = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                        ".github/scripts/mt01_v21_oracle.py"))
    _, values, ctx = _v22_manifest_fixture(tmp_path)
    values["argv"] = ["sh", "-c", "true"]
    (tmp_path / ctx["manifest_path"]).write_text(json.dumps(values), encoding="utf-8")
    with pytest.raises(ValueError, match="ONBOARD_MANIFEST_UNTRUSTED_FIELDS"):
        oracle["independently_reviewed_manifest_groups"](
            repo=tmp_path, changed_paths=set(ctx["changed_paths"]),
            base_paths=set(ctx["base_paths"]),
            base_groups=ctx["existing_groups"])


def test_v22_ef02_replays_dynamic_argv_against_immutable_git_baseline(tmp_path, monkeypatch):
    """No provider invocation: actual Git baseline + receipt binding replay."""
    import subprocess
    import copy
    from ai_commerce.engineering import minimum_test as mt
    from ai_commerce.engineering.impact_v21 import (
        registered_action_plan, verified_onboarding_binding)
    old_src = "src/ai_commerce/learning/export.py"
    old_test = "tests/test_prior.py"
    mk(tmp_path, old_src)
    mk(tmp_path, old_test)
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, stderr=subprocess.DEVNULL).decode().strip()
    git("init", "-q")
    git("config", "core.autocrlf", "false")
    git("add", ".")
    git("-c", "user.name=MT01", "-c", "user.email=mt01@example.invalid", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    baseline_files = mt.file_hashes(tmp_path)
    _, data, ctx = _v22_manifest_fixture(tmp_path)
    monkeypatch.setattr(mt, "approved_groups", lambda: ctx["existing_groups"])
    ingress = ["python", "-m", "pytest", "tests/test_mt01_v21.py", "-q", "-n", "12"]
    profiles = {
        "mt01-component-onboarding": ingress,
        "mt01-prior-tests": ["python", "-m", "pytest",
                            "tests/test_prior.py", "-q", "-n", "12"]}
    plan = registered_action_plan(
        repo=tmp_path, base_sha=base, base_files=baseline_files,
        candidate_files=mt.file_hashes(tmp_path),
        changed_paths=ctx["changed_paths"],
        required_acs=data["acs"], fallback_argv=ingress,
        groups=ctx["existing_groups"], registered_profiles=profiles,
        allowed_paths=ctx["allowed_paths"])
    binding = next(g["binding"] for g in plan["groups"] if g["group"] == "fresh")
    kwargs = dict(workspace=tmp_path, binding=binding,
                  changed_paths=ctx["changed_paths"],
                  allowed_paths=ctx["allowed_paths"], base_sha=base,
                  registered_profiles=profiles, expected_group="fresh")
    assert verified_onboarding_binding(**kwargs)
    assert not verified_onboarding_binding(**{**kwargs, "expected_group": "prior"})
    copied = copy.deepcopy(binding)
    copied["argv"] = ["python", "-m", "pytest", "tests", "-q", "-n", "12"]
    assert not verified_onboarding_binding(**{**kwargs, "binding": copied})
    assert not verified_onboarding_binding(**{**kwargs,
           "allowed_paths": ("tests/test_prior.py",)})


def test_v22_existing_owner_binding_replays_with_new_owner_on_same_candidate(tmp_path, monkeypatch):
    """Regression #276: persisted A17.2 and new A17.3 share one proof graph.

    EF01 executed both groups. EF02 must replay selected_impact_tests with
    the newly validated candidate owner even for the persisted owner, without
    trusting candidate-supplied test commands or weakening SHA/ACL gates.
    """
    import copy
    import json
    import subprocess
    from ai_commerce.engineering import minimum_test as mt
    from ai_commerce.engineering.impact_v21 import (
        registered_action_plan, verified_onboarding_binding)

    _, old_manifest, ctx = _v22_manifest_fixture(tmp_path)
    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=tmp_path, stderr=subprocess.DEVNULL).decode().strip()
    git("init", "-q")
    git("config", "core.autocrlf", "false")
    git("add", ".")
    git("-c", "user.name=MT01", "-c", "user.email=mt01@example.invalid",
        "commit", "-qm", "main with persisted first owner")
    base_sha = git("rev-parse", "HEAD")
    base_files = mt.file_hashes(tmp_path)
    monkeypatch.setattr(mt, "approved_groups", lambda: ctx["existing_groups"])

    new_source = "src/ai_commerce/newer/service.py"
    new_test = "tests/test_newer.py"
    new_contract = "contracts/Newer.v1.schema.json"
    new_path = "work_items/mt01-components/newer.json"
    new_manifest = {
        "schema_version": "MT01ComponentOwner.v1", "component": "newer",
        "sources": [new_source], "tests": [new_test],
        "acs": ["NEWER.offline"], "consumers": old_manifest["sources"],
        "contracts": [new_contract],
    }
    for path in (new_source, new_test, new_contract):
        mk(tmp_path, path)
    mk(tmp_path, new_path, json.dumps(new_manifest))
    changed = [new_source, new_test, new_contract, new_path]
    ingress = ["python", "-m", "pytest", "tests/test_mt01_v21.py", "-q", "-n", "12"]
    profiles = {"mt01-component-onboarding": ingress,
                "mt01-prior-tests": ["python", "-m", "pytest",
                                   "tests/test_prior.py", "-q", "-n", "12"]}
    plan = registered_action_plan(
        repo=tmp_path, base_sha=base_sha, base_files=base_files,
        candidate_files=mt.file_hashes(tmp_path), changed_paths=changed,
        required_acs=new_manifest["acs"], fallback_argv=ingress,
        groups=ctx["existing_groups"], registered_profiles=profiles,
        allowed_paths=changed)
    assert plan["impact_v21"]["mode"] in ("TARGETED", "AFFECTED")
    assert set(plan["selected_groups"]) == {"fresh", "newer"}
    assert all(entry["state"] == "EXECUTE" for entry in plan["groups"])
    persisted = next(entry["binding"] for entry in plan["groups"]
                     if entry["group"] == "fresh")
    novel = next(entry["binding"] for entry in plan["groups"]
                 if entry["group"] == "newer")
    kw = dict(workspace=tmp_path, changed_paths=changed,
              allowed_paths=changed, base_sha=base_sha,
              registered_profiles=profiles)
    assert verified_onboarding_binding(
        **kw, binding=persisted, expected_group="fresh")
    assert verified_onboarding_binding(
        **kw, binding=novel, expected_group="newer")

    # No accidental test omission, wrong owner or wrong source hash may pass.
    modified = copy.deepcopy(persisted)
    modified["selected_impact_tests"] = [new_test]
    assert not verified_onboarding_binding(
        **kw, binding=modified, expected_group="fresh")
    assert not verified_onboarding_binding(
        **kw, binding=persisted, expected_group="newer")
    assert not verified_onboarding_binding(
        **{**kw, "allowed_paths": [new_source]}, binding=persisted,
        expected_group="fresh")
    # An altered new-owner declaration invalidates the persisted owner's
    # original receipt, even though its committed manifest itself is intact.
    (tmp_path / new_path).write_text('{"untrusted":true}', encoding="utf-8")
    assert not verified_onboarding_binding(
        **kw, binding=persisted, expected_group="fresh")


def test_v22_ef02_receipt_diagnostics_fail_closed_without_private_details(tmp_path):
    """Missing/falsified evidence emits only reviewed condition codes."""
    from ai_commerce.remote.worker import _verified_receipt_evidence

    args = dict(root=tmp_path, workspace=tmp_path,
                source_sha="a" * 40, sources=[], profiles={})
    reasons = []
    assert not _verified_receipt_evidence({}, **args, diagnostics=reasons)
    assert reasons == ["RECEIPT_EVIDENCE_UNAVAILABLE"]
    reasons = []
    assert not _verified_receipt_evidence(
        {"evidence_files": {}, "evidence_sha256": {},
         "verify_completed": True, "provider_return_determinate": True},
        **args, diagnostics=reasons)
    assert reasons == ["RECEIPT_PROVENANCE_INCOMPLETE"]


def test_v22_manifest_respects_authorized_directory_prefixes(tmp_path):
    validator, data, context = _v22_manifest_fixture(tmp_path)
    allowed = ("src/ai_commerce/fresh", "tests", "contracts",
               "work_items/mt01-components")
    admitted = validator(data, **{**context, "allowed_paths": allowed})
    assert admitted["name"] == "fresh"
    assert admitted["status"] == "VALIDATED_DATA_ONLY_NOT_VERIFICATION_PASS"


def test_v22_pr_ci_cancels_only_superseded_pull_requests():
    workflow = (Path(__file__).resolve().parents[1] /
                ".github/workflows/ef02-tests.yml").read_text(encoding="utf-8")
    assert "concurrency:" in workflow
    assert "github.event.pull_request.number || github.ref" in workflow
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in workflow
    assert "branches: [ef02-multi-action-implementation]" in workflow
    assert "steps.ef02_proof.outputs.verified != 'true'" in workflow


def test_v22_cold_component_one_pr_offline_canary(tmp_path, monkeypatch):
    """A17-before-prereg analogue: Git base lacks owner; one candidate adds code,
    test, contract and data-only manifest; EF02, CI oracle and pytest agree.
    No provider invocation, network, GH PR or write to the real repo.
    """
    import base64
    import hashlib
    import json
    import os
    import runpy
    import subprocess
    import sys
    from ai_commerce.engineering import minimum_test as mt
    from ai_commerce.engineering.impact_v21 import (
        registered_action_plan, verified_onboarding_binding, candidate_onboarding_groups)
    from ai_commerce.engineering.impact_v21 import select_impact
    from ai_commerce.engineering.minimum_test import file_hashes

    old_src = "src/ai_commerce/learning/export.py"
    old_test = "tests/test_prior.py"
    new_src = "src/ai_commerce/fresh/svc.py"
    new_test = "tests/test_fresh_svc.py"
    contract = "contracts/FreshRun.v1.schema.json"
    manifest = "work_items/mt01-components/fresh.json"
    mk(tmp_path, old_src, "def handle(value):\n    return value + 1\n")
    mk(tmp_path, old_test,
       'import runpy\ndef test_prior():\n'
       '    assert runpy.run_path("src/ai_commerce/learning/export.py")["handle"](7) == 8\n')
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path,
                                       stderr=subprocess.DEVNULL).decode().strip()
    git("init", "-q")
    git("config", "core.autocrlf", "false")
    git("add", ".")
    git("-c", "user.name=MT01", "-c", "user.email=mt01@example.invalid",
        "commit", "-qm", "base without new owner")
    base_sha = git("rev-parse", "HEAD")
    baseline_files = file_hashes(tmp_path)

    mk(tmp_path, new_src, "def deliver():\n    return 7\n")
    mk(tmp_path, new_test,
       'import runpy\ndef test_new_and_consumer():\n'
       '    value = runpy.run_path("src/ai_commerce/fresh/svc.py")["deliver"]()\n'
       '    assert runpy.run_path("src/ai_commerce/learning/export.py")["handle"](value) == 8\n')
    mk(tmp_path, contract, '{"type":"object"}\n')
    manifest_data = {
        "schema_version": "MT01ComponentOwner.v1",
        "component": "fresh", "sources": [new_src],
        "tests": [new_test], "acs": ["FRESH.offline"],
        "consumers": [old_src], "contracts": [contract],
    }
    raw = json.dumps(manifest_data, sort_keys=True).encode()
    mk(tmp_path, manifest, raw.decode())
    changed = [new_src, new_test, contract, manifest]
    old_groups = (group("prior", [old_test], [old_src]),)
    monkeypatch.setattr(mt, "approved_groups", lambda: old_groups)
    ingress = ["python", "-m", "pytest", "tests/test_mt01_v21.py", "-q", "-n", "12"]
    profiles = {"mt01-component-onboarding": ingress,
                "mt01-prior-tests": ["python", "-m", "pytest", old_test, "-q", "-n", "12"]}
    plan = registered_action_plan(
        repo=tmp_path, base_sha=base_sha, base_files=baseline_files,
        candidate_files=file_hashes(tmp_path), changed_paths=changed,
        required_acs=manifest_data["acs"], fallback_argv=ingress,
        groups=old_groups, registered_profiles=profiles, allowed_paths=changed)
    assert plan["selected_groups"] == ["fresh", "prior"]
    assert not plan["fallback"]
    assert not plan["unknown_acs"]
    assert all(item["execute"] for item in plan["groups"])
    new_binding = next(item["binding"] for item in plan["groups"]
                       if item["group"] == "fresh")
    assert verified_onboarding_binding(
        workspace=tmp_path, binding=new_binding, changed_paths=changed,
        allowed_paths=changed, base_sha=base_sha, registered_profiles=profiles,
        expected_group="fresh")

    selected = select_impact(
        root=tmp_path, changed_paths=changed,
        groups=(*old_groups, *candidate_onboarding_groups(
            root=tmp_path, changed_paths=changed,
            base_paths=list(baseline_files), existing_groups=old_groups,
            allowed_paths=changed)), base_sha=base_sha)
    assert selected.runnable
    assert set(selected.selected_tests) == {new_test, old_test}
    oracle = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                ".github/scripts/mt01_v21_oracle.py"))
    independent_groups = oracle["independently_reviewed_manifest_groups"](
        repo=tmp_path, changed_paths=set(changed),
        base_paths=set(baseline_files), base_groups=old_groups)
    valid, reasons = oracle["check_selection"](
        {"version": 2, "changed_paths": changed,
         "selected_groups": list(selected.selected_groups),
         "selected_tests": list(selected.selected_tests)},
        base_groups=old_groups, candidate_groups=independent_groups,
        changed_paths=set(changed), present_paths=set(file_hashes(tmp_path)))
    assert valid, reasons

    # Real collection and execution of both product and legacy consumer
    # tests, separate from the registry binding's fixed 12-worker request.
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    for key in ("PYTEST_PLUGINS", "AI_COMMERCE_MT01_JUNIT_PATH", "PYTEST_ADDOPTS"):
        env.pop(key, None)
    execution = subprocess.run(
        [sys.executable, "-m", "pytest", new_test, old_test, "-q"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert execution.returncode == 0, (execution.stdout, execution.stderr)
    assert "2 passed" in execution.stdout


def test_v22_committed_component_owner_persists_in_followup_pr(tmp_path, monkeypatch):
    """After a one-PR new owner is merged, next source-only PR stays targeted."""
    import subprocess
    import runpy
    import pytest
    from ai_commerce.engineering import minimum_test as mt
    from ai_commerce.engineering.impact_v21 import (
        load_baseline_component_owner_records, registered_action_plan,
        verified_onboarding_binding, select_impact)

    _, data, ctx = _v22_manifest_fixture(tmp_path)
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path,
                                       stderr=subprocess.DEVNULL).decode().strip()
    git("init", "-q")
    git("config", "core.autocrlf", "false")
    git("add", ".")
    git("-c", "user.name=MT01", "-c", "user.email=mt01@example.invalid",
        "commit", "-qm", "baseline with already reviewed manifest owner")
    base = git("rev-parse", "HEAD")
    base_files = mt.file_hashes(tmp_path)
    old_groups = ctx["existing_groups"]
    monkeypatch.setattr(mt, "approved_groups", lambda: old_groups)
    records = load_baseline_component_owner_records(
        root=tmp_path, base_sha=base, existing_groups=old_groups)
    assert len(records) == 1 and records[0]["group"].name == "fresh"

    changed = data["sources"][0]
    mk(tmp_path, changed, "def improved():\n    return 'after-onboarding'\n")
    ingress = ["python", "-m", "pytest", "tests/test_mt01_v21.py", "-q", "-n", "12"]
    profiles = {"mt01-component-onboarding": ingress,
                "mt01-prior-tests": ["python", "-m", "pytest",
                                    "tests/test_prior.py", "-q", "-n", "12"]}
    plan = registered_action_plan(
        repo=tmp_path, base_sha=base, base_files=base_files,
        candidate_files=mt.file_hashes(tmp_path),
        changed_paths=[changed], required_acs=data["acs"],
        fallback_argv=ingress, groups=old_groups,
        registered_profiles=profiles, allowed_paths=[changed])
    assert set(plan["selected_groups"]) == {"fresh", "prior"}
    assert plan["unknown_acs"] == []
    assert not plan["fallback"]
    assert all(g["execute"] for g in plan["groups"])
    binding = next(g["binding"] for g in plan["groups"] if g["group"] == "fresh")
    assert verified_onboarding_binding(
        workspace=tmp_path, binding=binding, changed_paths=[changed],
        allowed_paths=[changed], base_sha=base,
        registered_profiles=profiles, expected_group="fresh")
    independent = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                    ".github/scripts/mt01_v21_oracle.py"))
    reviewed = independent["trusted_baseline_manifest_groups"](
        repo=tmp_path, base_sha=base, base_groups=old_groups)
    assert len(reviewed) == 1 and reviewed[0].name == "fresh"
    selected = select_impact(
        root=tmp_path, changed_paths=[changed],
        groups=(*old_groups, *reviewed), base_sha=base)
    assert set(selected.selected_tests) == {
        "tests/test_prior.py", "tests/test_fresh_svc.py"}
    good, reasons = independent["check_selection"](
        {"version": 2, "changed_paths": [changed],
         "selected_tests": list(selected.selected_tests),
         "selected_groups": list(selected.selected_groups)},
        base_groups=(*old_groups, *reviewed), candidate_groups=(),
        changed_paths={changed}, present_paths=set(mt.file_hashes(tmp_path)))
    assert good, reasons

    # Replacing an immutable baseline manifest is not a new registration.
    manifest = tmp_path / ctx["manifest_path"]
    manifest.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="ONBOARD_BASELINE_MANIFEST_DRIFT"):
        load_baseline_component_owner_records(
            root=tmp_path, base_sha=base, existing_groups=old_groups)
    with pytest.raises(ValueError, match="BASELINE_OWNER_MANIFEST_CHANGED"):
        independent["trusted_baseline_manifest_groups"](
            repo=tmp_path, base_sha=base, base_groups=old_groups)


def test_issue_ingress_and_skipped_cleanup_reviewed_safety_contract():
    """Personal is the only live HostOps route; EF02 and cleanup stay reviewed."""
    from ai_commerce.engineering.impact_v21 import CONTROL_TESTS

    root = Path(__file__).resolve().parents[1]
    expected = (
        ".github/workflows/issue-ingress.yml",
        ".github/workflows/actions-skipped-cleanup.yml",
    )
    for path in expected:
        assert path in CONTROL_TESTS
        assert (root / path).is_file()
        assert "tests/test_mt01_v21.py" in CONTROL_TESTS[path]

    ingress = (root / expected[0]).read_text(encoding="utf-8")
    assert "types: [opened, labeled]" in ingress
    assert "uses: ./.github/workflows/ef02-batch.yml" in ingress
    assert "  hostops-personal:" in ingress
    assert "APPROVE WRITE #" in ingress
    assert "github.event.repository.full_name == 'trung-via/ai-commerce'" in ingress
    for old in ("hostops-readonly.yml", "hostops-v2.yml", "hostops-v3.yml",
                "hostops-ci.yml", "hostops-v2-ci.yml"):
        assert not (root / ".github/workflows" / old).exists()
        assert "uses: ./.github/workflows/" + old not in ingress
        assert ".github/workflows/" + old in CONTROL_TESTS
    called = (root / ".github/workflows/ef02-batch.yml").read_text(encoding="utf-8")
    assert "  workflow_call:" in called

    cleanup = (root / expected[1]).read_text(encoding="utf-8")
    for old in ("hostops-readonly.yml", "hostops-v2.yml", "hostops-v3.yml"):
        assert old not in cleanup
    for required in (
        "status:'skipped'", "row.status !== 'completed'",
        "row.conclusion !== 'skipped'", "row.run_attempt !== 1",
        "Date.parse(row.updated_at) > cutoff",
        "jobs.jobs.every(j=>", "j.conclusion === 'skipped'",
        "j.runner_id === null", "j.steps.length === 0",
        "artifacts.total_count !== 0", "const maxChecks = 200",
        "first.total_count >= 1000", "remaining_unchecked",
        "actions: read", "actions: write", "dry_run:!apply",
        "possible_command_or_unresolved_obligation",
        "unreviewed_ingress_predicates",
        "skipped-cleanup-receipt.json", "skipped-cleanup-results.json",
        "on:\n  workflow_dispatch:\n  push:",
        "context.ref !== 'refs/heads/main'",
        "status===204 && missing", "if-no-files-found: error",
    ):
        assert required in cleanup, required
    assert cleanup.index("Retain exact pre-delete evidence") < cleanup.index("deleteWorkflowRun")
    assert "if: steps.plan.outputs.apply == 'true'" in cleanup
    assert "CLEANUP_APPLY_NOT_AUTHORIZED" in cleanup
    assert "await prove(github,context,candidate.proof.run,audit.cutoff)" in cleanup
    assert "JSON.stringify(current) !== JSON.stringify(candidate)" in cleanup
    # No unconditional pacing or DELETE retry; only bounded post-204 presence readback.
    assert cleanup.count("setTimeout") == 1
    assert "if (status!==204 || read===2) break;" in cleanup
    assert "for (let read=0; read<3; read++)" in cleanup


def test_skipped_cleanup_proof_rejects_unresolved_and_nonempty(tmp_path):
    """Execute the real inline proof against fake GitHub; never call live API."""
    import json
    import subprocess
    from textwrap import dedent

    root = Path(__file__).resolve().parents[1]
    source = (root / ".github/workflows/actions-skipped-cleanup.yml").read_text(encoding="utf-8")
    proof = dedent(source.split("// PROOF_BEGIN\n", 1)[1].split("            // PROOF_END", 1)[0])
    import re
    reviewed = json.loads(re.search(r"const reviewed = (\[.*\]);", proof).group(1))
    # Build a fixture from the frozen reviewed predicates, not mutable main.
    ingress = (
        'name: AI Commerce Issue ingress (EF02 / HostOps Personal)\n'
        'run-name: "${{ github.event.issue.title }} (#${{ github.event.issue.number }}, ${{ github.event.action }})"\n'
        'on:\n  issues:\n    types: [opened, labeled]\n  issue_comment:\n    types: [created]\njobs:\n'
        + ''.join(f'  {name}:\n    if: >-\n      {predicate}\n    runs-on: windows-latest\n'
                  for name, predicate in reviewed)
    )
    script = proof + "\nconst ingress = " + json.dumps(ingress) + ";\n" + r"""
const assert = require('assert');
const context = {repo:{owner:'trung-via',repo:'ai-commerce'},runId:999};
const cutoff = Date.parse('2026-12-13T03:00:00Z');
const repository = {id:1435558901,full_name:'trung-via/ai-commerce'};
const row = {id:123,workflow_id:405242924,run_attempt:1,status:'completed',conclusion:'skipped',
  path:'.github/workflows/issue-ingress.yml',event:'issue_comment',display_title:'Normal PR (#12, created)',
  head_sha:'a'.repeat(40),head_branch:'main',created_at:'2026-12-13T01:00:00Z',updated_at:'2026-12-13T01:00:01Z'};
const run = {...row,repository,head_repository:repository};
const job = {id:456,run_id:123,run_attempt:1,head_sha:row.head_sha,status:'completed',
  conclusion:'skipped',runner_id:null,runner_name:null,steps:[],name:'ef02'};
let jobRows = [job], artifactCount=0, src=ingress, issueTitle='Normal PR', readRun=run;
const gh = {rest:{actions:{
  getWorkflowRun:async()=>({data:readRun}),
  listJobsForWorkflowRunAttempt:async()=>({data:{total_count:jobRows.length,jobs:jobRows}}),
  listWorkflowRunArtifacts:async()=>({data:{total_count:artifactCount,artifacts:artifactCount?[{}]:[]}})
},repos:{getContent:async()=>({data:{type:'file',sha:'b'.repeat(40),content:Buffer.from(src).toString('base64')}})},
issues:{get:async()=>({data:{number:12,title:issueTitle,pull_request:{}}})}}};
(async()=>{
  let r=await prove(gh,context,row,cutoff);assert(r.proof,JSON.stringify(r));
  jobRows=[{...job,steps:[{name:'ran'}]}];assert(!(await prove(gh,context,row,cutoff)).proof);jobRows=[job];
  jobRows=[{...job,runner_id:7}];assert(!(await prove(gh,context,row,cutoff)).proof);jobRows=[job];
  artifactCount=1;assert(!(await prove(gh,context,row,cutoff)).proof);artifactCount=0;
  assert(!(await prove(gh,context,{...row,run_attempt:2},cutoff)).proof);
  assert(!(await prove(gh,context,{...row,conclusion:'success'},cutoff)).proof);
  assert(!(await prove(gh,context,{...row,id:999},cutoff)).proof);
  src=ingress.replace("startsWith(github.event.issue.title, '[EF02]')","true");
  assert(!(await prove(gh,context,row,cutoff)).proof);src=ingress;
  issueTitle='[EF02] unfinished';
  const cmd={...row,event:'issues',display_title:'[EF02] unfinished (#12, opened)'};
  readRun={...cmd,repository,head_repository:repository};
  assert.equal((await prove(gh,context,cmd,cutoff)).reason,'possible_command_or_unresolved_obligation');
  issueTitle='Normal PR';readRun=run;
  assert(!(await prove(gh,context,row,Date.parse('2026-12-12T00:00:00Z'))).proof);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    harness = tmp_path / "cleanup-proof.js"
    harness.write_text(script, encoding="utf-8")
    result = subprocess.run(["node", str(harness)], capture_output=True, text=True, cwd=tmp_path)
    assert result.returncode == 0, result.stderr



def test_skipped_cleanup_plan_pagination_and_apply_mock(tmp_path):
    """Run both actual workflow scripts with mocked API and local receipts."""
    import json
    import subprocess
    from textwrap import dedent

    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github/workflows/actions-skipped-cleanup.yml").read_text(encoding="utf-8")
    plan = dedent(workflow.split("          script: |\n", 1)[1].split("      - name: Retain exact pre-delete evidence", 1)[0])
    apply = dedent(workflow.split("      - name: Apply only verified empty runs", 1)[1].split("          script: |\n", 1)[1].split("      - name: Retain deletion readback receipt", 1)[0])
    script = "const plan = " + json.dumps(plan) + ";\nconst apply = " + json.dumps(apply) + ";\n" + r"""
const assert=require('assert'),fs=require('fs'),path=require('path');
const AsyncFunction=Object.getPrototypeOf(async function(){}).constructor;
const run=(code,gh,ctx,core,req=require)=>new AsyncFunction('github','context','core','require',code)(gh,ctx,core,req);
const ctx={repo:{owner:'trung-via',repo:'ai-commerce'},ref:'refs/heads/main',runId:99999,eventName:'workflow_dispatch'};
process.env.GITHUB_RUN_ATTEMPT='1';
Date.now=()=>Date.parse('2026-12-13T03:00:00Z');
const start=Date.parse('2026-10-27T10:11:27Z');
const rows=Array.from({length:2505},(_,i)=>({id:i+1,path:'.github/workflows/unreviewed.yml',created_at:new Date(start+i*1500000).toISOString()}));
let outputs={},calls=0,deletes=0;
const core={setOutput:(k,v)=>outputs[k]=v,info:()=>{},setFailed:()=>{}};
const gh={rest:{repos:{get:async()=>({data:{id:1435558901,created_at:new Date(start).toISOString()}})},
actions:{listWorkflowRunsForRepo:async(q)=>{
  calls++;
  const [lo,hi]=q.created.split('..').map(Date.parse);
  const list=rows.filter(x=>Date.parse(x.created_at)>=lo&&Date.parse(x.created_at)<=hi);
  return {data:{total_count:Math.min(1000,list.length),workflow_runs:list.slice((q.page-1)*100,q.page*100)}};
},deleteWorkflowRun:async()=>{deletes++;return {status:204};}}}};
(async()=>{
  await run(plan,gh,ctx,core);
  const receipt=JSON.parse(fs.readFileSync('skipped-cleanup-receipt.json'));
  assert.equal(receipt.scanned,2505);assert.equal(receipt.preserved.length,2505);
  assert.equal(receipt.incomplete_ranges.length,0);assert(calls>25);
  assert.equal(outputs.apply,'false');assert.equal(deletes,0);
  await assert.rejects(()=>run(apply,gh,ctx,core),/CLEANUP_APPLY_NOT_AUTHORIZED/);
  const candidate={id:7,reason:'proof',proof:{run:{id:7}}};
  const next={id:8,reason:'proof',proof:{run:{id:8}}};
  const audit={run_id:ctx.runId,attempt:1,dry_run:false,cutoff:Date.now(),candidates:[candidate,next],remaining_unchecked:0,incomplete_ranges:[]};
  const applyCtx={...ctx,eventName:'schedule'};
  fs.writeFileSync('skipped-cleanup-receipt.json',JSON.stringify(audit));
  let waits=[];
  const req=x=>x.endsWith('skipped-cleanup-proof.js')?async(_g,_c,row)=>row.id===7?candidate:next:
    x==='node:timers/promises'?{setTimeout:async ms=>{waits.push(ms);}}:require(x);
  gh.rest.actions.getWorkflowRun=async()=>{throw Object.assign(new Error('missing'),{status:404});};
  await run(apply,gh,applyCtx,core,req);
  let result=JSON.parse(fs.readFileSync('skipped-cleanup-results.json'));
  assert.deepEqual(result.deleted,[7,8]);assert.equal(deletes,2);assert.deepEqual(waits,[]);
  // Observed incident: 204, still present twice, then 404; never resend DELETE.
  deletes=0;waits=[];let reads=0;
  gh.rest.actions.getWorkflowRun=async()=>{reads++;if(reads<=2)return {data:{id:7}};throw Object.assign(new Error('missing'),{status:404});};
  await run(apply,gh,applyCtx,core,req);
  result=JSON.parse(fs.readFileSync('skipped-cleanup-results.json'));
  assert.deepEqual(result.deleted,[7,8]);assert.equal(deletes,2);assert.equal(reads,4);assert.deepEqual(waits,[1000,2000]);
  // Persistent presence remains UNKNOWN and halts the batch.
  deletes=0;waits=[];reads=0;gh.rest.actions.getWorkflowRun=async()=>{reads++;return {data:{id:7}};};
  await run(apply,gh,applyCtx,core,req);
  result=JSON.parse(fs.readFileSync('skipped-cleanup-results.json'));
  assert.equal(deletes,1);assert.equal(reads,3);assert.deepEqual(waits,[1000,2000]);assert.equal(result.unknown.length,1);assert.equal(result.remaining_unchecked,1);
  // Rate-limited GET after 204 is not retried; no further delete.
  deletes=0;waits=[];reads=0;gh.rest.actions.getWorkflowRun=async()=>{reads++;throw Object.assign(new Error('limited'),{status:429});};
  await run(apply,gh,applyCtx,core,req);
  result=JSON.parse(fs.readFileSync('skipped-cleanup-results.json'));
  assert.equal(deletes,1);assert.equal(reads,1);assert.deepEqual(waits,[]);assert.equal(result.unknown.length,1);
  // Ambiguous DELETE is not retried even if readback reports absence.
  deletes=0;waits=[];gh.rest.actions.getWorkflowRun=async()=>{throw Object.assign(new Error('missing'),{status:404});};
  gh.rest.actions.deleteWorkflowRun=async()=>{deletes++;throw Error('ambiguous');};
  await run(apply,gh,applyCtx,core,req);
  result=JSON.parse(fs.readFileSync('skipped-cleanup-results.json'));
  assert.equal(deletes,1);assert.deepEqual(waits,[]);assert.equal(result.unknown.length,1);assert.equal(result.remaining_unchecked,1);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    harness = tmp_path / "cleanup-plan-apply.js"
    harness.write_text(script, encoding="utf-8")
    result = subprocess.run(["node", str(harness)], capture_output=True, text=True, cwd=tmp_path)
    assert result.returncode == 0, result.stderr


def _v22_two_baseline_owners_in_git(tmp_path, *, cyclic=False, ghost=False):
    """A lexically earlier manifest consumes a later reviewed source owner."""
    import json
    import subprocess
    _, original, ctx = _v22_manifest_fixture(tmp_path)
    dependent_source = "src/ai_commerce/aa_dependent/client.py"
    dependent_test = "tests/test_aa_dependent.py"
    dependent_path = "work_items/mt01-components/aa-dependent.json"
    mk(tmp_path, dependent_source, "def value():\n    return 2\n")
    mk(tmp_path, dependent_test, "def test_dep():\n    assert True\n")
    dependent = {
        "schema_version": "MT01ComponentOwner.v1",
        "component": "aa-dependent",
        "sources": [dependent_source],
        "tests": [dependent_test],
        "acs": ["AA_DEPENDENT.offline"],
        "consumers": [original["sources"][0]],
        "contracts": [],
    }
    mk(tmp_path, dependent_path, json.dumps(dependent))
    if cyclic or ghost:
        original["consumers"].append(
            dependent_source if cyclic else "src/ai_commerce/unknown/ghost.py")
        (tmp_path / ctx["manifest_path"]).write_text(
            json.dumps(original), encoding="utf-8")
    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=tmp_path, stderr=subprocess.DEVNULL).decode().strip()
    git("init", "-q")
    git("config", "core.autocrlf", "false")
    git("add", ".")
    git("-c", "user.name=MT01", "-c", "user.email=mt01@example.invalid",
        "commit", "-qm", "fixture with dependency-ordered owner manifests")
    return git("rev-parse", "HEAD"), ctx["existing_groups"]


def test_v22_baseline_owner_dependency_order_beats_lexicographic_order(tmp_path, monkeypatch):
    import runpy
    import subprocess
    from ai_commerce.engineering.impact_v21 import load_baseline_component_owner_records
    base, old_groups = _v22_two_baseline_owners_in_git(tmp_path)
    actual_run = subprocess.run
    calls = []
    def observe_git(argv, *args, **kwargs):
        calls.append(tuple(argv))
        return actual_run(argv, *args, **kwargs)
    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "run", observe_git)
        records = load_baseline_component_owner_records(
            root=tmp_path, base_sha=base, existing_groups=old_groups)
    assert calls == [
        ("git", "ls-tree", "-r", "-l", "-z", base),
        ("git", "cat-file", "--batch"),
    ]
    assert [item["group"].name for item in records] == [
        "fresh", "aa-dependent"]
    oracle = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                ".github/scripts/mt01_v21_oracle.py"))
    calls.clear()
    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "run", observe_git)
        independent = oracle["trusted_baseline_manifest_groups"](
            repo=tmp_path, base_sha=base, base_groups=old_groups)
    assert calls == [
        ("git", "-C", str(tmp_path), "ls-tree", "-r", "-l", "-z", base),
        ("git", "-C", str(tmp_path), "cat-file", "--batch"),
    ]
    assert [item.name for item in independent] == [
        "fresh", "aa-dependent"]
    assert [g.tests for g in independent] == [
        ("tests/test_fresh_svc.py",), ("tests/test_aa_dependent.py",)]


def test_v22_baseline_batch_truncated_output_fails_closed(tmp_path, monkeypatch):
    import subprocess
    import pytest
    from ai_commerce.engineering.impact_v21 import load_baseline_component_owner_records
    base, old_groups = _v22_two_baseline_owners_in_git(tmp_path)
    actual_run = subprocess.run
    def truncated(argv, *args, **kwargs):
        result = actual_run(argv, *args, **kwargs)
        if tuple(argv) == ("git", "cat-file", "--batch"):
            result.stdout = result.stdout[:-1]
        return result
    monkeypatch.setattr(subprocess, "run", truncated)
    with pytest.raises(ValueError, match="ONBOARD_BASE_TREE_UNAVAILABLE"):
        load_baseline_component_owner_records(
            root=tmp_path, base_sha=base, existing_groups=old_groups)


def test_independent_baseline_batch_rejects_incomplete_or_inconsistent_git_bytes(tmp_path, monkeypatch):
    import runpy
    import subprocess
    import pytest

    base, old_groups = _v22_two_baseline_owners_in_git(tmp_path)
    oracle = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                ".github/scripts/mt01_v21_oracle.py"))
    actual_run = subprocess.run
    for fault in ("short", "extra", "reordered", "same-size mutation"):
        def corrupt_git(argv, *args, **kwargs):
            if tuple(argv[-2:]) != ("cat-file", "--batch"):
                return actual_run(argv, *args, **kwargs)
            if fault == "reordered":
                oids = kwargs["input"].splitlines()
                kwargs["input"] = b"\n".join(reversed(oids)) + b"\n"
            result = actual_run(argv, *args, **kwargs)
            if fault == "short":
                result.stdout = result.stdout[:-1]
            elif fault == "extra":
                result.stdout += b"\n"
            elif fault == "same-size mutation":
                start = result.stdout.index(b"\n") + 1
                result.stdout = result.stdout[:start] + b"!" + result.stdout[start + 1:]
            return result

        with monkeypatch.context() as mp:
            mp.setattr(subprocess, "run", corrupt_git)
            with pytest.raises(ValueError, match="BASELINE_OWNER_MANIFEST_UNAVAILABLE"):
                oracle["trusted_baseline_manifest_groups"](
                    repo=tmp_path, base_sha=base, base_groups=old_groups)


def test_v22_baseline_dependency_cycle_stays_denied_by_planner_and_oracle(tmp_path):
    import runpy
    import pytest
    from ai_commerce.engineering.impact_v21 import load_baseline_component_owner_records
    base, old_groups = _v22_two_baseline_owners_in_git(tmp_path, cyclic=True)
    with pytest.raises(ValueError, match="ONBOARD_BASELINE_DEPENDENCY_CYCLE"):
        load_baseline_component_owner_records(
            root=tmp_path, base_sha=base, existing_groups=old_groups)
    oracle = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                ".github/scripts/mt01_v21_oracle.py"))
    with pytest.raises(ValueError, match="BASELINE_OWNER_DEPENDENCY_CYCLE"):
        oracle["trusted_baseline_manifest_groups"](
            repo=tmp_path, base_sha=base, base_groups=old_groups)


def test_v22_baseline_unowned_consumer_never_silently_admitted(tmp_path):
    import runpy
    import pytest
    from ai_commerce.engineering.impact_v21 import load_baseline_component_owner_records
    base, old_groups = _v22_two_baseline_owners_in_git(tmp_path, ghost=True)
    with pytest.raises(ValueError, match="ONBOARD_CONSUMER_UNPROVEN"):
        load_baseline_component_owner_records(
            root=tmp_path, base_sha=base, existing_groups=old_groups)
    oracle = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                ".github/scripts/mt01_v21_oracle.py"))
    with pytest.raises(ValueError, match="BASELINE_OWNER_CLOSURE_MISSING"):
        oracle["trusted_baseline_manifest_groups"](
            repo=tmp_path, base_sha=base, base_groups=old_groups)

def test_d5_attended_cdp_script_control_map_and_independent_oracle(tmp_path):
    """Only exact D5 operator script selects its mandatory regression closure."""
    import runpy
    from ai_commerce.engineering.impact_v21 import CONTROL_TESTS, select_impact
    path = "scripts/AI-Commerce-D5-Attended-CDP.ps1"
    required = {
        "tests/test_ef02_d5_chrome_acquisition.py", "tests/test_minimum_test.py",
        "tests/test_mt01_v21.py", "tests/test_pr_merge_gate.py",
    }
    assert set(CONTROL_TESTS[path]) == required
    for p in required:
        mk(tmp_path, p, "# synthetic registered test file\n")
    mk(tmp_path, path, "# synthetic PowerShell control only\n")
    plan = select_impact(root=tmp_path, changed_paths=[path], groups=())
    assert plan.runnable
    assert set(plan.selected_tests) == required
    assert "REVIEWED_CONTROL_CLOSURE" in plan.reason_codes
    oracle = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                ".github/scripts/mt01_v21_oracle.py"))
    assert oracle["CONTROL_TESTS"][path] == required
    proof = {"version": 2, "changed_paths": [path], "selected_tests": sorted(required),
             "selected_groups": []}
    ok, reasons = oracle["check_selection"](
        proof, base_groups=(), candidate_groups=(),
        changed_paths={path}, present_paths=required)
    assert ok, reasons
    proof["selected_tests"] = sorted(required - {"tests/test_mt01_v21.py"})
    ok, reasons = oracle["check_selection"](
        proof, base_groups=(), candidate_groups=(),
        changed_paths={path}, present_paths=required)
    assert not ok
    assert "REQUIRED_TEST_OMITTED:tests/test_mt01_v21.py" in reasons
    other = "scripts/AI-Commerce-D5-Unreviewed-Remote-Shell.ps1"
    mk(tmp_path, other, "# do not trust this script\n")
    blocked = select_impact(root=tmp_path, changed_paths=[other], groups=())
    assert not blocked.runnable
    assert other not in CONTROL_TESTS


def test_mt01_impact_control_only_selects_reviewed_self_tests():
    """Bootstrap regression #386: planner control change must not fan out to unrelated suites."""
    from ai_commerce.engineering.minimum_test import approved_groups
    from ai_commerce.engineering.impact_v21 import CONTROL_TESTS, select_impact

    source = "src/ai_commerce/engineering/impact_v21.py"
    root = Path(__file__).resolve().parents[1]
    assert CONTROL_TESTS[source] == ("tests/test_mt01_v21.py", "tests/test_minimum_test.py")
    selected = select_impact(
        root=root, changed_paths=(source, "tests/test_mt01_v21.py"),
        groups=approved_groups(),
    )
    assert selected.runnable, selected
    assert selected.selected_groups == ("mt01-v21",)
    assert selected.selected_tests == ("tests/test_minimum_test.py", "tests/test_mt01_v21.py")


def test_bq01a_current_owner_closure_keeps_b0_imports_but_not_test_only_fanout():
    """A package edit reaches runtime consumers; editing its test stays local."""
    import subprocess
    from ai_commerce.engineering.impact_v21 import load_baseline_component_owner_records
    from ai_commerce.engineering.minimum_test import approved_groups, digest, import_graph

    root = Path(__file__).resolve().parents[1]
    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    static = approved_groups()
    baseline = load_baseline_component_owner_records(
        root=root, base_sha=base, existing_groups=static)
    groups = (*static, *(record["group"] for record in baseline))
    by_name = {g.name: g for g in groups}
    package = "src/ai_commerce/creative_quality/__init__.py"
    receipt = "src/ai_commerce/production_runtime/receipt.py"
    worker = "src/ai_commerce/production_runtime/attended_worker.py"
    orchestrator = "src/ai_commerce/production_orchestration/orchestrator.py"
    assisted = "src/ai_commerce/distribution/a03_assisted.py"
    affiliate = "src/ai_commerce/affiliate_release/evidence_pack.py"
    direct = "src/ai_commerce/production_orchestration/direct_local_lifecycle.py"
    sources = {p: digest((root / p).read_bytes()) for p in (
        package, receipt, worker, orchestrator, assisted, affiliate, direct)}
    graph, complete = import_graph(root, sources)
    assert complete and package in graph[receipt] and receipt in graph[worker]
    assert receipt in graph[orchestrator]
    # A13 evidence reads the A08 package and the registered direct lifecycle
    # exports/inspects it. Both are genuine two-edge source consumers of BQ.
    assert package in graph[assisted]
    assert assisted in graph[affiliate] and assisted in graph[direct]
    assert affiliate in by_name["a13"].paths
    assert direct in by_name["direct-local-lifecycle"].paths
    assert orchestrator in by_name["direct-local-lifecycle"].consumers
    assert worker in by_name["a04-pulse-handoff"].consumers
    assert orchestrator in by_name["production-orchestration"].paths
    assert orchestrator in by_name["wakehub-runtime"].consumers

    affected = select_impact(root=root, changed_paths=[package], groups=groups)
    # Without immutable proof of an additive facade-only change, preserve
    # the package-initializer closure through receipt into the PULSE worker
    # and orchestrator, both covered by reviewed owner registrations.
    # REAL-01's package/audio/export owners now consume the same BQ interface;
    # A08's receipt path also reaches the established A17 consumers.
    expected = (
        "a03", "a03-brain-aggregate", "a04-pulse-handoff",
        "a08", "a13", "a17-2", "a17-3",
        "b0-3", "b0-4", "b0-s", "b0-s3", "b0-s3b",
        "b1-3-audio", "b1-3-subtitle", "b3-next-brief", "b3-operations-dashboard",
        "b3-portfolio", "bq-01a", "bq-01b", "bq-02a", "bq-02b", "bq-03a",
        "bq-03b", "bq-04a", "bq-04b", "bq-05a", "bq-05b0", "bq-05b1",
        "bq-06a", "bq-06b", "direct-local-lifecycle", "production-orchestration",
        "real01-a08-assisted", "real01-m6-audio-srt", "real01-package-bridge", "wakehub-runtime",
    )
    assert affected.runnable and not affected.missing_mapping
    assert affected.selected_groups == expected
    aggregate = by_name["a03-brain-aggregate"]
    assert orchestrator in aggregate.consumers
    assert set(affected.affected_paths) & set(
        (*aggregate.paths, *aggregate.consumers)) == {orchestrator}
    assert {package, receipt, worker, orchestrator, assisted, affiliate, direct} <= set(affected.affected_paths)
    assert set(affected.affected_paths) & set(by_name["a13"].paths) == {affiliate}
    assert set(affected.affected_paths) & set(by_name["direct-local-lifecycle"].paths) == {direct}
    for name in ("b0-3", "b0-4", "b0-s", "b0-s3", "b0-s3b"):
        assert receipt in (*by_name[name].paths, *by_name[name].consumers)
    for name in expected[1:]:
        owner = by_name[name]
        assert set(affected.affected_paths) & set(
            (*owner.paths, *owner.tests, *owner.consumers, *owner.contracts))
    assert affected.selected_tests == tuple(sorted({
        path for name in expected for path in by_name[name].tests
    }))

    # This is the unchanged-source control at current HEAD, not a frozen
    # historical owner list or a blanket subset permitting arbitrary groups.
    test_only = select_impact(
        root=root, changed_paths=["tests/test_bq_01a_brief_causality.py"], groups=groups)
    assert test_only.runnable and not test_only.missing_mapping
    # BQ-01a exercises the real A03 consumer inside its own tests. Editing
    # that test does not change the A03 source/interface; the source-change
    # control above still requires A03 and the genuine B0 consumer closure.
    assert test_only.selected_groups == ("bq-01a",)
    assert test_only.selected_tests == tuple(sorted(by_name["bq-01a"].tests))
    assert "ONBOARD_CONSUMER_OWNER_CLOSURE" not in test_only.reason_codes
    assert not {package, receipt, worker, orchestrator, assisted, affiliate, direct} & set(test_only.affected_paths)


def test_windows_collection_sandbox_control_selects_registered_owner_after_recovery(tmp_path):
    from ai_commerce.engineering.impact_v21 import CONTROL_TESTS
    from ai_commerce.engineering.minimum_test import approved_groups

    source = "src/ai_commerce/engineering/windows_collection_sandbox.py"
    tests = ("tests/test_minimum_test.py", "tests/test_mt01_v21.py")
    assert CONTROL_TESTS[source] == tests
    for path in tests:
        mk(tmp_path, path)
    assert not (tmp_path / source).exists()

    plan = select_impact(root=tmp_path, changed_paths=(source,), groups=approved_groups())
    assert plan.mode == "TARGETED" and plan.runnable
    assert plan.selected_tests == tests
    assert plan.reason_codes == ("REVIEWED_CONTROL_CLOSURE",)
    assert not plan.missing_mapping
    # #900 registered the native sandbox path as a reviewed MT-01 owner.
    # Even with absent fixture bytes, source-only impact selects its known group.
    assert plan.selected_groups == ("mt01",)


def test_windows_collection_sandbox_control_does_not_admit_unknown_engineering_source(tmp_path):
    from ai_commerce.engineering.minimum_test import approved_groups

    source = "src/ai_commerce/engineering/windows_collection_sandbox.py"
    unknown = "src/ai_commerce/engineering/unreviewed_collection.py"
    tests = ("tests/test_minimum_test.py", "tests/test_mt01_v21.py")
    for path in tests:
        mk(tmp_path, path)
    for changed in ((unknown,), (source, unknown)):
        plan = select_impact(root=tmp_path, changed_paths=changed, groups=approved_groups())
        assert plan.mode == "HOLD_MAPPING" and not plan.runnable
        assert plan.missing_mapping == (unknown + ":SOURCE_OWNERSHIP_REQUIRED",)
        assert plan.selected_tests == (tests if source in changed else ())
        # Unknown engineering paths remain HOLD_MAPPING even when an
        # independently registered native sandbox source also selects MT-01.
        assert plan.selected_groups == (("mt01",) if source in changed else ())


def test_ef02_897_snapshot_control_selects_pinned_owner_and_consumers(tmp_path):
    """#904: exact new HostOps source is reviewed before its bytes exist."""
    from ai_commerce.engineering.impact_v21 import CONTROL_TESTS, select_impact
    from ai_commerce.engineering.minimum_test import approved_groups

    source = "src/ai_commerce/hostops_v3/ef02_897_snapshot.py"
    tests = ("tests/test_hostops_personal.py", "tests/test_minimum_test.py",
             "tests/test_mt01_v21.py")
    assert CONTROL_TESTS[source] == tests
    for path in tests:
        mk(tmp_path, path)
    assert not (tmp_path / source).exists()

    selection = select_impact(root=tmp_path, changed_paths=(source,),
                              groups=approved_groups())
    assert selection.runnable and selection.mode == "TARGETED"
    assert selection.selected_tests == tests
    assert selection.reason_codes == ("REVIEWED_CONTROL_CLOSURE",)
    assert not selection.selected_groups
    assert not selection.missing_mapping  # control mapping != native proof


def test_ef02_897_snapshot_control_does_not_waive_other_hostops_sources(tmp_path):
    """#904: unknown modules and missing required consumers remain fail-closed."""
    from ai_commerce.engineering.impact_v21 import select_impact
    from ai_commerce.engineering.minimum_test import approved_groups

    source = "src/ai_commerce/hostops_v3/ef02_897_snapshot.py"
    unknown = "src/ai_commerce/hostops_v3/unregistered_snapshot.py"
    tests = ("tests/test_hostops_personal.py", "tests/test_minimum_test.py",
             "tests/test_mt01_v21.py")
    for path in tests:
        mk(tmp_path, path)
    for paths in ((unknown,), (source, unknown)):
        held = select_impact(root=tmp_path, changed_paths=paths,
                             groups=approved_groups())
        assert held.mode == "HOLD_MAPPING" and not held.runnable
        assert held.missing_mapping == (unknown + ":SOURCE_OWNERSHIP_REQUIRED",)
        assert held.selected_tests == (tests if source in paths else ())
    (tmp_path / "tests/test_hostops_personal.py").unlink()
    incomplete = select_impact(root=tmp_path, changed_paths=(source,),
                               groups=approved_groups())
    assert incomplete.mode == "HOLD_MAPPING" and not incomplete.runnable
    assert "tests/test_hostops_personal.py:REQUIRED_TEST_MISSING_OR_UNSAFE" in incomplete.missing_mapping


def test_d5_operator_bridge_pr_ci_covers_independent_hostops_personal_consumer(tmp_path):
    """The trusted merge gate's mandatory D5 script tests must be selected by CI.

    Regression for #450: before this mapping was added, 1,064 hosted tests
    passed but the merge gate correctly returned V21_CONTENT_PROOF_INVALID
    because tests/test_hostops_personal.py was never selected.
    """
    from ai_commerce.engineering.impact_v21 import CONTROL_TESTS, select_impact

    path = "scripts/AI-Commerce-D5-Operator-Bridge.ps1"
    mandatory = {
        "tests/test_hostops_d5_control.py",
        "tests/test_ef02_d5_chrome_acquisition.py",
        "tests/test_hostops_personal.py",
        "tests/test_hostops_v3.py",
    }
    assert set(CONTROL_TESTS[path]) == mandatory
    for test_file in mandatory:
        mk(tmp_path, test_file, "# synthetic test file; no Windows effects\n")
    mk(tmp_path, path, "# source-pinned PowerShell path only\n")
    plan = select_impact(root=tmp_path, changed_paths=[path], groups=())
    assert plan.runnable, plan
    assert mandatory <= set(plan.selected_tests)
    assert "REVIEWED_CONTROL_CLOSURE" in plan.reason_codes

    # The independent protected Brain merge gate requires precisely this
    # already-reviewed list; never drop the Personal HostOps consumer.
    assert "tests/test_hostops_personal.py" in plan.selected_tests


def test_mt01_duplicate_onboarding_command_never_claims_static_owner(tmp_path):
    """#447/#449: identical argv must not switch an ordinary test into onboarding."""
    from ai_commerce.engineering.impact_v21 import canonical_registered_profile
    argv = ["python", "-m", "pytest", "tests/test_mt01_v21.py", "-q", "-n", "12"]
    profiles = {"mt01-component-onboarding": argv, "mt01-mt01-v21-tests": argv}
    assert canonical_registered_profile(
        profiles, argv, group_name="mt01-v21", onboarding=False) == "mt01-mt01-v21-tests"
    assert canonical_registered_profile(
        profiles, argv, group_name="fresh-owner", onboarding=True) == "mt01-component-onboarding"
    assert canonical_registered_profile(
        {"mt01-component-onboarding": argv}, argv,
        group_name="mt01-v21", onboarding=False) is None
    assert canonical_registered_profile(
        {"unrelated-a": argv, "unrelated-b": argv}, argv,
        group_name="mt01-v21", onboarding=False) is None
    # Onboarding argv is derived from a validated manifest, not the
    # registration's fixed bootstrap argv.
    assert canonical_registered_profile(
        {"mt01-component-onboarding": ["python", "-m", "pytest", "other.py"]},
        argv, group_name="new-owner", onboarding=True) == "mt01-component-onboarding"
    assert canonical_registered_profile(
        {}, argv, group_name="new-owner", onboarding=True) is None


def test_mt01_real_impact_planner_uses_static_owner_not_reserved_profile(tmp_path):
    from ai_commerce.engineering.impact_v21 import registered_action_plan
    src = "src/ai_commerce/fresh/service.py"
    test = "tests/test_mt01_v21.py"
    mk(tmp_path, src, "x = 1\\n")
    mk(tmp_path, test, "def test_value(): assert True\\n")
    baseline = file_hashes(tmp_path)
    mk(tmp_path, src, "x = 2\\n")
    command = ["python", "-m", "pytest", test, "-q", "-n", "12"]
    plan = registered_action_plan(
        repo=tmp_path, base_sha="a" * 40, base_files=baseline,
        candidate_files=file_hashes(tmp_path), changed_paths=[src],
        required_acs=["MT01.test"], fallback_argv=command,
        groups=(group("mt01-v21", (test,), (src,)),),
        registered_profiles={
            "mt01-component-onboarding": command,
            "mt01-mt01-v21-tests": command,
        },
    )
    assert plan["selected_groups"] == ["mt01-v21"]
    # A disposable minimal sandbox may remain UNPROVEN for unrelated source/
    # consumer coverage. This regression is specifically about *identity*;
    # it must not claim an EF01 or EF02 PASS from the synthetic planner.
    assert plan["groups"][0]["binding"]["registered_profile"] == "mt01-mt01-v21-tests"
    assert not any("REGISTERED_PROFILE_REQUIRED" in reason for reason in plan["reason_codes"])
    assert "onboarding_data_only" not in plan["groups"][0]["binding"]


def test_mt01_preflight_refuses_bad_profile_before_running_any_pytest():
    from ai_commerce.engineering.verification import registered_binding_problems
    argv = ["python", "-m", "pytest", "tests/test_mt01_v21.py", "-q", "-n", "12"]
    profiles = {"mt01-component-onboarding": argv, "mt01-mt01-v21-tests": argv}
    ordinary = {"groups": [{"binding": {
        "registered_profile": "mt01-mt01-v21-tests", "argv": argv,
    }}]}
    assert registered_binding_problems(ordinary, profiles) == []
    forged = {"groups": [{"binding": {
        "registered_profile": "mt01-component-onboarding", "argv": argv,
    }}]}
    assert registered_binding_problems(forged, profiles) == [
        "MT01_GROUP_0_ONBOARDING_PROOF_MISSING"]
    wrong_name = {"groups": [{"binding": {
        "registered_profile": "other", "argv": argv,
    }}]}
    assert registered_binding_problems(wrong_name, profiles) == [
        "MT01_GROUP_0_REGISTERED_BINDING_REJECTED"]
    valid_owner = {"groups": [{"binding": {
        "registered_profile": "mt01-component-onboarding", "argv": argv,
        "onboarding_data_only": True, "onboarding_manifest_path":
            "work_items/mt01-components/new-owner.json",
        "onboarding_manifest_sha256": "f" * 64,
    }}]}
    assert registered_binding_problems(valid_owner, profiles) == []
    # Still only a preflight; private manifest/evidence validation happens in EF02.


def test_r2_committed_manifest_owners_resolve_under_ordinary_registered_actions():
    """Committed manifests belong to the trusted owner graph on ordinary runs."""
    import json
    import subprocess
    from ai_commerce.engineering.impact_v21 import (
        load_baseline_component_owner_records, registered_action_plan,
        verified_onboarding_binding,
    )
    from ai_commerce.engineering.minimum_test import approved_groups, file_hashes

    root = Path(__file__).resolve().parents[1]
    base_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    profiles = json.loads(
        (root / ".github/ef02/verify-profiles.json").read_text(encoding="utf-8"))
    static_groups = approved_groups()
    baseline = load_baseline_component_owner_records(
        root=root, base_sha=base_sha, existing_groups=static_groups)
    names = {item["group"].name for item in baseline}
    assert len(baseline) >= 47
    assert {"hostops-personal", "b0-1", "wakehub-g2-native"} <= names
    files = file_hashes(root)

    # #859 regression: ordinary project-tests & mt01-ef01-tests see hostops-personal + closure.
    personal_src = "src/ai_commerce/hostops_v3/personal.py"
    for profile_name in ("project-tests", "mt01-ef01-tests"):
        plan = registered_action_plan(
            repo=root, base_sha=base_sha, base_files=files, candidate_files=files,
            changed_paths=[personal_src], required_acs=(),
            fallback_argv=profiles[profile_name], groups=static_groups,
            registered_profiles=profiles, allowed_paths=[personal_src])
        assert {"hostops-personal", "hostops-v3"} <= set(plan["selected_groups"])
        assert plan["impact_v21"]["mode"] in ("TARGETED", "AFFECTED")
        assert all(g["execute"] and g["state"] == "EXECUTE" for g in plan["groups"])
        owned = next(g for g in plan["groups"] if g["group"] == "hostops-personal")
        consumer = next(g for g in plan["groups"] if g["group"] == "hostops-v3")
        assert owned["selected_profile"] == "mt01-component-onboarding"
        assert owned["binding"]["onboarding_data_only"] is True
        assert owned["binding"]["argv"] == [
            "python", "-m", "pytest", "tests/test_hostops_personal.py", "-q", "-n", "12"]
        assert verified_onboarding_binding(
            workspace=root, binding=owned["binding"],
            changed_paths=[personal_src], allowed_paths=[personal_src],
            base_sha=base_sha, registered_profiles=profiles,
            expected_group="hostops-personal")
        assert consumer["selected_profile"] == "mt01-hostops-v3-tests"
        assert consumer["binding"]["argv"] == profiles["mt01-hostops-v3-tests"]
        assert "onboarding_data_only" not in consumer["binding"]

    # Other committed manifests (b0-1, wakehub-g2-native) and static groups (ef01).
    for src, expected_group in (
        ("src/ai_commerce/production_runtime/state_machine.py", "b0-1"),
        ("src/ai_commerce/wakehub/native_runtime.py", "wakehub-g2-native"),
    ):
        plan = registered_action_plan(
            repo=root, base_sha=base_sha, base_files=files, candidate_files=files,
            changed_paths=[src], required_acs=(),
            fallback_argv=profiles["project-tests"], groups=static_groups,
            registered_profiles=profiles)
        assert expected_group in plan["selected_groups"]
        assert all(g["execute"] for g in plan["groups"])

    import runpy
    from ai_commerce.engineering.impact_v21 import select_impact

    oracle = runpy.run_path(str(root / ".github/scripts/mt01_v21_oracle.py"))
    all_groups = (*static_groups, *(item["group"] for item in baseline))

    # Minimal-scope static group positive check: engineering/__main__.py owns only ef01.
    ef01_main = "src/ai_commerce/engineering/__main__.py"
    ef01_min_plan = registered_action_plan(
        repo=root, base_sha=base_sha, base_files=files, candidate_files=files,
        changed_paths=[ef01_main], required_acs=(),
        fallback_argv=profiles["project-tests"], groups=static_groups,
        registered_profiles=profiles)
    assert ef01_min_plan["selected_groups"] == ["ef01"]
    assert ef01_min_plan["groups"][0]["execute"] is True
    assert ef01_min_plan["groups"][0]["selected_profile"] == "mt01-ef01-tests"
    assert "onboarding_data_only" not in ef01_min_plan["groups"][0]["binding"]
    ok, reasons = oracle["check_selection"](
        {
            "version": 2,
            "changed_paths": ef01_min_plan["changed_paths"],
            "selected_tests": sorted({t for g in ef01_min_plan["groups"] for t in g["binding"]["mapping"]["tests"]}),
            "selected_groups": ef01_min_plan["selected_groups"],
        },
        base_groups=all_groups, candidate_groups=(),
        changed_paths={ef01_main}, present_paths=set(files))
    assert ok, reasons

    # engineering/runner.py is imported by engineering/__init__.py and listed across
    # multiple static groups: verify its deterministic owner+consumer closure and oracle match.
    runner_src = "src/ai_commerce/engineering/runner.py"
    expected_runner_impact = select_impact(
        root=root, changed_paths=[runner_src], groups=all_groups, base_sha=base_sha)
    ef01_plan = registered_action_plan(
        repo=root, base_sha=base_sha, base_files=files, candidate_files=files,
        changed_paths=[runner_src], required_acs=(),
        fallback_argv=profiles["project-tests"], groups=static_groups,
        registered_profiles=profiles)
    assert ef01_plan["impact_v21"]["mode"] == "AFFECTED"
    assert ef01_plan["selected_groups"] == list(expected_runner_impact.selected_groups)
    assert {
        "ef01", "repair", "integrity", "provider", "ef02-scope",
        "mt01", "ef01p", "diagnostics", "ef01-agy-stream",
    } <= set(ef01_plan["selected_groups"])
    assert all(g["execute"] and g["state"] == "EXECUTE" for g in ef01_plan["groups"])
    ef01_entry = next(g for g in ef01_plan["groups"] if g["group"] == "ef01")
    assert ef01_entry["selected_profile"] == "mt01-ef01-tests"
    assert "onboarding_data_only" not in ef01_entry["binding"]
    ok, reasons = oracle["check_selection"](
        {
            "version": 2,
            "changed_paths": ef01_plan["changed_paths"],
            "selected_tests": sorted({t for g in ef01_plan["groups"] for t in g["binding"]["mapping"]["tests"]}),
            "selected_groups": ef01_plan["selected_groups"],
        },
        base_groups=all_groups, candidate_groups=(),
        changed_paths={runner_src}, present_paths=set(files))
    assert ok, reasons

    # Serial profile on a manifest-owned component MUST HOLD (never silently upgrade to -n 12).
    serial_plan = registered_action_plan(
        repo=root, base_sha=base_sha, base_files=files, candidate_files=files,
        changed_paths=[personal_src], required_acs=(),
        fallback_argv=profiles["project-tests-serial"], groups=static_groups,
        registered_profiles=profiles, allowed_paths=[personal_src])
    assert all(not g["execute"] and g["state"] == "UNPROVEN" for g in serial_plan["groups"])
    assert serial_plan["impact_v21"]["mode"] == "HOLD_COVERAGE"
    assert "hostops-personal:SERIAL_MANIFEST_OWNER_PROFILE_UNPROVEN" in serial_plan["reason_codes"]

    # Unexpected AC on a manifest-owned component MUST HOLD.
    bad_ac = registered_action_plan(
        repo=root, base_sha=base_sha, base_files=files, candidate_files=files,
        changed_paths=[personal_src], required_acs=("HOSTOPS.unexpected",),
        fallback_argv=profiles["project-tests"], groups=static_groups,
        registered_profiles=profiles, allowed_paths=[personal_src])
    assert all(not g["execute"] and g["state"] == "UNPROVEN" for g in bad_ac["groups"])
    assert bad_ac["pending_brain_acs"] == []
    assert bad_ac["impact_v21"]["mode"] == "HOLD_COVERAGE"
    assert "ONBOARD_UNKNOWN_AC:HOSTOPS.unexpected" in bad_ac["reason_codes"]


def _r2_git_repo(tmp_path):
    import json
    import subprocess
    from ai_commerce.engineering.minimum_test import TestGroup, file_hashes

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True,
            capture_output=True, text=True).stdout.strip()

    def write(rel, content="def ok():\n    return True\n"):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")

    git("init", "-q")
    git("config", "user.name", "MT01")
    git("config", "user.email", "mt01@example.invalid")
    git("config", "core.autocrlf", "false")
    write("src/ai_commerce/prior/mod.py")
    write("tests/test_prior.py", "def test_prior():\n    assert True\n")
    write("src/ai_commerce/alpha/mod.py")
    write("tests/test_alpha.py", "def test_alpha():\n    assert True\n")
    write("contracts/Alpha.v1.schema.json", "{}\n")
    alpha = {
        "schema_version": "MT01ComponentOwner.v1",
        "component": "alpha",
        "sources": ["src/ai_commerce/alpha/mod.py"],
        "tests": ["tests/test_alpha.py"],
        "acs": ["ALPHA.offline"],
        "consumers": ["src/ai_commerce/prior/mod.py"],
        "contracts": ["contracts/Alpha.v1.schema.json"],
    }
    write("work_items/mt01-components/alpha.json", json.dumps(alpha, indent=2) + "\n")
    git("add", ".")
    git("commit", "-qm", "baseline")
    base_sha = git("rev-parse", "HEAD")
    prior = TestGroup(
        "prior", ("tests/test_prior.py",), ("PRIOR.offline",),
        ("src/ai_commerce/prior/mod.py",), (), ())
    profiles = {
        "project-tests": ["python", "-m", "pytest", "tests", "-q", "-n", "12"],
        "project-tests-serial": ["python", "-m", "pytest", "tests", "-q"],
        "mt01-prior-tests": ["python", "-m", "pytest", "tests/test_prior.py", "-q", "-n", "12"],
        "mt01-component-onboarding": [
            "python", "-m", "pytest", "tests/test_mt01_v21.py", "-k", "onboarding", "-q", "-n", "12"],
    }
    return {
        "git": git, "write": write, "base_sha": base_sha, "alpha": alpha,
        "groups": (prior,), "profiles": profiles,
        "base_files": file_hashes(tmp_path),
    }


def test_r2_baseline_manifest_rejects_crlf_tamper_missing_link_cycle_and_duplicates(tmp_path, monkeypatch):
    import json
    from ai_commerce.engineering.impact_v21 import (
        load_baseline_component_owner_records, registered_action_plan,
    )
    from ai_commerce.engineering.minimum_test import file_hashes

    ctx = _r2_git_repo(tmp_path)
    src = "src/ai_commerce/alpha/mod.py"
    ctx["write"](src, "def ok():\n    return 2\n")

    def run_plan(base_sha=ctx["base_sha"]):
        return registered_action_plan(
            repo=tmp_path, base_sha=base_sha, base_files=ctx["base_files"],
            candidate_files=file_hashes(tmp_path), changed_paths=[src],
            required_acs=("ALPHA.offline",),
            fallback_argv=ctx["profiles"]["project-tests"],
            groups=ctx["groups"], registered_profiles=ctx["profiles"],
            allowed_paths=[src])

    ok = run_plan()
    assert ok["selected_groups"] == ["alpha", "prior"]
    assert all(g["execute"] for g in ok["groups"])

    # Wrong base SHA -> fail closed.
    bad_base = run_plan(base_sha="0" * 40)
    assert all(not g["execute"] for g in bad_base["groups"])
    assert any("ONBOARD_INVALID_BASELINE:ONBOARD_BASE_TREE_UNAVAILABLE" in c for c in bad_base["reason_codes"])

    # CRLF drift in committed manifest -> strict byte check rejects it.
    manifest_file = tmp_path / "work_items/mt01-components/alpha.json"
    orig_bytes = manifest_file.read_bytes()
    manifest_file.write_bytes(orig_bytes.replace(b"\n", b"\r\n"))
    crlf = run_plan()
    assert all(not g["execute"] for g in crlf["groups"])
    assert crlf["impact_v21"]["mode"] == "HOLD_COVERAGE"
    assert any("ONBOARD_INVALID_BASELINE:ONBOARD_BASELINE_MANIFEST_DRIFT" in c for c in crlf["reason_codes"])

    # Byte tamper -> rejected.
    manifest_file.write_text(json.dumps({**ctx["alpha"], "acs": ["TAMPERED"]}), encoding="utf-8")
    tamper = run_plan()
    assert all(not g["execute"] for g in tamper["groups"])
    assert any("ONBOARD_INVALID_BASELINE:ONBOARD_BASELINE_MANIFEST_DRIFT" in c for c in tamper["reason_codes"])

    # Missing manifest -> rejected.
    manifest_file.unlink()
    missing = run_plan()
    assert all(not g["execute"] for g in missing["groups"])
    assert any("ONBOARD_INVALID_BASELINE:ONBOARD_BASELINE_MANIFEST_MISSING" in c for c in missing["reason_codes"])
    manifest_file.write_bytes(orig_bytes)

    # Ancestor symlink guard -> rejected before reading bytes.
    cand_files = file_hashes(tmp_path)
    components_dir = tmp_path / "work_items/mt01-components"
    components_resolved = components_dir.resolve()
    orig_is_symlink = Path.is_symlink
    with monkeypatch.context() as mp:
        mp.setattr(
            Path, "is_symlink",
            lambda self: self in (components_dir, components_resolved) or orig_is_symlink(self))
        linked = registered_action_plan(
            repo=tmp_path, base_sha=ctx["base_sha"], base_files=ctx["base_files"],
            candidate_files=cand_files, changed_paths=[src],
            required_acs=("ALPHA.offline",),
            fallback_argv=ctx["profiles"]["project-tests"],
            groups=ctx["groups"], registered_profiles=ctx["profiles"],
            allowed_paths=[src])
    assert all(not g["execute"] for g in linked["groups"])
    assert any("ONBOARD_INVALID_BASELINE:ONBOARD_UNSAFE_PARENT_LINK" in c for c in linked["reason_codes"])

    # Duplicate AC across committed manifests -> rejected.
    ctx["write"]("src/ai_commerce/beta/mod.py")
    ctx["write"]("tests/test_beta.py", "def test_beta():\n    assert True\n")
    beta_base = {
        "schema_version": "MT01ComponentOwner.v1", "component": "beta",
        "sources": ["src/ai_commerce/beta/mod.py"], "tests": ["tests/test_beta.py"],
        "acs": ["ALPHA.offline"], "consumers": [], "contracts": [],
    }
    ctx["write"]("work_items/mt01-components/beta.json", json.dumps(beta_base) + "\n")
    ctx["git"]("add", ".")
    ctx["git"]("commit", "-qm", "dup-ac")
    dup_ac_sha = ctx["git"]("rev-parse", "HEAD")
    dup_ac = run_plan(base_sha=dup_ac_sha)
    assert all(not g["execute"] for g in dup_ac["groups"])
    assert any("ONBOARD_INVALID_BASELINE:ONBOARD_DUPLICATE_AC" in c for c in dup_ac["reason_codes"])

    # Duplicate source ownership across committed manifests -> rejected.
    beta_dup_src = {**beta_base, "acs": ["BETA.offline"],
                    "sources": ["src/ai_commerce/beta/mod.py", "src/ai_commerce/alpha/mod.py"]}
    ctx["write"]("work_items/mt01-components/beta.json", json.dumps(beta_dup_src) + "\n")
    ctx["git"]("add", "work_items/mt01-components/beta.json")
    ctx["git"]("commit", "-qm", "dup-src")
    dup_src = run_plan(base_sha=ctx["git"]("rev-parse", "HEAD"))
    assert all(not g["execute"] for g in dup_src["groups"])
    assert any("ONBOARD_BASELINE_DUPLICATE_SOURCE_OWNER" in c for c in dup_src["reason_codes"])

    # Dependency cycle across committed manifests -> rejected.
    ctx["write"]("work_items/mt01-components/beta.json", json.dumps({
        **beta_base, "acs": ["BETA.offline"],
        "consumers": ["src/ai_commerce/alpha/mod.py"],
    }) + "\n")
    ctx["write"]("work_items/mt01-components/alpha.json", json.dumps({
        **ctx["alpha"], "consumers": ["src/ai_commerce/beta/mod.py"],
    }) + "\n")
    ctx["git"]("add", "work_items/mt01-components/")
    ctx["git"]("commit", "-qm", "cycle")
    cycle_sha = ctx["git"]("rev-parse", "HEAD")
    cycle = run_plan(base_sha=cycle_sha)
    assert all(not g["execute"] for g in cycle["groups"])
    assert any("ONBOARD_BASELINE_DEPENDENCY_CYCLE" in c for c in cycle["reason_codes"])
    import pytest
    with pytest.raises(ValueError, match="ONBOARD_BASELINE_DEPENDENCY_CYCLE"):
        load_baseline_component_owner_records(
            root=tmp_path, base_sha=cycle_sha, existing_groups=ctx["groups"])


def test_r2_negatives_unowned_edit_missing_capability_and_binding_tampering(tmp_path, monkeypatch):
    import copy
    import json
    from ai_commerce.engineering import minimum_test as mt
    from ai_commerce.engineering.impact_v21 import (
        registered_action_plan, verified_onboarding_binding,
    )
    from ai_commerce.engineering.minimum_test import file_hashes

    ctx = _r2_git_repo(tmp_path)
    monkeypatch.setattr(mt, "approved_groups", lambda: ctx["groups"])
    src = "src/ai_commerce/alpha/mod.py"
    ctx["write"](src, "def ok():\n    return 3\n")
    files = file_hashes(tmp_path)

    # Non-onboarding action touching work_items/mt01-components/* -> ONBOARD_EXPLICIT_INGRESS_REQUIRED.
    ctx["write"]("work_items/mt01-components/rogue.json", "{}")
    rogue = registered_action_plan(
        repo=tmp_path, base_sha=ctx["base_sha"], base_files=ctx["base_files"],
        candidate_files=file_hashes(tmp_path),
        changed_paths=[src, "work_items/mt01-components/rogue.json"],
        required_acs=(), fallback_argv=ctx["profiles"]["project-tests"],
        groups=ctx["groups"], registered_profiles=ctx["profiles"],
        allowed_paths=[src, "work_items/mt01-components/rogue.json"])
    assert all(not g["execute"] for g in rogue["groups"])
    assert "ONBOARD_EXPLICIT_INGRESS_REQUIRED" in rogue["reason_codes"]
    (tmp_path / "work_items/mt01-components/rogue.json").unlink()

    # Missing onboarding capability -> HOLD (never falls back to project-tests).
    no_cap = registered_action_plan(
        repo=tmp_path, base_sha=ctx["base_sha"], base_files=ctx["base_files"],
        candidate_files=files, changed_paths=[src], required_acs=(),
        fallback_argv=ctx["profiles"]["project-tests"], groups=ctx["groups"],
        registered_profiles={k: v for k, v in ctx["profiles"].items()
                             if k != "mt01-component-onboarding"},
        allowed_paths=[src])
    assert all(not g["execute"] for g in no_cap["groups"])
    assert "alpha:REGISTERED_PROFILE_REQUIRED" in no_cap["reason_codes"]

    # Non-parallel onboarding capability -> HOLD.
    serial_cap = registered_action_plan(
        repo=tmp_path, base_sha=ctx["base_sha"], base_files=ctx["base_files"],
        candidate_files=files, changed_paths=[src], required_acs=(),
        fallback_argv=ctx["profiles"]["project-tests"], groups=ctx["groups"],
        registered_profiles={**ctx["profiles"],
                             "mt01-component-onboarding": ["python", "-m", "pytest", "tests", "-q"]},
        allowed_paths=[src])
    assert all(not g["execute"] for g in serial_cap["groups"])
    assert "alpha:ONBOARD_CAPABILITY_INVALID" in serial_cap["reason_codes"]

    # Unowned source / unregistered test -> HOLD.
    ctx["write"]("src/ai_commerce/unowned/mod.py", "x = 1\n")
    unowned = registered_action_plan(
        repo=tmp_path, base_sha=ctx["base_sha"], base_files=ctx["base_files"],
        candidate_files=file_hashes(tmp_path),
        changed_paths=["src/ai_commerce/unowned/mod.py"], required_acs=(),
        fallback_argv=ctx["profiles"]["project-tests"], groups=ctx["groups"],
        registered_profiles=ctx["profiles"])
    assert all(not g["execute"] for g in unowned["groups"])
    assert unowned["impact_v21"]["mode"] == "HOLD_MAPPING"
    assert "src/ai_commerce/unowned/mod.py:SOURCE_OWNERSHIP_REQUIRED" in unowned["impact_v21"]["missing_mapping"]
    unreg_test = registered_action_plan(
        repo=tmp_path, base_sha=ctx["base_sha"], base_files=ctx["base_files"],
        candidate_files=files, changed_paths=["tests/test_unregistered.py"],
        required_acs=(), fallback_argv=ctx["profiles"]["project-tests"],
        groups=ctx["groups"], registered_profiles=ctx["profiles"])
    assert all(not g["execute"] for g in unreg_test["groups"])

    # Valid binding passes verified_onboarding_binding; tampered variants return False.
    ok_plan = registered_action_plan(
        repo=tmp_path, base_sha=ctx["base_sha"], base_files=ctx["base_files"],
        candidate_files=files, changed_paths=[src], required_acs=("ALPHA.offline",),
        fallback_argv=ctx["profiles"]["project-tests"], groups=ctx["groups"],
        registered_profiles=ctx["profiles"], allowed_paths=[src])
    binding = next(g["binding"] for g in ok_plan["groups"] if g["group"] == "alpha")
    kw = dict(workspace=tmp_path, binding=binding, changed_paths=[src],
              allowed_paths=[src], base_sha=ctx["base_sha"],
              registered_profiles=ctx["profiles"], expected_group="alpha")
    assert verified_onboarding_binding(**kw) is True
    assert verified_onboarding_binding(**{**kw, "allowed_paths": []}) is False
    assert verified_onboarding_binding(**{**kw, "allowed_paths": ["src/ai_commerce/other"]}) is False
    assert verified_onboarding_binding(**{**kw, "base_sha": "0" * 40}) is False
    assert verified_onboarding_binding(**{
        **kw, "registered_profiles": {**ctx["profiles"],
                                      "mt01-component-onboarding": ["python", "-m", "pytest", "tests", "-q"]},
    }) is False
    for mut in (
        lambda b: b.update(argv=["python", "-m", "pytest", "tests/test_alpha.py", "-q"]),
        lambda b: b.update(selected_impact_tests=["tests/test_alpha.py"]),
        lambda b: b["mapping"].update(tests=[]),
        lambda b: b["candidate_files"].update({src: "0" * 64}),
        lambda b: b.update(registered_profile="project-tests"),
    ):
        bad = copy.deepcopy(binding)
        mut(bad)
        assert verified_onboarding_binding(**{**kw, "binding": bad}) is False

def test_protected_runtime_owner_canary_survives_companion_test_restore(monkeypatch):
    """The protected oracle rejects a runtime owner regression, independent of tests."""
    import importlib.util
    import subprocess
    import sys

    import pytest
    from ai_commerce.engineering import impact_v21
    from ai_commerce.engineering.minimum_test import approved_groups

    root = Path(__file__).resolve().parents[1]
    script = root / ".github/scripts/mt01_v21_oracle.py"
    spec = importlib.util.spec_from_file_location("mt01_protected_owner_canary", script)
    oracle = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = oracle
    spec.loader.exec_module(oracle)

    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    static = approved_groups()
    trusted = oracle.trusted_baseline_manifest_groups(
        repo=root, base_sha=base, base_groups=static)
    assert len(trusted) >= 47

    kw = dict(repo=root, base_sha=base, manifest_groups=trusted,
              candidate_groups=static)
    from copy import deepcopy

    original = impact_v21.registered_action_plan
    hostops = ["src/ai_commerce/hostops_v3/personal.py"]
    observed = []

    def record_hostops_plan(**inputs):
        result = original(**inputs)
        if inputs["changed_paths"] == hostops:
            observed.append((deepcopy(inputs), deepcopy(result)))
        return result

    # The positive canary still runs the real planner and binding verifier for
    # all three owners. Keep one real HostOps plan for the two negative controls.
    with monkeypatch.context() as positive:
        positive.setattr(impact_v21, "registered_action_plan", record_hostops_plan)
        oracle.verify_committed_owner_runtime_canary(**kw)
    (recorded_inputs, recorded_plan), = observed

    def hostops_plan(**inputs):
        # Negative controls must exercise the identical request and must not
        # mutate the positive result or leak changes into the other control.
        assert inputs == recorded_inputs
        return deepcopy(recorded_plan)

    # Candidate source and its companion tests could be restored together.
    # Only the runtime owner mapping is removed; the protected oracle still runs.
    def restored_without_committed_owner(**inputs):
        result = hostops_plan(**inputs)
        result["selected_groups"] = [
            n for n in result["selected_groups"] if n != "hostops-personal"]
        result["groups"] = [
            g for g in result["groups"] if g.get("group") != "hostops-personal"]
        return result

    monkeypatch.setattr(
        impact_v21, "registered_action_plan", restored_without_committed_owner)
    with pytest.raises(ValueError, match="BASELINE_RUNTIME_OWNER_GRAPH_MISSING"):
        oracle.verify_committed_owner_runtime_canary(**kw)

    # Falsify only the runtime binding; retain the independent real verifier.
    def restored_invalid_owner_binding(**inputs):
        result = hostops_plan(**inputs)
        for entry in result["groups"]:
            if entry.get("group") == "hostops-personal":
                entry["binding"]["onboarding_manifest_sha256"] = "0" * 64
        return result

    monkeypatch.setattr(
        impact_v21, "registered_action_plan", restored_invalid_owner_binding)
    with pytest.raises(ValueError, match="BASELINE_RUNTIME_OWNER_TRUST_UNPROVEN"):
        oracle.verify_committed_owner_runtime_canary(**kw)


def test_ef02_904_origin_snapshot_ingress_is_retired():
    """#904 source recovered in #919 and integrated by #922; keep history, not ingress."""
    ingress = (Path(__file__).resolve().parents[1] /
               ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
    assert "  hostops-ef02-904-origin-snapshot:" not in ingress
    assert "[HOSTOPS EF02 SNAPSHOT] #904 source-only" not in ingress
    assert "EF02_904_SOURCE_SNAPSHOT_READONLY" not in ingress
    # Unresolved attempts remain reachable through their original routes.
    for job in ("hostops-ef02-attempt-698-readonly", "hostops-ef02-698-r02-forensic",
                "hostops-ef02-815-source-snapshot", "hostops-ef02-815-r02-readonly",
                "hostops-ef02-815-forensic-readonly"):
        assert "  " + job + ":" in ingress


def test_pre_executor_uses_current_pinned_static_and_committed_owner_graph():
    """Read-only real Git bytes; no model, worktree, collection or test child."""
    import subprocess
    from test_ef02 import (batch, scoped_action, PERSONAL_SOURCE, PERSONAL_AC,
                          VALIDATION_SOURCE)
    from ai_commerce.remote.validation import validate_acceptance_scope

    root = Path(__file__).resolve().parents[1]
    source = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    packet = batch([
        scoped_action("personal", [PERSONAL_SOURCE], [PERSONAL_AC]),
        scoped_action("wake", ["src/ai_commerce/wakehub/native_runtime.py"], ["WAKEHUB.G2.native-source-custody"]),
        scoped_action("production", ["src/ai_commerce/production_runtime/state_machine.py"],
                      ["B0.1.pa2-independent-runtime-contract-and-roadmap"]),
        scoped_action("engineering", ["src/ai_commerce/engineering/__main__.py"], ["EF01.execution"]),
        scoped_action("ef02", [VALIDATION_SOURCE], ["EF02.action-and-fanin"]),
    ])
    packet["source_sha"] = source
    result = validate_acceptance_scope(packet, repo=root)
    assert result["status"] == "PRE_EXECUTOR_COMPATIBLE"
    owners = {a["action_id"]: set(a["selected_groups"]) for a in result["actions"]}
    assert {"hostops-personal", "hostops-v3"} <= owners["personal"]
    assert "wakehub-g2-native" in owners["wake"]
    assert "b0-1" in owners["production"]
    assert owners["engineering"] == {"ef01"}
    assert "ef02" in owners["ef02"]
    assert result["next_gate"] == "POST_EDIT_MT01_REQUIRED"


def test_pre_executor_pass_cannot_cover_wrong_actual_diff_or_smuggle_candidate_owner(tmp_path, monkeypatch):
    import json
    from test_ef02 import (make_acceptance_repo, batch, scoped_action,
                          PERSONAL_SOURCE, VALIDATION_SOURCE)
    from ai_commerce.remote.validation import validate_acceptance_scope, approved_acceptance_plan
    from ai_commerce.engineering.minimum_test import approved_groups

    files, _ = make_acceptance_repo(tmp_path, monkeypatch)
    for path, raw in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    item = scoped_action("a", [VALIDATION_SOURCE], ["EF02.action-and-fanin"])
    assert validate_acceptance_scope(batch([item]), repo=tmp_path)["status"] == "PRE_EXECUTOR_COMPATIBLE"
    baseline = file_hashes(tmp_path)
    profiles = json.loads((tmp_path / ".github/ef02/verify-profiles.json").read_bytes())
    ids = approved_acceptance_plan(item)["ids"]
    assert ids == ["EF02.action-and-fanin"]
    mk(tmp_path, PERSONAL_SOURCE, "# actual candidate changed the wrong owner\n")
    kwargs = dict(repo=tmp_path, base_sha="a" * 40, base_files=baseline,
                  required_acs=ids, fallback_argv=profiles["mt01-mt01-tests"],
                  groups=approved_groups(), registered_profiles=profiles,
                  allowed_paths=item["allowed_paths"])
    wrong_diff = registered_action_plan(candidate_files=file_hashes(tmp_path),
        changed_paths=[PERSONAL_SOURCE], **kwargs)
    assert "AC_REQUIRED_GROUP_NOT_SELECTED:EF02.action-and-fanin" in wrong_diff["reason_codes"]
    assert all(g["state"] == "UNPROVEN" and not g["execute"] for g in wrong_diff["groups"])
    assert wrong_diff["fallback"] is False

    # A new candidate manifest cannot change the immutable baseline owner map.
    source, test = "src/ai_commerce/smuggled/mod.py", "tests/test_smuggled.py"
    manifest_path = "work_items/mt01-components/smuggled.json"
    mk(tmp_path, source)
    mk(tmp_path, test)
    mk(tmp_path, manifest_path, json.dumps({
        "schema_version": "MT01ComponentOwner.v1", "component": "smuggled",
        "sources": [source], "tests": [test], "acs": ["EF02.action-and-fanin"],
        "consumers": [], "contracts": [],
    }))
    smuggled = registered_action_plan(candidate_files=file_hashes(tmp_path),
        changed_paths=[source, test, manifest_path], **kwargs)
    assert "ONBOARD_EXPLICIT_INGRESS_REQUIRED" in smuggled["reason_codes"]
    assert "smuggled" not in smuggled["selected_groups"]
    assert all(g["state"] == "UNPROVEN" and not g["execute"] for g in smuggled["groups"])
    assert smuggled["fallback"] is False


def test_ef02_897_fixed_source_restore_ingress_is_retired():
    """#897 original source recovered in #937; #940 merged. No replay/recovery claim."""
    ingress = (Path(__file__).resolve().parents[1] /
               ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
    assert "  hostops-ef02-897-source-restore:" not in ingress
    assert "[HOSTOPS EF02 SNAPSHOT] #897 source-only" not in ingress
    assert "EF02_897_SOURCE_SNAPSHOT_READONLY" not in ingress
    assert "  ef02:" in ingress
    assert "uses: ./.github/workflows/ef02-batch.yml" in ingress
    assert "  hostops-personal:" in ingress
    assert "  hostops-exec:" in ingress
    # Retire only the fixed source-salvage job, not the integrated provider.
    assert (Path(__file__).resolve().parents[1] /
            "src/ai_commerce/engineering/windows_collection_sandbox.py").is_file()


def test_mcp_gateway_once_preflight_control_is_bounded_and_readonly():
    """Retired one-shot workflow stays absent; historical mapping remains."""
    from ai_commerce.engineering.impact_v21 import CONTROL_TESTS

    path = ".github/workflows/mcp-gateway-bootstrap-preflight-once.yml"
    assert set(CONTROL_TESTS[path]) == {
        "tests/test_hostops_personal.py",
        "tests/test_mt01_v21.py",
        "tests/test_pr_merge_gate.py",
    }
    root = Path(__file__).resolve().parents[1]
    assert not (root / path).exists()
    assert not (root / ".github/workflows/ef02-antigravity-headless-preflight.yml").exists()

def test_retired_headless_preflight_selection_matches_independent_oracle(tmp_path):
    """An absent reviewed workflow selects its exact tests; unknown paths hold."""
    import runpy
    from ai_commerce.engineering.impact_v21 import CONTROL_TESTS, select_impact

    path = ".github/workflows/ef02-antigravity-headless-preflight.yml"
    required = {
        "tests/test_ef02.py", "tests/test_ef02_scope_main_integration.py",
        "tests/test_mt01_v21.py",
    }
    assert set(CONTROL_TESTS[path]) == required
    for p in required:
        mk(tmp_path, p, "# synthetic regression witness\n")
    assert not (tmp_path / path).exists()
    plan = select_impact(root=tmp_path, changed_paths=[path], groups=())
    assert plan.runnable, plan
    assert set(plan.selected_tests) == required
    assert "REVIEWED_CONTROL_CLOSURE" in plan.reason_codes
    oracle = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                ".github/scripts/mt01_v21_oracle.py"))
    assert oracle["CONTROL_TESTS"][path] == required
    proof = {"version": 2, "changed_paths": [path],
             "selected_tests": sorted(required), "selected_groups": []}
    ok, reasons = oracle["check_selection"](
        proof, base_groups=(), candidate_groups=(),
        changed_paths={path}, present_paths=required)
    assert ok, reasons
    proof["selected_tests"] = sorted(required - {"tests/test_ef02.py"})
    ok, reasons = oracle["check_selection"](
        proof, base_groups=(), candidate_groups=(),
        changed_paths={path}, present_paths=required)
    assert not ok
    assert "REQUIRED_TEST_OMITTED:tests/test_ef02.py" in reasons
    unknown = ".github/workflows/unreviewed-headless-preflight.yml"
    blocked = select_impact(root=tmp_path, changed_paths=[unknown], groups=())
    assert not blocked.runnable
    assert unknown + ":UNREVIEWED_CI_CONTROL" in blocked.missing_mapping




def test_ws3_exact_retirement_impact_requires_candidate_shape(tmp_path):
    from ai_commerce.engineering.impact_v21 import CONTROL_TESTS

    removed = (
        ".github/workflows/ef02-codex-msi-shell-probe.yml",
        ".github/workflows/ef02-codex-sandbox-probe.yml",
        ".github/workflows/ef02-a12-worktree-preflight.yml",
        ".github/workflows/ef02-agy-headless-diagnostic.yml",
    )
    installer = "scripts/EF02-Interactive-Runner-Task.ps1"
    required = {"tests/test_pr_merge_gate.py", "tests/test_mt01_v21.py"}
    for path in required:
        mk(tmp_path, path)
    mk(tmp_path, installer, "# existing installer, text update")
    for path in (*removed, installer):
        assert set(CONTROL_TESTS[path]) == required
    plan = select_impact(root=tmp_path, changed_paths=[*removed, installer], groups=())
    assert plan.runnable and set(plan.selected_tests) == required
    assert "REVIEWED_CONTROL_CLOSURE" in plan.reason_codes and not plan.missing_mapping
    for path in removed:
        f = mk(tmp_path, path)
        blocked = select_impact(root=tmp_path, changed_paths=[path], groups=())
        assert not blocked.runnable
        assert path + ":RETIREMENT_DELETION_REQUIRED" in blocked.missing_mapping
        f.unlink()
    (tmp_path / installer).unlink()
    blocked = select_impact(root=tmp_path, changed_paths=[installer], groups=())
    assert not blocked.runnable
    assert installer + ":RETIREMENT_INSTALLER_REQUIRED" in blocked.missing_mapping
    unknown = ".github/workflows/ef02-codex-another-probe.yml"
    blocked = select_impact(root=tmp_path, changed_paths=[unknown], groups=())
    assert not blocked.runnable and unknown + ":UNREVIEWED_CI_CONTROL" in blocked.missing_mapping
