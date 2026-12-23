"""Shared test configuration."""

import pytest

from metal_intelligence.config import Settings, get_settings


@pytest.fixture(autouse=True)
def _non_production_environment_by_default(monkeypatch):
    """Settings default to ``production`` (fail closed), so tests opt out explicitly.

    Tests that exercise production behaviour override this with their own
    ``monkeypatch.setenv``/``delenv`` and clear the settings cache.
    """
    # A developer's local .env must not change the meaning of these tests.
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("METAL_AI_ENVIRONMENT", "test")
    monkeypatch.setenv("METAL_AI_DATABASE_URL", "sqlite+pysqlite:///:memory:")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
