import sqlite3, tempfile, unittest
from pathlib import Path
from telegram_bot.battle import BattleState

class BattleStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db_path=Path(self.tmp.name)/"state.sqlite3"
        self.state=BattleState(self.db_path)
    def tearDown(self): self.tmp.cleanup()

    def _pending(self, now=1000.0, count=5, seconds=60):
        d=self.state.create_draft(101,"आदित्य",-100123,"supergroup",now=now)
        self.assertTrue(self.state.set_draft_subject(d,101,"history",now=now+1))
        self.assertTrue(self.state.set_draft_question_seconds(d,101,seconds,now=now+2))
        return self.state.create_challenge(d,101,[f"q{i}" for i in range(count)],count,now=now+3)
    def _ready(self,now=1000.0,count=5,seconds=60):
        cid=self._pending(now,count,seconds)
        self.state.set_player_ready(cid,101)
        self.assertTrue(self.state.accept_challenge(cid,202,"स्नेहा",now=now+4)["accepted"])
        self.state.set_player_ready(cid,202)
        return cid

    def test_accept_waits_until_challenger_confirmation(self):
        cid=self._pending()
        self.assertEqual(self.state.get_challenge(cid)["status"],"pending")
        self.assertTrue(self.state.accept_challenge(cid,202,"स्नेहा",now=1005)["accepted"])
        self.assertEqual(self.state.get_challenge(cid)["status"],"accepted")
        self.assertEqual(self.state.start_challenge(cid,101,now=1006)["reason"],"not_ready")

    def test_only_challenger_can_confirm_and_both_private_chats_must_be_ready(self):
        cid=self._pending()
        self.state.set_player_ready(cid,101)
        self.state.accept_challenge(cid,202,"स्नेहा",now=1005)
        self.assertEqual(self.state.start_challenge(cid,202)["reason"],"not_creator")
        self.assertEqual(self.state.start_challenge(cid,101)["reason"],"not_ready")
        self.state.set_player_ready(cid,202)
        self.assertTrue(self.state.start_challenge(cid,101,now=1007)["started"])

    def test_player_advances_without_waiting_for_opponent(self):
        cid=self._ready(2000)
        self.state.start_challenge(cid,101,now=2010)
        self.assertTrue(self.state.record_player_answer(cid,101,0,"A",True,now=2020)["accepted"])
        p1,p2=self.state.player(cid,101),self.state.player(cid,202)
        self.assertEqual((p1["current_index"],p2["current_index"]),(1,0))
        self.assertEqual(p1["question_deadline_at"],2080)
        self.assertEqual(p2["question_deadline_at"],2070)
        self.assertEqual(self.state.get_challenge(cid)["status"],"active")

    def test_each_player_gets_full_independent_question_timer(self):
        cid=self._ready(3000,seconds=30)
        self.state.start_challenge(cid,101,now=3010)
        self.state.record_player_answer(cid,101,0,"A",True,now=3015)
        self.state.record_player_answer(cid,202,0,"B",False,now=3030)
        self.assertEqual(self.state.player(cid,101)["question_deadline_at"],3045)
        self.assertEqual(self.state.player(cid,202)["question_deadline_at"],3060)

    def test_timeout_advances_only_the_player_whose_timer_expired(self):
        cid=self._ready(4000)
        self.state.start_challenge(cid,101,now=4010)
        self.state.record_player_answer(cid,101,0,"A",True,now=4020)
        before=self.state.player(cid,101)
        self.assertTrue(self.state.advance_player_timeout(cid,202,now=4070)["advanced"])
        after1,after2=self.state.player(cid,101),self.state.player(cid,202)
        self.assertEqual(after1["question_deadline_at"],before["question_deadline_at"])
        self.assertEqual(after1["current_index"],1)
        self.assertEqual(after2["current_index"],1)
        self.assertEqual(after2["question_deadline_at"],4130)

    def test_each_player_has_separate_private_message(self):
        cid=self._ready(5000)
        self.state.start_challenge(cid,101,now=5010)
        self.state.set_player_message_id(cid,101,111)
        self.state.set_player_message_id(cid,202,222)
        self.assertEqual(self.state.player(cid,101)["message_id"],111)
        self.assertEqual(self.state.player(cid,202)["message_id"],222)

    def test_answer_review_returns_only_own_answers(self):
        cid=self._ready(6000)
        self.state.start_challenge(cid,101,now=6010)
        for pos in range(5): self.state.record_player_answer(cid,101,pos,"A",pos==0,now=6011+pos*2)
        review=self.state.answer_review_for_player(cid,101,0)
        self.assertEqual(review["player"]["selected_option_key"],"A")
        self.assertNotIn("players",review)
        self.assertIsNone(self.state.answer_review_for_player(cid,202,0))
        self.assertEqual(self.state.get_challenge(cid)["status"],"active")

    def test_match_finishes_only_after_both_players_finish(self):
        cid=self._ready(7000)
        self.state.start_challenge(cid,101,now=7010)
        for pos in range(5): self.state.record_player_answer(cid,101,pos,"A",True,now=7011+pos)
        self.assertEqual(self.state.get_challenge(cid)["status"],"active")
        self.assertEqual(self.state.player(cid,101)["status"],"finished")
        self.assertEqual(self.state.player(cid,202)["status"],"active")
        for pos in range(5): self.state.record_player_answer(cid,202,pos,"B",False,now=7020+pos)
        self.assertEqual(self.state.result(cid)["winner_id"],101)

    def test_second_accept_and_self_accept_rejected(self):
        cid=self._pending(8000)
        self.assertEqual(self.state.accept_challenge(cid,101,"आदित्य",now=8005)["reason"],"self")
        self.assertTrue(self.state.accept_challenge(cid,202,"स्नेहा",now=8006)["accepted"])
        self.assertEqual(self.state.accept_challenge(cid,303,"रोहन",now=8007)["reason"],"accepted")

    def test_pending_and_accepted_expiry(self):
        cid=self._pending(9000)
        self.assertTrue(self.state.expire_pending_challenge(cid,now=9603))
        cid2=self._pending(10000)
        self.state.accept_challenge(cid2,202,"स्नेहा",now=10004)
        self.assertFalse(self.state.expire_pending_challenge(cid2,now=10500))
        self.assertTrue(self.state.expire_pending_challenge(cid2,now=10605))

    def test_anonymous_draft_is_claimed_by_only_one_real_user(self):
        d=self.state.create_draft(1087968824,"Anonymous",-100123,"supergroup",now=11000,anonymous_creator=True)
        self.assertTrue(self.state.claim_anonymous_draft(d,303,"रोहन",now=11001))
        self.assertFalse(self.state.claim_anonymous_draft(d,404,"नेहा",now=11002))
        self.assertEqual(self.state.draft(d)["creator_id"],303)

    def test_existing_players_table_migrates_without_dropping_rows(self):
        path=Path(self.tmp.name)/"legacy.sqlite3"
        con=sqlite3.connect(path)
        con.executescript("""
        CREATE TABLE battle_drafts(draft_id TEXT PRIMARY KEY,creator_id INTEGER NOT NULL,creator_name TEXT NOT NULL,chat_id INTEGER NOT NULL,chat_type TEXT NOT NULL,subject_slug TEXT,status TEXT NOT NULL DEFAULT 'choose_subject',created_at REAL NOT NULL,expires_at REAL NOT NULL);
        CREATE TABLE battle_challenges(challenge_id TEXT PRIMARY KEY,chat_id INTEGER NOT NULL,chat_type TEXT NOT NULL,message_id INTEGER,creator_id INTEGER NOT NULL,creator_name TEXT NOT NULL,opponent_id INTEGER,opponent_name TEXT,subject_slug TEXT,question_ids_json TEXT NOT NULL,question_count INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',created_at REAL NOT NULL,accepted_at REAL,started_at REAL,current_index INTEGER NOT NULL DEFAULT 0,question_started_at REAL,question_deadline_at REAL,question_seconds INTEGER NOT NULL DEFAULT 60,finished_at REAL,winner_id INTEGER,winner_reason TEXT);
        CREATE TABLE battle_players(challenge_id TEXT NOT NULL,user_id INTEGER NOT NULL,display_name TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'active',correct_count INTEGER NOT NULL DEFAULT 0,total_time_ms INTEGER NOT NULL DEFAULT 0,finished_at REAL,PRIMARY KEY(challenge_id,user_id));
        CREATE TABLE battle_answers(challenge_id TEXT NOT NULL,user_id INTEGER NOT NULL,position INTEGER NOT NULL,question_id TEXT NOT NULL,selected_option_key TEXT,is_correct INTEGER,answered_at REAL,elapsed_ms INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(challenge_id,user_id,position));
        INSERT INTO battle_players(challenge_id,user_id,display_name,status) VALUES('legacy',101,'आदित्य','active');
        """)
        con.commit();con.close()
        p=BattleState(path).player("legacy",101)
        self.assertEqual(p["current_index"],0)
        self.assertEqual(p["private_ready"],0)

    def test_selected_time_is_per_question_for_both_but_deadlines_are_private(self):
        cid=self._ready(12000,seconds=30)
        self.state.start_challenge(cid,101,now=12010)
        self.state.record_player_answer(cid,101,0,"A",True,now=12015)
        self.assertEqual(self.state.player(cid,101)["question_deadline_at"],12045)
        self.assertEqual(self.state.player(cid,202)["question_deadline_at"],12040)

if __name__=="__main__":
    unittest.main(verbosity=2)
