"""Consume prepared local Scene Dub clips via the registered direct lifecycle.

This adapter does not render, create an owner grant, contact a service or publish.
An A08 manual preview is not an affiliate-release package.
"""
import json
from pathlib import Path
from urllib.parse import urlsplit

from ai_commerce.production_orchestration import a03_brain_acceptance as acceptance
from ai_commerce.production_orchestration import direct_local_lifecycle as lane


def consume_preview(owner, key, *, grants, preview_kwargs, width=1080, height=1920,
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
    dispatches = lane.run_direct_local_lifecycle(owner, key, grants=grants, **args,
                                                width=width, height=height, fps=fps, channel=channel)
    if len(dispatches) != 3 or any(r.status != "SUCCESS" for r in dispatches):
        return dispatches, None
    # Readback from the existing consumer: do not build or export a second time.
    root = lane._root(owner, key)
    output = lane.assisted.inspect_a03_package(root / "a08", source=root / "e01", direct_owner=owner)
    return dispatches, output


def draft_distribution(output, *, variant, sku=None, affiliate_url=None, fixture=False):
    """Map the readback to a manual editorial draft, never publication authority.

    The local fixture URL is intentionally non-resolving. A caller-supplied real
    URL is not deemed eligible or verified by this function; if no exact local
    affiliate mapping exists leave it absent. C is the no-product control.
    """
    if variant not in ("A", "B", "C") or output["inspection"]["publication_authority"] != "NONE":
        raise ValueError("Expected existing manual preview output")
    advisory = output.get("product_advisory") or {}
    listing = advisory.get("listing") or {}
    if variant == "C":
        if sku is not None or affiliate_url is not None:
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
    return {"variant": variant, "sku": sku, "affiliate_url": affiliate_url,
            "affiliate_status": "FIXTURE_ONLY" if affiliate_url else "NONE" if variant == "C" else "UNAVAILABLE",
            "caption": output["caption"], "title": output["title"], "hashtags": output["hashtags"],
            "a08_package_sha256": output["package_sha256"], "publication_status": "NOT_ATTEMPTED",
            "publication_authority": "NONE"}
