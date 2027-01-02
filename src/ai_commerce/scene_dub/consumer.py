"""Consume prepared local Scene Dub clips via the registered direct lifecycle.

This adapter does not render, create an owner grant, contact a service or publish.
An A08 manual preview is not an affiliate-release package.
"""
import json
from pathlib import Path
from fractions import Fraction
from urllib.parse import urlsplit

from ai_commerce.production_orchestration import a03_brain_acceptance as acceptance
from ai_commerce.production_orchestration import direct_local_lifecycle as lane
from ai_commerce.production_orchestration.contracts import canonical_bytes, digest
from .scene_dub import plan, stamp
from .voice_jobs import receipt_contract, request_for, cache_key, _capacity, _json, _digest


def consume_preview(owner, key, *, grants, preview_kwargs, variant, render_spec, render_receipt, voice_identity, synthetic_fixture=False, width=1080, height=1920,
                    fps=24, channel="tiktok"):
    """Run/reopen exact A03->A04->E01->A08; returns (dispatches, output or None)."""
    if isinstance(preview_kwargs, (str, Path)):
        preview_kwargs = json.loads(Path(preview_kwargs).read_text(encoding="utf8"))
    args = dict(preview_kwargs)
    fields = {"imported_preview", "scene_assets", "allow_motion", "silence", "audio_wav",
              "audio_origin", "subtitles_srt", "subtitle_origin"}
    if set(args) != fields or args["imported_preview"] is not True or args["allow_motion"] is not True or args["silence"] is not False:
        raise ValueError("Expected SD06 imported motion preview with a separate dub and SRT")
    if not args["audio_wav"] or not args["subtitles_srt"]:
        raise ValueError("Missing prepared WAV/SRT")
    status, accepted, readiness = acceptance.inspect_a04_direct_readiness(owner, key)
    if status != "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" or accepted is None or readiness is None:
        raise ValueError("Register, accept and reopen original A03 R2/R3 before imported preview")
    _, pkg_path, _, _ = lane._source(owner, key)
    package = json.loads(pkg_path.read_bytes())
    p = plan(render_spec)
    if variant not in ("A", "B", "C") or p["affiliate"] != (variant != "C"):
        raise ValueError("Render plan affiliate intent differs from variant")
    advisory = package.get("product_advisory") or {}
    sku = p.get("product")
    if variant == "C":
        if advisory or package.get("product_ref") is not None or sku is not None:
            raise ValueError("C requires separate product-free A03 package")
    elif not sku or sku != advisory.get("listing", {}).get("sku"):
        raise ValueError("Render plan SKU differs from accepted A12 advisory")
    wanted = [(s["scene_id"], Fraction(str(s["duration_seconds"]))) for s in package["spec"]["scenes"]]
    actual = [(e["scene_id"], Fraction(e["duration_frames"], p["fps"])) for e in p["edits"]]
    if wanted != actual or set(args["scene_assets"]) != {k for k, _ in wanted}:
        raise ValueError("Render plan IDs or duration differ from accepted A03")
    for e in p["edits"]:
        start = e["at_frame"] * 48000 // p["fps"]
        end = start + e["duration_frames"] * 48000 // p["fps"]
        planned = " ".join(j["text"] for j in p["jobs"] if start <= j["start_sample"] < end)
        accepted_words = " ".join(t["spoken_text"] for t in package["spec"]["script"]
                                  if t["scene_id"] == e["scene_id"] and t.get("spoken_text"))
        if planned != accepted_words:
            raise ValueError("Render dialogue differs from accepted A03 script")
    expected_srt = "".join(f"{i}\n{stamp(j['start_ms'])} --> {stamp(j['end_ms'])}\n{j['text']}\n\n"
                           for i, j in enumerate(p["jobs"], 1))
    if Path(args["subtitles_srt"]).read_text(encoding="utf8") != expected_srt:
        raise ValueError("Prepared SRT differs from render plan")
    intent = lane._intent(args["scene_assets"], width=width, height=height, fps=fps,
                          silence=False, allow_motion=True, audio_wav=args["audio_wav"],
                          audio_origin=args["audio_origin"], subtitles_srt=args["subtitles_srt"],
                          subtitle_origin=args["subtitle_origin"], channel=channel)
    if isinstance(render_receipt, (str, Path)):
        render_receipt = json.loads(Path(render_receipt).read_text(encoding="utf8"))
    if (not isinstance(render_receipt, dict) or render_receipt.get("status") != "PREVIEW_ONLY"
            or render_receipt.get("already_assembled") is not True
            or render_receipt.get("plan_sha256") != digest(p)
            or render_receipt.get("duration_frames") != p["duration_frames"]
            or render_receipt.get("duration_samples") != p["duration_samples"]
            or render_receipt.get("affiliate") is not p["affiliate"]
            or render_receipt.get("product") != sku
            or render_receipt.get("payoff_frames") != p.get("payoff_frames")
            or render_receipt.get("media") != {k:intent[k] for k in ("assets", "audio", "subtitles")}
            or render_receipt.get("audio_wav") != intent["audio"]["path"]
            or render_receipt.get("subtitles_srt") != intent["subtitles"]["path"]):
        raise ValueError("Prepared render receipt differs from plan or current media")
    if (not isinstance(voice_identity, dict) or type(synthetic_fixture) is not bool
            or synthetic_fixture != (voice_identity.get("model") == "offline-test-fixture")
            or render_receipt.get("synthetic_fixture") is not synthetic_fixture
            or render_receipt.get("voice_identity") != voice_identity):
        raise ValueError("Prepared voice identity or synthetic scope mismatch")
    receipts = render_receipt.get("voice_receipts")
    if not isinstance(receipts, list) or len(receipts) != len(p["jobs"]):
        raise ValueError("Missing strict prepared voice receipts")
    for job, row in zip(p["jobs"], receipts):
        r = row["receipt"]
        a = r.get("audio", {})
        schema, _, delivery = receipt_contract(job, voice_identity)
        if (r.get("schema") != schema or r.get("key") != cache_key(job, voice_identity)
                or r.get("request") != request_for(job, voice_identity) or r.get("role") != job["role"]
                or r.get("filename") != job["wav"] or r.get("delivery_applied") != delivery
                or r.get("window_samples") != _capacity(job)
                or any(r.get(k) != job[k] for k in ("start_ms", "end_ms", "start_sample", "end_sample"))
                or row.get("receipt_sha256") != _digest(_json(r))
                or type(a.get("frames")) is not int or not 0 < a["frames"] <= _capacity(job)):
            raise ValueError("Prepared strict voice receipt differs from exact plan job")
    root = lane._root(owner, key)
    binding = {"variant": variant, "sku": sku, "affiliate": p["affiliate"],
               "plan_sha256": digest(p), "package_sha256": accepted.package_sha256,
               "intent_sha256": digest(intent), "render_receipt_sha256": digest(render_receipt),
               "synthetic_fixture": synthetic_fixture}
    saved_intent = root / "intent.json"
    if saved_intent.exists() and saved_intent.read_bytes() != canonical_bytes(intent):
        raise ValueError("Prepared input differs from existing lifecycle intent")
    owner._write_immutable_bytes(root / "scene-dub-binding.json", canonical_bytes(binding), limit=131072)
    # Prebind immutable intent so lower lifecycle's own rehash rejects byte changes before dispatch.
    owner._write_immutable_bytes(saved_intent, canonical_bytes(intent), limit=131072)
    dispatches = lane.run_direct_local_lifecycle(owner, key, grants=grants, **args,
                                                width=width, height=height, fps=fps, channel=channel)
    if len(dispatches) != 3 or any(r.status != "SUCCESS" for r in dispatches):
        return dispatches, None
    # Readback from the existing consumer: do not build or export a second time.
    root = lane._root(owner, key)
    output = lane.assisted.inspect_a03_package(root / "a08", source=root / "e01", direct_owner=owner)
    if output["a03_package_sha256"] != binding["package_sha256"] or dispatches[-1].completed.spec.direct_handoff.intent_sha256 != binding["intent_sha256"]:
        raise ValueError("A08 receipt differs from bound Scene Dub intent")
    delivered = {"binding_sha256": digest(binding), "a08_package_sha256": output["package_sha256"],
                 "a08_receipt_sha256": dispatches[-1].event.receipt_sha256}
    owner._write_immutable_bytes(root / "scene-dub-a08.json", canonical_bytes(delivered), limit=131072)
    return dispatches, output


def draft_distribution(output, *, owner, key, variant, sku=None, affiliate_url=None, fixture=False):
    """Map the readback to a manual editorial draft, never publication authority.

    The local fixture URL is intentionally non-resolving. A caller-supplied real
    URL is not deemed eligible or verified by this function; if no exact local
    affiliate mapping exists leave it absent. C is the no-product control.
    """
    if variant not in ("A", "B", "C") or output["inspection"]["publication_authority"] != "NONE":
        raise ValueError("Expected existing manual preview output")
    root = lane._root(owner, key)
    binding = json.loads((root / "scene-dub-binding.json").read_bytes())
    intent = json.loads((root / "intent.json").read_bytes())
    delivered = json.loads((root / "scene-dub-a08.json").read_bytes())
    if (delivered["binding_sha256"] != digest(binding) or delivered["a08_package_sha256"] != output["package_sha256"]
            or binding["package_sha256"] != output["a03_package_sha256"]
            or binding["intent_sha256"] != digest(intent) or binding["variant"] != variant
            or binding["affiliate"] != (variant != "C") or binding["sku"] != sku):
        raise ValueError("Draft differs from exact bound Scene Dub preview")
    advisory = output.get("product_advisory") or {}
    listing = advisory.get("listing") or {}
    if variant == "C":
        if advisory or output.get("product_ref") is not None or sku is not None or affiliate_url is not None:
            raise ValueError("C has no affiliate placement")
    else:
        if not sku or sku != listing.get("sku"):
            raise ValueError("SKU differs from locally bound A12 advisory")
        if affiliate_url is not None:
            url = urlsplit(affiliate_url)
            if not (fixture and advisory.get("subject", {}).get("synthetic") is True
                    and url.scheme == "https" and url.hostname == "affiliate.invalid"
                    and url.path == "/" + sku and not (url.query or url.fragment or url.username or url.password)):
                raise ValueError("No verified affiliate mapping in this preview; leave URL absent")
    exact = lane.assisted.inspect_a03_package(root / "a08", source=root / "e01", direct_owner=owner)
    if exact != output:
        raise ValueError("Draft differs from exact A08 package")
    return {"variant": variant, "sku": sku, "affiliate_url": affiliate_url,
            "affiliate_status": "FIXTURE_ONLY" if affiliate_url else "NONE" if variant == "C" else "UNAVAILABLE",
            "caption": output["caption"], "title": output["title"], "hashtags": output["hashtags"],
            "a08_package_sha256": output["package_sha256"], "render_receipt_sha256": binding["render_receipt_sha256"],
            "synthetic_fixture": binding["synthetic_fixture"], "publication_status": "NOT_ATTEMPTED",
            "publication_authority": "NONE"}
