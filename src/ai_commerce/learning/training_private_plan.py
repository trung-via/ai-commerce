"""Pure owner-local two-round plan, never enrollment or Send authority."""
from dataclasses import dataclass

from ai_commerce.hostops_v3.contract import Denied, canonical, decode, shape
from ai_commerce.remote.cdp_doorbell import TrainingDotReturn

from .training_admission import TrainingLaunchBinding
from .training_grade import TrainingGradeAuthority, _hex, native_offer_manifest
from .training_pilot import Round, frozen_training_requests

_SCHEMA = "TrainingPrivatePlan.v1"
_MAX = 65536


@dataclass(frozen=True, slots=True, repr=False)
class TrainingPrivateOffer:
    turn: TrainingDotReturn
    message: str
    case_sha256: str
    rubric_sha256: str
    baseline_slot: int
    blind_map_nonce: str
    not_before: int


@dataclass(frozen=True, slots=True, repr=False)
class TrainingPrivatePlan:
    pilot_id: str
    rounds: tuple[Round, Round]
    offers: tuple[TrainingPrivateOffer, TrainingPrivateOffer]


def parse_training_private_plan(raw: bytes) -> TrainingPrivatePlan:
    """Parse exact canonical bytes without I/O or authority."""
    try:
        if type(raw) is not bytes or not 0 < len(raw) <= _MAX:
            raise ValueError
        body = decode(raw, _MAX)
        shape(body, "schema pilot_id rounds offers")
        if raw != canonical(body) or body["schema"] != _SCHEMA:
            raise ValueError
        if not (type(body["rounds"]) is list and len(body["rounds"]) == 2
                and type(body["offers"]) is list and len(body["offers"]) == 2):
            raise ValueError
        rounds = []
        for row in body["rounds"]:
            shape(row, "label variant rubric case_ref min_gain")
            rounds.append(Round(**row))
        frozen = tuple(rounds)
        requests = frozen_training_requests(body["pilot_id"], frozen)
        offers = []
        for row, request in zip(body["offers"], requests, strict=True):
            shape(row, "request_sha256 reservation_id artifact_refs message case_sha256 rubric_sha256 baseline_slot blind_map_nonce not_before")
            if not (type(row["artifact_refs"]) is list and len(row["artifact_refs"]) == 2
                    and all(_hex(x) for x in (
                        row["request_sha256"], row["reservation_id"], *row["artifact_refs"],
                        row["case_sha256"], row["rubric_sha256"], row["blind_map_nonce"],
                    )) and type(row["message"]) is str and row["message"].isascii()
                    and 0 < len(row["message"]) <= 8192 and type(row["baseline_slot"]) is int
                    and row["baseline_slot"] in (0, 1) and type(row["not_before"]) is int
                    and 0 <= row["not_before"] <= 2**53 - 1):
                raise ValueError
            turn = TrainingDotReturn(row["request_sha256"], row["reservation_id"], request.round_id,
                                     tuple(row["artifact_refs"]), outcome_version=2)
            if not turn.matches_request(row["message"]):
                raise ValueError
            offers.append(TrainingPrivateOffer(turn, row["message"], row["case_sha256"],
                                               row["rubric_sha256"], row["baseline_slot"],
                                               row["blind_map_nonce"], row["not_before"]))
        first, second = offers
        if (first.case_sha256 == second.case_sha256
                or first.turn.request_sha256 == second.turn.request_sha256
                or first.turn.reservation_id == second.turn.reservation_id
                or first.blind_map_nonce == second.blind_map_nonce
                or len(set(first.turn.artifact_refs + second.turn.artifact_refs)) != 4):
            raise ValueError
        return TrainingPrivatePlan(body["pilot_id"], frozen, tuple(offers))
    except (Denied, ValueError, TypeError, KeyError, OSError, RecursionError, UnicodeError):
        raise ValueError("TRAINING_PRIVATE_PLAN_UNVERIFIED") from None


def private_plan_manifest_digests(
    raw: bytes, launch: TrainingLaunchBinding, authority: TrainingGradeAuthority,
) -> tuple[str, str]:
    """Prepare ordered grant manifests; the protected caller supplies real native pins."""
    if type(launch) is not TrainingLaunchBinding or type(authority) is not TrainingGradeAuthority:
        raise ValueError("TRAINING_PRIVATE_PLAN_UNVERIFIED")
    plan = parse_training_private_plan(raw)
    manifests = tuple(native_offer_manifest(
        offer.turn, message=offer.message, source_sha=launch.source_sha,
        case_sha256=offer.case_sha256, rubric_sha256=offer.rubric_sha256,
        dot_target_sha256=launch.dot_target_sha256, account_id=launch.account_id, owner_room=launch.owner_room,
        route_generation=launch.route_generation, baseline_slot=offer.baseline_slot,
        blind_map_nonce=offer.blind_map_nonce, not_before=offer.not_before, authority=authority,
    )[1] for offer in plan.offers)
    if len(manifests) != 2 or manifests[0] == manifests[1]:
        raise ValueError("TRAINING_PRIVATE_PLAN_UNVERIFIED")
    return manifests
