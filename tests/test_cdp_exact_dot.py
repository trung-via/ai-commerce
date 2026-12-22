import hashlib
import unittest
from unittest.mock import patch

from ai_commerce.remote import cdp_doorbell as doorbell
from ai_commerce.wakehub_cdp.cdp_exact_dot import ExactDotReads, _dot_read_parameters


URL = "https://chatgpt.com/dots/" + "a"*64 + "~" + "b"*32
DIGEST = hashlib.sha256(URL.encode()).hexdigest()
ID = ("a"*32, "b"*32, URL)
CLOCK = 1234.0
DOC = hashlib.sha256(f"{ID[0]}:{ID[1]}:{CLOCK.hex()}".encode()).hexdigest()


class _Target:
    def __init__(self, replies=()):
        self.replies = list(replies)
        self.clock = CLOCK
        self.identity = ID
        self.operations = []
        self.after_read = lambda: None

    async def verified_identity(self):
        return self.identity

    async def read_document_clock(self):
        return self.clock

    async def _read_dot_probe(self, operation, args):
        self.operations.append((operation, args))
        result = self.replies.pop(0)
        self.after_read()
        return result


class ExactDotReadsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_test_url = patch.object(doorbell, "_OWNER_DOT_URL_SHA256", DIGEST)
        use_test_url.start()
        self.addCleanup(use_test_url.stop)

    def reads(self, target, *, guard=lambda: None, room_note=None):
        return ExactDotReads(target, context_id=ID[0], target_id=ID[1], url=URL,
                             expected_dot_sha256=DIGEST, document=DOC, revalidate=guard, room_note=room_note)

    def room(self):
        anchor = doorbell.A03OwnerRoomAnchor(DIGEST, "Sentinel_"+"0"*32,
                    hashlib.sha256("đã mở".encode()).hexdigest(), "1"*64)
        return doorbell.A03RoomTurnScope(anchor, "2"*64, "3"*40)

    async def test_exact_inventory_and_fixed_account_argument(self):
        target = _Target([["user2", "user1"]])
        out = await self.reads(target).snapshot_refs("exact", account_id="account_1")
        self.assertEqual(out, ("user1", "user2"))
        operation, args = target.operations[0]
        self.assertEqual((operation, args["url"], args["documentClock"], args["account_id"]),
                         ("snapshot_refs", URL, CLOCK, "account_1"))

    async def test_ref_ambiguity_local_or_oversized_inventory_is_not_evidence(self):
        for bad in (["a", "a"], ["localui-"+"a"*56], ["a"]*8193, {"refs": ["a"]}):
            with self.subTest(type=type(bad)):
                self.assertEqual(await self.reads(_Target([bad])).snapshot_refs("exact"),
                                 doorbell._DOT_PREFLIGHT_INVENTORY_INVALID)

    async def test_snapshot_diagnostics_keep_existing_meaning_and_hide_unknown_text(self):
        for status in ("DRAFT_PRESENT", "ACCOUNT_UNPROVEN", "GENERATION_ACTIVE", "SURFACE_UNPROVEN"):
            self.assertEqual(await self.reads(_Target([status])).snapshot_refs("exact"), status)
        self.assertEqual(await self.reads(_Target(["private uncategorized DOM data"])).snapshot_refs("exact"),
                         "PROJECT_SURFACE_UNVERIFIED")

    async def test_surface_detail_is_opt_in_and_closed(self):
        code = "DOT_SURFACE_INVENTORY_BODY"
        target = _Target([code])
        self.assertEqual(await self.reads(target).snapshot_refs("exact", surface_details=True), code)
        self.assertIs(target.operations[0][1]["snapshotSurfaceDetails"], True)
        self.assertEqual(await self.reads(_Target([code])).snapshot_refs("exact"),
                         "PROJECT_SURFACE_UNVERIFIED")
        self.assertEqual(await self.reads(_Target(["DRAFT_PRESENT"])).snapshot_refs("exact", surface_details=True),
                         "DRAFT_PRESENT")
        for raw in ("DOT_SURFACE_PRIVATE_TEXT", "private DOM data"):
            self.assertEqual(await self.reads(_Target([raw])).snapshot_refs("exact", surface_details=True),
                             "PROJECT_SURFACE_UNVERIFIED")

    async def test_same_url_tab_is_not_original_target(self):
        target = _Target([[]])
        target.identity = (ID[0], "c"*32, URL)
        with self.assertRaisesRegex(ValueError, "TARGET_PAGE_CHANGED"):
            await self.reads(target).snapshot_refs("exact")
        self.assertEqual(target.operations, [])

    async def test_document_drift_during_dom_read_drops_value(self):
        target = _Target([["user1"]])
        target.after_read = lambda: setattr(target, "clock", CLOCK + 1)
        with self.assertRaisesRegex(ValueError, "TARGET_PAGE_CHANGED"):
            await self.reads(target).snapshot_refs("exact")

    async def test_room_proof_brackets_inventory_and_never_returns_text(self):
        scope = self.room()
        target = _Target(["đã mở", "đã mở", ["u"], "đã mở", "đã mở"])
        self.assertEqual(await self.reads(target).snapshot_refs("exact", room_scope=scope,
                         revalidate_room=lambda: scope), ("u",))
        self.assertEqual([name for name, _ in target.operations], ["owner_room_text"]*2 +
                         ["snapshot_refs"] + ["owner_room_text"]*2)

    async def test_room_mode_rejects_marker_downgrade_hash_and_run_drift(self):
        scope = self.room()
        for text in (None, "other"):
            self.assertFalse(await self.reads(_Target([text, text])).prove_room(scope, lambda: scope))
        other = doorbell.A03RoomTurnScope(scope.anchor, "4"*64, scope.source_sha)
        statuses = iter((scope, other))
        self.assertFalse(await self.reads(_Target(["đã mở"])).prove_room(scope, lambda: next(statuses)))
        with self.assertRaisesRegex(ValueError, "A03_BRAIN_OWNER_ROOM_UNPROVEN"):
            await self.reads(_Target([])).snapshot_refs("exact", room_scope=scope,
                                account_id="literal_account", revalidate_room=lambda: scope)

    async def test_room_diagnostic_only_allows_fixed_failure_steps_and_never_proves(self):
        scope = self.room()
        for values, verdict in (
            ([{"roomFailure": "ACCOUNT_MARKER"}] * 2, "ACCOUNT_MARKER"),
            ([{"roomFailure": "ANCHOR_NOT_VISIBLE"}] * 2, "ANCHOR_NOT_VISIBLE"),
            ([{"roomFailure": "private-data"}] * 2, "UNVERIFIED"),
            (["unexpected private body"] * 2, "BODY_HASH"),
            (["first private body", "second private body"], "SAMPLES_CHANGED"),
        ):
            with self.subTest(verdict=verdict):
                observed = []
                target = _Target(values)
                self.assertFalse(await self.reads(target, room_note=observed.append)
                                 .prove_room(scope, lambda: scope))
                self.assertEqual(observed, ["T05_ROOM_" + verdict])
                self.assertTrue(all(args["a03RoomDiagnostic"] is True for _, args in target.operations))
        observed = []
        target = _Target(["đã mở", "đã mở"])
        self.assertTrue(await self.reads(target, room_note=observed.append).prove_room(scope, lambda: scope))
        self.assertEqual(observed, [])
        target = _Target(["đã mở"])
        target.after_read = lambda: setattr(target, "clock", CLOCK + 1)
        self.assertFalse(await self.reads(target, room_note=observed.append).prove_room(scope, lambda: scope))
        self.assertEqual(observed, ["T05_ROOM_DOCUMENT"])

    async def test_script_operation_not_supplied_by_caller_and_data_json_encoded(self):
        with self.assertRaisesRegex(ValueError, "CDP_DOT_READ_INVALID"):
            _dot_read_parameters("location.reload()", {})
        params = _dot_read_parameters("snapshot_refs", {"text": '\";location.reload()'})
        self.assertFalse(params["throwOnSideEffect"])
        self.assertNotIn("contextId", params)  # only exact target may bind isolated context
        self.assertIn("window === window.top", params["expression"])
        self.assertIn(doorbell._DOT_CHECK, params["expression"])
        self.assertIn(r'\";location.reload()', params["expression"])
