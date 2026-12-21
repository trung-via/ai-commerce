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
        "r3": None, "skills_applied": [], **extra,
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


@pytest.mark.parametrize("case", ["ready", "missing-before-stage", "loss-before-click", "loss-after-click",
                                  "wrong-document", "mixed-mode", "wrong-body-on-return"])
def test_a03_room_send_and_return_one_exact_document(monkeypatch, case):
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    monkeypatch.setattr(d, "_PROJECT_POLL_SECONDS", 0.0)
    monkeypatch.setattr(d, "_PROJECT_USER_OBSERVE_SECONDS", 0.2)
    url = f"https://chatgpt.com/dots/{'7' * 64}~{'8' * 32}"
    digest = hashlib.sha256(url.encode()).hexdigest()
    monkeypatch.setattr(d, "_OWNER_DOT_URL_SHA256", digest)
    clock, ctx, target = 900.0, "9" * 32, "8" * 32
    doc = hashlib.sha256(f"{ctx}:{target}:{clock.hex()}".encode()).hexdigest()
    owner = "Sentinel_" + "0" * 32
    prior, user, assistant = owner, "Sentinel_" + "1" * 32, "Sentinel_" + "2" * 32
    anchor = d.A03OwnerRoomAnchor(digest, owner, hashlib.sha256(b"owner-room").hexdigest(), "a"*64)
    scope = d.A03RoomTurnScope(anchor, "b"*64, "c"*40)
    prompt = EXPECTED.manifest() + "\nExact bound room task"
    stages, clicks, returned = [], [], []
    current_body = [None if case == "missing-before-stage" else "owner-room"]
    class Button:
        def evaluate(self, script, args):
            assert script == d._DOT_NATIVE_BUTTON_CURRENT and args["a03OwnerRoomMode"] is True
            return True
        def as_element(self): return self
        def click(self, **kwargs):
            clicks.append(True)
            if case == "loss-after-click": current_body[0] = None
    def read(script, args=None):
        if script == d._DOCUMENT_CLOCK: return clock
        if script == d._A03_DOT_OWNER_ROOM_TEXT:
            assert args["ownerUserRef"] == owner
            return current_body[0]
        assert args["a03OwnerRoomMode"] is True and "account_id" not in args
        if script == d._DOT_CHECK: return [prior]
        if script == d._DOT_INSERT: return "DOT_INSERT_STAGED_EXACT"
        if script == d._DOT_PROVE: return user
        if script == d._DOT_ASSISTANT_RESEARCH:
            returned.append(True)
            return dict(status="COMPLETE", userRef=user, assistantRef=assistant,
                        directReply=True, replyToRef=user, authorEvidence="DOT_MESSAGE_MARKED", text=body())
        raise AssertionError("unexpected script")
    page = SimpleNamespace(url=url, evaluate=read, wait_for_function=lambda *_a, **_k: Button())
    context = SimpleNamespace(pages=[page], new_cdp_session=lambda _p: SimpleNamespace(
        send=lambda _m: {"targetInfo": {"type": "page", "url": url, "targetId": target,
                                        "browserContextId": ctx}}, detach=lambda: None))
    browser = SimpleNamespace(contexts=[context], is_connected=lambda: True)
    tab = d._FreshProjectTab(ctx, target, doc, page, url)
    adapter = d.LocalChromeDoorbellAdapter(allow_submit=True, send_only=True)
    common = dict(binding=replace(BIND, route_id="decision-project", generation=1), dot_url=url,
                  message=prompt, revalidate=lambda: None, document=doc, prior_refs=(prior,),
                  expected_dot_sha256=digest, reserved_payload_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
                  a03_room_scope=scope, _attached_browser=browser)
    def before_send():
        stages.append("reserved")
        if case == "loss-before-click": current_body[0] = None
    if case in ("wrong-document", "wrong-body-on-return"):
        if case == "wrong-body-on-return": current_body[0] = "foreign"
        result = adapter.dot_decision_ui(**(common | dict(observe=True, a03_brain_return=EXPECTED,
            expected_user_turn_ref=user, document="0"*64 if case == "wrong-document" else doc)))
        assert result.code in ("A03_BRAIN_OWNER_ROOM_UNPROVEN", "PROJECT_POST_SEND_PAGE_MISSING")
        assert not returned and not clicks and result.assistant_a03_brain is None
        return
    result = adapter.dot_decision_ui(**common, a03_brain_send=EXPECTED,
        account_id="not-room" if case == "mixed-mode" else None,
        before_stage=lambda _: stages.append("stage"), before_send=before_send,
        on_user_turn_witnessed=lambda ref: stages.append(ref), _owned_click=(tab, lambda _: stages.append("click")))
    if case == "ready":
        assert result.code == d.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED and result.staged
        assert len(clicks) == 1 and stages == ["stage", "reserved", "click", user]
        result = adapter.dot_decision_ui(**common, observe=True, a03_brain_return=EXPECTED, expected_user_turn_ref=user)
        assert result.code == d.LOCAL_UI_EXISTING_TURN_RECONCILED
        witness = result.assistant_a03_brain
        assert witness.verified_by_doorbell and witness.account_id is None
        assert witness.room_anchor_sha256 == anchor.commitment and not witness.recovered_by_turn_ref
        assert witness.observed_document == doc and len(returned) == 2 and len(clicks) == 1
    elif case == "loss-after-click":
        assert result.staged and len(clicks) == 1 and user not in stages
        assert result.assistant_a03_brain is None
    else:
        assert not clicks and not result.staged
        assert result.code in ("A03_BRAIN_OWNER_ROOM_UNPROVEN", "A03_BRAIN_DOT_REQUEST_INVALID")
        if case in ("missing-before-stage", "mixed-mode"): assert not stages
