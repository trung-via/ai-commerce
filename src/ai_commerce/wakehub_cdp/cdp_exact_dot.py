"""Exact-document read probes used by the guarded Dot route, never a sender."""

from hashlib import sha256
import json
import re
from typing import Protocol

from ..remote import cdp_doorbell as doorbell

def _dot_read_parameters(operation: str, args: dict) -> dict:
    """Closed source allowlist used by ExactTargetSession; never accept JS."""
    scripts = {"snapshot_refs": doorbell._DOT_CHECK,
               "owner_room_text": doorbell._A03_DOT_OWNER_ROOM_TEXT}
    if type(operation) is not str or operation not in scripts or type(args) is not dict:
        raise ValueError("CDP_DOT_READ_INVALID")
    wire = json.dumps(args, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    if len(wire) > 896 * 1024:
        raise ValueError("CDP_DOT_READ_INVALID")
    # Chromium V8 side-effect checker rejects DOM reads even when fixed audited
    # read-only programs perform no DOM writes. The caller must supply the proven
    # isolated-world context, never a page realm nor a fallback after rejection.
    # The fixed script synchronously rechecks the same route and timeOrigin.
    # Reject a command evaluated in any frame other than the held target's top.
    expression = f"window === window.top ? ({scripts[operation]})({wire}) : null"
    return {"expression": expression, "returnByValue": True,
            "throwOnSideEffect": False, "timeout": 1000}


class _DotTargetRead(Protocol):
    """Adapter-private interface, implemented by the authenticated CDP session."""

    async def verified_identity(self) -> tuple[str, str, str]: ...
    async def read_document_clock(self) -> float: ...
    async def _read_dot_probe(self, operation: str, args: dict) -> object: ...


class ExactDotReads:
    """Read one pinned owner Dot tab without enumerating or selecting pages."""

    def __init__(self, target: _DotTargetRead, *,
                 context_id: str, target_id: str, url: str,
                 expected_dot_sha256: str, document: str,
                 revalidate, room_note=None):
        self._identity = (context_id, target_id, url)
        if (any(type(value) is not str or not re.fullmatch(r"[a-fA-F0-9]{32}", value)
                for value in self._identity[:2])
                or type(document) is not str or not re.fullmatch(r"[a-f0-9]{64}", document)
                or expected_dot_sha256 != doorbell._OWNER_DOT_URL_SHA256
                or not callable(revalidate)):
            raise ValueError("TARGET_PAGE_CHANGED")
        self._target = target
        self._sha = doorbell._validate_dot_target_url(url, expected_sha256=expected_dot_sha256)
        self._document = document
        self._revalidate = revalidate
        self._room_note = room_note if callable(room_note) else None

    def _room_failed(self, code: str) -> bool:
        step = "T05_ROOM_" + code
        if self._room_note is not None and step in doorbell._A03_ROOM_DIAGNOSTIC_STEPS:
            try:
                self._room_note(step)
            except Exception:
                pass  # Diagnostic failures cannot affect proof or eligibility.
        return False

    async def _guard(self) -> float:
        self._revalidate()
        if await self._target.verified_identity() != self._identity:
            raise ValueError("TARGET_PAGE_CHANGED")
        clock = await self._target.read_document_clock()
        context, target, _ = self._identity
        if (type(clock) not in (int, float) or not 0 < clock < 2**53
                or sha256(f"{context}:{target}:{float(clock).hex()}".encode("ascii")).hexdigest()
                != self._document):
            raise ValueError("TARGET_PAGE_CHANGED")
        return float(clock)

    async def _read(self, operation: str, args: dict) -> object:
        clock = await self._guard()
        result = await self._target._read_dot_probe(operation, {
            **doorbell._ARGS, **args, "url": self._identity[2], "documentClock": clock,
            "project": False, "dotTarget": True, "nativeProjectSend": True,
        })
        if await self._guard() != clock:
            raise ValueError("TARGET_PAGE_CHANGED")
        return result

    async def snapshot_refs(self, message: str, *, account_id: str | None = None,
                      room_scope: doorbell.A03RoomTurnScope | None = None,
                      revalidate_room=None, surface_details: bool = False) -> tuple[str, ...] | str:
        """Return only validated prior refs or a fixed safe diagnostic code."""
        if type(message) is not str or not message.isascii() or not 0 < len(message) <= 8192:
            raise ValueError("PROJECT_DOORBELL_INVALID")
        args = {"text": message, "snapshotRefs": True, "priorRefs": []}
        if surface_details:
            args["snapshotSurfaceDetails"] = True
        if room_scope is not None:
            if account_id is not None or not await self.prove_room(room_scope, revalidate_room):
                raise ValueError("A03_BRAIN_OWNER_ROOM_UNPROVEN")
            args["a03OwnerRoomMode"] = True
        elif account_id is not None:
            if type(account_id) is not str or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,256}", account_id):
                raise ValueError("A03_BRAIN_OWNER_ACCOUNT_UNPROVEN")
            args["account_id"] = account_id
        refs = await self._read("snapshot_refs", args)
        if room_scope is not None and not await self.prove_room(room_scope, revalidate_room):
            raise ValueError("A03_BRAIN_OWNER_ROOM_UNPROVEN")
        if (surface_details and type(refs) is str and refs in doorbell._DOT_SURFACE_FAILURE_CODES):
            return refs
        if type(refs) is str and refs in {
            "SURFACE_UNPROVEN", "ACCOUNT_UNPROVEN", "DRAFT_PRESENT", "GENERATION_ACTIVE",
            "PROJECT_AUTH_SURFACE", "TARGET_PAGE_CHANGED", "OUTBOUND_ALREADY_PRESENT",
        }:
            return refs
        if type(refs) is str:
            return "PROJECT_SURFACE_UNVERIFIED"
        if (type(refs) is not list or len(refs) > 8192
                or any(type(ref) is not str or not doorbell._UI_TURN_REF.fullmatch(ref)
                       or doorbell._LOCAL_UI_TURN_REF.fullmatch(ref) for ref in refs)
                or len(set(refs)) != len(refs)):
            return doorbell._DOT_PREFLIGHT_INVENTORY_INVALID
        return tuple(sorted(refs))

    async def prove_room(self, scope: doorbell.A03RoomTurnScope, revalidate_room) -> bool:
        """Match only protected room evidence; do not return text or mint a witness."""
        if (type(scope) is not doorbell.A03RoomTurnScope or not callable(revalidate_room)
                or scope.anchor.target_sha256 != self._sha):
            return self._room_failed("SCOPE_CHANGED")
        try:
            async def read():
                if revalidate_room() != scope:
                    raise ValueError("A03_BRAIN_OWNER_ROOM_UNPROVEN")
                value = await self._read("owner_room_text", {
                    "ownerUserRef": scope.anchor.owner_user_ref,
                    "a03RoomDiagnostic": self._room_note is not None,
                })
                if revalidate_room() != scope:
                    raise ValueError("A03_BRAIN_OWNER_ROOM_UNPROVEN")
                return value
            first, second = await read(), await read()
            if type(first) is dict and type(second) is dict and first == second and set(first) == {"roomFailure"}:
                code = first["roomFailure"]
                if type(code) is str and code in doorbell._A03_ROOM_PROBE_FAILURES:
                    return self._room_failed(code)
            if first != second:
                return self._room_failed("SAMPLES_CHANGED")
            if type(first) is not str or type(second) is not str or not 0 < len(first) <= 8192:
                return self._room_failed("UNVERIFIED")
            if sha256(first.encode("utf-8")).hexdigest() != scope.anchor.owner_body_sha256:
                return self._room_failed("BODY_HASH")
            return True
        except (ValueError, UnicodeError) as exc:
            code = str(exc)
            return self._room_failed("DOCUMENT" if code == "TARGET_PAGE_CHANGED" else
                                     "SCOPE_CHANGED" if code == "A03_BRAIN_OWNER_ROOM_UNPROVEN" else "UNVERIFIED")
