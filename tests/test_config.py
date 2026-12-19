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


def test_wordpress_http_loopback_only_with_explicit_flag():
    from pydantic import SecretStr

    # با flag، http فقط برای loopback پذیرفته و scheme حفظ می‌شود.
    configured = Settings(
        database_url=SecretStr("postgresql+psycopg://user:pass@localhost/db"),
        wordpress_allow_insecure_loopback=True,
        wordpress_base_url="http://127.0.0.1:8090",
        wordpress_username="api-user",
        wordpress_application_password=SecretStr("abcd efgh"),
    )
    assert configured.wordpress_base_url == "http://127.0.0.1:8090"

    # بدون flag، همان آدرس رد می‌شود.
    with pytest.raises(ValidationError):
        Settings(
            database_url=SecretStr("postgresql+psycopg://user:pass@localhost/db"),
            wordpress_base_url="http://127.0.0.1:8090",
            wordpress_username="api-user",
            wordpress_application_password=SecretStr("abcd efgh"),
        )

    # با flag ولی مقصد غیر-loopback، باز هم رد می‌شود.
    with pytest.raises(ValidationError):
        Settings(
            database_url=SecretStr("postgresql+psycopg://user:pass@localhost/db"),
            wordpress_allow_insecure_loopback=True,
            wordpress_base_url="http://cms.example.test",
            wordpress_username="api-user",
            wordpress_application_password=SecretStr("abcd efgh"),
        )


def test_wordpress_insecure_loopback_rejects_dns_names_even_with_flag():
    from pydantic import SecretStr

    with pytest.raises(ValidationError):
        Settings(
            database_url=SecretStr("postgresql+psycopg://user:pass@localhost/db"),
            wordpress_allow_insecure_loopback=True,
            wordpress_base_url="http://localhost:8090",
            wordpress_username="api-user",
            wordpress_application_password=SecretStr("abcd efgh"),
        )


def test_wordpress_insecure_loopback_forbidden_in_production():
    from pydantic import SecretStr

    with pytest.raises(ValidationError, match="cannot be enabled in production"):
        Settings(
            environment="production",
            database_url=SecretStr("postgresql+psycopg://user:pass@localhost/db"),
            wordpress_allow_insecure_loopback=True,
            wordpress_base_url="http://127.0.0.1:8090",
            wordpress_username="api-user",
            wordpress_application_password=SecretStr("abcd efgh"),
        )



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
        ("worker_retry_max_seconds", 86401),
    ],
)
def test_worker_settings_reject_out_of_range_values(field, value):
    values = {
        "database_url": SecretStr("postgresql+psycopg://user:pass@localhost/db"),
        field: value,
    }
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)


def test_worker_retry_max_must_not_be_less_than_retry_base():
    with pytest.raises(ValidationError, match="worker_retry_max_seconds"):
        Settings(
            _env_file=None,
            database_url=SecretStr("postgresql+psycopg://user:pass@localhost/db"),
            worker_retry_base_seconds=60,
            worker_retry_max_seconds=30,
        )


def test_worker_settings_have_bounded_operational_defaults():
    settings = Settings(
        _env_file=None,
        database_url=SecretStr("postgresql+psycopg://user:pass@localhost/db"),
    )
    assert settings.worker_poll_interval_minutes == 15
    assert settings.worker_max_attempts == 3
    assert settings.worker_job_lease_seconds == 1800
    assert settings.worker_job_timeout_seconds == 300
    assert settings.worker_retry_base_seconds == 30
    assert settings.worker_retry_max_seconds == 3600
