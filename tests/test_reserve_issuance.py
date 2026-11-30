"""Offline tests for the actual dispatcher, webhook check and activation handler."""
import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]
RUNNER = None
TEST_SELECTOR = "Fixture_Activation"
TEST_SECRET = "fixture-webhook-proof-invalid-in-production"
TEST_DSN = "postgresql://fixture:synthetic@fixture.invalid/vouchers"
TEST_OWNER_ID = 8011
TEST_BOT_TOKEN = "123456:synthetic-bot-token-for-offline-tests"


def run(coroutine):
    return RUNNER.run(coroutine) if RUNNER else asyncio.run(coroutine)


class WebRequest:
    method = "POST"

    def __init__(self, payload, secret, app=None):
        self.headers = {"X-Telegram-Bot-Api-Secret-Token": secret} if secret else {}
        self.payload, self.app, self.reads = payload, app, 0

    async def json(self, **kwargs):
        self.reads += 1
        return self.payload


class ReserveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from aiogram.client.session.base import BaseSession
        from app.config import Settings
        import bot

        class TestSession(BaseSession):
            def __init__(self):
                super().__init__()
                self.calls = []

            async def make_request(self, bot, method, timeout=None):
                self.calls.append(method)
                return True

            async def close(self):
                pass

            async def stream_content(self, *args, **kwargs):
                for _ in ():
                    yield b""

        temp = tempfile.TemporaryDirectory(prefix="vedavector-reserve-test-")
        cls.addClassCleanup(temp.cleanup)
        settings = Settings(
            telegram_bot_token=TEST_BOT_TOKEN, gemini_api_key="synthetic", gemini_model="offline",
            log_path=Path(temp.name) / "unused.log", log_level="INFO", storage_dir=Path(temp.name),
            knowledge_base_path=ROOT / "knowledge/iiko_sources.json",
            webhook_base_url="https://bot.example.com", webhook_path="/telegram/webhook",
            payment_card_number="test-card", payment_price_uzs=100, payment_owner_name="Fixture",
            payment_bot_username="fixture_bot", payment_site_url="https://site.example.com",
            payment_reserve_selector=TEST_SELECTOR,
            payment_reserve_owner_id=str(TEST_OWNER_ID),
            telegram_webhook_secret=TEST_SECRET,
        )
        cls.module, cls.settings = bot, settings
        # The object deliberately offers no model methods. Any dispatch to Gemini fails the test.
        with patch.object(bot, "GeminiService", lambda *_: object()):
            cls.bot, cls.dispatcher, cls.legacy = bot.build_dispatcher(settings)
        cls.bot.session = TestSession()

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="vedavector-reserve-case-")
        self.addCleanup(temp.cleanup)
        db = Path(temp.name) / "synthetic-reserve.sqlite3"
        from app.services.reserve_access import ReserveIssuer
        self.settings = replace(type(self).settings, storage_dir=db.parent, payment_reserve_dsn=TEST_DSN)
        patcher = patch.object(self.module, "PostgresReserveIssuer", side_effect=lambda _dsn, **_kwargs: ReserveIssuer(db, b""))
        self.store_factory = patcher.start()
        self.addCleanup(patcher.stop)
        self.bot.session.calls.clear()
        self.webhook = self.module.build_webhook_handler(self.bot, self.dispatcher, self.settings)
        self.webhook.handle_in_background = False
        self.issuer = self.webhook.data["reserve_issuer"]
        self.now = 20010
        self.issuer.clock = lambda: self.now
        self.sequence = 100

    def payload(self, text, *, sender=8011, chat=None, kind="private", update=None, offset=0, **fields):
        self.sequence += 1
        date = int(datetime.now(UTC).timestamp()) + offset
        update = self.sequence if update is None else update
        return {
            "update_id": update,
            "message": {
                "message_id": update, "date": date,
                "chat": {"id": sender if chat is None else chat, "type": kind},
                "from": {"id": sender, "is_bot": False, "first_name": "Fixture"},
                "text": text, **fields,
            },
        }

    def receive(self, payload, secret=TEST_SECRET, handler=None):
        return run((handler or self.webhook).handle(WebRequest(payload, secret)))

    def start_chat(self, **kwargs):
        return self.receive(self.payload("/" + TEST_SELECTOR, **kwargs))

    def messages(self):
        return [call for call in self.bot.session.calls if call.__api_method__ == "sendMessage"]

    def read_db(self, sql):
        with closing(sqlite3.connect(self.issuer.path)) as conn:
            return conn.execute(sql).fetchall()

    def voucher(self):
        message = self.messages()[-1]
        self.assertIs(message.protect_content, True)
        return re.search(r"<code>(AV-[A-F0-9]{32})</code>", message.text).group(1)

    def test_mixed_case_config_rejects_public_command_collisions(self):
        from app.handlers.reserve import configured_selector

        self.assertEqual(configured_selector(self.settings), TEST_SELECTOR)
        for selector in ("HeLp", "StArT", "SoUrCeS", "pAy"):
            with self.subTest(selector=selector):
                self.assertIsNone(configured_selector(replace(self.settings, payment_reserve_selector=selector)))

    def test_only_owner_mints_once_in_private(self):
        event = self.payload("/" + TEST_SELECTOR)
        self.receive(event)
        code = self.voucher()
        self.receive(event)
        self.start_chat(sender=8022)
        self.start_chat(chat=-91, kind="group")
        self.start_chat(sender=8011, chat=8022)
        self.start_chat(offset=-121)
        self.start_chat(forward_origin={
            "type": "user", "date": int(datetime.now(UTC).timestamp()),
            "sender_user": {"id": 8011, "is_bot": False, "first_name": "Fixture"},
        })
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(self.messages()[0].chat_id, TEST_OWNER_ID)
        self.assertEqual(self.read_db("SELECT COUNT(*) FROM admin_vouchers"), [(1,)])
        self.assertNotIn(code, self.issuer.path.read_bytes().decode("latin1"))

    def test_old_proofs_are_not_issued_or_forwarded_to_model(self):
        from app.handlers.reserve import VERIFY_PROMPT
        parent = self.payload(VERIFY_PROMPT)["message"]
        parent["from"] = {"id": self.bot.id, "is_bot": True, "first_name": "Fixture bot"}
        model = AsyncMock(return_value="Public answer")
        with patch.dict(self.dispatcher.workflow_data, gemini_service=SimpleNamespace(answer_text_question=model)):
            self.receive(self.payload("/" + TEST_SELECTOR + " 111222"))
            self.receive(self.payload("123456", reply_to_message=parent))
            model.assert_not_awaited()
            self.receive(self.payload("845172"))
            model.assert_awaited_once()
        self.assertEqual(self.read_db("SELECT COUNT(*) FROM admin_vouchers"), [(0,)])

    def test_webhook_rejects_untrusted_input_before_json(self):
        for secret in ("incorrect", "", chr(255)):
            request = WebRequest(self.payload("/" + TEST_SELECTOR), secret)
            self.assertEqual(run(self.webhook.handle(request)).status, 401)
            self.assertEqual(request.reads, 0)
        self.assertEqual(self.messages(), [])
        run(self.module.on_webhook_startup(self.bot, self.settings, self.webhook.secret_token))
        registered = self.bot.session.calls[-1]
        self.assertEqual(registered.__api_method__, "setWebhook")
        self.assertEqual(registered.secret_token, TEST_SECRET)

    def test_fail_closed_for_invalid_owner_config(self):
        from app.handlers.reserve import configured_owner_id
        for value in ("", "0", "-8011", "8011,8022", "@fixture", str(1 << 52)):
            with self.subTest(value=value):
                configured = replace(self.settings, payment_reserve_owner_id=value)
                self.assertIsNone(configured_owner_id(configured))
                handler = self.module.build_webhook_handler(self.bot, self.dispatcher, configured)
                self.assertIsNone(handler.data["reserve_issuer"])
                handler.handle_in_background = False
                self.receive(self.payload("/" + TEST_SELECTOR), handler=handler)
        disabled = self.module.build_webhook_handler(
            self.bot, self.dispatcher, replace(self.settings, telegram_webhook_secret=""),
        )
        self.assertIsNone(disabled.data["reserve_issuer"])
        self.assertEqual(self.messages(), [])

    def test_owner_suffix_and_hourly_limit(self):
        self.receive(self.payload("/" + TEST_SELECTOR + "@other_bot"))
        self.assertEqual(self.messages(), [])
        for _ in range(4):
            self.receive(self.payload("/" + TEST_SELECTOR.swapcase() + "@Fixture_Bot"))
            self.voucher()
        self.start_chat()
        self.assertIn("ограничен", self.messages()[-1].text)
        self.assertEqual(self.read_db("SELECT COUNT(*) FROM admin_vouchers"), [(4,)])

    def test_help_and_public_commands_never_list_selector_or_voucher(self):
        with self.assertLogs("aiogram.event", level="INFO") as log:
            self.start_chat(sender=8011)
            voucher = self.voucher()
            start = len(self.messages())
            for sender in (8011, 8022):
                self.receive(self.payload("/help", sender=sender))
                self.receive(self.payload("/start", sender=sender))
        public = self.messages()[start:]
        self.assertEqual(len(public), 4)
        for message in public:
            for sensitive in (TEST_SELECTOR, voucher, "AV-"):
                self.assertNotIn(sensitive.casefold(), message.text.casefold())
                self.assertNotIn(sensitive.casefold(), "\n".join(log.output).casefold())
        help_answers = [message.text for message in public if "/sources" in message.text]
        self.assertEqual(len(help_answers), 2)
        for listing in help_answers:
            for command in ("/help", "/start", "/sources", "/pay"):
                self.assertIn(command, listing)
        self.assertFalse(any(call.__api_method__ == "setMyCommands" for call in self.bot.session.calls))

    def test_unavailable_postgres_keeps_public_help_and_never_falls_back(self):
        from app.services.reserve_access import VoucherStoreUnavailable

        self.store_factory.side_effect = VoucherStoreUnavailable("fixture unavailable")
        with self.assertLogs("bot", level="WARNING") as warning:
            disabled = self.module.build_webhook_handler(self.bot, self.dispatcher, self.settings)
        self.assertNotIn(TEST_DSN, "\n".join(warning.output))
        disabled.handle_in_background = False
        self.assertIsNone(disabled.data["reserve_issuer"])
        self.assertEqual(disabled.secret_token, TEST_SECRET)
        unsigned = WebRequest(self.payload("/" + TEST_SELECTOR), "")
        self.assertEqual(run(disabled.handle(unsigned)).status, 401)
        self.assertEqual(unsigned.reads, 0)
        self.receive(self.payload("/" + TEST_SELECTOR), handler=disabled)
        self.receive(self.payload("/help"), handler=disabled)
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("/sources", self.messages()[0].text)

    def test_atomic_compatible_redeem_expiry_and_legacy_payment(self):
        self.start_chat()
        code = self.voucher()
        app = {"payment_access_service":self.legacy, "reserve_issuer":self.issuer}

        async def redeem(value):
            return await self.module.payment_activate_handler(WebRequest({"code":value}, "", app))

        async def both():
            return await asyncio.gather(redeem(code.lower()), redeem(code))

        responses = run(both())
        self.assertCountEqual([response.status for response in responses], [200, 400])
        success = next(response for response in responses if response.status == 200)
        self.assertEqual(json.loads(success.text)["paid_until"],
                         (datetime.fromtimestamp(self.now, UTC) + timedelta(days=30)).isoformat())
        self.assertEqual(success.headers["Cache-Control"], "no-store")
        self.now += 30
        self.start_chat()
        expiring = self.voucher()
        self.now += 600
        self.assertEqual(run(redeem(expiring)).status, 400)
        self.assertEqual(run(redeem("AV-" + "F" * 32)).status, 400)

        from app.services.payment_access import ActivationResult
        # Leave the existing legacy JSON fixture independent. Exercise the real routing
        # contract here without replacing files or touching the old store.
        legacy = AsyncMock(side_effect=[ActivationResult(ok=True, paid_until_iso="fixture"),
                                       ActivationResult(ok=False, message="fixture")])
        app["payment_access_service"] = SimpleNamespace(activate_code=legacy)
        self.assertEqual(run(redeem("VV-TESTONLY")).status, 200)
        self.assertEqual(run(redeem("VV-TESTONLY")).status, 400)
        self.assertEqual([call.args for call in legacy.await_args_list], [("VV-TESTONLY",)] * 2)


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    if sys.flags.no_site:
        venv = Path(sys.executable).parents[1]
        packages = venv / "Lib" if sys.platform == "win32" else venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}"
        sys.path.append(str(packages / "site-packages"))
    os.chdir(ROOT)
    with asyncio.Runner() as RUNNER:
        RUNNER.get_loop()
        def guard(event, _):
            if event.startswith("socket.") and event != "socket.gethostname":
                raise AssertionError("Network is prohibited for offline reserve tests")
        sys.addaudithook(guard)
        import dotenv
        gemini = ModuleType("app.services.gemini_service")
        gemini.GeminiQuotaError = RuntimeError
        gemini.GeminiService = object
        sys.modules[gemini.__name__] = gemini
        with patch.object(dotenv, "load_dotenv", return_value=False):
            unittest.main(verbosity=2)
