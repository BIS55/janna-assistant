import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from english_tony_bot.config import Settings
from english_tony_bot.mail_handlers import MailChecker, check_mail
from english_tony_bot.services.mail_classifier import MailClassifier
from english_tony_bot.services.mail_processor import MailProcessor
from english_tony_bot.services.mail_reply_drafter import MailReplyDrafter
from english_tony_bot.services.mail_watcher import MailWatcher, start_mail_watcher, stop_mail_watcher
from english_tony_bot.storage.mail import MailStore, SCHEMA, AI_COLUMNS
from test_mail_classifier import FakeGateway, email_message, valid_result
from test_mail_reply_drafter import SIGNATURE, response


class WatcherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "mail.db"
        self.store = MailStore(self.path)
        self.gateway = FakeGateway()
        self.ai_failure = None
        async def respond(**kwargs):
            if self.ai_failure:
                raise self.ai_failure
            if kwargs["text"]["format"]["name"] == "mail_analysis":
                value = valid_result()
                subject = json.loads(kwargs["input"][0]["content"][0]["text"])["subject"]
                value["category"] = "information" if subject == "information" else "question"
                return NS(status="completed", output_text=json.dumps(value))
            return response()
        self.client = NS(responses=NS(create=AsyncMock(side_effect=respond)))
        self.checker = MailChecker(self.gateway, self.store, MailClassifier(self.client, "model"),
                                   MailReplyDrafter(self.client, "model", signature=SIGNATURE))
        self.bot = NS(send_message=AsyncMock())
        self.settings = Settings(yandex_mail_enabled=True, mail_auto_check_enabled=True,
                                 mail_notification_chat_id=123, allowed_telegram_user_ids=frozenset({"123"}))
        self.watcher = MailWatcher(self.checker, self.bot, self.settings, startup_delay=0)
        self.addAsyncCleanup(self.watcher.stop)
        self.update = NS(effective_user=NS(id=123), effective_chat=NS(id=123), message=NS(reply_text=AsyncMock()))

    def requests(self, name):
        return [call for call in self.client.responses.create.await_args_list if call.kwargs["text"]["format"]["name"] == name]

    def row(self, uid=1):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.row_factory = sqlite3.Row
            return dict(connection.execute("SELECT * FROM mail_messages WHERE uid=?", (uid,)).fetchone())

    async def test_disabled_watcher_does_not_start(self):
        self.watcher.settings = replace(self.settings, mail_auto_check_enabled=False)
        self.watcher.start()
        self.assertIsNone(self.watcher._task)
        self.bot.send_message.assert_not_awaited()
        self.assertFalse(self.path.exists())

    async def test_mail_disabled_watcher_does_not_start(self):
        self.watcher.settings = replace(self.settings, yandex_mail_enabled=False)
        with self.assertLogs("english_tony_bot.services.mail_watcher", level="WARNING"):
            self.watcher.start()
        self.assertIsNone(self.watcher._task)

    async def test_missing_chat_id_warns_without_starting(self):
        self.watcher.settings = replace(self.settings, mail_notification_chat_id=None)
        with self.assertLogs("english_tony_bot.services.mail_watcher", level="WARNING") as logs:
            self.watcher.start()
        self.assertIn("notification chat is not configured", "\n".join(logs.output))
        self.assertIsNone(self.watcher._task)

    async def test_whitelist_and_private_recipient_are_required(self):
        for values in (dict(allowed_telegram_user_ids=frozenset()),
                       dict(allowed_telegram_user_ids=frozenset({"456"})),
                       dict(allowed_telegram_user_ids=frozenset({"123", "invalid"})),
                       dict(mail_notification_chat_id=-100)):
            self.watcher.settings = replace(self.settings, **values)
            with self.assertLogs("english_tony_bot.services.mail_watcher", level="WARNING"):
                self.watcher.start()
            self.assertIsNone(self.watcher._task)

    async def test_lifecycle_starts_once_and_joins_on_stop(self):
        entered = asyncio.Event()
        async def cycle():
            entered.set()
        application = NS(bot_data={"mail_watcher": self.watcher})
        self.watcher.run_once = AsyncMock(side_effect=cycle)
        await start_mail_watcher(application)
        task = self.watcher._task
        await start_mail_watcher(application)
        self.assertIs(self.watcher._task, task)
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(stop_mail_watcher(application), 1)
        self.assertTrue(task.done())
        self.assertIsNone(self.watcher._task)
        await stop_mail_watcher(application)

    async def test_shutdown_interrupts_startup_delay_without_any_cycle(self):
        self.watcher.startup_delay = 60
        self.watcher.run_once = AsyncMock()
        self.watcher.start()
        await asyncio.wait_for(self.watcher.stop(), 1)
        self.watcher.run_once.assert_not_awaited()

    async def test_shutdown_finishes_current_cycle_without_cancelling(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def cycle():
            entered.set()
            await release.wait()
        self.watcher.run_once = AsyncMock(side_effect=cycle)
        self.watcher.start()
        await asyncio.wait_for(entered.wait(), 1)
        task = self.watcher._task
        stop = asyncio.create_task(self.watcher.stop())
        await asyncio.sleep(0)
        self.assertFalse(stop.done())
        self.assertFalse(task.cancelled())
        release.set()
        await asyncio.wait_for(stop, 1)
        self.assertTrue(task.done())

    async def test_loop_waits_configured_interval_after_each_cycle(self):
        self.watcher.run_once = AsyncMock()
        self.watcher._wait = AsyncMock(side_effect=[False, False, True])
        await self.watcher._run()
        self.assertEqual(self.watcher.run_once.await_count, 2)
        self.assertEqual([call.args[0] for call in self.watcher._wait.await_args_list], [0, 60, 60])

    async def test_unexpected_cycle_failure_does_not_abort_next_iteration(self):
        self.watcher.run_once = AsyncMock(side_effect=[TimeoutError("PRIVATE DETAILS"), None])
        self.watcher._wait = AsyncMock(side_effect=[False, False, True])
        with self.assertLogs("english_tony_bot.services.mail_watcher", level="WARNING") as logs:
            await self.watcher._run()
        self.assertNotIn("PRIVATE DETAILS", "\n".join(logs.output))
        self.assertEqual(self.watcher.run_once.await_count, 2)

    async def test_interval_config_defaults_and_minimum(self):
        self.assertFalse(Settings().mail_auto_check_enabled)
        self.assertEqual(Settings().mail_auto_check_interval_seconds, 60)
        for raw, expected in (("1", 30), ("0", 30), ("-5", 30), ("90", 90), ("invalid", 60), ("9" * 200, 86400)):
            with patch.dict(os.environ, {"MAIL_AUTO_CHECK_INTERVAL_SECONDS": raw}, clear=True), patch("english_tony_bot.config.load_dotenv"):
                self.assertEqual(Settings.from_env().mail_auto_check_interval_seconds, expected)
        direct = MailWatcher(self.checker, self.bot, replace(self.settings, mail_auto_check_interval_seconds=0))
        self.assertEqual(direct.interval, 30)

    async def test_invalid_recipient_config_is_safe_and_repr_private(self):
        with patch.dict(os.environ, {"MAIL_NOTIFICATION_CHAT_ID": "invalid"}, clear=True), patch("english_tony_bot.config.load_dotenv"):
            self.assertIsNone(Settings.from_env().mail_notification_chat_id)
        self.assertNotIn("mail_notification_chat_id", repr(self.settings))

    async def test_no_mail_sends_nothing_automatically_but_manual_reports_zero(self):
        self.gateway.messages = []
        await self.watcher.run_once()
        self.bot.send_message.assert_not_awaited()
        await check_mail(self.update, self.checker, enabled=True)
        self.update.message.reply_text.assert_awaited_once_with("📬 Новые письма: 0", parse_mode=None)

    async def test_new_question_classifies_drafts_and_notifies_one_explicit_chat(self):
        await self.watcher.run_once()
        self.assertEqual(len(self.requests("mail_analysis")), 1)
        self.assertEqual(len(self.requests("mail_reply_draft")), 1)
        self.bot.send_message.assert_awaited_once()
        kwargs = self.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 123)
        self.assertIn("Предлагаемый ответ", kwargs["text"])
        self.assertIsNotNone(self.row()["telegram_presented_at"])

    async def test_information_has_summary_and_no_draft(self):
        self.gateway.messages = [replace(email_message(), subject="information")]
        await self.watcher.run_once()
        self.assertEqual(len(self.requests("mail_analysis")), 1)
        self.assertEqual(len(self.requests("mail_reply_draft")), 0)
        self.assertIn("Тип: Информация", self.bot.send_message.await_args.kwargs["text"])

    async def test_multiple_mails_are_sequential_and_each_delivered(self):
        self.gateway.messages = [email_message(uid) for uid in range(1, 6)]
        await self.watcher.run_once()
        self.assertEqual(self.bot.send_message.await_count, 5)
        self.assertEqual(len(self.requests("mail_analysis")), 5)
        self.assertEqual(len(self.requests("mail_reply_draft")), 5)
        self.assertTrue(all(self.row(uid)["telegram_presented_at"] for uid in range(1, 6)))

    async def test_one_telegram_failure_does_not_abort_remaining_uids(self):
        self.gateway.messages = [email_message(uid) for uid in range(1, 6)]
        self.bot.send_message.side_effect = [None, None, RuntimeError("PRIVATE MESSAGE"), None, None]
        with self.assertLogs("english_tony_bot.mail_handlers", level="WARNING") as logs:
            await self.watcher.run_once()
        self.assertNotIn("PRIVATE MESSAGE", "\n".join(logs.output))
        self.assertIsNone(self.row(3)["telegram_presented_at"])
        self.assertIsNotNone(self.row(4)["telegram_presented_at"])
        self.assertIsNotNone(self.row(5)["telegram_presented_at"])
        self.bot.send_message.side_effect = None
        await self.watcher.run_once()
        self.assertEqual(len(self.requests("mail_analysis")), 5)
        self.assertEqual(len(self.requests("mail_reply_draft")), 5)
        self.assertIsNotNone(self.row(3)["telegram_presented_at"])

    async def test_one_ai_failure_does_not_abort_later_mails(self):
        self.gateway.messages = [email_message(uid) for uid in range(1, 6)]
        classify = self.checker.classifier.classify
        count = 0
        async def fail_third(mail):
            nonlocal count
            count += 1
            if count == 3:
                raise RuntimeError("private")
            return await classify(mail)
        with patch.object(self.checker.classifier, "classify", side_effect=fail_third):
            with self.assertLogs("english_tony_bot.mail_handlers", level="WARNING"):
                await self.watcher.run_once()
        self.assertIsNone(self.row(3)["ai_analyzed_at"])
        self.assertIsNotNone(self.row(4)["ai_analyzed_at"])
        self.assertIsNotNone(self.row(5)["telegram_presented_at"])

    async def test_imap_failure_is_silent_to_chat_and_next_cycle_retries(self):
        with patch.object(self.gateway, "fetch_new", side_effect=TimeoutError("PRIVATE MAILBOX")):
            with self.assertLogs("english_tony_bot.mail_handlers", level="WARNING"):
                await self.watcher.run_once()
        self.bot.send_message.assert_not_awaited()
        await self.watcher.run_once()
        self.assertIsNotNone(self.row()["telegram_presented_at"])

    async def test_ai_failure_remains_pending_without_repeated_warning_notifications(self):
        self.ai_failure = RuntimeError("PRIVATE AI DETAILS")
        for _ in range(2):
            with self.assertLogs("english_tony_bot.mail_handlers", level="WARNING"):
                await self.watcher.run_once()
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertIsNone(self.row()["ai_analyzed_at"])
        self.ai_failure = None
        await self.watcher.run_once()
        self.assertIsNotNone(self.row()["reply_drafted_at"])
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_restart_reuses_cached_analysis_draft_and_does_not_repeat_delivered_uid(self):
        self.bot.send_message.side_effect = RuntimeError("delivery failed")
        with self.assertLogs("english_tony_bot.mail_handlers", level="WARNING"):
            await self.watcher.run_once()
        self.assertIsNone(self.row()["telegram_presented_at"])
        self.checker = MailChecker(self.gateway, MailStore(self.path), MailClassifier(self.client, "model"),
                                   MailReplyDrafter(self.client, "model", signature=SIGNATURE))
        restarted = MailWatcher(self.checker, self.bot, self.settings)
        self.bot.send_message.side_effect = None
        await restarted.run_once()
        await restarted.run_once()
        self.assertEqual(len(self.requests("mail_analysis")), 1)
        self.assertEqual(len(self.requests("mail_reply_draft")), 1)
        self.assertEqual(self.bot.send_message.await_count, 2)  # One failure, one success.

    async def test_manual_and_automatic_checks_share_lock_and_do_not_race(self):
        await asyncio.gather(self.watcher.run_once(), check_mail(self.update, self.checker, enabled=True))
        self.assertEqual(len(self.requests("mail_analysis")), 1)
        self.assertEqual(len(self.requests("mail_reply_draft")), 1)
        self.assertEqual(self.gateway.fetched, [1])
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.update.message.reply_text.assert_awaited_once_with("📬 Новые письма: 0", parse_mode=None)

    async def test_auto_does_not_reprocess_preexisting_archive(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.executescript(SCHEMA)
            connection.execute("INSERT INTO mail_messages VALUES ('box',1,'id','from','name','subject','date','fetched','to','body',NULL,'[]')")
        await self.watcher.run_once()
        self.client.responses.create.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()

    async def test_legacy_no_ai_delivery_can_retry_without_replaying_old_archive(self):
        self.checker.classifier = None
        self.checker.drafter = None
        self.bot.send_message.side_effect = RuntimeError("delivery failed")
        with self.assertLogs("english_tony_bot.mail_handlers", level="WARNING"):
            await self.watcher.run_once()
        self.assertIsNone(self.row()["telegram_presented_at"])
        self.bot.send_message.side_effect = None
        await self.watcher.run_once()
        await self.watcher.run_once()
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.client.responses.create.assert_not_awaited()
        self.assertIsNotNone(self.row()["telegram_presented_at"])

    async def test_legacy_no_ai_does_not_replay_migrated_old_rows(self):
        self.checker.classifier = None
        self.checker.drafter = None
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.executescript(SCHEMA)
            connection.execute("INSERT INTO mail_messages VALUES ('box',1,'id','from','name','subject','date','fetched','to','body',NULL,'[]')")
        await self.watcher.run_once()
        self.bot.send_message.assert_not_awaited()

    async def test_stop_while_waiting_for_manual_lock_does_not_start_another_fetch(self):
        async with self.checker.delivery_lock:
            task = asyncio.create_task(self.watcher.run_once())
            await asyncio.sleep(0)
            self.watcher._stop.set()
        await task
        self.assertEqual(self.gateway.fetched, [])
        self.client.responses.create.assert_not_awaited()

    async def test_stop_after_current_uid_leaves_other_uids_pending(self):
        self.gateway.messages = [email_message(uid) for uid in range(1, 4)]
        async def delivered(**kwargs):
            self.watcher._stop.set()
        self.bot.send_message.side_effect = delivered
        await self.watcher.run_once()
        self.assertIsNotNone(self.row(1)["telegram_presented_at"])
        self.assertIsNone(self.row(2)["ai_analyzed_at"])
        self.assertIsNone(self.row(3)["telegram_presented_at"])
        self.assertEqual(len(self.requests("mail_analysis")), 1)

    async def test_manual_delivery_failure_still_processes_other_uids(self):
        self.gateway.messages = [email_message(uid) for uid in range(1, 4)]
        self.update.message.reply_text.side_effect = [RuntimeError("failed"), None, None]
        with self.assertLogs("english_tony_bot.mail_handlers", level="WARNING"):
            with self.assertRaises(RuntimeError):
                await check_mail(self.update, self.checker, enabled=True)
        self.assertIsNone(self.row(1)["telegram_presented_at"])
        self.assertIsNotNone(self.row(2)["telegram_presented_at"])
        self.assertIsNotNone(self.row(3)["telegram_presented_at"])


if __name__ == "__main__":
    unittest.main()
