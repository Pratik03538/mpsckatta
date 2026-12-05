from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from telegram import Bot
from telegram.constants import ChatType
from telegram.error import TelegramError


BOT_DIR = Path(__file__).resolve().parent
ROOT = BOT_DIR.parent


def load_token() -> str:
    load_dotenv(BOT_DIR / ".env")
    load_dotenv(ROOT / ".env", override=False)
    return os.getenv("MPSC_TELEGRAM_BOT_TOKEN", "").strip()


def is_member_status(member) -> bool:
    status = str(member.status)
    if status in {"member", "administrator", "creator"}:
        return True
    return status == "restricted" and bool(getattr(member, "is_member", False))


async def inspect_target(
    bot: Bot,
    bot_user_id: int,
    target: str,
    expected_kind: str,
    member_user_id: int | None,
) -> bool:
    label = "ग्रुप" if expected_kind == "group" else "चॅनेल"
    try:
        chat = await bot.get_chat(target)
    except TelegramError as exc:
        print(f"[FAIL] {label}: चॅट उघडता आले नाही — {exc}")
        return False

    allowed_types = (
        {ChatType.GROUP, ChatType.SUPERGROUP}
        if expected_kind == "group"
        else {ChatType.CHANNEL}
    )
    if chat.type not in allowed_types:
        print(f"[FAIL] {label}: दिलेला पत्ता {expected_kind} नाही (प्रकार: {chat.type}).")
        return False

    print(f"\n[{label}] {chat.title or 'नाव उपलब्ध नाही'} — प्रकार: {chat.type}")
    try:
        bot_member = await bot.get_chat_member(chat.id, bot_user_id)
    except TelegramError as exc:
        print(f"[FAIL] बॉटची सदस्यता तपासता आली नाही — {exc}")
        return False

    bot_status = str(bot_member.status)
    if expected_kind == "group":
        if not is_member_status(bot_member):
            print(f"[FAIL] बॉट ग्रुपचा सक्रिय सदस्य नाही (स्थिती: {bot_status}).")
            return False
        if bot_status == "restricted" and not bool(
            getattr(bot_member, "can_send_messages", False)
        ):
            print("[FAIL] बॉटला ग्रुपमध्ये संदेश पाठवण्याची परवानगी नाही.")
            return False
        print(f"[OK] बॉट ग्रुपमध्ये आहे (स्थिती: {bot_status}).")
    else:
        if bot_status not in {"administrator", "creator"}:
            print("[FAIL] चॅनेलमध्ये बॉटला Administrator करा.")
            return False
        can_post = bot_status == "creator" or bool(
            getattr(bot_member, "can_post_messages", False)
        )
        if not can_post:
            print("[FAIL] बॉटकडे चॅनेलमध्ये संदेश पाठवण्याचा अधिकार नाही.")
            return False
        print("[OK] बॉट चॅनेलचा Administrator आहे आणि पोस्ट करू शकतो.")

    if member_user_id is not None:
        try:
            member = await bot.get_chat_member(chat.id, int(member_user_id))
        except TelegramError as exc:
            print(f"[FAIL] चाचणी सदस्याची सदस्यता तपासता आली नाही — {exc}")
            return False
        if not is_member_status(member):
            print(f"[FAIL] चाचणी वापरकर्ता {label} चा सक्रिय सदस्य नाही.")
            return False
        print(f"[OK] चाचणी वापरकर्ता {label} चा सदस्य आहे.")

    print(f"[OK] {label} साठी आवश्यक प्राथमिक परवानग्या उपलब्ध आहेत.")
    return True


async def run(args: argparse.Namespace) -> int:
    token = load_token()
    if not token or token == "PASTE_BOTFATHER_TOKEN_HERE":
        print("[FAIL] telegram_bot/.env मध्ये MPSC_TELEGRAM_BOT_TOKEN सेट केलेला नाही.")
        return 2

    bot = Bot(token=token)
    await bot.initialize()
    try:
        me = await bot.get_me()
        print(f"बॉटशी संपर्क यशस्वी: @{me.username or me.id}")
        results = []
        if args.group:
            results.append(
                await inspect_target(
                    bot, me.id, args.group, "group", args.member_id
                )
            )
        if args.channel:
            results.append(
                await inspect_target(
                    bot, me.id, args.channel, "channel", args.member_id
                )
            )
        if all(results):
            print("\n[PASS] दिलेल्या चॅटची प्राथमिक तपासणी पूर्ण झाली.")
            print("ही तपासणी प्रत्यक्ष दोन सदस्यांमधील सामना खेळून पाहण्याचा पर्याय नाही.")
            return 0
        print("\n[FAIL] वर दाखवलेल्या परवानग्या किंवा चॅटची माहिती दुरुस्त करा.")
        return 1
    finally:
        await bot.shutdown()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="एमपीएससी कट्टा बॅटलसाठी Telegram Group/Channel परवानग्या तपासा."
    )
    parser.add_argument("--group", help="ग्रुपचा @username किंवा numeric chat ID")
    parser.add_argument("--channel", help="चॅनेलचा @username किंवा numeric chat ID")
    parser.add_argument(
        "--member-id",
        type=int,
        help="दोन्ही चॅटमध्ये सदस्य असलेल्या चाचणी वापरकर्त्याचा Telegram user ID",
    )
    args = parser.parse_args()
    if not args.group and not args.channel:
        parser.error("--group किंवा --channel पैकी किमान एक द्या.")
    return args


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(run(parse_args())))
    except TelegramError as exc:
        print(f"[FAIL] Telegram API शी संपर्क होऊ शकला नाही: {exc}")
        raise SystemExit(1)
