"""تنظیمات متمرکز برنامه و بارگذاری امن متغیرهای محیطی."""

from __future__ import annotations

import ipaddress
import math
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

    # Fail closed: an unset METAL_AI_ENVIRONMENT must never enable operator-trusted
    # review identities. Local work opts in explicitly with METAL_AI_ENVIRONMENT=development.
    environment: Literal["development", "test", "production"] = "production"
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
    ai_max_input_tokens: int = 12000
    ai_max_requests_per_minute: int = 30
    ai_max_concurrent_requests: int = 4
    ai_per_run_spend_limit_usd: float | None = None
    ai_rolling_spend_limit_usd: float | None = None
    ai_rolling_window_days: int = 30
    ai_input_price_per_million_usd: float | None = None
    ai_output_price_per_million_usd: float | None = None

    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_required_role: str = "reviewer"
    oidc_roles_claim: str = "roles"
    oidc_timeout_seconds: float = 5.0
    oidc_clock_skew_seconds: int = 60
    oidc_jwks_cache_seconds: int = 300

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
        if not 256 <= self.ai_max_input_tokens <= 100000:
            raise ValueError("ai_max_input_tokens must be between 256 and 100000")
        if not 1 <= self.ai_max_requests_per_minute <= 10000:
            raise ValueError("ai_max_requests_per_minute must be between 1 and 10000")
        if not 1 <= self.ai_max_concurrent_requests <= 1000:
            raise ValueError("ai_max_concurrent_requests must be between 1 and 1000")
        if not 1 <= self.ai_rolling_window_days <= 365:
            raise ValueError("ai_rolling_window_days must be between 1 and 365")
        if self.ai_provider == "openai-compatible":
            prices = (self.ai_input_price_per_million_usd, self.ai_output_price_per_million_usd)
            if any(
                price is None or not math.isfinite(price) or not 0 < price <= 1_000_000
                for price in prices
            ):
                raise ValueError(
                    "AI token pricing must be finite and at most 1000000 USD per million"
                )
            if (
                self.ai_per_run_spend_limit_usd is None
                or not math.isfinite(self.ai_per_run_spend_limit_usd)
                or not 0 < self.ai_per_run_spend_limit_usd <= 1_000_000
                or self.ai_rolling_spend_limit_usd is None
                or not math.isfinite(self.ai_rolling_spend_limit_usd)
                or not 0 < self.ai_rolling_spend_limit_usd <= 1_000_000
            ):
                raise ValueError("AI per-run and rolling spend ceilings are required")
        if (self.oidc_issuer is None) != (self.oidc_audience is None):
            raise ValueError("oidc_issuer and oidc_audience must be configured together")
        if self.oidc_issuer is not None:
            try:
                oidc_parts = urlsplit(self.oidc_issuer.strip())
                _ = oidc_parts.port
            except ValueError as exc:
                raise ValueError("oidc_issuer is invalid") from exc
            if (
                oidc_parts.scheme != "https"
                or not oidc_parts.hostname
                or oidc_parts.username is not None
                or oidc_parts.password is not None
                or oidc_parts.query
                or oidc_parts.fragment
            ):
                raise ValueError("oidc_issuer must be HTTPS without credentials or query")
        if not self.oidc_required_role or len(self.oidc_required_role) > 100:
            raise ValueError("oidc_required_role is invalid")
        if not self.oidc_roles_claim or len(self.oidc_roles_claim) > 100:
            raise ValueError("oidc_roles_claim is invalid")
        if not 1 <= self.oidc_timeout_seconds <= 30:
            raise ValueError("oidc_timeout_seconds must be between 1 and 30")
        if not 0 <= self.oidc_clock_skew_seconds <= 300:
            raise ValueError("oidc_clock_skew_seconds must be between 0 and 300")
        if not 30 <= self.oidc_jwks_cache_seconds <= 3600:
            raise ValueError("oidc_jwks_cache_seconds must be between 30 and 3600")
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
