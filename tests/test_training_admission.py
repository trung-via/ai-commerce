"""Offline purpose binding, with independent, ephemeral OpenSSH fixtures."""
from dataclasses import replace
from hashlib import sha256
import base64
from pathlib import Path
from shutil import which
from subprocess import run

import pytest

from ai_commerce.hostops_v3.contract import canonical
from ai_commerce.learning.training_admission import (
    TrainingLaunchBinding, TrainingOwnerEnrollment, prepare_training_admission_body,
    verify_training_admission,
)
from ai_commerce.learning.training_grade import TrainingGradeAuthority


def test_exact_training_owner_grant_is_not_generic_authority(tmp_path):
    available = which("ssh-keygen")
    if not available:
        pytest.skip("OpenSSH fixture support unavailable")
    binary = Path(available).resolve()
    bw = sha256(binary.read_bytes()).hexdigest()

    def key(name):
        private = tmp_path / name
        run([str(binary), "-q", "-t", "ed25519", "-N", "", "-f", str(private)], check=True)
        public_key = private.with_suffix(".pub").read_text().split()[:2]
        return private, public_key

    private, public = key("owner")
    _, other_public = key("grader")
    owner_name, grader_name = "training-owner-test", "training-grader-test"

    def pin(name, principal, public_key):
        policy = tmp_path / name
        policy.write_text(" ".join([principal, *public_key]) + "\n")
        return policy, sha256(policy.read_bytes()).hexdigest()

    owner_policy, digest = pin("owner-signers", owner_name, public)
    grader_policy, grader_digest = pin("grader-signers", grader_name, other_public)
    launch = TrainingLaunchBinding(
        source_sha="1" * 40, launch_instance="12345678-abcd-1234-abcd-1234567890ab",
        windows_sid="S-1-5-21-1-2-3-1000", account_id="acct-owner-1",
        route_generation=1, dot_target_sha256="9" * 64,
    )
    enrollment = TrainingOwnerEnrollment(
        owner_name, owner_policy, digest, binary, bw, grader_name, grader_digest,
    )
    authority = TrainingGradeAuthority(grader_name, grader_policy, grader_digest, binary, bw)
    manifests = ("2" * 64, "3" * 64)
    grant = {
        "schema": "TrainingNativeOwnerAdmission.v1", "owner_principal": owner_name,
        "issued_at": 90, "expires_at": 200,
        "binding": {
            "source_sha": launch.source_sha, "launch_instance": launch.launch_instance,
            "windows_sid": launch.windows_sid, "account_id": launch.account_id,
            "route_id": "decision-project", "route_generation": launch.route_generation,
            "dot_target_sha256": launch.dot_target_sha256, "manifests": list(manifests),
            "grader_principal": grader_name, "grader_policy_sha256": grader_digest,
        },
    }

    def envelope(body, namespace="training-v2-owner-admission@ai-commerce"):
        data = tmp_path / "fixture-message"
        data.write_bytes(canonical(body))
        signed = run([str(binary), "-Y", "sign", "-f", str(private), "-n", namespace, str(data)],
                     check=True, capture_output=True)
        assert signed.returncode == 0
        sig = data.with_suffix(".sig")
        raw = canonical({"body": body, "signature_b64": base64.b64encode(sig.read_bytes()).decode()})
        sig.unlink()
        return raw

    proposal = prepare_training_admission_body(
        enrollment, launch, manifests, authority, issued_at=90, expires_at=200, now=100)
    assert canonical(proposal) == canonical(grant)
    # Unsigned proposal is not an admission or a Start, even with valid public pins.
    with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
        verify_training_admission(canonical(proposal), enrollment, launch, manifests, authority, now=100)
    for wrong_launch in (replace(launch, account_id=""), replace(launch, source_sha="not-a-sha"),
                         replace(launch, launch_instance="stale-instance")):
        with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
            prepare_training_admission_body(enrollment, wrong_launch, manifests, authority,
                                            issued_at=90, expires_at=200, now=100)
    for wrong_manifests in ((manifests[0], manifests[0]), (manifests[0],), ("invalid", manifests[1])):
        with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
            prepare_training_admission_body(enrollment, launch, wrong_manifests, authority,
                                            issued_at=90, expires_at=200, now=100)
    for issued, expires in ((101, 200), (90, 100), (0, 3601), (True, 200)):
        with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
            prepare_training_admission_body(enrollment, launch, manifests, authority,
                                            issued_at=issued, expires_at=expires, now=100)
    with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
        prepare_training_admission_body(enrollment, launch, manifests,
                                        replace(authority, allowed_signers_sha256="0" * 64),
                                        issued_at=90, expires_at=200, now=100)
    exact = envelope(proposal)
    verify_training_admission(exact, enrollment, launch, manifests, authority, now=100)
    for binding in (replace(launch, account_id="acct-other"),
                    replace(launch, source_sha="a" * 40), replace(launch, route_generation=2),
                    replace(launch, windows_sid="S-1-5-21-1-2-3-1001"),
                    replace(launch, launch_instance="00000000-abcd-1234-abcd-1234567890ab")):
        with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
            verify_training_admission(exact, enrollment, binding, manifests, authority, now=100)
    for supplied in (manifests[::-1], (manifests[0], manifests[0])):
        with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
            verify_training_admission(exact, enrollment, launch, supplied, authority, now=100)
    with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
        verify_training_admission(exact, enrollment, launch, manifests, authority, now=200)
    other_namespace = envelope(grant, "training-v2-independent-grade@ai-commerce")
    with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
        verify_training_admission(other_namespace, enrollment, launch, manifests, authority, now=100)
    # A differently labelled policy must not hide reuse of the same key.
    copied, copied_digest = pin("same-key-signers", grader_name, public)
    same_enrol = replace(enrollment, independent_grader_policy_sha256=copied_digest)
    same_grader = replace(authority, allowed_signers=copied, allowed_signers_sha256=copied_digest)
    same_key = envelope({**grant, "binding": {**grant["binding"], "grader_policy_sha256": copied_digest}})
    with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
        verify_training_admission(same_key, same_enrol, launch, manifests, same_grader, now=100)

    # Same keypair fixture, different explicit owner-local scope, actual OpenSSH signature.
    from ai_commerce.learning.training_admission import OWNER_LOCAL_TRUE_FLAT
    from ai_commerce.learning.training_identity import TrainingOwnerRoomIdentity
    local_launch = replace(launch,account_id=None,owner_room=TrainingOwnerRoomIdentity("a"*64,"b"*64))
    local_owner = replace(enrollment,trust_mode=OWNER_LOCAL_TRUE_FLAT)
    local_body = prepare_training_admission_body(local_owner,local_launch,manifests,authority,
        issued_at=90,expires_at=200,now=100)
    assert local_body["schema"] == "TrainingNativeOwnerAdmissionRoom.v2"
    assert local_body["binding"]["trust_mode"] == OWNER_LOCAL_TRUE_FLAT
    exact_local = envelope(local_body,"training-v2-owner-room-admission@ai-commerce")
    verify_training_admission(exact_local,local_owner,local_launch,manifests,authority,now=100)
    for alternate in (enrollment, replace(local_owner,trust_mode="UNKNOWN")):
        with pytest.raises(ValueError):
            verify_training_admission(exact_local,alternate,local_launch,manifests,authority,now=100)
    with pytest.raises(ValueError):
        prepare_training_admission_body(local_owner,launch,manifests,authority,
            issued_at=90,expires_at=200,now=100)
    isolated_room = envelope(prepare_training_admission_body(enrollment,local_launch,manifests,authority,
        issued_at=90,expires_at=200,now=100),"training-v2-owner-room-admission@ai-commerce")
    with pytest.raises(ValueError):
        verify_training_admission(isolated_room,local_owner,local_launch,manifests,authority,now=100)
