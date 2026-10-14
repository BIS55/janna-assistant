"""On-demand mail checking; blocking IMAP and SQLite run off the event loop."""

import asyncio
import logging
from datetime import timedelta, timezone
from email.utils import parsedate_to_datetime
from threading import Lock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .services.mail_classifier import MailAnalysis
from .services.mail_reply_drafter import MailReplyDraft

logger = logging.getLogger(__name__)


class MailChecker:
    def __init__(self, gateway, store, classifier=None, drafter=None):
        self.gateway = gateway
        self.store = store
        self._lock = Lock()
        self.classifier = classifier
        self.drafter = drafter
        self.delivery_lock = asyncio.Lock()

    def prepare(self):
        with self._lock:
            mailbox, messages = self.gateway.fetch_new(self.store.known_uids)
            new = self.store.save_new(mailbox, messages, request_analysis=self.classifier is not None)
            pending = self.store.pending(
                mailbox, preferred_uids=[mail.uid for mail in new], include_drafts=self.drafter is not None,
            ) if self.classifier else []
            return mailbox, new, pending

    def check(self):
        return self.prepare()[1]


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


CATEGORY_LABELS = {
    "question": "❓ Тип: Вопрос", "task": "✅ Тип: Задача",
    "information": "ℹ️ Тип: Информация", "irrelevant": "🚫 Тип: Нерелевантное",
}
PRIORITY_LABELS = {"low": "низкий", "normal": "обычный", "high": "высокий"}


async def _send_text(message, text):
    # Bound UTF-16 units too, so emoji cannot overflow Telegram's limit.
    chunk, units = [], 0
    for character in text:
        size = 2 if ord(character) > 0xFFFF else 1
        if units + size > 4000:
            await message.reply_text("".join(chunk), parse_mode=None)
            chunk, units = [], 0
        chunk.append(character)
        units += size
    if chunk:
        await message.reply_text("".join(chunk), parse_mode=None)


def _mail_block(mail, analysis, draft=None, *, draft_expected=False):
    sender = _compact(mail["from_name"] or mail["from_address"] or "Неизвестный отправитель", 100)
    header = (f"📨 Новое письмо\n\nОт: {sender}\n"
              f"Тема: {_compact(mail['subject']) or '(без темы)'}\n{_date(mail['received_at'])}")
    if analysis is None:
        return header + "\n\n⚠️ AI-анализ временно недоступен."
    text = (header + f"\n\n{CATEGORY_LABELS[analysis.category]}\n"
            f"⚡ Приоритет: {PRIORITY_LABELS[analysis.priority]}\n\n"
            f"Кратко:\n{analysis.summary}")
    if draft_expected:
        if draft is not None:
            return text + f"\n\nПредлагаемый ответ:\n\n{draft.reply_text}"
        return text + "\n\n⚠️ Проект ответа временно не удалось подготовить."
    return text + f"\n\nПредлагаемое действие:\n{analysis.suggested_action}"


async def _analysis(checker, mailbox, mail):
    try:
        if mail["ai_analyzed_at"]:
            return MailAnalysis.from_dict({
                "category": mail["ai_category"], "priority": mail["ai_priority"],
                "summary": mail["ai_summary"], "suggested_action": mail["ai_suggested_action"],
            })
        analysis = await checker.classifier.classify(mail)
        await asyncio.to_thread(checker.store.save_analysis, mailbox, mail["uid"], analysis, checker.classifier.model)
        return analysis
    except Exception as error:
        logger.warning("Mail analysis failed (%s)", type(error).__name__)
        return None


async def _reply_draft(checker, mailbox, mail, analysis):
    try:
        if mail["reply_drafted_at"]:
            return MailReplyDraft.from_dict({"reply_text": mail["reply_draft"]})
        await asyncio.to_thread(checker.store.request_reply_draft, mailbox, mail["uid"])
        draft = await checker.drafter.draft(mail, analysis)
        await asyncio.to_thread(checker.store.save_reply_draft, mailbox, mail["uid"], draft, checker.drafter.model)
        return draft
    except Exception as error:
        logger.warning("Mail reply draft failed (%s)", type(error).__name__)
        return None


async def _mark_presented(checker, mailbox, uid):
    try:
        await asyncio.to_thread(checker.store.mark_presented, mailbox, uid)
    except Exception as error:
        logger.warning("Mail presentation state failed (%s)", type(error).__name__)


async def check_mail(update, checker, *, enabled: bool):
    if update.effective_chat.id != update.effective_user.id:
        await update.message.reply_text("🔒 Проверка почты доступна только в личном чате с ботом.")
        return
    if not enabled:
        await update.message.reply_text("📭 Интеграция с Яндекс.Почтой отключена.")
        return
    # Serialize the complete fetch/analyze/present cycle inside this bot process.
    async with checker.delivery_lock:
        try:
            mailbox, messages, pending = await asyncio.to_thread(checker.prepare)
        except Exception as error:
            logger.warning("Mail check failed (%s)", type(error).__name__)
            await update.message.reply_text("⚠️ Не удалось проверить почту.")
            return
        if checker.classifier is not None and pending:
            for mail in pending:
                analysis = await _analysis(checker, mailbox, mail)
                draft_expected = (checker.drafter is not None and analysis is not None
                                  and analysis.category == "question" and mail["ai_requested"] == 1)
                draft = await _reply_draft(checker, mailbox, mail, analysis) if draft_expected else None
                await _send_text(update.message, _mail_block(mail, analysis, draft, draft_expected=draft_expected))
                await _mark_presented(checker, mailbox, mail["uid"])
            return
        lines = [f"📬 Новые письма: {len(messages)}"]
        for index, message in enumerate(messages, 1):
            sender = _compact(message.from_name or message.from_address or "Неизвестный отправитель", 100)
            lines.append(f"\n{index}. {sender}\nТема: {_compact(message.subject) or '(без темы)'}\n{_date(message.date)}")
        await _send_text(update.message, "\n".join(lines))
        for message in messages:
            await _mark_presented(checker, mailbox, message.uid)
