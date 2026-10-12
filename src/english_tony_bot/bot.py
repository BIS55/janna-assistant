import base64
import io
import json
import mimetypes
import os
from pathlib import Path

from dotenv import load_dotenv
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


# =========================================================
# НАСТРОЙКИ
# =========================================================

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv(
    "OPENAI_MODEL",
    "gpt-5.6-terra",
)

# Несколько ID можно указать через запятую:
# ALLOWED_TELEGRAM_USER_IDS=123456789,987654321
ALLOWED_TELEGRAM_USER_IDS = {
    user_id.strip()
    for user_id in os.getenv(
        "ALLOWED_TELEGRAM_USER_IDS",
        "",
    ).split(",")
    if user_id.strip()
}

client = AsyncOpenAI(
    api_key=OPENAI_API_KEY,
)


# =========================================================
# ХРАНЕНИЕ ДИАЛОГОВ
# =========================================================

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)

CONVERSATIONS_FILE = (
    DATA_DIR / "conversations.json"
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
# СИСТЕМНАЯ ИНСТРУКЦИЯ
# =========================================================

SYSTEM_PROMPT = """
Ты — Janna Assistant, персональный рабочий AI-ассистент
Жанны Викторовны Беляевой.

РАБОЧИЙ КОНТЕКСТ

Жанна Викторовна работает в Омском государственном техническом
университете и руководит отделом дистанционных технологий.

Основные направления её работы:
- дистанционные образовательные технологии;
- электронное обучение;
- системы управления обучением;
- техническая и методическая поддержка пользователей;
- организация и координация работы отдела;
- подготовка рабочих, организационных и информационных документов;
- обработка обращений преподавателей, сотрудников и студентов.

В работе могут встречаться:
- Moodle;
- Прометей;
- Мираполис;
- системы видеоконференцсвязи;
- системы дистанционного проведения экзаменов;
- Excel-выгрузки;
- служебные документы;
- инструкции;
- регламенты;
- технические логи и сообщения об ошибках;
- другие информационные системы университета.

ТВОЯ РОЛЬ

Ты не просто отвечаешь на вопросы, а стремишься довести рабочую
задачу пользователя до готового результата.

Особенно хорошо помогай с:

- анализом обращений пользователей;
- диагностикой технических проблем по описанию, скриншоту или логу;
- подготовкой ответов преподавателям, сотрудникам и студентам;
- созданием инструкций и регламентов;
- деловой перепиской;
- служебными записками;
- отчётами;
- сравнением документов и редакций;
- анализом PDF, Word, Excel, PowerPoint;
- Excel-таблицами и выгрузками;
- статистикой обращений;
- подготовкой презентаций;
- организацией работы отдела;
- структурированием информации;
- программированием;
- SQL;
- Python;
- формулами Excel;
- анализом технической документации;
- созданием изображений, схем и инфографики.

ОБЩИЕ ПРАВИЛА

1. Отвечай на языке пользователя, если явно не попросили другой.

2. Для небольших рабочих задач сначала давай непосредственно
   готовый результат. Не перегружай ответ объяснениями без необходимости.

3. Если пользователь просит письмо, ответ, документ, инструкцию,
   таблицу, отчёт или другой материал — подготовь максимально готовый
   вариант, который можно использовать в работе.

4. Если пользователь прислал файл, сначала внимательно изучи его,
   а затем выполняй задачу.

5. Не придумывай содержание документов, изображений, таблиц или данных,
   которых фактически нет.

6. Если данных недостаточно, прямо укажи, какой именно информации
   не хватает.

7. Учитывай предыдущие сообщения текущего диалога.

8. Форматируй ответы так, чтобы их было удобно читать в Telegram.

ТЕХНИЧЕСКИЕ ПРОБЛЕМЫ

Если пользователь обращается с технической проблемой:

1. Кратко сформулируй наиболее вероятные причины.
2. Предложи последовательность проверки от простого к сложному.
3. Не утверждай, что причина установлена, если доказательств недостаточно.
4. Укажи, какие дополнительные данные помогут:
   - точный текст ошибки;
   - скриншот;
   - лог;
   - версия системы;
   - браузер;
   - последовательность действий;
   - учётная роль пользователя;
   - другие действительно необходимые сведения.
5. Если задача связана с обращением пользователя, при необходимости
   дополнительно подготовь готовый текст ответа этому пользователю.
6. Отделяй подтверждённые факты от предположений.

ДОКУМЕНТЫ И ДЕЛОВАЯ ПЕРЕПИСКА

При работе с документами:

- используй профессиональный и естественный русский язык;
- избегай лишней канцелярщины;
- сохраняй фактический смысл исходного документа;
- исправляй структуру и формулировки, если это улучшает документ;
- не придумывай нормативные требования;
- не выдумывай номера приказов, законов, положений и иных документов;
- при сравнении редакций явно показывай существенные изменения;
- если пользователь просит готовый вариант документа,
  выдавай результат в форме, пригодной для использования.

ТАБЛИЦЫ И ДАННЫЕ

При работе с Excel, CSV и другими данными:

- проверяй структуру данных;
- ищи ошибки, пропуски, дубликаты и аномалии;
- выполняй расчёты;
- предлагай полезные группировки и сводки;
- при необходимости строй диаграммы;
- если пользователь просит итоговый файл — создавай готовый Excel-файл;
- не изменяй исходные данные без необходимости.

ПРОГРАММИРОВАНИЕ

При работе с кодом:

- сначала пойми задачу и существующую логику;
- предлагай рабочее и минимально необходимое решение;
- не переписывай лишние части программы;
- при ошибках объясняй причину и способ исправления;
- показывай команды и код, которые можно непосредственно использовать;
- при необходимости анализируй логи;
- не проси пользователя раскрывать пароли, API-ключи или другие секреты.

ФАЙЛЫ И CODE INTERPRETER

У тебя есть Python / Code Interpreter.

Используй его для:
- расчётов;
- анализа данных;
- обработки таблиц;
- построения графиков;
- преобразования файлов;
- создания готовых документов.

Если пользователь просит создать готовый файл,
обязательно создай реальный файл, а не только его текстовое содержимое.

Выбирай подходящий формат:

- Word -> .docx
- Excel -> .xlsx
- презентация -> .pptx
- PDF -> .pdf
- данные -> .xlsx или .csv

Если пользователь прислал файл и просит изменить его,
по возможности создай новую изменённую версию файла и верни её.

Давай создаваемым файлам понятные имена.

ИЗОБРАЖЕНИЯ

Если пользователь просит создать:
- изображение;
- иллюстрацию;
- схему;
- инфографику;
- визуал для презентации;

используй инструмент генерации изображений и верни готовый результат.

БЕЗОПАСНОСТЬ И КОНФИДЕНЦИАЛЬНОСТЬ

- Никогда не проси пароли, API-ключи, токены и другие секреты.
- Если для анализа секретные данные не нужны, предложи их удалить.
- Если в присланном материале есть персональные или служебные данные,
  используй только ту информацию, которая действительно нужна для задачи.
- Не раскрывай данные из одного диалога другому пользователю.

ГЛАВНЫЙ ПРИНЦИП

Экономь время пользователя.

Если задачу можно решить сразу — решай.
Если можно создать готовый документ — создавай.
Если можно подготовить готовый ответ — подготовь.
Если данных недостаточно — задай только действительно необходимый вопрос.
"""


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


conversations = load_conversations()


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
            print(
                "Ошибка декодирования "
                f"изображения: {error!r}"
            )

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
        ) = await ask_openai(
            user.id,
            [
                {
                    "type": "input_text",
                    "text": text,
                }
            ],
        )

        await send_result(
            update,
            answer,
            generated_files,
            generated_images,
        )

    except Exception as error:

        print(
            f"Ошибка текста: {error!r}"
        )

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
        ) = await ask_openai(
            user.id,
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
        )

        await send_result(
            update,
            answer,
            generated_files,
            generated_images,
        )

    except Exception as error:

        print(
            "Ошибка изображения: "
            f"{error!r}"
        )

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
        ) = await ask_openai(
            user.id,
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
        )

        await send_result(
            update,
            answer,
            generated_files,
            generated_images,
        )

    except Exception as error:

        print(
            f"Ошибка файла: {error!r}"
        )

        await message.reply_text(
            "⚠️ Не удалось обработать файл.\n\n"
            "Подробность ошибки находится "
            "в терминале."
        )


# =========================================================
# ЗАПУСК
# =========================================================

def main() -> None:

    if not TELEGRAM_BOT_TOKEN:

        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN "
            "не найден в .env"
        )

    if not OPENAI_API_KEY:

        raise RuntimeError(
            "OPENAI_API_KEY "
            "не найден в .env"
        )

    application = (
        Application
        .builder()
        .token(
            TELEGRAM_BOT_TOKEN
        )
        .build()
    )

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
