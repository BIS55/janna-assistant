# Janna Assistant

Telegram AI-assistant for work tasks.

## Purpose

Janna Assistant is a private Telegram bot designed for professional work:
- text questions;
- image and screenshot analysis;
- PDF, Word, Excel and PowerPoint analysis;
- document and spreadsheet generation;
- image generation;
- persistent OpenAI conversation context.

Primary user context:
- university administrative and technical work;
- distance learning systems;
- Moodle and related educational platforms;
- technical support;
- business correspondence;
- reports, instructions and spreadsheets.

## Architecture

Telegram
    ↓
python-telegram-bot
    ↓
OpenAI Responses API
    ├── Conversations
    ├── Code Interpreter
    └── Image Generation
    ↓
Telegram response

## Main application

Current Python package:

src/english_tony_bot/

Main module:

src/english_tony_bot/bot.py

The historical package name `english_tony_bot` remains from the original prototype.
Do not rename it unless explicitly requested, because Docker and deployment currently depend on it.

## Secrets

Never commit or expose:

- .env
- Telegram bot tokens
- OpenAI API keys
- user conversation data
- data/
- databases
- logs containing private user content

Do not print secrets in logs.

## Local development

Install:

uv sync

Syntax check:

uv run python -m py_compile src/english_tony_bot/bot.py

Run:

uv run python -m english_tony_bot.bot

## Docker

Build/run:

docker compose up -d --build

Logs:

docker compose logs --tail=100

## Production

Production directory:

/opt/janna-assistant

Container:

janna-assistant

Runtime data must remain outside the Docker image through:

./data:/app/data

Never delete or overwrite production `data/` during deployment.

## Development rules

- Prefer small, focused changes.
- Preserve existing working Telegram functionality.
- Do not rewrite unrelated code.
- Keep secrets outside source control.
- Run syntax/tests before considering a change complete.
- When modifying persistence, preserve backward compatibility with existing conversations.
- For risky changes, explain the migration path.
- Use branches/PRs for non-trivial changes.
