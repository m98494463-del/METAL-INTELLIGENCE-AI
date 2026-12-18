"""آزمون تنظیمات و جلوگیری از افشای DSN و WordPress Application Password."""

import pytest
from pydantic import SecretStr, ValidationError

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


def test_wordpress_settings_are_optional_but_must_be_complete_and_https():
    database_url = SecretStr("postgresql+psycopg://u:p@localhost/db")
    configured = Settings(
        _env_file=None,
        database_url=database_url,
        wordpress_base_url="https://cms.example.test/site/",
        wordpress_username="api-user",
        wordpress_application_password=SecretStr("abcd efgh"),
    )
    assert configured.wordpress_base_url == "https://cms.example.test/site"
    assert "abcd efgh" not in repr(configured)

    with pytest.raises(ValidationError, match="configured together"):
        Settings(
            _env_file=None,
            database_url=database_url,
            wordpress_base_url="https://cms.example.test",
        )

    with pytest.raises(ValidationError, match="must be HTTPS"):
        Settings(
            _env_file=None,
            database_url=database_url,
            wordpress_base_url="http://cms.example.test",
            wordpress_username="api-user",
            wordpress_application_password=SecretStr("abcd efgh"),
        )
