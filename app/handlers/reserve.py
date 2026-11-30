"""Administrator voucher commands are consumed only in the private Telegram flow."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import re
import sqlite3

from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, Update

from app.config import Settings
from app.services.reserve_access import OTP, VoucherService, VoucherStoreUnavailable


router = Router(name="authorized-reserve")
SELECTOR = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
WEBHOOK_SECRET = re.compile(r"[A-Za-z0-9_-]{32,256}")
PUBLIC_COMMANDS = {"start", "help", "sources", "pay"}
VERIFY_PROMPT = "Сеанс подтверждения открыт на 5 минут. Ответьте на это сообщение текущим шестизначным кодом из приложения-аутентификатора."
OWNER_ID = re.compile(r"[1-9][0-9]{0,15}")


def configured_owner_id(settings: Settings) -> int | None:
    value = settings.payment_reserve_owner_id.strip()
    if OWNER_ID.fullmatch(value) and int(value) <= (1 << 52) - 1:
        return int(value)
    return None


def configured_selector(settings: Settings) -> str | None:
    value = settings.payment_reserve_selector
    if SELECTOR.fullmatch(value) and value.casefold() not in PUBLIC_COMMANDS:
        return value
    return None


def configured_webhook_secret(settings: Settings) -> str | None:
    raw = settings.telegram_webhook_secret
    return raw if WEBHOOK_SECRET.fullmatch(raw) else None


def is_confirmation_reply(message: Message, bot: Bot) -> bool:
    parent = message.reply_to_message
    return bool(parent and parent.from_user and parent.from_user.is_bot
                and parent.from_user.id == bot.id and parent.chat.id == message.chat.id
                and (parent.text or "").startswith("Сеанс подтверждения открыт на "))


def reserve_message(message: Message, settings: Settings, bot: Bot) -> bool:
    if is_confirmation_reply(message, bot):
        return True
    tokens = (message.text or "").split()
    if not tokens:
        return False
    first = tokens[0].split("@", 1)[0].casefold()
    selector = configured_selector(settings)
    if selector and first == "/" + selector.casefold():
        return True
    # Retire or partially configure a selector without sending command-shaped OTPs to QA.
    return (first.startswith("/") and first[1:] not in PUBLIC_COMMANDS
            and any(OTP.fullmatch(token) for token in tokens[1:]))


@router.message(reserve_message)
async def reserve_reply(
    message: Message, event_update: Update, settings: Settings, bot: Bot,
    reserve_issuer: VoucherService | None = None,
) -> None:
    sender = message.from_user
    if (reserve_issuer is None or sender is None or sender.is_bot or message.chat.type != "private"
            or message.chat.id != sender.id or message.forward_origin or message.is_automatic_forward
            or message.via_bot or message.sender_chat):
        return
    if not 0 <= (datetime.now(UTC) - message.date).total_seconds() <= 120:
        return

    owner_id = configured_owner_id(settings)
    if owner_id is None or sender.id != owner_id:
        return
    tokens = (message.text or "").split()
    selector = configured_selector(settings)
    if not selector or len(tokens) != 1 or not tokens[0].isascii():
        return
    command = "/" + selector.casefold()
    username = settings.payment_bot_username.lstrip("@").casefold()
    if tokens[0].casefold() not in {command, f"{command}@{username}"}:
        return
    try:
        result = await asyncio.to_thread(
            reserve_issuer.issue_for_owner, message.chat.id, sender.id, event_update.update_id, owner_id=owner_id,
        )
        if result.status == "issued":
            await message.answer(
                f"Одноразовый код активации: <code>{result.code}</code>\n"
                "Введите его на сайте в течение 10 минут. Доступ действует 30 дней с активации.",
                protect_content=True,
            )
        elif result.status == "limited":
            await message.answer("Выпуск временно ограничен. Попробуйте позже.")
    except (sqlite3.Error, VoucherStoreUnavailable):
        await message.answer("Резервный выпуск временно недоступен.")
    except TelegramAPIError:
        # Never resend a credential when delivery may already have succeeded.
        return
