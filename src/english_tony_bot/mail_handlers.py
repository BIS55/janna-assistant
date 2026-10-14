"""Thin manual Telegram adapter for the shared mail processor."""

# Re-export the existing checker for compatibility with callers and tests.
from .services.mail_processor import MailChecker, MailProcessor


async def check_mail(update, checker, *, enabled: bool):
    if update.effective_chat.id != update.effective_user.id:
        await update.message.reply_text("🔒 Проверка почты доступна только в личном чате с ботом.")
        return
    if not enabled:
        await update.message.reply_text("📭 Интеграция с Яндекс.Почтой отключена.")
        return
    await MailProcessor(checker).process(update.message.reply_text)
