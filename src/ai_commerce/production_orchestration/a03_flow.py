"""Explicit selected direct A03 -> Flow-only companion -> local A04 consumer.

The old direct wire, parent and readiness receipt are unchanged. This module
uses the existing owner and sidecar custody, without adding a runtime stage,
queue, or provider effect.
"""
from __future__ import annotations

from ai_commerce.creative._validation import read_json
from ai_commerce.creative.flow_plan import (
    MAX_PLAN_BYTES, PLAN_KIND, binding, build_plan, need, payload_digest, validate_plan,
)
from ai_commerce.creative.models import require_digest
from ai_commerce.opportunity.signals.files import local_path, read_local

from .a03_brain_acceptance import _direct_store, _resume_direct, _direct_write_read
from .contracts import bytes_digest


def _parent(owner, key):
    from ai_commerce.media.generation import (
        inspect_a03_direct_production_package, _read_brain_sidecar,
    )
    store, task = _direct_store(owner, key)
    result = _resume_direct(store, task, read_only=True)
    need(result.status == "R2_R3_DIRECT_OUTPUT_VERIFIED", "FLOW_SELECTED_PARENT_REQUIRED")
    readiness = inspect_a03_direct_production_package(
        creative_store_root=store.creative.root, direct_task=task,
        observation_sha256=result.observation_sha256, r2_sha256=result.r2_sha256,
        r3_sha256=result.r3_sha256, package_sha256=result.package_sha256)
    package = _read_brain_sidecar(store, "brain-production-packages", result.package_sha256)
    return store, task, binding(task, readiness, package), package


def _read(store, sha):
    from ai_commerce.media.generation import _read_brain_sidecar
    require_digest(sha)
    return _read_brain_sidecar(store, PLAN_KIND, sha)


def _verified_plan(store, sha, parent_binding, package):
    plan = validate_plan(_read(store, sha), parent_binding=parent_binding, package=package)
    current = plan
    # Iterative traversal prevents recursion exhaustion; every step strictly
    # decrements its immutable revision number. Bound by existing plan limits.
    need(current["plan_revision"] <= 128, "FLOW_PLAN_REVISION_LIMIT")
    while current["parent_plan_sha256"] is not None:
        previous = validate_plan(_read(store, current["parent_plan_sha256"]),
                                 parent_binding=parent_binding, package=package)
        need(previous["plan_revision"] + 1 == current["plan_revision"] and
             payload_digest(previous) != payload_digest(current), "FLOW_REVISION_PARENT_INVALID")
        current = previous
    return plan


def commit_a03_flow_plan(owner, a10_request_sha256, *, candidate_path,
                         candidate_sha256, expected_parent_package_sha256,
                         parent_plan_sha256=None):
    """Persist a local authored candidate after independently verified R3 only.

    Explicit expected parent is mandatory; a historical journey is not
    automatically upgraded. This is storage-only, never a second model call.
    Returns the exact digest and readback; the caller passes that digest to A04.
    """
    store, _, parent_binding, package = _parent(owner, a10_request_sha256)
    require_digest(expected_parent_package_sha256)
    need(parent_binding["parent_package_sha256"] == expected_parent_package_sha256,
         "FLOW_EXPECTED_PARENT_MISMATCH")
    require_digest(candidate_sha256)
    raw = read_local(local_path(candidate_path), limit=MAX_PLAN_BYTES)
    need(bytes_digest(raw) == candidate_sha256, "FLOW_CANDIDATE_DIGEST_MISMATCH")
    candidate = read_json(raw.decode("utf-8"))
    revision = 1
    previous = None
    if parent_plan_sha256 is not None:
        previous = _verified_plan(store, parent_plan_sha256, parent_binding, package)
        revision = previous["plan_revision"] + 1
    need(revision <= 128, "FLOW_PLAN_REVISION_LIMIT")
    plan = build_plan(candidate, parent_binding=parent_binding, package=package,
                      revision=revision, parent_plan_sha256=parent_plan_sha256)
    if previous is not None:
        need(payload_digest(previous) != payload_digest(plan), "FLOW_REVISION_CONTENT_UNCHANGED")
    sha = _direct_write_read(store, PLAN_KIND, plan)
    return sha, _verified_plan(store, sha, parent_binding, package)


def read_a03_flow_plan(owner, a10_request_sha256, *, plan_sha256):
    """Reopen exact parent and content without repair, writes, or guessed paths."""
    store, _, parent_binding, package = _parent(owner, a10_request_sha256)
    return _verified_plan(store, plan_sha256, parent_binding, package)


def inspect_a04_flow_inputs(owner, a10_request_sha256, *, plan_sha256,
                            input_path, input_sha256):
    """Existing A03 owner transfer into A04's explicit fixture-only resolver."""
    from ai_commerce.media.flow_inputs import resolve_flow_dry_run
    store, task, parent_binding, package = _parent(owner, a10_request_sha256)
    plan = _verified_plan(store, plan_sha256, parent_binding, package)
    return resolve_flow_dry_run(plan=plan, plan_sha256=plan_sha256,
                               authorization_ref=task["authorization_ref"],
                               input_path=input_path, input_sha256=input_sha256, parent_package=package)
