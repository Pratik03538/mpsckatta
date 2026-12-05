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
from ephemeral import edit_group_ephemeral, send_group_ephemeral
from battle import (
    ALLOWED_QUESTION_SECONDS,
    BattleError,
    BattleState,
    CHALLENGE_TTL_SECONDS,
    QUESTION_SECONDS,
)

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
# Telegram HTTP libraries include full request URLs in INFO logs; never log token-bearing URLs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("mpsc-telegram-bot")

bank: QuestionBank | None = None
state: BotState | None = None
battle_state: BattleState | None = None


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
                InlineKeyboardButton("अ पर्याय", callback_data=f"ans:{session_id}:{position}:A"),
                InlineKeyboardButton("ब पर्याय", callback_data=f"ans:{session_id}:{position}:B"),
            ],
            [
                InlineKeyboardButton("क पर्याय", callback_data=f"ans:{session_id}:{position}:C"),
                InlineKeyboardButton("ड पर्याय", callback_data=f"ans:{session_id}:{position}:D"),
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
        timer_label = f"🚨 <b>शेवटचे काही सेकंद: {format_duration(remaining)}</b>"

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



def battle_panel_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⚔️ नवीन आव्हान द्या", callback_data=f"bpanel:{chat_id}")]
    ])


def battle_subject_keyboard(draft_id: str) -> InlineKeyboardMarkup:
    assert bank is not None
    rows = [[InlineKeyboardButton("🎲 सर्व विषय", callback_data=f"bsub:{draft_id}:all")]]
    for item in bank.subjects():
        label = f"{item['name_mr'] or 'इतर विषय'} · {marathi_count(item['count'])}"
        rows.append([
            InlineKeyboardButton(
                label[:60],
                callback_data=f"bsub:{draft_id}:{item['slug']}",
            )
        ])
    return InlineKeyboardMarkup(rows)


def battle_length_keyboard(draft_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("५ प्रश्न", callback_data=f"blen:{draft_id}:5"),
            InlineKeyboardButton("१० प्रश्न", callback_data=f"blen:{draft_id}:10"),
            InlineKeyboardButton("१५ प्रश्न", callback_data=f"blen:{draft_id}:15"),
        ]
    ])


def battle_time_keyboard(draft_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("३० सेकंद", callback_data=f"btime:{draft_id}:30"),
            InlineKeyboardButton("४५ सेकंद", callback_data=f"btime:{draft_id}:45"),
            InlineKeyboardButton("६० सेकंद", callback_data=f"btime:{draft_id}:60"),
        ]
    ])


def battle_invite_keyboard(challenge_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🤝 Open Challenge स्वीकारा", callback_data=f"bacc:{challenge_id}")],
        [InlineKeyboardButton("✖️ आव्हान रद्द करा", callback_data=f"bcancel:{challenge_id}")],
    ])


def battle_answer_keyboard(challenge_id: str, position: int, nonce: str) -> InlineKeyboardMarkup:
    prefix = f"bans:{challenge_id}:{position}:{nonce}"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("अ", callback_data=f"{prefix}:A"),
            InlineKeyboardButton("ब", callback_data=f"{prefix}:B"),
        ],
        [
            InlineKeyboardButton("क", callback_data=f"{prefix}:C"),
            InlineKeyboardButton("ड", callback_data=f"{prefix}:D"),
        ],
    ])


def battle_review_keyboard(challenge_id: str, position: int, total: int, nonce: str) -> InlineKeyboardMarkup:
    nav = []
    if position > 0:
        nav.append(InlineKeyboardButton("⬅️ मागचा प्रश्न", callback_data=f"brev:{challenge_id}:{position - 1}:{nonce}"))
    if position + 1 < total:
        nav.append(InlineKeyboardButton("पुढचा प्रश्न ➡️", callback_data=f"brev:{challenge_id}:{position + 1}:{nonce}"))
    rows = [nav] if nav else []
    rows.append([InlineKeyboardButton("↩️ निकालाकडे परत जा", callback_data=f"bresult:{challenge_id}:{nonce}")])
    return InlineKeyboardMarkup(rows)


def battle_confirm_keyboard(challenge_id: str, nonce: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "🚀 सामना सुरू करा", callback_data=f"bconfirm:{challenge_id}:{nonce}"
    )]])


def battle_player_result_keyboard(challenge_id: str, nonce: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "📖 माझी उत्तरे आणि स्पष्टीकरण", callback_data=f"brev:{challenge_id}:0:{nonce}"
    )]])


def format_battle_time(milliseconds: int) -> str:
    milliseconds = max(0, int(milliseconds))
    minutes, rest = divmod(milliseconds, 60_000)
    seconds, millis = divmod(rest, 1_000)
    return f"{minutes:02d}:{seconds:02d}.{millis // 10:02d}".translate(MARATHI_DIGITS)


def battle_lock(application: Application, challenge_id: str) -> asyncio.Lock:
    locks = application.bot_data.setdefault("battle_locks", {})
    return locks.setdefault(challenge_id, asyncio.Lock())


def render_battle_invite(challenge: dict[str, Any]) -> str:
    subject = subject_title(challenge.get("subject_slug"))
    count = marathi_number(challenge["question_count"])
    creator = esc(challenge["creator_name"])
    return (
        "╭━━━ <b>एमपीएससी कट्टा · बॅटल एरिना</b> ━━━╮\n"
        "⚔️ <b>नवीन Open Challenge!</b>\n\n"
        f"👤 Challenger: <b>{creator}</b>\n"
        f"📚 विषय: <b>{esc(subject)}</b>\n"
        f"🧩 प्रश्न: <b>{count}</b>\n"
        f"⏱ प्रत्येक प्रश्नासाठी वेळ: <b>{marathi_number(challenge.get('question_seconds', QUESTION_SECONDS))} सेकंद</b>\n\n"
        "दुसऱ्या सदस्याने फक्त Accept करायचे आहे. स्वीकारल्यानंतर challenger ला याच ग्रुपमध्ये Start confirmation मिळेल.\n"
        "पहिला स्वीकारणारा प्रतिस्पर्धी बनेल. आव्हान १० मिनिटांत स्वीकारले नाही तर ते संपेल."
    )


def render_battle_player_question(challenge_id: str, user_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    assert bank and battle_state
    battle = battle_state.get_challenge(challenge_id)
    player = battle_state.player(challenge_id, user_id)
    if not battle or battle["status"] != "active" or not player or player["status"] != "active":
        return None
    position = int(player["current_index"])
    row = bank.question(battle["question_ids"][position])
    if not row:
        raise BattleError("प्रश्नसंचात हा प्रश्न सापडला नाही.")
    remaining = max(0, math.ceil(float(player["question_deadline_at"] or time.time()) - time.time()))
    nonce = str(player.get("screen_nonce") or battle_state.rotate_player_screen_nonce(challenge_id, user_id) or "")
    subject = row.get("subject_name_mr") or subject_title(battle.get("subject_slug"))
    timer = f"⏱ <b>तुमच्यासाठी उरलेला वेळ: {marathi_number(remaining)} सेकंद</b>"
    if remaining <= 10:
        timer = f"🚨 <b>शेवटचे {marathi_number(remaining)} सेकंद!</b>"
    lines = [
        "╭━━━ <b>एमपीएससी कट्टा · तुमची बॅटल</b> ━━━╮",
        f"⚔️ <b>{esc(battle['creator_name'])} विरुद्ध {esc(battle['opponent_name'] or 'प्रतिस्पर्धी')}</b>",
        f"📚 विषय: <b>{esc(subject)}</b>",
        f"🧩 प्रश्न: <b>{marathi_number(position + 1)} / {marathi_number(battle['question_count'])}</b>",
        f"⏱ प्रत्येक प्रश्नाची मर्यादा: <b>{marathi_number(battle['question_seconds'])} सेकंद</b>",
        timer, "━━━━━━━━━━━━━━━━━━━━",
        esc(short(str(row.get("question_text_mr") or row.get("question_text_en") or "हा प्रश्न उपलब्ध नाही."), 1150)),
        "", option_lines(row), "",
        "<i>हा प्रश्न फक्त तुम्हाला दिसतो. तुम्ही उत्तर दिल्यावर तुमचा पुढचा प्रश्न लगेच सुरू होतो; प्रतिस्पर्ध्याची वाट पाहावी लागत नाही.</i>",
    ]
    return "\n".join(lines), battle_answer_keyboard(challenge_id, position, nonce)


def render_battle_player_result(challenge_id: str, user_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    assert battle_state
    battle = battle_state.get_challenge(challenge_id)
    player = battle_state.player(challenge_id, user_id)
    if not battle or not player or player["status"] != "finished":
        return None
    nonce = str(player.get("screen_nonce") or battle_state.rotate_player_screen_nonce(challenge_id, user_id) or "")
    lines = [
        "╭━━━ <b>तुमची बॅटल सबमिशन पूर्ण!</b> ━━━╮",
        f"✅ तुमचे गुण: <b>{marathi_number(player['correct_count'])} / {marathi_number(battle['question_count'])}</b>",
        f"⏱ तुमचा उत्तरवेळ: <b>{format_battle_time(player['total_time_ms'])}</b>",
    ]
    if battle["status"] == "completed":
        if battle["winner_id"] is None:
            lines.append("\n🤝 <b>सामना बरोबरीत सुटला.</b>")
        elif int(battle["winner_id"]) == int(user_id):
            lines.append("\n🏆 <b>तुम्ही सामना जिंकला!</b>")
        else:
            lines.append("\n🏁 <b>सामना पूर्ण. प्रतिस्पर्धी विजेता ठरला.</b>")
        lines.append("निकाल दोघांची सबमिशन पूर्ण झाल्यानंतर निश्चित झाला.")
    else:
        opponent = next((p for p in battle["players"] if int(p["user_id"]) != int(user_id)), None)
        lines.append(f"\n⏳ <b>{esc(opponent['display_name'] if opponent else 'प्रतिस्पर्धी')}</b> अजून खेळत आहे. तुमची सबमिशन सुरक्षित आहे.")
    lines.append("\nतुमचा निकाल आणि answer review group मध्ये फक्त तुम्हालाच दिसेल.")
    return "\n".join(lines), battle_player_result_keyboard(challenge_id, nonce)


def render_battle_result(challenge_id: str) -> str:
    assert battle_state
    battle = battle_state.result(challenge_id)
    if not battle:
        return "या लढतीचा निकाल अद्याप उपलब्ध नाही."
    players = battle["players"]
    if int(battle["winner_id"] or 0) == 0 or battle["winner_id"] is None:
        headline = "🤝 <b>लढत बरोबरीत सुटली!</b>"
        reason = "दोघांचे गुण आणि एकूण उत्तर देण्याचा वेळ समान आहे."
    else:
        winner = next((p for p in players if int(p["user_id"]) == int(battle["winner_id"])), None)
        headline = f"🏆 <b>विजेता: {esc(winner['display_name'] if winner else 'खेळाडू')}</b>"
        reason = (
            "दोघांचे गुण समान होते; कमी वेळ घेणारा खेळाडू विजयी ठरला."
            if battle["winner_reason"] == "time"
            else "जास्त बरोबर उत्तरे दिल्यामुळे विजय मिळाला."
        )

    lines = [
        "╭━━━ <b>बॅटल एरिनाचा अंतिम निकाल</b> ━━━╮",
        headline,
        f"<i>{reason}</i>",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    for player in players:
        lines.append(
            f"👤 <b>{esc(player['display_name'])}</b>\n"
            f"✅ गुण: <b>{marathi_number(player['correct_count'])} / {marathi_number(battle['question_count'])}</b>\n"
            f"⏱ उत्तर देण्याचा एकूण वेळ: <b>{format_battle_time(player['total_time_ms'])}</b>"
        )
    lines.extend([
        "━━━━━━━━━━━━━━━━━━━━",
        "निकाल: आधी बरोबर उत्तरांची संख्या, त्यानंतर प्रत्येक प्रश्नासाठी लागलेल्या वेळेची बेरीज. दोन्ही समान असल्यासच बरोबरी.",
    ])
    return "\n".join(lines)


def render_battle_review(challenge_id: str, position: int, user_id: int, nonce: str) -> tuple[str, InlineKeyboardMarkup]:
    assert bank and battle_state
    review = battle_state.answer_review_for_player(challenge_id, user_id, position)
    if not review:
        raise BattleError("तुमची सबमिशन पूर्ण झाल्यानंतरच स्वतःची उत्तरे पाहता येतील.")
    row = bank.question(review["question_id"])
    if not row:
        raise BattleError("प्रश्नसंचात हा प्रश्न सापडला नाही.")
    answer = review.get("player") or {}
    selected = answer.get("selected_option_key")
    correct = str(row.get("correct_option_key") or "").upper()
    status = "⚪ वेळेत उत्तर दिले नाही" if selected is None else (
        "✅ तुमचे उत्तर बरोबर" if answer.get("is_correct") == 1 else "❌ तुमचे उत्तर चुकले"
    )
    option_rows = []
    for key in "ABCD":
        marker = "✅" if key == correct else ("🔘" if key == str(selected).upper() else "▫️")
        option_rows.append(f"{marker} <b>{option_label(key)}.</b> {esc(short(str(row.get(f'option_{key.lower()}') or '—'), 230))}")
    correct_text = row.get(f"option_{correct.lower()}") if correct in "ABCD" else ""
    explanation = row.get("explanation_mr") or ""
    lines = [
        "╭━━━ <b>तुमच्या बॅटल उत्तरांचा आढावा</b> ━━━╮",
        f"🧩 प्रश्न {marathi_number(position + 1)} / {marathi_number(review['question_count'])}",
        f"<b>{status}</b>",
        esc(short(str(row.get("question_text_mr") or row.get("question_text_en") or ""), 1100)),
        "", *option_rows, "",
        f"<b>तुमचे उत्तर:</b> {option_label(selected) if selected else 'उत्तर दिले नाही'}",
        f"<b>योग्य उत्तर:</b> {option_label(correct)}. {esc(short(str(correct_text or ''), 320))}",
        f"<b>तुमचा वेळ:</b> {format_battle_time(answer.get('elapsed_ms', 0))}",
    ]
    if explanation:
        lines.extend(["", "<b>स्पष्टीकरण</b>", esc(short(str(explanation), 550))])
    return "\n".join(lines), battle_review_keyboard(
        challenge_id, position, int(review["question_count"]), nonce
    )


def render_public_battle_status(challenge: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup | None]:
    status = str(challenge["status"])
    if status == "pending":
        return render_battle_invite(challenge), battle_invite_keyboard(str(challenge["challenge_id"]))
    if status == "accepted":
        return (
            "⚔️ <b>Open Challenge स्वीकारले गेले!</b>\n\n"
            f"👤 Challenger: <b>{esc(challenge['creator_name'])}</b>\n"
            f"🤝 Opponent: <b>{esc(challenge.get('opponent_name') or 'खेळाडू')}</b>\n"
            "⏳ Challenger ला याच group मध्ये private Start confirmation मिळेल.\n"
            "दोन्ही खेळाडूंचे प्रश्न आणि timer वेगवेगळे दिसतील.",
            None,
        )
    if status == "active":
        return (
            "⚔️ <b>बॅटल सुरू झाली!</b>\n\n"
            f"👤 {esc(challenge['creator_name'])} विरुद्ध {esc(challenge.get('opponent_name') or 'प्रतिस्पर्धी')}\n"
            "दोन्ही खेळाडूंचे स्वतंत्र प्रश्न आणि timers सुरू आहेत.\n"
            "इतर सदस्यांना प्रश्न किंवा उत्तरे दिसणार नाहीत.",
            None,
        )
    if status == "completed":
        return render_battle_result(str(challenge["challenge_id"])), None
    if status in {"cancelled", "expired"}:
        return "हे खुले आव्हान रद्द झाले आहे किंवा त्याची वेळ संपली आहे.", None
    return "बॅटलची स्थिती उपलब्ध नाही.", None


async def ensure_battle_group_admin(bot, chat_id: int) -> bool:
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id, me.id)
        return str(member.status) in {"administrator", "creator"}
    except TelegramError:
        return False


async def edit_draft_ephemeral(
    application: Application,
    draft: dict[str, Any],
    user_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup,
) -> int:
    chat_id = int(draft["chat_id"])
    ephemeral_id = int(draft.get("menu_ephemeral_id") or 0)
    if ephemeral_id:
        try:
            await edit_group_ephemeral(application.bot, chat_id, user_id, ephemeral_id, text, reply_markup)
            return ephemeral_id
        except BadRequest:
            logger.info("Draft ephemeral menu expired; sending a fresh selector")
    new_id = await send_group_ephemeral(application.bot, chat_id, user_id, text, reply_markup)
    battle_state.set_draft_ephemeral_id(str(draft["draft_id"]), user_id, new_id)
    return new_id


async def edit_player_ephemeral(
    application: Application,
    challenge_id: str,
    user_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None,
) -> int:
    assert battle_state
    battle = battle_state.get_challenge(challenge_id)
    player = battle_state.player(challenge_id, user_id)
    if not battle or not player:
        raise BattleError("या बॅटलमधील खेळाडू सापडला नाही.")
    chat_id = int(battle["chat_id"])
    ephemeral_id = int(player.get("ephemeral_message_id") or 0)
    if ephemeral_id:
        try:
            await edit_group_ephemeral(application.bot, chat_id, user_id, ephemeral_id, text, reply_markup)
            return ephemeral_id
        except BadRequest:
            logger.info("Player ephemeral message expired; sending a fresh group-only screen")
    new_id = await send_group_ephemeral(application.bot, chat_id, user_id, text, reply_markup)
    battle_state.set_player_message_id(challenge_id, user_id, new_id)
    return new_id


async def publish_battle_screen(application: Application, challenge_id: str) -> None:
    """Edit only the public Open Challenge card; player feeds remain ephemeral."""
    assert battle_state
    battle = battle_state.get_challenge(challenge_id)
    if not battle or not battle.get("message_id"):
        return
    text, markup = render_public_battle_status(battle)
    try:
        await application.bot.edit_message_text(
            chat_id=int(battle["chat_id"]),
            message_id=int(battle["message_id"]),
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.info("बॅटल सार्वजनिक कार्ड बदलता आले नाही (%s): %s", challenge_id, exc)
    except TelegramError:
        logger.exception("बॅटल सार्वजनिक कार्ड अद्ययावत करता आली नाही: %s", challenge_id)


async def publish_battle_player_screen(application: Application, challenge_id: str, user_id: int) -> None:
    assert battle_state
    battle = battle_state.get_challenge(challenge_id)
    player = battle_state.player(challenge_id, user_id)
    if not battle or not player:
        return
    if player["status"] == "active":
        rendered = render_battle_player_question(challenge_id, user_id)
    elif player["status"] == "finished":
        rendered = render_battle_player_result(challenge_id, user_id)
    else:
        rendered = None
    if not rendered:
        return
    text, markup = rendered
    await edit_player_ephemeral(application, challenge_id, user_id, text, markup)


def schedule_battle_player_timer(application: Application, challenge_id: str, user_id: int) -> None:
    tasks = application.bot_data.setdefault("battle_timer_tasks", {})
    key = (challenge_id, int(user_id))
    current = tasks.get(key)
    if current and not current.done():
        return
    tasks[key] = application.create_task(
        battle_player_timer_loop(application, challenge_id, int(user_id)),
        name=f"mpsc-battle-player-timer-{challenge_id}-{user_id}",
    )


async def battle_player_timer_loop(application: Application, challenge_id: str, user_id: int) -> None:
    try:
        while True:
            assert battle_state
            battle = battle_state.get_challenge(challenge_id)
            player = battle_state.player(challenge_id, user_id)
            if not battle or not player:
                return
            if player["status"] == "active":
                if player.get("question_deadline_at") and time.time() >= float(player["question_deadline_at"]):
                    battle_state.advance_player_timeout(challenge_id, user_id)
                await publish_battle_player_screen(application, challenge_id, user_id)
            else:
                await publish_battle_player_screen(application, challenge_id, user_id)
                if battle["status"] == "completed":
                    for item in battle["players"]:
                        await publish_battle_player_screen(application, challenge_id, int(item["user_id"]))
                    await publish_battle_screen(application, challenge_id)
                return
            latest = battle_state.get_challenge(challenge_id)
            latest_player = battle_state.player(challenge_id, user_id)
            if not latest or latest["status"] == "completed":
                if latest:
                    for item in latest["players"]:
                        await publish_battle_player_screen(application, challenge_id, int(item["user_id"]))
                    await publish_battle_screen(application, challenge_id)
                return
            if not latest_player or latest_player["status"] != "active":
                return
            await asyncio.sleep(1)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("वैयक्तिक बॅटल timer मध्ये अडचण (%s/%s)", challenge_id, user_id)


def schedule_battle_timer(application: Application, challenge_id: str) -> None:
    assert battle_state
    battle = battle_state.get_challenge(challenge_id)
    if battle:
        for player in battle["players"]:
            if player["status"] == "active":
                schedule_battle_player_timer(application, challenge_id, int(player["user_id"]))
            elif player["status"] == "finished":
                application.create_task(
                    publish_battle_player_screen(application, challenge_id, int(player["user_id"])),
                    name=f"mpsc-battle-player-resume-{challenge_id}-{player['user_id']}",
                )


def cancel_battle_timer(application: Application, challenge_id: str) -> None:
    tasks = application.bot_data.setdefault("battle_timer_tasks", {})
    for key, task in list(tasks.items()):
        if isinstance(key, tuple) and key[0] == challenge_id:
            tasks.pop(key, None)
            if task and not task.done():
                task.cancel()


async def battle_expiry_loop(application: Application, challenge_id: str, expires_at: float) -> None:
    try:
        await asyncio.sleep(max(0.0, expires_at - time.time()))
        assert battle_state
        if battle_state.expire_pending_challenge(challenge_id):
            await publish_battle_screen(application, challenge_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("आव्हानाची मुदत संपवताना अडचण आली: %s", challenge_id)


def schedule_battle_expiry(application: Application, challenge_id: str, expires_at: float) -> None:
    tasks = application.bot_data.setdefault("battle_expiry_tasks", {})
    current = tasks.get(challenge_id)
    if current and not current.done():
        return
    tasks[challenge_id] = application.create_task(
        battle_expiry_loop(application, challenge_id, expires_at),
        name=f"mpsc-battle-expiry-{challenge_id}",
    )


def cancel_battle_expiry(application: Application, challenge_id: str) -> None:
    tasks = application.bot_data.setdefault("battle_expiry_tasks", {})
    task = tasks.pop(challenge_id, None)
    if task and not task.done():
        task.cancel()


async def publish_battle_screen(application: Application, challenge_id: str) -> None:
    """Update public challenge card only; never publish questions or answer review."""
    assert battle_state
    battle = battle_state.get_challenge(challenge_id)
    if not battle or not battle.get("message_id"):
        return
    text, markup = render_public_battle_status(battle)
    if battle["status"] == "accepted":
        url = await battle_bot_deep_link(application.bot, challenge_id)
        if url:
            markup = InlineKeyboardMarkup([[InlineKeyboardButton("🤖 दोन्ही खेळाडू: बॉटमध्ये /start उघडा", url=url)]])
    try:
        await application.bot.edit_message_text(
            chat_id=int(battle["chat_id"]), message_id=int(battle["message_id"]),
            text=text, parse_mode=ParseMode.HTML, reply_markup=markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.info("बॅटल सार्वजनिक कार्ड बदलता आले नाही (%s): %s", challenge_id, exc)
    except TelegramError:
        logger.exception("बॅटल सार्वजनिक कार्ड अद्ययावत करता आली नाही: %s", challenge_id)


async def publish_battle_player_screen(application: Application, challenge_id: str, user_id: int) -> None:
    assert battle_state
    battle = battle_state.get_challenge(challenge_id)
    player = battle_state.player(challenge_id, user_id)
    if not battle or not player:
        return
    if player["status"] == "active":
        rendered = render_battle_player_question(challenge_id, user_id)
    elif player["status"] == "finished":
        rendered = render_battle_player_result(challenge_id, user_id)
    else:
        rendered = None
    if not rendered:
        return
    text, markup = rendered
    message_id = player.get("message_id")
    try:
        if message_id:
            await application.bot.edit_message_text(chat_id=int(user_id), message_id=int(message_id),
                text=text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
        else:
            sent = await application.bot.send_message(chat_id=int(user_id), text=text, parse_mode=ParseMode.HTML,
                reply_markup=markup, disable_web_page_preview=True)
            battle_state.set_player_message_id(challenge_id, user_id, sent.message_id)
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.info("खाजगी बॅटल स्क्रीन बदलता आली नाही (%s/%s): %s", challenge_id, user_id, exc)
    except TelegramError:
        logger.exception("खाजगी बॅटल स्क्रीन पाठवता/बदलता आली नाही (%s/%s)", challenge_id, user_id)


def schedule_battle_player_timer(application: Application, challenge_id: str, user_id: int) -> None:
    tasks = application.bot_data.setdefault("battle_timer_tasks", {})
    key = (challenge_id, int(user_id))
    current = tasks.get(key)
    if current and not current.done():
        return
    tasks[key] = application.create_task(
        battle_player_timer_loop(application, challenge_id, int(user_id)),
        name=f"mpsc-battle-player-timer-{challenge_id}-{user_id}",
    )


async def battle_player_timer_loop(application: Application, challenge_id: str, user_id: int) -> None:
    try:
        while True:
            assert battle_state
            battle = battle_state.get_challenge(challenge_id)
            player = battle_state.player(challenge_id, user_id)
            if not battle or not player:
                return
            if player["status"] == "active":
                if player.get("question_deadline_at") and time.time() >= float(player["question_deadline_at"]):
                    battle_state.advance_player_timeout(challenge_id, user_id)
                await publish_battle_player_screen(application, challenge_id, user_id)
            else:
                await publish_battle_player_screen(application, challenge_id, user_id)
                if battle["status"] == "completed":
                    for item in battle["players"]:
                        await publish_battle_player_screen(application, challenge_id, int(item["user_id"]))
                    await publish_battle_screen(application, challenge_id)
                return
            latest = battle_state.get_challenge(challenge_id)
            latest_player = battle_state.player(challenge_id, user_id)
            if not latest or latest["status"] == "completed":
                if latest:
                    for item in latest["players"]:
                        await publish_battle_player_screen(application, challenge_id, int(item["user_id"]))
                    await publish_battle_screen(application, challenge_id)
                return
            if not latest_player or latest_player["status"] != "active":
                return
            await asyncio.sleep(1)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("वैयक्तिक बॅटल timer मध्ये अडचण (%s/%s)", challenge_id, user_id)


def schedule_battle_timer(application: Application, challenge_id: str) -> None:
    assert battle_state
    battle = battle_state.get_challenge(challenge_id)
    if battle:
        for player in battle["players"]:
            if player["status"] == "active":
                schedule_battle_player_timer(application, challenge_id, int(player["user_id"]))


def cancel_battle_timer(application: Application, challenge_id: str) -> None:
    tasks = application.bot_data.setdefault("battle_timer_tasks", {})
    for key, task in list(tasks.items()):
        if isinstance(key, tuple) and key[0] == challenge_id:
            tasks.pop(key, None)
            if task and not task.done():
                task.cancel()


async def battle_expiry_loop(application: Application, challenge_id: str, expires_at: float) -> None:
    try:
        await asyncio.sleep(max(0.0, expires_at - time.time()))
        assert battle_state
        if battle_state.expire_pending_challenge(challenge_id):
            await publish_battle_screen(application, challenge_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("आव्हानाची मुदत संपवताना अडचण आली: %s", challenge_id)


def schedule_battle_expiry(application: Application, challenge_id: str, expires_at: float) -> None:
    tasks = application.bot_data.setdefault("battle_expiry_tasks", {})
    current = tasks.get(challenge_id)
    if current and not current.done():
        return
    tasks[challenge_id] = application.create_task(
        battle_expiry_loop(application, challenge_id, expires_at),
        name=f"mpsc-battle-expiry-{challenge_id}",
    )


def cancel_battle_expiry(application: Application, challenge_id: str) -> None:
    tasks = application.bot_data.setdefault("battle_expiry_tasks", {})
    task = tasks.pop(challenge_id, None)
    if task and not task.done():
        task.cancel()


async def ensure_battle_group_admin(bot, chat_id: int) -> bool:
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id, me.id)
        return str(member.status) in {"administrator", "creator"}
    except TelegramError:
        return False


async def edit_draft_ephemeral(
    application: Application,
    draft: dict[str, Any],
    user_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup,
) -> int:
    chat_id = int(draft["chat_id"])
    ephemeral_id = int(draft.get("menu_ephemeral_id") or 0)
    if ephemeral_id:
        try:
            await edit_group_ephemeral(application.bot, chat_id, user_id, ephemeral_id, text, reply_markup)
            return ephemeral_id
        except BadRequest:
            logger.info("Draft ephemeral menu expired; sending a fresh selector")
    new_id = await send_group_ephemeral(application.bot, chat_id, user_id, text, reply_markup)
    battle_state.set_draft_ephemeral_id(str(draft["draft_id"]), user_id, new_id)
    return new_id


async def edit_player_ephemeral(
    application: Application,
    challenge_id: str,
    user_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None,
) -> int:
    assert battle_state
    battle = battle_state.get_challenge(challenge_id)
    player = battle_state.player(challenge_id, user_id)
    if not battle or not player:
        raise BattleError("या बॅटलमधील खेळाडू सापडला नाही.")
    chat_id = int(battle["chat_id"])
    ephemeral_id = int(player.get("ephemeral_message_id") or 0)
    if ephemeral_id:
        try:
            await edit_group_ephemeral(application.bot, chat_id, user_id, ephemeral_id, text, reply_markup)
            return ephemeral_id
        except BadRequest:
            logger.info("Player ephemeral message expired; sending a fresh group-only screen")
    new_id = await send_group_ephemeral(application.bot, chat_id, user_id, text, reply_markup)
    battle_state.set_player_message_id(challenge_id, user_id, new_id)
    return new_id


async def create_player_ephemeral_prompt(
    application: Application,
    challenge_id: str,
    user_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    rotate_nonce: bool = False,
) -> bool:
    assert battle_state
    if rotate_nonce:
        battle_state.rotate_player_screen_nonce(challenge_id, user_id)
    try:
        await edit_player_ephemeral(application, challenge_id, user_id, text, reply_markup)
        return True
    except TelegramError:
        logger.exception("ग्रुपमधील ephemeral सूचना पाठवता आली नाही (%s/%s)", challenge_id, user_id)
        return False


async def send_accepted_waiting_prompt(application: Application, challenge: dict[str, Any]) -> None:
    opponent_id = int(challenge["opponent_id"])
    await create_player_ephemeral_prompt(
        application,
        str(challenge["challenge_id"]),
        opponent_id,
        "✅ <b>तुम्ही Open Challenge स्वीकारले आहे.</b>\n\n"
        "⏳ Challenger च्या Start confirmation ची वाट पाहा.\n"
        "तुमचे प्रश्न या ग्रुपमध्ये फक्त तुम्हालाच दिसतील.",
    )


async def send_challenger_confirm_prompt(application: Application, challenge: dict[str, Any]) -> None:
    challenge_id = str(challenge["challenge_id"])
    creator_id = int(challenge["creator_id"])
    nonce = battle_state.rotate_player_screen_nonce(challenge_id, creator_id)
    if not nonce:
        return
    await create_player_ephemeral_prompt(
        application,
        challenge_id,
        creator_id,
        "✅ <b>तुमचे Open Challenge स्वीकारले गेले!</b>\n\n"
        f"🤝 प्रतिस्पर्धी: <b>{esc(challenge.get('opponent_name') or 'खेळाडू')}</b>\n"
        "दोघांची स्वतंत्र प्रश्नपत्रिका सुरू करण्यासाठी खाली confirm करा.",
        battle_confirm_keyboard(challenge_id, nonce),
    )


async def battle_resume_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    if not chat or not user or not message or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        if message:
            await message.reply_text("/bresume हा आदेश बॅटलच्या ग्रुपमध्ये वापरा.")
        return
    if not battle_state:
        await message.reply_text("बॅटल सेवा उपलब्ध नाही.")
        return
    if not await ensure_battle_group_admin(context.bot, chat.id):
        await message.reply_text("बॉटला या ग्रुपमध्ये administrator बनवा.")
        return

    resumed = False
    for challenge in battle_state.active_challenges():
        if not challenge or int(challenge["chat_id"]) != int(chat.id):
            continue
        player = battle_state.player(str(challenge["challenge_id"]), user.id)
        if player and player["status"] in {"active", "finished"}:
            await publish_battle_player_screen(context.application, str(challenge["challenge_id"]), user.id)
            schedule_battle_player_timer(context.application, str(challenge["challenge_id"]), user.id)
            resumed = True

    for pending in battle_state.pending_challenges():
        challenge = battle_state.get_challenge(str(pending["challenge_id"]))
        if not challenge or int(challenge["chat_id"]) != int(chat.id) or challenge["status"] != "accepted":
            continue
        if int(challenge["creator_id"]) == int(user.id):
            await send_challenger_confirm_prompt(context.application, challenge)
            resumed = True
        elif int(challenge["opponent_id"] or 0) == int(user.id):
            await send_accepted_waiting_prompt(context.application, challenge)
            resumed = True

    if not resumed:
        await message.reply_text("या ग्रुपमध्ये तुमची कोणतीही सुरू किंवा प्रतीक्षेत असलेली बॅटल नाही.")


async def resume_accepted_battle(application: Application, challenge_id: str) -> None:
    assert battle_state
    challenge = battle_state.get_challenge(challenge_id)
    if not challenge or challenge["status"] != "accepted":
        return
    await send_accepted_waiting_prompt(application, challenge)
    await send_challenger_confirm_prompt(application, challenge)


async def battle_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    message = update.effective_message
    user = update.effective_user
    sender_chat = message.sender_chat if message else None
    anonymous_group_command = bool(
        chat
        and sender_chat
        and int(sender_chat.id) == int(chat.id)
        and chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}
    )
    if not chat or not battle_state or (not user and not anonymous_group_command):
        return
    if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await update.effective_message.reply_text(
            "ग्रुपमध्ये /battle वापरून आव्हान तयार करा. चॅनेलसाठी बॉटला प्रशासक करून वैयक्तिक संदेशातून /battlepanel @channel वापरा."
        )
        return
    draft_id = battle_state.create_draft(
        user.id if user else 0,
        (user.full_name or user.first_name or "खेळाडू") if user else "अनामिक प्रशासक",
        chat.id,
        str(chat.type),
        anonymous_creator=anonymous_group_command,
    )
    instructions = (
        "⚔️ <b>नवीन खुली बॅटल तयार करा</b>\n\nप्रथम विषय, नंतर प्रत्येक प्रश्नासाठी वेळ आणि शेवटी ५, १० किंवा १५ प्रश्न निवडा. प्रतिस्पर्धी फक्त आव्हान स्वीकारेल."
    )
    if anonymous_group_command:
        instructions += "\n\n<i>तुम्ही अनामिक प्रशासक म्हणून हा आदेश पाठवला आहे. पहिल्यांदा विषय निवडणारा सदस्य या आव्हानाचा निर्माता बनेल. कृपया सुरुवातीचा विषय बटण तुम्हीच दाबा.</i>"
    await update.effective_message.reply_text(
        instructions,
        parse_mode=ParseMode.HTML,
        reply_markup=battle_subject_keyboard(draft_id),
    )


async def battlepanel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not user or not private_only(update):
        if message:
            await message.reply_text("ही आज्ञा बॉटच्या वैयक्तिक संदेशात वापरा: /battlepanel @channelusername")
        return
    if not context.args:
        await message.reply_text(
            "वापर: /battlepanel @channelusername\n\nचॅनेलमध्ये बॅटल पॅनेल लावण्यासाठी तुम्ही त्या चॅनेलचे प्रशासक असणे आणि बॉटला पोस्ट करण्याची परवानगी असणे आवश्यक आहे."
        )
        return
    try:
        channel = await context.bot.get_chat(context.args[0])
        if channel.type != ChatType.CHANNEL:
            await message.reply_text("दिलेला पत्ता टेलिग्राम चॅनेलचा नाही.")
            return
        actor = await context.bot.get_chat_member(channel.id, user.id)
        if str(actor.status) not in {"administrator", "creator"}:
            await message.reply_text("बॅटल पॅनेल लावण्यासाठी तुम्ही त्या चॅनेलचे प्रशासक असणे आवश्यक आहे.")
            return
        bot_user = await context.bot.get_me()
        bot_member = await context.bot.get_chat_member(channel.id, bot_user.id)
        if str(bot_member.status) not in {"administrator", "creator"} or not bool(
            getattr(bot_member, "can_post_messages", str(bot_member.status) == "creator")
        ):
            await message.reply_text("प्रथम बॉटला चॅनेलमध्ये प्रशासक करा आणि संदेश पाठवण्याची परवानगी द्या.")
            return
        await context.bot.send_message(
            chat_id=channel.id,
            text=(
                "╭━━━ <b>एमपीएससी कट्टा · बॅटल एरिना</b> ━━━╮\n"
                "⚔️ <b>तुमच्या ज्ञानाची स्पर्धा करा!</b>\n\n"
                "खालील बटण दाबून विषय, प्रत्येक प्रश्नाचा वेळ (३० / ४५ / ६० सेकंद) आणि ५ / १० / १५ प्रश्न निवडा. चॅनेलमधील दुसरा सदस्य फक्त खुले आव्हान स्वीकारेल.\n"
                "प्रत्येक खेळाडूला स्वतंत्र private प्रश्नपत्रिका, स्वतंत्र timer आणि progress मिळेल. स्वीकारल्यानंतर challenger च्या confirm वर सामना सुरू होईल."
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=battle_panel_keyboard(channel.id),
        )
        await message.reply_text("✅ या चॅनेलमध्ये बॅटल पॅनेल लावले आहे.")
    except TelegramError as exc:
        logger.info("बॅटल पॅनेल तयार करता आले नाही: %s", exc)
        await message.reply_text(
            "चॅनेल उघडता आले नाही. चॅनेलचा username तपासा आणि बॉटला प्रशासक म्हणून जोडा."
        )


async def handle_battle_callback(query, context: ContextTypes.DEFAULT_TYPE, user) -> None:
    assert bank and battle_state
    data = query.data or ""
    message = query.message
    chat = message.chat if message else None
    if not message or not chat:
        await query.answer("ही बॅटल स्क्रीन उपलब्ध नाही.", show_alert=True)
        return

    if data.startswith("bpanel:"):
        try:
            expected_chat_id = int(data.split(":", 1)[1])
        except ValueError:
            await query.answer("चॅनेलची माहिती योग्य नाही.", show_alert=True)
            return
        if chat.type != ChatType.CHANNEL or chat.id != expected_chat_id:
            await query.answer("हे बॅटल पॅनेल या चॅनेलसाठी नाही.", show_alert=True)
            return
        if not await channel_member_verified(context.bot, chat.id, user.id):
            await query.answer("हे आव्हान स्वीकारण्यासाठी तुम्ही या चॅनेलचे सदस्य असणे आवश्यक आहे.", show_alert=True)
            return
        draft_id = battle_state.create_draft(
            user.id,
            user.full_name or user.first_name or "खेळाडू",
            chat.id,
            str(chat.type),
        )
        await query.answer("विषय निवडा.")
        await context.bot.send_message(
            chat_id=chat.id,
            text=f"⚔️ <b>{esc(user.full_name or 'खेळाडू')}</b>, तुमच्या आव्हानासाठी विषय निवडा.",
            parse_mode=ParseMode.HTML,
            reply_markup=battle_subject_keyboard(draft_id),
        )
        return

    if data.startswith("bsub:"):
        _, draft_id, slug = data.split(":", 2)
        draft = battle_state.draft(draft_id)
        if draft and bool(draft.get("anonymous_creator")):
            battle_state.claim_anonymous_draft(
                draft_id,
                user.id,
                user.full_name or user.first_name or "खेळाडू",
            )
            draft = battle_state.draft(draft_id)
        if not draft or int(draft["creator_id"]) != int(user.id):
            await query.answer("हे निवड करण्याचे पॅनेल दुसऱ्या सदस्यासाठी आहे. अनामिक आदेश असल्यास पहिल्यांदा विषय निवडणारा सदस्यच निर्माता बनतो.", show_alert=True)
            return
        if slug != "all" and slug not in {item["slug"] for item in bank.subjects()}:
            await query.answer("हा विषय उपलब्ध नाही.", show_alert=True)
            return
        subject_slug = None if slug == "all" else slug
        if not battle_state.set_draft_subject(draft_id, user.id, subject_slug):
            await query.answer("या निवडीची वेळ संपली. पुन्हा आव्हान तयार करा.", show_alert=True)
            return
        title = subject_title(subject_slug)
        await query.answer()
        await query.edit_message_text(
            f"📚 <b>{esc(title)}</b>\n\nप्रत्येक प्रश्नासाठी किती वेळ हवा?",
            parse_mode=ParseMode.HTML,
            reply_markup=battle_time_keyboard(draft_id),
        )
        return

    if data.startswith("btime:"):
        _, draft_id, raw_seconds = data.split(":", 2)
        draft = battle_state.draft(draft_id)
        if not draft or int(draft["creator_id"]) != int(user.id):
            await query.answer("हे निवड करण्याचे पॅनेल दुसऱ्या सदस्यासाठी आहे.", show_alert=True)
            return
        try:
            seconds = int(raw_seconds)
        except ValueError:
            await query.answer("वेळेची निवड योग्य नाही.", show_alert=True)
            return
        if seconds not in ALLOWED_QUESTION_SECONDS:
            await query.answer("३०, ४५ किंवा ६० सेकंद निवडा.", show_alert=True)
            return
        if not battle_state.set_draft_question_seconds(draft_id, user.id, seconds):
            await query.answer("या निवडीची वेळ संपली. पुन्हा आव्हान तयार करा.", show_alert=True)
            return
        await query.answer(f"प्रत्येक प्रश्नासाठी {seconds} सेकंद निवडले.")
        await query.edit_message_text(
            f"⏱ प्रत्येक प्रश्नासाठी वेळ: <b>{marathi_number(seconds)} सेकंद</b>\n\nया बॅटलमध्ये किती प्रश्न हवेत?",
            parse_mode=ParseMode.HTML,
            reply_markup=battle_length_keyboard(draft_id),
        )
        return

    if data.startswith("blen:"):
        _, draft_id, raw_count = data.split(":", 2)
        draft = battle_state.draft(draft_id)
        if not draft or int(draft["creator_id"]) != int(user.id):
            await query.answer("हे निवड करण्याचे पॅनेल दुसऱ्या सदस्यासाठी आहे.", show_alert=True)
            return
        count = int(raw_count)
        if count not in {5, 10, 15}:
            await query.answer("५, १० किंवा १५ प्रश्न निवडा.", show_alert=True)
            return
        ids = bank.sample_question_ids(draft["subject_slug"], count)
        if len(ids) != count:
            await query.answer("या विषयासाठी पुरेसे वेगवेगळे प्रश्न उपलब्ध नाहीत.", show_alert=True)
            return
        challenge_id = battle_state.create_challenge(
            draft_id, user.id, ids, count
        )
        challenge = battle_state.get_challenge(challenge_id)
        if not challenge:
            await query.answer("आव्हान तयार करता आले नाही.", show_alert=True)
            return
        bot_url = await battle_bot_deep_link(context.bot, challenge_id)
        text = render_battle_invite(challenge)
        await query.answer("Open Challenge तयार झाले!")
        battle_state.set_message_id(challenge_id, message.message_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML,
            reply_markup=battle_invite_keyboard(challenge_id, bot_url), disable_web_page_preview=True)
        creator_ready = await notify_player_battle_ready(context.application, challenge_id, user.id,
            "✅ <b>तुमचे Open Challenge ग्रुपमध्ये पाठवले आहे.</b>\n\nआता प्रतिस्पर्ध्याची वाट पाहा. स्वीकारल्यानंतर तुम्हाला सामना सुरू करण्यासाठी confirm करावे लागेल.")
        if not creator_ready:
            logger.info("Challenger %s has not opened the bot in private yet", user.id)
        schedule_battle_expiry(
            context.application,
            challenge_id,
            float(challenge["created_at"]) + CHALLENGE_TTL_SECONDS,
        )
        return

    if data.startswith("bcancel:"):
        challenge_id = data.split(":", 1)[1]
        battle = battle_state.get_challenge(challenge_id)
        if not battle or int(battle["creator_id"]) != int(user.id):
            await query.answer("हे आव्हान रद्द करण्याचा अधिकार तुमच्याकडे नाही.", show_alert=True)
            return
        if not battle_state.cancel_challenge(challenge_id, user.id):
            await query.answer("हे आव्हान आधीच स्वीकारले गेले आहे किंवा संपले आहे.", show_alert=True)
            return
        cancel_battle_expiry(context.application, challenge_id)
        await query.answer("आव्हान रद्द केले.")
        await publish_battle_screen(context.application, challenge_id)
        return

    if data.startswith("bacc:"):
        challenge_id = data.split(":", 1)[1]
        battle = battle_state.get_challenge(challenge_id)
        if not battle:
            await query.answer("हे आव्हान सापडले नाही.", show_alert=True); return
        if int(battle["chat_id"]) != int(chat.id) or int(battle["message_id"] or 0) != int(message.message_id):
            await query.answer("ही आव्हानाची जुनी किंवा दुसऱ्या ग्रुपमधील लिंक आहे.", show_alert=True); return
        if battle["chat_type"] == "channel" and not await channel_member_verified(context.bot, chat.id, user.id):
            await query.answer("आव्हान स्वीकारण्यासाठी चॅनेलचे सदस्य असणे आवश्यक आहे.", show_alert=True); return
        outcome = battle_state.accept_challenge(challenge_id, user.id, user.full_name or user.first_name or "खेळाडू")
        if not outcome["accepted"]:
            messages = {"self":"तुम्ही स्वतःचे आव्हान स्वीकारू शकत नाही.","expired":"या आव्हानाची वेळ संपली आहे.",
                "accepted":"हे आव्हान आधीच स्वीकारले गेले आहे.","active":"ही बॅटल आधीच सुरू झाली आहे.",
                "completed":"ही लढत पूर्ण झाली आहे.","cancelled":"हे आव्हान रद्द केले आहे."}
            await query.answer(messages.get(outcome["reason"],"हे आव्हान स्वीकारता येत नाही."),show_alert=True); return
        cancel_battle_expiry(context.application,challenge_id)
        accepted=battle_state.get_challenge(challenge_id)
        schedule_battle_expiry(context.application,challenge_id,float(accepted["accepted_at"])+CHALLENGE_TTL_SECONDS)
        opponent_ready=await notify_player_battle_ready(context.application,challenge_id,user.id,
            "✅ <b>तुम्ही Open Challenge स्वीकारले आहे.</b>\n\nआता challenger सामना सुरू करण्यासाठी confirm करेल. तोपर्यंत private chat मध्ये प्रतीक्षा करा.")
        if not opponent_ready:
            await query.answer("स्वीकारले! Group मधील Open Challenge कार्डवरचा bot link उघडून /start करा.")
        else:
            await query.answer("स्वीकारले! Challenger च्या start confirmation ची वाट पाहा.")
        await publish_battle_screen(context.application,challenge_id)
        if not await send_challenger_confirm_prompt(context.application,accepted):
            logger.info("Challenger %s needs private /start for battle %s",accepted["creator_id"],challenge_id)
        return

    if data.startswith("bconfirm:"):
        challenge_id=data.split(":",1)[1]
        if not private_only(update) or int(chat.id)!=int(user.id):
            await query.answer("सामना फक्त बॉटच्या private chat मधून सुरू करता येईल.",show_alert=True); return
        challenge=battle_state.get_challenge(challenge_id)
        if not challenge or int(challenge["creator_id"])!=int(user.id):
            await query.answer("फक्त challenger सामना सुरू करू शकतो.",show_alert=True); return
        battle_state.set_player_ready(challenge_id,user.id,True)
        started,reason=await start_private_battle(context.application,challenge_id,user.id)
        if not started:
            message="दोन्ही खेळाडूंनी बॉटमध्ये /start उघडणे आवश्यक आहे. Group challenge card वरील bot link opponent ला पाठवा." if reason=="not_ready" else f"सामना सुरू करता आला नाही: {reason}"
            await query.answer(message,show_alert=True); return
        await query.answer("सामना सुरू झाला! तुमची स्वतंत्र प्रश्नपत्रिका private chat मध्ये उघडली.")
        return

    if data.startswith("bans:"):
        _,challenge_id,raw_position,selected=data.split(":",3)
        if not private_only(update) or int(chat.id)!=int(user.id):
            await query.answer("प्रश्नांची उत्तरे फक्त तुमच्या वैयक्तिक बॉट चॅटमध्ये देता येतील.",show_alert=True); return
        position=int(raw_position)
        async with battle_lock(context.application,challenge_id):
            battle=battle_state.get_challenge(challenge_id)
            player=battle_state.player(challenge_id,user.id)
            if not battle or not player:
                await query.answer("या बॅटलमध्ये तुम्ही खेळाडू नाही.",show_alert=True); return
            if battle["status"]!="active":
                await query.answer("ही बॅटल सुरू नाही किंवा पूर्ण झाली आहे.",show_alert=True); return
            if player["status"]!="active":
                await query.answer("तुमची बॅटल सबमिशन आधीच पूर्ण झाली आहे.",show_alert=True); return
            if int(player["message_id"] or 0)!=int(message.message_id):
                await query.answer("ही तुमची जुनी प्रश्न स्क्रीन आहे. नवीन private स्क्रीन उघडा.",show_alert=True); return
            if position!=int(player["current_index"]):
                await query.answer("हा जुना प्रश्न आहे. तुमचा सध्याचा प्रश्न उघडा.",show_alert=True)
                await publish_battle_player_screen(context.application,challenge_id,user.id); return
            row=bank.question(battle["question_ids"][position])
            if not row:
                await query.answer("प्रश्नसंचात हा प्रश्न सापडला नाही.",show_alert=True); return
            outcome=battle_state.record_player_answer(challenge_id,user.id,position,selected,
                selected==str(row.get("correct_option_key") or "").upper())
            if not outcome["accepted"]:
                msgs={"not_player":"या बॅटलमध्ये तुम्ही खेळाडू नाही.","duplicate":"तुमचे उत्तर आधीच नोंदवले आहे.",
                    "stale_question":"हा जुना प्रश्न आहे.","already_finished":"तुमची बॅटल पूर्ण झाली आहे.",
                    "question_expired":"या प्रश्नाची वेळ संपली आहे."}
                await query.answer(msgs.get(outcome["reason"],"उत्तर स्वीकारता आले नाही."),show_alert=True)
                if outcome["reason"]=="question_expired": battle_state.advance_player_timeout(challenge_id,user.id)
                await publish_battle_player_screen(context.application,challenge_id,user.id); return
            await query.answer("तुमचे उत्तर जतन झाले. तुमचा पुढचा प्रश्न सुरू होत आहे.")
            await publish_battle_player_screen(context.application,challenge_id,user.id)
            latest=battle_state.get_challenge(challenge_id)
            if latest and latest["status"]=="completed":
                cancel_battle_timer(context.application,challenge_id)
                for p in latest["players"]:
                    await publish_battle_player_screen(context.application,challenge_id,int(p["user_id"]))
                await publish_battle_screen(context.application,challenge_id)
            else:
                schedule_battle_timer(context.application,challenge_id)
        return

    if data.startswith("brev:"):
        if not private_only(update) or int(chat.id)!=int(user.id):
            await query.answer("उत्तरांचा आढावा फक्त तुमच्या private chat मध्ये उपलब्ध आहे.",show_alert=True); return
        _,challenge_id,raw_position=data.split(":",2)
        try:
            text,markup=render_battle_review(challenge_id,int(raw_position),user.id)
        except (BattleError,ValueError):
            await query.answer("तुमची सबमिशन पूर्ण झाल्यानंतरच स्वतःची उत्तरे पाहता येतील.",show_alert=True); return
        await query.answer()
        await query.edit_message_text(text,parse_mode=ParseMode.HTML,reply_markup=markup,disable_web_page_preview=True)
        return

    if data.startswith("bresult:"):
        if not private_only(update) or int(chat.id)!=int(user.id):
            await query.answer("वैयक्तिक निकाल फक्त private chat मध्ये दिसेल.",show_alert=True); return
        challenge_id=data.split(":",1)[1]
        rendered=render_battle_player_result(challenge_id,user.id)
        if not rendered:
            await query.answer("तुमचा निकाल अद्याप उपलब्ध नाही.",show_alert=True); return
        text,markup=rendered
        await query.answer()
        await query.edit_message_text(text,parse_mode=ParseMode.HTML,reply_markup=markup,disable_web_page_preview=True)
        return

    await query.answer("ही बॅटल कृती ओळखता आली नाही.", show_alert=True)



async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
    await handle_battle_start_payload(update, context, user)

async def subjects_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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

async def quiz_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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

async def show_score(send_callable, user_id: int) -> None:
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


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not private_only(update):
        await send_private_notice(update)
        return
    await update.effective_message.reply_text(
        "<b>एमपीएससी कट्टा — मदत</b>\n\n"
        "/start — मुख्य मेनू उघडा\n"
        "/subjects — विषय पाहा\n"
        "/quiz — नवीन सराव चाचणी सुरू करा\n"
        "/battle — ग्रुपमध्ये बॅटलचे आव्हान द्या\n"
        "/score — तुमची प्रगती पाहा\n"
        "/cancel — सुरू असलेली चाचणी रद्द करा\n"
        "/help — ही मदत पाहा\n\n"
        "विषय निवडल्यानंतर प्रश्नांची संख्या ठरवा. प्रत्येक प्रश्नासाठी एक मिनिट याप्रमाणे संपूर्ण चाचणीसाठी वेळ मिळतो.\n"
        "५ प्रश्न = ५ मिनिटे, १० प्रश्न = १० मिनिटे, २० प्रश्न = २० मिनिटे आणि ३० प्रश्न = ३० मिनिटे. प्रत्येक प्रश्नासाठी वेगळा वेळ नसतो.\n"
        "तुम्ही दिलेले प्रत्येक उत्तर लगेच जतन होते. हवे तेव्हा चाचणी पूर्ण करू शकता. वेळ संपल्यावर चाचणी आपोआप पूर्ण होते.\n\n"
        "तुमचा Telegram खाते क्रमांक, नाव, निवडलेली उत्तरे आणि चाचणीचे निकाल या बॉटच्या स्थानिक डेटाबेसमध्ये जतन होतात. प्रश्नांचा मूळ डेटाबेस बदलला जात नाही.\n\n"
        "ग्रुपमध्ये /battle वापरून खुले आव्हान तयार करा. आव्हानकर्ता विषय, प्रत्येक प्रश्नासाठी ३० / ४५ / ६० सेकंद आणि ५ / १० / १५ प्रश्न निवडतो. दुसरा सदस्य फक्त खुले आव्हान स्वीकारतो. चॅनेलमध्ये प्रशासकाने बॉटला पोस्ट परवानगी देऊन वैयक्तिक संदेशातून /battlepanel @channelusername वापरावे.\n"
        "स्वीकारल्यानंतर दोन्ही खेळाडूंनी बॉटच्या private chat मध्ये /start करणे आवश्यक आहे. Challenger ने सामना सुरू करा confirm केल्यावर दोघांची स्वतंत्र private प्रश्नपत्रिका सुरू होते.\n"
        "दोघांना समान प्रश्नांचा संच आणि क्रम मिळतो; मात्र प्रत्येकाचा current question, timer आणि progress स्वतंत्र असतो. एकाने उत्तर दिले किंवा वेळ संपली तरी दुसऱ्याची चाचणी थांबत नाही.\n"
        "प्रत्येक खेळाडू स्वतःची सबमिशन पूर्ण केल्यानंतर स्वतःची उत्तरे आणि स्पष्टीकरण फक्त private chat मध्ये पाहू शकतो. ग्रुपमध्ये प्रश्न किंवा answer review दिसत नाही.\n"
        "अंतिम निकाल दोघे पूर्ण झाल्यावरच ठरतो. गुण समान असल्यास कमी एकूण उत्तरवेळ जिंकतो.\n\n"
        "टीप: डेटाबेसची रचना आणि उत्तरांचे पर्याय तपासलेले असले तरी प्रत्येक उत्तराची MPSC च्या अधिकृत अंतिम उत्तरतालिकेशी स्वतंत्र पडताळणी झालेली असेलच असे नाही.",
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
    data = query.data or ""
    if data.startswith(("bpanel:", "bsub:", "btime:", "blen:", "bacc:", "bconfirm:", "bcancel:", "bans:", "brev:", "bresult:")):
        try:
            await handle_battle_callback(query, context, user)
        except Exception:
            logger.exception("बॅटल बटण हाताळताना अडचण आली")
            try:
                await query.answer("काही अडचण आली. कृपया पुन्हा प्रयत्न करा.", show_alert=True)
            except TelegramError:
                pass
        return
    if not private_only(update):
        await query.answer("कृपया हा बॉट वैयक्तिक संदेशात वापरा.", show_alert=True)
        return
    assert bank and state
    state.touch_user(user.id, user.username or "", user.first_name or "")
    await query.answer()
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
                raise BankError("जतन केलेली चाचणी पुन्हा उघडता आली नाही.")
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
                    raise BankError("पुढचा प्रश्न उघडता आला नाही.")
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
                raise BankError("पुढचा प्रश्न उघडता आला नाही.")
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
    global bank, state, battle_state
    bank = QuestionBank(DB_PATH)
    state = BotState(STATE_PATH)
    battle_state = BattleState(STATE_PATH)
    logger.info(
        "प्रश्नसंच तयार आहे: %s | विषय=%d | प्रश्न=%d",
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

    for battle in battle_state.active_challenges():
        if battle and battle["status"] == "active":
            schedule_battle_timer(application, str(battle["challenge_id"]))

    for pending in battle_state.pending_challenges():
        schedule_battle_expiry(
            application,
            str(pending["challenge_id"]),
            float(pending["expires_at"]),
        )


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
        application.add_handler(CommandHandler("battle", battle_cmd))
        application.add_handler(CommandHandler("battlepanel", battlepanel_cmd))
        application.add_handler(CommandHandler("score", score_cmd))
        application.add_handler(CommandHandler("help", help_cmd))
        application.add_handler(CommandHandler("cancel", cancel_cmd))
        application.add_handler(CallbackQueryHandler(on_callback))
        logger.info("एमपीएससी कट्टा बॉट सुरू होत आहे")
        application.run_polling(allowed_updates=["message", "callback_query"])
    except BankError as exc:
        raise SystemExit(f"प्रश्नसंच तपासणी अयशस्वी: {exc}") from exc
    except TelegramError as exc:
        raise SystemExit(f"Telegram सेवेत त्रुटी: {exc}") from exc


if __name__ == "__main__":
    main()
