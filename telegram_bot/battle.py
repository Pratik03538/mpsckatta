from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any


QUESTION_SECONDS = 60
DRAFT_TTL_SECONDS = 10 * 60
CHALLENGE_TTL_SECONDS = 10 * 60
ALLOWED_LENGTHS = {5, 10, 15}
ALLOWED_QUESTION_SECONDS = {30, 45, 60}


class BattleError(ValueError):
    """Raised when a battle action is not valid for the current state."""


class BattleState:
    """Persistent, synchronized two-player battles stored beside bot progress."""

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self):
        con = sqlite3.connect(self.path, timeout=20)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("PRAGMA busy_timeout=20000")
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def _initialize(self) -> None:
        with self._connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS battle_drafts (
                    draft_id TEXT PRIMARY KEY,
                    creator_id INTEGER NOT NULL,
                    creator_name TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    chat_type TEXT NOT NULL,
                    subject_slug TEXT,
                    question_seconds INTEGER NOT NULL DEFAULT 60,
                    anonymous_creator INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'choose_subject',
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS battle_challenges (
                    challenge_id TEXT PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    chat_type TEXT NOT NULL,
                    message_id INTEGER,
                    creator_id INTEGER NOT NULL,
                    creator_name TEXT NOT NULL,
                    opponent_id INTEGER,
                    opponent_name TEXT,
                    subject_slug TEXT,
                    question_ids_json TEXT NOT NULL,
                    question_count INTEGER NOT NULL CHECK(question_count IN (5, 10, 15)),
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at REAL NOT NULL,
                    accepted_at REAL,
                    started_at REAL,
                    current_index INTEGER NOT NULL DEFAULT 0,
                    question_started_at REAL,
                    question_deadline_at REAL,
                    question_seconds INTEGER NOT NULL DEFAULT 60,
                    finished_at REAL,
                    winner_id INTEGER,
                    winner_reason TEXT
                );

                CREATE TABLE IF NOT EXISTS battle_players (
                    challenge_id TEXT NOT NULL REFERENCES battle_challenges(challenge_id),
                    user_id INTEGER NOT NULL,
                    display_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    correct_count INTEGER NOT NULL DEFAULT 0,
                    total_time_ms INTEGER NOT NULL DEFAULT 0,
                    finished_at REAL,
                    PRIMARY KEY(challenge_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS battle_answers (
                    challenge_id TEXT NOT NULL REFERENCES battle_challenges(challenge_id),
                    user_id INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    question_id TEXT NOT NULL,
                    selected_option_key TEXT,
                    is_correct INTEGER,
                    answered_at REAL,
                    elapsed_ms INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(challenge_id, user_id, position),
                    FOREIGN KEY(challenge_id, user_id)
                        REFERENCES battle_players(challenge_id, user_id)
                );

                CREATE INDEX IF NOT EXISTS idx_battle_status
                    ON battle_challenges(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_battle_player_user
                    ON battle_players(user_id, challenge_id);
                """
            )
            draft_columns = {
                str(row["name"])
                for row in con.execute("PRAGMA table_info(battle_drafts)").fetchall()
            }
            if "question_seconds" not in draft_columns:
                con.execute(
                    "ALTER TABLE battle_drafts ADD COLUMN question_seconds INTEGER NOT NULL DEFAULT 60"
                )
            if "anonymous_creator" not in draft_columns:
                con.execute(
                    "ALTER TABLE battle_drafts ADD COLUMN anonymous_creator INTEGER NOT NULL DEFAULT 0"
                )

    @staticmethod
    def _id() -> str:
        return uuid.uuid4().hex[:12]

    def create_draft(
        self,
        creator_id: int,
        creator_name: str,
        chat_id: int,
        chat_type: str,
        now: float | None = None,
        anonymous_creator: bool = False,
    ) -> str:
        timestamp = time.time() if now is None else float(now)
        draft_id = self._id()
        with self._connect() as con:
            con.execute(
                "DELETE FROM battle_drafts WHERE expires_at < ?",
                (timestamp,),
            )
            con.execute(
                """INSERT INTO battle_drafts
                   (draft_id,creator_id,creator_name,chat_id,chat_type,anonymous_creator,status,created_at,expires_at)
                   VALUES(?,?,?,?,?,?, 'choose_subject',?,?)""",
                (
                    draft_id,
                    int(creator_id),
                    str(creator_name)[:80],
                    int(chat_id),
                    str(chat_type),
                    int(bool(anonymous_creator)),
                    timestamp,
                    timestamp + DRAFT_TTL_SECONDS,
                ),
            )
        return draft_id

    def draft(self, draft_id: str) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute(
                "SELECT * FROM battle_drafts WHERE draft_id=?",
                (draft_id,),
            ).fetchone()
        return dict(row) if row else None

    def claim_anonymous_draft(
        self,
        draft_id: str,
        claimant_id: int,
        claimant_name: str,
        now: float | None = None,
    ) -> bool:
        """Bind an anonymous group command to the first real user who starts configuring it.

        Telegram hides the human sender ID for anonymous administrators. The first
        member who presses the subject selector becomes the identifiable challenger.
        """
        timestamp = time.time() if now is None else float(now)
        with self._connect() as con:
            cur = con.execute(
                """UPDATE battle_drafts
                   SET creator_id=?,creator_name=?,anonymous_creator=0
                   WHERE draft_id=? AND anonymous_creator=1
                     AND status='choose_subject' AND expires_at>=?""",
                (int(claimant_id), str(claimant_name)[:80], draft_id, timestamp),
            )
            return cur.rowcount == 1

    def set_draft_subject(
        self,
        draft_id: str,
        creator_id: int,
        subject_slug: str | None,
        now: float | None = None,
    ) -> bool:
        timestamp = time.time() if now is None else float(now)
        with self._connect() as con:
            cur = con.execute(
                """UPDATE battle_drafts
                   SET subject_slug=?,status='choose_length'
                   WHERE draft_id=? AND creator_id=? AND status='choose_subject'
                     AND expires_at>=?""",
                (subject_slug, draft_id, int(creator_id), timestamp),
            )
            return cur.rowcount == 1

    def set_draft_question_seconds(
        self,
        draft_id: str,
        creator_id: int,
        question_seconds: int,
        now: float | None = None,
    ) -> bool:
        timestamp = time.time() if now is None else float(now)
        seconds = int(question_seconds)
        if seconds not in ALLOWED_QUESTION_SECONDS:
            return False
        with self._connect() as con:
            cur = con.execute(
                """UPDATE battle_drafts
                   SET question_seconds=?
                   WHERE draft_id=? AND creator_id=? AND status='choose_length'
                     AND expires_at>=?""",
                (seconds, draft_id, int(creator_id), timestamp),
            )
            return cur.rowcount == 1

    def create_challenge(
        self,
        draft_id: str,
        creator_id: int,
        question_ids: list[str],
        question_count: int,
        now: float | None = None,
    ) -> str:
        timestamp = time.time() if now is None else float(now)
        count = int(question_count)
        ids = [str(item) for item in question_ids]
        if count not in ALLOWED_LENGTHS:
            raise BattleError("या चाचणीसाठी प्रश्नांची संख्या उपलब्ध नाही.")
        if len(ids) != count or len(set(ids)) != count:
            raise BattleError("प्रश्नसंचात पुरेसे वेगवेगळे प्रश्न उपलब्ध नाहीत.")

        challenge_id = self._id()
        with self._connect() as con:
            draft = con.execute(
                """SELECT * FROM battle_drafts
                   WHERE draft_id=? AND creator_id=? AND status='choose_length'
                     AND expires_at>=?""",
                (draft_id, int(creator_id), timestamp),
            ).fetchone()
            if not draft:
                raise BattleError("आव्हान तयार करण्याची वेळ संपली आहे. पुन्हा प्रयत्न करा.")

            con.execute(
                """INSERT INTO battle_challenges
                   (challenge_id,chat_id,chat_type,creator_id,creator_name,subject_slug,
                    question_ids_json,question_count,status,created_at,question_seconds)
                   VALUES(?,?,?,?,?,?,?,?,'pending',?,?)""",
                (
                    challenge_id,
                    int(draft["chat_id"]),
                    str(draft["chat_type"]),
                    int(draft["creator_id"]),
                    str(draft["creator_name"]),
                    draft["subject_slug"],
                    json.dumps(ids, ensure_ascii=False),
                    count,
                    timestamp,
                    int(draft["question_seconds"]),
                ),
            )
            con.execute("DELETE FROM battle_drafts WHERE draft_id=?", (draft_id,))
        return challenge_id

    def pending_challenges(self) -> list[dict[str, Any]]:
        with self._connect() as con:
            rows = con.execute(
                """SELECT challenge_id,created_at FROM battle_challenges
                   WHERE status='pending'"""
            ).fetchall()
        return [
            {
                "challenge_id": str(row["challenge_id"]),
                "expires_at": float(row["created_at"]) + CHALLENGE_TTL_SECONDS,
            }
            for row in rows
        ]

    def expire_pending_challenge(
        self,
        challenge_id: str,
        now: float | None = None,
    ) -> bool:
        timestamp = time.time() if now is None else float(now)
        with self._connect() as con:
            cur = con.execute(
                """UPDATE battle_challenges
                   SET status='expired',finished_at=?
                   WHERE challenge_id=? AND status='pending'
                     AND created_at + ? <= ?""",
                (timestamp, challenge_id, CHALLENGE_TTL_SECONDS, timestamp),
            )
            return cur.rowcount == 1

    def set_message_id(self, challenge_id: str, message_id: int) -> bool:
        with self._connect() as con:
            cur = con.execute(
                "UPDATE battle_challenges SET message_id=? WHERE challenge_id=?",
                (int(message_id), challenge_id),
            )
            return cur.rowcount == 1

    def cancel_challenge(
        self,
        challenge_id: str,
        creator_id: int,
        now: float | None = None,
    ) -> bool:
        timestamp = time.time() if now is None else float(now)
        with self._connect() as con:
            cur = con.execute(
                """UPDATE battle_challenges SET status='cancelled',finished_at=?
                   WHERE challenge_id=? AND creator_id=? AND status='pending'""",
                (timestamp, challenge_id, int(creator_id)),
            )
            return cur.rowcount == 1

    def accept_challenge(
        self,
        challenge_id: str,
        opponent_id: int,
        opponent_name: str,
        now: float | None = None,
    ) -> dict[str, Any]:
        timestamp = time.time() if now is None else float(now)
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            battle = con.execute(
                "SELECT * FROM battle_challenges WHERE challenge_id=?",
                (challenge_id,),
            ).fetchone()
            if not battle:
                return {"accepted": False, "reason": "missing"}
            if int(battle["creator_id"]) == int(opponent_id):
                return {"accepted": False, "reason": "self"}
            if battle["status"] != "pending":
                return {"accepted": False, "reason": str(battle["status"])}
            if timestamp - float(battle["created_at"]) > CHALLENGE_TTL_SECONDS:
                con.execute(
                    "UPDATE battle_challenges SET status='expired',finished_at=? WHERE challenge_id=?",
                    (timestamp, challenge_id),
                )
                return {"accepted": False, "reason": "expired"}

            con.execute(
                """UPDATE battle_challenges
                   SET opponent_id=?,opponent_name=?,status='active',accepted_at=?,
                       started_at=?,question_started_at=?,question_deadline_at=?
                   WHERE challenge_id=? AND status='pending'""",
                (
                    int(opponent_id),
                    str(opponent_name)[:80],
                    timestamp,
                    timestamp,
                    timestamp,
                    timestamp + int(battle["question_seconds"]),
                    challenge_id,
                ),
            )
            con.execute(
                """INSERT INTO battle_players
                   (challenge_id,user_id,display_name,status)
                   VALUES(?,?,?,'active'),(?,?,?,'active')""",
                (
                    challenge_id,
                    int(battle["creator_id"]),
                    str(battle["creator_name"]),
                    challenge_id,
                    int(opponent_id),
                    str(opponent_name)[:80],
                ),
            )
            return {"accepted": True, "status": "active", "current_index": 0}

    def get_challenge(self, challenge_id: str) -> dict[str, Any] | None:
        with self._connect() as con:
            battle = con.execute(
                "SELECT * FROM battle_challenges WHERE challenge_id=?",
                (challenge_id,),
            ).fetchone()
            if not battle:
                return None
            result = dict(battle)
            result["question_ids"] = json.loads(result.pop("question_ids_json"))
            result["players"] = [
                dict(row)
                for row in con.execute(
                    """SELECT * FROM battle_players
                       WHERE challenge_id=? ORDER BY rowid""",
                    (challenge_id,),
                ).fetchall()
            ]
            result["answers"] = [
                dict(row)
                for row in con.execute(
                    """SELECT * FROM battle_answers
                       WHERE challenge_id=? ORDER BY position,user_id""",
                    (challenge_id,),
                ).fetchall()
            ]
            return result

    def active_challenges(self) -> list[dict[str, Any]]:
        with self._connect() as con:
            rows = con.execute(
                "SELECT challenge_id FROM battle_challenges WHERE status='active'"
            ).fetchall()
        return [self.get_challenge(str(row["challenge_id"])) for row in rows]

    @staticmethod
    def _finalize_locked(con: sqlite3.Connection, challenge_id: str, now: float) -> None:
        players = con.execute(
            """SELECT user_id,correct_count,total_time_ms
               FROM battle_players WHERE challenge_id=? ORDER BY rowid""",
            (challenge_id,),
        ).fetchall()
        if len(players) != 2:
            return
        first, second = players
        winner_id: int | None = None
        reason = "tie"
        if int(first["correct_count"]) > int(second["correct_count"]):
            winner_id = int(first["user_id"])
            reason = "score"
        elif int(second["correct_count"]) > int(first["correct_count"]):
            winner_id = int(second["user_id"])
            reason = "score"
        elif int(first["total_time_ms"]) < int(second["total_time_ms"]):
            winner_id = int(first["user_id"])
            reason = "time"
        elif int(second["total_time_ms"]) < int(first["total_time_ms"]):
            winner_id = int(second["user_id"])
            reason = "time"

        con.execute(
            """UPDATE battle_challenges
               SET status='completed',finished_at=?,winner_id=?,winner_reason=?
               WHERE challenge_id=? AND status='active'""",
            (float(now), winner_id, reason, challenge_id),
        )

    def record_answer(
        self,
        challenge_id: str,
        user_id: int,
        position: int,
        selected_key: str,
        is_correct: bool,
        now: float | None = None,
    ) -> dict[str, Any]:
        timestamp = time.time() if now is None else float(now)
        key = str(selected_key).upper()
        if key not in {"A", "B", "C", "D"}:
            return {"accepted": False, "reason": "invalid_option"}

        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            battle = con.execute(
                "SELECT * FROM battle_challenges WHERE challenge_id=?",
                (challenge_id,),
            ).fetchone()
            if not battle:
                return {"accepted": False, "reason": "missing"}
            if battle["status"] != "active":
                return {"accepted": False, "reason": str(battle["status"])}
            player = con.execute(
                """SELECT * FROM battle_players
                   WHERE challenge_id=? AND user_id=?""",
                (challenge_id, int(user_id)),
            ).fetchone()
            if not player:
                return {"accepted": False, "reason": "not_player"}
            if player["status"] != "active":
                return {"accepted": False, "reason": "already_finished"}
            current = int(battle["current_index"])
            if int(position) != current:
                return {"accepted": False, "reason": "stale_question", "current_index": current}
            if timestamp >= float(battle["question_deadline_at"]):
                return {"accepted": False, "reason": "question_expired", "current_index": current}

            question_ids = json.loads(battle["question_ids_json"])
            question_id = str(question_ids[current])
            elapsed_ms = int(
                round(
                    max(
                        0.0,
                        min(
                            float(battle["question_seconds"]),
                            timestamp - float(battle["question_started_at"]),
                        ),
                    )
                    * 1000
                )
            )
            try:
                con.execute(
                    """INSERT INTO battle_answers
                       (challenge_id,user_id,position,question_id,selected_option_key,
                        is_correct,answered_at,elapsed_ms)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        challenge_id,
                        int(user_id),
                        current,
                        question_id,
                        key,
                        int(bool(is_correct)),
                        timestamp,
                        elapsed_ms,
                    ),
                )
            except sqlite3.IntegrityError:
                return {"accepted": False, "reason": "duplicate"}

            con.execute(
                """UPDATE battle_players
                   SET correct_count=correct_count+?,total_time_ms=total_time_ms+?
                   WHERE challenge_id=? AND user_id=?""",
                (int(bool(is_correct)), elapsed_ms, challenge_id, int(user_id)),
            )

            if current == int(battle["question_count"]) - 1:
                con.execute(
                    """UPDATE battle_players SET status='finished',finished_at=?
                       WHERE challenge_id=? AND user_id=?""",
                    (timestamp, challenge_id, int(user_id)),
                )

            answered = int(
                con.execute(
                    """SELECT COUNT(*) FROM battle_answers
                       WHERE challenge_id=? AND position=?""",
                    (challenge_id, current),
                ).fetchone()[0]
            )
            if answered == 2:
                if current == int(battle["question_count"]) - 1:
                    self._finalize_locked(con, challenge_id, timestamp)
                else:
                    next_index = current + 1
                    con.execute(
                        """UPDATE battle_challenges
                           SET current_index=?,question_started_at=?,question_deadline_at=?
                           WHERE challenge_id=? AND status='active'""",
                        (
                            next_index,
                            timestamp,
                            timestamp + int(battle["question_seconds"]),
                            challenge_id,
                        ),
                    )

            updated = con.execute(
                "SELECT status,current_index FROM battle_challenges WHERE challenge_id=?",
                (challenge_id,),
            ).fetchone()
            return {
                "accepted": True,
                "status": str(updated["status"]),
                "current_index": int(updated["current_index"]),
                "question_answered_count": answered,
            }

    def advance_expired_question(
        self,
        challenge_id: str,
        now: float | None = None,
    ) -> dict[str, Any]:
        timestamp = time.time() if now is None else float(now)
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            battle = con.execute(
                "SELECT * FROM battle_challenges WHERE challenge_id=?",
                (challenge_id,),
            ).fetchone()
            if not battle or battle["status"] != "active":
                return {"advanced": False, "status": str(battle["status"]) if battle else "missing"}
            if timestamp < float(battle["question_deadline_at"]):
                return {"advanced": False, "status": "active", "reason": "not_due"}

            current = int(battle["current_index"])
            question_ids = json.loads(battle["question_ids_json"])
            players = con.execute(
                "SELECT user_id,status FROM battle_players WHERE challenge_id=?",
                (challenge_id,),
            ).fetchall()
            timeout_ms = int(battle["question_seconds"]) * 1000
            for player in players:
                user_id = int(player["user_id"])
                exists = con.execute(
                    """SELECT 1 FROM battle_answers
                       WHERE challenge_id=? AND user_id=? AND position=?""",
                    (challenge_id, user_id, current),
                ).fetchone()
                if exists:
                    continue
                con.execute(
                    """INSERT INTO battle_answers
                       (challenge_id,user_id,position,question_id,selected_option_key,
                        is_correct,answered_at,elapsed_ms)
                       VALUES(?,?,?,?,NULL,NULL,NULL,?)""",
                    (challenge_id, user_id, current, str(question_ids[current]), timeout_ms),
                )
                con.execute(
                    """UPDATE battle_players
                       SET total_time_ms=total_time_ms+?
                       WHERE challenge_id=? AND user_id=? AND status='active'""",
                    (timeout_ms, challenge_id, user_id),
                )

            is_last = current >= int(battle["question_count"]) - 1
            if is_last:
                con.execute(
                    """UPDATE battle_players SET status='finished',finished_at=?
                       WHERE challenge_id=? AND status='active'""",
                    (timestamp, challenge_id),
                )
                self._finalize_locked(con, challenge_id, timestamp)
            else:
                con.execute(
                    """UPDATE battle_challenges
                       SET current_index=?,question_started_at=?,question_deadline_at=?
                       WHERE challenge_id=? AND status='active'""",
                    (
                        current + 1,
                        timestamp,
                        timestamp + int(battle["question_seconds"]),
                        challenge_id,
                    ),
                )

            updated = con.execute(
                "SELECT status,current_index FROM battle_challenges WHERE challenge_id=?",
                (challenge_id,),
            ).fetchone()
            return {
                "advanced": True,
                "status": str(updated["status"]),
                "current_index": int(updated["current_index"]),
            }

    def answer_review(self, challenge_id: str, position: int) -> dict[str, Any] | None:
        with self._connect() as con:
            battle = con.execute(
                "SELECT * FROM battle_challenges WHERE challenge_id=? AND status='completed'",
                (challenge_id,),
            ).fetchone()
            if not battle:
                return None
            if position < 0 or position >= int(battle["question_count"]):
                return None
            question_ids = json.loads(battle["question_ids_json"])
            answers = con.execute(
                """SELECT p.user_id,p.display_name,a.selected_option_key,a.is_correct,a.elapsed_ms
                   FROM battle_players p
                   LEFT JOIN battle_answers a
                     ON a.challenge_id=p.challenge_id AND a.user_id=p.user_id AND a.position=?
                   WHERE p.challenge_id=? ORDER BY p.rowid""",
                (int(position), challenge_id),
            ).fetchall()
            return {
                "question_id": str(question_ids[int(position)]),
                "position": int(position),
                "question_count": int(battle["question_count"]),
                "players": [dict(row) for row in answers],
            }

    def result(self, challenge_id: str) -> dict[str, Any] | None:
        battle = self.get_challenge(challenge_id)
        if not battle:
            return None
        if battle["status"] != "completed":
            return None
        return battle
