"""آزمون سلامت دیتابیس و مدیریت امن خطاهای CLI."""

import sys
from types import SimpleNamespace

from metal_intelligence import cli


class FakeResult:
    def __init__(self, value):
        self.value = value

    def scalar_one(self):
        return self.value


class FakeConnection:
    def __init__(self, encoding):
        self.encoding = encoding

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def execute(self, statement):
        if "server_encoding" in str(statement):
            return FakeResult(self.encoding)
        return FakeResult(1)


class FakeEngine:
    def __init__(self, encoding="UTF8"):
        self.encoding = encoding
        self.disposed = False

    def connect(self):
        return FakeConnection(self.encoding)

    def dispose(self):
        self.disposed = True


def test_db_check_rejects_sql_ascii_without_unicode_output(monkeypatch, capsys):
    engine = FakeEngine("SQL_ASCII")
    monkeypatch.setattr(cli, "create_database_engine", lambda: engine)
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "db-check"])

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 1
    assert "server_encoding must be UTF8" in captured.err
    assert captured.out == ""
    assert engine.disposed is True


def test_db_check_reports_utf8_success(monkeypatch, capsys):
    engine = FakeEngine("UTF8")
    monkeypatch.setattr(cli, "create_database_engine", lambda: engine)
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "db-check"])

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 0
    assert captured.out == "Database connection: OK (UTF8)\n"
    assert captured.err == ""
    assert engine.disposed is True


def test_db_check_converts_unexpected_error_to_stable_message(monkeypatch, capsys):
    class BrokenEngine:
        def connect(self):
            raise TypeError("driver encoding failure")

        def dispose(self):
            pass

    monkeypatch.setattr(cli, "create_database_engine", BrokenEngine)
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "db-check"])

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 1
    assert captured.err == "Database check failed (TypeError).\n"
    assert "Traceback" not in captured.err


def test_worker_command_runs_one_cycle_and_disposes_engine(monkeypatch, capsys):
    engine = FakeEngine()
    factory = object()
    monkeypatch.setattr(cli, "create_database_engine", lambda: engine)
    monkeypatch.setattr(cli, "create_session_factory", lambda actual_engine: factory)

    settings = SimpleNamespace(
        worker_poll_interval_minutes=15,
        worker_max_attempts=3,
        worker_job_lease_seconds=1800,
        worker_job_timeout_seconds=300,
        worker_retry_base_seconds=30,
        worker_retry_max_seconds=3600,
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    def fake_cycle(actual_factory, **kwargs):
        assert actual_factory is factory
        assert kwargs == {
            "poll_interval_minutes": 15,
            "max_attempts": 3,
            "lease_seconds": 1800,
            "job_timeout_seconds": 300,
            "retry_base_seconds": 30,
            "retry_max_seconds": 3600,
        }
        return SimpleNamespace(enqueued=3, succeeded=2, retried=1, failed=0)

    monkeypatch.setattr(
        "metal_intelligence.worker.run_worker_cycle",
        fake_cycle,
    )
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "worker"])

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 0
    assert captured.out == ("Worker cycle: enqueued=3 succeeded=2 retried=1 failed=0\n")
    assert captured.err == ""
    assert engine.disposed is True


def test_worker_command_returns_failure_for_exhausted_jobs(monkeypatch, capsys):
    engine = FakeEngine()
    monkeypatch.setattr(cli, "create_database_engine", lambda: engine)
    monkeypatch.setattr(cli, "create_session_factory", lambda actual_engine: object())
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: SimpleNamespace(
            worker_poll_interval_minutes=15,
            worker_max_attempts=3,
            worker_job_lease_seconds=1800,
            worker_job_timeout_seconds=300,
            worker_retry_base_seconds=30,
            worker_retry_max_seconds=3600,
        ),
    )
    monkeypatch.setattr(
        "metal_intelligence.worker.run_worker_cycle",
        lambda factory, **kwargs: SimpleNamespace(
            enqueued=1,
            succeeded=0,
            retried=0,
            failed=1,
        ),
    )
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "worker"])

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 1
    assert captured.out == ("Worker cycle: enqueued=1 succeeded=0 retried=0 failed=1\n")
    assert captured.err == ""
    assert engine.disposed is True
