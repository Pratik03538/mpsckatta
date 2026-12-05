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
                    current_index INTEGER NOT NULL DEFAULT 0,
                    question_started_at REAL,
                    question_deadline_at REAL,
                    message_id INTEGER,
                    private_ready INTEGER NOT NULL DEFAULT 0,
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
            player_columns = {str(row["name"]) for row in con.execute("PRAGMA table_info(battle_players)").fetchall()}
            migrations = {"current_index":"INTEGER NOT NULL DEFAULT 0", "question_started_at":"REAL", "question_deadline_at":"REAL", "message_id":"INTEGER", "private_ready":"INTEGER NOT NULL DEFAULT 0"}
            for column, definition in migrations.items():
                if column not in player_columns:
                    con.execute(f"ALTER TABLE battle_players ADD COLUMN {column} {definition}")
            con.execute("""UPDATE battle_players SET
                current_index=COALESCE((SELECT current_index FROM battle_challenges c WHERE c.challenge_id=battle_players.challenge_id),0),
                question_started_at=COALESCE(question_started_at,(SELECT question_started_at FROM battle_challenges c WHERE c.challenge_id=battle_players.challenge_id)),
                question_deadline_at=COALESCE(question_deadline_at,(SELECT question_deadline_at FROM battle_challenges c WHERE c.challenge_id=battle_players.challenge_id))
                WHERE status='active'""")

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

    def create_challenge(self, draft_id: str, creator_id: int, question_ids: list[str], question_count: int, now: float | None = None) -> str:
        timestamp = time.time() if now is None else float(now)
        count, ids = int(question_count), [str(item) for item in question_ids]
        if count not in ALLOWED_LENGTHS:
            raise BattleError("या चाचणीसाठी प्रश्नांची संख्या उपलब्ध नाही.")
        if len(ids) != count or len(set(ids)) != count:
            raise BattleError("प्रश्नसंचात पुरेसे वेगवेगळे प्रश्न उपलब्ध नाहीत.")
        challenge_id = self._id()
        with self._connect() as con:
            draft = con.execute("""SELECT * FROM battle_drafts WHERE draft_id=? AND creator_id=? AND status='choose_length' AND expires_at>=?""", (draft_id, int(creator_id), timestamp)).fetchone()
            if not draft:
                raise BattleError("आव्हान तयार करण्याची वेळ संपली आहे. पुन्हा प्रयत्न करा.")
            con.execute("""INSERT INTO battle_challenges
                (challenge_id,chat_id,chat_type,creator_id,creator_name,subject_slug,question_ids_json,question_count,status,created_at,question_seconds)
                VALUES(?,?,?,?,?,?,?,?,'pending',?,?)""",
                (challenge_id,int(draft["chat_id"]),str(draft["chat_type"]),int(draft["creator_id"]),str(draft["creator_name"]),draft["subject_slug"],json.dumps(ids,ensure_ascii=False),count,timestamp,int(draft["question_seconds"])))
            con.execute("""INSERT INTO battle_players(challenge_id,user_id,display_name,status,private_ready,current_index)
                VALUES(?,?,?,'waiting',0,0)""",(challenge_id,int(draft["creator_id"]),str(draft["creator_name"])))
            con.execute("DELETE FROM battle_drafts WHERE draft_id=?",(draft_id,))
        return challenge_id

    def pending_challenges(self) -> list[dict[str, Any]]:
        with self._connect() as con:
            rows=con.execute("SELECT challenge_id,status,created_at,accepted_at FROM battle_challenges WHERE status IN ('pending','accepted')").fetchall()
        return [{"challenge_id":str(r["challenge_id"]),"status":str(r["status"]),
                 "expires_at":float(r["accepted_at"] if r["status"]=="accepted" else r["created_at"])+CHALLENGE_TTL_SECONDS} for r in rows]

    def expire_pending_challenge(self, challenge_id: str, now: float | None = None) -> bool:
        timestamp=time.time() if now is None else float(now)
        with self._connect() as con:
            cur=con.execute("""UPDATE battle_challenges SET status='expired',finished_at=?
                WHERE challenge_id=? AND ((status='pending' AND created_at+?<=?)
                OR (status='accepted' AND accepted_at+?<=?))""",
                (timestamp,challenge_id,CHALLENGE_TTL_SECONDS,timestamp,CHALLENGE_TTL_SECONDS,timestamp))
            return cur.rowcount==1

    def set_message_id(self, challenge_id: str, message_id: int) -> bool:
        with self._connect() as con:
            cur = con.execute(
                "UPDATE battle_challenges SET message_id=? WHERE challenge_id=?",
                (int(message_id), challenge_id),
            )
            return cur.rowcount == 1

    def cancel_challenge(self, challenge_id: str, creator_id: int, now: float | None = None) -> bool:
        timestamp=time.time() if now is None else float(now)
        with self._connect() as con:
            cur=con.execute("""UPDATE battle_challenges SET status='cancelled',finished_at=?
                WHERE challenge_id=? AND creator_id=? AND status IN ('pending','accepted')""",
                (timestamp,challenge_id,int(creator_id)))
            return cur.rowcount==1

    def accept_challenge(self, challenge_id: str, opponent_id: int, opponent_name: str, now: float | None = None) -> dict[str, Any]:
        timestamp=time.time() if now is None else float(now)
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            battle=con.execute("SELECT * FROM battle_challenges WHERE challenge_id=?",(challenge_id,)).fetchone()
            if not battle: return {"accepted":False,"reason":"missing"}
            if int(battle["creator_id"])==int(opponent_id): return {"accepted":False,"reason":"self"}
            if battle["status"]!="pending": return {"accepted":False,"reason":str(battle["status"])}
            if timestamp-float(battle["created_at"])>CHALLENGE_TTL_SECONDS:
                con.execute("UPDATE battle_challenges SET status='expired',finished_at=? WHERE challenge_id=?",(timestamp,challenge_id))
                return {"accepted":False,"reason":"expired"}
            con.execute("""UPDATE battle_challenges SET opponent_id=?,opponent_name=?,status='accepted',accepted_at=?
                WHERE challenge_id=? AND status='pending'""",(int(opponent_id),str(opponent_name)[:80],timestamp,challenge_id))
            con.execute("""INSERT INTO battle_players(challenge_id,user_id,display_name,status,private_ready,current_index)
                VALUES(?,?,?,'waiting',0,0)""",(challenge_id,int(opponent_id),str(opponent_name)[:80]))
            return {"accepted":True,"status":"accepted","waiting_for_creator":True}

    def set_player_ready(self, challenge_id: str, user_id: int, ready: bool = True) -> bool:
        with self._connect() as con:
            cur=con.execute("UPDATE battle_players SET private_ready=? WHERE challenge_id=? AND user_id=?",
                (int(bool(ready)),challenge_id,int(user_id)))
            return cur.rowcount==1

    def player(self, challenge_id: str, user_id: int) -> dict[str, Any] | None:
        with self._connect() as con:
            row=con.execute("SELECT * FROM battle_players WHERE challenge_id=? AND user_id=?",
                (challenge_id,int(user_id))).fetchone()
        return dict(row) if row else None

    def set_player_message_id(self, challenge_id: str, user_id: int, message_id: int) -> bool:
        with self._connect() as con:
            cur=con.execute("UPDATE battle_players SET message_id=? WHERE challenge_id=? AND user_id=?",
                (int(message_id),challenge_id,int(user_id)))
            return cur.rowcount==1

    def start_challenge(self, challenge_id: str, creator_id: int, now: float | None = None) -> dict[str, Any]:
        timestamp=time.time() if now is None else float(now)
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            battle=con.execute("SELECT * FROM battle_challenges WHERE challenge_id=?",(challenge_id,)).fetchone()
            if not battle: return {"started":False,"reason":"missing"}
            if int(battle["creator_id"])!=int(creator_id): return {"started":False,"reason":"not_creator"}
            if battle["status"]!="accepted": return {"started":False,"reason":str(battle["status"])}
            players=con.execute("SELECT user_id,private_ready FROM battle_players WHERE challenge_id=? ORDER BY rowid",(challenge_id,)).fetchall()
            if len(players)!=2: return {"started":False,"reason":"players_missing"}
            if not all(bool(p["private_ready"]) for p in players): return {"started":False,"reason":"not_ready"}
            con.execute("UPDATE battle_challenges SET status='active',started_at=? WHERE challenge_id=? AND status='accepted'",(timestamp,challenge_id))
            con.execute("""UPDATE battle_players SET status='active',current_index=0,question_started_at=?,
                question_deadline_at=?,finished_at=NULL WHERE challenge_id=? AND status='waiting'""",
                (timestamp,timestamp+int(battle["question_seconds"]),challenge_id))
            return {"started":True,"status":"active","players":[int(p["user_id"]) for p in players]}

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


    def record_player_answer(self, challenge_id: str, user_id: int, position: int, selected_key: str, is_correct: bool, now: float | None = None) -> dict[str, Any]:
        timestamp=time.time() if now is None else float(now)
        key=str(selected_key).upper()
        if key not in {"A","B","C","D"}: return {"accepted":False,"reason":"invalid_option"}
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            battle=con.execute("SELECT * FROM battle_challenges WHERE challenge_id=?",(challenge_id,)).fetchone()
            if not battle or battle["status"]!="active": return {"accepted":False,"reason":str(battle["status"]) if battle else "missing"}
            p=con.execute("SELECT * FROM battle_players WHERE challenge_id=? AND user_id=?",(challenge_id,int(user_id))).fetchone()
            if not p: return {"accepted":False,"reason":"not_player"}
            if p["status"]!="active": return {"accepted":False,"reason":"already_finished"}
            pos=int(p["current_index"])
            if int(position)!=pos: return {"accepted":False,"reason":"stale_question","current_index":pos}
            if p["question_deadline_at"] is None or timestamp>=float(p["question_deadline_at"]): return {"accepted":False,"reason":"question_expired","current_index":pos}
            ids=json.loads(battle["question_ids_json"])
            elapsed=int(round(max(0.0,min(float(battle["question_seconds"]),timestamp-float(p["question_started_at"] or timestamp)))*1000))
            try:
                con.execute("""INSERT INTO battle_answers(challenge_id,user_id,position,question_id,selected_option_key,is_correct,answered_at,elapsed_ms)
                    VALUES(?,?,?,?,?,?,?,?)""",(challenge_id,int(user_id),pos,str(ids[pos]),key,int(bool(is_correct)),timestamp,elapsed))
            except sqlite3.IntegrityError:
                return {"accepted":False,"reason":"duplicate"}
            nxt=pos+1
            if nxt>=int(battle["question_count"]):
                con.execute("""UPDATE battle_players SET correct_count=correct_count+?,total_time_ms=total_time_ms+?,
                    status='finished',finished_at=?,question_deadline_at=NULL WHERE challenge_id=? AND user_id=?""",
                    (int(bool(is_correct)),elapsed,timestamp,challenge_id,int(user_id)))
            else:
                con.execute("""UPDATE battle_players SET correct_count=correct_count+?,total_time_ms=total_time_ms+?,
                    current_index=?,question_started_at=?,question_deadline_at=? WHERE challenge_id=? AND user_id=?""",
                    (int(bool(is_correct)),elapsed,nxt,timestamp,timestamp+int(battle["question_seconds"]),challenge_id,int(user_id)))
            unfinished=con.execute("SELECT COUNT(*) FROM battle_players WHERE challenge_id=? AND status!='finished'",(challenge_id,)).fetchone()[0]
            if int(unfinished)==0: self._finalize_locked(con,challenge_id,timestamp)
            p2=con.execute("SELECT status,current_index FROM battle_players WHERE challenge_id=? AND user_id=?",(challenge_id,int(user_id))).fetchone()
            match=con.execute("SELECT status FROM battle_challenges WHERE challenge_id=?",(challenge_id,)).fetchone()
            return {"accepted":True,"status":str(match["status"]),"player_status":str(p2["status"]),"current_index":int(p2["current_index"])}

    def advance_player_timeout(self, challenge_id: str, user_id: int, now: float | None = None) -> dict[str, Any]:
        timestamp=time.time() if now is None else float(now)
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            battle=con.execute("SELECT * FROM battle_challenges WHERE challenge_id=?",(challenge_id,)).fetchone()
            if not battle or battle["status"]!="active": return {"advanced":False,"status":str(battle["status"]) if battle else "missing"}
            p=con.execute("SELECT * FROM battle_players WHERE challenge_id=? AND user_id=?",(challenge_id,int(user_id))).fetchone()
            if not p: return {"advanced":False,"status":"not_player"}
            if p["status"]!="active": return {"advanced":False,"status":"finished"}
            if p["question_deadline_at"] is None or timestamp<float(p["question_deadline_at"]): return {"advanced":False,"status":"active","reason":"not_due"}
            pos=int(p["current_index"]); ids=json.loads(battle["question_ids_json"])
            timeout=int(battle["question_seconds"])*1000
            con.execute("""INSERT OR IGNORE INTO battle_answers(challenge_id,user_id,position,question_id,selected_option_key,is_correct,answered_at,elapsed_ms)
                VALUES(?,?,?, ?,NULL,NULL,NULL,?)""",(challenge_id,int(user_id),pos,str(ids[pos]),timeout))
            nxt=pos+1
            if nxt>=int(battle["question_count"]):
                con.execute("""UPDATE battle_players SET total_time_ms=total_time_ms+?,status='finished',
                    finished_at=?,question_deadline_at=NULL WHERE challenge_id=? AND user_id=?""",
                    (timeout,timestamp,challenge_id,int(user_id)))
            else:
                con.execute("""UPDATE battle_players SET total_time_ms=total_time_ms+?,current_index=?,
                    question_started_at=?,question_deadline_at=? WHERE challenge_id=? AND user_id=?""",
                    (timeout,nxt,timestamp,timestamp+int(battle["question_seconds"]),challenge_id,int(user_id)))
            unfinished=con.execute("SELECT COUNT(*) FROM battle_players WHERE challenge_id=? AND status!='finished'",(challenge_id,)).fetchone()[0]
            if int(unfinished)==0: self._finalize_locked(con,challenge_id,timestamp)
            p2=con.execute("SELECT status,current_index FROM battle_players WHERE challenge_id=? AND user_id=?",(challenge_id,int(user_id))).fetchone()
            match=con.execute("SELECT status FROM battle_challenges WHERE challenge_id=?",(challenge_id,)).fetchone()
            return {"advanced":True,"status":str(match["status"]),"player_status":str(p2["status"]),"current_index":int(p2["current_index"])}

    def answer_review_for_player(self, challenge_id: str, user_id: int, position: int) -> dict[str, Any] | None:
        with self._connect() as con:
            battle=con.execute("SELECT * FROM battle_challenges WHERE challenge_id=? AND status IN ('active','completed')",(challenge_id,)).fetchone()
            player=con.execute("SELECT * FROM battle_players WHERE challenge_id=? AND user_id=? AND status='finished'",(challenge_id,int(user_id))).fetchone()
            if not battle or not player or position<0 or position>=int(battle["question_count"]): return None
            ids=json.loads(battle["question_ids_json"])
            answer=con.execute("SELECT selected_option_key,is_correct,elapsed_ms FROM battle_answers WHERE challenge_id=? AND user_id=? AND position=?",(challenge_id,int(user_id),int(position))).fetchone()
            return {"question_id":str(ids[int(position)]),"position":int(position),"question_count":int(battle["question_count"]),"player":dict(answer) if answer else None}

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

    def answer_review(

    def record_player_answer(self, challenge_id: str, user_id: int, position: int, selected_key: str, is_correct: bool, now: float | None = None) -> dict[str, Any]:
        timestamp=time.time() if now is None else float(now)
        key=str(selected_key).upper()
        if key not in {"A","B","C","D"}: return {"accepted":False,"reason":"invalid_option"}
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            battle=con.execute("SELECT * FROM battle_challenges WHERE challenge_id=?",(challenge_id,)).fetchone()
            if not battle or battle["status"]!="active": return {"accepted":False,"reason":str(battle["status"]) if battle else "missing"}
            p=con.execute("SELECT * FROM battle_players WHERE challenge_id=? AND user_id=?",(challenge_id,int(user_id))).fetchone()
            if not p: return {"accepted":False,"reason":"not_player"}
            if p["status"]!="active": return {"accepted":False,"reason":"already_finished"}
            pos=int(p["current_index"])
            if int(position)!=pos: return {"accepted":False,"reason":"stale_question","current_index":pos}
            if p["question_deadline_at"] is None or timestamp>=float(p["question_deadline_at"]): return {"accepted":False,"reason":"question_expired","current_index":pos}
            ids=json.loads(battle["question_ids_json"])
            elapsed=int(round(max(0.0,min(float(battle["question_seconds"]),timestamp-float(p["question_started_at"] or timestamp)))*1000))
            try:
                con.execute("""INSERT INTO battle_answers(challenge_id,user_id,position,question_id,selected_option_key,is_correct,answered_at,elapsed_ms)
                    VALUES(?,?,?,?,?,?,?,?)""",(challenge_id,int(user_id),pos,str(ids[pos]),key,int(bool(is_correct)),timestamp,elapsed))
            except sqlite3.IntegrityError:
                return {"accepted":False,"reason":"duplicate"}
            nxt=pos+1
            if nxt>=int(battle["question_count"]):
                con.execute("""UPDATE battle_players SET correct_count=correct_count+?,total_time_ms=total_time_ms+?,
                    status='finished',finished_at=?,question_deadline_at=NULL WHERE challenge_id=? AND user_id=?""",
                    (int(bool(is_correct)),elapsed,timestamp,challenge_id,int(user_id)))
            else:
                con.execute("""UPDATE battle_players SET correct_count=correct_count+?,total_time_ms=total_time_ms+?,
                    current_index=?,question_started_at=?,question_deadline_at=? WHERE challenge_id=? AND user_id=?""",
                    (int(bool(is_correct)),elapsed,nxt,timestamp,timestamp+int(battle["question_seconds"]),challenge_id,int(user_id)))
            unfinished=con.execute("SELECT COUNT(*) FROM battle_players WHERE challenge_id=? AND status!='finished'",(challenge_id,)).fetchone()[0]
            if int(unfinished)==0: self._finalize_locked(con,challenge_id,timestamp)
            p2=con.execute("SELECT status,current_index FROM battle_players WHERE challenge_id=? AND user_id=?",(challenge_id,int(user_id))).fetchone()
            match=con.execute("SELECT status FROM battle_challenges WHERE challenge_id=?",(challenge_id,)).fetchone()
            return {"accepted":True,"status":str(match["status"]),"player_status":str(p2["status"]),"current_index":int(p2["current_index"])}

    def advance_player_timeout(self, challenge_id: str, user_id: int, now: float | None = None) -> dict[str, Any]:
        timestamp=time.time() if now is None else float(now)
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            battle=con.execute("SELECT * FROM battle_challenges WHERE challenge_id=?",(challenge_id,)).fetchone()
            if not battle or battle["status"]!="active": return {"advanced":False,"status":str(battle["status"]) if battle else "missing"}
            p=con.execute("SELECT * FROM battle_players WHERE challenge_id=? AND user_id=?",(challenge_id,int(user_id))).fetchone()
            if not p: return {"advanced":False,"status":"not_player"}
            if p["status"]!="active": return {"advanced":False,"status":"finished"}
            if p["question_deadline_at"] is None or timestamp<float(p["question_deadline_at"]): return {"advanced":False,"status":"active","reason":"not_due"}
            pos=int(p["current_index"]); ids=json.loads(battle["question_ids_json"])
            timeout=int(battle["question_seconds"])*1000
            con.execute("""INSERT OR IGNORE INTO battle_answers(challenge_id,user_id,position,question_id,selected_option_key,is_correct,answered_at,elapsed_ms)
                VALUES(?,?,?, ?,NULL,NULL,NULL,?)""",(challenge_id,int(user_id),pos,str(ids[pos]),timeout))
            nxt=pos+1
            if nxt>=int(battle["question_count"]):
                con.execute("""UPDATE battle_players SET total_time_ms=total_time_ms+?,status='finished',
                    finished_at=?,question_deadline_at=NULL WHERE challenge_id=? AND user_id=?""",
                    (timeout,timestamp,challenge_id,int(user_id)))
            else:
                con.execute("""UPDATE battle_players SET total_time_ms=total_time_ms+?,current_index=?,
                    question_started_at=?,question_deadline_at=? WHERE challenge_id=? AND user_id=?""",
                    (timeout,nxt,timestamp,timestamp+int(battle["question_seconds"]),challenge_id,int(user_id)))
            unfinished=con.execute("SELECT COUNT(*) FROM battle_players WHERE challenge_id=? AND status!='finished'",(challenge_id,)).fetchone()[0]
            if int(unfinished)==0: self._finalize_locked(con,challenge_id,timestamp)
            p2=con.execute("SELECT status,current_index FROM battle_players WHERE challenge_id=? AND user_id=?",(challenge_id,int(user_id))).fetchone()
            match=con.execute("SELECT status FROM battle_challenges WHERE challenge_id=?",(challenge_id,)).fetchone()
            return {"advanced":True,"status":str(match["status"]),"player_status":str(p2["status"]),"current_index":int(p2["current_index"])}

    def answer_review_for_player(self, challenge_id: str, user_id: int, position: int) -> dict[str, Any] | None:
        with self._connect() as con:
            battle=con.execute("SELECT * FROM battle_challenges WHERE challenge_id=? AND status IN ('active','completed')",(challenge_id,)).fetchone()
            player=con.execute("SELECT * FROM battle_players WHERE challenge_id=? AND user_id=? AND status='finished'",(challenge_id,int(user_id))).fetchone()
            if not battle or not player or position<0 or position>=int(battle["question_count"]): return None
            ids=json.loads(battle["question_ids_json"])
            answer=con.execute("SELECT selected_option_key,is_correct,elapsed_ms FROM battle_answers WHERE challenge_id=? AND user_id=? AND position=?",(challenge_id,int(user_id),int(position))).fetchone()
            return {"question_id":str(ids[int(position)]),"position":int(position),"question_count":int(battle["question_count"]),"player":dict(answer) if answer else None}

    def result(self, challenge_id: str) -> dict[str, Any] | None:
        battle = self.get_challenge(challenge_id)
        if not battle:
            return None
        if battle["status"] != "completed":
            return None
        return battle
