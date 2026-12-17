"""آزمون قرارداد مدل Article و idempotency مبتنی بر منبع و URL اصلی."""

import hashlib
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from metal_intelligence.db.base import Base
from metal_intelligence.models import Article, Source


@pytest.fixture
def session():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db_session:
        yield db_session
    engine.dispose()


def _source() -> Source:
    return Source(name="Mining News", url="https://news.example/feed.xml")


def test_article_defaults_keep_publication_date_unknown(session):
    source = _source()
    article = Article(
        source=source,
        original_url="HTTPS://News.Example:443/articles/123#top",
        title="Mining investment update",
    )
    session.add(article)
    session.commit()

    saved = session.scalar(select(Article).where(Article.id == article.id))
    assert saved is not None
    assert saved.original_url == "https://news.example/articles/123"
    assert saved.published_at is None
    assert saved.created_at is not None
    assert saved.processing_status == "pending"
    assert saved.copyright_status == "unknown"
    assert saved.content is None
    assert saved.content_hash is None
    assert saved.source.name == "Mining News"


def test_article_deduplicates_normalized_url_per_source(session):
    source = _source()
    session.add_all(
        [
            Article(source=source, original_url="https://News.Example:443/story/1"),
            Article(source=source, original_url="https://news.example/story/1#section"),
        ]
    )
    with pytest.raises(IntegrityError):
        session.commit()


def test_same_url_from_two_sources_is_preserved_as_two_provenance_records(session):
    article_url = "https://news.example/shared-story"
    first = _source()
    second = Source(name="Other source", url="https://other.example/feed.xml")
    session.add_all(
        [
            Article(source=first, original_url=article_url),
            Article(source=second, original_url=article_url),
        ]
    )
    session.commit()

    saved = session.scalars(select(Article).where(Article.original_url == article_url)).all()
    assert len(saved) == 2
    assert saved[0].source_id != saved[1].source_id


def test_content_hash_is_derived_from_article_text(session):
    content = "Copper production is expected to increase."
    article = Article(
        source=_source(),
        original_url="https://news.example/story/hash",
        content=content,
    )
    assert article.content_hash == hashlib.sha256(content.encode("utf-8")).hexdigest()


def test_empty_content_has_a_deterministic_hash(session):
    article = Article(
        source=_source(),
        original_url="https://news.example/story/empty",
        content="",
    )
    assert article.content_hash == hashlib.sha256(b"").hexdigest()


def test_content_hash_cannot_disagree_with_article_text(session):
    with pytest.raises(ValueError, match="does not match"):
        Article(
            source=_source(),
            original_url="https://news.example/story/bad-hash",
            content="Source text",
            content_hash="a" * 64,
        )


def test_article_can_store_source_timezone_without_changing_it(session):
    published_at = datetime(2025, 3, 18, 10, 15, tzinfo=timezone.utc)
    article = Article(
        source=_source(),
        original_url="https://news.example/story/2",
        published_at=published_at,
    )
    assert article.published_at == published_at
    session.add(article)
    session.commit()


@pytest.mark.parametrize("bad_hash", ["", "a" * 63, "A" * 64, "g" * 64])
def test_article_rejects_malformed_content_hash(session, bad_hash):
    with pytest.raises(ValueError):
        Article(
            source=_source(),
            original_url="https://news.example/story/3",
            content_hash=bad_hash,
        )


def test_article_rejects_naive_publication_datetime(session):
    with pytest.raises(ValueError, match="timezone-aware"):
        Article(
            source=_source(),
            original_url="https://news.example/story/naive-date",
            published_at=datetime(2025, 3, 18, 10, 15),
        )


def test_article_requires_valid_http_url(session):
    with pytest.raises(ValueError):
        Article(source=_source(), original_url="file:///etc/passwd")


def test_article_id_uses_uuid(session):
    article = Article(source=_source(), original_url="https://news.example/story/4")
    session.add(article)
    session.flush()
    assert isinstance(article.id, uuid.UUID)
