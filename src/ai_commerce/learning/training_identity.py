"""Disjoint identities for the Training protected wire only."""
from dataclasses import dataclass
import re


@dataclass(frozen=True, repr=False)
class TrainingOwnerRoomIdentity:
    """Signed Training room scope, never an account or a live witness."""
    native_run_sha256: str
    anchor_sha256: str


def training_identity_fields(account_id, room):
    """Keep historical literals unchanged; no cross-mode fallback."""
    if room is None and type(account_id) is str and re.fullmatch(r"[A-Za-z0-9_.:@-]{1,256}", account_id):
        return {"account_id": account_id}
    if (account_id is None and type(room) is TrainingOwnerRoomIdentity
            and all(type(x) is str and re.fullmatch(r"[a-f0-9]{64}", x) for x in
                    (room.native_run_sha256, room.anchor_sha256))):
        return {"owner_room": {"native_run_sha256": room.native_run_sha256,
                               "anchor_sha256": room.anchor_sha256}}
    raise ValueError("TRAINING_ADMISSION_UNVERIFIED")
