"""Offline tests for the actual dispatcher, webhook check and activation handler."""
import asyncio
import base64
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
RFC_TEST_KEY = b"12345678901234567890"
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
            payment_reserve_totp_secret=base64.b32encode(RFC_TEST_KEY).decode(),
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
        patcher = patch.object(self.module, "PostgresReserveIssuer", side_effect=lambda _dsn, secret, **_kwargs: ReserveIssuer(db, secret))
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

    def confirmation(self, otp):
        return "/" + TEST_SELECTOR.swapcase() + " " + otp

    def otp(self):
        from app.services.reserve_access import TOTP_STEP, totp_at_step
        return totp_at_step(RFC_TEST_KEY, self.now // TOTP_STEP)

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

    def test_explicit_otp_is_consumed_without_intercepting_normal_numbers(self):
        model = AsyncMock(return_value="Fixture QA reply")
        service = SimpleNamespace(answer_text_question=model)
        with patch.dict(self.dispatcher.workflow_data, gemini_service=service):
            self.receive(self.payload("845172"))
            self.start_chat()
            self.receive(self.payload("731695"))
            self.receive(self.payload(self.confirmation(self.otp()), chat=-81, kind="group"))
            self.assertEqual(self.read_db("SELECT tries FROM admin_sessions"), [(0,)])
            disabled_settings = replace(self.settings, payment_reserve_selector="", telegram_webhook_secret="")
            disabled = self.module.build_webhook_handler(self.bot, self.dispatcher, disabled_settings)
            disabled.handle_in_background = False
            with patch.dict(self.dispatcher.workflow_data, settings=disabled_settings):
                self.receive(self.payload(self.confirmation(self.otp())), handler=disabled)
                self.receive(self.payload("639527"), handler=disabled)
        self.assertEqual([call.args[0] for call in model.await_args_list], ["845172", "731695", "639527"])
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

    def test_reply_prompt_confirms_and_keeps_codes_out_of_qa(self):
        from app.handlers.reserve import VERIFY_PROMPT

        self.start_chat()
        self.assertTrue(self.messages()[-1].reply_markup.force_reply)
        model = AsyncMock(return_value="Public answer")
        parent = self.payload(VERIFY_PROMPT)["message"]
        parent["from"] = {"id": self.bot.id, "is_bot": True, "first_name": "Fixture bot"}
        with patch.dict(self.dispatcher.workflow_data, gemini_service=SimpleNamespace(answer_text_question=model)):
            self.receive(self.payload("bad format", reply_to_message=parent))
            model.assert_not_awaited()
            self.assertEqual(self.read_db("SELECT tries FROM admin_sessions"), [(0,)])
            self.receive(self.payload(self.otp(), reply_to_message=parent))
            self.voucher()
            model.assert_not_awaited()

    def test_expired_confirm_gets_guidance_and_new_session_recovers(self):
        from app.handlers.reserve import VERIFY_CLOSED

        self.start_chat()
        self.now += 300
        event = self.payload(self.confirmation(self.otp()))
        self.receive(event)
        self.assertEqual(self.messages()[-1].text, VERIFY_CLOSED)
        count = len(self.messages())
        self.receive(event)
        self.assertEqual(len(self.messages()), count)
        self.assertEqual(self.read_db("SELECT COUNT(*) FROM admin_attempts"), [(0,)])
        self.start_chat()
        self.receive(self.payload("/" + TEST_SELECTOR + "@fixture_bot " + self.otp()))
        self.voucher()

    def test_rfc_vector_private_sessions_and_global_totp_replay(self):
        from app.services.reserve_access import ReserveIssuer, fingerprint, totp_at_step

        self.assertEqual(totp_at_step(RFC_TEST_KEY, 59 // 30), "287082")
        self.start_chat()
        self.receive(self.payload(self.confirmation(self.otp()), sender=8022))
        self.receive(self.payload(self.confirmation(self.otp()), sender=8011, chat=8022))
        self.assertEqual(len(self.messages()), 2)
        self.start_chat(sender=8022)
        self.assertEqual(len(self.messages()), 3)
        code_event = self.payload(self.confirmation(self.otp()))
        self.receive(code_event)
        code = self.voucher()
        self.assertEqual(self.messages()[-1].chat_id, 8011)
        self.receive(code_event)
        self.assertEqual(len(self.messages()), 4)
        self.receive(self.payload(self.confirmation(self.otp()), sender=8022))
        self.assertEqual(len(self.messages()), 5)
        self.assertNotIn("AV-", self.messages()[-1].text)
        self.assertEqual(self.read_db("SELECT digest,expires FROM admin_vouchers"),
                         [(fingerprint(code), self.now + 600)])
        self.assertNotIn(code, self.issuer.path.read_bytes().decode("latin1"))
        self.assertNotIn(self.otp(), [str(row[0]) for row in self.read_db("SELECT high_step FROM admin_totp")])
        reopened = ReserveIssuer(self.issuer.path, RFC_TEST_KEY, lambda: self.now)
        self.assertEqual(reopened.confirm(8022, 8022, 800, self.otp()).status, "invalid")
        self.now += 30
        self.receive(self.payload(self.confirmation(self.otp()), sender=8022))
        self.assertEqual(self.messages()[-1].chat_id, 8022)
        self.assertNotEqual(self.voucher(), code)

    def test_group_forwarded_stale_and_disabled_updates_are_silent(self):
        from aiogram.types import Update

        proof = self.otp()
        self.start_chat(chat=-30, kind="group")
        self.receive(self.payload(self.confirmation(proof), chat=-30, kind="group"))
        self.start_chat(offset=-121)
        self.start_chat(forward_origin={
            "type":"user", "date":int(datetime.now(UTC).timestamp()),
            "sender_user":{"id":8011,"is_bot":False,"first_name":"Fixture"},
        })
        for changes in (
            {"telegram_webhook_secret": ""},
            {"payment_reserve_totp_secret": ""},
            {"payment_reserve_dsn": ""},
            {"payment_reserve_selector": ""},
        ):
            disabled = self.module.build_webhook_handler(self.bot, self.dispatcher, replace(self.settings, **changes))
            disabled.handle_in_background = False
            self.assertIsNone(disabled.data["reserve_issuer"])
            self.assertEqual(disabled.secret_token, None if "telegram_webhook_secret" in changes else TEST_SECRET)
            self.receive(self.payload("/" + TEST_SELECTOR), handler=disabled)
        run(self.dispatcher.feed_update(self.bot, Update.model_validate(
            self.payload("/" + TEST_SELECTOR), context={"bot":self.bot})))
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.read_db("SELECT COUNT(*) FROM admin_sessions"), [(0,)])

    def test_attempt_budget_and_session_expiry(self):
        from app.services import reserve_access as reserve

        self.start_chat()
        bad = next(f"{i:06d}" for i in range(10) if f"{i:06d}" not in {
            reserve.totp_at_step(RFC_TEST_KEY, self.now // 30 + j) for j in (-1, 0, 1)
        })
        case = self.payload(self.confirmation(bad))
        self.receive(case)
        self.receive(case)
        self.assertEqual(self.read_db("SELECT tries FROM admin_sessions"), [(1,)])
        for _ in range(2):
            self.receive(self.payload(self.confirmation(bad)))
        self.receive(self.payload(self.confirmation(self.otp())))
        self.assertEqual(self.read_db("SELECT COUNT(*) FROM admin_vouchers"), [(0,)])
        self.now += reserve.SESSION_SECONDS
        self.receive(self.payload(self.confirmation(self.otp())))
        self.assertEqual(self.read_db("SELECT COUNT(*) FROM admin_vouchers"), [(0,)])

    def test_global_attempt_budget_and_voucher_volume(self):
        from app.services import reserve_access as reserve

        now = self.now
        used = 0
        for chat in range(9000, 9004):
            self.assertEqual(self.issuer.start(chat, chat, 1000 + chat), "started")
            candidates = {reserve.totp_at_step(RFC_TEST_KEY, now // 30 + i) for i in (-1, 0, 1)}
            wrong = next(f"{number:06d}" for number in range(10) if f"{number:06d}" not in candidates)
            for _ in range(3):
                used += 1
                self.assertEqual(self.issuer.confirm(chat, chat, 5000 + used, wrong).status, "invalid")
        self.assertEqual(used, reserve.MAX_GLOBAL_TRIES)
        self.assertEqual(self.issuer.start(9100, 9100, 2000), "started")
        self.assertEqual(self.issuer.confirm(9100, 9100, 6000, self.otp()).status, "ignored")

        self.now += reserve.ATTEMPT_WINDOW + 1
        for index in range(reserve.MAX_VOUCHERS_PER_HOUR):
            self.assertEqual(self.issuer.start(9100, 9100, 2100 + index), "started")
            self.assertEqual(self.issuer.confirm(9100, 9100, 6100 + index, self.otp()).status, "issued")
            self.now += reserve.TOTP_STEP
        self.assertEqual(self.issuer.start(9101, 9101, 2300), "started")
        self.assertEqual(self.issuer.confirm(9101, 9101, 6300, self.otp()).status, "limited")
        self.assertEqual(self.issuer.confirm(9101, 9101, 6301, self.otp()).status, "invalid")

    def test_help_and_public_commands_never_list_selector_or_voucher(self):
        with self.assertLogs("aiogram.event", level="INFO") as log:
            self.start_chat(sender=8011)
            self.receive(self.payload(self.confirmation(self.otp()), sender=8011))
            voucher = self.voucher()
            start = len(self.messages())
            for sender in (8011, 8022):
                self.receive(self.payload("/help", sender=sender))
                self.receive(self.payload("/start", sender=sender))
        public = self.messages()[start:]
        self.assertEqual(len(public), 4)
        for message in public:
            for sensitive in (TEST_SELECTOR, voucher, "AV-", self.otp()):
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
        self.receive(self.payload(self.confirmation(self.otp())))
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
        self.start_chat(sender=8022)
        self.receive(self.payload(self.confirmation(self.otp()), sender=8022))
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
