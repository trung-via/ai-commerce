"""P0 detached validation and bounded, durable SOURCE_ONLY A10 -> A03 and A03 -> A04 dispatch.

P1/R4 use a caller-owned SQLite outbox, not a scheduler or provider. An invocation
reservation without a durable receiver witness is never replayed, even after
lease expiry. P0 wire receipts still require independent trusted receipt pins.
"""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import TYPE_CHECKING, Literal

from ai_commerce.a04_pulse_handoff.handoff import (
    A04PulseHandoffPacket,
    A04PulseReceiverAuthorization,
    build_a04_pulse_handoff_packet,
    parse_a04_pulse_handoff_packet,
    validate_a04_pulse_receiver_intake,
)
from ai_commerce.creative.briefs import brief_digest, intake_brief
from ai_commerce.creative import briefs as creative_briefs, verified_reasoning_receipt
from ai_commerce.creative._validation import read_json as read_strict_json
from ai_commerce.creative.sidecars import CreativeSidecarStore
from ai_commerce.creative.store import CreativeStore
from ai_commerce.creative.v2 import A03CreativeProductionPackage, A03CreativeProductionResult
from ai_commerce.contracts.schema import validate_record
from ai_commerce.core.provenance import canonical_bytes as artifact_bytes
from ai_commerce.media import generation as media_generation
from ai_commerce.opportunity.bridge.briefs import selected_opportunity_to_brief, validate_bridge
from ai_commerce.opportunity.bridge.schemas import MAX_A03_BRIEF_BYTES
from ai_commerce.opportunity.core.models import (
    RESEARCH_CHOICE_POLICY,
    RESEARCH_REQUIRED_EFFECTS,
    RESEARCH_RESULT_MAX_BYTES,
    OpportunityError,
    make_a10_research_receipt,
    direct_research_binding,
    research_receipt_binding,
    research_acceptance_time,
    research_instant,
    validate_a10_research_receipt,
    validate_research_request,
    validate_research_result_bytes,
)
from ai_commerce.opportunity.signals.files import local_path, read_local
from ai_commerce.opportunity.signals.files import ledger_path
from ai_commerce.production_runtime import attended_worker, receipt as runtime_receipt
from ai_commerce.production_runtime.contracts import (
    ContractError,
    draft_authorization as pulse_draft_authorization,
    parse_contract as parse_pulse_contract,
    seal_contract as seal_pulse_contract,
)
from ai_commerce.production_runtime.state_machine import (
    AuthorityKind,
    AuthorityReceipt,
    Event as PulseEvent,
    EventKind as PulseEventKind,
    LOCAL_WAKEHUB_CORRELATED_VERIFIER_REF,
    State as PulseState,
    TransitionError,
    VerificationContext,
    transition as pulse_transition,
)
from ai_commerce.remote.cdp_doorbell import (
    ProjectAssistantObservation,
    parse_pulse_assistant_response,
)

from .contracts import (
    A03PackageHandoff, A04PulseHandoff, BrainDecisionIntakeResult, CONSUMER_ROUTES,
    LocalAuthorization, LocalBrainDecisionInput, LocalHandoff, OrchestrationError,
    ProductionStageCompleted, ProductionStageDispatched, ProductionStageReceipt,
    Provenance, RouteAuthorization, StageSpec, _CANONICAL_CHAT_URL_RE, _text,
    bytes_digest, canonical_bytes, digest, require, validate_local_correlation,
)

_DIRECT_RESEARCH_REGISTERED = "A10DirectResearchRequestRegistered.v1"
_DIRECT_RESEARCH_ACCEPTED = "A10DirectResearchResultAccepted.v1"
_OWNER_ASSUMPTION = "A10OwnerAssumptionSelected.v1"
_DIRECT_OWNER_ASSUMPTION = "A10DirectOwnerAssumptionSelected.v1"
_DIRECT_OWNER_ASSUMPTION_ACTOR = "ai_commerce.production_orchestration.orchestrator:select_direct_owner_assumption"
_OWNER_ASSUMPTION_STAGE = "A10.OWNER_ASSUMPTION"
_OWNER_ASSUMPTION_ACTOR = "ai_commerce.hostops_v3.personal:_publish_project_issue_config"
_ASSUMPTION_REAL_JOB = "a10_a03_e2e_real_01"


def _owner_assumption_body(*, registration, approval_sha256, native_run_sha256, reservation_id, product):
    """No effect or authority: validate a record already authorized by the protected caller."""
    require(type(registration) is dict and registration["job_id"] == _ASSUMPTION_REAL_JOB
            and registration["request"]["locale"] == "vi-VN"
            and registration["request"]["lookback_days"] == 30,
            "A10_OWNER_ASSUMPTION_SCOPE")
    require(all(type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None
                for value in (approval_sha256, native_run_sha256, reservation_id)),
            "A10_OWNER_ASSUMPTION_BINDING")
    # The current one-product Human decision is closed. No arbitrary prompt,
    # factual claim or additional product comes from the effect payload.
    require(product == "fold-flat-laundry-rack" and type(product) is str, "A10_OWNER_ASSUMPTION_PRODUCT")
    identity = {key: registration[key] for key in
                ("request_sha256", "journey_id", "cycle_id", "job_id", "source_sha", "authorization_ref")}
    brief = {
        "brief_id": "brief:owner-assumption:" + identity["request_sha256"],
        "objective": "Explore an organic affiliate creative concept in Vietnam (vi-VN) for a fold-flat laundry rack for small flats.",
        "prompt": ("Human-authorized single product hypothesis, unverified. Demonstrate a small-flat laundry use case; "
                   "do not invent demand, price, dimensions, capacity, durability, review, rights or brand facts. "
                   "Stop before A04, media generation, publication or affiliate placement."),
        "audience": "Nguoi o can ho nho",
        "product_ref": None, "source_refs": [],
        "selection_provenance": "OWNER_ASSUMPTION", "factual_status": "UNVERIFIED",
    }
    require(intake_brief(brief) == brief, "A10_OWNER_ASSUMPTION_BRIEF")
    return {
        **identity, "schema_version": _OWNER_ASSUMPTION,
        "approval_sha256": approval_sha256, "native_run_sha256": native_run_sha256,
        "original_reservation_id": reservation_id, "product": product,
        "selection_provenance": "OWNER_ASSUMPTION", "factual_status": "UNVERIFIED",
        "brief": brief, "brief_sha256": digest(brief),
    }



def _direct_owner_assumption_body(registration, *, product, legacy_readback=False,
                                  owner_editorial=None, product_advisory=None):
    """A new local-only provisional intake, not a research result or native Run."""
    require(registration["schema_version"] == _DIRECT_RESEARCH_REGISTERED
            and registration["job_id"] != _ASSUMPTION_REAL_JOB
            and registration["request"]["locale"] == "vi-VN"
            and registration["request"]["market"] == "VN"
            and type(product) is str, "A10_DIRECT_ASSUMPTION_SCOPE")
    # A named creative-only product must be pinned in the immutable request,
    # not chosen after registration. Preserve historical cable-clip receipts
    # byte-for-byte; an explicit named topic cannot fall through to that path.
    topic = registration["request"]["topic"]
    named = isinstance(topic, str) and topic.startswith("owner-assumption:")
    matches = named and topic == "owner-assumption:" + product
    legacy = product == "generic-cable-clip"
    require((matches and bool(product) and product == product.strip() and product.isprintable())
            or (legacy and (not named or legacy_readback)), "A10_DIRECT_ASSUMPTION_SCOPE")
    identity = {key: registration[key] for key in
                ("request_sha256", "journey_id", "cycle_id", "job_id", "source_sha", "authorization_ref")}
    brief = {
        "brief_id": "brief:owner-assumption:" + identity["request_sha256"],
        "objective": "Explore a provisional Vietnamese creative demonstration of generic cable clips.",
        "prompt": ("Human-authorized product hypothesis only. Show a hypothetical desk cable organization use case; "
                   "no SKU, price, dimensions, adhesion, performance, demand, rights, or commercial claims. "
                   "No media generation, publication or affiliate placement from this request."),
        "audience": "Nguoi muon sap xep day cap tren ban lam viec",
        "product_ref": None, "source_refs": [],
        "selection_provenance": "OWNER_ASSUMPTION", "factual_status": "UNVERIFIED",
    }
    if not legacy:
        brief.update(
            objective=f"Prepare an internal Vietnamese creative preview of {product}.",
            prompt=(f"Human-authorized provisional creative subject: {product}. "
                    "Use existing, separately sourced assets only. Distinguish real photographs "
                    "from AI illustration; verify any factual statement independently. "
                    "No market SELECT, exact retail SKU, performance, demand, rights or commercial claim. "
                    "No generation, publication or affiliate placement from this request."),
            audience="Vietnamese viewers evaluating product design",
        )
    if owner_editorial is not None:
        brief["owner_editorial"] = creative_briefs.owner_editorial_metadata(owner_editorial)
    if product_advisory is not None:
        brief["product_advisory"] = product_advisory
    require(intake_brief(brief) == brief, "A10_OWNER_ASSUMPTION_BRIEF")
    return {**identity, "schema_version": _DIRECT_OWNER_ASSUMPTION, "product": product,
            "selection_provenance": "OWNER_ASSUMPTION", "factual_status": "UNVERIFIED",
            "brief": brief, "brief_sha256": digest(brief)}



if TYPE_CHECKING:
    from .a03_brain_request import A03CreativeBrainRequest


@dataclass(frozen=True, kw_only=True)
class PulseWaitBrainCandidate:
    """Verified committed local W2 WAIT_BRAIN stage discovered from production.sqlite."""
    pulse_key: str
    journey_id: str
    cycle_id: str
    job_id: str
    attempt: int
    source_sha: str
    logical_identity: str
    directive_version: int
    directive_sha256: str
    directive_freeform: str
    request_sha256: str
    request_raw: bytes
    request_data: dict
    decision_state: BrainDecisionIntakeResult
    grant: LocalAuthorization


@dataclass(frozen=True, kw_only=True)
class A10ResearchCandidate:
    """Verified committed A10 M00 research request discovered from production.sqlite."""
    request_sha256: str
    journey_id: str
    cycle_id: str
    job_id: str
    source_sha: str
    authorization_ref: str
    a10_state_dir: str
    authorized_effects: tuple[str, ...]
    request: dict
    grant: LocalAuthorization
    accepted_receipt: dict | None = None


@dataclass(frozen=True, kw_only=True)
class DispatchResult:
    status: Literal["NOT_DISPATCHED", "RECEIPT_RECORDED", "PENDING", "RUNNING",
                    "SUCCESS", "FAILED", "UNKNOWN", "RETRY_SAFE"]
    accepted_consumer: str | None = None
    event: ProductionStageDispatched | None = None
    completed: ProductionStageCompleted | None = None
    reason: str | None = None
    receiver_receipt: object | None = None


class ProductionPipelineOrchestrator:
    """P0 bookkeeping plus an explicitly granted P1 local function adapter.

    ``authorized_specs`` is an independent, trusted caller input containing
    (authorization_ref, exact StageSpec SHA-256) pairs. A wire authorization
    label alone grants nothing, including permission to execute a consumer.
    ``verified_receipts`` contains (consumer_id, receipt SHA-256) pairs from an
    independently authenticated receipt source. P0 supplies no such verifier;
    an untrusted wire receipt can never grant its own acknowledgement.

    P1: supply ``state_dir``, the caller's checkout ``source_sha`` and a scoped
    ``LocalAuthorization``; pass this owner as ``production=`` to A10's existing
    ``run_automation`` callable. Read ``last_result`` for downstream outcome, or
    recreate the owner with the current grant and call ``resume_local``. Producer
    state and this journal must be trusted local directories; hashes alone do
    not authenticate an attacker-writable filesystem. No grants are recovered
    from disk: every delivery/reconciliation requires current caller authority.
    """

    def __init__(self, *, authorized_specs: Iterable[tuple[str, str]] = (),
                 verified_receipts: Iterable[tuple[str, str]] = (),
                 state_dir: str | Path | None = None, source_sha: str | None = None,
                 local_authorization: LocalAuthorization | None = None,
                 max_attempts: int = 2, lease_seconds: int = 60,
                 _read_deadline: float | None = None) -> None:
        pins = tuple(authorized_specs)
        require(all(type(pin) is tuple and len(pin) == 2
                    and all(type(part) is str for part in pin) for pin in pins), "AUTHORIZATION_PINS")
        self._authorized_specs = frozenset(pins)
        receipts = tuple(verified_receipts)
        require(all(type(pin) is tuple and len(pin) == 2
                    and all(type(part) is str for part in pin) for pin in receipts), "RECEIPT_PINS")
        self._verified_receipts = frozenset(receipts)
        self._completed: dict[str, ProductionStageCompleted] = {}
        self._receipts: dict[str, ProductionStageDispatched] = {}
        self._receipt_refs: dict[str, str] = {}
        self._execution_refs: dict[str, str] = {}
        require(local_authorization is None or type(local_authorization) is LocalAuthorization,
                "LOCAL_AUTHORIZATION_REQUIRED")
        require(type(max_attempts) is int and 1 <= max_attempts <= 3, "RETRY_BOUND")
        require(type(lease_seconds) is int and 1 <= lease_seconds <= 300, "LEASE_BOUND")
        self._local_authorization = local_authorization
        self._source_sha = source_sha
        self._state_dir = local_path(state_dir) if state_dir is not None else None
        self._max_attempts = max_attempts
        self._lease_seconds = lease_seconds
        self._read_deadline = _read_deadline
        self.last_result: DispatchResult | None = None

    def record_completed(self, completed: ProductionStageCompleted, *, source_bytes: bytes,
                         input_value: dict, output: dict) -> DispatchResult:
        """Check bytes and real consumer contract compatibility; never dispatch."""
        require(type(completed) is ProductionStageCompleted, "COMPLETED_REQUIRED")
        # Revalidate detached wire data at the public boundary.
        completed = ProductionStageCompleted.from_dict(completed.to_dict())
        spec = completed.spec
        require((spec.authorization.authorization_ref, spec.sha256) in self._authorized_specs,
                "ROUTE_NOT_AUTHORIZED")
        require(bytes_digest(source_bytes) == spec.source_sha256, "SOURCE_HASH_MISMATCH")
        if spec.route_id == "a04-media-preparation":
            require(type(input_value) is dict and bytes_digest(artifact_bytes(input_value)) == spec.input_sha256,
                    "INPUT_HASH_MISMATCH")
            require(type(output) is dict and bytes_digest(artifact_bytes(output)) == spec.output_sha256,
                    "OUTPUT_HASH_MISMATCH")
            try:
                pkg = A03CreativeProductionPackage.from_dict(output)
                require(pkg.digest == spec.output_sha256, "OUTPUT_HASH_MISMATCH")
                prod_res = A03CreativeProductionResult.from_dict(input_value)
                require(prod_res.status == "CREATIVE_COMPLETE" and prod_res.package is not None
                        and prod_res.package.package_id == pkg.package_id
                        and prod_res.package.brief_id == pkg.brief_id
                        and prod_res.package.source_brief_digest == pkg.source_brief_digest
                        and prod_res.package.selected_concept == pkg.selected_concept
                        and prod_res.package.lineage == pkg.lineage, "A04_INPUT_BINDING")
            except OrchestrationError:
                raise
            except (ValueError, TypeError, KeyError):
                raise OrchestrationError("CONSUMER_CONTRACT_INVALID") from None
        elif spec.route_id == "a04-to-pulse-offline":
            require(type(input_value) is dict and bytes_digest(artifact_bytes(input_value)) == spec.input_sha256,
                    "INPUT_HASH_MISMATCH")
            try:
                pkt = A04PulseHandoffPacket.from_dict(output)
                require(bytes_digest(pkt.to_canonical_bytes()) == spec.output_sha256, "OUTPUT_HASH_MISMATCH")
                a04_rec = media_generation.A04CreativeHandoffReceipt.from_dict(input_value)
                require(
                    a04_rec.receipt_id == pkt.a04_receipt_id
                    and a04_rec.digest == pkt.a04_receipt_digest == spec.source_sha256
                    and a04_rec.journey_id == pkt.journey_id
                    and a04_rec.cycle_id == pkt.cycle_id
                    and a04_rec.job_id == pkt.job_id
                    and a04_rec.attempt == pkt.attempt
                    and a04_rec.source_sha == pkt.source_sha,
                    "A04_PULSE_INPUT_BINDING",
                )
            except OrchestrationError:
                raise
            except (ValueError, TypeError, KeyError):
                raise OrchestrationError("CONSUMER_CONTRACT_INVALID") from None
        else:
            require(type(input_value) is dict and digest(input_value) == spec.input_sha256, "INPUT_HASH_MISMATCH")
            require(type(output) is dict and digest(output) == spec.output_sha256, "OUTPUT_HASH_MISMATCH")
            # A03 validation returns a detached ContentBrief. This compatibility
            # check is not an execution receipt for either registered consumer.
            try:
                brief = intake_brief(output)
                require(brief_digest(brief) == spec.output_sha256, "OUTPUT_HASH_MISMATCH")
                if spec.route_id == "a10-m05-content-brief":
                    bridge = validate_bridge(brief.get("opportunity_bridge"))
                    require(bridge["mode"] == "OPPORTUNITY" and bridge["proposal"] == input_value,
                            "M05_INPUT_BINDING")
                else:
                    require(intake_brief(input_value) == brief, "A03_INPUT_BINDING")
            except OrchestrationError:
                raise
            except (ValueError, TypeError, KeyError):
                raise OrchestrationError("CONSUMER_CONTRACT_INVALID") from None
        key = spec.idempotency_key
        previous = self._completed.get(key)
        require(previous is None or previous == completed, "IDEMPOTENCY_CONFLICT")
        self._completed[key] = completed
        return self.dispatch(key)

    def dispatch(self, idempotency_key: str) -> DispatchResult:
        """Report receipt state. This method has no execution capability."""
        require(type(idempotency_key) is str and idempotency_key in self._completed, "COMPLETED_NOT_FOUND")
        event = self._receipts.get(idempotency_key)
        if event is None:
            return DispatchResult(status="NOT_DISPATCHED")
        return DispatchResult(status="RECEIPT_RECORDED", accepted_consumer=event.spec.consumer_id, event=event)

    def record_receipt(self, receipt: ProductionStageReceipt) -> DispatchResult:
        """Observe an actual caller-supplied receipt; never mint one from output."""
        require(type(receipt) is ProductionStageReceipt, "RECEIPT_REQUIRED")
        receipt = ProductionStageReceipt.from_dict(receipt.to_dict())
        spec = receipt.spec
        key = spec.idempotency_key
        completed = self._completed.get(key)
        require(completed is not None, "COMPLETED_NOT_FOUND")
        require(completed.spec == spec and receipt.completed_sha256 == completed.sha256,
                "RECEIPT_COMPLETION_MISMATCH")
        previous = self._receipts.get(key)
        require(previous is None or previous.receipt == receipt, "IDEMPOTENCY_CONFLICT")
        for refs, ref in ((self._receipt_refs, receipt.receipt_ref),
                          (self._execution_refs, receipt.execution_ref)):
            require(ref not in refs or refs[ref] == key, "RECEIPT_REPLAY")
        require((receipt.consumer_id, receipt.sha256) in self._verified_receipts, "RECEIPT_NOT_VERIFIED")
        event = ProductionStageDispatched(spec=spec, completed_sha256=completed.sha256,
                                          receipt=receipt, receipt_sha256=receipt.sha256)
        self._receipts[key] = event
        self._receipt_refs[receipt.receipt_ref] = key
        self._execution_refs[receipt.execution_ref] = key
        return self.dispatch(key)

    def revoke_local_authorization(self) -> None:
        """Revocation also prevents receipt reconciliation and duplicate delivery."""
        self._local_authorization = None

    def _grant(self) -> LocalAuthorization:
        grant = self._local_authorization
        require(type(grant) is LocalAuthorization, "LOCAL_AUTHORIZATION_REQUIRED")
        require(self._source_sha == grant.source_sha, "SOURCE_SHA_MISMATCH")
        require(self._state_dir is not None, "STATE_DIR_REQUIRED")
        return grant

    @contextmanager
    def _database(self):
        require(self._state_dir is not None, "STATE_DIR_REQUIRED")
        path = ledger_path(self._state_dir / "production.sqlite", create=True)
        try:
            db = sqlite3.connect(path, timeout=5)
        except sqlite3.Error:
            raise OrchestrationError("JOURNAL_UNAVAILABLE") from None
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            empty = not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone()
            require(version == 1 or version == 0 and empty, "JOURNAL_SCHEMA_VERSION")
            db.execute("PRAGMA user_version=1")
            db.execute("""CREATE TABLE IF NOT EXISTS outbox (
                key TEXT PRIMARY KEY, slot TEXT UNIQUE NOT NULL, completed TEXT NOT NULL,
                state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                lease_until REAL, witness TEXT, dispatched TEXT, reason TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS journal (
                seq INTEGER PRIMARY KEY, key TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL)""")
            yield db
            db.commit()
        except sqlite3.Error:
            db.rollback()
            raise OrchestrationError("JOURNAL_INVALID") from None
        except OrchestrationError:
            db.rollback()
            raise
        except (ValueError, TypeError, KeyError, RecursionError):
            db.rollback()
            raise OrchestrationError("JOURNAL_RECORD_INVALID") from None
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _check_read_deadline(self):
        if self._read_deadline is not None:
            require(time.monotonic() < self._read_deadline, "JOURNAL_READ_DEADLINE")

    @contextmanager
    def _read_database(self):
        self._check_read_deadline()
        require(self._state_dir is not None, "STATE_DIR_REQUIRED")
        db_file = self._state_dir / "production.sqlite"
        if not db_file.exists():
            raise OrchestrationError("JOURNAL_ABSENT")
        path = ledger_path(db_file, create=False)
        self._check_read_deadline()
        # An absolute diagnostic deadline cannot tolerate per-statement busy
        # waits; ordinary read owners retain the original five-second timeout.
        timeout = 0 if self._read_deadline is not None else 5
        try:
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=timeout)
        except sqlite3.Error:
            raise OrchestrationError("JOURNAL_UNAVAILABLE") from None
        db.row_factory = sqlite3.Row
        try:
            if self._read_deadline is not None:
                db.set_progress_handler(lambda: int(time.monotonic() >= self._read_deadline), 1000)
            self._check_read_deadline()
            version = db.execute("PRAGMA user_version").fetchone()[0]
            require(version == 1, "JOURNAL_SCHEMA_VERSION")
            yield db
            self._check_read_deadline()
        except sqlite3.Error:
            self._check_read_deadline()
            raise OrchestrationError("JOURNAL_INVALID") from None
        except OrchestrationError:
            raise
        except (ValueError, TypeError, KeyError, RecursionError):
            raise OrchestrationError("JOURNAL_RECORD_INVALID") from None
        finally:
            db.close()

    @staticmethod
    def _journal(db, key: str, kind: str, body: dict) -> None:
        db.execute("INSERT INTO journal(key,kind,body) VALUES (?,?,?)",
                   (key, kind, canonical_bytes(body).decode("utf-8")))

    @staticmethod
    def _read_json(path: Path, limit: int = 4 * 1024 * 1024) -> tuple[dict, bytes]:
        raw = read_local(path, limit=limit)
        value = json.loads(raw)
        require(type(value) is dict and raw == artifact_bytes(value) + b"\n", "ARTIFACT_BYTES_INVALID")
        return value, raw

    def _producer(self, result: dict, result_ref: Path, brief_ref: Path) -> tuple[dict, bytes, bytes]:
        """Resolve genuine A10 journal refs, not a detached completion assertion."""
        grant = self._grant()
        require(type(result) is dict and result.get("schema_version") == "A10AutomationResult.v1",
                "PRODUCER_SCHEMA")
        require((result.get("status"), result.get("reason"), result.get("next_step"), result.get("next_state")) ==
                ("COMPLETE", "A03_BRIEF_CREATED", "READY_FOR_A03_DISPATCH", "READY_FOR_A03_DISPATCH"),
                "PRODUCER_NOT_COMPLETE")
        require(result.get("source_sha") == grant.source_sha and result.get("job_id") == grant.job_id,
                "PRODUCER_SOURCE_MISMATCH")
        require(result.get("event_id") == "a10event-" + bytes_digest(artifact_bytes(
            {k: v for k, v in result.items() if k != "event_id"})), "PRODUCER_EVENT_HASH")
        result_ref, brief_ref = local_path(result_ref), local_path(brief_ref)
        require(result_ref.name == result["event_id"] + ".json"
                and result_ref.parent == brief_ref.parent and brief_ref.name == "brief.json"
                and result_ref.parent.name == grant.job_id, "PRODUCER_REFERENCE_MISMATCH")
        saved, source = self._read_json(result_ref)
        require(saved == result, "PRODUCER_RESULT_MISMATCH")
        brief, raw = self._read_json(brief_ref, limit=MAX_A03_BRIEF_BYTES)
        require(result.get("brief_ref") == str(brief_ref)
                and result.get("brief_bytes_sha256") == bytes_digest(raw), "OUTPUT_BYTES_MISMATCH")
        require(result.get("brief") == brief and result.get("brief_sha256") == digest(brief),
                "OUTPUT_HASH_MISMATCH")
        validate_record("ContentBrief", brief)
        binding, _ = self._read_json(result_ref.parent / "job.json")
        require(binding.get("schema_version") == "A10AutomationBinding.v1"
                and binding.get("job_id") == grant.job_id
                and binding.get("manifest_sha256") == result.get("manifest_sha256")
                and binding["manifest"]["source_sha"] == grant.source_sha
                and bytes_digest(artifact_bytes(binding["manifest"])) == result["manifest_sha256"]
                and binding.get("mode") in ("offline", "execute", "brain-research"), "PRODUCER_BINDING_MISMATCH")
        decision, _ = self._read_json(result_ref.parent / "decision.json")
        require(decision == result.get("decision") and decision.get("outcome") == "SELECT"
                and result.get("decision_sha256") == bytes_digest(artifact_bytes(decision)), "PRODUCER_DECISION_MISMATCH")
        if binding.get("mode") == "brain-research":
            job_dir = result_ref.parent
            req_sha = binding.get("request_sha256")
            require(type(req_sha) is str and result.get("research_request_sha256") == req_sha
                    and decision.get("policy") == RESEARCH_CHOICE_POLICY, "PRODUCER_BINDING_MISMATCH")
            committed = self._load_committed_a10_research_pair(req_sha)
            require(committed is not None, "PRODUCER_BINDING_MISMATCH")
            reg_body, acc_body = committed
            require(acc_body is not None
                    and reg_body["job_id"] == grant.job_id
                    and reg_body["journey_id"] == grant.journey_id
                    and reg_body["cycle_id"] == grant.cycle_id
                    and reg_body["source_sha"] == grant.source_sha
                    and reg_body["authorization_ref"] == grant.authorization_ref
                    and local_path(reg_body["a10_state_dir"]) == job_dir.parent
                    and reg_body["request"] == binding.get("request"), "PRODUCER_BINDING_MISMATCH")
            saved_receipt, _ = self._read_json(job_dir / "research_receipt.json", limit=1024 * 1024)
            saved_response = read_local(job_dir / "research_response.json", limit=RESEARCH_RESULT_MAX_BYTES)
            require(self._matches_research_acceptance(saved_receipt, acc_body)
                    and bytes_digest(artifact_bytes(saved_receipt)) == acc_body["receipt_sha256"]
                    and bytes_digest(saved_response) == acc_body["response_bytes_sha256"]
                    and result.get("research_receipt_id") == saved_receipt["receipt_id"]
                    and result.get("research_receipt_sha256") == acc_body["receipt_sha256"],
                    "PRODUCER_BINDING_MISMATCH")
            prov_receipt = decision.get("provenance", {}).get("research_receipt")
            require(type(prov_receipt) is dict and type(prov_receipt.get("candidate_mappings")) is dict,
                    "PRODUCER_DECISION_MISMATCH")
            research_context = {
                "request": reg_body["request"],
                "request_sha256": req_sha,
                "research_receipt": saved_receipt,
                "response_bytes": saved_response,
                "manifest": binding["manifest"],
                "candidate_mappings": prov_receipt["candidate_mappings"],
            }
            if "accepted_at" in saved_receipt:
                from ai_commerce.opportunity.signals import SignalLedger
                research_context["signal_ledger"] = SignalLedger(job_dir / "signals.sqlite")
            decision_context = {"research_context": research_context, "job_dir": job_dir}
        else:
            require(binding["manifest"].get("decision_mode", "autonomous") == "autonomous",
                    "PRODUCER_BINDING_MISMATCH")
            decision_context = {"assessment": result.get("assessment"),
                                "assessment_task": result.get("ai_task")}
        # All eligible lanes use the same writer, not a transport's account of
        # which creative fields it generated. The writer verifies its inputs.
        expected_brief = selected_opportunity_to_brief(
            proposals=result["proposals"], decision=decision, job_id=grant.job_id,
            manifest_sha256=result["manifest_sha256"], source_sha=grant.source_sha, **decision_context)
        require(raw == artifact_bytes(expected_brief) + b"\n", "M05_INPUT_BINDING")
        bridge = validate_bridge(brief.get("opportunity_bridge"))
        automation = brief.get("opportunity_automation", {})
        require(type(automation) is dict, "M05_INPUT_BINDING")
        expected_automation = {"schema_version": "A10AutomationDecisionReceipt.v1", "job_id": grant.job_id,
            "manifest_sha256": result["manifest_sha256"], "source_sha": grant.source_sha, "decision": decision,
            "decision_sha256": result["decision_sha256"], "assessment_receipt_id": decision["assessment_receipt_id"],
            "next_state": "READY_FOR_A03_DISPATCH", "dispatch_status": "NOT_ATTEMPTED"}
        expected_automation = {"receipt_id": "a10briefreceipt-" + bytes_digest(artifact_bytes(expected_automation)),
                               **expected_automation}
        require(bridge["mode"] == "OPPORTUNITY"
                and bridge["proposal_sha256"] == decision["selected_proposal_sha256"]
                and automation.get("decision") == decision
                and automation.get("source_sha") == grant.source_sha
                and automation.get("job_id") == grant.job_id
                and automation == expected_automation, "M05_INPUT_BINDING")
        assessment = result.get("assessment")
        require(assessment is None or type(assessment) is dict and assessment.get("status") == "OK",
                "PROVIDER_NOT_COMPLETE")
        return brief, raw, source

    @staticmethod
    def _read_canonical_json(path: Path, limit: int = 4 * 1024 * 1024) -> tuple[dict, bytes]:
        raw = read_local(path, limit=limit)
        value = read_strict_json(raw.decode("utf-8"))
        require(type(value) is dict and raw == artifact_bytes(value), "ARTIFACT_BYTES_INVALID")
        return value, raw

    @staticmethod
    def _base_slot(grant: LocalAuthorization) -> str:
        return digest({k: v for k, v in grant.to_dict().items() if k != "authorization_ref"})


    def _product_advisory_path(self, sha):
        require(type(sha) is str and re.fullmatch(r"[a-f0-9]{64}", sha) is not None,
                "OWNER_PRODUCT_ADVISORY_PIN")
        store = CreativeSidecarStore(CreativeStore(self._state_dir / "creative"))
        return local_path(store._path("owner-product-advisory", sha))

    def _read_owner_advisory(self, advisory):
        from ai_commerce.product.pack import project_product_advisory
        from ai_commerce.product.schemas import MAX_DOCUMENT_BYTES
        require(type(advisory) is dict, "OWNER_PRODUCT_ADVISORY_INVALID")
        raw = read_local(self._product_advisory_path(advisory.get("pack_sha256")), limit=MAX_DOCUMENT_BYTES)
        require(canonical_bytes(project_product_advisory(raw)) == canonical_bytes(advisory),
                "OWNER_PRODUCT_ADVISORY_MISMATCH")
        return raw

    def _read_owner_assumption(self, db, request_sha256: str, registration: dict) -> dict | None:
        rows = db.execute(
            "SELECT body FROM journal WHERE key=? AND kind=?", (request_sha256, _DIRECT_OWNER_ASSUMPTION if registration["schema_version"] == _DIRECT_RESEARCH_REGISTERED
             else _OWNER_ASSUMPTION),
        ).fetchall()
        if not rows:
            return None
        require(len(rows) == 1, "A10_OWNER_ASSUMPTION_CONFLICT")
        raw = rows[0]["body"]
        body = json.loads(raw)
        require(type(body) is dict and raw == canonical_bytes(body).decode("utf-8"),
                "A10_OWNER_ASSUMPTION_TAMPERED")
        # Historical cable-clip records predate the named-topic convention;
        # preserve their exact old readback without admitting a new mismatch.
        brief = body.get("brief", {})
        if registration["schema_version"] == _DIRECT_RESEARCH_REGISTERED and "product_advisory" in brief:
            self._read_owner_advisory(brief["product_advisory"])
        recomputed = (_direct_owner_assumption_body(registration, product=body.get("product"), legacy_readback=True,
                                                  owner_editorial=brief.get("owner_editorial"),
                                                  product_advisory=brief.get("product_advisory"))
                      if registration["schema_version"] == _DIRECT_RESEARCH_REGISTERED else _owner_assumption_body(
            registration=registration, approval_sha256=body.get("approval_sha256"),
            native_run_sha256=body.get("native_run_sha256"),
            reservation_id=body.get("original_reservation_id"), product=body.get("product"),
        ))
        require(recomputed == body, "A10_OWNER_ASSUMPTION_TAMPERED")
        return body


    def _read_owner_assumption_for_request(self, request_sha256: str) -> dict | None:
        try:
            with self._read_database() as db:
                db.execute("BEGIN")
                reg, _ = self._validate_a10_research_journal_rows(db)
                registered = reg.get(request_sha256)
                if registered is None:
                    return None
                if registered["schema_version"] != _DIRECT_RESEARCH_REGISTERED and self._grant().job_id != _ASSUMPTION_REAL_JOB:
                    return None
                body = self._read_owner_assumption(db, request_sha256, registered)
                if body is not None or self._grant().job_id == _ASSUMPTION_REAL_JOB:
                    require(self._assumption_grant_matches(registered), "A10_OWNER_ASSUMPTION_SCOPE")
                return body
        except OrchestrationError as exc:
            if str(exc) == "JOURNAL_ABSENT":
                return None
            raise

    @staticmethod
    def _read_late_m00_evidence(db, request_sha256: str, reservation_id: str) -> dict | None:
        from base64 import b64decode

        kind = "A10LateResearchObservedOnly.v1"
        rows = db.execute("SELECT body FROM journal WHERE key=? AND kind=?", (request_sha256, kind)).fetchall()
        if not rows:
            return None
        require(len(rows) == 1, "A10_LATE_M00_EVIDENCE_CONFLICT")
        raw = rows[0]["body"]
        body = json.loads(raw)
        require(type(body) is dict and set(body) == {
            "schema_version", "request_sha256", "reservation_id", "correlation", "bytes_b64", "outcome",
            "owner_assumption_sha256",
        } and canonical_bytes(body).decode("utf-8") == raw
            and body["schema_version"] == kind and body["request_sha256"] == request_sha256
            and body["reservation_id"] == reservation_id,
            "A10_LATE_M00_EVIDENCE_TAMPERED")
        correlation = body.get("correlation")
        require(type(body["bytes_b64"]) is str and len(body["bytes_b64"]) <= 4 * ((RESEARCH_RESULT_MAX_BYTES + 2) // 3)
                and type(correlation) is dict
                and set(correlation) == {"document", "turn_ref", "chat_url", "assistant_sha256", "reservation_id"}
                and correlation["reservation_id"] == reservation_id
                and all(type(correlation[key]) is str and 0 < len(correlation[key]) <= 4096 for key in correlation),
                "A10_LATE_M00_EVIDENCE_TAMPERED")
        decoded = b64decode(body["bytes_b64"], validate=True)
        result, checked, sha = validate_research_result_bytes(
            decoded, expected_request_sha256=request_sha256, expected_reservation_id=reservation_id,
        )
        require(decoded == checked and result["outcome"] == body["outcome"]
                and body["correlation"]["assistant_sha256"] == sha
                and body["correlation"]["reservation_id"] == reservation_id,
                "A10_LATE_M00_EVIDENCE_TAMPERED")
        return body

    def inspect_late_m00_observed_only(self, request_sha256: str, *, reservation_id: str) -> bool:
        """Verify forensic evidence independently of normal operational M00 acceptance."""
        with self._read_database() as db:
            db.execute("BEGIN")
            reg, _ = self._validate_a10_research_journal_rows(db)
            registered = reg.get(request_sha256)
            require(registered is not None and self._assumption_grant_matches(registered),
                    "A10_OWNER_ASSUMPTION_SCOPE")
            assumption = self._read_owner_assumption(db, request_sha256, registered)
            if assumption is None:
                return False
            require(assumption["original_reservation_id"] == reservation_id,
                    "A10_OWNER_ASSUMPTION_ORIGINAL_MISMATCH")
            evidence = self._read_late_m00_evidence(db, request_sha256, reservation_id)
            if evidence is None:
                return False
            require(evidence["owner_assumption_sha256"] == digest(assumption),
                    "A10_LATE_M00_EVIDENCE_TAMPERED")
            return True

    def _assumption_completed(self, body: dict) -> ProductionStageCompleted:
        grant = self._grant()
        source_digest = digest(body)
        reference = "production-journal:owner-assumption:" + body["request_sha256"]
        handoff = LocalHandoff(
            journey_id=grant.journey_id, cycle_id=grant.cycle_id, job_id=grant.job_id,
            source_sha=grant.source_sha, producer_event_id=source_digest,
            producer_result_ref=reference, producer_result_sha256=source_digest,
            brief_ref=reference + ":brief", brief_bytes_sha256=body["brief_sha256"],
        )
        consumer, path = CONSUMER_ROUTES["a03-creative-brief"]
        spec = StageSpec(
            stage_id=_OWNER_ASSUMPTION_STAGE, route_id="a03-creative-brief",
            consumer_id=consumer, consumer_path=path, source_sha256=source_digest,
            input_sha256=digest({"producer_event_id": source_digest, "result_sha256": source_digest}),
            output_sha256=body["brief_sha256"],
            idempotency_key=digest({"handoff": handoff.to_dict(), "consumer": consumer, "output": body["brief_sha256"]}),
            local_handoff=handoff, provenance=Provenance(
                actor_ref=(_DIRECT_OWNER_ASSUMPTION_ACTOR if body["schema_version"] == _DIRECT_OWNER_ASSUMPTION
                           else _OWNER_ASSUMPTION_ACTOR), source_ref=reference,
                source_sha256=source_digest, evidence_type="HUMAN_SUPPLIED",
            ),
            authorization=RouteAuthorization(
                route_id="a03-creative-brief", consumer_id=consumer, consumer_path=path,
                authorization_ref=grant.authorization_ref, scope="SOURCE_ONLY_LOCAL",
            ),
        )
        return ProductionStageCompleted(
            spec=spec, completion_ref=reference, source_sha256=spec.source_sha256,
            input_sha256=spec.input_sha256, output_sha256=spec.output_sha256,
        )

    def _owner_assumption_slot(self, db, request_sha256, *, approval_sha256, native_run_sha256,
                               reservation_id, product):
        """One source-arbitration predicate shared by preflight and the committing transaction."""
        grant = self._grant()
        require(grant.route_id == "a10-m05-to-a03", "A10_OWNER_ASSUMPTION_AUTHORITY")
        registered, accepted = self._validate_a10_research_journal_rows(db)
        registration = registered.get(request_sha256)
        require(registration is not None and self._assumption_grant_matches(registration),
                "A10_OWNER_ASSUMPTION_SCOPE")
        body = _owner_assumption_body(
            registration=registration, approval_sha256=approval_sha256, native_run_sha256=native_run_sha256,
            reservation_id=reservation_id, product=product,
        )
        completed = self._assumption_completed(body)
        key = completed.spec.idempotency_key
        slot = self._base_slot(grant)
        out = db.execute("SELECT * FROM outbox WHERE slot=? OR key=?", (slot, key)).fetchall()
        previous = self._read_owner_assumption(db, request_sha256, registration)
        if previous is not None:
            require(previous == body and len(out) == 1 and out[0]["key"] == key and out[0]["slot"] == slot
                    and json.loads(out[0]["completed"]) == completed.to_dict(),
                    "A10_OWNER_ASSUMPTION_CONFLICT")
        else:
            require(not out and accepted.get(request_sha256, {}).get("outcome") != "SELECT",
                    "A10_OWNER_ASSUMPTION_DOWNSTREAM_OCCUPIED")
        return completed, slot, body, previous is not None

    def _preflight_owner_assumption(self, request_sha256: str, **binding) -> bool:
        """Read-only collision check under the protected caller's existing tick fence."""
        with self._read_database() as db:
            db.execute("BEGIN")
            return self._owner_assumption_slot(db, request_sha256, **binding)[-1]

    def _record_owner_assumption(self, request_sha256: str, *, revalidate, **binding):
        """Private protected-ingress target. No dispatch, Send, file mutation or authority creation.

        Caller must prove authenticated owner decision, current Run and the exact
        occupied original M00 reservation, with no existing A03 possible effect.
        Recheck the same source collision and native custody under BEGIN IMMEDIATE.
        """
        require(callable(revalidate), "A10_OWNER_ASSUMPTION_AUTHORITY")
        with self._database() as db:
            revalidate()
            completed, slot, body, existing = self._owner_assumption_slot(db, request_sha256, **binding)
            if not existing:
                key = completed.spec.idempotency_key
                self._journal(db, request_sha256, _OWNER_ASSUMPTION, body)
                db.execute("INSERT INTO outbox(key,slot,completed,state) VALUES (?,?,?,'PENDING')",
                           (key, slot, canonical_bytes(completed.to_dict()).decode("utf-8")))
                self._journal(db, key, completed.schema_version, completed.to_dict())
            revalidate()
            return completed, existing

    def select_direct_owner_assumption(self, request_sha256: str, *, product: str,
                                       owner_editorial=None, product_evidence_path=None,
                                       product_evidence_sha256=None, product_evidence_id=None,
                                       product_subject=None):
        """Trusted SOURCE_ONLY_LOCAL caller must bind actual Human approval in its grant.

        A direct registration must be fresh, with no accepted M00 or downstream
        occupancy. This deterministic intake never asserts a research receipt,
        native authority or provider permission.
        """
        grant = self._grant()
        require(grant.route_id == "a10-m05-to-a03", "A10_DIRECT_ASSUMPTION_SCOPE")
        fields = (product_evidence_path, product_evidence_sha256, product_evidence_id, product_subject)
        require(all(v is None for v in fields) or all(v is not None for v in fields), "OWNER_PRODUCT_ADVISORY_INPUT")
        advisory = raw = None
        if product_evidence_path is not None:
            from ai_commerce.product.pack import project_product_advisory
            from ai_commerce.product.schemas import MAX_DOCUMENT_BYTES
            raw = read_local(product_evidence_path, limit=MAX_DOCUMENT_BYTES)
            advisory = project_product_advisory(raw)
            require(advisory["pack_sha256"] == product_evidence_sha256
                    and advisory["pack_id"] == product_evidence_id and type(product_subject) is dict
                    and canonical_bytes(advisory["subject"]) == canonical_bytes(product_subject),
                    "OWNER_PRODUCT_ADVISORY_MISMATCH")
        with self._database() as db:
            registered, accepted = self._validate_a10_research_journal_rows(db)
            reg = registered.get(request_sha256)
            require(reg is not None and self._assumption_grant_matches(reg)
                    and request_sha256 not in accepted, "A10_DIRECT_ASSUMPTION_SCOPE")
            job_dir = local_path(local_path(reg["a10_state_dir"]) / reg["job_id"])
            req_path = local_path(job_dir / "research_request.json")
            require(all(not local_path(job_dir / name).exists() for name in
                        ("research_response.json", "research_receipt.json", "job.json")),
                    "A10_DIRECT_ASSUMPTION_M00_OCCUPIED")
            require(read_local(req_path, limit=256 * 1024 + 16) == artifact_bytes(reg["request"]) + b"\n",
                    "A10_RESEARCH_REQUEST_TAMPERED")
            body = _direct_owner_assumption_body(reg, product=product,
                                                 owner_editorial=owner_editorial, product_advisory=advisory)
            completed = self._assumption_completed(body)
            key, slot = completed.spec.idempotency_key, self._base_slot(grant)
            rows = db.execute("SELECT * FROM outbox WHERE slot=? OR key=?", (slot, key)).fetchall()
            previous = self._read_owner_assumption(db, request_sha256, reg)
            if previous is None:
                require(not rows, "A10_OWNER_ASSUMPTION_DOWNSTREAM_OCCUPIED")
                if advisory is not None:
                    self._write_immutable_bytes(self._product_advisory_path(advisory["pack_sha256"]), raw,
                                                limit=MAX_DOCUMENT_BYTES)
                    require(self._read_owner_advisory(advisory) == raw, "OWNER_PRODUCT_ADVISORY_MISMATCH")
                self._journal(db, request_sha256, _DIRECT_OWNER_ASSUMPTION, body)
                db.execute("INSERT INTO outbox(key,slot,completed,state) VALUES (?,?,?,'PENDING')",
                           (key, slot, canonical_bytes(completed.to_dict()).decode("utf-8")))
                self._journal(db, key, completed.schema_version, completed.to_dict())
            else:
                require(previous == body and len(rows) == 1 and rows[0]["key"] == key
                        and rows[0]["slot"] == slot and json.loads(rows[0]["completed"]) == completed.to_dict(),
                        "A10_OWNER_ASSUMPTION_CONFLICT")
        return self._dispatch_local(key, _direct_assumption=True)

    def _assumption_grant_matches(self, registration: dict) -> bool:
        grant = self._grant()
        return all(registration.get(key) == getattr(grant, key) for key in
                   ("journey_id", "cycle_id", "job_id", "source_sha", "authorization_ref"))

    def _verified_assumption_source(self, completed: ProductionStageCompleted) -> dict:
        ref = completed.spec.local_handoff.producer_result_ref
        prefix = "production-journal:owner-assumption:"
        require(ref.startswith(prefix) and re.fullmatch("[0-9a-f]{64}", ref[len(prefix):]) is not None,
                "A10_OWNER_ASSUMPTION_BINDING")
        request_sha = ref[len(prefix):]
        with self._read_database() as db:
            db.execute("BEGIN")
            registered, _ = self._validate_a10_research_journal_rows(db)
            registry = registered.get(request_sha)
            require(registry is not None and self._assumption_grant_matches(registry),
                    "A10_OWNER_ASSUMPTION_SCOPE")
            body = self._read_owner_assumption(db, request_sha, registry)
            require(body is not None and self._assumption_completed(body) == completed,
                    "A10_OWNER_ASSUMPTION_TAMPERED")
            return body

    def complete_a10(self, result: dict, *, result_ref: str | Path, brief_ref: str | Path,
                     dispatch: bool = True) -> DispatchResult:
        """Called by the real producer after its immutable success is committed.

        Event transport cannot insert executable records through record_completed
        or record_receipt. Only this validated producer seam creates a P1 outbox.
        ``dispatch=False`` supports persist-before-delivery transport/recovery.
        """
        grant = self._grant()
        require(grant.route_id == "a10-m05-to-a03", "LOCAL_ROUTE_MISMATCH")
        require(type(dispatch) is bool, "DISPATCH_FLAG")
        try:
            brief, raw, source = self._producer(result, Path(result_ref), Path(brief_ref))
        except OrchestrationError:
            raise
        except (ValueError, TypeError, KeyError, OSError, RecursionError):
            raise OrchestrationError("PRODUCER_CONTRACT_INVALID") from None
        handoff = LocalHandoff(journey_id=grant.journey_id, cycle_id=grant.cycle_id, job_id=grant.job_id,
            source_sha=grant.source_sha, producer_event_id=result["event_id"],
            producer_result_ref=str(local_path(result_ref)), producer_result_sha256=bytes_digest(source),
            brief_ref=str(local_path(brief_ref)), brief_bytes_sha256=bytes_digest(raw))
        consumer, path = CONSUMER_ROUTES["a03-creative-brief"]
        key = digest({"handoff": handoff.to_dict(), "consumer": consumer, "output": digest(brief)})
        spec = StageSpec(stage_id="A10.M05", route_id="a03-creative-brief", consumer_id=consumer,
            consumer_path=path, source_sha256=bytes_digest(source),
            input_sha256=digest({"producer_event_id": result["event_id"], "result_sha256": bytes_digest(source)}),
            output_sha256=digest(brief), idempotency_key=key, local_handoff=handoff,
            provenance=Provenance(actor_ref="ai_commerce.opportunity.bridge.cli:run_automation",
                source_ref=handoff.producer_result_ref, source_sha256=bytes_digest(source), evidence_type="UNKNOWN"),
            authorization=RouteAuthorization(route_id="a03-creative-brief", consumer_id=consumer, consumer_path=path,
                authorization_ref=grant.authorization_ref, scope="SOURCE_ONLY_LOCAL"))
        completed = ProductionStageCompleted(spec=spec, completion_ref=handoff.producer_result_ref,
            source_sha256=spec.source_sha256, input_sha256=spec.input_sha256, output_sha256=spec.output_sha256)
        slot = self._base_slot(grant)
        with self._database() as db:
            claim = db.execute("SELECT completed FROM outbox WHERE slot=?", (slot,)).fetchone()
            require(claim is None or json.loads(claim["completed"])["spec"]["stage_id"] != _OWNER_ASSUMPTION_STAGE,
                    "A10_OWNER_ASSUMPTION_ALREADY_SELECTED")
            previous = db.execute("SELECT * FROM outbox WHERE slot=? OR key=?", (slot, key)).fetchone()
            if previous:
                require(previous["key"] == key and json.loads(previous["completed"]) == completed.to_dict(),
                        "IDEMPOTENCY_CONFLICT")
            else:
                db.execute("INSERT INTO outbox(key,slot,completed,state) VALUES (?,?,?,'PENDING')",
                           (key, slot, canonical_bytes(completed.to_dict()).decode("utf-8")))
                self._journal(db, key, completed.schema_version, completed.to_dict())
        try:
            self.last_result = self.dispatch_local(key) if dispatch else DispatchResult(status="PENDING", completed=completed)
        except (OrchestrationError, OpportunityError, OSError) as exc:
            reason = self._a03_readback_issue(exc)
            if reason is None:
                raise
            self.last_result = DispatchResult(status="UNKNOWN", completed=completed, reason=reason)
        return self.last_result

    def _a03_producer(
        self,
        result: A03CreativeProductionResult | dict,
        *,
        store: CreativeStore | CreativeSidecarStore | str | Path,
        result_ref: str | Path | None = None,
        package: A03CreativeProductionPackage | dict | None = None,
        package_ref: str | Path | None = None,
    ) -> tuple[A03CreativeProductionResult, A03CreativeProductionPackage, Path, Path, bytes, Path, bytes]:
        """Resolve genuine persisted A03 R3 CREATIVE_COMPLETE result and package."""
        grant = self._grant()
        require(grant.route_id == "a03-to-a04", "LOCAL_ROUTE_MISMATCH")
        if isinstance(store, CreativeSidecarStore):
            store_root = local_path(store.creative.root)
        elif isinstance(store, CreativeStore):
            store_root = local_path(store.root)
        elif isinstance(store, (str, Path)):
            store_root = local_path(store)
        else:
            raise OrchestrationError("PRODUCER_STORE_REQUIRED")
        sidecars = CreativeSidecarStore(store_root)
        if isinstance(result, A03CreativeProductionResult):
            prod = A03CreativeProductionResult.from_dict(result.to_dict())
        elif type(result) is dict:
            require(result.get("schema_version") == "A03CreativeProductionResult.v1", "PRODUCER_SCHEMA")
            prod = A03CreativeProductionResult.from_dict(result)
        else:
            raise OrchestrationError("PRODUCER_SCHEMA")
        require(prod.status == "CREATIVE_COMPLETE" and prod.failure is None
                and prod.package is not None and prod.job.purpose == "PRODUCTION"
                and prod.stage is not None and prod.stage.status == "CREATIVE_COMPLETE",
                "PRODUCER_NOT_COMPLETE")
        require((prod.job.journey_id, prod.job.cycle_id, prod.job.job_id) ==
                (grant.journey_id, grant.cycle_id, grant.job_id), "PRODUCER_SOURCE_MISMATCH")
        expected_result_path = local_path(sidecars.production_result_path(prod.digest))
        if result_ref is not None:
            require(local_path(result_ref) == expected_result_path, "PRODUCER_REFERENCE_MISMATCH")
        saved_result, result_raw = self._read_canonical_json(expected_result_path)
        require(bytes_digest(result_raw) == prod.digest and saved_result == prod.to_dict(),
                "PRODUCER_RESULT_MISMATCH")
        if package is None:
            target_pkg = prod.package
        elif isinstance(package, A03CreativeProductionPackage):
            target_pkg = A03CreativeProductionPackage.from_dict(package.to_dict())
        elif type(package) is dict:
            require(package.get("schema_version") == "A03CreativeProductionPackage.v1", "PRODUCER_CONTRACT_INVALID")
            target_pkg = A03CreativeProductionPackage.from_dict(package)
        else:
            raise OrchestrationError("PRODUCER_CONTRACT_INVALID")
        expected_pkg_path = local_path(sidecars.production_package_path(target_pkg.package_id, target_pkg.revision))
        if package_ref is not None:
            require(local_path(package_ref) == expected_pkg_path, "PRODUCER_REFERENCE_MISMATCH")
        saved_pkg, pkg_raw = self._read_canonical_json(expected_pkg_path)
        require(bytes_digest(pkg_raw) == target_pkg.digest and saved_pkg == target_pkg.to_dict(),
                "OUTPUT_BYTES_MISMATCH")
        origin, verified_pkg, _ = sidecars.verify_production_package_lineage(
            target_pkg.package_id, target_pkg.revision, origin_result_digest=prod.digest,
        )
        require(origin == prod and verified_pkg == target_pkg, "PRODUCER_RESULT_MISMATCH")
        require(verified_reasoning_receipt(origin.stage, authorization=origin.authorization) is not None
                and verified_pkg.lineage.cycle_status == "CREATIVE_COMPLETE", "PRODUCER_NOT_COMPLETE")
        cycle = sidecars.load_cycle_by_digest(
            verified_pkg.lineage.cycle_job_digest, verified_pkg.lineage.cycle_result_digest,
        )
        require(cycle.status == "CREATIVE_COMPLETE" and cycle.job.seed.purpose == "PRODUCTION",
                "PRODUCER_NOT_COMPLETE")
        for step in cycle.steps:
            require(verified_reasoning_receipt(step, authorization=cycle.authorization) is not None,
                    "PRODUCER_NOT_COMPLETE")
        require(verified_pkg.factual_status == "UNVERIFIED"
                and verified_pkg.rights_status in ("UNKNOWN", "EVIDENCE_BOUND")
                and all(t.generation_status == "NOT_GENERATED" for t in verified_pkg.spec.media_targets)
                and all(q.verification_status == "UNVERIFIED" for q in verified_pkg.spec.qa_expectations),
                "PRODUCER_CONTRACT_INVALID")
        return origin, verified_pkg, store_root, expected_result_path, result_raw, expected_pkg_path, pkg_raw

    def complete_a03(
        self,
        result: A03CreativeProductionResult | dict,
        *,
        store: CreativeStore | CreativeSidecarStore | str | Path,
        result_ref: str | Path | None = None,
        package: A03CreativeProductionPackage | dict | None = None,
        package_ref: str | Path | None = None,
        dispatch: bool = True,
    ) -> DispatchResult:
        """Persist and dispatch a verified A03 R3 production package to registered A04.

        Only a real saved A03CreativeProductionResult.v1 with status CREATIVE_COMPLETE
        (and optional verified HUMAN/SYSTEM editable revision retaining immutable parent)
        is admitted. Produces SOURCE_HANDOFF_VERIFIED only, never media execution,
        rights grants, QA approval, or PULSE execution.
        """
        grant = self._grant()
        require(grant.route_id == "a03-to-a04", "LOCAL_ROUTE_MISMATCH")
        require(type(dispatch) is bool, "DISPATCH_FLAG")
        try:
            origin, verified_pkg, store_root, result_path, result_raw, pkg_path, pkg_raw = self._a03_producer(
                result, store=store, result_ref=result_ref, package=package, package_ref=package_ref,
            )
        except OrchestrationError:
            raise
        except (ValueError, TypeError, KeyError, OSError, RecursionError):
            raise OrchestrationError("PRODUCER_CONTRACT_INVALID") from None
        actor_ref = f"{verified_pkg.edit_actor.kind}:{verified_pkg.edit_actor.ref}"
        handoff = A03PackageHandoff(
            journey_id=grant.journey_id,
            cycle_id=grant.cycle_id,
            job_id=grant.job_id,
            attempt=origin.job.attempt,
            source_sha=grant.source_sha,
            actor_ref=actor_ref,
            creative_store_root=str(store_root),
            a03_result_ref=str(result_path),
            a03_result_digest=bytes_digest(result_raw),
            package_id=verified_pkg.package_id,
            revision=verified_pkg.revision,
            parent_package_digest=verified_pkg.parent.digest if verified_pkg.parent is not None else None,
            package_ref=str(pkg_path),
            package_bytes_sha256=bytes_digest(pkg_raw),
        )
        consumer, path = CONSUMER_ROUTES["a04-media-preparation"]
        key = digest({"handoff": handoff.to_dict(), "consumer": consumer, "output": handoff.package_bytes_sha256})
        input_digest = digest({
            "a03_result_digest": handoff.a03_result_digest,
            "cycle_result_digest": verified_pkg.lineage.cycle_result_digest,
            "package_id": handoff.package_id,
            "revision": handoff.revision,
        })
        spec = StageSpec(
            stage_id="A03.creative",
            route_id="a04-media-preparation",
            consumer_id=consumer,
            consumer_path=path,
            source_sha256=handoff.a03_result_digest,
            input_sha256=input_digest,
            output_sha256=handoff.package_bytes_sha256,
            idempotency_key=key,
            output_contract="A03CreativeProductionPackage.v1",
            package_handoff=handoff,
            provenance=Provenance(
                actor_ref="ai_commerce.creative.v2:run_creative_production",
                source_ref=handoff.a03_result_ref,
                source_sha256=handoff.a03_result_digest,
                evidence_type=origin.job.provenance.evidence_type,
            ),
            authorization=RouteAuthorization(
                route_id="a04-media-preparation",
                consumer_id=consumer,
                consumer_path=path,
                authorization_ref=grant.authorization_ref,
                scope="SOURCE_ONLY_LOCAL",
            ),
        )
        completed = ProductionStageCompleted(
            spec=spec,
            completion_ref=handoff.a03_result_ref,
            source_sha256=spec.source_sha256,
            input_sha256=spec.input_sha256,
            output_sha256=spec.output_sha256,
        )
        slot = f"{self._base_slot(grant)}:{handoff.package_id}:r{handoff.revision}"
        with self._database() as db:
            previous = db.execute("SELECT * FROM outbox WHERE slot=? OR key=?", (slot, key)).fetchone()
            if previous:
                require(previous["key"] == key and json.loads(previous["completed"]) == completed.to_dict(),
                        "IDEMPOTENCY_CONFLICT")
            else:
                db.execute("INSERT INTO outbox(key,slot,completed,state) VALUES (?,?,?,'PENDING')",
                           (key, slot, canonical_bytes(completed.to_dict()).decode("utf-8")))
                self._journal(db, key, completed.schema_version, completed.to_dict())
        self.last_result = self.dispatch_local(key) if dispatch else DispatchResult(status="PENDING", completed=completed)
        return self.last_result

    @staticmethod
    def _pulse_receiver_authorization(
        grant: LocalAuthorization,
        *,
        attempt: int,
        packet_id: str,
        packet_sha256: str,
        logical_identity: str,
    ) -> A04PulseReceiverAuthorization:
        return A04PulseReceiverAuthorization(
            authorization_ref=grant.authorization_ref,
            caller_id="ai_commerce.production_orchestration.orchestrator:ProductionPipelineOrchestrator",
            journey_id=grant.journey_id,
            cycle_id=grant.cycle_id,
            job_id=grant.job_id,
            attempt=attempt,
            source_sha=grant.source_sha,
            packet_id=packet_id,
            packet_sha256=packet_sha256,
            logical_identity=logical_identity,
            human_attended=False,
        )

    @staticmethod
    def _pulse_mapping(values: tuple[str, ...] | list[str]) -> tuple[tuple[str, ...], dict[str, Path]]:
        require(type(values) in (tuple, list) and len(values) <= 4, "PRODUCER_CONTRACT_INVALID")
        normalized: list[str] = []
        mapping: dict[str, Path] = {}
        for item in values:
            require(type(item) is str and "=" in item, "PRODUCER_CONTRACT_INVALID")
            ref, raw_path = item.split("=", 1)
            require(ref not in mapping and len(ref) > 0, "PRODUCER_CONTRACT_INVALID")
            resolved = local_path(raw_path)
            mapping[ref] = resolved
            normalized.append(f"{ref}={resolved}")
        return tuple(normalized), mapping

    def _a04_pulse_producer(
        self,
        *,
        a04_receipt_ref: str | Path,
        directive_ref: str | Path,
        assets: tuple[str, ...] | list[str],
        asset_root: str | Path,
        rights: tuple[str, ...] | list[str] = (),
        packet: A04PulseHandoffPacket | dict | bytes | None = None,
        packet_ref: str | Path | None = None,
        package_ref: str | Path | None = None,
        a03_result_ref: str | Path | None = None,
        cta_mode: str = "NONE",
        cta_text: str | None = None,
        min_directive_version: int | None = None,
        min_package_revision: int | None = None,
    ) -> tuple[
        A04PulseHandoffPacket,
        bytes,
        Path,
        media_generation.A04CreativeHandoffReceipt,
        Path,
        bytes,
        Path,
        Path,
        tuple[str, ...],
        tuple[str, ...],
        Path | None,
        Path | None,
    ]:
        """Resolve genuine persisted A04 receipt, CreativeDirective, assets, rights, and packet."""
        grant = self._grant()
        require(grant.route_id == "a04-to-pulse-offline", "LOCAL_ROUTE_MISMATCH")
        receipt_path = local_path(a04_receipt_ref)
        receipt_raw = read_local(receipt_path, limit=131072)
        a04_receipt = media_generation.load_a04_handoff_receipt(receipt_path)
        require(
            bytes_digest(receipt_raw) == a04_receipt.digest
            and a04_receipt.status == "SOURCE_HANDOFF_VERIFIED"
            and a04_receipt.source_sha == grant.source_sha
            and (a04_receipt.journey_id, a04_receipt.cycle_id, a04_receipt.job_id)
            == (grant.journey_id, grant.cycle_id, grant.job_id),
            "PRODUCER_SOURCE_MISMATCH",
        )

        dir_path = local_path(directive_ref)
        directive_raw = read_local(dir_path, limit=131072)
        directive_contract = parse_pulse_contract("CreativeDirective", directive_raw)
        require(directive_contract.raw == directive_raw, "OUTPUT_BYTES_MISMATCH")

        resolved_asset_root = local_path(asset_root)
        asset_items, asset_paths = self._pulse_mapping(assets)
        rights_items, rights_paths = self._pulse_mapping(rights)
        require(1 <= len(asset_items) <= 4, "PRODUCER_CONTRACT_INVALID")
        asset_bytes_by_ref = {
            ref: read_local(path, limit=4 * 1024 * 1024) for ref, path in asset_paths.items()
        }
        rights_bytes_by_ref = {
            ref: read_local(path, limit=131072) for ref, path in rights_paths.items()
        }

        pkg_path = local_path(package_ref) if package_ref is not None else None
        package_raw = read_local(pkg_path, limit=4 * 1024 * 1024) if pkg_path is not None else None
        res_path = local_path(a03_result_ref) if a03_result_ref is not None else None
        a03_result_raw = read_local(res_path, limit=4 * 1024 * 1024) if res_path is not None else None

        persisted_packet_path: Path | None = None
        if packet_ref is not None:
            persisted_packet_path = local_path(packet_ref)
            packet_raw = read_local(persisted_packet_path, limit=131072)
            pkt = parse_a04_pulse_handoff_packet(packet_raw)
            if packet is not None:
                if type(packet) is bytes:
                    require(packet == packet_raw, "OUTPUT_BYTES_MISMATCH")
                elif type(packet) is A04PulseHandoffPacket:
                    require(packet == pkt, "OUTPUT_BYTES_MISMATCH")
                elif type(packet) is dict:
                    require(A04PulseHandoffPacket.from_dict(packet) == pkt, "OUTPUT_BYTES_MISMATCH")
                else:
                    raise OrchestrationError("PRODUCER_CONTRACT_INVALID")
        elif packet is not None:
            if type(packet) is bytes:
                pkt = parse_a04_pulse_handoff_packet(packet)
            elif type(packet) is A04PulseHandoffPacket:
                pkt = A04PulseHandoffPacket.from_dict(packet.to_dict())
            elif type(packet) is dict:
                pkt = A04PulseHandoffPacket.from_dict(packet)
            else:
                raise OrchestrationError("PRODUCER_CONTRACT_INVALID")
            packet_raw = pkt.to_canonical_bytes()
        else:
            pkt = build_a04_pulse_handoff_packet(
                a04_receipt=a04_receipt,
                directive=directive_contract,
                cta_mode=cta_mode,
                cta_text=cta_text,
                directive_bytes=directive_raw,
                receipt_bytes=receipt_raw,
                package_bytes=package_raw,
                a03_result_bytes=a03_result_raw,
                asset_bytes_by_ref=asset_bytes_by_ref,
                rights_bytes_by_ref=rights_bytes_by_ref,
                expected_source_sha=grant.source_sha,
                expected_journey_id=grant.journey_id,
                expected_cycle_id=grant.cycle_id,
                min_directive_version=min_directive_version,
                min_package_revision=min_package_revision,
            )
            packet_raw = pkt.to_canonical_bytes()

        receiver_auth = self._pulse_receiver_authorization(
            grant,
            attempt=pkt.attempt,
            packet_id=pkt.packet_id,
            packet_sha256=pkt.packet_sha256,
            logical_identity=pkt.logical_identity,
        )
        validate_a04_pulse_receiver_intake(
            packet_raw,
            a04_receipt=receipt_raw,
            directive=directive_raw,
            authorization=receiver_auth,
            expected_source_sha=grant.source_sha,
            directive_bytes=directive_raw,
            receipt_bytes=receipt_raw,
            package_bytes=package_raw,
            a03_result_bytes=a03_result_raw,
            asset_bytes_by_ref=asset_bytes_by_ref,
            rights_bytes_by_ref=rights_bytes_by_ref,
            expected_journey_id=grant.journey_id,
            expected_cycle_id=grant.cycle_id,
            min_directive_version=min_directive_version,
            min_package_revision=min_package_revision,
        )

        # Pre-check local rights freshness, PNG headers/dimensions, and private custody
        # before creating any packet file or state directory.
        attended_worker._private(str(resolved_asset_root))
        for pin in pkt.assets:
            img_path = attended_worker._local(str(asset_paths[pin.asset_ref]), under=resolved_asset_root)
            require(img_path.suffix.lower() == ".png", "PRODUCER_CONTRACT_INVALID")
            img_raw = asset_bytes_by_ref[pin.asset_ref]
            require(img_raw.startswith(b"\x89PNG\r\n\x1a\n") and len(img_raw) >= 24, "PRODUCER_CONTRACT_INVALID")
            w, h = int.from_bytes(img_raw[16:20]), int.from_bytes(img_raw[20:24])
            require(0 < w <= 1024 and 0 < h <= 1024, "PRODUCER_CONTRACT_INVALID")
            if pin.evidence_type == "HUMAN_SUPPLIED":
                require(pin.rights_ref in rights_paths, "PRODUCER_CONTRACT_INVALID")
                claim_path = attended_worker._local(str(rights_paths[pin.rights_ref]), under=resolved_asset_root)
                claim = attended_worker._json(claim_path)
                require(
                    set(claim) == {"schema_version", "asset_sha256", "source_sha", "scope", "status", "valid_from", "expires_at"}
                    and claim["schema_version"] == "LocalStillRights.v1"
                    and claim["asset_sha256"] == pin.asset_sha256
                    and claim["source_sha"] == grant.source_sha
                    and claim["scope"] == "OFFLINE_LOCAL_RENDER"
                    and claim["status"] == "GRANTED"
                    and type(claim["valid_from"]) is int
                    and type(claim["expires_at"]) is int
                    and 0 <= claim["valid_from"] <= attended_worker._now() < claim["expires_at"],
                    "PRODUCER_CONTRACT_INVALID",
                )

        if persisted_packet_path is None:
            packet_dir = local_path(self._state_dir / "a04-pulse-packets")
            packet_dir.mkdir(parents=True, exist_ok=True)
            persisted_packet_path = local_path(packet_dir / f"{pkt.packet_id}.json")
            runtime_receipt.put_new(persisted_packet_path, packet_raw)

        # Full receiver-contract preflight on the exact persisted files.
        attended_worker._autonomous_inputs(
            authorization=receiver_auth,
            packet_path=str(persisted_packet_path),
            a04_receipt_path=str(receipt_path),
            directive_path=str(dir_path),
            assets=asset_items,
            rights=rights_items,
            asset_root=str(resolved_asset_root),
            source_sha=grant.source_sha,
            package_path=str(pkg_path) if pkg_path is not None else None,
            a03_result_path=str(res_path) if res_path is not None else None,
        )
        return (
            pkt, packet_raw, persisted_packet_path, a04_receipt, receipt_path,
            directive_raw, dir_path, resolved_asset_root, asset_items, rights_items,
            pkg_path, res_path,
        )

    def complete_a04_pulse(
        self,
        *,
        a04_receipt_ref: str | Path,
        directive_ref: str | Path,
        assets: tuple[str, ...] | list[str],
        asset_root: str | Path,
        rights: tuple[str, ...] | list[str] = (),
        packet: A04PulseHandoffPacket | dict | bytes | None = None,
        packet_ref: str | Path | None = None,
        package_ref: str | Path | None = None,
        a03_result_ref: str | Path | None = None,
        cta_mode: str = "NONE",
        cta_text: str | None = None,
        min_directive_version: int | None = None,
        min_package_revision: int | None = None,
        dispatch: bool = True,
    ) -> DispatchResult:
        """Persist and dispatch a verified A04 -> PULSE offline handoff to WAIT_BRAIN."""
        grant = self._grant()
        require(grant.route_id == "a04-to-pulse-offline", "LOCAL_ROUTE_MISMATCH")
        require(type(dispatch) is bool, "DISPATCH_FLAG")
        try:
            (
                pkt, packet_raw, persisted_packet_path, a04_receipt, receipt_path,
                directive_raw, dir_path, resolved_asset_root, asset_items, rights_items,
                pkg_path, res_path,
            ) = self._a04_pulse_producer(
                a04_receipt_ref=a04_receipt_ref,
                directive_ref=directive_ref,
                assets=assets,
                asset_root=asset_root,
                rights=rights,
                packet=packet,
                packet_ref=packet_ref,
                package_ref=package_ref,
                a03_result_ref=a03_result_ref,
                cta_mode=cta_mode,
                cta_text=cta_text,
                min_directive_version=min_directive_version,
                min_package_revision=min_package_revision,
            )
        except OrchestrationError:
            raise
        except (ValueError, TypeError, KeyError, OSError, RecursionError):
            raise OrchestrationError("PRODUCER_CONTRACT_INVALID") from None

        handoff = A04PulseHandoff(
            journey_id=grant.journey_id,
            cycle_id=grant.cycle_id,
            job_id=grant.job_id,
            attempt=pkt.attempt,
            source_sha=grant.source_sha,
            packet_id=pkt.packet_id,
            packet_sha256=pkt.packet_sha256,
            logical_identity=pkt.logical_identity,
            packet_ref=str(persisted_packet_path),
            packet_bytes_sha256=bytes_digest(packet_raw),
            a04_receipt_id=a04_receipt.receipt_id,
            a04_receipt_digest=a04_receipt.digest,
            a04_receipt_ref=str(receipt_path),
            directive_version=pkt.directive_version,
            directive_sha256=pkt.directive_sha256,
            directive_bytes_sha256=bytes_digest(directive_raw),
            directive_ref=str(dir_path),
            asset_root=str(resolved_asset_root),
            assets=asset_items,
            rights=rights_items,
            package_id=pkt.package_id,
            package_revision=pkt.package_revision,
            package_ref=str(pkg_path) if pkg_path is not None else None,
            a03_result_ref=str(res_path) if res_path is not None else None,
        )
        consumer, path = CONSUMER_ROUTES["a04-to-pulse-offline"]
        key = digest({"handoff": handoff.to_dict(), "consumer": consumer, "output": handoff.packet_bytes_sha256})
        input_digest = digest({
            "a04_receipt_id": handoff.a04_receipt_id,
            "a04_receipt_digest": handoff.a04_receipt_digest,
            "directive_bytes_sha256": handoff.directive_bytes_sha256,
            "logical_identity": handoff.logical_identity,
        })
        spec = StageSpec(
            stage_id="A04.pulse_handoff",
            route_id="a04-to-pulse-offline",
            consumer_id=consumer,
            consumer_path=path,
            source_sha256=handoff.a04_receipt_digest,
            input_sha256=input_digest,
            output_sha256=handoff.packet_bytes_sha256,
            idempotency_key=key,
            output_contract="A04PulseOfflineHandoffPacket.v1",
            pulse_handoff=handoff,
            provenance=Provenance(
                actor_ref="ai_commerce.a04_pulse_handoff:build_a04_pulse_handoff_packet",
                source_ref=handoff.a04_receipt_ref,
                source_sha256=handoff.a04_receipt_digest,
                evidence_type=pkt.provenance.directive_evidence_type,
            ),
            authorization=RouteAuthorization(
                route_id="a04-to-pulse-offline",
                consumer_id=consumer,
                consumer_path=path,
                authorization_ref=grant.authorization_ref,
                scope="SOURCE_ONLY_LOCAL",
            ),
        )
        completed = ProductionStageCompleted(
            spec=spec,
            completion_ref=handoff.a04_receipt_ref,
            source_sha256=spec.source_sha256,
            input_sha256=spec.input_sha256,
            output_sha256=spec.output_sha256,
        )
        slot = f"{self._base_slot(grant)}:{handoff.logical_identity}"
        with self._database() as db:
            previous = db.execute("SELECT * FROM outbox WHERE slot=? OR key=?", (slot, key)).fetchone()
            if previous:
                require(previous["key"] == key and json.loads(previous["completed"]) == completed.to_dict(),
                        "IDEMPOTENCY_CONFLICT")
            else:
                for existing_row in db.execute("SELECT completed FROM outbox"):
                    existing_spec = json.loads(existing_row["completed"]).get("spec", {})
                    existing_pulse = existing_spec.get("pulse_handoff")
                    if type(existing_pulse) is not dict:
                        continue
                    require(
                        existing_pulse.get("logical_identity") != handoff.logical_identity
                        and existing_pulse.get("packet_id") != handoff.packet_id
                        and existing_pulse.get("a04_receipt_id") != handoff.a04_receipt_id
                        and (
                            existing_pulse.get("journey_id"),
                            existing_pulse.get("cycle_id"),
                            existing_pulse.get("package_id"),
                            existing_pulse.get("package_revision"),
                        ) != (
                            handoff.journey_id,
                            handoff.cycle_id,
                            handoff.package_id,
                            handoff.package_revision,
                        )
                        and (
                            existing_pulse.get("journey_id"),
                            existing_pulse.get("cycle_id"),
                            existing_pulse.get("job_id"),
                            existing_pulse.get("attempt"),
                        ) != (
                            handoff.journey_id,
                            handoff.cycle_id,
                            handoff.job_id,
                            handoff.attempt,
                        ),
                        "DUPLICATE_LOGICAL_IDENTITY",
                    )
                db.execute("INSERT INTO outbox(key,slot,completed,state) VALUES (?,?,?,'PENDING')",
                           (key, slot, canonical_bytes(completed.to_dict()).decode("utf-8")))
                self._journal(db, key, completed.schema_version, completed.to_dict())
        self.last_result = self.dispatch_local(key) if dispatch else DispatchResult(status="PENDING", completed=completed)
        return self.last_result

    def _authorize_completed(self, completed: ProductionStageCompleted) -> None:
        grant = self._grant()
        spec = completed.spec
        if spec.direct_handoff is not None:
            from . import direct_local_lifecycle
            direct_local_lifecycle.authorize(self, completed)
            return
        if spec.local_handoff is not None:
            handoff = spec.local_handoff
            require((handoff.journey_id, handoff.cycle_id, handoff.job_id, handoff.source_sha,
                    handoff.route_id) == (grant.journey_id, grant.cycle_id, grant.job_id, grant.source_sha, grant.route_id)
                    and spec.authorization.authorization_ref == grant.authorization_ref
                    and spec.authorization.scope == "SOURCE_ONLY_LOCAL", "ROUTE_NOT_AUTHORIZED")
            if spec.stage_id == _OWNER_ASSUMPTION_STAGE:
                require(spec.route_id == "a03-creative-brief"
                        and spec.provenance.actor_ref in (_OWNER_ASSUMPTION_ACTOR, _DIRECT_OWNER_ASSUMPTION_ACTOR),
                        "A10_OWNER_ASSUMPTION_SCOPE")
                self._verified_assumption_source(completed)
                return
            require(spec.stage_id == "A10.M05" and spec.route_id == "a03-creative-brief"
                    and (spec.consumer_id, spec.consumer_path) == CONSUMER_ROUTES["a03-creative-brief"],
                    "LOCAL_ROUTE_MISMATCH")
            require(spec.source_sha256 == handoff.producer_result_sha256
                    and completed.completion_ref == handoff.producer_result_ref
                    and spec.provenance.source_ref == handoff.producer_result_ref
                    and spec.provenance.actor_ref == "ai_commerce.opportunity.bridge.cli:run_automation"
                    and spec.input_sha256 == digest({"producer_event_id": handoff.producer_event_id,
                                                    "result_sha256": handoff.producer_result_sha256})
                    and spec.idempotency_key == digest({"handoff": handoff.to_dict(), "consumer": spec.consumer_id,
                                                        "output": spec.output_sha256}), "LOCAL_COMPLETION_BINDING")
            return
        if spec.package_handoff is not None:
            handoff = spec.package_handoff
            require((handoff.journey_id, handoff.cycle_id, handoff.job_id, handoff.source_sha,
                    handoff.route_id) == (grant.journey_id, grant.cycle_id, grant.job_id, grant.source_sha, grant.route_id)
                    and spec.authorization.authorization_ref == grant.authorization_ref
                    and spec.authorization.scope == "SOURCE_ONLY_LOCAL", "ROUTE_NOT_AUTHORIZED")
            require(spec.stage_id == "A03.creative" and spec.route_id == "a04-media-preparation"
                    and spec.output_contract == "A03CreativeProductionPackage.v1"
                    and (spec.consumer_id, spec.consumer_path) == CONSUMER_ROUTES["a04-media-preparation"],
                    "LOCAL_ROUTE_MISMATCH")
            require(spec.source_sha256 == handoff.a03_result_digest
                    and completed.completion_ref == handoff.a03_result_ref
                    and spec.provenance.source_ref == handoff.a03_result_ref
                    and spec.provenance.actor_ref == "ai_commerce.creative.v2:run_creative_production"
                    and spec.output_sha256 == handoff.package_bytes_sha256
                    and spec.idempotency_key == digest({"handoff": handoff.to_dict(), "consumer": spec.consumer_id,
                                                        "output": spec.output_sha256}), "LOCAL_COMPLETION_BINDING")
            return
        handoff = spec.pulse_handoff
        require(handoff is not None and (handoff.journey_id, handoff.cycle_id, handoff.job_id, handoff.source_sha,
                handoff.route_id) == (grant.journey_id, grant.cycle_id, grant.job_id, grant.source_sha, grant.route_id)
                and spec.authorization.authorization_ref == grant.authorization_ref
                and spec.authorization.scope == "SOURCE_ONLY_LOCAL", "ROUTE_NOT_AUTHORIZED")
        require(spec.stage_id == "A04.pulse_handoff" and spec.route_id == "a04-to-pulse-offline"
                and spec.output_contract == "A04PulseOfflineHandoffPacket.v1"
                and (spec.consumer_id, spec.consumer_path) == CONSUMER_ROUTES["a04-to-pulse-offline"],
                "LOCAL_ROUTE_MISMATCH")
        require(spec.source_sha256 == handoff.a04_receipt_digest
                and completed.completion_ref == handoff.a04_receipt_ref
                and spec.provenance.source_ref == handoff.a04_receipt_ref
                and spec.provenance.actor_ref == "ai_commerce.a04_pulse_handoff:build_a04_pulse_handoff_packet"
                and spec.output_sha256 == handoff.packet_bytes_sha256
                and spec.input_sha256 == digest({
                    "a04_receipt_id": handoff.a04_receipt_id,
                    "a04_receipt_digest": handoff.a04_receipt_digest,
                    "directive_bytes_sha256": handoff.directive_bytes_sha256,
                    "logical_identity": handoff.logical_identity,
                })
                and spec.idempotency_key == digest({"handoff": handoff.to_dict(), "consumer": spec.consumer_id,
                                                    "output": spec.output_sha256}), "LOCAL_COMPLETION_BINDING")

    def _verified_input(self, completed: ProductionStageCompleted) -> bytes:
        self._authorize_completed(completed)
        spec = completed.spec
        if spec.direct_handoff is not None:
            from . import direct_local_lifecycle
            return direct_local_lifecycle.verified_input(self, completed)
        if spec.local_handoff is not None:
            handoff = spec.local_handoff
            if spec.stage_id == _OWNER_ASSUMPTION_STAGE:
                body = self._verified_assumption_source(completed)
                return canonical_bytes(body["brief"])
            result, source = self._read_json(Path(handoff.producer_result_ref))
            require(bytes_digest(source) == handoff.producer_result_sha256 == spec.source_sha256,
                    "SOURCE_HASH_MISMATCH")
            brief, raw, _ = self._producer(result, Path(handoff.producer_result_ref), Path(handoff.brief_ref))
            require(bytes_digest(raw) == handoff.brief_bytes_sha256 and digest(brief) == spec.output_sha256,
                    "OUTPUT_HASH_MISMATCH")
            require(result["event_id"] == handoff.producer_event_id, "PRODUCER_EVENT_HASH")
            return raw
        if spec.package_handoff is not None:
            handoff = spec.package_handoff
            result_dict, result_raw = self._read_canonical_json(Path(handoff.a03_result_ref))
            require(bytes_digest(result_raw) == handoff.a03_result_digest == spec.source_sha256,
                    "SOURCE_HASH_MISMATCH")
            pkg_dict, pkg_raw = self._read_canonical_json(Path(handoff.package_ref))
            require(bytes_digest(pkg_raw) == handoff.package_bytes_sha256 == spec.output_sha256,
                    "OUTPUT_HASH_MISMATCH")
            origin, verified_pkg, _, _, _, _, _ = self._a03_producer(
                result_dict, store=handoff.creative_store_root,
                result_ref=handoff.a03_result_ref, package=pkg_dict, package_ref=handoff.package_ref,
            )
            require(origin.job.attempt == handoff.attempt
                    and f"{verified_pkg.edit_actor.kind}:{verified_pkg.edit_actor.ref}" == handoff.actor_ref
                    and (verified_pkg.parent.digest if verified_pkg.parent is not None else None)
                    == handoff.parent_package_digest
                    and spec.provenance.evidence_type == origin.job.provenance.evidence_type
                    and spec.input_sha256 == digest({
                        "a03_result_digest": handoff.a03_result_digest,
                        "cycle_result_digest": verified_pkg.lineage.cycle_result_digest,
                        "package_id": handoff.package_id,
                        "revision": handoff.revision,
                    }), "LOCAL_COMPLETION_BINDING")
            return pkg_raw
        handoff = spec.pulse_handoff
        grant = self._grant()
        packet_raw = read_local(Path(handoff.packet_ref), limit=131072)
        receipt_raw = read_local(Path(handoff.a04_receipt_ref), limit=131072)
        directive_raw = read_local(Path(handoff.directive_ref), limit=131072)
        if handoff.package_ref is not None:
            read_local(Path(handoff.package_ref), limit=4 * 1024 * 1024)
        if handoff.a03_result_ref is not None:
            read_local(Path(handoff.a03_result_ref), limit=4 * 1024 * 1024)
        for item in (*handoff.assets, *handoff.rights):
            _, raw_path = item.split("=", 1)
            read_local(Path(raw_path), limit=4 * 1024 * 1024)
        require(bytes_digest(packet_raw) == handoff.packet_bytes_sha256 == spec.output_sha256,
                "OUTPUT_HASH_MISMATCH")
        require(bytes_digest(receipt_raw) == handoff.a04_receipt_digest == spec.source_sha256,
                "SOURCE_HASH_MISMATCH")
        require(bytes_digest(directive_raw) == handoff.directive_bytes_sha256,
                "INPUT_HASH_MISMATCH")
        pkt = parse_a04_pulse_handoff_packet(packet_raw)
        require(
            pkt.packet_id == handoff.packet_id
            and pkt.packet_sha256 == handoff.packet_sha256
            and pkt.logical_identity == handoff.logical_identity
            and pkt.a04_receipt_id == handoff.a04_receipt_id
            and pkt.a04_receipt_digest == handoff.a04_receipt_digest
            and pkt.directive_version == handoff.directive_version
            and pkt.directive_sha256 == handoff.directive_sha256
            and pkt.directive_bytes_sha256 == handoff.directive_bytes_sha256
            and pkt.package_id == handoff.package_id
            and pkt.package_revision == handoff.package_revision
            and spec.provenance.evidence_type == pkt.provenance.directive_evidence_type,
            "LOCAL_COMPLETION_BINDING",
        )
        receiver_auth = self._pulse_receiver_authorization(
            grant,
            attempt=handoff.attempt,
            packet_id=handoff.packet_id,
            packet_sha256=handoff.packet_sha256,
            logical_identity=handoff.logical_identity,
        )
        attended_worker._autonomous_inputs(
            authorization=receiver_auth,
            packet_path=handoff.packet_ref,
            a04_receipt_path=handoff.a04_receipt_ref,
            directive_path=handoff.directive_ref,
            assets=handoff.assets,
            rights=handoff.rights,
            asset_root=handoff.asset_root,
            source_sha=handoff.source_sha,
            package_path=handoff.package_ref,
            a03_result_path=handoff.a03_result_ref,
        )
        return packet_raw

    def _invoke_a03(self, completed: ProductionStageCompleted, raw: bytes) -> dict:
        """Executable P1 adapter: exact bytes -> existing A03 intake -> store."""
        spec = completed.spec
        require(type(raw) is bytes and bytes_digest(raw) == spec.local_handoff.brief_bytes_sha256,
                "RECEIVER_INPUT_MISMATCH")
        actual = creative_briefs.intake_brief(raw.decode("utf-8"))
        require(digest(actual) == spec.output_sha256, "RECEIVER_OUTPUT_MISMATCH")
        store = CreativeStore(local_path(self._state_dir / "creative"))
        local_path(store.root / "briefs" / (spec.output_sha256 + ".json"))
        stored = store.save_brief(actual)
        require(stored == spec.output_sha256 and digest(store.load_brief(stored)) == stored,
                "RECEIVER_OUTPUT_MISMATCH")
        artifact = local_path(store.root / "briefs" / (stored + ".json"))
        require(bytes_digest(read_local(artifact)) == stored, "RECEIVER_OUTPUT_MISMATCH")
        return {"schema_version": "A03LocalInvocation.v1", "completed_sha256": completed.sha256,
                "consumer_id": spec.consumer_id, "execution_ref": "local:a03:" + spec.idempotency_key,
                "input_ref": spec.local_handoff.brief_ref, "input_bytes_sha256": bytes_digest(raw),
                "output_sha256": stored, "artifact_ref": str(artifact),
                "source_sha": self._source_sha, "outcome": "SUCCESS"}

    def _validate_a04_receipt(
        self, completed: ProductionStageCompleted, receipt: object,
    ) -> media_generation.A04CreativeHandoffReceipt:
        spec = completed.spec
        handoff = spec.package_handoff
        require(type(receipt) is media_generation.A04CreativeHandoffReceipt, "RECEIVER_OUTPUT_MISMATCH")
        checked = media_generation.A04CreativeHandoffReceipt.from_dict(receipt.to_dict())
        require(checked == receipt
                and checked.consumer_id == spec.consumer_id
                and checked.status == "SOURCE_HANDOFF_VERIFIED"
                and checked.media_execution == "NOT_ATTEMPTED"
                and checked.factual_status == "UNVERIFIED"
                and checked.semantic_approval == "NOT_ATTEMPTED"
                and checked.qa_status == "UNVERIFIED"
                and checked.pulse_execution == "NOT_ATTEMPTED"
                and checked.rights_status in ("UNKNOWN", "EVIDENCE_BOUND")
                and checked.journey_id == handoff.journey_id
                and checked.cycle_id == handoff.cycle_id
                and checked.job_id == handoff.job_id
                and checked.attempt == handoff.attempt
                and checked.actor_ref == handoff.actor_ref
                and checked.source_sha == handoff.source_sha == self._source_sha
                and checked.a03_result_ref == handoff.a03_result_ref
                and checked.a03_result_digest == handoff.a03_result_digest
                and checked.package_id == handoff.package_id
                and checked.revision == handoff.revision
                and checked.parent_package_digest == handoff.parent_package_digest
                and checked.package_ref == handoff.package_ref
                and checked.package_digest == handoff.package_bytes_sha256 == spec.output_sha256,
                "RECEIVER_OUTPUT_MISMATCH")
        return checked

    def _invoke_a04(self, completed: ProductionStageCompleted, raw: bytes) -> dict:
        """Executable R4 adapter: exact A03 package -> registered A04 source-only intake."""
        spec = completed.spec
        handoff = spec.package_handoff
        require(type(raw) is bytes and bytes_digest(raw) == handoff.package_bytes_sha256,
                "RECEIVER_INPUT_MISMATCH")
        receipt_dir = local_path(self._state_dir / "a04-handoffs")
        receipt = media_generation.accept_creative_production_package(
            creative_store_root=handoff.creative_store_root,
            package_id=handoff.package_id,
            revision=handoff.revision,
            expected_package_digest=handoff.package_bytes_sha256,
            a03_result_ref=handoff.a03_result_ref,
            expected_result_digest=handoff.a03_result_digest,
            source_sha=handoff.source_sha,
            journey_id=handoff.journey_id,
            cycle_id=handoff.cycle_id,
            job_id=handoff.job_id,
            attempt=handoff.attempt,
            actor_ref=handoff.actor_ref,
            receipt_dir=receipt_dir,
        )
        checked = self._validate_a04_receipt(completed, receipt)
        artifact = local_path(media_generation.a04_handoff_receipt_path(receipt_dir, checked.receipt_id))
        require(artifact.parent == receipt_dir
                and bytes_digest(read_local(artifact, limit=131072)) == checked.digest
                and media_generation.load_a04_handoff_receipt(artifact) == checked,
                "RECEIVER_OUTPUT_MISMATCH")
        return {
            "schema_version": "A04LocalInvocation.v1",
            "completed_sha256": completed.sha256,
            "consumer_id": spec.consumer_id,
            "execution_ref": "local:a04:" + spec.idempotency_key,
            "input_ref": handoff.package_ref,
            "input_bytes_sha256": bytes_digest(raw),
            "output_sha256": handoff.package_bytes_sha256,
            "artifact_ref": str(artifact),
            "receiver_receipt_id": checked.receipt_id,
            "receiver_receipt_digest": checked.digest,
            "media_execution": "NOT_ATTEMPTED",
            "handoff_status": "SOURCE_HANDOFF_VERIFIED",
            "source_sha": self._source_sha,
            "outcome": "SUCCESS",
        }

    def _pulse_receiver_dirs(self, key: str) -> tuple[Path, Path]:
        private_dir = local_path(self._state_dir / "pulse-runtime" / key[:32])
        export_dir = local_path(self._state_dir / "pulse-exports" / key[:32])
        return private_dir, export_dir

    def _validate_pulse_receipt_summary(
        self, completed: ProductionStageCompleted, summary: object, auth: A04PulseReceiverAuthorization
    ) -> dict:
        spec = completed.spec
        handoff = spec.pulse_handoff
        require(type(summary) is dict, "RECEIVER_OUTPUT_MISMATCH")
        require(
            summary.get("schema_version") == "A04PulseReceiverReceipt.v1"
            and summary.get("intake_mode") == "AUTONOMOUS_OFFLINE_LOCAL"
            and summary.get("human_attended") is False
            and summary.get("state") == "WAIT_BRAIN"
            and summary.get("code") == "WAIT_BRAIN"
            and summary.get("journey_id") == handoff.journey_id
            and summary.get("source_sha") == handoff.source_sha == self._source_sha
            and summary.get("packet_id") == handoff.packet_id
            and summary.get("packet_sha256") == handoff.packet_sha256
            and summary.get("logical_identity") == handoff.logical_identity
            and summary.get("a04_receipt_id") == handoff.a04_receipt_id
            and summary.get("a04_receipt_digest") == handoff.a04_receipt_digest
            and summary.get("authorization_ref") == auth.authorization_ref
            and summary.get("authorization_sha256") == auth.digest
            and summary.get("journal_sequence") == 4
            and type(summary.get("journal_id")) is str
            and type(summary.get("journal_checkpoint")) is dict
            and type(summary.get("artifact_sha256")) is str
            and type(summary.get("q4_qa_ref")) is str
            and type(summary.get("q4_qa_sha256")) is str
            and type(summary.get("receipt_sha256")) is str
            and type(summary.get("receipt_file_sha256")) is str
            and type(summary.get("evidence_packet_sha256")) is str
            and type(summary.get("evidence_file_sha256")) is str
            and summary.get("brain_decision") is None
            and summary.get("provider_network_calls") == 0
            and summary.get("paid_generation_calls") == 0
            and summary.get("publish_calls") == 0,
            "RECEIVER_OUTPUT_MISMATCH",
        )
        return summary

    def _invoke_pulse(self, completed: ProductionStageCompleted, raw: bytes) -> dict:
        """Executable W2 adapter: exact A04PulseOfflineHandoffPacket -> B0.3/B1.5 offline PULSE receiver."""
        spec = completed.spec
        handoff = spec.pulse_handoff
        grant = self._grant()
        require(type(raw) is bytes and bytes_digest(raw) == handoff.packet_bytes_sha256,
                "RECEIVER_INPUT_MISMATCH")
        private_dir, export_dir = self._pulse_receiver_dirs(spec.idempotency_key)
        private_dir.mkdir(parents=True, exist_ok=True)
        export_dir.mkdir(parents=True, exist_ok=True)
        receiver_auth = self._pulse_receiver_authorization(
            grant,
            attempt=handoff.attempt,
            packet_id=handoff.packet_id,
            packet_sha256=handoff.packet_sha256,
            logical_identity=handoff.logical_identity,
        )
        common_kwargs = {
            "authorization": receiver_auth,
            "packet_path": handoff.packet_ref,
            "a04_receipt_path": handoff.a04_receipt_ref,
            "directive_path": handoff.directive_ref,
            "assets": handoff.assets,
            "rights": handoff.rights,
            "asset_root": handoff.asset_root,
            "source_sha": handoff.source_sha,
            "package_path": handoff.package_ref,
            "a03_result_path": handoff.a03_result_ref,
        }
        received = attended_worker.receive_a04_pulse_handoff(
            private_dir=str(private_dir),
            export_dir=str(export_dir),
            **common_kwargs,
        )
        checked = self._validate_pulse_receipt_summary(completed, received, receiver_auth)
        readback = attended_worker.inspect_a04_pulse_handoff(
            private_dir=str(private_dir),
            export_dir=str(export_dir),
            **common_kwargs,
        )
        require(readback == checked, "RECEIVER_OUTPUT_MISMATCH")
        receipt_artifact = local_path(export_dir / "ProductJourneyReceipt.v1.json")
        evidence_artifact = local_path(export_dir / "autonomous-offline-evidence.json")
        return {
            "schema_version": "A04PulseLocalInvocation.v1",
            "completed_sha256": completed.sha256,
            "consumer_id": spec.consumer_id,
            "execution_ref": "local:pulse:" + spec.idempotency_key,
            "input_ref": handoff.packet_ref,
            "input_bytes_sha256": bytes_digest(raw),
            "output_sha256": handoff.packet_bytes_sha256,
            "artifact_ref": str(receipt_artifact),
            "evidence_ref": str(evidence_artifact),
            "private_dir": str(private_dir),
            "export_dir": str(export_dir),
            "packet_id": handoff.packet_id,
            "logical_identity": handoff.logical_identity,
            "a04_receipt_id": handoff.a04_receipt_id,
            "journal_id": checked["journal_id"],
            "journal_checkpoint": checked["journal_checkpoint"],
            "media_artifact_sha256": checked["artifact_sha256"],
            "q4_qa_ref": checked["q4_qa_ref"],
            "q4_qa_sha256": checked["q4_qa_sha256"],
            "receiver_receipt_sha256": checked["receipt_sha256"],
            "receiver_receipt_file_sha256": checked["receipt_file_sha256"],
            "receiver_evidence_sha256": checked["evidence_packet_sha256"],
            "receiver_evidence_file_sha256": checked["evidence_file_sha256"],
            "state": "WAIT_BRAIN",
            "intake_mode": "AUTONOMOUS_OFFLINE_LOCAL",
            "human_attended": False,
            "source_sha": self._source_sha,
            "outcome": "SUCCESS",
        }

    def _finish_local(self, db, row, completed: ProductionStageCompleted) -> DispatchResult:
        """Reconcile only a committed native witness, never a supplied receipt."""
        self._authorize_completed(completed)
        self._verified_input(completed)
        witness = json.loads(row["witness"])
        spec = completed.spec
        receiver_receipt = None
        if spec.direct_handoff is not None:
            from . import direct_local_lifecycle
            direct_local_lifecycle.require_completed_journal(db, completed)
            expected, receiver_receipt = direct_local_lifecycle.readback(self, completed)
            records = db.execute("SELECT body FROM journal WHERE key=? AND kind=?",
                                 (spec.idempotency_key, "DirectLocalInvocation.v1")).fetchall()
            require(witness == expected and len(records) == 1
                    and json.loads(records[0]["body"]) == witness, "INVOCATION_WITNESS_MISMATCH")
            artifact = expected["artifact_ref"]
        elif spec.local_handoff is not None:
            artifact = str(local_path(self._state_dir / "creative" / "briefs" / (spec.output_sha256 + ".json")))
            expected = {"schema_version": "A03LocalInvocation.v1", "completed_sha256": completed.sha256,
                "consumer_id": spec.consumer_id, "execution_ref": "local:a03:" + spec.idempotency_key,
                "input_ref": spec.local_handoff.brief_ref, "input_bytes_sha256": spec.local_handoff.brief_bytes_sha256,
                "output_sha256": spec.output_sha256, "artifact_ref": artifact,
                "source_sha": self._source_sha, "outcome": "SUCCESS"}
            require(witness == expected and bytes_digest(read_local(artifact)) == spec.output_sha256,
                    "INVOCATION_WITNESS_MISMATCH")
        elif spec.package_handoff is not None:
            handoff = spec.package_handoff
            require(type(witness) is dict and type(witness.get("artifact_ref")) is str
                    and type(witness.get("receiver_receipt_id")) is str, "INVOCATION_WITNESS_MISMATCH")
            receipt_dir = local_path(self._state_dir / "a04-handoffs")
            try:
                expected_artifact = local_path(
                    media_generation.a04_handoff_receipt_path(receipt_dir, witness["receiver_receipt_id"])
                )
                artifact_path = local_path(witness["artifact_ref"])
                require(artifact_path == expected_artifact and artifact_path.parent == receipt_dir,
                        "INVOCATION_WITNESS_MISMATCH")
                try:
                    raw_receipt = read_local(artifact_path, limit=131072)
                    loaded_receipt = media_generation.load_a04_handoff_receipt(artifact_path)
                except (OpportunityError, OSError) as exc:
                    # The adapter has already executed; a missing or unreadable
                    # exact receipt is not a contradiction or permission to try again.
                    if isinstance(exc, OSError) or exc.code == "FILE_IO_ERROR":
                        raise OrchestrationError("A04_RECEIPT_READBACK_UNAVAILABLE") from exc
                    raise
                loaded_receipt = self._validate_a04_receipt(completed, loaded_receipt)
                sidecars = CreativeSidecarStore(local_path(handoff.creative_store_root))
                origin, verified_pkg, _ = sidecars.verify_production_package_lineage(
                    handoff.package_id, handoff.revision, origin_result_digest=handoff.a03_result_digest,
                )
                require(loaded_receipt.job_actor_ref == origin.job.provenance.actor_ref
                        and loaded_receipt.brief_id == verified_pkg.brief_id
                        and loaded_receipt.source_brief_digest == verified_pkg.source_brief_digest
                        and loaded_receipt.selection_id == verified_pkg.selected_concept.selection_id
                        and loaded_receipt.concept_id == verified_pkg.selected_concept.concept_id
                        and loaded_receipt.concept_revision == verified_pkg.selected_concept.revision
                        and loaded_receipt.concept_digest == verified_pkg.selected_concept.concept_digest
                        and loaded_receipt.cycle_job_digest == verified_pkg.lineage.cycle_job_digest
                        and loaded_receipt.cycle_result_digest == verified_pkg.lineage.cycle_result_digest
                        and loaded_receipt.reasoning_receipt_digest == verified_pkg.reasoning_receipt_digest
                        and loaded_receipt.audio_mode == verified_pkg.spec.audio.mode
                        and loaded_receipt.scene_count == len(verified_pkg.spec.scenes)
                        and loaded_receipt.media_target_count == len(verified_pkg.spec.media_targets)
                        and loaded_receipt.rights_status == verified_pkg.rights_status,
                        "INVOCATION_WITNESS_MISMATCH")
            except OrchestrationError:
                raise
            except (ValueError, TypeError, KeyError, OSError):
                raise OrchestrationError("INVOCATION_WITNESS_MISMATCH") from None
            artifact = str(artifact_path)
            expected = {
                "schema_version": "A04LocalInvocation.v1",
                "completed_sha256": completed.sha256,
                "consumer_id": spec.consumer_id,
                "execution_ref": "local:a04:" + spec.idempotency_key,
                "input_ref": handoff.package_ref,
                "input_bytes_sha256": handoff.package_bytes_sha256,
                "output_sha256": spec.output_sha256,
                "artifact_ref": artifact,
                "receiver_receipt_id": loaded_receipt.receipt_id,
                "receiver_receipt_digest": loaded_receipt.digest,
                "media_execution": "NOT_ATTEMPTED",
                "handoff_status": "SOURCE_HANDOFF_VERIFIED",
                "source_sha": self._source_sha,
                "outcome": "SUCCESS",
            }
            require(witness == expected and bytes_digest(raw_receipt) == loaded_receipt.digest,
                    "INVOCATION_WITNESS_MISMATCH")
            receiver_receipt = loaded_receipt
        else:
            handoff = spec.pulse_handoff
            grant = self._grant()
            require(handoff is not None and type(witness) is dict, "INVOCATION_WITNESS_MISMATCH")
            private_dir, export_dir = self._pulse_receiver_dirs(spec.idempotency_key)
            expected_receipt_path = local_path(export_dir / "ProductJourneyReceipt.v1.json")
            expected_evidence_path = local_path(export_dir / "autonomous-offline-evidence.json")
            receiver_auth = self._pulse_receiver_authorization(
                grant,
                attempt=handoff.attempt,
                packet_id=handoff.packet_id,
                packet_sha256=handoff.packet_sha256,
                logical_identity=handoff.logical_identity,
            )
            try:
                require(
                    witness.get("private_dir") == str(private_dir)
                    and witness.get("export_dir") == str(export_dir)
                    and witness.get("artifact_ref") == str(expected_receipt_path)
                    and witness.get("evidence_ref") == str(expected_evidence_path),
                    "INVOCATION_WITNESS_MISMATCH",
                )
                readback = attended_worker.inspect_a04_pulse_handoff(
                    private_dir=str(private_dir),
                    export_dir=str(export_dir),
                    authorization=receiver_auth,
                    packet_path=handoff.packet_ref,
                    a04_receipt_path=handoff.a04_receipt_ref,
                    directive_path=handoff.directive_ref,
                    assets=handoff.assets,
                    rights=handoff.rights,
                    asset_root=handoff.asset_root,
                    source_sha=handoff.source_sha,
                    package_path=handoff.package_ref,
                    a03_result_path=handoff.a03_result_ref,
                )
                checked = self._validate_pulse_receipt_summary(completed, readback, receiver_auth)
                receipt_raw = read_local(expected_receipt_path, limit=131072)
                evidence_raw = read_local(expected_evidence_path, limit=131072)
                parsed_receipt = parse_pulse_contract("ProductJourneyReceipt", receipt_raw).to_dict()
                parsed_evidence = runtime_receipt.parse_autonomous_evidence_packet(evidence_raw)
                require(
                    parsed_receipt["state"] == "WAIT_BRAIN"
                    and parsed_receipt["brain_decision"] is None
                    and parsed_receipt["effect"]["status"] == "NONE"
                    and parsed_receipt["network_calls_performed"] is False
                    and parsed_receipt["external_effects_performed"] is False
                    and parsed_receipt["journey_id"] == handoff.journey_id
                    and parsed_receipt["source_sha"] == handoff.source_sha
                    and parsed_receipt["receipt_sha256"] == checked["receipt_sha256"]
                    and bytes_digest(receipt_raw) == checked["receipt_file_sha256"]
                    and parsed_evidence["evidence_sha256"] == checked["evidence_packet_sha256"]
                    and bytes_digest(evidence_raw) == checked["evidence_file_sha256"]
                    and parsed_evidence["human_attended"] is False
                    and parsed_evidence["q4_technical_qa"]["qa_ref"] == checked["q4_qa_ref"]
                    and parsed_evidence["q4_technical_qa"]["qa_sha256"] == checked["q4_qa_sha256"],
                    "INVOCATION_WITNESS_MISMATCH",
                )
            except OrchestrationError:
                raise
            except (ValueError, TypeError, KeyError, OSError):
                raise OrchestrationError("INVOCATION_WITNESS_MISMATCH") from None
            artifact = str(expected_receipt_path)
            expected = {
                "schema_version": "A04PulseLocalInvocation.v1",
                "completed_sha256": completed.sha256,
                "consumer_id": spec.consumer_id,
                "execution_ref": "local:pulse:" + spec.idempotency_key,
                "input_ref": handoff.packet_ref,
                "input_bytes_sha256": handoff.packet_bytes_sha256,
                "output_sha256": spec.output_sha256,
                "artifact_ref": artifact,
                "evidence_ref": str(expected_evidence_path),
                "private_dir": str(private_dir),
                "export_dir": str(export_dir),
                "packet_id": handoff.packet_id,
                "logical_identity": handoff.logical_identity,
                "a04_receipt_id": handoff.a04_receipt_id,
                "journal_id": checked["journal_id"],
                "journal_checkpoint": checked["journal_checkpoint"],
                "media_artifact_sha256": checked["artifact_sha256"],
                "q4_qa_ref": checked["q4_qa_ref"],
                "q4_qa_sha256": checked["q4_qa_sha256"],
                "receiver_receipt_sha256": checked["receipt_sha256"],
                "receiver_receipt_file_sha256": checked["receipt_file_sha256"],
                "receiver_evidence_sha256": checked["evidence_packet_sha256"],
                "receiver_evidence_file_sha256": checked["evidence_file_sha256"],
                "state": "WAIT_BRAIN",
                "intake_mode": "AUTONOMOUS_OFFLINE_LOCAL",
                "human_attended": False,
                "source_sha": self._source_sha,
                "outcome": "SUCCESS",
            }
            require(witness == expected, "INVOCATION_WITNESS_MISMATCH")
            receiver_receipt = checked
        receipt = ProductionStageReceipt(spec=spec, completed_sha256=completed.sha256,
            output_sha256=spec.output_sha256, consumer_id=spec.consumer_id,
            receipt_ref="local:receipt:" + spec.idempotency_key, execution_ref=witness["execution_ref"],
            provenance=replace(spec.provenance, actor_ref=spec.consumer_id), consumer_executed=True,
            outcome="SUCCESS", artifact_ref=artifact)
        event = ProductionStageDispatched(spec=spec, completed_sha256=completed.sha256,
            receipt=receipt, receipt_sha256=receipt.sha256, dispatch_ref=witness["execution_ref"])
        if row["dispatched"] is None:
            db.execute("UPDATE outbox SET state='SUCCESS',dispatched=?,reason=NULL WHERE key=?",
                       (canonical_bytes(event.to_dict()).decode("utf-8"), spec.idempotency_key))
            self._journal(db, spec.idempotency_key, receipt.schema_version, receipt.to_dict())
        else:
            require(ProductionStageDispatched.from_dict(json.loads(row["dispatched"])) == event,
                    "DISPATCH_RECEIPT_BINDING")
            if spec.direct_handoff is not None:
                records = db.execute("SELECT body FROM journal WHERE key=? AND kind=?",
                                     (spec.idempotency_key, receipt.schema_version)).fetchall()
                require(len(records) == 1 and json.loads(records[0]["body"]) == receipt.to_dict(),
                        "DISPATCH_RECEIPT_BINDING")
        return DispatchResult(status="SUCCESS", accepted_consumer=spec.consumer_id, event=event,
                              completed=completed, receiver_receipt=receiver_receipt)

    def dispatch_local(self, key: str) -> DispatchResult:
        """At-least-once delivery; owner assumptions require their protected caller."""
        return self._dispatch_local(key)

    def _dispatch_owner_assumption(self, key: str, *, approval_sha256: str, native_run_sha256: str,
                                   revalidate) -> DispatchResult:
        """Private exact HostOps route; never expose in generic dispatch or recovery."""
        require(callable(revalidate), "A10_OWNER_ASSUMPTION_AUTHORITY")
        return self._dispatch_local(key, _assumption_scope=(approval_sha256, native_run_sha256, revalidate))

    def _dispatch_local(self, key: str, *, _assumption_scope=None, _direct_assumption=False) -> DispatchResult:
        self._grant()
        def reprove_assumption(completed):
            if completed.spec.stage_id != _OWNER_ASSUMPTION_STAGE:
                require(_assumption_scope is None and not _direct_assumption, "A10_OWNER_ASSUMPTION_AUTHORITY")
                return
            if completed.spec.provenance.actor_ref == _DIRECT_OWNER_ASSUMPTION_ACTOR:
                require(_direct_assumption and _assumption_scope is None
                        and self._verified_assumption_source(completed)["schema_version"] == _DIRECT_OWNER_ASSUMPTION,
                        "A10_OWNER_ASSUMPTION_AUTHORITY")
                return
            require(not _direct_assumption and _assumption_scope is not None, "A10_OWNER_ASSUMPTION_AUTHORITY")
            approval, native_run, revalidate = _assumption_scope
            original = self._verified_assumption_source(completed)
            require((original["approval_sha256"], original["native_run_sha256"]) == (approval, native_run),
                    "A10_OWNER_ASSUMPTION_AUTHORITY")
            revalidate()
        a03_readback = None
        a04_readback = None
        try:
            with self._database() as db:
                row = db.execute("SELECT * FROM outbox WHERE key=?", (key,)).fetchone()
                require(row is not None, "COMPLETED_NOT_FOUND")
                completed = ProductionStageCompleted.from_dict(json.loads(row["completed"]))
                require(row["key"] == completed.spec.idempotency_key, "LOCAL_COMPLETION_BINDING")
                require(type(row["attempts"]) is int and 0 <= row["attempts"] <= 3, "RETRY_BOUND")
                self._authorize_completed(completed)
                reprove_assumption(completed)
                if completed.spec.direct_handoff is not None:
                    from . import direct_local_lifecycle
                    direct_local_lifecycle.require_completed_journal(db, completed)
                if row["witness"] is not None:
                    if completed.spec.local_handoff is not None:
                        a03_readback = completed
                    elif completed.spec.package_handoff is not None:
                        a04_readback = completed
                    return self._finish_local(db, row, completed)
                if row["state"] == "RUNNING":
                    state = "UNKNOWN" if row["lease_until"] <= time.time() else "RUNNING"
                    if state == "UNKNOWN":
                        db.execute("UPDATE outbox SET state='UNKNOWN',reason='UNRESOLVED_INVOCATION' WHERE key=?", (key,))
                        self._journal(db, key, "UNKNOWN", {"reason": "UNRESOLVED_INVOCATION"})
                    return DispatchResult(status=state, completed=completed, reason="UNRESOLVED_INVOCATION")
                if row["state"] in ("UNKNOWN", "FAILED"):
                    return DispatchResult(status=row["state"], completed=completed, reason=row["reason"])
                require(row["state"] in ("PENDING", "RETRY_SAFE"), "JOURNAL_STATE_INVALID")
                attempts = row["attempts"] + 1
                try:
                    raw = self._verified_input(completed)
                except (ValueError, TypeError, KeyError, OSError, RecursionError) as exc:
                    # Missing local files may be restored safely: no invocation has
                    # been reserved. Integrity/contract failures are terminal.
                    safe = isinstance(exc, OSError) or getattr(exc, "code", None) == "FILE_IO_ERROR"
                    state = "RETRY_SAFE" if safe and attempts < self._max_attempts else "FAILED"
                    reason = "INPUT_UNAVAILABLE" if safe else "INPUT_REJECTED"
                    db.execute("UPDATE outbox SET state=?,attempts=?,reason=? WHERE key=?", (state, attempts, reason, key))
                    self._journal(db, key, state, {"reason": reason, "attempt": attempts})
                    return DispatchResult(status=state, completed=completed, reason=reason)
                is_a04 = completed.spec.package_handoff is not None
                is_pulse = completed.spec.pulse_handoff is not None
                is_direct = completed.spec.direct_handoff is not None
                prefix = "local:direct:" if is_direct else ("local:pulse:" if is_pulse else ("local:a04:" if is_a04 else "local:a03:"))
                execution_ref = prefix + key
                db.execute("UPDATE outbox SET state='RUNNING',attempts=?,lease_until=? WHERE key=?",
                           (attempts, time.time() + self._lease_seconds, key))
                dispatched = ProductionStageDispatched(spec=completed.spec, completed_sha256=completed.sha256,
                    receipt=None, receipt_sha256=None, phase="DISPATCHED", dispatch_ref=execution_ref)
                self._journal(db, key, dispatched.schema_version, dispatched.to_dict())
                self._journal(db, key, "ProductionDispatchAttempt.v1", {
                    "attempt": attempts, "execution_ref": execution_ref,
                    "completed_sha256": completed.sha256, "status": "RUNNING"})
        except (OrchestrationError, OpportunityError, OSError) as exc:
            if a04_readback is not None:
                return self._unresolved_a04_receipt_readback(a04_readback, exc)
            if a03_readback is not None:
                return self._unresolved_a03_readback(a03_readback, exc)
            raise
        # Reservation is committed before entering the actual local function.
        try:
            self._authorize_completed(completed)
            reprove_assumption(completed)
            if is_direct:
                from . import direct_local_lifecycle
                witness = direct_local_lifecycle.invoke(self, completed, raw)
            elif is_pulse:
                witness = self._invoke_pulse(completed, raw)
            elif is_a04:
                witness = self._invoke_a04(completed, raw)
            else:
                witness = self._invoke_a03(completed, raw)
        except Exception:
            # Once the dispatch reservation is committed, even a ValueError or
            # malformed receiver response can occur after the consumer wrote its
            # artifact. Only the pre-invocation validation above can mark a
            # deterministic FAILED; never assume no effect or blindly retry.
            with self._database() as db:
                db.execute("UPDATE outbox SET state='UNKNOWN',reason='RECEIVER_UNRESOLVED' WHERE key=?", (key,))
                self._journal(db, key, "UNKNOWN", {"reason": "RECEIVER_UNRESOLVED"})
            return DispatchResult(status="UNKNOWN", completed=completed, reason="RECEIVER_UNRESOLVED")
        witness_kind = (
            "DirectLocalInvocation.v1" if is_direct else ("A04PulseLocalInvocation.v1" if is_pulse
            else ("A04LocalInvocation.v1" if is_a04 else "A03LocalInvocation.v1"))
        )
        try:
            with self._database() as db:
                db.execute("UPDATE outbox SET witness=? WHERE key=?",
                           (canonical_bytes(witness).decode("utf-8"), key))
                self._journal(db, key, witness_kind, witness)
            # Separate commit makes crash-after-invocation / before-receipt resumable.
            with self._database() as db:
                row = db.execute("SELECT * FROM outbox WHERE key=?", (key,)).fetchone()
                return self._finish_local(db, row, completed)
        except (OrchestrationError, OpportunityError, OSError) as exc:
            if completed.spec.local_handoff is not None:
                return self._unresolved_a03_readback(completed, exc)
            if completed.spec.package_handoff is not None:
                return self._unresolved_a04_receipt_readback(completed, exc)
            raise

    @staticmethod
    def _unresolved_a04_receipt_readback(completed: ProductionStageCompleted, exc: Exception) -> DispatchResult:
        # Only the rollback of an exact witnessed receipt read can reach this
        # branch. Leave the outbox and the receiver witness intact for readback.
        if isinstance(exc, OrchestrationError) and str(exc) == "A04_RECEIPT_READBACK_UNAVAILABLE":
            return DispatchResult(status="UNKNOWN", completed=completed, reason="RECEIVER_STATUS_UNAVAILABLE")
        raise exc

    @classmethod
    def _unresolved_a03_readback(cls, completed: ProductionStageCompleted, exc: Exception) -> DispatchResult:
        # _database() has already rolled back. Its record-error wrapper must
        # not hide a typed ordinary file read failure in this witnessed path.
        underlying = exc.__context__
        wrapped_read_failure = (isinstance(exc, OrchestrationError)
                                and str(exc) == "JOURNAL_RECORD_INVALID"
                                and isinstance(underlying, OpportunityError)
                                and underlying.code == "FILE_IO_ERROR")
        if wrapped_read_failure or cls._a03_readback_issue(exc) == "RECEIVER_STATUS_UNAVAILABLE":
            return DispatchResult(status="UNKNOWN", completed=completed,
                                  reason="RECEIVER_STATUS_UNAVAILABLE")
        # Grant and path denials still take precedence over reconciliation.
        if isinstance(exc, OrchestrationError) and str(exc) in {
                "LOCAL_AUTHORIZATION_REQUIRED", "SOURCE_SHA_MISMATCH", "STATE_DIR_REQUIRED",
                "ROUTE_NOT_AUTHORIZED", "LOCAL_ROUTE_MISMATCH"}:
            raise exc
        path_failure = exc if isinstance(exc, OpportunityError) else underlying
        if isinstance(path_failure, OpportunityError) and path_failure.code in {
                "UNSAFE_PATH", "PATH_TRAVERSAL", "PATH_LINK_NOT_ALLOWED",
                "PATH_PARENT_NOT_DIRECTORY", "RESEARCH_CAPTURE_PATH_INVALID",
                "LEDGER_NOT_REGULAR_FILE", "LEDGER_SIDECAR_UNSAFE"}:
            raise path_failure from None
        # A rejected recheck cannot attest success or prove the invocation
        # never happened. Creative/schema ValueErrors are rolled back by
        # _database() as JOURNAL_RECORD_INVALID and keep their cause.
        if isinstance(exc, (OrchestrationError, OpportunityError)):
            raise OrchestrationError("A03_WITNESS_RECONCILIATION_REQUIRED") from exc
        raise exc

    @staticmethod
    def _a03_readback_issue(exc: Exception) -> str | None:
        """Classify only an already authorized local A03 state read."""
        unavailable = "RECEIVER_STATUS_UNAVAILABLE"
        reconcile = "A03_WITNESS_RECONCILIATION_REQUIRED"
        if isinstance(exc, OSError) or isinstance(exc, OpportunityError) and exc.code == "FILE_IO_ERROR":
            return unavailable
        if not isinstance(exc, OrchestrationError):
            return None
        if str(exc) in ("JOURNAL_UNAVAILABLE", "JOURNAL_INVALID"):
            cause = exc.__cause__ or exc.__context__
            code = getattr(cause, "sqlite_errorcode", None)
            if isinstance(cause, sqlite3.Error) and isinstance(code, int) and (code & 0xff) in (
                    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_IOERR,
                    sqlite3.SQLITE_FULL, sqlite3.SQLITE_CANTOPEN):
                return unavailable
            return reconcile
        if str(exc) in ("JOURNAL_SCHEMA_VERSION", "JOURNAL_RECORD_INVALID", reconcile):
            return reconcile
        return None

    def resume_local(self) -> tuple[DispatchResult, ...]:
        """Resume this caller's bounded journey/cycle; never run another grant."""
        grant = self._grant()
        if grant.route_id == "a10-m05-to-a03" and not local_path(self._state_dir / "production.sqlite").exists():
            return ()
        base_slot = self._base_slot(grant)
        with self._database() as db:
            if grant.route_id in ("a03-to-a04", "a04-to-pulse-offline"):
                keys = [row[0] for row in db.execute(
                    "SELECT key FROM outbox WHERE slot LIKE ? ORDER BY rowid", (base_slot + ":%",),
                )]
            elif grant.route_id == "a10-m05-to-a03":
                keys = []
                for row in db.execute("SELECT key,completed FROM outbox WHERE slot=?", (base_slot,)):
                    completed = ProductionStageCompleted.from_dict(json.loads(row["completed"]))
                    if completed.spec.stage_id != _OWNER_ASSUMPTION_STAGE:
                        keys.append(row["key"])
            else:
                keys = [row[0] for row in db.execute("SELECT key FROM outbox WHERE slot=?", (base_slot,))]
        return tuple(self.dispatch_local(key) for key in keys)

    def _brain_decision_cut(self, name: str) -> None:
        """Named crash-window cut for BrainDecision.v1 intake tests; no fault switches."""

    def _pulse_brain_decision_dir(self, key: str) -> Path:
        return local_path(self._state_dir / "pulse-brain-decisions" / key[:32])

    @staticmethod
    def _seal_brain_accepted_receipt(directive, accepted_snapshot, *, decision_contract=None):
        """Seal post-decision B0.1 ProductJourneyReceipt.v1 without mutating B0.1 schema."""
        if accepted_snapshot.state == PulseState.READY_FOR_HUMAN_RELEASE:
            require(
                accepted_snapshot.brain_decision is not None
                and accepted_snapshot.effect_status == "NONE",
                "BRAIN_ACCEPTED_SNAPSHOT_REQUIRED",
            )
            decision = accepted_snapshot.brain_decision.to_dict()
        else:
            require(
                accepted_snapshot.state in {PulseState.HOLD, PulseState.STOPPED}
                and decision_contract is not None
                and accepted_snapshot.effect_status == "NONE",
                "BRAIN_ACCEPTED_SNAPSHOT_REQUIRED",
            )
            decision = decision_contract.to_dict()
        value = directive.to_dict()
        fixture = any(p.evidence_type == "SYNTHETIC_FIXTURE" for p in accepted_snapshot.evidence)
        evidence_type = "SYNTHETIC_FIXTURE" if fixture else "HUMAN_SUPPLIED"
        actor_ref = "fixture:a04-pulse-offline" if fixture else "human:a04-pulse-offline"
        sealed = seal_pulse_contract("ProductJourneyReceipt", {
            "schema_version": "ProductJourneyReceipt.v1",
            **{k: value[k] for k in ("journey_id", "source_sha", "directive_version", "directive_sha256", "scope")},
            "state": accepted_snapshot.state.value,
            "brain_decision": {"ref": decision["decision_id"], "sha256": decision["decision_sha256"]},
            "owner_evidence_refs": [asdict(p) for p in accepted_snapshot.evidence],
            "effect": {
                "status": "NONE",
                "idempotency_key": None,
                "request_sha256": None,
                "receipt": None,
            },
            "network_calls_performed": False,
            "external_effects_performed": False,
            "authorization": pulse_draft_authorization(),
            "provenance": {
                "evidence_type": evidence_type,
                "actor": "FIXTURE" if fixture else "HUMAN",
                "actor_ref": actor_ref,
                "source_ref": "directive:" + value["directive_sha256"],
                "source_sha": value["source_sha"],
            },
        })
        return parse_pulse_contract("ProductJourneyReceipt", sealed.raw)

    def _load_completed_pulse_stage(
        self, key: str, *, readonly: bool = False,
    ) -> tuple[ProductionStageCompleted, dict, Path, Path]:
        grant = self._grant()
        require(grant.route_id == "a04-to-pulse-offline", "LOCAL_ROUTE_MISMATCH")
        require(type(key) is str and len(key) > 0, "COMPLETED_NOT_FOUND")
        cm = self._read_database() if readonly else self._database()
        with cm as db:
            row = db.execute("SELECT * FROM outbox WHERE key=?", (key,)).fetchone()
            require(row is not None, "COMPLETED_NOT_FOUND")
            completed = ProductionStageCompleted.from_dict(json.loads(row["completed"]))
            require(row["key"] == completed.spec.idempotency_key, "LOCAL_COMPLETION_BINDING")
            self._authorize_completed(completed)
            require(
                row["state"] == "SUCCESS"
                and row["witness"] is not None
                and row["dispatched"] is not None,
                "PULSE_WAIT_BRAIN_NOT_COMMITTED",
            )
            witness = json.loads(row["witness"])
        require(type(witness) is dict and witness.get("schema_version") == "A04PulseLocalInvocation.v1",
                "INVOCATION_WITNESS_MISMATCH")
        private_dir, export_dir = self._pulse_receiver_dirs(key)
        expected_receipt_path = local_path(export_dir / "ProductJourneyReceipt.v1.json")
        expected_evidence_path = local_path(export_dir / "autonomous-offline-evidence.json")
        require(
            witness.get("completed_sha256") == completed.sha256
            and witness.get("private_dir") == str(private_dir)
            and witness.get("export_dir") == str(export_dir)
            and witness.get("artifact_ref") == str(expected_receipt_path)
            and witness.get("evidence_ref") == str(expected_evidence_path),
            "INVOCATION_WITNESS_MISMATCH",
        )
        return completed, witness, private_dir, export_dir

    @staticmethod
    def _correlated_chat_ref(observation: ProjectAssistantObservation) -> str:
        if observation.chat_url is not None:
            require(type(observation.chat_url) is str, "BRAIN_CHAT_MISMATCH")
            match = _CANONICAL_CHAT_URL_RE.fullmatch(observation.chat_url)
            require(match is not None, "BRAIN_CHAT_MISMATCH")
            return f"chat:chatgpt:{match.group(1)}"
        require(
            type(observation.turn_ref) is str
            and re.fullmatch(r"[0-9a-zA-Z._-]{1,64}", observation.turn_ref) is not None,
            "BRAIN_CHAT_MISMATCH",
        )
        return f"chat:localui:{observation.turn_ref}"

    @staticmethod
    def _observation_local_correlation(
        observation: ProjectAssistantObservation,
        *,
        chat_ref: str | None = None,
        code: str = "WAKEHUB_CORRELATED_OBSERVATION_INVALID",
    ) -> dict:
        correlation = {
            "document": observation.document,
            "turn_ref": observation.turn_ref,
            "chat_url": observation.chat_url,
            "assistant_sha256": observation.assistant_sha256,
        }
        validate_local_correlation(correlation, chat_ref=chat_ref, code=code)
        return correlation

    @classmethod
    def build_wakehub_correlated_brain_decision(
        cls,
        live_request: dict,
        *,
        observation: ProjectAssistantObservation,
    ) -> tuple[bytes, LocalBrainDecisionInput]:
        """Construct canonical BrainDecision.v1 + LocalBrainDecisionInput from verified local observation."""
        require(
            isinstance(observation, ProjectAssistantObservation)
            and observation.verified_by_doorbell,
            "WAKEHUB_CORRELATED_OBSERVATION_REQUIRED",
        )
        require(
            type(observation.assistant_bytes) is bytes
            and bytes_digest(observation.assistant_bytes) == observation.assistant_sha256
            and observation.request_sha256 == live_request["request_sha256"],
            "BRAIN_EVIDENCE_REQUEST_MISMATCH",
        )
        try:
            decision_val, rationale_val, raw_bytes, raw_sha = parse_pulse_assistant_response(
                observation.assistant_bytes.decode("utf-8"),
                expected_request_sha256=live_request["request_sha256"],
                expected_reservation_id=observation.reservation_id,
            )
        except (UnicodeError, ValueError):
            raise OrchestrationError("BRAIN_DECISION_INVALID") from None
        require(
            decision_val == observation.decision
            and rationale_val == observation.rationale
            and raw_bytes == observation.assistant_bytes
            and raw_sha == observation.assistant_sha256,
            "BRAIN_DECISION_INVALID",
        )
        chat_ref = cls._correlated_chat_ref(observation)
        cls._observation_local_correlation(
            observation, chat_ref=chat_ref, code="BRAIN_DECISION_INVALID",
        )
        decision_id = "decision:pulse-" + digest([
            live_request["request_sha256"],
            observation.reservation_id,
            decision_val,
            bytes_digest(rationale_val.encode("utf-8")),
            chat_ref,
        ])[:32]
        body = {
            "schema_version": "BrainDecision.v1",
            "journey_id": live_request["journey_id"],
            "source_sha": live_request["source_sha"],
            "directive_version": live_request["directive_version"],
            "directive_sha256": live_request["directive_sha256"],
            "scope": live_request["scope"],
            "decision_id": decision_id,
            "decision": decision_val,
            "review_scope": "DIRECTIVE_ONLY",
            "channel": "CURRENT_CHATGPT_CHAT",
            "chat_ref": chat_ref,
            "receipt_ref": live_request["receipt_ref"],
            "rationale": rationale_val,
            "authorization": pulse_draft_authorization(),
            "provenance": {
                "actor": "CHATGPT_BRAIN",
                "evidence_type": "UNKNOWN",
                "actor_ref": "brain:wakehub-correlated-local",
                "source_ref": "wakehub:" + observation.reservation_id,
                "source_sha": live_request["source_sha"],
            },
        }
        sealed = seal_pulse_contract("BrainDecision", body)
        decision_input = LocalBrainDecisionInput(
            decision_bytes=sealed.raw,
            origin_ref="wakehub-correlated:" + observation.reservation_id,
            origin_kind="WAKEHUB_CORRELATED_LOCAL",
            chat_ref=chat_ref,
            evidence_request_sha256=live_request["request_sha256"],
            observation=observation,
        )
        return sealed.raw, decision_input

    @classmethod
    def discover_committed_pulse_wait_brain(
        cls,
        *,
        state_dir: str | Path,
        authorization_ref: str,
        include_decided: bool = False,
        pulse_key: str | None = None,
    ) -> tuple[PulseWaitBrainCandidate, ...]:
        """Read-only enumeration of genuine committed A04->PULSE SUCCESS outbox rows for one state_dir.

        Never creates production.sqlite, never scans recursively, and never enrolls
        rows whose recorded route authorization_ref differs from the explicit owner scope.
        An unresolved/corrupt row is skipped without blocking independent eligible journeys.
        """
        _text(authorization_ref)
        resolved_dir = local_path(state_dir)
        repo = Path(__file__).resolve().parents[3]
        require(resolved_dir != repo and repo not in resolved_dir.parents, "STATE_DIR_REQUIRED")
        if not resolved_dir.exists():
            return ()
        require(resolved_dir.is_dir(), "STATE_DIR_REQUIRED")
        db_file = resolved_dir / "production.sqlite"
        if not db_file.exists():
            return ()
        db_path = ledger_path(db_file, create=False)
        try:
            db = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            return ()
        db.row_factory = sqlite3.Row
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version != 1:
                return ()
            has_outbox = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outbox'"
            ).fetchone()
            if has_outbox is None:
                return ()
            query = (
                "SELECT key, completed, witness, dispatched FROM outbox "
                "WHERE state='SUCCESS'"
            )
            params = ()
            if pulse_key is not None:
                query += " AND key=?"
                params = (pulse_key,)
            if not include_decided:
                # This is only a negative admission filter: an existing intake
                # row for this exact key cannot yield NO_DECISION. Never treat
                # row presence as a valid accepted receipt or reconcile it here.
                # Eligible rows still undergo the full journal/lineage check.
                query += (
                    " AND NOT EXISTS (SELECT 1 FROM journal j WHERE j.key=outbox.key"
                    " AND j.kind IN ('BrainDecisionIntakeReserved.v1', 'BrainDecisionAccepted.v1'))"
                )
            rows = db.execute(query + " ORDER BY rowid", params).fetchall()
        except sqlite3.Error:
            return ()
        finally:
            db.close()

        found: list[PulseWaitBrainCandidate] = []
        for row in rows:
            try:
                if row["witness"] is None or row["dispatched"] is None:
                    continue
                completed = ProductionStageCompleted.from_dict(json.loads(row["completed"]))
                spec = completed.spec
                handoff = spec.pulse_handoff
                if (
                    handoff is None
                    or row["key"] != spec.idempotency_key
                    or spec.stage_id != "A04.pulse_handoff"
                    or spec.route_id != "a04-to-pulse-offline"
                    or spec.authorization.scope != "SOURCE_ONLY_LOCAL"
                    or spec.authorization.authorization_ref != authorization_ref
                ):
                    continue
                grant = LocalAuthorization(
                    journey_id=handoff.journey_id,
                    cycle_id=handoff.cycle_id,
                    job_id=handoff.job_id,
                    source_sha=handoff.source_sha,
                    authorization_ref=authorization_ref,
                    route_id="a04-to-pulse-offline",
                    scope="SOURCE_ONLY_LOCAL",
                )
                owner = cls(
                    state_dir=resolved_dir,
                    source_sha=handoff.source_sha,
                    local_authorization=grant,
                )
                checked_completed, witness, private_dir, export_dir = owner._load_completed_pulse_stage(
                    row["key"], readonly=True,
                )
                if checked_completed != completed:
                    continue
                common_kwargs = owner._pulse_wait_brain_kwargs(checked_completed)
                directive, _, _, _, live_request_raw = attended_worker.load_a04_pulse_wait_brain_snapshot(
                    private_dir=str(private_dir),
                    export_dir=str(export_dir),
                    **common_kwargs,
                )
                live_request = runtime_receipt.parse_brain_review_evidence_request(live_request_raw)
                owner._verify_request_matches_witness(live_request, witness, handoff)
                # The exact snapshot and witness were already verified above.
                # Inspect the durable decision against that same read-only input,
                # without reopening and fully re-verifying the media/source again.
                decision_state = owner._inspect_verified_pulse_brain_decision(
                    row["key"], checked_completed, live_request,
                )
                if not include_decided and decision_state.status != "NO_DECISION":
                    continue
                freeform = directive.to_dict()["creative"]["freeform"]
                found.append(PulseWaitBrainCandidate(
                    pulse_key=row["key"],
                    journey_id=handoff.journey_id,
                    cycle_id=handoff.cycle_id,
                    job_id=handoff.job_id,
                    attempt=handoff.attempt,
                    source_sha=handoff.source_sha,
                    logical_identity=handoff.logical_identity,
                    directive_version=handoff.directive_version,
                    directive_sha256=handoff.directive_sha256,
                    directive_freeform=freeform,
                    request_sha256=live_request["request_sha256"],
                    request_raw=live_request_raw,
                    request_data=live_request,
                    decision_state=decision_state,
                    grant=grant,
                ))
            except Exception:
                continue
        return tuple(found)

    @classmethod
    def open_committed_pulse_wait_brain(
        cls,
        *,
        state_dir: str | Path,
        authorization_ref: str,
        pulse_key: str | None = None,
        request_sha256: str | None = None,
    ) -> tuple[ProductionPipelineOrchestrator, PulseWaitBrainCandidate] | None:
        """Open a single verified committed W2 WAIT_BRAIN owner + candidate by key/request digest."""
        require(pulse_key is not None or request_sha256 is not None, "COMPLETED_NOT_FOUND")
        matches = [
            cand for cand in cls.discover_committed_pulse_wait_brain(
                state_dir=state_dir,
                authorization_ref=authorization_ref,
                include_decided=True,
                pulse_key=pulse_key,
            )
            if (pulse_key is None or cand.pulse_key == pulse_key)
            and (request_sha256 is None or cand.request_sha256 == request_sha256)
        ]
        if len(matches) != 1:
            return None
        cand = matches[0]
        owner = cls(
            state_dir=local_path(state_dir),
            source_sha=cand.source_sha,
            local_authorization=cand.grant,
        )
        return owner, cand

    def _pulse_wait_brain_kwargs(self, completed: ProductionStageCompleted) -> dict:
        grant = self._grant()
        handoff = completed.spec.pulse_handoff
        require(handoff is not None, "LOCAL_ROUTE_MISMATCH")
        receiver_auth = self._pulse_receiver_authorization(
            grant,
            attempt=handoff.attempt,
            packet_id=handoff.packet_id,
            packet_sha256=handoff.packet_sha256,
            logical_identity=handoff.logical_identity,
        )
        return {
            "authorization": receiver_auth,
            "packet_path": handoff.packet_ref,
            "a04_receipt_path": handoff.a04_receipt_ref,
            "directive_path": handoff.directive_ref,
            "assets": handoff.assets,
            "rights": handoff.rights,
            "asset_root": handoff.asset_root,
            "source_sha": handoff.source_sha,
            "package_path": handoff.package_ref,
            "a03_result_path": handoff.a03_result_ref,
        }

    @staticmethod
    def _verify_request_matches_witness(request_data: dict, witness: dict, handoff: A04PulseHandoff) -> None:
        require(
            request_data["journey_id"] == handoff.journey_id
            and request_data["source_sha"] == handoff.source_sha
            and request_data["packet_id"] == handoff.packet_id == witness.get("packet_id")
            and request_data["packet_sha256"] == handoff.packet_sha256
            and request_data["logical_identity"] == handoff.logical_identity == witness.get("logical_identity")
            and request_data["a04_receipt_id"] == handoff.a04_receipt_id == witness.get("a04_receipt_id")
            and request_data["a04_receipt_digest"] == handoff.a04_receipt_digest
            and request_data["receipt_sha256"] == witness.get("receiver_receipt_sha256")
            and request_data["receipt_file_sha256"] == witness.get("receiver_receipt_file_sha256")
            and request_data["autonomous_evidence_sha256"] == witness.get("receiver_evidence_sha256")
            and request_data["autonomous_evidence_file_sha256"] == witness.get("receiver_evidence_file_sha256")
            and request_data["local_artifact"]["artifact_sha256"] == witness.get("media_artifact_sha256")
            and request_data["q4_technical_qa"]["qa_ref"] == witness.get("q4_qa_ref")
            and request_data["q4_technical_qa"]["qa_sha256"] == witness.get("q4_qa_sha256")
            and request_data["journal_checkpoint"] == witness.get("journal_checkpoint")
            and request_data["journal_checkpoint"]["journal_id"] == witness.get("journal_id"),
            "BRAIN_EVIDENCE_WITNESS_MISMATCH",
        )

    def build_pulse_brain_evidence_request(
        self,
        key: str,
        *,
        expected_generation: int | None = None,
    ) -> bytes:
        """Build a bounded, sanitized BrainReviewEvidenceRequest.v1 from a W2 WAIT_BRAIN stage."""
        completed, witness, private_dir, export_dir = self._load_completed_pulse_stage(key, readonly=True)
        common_kwargs = self._pulse_wait_brain_kwargs(completed)
        try:
            request_raw = attended_worker.build_a04_pulse_brain_evidence_request(
                private_dir=str(private_dir),
                export_dir=str(export_dir),
                expected_generation=expected_generation,
                **common_kwargs,
            )
            parsed = runtime_receipt.parse_brain_review_evidence_request(request_raw)
            self._verify_request_matches_witness(parsed, witness, completed.spec.pulse_handoff)
            return request_raw
        except OrchestrationError:
            raise
        except (ValueError, TypeError, KeyError, OSError):
            raise OrchestrationError("BRAIN_EVIDENCE_REQUEST_HOLD") from None

    @staticmethod
    def _brain_verdict_state(decision_value: str) -> Literal["READY_FOR_HUMAN_RELEASE", "HOLD", "STOPPED"]:
        mapping: dict[str, Literal["READY_FOR_HUMAN_RELEASE", "HOLD", "STOPPED"]] = {
            "APPROVE_DIRECTIVE": "READY_FOR_HUMAN_RELEASE",
            "REVISE": "HOLD",
            "HOLD": "HOLD",
            "STOP": "STOPPED",
        }
        require(decision_value in mapping, "BRAIN_DECISION_INVALID")
        return mapping[decision_value]

    @staticmethod
    def _brain_verdict_status(
        decision_value: str,
    ) -> Literal["BRAIN_ACCEPTED", "BRAIN_REVISION_REQUESTED", "BRAIN_HELD", "BRAIN_STOPPED"]:
        mapping: dict[
            str,
            Literal["BRAIN_ACCEPTED", "BRAIN_REVISION_REQUESTED", "BRAIN_HELD", "BRAIN_STOPPED"],
        ] = {
            "APPROVE_DIRECTIVE": "BRAIN_ACCEPTED",
            "REVISE": "BRAIN_REVISION_REQUESTED",
            "HOLD": "BRAIN_HELD",
            "STOP": "BRAIN_STOPPED",
        }
        require(decision_value in mapping, "BRAIN_DECISION_INVALID")
        return mapping[decision_value]

    @staticmethod
    def _brain_verdict_reason(decision_value: str, mode: Literal["fresh", "replay", "persisted"]) -> str:
        if decision_value == "APPROVE_DIRECTIVE":
            return {
                "fresh": "BRAIN_ACCEPTED",
                "replay": "BRAIN_ACCEPTED_IDEMPOTENT_REPLAY",
                "persisted": "BRAIN_ACCEPTED_PERSISTED",
            }[mode]
        if decision_value == "REVISE":
            return "REVISION_INPUT_REQUIRED"
        if decision_value == "HOLD":
            return {
                "fresh": "BRAIN_DECISION_HOLD",
                "replay": "BRAIN_DECISION_HOLD_IDEMPOTENT_REPLAY",
                "persisted": "BRAIN_DECISION_HOLD_PERSISTED",
            }[mode]
        if decision_value == "STOP":
            return {
                "fresh": "BRAIN_DECISION_STOP",
                "replay": "BRAIN_DECISION_STOP_IDEMPOTENT_REPLAY",
                "persisted": "BRAIN_DECISION_STOP_PERSISTED",
            }[mode]
        raise OrchestrationError("BRAIN_DECISION_INVALID")

    def _build_brain_revision_route(
        self,
        handoff: A04PulseHandoff,
        decision: dict,
        live_request: dict,
    ) -> dict:
        """Build verified revision route metadata from persisted A03 package/result lineage."""
        parent_package_digest: str | None = None
        cycle_job_digest: str | None = None
        cycle_result_digest: str | None = None
        a03_result_digest: str | None = None
        if handoff.package_ref is not None:
            pkg_path = local_path(handoff.package_ref)
            pkg_dict, pkg_raw = self._read_canonical_json(pkg_path)
            pkg = A03CreativeProductionPackage.from_dict(pkg_dict)
            require(
                pkg.package_id == handoff.package_id
                and pkg.revision == handoff.package_revision
                and bytes_digest(pkg_raw) == pkg.digest,
                "BRAIN_REVISION_LINEAGE_MISMATCH",
            )
            parent_package_digest = pkg.digest
            cycle_job_digest = pkg.lineage.cycle_job_digest
            cycle_result_digest = pkg.lineage.cycle_result_digest
        if handoff.a03_result_ref is not None:
            res_path = local_path(handoff.a03_result_ref)
            res_dict, res_raw = self._read_canonical_json(res_path)
            prod_res = A03CreativeProductionResult.from_dict(res_dict)
            require(
                bytes_digest(res_raw) == prod_res.digest
                and prod_res.job.journey_id == handoff.journey_id
                and prod_res.job.cycle_id == handoff.cycle_id
                and prod_res.job.job_id == handoff.job_id,
                "BRAIN_REVISION_LINEAGE_MISMATCH",
            )
            a03_result_digest = prod_res.digest
            if parent_package_digest is not None and prod_res.package is not None:
                require(
                    prod_res.package.package_id == handoff.package_id,
                    "BRAIN_REVISION_LINEAGE_MISMATCH",
                )
        return {
            "schema_version": "A03RevisionRoute.v1",
            "owner": "ai_commerce.creative.v2:run_creative_production",
            "status": "REVISION_INPUT_REQUIRED",
            "journey_id": live_request["journey_id"],
            "cycle_id": handoff.cycle_id,
            "job_id": handoff.job_id,
            "source_sha": live_request["source_sha"],
            "directive_version": live_request["directive_version"],
            "directive_sha256": live_request["directive_sha256"],
            "decision_id": decision["decision_id"],
            "decision_sha256": decision["decision_sha256"],
            "rationale": decision["rationale"],
            "parent_package_id": handoff.package_id,
            "parent_package_revision": handoff.package_revision,
            "parent_package_digest": parent_package_digest,
            "cycle_job_digest": cycle_job_digest,
            "cycle_result_digest": cycle_result_digest,
            "a03_result_digest": a03_result_digest,
        }

    @staticmethod
    def _validate_brain_journal_records(
        db,
        *,
        key: str,
        logical_identity: str,
        journey_id: str,
        completed_sha256: str,
        directive_version: int | None = None,
        directive_sha256: str | None = None,
    ) -> tuple[tuple[int, dict] | None, tuple[int, dict] | None, set[str], set[str]]:
        """Validate integrity of all local BrainDecision intake rows in production.sqlite."""
        rows = db.execute(
            "SELECT seq, key, kind, body FROM journal "
            "WHERE kind IN ('BrainDecisionIntakeReserved.v1', 'BrainDecisionAccepted.v1') "
            "ORDER BY seq"
        ).fetchall()
        reserved_by_seq: dict[int, tuple[str, dict]] = {}
        reserved_by_key: dict[str, tuple[int, dict]] = {}
        accepted_by_key: dict[str, tuple[int, dict]] = {}
        other_event_ids: set[str] = set()
        other_decision_ids: set[str] = set()

        reserved_fields = {
            "schema_version", "completed_sha256", "logical_identity", "journey_id",
            "source_sha", "directive_version", "directive_sha256",
            "wait_receipt_sha256", "wait_receipt_file_sha256",
            "artifact_sha256", "q4_qa_sha256",
            "fencing_generation", "lease_until",
            "decision_id", "decision_sha256", "decision_bytes_sha256", "event_id",
            "chat_ref", "actor_ref", "origin_ref", "origin_kind",
            "identity_authenticated", "live_cdp_proven",
            "evidence_request_sha256", "pulse_journal_checkpoint",
            "accepted_receipt_sha256", "accepted_receipt_file_sha256", "record_sha256",
        }
        accepted_fields = {
            "schema_version", "completed_sha256", "logical_identity", "journey_id",
            "source_sha", "directive_version", "directive_sha256",
            "wait_receipt_sha256", "wait_receipt_file_sha256",
            "artifact_sha256", "q4_qa_sha256",
            "reserved_seq", "reserved_record_sha256", "fencing_generation",
            "decision_id", "decision_sha256", "decision_bytes_sha256", "event_id",
            "chat_ref", "actor_ref", "origin_ref", "origin_kind",
            "identity_authenticated", "live_cdp_proven", "accepted_at",
            "evidence_request_sha256", "pulse_journal_checkpoint",
            "accepted_receipt_sha256", "accepted_receipt_file_sha256", "accepted_receipt_ref",
            "accepted_state", "record_sha256",
        }
        verdict_states = {
            "APPROVE_DIRECTIVE": "READY_FOR_HUMAN_RELEASE",
            "REVISE": "HOLD",
            "HOLD": "HOLD",
            "STOP": "STOPPED",
        }

        for row in rows:
            seq, row_key, kind, raw_body = row["seq"], row["key"], row["kind"], row["body"]
            try:
                body = json.loads(raw_body)
            except (ValueError, TypeError):
                raise OrchestrationError("BRAIN_JOURNAL_TAMPERED") from None
            require(type(body) is dict and raw_body == canonical_bytes(body).decode("utf-8"),
                    "BRAIN_JOURNAL_TAMPERED")
            origin_kind = body.get("origin_kind")
            require(
                origin_kind in {"LOCAL_CHATGPT_TRANSFER", "TEST_ONLY", "WAKEHUB_CORRELATED_LOCAL"},
                "BRAIN_JOURNAL_TAMPERED",
            )
            if kind == "BrainDecisionIntakeReserved.v1":
                if origin_kind == "WAKEHUB_CORRELATED_LOCAL":
                    base_fields = reserved_fields | {"decision"}
                    require(
                        set(body) in (base_fields, base_fields | {"local_correlation"}),
                        "BRAIN_JOURNAL_TAMPERED",
                    )
                else:
                    require(set(body) == reserved_fields, "BRAIN_JOURNAL_TAMPERED")
            else:
                if origin_kind == "WAKEHUB_CORRELATED_LOCAL":
                    base_fields = accepted_fields | {"decision", "rationale"}
                    if body.get("decision") == "REVISE":
                        base_fields = base_fields | {"revision_route"}
                    require(
                        set(body) in (base_fields, base_fields | {"local_correlation"}),
                        "BRAIN_JOURNAL_TAMPERED",
                    )
                else:
                    require(set(body) == accepted_fields, "BRAIN_JOURNAL_TAMPERED")
            require(body.get("schema_version") == kind, "BRAIN_JOURNAL_TAMPERED")
            body_no_hash = {k: v for k, v in body.items() if k != "record_sha256"}
            require(body.get("record_sha256") == digest(body_no_hash), "BRAIN_JOURNAL_TAMPERED")
            require(
                body["identity_authenticated"] is False
                and body["live_cdp_proven"] is False
                and type(body["directive_version"]) is int
                and body["directive_version"] >= 1
                and type(body["directive_sha256"]) is str
                and re.fullmatch(r"[0-9a-f]{64}", body["directive_sha256"]) is not None,
                "BRAIN_JOURNAL_TAMPERED",
            )
            if origin_kind == "WAKEHUB_CORRELATED_LOCAL":
                require(body["decision"] in verdict_states, "BRAIN_JOURNAL_TAMPERED")
                if "local_correlation" in body:
                    validate_local_correlation(
                        body["local_correlation"],
                        chat_ref=body["chat_ref"],
                        code="BRAIN_JOURNAL_TAMPERED",
                    )
                if kind == "BrainDecisionAccepted.v1":
                    require(
                        body["accepted_state"] == verdict_states[body["decision"]]
                        and type(body["rationale"]) is str and len(body["rationale"].strip()) > 0,
                        "BRAIN_JOURNAL_TAMPERED",
                    )
                    if body["decision"] == "REVISE":
                        require(type(body["revision_route"]) is dict, "BRAIN_JOURNAL_TAMPERED")
            elif kind == "BrainDecisionAccepted.v1":
                require(body["accepted_state"] == "READY_FOR_HUMAN_RELEASE", "BRAIN_JOURNAL_TAMPERED")

            if kind == "BrainDecisionIntakeReserved.v1":
                require(row_key not in reserved_by_key, "BRAIN_JOURNAL_TAMPERED")
                reserved_by_seq[seq] = (row_key, body)
                reserved_by_key[row_key] = (seq, body)
            else:
                require(row_key not in accepted_by_key, "BRAIN_JOURNAL_TAMPERED")
                ref_seq = body["reserved_seq"]
                require(
                    type(ref_seq) is int
                    and ref_seq in reserved_by_seq
                    and ref_seq < seq
                    and reserved_by_seq[ref_seq][0] == row_key,
                    "BRAIN_JOURNAL_TAMPERED",
                )
                res_body = reserved_by_seq[ref_seq][1]
                require(
                    res_body["record_sha256"] == body["reserved_record_sha256"]
                    and res_body["completed_sha256"] == body["completed_sha256"]
                    and res_body["logical_identity"] == body["logical_identity"]
                    and res_body["journey_id"] == body["journey_id"]
                    and res_body["source_sha"] == body["source_sha"]
                    and res_body["directive_version"] == body["directive_version"]
                    and res_body["directive_sha256"] == body["directive_sha256"]
                    and res_body["fencing_generation"] == body["fencing_generation"]
                    and res_body["decision_sha256"] == body["decision_sha256"]
                    and res_body["decision_bytes_sha256"] == body["decision_bytes_sha256"]
                    and res_body["decision_id"] == body["decision_id"]
                    and res_body["event_id"] == body["event_id"]
                    and res_body["origin_ref"] == body["origin_ref"]
                    and res_body["origin_kind"] == body["origin_kind"]
                    and res_body.get("decision") == body.get("decision")
                    and res_body.get("local_correlation") == body.get("local_correlation"),
                    "BRAIN_JOURNAL_TAMPERED",
                )
                accepted_by_key[row_key] = (seq, body)

            if row_key != key:
                require(body.get("logical_identity") != logical_identity, "BRAIN_DECISION_CONFLICT")
                other_event_ids.add(body["event_id"])
                other_decision_ids.add(body["decision_id"])
            else:
                require(
                    body["completed_sha256"] == completed_sha256
                    and body["logical_identity"] == logical_identity
                    and body["journey_id"] == journey_id
                    and (directive_version is None or body["directive_version"] == directive_version)
                    and (directive_sha256 is None or body["directive_sha256"] == directive_sha256),
                    "BRAIN_JOURNAL_TAMPERED",
                )

        # Group same-journey paired records in reservation chronology and validate lineage.
        journey_entries: list[tuple[str, int, dict, int | None, dict | None]] = []
        for row_key, (res_seq, res_body) in reserved_by_key.items():
            if res_body["journey_id"] == journey_id:
                acc_pair = accepted_by_key.get(row_key)
                journey_entries.append((
                    row_key,
                    res_seq,
                    res_body,
                    acc_pair[0] if acc_pair is not None else None,
                    acc_pair[1] if acc_pair is not None else None,
                ))
        journey_entries.sort(key=lambda item: item[1])

        seen_logical_ids: set[str] = set()
        seen_versions: set[int] = set()
        seen_directive_hashes: set[str] = set()
        seen_event_ids: set[str] = set()
        seen_decision_ids: set[str] = set()
        for idx, (_, entry_res_seq, entry_res, _, _) in enumerate(journey_entries):
            entry_lid = entry_res["logical_identity"]
            entry_ver = entry_res["directive_version"]
            entry_hash = entry_res["directive_sha256"]
            entry_event = entry_res["event_id"]
            entry_dec_id = entry_res["decision_id"]
            require(
                entry_lid not in seen_logical_ids
                and entry_ver not in seen_versions
                and entry_hash not in seen_directive_hashes
                and entry_event not in seen_event_ids
                and entry_dec_id not in seen_decision_ids,
                "BRAIN_DECISION_CONFLICT",
            )
            seen_logical_ids.add(entry_lid)
            seen_versions.add(entry_ver)
            seen_directive_hashes.add(entry_hash)
            seen_event_ids.add(entry_event)
            seen_decision_ids.add(entry_dec_id)
            if idx > 0:
                _, _, prev_res, prev_acc_seq, prev_acc = journey_entries[idx - 1]
                require(
                    prev_acc is not None
                    and prev_acc_seq is not None
                    and prev_acc_seq < entry_res_seq
                    and prev_res["origin_kind"] == "WAKEHUB_CORRELATED_LOCAL"
                    and prev_res.get("decision") == "REVISE"
                    and entry_ver > prev_res["directive_version"],
                    "BRAIN_DECISION_CONFLICT",
                )

        if key not in reserved_by_key and journey_entries:
            _, _, last_res, last_acc_seq, last_acc = journey_entries[-1]
            require(
                type(directive_version) is int
                and directive_sha256 is not None
                and last_acc is not None
                and last_acc_seq is not None
                and last_res["origin_kind"] == "WAKEHUB_CORRELATED_LOCAL"
                and last_res.get("decision") == "REVISE"
                and directive_version > last_res["directive_version"]
                and directive_sha256 not in seen_directive_hashes
                and logical_identity not in seen_logical_ids,
                "BRAIN_DECISION_CONFLICT",
            )

        return (
            reserved_by_key.get(key),
            accepted_by_key.get(key),
            other_event_ids,
            other_decision_ids,
        )

    @staticmethod
    def _brain_hold(
        reason: str,
        *,
        status: Literal["NO_DECISION", "HOLD"] = "HOLD",
        state: Literal["WAIT_BRAIN", "UNKNOWN_EFFECT", "HOLD"] = "WAIT_BRAIN",
        live_request: dict | None = None,
        decision_input: LocalBrainDecisionInput | None = None,
    ) -> BrainDecisionIntakeResult:
        origin_kind: Literal[
            "NONE", "LOCAL_CHATGPT_TRANSFER", "TEST_ONLY", "WAKEHUB_CORRELATED_LOCAL"
        ] = (
            decision_input.origin_kind if type(decision_input) is LocalBrainDecisionInput else "NONE"
        )
        origin_ref = (
            decision_input.origin_ref if type(decision_input) is LocalBrainDecisionInput else None
        )
        return BrainDecisionIntakeResult(
            status=status,
            state=state,
            reason=reason,
            accepted=False,
            idempotent_replay=False,
            journey_id=live_request["journey_id"] if live_request else None,
            source_sha=live_request["source_sha"] if live_request else None,
            logical_identity=live_request["logical_identity"] if live_request else None,
            directive_sha256=live_request["directive_sha256"] if live_request else None,
            evidence_request_sha256=live_request["request_sha256"] if live_request else None,
            artifact_sha256=live_request["local_artifact"]["artifact_sha256"] if live_request else None,
            q4_qa_sha256=live_request["q4_technical_qa"]["qa_sha256"] if live_request else None,
            origin_ref=origin_ref,
            origin_kind=origin_kind,
            pulse_journal_checkpoint=dict(live_request["journal_checkpoint"]) if live_request else None,
        )

    @classmethod
    def _brain_accepted_result(
        cls,
        acc: dict,
        *,
        journal_seq: int,
        reason: str,
        idempotent_replay: bool,
    ) -> BrainDecisionIntakeResult:
        if acc["origin_kind"] == "WAKEHUB_CORRELATED_LOCAL":
            decision_val = acc["decision"]
            status = cls._brain_verdict_status(decision_val)
            state = cls._brain_verdict_state(decision_val)
            accepted = status == "BRAIN_ACCEPTED"
            rationale = acc["rationale"]
            revision_route = dict(acc["revision_route"]) if "revision_route" in acc else None
            local_correlation = dict(acc["local_correlation"]) if "local_correlation" in acc else None
        else:
            decision_val = None
            status = "BRAIN_ACCEPTED"
            state = "READY_FOR_HUMAN_RELEASE"
            accepted = True
            rationale = None
            revision_route = None
            local_correlation = None
        return BrainDecisionIntakeResult(
            status=status,
            state=state,
            reason=reason,
            accepted=accepted,
            idempotent_replay=idempotent_replay,
            journey_id=acc["journey_id"],
            source_sha=acc["source_sha"],
            logical_identity=acc["logical_identity"],
            directive_sha256=acc["directive_sha256"],
            evidence_request_sha256=acc["evidence_request_sha256"],
            artifact_sha256=acc["artifact_sha256"],
            q4_qa_sha256=acc["q4_qa_sha256"],
            decision_id=acc["decision_id"],
            decision_sha256=acc["decision_sha256"],
            decision_bytes_sha256=acc["decision_bytes_sha256"],
            chat_ref=acc["chat_ref"],
            event_id=acc["event_id"],
            origin_ref=acc["origin_ref"],
            origin_kind=acc["origin_kind"],
            decision=decision_val,
            rationale=rationale,
            revision_route=revision_route,
            local_correlation=local_correlation,
            accepted_receipt_sha256=acc["accepted_receipt_sha256"],
            accepted_receipt_file_sha256=acc["accepted_receipt_file_sha256"],
            accepted_receipt_ref=acc["accepted_receipt_ref"],
            journal_seq=journal_seq,
            pulse_journal_checkpoint=dict(acc["pulse_journal_checkpoint"]),
        )

    def accept_pulse_brain_decision(
        self,
        key: str,
        *,
        decision_input: LocalBrainDecisionInput | None = None,
        evidence_request: bytes | None = None,
        event_id: str | None = None,
        at: int | None = None,
        expected_fencing_generation: int | None = None,
        reconcile_fencing_generation: int | None = None,
    ) -> BrainDecisionIntakeResult:
        """Bounded local single-owner W3a BrainDecision.v1 intake for a W2 WAIT_BRAIN journey.

        Preserves B0.1 state_machine BRAIN_ACCEPTED transition (reaching
        READY_FOR_HUMAN_RELEASE as a state name only), immutable readback of the
        original W2 ProductJourneyReceipt.v1 and Q4/MP4 hashes, deterministic
        dedup, atomic SQLite journal+receipt persistence, and crash fencing.

        When no local ChatGPT Brain decision has been supplied (`decision_input=None`),
        returns an honest NO_DECISION / WAIT_BRAIN result with zero mutation.
        Labels are informational only and never assert private cryptographic
        verification or live CDP operation.
        """
        grant = self._grant()
        require(grant.route_id == "a04-to-pulse-offline", "LOCAL_ROUTE_MISMATCH")

        try:
            completed, witness, private_dir, export_dir = self._load_completed_pulse_stage(key)
        except OrchestrationError as exc:
            if str(exc) in {"LOCAL_AUTHORIZATION_REQUIRED", "SOURCE_SHA_MISMATCH", "STATE_DIR_REQUIRED",
                            "LOCAL_ROUTE_MISMATCH", "ROUTE_NOT_AUTHORIZED"}:
                raise
            return self._brain_hold("BRAIN_JOURNAL_OR_SOURCE_TAMPERED")

        handoff = completed.spec.pulse_handoff
        common_kwargs = self._pulse_wait_brain_kwargs(completed)
        try:
            directive, recovery, _, _, live_request_raw = attended_worker.load_a04_pulse_wait_brain_snapshot(
                private_dir=str(private_dir),
                export_dir=str(export_dir),
                **common_kwargs,
            )
            live_request = runtime_receipt.parse_brain_review_evidence_request(live_request_raw)
            self._verify_request_matches_witness(live_request, witness, handoff)
        except attended_worker.WorkerHold as exc:
            if str(exc) == "UNKNOWN_EFFECT":
                return self._brain_hold("BRAIN_UNKNOWN_EFFECT", state="UNKNOWN_EFFECT")
            return self._brain_hold("BRAIN_JOURNAL_OR_SOURCE_TAMPERED")
        except (OrchestrationError, runtime_receipt.ReceiptHold, ValueError, TypeError, KeyError, OSError):
            return self._brain_hold("BRAIN_JOURNAL_OR_SOURCE_TAMPERED")

        if evidence_request is not None:
            if type(evidence_request) is not bytes or evidence_request != live_request_raw:
                return self._brain_hold(
                    "BRAIN_EVIDENCE_REQUEST_MISMATCH",
                    live_request=live_request,
                    decision_input=decision_input if type(decision_input) is LocalBrainDecisionInput else None,
                )

        # Verify journal integrity before returning NO_DECISION so tampering is never masked.
        try:
            with self._database() as db:
                pre_reserved, pre_accepted, _, _ = self._validate_brain_journal_records(
                    db,
                    key=key,
                    logical_identity=handoff.logical_identity,
                    journey_id=live_request["journey_id"],
                    completed_sha256=completed.sha256,
                    directive_version=live_request["directive_version"],
                    directive_sha256=live_request["directive_sha256"],
                )
        except OrchestrationError as exc:
            return self._brain_hold(
                str(exc),
                live_request=live_request,
                decision_input=decision_input if type(decision_input) is LocalBrainDecisionInput else None,
            )

        if decision_input is None:
            if pre_accepted is not None:
                return self._brain_hold(
                    "BRAIN_DECISION_ALREADY_ACCEPTED",
                    state="HOLD",
                    live_request=live_request,
                )
            if pre_reserved is not None:
                return self._brain_hold("BRAIN_INTERRUPTED_COMMIT_HOLD", live_request=live_request)
            return self._brain_hold(
                "WAIT_BRAIN_NO_DECISION",
                status="NO_DECISION",
                state="WAIT_BRAIN",
                live_request=live_request,
            )

        if type(decision_input) is not LocalBrainDecisionInput:
            return self._brain_hold("BRAIN_DECISION_INPUT_INVALID", live_request=live_request)

        now_at = int(time.time()) if at is None else at
        if type(now_at) is not int or not (0 <= now_at < 2**63 - 1):
            return self._brain_hold("EXPLICIT_TIME_REQUIRED", live_request=live_request, decision_input=decision_input)

        if (
            decision_input.evidence_request_sha256 is not None
            and decision_input.evidence_request_sha256 != live_request["request_sha256"]
        ):
            return self._brain_hold(
                "BRAIN_EVIDENCE_REQUEST_MISMATCH",
                live_request=live_request,
                decision_input=decision_input,
            )

        decision_bytes = decision_input.decision_bytes
        try:
            decision_contract = parse_pulse_contract("BrainDecision", decision_bytes)
        except ContractError:
            return self._brain_hold("BRAIN_DECISION_INVALID", live_request=live_request, decision_input=decision_input)
        if decision_bytes != decision_contract.raw:
            return self._brain_hold(
                "BRAIN_DECISION_BYTES_MISMATCH",
                live_request=live_request,
                decision_input=decision_input,
            )
        decision_bytes_sha256 = bytes_digest(decision_bytes)

        decision = decision_contract.to_dict()
        ckpt = live_request["journal_checkpoint"]
        if decision["schema_version"] != "BrainDecision.v1":
            return self._brain_hold("BRAIN_VERSION_MISMATCH", live_request=live_request, decision_input=decision_input)
        if decision["source_sha"] != live_request["source_sha"] or decision["source_sha"] != grant.source_sha:
            return self._brain_hold("BRAIN_SOURCE_MISMATCH", live_request=live_request, decision_input=decision_input)
        if decision["journey_id"] != live_request["journey_id"] or decision["journey_id"] != grant.journey_id:
            return self._brain_hold("BRAIN_JOURNEY_MISMATCH", live_request=live_request, decision_input=decision_input)
        if decision["directive_version"] != live_request["directive_version"]:
            return self._brain_hold("BRAIN_VERSION_MISMATCH", live_request=live_request, decision_input=decision_input)
        if decision["directive_sha256"] != live_request["directive_sha256"]:
            return self._brain_hold(
                "BRAIN_DIRECTIVE_MISMATCH",
                live_request=live_request,
                decision_input=decision_input,
            )
        if decision["scope"] != live_request["scope"] or decision["review_scope"] != "DIRECTIVE_ONLY":
            return self._brain_hold("BRAIN_SCOPE_MISMATCH", live_request=live_request, decision_input=decision_input)
        if decision["channel"] != "CURRENT_CHATGPT_CHAT":
            return self._brain_hold("BRAIN_CHANNEL_MISMATCH", live_request=live_request, decision_input=decision_input)
        if decision["receipt_ref"] != live_request["receipt_ref"]:
            return self._brain_hold("BRAIN_RECEIPT_MISMATCH", live_request=live_request, decision_input=decision_input)
        if decision_input.chat_ref is not None and decision_input.chat_ref != decision["chat_ref"]:
            return self._brain_hold("BRAIN_CHAT_MISMATCH", live_request=live_request, decision_input=decision_input)

        wakehub_local = decision_input.origin_kind == "WAKEHUB_CORRELATED_LOCAL"
        verdict = decision["decision"]
        revision_route: dict | None = None
        local_correlation: dict | None = None
        if wakehub_local:
            obs = decision_input.observation
            if not (isinstance(obs, ProjectAssistantObservation) and obs.verified_by_doorbell
                    and obs.kind == "PULSE_REVIEW"):
                return self._brain_hold(
                    "WAKEHUB_CORRELATED_OBSERVATION_REQUIRED",
                    live_request=live_request,
                    decision_input=decision_input,
                )
            try:
                expected_chat_ref = self._correlated_chat_ref(obs)
                local_correlation = self._observation_local_correlation(
                    obs, chat_ref=expected_chat_ref,
                )
                parsed_dec, parsed_rat, parsed_bytes, parsed_sha = parse_pulse_assistant_response(
                    obs.assistant_bytes.decode("utf-8"),
                    expected_request_sha256=live_request["request_sha256"],
                    expected_reservation_id=obs.reservation_id,
                )
            except (OrchestrationError, UnicodeError, ValueError):
                return self._brain_hold(
                    "WAKEHUB_CORRELATED_OBSERVATION_INVALID",
                    live_request=live_request,
                    decision_input=decision_input,
                )
            if (
                obs.request_sha256 != live_request["request_sha256"]
                or type(obs.assistant_bytes) is not bytes
                or bytes_digest(obs.assistant_bytes) != obs.assistant_sha256
                or obs.assistant_bytes != parsed_bytes
                or obs.assistant_sha256 != parsed_sha
                or obs.decision != parsed_dec
                or obs.rationale != parsed_rat
                or decision_input.origin_ref != "wakehub-correlated:" + obs.reservation_id
                or decision["chat_ref"] != expected_chat_ref
                or decision["provenance"]["actor"] != "CHATGPT_BRAIN"
                or decision["provenance"]["evidence_type"] != "UNKNOWN"
                or decision["provenance"]["source_ref"] != "wakehub:" + obs.reservation_id
                or verdict != parsed_dec
                or decision["rationale"] != parsed_rat
            ):
                return self._brain_hold(
                    "BRAIN_ACTOR_MISMATCH",
                    live_request=live_request,
                    decision_input=decision_input,
                )
            if verdict == "REVISE":
                try:
                    revision_route = self._build_brain_revision_route(handoff, decision, live_request)
                except (OrchestrationError, ValueError, TypeError, KeyError, OSError):
                    return self._brain_hold(
                        "BRAIN_REVISION_LINEAGE_MISMATCH",
                        live_request=live_request,
                        decision_input=decision_input,
                    )
        else:
            if (
                decision["provenance"]["actor"] != "CHATGPT_BRAIN"
                or decision["provenance"]["evidence_type"] != "HUMAN_SUPPLIED"
            ):
                return self._brain_hold("BRAIN_ACTOR_MISMATCH", live_request=live_request, decision_input=decision_input)
            if verdict != "APPROVE_DIRECTIVE":
                return self._brain_hold(
                    "BRAIN_DECISION_NOT_APPROVED",
                    live_request=live_request,
                    decision_input=decision_input,
                )

        default_event_prefix = {
            "APPROVE_DIRECTIVE": "event:brain-accepted-",
            "REVISE": "event:brain-revise-",
            "HOLD": "event:brain-hold-",
            "STOP": "event:brain-stop-",
        }[verdict]
        resolved_event_id = (
            default_event_prefix + decision["decision_sha256"][:32]
            if event_id is None else event_id
        )
        if (
            type(resolved_event_id) is not str
            or re.fullmatch(r"[a-z][a-z0-9_-]{0,31}:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", resolved_event_id) is None
        ):
            return self._brain_hold("INVALID_EVENT_ID", live_request=live_request, decision_input=decision_input)

        # Drive the B0.1 pure reducer with an ephemeral local-owner adapter input
        # before any persistence. This never claims private verifier auth.
        try:
            if verdict == "APPROVE_DIRECTIVE":
                local_bridge_receipt = AuthorityReceipt(
                    kind=AuthorityKind.BRAIN,
                    journey_id=live_request["journey_id"],
                    source_sha=live_request["source_sha"],
                    directive_sha256=live_request["directive_sha256"],
                    scope_sha256=live_request["scope_sha256"],
                    record_sha256=decision["decision_sha256"],
                    actor_ref=decision["provenance"]["actor_ref"],
                    channel="CURRENT_CHATGPT_CHAT",
                    actions=("APPROVE_DIRECTIVE",),
                    verifier_ref=(
                        LOCAL_WAKEHUB_CORRELATED_VERIFIER_REF
                        if wakehub_local else "local-owner:single-owner-bridge"
                    ),
                    valid_from=now_at,
                    expires_at=now_at + 1,
                    evidence_type="UNKNOWN" if wakehub_local else "HUMAN_SUPPLIED",
                    verified=True,
                )
                local_bridge_ctx = VerificationContext(
                    receipts=(local_bridge_receipt,),
                    current_chat_ref=decision["chat_ref"],
                )
                pulse_event = PulseEvent(
                    resolved_event_id,
                    PulseEventKind.BRAIN_ACCEPTED,
                    live_request["journey_id"],
                    live_request["source_sha"],
                    record=decision_contract,
                )
                accepted_snapshot = pulse_transition(
                    recovery.snapshot,
                    pulse_event,
                    at=now_at,
                    verification=local_bridge_ctx,
                )
                accepted_receipt = self._seal_brain_accepted_receipt(directive, accepted_snapshot)
            else:
                pulse_kind = PulseEventKind.STOP if verdict == "STOP" else PulseEventKind.HOLD
                pulse_event = PulseEvent(
                    resolved_event_id,
                    pulse_kind,
                    live_request["journey_id"],
                    live_request["source_sha"],
                )
                accepted_snapshot = pulse_transition(
                    recovery.snapshot,
                    pulse_event,
                    at=now_at,
                )
                accepted_receipt = self._seal_brain_accepted_receipt(
                    directive, accepted_snapshot, decision_contract=decision_contract,
                )
        except (TransitionError, ContractError, OrchestrationError):
            return self._brain_hold(
                "BRAIN_TRANSITION_REJECTED",
                live_request=live_request,
                decision_input=decision_input,
            )

        expected_state = self._brain_verdict_state(verdict)
        accepted_receipt_dict = accepted_receipt.to_dict()
        accepted_receipt_sha256 = accepted_receipt_dict["receipt_sha256"]
        accepted_receipt_file_sha256 = bytes_digest(accepted_receipt.raw)

        decision_dir = self._pulse_brain_decision_dir(key)
        decision_artifact_path = local_path(decision_dir / "BrainDecision.v1.json")
        accepted_receipt_path = local_path(decision_dir / "ProductJourneyReceipt.v1.json")
        current_fence_gen = ckpt["generation"]

        # Transaction 1: fencing check, logical idempotency, conflict detection, or reservation.
        reconciling_existing = False
        reserved_seq: int
        reserved_record_sha256: str
        reserved_fence_gen: int
        try:
            with self._database() as db:
                reserved_pair, accepted_pair, other_event_ids, other_decision_ids = (
                    self._validate_brain_journal_records(
                        db,
                        key=key,
                        logical_identity=handoff.logical_identity,
                        journey_id=live_request["journey_id"],
                        completed_sha256=completed.sha256,
                        directive_version=live_request["directive_version"],
                        directive_sha256=live_request["directive_sha256"],
                    )
                )
                if resolved_event_id in other_event_ids or decision["decision_id"] in other_decision_ids:
                    return self._brain_hold(
                        "DUPLICATE_BRAIN_EVENT_ID",
                        live_request=live_request,
                        decision_input=decision_input,
                    )

                if accepted_pair is not None:
                    acc_seq, acc = accepted_pair
                    same_decision = (
                        acc["decision_id"] == decision["decision_id"]
                        and acc["decision_sha256"] == decision["decision_sha256"]
                        and acc["decision_bytes_sha256"] == decision_bytes_sha256
                        and acc["event_id"] == resolved_event_id
                        and acc["evidence_request_sha256"] == live_request["request_sha256"]
                        and acc["chat_ref"] == decision["chat_ref"]
                        and acc["actor_ref"] == decision["provenance"]["actor_ref"]
                        and acc["origin_ref"] == decision_input.origin_ref
                        and acc["origin_kind"] == decision_input.origin_kind
                        and acc["accepted_receipt_sha256"] == accepted_receipt_sha256
                        and acc["accepted_receipt_file_sha256"] == accepted_receipt_file_sha256
                        and (not wakehub_local or (
                            acc.get("decision") == verdict
                            and acc.get("local_correlation") == local_correlation
                        ))
                    )
                    if not same_decision:
                        return self._brain_hold(
                            "BRAIN_DECISION_CONFLICT",
                            live_request=live_request,
                            decision_input=decision_input,
                        )
                    if (
                        expected_fencing_generation is not None
                        and (type(expected_fencing_generation) is not int
                             or expected_fencing_generation != acc["fencing_generation"])
                    ):
                        return self._brain_hold(
                            "STALE_FENCING_GENERATION",
                            live_request=live_request,
                            decision_input=decision_input,
                        )
                    if (
                        not decision_artifact_path.is_file()
                        or not accepted_receipt_path.is_file()
                        or read_local(decision_artifact_path, limit=131072) != decision_bytes
                        or read_local(accepted_receipt_path, limit=131072) != accepted_receipt.raw
                    ):
                        return self._brain_hold(
                            "BRAIN_RECEIPT_TAMPERED",
                            live_request=live_request,
                            decision_input=decision_input,
                        )
                    return self._brain_accepted_result(
                        acc,
                        journal_seq=acc_seq,
                        reason=self._brain_verdict_reason(verdict, "replay"),
                        idempotent_replay=True,
                    )

                if reserved_pair is not None:
                    res_seq, res = reserved_pair
                    if res["lease_until"] > time.time():
                        return self._brain_hold(
                            "BRAIN_DECISION_INTAKE_IN_PROGRESS",
                            live_request=live_request,
                            decision_input=decision_input,
                        )
                    if reconcile_fencing_generation is None:
                        return self._brain_hold(
                            "BRAIN_INTERRUPTED_COMMIT_HOLD",
                            live_request=live_request,
                            decision_input=decision_input,
                        )
                    if (
                        type(reconcile_fencing_generation) is not int
                        or reconcile_fencing_generation != res["fencing_generation"]
                    ):
                        return self._brain_hold(
                            "STALE_FENCING_GENERATION",
                            live_request=live_request,
                            decision_input=decision_input,
                        )
                    same_reserved = (
                        res["decision_id"] == decision["decision_id"]
                        and res["decision_sha256"] == decision["decision_sha256"]
                        and res["decision_bytes_sha256"] == decision_bytes_sha256
                        and res["event_id"] == resolved_event_id
                        and res["evidence_request_sha256"] == live_request["request_sha256"]
                        and res["chat_ref"] == decision["chat_ref"]
                        and res["actor_ref"] == decision["provenance"]["actor_ref"]
                        and res["origin_ref"] == decision_input.origin_ref
                        and res["origin_kind"] == decision_input.origin_kind
                        and res["accepted_receipt_sha256"] == accepted_receipt_sha256
                        and res["accepted_receipt_file_sha256"] == accepted_receipt_file_sha256
                        and (not wakehub_local or (
                            res.get("decision") == verdict
                            and res.get("local_correlation") == local_correlation
                        ))
                    )
                    if not same_reserved:
                        return self._brain_hold(
                            "BRAIN_DECISION_CONFLICT",
                            live_request=live_request,
                            decision_input=decision_input,
                        )
                    if (
                        not decision_artifact_path.is_file()
                        or not accepted_receipt_path.is_file()
                        or read_local(decision_artifact_path, limit=131072) != decision_bytes
                        or read_local(accepted_receipt_path, limit=131072) != accepted_receipt.raw
                    ):
                        return self._brain_hold(
                            "BRAIN_INTERRUPTED_COMMIT_HOLD",
                            live_request=live_request,
                            decision_input=decision_input,
                        )
                    reconciling_existing = True
                    reserved_seq = res_seq
                    reserved_record_sha256 = res["record_sha256"]
                    reserved_fence_gen = res["fencing_generation"]
                else:
                    if (
                        expected_fencing_generation is not None
                        and (type(expected_fencing_generation) is not int
                             or expected_fencing_generation != current_fence_gen)
                    ):
                        return self._brain_hold(
                            "STALE_FENCING_GENERATION",
                            live_request=live_request,
                            decision_input=decision_input,
                        )
                    if reconcile_fencing_generation is not None:
                        return self._brain_hold(
                            "STALE_FENCING_GENERATION",
                            live_request=live_request,
                            decision_input=decision_input,
                        )
                    reserved_body = {
                        "schema_version": "BrainDecisionIntakeReserved.v1",
                        "completed_sha256": completed.sha256,
                        "logical_identity": handoff.logical_identity,
                        "journey_id": live_request["journey_id"],
                        "source_sha": live_request["source_sha"],
                        "directive_version": live_request["directive_version"],
                        "directive_sha256": live_request["directive_sha256"],
                        "wait_receipt_sha256": live_request["receipt_sha256"],
                        "wait_receipt_file_sha256": live_request["receipt_file_sha256"],
                        "artifact_sha256": live_request["local_artifact"]["artifact_sha256"],
                        "q4_qa_sha256": live_request["q4_technical_qa"]["qa_sha256"],
                        "fencing_generation": current_fence_gen,
                        "lease_until": time.time() + self._lease_seconds,
                        "decision_id": decision["decision_id"],
                        "decision_sha256": decision["decision_sha256"],
                        "decision_bytes_sha256": decision_bytes_sha256,
                        "event_id": resolved_event_id,
                        "chat_ref": decision["chat_ref"],
                        "actor_ref": decision["provenance"]["actor_ref"],
                        "origin_ref": decision_input.origin_ref,
                        "origin_kind": decision_input.origin_kind,
                        "identity_authenticated": False,
                        "live_cdp_proven": False,
                        "evidence_request_sha256": live_request["request_sha256"],
                        "pulse_journal_checkpoint": ckpt,
                        "accepted_receipt_sha256": accepted_receipt_sha256,
                        "accepted_receipt_file_sha256": accepted_receipt_file_sha256,
                    }
                    if wakehub_local:
                        reserved_body["decision"] = verdict
                        reserved_body["local_correlation"] = local_correlation
                    reserved_record_sha256 = digest(reserved_body)
                    reserved_full = {**reserved_body, "record_sha256": reserved_record_sha256}
                    self._journal(db, key, "BrainDecisionIntakeReserved.v1", reserved_full)
                    reserved_seq = db.execute("SELECT last_insert_rowid()").fetchone()[0]
                    reserved_fence_gen = current_fence_gen
        except OrchestrationError as exc:
            return self._brain_hold(str(exc), live_request=live_request, decision_input=decision_input)

        if not reconciling_existing:
            self._brain_decision_cut("after_reserve")
            decision_dir.mkdir(parents=True, exist_ok=True)
            runtime_receipt.put_new(decision_artifact_path, decision_bytes)
            runtime_receipt.put_new(accepted_receipt_path, accepted_receipt.raw)
            self._brain_decision_cut("after_receipt_write")

        # Transaction 2: commit exact BrainDecisionAccepted.v1 record after receipt verification.
        accepted_body = {
            "schema_version": "BrainDecisionAccepted.v1",
            "completed_sha256": completed.sha256,
            "logical_identity": handoff.logical_identity,
            "journey_id": live_request["journey_id"],
            "source_sha": live_request["source_sha"],
            "directive_version": live_request["directive_version"],
            "directive_sha256": live_request["directive_sha256"],
            "wait_receipt_sha256": live_request["receipt_sha256"],
            "wait_receipt_file_sha256": live_request["receipt_file_sha256"],
            "artifact_sha256": live_request["local_artifact"]["artifact_sha256"],
            "q4_qa_sha256": live_request["q4_technical_qa"]["qa_sha256"],
            "reserved_seq": reserved_seq,
            "reserved_record_sha256": reserved_record_sha256,
            "fencing_generation": reserved_fence_gen,
            "decision_id": decision["decision_id"],
            "decision_sha256": decision["decision_sha256"],
            "decision_bytes_sha256": decision_bytes_sha256,
            "event_id": resolved_event_id,
            "chat_ref": decision["chat_ref"],
            "actor_ref": decision["provenance"]["actor_ref"],
            "origin_ref": decision_input.origin_ref,
            "origin_kind": decision_input.origin_kind,
            "identity_authenticated": False,
            "live_cdp_proven": False,
            "accepted_at": now_at,
            "evidence_request_sha256": live_request["request_sha256"],
            "pulse_journal_checkpoint": ckpt,
            "accepted_receipt_sha256": accepted_receipt_sha256,
            "accepted_receipt_file_sha256": accepted_receipt_file_sha256,
            "accepted_receipt_ref": str(accepted_receipt_path),
            "accepted_state": expected_state,
        }
        if wakehub_local:
            accepted_body["decision"] = verdict
            accepted_body["rationale"] = decision["rationale"]
            accepted_body["local_correlation"] = local_correlation
            if revision_route is not None:
                accepted_body["revision_route"] = revision_route
        accepted_record_sha256 = digest(accepted_body)
        accepted_full = {**accepted_body, "record_sha256": accepted_record_sha256}

        with self._database() as db:
            res_pair, acc_pair, _, _ = self._validate_brain_journal_records(
                db,
                key=key,
                logical_identity=handoff.logical_identity,
                journey_id=live_request["journey_id"],
                completed_sha256=completed.sha256,
                directive_version=live_request["directive_version"],
                directive_sha256=live_request["directive_sha256"],
            )
            require(
                acc_pair is None
                and res_pair is not None
                and res_pair[0] == reserved_seq
                and res_pair[1]["record_sha256"] == reserved_record_sha256,
                "BRAIN_JOURNAL_TAMPERED",
            )
            require(
                read_local(decision_artifact_path, limit=131072) == decision_bytes
                and read_local(accepted_receipt_path, limit=131072) == accepted_receipt.raw,
                "BRAIN_RECEIPT_TAMPERED",
            )
            self._journal(db, key, "BrainDecisionAccepted.v1", accepted_full)
            committed_seq = db.execute("SELECT last_insert_rowid()").fetchone()[0]

        self._brain_decision_cut("after_commit")

        # Mandatory reopen verification on a fresh SQLite connection + disk readback.
        with self._read_database() as db:
            _, reopened_acc_pair, _, _ = self._validate_brain_journal_records(
                db,
                key=key,
                logical_identity=handoff.logical_identity,
                journey_id=live_request["journey_id"],
                completed_sha256=completed.sha256,
                directive_version=live_request["directive_version"],
                directive_sha256=live_request["directive_sha256"],
            )
            require(
                reopened_acc_pair is not None
                and reopened_acc_pair[0] == committed_seq
                and reopened_acc_pair[1] == accepted_full,
                "BRAIN_JOURNAL_TAMPERED",
            )
        reopened_decision = parse_pulse_contract("BrainDecision", read_local(decision_artifact_path, limit=131072))
        reopened_receipt = parse_pulse_contract("ProductJourneyReceipt", read_local(accepted_receipt_path, limit=131072))
        require(
            reopened_decision.raw == decision_bytes
            and reopened_receipt.raw == accepted_receipt.raw
            and reopened_receipt.to_dict()["state"] == expected_state
            and reopened_receipt.to_dict()["brain_decision"] == {
                "ref": decision["decision_id"],
                "sha256": decision["decision_sha256"],
            },
            "BRAIN_RECEIPT_TAMPERED",
        )
        # Confirm original W2 WAIT_BRAIN journal and export remain intact and uncorrupted.
        attended_worker.inspect_a04_pulse_handoff(
            private_dir=str(private_dir),
            export_dir=str(export_dir),
            **common_kwargs,
        )
        return self._brain_accepted_result(
            accepted_full,
            journal_seq=committed_seq,
            reason=self._brain_verdict_reason(verdict, "fresh"),
            idempotent_replay=False,
        )

    def interrupted_pulse_brain_reconcile_generation(
        self,
        key: str,
        *,
        decision_input: LocalBrainDecisionInput,
        evidence_request: bytes | None = None,
        event_id: str | None = None,
    ) -> int | None:
        """Read-only owner check returning exact fencing generation for a complete expired local reservation."""
        grant = self._grant()
        require(grant.route_id == "a04-to-pulse-offline", "LOCAL_ROUTE_MISMATCH")
        if type(decision_input) is not LocalBrainDecisionInput or decision_input.origin_kind != "WAKEHUB_CORRELATED_LOCAL":
            return None
        try:
            completed, witness, private_dir, export_dir = self._load_completed_pulse_stage(key, readonly=True)
            handoff = completed.spec.pulse_handoff
            common_kwargs = self._pulse_wait_brain_kwargs(completed)
            _, _, _, _, live_request_raw = attended_worker.load_a04_pulse_wait_brain_snapshot(
                private_dir=str(private_dir),
                export_dir=str(export_dir),
                **common_kwargs,
            )
            live_request = runtime_receipt.parse_brain_review_evidence_request(live_request_raw)
            self._verify_request_matches_witness(live_request, witness, handoff)
            if evidence_request is not None and (type(evidence_request) is not bytes or evidence_request != live_request_raw):
                return None
            if (
                decision_input.evidence_request_sha256 is not None
                and decision_input.evidence_request_sha256 != live_request["request_sha256"]
            ):
                return None
            decision_bytes = decision_input.decision_bytes
            decision_contract = parse_pulse_contract("BrainDecision", decision_bytes)
            if decision_bytes != decision_contract.raw:
                return None
            decision = decision_contract.to_dict()
            decision_bytes_sha256 = bytes_digest(decision_bytes)
            obs = decision_input.observation
            if not (isinstance(obs, ProjectAssistantObservation) and obs.verified_by_doorbell
                    and obs.kind == "PULSE_REVIEW"):
                return None
            expected_chat_ref = self._correlated_chat_ref(obs)
            local_correlation = self._observation_local_correlation(obs, chat_ref=expected_chat_ref)
            parsed_dec, parsed_rat, parsed_bytes, parsed_sha = parse_pulse_assistant_response(
                obs.assistant_bytes.decode("utf-8"),
                expected_request_sha256=live_request["request_sha256"],
                expected_reservation_id=obs.reservation_id,
            )
            verdict = decision["decision"]
            if (
                decision["schema_version"] != "BrainDecision.v1"
                or decision["source_sha"] != live_request["source_sha"]
                or decision["source_sha"] != grant.source_sha
                or decision["journey_id"] != live_request["journey_id"]
                or decision["journey_id"] != grant.journey_id
                or decision["directive_version"] != live_request["directive_version"]
                or decision["directive_sha256"] != live_request["directive_sha256"]
                or decision["scope"] != live_request["scope"]
                or decision["review_scope"] != "DIRECTIVE_ONLY"
                or decision["channel"] != "CURRENT_CHATGPT_CHAT"
                or decision["receipt_ref"] != live_request["receipt_ref"]
                or (decision_input.chat_ref is not None and decision_input.chat_ref != decision["chat_ref"])
                or obs.request_sha256 != live_request["request_sha256"]
                or type(obs.assistant_bytes) is not bytes
                or bytes_digest(obs.assistant_bytes) != obs.assistant_sha256
                or obs.assistant_bytes != parsed_bytes
                or obs.assistant_sha256 != parsed_sha
                or obs.decision != parsed_dec
                or obs.rationale != parsed_rat
                or decision_input.origin_ref != "wakehub-correlated:" + obs.reservation_id
                or decision["chat_ref"] != expected_chat_ref
                or decision["provenance"]["actor"] != "CHATGPT_BRAIN"
                or decision["provenance"]["evidence_type"] != "UNKNOWN"
                or decision["provenance"]["source_ref"] != "wakehub:" + obs.reservation_id
                or verdict != parsed_dec
                or decision["rationale"] != parsed_rat
            ):
                return None
            default_event_prefix = {
                "APPROVE_DIRECTIVE": "event:brain-accepted-",
                "REVISE": "event:brain-revise-",
                "HOLD": "event:brain-hold-",
                "STOP": "event:brain-stop-",
            }[verdict]
            resolved_event_id = (
                default_event_prefix + decision["decision_sha256"][:32]
                if event_id is None else event_id
            )
            with self._read_database() as db:
                reserved_pair, accepted_pair, _, _ = self._validate_brain_journal_records(
                    db,
                    key=key,
                    logical_identity=handoff.logical_identity,
                    journey_id=live_request["journey_id"],
                    completed_sha256=completed.sha256,
                    directive_version=live_request["directive_version"],
                    directive_sha256=live_request["directive_sha256"],
                )
            if accepted_pair is not None or reserved_pair is None:
                return None
            _, res = reserved_pair
            if res["lease_until"] > time.time():
                return None
            if (
                res["origin_kind"] != "WAKEHUB_CORRELATED_LOCAL"
                or res.get("local_correlation") != local_correlation
                or res.get("decision") != verdict
                or res["decision_id"] != decision["decision_id"]
                or res["decision_sha256"] != decision["decision_sha256"]
                or res["decision_bytes_sha256"] != decision_bytes_sha256
                or res["event_id"] != resolved_event_id
                or res["evidence_request_sha256"] != live_request["request_sha256"]
                or res["chat_ref"] != decision["chat_ref"]
                or res["actor_ref"] != decision["provenance"]["actor_ref"]
                or res["origin_ref"] != decision_input.origin_ref
                or res["pulse_journal_checkpoint"] != live_request["journal_checkpoint"]
                or type(res["fencing_generation"]) is not int
                or res["fencing_generation"] != live_request["journal_checkpoint"]["generation"]
            ):
                return None
            decision_dir = self._pulse_brain_decision_dir(key)
            decision_artifact_path = local_path(decision_dir / "BrainDecision.v1.json")
            accepted_receipt_path = local_path(decision_dir / "ProductJourneyReceipt.v1.json")
            if not decision_artifact_path.is_file() or not accepted_receipt_path.is_file():
                return None
            if read_local(decision_artifact_path, limit=131072) != decision_bytes:
                return None
            receipt_raw = read_local(accepted_receipt_path, limit=131072)
            if bytes_digest(receipt_raw) != res["accepted_receipt_file_sha256"]:
                return None
            parsed_receipt = parse_pulse_contract("ProductJourneyReceipt", receipt_raw).to_dict()
            if parsed_receipt["receipt_sha256"] != res["accepted_receipt_sha256"]:
                return None
            return res["fencing_generation"]
        except (
            OrchestrationError,
            attended_worker.WorkerHold,
            runtime_receipt.ReceiptHold,
            ContractError,
            ValueError,
            TypeError,
            KeyError,
            UnicodeError,
            OSError,
        ):
            return None

    def inspect_pulse_brain_decision(self, key: str) -> BrainDecisionIntakeResult:
        """Read-only reopen check of persisted W3a local BrainDecision.v1 intake state."""
        grant = self._grant()
        require(grant.route_id == "a04-to-pulse-offline", "LOCAL_ROUTE_MISMATCH")
        completed, witness, private_dir, export_dir = self._load_completed_pulse_stage(key, readonly=True)
        handoff = completed.spec.pulse_handoff
        common_kwargs = self._pulse_wait_brain_kwargs(completed)
        try:
            _, _, _, _, live_request_raw = attended_worker.load_a04_pulse_wait_brain_snapshot(
                private_dir=str(private_dir),
                export_dir=str(export_dir),
                **common_kwargs,
            )
            live_request = runtime_receipt.parse_brain_review_evidence_request(live_request_raw)
            self._verify_request_matches_witness(live_request, witness, handoff)
        except attended_worker.WorkerHold as exc:
            if str(exc) == "UNKNOWN_EFFECT":
                return self._brain_hold("BRAIN_UNKNOWN_EFFECT", state="UNKNOWN_EFFECT")
            return self._brain_hold("BRAIN_JOURNAL_OR_SOURCE_TAMPERED")
        except (OrchestrationError, runtime_receipt.ReceiptHold, ValueError, TypeError, KeyError, OSError):
            return self._brain_hold("BRAIN_JOURNAL_OR_SOURCE_TAMPERED")

        return self._inspect_verified_pulse_brain_decision(key, completed, live_request)

    def _inspect_verified_pulse_brain_decision(
        self, key: str, completed: ProductionStageCompleted, live_request: dict,
    ) -> BrainDecisionIntakeResult:
        """Inspect W3a using a verified snapshot from this read-only operation only."""
        handoff = completed.spec.pulse_handoff
        require(handoff is not None, "LOCAL_ROUTE_MISMATCH")
        try:
            with self._read_database() as db:
                reserved_pair, accepted_pair, _, _ = self._validate_brain_journal_records(
                    db,
                    key=key,
                    logical_identity=handoff.logical_identity,
                    journey_id=live_request["journey_id"],
                    completed_sha256=completed.sha256,
                    directive_version=live_request["directive_version"],
                    directive_sha256=live_request["directive_sha256"],
                )
        except OrchestrationError as exc:
            return self._brain_hold(str(exc), live_request=live_request)

        if accepted_pair is not None:
            acc_seq, acc = accepted_pair
            decision_dir = self._pulse_brain_decision_dir(key)
            decision_artifact_path = local_path(decision_dir / "BrainDecision.v1.json")
            accepted_receipt_path = local_path(decision_dir / "ProductJourneyReceipt.v1.json")
            if (
                not decision_artifact_path.is_file()
                or not accepted_receipt_path.is_file()
                or bytes_digest(read_local(decision_artifact_path, limit=131072)) != acc["decision_bytes_sha256"]
                or bytes_digest(read_local(accepted_receipt_path, limit=131072)) != acc["accepted_receipt_file_sha256"]
            ):
                return self._brain_hold("BRAIN_RECEIPT_TAMPERED", live_request=live_request)
            verdict_val = acc.get("decision", "APPROVE_DIRECTIVE")
            return self._brain_accepted_result(
                acc,
                journal_seq=acc_seq,
                reason=self._brain_verdict_reason(verdict_val, "persisted"),
                idempotent_replay=True,
            )
        if reserved_pair is not None:
            return self._brain_hold("BRAIN_INTERRUPTED_COMMIT_HOLD", live_request=live_request)
        return self._brain_hold(
            "WAIT_BRAIN_NO_DECISION",
            status="NO_DECISION",
            state="WAIT_BRAIN",
            live_request=live_request,
        )

    # -----------------------------------------------------------------------
    # A10-M00-R1 Brain-owned live acquisition journal registration & intake
    # -----------------------------------------------------------------------

    @staticmethod
    def _matches_research_acceptance(receipt: dict, accepted: dict) -> bool:
        # All shared identity, choice and custody fields must agree, including
        # presence or absence of the receiver clock on legacy records.
        return ("accepted_at" in receipt) == ("accepted_at" in accepted) and all(
            receipt.get(key) == value for key, value in accepted.items()
            if key not in {"schema_version", "record_sha256", "receipt_sha256"})

    @staticmethod
    def _research_receiver_now() -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def _validate_a10_research_journal_rows(db) -> tuple[dict[str, dict], dict[str, dict]]:
        """Validate both local-direct and native registrations and accepted results in the same journal."""
        rows = db.execute(
            "SELECT seq, key, kind, body FROM journal "
            "WHERE kind IN ('A10ResearchRequestRegistered.v1', 'A10ResearchResultAccepted.v1', ?, ?) "
            "ORDER BY seq", (_DIRECT_RESEARCH_REGISTERED, _DIRECT_RESEARCH_ACCEPTED)
        ).fetchall()
        registered: dict[str, dict] = {}
        accepted: dict[str, dict] = {}
        reg_fields = {
            "schema_version", "request_sha256", "journey_id", "cycle_id", "job_id",
            "source_sha", "authorization_ref", "a10_state_dir", "authorized_effects", "request",
        }
        acc_fields = {
            "schema_version", "request_sha256", "journey_id", "cycle_id", "job_id",
            "source_sha", "authorization_ref", "reservation_id", "receipt_id",
            "receipt_sha256", "response_bytes_sha256", "outcome", "selected_candidate_key",
            "local_correlation", "record_sha256",
        }
        for row in rows:
            row_key, kind, raw_body = row["key"], row["kind"], row["body"]
            try:
                body = json.loads(raw_body)
            except (ValueError, TypeError):
                raise OrchestrationError("A10_RESEARCH_JOURNAL_TAMPERED") from None
            require(type(body) is dict and raw_body == canonical_bytes(body).decode("utf-8"),
                    "A10_RESEARCH_JOURNAL_TAMPERED")
            if kind in ("A10ResearchRequestRegistered.v1", _DIRECT_RESEARCH_REGISTERED):
                require(set(body) == reg_fields and body["schema_version"] == kind,
                        "A10_RESEARCH_JOURNAL_TAMPERED")
                expected_sha = digest({k: v for k, v in body.items() if k != "request_sha256"})
                require(row_key == body["request_sha256"] == expected_sha
                        and row_key not in registered, "A10_RESEARCH_JOURNAL_TAMPERED")
                try:
                    validate_research_request(body["request"])
                except OpportunityError:
                    raise OrchestrationError("A10_RESEARCH_JOURNAL_TAMPERED") from None
                require(body["request"]["job_id"] == body["job_id"]
                        and body["request"]["source_sha"] == body["source_sha"],
                        "A10_RESEARCH_JOURNAL_TAMPERED")
                registered[row_key] = body
            else:
                direct = kind == _DIRECT_RESEARCH_ACCEPTED
                direct_fields = (acc_fields - {"reservation_id", "local_correlation"}) | {
                    "direct_binding_sha256", "transfer_origin", "native_transport", "accepted_at"}
                require((set(body) == direct_fields if direct else
                         set(body) in (acc_fields, acc_fields | {"accepted_at"}))
                        and body["schema_version"] == kind,
                        "A10_RESEARCH_JOURNAL_TAMPERED")
                expected_rec = digest({k: v for k, v in body.items() if k != "record_sha256"})
                require(row_key == body["request_sha256"] and body["record_sha256"] == expected_rec
                        and row_key in registered and row_key not in accepted,
                        "A10_RESEARCH_JOURNAL_TAMPERED")
                reg = registered[row_key]
                require((reg["schema_version"] == _DIRECT_RESEARCH_REGISTERED) == direct,
                        "A10_RESEARCH_JOURNAL_TAMPERED")
                if direct:
                    require(body["direct_binding_sha256"] == direct_research_binding(row_key)
                            and body["transfer_origin"] == "LOCAL_MARK_D_TRANSFER"
                            and body["native_transport"] == "NOT_VERIFIED", "A10_RESEARCH_JOURNAL_TAMPERED")
                require(
                    body["journey_id"] == reg["journey_id"]
                    and body["cycle_id"] == reg["cycle_id"]
                    and body["job_id"] == reg["job_id"]
                    and body["source_sha"] == reg["source_sha"]
                    and body["authorization_ref"] == reg["authorization_ref"],
                    "A10_RESEARCH_JOURNAL_TAMPERED",
                )
                if "accepted_at" in body:
                    try:
                        require(research_acceptance_time(body["accepted_at"]) >= research_instant(reg["request"]["as_of"]),
                                "A10_RESEARCH_JOURNAL_TAMPERED")
                    except OpportunityError:
                        raise OrchestrationError("A10_RESEARCH_JOURNAL_TAMPERED") from None
                accepted[row_key] = body
        return registered, accepted

    def _load_committed_a10_research_pair(self, request_sha256: str) -> tuple[dict, dict | None] | None:
        try:
            with self._read_database() as db:
                registered, accepted = self._validate_a10_research_journal_rows(db)
        except OrchestrationError as exc:
            if str(exc) == "JOURNAL_ABSENT":
                return None
            raise
        if request_sha256 not in registered:
            return None
        return registered[request_sha256], accepted.get(request_sha256)

    def register_a10_research_request(
        self,
        *,
        request: dict,
        a10_state_dir: str | Path,
        authorized_effects: Iterable[str],
        direct_research: bool = False,
    ) -> tuple[str, bool]:
        """Register one immutable A10 request with a caller-owned local grant.

        direct_research is trusted caller configuration, never an input/model field.
        It does not authorize provider effects or establish a native ChatGPT turn.
        """
        grant = self._grant()
        require(grant.route_id == "a10-m05-to-a03", "LOCAL_ROUTE_MISMATCH")
        try:
            validated = validate_research_request(request)
        except OpportunityError as exc:
            raise OrchestrationError(exc.code) from None
        require(type(direct_research) is bool and (not direct_research or grant.job_id != _ASSUMPTION_REAL_JOB),
                "A10_DIRECT_RESEARCH_SCOPE_INVALID")
        canonical_req = json.loads(artifact_bytes(validated).decode("utf-8"))
        require(canonical_req["job_id"] == grant.job_id, "JOB_ID_MISMATCH")
        require(canonical_req["source_sha"] == grant.source_sha, "JOB_SOURCE_SHA_MISMATCH")
        a10_root = local_path(a10_state_dir)
        require(a10_root != self._state_dir, "A10_RESEARCH_STATE_DIR_CONFLICT")
        effects = sorted(set(authorized_effects))
        require(
            all(type(e) is str for e in effects)
            and RESEARCH_REQUIRED_EFFECTS <= set(effects)
            and set(effects) <= set(canonical_req["allowed_effects"]),
            "PERMISSION_DENIED",
        )
        reg_body = {
            "schema_version": _DIRECT_RESEARCH_REGISTERED if direct_research else "A10ResearchRequestRegistered.v1",
            "journey_id": grant.journey_id,
            "cycle_id": grant.cycle_id,
            "job_id": grant.job_id,
            "source_sha": grant.source_sha,
            "authorization_ref": grant.authorization_ref,
            "a10_state_dir": str(a10_root),
            "authorized_effects": effects,
            "request": canonical_req,
        }
        request_sha256 = digest(reg_body)
        full_record = {**reg_body, "request_sha256": request_sha256}
        with self._database() as db:
            registered, _ = self._validate_a10_research_journal_rows(db)
            if request_sha256 in registered:
                require(registered[request_sha256] == full_record, "A10_RESEARCH_REQUEST_CONFLICT")
                return request_sha256, True
            for existing in registered.values():
                if existing["job_id"] == grant.job_id:
                    raise OrchestrationError("A10_RESEARCH_REQUEST_CONFLICT")
            self._journal(db, request_sha256, reg_body["schema_version"], full_record)
        return request_sha256, False

    @classmethod
    def discover_committed_a10_research(
        cls,
        *,
        state_dir: str | Path,
        a10_state_dir: str | Path,
        authorization_ref: str,
        include_accepted: bool = False,
        request_sha256: str | None = None,
        _read_deadline: float | None = None,
        direct_research: bool = False,
    ) -> tuple[A10ResearchCandidate, ...]:
        """Native Wake discovery by default. Direct lookup is exact-request only."""
        require(type(direct_research) is bool and (not direct_research or request_sha256 is not None),
                "A10_DIRECT_RESEARCH_SCOPE_INVALID")
        require(type(authorization_ref) is str and 0 < len(authorization_ref.strip()) <= 512,
                "LOCAL_AUTHORIZATION_REQUIRED")
        resolved_state = local_path(state_dir)
        resolved_a10 = local_path(a10_state_dir)
        require(resolved_state != resolved_a10, "A10_RESEARCH_STATE_DIR_CONFLICT")
        db_file = resolved_state / "production.sqlite"
        if not db_file.exists():
            return ()
        probe = cls(state_dir=resolved_state,
                    **({"_read_deadline": _read_deadline} if _read_deadline is not None else {}))
        try:
            with probe._read_database() as db:
                registered, accepted = cls._validate_a10_research_journal_rows(db)
        except OrchestrationError as exc:
            if str(exc) == "JOURNAL_ABSENT":
                return ()
            raise
        found: list[A10ResearchCandidate] = []
        for req_sha, reg in registered.items():
            probe._check_read_deadline()
            if (reg["schema_version"] == _DIRECT_RESEARCH_REGISTERED) != direct_research:
                continue
            if request_sha256 is not None and req_sha != request_sha256:
                continue
            if reg["authorization_ref"] != authorization_ref:
                continue
            try:
                if local_path(reg["a10_state_dir"]) != resolved_a10:
                    continue
                job_dir = local_path(resolved_a10 / reg["job_id"])
                req_path = local_path(job_dir / "research_request.json")
                if not req_path.is_file():
                    continue
                req_raw = read_local(req_path, limit=256 * 1024 + 16)
                if req_raw != artifact_bytes(reg["request"]) + b"\n":
                    continue
                acc = accepted.get(req_sha)
                accepted_receipt = None
                if acc is not None:
                    if not include_accepted:
                        continue
                    receipt_path = local_path(job_dir / "research_receipt.json")
                    resp_path = local_path(job_dir / "research_response.json")
                    if not receipt_path.is_file() or not resp_path.is_file():
                        continue
                    saved_receipt, _ = cls._read_json(receipt_path, limit=1024 * 1024)
                    saved_resp = read_local(resp_path, limit=RESEARCH_RESULT_MAX_BYTES)
                    if (
                        not cls._matches_research_acceptance(saved_receipt, acc)
                        or bytes_digest(artifact_bytes(saved_receipt)) != acc["receipt_sha256"]
                        or bytes_digest(saved_resp) != acc["response_bytes_sha256"]
                    ):
                        continue
                    validate_a10_research_receipt(
                        saved_receipt,
                        request_sha256=req_sha,
                        job_id=reg["job_id"],
                        source_sha=reg["source_sha"],
                    )
                    accepted_receipt = saved_receipt
                grant = LocalAuthorization(
                    journey_id=reg["journey_id"],
                    cycle_id=reg["cycle_id"],
                    job_id=reg["job_id"],
                    source_sha=reg["source_sha"],
                    authorization_ref=reg["authorization_ref"],
                    route_id="a10-m05-to-a03",
                    scope="SOURCE_ONLY_LOCAL",
                )
                found.append(A10ResearchCandidate(
                    request_sha256=req_sha,
                    journey_id=reg["journey_id"],
                    cycle_id=reg["cycle_id"],
                    job_id=reg["job_id"],
                    source_sha=reg["source_sha"],
                    authorization_ref=reg["authorization_ref"],
                    a10_state_dir=str(resolved_a10),
                    authorized_effects=tuple(reg["authorized_effects"]),
                    request=reg["request"],
                    grant=grant,
                    accepted_receipt=accepted_receipt,
                ))
            except Exception:
                continue
        probe._check_read_deadline()
        return tuple(found)

    @classmethod
    def open_committed_a10_research(
        cls,
        *,
        state_dir: str | Path,
        a10_state_dir: str | Path,
        authorization_ref: str,
        request_sha256: str,
        _read_deadline: float | None = None,
        direct_research: bool = False,
    ) -> tuple[ProductionPipelineOrchestrator, A10ResearchCandidate] | None:
        """Open a single verified committed A10 research owner + candidate by request digest."""
        matches = cls.discover_committed_a10_research(
            state_dir=state_dir,
            a10_state_dir=a10_state_dir,
            authorization_ref=authorization_ref,
            include_accepted=True,
            request_sha256=request_sha256,
            **({"direct_research": True} if direct_research else {}),
            **({"_read_deadline": _read_deadline} if _read_deadline is not None else {}),
        )
        if len(matches) != 1:
            return None
        cand = matches[0]
        owner = cls(
            state_dir=local_path(state_dir),
            source_sha=cand.source_sha,
            local_authorization=cand.grant,
            **({"_read_deadline": _read_deadline} if _read_deadline is not None else {}),
        )
        owner._check_read_deadline()
        return owner, cand

    def inspect_a10_research(self, request_sha256: str) -> tuple[dict, bytes] | None:
        """Read-only reopen check of persisted A10 M00 research receipt and raw response bytes."""
        grant = self._grant()
        require(grant.route_id == "a10-m05-to-a03", "LOCAL_ROUTE_MISMATCH")
        pair = self._load_committed_a10_research_pair(request_sha256)
        if pair is None:
            return None
        reg, acc = pair
        require(
            reg["journey_id"] == grant.journey_id
            and reg["cycle_id"] == grant.cycle_id
            and reg["job_id"] == grant.job_id
            and reg["source_sha"] == grant.source_sha
            and reg["authorization_ref"] == grant.authorization_ref,
            "A10_RESEARCH_SCOPE_MISMATCH",
        )
        if acc is None:
            return None
        job_dir = local_path(local_path(reg["a10_state_dir"]) / reg["job_id"])
        receipt_path = local_path(job_dir / "research_receipt.json")
        resp_path = local_path(job_dir / "research_response.json")
        require(receipt_path.is_file() and resp_path.is_file(), "A10_RESEARCH_RECEIPT_TAMPERED")
        saved_receipt, _ = self._read_json(receipt_path, limit=1024 * 1024)
        saved_resp = read_local(resp_path, limit=RESEARCH_RESULT_MAX_BYTES)
        require(
            self._matches_research_acceptance(saved_receipt, acc)
            and bytes_digest(artifact_bytes(saved_receipt)) == acc["receipt_sha256"]
            and bytes_digest(saved_resp) == acc["response_bytes_sha256"],
            "A10_RESEARCH_RECEIPT_TAMPERED",
        )
        try:
            validate_a10_research_receipt(
                saved_receipt,
                request_sha256=request_sha256,
                job_id=grant.job_id,
                source_sha=grant.source_sha,
            )
            validate_research_result_bytes(
                saved_resp,
                expected_request_sha256=request_sha256,
                expected_reservation_id=research_receipt_binding(saved_receipt),
            )
        except OpportunityError:
            raise OrchestrationError("A10_RESEARCH_RECEIPT_TAMPERED") from None
        return saved_receipt, saved_resp

    def inspect_a10_downstream(self, request_sha256: str, receipt: dict, raw: bytes) -> tuple[str, str | None]:
        """Read the original route's committed receipt without recovering or dispatching it."""
        outcome, proof = self._inspect_a10_downstream_receipt(request_sha256, receipt, raw)
        return outcome, proof.sha256 if proof is not None else None

    def inspect_a03_brain_request(
        self, request_sha256: str,
    ) -> tuple[str, A03CreativeBrainRequest | None]:
        """Rediscover one exact read-only A03 obligation from original A10 custody.

        The durable SUCCESS/outbox row is the discovery anchor, not a second
        task ledger. Existing WakeHub owns reservation and all send recovery.
        """
        from .a03_brain_request import A03CreativeBrainRequest

        assumption = self._read_owner_assumption_for_request(request_sha256)
        if assumption is not None:
            outcome, proof = self._inspect_assumption_intake(assumption)
        else:
            original = self.inspect_a10_research(request_sha256)
            if original is None:
                return "WAIT_M00_RECEIPT", None
            outcome, proof = self._inspect_a10_downstream_receipt(request_sha256, *original)
        if proof is None:
            return outcome, None
        grant = self._grant()
        artifact = local_path(self._state_dir / "creative" / "briefs" / (proof.output_sha256 + ".json"))
        require(proof.artifact_ref is not None and local_path(proof.artifact_ref) == artifact,
                "A03_INTAKE_ARTIFACT_MISMATCH")
        if artifact.stat().st_size > MAX_A03_BRIEF_BYTES:
            return "A03_BRAIN_REQUEST_TOO_LARGE", None
        brief_bytes = read_local(artifact, limit=MAX_A03_BRIEF_BYTES)
        return "A03_BRAIN_REQUEST_READY", A03CreativeBrainRequest.from_intake(
            authorization=grant, receipt=proof, brief_bytes=brief_bytes,
        )

    def _inspect_assumption_intake(self, body: dict) -> tuple[str, ProductionStageReceipt | None]:
        completed = self._assumption_completed(body)
        key = completed.spec.idempotency_key
        with self._read_database() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM outbox WHERE slot=?", (self._base_slot(self._grant()),)).fetchone()
            require(row is not None and row["key"] == key
                    and json.loads(row["completed"]) == completed.to_dict(),
                    "A10_OWNER_ASSUMPTION_CONFLICT")
            if row["state"] != "SUCCESS":
                return ("UNKNOWN" if row["state"] in ("RUNNING", "UNKNOWN") else "NOT_OBSERVED"), None
            require(row["witness"] is not None and row["dispatched"] is not None,
                    "DISPATCH_RECEIPT_BINDING")
            proof = self._finish_local(db, row, completed).event.receipt
            records = db.execute("SELECT body FROM journal WHERE key=? AND kind=?",
                                 (key, proof.schema_version)).fetchall()
            require(len(records) == 1 and json.loads(records[0]["body"]) == proof.to_dict(),
                    "DISPATCH_RECEIPT_BINDING")
            return "A03_INTAKE_VERIFIED", proof

    def _inspect_a10_downstream_receipt(
        self, request_sha256: str, receipt: dict, raw: bytes,
    ) -> tuple[str, ProductionStageReceipt | None]:
        """Reopen the same committed receipt; never dispatch or repair state."""
        grant = self._grant()
        require(grant.route_id == "a10-m05-to-a03", "LOCAL_ROUTE_MISMATCH")
        pair = self._load_committed_a10_research_pair(request_sha256)
        require(pair is not None and pair[1] is not None, "A10_RESEARCH_RECEIPT_REQUIRED")
        reg, accepted = pair
        require(
            (reg["journey_id"], reg["cycle_id"], reg["job_id"], reg["source_sha"], reg["authorization_ref"])
            == (grant.journey_id, grant.cycle_id, grant.job_id, grant.source_sha, grant.authorization_ref)
            and self._matches_research_acceptance(receipt, accepted)
            and bytes_digest(artifact_bytes(receipt)) == accepted["receipt_sha256"]
            and bytes_digest(raw) == accepted["response_bytes_sha256"],
            "A10_RESEARCH_SCOPE_MISMATCH",
        )
        outcome = json.loads(raw)["outcome"]
        if outcome in ("NO_SUITABLE_OPPORTUNITY", "INSUFFICIENT_EVIDENCE"):
            return outcome, None
        require(outcome == "SELECT", "A10_RESEARCH_OUTCOME_INVALID")
        with self._read_database() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM outbox WHERE slot=?", (self._base_slot(grant),)).fetchone()
            if row is None:
                return "NOT_OBSERVED", None
            if row["state"] != "SUCCESS":
                return ("UNKNOWN" if row["state"] in ("RUNNING", "UNKNOWN") else "NOT_OBSERVED"), None
            require(row["witness"] is not None and row["dispatched"] is not None,
                    "DISPATCH_RECEIPT_BINDING")
            completed = ProductionStageCompleted.from_dict(json.loads(row["completed"]))
            spec = completed.spec
            handoff = spec.local_handoff
            require(handoff is not None and row["key"] == spec.idempotency_key,
                    "LOCAL_COMPLETION_BINDING")
            producer, producer_bytes = self._read_json(Path(handoff.producer_result_ref))
            require(bytes_digest(producer_bytes) == handoff.producer_result_sha256
                    and producer["research_request_sha256"] == request_sha256
                    and producer["research_receipt_id"] == receipt["receipt_id"]
                    and producer["research_receipt_sha256"] == digest(receipt),
                    "A10_RESEARCH_SCOPE_MISMATCH")
            # On an already dispatched row this rechecks, never repairs, the
            # committed witness, exact producer bytes and consumer artifact.
            result = self._finish_local(db, row, completed)
            proof = result.event.receipt
            records = db.execute("SELECT body FROM journal WHERE key=? AND kind=?",
                                 (row["key"], proof.schema_version)).fetchall()
            require(len(records) == 1 and json.loads(records[0]["body"]) == proof.to_dict(),
                    "DISPATCH_RECEIPT_BINDING")
            return "A03_INTAKE_VERIFIED", proof

    @staticmethod
    def _write_immutable_bytes(path: Path, raw: bytes, *, limit: int) -> None:
        path = local_path(path)
        if path.exists():
            require(read_local(path, limit=limit) == raw, "A10_RESEARCH_RESULT_CONFLICT")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        local_path(path)
        try:
            with path.open("xb") as stream:
                stream.write(raw)
                stream.flush()
        except FileExistsError:
            require(read_local(path, limit=limit) == raw, "A10_RESEARCH_RESULT_CONFLICT")

    def accept_a10_research_result(
        self,
        request_sha256: str,
        *,
        observation: ProjectAssistantObservation,
    ) -> tuple[dict, bool]:
        """Persist exact Brain research response bytes + receipt before downstream processing."""
        grant = self._grant()
        require(grant.route_id == "a10-m05-to-a03", "LOCAL_ROUTE_MISMATCH")
        require(
            isinstance(observation, ProjectAssistantObservation)
            and observation.verified_by_doorbell
            and observation.kind == "A10_RESEARCH"
            and observation.request_sha256 == request_sha256
            and type(observation.assistant_bytes) is bytes
            and bytes_digest(observation.assistant_bytes) == observation.assistant_sha256,
            "WAKEHUB_CORRELATED_OBSERVATION_REQUIRED",
        )
        return self._accept_a10_research_bytes(
            request_sha256, response_bytes=observation.assistant_bytes,
            response_sha256=observation.assistant_sha256, binding=observation.reservation_id,
            local_correlation={
                "document": observation.document, "turn_ref": observation.turn_ref,
                "chat_url": observation.chat_url, "assistant_sha256": observation.assistant_sha256,
                "reservation_id": observation.reservation_id,
            }, direct=False)

    def accept_a10_direct_research_result(
        self, request_sha256: str, *, response_path: str | Path, response_sha256: str,
    ) -> tuple[dict, bool]:
        """Accept an exact local Mark D transfer, not an authenticated native turn.

        A trusted local caller must have supplied this owner's matching LocalAuthorization
        and the pinned response path/hash independently of the response itself.
        No model/room/transport identity is inferred from bytes or hashes.
        """
        self._grant()
        response_bytes = read_local(local_path(response_path), limit=RESEARCH_RESULT_MAX_BYTES)
        require(bytes_digest(response_bytes) == response_sha256, "A10_RESEARCH_RESPONSE_INVALID")
        return self._accept_a10_research_bytes(
            request_sha256, response_bytes=response_bytes, response_sha256=response_sha256,
            binding=direct_research_binding(request_sha256), local_correlation=None, direct=True)

    def _accept_a10_research_bytes(
        self, request_sha256: str, *, response_bytes: bytes, response_sha256: str, binding: str,
        local_correlation: dict | None, direct: bool,
    ) -> tuple[dict, bool]:
        grant = self._grant()
        require(grant.route_id == "a10-m05-to-a03", "LOCAL_ROUTE_MISMATCH")
        try:
            parsed_response, checked_bytes, checked_sha = validate_research_result_bytes(
                response_bytes, expected_request_sha256=request_sha256,
                expected_reservation_id=binding,
            )
        except OpportunityError as exc:
            raise OrchestrationError(exc.code) from None
        require(checked_bytes == response_bytes and checked_sha == response_sha256,
                "A10_RESEARCH_RESPONSE_INVALID")

        pair = self._load_committed_a10_research_pair(request_sha256)
        require(pair is not None, "A10_RESEARCH_REQUEST_NOT_FOUND")
        reg, _ = pair
        require((reg["schema_version"] == _DIRECT_RESEARCH_REGISTERED) == direct,
                "A10_RESEARCH_ORIGIN_MISMATCH")
        require(
            reg["journey_id"] == grant.journey_id
            and reg["cycle_id"] == grant.cycle_id
            and reg["job_id"] == grant.job_id
            and reg["source_sha"] == grant.source_sha
            and reg["authorization_ref"] == grant.authorization_ref,
            "A10_RESEARCH_SCOPE_MISMATCH",
        )
        job_dir = local_path(local_path(reg["a10_state_dir"]) / reg["job_id"])
        req_path = local_path(job_dir / "research_request.json")
        require(req_path.is_file() and read_local(req_path, limit=256 * 1024 + 16) == artifact_bytes(reg["request"]) + b"\n",
                "A10_RESEARCH_REQUEST_TAMPERED")
        resp_path = local_path(job_dir / "research_response.json")
        receipt_path = local_path(job_dir / "research_receipt.json")
        with self._database() as db:
            registered, accepted = self._validate_a10_research_journal_rows(db)
            require(registered.get(request_sha256) == reg, "A10_RESEARCH_REQUEST_NOT_FOUND")

            assumption = self._read_owner_assumption(db, request_sha256, reg)
            if assumption is not None:
                require(assumption["schema_version"] != _DIRECT_OWNER_ASSUMPTION,
                        "A10_OWNER_ASSUMPTION_ALREADY_SELECTED")
                from base64 import b64encode

                kind = "A10LateResearchObservedOnly.v1"
                require(assumption["original_reservation_id"] == binding,
                        "A10_OWNER_ASSUMPTION_ORIGINAL_MISMATCH")
                prior_observed = self._read_late_m00_evidence(db, request_sha256, binding)
                observed_only = {
                    "schema_version": kind, "request_sha256": request_sha256,
                    "reservation_id": binding, "correlation": local_correlation,
                    "bytes_b64": b64encode(checked_bytes).decode("ascii"),
                    "outcome": parsed_response["outcome"], "owner_assumption_sha256": digest(assumption),
                }
                if prior_observed is None:
                    self._journal(db, request_sha256, kind, observed_only)
                else:
                    require(prior_observed == observed_only, "A10_LATE_M00_EVIDENCE_CONFLICT")
                # Return only a closed sentinel; no raw private bytes leave the dedicated evidence path.
                return {"schema_version": kind, "outcome": parsed_response["outcome"]}, prior_observed is not None
            if request_sha256 in accepted:
                accepted_at = accepted[request_sha256].get("accepted_at")
            else:
                orphan = None
                if receipt_path.exists():
                    # Files may have survived a rolled-back acceptance. The immutable
                    # writer below compares the entire reconstructed receipt.
                    orphan, _ = self._read_json(receipt_path, limit=1024 * 1024)
                accepted_at = None
                if orphan is None or "accepted_at" in orphan:
                    now = self._research_receiver_now().isoformat().replace("+00:00", "Z")
                    accepted_at = orphan["accepted_at"] if orphan is not None else now
                    try:
                        require(research_instant(reg["request"]["as_of"])
                                <= research_acceptance_time(accepted_at) <= research_instant(now),
                                "A10_RESEARCH_ACCEPTANCE_TIME_INVALID")
                    except OpportunityError:
                        raise OrchestrationError("A10_RESEARCH_ACCEPTANCE_TIME_INVALID") from None
            try:
                receipt = make_a10_research_receipt(
                    request_sha256=request_sha256,
                    journey_id=grant.journey_id,
                    cycle_id=grant.cycle_id,
                    job_id=grant.job_id,
                    source_sha=grant.source_sha,
                    authorization_ref=grant.authorization_ref,
                    **({"direct_binding_sha256": binding} if direct else
                       {"reservation_id": binding, "local_correlation": local_correlation}),
                    response_bytes=checked_bytes,
                    response_ref=str(resp_path),
                    accepted_at=accepted_at,
                )
            except OpportunityError as exc:
                raise OrchestrationError(exc.code) from None
            receipt_sha = bytes_digest(artifact_bytes(receipt))
            acc_body = {
                "schema_version": _DIRECT_RESEARCH_ACCEPTED if direct else "A10ResearchResultAccepted.v1",
                "request_sha256": request_sha256,
                "journey_id": grant.journey_id,
                "cycle_id": grant.cycle_id,
                "job_id": grant.job_id,
                "source_sha": grant.source_sha,
                "authorization_ref": grant.authorization_ref,
                "receipt_id": receipt["receipt_id"],
                "receipt_sha256": receipt_sha,
                "response_bytes_sha256": checked_sha,
                "outcome": receipt["outcome"],
                "selected_candidate_key": receipt["selected_candidate_key"],
                **({k: receipt[k] for k in ("direct_binding_sha256", "transfer_origin", "native_transport")}
                   if direct else {"reservation_id": binding, "local_correlation": local_correlation}),
            }
            if accepted_at is not None:
                acc_body["accepted_at"] = accepted_at
            acc_full = {**acc_body, "record_sha256": digest(acc_body)}

            if request_sha256 in accepted:
                require(accepted[request_sha256] == acc_full, "A10_RESEARCH_RESULT_CONFLICT")
                require(
                    resp_path.is_file() and read_local(resp_path, limit=RESEARCH_RESULT_MAX_BYTES) == checked_bytes
                    and receipt_path.is_file() and read_local(receipt_path, limit=1024 * 1024) == artifact_bytes(receipt) + b"\n",
                    "A10_RESEARCH_RECEIPT_TAMPERED",
                )
                return receipt, True
            # Persist immutable files before committing acceptance row.
            self._write_immutable_bytes(resp_path, checked_bytes, limit=RESEARCH_RESULT_MAX_BYTES)
            self._write_immutable_bytes(receipt_path, artifact_bytes(receipt) + b"\n", limit=1024 * 1024)
            self._journal(db, request_sha256, acc_body["schema_version"], acc_full)

        reopened = self.inspect_a10_research(request_sha256)
        require(reopened is not None and reopened == (receipt, checked_bytes),
                "A10_RESEARCH_RECEIPT_TAMPERED")
        return receipt, False

    def continue_a10_research(self, request_sha256: str) -> tuple[dict, DispatchResult | None]:
        """Resume M00 -> M01/M02/M04/M05 -> A03 intake from a committed accepted M00 receipt."""
        from ai_commerce.opportunity.bridge.cli import run_automation

        grant = self._grant()
        require(grant.route_id == "a10-m05-to-a03", "LOCAL_ROUTE_MISMATCH")
        assumption = self._read_owner_assumption_for_request(request_sha256)
        if assumption is not None:
            return {"status": "HOLD", "reason": "A10_OWNER_ASSUMPTION_SELECTED",
                    "next_step": "OBSERVE_M00_ONLY"}, None
        pair = self._load_committed_a10_research_pair(request_sha256)
        require(pair is not None and pair[1] is not None, "A10_RESEARCH_RECEIPT_REQUIRED")
        reg, _ = pair
        require(
            reg["journey_id"] == grant.journey_id
            and reg["cycle_id"] == grant.cycle_id
            and reg["job_id"] == grant.job_id
            and reg["source_sha"] == grant.source_sha
            and reg["authorization_ref"] == grant.authorization_ref,
            "A10_RESEARCH_SCOPE_MISMATCH",
        )
        a10_root = local_path(reg["a10_state_dir"])
        producer_result = run_automation(
            reg["request"],
            base_dir=a10_root,
            source_sha=grant.source_sha,
            state_dir=a10_root,
            mode="brain-research",
            permissions=tuple(reg["authorized_effects"]),
            production=self,
            **({"direct_research": True} if reg["schema_version"] == _DIRECT_RESEARCH_REGISTERED else {}),
        )
        return producer_result, self.last_result
