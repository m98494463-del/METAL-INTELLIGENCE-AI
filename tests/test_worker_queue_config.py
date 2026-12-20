"""آزمون حدود تنظیمات صف پایدار."""

import pytest
from pydantic import SecretStr, ValidationError

from metal_intelligence.config import Settings


def _settings(**values):
    return Settings(
        _env_file=None,
        database_url=SecretStr("postgresql+psycopg://u:p@localhost/db"),
        **values,
    )


def test_worker_queue_defaults_are_bounded():
    settings = _settings()
    assert settings.worker_poll_interval_minutes == 15
    assert settings.worker_max_attempts == 3
    assert settings.worker_job_lease_seconds == 1800
    assert settings.worker_job_timeout_seconds == 300
    assert settings.worker_retry_base_seconds == 30
    assert settings.worker_retry_max_seconds == 3600


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("worker_poll_interval_minutes", 0),
        ("worker_poll_interval_minutes", 1441),
        ("worker_max_attempts", 0),
        ("worker_max_attempts", 21),
        ("worker_job_lease_seconds", 0),
        ("worker_job_timeout_seconds", 86401),
        ("worker_retry_base_seconds", 0),
        ("worker_retry_max_seconds", 0),
    ],
)
def test_worker_queue_rejects_out_of_range_values(field, value):
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: value})


def test_worker_queue_retry_max_cannot_be_below_base():
    with pytest.raises(ValidationError, match="worker_retry_max_seconds"):
        _settings(worker_retry_base_seconds=60, worker_retry_max_seconds=30)
