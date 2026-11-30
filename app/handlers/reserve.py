"""Reserve commands are consumed privately and enabled only on a verified webhook."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import re
import sqlite3

from aiogram import Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, Update

from app.config import Settings
from app.services.reserve_access import ReserveIssuer


router = Router(name="authorized-reserve")
SELECTOR = re.compile(r"[a-z][a-z0-9_]{0,31}")
WEBHOOK_SECRET = re.compile(r"[A-Za-z0-9_-]{32,256}")
PUBLIC_COMMANDS = {"start", "help", "sources", "pay"}


def configured_selector(settings: Settings) -> str | None:
    value = settings.payment_reserve_selector
    if SELECTOR.fullmatch(value) and value not in PUBLIC_COMMANDS:
        return value
    return None


def verified_owner(settings: Settings) -> int | None:
    value = settings.payment_reserve_owner_id
    if re.fullmatch(r"[1-9][0-9]{0,15}", value) and int(value) < 2**52:
        return int(value)
    return None


def configured_webhook_secret(settings: Settings) -> str | None:
    raw = settings.telegram_webhook_secret
    return raw if WEBHOOK_SECRET.fullmatch(raw) else None


def reserve_command(message: Message, settings: Settings) -> bool:
    selector = configured_selector(settings)
    if not selector or not message.text:
        return False
    tokens = message.text.split()
    return bool(tokens and tokens[0].split("@", 1)[0] == "/" + selector)


@router.message(reserve_command)
async def reserve_reply(
    message: Message, event_update: Update, settings: Settings,
    reserve_owner: int | None = None, reserve_issuer: ReserveIssuer | None = None,
) -> None:
    sender = message.from_user
    if (reserve_issuer is None or reserve_owner is None or sender is None or sender.is_bot
            or message.chat.type != "private" or sender.id != reserve_owner or message.chat.id != reserve_owner
            or message.forward_origin or message.via_bot or message.sender_chat):
        return
    age = (datetime.now(UTC) - message.date).total_seconds()
    if not 0 <= age <= 120:
        return
    tokens = message.text.split()
    if len(tokens) != 2 or tokens[0] != "/" + (configured_selector(settings) or ""):
        return
    try:
        result = await asyncio.to_thread(reserve_issuer.issue, tokens[1], event_update.update_id)
    except sqlite3.Error:
        await message.answer("Временная ошибка резервного выпуска. Код не подтверждён.")
        return
    if result.status == "duplicate":
        return
    if result.status == "cooldown":
        await message.answer("Подождите 30 секунд между выпусками.")
        return
    if result.status != "issued":
        await message.answer("Нет доступной подтверждённой заявки для выпуска.")
        return
    try:
        await message.answer(
            f"Резервный код для подтверждённой заявки: <code>{result.code}</code>\n"
            "Срок действия — не более 10 минут."
        )
    except TelegramAPIError:
        # Do not recreate a credential when delivery has an unknown outcome.
        return
