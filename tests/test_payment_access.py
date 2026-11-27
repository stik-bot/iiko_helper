from __future__ import annotations

import asyncio
import shutil
import unittest
import uuid
from pathlib import Path

from app.services.payment_access import PaymentAccessService, ReceiptAlreadyUsedError


TEST_TMP = Path.cwd() / ".test_tmp"


class PaymentAccessServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        TEST_TMP.mkdir(exist_ok=True)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(TEST_TMP, ignore_errors=True)

    def setUp(self) -> None:
        self.root = TEST_TMP / f"{self._testMethodName}_{uuid.uuid4().hex}"
        self.root.mkdir(parents=True, exist_ok=True)
        self.service = PaymentAccessService(self.root)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def run_async(self, coro):
        return asyncio.run(coro)

    def test_issued_code_activates_once(self) -> None:
        async def scenario() -> None:
            await self.service.mark_awaiting_receipt(123)
            self.assertTrue(await self.service.is_awaiting_receipt(123))

            code = await self.service.issue_access_code(
                user_id=123,
                username="buyer",
                receipt_kind="photo",
                receipt_file_id="telegram-file-id",
                price_uzs=1000,
            )

            self.assertFalse(await self.service.is_awaiting_receipt(123))
            first = await self.service.activate_code(code.lower())
            second = await self.service.activate_code(code)

            self.assertTrue(first.ok)
            self.assertTrue(first.paid_until_iso)
            self.assertFalse(second.ok)

        self.run_async(scenario())

    def test_unknown_code_is_rejected(self) -> None:
        result = self.run_async(self.service.activate_code("VV-NOTFOUND"))

        self.assertFalse(result.ok)

    def test_receipt_cannot_issue_multiple_codes(self) -> None:
        async def scenario() -> None:
            receipt = dict(
                username="buyer",
                receipt_kind="photo",
                receipt_file_id="first-file",
                receipt_file_unique_id="stable-file",
                receipt_sha256="first-hash",
                transaction_reference="TRANSFER123",
                price_uzs=200_000,
            )
            code = await self.service.issue_access_code(user_id=123, **receipt)
            self.assertEqual(code, await self.service.issue_access_code(user_id=123, **receipt))
            other_copy = dict(receipt, receipt_file_id="new-file", receipt_file_unique_id="new-stable-file",
                              receipt_sha256="new-hash")
            with self.assertRaises(ReceiptAlreadyUsedError):
                await self.service.issue_access_code(user_id=456, **other_copy)

            self.assertTrue((await self.service.activate_code(code)).ok)
            reopened = PaymentAccessService(self.root)
            with self.assertRaises(ReceiptAlreadyUsedError):
                await reopened.issue_access_code(user_id=123, **receipt)

        self.run_async(scenario())


if __name__ == "__main__":
    unittest.main()
