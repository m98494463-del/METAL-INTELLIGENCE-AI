"""آزمون CLI صف پایدار و جلوگیری از افشای جزئیات حساس."""

import sys
from types import SimpleNamespace

from metal_intelligence import cli


class FakeEngine:
    def __init__(self):
        self.disposed = False

    def dispose(self):
        self.disposed = True


def _settings():
    return SimpleNamespace(
        worker_poll_interval_minutes=15,
        worker_max_attempts=3,
        worker_job_lease_seconds=1800,
        worker_job_timeout_seconds=300,
        worker_retry_base_seconds=30,
        worker_retry_max_seconds=3600,
    )


def test_worker_command_passes_limits_and_reports_cycle_counts(monkeypatch, capsys):
    import metal_intelligence.worker_queue as queue

    engine = FakeEngine()
    factory = object()
    monkeypatch.setattr(cli, "get_settings", _settings)
    monkeypatch.setattr(cli, "create_database_engine", lambda settings: engine)
    monkeypatch.setattr(cli, "create_session_factory", lambda actual_engine: factory)

    def fake_cycle(actual_factory, **kwargs):
        assert actual_factory is factory
        assert kwargs == {
            "poll_interval_minutes": 15,
            "max_attempts": 3,
            "lease_seconds": 1800,
            "job_timeout_seconds": 300,
            "retry_base_seconds": 30,
            "retry_max_seconds": 3600,
            "max_jobs": 7,
        }
        return SimpleNamespace(
            enqueued=4,
            succeeded=3,
            retried=1,
            failed=0,
            lease_lost=0,
        )

    monkeypatch.setattr(queue, "run_worker_cycle", fake_cycle)
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "worker", "--max-jobs", "7"])

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 0
    assert captured.out == (
        "Worker cycle: enqueued=4 succeeded=3 retried=1 failed=0 lease_lost=0\n"
    )
    assert captured.err == ""
    assert engine.disposed is True


def test_worker_command_returns_nonzero_when_jobs_fail(monkeypatch, capsys):
    import metal_intelligence.worker_queue as queue

    engine = FakeEngine()
    monkeypatch.setattr(cli, "get_settings", _settings)
    monkeypatch.setattr(cli, "create_database_engine", lambda settings: engine)
    monkeypatch.setattr(cli, "create_session_factory", lambda actual_engine: object())
    monkeypatch.setattr(
        queue,
        "run_worker_cycle",
        lambda factory, **kwargs: SimpleNamespace(
            enqueued=1,
            succeeded=0,
            retried=0,
            failed=1,
            lease_lost=0,
        ),
    )
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "worker"])

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 1
    assert "failed=1" in captured.out
    assert captured.err == ""
    assert engine.disposed is True


def test_worker_command_suppresses_database_url_and_exception_text(monkeypatch, capsys):
    engine = FakeEngine()
    monkeypatch.setattr(cli, "get_settings", _settings)
    monkeypatch.setattr(cli, "create_database_engine", lambda settings: engine)
    monkeypatch.setattr(
        cli,
        "create_session_factory",
        lambda actual_engine: (_ for _ in ()).throw(
            RuntimeError("postgresql://user:secret@db.example/private?token=do-not-log")
        ),
    )
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "worker"])

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 1
    assert captured.out == ""
    assert "RuntimeError" in captured.err
    assert "secret" not in captured.err
    assert "token=" not in captured.err
    assert "db.example" not in captured.err
    assert engine.disposed is True
