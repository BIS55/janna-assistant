import asyncio
import base64
import io
import json
import logging
import mimetypes
from importlib.resources import files
from pathlib import Path

from openai import AsyncOpenAI
from telegram import InputFile, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .config import Settings
from .integrations.yandex_mail import YandexMailGateway
from .mail_handlers import MailChecker, check_mail
from .services.mail_classifier import MailClassifier
from .services.mail_reply_drafter import MailReplyDrafter
from .services.task_extractor import TaskExtractor
from .storage.tasks import TaskStore
from .task_handlers import handle_tasks
from .panel_handlers import register_panel_menu, show_panel
from .services.mail_watcher import MailWatcher, start_mail_watcher, stop_mail_watcher
from .storage.mail import MailStore
from .history_handlers import export_history, show_stats
from .storage.chat_history import ChatHistory
from .storage.uploads import UploadStore


# =========================================================
# НАСТРОЙКИ
# =========================================================

# Runtime state is populated explicitly by initialize(), never on import.
logger = logging.getLogger(__name__)
client = None
TELEGRAM_BOT_TOKEN = None
OPENAI_API_KEY = None
OPENAI_MODEL = "gpt-5.6-terra"
ALLOWED_TELEGRAM_USER_IDS = set()
CONVERSATIONS_FILE = Path("data/conversations.json")
SYSTEM_PROMPT = ""
conversations = {}
chat_history = None
upload_store = None
mail_checker = None
mail_enabled = False
task_store = None
panel_settings = None


def initialize(settings: Settings, openai_client=None) -> None:
    """Prepare one bot process; injected clients allow offline tests."""
    global client, TELEGRAM_BOT_TOKEN, OPENAI_API_KEY, OPENAI_MODEL, chat_history, upload_store
    global mail_checker, mail_enabled, task_store, panel_settings
    global ALLOWED_TELEGRAM_USER_IDS, CONVERSATIONS_FILE, SYSTEM_PROMPT, conversations
    panel_settings = settings
    TELEGRAM_BOT_TOKEN = settings.telegram_bot_token
    OPENAI_API_KEY = settings.openai_api_key
    OPENAI_MODEL = settings.openai_model
    ALLOWED_TELEGRAM_USER_IDS = set(settings.allowed_telegram_user_ids)
    client = (
        openai_client
        if openai_client is not None
        else AsyncOpenAI(api_key=settings.openai_api_key)
    )
    CONVERSATIONS_FILE = settings.data_dir / "conversations.json"
    settings.data_dir.mkdir(exist_ok=True)
    SYSTEM_PROMPT = (
        files("english_tony_bot")
        .joinpath("prompts/system.txt")
        .read_text(encoding="utf-8")
    )
    conversations = load_conversations()
    chat_history = ChatHistory(
        settings.data_dir / "chat_log.db",
        sensitive_values=(settings.telegram_bot_token or "", settings.openai_api_key or ""),
    )
    chat_history.initialize()
    upload_store = UploadStore(
        settings.data_dir, max_size_bytes=MAX_FILE_SIZE, enabled=settings.save_uploads,
        sensitive_values=(settings.telegram_bot_token or "", settings.openai_api_key or ""),
    )

    task_store = TaskStore(
        settings.data_dir / "tasks.db",
        sensitive_values=(settings.telegram_bot_token, settings.openai_api_key, settings.yandex_imap_app_password),
    )
    mail_enabled = settings.yandex_mail_enabled
    mail_checker = MailChecker(
        YandexMailGateway(
            host=settings.yandex_imap_host, port=settings.yandex_imap_port,
            username=settings.yandex_imap_username, app_password=settings.yandex_imap_app_password,
        ),
        MailStore(settings.data_dir / "mail.db"),
        classifier=MailClassifier(
            client, settings.openai_model,
            sensitive_values=(settings.telegram_bot_token, settings.openai_api_key,
                              settings.yandex_imap_app_password, str(settings.data_dir.resolve()), str(Path.cwd())),
        ) if settings.mail_ai_classification_enabled else None,
        drafter=MailReplyDrafter(
            client, settings.openai_model, signature=settings.mail_reply_signature,
            sensitive_values=(settings.telegram_bot_token, settings.openai_api_key,
                              settings.yandex_imap_app_password, str(settings.data_dir.resolve()), str(Path.cwd())),
        ) if settings.mail_ai_classification_enabled else None,
        task_extractor=TaskExtractor(
            client, settings.openai_model,
            sensitive_values=(settings.telegram_bot_token, settings.openai_api_key,
                              settings.yandex_imap_app_password, str(settings.data_dir.resolve()), str(Path.cwd())),
        ) if settings.mail_ai_classification_enabled else None,
        task_store=task_store,
    )


SUPPORTED_EXTENSIONS = {
    ".pdf",
    ".doc",
    ".docx",
    ".rtf",
    ".odt",
    ".ppt",
    ".pptx",
    ".txt",
    ".md",
    ".json",
    ".html",
    ".xml",
    ".csv",
    ".xls",
    ".xlsx",
}

# Telegram Bot API имеет ограничения на загрузку.
# Держим небольшой запас.
MAX_FILE_SIZE = 19 * 1024 * 1024


# =========================================================
# РАБОТА С CONVERSATION ID
# =========================================================

def load_conversations() -> dict:
    if not CONVERSATIONS_FILE.exists():
        return {}

    try:
        return json.loads(
            CONVERSATIONS_FILE.read_text(
                encoding="utf-8"
            )
        )

    except (json.JSONDecodeError, OSError):
        return {}


def save_conversations(
    conversations: dict,
) -> None:
    CONVERSATIONS_FILE.write_text(
        json.dumps(
            conversations,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )




# =========================================================
# ДОСТУП
# =========================================================

def is_allowed(
    update: Update,
) -> bool:

    user = update.effective_user

    if not user:
        return False

    # Если whitelist пуст —
    # бот временно доступен всем.
    if not ALLOWED_TELEGRAM_USER_IDS:
        return True

    return (
        str(user.id)
        in ALLOWED_TELEGRAM_USER_IDS
    )


async def deny_access(
    update: Update,
) -> None:

    user = update.effective_user

    if not user or not update.message:
        return

    await update.message.reply_text(
        "🔒 Это приватный бот.\n\n"
        f"Ваш Telegram ID: {user.id}\n\n"
        "Передайте этот ID владельцу бота "
        "для получения доступа."
    )


# =========================================================
# TELEGRAM — ОТПРАВКА РЕЗУЛЬТАТОВ
# =========================================================

async def send_long_message(
    update: Update,
    text: str,
) -> None:

    if not text:
        return

    chunk_size = 4000

    for start in range(
        0,
        len(text),
        chunk_size,
    ):
        await update.message.reply_text(
            text[
                start:start + chunk_size
            ]
        )


async def send_result(
    update: Update,
    text: str,
    generated_files: list[dict],
    generated_images: list[bytes],
) -> None:

    # ---------- ТЕКСТ ----------

    if text and text.strip():
        await send_long_message(
            update,
            text,
        )

    # ---------- ФАЙЛЫ ----------

    for generated_file in generated_files:

        file_bytes = generated_file["data"]
        filename = generated_file["filename"]

        if len(file_bytes) > 45 * 1024 * 1024:

            await update.message.reply_text(
                f"⚠️ Файл {filename} получился "
                "слишком большим для отправки "
                "через Telegram."
            )

            continue

        file_object = io.BytesIO(
            file_bytes
        )

        file_object.seek(0)

        await update.message.reply_document(
            document=InputFile(
                file_object,
                filename=filename,
            )
        )

    # ---------- ИЗОБРАЖЕНИЯ ----------

    for index, image_bytes in enumerate(
        generated_images,
        start=1,
    ):

        image_file = io.BytesIO(
            image_bytes
        )

        image_file.seek(0)

        image_file.name = (
            f"janna-assistant-image-{index}.png"
        )

        await update.message.reply_photo(
            photo=image_file
        )


# =========================================================
# OPENAI CONVERSATIONS
# =========================================================

async def get_conversation_id(
    user_id: int,
) -> str:

    key = str(user_id)

    if key in conversations:
        return conversations[key]

    conversation = (
        await client.conversations.create(
            metadata={
                "telegram_user_id": key,
                "bot": "janna-assistant",
            }
        )
    )

    conversations[key] = (
        conversation.id
    )

    save_conversations(
        conversations
    )

    return conversation.id


# =========================================================
# ИЗВЛЕЧЕНИЕ ФАЙЛОВ ИЗ CODE INTERPRETER
# =========================================================

async def extract_generated_files(
    response,
) -> list[dict]:

    generated_files = []
    seen_files = set()

    for item in response.output:

        if (
            getattr(item, "type", None)
            != "message"
        ):
            continue

        contents = (
            getattr(
                item,
                "content",
                [],
            )
            or []
        )

        for content in contents:

            annotations = (
                getattr(
                    content,
                    "annotations",
                    [],
                )
                or []
            )

            for annotation in annotations:

                if (
                    getattr(
                        annotation,
                        "type",
                        None,
                    )
                    != "container_file_citation"
                ):
                    continue

                file_id = getattr(
                    annotation,
                    "file_id",
                    None,
                )

                container_id = getattr(
                    annotation,
                    "container_id",
                    None,
                )

                filename = getattr(
                    annotation,
                    "filename",
                    None,
                )

                if not file_id:
                    continue

                if not container_id:
                    continue

                if file_id in seen_files:
                    continue

                seen_files.add(
                    file_id
                )

                file_response = (
                    await client
                    .containers
                    .files
                    .content
                    .retrieve(
                        file_id,
                        container_id=container_id,
                    )
                )

                generated_files.append(
                    {
                        "filename": (
                            filename
                            or
                            f"janna-assistant-{file_id}"
                        ),
                        "data": (
                            file_response.content
                        ),
                    }
                )

    return generated_files


# =========================================================
# ИЗВЛЕЧЕНИЕ СГЕНЕРИРОВАННЫХ ИЗОБРАЖЕНИЙ
# =========================================================

def extract_generated_images(
    response,
) -> list[bytes]:

    generated_images = []

    for item in response.output:

        if (
            getattr(item, "type", None)
            != "image_generation_call"
        ):
            continue

        result = getattr(
            item,
            "result",
            None,
        )

        if not result:
            continue

        try:
            image_bytes = (
                base64.b64decode(result)
            )

            generated_images.append(
                image_bytes
            )

        except Exception as error:
            logger.error("Operation failed (%s)", type(error).__name__)

    return generated_images


# =========================================================
# ОСНОВНОЙ ЗАПРОС В OPENAI
# =========================================================

async def ask_openai(
    user_id: int,
    content: list,
) -> tuple[
    str,
    list[dict],
    list[bytes],
]:

    conversation_id = (
        await get_conversation_id(
            user_id
        )
    )

    response = (
        await client.responses.create(
            model=OPENAI_MODEL,

            conversation=(
                conversation_id
            ),

            instructions=(
                SYSTEM_PROMPT
            ),

            tools=[
                {
                    "type": "code_interpreter",
                    "container": {
                        "type": "auto",
                    },
                },
                {
                    "type": "image_generation",
                    "model": (
                        "gpt-image-2.5-flare"
                    ),
                },
            ],

            input=[
                {
                    "role": "user",
                    "content": content,
                }
            ],
        )
    )

    generated_files = (
        await extract_generated_files(
            response
        )
    )

    generated_images = (
        extract_generated_images(
            response
        )
    )

    text = (
        response.output_text
        or "Готово."
    )

    return (
        text,
        generated_files,
        generated_images,
    )


# =========================================================
# /START
# =========================================================

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    user = update.effective_user

    if not user:
        return

    if not is_allowed(update):

        await deny_access(
            update
        )

        return

    await update.message.reply_text(
        f"Привет, {user.first_name}! 👋\n\n"
        "Я Janna Assistant — твой учебный "
        "AI-ассистент.\n\n"

        "Мне можно отправлять:\n\n"

        "💬 обычные вопросы\n"
        "📷 фотографии заданий\n"
        "📄 PDF\n"
        "📝 Word\n"
        "📊 Excel и CSV\n"
        "📽 PowerPoint\n"
        "📁 текстовые файлы\n\n"

        "Я также могу создавать:\n\n"

        "📝 Word-документы\n"
        "📊 Excel-таблицы\n"
        "📄 PDF\n"
        "📽 презентации\n"
        "🎨 изображения и инфографику\n\n"

        "К фотографии или файлу можно "
        "добавить подпись с заданием.\n\n"

        "Команда /new начинает "
        "новый диалог.\n\n"

        f"Telegram ID: {user.id}"
    )


# =========================================================
# /NEW
# =========================================================

async def new_conversation(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if not is_allowed(update):

        await deny_access(
            update
        )

        return

    user = update.effective_user

    conversation = (
        await client.conversations.create(
            metadata={
                "telegram_user_id": (
                    str(user.id)
                ),
                "bot": "janna-assistant",
            }
        )
    )

    conversations[
        str(user.id)
    ] = conversation.id

    save_conversations(
        conversations
    )

    await update.message.reply_text(
        "✨ Новый диалог создан.\n\n"
        "Предыдущий контекст больше "
        "не используется."
    )


# =========================================================
# ОБЫЧНЫЙ ТЕКСТ
# =========================================================

def is_workspace_allowed(update):
    user = update.effective_user
    return user is not None and str(user.id) in ALLOWED_TELEGRAM_USER_IDS


async def _task_command(update, context, command):
    if not is_workspace_allowed(update):
        await deny_access(update)
        return
    await handle_tasks(update, context, task_store, command)


async def panel_command(update, context):
    if not is_workspace_allowed(update):
        await deny_access(update)
        return
    await show_panel(update, panel_settings)


async def tasks_command(update, context):
    await _task_command(update, context, "tasks")


async def task_command(update, context):
    await _task_command(update, context, "task")


async def done_command(update, context):
    await _task_command(update, context, "done")


async def mail_check_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Unlike legacy chat access, mail access never permits an empty whitelist.
    if not is_workspace_allowed(update):
        await deny_access(update)
        return
    await check_mail(update, mail_checker, enabled=mail_enabled)


async def export_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        await deny_access(update)
        return
    await export_history(update, chat_history)


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        await deny_access(update)
        return
    await show_stats(update, chat_history)


async def logged_request(update, content, message_type, text=None, filename=None, upload=None):
    """Record accepted input and generated answer without storing file bytes."""
    user = update.effective_user
    metadata = dict(
        telegram_user_id=user.id,
        telegram_username=getattr(user, "username", None),
        chat_id=update.effective_chat.id,
        message_type=message_type,
        filename=filename,
    )
    conversation_id = conversations.get(str(user.id))
    try:
        conversation_id = await get_conversation_id(user.id)
    finally:
        await asyncio.to_thread(
            chat_history.record, **metadata, conversation_id=conversation_id,
            role="user", text=text, **(upload or {}),
        )
    result = await ask_openai(user.id, content)
    await asyncio.to_thread(
        chat_history.record, **metadata, conversation_id=conversation_id,
        role="assistant", text=result[0],
    )
    return result


async def handle_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if not is_allowed(update):

        await deny_access(
            update
        )

        return

    user = update.effective_user
    text = update.message.text

    await context.bot.send_chat_action(
        chat_id=(
            update.effective_chat.id
        ),
        action=ChatAction.TYPING,
    )

    try:

        (
            answer,
            generated_files,
            generated_images,
        ) = await logged_request(
            update,
            [
                {
                    "type": "input_text",
                    "text": text,
                }
            ],
            message_type="text", text=text, filename=None,
        )

        await send_result(
            update,
            answer,
            generated_files,
            generated_images,
        )

    except Exception as error:

        logger.error("Operation failed (%s)", type(error).__name__)

        await update.message.reply_text(
            "⚠️ Не удалось обработать "
            "сообщение.\n\n"
            "Подробность ошибки находится "
            "в терминале."
        )


# =========================================================
# ФОТОГРАФИИ
# =========================================================

async def handle_photo(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if not is_allowed(update):

        await deny_access(
            update
        )

        return

    user = update.effective_user
    message = update.message

    await context.bot.send_chat_action(
        chat_id=(
            update.effective_chat.id
        ),
        action=ChatAction.TYPING,
    )

    try:

        # Telegram хранит несколько размеров.
        # Последний — самый большой.
        photo = message.photo[-1]

        telegram_file = (
            await context.bot.get_file(
                photo.file_id
            )
        )

        image_bytes = bytes(
            await telegram_file
            .download_as_bytearray()
        )

        upload = await asyncio.to_thread(
            upload_store.save, image_bytes, original_filename="photo.jpg", mime_type="image/jpeg",
        )

        image_base64 = (
            base64.b64encode(
                image_bytes
            ).decode("utf-8")
        )

        prompt = (
            message.caption
            or
            (
                "Проанализируй это изображение. "
                "Если на нем учебное задание, "
                "реши его и понятно объясни ответ."
            )
        )

        (
            answer,
            generated_files,
            generated_images,
        ) = await logged_request(
            update,
            [
                {
                    "type": "input_image",
                    "image_url": (
                        "data:image/jpeg;base64,"
                        + image_base64
                    ),
                    "detail": "auto",
                },
                {
                    "type": "input_text",
                    "text": prompt,
                },
            ],
            message_type="photo", text=message.caption, filename=None, upload=upload,
        )

        await send_result(
            update,
            answer,
            generated_files,
            generated_images,
        )

    except Exception as error:

        logger.error("Operation failed (%s)", type(error).__name__)

        await message.reply_text(
            "⚠️ Не удалось обработать "
            "изображение.\n\n"
            "Подробность ошибки находится "
            "в терминале."
        )


# =========================================================
# ДОКУМЕНТЫ
# =========================================================

async def handle_document(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if not is_allowed(update):

        await deny_access(
            update
        )

        return

    user = update.effective_user
    message = update.message
    document = message.document

    file_name = (
        document.file_name
        or "document"
    )

    extension = (
        Path(file_name)
        .suffix
        .lower()
    )

    if (
        extension
        not in SUPPORTED_EXTENSIONS
    ):

        await message.reply_text(
            "⚠️ Этот формат пока "
            "не поддерживается.\n\n"

            "Можно отправлять:\n"
            "PDF, Word, PowerPoint, "
            "Excel, CSV и текстовые файлы."
        )

        return

    if (
        document.file_size
        and
        document.file_size
        > MAX_FILE_SIZE
    ):

        await message.reply_text(
            "⚠️ Файл слишком большой.\n\n"
            "Пока принимаю файлы "
            "до 19 МБ."
        )

        return

    await context.bot.send_chat_action(
        chat_id=(
            update.effective_chat.id
        ),
        action=ChatAction.TYPING,
    )

    try:

        telegram_file = (
            await context.bot.get_file(
                document.file_id
            )
        )

        file_bytes = bytes(
            await telegram_file
            .download_as_bytearray()
        )

        file_base64 = (
            base64.b64encode(
                file_bytes
            ).decode("utf-8")
        )

        mime_type = (
            document.mime_type
            or
            mimetypes.guess_type(
                file_name
            )[0]
            or
            "application/octet-stream"
        )

        upload = await asyncio.to_thread(
            upload_store.save, file_bytes, original_filename=file_name, mime_type=mime_type,
        )

        prompt = (
            message.caption
            or
            (
                "Изучи этот файл и "
                "объясни, что в нем содержится. "
                "Если это учебное задание, "
                "помоги его выполнить."
            )
        )

        (
            answer,
            generated_files,
            generated_images,
        ) = await logged_request(
            update,
            [
                {
                    "type": "input_file",
                    "filename": file_name,
                    "file_data": (
                        f"data:{mime_type};"
                        f"base64,{file_base64}"
                    ),
                },
                {
                    "type": "input_text",
                    "text": prompt,
                },
            ],
            message_type="document", text=message.caption, filename=file_name, upload=upload,
        )

        await send_result(
            update,
            answer,
            generated_files,
            generated_images,
        )

    except Exception as error:

        logger.error("Operation failed (%s)", type(error).__name__)

        await message.reply_text(
            "⚠️ Не удалось обработать файл.\n\n"
            "Подробность ошибки находится "
            "в терминале."
        )


# =========================================================
# ЗАПУСК
# =========================================================

async def post_init(application):
    await register_panel_menu(application)
    await start_mail_watcher(application)


def build_application(settings: Settings, openai_client=None) -> Application:
    settings.validate()
    initialize(settings, openai_client)

    application = (
        Application
        .builder()
        .token(
            TELEGRAM_BOT_TOKEN
        )
        .post_init(post_init)
        .post_stop(stop_mail_watcher)
        .post_shutdown(stop_mail_watcher)
        .build()
    )
    application.bot_data["panel_settings"] = settings
    application.bot_data["mail_watcher"] = MailWatcher(mail_checker, application.bot, settings)

    # Команды

    application.add_handler(
        CommandHandler(
            "start",
            start,
        )
    )

    application.add_handler(
        CommandHandler(
            "new",
            new_conversation,
        )
    )

    application.add_handler(CommandHandler("export", export_command))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CommandHandler("mail_check", mail_check_command))
    application.add_handler(CommandHandler("tasks", tasks_command))
    application.add_handler(CommandHandler("task", task_command))
    application.add_handler(CommandHandler("done", done_command))
    application.add_handler(CommandHandler("panel", panel_command))

    # Фото

    application.add_handler(
        MessageHandler(
            filters.PHOTO,
            handle_photo,
        )
    )

    # Документы

    application.add_handler(
        MessageHandler(
            filters.Document.ALL,
            handle_document,
        )
    )

    # Обычный текст

    application.add_handler(
        MessageHandler(
            filters.TEXT
            & ~filters.COMMAND,
            handle_text,
        )
    )

    application.add_error_handler(error_handler)
    return application


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Do not log exception messages, updates, tokens or private content."""
    logger.error("Unhandled bot error (%s)", type(context.error).__name__)


def main() -> None:
    application = build_application(Settings.from_env())
    print(
        "Janna Assistant запущен."
    )

    print(
        f"Модель: {OPENAI_MODEL}"
    )

    if ALLOWED_TELEGRAM_USER_IDS:

        print(
            "Разрешённые Telegram ID:",
            ", ".join(
                ALLOWED_TELEGRAM_USER_IDS
            ),
        )

    else:

        print(
            "ВНИМАНИЕ: whitelist отключён."
        )

    application.run_polling()


if __name__ == "__main__":
    main()
