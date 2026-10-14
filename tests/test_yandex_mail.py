import imaplib
import json
import sqlite3
import ssl
import tempfile
import unittest
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from english_tony_bot import bot
from english_tony_bot.config import Settings
from english_tony_bot.integrations.yandex_mail import YandexMailGateway, parse_message
from english_tony_bot.mail_handlers import MailChecker
from english_tony_bot.storage.mail import MailStore


def sample(subject="Русская тема", body="Текст письма"):
    message = EmailMessage()
    message["From"] = "Иван Петров <ivan@example.invalid>"
    message["To"] = "user@example.invalid"
    message["Subject"] = subject
    message["Date"] = "Mon, 12 Oct 2026 10:45:00 +0000"
    message["Message-ID"] = "<message@example.invalid>"
    message.set_content(body, charset="utf-8")
    return message


class FakeIMAP:
    def __init__(self):
        self.messages = {1: sample().as_bytes()}
        self.validity = b"100"
        self.calls = []
        self.logged_out = False

    def login(self, username, credential):
        self.calls.append(("LOGIN", username))  # Never retain credentials.
        return "OK", [b"logged in"]

    def select(self, mailbox, readonly=False):
        if not readonly or mailbox != "INBOX":
            raise AssertionError("Writable mailbox forbidden")
        self.calls.append(("EXAMINE", mailbox, readonly))
        return "OK", [str(len(self.messages)).encode()]

    def response(self, name):
        self.calls.append(("RESPONSE", name))
        return name, [self.validity]

    def uid(self, operation, *args):
        self.calls.append((operation, *args))
        if operation == "SEARCH":
            if args != (None, "ALL"):
                raise AssertionError("Unexpected search")
            return "OK", [b" ".join(str(uid).encode() for uid in self.messages)]
        if operation == "FETCH" and args[1] == "(BODY.PEEK[])":
            return "OK", [(b"literal", self.messages[int(args[0])]), b")"]
        raise AssertionError("Mutation or non-PEEK operation forbidden")

    def logout(self):
        self.logged_out = True
        self.calls.append(("LOGOUT",))
        return "BYE", []

    def store(self, *args):
        raise AssertionError("STORE forbidden")

    def expunge(self, *args):
        raise AssertionError("EXPUNGE forbidden")

    def close(self):
        raise AssertionError("CLOSE forbidden")

    def copy(self, *args):
        raise AssertionError("COPY forbidden")

    def move(self, *args):
        raise AssertionError("MOVE forbidden")


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeIMAP()
        # Opaque fake supplied to fake IMAP; no app password values in tests.
        self.credential = Mock()
        self.gateway = YandexMailGateway(host="imap.yandex.com", port=993,
                                        username="user@example.invalid", app_password=self.credential)
        self.factory = patch("english_tony_bot.integrations.yandex_mail.imaplib.IMAP4_SSL", return_value=self.fake)
        self.imap = self.factory.start()
        self.addCleanup(self.factory.stop)

    def test_tls_configuration_and_readonly_peek(self):
        mailbox, messages = self.gateway.fetch_new(lambda mailbox: set())
        args, kwargs = self.imap.call_args
        self.assertEqual(args, ("imap.yandex.com", 993))
        self.assertIsInstance(kwargs["ssl_context"], ssl.SSLContext)
        self.assertEqual(kwargs["ssl_context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(kwargs["ssl_context"].check_hostname)
        self.assertEqual(kwargs["timeout"], 20)
        self.assertIn(("EXAMINE", "INBOX", True), self.fake.calls)
        self.assertIn(("FETCH", "1", "(BODY.PEEK[])"), self.fake.calls)
        self.assertTrue(self.fake.logged_out)
        self.assertEqual(json.loads(mailbox), ["imap.yandex.com", "user@example.invalid", "INBOX", 100])
        self.assertEqual(messages[0].uid, 1)

    def test_no_mutating_operations(self):
        self.gateway.fetch_new(lambda mailbox: set())
        self.assertTrue(all(call[0] in {"LOGIN", "EXAMINE", "RESPONSE", "SEARCH", "FETCH", "LOGOUT"} for call in self.fake.calls))
        self.assertFalse(any("Seen" in str(call) for call in self.fake.calls))

    def test_known_uids_not_refetched_and_limit_ten(self):
        self.fake.messages = {uid: sample().as_bytes() for uid in range(1, 15)}
        _, messages = self.gateway.fetch_new(lambda mailbox: {1, 2}, limit=99)
        self.assertEqual([m.uid for m in messages], list(range(3, 13)))
        self.assertEqual(len([call for call in self.fake.calls if call[0] == "FETCH"]), 10)

    def test_uidvalidity_changes_namespace(self):
        first, _ = self.gateway.fetch_new(lambda mailbox: set())
        self.fake.validity = b"101"
        second, _ = self.gateway.fetch_new(lambda mailbox: set())
        self.assertNotEqual(first, second)

    def test_account_changes_namespace(self):
        first, _ = self.gateway.fetch_new(lambda mailbox: set())
        self.gateway.username = "other@example.invalid"
        second, _ = self.gateway.fetch_new(lambda mailbox: set())
        self.assertNotEqual(first, second)

    def test_fetch_failure_logs_out(self):
        with patch.object(self.fake, "uid", return_value=("NO", [b"private details"])):
            with self.assertRaises(RuntimeError):
                self.gateway.fetch_new(lambda mailbox: set())
        self.assertTrue(self.fake.logged_out)

    def test_missing_uidvalidity_fails_safely(self):
        self.fake.validity = None
        with self.assertRaises(RuntimeError):
            self.gateway.fetch_new(lambda mailbox: set())
        self.assertTrue(self.fake.logged_out)

    def test_missing_credentials_does_not_connect(self):
        self.gateway._app_password = None
        with self.assertRaises(ValueError):
            self.gateway.fetch_new(lambda mailbox: set())
        self.imap.assert_not_called()

    def test_readonly_select_failure_stops_fetch(self):
        with patch.object(self.fake, "select", return_value=("NO", [])):
            with self.assertRaises(RuntimeError):
                self.gateway.fetch_new(lambda mailbox: set())
        self.assertFalse(any(call[0] == "FETCH" for call in self.fake.calls))


class MimeTests(unittest.TestCase):
    def test_russian_headers_and_plain_text(self):
        mail = parse_message(42, sample().as_bytes())
        self.assertEqual(mail.subject, "Русская тема")
        self.assertEqual(mail.from_name, "Иван Петров")
        self.assertEqual(mail.from_address, "ivan@example.invalid")
        self.assertEqual(mail.to, "user@example.invalid")
        self.assertEqual(mail.message_id, "<message@example.invalid>")
        self.assertIn("Текст письма", mail.text_body)
        self.assertIsNone(mail.html_body)

    def test_multipart_alternative_and_attachment(self):
        message = sample()
        message.add_alternative("<p>Русский HTML</p>", subtype="html", charset="utf-8")
        message.add_attachment(b"file bytes", maintype="application", subtype="pdf", filename="Отчёт.pdf")
        mail = parse_message(1, message.as_bytes())
        self.assertIn("Текст письма", mail.text_body)
        self.assertIn("Русский HTML", mail.html_body)
        self.assertEqual(mail.attachments[0].filename, "Отчёт.pdf")
        self.assertEqual(mail.attachments[0].mime_type, "application/pdf")
        self.assertEqual(mail.attachments[0].size_bytes, 10)
        self.assertNotIn("file bytes", mail.text_body)

    def test_html_only_is_stored_without_rendering(self):
        message = sample()
        message.set_content("<script>alert(1)</script>", subtype="html")
        mail = parse_message(1, message.as_bytes())
        self.assertEqual(mail.text_body, "")
        self.assertIn("<script>", mail.html_body)

    def test_inline_plain_text_is_body(self):
        message = sample()
        message["Content-Disposition"] = "inline"
        mail = parse_message(1, message.as_bytes())
        self.assertIn("Текст письма", mail.text_body)
        self.assertEqual(mail.attachments, ())

    def test_unknown_charset_uses_safe_fallback(self):
        mail = parse_message(1, b"Content-Type: text/plain; charset=unknown\r\n\r\nhello")
        self.assertEqual(mail.text_body, "hello")

    def test_attached_forwarded_mail_does_not_become_body(self):
        message = sample(body="Main body")
        message.add_attachment(sample(body="Forwarded private body"), filename="forward.eml")
        mail = parse_message(1, message.as_bytes())
        self.assertNotIn("Forwarded", mail.text_body)
        self.assertEqual(mail.attachments[0].mime_type, "message/rfc822")
        self.assertGreater(mail.attachments[0].size_bytes, 0)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "mail.db"
        self.store = MailStore(self.path)
        self.mail = parse_message(1, sample().as_bytes())

    def test_repeat_uid_does_not_duplicate(self):
        self.assertEqual(self.store.save_new("mailbox", [self.mail, self.mail]), [self.mail])
        self.assertEqual(self.store.save_new("mailbox", [self.mail]), [])
        self.assertEqual(MailStore(self.path).known_uids("mailbox"), {1})

    def test_same_uid_different_mailbox_is_new(self):
        self.store.save_new("one", [self.mail])
        self.assertEqual(self.store.save_new("two", [self.mail]), [self.mail])

    def test_body_and_metadata_persisted(self):
        message = sample()
        message.add_attachment(b"bytes", maintype="application", subtype="pdf", filename="report.pdf")
        self.store.save_new("mailbox", [parse_message(1, message.as_bytes())])
        with closing(sqlite3.connect(self.path)) as connection:
            connection.row_factory = sqlite3.Row
            row = dict(connection.execute("SELECT * FROM mail_messages").fetchone())
        self.assertIn("Текст письма", row["text_body"])
        self.assertEqual(row["from_name"], "Иван Петров")
        self.assertEqual(json.loads(row["attachments_json"])[0]["size_bytes"], 5)
        self.assertTrue(row["fetched_at"])


class MailHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        bot.initialize(Settings(data_dir=self.root), Mock())
        bot.ALLOWED_TELEGRAM_USER_IDS = {"123"}
        bot.mail_enabled = True
        self.fake = FakeIMAP()
        gateway = YandexMailGateway(host="imap.yandex.com", port=993,
                                   username="user@example.invalid", app_password=Mock())
        bot.mail_checker = MailChecker(gateway, MailStore(self.root / "mail.db"))
        self.factory = patch("english_tony_bot.integrations.yandex_mail.imaplib.IMAP4_SSL", return_value=self.fake)
        self.imap = self.factory.start()
        self.addCleanup(self.factory.stop)
        self.update = NS(effective_user=NS(id=123), effective_chat=NS(id=123), message=NS(reply_text=AsyncMock()))

    async def test_second_check_does_not_show_old_messages(self):
        await bot.mail_check_command(self.update, None)
        first = self.update.message.reply_text.await_args.args[0]
        self.assertIn("Новые письма: 1", first)
        self.assertIn("Русская тема", first)
        self.assertIn("12.10.2026 13:45", first)
        self.assertNotIn("Текст письма", first)
        self.assertIsNone(self.update.message.reply_text.await_args.kwargs["parse_mode"])
        await bot.mail_check_command(self.update, None)
        self.assertEqual(self.update.message.reply_text.await_args.args[0], "📬 Новые письма: 0")
        self.assertEqual(len([call for call in self.fake.calls if call[0] == "FETCH"]), 1)

    async def test_disabled_does_not_connect_or_create_database(self):
        bot.mail_enabled = False
        await bot.mail_check_command(self.update, None)
        self.imap.assert_not_called()
        self.assertFalse((self.root / "mail.db").exists())
        self.assertIn("отключена", self.update.message.reply_text.await_args.args[0])

    async def test_whitelist_denial(self):
        bot.ALLOWED_TELEGRAM_USER_IDS = {"456"}
        await bot.mail_check_command(self.update, None)
        self.imap.assert_not_called()
        self.assertIn("приватный бот", self.update.message.reply_text.await_args.args[0])

    async def test_empty_whitelist_denies_mail_access(self):
        bot.ALLOWED_TELEGRAM_USER_IDS = set()
        await bot.mail_check_command(self.update, None)
        self.imap.assert_not_called()

    async def test_group_denial(self):
        self.update.effective_chat.id = -100
        await bot.mail_check_command(self.update, None)
        self.imap.assert_not_called()
        self.assertIn("личном чате", self.update.message.reply_text.await_args.args[0])

    async def test_imap_failure_no_private_log_content(self):
        with patch.object(self.fake, "login", side_effect=imaplib.IMAP4.error("PRIVATE MAIL DETAILS")):
            with self.assertLogs("english_tony_bot.mail_handlers", level="WARNING") as logs:
                await bot.mail_check_command(self.update, None)
        self.assertNotIn("PRIVATE MAIL DETAILS", "\n".join(logs.output))
        self.update.message.reply_text.assert_awaited_once_with("⚠️ Не удалось проверить почту.")
        self.assertTrue(self.fake.logged_out)

    async def test_database_failure_does_not_fetch_or_suppress_future_retry(self):
        with patch.object(bot.mail_checker.store, "known_uids", side_effect=sqlite3.OperationalError("private")):
            with self.assertLogs("english_tony_bot.mail_handlers", level="WARNING"):
                await bot.mail_check_command(self.update, None)
        self.assertFalse(any(call[0] == "FETCH" for call in self.fake.calls))
        await bot.mail_check_command(self.update, None)
        self.assertIn("Новые письма: 1", self.update.message.reply_text.await_args.args[0])

    async def test_date_formatting_without_system_tzdata(self):
        from zoneinfo import ZoneInfoNotFoundError
        with patch("english_tony_bot.services.mail_rendering.ZoneInfo", side_effect=ZoneInfoNotFoundError):
            await bot.mail_check_command(self.update, None)
        self.assertIn("12.10.2026 13:45", self.update.message.reply_text.await_args.args[0])

    async def test_secret_configuration_repr_and_defaults(self):
        settings = Settings(yandex_imap_app_password=Mock(), yandex_imap_username="user@example.invalid")
        self.assertNotIn("yandex_imap_app_password", repr(settings))
        self.assertNotIn("user@example.invalid", repr(settings))
        self.assertFalse(Settings().yandex_mail_enabled)
        self.assertEqual(Settings().yandex_imap_port, 993)

    async def test_mail_state_survives_checker_restart(self):
        await bot.mail_check_command(self.update, None)
        bot.mail_checker = MailChecker(bot.mail_checker.gateway, MailStore(self.root / "mail.db"))
        await bot.mail_check_command(self.update, None)
        self.assertEqual(self.update.message.reply_text.await_args.args[0], "📬 Новые письма: 0")

    async def test_tls_failure_is_reported_without_exception_details(self):
        self.imap.side_effect = ssl.SSLError("private connection details")
        with self.assertLogs("english_tony_bot.mail_handlers", level="WARNING") as logs:
            await bot.mail_check_command(self.update, None)
        self.assertNotIn("private connection details", "\n".join(logs.output))
        self.update.message.reply_text.assert_awaited_once_with("⚠️ Не удалось проверить почту.")

    async def test_invalid_mail_port_does_not_break_disabled_bot_config(self):
        import os
        with patch.dict(os.environ, {"YANDEX_IMAP_PORT": "invalid"}), patch("english_tony_bot.config.load_dotenv"):
            settings = Settings.from_env()
        self.assertEqual(settings.yandex_imap_port, 0)


if __name__ == "__main__":
    unittest.main()
