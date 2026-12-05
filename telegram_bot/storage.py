from __future__ import annotations

import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class BankError(RuntimeError):
    pass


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
    """Persistent per-user quiz sessions and progress; kept outside the question bank."""

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self):
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA foreign_keys=ON")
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
                    finished_at TEXT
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
                CREATE INDEX IF NOT EXISTS idx_sessions_user_status ON quiz_sessions(user_id,status);
                """
            )

    def touch_user(self, user_id: int, username: str = "", first_name: str = "") -> None:
        with self._connect() as con:
            con.execute(
                """INSERT INTO bot_users(user_id,username,first_name) VALUES(?,?,?)
                   ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,
                   first_name=excluded.first_name,last_active_at=CURRENT_TIMESTAMP""",
                (user_id, username or "", first_name or ""),
            )
            con.execute("INSERT OR IGNORE INTO user_progress(user_id) VALUES(?)", (user_id,))

    def create_session(self, user_id: int, chat_id: int, subject_slug: str | None, question_ids: list[str]) -> str:
        if not question_ids:
            raise ValueError("No questions available for this selection")
        session_id = secrets.token_hex(5)
        with self._connect() as con:
            con.execute("UPDATE quiz_sessions SET status='cancelled', finished_at=CURRENT_TIMESTAMP WHERE user_id=? AND status='active'", (user_id,))
            con.execute(
                "INSERT INTO quiz_sessions(session_id,user_id,chat_id,subject_slug,question_count) VALUES(?,?,?,?,?)",
                (session_id, user_id, chat_id, subject_slug, len(question_ids)),
            )
            con.executemany(
                "INSERT INTO quiz_session_questions(session_id,position,question_id) VALUES(?,?,?)",
                ((session_id, pos, qid) for pos, qid in enumerate(question_ids)),
            )
        return session_id

    def active_session(self, user_id: int) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute(
                "SELECT * FROM quiz_sessions WHERE user_id=? AND status='active' ORDER BY started_at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def session(self, session_id: str, user_id: int) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute("SELECT * FROM quiz_sessions WHERE session_id=? AND user_id=?", (session_id,user_id)).fetchone()
        return dict(row) if row else None

    def session_question(self, session_id: str, position: int) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute(
                "SELECT * FROM quiz_session_questions WHERE session_id=? AND position=?",
                (session_id, position),
            ).fetchone()
        return dict(row) if row else None

    def record_answer(self, session_id: str, user_id: int, position: int, selected_key: str, is_correct: bool) -> bool:
        """Return True only when this is the first answer recorded for the position."""
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            session = con.execute(
                "SELECT status FROM quiz_sessions WHERE session_id=? AND user_id=?", (session_id,user_id)
            ).fetchone()
            if not session or session["status"] != "active":
                return False
            row = con.execute(
                "SELECT selected_option_key FROM quiz_session_questions WHERE session_id=? AND position=?",
                (session_id, position),
            ).fetchone()
            if not row or row["selected_option_key"] is not None:
                return False
            cur = con.execute(
                """UPDATE quiz_session_questions SET selected_option_key=?,is_correct=?,answered_at=CURRENT_TIMESTAMP
                   WHERE session_id=? AND position=? AND selected_option_key IS NULL""",
                (selected_key, int(is_correct), session_id, position),
            )
            if cur.rowcount != 1:
                return False
            con.execute("UPDATE quiz_sessions SET score=score+? WHERE session_id=?", (int(is_correct),session_id))
            con.execute(
                "UPDATE user_progress SET total_answered=total_answered+1,total_correct=total_correct+? WHERE user_id=?",
                (int(is_correct),user_id),
            )
            return True

    def advance(self, session_id: str, user_id: int) -> dict[str, Any] | None:
        """Advance to next question. Returns updated session or None if completed/not answerable."""
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM quiz_sessions WHERE session_id=? AND user_id=?",(session_id,user_id)).fetchone()
            if not row or row["status"] != "active": return None
            answered = con.execute(
                "SELECT selected_option_key FROM quiz_session_questions WHERE session_id=? AND position=?",
                (session_id,row["current_index"]),
            ).fetchone()
            if not answered or answered["selected_option_key"] is None: return dict(row)
            next_index = row["current_index"] + 1
            if next_index >= row["question_count"]:
                con.execute("UPDATE quiz_sessions SET status='completed',finished_at=CURRENT_TIMESTAMP WHERE session_id=? AND status='active'",(session_id,))
                con.execute("UPDATE user_progress SET completed_quizzes=completed_quizzes+1 WHERE user_id=?",(user_id,))
                return None
            con.execute("UPDATE quiz_sessions SET current_index=? WHERE session_id=?",(next_index,session_id))
            updated = con.execute("SELECT * FROM quiz_sessions WHERE session_id=?",(session_id,)).fetchone()
            return dict(updated)

    def cancel_active(self, user_id: int) -> bool:
        with self._connect() as con:
            cur = con.execute(
                "UPDATE quiz_sessions SET status='cancelled',finished_at=CURRENT_TIMESTAMP WHERE user_id=? AND status='active'",
                (user_id,),
            )
            return cur.rowcount > 0

    def progress(self, user_id: int) -> dict[str, int]:
        with self._connect() as con:
            row = con.execute(
                "SELECT total_answered,total_correct,completed_quizzes FROM user_progress WHERE user_id=?",
                (user_id,),
            ).fetchone()
        return dict(row) if row else {"total_answered":0,"total_correct":0,"completed_quizzes":0}
