"""Read one protected Chromium target without global Playwright attachment.

The existing approved Windows runtime provides websockets 16.1.1. This
optional capability neither installs dependencies nor falls back on a
different version. Portable packaging is a separate shared-collection
review; the main dependency set and pyproject.toml are unchanged here.
"""
import asyncio
from contextlib import asynccontextmanager, contextmanager
from importlib.metadata import PackageNotFoundError, version
import json
import math
import re
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

_VERSION_URL = "http://127.0.0.1:9444/json/version"
_WS_URL = re.compile(r"ws://127\.0\.0\.1:9444/devtools/browser/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_ID = re.compile(r"[0-9a-fA-F]{32}")
_DOT_URL = re.compile(r"https://chatgpt\.com/dots/[0-9a-f]{64}~[0-9a-f]{32}")
_MAX = 65536
_MAX_ASSISTANT_WIRE = 512 * 1024  # bounded UTF-8/JSON envelope, parser retains existing content cap
_MAX_SNAPSHOT_WIRE = 768 * 1024  # 8192 existing max 64-byte refs plus JSON
_MAX_FIXED_DOT_REQUEST = 1024 * 1024  # bounded existing source program + exact refs and ASCII request
_TIMEOUT = 3.0
# CDP can acknowledge an observation slowly just after a background page paint.
# Keep the existing write/input timeout; give only the pre-press proof one
# bounded window to receive its original read response, never a retry.
_PREPRESS_READ_RESPONSE_SECONDS = 8.0
_PREPRESS_READ_WINDOW_SECONDS = 15.0
_PREPRESS_READ_METHODS = frozenset({
    "Target.getTargetInfo", "Page.getFrameTree", "Page.createIsolatedWorld",
    "Runtime.evaluate", "Runtime.callFunctionOn",
})
_WEBSOCKETS_VERSION = "16.1.1"


class ExactTargetError(ValueError):
    """Contains only a source-owned code, never protocol data."""


def _require(ok, code):
    if not ok:
        raise ExactTargetError(code)


def _identifier(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def _pairs(pairs):
    result = {}
    for key, val in pairs:
        _require(key not in result, "CDP_PROTOCOL_INVALID")
        result[key] = val
    return result


def _number(raw):
    value = float(raw)
    _require(math.isfinite(value), "CDP_PROTOCOL_INVALID")
    return value


def _reject_constant(_):
    raise ExactTargetError("CDP_PROTOCOL_INVALID")


def _json(raw, limit=_MAX):
    try:
        if type(raw) is bytes:
            _require(len(raw) <= limit, "CDP_PROTOCOL_INVALID")
            raw = raw.decode("utf-8")
        _require(type(raw) is str and len(raw.encode("utf-8")) <= limit, "CDP_PROTOCOL_INVALID")
        value = json.loads(raw, object_pairs_hook=_pairs, parse_float=_number,
                           parse_constant=_reject_constant)
        _require(type(value) is dict, "CDP_PROTOCOL_INVALID")
        return value
    except (ValueError, OverflowError, RecursionError):
        raise ExactTargetError("CDP_PROTOCOL_INVALID") from None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        raise ExactTargetError("CDP_BROWSER_ENDPOINT_INVALID")


def _owned_version_url():
    opener = build_opener(ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(_VERSION_URL, timeout=_TIMEOUT) as response:
            _require(response.status == 200 and response.geturl() == _VERSION_URL,
                     "CDP_BROWSER_ENDPOINT_INVALID")
            raw = response.read(_MAX + 1)
    except (OSError, ExactTargetError):
        raise ExactTargetError("CDP_BROWSER_ENDPOINT_INVALID") from None
    return _json(raw).get("webSocketDebuggerUrl")


def _approved_connect():
    try:
        _require(version("websockets") == _WEBSOCKETS_VERSION,
                 "CDP_DEPENDENCY_UNAVAILABLE")
        from websockets import __version__
        from websockets.asyncio.client import connect
        _require(__version__ == _WEBSOCKETS_VERSION and callable(connect),
                 "CDP_DEPENDENCY_UNAVAILABLE")
        # CONNECT redirect handling is independent of proxy discovery. Preserve
        # the original handshake exception so the library never dials another URI.
        _require(isinstance(connect, type) and callable(getattr(connect, "process_redirect", None)),
                 "CDP_DEPENDENCY_UNAVAILABLE")
        class NoRedirectConnect(connect):
            def process_redirect(self, exc):
                return exc
        return NoRedirectConnect
    except (ImportError, PackageNotFoundError, AttributeError, ExactTargetError):
        raise ExactTargetError("CDP_DEPENDENCY_UNAVAILABLE") from None


@contextmanager
def _prepress_read_window(wire):
    _require(getattr(wire, "_prepress_read_deadline", None) is None,
             "CDP_PROTOCOL_INVALID")
    wire._prepress_read_deadline = asyncio.get_running_loop().time() + _PREPRESS_READ_WINDOW_SECONDS
    try:
        yield
    finally:
        wire._prepress_read_deadline = None


class _Wire:
    def __init__(self, socket, check_owner):
        self.socket = socket
        self.check_owner = check_owner
        self.next_id = 1
        self.session = None
        self.attaching = None
        self.attach_event = None
        self.detaching = False
        self.detach_event = False
        self.broken = False
        self._prepress_read_deadline = None

    async def call(self, method, params, *, session=False, assistant_response=False,
                   fixed_dot=False, snapshot_response=False):
        """Only this module selects methods or sends payloads."""
        _require(all(type(v) is bool for v in (assistant_response, fixed_dot, snapshot_response))
                 and (not fixed_dot or session and method in ("Runtime.evaluate", "Runtime.callFunctionOn"))
                 and (not (assistant_response or snapshot_response) or
                      (session and method == "Runtime.evaluate"))
                 and (not snapshot_response or fixed_dot and not assistant_response), "CDP_PROTOCOL_INVALID")
        self.check_owner()
        _require(not self.broken, "CDP_SESSION_UNAVAILABLE")
        request_id = self.next_id
        self.next_id += 1
        request = {"method": method, "params": params, "id": request_id}
        if session:
            _require(self.session is not None, "CDP_SESSION_UNAVAILABLE")
            request["sessionId"] = self.session
        raw_request = json.dumps(request, ensure_ascii=True, allow_nan=False)
        _require(len(raw_request) <= (_MAX_FIXED_DOT_REQUEST if fixed_dot else _MAX), "CDP_REQUEST_TOO_LARGE")
        loop = asyncio.get_running_loop()
        proof_deadline = self._prepress_read_deadline
        _require(proof_deadline is None or method in _PREPRESS_READ_METHODS,
                 "CDP_PROTOCOL_INVALID")
        end = loop.time() + _TIMEOUT
        if proof_deadline is not None:
            end = min(end, proof_deadline)
        phase = "CDP_WRITE_TIMEOUT"
        try:
            async with asyncio.timeout_at(end) as command_deadline:
                await self.socket.send(raw_request)
                phase = "CDP_RESPONSE_TIMEOUT"
                if proof_deadline is not None:
                    command_deadline.reschedule(min(proof_deadline, loop.time() + _PREPRESS_READ_RESPONSE_SECONDS))
                for _ in range(16):
                    self.check_owner()
                    result = _json(await self.socket.recv(), _MAX_SNAPSHOT_WIRE if snapshot_response
                                   else _MAX_ASSISTANT_WIRE if assistant_response else _MAX)
                    if (assistant_response or snapshot_response) and "id" not in result:
                        _require(len(json.dumps(result, ensure_ascii=True)) <= _MAX, "CDP_PROTOCOL_INVALID")
                    if "id" not in result:
                        self._event(result)
                        continue
                    _require(type(result["id"]) is int and result["id"] == request_id
                             and ("sessionId" in result) == ("sessionId" in request)
                             and result.get("sessionId") == request.get("sessionId")
                             and set(result) <= {"id", "sessionId", "result", "error"},
                             "CDP_RESPONSE_MISMATCH")
                    _require(("result" in result) != ("error" in result), "CDP_PROTOCOL_INVALID")
                    _require("error" not in result and type(result["result"]) is dict,
                             "CDP_COMMAND_REJECTED")
                    self.check_owner()
                    return result["result"]
                raise ExactTargetError("CDP_EVENT_LIMIT")
        except TimeoutError:
            self.broken = True
            raise ExactTargetError(phase) from None
        except asyncio.CancelledError:
            self.broken = True
            raise
        except ExactTargetError:
            self.broken = True
            raise
        except Exception:
            self.broken = True
            raise ExactTargetError("CDP_SESSION_UNAVAILABLE") from None

    def _event(self, event):
        method, params = event.get("method"), event.get("params")
        _require(set(event) == {"method", "params"} and type(params) is dict,
                 "CDP_EVENT_UNEXPECTED")
        if method == "Target.attachedToTarget" and self.attaching is not None:
            info = params.get("targetInfo")
            reported = params.get("sessionId")
            _require(self.attach_event is None and _identifier(reported) and type(info) is dict
                     and info.get("targetId") == self.attaching and info.get("type") == "page"
                     and params.get("waitingForDebugger") is False, "CDP_ATTACH_UNVERIFIED")
            self.attach_event = reported
            return
        if method == "Target.detachedFromTarget":
            _require(self.session is not None and params.get("sessionId") == self.session,
                     "CDP_RESPONSE_MISMATCH")
            if self.detaching and not self.detach_event:
                self.detach_event = True
                return
            raise ExactTargetError("CDP_TARGET_DETACHED")
        raise ExactTargetError("CDP_EVENT_UNEXPECTED")


class ExactTargetSession:
    """A private read view of a single page; callers cannot supply script text."""
    def __init__(self, wire, target_id, browser_context_id, expected_url):
        self._wire = wire
        self._identity = target_id, browser_context_id, expected_url
        self._read_world = None

    async def _prove(self, *, session):
        params = {} if session else {"targetId": self._identity[0]}
        reply = await self._wire.call("Target.getTargetInfo", params, session=session)
        info = reply.get("targetInfo")
        _require(type(info) is dict and info.get("type") == "page"
                 and (info.get("targetId"), info.get("browserContextId"), info.get("url")) == self._identity,
                 "CDP_TARGET_UNVERIFIED")

    async def verified_identity(self):
        """Return private context, target and URL after proving the live target."""
        await self._prove(session=True)
        target, context, url = self._identity
        return context, target, url

    async def read_document_clock(self):
        """Same document-clock primitive used by existing Dot custody checks."""
        await self._prove(session=True)
        reply = await self._wire.call("Runtime.evaluate", {
            "expression": "performance.timeOrigin", "returnByValue": True,
            "throwOnSideEffect": True, "timeout": 1000,
        }, session=True)
        row = reply.get("result")
        _require("exceptionDetails" not in reply and type(row) is dict and row.get("type") == "number",
                 "CDP_DOCUMENT_CLOCK_UNVERIFIED")
        value = row.get("value")
        _require(type(value) in (int, float) and 0 < value < 2**53,
                 "CDP_DOCUMENT_CLOCK_UNVERIFIED")
        await self._prove(session=True)
        return float(value)


    async def _top_frame(self):
        tree = (await self._wire.call("Page.getFrameTree", {}, session=True)).get("frameTree")
        frame = tree.get("frame") if type(tree) is dict else None
        _require(type(frame) is dict and "parentId" not in frame
                 and frame.get("url") == self._identity[2]
                 and _identifier(frame.get("id")) and _identifier(frame.get("loaderId")),
                 "CDP_TOP_DOCUMENT_UNVERIFIED")
        return frame["id"], frame["loaderId"]

    async def _fixed_read_context(self):
        # A single isolated execution world per pinned top-frame/loader. It shares
        # the DOM, not page-defined JS prototypes. No universal access or rebinding.
        await self._prove(session=True)
        frame = await self._top_frame()
        if self._read_world is None:
            reply = await self._wire.call("Page.createIsolatedWorld", {
                "frameId": frame[0], "worldName": "ai-commerce-exact-dot-read",
            }, session=True)
            context_id = reply.get("executionContextId")
            _require(set(reply) == {"executionContextId"} and type(context_id) is int
                     and 0 < context_id < 2**31, "CDP_READ_WORLD_UNVERIFIED")
            _require(await self._top_frame() == frame, "CDP_TOP_DOCUMENT_UNVERIFIED")
            self._read_world = frame, context_id
        _require(self._read_world[0] == frame, "CDP_TOP_DOCUMENT_UNVERIFIED")
        await self._prove(session=True)
        return self._read_world[1]

    async def _read_dot_probe(self, operation, args):
        # Source-owned operation allowlist, not arbitrary Runtime.evaluate.
        from .cdp_exact_dot import _dot_read_parameters
        params = _dot_read_parameters(operation, args)
        await self._prove(session=True)
        context_id = await self._fixed_read_context()
        reply = await self._wire.call("Runtime.evaluate", {**params, "contextId": context_id}, session=True,
                                      fixed_dot=True, snapshot_response=operation == "snapshot_refs")
        _require(await self._fixed_read_context() == context_id, "CDP_READ_WORLD_UNVERIFIED")
        result = reply.get("result")
        _require("exceptionDetails" not in reply and type(result) is dict
                 and "objectId" not in result and "value" in result,
                 "CDP_DOT_READ_UNVERIFIED")
        value = result["value"]
        _require(value is None or type(value) is str or
                 (type(value) is list and len(value) <= 8192
                  and all(type(ref) is str for ref in value)),
                 "CDP_DOT_READ_UNVERIFIED")
        await self._prove(session=True)
        return value

@asynccontextmanager
async def open_exact_target(*, target_id, browser_context_id, expected_url, generation,
                      revalidate, connect=None, version_url=None):
    """Recheck protected owner generation and attach exactly one frozen page.

    Caller owns endpoint/PID/registration proof. revalidate must return the
    same immutable generation or raise. Hooks are for fixed internal tests.
    """
    _require(_identifier(target_id) and _identifier(browser_context_id)
             and type(expected_url) is str and _DOT_URL.fullmatch(expected_url) is not None
             and type(generation) is str and re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{64}", generation)
             and callable(revalidate),
             "CDP_BOUND_TARGET_INVALID")

    def check_owner():
        try:
            actual = revalidate()
        except Exception:
            raise ExactTargetError("CDP_OWNER_GENERATION_UNVERIFIED") from None
        _require(type(actual) is str and actual == generation, "CDP_OWNER_GENERATION_UNVERIFIED")

    check_owner()
    try:
        connect_approved = _approved_connect() if connect is None else connect
        url = (version_url or _owned_version_url)()
        _require(type(url) is str and _WS_URL.fullmatch(url) is not None, "CDP_BROWSER_ENDPOINT_INVALID")
        check_owner()
        connector = connect_approved(url, proxy=None, open_timeout=_TIMEOUT,
                                          close_timeout=1, max_size=_MAX_SNAPSHOT_WIRE, max_queue=8,
                                          compression=None, ping_interval=None)
        async with connector as socket:
            check_owner()
            wire = _Wire(socket, check_owner)
            target = ExactTargetSession(wire, target_id, browser_context_id, expected_url)
            await target._prove(session=False)
            wire.attaching = target_id
            attached = await wire.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})
            session = attached.get("sessionId")
            _require(set(attached) == {"sessionId"} and _identifier(session)
                     and wire.attach_event in (None, session), "CDP_ATTACH_UNVERIFIED")
            wire.session = session
            wire.attaching = None
            try:
                await target._prove(session=True)
                yield target
            except asyncio.CancelledError:
                wire.broken = True
                raise
            finally:
                # An ambiguous or cancelled transport only closes this client.
                # Chrome owns cleanup of its disconnected session.
                try:
                    if not wire.broken:
                        wire.detaching = True
                        await wire.call("Target.detachFromTarget", {"sessionId": session})
                finally:
                    wire.broken = True
    except ExactTargetError:
        raise
    except Exception:
        raise ExactTargetError("CDP_SESSION_UNAVAILABLE") from None
