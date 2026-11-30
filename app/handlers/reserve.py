"""Administrator voucher commands are consumed only in the private Telegram flow."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import re
import sqlite3

from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ForceReply, Message, Update

from app.config import Settings
from app.services.reserve_access import OTP, VoucherService, VoucherStoreUnavailable


router = Router(name="authorized-reserve")
SELECTOR = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
WEBHOOK_SECRET = re.compile(r"[A-Za-z0-9_-]{32,256}")
PUBLIC_COMMANDS = {"start", "help", "sources", "pay"}
VERIFY_PROMPT = "Сеанс подтверждения открыт на 5 минут. Ответьте на это сообщение текущим шестизначным кодом из приложения-аутентификатора."
VERIFY_FORMAT = "Нужны ровно 6 цифр из приложения-аутентификатора. Ответьте ими на сообщение, которое открыло сеанс, или отправьте свою команду и цифры через пробел."
VERIFY_CLOSED = "Сеанс закрыт. Чтобы открыть новый, отправьте свою команду без цифр."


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
                and parent.text == VERIFY_PROMPT)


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

    tokens = (message.text or "").split()
    selector = configured_selector(settings)
    if not selector:
        return
    replied = is_confirmation_reply(message, bot)
    command = "/" + selector.casefold()
    username = settings.payment_bot_username.lstrip("@").casefold()
    if not replied and (not tokens or not tokens[0].isascii()
                        or tokens[0].casefold() not in {command, f"{command}@{username}"}):
        return
    args = (message.chat.id, sender.id, event_update.update_id)
    try:
        if not replied and len(tokens) == 1:
            if await asyncio.to_thread(reserve_issuer.start, *args) == "started":
                await message.answer(VERIFY_PROMPT, reply_markup=ForceReply(force_reply=True))
            return
        proof = tokens if replied else tokens[1:]
        if len(proof) != 1 or not OTP.fullmatch(proof[0]):
            await message.answer(VERIFY_FORMAT)
            return
        result = await asyncio.to_thread(reserve_issuer.confirm, *args, proof[0])
        if result.status == "issued":
            await message.answer(
                f"Административный ваучер: <code>{result.code}</code>\n"
                "Срок ввода на сайте — 10 минут. Ваучер даёт 30 дней с активации.",
                protect_content=True,
            )
        elif result.status == "session_closed":
            await message.answer(VERIFY_CLOSED)
        elif result.status == "invalid":
            await message.answer("Подтверждение не принято.")
        elif result.status == "limited":
            await message.answer("Выпуск временно ограничен.")
    except (sqlite3.Error, VoucherStoreUnavailable):
        await message.answer("Резервный выпуск временно недоступен.")
    except TelegramAPIError:
        # An uncertain delivery must not cause the same credential to be sent again.
        return
