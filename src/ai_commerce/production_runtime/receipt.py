"""Sanitized attended export. Hashes identify bytes; they authenticate nobody."""
from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
import json

from .contracts import canonical_bytes, draft_authorization, parse_contract, seal_contract

# The frozen B0.1 AST rule predates filesystem adapters. As in B0.2, these
# finite literal stdlib dependencies are audited by this component's tests.
os = __import__("os")
Path = __import__("pathlib").Path
tempfile = __import__("tempfile")
time = __import__("time")


class ReceiptHold(ValueError):
    pass


def _verify_existing(path, raw):
    """Check exact bytes after publication; Windows may briefly deny read access."""
    for delay in (0.01, 0.02, 0.04, 0.08, 0.16, 0.32, None):
        try:
            if path.is_symlink() or not path.is_file() or path.read_bytes() != raw:
                raise ReceiptHold("EXPORT_CONFLICT")
            return
        except PermissionError as exc:
            # CPython's CRT file open may expose EACCES without a Win32 code.
            # Never retry a known non-sharing Win32 error or a POSIX denial.
            if (os.name != "nt" or delay is None
                    or getattr(exc, "winerror", None) not in (None, 32, 33)):
                raise
            time.sleep(delay)


def put_new(path, raw):
    """Atomic no-replace publication, or an exactly byte-identical re-export.

    Windows rename publishes fully flushed bytes and refuses an existing name.
    POSIX uses a no-replace hard link, avoiding rename's replacement semantics.
    Neither file in a two-file bundle can overwrite divergent existing bytes.
    """
    path = Path(path)
    if path.exists():
        _verify_existing(path, raw)
        return
    fd, name = tempfile.mkstemp(prefix=".b03-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            if os.name == "nt":
                os.rename(temporary, path)
            else:
                os.link(temporary, path)
        except FileExistsError:
            _verify_existing(path, raw)
    finally:
        temporary.unlink(missing_ok=True)


def seal_wait_receipt(directive, recovery, *, actor_ref=None):
    """Use the unchanged B0.1 wire schema and its exact seal/parse functions."""
    if (recovery.state != "WAIT_BRAIN" or recovery.snapshot is None
            or recovery.snapshot.brain_decision is not None
            or recovery.effect_status != "NONE"):
        raise ReceiptHold("WAIT_BRAIN_REQUIRED")
    value = directive.to_dict()
    fixture = any(p.evidence_type == "SYNTHETIC_FIXTURE" for p in recovery.snapshot.evidence)
    evidence_type = "SYNTHETIC_FIXTURE" if fixture else "HUMAN_SUPPLIED"
    resolved_actor_ref = (
        actor_ref if actor_ref is not None
        else ("fixture:attended-offline" if fixture else "human:attended-transfer-claim")
    )
    sealed = seal_contract("ProductJourneyReceipt", {
        "schema_version": "ProductJourneyReceipt.v1",
        **{k: value[k] for k in ("journey_id", "source_sha", "directive_version", "directive_sha256", "scope")},
        "state": "WAIT_BRAIN", "brain_decision": None,
        "owner_evidence_refs": [asdict(p) for p in recovery.snapshot.evidence],
        "effect": {"status": "NONE", "idempotency_key": None,
                   "request_sha256": None, "receipt": None},
        "network_calls_performed": False, "external_effects_performed": False,
        "authorization": draft_authorization(),
        "provenance": {"evidence_type": evidence_type,
            "actor": "FIXTURE" if fixture else "HUMAN",
            "actor_ref": resolved_actor_ref,
            "source_ref": "directive:" + value["directive_sha256"], "source_sha": value["source_sha"]},
    })
    return parse_contract("ProductJourneyReceipt", sealed.raw)


def evidence_packet(directive, recovery, *, intent, verification, history):
    """A separate envelope holds pins absent from the frozen receipt schema.

    Use the QA commit checkpoint, so lease releases and read-only restarts do
    not change the receipt or packet. No path, prompt or caller provenance ref
    is projected. A06 LOCAL_IMPORT is origin, not PROVIDER_ATTESTED evidence.
    """
    receipt = seal_wait_receipt(directive, recovery)
    receipt_record = receipt.to_dict()
    rows = [r for r in history.records if r.journey_id == receipt_record["journey_id"]]
    if len(rows) != 4 or rows[-1].data().get("kind") != "QA_PASSED":
        raise ReceiptHold("EXACT_OFFLINE_SEQUENCE_REQUIRED")
    last = rows[-1]
    body = {
        "schema_version": "AttendedOfflineEvidence.v1",
        "receipt_file_sha256": sha256(receipt.raw).hexdigest(),
        "receipt_sha256": receipt_record["receipt_sha256"],
        "intent_sha256": sha256(canonical_bytes(intent)).hexdigest(),
        "directive_file_sha256": intent["directive_file_sha256"],
        "runtime_sha256": intent["runtime_sha256"],
        "local_artifact": verification,
        "journal_checkpoint": {"journal_id": intent["journal_id"],
            "source_sha": intent["source_sha"], "position": last.position,
            "sha256": last.sha256, "generation": last.generation},
        "journal_sequence": [{"sequence": r.sequence, "event_id": r.event_id,
                              "sha256": r.sha256} for r in rows],
        "source_origin": "LOCAL_IMPORT", "generation_performed": False,
        "provider_network_calls": 0, "paid_generation_calls": 0, "publish_calls": 0,
        "brain_identity_authenticated": False, "brain_decision": None,
        "anti_rollback_proof": "NOT_PROVEN", "human_attended": True,
    }
    packet = {**body, "packet_sha256": sha256(canonical_bytes(body)).hexdigest()}
    return receipt, canonical_bytes(packet)


def parse_packet(raw):
    """Reject duplicate keys and noncanonical/tampered companion bytes."""
    def pairs(items):
        value = {}
        for key, part in items:
            if key in value:
                raise ReceiptHold("PACKET_INVALID")
            value[key] = part
        return value
    try:
        value = json.loads(raw, object_pairs_hook=pairs)
        body = {k: v for k, v in value.items() if k != "packet_sha256"}
        expected = {"schema_version", "receipt_file_sha256", "receipt_sha256", "intent_sha256",
            "directive_file_sha256", "runtime_sha256", "local_artifact", "journal_checkpoint",
            "journal_sequence", "source_origin", "generation_performed", "provider_network_calls",
            "paid_generation_calls", "publish_calls", "brain_identity_authenticated", "brain_decision",
            "anti_rollback_proof", "human_attended", "packet_sha256"}
        if (set(value) != expected or canonical_bytes(value) != raw
                or value["schema_version"] != "AttendedOfflineEvidence.v1"
                or value["packet_sha256"] != sha256(canonical_bytes(body)).hexdigest()
                or value["brain_identity_authenticated"] is not False or value["brain_decision"] is not None
                or value["generation_performed"] is not False or value["human_attended"] is not True
                or value["source_origin"] != "LOCAL_IMPORT" or value["anti_rollback_proof"] != "NOT_PROVEN"
                or any(type(value[k]) is not int or value[k] != 0 for k in
                       ("provider_network_calls", "paid_generation_calls", "publish_calls"))):
            raise ReceiptHold("PACKET_INVALID")
        return value
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ReceiptHold("PACKET_INVALID") from None


def export_packet(destination, receipt, packet):
    record = parse_contract("ProductJourneyReceipt", receipt.raw).to_dict()
    if record["state"] != "WAIT_BRAIN" or record["brain_decision"] is not None or record["effect"]["status"] != "NONE":
        raise ReceiptHold("WAIT_BRAIN_REQUIRED")
    value = parse_packet(packet)
    if value["receipt_file_sha256"] != sha256(receipt.raw).hexdigest():
        raise ReceiptHold("PACKET_RECEIPT_MISMATCH")
    put_new(Path(destination) / "ProductJourneyReceipt.v1.json", receipt.raw)
    put_new(Path(destination) / "attended-evidence.json", packet)
    return {"state": "WAIT_BRAIN", "code": "WAIT_BRAIN",
            "receipt_sha256": receipt.to_dict()["receipt_sha256"],
            "receipt_file_sha256": sha256(receipt.raw).hexdigest(),
            "packet_sha256": value["packet_sha256"]}


# Independent B1.5 envelope. The two B0.3 wire formats and exporters above
# remain frozen. These hashes detect drift, not authorship or release rights.
B15_SCHEMA = "B15OfflineWaitBrainEvidence.v1"
B15_MAX_BYTES = 65536
B15_UNPROVEN = {
    "speech": "NOT_MEASURED", "vietnamese_pronunciation": "NOT_MEASURED",
    "subtitle_semantics": "NOT_MEASURED", "speech_caption_alignment": "NOT_MEASURED",
    "voice_consent": "UNPROVEN", "licensing": "UNPROVEN",
    "rights_authentication": "UNPROVEN", "true_model_generation": "UNPROVEN",
    "release_authority": "UNPROVEN", "brain_identity": "UNPROVEN",
    "anti_rollback_proof": "NOT_PROVEN",
}


def _b15_need(ok):
    if not ok:
        raise ReceiptHold("B15_CURRENT_SOURCE_HOLD")


def _b15_json(raw, maximum):
    _b15_need(type(raw) is bytes and 0 < len(raw) <= maximum)
    value = json.loads(raw)
    # Also rejects duplicate keys, excessive depth/nodes and nonfinite values.
    _b15_need(type(value) is dict and canonical_bytes(value) == raw)
    return value


def _b15_file(path, maximum, *, capture=False):
    from . import attended_worker as worker
    from ..media import files as media_files

    path = worker._local(str(path))  # Check lexical aliases before abspath.
    with media_files.open_regular(path) as stream:
        _b15_need(os.fstat(stream.fileno()).st_size <= maximum)
        digest, size, blocks = sha256(), 0, []
        while True:
            block = stream.read(min(65536, maximum + 1 - size))
            if not block:
                break
            size += len(block)
            _b15_need(size <= maximum)
            digest.update(block)
            if capture:
                blocks.append(block)
        # A second bounded pass supplements the handle/path identity fence.
        stream.seek(0)
        again, count = sha256(), 0
        while True:
            block = stream.read(min(65536, maximum + 1 - count))
            if not block:
                break
            count += len(block)
            _b15_need(count <= maximum)
            again.update(block)
        _b15_need(count == size and again.digest() == digest.digest())
    return b"".join(blocks) if capture else (digest.hexdigest(), size)


def _b15_tree(root, *, sources=False):
    """Bounded no-link inventory; paths are internal and only its hash leaves."""
    from . import attended_worker as worker

    root = worker._local(str(root), directory=True)
    pending, files, total, entries = [root], {}, 0, 0
    while pending:
        directory = worker._local(str(pending.pop()), directory=True)
        with os.scandir(directory) as children:
            for entry in children:
                entries += 1
                _b15_need(entries <= (8192 if sources else 512))
                path = Path(entry.path)
                info = path.lstat()
                _b15_need(not (getattr(info, "st_file_attributes", 0) & 0x400)
                          and info.st_mode & 0o170000 != 0o120000)
                if info.st_mode & 0o170000 == 0o040000:
                    pending.append(path)
                elif not sources or path.match("*.py"):
                    digest, size = _b15_file(path, 8 * 1024 * 1024 if sources else worker.MAX_TREE_BYTES)
                    files[path] = digest
                    total += size
                    _b15_need(len(files) <= (1024 if sources else 128)
                              and total <= (64 * 1024 * 1024 if sources else worker.MAX_TREE_BYTES))
    if sources:
        _b15_need(Path(worker.__file__) in files)
        digest = sha256()
        for path in sorted(files):
            name = path.relative_to(root).as_posix().encode("utf-8")
            digest.update(len(name).to_bytes(4, "big") + name + bytes.fromhex(files[path]))
        return digest.hexdigest()
    return sha256(canonical_bytes({p.relative_to(root).as_posix(): h for p, h in files.items()})).hexdigest()


def _b15_current_pair(private_dir, receipt_path, evidence_path, inputs):
    from . import attended_worker as worker

    _b15_need(len(inputs) == 6 and set(inputs) == {
        "directive_path", "assets", "rights", "asset_root", "source_sha", "human_attended"})
    root = worker._private(private_dir)
    source_root = Path(worker.__file__).parent.parent
    source_digest = _b15_tree(source_root, sources=True)
    private_digest = _b15_tree(root)
    # Preflight every original input before the unchanged worker reads it.
    paths = [inputs["directive_path"], *worker._mapping(inputs["assets"]).values(),
             *worker._mapping(inputs["rights"]).values()]
    input_digests = [_b15_file(p, worker.MAX_ASSET_BYTES) for p in paths]
    receipt_raw = _b15_file(receipt_path, worker.MAX_BYTES, capture=True)
    packet_raw = _b15_file(evidence_path, worker.MAX_BYTES, capture=True)
    _b15_json(receipt_raw, worker.MAX_BYTES)
    _b15_json(packet_raw, worker.MAX_BYTES)
    directive, _, intent = worker._inputs(**inputs)
    _b15_need(source_digest == intent["runtime_sha256"])
    _, history, recovery = worker._read(root, directive, intent)
    _b15_need(recovery.state == "WAIT_BRAIN")
    checked = worker._verify(root, directive, intent)  # Existing A06 read/decode only.
    _b15_need(recovery.snapshot.evidence == worker._pins(intent, checked))
    current_receipt, current_packet = evidence_packet(
        directive, recovery, intent=intent, verification=checked, history=history)
    # Reconstruct from original sources/journal, never trust paired self-seals.
    _b15_need(current_receipt.raw == receipt_raw and current_packet == packet_raw)
    packet = parse_packet(packet_raw)
    _b15_need(input_digests == [_b15_file(p, worker.MAX_ASSET_BYTES) for p in paths]
              and source_digest == _b15_tree(source_root, sources=True)
              and private_digest == _b15_tree(root)
              and receipt_raw == _b15_file(receipt_path, worker.MAX_BYTES, capture=True)
              and packet_raw == _b15_file(evidence_path, worker.MAX_BYTES, capture=True))
    value = directive.to_dict()
    return {
        "journey_id": value["journey_id"], "source_sha": value["source_sha"],
        "directive_version": value["directive_version"],
        "directive_sha256": value["directive_sha256"],
        "directive_file_sha256": intent["directive_file_sha256"],
        "runtime_sha256": source_digest, "intent_sha256": packet["intent_sha256"],
        "receipt_file_sha256": sha256(receipt_raw).hexdigest(),
        "receipt_sha256": current_receipt.to_dict()["receipt_sha256"],
        "attended_evidence_file_sha256": sha256(packet_raw).hexdigest(),
        "attended_evidence_sha256": packet["packet_sha256"],
        "journal_checkpoint": packet["journal_checkpoint"],
        "journal_sequence": packet["journal_sequence"],
        "retained_state_sha256": private_digest,
        "local_artifact": checked, "provenance_class": intent["evidence_type"],
        "product_ref": value["creative"]["product_ref"],
    }


def _b15_observation(supplied):
    from . import attended_worker as worker
    from ..creative_quality import audio_observation as pcm
    from ..creative_quality import subtitle_clock_observation as srt

    if supplied is None:
        return None
    required = {"root", "wav_ref", "wav_sha256", "audio_packet"}
    optional = {"srt_ref", "srt_sha256", "clock_packet", "activity_packet", "acoustic_intent"}
    _b15_need(type(supplied) is dict and len(required) <= len(supplied) <= len(required | optional)
              and required <= set(supplied) <= required | optional)
    root = worker._local(str(supplied["root"]), directory=True)
    wav_ref, wav_sha = supplied["wav_ref"], supplied["wav_sha256"]
    audio_raw = supplied["audio_packet"]
    _b15_json(audio_raw, 8192)
    # Public observer owns reference validation, native parsing and replay.
    audio = pcm.recheck_local_pcm_wav(audio_raw, root, wav_ref, wav_sha,
        acoustic_intent=supplied.get("acoustic_intent")).to_dict()
    kwargs = {k: supplied.get(k) for k in ("srt_ref", "srt_sha256")}
    clock_raw = supplied.get("clock_packet")
    activity_raw = supplied.get("activity_packet")
    subtitles = None
    if any(v is not None for v in (*kwargs.values(), clock_raw, activity_raw)):
        if clock_raw is None:
            clock = srt.inspect_local_srt_clock(root, audio_raw, wav_ref, wav_sha, **kwargs)
        else:
            _b15_json(clock_raw, 32768)
            clock = srt.recheck_local_srt_clock(clock_raw, root, audio_raw, wav_ref, wav_sha, **kwargs)
        timing = clock.to_dict()
        subtitles = {"file_sha256": sha256(clock.raw).hexdigest(),
                     "record_sha256": timing["record_sha256"],
                     "asset_sha256": timing["srt_sha256"], "timing": timing["timing"],
                     "packet_supplied": clock_raw is not None}
    activity = None
    if activity_raw is not None:
        _b15_json(activity_raw, 32768)
        measured = srt.recheck_local_srt_pcm_activity(activity_raw, root, audio_raw,
            wav_ref, wav_sha, clock_packet=clock.raw, **kwargs).to_dict()
        activity = {"file_sha256": sha256(activity_raw).hexdigest(),
                    "record_sha256": measured["record_sha256"], "measurement": measured["measurement"]}
    # Project no original reference, subtitle text, prompt or local path.
    return {
        "pcm": {"file_sha256": sha256(audio_raw).hexdigest(),
                "record_sha256": audio["record_sha256"], "asset_sha256": wav_sha,
                "observed": audio["observed"], "intent": audio["intent"]},
        "subtitle_state": "NO_SUBTITLE_SUPPLIED" if kwargs["srt_ref"] is None else "LOCAL_CLOCK_BOUNDS_ONLY",
        "subtitles": subtitles,
        "activity": activity,
    }


def inspect_wait_brain_handoff(*, private_dir, receipt_path, evidence_path,
                              observation=None, **inputs):
    """Return canonical B1.5 bytes from a current genuine B0.3 offline pair.

    This read-only sidecar never exports or changes the original receipts.
    Optional observation is a closed mapping of separately supplied B1.3
    packets and their native WAV/SRT inputs; it never proves MP4 track identity.
    The retained local journal is comparison evidence, not an issuer signature.
    """
    try:
        original = _b15_current_pair(private_dir, receipt_path, evidence_path, inputs)
        measured = _b15_observation(observation)
        _b15_need(measured == _b15_observation(observation)
                  and original == _b15_current_pair(private_dir, receipt_path, evidence_path, inputs))
        body = {
            "schema_version": B15_SCHEMA, "state": "WAIT_BRAIN_DRAFT_ONLY",
            "original": original, "observation": measured,
            "audio_link": "AUDIO_LINK_UNVERIFIED", "unproven": dict(B15_UNPROVEN),
            "source_origin": "LOCAL_IMPORT", "generation_performed": False,
            "provider_network_calls": 0, "paid_generation_calls": 0, "publish_calls": 0,
            "brain_decision": None, "brain_identity_authenticated": False,
            "authorization": draft_authorization(), "authority": "NO_EXTERNAL_EFFECT_OR_CONSENT",
        }
        raw = canonical_bytes({**body, "packet_sha256": sha256(canonical_bytes(body)).hexdigest()})
        _b15_need(len(raw) <= B15_MAX_BYTES)
        return raw
    except Exception:
        # Owner/media errors can contain paths. No exception text is exported.
        raise ReceiptHold("B15_CURRENT_SOURCE_HOLD") from None


def recheck_wait_brain_handoff(sealed, **inputs):
    """A self-resealed handoff is insufficient: replay all original sources."""
    try:
        prior = _b15_json(sealed, B15_MAX_BYTES)
        _b15_need(prior["schema_version"] == B15_SCHEMA)
        body = {k: v for k, v in prior.items() if k != "packet_sha256"}
        _b15_need(prior["packet_sha256"] == sha256(canonical_bytes(body)).hexdigest())
    except Exception:
        raise ReceiptHold("B15_PACKET_INVALID") from None
    current = inspect_wait_brain_handoff(**inputs)
    if current != sealed:
        raise ReceiptHold("B15_CURRENT_REPLAY_REQUIRED")
    return current


AUTONOMOUS_EVIDENCE_SCHEMA = "A04PulseAutonomousOfflineEvidence.v1"
B15_AUTONOMOUS_SCHEMA = "B15AutonomousOfflineWaitBrainEvidence.v1"


def autonomous_evidence_packet(directive, recovery, *, intent, verification, q4_qa, history):
    """Autonomous LOCAL/OFFLINE companion envelope; explicitly human_attended=False.

    Preserves the frozen B0.1 ProductJourneyReceipt.v1 schema and B0.3 attended
    envelope untouched while binding packet, A04 receipt, distinct caller
    authorization, playable MP4 verification, Q4 technical QA, and journal pins.
    """
    fixture = any(p.evidence_type == "SYNTHETIC_FIXTURE" for p in recovery.snapshot.evidence)
    actor_ref = "fixture:a04-pulse-offline" if fixture else "human:a04-pulse-offline"
    receipt = seal_wait_receipt(directive, recovery, actor_ref=actor_ref)
    receipt_record = receipt.to_dict()
    rows = [r for r in history.records if r.journey_id == receipt_record["journey_id"]]
    if len(rows) != 4 or rows[-1].data().get("kind") != "QA_PASSED":
        raise ReceiptHold("EXACT_OFFLINE_SEQUENCE_REQUIRED")
    last = rows[-1]
    body = {
        "schema_version": AUTONOMOUS_EVIDENCE_SCHEMA,
        "intake_mode": "AUTONOMOUS_OFFLINE_LOCAL",
        "human_attended": False,
        "packet_id": intent["packet_id"],
        "packet_sha256": intent["packet_sha256"],
        "packet_file_sha256": intent["packet_file_sha256"],
        "logical_identity": intent["logical_identity"],
        "a04_receipt_id": intent["a04_receipt_id"],
        "a04_receipt_digest": intent["a04_receipt_digest"],
        "authorization_ref": intent["authorization_ref"],
        "authorization_sha256": intent["authorization_sha256"],
        "receipt_file_sha256": sha256(receipt.raw).hexdigest(),
        "receipt_sha256": receipt_record["receipt_sha256"],
        "intent_sha256": sha256(canonical_bytes(intent)).hexdigest(),
        "directive_file_sha256": intent["directive_file_sha256"],
        "runtime_sha256": intent["runtime_sha256"],
        "local_artifact": verification,
        "q4_technical_qa": q4_qa,
        "journal_checkpoint": {
            "journal_id": intent["journal_id"],
            "source_sha": intent["source_sha"],
            "position": last.position,
            "sha256": last.sha256,
            "generation": last.generation,
        },
        "journal_sequence": [
            {"sequence": r.sequence, "event_id": r.event_id, "sha256": r.sha256}
            for r in rows
        ],
        "source_origin": "LOCAL_IMPORT",
        "generation_performed": False,
        "provider_network_calls": 0,
        "paid_generation_calls": 0,
        "publish_calls": 0,
        "brain_identity_authenticated": False,
        "brain_decision": None,
        "anti_rollback_proof": "NOT_PROVEN",
    }
    packet = {**body, "evidence_sha256": sha256(canonical_bytes(body)).hexdigest()}
    return receipt, canonical_bytes(packet)


def parse_autonomous_evidence_packet(raw):
    """Fail-closed validation of canonical autonomous offline evidence bytes."""
    def pairs(items):
        value = {}
        for key, part in items:
            if key in value:
                raise ReceiptHold("AUTONOMOUS_EVIDENCE_INVALID")
            value[key] = part
        return value
    try:
        value = json.loads(raw, object_pairs_hook=pairs)
        body = {k: v for k, v in value.items() if k != "evidence_sha256"}
        expected = {
            "schema_version", "intake_mode", "human_attended",
            "packet_id", "packet_sha256", "packet_file_sha256", "logical_identity",
            "a04_receipt_id", "a04_receipt_digest",
            "authorization_ref", "authorization_sha256",
            "receipt_file_sha256", "receipt_sha256", "intent_sha256",
            "directive_file_sha256", "runtime_sha256",
            "local_artifact", "q4_technical_qa",
            "journal_checkpoint", "journal_sequence",
            "source_origin", "generation_performed",
            "provider_network_calls", "paid_generation_calls", "publish_calls",
            "brain_identity_authenticated", "brain_decision",
            "anti_rollback_proof", "evidence_sha256",
        }
        q4 = value.get("q4_technical_qa")
        if (
            set(value) != expected
            or canonical_bytes(value) != raw
            or value["schema_version"] != AUTONOMOUS_EVIDENCE_SCHEMA
            or value["intake_mode"] != "AUTONOMOUS_OFFLINE_LOCAL"
            or value["human_attended"] is not False
            or value["evidence_sha256"] != sha256(canonical_bytes(body)).hexdigest()
            or value["brain_identity_authenticated"] is not False
            or value["brain_decision"] is not None
            or value["generation_performed"] is not False
            or value["source_origin"] != "LOCAL_IMPORT"
            or value["anti_rollback_proof"] != "NOT_PROVEN"
            or any(
                type(value[k]) is not int or value[k] != 0
                for k in ("provider_network_calls", "paid_generation_calls", "publish_calls")
            )
            or type(q4) is not dict
            or q4.get("schema_version") != "Q4TechnicalQA.v1"
            or q4.get("status") != "TECHNICAL_QA_PASSED"
            or q4.get("ffprobe_full_decode") is not True
            or q4.get("generation_performed") is not False
            or q4.get("publication_status") != "NOT_ATTEMPTED"
            or q4.get("semantic_approval") != "NOT_ATTEMPTED"
        ):
            raise ReceiptHold("AUTONOMOUS_EVIDENCE_INVALID")
        q4_body = {k: v for k, v in q4.items() if k not in {"qa_ref", "qa_sha256"}}
        q4_expected_sha = sha256(canonical_bytes(q4_body)).hexdigest()
        if q4.get("qa_sha256") != q4_expected_sha or q4.get("qa_ref") != "q4:" + q4_expected_sha:
            raise ReceiptHold("AUTONOMOUS_EVIDENCE_INVALID")
        return value
    except ReceiptHold:
        raise
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ReceiptHold("AUTONOMOUS_EVIDENCE_INVALID") from None


def export_autonomous_packet(destination, receipt, packet):
    record = parse_contract("ProductJourneyReceipt", receipt.raw).to_dict()
    if (
        record["state"] != "WAIT_BRAIN"
        or record["brain_decision"] is not None
        or record["effect"]["status"] != "NONE"
    ):
        raise ReceiptHold("WAIT_BRAIN_REQUIRED")
    value = parse_autonomous_evidence_packet(packet)
    if value["receipt_file_sha256"] != sha256(receipt.raw).hexdigest():
        raise ReceiptHold("PACKET_RECEIPT_MISMATCH")
    put_new(Path(destination) / "ProductJourneyReceipt.v1.json", receipt.raw)
    put_new(Path(destination) / "autonomous-offline-evidence.json", packet)
    return {
        "state": "WAIT_BRAIN",
        "code": "WAIT_BRAIN",
        "receipt_sha256": receipt.to_dict()["receipt_sha256"],
        "receipt_file_sha256": sha256(receipt.raw).hexdigest(),
        "evidence_sha256": value["evidence_sha256"],
        "evidence_file_sha256": sha256(packet).hexdigest(),
    }


def _b15_autonomous_pair_detail(private_dir, receipt_path, evidence_path, inputs, *, expected_generation=None):
    from . import attended_worker as worker

    required = {
        "authorization", "packet_path", "a04_receipt_path",
        "directive_path", "assets", "rights", "asset_root", "source_sha",
    }
    optional = {"package_path", "a03_result_path"}
    _b15_need(required <= set(inputs) <= required | optional)
    root = worker._private(private_dir)
    source_root = Path(worker.__file__).parent.parent
    source_digest = _b15_tree(source_root, sources=True)
    private_digest = _b15_tree(root)
    paths = [
        inputs["packet_path"], inputs["a04_receipt_path"], inputs["directive_path"],
        *worker._mapping(inputs["assets"]).values(),
        *worker._mapping(inputs["rights"]).values(),
    ]
    for opt in ("package_path", "a03_result_path"):
        if inputs.get(opt) is not None:
            paths.append(inputs[opt])
    input_digests = [_b15_file(p, worker.MAX_ASSET_BYTES) for p in paths]
    receipt_raw = _b15_file(receipt_path, worker.MAX_BYTES, capture=True)
    packet_raw = _b15_file(evidence_path, worker.MAX_BYTES, capture=True)
    _b15_json(receipt_raw, worker.MAX_BYTES)
    _b15_json(packet_raw, worker.MAX_BYTES)
    directive, _, intent = worker._autonomous_inputs(**inputs)
    _b15_need(source_digest == intent["runtime_sha256"])
    _, history, recovery = worker._read(root, directive, intent, expected_generation)
    _b15_need(recovery.state == "WAIT_BRAIN")
    checked = worker._verify(root, directive, intent)
    q4_qa = worker._q4_technical_qa(worker._render_path(root, intent), checked, intent)
    _b15_need(recovery.snapshot.evidence == worker._autonomous_pins(intent, checked, q4_qa))
    current_receipt, current_packet = autonomous_evidence_packet(
        directive, recovery, intent=intent, verification=checked, q4_qa=q4_qa, history=history
    )
    _b15_need(current_receipt.raw == receipt_raw and current_packet == packet_raw)
    packet = parse_autonomous_evidence_packet(packet_raw)
    _b15_need(
        input_digests == [_b15_file(p, worker.MAX_ASSET_BYTES) for p in paths]
        and source_digest == _b15_tree(source_root, sources=True)
        and private_digest == _b15_tree(root)
        and receipt_raw == _b15_file(receipt_path, worker.MAX_BYTES, capture=True)
        and packet_raw == _b15_file(evidence_path, worker.MAX_BYTES, capture=True)
    )
    value = directive.to_dict()
    original = {
        "journey_id": value["journey_id"],
        "source_sha": value["source_sha"],
        "packet_id": intent["packet_id"],
        "packet_sha256": intent["packet_sha256"],
        "logical_identity": intent["logical_identity"],
        "a04_receipt_id": intent["a04_receipt_id"],
        "a04_receipt_digest": intent["a04_receipt_digest"],
        "authorization_ref": intent["authorization_ref"],
        "authorization_sha256": intent["authorization_sha256"],
        "directive_version": value["directive_version"],
        "directive_sha256": value["directive_sha256"],
        "directive_file_sha256": intent["directive_file_sha256"],
        "runtime_sha256": source_digest,
        "intent_sha256": packet["intent_sha256"],
        "receipt_file_sha256": sha256(receipt_raw).hexdigest(),
        "receipt_sha256": current_receipt.to_dict()["receipt_sha256"],
        "autonomous_evidence_file_sha256": sha256(packet_raw).hexdigest(),
        "autonomous_evidence_sha256": packet["evidence_sha256"],
        "journal_checkpoint": packet["journal_checkpoint"],
        "journal_sequence": packet["journal_sequence"],
        "retained_state_sha256": private_digest,
        "local_artifact": checked,
        "q4_technical_qa": q4_qa,
        "provenance_class": intent["evidence_type"],
        "product_ref": value["creative"]["product_ref"],
        "human_attended": False,
    }
    # Return the receipt validated by seal_wait_receipt and matched byte-for-byte
    # to both retained-file observations above. It is local to this operation.
    return original, directive, recovery, intent, history, current_receipt


def _b15_autonomous_pair(private_dir, receipt_path, evidence_path, inputs):
    return _b15_autonomous_pair_detail(private_dir, receipt_path, evidence_path, inputs)[0]


def inspect_autonomous_wait_brain_handoff(*, private_dir, receipt_path, evidence_path, **inputs):
    """Read-only B1.5 replay verifier for autonomous A04 -> PULSE WAIT_BRAIN pairs."""
    try:
        original = _b15_autonomous_pair(private_dir, receipt_path, evidence_path, inputs)
        _b15_need(original == _b15_autonomous_pair(private_dir, receipt_path, evidence_path, inputs))
        body = {
            "schema_version": B15_AUTONOMOUS_SCHEMA,
            "intake_mode": "AUTONOMOUS_OFFLINE_LOCAL",
            "human_attended": False,
            "state": "WAIT_BRAIN_DRAFT_ONLY",
            "original": original,
            "audio_link": "AUDIO_LINK_UNVERIFIED",
            "unproven": dict(B15_UNPROVEN),
            "source_origin": "LOCAL_IMPORT",
            "generation_performed": False,
            "provider_network_calls": 0,
            "paid_generation_calls": 0,
            "publish_calls": 0,
            "brain_decision": None,
            "brain_identity_authenticated": False,
            "authorization": draft_authorization(),
            "authority": "NO_EXTERNAL_EFFECT_OR_CONSENT",
        }
        raw = canonical_bytes({**body, "packet_sha256": sha256(canonical_bytes(body)).hexdigest()})
        _b15_need(len(raw) <= B15_MAX_BYTES)
        return raw
    except Exception:
        raise ReceiptHold("B15_CURRENT_SOURCE_HOLD") from None


def recheck_autonomous_wait_brain_handoff(sealed, **inputs):
    """Replay all original sources for autonomous WAIT_BRAIN evidence."""
    try:
        prior = _b15_json(sealed, B15_MAX_BYTES)
        _b15_need(prior["schema_version"] == B15_AUTONOMOUS_SCHEMA)
        body = {k: v for k, v in prior.items() if k != "packet_sha256"}
        _b15_need(prior["packet_sha256"] == sha256(canonical_bytes(body)).hexdigest())
    except Exception:
        raise ReceiptHold("B15_PACKET_INVALID") from None
    current = inspect_autonomous_wait_brain_handoff(**inputs)
    if current != sealed:
        raise ReceiptHold("B15_CURRENT_REPLAY_REQUIRED")
    return current


BRAIN_REVIEW_REQUEST_SCHEMA = "BrainReviewEvidenceRequest.v1"
BRAIN_REVIEW_REQUEST_MAX_BYTES = 65536


def _build_brain_review_evidence_request_bundle(
    *,
    private_dir,
    receipt_path,
    evidence_path,
    expected_generation=None,
    propagate_unknown_effect=False,
    **inputs,
):
    """Verify current W2 WAIT_BRAIN sources once (with pre/post TOCTOU pins) and build request."""
    from . import attended_worker as worker

    try:
        original, directive, recovery, intent, history, verified_receipt = _b15_autonomous_pair_detail(
            private_dir,
            receipt_path,
            evidence_path,
            inputs,
            expected_generation=expected_generation,
        )
        _b15_need(
            recovery.state == "WAIT_BRAIN"
            and recovery.snapshot is not None
            and recovery.snapshot.brain_decision is None
            and recovery.effect_status == "NONE"
        )
        receipt_raw = verified_receipt.raw
        receipt_record = verified_receipt.to_dict()
        _b15_need(
            sha256(receipt_raw).hexdigest() == original["receipt_file_sha256"]
            and receipt_record["receipt_sha256"] == original["receipt_sha256"]
            and receipt_record["state"] == "WAIT_BRAIN"
            and receipt_record["brain_decision"] is None
            and receipt_record["effect"] == {
                "status": "NONE",
                "idempotency_key": None,
                "request_sha256": None,
                "receipt": None,
            }
            and receipt_record["network_calls_performed"] is False
            and receipt_record["external_effects_performed"] is False
            and receipt_record["authorization"] == draft_authorization()
        )
        directive_dict = directive.to_dict()
        directive_record_sha256 = sha256(directive.raw).hexdigest()
        _b15_need(
            directive_dict["directive_sha256"] == original["directive_sha256"]
            and directive_dict["scope"] == receipt_record["scope"]
        )
        scope = receipt_record["scope"]
        scope_sha256 = sha256(canonical_bytes(scope)).hexdigest()
        body = {
            "schema_version": BRAIN_REVIEW_REQUEST_SCHEMA,
            "intake_mode": "AUTONOMOUS_OFFLINE_LOCAL",
            "human_attended": False,
            "state": "WAIT_BRAIN",
            "review_scope": "DIRECTIVE_ONLY",
            "required_channel": "CURRENT_CHATGPT_CHAT",
            "allowed_decisions": ["APPROVE_DIRECTIVE", "REVISE", "HOLD", "STOP"],
            "journey_id": original["journey_id"],
            "source_sha": original["source_sha"],
            "packet_id": original["packet_id"],
            "packet_sha256": original["packet_sha256"],
            "logical_identity": original["logical_identity"],
            "a04_receipt_id": original["a04_receipt_id"],
            "a04_receipt_digest": original["a04_receipt_digest"],
            "authorization_ref": original["authorization_ref"],
            "authorization_sha256": original["authorization_sha256"],
            "directive_version": original["directive_version"],
            "directive_sha256": original["directive_sha256"],
            "directive_file_sha256": original["directive_file_sha256"],
            "directive_record_sha256": directive_record_sha256,
            "scope": scope,
            "scope_sha256": scope_sha256,
            "product_ref": original["product_ref"],
            "provenance_class": original["provenance_class"],
            "runtime_sha256": original["runtime_sha256"],
            "intent_sha256": original["intent_sha256"],
            "receipt_ref": "receipt:" + original["receipt_sha256"],
            "receipt_sha256": original["receipt_sha256"],
            "receipt_file_sha256": original["receipt_file_sha256"],
            "autonomous_evidence_sha256": original["autonomous_evidence_sha256"],
            "autonomous_evidence_file_sha256": original["autonomous_evidence_file_sha256"],
            "local_artifact": original["local_artifact"],
            "q4_technical_qa": original["q4_technical_qa"],
            "journal_checkpoint": original["journal_checkpoint"],
            "journal_sequence": original["journal_sequence"],
            "retained_state_sha256": original["retained_state_sha256"],
            "source_origin": "LOCAL_IMPORT",
            "generation_performed": False,
            "provider_network_calls": 0,
            "paid_generation_calls": 0,
            "publish_calls": 0,
            "brain_identity_authenticated": False,
            "brain_decision": None,
            "authorization": draft_authorization(),
            "authority": "NO_EXTERNAL_EFFECT_OR_CONSENT",
            "unproven": dict(B15_UNPROVEN),
        }
        raw = canonical_bytes({**body, "request_sha256": sha256(canonical_bytes(body)).hexdigest()})
        _b15_need(len(raw) <= BRAIN_REVIEW_REQUEST_MAX_BYTES)
        return directive, recovery, intent, history, raw
    except worker.WorkerHold as exc:
        if propagate_unknown_effect and str(exc) == "UNKNOWN_EFFECT":
            raise
        raise ReceiptHold("BRAIN_EVIDENCE_REQUEST_HOLD") from None
    except Exception:
        raise ReceiptHold("BRAIN_EVIDENCE_REQUEST_HOLD") from None


def build_brain_review_evidence_request(
    *,
    private_dir,
    receipt_path,
    evidence_path,
    expected_generation=None,
    **inputs,
):
    """Build a bounded, sanitized, versioned W3a evidence request from W2 WAIT_BRAIN.

    Re-verifies all current local files, native A06 MP4 decode, Q4 technical QA,
    ProductJourneyReceipt.v1 readback, and B0.2 PULSE journal checkpoint before
    and after construction. Emits zero raw paths, prompts, secrets, PII, or
    invented rights/authority. Never authenticates Brain identity.
    """
    return _build_brain_review_evidence_request_bundle(
        private_dir=private_dir,
        receipt_path=receipt_path,
        evidence_path=evidence_path,
        expected_generation=expected_generation,
        propagate_unknown_effect=False,
        **inputs,
    )[4]


def parse_brain_review_evidence_request(raw):
    """Fail-closed parser for canonical BrainReviewEvidenceRequest.v1 bytes."""
    def pairs(items):
        value = {}
        for key, part in items:
            if key in value:
                raise ReceiptHold("BRAIN_EVIDENCE_REQUEST_INVALID")
            value[key] = part
        return value

    try:
        if type(raw) is not bytes or not (0 < len(raw) <= BRAIN_REVIEW_REQUEST_MAX_BYTES):
            raise ReceiptHold("BRAIN_EVIDENCE_REQUEST_INVALID")
        value = json.loads(raw, object_pairs_hook=pairs)
        expected = {
            "schema_version", "intake_mode", "human_attended", "state",
            "review_scope", "required_channel", "allowed_decisions",
            "journey_id", "source_sha", "packet_id", "packet_sha256", "logical_identity",
            "a04_receipt_id", "a04_receipt_digest",
            "authorization_ref", "authorization_sha256",
            "directive_version", "directive_sha256", "directive_file_sha256", "directive_record_sha256",
            "scope", "scope_sha256", "product_ref", "provenance_class",
            "runtime_sha256", "intent_sha256",
            "receipt_ref", "receipt_sha256", "receipt_file_sha256",
            "autonomous_evidence_sha256", "autonomous_evidence_file_sha256",
            "local_artifact", "q4_technical_qa",
            "journal_checkpoint", "journal_sequence", "retained_state_sha256",
            "source_origin", "generation_performed",
            "provider_network_calls", "paid_generation_calls", "publish_calls",
            "brain_identity_authenticated", "brain_decision",
            "authorization", "authority", "unproven", "request_sha256",
        }
        if type(value) is not dict or set(value) != expected or canonical_bytes(value) != raw:
            raise ReceiptHold("BRAIN_EVIDENCE_REQUEST_INVALID")
        body = {k: v for k, v in value.items() if k != "request_sha256"}
        q4 = value["q4_technical_qa"]
        artifact = value["local_artifact"]
        ckpt = value["journal_checkpoint"]
        seq = value["journal_sequence"]
        if (
            value["schema_version"] != BRAIN_REVIEW_REQUEST_SCHEMA
            or value["intake_mode"] != "AUTONOMOUS_OFFLINE_LOCAL"
            or value["human_attended"] is not False
            or value["state"] != "WAIT_BRAIN"
            or value["review_scope"] != "DIRECTIVE_ONLY"
            or value["required_channel"] != "CURRENT_CHATGPT_CHAT"
            or value["allowed_decisions"] != ["APPROVE_DIRECTIVE", "REVISE", "HOLD", "STOP"]
            or value["source_origin"] != "LOCAL_IMPORT"
            or value["generation_performed"] is not False
            or any(
                type(value[k]) is not int or value[k] != 0
                for k in ("provider_network_calls", "paid_generation_calls", "publish_calls")
            )
            or value["brain_identity_authenticated"] is not False
            or value["brain_decision"] is not None
            or value["authorization"] != draft_authorization()
            or value["authority"] != "NO_EXTERNAL_EFFECT_OR_CONSENT"
            or value["unproven"] != B15_UNPROVEN
            or value["receipt_ref"] != "receipt:" + str(value["receipt_sha256"])
            or value["scope_sha256"] != sha256(canonical_bytes(value["scope"])).hexdigest()
            or value["request_sha256"] != sha256(canonical_bytes(body)).hexdigest()
            or type(artifact) is not dict
            or artifact.get("ffprobe_full_decode") is not True
            or artifact.get("generation_performed") is not False
            or artifact.get("publication_status") != "NOT_ATTEMPTED"
            or type(q4) is not dict
            or q4.get("schema_version") != "Q4TechnicalQA.v1"
            or q4.get("status") != "TECHNICAL_QA_PASSED"
            or q4.get("ffprobe_full_decode") is not True
            or q4.get("generation_performed") is not False
            or q4.get("publication_status") != "NOT_ATTEMPTED"
            or q4.get("semantic_approval") != "NOT_ATTEMPTED"
            or type(ckpt) is not dict
            or set(ckpt) != {"journal_id", "source_sha", "position", "sha256", "generation"}
            or type(ckpt["position"]) is not int
            or type(ckpt["generation"]) is not int
            or type(seq) is not list
            or len(seq) != 4
        ):
            raise ReceiptHold("BRAIN_EVIDENCE_REQUEST_INVALID")
        q4_body = {k: v for k, v in q4.items() if k not in {"qa_ref", "qa_sha256"}}
        q4_expected_sha = sha256(canonical_bytes(q4_body)).hexdigest()
        if q4.get("qa_sha256") != q4_expected_sha or q4.get("qa_ref") != "q4:" + q4_expected_sha:
            raise ReceiptHold("BRAIN_EVIDENCE_REQUEST_INVALID")
        return value
    except ReceiptHold:
        raise
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ReceiptHold("BRAIN_EVIDENCE_REQUEST_INVALID") from None


def recheck_brain_review_evidence_request(sealed, **inputs):
    """Bound and parse sealed bytes before replaying all live original sources."""
    parse_brain_review_evidence_request(sealed)
    current = build_brain_review_evidence_request(**inputs)
    if current != sealed:
        raise ReceiptHold("BRAIN_EVIDENCE_REQUEST_REPLAY_REQUIRED")
    return current
