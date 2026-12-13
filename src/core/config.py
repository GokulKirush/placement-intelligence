"""Application configuration loaded from environment variables."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict


class _NonEmptyDotEnvSource(PydanticBaseSettingsSource):
    """Wraps DotEnvSettingsSource so non-empty .env entries override stale OS env vars,
    while blank .env entries fall back to OS environment variables or defaults."""

    def __init__(
        self, settings_cls: type[BaseSettings], inner: PydanticBaseSettingsSource
    ) -> None:
        super().__init__(settings_cls)
        self._inner = inner

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return self._inner.get_field_value(field, field_name)

    def __call__(self) -> dict[str, Any]:
        raw = self._inner()
        return {k: v for k, v in raw.items() if v not in ("", None)}


class Settings(BaseSettings):
    """Typed application settings loaded from `.env` and environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            _NonEmptyDotEnvSource(settings_cls, dotenv_settings),
            env_settings,
            file_secret_settings,
        )

    app_env: str = Field(default="development")
    app_name: str = Field(default="Placement Intelligence Platform")

    database_url: str = Field(default="sqlite:///data/placement_intelligence.db")
    token_encryption_key: str = Field(default="")

    gemini_api_key: str = Field(default="")
    gemini_model: str = Field(default="gemini-3.5-flash-lite")
    gemini_request_delay_seconds: float = Field(default=1.5, ge=0.0, le=60.0)

    google_client_id: str = Field(default="")
    google_client_secret: str = Field(default="")
    google_redirect_uri: str = Field(default="http://localhost:8501/")

    email_sync_lookback_days: int = Field(default=30, ge=1, le=365)
    email_sync_max_results: int = Field(default=50, ge=1, le=200)
    email_sync_batch_size: int = Field(default=5, ge=1, le=50)

    # Firebase Cloud Messaging (Phase 2)
    firebase_service_account_path: str = Field(default="")
    firebase_api_key: str = Field(default="")
    firebase_auth_domain: str = Field(default="")
    firebase_project_id: str = Field(default="")
    firebase_storage_bucket: str = Field(default="")
    firebase_messaging_sender_id: str = Field(default="")
    firebase_app_id: str = Field(default="")
    firebase_vapid_key: str = Field(default="")
    app_public_url: str = Field(default="http://localhost:8501")
    fcm_push_app_url: str = Field(default="http://localhost:8502")

    # Google Calendar / Timezone (Phase 2 Milestone 2.6)
    default_timezone: str = Field(default="Asia/Kolkata")

    @field_validator("default_timezone")
    @classmethod
    def _validate_iana_timezone(cls, v: str) -> str:
        clean = (v or "").strip()
        if not clean:
            raise ValueError("DEFAULT_TIMEZONE cannot be empty.")
        try:
            ZoneInfo(clean)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid IANA timezone: {clean}") from exc
        return clean

    @property
    def is_gmail_configured(self) -> bool:
        """Return True when Google OAuth client credentials are present."""
        return bool(self.google_client_id.strip() and self.google_client_secret.strip())

    @property
    def is_firebase_admin_configured(self) -> bool:
        """Return True when a Firebase Admin service account JSON path is set."""
        path_str = self.firebase_service_account_path.strip()
        return bool(path_str and Path(path_str).is_file())

    @property
    def is_firebase_web_configured(self) -> bool:
        """Return True when Firebase Web SDK and VAPID keys are configured."""
        return all(
            bool(v.strip())
            for v in (
                self.firebase_api_key,
                self.firebase_project_id,
                self.firebase_messaging_sender_id,
                self.firebase_app_id,
                self.firebase_vapid_key,
            )
        )

    @property
    def is_gemini_configured(self) -> bool:
        """Return True when a Gemini API key is configured."""
        return bool(self.gemini_api_key.strip())

    @property
    def sqlite_db_path(self) -> Path | None:
        """Return the local SQLite file path if using file-backed SQLite."""
        prefix = "sqlite:///"
        if self.database_url.startswith(prefix):
            raw = self.database_url[len(prefix) :]
            if raw and raw != ":memory:":
                return Path(raw)
        return None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings instance."""
    env_override = os.environ.get("PLACEMENT_ENV_FILE")
    if env_override is not None:
        return Settings(_env_file=env_override or None)
    return Settings()
