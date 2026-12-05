import tempfile
import unittest
from pathlib import Path

from telegram_bot.battle import BattleState, QUESTION_SECONDS


class BattleStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "state.sqlite3"
        self.state = BattleState(self.db_path)
        self.challenge_id = self._create_battle()

    def tearDown(self):
        self.tmp.cleanup()

    def _create_battle(self, question_count=5, now=1_000.0):
        draft_id = self.state.create_draft(
            creator_id=101,
            creator_name="आदित्य",
            chat_id=-100123,
            chat_type="supergroup",
            now=now,
        )
        self.assertTrue(self.state.set_draft_subject(draft_id, 101, "history", now=now + 1))
        challenge_id = self.state.create_challenge(
            draft_id,
            101,
            [f"q{i}" for i in range(question_count)],
            question_count,
            now=now + 2,
        )
        self.assertEqual(
            self.state.accept_challenge(
                challenge_id, 202, "स्नेहा", now=now + 3
            )["status"],
            "active",
        )
        return challenge_id

    def _create_pending_battle(self, now=2_000.0):
        draft_id = self.state.create_draft(
            creator_id=101,
            creator_name="आदित्य",
            chat_id=-100123,
            chat_type="supergroup",
            now=now,
        )
        self.assertTrue(self.state.set_draft_subject(draft_id, 101, "history", now=now + 1))
        return self.state.create_challenge(
            draft_id,
            101,
            [f"pending{i}" for i in range(5)],
            5,
            now=now + 2,
        )

    def _answer_both(
        self,
        position,
        first_at,
        second_at,
        first_correct=False,
        second_correct=False,
        first_key="A",
        second_key="B",
    ):
        first = self.state.record_answer(
            self.challenge_id, 101, position, first_key, first_correct, now=first_at
        )
        second = self.state.record_answer(
            self.challenge_id, 202, position, second_key, second_correct, now=second_at
        )
        self.assertTrue(first["accepted"])
        self.assertTrue(second["accepted"])
        return second

    def test_draft_requires_owner_and_subject_before_creating_challenge(self):
        draft_id = self.state.create_draft(101, "आदित्य", -100123, "supergroup", now=10)
        self.assertFalse(self.state.set_draft_subject(draft_id, 202, "history", now=11))
        self.assertTrue(self.state.set_draft_subject(draft_id, 101, None, now=11))
        challenge_id = self.state.create_challenge(
            draft_id, 101, [f"q{i}" for i in range(5)], 5, now=12
        )
        battle = self.state.get_challenge(challenge_id)
        self.assertEqual(battle["subject_slug"], None)
        self.assertEqual(battle["question_ids"], [f"q{i}" for i in range(5)])
        self.assertEqual(battle["status"], "pending")

    def test_only_one_opponent_can_accept_and_creator_cannot_accept(self):
        pending_id = self._create_pending_battle()
        self.assertEqual(
            self.state.accept_challenge(pending_id, 101, "आदित्य", now=2_010)["reason"],
            "self",
        )
        accepted = self.state.accept_challenge(
            pending_id, 202, "स्नेहा", now=2_011
        )
        self.assertTrue(accepted["accepted"])
        rejected = self.state.accept_challenge(
            pending_id, 303, "रोहन", now=2_012
        )
        self.assertFalse(rejected["accepted"])
        self.assertEqual(rejected["reason"], "active")
        battle = self.state.get_challenge(pending_id)
        self.assertEqual({p["user_id"] for p in battle["players"]}, {101, 202})

    def test_both_players_get_same_question_and_advance_only_after_both_answer(self):
        first = self.state.record_answer(
            self.challenge_id, 101, 0, "A", True, now=1_010
        )
        self.assertTrue(first["accepted"])
        battle = self.state.get_challenge(self.challenge_id)
        self.assertEqual(battle["current_index"], 0)
        self.assertEqual(len(battle["answers"]), 1)

        second = self.state.record_answer(
            self.challenge_id, 202, 0, "B", False, now=1_015
        )
        self.assertTrue(second["accepted"])
        self.assertEqual(second["current_index"], 1)
        battle = self.state.get_challenge(self.challenge_id)
        self.assertEqual(battle["current_index"], 1)
        self.assertEqual(battle["question_ids"][1], "q1")
        self.assertEqual(len(battle["answers"]), 2)

    def test_higher_correct_score_wins_even_when_slower(self):
        # Both participants answer the same five questions.
        self._answer_both(0, 1_010, 1_020, first_correct=True)
        self._answer_both(1, 1_030, 1_040, first_correct=True)
        self._answer_both(2, 1_050, 1_060, first_correct=True)
        self._answer_both(3, 1_070, 1_080, first_correct=True)
        self._answer_both(4, 1_090, 1_100, first_correct=True)

        result = self.state.result(self.challenge_id)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["winner_id"], 101)
        self.assertEqual(result["winner_reason"], "score")
        scores = {p["user_id"]: p["correct_count"] for p in result["players"]}
        self.assertEqual(scores, {101: 5, 202: 0})

    def test_equal_score_is_decided_by_total_answer_time(self):
        # A is quicker on total response time; B gets one of the same two points.
        self._answer_both(0, 1_006, 1_013, first_correct=True)
        self._answer_both(1, 1_018, 1_019, second_correct=True)
        self._answer_both(2, 1_020, 1_023)
        self._answer_both(3, 1_024, 1_027)
        self._answer_both(4, 1_028, 1_031)

        result = self.state.result(self.challenge_id)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["winner_id"], 101)
        self.assertEqual(result["winner_reason"], "time")
        scores = {p["user_id"]: p["correct_count"] for p in result["players"]}
        self.assertEqual(scores, {101: 1, 202: 1})
        times = {p["user_id"]: p["total_time_ms"] for p in result["players"]}
        self.assertLess(times[101], times[202])

    def test_exactly_equal_score_and_time_is_a_tie(self):
        # Both answer each question at the same elapsed time.
        for position in range(5):
            question_start = 1_010 + position * 5
            self._answer_both(
                position,
                question_start + 2,
                question_start + 2,
                first_correct=(position == 0),
                second_correct=(position == 0),
            )
        result = self.state.result(self.challenge_id)
        self.assertEqual(result["winner_id"], None)
        self.assertEqual(result["winner_reason"], "tie")
        self.assertEqual(
            result["players"][0]["total_time_ms"],
            result["players"][1]["total_time_ms"],
        )

    def test_duplicate_outsider_and_stale_answers_are_rejected(self):
        outsider = self.state.record_answer(
            self.challenge_id, 303, 0, "A", True, now=1_010
        )
        self.assertEqual(outsider["reason"], "not_player")

        stale = self.state.record_answer(
            self.challenge_id, 101, 1, "A", True, now=1_010
        )
        self.assertEqual(stale["reason"], "stale_question")

        accepted = self.state.record_answer(
            self.challenge_id, 101, 0, "A", True, now=1_010
        )
        self.assertTrue(accepted["accepted"])
        duplicate = self.state.record_answer(
            self.challenge_id, 101, 0, "B", False, now=1_011
        )
        self.assertIn(duplicate["reason"], {"duplicate", "stale_question"})
        self.assertEqual(
            len([a for a in self.state.get_challenge(self.challenge_id)["answers"]
                 if a["user_id"] == 101 and a["position"] == 0]),
            1,
        )

    def test_question_timeout_records_blank_answer_and_advances_for_both(self):
        self.state.record_answer(
            self.challenge_id, 101, 0, "A", True, now=1_010
        )
        outcome = self.state.advance_expired_question(
            self.challenge_id, now=1_064
        )
        self.assertTrue(outcome["advanced"])
        self.assertEqual(outcome["current_index"], 1)

        battle = self.state.get_challenge(self.challenge_id)
        p2_q1 = next(
            a for a in battle["answers"]
            if a["user_id"] == 202 and a["position"] == 0
        )
        self.assertIsNone(p2_q1["selected_option_key"])
        self.assertEqual(p2_q1["elapsed_ms"], QUESTION_SECONDS * 1000)
        self.assertEqual(battle["current_index"], 1)

    def test_expired_pending_challenge_cannot_be_accepted(self):
        draft_id = self.state.create_draft(101, "आदित्य", -100123, "supergroup", now=5)
        self.state.set_draft_subject(draft_id, 101, "history", now=6)
        old_id = self.state.create_challenge(
            draft_id, 101, [f"old{i}" for i in range(5)], 5, now=7
        )
        outcome = self.state.accept_challenge(
            old_id, 202, "स्नेहा", now=7 + 601
        )
        self.assertFalse(outcome["accepted"])
        self.assertEqual(outcome["reason"], "expired")
        self.assertEqual(self.state.get_challenge(old_id)["status"], "expired")

    def test_state_survives_restart_and_reviews_both_answers(self):
        self._answer_both(0, 1_010, 1_015, first_correct=True)
        self._answer_both(1, 1_016, 1_017)
        self._answer_both(2, 1_018, 1_019)
        self._answer_both(3, 1_020, 1_021)
        self._answer_both(4, 1_022, 1_023)
        reopened = BattleState(self.db_path)
        battle = reopened.get_challenge(self.challenge_id)
        self.assertEqual(battle["status"], "completed")
        review = reopened.answer_review(self.challenge_id, 0)
        self.assertEqual(review["question_id"], "q0")
        self.assertEqual(
            {p["user_id"] for p in review["players"]},
            {101, 202},
        )


    def test_creator_selected_timer_is_shared_and_enforced(self):
        draft_id = self.state.create_draft(
            creator_id=101,
            creator_name="आदित्य",
            chat_id=-100123,
            chat_type="supergroup",
            now=3_000.0,
        )
        self.assertTrue(
            self.state.set_draft_subject(draft_id, 101, "history", now=3_001.0)
        )
        self.assertFalse(
            self.state.set_draft_question_seconds(draft_id, 101, 90, now=3_002.0)
        )
        self.assertTrue(
            self.state.set_draft_question_seconds(draft_id, 101, 30, now=3_002.0)
        )
        challenge_id = self.state.create_challenge(
            draft_id,
            101,
            [f"timer{i}" for i in range(5)],
            5,
            now=3_003.0,
        )

        pending = self.state.get_challenge(challenge_id)
        self.assertEqual(pending["question_seconds"], 30)

        accepted = self.state.accept_challenge(
            challenge_id, 202, "स्नेहा", now=3_004.0
        )
        self.assertTrue(accepted["accepted"])
        active = self.state.get_challenge(challenge_id)
        self.assertEqual(active["question_deadline_at"], 3_034.0)

        first = self.state.record_answer(
            challenge_id, 101, 0, "A", True, now=3_010.0
        )
        second = self.state.record_answer(
            challenge_id, 202, 0, "B", False, now=3_011.0
        )
        self.assertTrue(first["accepted"])
        self.assertTrue(second["accepted"])
        next_question = self.state.get_challenge(challenge_id)
        self.assertEqual(next_question["question_seconds"], 30)
        self.assertEqual(next_question["question_deadline_at"], 3_041.0)

        timeout = self.state.advance_expired_question(challenge_id, now=3_041.0)
        self.assertTrue(timeout["advanced"])
        after_timeout = self.state.get_challenge(challenge_id)
        unanswered = [
            answer for answer in after_timeout["answers"]
            if int(answer["position"]) == 1
        ]
        self.assertEqual(len(unanswered), 2)
        self.assertTrue(all(answer["selected_option_key"] is None for answer in unanswered))
        self.assertTrue(all(answer["elapsed_ms"] == 30_000 for answer in unanswered))


    def test_anonymous_group_draft_is_claimed_once_by_first_real_user(self):
        draft_id = self.state.create_draft(
            creator_id=1087968824,
            creator_name="अनामिक प्रशासक",
            chat_id=-100123,
            chat_type="supergroup",
            now=4_000.0,
            anonymous_creator=True,
        )

        draft = self.state.draft(draft_id)
        self.assertTrue(draft["anonymous_creator"])

        self.assertTrue(
            self.state.claim_anonymous_draft(
                draft_id, 303, "रोहन", now=4_001.0
            )
        )
        self.assertFalse(
            self.state.claim_anonymous_draft(
                draft_id, 404, "नेहा", now=4_002.0
            )
        )

        claimed = self.state.draft(draft_id)
        self.assertEqual(claimed["creator_id"], 303)
        self.assertEqual(claimed["creator_name"], "रोहन")
        self.assertEqual(claimed["anonymous_creator"], 0)
        self.assertTrue(
            self.state.set_draft_subject(draft_id, 303, "history", now=4_003.0)
        )
        self.assertFalse(
            self.state.set_draft_subject(draft_id, 404, "history", now=4_003.0)
        )

    def test_existing_draft_database_migrates_anonymous_flag_without_losing_rows(self):
        import sqlite3

        legacy_path = Path(self.tmp.name) / "legacy.sqlite3"
        con = sqlite3.connect(legacy_path)
        con.execute(
            """CREATE TABLE battle_drafts (
                draft_id TEXT PRIMARY KEY,
                creator_id INTEGER NOT NULL,
                creator_name TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                chat_type TEXT NOT NULL,
                subject_slug TEXT,
                status TEXT NOT NULL DEFAULT 'choose_subject',
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            )"""
        )
        con.execute(
            """INSERT INTO battle_drafts
               (draft_id,creator_id,creator_name,chat_id,chat_type,status,created_at,expires_at)
               VALUES('legacy01',101,'आदित्य',-100123,'supergroup','choose_subject',10,610)"""
        )
        con.commit()
        con.close()

        migrated = BattleState(legacy_path)
        draft = migrated.draft("legacy01")
        self.assertIsNotNone(draft)
        self.assertEqual(draft["question_seconds"], 60)
        self.assertEqual(draft["anonymous_creator"], 0)

if __name__ == "__main__":
    unittest.main(verbosity=2)
