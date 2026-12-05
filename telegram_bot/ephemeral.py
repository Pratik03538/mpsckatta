"""Small compatibility layer for Telegram Bot API 10.2 ephemeral group messages.

python-telegram-bot 22.8 predates these fields. Bot._post reuses PTB's configured
request client and token while forwarding the new Bot API parameters.
"""
from __future__ import annotations

from typing import Any

from telegram import InlineKeyboardMarkup


async def send_group_ephemeral(
    bot: Any,
    chat_id: int,
    receiver_user_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> int:
    if int(chat_id) >= 0:
        raise ValueError("Ephemeral battle feeds require a group or supergroup chat ID.")
    result = await bot._post(
        "sendMessage",
        {
            "chat_id": int(chat_id),
            "receiver_user_id": int(receiver_user_id),
            "text": str(text),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": reply_markup,
        },
    )
    if not isinstance(result, dict) or not result.get("ephemeral_message_id"):
        raise RuntimeError("Telegram did not return an ephemeral_message_id.")
    return int(result["ephemeral_message_id"])


async def edit_group_ephemeral(
    bot: Any,
    chat_id: int,
    receiver_user_id: int,
    ephemeral_message_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if int(chat_id) >= 0:
        raise ValueError("Ephemeral battle feeds require a group or supergroup chat ID.")
    await bot._post(
        "editEphemeralMessageText",
        {
            "chat_id": int(chat_id),
            "receiver_user_id": int(receiver_user_id),
            "ephemeral_message_id": int(ephemeral_message_id),
            "text": str(text),
            "parse_mode": "HTML",
            "reply_markup": reply_markup,
        },
    )
