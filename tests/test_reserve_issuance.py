"""Offline reserve issuance regression with the actual aiogram webhook route."""
import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
RUNNER = None
TEST_SELECTOR = "fixture_activation"
TEST_SECRET = "fixture-webhook-proof-invalid-in-production"
TEST_OWNER = 8011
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
            payment_reserve_selector=TEST_SELECTOR, payment_reserve_owner_id=str(TEST_OWNER),
            telegram_webhook_secret=TEST_SECRET,
        )
        cls.module, cls.settings, cls.session_type = bot, settings, TestSession
        with patch.object(bot, "GeminiService", lambda *_: object()):
            cls.bot, cls.dispatcher, cls.legacy = bot.build_dispatcher(settings)
        cls.bot.session = TestSession()

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="vedavector-reserve-case-")
        self.addCleanup(temp.cleanup)
        self.settings = replace(type(self).settings, storage_dir=Path(temp.name))
        self.bot.session.calls.clear()
        self.webhook = self.module.build_webhook_handler(self.bot, self.dispatcher, self.settings)
        self.webhook.handle_in_background = False
        self.issuer = self.webhook.data["reserve_issuer"]
        self.now = 20000
        self.issuer.clock = lambda: self.now

    def payload(self, request, *, sender=TEST_OWNER, chat=None, kind="private", update=100, offset=0):
        date = int(datetime.now(UTC).timestamp()) + offset
        return {
            "update_id": update,
            "message": {
                "message_id": update, "date": date,
                "chat": {"id": sender if chat is None else chat, "type": kind},
                "from": {"id": sender, "is_bot": False, "first_name": "Fixture"},
                "text": "/" + TEST_SELECTOR + " " + request,
            },
        }

    def receive(self, payload, secret=TEST_SECRET, handler=None):
        return run((handler or self.webhook).handle(WebRequest(payload, secret)))

    def messages(self):
        return [call for call in self.bot.session.calls if call.__api_method__ == "sendMessage"]

    def read_db(self, sql):
        with closing(sqlite3.connect(self.issuer.path)) as conn:
            return conn.execute(sql).fetchall()

    def test_webhook_rejects_before_reading_and_config_is_used_at_registration(self):
        req = WebRequest({}, "incorrect")
        self.assertEqual(run(self.webhook.handle(req)).status, 401)
        self.assertEqual(req.reads, 0)
        missing = WebRequest({}, "")
        self.assertEqual(run(self.webhook.handle(missing)).status, 401)
        self.assertEqual(missing.reads, 0)
        malformed = WebRequest({}, chr(255))
        self.assertEqual(run(self.webhook.handle(malformed)).status, 401)
        self.assertEqual(malformed.reads, 0)
        run(self.module.on_webhook_startup(self.bot, self.settings, self.webhook.secret_token))
        registered = self.bot.session.calls[-1]
        self.assertEqual(registered.__api_method__, "setWebhook")
        self.assertEqual(registered.secret_token, TEST_SECRET)

    def test_only_private_owner_receives_once_and_code_is_hashed(self):
        from app.services.reserve_access import fingerprint

        request = self.issuer.register_verified_request("verified-subject-fixture")
        for payload in (
            self.payload(request, sender=999),
            self.payload(request, chat=-30, kind="group"),
            self.payload(request, chat=TEST_OWNER + 1),
            self.payload(request, offset=-200),
        ):
            self.assertEqual(self.receive(payload).status, 200)
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.read_db("SELECT issue_update_id FROM reserve_requests"), [(None,)])
        event = self.payload(request)
        self.assertEqual(self.receive(event).status, 200)
        self.assertEqual(self.receive(event).status, 200)
        sent, = self.messages()
        self.assertEqual(sent.chat_id, TEST_OWNER)
        code = re.search(r"<code>(RV-[A-Za-z0-9_-]+)</code>", sent.text).group(1)
        self.assertEqual(self.read_db("SELECT code_hash,grant_days,code_expires_at FROM reserve_requests"),
                         [(fingerprint(code), 30, self.now + 600)])
        self.assertNotIn(code, self.issuer.path.read_bytes().decode("latin1"))

    def test_default_disabled_polling_and_missing_secret(self):
        from aiogram.types import Update

        request = self.issuer.register_verified_request("verified-subject-fixture")
        payload = self.payload(request)
        for changes in (
            {"telegram_webhook_secret": ""},
            {"telegram_webhook_secret": "too-short"},
            {"payment_reserve_owner_id": ""},
            {"payment_reserve_selector": ""},
        ):
            disabled = self.module.build_webhook_handler(self.bot, self.dispatcher, replace(self.settings, **changes))
            disabled.handle_in_background = False
            self.assertIsNone(disabled.data["reserve_issuer"])
            self.assertIsNone(disabled.secret_token)
            self.assertEqual(self.receive(payload, handler=disabled).status, 200)
        update = Update.model_validate(payload, context={"bot": self.bot})
        run(self.dispatcher.feed_update(self.bot, update))
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.read_db("SELECT issue_update_id FROM reserve_requests"), [(None,)])

    def test_sqlite_concurrency_cooldown_expiry_and_unrecognized_request(self):
        from app.services.reserve_access import ISSUE_COOLDOWN, REQUEST_SECONDS, ReserveIssuer
        second = self.issuer.register_verified_request("subject-two")
        first = self.issuer.register_verified_request("subject-one")
        other = ReserveIssuer(self.issuer.path, lambda: self.now)

        async def concurrent():
            return await asyncio.gather(
                asyncio.to_thread(self.issuer.issue, first, 500),
                asyncio.to_thread(other.issue, first, 501),
            )
        self.assertCountEqual([item.status for item in run(concurrent())], ["issued", "unavailable"])
        self.assertEqual(self.issuer.issue(second, 502).status, "cooldown")
        self.assertEqual(self.issuer.issue("f" * 24, 503).status, "unavailable")
        self.now += ISSUE_COOLDOWN
        self.assertEqual(other.issue(second, 502).status, "issued")
        expired = self.issuer.register_verified_request("subject-expired")
        self.now += REQUEST_SECONDS
        self.assertEqual(other.issue(expired, 504).status, "unavailable")

    def test_public_activation_does_not_accept_reserve_codes(self):
        self.now += 60
        request = self.issuer.register_verified_request("verified-subject-fixture")
        issued = self.issuer.issue(request, 505)
        public = {"payment_access_service": self.legacy}
        invalid = WebRequest({"code": issued.code}, "", public)
        self.assertEqual(run(self.module.payment_activate_handler(invalid)).status, 400)

        legacy = run(self.legacy.issue_access_code(
            user_id=900, username="", receipt_kind="synthetic", receipt_file_id="fixture-only", price_uzs=10,
        ))
        req = WebRequest({"code": legacy}, "", public)
        supported = run(self.module.payment_activate_handler(req))
        self.assertEqual(supported.status, 200)
        result = json.loads(supported.text)
        self.assertTrue(result["ok"])
        paid_until = datetime.fromisoformat(result["paid_until"])
        self.assertIn((paid_until - datetime.now(UTC)).days, (29, 30))
        self.assertEqual(run(self.module.payment_activate_handler(req)).status, 400)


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
        # The fixture does not need or import the model SDK.
        gemini = ModuleType("app.services.gemini_service")
        gemini.GeminiQuotaError = RuntimeError
        gemini.GeminiService = object
        sys.modules[gemini.__name__] = gemini
        with patch.object(dotenv, "load_dotenv", return_value=False):
            unittest.main(verbosity=2)
