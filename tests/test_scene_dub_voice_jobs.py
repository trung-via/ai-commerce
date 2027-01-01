"""Offline receipt/cache unit tests; generated fixture is not a TTS claim."""
import json
import struct
import tempfile
import unittest
import wave
from io import BytesIO
from pathlib import Path

from ai_commerce.scene_dub.voice_jobs import (cache_key, generate_jobs, validate_receipt, inspect_wav,
                        STOCK_VOICES)


IDENTITY = {"model": "offline-test-fixture", "version": "1"}


def wav(rate=48000, frames=480, silent=False, channels=1, width=2):
    buf = BytesIO()
    with wave.open(buf, "wb") as f:
        f.setnchannels(channels)
        f.setsampwidth(width)
        f.setframerate(rate)
        if width == 2:
            packet = b"".join(struct.pack("<h", 0 if silent else (i % 2) * 1000)
                              for i in range(frames * channels))
        else:
            packet = b"\x80" * (frames * channels)
        f.writeframes(packet)
    return buf.getvalue()


def job(**changes):
    row = {"wav": "cue_001.wav", "role": "A", "text": "Kiểm tra.", "voice_id": "stock_mai_anh",
           "delivery": "neutral", "start_sample": 0, "end_sample": 4800}
    row.update(changes)
    return row


class VoiceJobsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache = self.root / "cache"
        self.calls = []

    def produce(self, item):
        self.calls.append(item["text"])
        return wav()

    def test_two_jobs_then_single_edit(self):
        a = job()
        b = job(wav="cue_002.wav", text="Rõ rồi.", voice_id="stock_thien_minh")
        r1 = generate_jobs([a, b], self.cache, self.root/"a", self.produce, IDENTITY)
        edited = dict(b, text="Rõ tín hiệu.")
        r2 = generate_jobs([a, edited], self.cache, self.root/"b", self.produce, IDENTITY)
        self.assertEqual(self.calls, [a["text"], b["text"], edited["text"]])
        self.assertEqual(r1[0], r2[0])
        self.assertNotEqual(r1[1]["key"], r2[1]["key"])
        self.assertEqual((self.root/"a"/"cue_001.wav").read_bytes(),
                         (self.root/"b"/"cue_001.wav").read_bytes())

    def test_third_stock_voice_exact_receipt_and_cache_separation(self):
        a = job()
        b = job(wav="cue_002.wav", voice_id="stock_thien_minh", role="B")
        c = job(wav="cue_003.wav", voice_id="stock_hai_dang", role="C")
        out = self.root / "three"
        receipts = generate_jobs([a, b, c], self.cache, out, self.produce, IDENTITY)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(len({r["key"] for r in receipts}), 3)
        self.assertEqual(receipts[2]["request"]["stock_preset"], "Hải Đăng")
        self.assertEqual(receipts[2]["request"]["voice_id"], "stock_hai_dang")
        self.assertEqual(validate_receipt(c, out/c["wav"], receipts[2], IDENTITY), receipts[2])
        with self.assertRaisesRegex(ValueError, "VOICE_RECEIPT_MISMATCH"):
            validate_receipt(dict(c, voice_id="stock_thien_minh"),
                             out/c["wav"], receipts[2], IDENTITY)
        replay = generate_jobs([a, b, c], self.cache, self.root/"again", self.produce, IDENTITY)
        self.assertEqual(receipts, replay)
        self.assertEqual(len(self.calls), 3)

    def test_fourth_stock_voice_three_male_roles_exact_receipt(self):
        a = job(voice_id="stock_hai_dang", role="Tony")
        b = job(wav="cue_002.wav", voice_id="stock_thien_minh", role="Steve")
        c = job(wav="cue_003.wav", voice_id="stock_pham_tuyen", role="Scott")
        out = self.root / "three_male_roles"
        receipts = generate_jobs([a, b, c], self.cache, out, self.produce, IDENTITY)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(len({r["key"] for r in receipts}), 3)
        self.assertEqual(receipts[2]["request"]["stock_preset"], "Ph\u1ea1m Tuy\u00ean")
        self.assertEqual(receipts[2]["request"]["voice_id"], "stock_pham_tuyen")
        self.assertEqual(validate_receipt(c, out/c["wav"], receipts[2], IDENTITY), receipts[2])
        with self.assertRaisesRegex(ValueError, "VOICE_RECEIPT_MISMATCH"):
            validate_receipt(dict(c, voice_id="stock_hai_dang"),
                             out/c["wav"], receipts[2], IDENTITY)
        self.assertEqual(receipts, generate_jobs([a, b, c], self.cache,
                          self.root/"again", self.produce, IDENTITY))
        self.assertEqual(len(self.calls), 3)

    def test_fifth_stock_voice_four_male_roles_exact_separation(self):
        a = job(voice_id="stock_hai_dang", role="Thor")
        b = job(wav="cue_002.wav", voice_id="stock_thien_minh", role="Tony")
        c = job(wav="cue_003.wav", voice_id="stock_pham_tuyen", role="Hulk")
        d = job(wav="cue_004.wav", voice_id="stock_minh_duc", role="Rhodey")
        rows = [a, b, c, d]
        out = self.root / "four_male_roles"
        receipts = generate_jobs(rows, self.cache, out, self.produce, IDENTITY)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len({r["key"] for r in receipts}), 4)
        self.assertEqual(receipts[3]["request"]["stock_preset"], "Minh \u0110\u1ee9c")
        self.assertEqual(receipts[3]["request"]["voice_id"], "stock_minh_duc")
        self.assertEqual(validate_receipt(d, out/d["wav"], receipts[3], IDENTITY), receipts[3])
        with self.assertRaisesRegex(ValueError, "VOICE_RECEIPT_MISMATCH"):
            validate_receipt(dict(d, voice_id="stock_pham_tuyen"),
                             out/d["wav"], receipts[3], IDENTITY)
        self.assertEqual(receipts, generate_jobs(rows, self.cache,
                          self.root/"again", self.produce, IDENTITY))
        self.assertEqual(len(self.calls), 4)

    def test_wrong_voice_text_delivery_version_and_bytes(self):
        a = job()
        out = self.root/"a"
        receipt, = generate_jobs([a], self.cache, out, self.produce, IDENTITY)
        f = out/a["wav"]
        for edit in (dict(a, voice_id="stock_thien_minh"), dict(a, text="Khác."),
                     dict(a, delivery="urgent"), dict(a, end_sample=4810), dict(a, role="B")):
            with self.assertRaisesRegex(ValueError, "VOICE_RECEIPT_MISMATCH"):
                validate_receipt(edit, f, receipt, IDENTITY)
        with self.assertRaisesRegex(ValueError, "VOICE_RECEIPT_MISMATCH"):
            validate_receipt(a, f, receipt, dict(IDENTITY, version="2"))
        f.write_bytes(wav(frames=481))
        with self.assertRaisesRegex(ValueError, "VOICE_RECEIPT_MISMATCH"):
            validate_receipt(a, f, receipt, IDENTITY)

    def test_key_reposition_not_resynthesize(self):
        a = job()
        b = dict(a, wav="cue_002.wav", start_sample=10000, end_sample=14800)
        self.assertEqual(cache_key(a, IDENTITY), cache_key(b, IDENTITY))
        result = generate_jobs([a, b], self.cache, self.root/"a", self.produce, IDENTITY)
        self.assertEqual(len(self.calls), 1)
        self.assertNotEqual(result[0]["filename"], result[1]["filename"])

    def test_delivery_and_version_keys(self):
        a = job()
        self.assertNotEqual(cache_key(a, IDENTITY), cache_key(dict(a, delivery="quick"), IDENTITY))
        self.assertNotEqual(cache_key(a, IDENTITY), cache_key(a, dict(IDENTITY, version="2")))

    def test_reject_unapproved_voice(self):
        with self.assertRaisesRegex(ValueError, "VOICE_STOCK_ID_REQUIRED"):
            cache_key(job(voice_id="reference_profile"), IDENTITY)

    def test_wav_formats_silent_and_truncated(self):
        for payload in (wav(rate=24000), wav(channels=2), wav(width=1),
                        wav(silent=True), wav()[:-4], b"x"*50):
            with self.subTest(length=len(payload)):
                with self.assertRaises(ValueError):
                    inspect_wav(payload)
        self.assertEqual(inspect_wav(wav())["frames"], 480)

    def test_too_long_for_cue(self):
        self.assertRaisesRegex(ValueError, "VOICE_WAV_OVER_WINDOW",
                              generate_jobs, [job(end_sample=100)],
                              self.cache, self.root/"short", self.produce, IDENTITY)
        self.assertEqual(len(self.calls), 1)
        # Longer approved window reuses this legitimate cached synthesis.
        generate_jobs([job()], self.cache, self.root/"long", self.produce, IDENTITY)
        self.assertEqual(len(self.calls), 1)

    def test_cache_tampering_not_replayed(self):
        a = job()
        generate_jobs([a], self.cache, self.root/"one", self.produce, IDENTITY)
        (self.cache/(cache_key(a, IDENTITY)+".wav")).write_bytes(wav(frames=700))
        with self.assertRaisesRegex(ValueError, "VOICE_CACHE_MISMATCH"):
            generate_jobs([a], self.cache, self.root/"two", self.produce, IDENTITY)
        self.assertEqual(len(self.calls), 1)

    def test_inflight_no_replay(self):
        a = job()
        def fail(item):
            self.calls.append(item["text"])
            raise RuntimeError("fixture producer failure")
        with self.assertRaises(RuntimeError):
            generate_jobs([a], self.cache, self.root/"one", fail, IDENTITY)
        with self.assertRaisesRegex(ValueError, "VOICE_INFLIGHT_HOLD"):
            generate_jobs([a], self.cache, self.root/"two", self.produce, IDENTITY)
        self.assertEqual(len(self.calls), 1)

    def test_bad_filename_duplicate_and_same_out_dir(self):
        a = job()
        for rows in ([a,a],[dict(a,wav="../escape.wav")]):
            with self.assertRaisesRegex(ValueError, "VOICE_JOB_FILENAME_INVALID"):
                generate_jobs(rows, self.cache, self.root/"one", self.produce, IDENTITY)
        generate_jobs([a], self.cache, self.root/"one", self.produce, IDENTITY)
        with self.assertRaises(FileExistsError):
            generate_jobs([a], self.cache, self.root/"one", self.produce, IDENTITY)

    def test_receipt_sidecar_roundtrip(self):
        a = job()
        out = self.root/"one"
        receipt, = generate_jobs([a], self.cache, out, self.produce, IDENTITY)
        self.assertEqual(validate_receipt(a, out/a["wav"], out/"cue_001.json", IDENTITY), receipt)
        self.assertEqual(receipt["delivery_applied"], "stock_preset_only")
        self.assertEqual(set(STOCK_VOICES), {"stock_mai_anh", "stock_thien_minh", "stock_hai_dang", "stock_pham_tuyen", "stock_minh_duc"})

if __name__ == "__main__":
    unittest.main()
