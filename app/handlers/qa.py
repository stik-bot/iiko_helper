from __future__ import annotations

import asyncio
import html
import logging
from pathlib import Path
from uuid import uuid4

from aiogram import F, Router
from aiogram.types import Message

from app.config import Settings
from app.knowledge_base import KnowledgeBase
from app.services.gemini_service import GeminiQuotaError, GeminiService
from app.services.payment_access import PaymentAccessService, ReceiptAlreadyUsedError


logger = logging.getLogger(__name__)
router = Router()
TELEGRAM_MESSAGE_LIMIT = 4000


async def send_long_answer(message: Message, text: str) -> None:
    normalized = (text or "").strip()
    if not normalized:
        await message.answer("Не получилось сформировать ответ.")
        return

    remainder = normalized
    while remainder:
        if len(remainder) <= TELEGRAM_MESSAGE_LIMIT:
            await message.answer(remainder)
            return

        split_at = remainder.rfind("\n\n", 0, TELEGRAM_MESSAGE_LIMIT)
        if split_at == -1:
            split_at = remainder.rfind("\n", 0, TELEGRAM_MESSAGE_LIMIT)
        if split_at == -1:
            split_at = remainder.rfind(" ", 0, TELEGRAM_MESSAGE_LIMIT)
        if split_at == -1 or split_at < TELEGRAM_MESSAGE_LIMIT // 2:
            split_at = TELEGRAM_MESSAGE_LIMIT

        chunk = remainder[:split_at].strip()
        if chunk:
            await message.answer(chunk)
        remainder = remainder[split_at:].strip()


async def try_issue_payment_code(
    message: Message,
    *,
    payment_access_service: PaymentAccessService,
    settings: Settings,
    gemini_service: GeminiService,
    receipt_kind: str,
    receipt_file_id: str,
    receipt_file_unique_id: str,
    receipt_path: Path,
) -> bool:
    if not await payment_access_service.is_awaiting_receipt(message.from_user.id):
        return False

    await message.answer("Квитанция получена. Проверяю получателя, сумму, дату и статус перевода…")
    try:
        validation = await gemini_service.validate_payment_receipt(
            receipt_path,
            expected_amount_uzs=settings.payment_price_uzs,
            payment_card_number=settings.payment_card_number,
            payment_owner_name=settings.payment_owner_name,
        )
    except GeminiQuotaError as exc:
        logger.warning("Gemini quota exceeded while validating payment receipt: %s", exc)
        await message.answer(
            "Сейчас не могу проверить чек из-за временного лимита Gemini. Код не выдан.\n\n"
            "Отправьте чек еще раз чуть позже."
        )
        return True
    except Exception:  # noqa: BLE001
        logger.exception("Failed to validate payment receipt.")
        await message.answer("Проверка квитанции временно недоступна. Отправьте её ещё раз позже.")
        return True
    finally:
        receipt_path.unlink(missing_ok=True)

    if not validation.ok:
        await message.answer(f"{html.escape(validation.reason)} Код активации не выдан.")
        return True

    try:
        code = await payment_access_service.issue_access_code(
            user_id=message.from_user.id,
            username=message.from_user.username or "",
            receipt_kind=receipt_kind,
            receipt_file_id=receipt_file_id,
            receipt_file_unique_id=receipt_file_unique_id,
            receipt_sha256=validation.receipt_sha256,
            transaction_reference=validation.transaction_reference,
            price_uzs=settings.payment_price_uzs,
        )
    except ReceiptAlreadyUsedError:
        await message.answer("По этой операции уже выдан код активации.")
        return True
    await message.answer(
        "Квитанция прошла проверку.\n\n"
        f"Ваш код активации: <code>{html.escape(code)}</code>\n\n"
        "Вернитесь на сайт, откройте оплату, вставьте этот код и активируйте доступ на 30 дней."
    )
    return True


@router.message(F.photo)
async def photo_question_handler(
    message: Message,
    settings: Settings,
    knowledge_base: KnowledgeBase,
    gemini_service: GeminiService,
    payment_access_service: PaymentAccessService,
) -> None:
    photo = message.photo[-1]
    target_path = settings.storage_dir / f"{uuid4().hex}.jpg"
    await message.bot.download(photo, destination=target_path)

    if await try_issue_payment_code(
        message,
        payment_access_service=payment_access_service,
        settings=settings,
        gemini_service=gemini_service,
        receipt_kind="photo",
        receipt_file_id=photo.file_id,
        receipt_file_unique_id=photo.file_unique_id,
        receipt_path=target_path,
    ):
        return

    await message.answer("Смотрю фото и разбираю вопрос...")
    caption = (message.caption or "").strip()
    if caption:
        factual_answer = knowledge_base.answer_from_facts(caption)
        if factual_answer:
            await send_long_answer(message, factual_answer)
            return

        direct_answer = knowledge_base.answer_from_guides(caption)
        if direct_answer:
            await send_long_answer(message, direct_answer)
            return

    context = knowledge_base.render_context(caption or "вопросы по iiko", limit=10)
    try:
        answer = await gemini_service.answer_image_question(target_path, caption, context)
    except GeminiQuotaError as exc:
        logger.warning("Gemini quota exceeded for image question: %s", exc)
        if exc.retry_after_seconds and exc.retry_after_seconds <= 90:
            await message.answer(
                f"Лимит Gemini временно исчерпан. Подожду около {exc.retry_after_seconds} сек. и попробую обработать фото ещё раз."
            )
            await asyncio.sleep(exc.retry_after_seconds + 1)
            try:
                answer = await gemini_service.answer_image_question(target_path, caption, context)
            except GeminiQuotaError as retry_exc:
                logger.warning("Gemini quota still exceeded after retry: %s", retry_exc)
                await message.answer(
                    "Повторная попытка тоже упёрлась в лимит Gemini.\n\n"
                    "Попробуйте позже или отправьте вопрос по фото текстом.\n\n"
                    f"Причина: <code>{html.escape(str(retry_exc))}</code>"
                )
                return
            except Exception as retry_exc:  # noqa: BLE001
                logger.exception("Failed to answer image question after retry.")
                await message.answer(
                    "Не смог обработать фото после повторной попытки.\n\n"
                    f"Причина: <code>{html.escape(str(retry_exc))}</code>"
                )
                return
        else:
            await message.answer(
                "Сейчас лимит Gemini временно исчерпан, поэтому фото не удалось разобрать.\n\n"
                "Попробуйте позже или отправьте вопрос по фото текстом.\n\n"
                f"Причина: <code>{html.escape(str(exc))}</code>"
            )
            return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to answer image question.")
        await message.answer(f"Не смог обработать фото.\n\nПричина: <code>{html.escape(str(exc))}</code>")
        return

    await send_long_answer(message, answer)


@router.message(F.document)
async def document_handler(
    message: Message,
    settings: Settings,
    gemini_service: GeminiService,
    payment_access_service: PaymentAccessService,
) -> None:
    file_name = message.document.file_name or "receipt"
    suffix = "." + file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ".bin"
    target_path = settings.storage_dir / f"{uuid4().hex}{suffix}"
    await message.bot.download(message.document, destination=target_path)

    if await try_issue_payment_code(
        message,
        payment_access_service=payment_access_service,
        settings=settings,
        gemini_service=gemini_service,
        receipt_kind="document",
        receipt_file_id=message.document.file_id,
        receipt_file_unique_id=message.document.file_unique_id,
        receipt_path=target_path,
    ):
        return
    await message.answer("Документ получен. Для оплаты используйте /pay, для вопросов отправьте текст или фото.")


@router.message(F.text & ~F.via_bot)
async def text_question_handler(
    message: Message,
    knowledge_base: KnowledgeBase,
    gemini_service: GeminiService,
    payment_access_service: PaymentAccessService,
) -> None:
    if await payment_access_service.is_awaiting_receipt(message.from_user.id):
        await message.answer("Отправьте квитанцию о переводе фото или файлом. Я проверю её перед выдачей кода.")
        return

    question = (message.text or "").strip()
    if not question:
        return

    factual_answer = knowledge_base.answer_from_facts(question)
    if factual_answer:
        await send_long_answer(message, factual_answer)
        return

    direct_answer = knowledge_base.answer_from_guides(question)
    if direct_answer:
        await send_long_answer(message, direct_answer)
        return

    context = knowledge_base.render_context(question)
    try:
        answer = await gemini_service.answer_text_question(question, context)
    except GeminiQuotaError as exc:
        logger.warning("Gemini quota exceeded for text question: %s", exc)
        await message.answer(
            "Сейчас лимит Gemini временно исчерпан. Попробуйте отправить вопрос чуть позже.\n\n"
            f"Причина: <code>{html.escape(str(exc))}</code>"
        )
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to answer text question.")
        await message.answer(f"Не смог ответить на вопрос.\n\nПричина: <code>{html.escape(str(exc))}</code>")
        return

    await send_long_answer(message, answer)
