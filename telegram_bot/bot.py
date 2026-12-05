from __future__ import annotations

import html
import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

from storage import BankError, BotState, QuestionBank

BOT_DIR = Path(__file__).resolve().parent
ROOT = BOT_DIR.parent
load_dotenv(BOT_DIR / ".env")
load_dotenv(ROOT / ".env", override=False)

TOKEN = os.getenv("MPSC_TELEGRAM_BOT_TOKEN", "").strip()
DB_PATH = Path(os.getenv("MPSC_DB_PATH", str(ROOT / "database" / "normalized" / "mpsc_student_ready_22965.db"))).expanduser()
STATE_PATH = Path(os.getenv("MPSC_BOT_STATE_DB", str(BOT_DIR / "data" / "bot_state.sqlite3"))).expanduser()
LOG_LEVEL = os.getenv("MPSC_BOT_LOG_LEVEL", "INFO").upper()

logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.INFO), format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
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


async def send_private_notice(update: Update) -> None:
    if update.effective_message:
        await update.effective_message.reply_text("Please open this bot in a private chat to take quizzes and view your personal progress.")


def main_menu(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("📚 Subjects", callback_data="menu:subjects"), InlineKeyboardButton("🎯 Start Quiz", callback_data="menu:quiz")],
        [InlineKeyboardButton("📊 My Progress", callback_data="menu:score"), InlineKeyboardButton("ℹ️ Help", callback_data="menu:help")],
    ]
    active = state.active_session(user_id) if state else None
    if active:
        rows.insert(1, [InlineKeyboardButton("▶ Resume Quiz", callback_data=f"resume:{active['session_id']}")])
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
        [InlineKeyboardButton("5 Questions", callback_data=f"len:{slug}:5"), InlineKeyboardButton("10 Questions", callback_data=f"len:{slug}:10")],
        [InlineKeyboardButton("20 Questions", callback_data=f"len:{slug}:20"), InlineKeyboardButton("30 Questions", callback_data=f"len:{slug}:30")],
        [InlineKeyboardButton("⬅️ Subjects", callback_data="menu:quiz")],
    ])


def question_keyboard(session_id: str, row: dict, answered: bool = False) -> InlineKeyboardMarkup:
    if answered:
        return InlineKeyboardMarkup([[InlineKeyboardButton("➡️ Next Question", callback_data=f"next:{session_id}")]])
    buttons = [InlineKeyboardButton(key, callback_data=f"ans:{session_id}:{key}") for key in "ABCD"]
    return InlineKeyboardMarkup([[buttons[0], buttons[1]], [buttons[2], buttons[3]]])


def question_text(row: dict, position: int, total: int, session: dict) -> str:
    subject = row.get("subject_name_mr") or row.get("subject_name_en") or "MPSC"
    stem = row.get("question_text_mr") or row.get("question_text_en") or "(Question text unavailable)"
    stem = short(stem, 1300)
    options = "\n".join(f"<b>{key}.</b> {esc(short(str(row[f'option_{key.lower()}'],), 320))}" for key in "ABCD")
    return (
        f"<b>{esc(subject)}</b>\n"
        f"<b>Question {position + 1}/{total}</b> · ID: <code>{esc(row['question_id'])}</code>\n\n"
        f"{esc(stem)}\n\n"
        f"{options}\n\n"
        f"Tap the matching option button:"
    )


def answer_text(row: dict, selected: str) -> str:
    correct = str(row["correct_option_key"])
    is_correct = selected == correct
    label = "✅ Correct!" if is_correct else "❌ Not quite."
    result = (
        f"{label}\n\n"
        f"<b>Correct answer: {esc(correct)}</b>\n"
        f"{esc(short(row['correct_answer_text'], 700))}"
    )
    explanation = row.get("explanation_mr") or row.get("explanation_en") or ""
    if explanation:
        result += f"\n\n<b>Explanation:</b>\n{esc(short(explanation, 1000))}"
    return result


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update):
        await send_private_notice(update); return
    user = update.effective_user
    assert user and state
    state.touch_user(user.id, user.username or "", user.first_name or "")
    await update.effective_message.reply_text(
        "<b>Welcome to MPSC Katta! 📚</b>\n\n"
        "Practice MCQs subject-wise, take timed-length quizzes and track your progress.\n"
        "Choose an option below to begin.",
        parse_mode=ParseMode.HTML, reply_markup=main_menu(user.id),
    )


async def subjects_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update): await send_private_notice(update); return
    user = update.effective_user
    if user and state: state.touch_user(user.id, user.username or "", user.first_name or "")
    await update.effective_message.reply_text("<b>Select a subject:</b>", parse_mode=ParseMode.HTML, reply_markup=subject_keyboard(False))


async def quiz_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update): await send_private_notice(update); return
    user = update.effective_user
    if user and state: state.touch_user(user.id, user.username or "", user.first_name or "")
    await update.effective_message.reply_text("<b>Choose a subject for your quiz:</b>", parse_mode=ParseMode.HTML, reply_markup=subject_keyboard(True))


async def score_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update): await send_private_notice(update); return
    user = update.effective_user
    assert user and state
    state.touch_user(user.id, user.username or "", user.first_name or "")
    await show_score(update.effective_message.reply_text, user.id)


async def show_score(send_callable, user_id: int) -> None:
    assert state
    p = state.progress(user_id)
    accuracy = (100 * p["total_correct"] / p["total_answered"]) if p["total_answered"] else 0
    await send_callable(
        f"<b>📊 Your MPSC Progress</b>\n\n"
        f"Questions attempted: <b>{p['total_answered']}</b>\n"
        f"Correct answers: <b>{p['total_correct']}</b>\n"
        f"Accuracy: <b>{accuracy:.1f}%</b>\n"
        f"Completed quizzes: <b>{p['completed_quizzes']}</b>",
        parse_mode=ParseMode.HTML, reply_markup=main_menu(user_id),
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update): await send_private_notice(update); return
    await update.effective_message.reply_text(
        "<b>MPSC Katta Bot Help</b>\n\n"
        "/start — Main menu\n/subjects — Browse subjects\n/quiz — Start a quiz\n/score — Your progress\n/cancel — Stop the active quiz\n/help — This help\n\n"
        "Choose a subject, select quiz length, and tap one of the four options. Your answer is revealed after selection.\n\n"
        "Privacy: the bot stores your Telegram user ID, display name, quiz answers and score in its local state database. It does not need your phone number.\n\n"
        "Note: database structure and option mapping are checked; answer facts have not all been independently certified against official MPSC final answer keys.",
        parse_mode=ParseMode.HTML, reply_markup=main_menu(update.effective_user.id),
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update): await send_private_notice(update); return
    user = update.effective_user
    assert user and state
    state.touch_user(user.id, user.username or "", user.first_name or "")
    cancelled = state.cancel_active(user.id)
    text = "Your active quiz was cancelled." if cancelled else "You do not have an active quiz."
    await update.effective_message.reply_text(text, reply_markup=main_menu(user.id))


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user: return
    if not private_only(update):
        await query.answer("Use the bot in a private chat.", show_alert=True); return
    assert bank and state
    state.touch_user(user.id, user.username or "", user.first_name or "")
    await query.answer()
    data = query.data or ""
    try:
        if data == "menu:home":
            await query.edit_message_text("<b>MPSC Katta 📚</b>\nChoose what you want to do:", parse_mode=ParseMode.HTML, reply_markup=main_menu(user.id))
            return
        if data == "menu:subjects":
            await query.edit_message_text("<b>Select a subject:</b>", parse_mode=ParseMode.HTML, reply_markup=subject_keyboard(False)); return
        if data == "menu:quiz":
            await query.edit_message_text("<b>Choose a subject for your quiz:</b>", parse_mode=ParseMode.HTML, reply_markup=subject_keyboard(True)); return
        if data == "menu:score":
            p = state.progress(user.id)
            accuracy = (100 * p["total_correct"] / p["total_answered"]) if p["total_answered"] else 0
            await query.edit_message_text(
                f"<b>📊 Your MPSC Progress</b>\n\nQuestions attempted: <b>{p['total_answered']}</b>\nCorrect answers: <b>{p['total_correct']}</b>\nAccuracy: <b>{accuracy:.1f}%</b>\nCompleted quizzes: <b>{p['completed_quizzes']}</b>",
                parse_mode=ParseMode.HTML, reply_markup=main_menu(user.id))
            return
        if data == "menu:help":
            await query.edit_message_text("Use /quiz to choose a subject and length. /score shows your progress. /cancel stops an active quiz.\n\nYour user ID, quiz answers and score are stored in the bot's local state database.", reply_markup=main_menu(user.id)); return
        if data.startswith("browse:"):
            slug = data.split(":",1)[1]
            item = next((s for s in bank.subjects() if s["slug"] == slug), None)
            if not item:
                await query.edit_message_text("Subject not found.", reply_markup=subject_keyboard(False)); return
            await query.edit_message_text(
                f"<b>{esc(item['name_en'])} · {esc(item['name_mr'])}</b>\n\nAvailable MCQs: <b>{item['count']:,}</b>\n\nChoose a quiz length to practise this subject:",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("5 Questions", callback_data=f"len:{slug}:5"), InlineKeyboardButton("10 Questions", callback_data=f"len:{slug}:10")],
                    [InlineKeyboardButton("20 Questions", callback_data=f"len:{slug}:20"), InlineKeyboardButton("30 Questions", callback_data=f"len:{slug}:30")],
                    [InlineKeyboardButton("⬅️ Subjects", callback_data="menu:subjects")]
                ])
            ); return
        if data.startswith("sub:"):
            slug = data.split(":",1)[1]
            valid = {s["slug"] for s in bank.subjects()}
            if slug != "all" and slug not in valid:
                await query.edit_message_text("This subject is not available. Please choose again.", reply_markup=subject_keyboard(True)); return
            title = "All Subjects" if slug == "all" else next(s["name_mr"] for s in bank.subjects() if s["slug"] == slug)
            await query.edit_message_text(f"<b>{esc(title)}</b>\nChoose quiz length:", parse_mode=ParseMode.HTML, reply_markup=length_keyboard(slug)); return
        if data.startswith("len:"):
            _, slug, raw_length = data.split(":",2)
            length = int(raw_length)
            if length not in (5,10,20,30): raise ValueError("Unsupported quiz length")
            ids = bank.sample_question_ids(None if slug == "all" else slug, length)
            if len(ids) < length:
                await query.edit_message_text(f"Only {len(ids)} questions are available for this selection.", reply_markup=main_menu(user.id)); return
            session_id = state.create_session(user.id, query.message.chat_id, None if slug == "all" else slug, ids)
            session = state.session(session_id, user.id)
            row = bank.question(ids[0])
            if not row or not session: raise BankError("Could not load the first quiz question")
            await query.edit_message_text(question_text(row,0,length,session), parse_mode=ParseMode.HTML, reply_markup=question_keyboard(session_id,row))
            return
        if data.startswith("resume:"):
            session_id = data.split(":",1)[1]
            session = state.session(session_id,user.id)
            if not session or session["status"] != "active":
                await query.edit_message_text("No active quiz to resume.", reply_markup=main_menu(user.id)); return
            sq = state.session_question(session_id,session["current_index"])
            if not sq: raise BankError("Quiz question record is missing")
            row = bank.question(sq["question_id"])
            if not row: raise BankError("Question is missing from the bank")
            answered = sq["selected_option_key"] is not None
            text = question_text(row,session["current_index"],session["question_count"],session)
            if answered: text += "\n\n" + answer_text(row,sq["selected_option_key"])
            await query.edit_message_text(text,parse_mode=ParseMode.HTML,reply_markup=question_keyboard(session_id,row,answered)); return
        if data.startswith("ans:"):
            _, session_id, selected = data.split(":",2)
            if selected not in "ABCD": raise ValueError("Invalid option")
            session = state.session(session_id,user.id)
            if not session or session["status"] != "active":
                await query.edit_message_text("This quiz is no longer active.",reply_markup=main_menu(user.id)); return
            pos = session["current_index"]
            sq = state.session_question(session_id,pos)
            if not sq: raise BankError("Current quiz item is missing")
            row = bank.question(sq["question_id"])
            if not row: raise BankError("Question is missing from the bank")
            if sq["selected_option_key"] is None:
                state.record_answer(session_id,user.id,pos,selected,selected == row["correct_option_key"])
                sq = state.session_question(session_id,pos) or sq
            selected = sq["selected_option_key"] or selected
            prefix = question_text(row,pos,session["question_count"],session)
            await query.edit_message_text(prefix + "\n\n" + answer_text(row,selected),parse_mode=ParseMode.HTML,reply_markup=question_keyboard(session_id,row,True)); return
        if data.startswith("next:"):
            session_id = data.split(":",1)[1]
            session = state.session(session_id,user.id)
            if not session or session["status"] != "active":
                await query.edit_message_text("This quiz has finished or was cancelled.",reply_markup=main_menu(user.id)); return
            updated = state.advance(session_id,user.id)
            if updated is None:
                final = state.session(session_id,user.id)
                score = final["score"] if final else session["score"]
                total = session["question_count"]
                accuracy = 100 * score / total if total else 0
                await query.edit_message_text(
                    f"<b>🎉 Quiz completed!</b>\n\nScore: <b>{score}/{total}</b>\nAccuracy: <b>{accuracy:.1f}%</b>\n\nKeep practising!",
                    parse_mode=ParseMode.HTML, reply_markup=main_menu(user.id))
                return
            sq = state.session_question(session_id,updated["current_index"])
            row = bank.question(sq["question_id"]) if sq else None
            if not row: raise BankError("Next question could not be loaded")
            await query.edit_message_text(question_text(row,updated["current_index"],updated["question_count"],updated),parse_mode=ParseMode.HTML,reply_markup=question_keyboard(session_id,row)); return
        await query.answer("Unknown action. Please use /start.",show_alert=True)
    except (ValueError, BankError) as exc:
        logger.warning("Callback rejected for user %s: %s", user.id, exc)
        try: await query.edit_message_text(f"Could not process that action: {esc(exc)}",parse_mode=ParseMode.HTML,reply_markup=main_menu(user.id))
        except TelegramError: pass
    except BadRequest as exc:
        logger.info("Telegram message update rejected: %s", exc)
    except Exception:
        logger.exception("Unhandled callback error")
        try: await query.edit_message_text("Something went wrong. Please use /start and try again.",reply_markup=main_menu(user.id))
        except TelegramError: pass


async def post_init(application: Application) -> None:
    global bank, state
    bank = QuestionBank(DB_PATH)
    state = BotState(STATE_PATH)
    logger.info("MPSC question bank ready: %s | subjects=%d | questions=%d", DB_PATH, len(bank.subjects()), 22_965)


def main() -> None:
    if not TOKEN:
        raise SystemExit("MPSC_TELEGRAM_BOT_TOKEN is missing. Create telegram_bot/.env from .env.example and set your BotFather token.")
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
