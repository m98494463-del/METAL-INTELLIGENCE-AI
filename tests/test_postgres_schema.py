"""آزمون یکپارچگی طرح‌واره و نوشتن داده روی PostgreSQL."""

import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from metal_intelligence.models import Article, Source


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL فقط در اجرای یکپارچگی PostgreSQL تنظیم می‌شود",
)
def test_sources_table_and_postgres_persistence():
    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_pre_ping=True)
    source_url = f"https://example.com/{uuid4()}.xml"

    try:
        inspector = inspect(engine)
        assert {"sources", "articles"} <= set(inspector.get_table_names())
        columns = {column["name"] for column in inspector.get_columns("sources")}
        article_columns = {column["name"] for column in inspector.get_columns("articles")}
        assert {
            "id",
            "source_id",
            "original_url",
            "title",
            "published_at",
            "content",
            "content_hash",
            "processing_status",
            "copyright_status",
            "created_at",
            "updated_at",
        } <= article_columns
        assert {
            "id",
            "name",
            "url",
            "enabled",
            "config",
            "created_at",
            "updated_at",
        } <= columns
        assert "alembic_version" in inspector.get_table_names()

        with Session(engine) as session:
            source = Source(
                name="PostgreSQL integration source",
                url=source_url,
                config={"topics": ["mining", "metals"]},
            )
            session.add(source)
            session.commit()

            saved = session.scalar(select(Source).where(Source.url == source_url))
            assert saved is not None
            assert saved.id == source.id
            assert saved.enabled is True
            assert saved.config == {"topics": ["mining", "metals"]}

            article_url = f"https://example.com/articles/{uuid4()}"
            article = Article(
                source=source,
                original_url=article_url,
                title="Copper production update",
                published_at=datetime(2025, 3, 18, 10, 15, tzinfo=timezone.utc),
                content="The article body is stored exactly as extracted.",
                processing_status="extracted",
                copyright_status="review_required",
            )
            session.add(article)
            session.commit()

            saved_article = session.scalar(
                select(Article).where(Article.original_url == article_url)
            )
            assert saved_article is not None
            assert saved_article.source_id == source.id
            assert saved_article.published_at is not None
            assert saved_article.published_at.utcoffset().total_seconds() == 0
            assert saved_article.content_hash is not None
            assert len(saved_article.content_hash) == 64
            assert saved_article.processing_status == "extracted"
            assert saved_article.copyright_status == "review_required"

            session.add(Article(source=source, original_url=article_url))
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            saved_article = session.scalar(
                select(Article).where(Article.original_url == article_url)
            )
            assert saved_article is not None
            session.delete(saved_article)
            session.commit()

            session.add(Source(name="Duplicate URL", url=source_url))
            with pytest.raises(IntegrityError):
                session.commit()

            session.rollback()
            session.delete(source)
            session.commit()
    finally:
        engine.dispose()
