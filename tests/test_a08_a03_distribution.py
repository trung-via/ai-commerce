"""A03 M4/M6 -> A08 manual-review only, exact local test fixtures."""
import json
import os
import shutil
from pathlib import Path

import pytest

from ai_commerce.cli import main
from ai_commerce.core.provenance import canonical_bytes, sha256_bytes
from ai_commerce.creative.briefs import intake_brief, brief_digest
from ai_commerce.distribution.a03_assisted import export_a03_package, inspect_a03_package, QA
from ai_commerce.distribution.assisted import DistributionError
from ai_commerce.distribution.receipt import PublicationJournal
from ai_commerce.e2e.a03_package_bridge import run_package, verify_package
from test_a06_a03_package_bridge import make_owner, stills
from test_a06_m6_audio_srt_assisted import wav, captions


def rewrite(path, record):
    path.write_bytes(canonical_bytes(record))


def fixture_source(root, *, audio=True):
    package, receipt, payload = make_owner(root)
    brief = intake_brief("Show a fictional planning preview, no product claim.", brief_id="fixture")
    path = root / "brief.json"
    rewrite(path, brief)
    payload["selection"]["source_brief_digest"] = brief_digest(brief)
    rewrite(package, payload)
    old = json.loads(receipt.read_bytes())
    old["package_sha256"] = sha256_bytes(package.read_bytes())
    rewrite(receipt, old)
    kw = ({"audio_wav": wav(root / "fixture.wav"), "audio_origin": "SYNTHETIC_FIXTURE",
           "subtitles_srt": captions(root / "fixture.srt"), "subtitle_origin": "SYNTHETIC_FIXTURE"} if audio else {})
    source = root / "run"
    run_package(package, stills(root), source, owner_receipt=receipt, width=64, height=96, fps=2, **kw)
    return source, path


@pytest.fixture(scope="module")
def m6(tmp_path_factory):
    return fixture_source(tmp_path_factory.mktemp("m7-m6"))


@pytest.fixture(scope="module")
def m4(tmp_path_factory):
    return fixture_source(tmp_path_factory.mktemp("m7-m4"), audio=False)


def test_audio_srt_native_derived_advisory_and_manual_bundle(m6, tmp_path, monkeypatch):
    import socket
    import urllib.request
    def denied(*args, **kwargs):
        pytest.fail("M7 attempted network access")
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(urllib.request, "urlopen", denied)
    source, brief = m6
    original = verify_package(source)
    assert original["ffprobe_full_decode"] is True
    assert original["audio_origin"] == "SYNTHETIC_FIXTURE"
    output = tmp_path / "export"
    record = export_a03_package(source, output, channel="tiktok", brief=brief)
    assert record == inspect_a03_package(output, source=source)
    assert record["schema_version"] == "A08A03DistributionPackage.v1"
    assert record["platform"] == "TIKTOK" and record["surface"] == "VIDEO"
    assert record["output_format"] == "VERTICAL_SHORT"
    assert record["publication_status"] == "NOT_ATTEMPTED" and record["rights_status"] == "UNKNOWN"
    assert record["factual_status"] == "UNVERIFIED" and record["product_ref"] is None
    assert record["capability"] == {"decision": "UNKNOWN", "verification": "OFFLINE_RECORDED_NOT_LIVE_VERIFIED",
                                     "reason_codes": ["NO_MATCHING_SNAPSHOT"]}
    assert record["inspection"]["scope"] == "ORIGINAL_SOURCE_CUSTODY_AND_FULL_DECODE"
    assert record["inspection"]["source_full_decode"] == "VERIFIED"
    assert inspect_a03_package(output)["inspection"]["original_source"] == "ORIGINAL_SOURCE_UNVERIFIED"
    assert (output / "video.mp4").read_bytes() == (source / "video.mp4").read_bytes()
    assert (output / "subtitles.srt").read_bytes() == (source / "subtitles.srt").read_bytes()
    qa = json.loads((output / QA).read_bytes())
    assert qa["schema_version"] == "BQ02aPackageAdvisory.v1" and qa["original_causal_plan"] == "NOT_SUPPLIED"
    assert qa["status"] == "UNKNOWN" and qa["release_authorization"] == "NONE"
    assert qa["derived_plan_state"] == "DERIVED_SIMULATED_ONLY"
    assert qa["source_brief_sha256"] == sha256_bytes(brief.read_bytes())
    native = qa["derived_native_critique"]
    assert native["schema_version"] == "BQ02aPreflightCritique.v1"
    assert native["plan"]["execution_state"] == "SIMULATED_ONLY" and native["media_state"] == "NOT_INSPECTED"
    assert native["plan"]["edges"] == [] and native["plan"]["audio"]["mode"] == "UNKNOWN"
    assert [(x["start_ms"], x["end_ms"]) for x in native["plan"]["shots"]] == [(0,3000),(3000,9000),(9000,18000),(18000,24000)]
    assert not (source / "custody" / QA).exists()
    assert verify_package(source) == original
    journal = PublicationJournal(tmp_path / "publication.sqlite")
    state = journal.create(output, idempotency_key="fixture-manual-intent")
    assert state["state"] == "MANUAL_ACTION_REQUIRED" and state["events"] == 0
    assert journal.get(state["publication_id"]) == state


def test_m4_missing_brief_unknown_not_gate_and_cli_alias(m4, tmp_path, capsys):
    source, _ = m4
    output = tmp_path / "m4"
    assert main(["creative-e2e", "export-assisted", "--run", str(source), "--output", str(output), "--channel", "youtube_shorts"]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["surface"] == "SHORT" and record["subtitles_sha256"] is None
    assert not (output / "subtitles.srt").exists()
    qa = json.loads((output / QA).read_bytes())
    assert qa["status"] == "UNKNOWN" and qa["derived_native_critique"] is None
    assert qa["derived_plan_state"] == "SOURCE_BRIEF_NOT_SUPPLIED"
    assert main(["distribution", "inspect-a03", "--package", str(output)]) == 0
    portable = json.loads(capsys.readouterr().out)
    assert {k: v for k, v in portable.items() if k != "inspection"} == {k: v for k, v in record.items() if k != "inspection"}
    assert portable["inspection"]["scope"] == "BYTE_INTEGRITY_ONLY" and portable["inspection"]["source_full_decode"] == "NOT_PERFORMED"
    with pytest.raises(DistributionError, match="OUTPUT_EXISTS"):
        export_a03_package(source, output, channel="reels")
    with pytest.raises(DistributionError, match="ALIASES_SOURCE"):
        export_a03_package(source, source / "nested", channel="tiktok")


@pytest.mark.parametrize("file", ["video.mp4", "subtitles.srt", QA, "e01/package_manifest.json", "e01/source_package.json", "title.txt"])
def test_portable_corruption_rejected(m6, tmp_path, file):
    source, brief = m6
    output = tmp_path / "export"
    export_a03_package(source, output, channel="reels", brief=brief)
    p = output / file
    p.write_bytes(p.read_bytes()+b"x")
    with pytest.raises(DistributionError):
        inspect_a03_package(output)


def test_rehashed_false_claim_and_advisory_rejected(m4, tmp_path):
    source, _ = m4
    output = tmp_path / "export"
    export_a03_package(source, output, channel="tiktok")
    path = output / "package.json"
    record = json.loads(path.read_bytes())
    from ai_commerce.distribution.a03_assisted import _record
    changed = {k:v for k,v in record.items() if k not in ("package_id", "package_sha256")}
    changed["rights_status"] = "GRANTED"
    rewrite(path, _record(changed))
    with pytest.raises(DistributionError):
        inspect_a03_package(output)
    rewrite(path, record)
    qa = json.loads((output / QA).read_bytes())
    qa["release_authorization"] = "GRANTED"
    qa["record_sha256"] = sha256_bytes(canonical_bytes({k:v for k,v in qa.items() if k != "record_sha256"}))
    rewrite(output / QA, qa)
    changed["rights_status"] = "UNKNOWN"
    changed["qa_sha256"] = changed["files"][QA] = sha256_bytes((output / QA).read_bytes())
    rewrite(path, _record(changed))
    with pytest.raises(DistributionError, match="QA_ADVISORY_MISMATCH"):
        inspect_a03_package(output)


def test_source_tamper_wrong_brief_and_hardlink_rejected(m6, tmp_path):
    source, brief = m6
    corrupt = tmp_path / "corrupt"
    shutil.copytree(source, corrupt)
    (corrupt / "subtitles.srt").write_bytes(b"corrupt")
    with pytest.raises(DistributionError):
        export_a03_package(corrupt, tmp_path / "bad", channel="tiktok", brief=brief)
    wrong = tmp_path / "badbrief.json"
    rewrite(wrong, intake_brief("Other task", brief_id="fixture"))
    with pytest.raises(DistributionError):
        export_a03_package(source, tmp_path / "badbrief", channel="tiktok", brief=wrong)
    output = tmp_path / "export"
    export_a03_package(source, output, channel="tiktok")
    os.link(output / "video.mp4", tmp_path / "alias.mp4")
    with pytest.raises(DistributionError):
        inspect_a03_package(output)


def test_rehashed_portable_manifest_provenance_uplift_rejected(m4, tmp_path):
    from ai_commerce.distribution.a03_assisted import _record
    source, _ = m4
    output = tmp_path / "export"
    export_a03_package(source, output, channel="tiktok")
    record = json.loads((output / "package.json").read_bytes())
    path = output / "e01/package_manifest.json"
    manifest = json.loads(path.read_bytes())
    manifest["provenance_mode"] = "BRAIN_WITNESSED"
    manifest["brain_receipt_validation"] = "EXISTING_RECEIPT_ID_AND_PACKAGE_BINDING_ONLY"
    manifest["record_sha256"] = sha256_bytes(canonical_bytes({k:v for k,v in manifest.items() if k != "record_sha256"}))
    rewrite(path, manifest)
    changed = {k:v for k,v in record.items() if k not in ("package_id", "package_sha256")}
    changed["provenance_mode"] = "BRAIN_WITNESSED"
    changed["source_manifest_sha256"] = changed["files"]["e01/package_manifest.json"] = sha256_bytes(path.read_bytes())
    rewrite(output / "package.json", _record(changed))
    with pytest.raises(DistributionError):
        inspect_a03_package(output)


@pytest.mark.parametrize("decision,reason", [("ALLOW", "NO_MATCHING_SNAPSHOT"), ("UNKNOWN", "INVENTED_REASON")])
def test_resealed_capability_claim_rejected(m4, tmp_path, decision, reason):
    from ai_commerce.distribution.a03_assisted import _record
    source, _ = m4
    output = tmp_path / "export"
    export_a03_package(source, output, channel="tiktok")
    path = output / "package.json"
    record = json.loads(path.read_bytes())
    changed = {k:v for k,v in record.items() if k not in ("package_id", "package_sha256")}
    changed["capability"] = {"decision": decision, "verification": "OFFLINE_RECORDED_NOT_LIVE_VERIFIED", "reason_codes": [reason]}
    rewrite(path, _record(changed))
    with pytest.raises(DistributionError, match="CAPABILITY_MISMATCH"):
        inspect_a03_package(output)


def test_caller_capability_db_rejected_without_mutation(m4, tmp_path, monkeypatch):
    import sqlite3
    from ai_commerce.distribution.registry import CapabilityRegistry
    source, _ = m4
    db = tmp_path / "existing.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("create table owner_guard(value text)")
        conn.execute("insert into owner_guard values ('untouched')")
    original = db.read_bytes()
    def denied(*args, **kwargs):
        pytest.fail("Caller capability DB accessed")
    monkeypatch.setattr(CapabilityRegistry, "__init__", denied)
    with pytest.raises(DistributionError, match="CALLER_CAPABILITY_DB_UNSUPPORTED"):
        export_a03_package(source, tmp_path / "export", channel="tiktok", capability_db=db)
    assert db.read_bytes() == original and set(x.name for x in tmp_path.iterdir()) == {"existing.sqlite"}


def test_fully_resealed_arbitrary_media_can_only_claim_byte_integrity(m4, tmp_path):
    from ai_commerce.creative_quality.critic import package_preflight_advisory
    from ai_commerce.distribution.a03_assisted import _record
    source, _ = m4
    output = tmp_path / "export"
    export_a03_package(source, output, channel="tiktok")
    package_path = output / "package.json"
    record = json.loads(package_path.read_bytes())
    manifest_path = output / "e01/package_manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    package = json.loads((output / "e01/source_package.json").read_bytes())
    arbitrary = b"not a video, fully resealed portable record"
    (output / "video.mp4").write_bytes(arbitrary)
    manifest["output_sha256"] = sha256_bytes(arbitrary)
    manifest["output_size_bytes"] = len(arbitrary)
    manifest["record_sha256"] = sha256_bytes(canonical_bytes({k:v for k,v in manifest.items() if k != "record_sha256"}))
    rewrite(manifest_path, manifest)
    qa = package_preflight_advisory(package, manifest)
    rewrite(output / QA, qa)
    changed = {k:v for k,v in record.items() if k not in ("package_id", "package_sha256")}
    for field,path in (("source_manifest_sha256", "e01/package_manifest.json"),("video_sha256","video.mp4"),("qa_sha256",QA)):
        changed[field] = changed["files"][path] = sha256_bytes((output / path).read_bytes())
    rewrite(package_path, _record(changed))
    result = inspect_a03_package(output)
    assert result["inspection"] == {"scope": "BYTE_INTEGRITY_ONLY", "original_source": "ORIGINAL_SOURCE_UNVERIFIED",
                                    "source_full_decode": "NOT_PERFORMED", "portable_record_claims_are_authentication": False,
                                    "publication_authority": "NONE"}
    assert qa["technical_media_state"] == "SOURCE_FULL_DECODE_REPORTED_AT_EXPORT_NOT_AUTHENTICATION"
    with pytest.raises(DistributionError, match="SOURCE_MISMATCH"):
        inspect_a03_package(output, source=source)
    journal = PublicationJournal(tmp_path / "publication.sqlite")
    state = journal.create(output, idempotency_key="offline-draft-only")
    assert state["state"] == "MANUAL_ACTION_REQUIRED" and state["events"] == 0
