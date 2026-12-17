"""آزمون یکپارچگی طرح‌واره و نوشتن داده روی PostgreSQL."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.fetching import FetchResponse
from metal_intelligence.models import Article, IngestionJob, Source
from metal_intelligence.worker import run_worker_cycle


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL فقط در اجرای یکپارچگی PostgreSQL تنظیم می‌شود",
)
def test_sources_table_and_postgres_persistence():
    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_pre_ping=True)
    source_url = f"https://example.com/{uuid4()}.xml"

    try:
        inspector = inspect(engine)
        assert {"sources", "articles", "ingestion_jobs"} <= set(inspector.get_table_names())
        columns = {column["name"] for column in inspector.get_columns("sources")}
        article_columns = {column["name"] for column in inspector.get_columns("articles")}
        job_columns = {column["name"] for column in inspector.get_columns("ingestion_jobs")}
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
            "source_id",
            "scheduled_for",
            "status",
            "attempts",
            "max_attempts",
            "available_at",
            "lease_expires_at",
            "finished_at",
            "last_error_type",
            "created_at",
            "updated_at",
        } <= job_columns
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
                published_at=datetime(2025, 3, 18, 10, 15, tzinfo=UTC),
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

            scheduled_for = datetime(2025, 3, 20, 10, 0, tzinfo=UTC)
            job = IngestionJob(
                source=source,
                scheduled_for=scheduled_for,
                attempts=1,
                max_attempts=3,
                status="pending",
                available_at=scheduled_for,
            )
            session.add(job)
            session.commit()
            saved_job = session.scalar(
                select(IngestionJob).where(
                    IngestionJob.source_id == source.id,
                    IngestionJob.scheduled_for == scheduled_for,
                )
            )
            assert saved_job is not None
            assert saved_job.attempts == 1
            assert saved_job.max_attempts == 3

            session.add(
                IngestionJob(
                    source=source,
                    scheduled_for=scheduled_for,
                    available_at=scheduled_for,
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            saved_job = session.scalar(select(IngestionJob).where(IngestionJob.id == job.id))
            assert saved_job is not None
            session.delete(saved_job)
            session.commit()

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



@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL فقط در اجرای یکپارچگی PostgreSQL تنظیم می‌شود",
)
def test_worker_processes_and_deduplicates_direct_html_on_postgres():
    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_pre_ping=True)
    source_url = f"https://example.com/direct/{uuid4()}.html"
    html = (
        Path(__file__).parent / "fixtures" / "html" / "english_article.html"
    ).read_bytes()
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    requested_urls: list[str] = []

    def fake_fetch(url: str) -> FetchResponse:
        requested_urls.append(url)
        assert url == source_url
        return FetchResponse(
            requested_url=url,
            final_url=url,
            status_code=200,
            headers={"content-type": "text/html; charset=utf-8"},
            body=html,
        )

    try:
        with Session(engine) as session:
            source = Source(name="PostgreSQL worker integration source", url=source_url)
            session.add(source)
            session.commit()
            source_id = source.id

        now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
        first = run_worker_cycle(factory, fetcher=fake_fetch, now=now)
        assert first.enqueued == 1
        assert first.succeeded == 1
        assert first.retried == 0
        assert first.failed == 0
        assert requested_urls == [source_url]

        with Session(engine) as session:
            article = session.scalar(
                select(Article).where(
                    Article.source_id == source_id,
                    Article.original_url == source_url,
                )
            )
            job = session.scalar(
                select(IngestionJob).where(
                    IngestionJob.source_id == source_id,
                    IngestionJob.scheduled_for == datetime(
                        2025, 3, 20, 10, 0, tzinfo=UTC
                    ),
                )
            )
            assert article is not None
            assert article.processing_status == "extracted"
            assert article.title == "New investment in critical minerals processing"
            assert article.content_hash is not None
            assert article.published_at is None
            assert job is not None
            assert job.status == "succeeded"
            assert job.attempts == 1

        # A second execution in the same slot must not enqueue or fetch again.
        second = run_worker_cycle(
            factory,
            fetcher=fake_fetch,
            now=now + timedelta(minutes=3),
        )
        assert second.enqueued == 0
        assert second.succeeded == 0
        assert requested_urls == [source_url]
    finally:
        with Session(engine) as session:
            source_id_query = select(Source.id).where(Source.url == source_url).scalar_subquery()
            session.execute(
                IngestionJob.__table__.delete().where(IngestionJob.source_id == source_id_query)
            )
            session.execute(
                Article.__table__.delete().where(Article.source_id == source_id_query)
            )
            session.execute(Source.__table__.delete().where(Source.url == source_url))
            session.commit()
        engine.dispose()
