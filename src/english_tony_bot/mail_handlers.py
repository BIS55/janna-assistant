"""On-demand mail checking; blocking IMAP and SQLite run off the event loop."""

import asyncio
import logging
from datetime import timedelta, timezone
from email.utils import parsedate_to_datetime
from threading import Lock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)


class MailChecker:
    def __init__(self, gateway, store):
        self.gateway = gateway
        self.store = store
        self._lock = Lock()

    def check(self):
        with self._lock:
            mailbox, messages = self.gateway.fetch_new(self.store.known_uids)
            return self.store.save_new(mailbox, messages)


def _compact(value: str, limit: int = 160) -> str:
    return " ".join(value.split())[:limit]


def _date(value: str) -> str:
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            return "Дата не указана"
        try:
            local_zone = ZoneInfo("Europe/Moscow")
        except ZoneInfoNotFoundError:
            # Slim Docker images may have no IANA tzdata. Moscow is UTC+3.
            local_zone = timezone(timedelta(hours=3))
        return date.astimezone(local_zone).strftime("%d.%m.%Y %H:%M")
    except (ValueError, TypeError, OverflowError):
        return "Дата не указана"


async def check_mail(update, checker, *, enabled: bool):
    if update.effective_chat.id != update.effective_user.id:
        await update.message.reply_text("🔒 Проверка почты доступна только в личном чате с ботом.")
        return
    if not enabled:
        await update.message.reply_text("📭 Интеграция с Яндекс.Почтой отключена.")
        return
    try:
        messages = await asyncio.to_thread(checker.check)
    except Exception as error:
        logger.warning("Mail check failed (%s)", type(error).__name__)
        await update.message.reply_text("⚠️ Не удалось проверить почту.")
        return
    lines = [f"📬 Новые письма: {len(messages)}"]
    for index, message in enumerate(messages, 1):
        sender = _compact(message.from_name or message.from_address or "Неизвестный отправитель", 100)
        lines.append(f"\n{index}. {sender}\nТема: {_compact(message.subject) or '(без темы)'}\n{_date(message.date)}")
    await update.message.reply_text("\n".join(lines), parse_mode=None)
