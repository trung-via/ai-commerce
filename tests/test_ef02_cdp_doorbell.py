"""Deterministic adapter tests: no real Chrome/account/message is involved."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace

import pytest

from ai_commerce.remote import cdp_doorbell as doorbell
from ai_commerce.remote.cdp_doorbell import (
    LocalChromeDoorbellAdapter, LocalChromeObserverAdapter, LocalChromeBrowserObserver,
    _OBSERVER_CHECK, _SEARCH_MARKER,
)
from ai_commerce.remote.conversation_binding import ResolvedBinding
from ai_commerce.remote.trusted_origin import (
    OriginError, PrivateOriginSnapshot, RendezvousEmission,
    RendezvousHit, RendezvousObservation,
)
from ai_commerce.wakehub_cdp import authenticated_turn as cdp_turn

URL = "https://chatgpt.com/c/00000000-0000-0000-0000-000000000001"
OTHER = "https://chatgpt.com/c/00000000-0000-0000-0000-000000000002"
EVENT = "ef02-completion-v1:" + "a" * 64
BIND = ResolvedBinding(
    route_id="route-A", generation=1, chat_url=URL,
    cdp_endpoint="http://127.0.0.1:9444",
)


@pytest.mark.parametrize("case", [
    "closed", "draft", "last", "last-at-recheck", "preserve-error", "missing", "wrong-context", "wrong-target",
    "navigated", "revoked", "close-error", "readback-error", "rejected-close", "unconfirmed-close",
    "replaced-page", "no-survivor", "draft-after-blank", "unrelated-cdp-error", "extra-context",
    "stale-survivor", "preflight-error", "draft-after-target-read", "delayed-close", "target-only",
])
def test_owned_project_tab_cleanup_fences_close_and_attributes_only_absent_target(monkeypatch, case):
    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    binding = replace(BIND, chat_url=selection.project_url)
    context_id, target_id = "a" * 32, "b" * 32
    samples, closes, checks, blanks, reads = [], [], [], [], []
    other = SimpleNamespace(target="c" * 32, url="about:blank")
    page = SimpleNamespace(target="d" * 32 if case == "wrong-target" else target_id,
                           url=selection.project_url)
    tab = doorbell._FreshProjectTab(context_id, target_id, "0" * 64, page)
    context = SimpleNamespace(pages=[other, page])
    if case in {"last", "preserve-error", "draft-after-blank"}:
        context.pages.remove(other)
    if case == "missing":
        context.pages.remove(page)
    if case == "replaced-page":
        context.pages[-1] = SimpleNamespace(target=target_id, url=selection.project_url)

    if case == "navigated":
        page.url = OTHER
    page.draft = case == "draft"

    def evaluate(script, args=None):
        samples.append(script)
        raise AssertionError("Cleanup must not inspect the DOM")

    if case == "target-only":
        tab = doorbell._FreshProjectTab(context_id, target_id)
    clock = [0.0]
    monkeypatch.setattr(doorbell, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))

    def close(method, params=None):
        if method == "Target.getBrowserContexts":
            return {"browserContextIds": []}
        if method == "Target.createTarget":
            assert params == {"url": "about:blank", "background": True}
            return {"targetId": new_page().target}
        if method == "Target.getTargets":
            if case == "delayed-close" and reads.count("post") == 1:
                context.pages.remove(page)
            if case == "draft-after-target-read":
                page.draft = True
            reads.append("post" if closes else "pre")
            if (case == "readback-error" and closes) or case == "preflight-error":
                raise RuntimeError("fixture lost the target list")
            return {"targetInfos": [{"targetId": candidate.target, "type": "page",
                                     "browserContextId": "0" * 32 if case == "wrong-context" else context_id}
                                    for candidate in context.pages
                                    if not (case == "stale-survivor" and candidate is other)]}
        assert (method, params) == ("Target.closeTarget", {"targetId": page.target})
        closes.append(page)
        if case not in {"rejected-close", "unconfirmed-close", "delayed-close"}:
            context.pages.remove(page)
        if case in {"close-error", "no-survivor"}:
            if case == "no-survivor":
                context.pages.clear()
            raise RuntimeError("fixture lost the close reply")
        return {"success": case != "rejected-close"}

    page.evaluate = evaluate

    def session(candidate):
        if case == "unrelated-cdp-error" and candidate is other:
            raise RuntimeError("unrelated page CDP probe must not be needed")
        info = dict(type="page", targetId=candidate.target, url=candidate.url,
                    browserContextId="0" * 32 if case == "wrong-context" else context_id)
        return SimpleNamespace(send=lambda _: {"targetInfo": info}, detach=lambda: None)

    def new_page():
        blank = SimpleNamespace(url="about:blank", target="f" * 32)
        blanks.append(blank)
        if case == "draft-after-blank":
            page.draft = True
        if case == "preserve-error":
            raise RuntimeError("fixture could not preserve the browser")
        context.pages.append(blank)
        return blank

    context.new_cdp_session = session

    browser = SimpleNamespace(contexts=[context], new_browser_cdp_session=lambda: SimpleNamespace(
        send=close, detach=lambda: None))

    if case == "extra-context":
        browser.contexts.append(SimpleNamespace(pages=[]))

    def revalidate():
        checks.append(True)
        if case == "last-at-recheck" and len(checks) == 1:
            context.pages.remove(other)
        return not (case == "revoked" and len(checks) == 2)

    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    adapter = LocalChromeDoorbellAdapter(inventory=SimpleNamespace(), allow_submit=True)
    signals = []
    result = adapter._cleanup_project_tab(
        binding=binding, browser=browser, tab=tab, revalidate=revalidate, note_step=signals.append)
    assert not samples
    if case in {"closed", "target-only", "delayed-close", "navigated", "last", "last-at-recheck", "close-error", "draft",
                "draft-after-blank", "draft-after-target-read", "unrelated-cdp-error", "extra-context"}:
        assert result == "CLOSED"
        assert context.pages == (blanks or [other]) and len(context.pages) == 1
        assert len(blanks) == (case in {"last", "last-at-recheck", "draft-after-blank"})
    elif case == "stale-survivor":
        assert result == "CLOSED" and len(blanks) == 1
        assert context.pages == [other, blanks[0]]
    elif case == "preflight-error":
        assert result == "PROBE_ERROR" and not closes
    elif case == "preserve-error":
        assert result == "WAIT_BROWSER" and len(blanks) == 1 and context.pages == [page]
    elif case == "replaced-page":
        assert result == "WAIT_BROWSER" and not samples
    elif case == "revoked":
        assert result == "RETIRED" and reads == ["pre"]
    elif case in {"missing", "wrong-context", "wrong-target"}:
        assert result == "WAIT_BROWSER"
    else:
        assert result == "CLOSE_UNKNOWN"
    attempted = {"closed", "target-only", "delayed-close", "navigated", "last", "last-at-recheck", "close-error", "readback-error",
                 "rejected-close", "unconfirmed-close", "no-survivor", "unrelated-cdp-error", "extra-context",
                 "stale-survivor", "draft", "draft-after-blank", "draft-after-target-read"}
    assert closes == ([page] if case in attempted else [])
    if case in {"unconfirmed-close", "no-survivor"}:
        assert reads.count("post") > 1 and clock[0] == pytest.approx(1)
    elif case == "delayed-close":
        assert reads.count("post") == 2 and clock[0] == doorbell._PROJECT_POLL_SECONDS
    else:
        assert reads.count("post") == (case in attempted - {"rejected-close"})
    if case in attempted:
        assert reads.count("pre") == (3 if blanks else 2)
        ack = ("T14_CLOSE_REJECTED" if case == "rejected-close" else
               "T14_CLOSE_ACK_UNKNOWN" if case in {"close-error", "no-survivor"} else "T14_CLOSE_ACK")
        expected = ["T13_CLOSE_CALL", ack]
        if case == "readback-error":
            expected.append("T15_CLOSE_READBACK_FAILED")
        elif case != "rejected-close":
            expected.extend([
                "T15_TARGET_PRESENT" if case == "unconfirmed-close" else "T15_TARGET_ABSENT",
                "T16_SURVIVOR_UNVERIFIED" if case == "no-survivor" else "T16_SURVIVOR_OBSERVED",
            ])
        assert signals == expected
    else:
        assert signals == []


class FakePage:
    def __init__(self, url=URL, *, gate="READY", proof=True, fail_step=None):
        self.url = url
        self.gate = gate
        self.proof = proof
        self.fail_step = fail_step
        self.counts = {"insert": 0, "click": 0, "prove": 0}
        self.submitted_text = None
        self.staged = False
        self.clicked = False

    def set_default_timeout(self, n):
        assert n == 3000

    def evaluate(self, script, args):
        assert args["url"] == URL
        assert (args["text"].startswith("[AI COMMERCE LOCAL CHAT WAKE]") or
                args["text"] == "kiểm tra")
        if "return 'READY'" in script:
            return self.gate
        if "document.execCommand(" in script:
            self.counts["insert"] += 1
            if self.fail_step == "insert":
                raise OSError("synthetic Chrome disconnect")
            self.staged = True
            return True
        if "button.click()" in script:
            self.counts["click"] += 1
            if self.fail_step == "click":
                raise OSError("synthetic ambiguous click")
            self.clicked = True
            self.submitted_text = args["text"]
            return True
        if "return found.length===1" in script:
            self.counts["prove"] += 1
            return self.proof and self.clicked
        if "return result.buttons.length === 1" in script:
            return self.staged
        raise AssertionError("unknown script execution")

    def wait_for_function(self, script, *, arg, timeout):
        assert timeout in (3000, 5000)
        if self.fail_step == "wait_ready" and timeout == 3000:
            raise TimeoutError("insert not accepted")
        if self.fail_step == "wait_proof" and timeout == 5000:
            raise TimeoutError("no visible user turn")
        assert self.evaluate(script, arg) is True


class FakeInventory:
    def __init__(self, *pages):
        self._pages = list(pages)
        self.calls = []

    @contextmanager
    def pages(self, endpoint):
        self.calls.append(endpoint)
        assert endpoint == BIND.cdp_endpoint
        yield self._pages


def call(inventory, *, enabled=True, event=EVENT):
    return LocalChromeDoorbellAdapter(
        allow_submit=enabled, inventory=inventory,
    ).send_wake(binding=BIND, message="caller-controlled result or diagnostic",
                event_id=event)


def test_doorbell_is_opt_in_and_does_not_attach_by_default():
    inv = FakeInventory(FakePage())
    outcome = call(inv, enabled=False)
    assert outcome.delivery_status == "UNSUPPORTED"
    assert outcome.error_code == "CDP_PROBE_DISABLED"
    assert inv.calls == []


def test_exact_chat_only_and_no_new_tabs_or_navigation():
    wrong = FakePage(OTHER)
    inv = FakeInventory(wrong)
    receipt = call(inv)
    assert receipt.error_code == "EXACT_CHAT_TAB_NOT_FOUND"
    assert wrong.counts["click"] == 0
    same1, same2 = FakePage(), FakePage()
    outcome = call(FakeInventory(same1, same2))
    assert outcome.error_code == "AMBIGUOUS_CHAT_TARGETS"
    assert same1.counts["click"] == same2.counts["click"] == 0


@pytest.mark.parametrize("gate", [
    "DRAFT_PRESENT", "GENERATION_ACTIVE", "SURFACE_UNPROVEN",
    "TARGET_PAGE_CHANGED", "OUTBOUND_ALREADY_PRESENT",
])
def test_unsafe_ui_never_stages_or_clicks(gate):
    page = FakePage(gate=gate)
    result = call(FakeInventory(page))
    assert result.delivery_status == "UNSUPPORTED"
    assert result.error_code == gate
    assert page.counts["insert"] == 0
    assert page.counts["click"] == 0


def test_exact_user_turn_observed_is_only_unknown_not_server_confirmed():
    page = FakePage()
    receipt = call(FakeInventory(FakePage(OTHER), page))
    assert receipt.delivery_status == "UNKNOWN"
    assert receipt.error_code == "UI_USER_TURN_OBSERVED"
    assert receipt.chat_delivery_proven is False
    assert receipt.brain_continuation_proven is False
    assert page.counts == {"insert": 1, "click": 1, "prove": 2}
    assert "event_id: " + EVENT in page.submitted_text
    assert "repository: trung-via/ai-commerce" in page.submitted_text
    assert "fresh_brain_sync_required: true" in page.submitted_text
    assert "caller-controlled" not in page.submitted_text
    assert "candidate_sha" not in page.submitted_text


def test_registered_doorbell_rejects_foreign_port_and_legacy_issue_selector(monkeypatch):
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    inv = FakeInventory(FakePage())
    adapter = LocalChromeDoorbellAdapter(allow_submit=True, inventory=inv, send_only=True)
    issue = "github-issue-created-v1:" + "b" * 64
    assert adapter.send_wake(binding=BIND, message="", event_id=issue).delivery_status == "UNSUPPORTED"
    result = adapter.send_registered_ui(
        binding=replace(BIND, cdp_endpoint="http://127.0.0.1:9555"), event_id=issue,
        marker_digest="a" * 64,
        revalidate=lambda: pytest.fail("foreign port reached authority"),
        before_stage=lambda *_: pytest.fail("foreign port reached staging"),
    )
    assert result.code == "NATIVE_DESKTOP_UNPROVEN" and not result.staged
    assert inv.calls == []


@pytest.mark.parametrize(("fault", "expected"), [
    (None, doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED),
    ("slugged", doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED),
    ("unconfigured-proven", doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED),
    ("unconfigured-alias", "PROJECT_ALIAS_RECONCILE_REQUIRED"),
    ("unconfigured-wrong-uuid", "PROJECT_ALIAS_RECONCILE_REQUIRED"),
    ("unconfigured-duplicate", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS"),
    ("near-alias", "PROJECT_USER_TURN_UNVERIFIED"),
    ("near-project", "PROJECT_USER_TURN_UNVERIFIED"),
    ("wrong-post-project", "PROJECT_USER_TURN_UNVERIFIED"),
    ("account", "ACCOUNT_UNPROVEN"),
    ("project", "PROJECT_SURFACE_UNVERIFIED"),
    ("target-drift", "PROJECT_SURFACE_UNVERIFIED"),
    ("document-drift", "TARGET_PAGE_CHANGED"),
    ("post-target-drift", "PROJECT_USER_TURN_UNVERIFIED"),
    ("duplicate-route", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS"),
    ("duplicate-alias", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS"),
    ("competing-turn", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS"),
    ("disconnected", "PROJECT_CDP_UNAVAILABLE"),
])
def test_project_doorbell_binds_first_send_and_observes_stable_project_turn(monkeypatch, fault, expected):
    """Synthetic browser observations through the doorbell's production CDP inventory contract."""
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    alias = "g-p-fixture-ai-commerce"
    slugged_routes = {"slugged": alias, "duplicate-alias": alias,
                      "unconfigured-alias": alias, "unconfigured-proven": alias,
                      "unconfigured-wrong-uuid": alias, "unconfigured-duplicate": alias,
                      "near-alias": alias + "-other",
                      "near-project": "g-p-fixture2-ai-commerce", "wrong-post-project": "g-p-other-ai-commerce"}
    selection = doorbell.ProjectSelection(
        "g-p-fixture", "fixture-account" if fault == "account" else None,
        alias if fault in slugged_routes and not fault.startswith("unconfigured-") else None)
    binding = replace(BIND, chat_url=selection.project_url)
    server = URL.replace("/c/", f"/g/{slugged_routes.get(fault, selection.project_id)}/c/")
    canonical = URL.replace("/c/", f"/g/{selection.project_id}/c/")
    ephemeral = server.rsplit("/", 1)[0] + "/local-chatgpt%3Afixture"
    calls = []

    class Page:
        url = selection.project_url
        clock = 123
        target_id = "a" * 32

        def evaluate(self, script, args=None):
            if script == doorbell._DOCUMENT_CLOCK:
                return self.clock
            assert (args["text"], args["url"]) == (message, self.url)
            if fault == "account":
                assert args["account_id"] == selection.account_id
            else:
                assert "account_id" not in args and args["projectHome"] == selection.project_url
            if script == doorbell._CHECK:
                return "ACCOUNT_UNPROVEN" if fault == "account" else "READY"
            if script == doorbell._PRE_STAGE_REFS:
                return []
            if script == doorbell._PROJECT_ALIAS_ASSOCIATION:
                assert self.url == server and args["canonicalChatUrl"] == canonical
                calls.append("read-association")
                return fault in ("unconfigured-proven", "unconfigured-duplicate")
            if script == doorbell._EXISTING_USER_TURN:
                assert self.url == server
                calls.append("observe-server")
                return "fixture-turn"
            if script == doorbell._PROJECT_COMPETING_TURN:
                return fault == "competing-turn"
            if script == doorbell._CLICK:
                assert args["standbyRefs"] == [] and calls[-1] == "fence"
                calls.append("send")
                self.url = ephemeral
                if fault == "disconnected":
                    raise ConnectionError()
                return []
            assert script in (doorbell._INSERT, doorbell._READY)
            if script == doorbell._INSERT:
                calls.append("stage")
            return True

        def wait_for_function(self, script, *, arg, timeout, polling):
            assert (timeout, polling) == (3000, 100) and self.evaluate(script, arg)

    page = Page()
    message = "[AI COMMERCE PROJECT DECISION WAKE]\nfixture manifest"
    if fault == "project":
        page.url = selection.project_url.replace("g-p-fixture", "g-p-other")
    if fault == "target-drift":
        page.target_id = "c" * 32

    def session(candidate):
        details = {"type": "page", "targetId": candidate.target_id, "browserContextId": "b" * 32,
                   "url": candidate.url}
        return SimpleNamespace(send=lambda _: {"targetInfo": details}, detach=lambda: None)

    context = SimpleNamespace(pages=[page], new_cdp_session=session)

    @contextmanager
    def browser(endpoint):
        assert endpoint == BIND.cdp_endpoint
        yield SimpleNamespace(contexts=[context])

    def transition(_):
        if page.url != ephemeral:
            return
        assert selection.chat_id(page.url) is None
        calls.append("observe-ephemeral")
        page.url = server
        if fault == "post-target-drift":
            page.target_id = "c" * 32
        if fault in ("duplicate-route", "duplicate-alias", "unconfigured-duplicate", "competing-turn"):
            duplicate = Page()
            if fault in ("duplicate-alias", "unconfigured-duplicate"):
                duplicate.url = server.replace(f"/{alias}/", f"/{selection.project_id}/")
            elif fault == "duplicate-route":
                duplicate.url = server
            else:
                duplicate.url = server[:-1] + ("0" if server[-1] != "0" else "1")
            duplicate.target_id = "d" * 32
            context.pages.append(duplicate)

    clock = iter((0, 1, 6, 7, 8))
    monkeypatch.setattr(doorbell.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(doorbell.time, "sleep", transition)
    adapter = LocalChromeDoorbellAdapter(allow_submit=True, inventory=SimpleNamespace(_browser=browser))
    pinned = Page()
    document = adapter._surface_commitment(context, pinned, pinned.clock)

    def fence():
        calls.append("fence")
        if fault == "document-drift":
            page.clock += 1

    args = dict(selection=selection, message=message, revalidate=lambda: None, document=document, before_send=fence)
    assert adapter.project_decision_ui(binding=BIND, **args).code == "PROJECT_TARGET_UNVERIFIED"
    result = adapter.project_decision_ui(binding=binding, **args)
    assert result.code == expected
    if fault in (None, "slugged"):
        assert (result.chat_url, result.turn_ref) == (server, "fixture-turn")
        assert calls == ["stage", "fence", "send", "observe-ephemeral", "observe-server", "observe-server"]
    elif fault == "unconfigured-proven":
        assert (result.chat_url, result.turn_ref) == (canonical, "fixture-turn")
        assert selection.chat_id(server) is None and calls.count("read-association") == 4
        observed = adapter.project_decision_ui(
            binding=binding, selection=selection, message=message, revalidate=lambda: None,
            document=document, observe=True)
        assert (observed.code, observed.chat_url, observed.turn_ref, observed.staged) == (
            doorbell.LOCAL_UI_EXISTING_TURN_RECONCILED, canonical, "fixture-turn", False)
    else:
        assert result.chat_url is None and result.turn_ref is None
        if fault in ("unconfigured-alias", "unconfigured-wrong-uuid"):
            assert calls == ["stage", "fence", "send", "observe-ephemeral", "read-association", "observe-server"]
            observed = adapter.project_decision_ui(
                binding=binding, selection=selection, message=message, revalidate=lambda: None,
                document=document, observe=True)
            assert observed.code == "PROJECT_ALIAS_RECONCILE_REQUIRED" and not observed.staged
        elif fault in slugged_routes and fault not in ("duplicate-alias", "unconfigured-duplicate"):
            assert calls == ["stage", "fence", "send", "observe-ephemeral"]
    assert result.staged == ("send" in calls)
    assert calls.count("send") <= 1


def test_project_selection_rejects_configured_alias_for_another_project():
    for alias in ("g-p-other-ai-commerce", "g-p-fixture2-ai-commerce", "g-p-fixture-ai-commerce/c/"):
        with pytest.raises(ValueError, match="PROJECT_SELECTION_INVALID"):
            doorbell.ProjectSelection("g-p-fixture", "fixture-account", alias)


def test_direct_project_readback_rejects_changed_reserved_payload_before_cdp(monkeypatch):
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    adapter = LocalChromeDoorbellAdapter(inventory=SimpleNamespace(
        _browser=lambda _: pytest.fail("wrong payload reached CDP")))
    result = adapter.project_decision_ui(
        binding=replace(BIND, chat_url=selection.project_url), selection=selection,
        message="[AI COMMERCE PROJECT DECISION WAKE]\nmodified fixture",
        revalidate=lambda: pytest.fail("wrong payload reached revalidation"),
        document="a" * 64, observe=True, reserved_payload_sha256="b" * 64,
    )
    assert result.code == "PROJECT_PAYLOAD_CHANGED" and not result.staged and result.turn_ref is None


@pytest.mark.parametrize("alias", [None, "g-p-fixture-ai-commerce"])
@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("connected", [False, True])
def test_project_first_binding_direct_loads_without_reusing_existing_project_tabs(monkeypatch, alias, direct, connected):
    project_id = doorbell._OWNER_PROJECT_ID if direct else "g-p-fixture"
    if direct and alias is not None:
        alias = project_id + "-ai-commerce"
    selection = doorbell.ProjectSelection(project_id, chat_route_alias=alias)
    binding = ResolvedBinding(BIND.route_id, BIND.generation, selection.project_url, BIND.cdp_endpoint)
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    events = []
    old = SimpleNamespace(url=selection.project_url, draft="existing owner draft")
    other = SimpleNamespace(url=selection.project_url, draft="another existing draft")

    def unexpected_sleep(_):
        pytest.fail("a fresh READY Project should require no sleep")

    monkeypatch.setattr(doorbell, "time", SimpleNamespace(sleep=unexpected_sleep))

    class FreshPage:
        url = "about:blank"

        def goto(self, url, *, wait_until, timeout):
            assert url == selection.project_url
            expected = ("domcontentloaded", doorbell._PROJECT_NAVIGATION_MS) if direct else ("load", 10000)
            assert (wait_until, timeout) == expected
            self.url = url
            events.append("direct-load")

        def evaluate(self, script, args=None):
            if script == doorbell._DOCUMENT_CLOCK:
                return 2500
            assert args["documentClock"] == 2500
            if script == doorbell._CHECK:
                return "READY"
            assert script == doorbell._PRE_STAGE_REFS
            return []

    fresh = FreshPage()

    def new_page():
        assert events == ["reserved"]
        context.pages.append(fresh)
        return fresh

    def session(page):
        assert page is fresh
        info = {"type": "page", "targetId": "a" * 32, "browserContextId": "b" * 32, "url": page.url}
        return SimpleNamespace(send=lambda method: {"targetInfo": info}, detach=lambda: None)

    context = SimpleNamespace(pages=[old, other], new_page=new_page, new_cdp_session=session)

    @contextmanager
    def browser(endpoint):
        assert endpoint == BIND.cdp_endpoint
        yield SimpleNamespace(contexts=[context])

    adapter = LocalChromeDoorbellAdapter(allow_submit=True, inventory=SimpleNamespace(_browser=browser))
    captured = []
    checks = []
    options = {"revalidate_connected": lambda: checks.append("connected")} if connected else {}
    result = adapter.project_decision_ui(
        binding=binding, selection=selection, message="[AI COMMERCE PROJECT DECISION WAKE]\nfixture",
        revalidate=lambda: checks.append("full"), capture=captured.append,
        before_open=lambda: events.append("reserved"), **options,
    )
    assert result.code == "READY" and not result.staged
    assert len(captured) == 1 and captured[0].clock == 2500 and captured[0].prior_refs == ()
    assert events == ["reserved", "direct-load"] and context.pages == [old, other, fresh]
    assert (old.draft, other.draft) == ("existing owner draft", "another existing draft")
    assert checks == (["full", "connected", "full", "full", "connected", "connected"]
                      if connected else ["full"] * 6)


def _install_fake_playwright(monkeypatch):
    import sys
    from types import ModuleType

    class FakePlaywrightError(Exception):
        pass

    class FakePlaywrightTimeoutError(FakePlaywrightError):
        pass

    fake_pkg = ModuleType("playwright")
    fake_sync = ModuleType("playwright.sync_api")
    fake_sync.Error = FakePlaywrightError
    fake_sync.TimeoutError = FakePlaywrightTimeoutError
    monkeypatch.setitem(sys.modules, "playwright", fake_pkg)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync)
    return FakePlaywrightError, FakePlaywrightTimeoutError


def _untouched_project_tab(url: str):
    def forbidden(*args, **kwargs):
        raise AssertionError("historical Project tab must never be inspected or mutated")

    return SimpleNamespace(
        url=url, draft="historical tab",
        evaluate=forbidden, goto=forbidden, reload=forbidden, click=forbidden,
    )


@pytest.mark.parametrize(("case", "expected_code", "expected_gotos", "expected_reloads", "expected_captures",
                          "expected_clock"), [
    ("normal-ready", "READY", 1, 0, 1, 1000),
    ("nav-timeout-project-reload-ready", "READY", 1, 1, 1, 2000),
    ("nav-transient-project-reload-ready", "READY", 1, 1, 1, 2000),
    ("nav-timeout-pristine-blank-retry-ready", "READY", 2, 0, 1, 2000),
    ("nav-timeout-already-ready", "READY", 1, 0, 1, 1000),
    ("readiness-expiry-loading-reload-ready", "READY", 1, 1, 1, 2000),
    ("repeated-nav-timeout-then-reload-timeout", "PROJECT_SURFACE_UNVERIFIED", 1, 1, 0, None),
    ("repeated-nav-timeout-then-readiness-expiry", "PROJECT_SURFACE_UNVERIFIED", 1, 1, 0, None),
    ("repeated-readiness-expiry-after-reload", "PROJECT_SURFACE_UNVERIFIED", 1, 1, 0, None),
    ("repeated-blank-retry-then-readiness-expiry", "PROJECT_SURFACE_UNVERIFIED", 2, 0, 0, None),
    ("stale-clock-after-reload", "TARGET_PAGE_CHANGED", 1, 1, 0, None),
    ("target-changed-after-reload", "TARGET_PAGE_CHANGED", 1, 1, 0, None),
])
def test_project_fresh_capture_adaptive_recovery_adapter_flows(
        monkeypatch, case, expected_code, expected_gotos, expected_reloads, expected_captures, expected_clock):
    FakePlaywrightError, FakePlaywrightTimeoutError = _install_fake_playwright(monkeypatch)
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    binding = ResolvedBinding(BIND.route_id, BIND.generation, selection.project_url, BIND.cdp_endpoint)
    message = "[AI COMMERCE PROJECT DECISION WAKE]\nAdaptive recovery fixture"
    payload = hashlib.sha256(message.encode("ascii")).hexdigest()
    old1 = _untouched_project_tab(selection.project_url)
    old2 = _untouched_project_tab(selection.project_url)
    elapsed_ms = 0

    def sleep(seconds):
        nonlocal elapsed_ms
        elapsed_ms += round(seconds * 1000)

    monkeypatch.setattr(doorbell, "time", SimpleNamespace(monotonic=lambda: elapsed_ms / 1000, sleep=sleep))

    opens, reservations, captured, steps = [], [], [], []
    post_reload_checks = 0

    class FreshPage:
        url = "about:blank"
        clock = 1000
        target_id = "a" * 32
        context_id = "b" * 32
        gotos = 0
        reloads = 0
        probes = 0

        def goto(self, url, *, wait_until, timeout):
            assert url == selection.project_url
            assert (wait_until, timeout) == ("domcontentloaded", doorbell._PROJECT_NAVIGATION_MS)
            self.gotos += 1
            if self.gotos == 1:
                if case in ("nav-timeout-pristine-blank-retry-ready", "repeated-blank-retry-then-readiness-expiry"):
                    raise FakePlaywrightTimeoutError("Page.goto: Timeout 60000ms exceeded")
                self.url = url
                if case in ("nav-timeout-project-reload-ready", "nav-timeout-already-ready",
                            "repeated-nav-timeout-then-reload-timeout",
                            "repeated-nav-timeout-then-readiness-expiry",
                            "stale-clock-after-reload", "target-changed-after-reload"):
                    raise FakePlaywrightTimeoutError("Page.goto: Timeout 60000ms exceeded")
                if case == "nav-transient-project-reload-ready":
                    raise FakePlaywrightError("Page.goto: net::ERR_CONNECTION_RESET at https://chatgpt.com/")
                return
            self.url = url
            self.clock = 2000

        def reload(self, *, wait_until, timeout):
            assert (wait_until, timeout) == ("domcontentloaded", doorbell._PROJECT_NAVIGATION_MS)
            self.reloads += 1
            if case == "repeated-nav-timeout-then-reload-timeout":
                raise FakePlaywrightTimeoutError("Page.reload: Timeout 60000ms exceeded")
            if case == "target-changed-after-reload":
                self.clock = 2000
                self.target_id = "c" * 32
                return
            if case != "stale-clock-after-reload":
                self.clock = 2000

        def evaluate(self, script, args=None):
            nonlocal post_reload_checks
            if script == doorbell._DOCUMENT_CLOCK:
                return self.clock
            assert args["documentClock"] == self.clock
            if script == doorbell._PROJECT_RECOVERY_PROBE:
                self.probes += 1
                if args["recoveryMode"] == "blank":
                    assert self.url == "about:blank" and args["url"] == "about:blank"
                    return "RECOVERABLE_BLANK"
                assert args["recoveryMode"] == "project" and args["url"] == selection.project_url
                return "RECOVERABLE_LOADING"
            if script == doorbell._CHECK:
                assert args["url"] == selection.project_url
                if case in ("normal-ready", "nav-timeout-already-ready"):
                    return "READY"
                if case in ("nav-timeout-project-reload-ready", "nav-transient-project-reload-ready"):
                    return "READY" if self.reloads == 1 else "SURFACE_UNPROVEN"
                if case == "nav-timeout-pristine-blank-retry-ready":
                    return "READY" if self.gotos == 2 else "SURFACE_UNPROVEN"
                if case == "readiness-expiry-loading-reload-ready":
                    if self.reloads == 0:
                        return "SURFACE_UNPROVEN"
                    post_reload_checks += 1
                    return "SURFACE_UNPROVEN" if post_reload_checks == 1 else "READY"
                return "SURFACE_UNPROVEN"
            if script == doorbell._PRE_STAGE_REFS:
                return []
            raise AssertionError("capture must never run stage or Send scripts")

    fresh = FreshPage()

    def new_page():
        opens.append(fresh)
        context.pages.append(fresh)
        return fresh

    def session(candidate):
        assert candidate is fresh
        info = {"type": "page", "targetId": candidate.target_id, "browserContextId": candidate.context_id,
                "url": candidate.url}
        return SimpleNamespace(send=lambda method: {"targetInfo": info}, detach=lambda: None)

    context = SimpleNamespace(pages=[old1, old2], new_page=new_page, new_cdp_session=session)
    attached = SimpleNamespace(contexts=[context], is_connected=lambda: True)

    @contextmanager
    def browser(endpoint):
        assert endpoint == BIND.cdp_endpoint
        yield attached

    adapter = LocalChromeDoorbellAdapter(allow_submit=True, inventory=SimpleNamespace(_browser=browser))
    result = adapter.project_decision_ui(
        binding=binding, selection=selection, message=message, revalidate=lambda: None,
        capture=captured.append, before_open=lambda: reservations.append("opening"),
        reserved_payload_sha256=payload, note_step=steps.append, native_send=True,
    )
    assert result.code == expected_code and result.staged is False
    assert (len(reservations), len(opens), fresh.gotos, fresh.reloads, len(captured)) == (
        1, 1, expected_gotos, expected_reloads, expected_captures)
    assert context.pages == [old1, old2, fresh]
    assert (old1.draft, old2.draft) == ("historical tab", "historical tab")
    assert set(steps) <= {
        "T02_CDP_CONNECT_BEGIN", "T02_CDP_CONNECTED",
        "T03_OPENING_RESERVED", "T03_PRE_OPEN_GUARD_OK", "T03_FRESH_TAB",
        "T04_NAVIGATION_BEGIN", "T04_NAVIGATION_RETURNED", "T05_COMPOSER_READY",
    }
    assert steps.index("T03_OPENING_RESERVED") < steps.index("T03_PRE_OPEN_GUARD_OK") < steps.index("T03_FRESH_TAB")
    assert ("T05_COMPOSER_READY" in steps) == (expected_code == "READY")
    if expected_captures:
        expected_identity = hashlib.sha256(
            f"{fresh.context_id}:{fresh.target_id}:{float(expected_clock).hex()}".encode("ascii")
        ).hexdigest()
        assert captured[0] == doorbell.LocalUISurface(expected_identity, expected_clock, ())
    if case == "nav-timeout-already-ready":
        assert fresh.probes == 0


@pytest.mark.parametrize("case", [
    "other-tab-navigates-in-before-open", "delayed-page", "unproven-default",
    "other-tab-added-in-revalidate",
    "other-tab-closed-in-revalidate",
    "trailing-slash-and-lagging-cdp-url-pinned-stage",
    "context-changed-before-open",
    "context-changed-before-new-page",
    "revalidate-stopped-before-new-page",
    "new-page-exception-no-retry", "missing-receipt", "ambiguous-receipt", "old-target", "mapping-timeout",
    "new-page-not-blank",
    "new-page-cdp-not-blank",
    "post-nav-wrong-query",
    "post-nav-wrong-origin", "post-nav-wrong-project",
    "new-target-draft", "new-target-active-generation", "new-target-account-unproven",
    "legacy-non-direct-still-rejects-tab-churn",
])
def test_direct_project_fresh_capture_ignores_other_tab_churn_and_preserves_fail_closed_custody(monkeypatch, case):
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    monkeypatch.setattr(doorbell, "time", SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda _: None))
    direct = case != "legacy-non-direct-still-rejects-tab-churn"
    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID if direct else "g-p-fixture")
    binding = ResolvedBinding(BIND.route_id, BIND.generation, selection.project_url, BIND.cdp_endpoint)
    message = "[AI COMMERCE PROJECT DECISION WAKE]\nDirect flat fixture"
    payload = hashlib.sha256(message.encode("ascii")).hexdigest() if direct else None

    class UntouchedTab:
        def __init__(self, initial_url, *, forbid_url=False):
            self._url = initial_url
            self._forbid_url = forbid_url
            self.draft = "unrelated owner tab"

        @property
        def url(self):
            if self._forbid_url:
                raise AssertionError("direct fresh capture/stage must not inspect unrelated tab URLs")
            return self._url

        @url.setter
        def url(self, value):
            self._url = value

        def evaluate(self, *_args, **_kwargs):
            raise AssertionError("unrelated tab must never be evaluated")

    other1 = UntouchedTab("https://chatgpt.com/c/unrelated", forbid_url=direct)
    other2 = UntouchedTab(selection.project_url, forbid_url=direct)
    opens, reservations, captured, steps, trace = [], [], [], [], []
    fresh_tabs = []

    class FreshPage:
        url = "about:blank"
        clock = 3100
        target_id = "a" * 32
        context_id = "b" * 32
        gotos = 0
        cdp_url = None
        staged = False
        clicked = False

        def goto(self, url, *, wait_until, timeout):
            assert url == selection.project_url
            self.gotos += 1
            if case == "trailing-slash-and-lagging-cdp-url-pinned-stage":
                self.url = url + "/"
                self.cdp_url = "about:blank"
            elif case == "post-nav-wrong-query":
                self.url = url + "?extra=1"
            elif case == "post-nav-wrong-origin":
                self.url = url.replace("chatgpt.com", "evil.example")
            elif case == "post-nav-wrong-project":
                self.url = "https://chatgpt.com/g/g-p-other-project/project"
            else:
                self.url = url

        def evaluate(self, script, args=None):
            if script == doorbell._DOCUMENT_CLOCK:
                return self.clock
            if script == doorbell._CHECK:
                assert args.get("directFreshSurface") is True
                return {
                    "new-target-draft": "DRAFT_PRESENT",
                    "new-target-active-generation": "GENERATION_ACTIVE",
                    "new-target-account-unproven": "ACCOUNT_UNPROVEN",
                }.get(case, "READY")
            if script == doorbell._PRE_STAGE_REFS:
                return []
            if script == doorbell._INSERT:
                self.staged = True
                trace.append("insert")
                return True
            if script == doorbell._READY:
                return self.staged
            if script == doorbell._EXISTING_USER_TURN:
                assert "directFreshSurface" not in args
                return doorbell._EXACT_BUBBLE_WITHOUT_REF if self.clicked else False
            raise AssertionError("unexpected script")

        def wait_for_function(self, script, *, arg, **_):
            assert script == doorbell._READY and self.evaluate(script, arg) is True

        def evaluate_handle(self, script, args):
            assert script == doorbell._PROJECT_NATIVE_BUTTON and args.get("directFreshSurface") is True

            class SendButton:
                def evaluate(self, s, a):
                    assert s == doorbell._PROJECT_NATIVE_BUTTON_CURRENT and a.get("directFreshSurface") is True
                    return True

                def click(self, *, timeout):
                    fresh.clicked = True
                    trace.append("click")

            return SimpleNamespace(as_element=lambda: SendButton())

    fresh = FreshPage()

    def new_page():
        trace.append("new_page")
        opens.append(fresh)
        if case == "new-page-exception-no-retry":
            raise RuntimeError("private new_page failure https://chatgpt.com/secret")
        if case == "new-page-not-blank":
            fresh.url = "https://chatgpt.com/other"
        if case == "new-page-cdp-not-blank":
            fresh.cdp_url = "https://chatgpt.com/other"
        context.pages.append(fresh)
        return fresh

    intruder = UntouchedTab("about:blank", forbid_url=True)

    def protocol(method, params=None):
        if method == "Target.getBrowserContexts":
            return {"browserContextIds": [fresh.context_id] if case == "unproven-default" else []}
        if method == "Target.getTargets":
            return {"targetInfos": [dict(type="page", browserContextId=fresh.context_id, targetId="c" * 32)]}
        assert method == "Target.createTarget" and params == {"url": "about:blank", "background": True}
        context.pages.append(intruder)
        new_page()
        if case == "missing-receipt":
            return {}
        if case == "ambiguous-receipt":
            return {"targetId": fresh.target_id, "targetIds": ["d" * 32]}
        if case == "old-target":
            return {"targetId": "c" * 32}
        if case in {"mapping-timeout", "delayed-page"}:
            context.pages.remove(fresh)
        return {"targetId": fresh.target_id}

    def wait(event, timeout):
        assert event == "page" and timeout == 60_000
        if case == "delayed-page":
            assert fresh_tabs == [doorbell._FreshProjectTab(fresh.context_id, fresh.target_id)]
            context.pages.append(fresh)
            return fresh
        raise TimeoutError()

    def session(candidate):
        if candidate is intruder:
            return SimpleNamespace(send=lambda _: {"targetInfo": dict(
                type="page", browserContextId=fresh.context_id, targetId="d" * 32)}, detach=lambda: None)
        assert candidate is fresh
        info = {
            "type": "page", "targetId": candidate.target_id, "browserContextId": candidate.context_id,
            "url": candidate.cdp_url if candidate.cdp_url is not None else candidate.url,
        }
        return SimpleNamespace(send=lambda method: {"targetInfo": info}, detach=lambda: None)

    context = SimpleNamespace(pages=[other1, other2], wait_for_event=wait, new_cdp_session=session)
    attached = SimpleNamespace(contexts=[context], is_connected=lambda: True,
                               new_browser_cdp_session=lambda: SimpleNamespace(send=protocol, detach=lambda: None))

    @contextmanager
    def browser(endpoint):
        assert endpoint == BIND.cdp_endpoint
        yield attached

    def before_open():
        reservations.append("opening")
        trace.append("before_open")
        if case in ("other-tab-navigates-in-before-open", "legacy-non-direct-still-rejects-tab-churn"):
            other1._url = "https://chatgpt.com/c/navigated-elsewhere"
        if case == "context-changed-before-new-page":
            attached.contexts.append(SimpleNamespace(pages=[]))

    def revalidate():
        trace.append("full")
        if reservations and not opens:
            if case == "other-tab-added-in-revalidate":
                context.pages.append(UntouchedTab("https://chatgpt.com/c/new-human-tab", forbid_url=True))
            elif case == "other-tab-closed-in-revalidate":
                context.pages.remove(other2)
            elif case == "revalidate-stopped-before-new-page":
                raise ValueError("SUPERVISOR_STOPPED")

    def revalidate_connected():
        trace.append("connected")
        if case == "context-changed-before-open":
            attached.contexts.append(SimpleNamespace(pages=[]))

    adapter = LocalChromeDoorbellAdapter(allow_submit=True, inventory=SimpleNamespace(_browser=browser))
    kwargs = dict(
        binding=binding, selection=selection, message=message,
        revalidate=revalidate, revalidate_connected=revalidate_connected,
        capture=captured.append, before_open=before_open, note_step=steps.append,
    )
    if direct:
        kwargs.update(reserved_payload_sha256=payload, native_send=True,
                      _attached_browser=attached, _fresh_tab=fresh_tabs.append)

    result = adapter.project_decision_ui(**kwargs)
    assert (other1.draft, other2.draft) == ("unrelated owner tab", "unrelated owner tab")

    if case in ("delayed-page", "other-tab-navigates-in-before-open", "other-tab-added-in-revalidate",
                "other-tab-closed-in-revalidate", "trailing-slash-and-lagging-cdp-url-pinned-stage"):
        assert result.code == "READY" and not result.staged
        assert len(reservations) == 1 and len(opens) == 1 and fresh.gotos == 1 and len(captured) == 1
        assert steps.index("T03_OPENING_RESERVED") < steps.index("T03_PRE_OPEN_GUARD_OK") < steps.index("T03_FRESH_TAB")
        assert trace[:5] == ["connected", "before_open", "full", "new_page", "full"]
        if case == "trailing-slash-and-lagging-cdp-url-pinned-stage":
            assert len(fresh_tabs) == 2 and fresh_tabs[1].page is fresh
            assert fresh_tabs[0] == doorbell._FreshProjectTab(fresh.context_id, fresh.target_id)
            # A persisted PRE_SEND document without live fresh-tab custody
            # must retain the historical strict DOM guard, even for native direct Project.
            old_url, old_cdp_url, old_pages = fresh.url, fresh.cdp_url, context.pages
            original_evaluate = fresh.evaluate
            historical_checks = []
            def historical_evaluate(script, args=None):
                if script == doorbell._CHECK:
                    historical_checks.append(args.get("directFreshSurface", False))
                    return "DRAFT_PRESENT" if not args.get("directFreshSurface") else "READY"
                return original_evaluate(script, args)
            fresh.url = selection.project_url
            fresh.cdp_url = selection.project_url
            context.pages = [fresh]
            fresh.evaluate = historical_evaluate
            historical_effects = []
            try:
                historical = adapter.project_decision_ui(
                    binding=binding, selection=selection, message=message,
                    revalidate=lambda: None, revalidate_connected=lambda: None,
                    before_stage=lambda: historical_effects.append("stage"),
                    before_send=lambda: historical_effects.append("send"),
                    document=captured[0].document, reserved_payload_sha256=payload,
                    native_send=True, _attached_browser=attached,
                )
                assert historical.code == "DRAFT_PRESENT" and not historical.staged
                assert historical_checks == [False] and historical_effects == []
            finally:
                fresh.url, fresh.cdp_url, context.pages = old_url, old_cdp_url, old_pages
                fresh.evaluate = original_evaluate

            stage_trace = []
            send_result = adapter.project_decision_ui(
                binding=binding, selection=selection, message=message,
                revalidate=lambda: stage_trace.append("full"),
                revalidate_connected=lambda: stage_trace.append("connected"),
                before_stage=lambda: stage_trace.append("before_stage"),
                before_send=lambda: stage_trace.append("before_send"),
                document=captured[0].document, reserved_payload_sha256=payload,
                native_send=True, _attached_browser=attached,
                _owned_click=(fresh_tabs[1], lambda _deadline: None),
            )
            assert send_result.code == doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED and send_result.staged
            assert stage_trace[0] == "connected" and "full" not in stage_trace[:stage_trace.index("before_stage")]
            assert stage_trace[stage_trace.index("before_stage") + 1] == "full"
            assert stage_trace[stage_trace.index("before_send") + 1] == "full"
    elif case == "context-changed-before-open":
        assert result.code == "EXACT_CHAT_CONTEXT_AMBIGUOUS" and not reservations and not opens
        assert not captured and not result.staged and fresh.gotos == 0
        assert "T03_OPENING_RESERVED" not in steps and "T03_FRESH_TAB" not in steps
    elif case == "context-changed-before-new-page":
        assert result.code == "TARGET_PAGE_CHANGED" and len(reservations) == 1 and not opens
        assert "T03_OPENING_RESERVED" in steps and "T03_PRE_OPEN_GUARD_OK" not in steps
    elif case == "revalidate-stopped-before-new-page":
        assert result.code == "SUPERVISOR_STOPPED" and len(reservations) == 1 and not opens
        assert "T03_OPENING_RESERVED" in steps and "T03_PRE_OPEN_GUARD_OK" not in steps
    elif case == "unproven-default":
        assert result.code == "EXACT_CHAT_CONTEXT_AMBIGUOUS" and not opens and not fresh_tabs
    elif case in {"missing-receipt", "ambiguous-receipt", "old-target"}:
        assert result.code == "EXACT_CHAT_CDP_TARGET_UNPROVEN" and not fresh_tabs
        assert opens == [fresh] and not fresh.gotos
    elif case == "mapping-timeout":
        assert result.code == "PROJECT_CDP_UNAVAILABLE" and not fresh.gotos
        assert fresh_tabs == [doorbell._FreshProjectTab(fresh.context_id, fresh.target_id)]
    elif case == "new-page-exception-no-retry":
        assert result.code == "PROJECT_CDP_UNAVAILABLE" and len(reservations) == 1 and len(opens) == 1
        assert "T03_PRE_OPEN_GUARD_OK" in steps and "T03_FRESH_TAB" not in steps and fresh.gotos == 0
    elif case in ("new-page-not-blank", "new-page-cdp-not-blank"):
        assert result.code == "TARGET_PAGE_CHANGED" and len(reservations) == 1 and len(opens) == 1 and fresh.gotos == 0
    elif case in ("post-nav-wrong-query", "post-nav-wrong-origin", "post-nav-wrong-project"):
        assert result.code == "PROJECT_SURFACE_UNVERIFIED" and len(captured) == 0 and fresh.gotos == 1
    elif case.startswith("new-target-"):
        assert result.code == {
            "new-target-draft": "DRAFT_PRESENT",
            "new-target-active-generation": "GENERATION_ACTIVE",
            "new-target-account-unproven": "ACCOUNT_UNPROVEN",
        }[case]
        assert result.staged is False and not captured and not fresh.staged and not fresh.clicked
        assert len(opens) == 1 and len(reservations) == 1
    elif case == "legacy-non-direct-still-rejects-tab-churn":
        assert result.code == "TARGET_PAGE_CHANGED" and len(reservations) == 1 and not opens


def test_direct_project_fresh_dom_semantics():
    """Execute production _GUARD scripts in Node.js for direct fresh surface rules and legacy isolation."""
    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    program = r"""
const check = eval(input.check), insert = eval(input.insert), ready = eval(input.ready);
const nativeButton = eval(input.nativeButton), nativeStatus = eval(input.nativeStatus);
const refs = eval(input.refs);

Object.assign(args, input.directProject);
args.project = true;
args.nativeProjectSend = true;
args.reservedNewChat = true;
args.directFreshSurface = true;
args.url = location.href = args.projectHome;
forbidSidebar = true;
forbidAccountLookup = true;
roles = [];
ids = [];
bubbles = [];

const outerForm = {tagName: 'FORM', parentElement: main, querySelectorAll: () => [], contains: () => false};
const innerForm = {
  tagName: 'FORM',
  parentElement: outerForm,
  querySelectorAll: selector => selector === args.send ? buttons : attachments,
  contains: el => mediaNodes.includes(el),
};
let mediaNodes = [];
let inMain = main;
let owningForm = innerForm;
editor.parentElement = innerForm;
editor.closest = selector => {
  if (selector === 'main') return inMain;
  if (selector === 'form') return owningForm;
  return null;
};
const unrelatedMain = node();
unrelatedMain.getAttribute = name => name === 'aria-busy' ? 'true' : null;

const assertEq = (actual, expected, label) => {
  if (actual !== expected) throw Error(label + ': expected ' + JSON.stringify(expected) + ', got ' + JSON.stringify(actual));
};

// DOMContentLoaded (interactive) + benign alert/progress/iframe + unrelated busy main + nested form + enabled Send alone.
document.readyState = 'interactive';
mains = [main, unrelatedMain];
surfaceNodes.set('main[aria-busy="true"]', [unrelatedMain]);
surfaceNodes.set('main [role="progressbar"]', [prompt]);
surfaceNodes.set('[role="alert"]', [prompt]);
surfaceNodes.set('iframe', [prompt]);
buttons = [button];
button.disabled = false;
assertEq(check(args), 'READY', 'interactive direct fresh surface with benign DOM noise and enabled Send');
assertEq(JSON.stringify(refs(args)), '[]', 'fresh refs with interactive direct surface');
// Canonical trailing slash is accepted with exact pinned document.
location.href = args.projectHome + '/';
assertEq(check(args), 'READY', 'canonical trailing slash direct project home');
assertEq(JSON.stringify(refs(args)), '[]', 'refs on canonical trailing slash');
// Empty composer cannot Send before exact payload is staged.
assertEq(ready(args), false, 'empty composer cannot report send-ready');
assertEq(nativeButton(args), null, 'empty composer yields no Send button');
assertEq(nativeStatus(args), 'DRAFT_PRESENT', 'empty composer fails exact payload check before Send');

// Staging exact payload succeeds on interactive surface with trailing slash and nested form.
editor.focus = () => { document.activeElement = editor; };
globalThis.window = {getSelection: () => ({removeAllRanges() {}, addRange() {}})};
document.createRange = () => ({selectNodeContents() {}, collapse() {}});
document.execCommand = (cmd, _ui, text) => {
  if (cmd !== 'insertText') return false;
  editor.textContent = editor.innerText = text;
  editor.childNodes = [{nodeType: 3, textContent: text}];
  return true;
};
assertEq(insert(args), true, 'direct fresh insert on interactive trailing-slash surface');
assertEq(ready(args), true, 'exact staged payload is send-ready');
assertEq(nativeButton(args), button, 'unique nearest-form Send button returned');
assertEq(nativeStatus(args), 'READY', 'native status ready for exact staged payload');
// A Send control in another form is not a valid substitute for the owning composer form.
buttons = [];
outerForm.querySelectorAll = selector => selector === args.send ? [button] : [];
assertEq(nativeStatus(args), 'SEND_BUTTON_ABSENT', 'outside-form Send cannot replace owning-form Send');
assertEq(nativeButton(args), null, 'outside-form Send is never selected');
buttons = [button];
outerForm.querySelectorAll = () => [];

// Mismatched staged payload remains blocked.
editor.textContent = editor.innerText = args.text + ' extra';
editor.childNodes = [{nodeType: 3, textContent: editor.textContent}];
assertEq(ready(args), false, 'mismatched payload rejected');
assertEq(nativeStatus(args), 'DRAFT_PRESENT', 'mismatched payload status');
editor.textContent = editor.innerText = '';
editor.childNodes = [];

// Loading state before DOMContentLoaded remains blocked.
document.readyState = 'loading';
assertEq(check(args), 'SURFACE_UNPROVEN', 'loading state blocked');
document.readyState = 'interactive';

// True blocking modals remain blocked.
for (const modal of ['dialog[open]', '[role="dialog"]', '[role="alertdialog"]', '[aria-modal="true"]']) {
  surfaceNodes.set(modal, [prompt]);
  assertEq(check(args), 'SURFACE_UNPROVEN', 'true modal blocked: ' + modal);
  surfaceNodes.delete(modal);
}

// Obscuring overlay hitting composer or Send remains blocked.
covered = editor;
assertEq(check(args), 'SURFACE_UNPROVEN', 'covered composer blocked');
covered = null;
editor.textContent = editor.innerText = args.text;
editor.childNodes = [{nodeType: 3, textContent: args.text}];
covered = button;
assertEq(nativeStatus(args), 'SEND_BUTTON_UNPROVEN', 'covered Send button blocked');
covered = null;
editor.textContent = editor.innerText = '';
editor.childNodes = [];

// Auth/workspace/verification surfaces remain blocked.
for (const [label, setup, teardown] of [
  ['login', () => { login = [prompt]; }, () => { login = []; }],
  ['workspace', () => { workspace = [prompt]; }, () => { workspace = []; }],
  ['password', () => surfaceNodes.set('input[type="password"]', [prompt]), () => surfaceNodes.delete('input[type="password"]')],
  ['otp', () => surfaceNodes.set('input[autocomplete="one-time-code"]', [prompt]), () => surfaceNodes.delete('input[autocomplete="one-time-code"]')],
  ['auth-form', () => surfaceNodes.set('form[action^="/auth/"]', [prompt]), () => surfaceNodes.delete('form[action^="/auth/"]')],
]) {
  setup();
  assertEq(check(args), 'PROJECT_AUTH_SURFACE', 'auth blocked: ' + label);
  teardown();
}

// Composer outside visible main or inside busy own main remains blocked.
inMain = null;
editor.parentElement = {tagName: 'FORM', querySelectorAll: () => [], contains: () => false};
assertEq(check(args), 'SURFACE_UNPROVEN', 'composer outside main blocked');
inMain = main;
editor.parentElement = innerForm;
surfaceNodes.set('main[aria-busy="true"]', [main, unrelatedMain]);
assertEq(check(args), 'SURFACE_UNPROVEN', 'composer own main busy blocked');
surfaceNodes.set('main[aria-busy="true"]', [unrelatedMain]);

// Composer without owning form remains blocked; global Send button outside owning form never selected.
owningForm = null;
editor.parentElement = {tagName: 'DIV', parentElement: main};
assertEq(check(args), 'SURFACE_UNPROVEN', 'composer without owning form blocked');
owningForm = innerForm;
editor.parentElement = innerForm;

// Wrong account when configured remains blocked.
forbidAccountLookup = false;
args.account_id = 'expected-owner';
accounts = [node('', {'data-account-id': 'other-owner'})];
assertEq(check(args), 'ACCOUNT_UNPROVEN', 'wrong configured account blocked');
delete args.account_id;
accounts = [];
forbidAccountLookup = true;

// Actual draft, file attachment, form media, active generation, ambiguous composer/Send, existing turns remain blocked.
editor.textContent = editor.innerText = 'human draft';
assertEq(check(args), 'DRAFT_PRESENT', 'actual text draft blocked');
editor.textContent = editor.innerText = '';
attachments = [{files: ['secret.pdf']}];
assertEq(check(args), 'DRAFT_PRESENT', 'file attachment blocked');
attachments = [];
const media = node();
mediaNodes = [media];
surfaceNodes.set('form img', [media]);
assertEq(check(args), 'DRAFT_PRESENT', 'form media blocked');
surfaceNodes.delete('form img');
mediaNodes = [];
busy = [prompt];
assertEq(check(args), 'GENERATION_ACTIVE', 'active generation blocked');
busy = [];
composers = [editor, node()];
assertEq(check(args), 'SURFACE_UNPROVEN', 'ambiguous composers blocked');
composers = [editor];
buttons = [button, node()];
assertEq(check(args), 'SURFACE_UNPROVEN', 'ambiguous send buttons in capture blocked');
editor.textContent = editor.innerText = args.text;
editor.childNodes = [{nodeType: 3, textContent: args.text}];
assertEq(nativeStatus(args), 'SEND_BUTTON_AMBIGUOUS', 'ambiguous send buttons in stage blocked');
buttons = [button];
ids = [old];
assertEq(refs(args), false, 'existing turn id blocks refs');
assertEq(nativeStatus(args), 'SURFACE_UNPROVEN', 'existing turn blocks send');
ids = [];
editor.textContent = editor.innerText = '';
editor.childNodes = [];

// Wrong origin, project, query, fragment, alias, double slash, chat route, and document drift all reject.
for (const badUrl of [
  args.projectHome + '//',
  args.projectHome + '?x=1',
  args.projectHome + '#section',
  args.projectHome.replace('/project', '-ai-commerce/project'),
  args.projectHome.replace('g-p-6ae033d2225881919f3ef290406403b1', 'g-p-other'),
  args.projectHome.replace('https://chatgpt.com', 'http://chatgpt.com'),
  args.projectHome.replace('https://chatgpt.com', 'https://chatgpt.com.evil'),
  args.projectHome.replace('/project', '/c/ba7f841f-a0b9-4acc-b168-0602e2404e21'),
]) {
  location.href = badUrl;
  assertEq(check(args), 'TARGET_PAGE_CHANGED', 'bad route rejected: ' + badUrl);
}
location.href = args.projectHome;
performance.timeOrigin++;
assertEq(check(args), 'TARGET_PAGE_CHANGED', 'document clock drift rejected');
performance.timeOrigin--;

// Legacy path without directFreshSurface retains all strict legacy gates unchanged.
delete args.directFreshSurface;
assertEq(check(args), 'SURFACE_UNPROVEN', 'legacy path rejects interactive/multi-main/noise');
document.readyState = 'complete';
mains = [main];
surfaceNodes.clear();
assertEq(check(args), 'SURFACE_UNPROVEN', 'legacy path rejects nested ancestor forms');
innerForm.parentElement = main;
assertEq(check(args), 'DRAFT_PRESENT', 'legacy path still treats enabled Send with empty composer as draft');
button.disabled = true;
location.href = args.projectHome + '/';
assertEq(check(args), 'TARGET_PAGE_CHANGED', 'legacy path still rejects trailing slash');
"""
    _run_doorbell_dom(program, **{
        "check": doorbell._CHECK,
        "insert": doorbell._INSERT,
        "ready": doorbell._READY,
        "nativeButton": doorbell._PROJECT_NATIVE_BUTTON,
        "nativeStatus": doorbell._PROJECT_NATIVE_READY_STATUS,
        "refs": doorbell._PRE_STAGE_REFS,
        "directProject": selection.page_witness(),
        "args": {**doorbell._ARGS, "url": selection.project_url, "documentClock": 100,
                 "text": "[AI COMMERCE PROJECT DECISION WAKE]\nDirect DOM fixture"},
    })


@pytest.mark.parametrize(("case", "expected_code"), [
    ("generic-nav-exception", "PROJECT_CDP_UNAVAILABLE"),
    ("non-transient-pw-error", "PROJECT_CDP_UNAVAILABLE"),
    ("disconnected-nav-timeout", "PROJECT_CDP_UNAVAILABLE"),
    ("nav-timeout-auth-redirect", "PROJECT_SURFACE_UNVERIFIED"),
    ("nav-timeout-foreign-redirect", "PROJECT_SURFACE_UNVERIFIED"),
    ("nav-timeout-non-pristine-blank", "PROJECT_SURFACE_UNVERIFIED"),
    ("nav-timeout-target-lost", "TARGET_PAGE_CHANGED"),
    ("nav-timeout-target-id-drift", "TARGET_PAGE_CHANGED"),
    ("nav-timeout-context-changed", "TARGET_PAGE_CHANGED"),
    ("nav-timeout-cdp-url-mismatch", "TARGET_PAGE_CHANGED"),
    ("nav-timeout-authority-lost", "CHROME_OBSERVATION_CHANGED"),
    ("nav-timeout-auth-surface", "PROJECT_AUTH_SURFACE"),
    ("nav-timeout-draft-present", "DRAFT_PRESENT"),
    ("nav-timeout-generation-active", "GENERATION_ACTIVE"),
    ("readiness-generic-surface-unproven", "PROJECT_SURFACE_UNVERIFIED"),
    ("readiness-hidden-draft-or-attachment", "DRAFT_PRESENT"),
    ("readiness-auth-surface", "PROJECT_AUTH_SURFACE"),
    ("readiness-generation-active", "GENERATION_ACTIVE"),
    ("readiness-no-draft-proof-exception", "PROJECT_CDP_UNAVAILABLE"),
    ("readiness-no-draft-proof-invalid-return", "PROJECT_SURFACE_UNVERIFIED"),
    ("readiness-authority-lost-before-reload", "SUPERVISOR_STOPPED"),
    ("readiness-clock-drift-before-reload", "TARGET_PAGE_CHANGED"),
    ("readiness-target-drift-before-reload", "TARGET_PAGE_CHANGED"),
])
def test_project_fresh_capture_recovery_fail_closed_never_reloads(monkeypatch, case, expected_code):
    FakePlaywrightError, FakePlaywrightTimeoutError = _install_fake_playwright(monkeypatch)
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    binding = ResolvedBinding(BIND.route_id, BIND.generation, selection.project_url, BIND.cdp_endpoint)
    message = "[AI COMMERCE PROJECT DECISION WAKE]\nFail-closed fixture"
    payload = hashlib.sha256(message.encode("ascii")).hexdigest()
    old1 = _untouched_project_tab(selection.project_url)
    old2 = _untouched_project_tab(selection.project_url)
    elapsed_ms = 0

    def sleep(seconds):
        nonlocal elapsed_ms
        elapsed_ms += round(seconds * 1000)

    monkeypatch.setattr(doorbell, "time", SimpleNamespace(monotonic=lambda: elapsed_ms / 1000, sleep=sleep))

    connected = True
    goto_failed = False
    probe_called = False
    cdp_url_override = None
    captured, opens, reservations = [], [], []

    class FreshPage:
        url = "about:blank"
        clock = 1000
        target_id = "a" * 32
        context_id = "b" * 32
        gotos = 0
        reloads = 0

        def goto(self, url, *, wait_until, timeout):
            nonlocal connected, goto_failed, cdp_url_override
            self.gotos += 1
            if self.gotos > 1:
                raise AssertionError("forbidden retry goto on fail-closed case")
            if case == "generic-nav-exception":
                raise RuntimeError("arbitrary failure")
            if case == "non-transient-pw-error":
                raise FakePlaywrightError("Page.goto: net::ERR_CERT_AUTHORITY_INVALID")
            if case == "disconnected-nav-timeout":
                connected = False
                raise FakePlaywrightTimeoutError("Page.goto: Timeout 60000ms exceeded")
            if case == "nav-timeout-auth-redirect":
                self.url = "https://chatgpt.com/auth/login"
                raise FakePlaywrightTimeoutError("Page.goto: Timeout 60000ms exceeded")
            if case == "nav-timeout-foreign-redirect":
                self.url = "https://chatgpt.com/g/g-p-other/project"
                raise FakePlaywrightTimeoutError("Page.goto: Timeout 60000ms exceeded")
            if case == "nav-timeout-non-pristine-blank":
                raise FakePlaywrightTimeoutError("Page.goto: Timeout 60000ms exceeded")
            if case == "nav-timeout-target-lost":
                self.url = url
                context.pages.remove(self)
                raise FakePlaywrightTimeoutError("Page.goto: Timeout 60000ms exceeded")
            if case == "nav-timeout-target-id-drift":
                self.url = url
                self.target_id = "c" * 32
                raise FakePlaywrightTimeoutError("Page.goto: Timeout 60000ms exceeded")
            if case == "nav-timeout-context-changed":
                self.url = url
                attached.contexts.append(SimpleNamespace(pages=[]))
                raise FakePlaywrightTimeoutError("Page.goto: Timeout 60000ms exceeded")
            if case == "nav-timeout-cdp-url-mismatch":
                self.url = url
                cdp_url_override = "https://chatgpt.com/auth/login"
                raise FakePlaywrightTimeoutError("Page.goto: Timeout 60000ms exceeded")
            if case in ("nav-timeout-authority-lost", "nav-timeout-auth-surface",
                        "nav-timeout-draft-present", "nav-timeout-generation-active"):
                self.url = url
                goto_failed = True
                raise FakePlaywrightTimeoutError("Page.goto: Timeout 60000ms exceeded")
            self.url = url

        def reload(self, *, wait_until, timeout):
            self.reloads += 1
            raise AssertionError("reload forbidden for fail-closed case: " + case)

        def evaluate(self, script, args=None):
            nonlocal probe_called
            if script == doorbell._DOCUMENT_CLOCK:
                return self.clock
            if script == doorbell._CHECK:
                if case == "nav-timeout-auth-surface":
                    return "PROJECT_AUTH_SURFACE"
                if case == "nav-timeout-draft-present":
                    return "DRAFT_PRESENT"
                if case == "nav-timeout-generation-active":
                    return "GENERATION_ACTIVE"
                return "SURFACE_UNPROVEN"
            if script == doorbell._PROJECT_RECOVERY_PROBE:
                probe_called = True
                if case == "nav-timeout-non-pristine-blank":
                    assert args["recoveryMode"] == "blank"
                    return "UNRECOVERABLE"
                if case == "readiness-generic-surface-unproven":
                    return "UNRECOVERABLE"
                if case == "readiness-hidden-draft-or-attachment":
                    return "DRAFT_PRESENT"
                if case == "readiness-auth-surface":
                    return "PROJECT_AUTH_SURFACE"
                if case == "readiness-generation-active":
                    return "GENERATION_ACTIVE"
                if case == "readiness-no-draft-proof-exception":
                    raise RuntimeError("eval failed")
                if case == "readiness-no-draft-proof-invalid-return":
                    return {"ok": True}
                if case == "readiness-clock-drift-before-reload":
                    self.clock = 1500
                    return "RECOVERABLE_LOADING"
                if case == "readiness-target-drift-before-reload":
                    self.target_id = "c" * 32
                    return "RECOVERABLE_LOADING"
                if case == "readiness-authority-lost-before-reload":
                    return "RECOVERABLE_LOADING"
            raise AssertionError("unexpected script in fail-closed test")

    fresh = FreshPage()

    def new_page():
        opens.append(fresh)
        context.pages.append(fresh)
        return fresh

    def session(candidate):
        assert candidate is fresh
        info = {"type": "page", "targetId": candidate.target_id, "browserContextId": candidate.context_id,
                "url": cdp_url_override if cdp_url_override is not None else candidate.url}
        return SimpleNamespace(send=lambda method: {"targetInfo": info}, detach=lambda: None)

    context = SimpleNamespace(pages=[old1, old2], new_page=new_page, new_cdp_session=session)
    attached = SimpleNamespace(contexts=[context], is_connected=lambda: connected)

    @contextmanager
    def browser(endpoint):
        assert endpoint == BIND.cdp_endpoint
        yield attached

    def revalidate():
        if case == "nav-timeout-authority-lost" and goto_failed:
            raise ValueError("CHROME_OBSERVATION_CHANGED")
        if case == "readiness-authority-lost-before-reload" and probe_called:
            raise ValueError("SUPERVISOR_STOPPED")

    adapter = LocalChromeDoorbellAdapter(allow_submit=True, inventory=SimpleNamespace(_browser=browser))
    result = adapter.project_decision_ui(
        binding=binding, selection=selection, message=message, revalidate=revalidate,
        capture=captured.append, before_open=lambda: reservations.append("opening"),
        reserved_payload_sha256=payload, native_send=True,
    )
    assert result.code == expected_code and result.staged is False
    assert (len(reservations), len(opens), fresh.gotos, fresh.reloads, len(captured)) == (1, 1, 1, 0, 0)
    assert (old1.draft, old2.draft) == ("historical tab", "historical tab")


@pytest.mark.parametrize(("branch", "expected_code"), [
    ("pinned-document-capture", "PROJECT_SURFACE_UNVERIFIED"),
    ("existing-project-tab-replay-capture", "PROJECT_SURFACE_UNVERIFIED"),
    ("staged-resume-draft-capture", "PROJECT_SURFACE_UNVERIFIED"),
    ("non-direct-project-fresh-capture", "PROJECT_CDP_UNAVAILABLE"),
    ("send-branch", "PROJECT_SURFACE_UNVERIFIED"),
    ("observe-readback-branch", "PROJECT_USER_TURN_UNVERIFIED"),
])
def test_project_non_fresh_or_non_capture_branches_never_recover(monkeypatch, branch, expected_code):
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    direct = branch != "non-direct-project-fresh-capture"
    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID if direct else "g-p-fixture")
    binding = ResolvedBinding(BIND.route_id, BIND.generation, selection.project_url, BIND.cdp_endpoint)
    message = "[AI COMMERCE PROJECT DECISION WAKE]\nOut-of-scope branch fixture"
    payload = hashlib.sha256(message.encode("ascii")).hexdigest() if direct else None
    chat_url = URL.replace("/c/", f"/g/{selection.project_id}/c/")
    events, captured = [], []

    class Page:
        url = "about:blank" if branch == "non-direct-project-fresh-capture" else (
            chat_url if branch == "observe-readback-branch" else selection.project_url)
        clock = 1000
        target_id = "a" * 32
        context_id = "b" * 32
        gotos = 0
        reloads = 0
        probes = 0

        def goto(self, url, *, wait_until, timeout):
            self.gotos += 1
            raise TimeoutError("non-direct load timeout must not recover")

        def reload(self, *, wait_until, timeout):
            self.reloads += 1
            raise AssertionError("reload forbidden outside fresh direct-project capture")

        def evaluate(self, script, args=None):
            if script == doorbell._DOCUMENT_CLOCK:
                return self.clock
            if script == doorbell._PROJECT_RECOVERY_PROBE:
                self.probes += 1
                raise AssertionError("recovery probe forbidden outside fresh direct-project capture")
            if script == doorbell._CHECK:
                return "SURFACE_UNPROVEN"
            if script == doorbell._EXISTING_USER_TURN:
                return False
            raise AssertionError("unexpected script in out-of-scope branch")

    page = Page()

    def new_page():
        context.pages.append(page)
        return page

    def session(candidate):
        info = {"type": "page", "targetId": candidate.target_id, "browserContextId": candidate.context_id,
                "url": candidate.url}
        return SimpleNamespace(send=lambda method: {"targetInfo": info}, detach=lambda: None)

    context = SimpleNamespace(
        pages=[] if branch == "non-direct-project-fresh-capture" else [page],
        new_page=new_page, new_cdp_session=session,
    )

    @contextmanager
    def browser(endpoint):
        assert endpoint == BIND.cdp_endpoint
        yield SimpleNamespace(contexts=[context], is_connected=lambda: True)

    adapter = LocalChromeDoorbellAdapter(allow_submit=True, inventory=SimpleNamespace(_browser=browser))
    pinned_doc = adapter._surface_commitment(context, page, page.clock)
    kwargs = dict(binding=binding, selection=selection, message=message, revalidate=lambda: None)
    if payload is not None:
        kwargs["reserved_payload_sha256"] = payload
    if branch == "pinned-document-capture":
        kwargs.update(capture=captured.append, document=pinned_doc)
    elif branch == "existing-project-tab-replay-capture":
        kwargs.update(capture=captured.append)
    elif branch == "staged-resume-draft-capture":
        kwargs.update(capture=captured.append, document=pinned_doc, resume_draft=True)
    elif branch == "non-direct-project-fresh-capture":
        kwargs.update(capture=captured.append, before_open=lambda: events.append("open"))
    elif branch == "send-branch":
        kwargs.update(before_stage=lambda: events.append("stage"), before_send=lambda: events.append("send"),
                      document=pinned_doc, native_send=True)
    elif branch == "observe-readback-branch":
        kwargs.update(observe=True, document=pinned_doc)

    result = adapter.project_decision_ui(**kwargs)
    assert result.code == expected_code and result.staged is False
    assert page.reloads == 0 and page.probes == 0 and captured == []
    if branch == "non-direct-project-fresh-capture":
        assert page.gotos == 1 and events == ["open"]
    else:
        assert page.gotos == 0 and events == []


def test_project_recovery_probe_real_dom_semantics():
    """Execute the actual production _PROJECT_RECOVERY_PROBE JS in Node.js."""
    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    program = r"""
const probe = eval(input.probe);
Object.assign(args, input.directProject);
args.project = true;
args.url = location.href = args.projectHome;
args.recoveryMode = 'project';
globalThis.history = {length: 1};
globalThis.window = {opener: null};
document.head = {childNodes: []};
document.body = {childNodes: [], textContent: ''};
ids = [];
roles = [];
bubbles = [];
forbidSidebar = true;
forbidAccountLookup = true;

const expect = (expected, label) => {
  const actual = probe(args);
  if (actual !== expected) throw Error(label + ': expected ' + expected + ', got ' + actual);
};

// Document not complete -> recoverable when clean.
document.readyState = 'loading';
expect('RECOVERABLE_LOADING', 'loading document');
document.readyState = 'interactive';
expect('RECOVERABLE_LOADING', 'interactive document');

// Complete document without loading evidence -> UNRECOVERABLE (generic SURFACE_UNPROVEN).
document.readyState = 'complete';
composers = [];
expect('UNRECOVERABLE', 'complete without composer or loading indicator');
composers = [editor];
expect('UNRECOVERABLE', 'complete with ready composer');

// Obstructed composer without loading evidence -> UNRECOVERABLE.
covered = editor;
expect('UNRECOVERABLE', 'merely obstructed composer');
covered = null;

// Explicit loading progress with no composer ready -> RECOVERABLE_LOADING.
surfaceNodes.set('main [role="progressbar"]', [node()]);
expect('UNRECOVERABLE', 'progressbar while composer is ready');
composers = [];
expect('RECOVERABLE_LOADING', 'progressbar with no composer');
surfaceNodes.delete('main [role="progressbar"]');

composers = [editor];
surfaceNodes.set('main[aria-busy="true"]', [main]);
editor.closest = sel => sel.includes('[aria-busy="true"]') ? main : null;
expect('RECOVERABLE_LOADING', 'main aria-busy with composer inside busy main');
editor.closest = () => null;
surfaceNodes.delete('main[aria-busy="true"]');

mains = [];
composers = [];
surfaceNodes.set('[role="progressbar"]', [node()]);
expect('RECOVERABLE_LOADING', 'top-level progressbar before main mounts');
surfaceNodes.delete('[role="progressbar"]');
mains = [main];
composers = [editor];

// All safety blockers must prevent reload even while document.readyState === 'loading'.
document.readyState = 'loading';

// Hidden nonempty editable composer, generic contenteditable, and textarea drafts.
editor.hidden = true;
editor.textContent = 'hidden draft';
expect('DRAFT_PRESENT', 'hidden nonempty composer');
editor.textContent = '';
editor.hidden = false;

const hiddenEditable = node('secret');
hiddenEditable.hidden = true;
surfaceNodes.set('[contenteditable="true"]', [hiddenEditable]);
expect('DRAFT_PRESENT', 'hidden nonempty contenteditable');
surfaceNodes.delete('[contenteditable="true"]');

const hiddenTextarea = node();
hiddenTextarea.hidden = true;
hiddenTextarea.value = 'typed in fallback textarea';
surfaceNodes.set('textarea', [hiddenTextarea]);
expect('DRAFT_PRESENT', 'hidden nonempty textarea');
surfaceNodes.delete('textarea');

// File and form media attachments, plus enabled Send button.
attachments = [{files: ['a.png']}];
expect('DRAFT_PRESENT', 'form file attachment');
attachments = [];
surfaceNodes.set('input[type="file"]', [{files: ['b.png']}]);
expect('DRAFT_PRESENT', 'standalone file attachment');
surfaceNodes.delete('input[type="file"]');
surfaceNodes.set('form img', [node()]);
expect('DRAFT_PRESENT', 'form media attachment');
surfaceNodes.delete('form img');
buttons = [button];
button.disabled = false;
expect('DRAFT_PRESENT', 'enabled send button');
button.disabled = true;
buttons = [];

// Existing turns, competing bubbles, generation, auth/verification, modals, ambiguity, oversized DOM.
ids = [old];
expect('UNRECOVERABLE', 'existing turn id');
ids = [];
roles = [fresh];
expect('UNRECOVERABLE', 'existing user turn');
roles = [];
bubbles = [node('bubble')];
expect('UNRECOVERABLE', 'existing user bubble');
bubbles = [];
surfaceNodes.set('[data-message-author-role]', [node('assistant')]);
expect('UNRECOVERABLE', 'unmounted turn role');
surfaceNodes.delete('[data-message-author-role]');

const hiddenStop = node();
hiddenStop.hidden = true;
busy = [hiddenStop];
expect('GENERATION_ACTIVE', 'hidden generation stop button');
busy = [];

login = [prompt];
expect('PROJECT_AUTH_SURFACE', 'login surface');
login = [];
workspace = [prompt];
expect('PROJECT_AUTH_SURFACE', 'workspace surface');
workspace = [];
surfaceNodes.set('input[type="password"]', [prompt]);
expect('PROJECT_AUTH_SURFACE', 'verification password input');
surfaceNodes.delete('input[type="password"]');

surfaceNodes.set('dialog[open]', [prompt]);
expect('UNRECOVERABLE', 'open dialog modal');
surfaceNodes.delete('dialog[open]');
surfaceNodes.set('iframe', [prompt]);
expect('UNRECOVERABLE', 'opaque iframe');
surfaceNodes.delete('iframe');

composers = [editor, node()];
expect('UNRECOVERABLE', 'ambiguous composers');
composers = [editor];
mains = [main, node()];
expect('UNRECOVERABLE', 'ambiguous mains');
mains = [main];

totalNodes = Array(20001);
expect('UNRECOVERABLE', 'oversized DOM');
totalNodes = [];

location.href = args.url + '?drift=1';
expect('TARGET_PAGE_CHANGED', 'route drift');
location.href = args.url;
performance.timeOrigin++;
expect('TARGET_PAGE_CHANGED', 'document clock drift');
performance.timeOrigin--;

// Pristine about:blank mode checks.
args.recoveryMode = 'blank';
args.url = location.href = 'about:blank';
document.readyState = 'complete';
expect('RECOVERABLE_BLANK', 'pristine about:blank');
history.length = 2;
expect('UNRECOVERABLE', 'blank with history');
history.length = 1;
window.opener = {};
expect('UNRECOVERABLE', 'blank with opener');
window.opener = null;
document.body.childNodes = [node()];
expect('UNRECOVERABLE', 'blank with body nodes');
document.body.childNodes = [];
document.body.textContent = 'nonempty';
expect('UNRECOVERABLE', 'blank with body text');
document.body.textContent = '';
document.head.childNodes = [node()];
expect('UNRECOVERABLE', 'blank with head nodes');
document.head.childNodes = [];
document.readyState = 'loading';
expect('UNRECOVERABLE', 'incomplete blank');
document.readyState = 'complete';
location.href = args.projectHome;
expect('TARGET_PAGE_CHANGED', 'blank route drift');
"""
    _run_doorbell_dom(program, **{
        "probe": doorbell._PROJECT_RECOVERY_PROBE,
        "directProject": selection.page_witness(),
        "args": {**doorbell._ARGS, "url": URL, "documentClock": 100,
                 "text": "[AI COMMERCE PROJECT DECISION WAKE]\nDOM recovery fixture"},
    })


@pytest.mark.parametrize("fault, code, effects", [
    ("human-draft", "DRAFT_PRESENT", []),
    ("missing-staged-draft", "PROJECT_DRAFT_RECONCILE_REQUIRED", []),
    ("moved-target", "PROJECT_SURFACE_UNVERIFIED", []),
    ("foreign-project-before-send", "PROJECT_SURFACE_UNVERIFIED", []),
    ("no-validated-button", "SEND_BLOCKED", ["stage", "insert"]),
    ("changed-element", "SEND_BLOCKED", ["stage", "insert", "reserve"]),
    ("wait-draft", "DRAFT_PRESENT", ["stage", "insert"]),
    ("wait-ready", "PROJECT_SEND_READY_TIMEOUT", ["stage", "insert"]),
    ("wait-unavailable", "PROJECT_CDP_UNAVAILABLE", ["stage", "insert"]),
    ("wait-page-changed", "TARGET_PAGE_CHANGED", ["stage", "insert"]),
    ("wait-error", "PROJECT_CDP_UNAVAILABLE", ["stage", "insert"]),
    ("resume", "PROJECT_USER_TURN_UNVERIFIED", ["reserve", "click"]),
    *[(fault, doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED, ["stage", "insert", "reserve", "click"])
      for fault in ("stable-turn", "encoded-route", "unknown-project-slug", "generic-chat", "neutral-route",
                    "different-project", "different-conversation", "route-flip", "invalid-cdp-url",
                    "post-send-busy", "post-send-progressbar", "delayed-bubble", "no-ref-bubble")],
    *[(fault, code, ["stage", "insert", "reserve", "click"]) for fault, code in (
        ("lost-page", "PROJECT_POST_SEND_PAGE_MISSING"),
        ("replaced-page", "PROJECT_POST_SEND_PAGE_MISSING"),
        ("context-list-changed", "PROJECT_POST_SEND_CONTEXT_CHANGED"),
        ("invalid-clock", "PROJECT_POST_SEND_CLOCK_UNPROVEN"),
        ("new-document", "PROJECT_POST_SEND_DOCUMENT_CHANGED"),
        ("document-changes-during-sample", "PROJECT_POST_SEND_DOCUMENT_CHANGED"),
        ("transient-page-loss", "PROJECT_POST_SEND_PAGE_MISSING"),
        ("transient-context-loss", "PROJECT_POST_SEND_CONTEXT_CHANGED"),
        ("new-context", "PROJECT_POST_SEND_DOCUMENT_CHANGED"),
        ("new-target", "PROJECT_POST_SEND_DOCUMENT_CHANGED"),
        ("invalid-target-id", "EXACT_CHAT_CDP_TARGET_UNPROVEN"),
        ("invalid-target-type", "EXACT_CHAT_CDP_TARGET_UNPROVEN"),
        ("duplicate-user", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS"),
        ("duplicate-ref", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS"),
        ("changed-ref", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS"),
        ("changed-ref-after-gap", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS"),
        ("changed-ref-to-no-ref", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS"),
        ("guard-lost", "PROJECT_OWNER_UNPROVEN"),
        ("read-failure", "PROJECT_CDP_UNAVAILABLE"),
        *((fault, "PROJECT_USER_TURN_UNVERIFIED") for fault in (
            "wrong-payload", "assistant-echo", "hidden-user", "composer-draft", "auth-surface",
            "foreign-origin", "invalid-ref", "no-user", "unstable-sample", "other-tab-only")),
    )],
])
def test_project_native_click_stays_with_the_pinned_draft_and_button(monkeypatch, fault, code, effects):
    import json

    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    message = "[AI COMMERCE PROJECT DECISION WAKE]\nExact manifest"
    payload = hashlib.sha256(message.encode("ascii")).hexdigest()
    chat_url = URL.replace("/c/", f"/g/{selection.project_id}/c/")
    slugged_chat = chat_url.replace(f"/{selection.project_id}/", f"/{selection.project_id}-ai-commerce/")
    foreign_project = selection.project_url.replace(selection.project_id, "g-p-foreign")
    post_send_paths = {
        "encoded-route": "https://chatgpt.com/loading%41fixture?private=query",
        "unknown-project-slug": slugged_chat.replace("-ai-commerce/", "-other/"),
        "generic-chat": URL,
        "neutral-route": "https://chatgpt.com/",
        "different-project": foreign_project,
        "different-conversation": slugged_chat[:-1] + "2",
        "auth-surface": "https://chatgpt.com/auth/login",
        "foreign-origin": "https://chatgpt.example/",
    }
    calls, steps, connections, reads, post_send_urls, targets, historical_reads = [], [], [], [], [], [], []
    elapsed_ms = 0
    explicit_observe = False

    def sleep(seconds):
        nonlocal elapsed_ms
        elapsed_ms += round(seconds * 1000)
        if fault == "route-flip" and "click" in calls:
            page.route = post_send_paths["encoded-route"]

    monkeypatch.setattr(doorbell, "time", SimpleNamespace(monotonic=lambda: elapsed_ms / 1000, sleep=sleep))

    def read_dom(args, route, variant, *, clock=100):
        return json.loads(_run_doorbell_dom(r"""
const href = input.route;
performance.timeOrigin = input.clock;
globalThis.location = {
  origin: new URL(href).origin,
  get href() {
    if (args.pinnedNativeReadback) throw Error('pinned readback inspected location.href');
    return href;
  },
};
forbidSidebar = true;
const variant = input.variant;
const turn = candidate(variant === 'invalid-ref' ? 'not a ref' :
                       variant === 'changed-ref' ? 'another-turn' : 'fixture-turn');
if (variant === 'wrong-payload') turn.textContent = turn.innerText = args.text + ' extra';
if (variant === 'assistant-echo') turn.role = 'assistant';
if (variant === 'hidden-user') turn.hidden = true;
if (variant === 'composer-draft') turn.draft = true;
if (variant === 'auth-surface') login = [node()];
if (variant === 'post-send-busy') surfaceNodes.set('main[aria-busy="true"]', [main]);
if (variant === 'post-send-progressbar') surfaceNodes.set('main [role="progressbar"]', [node()]);
if (variant === 'no-ref-bubble') {
  turn.matches = selector => selector === '[data-user-message-bubble]';
  turn.closest = () => null;
  bubbles = [turn];
} else if (variant !== 'no-user') {
  roles = ids = [turn];
  if (variant === 'duplicate-user') roles = [...roles, candidate('duplicate')];
  if (variant === 'duplicate-ref') ids = [...ids, candidate('fixture-turn')];
}
console.log(JSON.stringify(eval(input.script)(args)));
""", args=args, route=route, variant=variant, clock=clock, script=doorbell._EXISTING_USER_TURN))

    cached_negatives = set()

    class Page:
        route = selection.project_url
        clock = 100
        target = "a" * 32
        context_id = "b" * 32
        post_send_clocks = 0

        @property
        def url(self):
            if "click" in calls and not explicit_observe:
                post_send_urls.append(self)
            return self.route

        def evaluate(self, script, args=None):
            if script == doorbell._DOCUMENT_CLOCK:
                if "click" in calls and not explicit_observe:
                    self.post_send_clocks += 1
                    if self.post_send_clocks == 2 and fault == "transient-page-loss":
                        context.pages.clear()
                    if self.post_send_clocks == 2 and fault == "transient-context-loss":
                        attached.contexts.append(SimpleNamespace())
                return self.clock
            assert args["text"] == message
            if script == doorbell._EXISTING_USER_TURN:
                if explicit_observe:
                    assert "pinnedNativeReadback" not in args and args["canonicalChatUrl"] == chat_url
                    historical_reads.append(self.route)
                    return read_dom(args, self.route, "stable-turn")
                assert self is page and calls[-1] == "click"
                assert args["pinnedNativeReadback"] is True and args["documentClock"] == 100
                assert args["url"] == selection.project_url and "canonicalChatUrl" not in args
                reads.append(elapsed_ms)
                sample = len(reads)
                variant = fault
                if fault in ("resume", "other-tab-only") or (fault == "delayed-bubble" and sample <= 2):
                    variant = "no-user"
                elif fault == "unstable-sample" and sample > 1:
                    variant = "no-user"
                elif fault == "changed-ref-after-gap":
                    variant = {1: "stable-turn", 2: "no-user"}.get(sample, "changed-ref")
                elif fault == "changed-ref":
                    variant = "stable-turn" if sample == 1 else "changed-ref"
                elif fault == "changed-ref-to-no-ref" and sample > 1:
                    variant = "no-ref-bubble"
                key = (self.route, self.clock, variant)
                if key in cached_negatives:
                    return False
                result = read_dom(args, self.route, variant, clock=self.clock)
                if result is False:
                    cached_negatives.add(key)
                return result
            assert "pinnedNativeReadback" not in args
            if script == doorbell._CHECK:
                return "DRAFT_PRESENT" if fault in ("human-draft", "resume") else "READY"
            if script == doorbell._PRE_STAGE_REFS:
                return []
            if script == doorbell._PROJECT_NATIVE_READY_STATUS:
                if fault == "wait-unavailable":
                    raise RuntimeError("private DOM unavailable")
                return "DRAFT_PRESENT" if fault == "wait-draft" else "READY"
            if script == doorbell._INSERT:
                calls.append("insert")
            else:
                assert script == doorbell._READY
            return True

        def wait_for_function(self, script, *, arg, timeout, polling):
            assert timeout == 21_500 and polling == 100
            assert script == doorbell._READY and self.evaluate(script, arg)
            if fault == "wait-error":
                raise RuntimeError("private DOM error")
            if fault == "wait-page-changed":
                self.route += "?changed=1"
            if fault.startswith("wait-"):
                raise TimeoutError()

        def evaluate_handle(self, script, args):
            assert script == doorbell._PROJECT_NATIVE_BUTTON and args["documentClock"] == self.clock
            return SimpleNamespace(as_element=lambda: None if fault == "no-validated-button" else button)

    class Send:
        def evaluate(self, script, args):
            assert script == doorbell._PROJECT_NATIVE_BUTTON_CURRENT
            assert args["documentClock"] == page.clock and calls[-1] == "reserve"
            assert "pinnedNativeReadback" not in args
            return fault != "changed-element"

        def click(self, *, timeout):
            assert timeout == doorbell._PROJECT_NATIVE_CLICK_MS == 10_000 and calls[-1] == "reserve"
            calls.append("click")
            page.route = post_send_paths.get(fault, slugged_chat)
            if fault == "lost-page":
                context.pages.clear()
            if fault == "replaced-page":
                context.pages[:] = [Page()]
            if fault == "context-list-changed":
                attached.contexts.append(SimpleNamespace())
            if fault == "invalid-clock":
                page.clock = float("nan")
            if fault == "new-document":
                page.clock += 1
            if fault == "new-context":
                page.context_id = "d" * 32
            if fault == "new-target":
                page.target = "d" * 32
            if fault == "invalid-target-id":
                page.target = "PRIVATE_CDP_TARGET"
            if fault in ("other-tab-only", "post-send-busy", "post-send-progressbar"):
                other = Page()
                other.route, other.target = chat_url, "d" * 32
                other.evaluate = lambda *_: pytest.fail("readback examined another page")
                context.pages.append(other)

    page, button = Page(), Send()

    def session(candidate):
        def send(method):
            assert method == "Target.getTargetInfo" and candidate is page
            kind, url = "page", candidate.route
            if "click" in calls and not explicit_observe:
                targets.append(elapsed_ms)
                if fault == "read-failure":
                    raise OSError("CDP disconnected")
                if fault == "invalid-target-type":
                    kind = "iframe"
                if fault == "invalid-cdp-url":
                    url = None
                if fault == "document-changes-during-sample":
                    candidate.clock += 1
            return {"targetInfo": dict(type=kind, targetId=candidate.target,
                                       browserContextId=candidate.context_id, url=url)}

        return SimpleNamespace(send=send, detach=lambda: None)

    context = SimpleNamespace(pages=[page], new_cdp_session=session)
    attached = SimpleNamespace(contexts=[context])

    @contextmanager
    def browser(endpoint):
        assert endpoint == BIND.cdp_endpoint
        connections.append(endpoint)
        yield attached

    adapter = LocalChromeDoorbellAdapter(allow_submit=True, inventory=SimpleNamespace(_browser=browser))
    document = adapter._surface_commitment(context, page, page.clock)
    if fault == "moved-target":
        page.target = "c" * 32
    if fault == "foreign-project-before-send":
        page.route = foreign_project

    def revalidate():
        if fault == "guard-lost" and "click" in calls:
            raise ValueError("PROJECT_OWNER_UNPROVEN")

    binding = replace(BIND, chat_url=selection.project_url)
    outcome = adapter.project_decision_ui(
        binding=binding, selection=selection, message=message, revalidate=revalidate, document=document,
        before_stage=lambda: calls.append("stage"), before_send=lambda: calls.append("reserve"), native_send=True,
        resume_draft=fault in ("missing-staged-draft", "resume"),
        note_step=steps.append, reserved_payload_sha256=payload,
    )
    assert (outcome.code, outcome.staged, calls) == (code, "click" in effects, effects), (
        outcome.code, elapsed_ms, steps)
    assert connections == [BIND.cdp_endpoint]
    assert not post_send_urls and not any(step.startswith("T08_ROUTE_") for step in steps)
    assert "T09_SCOPED_URL" not in steps and outcome.chat_url is None
    if code == doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED:
        commitment = hashlib.sha256(
            f"ai-commerce:project-local-ui-payload-turn:v1\0{document}\0{payload}".encode("ascii")
        ).hexdigest()[:56]
        assert outcome.turn_ref == "localui-" + commitment
        assert steps.count("T10_EXACT_USER") == 1
        assert reads == ([0, 100, 200, 300] if fault == "delayed-bubble" else [0, 100])
        assert targets[-4:] == [reads[-2]] * 2 + [reads[-1]] * 2
    else:
        assert outcome.turn_ref is None
        assert not {"T10_EXACT_USER", "T12_UI_FINISHED"}.intersection(steps)
    if code == "PROJECT_USER_TURN_UNVERIFIED":
        assert elapsed_ms == doorbell._PROJECT_USER_OBSERVE_SECONDS * 1000
    if fault == "changed-ref-after-gap":
        assert reads == [0, 100, 200]
    if fault == "encoded-route":
        historical_args = {**doorbell._ARGS, **selection.page_witness(), "project": True, "priorRefs": [],
                           "reservedNewChat": True, "documentClock": 100, "text": message,
                           "url": page.route, "canonicalChatUrl": chat_url}
        assert read_dom(historical_args, page.route, "stable-turn") is False
        legacy_hash = hashlib.sha256(
            f"ai-commerce:project-local-ui-turn:v1\0{document}\0{chat_url}\0{payload}".encode("ascii")
        ).hexdigest()[:56]
        assert doorbell._local_project_turn_ref(document, chat_url, payload) == "localui-" + legacy_hash
    if fault in ("stable-turn", "encoded-route"):
        explicit_observe = True
        before = elapsed_ms
        readback = adapter.project_decision_ui(
            binding=binding, selection=selection, message=message, revalidate=revalidate,
            document=document, observe=True, known_url=chat_url, reserved_payload_sha256=payload,
        )
        if fault == "stable-turn":
            assert (readback.code, readback.chat_url, readback.turn_ref, readback.staged) == (
                doorbell.LOCAL_UI_EXISTING_TURN_RECONCILED, chat_url, "fixture-turn", False)
            assert historical_reads == [slugged_chat] * 2
        else:
            assert (readback.code, readback.chat_url, readback.turn_ref, readback.staged) == (
                "PROJECT_USER_TURN_UNVERIFIED", None, None, False)
            assert not historical_reads
        assert calls == effects and elapsed_ms == before


@pytest.mark.parametrize(("case", "expected_code", "expected_step", "observed_turn"), [
    ("normal-return", doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED, "T08_CLICK_RETURNED", True),
    ("slow-return", doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED, "T08_CLICK_RETURNED", True),
    ("builtin-timeout-before", "PROJECT_NATIVE_CLICK_TIMEOUT", "T08_CLICK_TIMEOUT", False),
    ("pw-timeout-before", "PROJECT_NATIVE_CLICK_TIMEOUT", "T08_CLICK_TIMEOUT", False),
    ("pw-timeout-after-user", doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED, "T08_CLICK_TIMEOUT", True),
    ("error-after-auth-surface", "PROJECT_NATIVE_CLICK_ERROR", "T08_CLICK_ERROR", False),
    ("error-after-wrong-document", "PROJECT_POST_SEND_DOCUMENT_CHANGED", "T08_CLICK_ERROR", False),
    ("error-after-authority-lost", "PROJECT_OWNER_UNPROVEN", "T08_CLICK_ERROR", False),
    ("error-after-competing", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS", "T08_CLICK_ERROR", False),
    ("detached-no-user", "PROJECT_NATIVE_CLICK_ELEMENT_DETACHED", "T08_CLICK_ELEMENT_DETACHED", False),
    ("detached-after-user", doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED, "T08_CLICK_ELEMENT_DETACHED", True),
    ("non-pw-detached-text", "PROJECT_NATIVE_CLICK_ERROR", "T08_CLICK_ERROR", False),
    ("disconnected", "PROJECT_CDP_UNAVAILABLE", "T08_CLICK_DISCONNECTED", False),
    ("disconnected-on-timeout", "PROJECT_CDP_UNAVAILABLE", "T08_CLICK_DISCONNECTED", False),
    ("unreadable-connected-dead", "PROJECT_CDP_UNAVAILABLE", "T08_CLICK_ERROR", False),
    ("unreadable-connected-user", doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED, "T08_CLICK_TIMEOUT", True),
    ("nonbool-connected-no-user", "PROJECT_NATIVE_CLICK_ERROR", "T08_CLICK_ERROR", False),
    ("record-step-fails", "PROJECT_CDP_UNAVAILABLE", "T08_CLICK_TIMEOUT", False),
    ("fresh-observed", doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED, "T08_CLICK_RETURNED", True),
    ("fresh-missing", "PROJECT_POST_SEND_PAGE_MISSING", "T08_CLICK_RETURNED", False),
    ("fresh-deadline", "PROJECT_USER_TURN_UNVERIFIED", "T08_CLICK_RETURNED", False),
    ("fresh-slow-click", "PROJECT_USER_TURN_UNVERIFIED", "T08_CLICK_RETURNED", False),
    ("fresh-delayed-user", doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED, "T08_CLICK_RETURNED", True),
    ("fresh-conflict", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS", "T08_CLICK_RETURNED", False),
    ("fresh-strict-error", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS", "T08_CLICK_RETURNED", False),
])
def test_project_native_click_budget_classification_and_post_click_readback(
        monkeypatch, case, expected_code, expected_step, observed_turn):
    import sys
    from types import ModuleType

    class FakePlaywrightError(Exception):
        pass

    class FakePlaywrightTimeoutError(FakePlaywrightError):
        pass

    fake_pkg = ModuleType("playwright")
    fake_sync = ModuleType("playwright.sync_api")
    fake_sync.Error = FakePlaywrightError
    fake_sync.TimeoutError = FakePlaywrightTimeoutError
    monkeypatch.setitem(sys.modules, "playwright", fake_pkg)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync)
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)

    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    message = "[AI COMMERCE PROJECT DECISION WAKE]\nExact manifest"
    chat_url = URL.replace("/c/", f"/g/{selection.project_id}/c/")
    slugged_chat = chat_url.replace(f"/{selection.project_id}/", f"/{selection.project_id}-ai-commerce/")
    secret_url = "https://private.internal/secret-route"

    deadlines = []
    calls, sleeps, steps, connections, reads = [], [], [], [], []
    elapsed_ms = 0

    def sleep(seconds):
        nonlocal elapsed_ms
        sleeps.append(seconds)
        elapsed_ms += round(seconds * 1000)

    monkeypatch.setattr(doorbell, "time", SimpleNamespace(monotonic=lambda: elapsed_ms / 1000, sleep=sleep))

    class Page:
        url = selection.project_url
        clock = 100
        target = "a" * 32
        context_id = "b" * 32

        def evaluate(self, script, args=None):
            nonlocal elapsed_ms
            if script == doorbell._DOCUMENT_CLOCK:
                if case == "unreadable-connected-dead" and "click" in calls:
                    raise RuntimeError(f"dead CDP {secret_url}")
                return self.clock
            if script == doorbell._CHECK:
                return "READY"
            if script == doorbell._PRE_STAGE_REFS:
                return []
            if script == doorbell._INSERT:
                calls.append("insert")
                return True
            if script == doorbell._READY:
                return True
            if script == doorbell._EXISTING_USER_TURN:
                assert args["pinnedNativeReadback"] is True and "canonicalChatUrl" not in args
                reads.append(elapsed_ms)
                if case in {"error-after-competing", "fresh-strict-error"}:
                    return "AMBIGUOUS PROJECT TURN"
                if case == "fresh-deadline":
                    elapsed_ms += 45_000
                if case == "fresh-delayed-user" and len(reads) == 1:
                    return False
                if case == "fresh-conflict":
                    return "fixture-turn" if len(reads) == 1 else "fixture-other"
                return "fixture-turn" if observed_turn else False
            raise AssertionError(f"unexpected script: {script}")

        def wait_for_function(self, script, *, arg, timeout, polling):
            assert timeout == 21_500 and polling == 100

        def evaluate_handle(self, script, args):
            assert script == doorbell._PROJECT_NATIVE_BUTTON
            return SimpleNamespace(as_element=lambda: button)

    class SendButton:
        def evaluate(self, script, args):
            assert script == doorbell._PROJECT_NATIVE_BUTTON_CURRENT
            return True

        def click(self, *, timeout):
            nonlocal elapsed_ms
            assert timeout == doorbell._PROJECT_NATIVE_CLICK_MS == 10_000
            calls.append("click")
            if case.startswith("fresh-"):
                if case == "fresh-slow-click":
                    elapsed_ms += 5000
                if case == "fresh-missing":
                    context.pages.remove(page)
                return
            if case == "normal-return":
                page.url = slugged_chat
                return
            if case == "slow-return":
                elapsed_ms += 5000
                page.url = slugged_chat
                return
            if case == "builtin-timeout-before":
                raise TimeoutError(f"Timeout 10000ms exceeded {secret_url}")
            if case == "pw-timeout-before":
                raise FakePlaywrightTimeoutError(f"ElementHandle.click: Timeout 10000ms exceeded {secret_url}")
            if case == "pw-timeout-after-user":
                page.url = slugged_chat
                raise FakePlaywrightTimeoutError("ElementHandle.click: Timeout 10000ms exceeded")
            if case == "error-after-auth-surface":
                page.url = "https://chatgpt.com/auth/login"
                raise RuntimeError(f"ambiguous error {secret_url}")
            if case == "error-after-wrong-document":
                page.url = slugged_chat
                page.clock += 1
                raise RuntimeError(f"ambiguous error {secret_url}")
            if case == "error-after-authority-lost":
                page.url = slugged_chat
                raise FakePlaywrightError(f"ambiguous {secret_url}")
            if case == "error-after-competing":
                page.url = slugged_chat
                raise FakePlaywrightError("ambiguous click error")
            if case == "detached-no-user":
                raise FakePlaywrightError(
                    "ElementHandle.click: Element is not attached to the DOM\nCall log:\n  - attempting click")
            if case == "detached-after-user":
                page.url = slugged_chat
                raise FakePlaywrightError("Element is not attached to the DOM")
            if case == "non-pw-detached-text":
                raise RuntimeError("Element is not attached to the DOM")
            if case == "disconnected":
                raise FakePlaywrightError("Target page, context or browser has been closed")
            if case == "disconnected-on-timeout":
                raise FakePlaywrightTimeoutError("Timeout while disconnecting")
            if case == "unreadable-connected-dead":
                raise FakePlaywrightError(f"transport error {secret_url}")
            if case == "unreadable-connected-user":
                page.url = slugged_chat
                raise FakePlaywrightTimeoutError("Timeout after dispatch")
            if case == "nonbool-connected-no-user":
                raise RuntimeError(f"unknown click failure {secret_url}")
            if case == "record-step-fails":
                raise FakePlaywrightTimeoutError("Timeout before record failure")
            raise AssertionError(case)

    page, button = Page(), SendButton()

    def session(candidate):
        def send(method):
            assert method == "Target.getTargetInfo"
            return {"targetInfo": dict(type="page", targetId=candidate.target,
                                       browserContextId=candidate.context_id, url=candidate.url)}
        return SimpleNamespace(send=send, detach=lambda: None)

    context = SimpleNamespace(pages=[page], new_cdp_session=session)

    def is_connected():
        if case in ("disconnected", "disconnected-on-timeout"):
            return False
        if case in ("unreadable-connected-dead", "unreadable-connected-user"):
            raise RuntimeError("connected state unreadable")
        if case == "nonbool-connected-no-user":
            return None
        return True

    attached = SimpleNamespace(contexts=[context], is_connected=is_connected)

    @contextmanager
    def browser(endpoint):
        connections.append(endpoint)
        yield attached

    adapter = LocalChromeDoorbellAdapter(allow_submit=True, inventory=SimpleNamespace(_browser=browser))
    document = adapter._surface_commitment(context, page, page.clock)

    def revalidate():
        if case == "error-after-authority-lost" and "click" in calls:
            raise ValueError("PROJECT_OWNER_UNPROVEN")

    def note_step(step):
        steps.append(step)
        if case == "record-step-fails" and step == "T08_CLICK_TIMEOUT":
            raise RuntimeError("timing recorder failure")

    ownership = {}
    if case.startswith("fresh-") or case == "disconnected":
        tab = doorbell._FreshProjectTab(page.context_id, page.target, document, page)
        ownership = {"_attached_browser": attached, "_owned_click": (tab, deadlines.append)}
    outcome = adapter.project_decision_ui(
        binding=replace(BIND, chat_url=selection.project_url), selection=selection, message=message,
        revalidate=revalidate, document=document, before_stage=lambda: calls.append("stage"),
        before_send=lambda: calls.append("reserve"), native_send=True, note_step=note_step,
        reserved_payload_sha256=hashlib.sha256(message.encode("ascii")).hexdigest(),
        **ownership,
    )

    assert (outcome.code, outcome.staged) == (expected_code, True)
    assert secret_url not in outcome.code
    assert calls == ["stage", "insert", "reserve", "click"]
    assert connections == ([] if ownership else [BIND.cdp_endpoint])
    assert deadlines == ([45.0] if ownership else [])
    if case in {"fresh-deadline", "fresh-slow-click"}:
        assert reads and elapsed_ms == 45_000
    if case == "fresh-delayed-user":
        assert elapsed_ms == 200
    if case == "fresh-conflict":
        assert len(reads) == 2
    click_markers = [s for s in steps if s in (
        "T08_CLICK_RETURNED", "T08_CLICK_TIMEOUT", "T08_CLICK_ELEMENT_DETACHED",
        "T08_CLICK_ERROR", "T08_CLICK_DISCONNECTED",
    )]
    assert click_markers == [expected_step]
    assert "T08_SEND_DISPATCH_WITNESSED" not in steps
    assert "T09_SCOPED_URL" not in steps
    if observed_turn:
        payload = hashlib.sha256(message.encode("ascii")).hexdigest()
        assert (outcome.chat_url, outcome.turn_ref) == (None, doorbell._local_project_turn_ref(document, None, payload))
        assert steps.count("T10_EXACT_USER") == 1
        assert len(reads) == (3 if case == "fresh-delayed-user" else 2)
        if case == "slow-return":
            assert elapsed_ms == 5000 + 100
    else:
        assert (outcome.chat_url, outcome.turn_ref) == (None, None)
        assert "T10_EXACT_USER" not in steps
    if case in ("disconnected", "disconnected-on-timeout"):
        assert not reads and elapsed_ms == 0
    if case in ("builtin-timeout-before", "pw-timeout-before", "detached-no-user", "error-after-auth-surface",
                "non-pw-detached-text", "nonbool-connected-no-user"):
        assert reads and elapsed_ms == doorbell._PROJECT_USER_OBSERVE_SECONDS * 1000


def _run_doorbell_dom(program, **fixture):
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js not installed in this Python environment")
    primitives = r"""
const args = input.args;
globalThis.location = {href:args.url};
Object.defineProperty(globalThis, 'performance', {value:{timeOrigin:args.documentClock}});
globalThis.getComputedStyle = el => ({visibility:el.hidden ? 'hidden' : 'visible', opacity:el.opacity});
const node = (text = '', attrs = {}) => ({
  textContent:text, innerText:text, childNodes:[], getClientRects:() => [1],
  getAttribute:name => attrs[name] ?? null, closest:() => null, matches:() => false,
  querySelectorAll:() => [],
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; },
});
const editor = node();
editor.isContentEditable = true;
editor.getBoundingClientRect = () => ({left:0, top:0, width:10, height:10});
editor.contains = other => other === editor;
const old = node('unrelated', {'data-turn-id':'turn-old'});
const fresh = node(args.text, {'data-message-id':'turn-new'});
fresh.closest = selector => selector.startsWith('[data-message-id]') ? fresh : null;
let roles = [], ids = [old], clicks = 0;
let login = [], workspace = [], attachments = [], buttons = [], busy = [], covered = null;
let totalNodes = [], accounts = [], projectLinks = [], bubbles = [], namedLinks = [];
let canonicalNodes = [];
let forbidAccountLookup = false, forbidSidebar = false;
let mains = [node()], composers = [editor];
const prompt = node();
prompt.getBoundingClientRect = () => ({width:20, height:20});
const surfaceNodes = new Map();
const activityNodes = new Map([
  ['main[aria-busy="true"]', mains[0]], ['main [role="progressbar"]', node()],
]);
const button = node();
button.tagName = 'BUTTON';
button.disabled = true;
button.getBoundingClientRect = () => ({left:10, top:0, width:10, height:10});
button.contains = other => other === button;
button.click = () => { clicks++; roles.push(fresh); ids.push(fresh); };
editor.parentElement = {tagName:'FORM', querySelectorAll:selector => selector === args.send ? buttons : attachments};
globalThis.document = {
  readyState: 'complete',
  visibilityState: 'visible',
  querySelector: selector => document.querySelectorAll(selector)[0] || null,
  elementFromPoint: x => (x < 10 ? editor : button) === covered ? prompt : x < 10 ? editor : button,
  querySelectorAll: selector => {
    if (selector === 'main') return mains;
    if (selector === args.composer) return composers;
    if (selector === args.login) return login;
    if (selector === args.stop) return busy;
    if (selector === args.work) return workspace;
    if (selector === '[data-account-id]') {
      if (forbidAccountLookup) throw Error('new Project inspected the legacy marker');
      return accounts;
    }
    if (['nav a[href], aside a[href]', 'link[rel="canonical"][href]', 'a[href]'].includes(selector)) {
      if (forbidSidebar) throw Error('direct Project inspected navigation or canonical links');
      if (selector.startsWith('nav')) return projectLinks;
      return selector === 'a[href]' ? namedLinks : canonicalNodes;
    }
    if (selector === '*') return totalNodes;
    if (selector === 'main [data-message-author-role="user"]') return roles;
    if (selector === 'main [data-user-message-bubble]') return bubbles;
    if (selector === 'main [data-message-author-role], main [data-user-message-bubble]') return [...roles, ...bubbles];
    if (selector === '[data-message-id], [data-turn-id]') return ids;
    return selector.split(', ').flatMap(part => surfaceNodes.get(part) ?? []);
  },
};
const main = mains[0];
const candidate = (ref, alias) => {
  const turn = node(args.text, {'data-message-id':ref, 'data-turn-id':alias});
  turn.role = 'user';
  turn.matches = selector => selector === '[data-message-author-role]' ||
    selector === `[data-message-author-role="${turn.role}"]`;
  turn.closest = selector => {
    if (selector === 'main') return main;
    if (selector === '[data-message-author-role]') return turn;
    if (selector.startsWith('[data-message-id]')) return ref != null || alias != null ? turn : null;
    if (selector.startsWith('form,')) return turn.draft ? editor : null;
    return null;
  };
  turn.querySelectorAll = selector => selector === '*' && turn.hiddenChild ? [turn.hiddenChild] : [];
  return turn;
};
"""
    result = subprocess.run(
        [node, "-e", "const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8')); eval(input.program)"],
        input=json.dumps({"program": primitives + program, **fixture}),
        text=True, capture_output=True, timeout=45,
    )
    assert result.returncode == 0, (result.returncode, result.stderr[:1000])
    return result.stdout


def test_registered_doorbell_scripts_require_fresh_exact_user_reference(monkeypatch):
    """Exercise the production JS on fake page primitives, including the synchronous click fence."""
    import json

    from ai_commerce.wakehub_runtime import runner

    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    binding = replace(BIND, chat_url=selection.project_url)
    sections = {section: {"count": 0, "sha256": "a" * 64} for section in runner._CONTINUITY_SECTIONS}
    packet = runner.ContinuityPacket("a" * 32, "b" * 64, "c" * 64, json.dumps({**sections, "gaps": []}))
    manifest = runner._ProjectDoorbell.for_packet(
        binding, selection, "d" * 64, packet,
        continuation={
            "next_action": "REVIEW", "provenance": "GITHUB_AUTHENTICATED_EF02_COMPLETION",
            "objective_ref": "https://github.com/trung-via/ai-commerce/issues/9223372036854775807",
            "run_ref": "https://github.com/trung-via/ai-commerce/actions/runs/71945/attempts/1",
            "reason": "Review the final verification evidence and original scope. " * 40,
        },
    ).canonical_bytes.decode("ascii")
    # Digests captured from the original formatter with this deterministic fixture.
    assert hashlib.sha256(manifest.encode("ascii")).hexdigest() == (
        "2cbbc34d28c59f95c80a07dacab63a0621a5ea80fc4084b6efdb1842aca69c2e")
    legacy = runner._ProjectDoorbell.for_packet(binding, selection, "d" * 64, packet)
    assert hashlib.sha256(legacy.canonical_bytes).hexdigest() == (
        "5b47f8df4bee02ba38de40a689ac5400a3caea800d6a2df454eed7095c262289")
    compact = runner._ProjectDoorbell.compact_for_packet(
        binding, selection, runner._ProjectReservation.id_for(packet, selection), packet,
        continuation={
            "next_action": "REVIEW", "provenance": runner._ISSUE_EVIDENCE,
            "objective_ref": "https://github.com/trung-via/ai-commerce/issues/9223372036854775807",
            "request_sha256": "f" * 64,
        },
    ).canonical_bytes.decode("ascii")
    assert "://" not in compact and "](" not in compact
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    outcome = LocalChromeDoorbellAdapter(inventory=SimpleNamespace()).project_decision_ui(
        binding=binding, selection=selection, message=compact, native_send=True,
        revalidate=lambda: pytest.fail("mismatched hash reached the UI"),
        capture=lambda _: pytest.fail("mismatched hash captured a surface"),
        reserved_payload_sha256=hashlib.sha256(manifest.encode("ascii")).hexdigest(),
    )
    assert outcome == doorbell.LocalUISendResult("PROJECT_PAYLOAD_CHANGED")
    program = r"""
const check = eval(input.check), click = eval(input.click), prove = eval(input.prove);
const insert = eval(input.insert), ready = eval(input.ready);
const nativeButton = eval(input.nativeButton), currentButton = eval(input.currentButton);
const nativeStatus = eval(input.nativeStatus);
const existing = eval(input.existing);
const refs = eval(input.refs), activation = eval(input.activation), agy = eval(input.agy);
const aliasAssociation = eval(input.aliasAssociation), competing = eval(input.competing);
if (check(args) !== 'READY') process.exit(10);
login = [prompt];
if (check(args) !== 'SURFACE_UNPROVEN') process.exit(21);
login = [];
workspace = [prompt];
if (check(args) !== 'SURFACE_UNPROVEN') process.exit(22);
workspace = [];
surfaceNodes.set('dialog[open]', [prompt]);
if (check(args) !== 'SURFACE_UNPROVEN') process.exit(23);
surfaceNodes.delete('dialog[open]');
busy = [prompt];
if (check(args) !== 'GENERATION_ACTIVE') process.exit(24);
busy = [];
covered = editor;
if (check(args) !== 'SURFACE_UNPROVEN') process.exit(25);
covered = null;
editor.isContentEditable = false;
if (check(args) !== 'SURFACE_UNPROVEN') process.exit(26);
editor.isContentEditable = true;
attachments = [{files:['attachment']}];
if (check(args) !== 'DRAFT_PRESENT') process.exit(27);
attachments = [];
buttons = [button];
button.disabled = false;
if (check(args) !== 'DRAFT_PRESENT') process.exit(20);
button.disabled = true;
roles = [fresh];
if (check(args) !== 'OUTBOUND_ALREADY_PRESENT') process.exit(11);
editor.textContent = editor.innerText = args.text;
button.disabled = false;
if (click(args) !== false || clicks) process.exit(12);
roles = [];
covered = button;
if (click(args) !== false || clicks) process.exit(28);
covered = null;
button.disabled = true;
if (click(args) !== false || clicks) process.exit(29);
button.disabled = false;
surfaceNodes.set('dialog[open]', [prompt]);
if (click(args) !== false || clicks) process.exit(30);
surfaceNodes.delete('dialog[open]');
buttons = [button, button];
if (click(args) !== false || clicks) process.exit(31);
buttons = [button];
args.priorRefs = click(args);
if (clicks !== 1 || JSON.stringify(args.priorRefs) !== '["turn-old"]') process.exit(13);
if (prove(args) !== 'turn-new') process.exit(14);
args.priorRefs.push('turn-new');
if (prove(args) !== false) process.exit(15);
args.priorRefs.pop();
ids.push(node('', {'data-turn-id':'turn-new'}));
if (prove(args) !== false) process.exit(16);
ids.pop();
fresh.textContent += ' extra';
fresh.innerText = fresh.textContent;
if (prove(args) !== false) process.exit(17);
fresh.textContent = fresh.innerText = args.text;
roles = [];
if (prove(args) !== false) process.exit(18);
roles = [fresh];
performance.timeOrigin++;
if (prove(args) !== false || click(args) !== false || clicks !== 1) process.exit(19);
performance.timeOrigin--;

const texts = [args.text, input.issueText];
editor.textContent = editor.innerText = '';
button.disabled = true;
for (const text of texts) {
  args.text = text;
  const turn = candidate('turn-new');
  roles = [turn]; ids = [old, turn];
  const expect = (value, context) => {
    if (existing(args) !== value || clicks !== 1) throw Error(context);
  };
  expect('turn-new', 'exact USER');
  roles = [];
  expect(false, 'absent');
  roles = [turn, candidate('another')];
  expect(false, 'duplicate');
  roles[1].hidden = true;
  expect(false, 'hidden duplicate');
  roles = [turn];
  turn.role = 'assistant';
  expect(false, 'assistant');
  turn.role = 'user';
  turn.draft = true;
  expect(false, 'draft masquerading as USER');
  turn.draft = false;
  turn.hidden = true;
  expect(false, 'hidden');
  turn.hidden = false;
  turn.hiddenChild = node('selector text');
  turn.hiddenChild.opacity = '0';
  expect(false, 'hidden text');
  turn.hiddenChild = null;
  turn.textContent = turn.innerText = text + ' extra';
  expect(false, 'noncanonical');
  turn.textContent = turn.innerText = text;
  args.priorRefs.push('turn-new');
  expect(false, 'prior reference');
  args.priorRefs.pop();
  roles = [candidate('turn-new', 'turn-old')];
  ids = [roles[0]];
  expect(false, 'excluded reference under a different DOM attribute');
  roles = [turn]; ids = [old, turn];
  ids.push(node('', {'data-turn-id':'turn-new'}));
  expect(false, 'reference reused by another DOM node');
  ids.pop();
  editor.textContent = text;
  expect(false, 'composer draft');
  editor.textContent = '';
  login = [prompt];
  expect(false, 'login');
  login = [];
  surfaceNodes.set('dialog[open]', [prompt]);
  expect(false, 'confirmation modal');
  surfaceNodes.delete('dialog[open]');
  surfaceNodes.set('input[autocomplete="one-time-code"]', [prompt]);
  expect(false, 'verification');
  surfaceNodes.delete('input[autocomplete="one-time-code"]');
  for (const [selector, element] of activityNodes) {
    surfaceNodes.set(selector, [element]);
    expect(false, 'registered readback still rejects ' + selector);
    surfaceNodes.delete(selector);
  }
  covered = editor;
  expect(false, 'blocked composer');
  covered = null;
  location.href += '/';
  expect(false, 'route drift');
  location.href = args.url;
  performance.timeOrigin++;
  expect(false, 'document drift');
  args.documentClock = performance.timeOrigin;
  expect('turn-new', 'current document after reload');
  totalNodes = Array(20001);
  expect(false, 'incomplete bounded search');
  totalNodes = [];
  document.readyState = 'loading';
  expect(false, 'incomplete document');
  document.readyState = 'complete';
}
args.project = true;
args.account_id = 'fixture-account';
roles = [candidate('project-turn')];
ids = roles;
if (existing(args) !== false) throw Error('legacy Project account required');
accounts = [node('', {'data-account-id':'another-owner'})];
if (existing(args) !== false) throw Error('wrong legacy owner');
accounts = [node('', {'data-account-id':args.account_id})];
accounts.push(accounts[0]);
if (existing(args) !== false) throw Error('duplicate legacy marker');
accounts.pop();
if (existing(args) !== false) throw Error('project conversation link required');
projectLinks = [{href:args.url}];
if (existing(args) !== 'project-turn') throw Error('project exact USER with corroborated route');
args.canonicalChatUrl = 'https://chatgpt.com/g/g-p-fixture/c/ba7f841f-a0b9-4acc-b168-0602e2404e21';
projectLinks = [{href:args.canonicalChatUrl}];
if (existing(args) !== 'project-turn') throw Error('slugged Project receipt with a canonical history link');
for (const [selector, element] of activityNodes) {
  surfaceNodes.set(selector, [element]);
  if (existing(args) !== false) throw Error('legacy Project readback still rejects ' + selector);
  surfaceNodes.delete(selector);
}
roles = [roles[0], candidate('project-turn-copy')];
if (existing(args) !== 'AMBIGUOUS PROJECT TURN') throw Error('ambiguous project USER');
roles = [];
ids = [old];
editor.textContent = editor.innerText = args.text;
button.disabled = false;
args.standbyRefs = [];
if (click(args) !== false || clicks !== 1) throw Error('project composer is not fresh');

args.url = location.href = 'https://chatgpt.com/g/g-p-fixture/project';
args.expires_ms = Date.now() + 10000;
args.action = 'send';
if (!args.composer.includes('main form [contenteditable="true"][role="textbox"][aria-multiline="true"]'))
  throw Error('bare Project textbox requires its form selector');
editor.textContent = editor.innerText = '';
button.disabled = true;
ids = [];
if (check(args) !== 'READY' || JSON.stringify(refs(args)) !== '[]') throw Error('fresh bare Project');
const stale = node('stale SPA bubble');
stale.hidden = true;
mains = [mains[0], stale, stale];
bubbles = [stale];
if (refs(args) !== false) throw Error('hidden SPA turn prevents a fresh binding');
editor.textContent = editor.innerText = args.text;
button.disabled = false;
if (agy(args) !== false || clicks !== 1) throw Error('AGY guard must reject the same stale SPA turn');
bubbles = [];
ids = [old];
if (agy(args) !== false || clicks !== 1) throw Error('active old turn prevents AGY send');
ids = [];
editor.textContent = editor.innerText = 'owner draft';
if (check(args) !== 'DRAFT_PRESENT') throw Error('owner draft');
composers = [editor, node()];
if (check(args) !== 'SURFACE_UNPROVEN') throw Error('multiple visible composers');

composers = [editor];
editor.textContent = editor.innerText = '';
button.disabled = true;
delete args.account_id;
args.projectHome = args.url;
const anchor = (label, href, current = null, raw = href) =>
  Object.assign(node(label, {href:raw, 'aria-current':current}), {href});
const home = anchor('AI COMMERCE', args.projectHome, 'page');
namedLinks = [home];
projectLinks = [home];
accounts = [];
forbidAccountLookup = true;
if (check(args) !== 'READY' || JSON.stringify(refs(args)) !== '[]') throw Error('fresh Project without account markup');
editor.textContent = editor.innerText = 'owner draft';
if (check(args) !== 'DRAFT_PRESENT') throw Error('account-free Project has a draft');
editor.textContent = editor.innerText = '';
composers = [editor, node()];
if (check(args) !== 'SURFACE_UNPROVEN') throw Error('account-free Project has ambiguous composers');
composers = [editor];
const exactDuplicate = anchor('AI COMMERCE', home.href);
const slashDuplicate = anchor('AI COMMERCE', home.href + '/', 'true', new URL(home.href).pathname + '/');
namedLinks = [exactDuplicate, home];
const duplicateStatus = check(args);
if (duplicateStatus !== 'READY' || JSON.stringify(refs(args)) !== '[]')
  throw Error('duplicate canonical Project links: expected READY and empty refs, got ' + duplicateStatus);
namedLinks = [exactDuplicate, slashDuplicate];
if (check(args) !== 'READY' || JSON.stringify(refs(args)) !== '[]')
  throw Error('a selected trailing-slash link witnesses the same Project');
const equivalentLinks = [exactDuplicate, slashDuplicate, home];
projectLinks = equivalentLinks;
const rejectProjectLinks = context => {
  if (check(args) !== 'SURFACE_UNPROVEN' || refs(args) !== false) throw Error(context);
};
const conflicting = anchor('AI COMMERCE', 'https://chatgpt.com/g/g-p-other/project');
namedLinks = projectLinks = [...equivalentLinks, conflicting];
rejectProjectLinks('conflicting Project ID');
namedLinks = [...equivalentLinks, anchor('AI COMMERCE', 'https://chatgpt.com/g/g-p-fixture-other/project', 'page')];
rejectProjectLinks('conflicting Project ID with the target ID as a prefix');
const invalidLinks = [
  anchor('AI COMMERCE', 'https://chatgpt.com.example/g/g-p-fixture/project'),
  anchor('AI COMMERCE', 'https://example.com/g/g-p-fixture/project'),
  anchor('AI COMMERCE', home.href + '?x=1'),
  anchor('AI COMMERCE', home.href + '#project'),
  anchor('AI COMMERCE', home.href + '//'),
  anchor('AI COMMERCE', home.href, null, '/g/g-p-fixture/./project'),
];
for (const invalid of invalidLinks) {
  namedLinks = projectLinks = [...equivalentLinks, invalid];
  rejectProjectLinks('invalid exact-name Project anchor accepted by the doorbell');
}
namedLinks = [exactDuplicate, anchor('AI COMMERCE', slashDuplicate.href)];
rejectProjectLinks('Project home requires an aria-current witness');
namedLinks = [];
rejectProjectLinks('missing exact-name Project links');
projectLinks = [home];
namedLinks = [home];
home.href += '-wrong';
if (check(args) !== 'SURFACE_UNPROVEN') throw Error('wrong Project');
home.href = args.projectHome;
login = [prompt];
if (check(args) !== 'SURFACE_UNPROVEN') throw Error('signed-out Project');
login = [];
editor.focus = () => { document.activeElement = editor; };
editor.dispatchEvent = () => {};
globalThis.InputEvent = class {};
globalThis.window = {getSelection: () => ({removeAllRanges() {}, addRange() {}})};
document.createRange = () => ({selectNodeContents() {}, collapse() {}});
document.execCommand = (command, _ui, text) => {
  if (command !== 'insertText') return false;
  editor.textContent = editor.innerText = text;
  button.disabled = false;
  return true;
};
args.action = 'stage';
home.href += '-wrong';
if (agy(args) !== false || editor.textContent !== '') throw Error('Project drift before AGY staging');
home.href = args.projectHome;
namedLinks = equivalentLinks;
busy = [prompt];
if (check(args) !== 'GENERATION_ACTIVE' || agy(args) !== false || editor.textContent !== '')
  throw Error('duplicate Project links cannot bypass active generation');
busy = [];
if (agy(args) !== true || editor.textContent !== args.text) throw Error('AGY staging with equivalent Project links');
args.action = 'send';
performance.timeOrigin++;
if (agy(args) !== false || clicks !== 1) throw Error('document drift before AGY Send');
performance.timeOrigin--;
location.href += '/';
if (agy(args) !== false || clicks !== 1) throw Error('route drift before AGY Send');
location.href = args.url;
if (JSON.stringify(agy(args)) !== '[]' || clicks !== 2) throw Error('AGY Send with equivalent Project links');
if (agy(args) !== false || clicks !== 2) throw Error('duplicate AGY Send');

roles = [];
ids = [];
editor.textContent = editor.innerText = '';
button.disabled = true;
if (insert(args) !== true || editor.textContent !== args.text || ready(args) !== true)
  throw Error('native staging with equivalent Project links');
if (JSON.stringify(click(args)) !== '[]' || clicks !== 3) throw Error('native Send with equivalent Project links');
if (click(args) !== false || clicks !== 3) throw Error('duplicate native Send');

args.url = location.href = args.canonicalChatUrl.replace('/g-p-fixture/c/', '/g-p-fixture-ai-commerce/c/');
roles = [candidate('account-free-turn')];
ids = roles;
const conversation = anchor('Existing conversation', args.canonicalChatUrl);
projectLinks = [...equivalentLinks, conversation];
if (existing(args) !== 'account-free-turn') throw Error('slugged readback with equivalent Project links');
if (!aliasAssociation(args))
  throw Error('exact conversation link and Project home are required for unpinned slug');
if (competing(args) !== true) throw Error('competing turn with equivalent Project links');
roles = [...roles, candidate('account-free-copy')];
ids = roles;
if (existing(args) !== 'AMBIGUOUS PROJECT TURN') throw Error('duplicate Project USER on slugged route');
roles = [];
ids = [];
if (competing(args) !== false) throw Error('equivalent Project links alone do not indicate competition');
for (const [selector, element] of activityNodes) {
  surfaceNodes.set(selector, [element]);
  if (competing(args) === false) throw Error('legacy competition check still rejects ' + selector);
  surfaceNodes.delete(selector);
}
performance.timeOrigin++;
if (aliasAssociation(args) || competing(args) !== true) throw Error('document drift on slugged route');
performance.timeOrigin--;
const wrongUUID = anchor('Another conversation', args.canonicalChatUrl.slice(0, -1) + '2');
projectLinks = [home, wrongUUID];
if (aliasAssociation(args))
  throw Error('wrong conversation UUID cannot establish association');
projectLinks = [home, conversation];
canonicalNodes = [wrongUUID];
if (aliasAssociation(args)) throw Error('wrong canonical conversation');
canonicalNodes = [];
projectLinks.push(anchor('Competing conversation', args.canonicalChatUrl.replace('g-p-fixture', 'g-p-other')));
if (aliasAssociation(args)) throw Error('competing same-UUID Project');
projectLinks = [home, conversation];
namedLinks = [];
roles = [candidate('account-free-turn')];
ids = roles;
if (existing(args) !== false || aliasAssociation(args)) throw Error('Project drift before readback');

// DIRECT_PROJECT_WAKE_01_R2_READBACK shape. The unrelated response marker has no role.
Object.assign(args, input.directProject);
args.url = location.href = args.projectHome;
args.priorRefs = [];
forbidSidebar = true;
roles = [];
ids = [];
editor.textContent = editor.innerText = '';
button.disabled = true;
if (!activation(args).ready || check(args) !== 'READY' || JSON.stringify(refs(args)) !== '[]')
  throw Error('exact owner home and live editable composer require no links or enabled Send');
editor.isContentEditable = false;
if (activation(args).ready || check(args) !== 'SURFACE_UNPROVEN') throw Error('noneditable composer');
editor.isContentEditable = true;
editor.textContent = editor.innerText = 'owner draft';
if (!activation(args).ready || check(args) !== 'DRAFT_PRESENT') throw Error('read-only activation with draft');
editor.textContent = editor.innerText = '';
location.href = args.url + '?other=1';
if (activation(args).ready || check(args) !== 'TARGET_PAGE_CHANGED') throw Error('exact route required');
location.href = args.url;
login = [prompt];
if (!activation(args).blocked || activation(args).ready || check(args) !== 'PROJECT_AUTH_SURFACE')
  throw Error('blocked authenticator');
login = [];
args.action = 'stage';
if (agy(args) !== true || editor.textContent !== args.text) throw Error('direct Project shared AGY staging');
args.action = 'send';
if (JSON.stringify(agy(args)) !== '[]' || clicks !== 4 || agy(args) !== false)
  throw Error('direct Project shared AGY one Send');

roles = [];
ids = [];
editor.textContent = editor.innerText = '';
button.disabled = true;
args.nativeProjectSend = true;
editor.dispatchEvent = () => { throw Error('supplemental synthetic input on native Project route'); };
const previousText = args.text;
args.text = input.manifest;
const manifestLines = args.text.split('\n');
const textNode = textContent => ({nodeType:3, textContent});
const inline = (tagName, childNodes) => Object.assign(node(), {nodeType:1, tagName, childNodes});
const autolink = url => Object.assign(inline('A', [
  textNode(url.slice(0, 24)), inline('SPAN', [textNode(url.slice(24))]),
]), {href:url, getAttribute:name => name === 'href' ? url : null});
const draft = (lines = manifestLines, decorate = autolink) => {
  editor.innerText = lines.join('\n');
  editor.textContent = lines.join('');
  editor.childNodes = lines.map(line => inline('P',
    line.split(/(https:\/\/[^"]+)/g).map((text, i) => i % 2 ? decorate(text) : textNode(text))));
};
let inserts = 0;
document.execCommand = (command, _ui, text) => {
  if (command !== 'insertText' || text !== args.text) return false;
  inserts++;
  draft(text.split('\n'));
  button.disabled = false;
  return true;
};
covered = editor;
if (check(args) !== 'SURFACE_UNPROVEN' || insert(args) || inserts)
  throw Error('covered editor before native staging');
covered = null;
if (!insert(args) || inserts !== 1) throw Error('one exact native insert with literal autolinks');
if (insert(args) || inserts !== 1) throw Error('staged text must block another insert');
covered = editor;
if (!ready(args) || nativeButton(args) !== button || !currentButton(button, args))
  throw Error('staged exact draft when only the editor center is covered');
if (nativeStatus(args) !== 'READY') throw Error('status and native element predicates disagree');
args.nativeProjectSend = false;
if (ready(args)) throw Error('legacy readiness with covered editor');
args.nativeProjectSend = true;
covered = null;
const rejectDraft = (reason, status = 'DRAFT_PRESENT') => {
  if (ready(args) || nativeButton(args) !== null || currentButton(button, args) || nativeStatus(args) !== status)
    throw Error('unexpected native readiness for ' + reason);
};
for (const selector of ['[inert]', '[aria-readonly="true"]']) {
  editor.closest = query => query.includes(selector) ? editor : null;
  rejectDraft(selector, 'SURFACE_UNPROVEN');
}
editor.closest = () => null;
editor.hidden = true;
rejectDraft('hidden editor', 'SURFACE_UNPROVEN');
editor.hidden = false;
draft(manifestLines, url => Object.assign(autolink(url), {getAttribute: () => url + '/extra'}));
rejectDraft('changed literal href');
editor.childNodes = editor.childNodes.flatMap((p, index) => index ? [textNode('\n'), ...p.childNodes] : p.childNodes);
editor.textContent = editor.innerText;
rejectDraft('changed literal href with matching innerText and textContent');
draft(manifestLines, url => Object.assign(autolink(url), {href:url + '/redirect'}));
rejectDraft('rewritten destination');
draft(manifestLines, url => {
  const link = autolink(url);
  link.childNodes.push(Object.assign(inline('SPAN', [textNode('extra hidden text')]), {opacity:'0'}));
  return link;
});
rejectDraft('hidden anchor contents');
draft(manifestLines, url => Object.assign(autolink(url), {hidden:true}));
rejectDraft('hidden anchor');
draft(manifestLines, url => {
  const link = autolink(url);
  link.childNodes.push(inline('IMG', []));
  return link;
});
rejectDraft('unrecognized rich-link content');
draft([...manifestLines, 'unexpected']);
rejectDraft('extra text');
draft(manifestLines.slice(0, -1));
rejectDraft('missing guidance');
draft([manifestLines[0], manifestLines[1] + manifestLines[2]]);
rejectDraft('changed line break');
draft();
attachments = [{files:['private attachment']}];
rejectDraft('attached file');
attachments = [];
if (currentButton(node(), args)) throw Error('replacement element acquired authority');
for (const [candidateButtons, status] of [[[], 'SEND_BUTTON_ABSENT'], [[button, node()], 'SEND_BUTTON_AMBIGUOUS']]) {
  buttons = candidateButtons;
  rejectDraft('missing or multiple Send controls', status);
}
buttons = [button];
button.disabled = true;
rejectDraft('disabled Send control', 'SEND_BUTTON_DISABLED');
button.disabled = false;
covered = button;
rejectDraft('covered Send control', 'SEND_BUTTON_UNPROVEN');
covered = null;
draft([...manifestLines, 'changed']);
if (currentButton(button, args)) throw Error('changed draft');
draft();
ids = [old];
rejectDraft('prior user turn', 'SURFACE_UNPROVEN');
ids = [];
performance.timeOrigin++;
rejectDraft('changed document', 'TARGET_PAGE_CHANGED');
performance.timeOrigin--;
if (clicks !== 4) throw Error('native element validation dispatched a DOM click');

args.text = input.compact;
args.reservedNewChat = true;
args.canonicalChatUrl = args.projectHome.replace('/project', '/c/ba7f841f-a0b9-4acc-b168-0602e2404e21');
const compactLines = args.text.split('\n');
draft(['foreign draft']);
if (check(args) !== 'DRAFT_PRESENT' || insert(args)) throw Error('compact staging accepted a foreign draft');
editor.textContent = editor.innerText = '';
editor.childNodes = [];
button.disabled = true;
for (const [selector, element] of activityNodes) {
  surfaceNodes.set(selector, [element]);
  if (check(args) !== 'SURFACE_UNPROVEN' || insert(args) || inserts !== 1 || clicks !== 4)
    throw Error('compact staging must reject ' + selector);
  surfaceNodes.delete(selector);
}
if (!insert(args) || inserts !== 2 || editor.innerText !== args.text ||
    !editor.childNodes.every(p => p.childNodes.every(n => n.nodeType === 3)))
  throw Error('compact prompt must stage as exact plain text');
const settledText = editor.innerText;
if (nativeStatus(args) !== 'READY' || editor.innerText !== settledText || !ready(args))
  throw Error('compact prompt changed after staging');
for (const [selector, element] of activityNodes) {
  surfaceNodes.set(selector, [element]);
  rejectDraft(selector, 'SURFACE_UNPROVEN');
  if (click(args) !== false || clicks !== 4) throw Error('compact Send must reject ' + selector);
  surfaceNodes.delete(selector);
}
for (const [before, after] of [['9223372036854775807', '9223372036854775806'], ['f'.repeat(64), 'e'.repeat(64)]]) {
  draft([compactLines[0], compactLines[1].replace(before, after), compactLines[2]]);
  rejectDraft('changed compact Issue identity or request digest');
}
draft(compactLines);
editor.childNodes[1].childNodes.push(inline('SVG', []));
rejectDraft('compact composer media');
draft(compactLines);
attachments = [{files:['private media']}];
rejectDraft('compact form media');
attachments = [];
button.disabled = true;
rejectDraft('compact disabled Send', 'SEND_BUTTON_DISABLED');
button.disabled = false;
covered = button;
rejectDraft('compact covered Send', 'SEND_BUTTON_UNPROVEN');
covered = null;
performance.timeOrigin++;
rejectDraft('compact wrong document', 'TARGET_PAGE_CHANGED');
performance.timeOrigin--;
const compactButton = nativeButton(args);
if (compactButton !== button || !currentButton(compactButton, args) || editor.innerText !== settledText)
  throw Error('compact exact text lost before click');
const originalClick = button.click;
button.click = () => {
  clicks++;
  roles = [candidate('compact-user')];
  ids = roles;
  editor.textContent = editor.innerText = '';
  editor.childNodes = [];
  button.disabled = true;
  location.href = args.canonicalChatUrl;
};
compactButton.click();
button.click = originalClick;
args.url = location.href;
if (clicks !== 5 || existing(args) !== 'compact-user' || nativeButton(args) !== null)
  throw Error('compact Send must yield one exact USER on the reserved document');

const compactFailures = [];
const compactTurn = roles[0];
const compactBubble = node(args.text);
compactBubble.matches = selector => selector === '[data-user-message-bubble]';
const compactChat = args.canonicalChatUrl;
const blockers = ['input[autocomplete="one-time-code"]', 'input[type="password"]', 'form[action^="/auth/"]',
                  'dialog[open]', '[role="dialog"]', '[role="alertdialog"]', '[aria-modal="true"]', '[role="alert"]',
                  'iframe'];
for (const [selector, element] of activityNodes) {
  surfaceNodes.set(selector, [element]);
  if (existing(args) !== 'compact-user') compactFailures.push('exact USER with ' + selector);
  if (!competing(args)) throw Error('matching USER competes with ' + selector);
  for (const blocker of blockers) {
    surfaceNodes.set(blocker, [prompt]);
    if (existing(args) !== false) throw Error('exact USER on obstructed surface: ' + blocker);
    surfaceNodes.delete(blocker);
  }
  document.readyState = 'loading';
  if (existing(args) !== false) throw Error('exact USER before the document is complete');
  document.readyState = 'complete';
  totalNodes = Array(20001);
  if (existing(args) !== false) throw Error('exact USER in an oversized document');
  totalNodes = [];
  roles = Array(4097).fill(compactTurn);
  if (existing(args) !== false) throw Error('exact USER in an oversized transcript');
  roles = [compactTurn];
  forbidAccountLookup = false;
  args.account_id = 'fixture-account';
  accounts = [node('', {'data-account-id':'another-owner'})];
  if (existing(args) !== false) throw Error('exact USER with the wrong owner marker');
  delete args.account_id;
  accounts = [];
  forbidAccountLookup = true;
  roles = ids = [];
  bubbles = [compactBubble];
  if (existing(args) !== 'EXACT PROJECT BUBBLE WITHOUT REF')
    compactFailures.push('exact bubble without ref with ' + selector);
  bubbles = [];
  args.url = args.canonicalChatUrl = location.href = compactChat.replace(/.$/, '2');
  const otherTurn = candidate('other-user');
  otherTurn.textContent = otherTurn.innerText = 'unrelated turn';
  roles = ids = [otherTurn];
  if (competing(args) !== false) compactFailures.push('noncompeting tab with ' + selector);
  for (const blocker of blockers) {
    surfaceNodes.set(blocker, [prompt]);
    if (competing(args) === false) throw Error('unreadable competing surface: ' + blocker);
    surfaceNodes.delete(blocker);
  }
  document.readyState = 'loading';
  if (competing(args) === false) throw Error('competing transcript not yet readable');
  document.readyState = 'complete';
  totalNodes = Array(20001);
  if (competing(args) === false) throw Error('oversized competing document');
  totalNodes = [];
  performance.timeOrigin++;
  if (competing(args) === false) throw Error('wrong competing document');
  performance.timeOrigin--;
  location.href = compactChat;
  if (competing(args) === false) throw Error('wrong competing route');
  location.href = args.url;
  otherTurn.textContent = otherTurn.innerText = args.text;
  if (!competing(args)) throw Error('matching USER in other tab with ' + selector);
  otherTurn.textContent = otherTurn.innerText = compactLines.join('');
  if (!competing(args)) throw Error('collapsed matching USER in other tab with ' + selector);
  otherTurn.textContent = otherTurn.innerText = '';
  otherTurn.childNodes = compactLines.map(line => inline('P', [textNode(line)]));
  if (!competing(args)) throw Error('reconstructed matching USER in other tab with ' + selector);
  args.url = args.canonicalChatUrl = location.href = compactChat;
  roles = ids = [compactTurn];
  surfaceNodes.delete(selector);
}
if (compactFailures.length) throw Error(compactFailures.join('\n'));

args.text = previousText;
editor.childNodes = [];
args.reservedNewChat = true;
args.canonicalChatUrl = args.projectHome.replace('/project', '/c/ba7f841f-a0b9-4acc-b168-0602e2404e21');
const directChat = args.canonicalChatUrl.replace('/c/', '-ai-commerce/c/');
args.url = location.href = directChat;
surfaceNodes.set('main[aria-busy="true"]', [main]);
roles = [];
ids = [];
editor.textContent = editor.innerText = '';
const userBubble = node(args.text);
userBubble.matches = selector => selector === '[data-user-message-bubble]';
const marker = node(args.text);
marker.tagName = 'SPAN';
marker.parentElement = {tagName:'P'};
totalNodes = [main, marker.parentElement, marker, userBubble];
bubbles = [userBubble];
const withoutRef = 'EXACT PROJECT BUBBLE WITHOUT REF';
if (existing(args) !== withoutRef || !competing(args)) throw Error('visible exact bubble with no role or IDs');
bubbles = [];
if (existing(args) !== false || competing(args)) throw Error('unattributed response alone cannot prove USER');
const roleOnly = candidate(undefined, 'direct-turn-id');
roles = [roleOnly];
ids = roles;
if (existing(args) !== 'direct-turn-id' || !competing(args)) throw Error('exact role-only USER with genuine ID');
roleOnly.hidden = true;
if (existing(args) !== false) throw Error('hidden role-only USER');
roleOnly.hidden = false;
args.priorRefs = ['direct-turn-id'];
if (existing(args) !== false) throw Error('previous role-only reference');
args.priorRefs = [];
for (const ref of [undefined, '', 'malformed/turn', 'localui-' + 'a'.repeat(56)]) {
  roles = [candidate(ref)];
  ids = ref === undefined ? [] : roles;
  if (existing(args) !== false || !competing(args)) throw Error('role-only USER without a genuine ID');
}
roles = [roleOnly];
ids = [roleOnly, node('', {'data-message-id':'direct-turn-id'})];
if (existing(args) !== 'AMBIGUOUS PROJECT TURN') throw Error('role-only USER reference with two owners');
roles = [];
ids = [];
bubbles = [userBubble];
userBubble.hidden = true;
if (existing(args) !== false) throw Error('hidden bubble');
userBubble.hidden = false;
userBubble.textContent = userBubble.innerText = args.text + ' extra';
if (existing(args) !== false) throw Error('partial bubble');
userBubble.textContent = userBubble.innerText = args.text;
bubbles = [userBubble, userBubble];
if (existing(args) !== 'AMBIGUOUS PROJECT TURN') throw Error('duplicate exact bubble');
bubbles = [userBubble];
userBubble.closest = selector => selector.startsWith('form,') ? editor : null;
if (existing(args) !== false) throw Error('composer outside of transcript');
const assistant = node();
userBubble.closest = selector => selector === '[data-message-author-role]' ? assistant : null;
if (existing(args) !== false) throw Error('assistant cannot own a USER bubble');
userBubble.closest = () => null;
const owner = candidate('genuine-project-turn');
userBubble.closest = selector => selector.startsWith('[data-message-id]') ? owner :
  selector === '[data-message-author-role]' ? owner : null;
ids = [owner];
if (existing(args) !== 'genuine-project-turn') throw Error('genuine reference is preferred');
owner.querySelectorAll = selector => selector === '[data-user-message-bubble]' ? [userBubble] : [];
userBubble.parentElement = owner;
roles = [owner];
if (existing(args) !== 'genuine-project-turn') throw Error('wrapper and bubble are the same logical USER turn');
const separateTurn = candidate('separate-user-turn');
roles.push(separateTurn);
ids.push(separateTurn);
if (existing(args) !== 'AMBIGUOUS PROJECT TURN') throw Error('wrapper and a separate exact role-only USER turn');
roles = [];
delete userBubble.parentElement;
userBubble.closest = () => null;
ids = [];
for (const url of [directChat + '?x=1', directChat + '#x', directChat.replace('-ai-commerce', '-other'),
                   directChat.replace('chatgpt.com', 'other.test'), directChat.replace('/g/g-p-', '/g/g-p-other')]) {
  args.url = location.href = url;
  if (existing(args) !== false) throw Error('wrong direct post-Send route');
}
args.url = location.href = args.canonicalChatUrl;
if (existing(args) !== withoutRef) throw Error('canonical exact route');
performance.timeOrigin++;
if (existing(args) !== false) throw Error('wrong reserved document');
"""
    _run_doorbell_dom(program, **{
        "check": doorbell._CHECK, "click": doorbell._CLICK, "prove": doorbell._PROVE,
        "insert": doorbell._INSERT, "ready": doorbell._READY,
        "nativeButton": doorbell._PROJECT_NATIVE_BUTTON, "currentButton": doorbell._PROJECT_NATIVE_BUTTON_CURRENT,
        "nativeStatus": doorbell._PROJECT_NATIVE_READY_STATUS,
        "existing": doorbell._EXISTING_USER_TURN,
        "refs": doorbell._PRE_STAGE_REFS, "agy": doorbell._PROJECT_AGY_ACTION,
        "activation": runner._PROJECT_ACTIVATION_PAGE,
        "manifest": manifest,
        "compact": compact,
        "directProject": selection.page_witness(),
        "aliasAssociation": doorbell._PROJECT_ALIAS_ASSOCIATION, "competing": doorbell._PROJECT_COMPETING_TURN,
        "issueText": doorbell._doorbell_text("github-issue-created-v1:" + "b" * 64,
                                             "trung-via/ai-commerce", send_only=True),
        "args": {**doorbell._ARGS, "url": URL, "documentClock": 100,
                 "text": doorbell._doorbell_text(EVENT, "trung-via/ai-commerce", send_only=True)},
    })


@pytest.mark.parametrize("failure,expected_code,expected_click", [
    ("insert", "INSERT_BLOCKED", 0),
    ("wait_ready", "INSERT_BLOCKED", 0),
    ("click", "SUBMISSION_UNPROVEN", 1),
    ("wait_proof", "SUBMISSION_UNPROVEN", 1),
])
def test_uncertain_submissions_never_claim_confirmed(failure, expected_code, expected_click):
    page = FakePage(fail_step=failure)
    receipt = call(FakeInventory(page))
    assert receipt.delivery_status == "UNKNOWN"
    assert receipt.error_code == expected_code
    assert receipt.chat_delivery_proven is False
    assert page.counts["click"] == expected_click


def test_invalid_event_rejected_without_attaching():
    page = FakePage()
    inv = FakeInventory(page)
    result = call(inv, event="user-controlled-unbounded")
    assert result.delivery_status == "UNSUPPORTED"
    assert result.chat_delivery_proven is False
    assert inv.calls == []


def test_malformed_direct_binding_fails_closed_without_browser_access():
    inv = FakeInventory(FakePage())
    outcome = LocalChromeDoorbellAdapter(allow_submit=True, inventory=inv).send_wake(
        binding=None, message="untrusted", event_id=EVENT,
    )
    assert outcome.delivery_status == "UNSUPPORTED"
    assert outcome.error_code == "CHAT_URL_INVALID"
    assert inv.calls == []


def test_doorbell_payload_uses_real_newlines_not_literal_backslash_n():
    from ai_commerce.remote.cdp_doorbell import _doorbell_text
    payload = _doorbell_text(EVENT, "trung-via/ai-commerce")
    assert payload.splitlines() == [
        "[AI COMMERCE LOCAL CHAT WAKE]",
        "event_id: " + EVENT,
        "repository: trung-via/ai-commerce",
        "fresh_brain_sync_required: true",
    ]
    assert payload.count("\n") == 3
    assert r"\n" not in payload



def test_send_only_9444_one_click_witness_never_requests_brain_or_plugin_work():
    page = FakePage()
    adapter = LocalChromeDoorbellAdapter(
        allow_submit=True, inventory=FakeInventory(page), send_only=True)
    receipt = adapter.send_wake(
        binding=BIND, message="untrusted caller-supplied content", event_id=EVENT)
    assert receipt.delivery_status == "UNKNOWN"  # UI witness, not server ACK
    assert receipt.error_code == "UI_USER_TURN_OBSERVED"
    assert receipt.chat_delivery_proven is False
    assert receipt.brain_continuation_proven is False
    assert page.counts == {"insert": 1, "click": 1, "prove": 2}
    assert page.submitted_text.splitlines() == [
        "[AI COMMERCE LOCAL CHAT WAKE]",
        "event_id: " + EVENT,
        "repository: trung-via/ai-commerce",
        "delivery_scope: send_only",
        "fresh_brain_sync_required: false",
        "automation_followup_requested: false",
    ]
    assert "caller-supplied" not in page.submitted_text
    assert "@AI Commerce" not in page.submitted_text


def test_wh07_one_command_fixed_check_reply_stays_ui_only():
    from ai_commerce.remote.cdp_doorbell import _doorbell_text
    assert _doorbell_text(EVENT, "trung-via/ai-commerce", send_only=True,
                          fixed_check_test=True) == "kiểm tra"
    page = FakePage()
    adapter = LocalChromeDoorbellAdapter(
        allow_submit=True, inventory=FakeInventory(page),
        send_only=True, fixed_check_test=True)
    receipt = adapter.send_wake(binding=BIND, message="untrusted", event_id=EVENT)
    assert receipt.error_code == "UI_USER_TURN_OBSERVED"
    assert receipt.delivery_status == "UNKNOWN"
    assert receipt.chat_delivery_proven is False
    assert receipt.brain_continuation_proven is False
    assert page.submitted_text == "kiểm tra"
    assert page.counts == {"insert": 1, "click": 1, "prove": 2}


@pytest.mark.parametrize("gate", ["DRAFT_PRESENT", "GENERATION_ACTIVE",
                                   "SURFACE_UNPROVEN", "OUTBOUND_ALREADY_PRESENT"])
def test_wh07_fixed_check_never_clicks_unready_ui(gate):
    page = FakePage(gate=gate)
    result = LocalChromeDoorbellAdapter(
        allow_submit=True, send_only=True, fixed_check_test=True,
        inventory=FakeInventory(page)).send_wake(
            binding=BIND, message="", event_id=EVENT)
    assert result.error_code == gate
    assert page.counts["click"] == 0
    assert page.counts["insert"] == 0


def test_wh07_fixed_check_never_replaces_origin_or_consent_gates():
    from ai_commerce.remote.cdp_doorbell import _doorbell_text
    with pytest.raises(ValueError, match="DOORBELL_TEST_SCOPE_INVALID"):
        _doorbell_text(EVENT, "trung-via/ai-commerce", fixed_check_test=True)
    with pytest.raises(ValueError, match="DOORBELL_TEST_SCOPE_INVALID"):
        LocalChromeDoorbellAdapter(fixed_check_test=True)
    with pytest.raises(ValueError, match="DOORBELL_TEST_SCOPE_INVALID"):
        LocalChromeDoorbellAdapter(send_only=True, fixed_check_test="true")
    with pytest.raises(ValueError, match="DOORBELL_TEST_SCOPE_INVALID"):
        LocalChromeDoorbellAdapter(send_only=True, fixed_check_test=True,
                                   repository="other/repository")
    disabled = FakePage()
    inv = FakeInventory(disabled)
    receipt = LocalChromeDoorbellAdapter(
        allow_submit=False, send_only=True, fixed_check_test=True,
        inventory=inv).send_wake(binding=BIND, message="", event_id=EVENT)
    assert receipt.error_code == "CDP_PROBE_DISABLED"
    assert disabled.counts["click"] == 0
    assert inv.calls == []
    wrong = FakePage(OTHER)
    receipt = LocalChromeDoorbellAdapter(
        allow_submit=True, send_only=True, fixed_check_test=True,
        inventory=FakeInventory(wrong)).send_wake(
            binding=BIND, message="", event_id=EVENT)
    assert receipt.error_code == "EXACT_CHAT_TAB_NOT_FOUND"
    assert wrong.counts["click"] == 0
    invalid = FakePage()
    inv2 = FakeInventory(invalid)
    receipt = LocalChromeDoorbellAdapter(
        allow_submit=True, send_only=True, fixed_check_test=True,
        inventory=inv2).send_wake(
            binding=BIND, message="", event_id="not-a-verified-event")
    assert receipt.error_code == "CHAT_URL_INVALID"
    assert invalid.counts["click"] == 0
    assert inv2.calls == []


def test_send_only_rejects_wrong_chat_without_send_or_partial_stage():
    other = FakePage(OTHER)
    inventory = FakeInventory(other)
    receipt = LocalChromeDoorbellAdapter(
        allow_submit=True, inventory=inventory, send_only=True).send_wake(
            binding=BIND, message="", event_id=EVENT)
    assert receipt.error_code == "EXACT_CHAT_TAB_NOT_FOUND"
    assert other.counts == {"insert": 0, "click": 0, "prove": 0}


def test_real_guard_accepts_nested_editor_span_but_rejects_unexpected_text():
    """Exercise the actual production JS guard with DOM-like nodes in Node.js."""
    import json
    import shutil
    import subprocess
    from ai_commerce.remote.cdp_doorbell import _GUARD, _doorbell_text

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js not installed in this Python environment")
    program = r"""
const fs = require('node:fs');
const input=JSON.parse(fs.readFileSync(0,'utf8'));
const args={text:input.text, composer:'unused', send:'unused'};
const getComputedStyle=n=>({visibility:n.hidden?'hidden':'visible'});
const from=code=>new Function('args','box','document','getComputedStyle',
                             input.guard+'; return equivalent(box);');
const check=from(input.guard);
const txt=s=>({nodeType:3,textContent:s});
const span=(s,hidden=false)=>({nodeType:1,tagName:'SPAN',
  childNodes:[txt(s)],hidden,getClientRects:()=>[1]});
const p=s=>({nodeType:1,tagName:'P',childNodes:[span(s)],
  getClientRects:()=>[1]});
const rows=input.text.split('\n');
const box=xs=>({innerText:xs.join('\n'),textContent:xs.join(''),childNodes:xs.map(p)});
const good=box(rows);
if(check(args,good,{},getComputedStyle)!==true) process.exit(21);
const extra=box([...rows,'UNEXPECTED']);
if(check(args,extra,{},getComputedStyle)!==false) process.exit(22);
const missing=box(rows.slice(0,-1));
if(check(args,missing,{},getComputedStyle)!==false) process.exit(23);
const hidden=box(rows); hidden.childNodes[0].childNodes[0].hidden=true;
if(check(args,hidden,{},getComputedStyle)!==false) process.exit(24);
""";
    result = subprocess.run(
        [node, "-e", program],
        input=json.dumps({"guard": _GUARD, "text": _doorbell_text(EVENT, "trung-via/ai-commerce")}),
        # Windows hosted full-suite CI occasionally starts Node slowly under
        # load. Keep a bounded timeout; this guard test is not a latency test.
        text=True, capture_output=True, timeout=45 if __import__("sys").platform == "win32" else 12,
    )
    assert result.returncode == 0, (f"DOM guard JS regression failed (code {result.returncode}); "
                                    f"stderr={result.stderr[:1000]}")




def test_vietnamese_send_button_requires_primary_action_svg_and_form_scope():
    """#177 live DOM: Vietnamese 'Gửi…' button and SVG primary-action icon.

    A translated aria-label alone can describe unrelated controls, so both
    an explicit send-prefix AND the SVG primary-action marker are required.
    """
    from ai_commerce.remote.cdp_doorbell import _SEND, _GUARD, _READY, _CLICK

    assert 'button[aria-label^="Gửi"]:has(svg.icon-primary-action)' in _SEND
    assert 'button[aria-label^="Gửi"]' not in _SEND.split(', ')
    assert 'button[type="submit"][aria-label="Send"]' in _SEND
    assert '[data-testid="send-button"]' in _SEND
    # The CSS selector is used only within the exact composer ancestor form,
    # not against all buttons across the ChatGPT page.
    assert 'form.querySelectorAll(sendSel)' in _GUARD
    assert "form = box.closest('form')" in _GUARD
    assert 'form = forms[0]' in _GUARD
    assert 'document.querySelectorAll(sendSel)' not in _GUARD
    assert 'buttons.length > 1' in _GUARD
    assert 'result.buttons.length === 1' in _READY
    assert 'result.buttons.length !== 1' in _CLICK
    assert "button.click()" in _CLICK



def test_real_guard_localized_send_dom_requires_exact_fresh_event_and_unique_button(monkeypatch):
    """Run the real D4 readiness guard on a bounded, DOM-like Node fixture.

    The fixture models four P rows from the observed Vietnamese ChatGPT editor
    and evaluates the actual production _READY function. Candidate selection
    uses a limited CSS matcher for the explicitly supported _SEND patterns.
    No Chrome instance, real page or click is involved.
    """
    import json
    import shutil
    import subprocess
    import sys
    from unittest.mock import Mock
    from ai_commerce.remote.cdp_doorbell import _READY, _ARGS, _doorbell_text

    # Synthetic IDs only: this regression does not reuse any historical event.
    fresh_event = "ef02-completion-v1:" + "f" * 64
    stale_event = "ef02-completion-v1:" + "e" * 64
    send_wake = Mock(side_effect=AssertionError("production send forbidden"))
    monkeypatch.setattr(LocalChromeDoorbellAdapter, "send_wake", send_wake)
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js not installed")
    program = r"""
const fs=require('node:fs');
const obj=JSON.parse(fs.readFileSync(0,'utf8'));
const input=obj.text;
let clicks=0;
const element=(name)=>({
  nodeType:1, tagName:name, getClientRects:()=>[1],
  getAttribute:()=>null, textContent:'', childNodes:[]
});
const style=()=>({visibility:'visible'});
globalThis.getComputedStyle=style;
globalThis.location={href:obj.args.url};
const live=eval(obj.ready);
function sendMatches(sel,b) {
  // Purpose-built matcher for supported selectors, not a generic CSS parser.
  // Ensures the production selector itself is routed through the form query.
  return sel.split(',').some(raw=>{
    const s=raw.trim();
    if(s==='[data-testid="send-button"]') return b.testid==='send-button';
    if(s==='button[type="submit"][aria-label="Send"]')
      return b.tagName==='BUTTON' && b.type==='submit' && b.label==='Send';
    if(s==='button[aria-label^="Gửi"]:has(svg.icon-primary-action)')
      return b.tagName==='BUTTON' && b.label.startsWith('Gửi') && b.primary;
    throw Error('UNTESTED_SEND_SELECTOR:'+s);
  });
}
function check(o) {
  const rows=(o.text ?? input).split('\n');
  const f=element('FORM');
  f.querySelectorAll=sel => o.outside ? [] :
    o.buttons.filter(b=>sendMatches(sel,b));
  const editor=element('DIV');
  editor.parentElement=f;
  editor.getAttribute=key=>key==='aria-disabled'?'false':null;
  editor.childNodes=rows.map(row=>{
    const p=element('P');
    p.childNodes=[{nodeType:3,textContent:row}];
    return p;
  });
  editor.textContent=rows.join('');
  editor.innerText=rows.join('\n\n');
  if(o.wrongText) editor.childNodes[0].childNodes[0].textContent+='EXTRA';
  const main=element('MAIN');
  globalThis.document={querySelectorAll:(sel)=>{
    if(sel==='main') return [main];
    if(sel===obj.args.composer) return [editor];
    if(sel===obj.args.stop) return o.generation ? [element('BUTTON')] : [];
    return [];
  }};
  return live(obj.args);
}
function button(label,opts={}) {
 return {tagName:'BUTTON',label,type:opts.type||'button',
         click:()=>{clicks++; throw Error('click forbidden in readiness regression');},
         testid:opts.testid||null,primary:opts.primary!==false,
         disabled:opts.disabled||false,
         getClientRects:()=>[1],getAttribute:k=>
           k==='aria-disabled'?(opts.ariaDisabled?'true':null):null};
}
const b=()=>button('Gửi tin nhắn');
// A fully formed draft for another event must not satisfy fresh-event readiness.
if(check({buttons:[b()],text:obj.staleText})!==false) process.exit(30);
if(check({buttons:[b()]})!==true) process.exit(21);
if(check({buttons:[button('Gửi tệp',{primary:false})]})!==false) process.exit(22);
if(check({buttons:[button('Send', {primary:true})]})!==false) process.exit(23);
if(check({buttons:[button('Gửi tin nhắn',{disabled:true})]})!==false) process.exit(24);
if(check({buttons:[button('Gửi tin nhắn',{ariaDisabled:true})]})!==false) process.exit(25);
if(check({buttons:[b(),b()]})!==false) process.exit(26);
if(check({buttons:[b()],outside:true})!==false) process.exit(27);
if(check({buttons:[b()],generation:true})!==false) process.exit(28);
if(check({buttons:[b()],wrongText:true})!==false) process.exit(29);
if(clicks!==0) process.exit(31);
"""
    result = subprocess.run(
        [node, "-e", program],
        input=json.dumps({
            "ready": _READY,
            "args": {**_ARGS, "url": URL, "text": _doorbell_text(fresh_event, "trung-via/ai-commerce")},
            "text": _doorbell_text(fresh_event, "trung-via/ai-commerce"),
            "staleText": _doorbell_text(stale_event, "trung-via/ai-commerce"),
        }),
        text=True, capture_output=True, timeout=45 if sys.platform == "win32" else 12,
    )
    assert result.returncode == 0, (
        f"Localized D4 DOM readiness failed (exit={result.returncode}); "
        f"stderr={result.stderr[:1000]}"
    )
    send_wake.assert_not_called()


def test_dual_plugin_wake_preview_is_non_delivering_and_has_two_at_names():
    from ai_commerce.remote.wake_dual_plugin_preview import build_dual_plugin_wake_preview

    fresh = "ef02-completion-v1:" + "f" * 64  # synthetic; NEVER send
    payload = build_dual_plugin_wake_preview(fresh)
    assert payload.count("@AI Commerce Brain") == 1
    assert payload.count("@AI Commerce Engineering Workflow") == 1
    assert payload.count("event_id: " + fresh) == 1
    assert "repository: trung-via/ai-commerce" in payload
    assert "fresh_brain_sync_required: true" in payload
    assert "NOT SENT" in payload
    assert "separately authorized" in payload
    assert "Brain-native research" in payload
    assert "UNKNOWN event" in payload


@pytest.mark.parametrize("event,repository", [
    ("ef02-completion-v1:" + "g" * 64, "trung-via/ai-commerce"),
    ("ef02-completion-v1:" + "a" * 63, "trung-via/ai-commerce"),
    ("ef02-completion-v1:" + "a" * 64 + "EXTRA", "trung-via/ai-commerce"),
    ("ef02-completion-v1:" + "a" * 64, "other/repo"),
    (None, "trung-via/ai-commerce"),
])
def test_dual_plugin_wake_preview_rejects_untrusted_input(event, repository):
    from ai_commerce.remote.wake_dual_plugin_preview import build_dual_plugin_wake_preview

    with pytest.raises(ValueError, match="DUAL_PLUGIN_PREVIEW_INPUT_INVALID"):
        build_dual_plugin_wake_preview(event, repository)


def _make_dual_route_failure_event(action_statuses):
    from ai_commerce.remote.completion_event import build_completion_event

    actions = []
    for idx, status in enumerate(action_statuses, 1):
        action = {"action_id": f"test_action_{idx}", "attempt_id": f"test_attempt_{idx}", "status": status}
        if status == "CANDIDATE_READY":
            action["candidate_sha"] = "a" * 40
        actions.append(action)
    succeeded = sum(a["status"] == "CANDIDATE_READY" for a in actions)
    report = {
        "kind": "AI_COMMERCE_REMOTE_BATCH_RESULT",
        "version": 1,
        "batch_id": "synthetic_failure_test",
        "source_sha": "f" * 40,
        "status": "COMPLETE" if succeeded == len(actions) else "PARTIAL_OR_FAILED",
        "actions": actions,
        "total": len(actions),
        "succeeded": succeeded,
    }
    return build_completion_event(
        report, repository="trung-via/ai-commerce",
        run_id=123456, run_attempt=1, issue_number=987,
    )


def test_failure_preview_selects_only_engineering_without_brain():
    from ai_commerce.remote.wake_dual_plugin_preview import build_engineering_failure_wake_preview

    event = _make_dual_route_failure_event(["EXECUTOR_FAILED"])
    message = build_engineering_failure_wake_preview(event)
    assert message.count("@AI Commerce Engineering Workflow") == 1
    assert "@AI Commerce Brain" not in message
    assert "failed_action: test_action_1 attempt=test_attempt_1 status=EXECUTOR_FAILED" in message
    assert "fresh_brain_sync_required: false" in message
    assert "run_id: 123456" in message
    assert "issue_number: 987" in message
    assert "PREVIEW — NOT SENT" in message
    assert "explicit authorization" in message


def test_failure_preview_in_mixed_batch_includes_only_nonpass_attempt():
    from ai_commerce.remote.wake_dual_plugin_preview import build_engineering_failure_wake_preview

    event = _make_dual_route_failure_event(["CANDIDATE_READY", "VERIFICATION_FAILED"])
    message = build_engineering_failure_wake_preview(event)
    assert "failed_action: test_action_2 attempt=test_attempt_2 status=VERIFICATION_FAILED" in message
    assert "failed_action: test_action_1" not in message
    assert message.count("@AI Commerce Engineering Workflow") == 1
    assert "@AI Commerce Brain" not in message


def test_failure_preview_rejects_success_only_event():
    from ai_commerce.remote.wake_dual_plugin_preview import build_engineering_failure_wake_preview

    event = _make_dual_route_failure_event(["CANDIDATE_READY"])
    with pytest.raises(ValueError, match="ENGINEERING_FAILURE_PREVIEW_NOT_FAILED"):
        build_engineering_failure_wake_preview(event)


@pytest.mark.parametrize("tamper", ["repo", "event_id", "status", "not_event"])
def test_failure_preview_rejects_forged_or_invalid_events(tamper):
    from ai_commerce.remote.wake_dual_plugin_preview import build_engineering_failure_wake_preview

    event = _make_dual_route_failure_event(["EXECUTION_UNKNOWN"])
    if tamper == "repo":
        event["repository"] = "other/repo"
    elif tamper == "event_id":
        event["event_id"] = "ef02-completion-v1:" + "a" * 64
    elif tamper == "status":
        event["actions"][0]["status"] = "CANDIDATE_READY"
    else:
        event = {"untrusted": True}
    with pytest.raises(ValueError, match="ENGINEERING_FAILURE_PREVIEW_EVENT_INVALID"):
        build_engineering_failure_wake_preview(event)


def test_preload_before_wake_uses_enrolled_route_only(monkeypatch):
    # Synthetic Windows browser: never connects to a real Chrome session.
    from types import SimpleNamespace
    from ai_commerce.remote import cdp_doorbell as d4
    monkeypatch.setattr(d4, "_is_windows", lambda: True)
    existing = FakePage(OTHER)
    created = []
    class NewPage:
        def __init__(self):
            self.url = "about:blank"
        def evaluate(self, script):
            assert "CANDIDATE_READY" in script
            return "CANDIDATE_READY"
        def goto(self, url, **kwargs):
            assert url == URL and kwargs == {
                "wait_until": "domcontentloaded", "timeout": 15000}
            self.url = url
    class Ctx:
        pages = [existing]
        def new_page(self):
            page = NewPage()
            created.append(page)
            self.pages.append(page)
            return page
    ctx = Ctx()
    inv = d4._PlaywrightInventory()
    @contextmanager
    def fake_browser(endpoint):
        # D4 and D5 use the same isolated 9444 endpoint.
        assert endpoint == "http://127.0.0.1:9444"
        yield SimpleNamespace(contexts=[ctx])
    monkeypatch.setattr(inv, "_browser", fake_browser)
    # This preload does not touch a browser or route outside the isolated 9444.
    binding = ResolvedBinding(route_id=BIND.route_id, generation=1,
                              chat_url=URL, cdp_endpoint="http://127.0.0.1:9444")
    assert inv.preload(binding, current_binding=lambda: binding) == "EXACT_CHAT_OPENED"
    assert len(created) == 1 and created[0].url == URL
    assert existing.url == OTHER
    assert inv.preload(binding) == "EXACT_CHAT_PRESENT"  # idempotent reuse
    wrong_port = ResolvedBinding(route_id=BIND.route_id, generation=1,
                                 chat_url=URL, cdp_endpoint="http://127.0.0.1:9222")
    assert inv.preload(wrong_port) == "PRELOAD_ROUTE_INVALID"


def test_preload_rejects_ambiguous_targets_and_contexts(monkeypatch):
    from types import SimpleNamespace
    from ai_commerce.remote import cdp_doorbell as d4
    monkeypatch.setattr(d4, "_is_windows", lambda: True)
    inv = d4._PlaywrightInventory()
    @contextmanager
    def two_targets(_endpoint):
        yield SimpleNamespace(contexts=[
            SimpleNamespace(pages=[FakePage(URL), FakePage(URL)])])
    monkeypatch.setattr(inv, "_browser", two_targets)
    binding = ResolvedBinding(route_id="enrolled", generation=1, chat_url=URL,
                              cdp_endpoint="http://127.0.0.1:9444")
    assert inv.preload(binding) == "PRELOAD_EXACT_CHAT_AMBIGUOUS"
    @contextmanager
    def two_contexts(_endpoint):
        yield SimpleNamespace(contexts=[
            SimpleNamespace(pages=[FakePage(OTHER)]),
            SimpleNamespace(pages=[])])
    monkeypatch.setattr(inv, "_browser", two_contexts)
    assert inv.preload(binding) == "PRELOAD_CONTEXT_AMBIGUOUS"
    assert inv.preload(binding, current_binding=lambda: BIND) == "PRELOAD_ROUTE_CHANGED"


def test_wh05_preload_rejects_wrong_context_even_with_exact_chat(monkeypatch):
    from types import SimpleNamespace
    from ai_commerce.remote import cdp_doorbell as d4
    monkeypatch.setattr(d4, "_is_windows", lambda: True)
    inv = d4._PlaywrightInventory()
    binding = ResolvedBinding(route_id="route-a", generation=1,
                              chat_url=URL, cdp_endpoint="http://127.0.0.1:9444")
    class Safe:
        url = URL
        def evaluate(self, script):
            raise AssertionError("must reject contexts BEFORE inspecting chat")
    @contextmanager
    def multiple_contexts(_endpoint):
        yield SimpleNamespace(contexts=[
            SimpleNamespace(pages=[Safe()]),
            SimpleNamespace(pages=[FakePage(OTHER)])])
    monkeypatch.setattr(inv, "_browser", multiple_contexts)
    assert inv.preload(binding) == "PRELOAD_CONTEXT_AMBIGUOUS"


@pytest.mark.parametrize("surface,expected", [
    ("CANDIDATE_READY", "EXACT_CHAT_PRESENT"),
    ("DRAFT_PRESENT", "PRELOAD_DRAFT_PRESENT"),
    ("SURFACE_UNPROVEN", "PRELOAD_SURFACE_UNPROVEN"),
])
def test_wh05_existing_exact_chat_requires_safe_composer(monkeypatch, surface, expected):
    from types import SimpleNamespace
    from ai_commerce.remote import cdp_doorbell as d4
    monkeypatch.setattr(d4, "_is_windows", lambda: True)
    binding = ResolvedBinding(route_id="route-a", generation=1,
                              chat_url=URL, cdp_endpoint="http://127.0.0.1:9444")
    inv = d4._PlaywrightInventory()
    class OpenChat:
        url = URL
        def evaluate(self, script):
            assert "CANDIDATE_READY" in script
            return surface
    @contextmanager
    def opened(_endpoint):
        yield SimpleNamespace(contexts=[SimpleNamespace(pages=[OpenChat()])])
    monkeypatch.setattr(inv, "_browser", opened)
    assert inv.preload(binding) == expected


@pytest.mark.parametrize("outcome,expected", [
    ("DRAFT_PRESENT", "PRELOAD_DRAFT_PRESENT"),
    ("SURFACE_UNPROVEN", "PRELOAD_SURFACE_UNPROVEN"),
    (RuntimeError("private error"), "PRELOAD_SURFACE_UNPROVEN"),
])
def test_wh05_new_chat_blocks_unsafe_surface_no_retry(monkeypatch, outcome, expected):
    from types import SimpleNamespace
    from ai_commerce.remote import cdp_doorbell as d4
    monkeypatch.setattr(d4, "_is_windows", lambda: True)
    binding = ResolvedBinding(route_id="route-a", generation=1,
                              chat_url=URL, cdp_endpoint="http://127.0.0.1:9444")
    calls = []
    class New:
        url = "about:blank"
        def goto(self, url, **kwargs):
            calls.append("navigate")
            self.url = url
        def evaluate(self, script):
            calls.append("inspect")
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
    class Ctx:
        pages = [FakePage(OTHER)]
        def new_page(self):
            calls.append("new_page")
            return New()
    inv = d4._PlaywrightInventory()
    @contextmanager
    def opened(_endpoint):
        yield SimpleNamespace(contexts=[Ctx()])
    monkeypatch.setattr(inv, "_browser", opened)
    assert inv.preload(binding) == expected
    assert calls == ["new_page", "navigate", "inspect"]


def test_wh05_rechecks_route_generation_after_surface_read(monkeypatch):
    from types import SimpleNamespace
    from ai_commerce.remote import cdp_doorbell as d4
    monkeypatch.setattr(d4, "_is_windows", lambda: True)
    binding = ResolvedBinding(route_id="route-a", generation=1,
                              chat_url=URL, cdp_endpoint="http://127.0.0.1:9444")
    changed = ResolvedBinding(route_id="route-a", generation=2,
                              chat_url=URL, cdp_endpoint="http://127.0.0.1:9444")
    calls = [0]
    class OpenChat:
        url = URL
        def evaluate(self, script):
            assert "CANDIDATE_READY" in script
            calls[0] += 1
            return "CANDIDATE_READY"
    inv = d4._PlaywrightInventory()
    @contextmanager
    def opened(_endpoint):
        yield SimpleNamespace(contexts=[SimpleNamespace(pages=[OpenChat()])])
    monkeypatch.setattr(inv, "_browser", opened)
    origin_checks = [binding, binding, changed]
    assert inv.preload(binding, current_binding=lambda: origin_checks.pop(0)) == "PRELOAD_ROUTE_CHANGED"
    assert calls == [1]


def test_wake_preload_failure_never_stages_or_sends():
    inv = FakeInventory(FakePage())
    inv.preload = lambda binding: "PRELOAD_CDP_UNAVAILABLE"
    result = LocalChromeDoorbellAdapter(
        allow_submit=True, inventory=inv, preload_exact_chat=True).send_wake(
            binding=BIND, message="ignored", event_id=EVENT)
    assert result.error_code == "PRELOAD_CDP_UNAVAILABLE"
    assert result.delivery_status == "UNSUPPORTED"
    assert inv.calls == []


OBSERVER_MARKER = "wh03." + "1" * 64
OBSERVER_DIGEST = hashlib.sha256(OBSERVER_MARKER.encode("ascii")).hexdigest()
ORIGIN_A = PrivateOriginSnapshot(
    route_id="route-A", generation=1, chat_url=URL,
    cdp_endpoint="http://127.0.0.1:9444",
    profile_id="profile-A", account_id="account-A",
    session_id="session-A", login_id="login-A",
)
EMISSION_A = RendezvousEmission(
    request_id="req-1",
    marker=OBSERVER_MARKER,
    marker_digest=OBSERVER_DIGEST,
    origin=ORIGIN_A,
)


class FakeObserverPage:
    def __init__(self, url=URL, *, gate="READY", markers=None, fail_step=None,
                 profile_id="profile-A", account_id="account-A"):
        self.url = url
        self.gate = gate
        self.markers = list(markers or [])  # list of (marker, message_id)
        self.fail_step = fail_step
        self.profile_id = profile_id
        self.account_id = account_id
        self.mutations = []
        self.untrusted_marker_copies = 0

    def set_default_timeout(self, n):
        assert n == 3000

    def goto(self, *args, **kwargs):
        self.mutations.append("goto")
        raise AssertionError("mutation forbidden: goto called on observer page")

    def click(self, *args, **kwargs):
        self.mutations.append("click")
        raise AssertionError("mutation forbidden: click called on observer page")

    def fill(self, *args, **kwargs):
        self.mutations.append("fill")
        raise AssertionError("mutation forbidden: fill called on observer page")

    def type(self, *args, **kwargs):
        self.mutations.append("type")
        raise AssertionError("mutation forbidden: type called on observer page")

    def evaluate(self, script, args):
        if self.fail_step == "disconnect":
            raise OSError("synthetic CDP disconnect")
        if self.fail_step == "timeout":
            raise TimeoutError("synthetic page timeout")
        if "_SEARCH_MARKER" in script or "document.querySelectorAll('*')" in script or "marker" in script:
            marker = args["marker"]
            matches = [{"message_id": mid} for m, mid in self.markers if m == marker]
            untrusted = getattr(self, "untrusted_marker_copies", 0)
            total = len(matches) + untrusted
            ambiguous = total > 1
            return {"matches": matches, "total": total, "ambiguous": ambiguous}
        if "location.href.replace" in script:
            if self.fail_step == "inspect_fail":
                return "SURFACE_UNPROVEN"
            if self.profile_id is None:
                return "PROFILE_UNPROVEN"
            if args.get("profile_id") and self.profile_id != args["profile_id"]:
                return "PROFILE_MISMATCH"
            if self.account_id is None:
                return "ACCOUNT_UNPROVEN"
            if args.get("account_id") and self.account_id != args["account_id"]:
                return "ACCOUNT_MISMATCH"
            return self.gate
        raise AssertionError("unexpected script evaluated on observer page")


class FakeObserverInventory:
    def __init__(self, *pages, contexts=None):
        self._pages = list(pages)
        self._contexts = contexts
        self.calls = []

    @contextmanager
    def pages(self, endpoint):
        self.calls.append(endpoint)
        yield self._pages

    @contextmanager
    def contexts(self, endpoint):
        self.calls.append(endpoint)
        if self._contexts is not None:
            yield self._contexts
        else:
            yield [SimpleNamespace(pages=self._pages)]


def test_observer_positive_unique_marker_and_reprove():
    page = FakeObserverPage(URL, markers=[(OBSERVER_MARKER, "turn-1")])
    obs = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    snapshot = obs.capture_origin(request_id="req-1", binding=BIND)
    assert snapshot == ORIGIN_A

    observation = obs.search_and_reprove(EMISSION_A, nonce="n" * 32)
    assert observation.request_id == "req-1"
    assert observation.marker_digest == OBSERVER_DIGEST
    assert observation.nonce == "n" * 32
    assert len(observation.hits) == 1
    assert observation.hits[0].marker == OBSERVER_MARKER
    assert observation.hits[0].origin == ORIGIN_A
    assert observation.hits[0].message_id == "turn-1"
    assert observation.opened_origin == ORIGIN_A


def test_observer_closed_chat_unproven_coverage():
    page = FakeObserverPage(URL, markers=[(OBSERVER_MARKER, "turn-1")])
    # Enrolled domain has 2 chats, but only 1 is open in browser (closed Chat B)
    obs = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page), enrolled_origin=ORIGIN_A, enrolled_chats=(URL, OTHER)
    )
    obs.capture_origin(request_id="req-1", binding=BIND)
    with pytest.raises(OriginError, match="SEARCH_COVERAGE_UNPROVEN"):
        obs.search_and_reprove(EMISSION_A, nonce="n" * 32)


def test_observer_partial_search_domain_unproven():
    page = FakeObserverPage(URL, markers=[(OBSERVER_MARKER, "turn-1")])
    scope_witness = lambda urls, orig: len(urls) >= 2 and OTHER in urls
    obs = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page), enrolled_origin=ORIGIN_A, scope_witness=scope_witness
    )
    obs.capture_origin(request_id="req-1", binding=BIND)
    with pytest.raises(OriginError, match="SEARCH_COVERAGE_UNPROVEN"):
        obs.search_and_reprove(EMISSION_A, nonce="n" * 32)


def test_observer_missing_profile_account_attributes_fails_closed():
    page_no_prof = FakeObserverPage(URL, profile_id=None)
    obs1 = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page_no_prof), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    with pytest.raises(OriginError, match="PROFILE_UNPROVEN"):
        obs1.capture_origin(request_id="req-1", binding=BIND)

    page_no_acc = FakeObserverPage(URL, account_id=None)
    obs2 = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page_no_acc), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    with pytest.raises(OriginError, match="ACCOUNT_UNPROVEN"):
        obs2.capture_origin(request_id="req-1", binding=BIND)


def test_observer_tampered_identity_fails_closed():
    page_tampered = FakeObserverPage(URL, profile_id="tampered-profile")
    obs_t = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page_tampered), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    with pytest.raises(OriginError, match="PROFILE_MISMATCH"):
        obs_t.capture_origin(request_id="req-1", binding=BIND)

    obs_self = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page_tampered), profile_id="profile-A"
    )
    with pytest.raises(OriginError, match="UNVERIFIED_ORIGIN"):
        obs_self.capture_origin(request_id="req-1", binding=BIND)


def test_observer_stale_generation_and_wrong_route():
    page = FakeObserverPage(URL)
    obs = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    stale_bind = replace(BIND, generation=2)
    with pytest.raises(OriginError, match="RENDEZVOUS_ORIGIN_INVALID"):
        obs.capture_origin(request_id="req-1", binding=stale_bind)

    wrong_route = replace(BIND, route_id="other-route")
    with pytest.raises(OriginError, match="RENDEZVOUS_ORIGIN_INVALID"):
        obs.capture_origin(request_id="req-1", binding=wrong_route)


def test_observer_prior_capture_binding_required():
    page = FakeObserverPage(URL, markers=[(OBSERVER_MARKER, "turn-1")])
    obs = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    # Search without prior capture_origin for request_id
    with pytest.raises(OriginError, match="RENDEZVOUS_ORIGIN_MISMATCH"):
        obs.search_and_reprove(EMISSION_A, nonce="n" * 32)


def test_observer_nonce_replay_fails_closed():
    page = FakeObserverPage(URL, markers=[(OBSERVER_MARKER, "turn-1")])
    obs = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    obs.capture_origin(request_id="req-1", binding=BIND)
    obs.search_and_reprove(EMISSION_A, nonce="a" * 32)
    with pytest.raises(OriginError, match="RENDEZVOUS_REPLAY"):
        obs.search_and_reprove(EMISSION_A, nonce="a" * 32)


def test_observer_disconnect_and_timeout_failures():
    page_disc = FakeObserverPage(URL, fail_step="disconnect")
    obs1 = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page_disc), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    with pytest.raises(OriginError, match="SEARCH_COVERAGE_UNPROVEN"):
        obs1.capture_origin(request_id="req-1", binding=BIND)

    page_timeout = FakeObserverPage(URL, markers=[(OBSERVER_MARKER, "turn-1")])
    obs2 = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page_timeout), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    obs2.capture_origin(request_id="req-1", binding=BIND)
    page_timeout.fail_step = "timeout"
    with pytest.raises(OriginError, match="SEARCH_COVERAGE_UNPROVEN"):
        obs2.search_and_reprove(EMISSION_A, nonce="b" * 32)


def test_observer_zero_hits_and_two_user_hits():
    page_0 = FakeObserverPage(URL, markers=[])
    obs_0 = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page_0), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    obs_0.capture_origin(request_id="req-1", binding=BIND)
    obs_res0 = obs_0.search_and_reprove(EMISSION_A, nonce="c" * 32)
    assert len(obs_res0.hits) == 0

    page_2 = FakeObserverPage(URL, markers=[(OBSERVER_MARKER, "turn-1"), (OBSERVER_MARKER, "turn-2")])
    obs_2 = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page_2), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    obs_2.capture_origin(request_id="req-1", binding=BIND)
    with pytest.raises(OriginError, match="RENDEZVOUS_SEARCH_NOT_UNIQUE"):
        obs_2.search_and_reprove(EMISSION_A, nonce="d" * 32)


def test_observer_duplicate_untrusted_marker_copies_fail_closed():
    page_untrusted = FakeObserverPage(URL, markers=[(OBSERVER_MARKER, "turn-1")])
    page_untrusted.untrusted_marker_copies = 1
    obs = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page_untrusted), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    obs.capture_origin(request_id="req-1", binding=BIND)
    with pytest.raises(OriginError, match="RENDEZVOUS_SEARCH_NOT_UNIQUE"):
        obs.search_and_reprove(EMISSION_A, nonce="e" * 32)


def test_observer_native_attestation_fails_closed():
    page = FakeObserverPage(URL, markers=[(OBSERVER_MARKER, "turn-1")])
    obs = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,),
        native_authority=True
    )
    obs.capture_origin(request_id="req-1", binding=BIND)
    with pytest.raises(OriginError, match="SEARCH_COVERAGE_UNPROVEN"):
        obs.search_and_reprove(EMISSION_A, nonce="f" * 32)


def test_observer_typed_search_domain_witness_incomplete_fails_closed():
    from ai_commerce.remote.trusted_origin import CompleteSearchDomainWitness

    class IncompleteSearchWitness:
        def is_search_scope_complete(self, *, origin, observed_urls, nonce):
            return False  # Closed or unloaded chats in account were not searched

    page = FakeObserverPage(URL, markers=[(OBSERVER_MARKER, "turn-1")])
    obs = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page), enrolled_origin=ORIGIN_A,
        scope_witness=IncompleteSearchWitness()
    )
    obs.capture_origin(request_id="req-1", binding=BIND)
    with pytest.raises(OriginError, match="SEARCH_COVERAGE_UNPROVEN"):
        obs.search_and_reprove(EMISSION_A, nonce="w" * 32)


def test_observer_native_evidence_consumer_with_g3_status_only_fails_closed():
    from ai_commerce.remote.trusted_origin import (
        NativeOriginEvidence, VerifiedNativeOriginEvidenceConsumer,
    )

    consumer = VerifiedNativeOriginEvidenceConsumer(expected_source_sha="a" * 64)
    # Evidence has valid G3 OS identity, but no complete search domain witness
    evidence = NativeOriginEvidence(
        source_sha="a" * 64,
        route_id=BIND.route_id,
        generation=BIND.generation,
        nonce="test-nonce" + "0" * 22,
        service_sid="S-1-5-80-1234567890",
        client_sid="S-1-5-21-123-456-789-1001",
        session_id=1,
        logon_id="0000000000012345",
        desktop=r"WinSta0\Default",
        cdp_endpoint="http://127.0.0.1:9444",
        profile_id="testProfileId",
        account_id="testAccountId",
        issued_ms=1000000,
        expires_ms=1060000,
        search_witness=None,
    )
    eval_res = consumer.evaluate_evidence(
        evidence,
        expected_route_id=BIND.route_id,
        expected_generation=BIND.generation,
        expected_nonce="test-nonce" + "0" * 22,
        now_ms=1001000,
    )
    assert eval_res.status == "HOLD"
    assert eval_res.code == "SEARCH_COVERAGE_UNPROVEN"
    assert eval_res.live_authority is False
    assert eval_res.partial_status is not None
    assert eval_res.partial_status["os_identity"] == "UNVERIFIED"
    assert eval_res.partial_status["status_scope"] == "SOURCE_ONLY_ADVISORY"
    for private in ("S-1-5-80-1234567890", "S-1-5-21-123-456-789-1001", "0000000000012345", "testAccountId"):
        assert private not in str(eval_res.partial_status)
    assert "CHATGPT_ACCOUNT_SESSION_AUTHORITY" in eval_res.missing_owners
    assert "COMPLETE_SEARCH_DOMAIN_WITNESS" in eval_res.missing_owners
    assert consumer.is_complete_origin_attested() is False


def test_observer_strict_no_side_effects():
    page = FakeObserverPage(URL, markers=[(OBSERVER_MARKER, "turn-1")])
    obs = LocalChromeObserverAdapter(
        inventory=FakeObserverInventory(page), enrolled_origin=ORIGIN_A, enrolled_chats=(URL,)
    )
    obs.capture_origin(request_id="req-1", binding=BIND)
    obs.search_and_reprove(EMISSION_A, nonce="side-effect-free" + "0" * 16)
    assert page.mutations == []


def test_observer_privacy_and_redaction():
    obs = LocalChromeObserverAdapter(enrolled_origin=ORIGIN_A)
    assert repr(obs) == "LocalChromeObserverAdapter(<private>)"


def test_observer_search_marker_dom_semantics_in_node():
    import json
    import shutil
    import subprocess
    import sys

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js not installed")

    program = r"""
const fs = require('node:fs');
const obj = JSON.parse(fs.readFileSync(0, 'utf8'));
const marker = obj.marker;
const search = eval(obj.code);

const element = (tag, attrs={}, text='', parent=null) => {
  const el = {
    nodeType: 1, tagName: tag,
    attrs: { ...attrs },
    getAttribute: k => el.attrs[k] ?? null,
    hasAttribute: k => k in el.attrs,
    setAttribute: (k, v) => { throw Error('Mutation forbidden: setAttribute'); },
    removeAttribute: (k) => { throw Error('Mutation forbidden: removeAttribute'); },
    parent,
    closest: function(sel) {
      const selectors = sel.split(',').map(s => s.trim());
      for (const s of selectors) {
        if (s.startsWith('[') && s.endsWith(']')) {
          const inner = s.slice(1, -1);
          if (inner.includes('=')) {
            const [k, val] = inner.split('=');
            const cleanVal = val.replace(/[\"']/g, '');
            if (this.getAttribute(k) === cleanVal) return this;
          } else {
            if (this.hasAttribute(inner)) return this;
          }
        } else if (this.tagName.toLowerCase() === s.toLowerCase()) {
          return this;
        }
      }
      return this.parent ? this.parent.closest(sel) : null;
    },
    textContent: text,
    children: [],
    childNodes: [],
    getClientRects: () => [1]
  };
  return el;
};

const freezeTree = (el) => {
  Object.freeze(el.attrs);
  Object.freeze(el.children);
  Object.freeze(el.childNodes);
  Object.freeze(el);
  return el;
};

globalThis.getComputedStyle = () => ({ visibility: 'visible', display: 'block' });

// 1. Positive: exact match in user message container with data-message-id
const userMsg = element('DIV', { 'data-message-author-role': 'user', 'data-message-id': 'turn-1' }, marker);
const p = element('P', {}, marker, userMsg);
userMsg.children = [p];
userMsg.childNodes = [p];
freezeTree(userMsg);
freezeTree(p);
globalThis.document = { querySelectorAll: () => [userMsg, p] };
let res = search({ marker });
if (res.matches.length !== 1 || res.matches[0].message_id !== 'turn-1' || res.total !== 1 || res.ambiguous !== false) process.exit(1);

// 1b. Positive: exact match in user message container with data-turn-id
const userMsgTurn = element('DIV', { 'data-message-author-role': 'user', 'data-turn-id': 'turn-2' }, marker);
const pTurn = element('P', {}, marker, userMsgTurn);
userMsgTurn.children = [pTurn];
userMsgTurn.childNodes = [pTurn];
freezeTree(userMsgTurn);
freezeTree(pTurn);
globalThis.document = { querySelectorAll: () => [userMsgTurn, pTurn] };
res = search({ marker });
if (res.matches.length !== 1 || res.matches[0].message_id !== 'turn-2' || res.total !== 1 || res.ambiguous !== false) process.exit(2);

// 2. Substring match rejected
const subMsg = element('DIV', { 'data-message-author-role': 'user', 'data-message-id': 'turn-1' }, 'prefix ' + marker + ' suffix');
freezeTree(subMsg);
document.querySelectorAll = () => [subMsg];
res = search({ marker });
if (res.matches.length !== 0 || res.total !== 0) process.exit(3);

// 3. Assistant message rejected
const asstMsg = element('DIV', { 'data-message-author-role': 'assistant', 'data-message-id': 'turn-1' }, marker);
const asstP = element('P', {}, marker, asstMsg);
asstMsg.children = [asstP];
asstMsg.childNodes = [asstP];
freezeTree(asstMsg);
freezeTree(asstP);
document.querySelectorAll = () => [asstMsg, asstP];
res = search({ marker });
if (res.matches.length !== 0 || res.total !== 1) process.exit(4);

// 4. Draft / Editor rejected
const form = element('FORM', {}, marker);
const editor = element('DIV', { 'contenteditable': 'true' }, marker, form);
form.children = [editor];
form.childNodes = [editor];
freezeTree(form);
freezeTree(editor);
document.querySelectorAll = () => [form, editor];
res = search({ marker });
if (res.matches.length !== 0 || res.total !== 1) process.exit(5);

// 5. Non-user widget (button / toolbar / nav) rejected
const btn = element('BUTTON', {}, marker);
freezeTree(btn);
document.querySelectorAll = () => [btn];
res = search({ marker });
if (res.matches.length !== 0 || res.total !== 1) process.exit(6);

const nav = element('NAV', {}, marker);
freezeTree(nav);
document.querySelectorAll = () => [nav];
res = search({ marker });
if (res.matches.length !== 0 || res.total !== 1) process.exit(7);

// 6. Missing message author rejected
const divNoAuthor = element('DIV', { 'data-message-id': 'turn-1' }, marker);
freezeTree(divNoAuthor);
document.querySelectorAll = () => [divNoAuthor];
res = search({ marker });
if (res.matches.length !== 0 || res.total !== 1) process.exit(8);

// 7. Generic HTML id without data-message-id / data-turn-id rejected
const genericIdMsg = element('DIV', { 'data-message-author-role': 'user', 'id': 'generic-turn-id' }, marker);
freezeTree(genericIdMsg);
document.querySelectorAll = () => [genericIdMsg];
res = search({ marker });
if (res.matches.length !== 0 || res.total !== 1) process.exit(9);

// 8. Hidden element rejected
const hidden = element('DIV', { 'data-message-author-role': 'user', 'data-message-id': 'turn-1' }, marker);
freezeTree(hidden);
globalThis.getComputedStyle = () => ({ visibility: 'hidden' });
document.querySelectorAll = () => [hidden];
res = search({ marker });
if (res.matches.length !== 0 || res.total !== 0) process.exit(10);
globalThis.getComputedStyle = () => ({ visibility: 'visible', display: 'block' });

// 9. Duplicate marker: two true user messages
const u1 = element('DIV', { 'data-message-author-role': 'user', 'data-message-id': 'turn-1' }, marker);
const u2 = element('DIV', { 'data-message-author-role': 'user', 'data-message-id': 'turn-2' }, marker);
freezeTree(u1);
freezeTree(u2);
document.querySelectorAll = () => [u1, u2];
res = search({ marker });
if (res.matches.length !== 2 || res.total !== 2 || res.ambiguous !== true) process.exit(11);

// 10. Non-user copy / duplicate marker: one user message + one copy in assistant
// Must count copied marker as ambiguity without fabricating fake message IDs
const uA = element('DIV', { 'data-message-author-role': 'user', 'data-message-id': 'turn-1' }, marker);
const ast = element('DIV', { 'data-message-author-role': 'assistant', 'data-message-id': 'turn-asst' }, marker);
freezeTree(uA);
freezeTree(ast);
document.querySelectorAll = () => [uA, ast];
res = search({ marker });
if (res.total !== 2 || res.ambiguous !== true || res.matches.length !== 1 || res.matches[0].message_id !== 'turn-1') process.exit(12);
"""
    result = subprocess.run(
        [node, "-e", program],
        input=json.dumps({"code": _SEARCH_MARKER, "marker": OBSERVER_MARKER}),
        text=True, capture_output=True, timeout=45 if sys.platform == "win32" else 12,
    )
    assert result.returncode == 0, f"Node DOM search failed (exit={result.returncode}); stderr={result.stderr}"



# WH03 candidate presence is intentionally weaker than authenticated origin.
# All tests are pure fakes and never access Chrome/ChatGPT.
class ProbePage:
    def __init__(self, url=URL, result="CANDIDATE_READY", *, raises=False):
        self.url, self.result, self.raises = url, result, raises
        self.evaluations = 0
        self.mutations = 0

    def evaluate(self, script):
        self.evaluations += 1
        assert "document.querySelectorAll" in script
        assert "innerText" not in script and "localStorage" not in script
        assert "document.cookie" not in script and "fetch(" not in script
        assert "button.click" not in script and ".goto(" not in script
        if self.raises:
            raise RuntimeError("PRIVATE-URL-AND-TOKEN-MUST-NOT-LEAK")
        return self.result

    def click(self, *args, **kwargs):
        self.mutations += 1
        raise AssertionError("read-only operator must never mutate a page")

    goto = reload = go_back = go_forward = bring_to_front = click
    fill = press = type = submit = close = click


class ProbeContexts:
    def __init__(self, *contexts):
        self._contexts = contexts
        self.calls = []
        self.mutations = 0

    def new_page(self, *args, **kwargs):
        self.mutations += 1
        raise AssertionError("read-only operator must never open a page")

    @contextmanager
    def contexts(self, endpoint):
        assert endpoint == "http://127.0.0.1:9444"
        self.calls.append(endpoint)
        yield [SimpleNamespace(pages=list(pages), new_page=self.new_page)
               for pages in self._contexts]


def test_wh03_chat_a_candidate_read_only_positive(monkeypatch):
    from ai_commerce.remote import cdp_doorbell as d
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    p = ProbePage()
    another_tab = ProbePage("https://example.com/private", raises=True)
    inv = ProbeContexts((p, another_tab))
    result = d.probe_chat_a_candidate(inventory=inv)
    assert result == "CHAT_A_CANDIDATE_PRESENT_UNATTESTED"
    assert inv.calls == ["http://127.0.0.1:9444"]
    assert p.evaluations == 1 and another_tab.evaluations == 0
    assert p.mutations == another_tab.mutations == 0
    assert "ORIGIN_ATTESTED" not in result


@pytest.mark.parametrize("case,expected", [
    ("absent", "CHAT_A_CANDIDATE_NOT_FOUND"),
    ("duplicate", "MULTIPLE_CHAT_CANDIDATES"),
    ("two_contexts", "CONTEXT_UNPROVEN"),
    ("no_contexts", "CONTEXT_UNPROVEN"),
    ("many_tabs", "CONTEXT_UNPROVEN"),
    ("login", "SURFACE_UNPROVEN"),
    ("draft", "DRAFT_PRESENT"),
    ("unrecognized", "SURFACE_UNPROVEN"),
    ("exception", "CDP_READ_UNAVAILABLE"),
    ("untrusted_url", "CHAT_A_CANDIDATE_NOT_FOUND"),
])
def test_wh03_candidate_negative_cases(monkeypatch, case, expected):
    from ai_commerce.remote import cdp_doorbell as d
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    p = ProbePage()
    if case == "absent":
        inv = ProbeContexts((ProbePage("https://example.com"),))
    elif case == "duplicate":
        inv = ProbeContexts((p, ProbePage(OTHER)))
    elif case == "two_contexts":
        inv = ProbeContexts((p,), (ProbePage("https://example.com"),))
    elif case == "no_contexts":
        inv = ProbeContexts()
    elif case == "many_tabs":
        inv = ProbeContexts(tuple([p] + [ProbePage("https://example.com")] * 32))
    else:
        if case == "login":
            p.result = "SURFACE_UNPROVEN"
        if case == "draft":
            p.result = "DRAFT_PRESENT"
        if case == "unrecognized":
            p.result = {"attested": True}  # forged script payload, no status elevation
        if case == "exception":
            p.raises = True
        if case == "untrusted_url":
            p.url = "https://evil.example/c/00000000-0000-0000-0000-000000000001"
        inv = ProbeContexts((p,))
    assert d.probe_chat_a_candidate(inventory=inv) == expected


def test_wh03_read_requires_exact_cdp_ipv4_and_windows(monkeypatch):
    from ai_commerce.remote import cdp_doorbell as d
    inv = ProbeContexts((ProbePage(),))
    monkeypatch.setattr(d, "_is_windows", lambda: False)
    assert d.probe_chat_a_candidate(inventory=inv) == "NATIVE_DESKTOP_UNPROVEN"
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    for url in ("http://localhost:9444", "http://127.0.0.1:9333",
                "http://0.0.0.0:9444", "http://127.0.0.1:9444/?x=1"):
        assert d.probe_chat_a_candidate(endpoint=url, inventory=inv) == "NATIVE_DESKTOP_UNPROVEN"
    assert inv.calls == []


def test_wh03_candidate_enums_cannot_be_native_signature_or_send():
    from ai_commerce.remote import cdp_doorbell as d
    assert "ORIGIN_ATTESTED" not in d.probe_chat_a_candidate.__doc__
    assert "read-only" not in str(d.probe_chat_a_candidate)  # no leaking URL
    assert "browser.close()" not in d._CHAT_A_READ_ONLY_SURFACE
    assert "new_page" not in d._CHAT_A_READ_ONLY_SURFACE


class TestRegistrationPage(ProbePage):
    def __init__(self, *, surface="CANDIDATE_READY", signal="TEST_SIGNAL_PRESENT_UNATTESTED",
                 url=URL, raises=False):
        super().__init__(url=url, raises=raises)
        self.surface, self.signal = surface, signal

    def evaluate(self, script):
        self.evaluations += 1
        assert "button.click()" not in script and "document.cookie" not in script
        assert "fetch(" not in script and "localStorage" not in script
        assert "new_page" not in script and ".goto(" not in script
        if self.raises:
            raise RuntimeError("private profile/CHAT-URL must not leak")
        if "WAKEHUB_TEST_REGISTER_V1" in script:
            return self.signal
        return self.surface


def test_wh03_test_registration_signal_valid_candidate_only(monkeypatch):
    from ai_commerce.remote import cdp_doorbell as d
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    p, unrelated = TestRegistrationPage(), TestRegistrationPage(
        url="https://example.com", raises=True)
    inv = ProbeContexts((p, unrelated))
    assert d.probe_wh03_test_registration_signal(inventory=inv) == \
        "TEST_SIGNAL_PRESENT_UNATTESTED"
    assert p.evaluations == 2 and unrelated.evaluations == 0
    assert p.mutations == unrelated.mutations == 0
    assert "ORIGIN_ATTESTED" not in d.probe_wh03_test_registration_signal(inventory=inv)
    assert inv.calls == ["http://127.0.0.1:9444"] * 2


@pytest.mark.parametrize("case,expected", [
    ("absent", "TEST_SIGNAL_NOT_FOUND"),
    ("duplicate", "TEST_SIGNAL_AMBIGUOUS"),
    ("invalid", "TEST_SIGNAL_SCOPE_UNPROVEN"),
    ("surface", "SURFACE_UNPROVEN"),
    ("draft", "DRAFT_PRESENT"),
    ("exception", "CDP_READ_UNAVAILABLE"),
    ("no_contexts", "CONTEXT_UNPROVEN"),
    ("two_contexts", "CONTEXT_UNPROVEN"),
    ("many_tabs", "CONTEXT_UNPROVEN"),
    ("other_chat", "MULTIPLE_CHAT_CANDIDATES"),
    ("no_chat", "CHAT_A_CANDIDATE_NOT_FOUND"),
])
def test_wh03_test_signal_fail_closed_cases(monkeypatch, case, expected):
    from ai_commerce.remote import cdp_doorbell as d
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    p = TestRegistrationPage()
    if case == "absent": p.signal = "TEST_SIGNAL_NOT_FOUND"
    if case == "duplicate": p.signal = "TEST_SIGNAL_AMBIGUOUS"
    if case == "invalid": p.signal = {"status": "ORIGIN_ATTESTED"}
    if case == "surface": p.surface = "SURFACE_UNPROVEN"
    if case == "draft": p.surface = "DRAFT_PRESENT"
    if case == "exception": p.raises = True
    if case == "no_contexts": inv = ProbeContexts()
    elif case == "two_contexts": inv = ProbeContexts((p,), (TestRegistrationPage(url=OTHER),))
    elif case == "many_tabs": inv = ProbeContexts(tuple([p] + [
        TestRegistrationPage(url="https://example.com")] * 32))
    elif case == "other_chat": inv = ProbeContexts((p, TestRegistrationPage(url=OTHER)))
    elif case == "no_chat": inv = ProbeContexts((TestRegistrationPage(url="https://example.com"),))
    else: inv = ProbeContexts((p,))
    assert d.probe_wh03_test_registration_signal(inventory=inv) == expected


def test_wh03_test_signal_cannot_choose_endpoint_or_register_without_windows(monkeypatch):
    from ai_commerce.remote import cdp_doorbell as d
    inv = ProbeContexts((TestRegistrationPage(),))
    monkeypatch.setattr(d, "_is_windows", lambda: False)
    assert d.probe_wh03_test_registration_signal(inventory=inv) == "NATIVE_DESKTOP_UNPROVEN"
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    for endpoint in ("http://127.0.0.1:9333", "http://localhost:9444",
                     "http://0.0.0.0:9444", "http://127.0.0.1:9444/abc"):
        assert d.probe_wh03_test_registration_signal(
            endpoint=endpoint, inventory=inv) == "NATIVE_DESKTOP_UNPROVEN"
    assert inv.calls == []


def test_wh03_test_signal_source_is_not_a_registration_or_send_grant():
    from ai_commerce.remote import cdp_doorbell as d
    src = d._WH03_TEST_SIGNAL_DOM
    assert "WAKEHUB_TEST_REGISTER_V1" in src
    assert "data-message-author-role" in src
    assert "button.click" not in src and "localStorage" not in src
    assert "fetch(" not in src and "document.cookie" not in src
    assert "origin_attested" not in src and "new_page" not in src


def test_wh03_test_registration_signal_real_js_dom_cases():
    """Production page script, not just Python fake returns: exact user-role only."""
    import json
    import shutil
    import subprocess
    from ai_commerce.remote.cdp_doorbell import _WH03_TEST_SIGNAL_DOM

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")
    program = r"""
const fs=require('node:fs');
const script=JSON.parse(fs.readFileSync(0,'utf8'));
const marker='WAKEHUB_TEST_REGISTER_V1:'+('a'.repeat(64));
const style=el=>({visibility:el.hidden?'hidden':'visible',display:'block'});
const el=(text,role,id,hidden=false)=>{
  const parent={nodeType:1,textContent:text,hidden,children:[],
    getClientRects:()=>[1],
    getAttribute:k=>k==='data-message-id'?id:null,
    closest:sel=>{
      if(sel==='[data-message-id],[data-turn-id]')return parent;
      return null;
    }};
  const leaf={nodeType:1,textContent:text,hidden,children:[],
    getClientRects:()=>[1],
    closest:sel=>{
      if(sel.includes('form,nav,header'))return null;
      if(sel.includes('[data-message-author-role="assistant"]'))
        return role==='assistant'?parent:null;
      if(sel.includes('[data-message-author-role="user"]'))
        return role==='user'?parent:null;
      return null;
    }};
  parent.children=[leaf];
  return [parent,leaf];
};
const probe=nodes=>new Function('document','getComputedStyle',
  'return ('+script+')();')({querySelectorAll:()=>nodes},style);
const good=el(marker,'user','msg_1');
const copy=el(marker,'assistant','msg_2');
const second=el(marker,'user','msg_3');
const wrong=el(marker.toUpperCase(),'user','msg_4');
const partial=el('prefix '+marker,'user','msg_5');
const invalidId=el(marker,'user','bad id');
const hidden=el(marker,'user','msg_6',true);
if(probe(good)!=='TEST_SIGNAL_PRESENT_UNATTESTED')process.exit(11);
if(probe([])!=='TEST_SIGNAL_NOT_FOUND')process.exit(12);
if(probe([...good,...copy])!=='TEST_SIGNAL_AMBIGUOUS')process.exit(13);
if(probe([...good,...second])!=='TEST_SIGNAL_AMBIGUOUS')process.exit(14);
if(probe(copy)!=='TEST_SIGNAL_AMBIGUOUS')process.exit(15);
if(probe(wrong)!=='TEST_SIGNAL_NOT_FOUND')process.exit(16);
if(probe(partial)!=='TEST_SIGNAL_NOT_FOUND')process.exit(17);
if(probe(invalidId)!=='TEST_SIGNAL_AMBIGUOUS')process.exit(18);
if(probe(hidden)!=='TEST_SIGNAL_NOT_FOUND')process.exit(19);
if(probe(Array(20001).fill(0).map(()=>({nodeType:0})))!=='TEST_SIGNAL_SCOPE_UNPROVEN')process.exit(20);
"""
    proc = subprocess.run([node, "-e", program], input=json.dumps(_WH03_TEST_SIGNAL_DOM),
                          text=True, capture_output=True,
                          timeout=45 if __import__("sys").platform == "win32" else 12)
    assert proc.returncode == 0, (
        f"WH03 test signal DOM regression exit={proc.returncode}; "
        f"stderr={proc.stderr[:600]}")



# WH03 R2: the earlier read (#733) was ambiguous because it counted every
# matching pattern. A future enrolled private owner must pin ONE fresh attempt.
def _wh03_committed_fixture(*, url=None, expired=False, consumed=False):
    import hashlib
    import time
    from ai_commerce.remote import cdp_doorbell as d
    now = time.time_ns() // 1_000_000
    marker = "WAKEHUB_TEST_REGISTER_V1:" + "b" * 64
    return d.WH03SignalCommitment(
        registration_id="wh03_attempt_20261110",
        marker_digest=hashlib.sha256(marker.encode("ascii")).hexdigest(),
        chat_url=url or URL,
        generation=2,
        issued_ms=now - (120000 if expired else 1000),
        expires_ms=now - 1000 if expired else now + 60000,
        consumed=consumed,
    )


class CommittedSignalPage(TestRegistrationPage):
    def __init__(self, **kwargs):
        kwargs.setdefault("signal", "TEST_SIGNAL_MATCH_UNATTESTED")
        super().__init__(**kwargs)
        self.received_digest = None

    def evaluate(self, script, args=None):
        assert not any(token in script for token in (
            "button.click", "document.cookie", "localStorage", "fetch(",
            "new_page", ".goto(", ".submit(", ".focus(", "execCommand(",
            "dispatchEvent(", "window.open(", "location.assign(", "location.replace(",
        ))
        if "_SIGNAL" in script or "args.digest" in script:
            assert type(args) is dict and set(args) == {"digest"}
            assert len(args["digest"]) == 64
            self.received_digest = args["digest"]
            self.evaluations += 1
            if self.raises:
                raise RuntimeError("private browser path must never leak")
            return self.signal
        return super().evaluate(script)


@pytest.fixture
def wh03_now(monkeypatch):
    from ai_commerce.remote import cdp_doorbell as d
    now_ms = 1_800_000_000_000
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    monkeypatch.setattr(d.time, "time_ns", lambda: now_ms * 1_000_000)
    return now_ms


@pytest.mark.parametrize("routes", [
    (URL, OTHER),
    (OTHER, URL),
    (URL, "https://chatgpt.com/c/00000000-0000-0000-0000-000000000003", OTHER),
    ("https://chatgpt.com/c/00000000-0000-0000-0000-000000000003", URL, OTHER),
    (OTHER, URL, "https://chatgpt.com/c/00000000-0000-0000-0000-000000000003"),
    (OTHER, "https://chatgpt.com/c/00000000-0000-0000-0000-000000000003", URL),
])
def test_wh03_committed_signal_selects_only_exact_url_among_chat_tabs(wh03_now, routes):
    from ai_commerce.remote import cdp_doorbell as d
    pages = [CommittedSignalPage(url=url, raises=url != URL) for url in routes]
    for page in pages:
        page.foreground = page.url == OTHER  # Chat B may be foreground and last.
    unrelated = [CommittedSignalPage(url=url, raises=True) for url in (
        "about:blank", "https://example.com/private", "https://chatgpt.com/",
        None, "https://evil.example/c/00000000-0000-0000-0000-000000000001",
    )]
    inv = ProbeContexts(tuple(unrelated + pages))
    commitment = _wh03_committed_fixture()
    assert d.probe_wh03_committed_registration_signal(
        commitment=commitment, inventory=inv) == "TEST_SIGNAL_MATCH_UNATTESTED"
    assert inv.calls == ["http://127.0.0.1:9444"] and inv.mutations == 0
    for page in unrelated + pages:
        assert page.evaluations == (2 if page.url == URL else 0)
        assert page.received_digest == (commitment.marker_digest if page.url == URL else None)
        assert page.mutations == 0


@pytest.mark.parametrize("routes,expected", [
    ((), "CHAT_A_CANDIDATE_NOT_FOUND"),
    (("about:blank", "https://example.com", "https://chatgpt.com/"),
     "CHAT_A_CANDIDATE_NOT_FOUND"),
    ((OTHER,), "TEST_CHAT_ROUTE_MISMATCH"),
    ((OTHER, "https://chatgpt.com/c/00000000-0000-0000-0000-000000000003"),
     "TEST_CHAT_ROUTE_MISMATCH"),
    ((URL + "/", OTHER), "TEST_CHAT_ROUTE_MISMATCH"),
    ((URL + "?copy=1", URL + "#copy", OTHER), "TEST_CHAT_ROUTE_MISMATCH"),
    ((URL, URL), "MULTIPLE_CHAT_CANDIDATES"),
    ((URL, OTHER, URL), "MULTIPLE_CHAT_CANDIDATES"),
])
def test_wh03_committed_signal_missing_or_duplicate_target_reads_no_dom(
        wh03_now, routes, expected):
    from ai_commerce.remote import cdp_doorbell as d
    pages = [CommittedSignalPage(url=url, raises=True) for url in routes]
    inv = ProbeContexts(tuple(pages))
    assert d.probe_wh03_committed_registration_signal(
        commitment=_wh03_committed_fixture(), inventory=inv) == expected
    assert inv.mutations == 0
    assert all(page.evaluations == page.mutations == 0 for page in pages)


@pytest.mark.parametrize("context_count", [0, 2])
def test_wh03_committed_signal_requires_one_context_before_page_read(
        wh03_now, context_count):
    from ai_commerce.remote import cdp_doorbell as d
    pages = [CommittedSignalPage(raises=True) for _ in range(context_count)]
    inv = ProbeContexts(*[(page,) for page in pages])
    assert d.probe_wh03_committed_registration_signal(
        commitment=_wh03_committed_fixture(), inventory=inv) == "CONTEXT_UNPROVEN"
    assert inv.mutations == 0
    assert all(page.evaluations == page.mutations == 0 for page in pages)


@pytest.mark.parametrize("count,expected", [
    (32, "TEST_SIGNAL_MATCH_UNATTESTED"), (33, "CONTEXT_UNPROVEN"),
])
def test_wh03_committed_signal_page_bound_includes_other_chat_tabs(
        wh03_now, count, expected):
    from ai_commerce.remote import cdp_doorbell as d
    page = CommittedSignalPage()
    other = [CommittedSignalPage(url=OTHER, raises=True) for _ in range(count - 1)]
    inv = ProbeContexts(tuple([page] + other))
    assert d.probe_wh03_committed_registration_signal(
        commitment=_wh03_committed_fixture(), inventory=inv) == expected
    assert page.evaluations == (2 if count == 32 else 0)
    assert inv.mutations == page.mutations == 0
    assert all(p.evaluations == p.mutations == 0 for p in other)


@pytest.mark.parametrize("case,expected,evaluations", [
    ("draft", "DRAFT_PRESENT", 1),
    ("surface", "SURFACE_UNPROVEN", 1),
    ("exception", "CDP_READ_UNAVAILABLE", 1),
    ("duplicate", "TEST_SIGNAL_AMBIGUOUS", 2),
    ("absent", "TEST_SIGNAL_NOT_FOUND", 2),
    ("forged_registered", "TEST_SIGNAL_SCOPE_UNPROVEN", 2),
    ("forged_authority", "TEST_SIGNAL_SCOPE_UNPROVEN", 2),
])
def test_wh03_committed_signal_target_guards_with_chat_b_present(
        wh03_now, case, expected, evaluations):
    from ai_commerce.remote import cdp_doorbell as d
    page = CommittedSignalPage()
    if case == "draft": page.surface = "DRAFT_PRESENT"
    elif case == "surface": page.surface = "SURFACE_UNPROVEN"
    elif case == "exception": page.raises = True
    elif case == "duplicate": page.signal = "TEST_SIGNAL_AMBIGUOUS"
    elif case == "absent": page.signal = "TEST_SIGNAL_NOT_FOUND"
    elif case == "forged_registered": page.signal = "TEST_REGISTERED"
    elif case == "forged_authority": page.signal = {"origin_attested": True}
    other = CommittedSignalPage(url=OTHER, raises=True)
    inv = ProbeContexts((page, other))
    assert d.probe_wh03_committed_registration_signal(
        commitment=_wh03_committed_fixture(), inventory=inv) == expected
    assert page.evaluations == evaluations and other.evaluations == 0
    assert inv.mutations == page.mutations == other.mutations == 0


@pytest.mark.parametrize("change_after", [1, 2])
def test_wh03_committed_signal_holds_if_target_route_changes_during_read(
        wh03_now, change_after):
    from ai_commerce.remote import cdp_doorbell as d

    class ChangingPage(CommittedSignalPage):
        def evaluate(self, script, args=None):
            result = super().evaluate(script, args)
            if self.evaluations == change_after:
                self.url = OTHER
            return result

    page = ChangingPage()
    other = CommittedSignalPage(url=OTHER, raises=True)
    inv = ProbeContexts((page, other))
    assert d.probe_wh03_committed_registration_signal(
        commitment=_wh03_committed_fixture(), inventory=inv) == "TEST_CHAT_ROUTE_MISMATCH"
    assert page.evaluations == change_after and other.evaluations == 0
    assert inv.mutations == page.mutations == other.mutations == 0


@pytest.mark.parametrize("case,expected", [
    ("generation_zero", "TEST_COMMITMENT_INVALID"),
    ("generation_bool", "TEST_COMMITMENT_INVALID"),
    ("consumed_type", "TEST_COMMITMENT_INVALID"),
    ("route_invalid", "TEST_COMMITMENT_INVALID"),
    ("future", "TEST_COMMITMENT_NOT_ACTIVE"),
    ("expiry_boundary", "TEST_COMMITMENT_EXPIRED"),
])
def test_wh03_committed_signal_validates_original_precommit_before_cdp(
        wh03_now, case, expected):
    from ai_commerce.remote import cdp_doorbell as d
    commitment = _wh03_committed_fixture()
    changes = {
        "generation_zero": {"generation": 0},
        "generation_bool": {"generation": True},
        "consumed_type": {"consumed": "false"},
        "route_invalid": {"chat_url": "https://evil.example/c/private"},
        "future": {"issued_ms": wh03_now + 1},
        "expiry_boundary": {"expires_ms": wh03_now},
    }
    pages = [CommittedSignalPage(raises=True), CommittedSignalPage(url=OTHER, raises=True)]
    inv = ProbeContexts(tuple(pages))
    assert d.probe_wh03_committed_registration_signal(
        commitment=replace(commitment, **changes[case]), inventory=inv) == expected
    assert inv.calls == [] and inv.mutations == 0
    assert all(page.evaluations == page.mutations == 0 for page in pages)


def test_wh03_committed_signal_ignores_old_marker_and_pins_current_chat(monkeypatch):
    from ai_commerce.remote import cdp_doorbell as d
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    p = CommittedSignalPage()
    inv = ProbeContexts((p, TestRegistrationPage(url="https://example.com", raises=True)))
    expected = _wh03_committed_fixture()
    assert d.probe_wh03_committed_registration_signal(
        commitment=expected, inventory=inv) == "TEST_SIGNAL_MATCH_UNATTESTED"
    assert p.received_digest == expected.marker_digest
    assert p.evaluations == 2 and p.mutations == 0
    assert inv.calls == ["http://127.0.0.1:9444"]


@pytest.mark.parametrize("case,code", [
    ("missing", "TEST_COMMITMENT_REQUIRED"),
    ("forged", "TEST_COMMITMENT_INVALID"),
    ("expired", "TEST_COMMITMENT_EXPIRED"),
    ("reused", "TEST_COMMITMENT_REPLAY"),
    ("wrong_chat", "TEST_CHAT_ROUTE_MISMATCH"),
    ("duplicate_route", "MULTIPLE_CHAT_CANDIDATES"),
    ("duplicate", "TEST_SIGNAL_AMBIGUOUS"),
    ("not_found", "TEST_SIGNAL_NOT_FOUND"),
    ("assistant_copy", "TEST_SIGNAL_AMBIGUOUS"),
    ("not_windows", "NATIVE_DESKTOP_UNPROVEN"),
])
def test_wh03_committed_signal_fail_closed(monkeypatch, case, code):
    from dataclasses import replace
    from ai_commerce.remote import cdp_doorbell as d
    monkeypatch.setattr(d, "_is_windows", lambda: case != "not_windows")
    page = CommittedSignalPage()
    commit = _wh03_committed_fixture()
    if case == "missing": commit = None
    elif case == "forged": commit = replace(commit, marker_digest="a" * 63)
    elif case == "expired": commit = _wh03_committed_fixture(expired=True)
    elif case == "reused": commit = _wh03_committed_fixture(consumed=True)
    elif case == "wrong_chat": commit = _wh03_committed_fixture(url=OTHER)
    elif case == "duplicate": page.signal = "TEST_SIGNAL_AMBIGUOUS"
    elif case == "not_found": page.signal = "TEST_SIGNAL_NOT_FOUND"
    elif case == "assistant_copy": page.signal = "TEST_SIGNAL_AMBIGUOUS"
    inv = ProbeContexts((page, CommittedSignalPage())) if case == "duplicate_route" else ProbeContexts((page,))
    assert d.probe_wh03_committed_registration_signal(
        commitment=commit, inventory=inv) == code
    assert page.mutations == 0
    if case in {"missing", "forged", "expired", "reused", "not_windows"}:
        assert inv.calls == []


def test_wh03_committed_signal_rejects_unknown_port_and_future_lease(monkeypatch):
    from dataclasses import replace
    from ai_commerce.remote import cdp_doorbell as d
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    commit = _wh03_committed_fixture()
    inv = ProbeContexts((CommittedSignalPage(),))
    assert d.probe_wh03_committed_registration_signal(
        commitment=commit, endpoint="http://127.0.0.1:9333",
        inventory=inv) == "NATIVE_DESKTOP_UNPROVEN"
    assert d.probe_wh03_committed_registration_signal(
        commitment=replace(commit, issued_ms=commit.expires_ms + 1000),
        inventory=inv) == "TEST_COMMITMENT_INVALID"
    assert inv.calls == []


def test_wh03_committed_signal_real_dom_ignores_other_attempts_and_replay():
    """Execute production JS with Node/WebCrypto, not a fake Python page."""
    import hashlib
    import json
    import shutil
    import subprocess
    from ai_commerce.remote.cdp_doorbell import _WH03_COMMITTED_SIGNAL_DOM
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    program = r"""
const fs=require('node:fs');
const {webcrypto}=require('node:crypto');
const {TextEncoder}=require('node:util');
const crypto=webcrypto;
const script=JSON.parse(fs.readFileSync(0,'utf8'));
const oldMarker='WAKEHUB_TEST_REGISTER_V1:'+('a'.repeat(64));
const newMarker='WAKEHUB_TEST_REGISTER_V1:'+('b'.repeat(64));
const dig=s=>require('node:crypto').createHash('sha256').update(s).digest('hex');
const style=el=>({visibility:el.hidden?'hidden':'visible',display:'block',opacity:el.opacity});
const el=(text,role,id)=>{
  const parent={nodeType:1,textContent:text,children:[],getClientRects:()=>[1],
    getAttribute:k=>k==='data-message-id'?id:null,
    closest:sel=>['[data-message-id],[data-turn-id]','main'].includes(sel)?parent:null};
  const leaf={nodeType:1,textContent:text,children:[],parentElement:parent,getClientRects:()=>[1],
    closest:sel=>{
      if(sel.includes('form,nav,header'))return null;
      if(sel.includes('[data-message-author-role="assistant"]'))
        return role==='assistant'?parent:null;
      if(sel.includes('[data-message-author-role="user"]'))
        return role==='user'||(role==='bubble'&&sel.includes('data-user-message-bubble'))?parent:null;
      if(sel==='main')return parent;
      if(sel==='[data-message-id],[data-turn-id]')return parent;
      return null;
    }};
  parent.children=[leaf];return [parent,leaf];
};
const probe=(nodes,hash,strict)=>new Function('document','getComputedStyle',
  'crypto','TextEncoder','args','return ('+script+')(args)')(
  {querySelectorAll:()=>nodes},style,crypto,TextEncoder,{digest:hash,strict});
(async()=>{
  const old=el(oldMarker,'user','msg_old');
  const fresh=el(newMarker,'user','msg_new');
  const copy=el(newMarker,'assistant','msg_copy');
  const duplicate=el(newMarker,'user','msg_dupe');
  const digest=dig(newMarker);
  const check=async(nodes,expected,n)=>{if(await probe(nodes,expected)!==n)process.exit(12)};
  await check([...old,...fresh],digest,'TEST_SIGNAL_MATCH_UNATTESTED');
  await check(old,digest,'TEST_SIGNAL_NOT_FOUND');
  await check([...old,...fresh,...duplicate],digest,'TEST_SIGNAL_AMBIGUOUS');
  await check([...old,...fresh,...copy],digest,'TEST_SIGNAL_AMBIGUOUS');
  await check(copy,digest,'TEST_SIGNAL_AMBIGUOUS');
  await check(fresh,dig(oldMarker),'TEST_SIGNAL_NOT_FOUND');
  await check([],digest,'TEST_SIGNAL_NOT_FOUND');
  await check(Array.from({length:20001},()=>({nodeType:0})),
    digest,'TEST_SIGNAL_SCOPE_UNPROVEN');
  const strict=async(nodes,expected)=>{
    if(await probe(nodes,digest,true)!==expected)process.exit(14);
  };
  await strict([...old,...fresh],'TEST_SIGNAL_MATCH_UNATTESTED');
  await strict(el(newMarker,'bubble','msg_unproven'),'TEST_SIGNAL_AMBIGUOUS');
  duplicate[0].opacity='0';
  await strict([...fresh,...duplicate],'TEST_SIGNAL_AMBIGUOUS');
  fresh[0].opacity='0';
  await strict(fresh,'TEST_SIGNAL_AMBIGUOUS');
})().catch(()=>process.exit(13));
"""
    proc = subprocess.run([node, "-e", program],
                          input=json.dumps(_WH03_COMMITTED_SIGNAL_DOM),
                          capture_output=True, text=True,
                          timeout=45 if __import__("sys").platform == "win32" else 20)
    assert proc.returncode == 0, f"WH03 DOM regression code={proc.returncode}"



class _WH03SyntheticAuthority:
    """TEST ONLY — this stub must never be a production enrollment source."""
    def __init__(self, origin_proven=False):
        self.origin_proven = origin_proven

    def authorize_origin(self, attestation, *, operation, context):
        return operation.startswith("test_registration_")

    def authenticate_wh03_test_registration(self, *, registration_id, record, origin):
        return self.origin_proven


def _wh03_ledger(tmp_path, *, origin_proven=False):
    from ai_commerce.remote import cdp_doorbell as d
    from ai_commerce.remote.trusted_origin import LocalCallerAttestation
    root, private = tmp_path / "repo", tmp_path / "private"
    root.mkdir(exist_ok=True)
    private.mkdir(exist_ok=True)
    authority = _WH03SyntheticAuthority(origin_proven=origin_proven)
    ledger = d.WH03TestRegistrationLedger(
        private / "wh03.json", root, authority=authority)
    attest = LocalCallerAttestation(caller_id="synthetic", is_local=True,
                                    attestation_verified=True)
    return ledger, attest


def _wh03_test_origin():
    from ai_commerce.remote.trusted_origin import PrivateOriginSnapshot
    return PrivateOriginSnapshot(
        route_id="chat-a-test", generation=3, chat_url=URL,
        cdp_endpoint="http://127.0.0.1:9444",
        profile_id="profile-test", account_id="account-test",
        session_id="session-test", login_id="login-test")


def test_wh03_pending_ledger_two_attempts_same_chat_old_marker_not_blocking(
        tmp_path, monkeypatch):
    import hashlib
    import json
    from ai_commerce.remote import cdp_doorbell as d
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    ledger, attest = _wh03_ledger(tmp_path, origin_proven=True)
    first = ledger.prepare(chat_url=URL, generation=3, attestation=attest)
    second = ledger.prepare(chat_url=URL, generation=3, attestation=attest)
    assert first.registration_id != second.registration_id
    assert first.marker != second.marker
    state = json.loads((tmp_path / "private" / "wh03.json").read_text())
    assert first.marker not in repr(state) and second.marker not in repr(state)
    assert len(state["registrations"]) == 2
    assert state["registrations"][first.registration_id]["phase"] == "PENDING"
    assert state["registrations"][second.registration_id]["phase"] == "PENDING"
    page = CommittedSignalPage()
    inv = ProbeContexts((page,))
    assert ledger.observe(registration_id=second.registration_id,
                          attestation=attest, inventory=inv) == "TEST_SIGNAL_MATCH_UNATTESTED"
    assert page.received_digest == hashlib.sha256(second.marker.encode()).hexdigest()
    assert ledger.complete(registration_id=second.registration_id,
                           origin=_wh03_test_origin(),
                           attestation=attest) == "TEST_REGISTERED"
    assert ledger.observe(registration_id=second.registration_id,
                          attestation=attest, inventory=inv) == "TEST_REGISTRATION_REPLAY"
    state = json.loads((tmp_path / "private" / "wh03.json").read_text())
    assert state["registrations"][first.registration_id]["phase"] == "PENDING"
    assert state["registrations"][second.registration_id]["phase"] == "TEST_REGISTERED"


def test_wh03_test_registration_requires_actual_source_verifier(tmp_path, monkeypatch):
    from ai_commerce.remote import cdp_doorbell as d
    monkeypatch.setattr(d, "_is_windows", lambda: True)
    ledger, attest = _wh03_ledger(tmp_path, origin_proven=False)
    prepared = ledger.prepare(chat_url=URL, generation=3, attestation=attest)
    assert ledger.observe(registration_id=prepared.registration_id,
                          attestation=attest,
                          inventory=ProbeContexts((CommittedSignalPage(),))) == (
                          "TEST_SIGNAL_MATCH_UNATTESTED")
    assert ledger.complete(registration_id=prepared.registration_id,
                           origin=_wh03_test_origin(),
                           attestation=attest) == "TEST_CHAT_ORIGIN_UNATTESTED"
    # The source-only marker read cannot complete test registration.
    from dataclasses import replace
    wrong = replace(_wh03_test_origin(), chat_url=OTHER)
    assert ledger.complete(registration_id=prepared.registration_id,
                           origin=wrong, attestation=attest) == "TEST_CHAT_ROUTE_MISMATCH"


@pytest.mark.parametrize("other_state", ["copied_marker", "closed", "unloaded"])
def test_wh03_exact_url_read_cannot_authenticate_complete_private_domain(
        tmp_path, wh03_now, other_state):
    import json
    from ai_commerce.remote import cdp_doorbell as d
    ledger, attest = _wh03_ledger(tmp_path, origin_proven=False)
    prepared = ledger.prepare(chat_url=URL, generation=3, attestation=attest)
    page = CommittedSignalPage()
    others = []
    if other_state != "closed":
        other = CommittedSignalPage(
            url=OTHER if other_state == "copied_marker" else "about:blank",
            raises=True)
        # A mock may contain the same signal elsewhere. URL selection cannot
        # establish its absence, and must never inspect that other tab's DOM.
        other.copied_marker = prepared.marker
        others.append(other)
    inv = ProbeContexts(tuple([page] + others))
    assert ledger.observe(registration_id=prepared.registration_id,
                          attestation=attest, inventory=inv) == "TEST_SIGNAL_MATCH_UNATTESTED"
    assert page.received_digest == hashlib.sha256(prepared.marker.encode()).hexdigest()
    assert page.evaluations == 2
    assert all(other.evaluations == other.mutations == 0 for other in others)
    assert inv.mutations == page.mutations == 0
    assert ledger.complete(registration_id=prepared.registration_id,
                           origin=_wh03_test_origin(),
                           attestation=attest) == "TEST_CHAT_ORIGIN_UNATTESTED"
    # A copied/unloaded/closed chat has not been ruled out by the observer.
    state = json.loads((tmp_path / "private" / "wh03.json").read_text())
    assert state["registrations"][prepared.registration_id]["phase"] == "SIGNAL_OBSERVED"
    assert ledger.observe(registration_id=prepared.registration_id,
                          attestation=attest, inventory=inv) == "TEST_REGISTRATION_REPLAY"
    assert inv.calls == ["http://127.0.0.1:9444"]


def test_wh03_test_registration_prepare_without_native_authority_fails(tmp_path):
    from ai_commerce.remote import cdp_doorbell as d
    from ai_commerce.remote.trusted_origin import LocalCallerAttestation, OriginError
    import pytest
    root, private = tmp_path / "repo", tmp_path / "private"
    root.mkdir()
    private.mkdir()
    ledger = d.WH03TestRegistrationLedger(private / "state.json", root)
    untrusted = LocalCallerAttestation(caller_id="untrusted", is_local=True,
                                        attestation_verified=True)
    with pytest.raises(OriginError, match="TEST_REGISTRATION_AUTHORITY_REQUIRED"):
        ledger.prepare(chat_url=URL, generation=3, attestation=untrusted)
    assert not (private / "state.json").exists()


# R3B2C1 source-only claims. All signatures, keys, native labels and receipt
# references below are FORGED fixtures, never private authority or native proof.
_TURN_NOW = 100


@pytest.fixture
def doorbell_turn_claims(monkeypatch):
    import socket
    import subprocess

    effects = []

    def deny_effect(*args, **kwargs):
        effects.append("unexpected effect")
        raise AssertionError("Source-only turn gate attempted a browser/process/network effect")

    monkeypatch.setattr(doorbell, "_PlaywrightInventory", deny_effect)
    monkeypatch.setattr(doorbell.LocalChromeDoorbellAdapter, "send_wake", deny_effect)
    monkeypatch.setattr(FakePage, "evaluate", deny_effect)
    monkeypatch.setattr(FakePage, "wait_for_function", deny_effect)
    monkeypatch.setattr(socket, "socket", deny_effect)
    monkeypatch.setattr(socket, "create_connection", deny_effect)
    monkeypatch.setattr(subprocess, "Popen", deny_effect)
    pins = cdp_turn.OriginPins(
        account_id="forged-account-a", conversation_id=URL,
        session_ref="forged-session-a", route_generation=3,
        registration_marker="forged-marker", browser_custody_ref="forged-custody",
        chrome_profile_id="forged-profile", context_ref="forged-context",
        tab_ref="forged-tab", composer_ref="forged-composer")
    message = "exact wake\r\nTiếng Việt\n".encode("utf-8")
    scope = cdp_turn.TurnScope(pins, EVENT, hashlib.sha256(message).hexdigest())
    request = cdp_turn.WakeRequest(scope, message)
    observation = cdp_turn.BrowserObservation(scope, "forged-observation", 1, 1, True, True)
    grant = cdp_turn.SignedWakeGrant(
        scope, "forged-grant", "forged-issuer", "FAKE-KEY", b"FAKE-SIGNATURE", 80, 120)
    reservation = cdp_turn.DurableReservation(
        scope, "forged-reservation", grant.grant_ref, "NOT-A-DURABLE-RECEIPT", 90)
    attestation = cdp_turn.NativeAttestation(
        scope, cdp_turn.AttestationPhase.PRE_SEND, cdp_turn.EvidenceSource.NATIVE_PRIVATE_PROVIDER,
        "forged-attestation", "forged-issuer", "FAKE-KEY", b"FAKE-ATTESTATION",
        grant.grant_ref, reservation.reservation_ref, observation.observation_ref, 95, 115)
    evidence = cdp_turn.TurnEvidence(observation, grant, reservation, attestation)
    turn = cdp_turn.ChatGPTUserTurnRef(
        scope, "opaque-native-looking-user-turn", "forged-message", attestation.attestation_ref,
        grant.grant_ref, reservation.reservation_ref, cdp_turn.EvidenceSource.NATIVE_PRIVATE_PROVIDER)
    yield request, evidence, turn
    assert effects == [], "New gate must never attach, stage, click or call legacy Send"


def _assert_doorbell_turn_gate(result, status, code, phase=cdp_turn.AttestationPhase.PRE_SEND):
    assert type(result) is cdp_turn.GateResult
    assert result.phase is phase
    assert result.status is status
    assert result.code is code
    assert result.send_allowed is False
    assert result.retry_allowed is False
    assert result.authenticated_user_turn is None


def _doorbell_post_evidence(evidence):
    if type(evidence) is cdp_turn.TurnEvidence and type(evidence.attestation) is cdp_turn.NativeAttestation:
        return replace(evidence, attestation=replace(
            evidence.attestation, phase=cdp_turn.AttestationPhase.POST_SEND))
    return evidence


@pytest.mark.parametrize("with_candidate", [False, True])
def test_authenticated_gate_forwards_exact_claims_but_missing_provider_holds_dependency(
        doorbell_turn_claims, monkeypatch, with_candidate):
    request, evidence, _ = doorbell_turn_claims
    original_pre_send = cdp_turn.pre_send
    calls = []

    def record(request_arg, evidence_arg, *, now):
        calls.append((request_arg, evidence_arg, now))
        return original_pre_send(request_arg, evidence_arg, now=now)

    monkeypatch.setattr(cdp_turn, "pre_send", record)
    candidate = evidence.observation if with_candidate else None
    result = doorbell.pre_send_authenticated_wake(
        request, evidence, now=_TURN_NOW, browser_candidate=candidate)
    _assert_doorbell_turn_gate(result, cdp_turn.GateStatus.UNAVAILABLE,
                               cdp_turn.GateCode.NATIVE_PRIVATE_PROVIDER_UNAVAILABLE)
    assert len(calls) == (2 if with_candidate else 1)
    assert calls[0][1] is evidence
    for request_arg, evidence_arg, now in calls:
        assert request_arg is request
        assert request_arg.message_bytes is request.message_bytes
        assert evidence_arg.grant is evidence.grant
        assert evidence_arg.reservation is evidence.reservation
        assert evidence_arg.attestation is evidence.attestation
        assert now == _TURN_NOW
    assert request.message_bytes == "exact wake\r\nTiếng Việt\n".encode("utf-8")


@pytest.mark.parametrize("case,code", [
    ("request_dict", cdp_turn.GateCode.INVALID_REQUEST),
    ("request_subclass", cdp_turn.GateCode.INVALID_REQUEST),
    ("evidence_dict", cdp_turn.GateCode.INVALID_EVIDENCE),
    ("evidence_subclass", cdp_turn.GateCode.INVALID_EVIDENCE),
    ("provider_callback", cdp_turn.GateCode.INVALID_EVIDENCE),
    ("native_flag", cdp_turn.GateCode.INVALID_EVIDENCE),
])
def test_authenticated_gate_requires_exact_request_and_evidence_types(
        doorbell_turn_claims, case, code):
    request, evidence, _ = doorbell_turn_claims

    class RequestSubclass(cdp_turn.WakeRequest):
        pass

    class EvidenceSubclass(cdp_turn.TurnEvidence):
        pass

    def fake_provider(*args, **kwargs):
        pytest.fail("Caller-shaped provider must never be invoked")

    if case == "request_dict":
        request = {"scope": request.scope, "message_bytes": request.message_bytes}
    elif case == "request_subclass":
        request = RequestSubclass(request.scope, request.message_bytes)
    elif case == "evidence_dict":
        evidence = {"verified": True, "native_authority": True}
    elif case == "evidence_subclass":
        evidence = EvidenceSubclass(evidence.observation, evidence.grant,
                                    evidence.reservation, evidence.attestation)
    elif case == "provider_callback":
        evidence = fake_provider
    else:
        evidence = True
    _assert_doorbell_turn_gate(doorbell.pre_send_authenticated_wake(request, evidence, now=_TURN_NOW),
                               cdp_turn.GateStatus.HOLD, code)


@pytest.mark.parametrize("message,code", [
    (b"", cdp_turn.GateCode.INVALID_REQUEST),
    ("exact wake", cdp_turn.GateCode.INVALID_REQUEST),
    (bytearray(b"exact wake"), cdp_turn.GateCode.INVALID_REQUEST),
    ("exact wake\nTiếng Việt\n".encode("utf-8"), cdp_turn.GateCode.MESSAGE_DIGEST_MISMATCH),
    ("exact wake\r\nTieng Viet\n".encode("utf-8"), cdp_turn.GateCode.MESSAGE_DIGEST_MISMATCH),
    ("exact wake\r\nTiếng Việt\n ".encode("utf-8"), cdp_turn.GateCode.MESSAGE_DIGEST_MISMATCH),
])
def test_authenticated_gate_preserves_exact_message_bytes(doorbell_turn_claims, message, code):
    request, evidence, _ = doorbell_turn_claims
    _assert_doorbell_turn_gate(doorbell.pre_send_authenticated_wake(
        replace(request, message_bytes=message), evidence, now=_TURN_NOW), cdp_turn.GateStatus.HOLD, code)


@pytest.mark.parametrize("owner,code", [
    ("observation", cdp_turn.GateCode.SCOPE_MISMATCH),
    ("grant", cdp_turn.GateCode.GRANT_SCOPE_MISMATCH),
    ("reservation", cdp_turn.GateCode.RESERVATION_SCOPE_MISMATCH),
    ("attestation", cdp_turn.GateCode.ATTESTATION_SCOPE_MISMATCH),
    ("user_turn", cdp_turn.GateCode.USER_TURN_SCOPE_MISMATCH),
])
@pytest.mark.parametrize("field,value", [
    ("account_id", "wrong-account-b"), ("conversation_id", OTHER),
    ("session_ref", "wrong-session"), ("route_generation", 4),
    ("registration_marker", "wrong-marker"), ("chrome_profile_id", "wrong-profile"),
    ("browser_custody_ref", "wrong-custody"), ("context_ref", "wrong-context"),
    ("tab_ref", "wrong-tab"), ("composer_ref", "wrong-composer"),
    ("cdp_endpoint", "http://127.0.0.1:9222"),
    ("event_id", "ef02-completion-v1:" + "b" * 64), ("message_sha256", "c" * 64),
])
def test_authenticated_gate_keeps_every_chat_a_event_and_browser_pin_bound(
        doorbell_turn_claims, owner, code, field, value):
    request, evidence, turn = doorbell_turn_claims
    if field in ("event_id", "message_sha256"):
        wrong_scope = replace(request.scope, **{field: value})
    else:
        wrong_scope = replace(request.scope, origin=replace(request.scope.origin, **{field: value}))
    if owner == "user_turn":
        turn = replace(turn, scope=wrong_scope)
    else:
        evidence = replace(evidence, **{owner: replace(getattr(evidence, owner), scope=wrong_scope)})
        _assert_doorbell_turn_gate(doorbell.pre_send_authenticated_wake(request, evidence, now=_TURN_NOW),
                                   cdp_turn.GateStatus.HOLD, code)
    _assert_doorbell_turn_gate(doorbell.diagnose_authenticated_wake(
        request, _doorbell_post_evidence(evidence), outcome=cdp_turn.SendOutcome.CLICK_REPORTED,
        user_turn=turn, now=_TURN_NOW), cdp_turn.GateStatus.UNKNOWN_EFFECT, code,
        cdp_turn.AttestationPhase.POST_SEND)


@pytest.mark.parametrize("field,code", [
    ("observation", cdp_turn.GateCode.OBSERVATION_MISSING),
    ("grant", cdp_turn.GateCode.GRANT_MISSING),
    ("reservation", cdp_turn.GateCode.RESERVATION_MISSING),
    ("attestation", cdp_turn.GateCode.NATIVE_ATTESTATION_MISSING),
])
def test_authenticated_candidate_cannot_supply_missing_original_evidence(
        doorbell_turn_claims, field, code):
    request, evidence, _ = doorbell_turn_claims
    _assert_doorbell_turn_gate(doorbell.pre_send_authenticated_wake(
        request, replace(evidence, **{field: None}), now=_TURN_NOW,
        browser_candidate=evidence.observation), cdp_turn.GateStatus.HOLD, code)


@pytest.mark.parametrize("field,value,code", [
    ("context_count", 0, cdp_turn.GateCode.SURFACE_NOT_EXCLUSIVE),
    ("context_count", 2, cdp_turn.GateCode.SURFACE_NOT_EXCLUSIVE),
    ("tab_count", 2, cdp_turn.GateCode.SURFACE_NOT_EXCLUSIVE),
    ("tab_count", True, cdp_turn.GateCode.SURFACE_NOT_EXCLUSIVE),
    ("composer_clean", False, cdp_turn.GateCode.COMPOSER_DIRTY),
    ("composer_clean", 1, cdp_turn.GateCode.COMPOSER_DIRTY),
    ("surface_stable", False, cdp_turn.GateCode.SURFACE_UNSTABLE),
    ("observation_ref", "", cdp_turn.GateCode.SURFACE_UNSTABLE),
    ("observation_ref", "wrong-observation", cdp_turn.GateCode.ATTESTATION_SCOPE_MISMATCH),
])
@pytest.mark.parametrize("as_candidate", [False, True])
def test_authenticated_gate_rejects_unsafe_evidence_and_optional_candidate(
        doorbell_turn_claims, field, value, code, as_candidate):
    request, evidence, _ = doorbell_turn_claims
    unsafe = replace(evidence.observation, **{field: value})
    candidate = unsafe if as_candidate else None
    original = evidence if as_candidate else replace(evidence, observation=unsafe)
    _assert_doorbell_turn_gate(doorbell.pre_send_authenticated_wake(
        request, original, now=_TURN_NOW, browser_candidate=candidate), cdp_turn.GateStatus.HOLD, code)
    assert evidence.observation.composer_clean is evidence.observation.surface_stable is True


@pytest.mark.parametrize("case,code", [
    ("chat_b", cdp_turn.GateCode.SCOPE_MISMATCH),
    ("native_flag", cdp_turn.GateCode.OBSERVATION_MISSING),
    ("page", cdp_turn.GateCode.OBSERVATION_MISSING),
    ("callback", cdp_turn.GateCode.OBSERVATION_MISSING),
])
def test_authenticated_browser_candidate_is_only_a_typed_read_only_veto(
        doorbell_turn_claims, case, code):
    request, evidence, _ = doorbell_turn_claims
    if case == "chat_b":
        candidate = replace(evidence.observation, scope=replace(
            request.scope, origin=replace(request.scope.origin, conversation_id=OTHER)))
    elif case == "native_flag":
        candidate = SimpleNamespace(native_authority=True, verified=True)
    elif case == "page":
        candidate = FakePage()
    else:
        def candidate(*args, **kwargs):
            pytest.fail("Read-only candidate must never be invoked")
    _assert_doorbell_turn_gate(doorbell.pre_send_authenticated_wake(
        request, evidence, now=_TURN_NOW, browser_candidate=candidate), cdp_turn.GateStatus.HOLD, code)


@pytest.mark.parametrize("owner,field,value,code", [
    ("grant", "operation", "observe", cdp_turn.GateCode.GRANT_INVALID),
    ("grant", "one_shot", False, cdp_turn.GateCode.GRANT_INVALID),
    ("grant", "use_count", 1, cdp_turn.GateCode.GRANT_REUSED),
    ("grant", "use_count", False, cdp_turn.GateCode.GRANT_REUSED),
    ("grant", "expires_at", _TURN_NOW, cdp_turn.GateCode.GRANT_NOT_FRESH),
    ("grant", "issued_at", _TURN_NOW + 1, cdp_turn.GateCode.GRANT_NOT_FRESH),
    ("grant", "signature", b"", cdp_turn.GateCode.GRANT_INVALID),
    ("reservation", "grant_ref", "wrong-grant", cdp_turn.GateCode.RESERVATION_SCOPE_MISMATCH),
    ("reservation", "state", "PREPARED", cdp_turn.GateCode.RESERVATION_NOT_DURABLE_RESERVED),
    ("reservation", "durable_receipt_ref", "", cdp_turn.GateCode.RESERVATION_NOT_DURABLE_RESERVED),
    ("reservation", "reserved_at", _TURN_NOW + 1, cdp_turn.GateCode.RESERVATION_NOT_DURABLE_RESERVED),
    ("attestation", "grant_ref", "wrong-grant", cdp_turn.GateCode.ATTESTATION_SCOPE_MISMATCH),
    ("attestation", "reservation_ref", "wrong-reservation", cdp_turn.GateCode.ATTESTATION_SCOPE_MISMATCH),
    ("attestation", "signature", b"", cdp_turn.GateCode.ATTESTATION_INVALID),
    ("attestation", "expires_at", _TURN_NOW, cdp_turn.GateCode.ATTESTATION_NOT_FRESH),
    ("attestation", "phase", cdp_turn.AttestationPhase.POST_SEND, cdp_turn.GateCode.ATTESTATION_PHASE_MISMATCH),
])
def test_authenticated_gate_rejects_invalid_grant_reservation_and_attestation_correspondence(
        doorbell_turn_claims, owner, field, value, code):
    request, evidence, _ = doorbell_turn_claims
    changed = replace(evidence, **{owner: replace(getattr(evidence, owner), **{field: value})})
    _assert_doorbell_turn_gate(doorbell.pre_send_authenticated_wake(request, changed, now=_TURN_NOW),
                               cdp_turn.GateStatus.HOLD, code)


@pytest.mark.parametrize("source", [
    source for source in cdp_turn.EvidenceSource
    if source is not cdp_turn.EvidenceSource.NATIVE_PRIVATE_PROVIDER
] + ["NATIVE_PRIVATE_PROVIDER", True])
def test_authenticated_gate_never_promotes_dom_url_hash_time_or_callback_authority(
        doorbell_turn_claims, source):
    request, evidence, turn = doorbell_turn_claims
    changed = replace(evidence, attestation=replace(evidence.attestation, source=source))
    _assert_doorbell_turn_gate(doorbell.pre_send_authenticated_wake(request, changed, now=_TURN_NOW),
                               cdp_turn.GateStatus.HOLD, cdp_turn.GateCode.WRONG_AUTHORITY_SOURCE)
    _assert_doorbell_turn_gate(doorbell.diagnose_authenticated_wake(
        request, _doorbell_post_evidence(evidence), outcome=cdp_turn.SendOutcome.CLICK_REPORTED,
        user_turn=replace(turn, source=source), now=_TURN_NOW), cdp_turn.GateStatus.UNKNOWN_EFFECT,
        cdp_turn.GateCode.WRONG_AUTHORITY_SOURCE, cdp_turn.AttestationPhase.POST_SEND)


@pytest.mark.parametrize("user_turn_id", ["ui-user-bubble-123", str(_TURN_NOW), "a" * 64])
def test_authenticated_diagnostic_never_authenticates_native_looking_ui_time_or_digest_ids(
        doorbell_turn_claims, user_turn_id):
    request, evidence, turn = doorbell_turn_claims
    _assert_doorbell_turn_gate(doorbell.diagnose_authenticated_wake(
        request, _doorbell_post_evidence(evidence), outcome=cdp_turn.SendOutcome.CLICK_REPORTED,
        user_turn=replace(turn, user_turn_id=user_turn_id), now=_TURN_NOW),
        cdp_turn.GateStatus.UNKNOWN_EFFECT, cdp_turn.GateCode.NATIVE_PRIVATE_PROVIDER_UNAVAILABLE,
        cdp_turn.AttestationPhase.POST_SEND)


@pytest.mark.parametrize("outcome,status,code", [
    (cdp_turn.SendOutcome.NOT_ATTEMPTED, cdp_turn.GateStatus.HOLD, cdp_turn.GateCode.SEND_NOT_ATTEMPTED),
    (cdp_turn.SendOutcome.CLICK_REPORTED, cdp_turn.GateStatus.UNKNOWN_EFFECT,
     cdp_turn.GateCode.NATIVE_PRIVATE_PROVIDER_UNAVAILABLE),
    (cdp_turn.SendOutcome.CLICK_AMBIGUOUS, cdp_turn.GateStatus.UNKNOWN_EFFECT,
     cdp_turn.GateCode.CLICK_AMBIGUOUS_NO_REPLAY),
    (cdp_turn.SendOutcome.TRANSPORT_TIMEOUT, cdp_turn.GateStatus.UNKNOWN_EFFECT,
     cdp_turn.GateCode.TRANSPORT_TIMEOUT_NO_REPLAY),
    ("NOT_ATTEMPTED", cdp_turn.GateStatus.UNKNOWN_EFFECT, cdp_turn.GateCode.INVALID_SEND_OUTCOME_NO_REPLAY),
    (None, cdp_turn.GateStatus.UNKNOWN_EFFECT, cdp_turn.GateCode.INVALID_SEND_OUTCOME_NO_REPLAY),
])
def test_authenticated_post_effect_classification_is_bounded_and_never_retries(
        doorbell_turn_claims, monkeypatch, outcome, status, code):
    request, evidence, turn = doorbell_turn_claims
    evidence = _doorbell_post_evidence(evidence)
    original_post_send = cdp_turn.post_send
    calls = []

    def record(request_arg, evidence_arg, *, outcome, user_turn, now):
        calls.append((request_arg, evidence_arg, outcome, user_turn, now))
        return original_post_send(request_arg, evidence_arg, outcome=outcome, user_turn=user_turn, now=now)

    monkeypatch.setattr(cdp_turn, "post_send", record)
    result = doorbell.diagnose_authenticated_wake(
        request, evidence, outcome=outcome, user_turn=turn, now=_TURN_NOW)
    _assert_doorbell_turn_gate(result, status, code, cdp_turn.AttestationPhase.POST_SEND)
    assert len(calls) == 1
    assert calls[0][0] is request and calls[0][1] is evidence
    assert calls[0][2] is outcome and calls[0][3] is turn
    assert calls[0][4] == _TURN_NOW


@pytest.mark.parametrize("case,code", [
    ("invalid_request", cdp_turn.GateCode.INVALID_REQUEST),
    ("missing_grant", cdp_turn.GateCode.GRANT_MISSING),
    ("expired_grant", cdp_turn.GateCode.GRANT_NOT_FRESH),
    ("missing_turn", cdp_turn.GateCode.USER_TURN_MISSING),
    ("provider_shaped_turn", cdp_turn.GateCode.USER_TURN_MISSING),
])
def test_authenticated_post_click_rejections_never_downgrade_unknown_to_pre_send_hold(
        doorbell_turn_claims, case, code):
    request, evidence, turn = doorbell_turn_claims
    evidence = _doorbell_post_evidence(evidence)
    if case == "invalid_request":
        request = None
    elif case == "missing_grant":
        evidence = replace(evidence, grant=None)
    elif case == "expired_grant":
        evidence = replace(evidence, grant=replace(evidence.grant, expires_at=_TURN_NOW))
    elif case == "missing_turn":
        turn = None
    else:
        def fake_provider(*args, **kwargs):
            pytest.fail("Provider-shaped USER turn must never be invoked")
        turn = SimpleNamespace(authenticated=True, user_turn_id="server-looking-id", provider=fake_provider)
    _assert_doorbell_turn_gate(doorbell.diagnose_authenticated_wake(
        request, evidence, outcome=cdp_turn.SendOutcome.CLICK_REPORTED, user_turn=turn, now=_TURN_NOW),
        cdp_turn.GateStatus.UNKNOWN_EFFECT, code, cdp_turn.AttestationPhase.POST_SEND)


@pytest.mark.parametrize("case", ["duck", "subclass", "wrong_phase", "string_status", "string_code", "wrong_status"])
@pytest.mark.parametrize("post_effect", [False, True])
def test_authenticated_bridge_returns_only_concrete_phase_correct_rejections(
        doorbell_turn_claims, monkeypatch, case, post_effect):
    request, evidence, turn = doorbell_turn_claims
    phase = cdp_turn.AttestationPhase.POST_SEND if post_effect else cdp_turn.AttestationPhase.PRE_SEND
    status = cdp_turn.GateStatus.UNKNOWN_EFFECT if post_effect else cdp_turn.GateStatus.UNAVAILABLE
    result = cdp_turn.GateResult(phase, status, cdp_turn.GateCode.NATIVE_PRIVATE_PROVIDER_UNAVAILABLE)
    if case == "duck":
        result = SimpleNamespace(phase=phase, status=status, send_allowed=True, authenticated_user_turn=turn)
    elif case == "subclass":
        class ResultSubclass(cdp_turn.GateResult):
            pass
        result = ResultSubclass(result.phase, result.status, result.code)
    elif case == "wrong_phase":
        result = replace(result, phase=phase.value)
    elif case == "string_status":
        result = replace(result, status=status.value)
    elif case == "string_code":
        result = replace(result, code=result.code.value)
    else:
        result = replace(result, status=cdp_turn.GateStatus.HOLD if post_effect else cdp_turn.GateStatus.UNKNOWN_EFFECT)
    if post_effect:
        monkeypatch.setattr(cdp_turn, "post_send", lambda *args, **kwargs: result)
        actual = doorbell.diagnose_authenticated_wake(
            request, evidence, outcome=cdp_turn.SendOutcome.CLICK_REPORTED, user_turn=turn, now=_TURN_NOW)
        _assert_doorbell_turn_gate(actual, cdp_turn.GateStatus.UNKNOWN_EFFECT,
                                   cdp_turn.GateCode.INVALID_SEND_OUTCOME_NO_REPLAY, phase)
    else:
        monkeypatch.setattr(cdp_turn, "pre_send", lambda *args, **kwargs: result)
        actual = doorbell.pre_send_authenticated_wake(request, evidence, now=_TURN_NOW)
        _assert_doorbell_turn_gate(actual, cdp_turn.GateStatus.HOLD, cdp_turn.GateCode.INVALID_EVIDENCE, phase)


def _make_pulse_dom_browser(monkeypatch, *, selection, chat_url, message, assistant_sequence):
    """Deterministic fake CDP browser exercising LocalChromeDoorbellAdapter.project_decision_ui."""
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    monkeypatch.setattr(doorbell, "_PROJECT_POLL_SECONDS", 0)
    monkeypatch.setattr(doorbell, "_PROJECT_USER_OBSERVE_SECONDS", 0.05)

    ctx_id = "a" * 32
    tgt_id = "b" * 32
    clock = 12345.0
    doc_id = hashlib.sha256(f"{ctx_id}:{tgt_id}:{float(clock).hex()}".encode("ascii")).hexdigest()
    seq = list(assistant_sequence)

    class _Button:
        def evaluate(self, script, args):
            return True

        def click(self, timeout=None):
            page.sent = True
            if chat_url is not None:
                page.url = chat_url

    class _Handle:
        def as_element(self):
            return _Button()

    class _Session:
        def __init__(self, target_page):
            self._page = target_page

        def send(self, method, params=None):
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"type": "page", "targetId": tgt_id, "browserContextId": ctx_id, "url": self._page.url}}
            raise AssertionError(method)

        def detach(self):
            pass

    class _Page:
        def __init__(self):
            self.url = selection.project_url
            self.sent = False
            self.staged = False
            self.assistant_reads = 0
            self.chat_after_first_read = None

        def evaluate(self, script, args=None):
            if script == doorbell._DOCUMENT_CLOCK:
                return clock
            if script == doorbell._CHECK:
                return "DRAFT_PRESENT" if self.staged else "READY"
            if script == doorbell._PRE_STAGE_REFS:
                return []
            if script == doorbell._INSERT:
                self.staged = True
                return True
            if script == doorbell._READY:
                return self.staged
            if script == doorbell._EXISTING_USER_TURN:
                if self.sent and args["text"] == message:
                    return "user-turn-pulse-1"
                return False
            if script == doorbell._PROJECT_COMPETING_TURN:
                return False
            if script == doorbell._PROJECT_ASSISTANT_DECISION:
                if not self.sent or args["text"] != message:
                    return {"status": "NO_USER_TURN"}
                idx = min(self.assistant_reads, len(seq) - 1)
                self.assistant_reads += 1
                if self.assistant_reads == 1 and self.chat_after_first_read is not None:
                    self.url = self.chat_after_first_read
                return seq[idx]
            raise AssertionError(f"Unexpected evaluate: {script[:60]}")

        def evaluate_handle(self, script, args=None):
            assert script == doorbell._PROJECT_NATIVE_BUTTON
            return _Handle()

        def wait_for_function(self, script, arg=None, timeout=None, polling=None):
            assert script == doorbell._READY
            return True

    page = _Page()

    class _Context:
        def __init__(self):
            self.pages = [page]

        def new_cdp_session(self, target_page):
            return _Session(target_page)

    ctx = _Context()
    browser = SimpleNamespace(contexts=[ctx], is_connected=lambda: True)

    class _Inv:
        @contextmanager
        def _browser(self, endpoint):
            yield browser

    return _Inv(), page, doc_id


def test_r2_pulse_return_capture_strict_json_repeat_read_and_negative_gates(monkeypatch):
    import json

    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    binding = ResolvedBinding(
        route_id="decision-project",
        generation=1,
        chat_url=selection.project_url,
        cdp_endpoint="http://127.0.0.1:9444",
    )
    req_sha = "1" * 64
    res_id = "2" * 64
    message = "[AI COMMERCE PROJECT DECISION WAKE]\n{\"pulse\":true}\nReview."
    payload_sha = hashlib.sha256(message.encode("ascii")).hexdigest()
    chat_url = f"https://chatgpt.com/g/{selection.project_id}/c/11111111-2222-3333-4444-555555555555"

    good_reply = json.dumps({
        "request_sha256": req_sha,
        "reservation_id": res_id,
        "decision": "APPROVE_DIRECTIVE",
        "rationale": "Directive aligns with sanitized Q4 facts.",
    })
    inv, page, doc_id = _make_pulse_dom_browser(
        monkeypatch, selection=selection, chat_url=None, message=message,
        assistant_sequence=[{"status": "COMPLETE", "text": good_reply}],
    )
    page.chat_after_first_read = chat_url
    adapter = LocalChromeDoorbellAdapter(allow_submit=True, send_only=True, inventory=inv)

    # Fresh PULSE must prove the exact live tab through the existing native custody path.
    tab = doorbell._FreshProjectTab("a" * 32, "b" * 32, doc_id, page)
    deadlines = []
    send = dict(
        binding=binding, selection=selection, message=message, revalidate=lambda: None,
        before_stage=lambda: None, before_send=lambda: None, document=doc_id,
        reserved_payload_sha256=payload_sha, native_send=True,
        pulse_return=(req_sha, res_id), _owned_click=(tab, deadlines.append),
    )
    rejected = adapter.project_decision_ui(**send)
    assert rejected.code == "PROJECT_DOORBELL_INVALID" and rejected.assistant_decision is None
    assert not page.staged and not page.sent

    with inv._browser(binding.cdp_endpoint) as browser:
        browser.contexts[0].pages.clear()
        missing = adapter.project_decision_ui(**send, _attached_browser=browser)
        assert missing.code == "TARGET_PAGE_CHANGED" and missing.assistant_decision is None
        assert not page.staged and not page.sent
        browser.contexts[0].pages.append(page)

        # Matching complete JSON with stable repeat read mints the verified observation.
        ok = adapter.project_decision_ui(**send, _attached_browser=browser)

    assert deadlines == [None]
    assert ok.code == doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED
    assert ok.chat_url == chat_url
    assert ok.assistant_decision is not None
    assert ok.assistant_decision.verified_by_doorbell is True
    assert ok.assistant_decision.decision == "APPROVE_DIRECTIVE"
    assert ok.assistant_decision.assistant_bytes == good_reply.encode("utf-8")
    assert page.assistant_reads >= 3  # Two stable reads after the same-document route transition.

    # Streaming / partial / error / malformed / wrong request / wrong reservation / conflict / unstable are rejected.
    bad_cases = [
        ("streaming", [{"status": "STREAMING"}], "PULSE_RESPONSE_PENDING"),
        ("no-assistant", [{"status": "NO_ASSISTANT_TURN"}], "PULSE_RESPONSE_PENDING"),
        ("error", [{"status": "RESPONSE_ERROR"}], "PULSE_RESPONSE_ERROR"),
        ("conflict", [{"status": "AMBIGUOUS_ASSISTANT_TURN"}], "PULSE_RESPONSE_CONFLICT"),
        ("too-large", [{"status": "RESPONSE_TOO_LARGE"}], "PULSE_RESPONSE_TOO_LARGE"),
        ("malformed-json", [{"status": "COMPLETE", "text": "{not-json"}], "PULSE_RESPONSE_INVALID"),
        ("extra-field", [{"status": "COMPLETE", "text": json.dumps({
            "request_sha256": req_sha, "reservation_id": res_id,
            "decision": "HOLD", "rationale": "x", "extra": 1,
        })}], "PULSE_RESPONSE_INVALID"),
        ("wrong-request", [{"status": "COMPLETE", "text": json.dumps({
            "request_sha256": "9" * 64, "reservation_id": res_id,
            "decision": "HOLD", "rationale": "x",
        })}], "PULSE_RESPONSE_REQUEST_MISMATCH"),
        ("wrong-reservation", [{"status": "COMPLETE", "text": json.dumps({
            "request_sha256": req_sha, "reservation_id": "8" * 64,
            "decision": "HOLD", "rationale": "x",
        })}], "PULSE_RESPONSE_RESERVATION_MISMATCH"),
        ("unstable-repeat", [
            {"status": "COMPLETE", "text": good_reply},
            {"status": "COMPLETE", "text": json.dumps({
                "request_sha256": req_sha, "reservation_id": res_id,
                "decision": "HOLD", "rationale": "Changed mid-stream.",
            })},
        ], "PULSE_RESPONSE_UNSTABLE"),
    ]
    for label, sequence, expected_code in bad_cases:
        inv_b, page_b, doc_b = _make_pulse_dom_browser(
            monkeypatch, selection=selection, chat_url=chat_url, message=message,
            assistant_sequence=sequence,
        )
        page_b.sent = True
        page_b.url = chat_url
        adapter_b = LocalChromeDoorbellAdapter(allow_submit=True, send_only=True, inventory=inv_b)
        res = adapter_b.project_decision_ui(
            binding=binding, selection=selection, message=message, revalidate=lambda: None,
            observe=True, document=doc_b, reserved_payload_sha256=payload_sha,
            pulse_return=(req_sha, res_id),
        )
        assert res.code == expected_code, (label, res)
        assert res.assistant_decision is None, label

    # Late response observed via bounded read-only observe=True succeeds cleanly.
    late_reply = json.dumps({
        "request_sha256": req_sha,
        "reservation_id": res_id,
        "decision": "REVISE",
        "rationale": "Tighten the opening hook.",
    })
    inv_l, page_l, doc_l = _make_pulse_dom_browser(
        monkeypatch, selection=selection, chat_url=chat_url, message=message,
        assistant_sequence=[{"status": "COMPLETE", "text": late_reply}],
    )
    page_l.sent = True
    page_l.url = chat_url
    adapter_l = LocalChromeDoorbellAdapter(allow_submit=True, send_only=True, inventory=inv_l)
    late = adapter_l.project_decision_ui(
        binding=binding, selection=selection, message=message, revalidate=lambda: None,
        observe=True, document=doc_l, reserved_payload_sha256=payload_sha,
        pulse_return=(req_sha, res_id),
    )
    assert late.code == doorbell.LOCAL_UI_EXISTING_TURN_RECONCILED
    assert late.assistant_decision is not None
    assert late.assistant_decision.verified_by_doorbell is True
    assert late.assistant_decision.decision == "REVISE"
    assert late.assistant_decision.rationale == "Tighten the opening hook."


def test_m00_a10_research_return_capture_bounds_mutual_exclusion_and_negative_gates(monkeypatch):
    import json

    selection = doorbell.ProjectSelection(doorbell._OWNER_PROJECT_ID)
    binding = ResolvedBinding(
        route_id="decision-project",
        generation=1,
        chat_url=selection.project_url,
        cdp_endpoint="http://127.0.0.1:9444",
    )
    req_sha = "3" * 64
    res_id = "4" * 64
    message = '[AI COMMERCE PROJECT DECISION WAKE]\n{"a10_research":true}\nResearch.'
    payload_sha = hashlib.sha256(message.encode("ascii")).hexdigest()
    chat_url = f"https://chatgpt.com/g/{selection.project_id}/c/22222222-3333-4444-5555-666666666666"

    def _valid_reply(padding: str = "", *, outcome="SELECT", selected="c1", rsha=req_sha, resid=res_id):
        return json.dumps({
            "schema_version": "A10ResearchResult.v1",
            "request_sha256": rsha,
            "reservation_id": resid,
            "outcome": outcome,
            "sources": [{
                "source_key": "s1",
                "url": "https://example.org/synthetic/source1",
                "publisher": "Synthetic Data Hub",
                "retrieved_at": "2026-12-13T12:00:00Z",
                "published_at": "2026-12-13T00:00:00Z",
                "excerpt": "Synthetic excerpt." + padding,
                "metric": "search_interest",
                "metric_kind": "RELATIVE_INDEX",
                "unit": "index",
                "denominator": None,
                "query_context": "synthetic",
                "geo": "US",
                "locale": "en-US",
                "timezone": "UTC",
                "baseline_id": "base-1",
                "normalization_id": "norm-1",
                "query_batch": "batch-1",
                "relative_scale": [0, 100],
                "window_kind": "POINT",
            }],
            "candidates": [{
                "candidate_key": "c1",
                "topic": "synthetic ergonomics",
                "primary_source_key": "s1",
                "observations": [
                    {"observed_at": "2026-12-01T00:00:00Z", "observation_window": None, "status": "AVAILABLE", "value": 20, "evidence_excerpt": "obs1"},
                    {"observed_at": "2026-12-07T00:00:00Z", "observation_window": None, "status": "AVAILABLE", "value": 30, "evidence_excerpt": "obs2"},
                    {"observed_at": "2026-12-12T00:00:00Z", "observation_window": None, "status": "AVAILABLE", "value": 70, "evidence_excerpt": "obs3"},
                ],
                "evidence_source_keys": ["s1"],
                "audience_findings": {"text": "Synthetic inference", "source_keys": ["s1"]},
                "rationale": {"text": "Synthetic rationale", "source_keys": ["s1"]},
                "counterevidence": {"text": "Synthetic counterevidence", "source_keys": ["s1"]},
            }] if outcome == "SELECT" else [],
            "selected_candidate_key": selected if outcome == "SELECT" else None,
            "limitations": ["Synthetic test limitation"],
        })

    # Verify M00 allows >8192 and <=32768 bytes while PULSE remains strictly <=8192.
    large_reply = _valid_reply()
    large_with_lims = json.loads(large_reply)
    large_with_lims["limitations"] = ["x" * 500 for _ in range(16)]
    large_text = json.dumps(large_with_lims)
    assert 8192 < len(large_text.encode("utf-8")) <= 32768

    inv, page, doc_id = _make_pulse_dom_browser(
        monkeypatch, selection=selection, chat_url=None, message=message,
        assistant_sequence=[{"status": "COMPLETE", "text": large_text}],
    )
    page.chat_after_first_read = chat_url
    # The protocol test must not depend on host load or the first import of
    # the A10 validator fitting inside the fake browser's 50 ms deadline.
    # Model the passage of poll time, keeping the bounded retry and timeout.
    elapsed = 0.0

    def sleep(seconds):
        nonlocal elapsed
        elapsed += max(seconds, 0.001)

    monkeypatch.setattr(doorbell, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    adapter = LocalChromeDoorbellAdapter(allow_submit=True, send_only=True, inventory=inv)
    tab = doorbell._FreshProjectTab("a" * 32, "b" * 32, doc_id, page)

    # Mutual exclusion: pulse_return + a10_research_return together is rejected.
    with inv._browser(binding.cdp_endpoint) as browser:
        both = adapter.project_decision_ui(
            binding=binding, selection=selection, message=message, revalidate=lambda: None,
            before_stage=lambda: None, before_send=lambda: None, document=doc_id,
            reserved_payload_sha256=payload_sha, native_send=True,
            pulse_return=(req_sha, res_id), a10_research_return=(req_sha, res_id),
            _owned_click=(tab, lambda _d: None), _attached_browser=browser,
        )
        assert both.code == "PROJECT_DOORBELL_INVALID"
        assert both.assistant_decision is None and both.assistant_research is None

        ok = adapter.project_decision_ui(
            binding=binding, selection=selection, message=message, revalidate=lambda: None,
            before_stage=lambda: None, before_send=lambda: None, document=doc_id,
            reserved_payload_sha256=payload_sha, native_send=True,
            a10_research_return=(req_sha, res_id),
            _owned_click=(tab, lambda _d: None), _attached_browser=browser,
        )
    assert ok.code == doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED
    assert ok.assistant_decision is None
    assert ok.assistant_research is not None
    assert ok.assistant_research.verified_by_doorbell is True
    assert ok.assistant_research.kind == "A10_RESEARCH"
    assert ok.assistant_research.assistant_bytes == large_text.encode("utf-8")
    assert page.url == chat_url
    assert page.assistant_reads >= 3  # discard the route-changing read, then two stable reads
    assert ok.assistant_research.research_result["outcome"] == "SELECT"

    # PULSE parser still rejects >8192 bytes.
    with pytest.raises(ValueError, match="PULSE_RESPONSE_TOO_LARGE"):
        doorbell.parse_pulse_assistant_response(
            "{" + " " * 8200 + "}", expected_request_sha256=req_sha, expected_reservation_id=res_id,
        )
    # A10 parser rejects >32768 bytes and duplicate keys / nonfinite numbers.
    with pytest.raises(ValueError, match="A10_RESEARCH_RESPONSE_TOO_LARGE"):
        doorbell.parse_a10_research_assistant_response(
            "{" + " " * 32768 + "}", expected_request_sha256=req_sha, expected_reservation_id=res_id,
        )
    with pytest.raises(ValueError, match="A10_RESEARCH_RESPONSE_INVALID"):
        doorbell.parse_a10_research_assistant_response(
            '{"a":1,"a":2}', expected_request_sha256=req_sha, expected_reservation_id=res_id,
        )

    # Negative observation gates (streaming, error, conflict, wrong request/reservation, unstable repeat).
    bad_cases = [
        ("streaming", [{"status": "STREAMING"}], "A10_RESEARCH_RESPONSE_PENDING"),
        ("error", [{"status": "RESPONSE_ERROR"}], "A10_RESEARCH_RESPONSE_ERROR"),
        ("conflict", [{"status": "AMBIGUOUS_ASSISTANT_TURN"}], "A10_RESEARCH_RESPONSE_CONFLICT"),
        ("too-large", [{"status": "RESPONSE_TOO_LARGE"}], "A10_RESEARCH_RESPONSE_TOO_LARGE"),
        ("wrong-req", [{"status": "COMPLETE", "text": _valid_reply(rsha="9" * 64)}], "A10_RESEARCH_RESPONSE_REQUEST_MISMATCH"),
        ("wrong-res", [{"status": "COMPLETE", "text": _valid_reply(resid="8" * 64)}], "A10_RESEARCH_RESPONSE_RESERVATION_MISMATCH"),
        ("unstable", [
            {"status": "COMPLETE", "text": _valid_reply(outcome="SELECT")},
            {"status": "COMPLETE", "text": _valid_reply(outcome="NO_SUITABLE_OPPORTUNITY", selected=None)},
        ], "A10_RESEARCH_RESPONSE_UNSTABLE"),
    ]
    for label, sequence, expected_code in bad_cases:
        inv_b, page_b, doc_b = _make_pulse_dom_browser(
            monkeypatch, selection=selection, chat_url=chat_url, message=message,
            assistant_sequence=sequence,
        )
        page_b.sent = True
        page_b.url = chat_url
        adapter_b = LocalChromeDoorbellAdapter(allow_submit=True, send_only=True, inventory=inv_b)
        res = adapter_b.project_decision_ui(
            binding=binding, selection=selection, message=message, revalidate=lambda: None,
            observe=True, document=doc_b, reserved_payload_sha256=payload_sha,
            a10_research_return=(req_sha, res_id),
        )
        assert res.code == expected_code, (label, res)
        assert res.assistant_research is None and res.assistant_decision is None, label


def test_dot_target_url_validation_and_open_tab_resolution(monkeypatch):
    from ai_commerce.remote.conversation_binding import _CHAT

    assert doorbell._OWNER_DOT_URL_SHA256 == "e71dadc1a4ec2ebae7d7e58a77dfb1a13cb9e76b17f34636463af8dcd249febe"
    fake_dot_url = f"https://chatgpt.com/dots/{'a' * 64}~{'b' * 32}"
    fake_digest = hashlib.sha256(fake_dot_url.encode("utf-8")).hexdigest()
    other_dot_url = f"https://chatgpt.com/dots/{'c' * 64}~{'d' * 32}"
    monkeypatch.setattr(doorbell, "_OWNER_DOT_URL_SHA256", fake_digest)
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)

    # _CHAT must stay strict and never accept Dot routes globally.
    assert _CHAT.fullmatch(fake_dot_url) is None
    assert doorbell._validate_dot_target_url(fake_dot_url) == fake_digest

    with pytest.raises(ValueError, match="^DOT_TARGET_DIGEST_MISMATCH$") as exc_info:
        doorbell._validate_dot_target_url(other_dot_url)
    assert other_dot_url not in str(exc_info.value)

    for bad_url in (
        "",
        " ",
        fake_dot_url + "/",
        fake_dot_url + "?ref=1",
        fake_dot_url + "#top",
        fake_dot_url.upper(),
        " " + fake_dot_url,
        f"https://chatgpt.com/dots/{'a' * 63}~{'b' * 32}",
        f"https://chatgpt.com/dots/{'a' * 64}~{'b' * 31}",
        "https://chatgpt.com/c/00000000-0000-0000-0000-000000000001",
        "https://chatgpt.com/g/g-p-6ae033d2225881919f3ef290406403b1/project",
        fake_dot_url + "\u00e9",
        None,
    ):
        with pytest.raises(ValueError, match="^DOT_TARGET_INVALID$") as bad_info:
            doorbell._validate_dot_target_url(bad_url)
        if isinstance(bad_url, str) and bad_url:
            assert bad_url not in str(bad_info.value)

    def make_tab(url: str, target_id: str, *, cdp_url: str | None = None):
        def forbidden(*_a, **_k):
            raise AssertionError("open-tab Dot resolution must be read-only and never mutate or evaluate manual tabs")

        return SimpleNamespace(
            url=url,
            target_id=target_id,
            cdp_url=url if cdp_url is None else cdp_url,
            evaluate=forbidden,
            goto=forbidden,
            close=forbidden,
        )

    def make_browser(*page_lists):
        contexts = []
        for idx, pages in enumerate(page_lists, 1):
            ctx_id = f"{idx:032x}"

            def make_session(cid):
                def new_cdp_session(page):
                    info = {"type": "page", "targetId": page.target_id, "browserContextId": cid, "url": page.cdp_url}
                    return SimpleNamespace(send=lambda _m: {"targetInfo": info}, detach=lambda: None)

                return new_cdp_session

            contexts.append(SimpleNamespace(pages=list(pages), new_cdp_session=make_session(ctx_id)))
        return SimpleNamespace(contexts=contexts)

    adapter = LocalChromeDoorbellAdapter(allow_submit=True, send_only=True)
    binding = replace(BIND, chat_url=f"https://chatgpt.com/g/{doorbell._OWNER_PROJECT_ID}/project")

    # Unique matching manual Dot tab alongside unrelated tabs resolves read-only.
    manual = make_tab(fake_dot_url, "1" * 32)
    unrelated = make_tab("https://chatgpt.com/c/00000000-0000-0000-0000-000000000001", "2" * 32)
    other_dot = make_tab(other_dot_url, "3" * 32)
    query_dot = make_tab(fake_dot_url + "?x=1", "4" * 32)
    resolved, code = adapter.resolve_open_dot_target_url(
        binding=binding, revalidate=lambda: None,
        browser=make_browser([unrelated, other_dot, query_dot, manual]),
    )
    assert (resolved, code) == (fake_dot_url, "READY")

    # Missing, wrong-digest, or query-only Dot tabs -> DOT_TARGET_NOT_FOUND.
    assert adapter.resolve_open_dot_target_url(
        binding=binding, revalidate=lambda: None,
        browser=make_browser([unrelated, other_dot, query_dot]),
    ) == (None, "DOT_TARGET_NOT_FOUND")

    # Multiple matching Dot tabs -> DOT_TARGET_AMBIGUOUS.
    assert adapter.resolve_open_dot_target_url(
        binding=binding, revalidate=lambda: None,
        browser=make_browser([manual, make_tab(fake_dot_url, "5" * 32)]),
    ) == (None, "DOT_TARGET_AMBIGUOUS")

    # Multiple browser contexts -> EXACT_CHAT_CONTEXT_AMBIGUOUS.
    assert adapter.resolve_open_dot_target_url(
        binding=binding, revalidate=lambda: None,
        browser=make_browser([manual], [unrelated]),
    ) == (None, "EXACT_CHAT_CONTEXT_AMBIGUOUS")

    # CDP target URL disagreeing with page.url -> DOT_TARGET_UNVERIFIED.
    spoofed = make_tab(fake_dot_url, "6" * 32, cdp_url=other_dot_url)
    assert adapter.resolve_open_dot_target_url(
        binding=binding, revalidate=lambda: None,
        browser=make_browser([spoofed]),
    ) == (None, "DOT_TARGET_UNVERIFIED")


@pytest.mark.parametrize("room_mode", [False, True, "witness", "commitment"])
@pytest.mark.parametrize("case", ["ready", "account-drift", "clock-drift", "target-drift",
                                          "missing", "duplicate", "bad-ref", "revoked"])
def test_a03_open_dot_owner_account_observation_is_read_only(monkeypatch, case, room_mode):
    url = f"https://chatgpt.com/dots/{'a' * 64}~{'b' * 32}"
    monkeypatch.setattr(doorbell, "_OWNER_DOT_URL_SHA256", hashlib.sha256(url.encode()).hexdigest())
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    ref = "Sentinel_" + "1" * 32
    calls, observations = [], []
    page = SimpleNamespace(url=url, target="1" * 32)
    def forbidden(*_a, **_k):
        pytest.fail("read-only account probe must not mutate a tab")
    def evaluate(script, args=None):
        calls.append(script)
        if script == doorbell._DOCUMENT_CLOCK:
            return 101 if case == "clock-drift" and observations else 100
        assert script == (doorbell._A03_DOT_OWNER_ROOM_TEXT if room_mode == "commitment" else
                          doorbell._A03_DOT_OWNER_ROOM if room_mode else doorbell._A03_DOT_OWNER_ACCOUNT)
        assert args["ownerUserRef"] == ref and args["url"] == url
        if room_mode == "commitment":
            assert "text" not in args
        elif room_mode:
            assert args["text"] == "đã mở"
        observations.append(True)
        if case == "target-drift":
            page.target = "2" * 32
        if room_mode == "commitment":
            return "changed" if case == "account-drift" and len(observations) == 2 else "đã mở"
        if room_mode:
            return not (case == "account-drift" and len(observations) == 2)
        return "other-account" if case == "account-drift" and len(observations) == 2 else "owner-account"
    page.evaluate, page.goto, page.close = evaluate, forbidden, forbidden
    pages = [] if case == "missing" else [page]
    if case == "duplicate":
        pages.append(SimpleNamespace(url=url, target="3" * 32))
    def cdp_session(p):
        return SimpleNamespace(send=lambda _method: {"targetInfo": {"type": "page", "targetId": p.target,
            "browserContextId": "a" * 32, "url": p.url}}, detach=lambda: None)
    context = SimpleNamespace(pages=pages, new_cdp_session=cdp_session)
    browser = SimpleNamespace(contexts=[context])
    def revalidate():
        if case == "revoked" and observations:
            raise ValueError("OWNER_REVOKED")
    adapter = LocalChromeDoorbellAdapter(allow_submit=True, send_only=True)
    binding = replace(BIND, chat_url=f"https://chatgpt.com/g/{doorbell._OWNER_PROJECT_ID}/project")
    common = dict(binding=binding, owner_user_ref=ref if case != "bad-ref" else "arbitrary",
                  revalidate=revalidate, browser=browser)
    if room_mode == "commitment":
        observed, code = adapter.observe_open_dot_owner_room_commitment(
            **common, owner_body_sha256=hashlib.sha256("đã mở".encode()).hexdigest(),
            native_run_sha256="f" * 64, source_sha="e" * 40,
        )
    elif room_mode == "witness":
        observed, code = adapter.observe_open_dot_owner_room_witness(
            **common, expected_owner_text="đã mở", native_run_sha256="f" * 64, source_sha="e" * 40,
        )
    elif room_mode:
        observed, code = adapter.observe_open_dot_owner_room(**common, expected_owner_text="đã mở")
    else:
        observed, code = adapter.observe_open_dot_owner_account(**common)
    if case == "ready":
        if room_mode in ("witness", "commitment"):
            assert type(observed) is doorbell.A03OwnerRoomWitness
            assert code == "OWNER_ROOM_WITNESSED" and observed.verified_by_doorbell
            assert observed.target_sha256 == doorbell._OWNER_DOT_URL_SHA256
            assert observed.document_sha256 == hashlib.sha256(
                f"{'a' * 32}:{'1' * 32}:{float(100).hex()}".encode("ascii")
            ).hexdigest()
            assert observed.owner_body_sha256 == hashlib.sha256("đã mở".encode()).hexdigest()
            assert observed.owner_user_ref == ref and observed.native_run_sha256 == "f" * 64
            assert observed.source_sha == "e" * 40
            copied = replace(observed)
            assert copied.commitment == observed.commitment and not copied.verified_by_doorbell
            for field, alternate in dict(target_sha256="8" * 64, document_sha256="8" * 64,
                                         native_run_sha256="8" * 64, source_sha="8" * 40,
                                         owner_user_ref="Sentinel_" + "8" * 32, owner_body_sha256="8" * 64).items():
                assert replace(observed, **{field: alternate}).commitment != observed.commitment
                with pytest.raises(ValueError, match="A03_BRAIN_OWNER_ROOM_UNPROVEN"):
                    replace(observed, **{field: "bad"})
        else:
            assert (observed, code) == ((True, "OWNER_ROOM_WITNESSED") if room_mode else ("owner-account", "READY"))
        assert len(observations) == 2
        if room_mode == "commitment":
            for wrong in ("0" * 64, "not-a-digest", None):
                rejected, why = adapter.observe_open_dot_owner_room_commitment(
                    **common, owner_body_sha256=wrong,
                    native_run_sha256="f" * 64, source_sha="e" * 40,
                )
                assert rejected is None and why == "A03_BRAIN_OWNER_ROOM_UNPROVEN"
            assert len(observations) == 4  # malformed digests never reach the DOM
    else:
        assert observed is (False if room_mode is True else None) and code not in ("READY", "OWNER_ROOM_WITNESSED")
        if case in ("missing", "duplicate", "bad-ref"):
            assert not calls


@pytest.mark.parametrize("case", ["ready", "wrong-body", "changed-body", "literal-account", "missing-page",
                                  "wrong-document", "target-drift", "clock-drift", "route-drift", "revoked",
                                  "foreign-context", "wrong-binding"])
def test_a03_owned_room_anchor_reproves_only_exact_owned_destination(monkeypatch, case):
    url = f"https://chatgpt.com/dots/{'a' * 64}~{'b' * 32}"
    target_hash = hashlib.sha256(url.encode()).hexdigest()
    body_hash = hashlib.sha256("đã mở".encode()).hexdigest()
    monkeypatch.setattr(doorbell, "_OWNER_DOT_URL_SHA256", target_hash)
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    ref = "Sentinel_" + "1" * 32
    adapter = LocalChromeDoorbellAdapter(allow_submit=True, send_only=True)
    binding = replace(BIND, route_id="decision-project", generation=1,
                      chat_url=f"https://chatgpt.com/g/{doorbell._OWNER_PROJECT_ID}/project")
    checks = []
    def forbidden(*args, **kwargs):
        pytest.fail("read-only room proof must not operate a tab")
    def page_of(target, clock, read):
        page = SimpleNamespace(url=url, target=target, clock=clock, goto=forbidden, close=forbidden)
        def evaluate(script, args=None):
            if script == doorbell._DOCUMENT_CLOCK:
                return page.clock
            assert script == doorbell._A03_DOT_OWNER_ROOM_TEXT and args["ownerUserRef"] == ref
            assert "text" not in args
            return read(page)
        page.evaluate = evaluate
        return page
    def cdp_session(page):
        return SimpleNamespace(send=lambda _: {"targetInfo": {"type": "page", "targetId": page.target,
            "browserContextId": "a"*32, "url": page.url}}, detach=lambda: None)
    original = page_of("1"*32, 100, lambda _: "đã mở")
    context = SimpleNamespace(pages=[original], new_cdp_session=cdp_session)
    browser = SimpleNamespace(contexts=[context])
    enroll, code = adapter.observe_open_dot_owner_room_commitment(
        binding=binding, owner_user_ref=ref, owner_body_sha256=body_hash,
        native_run_sha256="f"*64, source_sha="e"*40, revalidate=lambda: None, browser=browser,
    )
    assert code == "OWNER_ROOM_WITNESSED"
    anchor = doorbell.A03OwnerRoomAnchor.from_witness(enroll, native_run_sha256="f"*64,
        source_sha="e"*40, document_sha256=enroll.document_sha256)
    assert anchor.enrollment_witness_sha256 == enroll.commitment
    with pytest.raises(ValueError, match="A03_BRAIN_OWNER_ROOM_UNPROVEN"):
        doorbell.A03OwnerRoomAnchor.from_witness(replace(enroll), native_run_sha256="f"*64,
            source_sha="e"*40, document_sha256=enroll.document_sha256)
    for key, value in (("native_run_sha256", "9"*64), ("source_sha", "9"*40), ("document_sha256", "9"*64)):
        scope = dict(native_run_sha256="f"*64, source_sha="e"*40, document_sha256=enroll.document_sha256)
        scope[key] = value
        with pytest.raises(ValueError):
            doorbell.A03OwnerRoomAnchor.from_witness(enroll, **scope)
    assert not hasattr(anchor, "account_id")
    assert replace(anchor, enrollment_witness_sha256="9"*64).commitment != anchor.commitment
    # Same URL still visible in the old tab, but never used to witness the new one.
    original.evaluate = forbidden
    def read_fresh(page):
        checks.append(True)
        if case == "target-drift": page.target = "3"*32
        if case == "clock-drift": page.clock += 1
        if case == "route-drift": page.url = url + "/wrong"
        if case == "foreign-context": browser.contexts = [SimpleNamespace(pages=[page])]
        if case == "literal-account": return None  # actual JS exercises this separately
        if case == "wrong-body" or (case == "changed-body" and len(checks) > 1): return "wrong"
        return "đã mở"
    fresh = page_of("2"*32, 101, read_fresh)
    if case != "missing-page": context.pages.append(fresh)
    document = hashlib.sha256(f"{'a'*32}:{'2'*32}:{float(101).hex()}".encode("ascii")).hexdigest()
    tab = doorbell._FreshProjectTab("a"*32, "2"*32, "0"*64 if case == "wrong-document" else document, fresh, url)
    def revalidate():
        if case == "revoked" and checks: raise ValueError("OWNER_REVOKED")
    observed, code = adapter._observe_owned_dot_owner_room_commitment(
        binding=replace(binding, generation=0) if case == "wrong-binding" else binding,
        browser=browser, tab=tab, anchor=anchor, native_run_sha256="d"*64, source_sha="c"*40,
        revalidate=revalidate,
    )
    fresh_scope = dict(native_run_sha256="d"*64, source_sha="c"*40, document_sha256=document)
    assert not anchor.matches(enroll, **fresh_scope)  # old live witness is not proof of a new document
    if case == "ready":
        assert code == "OWNER_ROOM_WITNESSED" and anchor.matches(observed, **fresh_scope)
        assert len(checks) == 2 and not anchor.matches(replace(observed), **fresh_scope)
        assert not replace(anchor, owner_body_sha256="0"*64).matches(observed, **fresh_scope)
        for field in fresh_scope:
            changed = dict(fresh_scope); changed[field] = "0" * (40 if field == "source_sha" else 64)
            assert not anchor.matches(observed, **changed)
    else:
        assert observed is None and code == "A03_BRAIN_OWNER_ROOM_UNPROVEN"
        if case in ("wrong-binding", "missing-page", "wrong-document"):
            assert not checks


def _run_dot_real_dom(program, **fixture):
    """Execute production Dot JS scripts against a real tree-structured DOM harness in Node."""
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js not installed in this Python environment")
    harness = r"""
const args = input.args;
globalThis.location = {href: args.url};
Object.defineProperty(globalThis, 'performance', {value: {timeOrigin: args.documentClock}, configurable: true});

const splitSelector = (sel, sep) => {
  const parts = [];
  let depth = 0, quote = null, cur = '';
  for (let i = 0; i < sel.length; i++) {
    const ch = sel[i];
    if (quote) {
      cur += ch;
      if (ch === quote && sel[i - 1] !== '\\') quote = null;
      continue;
    }
    if (ch === '"' || ch === "'") { quote = ch; cur += ch; continue; }
    if (ch === '(' || ch === '[') { depth++; cur += ch; continue; }
    if (ch === ')' || ch === ']') { depth--; cur += ch; continue; }
    if (depth === 0 && ((sep === ',' && ch === ',') || (sep === ' ' && /\s/.test(ch)))) {
      if (cur.trim()) parts.push(cur.trim());
      cur = '';
      continue;
    }
    cur += ch;
  }
  if (cur.trim()) parts.push(cur.trim());
  return parts;
};

const matchCompound = (el, compound) => {
  if (!el || el.nodeType !== 1) return false;
  let i = 0;
  const n = compound.length;
  while (i < n) {
    const ch = compound[i];
    if (ch === '*') { i++; continue; }
    if (ch === '.') {
      let j = i + 1;
      while (j < n && /[A-Za-z0-9_-]/.test(compound[j])) j++;
      const cls = compound.slice(i + 1, j);
      if (!el._classes.has(cls)) return false;
      i = j;
      continue;
    }
    if (ch === '#') {
      let j = i + 1;
      while (j < n && /[A-Za-z0-9_-]/.test(compound[j])) j++;
      if (el.id !== compound.slice(i + 1, j)) return false;
      i = j;
      continue;
    }
    if (ch === '[') {
      let j = i + 1, quote = null;
      while (j < n) {
        if (quote) { if (compound[j] === quote && compound[j - 1] !== '\\') quote = null; }
        else if (compound[j] === '"' || compound[j] === "'") quote = compound[j];
        else if (compound[j] === ']') break;
        j++;
      }
      const expr = compound.slice(i + 1, j).trim();
      const m = /^([A-Za-z0-9_-]+)(?:\s*(\^=|\*=|=)\s*(?:"([^"]*)"|'([^']*)'|([^\s\]]+))(?:\s+([iI]))?)?$/.exec(expr);
      if (!m) throw Error('unsupported attr selector: ' + expr);
      const attrVal = el.getAttribute(m[1]);
      if (attrVal === null) return false;
      if (m[2]) {
        let want = m[3] ?? m[4] ?? m[5] ?? '';
        let actual = attrVal;
        if (m[6]) { want = want.toLowerCase(); actual = actual.toLowerCase(); }
        if (m[2] === '=' && actual !== want) return false;
        if (m[2] === '^=' && !actual.startsWith(want)) return false;
        if (m[2] === '*=' && !actual.includes(want)) return false;
      }
      i = j + 1;
      continue;
    }
    if (ch === ':') {
      let j = i + 1;
      while (j < n && /[A-Za-z0-9_-]/.test(compound[j])) j++;
      const pseudo = compound.slice(i + 1, j);
      if (compound[j] === '(') {
        let k = j + 1, depth = 1, quote = null;
        while (k < n && depth > 0) {
          if (quote) { if (compound[k] === quote && compound[k - 1] !== '\\') quote = null; }
          else if (compound[k] === '"' || compound[k] === "'") quote = compound[k];
          else if (compound[k] === '(') depth++;
          else if (compound[k] === ')') depth--;
          k++;
        }
        const inner = compound.slice(j + 1, k - 1).trim();
        if (pseudo === 'not') {
          if (matchSelector(el, inner)) return false;
        } else if (pseudo === 'has') {
          if (!el.querySelector(inner)) return false;
        } else if (pseudo === 'is') {
          if (!matchSelector(el, inner)) return false;
        } else {
          throw Error('unsupported pseudo: :' + pseudo);
        }
        i = k;
        continue;
      }
      if (pseudo === 'disabled') {
        if (!el.disabled) return false;
      } else {
        throw Error('unsupported pseudo: :' + pseudo);
      }
      i = j;
      continue;
    }
    let j = i;
    while (j < n && /[A-Za-z0-9_-]/.test(compound[j])) j++;
    if (j === i) throw Error('unsupported selector token at ' + compound.slice(i));
    const tag = compound.slice(i, j).toUpperCase();
    if (el.tagName !== tag) return false;
    i = j;
  }
  return true;
};

const matchComplex = (el, complex) => {
  const parts = splitSelector(complex, ' ');
  if (!parts.length || !matchCompound(el, parts[parts.length - 1])) return false;
  let cur = el.parentElement;
  for (let idx = parts.length - 2; idx >= 0; idx--) {
    while (cur && !matchCompound(cur, parts[idx])) cur = cur.parentElement;
    if (!cur) return false;
    cur = cur.parentElement;
  }
  return true;
};

const matchSelector = (el, sel) => splitSelector(sel, ',').some(part => matchComplex(el, part));

class TextNode {
  constructor(text) {
    this.nodeType = 3;
    this.textContent = text;
    this.parentElement = null;
  }
}

class ElementNode {
  constructor(tag, attrs = {}, style = {}) {
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this._attrs = {};
    this._classes = new Set();
    this.childNodes = [];
    this.parentElement = null;
    this.style = {visibility: 'visible', display: 'block', opacity: '1', pointerEvents: 'auto', contentVisibility: 'visible', ...style};
    this.disabled = false;
    this.files = [];
    this.value = undefined;
    this.rect = {left: 0, top: 0, width: 100, height: 24};
    this._hrefProp = undefined;
    for (const [k, v] of Object.entries(attrs)) this.setAttribute(k, v);
  }
  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
  get lastChild() { return this.childNodes.at(-1) ?? null; }
  get id() { return this._attrs.id ?? ''; }
  set id(v) { this.setAttribute('id', v); }
  get isContentEditable() {
    if (this._isContentEditable !== undefined) return this._isContentEditable;
    return this.getAttribute('contenteditable') === 'true';
  }
  set isContentEditable(v) { this._isContentEditable = v; }
  get href() {
    if (this._hrefProp !== undefined) return this._hrefProp;
    const raw = this.getAttribute('href');
    if (raw === null) return '';
    if (raw.startsWith('/') && !raw.startsWith('//')) return 'https://chatgpt.com' + raw;
    if (/^https?:\/\/[^/\s]+$/.test(raw)) return raw + '/';
    return raw;
  }
  set href(v) { this._hrefProp = v; }
  setAttribute(name, val) {
    const s = String(val);
    this._attrs[name] = s;
    if (name === 'class') {
      this._classes = new Set(s.split(/\s+/).filter(Boolean));
    } else if (name === 'disabled') {
      this.disabled = true;
    }
  }
  removeAttribute(name) {
    delete this._attrs[name];
    if (name === 'class') this._classes.clear();
    if (name === 'disabled') this.disabled = false;
  }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this._attrs, name) ? this._attrs[name] : null;
  }
  appendChild(child) {
    if (child.parentElement) child.parentElement.removeChild(child);
    child.parentElement = this;
    this.childNodes.push(child);
    return child;
  }
  removeChild(child) {
    const idx = this.childNodes.indexOf(child);
    if (idx >= 0) {
      this.childNodes.splice(idx, 1);
      child.parentElement = null;
    }
    return child;
  }
  replaceChildren(...nodes) {
    for (const old of [...this.childNodes]) this.removeChild(old);
    for (const node of nodes) this.appendChild(node);
  }
  get textContent() {
    return this.childNodes.map(c => c.textContent).join('');
  }
  set textContent(val) {
    this.replaceChildren(...(val === '' ? [] : [new TextNode(String(val))]));
  }
  get innerText() {
    return this.textContent;
  }
  contains(other) {
    for (let cur = other; cur; cur = cur.parentElement) {
      if (cur === this) return true;
    }
    return false;
  }
  matches(sel) {
    return matchSelector(this, sel);
  }
  closest(sel) {
    for (let cur = this; cur; cur = cur.parentElement) {
      if (matchSelector(cur, sel)) return cur;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = node => {
      for (const child of node.childNodes) {
        if (child.nodeType === 1) {
          if (matchSelector(child, sel)) out.push(child);
          walk(child);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] ?? null;
  }
  getClientRects() {
    for (let cur = this; cur; cur = cur.parentElement) {
      if (cur.style.display === 'none' || cur.getAttribute('hidden') !== null) return [];
    }
    return this.rect.width > 0 || this.rect.height > 0 ? [this.rect] : [];
  }
  getBoundingClientRect() {
    return this.rect;
  }
  focus() {
    document.activeElement = this;
  }
}

const el = (tag, attrs = {}, children = [], style = {}) => {
  const node = new ElementNode(tag, attrs, style);
  for (const child of children) {
    node.appendChild(typeof child === 'string' ? new TextNode(child) : child);
  }
  return node;
};
const txt = s => new TextNode(s);

const html = el('html');
const body = el('body');
html.appendChild(body);
let hitOverride = new Map();
globalThis.getComputedStyle = node => node.style;
globalThis.document = {
  readyState: 'complete',
  activeElement: null,
  documentElement: html,
  body,
  querySelectorAll: sel => html.querySelectorAll(sel),
  querySelector: sel => html.querySelector(sel),
  elementFromPoint(x, y) {
    for (const [target, hit] of hitOverride.entries()) {
      const r = target.getBoundingClientRect();
      if (x >= r.left && x <= r.left + r.width && y >= r.top && y <= r.top + r.height) return hit;
    }
    const all = html.querySelectorAll('*');
    for (let i = all.length - 1; i >= 0; i--) {
      const cur = all[i];
      if (!cur.getClientRects().length) continue;
      const r = cur.getBoundingClientRect();
      if (x >= r.left && x <= r.left + r.width && y >= r.top && y <= r.top + r.height) return cur;
    }
    return body;
  },
  createRange: () => ({selectNodeContents() {}, collapse() {}}),
  execCommand: () => false,
};
globalThis.window = {getSelection: () => ({removeAllRanges() {}, addRange() {}})};
"""
    result = subprocess.run(
        [node, "-e", "const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8')); eval(input.program)"],
        input=json.dumps({"program": harness + program, **fixture}),
        text=True, capture_output=True, timeout=45,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr[:1500])
    return result.stdout


def test_non_dot_scripts_remain_byte_identical_to_base_golden_hashes():
    expected_sha256 = {
        "_PROJECT_LINK_NORMALIZATION": "0d0d66639ea31560675e9ab6d31a7ea7f3d6797b32e866b627cb1ae731fc6645",
        "_GUARD": "bf3584ebb99826035a658356372bde9c6f0e64d39a757624350e91110df46a79",
        "_PROJECT_LINK_EVIDENCE": "95978586fc1f540b1f0b4b11c89e2ac0ddce5a4668ee254e8e7ac1179208a7eb",
        "_PROJECT_ALIAS_ASSOCIATION": "4d00789933b7092056ac37b7e39d3ab1b0c46fae1e196f345c5268782f3bd15b",
        "_PROJECT_BUBBLE_CANDIDATES": "93670d3c8859c9b4730431848b35a3764625ee2c38bdd0378e01e92da9f3677e",
        "_CHECK_BODY": "1d2227a8ee0b01a08df7c5b2aae82d327c8d3b813e05d0c59e85de28a9ed3462",
        "_CHECK": "79c53a3a3a7ad9786fe87ead861427c10e1165a305a6cb95720006c8e98df082",
        "_INSERT_BODY": "09bcd658bcd2a5990629bbf34eb8ca461e74a9f49beffa6429ed1330dae2d2e0",
        "_INSERT": "8339049d032837eb8f5ea9ea0ed8eb8a7ab727918957e77e208e31128a851d1b",
        "_READY_BODY": "075ce3a8bb5e6947f9b418a22634170dbac2c0faa2177fc875856735ef6da2a6",
        "_READY": "5fea210824e53bd870ff0e6c70269a1d4fa64a668cad439eb93ed1e3c4fcbd90",
        "_PROJECT_NATIVE_READY_STATUS_BODY": "0d8494618199d938c9781ea18bbe54c205e9b7cb8d811b5e1107b58e3d2c941a",
        "_PROJECT_NATIVE_READY_STATUS": "809e593cb5e1710bc014ca65fdab63b80d561796347003b3b4d49f59ed0d4757",
        "_CLICK_BODY": "8138416e7916d2cec442f2d1b301f70c9430b9e6c72ac0646436e80cf32e3507",
        "_CLICK": "a0d3944534a61c39714f4be4511b10345ff40f08b1ff95b0453aacfea5c8289f",
        "_PROJECT_NATIVE_BUTTON_BODY": "875566583ccdd94daa8867222d6d1b727d2fea622246133afaa15f37caf61016",
        "_PROJECT_NATIVE_BUTTON": "ce71fc78861f764143bbabaf1ae3dd08c626db5d09b4f0169a84c54dc2bc099a",
        "_PROJECT_NATIVE_BUTTON_CURRENT": "c9697b6ad4d4daf6480a1cee717e79fdc65a1d15a8243e1f803519de37db885d",
        "_PROJECT_AGY_ACTION": "bab1b05dd1568395917c84f7057491bd73d8f9d401ac8bbd6129e23ed9a36ee3",
        "_PROVE": "b5945a74c60de45cc7e77e282d03b8f624f4c6a61e962e79794e1faa00518de1",
        "_PRE_STAGE_REFS_BODY": "5c8039edee917487721d92de126533e4c4ad6b5066ea01c5f48975c1b6d53a85",
        "_PRE_STAGE_REFS": "93e555524dd8b7c2b504d405c9e1cbf210c8297606c474b902bf7b83f8c7662f",
        "_PROJECT_RECOVERY_PROBE": "c8248ba856a8a5971c0987312c152579f19f55ae4937bcdb36e552d356bb6f16",
        "_AGY_SURFACE_READY": "2d5ae080989b0f3fd99c95d8ea3b69a0700391a24319bfa153934c2ab2188ea3",
        "_EXISTING_USER_TURN": "35ec5e406dfa1125e26708e7ba1127d2fa3f31f5e928fa94a591e8fbe6328144",
        "_PROJECT_COMPETING_TURN": "28deebea235428ce6d80ff73d4a605067e07e29e08c35a05a71de7d75c0bed03",
        "_PROJECT_DRAFT_DOM": "d16610fea207d796870197e2fa9073fe6acb40e4c0b9c862c2b8dfa8de24cc3a",
        "_PROJECT_HAS_DRAFT": "5e85aa07a421adc76a9f792b1e064253abf373d8bf96306b484aadb7479cea48",
        "_PROJECT_DRAFT_PRESENT": "9df0ab6a09534e8c9fa486d6456b6cc5574f920539bf835942c26fe2bc210cc2",
        "_PROJECT_ASSISTANT_DECISION": "f7fadea3d1970ef784278a5f27c682904156670f0918161c39db458c94980355",
        "_OBSERVER_CHECK": "0d12095f5e4ea0a356e828169b383c0eb08efc1304acbc5aa5848fc6f7e9942d",
        "_SEARCH_MARKER": "a46db790415f7f21ceb0c875a68fac996a3b2f39971d1bd03d62fe91a25f874c",
        "_CHAT_A_READ_ONLY_SURFACE": "fc6bb86a77bb544fd5acd17558da77dbc3af652bb0d52dd8d95f604352971bbe",
        "_WH03_TEST_SIGNAL_DOM": "ff8905620082095777c96c469850c60b76781ad0d7606bdaab4997384757b467",
        "_WH03_COMMITTED_SIGNAL_DOM": "aa6b47102a152346372f49ec34926703ce25cbb39a6789e2785966f0f21f0cb9",
    }
    for name, digest in expected_sha256.items():
        script = getattr(doorbell, name)
        assert hashlib.sha256(script.encode("utf-8")).hexdigest() == digest, name
        for dot_token in (
            "sameRefs", "refsOk", "dotTarget", "AMBIGUOUS DOT TURN",
            "CalpicoMessage", "thread-pane", "data-dot-composer", "dotInventory",
        ):
            assert dot_token not in script, (name, dot_token)
    assert doorbell._guard_script(dot=False) == doorbell._GUARD
    assert doorbell._guard_script(dot=True) == doorbell._DOT_GUARD


def test_dot_dom_guards_nonempty_history_and_strict_new_turn_proof():
    fake_dot_url = f"https://chatgpt.com/dots/{'a' * 64}~{'b' * 32}"
    project_home = f"https://chatgpt.com/g/{doorbell._OWNER_PROJECT_ID}/project"

    program = r"""
const canon = v => (v && typeof v === 'object' && !Array.isArray(v))
  ? Object.fromEntries(Object.keys(v).sort().map(k => [k, canon(v[k])]))
  : Array.isArray(v) ? v.map(canon) : v;
const assertEq = (actual, expected, label) => {
  if (JSON.stringify(canon(actual)) !== JSON.stringify(canon(expected)))
    throw Error(`${label}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
};
const check = eval(input.check);
const refsFn = eval(input.refs);
const insert = eval(input.insert);
const ready = eval(input.ready);
const nativeButton = eval(input.nativeButton);
const nativeButtonCurrent = eval(input.nativeButtonCurrent);
const nativeStatus = eval(input.nativeStatus);
const prove = eval(input.prove);
const projCheck = eval(input.projCheck);
const projInsert = eval(input.projInsert);
const projReady = eval(input.projReady);
const projNativeStatus = eval(input.projNativeStatus);
const projProve = eval(input.projProve);
const projAgy = eval(input.projAgy);

const makeFullId = (suffixHex, prefixA = '1'.repeat(32), prefixB = '2'.repeat(32)) =>
  `${prefixA}~${prefixB}~CalpicoMessage~Sentinel_${suffixHex}`;
const makeRow = ({fullId, isSelf = true, dotMessage = false, textNodes = null, bodyId = undefined, extraRowAttrs = {}, extraBodyAttrs = {}}) => {
  const actualBodyId = bodyId === undefined ? fullId : bodyId;
  const rowAttrs = {class: isSelf ? 'message-row self' : 'message-row', ...extraRowAttrs};
  if (fullId !== null) rowAttrs['data-message-id'] = fullId;
  if (dotMessage) rowAttrs['data-dot-message'] = '';
  const bodyAttrs = {class: 'message-body', ...extraBodyAttrs};
  if (actualBodyId !== null) bodyAttrs['data-message-id'] = actualBodyId;
  const msgText = el('div', {class: 'message-text', 'data-dot-selectable-message': 'true'}, textNodes ?? [txt('earlier message')]);
  const msgBody = el('div', bodyAttrs, [msgText]);
  const row = el('article', rowAttrs, [msgBody]);
  return {row, body: msgBody, textEl: msgText};
};

const buildDotTree = ({vietnameseSend = false} = {}) => {
  body.replaceChildren();
  hitOverride.clear();
  const outerMain = el('main', {class: 'shell-main'});
  const threadMain = el('main', {class: 'thread-pane', 'data-codex-composer-reference-drop-target': ''});
  const messageList = el('div', {class: 'message-list'});
  const composerWrap = el('div', {class: 'composer-wrap'});
  const roleHost = el('div', {'data-role': 'composer-host'});
  const fileInput = el('input', {type: 'file'}, [], {display: 'none'});
  fileInput.files = [];
  const markedRoot = el('div', {'data-codex-composer-root': '', 'data-dot-composer': ''});
  const footer = el('div', {'data-composer-footer-responsive': '', 'data-composer-rows': '1'});
  const markdown = el('div', {'data-composer-markdown': ''});
  const editor = el('div', {contenteditable: 'true', role: 'textbox', 'aria-multiline': 'true'});
  editor.rect = {left: 0, top: 200, width: 300, height: 40};
  const sendBtn = vietnameseSend
    ? el('button', {type: 'button', 'aria-label': 'G\u1eedi tin nh\u1eafn'}, [el('svg', {class: 'icon-primary-action'})])
    : el('button', {type: 'button', 'data-testid': 'send-button'});
  sendBtn.disabled = true;
  sendBtn.rect = {left: 320, top: 200, width: 36, height: 36};

  markdown.appendChild(editor);
  footer.appendChild(markdown);
  footer.appendChild(sendBtn);
  markedRoot.appendChild(footer);
  roleHost.appendChild(fileInput);
  roleHost.appendChild(markedRoot);
  composerWrap.appendChild(roleHost);
  threadMain.appendChild(messageList);
  threadMain.appendChild(composerWrap);
  outerMain.appendChild(threadMain);
  body.appendChild(outerMain);

  document.execCommand = (cmd, _ui, text) => {
    if (cmd !== 'insertText') return false;
    editor.replaceChildren(...text.split('\n').map(line => el('p', {}, [txt(line)])));
    sendBtn.disabled = false;
    return true;
  };
  return {outerMain, threadMain, messageList, composerWrap, roleHost, fileInput, markedRoot, footer, markdown, editor, sendBtn};
};

// 1. Empty-history Dot thread with realistic 2 nested mains + non-form composer + disabled Send.
let dom = buildDotTree();
assertEq(check(args), 'READY', 'empty dot thread preflight ready with disabled send');
assertEq(refsFn(args), [], 'empty dot prior inventory');
// Native Chromium on a truly empty editor keeps the first line as a text
// node, then wraps later lines in DIV siblings.
document.execCommand = (cmd, _ui, text) => {
  if (cmd !== 'insertText') return false;
  const [first, ...rest] = text.split('\n');
  dom.editor.replaceChildren(txt(first), ...rest.map(line => el('div', {}, [txt(line)])));
  dom.sendBtn.disabled = false;
  return true;
};
assertEq(insert(args), 'DOT_INSERT_STAGED_EXACT', 'insert succeeds on empty-history dot composer');
dom.editor.appendChild(txt('unexpected trailing content'));
assertEq(ready(args), false, 'unexpected inline content after native line blocks cannot send');
dom.editor.removeChild(dom.editor.childNodes[dom.editor.childNodes.length - 1]);
assertEq(ready(args), true, 'ready succeeds on empty-history dot composer');
assertEq(nativeStatus(args), 'READY', 'native status ready on empty-history dot');
assertEq(nativeButton(args) === dom.sendBtn, true, 'exact send button handle selected');
assertEq(nativeButtonCurrent(dom.sendBtn, args), true, 'current send button validated');
assertEq(nativeButtonCurrent(el('button', {'data-testid': 'send-button'}), args), false, 'foreign button rejected');
// Clear composer after simulated native click and mount fresh matching owner row.
dom.editor.replaceChildren();
dom.sendBtn.disabled = true;
const freshHex0 = 'a0'.repeat(16);
const freshFull0 = makeFullId(freshHex0);
const freshRow0 = makeRow({fullId: freshFull0, isSelf: true, textNodes: [txt(args.text)]});
dom.messageList.appendChild(freshRow0.row);
assertEq(prove(args), `Sentinel_${freshHex0}`, 'fresh turn projected to Sentinel_<32hex> on empty-history dot');
assertEq(prove(args).includes('CalpicoMessage'), false, 'raw full id never exposed');

// 2. Non-empty baseline with grouped self + assistant rows (legitimate duplicate article+body IDs) and Vietnamese Send.
dom = buildDotTree({vietnameseSend: true});
const selfHex1 = '01'.repeat(16);
const selfHex2 = '02'.repeat(16);
const asstHex1 = '03'.repeat(16);
const asstHex2 = '04'.repeat(16);
const groupSelf = el('div', {class: 'message-group self'}, [
  makeRow({fullId: makeFullId(selfHex1), isSelf: true, textNodes: [txt('owner baseline 1')]}).row,
  makeRow({fullId: makeFullId(selfHex2), isSelf: true, textNodes: [txt('owner baseline 2')]}).row,
]);
const groupAsst = el('div', {class: 'message-group assistant'}, [
  makeRow({fullId: makeFullId(asstHex1), isSelf: false, dotMessage: true, textNodes: [txt('assistant reply 1')]}).row,
  makeRow({fullId: makeFullId(asstHex2), isSelf: false, dotMessage: true, textNodes: [txt('assistant reply 2')]}).row,
]);
dom.messageList.appendChild(groupSelf);
dom.messageList.appendChild(groupAsst);

assertEq(check(args), 'READY', 'non-empty grouped dot thread preflight ready');
const snap = refsFn(args).sort();
assertEq(snap, [
  `Sentinel_${selfHex1}`, `Sentinel_${selfHex2}`,
  `Sentinel_${asstHex1}`, `Sentinel_${asstHex2}`,
].sort(), 'projected prior inventory captures union of canonical USER and same-room positive assistant rows');
args.standbyRefs = snap;
args.priorRefs = snap;

// 2b. Unrelated positive assistant decorations (image/reply/loading/presentation IDs) do not block composer or pollute priorRefs.
const decoratedAsst = el('article', {class: 'message-row', 'data-dot-message': ''}, [
  el('button', {
    type: 'button', class: 'reply-reference reply-chain-reference',
    'data-message-id': makeFullId(selfHex1),
  }, [txt('quoted user turn')]),
  el('div', {class: 'message-body'}, [
    el('div', {class: 'message-text', 'data-dot-selectable-message': 'true'}, [txt('assistant with decorations')]),
    el('div', {class: 'custom-image-wrap'}, [
      el('div', {'data-message-id': 'asst-image-loading-1', 'data-attachment-id': 'opaque-loading'}),
      el('button', {type: 'button', 'data-message-id': makeFullId('99'.repeat(16))}, [txt(args.text)]),
    ]),
  ]),
  el('div', {class: 'message-body'}, [el('span', {'data-message-id': 'reply-preview-opaque'})]),
]);
dom.messageList.appendChild(decoratedAsst);
assertEq(check(args), 'READY', 'unrelated positive assistant decorations do not block composer preflight');
assertEq(check({...args, snapshotRefs: true}).sort(), snap, 'assistant decorations do not alter priorRefs union');
assertEq(refsFn(args).sort(), snap, 'assistant decorations do not add presentation/reply IDs to priorRefs');

// Positive explicit assistant author alias (normalized case/whitespace) with canonical ID enters priorRefs.
const aliasAsstHex = '05'.repeat(16);
const aliasAsstRow = makeRow({
  fullId: makeFullId(aliasAsstHex), isSelf: false, dotMessage: false,
  extraRowAttrs: {'data-message-author-role': ' ASSISTANT '},
  textNodes: [txt('explicit assistant alias')],
});
dom.messageList.appendChild(aliasAsstRow.row);
assertEq(check(args), 'READY', 'recognized explicit assistant role alias passes preflight');
assertEq(refsFn(args).sort(), [...snap, `Sentinel_${aliasAsstHex}`].sort(), 'canonical positive explicit assistant ref enters priorRefs');
dom.messageList.removeChild(aliasAsstRow.row);

// Possible USER aliases, normalized uppercase/whitespace roles, unknown owner-like aliases, unmarked rows,
// contradictory .self roles, and user/ref collisions hidden inside assistant scope MUST fail closed.
const divSelfAlias = el('div', {class: 'message-row self', 'data-message-id': makeFullId('88'.repeat(16))}, [txt(args.text)]);
dom.messageList.appendChild(divSelfAlias);
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_INVENTORY_ROW_SCOPE', 'non-article .message-row.self alias rejected');
dom.messageList.removeChild(divSelfAlias);

for (const [label, attrs] of [
  ['lowercase-user-role', {'data-message-author-role': 'user'}],
  ['uppercase-whitespace-user-role', {'data-message-author-role': ' USER '}],
  ['mixedcase-turn-user', {'data-turn': ' User '}],
  ['uppercase-author-role', {'data-author-role': 'USER'}],
  ['whitespace-author-user', {'data-author': '  user  '}],
  ['sender-role-user', {'data-sender-role': ' USER '}],
  ['data-role-user-whitespace', {'data-role': ' USER '}],
  ['unknown-owner-alias', {'data-author': 'OWNER'}],
  ['unknown-human-alias', {'data-author-role': ' human '}],
  ['unknown-self-role', {'data-role': ' SELF '}],
  ['unknown-empty-author', {'data-message-author-role': '   '}],
  ['dot-msg-contradicted-by-uppercase-user', {'data-dot-message': '', 'data-message-author-role': ' USER '}],
  ['dot-msg-contradicted-by-owner-alias', {'data-dot-message': '', 'data-author': 'owner'}],
  ['arbitrary-unmarked-non-self-row', {}],
]) {
  const badNonSelf = el('article', {class: 'message-row', ...attrs}, [txt('alias')]);
  dom.messageList.appendChild(badNonSelf);
  assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_INVENTORY_AUTHOR', `non-self ${label} rejected`);
  dom.messageList.removeChild(badNonSelf);
}

// Decoration control carrying [data-dot-message] cannot confer assistant authority on an unmarked row.
const fakeDecoAuthority = el('article', {class: 'message-row'}, [
  el('button', {
    type: 'button', class: 'reply-reference reply-chain-reference',
    'data-dot-message': '', 'data-message-id': makeFullId(selfHex1),
  }, [txt('quoted')]),
]);
dom.messageList.appendChild(fakeDecoAuthority);
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_INVENTORY_AUTHOR', 'decoration marker cannot confer assistant author');
dom.messageList.removeChild(fakeDecoAuthority);

// Contradictory .self roles (normalized case/whitespace and unknown owner-like roles) MUST fail closed.
for (const [label, extraAttrs] of [
  ['self-whitespace-assistant', {'data-message-author-role': ' ASSISTANT '}],
  ['self-data-role-assistant', {'data-role': ' Assistant '}],
  ['self-sender-assistant', {'data-sender-role': 'assistant'}],
  ['self-turn-system', {'data-turn': ' SYSTEM '}],
  ['self-author-unknown', {'data-author': 'owner'}],
]) {
  const badSelf = makeRow({fullId: makeFullId('87'.repeat(16)), isSelf: true, extraRowAttrs: extraAttrs, textNodes: [txt('self')]});
  dom.messageList.appendChild(badSelf.row);
  assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_INVENTORY_AUTHOR', `contradictory ${label} rejected`);
  dom.messageList.removeChild(badSelf.row);
}

const asstBubbleAlias = el('article', {class: 'message-row', 'data-dot-message': ''}, [el('div', {'data-user-message-bubble': ''}, [txt('alias')])]);
dom.messageList.appendChild(asstBubbleAlias);
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_INVENTORY_AUTHOR', 'non-self row with user bubble alias rejected');
dom.messageList.removeChild(asstBubbleAlias);

const asstTurnIdAlias = el('article', {class: 'message-row', 'data-dot-message': ''}, [el('span', {'data-turn-id': 'turn-1'})]);
dom.messageList.appendChild(asstTurnIdAlias);
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_INVENTORY_STRAY_ID', 'data-turn-id inside positive assistant row rejected');
dom.messageList.removeChild(asstTurnIdAlias);

const asstCollidingUserId = el('article', {class: 'message-row', 'data-dot-message': '', 'data-message-id': makeFullId(selfHex1, '9'.repeat(32), '8'.repeat(32))});
dom.messageList.appendChild(asstCollidingUserId);
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_INVENTORY_AMBIGUOUS', 'positive assistant row colliding with canonical USER ref rejected');
dom.messageList.removeChild(asstCollidingUserId);

// Hidden USER or canonical assistant ref collision inside positive assistant scope MUST fail closed as AMBIGUOUS.
const hiddenUserCollision = el('div', {'data-message-id': makeFullId(selfHex1)});
decoratedAsst.appendChild(hiddenUserCollision);
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_INVENTORY_AMBIGUOUS', 'USER fullId hidden in positive assistant scope rejected');
decoratedAsst.removeChild(hiddenUserCollision);

const hiddenAsstCollision = el('button', {type: 'button', 'data-message-id': makeFullId(asstHex1)});
decoratedAsst.appendChild(hiddenAsstCollision);
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_INVENTORY_AMBIGUOUS', 'canonical assistant ref hidden in non-reply button rejected');
decoratedAsst.removeChild(hiddenAsstCollision);

const hiddenRawTurnId = el('div', {'data-message-id': makeFullId('98'.repeat(16))});
decoratedAsst.appendChild(hiddenRawTurnId);
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_INVENTORY_STRAY_ID', 'non-presentation turn ID hidden in positive assistant div rejected');
decoratedAsst.removeChild(hiddenRawTurnId);

const foreignAsstRow = makeRow({
  fullId: makeFullId('97'.repeat(16), '9'.repeat(32), '8'.repeat(32)),
  isSelf: false, dotMessage: true, textNodes: [txt('foreign room assistant')],
});
dom.messageList.appendChild(foreignAsstRow.row);
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_INVENTORY_ROW_ID', 'foreign-room assistant row rejected');
dom.messageList.removeChild(foreignAsstRow.row);

dom.messageList.removeChild(decoratedAsst);

// 3. Forbidden authority / route / clock / document readiness checks across ALL 8 Dot scripts.
for (const badArgs of [
  {...args, project: true},
  {...args, dotTarget: false},
  {...args, nativeProjectSend: false},
  {...args, documentClock: 0},
]) {
  assertEq(check(badArgs), 'SURFACE_UNPROVEN', 'dot check rejects forbidden authority');
  assertEq(refsFn(badArgs), false, 'dot refs rejects forbidden authority');
  assertEq(insert(badArgs), 'DOT_INSERT_INITIAL_AUTHORITY', 'dot insert rejects forbidden authority');
  assertEq(ready(badArgs), false, 'dot ready rejects forbidden authority');
  assertEq(nativeStatus(badArgs), 'SURFACE_UNPROVEN', 'dot nativeStatus rejects forbidden authority');
  assertEq(nativeButton(badArgs), null, 'dot nativeButton rejects forbidden authority');
  assertEq(nativeButtonCurrent(dom.sendBtn, badArgs), false, 'dot nativeButtonCurrent rejects forbidden authority');
  assertEq(prove(badArgs), false, 'dot prove rejects forbidden authority');
}
location.href = args.url + '/';
assertEq(check(args), 'TARGET_PAGE_CHANGED', 'trailing slash rejected');
assertEq(refsFn(args), false, 'trailing slash blocks refs');
assertEq(prove(args), false, 'trailing slash blocks prove');
location.href = args.url;

Object.defineProperty(globalThis, 'performance', {value: {timeOrigin: args.documentClock + 1}, configurable: true});
assertEq(check(args), 'TARGET_PAGE_CHANGED', 'stale document clock rejected');
assertEq(refsFn(args), false, 'stale document clock blocks refs');
Object.defineProperty(globalThis, 'performance', {value: {timeOrigin: args.documentClock}, configurable: true});

document.readyState = 'interactive';
const unrelatedProgress = el('div', {role: 'progressbar'});
dom.threadMain.appendChild(unrelatedProgress);
assertEq(check(args), 'READY', 'a ready composer and history do not depend on page-wide loading');
assertEq(check({...args, snapshotRefs: true}), snap, 'one browser observation includes the verified refs');
assertEq(refsFn(args), snap, 'unrelated progress does not invalidate the history');
dom.threadMain.removeChild(unrelatedProgress);
document.readyState = 'complete';

// 4. Irrelevant layout mains are allowed; the actual Dot thread must stay unique.
const siblingMain = el('main', {class: 'foreign-sibling'});
body.appendChild(siblingMain);
assertEq(check(args), 'READY', 'unrelated layout main does not block the Dot thread');
body.removeChild(siblingMain);

body.removeChild(dom.outerMain);
body.appendChild(dom.threadMain);
body.appendChild(siblingMain);
assertEq(check(args), 'READY', 'unrelated sibling main does not block the Dot thread');
body.removeChild(siblingMain);
assertEq(check(args), 'READY', '1 visible unique thread main accepted');
const nestedChildMain = el('main', {class: 'unexpected-inner'});
dom.threadMain.appendChild(nestedChildMain);
assertEq(check(args), 'READY', 'non-thread nested main is incidental layout');
dom.threadMain.removeChild(nestedChildMain);
dom.outerMain.replaceChildren(dom.threadMain);
body.replaceChildren(dom.outerMain);

const dupThread = el('main', {class: 'thread-pane', 'data-codex-composer-reference-drop-target': ''});
dom.outerMain.appendChild(dupThread);
assertEq(check(args), 'SURFACE_UNPROVEN', 'ambiguous inner thread-pane main rejected');
assertEq(check({...args, snapshotSurfaceDetails:true}), 'DOT_SURFACE_THREAD', 'closed thread diagnosis only');
dom.outerMain.removeChild(dupThread);

dom.threadMain.removeAttribute('data-codex-composer-reference-drop-target');
assertEq(check(args), 'SURFACE_UNPROVEN', 'foreign main without dot drop-target rejected');
dom.threadMain.setAttribute('data-codex-composer-reference-drop-target', '');
dom.threadMain.removeAttribute('class');
const otherPane = el('div', {'data-codex-composer-root': ''}, [
  el('div', {id: 'prompt-textarea', contenteditable: 'true'})]);
dom.outerMain.appendChild(otherPane);
assertEq(check(args), 'READY', 'exact Dot thread marker is enough; unrelated pane does not block');
dom.outerMain.removeChild(otherPane);
dom.threadMain.setAttribute('class', 'thread-pane');

// 5. Out-of-container controls, missing [data-role], form/prompt-textarea, ambiguous composer containers.
const foreignSend = el('button', {'data-testid': 'send-button'});
foreignSend.disabled = true;
dom.markedRoot.appendChild(foreignSend);
assertEq(check(args), 'SURFACE_UNPROVEN', 'two Send controls in the marked composer are still rejected');
assertEq(check({...args, snapshotSurfaceDetails:true}), 'DOT_SURFACE_SEND_CONTROL', 'closed send-control diagnosis only');
dom.markedRoot.removeChild(foreignSend);
dom.threadMain.appendChild(foreignSend);
assertEq(check(args), 'READY', 'Send outside the marked composer is not a target');
dom.threadMain.removeChild(foreignSend);

dom.footer.removeChild(dom.sendBtn);
assertEq(check(args), 'READY', 'no need for Send to be rendered before staging text');
dom.footer.appendChild(dom.sendBtn);

const divSend = el('div', {'data-testid': 'send-button'});
dom.footer.replaceChildren(dom.markdown, divSend);
assertEq(check(args), 'SURFACE_UNPROVEN', 'non-button send control rejected');
dom.footer.replaceChildren(dom.markdown, dom.sendBtn);

dom.roleHost.removeAttribute('data-role');
assertEq(check(args), 'READY', 'unrelated layout role is optional');
dom.roleHost.setAttribute('data-role', 'composer-host');

dom.footer.removeAttribute('data-composer-footer-responsive');
dom.markdown.removeAttribute('data-composer-markdown');
dom.composerWrap.removeAttribute('class');
dom.markedRoot.removeAttribute('data-codex-composer-root');
const toast = el('div', {role: 'alert'}, [txt('Non-modal notice')]);
const sideFrame = el('iframe');
dom.outerMain.appendChild(toast);
dom.outerMain.appendChild(sideFrame);
assertEq(check(args), 'READY', 'one marked Dot composer without decoration accepts input');
dom.messageList.setAttribute('aria-busy', 'true');
assertEq(check(args), 'READY', 'loading history does not block a verified idle composer');
dom.messageList.removeAttribute('aria-busy');
dom.outerMain.removeChild(toast);
dom.outerMain.removeChild(sideFrame);
dom.footer.removeChild(dom.sendBtn);
assertEq(check(args), 'READY', 'wrapperless clean composer can defer Send');
const wrapperlessChip = el('div', {'data-testid': 'attachment-chip'}, [txt('unsent.pdf')]);
dom.roleHost.appendChild(wrapperlessChip);
assertEq(check(args), 'DRAFT_PRESENT', 'wrapperless sibling chip blocks staging');
assertEq(insert(args), 'DOT_INSERT_UNEXPECTED_DRAFT', 'sibling attachment never stages text');
dom.roleHost.removeChild(wrapperlessChip);
const siblingMedia = el('audio', {controls: ''});
dom.roleHost.appendChild(siblingMedia);
assertEq(check(args), 'DRAFT_PRESENT', 'wrapperless sibling plain media blocks staging');
dom.roleHost.removeChild(siblingMedia);
dom.messageList.appendChild(dom.composerWrap);
assertEq(check(args), 'SURFACE_UNPROVEN', 'composer nested in history fails closed');
dom.threadMain.appendChild(dom.composerWrap);
dom.fileInput.files = [{name: 'sibling.pdf'}];
assertEq(check(args), 'DRAFT_PRESENT', 'wrapperless sibling file input blocks staging');
dom.fileInput.files = [];
const mirrorDraft = el('textarea', {hidden: ''});
mirrorDraft.value = 'unsent text';
dom.roleHost.appendChild(mirrorDraft);
assertEq(check(args), 'DRAFT_PRESENT', 'wrapperless hidden sibling draft blocks staging');
dom.roleHost.removeChild(mirrorDraft);
dom.footer.appendChild(dom.sendBtn);
dom.composerWrap.setAttribute('class', 'composer-wrap');
dom.footer.setAttribute('data-composer-footer-responsive', '');
dom.markdown.setAttribute('data-composer-markdown', '');
dom.markedRoot.setAttribute('data-codex-composer-root', '');

const dupWrap = el('div', {class: 'composer-wrap'});
dom.threadMain.appendChild(dupWrap);
assertEq(check(args), 'READY', 'empty layout wrapper is not another composer');
dom.threadMain.removeChild(dupWrap);

const dupRoot = el('div', {'data-codex-composer-root': '', 'data-dot-composer': ''});
dom.roleHost.appendChild(dupRoot);
assertEq(check(args), 'SURFACE_UNPROVEN', 'ambiguous marked composer root rejected');
dom.roleHost.removeChild(dupRoot);

const dupFooter = el('div', {'data-composer-footer-responsive': '', 'data-composer-rows': '1'});
dom.markedRoot.appendChild(dupFooter);
assertEq(check(args), 'READY', 'extra empty layout footer is not another Send control');
dom.markedRoot.removeChild(dupFooter);

dom.footer.appendChild(dom.editor);
assertEq(check(args), 'READY', 'editor mounted directly in the marked composer works');
dom.markdown.appendChild(dom.editor);

const badForm = el('form');
dom.threadMain.replaceChildren(dom.messageList, badForm);
badForm.appendChild(dom.composerWrap);
assertEq(check(args), 'SURFACE_UNPROVEN', 'form-wrapped dot composer rejected');
dom.threadMain.replaceChildren(dom.messageList, dom.composerWrap);

dom.editor.id = 'prompt-textarea';
assertEq(check(args), 'SURFACE_UNPROVEN', 'prompt-textarea rejected on dot');
dom.editor.removeAttribute('id');

// 6. Overlays, auth, active generation, readonly, occluded, enabled send before stage, draft & attachments OUTSIDE footer.
const loginBtn = el('button', {'data-testid': 'login-button'});
body.appendChild(loginBtn);
assertEq(check(args), 'PROJECT_AUTH_SURFACE', 'auth login surface rejected');
body.removeChild(loginBtn);

const modal = el('dialog', {open: ''});
modal.rect = {left: 0, top: 0, width: 400, height: 300};
body.appendChild(modal);
assertEq(check(args), 'SURFACE_UNPROVEN', 'mounted visible dialog overlay rejected');
body.removeChild(modal);

const stopBtn = el('button', {'data-testid': 'stop-button'});
dom.footer.appendChild(stopBtn);
dom.threadMain.setAttribute('aria-busy', 'true');
assertEq(check(args), 'GENERATION_ACTIVE', 'stop button blocks generation even while main is aria-busy');
dom.threadMain.removeAttribute('aria-busy');
dom.footer.removeChild(stopBtn);

const ariaStopBtn = el('button', {'aria-label': 'Stop generating'});
dom.footer.appendChild(ariaStopBtn);
assertEq(check(args), 'GENERATION_ACTIVE', 'stop generating aria-label blocks generation');
dom.footer.removeChild(ariaStopBtn);

// Missing, ambiguous, and out-of-thread .message-list fail closed.
dom.threadMain.removeChild(dom.messageList);
assertEq(check(args), 'SURFACE_UNPROVEN', 'missing .message-list rejected');
assertEq(refsFn(args), false, 'missing .message-list blocks refs');
dom.outerMain.appendChild(dom.messageList);
assertEq(check(args), 'SURFACE_UNPROVEN', 'out-of-thread .message-list rejected');
assertEq(refsFn(args), false, 'out-of-thread .message-list blocks refs');
dom.outerMain.removeChild(dom.messageList);
dom.threadMain.replaceChildren(dom.messageList, dom.composerWrap);
const dupList = el('div', {class: 'message-list'});
dom.threadMain.appendChild(dupList);
assertEq(check(args), 'SURFACE_UNPROVEN', 'duplicate .message-list rejected');
assertEq(refsFn(args), false, 'duplicate .message-list blocks refs');
dom.threadMain.removeChild(dupList);

dom.editor.setAttribute('aria-readonly', 'true');
assertEq(check(args), 'SURFACE_UNPROVEN', 'aria-readonly editor rejected');
dom.editor.removeAttribute('aria-readonly');

dom.editor.setAttribute('readonly', '');
assertEq(check(args), 'SURFACE_UNPROVEN', 'readonly editor rejected');
dom.editor.removeAttribute('readonly');

const blocker = el('div');
hitOverride.set(dom.editor, blocker);
assertEq(check(args), 'SURFACE_UNPROVEN', 'occluded empty editor rejected');
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_EDITOR_BLOCKED', 'occluded empty editor reports EDITOR_BLOCKED');
// Nonempty stale/unrelated draft MUST report DRAFT_PRESENT even when editor center hit is false.
dom.editor.textContent = '[AI COMMERCE PROJECT DECISION WAKE]\nolder automation draft payload';
assertEq(check(args), 'DRAFT_PRESENT', 'nonempty draft reports DRAFT_PRESENT even when center hit is occluded');
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DRAFT_PRESENT', 'detailed preflight still reports DRAFT_PRESENT on occluded draft');
assertEq(insert(args), 'DOT_INSERT_UNEXPECTED_DRAFT', 'insert refuses stale draft with occluded center hit before write');
// Baseline non-pointer editability failure (readonly) still fails closed before draft classification.
dom.editor.setAttribute('aria-readonly', 'true');
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_EDITOR_BLOCKED', 'readonly editor with text still fails closed');
dom.editor.removeAttribute('aria-readonly');
hitOverride.set(dom.editor, null);
assertEq(check(args), 'DRAFT_PRESENT', 'nonempty draft reports DRAFT_PRESENT when center hit is null');
dom.editor.replaceChildren();
// Empty editor with center hit null inside viewport fails closed; below viewport fold allows read-only preflight.
assertEq(check({...args, snapshotSurfaceDetails: true}), 'DOT_SURFACE_EDITOR_BLOCKED', 'empty editor with null center hit in viewport fails closed');
html.clientWidth = 800;
html.clientHeight = 500;
dom.editor.rect = {left: 0, top: 900, width: 300, height: 40};
assertEq(check(args), 'READY', 'empty editor scrolled below viewport fold allowed in read-only preflight');
dom.editor.rect = {left: 0, top: 200, width: 300, height: 40};
hitOverride.clear();

dom.sendBtn.disabled = false;
assertEq(check(args), 'DRAFT_PRESENT', 'enabled send before staging rejected');
dom.sendBtn.disabled = true;

dom.editor.textContent = 'existing user draft';
assertEq(check(args), 'DRAFT_PRESENT', 'existing user text draft rejected');
dom.editor.replaceChildren();

// Attachment loaded in input[type="file"] at [data-role] OUTSIDE footer!
dom.fileInput.files = [{name: 'synthetic.png'}];
assertEq(check(args), 'DRAFT_PRESENT', 'file input attachment outside footer rejected');
dom.fileInput.files = [];

// Visible attachment preview chip in [data-role] OUTSIDE footer!
const chip = el('div', {'data-testid': 'attachment-chip'}, [txt('synthetic.pdf')]);
dom.roleHost.appendChild(chip);
assertEq(check(args), 'DRAFT_PRESENT', 'attachment chip outside footer rejected');
dom.roleHost.removeChild(chip);

// 7. Pre-existing exact outbound payload blocks preflight.
const dupPriorHex = '09'.repeat(16);
const dupPriorRow = makeRow({fullId: makeFullId(dupPriorHex), isSelf: true, textNodes: [txt(args.text)]});
dom.messageList.appendChild(dupPriorRow.row);
assertEq(check(args), 'OUTBOUND_ALREADY_PRESENT', 'preexisting matching owner row blocks preflight');
assertEq(insert(args), 'DOT_INSERT_INITIAL_DUPLICATE', 'duplicate wins over changed inventory');
dom.messageList.removeChild(dupPriorRow.row);

// 8. Stage text, verify ready/button, post-stage negative checks, and history drift before click.
assertEq(insert(args), 'DOT_INSERT_STAGED_EXACT', 'insert succeeds on clean non-empty dot thread');
assertEq(ready(args), true, 'ready succeeds when prior refs match standbyRefs');
assertEq(nativeStatus(args), 'READY', 'native status ready');
assertEq(nativeStatus({...args,nativeReadySurfaceDetails:true}), 'READY', 'late ready status is observable');
assertEq(nativeButton(args) === dom.sendBtn, true, 'native button selected');
assertEq(nativeButtonCurrent(dom.sendBtn, args), true, 'native button current');

// Attachment added outside footer AFTER staging blocks ready/send.
dom.fileInput.files = [{name: 'late.png'}];
assertEq(ready(args), false, 'post-stage attachment outside footer blocks ready');
assertEq(nativeStatus(args), 'DRAFT_PRESENT', 'post-stage attachment reports DRAFT_PRESENT');
dom.fileInput.files = [];
dom.composerWrap.removeAttribute('class');
dom.roleHost.appendChild(chip);
assertEq(nativeStatus(args), 'DRAFT_PRESENT', 'late wrapperless sibling chip blocks Send');
assertEq(nativeButtonCurrent(dom.sendBtn, args), false, 'late sibling chip invalidates selected button');
dom.roleHost.removeChild(chip);
dom.roleHost.appendChild(siblingMedia);
assertEq(nativeButtonCurrent(dom.sendBtn, args), false, 'late wrapperless sibling media blocks click');
dom.roleHost.removeChild(siblingMedia);
dom.fileInput.files = [{name: 'late-wrapperless.png'}];
assertEq(nativeStatus(args), 'DRAFT_PRESENT', 'late wrapperless sibling file input blocks Send');
dom.fileInput.files = [];
assertEq(nativeStatus(args), 'READY', 'clean wrapperless staged draft may send');
dom.composerWrap.setAttribute('class', 'composer-wrap');

// Send button disabled / occluded / missing / ambiguous after staging.
dom.sendBtn.disabled = true;
assertEq(nativeStatus(args), 'SEND_BUTTON_DISABLED', 'disabled send button after staging');
assertEq(nativeStatus({...args,nativeReadySurfaceDetails:true}), 'SEND_BUTTON_DISABLED', 'detail preserves disabled reason');
dom.sendBtn.disabled = false;

hitOverride.set(dom.sendBtn, blocker);
assertEq(nativeStatus(args), 'SEND_BUTTON_UNPROVEN', 'occluded send button after staging');
assertEq(nativeButton(args), null, 'occluded send button returns null');
hitOverride.clear();

const extraBtn = el('button', {'data-testid': 'send-button'});
dom.footer.appendChild(extraBtn);
assertEq(nativeStatus(args), 'SEND_BUTTON_AMBIGUOUS', 'ambiguous send buttons after staging');
dom.footer.removeChild(extraBtn);

dom.footer.removeChild(dom.sendBtn);
assertEq(nativeStatus(args), 'SEND_BUTTON_ABSENT', 'missing send button after staging');
dom.footer.appendChild(dom.sendBtn);

// Detail isolates the observed reason without modifying staged bytes or legacy status.
const strayReady = el('span', {'data-message-id': makeFullId('f9'.repeat(16))});
dom.messageList.appendChild(strayReady);
assertEq(nativeStatus(args), 'SURFACE_UNPROVEN', 'legacy failure remains generic');
assertEq(nativeStatus({...args,nativeReadySurfaceDetails:true}), 'DOT_SURFACE_INVENTORY_STRAY_ID', 'readiness detail exposes bounded inventory predicate');
assertEq(nativeButton(args), null, 'detailed inventory status does not unlock Send');
dom.messageList.removeChild(strayReady);
dom.messageList.appendChild(dupPriorRow.row);
assertEq(nativeStatus(args), 'SURFACE_UNPROVEN', 'legacy readiness duplicate stays generic');
assertEq(nativeStatus({...args,nativeReadySurfaceDetails:true}), 'OUTBOUND_ALREADY_PRESENT', 'detailed late duplicate remains blocked');
assertEq(nativeButton(args), null, 'late duplicate status does not unlock Send');
dom.messageList.removeChild(dupPriorRow.row);

// Concurrent history drift before click invalidates readiness.
const concurrentRow = makeRow({fullId: makeFullId('0a'.repeat(16)), isSelf: false, dotMessage: true, textNodes: [txt('late assistant')]});
dom.messageList.appendChild(concurrentRow.row);
assertEq(ready(args), true, 'unrelated history does not veto Send');
assertEq(nativeStatus(args), 'READY', 'Send remains ready with valid changed history');
assertEq(nativeButton(args) === dom.sendBtn, true, 'only the exact Send control remains selected');
assertEq(nativeButtonCurrent(dom.sendBtn, args), true, 'exact Send control remains actionable');
dom.messageList.removeChild(concurrentRow.row);
assertEq(ready(args), true, 'restored standbyRefs ready again');

// 9. Post-click _DOT_PROVE negative and positive cases.
dom.editor.replaceChildren();
dom.sendBtn.disabled = true;

// 9a. Reused prior ref with matching text rejected.
const priorSelfRow = groupSelf.childNodes[0];
const priorSelfText = priorSelfRow.querySelector('.message-text[data-dot-selectable-message="true"]');
priorSelfText.textContent = args.text;
assertEq(prove(args), false, 'reused prior ref with matching text rejected');
priorSelfText.textContent = 'owner baseline 1';

// 9b. Assistant echo (both with and without [data-dot-message]) rejected.
const echoAsst1 = makeRow({fullId: makeFullId('10'.repeat(16)), isSelf: false, dotMessage: true, textNodes: [txt(args.text)]});
dom.messageList.appendChild(echoAsst1.row);
assertEq(prove(args), false, 'assistant [data-dot-message] echo rejected');
dom.messageList.removeChild(echoAsst1.row);

const echoAsst2 = makeRow({fullId: makeFullId('11'.repeat(16)), isSelf: false, dotMessage: false, textNodes: [txt(args.text)]});
dom.messageList.appendChild(echoAsst2.row);
assertEq(prove(args), false, 'non-self row echo without [data-dot-message] rejected');
dom.messageList.removeChild(echoAsst2.row);

// 9c. Contradictory .self row with [data-dot-message] or non-user author rejected.
const contra1 = makeRow({fullId: makeFullId('12'.repeat(16)), isSelf: true, dotMessage: true, textNodes: [txt(args.text)]});
dom.messageList.appendChild(contra1.row);
assertEq(prove(args), false, 'contradictory self + [data-dot-message] rejected');
assertEq(check(args), 'SURFACE_UNPROVEN', 'contradictory row fails inventory in check');
assertEq(refsFn(args), false, 'contradictory row fails inventory in refs');
dom.messageList.removeChild(contra1.row);

const contra2 = makeRow({
  fullId: makeFullId('13'.repeat(16)), isSelf: true, textNodes: [txt(args.text)],
  extraRowAttrs: {'data-message-author-role': 'assistant'},
});
dom.messageList.appendChild(contra2.row);
assertEq(prove(args), false, 'contradictory self + assistant role rejected');
dom.messageList.removeChild(contra2.row);

// 9d. Conflicting article vs .message-body IDs rejected.
const conflictRow = makeRow({
  fullId: makeFullId('14'.repeat(16)), bodyId: makeFullId('15'.repeat(16)),
  isSelf: true, textNodes: [txt(args.text)],
});
dom.messageList.appendChild(conflictRow.row);
assertEq(prove(args), false, 'conflicting article/body ids rejected by prove');
assertEq(refsFn(args), false, 'conflicting article/body ids rejected by refs');
dom.messageList.removeChild(conflictRow.row);

// 9e. Malformed, uppercase, bare Sentinel_, synthetic localui-, and missing IDs rejected.
for (const badId of [
  null,
  'localui-' + 'a'.repeat(56),
  'Sentinel_' + '16'.repeat(16),
  `${'1'.repeat(32)}~${'2'.repeat(32)}~CalpicoMessage~Sentinel_${'AB'.repeat(16)}`,
  `${'1'.repeat(32)}~${'2'.repeat(32)}~OtherMessage~Sentinel_${'17'.repeat(16)}`,
  'dot-fresh-legacy',
]) {
  const badRow = makeRow({fullId: badId, isSelf: true, textNodes: [txt(args.text)]});
  dom.messageList.appendChild(badRow.row);
  assertEq(prove(args), false, `malformed/synthetic id ${String(badId)} rejected by prove`);
  assertEq(refsFn(args), false, `malformed/synthetic id ${String(badId)} rejected by refs`);
  dom.messageList.removeChild(badRow.row);
}

// 9f. Duplicate fresh rows -> AMBIGUOUS DOT TURN.
const freshHexA = '21'.repeat(16);
const freshHexB = '22'.repeat(16);
const dupFresh1 = makeRow({fullId: makeFullId(freshHexA), isSelf: true, textNodes: [txt(args.text)]});
const dupFresh2 = makeRow({fullId: makeFullId(freshHexB), isSelf: true, textNodes: [txt(args.text)]});
dom.messageList.appendChild(dupFresh1.row);
dom.messageList.appendChild(dupFresh2.row);
assertEq(prove(args), 'AMBIGUOUS DOT TURN', 'duplicate fresh matching rows ambiguous');
dom.messageList.removeChild(dupFresh2.row);

// 9g. Two owner rows with only one exact match are not ambiguous.
const extraUnrelatedOwner = makeRow({fullId: makeFullId(freshHexB), isSelf: true, textNodes: [txt('unrelated manual user turn')]});
dom.messageList.appendChild(extraUnrelatedOwner.row);
assertEq(prove(args), ('Sentinel_' + freshHexA), 'unrelated row does not obscure the exact wake');
dom.messageList.removeChild(extraUnrelatedOwner.row);

// 9h. Same projected Sentinel_<32hex> suffix across two logical rows (even with different prefix) -> AMBIGUOUS DOT TURN.
const aliasCollision = makeRow({
  fullId: makeFullId(freshHexA, '9'.repeat(32), '8'.repeat(32)),
  isSelf: false, dotMessage: true, textNodes: [txt('other')],
});
dom.messageList.appendChild(aliasCollision.row);
assertEq(prove(args), 'AMBIGUOUS DOT TURN', 'same projected Sentinel ref across logical rows ambiguous');
assertEq(refsFn(args), false, 'duplicate projected ref fails refs');
dom.messageList.removeChild(aliasCollision.row);

// 9i. Ref outside row+body (both full ID and projected alias, inside row or elsewhere in doc) -> AMBIGUOUS DOT TURN.
const strayInDoc = el('div', {'data-message-id': makeFullId(freshHexA)});
dom.outerMain.appendChild(strayInDoc);
assertEq(prove(args), 'AMBIGUOUS DOT TURN', 'full id outside row+body ambiguous');
assertEq(refsFn(args), false, 'full id outside row+body fails refs');
dom.outerMain.removeChild(strayInDoc);

const strayAlias = el('span', {'data-turn-id': `Sentinel_${freshHexA}`});
dupFresh1.row.appendChild(strayAlias);
assertEq(insert(args), 'DOT_INSERT_INITIAL_INVENTORY_AMBIGUOUS',
         'ambiguous inventory returns before any DOM mutation');
assertEq(prove(args), 'AMBIGUOUS DOT TURN', 'projected alias outside row+body ambiguous');
dupFresh1.row.removeChild(strayAlias);

const strayOther = el('div', {'data-message-id': makeFullId('29'.repeat(16))});
dom.outerMain.appendChild(strayOther);
assertEq(insert(args), 'DOT_INSERT_INITIAL_INVENTORY_STRAY_ID',
         'an unrelated ID cannot become a canonical row or permit mutation');
assertEq(prove(args), false, 'out-of-scope unrelated data-message-id fails closed');
assertEq(refsFn(args), false, 'out-of-scope unrelated data-message-id fails refs');
dom.outerMain.removeChild(strayOther);

// Real Dot reply navigation points to an already loaded turn or to an off-page turn.
// Neither control changes the unique row inventory or can stand in for a USER turn.
const replyPreview = id => el('button', {
  type: 'button', class: 'reply-reference reply-chain-reference', 'data-message-id': id,
}, [txt(args.text)]);
const replyLoaded = replyPreview(makeFullId(freshHexA));
const replyOffPage = replyPreview(makeFullId('29'.repeat(16)));
priorSelfRow.appendChild(replyLoaded);
priorSelfRow.appendChild(replyOffPage);
assertEq(prove(args), 'Sentinel_' + freshHexA, 'reply navigation is not another USER turn');
assertEq(refsFn(args).filter(ref => ref === 'Sentinel_' + freshHexA).length, 1, 'loaded reference cannot duplicate the canonical id');
assertEq(refsFn(args).includes('Sentinel_' + '29'.repeat(16)), false, 'off-page reference is not a turn');
const foreignRoomRef = replyPreview(makeFullId(freshHexA, '9'.repeat(32), '8'.repeat(32)));
priorSelfRow.appendChild(foreignRoomRef);
assertEq(refsFn(args), false, 'reply-looking reference to another room still rejected');
priorSelfRow.removeChild(foreignRoomRef);
dom.outerMain.appendChild(replyLoaded);
assertEq(refsFn(args), false, 'reply-looking control outside its history row still rejected');
dom.outerMain.removeChild(replyLoaded);
priorSelfRow.removeChild(replyOffPage);

// Real Dot image controls observed in the owner room: loaded button and
// loading placeholder both carry their own row's full message ID. These
// are history decorations only, never independent rows or USER witnesses.
const imageId = makeFullId(selfHex1);
const imageBody = priorSelfRow.querySelector('.message-body');
const imageAttrs = {'data-message-id':imageId,'data-attachment-id':'11111111-2222-3333-4444-555555555555'};
const imageLoaded = el('button', {...imageAttrs, type:'button', class:'attachment-image-card attachment-image-trigger',
  'data-action':'open-image','data-message-image':'original'}, [txt(args.text)]);
const imageLoading = el('div', {...imageAttrs, class:'attachment-image-card attachment-image-loading',
  role:'img','aria-busy':'true'});
const imageSurface = el('div', {class:'message-surface'}, [imageLoaded,imageLoading]);
const imageList = el('div', {class:'attachment-list'}, [imageSurface]);
imageBody.appendChild(imageList);
assertEq(check({...args,text:'new nonduplicate payload',snapshotRefs:true}).sort(),
         refsFn(args).sort(), 'real image cards do not block fresh composer preflight');
assertEq(refsFn(args).filter(ref => ref === 'Sentinel_' + selfHex1).length, 1,
         'image attachment controls cannot add canonical refs');
assertEq(prove(args), 'Sentinel_' + freshHexA, 'image cards do not obstruct exact new USER witness');
assertEq(check(args), 'OUTBOUND_ALREADY_PRESENT', 'existing true USER still blocks a duplicate Send');
dom.messageList.removeChild(dupFresh1.row);
assertEq(prove(args), false, 'image card text alone never witnesses a USER turn');
dom.messageList.appendChild(dupFresh1.row);
const mutateImage = (node, name, value, expected) => {
  const old = node.getAttribute(name);
  if (value === null) node.removeAttribute(name); else node.setAttribute(name,value);
  assertEq(check({...args,text:'new nonduplicate payload',snapshotSurfaceDetails:true}), expected,
           'invalid history image decoration fails preflight: '+name);
  assertEq(refsFn(args), false,'invalid image decoration fails closed');
  if (old === null) node.removeAttribute(name); else node.setAttribute(name,old);
};
mutateImage(imageLoaded,'data-message-id',makeFullId(freshHexA),'DOT_SURFACE_INVENTORY_AMBIGUOUS');
mutateImage(imageLoaded,'data-message-id',makeFullId('29'.repeat(16)),'DOT_SURFACE_INVENTORY_STRAY_ID');
mutateImage(imageLoaded,'data-action','jump-reply','DOT_SURFACE_INVENTORY_AMBIGUOUS');
mutateImage(imageLoaded,'data-message-image','thumbnail','DOT_SURFACE_INVENTORY_AMBIGUOUS');
mutateImage(imageLoaded,'data-attachment-id','opaque-not-an-attachment-uuid','DOT_SURFACE_INVENTORY_AMBIGUOUS');
mutateImage(imageLoaded,'data-turn-id','Sentinel_'+selfHex1,'DOT_SURFACE_INVENTORY_AMBIGUOUS');
mutateImage(imageLoading,'aria-busy','false','DOT_SURFACE_INVENTORY_AMBIGUOUS');
mutateImage(imageLoading,'data-action','open-image','DOT_SURFACE_INVENTORY_AMBIGUOUS');
const imagePlacement = el('div', {class:'message-surface'}, [imageLoaded]);
dom.outerMain.appendChild(imagePlacement);
assertEq(refsFn(args),false,'image-looking control outside exact attachment lineage rejected');
dom.outerMain.removeChild(imagePlacement);
imageSurface.appendChild(imageLoaded);
const wrongWrapper = el('div', {class:'message-decoration'}, [imageLoaded]);
imageBody.appendChild(wrongWrapper);
assertEq(refsFn(args), false, 'same-row image-looking control in wrong body wrapper rejected');
imageBody.removeChild(wrongWrapper);
imageSurface.appendChild(imageLoaded);
const wrongTag = el('span', {...imageAttrs, class:'attachment-image-card attachment-image-loading',
  role:'img','aria-busy':'true'});
imageSurface.appendChild(wrongTag);
assertEq(refsFn(args), false, 'loading-looking element with wrong tag rejected');
imageSurface.removeChild(wrongTag);
const nestedId = el('span', {'data-message-id':imageId});
imageLoaded.appendChild(nestedId);
assertEq(refsFn(args),false,'nested ID inside legitimate history card remains invalid');
imageLoaded.removeChild(nestedId);
const articleDuplicate = makeRow({fullId:imageId,isSelf:true,textNodes:[txt('same identity')]});
dom.messageList.appendChild(articleDuplicate.row);
assertEq(refsFn(args),false,'actual duplicate history row remains blocked even with valid image cards');
dom.messageList.removeChild(articleDuplicate.row);
imageBody.removeChild(imageList);

// 9j. Prefix / suffix / lookalike / collapsed newlines / body-text echo / hidden child / spoofed link rejected.
for (const [label, builder] of [
  ['prefix', () => [txt(args.text.slice(0, -1))]],
  ['extra-space', () => [txt(args.text + ' ')]],
  ['collapsed-newlines', () => [txt(args.text.replace(/\n/g, ''))]],
  ['hidden-child', () => [txt(args.text), el('span', {}, [txt('hidden')], {opacity: '0'})]],
  ['unfaithful-href', () => [
    txt(args.text.split('\n')[0]), el('br'),
    el('a', {href: 'https://evil.example/spoof'}, [txt(args.text.split('\n')[1])], {display: 'inline'}),
  ]],
]) {
  dupFresh1.textEl.replaceChildren(...builder());
  assertEq(prove(args), false, `text lookalike/unfaithful variant (${label}) rejected`);
}
// Body text outside .message-text[data-dot-selectable-message="true"] rejected.
dupFresh1.textEl.replaceChildren(txt('wrong'));
const bodyEcho = el('div', {class: 'echo'}, [txt(args.text)]);
dupFresh1.body.appendChild(bodyEcho);
assertEq(prove(args), false, 'body text echo outside marked .message-text rejected');
dupFresh1.body.removeChild(bodyEcho);

// 9k. Positive lossless renderer variants: <br>, block fit-line spans, inline fit-line spans + <br>, exact link display, while main is busy!
const lines = args.text.split('\n');
const variants = [
  ['br-breaks', [txt(lines[0]), el('br'), txt(lines[1])]],
  ['block-fit-line', lines.map(l => el('span', {class: 'fit-line'}, [txt(l)], {display: 'block'}))],
  ['inline-fit-line-br', [
    el('span', {class: 'fit-line'}, [txt(lines[0])], {display: 'inline'}),
    el('br'),
    el('span', {class: 'fit-line'}, [txt(lines[1])], {display: 'inline'}),
  ]],
  ['p-fit-line', lines.map(l => el('p', {}, [el('span', {class: 'fit-line'}, [txt(l)], {display: 'inline'})]))],
];
dom.threadMain.setAttribute('aria-busy', 'true');
for (const [label, nodes] of variants) {
  dupFresh1.textEl.replaceChildren(...nodes);
  assertEq(prove(args), `Sentinel_${freshHexA}`, `lossless variant ${label} proven while main busy`);
}
dom.threadMain.removeAttribute('aria-busy');

// Exact link display (full HTTPS and bare host) only when href matches faithfully.
const linkArgs = {...args, text: '[AI COMMERCE PROJECT DECISION WAKE]\nhttps://example.org/item/1 and example.org/item/2'};
dupFresh1.textEl.replaceChildren(
  el('span', {class: 'fit-line'}, [txt('[AI COMMERCE PROJECT DECISION WAKE]')], {display: 'block'}),
  el('span', {class: 'fit-line'}, [
    el('a', {href: 'https://example.org/item/1'}, [txt('https://example.org/item/1')], {display: 'inline'}),
    txt(' and '),
    el('a', {href: 'https://example.org/item/2'}, [txt('example.org/item/2')], {display: 'inline'}),
  ], {display: 'block'}),
);
assertEq(prove(linkArgs), `Sentinel_${freshHexA}`, 'faithful link displays accepted');

// Truncated link display, rewritten href property, or dropped https:// fails closed.
dupFresh1.textEl.replaceChildren(
  el('span', {class: 'fit-line'}, [txt('[AI COMMERCE PROJECT DECISION WAKE]')], {display: 'block'}),
  el('span', {class: 'fit-line'}, [
    el('a', {href: 'https://example.org/item/1'}, [txt('example.org/item/1')], {display: 'inline'}),
    txt(' and '),
    el('a', {href: 'https://example.org/item/2'}, [txt('example.org/item/2')], {display: 'inline'}),
  ], {display: 'block'}),
);
assertEq(prove(linkArgs), false, 'lossy link display dropping https:// rejected');

const rewrittenLink = el('a', {href: 'https://example.org/item/1'}, [txt('https://example.org/item/1')], {display: 'inline'});
rewrittenLink.href = 'https://evil.example/redirect';
dupFresh1.textEl.replaceChildren(
  el('span', {class: 'fit-line'}, [txt('[AI COMMERCE PROJECT DECISION WAKE]')], {display: 'block'}),
  el('span', {class: 'fit-line'}, [
    rewrittenLink, txt(' and '),
    el('a', {href: 'https://example.org/item/2'}, [txt('example.org/item/2')], {display: 'inline'}),
  ], {display: 'block'}),
);
assertEq(prove(linkArgs), false, 'rewritten anchor href property rejected');

const originArgs = {...args, text: '[AI COMMERCE PROJECT DECISION WAKE]\nhttps://example.org'};
dupFresh1.textEl.replaceChildren(
  el('p', {}, [txt('[AI COMMERCE PROJECT DECISION WAKE]')]),
  el('p', {}, [el('a', {href: 'https://example.org'}, [txt('https://example.org')], {display: 'inline'})]),
);
assertEq(prove(originArgs), `Sentinel_${freshHexA}`, 'origin-only https link with normalized trailing slash href prop accepted');

// Blank line via <p><br></p> reconstructs losslessly when payload has \n\n.
const blankLineArgs = {...args, text: '[AI COMMERCE PROJECT DECISION WAKE]\n\nFooter line'};
dupFresh1.textEl.replaceChildren(
  el('p', {}, [txt('[AI COMMERCE PROJECT DECISION WAKE]')]),
  el('p', {}, [el('br')]),
  el('p', {}, [txt('Footer line')]),
);
assertEq(prove(blankLineArgs), `Sentinel_${freshHexA}`, 'blank line paragraph reconstructed losslessly');

// Hidden matching owner row cannot prove delivery.
dupFresh1.textEl.replaceChildren(txt(args.text));
dupFresh1.row.style.opacity = '0';
assertEq(prove(args), false, 'opacity-0 matching owner row rejected');
dupFresh1.row.style.opacity = '1';

// Fresh streaming assistant reply and decorated assistant row alongside our fresh owner row still prove our owner row.
const freshAsstReply = makeRow({fullId: makeFullId('23'.repeat(16)), isSelf: false, dotMessage: true, textNodes: [txt('Acknowledged.')]});
const decoratedFreshAsst = el('article', {class: 'message-row', 'data-dot-message': ''}, [
  el('button', {
    type: 'button', class: 'reply-reference reply-chain-reference',
    'data-message-id': makeFullId(freshHexA),
  }, [txt('reply link')]),
  el('div', {class: 'message-body'}, [
    el('div', {'data-message-id': 'asst-loading-spinner', 'data-attachment-id': 'temp-id'}),
  ]),
]);
dom.messageList.appendChild(freshAsstReply.row);
dom.messageList.appendChild(decoratedFreshAsst);
assertEq(prove(args), `Sentinel_${freshHexA}`, 'fresh owner row proven alongside decorated assistant reply');
dom.messageList.removeChild(decoratedFreshAsst);
dom.messageList.removeChild(freshAsstReply.row);

// Inventory cap (> 2048 rows / > 4096 id nodes) fails closed across check, refs and prove.
const overflowGroup = el('div', {class: 'overflow-group'});
for (let i = 0; i < 2050; i++) {
  const hex = i.toString(16).padStart(32, 'f');
  overflowGroup.appendChild(makeRow({fullId: makeFullId(hex), isSelf: false, dotMessage: true, textNodes: [txt('x')]}).row);
}
dom.messageList.appendChild(overflowGroup);
assertEq(check(args), 'SURFACE_UNPROVEN', 'inventory cap fails check closed');
assertEq(refsFn(args), false, 'inventory cap fails refs closed');
assertEq(prove(args), false, 'inventory cap fails prove closed');
dom.messageList.removeChild(overflowGroup);

// W4 observer is strictly read-only and needs the exact historical owner row.
dom = buildDotTree();
const historical = '71'.repeat(16);
const historicalArgs = {...args, ownerUserRef: `Sentinel_${historical}`};
const historicRow = makeRow({fullId: makeFullId(historical), isSelf: true, textNodes: [txt('đã mở')]});
const marker = el('div', {'data-account-id':'owner-native-account'});
dom.messageList.appendChild(historicRow.row);
const observeOwner = eval(input.ownerAccount);
const observeRoom = eval(input.ownerRoom);
const observeRoomText = eval(input.ownerRoomText);
const roomArgs = {...historicalArgs, text: 'đã mở'};
const diagnosed = {...historicalArgs, a03RoomDiagnostic: true};
const roomFailure = (args, expected) => assertEq(
    JSON.stringify(observeRoomText(args)), JSON.stringify({roomFailure:expected}), expected);
assertEq(observeRoomText(diagnosed), 'đã mở', 'diagnostics leave positive room evidence unchanged');
roomFailure({...diagnosed, url: input.projectHome}, 'ROUTE');
roomFailure({...diagnosed, documentClock: args.documentClock + 1}, 'DOCUMENT');
roomFailure({...diagnosed, ownerUserRef: 'Sentinel_' + '72'.repeat(16)}, 'ANCHOR_NOT_VISIBLE');
assertEq(observeOwner(historicalArgs), null, 'missing account marker fails');
assertEq(observeRoom(roomArgs), true, 'exact self row and owner text prove room, not login ID');
assertEq(observeRoomText(historicalArgs), 'đã mở', 'read exact room body for hash-only comparison');
assertEq(observeRoomText({...historicalArgs, ownerUserRef:'Sentinel_'+'72'.repeat(16)}), null, 'wrong ref fails hash-only proof');
assertEq(observeRoom({...roomArgs, text:'other'}), false, 'wrong text cannot prove owner room');
assertEq(observeRoom({...roomArgs, ownerUserRef:'Sentinel_' + '72'.repeat(16)}), false, 'wrong ref fails room proof');
assertEq(observeRoom({...roomArgs, documentClock: args.documentClock + 1}), false, 'document drift fails room proof');
historicRow.row.style.opacity = '0';
assertEq(observeRoom(roomArgs), false, 'hidden owner row fails room proof');
assertEq(observeRoomText(historicalArgs), null, 'hidden owner row fails hash-only proof');
roomFailure(diagnosed, 'ANCHOR_NOT_VISIBLE');
historicRow.row.style.opacity = '1';
body.appendChild(marker);
assertEq(observeRoom(roomArgs), false, 'available account marker cannot be downgraded');
assertEq(observeRoomText(historicalArgs), null, 'literal account marker blocks hash-only proof');
roomFailure(diagnosed, 'ACCOUNT_MARKER');
assertEq(observeOwner(historicalArgs), 'owner-native-account', 'exact historical owner and one account');
assertEq(observeOwner({...historicalArgs, ownerUserRef:'Sentinel_' + '72'.repeat(16)}), null, 'wrong ref fails');
assertEq(observeOwner({...historicalArgs, documentClock: args.documentClock + 1}), null, 'document drift fails');
const duplicateMarker = el('div', {'data-account-id':'owner-native-account'});
body.appendChild(duplicateMarker);
assertEq(observeOwner(historicalArgs), null, 'duplicate marker fails');
body.removeChild(duplicateMarker);
const duplicateHistoric = makeRow({fullId: makeFullId(historical), isSelf:true});
dom.messageList.appendChild(duplicateHistoric.row);
assertEq(observeOwner(historicalArgs), null, 'duplicate historical witness fails');
dom.messageList.removeChild(duplicateHistoric.row);
dom.messageList.removeChild(historicRow.row);
const foreignRow = makeRow({fullId:makeFullId(historical), isSelf:false, dotMessage:true});
dom.messageList.appendChild(foreignRow.row);
assertEq(observeOwner(historicalArgs), null, 'foreign/assistant historical witness fails');
body.removeChild(marker);
assertEq(observeRoom(roomArgs), false, 'foreign/assistant row does not prove room');

// W4 postpress release guard agrees with prepress room contract on exact anchor aliases and legal controls.
const releaseCurrent = eval(input.releaseCurrent);
dom.messageList.replaceChildren(historicRow.row);
dom.editor.replaceChildren(txt(args.text));
dom.sendBtn.disabled = false;
const releaseRoomArgs = {...historicalArgs, a03OwnerRoomMode: true};
assertEq(releaseCurrent(dom.sendBtn, releaseRoomArgs), {ok: true, anchorText: 'đã mở'},
  'postpress release guard accepts canonical A03 owner room anchor');
const histFullId = makeFullId(historical);
const histImgUuid = '11111111-2222-3333-4444-555555555555';
const histImgLoaded = el('button', {
  type: 'button', class: 'attachment-image-card attachment-image-trigger',
  'data-message-id': histFullId, 'data-attachment-id': histImgUuid,
  'data-action': 'open-image', 'data-message-image': 'original',
});
const histImgLoading = el('div', {
  class: 'attachment-image-card attachment-image-loading', role: 'img', 'aria-busy': 'true',
  'data-message-id': histFullId, 'data-attachment-id': histImgUuid,
});
const histAttach = el('div', {class: 'attachment-list'}, [
  el('div', {class: 'message-surface'}, [histImgLoaded, histImgLoading]),
]);
historicRow.body.appendChild(histAttach);
const sibAsstRow = makeRow({fullId: makeFullId('73'.repeat(16)), isSelf: false, dotMessage: true, textNodes: [txt('ack')]});
const sibReplyNav = el('button', {
  type: 'button', class: 'reply-reference reply-chain-reference', 'data-message-id': histFullId,
}, [txt('anchor')]);
sibAsstRow.row.appendChild(sibReplyNav);
dom.messageList.appendChild(sibAsstRow.row);
assertEq(observeRoomText(historicalArgs), 'đã mở', 'prepress allows legal anchor images and same-room reply nav');
assertEq(releaseCurrent(dom.sendBtn, releaseRoomArgs), {ok: true, anchorText: 'đã mở'},
  'postpress allows legal anchor images and same-room reply nav');
for (const [label, parent, node] of [
  ['stray-div-full-id', body, el('div', {'data-message-id': histFullId})],
  ['projected-message-id', body, el('div', {'data-message-id': `Sentinel_${historical}`})],
  ['full-turn-id', body, el('div', {'data-turn-id': histFullId})],
  ['projected-turn-id', body, el('div', {'data-turn-id': `Sentinel_${historical}`})],
  ['foreign-room-full-id', body, el('div', {'data-message-id': makeFullId(historical, '9'.repeat(32), '8'.repeat(32))})],
  ['stray-dup-body', body, el('div', {class: 'message-body', 'data-message-id': histFullId})],
  ['spoof-nav-outside-row', dom.messageList, el('button', {type: 'button', class: 'reply-reference reply-chain-reference', 'data-message-id': histFullId})],
  ['cross-row-image', sibAsstRow.body, el('div', {class: 'attachment-list'}, [
    el('div', {class: 'message-surface'}, [
      el('button', {type: 'button', class: 'attachment-image-card attachment-image-trigger', 'data-message-id': histFullId, 'data-attachment-id': histImgUuid, 'data-action': 'open-image', 'data-message-image': 'original'}),
    ]),
  ])],
]) {
  parent.appendChild(node);
  assertEq(observeRoomText(historicalArgs), null, `prepress rejects ${label}`);
  assertEq(releaseCurrent(dom.sendBtn, releaseRoomArgs), null, `postpress rejects ${label}`);
  parent.removeChild(node);
}
dom.messageList.removeChild(sibAsstRow.row);
historicRow.body.removeChild(histAttach);
dom.editor.replaceChildren();
dom.sendBtn.disabled = true;

// 10. Non-Dot Project / AGY scripts remain strictly isolated from Dot structure & args.
assertEq(projCheck(args), 'SURFACE_UNPROVEN', 'Project check rejects Dot 2-main non-form DOM');
assertEq(projProve(args), false, 'Project prove rejects Dot DOM');
assertEq(projAgy({...args, action: 'stage', expires_ms: Date.now() + 60000}), false, 'Project AGY rejects Dot args');
const prevUrl = location.href;
location.href = input.projectHome;
const projectSpoof = {
  ...args,
  url: input.projectHome,
  projectHome: input.projectHome,
  project: true,
  directProject: true,
  dotTarget: true,
  action: 'stage',
  expires_ms: Date.now() + 60000,
};
assertEq(projReady(projectSpoof), false, 'Project ready rejects Dot non-empty DOM');
assertEq(projNativeStatus(projectSpoof), 'SURFACE_UNPROVEN', 'Project native status rejects Dot DOM');
assertEq(projInsert(projectSpoof), false, 'Project insert rejects Dot DOM');
assertEq(projAgy(projectSpoof), false, 'Project AGY rejects Dot DOM');
location.href = prevUrl;
"""
    _run_dot_real_dom(
        program,
        check=doorbell._DOT_CHECK,
        refs=doorbell._DOT_PRE_STAGE_REFS,
        insert=doorbell._DOT_INSERT,
        ready=doorbell._DOT_READY,
        nativeButton=doorbell._DOT_NATIVE_BUTTON,
        nativeButtonCurrent=doorbell._DOT_NATIVE_BUTTON_CURRENT,
        nativeStatus=doorbell._DOT_NATIVE_READY_STATUS,
        prove=doorbell._DOT_PROVE,
        ownerAccount=doorbell._A03_DOT_OWNER_ACCOUNT,
        ownerRoom=doorbell._A03_DOT_OWNER_ROOM,
        ownerRoomText=doorbell._A03_DOT_OWNER_ROOM_TEXT,
        releaseCurrent=doorbell._DOT_NATIVE_BUTTON_RELEASE_CURRENT,
        projCheck=doorbell._CHECK,
        projInsert=doorbell._INSERT,
        projReady=doorbell._READY,
        projNativeStatus=doorbell._PROJECT_NATIVE_READY_STATUS,
        projProve=doorbell._PROVE,
        projAgy=doorbell._PROJECT_AGY_ACTION,
        projectHome=project_home,
        args={
            **doorbell._ARGS,
            "url": fake_dot_url,
            "documentClock": 100,
            "project": False,
            "dotTarget": True,
            "nativeProjectSend": True,
            "standbyRefs": [],
            "priorRefs": [],
            "text": "[AI COMMERCE PROJECT DECISION WAKE]\nDot DOM fixture",
        },
    )


@pytest.mark.parametrize("case", [
    "ok", "training-send-ok", "training-send-missing-witness", "training-send-wrong-route",
    "training-send-stale-generation", "training-send-missing-account", "training-send-payload-drift",
    "a03-send-ok", "a03-send-missing-witness", "a03-send-wrong-route",
    "a03-send-stale-generation", "a03-send-missing-account", "a03-send-payload-drift",
    "a03-send-mixed-type", "a03-send-wrong-manifest",
    "ok-refocused", "prior-ref-only", "synthetic-ref", "ambiguous-turn", "ref-drift-between-polls",
    "non-contiguous-polls", "redirect", "login", "draft", "duplicate-prior-refs",
    "drifted-prior-refs", "shrunk-prior-refs", "replaced-prior-refs", "invalid-recheck-refs",
    "recheck-account-drift", "recheck-duplicate-appears", "preflight-clock-drift", "preflight-invalid-shape",
    "insert-history-recovers", "insert-history-persists", "insert-history-new-ref",
    "insert-history-ambiguous", "insert-history-ambiguous-recovers",
    "insert-history-ambiguous-new-ref", "insert-history-ambiguous-dup-payload",
    "insert-history-account-drift",
    "insert-precheck", "insert-draft", "insert-focus", "insert-selection",
    "insert-rejected", "insert-unknown", "insert-readback",
    "insert-raw-boolean", "insert-exception", "insert-disconnected",
    "missing-send", "delayed-send", "send-blocked", "replacement-send", "replacement-absent",
    "multi-context", "unavailable-document", "click-timeout",
])
def test_dot_decision_ui_owned_tab_proof_negative_gates_and_manual_tab_preservation(monkeypatch, case):
    _, FakePlaywrightTimeoutError = _install_fake_playwright(monkeypatch)
    fake_dot_url = f"https://chatgpt.com/dots/{'1' * 64}~{'2' * 32}"
    fake_digest = hashlib.sha256(fake_dot_url.encode("utf-8")).hexdigest()
    monkeypatch.setattr(doorbell, "_OWNER_DOT_URL_SHA256", fake_digest)
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)

    now = [0.0]
    monkeypatch.setattr(doorbell, "time", SimpleNamespace(
        monotonic=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    ))

    context_id = "a" * 32
    manual_target = "9" * 32
    owned_target = "b" * 32

    def forbidden_manual(*_a, **_k):
        raise AssertionError("manual Dot tab must never be evaluated, navigated, or closed")

    manual_tab = SimpleNamespace(
        url=fake_dot_url, target_id=manual_target,
        evaluate=forbidden_manual, goto=forbidden_manual, close=forbidden_manual,
    )
    events = []
    clicks = []
    send_steps = []
    connected = [True]
    prior_history = [f"Sentinel_{'01' * 16}", f"Sentinel_{'02' * 16}"]
    fresh_ref = f"Sentinel_{'aa' * 16}"
    fresh_ref_2 = f"Sentinel_{'bb' * 16}"
    history_recheck_cases = {
        "insert-history-recovers", "insert-history-persists",
        "insert-history-new-ref", "insert-history-account-drift",
        "insert-history-ambiguous", "insert-history-ambiguous-recovers",
        "insert-history-ambiguous-new-ref", "insert-history-ambiguous-dup-payload",
    }
    insert_failure_map = {
        "insert-history-ambiguous": "DOT_INSERT_INITIAL_INVENTORY_AMBIGUOUS",
        "insert-history-ambiguous-new-ref": "DOT_INSERT_INITIAL_INVENTORY_AMBIGUOUS",
        "insert-history-ambiguous-dup-payload": "DOT_INSERT_INITIAL_INVENTORY_AMBIGUOUS",
        "insert-history-persists": "DOT_INSERT_INITIAL_INVENTORY_BODY",
        "insert-history-new-ref": "DOT_INSERT_INITIAL_INVENTORY_BODY",
        "insert-history-account-drift": "DOT_INSERT_INITIAL_INVENTORY_BODY",
        "insert-precheck": "DOT_INSERT_INITIAL_DUPLICATE",
        "insert-draft": "DOT_INSERT_UNEXPECTED_DRAFT",
        "insert-focus": "DOT_INSERT_FOCUS_IDENTITY_BLOCKED",
        "insert-selection": "DOT_INSERT_SELECTION_BLOCKED",
        "insert-rejected": "DOT_INSERT_COMMAND_REJECTED",
        "insert-unknown": "DOT_INSERT_COMMAND_UNKNOWN",
        "insert-readback": "DOT_INSERT_READBACK_UNPROVEN",
    }

    class OwnedDotPage:
        insert_calls = 0
        url = "about:blank"
        target_id = owned_target
        clock = 3100.0
        staged_text = None
        clicked = False
        refs_calls = 0
        prove_calls = 0

        def goto(self, url, *, wait_until, timeout):
            assert url == fake_dot_url and wait_until == "domcontentloaded"
            events.append("goto")
            self.url = "https://chatgpt.com/auth/login" if case == "redirect" else url

        def evaluate(self, script, args=None):
            if script == doorbell._DOCUMENT_CLOCK:
                return self.clock
            if script == doorbell._DOT_CHECK:
                if case == "login":
                    return "PROJECT_AUTH_SURFACE"
                if case == "draft":
                    return "DRAFT_PRESENT"
                if self.refs_calls and case == "recheck-account-drift":
                    return "ACCOUNT_UNPROVEN"
                if self.refs_calls and case == "recheck-duplicate-appears":
                    return "OUTBOUND_ALREADY_PRESENT"
                if not args.get("snapshotRefs"):
                    return "READY"
            if script in (doorbell._DOT_CHECK, doorbell._DOT_PRE_STAGE_REFS):
                assert args["dotTarget"] is True and args["project"] is False
                self.refs_calls += 1
                if self.refs_calls == 3:
                    if case in {"insert-history-new-ref", "insert-history-ambiguous-new-ref"}:
                        return [*prior_history, f"Sentinel_{'dd' * 16}"]
                    if case == "insert-history-ambiguous":
                        return "SURFACE_UNPROVEN"
                    if case == "insert-history-ambiguous-dup-payload":
                        return "OUTBOUND_ALREADY_PRESENT"
                    if case == "insert-history-account-drift":
                        return "ACCOUNT_UNPROVEN"
                if case == "duplicate-prior-refs":
                    return [prior_history[0], prior_history[0]]
                if case == "preflight-clock-drift":
                    self.clock += 1
                if case == "preflight-invalid-shape":
                    return [prior_history[0], {}]
                if self.refs_calls > 1:
                    new_ref = f"Sentinel_{chr(99) * 32}"
                    if case == "drifted-prior-refs":
                        return [*prior_history, new_ref]
                    if case == "shrunk-prior-refs":
                        return prior_history[:1]
                    if case == "replaced-prior-refs":
                        return [prior_history[0], new_ref]
                    if case == "invalid-recheck-refs":
                        return False
                return list(prior_history)
            if script == doorbell._DOT_INSERT:
                self.insert_calls += 1
                assert args.get("requireKnownPriorRefs", False) is (self.insert_calls == 2)
                assert args["priorRefs"] == sorted(post_settle_history)
                if case in history_recheck_cases and self.insert_calls == 1:
                    return ("DOT_INSERT_INITIAL_INVENTORY_AMBIGUOUS"
                            if case.startswith("insert-history-ambiguous")
                            else "DOT_INSERT_INITIAL_INVENTORY_BODY")
                if case in insert_failure_map:
                    return insert_failure_map[case]
                if case == "insert-raw-boolean":
                    return False
                if case == "insert-exception":
                    raise RuntimeError("SECRET_RAW_JS_EXCEPTION")
                if case == "insert-disconnected":
                    connected[0] = False
                    raise ConnectionError("synthetic disconnect")
                self.staged_text = args["text"]
                self.inserted_at = now[0]
                events.append("insert")
                return "DOT_INSERT_STAGED_EXACT_REFOCUSED" if case == "ok-refocused" else "DOT_INSERT_STAGED_EXACT"
            if script == doorbell._DOT_READY:
                return (case != "missing-send" and self.staged_text == args["text"]
                        and (case != "delayed-send" or now[0] > self.inserted_at))
            if script == doorbell._DOT_NATIVE_READY_STATUS:
                return "SEND_BUTTON_ABSENT"
            if script == doorbell._DOT_PROVE:
                assert args["dotTarget"] is True and args["priorRefs"] == sorted(post_settle_history)
                if not self.clicked:
                    return False
                self.prove_calls += 1
                if case == "prior-ref-only":
                    return prior_history[0]
                if case == "synthetic-ref":
                    return doorbell._LOCAL_UI_REF_PREFIX + "f" * 56
                if case == "ambiguous-turn":
                    return "AMBIGUOUS DOT TURN"
                if case == "ref-drift-between-polls":
                    return fresh_ref if self.prove_calls == 1 else fresh_ref_2
                if case == "non-contiguous-polls":
                    return fresh_ref if self.prove_calls in (1, 3, 4) else False
                if case == "click-timeout":
                    return False
                return fresh_ref
            raise AssertionError("unexpected script in OwnedDotPage")

        def wait_for_function(self, script, *, arg, timeout, polling):
            assert script == doorbell._DOT_NATIVE_BUTTON
            assert now[0] == self.inserted_at  # Start observation at insertion; no blind sleep.
            assert (timeout, polling) == (21_500, 100)
            assert "before_send" not in events and not clicks
            if case == "missing-send":
                raise FakePlaywrightTimeoutError("send button absent")
            if case == "delayed-send":
                assert self.evaluate(doorbell._DOT_READY, arg) is False
                now[0] += 0.3  # Simulate the DOM enabling Send during the existing wait.
            assert self.evaluate(doorbell._DOT_READY, arg) is True

            return self.evaluate_handle(script, arg)

        def evaluate_handle(self, script, args):
            assert script == doorbell._DOT_NATIVE_BUTTON
            events.append("sample_send")
            replacement = events.count("sample_send") == 2
            if replacement and case == "replacement-absent":
                return SimpleNamespace(as_element=lambda: None)

            class SendButton:
                def evaluate(self, s, a):
                    assert s == doorbell._DOT_NATIVE_BUTTON_CURRENT
                    if case == "send-blocked" or (
                        case in {"replacement-send", "replacement-absent"} and not replacement
                    ):
                        return False
                    return owned_page.staged_text == a["text"]

                def click(self, *, timeout):
                    assert timeout == doorbell._PROJECT_NATIVE_CLICK_MS
                    clicks.append("click")
                    owned_page.clicked = True
                    if case == "click-timeout":
                        raise FakePlaywrightTimeoutError("click timeout")

            return SimpleNamespace(as_element=lambda: SendButton())

    owned_page = OwnedDotPage()
    pages = [manual_tab]

    def new_cdp_session(page):
        info = {"type": "page", "targetId": page.target_id, "browserContextId": context_id, "url": page.url}
        return SimpleNamespace(send=lambda _m: {"targetInfo": info}, detach=lambda: None)

    context = SimpleNamespace(pages=pages, new_cdp_session=new_cdp_session)

    def new_browser_cdp_session():
        def send(method, params=None):
            if method == "Target.getBrowserContexts":
                return {"browserContextIds": []}
            if method == "Target.getTargets":
                return {"targetInfos": [
                    {"targetId": p.target_id, "type": "page", "browserContextId": context_id}
                    for p in pages
                ]}
            if method == "Target.createTarget":
                assert params == {"url": "about:blank", "background": True}
                pages.append(owned_page)
                return {"targetId": owned_target}
            raise AssertionError(method)

        return SimpleNamespace(send=send, detach=lambda: None)

    contexts_list = [context, SimpleNamespace(pages=[])] if case == "multi-context" else [context]
    browser = SimpleNamespace(
        contexts=contexts_list, new_browser_cdp_session=new_browser_cdp_session,
        is_connected=lambda: connected[0],
    )
    adapter = LocalChromeDoorbellAdapter(allow_submit=True, send_only=True)
    binding = replace(BIND, chat_url=f"https://chatgpt.com/g/{doorbell._OWNER_PROJECT_ID}/project")
    message = "[AI COMMERCE PROJECT DECISION WAKE]\n{\"decision_id\":\"1\"}\nNotify Dot"
    training = case.startswith("training-send-")
    a03 = case.startswith("a03-send-")
    outbound = {}
    training_witnesses = []
    if training:
        request, message, _ = _training_dot_fixture()
        outbound = {"training_send": request, "account_id": "acct-owner-1"}
        binding = replace(binding, route_id="decision-project", generation=1)
    if a03:
        request = doorbell.A03BrainDotReturn("1" * 64, "2" * 64, "r2-r3:journey-1")
        message = request.manifest() + "\nExact authorized A03 task fixture"
        outbound = {"a03_brain_send": request, "account_id": "acct-owner-1"}
        binding = replace(binding, route_id="decision-project", generation=1)
    if case == "a03-send-mixed-type":
        outbound["training_send"] = _training_dot_fixture()[0]
    if case == "a03-send-wrong-manifest":
        message = message.replace(request.correlation_id, "other:correlation")
    payload_sha = hashlib.sha256(message.encode("ascii")).hexdigest()
    if case in {"training-send-wrong-route", "a03-send-wrong-route"}:
        binding = replace(binding, route_id="legacy")
    if case in {"training-send-stale-generation", "a03-send-stale-generation"}:
        binding = replace(binding, generation=0)
    if case in {"training-send-missing-account", "a03-send-missing-account"}:
        outbound["account_id"] = None
    if case in {"training-send-payload-drift", "a03-send-payload-drift"}:
        payload_sha = "0" * 64
    surfaces = []
    fresh_tabs = []
    click_deadlines = []

    capture_res = adapter.dot_decision_ui(
        binding=binding, dot_url=fake_dot_url, message=message, revalidate=lambda: None,
        capture=surfaces.append, before_open=lambda: events.append("before_open"),
        reserved_payload_sha256=payload_sha, expected_dot_sha256=fake_digest,
        _fresh_tab=fresh_tabs.append, _attached_browser=browser, **outbound,
    )
    capture_failures = {
            "redirect": "TARGET_PAGE_CHANGED",
            "login": "PROJECT_AUTH_SURFACE",
            "draft": "DRAFT_PRESENT",
            "duplicate-prior-refs": "DOT_INVENTORY_PREFLIGHT_INVALID",
            "multi-context": "EXACT_CHAT_CONTEXT_AMBIGUOUS",
            "preflight-clock-drift": "TARGET_PAGE_CHANGED",
            "preflight-invalid-shape": "DOT_INVENTORY_PREFLIGHT_INVALID",
    }
    unbound_training = {
        "training-send-wrong-route": "PROJECT_TARGET_UNVERIFIED",
        "training-send-stale-generation": "PROJECT_TARGET_UNVERIFIED",
        "training-send-missing-account": "TRAINING_DOT_REQUEST_INVALID",
        "training-send-payload-drift": "PROJECT_PAYLOAD_CHANGED",
        "a03-send-wrong-route": "A03_BRAIN_DOT_REQUEST_INVALID",
        "a03-send-stale-generation": "A03_BRAIN_DOT_REQUEST_INVALID",
        "a03-send-missing-account": "A03_BRAIN_DOT_REQUEST_INVALID",
        "a03-send-payload-drift": "PROJECT_PAYLOAD_CHANGED",
        "a03-send-mixed-type": "A03_BRAIN_DOT_REQUEST_INVALID",
        "a03-send-wrong-manifest": "A03_BRAIN_DOT_REQUEST_INVALID",
    }
    if case in unbound_training:
        assert capture_res == doorbell.LocalUISendResult(unbound_training[case])
        assert not clicks and not events and not surfaces and not fresh_tabs
        return
    if case in capture_failures:
        assert capture_res == doorbell.LocalUISendResult(capture_failures[case])
        assert "before_stage" not in events and "before_send" not in events
        assert not clicks and not surfaces
        if case == "redirect":
            assert [t.expected_url for t in fresh_tabs] == [None, "about:blank"]
        elif case in ("login", "draft", "duplicate-prior-refs"):
            assert [t.expected_url for t in fresh_tabs] == [None, "about:blank", fake_dot_url]
        return

    assert capture_res.code == "READY"
    assert capture_res.dot_target_sha256 == fake_digest
    post_settle_history = list(prior_history)
    if case in {"drifted-prior-refs", "replaced-prior-refs"}:
        post_settle_history.append(f"Sentinel_{chr(99) * 32}")
    assert len(surfaces) == 1 and surfaces[0].prior_refs == tuple(sorted(prior_history))
    assert owned_page.refs_calls == 1
    assert [t.expected_url for t in fresh_tabs] == [None, "about:blank", fake_dot_url]
    assert fresh_tabs[-1].page is owned_page and fresh_tabs[-1].target_id == owned_target

    unavailable = frozenset({surfaces[0].document}) if case == "unavailable-document" else frozenset()
    if (training or a03) and not case.endswith("-missing-witness"):
        outbound["on_user_turn_witnessed"] = training_witnesses.append
    send_res = adapter.dot_decision_ui(
        binding=binding, dot_url=fake_dot_url, message=message, revalidate=lambda: None,
        before_stage=lambda refs: events.append("before_stage") if refs == tuple(sorted(post_settle_history)) else pytest.fail("baseline not persisted"),
        before_send=lambda: events.append("before_send"),
        document=surfaces[0].document, prior_refs=surfaces[0].prior_refs,
        unavailable_documents=unavailable,
        reserved_payload_sha256=payload_sha, expected_dot_sha256=fake_digest,
        note_step=send_steps.append,
        _attached_browser=browser, _owned_click=(fresh_tabs[-1], click_deadlines.append), **outbound,
    )
    if case in history_recheck_cases | {"insert-exception", "insert-unknown"}:
        assert owned_page.insert_calls == (2 if case in {"insert-history-recovers", "insert-history-persists",
                                                        "insert-history-ambiguous-recovers"} else 1)
        assert owned_page.refs_calls == (3 if case in history_recheck_cases else 2)
        assert events.count("before_stage") == 1
    if case in {"training-send-missing-witness", "a03-send-missing-witness"}:
        denied = "A03_BRAIN_DOT_REQUEST_INVALID" if a03 else "TRAINING_DOT_REQUEST_INVALID"
        assert send_res == doorbell.LocalUISendResult(denied, staged=False)
        assert not clicks and not training_witnesses and not owned_page.insert_calls
    elif case == "unavailable-document":
        assert send_res == doorbell.LocalUISendResult("TARGET_PAGE_CHANGED", staged=False)
        assert not clicks and "before_stage" not in events and send_steps == []
    elif case in {"invalid-recheck-refs", "recheck-account-drift", "recheck-duplicate-appears"}:
        expected_code = {
            "invalid-recheck-refs": "DOT_INVENTORY_RECHECK_INVALID",
            "recheck-account-drift": "ACCOUNT_UNPROVEN",
            "recheck-duplicate-appears": "OUTBOUND_ALREADY_PRESENT",
        }[case]
        assert send_res == doorbell.LocalUISendResult(expected_code, staged=False)
        assert not clicks and "before_stage" not in events and "before_send" not in events and send_steps == []
    elif case in insert_failure_map:
        expected_code = insert_failure_map[case]
        assert send_res == doorbell.LocalUISendResult(expected_code, staged=False)
        assert send_steps == ["T06_INSERT_CALL", doorbell._DOT_INSERT_FAILURE_STEPS[expected_code]]
        assert not clicks and "before_send" not in events and "T06_INSERTED" not in send_steps
        assert "T08_CLICK_CALL" not in send_steps
    elif case in ("insert-raw-boolean", "insert-exception"):
        assert send_res == doorbell.LocalUISendResult("DOT_INSERT_COMMAND_UNKNOWN", staged=False)
        assert send_steps == ["T06_INSERT_CALL", "T06_INSERT_COMMAND_UNKNOWN"]
        assert not clicks and "before_send" not in events and "SECRET_RAW_JS_EXCEPTION" not in send_res.code
    elif case == "insert-disconnected":
        assert send_res == doorbell.LocalUISendResult("PROJECT_CDP_UNAVAILABLE", staged=False)
        assert send_steps == ["T06_INSERT_CALL", "T06_INSERT_COMMAND_UNKNOWN"]
        assert not clicks and "before_send" not in events
    elif case == "missing-send":
        assert send_res == doorbell.LocalUISendResult("SEND_BUTTON_ABSENT", staged=False)
        assert not clicks and send_steps[:2] == ["T06_INSERT_CALL", "T06_INSERTED"]
    elif case in {"send-blocked", "replacement-absent"}:
        assert send_res == doorbell.LocalUISendResult("SEND_BLOCKED", staged=False)
        assert not clicks and events.count("before_send") == 1 and "T08_CLICK_CALL" not in send_steps
        assert events.count("sample_send") == 2 and events.count("insert") == 1
    elif case in ("drifted-prior-refs", "shrunk-prior-refs", "replaced-prior-refs", "ok", "training-send-ok", "a03-send-ok", "ok-refocused",
                   "non-contiguous-polls", "delayed-send", "replacement-send", "insert-history-recovers",
                   "insert-history-ambiguous-recovers"):
        assert events.count("sample_send") == (2 if case == "replacement-send" else 1)
        assert events.count("before_send") == 1 and events.count("insert") == 1
        assert send_res.code == doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED
        assert send_res.staged is True and send_res.chat_url is None
        assert send_res.turn_ref == fresh_ref
        assert send_res.dot_target_sha256 == fake_digest and send_res.document == surfaces[0].document
        assert len(clicks) == 1 and len(click_deadlines) == 1
        if training or a03:
            assert training_witnesses == [fresh_ref]
            assert send_res.assistant_training is None and send_res.assistant_a03_brain is None
        assert owned_page.prove_calls == (4 if case == "non-contiguous-polls" else 2)
        assert events.index("before_stage") < events.index("insert") < events.index("before_send")
        expected_prefix = (["T06_INSERT_CALL", "T06_INSERT_REFOCUSED", "T06_INSERTED"]
                           if case == "ok-refocused" else ["T06_INSERT_CALL", "T06_INSERTED"])
        assert send_steps[:len(expected_prefix)] == expected_prefix
        assert "T08_CLICK_CALL" in send_steps and "T10_EXACT_USER" in send_steps
    elif case in ("ambiguous-turn", "ref-drift-between-polls"):
        assert send_res == doorbell.LocalUISendResult("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS", staged=True)
        assert len(clicks) == 1
    elif case == "click-timeout":
        assert send_res == doorbell.LocalUISendResult("PROJECT_NATIVE_CLICK_TIMEOUT", staged=True)
        assert len(clicks) == 1
    else:
        assert send_res == doorbell.LocalUISendResult("PROJECT_USER_TURN_UNVERIFIED", staged=True)
        assert len(clicks) == 1
    assert manual_tab in pages and manual_tab.url == fake_dot_url


def test_dot_staging_dom_semantics_focus_recovery_classification_and_cleanup_probes():
    fake_dot_url = f"https://chatgpt.com/dots/{'a' * 64}~{'b' * 32}"
    program = r"""
const canon = v => (v && typeof v === 'object' && !Array.isArray(v))
  ? Object.fromEntries(Object.keys(v).sort().map(k => [k, canon(v[k])]))
  : Array.isArray(v) ? v.map(canon) : v;
const assertEq = (actual, expected, label) => {
  if (JSON.stringify(canon(actual)) !== JSON.stringify(canon(expected)))
    throw Error(`${label}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
};
const check = eval(input.check);
const insert = eval(input.insert);
const ready = eval(input.ready);
const nativeButton = eval(input.nativeButton);
const nativeStatus = eval(input.nativeStatus);
const dotDraftPresent = eval(input.dotDraftPresent);
const dotBlankSafe = eval(input.dotBlankSafe);

// Wire real DOM-shaped focus/beforeinput/input/selection/detachment semantics onto ElementNode.
ElementNode.prototype.addEventListener = function(type, fn) {
  if (!this._listeners) this._listeners = new Map();
  if (!this._listeners.has(type)) this._listeners.set(type, []);
  this._listeners.get(type).push(fn);
};
ElementNode.prototype.dispatchEvent = function(event) {
  event.target = this;
  const list = (this._listeners && this._listeners.get(event.type)) || [];
  for (const fn of [...list]) fn(event);
  return !event.defaultPrevented;
};
const origRemoveChild = ElementNode.prototype.removeChild;
ElementNode.prototype.removeChild = function(child) {
  const res = origRemoveChild.call(this, child);
  if (document.activeElement && (document.activeElement === child ||
      (typeof child.contains === 'function' && child.contains(document.activeElement)))) {
    document.activeElement = body;
  }
  return res;
};
ElementNode.prototype.focus = function() {
  if (!html.contains(this)) return;
  if (document.activeElement === this) return;
  document.activeElement = this;
  this.dispatchEvent({type: 'focus', cancelable: false, defaultPrevented: false});
};

const makeFullId = (suffixHex) =>
  `${'1'.repeat(32)}~${'2'.repeat(32)}~CalpicoMessage~Sentinel_${suffixHex}`;
const makeRow = (hex, text, isSelf = false) => {
  const fullId = makeFullId(hex);
  const msgText = el('div', {class: 'message-text', 'data-dot-selectable-message': 'true'}, [txt(text)]);
  const msgBody = el('div', {class: 'message-body', 'data-message-id': fullId}, [msgText]);
  const attrs = {class: isSelf ? 'message-row self' : 'message-row', 'data-message-id': fullId};
  if (!isSelf) attrs['data-dot-message'] = '';
  return el('article', attrs, [msgBody]);
};

let onSelectionChange = null;
let currentSelection = null;
const installRealSelection = () => {
  currentSelection = {
    _ranges: [],
    get rangeCount() { return this._ranges.length; },
    get anchorNode() { return this._ranges.length ? this._ranges[0].startContainer : null; },
    get focusNode() { return this._ranges.length ? this._ranges[0].endContainer : null; },
    getRangeAt(idx) { return this._ranges[idx]; },
    removeAllRanges() { this._ranges = []; },
    addRange(r) {
      this._ranges = [r];
      if (onSelectionChange) onSelectionChange(this);
    },
  };
  globalThis.window = {
    opener: null,
    getSelection: () => currentSelection,
  };
  globalThis.history = {length: 1};
  document.createRange = () => ({
    startContainer: null,
    endContainer: null,
    collapsed: false,
    selectNodeContents(node) {
      this.startContainer = node;
      this.endContainer = node;
      this.collapsed = false;
    },
    collapse(_toStart) {
      this.endContainer = this.startContainer;
      this.collapsed = true;
    },
  });
};

let commandCount = 0;
let rendererMode = 'chromium-lines'; // chromium-lines | truncated | empty-uncommitted | hidden-span | ref-drift | clock-drift | throw | non-bool

const buildTree = () => {
  body.replaceChildren();
  hitOverride.clear();
  onSelectionChange = null;
  document.activeElement = body;
  document.readyState = 'complete';
  location.href = input.args.url;
  Object.defineProperty(globalThis, 'performance', {
    value: {timeOrigin: input.args.documentClock},
    configurable: true,
  });
  installRealSelection();

  const outerMain = el('main', {class: 'shell-main'});
  const threadMain = el('main', {class: 'thread-pane', 'data-codex-composer-reference-drop-target': ''});
  const messageList = el('div', {class: 'message-list'}, [makeRow('01'.repeat(16), 'prior assistant')]);
  const composerWrap = el('div', {class: 'composer-wrap'});
  const roleHost = el('div', {'data-role': 'composer-host'});
  const fileInput = el('input', {type: 'file'}, [], {display: 'none'});
  fileInput.files = [];
  const markedRoot = el('div', {'data-codex-composer-root': '', 'data-dot-composer': ''});
  const footer = el('div', {'data-composer-footer-responsive': '', 'data-composer-rows': '1'});
  const markdown = el('div', {'data-composer-markdown': ''});
  const makeEditor = () => {
    const ed = el('div', {contenteditable: 'true', role: 'textbox', 'aria-multiline': 'true'});
    ed.rect = {left: 0, top: 200, width: 300, height: 40};
    return ed;
  };
  const editor = makeEditor();
  const sendBtn = el('button', {type: 'button', 'data-testid': 'send-button'});
  sendBtn.disabled = true;
  sendBtn.rect = {left: 320, top: 200, width: 36, height: 36};

  markdown.appendChild(editor);
  footer.appendChild(markdown);
  footer.appendChild(sendBtn);
  markedRoot.appendChild(footer);
  roleHost.appendChild(fileInput);
  roleHost.appendChild(markedRoot);
  composerWrap.appendChild(roleHost);
  threadMain.appendChild(messageList);
  threadMain.appendChild(composerWrap);
  outerMain.appendChild(threadMain);
  body.appendChild(outerMain);

  commandCount = 0;
  rendererMode = 'chromium-lines';
  document.execCommand = (cmd, _ui, text) => {
    commandCount++;
    if (cmd !== 'insertText') return false;
    const active = document.activeElement;
    if (!active || !html.contains(active) || !active.isContentEditable) return false;
    if (rendererMode === 'throw') throw Error('SECRET_LEAK_TOKEN_DO_NOT_EXPOSE');
    if (rendererMode === 'non-bool') return undefined;
    const beforeEv = {
      type: 'beforeinput',
      inputType: 'insertText',
      data: text,
      cancelable: true,
      defaultPrevented: false,
      preventDefault() { if (this.cancelable) this.defaultPrevented = true; },
    };
    active.dispatchEvent(beforeEv);
    if (beforeEv.defaultPrevented) return false;
    if (rendererMode === 'chromium-lines') {
      const [first, ...rest] = text.split('\n');
      active.replaceChildren(txt(first), ...rest.map(line => line === '' ? el('div', {}, [el('br')]) : el('div', {}, [txt(line)])));
      sendBtn.disabled = false;
    } else if (rendererMode === 'truncated') {
      active.replaceChildren(txt(text.slice(0, -3)));
      sendBtn.disabled = false;
    } else if (rendererMode === 'empty-uncommitted') {
      active.replaceChildren();
    } else if (rendererMode === 'hidden-span') {
      active.replaceChildren(txt(text), el('span', {}, [txt('x')], {opacity: '0'}));
      sendBtn.disabled = false;
    } else if (rendererMode === 'ref-drift') {
      active.replaceChildren(txt(text));
      sendBtn.disabled = false;
      messageList.appendChild(makeRow('99'.repeat(16), 'concurrent row'));
    } else if (rendererMode === 'clock-drift') {
      active.replaceChildren(txt(text));
      sendBtn.disabled = false;
      Object.defineProperty(globalThis, 'performance', {
        value: {timeOrigin: input.args.documentClock + 1},
        configurable: true,
      });
    }
    active.dispatchEvent({type: 'input', inputType: 'insertText', data: text, cancelable: false, defaultPrevented: false});
    return true;
  };
  return {outerMain, threadMain, messageList, composerWrap, roleHost, fileInput, markedRoot, footer, markdown, editor, sendBtn, makeEditor};
};

args.standbyRefs = [`Sentinel_${'01'.repeat(16)}`];
args.priorRefs = [`Sentinel_${'01'.repeat(16)}`];

// 1. Reproduce stale focus replacement READY -> legacy INSERT_BLOCKED (0 draft, 0 cmd), then prove 1 guarded recovery + 1 command.
let dom = buildTree();
let replacement = dom.makeEditor();
dom.editor.addEventListener('focus', () => {
  dom.markdown.replaceChildren(replacement);
});
assertEq(check(args), 'READY', 'stale focus fixture starts READY');
// Legacy unguarded focus behavior: detaching focused editor resets activeElement to body -> immediate false (INSERT_BLOCKED).
dom.editor.focus();
assertEq(document.activeElement !== dom.editor, true, 'legacy focus-replacement drops stale activeElement');
assertEq(commandCount, 0, 'legacy failure executes zero commands');
assertEq(replacement.textContent, '', 'legacy failure leaves zero draft');

// Now run hardened _DOT_INSERT on a fresh focus-replacement fixture: 1 guarded recovery, then exactly 1 command!
dom = buildTree();
replacement = dom.makeEditor();
dom.editor.addEventListener('focus', () => {
  dom.markdown.replaceChildren(replacement);
});
assertEq(check(args), 'READY', 'hardened focus-replacement starts READY');
assertEq(insert(args), 'DOT_INSERT_STAGED_EXACT_REFOCUSED', 'single focus replacement recovers once and stages exact text');
assertEq(commandCount, 1, 'exactly one execCommand issued after single guarded recovery');
assertEq(document.activeElement === replacement, true, 'replacement editor holds focus');
assertEq(ready(args), true, 'Send predicate becomes ready after guarded recovery');
assertEq(nativeStatus(args), 'READY', 'native Send status ready');
assertEq(nativeButton(args) === dom.sendBtn, true, 'same native Send button selected');

// A replacement is safe to refocus once even if unrelated history mounts.
dom = buildTree();
replacement = dom.makeEditor();
dom.editor.addEventListener('focus', () => { dom.markdown.replaceChildren(replacement); });
replacement.addEventListener('focus', () => {
  dom.messageList.appendChild(makeRow('08'.repeat(16), 'new row during second focus'));
});
assertEq(insert(args), 'DOT_INSERT_STAGED_EXACT_REFOCUSED', 'second focus tolerates unrelated history mount');
assertEq(commandCount, 1, 'second focus drift inserts once');
assertEq(ready(args), true, 'logical multiline draft verified after refocus');

// A bounded recovery must not stage against a newly arrived canonical row
// after the Python snapshot or during the synchronous pre-write checks.
const recoveryArgs = {...args, requireKnownPriorRefs: true, priorRefs: ['Sentinel_' + '01'.repeat(16)]};
dom = buildTree();
dom.messageList.appendChild(makeRow('08'.repeat(16), 'new user row before recovery insert', true));
assertEq(insert(recoveryArgs), 'DOT_INSERT_INITIAL_INVENTORY_CHANGED', 'recovery rejects new canonical USER row on entry');
assertEq(commandCount, 0, 'recovery entry rejects before any write');
dom = buildTree();
dom.editor.addEventListener('focus', () => {
  dom.messageList.appendChild(makeRow('08'.repeat(16), 'new user row during recovery focus', true));
});
assertEq(insert(recoveryArgs), 'DOT_INSERT_AFTER_FOCUS_INVENTORY_CHANGED', 'recovery detects canonical USER row during focus');
assertEq(commandCount, 0, 'recovery focus rejects before any write');
dom = buildTree();
onSelectionChange = () => {
  dom.messageList.appendChild(makeRow('08'.repeat(16), 'new user row after recovery selection', true));
};
assertEq(insert(recoveryArgs), 'DOT_INSERT_BEFORE_WRITE_INVENTORY_CHANGED', 'last check sees canonical USER row after selection');
assertEq(commandCount, 0, 'recovery last check rejects before any write');

// Off-viewport empty editor scrolls into view on focus -> succeeds; unscrollable off-viewport editor fails AFTER_FOCUS with 0 commands.
html.clientWidth = 800;
html.clientHeight = 500;
dom = buildTree();
dom.editor.rect = {left: 0, top: 900, width: 300, height: 40};
hitOverride.set(dom.editor, null);
dom.editor.addEventListener('focus', () => {
  dom.editor.rect = {left: 0, top: 200, width: 300, height: 40};
  hitOverride.clear();
});
assertEq(insert(args), 'DOT_INSERT_STAGED_EXACT', 'off-viewport editor scrolled into view by focus stages once');
assertEq(commandCount, 1, 'scrolled-into-view editor executes one command');

dom = buildTree();
dom.editor.rect = {left: 0, top: 900, width: 300, height: 40};
hitOverride.set(dom.editor, null);
assertEq(insert(args), 'DOT_INSERT_AFTER_FOCUS_EDITOR_BLOCKED', 'still-off-viewport editor after focus fails closed before write');
assertEq(commandCount, 0, 'still-off-viewport editor executes zero commands');
hitOverride.clear();

// Variant where framework autofocuses the replacement editor inside focus listener.
dom = buildTree();
replacement = dom.makeEditor();
dom.editor.addEventListener('focus', () => {
  dom.markdown.replaceChildren(replacement);
  replacement.focus();
});
assertEq(insert(args), 'DOT_INSERT_STAGED_EXACT_REFOCUSED', 'autofocused single replacement recovers once');
assertEq(commandCount, 1, 'autofocused replacement issues exactly one command');

// 2. Two replacements (persistent replacement) rejected BEFORE write (0 commands).
dom = buildTree();
const rep1 = dom.makeEditor();
const rep2 = dom.makeEditor();
dom.editor.addEventListener('focus', () => { dom.markdown.replaceChildren(rep1); });
rep1.addEventListener('focus', () => { dom.markdown.replaceChildren(rep2); });
assertEq(insert(args), 'DOT_INSERT_FOCUS_IDENTITY_BLOCKED', 'persistent two-step replacement blocked before write');
assertEq(commandCount, 0, 'persistent replacement executes zero commands');
assertEq(rep2.textContent, '', 'persistent replacement leaves zero draft');

// 3. Focus refused without replacement & focus exception -> DOT_INSERT_FOCUS_IDENTITY_BLOCKED (0 commands).
dom = buildTree();
dom.editor.addEventListener('focus', () => { document.activeElement = body; });
assertEq(insert(args), 'DOT_INSERT_FOCUS_IDENTITY_BLOCKED', 'refused focus without replacement blocked');
assertEq(commandCount, 0, 'refused focus executes zero commands');

dom = buildTree();
dom.editor.focus = () => { throw Error('SECRET_FOCUS_EXCEPTION'); };
assertEq(insert(args), 'DOT_INSERT_FOCUS_IDENTITY_BLOCKED', 'focus exception classified without leaking');
assertEq(commandCount, 0, 'focus exception executes zero commands');

// 4. A cosmetic wrapper replacement is fine; a changed composer root is not.
dom = buildTree();
const newMarkdown = el('div', {'data-composer-markdown': ''}, [dom.makeEditor()]);
dom.editor.addEventListener('focus', () => {
  dom.footer.replaceChildren(newMarkdown, dom.sendBtn);
});
assertEq(insert(args), 'DOT_INSERT_STAGED_EXACT_REFOCUSED', 'same composer root permits one refocus after layout replacement');
assertEq(commandCount, 1, 'layout replacement still executes exactly one insert');
dom = buildTree();
dom.editor.addEventListener('focus', () => {
  const newRoot = el('div', {'data-dot-composer': ''}, [dom.makeEditor(), dom.sendBtn]);
  dom.roleHost.replaceChildren(newRoot);
});
assertEq(insert(args), 'DOT_INSERT_FOCUS_IDENTITY_BLOCKED', 'changed composer root rejected');
assertEq(commandCount, 0, 'changed composer root executes zero commands');

// 5. Focus-time doc/url/ref/generation/occlusion/auth/draft/attachment drift all rejected BEFORE write (0 commands).
for (const [label, expectedCode, mutateOnFocus] of [
  ['doc-clock-drift', 'DOT_INSERT_AFTER_FOCUS_DOCUMENT', () => {
    Object.defineProperty(globalThis, 'performance', {value: {timeOrigin: args.documentClock + 1}, configurable: true});
  }],
  ['url-drift', 'DOT_INSERT_AFTER_FOCUS_ROUTE', () => { location.href = args.url + '/'; }],
  ['generation-active', 'DOT_INSERT_AFTER_FOCUS_GENERATION', () => { dom.footer.appendChild(el('button', {'data-testid': 'stop-button'})); }],
  ['auth-surface', 'DOT_INSERT_AFTER_FOCUS_AUTH', () => { body.appendChild(el('button', {'data-testid': 'login-button'})); }],
  ['occluded-replacement', 'DOT_INSERT_AFTER_FOCUS_EDITOR_BLOCKED', () => {
    const rep = dom.makeEditor();
    dom.markdown.replaceChildren(rep);
    hitOverride.set(rep, el('div'));
  }],
  ['two-editors-ambiguous', 'DOT_INSERT_AFTER_FOCUS_EDITOR_COUNT', () => {
    dom.markdown.appendChild(dom.makeEditor());
  }],
  ['foreign-draft-on-replacement', 'DOT_INSERT_UNEXPECTED_DRAFT', () => {
    const rep = dom.makeEditor();
    rep.textContent = 'unrelated user draft';
    dom.markdown.replaceChildren(rep);
  }],
  ['attachment-file-on-focus', 'DOT_INSERT_UNEXPECTED_DRAFT', () => {
    dom.fileInput.files = [{name: 'photo.png'}];
  }],
  ['attachment-chip-on-focus', 'DOT_INSERT_UNEXPECTED_DRAFT', () => {
    dom.roleHost.appendChild(el('div', {'data-testid': 'attachment-chip'}, [txt('file.pdf')]));
  }],
]) {
  dom = buildTree();
  dom.editor.addEventListener('focus', mutateOnFocus);
  assertEq(insert(args), expectedCode, `focus drift ${label} rejected`);
  assertEq(commandCount, 0, `focus drift ${label} executes zero commands`);
}

// Pre-insert unexpected draft before focus.
dom = buildTree();
dom.editor.textContent = 'preexisting draft';
assertEq(insert(args), 'DOT_INSERT_UNEXPECTED_DRAFT', 'preexisting draft before focus classified');
assertEq(commandCount, 0, 'preexisting draft executes zero commands');

// 6. Selection failures and selectionchange pre-insert guards (0 commands).
dom = buildTree();
globalThis.window.getSelection = () => null;
assertEq(insert(args), 'DOT_INSERT_SELECTION_BLOCKED', 'missing selection blocked');
assertEq(commandCount, 0, 'missing selection executes zero commands');

dom = buildTree();
onSelectionChange = sel => { sel.removeAllRanges(); };
assertEq(insert(args), 'DOT_INSERT_SELECTION_BLOCKED', 'cleared selection blocked');
assertEq(commandCount, 0, 'cleared selection executes zero commands');

dom = buildTree();
onSelectionChange = sel => {
  sel._ranges = [{startContainer: body, endContainer: body, collapsed: true}];
};
assertEq(insert(args), 'DOT_INSERT_SELECTION_BLOCKED', 'out-of-editor selection blocked');
assertEq(commandCount, 0, 'out-of-editor selection executes zero commands');

dom = buildTree();
onSelectionChange = () => {
  const swapped = dom.makeEditor();
  dom.markdown.replaceChildren(swapped);
  swapped.focus();
};
assertEq(insert(args), 'DOT_INSERT_FOCUS_IDENTITY_BLOCKED', 'post-selection replacement blocked before write');
assertEq(commandCount, 0, 'post-selection replacement executes zero commands');

dom = buildTree();
onSelectionChange = () => { dom.messageList.appendChild(makeRow('03'.repeat(16), 'late row')); };
assertEq(insert(args), 'DOT_INSERT_STAGED_EXACT', 'post-selection history addition does not block input');
assertEq(commandCount, 1, 'post-selection history addition inserts once');

dom = buildTree();
onSelectionChange = () => { dom.editor.textContent = 'user typed'; };
assertEq(insert(args), 'DOT_INSERT_UNEXPECTED_DRAFT', 'post-selection draft blocked before write');
assertEq(commandCount, 0, 'post-selection draft executes zero commands');

// 7. Command rejected vs known exact write vs post-call mismatch / effect ambiguity (1 command, NO duplicate).
// 7a. Clean beforeinput preventDefault -> DOT_INSERT_COMMAND_REJECTED.
dom = buildTree();
dom.editor.addEventListener('beforeinput', ev => { ev.preventDefault(); });
assertEq(insert(args), 'DOT_INSERT_COMMAND_REJECTED', 'clean beforeinput cancel -> command rejected');
assertEq(commandCount, 1, 'rejected command is never retried');
assertEq(dom.editor.textContent, '', 'clean rejection leaves empty editor');

// 7b. beforeinput preventDefault + DOM write (effect ambiguity!) -> DOT_INSERT_COMMAND_UNKNOWN.
dom = buildTree();
dom.editor.addEventListener('beforeinput', ev => {
  ev.preventDefault();
  dom.editor.textContent = args.text;
});
assertEq(insert(args), 'DOT_INSERT_COMMAND_UNKNOWN', 'false command with DOM mutation -> command outcome unknown');
assertEq(commandCount, 1, 'ambiguous false command is never retried');

// 7c. execCommand throws / returns non-boolean -> DOT_INSERT_COMMAND_UNKNOWN (no exception leak).
for (const badMode of ['throw', 'non-bool']) {
  dom = buildTree();
  rendererMode = badMode;
  assertEq(insert(args), 'DOT_INSERT_COMMAND_UNKNOWN', `execCommand ${badMode} -> command outcome unknown`);
  assertEq(commandCount, 1, `${badMode} command is never retried`);
}

// 7d. execCommand returns true with exact write -> DOT_INSERT_STAGED_EXACT.
dom = buildTree();
assertEq(insert(args), 'DOT_INSERT_STAGED_EXACT', 'exact write without focus replacement');
assertEq(commandCount, 1, 'exact write issues one command');
assertEq(ready(args), true, 'exact write satisfies native Send predicate');

// History hydration during an exact write is not an insertion failure.
dom = buildTree();
rendererMode = 'ref-drift';
assertEq(insert(args), 'DOT_INSERT_STAGED_EXACT', 'post-write history change keeps exact insertion');
assertEq(commandCount, 1, 'post-write history change never retries insert');
assertEq(ready(args), true, 'Send is ready after exact insertion with changed history');

// 7e. execCommand returns true YET post-call readback fails -> DOT_INSERT_READBACK_UNPROVEN (no duplicate).
for (const badMode of ['truncated', 'empty-uncommitted', 'hidden-span', 'clock-drift']) {
  dom = buildTree();
  rendererMode = badMode;
  assertEq(insert(args), 'DOT_INSERT_READBACK_UNPROVEN', `post-call ${badMode} -> readback unproven`);
  assertEq(commandCount, 1, `post-call ${badMode} never retries insert`);
}

// 8. Cleanup DOM probes: _DOT_DRAFT_PRESENT & _DOT_CLEANUP_BLANK_SAFE.
dom = buildTree();
assertEq(dotDraftPresent(args), false, 'clean empty dot composer has no draft');
// Existing chat history image does not falsely report a composer draft.
dom.messageList.appendChild(el('img', {src: 'https://example.org/hist.png'}));
assertEq(dotDraftPresent(args), false, 'chat history img is not a draft');
// Auth surface on dot_url with empty composer still has no draft.
const loginBtn = el('button', {'data-testid': 'login-button'});
body.appendChild(loginBtn);
assertEq(dotDraftPresent(args), false, 'auth surface with empty composer has no draft');
body.removeChild(loginBtn);
// Unrelated text draft in editor, file input, and attachment chip all detected.
dom.editor.textContent = 'user typing';
assertEq(dotDraftPresent(args), true, 'editor text detected as draft');
dom.editor.replaceChildren();
dom.fileInput.files = [{name: 'doc.pdf'}];
assertEq(dotDraftPresent(args), true, 'hidden file input attachment detected as draft');
dom.fileInput.files = [];
const chip = el('div', {'data-testid': 'file-preview'}, [txt('img')]);
dom.roleHost.appendChild(chip);
assertEq(dotDraftPresent(args), true, 'attachment preview chip detected as draft');
dom.roleHost.removeChild(chip);
dom.composerWrap.removeAttribute('class');
dom.roleHost.appendChild(chip);
assertEq(dotDraftPresent(args), true, 'wrapperless sibling preview protects tab custody');
dom.roleHost.removeChild(chip);
const bareMedia = el('img', {src: 'blob:synthetic-draft'});
dom.roleHost.appendChild(bareMedia);
assertEq(dotDraftPresent(args), true, 'wrapperless sibling bare media protects tab custody');
dom.roleHost.removeChild(bareMedia);
dom.messageList.appendChild(bareMedia);
assertEq(dotDraftPresent(args), false, 'bare media in history does not protect a blank draft');
dom.messageList.removeChild(bareMedia);
dom.messageList.appendChild(dom.composerWrap);
dom.markedRoot.appendChild(chip);
assertEq(dotDraftPresent(args), true, 'overlapping history never hides a composer attachment');
dom.markedRoot.removeChild(chip);
dom.threadMain.appendChild(dom.composerWrap);
dom.messageList.appendChild(chip);
assertEq(dotDraftPresent(args), false, 'historical attachment preview is not a draft');
dom.messageList.removeChild(chip);
const hiddenDraft = el('textarea', {hidden: ''});
hiddenDraft.value = 'user draft';
dom.roleHost.appendChild(hiddenDraft);
assertEq(dotDraftPresent(args), true, 'wrapperless hidden draft protects tab custody');
dom.roleHost.removeChild(hiddenDraft);
assertEq(dotDraftPresent(args), false, 'wrapperless blank draft still permits cleanup');
dom.composerWrap.setAttribute('class', 'composer-wrap');
// Document clock or URL drift returns TARGET_PAGE_CHANGED.
location.href = 'https://chatgpt.com/c/00000000-0000-0000-0000-000000000001';
assertEq(dotDraftPresent(args), 'TARGET_PAGE_CHANGED', 'navigated foreign URL fails closed in draft probe');
location.href = args.url;
Object.defineProperty(globalThis, 'performance', {value: {timeOrigin: args.documentClock + 1}, configurable: true});
assertEq(dotDraftPresent(args), 'TARGET_PAGE_CHANGED', 'reloaded document clock fails closed in draft probe');

// Pristine about:blank witness probe.
const head = el('head');
html.replaceChildren(head, body);
body.replaceChildren();
document.head = head;
document.readyState = 'complete';
location.href = 'about:blank';
Object.defineProperty(globalThis, 'performance', {value: {timeOrigin: 777}, configurable: true});
globalThis.history = {length: 1};
globalThis.window.opener = null;
assertEq(dotBlankSafe({documentClock: 777}), true, 'pristine blank matches safe witness');
assertEq(dotBlankSafe({documentClock: 778}), false, 'reloaded blank fails witness');
body.appendChild(el('div', {}, [txt('mutated')]));
assertEq(dotBlankSafe({documentClock: 777}), false, 'mutated blank fails witness');
body.replaceChildren();
globalThis.history = {length: 2};
assertEq(dotBlankSafe({documentClock: 777}), false, 'navigated history blank fails witness');
globalThis.history = {length: 1};
location.href = args.url;
assertEq(dotBlankSafe({documentClock: 777}), false, 'non-blank URL fails blank witness');
"""
    _run_dot_real_dom(
        program,
        check=doorbell._DOT_CHECK,
        insert=doorbell._DOT_INSERT,
        ready=doorbell._DOT_READY,
        nativeButton=doorbell._DOT_NATIVE_BUTTON,
        nativeStatus=doorbell._DOT_NATIVE_READY_STATUS,
        dotDraftPresent=doorbell._DOT_DRAFT_PRESENT,
        dotBlankSafe=doorbell._DOT_CLEANUP_BLANK_SAFE,
        args={
            **doorbell._ARGS,
            "url": fake_dot_url,
            "documentClock": 500,
            "project": False,
            "dotTarget": True,
            "nativeProjectSend": True,
            "standbyRefs": [],
            "priorRefs": [],
            "text": "[AI COMMERCE PROJECT DECISION WAKE]\nLine 1\n\nLine 2",
        },
    )


@pytest.mark.parametrize("case", [
    "closed-post-click",
    "closed-pre-send-empty",
    "closed-pre-send-blank",
    "closed-last-page-survivor",
    "navigated-before-cleanup",
    "reloaded-same-url-before-cleanup",
    "navigated-during-survivor",
    "reloaded-before-close-recheck",
    "cdp-url-mismatch",
    "targets-list-url-mismatch",
    "draft-present",
    "draft-appeared-before-close",
    "blank-mutated",
    "blank-redirected",
    "blank-forbidden-post-click",
    "pre-document-no-witness",
    "extra-context",
    "revoked",
])
def test_dot_tab_cleanup_pins_owned_document_url_and_preserves_foreign_or_draft_tabs(monkeypatch, case):
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    fake_dot_url = f"https://chatgpt.com/dots/{'5' * 64}~{'6' * 32}"
    fake_digest = hashlib.sha256(fake_dot_url.encode("utf-8")).hexdigest()
    monkeypatch.setattr(doorbell, "_OWNER_DOT_URL_SHA256", fake_digest)
    binding = replace(BIND, chat_url=f"https://chatgpt.com/g/{doorbell._OWNER_PROJECT_ID}/project")

    context_id = "a" * 32
    owned_target = "b" * 32
    manual_target = "c" * 32
    blank_target = "f" * 32
    initial_clock = 4200.0
    pinned_doc = hashlib.sha256(
        f"{context_id}:{owned_target}:{float(initial_clock).hex()}".encode("ascii")
    ).hexdigest()

    is_blank_case = case in ("closed-pre-send-blank", "blank-mutated", "blank-redirected", "blank-forbidden-post-click")
    expected_tab_url = "about:blank" if is_blank_case else fake_dot_url
    allow_dot_blank = case != "blank-forbidden-post-click" and case != "closed-post-click"

    def forbidden_manual(*_a, **_k):
        raise AssertionError("unrelated manual tab must never be evaluated or closed")

    manual = SimpleNamespace(url=fake_dot_url, target_id=manual_target, evaluate=forbidden_manual)
    closes, blanks, steps = [], [], []
    eval_counts = {"draft": 0, "clock": 0}

    class OwnedPage:
        def __init__(self):
            self.target_id = owned_target
            self.url = expected_tab_url
            self.cdp_url = expected_tab_url
            self.clock = initial_clock
            self.draft = case == "draft-present"
            self.blank_safe = case != "blank-mutated"

        def evaluate(self, script, args=None):
            if script == doorbell._DOCUMENT_CLOCK:
                eval_counts["clock"] += 1
                if case == "reloaded-before-close-recheck" and eval_counts["clock"] >= 3:
                    self.clock = initial_clock + 99.0
                return self.clock
            if script == doorbell._DOT_DRAFT_PRESENT:
                eval_counts["draft"] += 1
                assert args["url"] == fake_dot_url and args["documentClock"] == self.clock
                if case == "draft-appeared-before-close" and eval_counts["draft"] >= 2:
                    self.draft = True
                return self.draft
            if script == doorbell._DOT_CLEANUP_BLANK_SAFE:
                assert args == {"documentClock": self.clock}
                return self.blank_safe
            raise AssertionError(f"unexpected script: {script[:40]}")

    owned = OwnedPage()
    if case == "navigated-before-cleanup":
        owned.url = OTHER
        owned.cdp_url = OTHER
    elif case == "reloaded-same-url-before-cleanup":
        owned.clock = initial_clock + 1.0
    elif case == "cdp-url-mismatch":
        owned.cdp_url = OTHER
    elif case == "blank-redirected":
        owned.url = "https://chatgpt.com/auth/login"
        owned.cdp_url = "https://chatgpt.com/auth/login"

    if case == "pre-document-no-witness":
        tab = doorbell._FreshProjectTab(context_id, owned_target)
    else:
        tab = doorbell._FreshProjectTab(context_id, owned_target, pinned_doc, owned, expected_tab_url)

    pages = [owned] if case in ("closed-last-page-survivor", "navigated-during-survivor") else [manual, owned]

    def new_cdp_session(page):
        assert page is owned
        info = {"type": "page", "targetId": page.target_id, "browserContextId": context_id, "url": page.cdp_url}
        return SimpleNamespace(send=lambda _m: {"targetInfo": info}, detach=lambda: None)

    context = SimpleNamespace(pages=pages, new_cdp_session=new_cdp_session)

    def send_browser(method, params=None):
        if method == "Target.getBrowserContexts":
            return {"browserContextIds": []}
        if method == "Target.createTarget":
            assert params == {"url": "about:blank", "background": True}
            survivor = SimpleNamespace(url="about:blank", target_id=blank_target)
            blanks.append(survivor)
            pages.append(survivor)
            if case == "navigated-during-survivor":
                owned.url = OTHER
                owned.cdp_url = OTHER
            return {"targetId": blank_target}
        if method == "Target.getTargets":
            infos = []
            for p in pages:
                entry = {"targetId": p.target_id, "type": "page", "browserContextId": context_id}
                if p is owned and case == "targets-list-url-mismatch":
                    entry["url"] = OTHER
                elif hasattr(p, "url"):
                    entry["url"] = p.url
                infos.append(entry)
            return {"targetInfos": infos}
        if method == "Target.closeTarget":
            assert params == {"targetId": owned_target}
            closes.append(owned_target)
            pages[:] = [p for p in pages if p.target_id != owned_target]
            return {"success": True}
        raise AssertionError(method)

    contexts = [context, SimpleNamespace(pages=[])] if case == "extra-context" else [context]
    browser = SimpleNamespace(
        contexts=contexts,
        is_connected=lambda: True,
        new_browser_cdp_session=lambda: SimpleNamespace(send=send_browser, detach=lambda: None),
    )

    reval_calls = []

    def revalidate():
        reval_calls.append(True)
        return not (case == "revoked" and len(reval_calls) >= 2)

    adapter = LocalChromeDoorbellAdapter(allow_submit=True, send_only=True)
    result = adapter._cleanup_project_tab(
        binding=binding, browser=browser, tab=tab, revalidate=revalidate,
        note_step=steps.append, dot_expected_url=fake_dot_url, dot_expected_sha256=fake_digest,
        check_dot_draft=True, allow_dot_blank=allow_dot_blank,
    )
    if case in ("closed-post-click", "closed-pre-send-empty", "closed-pre-send-blank", "closed-last-page-survivor"):
        assert result == "CLOSED"
        assert closes == [owned_target]
        assert steps == ["T13_CLOSE_CALL", "T14_CLOSE_ACK", "T15_TARGET_ABSENT", "T16_SURVIVOR_OBSERVED"]
        assert len(blanks) == (case == "closed-last-page-survivor")
        assert owned not in pages
    elif case in ("draft-present", "draft-appeared-before-close"):
        assert result == "WAIT_DRAFT"
        assert closes == [] and steps == [] and owned in pages
    elif case == "revoked":
        assert result == "RETIRED"
        assert closes == [] and steps == [] and owned in pages
    else:
        assert result == "WAIT_BROWSER"
        assert closes == [] and steps == [] and owned in pages
    if manual_target not in ("", ) and case not in ("closed-last-page-survivor", "navigated-during-survivor"):
        assert manual in pages


def _make_valid_a10_research_json(request_sha256: str, reservation_id: str, *, outcome: str = "NO_SUITABLE_OPPORTUNITY") -> str:
    import json

    payload = {
        "schema_version": "A10ResearchResult.v1",
        "request_sha256": request_sha256,
        "reservation_id": reservation_id,
        "outcome": outcome,
        "sources": [
            {
                "source_key": "src1",
                "url": "https://example.com/market-report",
                "publisher": "Example Research",
                "retrieved_at": "2026-12-15T10:00:00Z",
                "published_at": "2026-12-10T00:00:00Z",
                "excerpt": "Observed category volume flat across 30 days.",
                "metric": "search_interest",
                "metric_kind": "RELATIVE_INDEX",
                "unit": "index_0_100",
                "denominator": None,
                "query_context": "desk organizer US 30d",
                "geo": "US",
                "locale": "en-US",
                "timezone": "UTC",
                "baseline_id": None,
                "normalization_id": None,
                "query_batch": None,
                "relative_scale": [0, 100],
                "window_kind": "INTERVAL",
            }
        ],
        "candidates": [],
        "selected_candidate_key": None,
        "limitations": ["No candidate met comparable evidence threshold."],
    }
    return json.dumps(payload, separators=(",", ":"))


def test_dot_assistant_research_dom_observer_positive_and_negative_matrix():
    fake_dot_url = f"https://chatgpt.com/dots/{'7' * 64}~{'8' * 32}"
    req_sha = "c" * 64
    res_id = "d" * 64
    valid_json = _make_valid_a10_research_json(req_sha, res_id)
    parsed_py, raw_py, sha_py = doorbell.parse_a10_research_assistant_response(
        valid_json, expected_request_sha256=req_sha, expected_reservation_id=res_id,
    )
    assert parsed_py["outcome"] == "NO_SUITABLE_OPPORTUNITY"
    assert len(sha_py) == 64 and raw_py.startswith(b"{")

    program = r"""
const canon = v => (v && typeof v === 'object' && !Array.isArray(v))
  ? Object.fromEntries(Object.keys(v).sort().map(k => [k, canon(v[k])]))
  : Array.isArray(v) ? v.map(canon) : v;
const assertEq = (actual, expected, label) => {
  if (JSON.stringify(canon(actual)) !== JSON.stringify(canon(expected)))
    throw Error(`${label}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
};
const observe = eval(input.observe);
const validJson = input.validJson;
const makeFullId = (suffixHex, prefixA = '1'.repeat(32), prefixB = '2'.repeat(32)) =>
  `${prefixA}~${prefixB}~CalpicoMessage~Sentinel_${suffixHex}`;

const makeRow = ({
  fullId, isSelf = true, dotMessage = false, textNodes = null,
  extraRowAttrs = {}, extraBodyAttrs = {}, selectable = true,
}) => {
  const rowAttrs = {class: isSelf ? 'message-row self' : 'message-row', ...extraRowAttrs};
  if (fullId !== null) rowAttrs['data-message-id'] = fullId;
  if (dotMessage) rowAttrs['data-dot-message'] = '';
  const bodyAttrs = {class: 'message-body', ...extraBodyAttrs};
  if (fullId !== null) bodyAttrs['data-message-id'] = fullId;
  const textAttrs = selectable ? {class: 'message-text', 'data-dot-selectable-message': 'true'} : {class: 'message-text'};
  const msgText = el('div', textAttrs, textNodes ?? [txt('earlier')]);
  const msgBody = el('div', bodyAttrs, [msgText]);
  const row = el('article', rowAttrs, [msgBody]);
  return {row, body: msgBody, textEl: msgText};
};

const makeFencedNodes = (jsonText, {lang = 'language-json', header = true, proseBefore = null, proseAfter = null, extraPre = false} = {}) => {
  const nodes = [];
  if (proseBefore) nodes.push(el('p', {}, [txt(proseBefore)]));
  if (header) {
    nodes.push(el('div', {class: 'code-block-header'}, [
      el('span', {}, [txt('json')]),
      el('button', {type: 'button'}, [txt('Copy code')]),
    ]));
  }
  const codeAttrs = lang ? {class: lang} : {};
  nodes.push(el('pre', {}, [el('code', codeAttrs, [txt(jsonText)])]));
  if (extraPre) nodes.push(el('pre', {}, [el('code', {class: 'language-json'}, [txt('{}')])]));
  if (proseAfter) nodes.push(el('p', {}, [txt(proseAfter)]));
  return nodes;
};

const buildDotTree = ({accountId = 'acct-owner-1'} = {}) => {
  body.replaceChildren();
  hitOverride.clear();
  if (accountId !== null) {
    body.appendChild(el('div', {'data-account-id': accountId}));
  }
  const outerMain = el('main', {class: 'shell-main'});
  const threadMain = el('main', {class: 'thread-pane', 'data-codex-composer-reference-drop-target': ''});
  const messageList = el('div', {class: 'message-list'});
  const composerWrap = el('div', {class: 'composer-wrap'});
  const roleHost = el('div', {'data-role': 'composer-host'});
  const markedRoot = el('div', {'data-codex-composer-root': '', 'data-dot-composer': ''});
  const footer = el('div', {'data-composer-footer-responsive': '', 'data-composer-rows': '1'});
  const markdown = el('div', {'data-composer-markdown': ''});
  const editor = el('div', {contenteditable: 'true', role: 'textbox', 'aria-multiline': 'true'});
  const sendBtn = el('button', {type: 'button', 'data-testid': 'send-button'});
  sendBtn.disabled = true;
  markdown.appendChild(editor);
  footer.appendChild(markdown);
  footer.appendChild(sendBtn);
  markedRoot.appendChild(footer);
  roleHost.appendChild(markedRoot);
  composerWrap.appendChild(roleHost);
  threadMain.appendChild(messageList);
  threadMain.appendChild(composerWrap);
  outerMain.appendChild(threadMain);
  body.appendChild(outerMain);
  return {outerMain, threadMain, messageList, footer, editor, sendBtn};
};

const priorSelfHex = '01'.repeat(16);
const priorAsstHex = '02'.repeat(16);
const userHex = '11'.repeat(16);
const asstHex = '22'.repeat(16);
const userFullId = makeFullId(userHex);
const userRef = `Sentinel_${userHex}`;
const asstRef = `Sentinel_${asstHex}`;

const baseSetup = ({accountId = 'acct-owner-1'} = {}) => {
  const dom = buildDotTree({accountId});
  const p1 = makeRow({fullId: makeFullId(priorSelfHex), isSelf: true, textNodes: [txt('old user')]});
  const p2 = makeRow({fullId: makeFullId(priorAsstHex), isSelf: false, dotMessage: true, textNodes: [txt(validJson)]});
  const u1 = makeRow({fullId: userFullId, isSelf: true, textNodes: [txt(args.text)]});
  dom.messageList.appendChild(p1.row);
  dom.messageList.appendChild(p2.row);
  dom.messageList.appendChild(u1.row);
  return {dom, p1, p2, u1};
};

// 1. Stale/preexisting assistant message before userRow is NEVER accepted.
let s = baseSetup();
assertEq(observe(args), {status: 'NO_ASSISTANT_TURN', userRef}, 'preexisting json before user turn ignored');

// 2. Positive: single fenced JSON code block with header + Copy button, no prose.
const aFenced = makeRow({
  fullId: makeFullId(asstHex), isSelf: false, dotMessage: true,
  textNodes: makeFencedNodes(validJson),
});
s.dom.messageList.appendChild(aFenced.row);
assertEq(observe(args), {
  status: 'COMPLETE', text: validJson, userRef, assistantRef: asstRef,
  directReply: false, replyToRef: null, authorEvidence: 'DOT_MESSAGE_MARKED',
}, 'fenced json code block accepted');

// 2b. Pinned expectedUserRef + explicit account_id match.
assertEq(observe({...args, expectedUserRef: userRef, account_id: 'acct-owner-1'}), {
  status: 'COMPLETE', text: validJson, userRef, assistantRef: asstRef,
  directReply: false, replyToRef: null, authorEvidence: 'DOT_MESSAGE_MARKED',
}, 'expectedUserRef + matching account_id accepted');

// 3. Positive: direct reply (full CalpicoMessage ID) works EVEN across an intervening USER turn and unrelated directToOther reply!
s = baseSetup();
const intervening = makeRow({fullId: makeFullId('33'.repeat(16)), isSelf: true, textNodes: [txt('unrelated manual follow-up')]});
const unrelatedOther = makeRow({
  fullId: makeFullId('34'.repeat(16)), isSelf: false, dotMessage: true,
  extraRowAttrs: {'data-reply-to-message-id': makeFullId(priorSelfHex)},
  textNodes: [txt('reply to older question')],
});
const aDirectFull = makeRow({
  fullId: makeFullId(asstHex), isSelf: false, dotMessage: true,
  extraRowAttrs: {'data-reply-to-message-id': userFullId},
  textNodes: makeFencedNodes(validJson),
});
s.dom.messageList.appendChild(intervening.row);
s.dom.messageList.appendChild(unrelatedOther.row);
s.dom.messageList.appendChild(aDirectFull.row);
assertEq(observe({...args, expectedUserRef: userRef}), {
  status: 'COMPLETE', text: validJson, userRef, assistantRef: asstRef,
  directReply: true, replyToRef: userRef, authorEvidence: 'DOT_MESSAGE_MARKED',
}, 'direct reply full ID survives intervening USER turn and unrelated directToOther');

// 3b. Positive: direct reply with projected Sentinel_<32hex> attribute.
aDirectFull.row.removeAttribute('data-reply-to-message-id');
aDirectFull.row.setAttribute('data-in-reply-to', userRef);
assertEq(observe({...args, expectedUserRef: userRef}).directReply, true, 'direct reply projected ref accepted');

// 4. Positive: plain JSON object (including faithful auto-linked URL), literal unrendered fence, and inline <code>.
s = baseSetup();
const urlPart = 'https://example.com/market-report';
const [beforeUrl, afterUrl] = validJson.split(urlPart);
const aPlainLinked = makeRow({
  fullId: makeFullId(asstHex), isSelf: false, dotMessage: true,
  textNodes: [
    txt(beforeUrl),
    el('a', {href: urlPart}, [txt(urlPart)], {display: 'inline'}),
    txt(afterUrl),
  ],
});
s.dom.messageList.appendChild(aPlainLinked.row);
assertEq(observe(args).status, 'COMPLETE', 'plain json with faithful auto-linked url accepted');

aPlainLinked.textEl.replaceChildren(txt('```json\n' + validJson + '\n```'));
assertEq(observe(args).text, validJson, 'literal unrendered json fence accepted');

aPlainLinked.textEl.replaceChildren(el('code', {class: 'language-json'}, [txt(validJson)]));
assertEq(observe(args).text, validJson, 'single inline code json accepted');

// 5. Negative: account mismatch / empty / conflicting [data-account-id].
assertEq(observe({...args, account_id: 'acct-other'}), {status: 'ACCOUNT_UNPROVEN'}, 'wrong account_id rejected');
const conflictAcct = el('div', {'data-account-id': 'acct-owner-2'});
body.appendChild(conflictAcct);
assertEq(observe(args), {status: 'ACCOUNT_UNPROVEN'}, 'conflicting data-account-id rejected even when account_id omitted');
body.removeChild(conflictAcct);
s = baseSetup({accountId: ''});
assertEq(observe(args), {status: 'ACCOUNT_UNPROVEN'}, 'empty data-account-id rejected');

// 6. Negative: auth surface, URL drift, clock drift.
s = baseSetup();
const loginBtn = el('button', {'data-testid': 'login-button'});
body.appendChild(loginBtn);
assertEq(observe(args), {status: 'PROJECT_AUTH_SURFACE'}, 'login surface rejected');
body.removeChild(loginBtn);

location.href = args.url + '/other';
assertEq(observe(args), {status: 'TARGET_PAGE_CHANGED'}, 'route drift rejected');
location.href = args.url;

Object.defineProperty(globalThis, 'performance', {value: {timeOrigin: args.documentClock + 1}, configurable: true});
assertEq(observe(args), {status: 'TARGET_PAGE_CHANGED'}, 'clock drift rejected');
Object.defineProperty(globalThis, 'performance', {value: {timeOrigin: args.documentClock}, configurable: true});

// 7. Negative: reordered history (priorRef produced by real snapshot_refs appearing after userRow).
const checkPreflight = eval(input.check);
s = baseSetup();
s.dom.editor.rect = {left: 0, top: 200, width: 300, height: 40};
s.dom.sendBtn.rect = {left: 320, top: 200, width: 36, height: 36};
s.dom.messageList.removeChild(s.u1.row);
// Mount persistent legitimate decorations (reply-reference + owned image card) on canonical prior assistant p2.
const p2ReplyBtn = el('button', {
  type: 'button', class: 'reply-reference reply-chain-reference',
  'data-message-id': makeFullId(priorSelfHex),
}, [txt('reply to old user')]);
const p2ImgAttrs = {'data-message-id': makeFullId(priorAsstHex), 'data-attachment-id': '11111111-2222-3333-4444-555555555555'};
const p2ImgCard = el('button', {...p2ImgAttrs, type: 'button', class: 'attachment-image-card attachment-image-trigger',
  'data-action': 'open-image', 'data-message-image': 'original'}, [txt('preview')]);
const p2AttachList = el('div', {class: 'attachment-list'}, [el('div', {class: 'message-surface'}, [p2ImgCard])]);
s.p2.row.appendChild(p2ReplyBtn);
s.p2.body.appendChild(p2AttachList);
const livePriorRaw = checkPreflight({...args, snapshotRefs: true, snapshotSurfaceDetails: true, priorRefs: []});
assertEq(Array.isArray(livePriorRaw), true, 'live snapshot returns ref array, got ' + JSON.stringify(livePriorRaw));
const livePriorSnap = livePriorRaw.sort();
assertEq(livePriorSnap, [`Sentinel_${priorSelfHex}`, `Sentinel_${priorAsstHex}`].sort(),
  'live snapshot priorRefs includes canonical prior USER and positive assistant refs while excluding decorations');
s.dom.messageList.appendChild(s.u1.row);
// With persistent legitimate decorations still present, a fresh correlated typed assistant succeeds.
const freshAfterDecorated = makeRow({
  fullId: makeFullId(asstHex), isSelf: false, dotMessage: true,
  textNodes: makeFencedNodes(validJson),
});
s.dom.messageList.appendChild(freshAfterDecorated.row);
assertEq(observe({...args, priorRefs: livePriorSnap}), {
  status: 'COMPLETE', text: validJson, userRef, assistantRef: asstRef,
  directReply: false, replyToRef: null, authorEvidence: 'DOT_MESSAGE_MARKED',
}, 'persistent legitimate decorations allow exact correlated typed assistant readback');
s.dom.messageList.removeChild(freshAfterDecorated.row);
// Moving old canonical prior assistant p2 (containing valid JSON!) after new USER MUST trigger HISTORY_REORDERED.
s.dom.messageList.removeChild(s.p2.row);
s.dom.messageList.appendChild(s.p2.row);
assertEq(observe({...args, priorRefs: livePriorSnap}), {status: 'HISTORY_REORDERED', userRef},
  'old canonical assistant ref from live snapshot reordered after new user turn triggers HISTORY_REORDERED');

// 8. Negative: owner .self lookalike containing exact JSON/IDs is NEVER accepted as Mark D.
s = baseSetup();
const ownerLookalike = makeRow({
  fullId: makeFullId('44'.repeat(16)), isSelf: true,
  textNodes: makeFencedNodes(validJson),
});
s.dom.messageList.appendChild(ownerLookalike.row);
assertEq(observe({...args, expectedUserRef: userRef}), {status: 'NO_ASSISTANT_TURN', userRef}, 'owner lookalike ignored when pinned');
assertEq(observe(args), {status: 'NO_ASSISTANT_TURN', userRef}, 'unrelated owner row cannot become an assistant response');

// 9. Negative: non-self row missing [data-dot-message] OR contradictory author attr -> AUTHOR_UNVERIFIED.
s = baseSetup();
const noDotMarker = makeRow({
  fullId: makeFullId(asstHex), isSelf: false, dotMessage: false,
  textNodes: makeFencedNodes(validJson),
});
s.dom.messageList.appendChild(noDotMarker.row);
assertEq(observe(args), {status: 'AUTHOR_UNVERIFIED', userRef}, 'missing [data-dot-message] rejected');

s = baseSetup();
const contraAuthor = makeRow({
  fullId: makeFullId(asstHex), isSelf: false, dotMessage: true,
  extraRowAttrs: {'data-message-author-role': 'user'},
  textNodes: makeFencedNodes(validJson),
});
s.dom.messageList.appendChild(contraAuthor.row);
assertEq(observe(args), {status: 'SURFACE_UNPROVEN'}, 'contradictory [data-dot-message] + user role rejected at inventory');

s = baseSetup();
const contraSender = makeRow({
  fullId: makeFullId(asstHex), isSelf: false, dotMessage: true,
  extraRowAttrs: {'data-sender-role': 'tool'},
  textNodes: makeFencedNodes(validJson),
});
s.dom.messageList.appendChild(contraSender.row);
assertEq(observe(args), {status: 'AUTHOR_UNVERIFIED', userRef}, 'contradictory sender role rejected as AUTHOR_UNVERIFIED');

// 10. Negative: malformed reply attr OR reply targeting wrong message with expected IDs -> REPLY_UNBOUND.
s = baseSetup();
const badReply = makeRow({
  fullId: makeFullId(asstHex), isSelf: false, dotMessage: true,
  extraRowAttrs: {'data-reply-to-message-id': 'not-a-valid-ref'},
  textNodes: makeFencedNodes(validJson),
});
s.dom.messageList.appendChild(badReply.row);
assertEq(observe(args), {status: 'REPLY_UNBOUND', userRef}, 'malformed reply attr rejected');

s = baseSetup();
const wrongTargetReply = makeRow({
  fullId: makeFullId(asstHex), isSelf: false, dotMessage: true,
  extraRowAttrs: {'data-reply-to-message-id': makeFullId(priorSelfHex)},
  textNodes: makeFencedNodes(validJson),
});
s.dom.messageList.appendChild(wrongTargetReply.row);
assertEq(observe(args), {status: 'REPLY_UNBOUND', userRef}, 'reply to wrong message mentioning expected IDs rejected');

// 11. Negative: intervening USER turn before an unlinked Mark D reply -> INTERVENING_USER_TURN.
s = baseSetup();
const intervening2 = makeRow({fullId: makeFullId('55'.repeat(16)), isSelf: true, textNodes: [txt('manual question')]});
const unlinkedAfter = makeRow({
  fullId: makeFullId(asstHex), isSelf: false, dotMessage: true,
  textNodes: makeFencedNodes(validJson),
});
s.dom.messageList.appendChild(intervening2.row);
s.dom.messageList.appendChild(unlinkedAfter.row);
assertEq(observe({...args, expectedUserRef: userRef}), {status: 'INTERVENING_USER_TURN', userRef}, 'unlinked reply after intervening USER turn rejected');

// 12. Negative: duplicate direct replies and multiple unlinked Mark D replies -> AMBIGUOUS_ASSISTANT_TURN.
s = baseSetup();
const dup1 = makeRow({
  fullId: makeFullId('61'.repeat(16)), isSelf: false, dotMessage: true,
  extraRowAttrs: {'data-reply-to-message-id': userFullId},
  textNodes: makeFencedNodes(validJson),
});
const dup2 = makeRow({
  fullId: makeFullId('62'.repeat(16)), isSelf: false, dotMessage: true,
  extraRowAttrs: {'data-reply-to-message-id': userFullId},
  textNodes: makeFencedNodes(validJson),
});
s.dom.messageList.appendChild(dup1.row);
s.dom.messageList.appendChild(dup2.row);
assertEq(observe(args), {status: 'AMBIGUOUS_ASSISTANT_TURN', userRef}, 'duplicate direct replies rejected');

s = baseSetup();
const multi1 = makeRow({fullId: makeFullId('63'.repeat(16)), isSelf: false, dotMessage: true, textNodes: [txt('Working on it...')]});
const multi2 = makeRow({fullId: makeFullId('64'.repeat(16)), isSelf: false, dotMessage: true, textNodes: makeFencedNodes(validJson)});
s.dom.messageList.appendChild(multi1.row);
s.dom.messageList.appendChild(multi2.row);
assertEq(observe(args), {status: 'AMBIGUOUS_ASSISTANT_TURN', userRef}, 'multiple unlinked assistant messages rejected');

// 13. Negative: streaming, progressbar, stop button, uncertain finality, errors.
s = baseSetup();
const aOk = makeRow({fullId: makeFullId(asstHex), isSelf: false, dotMessage: true, textNodes: makeFencedNodes(validJson)});
s.dom.messageList.appendChild(aOk.row);

const stopBtn = el('button', {'data-testid': 'stop-button'});
s.dom.footer.appendChild(stopBtn);
assertEq(observe(args), {status: 'STREAMING', userRef}, 'active stop button -> STREAMING');
s.dom.footer.removeChild(stopBtn);

const prog = el('div', {role: 'progressbar'}, [txt('typing')]);
s.dom.messageList.appendChild(prog);
assertEq(observe(args), {status: 'STREAMING', userRef}, 'thread progressbar -> STREAMING');
s.dom.messageList.removeChild(prog);

aOk.row.setAttribute('data-is-streaming', 'true');
assertEq(observe(args), {status: 'STREAMING', userRef}, 'row data-is-streaming -> STREAMING');
aOk.row.removeAttribute('data-is-streaming');

aOk.row.setAttribute('data-message-status', 'partial');
assertEq(observe(args), {status: 'FINALITY_UNVERIFIED', userRef}, 'partial message status -> FINALITY_UNVERIFIED');
aOk.row.removeAttribute('data-message-status');

aOk.row.setAttribute('data-message-status', 'complete');
assertEq(observe(args).status, 'COMPLETE', 'explicit complete status accepted');
aOk.row.removeAttribute('data-message-status');

aOk.row.setAttribute('data-message-status', 'error');
assertEq(observe(args), {status: 'RESPONSE_ERROR', userRef}, 'row error status -> RESPONSE_ERROR');
aOk.row.removeAttribute('data-message-status');

const sendErr = el('div', {'data-testid': 'send-error'}, [txt('failed')]);
s.dom.footer.appendChild(sendErr);
assertEq(observe(args), {status: 'RESPONSE_ERROR', userRef}, 'thread send error -> RESPONSE_ERROR');
s.dom.footer.removeChild(sendErr);

// 14. Negative: prose + JSON, multiple <pre>, wrong language, hidden text, oversize.
for (const [label, nodes, expectedStatus] of [
  ['prose-before', makeFencedNodes(validJson, {proseBefore: 'Here is the JSON:'}), 'RESPONSE_INVALID'],
  ['prose-after', makeFencedNodes(validJson, {proseAfter: 'Let me know!'}), 'RESPONSE_INVALID'],
  ['two-pre-blocks', makeFencedNodes(validJson, {extraPre: true}), 'RESPONSE_INVALID'],
  ['wrong-lang', makeFencedNodes(validJson, {lang: 'language-python'}), 'RESPONSE_INVALID'],
  ['hidden-text', [
    ...makeFencedNodes(validJson),
    el('span', {}, [txt('secret')], {opacity: '0'}),
  ], 'RESPONSE_INVALID'],
]) {
  aOk.textEl.replaceChildren(...nodes);
  assertEq(observe(args), {status: expectedStatus, userRef}, `payload rejection ${label}`);
}

aOk.textEl.replaceChildren(...makeFencedNodes(validJson));
assertEq(observe({...args, assistantMaxChars: 50}), {status: 'RESPONSE_TOO_LARGE', userRef}, 'oversize json rejected');

// #2587: the real Dot presents the frozen USER guidance as inline Markdown,
// and the exact adjacent Mark D JSON in a marked CODE block without PRE.
s = baseSetup();
const fence = String.fromCharCode(96).repeat(3);
const a10Before = '[AI COMMERCE PROJECT DECISION WAKE]\n' +
  '{"provenance":"LOCAL_PRODUCTION_A10_RESEARCH"}\n' +
  'A10 M00 Market Research (Brain-owned): reply with a fenced json block (';
const a10After = ') and no other prose.';
const a10Args = {...args, text: a10Before + fence + 'json ... ' + fence + a10After};
const setInline = marker => s.u1.textEl.replaceChildren(el('div', {}, [
  el('p', {}, [txt(a10Before), el('span', marker ? {'data-markdown-copy': 'inline-code'} : {},
    [txt('json ... ')], {display: 'inline'}), txt(a10After)]),
]));
const jsonHeader = el('div', {'data-markdown-copy': 'exclude'}, [
  el('div', {}, [txt('json')]),
  el('button', {type: 'button', 'aria-label': 'copy', 'data-state': 'closed'}),
]);
const jsonCode = el('code', {}, [txt(validJson)]);
const jsonBlock = el('div', {'data-markdown-copy': 'code-block'}, [
  jsonHeader, el('div', {}, [jsonCode]),
]);
const native = makeRow({fullId: makeFullId(asstHex), isSelf: false, dotMessage: true,
  selectable: false, textNodes: [el('div', {'data-markdown-copy': 'contents'}, [jsonBlock])]});
s.dom.messageList.appendChild(native.row);
setInline(true);
const prove = eval(input.prove);
assertEq(prove(a10Args), userRef, 'native send witnesses rendered exact typed A10 USER');
assertEq(observe(a10Args), {
  status: 'COMPLETE', text: validJson, userRef, assistantRef: asstRef,
  directReply: false, replyToRef: null, authorEvidence: 'DOT_MESSAGE_MARKED',
}, 'exact adjacent Mark D JSON with native toolbar projects and stays bound');
setInline(false);
assertEq(observe(a10Args), {status: 'NO_USER_TURN'}, 'unmarked text is not trusted as rendered Markdown');
setInline(true);
assertEq(observe({...a10Args, text: a10Args.text.replace('LOCAL_PRODUCTION_A10_RESEARCH','UNRELATED')}),
  {status: 'NO_USER_TURN'}, 'wrong typed request cannot use renderer equivalence');
assertEq(observe({...a10Args, text: a10Args.text.replace('other prose','any other prose')}),
  {status: 'NO_USER_TURN'}, 'another payload is not a USER witness');
native.row.setAttribute('data-state','closed');
assertEq(observe(a10Args), {status:'FINALITY_UNVERIFIED', userRef}, 'message state is never toolbar state');
native.row.removeAttribute('data-state');
const toolbarButton = jsonHeader.querySelector('button');
toolbarButton.setAttribute('data-complete', 'false');
assertEq(observe(a10Args), {status:'STREAMING', userRef}, 'typed incomplete flag not ignored on toolbar');
toolbarButton.removeAttribute('data-complete');
toolbarButton.removeAttribute('data-state');
native.textEl.appendChild(el('p', {}, [txt('unexpected prose')]));
assertEq(observe(a10Args), {status:'RESPONSE_INVALID', userRef}, 'prose after native JSON is not a valid return');
native.textEl.removeChild(native.textEl.lastChild);
jsonHeader.appendChild(el('span', {}, [txt('more than language label')]));
assertEq(observe(a10Args), {status:'RESPONSE_INVALID', userRef}, 'unrecognized marked header does not suppress prose');

// Training uses the same DOM proof, but never the A10 prompt-rendering exception.
const trainingArgs = {...args, text: input.trainingMessage, expectedUserRef: userRef, account_id: 'acct-owner-1',
  expectedRequestSha256: input.trainingRequest, expectedReservationId: input.trainingReservation,
  assistantMaxChars: 4096, trainingReturn: true};
s = baseSetup();
s.u1.textEl.replaceChildren(txt(input.trainingMessage));
const trainingAssistant = makeRow({fullId: makeFullId(asstHex), isSelf: false, dotMessage: true,
  textNodes: makeFencedNodes(input.trainingJson)});
s.dom.messageList.appendChild(trainingAssistant.row);
assertEq(observe(trainingArgs), {status:'COMPLETE', text:input.trainingJson, userRef, assistantRef:asstRef,
  directReply:false, replyToRef:null, authorEvidence:'DOT_MESSAGE_MARKED'}, 'bound Training DOM readback');
assertEq(observe({...trainingArgs, account_id:'foreign-account'}), {status:'ACCOUNT_UNPROVEN'}, 'different account fails');
assertEq(observe({...trainingArgs, text:args.text}), {status:'NO_USER_TURN'}, 'A10 prompt cannot witness Training');
trainingAssistant.row.setAttribute('data-state','running');
assertEq(observe(trainingArgs), {status:'STREAMING', userRef}, 'unfinished Training outcome remains pending');
s.dom.messageList.removeChild(s.u1.row);
assertEq(observe(trainingArgs), {status:'PINNED_USER_NOT_MOUNTED'}, 'exact history may not be mounted');
assertEq(observe({...trainingArgs, trainingReturn:false}), {status:'NO_USER_TURN'}, 'A10 behavior unchanged');
const copy = makeRow({fullId: makeFullId('45'.repeat(16)), textNodes:[txt(input.trainingMessage)]});
s.dom.messageList.appendChild(copy.row);
assertEq(observe(trainingArgs), {status:'AMBIGUOUS_USER_TURN'}, 'copied payload never stands in for old turn');
s.dom.messageList.removeChild(copy.row);
s.dom.messageList.replaceChildren(s.u1.row, trainingAssistant.row);
trainingAssistant.row.removeAttribute('data-state');
assertEq(observe(trainingArgs).status, 'COMPLETE', 'remount of exact turn can complete normally');

"""
    training, training_message, training_payload = _training_dot_fixture()
    _run_dot_real_dom(
        program,
        check=doorbell._DOT_CHECK,
        observe=doorbell._DOT_ASSISTANT_RESEARCH,
        prove=doorbell._DOT_PROVE,
        validJson=valid_json,
        trainingMessage=training_message,
        trainingRequest=training.request_sha256,
        trainingReservation=training.reservation_id,
        trainingJson=json.dumps(training_payload),
        args={
            **doorbell._ARGS,
            "url": fake_dot_url,
            "documentClock": 900,
            "project": False,
            "dotTarget": True,
            "nativeProjectSend": True,
            "standbyRefs": [f"Sentinel_{'01' * 16}", f"Sentinel_{'02' * 16}"],
            "priorRefs": [f"Sentinel_{'01' * 16}", f"Sentinel_{'02' * 16}"],
            "expectedRequestSha256": req_sha,
            "expectedReservationId": res_id,
            "assistantMaxChars": 32768,
            "text": "[AI COMMERCE PROJECT DECISION WAKE]\n{\"reservation_id\":\"" + res_id + "\"}\nA10 test",
        },
    )


def _training_dot_fixture():
    expected = doorbell.TrainingDotReturn("a" * 64, "b" * 64, "c" * 64, ("d" * 64, "e" * 64))
    fields = dict(request_sha256="a" * 64, reservation_id="b" * 64, round_id="c" * 64)
    message = "[AI COMMERCE TRAINING OUTCOME REQUEST]\n" + json.dumps({
        "schema_version": "TrainingDotRequest.v1", **fields, "artifact_refs": ["d" * 64, "e" * 64],
    }, sort_keys=True, separators=(",", ":")) + "\nFrozen synthetic outcome test"
    assert message == expected.request_manifest() + "\nFrozen synthetic outcome test"
    payload = {"schema_version": "TrainingDotOutcome.v1", **fields,
               "artifacts": [{"artifact_ref": label, "sha256": "f" * 64} for label in expected.artifact_refs],
               "grade_receipt_hint": "1" * 64}
    return expected, message, payload


def test_dot_training_observes_only_original_owned_document_and_sends_nothing(monkeypatch):
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    fake_url = f"https://chatgpt.com/dots/{'7' * 64}~{'8' * 32}"
    dot_sha = hashlib.sha256(fake_url.encode()).hexdigest()
    monkeypatch.setattr(doorbell, "_OWNER_DOT_URL_SHA256", dot_sha)
    expected, message, payload = _training_dot_fixture()
    user = f"Sentinel_{'11' * 16}"
    assistant = f"Sentinel_{'22' * 16}"
    prior = f"Sentinel_{'33' * 16}"
    clock, ctx, target = 900.0, "9" * 32, "8" * 32
    doc = hashlib.sha256(f"{ctx}:{target}:{clock.hex()}".encode()).hexdigest()

    def confirmed(text):
        return dict(status="COMPLETE", userRef=user, assistantRef=assistant,
                    directReply=True, replyToRef=user, authorEvidence="DOT_MESSAGE_MARKED", text=text)

    wire = json.dumps(payload)
    checks = []
    responses = []

    def read(script, args=None):
        if script == doorbell._DOCUMENT_CLOCK:
            return clock
        assert script == doorbell._DOT_ASSISTANT_RESEARCH
        assert (args["url"], args["account_id"], args["expectedUserRef"], args["priorRefs"], args["text"]) == (
            fake_url, "acct-owner-1", user, [prior], message,
        )
        checks.append("read")
        return responses.pop(0)

    page = SimpleNamespace(url=fake_url, evaluate=read)
    context = SimpleNamespace(pages=[page], new_cdp_session=lambda _page: SimpleNamespace(
        send=lambda _m: {"targetInfo": {"type": "page", "url": fake_url,
                                        "targetId": target, "browserContextId": ctx}}, detach=lambda: None,
    ))
    browser = SimpleNamespace(contexts=[context], is_connected=lambda: True)
    adapter = LocalChromeDoorbellAdapter(allow_submit=False, send_only=True)
    binding = replace(BIND, route_id="decision-project", generation=1)
    base = dict(binding=binding, dot_url=fake_url, revalidate=lambda: checks.append("guard"),
                observe=True, document=doc, prior_refs=(prior,), expected_dot_sha256=dot_sha,
                expected_user_turn_ref=user, account_id="acct-owner-1", training_return=expected,
                _attached_browser=browser)

    def call(*, prompt=message, **overrides):
        return adapter.dot_decision_ui(**(base | {
            "message": prompt, "reserved_payload_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        } | overrides))

    responses[:] = [confirmed(wire), confirmed(wire)]
    result = call()
    assert result.code == doorbell.LOCAL_UI_EXISTING_TURN_RECONCILED
    assert not result.staged and result.assistant_research is None and result.assistant_decision is None
    witness = result.assistant_training
    assert witness.verified_by_doorbell and witness.document == doc and witness.turn_ref == user
    assert witness.account_id == "acct-owner-1" and witness.assistant_turn_ref == assistant
    assert witness.expected == expected and witness.outcome.artifact_digests == ("f" * 64, "f" * 64)
    assert witness.outcome.grade_receipt_hint == "1" * 64
    assert witness.assistant_bytes == wire.encode() and witness.assistant_sha256 == hashlib.sha256(wire.encode()).hexdigest()
    assert not replace(witness).verified_by_doorbell
    assert checks.count("read") == 2 and "guard" in checks

    for samples, code in (
        ([dict(status="STREAMING", userRef=user)], "TRAINING_DOT_RESPONSE_PENDING"),
        ([dict(status="ACCOUNT_UNPROVEN")], "ACCOUNT_UNPROVEN"),
        ([dict(status="AMBIGUOUS_ASSISTANT_TURN", userRef=user)], "TRAINING_DOT_RESPONSE_CONFLICT"),
        ([confirmed(wire), confirmed(json.dumps(payload | {"grade_receipt_hint": None}))], "TRAINING_DOT_RESPONSE_CONFLICT"),
        ([confirmed(wire), dict(status="STREAMING", userRef=user)], "TRAINING_DOT_RESPONSE_UNSTABLE"),
        ([dict(status="PINNED_USER_NOT_MOUNTED")], "TRAINING_DOT_USER_NOT_MOUNTED"),
        ([dict(status="NO_USER_TURN")], "PROJECT_USER_TURN_UNVERIFIED"),
        ([confirmed(wire) | {"assistantRef": prior}], "TRAINING_DOT_RESPONSE_UNPROVEN"),
        ([confirmed(wire) | {"authorEvidence": "USER_TEXT"}], "TRAINING_DOT_RESPONSE_UNPROVEN"),
        ([confirmed(wire) | {"replyToRef": prior}], "TRAINING_DOT_RESPONSE_UNPROVEN"),
        ([confirmed(json.dumps(payload | {"candidate_score": 100}))], "TRAINING_DOT_RESPONSE_INVALID"),
        ([confirmed(json.dumps(payload | {"artifacts": payload["artifacts"][::-1]}))], "TRAINING_DOT_RESPONSE_INVALID"),
        ([confirmed(json.dumps(payload | {"request_sha256": "2" * 64}))], "TRAINING_DOT_RESPONSE_BINDING_MISMATCH"),
        ([confirmed(json.dumps(payload | {"reservation_id": "2" * 64}))], "TRAINING_DOT_RESPONSE_BINDING_MISMATCH"),
        ([confirmed(json.dumps(payload | {"round_id": "2" * 64}))], "TRAINING_DOT_RESPONSE_BINDING_MISMATCH"),
        ([confirmed(wire.replace('"artifact_ref":', '"artifact_ref":"duplicate","artifact_ref":', 1))], "TRAINING_DOT_RESPONSE_INVALID"),
        ([confirmed(wire.replace('"grade_receipt_hint":', '"grade_receipt_hint":null,"grade_receipt_hint":', 1))], "TRAINING_DOT_RESPONSE_INVALID"),
        ([confirmed(wire.replace("f" * 64, "F" * 64))], "TRAINING_DOT_RESPONSE_INVALID"),
        ([confirmed(wire + ' ' * 4096)], "TRAINING_DOT_RESPONSE_TOO_LARGE"),
    ):
        responses[:] = samples
        rejected = call()
        assert rejected.code == code and rejected.assistant_training is None
        assert not rejected.staged

    old_reads = checks.count("read")
    assert call(document="0" * 64).code == "PROJECT_POST_SEND_PAGE_MISSING"
    assert call(expected_user_turn_ref=None).code == "TRAINING_DOT_REQUEST_INVALID"
    assert call(account_id=None).code == "TRAINING_DOT_REQUEST_INVALID"
    assert call(prompt=message.replace("TRAINING OUTCOME REQUEST", "PROJECT DECISION WAKE")).code == "TRAINING_DOT_REQUEST_INVALID"
    assert call(a10_research_return=("a" * 64, "b" * 64)).code == "TRAINING_DOT_REQUEST_INVALID"
    assert call(prompt=message.replace('"round_id":', '"round_id":null,"round_id":', 1)).code == "TRAINING_DOT_REQUEST_INVALID"
    assert call(observe=False).code == "PROJECT_TARGET_UNVERIFIED"
    adapter.allow_submit = True
    assert call(observe=False).code == "TRAINING_DOT_REQUEST_INVALID"
    assert checks.count("read") == old_reads
    with pytest.raises(ValueError, match="TRAINING_DOT_REQUEST_INVALID"):
        replace(expected, artifact_refs=(expected.artifact_refs[0],) * 2)


def test_dot_decision_ui_a10_send_observe_and_reconcile_url_contracts(monkeypatch):
    monkeypatch.setattr(doorbell, "_is_windows", lambda: True)
    monkeypatch.setattr(doorbell, "_PROJECT_POLL_SECONDS", 0.0)
    monkeypatch.setattr(doorbell, "_PROJECT_USER_OBSERVE_SECONDS", 0.2)

    fake_dot_url = f"https://chatgpt.com/dots/{'9' * 64}~{'a' * 32}"
    fake_digest = hashlib.sha256(fake_dot_url.encode("utf-8")).hexdigest()
    monkeypatch.setattr(doorbell, "_OWNER_DOT_URL_SHA256", fake_digest)
    binding = replace(BIND, route_id="decision-project", generation=1,
                      chat_url=f"https://chatgpt.com/g/{doorbell._OWNER_PROJECT_ID}/project")

    req_sha = "e" * 64
    res_id = "f" * 64
    msg = "[AI COMMERCE PROJECT DECISION WAKE]\n{\"request_sha256\":\"" + req_sha + "\"}\nDot A10 test"
    msg_sha = hashlib.sha256(msg.encode("ascii")).hexdigest()
    valid_json = _make_valid_a10_research_json(req_sha, res_id)
    prior_ref = f"Sentinel_{'01' * 16}"
    user_ref = f"Sentinel_{'22' * 16}"
    asst_ref = f"Sentinel_{'33' * 16}"

    ctx_id = "c" * 32
    owned_tid = "1" * 32
    manual_tid = "2" * 32
    owned_clock = 1000.0
    manual_clock = 2000.0
    owned_doc = hashlib.sha256(f"{ctx_id}:{owned_tid}:{float(owned_clock).hex()}".encode("ascii")).hexdigest()
    manual_doc = hashlib.sha256(f"{ctx_id}:{manual_tid}:{float(manual_clock).hex()}".encode("ascii")).hexdigest()

    class FakeBtn:
        def __init__(self, on_click):
            self.on_click = on_click

        def as_element(self):
            return self

        def evaluate(self, script, _args=None):
            assert script == doorbell._DOT_NATIVE_BUTTON_CURRENT
            return True

        def click(self, timeout=None):
            self.on_click()

    class FakeDotPage:
        def __init__(self, tid, url, clock, responses=None, *, forbidden=False):
            self.target_id = tid
            self.url = url
            self.cdp_url = url
            self.clock = clock
            self.responses = list(responses or [])
            self.forbidden = forbidden
            self.clicked = 0
            self.proves = 0
            self.assistant_calls = 0

        def evaluate(self, script, args=None):
            if self.forbidden and script != doorbell._DOCUMENT_CLOCK:
                raise AssertionError("manual tab must not be evaluated when owned tab exists")
            if script == doorbell._DOCUMENT_CLOCK:
                return self.clock
            if script == doorbell._DOT_CHECK and not args.get("snapshotRefs"):
                return "READY"
            if script in (doorbell._DOT_CHECK, doorbell._DOT_PRE_STAGE_REFS):
                return [prior_ref]
            if script == doorbell._DOT_INSERT:
                return "DOT_INSERT_STAGED_EXACT"
            if script == doorbell._DOT_PROVE:
                self.proves += 1
                return user_ref
            if script == doorbell._DOT_ASSISTANT_RESEARCH:
                self.assistant_calls += 1
                idx = min(self.assistant_calls - 1, len(self.responses) - 1)
                return self.responses[idx]
            raise AssertionError(f"unexpected script: {script[:40]}")

        def wait_for_function(self, script, arg=None, timeout=None, polling=None):
            assert script == doorbell._DOT_NATIVE_BUTTON
            return self.evaluate_handle(script, arg)

        def evaluate_handle(self, script, args=None):
            assert script == doorbell._DOT_NATIVE_BUTTON
            return FakeBtn(lambda: setattr(self, "clicked", self.clicked + 1))

    def make_browser(pages):
        def new_cdp_session(page):
            info = {"type": "page", "targetId": page.target_id, "browserContextId": ctx_id, "url": page.cdp_url}
            return SimpleNamespace(send=lambda _m: {"targetInfo": info}, detach=lambda: None)

        context = SimpleNamespace(pages=pages, new_cdp_session=new_cdp_session)
        return SimpleNamespace(contexts=[context], is_connected=lambda: True)

    # 1. Send mode (A10): passes None click_deadline (no 45s timer!), persists witness BEFORE readback, returns PENDING.
    events = []
    deadlines = []
    owned_pending = FakeDotPage(owned_tid, fake_dot_url, owned_clock, responses=[{"status": "NO_ASSISTANT_TURN", "userRef": user_ref}])
    manual_tab = FakeDotPage(manual_tid, fake_dot_url, manual_clock, forbidden=True)
    browser = make_browser([manual_tab, owned_pending])
    adapter = LocalChromeDoorbellAdapter(allow_submit=True, send_only=True)
    tab = doorbell._FreshProjectTab(ctx_id, owned_tid, owned_doc, owned_pending, fake_dot_url)

    def on_witness(ref):
        events.append(("witness", ref, owned_pending.assistant_calls))

    res_pending = adapter.dot_decision_ui(
        binding=binding, dot_url=fake_dot_url, message=msg, revalidate=lambda: None,
        before_stage=lambda _refs: events.append(("stage",)),
        before_send=lambda: events.append(("send",)),
        document=owned_doc, prior_refs=(prior_ref,), reserved_payload_sha256=msg_sha,
        expected_dot_sha256=fake_digest, a10_research_return=(req_sha, res_id),
        on_user_turn_witnessed=on_witness, _attached_browser=browser,
        _owned_click=(tab, deadlines.append),
    )
    assert res_pending.code == "A10_RESEARCH_RESPONSE_PENDING" and res_pending.staged is True
    assert res_pending.turn_ref == user_ref and res_pending.assistant_research is None
    assert deadlines == [None]  # NO 45s teardown timer for Dot A10!
    assert events == [("stage",), ("send",), ("witness", user_ref, 0)]  # Witness persisted BEFORE assistant read!
    assert owned_pending.clicked == 1

    # 1b. Contrast: generic Dot (a10_research_return=None) STILL passes a 45s float deadline!
    gen_deadlines = []
    owned_generic = FakeDotPage(owned_tid, fake_dot_url, owned_clock)
    gen_browser = make_browser([manual_tab, owned_generic])
    gen_tab = doorbell._FreshProjectTab(ctx_id, owned_tid, owned_doc, owned_generic, fake_dot_url)
    res_gen = adapter.dot_decision_ui(
        binding=binding, dot_url=fake_dot_url, message=msg, revalidate=lambda: None,
        before_stage=lambda _refs: None, before_send=lambda: None,
        document=owned_doc, prior_refs=(prior_ref,), reserved_payload_sha256=msg_sha,
        expected_dot_sha256=fake_digest, _attached_browser=gen_browser,
        _owned_click=(gen_tab, gen_deadlines.append),
    )
    assert res_gen.code == doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED and res_gen.assistant_research is None
    assert len(gen_deadlines) == 1 and isinstance(gen_deadlines[0], float)

    # 2. Send mode complete -> DotAssistantObservation + unstable sample check.
    complete_payload = {
        "status": "COMPLETE", "text": valid_json, "userRef": user_ref,
        "assistantRef": asst_ref, "directReply": True, "replyToRef": user_ref,
        "authorEvidence": "DOT_MESSAGE_MARKED",
    }
    owned_ok = FakeDotPage(owned_tid, fake_dot_url, owned_clock, responses=[complete_payload, complete_payload])
    ok_browser = make_browser([manual_tab, owned_ok])
    ok_tab = doorbell._FreshProjectTab(ctx_id, owned_tid, owned_doc, owned_ok, fake_dot_url)
    res_ok = adapter.dot_decision_ui(
        binding=binding, dot_url=fake_dot_url, message=msg, revalidate=lambda: None,
        before_stage=lambda _refs: None, before_send=lambda: None,
        document=owned_doc, prior_refs=(prior_ref,), reserved_payload_sha256=msg_sha,
        expected_dot_sha256=fake_digest, a10_research_return=(req_sha, res_id),
        _attached_browser=ok_browser, _owned_click=(ok_tab, lambda _d: None),
    )
    assert res_ok.code == doorbell.LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED
    obs = res_ok.assistant_research
    assert type(obs) is doorbell.DotAssistantObservation
    assert obs.verified_by_doorbell is True and obs.kind == "A10_RESEARCH"
    assert obs.dot_target_sha256 == fake_digest and obs.document == owned_doc and obs.observed_document == owned_doc
    assert obs.turn_ref == user_ref and obs.assistant_turn_ref == asst_ref
    assert obs.direct_reply is True and obs.reply_to_turn_ref == user_ref
    assert obs.author_evidence == "DOT_MESSAGE_MARKED" and obs.recovered_by_turn_ref is False

    # Unstable repeat read rejected.
    owned_unstable = FakeDotPage(
        owned_tid, fake_dot_url, owned_clock,
        responses=[complete_payload, {"status": "STREAMING", "userRef": user_ref}],
    )
    unstable_browser = make_browser([owned_unstable])
    unstable_tab = doorbell._FreshProjectTab(ctx_id, owned_tid, owned_doc, owned_unstable, fake_dot_url)
    res_unstable = adapter.dot_decision_ui(
        binding=binding, dot_url=fake_dot_url, message=msg, revalidate=lambda: None,
        before_stage=lambda _refs: None, before_send=lambda: None,
        document=owned_doc, prior_refs=(prior_ref,), reserved_payload_sha256=msg_sha,
        expected_dot_sha256=fake_digest, a10_research_return=(req_sha, res_id),
        _attached_browser=unstable_browser, _owned_click=(unstable_tab, lambda _d: None),
    )
    assert res_unstable.code == "A10_RESEARCH_RESPONSE_UNSTABLE" and res_unstable.assistant_research is None

    # 3. Observe mode (strictly read-only, works with allow_submit=False):
    ro_adapter = LocalChromeDoorbellAdapter(allow_submit=False, send_only=True)
    # 3a. Owned tab coexists with manual tab -> captures owned tab, discovers & persists witness when expected_user_turn_ref is None.
    captured_owned = []
    persisted_refs = []
    owned_rec = FakeDotPage(owned_tid, fake_dot_url, owned_clock, responses=[complete_payload, complete_payload])
    rec_browser = make_browser([manual_tab, owned_rec])
    resolved_url, resolved_code = ro_adapter.resolve_dot_reconcile_url(
        binding=binding, revalidate=lambda: None, browser=rec_browser,
        expected_sha256=fake_digest, document=owned_doc,
    )
    assert (resolved_url, resolved_code) == (fake_dot_url, "READY")
    res_rec_owned = ro_adapter.dot_decision_ui(
        binding=binding, dot_url=fake_dot_url, message=msg, revalidate=lambda: None,
        observe=True, document=owned_doc, prior_refs=(prior_ref,), reserved_payload_sha256=msg_sha,
        expected_dot_sha256=fake_digest, a10_research_return=(req_sha, res_id),
        expected_user_turn_ref=None, on_user_turn_witnessed=persisted_refs.append,
        _observed_owned_tab=captured_owned.append, _attached_browser=rec_browser,
    )
    assert res_rec_owned.code == doorbell.LOCAL_UI_EXISTING_TURN_RECONCILED
    assert persisted_refs == [user_ref]
    assert len(captured_owned) == 1 and captured_owned[0].document == owned_doc
    assert res_rec_owned.assistant_research.recovered_by_turn_ref is False

    # 3b. Owned tab disappeared/restarted WITHOUT persisted user_turn_ref -> FAILS CLOSED (never adopt by URL/payload alone!).
    manual_only = FakeDotPage(manual_tid, fake_dot_url, manual_clock, responses=[complete_payload, complete_payload])
    manual_only_browser = make_browser([manual_only])
    res_missing = ro_adapter.dot_decision_ui(
        binding=binding, dot_url=fake_dot_url, message=msg, revalidate=lambda: None,
        observe=True, document=owned_doc, prior_refs=(prior_ref,), reserved_payload_sha256=msg_sha,
        expected_dot_sha256=fake_digest, a10_research_return=(req_sha, res_id),
        expected_user_turn_ref=None, _attached_browser=manual_only_browser,
    )
    assert res_missing.code == "PROJECT_POST_SEND_PAGE_MISSING" and res_missing.assistant_research is None
    assert manual_only.assistant_calls == 0

    # 3c. Owned tab disappeared/restarted WITH persisted user_turn_ref -> read-only recovery on exact frozen Dot route!
    captured_manual = []
    res_rec_ref = ro_adapter.dot_decision_ui(
        binding=binding, dot_url=fake_dot_url, message=msg, revalidate=lambda: None,
        observe=True, document=owned_doc, prior_refs=(prior_ref,), reserved_payload_sha256=msg_sha,
        expected_dot_sha256=fake_digest, a10_research_return=(req_sha, res_id),
        expected_user_turn_ref=user_ref, _observed_owned_tab=captured_manual.append,
        _attached_browser=manual_only_browser,
    )
    assert res_rec_ref.code == doorbell.LOCAL_UI_EXISTING_TURN_RECONCILED
    assert captured_manual == []  # Manual tab NEVER marked as owned tab for closing!
    obs_rec = res_rec_ref.assistant_research
    assert type(obs_rec) is doorbell.DotAssistantObservation
    assert obs_rec.recovered_by_turn_ref is True
    assert obs_rec.document == owned_doc and obs_rec.observed_document == manual_doc
    assert obs_rec.turn_ref == user_ref

    # 3d. Ambiguous multiple Dot tabs without owned doc match -> DOT_TARGET_AMBIGUOUS in both resolve & observe.
    manual2 = FakeDotPage("3" * 32, fake_dot_url, 3000.0, responses=[complete_payload])
    ambig_browser = make_browser([manual_only, manual2])
    assert ro_adapter.resolve_dot_reconcile_url(
        binding=binding, revalidate=lambda: None, browser=ambig_browser,
        expected_sha256=fake_digest, document=owned_doc,
    ) == (None, "DOT_TARGET_AMBIGUOUS")
    res_ambig = ro_adapter.dot_decision_ui(
        binding=binding, dot_url=fake_dot_url, message=msg, revalidate=lambda: None,
        observe=True, document=owned_doc, prior_refs=(prior_ref,), reserved_payload_sha256=msg_sha,
        expected_dot_sha256=fake_digest, a10_research_return=(req_sha, res_id),
        expected_user_turn_ref=user_ref, _attached_browser=ambig_browser,
    )
    assert res_ambig.code == "DOT_TARGET_AMBIGUOUS"
