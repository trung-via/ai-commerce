import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import shutil, subprocess, wave, sys
from io import BytesIO
from ai_commerce.scene_dub.voice_jobs import generate_jobs

IDENTITY = {"model": "offline-test-fixture", "version": "1"}

def voiced_pcm():
    b = BytesIO()
    with wave.open(b, "wb") as w:
        w.setparams((1,2,48000,0,"NONE","NONE"));w.writeframes(b"\x20\x00\xe0\xff"*600)
    return b.getvalue()
from ai_commerce.scene_dub.scene_dub import plan, prepare, probe, soundtrack

def brief():
    return {"affiliate":False,"cast":{"A":"stock_mai_anh","B":"stock_thien_minh"},"cuts":[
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
        self.voices = self.root/"voices"
        generate_jobs(plan(self.s)["jobs"], self.root/"cache", self.voices,
                      lambda _: voiced_pcm(), IDENTITY)
    def prepare(self, out, **kw):
        return prepare(self.s,self.root,self.voices,out,voice_identity=IDENTITY,
                       synthetic_fixture=True,**kw)

    def test_fractional_frames_and_pixels(self):
        self.s["cuts"][1].update(framing="crop",framing_reason="Fill for color chart")
        r=self.prepare(self.root/"out")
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
            with self.assertRaises(subprocess.TimeoutExpired):self.prepare(out)
        self.assertTrue((out/"shot_000.mp4").is_file())
        self.assertFalse((out/"render_receipt.json").exists())
    def test_voice_receipt_refusal(self):
        out=self.root/"no"
        with self.assertRaisesRegex(ValueError,"VOICE_IDENTITY_REQUIRED"):
            prepare(self.s,self.root,self.voices,out)
        with self.assertRaisesRegex(ValueError,"VOICE_SYNTHETIC_FIXTURE_EXPLICIT"):
            prepare(self.s,self.root,self.voices,out,voice_identity=IDENTITY)
        self.s["cuts"][0]["lines"][0]["text"]="Synthetix speech fixture"
        with self.assertRaisesRegex(ValueError,"VOICE_RECEIPT_MISMATCH"):
            self.prepare(out)
        self.assertFalse(out.exists())

    def test_cli_requires_identity_and_disallows_fixture(self):
        spec=self.root/"spec.json";spec.write_text(json.dumps(self.s),encoding="utf8")
        identity=self.root/"identity.json";identity.write_text(json.dumps(IDENTITY),encoding="utf8")
        out=self.root/"no"
        cmd=[sys.executable,"-m","ai_commerce.scene_dub.scene_dub",str(spec),
             "--prepare",str(self.voices),str(out)]
        for args, error in (([], "--prepare requires --voice-identity"),
                            (["--voice-identity",str(identity)],"VOICE_SYNTHETIC_FIXTURE_EXPLICIT")):
            r=subprocess.run(cmd+args,capture_output=True,text=True,timeout=30)
            self.assertNotEqual(r.returncode,0)
            self.assertIn(error,r.stderr)
            self.assertFalse(out.exists())

    def test_swapped_and_dc_wav_no_output(self):
        out=self.root/"no"
        # Distinct same-length, valid-format audio without a corresponding receipt.
        p=self.voices/"cue_001.wav"
        data=p.read_bytes()
        side=p.with_suffix(".json")
        original=side.read_bytes()
        side.write_bytes((self.voices/"cue_002.json").read_bytes())
        with self.assertRaisesRegex(ValueError,"VOICE_RECEIPT_MISMATCH"):
            self.prepare(out)
        self.assertFalse(out.exists())
        side.write_bytes(original)
        changed=bytearray(data);changed[-2:]=b"\x30\x00";p.write_bytes(changed)
        with self.assertRaisesRegex(ValueError,"VOICE_RECEIPT_MISMATCH"):
            self.prepare(out)
        self.assertFalse(out.exists())
        with wave.open(str(p),"wb") as w:
            w.setparams((1,2,48000,0,"NONE","NONE"));w.writeframes(b"\x20\x00"*1200)
        with self.assertRaisesRegex(ValueError,"VOICE_WAV_SILENT_OR_DC"):
            self.prepare(out)
        self.assertFalse(out.exists())

    def test_snapshot_not_reopened(self):
        from ai_commerce.scene_dub.voice_jobs import read_verified_snapshot
        orig = read_verified_snapshot
        p=self.voices/"cue_001.wav"
        def after_snapshot(job, path, *args):
            row=orig(job,path,*args)
            if path==p: path.write_bytes(b"invalid replacement")
            return row
        with patch("ai_commerce.scene_dub.scene_dub.read_verified_snapshot",side_effect=after_snapshot):
            track, receipts=soundtrack(plan(self.s),self.voices,voice_identity=IDENTITY,synthetic_fixture=True)
        self.assertEqual(track[:4], b"\x20\x00\xe0\xff")
        self.assertEqual(len(receipts),3)
        self.assertTrue(receipts[0]["receipt_sha256"])
