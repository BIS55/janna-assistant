import csv
from contextlib import closing
import errno
import hashlib
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from english_tony_bot import bot
from english_tony_bot.config import Settings
from english_tony_bot.storage.chat_history import ChatHistory, SCHEMA, UPLOAD_COLUMNS
from english_tony_bot.storage.uploads import UploadStore


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = UploadStore(self.root, max_size_bytes=100)

    def save(self, name="report.xlsx", content=b"test bytes"):
        return self.store.save(content, original_filename=name, mime_type="application/octet-stream")

    def test_document_metadata_integrity_and_relative_path(self):
        metadata = self.save()
        self.assertEqual(metadata["original_filename"], "report.xlsx")
        self.assertEqual(metadata["sha256"], hashlib.sha256(b"test bytes").hexdigest())
        self.assertEqual(metadata["size_bytes"], 10)
        self.assertFalse(Path(metadata["stored_path"]).is_absolute())
        self.assertEqual(len(Path(metadata["stored_path"]).parts), 5)
        self.assertTrue(metadata["stored_path"].startswith("uploads/"))
        self.assertEqual((self.root / metadata["stored_path"]).read_bytes(), b"test bytes")
        self.assertTrue(metadata["stored_path"].endswith("_report.xlsx"))

    def test_configured_secret_is_not_part_of_stored_path(self):
        self.store = UploadStore(self.root, max_size_bytes=100, sensitive_values=("test-key",))
        metadata = self.save("test-key.pdf")
        self.assertNotIn("test-key", metadata["stored_path"])
        self.assertTrue((self.root / metadata["stored_path"]).exists())

    def test_photo_saved_with_mime(self):
        metadata = self.store.save(b"photo bytes", original_filename="photo.jpg", mime_type="image/jpeg")
        self.assertEqual(metadata["mime_type"], "image/jpeg")
        self.assertEqual((self.root / metadata["stored_path"]).read_bytes(), b"photo bytes")

    def test_traversal_and_unsafe_names_stay_inside_uploads(self):
        for name in ("../../etc/passwd", "..\\..\\report.xlsx", "/etc/report.pdf", "../<>:bad\x00.xlsx", "..", ""):
            with self.subTest(name=name):
                metadata = self.save(name)
                path = self.root / metadata["stored_path"]
                self.assertTrue(path.resolve().is_relative_to((self.root / "uploads").resolve()))
                self.assertNotIn("..", path.relative_to(self.root).parts)
                self.assertNotIn("\\", path.name)
                self.assertEqual(metadata["original_filename"], name)

    def test_cyrillic_and_extension_preserved(self):
        metadata = self.save("Отчёт кафедры.xlsx")
        self.assertTrue(metadata["stored_path"].endswith("_Отчёт_кафедры.xlsx"))
        self.assertEqual(metadata["original_filename"], "Отчёт кафедры.xlsx")

    def test_long_unicode_name_stays_within_filesystem_limit(self):
        metadata = self.save("文" * 250 + ".pdf")
        self.assertIsNotNone(metadata)
        self.assertLess(len(Path(metadata["stored_path"]).name.encode("utf-8")), 255)

    def test_repeated_content_does_not_overwrite(self):
        first, second = self.save(), self.save()
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertNotEqual(first["stored_path"], second["stored_path"])
        self.assertTrue((self.root / first["stored_path"]).exists())

    def test_disabled_does_not_create_uploads(self):
        self.store.enabled = False
        self.assertIsNone(self.save())
        self.assertFalse((self.root / "uploads").exists())

    def test_size_limit_actual_bytes_and_boundary(self):
        self.assertIsNotNone(self.save(content=b"x" * 100))
        with self.assertLogs("english_tony_bot.storage.uploads", level="WARNING"):
            self.assertIsNone(self.save(content=b"x" * 101))
        self.assertEqual(len(list((self.root / "uploads").rglob("*.xlsx"))), 1)

    def test_symlink_uploads_cannot_escape(self):
        with tempfile.TemporaryDirectory() as outside:
            (self.root / "uploads").symlink_to(outside, target_is_directory=True)
            with self.assertLogs("english_tony_bot.storage.uploads", level="WARNING"):
                self.assertIsNone(self.save())
            self.assertEqual(list(Path(outside).iterdir()), [])

    def test_nested_symlink_cannot_escape(self):
        metadata = self.save()
        day = (self.root / metadata["stored_path"]).parent
        (self.root / metadata["stored_path"]).unlink()
        day.rmdir()
        with tempfile.TemporaryDirectory() as outside:
            day.symlink_to(outside, target_is_directory=True)
            with self.assertLogs("english_tony_bot.storage.uploads", level="WARNING"):
                self.assertIsNone(self.save())
            self.assertEqual(list(Path(outside).iterdir()), [])

    def test_disk_full_removes_partial_file_and_logs_no_content(self):
        with patch("english_tony_bot.storage.uploads.os.fsync", side_effect=OSError(errno.ENOSPC, "PRIVATE-CONTENT")):
            with self.assertLogs("english_tony_bot.storage.uploads", level="WARNING") as logs:
                self.assertIsNone(self.save(content=b"PRIVATE-CONTENT"))
        self.assertNotIn("PRIVATE-CONTENT", "\n".join(logs.output))
        self.assertEqual(list((self.root / "uploads").rglob("*.xlsx")), [])

    def test_permissions_failure_is_safe(self):
        with patch("english_tony_bot.storage.uploads.os.mkdir", side_effect=PermissionError("PRIVATE")):
            with self.assertLogs("english_tony_bot.storage.uploads", level="WARNING"):
                self.assertIsNone(self.save())


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "chat_log.db"
        self.history = ChatHistory(self.path)

    def test_old_database_migration_preserves_existing_rows_and_ids(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.executescript(SCHEMA)
            connection.execute("INSERT INTO messages VALUES (42, '2026-01-01', 123, 'user', 123, 'old-conv', 'user', 'text', 'old text', NULL)")
        self.assertTrue(self.history.initialize())
        self.assertTrue(self.history.initialize())
        with closing(sqlite3.connect(self.path)) as connection, connection:
            row = connection.execute("SELECT id, text, conversation_id, original_filename, stored_path, mime_type, size_bytes, sha256 FROM messages").fetchone()
            columns = {r[1] for r in connection.execute("PRAGMA table_info(messages)")}
        self.assertEqual(row, (42, "old text", "old-conv", None, None, None, None, None))
        self.assertTrue(UPLOAD_COLUMNS.keys() <= columns)

    def test_partial_migration_adds_only_missing_columns(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.executescript(SCHEMA)
            connection.execute("ALTER TABLE messages ADD COLUMN original_filename TEXT")
        self.assertTrue(self.history.initialize())
        self.assertTrue(self.history.initialize())
        with closing(sqlite3.connect(self.path)) as connection, connection:
            columns = [r[1] for r in connection.execute("PRAGMA table_info(messages)")]
        self.assertEqual(columns.count("original_filename"), 1)
        self.assertTrue(UPLOAD_COLUMNS.keys() <= set(columns))

    def test_failed_migration_rolls_back_new_columns_and_preserves_data(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.executescript(SCHEMA)
            connection.execute("INSERT INTO messages VALUES (42, '2026', 123, NULL, 123, NULL, 'user', 'text', 'old', NULL)")
        connect = sqlite3.connect
        class FailingConnection(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql.startswith("ALTER TABLE messages ADD COLUMN stored_path"):
                    raise sqlite3.OperationalError("migration failure")
                return super().execute(sql, *args)
        with patch("english_tony_bot.storage.chat_history.sqlite3.connect", side_effect=lambda *args, **kwargs: connect(*args, **kwargs, factory=FailingConnection)):
            with self.assertLogs("english_tony_bot.storage.chat_history", level="WARNING"):
                self.assertFalse(self.history.initialize())
        with closing(connect(self.path)) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
            self.assertNotIn("original_filename", columns)
            self.assertEqual(connection.execute("SELECT id, text FROM messages").fetchone(), (42, "old"))
        self.assertTrue(self.history.initialize())

    def test_text_upload_columns_are_null(self):
        self.history.record(telegram_user_id=123, telegram_username=None, chat_id=123,
                            conversation_id=None, role="user", message_type="text", text="text")
        with closing(sqlite3.connect(self.path)) as connection, connection:
            self.assertEqual(connection.execute("SELECT original_filename, stored_path, mime_type, size_bytes, sha256 FROM messages").fetchone(), (None,) * 5)


class UploadHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.settings = Settings(data_dir=self.root)
        self.client = Mock()
        self.client.conversations.create = AsyncMock(return_value=NS(id="conv_test"))
        self.client.responses.create = AsyncMock(return_value=NS(output_text="Ответ", output=[]))
        bot.initialize(self.settings, self.client)
        self.content = b"BINARY-CONTENT-NOT-FOR-SQLITE"
        self.download = AsyncMock(return_value=bytearray(self.content))
        self.update = NS(effective_user=NS(id=123, username="user"), effective_chat=NS(id=123), message=NS(
            caption="Подпись", text="Вопрос", photo=[NS(file_id="photo")],
            document=NS(file_name="Отчёт.xlsx", file_id="doc", file_size=len(self.content), mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            reply_text=AsyncMock(), reply_document=AsyncMock()))
        self.context = NS(args=["456"], bot=NS(send_chat_action=AsyncMock(), get_file=AsyncMock(return_value=NS(download_as_bytearray=self.download))))

    def rows(self):
        with closing(sqlite3.connect(bot.chat_history.path)) as connection, connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute("SELECT * FROM messages ORDER BY id")]

    async def test_document_archived_once_and_linked_only_to_user(self):
        await bot.handle_document(self.update, self.context)
        self.download.assert_awaited_once()
        self.context.bot.get_file.assert_awaited_once_with("doc")
        user, assistant = self.rows()
        self.assertEqual(user["original_filename"], "Отчёт.xlsx")
        self.assertEqual(user["size_bytes"], len(self.content))
        self.assertEqual(user["sha256"], hashlib.sha256(self.content).hexdigest())
        self.assertEqual((self.root / user["stored_path"]).read_bytes(), self.content)
        self.assertTrue(all(assistant[field] is None for field in UPLOAD_COLUMNS))
        self.assertNotIn(self.content, bot.chat_history.path.read_bytes())
        self.update.message.reply_text.assert_awaited_once_with("Ответ")

    async def test_photo_archived_and_linked(self):
        await bot.handle_photo(self.update, self.context)
        self.download.assert_awaited_once()
        user = self.rows()[0]
        self.assertEqual(user["message_type"], "photo")
        self.assertEqual(user["original_filename"], "photo.jpg")
        self.assertEqual(user["mime_type"], "image/jpeg")
        self.assertEqual((self.root / user["stored_path"]).read_bytes(), self.content)

    async def test_save_uploads_false_keeps_reply_and_null_metadata(self):
        bot.initialize(Settings(data_dir=self.root, save_uploads=False), self.client)
        await bot.handle_document(self.update, self.context)
        self.assertFalse((self.root / "uploads").exists())
        self.assertTrue(all(self.rows()[0][field] is None for field in UPLOAD_COLUMNS))
        self.update.message.reply_text.assert_awaited_once_with("Ответ")

    async def test_disk_failure_does_not_break_handlers(self):
        for handler in (bot.handle_document, bot.handle_photo):
            with self.subTest(handler=handler.__name__):
                self.update.message.reply_text.reset_mock()
                with patch("english_tony_bot.storage.uploads.os.mkdir", side_effect=PermissionError("private text")):
                    with self.assertLogs("english_tony_bot.storage.uploads", level="WARNING") as logs:
                        await handler(self.update, self.context)
                self.assertNotIn("private text", "\n".join(logs.output))
                self.update.message.reply_text.assert_awaited_once_with("Ответ")

    async def test_sqlite_failure_after_archive_does_not_break_reply(self):
        with patch("english_tony_bot.storage.chat_history.sqlite3.connect", side_effect=sqlite3.OperationalError("failed")):
            with self.assertLogs("english_tony_bot.storage.chat_history", level="WARNING"):
                await bot.handle_document(self.update, self.context)
        self.assertEqual(len(list((self.root / "uploads").rglob("*.xlsx"))), 1)
        self.update.message.reply_text.assert_awaited_once_with("Ответ")

    async def test_export_contains_own_metadata_only_and_no_attachment(self):
        await bot.handle_document(self.update, self.context)
        bot.chat_history.record(telegram_user_id=456, telegram_username=None, chat_id=456, conversation_id="other", role="user", message_type="document", stored_path="uploads/OTHER-PRIVATE.xlsx", original_filename="OTHER-PRIVATE.xlsx")
        await bot.export_command(self.update, self.context)
        self.update.message.reply_document.assert_awaited_once()
        document = self.update.message.reply_document.await_args.kwargs["document"]
        data = document.input_file_content
        self.assertNotIn(b"OTHER-PRIVATE", data)
        self.assertNotIn(self.content, data)
        rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
        self.assertEqual(rows[0]["stored_path"], self.rows()[0]["stored_path"])
        self.assertEqual(rows[0]["size_bytes"], str(len(self.content)))
        self.assertEqual(rows[0]["sha256"], hashlib.sha256(self.content).hexdigest())
        self.assertEqual(rows[1]["stored_path"], "")

    async def test_document_header_over_limit_does_not_download_or_archive(self):
        self.update.message.document.file_size = bot.MAX_FILE_SIZE + 1
        await bot.handle_document(self.update, self.context)
        self.download.assert_not_awaited()
        self.assertFalse((self.root / "uploads").exists())

    async def test_configuration_default_true_and_false(self):
        with patch.dict(os.environ, {}, clear=True), patch("english_tony_bot.config.load_dotenv"):
            self.assertTrue(Settings.from_env().save_uploads)
        with patch.dict(os.environ, {"SAVE_UPLOADS": "false"}, clear=True), patch("english_tony_bot.config.load_dotenv"):
            self.assertFalse(Settings.from_env().save_uploads)


if __name__ == "__main__":
    unittest.main()
