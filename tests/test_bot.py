import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from english_tony_bot import bot
from english_tony_bot.config import Settings


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.client = Mock()
        self.client.conversations.create = AsyncMock(
            return_value=SimpleNamespace(id="conv_test")
        )
        self.client.responses.create = AsyncMock(
            return_value=SimpleNamespace(output_text="Ответ", output=[])
        )
        self.settings = Settings(data_dir=Path(self.directory.name))
        bot.initialize(self.settings, self.client)
        self.update = SimpleNamespace(
            effective_user=SimpleNamespace(id=123),
            effective_chat=SimpleNamespace(id=123),
            message=SimpleNamespace(text="Вопрос", reply_text=AsyncMock()),
        )
        self.context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))

    def test_whitelist(self):
        self.assertTrue(bot.is_allowed(self.update))
        bot.ALLOWED_TELEGRAM_USER_IDS = {"456"}
        self.assertFalse(bot.is_allowed(self.update))
        bot.ALLOWED_TELEGRAM_USER_IDS = {"123"}
        self.assertTrue(bot.is_allowed(self.update))
        self.update.effective_user = None
        self.assertFalse(bot.is_allowed(self.update))

    def test_json_round_trip_and_existing_format(self):
        self.assertEqual(bot.load_conversations(), {})
        values = {"123": "conv_старый", "456": "conv_other"}
        bot.save_conversations(values)
        self.assertEqual(bot.load_conversations(), values)
        self.assertEqual(
            bot.CONVERSATIONS_FILE.read_text(encoding="utf-8"),
            json.dumps(values, ensure_ascii=False, indent=2),
        )
        bot.initialize(self.settings, self.client)
        self.assertEqual(bot.conversations, values)

    def test_malformed_json_preserves_existing_fallback(self):
        bot.CONVERSATIONS_FILE.write_text("{broken", encoding="utf-8")
        self.assertEqual(bot.load_conversations(), {})

    async def test_conversation_created_once_and_reused(self):
        self.assertEqual(await bot.get_conversation_id(123), "conv_test")
        self.assertEqual(await bot.get_conversation_id(123), "conv_test")
        self.client.conversations.create.assert_awaited_once_with(
            metadata={"telegram_user_id": "123", "bot": "janna-assistant"}
        )
        self.assertEqual(bot.load_conversations(), {"123": "conv_test"})

    async def test_new_replaces_only_current_user(self):
        bot.conversations.update({"123": "conv_old", "456": "conv_other"})
        await bot.new_conversation(self.update, self.context)
        self.assertEqual(bot.load_conversations(), {"123": "conv_test", "456": "conv_other"})
        self.update.message.reply_text.assert_awaited_once_with(
            "✨ Новый диалог создан.\n\nПредыдущий контекст больше не используется."
        )

    async def test_new_denied_does_not_create_conversation(self):
        bot.ALLOWED_TELEGRAM_USER_IDS = {"456"}
        await bot.new_conversation(self.update, self.context)
        self.client.conversations.create.assert_not_awaited()
        self.update.message.reply_text.assert_awaited_once_with(
            "🔒 Это приватный бот.\n\nВаш Telegram ID: 123\n\n"
            "Передайте этот ID владельцу бота для получения доступа."
        )

    async def test_text_request_and_reply(self):
        await bot.handle_text(self.update, self.context)
        self.client.responses.create.assert_awaited_once_with(
            model="gpt-5.6-terra",
            conversation="conv_test",
            instructions=bot.SYSTEM_PROMPT,
            tools=[
                {"type": "code_interpreter", "container": {"type": "auto"}},
                {"type": "image_generation", "model": "gpt-image-2.5-flare"},
            ],
            input=[{"role": "user", "content": [{"type": "input_text", "text": "Вопрос"}]}],
        )
        self.assertTrue(bot.SYSTEM_PROMPT.startswith("\nТы — Janna Assistant"))
        self.update.message.reply_text.assert_awaited_once_with("Ответ")

    async def test_text_error_keeps_reply_and_does_not_log_secret(self):
        self.client.responses.create.side_effect = RuntimeError("private-secret-content")
        with self.assertLogs(bot.logger, level="ERROR") as logs:
            await bot.handle_text(self.update, self.context)
        self.assertNotIn("private-secret-content", "\n".join(logs.output))
        self.update.message.reply_text.assert_awaited_once_with(
            "⚠️ Не удалось обработать сообщение.\n\nПодробность ошибки находится в терминале."
        )

    async def test_common_error_handler_does_not_log_exception_or_update(self):
        with self.assertLogs(bot.logger, level="ERROR") as logs:
            await bot.error_handler("private-update", SimpleNamespace(error=RuntimeError("private-key")))
        output = "\n".join(logs.output)
        self.assertIn("RuntimeError", output)
        self.assertNotIn("private-key", output)
        self.assertNotIn("private-update", output)


class StartupTests(unittest.TestCase):
    def test_import_has_no_configuration_client_or_storage_effects(self):
        code = '''
from unittest.mock import patch
with patch('dotenv.load_dotenv', side_effect=AssertionError('dotenv at import')), \\
     patch('openai.AsyncOpenAI', side_effect=AssertionError('client at import')), \\
     patch('pathlib.Path.mkdir', side_effect=AssertionError('mkdir at import')), \\
     patch('pathlib.Path.read_text', side_effect=AssertionError('read at import')), \\
     patch('sqlite3.connect', side_effect=AssertionError('sqlite at import')):
    import english_tony_bot.bot
    import english_tony_bot.config
'''
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, "-B", "-c", code], cwd=directory, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_environment_configuration_and_secret_repr(self):
        with patch.dict(os.environ, {
            "TELEGRAM_BOT_TOKEN": "test-token", "OPENAI_API_KEY": "test-key",
            "OPENAI_MODEL": "test-model", "ALLOWED_TELEGRAM_USER_IDS": " 123, ,456 ",
        }, clear=True), patch("english_tony_bot.config.load_dotenv") as load:
            settings = Settings.from_env()
        load.assert_called_once_with()
        self.assertEqual(settings.allowed_telegram_user_ids, frozenset({"123", "456"}))
        self.assertEqual(settings.openai_model, "test-model")
        self.assertNotIn("test-token", repr(settings))
        self.assertNotIn("test-key", repr(settings))

    def test_missing_settings_validated_before_client_creation(self):
        with patch.object(bot, "AsyncOpenAI") as factory:
            with self.assertRaisesRegex(RuntimeError, "TELEGRAM_BOT_TOKEN"):
                bot.build_application(Settings())
            with self.assertRaisesRegex(RuntimeError, "OPENAI_API_KEY"):
                bot.build_application(Settings(telegram_bot_token="test-token"))
        factory.assert_not_called()

    def test_application_registers_existing_handlers_and_error_handler(self):
        settings = Settings(telegram_bot_token="test-token", openai_api_key="test-key")
        with patch.object(bot, "initialize") as initialize, patch.object(bot, "Application") as application:
            builder = application.builder.return_value
            builder.token.return_value = builder
            builder.post_init.return_value = builder
            builder.post_stop.return_value = builder
            builder.post_shutdown.return_value = builder
            instance = builder.build.return_value
            self.assertIs(bot.build_application(settings), instance)
        initialize.assert_called_once_with(settings, None)
        builder.post_init.assert_called_once_with(bot.post_init)
        builder.post_stop.assert_called_once_with(bot.stop_mail_watcher)
        builder.post_shutdown.assert_called_once_with(bot.stop_mail_watcher)
        handlers = [call.args[0] for call in instance.add_handler.call_args_list]
        self.assertEqual([h.callback for h in handlers], [bot.start, bot.new_conversation, bot.export_command, bot.stats_command, bot.mail_check_command, bot.tasks_command, bot.task_command, bot.done_command, bot.panel_command, bot.handle_photo, bot.handle_document, bot.handle_text])
        self.assertEqual(handlers[0].commands, frozenset({"start"}))
        self.assertEqual(handlers[1].commands, frozenset({"new"}))
        self.assertEqual(handlers[2].commands, frozenset({"export"}))
        self.assertEqual(handlers[3].commands, frozenset({"stats"}))
        self.assertEqual(handlers[4].commands, frozenset({"mail_check"}))
        self.assertEqual([handler.commands for handler in handlers[5:8]], [frozenset({"tasks"}), frozenset({"task"}), frozenset({"done"})])
        instance.add_error_handler.assert_called_once_with(bot.error_handler)

    def test_console_entry_point_delegates_to_bot(self):
        import english_tony_bot
        with patch.object(bot, "main") as main:
            english_tony_bot.main()
        main.assert_called_once_with()

    def test_main_runs_polling(self):
        with patch.object(bot.Settings, "from_env", return_value=Settings()), \
             patch.object(bot, "build_application") as build, patch("builtins.print"):
            bot.main()
        build.return_value.run_polling.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
