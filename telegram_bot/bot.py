from __future__ import annotations

import asyncio
import html
import logging
import math
import os
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

from storage import BankError, BotState, QuestionBank, quiz_duration_seconds

BOT_DIR = Path(__file__).resolve().parent
ROOT = BOT_DIR.parent
load_dotenv(BOT_DIR / ".env")
load_dotenv(ROOT / ".env", override=False)

TOKEN = os.getenv("MPSC_TELEGRAM_BOT_TOKEN", "").strip()
DB_PATH = Path(os.getenv("MPSC_DB_PATH", str(ROOT / "database" / "normalized" / "mpsc_student_ready_22965.db"))).expanduser()
STATE_PATH = Path(os.getenv("MPSC_BOT_STATE_DB", str(BOT_DIR / "data" / "bot_state.sqlite3"))).expanduser()
LOG_LEVEL = os.getenv("MPSC_BOT_LOG_LEVEL", "INFO").upper()
# Keep the Telegram quiz card countdown visibly live; the server deadline remains authoritative.
TIMER_REFRESH_SECONDS = 1

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("mpsc-telegram-bot")

bank: QuestionBank | None = None
state: BotState | None = None


def esc(value: object) -> str:
    return html.escape(str(value or ""), quote=False)


def short(value: str, limit: int = 48) -> str:
    value = " ".join((value or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def private_only(update: Update) -> bool:
    chat = update.effective_chat
    return bool(chat and chat.type == ChatType.PRIVATE)


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    minutes, remainder = divmod(seconds, 60)
    return f"{minutes:02d}:{remainder:02d}"


def progress_bar(done: int, total: int, width: int = 12) -> str:
    if total <= 0:
        return "░" * width
    filled = max(0, min(width, round(width * done / total)))
    return "▓" * filled + "░" * (width - filled)


def subject_title(slug: str | None) -> str:
    if not slug or not bank:
        return "All Subjects"
    item = next((s for s in bank.subjects() if s["slug"] == slug), None)
    return (item["name_mr"] or item["name_en"]) if item else slug.replace("-", " ").title()


def private_notice_text() -> str:
    return "🔒 Please open this bot in a private chat to take tests and view your personal progress."


async def send_private_notice(update: Update) -> None:
    if update.effective_message:
        await update.effective_message.reply_text(private_notice_text())


def main_menu(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("📚 Subjects", callback_data="menu:subjects"),
            InlineKeyboardButton("📝 Start Test", callback_data="menu:quiz"),
        ],
        [
            InlineKeyboardButton("📊 My Progress", callback_data="menu:score"),
            InlineKeyboardButton("ℹ️ Help", callback_data="menu:help"),
        ],
    ]
    active = state.active_session(user_id) if state else None
    if active:
        rows.insert(1, [InlineKeyboardButton("▶ Resume Test", callback_data=f"resume:{active['session_id']}")])
    return InlineKeyboardMarkup(rows)


def subject_keyboard(for_quiz: bool) -> InlineKeyboardMarkup:
    assert bank is not None
    rows = [[InlineKeyboardButton("🎲 All Subjects", callback_data="sub:all")]] if for_quiz else []
    for item in bank.subjects():
        label = f"{item['name_mr']} · {item['count']:,}"
        action = "sub" if for_quiz else "browse"
        rows.append([InlineKeyboardButton(label[:60], callback_data=f"{action}:{item['slug']}")])
    rows.append([InlineKeyboardButton("⬅️ Main Menu", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


def length_keyboard(slug: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("5 Questions", callback_data=f"len:{slug}:5"),
            InlineKeyboardButton("10 Questions", callback_data=f"len:{slug}:10"),
        ],
        [
            InlineKeyboardButton("20 Questions", callback_data=f"len:{slug}:20"),
            InlineKeyboardButton("30 Questions", callback_data=f"len:{slug}:30"),
        ],
        [InlineKeyboardButton("⬅️ Subjects", callback_data="menu:quiz")],
    ])


def question_keyboard(session_id: str, position: int, answered: bool = False) -> InlineKeyboardMarkup:
    if answered:
        rows = [[InlineKeyboardButton("➡️ Continue", callback_data=f"next:{session_id}")]]
    else:
        rows = [
            [
                InlineKeyboardButton("🅰 A", callback_data=f"ans:{session_id}:{position}:A"),
                InlineKeyboardButton("🅱 B", callback_data=f"ans:{session_id}:{position}:B"),
            ],
            [
                InlineKeyboardButton("🅲 C", callback_data=f"ans:{session_id}:{position}:C"),
                InlineKeyboardButton("🅳 D", callback_data=f"ans:{session_id}:{position}:D"),
            ],
        ]
    rows.append([InlineKeyboardButton("📤 Submit Test", callback_data=f"submitask:{session_id}")])
    return InlineKeyboardMarkup(rows)


def submit_confirmation_keyboard(session_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Yes, Submit Test", callback_data=f"submityes:{session_id}")],
        [InlineKeyboardButton("↩️ Continue Test", callback_data=f"submitkeep:{session_id}")],
    ])


def option_lines(row: dict[str, Any]) -> str:
    return "\n".join(
        f"<b>{key}.</b> {esc(short(str(row.get(f'option_{key.lower()}') or '—'), 260))}"
        for key in "ABCD"
    )


def answer_text(row: dict[str, Any], selected: str) -> str:
    correct = str(row.get("correct_option_key") or "")
    is_correct = selected == correct
    status = "✅ Correct answer!" if is_correct else "❌ Incorrect answer"
    explanation = row.get("explanation_mr") or row.get("explanation_en") or ""
    text = (
        f"{status}\n"
        f"Your answer: <b>{esc(selected)}</b>\n"
        f"Correct answer: <b>{esc(correct)}</b> — {esc(short(str(row.get('correct_answer_text') or ''), 420))}"
    )
    if explanation:
        text += f"\n\n<b>Explanation</b>\n{esc(short(str(explanation), 650))}"
    return text


def render_quiz_screen(session_id: str, user_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    assert bank and state
    session = state.session(session_id, user_id)
    if not session or session["status"] != "active":
        return None
    if session.get("screen_mode") == "confirm":
        return (
            render_submit_confirmation(session_id, user_id),
            submit_confirmation_keyboard(session_id),
        )
    position = int(session["current_index"])
    sq = state.session_question(session_id, position)
    if not sq:
        raise BankError("Current quiz item is missing")
    row = bank.question(sq["question_id"])
    if not row:
        raise BankError("Question is missing from the question bank")

    metrics = state.session_metrics(session_id)
    total = metrics["total"]
    remaining = max(0, math.ceil(float(session["deadline_at"] or time.time()) - time.time()))
    progress = progress_bar(metrics["attempted"], total)
    subject = row.get("subject_name_mr") or row.get("subject_name_en") or "MPSC"
    timer_label = f"⏳ <b>{format_duration(remaining)}</b> remaining"
    if remaining <= 60:
        timer_label = f"⚠️ <b>{format_duration(remaining)}</b> remaining"
    if remaining <= 10:
        timer_label = f"🚨 <b>{format_duration(remaining)}</b> — final seconds"

    lines = [
        "╭━━━ <b>MPSC KATTA · TIMED TEST</b> ━━━╮",
        f"📚 <b>{esc(subject)}</b>",
        f"🧩 <b>Question {position + 1} of {total}</b>     ✅ {metrics['attempted']} answered",
        f"<code>{progress}</code>  <b>{round(100 * metrics['attempted'] / total) if total else 0}%</b>",
        f"⏱ Total test time: <b>{format_duration(int(session['duration_seconds']))}</b>",
        timer_label,
        "━━━━━━━━━━━━━━━━━━━━",
        esc(short(str(row.get("question_text_mr") or row.get("question_text_en") or "Question unavailable"), 1050)),
        "",
        option_lines(row),
        "",
    ]
    selected = sq.get("selected_option_key")
    if selected is not None:
        lines.append("<i>Your response is saved. Moving to the next question…</i>")
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📤 Submit Test", callback_data=f"submitask:{session_id}")]
        ])
    else:
        lines.append("<i>Select one option below. Your answer is saved immediately.</i>")
        keyboard = question_keyboard(session_id, position, answered=False)

    return "\n".join(lines), keyboard


def render_submit_confirmation(session_id: str, user_id: int) -> str:
    assert state
    metrics = state.session_metrics(session_id)
    return (
        "📤 <b>Submit this test?</b>\n\n"
        f"✅ Answered: <b>{metrics['attempted']} / {metrics['total']}</b>\n"
        f"⬜ Unanswered: <b>{metrics['unanswered']}</b>\n\n"
        "Unanswered questions will remain blank. Once submitted, this test cannot be continued."
    )


def render_result(summary: dict[str, Any]) -> str:
    reason = {
        "manual": "Submitted by you",
        "time_expired": "Time is over · Auto-submitted",
        "all_answered": "All questions answered",
    }.get(summary.get("finish_reason"), "Test submitted")
    title = "⏰ <b>Time is over!</b>" if summary.get("finish_reason") == "time_expired" else "🏁 <b>Test submitted</b>"
    return (
        f"{title}\n"
        f"<i>{reason}</i>\n\n"
        "╭━━━ <b>YOUR RESULT</b> ━━━╮\n"
        f"🧮 Total questions: <b>{summary['total']}</b>\n"
        f"🏆 Final score: <b>{summary['correct']} / {summary['total']}</b>\n"
        f"✅ Correct: <b>{summary['correct']}</b>\n"
        f"❌ Incorrect: <b>{summary['incorrect']}</b>\n"
        f"⬜ Unanswered: <b>{summary['unanswered']}</b>\n"
        f"🎯 Accuracy: <b>{summary['accuracy']:.1f}%</b>\n"
        f"📈 Overall score: <b>{summary['percentage']:.1f}%</b>\n"
        f"⏱ Time used: <b>{format_duration(summary['elapsed_seconds'])}</b>\n"
        "╰━━━━━━━━━━━━━━━━━━━━╯\n\n"
        "Your result and progress have been saved."
    )




def result_keyboard(session_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📖 View Answers", callback_data=f"review:{session_id}:0")],
        [InlineKeyboardButton("🏠 Main Menu", callback_data="menu:home")],
    ])


def review_keyboard(session_id: str, position: int, total: int) -> InlineKeyboardMarkup:
    navigation = []
    if position > 0:
        navigation.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"review:{session_id}:{position - 1}"))
    if position + 1 < total:
        navigation.append(InlineKeyboardButton("Next ➡️", callback_data=f"review:{session_id}:{position + 1}"))
    rows = [navigation] if navigation else []
    rows.append([InlineKeyboardButton("↩️ Back to Result", callback_data=f"result:{session_id}")])
    return InlineKeyboardMarkup(rows)


def render_review_screen(session_id: str, user_id: int, position: int) -> tuple[str, InlineKeyboardMarkup]:
    """Render one persisted question's selected answer and the correct answer."""
    assert bank and state
    session = state.session(session_id, user_id)
    if not session or session["status"] != "completed":
        raise BankError("This test review is not available")
    total = int(session["question_count"])
    if position < 0 or position >= total:
        raise ValueError("Review question is out of range")
    item = state.session_question(session_id, position)
    if not item:
        raise BankError("Saved question review is missing")
    row = bank.question(item["question_id"])
    if not row:
        raise BankError("Question is missing from the question bank")

    selected = item.get("selected_option_key")
    correct = str(row.get("correct_option_key") or "").upper()
    if selected is None:
        status = "⚪ <b>NOT ANSWERED</b>"
        your_answer = "Not answered"
    elif (bool(item.get("is_correct")) if item.get("is_correct") is not None else str(selected).upper() == correct):
        status = "✅ <b>YOUR ANSWER IS CORRECT</b>"
        your_answer = f"{esc(selected)}. {esc(row.get(f'option_{str(selected).lower()}') or '')}"
    else:
        status = "❌ <b>YOUR ANSWER IS INCORRECT</b>"
        your_answer = f"{esc(selected)}. {esc(row.get(f'option_{str(selected).lower()}') or '')}"

    option_rows = []
    for key in "ABCD":
        marker = "✅" if key == correct else ("❌" if key == str(selected).upper() else "▫️")
        option_rows.append(
            f"{marker} <b>{key}.</b> {esc(short(str(row.get(f'option_{key.lower()}') or '—'), 230))}"
        )
    correct_text = row.get(f"option_{correct.lower()}") if correct in "ABCD" else row.get("correct_answer_text")
    explanation = row.get("explanation_mr") or row.get("explanation_en") or ""
    lines = [
        "╭━━━ <b>ANSWER REVIEW</b> ━━━╮",
        f"🧩 <b>Question {position + 1} of {total}</b>",
        status,
        "━━━━━━━━━━━━━━━━━━━━",
        esc(short(str(row.get("question_text_mr") or row.get("question_text_en") or "Question unavailable"), 1050)),
        "",
        *option_rows,
        "",
        f"<b>Your answer:</b> {your_answer}",
        f"<b>Correct answer:</b> {esc(correct)}. {esc(short(str(correct_text or ''), 320))}",
    ]
    if explanation:
        lines.extend(["", "<b>Explanation</b>", esc(short(str(explanation), 500))])
    lines.extend(["", f"<i>Review {position + 1} / {total} · Use Previous / Next to browse</i>"])
    return "\n".join(lines), review_keyboard(session_id, position, total)

def cancel_timer(application: Application, session_id: str) -> None:
    tasks = application.bot_data.setdefault("quiz_timer_tasks", {})
    task = tasks.pop(session_id, None)
    if task and not task.done():
        task.cancel()

def forget_timer(application: Application, session_id: str) -> None:
    application.bot_data.setdefault("quiz_timer_tasks", {}).pop(session_id, None)



def quiz_screen_lock(application: Application, session_id: str) -> asyncio.Lock:
    locks = application.bot_data.setdefault("quiz_screen_locks", {})
    return locks.setdefault(session_id, asyncio.Lock())


def normalize_saved_answer_position(session_id: str, user_id: int) -> None:
    """Recover sessions left on an answered question by an older bot process."""
    assert state
    for _ in range(30):
        session = state.session(session_id, user_id)
        if not session or session["status"] != "active":
            return
        item = state.session_question(session_id, int(session["current_index"]))
        if not item or item["selected_option_key"] is None:
            return
        advanced = state.advance(session_id, user_id)
        if not advanced:
            return


async def _publish_session_screen_locked(application: Application, session_id: str, user_id: int) -> None:
    """Edit the stored quiz message, or recreate it if Telegram no longer has it."""
    assert state
    session = state.session(session_id, user_id)
    if not session:
        return
    if session["status"] == "completed":
        summary = state.session_summary(session_id, user_id)
        text = render_result(summary) if summary else "Test submitted."
        markup = result_keyboard(session_id) if summary else main_menu(user_id)
        forget_timer(application, session_id)
    elif session["status"] == "cancelled":
        text = "This test was cancelled."
        markup = main_menu(user_id)
        forget_timer(application, session_id)
    else:
        if session["deadline_at"] is not None and time.time() >= float(session["deadline_at"]):
            summary = state.submit_session(session_id, user_id, "time_expired")
            text = render_result(summary) if summary else "Time is over. Test submitted."
            markup = result_keyboard(session_id) if summary else main_menu(user_id)
            forget_timer(application, session_id)
        else:
            rendered = render_quiz_screen(session_id, user_id)
            if not rendered:
                return
            text, markup = rendered

    chat_id = int(session["chat_id"])
    message_id = session.get("message_id")
    if message_id:
        try:
            await application.bot.edit_message_text(
                chat_id=chat_id,
                message_id=int(message_id),
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            return
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            logger.info("Could not edit quiz screen %s; sending a replacement: %s", session_id, exc)
        except TelegramError:
            logger.exception("Could not update quiz screen %s", session_id)
            return

    try:
        sent = await application.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )
        state.set_message_id(session_id, user_id, sent.message_id)
    except TelegramError:
        logger.exception("Could not send quiz screen for session %s", session_id)



async def publish_session_screen(application: Application, session_id: str, user_id: int) -> None:
    async with quiz_screen_lock(application, session_id):
        normalize_saved_answer_position(session_id, user_id)
        await _publish_session_screen_locked(application, session_id, user_id)


async def timer_loop(application: Application, session_id: str, user_id: int) -> None:
    """Refresh the same Telegram quiz card periodically and enforce its saved deadline."""
    try:
        while True:
            assert state
            session = state.session(session_id, user_id)
            if not session or session["status"] != "active":
                return
            remaining = float(session["deadline_at"] or 0) - time.time()
            if remaining <= 0:
                state.submit_session(session_id, user_id, "time_expired")
                await publish_session_screen(application, session_id, user_id)
                return
            await asyncio.sleep(TIMER_REFRESH_SECONDS)
            await publish_session_screen(application, session_id, user_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Timer loop failed for quiz session %s", session_id)


def schedule_timer(application: Application, session_id: str, user_id: int) -> None:
    tasks = application.bot_data.setdefault("quiz_timer_tasks", {})
    current = tasks.get(session_id)
    if current and not current.done():
        return
    tasks[session_id] = application.create_task(
        timer_loop(application, session_id, user_id),
        name=f"mpsc-quiz-timer-{session_id}",
    )


async def show_result_in_callback(query, application: Application, session_id: str, user_id: int) -> None:
    assert state
    summary = state.session_summary(session_id, user_id)
    if not summary:
        await query.edit_message_text("Test details could not be found.", reply_markup=main_menu(user_id))
        return
    cancel_timer(application, session_id)
    await query.edit_message_text(
        render_result(summary),
        parse_mode=ParseMode.HTML,
        reply_markup=result_keyboard(session_id),
        disable_web_page_preview=True,
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update):
        await send_private_notice(update)
        return
    user = update.effective_user
    assert user and state
    state.touch_user(user.id, user.username or "", user.first_name or "")
    await update.effective_message.reply_text(
        "<b>Welcome to MPSC Katta 📚</b>\n\n"
        "Choose a subject and the number of questions. The whole test gets one minute per question.\n"
        "Your answers and progress are saved as you go.",
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu(user.id),
    )


async def subjects_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update):
        await send_private_notice(update)
        return
    user = update.effective_user
    if user and state:
        state.touch_user(user.id, user.username or "", user.first_name or "")
    await update.effective_message.reply_text(
        "<b>📚 Select a subject</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=subject_keyboard(False),
    )


async def quiz_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update):
        await send_private_notice(update)
        return
    user = update.effective_user
    if user and state:
        state.touch_user(user.id, user.username or "", user.first_name or "")
    await update.effective_message.reply_text(
        "<b>📝 Choose a subject for your test</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=subject_keyboard(True),
    )


async def show_score(send_callable, user_id: int) -> None:
    assert state
    progress = state.progress(user_id)
    accuracy = (
        100 * progress["total_correct"] / progress["total_answered"]
        if progress["total_answered"]
        else 0
    )
    await send_callable(
        "<b>📊 Your MPSC Progress</b>\n\n"
        f"Questions attempted: <b>{progress['total_answered']}</b>\n"
        f"Correct answers: <b>{progress['total_correct']}</b>\n"
        f"Accuracy: <b>{accuracy:.1f}%</b>\n"
        f"Completed tests: <b>{progress['completed_quizzes']}</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu(user_id),
    )


async def score_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update):
        await send_private_notice(update)
        return
    user = update.effective_user
    assert user and state
    state.touch_user(user.id, user.username or "", user.first_name or "")
    await show_score(update.effective_message.reply_text, user.id)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update):
        await send_private_notice(update)
        return
    await update.effective_message.reply_text(
        "<b>MPSC Katta Test Help</b>\n\n"
        "/start — Main menu\n"
        "/subjects — Browse subjects\n"
        "/quiz — Start a timed test\n"
        "/score — Your saved progress\n"
        "/cancel — Cancel the active test\n"
        "/help — This help\n\n"
        "Select a subject and question count. The entire test gets one minute per question: 5 questions = 5 minutes, 10 = 10 minutes, 20 = 20 minutes and 30 = 30 minutes. There is no separate per-question timer. The total deadline is enforced by the bot, not your phone clock. Each answer is saved immediately. You can submit early or let the timer submit automatically.\n\n"
        "Your Telegram user ID, display name, selected answers and test results are stored in the local state database. The question bank remains read-only.\n\n"
        "Note: structural database checks and answer-option links do not independently certify every fact against official MPSC final answer keys.",
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu(update.effective_user.id),
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update):
        await send_private_notice(update)
        return
    user = update.effective_user
    assert user and state
    state.touch_user(user.id, user.username or "", user.first_name or "")
    active = state.active_session(user.id)
    cancelled = state.cancel_active(user.id)
    if active:
        cancel_timer(context.application, active["session_id"])
    text = "Your active test was cancelled. Saved answers remain in your local progress totals." if cancelled else "You do not have an active test."
    await update.effective_message.reply_text(text, reply_markup=main_menu(user.id))


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    if not private_only(update):
        await query.answer("Use the bot in a private chat.", show_alert=True)
        return
    assert bank and state
    state.touch_user(user.id, user.username or "", user.first_name or "")
    await query.answer()
    data = query.data or ""
    try:
        if data == "menu:home":
            await query.edit_message_text(
                "<b>MPSC Katta 📚</b>\nChoose an option below:",
                parse_mode=ParseMode.HTML,
                reply_markup=main_menu(user.id),
            )
            return

        if data == "menu:subjects":
            await query.edit_message_text(
                "<b>📚 Select a subject</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=subject_keyboard(False),
            )
            return

        if data == "menu:quiz":
            await query.edit_message_text(
                "<b>📝 Choose a subject for your test</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=subject_keyboard(True),
            )
            return

        if data == "menu:score":
            await show_score(query.edit_message_text, user.id)
            return

        if data == "menu:help":
            await query.edit_message_text(
                "Choose a subject, select the number of questions and time per question. "
                "Answers are saved immediately. Use Submit Test to finish early, or the deadline will submit it automatically.",
                reply_markup=main_menu(user.id),
            )
            return

        if data.startswith("browse:"):
            slug = data.split(":", 1)[1]
            item = next((subject for subject in bank.subjects() if subject["slug"] == slug), None)
            if not item:
                await query.edit_message_text("Subject not found.", reply_markup=subject_keyboard(False))
                return
            await query.edit_message_text(
                f"<b>{esc(item['name_en'])} · {esc(item['name_mr'])}</b>\n\n"
                f"Available MCQs: <b>{item['count']:,}</b>\n\nChoose the test length:",
                parse_mode=ParseMode.HTML,
                reply_markup=length_keyboard(slug),
            )
            return

        if data.startswith("sub:"):
            slug = data.split(":", 1)[1]
            valid = {subject["slug"] for subject in bank.subjects()}
            if slug != "all" and slug not in valid:
                await query.edit_message_text(
                    "This subject is not available. Please choose again.",
                    reply_markup=subject_keyboard(True),
                )
                return
            title = "All Subjects" if slug == "all" else subject_title(slug)
            await query.edit_message_text(
                f"<b>{esc(title)}</b>\n\nHow many questions do you want in this test?",
                parse_mode=ParseMode.HTML,
                reply_markup=length_keyboard(slug),
            )
            return

        if data.startswith("len:"):
            _, slug, raw_length = data.split(":", 2)
            length = int(raw_length)
            if length not in (5, 10, 20, 30):
                raise ValueError("Unsupported test length")
            ids = bank.sample_question_ids(None if slug == "all" else slug, length)
            if len(ids) < length:
                await query.edit_message_text(
                    f"Only {len(ids)} unique questions are available for this selection.",
                    reply_markup=main_menu(user.id),
                )
                return

            duration_seconds = quiz_duration_seconds(length)
            message_id = query.message.message_id if query.message else None
            session_id = state.create_session(
                user.id,
                query.message.chat_id,
                None if slug == "all" else slug,
                ids,
                duration_seconds=duration_seconds,
                message_id=message_id,
            )
            rendered = render_quiz_screen(session_id, user.id)
            if not rendered:
                raise BankError("Could not prepare the first test question")
            text, markup = rendered
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            if message_id:
                state.set_message_id(session_id, user.id, message_id)
            schedule_timer(context.application, session_id, user.id)
            return

        if data.startswith("resume:"):
            session_id = data.split(":", 1)[1]
            normalize_saved_answer_position(session_id, user.id)
            session = state.session(session_id, user.id)
            if not session or session["status"] != "active":
                await query.edit_message_text(
                    "There is no active test to resume.",
                    reply_markup=main_menu(user.id),
                )
                return
            if session["deadline_at"] is not None and time.time() >= float(session["deadline_at"]):
                state.submit_session(session_id, user.id, "time_expired")
                await show_result_in_callback(query, context.application, session_id, user.id)
                return
            if query.message:
                state.set_message_id(session_id, user.id, query.message.message_id)
            rendered = render_quiz_screen(session_id, user.id)
            if not rendered:
                raise BankError("Could not restore the saved test")
            text, markup = rendered
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            schedule_timer(context.application, session_id, user.id)
            return

        if data.startswith("ans:"):
            parts = data.split(":")
            if len(parts) != 4:
                await query.edit_message_text(
                    "This quiz screen is outdated. Please use /start and resume your test.",
                    reply_markup=main_menu(user.id),
                )
                return
            _, session_id, raw_position, selected = parts
            position = int(raw_position)
            if selected not in {"A", "B", "C", "D"}:
                raise ValueError("Invalid option")

            # The timer and answer callback edit the same Telegram message.
            # Serialize them, then atomically persist the answer and advance.
            async with quiz_screen_lock(context.application, session_id):
                session = state.session(session_id, user.id)
                if not session or session["status"] != "active":
                    summary = state.session_summary(session_id, user.id)
                    if summary:
                        cancel_timer(context.application, session_id)
                        await query.edit_message_text(
                            render_result(summary),
                            parse_mode=ParseMode.HTML,
                            reply_markup=result_keyboard(session_id),
                            disable_web_page_preview=True,
                        )
                    else:
                        await query.edit_message_text(
                            "This test is no longer active.",
                            reply_markup=main_menu(user.id),
                        )
                    return

                current_position = int(session["current_index"])
                if position != current_position:
                    normalize_saved_answer_position(session_id, user.id)
                    latest = state.session(session_id, user.id)
                    if latest and latest["status"] == "completed":
                        summary = state.session_summary(session_id, user.id)
                        cancel_timer(context.application, session_id)
                        await query.edit_message_text(
                            render_result(summary),
                            parse_mode=ParseMode.HTML,
                            reply_markup=result_keyboard(session_id),
                            disable_web_page_preview=True,
                        )
                        return
                    rendered = render_quiz_screen(session_id, user.id)
                    if rendered:
                        screen_text, markup = rendered
                        await query.edit_message_text(
                            screen_text,
                            parse_mode=ParseMode.HTML,
                            reply_markup=markup,
                            disable_web_page_preview=True,
                        )
                    return

                item = state.session_question(session_id, position)
                if not item:
                    raise BankError("Current test item is missing")
                question = bank.question(item["question_id"])
                if not question:
                    raise BankError("Question is missing from the question bank")

                outcome = state.record_answer_and_advance(
                    session_id,
                    user.id,
                    position,
                    selected,
                    selected == question["correct_option_key"],
                )
                latest = state.session(session_id, user.id)
                if latest and latest["status"] == "completed":
                    summary = state.session_summary(session_id, user.id)
                    cancel_timer(context.application, session_id)
                    await query.edit_message_text(
                        render_result(summary),
                        parse_mode=ParseMode.HTML,
                        reply_markup=result_keyboard(session_id),
                        disable_web_page_preview=True,
                    )
                    return

                if not outcome.get("accepted"):
                    normalize_saved_answer_position(session_id, user.id)
                    latest = state.session(session_id, user.id)
                    if latest and latest["status"] == "completed":
                        summary = state.session_summary(session_id, user.id)
                        cancel_timer(context.application, session_id)
                        await query.edit_message_text(
                            render_result(summary),
                            parse_mode=ParseMode.HTML,
                            reply_markup=result_keyboard(session_id),
                            disable_web_page_preview=True,
                        )
                        return

                rendered = render_quiz_screen(session_id, user.id)
                if not rendered:
                    raise BankError("Next question could not be loaded")
                screen_text, markup = rendered
                await query.edit_message_text(
                    screen_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
            return

        if data.startswith("review:"):
            _, session_id, raw_position = data.split(":", 2)
            text, markup = render_review_screen(session_id, user.id, int(raw_position))
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            return

        if data.startswith("result:"):
            session_id = data.split(":", 1)[1]
            summary = state.session_summary(session_id, user.id)
            if not summary:
                await query.edit_message_text("Test result could not be found.", reply_markup=main_menu(user.id))
                return
            await query.edit_message_text(
                render_result(summary),
                parse_mode=ParseMode.HTML,
                reply_markup=result_keyboard(session_id),
                disable_web_page_preview=True,
            )
            return

        if data.startswith("next:"):
            session_id = data.split(":", 1)[1]
            session = state.session(session_id, user.id)
            if not session or session["status"] != "active":
                summary = state.session_summary(session_id, user.id)
                if summary:
                    await show_result_in_callback(query, context.application, session_id, user.id)
                else:
                    await query.edit_message_text("This test has finished or was cancelled.", reply_markup=main_menu(user.id))
                return
            updated = state.advance(session_id, user.id)
            if not updated:
                await show_result_in_callback(query, context.application, session_id, user.id)
                return
            rendered = render_quiz_screen(session_id, user.id)
            if not rendered:
                raise BankError("Next question could not be loaded")
            text, markup = rendered
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            return

        if data.startswith("submitask:"):
            session_id = data.split(":", 1)[1]
            session = state.session(session_id, user.id)
            if not session or session["status"] != "active":
                summary = state.session_summary(session_id, user.id)
                if summary:
                    await show_result_in_callback(query, context.application, session_id, user.id)
                else:
                    await query.edit_message_text("There is no active test to submit.", reply_markup=main_menu(user.id))
                return
            if session["deadline_at"] is not None and time.time() >= float(session["deadline_at"]):
                state.submit_session(session_id, user.id, "time_expired")
                await show_result_in_callback(query, context.application, session_id, user.id)
                return
            state.set_screen_mode(session_id, user.id, "confirm")
            await query.edit_message_text(
                render_submit_confirmation(session_id, user.id),
                parse_mode=ParseMode.HTML,
                reply_markup=submit_confirmation_keyboard(session_id),
            )
            return

        if data.startswith("submitkeep:"):
            session_id = data.split(":", 1)[1]
            state.set_screen_mode(session_id, user.id, "quiz")
            rendered = render_quiz_screen(session_id, user.id)
            if not rendered:
                summary = state.session_summary(session_id, user.id)
                if summary:
                    await show_result_in_callback(query, context.application, session_id, user.id)
                else:
                    await query.edit_message_text("This test is no longer active.", reply_markup=main_menu(user.id))
                return
            text, markup = rendered
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            return

        if data.startswith("submityes:"):
            session_id = data.split(":", 1)[1]
            state.submit_session(session_id, user.id, "manual")
            await show_result_in_callback(query, context.application, session_id, user.id)
            return

        await query.answer("Unknown action. Please use /start.", show_alert=True)

    except (ValueError, BankError) as exc:
        logger.warning("Callback rejected for user %s: %s", user.id, exc)
        try:
            await query.edit_message_text(
                f"Could not process that action: {esc(exc)}",
                parse_mode=ParseMode.HTML,
                reply_markup=main_menu(user.id),
            )
        except TelegramError:
            pass
    except BadRequest as exc:
        logger.info("Telegram message update rejected: %s", exc)
    except Exception:
        logger.exception("Unhandled callback error")
        try:
            await query.edit_message_text(
                "Something went wrong. Your already-saved answers are safe. Please use /start to resume.",
                reply_markup=main_menu(user.id),
            )
        except TelegramError:
            pass


async def post_init(application: Application) -> None:
    global bank, state
    bank = QuestionBank(DB_PATH)
    state = BotState(STATE_PATH)
    logger.info(
        "MPSC question bank ready: %s | subjects=%d | questions=%d",
        DB_PATH,
        len(bank.subjects()),
        22_965,
    )
    # Re-create in-memory timer tasks from persisted deadlines after a process restart.
    for session in state.active_sessions():
        session_id = session["session_id"]
        user_id = int(session["user_id"])
        if session["deadline_at"] is not None and time.time() >= float(session["deadline_at"]):
            state.submit_session(session_id, user_id, "time_expired")
            application.create_task(
                publish_session_screen(application, session_id, user_id),
                name=f"mpsc-quiz-expired-{session_id}",
            )
        else:
            schedule_timer(application, session_id, user_id)


def main() -> None:
    if not TOKEN:
        raise SystemExit(
            "MPSC_TELEGRAM_BOT_TOKEN is missing. Create telegram_bot/.env from .env.example and set your BotFather token."
        )
    try:
        application = Application.builder().token(TOKEN).post_init(post_init).build()
        application.add_handler(CommandHandler("start", start))
        application.add_handler(CommandHandler("subjects", subjects_cmd))
        application.add_handler(CommandHandler("quiz", quiz_cmd))
        application.add_handler(CommandHandler("score", score_cmd))
        application.add_handler(CommandHandler("help", help_cmd))
        application.add_handler(CommandHandler("cancel", cancel_cmd))
        application.add_handler(CallbackQueryHandler(on_callback))
        logger.info("Starting MPSC Katta Telegram bot polling")
        application.run_polling(allowed_updates=["message", "callback_query"])
    except BankError as exc:
        raise SystemExit(f"Question bank validation failed: {exc}") from exc
    except TelegramError as exc:
        raise SystemExit(f"Telegram API error: {exc}") from exc


if __name__ == "__main__":
    main()
