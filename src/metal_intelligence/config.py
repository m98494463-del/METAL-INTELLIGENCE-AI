"""تنظیمات متمرکز برنامه و بارگذاری امن متغیرهای محیطی."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """تنظیمات زمان اجرا؛ اسرار با SecretStr و حدود worker با constraint محافظت می‌شوند."""

    model_config = SettingsConfigDict(
        env_prefix="METAL_AI_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    environment: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    database_url: SecretStr

    worker_poll_interval_minutes: int = Field(default=15, ge=1, le=1440)
    worker_max_attempts: int = Field(default=3, ge=1, le=20)
    worker_job_lease_seconds: int = Field(default=1800, ge=1, le=86400)
    worker_job_timeout_seconds: int = Field(default=300, ge=1, le=86400)
    worker_retry_base_seconds: int = Field(default=30, ge=1, le=3600)
    worker_retry_max_seconds: int = Field(default=3600, ge=1, le=86400)

    @model_validator(mode="after")
    def validate_retry_backoff(self) -> "Settings":
        if self.worker_retry_max_seconds < self.worker_retry_base_seconds:
            raise ValueError("worker_retry_max_seconds must be >= worker_retry_base_seconds")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """تنظیمات را یک‌بار بارگذاری می‌کند؛ برای تست cache را پاک کنید."""
    return Settings()
