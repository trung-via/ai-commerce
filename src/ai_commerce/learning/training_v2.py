"""Private, effect-free Training V2 state. Callers authenticate receipts and own transport.

A reservation authorizes only its creating caller to attempt dispatch. Reopening
a database or rereading a reservation must never dispatch it again.
"""
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from pathlib import Path
import sqlite3


_NATIVE_COLUMNS = {
    "document": "TEXT",
    "prior_refs_json": "TEXT",
    "user_ref": "TEXT",
    "fence": "INTEGER NOT NULL DEFAULT 0",
    # NULL is legacy/external-only; a virgin slot is pinned to the exact Start.
    "publication_sha256": "TEXT",
}


@dataclass(frozen=True, repr=False)
class NativeCustody:
    manifest_sha256: str
    document: str | None
    prior_refs: tuple[str, ...]
    user_ref: str | None
    fence: int


def _has_owner_start(db, grant_sha256: str) -> bool:
    """An absent pre-pilot schema is not proof of Start; caller owns transaction."""
    if db.execute("SELECT 1 FROM sqlite_master "
                  "WHERE type='table' AND name='training_owner_start'").fetchone() is None:
        return False
    return db.execute(
        "SELECT 1 FROM training_owner_start AS s JOIN training_control AS c USING (singleton) "
        "WHERE s.singleton = 1 AND c.paused = 0 AND s.grant_sha256 = ?", (grant_sha256,),
    ).fetchone() == (1,)


class TrainingLedger:
    def __init__(self, database: Path, *, owner_start_grant_sha256: str | None = None):
        if owner_start_grant_sha256 is not None:
            _check_digest(owner_start_grant_sha256)
        self.database = database
        self._owner_start_grant_sha256 = owner_start_grant_sha256

    def _start_allows_native(self, db) -> bool:
        return self._owner_start_grant_sha256 is None or _has_owner_start(db, self._owner_start_grant_sha256)

    def _connect(self):
        db = sqlite3.connect(self.database, isolation_level="IMMEDIATE")
        try:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS training_control(
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                    paused INTEGER NOT NULL CHECK(paused IN (0, 1))
                );
                INSERT OR IGNORE INTO training_control VALUES (1, 1);
                CREATE TABLE IF NOT EXISTS training_round(
                    ordinal INTEGER PRIMARY KEY,
                    round_id TEXT NOT NULL UNIQUE,
                    variant TEXT NOT NULL,
                    rubric TEXT NOT NULL,
                    grade_id TEXT UNIQUE,
                    improved INTEGER CHECK(improved IN (0, 1))
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_training_round
                ON training_round ((1)) WHERE grade_id IS NULL;
                CREATE TABLE IF NOT EXISTS training_native_attempt(
                    round_id TEXT PRIMARY KEY,
                    manifest_sha256 TEXT NOT NULL UNIQUE,
                    document TEXT,
                    prior_refs_json TEXT,
                    user_ref TEXT,
                    fence INTEGER NOT NULL DEFAULT 0,
                    publication_sha256 TEXT
                );
                CREATE TABLE IF NOT EXISTS training_resume_witness(
                    grade_id TEXT PRIMARY KEY,
                    witness TEXT NOT NULL
                );
            """)
            if not _NATIVE_COLUMNS.keys() <= self._native_columns(db):
                # Old digest-only records have no native capture or click
                # witness. Serialize migration and never invent either one.
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    present = self._native_columns(db)
                    for name, ddl in _NATIVE_COLUMNS.items():
                        if name not in present:
                            db.execute(f"ALTER TABLE training_native_attempt ADD COLUMN {name} {ddl}")
            return db
        except BaseException:
            db.close()
            raise

    def set_paused(self, paused: bool) -> None:
        """For use by a separately authorized native control adapter."""
        if type(paused) is not bool:
            raise ValueError("paused must be boolean")
        with closing(self._connect()) as db, db:
            db.execute("UPDATE training_control SET paused = ?", (paused,))

    def reserve(
        self, *, round_id: str, variant: str, rubric: str,
        native_manifest_sha256: str | None = None,
        prepare_grade_publication: bool = False,
    ) -> bool:
        """Explicit first start only; commit the native binding before dispatch.

        The digest is the caller's frozen attempt manifest, not an effect grant.
        """
        _check_refs(round_id, variant, rubric)
        _check_native_manifest(native_manifest_sha256)
        if type(prepare_grade_publication) is not bool:
            raise ValueError("invalid Training publication opt-in")
        with closing(self._connect()) as db, db:
            if native_manifest_sha256 is not None:
                db.execute("BEGIN IMMEDIATE")
            return self._reserve(
                db, (round_id, variant, rubric), first=True, manifest=native_manifest_sha256,
                prepare_grade_publication=prepare_grade_publication,
            )

    def native_manifest(self, round_id: str) -> str | None:
        """Read a committed binding without creating, reserving or migrating."""
        _check_refs(round_id)
        if not self.database.exists():
            return None
        uri = self.database.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='training_native_attempt'"
            ).fetchone() is None:
                return None
            return self._native_manifest(db, round_id)

    @staticmethod
    def _native_manifest(db, round_id: str) -> str | None:
        row = db.execute(
            "SELECT manifest_sha256 FROM training_native_attempt WHERE round_id = ?", (round_id,),
        ).fetchone()
        return row[0] if row is not None else None

    @staticmethod
    def _native_columns(db) -> set[str]:
        return {row[1] for row in db.execute("PRAGMA table_info(training_native_attempt)")}

    def native_custody(self, round_id: str) -> NativeCustody | None:
        """Read evidence only. It cannot recreate a fresh dispatch capability."""
        _check_refs(round_id)
        if not self.database.exists():
            return None
        uri = self.database.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if not (_NATIVE_COLUMNS.keys() - {"publication_sha256"}) <= self._native_columns(db):
                return None
            row = db.execute(
                "SELECT manifest_sha256, document, prior_refs_json, user_ref, fence "
                "FROM training_native_attempt WHERE round_id = ?", (round_id,),
            ).fetchone()
        if row is None:
            return None
        return NativeCustody(row[0], row[1], _decode_prior_refs(row[2]), row[3], row[4])

    def fence_native_open(self, *, round_id: str, manifest_sha256: str) -> bool:
        """Claim the fresh call's sole permission to open. Never use on restore."""
        return self._native_fence(round_id, manifest_sha256, prior=0, following=1)

    def fence_native_stage(self, *, round_id: str, manifest_sha256: str,
                           document: str, prior_refs: tuple[str, ...]) -> bool:
        """Persist the exact owned document and prior USER set before mutation."""
        _check_digest(document)
        _check_prior_refs(prior_refs)
        return self._native_fence(round_id, manifest_sha256, prior=1, following=2,
                                  capture=(document, json.dumps(prior_refs, separators=(",", ":"))))

    def fence_native_click(self, *, round_id: str, manifest_sha256: str, document: str) -> bool:
        """Fence before click; even an uncertain click can never be attempted again."""
        _check_digest(document)
        return self._native_fence(round_id, manifest_sha256, prior=2, following=3, document=document)

    def _native_fence(self, round_id, manifest_sha256, *, prior, following,
                      capture=None, document=None) -> bool:
        _check_refs(round_id)
        _check_digest(manifest_sha256)
        # The caller still owns transport and may call only within its
        # fresh reservation. A database row is never itself authority.
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not self._start_allows_native(db):
                return False
            values = [following]
            setter = "fence = ?"
            capture_guard = ""
            if capture is not None:
                setter += ", document = ?, prior_refs_json = ?"
                values.extend(capture)
                capture_guard = (" AND document IS NULL "
                                 "AND NOT EXISTS (SELECT 1 FROM training_native_attempt WHERE document = ?)")
            elif document is not None:
                capture_guard = " AND document = ? AND prior_refs_json IS NOT NULL"
            values.extend((round_id, manifest_sha256, prior, round_id))
            if capture is not None or document is not None:
                values.append(capture[0] if capture is not None else document)
            return db.execute(
                "UPDATE training_native_attempt SET " + setter
                + " WHERE round_id = ? AND manifest_sha256 = ? AND fence = ? "
                  "AND EXISTS (SELECT 1 FROM training_control WHERE paused = 0) "
                  "AND EXISTS (SELECT 1 FROM training_round WHERE round_id = ? AND grade_id IS NULL)"
                + capture_guard, values,
            ).rowcount == 1

    def native_click_still_allowed(self, *, round_id: str, manifest_sha256: str, document: str) -> bool:
        """Last read before invoking an already fenced click; never creates state."""
        _check_refs(round_id)
        _check_digest(manifest_sha256)
        _check_digest(document)
        uri = self.database.absolute().as_uri() + "?mode=ro"
        timeout = 0 if self._owner_start_grant_sha256 is not None else 5
        with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as db:
            db.execute("BEGIN")
            if not self._start_allows_native(db):
                return False
            return db.execute(
                "SELECT 1 FROM training_native_attempt WHERE round_id = ? "
                "AND manifest_sha256 = ? AND document = ? AND fence = 3 AND user_ref IS NULL "
                "AND EXISTS (SELECT 1 FROM training_control WHERE paused = 0) "
                "AND EXISTS (SELECT 1 FROM training_round WHERE round_id = ? AND grade_id IS NULL)",
                (round_id, manifest_sha256, document, round_id),
            ).fetchone() is not None

    def record_native_user(self, *, round_id: str, manifest_sha256: str,
                           document: str, user_ref: str) -> bool:
        """Record the new USER only after a click was durably fenced."""
        _check_refs(round_id)
        _check_native_ref(user_ref)
        _check_digest(manifest_sha256)
        _check_digest(document)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT prior_refs_json FROM training_native_attempt WHERE round_id = ? "
                "AND manifest_sha256 = ? AND document = ? AND fence = 3 AND user_ref IS NULL",
                (round_id, manifest_sha256, document),
            ).fetchone()
            if row is None or row[0] is None or user_ref in _decode_prior_refs(row[0]):
                return False
            return db.execute("UPDATE training_native_attempt SET user_ref = ? WHERE round_id = ?",
                              (user_ref, round_id)).rowcount == 1

    def fence_first_grade_publication(
        self, *, round_id: str, manifest_sha256: str, document: str, user_ref: str,
        original_witness_sha256: str, signed_receipt_sha256: str,
    ) -> bool:
        """Latch before the first promotion. No authority or replay comes from this row.

        Only an already-authorized independent producer, within the fresh verified
        original/receipt scope and after pinned empty-slot readback, may call.
        A successful return belongs only to this invocation, never to a restart.
        An ambiguous transaction outcome must also be treated as readback only.
        """
        _check_refs(round_id)
        _check_native_ref(user_ref)
        for digest in (manifest_sha256, document, original_witness_sha256, signed_receipt_sha256):
            _check_digest(digest)
        grant = self._owner_start_grant_sha256
        if grant is None:
            return False
        commitment = sha256(json.dumps(
            ("TrainingFirstGradePublication.v1", grant, round_id, manifest_sha256, document,
             user_ref, original_witness_sha256, signed_receipt_sha256),
            separators=(",", ":"),
        ).encode("ascii")).hexdigest()
        uri = self.database.absolute().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=0, isolation_level="IMMEDIATE")) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            if ("publication_sha256" not in self._native_columns(db)
                    or not _has_owner_start(db, grant)):
                return False
            return db.execute(
                "UPDATE training_native_attempt SET publication_sha256 = ? "
                "WHERE round_id = ? AND manifest_sha256 = ? AND document = ? AND user_ref = ? "
                "AND fence = 3 AND prior_refs_json IS NOT NULL AND publication_sha256 = ? "
                "AND EXISTS (SELECT 1 FROM training_round WHERE round_id = ? AND grade_id IS NULL)",
                (commitment, round_id, manifest_sha256, document, user_ref, f"virgin:{grant}", round_id),
            ).rowcount == 1

    def grade_publication_commitment(self, round_id: str) -> str | None:
        """Read the existing latch (not a permit); absence is not a publish decision."""
        _check_refs(round_id)
        if not self.database.exists():
            return None
        uri = self.database.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            if "publication_sha256" not in self._native_columns(db):
                return None
            row = db.execute(
                "SELECT publication_sha256 FROM training_native_attempt WHERE round_id = ?", (round_id,),
            ).fetchone()
            if row is None or row[0] is None:
                return None
            if type(row[0]) is str and row[0].startswith("virgin:"):
                _check_digest(row[0][len("virgin:"):])
                return None
            _check_digest(row[0])
            return row[0]

    def resume_after(
        self, *, grade_id: str, successor: tuple[str, str, str],
        resume_witness: str | None = None,
        native_manifest_sha256: str | None = None,
        original_manifest_sha256: str | None = None,
        native_origin: tuple[str, str] | None = None,
        prepare_grade_publication: bool = False,
    ) -> str | None:
        """On explicit readiness/resume, advance from the exact latest grade.

        If a successor was already reserved, even if its delivery is unknown,
        that reservation is newer and this call cannot schedule another.
        """
        _check_refs(grade_id)
        if type(prepare_grade_publication) is not bool:
            raise ValueError("invalid Training publication opt-in")
        _check_candidate(successor)
        _check_native_manifest(native_manifest_sha256)
        _check_native_manifest(original_manifest_sha256)
        if native_origin is not None:
            if type(native_origin) is not tuple or len(native_origin) != 2:
                raise ValueError("invalid Training origin")
            _check_digest(native_origin[0])
            _check_native_ref(native_origin[1])
        if resume_witness is not None:
            _check_refs(resume_witness)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT grade_id, round_id FROM training_round ORDER BY ordinal DESC LIMIT 1"
            ).fetchone()
            if row is None or row[0] != grade_id:
                return None
            original_manifest = self._native_manifest(db, row[1])
            if ((original_manifest is None) != (native_manifest_sha256 is None)
                    or original_manifest != original_manifest_sha256):
                return None
            if original_manifest is not None:
                if native_origin is None or original_manifest == native_manifest_sha256:
                    return None
                custody = db.execute(
                    "SELECT document, user_ref FROM training_native_attempt "
                    "WHERE round_id = ? AND fence = 3 AND prior_refs_json IS NOT NULL",
                    (row[1],),
                ).fetchone()
                if custody != native_origin:
                    return None
            elif native_origin is not None:
                return None
            witness = db.execute(
                "SELECT witness FROM training_resume_witness WHERE grade_id = ?", (grade_id,)
            ).fetchone()
            if witness != (None if resume_witness is None else (resume_witness,)):
                return None
            return successor[0] if self._reserve(
                db, successor, manifest=native_manifest_sha256,
                prepare_grade_publication=prepare_grade_publication,
            ) else None

    def _reserve(
        self, db, candidate: tuple[str, str, str], *, first: bool = False, manifest: str | None = None,
        prepare_grade_publication: bool = False,
    ) -> bool:
        if self._owner_start_grant_sha256 is not None and (manifest is None or not self._start_allows_native(db)):
            return False
        if prepare_grade_publication and (manifest is None or self._owner_start_grant_sha256 is None):
            return False
        round_id, variant, rubric = candidate
        if manifest is not None and db.execute(
            "SELECT 1 FROM training_native_attempt WHERE manifest_sha256 = ?", (manifest,),
        ).fetchone() is not None:
            return False
        cursor = db.execute("""
            INSERT OR IGNORE INTO training_round(round_id, variant, rubric)
            SELECT :round_id, :variant, :rubric FROM training_control
            WHERE paused = 0
            AND (:first = 0 OR NOT EXISTS (SELECT 1 FROM training_round))
            AND COALESCE((
                SELECT SUM(improved) FROM (
                    SELECT improved FROM training_round
                    WHERE variant = :variant AND grade_id IS NOT NULL
                    ORDER BY ordinal DESC LIMIT 2
                ) HAVING COUNT(*) = 2
            ), 1) > 0
        """, dict(round_id=round_id, variant=variant, rubric=rubric, first=first))
        if cursor.rowcount != 1:
            return False
        if manifest is not None:
            db.execute("INSERT INTO training_native_attempt(round_id, manifest_sha256, publication_sha256) "
                       "VALUES (?, ?, ?)", (round_id, manifest, f"virgin:{self._owner_start_grant_sha256}"
                                            if prepare_grade_publication else None))
        return True

    def accept_grade(
        self, *, round_id: str, rubric: str, grade_id: str, improved: bool,
        successor: tuple[str, str, str] | None = None,
        resume_witness: str | None = None,
        native_manifest_sha256: str | None = None,
    ) -> tuple[bool, str | None]:
        """Accept a verified grade and optionally reserve one successor atomically.

        The caller authenticates the receipt and supplies an eligible frozen
        successor (round ID, variant, rubric), or None. Only the returned
        successor ID is a fresh dispatch reservation for this caller. Paused
        intake can record the grade, but must not reserve a successor.
        """
        _check_refs(round_id, rubric, grade_id)
        _check_native_manifest(native_manifest_sha256)
        if type(improved) is not bool:
            raise ValueError("improved must be boolean")
        if successor is not None:
            _check_candidate(successor)
        if resume_witness is not None:
            _check_refs(resume_witness)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._native_manifest(db, round_id) != native_manifest_sha256:
                return False, None
            cursor = db.execute("""
                UPDATE OR IGNORE training_round SET grade_id = ?, improved = ?
                WHERE round_id = ? AND rubric = ? AND grade_id IS NULL
            """, (grade_id, improved, round_id, rubric))
            if cursor.rowcount != 1:
                return False, None
            if resume_witness is not None:
                db.execute("INSERT INTO training_resume_witness VALUES (?, ?)",
                           (grade_id, resume_witness))
            # Native successors require an independently frozen manifest; the
            # old immediate branch must never create an unbound native send.
            if (successor is not None and self._native_manifest(db, round_id) is None
                    and self._reserve(db, successor)):
                return True, successor[0]
            return True, None

    @staticmethod
    def _final_native_pair(db, pair, native_origin, *, grade_id, rubric, completed):
        rows = db.execute(
            "SELECT r.ordinal,r.round_id,r.rubric,r.grade_id,a.manifest_sha256,"
            "a.document,a.user_ref,a.fence,a.prior_refs_json "
            "FROM training_round AS r LEFT JOIN training_native_attempt AS a USING(round_id) "
            "ORDER BY r.ordinal").fetchall()
        if (len(rows) != 2 or db.execute("SELECT count(*) FROM training_native_attempt").fetchone() != (2,)
                or tuple((row[1], row[4]) for row in rows) != pair
                or tuple(row[0] for row in rows) != (1, 2)
                or any(row[5] is None or row[6] is None or row[7] != 3 or row[8] is None for row in rows)
                or rows[0][5] == rows[1][5] or rows[0][6] == rows[1][6]
                or rows[1][5:7] != native_origin or rows[1][2] != rubric
                or rows[0][3] is None or rows[0][3] == grade_id
                or rows[1][3] != (grade_id if completed else None)):
            return False
        return db.execute("SELECT 1 FROM training_resume_witness WHERE grade_id = ?",
                          (rows[0][3],)).fetchone() == (1,)

    def accept_final_native_grade_and_pause(
        self, *, pair, native_origin, rubric, grade_id, improved, resume_witness,
        revalidate, check_freshness, same_file, readback_guard,
    ) -> bool:
        """Commit the exact protected second grade and durable Pause together.

        Generic/legacy grade intake is unchanged. No creation, migration,
        reservation, successor, or Send is reachable here. A failed/ambiguous
        attempted commit is reconciled by an exact readback only.
        """
        if (self._owner_start_grant_sha256 is None
                or type(pair) is not tuple or len(pair) != 2
                or any(type(x) is not tuple or len(x) != 2 for x in pair)
                or pair[0][0] == pair[1][0] or pair[0][1] == pair[1][1]
                or type(native_origin) is not tuple or len(native_origin) != 2
                or type(improved) is not bool
                or not all(callable(fn) for fn in (revalidate, check_freshness, same_file, readback_guard))):
            raise ValueError("invalid final native Training closure")
        for round_id, manifest in pair:
            _check_refs(round_id)
            _check_digest(manifest)
        _check_digest(native_origin[0])
        _check_native_ref(native_origin[1])
        _check_refs(rubric, grade_id, resume_witness)
        uri = self.database.absolute().as_uri()
        attempted = False
        try:
            with closing(sqlite3.connect(uri + "?mode=rw", uri=True, timeout=0, isolation_level=None)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN IMMEDIATE")
                try:
                    revalidate()
                    same_file()
                    if (not _has_owner_start(db, self._owner_start_grant_sha256)
                            or not self._final_native_pair(db, pair, native_origin,
                                grade_id=grade_id, rubric=rubric, completed=False)):
                        db.rollback()
                        return False
                    # The immutable signature-verified receipt must still be
                    # fresh after pair/custody validation and immediately before
                    # the first mutation. No external trust work here.
                    check_freshness()
                    attempted = True
                    changed = db.execute(
                        "UPDATE training_round SET grade_id=?,improved=? WHERE round_id=? AND grade_id IS NULL",
                        (grade_id, int(improved), pair[1][0])).rowcount
                    if changed != 1:
                        raise ValueError("final Training grade CAS failed")
                    db.execute("INSERT INTO training_resume_witness VALUES (?, ?)", (grade_id, resume_witness))
                    if db.execute("UPDATE training_control SET paused=1 WHERE singleton=1 AND paused=0").rowcount != 1:
                        raise ValueError("final Training Pause CAS failed")
                    # The existing control-write trigger invalidates Start.
                    if db.execute("SELECT 1 FROM training_owner_start").fetchone() is not None:
                        raise ValueError("final Training Start invalidation failed")
                    same_file()
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
        except Exception:
            if not attempted:
                return False
            # Never rerun a potentially committed final transaction.
        try:
            readback_guard()
            same_file()
            with closing(sqlite3.connect(uri + "?mode=ro", uri=True, timeout=0)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN")
                observed = (
                    self._final_native_pair(db, pair, native_origin, grade_id=grade_id, rubric=rubric, completed=True)
                    and db.execute("SELECT improved FROM training_round WHERE round_id=?", (pair[1][0],)).fetchone()
                        == (int(improved),)
                    and db.execute("SELECT witness FROM training_resume_witness WHERE grade_id=?", (grade_id,)).fetchone()
                        == (resume_witness,)
                    and db.execute("SELECT paused FROM training_control WHERE singleton=1").fetchall() == [(1,)]
                    and db.execute("SELECT 1 FROM training_owner_start").fetchone() is None
                )
                same_file()
            readback_guard()
            same_file()
            if observed:
                return True
        except Exception:
            pass
        raise ValueError("TRAINING_FINAL_PAUSE_UNKNOWN_READBACK")

    def active(self) -> str | None:
        """Observe a pending round for reconciliation only, never dispatch."""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT round_id FROM training_round WHERE grade_id IS NULL"
            ).fetchone()
        return row[0] if row else None


def _check_refs(*values: str) -> None:
    for value in values:
        if not isinstance(value, str) or not 1 <= len(value) <= 128 or any(
            c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-"
            for c in value
        ):
            raise ValueError("invalid training reference")

def _check_candidate(successor: tuple[str, str, str]) -> None:
    if not isinstance(successor, tuple) or len(successor) != 3:
        raise ValueError("invalid training successor")
    _check_refs(*successor)


def _check_native_manifest(value: str | None) -> None:
    if value is not None and (
        type(value) is not str or len(value) != 64 or
        any(char not in "0123456789abcdef" for char in value)
    ):
        raise ValueError("invalid native training manifest digest")


def _check_digest(value: str) -> None:
    if value is None:
        raise ValueError("missing Training native digest")
    _check_native_manifest(value)


def _check_native_ref(value: str) -> None:
    if (type(value) is not str or re.fullmatch(r"[0-9a-zA-Z._-]{1,64}", value) is None
            or re.fullmatch(r"localui-[0-9a-f]{56}", value) is not None):
        raise ValueError("invalid native USER reference")


def _check_prior_refs(values: tuple[str, ...]) -> None:
    if type(values) is not tuple or len(values) > 8192:
        raise ValueError("invalid Training prior references")
    for val in values:
        _check_native_ref(val)
    if len(set(values)) != len(values):
        raise ValueError("duplicate Training prior references")


def _decode_prior_refs(value: str | None) -> tuple[str, ...]:
    if value is None:
        return ()
    parsed = json.loads(value)
    if type(parsed) is not list:
        raise ValueError("invalid Training prior references")
    result = tuple(parsed)
    _check_prior_refs(result)
    return result
