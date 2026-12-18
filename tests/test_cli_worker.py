"""آزمون فرمان worker-once با worker شبیه‌سازی‌شده."""

import sys
import uuid

from metal_intelligence import cli
from metal_intelligence.worker import SourceOutcome, WorkerRunSummary


class FakeEngine:
    def dispose(self):
        pass


def test_worker_once_reports_summary(monkeypatch, capsys):
    summary = WorkerRunSummary(
        processed=1,
        extracted=1,
        failed=0,
        skipped=2,
        outcomes=(),
    )
    captured_kwargs = {}

    def fake_run_once(session_factory, *, limit=None):
        captured_kwargs["limit"] = limit
        return summary

    monkeypatch.setattr(cli, "create_database_engine", lambda: FakeEngine())
    monkeypatch.setattr(cli, "create_session_factory", lambda engine: engine)
    monkeypatch.setattr(cli, "run_once", fake_run_once)
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "worker-once", "--limit", "5"])

    result = cli.main()

    assert result == 0
    assert captured_kwargs["limit"] == 5
    assert "1 extracted, 2 skipped, 0 failed" in capsys.readouterr().out


def test_worker_once_reports_failures_on_stderr(monkeypatch, capsys):

    summary = WorkerRunSummary(
        processed=2,
        extracted=1,
        failed=1,
        skipped=0,
        outcomes=(
            SourceOutcome(
                source_id=uuid.uuid4(),
                source_url="https://example.com/broken",
                ok=False,
                error="FetchError",
            ),
        ),
    )

    monkeypatch.setattr(cli, "create_database_engine", lambda: FakeEngine())
    monkeypatch.setattr(cli, "create_session_factory", lambda engine: engine)
    monkeypatch.setattr(cli, "run_once", lambda session_factory, *, limit=None: summary)
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "worker-once"])

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 0
    assert "1 extracted, 0 skipped, 1 failed" in captured.out
    assert "FAILED https://example.com/broken (FetchError)" in captured.err


def test_worker_once_converts_engine_error_to_stable_message(monkeypatch, capsys):
    class BrokenEngine:
        def dispose(self):
            pass

    def broken_create_engine():
        raise RuntimeError("no database")

    monkeypatch.setattr(cli, "create_database_engine", broken_create_engine)
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "worker-once"])

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 1
    assert captured.err == "Worker run failed (RuntimeError).\n"
