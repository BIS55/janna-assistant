import csv
from contextlib import closing
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from english_tony_bot import bot
from english_tony_bot.config import Settings
from english_tony_bot.storage.chat_history import ChatHistory, UPLOAD_COLUMNS


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "chat_log.db"
        self.history = ChatHistory(self.path)

    def record(self, user=123, role="user", message_type="text", text="Вопрос", filename=None):
        return self.history.record(
            telegram_user_id=user, telegram_username="person", chat_id=user,
            conversation_id="conv_test", role=role, message_type=message_type,
            text=text, filename=filename,
        )

    def rows(self, user=123):
        return list(csv.DictReader(io.StringIO(self.history.export_csv(user).decode("utf-8-sig"))))

    def test_creation_schema_and_reinitialization_preserve_rows(self):
        self.assertTrue(self.history.initialize())
        self.assertTrue(self.path.exists())
        self.assertTrue(self.record())
        self.assertTrue(ChatHistory(self.path).initialize())
        self.assertTrue(self.history.initialize())
        self.assertEqual(len(self.rows()), 1)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
        self.assertEqual(columns, {"id", "created_at", "telegram_user_id", "telegram_username", "chat_id", "conversation_id", "role", "message_type", "text", "filename", *UPLOAD_COLUMNS})

    def test_user_assistant_and_metadata(self):
        self.assertTrue(self.record(text="Привет"))
        self.assertTrue(self.record(role="assistant", text="Ответ"))
        rows = self.rows()
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertEqual([r["text"] for r in rows], ["Привет", "Ответ"])
        self.assertTrue(all(r["conversation_id"] == "conv_test" for r in rows))
        with closing(sqlite3.connect(self.path)) as connection, connection:
            metadata = connection.execute("SELECT telegram_user_id, telegram_username, chat_id FROM messages").fetchall()
        self.assertEqual(metadata, [(123, "person", 123), (123, "person", 123)])

    def test_stats_count_requests_not_assistant_types(self):
        for kind in ("text", "photo", "document"):
            self.record(message_type=kind)
            self.record(role="assistant", message_type=kind, text="Ответ")
        self.record(user=456)
        stats = self.history.stats(123)
        self.assertEqual({key: stats[key] for key in ("user_messages", "assistant_messages", "text_requests", "photos", "documents")},
                         dict(user_messages=3, assistant_messages=3, text_requests=1, photos=1, documents=1))
        user_rows = [row for row in self.rows() if row["role"] == "user"]
        self.assertEqual(stats["first_message"], user_rows[0]["timestamp"])
        self.assertEqual(stats["last_message"], user_rows[-1]["timestamp"])

    def test_empty_history_stats_and_csv(self):
        stats = self.history.stats(123)
        self.assertEqual(stats["user_messages"], 0)
        self.assertEqual(stats["assistant_messages"], 0)
        self.assertIsNone(stats["first_message"])
        self.assertEqual(self.rows(), [])

    def test_export_user_scope_headers_and_csv_quoting(self):
        self.record(text='Привет, "мир"\nСтрока', filename="report.csv")
        self.record(user=456, text="OTHER USER PRIVATE")
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(list(rows[0]), ["timestamp", "role", "message_type", "text", "filename", "conversation_id", *UPLOAD_COLUMNS])
        self.assertEqual(rows[0]["text"], 'Привет, "мир"\nСтрока')
        self.assertNotIn(b"OTHER USER PRIVATE", self.history.export_csv(123))

    def test_export_neutralizes_spreadsheet_formulas(self):
        self.record(text="=1+1", filename="@formula")
        self.assertEqual(self.rows()[0]["text"], "'=1+1")
        self.assertEqual(self.rows()[0]["filename"], "'@formula")

    def test_configured_secrets_are_redacted(self):
        self.history = ChatHistory(self.path, sensitive_values=("test-token", "test-key"))
        self.record(text="test-token test-key", filename="test-key.txt")
        with closing(sqlite3.connect(self.path)) as connection, connection:
            text, filename = connection.execute("SELECT text, filename FROM messages").fetchone()
        self.assertEqual(text, "[REDACTED] [REDACTED]")
        self.assertEqual(filename, "[REDACTED].txt")
        self.assertNotIn(b"test-key", self.path.read_bytes())
        self.assertNotIn(b"test-token", self.path.read_bytes())

    def test_sqlite_failure_is_safe_and_recovery_is_automatic(self):
        with patch("english_tony_bot.storage.chat_history.sqlite3.connect", side_effect=sqlite3.OperationalError("private content")):
            with self.assertLogs("english_tony_bot.storage.chat_history", level="WARNING") as logs:
                self.assertFalse(self.history.initialize())
                self.assertFalse(self.record())
                self.assertIsNone(self.history.stats(123))
                self.assertIsNone(self.history.export_csv(123))
        self.assertNotIn("private content", "\n".join(logs.output))
        self.assertTrue(self.record())
        self.assertEqual(len(self.rows()), 1)

    def test_locked_database_recovers_without_losing_existing_rows(self):
        self.record(text="old")
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN EXCLUSIVE")
            with self.assertLogs("english_tony_bot.storage.chat_history", level="WARNING"):
                self.assertFalse(self.record(text="blocked"))
        self.assertTrue(self.record(text="new"))
        self.assertEqual([r["text"] for r in self.rows()], ["old", "new"])


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.client = Mock()
        self.client.conversations.create = AsyncMock(return_value=NS(id="conv_test"))
        self.client.responses.create = AsyncMock(return_value=NS(output_text="Ответ", output=[]))
        self.settings = Settings(data_dir=Path(self.directory.name))
        bot.initialize(self.settings, self.client)
        self.update = NS(
            effective_user=NS(id=123, username="user"), effective_chat=NS(id=123),
            message=NS(text="Вопрос", caption="Подпись", reply_text=AsyncMock(), reply_document=AsyncMock(),
                       photo=[NS(file_id="photo")], document=NS(file_name="report.pdf", file_size=10, file_id="doc", mime_type="application/pdf")),
        )
        self.context = NS(args=["456"], bot=NS(send_chat_action=AsyncMock(), get_file=AsyncMock(return_value=NS(download_as_bytearray=AsyncMock(return_value=bytearray(b"BINARY-MUST-NOT-BE-STORED"))))))

    def rows(self, user=123):
        return list(csv.DictReader(io.StringIO(bot.chat_history.export_csv(user).decode("utf-8-sig"))))

    async def test_text_records_input_and_answer(self):
        await bot.handle_text(self.update, self.context)
        self.assertEqual([r["text"] for r in self.rows()], ["Вопрос", "Ответ"])
        self.assertEqual([r["conversation_id"] for r in self.rows()], ["conv_test", "conv_test"])

    async def test_photo_records_caption_and_answer_without_bytes(self):
        await bot.handle_photo(self.update, self.context)
        rows = self.rows()
        self.assertEqual([r["message_type"] for r in rows], ["photo", "photo"])
        self.assertEqual([r["text"] for r in rows], ["Подпись", "Ответ"])
        self.assertNotIn(b"BINARY-MUST-NOT-BE-STORED", bot.chat_history.path.read_bytes())

    async def test_photo_without_caption_does_not_log_default_prompt(self):
        self.update.message.caption = None
        await bot.handle_photo(self.update, self.context)
        self.assertEqual(self.rows()[0]["text"], "")
        self.assertEqual(self.rows()[1]["text"], "Ответ")

    async def test_document_records_filename_caption_answer_without_bytes(self):
        await bot.handle_document(self.update, self.context)
        rows = self.rows()
        self.assertEqual([r["message_type"] for r in rows], ["document", "document"])
        self.assertEqual([r["filename"] for r in rows], ["report.pdf", "report.pdf"])
        self.assertEqual([r["text"] for r in rows], ["Подпись", "Ответ"])
        self.assertNotIn(b"BINARY-MUST-NOT-BE-STORED", bot.chat_history.path.read_bytes())

    async def test_database_failure_does_not_break_text_reply(self):
        with patch("english_tony_bot.storage.chat_history.sqlite3.connect", side_effect=sqlite3.OperationalError("private-secret")):
            with self.assertLogs("english_tony_bot.storage.chat_history", level="WARNING"):
                await bot.handle_text(self.update, self.context)
        self.update.message.reply_text.assert_awaited_once_with("Ответ")
        self.client.responses.create.assert_awaited_once()

    async def test_database_failure_does_not_break_photo_or_document_reply(self):
        for handler in (bot.handle_photo, bot.handle_document):
            with self.subTest(handler=handler.__name__):
                self.update.message.reply_text.reset_mock()
                with patch("english_tony_bot.storage.chat_history.sqlite3.connect", side_effect=sqlite3.OperationalError("locked")):
                    with self.assertLogs("english_tony_bot.storage.chat_history", level="WARNING"):
                        await handler(self.update, self.context)
                self.update.message.reply_text.assert_awaited_once_with("Ответ")

    async def test_configured_credentials_are_not_saved_by_handlers(self):
        settings = Settings(telegram_bot_token="test-token", openai_api_key="test-key", data_dir=self.settings.data_dir)
        bot.initialize(settings, self.client)
        self.update.message.text = "test-token test-key"
        self.client.responses.create.return_value.output_text = "test-key"
        await bot.handle_text(self.update, self.context)
        self.assertEqual([row["text"] for row in self.rows()], ["[REDACTED] [REDACTED]", "[REDACTED]"])
        self.update.message.reply_text.assert_awaited_once_with("test-key")

    async def test_database_unavailable_at_startup_does_not_break_bot(self):
        with patch("english_tony_bot.storage.chat_history.sqlite3.connect", side_effect=sqlite3.OperationalError("unavailable")):
            with self.assertLogs("english_tony_bot.storage.chat_history", level="WARNING"):
                bot.initialize(self.settings, self.client)
                await bot.handle_text(self.update, self.context)
        self.update.message.reply_text.assert_awaited_once_with("Ответ")

    async def test_openai_failure_still_records_input_only(self):
        self.client.responses.create.side_effect = RuntimeError("failure")
        with self.assertLogs(bot.logger, level="ERROR"):
            await bot.handle_text(self.update, self.context)
        self.assertEqual([r["role"] for r in self.rows()], ["user"])

    async def test_conversation_creation_failure_records_input_without_id(self):
        self.client.conversations.create.side_effect = RuntimeError("failure")
        with self.assertLogs(bot.logger, level="ERROR"):
            await bot.handle_text(self.update, self.context)
        self.assertEqual(self.rows()[0]["conversation_id"], "")
        self.assertEqual(self.rows()[0]["text"], "Вопрос")

    async def test_export_ignores_requested_other_user(self):
        await bot.handle_text(self.update, self.context)
        bot.chat_history.record(telegram_user_id=456, telegram_username=None, chat_id=456,
                                conversation_id="other", role="user", message_type="text", text="OTHER PRIVATE")
        await bot.export_command(self.update, self.context)
        document = self.update.message.reply_document.await_args.kwargs["document"]
        self.assertNotIn(b"OTHER PRIVATE", document.input_file_content)
        rows = list(csv.DictReader(io.StringIO(document.input_file_content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 2)

    async def test_stats_use_current_user_only(self):
        await bot.handle_text(self.update, self.context)
        await bot.stats_command(self.update, self.context)
        text = self.update.message.reply_text.await_args.args[0]
        self.assertIn("Сообщений пользователя: 1", text)
        self.assertIn("Ответов ассистента: 1", text)
        self.assertIn("Текстовых запросов: 1", text)

    async def test_history_commands_refuse_group_export(self):
        self.update.effective_chat.id = -100
        with patch.object(bot.chat_history, "export_csv") as export, patch.object(bot.chat_history, "stats") as stats:
            await bot.export_command(self.update, self.context)
            await bot.stats_command(self.update, self.context)
        export.assert_not_called()
        stats.assert_not_called()
        self.update.message.reply_document.assert_not_awaited()

    async def test_history_commands_respect_whitelist(self):
        bot.ALLOWED_TELEGRAM_USER_IDS = {"456"}
        with patch.object(bot.chat_history, "export_csv") as export, patch.object(bot.chat_history, "stats") as stats:
            await bot.export_command(self.update, self.context)
            await bot.stats_command(self.update, self.context)
        export.assert_not_called()
        stats.assert_not_called()

    async def test_history_commands_report_database_failure_safely(self):
        with patch("english_tony_bot.storage.chat_history.sqlite3.connect", side_effect=sqlite3.OperationalError("private content")):
            with self.assertLogs("english_tony_bot.storage.chat_history", level="WARNING"):
                await bot.export_command(self.update, self.context)
                await bot.stats_command(self.update, self.context)
        self.assertEqual(self.update.message.reply_text.await_count, 2)
        self.assertTrue(all("временно недоступна" in call.args[0] for call in self.update.message.reply_text.await_args_list))

    async def test_existing_json_survives_history_initialization(self):
        original = '{"123": "existing-conversation"}\n'
        bot.CONVERSATIONS_FILE.write_text(original)
        bot.initialize(self.settings, self.client)
        self.assertEqual(bot.CONVERSATIONS_FILE.read_text(), original)
        self.assertEqual(bot.conversations, {"123": "existing-conversation"})


if __name__ == "__main__":
    unittest.main()
