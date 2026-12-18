"""آزمون قرارداد مدل Article."""

import uuid

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from metal_intelligence.db.base import Base
from metal_intelligence.models import Article, ArticleUrlAlias, Source


@pytest.fixture
def session():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    # SQLite به‌صورت پیش‌فرض قیدهای FK را اعمال نمی‌کند؛
    # درخواست استخراج و cascade در سطح پایگاه داده بررسی می‌شود.
    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    with Session(engine) as db_session:
        yield db_session
    engine.dispose()


def _make_source(session: Session, url: str = "https://example.com/news") -> Source:
    source = Source(name="Mining News", url=url)
    session.add(source)
    session.commit()
    return source


def test_article_persists_with_defaults(session):
    source = _make_source(session)

    article = Article(
        source_id=source.id,
        requested_url="https://example.com/news/copper-2026",
        url="https://example.com/news/copper-2026",
        title="Copper prices rise",
        extracted_text="Global copper demand increased.",
        status="extracted",
    )
    session.add(article)
    session.commit()

    stored = session.scalar(select(Article).where(Article.url == article.url))
    assert stored is not None
    assert isinstance(stored.id, uuid.UUID)
    assert stored.status == "extracted"
    assert stored.published_at is None
    assert stored.fetched_at is not None
    assert stored.created_at is not None
    assert stored.updated_at is not None


def test_article_url_must_be_unique(session):
    source = _make_source(session)
    session.add_all(
        [
            Article(
                source_id=source.id,
                requested_url="https://example.com/news/copper-2026",
                url="https://example.com/news/copper-2026",
                extracted_text="First copy.",
            ),
            Article(
                source_id=source.id,
                requested_url="https://example.com/news/copper-2026",
                url="https://example.com/news/copper-2026",
                extracted_text="Duplicate copy.",
            ),
        ]
    )

    with pytest.raises(IntegrityError):
        session.commit()


def test_article_status_is_constrained(session):
    source = _make_source(session)
    session.add(
        Article(
            source_id=source.id,
            requested_url="https://example.com/news/invalid-status",
            url="https://example.com/news/invalid-status",
            extracted_text="Body.",
            status="unexpected",
        )
    )

    with pytest.raises(IntegrityError):
        session.commit()


def test_article_requires_existing_source(session):
    session.add(
        Article(
            source_id=uuid.uuid4(),
            requested_url="https://example.com/news/orphan",
            url="https://example.com/news/orphan",
            extracted_text="Body.",
        )
    )

    with pytest.raises(IntegrityError):
        session.commit()


def test_deleting_source_cascades_to_articles(session):
    source = _make_source(session)
    session.add(
        Article(
            source_id=source.id,
            requested_url="https://example.com/news/cascade",
            url="https://example.com/news/cascade",
            extracted_text="Body.",
        )
    )
    session.commit()

    session.delete(source)
    session.commit()

    assert session.scalars(select(Article)).all() == []
    assert session.scalars(select(ArticleUrlAlias)).all() == []


def test_article_url_alias_persists_and_is_unique(session):
    source = _make_source(session)
    article = Article(
        source_id=source.id,
        requested_url="https://example.com/news/original",
        url="https://example.com/news/final",
        extracted_text="Body.",
    )
    session.add(article)
    session.flush()
    session.add(ArticleUrlAlias(article_id=article.id, requested_url="https://example.com/feed-a"))
    session.commit()

    stored = session.scalar(
        select(ArticleUrlAlias).where(ArticleUrlAlias.requested_url == "https://example.com/feed-a")
    )
    assert stored is not None
    assert stored.article_id == article.id

    session.add(ArticleUrlAlias(article_id=article.id, requested_url="https://example.com/feed-a"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_deleting_article_cascades_to_aliases(session):
    source = _make_source(session)
    article = Article(
        source_id=source.id,
        requested_url="https://example.com/news/original",
        url="https://example.com/news/final",
        extracted_text="Body.",
    )
    session.add(article)
    session.flush()
    session.add(ArticleUrlAlias(article_id=article.id, requested_url="https://example.com/feed-a"))
    session.commit()

    session.delete(article)
    session.commit()

    assert session.scalars(select(ArticleUrlAlias)).all() == []


def test_article_title_is_truncated_to_column_limit(session):
    source = _make_source(session)
    article = Article(
        source_id=source.id,
        requested_url="https://example.com/news/long",
        url="https://example.com/news/long",
        title="X" * 600,
        extracted_text="Body.",
    )
    session.add(article)
    session.commit()

    stored = session.scalar(select(Article).where(Article.url == article.url))
    assert stored is not None
    assert len(stored.title) == 500
    assert stored.title == "X" * 500
