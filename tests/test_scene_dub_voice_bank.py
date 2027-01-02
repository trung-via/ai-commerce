"""Opt-in voice-bank custody and fixture contracts. No real voice, provider or lifecycle dispatch."""
import copy
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace, MappingProxyType
from hashlib import sha256
import struct
import wave
import zipfile
import warnings
import pytest

from ai_commerce.scene_dub import voice_bank as bank
from ai_commerce.scene_dub.voice_jobs import (request_for, cache_key, receipt_contract, generate_jobs,
    read_verified_snapshot, validate_receipt, _digest, _json, SCHEMA, CACHE_SCHEMA, LocalVieNeuProducer)
from ai_commerce.scene_dub.scene_dub import plan, soundtrack, stamp, ORIGIN
from ai_commerce.scene_dub import consumer
from ai_commerce.production_orchestration import contracts

IDENTITY = {"model":"offline-test-fixture", "version":"1", "model_revision":"a"*40, "codec_revision":"b"*40}
VOICE="bank_fixture_a"


def fixture_profile(root):
    d=root/"profiles";d.mkdir(parents=True)
    p=d/"fixture.npz"
    # Opaque synthetic bytes. Resolver verifies custody, not native NPZ decoding.
    p.write_bytes(b"synthetic-profile-not-a-voice")
    return p


def manifest(root, p, **changes):
    raw=p.read_bytes();row={"candidate_id":"fixture_not_real_voice", "profile_relative_path":"profiles/fixture.npz", "profile_sha256":sha256(raw).hexdigest(), "profile_bytes":len(raw),
        "source_sha256":"1"*64,"reference_sha256":"2"*64,"qa_receipt_sha256":"3"*64,"qa_status":bank.QA_EXACT,"reference_headroom_status":"NO_CLIP",
        "model_revision":IDENTITY["model_revision"],"codec_revision":IDENTITY["codec_revision"],
        "rhythm_hint":{"schema":bank.RHYTHM_SCHEMA,"mode":"ADVISORY_ONLY","source_audit_sha256":"4"*64,"control_receipt_sha256":"5"*64,
            "pause_target_ms":[224,288],"articulation_rate_milli_syllables_per_s":4200,"claim":"MEASURED_PROXY_NOT_EMOTION"}}
    row.update(changes)
    m={"schema":bank.MANIFEST_SCHEMA,"custody":"PRIVATE_LOCAL_ONLY","profiles":{VOICE:row}}; path=root/"manifest.json"; path.write_bytes(bank.canonical(m));return path


def selected(tmp_path, **changes):
    root=tmp_path/"private-bank";p=fixture_profile(root);m=manifest(root,p,**changes);sel=bank.select_local(root,"manifest.json",sha256(m.read_bytes()).hexdigest(),[VOICE],IDENTITY)
    return root,p,m,sel,{**IDENTITY,bank.PUBLIC_KEY:sel.public}


def job(voice=VOICE, **kw):
    j={"role":"fixture_role","text":"Original fixture only.","voice_id":voice,"start_ms":0,"end_ms":500,"start_sample":0,"end_sample":24000,"wav":"cue_001.wav"};j.update(kw);return j


def wav(value=1000, frames=480):
    b=BytesIO()
    with wave.open(b,"wb") as w:
        w.setnchannels(1);w.setsampwidth(2);w.setframerate(48000);w.writeframes(b"".join(struct.pack("<h", value if i%2 else -value) for i in range(frames)))
    return b.getvalue()


def test_stock_byte_identity_and_default_bank_rejected():
    i={"model":"offline-test-fixture","version":"1"};j={"role":"a","text":"Fixture only.","voice_id":"stock_mai_anh"}
    assert cache_key(j,i)=="097beaa85541fb4cdfb208fa561f4739998b89b844e0dcfa665e4473bcf410cc"
    assert receipt_contract(j,i)==(SCHEMA,CACHE_SCHEMA,"stock_preset_only")
    with pytest.raises(ValueError,match="VOICE_STOCK_ID_REQUIRED"):request_for(job(),i)


def test_private_selection_no_path_bytes_or_identity_claim(tmp_path):
    root,p,m,sel,i=selected(tmp_path);assert sel.resolve(VOICE)==p.read_bytes()
    req=request_for(job(),i);encoded=json.dumps(req)
    assert "profile_relative_path" not in encoded and str(root) not in encoded and "conditioning-private" not in encoded
    assert "synthetic-profile-not-a-voice" not in repr(sel)
    assert req["bank_profile"]["rhythm_hint"]["mode"]=="ADVISORY_ONLY"
    assert i[bank.PUBLIC_KEY]["identity_claim"]=="NONE" and i[bank.PUBLIC_KEY]["emotion_claim"]=="NONE"
    assert receipt_contract(job(),i)==(bank.BANK_RECEIPT_SCHEMA,bank.BANK_CACHE_SCHEMA,"bank_fixture_only")
    mutated=sel.public;mutated["profiles"][VOICE]["profile_sha256"]="7"*64
    assert sel.resolve(VOICE)==p.read_bytes() # public return is detached, immutable private bytes stay pinned
    p.write_bytes(b"changed after selection")
    assert sel.resolve(VOICE)!=p.read_bytes() # same verified snapshot rather than reopening mutable path
    with pytest.raises(ValueError,match="PROFILE_HASH_MISMATCH"):bank.select_local(root,"manifest.json",sha256(m.read_bytes()).hexdigest(),[VOICE],IDENTITY)


@pytest.mark.parametrize("change,match", [({"qa_status":"HOLD_ASR_OR_MUSIC_FLAG"},"QA_HOLD"), ({"reference_headroom_status":"OLD_CLIPPED_DIAGNOSTIC"},"HEADROOM_NOT_VETTED"), ({"profile_relative_path":"../outside.npz"},"PROFILE_PATH_INVALID"),({"profile_relative_path":"C:/outside.npz"},"PROFILE_PATH_INVALID"),({"model_revision":"c"*40},"MODEL_MISMATCH")])
def test_manifest_reject_wrong_candidates(tmp_path,change,match):
    root=tmp_path/"private-bank";p=fixture_profile(root);m=manifest(root,p,**change)
    with pytest.raises(ValueError,match=match):bank.select_local(root,"manifest.json",sha256(m.read_bytes()).hexdigest(),[VOICE],IDENTITY)


def test_manifest_pin_optin_and_public_tampering(tmp_path):
    root,p,m,sel,i=selected(tmp_path)
    with pytest.raises(ValueError,match="MANIFEST_HASH_MISMATCH"):bank.select_local(root,"manifest.json","0"*64,[VOICE],IDENTITY)
    with pytest.raises(ValueError,match="SELECTION_REQUIRED"):bank.select_local(root,"manifest.json",sha256(m.read_bytes()).hexdigest(),[],IDENTITY)
    with pytest.raises(ValueError,match="ID_NOT_SELECTED"):request_for(job("bank_fixture_unknown"),i)
    wrong=copy.deepcopy(i);wrong[bank.PUBLIC_KEY]["profiles"][VOICE]["rhythm_hint"]["pause_target_ms"]=[999]
    with pytest.raises(ValueError,match="PUBLIC_INVALID"):request_for(job(),wrong)
    with pytest.raises(ValueError,match="IDENTITY_PRIVATE_FIELD"):request_for(job(),{**i,"private_profile_path":str(p)})
    with pytest.raises(ValueError,match="DELIVERY_NOT_IMPLEMENTED"):request_for(job(delivery="deterministic_pause_applied"),i)
    real={**i,"model":"local-vieneu"}
    with pytest.raises(ValueError,match="NATIVE_OPTIN_REQUIRED"):receipt_contract(job(),real)


def test_cache_key_binds_public_rhythm_and_profile(tmp_path):
    root,p,m,s1,i1=selected(tmp_path);k1=cache_key(job(),i1)
    row=bank._decode(m.read_bytes())["profiles"][VOICE];hint=copy.deepcopy(row["rhythm_hint"]);hint["pause_target_ms"]=[300]
    m=manifest(root,p,rhythm_hint=hint);s2=bank.select_local(root,"manifest.json",sha256(m.read_bytes()).hexdigest(),[VOICE],IDENTITY);i2={**IDENTITY,bank.PUBLIC_KEY:s2.public}
    assert k1!=cache_key(job(),i2)
    assert cache_key(job(start_ms=20,end_ms=600,start_sample=960,end_sample=28800),i1)==k1
    p.write_bytes(b"synthetic profile replacement");m=manifest(root,p);s3=bank.select_local(root,"manifest.json",sha256(m.read_bytes()).hexdigest(),[VOICE],IDENTITY)
    assert k1!=cache_key(job(),{**IDENTITY,bank.PUBLIC_KEY:s3.public})


def brief():
    return {"affiliate":False,"cast":{"A":VOICE,"B":"stock_mai_anh"},"cuts":[
        {"scene_id":"s1","source":"fixture1.mp4","in_ms":0,"duration_ms":1000,"lines":[{"from_ms":0,"to_ms":500,"role":"A","text":"Original fixture A."}]},
        {"scene_id":"s2","source":"fixture2.mp4","in_ms":0,"duration_ms":1000,"lines":[{"from_ms":0,"to_ms":500,"role":"B","text":"Original fixture B."}]}]}


def test_mixed_plan_cache_receipt_and_exact_soundtrack(tmp_path):
    root,p,m,sel,i=selected(tmp_path);spec=brief();pl=plan(spec);calls=[]
    def producer(j):
        calls.append(j["voice_id"])
        if j["voice_id"]==VOICE:assert sel.resolve(VOICE)==p.read_bytes()
        return wav(1200 if j["voice_id"]==VOICE else 2000)
    rows=generate_jobs(pl["jobs"],tmp_path/"cache",tmp_path/"voices",producer,i)
    assert calls==[VOICE,"stock_mai_anh"]
    assert [r["schema"] for r in rows]==[bank.BANK_RECEIPT_SCHEMA,SCHEMA]
    assert [r["delivery_applied"] for r in rows]==["bank_fixture_only","stock_preset_only"]
    assert rows[0]["request"]["bank_profile"]["rhythm_hint"]["mode"]=="ADVISORY_ONLY"
    track,receipt_rows=soundtrack(pl,tmp_path/"voices",voice_identity=i,synthetic_fixture=True)
    assert len(track)==pl["duration_samples"]*2 and len(receipt_rows)==2
    assert struct.unpack_from("<h",track,0)[0]==-1200 and struct.unpack_from("<h",track,48000*2)[0]==-2000
    assert struct.unpack_from("<h",track,1000*2)[0]==0
    # Cached exact voice bytes can be re-materialized without a call.
    generate_jobs(pl["jobs"],tmp_path/"cache",tmp_path/"voices2",lambda j: pytest.fail("fixture producer replay"),i)
    r=copy.deepcopy(rows[0]);r["delivery_applied"]="local_reference_conditioning_only"
    with pytest.raises(ValueError,match="VOICE_RECEIPT_MISMATCH"):validate_receipt(pl["jobs"][0],tmp_path/"voices"/"cue_001.wav",r,i)
    # Native identity fails before creating cache/receipt output, no materialized effect.
    with pytest.raises(ValueError,match="NATIVE_OPTIN_REQUIRED"):generate_jobs(pl["jobs"],tmp_path/"native_cache",tmp_path/"native_output",lambda j: pytest.fail("native call"),{**i,"model":"local-vieneu"})
    assert not (tmp_path/"native_output").exists()


class ReadOnlyBoundary(RuntimeError):pass


@pytest.mark.parametrize("native_contract", [False, True])
def test_real_consumer_predispatch_validation_no_native_or_lifecycle(tmp_path,monkeypatch,native_contract):
    if native_contract:
        _, _, _, _, i, producer, _ = mock_native(tmp_path,monkeypatch)
    else:
        root,p,m,sel,i=selected(tmp_path); producer=lambda j:wav()
    fixture = not native_contract
    spec=brief();pl=plan(spec)
    generate_jobs(pl["jobs"],tmp_path/"cache",tmp_path/"voices",producer,i);track,voice_rows=soundtrack(pl,tmp_path/"voices",voice_identity=i,synthetic_fixture=fixture)
    audio=tmp_path/"dub.wav"
    with wave.open(str(audio),"wb") as out:out.setnchannels(1);out.setsampwidth(2);out.setframerate(48000);out.writeframes(track)
    subs=tmp_path/"dub.srt";subs.write_text("".join(f"{n}\n{stamp(j['start_ms'])} --> {stamp(j['end_ms'])}\n{j['text']}\n\n" for n,j in enumerate(pl["jobs"],1)),encoding="utf8")
    assets={}
    for k in ("s1","s2"):
        x=tmp_path/(k+".mp4");x.write_bytes(b"non-media-fixture-bytes-before-dispatch");assets[k]={"path":str(x),"asset_origin":ORIGIN}
    args=dict(imported_preview=True,scene_assets=assets,allow_motion=True,silence=False,audio_wav=str(audio),audio_origin=ORIGIN,subtitles_srt=str(subs),subtitle_origin=ORIGIN)
    # Real lane._intent hashes actual fixture bytes; readiness is mocked because no A04/E01 lifecycle executed.
    intent=consumer.lane._intent(assets,width=1080,height=1920,fps=24,silence=False,allow_motion=True,audio_wav=str(audio),audio_origin=ORIGIN,subtitles_srt=str(subs),subtitle_origin=ORIGIN,channel="tiktok")
    package=tmp_path/"package.json";package.write_text(json.dumps({"spec":{"scenes":[{"scene_id":"s1","duration_seconds":1.0},{"scene_id":"s2","duration_seconds":1.0}],"script":[{"scene_id":"s1","spoken_text":"Original fixture A."},{"scene_id":"s2","spoken_text":"Original fixture B."}]}}),encoding="utf8")
    monkeypatch.setattr(consumer.acceptance,"inspect_a04_direct_readiness",lambda *a:("A04_DIRECT_AGGREGATE_READINESS_VERIFIED",SimpleNamespace(package_sha256="7"*64),{}))
    monkeypatch.setattr(consumer.lane,"_source",lambda *a:(None,package,None,None));monkeypatch.setattr(consumer.lane,"_root",lambda *a:tmp_path/"would_be_lifecycle")
    monkeypatch.setattr(consumer.lane,"run_direct_local_lifecycle",lambda *a,**k: pytest.fail("NO lifecycle dispatch or native provider"))
    class Owner:
        def _write_immutable_bytes(self,*a,**k):raise ReadOnlyBoundary("passed pre-dispatch validation; stopped before write")
    rec={"status":"PREVIEW_ONLY","already_assembled":True,"plan_sha256":contracts.digest(pl),"duration_frames":pl["duration_frames"],"duration_samples":pl["duration_samples"],"affiliate":False,"media":{k:intent[k] for k in ("assets","audio","subtitles")},"audio_wav":intent["audio"]["path"],"subtitles_srt":intent["subtitles"]["path"],"voice_identity":i,"synthetic_fixture":fixture,"voice_receipts":voice_rows}
    kwargs=dict(grants=[],preview_kwargs=args,variant="C",render_spec=spec,render_receipt=rec,voice_identity=i,synthetic_fixture=fixture)
    with pytest.raises(ReadOnlyBoundary,match="passed pre-dispatch"):consumer.consume_preview(Owner(),"fixture",**kwargs)
    assert not (tmp_path/"would_be_lifecycle").exists()
    bad=copy.deepcopy(rec);bad["voice_receipts"][0]["receipt"]["delivery_applied"]="stock_preset_only";bad["voice_receipts"][0]["receipt_sha256"]=_digest(_json(bad["voice_receipts"][0]["receipt"]))
    with pytest.raises(ValueError,match="strict voice receipt"):consumer.consume_preview(Owner(),"fixture",**(kwargs|{"render_receipt":bad}))
    bad=copy.deepcopy(rec);bad["voice_receipts"][0]["receipt"]["request"]["bank_profile"]["rhythm_hint"]["pause_target_ms"]=[999];bad["voice_receipts"][0]["receipt_sha256"]=_digest(_json(bad["voice_receipts"][0]["receipt"]))
    with pytest.raises(ValueError,match="strict voice receipt"):consumer.consume_preview(Owner(),"fixture",**(kwargs|{"render_receipt":bad}))


def test_mixed_stock_never_bypasses_bank_identity_validation_or_leaks_selection(tmp_path):
    root,p,m,sel,i=selected(tmp_path)
    stock=job("stock_mai_anh")
    assert request_for(stock,i) == request_for(stock,IDENTITY)
    assert cache_key(stock,i) == cache_key(stock,IDENTITY)
    assert receipt_contract(stock,i) == (SCHEMA,CACHE_SCHEMA,"stock_preset_only")
    assert bank.PUBLIC_KEY not in request_for(stock,i)["identity"]
    for invalid, match in (({**i,"private_profile_path":str(p)},"IDENTITY_PRIVATE_FIELD"),
                           ({**i,bank.PUBLIC_KEY:{"profile_relative_path":str(p)}},"PUBLIC_FIELDS")):
        with pytest.raises(ValueError,match=match):request_for(stock,invalid)
    mutated=copy.deepcopy(i);mutated[bank.PUBLIC_KEY]["profiles"][VOICE]["profile_relative_path"]=str(p)
    with pytest.raises(ValueError,match="PUBLIC_INVALID"):request_for(stock,mutated)
    with pytest.raises(ValueError,match="SELECTION_REQUIRED"):
        bank.select_local(root,"manifest.json",sha256(m.read_bytes()).hexdigest(),[[]],IDENTITY)
    # Legacy stock requests remain byte-identical and bank selection changes do not
    # invalidate a stock cue whose actual synthesis request is unchanged.
    raw=bank._decode(m.read_bytes());hint=raw["profiles"][VOICE]["rhythm_hint"];hint["pause_target_ms"]=[500]
    m.write_bytes(bank.canonical(raw));other=bank.select_local(root,"manifest.json",sha256(m.read_bytes()).hexdigest(),[VOICE],IDENTITY)
    assert cache_key(stock,{**IDENTITY,bank.PUBLIC_KEY:other.public})==cache_key(stock,i)
    assert cache_key(job(),{**IDENTITY,bank.PUBLIC_KEY:other.public})!=cache_key(job(),i)


def npy(descr,shape,body):
    header=repr({"descr":descr,"fortran_order":False,"shape":shape}).encode("latin1")
    header+=b" "*((-10-len(header)-1)%64)+b"\n"
    return b"\x93NUMPY\x01\x00"+len(header).to_bytes(2,"little")+header+body


def profile_zip(embedding=None,codes=None,extra=()):
    emb = embedding if embedding is not None else npy("<f4",(192,),struct.pack("<192f",*([.5]*192)))
    c = codes if codes is not None else npy("<i8",(2,16),struct.pack("<32q",*range(32)))
    out=BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore",UserWarning)
        with zipfile.ZipFile(out,"w",zipfile.ZIP_DEFLATED) as z:
            z.writestr("speaker_emb.npy",emb);z.writestr("codes.npy",c)
            for name,data in extra:z.writestr(name,data)
    return out.getvalue()


def test_real_format_npz_header_and_values_stdlib():
    bank.validate_profile(profile_zip())
    # The ONNX SDK flattens the speaker vector and accepts integral codes;
    # the same exact conditioning semantics hold for alternative numeric dtype.
    bank.validate_profile(profile_zip(embedding=npy("<f8",(1,192),struct.pack("<192d",*([.25]*192))),
                                      codes=npy("<u2",(100,16),struct.pack("<1600H",*([1023]*1600)))))
    for payload,reason in (
        (b"not a zip","ARCHIVE_INVALID"),
        (profile_zip(extra=(("../x.npy",b"fake"),)),"ARCHIVE_FIELDS"),
        (profile_zip(extra=(("codes.npy",b"duplicate"),)),"ARCHIVE_FIELDS"),
        (profile_zip(embedding=b"x"*(bank.MAX_PRIVATE_PROFILE+1)),"ARCHIVE_SIZE"),
        (profile_zip(embedding=npy("|O8",(192,),b"a"*1536)),"NPY_DTYPE"),
        (profile_zip(embedding=npy("<f4",(191,),b"a"*764)),"EMBED_SHAPE_DTYPE"),
        (profile_zip(embedding=npy("<i4",(192,),b"a"*768)),"EMBED_SHAPE_DTYPE"),
        (profile_zip(embedding=npy("<f4",(192,),b"a"*767)),"NPY_SIZE"),
        (profile_zip(embedding=npy("<f4",(192,),struct.pack("<192f",*([0.]*192)))),"EMBED_INVALID"),
        (profile_zip(embedding=npy("<f4",(192,),struct.pack("<192f",*([float('nan')]*192)))),"EMBED_INVALID"),
        (profile_zip(embedding=npy("<f8",(192,),struct.pack("<192d",*([1e100]*192)))),"EMBED_INVALID"),
        (profile_zip(codes=npy("<i8",(101,16),b"a"*(101*16*8))),"CODES_SHAPE_DTYPE"),
        (profile_zip(codes=npy("<i8",(2,15),b"a"*(2*15*8))),"CODES_SHAPE_DTYPE"),
        (profile_zip(codes=npy("<f4",(2,16),b"a"*(2*16*4))),"CODES_SHAPE_DTYPE"),
        (profile_zip(codes=npy("<i8",(2,16),struct.pack("<32q",*([-1]*32)))),"CODES_RANGE"),
        (profile_zip(codes=npy("<i8",(2,16),struct.pack("<32q",*([1024]*32)))),"CODES_RANGE")):
        with pytest.raises(ValueError,match=reason):bank.validate_profile(payload)


def test_actual_numpy_load_on_synthetic_npz_only():
    np=pytest.importorskip("numpy")
    # Test actual SDK-array representation without any enrolled profile/inference.
    out=BytesIO();np.savez_compressed(out,speaker_emb=np.full(192,.25,dtype=np.float32),codes=np.arange(32,dtype=np.int64).reshape(2,16))
    result=bank.decode_profile(out.getvalue())
    assert result["speaker_emb"].shape==(192,) and result["speaker_emb"].dtype==np.float32
    assert result["codes"].shape==(2,16) and result["codes"].dtype==np.int64
    assert np.array_equal(result["codes"],np.arange(32).reshape(2,16))
    assert not result["speaker_emb"].flags.writeable and not result["codes"].flags.writeable
    for arr in result.values():_assert_immutable_numpy_chain(arr,np)
    assert np.array_equal(bank.decode_profile(profile_zip())["codes"],result["codes"])
    # Preserve logical row order and exact canonical dtypes across valid
    # alternate shape/endian/Fortran order input, not just native C arrays.
    out=BytesIO();expected=np.arange(32,dtype=np.int64).reshape(2,16)
    np.savez_compressed(out,speaker_emb=np.full((1,192),.25,dtype=">f8"),codes=np.asfortranarray(expected.astype(">i8")))
    alternate=bank.decode_profile(out.getvalue())
    assert alternate["speaker_emb"].shape==(192,) and alternate["speaker_emb"].dtype==np.float32
    assert alternate["codes"].dtype==np.int64 and np.array_equal(alternate["codes"],expected)
    for arr in alternate.values():_assert_immutable_numpy_chain(arr,np)


def native_selected(tmp_path):
    root=tmp_path/"native-private-fixture";p=fixture_profile(root);p.write_bytes(profile_zip())
    core={"model":bank.BANK_MODEL,"version":bank.BANK_SDK_VERSION,"model_revision":bank.BANK_MODEL_REVISION,
          "codec_repo":bank.BANK_CODEC,"codec_revision":bank.BANK_CODEC_REVISION,"stock_presets_sha256":"1"*64,
          "producer_sha256":"2"*64,"wav_store_sha256":"3"*64,"delivery_mode":"stock_preset_only"}
    m=manifest(root,p,model_revision=core["model_revision"],codec_revision=core["codec_revision"])
    sel=bank.select_local(root,"manifest.json",sha256(m.read_bytes()).hexdigest(),[VOICE],core)
    identity={**core,bank.PUBLIC_KEY:sel.public,"bank_conditioning_mode":bank.BANK_NATIVE_MODE,"bank_adapter_sha256":"6"*64}
    return root,p,m,sel,identity


def mock_native(tmp_path,monkeypatch):
    """Mock the *effect boundary* only; no SDK engine/real voice/real inference."""
    root,p,m,sel,i=native_selected(tmp_path);calls=[];profile={"speaker_emb":object(),"codes":object()}
    def decode(raw):
        assert raw==p.read_bytes();bank.validate_profile(raw);calls.append(("decode",bank.digest(raw)))
        return SimpleNamespace(materialize=lambda:dict(profile))
    monkeypatch.setattr("ai_commerce.scene_dub.voice_jobs.decode_profile_snapshot",decode)
    class Backend:
        def infer_stream(self,text,**kw):
            calls.append(("bank",text,kw));assert kw=={"voice":profile,**bank.BANK_SAMPLING};yield b"fake-chunk"
    class Session:
        voice="stock-not-mutated"
        def _open(self):return Backend()
        def stream(self,cue):calls.append(("stock",self.voice,cue.text));yield b"fake-chunk"
    class Store:
        def __init__(self,path):self.payload=None
        def synthesize(self,cue,chunks):
            assert list(chunks)==[b"fake-chunk"]
            self.payload=wav();return SimpleNamespace(wav_sha256=_digest(self.payload)),True
        def read_verified(self,cue):return None,self.payload
    producer=LocalVieNeuProducer.__new__(LocalVieNeuProducer)
    producer.identity=i;producer._bank_selection=sel;producer._bank_profiles={};producer.session=Session()
    producer.revision=SimpleNamespace(NarrationCue=lambda *a:SimpleNamespace(text=a[3]))
    producer.store=SimpleNamespace(VoiceoverWavStore=Store)
    return root,p,m,sel,i,producer,calls


def test_native_explicit_local_producer_only_stock_cache_and_receipt(tmp_path,monkeypatch):
    root,p,m,sel,i,producer,calls=mock_native(tmp_path,monkeypatch)
    b=job();a=job("stock_mai_anh",wav="cue_002.wav")
    assert receipt_contract(b,i)==(bank.BANK_RECEIPT_SCHEMA,bank.BANK_CACHE_SCHEMA,bank.BANK_NATIVE_MODE)
    ordinary={k:v for k,v in i.items() if k not in bank.BANK_IDENTITY_FIELDS}
    assert cache_key(a,i)==cache_key(a,ordinary)
    with pytest.raises(ValueError,match="LOCAL_PRODUCER_REQUIRED"):
        generate_jobs([a,b],tmp_path/"bad-cache",tmp_path/"bad-out",lambda j:pytest.fail("native bank generic effect"),i)
    assert not (tmp_path/"bad-cache").exists() and not (tmp_path/"bad-out").exists()
    with pytest.raises(ValueError,match="NATIVE_IDENTITY_MISMATCH"):
        receipt_contract(b,{**i,"version":"wrong"})
    with pytest.raises(ValueError,match="PRIVATE_SELECTION_REQUIRED"):
        producer.validate_bank_job(b,{**i,"producer_sha256":"9"*64})
    assert producer.session.voice=="stock-not-mutated"
    rr=generate_jobs([b],tmp_path/"cache",tmp_path/"bank",producer,i)
    assert producer.session.voice=="stock-not-mutated"
    assert rr[0]["delivery_applied"]==bank.BANK_NATIVE_MODE and rr[0]["schema"]==bank.BANK_RECEIPT_SCHEMA
    assert "profile_relative_path" not in _json(rr[0]).decode() and "synthetic-profile" not in _json(rr[0]).decode()
    assert calls[0]==("decode",bank.digest(p.read_bytes())) and calls[1][0]=="bank" and len(calls)==2
    generate_jobs([b,a],tmp_path/"cache",tmp_path/"mixed",producer,i)
    assert len(calls)==3 and calls[-1]==("stock","Mai Anh",a["text"])
    assert validate_receipt(b,tmp_path/"mixed"/b["wav"],rr[0],i)==rr[0]
    tampered=copy.deepcopy(rr[0]);tampered["delivery_applied"]="bank_fixture_only"
    with pytest.raises(ValueError,match="VOICE_RECEIPT_MISMATCH"):
        validate_receipt(b,tmp_path/"mixed"/b["wav"],tampered,i)


def reseal(public):
    public["selection_sha256"]=bank.digest(bank.canonical({k:v for k,v in public.items() if k!="selection_sha256"}))
    return bank.canonical(public)


def test_local_selection_factory_and_exact_snapshot_contract(tmp_path):
    root,p,m,sel,i=native_selected(tmp_path)
    raw=sel.resolve(VOICE); public=sel.public
    public["profiles"][VOICE]["profile_bytes"]+=1; sealed=reseal(public)
    # Reproduces the old synthetic 450-vs-451 byte constructor bypass.
    with pytest.raises(ValueError,match="SELECTION_FACTORY_REQUIRED"):
        bank.LocalSelection(sealed,MappingProxyType({VOICE:raw}))
    forged=object.__new__(bank.LocalSelection)
    object.__setattr__(forged,"_public_bytes",sealed)
    object.__setattr__(forged,"_profile_bytes",MappingProxyType({VOICE:raw}))
    with pytest.raises(ValueError,match="SELECTION_FACTORY_REQUIRED"):_=forged.public
    with pytest.raises(ValueError,match="SELECTION_FACTORY_REQUIRED"):forged.resolve(VOICE)
    # Defense in depth against accidentally corrupted in-process snapshots;
    # object.__setattr__ intentionally bypasses frozen for these synthetic tests.
    original_public=bank.canonical(sel.public)
    object.__setattr__(sel,"_public_bytes",sealed)
    with pytest.raises(ValueError,match="PROFILE_SIZE_MISMATCH"):sel.resolve(VOICE)
    object.__setattr__(sel,"_public_bytes",original_public)
    for values,reason in (({VOICE:bytearray(raw)},"PROFILE_BYTES_TYPE"),
                          ({VOICE:raw[:-1]},"PROFILE_SIZE_MISMATCH"),
                          ({VOICE:bytes([raw[0]^1])+raw[1:]},"PROFILE_HASH_MISMATCH"),
                          ({VOICE:raw,"bank_extra":raw},"PRIVATE_SELECTION_MISMATCH")):
        object.__setattr__(sel,"_profile_bytes",MappingProxyType(values))
        with pytest.raises(ValueError,match=reason):sel.resolve(VOICE)
    object.__setattr__(sel,"_profile_bytes",MappingProxyType({VOICE:raw}))
    assert sel.resolve(VOICE)==raw
    # Factory still verifies the actual manifest bytes and profile length.
    bad_manifest=bank._decode(m.read_bytes());bad_manifest["profiles"][VOICE]["profile_bytes"]+=1
    m.write_bytes(bank.canonical(bad_manifest))
    with pytest.raises(ValueError,match="PROFILE_HASH_MISMATCH"):
        bank.select_local(root,"manifest.json",bank.digest(m.read_bytes()),[VOICE],i)


def test_native_warm_decoded_cache_never_bypasses_exact_selection(tmp_path,monkeypatch):
    root,p,m,sel,i,producer,calls=mock_native(tmp_path,monkeypatch)
    b=job(); original=p.read_bytes()
    returned=producer.validate_bank_job(b,i)
    assert calls==[("decode",bank.digest(original))]
    original_codes=returned["codes"]
    returned["codes"]=object()
    assert producer.validate_bank_job(b,i)["codes"] is original_codes
    assert len(calls)==1
    # A legitimate later selection for the same voice ID has different bytes.
    changed=profile_zip(codes=npy("<i8",(2,16),struct.pack("<32q",*([321]*32))))
    assert changed!=original;p.write_bytes(changed)
    m=manifest(root,p,model_revision=i["model_revision"],codec_revision=i["codec_revision"])
    second=bank.select_local(root,"manifest.json",bank.digest(m.read_bytes()),[VOICE],i)
    i2={**i,bank.PUBLIC_KEY:second.public};producer.identity=i2;producer._bank_selection=second
    producer.validate_bank_job(b,i2)
    assert calls==[("decode",bank.digest(original)),("decode",bank.digest(changed))]
    assert len(producer._bank_profiles)==2 and cache_key(b,i2)!=cache_key(b,i)
    stock=job("stock_mai_anh");assert cache_key(stock,i2)==cache_key(stock,i)
    # Even the warm decode cannot accept a resealed incorrect public length.
    bad=second.public;bad["profiles"][VOICE]["profile_bytes"]+=1
    object.__setattr__(second,"_public_bytes",reseal(bad))
    i3={**i2,bank.PUBLIC_KEY:second.public};producer.identity=i3
    with pytest.raises(ValueError,match="PROFILE_SIZE_MISMATCH"):
        generate_jobs([b],tmp_path/"no-cache",tmp_path/"no-out",producer,i3)
    assert len(calls)==2 and not (tmp_path/"no-cache").exists() and not (tmp_path/"no-out").exists()
    forged=object.__new__(bank.LocalSelection)
    object.__setattr__(forged,"_public_bytes",bank.canonical(i2[bank.PUBLIC_KEY]))
    object.__setattr__(forged,"_profile_bytes",MappingProxyType({VOICE:changed}))
    producer._bank_selection=forged;producer.identity=i2
    with pytest.raises(ValueError,match="SELECTION_FACTORY_REQUIRED"):
        generate_jobs([b],tmp_path/"no-cache-2",tmp_path/"no-out-2",producer,i2)
    assert len(calls)==2 and not (tmp_path/"no-cache-2").exists() and not (tmp_path/"no-out-2").exists()


def _assert_immutable_numpy_chain(array,np):
    assert array.flags.c_contiguous and not array.flags.writeable
    # Setting write=True on the returned view or any NumPy ancestor must
    # fail; the ultimate backing store is immutable rather than just flagged.
    for initial in (array,array.view(),array.reshape(-1),np.asarray(array)):
        current=initial
        while isinstance(current,np.ndarray):
            assert not current.flags.writeable
            with pytest.raises(ValueError):current.setflags(write=True)
            with pytest.raises(ValueError):current.flat[0]=123
            current=current.base
        assert isinstance(current,(bytes,memoryview)) and memoryview(current).readonly
    separate=array.copy();assert separate.flags.writeable and not np.shares_memory(separate,array)
    separate.flat[0]=123


def test_real_numpy_warm_cache_arrays_cannot_be_made_writable(tmp_path):
    np=pytest.importorskip("numpy")
    # Actual decoder + real NumPy, synthetic selected profile only. No SDK,
    # backend/session, voice store or inference is invoked.
    _,_,_,sel,i=native_selected(tmp_path)
    producer=LocalVieNeuProducer.__new__(LocalVieNeuProducer)
    producer.identity=i;producer._bank_selection=sel;producer._bank_profiles={}
    first=producer.validate_bank_job(job(),i)
    assert first["speaker_emb"].shape==(192,) and first["speaker_emb"].dtype==np.float32
    assert first["codes"].shape==(2,16) and first["codes"].dtype==np.int64
    assert float(first["speaker_emb"].flat[0])==.5 and int(first["codes"].flat[0])==0
    expected={k:v.tobytes() for k,v in first.items()}
    for arr in first.values():_assert_immutable_numpy_chain(arr,np)
    # Read-only bytes do not freeze ndarray metadata. Ordinary NumPy shape
    # and dtype assignment must not alter the next request's objects.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore",DeprecationWarning)
        first["speaker_emb"].shape=(1,192)
        first["codes"].dtype=np.uint8
        assert first["codes"].shape==(2,128)
        first["speaker_emb"].base.shape=(12,16)
    warm=producer.validate_bank_job(job(),i)
    assert warm["speaker_emb"].shape==(192,) and warm["speaker_emb"].dtype==np.float32
    assert warm["codes"].shape==(2,16) and warm["codes"].dtype==np.int64
    assert {k:v.tobytes() for k,v in warm.items()}==expected
    assert all(warm[k] is not first[k] and warm[k].base is not first[k].base for k in warm)
    first["codes"]=np.full((2,16),123,dtype=np.int64)
    again=producer.validate_bank_job(job(),i)
    assert {k:v.tobytes() for k,v in again.items()}==expected
    assert len(producer._bank_profiles)==1
    snapshot=next(iter(producer._bank_profiles.values()))
    assert type(snapshot.speaker_bytes) is bytes and type(snapshot.codes_bytes) is bytes and snapshot.codes_shape==(2,16)
    for arr in again.values():_assert_immutable_numpy_chain(arr,np)


def test_bank_request_metadata_not_shared_with_active_identity(tmp_path):
    _,_,_,_,i=native_selected(tmp_path);j=job()
    stable=_json(request_for(j,i));declared=i[bank.PUBLIC_KEY]["profiles"][VOICE]["profile_bytes"]
    # Detachment must not change the existing serialized request/cache key.
    prior_shape={"text":j["text"],"voice_id":VOICE,"bank_profile":i[bank.PUBLIC_KEY]["profiles"][VOICE],
                 "delivery":"reference_conditioning_only","identity":i}
    assert stable==_json(prior_shape) and cache_key(j,i)==_digest(_json(prior_shape))
    returned=request_for(j,i)
    returned["bank_profile"]["profile_bytes"]+=1
    assert returned["identity"][bank.PUBLIC_KEY]["profiles"][VOICE]["profile_bytes"]==declared
    returned["identity"]["model"]="caller-edited-copy"
    returned["identity"][bank.PUBLIC_KEY]["profiles"][VOICE]["profile_bytes"]+=2
    assert i["model"]==bank.BANK_MODEL and i[bank.PUBLIC_KEY]["profiles"][VOICE]["profile_bytes"]==declared
    assert _json(request_for(j,i))==stable
