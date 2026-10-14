"""Web-only environment configuration. No bot Settings or .env scanning."""

import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class WebSettings:
    enabled: bool = False
    bot_token: str = field(default="", repr=False)
    allowed_user_ids: frozenset[str] = frozenset()
    data_dir: Path = Path("data")
    auth_max_age_seconds: int = 3600

    @classmethod
    def from_env(cls):
        try:
            max_age = int(os.getenv("MINI_APP_AUTH_MAX_AGE_SECONDS", "3600"))
        except ValueError:
            max_age = 3600
        return cls(
            enabled=os.getenv("MINI_APP_ENABLED", "false").lower().strip() in {"true", "1", "yes", "on"},
            bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            allowed_user_ids=frozenset(value.strip() for value in os.getenv("ALLOWED_TELEGRAM_USER_IDS", "").split(",") if value.strip()),
            data_dir=Path(os.getenv("DATA_DIR", "data")),
            auth_max_age_seconds=max(1, min(max_age, 86400)),
        )
