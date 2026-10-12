"""Small Telegram adapters for private, user-scoped history commands."""

import asyncio
import io

from telegram import InputFile


async def _private(update) -> bool:
    if update.effective_chat.id != update.effective_user.id:
        await update.message.reply_text("🔒 История доступна только в личном чате с ботом.")
        return False
    return True


async def export_history(update, history) -> None:
    if not await _private(update):
        return
    data = await asyncio.to_thread(history.export_csv, update.effective_user.id)
    if data is None:
        await update.message.reply_text("⚠️ История временно недоступна. Попробуйте позже.")
        return
    await update.message.reply_document(
        document=InputFile(io.BytesIO(data), filename="chat_history.csv")
    )


async def show_stats(update, history) -> None:
    if not await _private(update):
        return
    stats = await asyncio.to_thread(history.stats, update.effective_user.id)
    if stats is None:
        await update.message.reply_text("⚠️ История временно недоступна. Попробуйте позже.")
        return
    await update.message.reply_text(
        "📊 Ваша история\n\n"
        f"Сообщений пользователя: {stats['user_messages']}\n"
        f"Ответов ассистента: {stats['assistant_messages']}\n"
        f"Текстовых запросов: {stats['text_requests']}\n"
        f"Фото: {stats['photos']}\n"
        f"Документов: {stats['documents']}\n"
        f"Первое сообщение (UTC): {stats['first_message'] or 'нет'}\n"
        f"Последнее сообщение (UTC): {stats['last_message'] or 'нет'}"
    )
