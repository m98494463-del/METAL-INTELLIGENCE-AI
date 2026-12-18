"""تنظیمات متمرکز برنامه و بارگذاری امن متغیرهای محیطی."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import SecretStr, field_validator, model_validator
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

    wordpress_base_url: str | None = None
    wordpress_username: str | None = None
    wordpress_application_password: SecretStr | None = None
    wordpress_timeout_seconds: float = 15.0

    @field_validator("wordpress_base_url")
    @classmethod
    def validate_wordpress_base_url(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        try:
            parts = urlsplit(value.strip())
            hostname = parts.hostname
            _ = parts.port
        except ValueError as exc:
            raise ValueError("wordpress_base_url is invalid") from exc
        if (
            parts.scheme.lower() != "https"
            or not parts.netloc
            or not hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise ValueError("wordpress_base_url must be HTTPS without credentials or query")
        return urlunsplit(("https", parts.netloc, parts.path.rstrip("/"), "", ""))

    @model_validator(mode="after")
    def validate_wordpress_configuration(self) -> Settings:
        configured = (
            self.wordpress_base_url is not None,
            self.wordpress_username is not None,
            self.wordpress_application_password is not None,
        )
        if any(configured) and not all(configured):
            raise ValueError(
                "wordpress_base_url, wordpress_username and wordpress_application_password "
                "must be configured together"
            )
        if self.wordpress_username is not None and (
            not self.wordpress_username
            or ":" in self.wordpress_username
            or any(ord(char) < 32 for char in self.wordpress_username)
        ):
            raise ValueError("wordpress_username is invalid")
        if (
            self.wordpress_application_password is not None
            and not self.wordpress_application_password.get_secret_value()
        ):
            raise ValueError("wordpress_application_password cannot be empty")
        if not 0 < self.wordpress_timeout_seconds <= 120:
            raise ValueError("wordpress_timeout_seconds must be between 0 and 120")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """تنظیمات را یک‌بار بارگذاری می‌کند؛ برای تست cache را پاک کنید."""
    return Settings()
