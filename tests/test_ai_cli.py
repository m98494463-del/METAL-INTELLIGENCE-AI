import sys
from types import SimpleNamespace
from uuid import uuid4

from metal_intelligence import cli


class _FakeEngine:
    def __init__(self):
        self.disposed = False

    def dispose(self):
        self.disposed = True


def _settings():
    return SimpleNamespace(ai_provider="mock", ai_model="mock-v1")


def _mock_engine(monkeypatch):
    engine = _FakeEngine()
    monkeypatch.setattr(cli, "get_settings", _settings)
    monkeypatch.setattr(cli, "create_database_engine", lambda settings: engine)
    monkeypatch.setattr(cli, "create_session_factory", lambda actual_engine: object())
    return engine


def test_ai_single_article_command_uses_mock_and_prints_only_ids(monkeypatch, capsys):
    import metal_intelligence.services.ai_analysis as service

    engine = _mock_engine(monkeypatch)
    article_id = uuid4()

    def fake_analyze(factory, actual_id, provider, *, budget_policy=None, run_id=None):
        assert actual_id == article_id
        assert provider.name == "mock"
        return SimpleNamespace(
            article_id=actual_id,
            provider=provider.name,
            model=provider.model,
        )

    monkeypatch.setattr(service, "analyze_article", fake_analyze)
    monkeypatch.setattr(
        sys,
        "argv",
        ["metal-intelligence", "ai-analyze", "--article-id", str(article_id)],
    )

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 0
    assert str(article_id) in captured.out
    assert "provider=mock model=mock-v1" in captured.out
    assert captured.err == ""
    assert engine.disposed is True


def test_ai_batch_command_reports_failure_count(monkeypatch, capsys):
    import metal_intelligence.services.ai_analysis as service

    engine = _mock_engine(monkeypatch)

    def fake_batch(factory, provider, *, limit, budget_policy=None, run_id=None):
        assert limit == 5
        return SimpleNamespace(analyzed=2, failed=1, errors=("RuntimeError",))

    monkeypatch.setattr(service, "analyze_articles", fake_batch)
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "ai-analyze", "--limit", "5"])

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 1
    assert "analyzed=2 failed=1" in captured.out
    assert captured.err == ""
    assert engine.disposed is True


def test_ai_command_does_not_print_raw_exception_or_credentials(monkeypatch, capsys):
    engine = _FakeEngine()
    monkeypatch.setattr(cli, "get_settings", _settings)
    monkeypatch.setattr(cli, "create_database_engine", lambda settings: engine)
    monkeypatch.setattr(
        cli,
        "create_session_factory",
        lambda actual_engine: (_ for _ in ()).throw(
            RuntimeError("secret-provider-payload?token=do-not-print")
        ),
    )
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", "ai-analyze"])

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 1
    assert captured.out == ""
    assert "RuntimeError" in captured.err
    assert "secret-provider-payload" not in captured.err
    assert "token=" not in captured.err
    assert engine.disposed is True
