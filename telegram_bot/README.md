# MPSC Katta Telegram Bot

Telegram quiz bot for the normalized mpsc_student_ready_22965.db database.

## Test experience
- Select one of the eight subjects or take a mixed-subject test.
- Choose 5, 10, 20 or 30 questions.
- The entire test receives one minute per question: 5 questions = 5 minutes, 10 = 10 minutes, 20 = 20 minutes and 30 = 30 minutes. There is no separate per-question timer.
- A single clean test card shows the subject, current question, answered progress bar, remaining time and four answer choices.
- Answers are saved immediately and the next question opens automatically; the final answer submits the test.
- No correct/incorrect feedback or explanation is shown between questions; all answer checking is deferred until the test is submitted.
- A duplicate, stale/out-of-order tap or an answer after the server deadline is rejected.
- The result screen shows the total question count and final score. **View Answers** opens a paginated review showing your answer, whether it was correct, the correct option and any available explanation.
- Submit early with a confirmation step, or let the server deadline auto-submit the test. Unanswered items are shown as unanswered in the review.
- The last answer submits the test automatically.
- The result shows correct, incorrect, unanswered, accuracy, overall score and time used.
- An active test resumes after a bot restart with its saved question, answers and original deadline.
- The question-bank database is read-only; student state is stored separately in SQLite.
- Private-chat-only operation; personal scores are not exposed in groups.
- Exact duplicate question stems are not repeated within one test.

## Telegram token
1. Open Telegram and message @BotFather.
2. Use /newbot, follow the instructions and copy the token.
3. Copy telegram_bot/.env.example to telegram_bot/.env.
4. Set MPSC_TELEGRAM_BOT_TOKEN in telegram_bot/.env.
5. Never commit .env or send the token in chat. If a token is exposed, revoke it with BotFather and replace it locally.

## Database
The bot expects database/normalized/mpsc_student_ready_22965.db.
Set MPSC_DB_PATH in telegram_bot/.env if the file is elsewhere.
At startup, it checks SQLite integrity, foreign keys, required tables/views, and the exact count of 22,965 student-ready questions.

## Install, test and run (PyCharm / Windows PowerShell)
From the repository root:

~~~powershell
python -m pip install -r telegram_bot\requirements.txt
python -m unittest discover -s tests -p "test_telegram_bot_state.py" -v
python telegram_bot\bot.py
~~~

Or run telegram_bot/run_bot.ps1 after installing requirements.

## Commands
- /start — Main menu and resume control for an active test
- /subjects — Browse subjects
- /quiz — Start a timed test
- /score — Personal accuracy and totals
- /cancel — Cancel the active test
- /help — Usage and privacy details

## Timer and screen updates
The test deadline is stored as a server-side Unix timestamp in the state database. The phone's clock is never authoritative. The total countdown is shown on the Telegram test card and the same message is edited every second for a live MM:SS display. The server-side deadline remains authoritative, so delayed Telegram edits never extend the test. Question changes do not reset the countdown. The answer handler independently checks the deadline, so late taps are rejected even if the visible card has not refreshed yet.

The Telegram card is refreshed once per second throughout the test. This uses one edit per second on the same message; answers and deadline validation continue to use the saved server-side deadline.

## State and privacy
Question content is opened read-only. Personal bot progress is stored separately in telegram_bot/data/bot_state.sqlite3. It stores Telegram user ID, username, first name, selected options, timing and results. It is excluded from Git. Back up this local file to preserve student progress.

Existing state databases are migrated in place when the bot starts: new timing and screen-state columns are added without deleting previous users, answers or progress. Do not delete telegram_bot/data/bot_state.sqlite3 when updating the bot.

The bot only accepts private chats.

## Content limitation
Structural integrity and correct-option linkage passed the database checks. This does not independently certify factual answer correctness against official MPSC final answer keys.
