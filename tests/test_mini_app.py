import hashlib
import hmac
import json
import multiprocessing
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from english_tony_bot import bot
from english_tony_bot.config import Settings
from english_tony_bot.panel_handlers import panel_url, register_panel_menu
from english_tony_bot.storage.tasks import TaskStore
from english_tony_bot.web.app import create_app
from english_tony_bot.web.auth import ForbiddenUser, InvalidInitData, validate_init_data
from english_tony_bot.web.config import WebSettings
from test_tasks import extraction, item, task_mail


def sign(token, user=123, at=None, raw_user=None, **extra):
    fields = dict(user=json.dumps({"id": user, "first_name": "Тест"}, ensure_ascii=False), auth_date=str(int(time.time()) if at is None else at))
    if raw_user is not None:
        fields["user"] = raw_user
    fields.update(extra)
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
    fields["hash"] = hmac.digest(secret, check.encode(), "sha256").hex()
    return urlencode(fields)


class InitDataTests(unittest.TestCase):
    def setUp(self):
        self.token = secrets.token_hex(32)
        self.now = 1_800_000_000

    def check(self, raw):
        return validate_init_data(raw, self.token, {"123"}, now=self.now)

    def test_valid_unicode_user_and_sorted_extra_fields(self):
        self.assertEqual(self.check(sign(self.token, at=self.now, query_id="query", signature="signed-extra-field")), 123)

    def test_modified_user_or_hash_is_rejected(self):
        raw = sign(self.token, at=self.now)
        from urllib.parse import parse_qsl
        fields = dict(parse_qsl(raw))
        fields["user"] = json.dumps({"id": 999})
        with self.assertRaises(InvalidInitData):
            self.check(urlencode(fields))
        fields["hash"] = "0" * 64
        with self.assertRaises(InvalidInitData):
            self.check(urlencode(fields))

    def test_missing_hash_malformed_query_percent_encoding_duplicates(self):
        raw = sign(self.token, at=self.now)
        for value in ("user=x", "bad-query", raw + "&hash=" + "0" * 64, raw + "&user=other", raw + "&bad=%ZZ", raw + "&bad=%FF", raw + "&%0Abad=x", "x" * 17000):
            with self.subTest(raw=value[:20]):
                with self.assertRaises(InvalidInitData):
                    self.check(value)

    def test_signed_malformed_or_missing_user_is_rejected(self):
        for user_json in ("not-json", "[]", "{}", '{"id":true}', '{"id":"123"}', '{"id":-1}'):
            with self.assertRaises(InvalidInitData):
                self.check(sign(self.token, at=self.now, raw_user=user_json))
        fields = {"auth_date": str(self.now)}
        secret = hmac.digest(b"WebAppData", self.token.encode(), "sha256")
        fields["hash"] = hmac.digest(secret, f"auth_date={self.now}".encode(), "sha256").hex()
        with self.assertRaises(InvalidInitData):
            self.check(urlencode(fields))

    def test_stale_future_and_invalid_auth_date_rejected(self):
        for at in (self.now - 3601, self.now + 61, "yesterday", "-1"):
            with self.assertRaises(InvalidInitData):
                self.check(sign(self.token, at=at))
        self.assertEqual(self.check(sign(self.token, at=self.now + 30)), 123)

    def test_forbidden_only_after_valid_signature(self):
        with self.assertRaises(ForbiddenUser):
            self.check(sign(self.token, user=999, at=self.now))

    def test_compare_digest_is_used(self):
        with patch("english_tony_bot.web.auth.hmac.compare_digest", wraps=hmac.compare_digest) as compare:
            self.check(sign(self.token, at=self.now))
        compare.assert_called_once()


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = TaskStore(self.root / "tasks.db")
        self.token = secrets.token_hex(32)
        self.settings = WebSettings(enabled=True, bot_token=self.token, allowed_user_ids=frozenset({"123"}), data_dir=self.root)
        self.app = create_app(self.settings, self.store)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.headers = {"Authorization": "tma " + sign(self.token)}

    def save(self, uid=1, **values):
        return self.store.save_extraction("PRIVATE-MAILBOX", dict(task_mail(), uid=uid), extraction(item(**values)), "model")["tasks"][0]

    def get(self, path):
        return self.client.get(path, headers=self.headers)

    def change(self, task_id, status):
        return self.client.patch(f"/api/tasks/{task_id}/status", json={"status": status}, headers=self.headers)

    def test_health_public_and_safe(self):
        result = self.client.get("/health")
        self.assertEqual(result.json(), {"status": "ok"})
        self.assertFalse((self.root / "tasks.db").exists())

    def test_api_requires_auth_and_user_id_cannot_be_spoofed(self):
        self.assertEqual(self.client.get("/api/tasks?user_id=123").status_code, 401)
        self.assertEqual(self.client.patch("/api/tasks/1/status", json={"status": "done", "user_id": 123}).status_code, 401)
        self.assertEqual(self.client.get("/api/tasks", headers={"Authorization": "tma " + sign(self.token, user=456)}).status_code, 403)

    def test_disabled_api_fails_closed_health_still_works(self):
        with TestClient(create_app(replace(self.settings, enabled=False), self.store)) as client:
            self.assertEqual(client.get("/health").status_code, 200)
            self.assertEqual(client.get("/api/tasks", headers=self.headers).status_code, 503)

    def test_dashboard_counts_and_all_filters(self):
        dates = ("2026-10-13", "2026-10-14", "2026-10-17", None, None)
        for uid, day in enumerate(dates, 1):
            task = self.save(uid, due_date=day, due_text=day)
            if uid == 4:
                self.store.set_status(task["id"], "in_progress")
            if uid == 5:
                self.store.set_status(task["id"], "waiting")
        terminal = self.save(6)
        self.store.done(terminal["id"])
        with patch("english_tony_bot.web.app.today_moscow", return_value="2026-10-14"):
            self.assertEqual(self.get("/api/dashboard").json(), dict(active=5, overdue=1, today=1, in_progress=1, waiting=1))
            for name, total in (("all", 5), ("overdue", 1), ("today", 1), ("upcoming", 1), ("no_date", 2), ("in_progress", 1), ("waiting", 1)):
                result = self.get(f"/api/tasks?filter={name}")
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["total"], total)
            rows = self.get("/api/tasks").json()["tasks"]
        self.assertEqual([row["due_date"] for row in rows], list(dates))

    def test_list_limits_invalid_filter_and_extra_body_fields(self):
        self.save()
        self.assertEqual(self.get("/api/tasks?limit=101").status_code, 422)
        self.assertEqual(self.get("/api/tasks?filter=invalid").status_code, 422)
        result = self.client.patch("/api/tasks/1/status", headers=self.headers, json={"status": "done", "title": "must-not-change"})
        self.assertEqual(result.status_code, 422)
        self.assertEqual(self.store.get(1)["status"], "new")

    def test_task_details_no_internal_fields_and_404(self):
        task = self.save()
        result = self.get(f"/api/tasks/{task['id']}")
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("PRIVATE-MAILBOX", result.text)
        for key in ("source_mailbox", "source_mail_uid", "source_item_index"):
            self.assertNotIn(key, result.json())
            self.assertNotIn(key, self.get("/api/tasks").json()["tasks"][0])
        self.assertEqual(self.get("/api/tasks/999").status_code, 404)
        self.assertEqual(self.change(999, "done").status_code, 404)
        self.assertEqual(self.get("/api/tasks/99999999999999999999999").status_code, 422)

    def test_status_transitions_timestamps_and_bot_store_visibility(self):
        task_id = self.save()["id"]
        self.assertEqual(self.change(task_id, "in_progress").json()["status"], "in_progress")
        self.assertEqual(self.change(task_id, "waiting").json()["status"], "waiting")
        done = self.change(task_id, "done").json()
        self.assertIsNotNone(done["completed_at"])
        self.assertEqual(self.change(task_id, "done").json(), done)
        reopened = self.change(task_id, "new").json()
        self.assertIsNone(reopened["completed_at"])
        cancelled = self.change(task_id, "cancelled").json()
        self.assertIsNone(cancelled["completed_at"])
        self.assertEqual(TaskStore(self.root / "tasks.db").get(task_id)["status"], "cancelled")

    def test_bot_done_is_visible_to_api_and_existing_cancelled_guard_stays(self):
        task_id = self.save()["id"]
        self.store.done(task_id)
        self.assertEqual(self.get(f"/api/tasks/{task_id}").json()["status"], "done")
        self.change(task_id, "cancelled")
        self.assertEqual(self.store.done(task_id)["status"], "cancelled")

    def test_invalid_status_returns_generic_validation_without_echo(self):
        task_id = self.save()["id"]
        result = self.change(task_id, "PRIVATE-INJECTED-CONTENT")
        self.assertEqual(result.status_code, 422)
        self.assertNotIn("PRIVATE-INJECTED-CONTENT", result.text)

    def test_auth_data_token_and_private_sql_errors_are_not_logged_or_returned(self):
        with patch.object(self.store, "dashboard", side_effect=sqlite3.OperationalError("PRIVATE TITLE AND TOKEN")):
            with self.assertLogs("english_tony_bot.web.app", level="WARNING") as logs:
                result = self.get("/api/dashboard")
        text = "\n".join(logs.output) + result.text
        self.assertNotIn("PRIVATE TITLE", text)
        self.assertNotIn(self.token, text)
        self.assertNotIn(self.headers["Authorization"], text)
        self.assertEqual(result.status_code, 503)

    def test_unexpected_error_does_not_escape_middleware_or_log_private_details(self):
        with patch.object(self.store, "dashboard", side_effect=RuntimeError("PRIVATE BODY")):
            with self.assertLogs("english_tony_bot.web.app", level="WARNING") as logs:
                result = self.get("/api/dashboard")
        self.assertEqual(result.status_code, 500)
        self.assertNotIn("PRIVATE BODY", str(logs.output) + result.text)
        self.assertEqual(result.headers["Cache-Control"], "no-store")

    def test_static_files_security_headers_and_no_secrets(self):
        for path in ("/", "/app.js", "/styles.css"):
            result = self.client.get(path)
            self.assertEqual(result.status_code, 200)
            self.assertNotIn(self.token, result.text)
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            self.assertEqual(result.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(result.headers["Referrer-Policy"], "no-referrer")
            self.assertIn("https://telegram.org", result.headers["Content-Security-Policy"])
            self.assertNotIn("Access-Control-Allow-Origin", result.headers)
        script = self.client.get("/app.js").text
        for forbidden in ("innerHTML", "eval(", "initDataUnsafe", "localStorage", "serviceWorker"):
            self.assertNotIn(forbidden, script)
        self.assertIn("textContent", script)
        self.assertIn("Telegram?.WebApp", script)
        self.assertEqual(self.client.get("/data/tasks.db").status_code, 404)
        self.assertEqual(self.client.get("/app.js?filename=../../data/tasks.db").status_code, 200)

    def test_web_config_does_not_require_ai_or_imap_credentials(self):
        with patch.dict(os.environ, {"MINI_APP_ENABLED": "true"}, clear=True):
            settings = WebSettings.from_env()
        self.assertTrue(settings.enabled)
        self.assertFalse(hasattr(settings, "openai_api_key"))
        self.assertFalse(hasattr(settings, "yandex_imap_app_password"))
        self.assertNotIn("bot_token", repr(self.settings))

    def test_web_import_does_not_import_bot_or_network_clients(self):
        code = "import sys; import english_tony_bot.web.app; assert 'english_tony_bot.bot' not in sys.modules; assert 'openai' not in sys.modules; assert 'imaplib' not in sys.modules"
        result = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True,
                                env={"PATH": os.environ["PATH"], "MINI_APP_ENABLED": "false"})
        self.assertEqual(result.returncode, 0, result.stderr)


def _process_write(path, task_id, status):
    store = TaskStore(Path(path))
    for _ in range(6):
        store.set_status(task_id, status)
        assert store.get(task_id)["status"] in {"new", "waiting", "in_progress"}


class TaskConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "tasks.db"
        self.store = TaskStore(self.path)
        self.task_id = self.store.save_extraction("box", task_mail(), extraction(item()), "model")["tasks"][0]["id"]

    def test_wal_busy_timeout_and_container_style_reopen(self):
        with closing(self.store._connect()) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertGreaterEqual(connection.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        self.store.set_status(self.task_id, "waiting")
        self.assertEqual(TaskStore(self.path).get(self.task_id)["status"], "waiting")

    def test_writer_waits_for_short_transaction_instead_of_failing(self):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(self.store.set_status, self.task_id, "in_progress")
                time.sleep(0.1)
                self.assertFalse(future.done())
                connection.commit()
                self.assertEqual(future.result(timeout=3)["status"], "in_progress")

    def test_two_processes_read_write_same_database_without_corruption(self):
        context = multiprocessing.get_context("spawn")
        processes = [context.Process(target=_process_write, args=(str(self.path), self.task_id, status)) for status in ("waiting", "in_progress")]
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=10)
            if process.is_alive():
                process.terminate()
                process.join()
                self.fail("SQLite concurrency process timed out")
            self.assertEqual(process.exitcode, 0)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(self.store.active("2026-10-14")[1], 1)


class PanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = Settings(mini_app_enabled=True, mini_app_url="https://janna.example.invalid/tasks", allowed_telegram_user_ids=frozenset({"123", "456"}))
        self.telegram = NS(set_chat_menu_button=AsyncMock())
        self.application = NS(bot=self.telegram, bot_data={"panel_settings": self.settings})
        self.update = NS(effective_user=NS(id=123), effective_chat=NS(id=123), message=NS(reply_text=AsyncMock()))

    async def test_disabled_missing_non_https_or_malformed_url_no_registration(self):
        for settings in (replace(self.settings, mini_app_enabled=False), replace(self.settings, mini_app_url=""),
                         replace(self.settings, mini_app_url="http://example.invalid"),
                         replace(self.settings, mini_app_url="https://example.invalid:bad"),
                         replace(self.settings, mini_app_url="https://user:password@example.invalid")):
            self.assertIsNone(panel_url(settings))
            self.application.bot_data["panel_settings"] = settings
            await register_panel_menu(self.application)
        self.telegram.set_chat_menu_button.assert_not_awaited()

    async def test_menu_registration_is_private_per_whitelisted_id(self):
        await register_panel_menu(self.application)
        self.assertEqual([call.kwargs["chat_id"] for call in self.telegram.set_chat_menu_button.await_args_list], [123, 456])
        button = self.telegram.set_chat_menu_button.await_args.kwargs["menu_button"]
        self.assertEqual(button.text, "📋 Панель")
        self.assertEqual(button.web_app.url, self.settings.mini_app_url)

    async def test_one_menu_error_does_not_stop_next_user_or_startup(self):
        self.telegram.set_chat_menu_button.side_effect = [RuntimeError("PRIVATE INITDATA TOKEN URL?secret=x"), None]
        with self.assertLogs("english_tony_bot.panel_handlers", level="WARNING") as logs:
            await register_panel_menu(self.application)
        self.assertEqual(self.telegram.set_chat_menu_button.await_count, 2)
        self.assertNotIn("PRIVATE", str(logs.output))

    async def test_panel_configured_button_and_no_url_in_text(self):
        with patch.object(bot, "panel_settings", self.settings), patch.object(bot, "ALLOWED_TELEGRAM_USER_IDS", {"123"}):
            await bot.panel_command(self.update, None)
        args = self.update.message.reply_text.await_args
        self.assertEqual(args.args[0], "📋 Панель Janna Assistant")
        self.assertEqual(args.kwargs["reply_markup"].inline_keyboard[0][0].web_app.url, self.settings.mini_app_url)

    async def test_panel_unknown_id_group_and_unconfigured(self):
        with patch.object(bot, "panel_settings", self.settings), patch.object(bot, "ALLOWED_TELEGRAM_USER_IDS", set()):
            await bot.panel_command(self.update, None)
        self.assertIn("приватный бот", self.update.message.reply_text.await_args.args[0])
        self.update.effective_chat.id = -100
        with patch.object(bot, "panel_settings", self.settings), patch.object(bot, "ALLOWED_TELEGRAM_USER_IDS", {"123"}):
            await bot.panel_command(self.update, None)
        self.assertIn("личном чате", self.update.message.reply_text.await_args.args[0])
        self.update.effective_chat.id = 123
        with patch.object(bot, "panel_settings", replace(self.settings, mini_app_enabled=False)), patch.object(bot, "ALLOWED_TELEGRAM_USER_IDS", {"123"}):
            await bot.panel_command(self.update, None)
        self.assertEqual(self.update.message.reply_text.await_args.args[0], "⚠️ Панель пока не настроена.")

    async def test_post_init_registers_menu_then_starts_existing_watcher(self):
        with patch.object(bot, "register_panel_menu", new_callable=AsyncMock) as menu, patch.object(bot, "start_mail_watcher", new_callable=AsyncMock) as watcher:
            await bot.post_init(self.application)
        menu.assert_awaited_once_with(self.application)
        watcher.assert_awaited_once_with(self.application)


if __name__ == "__main__":
    unittest.main()
