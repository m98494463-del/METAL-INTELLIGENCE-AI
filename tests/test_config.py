"""آزمون تنظیمات و جلوگیری از افشای DSN."""

import pytest
from pydantic import ValidationError

from metal_intelligence.config import Settings, get_settings


def test_settings_load_prefixed_environment_variables(monkeypatch):
    monkeypatch.setenv("METAL_AI_ENVIRONMENT", "test")
    monkeypatch.setenv(
        "METAL_AI_DATABASE_URL",
        "postgresql+psycopg://test-user:test-password@localhost/test-db",
    )
    monkeypatch.setenv("METAL_AI_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("METAL_AI_WORKER_POLL_INTERVAL_MINUTES", "5")
    monkeypatch.setenv("METAL_AI_WORKER_MAX_ATTEMPTS", "4")
    get_settings.cache_clear()

    try:
        settings = get_settings()
        assert settings.environment == "test"
        assert settings.log_level == "DEBUG"
        assert settings.database_url.get_secret_value().endswith("/test-db")
        assert settings.worker_poll_interval_minutes == 5
        assert settings.worker_max_attempts == 4
        assert "test-password" not in repr(settings)
        assert "test-password" not in str(settings.database_url)
    finally:
        get_settings.cache_clear()


def test_settings_require_database_url(monkeypatch):
    monkeypatch.delenv("METAL_AI_DATABASE_URL", raising=False)
    with pytest.raises(ValidationError, match="database_url"):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("worker_poll_interval_minutes", 0),
        ("worker_poll_interval_minutes", 1441),
        ("worker_max_attempts", 0),
        ("worker_max_attempts", 21),
        ("worker_job_lease_seconds", 0),
        ("worker_job_timeout_seconds", 0),
        ("worker_retry_base_seconds", 0),
    ],
)
def test_settings_bound_worker_limits(field, value):
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            database_url="postgresql+psycopg://user:pass@localhost/db",
            **{field: value},
        )


def test_settings_reject_retry_cap_below_base_delay():
    with pytest.raises(ValidationError, match="worker_retry_max_seconds"):
        Settings(
            _env_file=None,
            database_url="postgresql+psycopg://user:pass@localhost/db",
            worker_retry_base_seconds=120,
            worker_retry_max_seconds=60,
        )
