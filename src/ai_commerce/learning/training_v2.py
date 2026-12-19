"""Private, effect-free Training V2 state. Callers authenticate receipts and own transport.

A reservation authorizes only its creating caller to attempt dispatch. Reopening
a database or rereading a reservation must never dispatch it again.
"""
from contextlib import closing
from pathlib import Path
import sqlite3


class TrainingLedger:
    def __init__(self, database: Path):
        self.database = database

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
                    manifest_sha256 TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS training_resume_witness(
                    grade_id TEXT PRIMARY KEY,
                    witness TEXT NOT NULL
                );
            """)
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
    ) -> bool:
        """Explicit first start only; commit the native binding before dispatch.

        The digest is the caller's frozen attempt manifest, not an effect grant.
        """
        _check_refs(round_id, variant, rubric)
        _check_native_manifest(native_manifest_sha256)
        with closing(self._connect()) as db, db:
            if native_manifest_sha256 is not None:
                db.execute("BEGIN IMMEDIATE")
            return self._reserve(
                db, (round_id, variant, rubric), first=True, manifest=native_manifest_sha256,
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

    def resume_after(
        self, *, grade_id: str, successor: tuple[str, str, str],
        resume_witness: str | None = None,
        native_manifest_sha256: str | None = None,
    ) -> str | None:
        """On explicit readiness/resume, advance from the exact latest grade.

        If a successor was already reserved, even if its delivery is unknown,
        that reservation is newer and this call cannot schedule another.
        """
        _check_refs(grade_id)
        _check_candidate(successor)
        _check_native_manifest(native_manifest_sha256)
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
            if (original_manifest is None) != (native_manifest_sha256 is None):
                return None
            witness = db.execute(
                "SELECT witness FROM training_resume_witness WHERE grade_id = ?", (grade_id,)
            ).fetchone()
            if witness != (None if resume_witness is None else (resume_witness,)):
                return None
            return successor[0] if self._reserve(db, successor, manifest=native_manifest_sha256) else None

    @staticmethod
    def _reserve(
        db, candidate: tuple[str, str, str], *, first: bool = False, manifest: str | None = None,
    ) -> bool:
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
            db.execute("INSERT INTO training_native_attempt VALUES (?, ?)", (round_id, manifest))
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
