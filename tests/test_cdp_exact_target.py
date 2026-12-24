"""Offline protocol fixtures: no actual Chrome or network."""
from contextlib import asynccontextmanager
import asyncio
import json
from functools import wraps

import unittest
from unittest.mock import patch

from ai_commerce.wakehub_cdp import cdp_exact_target as cdp

TARGET = "a" * 32
CONTEXT = "b" * 32
GENERATION = "c" * 32
SESSION = "d" * 32
OTHER = "e" * 32
URL = "https://chatgpt.com/dots/" + "0" * 64 + "~" + "1" * 32
BROWSER = "ws://127.0.0.1:9444/devtools/browser/00000000-0000-0000-0000-000000000001"


class Fixture:
    def __init__(self, change=None):
        self.change = change
        self.calls = []
        self.messages = []
        self.closed = False
        self.generation = GENERATION

    @asynccontextmanager
    async def connect(self, url, **args):
        assert url == BROWSER and args["proxy"] is None and args["max_size"] == cdp._MAX_SNAPSHOT_WIRE
        try:
            yield self
        finally:
            self.closed = True

    async def send(self, raw):
        msg = json.loads(raw)
        self.calls.append(msg)
        method = msg["method"]
        rep = {k: msg[k] for k in ("id", "sessionId") if k in msg}
        if method == "Target.getTargetInfo":
            rep["result"] = {"targetInfo": {"type": "page", "targetId": TARGET,
                                           "browserContextId": CONTEXT, "url": URL}}
        elif method == "Target.attachToTarget":
            self.messages.append(json.dumps({"method": "Target.attachedToTarget", "params": {
                "sessionId": SESSION, "targetInfo": {"type": "page", "targetId": TARGET},
                "waitingForDebugger": False,
            }}))
            rep["result"] = {"sessionId": SESSION}
        elif method == "Page.getFrameTree":
            rep["result"] = {"frameTree": {"frame": {"id": TARGET, "loaderId": "1"*32, "url": URL}}}
        elif method == "Page.createIsolatedWorld":
            assert msg["params"] == {"frameId": TARGET, "worldName": "ai-commerce-exact-dot-read"}
            rep["result"] = {"executionContextId": 7}
        elif method == "Runtime.evaluate":
            rep["result"] = {"result": {"type": "number", "value": 5471.25}}
        else:
            assert method == "Target.detachFromTarget"
            self.messages.append(json.dumps({"method": "Target.detachedFromTarget", "params": {
                "sessionId": SESSION,
            }}))
            rep["result"] = {}
        self.messages.append(self.change(self, method, rep) if self.change else json.dumps(rep))

    async def recv(self):
        value = self.messages.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    def open(self, *, version=BROWSER):
        return cdp.open_exact_target(target_id=TARGET, browser_context_id=CONTEXT,
                                     expected_url=URL, generation=GENERATION,
                                     revalidate=lambda: self.generation,
                                     connect=self.connect, version_url=lambda: version)


def _run(test):
    @wraps(test)
    def run():
        asyncio.run(test())
    return run


@_run
async def test_exact_target_read_only_commands_and_detach():
    f = Fixture()
    async with f.open() as target:
        assert await target.read_document_clock() == 5471.25
    calls = f.calls
    assert [x["method"] for x in calls] == [
        "Target.getTargetInfo", "Target.attachToTarget", "Target.getTargetInfo",
        "Target.getTargetInfo", "Runtime.evaluate", "Target.getTargetInfo", "Target.detachFromTarget",
    ]
    assert calls[0]["params"] == {"targetId": TARGET}
    assert calls[1]["params"] == {"targetId": TARGET, "flatten": True}
    assert all(x["sessionId"] == SESSION for x in calls[2:-1])
    assert all(x["params"] == {} for x in calls[2:-1] if x["method"] == "Target.getTargetInfo")
    assert calls[-1]["params"] == {"sessionId": SESSION}
    assert f.closed


@_run
async def test_endpoint_scope_is_fixed_and_does_not_echo():
    for value in [
    "ws://localhost:9444/devtools/browser/00000000-0000-0000-0000-000000000001",
    BROWSER + "?secret=dont-echo", BROWSER.replace(":9444", ":9222"),
]:
        f = Fixture()
        with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, "^CDP_BROWSER_ENDPOINT_INVALID$"):
            async with f.open(version=value):
                raise AssertionError("unsafe connection accepted")
        assert f.calls == []


@_run
async def test_rejects_invalid_response_without_extra_command_or_detail():
    for kind, code in [
    ("id", "CDP_RESPONSE_MISMATCH"),
    ("session", "CDP_RESPONSE_MISMATCH"),
    ("duplicate", "CDP_PROTOCOL_INVALID"),
    ("finite", "CDP_PROTOCOL_INVALID"),
    ("timeout", "CDP_RESPONSE_TIMEOUT"),
    ("other_detach", "CDP_RESPONSE_MISMATCH"),
    ("owner", "CDP_OWNER_GENERATION_UNVERIFIED"),
    ("oversize", "CDP_PROTOCOL_INVALID"),
]:
        def change(f, method, rep):
            if method != "Runtime.evaluate":
                return json.dumps(rep)
            if kind == "id":
                rep["id"] += 1
            elif kind == "session":
                rep["sessionId"] = OTHER
            elif kind == "duplicate":
                return '{"id":123,"id":1,"result":{}}'
            elif kind == "finite":
                return '{"id":123,"result":{"value":1e9999}}'
            elif kind == "timeout":
                return TimeoutError("private debugger detail")
            elif kind == "other_detach":
                return json.dumps({"method": "Target.detachedFromTarget",
                                   "params": {"sessionId": OTHER}})
            elif kind == "owner":
                f.generation = OTHER
            else:
                return "x" * (cdp._MAX + 1)
            return json.dumps(rep)

        f = Fixture(change)
        with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, "^" + code + "$"):
            async with f.open() as target:
                await target.read_document_clock()
        assert f.calls[-1]["method"] == "Runtime.evaluate"
        assert f.closed


@_run
async def test_rejects_wrong_initial_target_before_attach():
    def change(_f, method, rep):
        if method == "Target.getTargetInfo":
            rep["result"]["targetInfo"]["browserContextId"] = OTHER
        return json.dumps(rep)

    f = Fixture(change)
    with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, "^CDP_TARGET_UNVERIFIED$"):
        async with f.open():
            raise AssertionError("unexpected target")
    assert [x["method"] for x in f.calls] == ["Target.getTargetInfo"]
    assert f.closed


@_run
async def test_blocked_write_or_read_cancels_exact_lane_and_closes_without_detach():
    for mode in ("write", "read"):
        class Blocked(Fixture):
            cancelled = None
            async def stall(self, phase):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.cancelled = phase
                    raise
            async def send(self, raw):
                if mode == "write" and json.loads(raw)["method"] == "Runtime.evaluate":
                    self.calls.append(json.loads(raw))
                    await self.stall("write")
                await super().send(raw)
            async def recv(self):
                if mode == "read" and self.calls[-1]["method"] == "Runtime.evaluate":
                    await self.stall("read")
                return await super().recv()

        f = Blocked()
        prior = cdp._TIMEOUT
        cdp._TIMEOUT = 0.03
        try:
            async with f.open() as target:
                code = "CDP_WRITE_TIMEOUT" if mode == "write" else "CDP_RESPONSE_TIMEOUT"
                with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, "^" + code + "$"):
                    await target.read_document_clock()
                with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, "^CDP_SESSION_UNAVAILABLE$"):
                    await target.read_document_clock()
            assert f.cancelled == mode and f.closed
            assert f.calls[-1]["method"] == "Runtime.evaluate"
        finally:
            cdp._TIMEOUT = prior


@_run
async def test_prepress_proof_accepts_only_original_delayed_read_response():
    class Delayed(Fixture):
        async def recv(self):
            if self.calls[-1]["method"] == "Runtime.evaluate":
                await asyncio.sleep(0.075)
            return await super().recv()

    with patch.object(cdp, "_TIMEOUT", 0.04), \
         patch.object(cdp, "_PREPRESS_READ_RESPONSE_SECONDS", 0.25), \
         patch.object(cdp, "_PREPRESS_READ_WINDOW_SECONDS", 0.5):
        f = Delayed()
        async with f.open() as target:
            wire = target._wire
            with cdp._prepress_read_window(wire):
                assert await target.read_document_clock() == 5471.25
                # Input commands are not admitted under an observation budget.
                with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, "CDP_PROTOCOL_INVALID"):
                    await wire.call("Input.dispatchMouseEvent", {}, session=True)
            assert wire._prepress_read_deadline is None
            assert sum(x["method"] == "Runtime.evaluate" for x in f.calls) == 1
            assert not any(x["method"] == "Input.dispatchMouseEvent" for x in f.calls)
            # Outside the proof window the original 3-second policy (scaled here)
            # still applies. A lost reply poisons the wire, no second command.
            with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, "CDP_RESPONSE_TIMEOUT"):
                await target.read_document_clock()
            assert wire.broken
            assert sum(x["method"] == "Runtime.evaluate" for x in f.calls) == 2


@_run
async def test_prepress_proof_keeps_write_timeout_and_total_deadline():
    class Blocked(Fixture):
        async def send(self, raw):
            if json.loads(raw)["method"] == "Runtime.evaluate":
                self.calls.append(json.loads(raw))
                await asyncio.Event().wait()
            await super().send(raw)

    class SlowRead(Fixture):
        async def recv(self):
            if self.calls[-1]["method"] == "Runtime.evaluate":
                await asyncio.Event().wait()
            return await super().recv()

    with patch.object(cdp, "_TIMEOUT", 0.04), \
         patch.object(cdp, "_PREPRESS_READ_RESPONSE_SECONDS", 0.5), \
         patch.object(cdp, "_PREPRESS_READ_WINDOW_SECONDS", 0.13):
        for fixture, reason in ((Blocked(), "CDP_WRITE_TIMEOUT"), (SlowRead(), "CDP_RESPONSE_TIMEOUT")):
            async with fixture.open() as target:
                wire = target._wire
                with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, reason):
                    with cdp._prepress_read_window(wire):
                        await target.read_document_clock()
                assert wire.broken and wire._prepress_read_deadline is None
                assert sum(x["method"] == "Runtime.evaluate" for x in fixture.calls) == 1
                with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, "CDP_SESSION_UNAVAILABLE"):
                    await target.read_document_clock()


@_run
async def test_after_normal_exit_saved_view_cannot_send():
    f = Fixture()
    async with f.open() as target:
        await target.verified_identity()
    with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, "^CDP_SESSION_UNAVAILABLE$"):
        await target.verified_identity()
    assert f.calls[-1]["method"] == "Target.detachFromTarget"



@_run
async def test_missing_or_other_websocket_capability_does_not_probe_endpoint():
    def forbidden():
        raise AssertionError("dependency refusal must precede network")
    for fake in (cdp.PackageNotFoundError("private-path"), "16.1.0", "16.2.0"):
        opts = {"side_effect": fake} if isinstance(fake, Exception) else {"return_value": fake}
        with patch.object(cdp, "version", **opts):
            with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, "^CDP_DEPENDENCY_UNAVAILABLE$"):
                async with cdp.open_exact_target(target_id=TARGET, browser_context_id=CONTEXT,
                        expected_url=URL, generation=GENERATION, revalidate=lambda: GENERATION,
                        version_url=forbidden):
                    raise AssertionError("unapproved dependency accepted")



@_run
async def test_exact_dot_hook_sends_only_source_owned_read_program():
    from ai_commerce.wakehub_cdp import cdp_exact_dot

    def change(_f, method, rep):
        if method == "Runtime.evaluate":
            rep["result"] = {"result": {"type": "object", "value": ["turn-1"]}}
        return json.dumps(rep)

    f = Fixture(change)
    async with f.open() as target:
        with unittest.TestCase().assertRaisesRegex(ValueError, "^CDP_DOT_READ_INVALID$"):
            await target._read_dot_probe("unlisted", {"text": "private"})
        assert all(x["method"] != "Runtime.evaluate" for x in f.calls)
        assert await target._read_dot_probe("snapshot_refs", {"url": URL}) == ["turn-1"]
        emitted = next(x for x in f.calls if x["method"] == "Runtime.evaluate")
        assert emitted["params"] == {**cdp_exact_dot._dot_read_parameters("snapshot_refs", {"url": URL}), "contextId": 7}
        assert emitted["params"]["throwOnSideEffect"] is False
        assert sum(x["method"] == "Page.createIsolatedWorld" for x in f.calls) == 1
        assert all(x["method"] not in ("Input.dispatchMouseEvent", "Page.navigate") for x in f.calls)



@_run
async def test_redirect_refusal_prevents_second_dial():
    from types import ModuleType
    redirects = []
    class FakeConnect:
        def __init__(self, url, **_):
            redirects.append(url)
        def process_redirect(self, _):
            return "ws://example.invalid/unsafe"
        async def __aenter__(self):
            error = ValueError("private redirect response")
            next_hop = self.process_redirect(error)
            if isinstance(next_hop, Exception):
                raise next_hop
            redirects.append(next_hop)
            raise AssertionError("redirect unexpectedly followed")
        async def __aexit__(self, *args):
            raise AssertionError("handshake never succeeded")

    top = ModuleType("websockets")
    top.__version__ = "16.1.1"
    sub = ModuleType("websockets.asyncio")
    client = ModuleType("websockets.asyncio.client")
    client.connect = FakeConnect
    top.asyncio, sub.client = sub, client
    import sys
    with patch.object(cdp, "version", return_value="16.1.1"), patch.dict(sys.modules, {
        "websockets": top, "websockets.asyncio": sub, "websockets.asyncio.client": client,
    }):
        with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, "^CDP_SESSION_UNAVAILABLE$"):
            async with cdp.open_exact_target(target_id=TARGET, browser_context_id=CONTEXT,
                    expected_url=URL, generation=GENERATION, revalidate=lambda: GENERATION,
                    version_url=lambda: BROWSER):
                raise AssertionError("redirect entered session")
    assert redirects == [BROWSER]


@_run
async def test_only_fixed_assistant_response_can_use_larger_bounded_wire_envelope():
    class ResponseSocket:
        def __init__(self, body_size):
            self.body_size = body_size
            self.sent = None
        async def send(self, raw):
            self.sent = json.loads(raw)
        async def recv(self):
            return json.dumps({'id': self.sent['id'], 'sessionId': SESSION,
                               'result': {'result': {'type': 'string', 'value': 'x' * self.body_size}}})
    for size, allowed, passed in (
        (cdp._MAX + 100, False, False),
        (cdp._MAX + 100, True, True),
        (cdp._MAX_ASSISTANT_WIRE + 1, True, False),
    ):
        wire = cdp._Wire(ResponseSocket(size), lambda: None)
        wire.session = SESSION
        if passed:
            result = await wire.call('Runtime.evaluate', {}, session=True, assistant_response=allowed)
            assert len(result['result']['value']) == size
        else:
            with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, '^CDP_PROTOCOL_INVALID$'):
                await wire.call('Runtime.evaluate', {}, session=True, assistant_response=allowed)
            assert wire.broken
    wire = cdp._Wire(ResponseSocket(1), lambda: None)
    with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, '^CDP_PROTOCOL_INVALID$'):
        await wire.call('Target.getTargets', {}, assistant_response=True)
    assert wire.socket.sent is None


@_run
async def test_fixed_dot_history_envelope_preserves_existing_maximum_refs_and_request():
    from ai_commerce.wakehub_cdp.cdp_exact_dot import _dot_read_parameters
    refs = [f"{i:064x}" for i in range(8192)]
    params = {**_dot_read_parameters("snapshot_refs", {"priorRefs": refs, "text": "\\" * 8192}),
              "contextId": 7}
    class ResponseSocket:
        def __init__(self): self.request = None
        async def send(self, raw): self.request = json.loads(raw)
        async def recv(self):
            return json.dumps({"id": self.request["id"], "sessionId": SESSION,
                               "result": {"result": {"type": "object", "value": refs}}})
    wire = cdp._Wire(ResponseSocket(), lambda: None)
    wire.session = SESSION
    result = await wire.call("Runtime.evaluate", params, session=True, fixed_dot=True, snapshot_response=True)
    assert result["result"]["value"] == refs
    wire = cdp._Wire(ResponseSocket(), lambda: None)
    wire.session = SESSION
    with unittest.TestCase().assertRaisesRegex(cdp.ExactTargetError, "^CDP_REQUEST_TOO_LARGE$"):
        await wire.call("Runtime.evaluate", params, session=True)
    assert wire.socket.request is None
