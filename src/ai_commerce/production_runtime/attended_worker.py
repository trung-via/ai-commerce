"""B0.3: one explicit attended invocation; only the reviewed local A06 adapter.

No scheduler, provider retry, authority verifier or BrainDecision ingress.
START coordinates a scoped local filesystem render, not a provider effect.
"""
from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
import json
import re

from ai_commerce.a04_pulse_handoff.handoff import (
    A04PulseHandoffError,
    A04PulseReceiverAuthorization,
    validate_a04_pulse_receiver_intake,
)
from ..e2e import service
from .contracts import MAX_BYTES, canonical_bytes, parse_contract
from .journal import Checkpoint, Journal
from .recovery import replay_verified
from .state_machine import Event, EventKind, EvidencePin
from .receipt import (
    _build_brain_review_evidence_request_bundle,
    autonomous_evidence_packet,
    build_brain_review_evidence_request,
    evidence_packet,
    export_autonomous_packet,
    export_packet,
    parse_autonomous_evidence_packet,
    put_new,
)

# Literal stdlib dependencies, matching B0.2's frozen AST compatibility seam.
# Tests audit every literal load and actual child-process/network boundary.
os = __import__("os")
Path = __import__("pathlib").Path
time = __import__("time")
uuid = __import__("uuid")
msvcrt = __import__("msvcrt") if os.name == "nt" else None

SOURCE_SHA = "32f42b84567e1217a93854389b1c96435bbf454d"
TOOL = "tool:a06-e01-offline-local-stills"
PARAMETERS = {"width": 64, "height": 96, "fps": 12, "frames": 3, "silence": False}
MAX_ASSET_BYTES = 4 * 1024 * 1024
MAX_TREE_BYTES = 32 * 1024 * 1024
_PATH_AMBIGUOUS_CHAR = re.compile(r"[\x00-\x1f:<>|?*]")
_PATH_DEVICES = frozenset({"CON", "PRN", "AUX", "NUL", *("COM" + str(n) for n in range(10)),
                          *("LPT" + str(n) for n in range(10))})


class WorkerHold(ValueError):
    """Only bounded machine codes may leave the private worker."""


def _need(ok, code):
    if not ok:
        raise WorkerHold(code)


def _local(value, *, directory=False, missing=False, under=None, metadata=False):
    """Reject traversal, ADS, Win32 device/UNC/reparse aliases before opening."""
    _need(type(value) is str and 0 < len(value) < 4096 and "\x00" not in value, "LOCAL_PATH_REQUIRED")
    normalized = value.replace("\\", "/")
    _need(not normalized.startswith("//") and not normalized.startswith("/??/"), "UNC_OR_DEVICE_DENIED")
    path = Path(value)
    _need(path.is_absolute(), "ABSOLUTE_PATH_REQUIRED")
    pieces = normalized.split("/")
    for i, piece in enumerate(pieces):
        if i == 0 and re.fullmatch(r"[A-Za-z]:", piece):
            continue
        _need(piece not in {".", ".."} and not piece.endswith((" ", "."))
              and _PATH_AMBIGUOUS_CHAR.search(piece) is None, "PATH_AMBIGUITY_DENIED")
        _need(piece.split(".")[0].upper() not in _PATH_DEVICES, "DEVICE_PATH_DENIED")
    # One nofollow observation per path supplies existence, reparse and type.
    # Keep explicit link/junction checks and all ancestor checks; do not
    # reuse metadata across calls or source-stream custody boundaries.
    target = None
    # Source identity callers need the nofollow observation after the ancestor
    # guards, at this exact boundary. Other callers retain their legacy order.
    # Reuse these lexical ancestors within this guard only; never reuse a
    # filesystem observation or carry a path list across custody boundaries.
    parents = tuple(path.parents)
    parts = (*parents, path) if metadata else (path, *parents)
    for part in parts:
        _need(not part.is_symlink() and not getattr(part, "is_junction", lambda: False)(), "PATH_LINK_DENIED")
        try:
            info = part.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        _need(info.st_mode & 0o170000 != 0o120000, "PATH_LINK_DENIED")
        _need(not (getattr(info, "st_file_attributes", 0) & 0x400), "PATH_REPARSE_DENIED")
        if part is path:
            target = info
    _need(target is not None or (missing and path.parent.is_dir()), "LOCAL_PATH_MISSING")
    if target is not None:
        _need(target.st_mode & 0o170000 == (0o040000 if directory else 0o100000),
              "LOCAL_PATH_TYPE_INVALID")
    if under is not None:
        _need(Path(under) in parents, "ASSET_PATH_ESCAPE")
    return (path, target) if metadata else path


def _private(value):
    path = _local(value, directory=True)
    repo = Path(__file__).resolve().parents[3]
    _need(path != repo and repo not in path.parents, "PRIVATE_PATH_OUTSIDE_REPOSITORY_REQUIRED")
    return path


def _bytes(path, maximum=MAX_BYTES):
    path = _local(str(path))
    _need(path.stat().st_size <= maximum, "LOCAL_FILE_TOO_LARGE")
    raw = path.read_bytes()
    _need(len(raw) <= maximum, "LOCAL_FILE_TOO_LARGE")
    return raw


def _json(path, *, canonical=True):
    raw = _bytes(path)
    def pairs(items):
        result = {}
        for key, value in items:
            _need(key not in result, "DUPLICATE_LOCAL_KEY")
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=pairs)
    _need(not canonical or canonical_bytes(value) == raw, "LOCAL_RECORD_NONCANONICAL")
    return value


def _runtime_hash():
    root = Path(__file__).parent.parent
    # Pin every shipped Python source, including native owner dependencies.
    # This is drift detection against the retained intent, not a Git signature.
    # Source limits are separate from the unchanged private-document _bytes cap.
    maximum, chunk = 8 * 1024 * 1024, 64 * 1024

    def stamp(info, *, directory=False):
        _need(not (info.st_mode & 0o170000 == 0o120000), "PATH_LINK_DENIED")
        _need(not (getattr(info, "st_file_attributes", 0) & 0x400), "PATH_REPARSE_DENIED")
        _need(info.st_mode & 0o170000 == (0o040000 if directory else 0o100000),
              "LOCAL_PATH_TYPE_INVALID")
        identity = (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
                    getattr(info, "st_file_attributes", 0))
        # Cache/non-source writes do not change directory identity. The complete
        # Python inventory and each source's metadata are compared separately.
        return identity if directory else (*identity, info.st_size, info.st_mtime_ns,
                                           getattr(info, "st_birthtime_ns", None), info.st_ctime_ns)

    def inventory():
        files, directories, pending, entries = {}, {}, [root], 0
        while pending:
            directory, info = _local(str(pending.pop()), directory=True, metadata=True)
            before = stamp(info, directory=True)
            directories[directory] = before
            with os.scandir(directory) as children:
                for entry in children:
                    entries += 1
                    _need(entries <= 8192, "SOURCE_TREE_LIMIT")
                    path = Path(entry.path)
                    # Windows DirEntry.stat() omits inode/device/link count;
                    # use fresh nofollow metadata, consistent with fstat().
                    info = path.lstat()
                    _need(not (getattr(info, "st_file_attributes", 0) & 0x400), "PATH_REPARSE_DENIED")
                    _need(info.st_mode & 0o170000 != 0o120000, "PATH_LINK_DENIED")
                    if info.st_mode & 0o170000 == 0o040000:
                        _need(len(directories) + len(pending) < 1024, "SOURCE_TREE_LIMIT")
                        pending.append(path)
                    elif path.match("*.py"):
                        files[path] = stamp(info)
                        _need(len(files) <= 1024, "SOURCE_TREE_LIMIT")
                        _need(info.st_size <= maximum, "SOURCE_FILE_TOO_LARGE")
            _, info = _local(str(directory), directory=True, metadata=True)
            _need(stamp(info, directory=True) == before, "SOURCE_TREE_DRIFT")
        return files, directories

    try:
        files, directories = inventory()
        _need(Path(__file__) in files, "SOURCE_TREE_DRIFT")
        digest = sha256()
        for path in sorted(files):
            _, info = _local(str(path), under=root, metadata=True)
            _need(stamp(info) == files[path], "SOURCE_TREE_DRIFT")
            flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0))
            fd = os.open(path, flags)
            try:
                # Validate the opened identity BEFORE reading, including on
                # Windows where O_NOFOLLOW is unavailable. A swapped link may
                # be opened, but its target's contents must never be read.
                opened = stamp(os.fstat(fd))
                # Windows Python versions can expose different ctime semantics
                # for paths and handles. Compare creation time across them,
                # and retain ctime checks within each metadata API separately.
                _need(opened[:-1] == files[path][:-1], "SOURCE_TREE_DRIFT")
                _, info = _local(str(path), under=root, metadata=True)
                _need(stamp(info) == files[path], "SOURCE_TREE_DRIFT")
                source, total = sha256(), 0
                while True:
                    block = os.read(fd, min(chunk, maximum + 1 - total))
                    if not block:
                        break
                    total += len(block)
                    _need(total <= maximum, "SOURCE_FILE_TOO_LARGE")
                    source.update(block)
                _need(total == files[path][5] and stamp(os.fstat(fd)) == opened, "SOURCE_TREE_DRIFT")
                _, info = _local(str(path), under=root, metadata=True)
                _need(stamp(info) == files[path], "SOURCE_TREE_DRIFT")
            finally:
                os.close(fd)
            name = path.relative_to(root).as_posix().encode("utf-8")
            digest.update(len(name).to_bytes(4, "big") + name + source.digest())
        # Python workers may create/remove bytecode-only __pycache__ folders
        # while independent processes inspect the shipped sources. Such
        # directories are not part of the source hash and must not make an
        # unchanged tree appear to drift. Keep the strict full *.py inventory,
        # and pin identities of EVERY directory containing shipped source
        # files (including their ancestors), not incidental cache directories.
        source_parents = {root}
        for path in files:
            parent = path.parent
            while parent != root:
                source_parents.add(parent)
                parent = parent.parent
        newer_files, newer_dirs = inventory()
        _need(newer_files == files and all(
            newer_dirs.get(path) == directories[path]
            for path in source_parents
        ), "SOURCE_TREE_DRIFT")
        return digest.hexdigest()
    except OSError:
        raise WorkerHold("SOURCE_TREE_UNREADABLE") from None


def _mapping(values):
    _need(type(values) is tuple and len(values) <= 4, "EXPLICIT_LOCAL_INPUTS_REQUIRED")
    result = {}
    for item in values:
        _need(type(item) is str and "=" in item, "LOCAL_INPUT_MAPPING_INVALID")
        ref, path = item.split("=", 1)
        _need(ref not in result, "DUPLICATE_LOCAL_INPUT")
        result[ref] = path
    return result


def _inputs(*, directive_path, assets, rights, asset_root, source_sha, human_attended):
    _need(human_attended is True, "HUMAN_ATTENDED_REQUIRED")
    _need(source_sha == SOURCE_SHA, "SOURCE_SHA_MISMATCH")
    raw = _bytes(_local(directive_path))
    repo = Path(__file__).resolve().parents[3]
    _need(repo not in Path(directive_path).parents, "PRIVATE_DIRECTIVE_OUTSIDE_REPOSITORY_REQUIRED")
    directive = parse_contract("CreativeDirective", raw)
    value = directive.to_dict()
    _need(value["source_sha"] == source_sha, "DIRECTIVE_SOURCE_MISMATCH")
    _need(re.fullmatch(r"journey:[0-9a-f]{32,64}", value["journey_id"]) is not None,
          "SANITIZED_JOURNEY_ID_REQUIRED")
    _need(value["creative"]["product_ref"] is None or re.fullmatch(
        r"product:[0-9a-f]{64}", value["creative"]["product_ref"]) is not None, "OPAQUE_PRODUCT_REQUIRED")
    _need(value["scope"] == {"action_class": "EXPORT_DRAFT", "provider_ref": None,
          "account_ref": None, "surface": None, "asset_sha256": None}
          and value["action_classes"] == ["EXPORT_DRAFT"], "OFFLINE_EXPORT_SCOPE_REQUIRED")
    _need(value["allowed_tools"] == [TOOL], "OFFLINE_TOOL_ALLOWLIST_REQUIRED")
    origin = value["provenance"]
    _need((origin["actor"], origin["evidence_type"]) in
          {("HUMAN", "HUMAN_SUPPLIED"), ("FIXTURE", "SYNTHETIC_FIXTURE")}, "LOCAL_PROVENANCE_REQUIRED")
    for key in ("actor_ref", "source_ref"):
        _need(re.fullmatch(r"(?:human|fixture|local|directive):[0-9a-f]{32,64}", origin[key]) is not None,
              "SANITIZED_SOURCE_REF_REQUIRED")
    root = _private(asset_root)
    chosen, right_files = _mapping(assets), _mapping(rights)
    _need(1 <= len(value["assets"]) <= 4 and len(chosen) == len(value["assets"]), "ASSET_SELECTION_MISMATCH")
    paths, pins, used_rights = [], [], set()
    for asset in value["assets"]:
        _need(asset["ref"] in chosen and re.fullmatch(r"asset:[0-9a-f]{64}", asset["ref"]) is not None,
              "ASSET_SELECTION_MISMATCH")
        path = _local(chosen[asset["ref"]], under=root)
        _need(path.suffix.lower() == ".png", "LOCAL_PNG_REQUIRED")
        image = _bytes(path, MAX_ASSET_BYTES)
        _need(image.startswith(b"\x89PNG\r\n\x1a\n") and len(image) >= 24, "LOCAL_PNG_INVALID")
        width, height = int.from_bytes(image[16:20]), int.from_bytes(image[20:24])
        _need(0 < width <= 1024 and 0 < height <= 1024, "LOCAL_PNG_DIMENSION_LIMIT")
        _need(sha256(image).hexdigest() == asset["sha256"], "ASSET_HASH_MISMATCH")
        _need(asset["evidence_type"] in {"SYNTHETIC_FIXTURE", "HUMAN_SUPPLIED"}, "ASSET_ORIGIN_UNPROVEN")
        right = asset["rights"]
        if asset["evidence_type"] == "SYNTHETIC_FIXTURE":
            _need(origin["evidence_type"] == "SYNTHETIC_FIXTURE" and right == {
                "status": "NOT_APPLICABLE", "ref": None, "sha256": None}, "FIXTURE_RIGHTS_REQUIRED")
        else:
            _need(right["status"] == "GRANTED" and right["ref"] in right_files, "LOCAL_RIGHTS_EVIDENCE_REQUIRED")
            _need(re.fullmatch(r"rights:[0-9a-f]{64}", right["ref"]) is not None, "SANITIZED_RIGHTS_REF_REQUIRED")
            claim_raw = _bytes(_local(right_files[right["ref"]], under=root))
            _need(sha256(claim_raw).hexdigest() == right["sha256"], "RIGHTS_HASH_MISMATCH")
            claim = _json(Path(right_files[right["ref"]]))
            _need(set(claim) == {"schema_version", "asset_sha256", "source_sha", "scope", "status", "valid_from", "expires_at"}
                  and claim["schema_version"] == "LocalStillRights.v1"
                  and claim["asset_sha256"] == asset["sha256"] and claim["source_sha"] == source_sha
                  and claim["scope"] == "OFFLINE_LOCAL_RENDER" and claim["status"] == "GRANTED",
                  "LOCAL_RIGHTS_SCOPE_MISMATCH")
            _need(type(claim["valid_from"]) is int and type(claim["expires_at"]) is int
                  and 0 <= claim["valid_from"] <= _now() < claim["expires_at"], "LOCAL_RIGHTS_EXPIRED")
            used_rights.add(right["ref"])
        paths.append(path)
        pins.append({"sha256": asset["sha256"], "evidence_type": asset["evidence_type"],
                     "rights_sha256": right["sha256"]})
    _need(used_rights == set(right_files) and len(set(paths)) == len(paths), "LOCAL_INPUT_SET_MISMATCH")
    identity = sha256(directive.raw).hexdigest()
    intent = {"schema_version": "AttendedOfflineIntent.v1", "source_sha": source_sha,
        "journey_id": value["journey_id"], "directive_sha256": value["directive_sha256"],
        "directive_version": value["directive_version"], "scope": value["scope"],
        "directive_file_sha256": sha256(raw).hexdigest(), "directive_record_sha256": identity,
        "runtime_sha256": _runtime_hash(), "assets": pins, "tool": TOOL,
        "evidence_type": "SYNTHETIC_FIXTURE" if origin["evidence_type"] == "SYNTHETIC_FIXTURE"
            or any(p["evidence_type"] == "SYNTHETIC_FIXTURE" for p in pins) else "HUMAN_SUPPLIED",
        "parameters": PARAMETERS, "render_ref": "local:e01-" + identity[:24],
        "journal_id": "journal:" + identity[:32]}
    return directive, tuple(paths), intent


def _now():
    return int(time.time())


class _Lock:
    """OS-released process exclusion; journal lease/fence is still mandatory."""
    def __init__(self, root, *, create=False):
        self.path, self.create, self.fd = root / ".attended.lock", create, None

    def __enter__(self):
        _need(msvcrt is not None, "WINDOWS_LOCAL_LOCK_REQUIRED")
        _local(str(self.path), missing=self.create)
        self.fd = os.open(self.path, os.O_RDWR | (os.O_CREAT if self.create else 0), 0o600)
        try:
            msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(self.fd)
            self.fd = None
            raise WorkerHold("PROCESS_LOCK_BUSY") from None
        return self

    def __exit__(self, *args):
        os.close(self.fd)


def _step(name):
    """Named commit cuts for subprocess kill tests; no CLI/env fault switches."""


def _anchor(root, journal):
    checkpoints = sorted(root.glob("checkpoint-*.json"))
    _need(len(checkpoints) <= 64, "CHECKPOINT_LIMIT")
    items = []
    for path in checkpoints:
        _need(re.fullmatch(r"checkpoint-[0-9]{6}\.json", path.name) is not None, "CHECKPOINT_INVALID")
        item = Checkpoint(**_json(path))
        _need(path.name == f"checkpoint-{item.position:06d}.json", "CHECKPOINT_INVALID")
        items.append(item)
    _need(bool(items), "CHECKPOINT_MISSING")
    # A single read transaction verifies the entire history against all
    # retained checkpoints. Return that exact history, not a second snapshot.
    anchored = Journal(journal.path, journal.journal_id, journal.source_sha, items[-1])
    return anchored, anchored.inspect(checkpoints=tuple(items[:-1]))


def _checkpoint(root, journal):
    checkpoint = journal.inspect().checkpoint
    put_new(root / f"checkpoint-{checkpoint.position:06d}.json", canonical_bytes(asdict(checkpoint)))


def _render_path(root, intent):
    return root / intent["render_ref"].replace("local:", "")


def _tree_hash(root, *, preflight=False):
    """Check the bounded tree; only the final evidence scan reads and hashes bytes.

    Preflight is a path/type/size guard, not an authenticated content snapshot.
    Every successful verification still hashes the entire tree after A06.
    """
    _local(str(root), directory=True)
    files, size, pending = {}, 0, [root]
    while pending:
        directory = pending.pop()
        children = list(directory.iterdir())
        _need(len(files) + len(pending) + len(children) <= 512, "LOCAL_OUTPUT_LIMIT")
        for path in children:
            if path.is_dir():
                _local(str(path), directory=True, under=root)
                pending.append(path)
            else:
                _local(str(path), under=root)
                size += path.stat().st_size
                _need(size <= MAX_TREE_BYTES, "LOCAL_OUTPUT_LIMIT")
                files[path.relative_to(root).as_posix()] = (
                    None if preflight else sha256(_bytes(path, MAX_TREE_BYTES)).hexdigest()
                )
    return None if preflight else sha256(canonical_bytes(files)).hexdigest()


def _verify(root, directive, intent):
    dest = _render_path(root, intent)
    _tree_hash(dest, preflight=True)  # Deny reparse paths BEFORE A06 follows owner references.
    record = service.inspect(dest)
    checked = service.verify(dest)  # ffprobe AND full decode of native render/custody.
    request = _json(dest / "custody" / "e01" / "request.json", canonical=False)
    _need(request == {"prompt": directive.to_dict()["creative"]["freeform"],
        "asset_sha256s": [a["sha256"] for a in intent["assets"]],
        "canvas": {k: PARAMETERS[k] for k in ("width", "height", "fps")},
        "frames_per_asset": PARAMETERS["frames"], "silence": PARAMETERS["silence"],
        "source_mode": "LOCAL_IMPORT"}, "OUTPUT_DIRECTIVE_BINDING_MISMATCH")
    _need(checked["ffprobe_full_decode"] is True and checked["generation_performed"] is False
          and checked["publication_status"] == "NOT_ATTEMPTED"
          and [a["artifact_sha256"] for a in record["assets"]] == request["asset_sha256s"],
          "OUTPUT_LOCAL_PROVENANCE_MISMATCH")
    body = {"artifact_ref": "local:video", "artifact_sha256": checked["sha256"],
        "manifest_sha256": sha256(_bytes(dest / "e01-manifest.json")).hexdigest(),
        "tree_sha256": _tree_hash(dest), "ffprobe_full_decode": True,
        "origin": "LOCAL_IMPORT", "generation_performed": False, "publication_status": "NOT_ATTEMPTED"}
    return {**body, "verification_ref": "a06:" + sha256(canonical_bytes(body)).hexdigest()}


def _pins(intent, checked):
    evidence_type = intent["evidence_type"]
    return (EvidencePin("MEDIA_CREATIVE", "local:" + checked["artifact_sha256"],
                        checked["artifact_sha256"], evidence_type),
            EvidencePin("MEDIA_CREATIVE", checked["verification_ref"],
                        sha256(canonical_bytes(checked)).hexdigest(), evidence_type))


def _read(root, directive, intent, expected_generation=None):
    _need(_runtime_hash() == intent["runtime_sha256"], "SOURCE_TREE_DRIFT")
    _need(_json(root / "intent.json") == intent, "DIRECTIVE_ASSET_OR_SOURCE_DRIFT")
    # The identity-only handle carries no verified history. Open it with all
    # retained checkpoints in _anchor, rather than replaying unanchored first.
    journal = Journal(str(_local(str(root / "journal.sqlite"))),
                      intent["journal_id"], intent["source_sha"])
    journal, history = _anchor(root, journal)
    _need({r.journey_id for r in history.records if r.journey_id} == {intent["journey_id"]}, "FOREIGN_JOURNEY")
    result = replay_verified(journal, history, intent["journey_id"], directive=directive,
                             expected_generation=expected_generation)
    if result.state == "UNKNOWN_EFFECT":
        raise WorkerHold("UNKNOWN_EFFECT")
    _need(result.state in {"INPUT_VALIDATED", "RUNNING", "TECHNICAL_QA", "WAIT_BRAIN"}, "JOURNAL_REPLAY_HOLD")
    events = [r for r in history.records if r.kind == "TRANSITION"]
    start_id = "event:start-" + sha256(canonical_bytes(intent)).hexdigest()
    _need(not events or (events[0].event_id == start_id and events[0].data()["tool"] == TOOL), "START_INTENT_MISMATCH")
    return journal, history, result


def _summary(result, checked=None):
    return {"state": result.state, "code": result.state,
            "journal_sequence": len(result.event_sequence),
            "evidence_sha256": result.evidence_sha256,
            "artifact_sha256": checked["artifact_sha256"] if checked else None,
            "provider_network_calls": 0, "paid_generation_calls": 0, "publish_calls": 0}


def _complete(root, directive, intent, journal, lease, *, allow_render, assets, q4_qa=False):
    _, _, current = _read(root, directive, intent)
    if current.state == "INPUT_VALIDATED":
        _need(allow_render, "PRE_START_STOPPED_NO_TOOL_RUN")
        _need(_runtime_hash() == intent["runtime_sha256"] and all(
            sha256(_bytes(path, MAX_ASSET_BYTES)).hexdigest() == pin["sha256"]
            for path, pin in zip(assets, intent["assets"])), "SOURCE_OR_ASSET_DRIFT")
        _step("before_start")
        journal.append_event(Event("event:start-" + sha256(canonical_bytes(intent)).hexdigest(),
            EventKind.START, intent["journey_id"], intent["source_sha"], tool=TOOL),
            directive=directive, lease=lease, at=_now(), expected_sequence=1)
        _checkpoint(root, journal)
        _step("after_start")
        _need(not _render_path(root, intent).exists(), "OUTPUT_ALREADY_EXISTS")
        _need(_runtime_hash() == intent["runtime_sha256"] and all(
            sha256(_bytes(path, MAX_ASSET_BYTES)).hexdigest() == pin["sha256"]
            for path, pin in zip(assets, intent["assets"])), "SOURCE_OR_ASSET_DRIFT")
        service.run(directive.to_dict()["creative"]["freeform"], list(assets),
                    _render_path(root, intent), **PARAMETERS)
        _step("after_a06")
    try:
        checked = _verify(root, directive, intent)
    except Exception:
        raise WorkerHold("PENDING_OFFLINE_EFFECT_RECONCILIATION") from None
    pins = _pins(intent, checked)
    qa_pins = pins
    q4_result = None
    if q4_qa:
        q4_result = _q4_technical_qa(_render_path(root, intent), checked, intent)
        qa_pins = _autonomous_pins(intent, checked, q4_result)
    _, _, current = _read(root, directive, intent)
    if current.state == "RUNNING":
        journal.append_event(Event("event:output-ready", EventKind.OUTPUT_READY,
            intent["journey_id"], intent["source_sha"], evidence=pins),
            directive=directive, lease=lease, at=_now(), expected_sequence=2)
        _checkpoint(root, journal)
        _step("after_output")
    else:
        _need(current.snapshot.evidence == pins, "OUTPUT_EVIDENCE_CHANGED")
    # This is a new technical read after OUTPUT_READY, never a second render.
    _need(_verify(root, directive, intent) == checked, "OUTPUT_EVIDENCE_CHANGED")
    if q4_qa:
        _need(_q4_technical_qa(_render_path(root, intent), checked, intent) == q4_result,
              "Q4_TECHNICAL_QA_CHANGED")
    journal.append_event(Event("event:qa-passed", EventKind.QA_PASSED, intent["journey_id"],
        intent["source_sha"], evidence=qa_pins), directive=directive, lease=lease,
        at=_now(), expected_sequence=3)
    _checkpoint(root, journal)
    _step("after_wait")
    return checked


def run_once(*, private_dir, **inputs):
    """Create exactly one journey and attempt the fixed offline adapter once."""
    directive, assets, intent = _inputs(**inputs)
    root = _private(private_dir)
    with _Lock(root, create=True):
        _need({p.name for p in root.iterdir()} == {".attended.lock"}, "NEW_PRIVATE_DIRECTORY_REQUIRED")
        put_new(root / "intent.json", canonical_bytes(intent))
        journal = Journal.create(str(root / "journal.sqlite"), journal_id=intent["journal_id"], source_sha=intent["source_sha"])
        _checkpoint(root, journal)
        lease = journal.acquire(owner="worker:" + uuid.uuid4().hex, at=_now(), ttl=300, event_id="lease:" + uuid.uuid4().hex)
        _checkpoint(root, journal)
        journal.create_journey(directive, directive_ref="directive:" + intent["directive_sha256"],
            lease=lease, at=_now(), event_id="event:input-accepted")
        _checkpoint(root, journal)
        try:
            checked = _complete(root, directive, intent, journal, lease, allow_render=True, assets=assets)
        finally:
            journal.release(lease, at=_now(), event_id="lease:" + uuid.uuid4().hex)
            _checkpoint(root, journal)
        _, _, result = _read(root, directive, intent)
        return _summary(result, checked)


def inspect_once(*, private_dir, expected_generation=None, **inputs):
    """Read-only journal/owner verification. Never acquire or execute a render."""
    directive, _, intent = _inputs(**inputs)
    root = _private(private_dir)
    _, _, result = _read(root, directive, intent, expected_generation)
    checked = None
    if result.state in {"RUNNING", "TECHNICAL_QA", "WAIT_BRAIN"}:
        try:
            checked = _verify(root, directive, intent)
        except Exception:
            raise WorkerHold("PENDING_OFFLINE_EFFECT_RECONCILIATION") from None
        if result.state in {"TECHNICAL_QA", "WAIT_BRAIN"}:
            _need(result.snapshot.evidence == _pins(intent, checked), "OUTPUT_EVIDENCE_CHANGED")
    return _summary(result, checked)


def resume_once(*, private_dir, reconcile_stopped_generation=None, expected_generation=None, **inputs):
    """Never render. A stopped lease requires explicit exact-generation input.

    Obtaining the native lock proves no cooperating local worker holds it.
    This is attended process reconciliation, not a custody/security attestor.
    """
    directive, assets, intent = _inputs(**inputs)
    root = _private(private_dir)
    with _Lock(root):
        journal, history, result = _read(root, directive, intent, expected_generation)
        if result.state == "WAIT_BRAIN":
            _need(reconcile_stopped_generation is None or (history.lease is not None
                  and type(reconcile_stopped_generation) is int
                  and reconcile_stopped_generation == history.lease.generation), "STALE_FENCING_GENERATION")
            return inspect_once(private_dir=private_dir, expected_generation=expected_generation, **inputs)
        _need(result.state != "INPUT_VALIDATED", "PRE_START_STOPPED_NO_TOOL_RUN")
        # Definitive complete native evidence is required BEFORE any mutation.
        inspect_once(private_dir=private_dir, expected_generation=expected_generation, **inputs)
        if history.lease is not None:
            _need(type(reconcile_stopped_generation) is int
                  and reconcile_stopped_generation == history.lease.generation, "STALE_LEASE_ATTENDED_RECONCILIATION_REQUIRED")
            if _now() < history.lease.expires_at:
                journal.release(history.lease, at=_now(), event_id="lease:" + uuid.uuid4().hex)
                _checkpoint(root, journal)
        else:
            _need(reconcile_stopped_generation is None, "STALE_FENCING_GENERATION")
        lease = journal.acquire(owner="worker:" + uuid.uuid4().hex, at=_now(), ttl=300, event_id="lease:" + uuid.uuid4().hex)
        _checkpoint(root, journal)
        try:
            checked = _complete(root, directive, intent, journal, lease, allow_render=False, assets=assets)
        finally:
            journal.release(lease, at=_now(), event_id="lease:" + uuid.uuid4().hex)
            _checkpoint(root, journal)
        _, _, result = _read(root, directive, intent)
        return _summary(result, checked)


def export_once(*, private_dir, destination, **inputs):
    directive, _, intent = _inputs(**inputs)
    root, dest = _private(private_dir), _private(destination)
    _need(dest != root and root not in dest.parents, "SEPARATE_EXPORT_DIRECTORY_REQUIRED")
    _, history, result = _read(root, directive, intent)
    _need(result.state == "WAIT_BRAIN", "WAIT_BRAIN_REQUIRED")
    checked = _verify(root, directive, intent)
    _need(result.snapshot.evidence == _pins(intent, checked), "OUTPUT_EVIDENCE_CHANGED")
    for name in ("ProductJourneyReceipt.v1.json", "attended-evidence.json"):
        _local(str(dest / name), missing=True)
    receipt, packet = evidence_packet(directive, result, intent=intent, verification=checked, history=history)
    return export_packet(dest, receipt, packet)


def _q4_technical_qa(dest, checked, intent):
    """Fail-closed Q4 technical QA pin derived from verified A06/FFmpeg custody."""
    try:
        record = service.inspect(dest)
        _need(record.get("state") == "DELIVERED", "Q4_TECHNICAL_QA_FAILED")
        render_ref = record["render"]["manifest_ref"]
        manifest_path = _local(str(dest / "custody" / render_ref), under=dest)
        manifest = _json(manifest_path, canonical=False)
        _need(
            manifest.get("state") == "SUCCEEDED"
            and manifest.get("output", {}).get("sha256") == checked["artifact_sha256"]
            and checked.get("ffprobe_full_decode") is True
            and checked.get("generation_performed") is False
            and checked.get("publication_status") == "NOT_ATTEMPTED",
            "Q4_TECHNICAL_QA_FAILED",
        )
        ver = manifest["output"]["verification"]
        expected_frames = PARAMETERS["frames"] * len(intent["assets"])
        _need(
            type(ver) is dict
            and ver.get("codec") == "h264"
            and ver.get("pixel_format") == "yuv420p"
            and ver.get("width") == PARAMETERS["width"]
            and ver.get("height") == PARAMETERS["height"]
            and ver.get("fps") == PARAMETERS["fps"]
            and ver.get("frame_count") == expected_frames
            and (ver.get("audio") is None if not PARAMETERS["silence"] else type(ver.get("audio")) is dict),
            "Q4_TECHNICAL_QA_FAILED",
        )
        body = {
            "schema_version": "Q4TechnicalQA.v1",
            "status": "TECHNICAL_QA_PASSED",
            "ffprobe_full_decode": True,
            "artifact_sha256": checked["artifact_sha256"],
            "verification_ref": checked["verification_ref"],
            "manifest_sha256": checked["manifest_sha256"],
            "tree_sha256": checked["tree_sha256"],
            "codec": ver["codec"],
            "pixel_format": ver["pixel_format"],
            "width": ver["width"],
            "height": ver["height"],
            "fps": ver["fps"],
            "frame_count": ver["frame_count"],
            "duration": ver["duration"],
            "audio_stream": ver["audio"],
            "audio_mode": intent["audio_mode"],
            "cta_mode": intent["cta_mode"],
            "origin": "LOCAL_IMPORT",
            "generation_performed": False,
            "publication_status": "NOT_ATTEMPTED",
            "semantic_approval": "NOT_ATTEMPTED",
        }
        qa_sha = sha256(canonical_bytes(body)).hexdigest()
        return {**body, "qa_ref": "q4:" + qa_sha, "qa_sha256": qa_sha}
    except WorkerHold:
        raise
    except Exception:
        raise WorkerHold("Q4_TECHNICAL_QA_FAILED") from None


def _autonomous_pins(intent, checked, q4_qa):
    evidence_type = intent["evidence_type"]
    return (
        *_pins(intent, checked),
        EvidencePin("MEDIA_CREATIVE", q4_qa["qa_ref"], q4_qa["qa_sha256"], evidence_type),
    )


def _autonomous_inputs(
    *,
    authorization,
    packet_path,
    a04_receipt_path,
    directive_path,
    assets,
    rights=(),
    asset_root,
    source_sha,
    package_path=None,
    a03_result_path=None,
):
    """Versioned, bounded autonomous LOCAL/OFFLINE intake with exact source binding.

    Never mutates legacy SOURCE_SHA and never silently sets human_attended=True.
    Requires distinct A04PulseReceiverAuthorization (human_attended=False) and
    re-verifies exact raw bytes for packet, A04 receipt, CreativeDirective,
    authorized local PNGs, and fresh local rights evidence under private custody.
    """
    _need(type(authorization) is A04PulseReceiverAuthorization, "RECEIVER_AUTHORIZATION_REQUIRED")
    _need(authorization.human_attended is False, "AUTONOMOUS_MODE_CANNOT_CLAIM_HUMAN_ATTENDED")
    _need(type(source_sha) is str and re.fullmatch(r"[0-9a-f]{40}", source_sha) is not None, "SOURCE_SHA_MISMATCH")
    _need(source_sha == authorization.source_sha, "SOURCE_SHA_MISMATCH")

    repo = Path(__file__).resolve().parents[3]
    for label_path in (packet_path, a04_receipt_path, directive_path):
        checked_path = _local(str(label_path))
        _need(repo not in checked_path.parents, "PRIVATE_DIRECTIVE_OUTSIDE_REPOSITORY_REQUIRED")
    packet_raw = _bytes(_local(str(packet_path)))
    a04_receipt_raw = _bytes(_local(str(a04_receipt_path)))
    directive_raw = _bytes(_local(str(directive_path)))

    package_raw = None
    if package_path is not None:
        pkg_p = _local(str(package_path))
        _need(repo not in pkg_p.parents, "PRIVATE_DIRECTIVE_OUTSIDE_REPOSITORY_REQUIRED")
        package_raw = _bytes(pkg_p, MAX_ASSET_BYTES)
    a03_result_raw = None
    if a03_result_path is not None:
        res_p = _local(str(a03_result_path))
        _need(repo not in res_p.parents, "PRIVATE_DIRECTIVE_OUTSIDE_REPOSITORY_REQUIRED")
        a03_result_raw = _bytes(res_p, MAX_ASSET_BYTES)

    directive = parse_contract("CreativeDirective", directive_raw)
    value = directive.to_dict()
    _need(value["source_sha"] == source_sha, "DIRECTIVE_SOURCE_MISMATCH")
    _need(re.fullmatch(r"journey:[0-9a-f]{32,64}", value["journey_id"]) is not None,
          "SANITIZED_JOURNEY_ID_REQUIRED")
    _need(value["creative"]["product_ref"] is None or re.fullmatch(
        r"product:[0-9a-f]{64}", value["creative"]["product_ref"]) is not None, "OPAQUE_PRODUCT_REQUIRED")
    _need(value["scope"] == {"action_class": "EXPORT_DRAFT", "provider_ref": None,
          "account_ref": None, "surface": None, "asset_sha256": None}
          and value["action_classes"] == ["EXPORT_DRAFT"], "OFFLINE_EXPORT_SCOPE_REQUIRED")
    _need(value["allowed_tools"] == [TOOL], "OFFLINE_TOOL_ALLOWLIST_REQUIRED")
    origin = value["provenance"]
    _need((origin["actor"], origin["evidence_type"]) in
          {("HUMAN", "HUMAN_SUPPLIED"), ("FIXTURE", "SYNTHETIC_FIXTURE")}, "LOCAL_PROVENANCE_REQUIRED")
    for key in ("actor_ref", "source_ref"):
        _need(re.fullmatch(r"(?:human|fixture|local|directive):[0-9a-f]{32,64}", origin[key]) is not None,
              "SANITIZED_SOURCE_REF_REQUIRED")

    root = _private(str(asset_root))
    chosen, right_files = _mapping(tuple(assets)), _mapping(tuple(rights))
    _need(1 <= len(value["assets"]) <= 4 and len(chosen) == len(value["assets"]), "ASSET_SELECTION_MISMATCH")
    paths, pins, used_rights = [], [], set()
    asset_bytes_by_ref, rights_bytes_by_ref = {}, {}
    for asset in value["assets"]:
        _need(asset["ref"] in chosen and re.fullmatch(r"asset:[0-9a-f]{64}", asset["ref"]) is not None,
              "ASSET_SELECTION_MISMATCH")
        path = _local(chosen[asset["ref"]], under=root)
        _need(path.suffix.lower() == ".png", "LOCAL_PNG_REQUIRED")
        image = _bytes(path, MAX_ASSET_BYTES)
        _need(image.startswith(b"\x89PNG\r\n\x1a\n") and len(image) >= 24, "LOCAL_PNG_INVALID")
        width, height = int.from_bytes(image[16:20]), int.from_bytes(image[20:24])
        _need(0 < width <= 1024 and 0 < height <= 1024, "LOCAL_PNG_DIMENSION_LIMIT")
        _need(sha256(image).hexdigest() == asset["sha256"], "ASSET_HASH_MISMATCH")
        _need(asset["evidence_type"] in {"SYNTHETIC_FIXTURE", "HUMAN_SUPPLIED"}, "ASSET_ORIGIN_UNPROVEN")
        asset_bytes_by_ref[asset["ref"]] = image
        right = asset["rights"]
        if asset["evidence_type"] == "SYNTHETIC_FIXTURE":
            _need(origin["evidence_type"] == "SYNTHETIC_FIXTURE" and right == {
                "status": "NOT_APPLICABLE", "ref": None, "sha256": None}, "FIXTURE_RIGHTS_REQUIRED")
        else:
            _need(right["status"] == "GRANTED" and right["ref"] in right_files, "LOCAL_RIGHTS_EVIDENCE_REQUIRED")
            _need(re.fullmatch(r"rights:[0-9a-f]{64}", right["ref"]) is not None, "SANITIZED_RIGHTS_REF_REQUIRED")
            claim_path = _local(right_files[right["ref"]], under=root)
            claim_raw = _bytes(claim_path)
            _need(sha256(claim_raw).hexdigest() == right["sha256"], "RIGHTS_HASH_MISMATCH")
            claim = _json(claim_path)
            _need(set(claim) == {"schema_version", "asset_sha256", "source_sha", "scope", "status", "valid_from", "expires_at"}
                  and claim["schema_version"] == "LocalStillRights.v1"
                  and claim["asset_sha256"] == asset["sha256"] and claim["source_sha"] == source_sha
                  and claim["scope"] == "OFFLINE_LOCAL_RENDER" and claim["status"] == "GRANTED",
                  "LOCAL_RIGHTS_SCOPE_MISMATCH")
            _need(type(claim["valid_from"]) is int and type(claim["expires_at"]) is int
                  and 0 <= claim["valid_from"] <= _now() < claim["expires_at"], "LOCAL_RIGHTS_EXPIRED")
            used_rights.add(right["ref"])
            rights_bytes_by_ref[right["ref"]] = claim_raw
        paths.append(path)
        pins.append({"sha256": asset["sha256"], "evidence_type": asset["evidence_type"],
                     "rights_sha256": right["sha256"]})
    _need(used_rights == set(right_files) and len(set(paths)) == len(paths), "LOCAL_INPUT_SET_MISMATCH")

    try:
        validated = validate_a04_pulse_receiver_intake(
            packet_raw,
            a04_receipt=a04_receipt_raw,
            directive=directive_raw,
            authorization=authorization,
            expected_source_sha=source_sha,
            directive_bytes=directive_raw,
            receipt_bytes=a04_receipt_raw,
            package_bytes=package_raw,
            a03_result_bytes=a03_result_raw,
            asset_bytes_by_ref=asset_bytes_by_ref,
            rights_bytes_by_ref=rights_bytes_by_ref,
            expected_journey_id=authorization.journey_id,
            expected_cycle_id=authorization.cycle_id,
        )
    except A04PulseHandoffError as exc:
        raise WorkerHold(exc.code) from None

    packet = validated.packet
    directive_record_sha = sha256(directive.raw).hexdigest()
    identity = sha256(
        canonical_bytes({
            "directive_record_sha256": directive_record_sha,
            "packet_id": packet.packet_id,
            "packet_sha256": packet.packet_sha256,
            "logical_identity": packet.logical_identity,
            "source_sha": source_sha,
        })
    ).hexdigest()
    intent = {
        "schema_version": "A04PulseAutonomousOfflineIntent.v1",
        "intake_mode": "AUTONOMOUS_OFFLINE_LOCAL",
        "human_attended": False,
        "source_sha": source_sha,
        "journey_id": value["journey_id"],
        "cycle_id": packet.cycle_id,
        "job_id": packet.job_id,
        "attempt": packet.attempt,
        "packet_id": packet.packet_id,
        "packet_sha256": packet.packet_sha256,
        "packet_file_sha256": sha256(packet_raw).hexdigest(),
        "logical_identity": packet.logical_identity,
        "a04_receipt_id": packet.a04_receipt_id,
        "a04_receipt_digest": packet.a04_receipt_digest,
        "authorization_ref": authorization.authorization_ref,
        "authorization_sha256": authorization.digest,
        "directive_sha256": value["directive_sha256"],
        "directive_version": value["directive_version"],
        "scope": value["scope"],
        "directive_file_sha256": sha256(directive_raw).hexdigest(),
        "directive_record_sha256": directive_record_sha,
        "runtime_sha256": _runtime_hash(),
        "assets": pins,
        "tool": TOOL,
        "audio_mode": packet.audio_mode,
        "cta_mode": packet.cta_mode,
        "evidence_type": "SYNTHETIC_FIXTURE" if origin["evidence_type"] == "SYNTHETIC_FIXTURE"
            or any(p["evidence_type"] == "SYNTHETIC_FIXTURE" for p in pins) else "HUMAN_SUPPLIED",
        "parameters": PARAMETERS,
        "render_ref": "local:e01-" + identity[:24],
        "journal_id": "journal:" + identity[:32],
    }
    return directive, tuple(paths), intent


def _autonomous_export_and_summary(root, dest, directive, intent, history, result, checked, q4_qa, *, write):
    receipt, evidence_raw = autonomous_evidence_packet(
        directive, result, intent=intent, verification=checked, q4_qa=q4_qa, history=history
    )
    if write:
        for name in ("ProductJourneyReceipt.v1.json", "autonomous-offline-evidence.json"):
            _local(str(dest / name), missing=True)
        exported = export_autonomous_packet(dest, receipt, evidence_raw)
    else:
        receipt_path = _local(str(dest / "ProductJourneyReceipt.v1.json"))
        evidence_path = _local(str(dest / "autonomous-offline-evidence.json"))
        _need(_bytes(receipt_path) == receipt.raw, "RECEIPT_READBACK_MISMATCH")
        _need(_bytes(evidence_path) == evidence_raw, "RECEIPT_READBACK_MISMATCH")
        parsed_ev = parse_autonomous_evidence_packet(evidence_raw)
        exported = {
            "receipt_sha256": receipt.to_dict()["receipt_sha256"],
            "receipt_file_sha256": sha256(receipt.raw).hexdigest(),
            "evidence_sha256": parsed_ev["evidence_sha256"],
            "evidence_file_sha256": sha256(evidence_raw).hexdigest(),
        }
    parsed_ev = parse_autonomous_evidence_packet(evidence_raw)
    return {
        "schema_version": "A04PulseReceiverReceipt.v1",
        "intake_mode": "AUTONOMOUS_OFFLINE_LOCAL",
        "human_attended": False,
        "state": result.state,
        "code": result.state,
        "journey_id": intent["journey_id"],
        "source_sha": intent["source_sha"],
        "packet_id": intent["packet_id"],
        "packet_sha256": intent["packet_sha256"],
        "logical_identity": intent["logical_identity"],
        "a04_receipt_id": intent["a04_receipt_id"],
        "a04_receipt_digest": intent["a04_receipt_digest"],
        "authorization_ref": intent["authorization_ref"],
        "authorization_sha256": intent["authorization_sha256"],
        "journal_id": intent["journal_id"],
        "journal_sequence": len(result.event_sequence),
        "journal_checkpoint": parsed_ev["journal_checkpoint"],
        "evidence_sha256": result.evidence_sha256,
        "artifact_sha256": checked["artifact_sha256"],
        "q4_qa_ref": q4_qa["qa_ref"],
        "q4_qa_sha256": q4_qa["qa_sha256"],
        "receipt_sha256": exported["receipt_sha256"],
        "receipt_file_sha256": exported["receipt_file_sha256"],
        "evidence_packet_sha256": exported["evidence_sha256"],
        "evidence_file_sha256": exported["evidence_file_sha256"],
        "brain_decision": None,
        "provider_network_calls": 0,
        "paid_generation_calls": 0,
        "publish_calls": 0,
    }


def receive_a04_pulse_handoff(*, private_dir, export_dir, **inputs):
    """Execute one bounded autonomous LOCAL/OFFLINE A04 -> PULSE handoff to WAIT_BRAIN."""
    directive, assets, intent = _autonomous_inputs(**inputs)
    root, dest = _private(str(private_dir)), _private(str(export_dir))
    _need(dest != root and root not in dest.parents and dest not in root.parents,
          "SEPARATE_EXPORT_DIRECTORY_REQUIRED")
    with _Lock(root, create=True):
        _need({p.name for p in root.iterdir()} == {".attended.lock"}, "NEW_PRIVATE_DIRECTORY_REQUIRED")
        put_new(root / "intent.json", canonical_bytes(intent))
        journal = Journal.create(
            str(root / "journal.sqlite"),
            journal_id=intent["journal_id"],
            source_sha=intent["source_sha"],
        )
        _checkpoint(root, journal)
        lease = journal.acquire(
            owner="worker:" + uuid.uuid4().hex,
            at=_now(),
            ttl=300,
            event_id="lease:" + uuid.uuid4().hex,
        )
        _checkpoint(root, journal)
        journal.create_journey(
            directive,
            directive_ref="directive:" + intent["directive_sha256"],
            lease=lease,
            at=_now(),
            event_id="event:input-accepted",
        )
        _checkpoint(root, journal)
        # Do not release the fencing lease after an interrupted native A06 effect.
        # An ambiguous crash must be reconciled against this generation first.
        checked = _complete(
            root, directive, intent, journal, lease,
            allow_render=True, assets=assets, q4_qa=True,
        )
        journal.release(lease, at=_now(), event_id="lease:" + uuid.uuid4().hex)
        _checkpoint(root, journal)
        _, history, result = _read(root, directive, intent)
        _need(result.state == "WAIT_BRAIN", "WAIT_BRAIN_REQUIRED")
        q4_qa = _q4_technical_qa(_render_path(root, intent), checked, intent)
        _need(result.snapshot.evidence == _autonomous_pins(intent, checked, q4_qa), "OUTPUT_EVIDENCE_CHANGED")
        return _autonomous_export_and_summary(
            root, dest, directive, intent, history, result, checked, q4_qa, write=True
        )


def inspect_a04_pulse_handoff(*, private_dir, export_dir=None, expected_generation=None, **inputs):
    """Read-only journal/MP4/Q4/receipt verification for autonomous A04 -> PULSE handoff."""
    directive, _, intent = _autonomous_inputs(**inputs)
    root = _private(str(private_dir))
    _, history, result = _read(root, directive, intent, expected_generation)
    checked = None
    q4_qa = None
    if result.state in {"RUNNING", "TECHNICAL_QA", "WAIT_BRAIN"}:
        try:
            checked = _verify(root, directive, intent)
        except Exception:
            raise WorkerHold("PENDING_OFFLINE_EFFECT_RECONCILIATION") from None
        if result.state == "TECHNICAL_QA":
            _need(result.snapshot.evidence == _pins(intent, checked), "OUTPUT_EVIDENCE_CHANGED")
        elif result.state == "WAIT_BRAIN":
            q4_qa = _q4_technical_qa(_render_path(root, intent), checked, intent)
            _need(result.snapshot.evidence == _autonomous_pins(intent, checked, q4_qa), "OUTPUT_EVIDENCE_CHANGED")
    if export_dir is not None:
        dest = _private(str(export_dir))
        _need(dest != root and root not in dest.parents and dest not in root.parents,
              "SEPARATE_EXPORT_DIRECTORY_REQUIRED")
        _need(result.state == "WAIT_BRAIN", "WAIT_BRAIN_REQUIRED")
        return _autonomous_export_and_summary(
            root, dest, directive, intent, history, result, checked, q4_qa, write=False
        )
    return {
        **_summary(result, checked),
        "intake_mode": "AUTONOMOUS_OFFLINE_LOCAL",
        "human_attended": False,
        "q4_qa_ref": q4_qa["qa_ref"] if q4_qa else None,
        "q4_qa_sha256": q4_qa["qa_sha256"] if q4_qa else None,
    }


def resume_a04_pulse_handoff(
    *,
    private_dir,
    export_dir,
    reconcile_stopped_generation=None,
    expected_generation=None,
    **inputs,
):
    """Converge a stopped autonomous receiver without ever rendering a second time."""
    directive, assets, intent = _autonomous_inputs(**inputs)
    root, dest = _private(str(private_dir)), _private(str(export_dir))
    _need(dest != root and root not in dest.parents and dest not in root.parents,
          "SEPARATE_EXPORT_DIRECTORY_REQUIRED")
    with _Lock(root):
        journal, history, result = _read(root, directive, intent, expected_generation)
        if result.state == "WAIT_BRAIN":
            _need(
                reconcile_stopped_generation is None
                or (
                    history.lease is not None
                    and type(reconcile_stopped_generation) is int
                    and reconcile_stopped_generation == history.lease.generation
                ),
                "STALE_FENCING_GENERATION",
            )
            checked = _verify(root, directive, intent)
            q4_qa = _q4_technical_qa(_render_path(root, intent), checked, intent)
            _need(result.snapshot.evidence == _autonomous_pins(intent, checked, q4_qa), "OUTPUT_EVIDENCE_CHANGED")
            return _autonomous_export_and_summary(
                root, dest, directive, intent, history, result, checked, q4_qa, write=True
            )
        _need(result.state != "INPUT_VALIDATED", "PRE_START_STOPPED_NO_TOOL_RUN")
        # Definitive complete verified MP4 + Q4 QA is required BEFORE any mutation.
        checked = _verify(root, directive, intent)
        _q4_technical_qa(_render_path(root, intent), checked, intent)
        if history.lease is not None:
            _need(
                type(reconcile_stopped_generation) is int
                and reconcile_stopped_generation == history.lease.generation,
                "STALE_LEASE_ATTENDED_RECONCILIATION_REQUIRED",
            )
            if _now() < history.lease.expires_at:
                journal.release(history.lease, at=_now(), event_id="lease:" + uuid.uuid4().hex)
                _checkpoint(root, journal)
        else:
            _need(reconcile_stopped_generation is None, "STALE_FENCING_GENERATION")
        lease = journal.acquire(
            owner="worker:" + uuid.uuid4().hex,
            at=_now(),
            ttl=300,
            event_id="lease:" + uuid.uuid4().hex,
        )
        _checkpoint(root, journal)
        # A second interrupted recovery also remains fenced until its exact
        # generation is reconciled; never clear an ambiguous native effect.
        checked = _complete(
            root, directive, intent, journal, lease,
            allow_render=False, assets=assets, q4_qa=True,
        )
        journal.release(lease, at=_now(), event_id="lease:" + uuid.uuid4().hex)
        _checkpoint(root, journal)
        _, history, result = _read(root, directive, intent)
        _need(result.state == "WAIT_BRAIN", "WAIT_BRAIN_REQUIRED")
        q4_qa = _q4_technical_qa(_render_path(root, intent), checked, intent)
        _need(result.snapshot.evidence == _autonomous_pins(intent, checked, q4_qa), "OUTPUT_EVIDENCE_CHANGED")
        return _autonomous_export_and_summary(
            root, dest, directive, intent, history, result, checked, q4_qa, write=True
        )


def build_a04_pulse_brain_evidence_request(
    *,
    private_dir,
    export_dir,
    expected_generation=None,
    **inputs,
):
    """Build deterministic, sanitized BrainReviewEvidenceRequest.v1 bytes from W2 WAIT_BRAIN.

    Read-only: re-verifies current local files, native A06 MP4 decode, Q4
    technical QA, ProductJourneyReceipt.v1 readback, and B0.2 journal checkpoint.
    Never mutates journal/exports and never authenticates Brain identity.
    """
    root = _private(str(private_dir))
    dest = _private(str(export_dir))
    _need(dest != root and root not in dest.parents and dest not in root.parents,
          "SEPARATE_EXPORT_DIRECTORY_REQUIRED")
    return build_brain_review_evidence_request(
        private_dir=str(root),
        receipt_path=str(dest / "ProductJourneyReceipt.v1.json"),
        evidence_path=str(dest / "autonomous-offline-evidence.json"),
        expected_generation=expected_generation,
        **inputs,
    )


def load_a04_pulse_wait_brain_snapshot(
    *,
    private_dir,
    export_dir,
    expected_generation=None,
    **inputs,
):
    """Read-only verified W2 WAIT_BRAIN snapshot + current BrainReviewEvidenceRequest.v1 bytes."""
    root = _private(str(private_dir))
    dest = _private(str(export_dir))
    _need(dest != root and root not in dest.parents and dest not in root.parents,
          "SEPARATE_EXPORT_DIRECTORY_REQUIRED")
    return _build_brain_review_evidence_request_bundle(
        private_dir=str(root),
        receipt_path=str(dest / "ProductJourneyReceipt.v1.json"),
        evidence_path=str(dest / "autonomous-offline-evidence.json"),
        expected_generation=expected_generation,
        propagate_unknown_effect=True,
        **inputs,
    )


def run_local_production_journey(
    *,
    state_dir,
    a10_state_dir,
    base_dir=None,
    source_sha,
    manifest,
    mode,
    permissions=(),
    capability=None,
    a10_grant,
    a03_grant,
    configuration,
    reasoner,
    a03_authorization,
    attempt,
    correlation_id,
    pulse_grant=None,
    directive_ref=None,
    asset_root=None,
    assets=None,
    rights=(),
    cta_mode="NONE",
    cta_text=None,
    revision_inputs=None,
):
    """Compose one bounded local production journey across existing A10 -> A03 -> A04 [-> PULSE].

    Keyword-only entrypoint reusing existing owners and the shared production.sqlite
    directory via short-lived route-scoped ProductionPipelineOrchestrator handles.
    No new class, DB, schema, scheduler, automatic retry, or synthetic BrainDecision.
    """
    from ai_commerce.creative.briefs import brief_digest
    from ai_commerce.creative.live import InvocationAuthorization, LiveCreativeReasoner
    from ai_commerce.creative.sidecars import CreativeSidecarStore
    from ai_commerce.creative.store import CreativeStore
    from ai_commerce.creative.v2 import (
        A03CreativeCycleJob,
        A03CreativeProductionJob,
        CreativeJobProvenance,
        ModelConfiguration,
        run_creative_cycle,
        run_creative_production,
    )
    from ai_commerce.media.generation import A04CreativeHandoffReceipt
    from ai_commerce.opportunity.bridge.cli import run_automation
    from ai_commerce.opportunity.core.models import OpportunityError, validate_research_request
    from ai_commerce.opportunity.signals.files import local_path, read_local
    from ai_commerce.production_orchestration import (
        LocalAuthorization,
        ProductionPipelineOrchestrator,
        bytes_digest,
    )

    has_rights = rights is not None and not (type(rights) in (tuple, list) and len(rights) == 0)
    has_cta = cta_mode != "NONE" or cta_text is not None
    pulse_requested = (
        any(v is not None for v in (pulse_grant, directive_ref, asset_root, assets))
        or has_rights
        or has_cta
    )

    if pulse_requested:
        _need(
            pulse_grant is not None
            and directive_ref is not None
            and asset_root is not None
            and assets is not None,
            "INCOMPLETE_PULSE_INPUTS",
        )
        _need(type(pulse_grant) is LocalAuthorization, "LOCAL_AUTHORIZATION_REQUIRED")
        _need(pulse_grant.route_id == "a04-to-pulse-offline", "LOCAL_ROUTE_MISMATCH")
        _need(
            isinstance(directive_ref, (str, Path)) and isinstance(asset_root, (str, Path)),
            "INCOMPLETE_PULSE_INPUTS",
        )
        _need(
            type(assets) in (tuple, list)
            and 1 <= len(assets) <= 4
            and all(type(item) is str and "=" in item for item in assets),
            "INCOMPLETE_PULSE_INPUTS",
        )
        _need(
            rights is None
            or (
                type(rights) in (tuple, list)
                and len(rights) <= 4
                and all(type(item) is str and "=" in item for item in rights)
            ),
            "INCOMPLETE_PULSE_INPUTS",
        )
        _need(type(cta_mode) is str and cta_mode in ("NONE", "EXPLICIT"), "INVALID_CTA_MODE")
        _need(cta_text is None or type(cta_text) is str, "INVALID_CTA_TEXT")

    sha_pattern = r"[0-9a-f]{40}" if pulse_requested else r"[0-9a-f]{40}(?:[0-9a-f]{24})?"
    _need(type(source_sha) is str and re.fullmatch(sha_pattern, source_sha) is not None, "SOURCE_SHA_MISMATCH")

    _need(
        type(a10_grant) is LocalAuthorization and type(a03_grant) is LocalAuthorization,
        "LOCAL_AUTHORIZATION_REQUIRED",
    )
    _need(a10_grant.route_id == "a10-m05-to-a03", "LOCAL_ROUTE_MISMATCH")
    _need(a03_grant.route_id == "a03-to-a04", "LOCAL_ROUTE_MISMATCH")
    _need(a10_grant.source_sha == source_sha and a03_grant.source_sha == source_sha, "SOURCE_SHA_MISMATCH")
    _need(a10_grant.journey_id == a03_grant.journey_id, "JOURNEY_ID_MISMATCH")
    _need(a10_grant.cycle_id == a03_grant.cycle_id, "CYCLE_ID_MISMATCH")

    if pulse_requested:
        _need(pulse_grant.source_sha == source_sha, "SOURCE_SHA_MISMATCH")
        _need(pulse_grant.journey_id == a03_grant.journey_id, "JOURNEY_ID_MISMATCH")
        _need(pulse_grant.cycle_id == a03_grant.cycle_id, "CYCLE_ID_MISMATCH")
        _need(pulse_grant.job_id == a03_grant.job_id, "JOB_ID_MISMATCH")

    _need(type(manifest) is dict, "MANIFEST_REQUIRED")
    _need(
        type(manifest.get("job_id")) is str
        and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", manifest["job_id"]) is not None,
        "A10_JOB_ID_INVALID",
    )
    _need(a10_grant.job_id == manifest["job_id"], "A10_JOB_ID_MISMATCH")
    _need(manifest.get("source_sha") == source_sha, "SOURCE_SHA_MISMATCH")
    _need(type(mode) is str and mode in ("offline", "execute", "brain-research"), "INVALID_A10_MODE")
    if mode == "brain-research":
        try:
            validate_research_request(manifest)
        except OpportunityError as exc:
            raise WorkerHold(exc.code) from None
        _need(capability is None, "INVALID_CAPABILITY")
    else:
        _need(manifest.get("decision_mode", "autonomous") == "autonomous", "MANUAL_MODE_NOT_ALLOWED")
    _need(
        type(permissions) in (tuple, list, set, frozenset)
        and all(type(item) is str for item in permissions),
        "INVALID_PERMISSIONS",
    )
    _need(capability is None or type(capability) is dict, "INVALID_CAPABILITY")
    _need(revision_inputs is None or type(revision_inputs) is dict, "INVALID_REVISION_INPUTS")

    _need(type(configuration) is ModelConfiguration, "A03_CONFIGURATION_REQUIRED")
    _need(type(reasoner) is LiveCreativeReasoner, "A03_REASONER_REQUIRED")
    _need(type(a03_authorization) is InvocationAuthorization, "A03_AUTHORIZATION_REQUIRED")
    _need(type(attempt) is int and attempt >= 1, "INVALID_ATTEMPT")
    _need(
        type(correlation_id) is str
        and 0 < len(correlation_id) <= 512
        and correlation_id == correlation_id.strip()
        and not any(ord(c) < 32 for c in correlation_id),
        "INVALID_CORRELATION_ID",
    )

    _need(
        isinstance(state_dir, (str, Path))
        and isinstance(a10_state_dir, (str, Path))
        and (isinstance(base_dir, (str, Path)) or (mode == "brain-research" and base_dir is None)),
        "LOCAL_PATH_REQUIRED",
    )
    prod_dir = local_path(state_dir)
    a10_dir = local_path(a10_state_dir)
    base_dir_path = local_path(base_dir) if base_dir is not None else a10_dir
    _need(
        prod_dir != a10_dir
        and prod_dir not in a10_dir.parents
        and a10_dir not in prod_dir.parents
        and prod_dir != base_dir_path
        and (mode == "brain-research" and base_dir is None or a10_dir != base_dir_path),
        "SEPARATE_STATE_DIRS_REQUIRED",
    )
    if base_dir is not None:
        _need(base_dir_path.is_dir(), "BASE_DIR_MISSING")

    a10_selection_mode = (
        "OFFLINE_DETERMINISTIC"
        if mode == "offline"
        else ("BRAIN_RESEARCH" if mode == "brain-research" else "EXECUTE_AI_ASSESSMENT")
    )

    def _result(
        *,
        stage,
        status,
        reason,
        wait_brain=False,
        media_execution="NOT_ATTEMPTED",
        pulse_status="NOT_ATTEMPTED",
        a10_result=None,
        a10_dispatch=None,
        a03_brief_digest=None,
        a03_cycle_result=None,
        a03_production_result=None,
        a03_dispatch=None,
        a04_receipt=None,
        a04_receipt_ref=None,
        pulse_dispatch=None,
        pulse_receipt=None,
        pulse_receipt_ref=None,
        pulse_key=None,
        brain_decision=None,
        revision_route=None,
        revision_result=None,
    ):
        payload = {
            "stage": stage,
            "status": status,
            "reason": reason,
            "wait_brain": wait_brain,
            "media_execution": media_execution,
            "pulse_status": pulse_status,
            "a10_selection_mode": a10_selection_mode,
            "a10_result": a10_result,
            "a10_dispatch": a10_dispatch,
            "a03_brief_digest": a03_brief_digest,
            "a03_cycle_result": a03_cycle_result,
            "a03_production_result": a03_production_result,
            "a03_dispatch": a03_dispatch,
            "a04_receipt": a04_receipt,
            "a04_receipt_ref": a04_receipt_ref,
            "pulse_dispatch": pulse_dispatch,
            "pulse_receipt": pulse_receipt,
            "pulse_receipt_ref": pulse_receipt_ref,
            "pulse_key": pulse_key,
            "brain_decision": brain_decision,
        }
        if revision_route is not None or revision_result is not None:
            payload["revision_route"] = revision_route
            payload["revision_result"] = revision_result
        return payload

    # 1) A10 automation -> A03 brief intake over shared production.sqlite
    a10_owner = ProductionPipelineOrchestrator(
        state_dir=prod_dir,
        source_sha=source_sha,
        local_authorization=a10_grant,
    )
    a10_result = run_automation(
        manifest,
        base_dir=base_dir_path,
        source_sha=source_sha,
        state_dir=a10_dir,
        mode=mode,
        permissions=tuple(permissions),
        capability=capability,
        production=a10_owner,
    )
    a10_dispatch = a10_owner.last_result
    _need(
        type(a10_result) is dict and a10_result.get("schema_version") == "A10AutomationResult.v1",
        "A10_RESULT_INVALID",
    )
    a10_complete = (
        a10_result.get("status"),
        a10_result.get("reason"),
        a10_result.get("next_step"),
        a10_result.get("next_state"),
    ) == ("COMPLETE", "A03_BRIEF_CREATED", "READY_FOR_A03_DISPATCH", "READY_FOR_A03_DISPATCH")
    if not a10_complete:
        a10_reason = a10_result.get("reason") or "A10_NOT_COMPLETE"
        assessment = a10_result.get("assessment")
        if a10_reason == "NO_SUITABLE_OPPORTUNITY":
            blocked_status = "NO_SUITABLE_OPPORTUNITY"
        elif a10_reason == "UNKNOWN_EFFECT" or (
            type(assessment) is dict and assessment.get("status") == "UNKNOWN_EFFECT"
        ):
            blocked_status = "UNKNOWN"
        else:
            blocked_status = a10_result.get("status") or "FAILED"
        return _result(
            stage="A10",
            status=blocked_status,
            reason=a10_reason,
            wait_brain=(mode == "brain-research" and a10_reason == "M00_RESEARCH_PENDING"),
            a10_result=a10_result,
            a10_dispatch=a10_dispatch,
        )

    a10_dispatch_ok = (
        a10_dispatch is not None
        and a10_dispatch.status == "SUCCESS"
        and a10_dispatch.event is not None
        and a10_dispatch.event.receipt is not None
        and a10_dispatch.event.receipt.outcome == "SUCCESS"
        and a10_dispatch.event.receipt.consumer_executed is True
    )
    if not a10_dispatch_ok:
        return _result(
            stage="A10_TO_A03",
            status=a10_dispatch.status if a10_dispatch is not None else "UNKNOWN",
            reason=(
                a10_dispatch.reason
                if a10_dispatch is not None and a10_dispatch.reason
                else "A10_DISPATCH_NOT_SUCCESS"
            ),
            a10_result=a10_result,
            a10_dispatch=a10_dispatch,
        )

    a10_receipt = a10_dispatch.event.receipt
    a10_handoff = a10_receipt.spec.local_handoff
    _need(a10_handoff is not None, "A10_HANDOFF_MISSING")
    _need(
        a10_handoff.source_sha == source_sha
        and a10_handoff.journey_id == a10_grant.journey_id
        and a10_handoff.cycle_id == a10_grant.cycle_id
        and a10_handoff.job_id == a10_grant.job_id
        and a10_handoff.producer_event_id == a10_result.get("event_id")
        and a10_receipt.output_sha256 == a10_result.get("brief_sha256"),
        "A10_RECEIPT_LINEAGE_MISMATCH",
    )
    a10_result_file = local_path(a10_handoff.producer_result_ref)
    a10_result_bytes = read_local(a10_result_file, limit=4 * 1024 * 1024)
    _need(
        bytes_digest(a10_result_bytes) == a10_handoff.producer_result_sha256 == a10_receipt.spec.source_sha256,
        "A10_RESULT_DIGEST_MISMATCH",
    )
    creative_dir = local_path(prod_dir / "creative")
    creative_store = CreativeStore(creative_dir)
    accepted_brief_digest = a10_receipt.output_sha256
    accepted_brief_path = local_path(creative_store.root / "briefs" / f"{accepted_brief_digest}.json")
    _need(a10_receipt.artifact_ref == str(accepted_brief_path), "A10_BRIEF_ARTIFACT_REF_MISMATCH")
    accepted_brief_bytes = read_local(accepted_brief_path, limit=MAX_BYTES)
    _need(bytes_digest(accepted_brief_bytes) == accepted_brief_digest, "A10_BRIEF_BYTES_MISMATCH")
    accepted_brief = creative_store.load_brief(accepted_brief_digest)
    _need(
        brief_digest(accepted_brief) == accepted_brief_digest and accepted_brief == a10_result.get("brief"),
        "A10_BRIEF_DIGEST_MISMATCH",
    )

    # 2) A03 R2 creative cycle -> A03 R3 production package -> A04 handoff
    a03_evidence_type = (
        a10_receipt.provenance.evidence_type
        if a10_receipt.provenance.evidence_type in ("SYNTHETIC_FIXTURE", "UNKNOWN")
        else "UNKNOWN"
    )
    provenance = CreativeJobProvenance(
        actor_ref="ai_commerce.production_runtime.attended_worker:run_local_production_journey",
        source_ref=a10_receipt.artifact_ref,
        source_sha256=accepted_brief_digest,
        evidence_type=a03_evidence_type,
    )
    cycle_job = A03CreativeCycleJob.create(
        accepted_brief,
        journey_id=a03_grant.journey_id,
        cycle_id=a03_grant.cycle_id,
        job_id=a03_grant.job_id,
        attempt=attempt,
        correlation_id=correlation_id,
        provenance=provenance,
        configuration=configuration,
        purpose="PRODUCTION",
    )
    sidecars = CreativeSidecarStore(creative_store)
    cycle_result = run_creative_cycle(
        cycle_job,
        sidecars,
        reasoner,
        authorization=a03_authorization,
    )
    if (
        cycle_result.status != "CREATIVE_COMPLETE"
        or cycle_result.output is None
        or cycle_result.decision is None
    ):
        return _result(
            stage="A03_CYCLE",
            status=cycle_result.status,
            reason=cycle_result.failure or cycle_result.status,
            a10_result=a10_result,
            a10_dispatch=a10_dispatch,
            a03_brief_digest=accepted_brief_digest,
            a03_cycle_result=cycle_result,
        )
    _need(
        cycle_result.output.source_brief_digest == accepted_brief_digest,
        "A03_CYCLE_BRIEF_LINEAGE_MISMATCH",
    )

    prod_job = A03CreativeProductionJob.from_cycle(
        cycle_result,
        journey_id=a03_grant.journey_id,
        cycle_id=a03_grant.cycle_id,
        job_id=a03_grant.job_id,
        attempt=attempt,
        correlation_id=correlation_id,
        provenance=provenance,
        configuration=configuration,
        purpose="PRODUCTION",
    )
    a03_owner = ProductionPipelineOrchestrator(
        state_dir=prod_dir,
        source_sha=source_sha,
        local_authorization=a03_grant,
    )
    production_result = run_creative_production(
        prod_job,
        sidecars,
        reasoner,
        authorization=a03_authorization,
        production=a03_owner,
    )
    a03_dispatch = a03_owner.last_result
    if production_result.status != "CREATIVE_COMPLETE" or production_result.package is None:
        return _result(
            stage="A03_PRODUCTION",
            status=production_result.status,
            reason=production_result.failure or production_result.status,
            a10_result=a10_result,
            a10_dispatch=a10_dispatch,
            a03_brief_digest=accepted_brief_digest,
            a03_cycle_result=cycle_result,
            a03_production_result=production_result,
            a03_dispatch=a03_dispatch,
        )
    _need(
        production_result.package.source_brief_digest == accepted_brief_digest,
        "A03_PRODUCTION_BRIEF_LINEAGE_MISMATCH",
    )

    a04_ok = (
        a03_dispatch is not None
        and a03_dispatch.status == "SUCCESS"
        and a03_dispatch.event is not None
        and a03_dispatch.event.receipt is not None
        and a03_dispatch.event.receipt.outcome == "SUCCESS"
        and a03_dispatch.event.receipt.consumer_executed is True
        and type(a03_dispatch.receiver_receipt) is A04CreativeHandoffReceipt
        and a03_dispatch.receiver_receipt.status == "SOURCE_HANDOFF_VERIFIED"
        and a03_dispatch.receiver_receipt.media_execution == "NOT_ATTEMPTED"
    )
    if not a04_ok:
        return _result(
            stage="A03_TO_A04",
            status=a03_dispatch.status if a03_dispatch is not None else "UNKNOWN",
            reason=(
                a03_dispatch.reason
                if a03_dispatch is not None and a03_dispatch.reason
                else "A04_HANDOFF_NOT_SUCCESS"
            ),
            a10_result=a10_result,
            a10_dispatch=a10_dispatch,
            a03_brief_digest=accepted_brief_digest,
            a03_cycle_result=cycle_result,
            a03_production_result=production_result,
            a03_dispatch=a03_dispatch,
            a04_receipt=a03_dispatch.receiver_receipt if a03_dispatch is not None else None,
        )

    a04_receipt = a03_dispatch.receiver_receipt
    a04_receipt_ref = a03_dispatch.event.receipt.artifact_ref
    a03_result_path = local_path(sidecars.production_result_path(production_result.digest))
    package_path = local_path(
        sidecars.production_package_path(
            production_result.package.package_id,
            production_result.package.revision,
        )
    )
    _need(
        a04_receipt.source_sha == source_sha
        and a04_receipt.journey_id == a03_grant.journey_id
        and a04_receipt.cycle_id == a03_grant.cycle_id
        and a04_receipt.job_id == a03_grant.job_id
        and a04_receipt.attempt == attempt
        and a04_receipt.source_brief_digest == accepted_brief_digest
        and a04_receipt.a03_result_digest == production_result.digest
        and a04_receipt.package_id == production_result.package.package_id
        and a04_receipt.revision == production_result.package.revision
        and a04_receipt.package_digest == production_result.package.digest
        and local_path(a04_receipt.a03_result_ref) == a03_result_path
        and local_path(a04_receipt.package_ref) == package_path,
        "A04_RECEIPT_LINEAGE_MISMATCH",
    )

    # 3) Honest A04 preparation stop when optional local media inputs are absent,
    #    otherwise bounded A04 -> PULSE local/offline handoff to WAIT_BRAIN.
    if not pulse_requested:
        return _result(
            stage="A04_PREPARED",
            status="SOURCE_HANDOFF_VERIFIED",
            reason="WAITING_FOR_LOCAL_MEDIA_INPUTS",
            media_execution="NOT_ATTEMPTED",
            pulse_status="NOT_ATTEMPTED",
            a10_result=a10_result,
            a10_dispatch=a10_dispatch,
            a03_brief_digest=accepted_brief_digest,
            a03_cycle_result=cycle_result,
            a03_production_result=production_result,
            a03_dispatch=a03_dispatch,
            a04_receipt=a04_receipt,
            a04_receipt_ref=a04_receipt_ref,
        )

    pulse_owner = ProductionPipelineOrchestrator(
        state_dir=prod_dir,
        source_sha=source_sha,
        local_authorization=pulse_grant,
    )
    pulse_dispatch = pulse_owner.complete_a04_pulse(
        a04_receipt_ref=a04_receipt_ref,
        directive_ref=directive_ref,
        assets=tuple(assets),
        asset_root=asset_root,
        rights=() if rights is None else tuple(rights),
        package_ref=package_path,
        a03_result_ref=a03_result_path,
        cta_mode=cta_mode,
        cta_text=cta_text,
    )
    pulse_key = (
        pulse_dispatch.completed.spec.idempotency_key
        if pulse_dispatch.completed is not None
        else None
    )
    pulse_receipt = pulse_dispatch.receiver_receipt
    pulse_receipt_ref = (
        pulse_dispatch.event.receipt.artifact_ref
        if pulse_dispatch.event is not None and pulse_dispatch.event.receipt is not None
        else None
    )
    pulse_ok = (
        pulse_dispatch.status == "SUCCESS"
        and pulse_dispatch.event is not None
        and pulse_dispatch.event.receipt is not None
        and pulse_dispatch.event.receipt.outcome == "SUCCESS"
        and pulse_dispatch.event.receipt.consumer_executed is True
        and type(pulse_receipt) is dict
        and pulse_receipt.get("schema_version") == "A04PulseReceiverReceipt.v1"
        and pulse_receipt.get("state") == "WAIT_BRAIN"
        and pulse_receipt.get("brain_decision") is None
    )
    if not pulse_ok:
        return _result(
            stage="A04_TO_PULSE",
            status=pulse_dispatch.status,
            reason=pulse_dispatch.reason or "PULSE_HANDOFF_NOT_WAIT_BRAIN",
            wait_brain=False,
            media_execution="UNKNOWN" if pulse_dispatch.status == "UNKNOWN" else "NOT_ATTEMPTED",
            pulse_status=pulse_dispatch.status,
            a10_result=a10_result,
            a10_dispatch=a10_dispatch,
            a03_brief_digest=accepted_brief_digest,
            a03_cycle_result=cycle_result,
            a03_production_result=production_result,
            a03_dispatch=a03_dispatch,
            a04_receipt=a04_receipt,
            a04_receipt_ref=a04_receipt_ref,
            pulse_dispatch=pulse_dispatch,
            pulse_receipt=pulse_receipt,
            pulse_receipt_ref=pulse_receipt_ref,
            pulse_key=pulse_key,
        )

    common_result_kwargs = {
        "a10_result": a10_result,
        "a10_dispatch": a10_dispatch,
        "a03_brief_digest": accepted_brief_digest,
        "a03_cycle_result": cycle_result,
        "a03_production_result": production_result,
        "a03_dispatch": a03_dispatch,
        "a04_receipt": a04_receipt,
        "a04_receipt_ref": a04_receipt_ref,
        "pulse_dispatch": pulse_dispatch,
        "pulse_receipt": pulse_receipt,
        "pulse_receipt_ref": pulse_receipt_ref,
        "pulse_key": pulse_key,
    }
    brain_state = pulse_owner.inspect_pulse_brain_decision(pulse_key)
    if brain_state.status == "NO_DECISION":
        return _result(
            stage="WAIT_BRAIN",
            status="WAIT_BRAIN",
            reason="WAIT_BRAIN",
            wait_brain=True,
            media_execution="LOCAL_OFFLINE_RENDERED",
            pulse_status="WAIT_BRAIN",
            **common_result_kwargs,
        )
    if brain_state.accepted is True:
        _need(
            brain_state.state == "READY_FOR_HUMAN_RELEASE"
            and brain_state.publish_authorized is False
            and brain_state.spend_authorized is False,
            "OFFLINE_AUTHORITY_VIOLATION",
        )
        return _result(
            stage="READY_FOR_HUMAN_RELEASE",
            status="READY_FOR_HUMAN_RELEASE",
            reason="DIRECTIVE_APPROVED_LOCAL_ONLY",
            wait_brain=False,
            media_execution="LOCAL_OFFLINE_RENDERED",
            pulse_status="READY_FOR_HUMAN_RELEASE",
            brain_decision=brain_state,
            **common_result_kwargs,
        )
    if brain_state.status == "BRAIN_HELD":
        return _result(
            stage="BRAIN_HOLD",
            status="HOLD",
            reason="BRAIN_DECISION_HOLD",
            wait_brain=False,
            media_execution="LOCAL_OFFLINE_RENDERED",
            pulse_status="HOLD",
            brain_decision=brain_state,
            **common_result_kwargs,
        )
    if brain_state.status == "BRAIN_STOPPED":
        return _result(
            stage="BRAIN_STOPPED",
            status="STOPPED",
            reason="BRAIN_DECISION_STOP",
            wait_brain=False,
            media_execution="LOCAL_OFFLINE_RENDERED",
            pulse_status="STOPPED",
            brain_decision=brain_state,
            **common_result_kwargs,
        )
    if brain_state.status == "BRAIN_REVISION_REQUESTED":
        route = dict(brain_state.revision_route) if type(brain_state.revision_route) is dict else {}
        rev_valid = False
        rev_job_id = None
        rev_attempt = None
        rev_corr = None
        rev_config = None
        rev_auth = None
        rev_reasoner = None
        rev_a03_grant = None
        if type(revision_inputs) is dict:
            rev_job_id = revision_inputs.get("job_id", a03_grant.job_id)
            rev_attempt = revision_inputs.get("attempt")
            rev_corr = revision_inputs.get("correlation_id")
            rev_config = revision_inputs.get("configuration")
            rev_auth = revision_inputs.get("authorization")
            rev_reasoner = revision_inputs.get("reasoner")
            rev_a03_grant = revision_inputs.get("a03_grant")
            grant_ok = (
                rev_a03_grant is None
                or (
                    type(rev_a03_grant) is LocalAuthorization
                    and rev_a03_grant.route_id == "a03-to-a04"
                    and rev_a03_grant.source_sha == source_sha
                    and rev_a03_grant.journey_id == a03_grant.journey_id
                    and rev_a03_grant.cycle_id == a03_grant.cycle_id
                    and rev_a03_grant.job_id == rev_job_id
                )
            )
            rev_valid = (
                type(rev_job_id) is str and 0 < len(rev_job_id) <= 512 and rev_job_id == rev_job_id.strip()
                and not any(ord(c) < 32 for c in rev_job_id)
                and type(rev_attempt) is int and rev_attempt >= 1
                and (rev_job_id, rev_attempt) != (a03_grant.job_id, attempt)
                and type(rev_corr) is str and 0 < len(rev_corr) <= 512 and rev_corr == rev_corr.strip()
                and not any(ord(c) < 32 for c in rev_corr)
                and rev_corr != correlation_id
                and type(rev_config) is ModelConfiguration
                and type(rev_auth) is InvocationAuthorization
                and type(rev_reasoner) is LiveCreativeReasoner
                and type(brain_state.rationale) is str and len(brain_state.rationale.strip()) > 0
                and grant_ok
            )
        if not rev_valid:
            return _result(
                stage="BRAIN_REVISE",
                status="REVISION_INPUT_REQUIRED",
                reason="REVISION_INPUT_REQUIRED",
                wait_brain=False,
                media_execution="LOCAL_OFFLINE_RENDERED",
                pulse_status="HOLD",
                brain_decision=brain_state,
                revision_route=route,
                revision_result=None,
                **common_result_kwargs,
            )
        rev_provenance = CreativeJobProvenance(
            actor_ref="ai_commerce.production_runtime.attended_worker:run_local_production_journey",
            source_ref=brain_state.accepted_receipt_ref,
            source_sha256=brain_state.decision_sha256,
            evidence_type=a03_evidence_type,
        )
        rev_job = A03CreativeProductionJob.from_cycle(
            cycle_result,
            parent_package=production_result.package,
            edit_reason=brain_state.rationale,
            journey_id=a03_grant.journey_id,
            cycle_id=a03_grant.cycle_id,
            job_id=rev_job_id,
            attempt=rev_attempt,
            correlation_id=rev_corr,
            provenance=rev_provenance,
            configuration=rev_config,
            purpose="PRODUCTION",
        )
        rev_owner = (
            ProductionPipelineOrchestrator(
                state_dir=prod_dir,
                source_sha=source_sha,
                local_authorization=rev_a03_grant,
            )
            if rev_a03_grant is not None else None
        )
        rev_result = run_creative_production(
            rev_job,
            sidecars,
            rev_reasoner,
            authorization=rev_auth,
            production=rev_owner,
        )
        if rev_result.status == "CREATIVE_COMPLETE" and rev_result.package is not None:
            _need(
                rev_result.package.parent is not None
                and rev_result.package.parent.digest == production_result.package.digest
                and rev_result.package.revision == production_result.package.revision + 1,
                "A03_REVISION_LINEAGE_MISMATCH",
            )
            routed = {
                **route,
                "status": "REVISION_PRODUCED",
                "new_package_id": rev_result.package.package_id,
                "new_package_revision": rev_result.package.revision,
                "new_package_digest": rev_result.package.digest,
                "new_a03_result_digest": rev_result.digest,
            }
            return _result(
                stage="BRAIN_REVISE",
                status="REVISION_PRODUCED",
                reason="A03_REVISION_PRODUCED",
                wait_brain=False,
                media_execution="LOCAL_OFFLINE_RENDERED",
                pulse_status="HOLD",
                brain_decision=brain_state,
                revision_route=routed,
                revision_result=rev_result,
                **common_result_kwargs,
            )
        return _result(
            stage="BRAIN_REVISE",
            status=rev_result.status,
            reason=rev_result.failure or rev_result.status,
            wait_brain=False,
            media_execution="LOCAL_OFFLINE_RENDERED",
            pulse_status="HOLD",
            brain_decision=brain_state,
            revision_route={**route, "status": rev_result.status},
            revision_result=rev_result,
            **common_result_kwargs,
        )
    return _result(
        stage="BRAIN_HOLD",
        status="UNKNOWN" if brain_state.state == "UNKNOWN_EFFECT" else "HOLD",
        reason=brain_state.reason,
        wait_brain=False,
        media_execution="LOCAL_OFFLINE_RENDERED",
        pulse_status=brain_state.state,
        brain_decision=brain_state,
        **common_result_kwargs,
    )
