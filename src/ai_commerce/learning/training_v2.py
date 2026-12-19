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

    def reserve(self, *, round_id: str, variant: str, rubric: str) -> bool:
        """Explicit first start only. Subsequent admissions require a new grade."""
        _check_refs(round_id, variant, rubric)
        with closing(self._connect()) as db, db:
            return self._reserve(db, (round_id, variant, rubric), first=True)

    def resume_after(
        self, *, grade_id: str, successor: tuple[str, str, str],
        resume_witness: str | None = None,
    ) -> str | None:
        """On explicit readiness/resume, advance from the exact latest grade.

        If a successor was already reserved, even if its delivery is unknown,
        that reservation is newer and this call cannot schedule another.
        """
        _check_refs(grade_id)
        _check_candidate(successor)
        if resume_witness is not None:
            _check_refs(resume_witness)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT grade_id FROM training_round ORDER BY ordinal DESC LIMIT 1"
            ).fetchone()
            if row != (grade_id,):
                return None
            witness = db.execute(
                "SELECT witness FROM training_resume_witness WHERE grade_id = ?", (grade_id,)
            ).fetchone()
            if witness != (None if resume_witness is None else (resume_witness,)):
                return None
            return successor[0] if self._reserve(db, successor) else None

    @staticmethod
    def _reserve(db, candidate: tuple[str, str, str], *, first: bool = False) -> bool:
        round_id, variant, rubric = candidate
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
        return cursor.rowcount == 1

    def accept_grade(
        self, *, round_id: str, rubric: str, grade_id: str, improved: bool,
        successor: tuple[str, str, str] | None = None,
        resume_witness: str | None = None,
    ) -> tuple[bool, str | None]:
        """Accept a verified grade and optionally reserve one successor atomically.

        The caller authenticates the receipt and supplies an eligible frozen
        successor (round ID, variant, rubric), or None. Only the returned
        successor ID is a fresh dispatch reservation for this caller. Paused
        intake can record the grade, but must not reserve a successor.
        """
        _check_refs(round_id, rubric, grade_id)
        if type(improved) is not bool:
            raise ValueError("improved must be boolean")
        if successor is not None:
            _check_candidate(successor)
        if resume_witness is not None:
            _check_refs(resume_witness)
        with closing(self._connect()) as db, db:
            cursor = db.execute("""
                UPDATE OR IGNORE training_round SET grade_id = ?, improved = ?
                WHERE round_id = ? AND rubric = ? AND grade_id IS NULL
            """, (grade_id, improved, round_id, rubric))
            if cursor.rowcount != 1:
                return False, None
            if resume_witness is not None:
                db.execute("INSERT INTO training_resume_witness VALUES (?, ?)",
                           (grade_id, resume_witness))
            if successor is not None and self._reserve(db, successor):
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
