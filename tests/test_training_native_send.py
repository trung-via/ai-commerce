"""Exact typed consumer, real local ledger, and no browser or native effects."""
from contextlib import nullcontext
from hashlib import sha256
from types import SimpleNamespace

import pytest

from ai_commerce.learning.training_native_send import send_first_reserved_training
from ai_commerce.learning.training_pilot import Round, Step, TrainingPilot
from ai_commerce.learning.training_v2 import TrainingLedger
from ai_commerce.remote import cdp_doorbell


@pytest.mark.parametrize("crash", (None, "open", "stage", "click", "pause-before-click", "revoke-before-click"))
def test_native_sender_fences_in_order_and_never_restores(crash, tmp_path, monkeypatch):
    ledger = TrainingLedger(tmp_path / "training.sqlite3")
    ledger.set_paused(False)
    dot = "b" * 64
    document = "d" * 64
    manifest = "f" * 64
    url = "https://chatgpt.com/dots/example"
    binding = SimpleNamespace(cdp_endpoint="fixture")
    page = object()
    refs = ("Sentinel_" + "a" * 32,)
    witness = "Sentinel_" + "b" * 32
    browser = object()
    trace = []
    calls = []
    offer = None
    grant_active = True
    def revalidate_grant():
        if not grant_active:
            raise ValueError("expired owner grant")
    sender_args = dict(
        ledger=ledger, manifest=manifest, dot=dot, url=url, binding=binding,
        account_id="fixture-owner", inventory=SimpleNamespace(_browser=lambda _: nullcontext(browser)),
        guard=lambda: None, revalidate_grant=revalidate_grant,
    )
    rounds = (Round("first", "recipe", "rubric", "case-one", 1),
              Round("next", "recipe", "rubric", "case-two", 1))
    def send(request):
        send_first_reserved_training(
            **sender_args, request=request, offer=offer,
            payload=sha256(offer.message.encode("ascii")).hexdigest(),
        )
    pilot = TrainingPilot(ledger, pilot_id="pilot", rounds=rounds, send=send)
    request = pilot.first_request
    turn = cdp_doorbell.TrainingDotReturn("1" * 64, "2" * 64, request.round_id, ("3" * 64, "4" * 64))
    offer = SimpleNamespace(turn=turn, message=turn.request_manifest() + "\nFrozen case")

    def result(code, **kwargs):
        return cdp_doorbell.LocalUISendResult(code, **kwargs)

    class FixedAdapterFixture:
        def __init__(self, **kwargs):
            assert kwargs["allow_submit"] and kwargs["send_only"]
        def dot_decision_ui(self, **kwargs):
            nonlocal grant_active
            calls.append(kwargs.get("capture") is not None)
            assert kwargs["_attached_browser"] is browser
            assert kwargs["training_send"] is turn and kwargs["message"] == offer.message
            if "capture" in kwargs:
                assert ledger.native_custody(request.round_id).fence == 0
                kwargs["before_open"]()
                assert ledger.native_custody(request.round_id).fence == 1
                trace.append("open")
                if crash == "open":
                    raise OSError
                notify = kwargs["_fresh_tab"]
                notify(cdp_doorbell._FreshProjectTab("context", "target"))
                notify(cdp_doorbell._FreshProjectTab("context", "target", "e" * 64, page, "about:blank"))
                notify(cdp_doorbell._FreshProjectTab("context", "target", document, page, url))
                kwargs["capture"](SimpleNamespace(document=document, prior_refs=refs))
                return result("READY", document=document, dot_target_sha256=dot)
            assert kwargs["document"] == document and kwargs["prior_refs"] == refs
            kwargs["before_stage"](refs)
            saved = ledger.native_custody(request.round_id)
            assert (saved.fence, saved.document, saved.prior_refs) == (2, document, refs)
            trace.append("stage")
            if crash == "stage":
                raise OSError
            kwargs["before_send"]()
            assert ledger.native_custody(request.round_id).fence == 3
            if crash == "pause-before-click":
                ledger.set_paused(True)
            if crash == "revoke-before-click":
                grant_active = False
            kwargs["_owned_click"][1](None)
            trace.append("click")
            if crash == "click":
                raise OSError
            kwargs["on_user_turn_witnessed"](witness)
            trace.append("USER")
            return result(cdp_doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED, staged=True,
                          document=document, dot_target_sha256=dot, turn_ref=witness)

    monkeypatch.setattr(cdp_doorbell, "LocalChromeDoorbellAdapter", FixedAdapterFixture)
    first = pilot.start(native_manifest_sha256=manifest)
    assert first == (Step.AWAITING_GRADE if crash is None else Step.UNKNOWN_EFFECT)
    order = ("open", "stage", "click", "USER")
    expected = {"open": order[:1], "stage": order[:2], "click": order[:3],
                "pause-before-click": order[:2], "revoke-before-click": order[:2], None: order}
    assert tuple(trace) == expected[crash]
    assert ledger.native_custody(request.round_id).user_ref == (witness if crash is None else None)
    prior_calls = list(calls)
    assert pilot.start(native_manifest_sha256=manifest) is Step.NOT_ADMITTED
    assert calls == prior_calls
