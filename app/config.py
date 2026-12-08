from __future__ import annotations

from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    bot_token: str = ""
    # Локальный сервер Bot API; подойдёт либо TELEGRAM_API_URL, либо TELEGRAM_API_SERVER.
    telegram_api_server: str | None = Field(
        default=None, validation_alias=AliasChoices("telegram_api_url", "telegram_api_server")
    )
    max_upload_mb: int | None = None

    database_url: str = "postgresql+asyncpg://ytbot:ytbot@postgres:5432/ytbot"
    redis_url: str = "redis://redis:6379/0"

    max_active_jobs_per_user: int = 2
    max_duration_seconds: int = 3 * 3600
    work_dir: str = "/tmp/ytbot"
    queue_name: str = "ytbot"
    admin_token: str = ""

    @property
    def upload_limit_bytes(self) -> int:
        """Наибольший файл, который бот может загрузить (с запасом около 2%)."""
        mb = self.max_upload_mb or (2000 if self.telegram_api_server else 50)
        return int(mb * 1024 * 1024 * 0.98)


@lru_cache
def get_settings() -> Settings:
    return Settings()
