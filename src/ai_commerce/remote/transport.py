"""GitHub REST evidence channel. No AIOS tokens, no auto merge to main."""
from __future__ import annotations
import base64
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

from ai_commerce.engineering.git_byte_consistency import assert_candidate_git_filter_consistency
from ai_commerce.engineering.runner import _snapshot
from ai_commerce.engineering.source_safety import checked_path
from .candidate_policy import (
    EVIDENCE_MARKER, canonical, commit_evidence, evidence_digest,
    validate_candidate_evidence, candidate_accepted, has_scope_review,
)
from .github_artifact_authority import GitHubRestArtifactAuthority
from .validation import HEX_SHA, SHA256, snapshot_git, snapshot_tree_modes, validate_snapshot_paths
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class RemoteTransportError(RuntimeError):
    pass


class CandidateIntegrityError(RemoteTransportError):
    """Workspace bytes do not match the verified EF01 manifest."""


SNAPSHOT_STATUS = "SOURCE_SNAPSHOT_READY"
SNAPSHOT_MARKER = "EF02 SOURCE SNAPSHOT V1\n\n"
_FILE_MODES = {"100644", "100755"}


def snapshot_changes(base: dict, target: dict) -> dict:
    return {path: target.get(path) for path in sorted(set(base) | set(target))
            if base.get(path) != target.get(path)}


def _check_snapshot_changes(base: dict, changes: dict, allowed_paths: list[str]) -> None:
    paths = list(changes)
    if not paths or not set(paths) <= set(allowed_paths):
        raise CandidateIntegrityError("SNAPSHOT_SCOPE_OR_EMPTY_DIFF")
    validate_snapshot_paths(allowed_paths, {p: v[0] for p, v in base.items()})
    for path, new in changes.items():
        old = base.get(path)
        if (new is not None and (new[0] not in _FILE_MODES or new[1] != "blob") or
                old is not None and new is not None and old[0] != new[0]):
            raise CandidateIntegrityError("SNAPSHOT_UNSUPPORTED_MODE")


def _blob_sha(raw: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()


class GitHubTransport:
    def __init__(self, repo: str, token: str):
        if not token or "/" not in repo or repo.count("/") != 1:
            raise RemoteTransportError("GITHUB_TRANSPORT_UNAVAILABLE")
        self.repo, self.token = repo, token
        self.prefix = "https://api.github.com/repos/" + repo

    def api(self, method: str, path: str, data: dict | None = None) -> dict:
        url = self.prefix + path
        raw = json.dumps(data, sort_keys=True).encode("utf-8") if data is not None else None
        req = Request(url, data=raw, method=method,
                      headers={"Authorization": "Bearer " + self.token,
                               "Accept": "application/vnd.github+json",
                               "X-GitHub-Api-Version": "2022-11-28",
                               "Content-Type": "application/json",
                               "User-Agent": "ai-commerce-ef02"})
        try:
            with urlopen(req, timeout=35) as stream:
                return json.loads(stream.read().decode("utf-8")) if method != "DELETE" else {}
        except HTTPError as exc:
            raise RemoteTransportError("GITHUB_HTTP_" + str(exc.code)) from exc
        except (URLError, TimeoutError) as exc:
            raise RemoteTransportError("GITHUB_TRANSPORT_UNKNOWN") from exc

    def attempt_key(self, attempt_id: str) -> str:
        return hashlib.sha256((self.repo + ":" + attempt_id).encode("utf-8")).hexdigest()[:32]

    def _create_ref(self, ref: str, sha: str) -> None:
        self.api("POST", "/git/refs", {"ref": "refs/heads/" + ref, "sha": sha})

    def _read_exact_ref(self, name: str) -> str | None:
        try:
            ref = self.api("GET", "/git/ref/heads/" + name)
        except RemoteTransportError as exc:
            if str(exc) == "GITHUB_HTTP_404":
                return None
            raise
        obj = ref.get("object", {})
        if (ref.get("ref") != "refs/heads/" + name or obj.get("type") != "commit"
                or not HEX_SHA.fullmatch(obj.get("sha", ""))):
            raise RemoteTransportError("SNAPSHOT_REF_INVALID")
        return obj["sha"]

    def _snapshot_commit(self, sha: str) -> dict:
        if not isinstance(sha, str) or not HEX_SHA.fullmatch(sha):
            raise RemoteTransportError("SNAPSHOT_COMMIT_INVALID")
        commit = self.api("GET", "/git/commits/" + sha)
        if commit.get("sha") != sha or not HEX_SHA.fullmatch(commit.get("tree", {}).get("sha", "")):
            raise RemoteTransportError("SNAPSHOT_COMMIT_INVALID")
        return commit

    def _snapshot_claim_exists(self, identity: dict, *, proof: dict | None = None) -> bool:
        attempt = identity["attempt_id"]
        sha = self._read_exact_ref("ef02/claims/" + self.attempt_key(attempt))
        if sha is None:
            return False
        claim = self._snapshot_commit(sha)
        source = identity.get("claim_source_sha", identity["source_sha"])
        base = self._snapshot_commit(source)
        message = f"EF02 CLAIM\n\nfingerprint={identity['fingerprint']}\nattempt_id={attempt}"
        actual = claim.get("message", "")
        if identity["operation"]["kind"] != "FAILED_EF02_SOURCE":
            message += "\nsnapshot_proof_sha256="
            digest = actual.removeprefix(message)
            if (not SHA256.fullmatch(digest) or not actual.startswith(message)
                    or proof is not None and evidence_digest(proof) != digest):
                raise RemoteTransportError("SNAPSHOT_CLAIM_CONFLICT")
            message += digest
        if (actual != message or [p.get("sha") for p in claim.get("parents", [])] != [source]
                or claim["tree"]["sha"] != base["tree"]["sha"]):
            raise RemoteTransportError("SNAPSHOT_CLAIM_CONFLICT")
        return True

    def claim_source_snapshot(self, identity: dict, proof: dict) -> None:
        if self._snapshot_claim_exists(identity):
            raise RemoteTransportError("SNAPSHOT_EXISTING_CLAIM_HOLD")
        try:
            claimed = self.claim(source_sha=identity["source_sha"], attempt_id=identity["attempt_id"],
                                 fingerprint=identity["fingerprint"],
                                 snapshot_proof_sha256=evidence_digest(proof))
        except RemoteTransportError as exc:
            raise RemoteTransportError("SNAPSHOT_CLAIM_UNCONFIRMED") from exc
        if claimed != "CLAIMED" or not self._snapshot_claim_exists(identity, proof=proof):
            raise RemoteTransportError("SNAPSHOT_CLAIM_UNCONFIRMED")

    def _tree_entries(self, tree_sha: str, *, strict: bool = False) -> dict:
        payload = self.api("GET", "/git/trees/" + tree_sha + "?recursive=1")
        if payload.get("truncated"):
            raise RemoteTransportError("INTEGRATION_TREE_TRUNCATED")
        rows = payload.get("tree", [])
        entries = {e["path"]: (e["mode"], e["type"], e["sha"])
                   for e in rows if e["type"] in ("blob", "commit")}
        if strict and (payload.get("sha") != tree_sha or payload.get("truncated") is not False
                       or len(rows) > 100000 or len({e["path"] for e in rows}) != len(rows)
                       or any(e["type"] not in ("blob", "commit", "tree") for e in rows)):
            raise RemoteTransportError("SNAPSHOT_TREE_UNPROVEN")
        return entries

    def _snapshot_blob(self, sha: str, *, remaining: int) -> bytes:
        blob = self.api("GET", "/git/blobs/" + sha)
        content = blob.get("content", "")
        if (blob.get("sha") != sha or blob.get("encoding") != "base64"
                or type(blob.get("size")) is not int or not 0 <= blob["size"] <= remaining
                or len(content) > 2 * remaining + 16):
            raise RemoteTransportError("SNAPSHOT_BLOB_INVALID")
        raw = base64.b64decode(content.replace("\n", ""), validate=True)
        if len(raw) != blob["size"] or _blob_sha(raw) != sha:
            raise RemoteTransportError("SNAPSHOT_BLOB_INVALID")
        return raw

    def read_source_snapshot(self, identity: dict, *, expected: dict | None = None,
                             hold_if_claimed: bool = False) -> dict | None:
        """Read an immutable source-only ref and independently verify its tree manifest."""
        name = "ef02/snapshot/" + self.attempt_key(identity["attempt_id"])
        sha = self._read_exact_ref(name)
        if sha is None:
            if hold_if_claimed and self._snapshot_claim_exists(identity):
                raise RemoteTransportError("SNAPSHOT_EXISTING_CLAIM_HOLD")
            return None
        commit = self._snapshot_commit(sha)
        message = commit.get("message", "")
        if not message.startswith(SNAPSHOT_MARKER):
            raise RemoteTransportError("SNAPSHOT_REF_CONFLICT")
        proof = json.loads(message[len(SNAPSHOT_MARKER):])
        if (not isinstance(proof, dict) or message != SNAPSHOT_MARKER + canonical(proof)
                or set(proof) != {"identity", "status", "manifest", "tracked_diff_sha256", "tree_sha",
                                  "source_evidence"}
                or proof["identity"] != identity or proof["status"] != SNAPSHOT_STATUS
                or not SHA256.fullmatch(proof["tracked_diff_sha256"])
                or not isinstance(proof["source_evidence"], dict)
                or [p.get("sha") for p in commit.get("parents", [])] != [identity["source_sha"]]
                or commit["tree"]["sha"] != proof["tree_sha"]
                or expected is not None and proof != expected):
            raise RemoteTransportError("SNAPSHOT_REF_CONFLICT")
        if not self._snapshot_claim_exists(identity, proof=proof):
            raise RemoteTransportError("SNAPSHOT_CLAIM_MISSING")
        base = self._snapshot_commit(identity["source_sha"])
        original = self._tree_entries(base["tree"]["sha"], strict=True)
        modified = self._tree_entries(proof["tree_sha"], strict=True)
        changes = snapshot_changes(original, modified)
        _check_snapshot_changes(original, changes, identity["allowed_paths"])
        manifest = {}
        budget = 16 * 1024 * 1024
        for path, new in changes.items():
            if new is None:
                manifest[path] = {"mode": None, "sha256": None}
                continue
            raw = self._snapshot_blob(new[2], remaining=budget)
            budget -= len(raw)
            manifest[path] = {"mode": new[0], "sha256": hashlib.sha256(raw).hexdigest()}
        if manifest != proof["manifest"]:
            raise RemoteTransportError("SNAPSHOT_MANIFEST_MISMATCH")
        return {"status": SNAPSHOT_STATUS, "snapshot_sha": sha, "snapshot_ref": "refs/heads/" + name,
                "snapshot_tree_sha": proof["tree_sha"], "snapshot_proof": proof}

    def source_snapshot(self, *, identity: dict, workspace: Path, observed: dict,
                        source_evidence: dict, git_executable: str | None = None,
                        new_claim: bool = False) -> dict:
        """Publish the observed source bytes on a create-only snapshot ref."""
        source = identity["source_sha"]
        allowed = identity["allowed_paths"]
        current, diff = _snapshot(workspace, allowed, time.monotonic() + 30,
                                  git_executable=git_executable)
        paths = current["changed_files"]
        if (current != observed or current["git_head_after"] != source or not paths or
                not set(paths) <= set(allowed) or not current["scope_valid"] or not diff
                or len(diff) > 16 * 1024 * 1024
                or diff != snapshot_git(workspace, "diff", "--binary", "--no-ext-diff",
                                        "--no-textconv", source, git_executable=git_executable)):
            raise CandidateIntegrityError("SNAPSHOT_SOURCE_MISMATCH")
        base_modes = snapshot_tree_modes(workspace, source, git_executable=git_executable)
        validate_snapshot_paths(allowed, base_modes)
        delta = snapshot_git(workspace, "diff", "--raw", "--no-renames", "-z", source,
                             git_executable=git_executable).split(b"\0")[:-1]
        modes = {}
        for header, relative in zip(delta[::2], delta[1::2], strict=True):
            old, new, _, _, state = header.decode("ascii").removeprefix(":").split()
            mode = new if state != "D" else None
            if (state not in ("A", "D", "M") or mode not in (_FILE_MODES | {None})
                    or state == "M" and old != new):
                raise CandidateIntegrityError("SNAPSHOT_UNSUPPORTED_MODE")
            modes[relative.decode("utf-8")] = mode
        if set(modes) != set(paths):
            raise CandidateIntegrityError("SNAPSHOT_UNTRACKED_OR_MODE_ONLY_DIFF")
        prepared = []
        manifest = {}
        budget = 16 * 1024 * 1024
        for relative in paths:
            path = checked_path(workspace, relative)
            mode = modes[relative]
            if mode is None:
                if path.exists():
                    raise CandidateIntegrityError("SNAPSHOT_DELETION_MISMATCH")
                raw, digest = None, None
            else:
                if not path.is_file() or path.stat().st_size > budget:
                    raise CandidateIntegrityError("SNAPSHOT_FILE_INVALID")
                raw = path.read_bytes()
                budget -= len(raw)
                digest = hashlib.sha256(raw).hexdigest()
            if budget < 0 or digest != current["candidate_file_sha256"][relative]:
                raise CandidateIntegrityError("SNAPSHOT_POSTIMAGE_MISMATCH")
            prepared.append((relative, raw, mode))
            manifest[relative] = {"mode": mode, "sha256": digest}
        assert_candidate_git_filter_consistency(workspace, prepared, git_executable=git_executable)
        canonical(source_evidence)
        base = self._snapshot_commit(source)
        base_tree = base["tree"]["sha"]
        if base_tree != snapshot_git(workspace, "rev-parse", source + "^{tree}",
                                     git_executable=git_executable).strip().decode("ascii"):
            raise RemoteTransportError("SNAPSHOT_BASE_TREE_MISMATCH")
        original = self._tree_entries(base_tree, strict=True)
        changes = {p: (mode, "blob", _blob_sha(raw)) if raw is not None else None
                   for p, raw, mode in prepared}
        _check_snapshot_changes(original, changes, allowed)
        proof = {"identity": identity, "status": SNAPSHOT_STATUS, "manifest": manifest,
                 "tracked_diff_sha256": current["tracked_diff_sha256"],
                 "source_evidence": source_evidence}
        target_tree = None
        if new_claim:
            snapshot_git(workspace, "diff", "--quiet", "--no-ext-diff", git_executable=git_executable)
            target_tree = snapshot_git(workspace, "write-tree", git_executable=git_executable).strip().decode("ascii")
            if target_tree == base_tree or not HEX_SHA.fullmatch(target_tree):
                raise CandidateIntegrityError("SNAPSHOT_INDEX_TREE_MISMATCH")
            proof["tree_sha"] = target_tree
        existing = self.read_source_snapshot(identity)
        if existing:
            if existing["snapshot_proof"] != {**proof, "tree_sha": target_tree or existing["snapshot_tree_sha"]}:
                raise RemoteTransportError("SNAPSHOT_REF_CONFLICT")
            return existing
        if new_claim:
            try:
                self.claim_source_snapshot(identity, proof)
            except RemoteTransportError:
                existing = self.read_source_snapshot(identity, expected=proof)
                if existing is not None:
                    return existing
                raise
        elif not self._snapshot_claim_exists(identity):
            raise RemoteTransportError("SNAPSHOT_CLAIM_MISSING")
        tree_items = []
        for path, raw, mode in prepared:
            sha = None
            if raw is not None:
                blob = self.api("POST", "/git/blobs",
                                {"content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"})
                sha = blob.get("sha")
                if sha != changes[path][2]:
                    raise RemoteTransportError("SNAPSHOT_BLOB_WRITE_MISMATCH")
            tree_items.append({"path": path, "mode": mode or base_modes[path], "type": "blob", "sha": sha})
        tree = self.api("POST", "/git/trees", {"base_tree": base_tree, "tree": tree_items})["sha"]
        if (not HEX_SHA.fullmatch(tree) or target_tree is not None and tree != target_tree
                or snapshot_changes(original, self._tree_entries(tree, strict=True)) != changes):
            raise RemoteTransportError("SNAPSHOT_TREE_WRITE_MISMATCH")
        proof["tree_sha"] = tree
        message = SNAPSHOT_MARKER + canonical(proof)
        commit = self.api("POST", "/git/commits", {"message": message, "tree": tree, "parents": [source]})
        sha = commit["sha"]
        if not HEX_SHA.fullmatch(sha):
            raise RemoteTransportError("SNAPSHOT_COMMIT_WRITE_MISMATCH")
        confirmed = self._snapshot_commit(sha)
        if (confirmed.get("message") != message
                or confirmed["tree"]["sha"] != tree
                or [p.get("sha") for p in confirmed.get("parents", [])] != [source]):
            raise RemoteTransportError("SNAPSHOT_COMMIT_WRITE_MISMATCH")
        created = False
        try:
            self._create_ref("ef02/snapshot/" + self.attempt_key(identity["attempt_id"]), sha)
            created = True
        except RemoteTransportError:
            # A lost response or competing create must reconcile against the same proof.
            pass
        result = self.read_source_snapshot(identity, expected=proof)
        if result is None or created and result["snapshot_sha"] != sha:
            raise RemoteTransportError("SNAPSHOT_PUBLICATION_UNCONFIRMED")
        return result

    def recovery_archive(self, operation: dict) -> bytes:
        run_id, attempt, artifact = (operation[k] for k in ("run_id", "run_attempt", "artifact_id"))
        if any(type(value) is not int or value <= 0 for value in (run_id, attempt, artifact)):
            raise RemoteTransportError("RECOVERY_RUN_MISMATCH")
        read_json = GitHubRestArtifactAuthority._read_json
        run = read_json(self.prefix + f"/actions/runs/{run_id}/attempts/{attempt}", self.token)
        if (type(run.get("id")) is not int or run["id"] != run_id
                or type(run.get("run_attempt")) is not int or run["run_attempt"] != attempt
                or run.get("repository", {}).get("full_name") != self.repo
                or run.get("path") not in (".github/workflows/issue-ingress.yml",
                                           ".github/workflows/ef02-batch.yml")
                or run.get("status") != "completed" or run.get("event") not in ("issues", "workflow_dispatch")):
            raise RemoteTransportError("RECOVERY_RUN_MISMATCH")
        listing = read_json(self.prefix + f"/actions/runs/{run_id}/artifacts?per_page=100", self.token)
        rows = listing.get("artifacts")
        if (not isinstance(rows, list) or type(listing.get("total_count")) is not int
                or listing["total_count"] != len(rows) or len(rows) > 100):
            raise RemoteTransportError("RECOVERY_ARTIFACT_LIST_UNPROVEN")
        matches = [row for row in rows if row.get("name") == f"ef02-results-{run_id}-{attempt}"]
        if (len(matches) != 1 or type(matches[0].get("id")) is not int or matches[0]["id"] != artifact
                or matches[0].get("expired") is not False
                or matches[0].get("workflow_run", {"id": run_id}).get("id") != run_id):
            raise RemoteTransportError("RECOVERY_ARTIFACT_MISMATCH")
        raw = GitHubRestArtifactAuthority._read_bytes(
            self.prefix + f"/actions/artifacts/{artifact}/zip", self.token)
        actual = hashlib.sha256(raw).hexdigest()
        if (not hmac.compare_digest(actual, operation["archive_sha256"])
                or matches[0].get("digest") not in (None, "sha256:" + actual)):
            raise RemoteTransportError("RECOVERY_ARCHIVE_DIGEST_MISMATCH")
        return raw

    def claim(self, *, source_sha: str, attempt_id: str, fingerprint: str,
              snapshot_proof_sha256: str | None = None) -> str:
        """First atomic ref creation wins. An abandoned claim NEVER authorizes rerun."""
        key = self.attempt_key(attempt_id)
        ref = "ef02/claims/" + key
        commit = self.api("GET", "/git/commits/" + source_sha)
        message = "EF02 CLAIM\n\nfingerprint=" + fingerprint + "\nattempt_id=" + attempt_id
        if snapshot_proof_sha256 is not None:
            if not SHA256.fullmatch(snapshot_proof_sha256):
                raise RemoteTransportError("SNAPSHOT_CLAIM_PROOF_INVALID")
            message += "\nsnapshot_proof_sha256=" + snapshot_proof_sha256
        claim_obj = self.api("POST", "/git/commits",
                             {"message": message, "tree": commit["tree"]["sha"],
                              "parents": [source_sha]})
        try:
            self._create_ref(ref, claim_obj["sha"])
            return "CLAIMED"
        except RemoteTransportError as exc:
            if str(exc) != "GITHUB_HTTP_422":
                raise
        current = self.api("GET", "/git/ref/heads/" + ref)
        other = self.api("GET", "/git/commits/" + current["object"]["sha"])
        if other.get("message") == message:
            return "DUPLICATE_CLAIM_NO_REEXECUTION"
        return "ATTEMPT_ID_CONFLICT"

    def pre_spawn_checkpoint(self, *, source_sha: str, attempt_id: str,
                             fingerprint: str) -> str:
        """Write-once remote boundary; lack of confirmation forbids EF01 spawn.

        This is NOT proof that an EF01 child or provider was ever invoked.
        A transport timeout can leave a ref behind: the old claim still
        prevents any automatic re-execution with the same attempt_id.
        """
        key = self.attempt_key(attempt_id)
        claim = self.api("GET", "/git/ref/heads/ef02/claims/" + key)
        claim_sha = claim.get("object", {}).get("sha")
        if not isinstance(claim_sha, str) or len(claim_sha) != 40:
            raise RemoteTransportError("PRESPAWN_CLAIM_REF_INVALID")
        parent = self.api("GET", "/git/commits/" + claim_sha)
        claim_message = ("EF02 CLAIM\n\nfingerprint=" + fingerprint +
                         "\nattempt_id=" + attempt_id)
        if (parent.get("message") != claim_message or
                [p.get("sha") for p in parent.get("parents", [])] != [source_sha]):
            raise RemoteTransportError("PRESPAWN_CLAIM_IDENTITY_MISMATCH")
        message = ("EF02 PRESPAWN\n\nfingerprint=" + fingerprint +
                   "\nattempt_id=" + attempt_id)
        checkpoint = self.api("POST", "/git/commits",
                              {"message": message, "tree": parent["tree"]["sha"],
                               "parents": [claim_sha]})
        ref = "ef02/pre-spawn/" + key
        self._create_ref(ref, checkpoint["sha"])
        return "refs/heads/" + ref


    def spawned_checkpoint(self, *, source_sha: str, attempt_id: str,
                           fingerprint: str, child_pid: int) -> str:
        """One-time remote observation of EF01 child PID, not provider proof.

        Bind this checkpoint to the existing immutable pre-spawn and claim
        ancestry. Failure to confirm does not imply that the child never ran.
        """
        if type(child_pid) is not int or child_pid <= 0:
            raise RemoteTransportError("SPAWNED_PID_INVALID")
        key = self.attempt_key(attempt_id)
        claim = self.api("GET", "/git/ref/heads/ef02/claims/" + key)
        claim_sha = claim.get("object", {}).get("sha")
        initial = self.api("GET", "/git/commits/" + claim_sha)
        expected_claim = ("EF02 CLAIM\n\nfingerprint=" + fingerprint +
                          "\nattempt_id=" + attempt_id)
        if (initial.get("message") != expected_claim or
                [p.get("sha") for p in initial.get("parents", [])] != [source_sha]):
            raise RemoteTransportError("SPAWNED_CLAIM_IDENTITY_MISMATCH")
        pre = self.api("GET", "/git/ref/heads/ef02/pre-spawn/" + key)
        pre_sha = pre.get("object", {}).get("sha")
        stage = self.api("GET", "/git/commits/" + pre_sha)
        expected_pre = ("EF02 PRESPAWN\n\nfingerprint=" + fingerprint +
                        "\nattempt_id=" + attempt_id)
        if (stage.get("message") != expected_pre or
                [p.get("sha") for p in stage.get("parents", [])] != [claim_sha] or
                stage.get("tree", {}).get("sha") != initial.get("tree", {}).get("sha")):
            raise RemoteTransportError("SPAWNED_PRESPAWN_IDENTITY_MISMATCH")
        message = ("EF02 SPAWNED\n\nfingerprint=" + fingerprint +
                   "\nattempt_id=" + attempt_id + "\nchild_pid=" + str(child_pid))
        marked = self.api("POST", "/git/commits",
                          {"message": message, "tree": stage["tree"]["sha"],
                           "parents": [pre_sha]})
        ref = "ef02/spawned/" + key
        self._create_ref(ref, marked["sha"])
        return "refs/heads/" + ref

    def verify_reused_candidate(self, approved: dict) -> None:
        """Verify original immutable commit, candidate ref and prior distributed claim."""
        if has_scope_review(approved):
            raise RemoteTransportError("REUSE_BRAIN_SCOPE_REVIEW_REQUIRED")
        attempt_id = approved["attempt_id"]
        key = self.attempt_key(attempt_id)
        if approved["candidate_ref"] != "refs/heads/ef02/candidate/" + key:
            raise RemoteTransportError("REUSE_REF_NAME_MISMATCH")
        ref = self.api("GET", "/git/ref/heads/ef02/candidate/" + key)
        if ref.get("object", {}).get("sha") != approved["candidate_sha"]:
            raise RemoteTransportError("REUSE_REF_SHA_CHANGED")
        candidate = self.api("GET", "/git/commits/" + approved["candidate_sha"])
        try:
            proof = commit_evidence(candidate.get("message", ""))
        except ValueError as exc:
            raise RemoteTransportError("REUSE_COMMIT_MISMATCH") from exc
        if proof is not None and not candidate_accepted(proof):
            raise RemoteTransportError("REUSE_BRAIN_SCOPE_REVIEW_REQUIRED")
        if ((proof is None and candidate.get("message") != "EF02 candidate attempt " + attempt_id)
            or (proof is not None and (proof["attempt_id"] != attempt_id or
                proof["effective_source_sha"] != approved["parent_sha"] or
                evidence_digest(proof) != approved.get("candidate_evidence_sha256")))
            or candidate.get("tree", {}).get("sha") != approved["tree_sha"]
            or [p["sha"] for p in candidate.get("parents", [])] != [approved["parent_sha"]]):
            raise RemoteTransportError("REUSE_COMMIT_MISMATCH")
        claim = self.api("GET", "/git/ref/heads/ef02/claims/" + key)
        initial = self.api("GET", "/git/commits/" + claim["object"]["sha"])
        msg = initial.get("message", "")
        if (not msg.startswith("EF02 CLAIM\n\nfingerprint=")
            or not msg.endswith("\nattempt_id=" + attempt_id)
            or [p["sha"] for p in initial.get("parents", [])] != [approved["source_sha"]]):
            raise RemoteTransportError("REUSE_CLAIM_MISMATCH")

    def candidate(self, *, source_sha: str, attempt_id: str,
                  workspace: Path, paths: list[str],
                  expected_hashes: dict[str, str | None], evidence: dict | None = None) -> dict:
        """Publish precisely the EF01-verified bytes, including deletions.

        Validate the entire manifest and snapshot every file before any GitHub
        blob/ref write. A changed workspace must never become a candidate.
        """
        if not paths:
            raise RemoteTransportError("EMPTY_CANDIDATE")
        if (not isinstance(expected_hashes, dict) or len(set(paths)) != len(paths)
                or set(expected_hashes) != set(paths)):
            raise CandidateIntegrityError("CANDIDATE_HASH_MANIFEST_MISMATCH")

        prepared = []
        for relative in paths:
            try:
                path = checked_path(workspace, relative)
            except ValueError as exc:
                raise CandidateIntegrityError("CANDIDATE_UNSAFE_PATH:" + relative) from exc
            if not path.exists():
                if expected_hashes[relative] is not None:
                    raise CandidateIntegrityError("CANDIDATE_DELETION_HASH_MISMATCH:" + relative)
                prepared.append((relative, None, None))
                continue
            if not path.is_file():
                raise RemoteTransportError("NON_FILE_CANDIDATE")
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != expected_hashes[relative]:
                raise CandidateIntegrityError("CANDIDATE_BYTES_MISMATCH:" + relative)
            mode = "100755" if os.name != "nt" and path.stat().st_mode & 0o111 else "100644"
            prepared.append((relative, content, mode))

        # Check the exact EF01-verified bytes BEFORE issuing any GitHub Git API write.
        # GitHub raw blobs bypass Git clean filters; reject an incompatible blob
        # rather than publishing a candidate that later checks out as dirty.
        assert_candidate_git_filter_consistency(workspace, prepared)
        try:
            proof = validate_candidate_evidence(evidence)
        except ValueError as exc:
            raise CandidateIntegrityError("CANDIDATE_VERIFICATION_PROOF_REQUIRED") from exc
        if (proof["effective_source_sha"] != source_sha or proof["attempt_id"] != attempt_id or
                proof["changed_files"] != paths or proof["candidate_file_sha256"] != expected_hashes):
            raise CandidateIntegrityError("CANDIDATE_EVIDENCE_BINDING_MISMATCH")
        snapshot, _ = _snapshot(workspace, proof["allowed_paths"], time.monotonic() + 30)
        if (snapshot["git_head_after"] != source_sha or any(
                snapshot[key] != proof[key] for key in (
                    "changed_files", "candidate_file_sha256", "tracked_diff_sha256", "scope_valid"))):
            raise CandidateIntegrityError("CANDIDATE_VERIFIED_TREE_CHANGED")
        base = self.api("GET", "/git/commits/" + source_sha)
        tree_items = []
        for relative, content, mode in prepared:
            if content is None:
                tree_items.append({"path": relative, "mode": "100644", "type": "blob", "sha": None})
                continue
            encoded = base64.b64encode(content).decode("ascii")
            blob = self.api("POST", "/git/blobs", {"content": encoded, "encoding": "base64"})
            tree_items.append({"path": relative, "mode": mode, "type": "blob", "sha": blob["sha"]})
        remote_tree = self.api("POST", "/git/trees",
                               {"base_tree": base["tree"]["sha"], "tree": tree_items})
        commit = self.api("POST", "/git/commits",
                          {"message": "EF02 candidate attempt " + attempt_id + EVIDENCE_MARKER + canonical(proof),
                           "tree": remote_tree["sha"], "parents": [source_sha]})
        name = "ef02/candidate/" + self.attempt_key(attempt_id)
        self._create_ref(name, commit["sha"])
        return {"candidate_sha": commit["sha"], "candidate_ref": "refs/heads/" + name,
                "status": proof["status"], "review_required": proof["review_required"],
                "candidate_evidence": proof, "candidate_evidence_sha256": evidence_digest(proof)}

    def _integration_overlay(self, source_sha: str, dependencies: list[dict],
                             allowed_paths: list[str] | None = None) -> tuple[str, dict, dict]:
        strict = allowed_paths is not None
        if not strict and any(not candidate_accepted(d) for d in dependencies):
            raise RemoteTransportError("DEPENDENCY_BRAIN_SCOPE_REVIEW_REQUIRED")
        base = self._snapshot_commit(source_sha) if strict else self.api("GET", "/git/commits/" + source_sha)
        base_tree = base["tree"]["sha"]
        original = self._tree_entries(base_tree, strict=strict)
        overlay: dict[str, tuple | None] = {}
        blobs: dict[str, bytes] = {}
        budget = 16 * 1024 * 1024
        for dependency in dependencies:
            candidate_sha = dependency.get("candidate_sha")
            if not candidate_sha:
                raise RemoteTransportError("DEPENDENCY_CANDIDATE_MISSING")
            candidate = (self._snapshot_commit(candidate_sha) if strict else
                         self.api("GET", "/git/commits/" + candidate_sha))
            try:
                proof = commit_evidence(candidate.get("message", ""))
            except ValueError as exc:
                raise RemoteTransportError("DEPENDENCY_CANDIDATE_UNPROVEN") from exc
            if strict and proof is None:
                raise RemoteTransportError("DEPENDENCY_CANDIDATE_UNPROVEN")
            if proof is not None and (not candidate_accepted(proof) or
                    evidence_digest(proof) != dependency.get("candidate_evidence_sha256")):
                raise RemoteTransportError("DEPENDENCY_BRAIN_SCOPE_REVIEW_REQUIRED")
            if proof is not None and (proof["source_sha"] != source_sha or
                    [p["sha"] for p in candidate.get("parents", [])] != [proof["effective_source_sha"]]):
                raise RemoteTransportError("DEPENDENCY_CANDIDATE_SOURCE_MISMATCH")
            modified = self._tree_entries(candidate["tree"]["sha"], strict=strict)
            changes = snapshot_changes(original, modified)
            if strict:
                if (proof["effective_source_sha"] != source_sha or proof["changed_files"] != list(changes)
                        or self._read_exact_ref("ef02/candidate/" + self.attempt_key(proof["attempt_id"]))
                        != candidate_sha):
                    raise RemoteTransportError("DEPENDENCY_CANDIDATE_SOURCE_MISMATCH")
                _check_snapshot_changes(original, changes, allowed_paths)
                for path, new in changes.items():
                    digest = None
                    if new is not None:
                        sha = new[2]
                        if sha not in blobs:
                            blobs[sha] = self._snapshot_blob(sha, remaining=budget)
                            budget -= len(blobs[sha])
                        digest = hashlib.sha256(blobs[sha]).hexdigest()
                    if digest != proof["candidate_file_sha256"][path]:
                        raise RemoteTransportError("DEPENDENCY_CANDIDATE_HASH_MISMATCH")
            for path, new in changes.items():
                if path in overlay and overlay[path] != new:
                    raise RemoteTransportError("INTEGRATION_CONFLICT:" + path)
                overlay[path] = new
        return base_tree, overlay, blobs

    def snapshot_composition(self, *, source_sha: str, dependencies: list[dict],
                             allowed_paths: list[str]) -> dict:
        _, overlay, blobs = self._integration_overlay(source_sha, dependencies, allowed_paths)
        return {path: (item[0], blobs[item[2]]) if item is not None else (None, None)
                for path, item in sorted(overlay.items())}

    def integrated_source(self, *, source_sha: str, attempt_id: str,
                          dependencies: list[dict]) -> dict:
        """Combine pinned dependency trees and reject distinct edits to one path."""
        if not dependencies:
            return {"effective_sha": source_sha, "integration_ref": None}
        base_tree, overlay, _ = self._integration_overlay(source_sha, dependencies)
        if not overlay:
            return {"effective_sha": source_sha, "integration_ref": None}
        changes = []
        for path, item in sorted(overlay.items()):
            if item is None:
                changes.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
            else:
                mode, kind, sha = item
                changes.append({"path": path, "mode": mode, "type": kind, "sha": sha})
        target = self.api("POST", "/git/trees",
                          {"base_tree": base_tree, "tree": changes})
        commit = self.api("POST", "/git/commits",
                          {"message": "EF02 dependency integration for " + attempt_id,
                           "tree": target["sha"], "parents": [source_sha]})
        ref = "ef02/integrated/" + self.attempt_key(attempt_id)
        self._create_ref(ref, commit["sha"])
        return {"effective_sha": commit["sha"], "integration_ref": "refs/heads/" + ref}

    def comment(self, issue_number: int, text: str) -> None:
        if issue_number <= 0:
            return
        self.api("POST", "/issues/" + str(issue_number) + "/comments", {"body": text})
