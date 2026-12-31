"""Application configuration loaded and validated via pydantic-settings."""

from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings read from environment variables and optional .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Environment
    app_env: str = "development"

    # Meta Webhook & Cloud API
    verify_token: str = ""
    meta_app_secret: str = ""
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    owner_whatsapp_number: str = ""
    graph_api_version: str = "v26.0"

    # Development-only signature bypass (blocked in production)
    dev_skip_signature: bool = False

    # Google Gemini API
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"

    # Admin API protection
    admin_api_key: str = ""

    # Local storage / configuration paths
    database_path: str = "shubhai.db"
    venue_config_path: str = "venue_config.json"

    # Safety & reliability limits
    max_message_length: int = 1000
    rate_limit_max_messages: int = 15
    rate_limit_window_seconds: int = 60
    http_timeout_seconds: float = 15.0
    gemini_timeout_seconds: float = 20.0

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() == "production"

    @property
    def is_development(self) -> bool:
        return self.app_env.strip().lower() == "development"

    @model_validator(mode="after")
    def validate_production_secrets(self) -> "Settings":
        """Fail fast on missing required secrets or unsafe flags in production."""
        if not self.is_production:
            return self

        if self.dev_skip_signature:
            raise ValueError(
                "DEV_SKIP_SIGNATURE=true is strictly forbidden when APP_ENV=production."
            )

        required_fields = {
            "VERIFY_TOKEN": self.verify_token,
            "META_APP_SECRET": self.meta_app_secret,
            "WHATSAPP_ACCESS_TOKEN": self.whatsapp_access_token,
            "WHATSAPP_PHONE_NUMBER_ID": self.whatsapp_phone_number_id,
            "OWNER_WHATSAPP_NUMBER": self.owner_whatsapp_number,
            "GEMINI_API_KEY": self.gemini_api_key,
            "ADMIN_API_KEY": self.admin_api_key,
        }
        missing = [name for name, value in required_fields.items() if not value.strip()]
        if missing:
            raise ValueError(
                f"Missing required environment variables in production: {', '.join(missing)}"
            )

        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
