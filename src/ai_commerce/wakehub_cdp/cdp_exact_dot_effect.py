"""Fixed CDP operations for one newly owned Dot target; not a dispatch route."""

from asyncio import get_running_loop, sleep, timeout_at
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import math
import re

from ..remote import cdp_doorbell as dot
from .cdp_exact_dot import ExactDotReads, _dot_read_parameters
from .cdp_exact_target import (
    ExactTargetSession, _MAX, _MAX_FIXED_DOT_REQUEST, _MAX_SNAPSHOT_WIRE, _TIMEOUT, _WS_URL, _Wire, _approved_connect, _identifier,
    _owned_version_url, _prepress_read_window, _require, open_exact_target,
)


@dataclass(frozen=True, repr=False)
class OwnedDotDocument:
    context_id: str
    target_id: str
    document: str | None
    frame_id: str | None = None
    loader_id: str | None = None


@dataclass(frozen=True, repr=False)
class _Button:
    object_id: str
    document: OwnedDotDocument


@dataclass(frozen=True, repr=False)
class _Hit:
    button: _Button
    x: float
    y: float


def _refs(prior):
    return (type(prior) is tuple and len(prior) <= 8192 and
            all(type(v) is str and dot._UI_TURN_REF.fullmatch(v) and
                not dot._LOCAL_UI_TURN_REF.fullmatch(v) for v in prior)
            and len(set(prior)) == len(prior))


_SCRIPT = {
    "insert": dot._DOT_INSERT,
    "native_ready": dot._DOT_NATIVE_READY_STATUS,
    "button": dot._DOT_NATIVE_BUTTON,
    "prove_user": dot._DOT_PROVE,
    "assistant": dot._DOT_ASSISTANT_RESEARCH,
    "blank_safe": dot._DOT_CLEANUP_BLANK_SAFE,
    "draft": dot._DOT_DRAFT_PRESENT,
}
_BUTTON_HIT = """function(args) {
    if (window !== window.top || !(CHECK)(this,args)) return null;
    const r = this.getBoundingClientRect();
    const x = r.left + r.width/2, y = r.top + r.height/2;
    if (!(r.width > 0 && r.height > 0 && x > 0 && y > 0 &&
          x < document.documentElement.clientWidth && y < document.documentElement.clientHeight)) return null;
    const topmost = document.elementFromPoint(x, y);
    return topmost && (topmost === this || this.contains(topmost)) ? [x,y] : null;
}""".replace("CHECK", dot._DOT_NATIVE_BUTTON_CURRENT)
_BUTTON_RELEASE_HIT = """function(args) {
    if (window !== window.top) return null;
    const gate = (CHECK)(this, args);
    if (!gate || gate.ok !== true) return null;
    const r = this.getBoundingClientRect();
    const x = r.left + r.width/2, y = r.top + r.height/2;
    if (!(r.width > 0 && r.height > 0 && x > 0 && y > 0 &&
          x < document.documentElement.clientWidth && y < document.documentElement.clientHeight)) return null;
    const topmost = document.elementFromPoint(x, y);
    if (!topmost || (topmost !== this && !this.contains(topmost))) return null;
    return typeof gate.anchorText === 'string' ? {point: [x, y], anchorText: gate.anchorText} : [x, y];
}""".replace("CHECK", dot._DOT_NATIVE_BUTTON_RELEASE_CURRENT)


def _encoded(value):
    result = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    _require(len(result) < _MAX_FIXED_DOT_REQUEST - 128 * 1024, "CDP_DOT_COMMAND_TOO_LARGE")
    return result


def _remote(reply):
    row = reply.get("result")
    _require(type(row) is dict and "exceptionDetails" not in reply, "CDP_DOT_PROBE_UNVERIFIED")
    return row


def _value(reply):
    row = _remote(reply)
    if row.get("type") == "object" and row.get("subtype") == "null":
        return None
    _require("value" in row and "objectId" not in row, "CDP_DOT_PROBE_UNVERIFIED")
    return row["value"]


class _ReadView:
    def __init__(self, driver, document):
        self._driver = driver
        self._document = document

    async def verified_identity(self):
        await self._driver._assert_document(self._document)
        return await self._driver._target.verified_identity()

    async def read_document_clock(self):
        return await self._driver._assert_document(self._document)

    async def _read_dot_probe(self, operation, args):
        await self._driver._assert_document(self._document)
        out = await self._driver._target._read_dot_probe(operation, args)
        await self._driver._assert_document(self._document)
        return out


class NativeDotDriver:
    """Private driver for a single interaction in protected owner custody."""

    def __init__(self, wire, *, url, target_sha256, message, payload_sha256,
                 opening, staging, sending, cleanup, revalidate_owner,
                 account_id=None, room_scope=None, revalidate_room=None,
                 read_a10=None, read_a03=None, room_note=None):
        _require(target_sha256 == dot._OWNER_DOT_URL_SHA256
                 and dot._validate_dot_target_url(url, expected_sha256=target_sha256) == target_sha256
                 and type(message) is str and message.isascii() and 0 < len(message) <= 8192
                 and sha256(message.encode("ascii")).hexdigest() == payload_sha256
                 and all(callable(fn) for fn in (opening, staging, sending, cleanup, revalidate_owner))
                 and (account_id is None or (type(account_id) is str and
                      re.fullmatch(r"[A-Za-z0-9_.:@-]{1,256}", account_id)))
                 and (room_scope is None or (account_id is None and
                      type(room_scope) is dot.A03RoomTurnScope and callable(revalidate_room))),
                 "CDP_DOT_DRIVER_INVALID")
        self._wire, self._url, self._hash, self._message = wire, url, target_sha256, message
        self._opening, self._staging, self._sending, self._cleanup = opening, staging, sending, cleanup
        self._owner, self._account, self._room, self._room_current = revalidate_owner, account_id, room_scope, revalidate_room
        self._read_a10, self._read_a03 = read_a10, read_a03
        self._room_note = room_note
        self._target = self._doc = self._frame = self._button = self._hit = self._prior = None
        self._insert_verified = False
        self._native_ready_timeout_code = None
        self._native_click_stage = None
        self._read_only = False
        self._create_started = self._nav_started = self._insert_started = self._click_started = self._close_started = False

    async def _inventory(self):
        reply = await self._wire.call("Target.getBrowserContexts", {})
        _require(reply.get("browserContextIds") == [], "EXACT_CHAT_CONTEXT_AMBIGUOUS")
        values = (await self._wire.call("Target.getTargets", {})).get("targetInfos")
        _require(type(values) is list and 0 < len(values) <= 128
                 and all(type(r) is dict and _identifier(r.get("targetId")) for r in values)
                 and len({r["targetId"] for r in values}) == len(values), "CDP_TARGET_UNVERIFIED")
        pages = {r["targetId"]: r for r in values if r.get("type") == "page"}
        cohorts = {r.get("browserContextId") for r in pages.values()}
        _require(len(cohorts) == 1 and _identifier(next(iter(cohorts))), "EXACT_CHAT_CONTEXT_AMBIGUOUS")
        return cohorts.pop(), pages, {r["targetId"] for r in values}

    async def create_owned_blank(self, remember_owned):
        _require(not self._create_started and callable(remember_owned) and self._opening() is True,
                 "CDP_DOT_OPEN_NOT_RESERVED")
        context, _, before = await self._inventory()
        _require(self._opening() is True, "CDP_DOT_OPEN_NOT_RESERVED")
        self._create_started = True
        reply = await self._wire.call("Target.createTarget", {"url": "about:blank", "background": True})
        target = reply.get("targetId")
        _require(set(reply) == {"targetId"} and _identifier(target) and target not in before,
                 "CDP_OWNED_TARGET_UNVERIFIED")
        remember_owned(OwnedDotDocument(context, target, None))
        self._target = ExactTargetSession(self._wire, target, context, "about:blank")
        await self._target._prove(session=False)
        _require(self._opening() is True, "CDP_DOT_OPEN_NOT_RESERVED")
        self._wire.attaching = target
        out = await self._wire.call("Target.attachToTarget", {"targetId": target, "flatten": True})
        session = out.get("sessionId")
        _require(set(out) == {"sessionId"} and _identifier(session)
                 and self._wire.attach_event in (None, session), "CDP_ATTACH_UNVERIFIED")
        self._wire.session, self._wire.attaching = session, None
        return await self._pin_document("about:blank")

    async def _frame_at(self, url):
        tree = (await self._wire.call("Page.getFrameTree", {}, session=True)).get("frameTree")
        frame = tree.get("frame") if type(tree) is dict else None
        _require(type(frame) is dict and "parentId" not in frame and frame.get("url") == url
                 and _identifier(frame.get("id")) and _identifier(frame.get("loaderId")),
                 "CDP_TOP_DOCUMENT_UNVERIFIED")
        return frame["id"], frame["loaderId"]

    async def _pin_document(self, url, expected_frame=None):
        context, target, current = await self._target.verified_identity()
        frame = await self._frame_at(url)
        clock = await self._target.read_document_clock()
        _require(current == url and (expected_frame is None or frame == expected_frame)
                 and await self._frame_at(url) == frame, "CDP_TOP_DOCUMENT_UNVERIFIED")
        self._frame = frame
        self._doc = OwnedDotDocument(context, target, self._commitment(context, target, clock), *frame)
        return self._doc

    @staticmethod
    def _commitment(context, target, clock):
        return sha256(f"{context}:{target}:{float(clock).hex()}".encode("ascii")).hexdigest()

    async def _assert_document(self, doc):
        _require(doc is not None and doc is self._doc, "TARGET_PAGE_CHANGED")
        context, target, url = await self._target.verified_identity()
        clock = await self._target.read_document_clock()
        _require((context, target) == (doc.context_id, doc.target_id)
                 and self._commitment(context, target, clock) == doc.document
                 and await self._frame_at(url) == self._frame, "TARGET_PAGE_CHANGED")
        return clock

    async def navigate_owned_dot(self, blank):
        _require(not self._nav_started and self._opening() is True, "CDP_DOT_OPEN_NOT_RESERVED")
        await self._assert_document(blank)
        frame, old_loader = self._frame
        _require(self._opening() is True, "CDP_DOT_OPEN_NOT_RESERVED")
        self._nav_started = True
        reply = await self._wire.call("Page.navigate", {"url": self._url, "frameId": frame}, session=True)
        loader = reply.get("loaderId")
        _require(reply.get("frameId") == frame and _identifier(loader)
                 and not reply.get("errorText") and reply.get("isDownload", False) is False,
                 "CDP_DOT_NAVIGATION_UNVERIFIED")
        self._target = ExactTargetSession(self._wire, blank.target_id, blank.context_id, self._url)
        # Page.navigate acknowledges before commit. Wait only on the one exact
        # target and top frame; Chrome can transiently report empty target URL
        # while the returned loader/top frame already committed. Never use it
        # as proof; reject other URLs/loaders and wait for exact agreement.
        loop = get_running_loop()
        async with timeout_at(loop.time() + dot._PROJECT_READY_SECONDS):
            while True:
                info = (await self._wire.call("Target.getTargetInfo", {}, session=True)).get("targetInfo")
                tree = (await self._wire.call("Page.getFrameTree", {}, session=True)).get("frameTree")
                top = tree.get("frame") if type(tree) is dict else None
                _require(type(info) is dict and info.get("type") == "page"
                         and (info.get("targetId"), info.get("browserContextId"))
                         == (blank.target_id, blank.context_id)
                         and info.get("url") in ("", "about:blank", self._url)
                         and type(top) is dict and "parentId" not in top and top.get("id") == frame
                         and (top.get("url"), top.get("loaderId")) in
                         (("about:blank", old_loader), (self._url, loader)),
                         "CDP_DOT_NAVIGATION_UNVERIFIED")
                if info.get("url") == self._url and (top["url"], top["loaderId"]) == (self._url, loader):
                    break
                await sleep(dot._PROJECT_POLL_SECONDS)
        return await self._pin_document(self._url, (frame, loader))

    def _reads(self, doc):
        return ExactDotReads(_ReadView(self, doc), context_id=doc.context_id,
                             target_id=doc.target_id, url=self._url,
                             expected_dot_sha256=self._hash, document=doc.document, revalidate=self._owner,
                             room_note=self._room_note)

    async def reprove(self, document, *, effect):
        await self._assert_document(document)
        if effect and self._room is not None and self._nav_started:
            _require(await self._reads(document).prove_room(self._room, self._room_current),
                     "A03_BRAIN_OWNER_ROOM_UNPROVEN")

    async def snapshot_refs(self, doc, *, surface_details=False):
        return await self._reads(doc).snapshot_refs(self._message, account_id=self._account,
                                                  room_scope=self._room, revalidate_room=self._room_current,
                                                  surface_details=surface_details)

    def _args(self, clock, prior):
        _require(_refs(prior), "DOT_INVENTORY_RECHECK_INVALID")
        out = {**dot._ARGS, "url": self._url, "text": self._message, "documentClock": clock,
               "project": False, "dotTarget": True, "nativeProjectSend": True, "priorRefs": list(prior)}
        if self._account is not None:
            out["account_id"] = self._account
        if self._room is not None:
            out["a03OwnerRoomMode"] = True
        return out

    async def _eval(self, key, doc, prior=(), *, extra=None, by_value=True):
        clock = await self._assert_document(doc)
        args = self._args(clock, prior)
        if extra:
            args.update(extra)
        params = {"expression": f"window === window.top ? ({_SCRIPT[key]})({_encoded(args)}) : null",
                  "returnByValue": by_value, "throwOnSideEffect": False, "timeout": 1000}
        context_id = None
        if key != "insert":
            context_id = await self._target._fixed_read_context()
            params["contextId"] = context_id
        reply = await self._wire.call("Runtime.evaluate", params, session=True, assistant_response=key == "assistant", fixed_dot=True)
        if context_id is not None:
            _require(await self._target._fixed_read_context() == context_id, "CDP_READ_WORLD_UNVERIFIED")
        await self._assert_document(doc)
        return _value(reply) if by_value else _remote(reply)

    async def insert(self, doc, prior_refs):
        _require(not self._insert_started and _refs(prior_refs)
                 and self._staging(doc.document, prior_refs) is True, "CDP_DOT_STAGE_NOT_RESERVED")
        await self.reprove(doc, effect=True)
        _require(self._staging(doc.document, prior_refs) is True, "CDP_DOT_STAGE_NOT_RESERVED")
        self._insert_started = True
        self._prior = prior_refs
        result = await self._eval("insert", doc, prior_refs)
        self._insert_verified = result in ("DOT_INSERT_STAGED_EXACT", "DOT_INSERT_STAGED_EXACT_REFOCUSED")
        return result

    async def _resolve_button(self, doc, prior_refs):
        row = await self._eval("button", doc, prior_refs, by_value=False)
        if row.get("type") == "object" and row.get("subtype") == "node":
            oid = row.get("objectId")
            _require(type(oid) is str and 0 < len(oid) <= 256, "SEND_BLOCKED")
            return _Button(oid, doc)
        _require((row.get("type"), row.get("subtype")) in (("object", "null"), ("undefined", None)),
                 "SEND_BLOCKED")
        return None

    @property
    def native_ready_timeout_code(self):
        return self._native_ready_timeout_code

    async def await_native_button(self, doc, prior_refs):
        _require(self._insert_verified and prior_refs == self._prior and self._button is None, "SEND_BLOCKED")
        loop = get_running_loop()
        deadline = loop.time() + (dot._PROJECT_SEND_READY_MS + dot._PROJECT_NATIVE_READY_GRACE_MS)/1000
        self._native_ready_timeout_code = None
        for _ in range(225):
            button = await self._resolve_button(doc, prior_refs)
            if button is not None:
                self._button = button
                return self._button
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await sleep(min(.1, remaining))
        # Do not retry readiness or act on a late READY. One bounded fixed
        # read on the already pinned document may explain the existing HOLD.
        try:
            async with timeout_at(loop.time() + _TIMEOUT):
                reason = await self._eval("native_ready", doc, prior_refs,
                                          extra={"nativeReadySurfaceDetails": True})
            if type(reason) is str and reason in dot._DOT_READY_TIMEOUT_DIAGNOSTIC_CODES:
                self._native_ready_timeout_code = reason
        except Exception:
            pass  # Unavailable diagnostic must not change the original timeout disposition.
        return None

    async def _hit_xy(self, doc, handle, prior_refs):
        clock = await self._assert_document(doc)
        context_id = await self._target._fixed_read_context()
        point = _value(await self._wire.call("Runtime.callFunctionOn", {
            "objectId": handle.object_id, "functionDeclaration": _BUTTON_HIT,
            "arguments": [{"value": self._args(clock, prior_refs)}],
            "returnByValue": True, "throwOnSideEffect": False,
        }, session=True, fixed_dot=True))
        _require(await self._target._fixed_read_context() == context_id, "CDP_READ_WORLD_UNVERIFIED")
        await self._assert_document(doc)
        if (type(point) is not list or len(point) != 2 or
                any(type(x) not in (float, int) or not math.isfinite(x) or not 0 < x < 100_000 for x in point)):
            return None
        return tuple(point)

    async def _postpress_hit_xy(self, doc, handle, prior_refs):
        clock = await self._assert_document(doc)
        context_id = await self._target._fixed_read_context()
        args = self._args(clock, prior_refs)
        if self._room is not None:
            args["ownerUserRef"] = self._room.anchor.owner_user_ref
        raw = _value(await self._wire.call("Runtime.callFunctionOn", {
            "objectId": handle.object_id, "functionDeclaration": _BUTTON_RELEASE_HIT,
            "arguments": [{"value": args}],
            "returnByValue": True, "throwOnSideEffect": False,
        }, session=True, fixed_dot=True))
        _require(await self._target._fixed_read_context() == context_id, "CDP_READ_WORLD_UNVERIFIED")
        await self._assert_document(doc)
        if self._room is not None:
            if (type(raw) is not dict or set(raw) != {"point", "anchorText"}
                    or type(raw["anchorText"]) is not str
                    or not 0 < len(raw["anchorText"]) <= 8192):
                return None
            try:
                digest = sha256(raw["anchorText"].encode("utf-8")).hexdigest()
            except UnicodeError:
                return None
            if digest != self._room.anchor.owner_body_sha256:
                return None
            point = raw["point"]
        else:
            point = raw
        if (type(point) is not list or len(point) != 2 or
                any(type(x) not in (float, int) or not math.isfinite(x) or not 0 < x < 100_000 for x in point)):
            return None
        return tuple(point)

    async def _hit_or_refresh_once(self, doc, handle, prior_refs, *, reprove_room=True):
        # _hit_xy itself proves exact target/frame/clock before and after the
        # read. Only a typed room adds an independent anchor proof here.
        if self._room is not None:
            if reprove_room:
                await self.reprove(doc, effect=True)
            else:
                await self._assert_document(doc)
                _require(self._room_current() == self._room, "A03_BRAIN_OWNER_ROOM_UNPROVEN")
        point = await self._hit_xy(doc, handle, prior_refs)
        if point is not None:
            return handle, point
        _require(self._sending(doc.document, prior_refs) is True, "SEND_BLOCKED")
        refreshed = await self._resolve_button(doc, prior_refs)
        if refreshed is None:
            return None
        # _hit_xy itself proves exact target/frame/clock before and after the
        # read. Only a typed room adds an independent anchor proof here.
        if self._room is not None:
            if reprove_room:
                await self.reprove(doc, effect=True)
            else:
                await self._assert_document(doc)
                _require(self._room_current() == self._room, "A03_BRAIN_OWNER_ROOM_UNPROVEN")
        _require(self._sending(doc.document, prior_refs) is True, "SEND_BLOCKED")
        point = await self._hit_xy(doc, refreshed, prior_refs)
        return None if point is None else (refreshed, point)

    async def revalidate_hit(self, doc, handle, prior_refs):
        _require(not self._click_started and handle is self._button and handle is not None
                 and handle.document is doc and prior_refs == self._prior
                 and self._sending(doc.document, prior_refs) is True, "SEND_BLOCKED")
        with _prepress_read_window(self._wire):
            resolved = await self._hit_or_refresh_once(doc, handle, prior_refs, reprove_room=False)
        _require(self._sending(doc.document, prior_refs) is True, "SEND_BLOCKED")
        if resolved is None:
            self._hit = None
            return None
        button, point = resolved
        self._button = button
        self._hit = _Hit(button, *point)
        return self._hit

    @property
    def native_click_stage(self):
        return self._native_click_stage

    async def click_once(self, doc, native_hit):
        _require(not self._click_started and native_hit is self._hit and native_hit is not None
                 and native_hit.button is self._button and native_hit.button.document is doc
                 and self._sending(doc.document, self._prior) is True,
                 "CDP_DOT_SEND_NOT_RESERVED")
        self._hit = None
        self._native_click_stage = "DOC_PROOF"
        await self._assert_document(doc)
        _require(self._sending(doc.document, self._prior) is True, "SEND_BLOCKED")
        # Headed background tabs after cross-origin navigation have no committed
        # compositor surface until painted, causing Blink to silently drop
        # Input.dispatchMouseEvent. A discarded 1x1 clip commits the compositor
        # frame without activating the tab or stealing user focus.
        self._native_click_stage = "PAINT"
        await self._wire.call("Page.captureScreenshot", {
            "format": "png",
            "clip": {"x": 0, "y": 0, "width": 1, "height": 1, "scale": 1},
        }, session=True)
        self._native_click_stage = "HIT_PROOF"
        with _prepress_read_window(self._wire):
            resolved = await self._hit_or_refresh_once(doc, native_hit.button, self._prior, reprove_room=True)
        _require(resolved is not None and self._sending(doc.document, self._prior) is True, "SEND_BLOCKED")
        button, point = resolved
        self._button = button
        self._click_started = True
        common = {"x": point[0], "y": point[1], "button": "left", "clickCount": 1}
        self._native_click_stage = "PRESS"
        await self._wire.call("Input.dispatchMouseEvent", {"type": "mousePressed", "buttons": 1, **common},
                              session=True)
        # No release against changed custody/document and no repeat pair even
        # when the press/release response is missing or suspect. Between press
        # and release, recheck live target/context/frame/loader/document,
        # shared composer Send semantics + staged payload + live DOM account/room
        # identity, same handle/hit/coord, and durable reservation/authority
        # without an unrelated full history scan.
        self._native_click_stage = "POSTPRESS_PROOF"
        self._owner()
        if self._room is not None:
            _require(self._room_current() == self._room, "CDP_DOT_RELEASE_UNVERIFIED")
        _require(await self._postpress_hit_xy(doc, button, self._prior) == point
                 and self._sending(doc.document, self._prior) is True, "CDP_DOT_RELEASE_UNVERIFIED")
        if self._room is not None:
            _require(self._room_current() == self._room, "CDP_DOT_RELEASE_UNVERIFIED")
        self._owner()
        self._native_click_stage = "RELEASE"
        await self._wire.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "buttons": 0, **common},
                              session=True)

    async def prove_user(self, doc, prior_refs):
        _require(prior_refs == self._prior, "PROJECT_USER_TURN_UNVERIFIED")
        await self.reprove(doc, effect=True)
        return await self._eval("prove_user", doc, prior_refs)

    async def _assistant_sample(self, doc, *, user_ref, request_sha, reservation_id, a03_max=None):
        _require(((user_ref is None and self._read_only) or
                  (type(user_ref) is str and dot._UI_TURN_REF.fullmatch(user_ref)
                   and not dot._LOCAL_UI_TURN_REF.fullmatch(user_ref)))
                 and all(type(v) is str and re.fullmatch(r"[a-f0-9]{64}", v)
                         for v in (request_sha, reservation_id)), "CDP_DOT_ASSISTANT_ID_INVALID")
        args = {"expectedRequestSha256": request_sha,
                "expectedReservationId": reservation_id,
                "assistantMaxChars": dot._A10_RESEARCH_RESPONSE_MAX_CHARS}
        if user_ref is not None:
            args["expectedUserRef"] = user_ref
        if a03_max is not None:
            _require(type(a03_max) is int and 0 < a03_max <= 131072, "CDP_DOT_ASSISTANT_ID_INVALID")
            args.update(a03BrainReturn=True, assistantMaxChars=a03_max)
        await self.reprove(doc, effect=True)
        value = await self._eval("assistant", doc, self._prior or (), extra=args)
        await self.reprove(doc, effect=True)
        return value

    async def _read_original(self, callback, code, doc, user_ref, deadline):
        _require(callable(callback), code)
        now = get_running_loop().time()
        if deadline is None:
            deadline = now + 15
        _require(type(deadline) in (float, int) and now < deadline <= now + 60, code)
        async with timeout_at(deadline):
            return await callback(doc, user_ref, self._assistant_sample)

    async def read_original_a10(self, doc, user_ref, *, deadline=None):
        return await self._read_original(self._read_a10, "A10_RESEARCH_RETURN_UNVERIFIED",
                                         doc, user_ref, deadline)

    async def read_original_a03(self, doc, user_ref, *, deadline=None):
        return await self._read_original(self._read_a03, "A03_BRAIN_RETURN_UNVERIFIED",
                                         doc, user_ref, deadline)

    async def draft_present(self, doc):
        value = await self._eval("draft", doc)
        return value if type(value) is bool else None

    async def close_if_exact_owned(self, doc, *, allow_blank, require_no_draft, note_step=None):
        _require(not self._close_started and self._cleanup(doc.document) is True, "CDP_DOT_CLOSE_UNVERIFIED")
        await self._assert_document(doc)
        _, _, url = await self._target.verified_identity()
        if url == "about:blank":
            if not allow_blank or await self._eval("blank_safe", doc) is not True:
                return "WAIT_BROWSER"
        elif require_no_draft:
            has_draft = await self._eval("draft", doc)
            if has_draft is not False:
                return "WAIT_DRAFT" if has_draft is True else "WAIT_BROWSER"
        context, pages, _ = await self._inventory()
        if (context != doc.context_id or doc.target_id not in pages or
                pages[doc.target_id].get("url") != url or len(pages) < 2):
            return "WAIT_BROWSER"
        await self._assert_document(doc)
        # Last fixed probe, immediately before the one close. Never discard a
        # draft that arrived after the inventory check.
        if url == "about:blank":
            if await self._eval("blank_safe", doc) is not True: return "WAIT_BROWSER"
        elif require_no_draft:
            if await self._eval("draft", doc) is not False: return "WAIT_DRAFT"
        _require(self._cleanup(doc.document) is True, "CDP_DOT_CLOSE_UNVERIFIED")
        self._close_started = True
        self._wire.detaching = True
        note = note_step or (lambda _: None)
        note("T13_CLOSE_CALL")
        try:
            result = await self._wire.call("Target.closeTarget", {"targetId": doc.target_id})
        except Exception:
            note("T14_CLOSE_ACK_UNKNOWN")
            return "CLOSE_UNKNOWN"
        if result.get("success") is not True:
            note("T14_CLOSE_REJECTED")
            return "CLOSE_UNKNOWN"
        note("T14_CLOSE_ACK")
        try:
            _, after, _ = await self._inventory()
        except Exception:
            note("T15_CLOSE_READBACK_FAILED")
            return "CLOSE_UNKNOWN"
        if doc.target_id in after:
            note("T15_TARGET_PRESENT")
            return "CLOSE_UNKNOWN"
        note("T15_TARGET_ABSENT")
        if not any(t in after and after[t].get("browserContextId") == doc.context_id
                   for t in pages if t != doc.target_id):
            note("T16_SURVIVOR_UNVERIFIED")
            return "CLOSE_UNKNOWN"
        note("T16_SURVIVOR_OBSERVED")
        return "CLOSED"


async def inspect_existing_dot_room(*, generation, revalidate, url, target_sha256,
                                    message, payload_sha256, account_id=None):
    """Read existing exact-room targets before a different Wake opens a tab.

    No create, navigate, insert, click, cleanup, or old reservation transition.
    A gone original target is not evidence that its Send had no effect.
    """
    denied = lambda *args: False
    frozen = dict(url=url, target_sha256=target_sha256, message=message,
                  payload_sha256=payload_sha256, account_id=account_id)
    async with open_native_dot_driver(generation=generation, revalidate=revalidate,
                                      opening=denied, staging=denied, sending=denied,
                                      cleanup=denied, **frozen) as inventory:
        async def current():
            context, pages, _ = await inventory._inventory()
            return context, tuple(sorted(t for t, row in pages.items() if row.get("url") == url))

        before = await current()
        context, targets = before
        # Use only the already-open exact target, and attach read-only in a
        # separate session. No tab activation or arbitrary page inspection.
        for target_id in targets:
            async with open_exact_target(target_id=target_id, browser_context_id=context,
                                         expected_url=url, generation=generation,
                                         revalidate=revalidate) as target:
                read = NativeDotDriver(target._wire, revalidate_owner=target._wire.check_owner,
                                       opening=denied, staging=denied, sending=denied, cleanup=denied,
                                       **frozen)
                read._target = target
                read._read_only = read._create_started = read._nav_started = True
                doc = await read._pin_document(url)
                first = await read.snapshot_refs(doc)
                if first in ("DRAFT_PRESENT", "GENERATION_ACTIVE", "OUTBOUND_ALREADY_PRESENT"):
                    return first
                second = await read.snapshot_refs(doc)
                if second in ("DRAFT_PRESENT", "GENERATION_ACTIVE", "OUTBOUND_ALREADY_PRESENT"):
                    return second
                _require(_refs(first) and first == second, "DOT_TARGET_UNVERIFIED")
        _require(await current() == before, "DOT_TARGET_UNVERIFIED")
        return "READY"


@asynccontextmanager
async def open_native_dot_driver(*, generation, revalidate, connect=None, version_url=None, **frozen):
    """Only a trusted Supervisor caller may supply native custody callbacks."""
    _require(type(generation) is str and re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{64}", generation)
             and callable(revalidate), "CDP_OWNER_GENERATION_UNVERIFIED")

    def check():
        actual = revalidate()
        _require(type(actual) is str and actual == generation, "CDP_OWNER_GENERATION_UNVERIFIED")

    check()
    connector = _approved_connect() if connect is None else connect
    endpoint = (version_url or _owned_version_url)()
    _require(type(endpoint) is str and _WS_URL.fullmatch(endpoint), "CDP_BROWSER_ENDPOINT_INVALID")
    check()
    async with connector(endpoint, proxy=None, open_timeout=_TIMEOUT, close_timeout=1,
                                    max_size=_MAX_SNAPSHOT_WIRE, max_queue=8, compression=None, ping_interval=None) as socket:
        wire = _Wire(socket, check)
        driver = NativeDotDriver(wire, revalidate_owner=check, **frozen)
        try:
            yield driver
        finally:
            if not wire.broken and wire.session and not driver._close_started:
                wire.detaching = True
                try:
                    await wire.call("Target.detachFromTarget", {"sessionId": wire.session})
                finally:
                    wire.broken = True


@asynccontextmanager
async def open_original_dot_readback(*, generation, revalidate, expected, prior_refs,
                                     connect=None, version_url=None, terminal_cleanup=None, **frozen):
    """Attach the exact original; optionally permit only terminal cleanup."""
    _require(terminal_cleanup is None or callable(terminal_cleanup), "CDP_DOT_CLOSE_UNVERIFIED")
    _require(type(expected) is OwnedDotDocument and type(expected.document) is str
             and re.fullmatch(r"[a-f0-9]{64}", expected.document) and _identifier(expected.frame_id)
             and _identifier(expected.loader_id) and _refs(prior_refs),
             "CDP_ORIGINAL_DOCUMENT_INVALID")
    denied = lambda *args: False
    async with open_exact_target(target_id=expected.target_id, browser_context_id=expected.context_id,
                                 expected_url=frozen["url"], generation=generation, revalidate=revalidate,
                                 connect=connect, version_url=version_url) as target:
        driver = NativeDotDriver(target._wire, revalidate_owner=target._wire.check_owner,
                                 opening=denied, staging=denied, sending=denied,
                                 cleanup=denied if terminal_cleanup is None else terminal_cleanup, **frozen)
        driver._target = target
        driver._create_started = driver._nav_started = True
        driver._read_only = True
        pinned = await driver._pin_document(frozen["url"])
        _require(pinned == expected, "PROJECT_POST_SEND_DOCUMENT_CHANGED")
        driver._prior = prior_refs
        try:
            yield driver, pinned
        finally:
            # An attempted close consumes this exact session. Never send a
            # redundant detach to a target already closed or of unknown effect.
            if driver._close_started:
                target._wire.broken = True
