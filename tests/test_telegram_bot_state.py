import tempfile
import unittest
from pathlib import Path

from telegram_bot.storage import BotState


class BotStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = BotState(Path(self.tmp.name) / "state.sqlite3")
        self.state.touch_user(123, "student", "Test")

    def tearDown(self):
        self.tmp.cleanup()

    def test_quiz_answer_and_completion_are_persistent(self):
        sid = self.state.create_session(123, 456, "history", ["q1", "q2"])
        self.assertIsNotNone(self.state.session(sid, 123))
        self.assertTrue(self.state.record_answer(sid, 123, 0, "B", True))
        self.assertFalse(self.state.record_answer(sid, 123, 0, "A", False))
        updated = self.state.advance(sid, 123)
        self.assertEqual(updated["current_index"], 1)
        self.assertTrue(self.state.record_answer(sid, 123, 1, "C", False))
        self.assertIsNone(self.state.advance(sid, 123))
        self.assertEqual(self.state.progress(123), {
            "total_answered": 2, "total_correct": 1, "completed_quizzes": 1
        })
        reopened = BotState(Path(self.tmp.name) / "state.sqlite3")
        self.assertEqual(reopened.progress(123)["total_correct"], 1)

    def test_new_quiz_cancels_previous_active_session(self):
        first = self.state.create_session(123, 456, "history", ["q1"])
        second = self.state.create_session(123, 456, "geography", ["q2"])
        self.assertEqual(self.state.session(first, 123)["status"], "cancelled")
        self.assertEqual(self.state.active_session(123)["session_id"], second)


if __name__ == "__main__":
    unittest.main(verbosity=2)
