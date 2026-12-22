"""Required opt-in proof on a disposable hosted runner, not a normal pytest skip.

Usage after separately approved provisioning (no installs by this harness):
  python tests/test_wakehub_exact_chromium.py --chrome <absolute binary> --include-synthetic-input --include-synthetic-typed-original
Set AI_COMMERCE_DISPOSABLE_CDP_FIXTURE=1 only on a disposable isolated VM.
Exit nonzero on missing capability or any custody/protocol failure.
"""
import argparse
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
from unittest.mock import patch
from time import monotonic

from ai_commerce.remote import cdp_doorbell as dot
from ai_commerce.wakehub_cdp import cdp_exact_target as native
from ai_commerce.wakehub_cdp.cdp_exact_dot import ExactDotReads, _dot_read_parameters
from ai_commerce.wakehub_cdp.cdp_exact_dot_effect import (
    OwnedDotDocument, open_native_dot_driver, open_original_dot_readback,
)

FIXTURE_URL = "https://chatgpt.com/dots/" + "1"*64 + "~" + "2"*32
OWNER_REF = "Sentinel_" + "3"*32
PRIOR_ASST_REF = "Sentinel_" + "5"*32
NEW_REF = "Sentinel_" + "4"*32
OWNER_TEXT = "synthetic owner marker"
MESSAGE = "synthetic guarded Wake payload"
FIXTURE_DIGEST = hashlib.sha256(FIXTURE_URL.encode("ascii")).hexdigest()
FIXTURE_HTML = r"""<!doctype html><meta charset="utf-8"><title>disposable exact Dot fixture</title>
<style>main,.message-list,[data-dot-composer]{display:block; padding:12px}
.message-row,.message-body,.message-text {display:block; min-height:16px}
[contenteditable]{display:block; width:350px; min-height:36px; border:1px solid}
button{display:block; margin:10px; padding:12px 24px}</style>
<main data-codex-composer-reference-drop-target>
<section class="message-list"></section>
<section class="composer-wrap"><div data-dot-composer>
<div contenteditable="true" role="textbox" aria-multiline="true"></div>
<button type="button" data-testid="send-button" disabled>Send</button>
</div></section></main>
<script>
const list = document.querySelector('.message-list');
const edit = document.querySelector('[contenteditable]');
let send = document.querySelector('[data-testid="send-button"]');
window.__fixtureClicks = 0;
window.__fixtureStaleClicks = 0;
window.__fixtureMutateOnMousedown = null;
function owner(ref, text) {
  const id = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa~bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb~CalpicoMessage~' + ref;
  const row = document.createElement('article'); row.className = 'message-row self';
  row.setAttribute('data-message-id', id);
  const body = document.createElement('div'); body.className = 'message-body';
  body.setAttribute('data-message-id', id);
  const value = document.createElement('div'); value.className = 'message-text';
  value.setAttribute('data-dot-selectable-message','true'); value.textContent = text;
  body.append(value); row.append(body); list.append(row);
}
function bindSend(btn) {
  btn.addEventListener('mousedown', () => {
    if (window.__fixtureMutateOnMousedown === 'stop') {
      btn.setAttribute('data-testid', 'stop-button');
      btn.textContent = 'Stop';
    } else if (window.__fixtureMutateOnMousedown === 'account_marker') {
      const m = document.createElement('div');
      m.setAttribute('data-account-id', 'acct-unexpected-postpress');
      document.body.append(m);
    }
  });
  btn.addEventListener('click', event => {
    if (btn !== send) { window.__fixtureStaleClicks += 1; return; }
    if (!event.isTrusted || btn.disabled || list.querySelectorAll('article.message-row.self').length !== 1) return;
    window.__fixtureClicks += 1;
    owner('__NEW_REF__', edit.textContent);
    edit.textContent=''; btn.disabled=true;
  });
}
window.__fixtureMountCanonicalPriorAssistantWithDecorations = () => {
  const id = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa~bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb~CalpicoMessage~__PRIOR_ASST_REF__';
  const asst = document.createElement('article');
  asst.className = 'message-row';
  asst.setAttribute('data-message-id', id);
  asst.setAttribute('data-dot-message', 'true');
  const replyBtn = document.createElement('button');
  replyBtn.type = 'button';
  replyBtn.className = 'reply-reference reply-chain-reference';
  replyBtn.setAttribute('data-message-id', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa~bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb~CalpicoMessage~__OWNER_REF__');
  replyBtn.textContent = 'reply';
  const body = document.createElement('div');
  body.className = 'message-body';
  body.setAttribute('data-message-id', id);
  const value = document.createElement('div');
  value.className = 'message-text';
  value.setAttribute('data-dot-selectable-message', 'true');
  value.textContent = 'prior canonical assistant';
  const attachList = document.createElement('div');
  attachList.className = 'attachment-list';
  const surface = document.createElement('div');
  surface.className = 'message-surface';
  const imgBtn = document.createElement('button');
  imgBtn.type = 'button';
  imgBtn.className = 'attachment-image-card attachment-image-trigger';
  imgBtn.setAttribute('data-message-id', id);
  imgBtn.setAttribute('data-attachment-id', '11111111-2222-3333-4444-555555555555');
  imgBtn.setAttribute('data-action', 'open-image');
  imgBtn.setAttribute('data-message-image', 'original');
  imgBtn.textContent = 'image';
  surface.append(imgBtn);
  attachList.append(surface);
  body.append(value, attachList);
  asst.append(replyBtn, body);
  list.append(asst);
  return true;
};
window.__fixtureMountAssistantDecorations = (tall = false) => {
  const asst = document.createElement('article');
  asst.className = 'message-row';
  asst.setAttribute('data-dot-message', '');
  if (tall) asst.style.minHeight = '1400px';
  const replyBtn = document.createElement('button');
  replyBtn.type = 'button';
  replyBtn.className = 'reply-reference reply-chain-reference';
  replyBtn.setAttribute('data-message-id', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa~bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb~CalpicoMessage~__OWNER_REF__');
  replyBtn.textContent = 'reply';
  const body = document.createElement('div');
  body.className = 'message-body';
  const loading = document.createElement('div');
  loading.setAttribute('data-message-id', 'asst-loading-decoration-1');
  loading.setAttribute('data-attachment-id', 'opaque-loading');
  loading.textContent = 'loading image';
  const imgWrap = document.createElement('div');
  imgWrap.className = 'assistant-image-wrapper';
  const imgBtn = document.createElement('button');
  imgBtn.type = 'button';
  imgBtn.setAttribute('data-message-id', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa~bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb~CalpicoMessage~Sentinel_99999999999999999999999999999999');
  imgBtn.textContent = 'synthetic guarded Wake payload';
  imgWrap.append(imgBtn);
  body.append(loading, imgWrap);
  asst.append(replyBtn, body);
  list.append(asst);
  return true;
};
window.__fixtureSetDraftAndCover = text => {
  edit.textContent = text;
  const cover = document.createElement('div');
  cover.id = 'fixture-cover';
  const r = edit.getBoundingClientRect();
  cover.style.position = 'fixed';
  cover.style.left = r.left + 'px';
  cover.style.top = r.top + 'px';
  cover.style.width = r.width + 'px';
  cover.style.height = r.height + 'px';
  cover.style.zIndex = '500';
  document.body.append(cover);
  return true;
};
window.__fixtureClearDraftAndCover = () => {
  document.getElementById('fixture-cover')?.remove();
  edit.textContent = '';
  return true;
};
window.__fixtureReplaceSend = (left, top) => {
  const prev = send;
  const next = document.createElement('button');
  next.type = 'button';
  next.setAttribute('data-testid', 'send-button');
  next.textContent = 'Send';
  next.disabled = !edit.textContent;
  next.style.marginLeft = left + 'px';
  next.style.marginTop = top + 'px';
  prev.replaceWith(next);
  send = next;
  bindSend(next);
  const r = next.getBoundingClientRect();
  return [r.left + r.width / 2, r.top + r.height / 2];
};
window.__fixtureMoveSend = (left, top) => {
  send.style.marginLeft = left + 'px';
  send.style.marginTop = top + 'px';
  const r = send.getBoundingClientRect();
  return [r.left + r.width / 2, r.top + r.height / 2];
};
owner('__OWNER_REF__', '__OWNER_TEXT__');
bindSend(send);
edit.addEventListener('input', () => {send.disabled = !edit.textContent;});
</script>
""".replace("__OWNER_REF__", OWNER_REF).replace("__PRIOR_ASST_REF__", PRIOR_ASST_REF).replace("__OWNER_TEXT__", OWNER_TEXT).replace("__NEW_REF__", NEW_REF).encode("ascii")


class FixtureStop(Exception):
    pass


def require(ok, code):
    if not ok:
        raise FixtureStop(code)


def ensure_no_existing_listener():
    # Do not connect to whichever browser owns 9444. An existing listener simply blocks this test.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            s.bind(("127.0.0.1", 9444))
        except OSError:
            raise FixtureStop("FIXTURE_PORT_ALREADY_OWNED") from None


class FixtureCDP:
    """Fixture-only raw setup for a process we launched, never used by Supervisor."""
    def __init__(self, ws):
        self.ws = ws
        self.next_id = 1
        self.paused = None
        self.fixture_count = 0
        self.fulfill_id = None

    async def call(self, method, params=None, *, session=None):
        current = self.next_id
        self.next_id += 1
        msg = {"id": current, "method": method, "params": params or {}}
        if session is not None:
            msg["sessionId"] = session
        async with asyncio.timeout(5):
            await self.ws.send(json.dumps(msg))
            for _ in range(48):
                frame = await self.ws.recv()
                row = json.loads(frame)
                if row.get("method") == "Fetch.requestPaused":
                    require(row["sessionId"] == session and self.paused is None, "FIXTURE_INTERCEPT_UNBOUND")
                    request = row["params"]
                    require(request["request"]["url"] == FIXTURE_URL and request["resourceType"] == "Document",
                            "FIXTURE_NONLOCAL_REQUEST")
                    self.paused = request["requestId"]
                    await self.ws.send(json.dumps({
                        "id": self.next_id, "method": "Fetch.fulfillRequest", "sessionId": session,
                        "params": {"requestId": self.paused, "responseCode": 200,
                                   "responseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                                   "body": base64.b64encode(FIXTURE_HTML).decode("ascii")},
                    }))
                    self.fulfill_id = self.next_id
                    self.next_id += 1
                    self.fixture_count += 1
                    continue
                if "id" not in row or row["id"] == self.fulfill_id:
                    require("error" not in row, "FIXTURE_INTERCEPT_FAILED")
                    continue
                require(row.get("id") == current and row.get("sessionId") == session
                        and "error" not in row and type(row.get("result")) is dict, "FIXTURE_PROTOCOL_UNVERIFIED")
                return row["result"]
        raise FixtureStop("FIXTURE_PROTOCOL_EVENT_LIMIT")


async def prepare(connector, ws_url, check_owner):
    check_owner()
    async with connector(ws_url, proxy=None, open_timeout=3, close_timeout=1,
                         max_size=65536, compression=None) as ws:
        fixture = FixtureCDP(ws)
        before = await fixture.call("Target.getTargets")
        require(all(info.get("url") in ("about:blank", "") for info in before["targetInfos"]
                    if info.get("type") == "page"), "FIXTURE_PROFILE_NOT_EMPTY")
        other = await fixture.call("Target.createTarget", {"url": "about:blank", "background": True})
        target = await fixture.call("Target.createTarget", {"url": "about:blank", "background": True})
        require(other["targetId"] != target["targetId"], "FIXTURE_TARGETS_NOT_DISTINCT")
        owned = await fixture.call("Target.attachToTarget", {"targetId": target["targetId"], "flatten": True})
        session = owned["sessionId"]
        await fixture.call("Fetch.enable", {"patterns": [{"urlPattern": FIXTURE_URL,
              "resourceType": "Document", "requestStage": "Request"}]}, session=session)
        nav = await fixture.call("Page.navigate", {"url": FIXTURE_URL}, session=session)
        require(not nav.get("errorText") and fixture.fixture_count == 1, "FIXTURE_NAVIGATION_UNVERIFIED")
        deadline = monotonic() + 5
        while monotonic() < deadline:
            info = (await fixture.call("Target.getTargetInfo", {"targetId": target["targetId"]}))["targetInfo"]
            if info.get("url") == FIXTURE_URL:
                break
            await asyncio.sleep(.02)
        else:
            raise FixtureStop("FIXTURE_DOCUMENT_UNAVAILABLE")
        await fixture.call("Target.detachFromTarget", {"sessionId": session})
        unrelated = (await fixture.call("Target.getTargetInfo", {"targetId": other["targetId"]}))["targetInfo"]
        require(unrelated["url"] == "about:blank" and info["browserContextId"] == unrelated["browserContextId"],
                "FIXTURE_UNRELATED_TARGET_UNVERIFIED")
        return target["targetId"], info["browserContextId"], other["targetId"]


async def intercept_one_fixture(ws, target_id, ready):
    """Separate test-only CDP session intercepts the exact newly owned target."""
    fixture = FixtureCDP(ws)
    result = await fixture.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})
    session = result["sessionId"]
    await fixture.call("Fetch.enable", {"patterns": [{"urlPattern": FIXTURE_URL,
                      "resourceType": "Document", "requestStage": "Request"}]}, session=session)
    ready.set()
    async with asyncio.timeout(8):
        for _ in range(32):
            event = json.loads(await ws.recv())
            if event.get("method") != "Fetch.requestPaused":
                require("id" not in event, "FIXTURE_INTERCEPT_UNEXPECTED_REPLY")
                continue
            require(event.get("sessionId") == session, "FIXTURE_INTERCEPT_UNBOUND")
            params = event["params"]
            require(params["request"]["url"] == FIXTURE_URL and params["resourceType"] == "Document",
                    "FIXTURE_NONLOCAL_REQUEST")
            await fixture.call("Fetch.fulfillRequest", {
                "requestId": params["requestId"], "responseCode": 200,
                "responseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "body": base64.b64encode(FIXTURE_HTML).decode("ascii"),
            }, session=session)
            return
    raise FixtureStop("FIXTURE_INTERCEPT_EVENT_LIMIT")


async def _fixture_eval(connector, ws_url, target_id, expression):
    async with connector(ws_url, proxy=None, open_timeout=3, close_timeout=1,
                         max_size=65536, compression=None) as socket:
        fixture = FixtureCDP(socket)
        session = (await fixture.call("Target.attachToTarget", {"targetId": target_id, "flatten": True}))["sessionId"]
        try:
            reply = await fixture.call("Runtime.evaluate", {
                "expression": expression, "returnByValue": True, "timeout": 1000,
            }, session=session)
            require("exceptionDetails" not in reply and "value" in reply.get("result", {}),
                    "FIXTURE_DOM_MUTATION_UNVERIFIED")
            return reply["result"]["value"]
        finally:
            await fixture.call("Target.detachFromTarget", {"sessionId": session})


async def _effect_case(connector, ws_url, generation, check_owner, room, *, mode):
    owned = []
    state = {"opening": True, "staging": False, "sending": False, "terminal": False}
    expected = (OWNER_REF,)
    async with open_native_dot_driver(
            generation=generation, revalidate=check_owner, url=FIXTURE_URL,
            target_sha256=FIXTURE_DIGEST, message=MESSAGE,
            payload_sha256=hashlib.sha256(MESSAGE.encode("ascii")).hexdigest(),
            opening=lambda: state["opening"],
            staging=lambda doc, refs: state["staging"] and (doc, refs) == state.get("binding"),
            sending=lambda doc, refs: state["sending"] and (doc, refs) == state.get("binding"),
            cleanup=lambda doc: state["terminal"] and doc == state.get("binding", (None,))[0],
            room_scope=room, revalidate_room=lambda: room) as driver:
        blank = await driver.create_owned_blank(owned.append)
        require(len(owned) == 1 and owned[0].target_id == blank.target_id, "FIXTURE_OWNED_BLANK_UNVERIFIED")
        async with connector(ws_url, proxy=None, open_timeout=3, close_timeout=1,
                             max_size=65536, compression=None) as ws:
            ready = asyncio.Event()
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(intercept_one_fixture(ws, blank.target_id, ready))
                async with asyncio.timeout(5):
                    await ready.wait()
                document = await driver.navigate_owned_dot(blank)
        if mode in ("postpress_same_node_stop", "postpress_room_marker_drift"):
            require(await driver.snapshot_refs(document) == expected, "FIXTURE_POSTPRESS_SNAPSHOT_FAILED")
            state.update(staging=True, binding=(document.document, expected))
            require(await driver.insert(document, expected) in (
                    "DOT_INSERT_STAGED_EXACT", "DOT_INSERT_STAGED_EXACT_REFOCUSED"), "FIXTURE_POSTPRESS_INSERT_FAILED")
            button = await driver.await_native_button(document, expected)
            require(button is not None, "FIXTURE_POSTPRESS_BUTTON_FAILED")
            state["sending"] = True
            hit = await driver.revalidate_hit(document, button, expected)
            require(hit is not None, "FIXTURE_POSTPRESS_HIT_FAILED")
            mutation = "stop" if mode == "postpress_same_node_stop" else "account_marker"
            armed = await _fixture_eval(
                connector, ws_url, blank.target_id, f"window.__fixtureMutateOnMousedown = {json.dumps(mutation)}; true")
            require(armed is True, "FIXTURE_POSTPRESS_ARM_FAILED")
            try:
                await driver.click_once(document, hit)
            except native.ExactTargetError as exc:
                require(str(exc) == "CDP_DOT_RELEASE_UNVERIFIED", "FIXTURE_POSTPRESS_WRONG_ERROR")
            else:
                raise FixtureStop("FIXTURE_POSTPRESS_RELEASE_WAS_NOT_BLOCKED")
            counts = await _fixture_eval(
                connector, ws_url, blank.target_id, "[window.__fixtureClicks, window.__fixtureStaleClicks]")
            require(counts == [0, 0], "FIXTURE_POSTPRESS_CLICK_SHOULD_NOT_FIRE")
            return
        if mode == "decorated_below_fold":
            mounted = await _fixture_eval(connector, ws_url, blank.target_id, "window.__fixtureMountAssistantDecorations(true)")
            require(mounted is True, "FIXTURE_DECORATION_MOUNT_FAILED")
            covered = await _fixture_eval(connector, ws_url, blank.target_id, "window.__fixtureSetDraftAndCover('stale automation draft')")
            require(covered is True, "FIXTURE_DRAFT_COVER_FAILED")
            require(await driver.snapshot_refs(document, surface_details=True) == "DRAFT_PRESENT",
                    "FIXTURE_STALE_DRAFT_NOT_CLASSIFIED")
            cleared = await _fixture_eval(connector, ws_url, blank.target_id, "window.__fixtureClearDraftAndCover()")
            require(cleared is True, "FIXTURE_DRAFT_CLEAR_FAILED")
            require(await driver.snapshot_refs(document, surface_details=True) == expected,
                    "FIXTURE_DECORATED_SNAPSHOT_FAILED")
            state.update(staging=True, binding=(document.document, expected))
            require(await driver.insert(document, expected) in (
                    "DOT_INSERT_STAGED_EXACT", "DOT_INSERT_STAGED_EXACT_REFOCUSED"), "FIXTURE_DECORATED_INSERT_FAILED")
            button = await driver.await_native_button(document, expected)
            require(button is not None, "FIXTURE_DECORATED_BUTTON_FAILED")
            state["sending"] = True
            hit = await driver.revalidate_hit(document, button, expected)
            require(hit is not None, "FIXTURE_DECORATED_HIT_FAILED")
            await driver.click_once(document, hit)
            require(await driver.prove_user(document, expected) == NEW_REF
                    and await driver.prove_user(document, expected) == NEW_REF, "FIXTURE_DECORATED_USER_PROOF_FAILED")
            counts = await _fixture_eval(
                connector, ws_url, blank.target_id, "[window.__fixtureClicks, window.__fixtureStaleClicks]")
            require(counts == [1, 0], "FIXTURE_DECORATED_SINGLE_SEND_FAILED")
            state["terminal"] = True
            steps = []
            closed = await driver.close_if_exact_owned(document, allow_blank=False, require_no_draft=True, note_step=steps.append)
            require(closed == "CLOSED" and steps == ["T13_CLOSE_CALL", "T14_CLOSE_ACK", "T15_TARGET_ABSENT", "T16_SURVIVOR_OBSERVED"],
                    "FIXTURE_DECORATED_CLOSE_FAILED")
            return
        require(await driver.snapshot_refs(document) == expected, "FIXTURE_EFFECT_SNAPSHOT_FAILED")
        state.update(staging=True, binding=(document.document, expected))
        require(await driver.insert(document, expected) in (
                "DOT_INSERT_STAGED_EXACT", "DOT_INSERT_STAGED_EXACT_REFOCUSED"), "FIXTURE_EFFECT_INSERT_FAILED")
        button = await driver.await_native_button(document, expected)
        require(button is not None, "FIXTURE_EFFECT_BUTTON_FAILED")
        state["sending"] = True
        if mode == "replace_then_move":
            replaced = await _fixture_eval(connector, ws_url, blank.target_id, "window.__fixtureReplaceSend(64, 28)")
            require(type(replaced) is list and len(replaced) == 2, "FIXTURE_EFFECT_REPLACE_FAILED")
            hit = await driver.revalidate_hit(document, button, expected)
            require(hit is not None and hit.button.object_id != button.object_id,
                    "FIXTURE_EFFECT_ACTIONABILITY_FAILED")
            moved = await _fixture_eval(connector, ws_url, blank.target_id, "window.__fixtureMoveSend(144, 56)")
            require(type(moved) is list and len(moved) == 2
                    and abs(moved[0] - hit.x) > 10 and abs(moved[1] - hit.y) > 10,
                    "FIXTURE_EFFECT_MOVE_FAILED")
        elif mode == "replace_prepress":
            hit = await driver.revalidate_hit(document, button, expected)
            require(hit is not None, "FIXTURE_EFFECT_ACTIONABILITY_FAILED")
            replaced = await _fixture_eval(connector, ws_url, blank.target_id, "window.__fixtureReplaceSend(120, 44)")
            require(type(replaced) is list and len(replaced) == 2
                    and abs(replaced[0] - hit.x) > 10 and abs(replaced[1] - hit.y) > 10,
                    "FIXTURE_EFFECT_PREPRESS_REPLACE_FAILED")
        else:
            raise FixtureStop("FIXTURE_EFFECT_MODE_INVALID")
        await driver.click_once(document, hit)
        require(await driver.prove_user(document, expected) == NEW_REF
                and await driver.prove_user(document, expected) == NEW_REF, "FIXTURE_EFFECT_USER_PROOF_FAILED")
        counts = await _fixture_eval(
            connector, ws_url, blank.target_id, "[window.__fixtureClicks, window.__fixtureStaleClicks]")
        require(counts == [1, 0], "FIXTURE_EFFECT_SINGLE_SEND_COUNT_FAILED")
        try:
            await driver.click_once(document, hit)
        except native.ExactTargetError:
            pass
        else:
            raise FixtureStop("FIXTURE_EFFECT_REPEAT_WAS_NOT_REFUSED")
        # Synthetic terminal callback exercises only the owned-tab close and
        # readback. It is explicitly not a product/Brain acceptance receipt.
        state["terminal"] = True
        steps = []
        closed = await driver.close_if_exact_owned(document, allow_blank=False, require_no_draft=True, note_step=steps.append)
        require(closed == "CLOSED" and steps == ["T13_CLOSE_CALL", "T14_CLOSE_ACK", "T15_TARGET_ABSENT", "T16_SURVIVOR_OBSERVED"],
                "FIXTURE_EXACT_CLOSE_PROOF_FAILED")


async def effect_proof(connector, ws_url, generation, check_owner, room):
    await _effect_case(connector, ws_url, generation, check_owner, room, mode="replace_then_move")
    print("EXACT_TARGET_SYNTHETIC_TRUSTED_INPUT_PASS")
    print("EXACT_TARGET_SYNTHETIC_CLOSE_PASS")
    await _effect_case(connector, ws_url, generation, check_owner, room, mode="replace_prepress")
    print("EXACT_TARGET_SYNTHETIC_PREPRESS_REPLACE_PASS")
    await _effect_case(connector, ws_url, generation, check_owner, room, mode="decorated_below_fold")
    print("EXACT_TARGET_SYNTHETIC_DECORATED_BELOW_FOLD_PASS")
    await _effect_case(connector, ws_url, generation, check_owner, room, mode="postpress_same_node_stop")
    print("EXACT_TARGET_SYNTHETIC_POSTPRESS_SAME_NODE_STOP_PASS")
    await _effect_case(connector, ws_url, generation, check_owner, room, mode="postpress_room_marker_drift")
    print("EXACT_TARGET_SYNTHETIC_POSTPRESS_ROOM_MARKER_DRIFT_PASS")


async def readiness_negative_proof(connector, ws_url, target, clock, exact, reads, room):
    """Only in the disposable fixture: tamper page-realm reads and replace its document."""
    async with connector(ws_url, proxy=None, open_timeout=3, close_timeout=1,
                         max_size=65536, compression=None) as socket:
        control = FixtureCDP(socket)
        owned = await control.call("Target.attachToTarget", {"targetId": target, "flatten": True})
        session = owned["sessionId"]

        async def top():
            tree = await control.call("Page.getFrameTree", {}, session=session)
            frame = tree["frameTree"]["frame"]
            require("parentId" not in frame and frame["url"] == FIXTURE_URL,
                    "FIXTURE_NEGATIVE_TOP_FRAME_UNVERIFIED")
            return frame["id"], frame["loaderId"]

        old_frame, old_loader = await top()
        # Test-only static sabotage in the default realm. No real DOM/login/site.
        marker = "FIXTURE_PAGE_REALM_QUERY_POISON"
        poison = await control.call("Runtime.evaluate", {
            "expression": """(() => { Document.prototype.querySelectorAll = function () {
                throw new Error('FIXTURE_PAGE_REALM_QUERY_POISON');
            }; return true; })()""",
            "returnByValue": True, "timeout": 1000,
        }, session=session)
        require(poison.get("result", {}).get("value") is True and "exceptionDetails" not in poison,
                "FIXTURE_NEGATIVE_PAGE_POISON_UNVERIFIED")
        probe_args = {
            **dot._ARGS, "url": FIXTURE_URL, "documentClock": clock, "project": False,
            "dotTarget": True, "nativeProjectSend": True, "text": MESSAGE,
            "snapshotRefs": True, "priorRefs": [],
        }
        page_program = _dot_read_parameters("snapshot_refs", probe_args)
        page_probe = await control.call("Runtime.evaluate", page_program, session=session)
        detail = page_probe.get("exceptionDetails", {}).get("exception", {}).get("description", "")
        require(marker in detail, "FIXTURE_NEGATIVE_PAGE_REALM_DID_NOT_FAIL")
        require(await reads.snapshot_refs(MESSAGE) == (OWNER_REF,)
                and await reads.prove_room(room, lambda: room), "FIXTURE_ISOLATED_WORLD_POISON_LEAK")
        print("EXACT_TARGET_SYNTHETIC_PAGE_REALM_ISOLATION_PASS")

        await control.call("Fetch.enable", {"patterns": [{"urlPattern": FIXTURE_URL,
             "resourceType": "Document", "requestStage": "Request"}]}, session=session)
        # The disposable tab itself reloads the exact same URL. Local test code
        # fulfills the static fixture body, never performs an outside request.
        await control.call("Page.reload", {"ignoreCache": True}, session=session)
        deadline = monotonic() + 5
        current_frame, current_loader = old_frame, old_loader
        while monotonic() < deadline:
            current_frame, current_loader = await top()
            if current_loader != old_loader and control.fixture_count == 1:
                break
            await asyncio.sleep(.02)
        require(current_frame == old_frame and current_loader != old_loader and control.fixture_count == 1,
                "FIXTURE_NEGATIVE_SAME_URL_LOADER_DRIFT_NOT_PROVEN")
        require(await exact.verified_identity() == reads._identity,
                "FIXTURE_NEGATIVE_RELOAD_CHANGED_TARGET_IDENTITY")

        try:
            await exact._read_dot_probe("snapshot_refs", probe_args)
        except native.ExactTargetError as exc:
            require(str(exc) == "CDP_TOP_DOCUMENT_UNVERIFIED", "FIXTURE_WRONG_LOADER_DRIFT_CLASS")
        else:
            raise FixtureStop("FIXTURE_STALE_READ_WORLD_WAS_REUSED")
        try:
            await reads.snapshot_refs(MESSAGE)
        except ValueError as exc:
            require(str(exc) == "TARGET_PAGE_CHANGED", "FIXTURE_WRONG_DOCUMENT_DRIFT_CLASS")
        else:
            raise FixtureStop("FIXTURE_STALE_ADAPTER_DOCUMENT_WAS_REUSED")
        await control.call("Target.detachFromTarget", {"sessionId": session})
        print("EXACT_TARGET_SYNTHETIC_SAME_URL_LOADER_DRIFT_PASS")


_TYPED_REQUEST = "a"*64
_TYPED_RESERVATION = "b"*64
_TYPED_REPLY = "Sentinel_" + "8"*32
_TYPED_INTERVENING = "Sentinel_" + "9"*32
_TYPED_CORRELATION = "fixture:typed-original"
_TYPED_SOURCE = {
    "source_key": "src1", "url": "https://example.invalid/synthetic-report",
    "publisher": "Fixture Publisher", "retrieved_at": "2026-12-15T10:00:00Z",
    "published_at": "2026-12-10T00:00:00Z", "excerpt": "Synthetic report never fetched.",
    "metric": "search_interest", "metric_kind": "RELATIVE_INDEX", "unit": "index_0_100",
    "denominator": None, "query_context": "synthetic 30d", "geo": "US",
    "locale": "en-US", "timezone": "UTC", "baseline_id": None, "normalization_id": None,
    "query_batch": None, "relative_scale": [0, 100], "window_kind": "INTERVAL",
}

_TYPED_ROWS = """(args) => {
 const list = document.querySelector('.message-list');
 if (!list || list.children.length < 1) return false;
 while (list.children.length > 1) list.lastElementChild.remove();
 function add(ref, text, isUser, direct, withDecorations = false) {
   const id = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa~bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb~CalpicoMessage~' + ref;
   const row = document.createElement('article'); row.className = isUser ? 'message-row self' : 'message-row';
   row.setAttribute('data-message-id', id);
   const body = document.createElement('div'); body.className = 'message-body';
   body.setAttribute('data-message-id', id);
   const value = document.createElement('div'); value.className = 'message-text';
   if (isUser) {
     value.setAttribute('data-dot-selectable-message','true'); value.textContent = text;
   } else {
     row.setAttribute('data-dot-message','true');
     row.setAttribute('data-message-author-role','assistant');
     row.setAttribute('data-final','true');
     if (direct) row.setAttribute('data-reply-to-message-id',args.user);
     const pre = document.createElement('pre'); const code = document.createElement('code');
     code.className='language-json'; code.textContent=text; pre.append(code); value.append(pre);
   }
   body.append(value);
   if (withDecorations) {
     const replyBtn = document.createElement('button');
     replyBtn.type = 'button';
     replyBtn.className = 'reply-reference reply-chain-reference';
     replyBtn.setAttribute('data-message-id', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa~bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb~CalpicoMessage~' + args.owner);
     replyBtn.textContent = 'reply';
     const attachList = document.createElement('div');
     attachList.className = 'attachment-list';
     const surface = document.createElement('div');
     surface.className = 'message-surface';
     const imgBtn = document.createElement('button');
     imgBtn.type = 'button';
     imgBtn.className = 'attachment-image-card attachment-image-trigger';
     imgBtn.setAttribute('data-message-id', id);
     imgBtn.setAttribute('data-attachment-id', '11111111-2222-3333-4444-555555555555');
     imgBtn.setAttribute('data-action', 'open-image');
     imgBtn.setAttribute('data-message-image', 'original');
     imgBtn.textContent = 'image';
     surface.append(imgBtn);
     attachList.append(surface);
     body.append(attachList);
     row.append(replyBtn);
   }
   row.append(body); list.append(row);
 }
 if (args.priorAsst && !args.reorderPriorAsst) add(args.priorAsst, args.raw, false, false, true);
 add(args.user,args.message,true,false);
 if (args.reorderPriorAsst) add(args.priorAsst, args.raw, false, false, true);
 if (args.intervening) add(args.intervening,'synthetic unrelated user',true,false);
 if (!args.reorderPriorAsst) add(args.reply,args.raw,false,!args.intervening);
 return true;
}"""


def _typed_fixture(route):
    identity = {"request_sha256": _TYPED_REQUEST, "reservation_id": _TYPED_RESERVATION}
    if route == "A10":
        payload = {"schema_version": "A10ResearchResult.v1", **identity,
                   "outcome": "NO_SUITABLE_OPPORTUNITY", "sources": [_TYPED_SOURCE],
                   "candidates": [], "selected_candidate_key": None,
                   "limitations": ["Synthetic observation only."]}
        raw = json.dumps(payload, separators=(",", ":"))
        return "synthetic exact A10 task", raw, lambda value: dot.parse_a10_research_assistant_response(
            value, expected_request_sha256=_TYPED_REQUEST, expected_reservation_id=_TYPED_RESERVATION)
    expected = dot.A03BrainDotReturn(_TYPED_REQUEST, _TYPED_RESERVATION, _TYPED_CORRELATION)
    payload = {"schema_version": "A03CreativeBrainResult.v1", **identity,
               "correlation_id": expected.correlation_id, "outcome": "STOP",
               "r2": {"reason": "Synthetic only"}, "r3": None, "skills_applied": []}
    # The existing A03 parser must retain whitespace in fenced native code bytes.
    raw = "  " + json.dumps(payload, separators=(",", ":")) + "\n"
    return expected.manifest() + "\nSynthetic fixture only.", raw, lambda value: dot._parse_a03_brain_dot_envelope(
        value, expected)


async def typed_original_proof(connector, ws_url, target, context, generation, check_owner, room):
    require(FIXTURE_URL.endswith("~" + "2"*32), "FIXTURE_TYPED_ROUTE_UNVERIFIED")
    async with native.open_exact_target(target_id=target, browser_context_id=context, expected_url=FIXTURE_URL,
                                         generation=generation, revalidate=check_owner) as exact:
        clock = await exact.read_document_clock()
        frame, loader = await exact._top_frame()
        expected = OwnedDotDocument(context, target,
            hashlib.sha256(f"{context}:{target}:{clock.hex()}".encode("ascii")).hexdigest(), frame, loader)
    async with connector(ws_url, proxy=None, open_timeout=3, close_timeout=1,
                         max_size=65536, compression=None) as socket:
        fixture = FixtureCDP(socket)
        session = (await fixture.call("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
        # Snapshot live priorRefs with a canonical prior assistant + persistent legitimate decorations.
        mounted_prior = await fixture.call("Runtime.evaluate", {
            "expression": "window.__fixtureMountCanonicalPriorAssistantWithDecorations()",
            "returnByValue": True, "timeout": 1000,
        }, session=session)
        require(mounted_prior.get("result", {}).get("value") is True and "exceptionDetails" not in mounted_prior,
                "FIXTURE_TYPED_PRIOR_ASST_MOUNT_FAILED")
        async with native.open_exact_target(target_id=target, browser_context_id=context, expected_url=FIXTURE_URL,
                                             generation=generation, revalidate=check_owner) as exact_snap:
            reads_snap = ExactDotReads(exact_snap, context_id=context, target_id=target, url=FIXTURE_URL,
                                       expected_dot_sha256=FIXTURE_DIGEST, document=expected.document,
                                       revalidate=check_owner)
            prior_refs = await reads_snap.snapshot_refs(MESSAGE)
            require(prior_refs == tuple(sorted((OWNER_REF, PRIOR_ASST_REF))),
                    "FIXTURE_TYPED_PRIOR_SNAPSHOT_UNION_FAILED")
        for route in ("A10", "A03"):
            message, raw, parse = _typed_fixture(route)
            for mode in ("valid", "intervening", "tampered_binding", "reordered_prior_assistant"):
                rendered = raw if mode != "tampered_binding" else raw.replace(_TYPED_RESERVATION, "c"*64, 1)
                args = {"owner": OWNER_REF, "priorAsst": PRIOR_ASST_REF,
                        "reorderPriorAsst": mode == "reordered_prior_assistant",
                        "user": NEW_REF, "reply": _TYPED_REPLY, "message": message, "raw": rendered,
                        "intervening": _TYPED_INTERVENING if mode == "intervening" else None}
                reply = await fixture.call("Runtime.evaluate", {
                    "expression": "(" + _TYPED_ROWS + ")(" + json.dumps(args, ensure_ascii=True) + ")",
                    "returnByValue": True, "timeout": 1000,
                }, session=session)
                require(reply.get("result", {}).get("value") is True and "exceptionDetails" not in reply,
                        "FIXTURE_TYPED_ROWS_NOT_CREATED")

                async def read_callback(doc, user_ref, sample):
                    require(doc == expected and user_ref == NEW_REF, "FIXTURE_TYPED_ORIGINAL_CHANGED")
                    kwargs = {"user_ref": user_ref, "request_sha": _TYPED_REQUEST,
                              "reservation_id": _TYPED_RESERVATION}
                    if route == "A03":
                        kwargs["a03_max"] = dot._A03_BRAIN_DOT_MAX_BYTES
                    first = await sample(doc, **kwargs)
                    await asyncio.sleep(.12)
                    second = await sample(doc, **kwargs)
                    require(first == second and type(first) is dict and first.get("userRef") == NEW_REF,
                            "FIXTURE_TYPED_SAMPLE_UNSTABLE")
                    if mode == "intervening":
                        require(first.get("status") == "INTERVENING_USER_TURN" and "text" not in first,
                                "FIXTURE_TYPED_INTERVENING_ACCEPTED")
                        return None
                    if mode == "reordered_prior_assistant":
                        require(first.get("status") == "HISTORY_REORDERED" and "text" not in first,
                                "FIXTURE_TYPED_REORDERED_ASSISTANT_ACCEPTED")
                        return None
                    require(first.get("status") == "COMPLETE" and first.get("assistantRef") == _TYPED_REPLY
                            and first.get("directReply") is True and first.get("replyToRef") == NEW_REF
                            and first.get("authorEvidence") == "DOT_MESSAGE_MARKED",
                            "FIXTURE_TYPED_ORIGINAL_ASSOCIATION_UNVERIFIED")
                    require(first.get("text") == rendered, "FIXTURE_TYPED_DOM_BYTES_CHANGED")
                    try:
                        parsed, observed, digest = parse(first["text"])
                    except ValueError:
                        require(mode == "tampered_binding", "FIXTURE_TYPED_VALID_PARSER_REJECTED")
                        return None
                    require(mode == "valid" and observed == raw.encode("utf-8")
                            and digest == hashlib.sha256(observed).hexdigest()
                            and parsed["request_sha256"] == _TYPED_REQUEST
                            and parsed["reservation_id"] == _TYPED_RESERVATION,
                            "FIXTURE_TYPED_TAMPER_ACCEPTED_OR_BYTES_CHANGED")
                    return digest

                async with open_original_dot_readback(
                        generation=generation, revalidate=check_owner, expected=expected, prior_refs=prior_refs,
                        url=FIXTURE_URL, target_sha256=FIXTURE_DIGEST, message=message,
                        payload_sha256=hashlib.sha256(message.encode("ascii")).hexdigest(),
                        room_scope=room, revalidate_room=lambda: room,
                        read_a10=read_callback if route == "A10" else None,
                        read_a03=read_callback if route == "A03" else None,
                ) as (readback, pinned):
                    routine = readback.read_original_a10 if route == "A10" else readback.read_original_a03
                    out = await routine(pinned, NEW_REF)
                    require((out is not None) == (mode == "valid"), "FIXTURE_TYPED_RECEIPT_CLASS_MISMATCH")
            print(f"EXACT_TARGET_SYNTHETIC_{route}_TYPED_ORIGINAL_PASS")
        await fixture.call("Target.detachFromTarget", {"sessionId": session})


async def proof(binary, include_effect=False, include_typed=False):
    require(os.environ.get("AI_COMMERCE_DISPOSABLE_CDP_FIXTURE") == "1", "DISPOSABLE_FIXTURE_REQUIRED")
    require(binary.is_absolute() and binary.is_file() and not binary.is_symlink(), "FIXTURE_CHROMIUM_REQUIRED")
    connector = native._approved_connect()
    ensure_no_existing_listener()
    with tempfile.TemporaryDirectory(prefix="wakehub-disposable-") as profile:
        process = await asyncio.create_subprocess_exec(
            str(binary), "--headless=new", "--remote-debugging-port=9444",
            "--remote-debugging-address=127.0.0.1", "--user-data-dir=" + profile,
            "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
            "--disable-component-update", "--disable-default-apps", "--disable-sync",
            "--disk-cache-dir=" + profile, "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            "about:blank", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, limit=65536, env=dict(os.environ, XDG_CACHE_HOME=profile),
        )
        try:
            ws_url = None
            async with asyncio.timeout(10):
                for _ in range(100):
                    line = await process.stderr.readline()
                    if not line:
                        break
                    prefix = b"DevTools listening on "
                    if line.lstrip().startswith(prefix):
                        ws_url = line.lstrip()[len(prefix):].strip().decode("ascii")
                        break
            require(type(ws_url) is str and native._WS_URL.fullmatch(ws_url) is not None,
                    "FIXTURE_EXACT_CHILD_ENDPOINT_UNVERIFIED")
            require(native._owned_version_url() == ws_url, "FIXTURE_PEER_MISMATCH")
            generation = hashlib.sha256((str(process.pid) + ":" + ws_url).encode("ascii")).hexdigest()

            def check_owner():
                require(process.returncode is None and native._owned_version_url() == ws_url,
                        "FIXTURE_PEER_CHANGED")
                return generation

            target, context, other = await prepare(connector, ws_url, check_owner)
            with patch.object(dot, "_OWNER_DOT_URL_SHA256", FIXTURE_DIGEST):
                room = dot.A03RoomTurnScope(dot.A03OwnerRoomAnchor(FIXTURE_DIGEST, OWNER_REF,
                    hashlib.sha256(OWNER_TEXT.encode("ascii")).hexdigest(), "5"*64), "6"*64, "7"*40)
                async with native.open_exact_target(target_id=target, browser_context_id=context,
                        expected_url=FIXTURE_URL, generation=generation, revalidate=check_owner) as exact:
                    require(await exact.verified_identity() == (context, target, FIXTURE_URL),
                            "FIXTURE_EXACT_TARGET_MISMATCH")
                    first = await exact.read_document_clock()
                    require(await exact.read_document_clock() == first and first > 0, "FIXTURE_CLOCK_UNVERIFIED")
                    doc = hashlib.sha256(f"{context}:{target}:{first.hex()}".encode("ascii")).hexdigest()
                    reads = ExactDotReads(exact, context_id=context, target_id=target, url=FIXTURE_URL,
                                          expected_dot_sha256=FIXTURE_DIGEST, document=doc, revalidate=check_owner)
                    require(await reads.snapshot_refs(MESSAGE) == (OWNER_REF,), "FIXTURE_ACTUAL_DOT_SNAPSHOT_FAILED")
                    require(await reads.prove_room(room, lambda: room), "FIXTURE_ACTUAL_OWNER_ROOM_FAILED")
                    print("EXACT_TARGET_SYNTHETIC_DOT_READ_PASS")
                    await readiness_negative_proof(connector, ws_url, target, first, exact, reads, room)
                if include_typed:
                    await typed_original_proof(connector, ws_url, target, context, generation, check_owner, room)
                if include_effect:
                    await effect_proof(connector, ws_url, generation, check_owner, room)
            async with connector(ws_url, proxy=None, open_timeout=3, close_timeout=1,
                                 max_size=65536, compression=None) as ws:
                observer = FixtureCDP(ws)
                info = (await observer.call("Target.getTargetInfo", {"targetId": other}))["targetInfo"]
                require(info["url"] == "about:blank" and info["type"] == "page",
                        "FIXTURE_UNRELATED_TARGET_CHANGED")
            print("EXACT_TARGET_SYNTHETIC_BROWSER_PASS")
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except TimeoutError:
                    if process.returncode is None:
                        process.kill()
                    await asyncio.wait_for(process.wait(), 5)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True, type=Path)
    parser.add_argument('--include-synthetic-input', action='store_true')
    parser.add_argument('--include-synthetic-typed-original', action='store_true')
    args = parser.parse_args()
    try:
        asyncio.run(proof(args.chrome, args.include_synthetic_input, args.include_synthetic_typed_original))
    except FixtureStop as exc:
        print(exc)
        return 3
    except native.ExactTargetError as exc:
        print(exc)
        return 3
    except Exception:
        import traceback; traceback.print_exc(limit=12)
        print("FIXTURE_NATIVE_PROOF_UNAVAILABLE")
        return 3
    return 0


def test_fixture_needs_explicit_disposable_capability():
    # Ordinary CI exercises the admission gate only; real browser proof is an
    # explicit opt-in invocation on a disposable, isolated host. Never scan or
    # attempt the user’s Chrome.
    with patch.dict(os.environ, {"AI_COMMERCE_DISPOSABLE_CDP_FIXTURE": "0"}):
        try:
            asyncio.run(proof(Path("fixture-never-launched")))
        except FixtureStop as exc:
            assert str(exc) == "DISPOSABLE_FIXTURE_REQUIRED"
        else:
            raise AssertionError("fixture ran without opt-in")


if __name__ == "__main__":
    raise SystemExit(main())



