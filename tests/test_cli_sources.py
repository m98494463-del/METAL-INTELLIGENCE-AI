"""آزمون فرمان source-add: ثبت منبع صفحه/feed و مدیریت خطاهای ورودی.

از SQLite فایل‌محور در tmp_path استفاده می‌شود چون _cmd_source_add در
پایان هر اجرا engine.dispose() می‌زند؛ دیتابیس in-memory با dispose از
بین می‌رود. هر فراخوانی CLI یک engine تازه به همان فایل می‌سازد —
همان قرارداد create_database_engine در تولید.
"""

import sys

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from metal_intelligence import cli
from metal_intelligence.db.base import Base
from metal_intelligence.models import Source


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "cli-sources.db"


@pytest.fixture
def cli_env(monkeypatch, db_path):
    def fake_create_database_engine():
        return create_engine(f"sqlite+pysqlite:///{db_path.as_posix()}")

    monkeypatch.setattr(cli, "create_database_engine", fake_create_database_engine)
    engine = fake_create_database_engine()
    Base.metadata.create_all(engine)
    engine.dispose()
    return db_path


def _run_cli(monkeypatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["metal-intelligence", *args])
    return cli.main()


def _sources(db_path):
    engine = create_engine(f"sqlite+pysqlite:///{db_path.as_posix()}")
    try:
        with sessionmaker(bind=engine)() as session:
            return session.scalars(select(Source)).all()
    finally:
        engine.dispose()


def test_source_add_registers_page_source_by_default(monkeypatch, cli_env, capsys):
    result = _run_cli(
        monkeypatch,
        "source-add",
        "--name",
        "Copper News",
        "--url",
        "https://news.example/copper-article",
    )

    assert result == 0
    sources = _sources(cli_env)
    assert len(sources) == 1
    assert sources[0].kind == "page"
    assert sources[0].enabled is True
    assert sources[0].url == "https://news.example/copper-article"
    assert "kind=page" in capsys.readouterr().out


def test_source_add_registers_feed_source(monkeypatch, cli_env, capsys):
    result = _run_cli(
        monkeypatch,
        "source-add",
        "--name",
        "Minerals feed",
        "--url",
        "https://news.example/feed.xml",
        "--kind",
        "feed",
    )

    assert result == 0
    sources = _sources(cli_env)
    assert len(sources) == 1
    assert sources[0].kind == "feed"
    assert "kind=feed" in capsys.readouterr().out


def test_source_add_disabled_flag(monkeypatch, cli_env):
    result = _run_cli(
        monkeypatch,
        "source-add",
        "--name",
        "Later",
        "--url",
        "https://news.example/later",
        "--disabled",
    )

    assert result == 0
    sources = _sources(cli_env)
    assert sources[0].enabled is False


def test_source_add_rejects_duplicate_url_after_normalization(monkeypatch, cli_env, capsys):
    first = _run_cli(
        monkeypatch,
        "source-add",
        "--name",
        "First",
        "--url",
        "https://news.example/feed.xml",
        "--kind",
        "feed",
    )
    assert first == 0
    capsys.readouterr()

    # دقیقاً همان URL: تکراری است.
    result = _run_cli(
        monkeypatch,
        "source-add",
        "--name",
        "Second",
        "--url",
        "https://news.example/feed.xml",
    )
    assert result == 1
    captured = capsys.readouterr()
    assert "already exists" in captured.err
    # پیام خطا شامل خود URL نیست تا توکن احتمالی query لو نرود.
    assert "feed.xml" not in captured.err
    assert "feed.xml" not in captured.out

    # تفاوت fragment پس از نرمال‌سازی هم duplicate شمرده می‌شود.
    fragment_variant = _run_cli(
        monkeypatch,
        "source-add",
        "--name",
        "Third",
        "--url",
        "https://news.example/feed.xml#top",
    )
    assert fragment_variant == 1
    assert len(_sources(cli_env)) == 1


def test_source_add_rejects_invalid_url(monkeypatch, cli_env, capsys):
    result = _run_cli(
        monkeypatch,
        "source-add",
        "--name",
        "Bad",
        "--url",
        "ftp://news.example/feed.xml",
    )

    assert result == 1
    assert "Source add failed:" in capsys.readouterr().err


def test_source_add_rejects_empty_name(monkeypatch, cli_env, capsys):
    result = _run_cli(
        monkeypatch,
        "source-add",
        "--name",
        "   ",
        "--url",
        "https://news.example/feed.xml",
    )

    assert result == 1
    assert "--name is required" in capsys.readouterr().err
