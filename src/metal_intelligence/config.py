"""تنظیمات متمرکز برنامه و بارگذاری امن متغیرهای محیطی."""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """تنظیمات زمان اجرا؛ مقادیر حساس با SecretStr محافظت می‌شوند."""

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


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """تنظیمات را یک‌بار بارگذاری می‌کند؛ برای تست cache را پاک کنید."""
    return Settings()
