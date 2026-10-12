# Janna Assistant

Приватный Telegram-ассистент на Python 3.13: текст, фотографии и документы,
контекст через OpenAI Conversations, создание файлов и изображений через
Responses API. Историческое имя Python-пакета — `english_tony_bot`.

## Локальный запуск

Нужны Python 3.13 и uv. Из корня репозитория:

```bash
uv sync --frozen
```

Для реального запуска задайте `TELEGRAM_BOT_TOKEN` и `OPENAI_API_KEY` через
окружение или локальный `.env`. Не добавляйте `.env` в Git.
Необязательные настройки:

- `OPENAI_MODEL`: по умолчанию `gpt-5.6-terra`.
- `ALLOWED_TELEGRAM_USER_IDS`: Telegram ID через запятую. Пустое значение
  сохраняет текущую политику: доступ разрешён всем пользователям.

```bash
uv run --frozen python -m english_tony_bot.bot
# Эквивалентная консольная команда:
uv run --frozen english-tony-bot
```

Команды бота: `/start` — справка, `/new` — новый диалог.
Соответствия пользователей и conversation ID сохраняются в
`data/conversations.json` относительно текущей рабочей директории.
Формат JSON не изменён; миграция существующих данных не требуется.

## Локальные проверки без API и секретов

```bash
uv run --frozen python -m unittest discover -s tests -v
uv run --frozen python -m compileall -q src tests
```

Тесты используют mocks OpenAI и Telegram и временные каталоги для JSON.
Импорт модулей не загружает `.env`, не создаёт API-клиент и не читает/создаёт
хранилище. Эти действия выполняются явно при запуске приложения.

В облачной среде с домашним каталогом только для чтения перед командами uv:

```bash
export UV_CACHE_DIR=/workspace/.cache/uv
export UV_PYTHON_INSTALL_DIR=/workspace/.local/share/uv/python
```

## Docker

Из корня репозитория, с локальным `.env` для реального запуска:

```bash
docker compose up -d --build
docker compose logs --tail=100
```

Сохранены контейнер `janna-assistant`, запуск
`python -m english_tony_bot.bot` и volume `./data:/app/data`.
Не удаляйте и не перезаписывайте production `data/`.
Не запускайте одновременно несколько polling-процессов с одним токеном.

## Структура

- `config.py`: настройки и их проверка при запуске.
- `bot.py`: обработчики, работа с JSON, сборка приложения и polling.
- `prompts/system.txt`: системная инструкция, поставляется внутри пакета.
- `__init__.py`: консольный entry point.
- `tests/test_bot.py`: офлайн-проверки поведения и инициализации.

Общий error handler записывает только тип исключения. Обработчики также
не выводят тексты исключений, содержимое сообщений или ключи.
