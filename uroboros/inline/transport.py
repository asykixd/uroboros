"""Telegram transport for inline forms."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InputMediaPhoto
from telethon.errors import BotInlineDisabledError, BotResponseTimeoutError, ChatSendInlineForbiddenError

from ..errors import InlineError
from .types import Unit


def message_missing(error: TelegramBadRequest) -> bool:
    return any(text in error.message.lower() for text in ("message to edit not found", "message to delete not found"))


async def send(client: Any, bot_username: str | None, unit: Unit, message: Any) -> None:
    reply_to = message.reply_to_msg_id if message.out else getattr(message, "id", None)
    try:
        results = await client.inline_query(bot_username, unit.id)
        if not results:
            raise InlineError("Inline-бот не вернул форму")
        sent = await results[0].click(message.chat_id, reply_to=reply_to)
    except ChatSendInlineForbiddenError:
        raise InlineError("В этом чате нельзя отправлять сообщения через inline-ботов") from None
    except BotInlineDisabledError:
        raise InlineError(f"У @{bot_username} выключен inline-режим (/setinline в @BotFather)") from None
    except BotResponseTimeoutError:
        raise InlineError("Inline-бот не ответил вовремя") from None
    unit.user_message = (sent.chat_id, sent.id)
    if message.out:
        with suppress(Exception):
            await message.delete()


async def target(unit: Unit, wait: int) -> dict[str, Any]:
    if unit.inline_message_id is None and unit.bot_message is None:
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(unit.ready.wait(), wait)
    if unit.inline_message_id is not None:
        return {"inline_message_id": unit.inline_message_id}
    if unit.bot_message is not None:
        return {"chat_id": unit.bot_message[0], "message_id": unit.bot_message[1]}
    raise InlineError(
        "Форму нельзя изменить до первого нажатия кнопки: у бота выключен inline feedback (/setinlinefeedback)"
    )


async def edit(bot: Any, unit: Unit, markup: Any, address: dict[str, Any], photo: str | None) -> None:
    if photo is not None:
        unit.photo = photo
        media = InputMediaPhoto(media=photo, caption=unit.text or None, parse_mode="HTML")
        await bot.edit_message_media(media=media, reply_markup=markup, **address)
    elif unit.photo:
        await bot.edit_message_caption(caption=unit.text, reply_markup=markup, **address)
    else:
        await bot.edit_message_text(text=unit.text, reply_markup=markup, **address)
