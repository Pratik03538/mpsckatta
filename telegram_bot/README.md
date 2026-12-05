# MPSC Katta Telegram Bot

Telegram quiz bot for the normalized mpsc_student_ready_22965.db database.

## Features
- Subject selection for all eight subjects, or a mixed quiz from all subjects.
- 5, 10, 20 or 30-question quizzes.
- Full question text and A/B/C/D options in the message; four answer buttons.
- Immediate answer feedback with the saved correct option and optional explanation.
- Per-user progress, accuracy and completed-quiz count.
- Active quiz sessions persist locally across bot restarts.
- Question-bank connection is read-only; source/final question data is never modified.
- Private-chat-only operation; personal scores are not exposed in groups.
- Exact duplicate question stems are not repeated within one quiz.

## Telegram token
1. Open Telegram and message @BotFather.
2. Use /newbot, follow the instructions and copy the token.
3. Copy telegram_bot/.env.example to telegram_bot/.env.
4. Set MPSC_TELEGRAM_BOT_TOKEN in telegram_bot/.env.
5. Never commit .env or send the token in chat.

## Database
The bot expects database/normalized/mpsc_student_ready_22965.db.
Set MPSC_DB_PATH in telegram_bot/.env if the file is elsewhere.
At startup, it checks SQLite integrity, foreign keys, required tables/views, and the exact count of 22,965 student-ready questions.

## Install and run (PyCharm / Windows PowerShell)
From the repository root:
~~~powershell
python -m pip install -r telegram_bot\requirements.txt
python telegram_bot\bot.py
~~~
Or run telegram_bot/run_bot.ps1.

## Commands
- /start — welcome and menu
- /subjects — browse subject counts
- /quiz — start a quiz
- /score — personal accuracy and totals
- /cancel — cancel the active quiz
- /help — usage and privacy details

## State and privacy
Question content is opened read-only. Personal bot progress is stored separately in telegram_bot/data/bot_state.sqlite3. That local state stores Telegram user ID, username, first name, selected answers and score. It is excluded from Git. Back up or delete that file locally to manage bot state. The bot only accepts private chats.

## Content limitation
Structural integrity and correct-option linkage passed the database checks. This does not independently certify factual answer correctness against official MPSC final answer keys.
