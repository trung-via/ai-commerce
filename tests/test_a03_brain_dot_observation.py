import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ai_commerce.remote import cdp_doorbell as d
# The existing fixture provides the same owner-bound binding used by the legacy tests.
from test_ef02_cdp_doorbell import BIND

EXPECTED = d.A03BrainDotReturn("a" * 64, "b" * 64, "exact:case-1")


def body(**extra):
    return json.dumps({
        "schema_version": "A03CreativeBrainResult.v1",
        "request_sha256": EXPECTED.request_sha256, "reservation_id": EXPECTED.reservation_id,
        "correlation_id": EXPECTED.correlation_id, "outcome": "STOP", "r2": {"reason": "No evidence"},
        "r3": None, **extra,
    })


@pytest.mark.parametrize("bad", [
    body(schema_version="A10ResearchResult.v1"), body(request_sha256="d" * 64),
    body(reservation_id="d" * 64), body(correlation_id="other"),
    body(model="invented"), body(usage=0), body(r3="x" * 65536),
    body()[:-1], body()[:-1] + ', "outcome": "STOP"}',
])
def test_a03_parser_rejects_cross_route_stale_injected_incomplete_duplicate_and_oversized(bad):
    with pytest.raises(ValueError, match="A03_BRAIN_DOT_RESPONSE_"):
        d._parse_a03_brain_dot_envelope(bad, EXPECTED)


def test_preserves_the_observed_bytes_without_reserialization():
    raw = "  " + body(r2={"reason": "Thật"}.copy()) + "\r\n"
    _, actual, digest = d._parse_a03_brain_dot_envelope(raw, EXPECTED)
    assert actual == raw.encode("utf-8")
    assert digest == hashlib.sha256(actual).hexdigest()


@pytest.mark.parametrize("case, expected_code", [
    ("complete", d.LOCAL_UI_EXISTING_TURN_RECONCILED),
    ("streaming", "A03_BRAIN_DOT_RESPONSE_PENDING"),
    ("unstable", "A03_BRAIN_DOT_RESPONSE_UNSTABLE"),
    ("foreign", "A03_BRAIN_DOT_RESPONSE_UNPROVEN"),
    ("wrong_prompt", "A03_BRAIN_DOT_REQUEST_INVALID"),
    ("send", "A03_BRAIN_DOT_REQUEST_INVALID"),
])
def test_w2_observation_reuses_exact_guard_and_never_sends(monkeypatch, case, expected_code):
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    url = f"https://chatgpt.com/dots/{'7' * 64}~{'8' * 32}"
    target_sha = hashlib.sha256(url.encode()).hexdigest()
    monkeypatch.setattr(d, "_OWNER_DOT_URL_SHA256", target_sha)
    user, assistant = f"Sentinel_{'11' * 16}", f"Sentinel_{'22' * 16}"
    prior = f"Sentinel_{'33' * 16}"
    clock, ctx, target = 900.0, "9" * 32, "8" * 32
    doc = hashlib.sha256(f"{ctx}:{target}:{clock.hex()}".encode()).hexdigest()
    prompt = EXPECTED.manifest() + "\nExact task fixture"
    samples = 0

    def read(script, args=None):
        nonlocal samples
        if script == d._DOCUMENT_CLOCK:
            return clock
        assert script == d._DOT_ASSISTANT_RESEARCH, "no mutating browser method was invoked"
        assert args["a03BrainReturn"] is True and "trainingReturn" not in args
        assert (args["expectedUserRef"], args["priorRefs"], args["text"]) == (user, [prior], prompt)
        samples += 1
        if case == "streaming" or (case == "unstable" and samples == 2):
            return {"status": "STREAMING", "userRef": user}
        return dict(status="COMPLETE", userRef=user, assistantRef=assistant,
                    directReply=True, replyToRef=prior if case == "foreign" else user,
                    authorEvidence="DOT_MESSAGE_MARKED", text=body())

    page = SimpleNamespace(url=url, evaluate=read)
    context = SimpleNamespace(pages=[page], new_cdp_session=lambda _p: SimpleNamespace(
        send=lambda _m: {"targetInfo": {"type": "page", "url": url, "targetId": target,
                                        "browserContextId": ctx}}, detach=lambda: None))
    browser = SimpleNamespace(contexts=[context], is_connected=lambda: True)
    wire = prompt if case != "wrong_prompt" else prompt.replace(EXPECTED.correlation_id, "changed")
    adapter = d.LocalChromeDoorbellAdapter(allow_submit=case == "send", send_only=True)
    result = adapter.dot_decision_ui(
        binding=replace(BIND, route_id="decision-project", generation=1), dot_url=url,
        message=wire, revalidate=lambda: None, observe=case != "send",
        document=doc, prior_refs=(prior,), expected_dot_sha256=target_sha,
        expected_user_turn_ref=user, account_id="acct-owner", a03_brain_return=EXPECTED,
        reserved_payload_sha256=hashlib.sha256(wire.encode()).hexdigest(), _attached_browser=browser,
    )
    assert result.code == expected_code
    assert not result.staged and result.assistant_research is None and result.assistant_training is None
    if case == "complete":
        w = result.assistant_a03_brain
        assert type(w) is d.A03BrainDotObservation and w.verified_by_doorbell
        assert samples == 2 and w.turn_ref == user and w.assistant_turn_ref == assistant
        assert w.assistant_bytes == body().encode() and w.expected == EXPECTED
        assert not replace(w).verified_by_doorbell
    else:
        assert result.assistant_a03_brain is None
