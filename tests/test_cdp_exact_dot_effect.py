import hashlib
import unittest
from unittest.mock import patch
from ai_commerce.wakehub_cdp.cdp_exact_dot_effect import (
    NativeDotDriver, _BUTTON_HIT, _BUTTON_RELEASE_HIT, dot,
)
from ai_commerce.wakehub_cdp.cdp_exact_target import ExactTargetError

URL = "https://chatgpt.com/dots/" + "a"*64 + "~" + "b"*32
DIGEST = hashlib.sha256(URL.encode()).hexdigest()
CONTEXT, OLD, NEW, SESSION, FRAME, LOADER_A, LOADER_B = [c*32 for c in "1234567"]


class Wire:
    def __init__(self, *, flags=None):
        self.calls=[]; self.session=None; self.attaching=None; self.attach_event=None
        self.url=None; self.loader=LOADER_A; self.clock=111.0; self.flags = flags or {}
        self.broken=False; self.closed=False
        self.button_id = self.flags.get("button_id", "object-1")
        self.point = list(self.flags.get("point", [4, 5]))
        self.occluded = bool(self.flags.get("occluded"))
        self.route_valid = True
        self.draft_valid = True
        self.account_valid = True
        self.on_button_eval = None
        self.on_hit = None
        self.on_press = None

    def _dom_ready(self):
        return self.button_id is not None and self.route_valid and self.draft_valid and self.account_valid

    def row(self, target, url):
        return {"targetId":target,"browserContextId":CONTEXT,"url":url,"type":"page"}

    async def call(self, method, params, *, session=False, assistant_response=False, fixed_dot=False, snapshot_response=False):
        if session:
            assert self.session==SESSION
        self.calls.append((method,params,session))
        if method=="Target.getBrowserContexts":
            return {"browserContextIds":[] if not self.flags.get("foreign_contexts") else ["x"]}
        if method=="Target.getTargets":
            pages = [] if self.flags.get("no_survivor") and self.url else [self.row(OLD,"about:blank")]
            return {"targetInfos": pages + ([self.row(NEW,self.url)] if self.url and not self.closed else [])}
        if method=="Target.createTarget":
            assert params=={"url":"about:blank","background":True}
            self.url="about:blank"
            if self.flags.get("lost_create"): raise TimeoutError()
            return {"targetId":NEW}
        if method=="Target.getTargetInfo":
            return {"targetInfo": self.row(NEW,self.url)}
        if method=="Target.attachToTarget":
            return {"sessionId":SESSION}
        if method=="Page.getFrameTree":
            return {"frameTree":{"frame":{"id":FRAME,"loaderId":self.loader,"url":self.url}}}
        if method=="Page.createIsolatedWorld":
            assert params == {"frameId": FRAME, "worldName": "ai-commerce-exact-dot-read"}
            return {"executionContextId": 7}
        if method=="Page.navigate":
            assert params=={"url":URL,"frameId":FRAME}
            self.url=URL; self.loader=LOADER_B; self.clock=222.0
            return {"frameId":FRAME,"loaderId":LOADER_B}
        if method=="Runtime.evaluate":
            exp=params["expression"]
            if exp=="performance.timeOrigin":
                value={"type":"number","value":self.clock}
            elif dot._DOT_NATIVE_BUTTON in exp:
                if self.on_button_eval is not None:
                    self.on_button_eval(self)
                if self._dom_ready():
                    value={"type":"object","subtype":"node","objectId":self.button_id}
                else:
                    value={"type":"object","subtype":"null"}
            elif dot._DOT_NATIVE_READY_STATUS in exp:
                assert params["throwOnSideEffect"] is False and params["contextId"] == 7
                assert '"nativeReadySurfaceDetails":true' in exp
                if self.flags.get("ready_diagnostic_error"):
                    raise TimeoutError()
                value={"type":"string","value":self.flags.get("ready_diagnostic")}
            elif dot._DOT_INSERT in exp:
                assert params["throwOnSideEffect"] is False and "contextId" not in params
                value={"type":"string","value":self.flags.get("insert_result","DOT_INSERT_STAGED_EXACT")}
            elif dot._DOT_PROVE in exp:
                value={"type":"string","value":"original"}
            elif dot._DOT_ASSISTANT_RESEARCH in exp:
                value={"type":"object","value":{"status":"COMPLETE"}}
            elif dot._A03_DOT_OWNER_ROOM_TEXT in exp:
                assert params["throwOnSideEffect"] is False and params["contextId"] == 7
                value={"type":"string","value":self.flags.get("room_text","owner-room-anchor")}
            elif dot._DOT_CHECK in exp:
                assert params["throwOnSideEffect"] is False and params["contextId"] == 7
                value={"type":"object","subtype":"array","value":["visited"]}
            elif dot._DOT_DRAFT_PRESENT in exp or dot._DOT_CLEANUP_BLANK_SAFE in exp:
                value={"type":"boolean","value":dot._DOT_CLEANUP_BLANK_SAFE in exp}
            else:
                raise AssertionError("unknown fixed synthetic script")
            return {"result":value}
        if method=="Runtime.callFunctionOn":
            decl = params["functionDeclaration"]
            assert decl in (_BUTTON_HIT, _BUTTON_RELEASE_HIT)
            is_release = decl == _BUTTON_RELEASE_HIT
            if not is_release:
                assert dot._DOT_NATIVE_BUTTON_CURRENT in decl
            else:
                assert "dotInventory" not in decl and dot._DOT_NATIVE_BUTTON_CURRENT not in decl
            if self.on_hit is not None:
                self.on_hit(self, params)
            if self.flags.get("stale_cdp_error") and params["objectId"] != self.button_id:
                self.broken = True
                raise ExactTargetError("CDP_COMMAND_REJECTED")
            ok = (params["objectId"] == self.button_id and not self.occluded
                  and (True if is_release else self._dom_ready()))
            if ok:
                return {"result":{"type":"object","value":list(self.point)}}
            return {"result":{"type":"object","subtype":"null"}}
        if method=="Page.captureScreenshot":
            assert params == {"format": "png", "clip": {"x": 0, "y": 0, "width": 1, "height": 1, "scale": 1}}
            return {"data": ""}
        if method=="Input.dispatchMouseEvent":
            if params["type"]=="mousePressed":
                if self.on_press is not None:
                    self.on_press(self, params)
                if self.flags.get("lost_press"):
                    raise TimeoutError()
                if self.flags.get("drift_after_press"):
                    self.clock += 6
            return {}
        if method=="Target.closeTarget":
            assert params=={"targetId":NEW};self.closed=True
            if self.flags.get("lost_close"): raise TimeoutError()
            return {"success":True}
        raise AssertionError(method)


class NativeDotDriverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        p=patch.object(dot,"_OWNER_DOT_URL_SHA256",DIGEST);p.start();self.addCleanup(p.stop)
        self.state={"open":True,"stage":False,"send":False,"close":False}
        self.trace=[]

    async def fixture(self, flags=None):
        w=Wire(flags=flags)
        d=NativeDotDriver(w,url=URL,target_sha256=DIGEST,message="wake",
                         payload_sha256=hashlib.sha256(b"wake").hexdigest(),
                         revalidate_owner=lambda:None,
                         opening=lambda:self.state["open"],
                         staging=lambda doc,refs:self.state["stage"] and refs==("visited",),
                         sending=lambda doc,refs:self.state["send"] and refs==("visited",),
                         cleanup=lambda doc:self.state["close"])
        return d,w

    async def prepare(self, flags=None):
        d,w=await self.fixture(flags)
        blank=await d.create_owned_blank(self.trace.append)
        self.assertIsNone(self.trace[0].document)
        doc=await d.navigate_owned_dot(blank)
        self.assertNotEqual(blank.document,doc.document)
        refs=await d.snapshot_refs(doc)
        return d,w,doc,refs

    async def stage(self,d,doc,refs):
        self.state["stage"]=True
        self.assertEqual(await d.insert(doc,refs),"DOT_INSERT_STAGED_EXACT")
        return await d.await_native_button(doc,refs)

    async def test_fixed_navigation_and_exact_single_native_click(self):
        d,w,doc,refs=await self.prepare()
        self.assertEqual(refs,("visited",))
        btn=await self.stage(d,doc,refs)
        self.state["send"]=True
        hit=await d.revalidate_hit(doc,btn,refs)
        await d.click_once(doc,hit)
        self.assertEqual(await d.prove_user(doc,refs),"original")
        self.assertEqual([p["type"] for m,p,_ in w.calls if m=="Input.dispatchMouseEvent"],
                         ["mousePressed","mouseReleased"])
        with self.assertRaisesRegex(ValueError,"NOT_RESERVED"):
            await d.click_once(doc,hit)

    async def test_open_or_stage_or_send_without_durable_custody_refused(self):
        self.state["open"]=False
        d,w=await self.fixture()
        with self.assertRaises(ValueError):
            await d.create_owned_blank(self.trace.append)
        self.assertEqual(w.calls,[])
        self.state["open"]=True
        d,w,doc,refs=await self.prepare()
        with self.assertRaises(ValueError):
            await d.insert(doc,refs)
        button=await self.stage(d,doc,refs)
        with self.assertRaises(ValueError):
            await d.revalidate_hit(doc,button,refs)
        self.assertTrue(not any(m=="Input.dispatchMouseEvent" for m,_,_ in w.calls))

    async def test_no_second_attempt_after_lost_or_changed_press(self):
        for flags in ({"lost_press":True},{"drift_after_press":True}):
            d,w,doc,refs=await self.prepare(flags)
            self.state["send"]=True
            button=await self.stage(d,doc,refs)
            hit=await d.revalidate_hit(doc,button,refs)
            with self.assertRaises((ValueError,TimeoutError)):
                await d.click_once(doc,hit)
            with self.assertRaises(ValueError):
                await d.click_once(doc,hit)
            self.assertEqual([p["type"] for m,p,_ in w.calls if m=="Input.dispatchMouseEvent"],["mousePressed"])

    async def test_same_url_frame_drift_and_occluded_button_hold(self):
        d,w,doc,refs=await self.prepare({"occluded":True})
        self.state["send"]=True
        btn=await self.stage(d,doc,refs)
        self.assertIsNone(await d.revalidate_hit(doc,btn,refs))
        w.loader=LOADER_A
        with self.assertRaisesRegex(ValueError,"TARGET_PAGE_CHANGED"):
            await d.snapshot_refs(doc)
        self.assertFalse(any(m=="Input.dispatchMouseEvent" for m,_,_ in w.calls))

    async def test_cleanup_owns_exact_document_and_not_last_page(self):
        for flag in ({},{"no_survivor":True}):
            d,w,doc,_=await self.prepare(flag)
            self.state["close"]=True
            expected="WAIT_BROWSER" if flag else "CLOSED"
            self.assertEqual(await d.close_if_exact_owned(doc,allow_blank=False,require_no_draft=True),expected)
            self.assertEqual(w.closed,not flag)

    async def test_ambiguous_creation_no_lookup_close_or_second_create(self):
        d,w=await self.fixture({"lost_create":True})
        with self.assertRaises(TimeoutError):
            await d.create_owned_blank(self.trace.append)
        self.assertEqual(self.trace,[])
        with self.assertRaises(ValueError):
            await d.create_owned_blank(self.trace.append)
        self.assertEqual([m for m,p,s in w.calls],
                         ["Target.getBrowserContexts","Target.getTargets","Target.createTarget"])

    async def test_ambiguous_close_consumes_attempt_and_cannot_repeat(self):
        d,w,doc,_=await self.prepare({"lost_close":True})
        self.state["close"]=True
        self.assertEqual(await d.close_if_exact_owned(doc,allow_blank=False,require_no_draft=True),"CLOSE_UNKNOWN")
        with self.assertRaises(ValueError):
            await d.close_if_exact_owned(doc,allow_blank=False,require_no_draft=True)
        self.assertEqual([m for m,p,s in w.calls].count("Target.closeTarget"),1)

    async def test_readiness_timeout_one_diagnostic_only_no_click_or_late_ready(self):
        for supplied, expected, failed in (
                ("SEND_BUTTON_DISABLED", "SEND_BUTTON_DISABLED", False),
                ("DOT_SURFACE_INVENTORY_BODY", "DOT_SURFACE_INVENTORY_BODY", False),
                ("OUTBOUND_ALREADY_PRESENT", "OUTBOUND_ALREADY_PRESENT", False),
                ("READY", "READY", False),
                ("private DOM text", None, False),
                (None, None, False),
                (None, None, True)):
            with self.subTest(expected=expected, failed=failed):
                d,w,doc,refs=await self.prepare({"ready_diagnostic":supplied,
                                                "ready_diagnostic_error":failed})
                self.state["send"]=False
                w.button_id=None
                with patch.object(dot, "_PROJECT_SEND_READY_MS", 0), \
                        patch.object(dot, "_PROJECT_NATIVE_READY_GRACE_MS", 0):
                    self.assertIsNone(await self.stage(d,doc,refs))
                self.assertEqual(d.native_ready_timeout_code,expected)
                self.assertEqual(self._button_eval_count(w),1)
                self.assertEqual(sum(1 for m,p,_ in w.calls if m=="Runtime.evaluate"
                                     and dot._DOT_NATIVE_READY_STATUS in p["expression"]),1)
                self.assertEqual(self._mouse_events(w),[])
                self.assertFalse(self.state["send"])

    async def test_insert_failure_never_unlocks_button(self):
        d,w,doc,refs=await self.prepare({"insert_result":"DOT_INSERT_COMMAND_UNKNOWN"})
        self.state["stage"]=True
        self.assertEqual(await d.insert(doc,refs),"DOT_INSERT_COMMAND_UNKNOWN")
        with self.assertRaisesRegex(ValueError,"SEND_BLOCKED"):
            await d.await_native_button(doc,refs)
        self.assertFalse(any(m=="Input.dispatchMouseEvent" for m,_,_ in w.calls))

    @staticmethod
    def _mouse_events(wire):
        return [(p["type"], (p["x"], p["y"])) for m, p, _ in wire.calls if m == "Input.dispatchMouseEvent"]

    @staticmethod
    def _button_eval_count(wire):
        return sum(1 for m, p, _ in wire.calls if m == "Runtime.evaluate" and dot._DOT_NATIVE_BUTTON in p["expression"])

    @staticmethod
    def _insert_eval_count(wire):
        return sum(1 for m, p, _ in wire.calls if m == "Runtime.evaluate" and dot._DOT_INSERT in p["expression"])

    async def test_replaced_button_during_reservation_refreshes_once_and_sends_once(self):
        d, w, doc, refs = await self.prepare({"point": [10, 14]})
        btn = await self.stage(d, doc, refs)
        self.assertEqual(btn.object_id, "object-1")
        self.state["send"] = True
        w.button_id = "object-2"
        w.point = [33, 48]
        hit = await d.revalidate_hit(doc, btn, refs)
        self.assertIsNotNone(hit)
        self.assertEqual((hit.button.object_id, hit.x, hit.y), ("object-2", 33, 48))
        await d.click_once(doc, hit)
        self.assertEqual(await d.prove_user(doc, refs), "original")
        self.assertEqual(self._mouse_events(w), [("mousePressed", (33, 48)), ("mouseReleased", (33, 48))])
        self.assertEqual(self._button_eval_count(w), 2)
        self.assertEqual(self._insert_eval_count(w), 1)
        with self.assertRaisesRegex(ValueError, "NOT_RESERVED"):
            await d.click_once(doc, hit)

    async def test_coordinate_move_between_hit_samples_clicks_once_at_fresh_location(self):
        d, w, doc, refs = await self.prepare({"point": [12, 18]})
        btn = await self.stage(d, doc, refs)
        self.state["send"] = True
        hit = await d.revalidate_hit(doc, btn, refs)
        self.assertEqual((hit.x, hit.y), (12, 18))
        w.point = [77, 94]
        await d.click_once(doc, hit)
        self.assertEqual(await d.prove_user(doc, refs), "original")
        self.assertEqual(self._mouse_events(w), [("mousePressed", (77, 94)), ("mouseReleased", (77, 94))])
        self.assertEqual(self._button_eval_count(w), 1)
        self.assertEqual(self._insert_eval_count(w), 1)

    async def test_replaced_again_prepress_uses_single_bounded_refresh(self):
        d, w, doc, refs = await self.prepare({"point": [10, 20]})
        btn = await self.stage(d, doc, refs)
        self.state["send"] = True
        w.button_id = "object-2"
        w.point = [30, 40]
        hit = await d.revalidate_hit(doc, btn, refs)
        self.assertEqual(hit.button.object_id, "object-2")
        w.button_id = "object-3"
        w.point = [55, 66]
        await d.click_once(doc, hit)
        self.assertEqual(await d.prove_user(doc, refs), "original")
        self.assertEqual(self._mouse_events(w), [("mousePressed", (55, 66)), ("mouseReleased", (55, 66))])
        self.assertEqual(self._button_eval_count(w), 3)
        self.assertEqual(self._insert_eval_count(w), 1)
        hit_ids = [p["objectId"] for m, p, _ in w.calls if m == "Runtime.callFunctionOn"]
        self.assertEqual(hit_ids, ["object-1", "object-2", "object-2", "object-3", "object-3"])

    async def test_prepress_second_replacement_stops_after_one_refresh_with_zero_press(self):
        d, w, doc, refs = await self.prepare({"point": [10, 20]})
        btn = await self.stage(d, doc, refs)
        self.state["send"] = True
        hit = await d.revalidate_hit(doc, btn, refs)
        w.button_id = "object-2"
        w.point = [44, 55]

        def churn_after_refresh(wire, params):
            if params["objectId"] == "object-2":
                wire.button_id = "object-3"

        w.on_hit = churn_after_refresh
        with self.assertRaisesRegex(ValueError, "SEND_BLOCKED"):
            await d.click_once(doc, hit)
        self.assertEqual(self._mouse_events(w), [])
        self.assertEqual(self._button_eval_count(w), 2)
        with self.assertRaisesRegex(ValueError, "NOT_RESERVED"):
            await d.click_once(doc, hit)

    async def test_prepress_invalid_control_or_guard_failure_dispatches_zero_press(self):
        cases = (
            ("absent", lambda w: setattr(w, "button_id", None)),
            ("occluded", lambda w: setattr(w, "occluded", True)),
            ("route_changed", lambda w: setattr(w, "route_valid", False)),
            ("draft_changed", lambda w: setattr(w, "draft_valid", False)),
            ("account_changed", lambda w: setattr(w, "account_valid", False)),
        )
        for label, mutate in cases:
            with self.subTest(boundary="revalidate", case=label):
                self.state = {"open": True, "stage": False, "send": False, "close": False}
                self.trace = []
                d, w, doc, refs = await self.prepare()
                btn = await self.stage(d, doc, refs)
                self.state["send"] = True
                mutate(w)
                self.assertIsNone(await d.revalidate_hit(doc, btn, refs))
                self.assertEqual(self._mouse_events(w), [])
            with self.subTest(boundary="click_once", case=label):
                self.state = {"open": True, "stage": False, "send": False, "close": False}
                self.trace = []
                d, w, doc, refs = await self.prepare()
                btn = await self.stage(d, doc, refs)
                self.state["send"] = True
                hit = await d.revalidate_hit(doc, btn, refs)
                mutate(w)
                with self.assertRaisesRegex(ValueError, "SEND_BLOCKED"):
                    await d.click_once(doc, hit)
                self.assertEqual(self._mouse_events(w), [])

    async def test_prepress_frame_drift_missing_reservation_and_cdp_error_stop_without_press(self):
        # Frame/loader drift before click_once stops without fallback or press.
        d, w, doc, refs = await self.prepare()
        btn = await self.stage(d, doc, refs)
        self.state["send"] = True
        hit = await d.revalidate_hit(doc, btn, refs)
        w.loader = LOADER_A
        with self.assertRaisesRegex(ValueError, "TARGET_PAGE_CHANGED"):
            await d.click_once(doc, hit)
        self.assertEqual(self._mouse_events(w), [])
        self.assertEqual(self._button_eval_count(w), 1)

        # Reservation revoked mid-click_once stops before press.
        self.state = {"open": True, "stage": False, "send": False, "close": False}
        self.trace = []
        d, w, doc, refs = await self.prepare()
        btn = await self.stage(d, doc, refs)
        self.state["send"] = True
        hit = await d.revalidate_hit(doc, btn, refs)
        w.button_id = "object-2"
        w.on_hit = lambda _w, _p: self.state.__setitem__("send", False)
        with self.assertRaisesRegex(ValueError, "SEND_BLOCKED"):
            await d.click_once(doc, hit)
        self.assertEqual(self._mouse_events(w), [])
        self.assertEqual(self._button_eval_count(w), 1)

        # CDP error on stale handle does not fallback to button resolution.
        self.state = {"open": True, "stage": False, "send": False, "close": False}
        self.trace = []
        d, w, doc, refs = await self.prepare({"stale_cdp_error": True})
        btn = await self.stage(d, doc, refs)
        self.state["send"] = True
        w.button_id = "object-2"
        with self.assertRaisesRegex(ExactTargetError, "CDP_COMMAND_REJECTED"):
            await d.revalidate_hit(doc, btn, refs)
        self.assertTrue(w.broken)
        self.assertEqual(self._mouse_events(w), [])
        self.assertEqual(self._button_eval_count(w), 1)

    async def test_postpress_move_replacement_or_revoked_reservation_never_releases_or_retries(self):
        cases = (
            ("moved", lambda w, _s: setattr(w, "point", [99, 99])),
            ("replaced", lambda w, _s: setattr(w, "button_id", "object-9")),
            ("reservation_lost", lambda _w, s: s.__setitem__("send", False)),
        )
        for label, mutate in cases:
            with self.subTest(case=label):
                self.state = {"open": True, "stage": False, "send": False, "close": False}
                self.trace = []
                d, w, doc, refs = await self.prepare({"point": [15, 25]})
                btn = await self.stage(d, doc, refs)
                self.state["send"] = True
                hit = await d.revalidate_hit(doc, btn, refs)
                w.on_press = lambda wire, _params, m=mutate: m(wire, self.state)
                with self.assertRaisesRegex(ExactTargetError, "CDP_DOT_RELEASE_UNVERIFIED"):
                    await d.click_once(doc, hit)
                self.assertEqual(self._mouse_events(w), [("mousePressed", (15, 25))])
                self.assertEqual(self._button_eval_count(w), 1)
                self.assertEqual(self._insert_eval_count(w), 1)
                with self.assertRaises(ValueError):
                    await d.click_once(doc, hit)
                with self.assertRaises(ValueError):
                    await d.revalidate_hit(doc, btn, refs)

    async def test_old_button_and_foreign_doc_or_refs_cannot_be_reused(self):
        d, w, doc, refs = await self.prepare({"point": [10, 20]})
        old_btn = await self.stage(d, doc, refs)
        self.state["send"] = True
        w.button_id = "object-2"
        w.point = [35, 45]
        hit = await d.revalidate_hit(doc, old_btn, refs)
        self.assertEqual(hit.button.object_id, "object-2")
        with self.assertRaisesRegex(ValueError, "SEND_BLOCKED"):
            await d.revalidate_hit(doc, old_btn, refs)
        with self.assertRaisesRegex(ValueError, "SEND_BLOCKED"):
            await d.revalidate_hit(doc, hit.button, ("other-ref",))
        other_doc = type(doc)(doc.context_id, doc.target_id, "0" * 64, doc.frame_id, doc.loader_id)
        with self.assertRaisesRegex(ValueError, "NOT_RESERVED"):
            await d.click_once(other_doc, hit)
        self.assertEqual(self._mouse_events(w), [])

    async def test_room_mode_runs_one_prepress_room_gate_and_minimal_postpress_release_gate(self):
        anchor_text = "owner-room-anchor"
        anchor = dot.A03OwnerRoomAnchor(
            DIGEST, "Sentinel_" + "0" * 32,
            hashlib.sha256(anchor_text.encode("utf-8")).hexdigest(), "1" * 64,
        )
        room = dot.A03RoomTurnScope(anchor, "2" * 64, "3" * 40)
        current_room = [room]
        w = Wire(flags={"point": [22, 34], "room_text": anchor_text})
        d = NativeDotDriver(
            w, url=URL, target_sha256=DIGEST, message="wake",
            payload_sha256=hashlib.sha256(b"wake").hexdigest(),
            revalidate_owner=lambda: None,
            opening=lambda: self.state["open"],
            staging=lambda doc, refs: self.state["stage"] and refs == ("visited",),
            sending=lambda doc, refs: self.state["send"] and refs == ("visited",),
            cleanup=lambda doc: self.state["close"],
            room_scope=room, revalidate_room=lambda: current_room[0],
        )
        blank = await d.create_owned_blank(self.trace.append)
        doc = await d.navigate_owned_dot(blank)
        refs = await d.snapshot_refs(doc)
        btn = await self.stage(d, doc, refs)
        self.state["send"] = True
        calls_before_revalidate = len(w.calls)
        hit = await d.revalidate_hit(doc, btn, refs)
        self.assertIsNotNone(hit)
        revalidate_calls = w.calls[calls_before_revalidate:]
        # revalidate_hit does not repeat heavy owner_room_text DOM reads; click_once owns the final prepress gate.
        self.assertEqual(
            sum(1 for m, p, _ in revalidate_calls
                if m == "Runtime.evaluate" and dot._A03_DOT_OWNER_ROOM_TEXT in p["expression"]),
            0,
        )
        calls_before_click = len(w.calls)
        await d.click_once(doc, hit)
        click_calls = w.calls[calls_before_click:]
        press_idx = next(i for i, (m, p, _) in enumerate(click_calls)
                         if m == "Input.dispatchMouseEvent" and p["type"] == "mousePressed")
        release_idx = next(i for i, (m, p, _) in enumerate(click_calls)
                           if m == "Input.dispatchMouseEvent" and p["type"] == "mouseReleased")
        prepress_calls = click_calls[:press_idx]
        between_calls = click_calls[press_idx + 1:release_idx]
        # Exactly one final full prepress room proof pair (2 samples) before mousePressed.
        self.assertEqual(
            sum(1 for m, p, _ in prepress_calls
                if m == "Runtime.evaluate" and dot._A03_DOT_OWNER_ROOM_TEXT in p["expression"]),
            2,
        )
        # Between mousePressed and mouseReleased: zero room history reads and minimal release hit check only.
        self.assertEqual(
            sum(1 for m, p, _ in between_calls
                if m == "Runtime.evaluate" and dot._A03_DOT_OWNER_ROOM_TEXT in p["expression"]),
            0,
        )
        between_hits = [p["functionDeclaration"] for m, p, _ in between_calls if m == "Runtime.callFunctionOn"]
        self.assertEqual(between_hits, [_BUTTON_RELEASE_HIT])
        self.assertEqual(self._mouse_events(w), [("mousePressed", (22, 34)), ("mouseReleased", (22, 34))])

    async def test_postpress_room_scope_revocation_stops_before_release(self):
        anchor_text = "owner-room-anchor"
        anchor = dot.A03OwnerRoomAnchor(
            DIGEST, "Sentinel_" + "0" * 32,
            hashlib.sha256(anchor_text.encode("utf-8")).hexdigest(), "1" * 64,
        )
        room = dot.A03RoomTurnScope(anchor, "2" * 64, "3" * 40)
        other_room = dot.A03RoomTurnScope(anchor, "4" * 64, "3" * 40)
        current_room = [room]
        w = Wire(flags={"point": [22, 34], "room_text": anchor_text})
        d = NativeDotDriver(
            w, url=URL, target_sha256=DIGEST, message="wake",
            payload_sha256=hashlib.sha256(b"wake").hexdigest(),
            revalidate_owner=lambda: None,
            opening=lambda: self.state["open"],
            staging=lambda doc, refs: self.state["stage"] and refs == ("visited",),
            sending=lambda doc, refs: self.state["send"] and refs == ("visited",),
            cleanup=lambda doc: self.state["close"],
            room_scope=room, revalidate_room=lambda: current_room[0],
        )
        blank = await d.create_owned_blank(self.trace.append)
        doc = await d.navigate_owned_dot(blank)
        refs = await d.snapshot_refs(doc)
        btn = await self.stage(d, doc, refs)
        self.state["send"] = True
        hit = await d.revalidate_hit(doc, btn, refs)
        w.on_press = lambda _wire, _params: current_room.__setitem__(0, other_room)
        with self.assertRaisesRegex(ExactTargetError, "CDP_DOT_RELEASE_UNVERIFIED"):
            await d.click_once(doc, hit)
        self.assertEqual(self._mouse_events(w), [("mousePressed", (22, 34))])
