"""Private Telegram views of the shared task workspace; no task automation."""

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .services.mail_rendering import _compact, send_text

logger = logging.getLogger(__name__)
STATUS_LABELS = {"new": "🆕 Новая", "in_progress": "В работе", "waiting": "Ожидает",
                 "done": "✅ Выполнена", "cancelled": "Отменена"}
PRIORITY_LABELS = {"low": "Низкий", "normal": "🟡 Обычный", "high": "Высокий"}


def today_moscow():
    try:
        zone = ZoneInfo("Europe/Moscow")
    except ZoneInfoNotFoundError:
        zone = timezone(timedelta(hours=3))
    return datetime.now(zone).date().isoformat()


def deadline(task):
    if task["due_date"]:
        return date.fromisoformat(task["due_date"]).strftime("%d.%m.%Y")
    return task["due_text"] or "Не указан"


def _task_id(args):
    if len(args) != 1 or not args[0].isascii() or not args[0].isdecimal() or len(args[0]) > 19:
        return None
    value = int(args[0])
    return value if 0 < value <= 2**63 - 1 else None


def task_list(rows, total, today):
    if not total:
        return "📋 Активных задач нет."
    lines, previous = ["📋 Задачи"], None
    for task in rows:
        due = task["due_date"]
        group = ("🔴 Просрочено" if due < today else "🟠 Сегодня" if due == today else "📅 Ближайшие") if due else "🗂 Без точного срока"
        if group != previous:
            lines.append("\n" + group)
            previous = group
        lines.append(f"\n#{task['id']} {_compact(task['title'], 250)}\nСрок: {deadline(task)}")
    lines.append(f"\nВсего активных: {total}")
    if total > len(rows):
        lines.append(f"Показано {len(rows)}; ещё: {total - len(rows)}.")
    return "\n".join(lines)


async def handle_tasks(update, context, store, command):
    if update.effective_chat.id != update.effective_user.id:
        await update.message.reply_text("🔒 Задачи доступны только в личном чате с ботом.")
        return
    try:
        if command == "tasks":
            today = today_moscow()
            rows, total = await asyncio.to_thread(store.active, today)
            text = task_list(rows, total, today)
        else:
            task_id = _task_id(context.args or [])
            if task_id is None:
                await update.message.reply_text(f"Использование: /{command} <номер>")
                return
            task = await asyncio.to_thread(store.done if command == "done" else store.get, task_id)
            if task is None:
                text = f"Задача #{task_id} не найдена."
            elif command == "done":
                text = (f"Задача #{task_id} отменена; перевод в выполненные недоступен."
                        if task["status"] == "cancelled" else f"✅ Задача #{task_id} выполнена:\n{task['title']}")
            else:
                text = (f"📌 Задача #{task_id}\n\n{task['title']}\n\n"
                        f"Статус: {STATUS_LABELS[task['status']]}\nПриоритет: {PRIORITY_LABELS[task['priority']]}\n"
                        f"Срок: {deadline(task)}\n\nОписание:\n{task['description'] or 'Нет дополнительных деталей.'}\n\n"
                        f"Источник:\n📨 «{task['source_subject'] or 'Без темы'}»\n{task['source_sender'] or 'Не указан'}")
    except Exception as error:
        logger.warning("Task operation failed (%s)", type(error).__name__)
        await update.message.reply_text("⚠️ Список задач временно недоступен.")
        return
    await send_text(update.message.reply_text, text)
