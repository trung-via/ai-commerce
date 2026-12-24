import hashlib
import json
import shutil
import subprocess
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
        self.send_semantic_valid = True
        self.room_marker_valid = True
        self.room_anchor_valid = True
        self.on_button_eval = None
        self.on_hit = None
        self.on_press = None

    def _dom_ready(self):
        return (self.button_id is not None and self.route_valid and self.draft_valid
                and self.account_valid and self.send_semantic_valid)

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
            call_args = params["arguments"][0]["value"]
            if not is_release:
                assert dot._DOT_NATIVE_BUTTON_CURRENT in decl
            else:
                assert dot._DOT_NATIVE_BUTTON_RELEASE_CURRENT in decl
                assert dot._DOT_NATIVE_BUTTON_CURRENT not in decl
                assert "inspectComposer(true)" in decl
            if self.on_hit is not None:
                self.on_hit(self, params)
            if self.flags.get("stale_cdp_error") and params["objectId"] != self.button_id:
                self.broken = True
                raise ExactTargetError("CDP_COMMAND_REJECTED")
            room_ok = True
            if is_release and call_args.get("a03OwnerRoomMode") is True:
                room_ok = (bool(call_args.get("ownerUserRef"))
                           and "account_id" not in call_args
                           and self.room_marker_valid
                           and self.room_anchor_valid)
            ok = params["objectId"] == self.button_id and not self.occluded and self._dom_ready() and room_ok
            if ok:
                if is_release and call_args.get("a03OwnerRoomMode") is True:
                    val = {"point": list(self.point), "anchorText": self.flags.get("room_text", "owner-room-anchor")}
                    return {"result": {"type": "object", "value": val}}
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

    async def test_existing_room_read_uses_exact_targets_and_no_effects(self):
        from contextlib import asynccontextmanager
        from ai_commerce.wakehub_cdp import cdp_exact_dot_effect as exact
        from ai_commerce.wakehub_cdp.cdp_exact_target import ExactTargetSession
        for mode, expect in (("idle", "READY"), ("draft", "DRAFT_PRESENT"),
                             ("active", "GENERATION_ACTIVE"), ("duplicate", "OUTBOUND_ALREADY_PRESENT"),
                             ("gone", "READY"), ("unstable", "DOT_TARGET_UNVERIFIED"),
                             ("new_target", "DOT_TARGET_UNVERIFIED")):
            with self.subTest(mode=mode):
                inventory_driver, inventory = await self.fixture()
                inventory.url = None if mode in ("gone", "new_target") else URL
                target = Wire()
                target.url, target.session, target.loader, target.clock = URL, SESSION, LOADER_B, 222.
                target.check_owner = lambda: None
                original_target_call = target.call
                samples = []
                async def target_call(method, params, **kwargs):
                    reply = await original_target_call(method, params, **kwargs)
                    if method == "Runtime.evaluate" and dot._DOT_CHECK in params["expression"]:
                        samples.append(1)
                        code = {"draft": "DRAFT_PRESENT", "active": "GENERATION_ACTIVE",
                                "duplicate": "OUTBOUND_ALREADY_PRESENT"}.get(mode)
                        if code:
                            return {"result": {"type": "string", "value": code}}
                        if mode == "unstable" and len(samples) == 2:
                            return {"result": {"type": "object", "value": ["changed"]}}
                    return reply
                target.call=target_call
                original_inventory_call=inventory.call
                inventory_samples=[]
                async def inventory_call(method, params, **kwargs):
                    if method == "Target.getTargets":
                        inventory_samples.append(1)
                        if mode == "new_target" and len(inventory_samples) == 2:
                            inventory.url=URL
                    return await original_inventory_call(method, params, **kwargs)
                inventory.call=inventory_call
                entered=[]
                @asynccontextmanager
                async def inventory_context(**kw):
                    for key in ("opening", "staging", "sending", "cleanup"):
                        assert kw[key]() is False
                    yield inventory_driver
                @asynccontextmanager
                async def target_context(**kw):
                    self.assertEqual((kw["target_id"],kw["browser_context_id"],kw["expected_url"]), (NEW,CONTEXT,URL))
                    entered.append(1)
                    yield ExactTargetSession(target,NEW,CONTEXT,URL)
                with patch.object(exact,"open_native_dot_driver",inventory_context), patch.object(exact,"open_exact_target",target_context):
                    kwargs=dict(generation="a"*64,revalidate=lambda:"a"*64,url=URL,target_sha256=DIGEST,
                                message="fresh wake",payload_sha256=hashlib.sha256(b"fresh wake").hexdigest())
                    if expect == "DOT_TARGET_UNVERIFIED":
                        with self.assertRaisesRegex(ExactTargetError,expect):
                            await exact.inspect_existing_dot_room(**kwargs)
                    else:
                        self.assertEqual(await exact.inspect_existing_dot_room(**kwargs),expect)
                self.assertEqual(len(entered),0 if mode in ("gone","new_target") else 1)
                forbidden = {"Target.createTarget", "Target.closeTarget", "Page.navigate", "Input.dispatchMouseEvent"}
                self.assertFalse(any(method in forbidden for method,_,_ in inventory.calls+target.calls))
                self.assertFalse(any(method == "Runtime.evaluate" and dot._DOT_INSERT in params["expression"]
                                     for method,params,_ in target.calls))

    async def test_click_timeout_identifies_causal_stage_without_new_effect(self):
        for stage, expected_events in (("DOC_PROOF", []), ("PAINT", []), ("HIT_PROOF", []),
                                      ("PRESS", ["mousePressed"]), ("POSTPRESS_PROOF", ["mousePressed"]),
                                      ("RELEASE", ["mousePressed", "mouseReleased"])):
            with self.subTest(stage=stage):
                self.state["send"] = False
                d,w,doc,refs=await self.prepare()
                button=await self.stage(d,doc,refs)
                self.state["send"]=True
                hit=await d.revalidate_hit(doc,button,refs)
                original=w.call
                async def timed(method, params, **kwargs):
                    if d.native_click_stage == stage:
                        w.calls.append((method, params, kwargs.get("session", False)))
                        w.broken=True
                        raise ExactTargetError("CDP_RESPONSE_TIMEOUT")
                    return await original(method, params, **kwargs)
                w.call=timed
                with self.assertRaisesRegex(ExactTargetError,"CDP_RESPONSE_TIMEOUT"):
                    await d.click_once(doc,hit)
                self.assertEqual(d.native_click_stage,stage)
                with self.assertRaises(ValueError):
                    await d.click_once(doc,hit)
                self.assertEqual([p["type"] for m,p,_ in w.calls if m=="Input.dispatchMouseEvent"],expected_events)

    async def test_hit_proof_window_is_read_only_and_cleared_before_native_input(self):
        d, w, doc, refs = await self.prepare()
        button = await self.stage(d, doc, refs)
        self.state["send"] = True
        original = w.call
        proofs = []
        inputs = []
        async def observed(method, params, **kwargs):
            in_read_window = getattr(w, "_prepress_read_deadline", None) is not None
            if method == "Runtime.callFunctionOn" and params["functionDeclaration"] == _BUTTON_HIT:
                proofs.append((d.native_click_stage, in_read_window))
            if method == "Input.dispatchMouseEvent":
                inputs.append((params["type"], in_read_window))
            return await original(method, params, **kwargs)
        w.call = observed
        hit = await d.revalidate_hit(doc, button, refs)
        assert hit is not None and w._prepress_read_deadline is None
        await d.click_once(doc, hit)
        assert proofs == [(None, True), ("HIT_PROOF", True)]
        assert inputs == [("mousePressed", False), ("mouseReleased", False)]
        assert w._prepress_read_deadline is None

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

    async def test_postpress_same_node_semantic_mutation_and_dom_identity_drift_never_release(self):
        anchor_text = "owner-room-anchor"
        anchor = dot.A03OwnerRoomAnchor(
            DIGEST, "Sentinel_" + "0" * 32,
            hashlib.sha256(anchor_text.encode("utf-8")).hexdigest(), "1" * 64,
        )
        room = dot.A03RoomTurnScope(anchor, "2" * 64, "3" * 40)
        cases = (
            ("generic_same_node_semantic_mutation", None, None,
             lambda w: setattr(w, "send_semantic_valid", False)),
            ("generic_draft_drift", None, None,
             lambda w: setattr(w, "draft_valid", False)),
            ("literal_account_drift", "acct-owner-1", None,
             lambda w: setattr(w, "account_valid", False)),
            ("room_dom_account_marker_injected", None, room,
             lambda w: setattr(w, "room_marker_valid", False)),
            ("room_dom_anchor_missing", None, room,
             lambda w: setattr(w, "room_anchor_valid", False)),
            ("room_dom_anchor_text_mutated", None, room,
             lambda w: w.flags.__setitem__("room_text", "tampered-anchor-text")),
        )
        for label, account_id, room_scope, mutate in cases:
            with self.subTest(case=label):
                self.state = {"open": True, "stage": False, "send": False, "close": False}
                self.trace = []
                w = Wire(flags={"point": [22, 34], "room_text": anchor_text})
                d = NativeDotDriver(
                    w, url=URL, target_sha256=DIGEST, message="wake",
                    payload_sha256=hashlib.sha256(b"wake").hexdigest(),
                    revalidate_owner=lambda: None,
                    opening=lambda: self.state["open"],
                    staging=lambda doc, refs: self.state["stage"] and refs == ("visited",),
                    sending=lambda doc, refs: self.state["send"] and refs == ("visited",),
                    cleanup=lambda doc: self.state["close"],
                    account_id=account_id,
                    room_scope=room_scope,
                    revalidate_room=(lambda r=room_scope: r) if room_scope is not None else None,
                )
                blank = await d.create_owned_blank(self.trace.append)
                doc = await d.navigate_owned_dot(blank)
                refs = await d.snapshot_refs(doc)
                btn = await self.stage(d, doc, refs)
                self.state["send"] = True
                hit = await d.revalidate_hit(doc, btn, refs)
                w.on_press = lambda wire, _params, m=mutate: m(wire)
                with self.assertRaisesRegex(ExactTargetError, "CDP_DOT_RELEASE_UNVERIFIED"):
                    await d.click_once(doc, hit)
                self.assertEqual(self._mouse_events(w), [("mousePressed", (22, 34))])
                self.assertEqual(self._button_eval_count(w), 1)
                with self.assertRaises(ValueError):
                    await d.click_once(doc, hit)

    async def test_postpress_real_dom_anchor_alias_stops_before_release_without_replay(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js not installed")
        anchor_text = "owner-room-anchor"
        anchor_ref = "Sentinel_" + "0" * 32
        anchor_full = "1" * 32 + "~" + "2" * 32 + "~CalpicoMessage~" + anchor_ref
        anchor = dot.A03OwnerRoomAnchor(
            DIGEST, anchor_ref,
            hashlib.sha256(anchor_text.encode("utf-8")).hexdigest(), "1" * 64,
        )
        room = dot.A03RoomTurnScope(anchor, "2" * 64, "3" * 40)

        def eval_real_release_hit(call_args, inject_alias):
            program = r"""
const releaseHit = eval('(' + input.releaseHit + ')');
const splitSelector = (sel, sep) => {
  const parts = []; let depth = 0, quote = null, cur = '';
  for (let i = 0; i < sel.length; i++) {
    const ch = sel[i];
    if (quote) { cur += ch; if (ch === quote && sel[i - 1] !== '\\') quote = null; continue; }
    if (ch === '"' || ch === "'") { quote = ch; cur += ch; continue; }
    if (ch === '(' || ch === '[') { depth++; cur += ch; continue; }
    if (ch === ')' || ch === ']') { depth--; cur += ch; continue; }
    if (depth === 0 && ((sep === ',' && ch === ',') || (sep === ' ' && /\s/.test(ch)))) {
      if (cur.trim()) parts.push(cur.trim()); cur = ''; continue;
    }
    cur += ch;
  }
  if (cur.trim()) parts.push(cur.trim());
  return parts;
};
const matchCompound = (el, compound) => {
  if (!el || el.nodeType !== 1) return false;
  let i = 0, n = compound.length;
  while (i < n) {
    const ch = compound[i];
    if (ch === '*') { i++; continue; }
    if (ch === '.') { let j = i + 1; while (j < n && /[A-Za-z0-9_-]/.test(compound[j])) j++; if (!el._classes.has(compound.slice(i + 1, j))) return false; i = j; continue; }
    if (ch === '#') { let j = i + 1; while (j < n && /[A-Za-z0-9_-]/.test(compound[j])) j++; if (el.id !== compound.slice(i + 1, j)) return false; i = j; continue; }
    if (ch === '[') {
      let j = i + 1, quote = null;
      while (j < n) { if (quote) { if (compound[j] === quote && compound[j - 1] !== '\\') quote = null; } else if (compound[j] === '"' || compound[j] === "'") quote = compound[j]; else if (compound[j] === ']') break; j++; }
      const expr = compound.slice(i + 1, j).trim();
      const m = /^([A-Za-z0-9_-]+)(?:\s*(\^=|\*=|=)\s*(?:"([^"]*)"|'([^']*)'|([^\s\]]+))(?:\s+([iI]))?)?$/.exec(expr);
      if (!m) throw Error('unsupported attr: ' + expr);
      const val = el.getAttribute(m[1]);
      if (val === null) return false;
      if (m[2]) {
        let want = m[3] ?? m[4] ?? m[5] ?? '', actual = val;
        if (m[6]) { want = want.toLowerCase(); actual = actual.toLowerCase(); }
        if (m[2] === '=' && actual !== want) return false;
        if (m[2] === '^=' && !actual.startsWith(want)) return false;
        if (m[2] === '*=' && !actual.includes(want)) return false;
      }
      i = j + 1; continue;
    }
    if (ch === ':') {
      let j = i + 1; while (j < n && /[A-Za-z0-9_-]/.test(compound[j])) j++;
      const pseudo = compound.slice(i + 1, j);
      if (compound[j] === '(') {
        let k = j + 1, depth = 1, quote = null;
        while (k < n && depth > 0) { if (quote) { if (compound[k] === quote && compound[k - 1] !== '\\') quote = null; } else if (compound[k] === '"' || compound[k] === "'") quote = compound[k]; else if (compound[k] === '(') depth++; else if (compound[k] === ')') depth--; k++; }
        const inner = compound.slice(j + 1, k - 1).trim();
        if (pseudo === 'not' && matchSelector(el, inner)) return false;
        else if (pseudo === 'has' && !el.querySelector(inner)) return false;
        else if (pseudo === 'is' && !matchSelector(el, inner)) return false;
        i = k; continue;
      }
      if (pseudo === 'disabled' && !el.disabled) return false;
      i = j; continue;
    }
    let j = i; while (j < n && /[A-Za-z0-9_-]/.test(compound[j])) j++;
    if (el.tagName !== compound.slice(i, j).toUpperCase()) return false;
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
const matchSelector = (el, sel) => splitSelector(sel, ',').some(p => matchComplex(el, p));
class TextNode { constructor(t) { this.nodeType = 3; this.textContent = t; this.parentElement = null; } }
class ElementNode {
  constructor(tag, attrs = {}, style = {}) {
    this.nodeType = 1; this.tagName = tag.toUpperCase(); this._attrs = {}; this._classes = new Set();
    this.childNodes = []; this.parentElement = null; this.disabled = false; this.files = [];
    this.style = {visibility: 'visible', display: 'block', opacity: '1', pointerEvents: 'auto', contentVisibility: 'visible', ...style};
    this.rect = {left: 0, top: 0, width: 100, height: 24};
    for (const [k, v] of Object.entries(attrs)) this.setAttribute(k, v);
  }
  get id() { return this._attrs.id ?? ''; }
  get isContentEditable() { return this.getAttribute('contenteditable') === 'true'; }
  get isConnected() { let cur = this; while (cur.parentElement) cur = cur.parentElement; return cur === html; }
  setAttribute(k, v) { this._attrs[k] = String(v); if (k === 'class') this._classes = new Set(String(v).split(/\s+/).filter(Boolean)); if (k === 'disabled') this.disabled = true; }
  removeAttribute(k) { delete this._attrs[k]; if (k === 'class') this._classes.clear(); if (k === 'disabled') this.disabled = false; }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this._attrs, k) ? this._attrs[k] : null; }
  appendChild(c) { if (c.parentElement) c.parentElement.removeChild(c); c.parentElement = this; this.childNodes.push(c); return c; }
  removeChild(c) { const idx = this.childNodes.indexOf(c); if (idx >= 0) { this.childNodes.splice(idx, 1); c.parentElement = null; } return c; }
  get textContent() { return this.childNodes.map(c => c.textContent).join(''); }
  contains(o) { for (let c = o; c; c = c.parentElement) if (c === this) return true; return false; }
  matches(s) { return matchSelector(this, s); }
  closest(s) { for (let c = this; c; c = c.parentElement) if (matchSelector(c, s)) return c; return null; }
  querySelectorAll(s) { const out = []; const walk = n => { for (const c of n.childNodes) if (c.nodeType === 1) { if (matchSelector(c, s)) out.push(c); walk(c); } }; walk(this); return out; }
  querySelector(s) { return this.querySelectorAll(s)[0] ?? null; }
  getClientRects() { for (let c = this; c; c = c.parentElement) if (c.style.display === 'none' || c.getAttribute('hidden') !== null) return []; return this.rect.width > 0 && this.rect.height > 0 ? [this.rect] : []; }
  getBoundingClientRect() { return this.rect; }
}
const el = (t, a = {}, ch = [], st = {}) => { const n = new ElementNode(t, a, st); for (const c of ch) n.appendChild(typeof c === 'string' ? new TextNode(c) : c); return n; };
const html = el('html'); html.clientWidth = 800; html.clientHeight = 600;
const body = el('body'); html.appendChild(body);
const thread = el('main', {'data-codex-composer-reference-drop-target': ''});
const list = el('div', {class: 'message-list'});
const anchorRow = el('article', {class: 'message-row self', 'data-message-id': input.anchorFull}, [
  el('div', {class: 'message-body', 'data-message-id': input.anchorFull}, [
    el('div', {class: 'message-text', 'data-dot-selectable-message': 'true'}, ['owner-room-anchor']),
  ]),
]);
list.appendChild(anchorRow);
if (input.injectAlias) body.appendChild(el('div', {'data-message-id': input.anchorFull}, ['alias']));
const root = el('div', {'data-dot-composer': ''});
const editor = el('div', {contenteditable: 'true', role: 'textbox', 'aria-multiline': 'true'}, [input.args.text]);
editor.rect = {left: 10, top: 100, width: 200, height: 30};
const sendBtn = el('button', {type: 'button', 'data-testid': 'send-button'});
sendBtn.rect = {left: 12, top: 24, width: 20, height: 20};
root.appendChild(editor); root.appendChild(sendBtn);
thread.appendChild(list); thread.appendChild(el('div', {class: 'composer-wrap'}, [root]));
body.appendChild(thread);
globalThis.window = globalThis; globalThis.top = globalThis;
globalThis.location = {href: input.args.url};
Object.defineProperty(globalThis, 'performance', {value: {timeOrigin: input.args.documentClock}, configurable: true});
globalThis.getComputedStyle = n => n.style;
globalThis.document = {
  documentElement: html, body,
  querySelectorAll: s => html.querySelectorAll(s),
  querySelector: s => html.querySelector(s),
  elementFromPoint: (x, y) => (x === 22 && y === 34 ? sendBtn : null),
};
process.stdout.write(JSON.stringify(releaseHit.call(sendBtn, input.args)));
"""
            payload = json.dumps({
                "releaseHit": _BUTTON_RELEASE_HIT,
                "anchorFull": anchor_full,
                "args": call_args,
                "injectAlias": inject_alias,
            })
            proc = subprocess.run(
                [node, "-e", "const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n" + program],
                input=payload, text=True, capture_output=True, check=False, timeout=10,
            )
            self.assertEqual(proc.returncode, 0, f"node failed:\n{proc.stderr}\n{proc.stdout}")
            return json.loads(proc.stdout)

        class RealReleaseWire(Wire):
            def __init__(self):
                super().__init__(flags={"point": [22, 34], "room_text": anchor_text})
                self.alias_injected = False

            async def call(self, method, params, **kw):
                if method == "Runtime.callFunctionOn" and params["functionDeclaration"] == _BUTTON_RELEASE_HIT:
                    self.calls.append((method, params, kw.get("session", False)))
                    val = eval_real_release_hit(params["arguments"][0]["value"], self.alias_injected)
                    if val is None:
                        return {"result": {"type": "object", "subtype": "null"}}
                    return {"result": {"type": "object", "value": val}}
                return await super().call(method, params, **kw)

        for inject_postpress in (False, True):
            with self.subTest(inject_postpress=inject_postpress):
                self.state = {"open": True, "stage": False, "send": False, "close": False}
                self.trace = []
                w = RealReleaseWire()
                d = NativeDotDriver(
                    w, url=URL, target_sha256=DIGEST, message="wake",
                    payload_sha256=hashlib.sha256(b"wake").hexdigest(),
                    revalidate_owner=lambda: None,
                    opening=lambda: self.state["open"],
                    staging=lambda doc, refs: self.state["stage"] and refs == ("visited",),
                    sending=lambda doc, refs: self.state["send"] and refs == ("visited",),
                    cleanup=lambda doc: self.state["close"],
                    room_scope=room, revalidate_room=lambda: room,
                )
                blank = await d.create_owned_blank(self.trace.append)
                doc = await d.navigate_owned_dot(blank)
                refs = await d.snapshot_refs(doc)
                btn = await self.stage(d, doc, refs)
                self.state["send"] = True
                hit = await d.revalidate_hit(doc, btn, refs)
                if inject_postpress:
                    w.on_press = lambda wire, _params: setattr(wire, "alias_injected", True)
                    with self.assertRaisesRegex(ExactTargetError, "CDP_DOT_RELEASE_UNVERIFIED"):
                        await d.click_once(doc, hit)
                    self.assertEqual(self._mouse_events(w), [("mousePressed", (22, 34))])
                    self.assertEqual(self._button_eval_count(w), 1)
                    with self.assertRaises(ValueError):
                        await d.click_once(doc, hit)
                else:
                    await d.click_once(doc, hit)
                    self.assertEqual(self._mouse_events(w), [("mousePressed", (22, 34)), ("mouseReleased", (22, 34))])

    def test_release_hit_script_real_dom_rejects_same_node_mutation_and_account_or_room_drift(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js not installed")
        anchor_ref = "Sentinel_" + "0" * 32
        anchor_full = "1" * 32 + "~" + "2" * 32 + "~CalpicoMessage~" + anchor_ref
        program = r"""
const releaseHit = eval('(' + input.releaseHit + ')');
const assertEq = (a, b, msg) => {
  if (JSON.stringify(a) !== JSON.stringify(b))
    throw Error(`${msg}: expected ${JSON.stringify(b)}, got ${JSON.stringify(a)}`);
};
const splitSelector = (sel, sep) => {
  const parts = []; let depth = 0, quote = null, cur = '';
  for (let i = 0; i < sel.length; i++) {
    const ch = sel[i];
    if (quote) { cur += ch; if (ch === quote && sel[i - 1] !== '\\') quote = null; continue; }
    if (ch === '"' || ch === "'") { quote = ch; cur += ch; continue; }
    if (ch === '(' || ch === '[') { depth++; cur += ch; continue; }
    if (ch === ')' || ch === ']') { depth--; cur += ch; continue; }
    if (depth === 0 && ((sep === ',' && ch === ',') || (sep === ' ' && /\s/.test(ch)))) {
      if (cur.trim()) parts.push(cur.trim()); cur = ''; continue;
    }
    cur += ch;
  }
  if (cur.trim()) parts.push(cur.trim());
  return parts;
};
const matchCompound = (el, compound) => {
  if (!el || el.nodeType !== 1) return false;
  let i = 0, n = compound.length;
  while (i < n) {
    const ch = compound[i];
    if (ch === '*') { i++; continue; }
    if (ch === '.') { let j = i + 1; while (j < n && /[A-Za-z0-9_-]/.test(compound[j])) j++; if (!el._classes.has(compound.slice(i + 1, j))) return false; i = j; continue; }
    if (ch === '#') { let j = i + 1; while (j < n && /[A-Za-z0-9_-]/.test(compound[j])) j++; if (el.id !== compound.slice(i + 1, j)) return false; i = j; continue; }
    if (ch === '[') {
      let j = i + 1, quote = null;
      while (j < n) { if (quote) { if (compound[j] === quote && compound[j - 1] !== '\\') quote = null; } else if (compound[j] === '"' || compound[j] === "'") quote = compound[j]; else if (compound[j] === ']') break; j++; }
      const expr = compound.slice(i + 1, j).trim();
      const m = /^([A-Za-z0-9_-]+)(?:\s*(\^=|\*=|=)\s*(?:"([^"]*)"|'([^']*)'|([^\s\]]+))(?:\s+([iI]))?)?$/.exec(expr);
      if (!m) throw Error('unsupported attr: ' + expr);
      const val = el.getAttribute(m[1]);
      if (val === null) return false;
      if (m[2]) {
        let want = m[3] ?? m[4] ?? m[5] ?? '', actual = val;
        if (m[6]) { want = want.toLowerCase(); actual = actual.toLowerCase(); }
        if (m[2] === '=' && actual !== want) return false;
        if (m[2] === '^=' && !actual.startsWith(want)) return false;
        if (m[2] === '*=' && !actual.includes(want)) return false;
      }
      i = j + 1; continue;
    }
    if (ch === ':') {
      let j = i + 1; while (j < n && /[A-Za-z0-9_-]/.test(compound[j])) j++;
      const pseudo = compound.slice(i + 1, j);
      if (compound[j] === '(') {
        let k = j + 1, depth = 1, quote = null;
        while (k < n && depth > 0) { if (quote) { if (compound[k] === quote && compound[k - 1] !== '\\') quote = null; } else if (compound[k] === '"' || compound[k] === "'") quote = compound[k]; else if (compound[k] === '(') depth++; else if (compound[k] === ')') depth--; k++; }
        const inner = compound.slice(j + 1, k - 1).trim();
        if (pseudo === 'not' && matchSelector(el, inner)) return false;
        else if (pseudo === 'has' && !el.querySelector(inner)) return false;
        else if (pseudo === 'is' && !matchSelector(el, inner)) return false;
        i = k; continue;
      }
      if (pseudo === 'disabled' && !el.disabled) return false;
      i = j; continue;
    }
    let j = i; while (j < n && /[A-Za-z0-9_-]/.test(compound[j])) j++;
    if (el.tagName !== compound.slice(i, j).toUpperCase()) return false;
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
const matchSelector = (el, sel) => splitSelector(sel, ',').some(p => matchComplex(el, p));
class TextNode { constructor(t) { this.nodeType = 3; this.textContent = t; this.parentElement = null; } }
class ElementNode {
  constructor(tag, attrs = {}, style = {}) {
    this.nodeType = 1; this.tagName = tag.toUpperCase(); this._attrs = {}; this._classes = new Set();
    this.childNodes = []; this.parentElement = null; this.disabled = false; this.files = [];
    this.style = {visibility: 'visible', display: 'block', opacity: '1', pointerEvents: 'auto', contentVisibility: 'visible', ...style};
    this.rect = {left: 0, top: 0, width: 100, height: 24};
    for (const [k, v] of Object.entries(attrs)) this.setAttribute(k, v);
  }
  get id() { return this._attrs.id ?? ''; }
  get isContentEditable() { return this.getAttribute('contenteditable') === 'true'; }
  get isConnected() { let cur = this; while (cur.parentElement) cur = cur.parentElement; return cur === html; }
  setAttribute(k, v) { this._attrs[k] = String(v); if (k === 'class') this._classes = new Set(String(v).split(/\s+/).filter(Boolean)); if (k === 'disabled') this.disabled = true; }
  removeAttribute(k) { delete this._attrs[k]; if (k === 'class') this._classes.clear(); if (k === 'disabled') this.disabled = false; }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this._attrs, k) ? this._attrs[k] : null; }
  appendChild(c) { if (c.parentElement) c.parentElement.removeChild(c); c.parentElement = this; this.childNodes.push(c); return c; }
  removeChild(c) { const idx = this.childNodes.indexOf(c); if (idx >= 0) { this.childNodes.splice(idx, 1); c.parentElement = null; } return c; }
  replaceChildren(...ns) { for (const o of [...this.childNodes]) this.removeChild(o); for (const n of ns) this.appendChild(n); }
  get textContent() { return this.childNodes.map(c => c.textContent).join(''); }
  set textContent(v) { this.replaceChildren(...(v === '' ? [] : [new TextNode(String(v))])); }
  contains(o) { for (let c = o; c; c = c.parentElement) if (c === this) return true; return false; }
  matches(s) { return matchSelector(this, s); }
  closest(s) { for (let c = this; c; c = c.parentElement) if (matchSelector(c, s)) return c; return null; }
  querySelectorAll(s) { const out = []; const walk = n => { for (const c of n.childNodes) if (c.nodeType === 1) { if (matchSelector(c, s)) out.push(c); walk(c); } }; walk(this); return out; }
  querySelector(s) { return this.querySelectorAll(s)[0] ?? null; }
  getClientRects() { for (let c = this; c; c = c.parentElement) if (c.style.display === 'none' || c.getAttribute('hidden') !== null) return []; return this.rect.width > 0 && this.rect.height > 0 ? [this.rect] : []; }
  getBoundingClientRect() { return this.rect; }
}
const el = (t, a = {}, ch = [], st = {}) => { const n = new ElementNode(t, a, st); for (const c of ch) n.appendChild(typeof c === 'string' ? new TextNode(c) : c); return n; };
const html = el('html'); html.clientWidth = 800; html.clientHeight = 600;
const body = el('body'); html.appendChild(body);
const thread = el('main', {'data-codex-composer-reference-drop-target': ''});
const list = el('div', {class: 'message-list'});
const anchorTextEl = el('div', {class: 'message-text', 'data-dot-selectable-message': 'true'}, ['owner-room-anchor']);
const anchorBody = el('div', {class: 'message-body', 'data-message-id': input.anchorFull}, [anchorTextEl]);
const anchorRow = el('article', {class: 'message-row self', 'data-message-id': input.anchorFull}, [anchorBody]);
list.appendChild(anchorRow);
// Unrelated noncanonical history row must NOT cause _BUTTON_RELEASE_HIT to run a full inventory scan.
list.appendChild(el('article', {class: 'message-row'}, [el('div', {'data-message-id': 'unrelated-history-node'})]));
const root = el('div', {'data-dot-composer': ''});
const editor = el('div', {contenteditable: 'true', role: 'textbox', 'aria-multiline': 'true'}, [input.args.text]);
editor.rect = {left: 10, top: 100, width: 200, height: 30};
const sendBtn = el('button', {type: 'button', 'data-testid': 'send-button'});
sendBtn.rect = {left: 12, top: 24, width: 20, height: 20};
root.appendChild(editor); root.appendChild(sendBtn);
thread.appendChild(list); thread.appendChild(el('div', {class: 'composer-wrap'}, [root]));
body.appendChild(thread);

globalThis.window = globalThis;
globalThis.top = globalThis;
globalThis.location = {href: input.args.url};
Object.defineProperty(globalThis, 'performance', {value: {timeOrigin: input.args.documentClock}, configurable: true});
globalThis.getComputedStyle = n => n.style;
globalThis.document = {
  documentElement: html, body,
  querySelectorAll: s => html.querySelectorAll(s),
  querySelector: s => html.querySelector(s),
  elementFromPoint: (x, y) => (x === 22 && y === 34 ? sendBtn : null),
};

// 1. Generic route returns exact [22, 34] and never leaks room anchor text.
assertEq(releaseHit.call(sendBtn, input.args), [22, 34], 'generic release hit succeeds');

// 2. React reuses SAME DOM button node and mutates marker from send-button -> stop-button or attachment.
sendBtn.setAttribute('data-testid', 'stop-button');
assertEq(releaseHit.call(sendBtn, input.args), null, 'same-node send->stop mutation rejected');
sendBtn.setAttribute('data-testid', 'attach-file-button');
sendBtn.setAttribute('aria-label', 'Attach');
assertEq(releaseHit.call(sendBtn, input.args), null, 'same-node send->attach mutation rejected');
sendBtn.removeAttribute('aria-label');
sendBtn.setAttribute('data-testid', 'send-button');
assertEq(releaseHit.call(sendBtn, input.args), [22, 34], 'restored send marker passes');

// 3. Staged payload drift post-press rejected.
editor.textContent = 'mutated payload';
assertEq(releaseHit.call(sendBtn, input.args), null, 'staged payload mutation rejected');
editor.textContent = input.args.text;

// 4. Literal provider account route checks live DOM [data-account-id].
const acctArgs = {...input.args, account_id: 'acct-owner-1'};
assertEq(releaseHit.call(sendBtn, acctArgs), null, 'missing literal account marker rejected');
const acctEl = el('div', {'data-account-id': 'acct-owner-1'});
body.appendChild(acctEl);
assertEq(releaseHit.call(sendBtn, acctArgs), [22, 34], 'matching literal account marker passes');
acctEl.setAttribute('data-account-id', 'acct-other');
assertEq(releaseHit.call(sendBtn, acctArgs), null, 'drifted literal account marker rejected');
body.removeChild(acctEl);

// 5. A03 room mode requires 0 [data-account-id] markers AND live canonical room anchor row.
const roomArgs = {...input.args, a03OwnerRoomMode: true, ownerUserRef: input.anchorRef};
const roomOk = {point: [22, 34], anchorText: 'owner-room-anchor'};
assertEq(releaseHit.call(sendBtn, roomArgs), roomOk, 'room mode release hit verifies anchor');
body.appendChild(el('div', {'data-account-id': 'acct-unexpected'}));
assertEq(releaseHit.call(sendBtn, roomArgs), null, 'room mode rejects injected DOM account marker');
body.removeChild(body.childNodes[body.childNodes.length - 1]);
anchorRow.removeAttribute('class');
anchorRow.setAttribute('class', 'message-row');
assertEq(releaseHit.call(sendBtn, roomArgs), null, 'room mode rejects anchor losing .self');
anchorRow.setAttribute('class', 'message-row self');
anchorRow.setAttribute('data-dot-message', '');
assertEq(releaseHit.call(sendBtn, roomArgs), null, 'room mode rejects contradictory anchor author');
anchorRow.removeAttribute('data-dot-message');

// 5a. Legitimate same-anchor loaded/loading image decorations + exact native same-room reply-chain navigation remain allowed.
const makeSameRoomId = hex => '1'.repeat(32) + '~' + '2'.repeat(32) + '~CalpicoMessage~Sentinel_' + hex;
const makeForeignRoomId = hex => '9'.repeat(32) + '~' + '8'.repeat(32) + '~CalpicoMessage~Sentinel_' + hex;
const imgUuid = '11111111-2222-3333-4444-555555555555';
const loadedImg = el('button', {
  type: 'button', class: 'attachment-image-card attachment-image-trigger',
  'data-message-id': input.anchorFull, 'data-attachment-id': imgUuid,
  'data-action': 'open-image', 'data-message-image': 'original',
}, ['img']);
const loadingImg = el('div', {
  class: 'attachment-image-card attachment-image-loading',
  role: 'img', 'aria-busy': 'true',
  'data-message-id': input.anchorFull, 'data-attachment-id': imgUuid,
});
const anchorAttachSurface = el('div', {class: 'message-surface'}, [loadedImg, loadingImg]);
const anchorAttachList = el('div', {class: 'attachment-list'}, [anchorAttachSurface]);
anchorBody.appendChild(anchorAttachList);
const otherSelfFull = makeSameRoomId('1'.repeat(32));
const otherSelfBody = el('div', {class: 'message-body', 'data-message-id': otherSelfFull}, [
  el('div', {class: 'message-text', 'data-dot-selectable-message': 'true'}, ['later owner turn']),
]);
const selfReplyNav = el('button', {
  type: 'button', class: 'reply-reference reply-chain-reference',
  'data-message-id': input.anchorFull,
}, ['reply preview']);
const otherSelfRow = el('article', {class: 'message-row self', 'data-message-id': otherSelfFull}, [selfReplyNav, otherSelfBody]);
const otherAsstFull = makeSameRoomId('2'.repeat(32));
const otherAsstBody = el('div', {class: 'message-body', 'data-message-id': otherAsstFull}, [
  el('div', {class: 'message-text'}, ['assistant reply']),
]);
const asstReplyNav = el('button', {
  type: 'button', class: 'reply-reference reply-chain-reference',
  'data-message-id': input.anchorFull,
}, ['assistant reply preview']);
const otherAsstRow = el('article', {class: 'message-row', 'data-dot-message': '', 'data-message-id': otherAsstFull}, [asstReplyNav, otherAsstBody]);
list.appendChild(otherSelfRow);
list.appendChild(otherAsstRow);
assertEq(releaseHit.call(sendBtn, roomArgs), roomOk, 'same-anchor loaded/loading images and same-room canonical reply-chain nav allowed');

// 5b. Stray / forged / foreign / projected / turn-id / duplicate-body / spoofed nav & cross-row image aliases -> null.
const withChild = (parent, node, fn) => {
  parent.appendChild(node);
  try { fn(); } finally { parent.removeChild(node); }
};
for (const [label, parent, node] of [
  ['stray-div-outside-row-full-id', body, el('div', {'data-message-id': input.anchorFull}, ['alias'])],
  ['stray-div-inside-anchor-row-full-id', anchorRow, el('div', {'data-message-id': input.anchorFull}, ['alias'])],
  ['projected-data-message-id-outside-row', body, el('div', {'data-message-id': input.anchorRef}, ['proj'])],
  ['projected-data-message-id-inside-row', anchorBody, el('span', {'data-message-id': input.anchorRef}, ['proj'])],
  ['full-data-turn-id-stray', body, el('div', {'data-turn-id': input.anchorFull}, ['turn'])],
  ['projected-data-turn-id-stray', body, el('div', {'data-turn-id': input.anchorRef}, ['turn'])],
  ['foreign-room-full-id-same-ref-div', body, el('div', {'data-message-id': makeForeignRoomId('0'.repeat(32))}, ['foreign'])],
  ['foreign-room-full-id-same-ref-row', list, el('article', {class: 'message-row self', 'data-message-id': makeForeignRoomId('0'.repeat(32))}, [
    el('div', {class: 'message-body', 'data-message-id': makeForeignRoomId('0'.repeat(32))}, [
      el('div', {class: 'message-text', 'data-dot-selectable-message': 'true'}, ['owner-room-anchor']),
    ]),
  ])],
  ['cross-prefix-forged-alias', body, el('div', {'data-message-id': 'forged~prefix~CalpicoMessage~' + input.anchorRef}, ['forged'])],
  ['stray-duplicate-message-body-outside-row', body, el('div', {class: 'message-body', 'data-message-id': input.anchorFull}, ['dup body'])],
  ['stray-duplicate-message-body-inside-anchor', anchorRow, el('div', {class: 'message-body'}, ['dup body'])],
  ['non-article-message-row-self-alias', list, el('div', {class: 'message-row self', 'data-message-id': input.anchorFull}, ['div row'])],
  ['spoof-nav-outside-row', list, el('button', {type: 'button', class: 'reply-reference reply-chain-reference', 'data-message-id': input.anchorFull}, ['outside'])],
  ['spoof-nav-self-referencing-anchor', anchorRow, el('button', {type: 'button', class: 'reply-reference reply-chain-reference', 'data-message-id': input.anchorFull}, ['self'])],
  ['spoof-nav-inside-host-body', otherAsstBody, el('button', {type: 'button', class: 'reply-reference reply-chain-reference', 'data-message-id': input.anchorFull}, ['inside'])],
  ['spoof-nav-wrong-tag', otherAsstRow, el('div', {class: 'reply-reference reply-chain-reference', 'data-message-id': input.anchorFull}, ['div nav'])],
  ['spoof-nav-wrong-button-type', otherAsstRow, el('button', {type: 'submit', class: 'reply-reference reply-chain-reference', 'data-message-id': input.anchorFull}, ['submit'])],
  ['spoof-nav-with-data-turn-id', otherAsstRow, el('button', {type: 'button', class: 'reply-reference reply-chain-reference', 'data-message-id': input.anchorFull, 'data-turn-id': input.anchorRef}, ['turn'])],
  ['spoof-nav-arbitrary-asst-button', otherAsstRow, el('button', {type: 'button', 'data-message-id': input.anchorFull}, ['deco btn'])],
  ['spoof-nav-unmarked-host-row', list, el('article', {class: 'message-row', 'data-message-id': makeSameRoomId('3'.repeat(32))}, [
    el('button', {type: 'button', class: 'reply-reference reply-chain-reference', 'data-message-id': input.anchorFull}, ['nav']),
    el('div', {class: 'message-body', 'data-message-id': makeSameRoomId('3'.repeat(32))}, ['body']),
  ])],
  ['spoof-nav-unid-decorated-asst-row', list, el('article', {class: 'message-row', 'data-dot-message': ''}, [
    el('button', {type: 'button', class: 'reply-reference reply-chain-reference', 'data-message-id': input.anchorFull}, ['nav']),
    el('div', {class: 'message-body'}, ['body']),
  ])],
  ['spoof-nav-marker-on-button-only', list, el('article', {class: 'message-row', 'data-message-id': makeSameRoomId('4'.repeat(32))}, [
    el('button', {type: 'button', class: 'reply-reference reply-chain-reference', 'data-dot-message': '', 'data-message-id': input.anchorFull}, ['nav']),
    el('div', {class: 'message-body', 'data-message-id': makeSameRoomId('4'.repeat(32))}, ['body']),
  ])],
  ['spoof-nav-foreign-room-host-row', list, el('article', {class: 'message-row', 'data-dot-message': '', 'data-message-id': makeForeignRoomId('5'.repeat(32))}, [
    el('button', {type: 'button', class: 'reply-reference reply-chain-reference', 'data-message-id': input.anchorFull}, ['nav']),
    el('div', {class: 'message-body', 'data-message-id': makeForeignRoomId('5'.repeat(32))}, ['body']),
  ])],
  ['wrong-wrapper-image-in-anchor', anchorBody, el('div', {class: 'message-decoration'}, [
    el('button', {type: 'button', class: 'attachment-image-card attachment-image-trigger', 'data-message-id': input.anchorFull, 'data-attachment-id': imgUuid, 'data-action': 'open-image', 'data-message-image': 'original'}),
  ])],
  ['wrong-tag-loading-image', anchorAttachSurface, el('span', {class: 'attachment-image-card attachment-image-loading', role: 'img', 'aria-busy': 'true', 'data-message-id': input.anchorFull, 'data-attachment-id': imgUuid})],
  ['wrong-action-loaded-image', anchorAttachSurface, el('button', {type: 'button', class: 'attachment-image-card attachment-image-trigger', 'data-message-id': input.anchorFull, 'data-attachment-id': imgUuid, 'data-action': 'jump-reply', 'data-message-image': 'original'})],
  ['non-uuid-attachment-image', anchorAttachSurface, el('button', {type: 'button', class: 'attachment-image-card attachment-image-trigger', 'data-message-id': input.anchorFull, 'data-attachment-id': 'not-a-uuid', 'data-action': 'open-image', 'data-message-image': 'original'})],
  ['nested-id-in-valid-image', loadedImg, el('span', {'data-message-id': 'nested-id'})],
  ['cross-row-loaded-image', otherSelfBody, el('div', {class: 'attachment-list'}, [
    el('div', {class: 'message-surface'}, [
      el('button', {type: 'button', class: 'attachment-image-card attachment-image-trigger', 'data-message-id': input.anchorFull, 'data-attachment-id': imgUuid, 'data-action': 'open-image', 'data-message-image': 'original'}),
    ]),
  ])],
  ['cross-row-loading-image', otherAsstBody, el('div', {class: 'attachment-list'}, [
    el('div', {class: 'message-surface'}, [
      el('div', {class: 'attachment-image-card attachment-image-loading', role: 'img', 'aria-busy': 'true', 'data-message-id': input.anchorFull, 'data-attachment-id': imgUuid}),
    ]),
  ])],
]) {
  withChild(parent, node, () => {
    assertEq(releaseHit.call(sendBtn, roomArgs), null, `room mode rejects ${label}`);
  });
}

// Contradictory data-turn-id on canonical row, body, image, or reply nav -> null.
for (const [label, target, val] of [
  ['anchor-row-turn-id-full', anchorRow, input.anchorFull],
  ['anchor-row-turn-id-unrelated', anchorRow, 'unrelated-turn'],
  ['anchor-body-turn-id-projected', anchorBody, input.anchorRef],
  ['loaded-image-turn-id', loadedImg, input.anchorRef],
  ['reply-nav-turn-id', asstReplyNav, input.anchorRef],
]) {
  target.setAttribute('data-turn-id', val);
  assertEq(releaseHit.call(sendBtn, roomArgs), null, `room mode rejects ${label}`);
  target.removeAttribute('data-turn-id');
}
assertEq(releaseHit.call(sendBtn, roomArgs), roomOk, 'room mode recovers after alias removals');

// Generic mode remains completely unaffected by stray anchor alias.
withChild(body, el('div', {'data-message-id': input.anchorFull}, ['alias']), () => {
  assertEq(releaseHit.call(sendBtn, input.args), [22, 34], 'generic mode unchanged by stray anchor alias');
});

list.removeChild(otherAsstRow);
list.removeChild(otherSelfRow);
anchorBody.removeChild(anchorAttachList);
list.removeChild(anchorRow);
assertEq(releaseHit.call(sendBtn, roomArgs), null, 'room mode rejects missing anchor row');
"""
        payload = json.dumps({
            "releaseHit": _BUTTON_RELEASE_HIT,
            "anchorRef": anchor_ref,
            "anchorFull": anchor_full,
            "args": {
                **dot._ARGS, "url": URL, "text": "wake", "documentClock": 222.0,
                "project": False, "dotTarget": True, "nativeProjectSend": True,
                "priorRefs": [anchor_ref],
            },
        })
        proc = subprocess.run(
            [node, "-e", "const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n" + program],
            input=payload, text=True, capture_output=True, check=False, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"node failed:\n{proc.stderr}\n{proc.stdout}")
