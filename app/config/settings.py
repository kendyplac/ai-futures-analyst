"""Typed application settings.

All values come from environment variables (optionally a local ``.env`` file,
which is git-ignored). Secrets use ``SecretStr`` so they are masked in
``repr()``, logs and any serialized output.
"""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="AFA_",
        extra="ignore",
    )

    app_name: str = "AI Futures Analyst Bot"
    environment: Literal["development", "testing", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Secrets: unused in Stage 1, declared here so the masking pattern is set.
    # Never log or return these values; read them only via get_secret_value().
    database_url: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None

    def safe_summary(self) -> dict[str, str | bool]:
        """Non-sensitive view of the configuration, safe to log."""
        return {
            "app_name": self.app_name,
            "environment": self.environment,
            "log_level": self.log_level,
            "database_configured": self.database_url is not None,
            "telegram_configured": self.telegram_bot_token is not None,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
