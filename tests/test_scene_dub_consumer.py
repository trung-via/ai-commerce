import json
from dataclasses import replace
import wave, struct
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
from test_a06_m6_audio_srt_assisted import captions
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
    spec["scenes"][1]["duration_seconds"] = 2.0 if sku else 2.5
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
    assets = {scene["scene_id"]: {"path": str(_motion_clip(tmp_path / f"scene-{i}.mp4", fps=2,
              frames=int(scene["duration_seconds"]*2))), "asset_origin":"LOCAL_IMPORTED_PREVIEW"}
              for i, scene in enumerate(package["spec"]["scenes"])}
    total = sum(s["duration_seconds"] for s in package["spec"]["scenes"])
    audio = tmp_path / "dub.wav"
    with wave.open(str(audio), "wb") as stream:
        stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        stream.writeframes(struct.pack("<hh", 1000, -1000) * int(total * 24000))
    srt = captions(tmp_path / "dub.srt", f"1\n00:00:00,500 --> 00:00:02,000\n{label} 1\n\n2\n00:00:05,000 --> 00:00:06,000\n{label} 2\n\n")
    render_spec = dict(affiliate=variant=="B", cast={"x":"voice1","y":"voice2"}, cuts=[
        dict(scene_id="s1", source="scene-0.mp4", in_ms=0, duration_ms=4500,
             lines=[dict(role="x",text=f"{label} 1",from_ms=500,to_ms=2000)]),
        dict(scene_id="s2", source="scene-1.mp4", in_ms=0, duration_ms=2000 if sku else 2500,
             lines=[dict(role="y",text=f"{label} 2",from_ms=500,to_ms=1500)])])
    if sku:
        render_spec["cuts"][-1].update(sku=sku, callback="fixture payoff")
    kwargs = dict(imported_preview=True, scene_assets=assets, allow_motion=True, silence=False,
                  audio_wav=str(audio), audio_origin="LOCAL_IMPORTED_PREVIEW", subtitles_srt=str(srt),
                  subtitle_origin="LOCAL_IMPORTED_PREVIEW")
    p = tmp_path / "preview_kwargs.json"
    p.write_text(json.dumps(kwargs), encoding="utf8")
    grants = tuple(replace(grant, route_id=route) for route in lane.ROUTES)
    bad_spec = json.loads(json.dumps(render_spec)); bad_spec["cuts"][0]["duration_ms"] += 500
    with pytest.raises(ValueError, match="IDs or duration"):
        consume_preview(owner,key,grants=grants,preview_kwargs=p,variant=variant,render_spec=bad_spec,width=64,height=96,fps=2)
    if sku:
        other = json.loads(json.dumps(render_spec)); other["affiliate"] = False
        other["cuts"][-1].pop("sku"); other["cuts"][-1].pop("callback")
        with pytest.raises(ValueError, match="separate product-free"):
            consume_preview(owner,key,grants=grants,preview_kwargs=p,variant="C",render_spec=other,width=64,height=96,fps=2)
    original = lane.bridge.run_package
    calls = []
    def observed(*a, **k):
        calls.append(1)
        return original(*a, **k)
    monkeypatch.setattr(lane.bridge,"run_package",observed)
    result, output = consume_preview(owner,key,grants=grants,preview_kwargs=p,variant=variant,render_spec=render_spec,width=64,height=96,fps=2)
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
    repeat, out = consume_preview(owner,key,grants=grants,preview_kwargs=kwargs,variant=variant,render_spec=render_spec,width=64,height=96,fps=2)
    assert out == output and [r.event for r in repeat] == [r.event for r in result] and rows(owner) == before
