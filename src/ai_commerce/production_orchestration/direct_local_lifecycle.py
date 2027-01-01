"""Forward direct local A03 -> A04 source readiness -> E01 -> A08.

Uses the incumbent production outbox/reservations and source-owned consumers.
No PULSE conversion, provider, replay of an unresolved invocation, or release.
"""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ai_commerce.e2e import a03_package_bridge as bridge
from ai_commerce.distribution import a03_assisted as assisted
from ai_commerce.media.files import hash_file, MAX_IMAGE_BYTES
from ai_commerce.opportunity.signals.files import local_path, read_local

from .contracts import (
    CONSUMER_ROUTES, LOCAL_ROUTES, ROUTE_OUTPUT_CONTRACTS,
    DirectLocalHandoff, LocalAuthorization, ProductionStageCompleted,
    ProductionStageDispatched, StageSpec, Provenance, RouteAuthorization,
    bytes_digest, canonical_bytes, digest, require,
)
from .a03_brain_acceptance import (
    _direct_store, _direct_path, inspect_a04_direct_readiness,
)

ROUTES = ("a03-direct-to-a04", "a04-direct-to-e01", "e01-direct-to-a08")
ORIGINS = frozenset({"HUMAN_SUPPLIED", "LOCAL_IMPORTED_PREVIEW", "SYNTHETIC_FIXTURE"})
ACTORS = (
    "ai_commerce.production_orchestration.a03_brain_acceptance:accept_a03_direct_result",
    CONSUMER_ROUTES[ROUTES[0]][0],
    CONSUMER_ROUTES[ROUTES[1]][0],
)


def _original(owner):
    from .orchestrator import ProductionPipelineOrchestrator
    grant = replace(owner._grant(), route_id="a10-m05-to-a03")
    return ProductionPipelineOrchestrator(state_dir=owner._state_dir,
                                         source_sha=grant.source_sha,
                                         local_authorization=grant)


def _peer(owner, route):
    from .orchestrator import ProductionPipelineOrchestrator
    grant = replace(owner._grant(), route_id=route)
    return ProductionPipelineOrchestrator(state_dir=owner._state_dir,
                                         source_sha=grant.source_sha,
                                         local_authorization=grant)


def _root(owner, request):
    require(type(request) is str and len(request) == 64 and
            all(c in "0123456789abcdef" for c in request), "DIRECT_REQUEST_INVALID")
    return local_path(owner._state_dir / "direct-local-lifecycle" / request)


def _dest(owner, request, index):
    root = _root(owner, request)
    return local_path((root / "a04-readiness.json",
                       root / "e01" / "custody" / bridge.MANIFEST,
                       root / "a08" / "package.json")[index])


def _pin(path, origin):
    require(type(origin) is str and origin in ORIGINS, "DIRECT_LOCAL_ASSET_ORIGIN")
    path = local_path(path)
    require(0 < path.stat().st_size <= MAX_IMAGE_BYTES, "DIRECT_LOCAL_ASSET_SIZE")
    sha, size = hash_file(path)
    require(0 < size <= MAX_IMAGE_BYTES, "DIRECT_LOCAL_ASSET_SIZE")
    return {"path": str(path), "sha256": sha, "size_bytes": size, "asset_origin": origin}


def _validate_settings(*, width, height, fps, silence, allow_motion,
                       audio_wav, audio_origin, subtitles_srt, subtitle_origin, channel):
    require(all(type(v) is int and 0 < v <= 4096 for v in (width, height))
            and type(fps) is int and 0 < fps <= 120
            and type(silence) is bool and type(allow_motion) is bool
            and type(channel) is str and channel in assisted.CHANNELS,
            "DIRECT_LOCAL_SETTINGS_INVALID")
    # Use the real renderer contract, including even H264 dimensions.
    try:
        bridge.RenderCanvas(width, height, fps)
    except (TypeError, ValueError):
        require(False, "DIRECT_LOCAL_SETTINGS_INVALID")
    require((audio_wav is None) == (audio_origin is None)
            and (subtitles_srt is None) == (subtitle_origin is None),
            "DIRECT_AUDIO_SUBTITLE_PAIR")


def _intent(scene_assets, *, width, height, fps, silence, allow_motion,
            audio_wav, audio_origin, subtitles_srt, subtitle_origin, channel):
    require(type(scene_assets) is dict and 0 < len(scene_assets) <= 64
            and all(type(k) is str and type(v) is dict
                    and set(v) == {"path", "asset_origin"} for k, v in scene_assets.items()),
            "DIRECT_SCENE_ASSETS_INVALID")
    _validate_settings(width=width, height=height, fps=fps, silence=silence,
        allow_motion=allow_motion, audio_wav=audio_wav, audio_origin=audio_origin,
        subtitles_srt=subtitles_srt, subtitle_origin=subtitle_origin, channel=channel)
    return {"schema_version": "DirectLocalMediaIntent.v1",
            "assets": {k: _pin(v["path"], v["asset_origin"]) for k, v in scene_assets.items()},
            "width": width, "height": height, "fps": fps, "silence": silence,
            "allow_motion": allow_motion, "channel": channel,
            "audio": _pin(audio_wav, audio_origin) if audio_wav is not None else None,
            "subtitles": _pin(subtitles_srt, subtitle_origin) if subtitles_srt is not None else None}


def _load_intent(owner, handoff):
    raw = read_local(local_path(_root(owner, handoff.a10_request_sha256) / "intent.json"),
                     limit=131072)
    m = json.loads(raw)
    require(raw == canonical_bytes(m) and bytes_digest(raw) == handoff.intent_sha256
            and type(m) is dict and set(m) == {"schema_version", "assets", "width", "height", "fps",
                "silence", "allow_motion", "channel", "audio", "subtitles"},
            "DIRECT_INTENT_MISMATCH")
    audio, subs = m["audio"], m["subtitles"]
    rebuilt = _intent({k: {"path": v["path"], "asset_origin": v["asset_origin"]}
                       for k, v in m["assets"].items()},
                      width=m["width"], height=m["height"], fps=m["fps"],
                      silence=m["silence"], allow_motion=m["allow_motion"], channel=m["channel"],
                      audio_wav=audio["path"] if audio else None,
                      audio_origin=audio["asset_origin"] if audio else None,
                      subtitles_srt=subs["path"] if subs else None,
                      subtitle_origin=subs["asset_origin"] if subs else None)
    require(rebuilt == m, "DIRECT_MEDIA_INPUT_CHANGED")
    return m


def _source(owner, request):
    original = _original(owner)
    status, result, readiness = inspect_a04_direct_readiness(original, request)
    require(status == "A04_DIRECT_AGGREGATE_READINESS_VERIFIED" and result is not None
            and readiness is not None and readiness["a04_invoked"] is False,
            "DIRECT_A03_SOURCE_UNVERIFIED")
    store, _ = _direct_store(original, request)
    pkg = _direct_path(store, "brain-production-packages", result.package_sha256)
    require(bytes_digest(read_local(pkg, limit=bridge.MAX_JSON)) == result.package_sha256,
            "DIRECT_PACKAGE_MISMATCH")
    return original, pkg, result, readiness


def authorize(owner, completed):
    spec, grant = completed.spec, owner._grant()
    h = spec.direct_handoff
    require(type(h) is DirectLocalHandoff and
            (h.journey_id, h.cycle_id, h.job_id, h.source_sha, h.route_id) ==
            (grant.journey_id, grant.cycle_id, grant.job_id, grant.source_sha, grant.route_id)
            and spec.authorization.authorization_ref == grant.authorization_ref
            and spec.authorization.scope == "SOURCE_ONLY_LOCAL", "ROUTE_NOT_AUTHORIZED")
    index = ROUTES.index(h.route_id)
    require((spec.stage_id, spec.route_id) == LOCAL_ROUTES[h.route_id]
            and (spec.consumer_id, spec.consumer_path) == CONSUMER_ROUTES[h.route_id]
            and spec.provenance.actor_ref == ACTORS[index]
            and spec.provenance.source_ref == completed.completion_ref == h.producer_ref
            and spec.provenance.evidence_type == "UNKNOWN"
            and spec.source_sha256 == spec.output_sha256 == h.producer_sha256
            and spec.input_sha256 == digest(h.to_dict())
            and spec.idempotency_key == digest({"handoff": h.to_dict(), "consumer": spec.consumer_id,
                                               "output": h.producer_sha256})
            and (index == 2 or spec.output_contract == ROUTE_OUTPUT_CONTRACTS[h.route_id]),
            "DIRECT_COMPLETION_BINDING")


def require_completed_journal(db, completed):
    records = db.execute("SELECT body FROM journal WHERE key=? AND kind=?",
                         (completed.spec.idempotency_key, completed.schema_version)).fetchall()
    require(len(records) == 1 and json.loads(records[0]["body"]) == completed.to_dict(),
            "DIRECT_COMPLETED_JOURNAL_MISMATCH")


def _predecessor(owner, h, index):
    # The only preceding edges are A04->E01 (index 1) and E01->A08
    # (index 2). Route order strictly decreases; never follow arbitrary links.
    require(index in (1, 2) and h.route_id == ROUTES[index],
            "DIRECT_PREDECESSOR_ROUTE_MISMATCH")
    peer = _peer(owner, ROUTES[index - 1])
    with peer._read_database() as db:
        row = db.execute("SELECT * FROM outbox WHERE key=?", (h.predecessor_key,)).fetchone()
        require(row is not None and row["state"] == "SUCCESS" and row["witness"] is not None
                and row["dispatched"] is not None and row["slot"] == peer._base_slot(peer._grant()),
                "DIRECT_PREDECESSOR_UNVERIFIED")
        completed = ProductionStageCompleted.from_dict(json.loads(row["completed"]))
        event = ProductionStageDispatched.from_dict(json.loads(row["dispatched"]))
        witness = json.loads(row["witness"])
        records = {}
        for kind in ("ProductionStageCompleted.v1", "DirectLocalInvocation.v1", "ProductionStageReceipt.v1"):
            candidates = db.execute("SELECT body FROM journal WHERE key=? AND kind=?",
                                    (h.predecessor_key, kind)).fetchall()
            require(len(candidates) == 1, "DIRECT_PREDECESSOR_MISMATCH")
            records[kind] = json.loads(candidates[0]["body"])
    authorize(peer, completed)
    before = completed.spec.direct_handoff
    require(event.receipt is not None and event.receipt_sha256 == h.predecessor_receipt_sha256
            and event.spec == completed.spec and event.completed_sha256 == completed.sha256
            and before.a10_request_sha256 == h.a10_request_sha256
            and before.package_sha256 == h.package_sha256 and before.intent_sha256 == h.intent_sha256
            and records["ProductionStageCompleted.v1"] == completed.to_dict()
            and records["DirectLocalInvocation.v1"] == witness
            and records["ProductionStageReceipt.v1"] == event.receipt.to_dict()
            and event.receipt.artifact_ref == h.producer_ref
            and event.receipt.execution_ref == witness.get("execution_ref")
            and event.receipt.receipt_ref == "local:receipt:" + h.predecessor_key
            and witness.get("artifact_ref") == h.producer_ref
            and witness.get("artifact_sha256") == h.producer_sha256
            and completed.spec.idempotency_key == h.predecessor_key,
            "DIRECT_PREDECESSOR_MISMATCH")
    raw = read_local(local_path(h.producer_ref), limit=bridge.MAX_JSON)
    value = json.loads(raw)
    # E01's verified return is the manifest plus its two fixed readback fields;
    # this reconstructs the expected already committed witness. The A08
    # consumer independently reopens the E01 custody and full decoder.
    if index == 2:
        value = {**value, "ffprobe_full_decode": True,
                 "video": str(_root(peer, h.a10_request_sha256) / "e01" / "video.mp4")}
    require(bytes_digest(raw) == h.producer_sha256
            and witness == _witness(peer, completed, value), "DIRECT_PREDECESSOR_MISMATCH")
    if index == 2:
        # A standalone A08 dispatch/replay must also verify the original A04
        # journal link, not merely the immediate E01 output and source readiness.
        _predecessor(peer, before, index - 1)
    # The successor invokes its own actual source consumer on these exact bytes.
    # No legacy receipt interpretation, no second rendering to verify evidence.


def verified_input(owner, completed):
    authorize(owner, completed)
    h = completed.spec.direct_handoff
    j = ROUTES.index(h.route_id)
    _, pkg, result, readiness = _source(owner, h.a10_request_sha256)
    require(result.package_sha256 == h.package_sha256, "DIRECT_PACKAGE_MISMATCH")
    intent = _load_intent(owner, h)
    expected = pkg if j == 0 else _dest(owner, h.a10_request_sha256, j - 1)
    require(local_path(h.producer_ref) == expected, "DIRECT_PRODUCER_REF_MISMATCH")
    if j:
        _predecessor(owner, h, j)
    raw = read_local(expected, limit=bridge.MAX_JSON)
    require(bytes_digest(raw) == h.producer_sha256, "DIRECT_PRODUCER_HASH_MISMATCH")
    value = json.loads(raw)
    require(value.get("schema_version") == completed.spec.output_contract, "DIRECT_PRODUCER_CONTRACT")
    if j == 1:
        require(value == readiness, "DIRECT_READINESS_MISMATCH")
    if j == 2:
        _check_manifest(value, h, intent, readiness)
    return raw


def _check_manifest(value, h, intent, readiness):
    actual = {x["scene_id"]: (x["sha256"], x["size_bytes"], x["asset_origin"]) for x in value["assets"]}
    wanted = {k: (x["sha256"], x["size_bytes"], x["asset_origin"]) for k, x in intent["assets"].items()}
    audio, subs = intent["audio"], intent["subtitles"]
    require(actual == wanted and len(value["assets"]) == len(wanted)
            and value["package_sha256"] == h.package_sha256
            and value["direct_a10_request_sha256"] == h.a10_request_sha256
            and value["direct_readiness_sha256"] == digest(readiness)
            and value.get("audio_source_sha256") == (audio["sha256"] if audio else None)
            and value.get("srt_source_sha256") == (subs["sha256"] if subs else None)
            and value.get("audio_origin") == (audio["asset_origin"] if audio else None)
            and value.get("subtitle_origin") == (subs["asset_origin"] if subs else None)
            and value["video_verification"]["width"] == intent["width"]
            and value["video_verification"]["height"] == intent["height"]
            and value["video_verification"]["fps"] == intent["fps"]
            and value["generation_performed"] is False and value["publication_status"] == "NOT_ATTEMPTED",
            "DIRECT_MEDIA_MANIFEST_MISMATCH")


def _witness(owner, completed, receiver):
    spec = completed.spec
    h = spec.direct_handoff
    j = ROUTES.index(h.route_id)
    artifact = _dest(owner, h.a10_request_sha256, j)
    raw = read_local(artifact, limit=bridge.MAX_JSON)
    return {"schema_version": "DirectLocalInvocation.v1", "completed_sha256": completed.sha256,
            "consumer_id": spec.consumer_id, "execution_ref": "local:direct:" + spec.idempotency_key,
            "input_ref": h.producer_ref, "input_bytes_sha256": h.producer_sha256,
            "output_sha256": spec.output_sha256, "artifact_ref": str(artifact),
            "artifact_sha256": bytes_digest(raw), "receiver_sha256": digest(receiver),
            "source_sha": owner._source_sha, "outcome": "SUCCESS"}


def invoke(owner, completed, raw):
    require(raw == verified_input(owner, completed), "DIRECT_PRODUCER_HASH_MISMATCH")
    h = completed.spec.direct_handoff
    j = ROUTES.index(h.route_id)
    original, pkg, _, readiness = _source(owner, h.a10_request_sha256)
    intent = _load_intent(owner, h)
    root = _root(owner, h.a10_request_sha256)
    if j == 0:
        # A04 is a verified source-only inspection; never provider invocation.
        target = _dest(owner, h.a10_request_sha256, j)
        with target.open("xb") as stream:
            stream.write(canonical_bytes(readiness))
        receiver = readiness
    elif j == 1:
        audio, subs = intent["audio"], intent["subtitles"]
        receiver = bridge.run_package(pkg,
            {k: {"path": v["path"], "asset_origin": v["asset_origin"]} for k, v in intent["assets"].items()},
            root / "e01", width=intent["width"], height=intent["height"], fps=intent["fps"],
            silence=intent["silence"], allow_motion=intent["allow_motion"],
            audio_wav=audio["path"] if audio else None,
            audio_origin=audio["asset_origin"] if audio else None,
            subtitles_srt=subs["path"] if subs else None,
            subtitle_origin=subs["asset_origin"] if subs else None, subtitle_mode="sidecar",
            direct_owner=original, direct_a10_request_sha256=h.a10_request_sha256)
        _check_manifest(receiver, h, intent, readiness)
    else:
        receiver = assisted.export_a03_package(root / "e01", root / "a08",
                                               channel=intent["channel"], direct_owner=original)
    return _witness(owner, completed, receiver)


def readback(owner, completed):
    h = completed.spec.direct_handoff
    j = ROUTES.index(h.route_id)
    original, _, _, readiness = _source(owner, h.a10_request_sha256)
    intent = _load_intent(owner, h)
    root = _root(owner, h.a10_request_sha256)
    if j == 0:
        require(read_local(_dest(owner, h.a10_request_sha256, j)) == canonical_bytes(readiness),
                "DIRECT_READINESS_MISMATCH")
        receiver = readiness
    elif j == 1:
        receiver = bridge.verify_package(root / "e01", direct_owner=original)
        _check_manifest(receiver, h, intent, readiness)
    else:
        receiver = assisted.inspect_a03_package(root / "a08", source=root / "e01", direct_owner=original)
        require(receiver["a03_package_sha256"] == h.package_sha256
                and receiver["source_manifest_sha256"] == h.producer_sha256
                and receiver["inspection"]["publication_authority"] == "NONE",
                "DIRECT_A08_MISMATCH")
    return _witness(owner, completed, receiver), receiver


def _complete(owner, handoff, output_contract):
    route = handoff.route_id
    actor = ACTORS[ROUTES.index(route)]
    consumer, path = CONSUMER_ROUTES[route]
    stage, _ = LOCAL_ROUTES[route]
    key = digest({"handoff": handoff.to_dict(), "consumer": consumer, "output": handoff.producer_sha256})
    spec = StageSpec(stage_id=stage, route_id=route, consumer_id=consumer, consumer_path=path,
        source_sha256=handoff.producer_sha256, input_sha256=digest(handoff.to_dict()),
        output_sha256=handoff.producer_sha256, idempotency_key=key, output_contract=output_contract,
        direct_handoff=handoff, provenance=Provenance(actor_ref=actor, source_ref=handoff.producer_ref,
            source_sha256=handoff.producer_sha256, evidence_type="UNKNOWN"),
        authorization=RouteAuthorization(route_id=route, consumer_id=consumer,
            consumer_path=path, authorization_ref=owner._grant().authorization_ref, scope="SOURCE_ONLY_LOCAL"))
    completed = ProductionStageCompleted(spec=spec, completion_ref=handoff.producer_ref,
        source_sha256=spec.source_sha256, input_sha256=spec.input_sha256, output_sha256=spec.output_sha256)
    authorize(owner, completed)
    slot = owner._base_slot(owner._grant())
    with owner._database() as db:
        row = db.execute("SELECT * FROM outbox WHERE slot=? OR key=?", (slot, key)).fetchone()
        if row:
            require(row["key"] == key and json.loads(row["completed"]) == completed.to_dict(),
                    "IDEMPOTENCY_CONFLICT")
        else:
            db.execute("INSERT INTO outbox(key,slot,completed,state) VALUES (?,?,?,'PENDING')",
                       (key, slot, canonical_bytes(completed.to_dict()).decode("utf-8")))
            owner._journal(db, key, completed.schema_version, completed.to_dict())
    return owner.dispatch_local(key)


# Local, authored Q2 preflight report, not a verified aesthetic or media receipt.
# The existing critique callback is the only pre-builder decision boundary.
Q2_PREFLIGHT_SCHEMA = "Q2CreativePreflight.v1"
Q2_CRITERIA = (
    "source_product_truth", "hook_and_script", "objective_action_or_information_payoff",
    "shot_progression_and_artistry", "feasible_assets_timeline_audio",
)
Q2_OBJECTIVE_MODES = ("ACTION_LED", "EDITORIAL_REVEAL", "STATIC_INTENTIONAL")


def _q2_text(value):
    return type(value) is str and bool(value.strip())


def _q2_scene_refs(value, scene_ids):
    return type(value) is list and bool(value) and all(type(ref) is str for ref in value) \
        and len(value) == len(set(value)) and set(value) <= scene_ids


def _q2_directing_notes(review, *, spec, package, package_sha256):
    """Require a bound Brain-authored critique, not a machine judgment of prose.

    A reported score is an internal preflight opinion. Exact hashes, criterion
    coverage, objective mode and major findings prevent stale/missing reports
    and numeric averaging over a declared material defect. They cannot certify
    whether a subjective rationale is true, or whether media will be good.
    """
    code = "DIRECT_SCRIPT_REVISE"
    scene_ids = {s.scene_id for s in spec.scenes}
    fields = {"schema_version", "spec_sha256", "package_sha256", "product_advisory_sha256",
              "objective_mode", "objective_reason", "criteria", "unresolved_issues", "scene_notes"}
    require(type(review) is dict and set(review) == fields, code)
    # Detach once, then validate and consume the same exact JSON projection.
    # Never let subsequent mutation of the caller's report change scene notes.
    try:
        review = json.loads(canonical_bytes(review))
    except ValueError:
        require(False, code)
    require(set(review) == fields, code)
    require(review["schema_version"] == Q2_PREFLIGHT_SCHEMA
            and review["spec_sha256"] == digest(spec.to_dict())
            and review["package_sha256"] == package_sha256
            and review["product_advisory_sha256"] == (
                digest(package["product_advisory"]) if "product_advisory" in package else None), code)
    require(type(review["objective_mode"]) is str and review["objective_mode"] in Q2_OBJECTIVE_MODES
            and _q2_text(review["objective_reason"]), code)
    criteria = review["criteria"]
    require(type(criteria) is dict and set(criteria) == set(Q2_CRITERIA), code)
    total = Decimal(0)
    for name in Q2_CRITERIA:
        finding = criteria[name]
        require(type(finding) is dict and set(finding) == {
            "score", "status", "reason", "evidence", "scene_refs"}, code)
        score = finding["score"]
        # Reject bool, NaN, infinity and zero; don't let a zero hide behind
        # four maximum scores, or round 7.99 up to the owner's threshold.
        require(type(score) in (int, float) and 0 < score <= 2
                and finding["status"] == "MET"
                and _q2_text(finding["reason"])
                and type(finding["evidence"]) is list and bool(finding["evidence"])
                and all(_q2_text(item) for item in finding["evidence"])
                and _q2_scene_refs(finding["scene_refs"], scene_ids), code)
        total += Decimal(str(score))
    require(total >= Decimal(8), code)
    issues = review["unresolved_issues"]
    require(type(issues) is list, code)
    for issue in issues:
        require(type(issue) is dict and set(issue) == {"severity", "reason", "scene_refs"}
                and issue["severity"] in ("P2", "P3") and _q2_text(issue["reason"])
                and _q2_scene_refs(issue["scene_refs"], scene_ids), code)
    notes = review["scene_notes"]
    require(type(notes) is dict and set(notes) == scene_ids
            and all(_q2_text(v) for v in notes.values()), code)
    # No new journal or change to the immutable R2/R3 wire.
    return notes


def run_direct_local_lifecycle(owner, a10_request_sha256, *, grants, scene_assets=None,
                               critique=None, build_scene=None, imported_preview=False,
                               width=1080, height=1920, fps=24, silence=True, allow_motion=False,
                               audio_wav=None, audio_origin=None, subtitles_srt=None, subtitle_origin=None,
                               channel="tiktok"):
    """Advance only the registered exact direct owner task, using explicit route grants.

    A returned non-success stops the chain; re-entry reads success witnesses, and
    the incumbent dispatcher never replays unresolved invocation reservations.
    """
    initial = owner._grant()
    require(initial.route_id == "a10-m05-to-a03" and type(grants) in (tuple, list)
            and len(grants) == len(ROUTES), "DIRECT_LOCAL_GRANTS_REQUIRED")
    require(all(type(g) is LocalAuthorization and g == replace(initial, route_id=route)
                for g, route in zip(grants, ROUTES)), "DIRECT_LOCAL_GRANT_MISMATCH")
    original, pkg, result, readiness = _source(owner, a10_request_sha256)
    raw = read_local(pkg, limit=bridge.MAX_JSON)
    package = json.loads(raw)
    root = _root(owner, a10_request_sha256)
    existing = local_path(root / "intent.json")
    # Validate pre-existing settings and optional supplied media before any
    # fresh critique or builder callback can write a scene. The final intent
    # still pins all media and rejects drift; no callback replay on failure.
    fresh_scene_build = scene_assets is None and not existing.exists()
    if fresh_scene_build:
        _validate_settings(width=width, height=height, fps=fps, silence=silence,
            allow_motion=allow_motion, audio_wav=audio_wav, audio_origin=audio_origin,
            subtitles_srt=subtitles_srt, subtitle_origin=subtitle_origin, channel=channel)
        pre_audio = _pin(audio_wav, audio_origin) if audio_wav is not None else None
        pre_subtitles = _pin(subtitles_srt, subtitle_origin) if subtitles_srt is not None else None
    if scene_assets is None:
        require(not imported_preview, "DIRECT_PREVIEW_ASSETS_REQUIRED")
        if existing.exists():
            # Resume only this builder's committed work, never re-run it.
            saved = json.loads(read_local(existing, limit=131072))
            scene_assets = {k: {"path": v["path"], "asset_origin": v["asset_origin"]}
                            for k, v in saved["assets"].items()}
            for i, scene in enumerate(package["spec"]["scenes"]):
                row = scene_assets.get(scene["scene_id"])
                require(row and local_path(row["path"]).parent == local_path(root / "scenes" / str(i)),
                        "DIRECT_PREVIEW_NOT_SCRIPT_FIRST")
        else:
            require(callable(critique) and callable(build_scene), "DIRECT_SCRIPT_FIRST_REQUIRED")
            spec = bridge.ProductionPackageSpec.from_dict(package["spec"])
            timeline = bridge._timeline(spec, fps)
            # Supplied audio/subtitles are independent of the fresh scene
            # assets. Reuse the exact downstream parser/clock/cue checks in
            # a disposable custody root before any directing callback. This
            # does not publish an E01 receipt or render a frame.
            if pre_audio is not None or pre_subtitles is not None:
                with TemporaryDirectory(prefix="ac-direct-input-") as scratch:
                    registry = bridge.ArtifactRegistry(Path(scratch).resolve())
                    bridge.m6.capture(registry, timeline, fps,
                        wav=local_path(audio_wav) if pre_audio is not None else None,
                        audio_origin=audio_origin,
                        subtitle=local_path(subtitles_srt) if pre_subtitles is not None else None,
                        subtitle_origin=subtitle_origin, subtitle_mode="sidecar")
                require((pre_audio is None or _pin(audio_wav, audio_origin) == pre_audio)
                        and (pre_subtitles is None or _pin(subtitles_srt, subtitle_origin) == pre_subtitles),
                        "DIRECT_MEDIA_INPUT_CHANGED")
            # The author must challenge/revise the draft before acceptance.
            # Here bind that exact Q2 opinion before any fresh scene is built.
            require(bytes_digest(raw) == result.package_sha256, "DIRECT_PACKAGE_MISMATCH")
            prior_spec_sha = digest(spec.to_dict())
            review = critique(spec)
            # Even frozen Python dataclasses can be mutated by a callback.
            # Prove the exact input survived critique before trusting its report.
            try:
                after_spec_sha = digest(spec.to_dict())
            except (AttributeError, TypeError, ValueError, RecursionError):
                require(False, "DIRECT_SCRIPT_REVISE")
            require(after_spec_sha == prior_spec_sha, "DIRECT_SCRIPT_REVISE")
            try:
                after_raw = read_local(pkg, limit=bridge.MAX_JSON)
            except (OSError, ValueError):
                require(False, "DIRECT_PACKAGE_MISMATCH")
            require(after_raw == raw and bytes_digest(after_raw) == result.package_sha256,
                    "DIRECT_PACKAGE_MISMATCH")
            # Build from a fresh projection of the accepted bytes, not from
            # a spec object the callback may still hold by reference.
            spec = bridge.ProductionPackageSpec.from_dict(package["spec"])
            notes = _q2_directing_notes(review, spec=spec, package=package,
                                        package_sha256=result.package_sha256)
            work = local_path(root / "scenes")
            require(not work.exists(), "DIRECT_SCENES_RECONCILE")
            work.mkdir(parents=True, exist_ok=False)
            scene_assets = {}
            for i, scene in enumerate(spec.scenes):
                folder = local_path(work / str(i))
                folder.mkdir()
                lines = tuple(s for s in spec.script if s.scene_id == scene.scene_id)
                row = build_scene(scene, lines, notes[scene.scene_id], folder)
                require(type(row) is dict and type(row.get("path")) is str
                        and local_path(row["path"]).parent == folder, "DIRECT_EXTERNAL_SCENE")
                scene_assets[scene.scene_id] = dict(row)
    else:
        require(critique is None and build_scene is None, "DIRECT_AMBIGUOUS_SCENE_INPUT")
        fixtures = type(scene_assets) is dict and all(
            type(v) is dict and v.get("asset_origin") == "SYNTHETIC_FIXTURE"
            for v in scene_assets.values())
        require(existing.exists() or fixtures or imported_preview is True, "DIRECT_SCRIPT_FIRST_REQUIRED")
    intent = _intent(scene_assets, width=width, height=height, fps=fps, silence=silence,
                     allow_motion=allow_motion, audio_wav=audio_wav, audio_origin=audio_origin,
                     subtitles_srt=subtitles_srt, subtitle_origin=subtitle_origin, channel=channel)
    if fresh_scene_build:
        require(intent["audio"] == pre_audio and intent["subtitles"] == pre_subtitles,
                "DIRECT_MEDIA_INPUT_CHANGED")
    require(set(intent["assets"]) == {s["scene_id"] for s in package["spec"]["scenes"]},
            "DIRECT_SCENE_ASSETS_INVALID")
    root = _root(owner, a10_request_sha256)
    intent_raw = canonical_bytes(intent)
    owner._write_immutable_bytes(root / "intent.json", intent_raw, limit=131072)
    intent_sha = bytes_digest(intent_raw)
    output = []
    previous = None
    producer = pkg
    for j, grant in enumerate(grants):
        peer = _peer(owner, grant.route_id)
        producer_raw = read_local(producer, limit=bridge.MAX_JSON)
        handoff = DirectLocalHandoff(journey_id=grant.journey_id, cycle_id=grant.cycle_id,
            job_id=grant.job_id, source_sha=grant.source_sha, route_id=grant.route_id,
            a10_request_sha256=a10_request_sha256, package_sha256=result.package_sha256,
            producer_ref=str(producer), producer_sha256=bytes_digest(producer_raw),
            predecessor_key=previous.completed.spec.idempotency_key if previous else None,
            predecessor_receipt_sha256=previous.event.receipt_sha256 if previous else None,
            intent_sha256=intent_sha)
        dispatch = _complete(peer, handoff, json.loads(producer_raw)["schema_version"])
        output.append(dispatch)
        if dispatch.status != "SUCCESS":
            break
        require(dispatch.event is not None and dispatch.event.receipt is not None,
                "DIRECT_CONSUMER_RECEIPT_REQUIRED")
        producer = _dest(peer, a10_request_sha256, j)
        previous = dispatch
    return tuple(output)
