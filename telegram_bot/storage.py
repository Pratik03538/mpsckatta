from __future__ import annotations

import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class BankError(RuntimeError):
    pass


def quiz_duration_seconds(question_count: int) -> int:
    """One minute for the entire test per selected question."""
    if question_count not in {5, 10, 20, 30}:
        raise ValueError("Question count must be 5, 10, 20 or 30")
    return question_count * 60


class QuestionBank:
    """Read-only access to the final normalized MPSC question database."""

    def __init__(self, db_path: str | Path, expected_questions: int = 22_965):
        self.path = Path(db_path).expanduser().resolve()
        self.expected_questions = expected_questions
        if not self.path.is_file():
            raise BankError(f"Question database not found: {self.path}")
        self._validate()

    @contextmanager
    def _connect(self):
        con = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, timeout=10)
        try:
            yield con
        finally:
            con.close()

    def _validate(self) -> None:
        try:
            with self._connect() as con:
                integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
                if integrity != "ok":
                    raise BankError(f"SQLite integrity check failed: {integrity}")
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
                required = {"subjects", "questions", "options", "answers", "student_ready_questions"}
                missing = required - tables
                if missing:
                    raise BankError(f"Database schema is missing: {', '.join(sorted(missing))}")
                count = con.execute("SELECT COUNT(*) FROM student_ready_questions").fetchone()[0]
                if count != self.expected_questions:
                    raise BankError(f"Expected {self.expected_questions:,} student-ready MCQs; found {count:,}")
                fk_errors = con.execute("PRAGMA foreign_key_check").fetchall()
                if fk_errors:
                    raise BankError(f"Database has {len(fk_errors)} foreign-key errors")
        except sqlite3.Error as exc:
            raise BankError(f"Cannot open question database: {exc}") from exc

    def subjects(self) -> list[dict[str, Any]]:
        with self._connect() as con:
            rows = con.execute(
                """SELECT s.subject_slug, s.subject_name_en, s.subject_name_mr, COUNT(q.question_id)
                   FROM subjects s JOIN questions q ON q.subject_id=s.subject_id
                   GROUP BY s.subject_id, s.subject_slug, s.subject_name_en, s.subject_name_mr
                   ORDER BY s.subject_name_en"""
            ).fetchall()
        return [
            {"slug": r[0], "name_en": r[1], "name_mr": r[2], "count": int(r[3])}
            for r in rows
        ]

    def sample_question_ids(self, subject_slug: str | None, limit: int) -> list[str]:
        if not 1 <= limit <= 50:
            raise ValueError("Quiz length must be between 1 and 50")
        with self._connect() as con:
            # Pick at most one record for an exact repeated question stem in a quiz.
            if subject_slug is None:
                rows = con.execute(
                    """SELECT question_id FROM (
                           SELECT question_id, ROW_NUMBER() OVER (
                               PARTITION BY question_text_mr ORDER BY RANDOM()
                           ) AS rn
                           FROM student_ready_questions
                       ) WHERE rn=1 ORDER BY RANDOM() LIMIT ?""",
                    (limit,),
                ).fetchall()
            else:
                rows = con.execute(
                    """SELECT question_id FROM (
                           SELECT question_id, ROW_NUMBER() OVER (
                               PARTITION BY question_text_mr ORDER BY RANDOM()
                           ) AS rn
                           FROM student_ready_questions WHERE subject_slug=?
                       ) WHERE rn=1 ORDER BY RANDOM() LIMIT ?""",
                    (subject_slug, limit),
                ).fetchall()
        return [str(r[0]) for r in rows]

    def question(self, question_id: str) -> dict[str, Any] | None:
        with self._connect() as con:
            con.row_factory = sqlite3.Row
            row = con.execute(
                """SELECT question_id, subject_slug, subject_name_en, subject_name_mr,
                          question_text_mr, question_text_en,
                          option_a_id, option_a, option_b_id, option_b,
                          option_c_id, option_c, option_d_id, option_d,
                          correct_option_id, correct_option_key, correct_answer_text,
                          explanation_mr, explanation_en
                   FROM student_ready_questions WHERE question_id=?""",
                (question_id,),
            ).fetchone()
        return dict(row) if row else None


class BotState:
    """Persistent quiz sessions, timer deadlines, answers and student progress."""

    LEGACY_SESSION_SECONDS = 30 * 60

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self):
        con = sqlite3.connect(self.path, timeout=15)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("PRAGMA busy_timeout=15000")
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def _initialize(self) -> None:
        with self._connect() as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS bot_users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    first_name TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    last_active_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS quiz_sessions (
                    session_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES bot_users(user_id),
                    chat_id INTEGER NOT NULL,
                    subject_slug TEXT,
                    question_count INTEGER NOT NULL CHECK(question_count > 0),
                    current_index INTEGER NOT NULL DEFAULT 0,
                    score INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','completed','cancelled')),
                    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    finished_at TEXT,
                    duration_seconds INTEGER NOT NULL DEFAULT 1800,
                    started_at_epoch REAL,
                    deadline_at REAL,
                    submitted_at TEXT,
                    finish_reason TEXT,
                    elapsed_seconds INTEGER NOT NULL DEFAULT 0,
                    message_id INTEGER
                );
                CREATE TABLE IF NOT EXISTS quiz_session_questions (
                    session_id TEXT NOT NULL REFERENCES quiz_sessions(session_id) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    question_id TEXT NOT NULL,
                    selected_option_key TEXT,
                    is_correct INTEGER CHECK(is_correct IN (0,1) OR is_correct IS NULL),
                    answered_at TEXT,
                    PRIMARY KEY(session_id, position),
                    UNIQUE(session_id, question_id)
                );
                CREATE TABLE IF NOT EXISTS user_progress (
                    user_id INTEGER PRIMARY KEY REFERENCES bot_users(user_id),
                    total_answered INTEGER NOT NULL DEFAULT 0,
                    total_correct INTEGER NOT NULL DEFAULT 0,
                    completed_quizzes INTEGER NOT NULL DEFAULT 0
                );
                """
            )

            # Migrate earlier local state databases without touching saved answers.
            columns = {row["name"] for row in con.execute("PRAGMA table_info(quiz_sessions)")}
            additions = {
                "duration_seconds": "INTEGER NOT NULL DEFAULT 1800",
                "started_at_epoch": "REAL",
                "deadline_at": "REAL",
                "submitted_at": "TEXT",
                "finish_reason": "TEXT",
                "elapsed_seconds": "INTEGER NOT NULL DEFAULT 0",
                "message_id": "INTEGER",
                "screen_mode": "TEXT NOT NULL DEFAULT 'quiz'",
            }
            for name, definition in additions.items():
                if name not in columns:
                    con.execute(f"ALTER TABLE quiz_sessions ADD COLUMN {name} {definition}")

            now = time.time()
            con.execute(
                """UPDATE quiz_sessions
                   SET duration_seconds=?, started_at_epoch=?, deadline_at=?
                   WHERE status='active' AND deadline_at IS NULL""",
                (self.LEGACY_SESSION_SECONDS, now, now + self.LEGACY_SESSION_SECONDS),
            )
            con.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user_status ON quiz_sessions(user_id,status)")
            con.execute("CREATE INDEX IF NOT EXISTS idx_sessions_deadline ON quiz_sessions(status,deadline_at)")

    @staticmethod
    def _finalize_locked(
        con: sqlite3.Connection,
        session_id: str,
        user_id: int,
        reason: str,
        now: float,
    ) -> bool:
        row = con.execute(
            "SELECT status,started_at_epoch,deadline_at FROM quiz_sessions WHERE session_id=? AND user_id=?",
            (session_id, user_id),
        ).fetchone()
        if not row or row["status"] != "active":
            return False

        final_reason = "time_expired" if row["deadline_at"] is not None and now >= row["deadline_at"] else reason
        started = float(row["started_at_epoch"] or now)
        elapsed = max(0, int(now - started))
        cur = con.execute(
            """UPDATE quiz_sessions
               SET status='completed', finished_at=CURRENT_TIMESTAMP,
                   submitted_at=CURRENT_TIMESTAMP, finish_reason=?, elapsed_seconds=?
               WHERE session_id=? AND user_id=? AND status='active'""",
            (final_reason, elapsed, session_id, user_id),
        )
        if cur.rowcount != 1:
            return False
        con.execute(
            "UPDATE user_progress SET completed_quizzes=completed_quizzes+1 WHERE user_id=?",
            (user_id,),
        )
        return True

    def touch_user(self, user_id: int, username: str = "", first_name: str = "") -> None:
        with self._connect() as con:
            con.execute(
                """INSERT INTO bot_users(user_id,username,first_name) VALUES(?,?,?)
                   ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,
                   first_name=excluded.first_name,last_active_at=CURRENT_TIMESTAMP""",
                (user_id, username or "", first_name or ""),
            )
            con.execute("INSERT OR IGNORE INTO user_progress(user_id) VALUES(?)", (user_id,))

    def create_session(
        self,
        user_id: int,
        chat_id: int,
        subject_slug: str | None,
        question_ids: list[str],
        duration_seconds: int = LEGACY_SESSION_SECONDS,
        message_id: int | None = None,
    ) -> str:
        if not question_ids:
            raise ValueError("No questions available for this selection")
        if duration_seconds < 30:
            raise ValueError("Test duration must be at least 30 seconds")
        now = time.time()
        session_id = secrets.token_hex(5)
        with self._connect() as con:
            con.execute(
                """UPDATE quiz_sessions
                   SET status='cancelled', finished_at=CURRENT_TIMESTAMP, finish_reason='replaced'
                   WHERE user_id=? AND status='active'""",
                (user_id,),
            )
            con.execute(
                """INSERT INTO quiz_sessions(
                       session_id,user_id,chat_id,subject_slug,question_count,
                       duration_seconds,started_at_epoch,deadline_at,message_id
                   ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    session_id, user_id, chat_id, subject_slug, len(question_ids),
                    duration_seconds, now, now + duration_seconds, message_id,
                ),
            )
            con.executemany(
                "INSERT INTO quiz_session_questions(session_id,position,question_id) VALUES(?,?,?)",
                ((session_id, pos, qid) for pos, qid in enumerate(question_ids)),
            )
        return session_id

    def active_session(self, user_id: int) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute(
                "SELECT * FROM quiz_sessions WHERE user_id=? AND status='active' ORDER BY started_at_epoch DESC LIMIT 1",
                (user_id,),
            ).fetchone()
        if row and row["deadline_at"] is not None and time.time() >= float(row["deadline_at"]):
            self.submit_session(row["session_id"], user_id, "time_expired")
            return None
        return dict(row) if row else None

    def active_sessions(self) -> list[dict[str, Any]]:
        with self._connect() as con:
            rows = con.execute(
                "SELECT * FROM quiz_sessions WHERE status='active' ORDER BY started_at_epoch"
            ).fetchall()
        return [dict(row) for row in rows]

    def session(self, session_id: str, user_id: int) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute(
                "SELECT * FROM quiz_sessions WHERE session_id=? AND user_id=?",
                (session_id, user_id),
            ).fetchone()
        return dict(row) if row else None

    def session_question(self, session_id: str, position: int) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute(
                "SELECT * FROM quiz_session_questions WHERE session_id=? AND position=?",
                (session_id, position),
            ).fetchone()
        return dict(row) if row else None

    def set_message_id(self, session_id: str, user_id: int, message_id: int) -> None:
        with self._connect() as con:
            con.execute(
                "UPDATE quiz_sessions SET message_id=? WHERE session_id=? AND user_id=?",
                (message_id, session_id, user_id),
            )

    def set_screen_mode(self, session_id: str, user_id: int, mode: str) -> None:
        if mode not in {"quiz", "confirm"}:
            raise ValueError("Unsupported quiz screen mode")
        with self._connect() as con:
            con.execute(
                "UPDATE quiz_sessions SET screen_mode=? WHERE session_id=? AND user_id=? AND status='active'",
                (mode, session_id, user_id),
            )

    def record_answer(
        self,
        session_id: str,
        user_id: int,
        position: int,
        selected_key: str,
        is_correct: bool,
    ) -> bool:
        """Persist the first valid answer; reject duplicate, late or out-of-order taps."""
        if selected_key not in {"A", "B", "C", "D"}:
            return False
        now = time.time()
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            session = con.execute(
                "SELECT status,deadline_at,question_count,current_index FROM quiz_sessions WHERE session_id=? AND user_id=?",
                (session_id, user_id),
            ).fetchone()
            if not session or session["status"] != "active":
                return False
            if session["deadline_at"] is not None and now >= float(session["deadline_at"]):
                self._finalize_locked(con, session_id, user_id, "time_expired", now)
                return False
            if int(session["current_index"]) != int(position):
                return False

            row = con.execute(
                "SELECT selected_option_key FROM quiz_session_questions WHERE session_id=? AND position=?",
                (session_id, position),
            ).fetchone()
            if not row or row["selected_option_key"] is not None:
                return False
            cur = con.execute(
                """UPDATE quiz_session_questions
                   SET selected_option_key=?,is_correct=?,answered_at=CURRENT_TIMESTAMP
                   WHERE session_id=? AND position=? AND selected_option_key IS NULL""",
                (selected_key, int(is_correct), session_id, position),
            )
            if cur.rowcount != 1:
                return False
            con.execute(
                "UPDATE quiz_sessions SET score=score+? WHERE session_id=?",
                (int(is_correct), session_id),
            )
            con.execute(
                "UPDATE user_progress SET total_answered=total_answered+1,total_correct=total_correct+? WHERE user_id=?",
                (int(is_correct), user_id),
            )
            answered_count = con.execute(
                "SELECT COUNT(*) FROM quiz_session_questions WHERE session_id=? AND selected_option_key IS NOT NULL",
                (session_id,),
            ).fetchone()[0]
            if answered_count >= int(session["question_count"]):
                self._finalize_locked(con, session_id, user_id, "all_answered", now)
            return True


    def record_answer_and_advance(
        self,
        session_id: str,
        user_id: int,
        position: int,
        selected_key: str,
        is_correct: bool,
    ) -> dict[str, Any]:
        """Atomically save the current answer and move to the next question or finish."""
        if selected_key not in {"A", "B", "C", "D"}:
            return {"accepted": False, "status": "invalid"}

        now = time.time()
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            session = con.execute(
                "SELECT status,deadline_at,question_count,current_index "
                "FROM quiz_sessions WHERE session_id=? AND user_id=?",
                (session_id, user_id),
            ).fetchone()
            if not session:
                return {"accepted": False, "status": "missing"}
            if session["status"] != "active":
                return {"accepted": False, "status": str(session["status"])}
            if session["deadline_at"] is not None and now >= float(session["deadline_at"]):
                self._finalize_locked(con, session_id, user_id, "time_expired", now)
                return {"accepted": False, "status": "completed", "reason": "time_expired"}
            if int(session["current_index"]) != int(position):
                return {
                    "accepted": False,
                    "status": "active",
                    "current_index": int(session["current_index"]),
                    "reason": "stale_question",
                }

            item = con.execute(
                "SELECT selected_option_key FROM quiz_session_questions "
                "WHERE session_id=? AND position=?",
                (session_id, position),
            ).fetchone()
            if not item or item["selected_option_key"] is not None:
                return {
                    "accepted": False,
                    "status": "active",
                    "current_index": int(session["current_index"]),
                    "reason": "already_answered",
                }

            cur = con.execute(
                """UPDATE quiz_session_questions
                   SET selected_option_key=?,is_correct=?,answered_at=CURRENT_TIMESTAMP
                   WHERE session_id=? AND position=? AND selected_option_key IS NULL""",
                (selected_key, int(is_correct), session_id, position),
            )
            if cur.rowcount != 1:
                return {
                    "accepted": False,
                    "status": "active",
                    "current_index": int(session["current_index"]),
                    "reason": "already_answered",
                }

            con.execute(
                "UPDATE quiz_sessions SET score=score+? WHERE session_id=?",
                (int(is_correct), session_id),
            )
            con.execute(
                "UPDATE user_progress SET total_answered=total_answered+1,"
                "total_correct=total_correct+? WHERE user_id=?",
                (int(is_correct), user_id),
            )

            next_index = int(position) + 1
            if next_index >= int(session["question_count"]):
                self._finalize_locked(con, session_id, user_id, "all_answered", now)
                return {
                    "accepted": True,
                    "status": "completed",
                    "current_index": int(position),
                    "reason": "all_answered",
                }

            con.execute(
                "UPDATE quiz_sessions SET current_index=? "
                "WHERE session_id=? AND user_id=? AND status='active'",
                (next_index, session_id, user_id),
            )
            return {
                "accepted": True,
                "status": "active",
                "current_index": next_index,
            }

    def advance(self, session_id: str, user_id: int) -> dict[str, Any] | None:
        """Move forward only after the current item is answered and before the deadline."""
        now = time.time()
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT * FROM quiz_sessions WHERE session_id=? AND user_id=?",
                (session_id, user_id),
            ).fetchone()
            if not row or row["status"] != "active":
                return None
            if row["deadline_at"] is not None and now >= float(row["deadline_at"]):
                self._finalize_locked(con, session_id, user_id, "time_expired", now)
                return None
            answered = con.execute(
                "SELECT selected_option_key FROM quiz_session_questions WHERE session_id=? AND position=?",
                (session_id, row["current_index"]),
            ).fetchone()
            if not answered or answered["selected_option_key"] is None:
                return dict(row)
            next_index = int(row["current_index"]) + 1
            if next_index >= int(row["question_count"]):
                self._finalize_locked(con, session_id, user_id, "all_answered", now)
                return None
            con.execute(
                "UPDATE quiz_sessions SET current_index=? WHERE session_id=? AND status='active'",
                (next_index, session_id),
            )
            updated = con.execute(
                "SELECT * FROM quiz_sessions WHERE session_id=?",
                (session_id,),
            ).fetchone()
            return dict(updated) if updated else None

    def submit_session(self, session_id: str, user_id: int, reason: str = "manual") -> dict[str, Any] | None:
        """Finalize once. Repeated submissions return the same persisted summary."""
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            self._finalize_locked(con, session_id, user_id, reason, time.time())
        return self.session_summary(session_id, user_id)

    def session_metrics(self, session_id: str) -> dict[str, int]:
        with self._connect() as con:
            row = con.execute(
                """SELECT COUNT(*) AS total,
                          SUM(CASE WHEN selected_option_key IS NOT NULL THEN 1 ELSE 0 END) AS attempted,
                          SUM(CASE WHEN is_correct=1 THEN 1 ELSE 0 END) AS correct
                   FROM quiz_session_questions WHERE session_id=?""",
                (session_id,),
            ).fetchone()
        total = int(row["total"] or 0)
        attempted = int(row["attempted"] or 0)
        correct = int(row["correct"] or 0)
        return {
            "total": total,
            "attempted": attempted,
            "correct": correct,
            "incorrect": attempted - correct,
            "unanswered": total - attempted,
        }

    def session_summary(self, session_id: str, user_id: int) -> dict[str, Any] | None:
        session = self.session(session_id, user_id)
        if not session:
            return None
        metrics = self.session_metrics(session_id)
        attempted = metrics["attempted"]
        correct = metrics["correct"]
        total = metrics["total"]
        accuracy = (100.0 * correct / attempted) if attempted else 0.0
        percentage = (100.0 * correct / total) if total else 0.0
        return {
            **metrics,
            "session_id": session_id,
            "subject_slug": session["subject_slug"],
            "duration_seconds": int(session["duration_seconds"] or 0),
            "elapsed_seconds": int(session["elapsed_seconds"] or 0),
            "finish_reason": session["finish_reason"] or "",
            "status": session["status"],
            "score": correct,
            "accuracy": accuracy,
            "percentage": percentage,
        }

    def cancel_active(self, user_id: int) -> bool:
        with self._connect() as con:
            cur = con.execute(
                """UPDATE quiz_sessions
                   SET status='cancelled',finished_at=CURRENT_TIMESTAMP,
                       submitted_at=CURRENT_TIMESTAMP,finish_reason='cancelled'
                   WHERE user_id=? AND status='active'""",
                (user_id,),
            )
            return cur.rowcount > 0

    def progress(self, user_id: int) -> dict[str, int]:
        with self._connect() as con:
            row = con.execute(
                "SELECT total_answered,total_correct,completed_quizzes FROM user_progress WHERE user_id=?",
                (user_id,),
            ).fetchone()
        return dict(row) if row else {
            "total_answered": 0,
            "total_correct": 0,
            "completed_quizzes": 0,
        }
