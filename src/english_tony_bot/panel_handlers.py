"""Private Mini App entry points, with no global menu registration."""

import logging
from urllib.parse import urlsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, WebAppInfo

logger = logging.getLogger(__name__)


def panel_url(settings):
    if not settings.mini_app_enabled:
        return None
    value = settings.mini_app_url
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.fragment or any(char.isspace() for char in value)):
            return None
        _ = url.port  # Reject invalid port syntax/range without logging the URL.
        return value
    except ValueError:
        return None


async def register_panel_menu(application):
    settings = application.bot_data["panel_settings"]
    url = panel_url(settings)
    if url is None:
        return
    for user in sorted(settings.allowed_telegram_user_ids):
        if not user.isascii() or not user.isdecimal() or not 0 < int(user) <= 2**63 - 1:
            continue
        try:
            await application.bot.set_chat_menu_button(
                chat_id=int(user), menu_button=MenuButtonWebApp(text="📋 Панель", web_app=WebAppInfo(url=url)),
            )
        except Exception as error:
            logger.warning("Mini App menu registration failed (%s)", type(error).__name__)


async def show_panel(update, settings):
    if update.effective_chat.id != update.effective_user.id:
        await update.message.reply_text("🔒 Панель доступна только в личном чате с ботом.")
        return
    url = panel_url(settings)
    if url is None:
        await update.message.reply_text("⚠️ Панель пока не настроена.")
        return
    await update.message.reply_text(
        "📋 Панель Janna Assistant",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Открыть панель", web_app=WebAppInfo(url=url))]]),
    )
