import json
from dataclasses import replace
import wave, struct
from io import BytesIO
from pathlib import Path
import pytest

from ai_commerce.scene_dub.consumer import consume_preview, draft_distribution
from ai_commerce.production_orchestration import a03_brain_acceptance as acceptance
from ai_commerce.production_orchestration import direct_local_lifecycle as lane
from ai_commerce.production_orchestration.contracts import LocalAuthorization, bytes_digest
from ai_commerce.production_orchestration.orchestrator import ProductionPipelineOrchestrator
from ai_commerce.creative.brain_aggregate import direct_a03_inputs
from ai_commerce.opportunity.bridge.cli import run_automation
from ai_commerce.product import build_evidence_pack, write_evidence_pack
from test_a03_brain_aggregate import make
from test_a03_brain_acceptance import _transfer
from test_a12_integration import _sample_snapshot, CAPTURE
from test_a06_a03_package_bridge import _motion_clip
from ai_commerce.scene_dub.scene_dub import plan, prepare
from ai_commerce.scene_dub.voice_jobs import generate_jobs
from test_direct_local_lifecycle import rows


@pytest.mark.parametrize("variant", ["B", "C"])
def test_scene_dub_real_direct_imported_preview_and_draft(tmp_path, monkeypatch, variant):
    pack = build_evidence_pack(_sample_snapshot(tmp_path, synthetic=True), ordinal=1,
                               as_of=CAPTURE, generated_at=CAPTURE)
    pack_path = tmp_path / "a12.json"
    write_evidence_pack(pack_path, pack)
    product = pack.listing["title"] + " synthetic fixture" if variant == "B" else "Original noncommercial fictional scene"
    sku = pack.listing["sku"] if variant == "B" else None
    editorial = dict(title="Original synthetic scene dub", caption="Fixture only; no product claims", hashtags=["fixture"])
    source = "3" * 40
    grant = LocalAuthorization(journey_id="journey:sd08-fixture", cycle_id="direct", job_id="sd08-fixture",
                               source_sha=source, authorization_ref="synthetic-owner-approval")
    owner = ProductionPipelineOrchestrator(state_dir=tmp_path / "prod", source_sha=source, local_authorization=grant)
    effects = ("IMPORT_SIGNALS", "AI_RESEARCH", "CREATE_BRIEF")
    req = dict(schema_version="A10ResearchRequest.v1", job_id=grant.job_id, source_sha=source,
               objective="Synthetic scene dub preview only", market="VN", locale="vi-VN", as_of=CAPTURE,
               lookback_days=30, topic="owner-assumption:"+product, allowed_effects=list(effects))
    pending = run_automation(req, base_dir=tmp_path / "a10", state_dir=tmp_path / "a10", source_sha=source,
                             mode="brain-research", permissions=effects, production=owner, direct_research=True)
    key = pending["research_request_sha256"]
    product_kwargs = dict(product_evidence_path=pack_path, product_evidence_sha256=bytes_digest(pack_path.read_bytes()),
                          product_evidence_id=pack.pack_id, product_subject=pack.subject) if sku else {}
    assert owner.select_direct_owner_assumption(key, product=product, owner_editorial=editorial,
                                               **product_kwargs).status == "SUCCESS"
    task = acceptance.register_a03_direct_task(owner, key)
    body = make()
    inputs = direct_a03_inputs(task)
    body.update({k: inputs[k] for k in ("request_sha256", "reservation_id", "correlation_id")})
    for draft in body["r2"]["explore"]: draft["source_refs"] = []
    body["r3"]["evidence_refs"] = []
    body["r3"]["production_spec"]["attributions"] = []
    spec = body["r3"]["production_spec"]
    spec["scenes"][0]["duration_seconds"] = 1.0
    spec["scenes"][1]["duration_seconds"] = 1.0 if sku else 1.5
    label = "Fixture" if sku else "Control"
    spec["scenes"][0]["speech_mode"] = "SPOKEN"
    for i, seg in enumerate(spec["script"]):
        seg.update(speech_mode="SPOKEN", language="vi", spoken_text=f"{label} {i+1}")
    accepted = acceptance.accept_a03_direct_result(owner, key, **_transfer(tmp_path, body))
    assert accepted.status == "R2_R3_DIRECT_OUTPUT_VERIFIED"
    status, readback, readiness = acceptance.inspect_a04_direct_readiness(owner, key)
    assert status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and readback == accepted
    assert readiness["a04_invoked"] is False
    store, _ = acceptance._direct_store(owner, key)
    r3 = store._read("brain-r3-results", accepted.r3_sha256)
    package = store._read("brain-production-packages", accepted.package_sha256)
    assert package["r2_receipt_sha256"] == r3["r2_receipt_sha256"] == accepted.r2_sha256
    for i, scene in enumerate(package["spec"]["scenes"]):
        _motion_clip(tmp_path / f"scene-{i}.mp4", fps=24, frames=int(scene["duration_seconds"]*24)+3*i)
    render_spec = dict(affiliate=variant=="B", cast={"x":"stock_mai_anh","y":"stock_thien_minh"}, cuts=[
        dict(scene_id="s1", source="scene-0.mp4", in_ms=0, duration_ms=1000,
             lines=[dict(role="x",text=f"{label} 1",from_ms=125,to_ms=500)]),
        dict(scene_id="s2", source="scene-1.mp4", in_ms=125, duration_ms=1000 if sku else 1500,
             lines=[dict(role="y",text=f"{label} 2",from_ms=125,to_ms=500)])])
    if sku:
        render_spec["cuts"][-1].update(sku=sku, callback="fixture payoff")
    voice_identity = {"model":"offline-test-fixture", "version":"1"}
    def voice(job):
        b = BytesIO()
        with wave.open(b, "wb") as stream:
            stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            stream.writeframes(struct.pack("<hh", 1000, -1000) * 6000)
        return b.getvalue()
    generate_jobs(plan(render_spec)["jobs"], tmp_path/"cache", tmp_path/"voices", voice, voice_identity)
    render_receipt = prepare(render_spec, tmp_path, tmp_path/"voices", tmp_path/"prepared",
                             voice_identity=voice_identity, synthetic_fixture=True)
    p = tmp_path/"prepared"/"preview_kwargs.json"
    kwargs = json.loads(p.read_text(encoding="utf8"))
    audio, srt = Path(kwargs["audio_wav"]), Path(kwargs["subtitles_srt"])
    receipt_path = p.with_name("render_receipt.json")
    common = dict(render_receipt=receipt_path, voice_identity=voice_identity, synthetic_fixture=True,
                  width=64,height=96,fps=24)
    grants = tuple(replace(grant, route_id=route) for route in lane.ROUTES)
    bad_spec = json.loads(json.dumps(render_spec)); bad_spec["cuts"][0]["duration_ms"] += 500
    with pytest.raises(ValueError, match="IDs or duration"):
        consume_preview(owner,key,grants=grants,preview_kwargs=p,variant=variant,render_spec=bad_spec,**common)
    if sku:
        other = json.loads(json.dumps(render_spec)); other["affiliate"] = False
        other["cuts"][-1].pop("sku"); other["cuts"][-1].pop("callback")
        with pytest.raises(ValueError, match="separate product-free"):
            consume_preview(owner,key,grants=grants,preview_kwargs=p,variant="C",render_spec=other,**common)
    # All failures precede dispatch and preserve existing A10 outbox.
    prior = rows(owner)
    for altered in (dict(render_receipt, plan_sha256="0"*64), dict(render_receipt, voice_receipts=[])):
        with pytest.raises(ValueError):
            consume_preview(owner,key,grants=grants,preview_kwargs=p,variant=variant,
                            render_spec=render_spec,**(common | {"render_receipt":altered}))
    with pytest.raises(ValueError, match="synthetic scope"):
        consume_preview(owner,key,grants=grants,preview_kwargs=p,variant=variant,
                        render_spec=render_spec,**(common | {"synthetic_fixture":False}))
    raw = audio.read_bytes(); audio.write_bytes(raw[:-2]+b"\x10\x00")
    with pytest.raises(ValueError, match="current media"):
        consume_preview(owner,key,grants=grants,preview_kwargs=p,variant=variant,render_spec=render_spec,**common)
    audio.write_bytes(raw)
    assert rows(owner) == prior
    original = lane.bridge.run_package
    calls = []
    def observed(*a, **k):
        calls.append(1)
        try: return original(*a, **k)
        except Exception as exc:
            print("E01 fixture error:", repr(exc)); raise
    monkeypatch.setattr(lane.bridge,"run_package",observed)
    result, output = consume_preview(owner,key,grants=grants,preview_kwargs=p,variant=variant,render_spec=render_spec,**common)
    assert [x.status for x in result] == ["SUCCESS"]*3 and calls == [1]
    assert result[1].receiver_receipt["generation_performed"] is False
    assert result[1].receiver_receipt["audio_source_sha256"] == bytes_digest(audio.read_bytes())
    assert result[1].receiver_receipt["srt_source_sha256"] == bytes_digest(srt.read_bytes())
    root = lane._root(owner,key)
    assert (root/"a08"/"subtitles.srt").read_bytes() == srt.read_bytes()
    assert output["caption"] == editorial["caption"]
    if sku:
        d = draft_distribution(output,owner=owner,key=key,variant="B",sku=sku,affiliate_url="https://affiliate.invalid/"+sku,fixture=True)
        assert d["affiliate_status"] == "FIXTURE_ONLY" and d["publication_authority"] == "NONE"
        with pytest.raises(ValueError): draft_distribution(output,owner=owner,key=key,variant="C")
        with pytest.raises(ValueError): draft_distribution(output,owner=owner,key=key,variant="B",sku="other")
        with pytest.raises(ValueError): draft_distribution(output,owner=owner,key=key,variant="B",sku=sku,affiliate_url="https://example.com/x")
    else:
        d = draft_distribution(output,owner=owner,key=key,variant="C")
        assert d["affiliate_url"] is None and d["sku"] is None and d["affiliate_status"] == "NONE"
        assert not output.get("product_advisory") and output.get("product_ref") is None
        with pytest.raises(ValueError): draft_distribution(output,owner=owner,key=key,variant="B",sku="other")
    before = rows(owner)
    def forbidden(*a, **k): pytest.fail("rerender or export")
    monkeypatch.setattr(lane.bridge,"run_package",forbidden)
    monkeypatch.setattr(lane.assisted,"export_a03_package",forbidden)
    repeat, out = consume_preview(owner,key,grants=grants,preview_kwargs=kwargs,variant=variant,render_spec=render_spec,**common)
    assert out == output and [r.event for r in repeat] == [r.event for r in result] and rows(owner) == before
