"""Runtime configuration; importing this module does not load .env."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str | None = field(default=None, repr=False)
    openai_api_key: str | None = field(default=None, repr=False)
    openai_model: str = "gpt-5.6-terra"
    allowed_telegram_user_ids: frozenset[str] = frozenset()
    data_dir: Path = Path("data")
    save_uploads: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        return cls(
            save_uploads=os.getenv("SAVE_UPLOADS", "true").strip().lower() in {"true", "1", "yes", "on"},
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN"),
            openai_api_key=os.getenv("OPENAI_API_KEY"),
            openai_model=os.getenv("OPENAI_MODEL", "gpt-5.6-terra"),
            allowed_telegram_user_ids=frozenset(
                value.strip()
                for value in os.getenv("ALLOWED_TELEGRAM_USER_IDS", "").split(",")
                if value.strip()
            ),
        )

    def validate(self) -> None:
        if not self.telegram_bot_token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN не найден в .env")
        if not self.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY не найден в .env")
