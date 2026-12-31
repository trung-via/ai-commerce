import json
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

from ai_commerce.scene_dub.scene_dub import plan, prepare, soundtrack


DEMO_SPEC = '{\n  "cast":{"Chỉ huy":"demo_low","Kỹ thuật":"demo_bright"},\n  "cuts":[\n    {"scene_id":"alarm","source":"story.mp4","in_ms":3000,"duration_ms":3000,\n     "lines":[{"role":"Chỉ huy","from_ms":100,"to_ms":2700,"text":"Ai cho phép mở cổng liên chiều?"}]},\n    {"scene_id":"confess","source":"story.mp4","in_ms":0,"duration_ms":3000,\n     "lines":[{"role":"Kỹ thuật","from_ms":150,"to_ms":2500,"text":"Em chỉ bấm tìm chìa khóa thôi mà."}]},\n    {"scene_id":"reaction","source":"story.mp4","in_ms":6000,"duration_ms":2000,\n     "lines":[{"role":"Chỉ huy","from_ms":0,"to_ms":1100,"text":"Thế nó đâu?"}]},\n    {"scene_id":"reveal","source":"tag.mp4","in_ms":0,"duration_ms":2000,\n     "sku":"DEMO-TAG","callback":"Móc khóa kêu ngay trên thắt lưng chỉ huy.",\n     "lines":[{"role":"Kỹ thuật","from_ms":500,"to_ms":1800,"text":"Dạ, bên hông sếp."}]}\n  ]\n}\n'


class TestDub(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads(DEMO_SPEC)
        self.end = self.spec["cuts"][-1]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_edit_clock(self):
        p = plan(self.spec)
        self.assertEqual([j["start_ms"] for j in p["jobs"]], [100, 3150, 6000, 8500])
        self.assertEqual(p["duration_ms"], 10000)

    def test_reveal(self):
        for n in (999, 3001):
            self.end["duration_ms"] = n
            self.assertRaisesRegex(ValueError, "payoff", plan, self.spec)

    def test_early(self):
        self.spec["cuts"][0]["sku"] = "early"
        self.assertRaisesRegex(ValueError, "early", plan, self.spec)

    def test_same_voice(self):
        self.spec["cast"]["Kỹ thuật"] = "demo_low"
        self.assertRaisesRegex(ValueError, "distinct", plan, self.spec)

    def test_overlap(self):
        self.end["lines"] *= 2
        self.assertRaisesRegex(ValueError, "overlap", plan, self.spec)

    def cue(self, name, ms):
        with wave.open(str(self.root/name), "wb") as w:
            w.setparams((1, 2, 48000, 0, "NONE", "NONE"))
            w.writeframes(b'\x01\x00'*(48*ms))

    def test_too_long(self):
        self.cue("cue_001.wav", 2601)
        self.assertRaisesRegex(ValueError, "rewrite", soundtrack, plan(self.spec), self.root)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg")
    def test_fixture(self):
        for j in plan(self.spec)["jobs"]:
            self.cue(j["wav"], 100)
        for name, duration in [("story", 8), ("tag", 2)]:
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            f"color=blue:s=160x90:r=24:d={duration}",
                            str(self.root/(name+".mp4"))], check=True)
        out = self.root/"out"
        prepare(self.spec, self.root, self.root, out)
        args = json.loads((out/"preview_kwargs.json").read_text(encoding="utf8"))
        self.assertTrue(args["imported_preview"])
        self.assertEqual(len(args["scene_assets"]), 4)
        with wave.open(args["audio_wav"], "rb") as w:
            self.assertEqual(w.getnframes(), 480000)
            w.setpos(408000-1)
            self.assertEqual(w.readframes(2), b'\x00\x00\x01\x00')
        self.assertIn("00:00:08,500", (out/"dub.srt").read_text(encoding="utf8"))
