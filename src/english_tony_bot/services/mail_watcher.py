"""Lifecycle-owned async watcher; no scheduler, polling threads or new pipeline."""

import asyncio
import logging

from .mail_processor import MailProcessor

logger = logging.getLogger(__name__)


class MailWatcher:
    def __init__(self, checker, bot, settings, *, startup_delay=5):
        self.processor = MailProcessor(checker)
        self.bot = bot
        self.settings = settings
        self.interval = min(86400, max(30, settings.mail_auto_check_interval_seconds))
        self.startup_delay = startup_delay
        self._stop = asyncio.Event()
        self._task = None

    def _eligible(self):
        if not self.settings.mail_auto_check_enabled:
            return False
        if not self.settings.yandex_mail_enabled:
            logger.warning("Mail auto check disabled: mail integration is disabled")
            return False
        chat_id = self.settings.mail_notification_chat_id
        allowed = self.settings.allowed_telegram_user_ids
        if chat_id is None:
            logger.warning("Mail auto check disabled: notification chat is not configured")
            return False
        if (chat_id <= 0 or not allowed or str(chat_id) not in allowed
                or any(not value.isdecimal() or int(value) <= 0 for value in allowed)):
            logger.warning("Mail auto check disabled: notification chat must be a whitelisted private user")
            return False
        return True

    def start(self):
        if self._task is not None and not self._task.done():
            return
        if not self._eligible():
            return
        self._stop.clear()
        # Deliberately not Application.create_task: Application.stop waits for
        # its tasks BEFORE post_stop. This task is owned and joined by lifecycle hooks.
        self._task = asyncio.create_task(self._run(), name="janna-mail-watcher")

    async def stop(self):
        self._stop.set()
        if self._task is not None:
            # Finish the current UID before Telegram/HTTP clients shut down.
            # Do not cancel to_thread IMAP/SQLite work and release its lock early.
            await self._task
            self._task = None

    async def _wait(self, delay):
        if self._stop.is_set():
            return True
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=delay)
            return True
        except TimeoutError:
            return False

    async def run_once(self):
        async def send(text, **kwargs):
            return await self.bot.send_message(
                chat_id=self.settings.mail_notification_chat_id, text=text, **kwargs,
            )
        await self.processor.process(send, automatic=True, stopping=self._stop.is_set)

    async def _run(self):
        if await self._wait(self.startup_delay):
            return
        while not self._stop.is_set():
            try:
                await self.run_once()
            except Exception as error:
                logger.warning("Mail auto check failed (%s)", type(error).__name__)
            if await self._wait(self.interval):
                break


async def start_mail_watcher(application):
    application.bot_data["mail_watcher"].start()


async def stop_mail_watcher(application):
    await application.bot_data["mail_watcher"].stop()
