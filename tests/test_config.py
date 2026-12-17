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
    get_settings.cache_clear()

    try:
        settings = get_settings()
        assert settings.environment == "test"
        assert settings.log_level == "DEBUG"
        assert settings.database_url.get_secret_value().endswith("/test-db")
        assert "test-password" not in repr(settings)
        assert "test-password" not in str(settings.database_url)
    finally:
        get_settings.cache_clear()


def test_settings_require_database_url(monkeypatch):
    monkeypatch.delenv("METAL_AI_DATABASE_URL", raising=False)
    with pytest.raises(ValidationError, match="database_url"):
        Settings(_env_file=None)
