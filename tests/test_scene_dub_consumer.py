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


def test_scene_dub_real_direct_imported_preview_and_draft(tmp_path, monkeypatch):
    pack = build_evidence_pack(_sample_snapshot(tmp_path, synthetic=True), ordinal=1,
                               as_of=CAPTURE, generated_at=CAPTURE)
    pack_path = tmp_path / "a12.json"
    write_evidence_pack(pack_path, pack)
    product = pack.listing["title"] + " synthetic fixture"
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
    assert owner.select_direct_owner_assumption(key, product=product, owner_editorial=editorial,
               product_evidence_path=pack_path, product_evidence_sha256=bytes_digest(pack_path.read_bytes()),
               product_evidence_id=pack.pack_id, product_subject=pack.subject).status == "SUCCESS"
    task = acceptance.register_a03_direct_task(owner, key)
    body = make()
    inputs = direct_a03_inputs(task)
    body.update({k: inputs[k] for k in ("request_sha256", "reservation_id", "correlation_id")})
    for draft in body["r2"]["explore"]: draft["source_refs"] = []
    body["r3"]["evidence_refs"] = []
    body["r3"]["production_spec"]["attributions"] = []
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
    srt = captions(tmp_path / "dub.srt", "1\n00:00:00,500 --> 00:00:02,000\nFixture one\n\n2\n00:00:05,000 --> 00:00:08,000\nFixture two\n")
    kwargs = dict(imported_preview=True, scene_assets=assets, allow_motion=True, silence=False,
                  audio_wav=str(audio), audio_origin="LOCAL_IMPORTED_PREVIEW", subtitles_srt=str(srt),
                  subtitle_origin="LOCAL_IMPORTED_PREVIEW")
    p = tmp_path / "preview_kwargs.json"
    p.write_text(json.dumps(kwargs), encoding="utf8")
    grants = tuple(replace(grant, route_id=route) for route in lane.ROUTES)
    original = lane.bridge.run_package
    calls = []
    def observed(*a, **k):
        calls.append(1)
        return original(*a, **k)
    monkeypatch.setattr(lane.bridge,"run_package",observed)
    result, output = consume_preview(owner,key,grants=grants,preview_kwargs=p,width=64,height=96,fps=2)
    assert [x.status for x in result] == ["SUCCESS"]*3 and calls == [1]
    assert result[1].receiver_receipt["generation_performed"] is False
    assert result[1].receiver_receipt["audio_source_sha256"] == bytes_digest(audio.read_bytes())
    assert result[1].receiver_receipt["srt_source_sha256"] == bytes_digest(srt.read_bytes())
    root = lane._root(owner,key)
    assert (root/"a08"/"subtitles.srt").read_bytes() == srt.read_bytes()
    assert output["caption"] == editorial["caption"]
    sku = pack.listing["sku"]
    d = draft_distribution(output,variant="B",sku=sku,affiliate_url="https://affiliate.invalid/"+sku,fixture=True)
    assert d["affiliate_status"] == "FIXTURE_ONLY" and d["publication_authority"] == "NONE"
    assert draft_distribution(output,variant="C")["affiliate_url"] is None
    with pytest.raises(ValueError): draft_distribution(output,variant="B",sku="other")
    with pytest.raises(ValueError): draft_distribution(output,variant="B",sku=sku,affiliate_url="https://example.com/x")
    before = rows(owner)
    def forbidden(*a, **k): pytest.fail("rerender or export")
    monkeypatch.setattr(lane.bridge,"run_package",forbidden)
    monkeypatch.setattr(lane.assisted,"export_a03_package",forbidden)
    repeat, out = consume_preview(owner,key,grants=grants,preview_kwargs=kwargs,width=64,height=96,fps=2)
    assert out == output and [r.event for r in repeat] == [r.event for r in result] and rows(owner) == before




