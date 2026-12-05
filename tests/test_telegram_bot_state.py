import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from telegram_bot.storage import BotState, quiz_duration_seconds


class BotStateTests(unittest.TestCase):
    def test_total_test_duration_is_one_minute_per_question(self):
        self.assertEqual(quiz_duration_seconds(5), 5 * 60)
        self.assertEqual(quiz_duration_seconds(10), 10 * 60)
        self.assertEqual(quiz_duration_seconds(20), 20 * 60)
        self.assertEqual(quiz_duration_seconds(30), 30 * 60)
        for invalid in (0, 1, 15, 50):
            with self.assertRaises(ValueError):
                quiz_duration_seconds(invalid)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "state.sqlite3"
        self.state = BotState(self.db_path)
        self.state.touch_user(123, "student", "Test")

    def tearDown(self):
        self.tmp.cleanup()

    def test_answers_progress_and_auto_completion_are_persistent(self):
        sid = self.state.create_session(123, 456, "history", ["q1", "q2"], duration_seconds=180)
        first = self.state.session(sid, 123)
        self.assertIsNotNone(first["deadline_at"])
        self.assertEqual(first["duration_seconds"], 180)

        self.assertTrue(self.state.record_answer(sid, 123, 0, "B", True))
        updated = self.state.advance(sid, 123)
        self.assertEqual(updated["current_index"], 1)

        # Answering the final question automatically finalizes the test.
        self.assertTrue(self.state.record_answer(sid, 123, 1, "C", False))
        self.assertEqual(self.state.session(sid, 123)["status"], "completed")
        self.assertEqual(self.state.session(sid, 123)["finish_reason"], "all_answered")

        summary = self.state.session_summary(sid, 123)
        self.assertEqual(
            {key: summary[key] for key in ("total", "attempted", "correct", "incorrect", "unanswered")},
            {"total": 2, "attempted": 2, "correct": 1, "incorrect": 1, "unanswered": 0},
        )
        self.assertEqual(self.state.progress(123), {
            "total_answered": 2, "total_correct": 1, "completed_quizzes": 1
        })

        reopened = BotState(self.db_path)
        self.assertEqual(reopened.progress(123)["total_correct"], 1)
        self.assertEqual(reopened.session_summary(sid, 123)["score"], 1)

    def test_answering_each_question_advances_and_final_answer_submits(self):
        sid = self.state.create_session(
            123, 456, "history", ["q1", "q2", "q3"], duration_seconds=180
        )

        self.assertTrue(self.state.record_answer(sid, 123, 0, "A", True))
        first_advance = self.state.advance(sid, 123)
        self.assertEqual(first_advance["current_index"], 1)

        self.assertTrue(self.state.record_answer(sid, 123, 1, "B", False))
        second_advance = self.state.advance(sid, 123)
        self.assertEqual(second_advance["current_index"], 2)

        self.assertTrue(self.state.record_answer(sid, 123, 2, "C", True))
        completed = self.state.session(sid, 123)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["finish_reason"], "all_answered")

        summary = self.state.session_summary(sid, 123)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["correct"], 2)
        self.assertEqual(summary["incorrect"], 1)
        self.assertEqual(summary["unanswered"], 0)

    def test_submitted_quiz_retains_question_level_answers_for_review(self):
        sid = self.state.create_session(
            123, 456, "history", ["q1", "q2", "q3"], duration_seconds=180
        )
        self.assertTrue(self.state.record_answer(sid, 123, 0, "B", True))
        advanced = self.state.advance(sid, 123)
        self.assertEqual(advanced["current_index"], 1)
        self.assertTrue(self.state.record_answer(sid, 123, 1, "D", False))
        summary = self.state.submit_session(sid, 123, "manual")

        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["attempted"], 2)
        self.assertEqual(summary["correct"], 1)
        self.assertEqual(summary["incorrect"], 1)
        self.assertEqual(summary["unanswered"], 1)

        first = self.state.session_question(sid, 0)
        second = self.state.session_question(sid, 1)
        third = self.state.session_question(sid, 2)
        self.assertEqual((first["selected_option_key"], first["is_correct"]), ("B", 1))
        self.assertEqual((second["selected_option_key"], second["is_correct"]), ("D", 0))
        self.assertIsNone(third["selected_option_key"])
        self.assertIsNone(third["is_correct"])


    def test_record_answer_and_advance_atomically_moves_to_next_question(self):
        sid = self.state.create_session(
            123, 456, "history", ["q1", "q2", "q3"], duration_seconds=180
        )
        first = self.state.record_answer_and_advance(sid, 123, 0, "A", True)
        self.assertEqual(first, {"accepted": True, "status": "active", "current_index": 1})
        self.assertEqual(self.state.session(sid, 123)["current_index"], 1)
        self.assertEqual(self.state.session_question(sid, 0)["selected_option_key"], "A")

        second = self.state.record_answer_and_advance(sid, 123, 1, "B", False)
        self.assertEqual(second, {"accepted": True, "status": "active", "current_index": 2})
        self.assertEqual(self.state.session(sid, 123)["current_index"], 2)

        final = self.state.record_answer_and_advance(sid, 123, 2, "C", True)
        self.assertEqual(final["status"], "completed")
        self.assertTrue(final["accepted"])
        summary = self.state.session_summary(sid, 123)
        self.assertEqual(
            (summary["total"], summary["correct"], summary["incorrect"], summary["unanswered"]),
            (3, 2, 1, 0),
        )

    def test_record_answer_and_advance_rejects_stale_and_duplicate_taps(self):
        sid = self.state.create_session(
            123, 456, "history", ["q1", "q2"], duration_seconds=120
        )
        stale = self.state.record_answer_and_advance(sid, 123, 1, "A", True)
        self.assertFalse(stale["accepted"])
        self.assertEqual(stale["reason"], "stale_question")

        first = self.state.record_answer_and_advance(sid, 123, 0, "B", True)
        self.assertTrue(first["accepted"])
        duplicate = self.state.record_answer_and_advance(sid, 123, 0, "C", False)
        self.assertFalse(duplicate["accepted"])
        self.assertEqual(duplicate["reason"], "stale_question")
        self.assertEqual(self.state.session_metrics(sid)["attempted"], 1)

    def test_manual_submission_preserves_unanswered_and_is_idempotent(self):
        sid = self.state.create_session(123, 456, "history", ["q1", "q2", "q3"], duration_seconds=300)
        self.assertTrue(self.state.record_answer(sid, 123, 0, "A", False))

        first = self.state.submit_session(sid, 123, "manual")
        second = self.state.submit_session(sid, 123, "manual")

        self.assertEqual(first["finish_reason"], "manual")
        self.assertEqual(first["attempted"], 1)
        self.assertEqual(first["incorrect"], 1)
        self.assertEqual(first["unanswered"], 2)
        self.assertEqual(second["unanswered"], 2)
        self.assertEqual(self.state.progress(123)["completed_quizzes"], 1)

    def test_expired_deadline_rejects_late_answer_and_auto_submits_once(self):
        sid = self.state.create_session(123, 456, "history", ["q1", "q2"], duration_seconds=90)
        with closing(sqlite3.connect(self.db_path)) as con, con:
            con.execute("UPDATE quiz_sessions SET deadline_at=? WHERE session_id=?", (time.time() - 1, sid))

        self.assertFalse(self.state.record_answer(sid, 123, 0, "A", True))
        summary = self.state.session_summary(sid, 123)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["finish_reason"], "time_expired")
        self.assertEqual(summary["attempted"], 0)
        self.assertEqual(summary["unanswered"], 2)

        # A repeated submit does not increment completed tests a second time.
        self.state.submit_session(sid, 123, "manual")
        self.assertEqual(self.state.progress(123)["completed_quizzes"], 1)

    def test_duplicate_invalid_and_out_of_order_answers_are_rejected(self):
        sid = self.state.create_session(123, 456, "history", ["q1", "q2"], duration_seconds=120)
        self.assertFalse(self.state.record_answer(sid, 123, 1, "A", True))
        self.assertFalse(self.state.record_answer(sid, 123, 0, "X", True))
        self.assertTrue(self.state.record_answer(sid, 123, 0, "B", True))
        self.assertFalse(self.state.record_answer(sid, 123, 0, "A", False))
        self.assertEqual(self.state.session_metrics(sid)["attempted"], 1)

    def test_restart_preserves_deadline_current_question_and_saved_answer(self):
        sid = self.state.create_session(123, 456, "geography", ["q1", "q2"], duration_seconds=600)
        self.assertTrue(self.state.record_answer(sid, 123, 0, "D", True))
        deadline = self.state.session(sid, 123)["deadline_at"]

        reopened = BotState(self.db_path)
        session = reopened.session(sid, 123)
        question = reopened.session_question(sid, 0)

        self.assertAlmostEqual(session["deadline_at"], deadline, places=3)
        self.assertEqual(session["current_index"], 0)
        self.assertEqual(question["selected_option_key"], "D")
        self.assertEqual(reopened.active_session(123)["session_id"], sid)

    def test_new_quiz_cancels_previous_active_session(self):
        first = self.state.create_session(123, 456, "history", ["q1"], duration_seconds=120)
        second = self.state.create_session(123, 456, "geography", ["q2"], duration_seconds=120)
        self.assertEqual(self.state.session(first, 123)["status"], "cancelled")
        self.assertEqual(self.state.active_session(123)["session_id"], second)

    def test_legacy_state_database_is_migrated_without_losing_answers(self):
        legacy = Path(self.tmp.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy)) as con, con:
            con.executescript(
                """
                CREATE TABLE bot_users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    first_name TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    last_active_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE quiz_sessions (
                    session_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES bot_users(user_id),
                    chat_id INTEGER NOT NULL,
                    subject_slug TEXT,
                    question_count INTEGER NOT NULL,
                    current_index INTEGER NOT NULL DEFAULT 0,
                    score INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active',
                    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    finished_at TEXT
                );
                CREATE TABLE quiz_session_questions (
                    session_id TEXT NOT NULL REFERENCES quiz_sessions(session_id),
                    position INTEGER NOT NULL,
                    question_id TEXT NOT NULL,
                    selected_option_key TEXT,
                    is_correct INTEGER,
                    answered_at TEXT,
                    PRIMARY KEY(session_id, position)
                );
                CREATE TABLE user_progress (
                    user_id INTEGER PRIMARY KEY REFERENCES bot_users(user_id),
                    total_answered INTEGER NOT NULL DEFAULT 0,
                    total_correct INTEGER NOT NULL DEFAULT 0,
                    completed_quizzes INTEGER NOT NULL DEFAULT 0
                );
                INSERT INTO bot_users(user_id,username,first_name) VALUES(123,'student','Test');
                INSERT INTO user_progress(user_id,total_answered,total_correct) VALUES(123,1,1);
                INSERT INTO quiz_sessions(session_id,user_id,chat_id,subject_slug,question_count,score)
                    VALUES('legacy1',123,456,'history',2,1);
                INSERT INTO quiz_session_questions(session_id,position,question_id,selected_option_key,is_correct)
                    VALUES('legacy1',0,'q1','B',1);
                INSERT INTO quiz_session_questions(session_id,position,question_id)
                    VALUES('legacy1',1,'q2');
                """
            )

        migrated = BotState(legacy)
        session = migrated.session("legacy1", 123)
        saved = migrated.session_question("legacy1", 0)
        self.assertEqual(saved["selected_option_key"], "B")
        self.assertEqual(session["duration_seconds"], BotState.LEGACY_SESSION_SECONDS)
        self.assertGreater(session["deadline_at"], time.time())
        self.assertEqual(migrated.progress(123)["total_correct"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
