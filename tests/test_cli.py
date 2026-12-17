"""آزمون سلامت دیتابیس و مدیریت امن خطاهای CLI."""

import sys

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
    def __init__(self, encoding):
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
