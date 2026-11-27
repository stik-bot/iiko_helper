from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.config import DEFAULT_PAYMENT_PRICE_UZS
from app.handlers.common import payment_instructions
from app.services.gemini_service import GeminiService


class PaymentReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.receipt_path = Path("receipt.pdf")
        self.fields = {
            "is_payment_receipt": True,
            "completed": True,
            "amount_uzs": 200_000,
            "recipient_name": "Самандар Султанов",
            "recipient_card_last4": "9274",
            "transaction_date": "2026-11-27",
            "transaction_reference": "AB-1234",
        }
        self.service = GeminiService.__new__(GeminiService)

    def validate(self, model_text: str):
        utc_time = datetime(2026, 11, 26, 19, 5, tzinfo=UTC)
        with (
            patch("app.services.gemini_service.datetime") as clock,
            patch.object(Path, "read_bytes", return_value=b"%PDF-1.7"),
            patch.object(self.service, "_generate_with_fallback", return_value=SimpleNamespace(text=model_text)),
        ):
            clock.now.side_effect = utc_time.astimezone
            return self.service._validate_payment_receipt_sync(
                self.receipt_path, 200_000, "0000000000009274", "Sultanov Samandar"
            )

    def test_successful_receipt_uses_tashkent_date(self) -> None:
        result = self.validate(json.dumps(self.fields))
        self.assertTrue(result.ok)
        self.assertEqual(result.transaction_reference, "AB1234")
        self.assertEqual(len(result.receipt_sha256), 64)

    def test_missing_or_incorrect_receipt_fields_are_rejected(self) -> None:
        invalid_fields = (
            {"is_payment_receipt": False},
            {"completed": False},
            {"amount_uzs": 100_000},
            {"amount_uzs": "200000"},
            {"recipient_name": None},
            {"recipient_name": "Sultanov Sardor"},
            {"recipient_card_last4": "1234"},
            {"transaction_date": None},
            {"transaction_date": "2026-11-26"},
            {"transaction_date": "2026-11-28"},
        )
        for changes in invalid_fields:
            with self.subTest(changes=changes):
                self.assertFalse(self.validate(json.dumps(self.fields | changes)).ok)
        self.assertFalse(self.validate("VALID").ok)

    def test_payment_instructions_use_utf8_and_current_price(self) -> None:
        settings = SimpleNamespace(
            payment_price_uzs=DEFAULT_PAYMENT_PRICE_UZS,
            payment_card_number="0000000000009274",
            payment_owner_name="Sultanov Samandar",
            payment_site_url="https://example.net",
        )
        instructions = payment_instructions(settings)
        self.assertIn("Оплата подписки", instructions)
        self.assertIn("200 000 сум", instructions)
        self.assertIn("сегодняшняя дата по Ташкенту", instructions)
