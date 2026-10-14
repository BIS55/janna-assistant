"""Telegram-safe rendering shared by manual and background mail processing."""

from datetime import date, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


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


async def send_text(send, text):
    # Bound UTF-16 units too, so emoji cannot overflow Telegram's limit.
    chunk, units = [], 0
    for character in text:
        size = 2 if ord(character) > 0xFFFF else 1
        if units + size > 4000:
            await send("".join(chunk), parse_mode=None)
            chunk, units = [], 0
        chunk.append(character)
        units += size
    if chunk:
        await send("".join(chunk), parse_mode=None)


def _mail_block(mail, analysis, draft=None, *, draft_expected=False, tasks=None, tasks_expected=False):
    sender = _compact(mail["from_name"] or mail["from_address"] or "Неизвестный отправитель", 100)
    header = (f"📨 Новое письмо\n\nОт: {sender}\n"
              f"Тема: {_compact(mail['subject']) or '(без темы)'}\n{_date(mail['received_at'])}")
    if analysis is None:
        return header + "\n\n⚠️ AI-анализ временно недоступен."
    text = (header + f"\n\n{CATEGORY_LABELS[analysis.category]}\n"
            f"⚡ Приоритет: {PRIORITY_LABELS[analysis.priority]}\n\n"
            f"Кратко:\n{analysis.summary}")
    if tasks_expected:
        if tasks is None:
            return text + "\n\n⚠️ Не удалось добавить задачу в список. Повторим позже."
        if not tasks:
            return text + "\n\nКонкретные задачи не выделены."
        lines = [text, f"\n📋 Добавлено задач: {len(tasks)}"]
        for task in tasks:
            due = date.fromisoformat(task["due_date"]).strftime("%d.%m.%Y") if task["due_date"] else task["due_text"]
            lines.append(f"\n#{task['id']} {_compact(task['title'], 250)}" + (f"\nСрок: {due}" if due else ""))
        return "\n".join(lines)
    if draft_expected:
        if draft is not None:
            return text + f"\n\nПредлагаемый ответ:\n\n{draft.reply_text}"
        return text + "\n\n⚠️ Проект ответа временно не удалось подготовить."
    return text + f"\n\nПредлагаемое действие:\n{analysis.suggested_action}"


