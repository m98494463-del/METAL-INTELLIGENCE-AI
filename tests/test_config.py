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


def test_openai_compatible_ai_requires_secret_and_https():
    database_url = SecretStr("postgresql+psycopg://user:pass@localhost/db")
    with pytest.raises(ValidationError, match="ai_api_key is required"):
        Settings(
            _env_file=None,
            database_url=database_url,
            ai_provider="openai-compatible",
        )

    configured = Settings(
        _env_file=None,
        database_url=database_url,
        ai_provider="openai-compatible",
        ai_api_key=SecretStr("provider-secret"),
        ai_model="gpt-4.1-mini",
        ai_base_url="https://gateway.example.test/v1/",
        ai_input_price_per_million_usd=0.15,
        ai_output_price_per_million_usd=0.60,
        ai_per_run_spend_limit_usd=2.0,
        ai_rolling_spend_limit_usd=25.0,
    )
    assert configured.ai_base_url == "https://gateway.example.test/v1"
    assert "provider-secret" not in repr(configured)

    with pytest.raises(ValidationError, match="must be HTTPS"):
        Settings(
            _env_file=None,
            database_url=database_url,
            ai_provider="openai-compatible",
            ai_api_key=SecretStr("provider-secret"),
            ai_base_url="http://gateway.example.test/v1",
        )


def test_ai_output_limits_are_bounded():
    with pytest.raises(ValidationError, match="ai_timeout_seconds"):
        Settings(
            _env_file=None,
            database_url=SecretStr("postgresql+psycopg://user:pass@localhost/db"),
            ai_timeout_seconds=121,
        )


def test_external_ai_rejects_non_finite_prices_and_spend_limits():
    database_url = SecretStr("postgresql+psycopg://user:pass@localhost/db")
    required = {
        "ai_provider": "openai-compatible",
        "ai_api_key": SecretStr("provider-secret"),
        "ai_input_price_per_million_usd": 0.15,
        "ai_output_price_per_million_usd": 0.60,
        "ai_per_run_spend_limit_usd": 2.0,
        "ai_rolling_spend_limit_usd": 25.0,
    }
    for field in (
        "ai_input_price_per_million_usd",
        "ai_output_price_per_million_usd",
        "ai_per_run_spend_limit_usd",
        "ai_rolling_spend_limit_usd",
    ):
        invalid = dict(required)
        invalid[field] = float("nan")
        with pytest.raises(ValidationError):
            Settings(_env_file=None, database_url=database_url, **invalid)


def _db_env(monkeypatch):
    monkeypatch.setenv("METAL_AI_DATABASE_URL", "postgresql+psycopg://user:password@localhost/db")
    monkeypatch.delenv("METAL_AI_OIDC_ID_TOKEN", raising=False)


def test_unset_environment_fails_closed_to_production(monkeypatch):
    monkeypatch.delenv("METAL_AI_ENVIRONMENT", raising=False)
    _db_env(monkeypatch)
    get_settings.cache_clear()

    assert get_settings().environment == "production"


def test_unset_environment_rejects_operator_review_identity(monkeypatch):
    from metal_intelligence import cli

    monkeypatch.delenv("METAL_AI_ENVIRONMENT", raising=False)
    _db_env(monkeypatch)
    get_settings.cache_clear()

    with pytest.raises(ValueError, match="verified OIDC ID token"):
        cli._resolve_reviewer_identity("METAL_AI_OIDC_ID_TOKEN", "https://idp.example", "alice")


def test_explicit_development_still_allows_operator_review_identity(monkeypatch):
    from metal_intelligence import cli

    monkeypatch.setenv("METAL_AI_ENVIRONMENT", "development")
    _db_env(monkeypatch)
    get_settings.cache_clear()

    identity, operator_trusted = cli._resolve_reviewer_identity(
        "METAL_AI_OIDC_ID_TOKEN", "https://idp.example", "alice"
    )

    assert operator_trusted is True
    assert identity.verified is False
