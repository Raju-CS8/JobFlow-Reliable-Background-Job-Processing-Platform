"""Application settings, loaded from environment variables (and an optional .env file).

Nothing secret or environment-specific is hardcoded here: the database URL is required
and has no default, so a misconfigured deployment fails loudly at startup instead of
silently talking to ``localhost`` with a guessable password.
"""

from functools import lru_cache

from pydantic import AliasChoices, Field, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigurationError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="JOBFLOW_",
        env_file=".env",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Database -----------------------------------------------------------------
    database_url: str = Field(
        validation_alias=AliasChoices("JOBFLOW_DATABASE_URL", "DATABASE_URL"),
    )
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_pool_timeout_seconds: float = Field(default=30.0, gt=0)

    # --- Worker / queue semantics ---------------------------------------------------
    lease_seconds: float = Field(default=60.0, gt=0)
    heartbeat_interval_seconds: float | None = Field(default=None, gt=0)
    job_timeout_seconds: float = Field(default=900.0, gt=0)
    poll_interval_seconds: float = Field(default=1.0, gt=0)
    reaper_interval_seconds: float = Field(default=15.0, gt=0)
    retry_base_seconds: float = Field(default=1.0, gt=0)
    retry_max_seconds: float = Field(default=300.0, gt=0)
    default_max_attempts: int = Field(default=3, ge=1, le=100)

    # --- API ----------------------------------------------------------------------
    max_payload_bytes: int = Field(default=1_048_576, ge=1)
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    # --- Logging ------------------------------------------------------------------
    log_level: str = "INFO"
    log_json: bool = False

    @property
    def effective_heartbeat_interval(self) -> float:
        """How often a running job renews its lease (default: a third of the lease)."""
        return self.heartbeat_interval_seconds or self.lease_seconds / 3

    @model_validator(mode="after")
    def _check_relationships(self) -> "Settings":
        if self.effective_heartbeat_interval >= self.lease_seconds:
            raise ValueError("heartbeat interval must be smaller than the lease duration")
        if self.retry_max_seconds < self.retry_base_seconds:
            raise ValueError("retry_max_seconds must be >= retry_base_seconds")
        return self


@lru_cache
def get_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        raise ConfigurationError(
            "Invalid JobFlow configuration. Set JOBFLOW_DATABASE_URL "
            "(see .env.example).\n" + str(exc)
        ) from exc


def reset_settings_cache() -> None:
    """Forget cached settings (used by tests after changing environment variables)."""
    get_settings.cache_clear()
