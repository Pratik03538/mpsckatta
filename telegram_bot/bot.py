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


MARATHI_DIGITS = str.maketrans("0123456789", "०१२३४५६७८९")
OPTION_LABELS = {"A": "अ", "B": "ब", "C": "क", "D": "ड"}


def marathi_number(value: object) -> str:
    return str(value).translate(MARATHI_DIGITS)


def marathi_count(value: object) -> str:
    return f"{int(value):,}".translate(MARATHI_DIGITS)


def option_label(key: object) -> str:
    value = str(key or "").upper()
    return OPTION_LABELS.get(value, value)


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    minutes, remainder = divmod(seconds, 60)
    return f"{minutes:02d}:{remainder:02d}".translate(MARATHI_DIGITS)


def progress_bar(done: int, total: int, width: int = 12) -> str:
    if total <= 0:
        return "░" * width
    filled = max(0, min(width, round(width * done / total)))
    return "▓" * filled + "░" * (width - filled)


def subject_title(slug: str | None) -> str:
    if not slug:
        return "सर्व विषय"
    if not bank:
        return "विषय"
    item = next((s for s in bank.subjects() if s["slug"] == slug), None)
    return str(item["name_mr"] or "इतर विषय") if item else "इतर विषय"

def private_notice_text() -> str:
    return "🔒 चाचणी देण्यासाठी आणि वैयक्तिक प्रगती पाहण्यासाठी कृपया हा बॉट वैयक्तिक संदेशात उघडा."

async def send_private_notice(update: Update) -> None:
    if update.effective_message:
        await update.effective_message.reply_text(private_notice_text())


def main_menu(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("📚 विषय पाहा", callback_data="menu:subjects"),
            InlineKeyboardButton("📝 चाचणी सुरू करा", callback_data="menu:quiz"),
        ],
        [
            InlineKeyboardButton("📊 माझी प्रगती", callback_data="menu:score"),
            InlineKeyboardButton("❔ मदत", callback_data="menu:help"),
        ],
    ]
    active = state.active_session(user_id) if state else None
    if active:
        rows.insert(1, [InlineKeyboardButton("▶ चाचणी पुढे सुरू करा", callback_data=f"resume:{active['session_id']}")])
    return InlineKeyboardMarkup(rows)

def subject_keyboard(for_quiz: bool) -> InlineKeyboardMarkup:
    assert bank is not None
    rows = [[InlineKeyboardButton("🎲 सर्व विषय", callback_data="sub:all")]] if for_quiz else []
    for item in bank.subjects():
        label = f"{item['name_mr'] or 'इतर विषय'} · {marathi_count(item['count'])}"
        action = "sub" if for_quiz else "browse"
        rows.append([InlineKeyboardButton(label[:60], callback_data=f"{action}:{item['slug']}")])
    rows.append([InlineKeyboardButton("⬅️ मुख्य मेनू", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)

def length_keyboard(slug: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("५ प्रश्न", callback_data=f"len:{slug}:5"),
            InlineKeyboardButton("१० प्रश्न", callback_data=f"len:{slug}:10"),
        ],
        [
            InlineKeyboardButton("२० प्रश्न", callback_data=f"len:{slug}:20"),
            InlineKeyboardButton("३० प्रश्न", callback_data=f"len:{slug}:30"),
        ],
        [InlineKeyboardButton("⬅️ विषयांकडे परत", callback_data="menu:quiz")],
    ])

def question_keyboard(session_id: str, position: int, answered: bool = False) -> InlineKeyboardMarkup:
    if answered:
        rows = [[InlineKeyboardButton("➡️ पुढे चला", callback_data=f"next:{session_id}")]]
    else:
        rows = [
            [
                InlineKeyboardButton("🅰 अ", callback_data=f"ans:{session_id}:{position}:A"),
                InlineKeyboardButton("🅱 ब", callback_data=f"ans:{session_id}:{position}:B"),
            ],
            [
                InlineKeyboardButton("🅲 क", callback_data=f"ans:{session_id}:{position}:C"),
                InlineKeyboardButton("🅳 ड", callback_data=f"ans:{session_id}:{position}:D"),
            ],
        ]
    rows.append([InlineKeyboardButton("📤 चाचणी पूर्ण करा", callback_data=f"submitask:{session_id}")])
    return InlineKeyboardMarkup(rows)

def submit_confirmation_keyboard(session_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ हो, चाचणी पूर्ण करा", callback_data=f"submityes:{session_id}")],
        [InlineKeyboardButton("↩️ चाचणीकडे परत जा", callback_data=f"submitkeep:{session_id}")],
    ])

def option_lines(row: dict[str, Any]) -> str:
    return "\n".join(
        f"<b>{option_label(key)}.</b> {esc(short(str(row.get(f'option_{key.lower()}') or '—'), 260))}"
        for key in "ABCD"
    )

def answer_text(row: dict[str, Any], selected: str) -> str:
    correct = str(row.get("correct_option_key") or "").upper()
    is_correct = selected.upper() == correct
    status = "✅ तुमचे उत्तर बरोबर आहे" if is_correct else "❌ तुमचे उत्तर चुकले आहे"
    explanation = row.get("explanation_mr") or ""
    correct_text = row.get(f"option_{correct.lower()}") or ""
    text = (
        f"{status}\n"
        f"तुमचे उत्तर: <b>{option_label(selected)}</b>\n"
        f"योग्य उत्तर: <b>{option_label(correct)}</b> — {esc(short(str(correct_text), 420))}"
    )
    if explanation:
        text += f"\n\n<b>स्पष्टीकरण</b>\n{esc(short(str(explanation), 650))}"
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
        raise BankError("सध्याचा प्रश्न सापडला नाही.")
    row = bank.question(sq["question_id"])
    if not row:
        raise BankError("प्रश्नसंचात हा प्रश्न सापडला नाही.")

    metrics = state.session_metrics(session_id)
    total = metrics["total"]
    remaining = max(0, math.ceil(float(session["deadline_at"] or time.time()) - time.time()))
    progress = progress_bar(metrics["attempted"], total)
    subject = row.get("subject_name_mr") or "एमपीएससी"
    timer_label = f"⏳ <b>उरलेला वेळ: {format_duration(remaining)}</b>"
    if remaining <= 60:
        timer_label = f"⚠️ <b>उरलेला वेळ: {format_duration(remaining)}</b>"
    if remaining <= 10:
        timer_label = f"🚨 <b>शेवटची काही सेकंद: {format_duration(remaining)}</b>"

    percent = round(100 * metrics["attempted"] / total) if total else 0
    question_text = row.get("question_text_mr") or "हा प्रश्न मराठीत उपलब्ध नाही."
    lines = [
        "╭━━━ <b>एमपीएससी कट्टा · सराव चाचणी</b> ━━━╮",
        f"📚 <b>{esc(subject)}</b>",
        f"🧩 <b>प्रश्न {marathi_number(position + 1)} / {marathi_number(total)}</b>     ✅ {marathi_number(metrics['attempted'])} सोडवले",
        f"<code>{progress}</code>  <b>{marathi_number(percent)}%</b>",
        f"⏱ एकूण वेळ: <b>{format_duration(int(session['duration_seconds']))}</b>",
        timer_label,
        "━━━━━━━━━━━━━━━━━━━━",
        esc(short(str(question_text), 1050)),
        "",
        option_lines(row),
        "",
    ]
    selected = sq.get("selected_option_key")
    if selected is not None:
        lines.append("<i>तुमचे उत्तर जतन झाले आहे. पुढचा प्रश्न उघडत आहे…</i>")
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📤 चाचणी पूर्ण करा", callback_data=f"submitask:{session_id}")]
        ])
    else:
        lines.append("<i>खालील पर्यायांपैकी एक निवडा. तुमचे उत्तर लगेच जतन होईल.</i>")
        keyboard = question_keyboard(session_id, position, answered=False)
    return "\n".join(lines), keyboard

def render_submit_confirmation(session_id: str, user_id: int) -> str:
    assert state
    metrics = state.session_metrics(session_id)
    return (
        "📤 <b>चाचणी पूर्ण करायची आहे का?</b>\n\n"
        f"✅ सोडवलेले प्रश्न: <b>{marathi_number(metrics['attempted'])} / {marathi_number(metrics['total'])}</b>\n"
        f"⬜ उत्तर न दिलेले प्रश्न: <b>{marathi_number(metrics['unanswered'])}</b>\n\n"
        "ज्या प्रश्नांची उत्तरे दिलेली नाहीत ते तसेच रिकामे राहतील. चाचणी पूर्ण केल्यानंतर पुन्हा बदल करता येणार नाहीत."
    )

def render_result(summary: dict[str, Any]) -> str:
    reason = {
        "manual": "तुम्ही चाचणी पूर्ण केली.",
        "time_expired": "वेळ संपल्यामुळे चाचणी आपोआप पूर्ण झाली.",
        "all_answered": "तुम्ही सर्व प्रश्नांची उत्तरे दिली.",
    }.get(summary.get("finish_reason"), "चाचणी पूर्ण झाली.")
    title = "⏰ <b>वेळ संपली!</b>" if summary.get("finish_reason") == "time_expired" else "🏁 <b>चाचणी पूर्ण झाली</b>"
    accuracy = marathi_number(f"{summary['accuracy']:.1f}")
    percentage = marathi_number(f"{summary['percentage']:.1f}")
    return (
        f"{title}\n"
        f"<i>{reason}</i>\n\n"
        "╭━━━ <b>तुमचा निकाल</b> ━━━╮\n"
        f"🧮 एकूण प्रश्न: <b>{marathi_number(summary['total'])}</b>\n"
        f"🏆 मिळालेले गुण: <b>{marathi_number(summary['correct'])} / {marathi_number(summary['total'])}</b>\n"
        f"✅ बरोबर उत्तरे: <b>{marathi_number(summary['correct'])}</b>\n"
        f"❌ चुकीची उत्तरे: <b>{marathi_number(summary['incorrect'])}</b>\n"
        f"⬜ उत्तर न दिलेले: <b>{marathi_number(summary['unanswered'])}</b>\n"
        f"🎯 सोडवलेल्या प्रश्नांतील अचूकता: <b>{accuracy}%</b>\n"
        f"📈 एकूण गुणांची टक्केवारी: <b>{percentage}%</b>\n"
        f"⏱ लागलेला वेळ: <b>{format_duration(summary['elapsed_seconds'])}</b>\n"
        "╰━━━━━━━━━━━━━━━━━━━━╯\n\n"
        "तुमचा निकाल आणि प्रगती जतन केली आहे."
    )

def result_keyboard(session_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📖 उत्तरे पाहा", callback_data=f"review:{session_id}:0")],
        [InlineKeyboardButton("🏠 मुख्य मेनू", callback_data="menu:home")],
    ])

def review_keyboard(session_id: str, position: int, total: int) -> InlineKeyboardMarkup:
    navigation = []
    if position > 0:
        navigation.append(InlineKeyboardButton("⬅️ मागचा प्रश्न", callback_data=f"review:{session_id}:{position - 1}"))
    if position + 1 < total:
        navigation.append(InlineKeyboardButton("पुढचा प्रश्न ➡️", callback_data=f"review:{session_id}:{position + 1}"))
    rows = [navigation] if navigation else []
    rows.append([InlineKeyboardButton("↩️ निकालाकडे परत जा", callback_data=f"result:{session_id}")])
    return InlineKeyboardMarkup(rows)

def render_review_screen(session_id: str, user_id: int, position: int) -> tuple[str, InlineKeyboardMarkup]:
    """पूर्ण झालेल्या चाचणीतील प्रत्येक प्रश्नाचा आढावा दाखवा."""
    assert bank and state
    session = state.session(session_id, user_id)
    if not session or session["status"] != "completed":
        raise BankError("या चाचणीचा आढावा उपलब्ध नाही.")
    total = int(session["question_count"])
    if position < 0 or position >= total:
        raise ValueError("प्रश्न क्रमांक योग्य नाही.")
    item = state.session_question(session_id, position)
    if not item:
        raise BankError("जतन केलेली प्रश्नमाहिती सापडली नाही.")
    row = bank.question(item["question_id"])
    if not row:
        raise BankError("प्रश्नसंचात हा प्रश्न सापडला नाही.")

    selected = item.get("selected_option_key")
    correct = str(row.get("correct_option_key") or "").upper()
    if selected is None:
        status = "⚪ <b>उत्तर दिले नाही</b>"
        your_answer = "उत्तर दिले नाही"
    elif (bool(item.get("is_correct")) if item.get("is_correct") is not None else str(selected).upper() == correct):
        status = "✅ <b>तुमचे उत्तर बरोबर आहे</b>"
        your_answer = f"{option_label(selected)}. {esc(row.get(f'option_{str(selected).lower()}') or '')}"
    else:
        status = "❌ <b>तुमचे उत्तर चुकले आहे</b>"
        your_answer = f"{option_label(selected)}. {esc(row.get(f'option_{str(selected).lower()}') or '')}"

    option_rows = []
    for key in "ABCD":
        marker = "✅" if key == correct else ("❌" if key == str(selected).upper() else "▫️")
        option_rows.append(
            f"{marker} <b>{option_label(key)}.</b> {esc(short(str(row.get(f'option_{key.lower()}') or '—'), 230))}"
        )
    correct_text = row.get(f"option_{correct.lower()}") if correct in "ABCD" else ""
    explanation = row.get("explanation_mr") or ""
    question_text = row.get("question_text_mr") or "हा प्रश्न मराठीत उपलब्ध नाही."
    lines = [
        "╭━━━ <b>उत्तरांचा आढावा</b> ━━━╮",
        f"🧩 <b>प्रश्न {marathi_number(position + 1)} / {marathi_number(total)}</b>",
        status,
        "━━━━━━━━━━━━━━━━━━━━",
        esc(short(str(question_text), 1050)),
        "",
        *option_rows,
        "",
        f"<b>तुमचे उत्तर:</b> {your_answer}",
        f"<b>योग्य उत्तर:</b> {option_label(correct)}. {esc(short(str(correct_text or ''), 320))}",
    ]
    if explanation:
        lines.extend(["", "<b>स्पष्टीकरण</b>", esc(short(str(explanation), 500))])
    lines.extend(["", f"<i>प्रश्न {marathi_number(position + 1)} / {marathi_number(total)} · पुढे-मागे जाण्यासाठी बटणे वापरा</i>"])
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
        text = render_result(summary) if summary else "चाचणी पूर्ण झाली."
        markup = result_keyboard(session_id) if summary else main_menu(user_id)
        forget_timer(application, session_id)
    elif session["status"] == "cancelled":
        text = "ही चाचणी रद्द केली आहे."
        markup = main_menu(user_id)
        forget_timer(application, session_id)
    else:
        if session["deadline_at"] is not None and time.time() >= float(session["deadline_at"]):
            summary = state.submit_session(session_id, user_id, "time_expired")
            text = render_result(summary) if summary else "वेळ संपली. चाचणी पूर्ण झाली."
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
        await query.edit_message_text("चाचणीची माहिती सापडली नाही.", reply_markup=main_menu(user_id))
        return
    cancel_timer(application, session_id)
    await query.edit_message_text(
        render_result(summary),
        parse_mode=ParseMode.HTML,
        reply_markup=result_keyboard(session_id),
        disable_web_page_preview=True,
    )


async async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update):
        await send_private_notice(update)
        return
    user = update.effective_user
    assert user and state
    state.touch_user(user.id, user.username or "", user.first_name or "")
    await update.effective_message.reply_text(
        "<b>एमपीएससी कट्ट्यावर तुमचे स्वागत आहे! 📚</b>\n\n"
        "विषय आणि प्रश्नांची संख्या निवडा. प्रत्येक प्रश्नासाठी एक मिनिट याप्रमाणे संपूर्ण चाचणीसाठी वेळ मिळेल.\n"
        "तुमची उत्तरे आणि प्रगती आपोआप जतन होईल.",
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu(user.id),
    )

async async def subjects_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update):
        await send_private_notice(update)
        return
    user = update.effective_user
    if user and state:
        state.touch_user(user.id, user.username or "", user.first_name or "")
    await update.effective_message.reply_text(
        "<b>📚 विषय निवडा</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=subject_keyboard(False),
    )

async async def quiz_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update):
        await send_private_notice(update)
        return
    user = update.effective_user
    if user and state:
        state.touch_user(user.id, user.username or "", user.first_name or "")
    await update.effective_message.reply_text(
        "<b>📝 चाचणीसाठी विषय निवडा</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=subject_keyboard(True),
    )

async async def show_score(send_callable, user_id: int) -> None:
    assert state
    progress = state.progress(user_id)
    accuracy = 100 * progress["total_correct"] / progress["total_answered"] if progress["total_answered"] else 0
    accuracy_text = marathi_number(f"{accuracy:.1f}")
    await send_callable(
        "<b>📊 तुमची एमपीएससी तयारी</b>\n\n"
        f"सोडवलेले प्रश्न: <b>{marathi_number(progress['total_answered'])}</b>\n"
        f"बरोबर उत्तरे: <b>{marathi_number(progress['total_correct'])}</b>\n"
        f"अचूकता: <b>{accuracy_text}%</b>\n"
        f"पूर्ण केलेल्या चाचण्या: <b>{marathi_number(progress['completed_quizzes'])}</b>",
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


async async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update):
        await send_private_notice(update)
        return
    await update.effective_message.reply_text(
        "<b>एमपीएससी कट्टा — मदत</b>\n\n"
        "/start — मुख्य मेनू उघडा\n"
        "/subjects — विषय पाहा\n"
        "/quiz — नवीन सराव चाचणी सुरू करा\n"
        "/score — तुमची प्रगती पाहा\n"
        "/cancel — सुरू असलेली चाचणी रद्द करा\n"
        "/help — ही मदत पाहा\n\n"
        "विषय निवडल्यानंतर प्रश्नांची संख्या ठरवा. प्रत्येक प्रश्नासाठी एक मिनिट याप्रमाणे संपूर्ण चाचणीसाठी वेळ मिळतो.\n"
        "५ प्रश्न = ५ मिनिटे, १० प्रश्न = १० मिनिटे, २० प्रश्न = २० मिनिटे आणि ३० प्रश्न = ३० मिनिटे. प्रत्येक प्रश्नासाठी वेगळा वेळ नसतो.\n"
        "तुम्ही दिलेले प्रत्येक उत्तर लगेच जतन होते. हवे तेव्हा चाचणी पूर्ण करू शकता. वेळ संपल्यावर चाचणी आपोआप पूर्ण होते.\n\n"
        "तुमचा Telegram खाते क्रमांक, नाव, निवडलेली उत्तरे आणि चाचणीचे निकाल या बॉटच्या स्थानिक डेटाबेसमध्ये जतन होतात. प्रश्नांचा मूळ डेटाबेस बदलला जात नाही.\n\n"
        "टीप: डेटाबेसची रचना आणि उत्तरांचे पर्याय तपासलेले असले तरी प्रत्येक उत्तराची MPSC च्या अधिकृत अंतिम उत्तरतालिकेशी स्वतंत्र पडताळणी झालेली असेलच असे नाही.",
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu(update.effective_user.id),
    )

async async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
    message = (
        "तुमची सुरू असलेली चाचणी रद्द केली आहे. आधी दिलेली उत्तरे आणि प्रगती जतन राहतील."
        if cancelled else "सध्या सुरू असलेली कोणतीही चाचणी नाही."
    )
    await update.effective_message.reply_text(message, reply_markup=main_menu(user.id))

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    if not private_only(update):
        await query.answer("कृपया हा बॉट वैयक्तिक संदेशात वापरा.", show_alert=True)
        return
    assert bank and state
    state.touch_user(user.id, user.username or "", user.first_name or "")
    await query.answer()
    data = query.data or ""
    try:
        if data == "menu:home":
            await query.edit_message_text(
                "<b>एमपीएससी कट्टा 📚</b>\nखालीलपैकी एक पर्याय निवडा:",
                parse_mode=ParseMode.HTML,
                reply_markup=main_menu(user.id),
            )
            return

        if data == "menu:subjects":
            await query.edit_message_text(
                "<b>📚 विषय निवडा</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=subject_keyboard(False),
            )
            return

        if data == "menu:quiz":
            await query.edit_message_text(
                "<b>📝 चाचणीसाठी विषय निवडा</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=subject_keyboard(True),
            )
            return

        if data == "menu:score":
            await show_score(query.edit_message_text, user.id)
            return

        if data == "menu:help":
            await query.edit_message_text(
                "विषय आणि प्रश्नांची संख्या निवडा. प्रत्येक प्रश्नासाठी एक मिनिट याप्रमाणे वेळ मिळेल. "
                "तुमची उत्तरे लगेच जतन होतात. हवे तेव्हा चाचणी पूर्ण करा; वेळ संपल्यावर ती आपोआप पूर्ण होईल.",
                reply_markup=main_menu(user.id),
            )
            return

        if data.startswith("browse:"):
            slug = data.split(":", 1)[1]
            item = next((subject for subject in bank.subjects() if subject["slug"] == slug), None)
            if not item:
                await query.edit_message_text("हा विषय सापडला नाही.", reply_markup=subject_keyboard(False))
                return
            await query.edit_message_text(
                f"<b>{esc(item['name_mr'] or 'इतर विषय')}</b>\n\n"
                f"उपलब्ध प्रश्न: <b>{marathi_count(item['count'])}</b>\n\nचाचणीत किती प्रश्न हवेत ते निवडा:",
                parse_mode=ParseMode.HTML,
                reply_markup=length_keyboard(slug),
            )
            return

        if data.startswith("sub:"):
            slug = data.split(":", 1)[1]
            valid = {subject["slug"] for subject in bank.subjects()}
            if slug != "all" and slug not in valid:
                await query.edit_message_text(
                    "हा विषय उपलब्ध नाही. कृपया पुन्हा निवडा.",
                    reply_markup=subject_keyboard(True),
                )
                return
            title = "सर्व विषय" if slug == "all" else subject_title(slug)
            await query.edit_message_text(
                f"<b>{esc(title)}</b>\n\nचाचणीत किती प्रश्न हवेत?",
                parse_mode=ParseMode.HTML,
                reply_markup=length_keyboard(slug),
            )
            return

        if data.startswith("len:"):
            _, slug, raw_length = data.split(":", 2)
            length = int(raw_length)
            if length not in (5, 10, 20, 30):
                raise ValueError("प्रश्नांची ही संख्या उपलब्ध नाही.")
            ids = bank.sample_question_ids(None if slug == "all" else slug, length)
            if len(ids) < length:
                await query.edit_message_text(
                    f"या विषयासाठी सध्या {marathi_number(len(ids))} वेगळे प्रश्न उपलब्ध आहेत.",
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
                raise BankError("पहिला प्रश्न तयार करता आला नाही.")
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
                    "पुन्हा सुरू करण्यासाठी कोणतीही चाचणी उपलब्ध नाही.",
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
                    "ही चाचणीची जुनी स्क्रीन आहे. /start वापरून चाचणी पुन्हा सुरू करा.",
                    reply_markup=main_menu(user.id),
                )
                return
            _, session_id, raw_position, selected = parts
            position = int(raw_position)
            if selected not in {"A", "B", "C", "D"}:
                raise ValueError("निवडलेला पर्याय योग्य नाही.")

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
                            "ही चाचणी आता सुरू नाही.",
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
                    raise BankError("सध्याचा प्रश्न सापडला नाही.")
                question = bank.question(item["question_id"])
                if not question:
                    raise BankError("प्रश्नसंचात हा प्रश्न सापडला नाही.")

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
                await query.edit_message_text("चाचणीचा निकाल सापडला नाही.", reply_markup=main_menu(user.id))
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
                    await query.edit_message_text("ही चाचणी पूर्ण झाली आहे किंवा रद्द केली आहे.", reply_markup=main_menu(user.id))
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
                    await query.edit_message_text("पूर्ण करण्यासाठी सुरू असलेली कोणतीही चाचणी नाही.", reply_markup=main_menu(user.id))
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
                    await query.edit_message_text("ही चाचणी आता सुरू नाही.", reply_markup=main_menu(user.id))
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

        await query.answer("ही कृती ओळखता आली नाही. कृपया /start वापरा.", show_alert=True)

    except (ValueError, BankError) as exc:
        logger.warning("Callback rejected for user %s: %s", user.id, exc)
        try:
            await query.edit_message_text(
                "ही कृती पूर्ण करता आली नाही. कृपया पुन्हा प्रयत्न करा.",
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
                "काही अडचण आली. आतापर्यंत जतन केलेली उत्तरे सुरक्षित आहेत. /start वापरून चाचणी पुन्हा सुरू करा.",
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
            "MPSC_TELEGRAM_BOT_TOKEN उपलब्ध नाही. telegram_bot/.env.example ची प्रत telegram_bot/.env म्हणून तयार करून BotFather कडून मिळालेला टोकन त्यात भरा."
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
        raise SystemExit(f"प्रश्नसंच तपासणी अयशस्वी: {exc}") from exc
    except TelegramError as exc:
        raise SystemExit(f"Telegram सेवेत त्रुटी: {exc}") from exc


if __name__ == "__main__":
    main()
