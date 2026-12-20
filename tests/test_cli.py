"""آزمون سلامت دیتابیس و مدیریت امن خطاهای CLI."""

import sys
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from metal_intelligence import cli
from metal_intelligence.db.base import Base
from metal_intelligence.models import (
    Article,
    ArticleReviewEvent,
    Reviewer,
    Source,
    WordPressPublication,
)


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


# -- نقطه‌های ورود بازبینی و انتشار --


@pytest.fixture
def sqlite_engine(tmp_path):
    # دیتابیس فایل‌محور: فرمان‌های CLI در finally خودشان engine.dispose() را
    # صدا می‌زنند و dispose اتصال SQLite حافظه را می‌بندد؛ فایل باقی می‌ماند.
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'cli-test.db'}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _create_reviewed_article(engine):
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as session:
        source = Source(name="Mining News", url="https://example.com/feed")
        reviewer = Reviewer(
            identity_provider="https://identity.example.test",
            subject="user-1",
            display_name="Reviewer One",
        )
        session.add_all([source, reviewer])
        session.flush()
        article = Article(
            source_id=source.id,
            requested_url="https://example.com/story",
            url="https://example.com/story",
            title="Copper outlook",
            extracted_text="A paragraph.",
            status="extracted",
        )
        session.add(article)
        session.commit()
        return article.id, reviewer.identity_provider, reviewer.subject


def test_reviewer_register_command_persists_reviewer(monkeypatch, capsys, sqlite_engine):
    monkeypatch.setattr(cli, "create_database_engine", lambda: sqlite_engine)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "metal-intelligence",
            "reviewer-register",
            "--issuer",
            "https://identity.example.test",
            "--subject",
            "user-1",
            "--display-name",
            "Reviewer One",
        ],
    )

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 0
    assert "Reviewer registered" in captured.out
    factory = sessionmaker(bind=sqlite_engine)
    with factory() as session:
        reviewer = session.scalars(select(Reviewer)).one()
        assert reviewer.identity_provider == "https://identity.example.test"
        assert reviewer.subject == "user-1"
        assert reviewer.is_active is True


def test_review_command_records_approval(monkeypatch, capsys, sqlite_engine):
    article_id, issuer, subject = _create_reviewed_article(sqlite_engine)
    monkeypatch.setattr(cli, "create_database_engine", lambda *_args, **_kwargs: sqlite_engine)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "metal-intelligence",
            "review",
            "--article-id",
            str(article_id),
            "--issuer",
            issuer,
            "--subject",
            subject,
            "--decision",
            "approve",
            "--note",
            "Checked.",
            "--legal-basis",
            "licensed",
        ],
    )

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 0
    assert "decision=approved" in captured.out
    factory = sessionmaker(bind=sqlite_engine)
    with factory() as session:
        article = session.get(Article, article_id)
        event_row = session.scalars(select(ArticleReviewEvent)).one()
        assert article.review_status == "approved"
        assert article.legal_basis == "licensed"
        assert event_row.legal_basis == "licensed"


def test_review_command_approval_without_legal_basis_fails(monkeypatch, capsys, sqlite_engine):
    article_id, issuer, subject = _create_reviewed_article(sqlite_engine)
    monkeypatch.setattr(cli, "create_database_engine", lambda *_args, **_kwargs: sqlite_engine)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "metal-intelligence",
            "review",
            "--article-id",
            str(article_id),
            "--issuer",
            issuer,
            "--subject",
            subject,
            "--decision",
            "approve",
        ],
    )

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 1
    assert "legal basis" in captured.err
    factory = sessionmaker(bind=sqlite_engine)
    with factory() as session:
        assert session.get(Article, article_id).review_status == "pending"


def test_publish_draft_command_creates_publication(monkeypatch, capsys, sqlite_engine):
    from metal_intelligence.wordpress.client import WordPressDraft

    article_id, _, _ = _create_reviewed_article(sqlite_engine)
    with sessionmaker(bind=sqlite_engine)() as session:
        reviewer_id = session.scalars(select(Reviewer)).one().id
        article = session.get(Article, article_id)
        article.review_status = "approved"
        article.legal_basis = "licensed"
        article.reviewed_by = reviewer_id
        article.reviewed_at = datetime.now(UTC)
        session.commit()

    created_calls = []

    class FakeClient:
        def create_draft(self, *, operation_id, title, content):
            created_calls.append((operation_id, title, content))
            return WordPressDraft(777, "draft", "https://cms.example.test/?p=777")

    import metal_intelligence.wordpress.client as wordpress_client_module

    monkeypatch.setattr(cli, "create_database_engine", lambda: sqlite_engine)
    monkeypatch.setattr(
        wordpress_client_module.WordPressClient, "from_settings", lambda: FakeClient()
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["metal-intelligence", "publish-draft", "--article-id", str(article_id)],
    )

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 0
    assert "post_id=777" in captured.out
    with sessionmaker(bind=sqlite_engine)() as session:
        publication = session.scalars(select(WordPressPublication)).one()
        assert publication.status == "created"
        assert publication.wordpress_post_id == 777


def test_publish_draft_command_reports_unconfigured_wordpress(monkeypatch, capsys, sqlite_engine):
    article_id, _, _ = _create_reviewed_article(sqlite_engine)
    import metal_intelligence.wordpress.client as wordpress_client_module

    def raise_unconfigured():
        raise RuntimeError("WordPress settings are not configured.")

    monkeypatch.setattr(cli, "create_database_engine", lambda: sqlite_engine)
    monkeypatch.setattr(
        wordpress_client_module.WordPressClient, "from_settings", raise_unconfigured
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["metal-intelligence", "publish-draft", "--article-id", str(article_id)],
    )

    result = cli.main()

    captured = capsys.readouterr()
    assert result == 1
    assert "not configured" in captured.err
    assert captured.out == ""
