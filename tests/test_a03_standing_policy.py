import json

import pytest

from ai_commerce.creative._validation import CreativeValidationError
from ai_commerce.creative.standing_policy import resolve_a03_production_authorization
from ai_commerce.creative.v2 import ModelConfiguration

ACCOUNT = "c" * 64
MODEL = ModelConfiguration("antigravity-cli", "gemini-4-neon-high", "high")


def policy(**extra):
    return json.dumps({
        "schema_version": "A03ProductionStandingPolicy.v1", "enabled": True,
        "policy_id": "test-owner-policy", "route": "a10-m05-to-a03",
        "provider": MODEL.provider, "model": MODEL.model, "effort": MODEL.effort,
        "account_binding_sha256": ACCOUNT, "subscription_only": True, **extra,
    }).encode()


def resolve(raw=None, **overrides):
    return resolve_a03_production_authorization(policy() if raw is None else raw, **{
        "route": "a10-m05-to-a03", "stage": "R2", "config": MODEL,
        "native_account_binding_sha256": ACCOUNT, "native_credits_disabled": True,
        **overrides,
    })


def test_standing_grant_without_budget_is_same_across_rounds_and_serializations():
    first = resolve()
    other = resolve(json.dumps(json.loads(policy()), sort_keys=True).encode(), stage="R3")
    assert first == other and first.allow_network and first.allow_spend
    assert first.authorization_ref.startswith("a03-production-standing.v1:")
    assert resolve(policy(policy_id="replacement")).authorization_ref != first.authorization_ref


@pytest.mark.parametrize("field, value", [
    ("stage", "A04"), ("stage", "TRAINING"), ("stage", "BENCHMARK"), ("route", "a03"),
    ("config", ModelConfiguration("antigravity-cli", "gemini-4-neon-low", "low")),
    ("config", ModelConfiguration("codex-cli", "any", "high")),
])
def test_out_of_scope_effects_and_model_substitution_are_denied(field, value):
    with pytest.raises(CreativeValidationError, match="A03_STANDING_ROUTE_DENIED"):
        resolve(**{field: value})


@pytest.mark.parametrize("kwargs", [
    {"native_account_binding_sha256": None}, {"native_account_binding_sha256": "0" * 64},
    {"native_credits_disabled": False}, {"native_credits_disabled": 1},
])
def test_unverified_account_or_credits_fail_before_a_grant_exists(kwargs):
    with pytest.raises(CreativeValidationError, match="A03_STANDING_NATIVE_POLICY_UNVERIFIED"):
        resolve(**kwargs)


def test_disabled_untrusted_extra_fields_and_duplicates_fail_closed():
    with pytest.raises(CreativeValidationError, match="A03_STANDING_POLICY_DISABLED"):
        resolve(policy(enabled=False))
    for bad in (policy(subscription_only=False), policy(budget=0), policy(enabled=1),
                policy(authorization_ref="payload-cannot-authorize"), policy()[:-1] + b',"enabled": true}'):
        with pytest.raises(CreativeValidationError, match="A03_STANDING_POLICY_INVALID"):
            resolve(bad)
