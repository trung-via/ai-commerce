import hashlib
import unittest
from unittest.mock import patch
from ai_commerce.wakehub_cdp.cdp_exact_dot_effect import NativeDotDriver, dot

URL = "https://chatgpt.com/dots/" + "a"*64 + "~" + "b"*32
DIGEST = hashlib.sha256(URL.encode()).hexdigest()
CONTEXT, OLD, NEW, SESSION, FRAME, LOADER_A, LOADER_B = [c*32 for c in "1234567"]


class Wire:
    def __init__(self, *, flags=None):
        self.calls=[]; self.session=None; self.attaching=None; self.attach_event=None
        self.url=None; self.loader=LOADER_A; self.clock=111.0; self.flags = flags or {}
        self.broken=False; self.closed=False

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
                value={"type":"object","subtype":"node","objectId":"object-1"}
            elif dot._DOT_INSERT in exp:
                assert params["throwOnSideEffect"] is False and "contextId" not in params
                value={"type":"string","value":self.flags.get("insert_result","DOT_INSERT_STAGED_EXACT")}
            elif dot._DOT_PROVE in exp:
                value={"type":"string","value":"original"}
            elif dot._DOT_ASSISTANT_RESEARCH in exp:
                value={"type":"object","value":{"status":"COMPLETE"}}
            elif dot._DOT_CHECK in exp:
                assert params["throwOnSideEffect"] is False and params["contextId"] == 7
                value={"type":"object","subtype":"array","value":["visited"]}
            elif dot._DOT_DRAFT_PRESENT in exp or dot._DOT_CLEANUP_BLANK_SAFE in exp:
                value={"type":"boolean","value":dot._DOT_CLEANUP_BLANK_SAFE in exp}
            else:
                raise AssertionError("unknown fixed synthetic script")
            return {"result":value}
        if method=="Runtime.callFunctionOn":
            assert params["objectId"]=="object-1"
            assert dot._DOT_NATIVE_BUTTON_CURRENT in params["functionDeclaration"]
            point = [4,5] if not self.flags.get("occluded") else None
            return {"result":{"type":"object","value":point}}
        if method=="Input.dispatchMouseEvent":
            if self.flags.get("lost_press") and params["type"]=="mousePressed":
                raise TimeoutError()
            if self.flags.get("drift_after_press") and params["type"]=="mousePressed":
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

    async def test_insert_failure_never_unlocks_button(self):
        d,w,doc,refs=await self.prepare({"insert_result":"DOT_INSERT_COMMAND_UNKNOWN"})
        self.state["stage"]=True
        self.assertEqual(await d.insert(doc,refs),"DOT_INSERT_COMMAND_UNKNOWN")
        with self.assertRaisesRegex(ValueError,"SEND_BLOCKED"):
            await d.await_native_button(doc,refs)
        self.assertFalse(any(m=="Input.dispatchMouseEvent" for m,_,_ in w.calls))
