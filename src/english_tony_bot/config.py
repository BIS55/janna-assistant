"""Runtime configuration; importing this module does not load .env."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


def _integer(value: str, default=None):
    try:
        return int(value)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str | None = field(default=None, repr=False)
    openai_api_key: str | None = field(default=None, repr=False)
    openai_model: str = "gpt-5.6-terra"
    allowed_telegram_user_ids: frozenset[str] = frozenset()
    data_dir: Path = Path("data")
    save_uploads: bool = True
    mail_ai_classification_enabled: bool = True
    mail_reply_signature: str = "С уважением,\nЖанна Викторовна"
    mail_auto_check_enabled: bool = False
    mail_auto_check_interval_seconds: int = 60
    mail_notification_chat_id: int | None = field(default=None, repr=False)
    mini_app_enabled: bool = False
    mini_app_url: str = field(default="", repr=False)
    mini_app_auth_max_age_seconds: int = 3600
    yandex_mail_enabled: bool = False
    yandex_imap_host: str = "imap.yandex.com"
    yandex_imap_port: int = 993
    yandex_imap_username: str | None = field(default=None, repr=False)
    yandex_imap_app_password: str | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        try:
            mail_port = int(os.getenv("YANDEX_IMAP_PORT", "993"))
        except ValueError:
            mail_port = 0  # Report mail-only failure when checking; bot stays usable.
        return cls(
            mini_app_enabled=os.getenv("MINI_APP_ENABLED", "false").strip().lower() in {"true", "1", "yes", "on"},
            mini_app_url=os.getenv("MINI_APP_URL", ""),
            mini_app_auth_max_age_seconds=max(1, min(86400, _integer(os.getenv("MINI_APP_AUTH_MAX_AGE_SECONDS", "3600"), 3600))),
            mail_auto_check_enabled=os.getenv("MAIL_AUTO_CHECK_ENABLED", "false").strip().lower() in {"true", "1", "yes", "on"},
            mail_auto_check_interval_seconds=min(86400, max(30, _integer(os.getenv("MAIL_AUTO_CHECK_INTERVAL_SECONDS", "60"), 60))),
            mail_notification_chat_id=_integer(os.getenv("MAIL_NOTIFICATION_CHAT_ID", "")),
            mail_reply_signature=os.getenv("MAIL_REPLY_SIGNATURE", "С уважением,\nЖанна Викторовна").replace("\\n", "\n"),
            mail_ai_classification_enabled=os.getenv("MAIL_AI_CLASSIFICATION_ENABLED", "true").strip().lower() in {"true", "1", "yes", "on"},
            yandex_mail_enabled=os.getenv("YANDEX_MAIL_ENABLED", "false").strip().lower() in {"true", "1", "yes", "on"},
            yandex_imap_host=os.getenv("YANDEX_IMAP_HOST", "imap.yandex.com"),
            yandex_imap_port=mail_port,
            yandex_imap_username=os.getenv("YANDEX_IMAP_USERNAME"),
            yandex_imap_app_password=os.getenv("YANDEX_IMAP_APP_PASSWORD"),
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
