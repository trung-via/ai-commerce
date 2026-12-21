import json
from dataclasses import replace
import unittest

from ai_commerce.wakehub_runtime import runner as r

Record = r._ProjectReservation
transition = r._verify_project_wake_cdp_target_transition

class TargetPins(unittest.TestCase):
    def setUp(self):
        self.before = Record(
            r.ProjectSelection(r.cdp_doorbell._OWNER_PROJECT_ID), "PRE_SEND",
            payload_sha256="a" * 64, dot_target_sha256=r.cdp_doorbell._OWNER_DOT_URL_SHA256,
            opening=True, browser=("b" * 64, "c" * 64, 1),
        )
        self.pinned = replace(self.before, cdp_target_id="a"*32, cdp_context_id="b"*32)

    def test_roundtrip_and_legacy_unchanged(self):
        before = self.before.record()
        self.assertNotIn("cdp_target_id", json.loads(before))
        self.assertNotIn("cdp_context_id", json.loads(before))
        self.assertEqual(Record.read(before, None).record(), before)
        self.assertEqual(Record.read(self.pinned.record(), None), self.pinned)

    def test_reject_missing_malformed_or_null_pair(self):
        for t, c in (("target", None), (None, "ctx"), ("https://not-id", "ctx"), ("target", "x"*129),
                     ("target", "bad\ncontext")):
            with self.assertRaises(r.RuntimeHold):
                replace(self.before, cdp_target_id=t, cdp_context_id=c)
        stored = json.loads(self.before.record())
        stored.update(cdp_target_id=None, cdp_context_id=None)
        with self.assertRaises(r.RuntimeHold):
            Record.read(r._continuity_json(stored), None)

    def test_one_checkpoint_before_blank_doc(self):
        transition(self.before, self.pinned)
        bound = replace(self.pinned, document="d"*64, cdp_frame_id="f"*32, cdp_loader_id="e"*32)
        transition(self.pinned, bound)
        self.assertEqual(Record.read(bound.record(), None), bound)
        transition(bound, replace(bound, opening=False))
        for later in (replace(bound, cdp_frame_id="a"*32), replace(bound, cdp_loader_id="b"*32),
                      replace(bound, document="a"*64), replace(bound, cdp_frame_id=None, cdp_loader_id=None)):
            with self.assertRaises(r.RuntimeHold):
                transition(bound, later)
        with self.assertRaises(r.RuntimeHold):
            transition(self.pinned, replace(self.pinned, document="d"*64))
        with self.assertRaises(r.RuntimeHold):
            transition(None, self.pinned)
        with self.assertRaises(r.RuntimeHold):
            transition(self.before, replace(self.pinned, document="d"*64))
        with self.assertRaises(r.RuntimeHold):
            transition(self.before, replace(self.pinned, payload_sha256="e"*64))

    def test_immutable_and_no_legacy_recovery_by_guess(self):
        for later in (self.before, replace(self.pinned, cdp_target_id="c"*32),
                      replace(self.pinned, cdp_context_id="c"*32)):
            with self.assertRaises(r.RuntimeHold):
                transition(self.pinned, later)
        legacy_bound = replace(self.before, document="d"*64, opening=False)
        with self.assertRaises(r.RuntimeHold):
            transition(legacy_bound, replace(legacy_bound, cdp_target_id="d"*32, cdp_context_id="d"*32))

if __name__ == "__main__":
    unittest.main()

