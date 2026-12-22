import hashlib
from contextlib import asynccontextmanager, redirect_stderr
from io import StringIO
from dataclasses import dataclass, replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from ai_commerce.wakehub_runtime import runner


@dataclass(frozen=True)
class Saved:
    phase: str = "PRE_SEND"
    selection: str = "s"
    payload_sha256: str = hashlib.sha256(b"wake").hexdigest()
    dot_target_sha256: str = runner.cdp_doorbell._OWNER_DOT_URL_SHA256
    opening: bool = False
    document: str | None = None
    cdp_target_id: str | None = None
    cdp_context_id: str | None = None
    cdp_frame_id: str | None = None
    cdp_loader_id: str | None = None
    browser: tuple | None = None
    native_staging: bool = False
    prior_refs: tuple = ()
    user_turn_ref: str | None = None


class NativeExactDotRunnerTests(TestCase):
    def run_fixture(self, *, lane="generic", fail=None):
        browser=("b"*64,"c"*64,1)
        state=[Saved()]
        actions=[]
        url="explicit-owner-dot"
        request=SimpleNamespace(canonical_bytes=b"wake",event_key="event")
        doc=SimpleNamespace(target_id="T",context_id="C",document="a"*64,frame_id="a"*32,loader_id="b"*32)
        blank=SimpleNamespace(target_id="T",context_id="C",document="b"*64)
        packet=object()
        txn=object()

        class Driver:
            async def create_owned_blank(self, record):
                assert cfg["opening"]()
                record(SimpleNamespace(target_id="T",context_id="C",document=None))
                actions.append("opened")
                if fail=="open":
                    raise OSError()
                return blank
            async def navigate_owned_dot(self, token):
                assert token is blank
                return doc
            async def snapshot_refs(self, token, *, surface_details=False):
                assert token is doc and surface_details
                if fail == "surface":
                    return "DOT_SURFACE_INVENTORY_BODY"
                if fail == "draft":
                    return "DRAFT_PRESENT"
                return ("existing",)
            async def insert(self, token, refs):
                assert token is doc and cfg["staging"](doc.document,refs)
                return "DOT_INSERT_STAGED_EXACT"
            async def await_native_button(self, token, refs):
                if isinstance(fail, str) and fail.startswith("ready:"):
                    self.native_ready_timeout_code=fail.removeprefix("ready:")
                    return None
                return object()
            async def draft_present(self, token):
                assert token is doc
                return True
            async def revalidate_hit(self, token, button, refs):
                assert token is doc and cfg["sending"](doc.document,refs)
                return None if fail=="hit" else object()
            async def click_once(self, token, hit):
                actions.append("click")
                if fail=="click":
                    raise OSError()
            async def prove_user(self, token, refs):
                if fail=="click":
                    return "AMBIGUOUS DOT TURN"
                return "actual-ref"
            async def close_if_exact_owned(self, token, **kw):
                assert cfg["cleanup"](token.document)
                if fail == "draft" and kw.get("require_no_draft"):
                    actions.append("wait_draft")
                    return "WAIT_DRAFT"
                actions.append("close")
            async def read_original_a10(self, token, ref):
                if fail=="readback":
                    return runner.cdp_doorbell.LocalUISendResult("A10_RESEARCH_RESPONSE_PENDING")
                return runner.cdp_doorbell.LocalUISendResult(
                    runner._UI_TURN_OBSERVED, staged=True, turn_ref=ref, document=doc.document,
                    dot_target_sha256=state[0].dot_target_sha256,
                    assistant_research=runner.cdp_doorbell.DotAssistantObservation(
                        "request","event",None,None,b"{}","a"*64,doc.document,None,ref,
                        _token=runner.cdp_doorbell._ASSISTANT_OBSERVATION_TOKEN,kind="A10_RESEARCH"))
        cfg={}
        @asynccontextmanager
        async def driver(**kwargs):
            cfg.update(kwargs)
            cfg["revalidate"]()
            yield Driver()
        def write(tx,p,s):
            assert tx is txn and p is packet
            state[0]=s
        def complete(tx,p,s,obs):
            assert state[0]==s and obs.turn_ref=="actual-ref"
            actions.append("committed")
            state[0]=replace(s,phase="UI_TURN_OBSERVED")
        def a10_commit(tx,rt,p,s,preview,key,obs,**kw):
            complete(tx,p,s,obs)
            return runner.Result("BRAIN_CORRELATED","DONE","LOCAL_PRODUCTION")

        with patch.object(runner,"_exact_dot_saved",side_effect=lambda *_:state[0]), \
             patch.object(runner,"_write_project_wake",side_effect=write), \
             patch.object(runner,"_complete_project_wake",side_effect=complete), \
             patch.object(runner,"_commit_a10_research_result",side_effect=a10_commit), \
             patch.object(runner,"_read_dot_target_env",return_value=(url,None)), \
             patch("ai_commerce.wakehub_cdp.cdp_exact_dot_effect.open_native_dot_driver",driver), \
             patch.object(runner.cdp_doorbell,"_PROJECT_POLL_SECONDS",0), \
             patch.object(runner.cdp_doorbell,"_PROJECT_READY_SECONDS",.02), \
             patch.object(runner.cdp_doorbell,"_PROJECT_USER_OBSERVE_SECONDS",.05):
            result, admitted = runner._deliver_fresh_exact_dot(
                txn,packet,state[0],request,browser,frozenset(),url,guard=lambda:None,
                guard_connected=lambda:None,close_guard=lambda:True,evidence="LOCAL_PRODUCTION",
                a10_preview={"request_sha256":"request"} if lane=="A10" else None,
                a03_expected=object() if lane=="A03" else None,
            )
        self.assertTrue(admitted)
        return result,state[0],actions

    def test_surface_detail_stays_pre_send_without_staging_or_click(self):
        log = StringIO()
        with redirect_stderr(log):
            result,saved,actions=self.run_fixture(fail="surface")
        self.assertIn("T04_DOT_SURFACE_INVENTORY_BODY=", log.getvalue())
        self.assertNotIn("T04_DOT_SURFACE_THREAD=", log.getvalue())
        self.assertEqual((result.status,result.code),("HOLD","PROJECT_SURFACE_UNVERIFIED"))
        self.assertEqual((saved.phase,saved.native_staging,actions),("PRE_SEND",False,["opened","close"]))

    def test_stale_draft_in_preflight_holds_draft_present_without_staging_click_or_close(self):
        log = StringIO()
        with redirect_stderr(log):
            result, saved, actions = self.run_fixture(fail="draft")
        self.assertEqual((result.status, result.code), ("HOLD", "DRAFT_PRESENT"))
        self.assertEqual((saved.phase, saved.native_staging, actions), ("PRE_SEND", False, ["opened", "wait_draft"]))
        self.assertNotIn("T04_DOT_SURFACE_EDITOR_BLOCKED=", log.getvalue())

    def test_ready_timeout_diagnostic_preserves_pre_send_staging_and_no_click(self):
        for lane in ("generic", "A10", "A03"):
            for detail, emitted in (
                    ("SEND_BUTTON_DISABLED", "SEND_BUTTON_DISABLED"),
                    ("DOT_SURFACE_INVENTORY_BODY", "DOT_SURFACE_INVENTORY_BODY"),
                    ("READY", "LATE_READY"),
                    ("private text", None)):
                with self.subTest(lane=lane, detail=detail):
                    log=StringIO()
                    with redirect_stderr(log):
                        result,saved,actions=self.run_fixture(lane=lane,fail="ready:"+detail)
                    self.assertEqual((result.status,result.code),("HOLD","PROJECT_SEND_READY_TIMEOUT"))
                    self.assertEqual((saved.phase,saved.native_staging,actions),("PRE_SEND",True,["opened"]))
                    self.assertIn("T07_SEND_ENABLED=UNKNOWN",log.getvalue())
                    self.assertIn("T08_CLICK_CALL=UNKNOWN",log.getvalue())
                    self.assertNotIn("private text",log.getvalue())
                    if emitted is None:
                        self.assertNotIn("T07_DOT_READY_TIMEOUT_",log.getvalue())
                    else:
                        self.assertIn("T07_DOT_READY_TIMEOUT_"+emitted+"=",log.getvalue())

    def test_generic_only_closes_after_committed(self):
        result,saved,actions=self.run_fixture()
        self.assertEqual(result.status,"UI_TURN_OBSERVED")
        self.assertEqual(actions,["opened","click","committed","close"])
        self.assertEqual((saved.cdp_target_id,saved.cdp_context_id),("T","C"))

    def test_a10_requires_verified_assistant_before_commit_or_close(self):
        result,saved,actions=self.run_fixture(lane="A10")
        self.assertEqual((result.status,actions),("BRAIN_CORRELATED",["opened","click","committed","close"]))
        result,saved,actions=self.run_fixture(lane="A10",fail="readback")
        self.assertEqual((result.status,saved.user_turn_ref,actions),("UNKNOWN_EFFECT","actual-ref",["opened","click"]))

    def test_a03_witness_remains_pending_and_keeps_tab(self):
        result,saved,actions=self.run_fixture(lane="A03")
        self.assertEqual((result.status,result.code),("HOLD","A03_BRAIN_RESPONSE_PENDING"))
        self.assertEqual((saved.phase,saved.user_turn_ref,actions),("SEND_RESERVED","actual-ref",["opened","click"]))

    def test_post_reservation_failure_never_reverts_durable_phase(self):
        for fail,actions in (("hit",["opened"]),("click",["opened","click"])):
            result,saved,seen=self.run_fixture(fail=fail)
            self.assertEqual((result.status,saved.phase,seen),("UNKNOWN_EFFECT","SEND_RESERVED",actions))
        result,saved,seen=self.run_fixture(fail="open")
        self.assertEqual((result.status,saved.phase,saved.opening,seen),("HOLD","PRE_SEND",True,["opened"]))

    def test_native_reconciliation_attaches_only_persisted_identity_and_original_ref(self):
        browser=("b"*64,"c"*64,1)
        saved=Saved(phase="SEND_RESERVED",opening=True,native_staging=True,browser=browser,
                    cdp_target_id="T",cdp_context_id="C",document="a"*64,cdp_frame_id="a"*32,cdp_loader_id="b"*32,
                    prior_refs=("old",),user_turn_ref="original")
        calls=[]
        request=SimpleNamespace(canonical_bytes=b"wake")
        @asynccontextmanager
        async def attach(**kwargs):
            doc=kwargs["expected"]
            calls.append(("attach",doc.context_id,doc.target_id,doc.document,kwargs["prior_refs"]))
            self.assertEqual(kwargs["revalidate"](),browser[1])
            class ReadOnly:
                async def read_original_a03(self,d,ref):
                    calls.append(("read-original",d.document,ref))
                    return "typed-result"
            yield ReadOnly(),doc
        def never_persist(ref):
            self.fail("existing exact ref must not be replaced")
        with patch.object(runner,"_exact_dot_saved",return_value=saved), \
             patch("ai_commerce.wakehub_cdp.cdp_exact_dot_effect.open_original_dot_readback",attach):
            result=runner._read_reserved_exact_dot(
                object(),object(),saved,request,"owner",guard=lambda:None,browser=browser,
                reply_binding=("req","res"),persist_ref=never_persist,account_id="owner",a03_expected=object())
            self.assertEqual(result,"typed-result")
            with self.assertRaisesRegex(ValueError,"TARGET_PAGE_CHANGED"):
                runner._read_reserved_exact_dot(
                    object(),object(),saved,request,"owner",guard=lambda:None,browser=("q","z",2),
                    reply_binding=("req","res"),persist_ref=never_persist,account_id="owner",a03_expected=object())
        self.assertEqual(calls,[("attach","C","T","a"*64,("old",)),("read-original","a"*64,"original")])



class DelayedExactA10CleanupTests(TestCase):
    def test_only_terminal_exact_row_allows_one_close_and_no_send(self):
        @dataclass(frozen=True)
        class Row(Saved):
            _withdrawn_scope: object = None
            a10_virgin_continuation_sha256: str | None = None
            delivery_reason: tuple | None = None
            turn_ref: str | None = None

        browser = ("b"*64, "c"*64, 1)
        sent = Row(phase="SEND_RESERVED", selection=SimpleNamespace(account_id=None),
                   opening=True, document="a"*64, cdp_target_id="1"*32, cdp_context_id="2"*32,
                   cdp_frame_id="3"*32, cdp_loader_id="4"*32, browser=browser,
                   native_staging=True, user_turn_ref="actual-ref")
        terminal = replace(sent, phase="UI_TURN_OBSERVED", turn_ref="actual-ref", user_turn_ref=None)
        txn, packet = object(), object()
        request = SimpleNamespace(canonical_bytes=b"wake", event_key="clean")
        url = "owned-dot"
        success = runner.Result("BRAIN_CORRELATED", "A10_RESEARCH_A03_ACCEPTED", "LOCAL_PRODUCTION")
        uncertain = replace(success, status="UNKNOWN_EFFECT")
        calls = []
        state = [sent]

        @asynccontextmanager
        async def driver(**opts):
            doc = opts["expected"]
            assert (doc.target_id, doc.context_id, doc.frame_id, doc.loader_id, doc.document) == (
                sent.cdp_target_id, sent.cdp_context_id, sent.cdp_frame_id, sent.cdp_loader_id, sent.document)
            assert opts["revalidate"]() == browser[1]
            assert not any(k in opts for k in ("opening", "staging", "sending", "read_a10", "read_a03"))

            async def close(pin, **kw):
                assert pin is doc and kw["allow_blank"] is False and kw["require_no_draft"] is True
                assert opts["terminal_cleanup"](doc.document)
                calls.append("close")
                return "CLOSED"

            yield SimpleNamespace(close_if_exact_owned=close), doc

        with patch.object(runner, "_exact_dot_saved", side_effect=lambda *_: state[0]), \
                patch.object(runner, "_read_dot_target_env", return_value=(url, None)), \
                patch("ai_commerce.wakehub_cdp.cdp_exact_dot_effect.open_original_dot_readback", driver):
            def attempt(result=success, close_guard=lambda: True):
                runner._cleanup_committed_exact_a10(
                    txn, packet, sent, request, url, guard=lambda: None, browser=browser,
                    close_guard=close_guard, committed=result,
                )

            attempt()  # Durable row is still SEND_RESERVED.
            state[0] = terminal
            attempt(result=uncertain)  # Result is not BRAIN_CORRELATED.
            attempt(close_guard=lambda: False)
            state[0] = replace(terminal, cdp_loader_id="5"*32)
            attempt()  # Committed row no longer equals frozen ownership.
            self.assertEqual(calls, [])
            state[0] = terminal
            attempt()
            self.assertEqual(calls, ["close"])
