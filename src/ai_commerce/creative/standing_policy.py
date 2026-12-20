"""A03 production authorization derived only in the protected owner launcher.

The protected launcher must load owner policy from its own native config and
obtain account and subscription-only observations independently. No request,
model output, generic environment default, CI fixture, or A10 local grant is
a source of authority. Parsing this format alone does not enroll a launcher.
"""
from __future__ import annotations

import re

from ai_commerce.core.provenance import canonical_bytes, sha256_bytes

from ._validation import CreativeValidationError, exact_fields, read_json
from .live import InvocationAuthorization
from .v2 import ModelConfiguration

_SCHEMA = "A03ProductionStandingPolicy.v1"
_ROUTE = "a10-m05-to-a03"
_TARGET = ("antigravity-cli", "gemini-4-neon-high", "high")
_STAGES = ("R2", "R3")
_DIGEST = re.compile(r"[0-9a-f]{64}", re.ASCII)
_ID = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}", re.ASCII)
_FIELDS = {
    "schema_version", "enabled", "policy_id", "route", "provider", "model",
    "effort", "account_binding_sha256", "subscription_only",
}


def resolve_a03_production_authorization(
    owner_policy_bytes: bytes, *, route: str, stage: str, config: ModelConfiguration,
    native_account_binding_sha256: str | None, native_credits_disabled: bool,
) -> InvocationAuthorization:
    """Bind existing owner authority; no per-job grant or internal budget.

    The trust boundary is whoever reads the protected owner configuration and
    native account/settings. Callers must never project those arguments from a
    ContentBrief, request, tool result controlled by a model, or test fixture.
    This authorization allows only the pinned subscription route. It neither
    verifies the provider's output nor grants benchmark, Training, or A04.
    """
    if type(owner_policy_bytes) is not bytes or not 0 < len(owner_policy_bytes) <= 4096:
        raise CreativeValidationError("A03_STANDING_POLICY_INVALID")
    if type(config) is not ModelConfiguration:
        raise CreativeValidationError("A03_STANDING_ROUTE_DENIED")
    try:
        policy = exact_fields(read_json(owner_policy_bytes.decode("utf-8")), _FIELDS)
    except (CreativeValidationError, UnicodeError) as exc:
        raise CreativeValidationError("A03_STANDING_POLICY_INVALID") from exc
    if (policy["schema_version"] != _SCHEMA or type(policy["enabled"]) is not bool
            or type(policy["policy_id"]) is not str or not _ID.fullmatch(policy["policy_id"])
            or type(policy["account_binding_sha256"]) is not str
            or not _DIGEST.fullmatch(policy["account_binding_sha256"])
            or policy["subscription_only"] is not True):
        raise CreativeValidationError("A03_STANDING_POLICY_INVALID")
    if not policy["enabled"]:
        raise CreativeValidationError("A03_STANDING_POLICY_DISABLED")
    if (route != _ROUTE or policy["route"] != _ROUTE or stage not in _STAGES
            or (policy["provider"], policy["model"], policy["effort"]) != _TARGET
            or (config.provider, config.model, config.effort) != _TARGET):
        raise CreativeValidationError("A03_STANDING_ROUTE_DENIED")
    if (native_credits_disabled is not True
            or type(native_account_binding_sha256) is not str
            or native_account_binding_sha256 != policy["account_binding_sha256"]):
        raise CreativeValidationError("A03_STANDING_NATIVE_POLICY_UNVERIFIED")
    # allow_spend is the existing invocation/consumption guard for this CLI;
    # the independently detected credits-off setting must remain in force at
    # launch. Do not interpret this bit as permission to buy quota or credits.
    ref = "a03-production-standing.v1:" + sha256_bytes(canonical_bytes(policy))
    return InvocationAuthorization(allow_network=True, allow_spend=True, authorization_ref=ref)
