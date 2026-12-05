import sqlite3
import tempfile
import unittest
from pathlib import Path

from telegram_bot.battle import BattleState


class BattleStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "state.sqlite3"
        self.state = BattleState(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def _pending(self, now=1000.0, count=5, seconds=60, creator_ephemeral=0):
        draft = self.state.create_draft(101, "आदित्य", -100123, "supergroup", now=now)
        self.assertTrue(self.state.set_draft_subject(draft, 101, "history", now=now + 1))
        self.assertTrue(self.state.set_draft_question_seconds(draft, 101, seconds, now=now + 2))
        if creator_ephemeral:
            self.assertTrue(self.state.set_draft_ephemeral_id(draft, 101, creator_ephemeral))
        return self.state.create_challenge(
            draft, 101, [f"q{i}" for i in range(count)], count, now=now + 3
        )

    def _accepted(self, now=1000.0, count=5, seconds=60):
        challenge = self._pending(now=now, count=count, seconds=seconds)
        accepted = self.state.accept_challenge(challenge, 202, "स्नेहा", now=now + 4)
        self.assertTrue(accepted["accepted"])
        self.assertEqual(self.state.get_challenge(challenge)["status"], "accepted")
        return challenge

    def _start(self, challenge, now=1010.0):
        started = self.state.start_challenge(challenge, 101, now=now)
        self.assertTrue(started["started"])
        return started

    def test_accept_waits_for_challenger_confirmation_in_same_group(self):
        challenge = self._pending()
        accepted = self.state.accept_challenge(challenge, 202, "स्नेहा", now=1005)
        self.assertTrue(accepted["accepted"])
        self.assertEqual(self.state.get_challenge(challenge)["status"], "accepted")

        # Opponent cannot start. No private /start or readiness gate is involved.
        opponent_start = self.state.start_challenge(challenge, 202, now=1006)
        self.assertEqual(opponent_start["reason"], "not_creator")
        self.assertEqual(self.state.get_challenge(challenge)["status"], "accepted")

        creator_start = self.state.start_challenge(challenge, 101, now=1007)
        self.assertTrue(creator_start["started"])
        self.assertEqual(self.state.get_challenge(challenge)["status"], "active")

    def test_challenger_selector_ephemeral_id_is_carried_into_group_challenge_feed(self):
        challenge = self._pending(creator_ephemeral=812)
        player = self.state.player(challenge, 101)
        self.assertEqual(player["ephemeral_message_id"], 812)
        self.assertIsNone(player["screen_nonce"])  # A nonce is issued when the match is confirmed and starts.

    def test_each_player_gets_an_independent_nonce_on_start(self):
        challenge = self._accepted()
        self._start(challenge)
        p1, p2 = self.state.player(challenge, 101), self.state.player(challenge, 202)
        self.assertTrue(p1["screen_nonce"])
        self.assertTrue(p2["screen_nonce"])
        self.assertNotEqual(p1["screen_nonce"], p2["screen_nonce"])

    def test_player_advances_without_waiting_for_opponent(self):
        challenge = self._accepted(now=2000)
        self._start(challenge, now=2010)
        before_p2 = self.state.player(challenge, 202)

        outcome = self.state.record_player_answer(challenge, 101, 0, "A", True, now=2020)
        self.assertTrue(outcome["accepted"])
        p1, p2 = self.state.player(challenge, 101), self.state.player(challenge, 202)

        self.assertEqual((p1["current_index"], p2["current_index"]), (1, 0))
        self.assertEqual(p1["question_deadline_at"], 2080)
        self.assertEqual(p2["question_deadline_at"], 2070)
        self.assertEqual(p2["question_deadline_at"], before_p2["question_deadline_at"])
        self.assertEqual(self.state.get_challenge(challenge)["status"], "active")
        self.assertNotEqual(p1["screen_nonce"], p2["screen_nonce"])

    def test_each_player_gets_full_independent_question_timer(self):
        challenge = self._accepted(now=3000, seconds=30)
        self._start(challenge, now=3010)
        self.state.record_player_answer(challenge, 101, 0, "A", True, now=3015)
        self.state.record_player_answer(challenge, 202, 0, "B", False, now=3030)
        self.assertEqual(self.state.player(challenge, 101)["question_deadline_at"], 3045)
        self.assertEqual(self.state.player(challenge, 202)["question_deadline_at"], 3060)

    def test_timeout_advances_only_the_player_whose_timer_expired(self):
        challenge = self._accepted(now=4000)
        self._start(challenge, now=4010)
        self.state.record_player_answer(challenge, 101, 0, "A", True, now=4020)
        before1 = self.state.player(challenge, 101)
        before2 = self.state.player(challenge, 202)

        result = self.state.advance_player_timeout(challenge, 202, now=4070)
        self.assertTrue(result["advanced"])
        after1 = self.state.player(challenge, 101)
        after2 = self.state.player(challenge, 202)

        self.assertEqual(after1["current_index"], 1)
        self.assertEqual(after1["question_deadline_at"], before1["question_deadline_at"])
        self.assertEqual(after2["current_index"], 1)
        self.assertEqual(after2["question_deadline_at"], 4130)
        self.assertNotEqual(after2["screen_nonce"], before2["screen_nonce"])
        self.assertEqual(after1["screen_nonce"], before1["screen_nonce"])

    def test_each_player_has_a_separate_group_ephemeral_message_id(self):
        challenge = self._accepted(now=5000)
        self._start(challenge, now=5010)
        self.assertTrue(self.state.set_player_message_id(challenge, 101, 111))
        self.assertTrue(self.state.set_player_message_id(challenge, 202, 222))
        self.assertEqual(self.state.player(challenge, 101)["ephemeral_message_id"], 111)
        self.assertEqual(self.state.player(challenge, 202)["ephemeral_message_id"], 222)

    def test_reviews_only_return_the_requesting_finished_players_answer(self):
        challenge = self._accepted(now=6000)
        self._start(challenge, now=6010)
        for position in range(5):
            self.state.record_player_answer(
                challenge, 101, position, "A", position == 0, now=6011 + position * 2
            )
        review = self.state.answer_review_for_player(challenge, 101, 0)
        self.assertEqual(review["player"]["selected_option_key"], "A")
        self.assertNotIn("players", review)
        self.assertIsNone(self.state.answer_review_for_player(challenge, 202, 0))
        self.assertEqual(self.state.get_challenge(challenge)["status"], "active")

    def test_match_finishes_only_after_both_players_finish(self):
        challenge = self._accepted(now=7000)
        self._start(challenge, now=7010)
        for position in range(5):
            self.state.record_player_answer(challenge, 101, position, "A", True, now=7011 + position)
        self.assertEqual(self.state.get_challenge(challenge)["status"], "active")
        self.assertEqual(self.state.player(challenge, 101)["status"], "finished")
        self.assertEqual(self.state.player(challenge, 202)["status"], "active")

        for position in range(5):
            self.state.record_player_answer(challenge, 202, position, "B", False, now=7020 + position)
        self.assertEqual(self.state.result(challenge)["winner_id"], 101)

    def test_second_accept_and_self_accept_are_rejected(self):
        challenge = self._pending(now=8000)
        self.assertEqual(self.state.accept_challenge(challenge, 101, "आदित्य", now=8005)["reason"], "self")
        self.assertTrue(self.state.accept_challenge(challenge, 202, "स्नेहा", now=8006)["accepted"])
        self.assertEqual(self.state.accept_challenge(challenge, 303, "रोहन", now=8007)["reason"], "accepted")

    def test_pending_and_accepted_challenges_expire(self):
        pending = self._pending(now=9000)
        self.assertTrue(self.state.expire_pending_challenge(pending, now=9603))
        accepted = self._pending(now=10000)
        self.state.accept_challenge(accepted, 202, "स्नेहा", now=10004)
        self.assertFalse(self.state.expire_pending_challenge(accepted, now=10500))
        self.assertTrue(self.state.expire_pending_challenge(accepted, now=10605))

    def test_anonymous_draft_is_claimed_by_only_one_real_user(self):
        draft = self.state.create_draft(
            1087968824, "Anonymous", -100123, "supergroup", now=11000, anonymous_creator=True
        )
        self.assertTrue(self.state.claim_anonymous_draft(draft, 303, "रोहन", now=11001))
        self.assertFalse(self.state.claim_anonymous_draft(draft, 404, "नेहा", now=11002))
        self.assertEqual(self.state.draft(draft)["creator_id"], 303)

    def test_existing_players_table_migrates_without_dropping_rows(self):
        path = Path(self.tmp.name) / "legacy.sqlite3"
        con = sqlite3.connect(path)
        con.executescript("""
        CREATE TABLE battle_drafts(
            draft_id TEXT PRIMARY KEY,creator_id INTEGER NOT NULL,creator_name TEXT NOT NULL,
            chat_id INTEGER NOT NULL,chat_type TEXT NOT NULL,subject_slug TEXT,
            status TEXT NOT NULL DEFAULT 'choose_subject',created_at REAL NOT NULL,expires_at REAL NOT NULL
        );
        CREATE TABLE battle_challenges(
            challenge_id TEXT PRIMARY KEY,chat_id INTEGER NOT NULL,chat_type TEXT NOT NULL,message_id INTEGER,
            creator_id INTEGER NOT NULL,creator_name TEXT NOT NULL,opponent_id INTEGER,opponent_name TEXT,
            subject_slug TEXT,question_ids_json TEXT NOT NULL,question_count INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',
            created_at REAL NOT NULL,accepted_at REAL,started_at REAL,current_index INTEGER NOT NULL DEFAULT 0,
            question_started_at REAL,question_deadline_at REAL,question_seconds INTEGER NOT NULL DEFAULT 60,
            finished_at REAL,winner_id INTEGER,winner_reason TEXT
        );
        CREATE TABLE battle_players(
            challenge_id TEXT NOT NULL,user_id INTEGER NOT NULL,display_name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',correct_count INTEGER NOT NULL DEFAULT 0,
            total_time_ms INTEGER NOT NULL DEFAULT 0,finished_at REAL,PRIMARY KEY(challenge_id,user_id)
        );
        CREATE TABLE battle_answers(
            challenge_id TEXT NOT NULL,user_id INTEGER NOT NULL,position INTEGER NOT NULL,question_id TEXT NOT NULL,
            selected_option_key TEXT,is_correct INTEGER,answered_at REAL,elapsed_ms INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(challenge_id,user_id,position)
        );
        INSERT INTO battle_players(challenge_id,user_id,display_name,status)
        VALUES('legacy',101,'आदित्य','active');
        """)
        con.commit()
        con.close()
        player = BattleState(path).player("legacy", 101)
        self.assertEqual(player["current_index"], 0)
        self.assertEqual(player["private_ready"], 0)
        self.assertIsNone(player["ephemeral_message_id"])
        self.assertIsNone(player["screen_nonce"])

    def test_active_challenges_returns_full_records_for_restart_recovery(self):
        active = self._accepted(now=14000)
        self._start(active, now=14010)
        pending = self._pending(now=15000)
        self.assertEqual(self.state.get_challenge(pending)["status"], "pending")

        active_rows = self.state.active_challenges()
        self.assertEqual(len(active_rows), 1)
        self.assertEqual(active_rows[0]["challenge_id"], active)
        self.assertEqual(active_rows[0]["status"], "active")
        self.assertEqual({p["user_id"] for p in active_rows[0]["players"]}, {101, 202})
        self.assertNotIn(pending, [row["challenge_id"] for row in active_rows])

    def test_restart_preserves_each_players_group_feed_progress_timer_and_nonce(self):
        challenge = self._accepted(now=13000, seconds=45)
        self._start(challenge, now=13010)
        self.state.set_player_message_id(challenge, 101, 7101)
        self.state.set_player_message_id(challenge, 202, 7202)
        self.state.record_player_answer(challenge, 101, 0, "A", True, now=13020)

        before1 = self.state.player(challenge, 101)
        before2 = self.state.player(challenge, 202)
        reopened = BattleState(self.db_path)
        after1 = reopened.player(challenge, 101)
        after2 = reopened.player(challenge, 202)

        self.assertEqual(after1["current_index"], 1)
        self.assertEqual(after2["current_index"], 0)
        self.assertEqual(after1["question_deadline_at"], before1["question_deadline_at"])
        self.assertEqual(after2["question_deadline_at"], before2["question_deadline_at"])
        self.assertEqual(after1["ephemeral_message_id"], 7101)
        self.assertEqual(after2["ephemeral_message_id"], 7202)
        self.assertEqual(after1["screen_nonce"], before1["screen_nonce"])
        self.assertEqual(after2["screen_nonce"], before2["screen_nonce"])

    def test_score_tiebreak_uses_total_answer_time_when_scores_are_equal(self):
        challenge = self._accepted(now=12000)
        self._start(challenge, now=12010)
        for position in range(5):
            self.state.record_player_answer(challenge, 101, position, "A", position == 0, now=12011 + position)
        for position in range(5):
            self.state.record_player_answer(challenge, 202, position, "B", position == 0, now=12012 + position)
        final = self.state.result(challenge)
        self.assertEqual(final["winner_reason"], "time")
        self.assertEqual(final["winner_id"], 101)


if __name__ == "__main__":
    unittest.main(verbosity=2)
