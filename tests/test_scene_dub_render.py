import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import shutil, subprocess, wave
from ai_commerce.scene_dub.scene_dub import plan, prepare, probe, soundtrack

def brief():
    return {"affiliate":False,"cast":{"A":"v1","B":"v2"},"cuts":[
        {"scene_id":str(i),"source":"test.mp4","in_ms":0,"duration_ms":101,
         "lines":[{"role":"A" if i%2==0 else "B","text":"Synthetic speech fixture","from_ms":0,"to_ms":60}]}
        for i in range(3)]}

class FramePlan(unittest.TestCase):
    def test_clock_and_nonaffiliate(self):
        p=plan(brief())
        self.assertEqual([c["duration_frames"] for c in p["edits"]],[2,3,2])
        self.assertEqual([j["start_sample"] for j in p["jobs"]],[0,4000,10000])
        self.assertEqual(p["duration_samples"],14000)
        self.assertNotIn("product",p)
        self.assertNotIn("callback",p)
        self.assertNotIn("payoff_frames",p)
    def test_adversarial(self):
        for key in ["sku","product","callback","affiliate_route"]:
            s=brief();s["cuts"][-1][key]="x"
            with self.assertRaisesRegex(ValueError,"nonaffiliate"):plan(s)
        s=brief();s["cuts"][0]["duration_frames"]=3
        with self.assertRaisesRegex(ValueError,"declared frames"):plan(s)
        s=brief();s["cuts"][0]["framing"]="crop"
        with self.assertRaisesRegex(ValueError,"justification"):plan(s)
        s=brief();s["cuts"][0]["duration_ms"]=1
        with self.assertRaisesRegex(ValueError,"frame clock"):plan(s)

@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"requires ffmpeg")
class NativeRender(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory();self.addCleanup(d.cleanup);self.root=Path(d.name)
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=blue:s=160x90:r=24:d=1",
            "-f","lavfi","-i","aevalsrc=0.25:d=1","-c:v","libx264","-c:a","aac",str(self.root/"test.mp4")],check=True,timeout=30)
        self.s=brief()
        for j in plan(self.s)["jobs"]:
            with wave.open(str(self.root/j["wav"]),"wb") as w:
                w.setparams((1,2,48000,0,"NONE","NONE"));w.writeframes(b"\x20\x00"*1200)
    def test_fractional_frames_and_pixels(self):
        self.s["cuts"][1].update(framing="crop",framing_reason="Fill for color chart")
        r=prepare(self.s,self.root,self.root,self.root/"out")
        self.assertTrue(r["already_assembled"])
        self.assertFalse(r["affiliate"])
        self.assertNotIn("product",r)
        with wave.open(r["audio_wav"],"rb") as w:
            self.assertEqual((w.getnframes(),w.getframerate(),w.getnchannels()),(14000,48000,1))
            w.setpos(3999);self.assertEqual(w.readframes(2),b"\x00\x00\x20\x00")
        for num, expected in [(0,(0,0,0)),(1,(0,0,255))]:
            raw=subprocess.check_output(["ffmpeg","-v","error","-i",str(self.root/"out"/f"shot_{num:03}.mp4"),
              "-frames:v","1","-vf","crop=2:2:0:0","-f","rawvideo","-pix_fmt","rgb24","-"],timeout=30)
            self.assertTrue(all(abs(a-b)<20 for a,b in zip(raw[:3],expected)))
        for f in (self.root/"out").glob("shot*.mp4"):
            self.assertEqual([x["codec_type"] for x in probe(f)],["video"])
        self.assertIn("00:00:00,083 --> 00:00:00,143",Path(r["subtitles_srt"]).read_text(encoding="utf8"))
    def test_timeout_preserves_partial_and_no_success_receipt(self):
        real=subprocess.run; seen=0
        def fail(args,**kwargs):
            nonlocal seen
            seen+=1
            if seen==2:raise subprocess.TimeoutExpired(args,1)
            return real(args,**kwargs)
        out=self.root/"partial"
        with patch("ai_commerce.scene_dub.scene_dub.subprocess.run",side_effect=fail):
            with self.assertRaises(subprocess.TimeoutExpired):prepare(self.s,self.root,self.root,out)
        self.assertTrue((out/"shot_000.mp4").is_file())
        self.assertFalse((out/"render_receipt.json").exists())
    def test_voice_validator_refusal(self):
        def refuse(p,w):raise ValueError("invalid receipt")
        out=self.root/"no"
        with self.assertRaisesRegex(ValueError,"receipt"):prepare(self.s,self.root,self.root,out,voice_validator=refuse)
        self.assertFalse(out.exists())
