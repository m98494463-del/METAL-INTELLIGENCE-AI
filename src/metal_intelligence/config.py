"""تنظیمات متمرکز برنامه و بارگذاری امن متغیرهای محیطی."""

from __future__ import annotations

import ipaddress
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

    # فقط برای آزمون پذیرش محلی: اجازهٔ http:// برای میزبان‌های loopback.
    # هرگز در محیط تولید روشن نشود؛ مقصد تولید همیشه https غیر-loopback است.
    wordpress_allow_insecure_loopback: bool = False
    wordpress_base_url: str | None = None
    wordpress_username: str | None = None
    wordpress_application_password: SecretStr | None = None
    wordpress_timeout_seconds: float = 15.0

    worker_poll_interval_minutes: int = 15
    worker_max_attempts: int = 3
    worker_job_lease_seconds: int = 1800
    worker_job_timeout_seconds: int = 300
    worker_retry_base_seconds: int = 30
    worker_retry_max_seconds: int = 3600

    ai_provider: Literal["mock", "openai-compatible"] = "mock"
    ai_model: str = "mock-v1"
    ai_api_key: SecretStr | None = None
    ai_base_url: str = "https://api.openai.com/v1"
    ai_timeout_seconds: float = 45.0
    ai_max_output_tokens: int = 4096

    @field_validator("ai_model")
    @classmethod
    def validate_ai_model(cls, value: str) -> str:
        if not value or len(value) > 100 or any(ord(char) < 32 for char in value):
            raise ValueError("ai_model must be a non-empty safe identifier")
        return value

    @field_validator("ai_base_url")
    @classmethod
    def validate_ai_base_url(cls, value: str) -> str:
        try:
            parts = urlsplit(value.strip())
            _ = parts.port
        except ValueError as exc:
            raise ValueError("ai_base_url is invalid") from exc
        if (
            parts.scheme != "https"
            or not parts.netloc
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise ValueError("ai_base_url must be HTTPS without credentials or query")
        return urlunsplit(("https", parts.netloc, parts.path.rstrip("/"), "", ""))

    @model_validator(mode="after")
    def validate_ai_configuration(self) -> Settings:
        if self.ai_provider == "openai-compatible" and (
            self.ai_api_key is None or not self.ai_api_key.get_secret_value()
        ):
            raise ValueError("ai_api_key is required for openai-compatible provider")
        if not 1 <= self.ai_timeout_seconds <= 120:
            raise ValueError("ai_timeout_seconds must be between 1 and 120")
        if not 64 <= self.ai_max_output_tokens <= 16384:
            raise ValueError("ai_max_output_tokens must be between 64 and 16384")
        return self

    @field_validator("wordpress_base_url")
    @classmethod
    def validate_wordpress_base_url(cls, value: str | None, info) -> str | None:  # noqa: ANN001
        if value is None or value == "":
            return None
        try:
            parts = urlsplit(value.strip())
            hostname = parts.hostname
            _ = parts.port
        except ValueError as exc:
            raise ValueError("wordpress_base_url is invalid") from exc
        scheme = parts.scheme.lower()
        try:
            loopback = (
                bool(hostname)
                and "%" not in hostname
                and ipaddress.ip_address(hostname).is_loopback
            )
        except ValueError:
            loopback = False
        # استثنای صریح و محدود: http فقط برای loopback و فقط با flag آزمون محلی.
        if (
            scheme == "http"
            and bool(info.data.get("wordpress_allow_insecure_loopback"))
            and loopback
        ):
            if (
                not parts.netloc
                or parts.username is not None
                or parts.password is not None
                or parts.query
                or parts.fragment
            ):
                raise ValueError("wordpress_base_url must not contain credentials or query")
            return urlunsplit(("http", parts.netloc, parts.path.rstrip("/"), "", ""))
        if (
            scheme != "https"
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
        if self.environment == "production" and self.wordpress_allow_insecure_loopback:
            raise ValueError("wordpress_allow_insecure_loopback cannot be enabled in production")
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
        bounded_worker_values = (
            ("worker_poll_interval_minutes", self.worker_poll_interval_minutes, 1, 1440),
            ("worker_max_attempts", self.worker_max_attempts, 1, 20),
            ("worker_job_lease_seconds", self.worker_job_lease_seconds, 1, 86400),
            ("worker_job_timeout_seconds", self.worker_job_timeout_seconds, 1, 86400),
            ("worker_retry_base_seconds", self.worker_retry_base_seconds, 1, 86400),
            ("worker_retry_max_seconds", self.worker_retry_max_seconds, 1, 86400),
        )
        for field_name, value, minimum, maximum in bounded_worker_values:
            if isinstance(value, bool) or not minimum <= value <= maximum:
                raise ValueError(f"{field_name} must be between {minimum} and {maximum}")
        if self.worker_retry_max_seconds < self.worker_retry_base_seconds:
            raise ValueError("worker_retry_max_seconds must be >= worker_retry_base_seconds")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """تنظیمات را یک‌بار بارگذاری می‌کند؛ برای تست cache را پاک کنید."""
    return Settings()
