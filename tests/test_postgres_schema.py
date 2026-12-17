"""آزمون یکپارچگی طرح‌واره و نوشتن داده روی PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.fetching import FetchResponse
from metal_intelligence.models import Article, IngestionJob, Source
from metal_intelligence.worker import run_next_job, run_worker_cycle
from metal_intelligence.worker.runner import _LeaseHeartbeat, _claim_next_job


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
    html = (Path(__file__).parent / "fixtures" / "html" / "english_article.html").read_bytes()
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
                    IngestionJob.scheduled_for == datetime(2025, 3, 20, 10, 0, tzinfo=UTC),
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
            session.execute(Article.__table__.delete().where(Article.source_id == source_id_query))
            session.execute(Source.__table__.delete().where(Source.url == source_url))
            session.commit()
        engine.dispose()


@pytest.mark.parametrize("_repeat", range(3))
@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL فقط در اجرای یکپارچگی PostgreSQL تنظیم می‌شود",
)
def test_postgres_stale_worker_cannot_write_article_after_reclaim(_repeat: int):
    """یک Worker قدیمی نباید Article بنویسد یا Job تلاش جدید را finalize کند."""
    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_pre_ping=True)
    source_url = f"https://example.com/fenced/{uuid4()}.html"
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    fetch_started = Event()
    release_fetch = Event()
    now = datetime.now(UTC)
    html = (Path(__file__).parent / "fixtures" / "html" / "english_article.html").read_bytes()

    try:
        with Session(engine) as session:
            source = Source(name="PostgreSQL fencing source", url=source_url)
            session.add(source)
            session.flush()
            source_id = source.id
            job = IngestionJob(
                source_id=source_id,
                scheduled_for=now,
                status="pending",
                attempts=0,
                max_attempts=3,
                available_at=now,
            )
            session.add(job)
            session.commit()
            job_id = job.id

        def blocking_fetch(url: str) -> FetchResponse:
            assert url == source_url
            fetch_started.set()
            if not release_fetch.wait(timeout=10):
                raise TimeoutError("test did not release the blocked fetch")
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status_code=200,
                headers={"content-type": "text/html; charset=utf-8"},
                body=html,
            )

        with ThreadPoolExecutor(max_workers=1) as executor:
            first_worker = executor.submit(
                run_next_job,
                factory,
                fetcher=blocking_fetch,
                now=now,
                lease_seconds=60,
            )
            assert fetch_started.wait(timeout=5), "first worker did not reach its fetch"

            # A second PostgreSQL connection cannot claim the same unexpired Job.
            second_worker = run_next_job(
                factory,
                fetcher=lambda _url: pytest.fail("second worker must not fetch"),
                now=now,
                lease_seconds=60,
            )
            assert second_worker.status == "idle"

            # Expire the original lease, then reclaim it through the production claim path.
            with Session(engine) as session:
                reclaimed = session.scalar(select(IngestionJob).where(IngestionJob.id == job_id))
                assert reclaimed is not None
                assert reclaimed.attempts == 1
                reclaimed.lease_expires_at = now - timedelta(seconds=1)
                session.commit()

            new_claim = _claim_next_job(
                factory,
                now + timedelta(seconds=1),
                lease_seconds=60,
            )
            assert new_claim is not None
            assert new_claim[0] == job_id
            assert new_claim[2] == 2

            release_fetch.set()
            stale_result = first_worker.result(timeout=10)

        assert stale_result.status == "lease_lost"
        with Session(engine) as session:
            saved_job = session.get(IngestionJob, job_id)
            saved_article = session.scalar(
                select(Article).where(
                    Article.source_id == source_id,
                    Article.original_url == source_url,
                )
            )
            assert saved_job is not None
            assert saved_job.status == "running"
            assert saved_job.attempts == 2
            assert saved_article is None
    finally:
        release_fetch.set()
        with Session(engine) as session:
            source_id_query = select(Source.id).where(Source.url == source_url).scalar_subquery()
            session.execute(
                IngestionJob.__table__.delete().where(IngestionJob.source_id == source_id_query)
            )
            session.execute(Article.__table__.delete().where(Article.source_id == source_id_query))
            session.execute(Source.__table__.delete().where(Source.url == source_url))
            session.commit()
        engine.dispose()




@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL فقط در اجرای یکپارچگی PostgreSQL تنظیم می‌شود",
)
def test_postgres_stale_worker_cannot_overwrite_an_existing_article():
    """Article موجود نیز پس از reclaim شدن Job باید بدون تغییر بماند."""
    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_pre_ping=True)
    source_url = f"https://example.com/fenced-existing/{uuid4()}.html"
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    fetch_started = Event()
    release_fetch = Event()
    now = datetime.now(UTC)
    original_title = "Existing PostgreSQL article"
    original_content = "Existing content must not be overwritten by stale work."

    try:
        with Session(engine) as session:
            source = Source(name="PostgreSQL existing article source", url=source_url)
            session.add(source)
            session.flush()
            source_id = source.id
            article = Article(
                source_id=source_id,
                original_url=source_url,
                title=original_title,
                content=original_content,
                processing_status="pending",
            )
            job = IngestionJob(
                source_id=source_id,
                scheduled_for=now,
                status="pending",
                attempts=0,
                max_attempts=3,
                available_at=now,
            )
            session.add_all([article, job])
            session.commit()
            article_id = article.id
            job_id = job.id
            original_hash = article.content_hash

        html = (Path(__file__).parent / "fixtures" / "html" / "english_article.html").read_bytes()

        def blocking_fetch(url: str) -> FetchResponse:
            assert url == source_url
            fetch_started.set()
            if not release_fetch.wait(timeout=10):
                raise TimeoutError("test did not release the blocked fetch")
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status_code=200,
                headers={"content-type": "text/html; charset=utf-8"},
                body=html,
            )

        with ThreadPoolExecutor(max_workers=1) as executor:
            first_worker = executor.submit(
                run_next_job,
                factory,
                fetcher=blocking_fetch,
                now=now,
                lease_seconds=60,
            )
            assert fetch_started.wait(timeout=5), "stale worker did not reach its fetch"

            with Session(engine) as session:
                job = session.get(IngestionJob, job_id)
                assert job is not None
                assert job.attempts == 1
                job.lease_expires_at = now - timedelta(seconds=1)
                session.commit()

            new_claim = _claim_next_job(
                factory,
                now + timedelta(seconds=1),
                lease_seconds=60,
            )
            assert new_claim is not None
            assert new_claim[0] == job_id
            assert new_claim[2] == 2

            release_fetch.set()
            stale_result = first_worker.result(timeout=10)

        assert stale_result.status == "lease_lost"
        with Session(engine) as session:
            article = session.get(Article, article_id)
            job = session.get(IngestionJob, job_id)
            assert article is not None
            assert article.title == original_title
            assert article.content == original_content
            assert article.content_hash == original_hash
            assert article.processing_status == "pending"
            assert job is not None
            assert job.status == "running"
            assert job.attempts == 2
    finally:
        release_fetch.set()
        with Session(engine) as session:
            source_id_query = select(Source.id).where(Source.url == source_url).scalar_subquery()
            session.execute(
                IngestionJob.__table__.delete().where(IngestionJob.source_id == source_id_query)
            )
            session.execute(Article.__table__.delete().where(Article.source_id == source_id_query))
            session.execute(Source.__table__.delete().where(Source.url == source_url))
            session.commit()
        engine.dispose()

@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL فقط در اجرای یکپارچگی PostgreSQL تنظیم می‌شود",
)
def test_postgres_heartbeat_renews_lease_through_an_independent_session():
    """heartbeat پس‌زمینه باید lease را با session جدا تمدید کند."""
    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_pre_ping=True)
    source_url = f"https://example.com/heartbeat/{uuid4()}.xml"
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    now = datetime.now(UTC)
    heartbeat = None

    try:
        with Session(engine) as session:
            source = Source(name="PostgreSQL heartbeat source", url=source_url)
            session.add(source)
            session.flush()
            job = IngestionJob(
                source_id=source.id,
                scheduled_for=now,
                status="running",
                attempts=1,
                max_attempts=3,
                available_at=now,
                lease_expires_at=now + timedelta(seconds=5),
            )
            session.add(job)
            session.commit()
            job_id = job.id

        heartbeat = _LeaseHeartbeat(factory, job_id, 1, now, lease_seconds=3)
        heartbeat.start()
        assert heartbeat.renewed_event.wait(timeout=5), "background heartbeat did not renew"

        with Session(engine) as session:
            job = session.get(IngestionJob, job_id)
            assert job is not None
            assert job.lease_expires_at is not None
            assert job.lease_expires_at > now + timedelta(seconds=3)
        assert not heartbeat.lost_event.is_set()
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        with Session(engine) as session:
            source_id_query = select(Source.id).where(Source.url == source_url).scalar_subquery()
            session.execute(
                IngestionJob.__table__.delete().where(IngestionJob.source_id == source_id_query)
            )
            session.execute(Article.__table__.delete().where(Article.source_id == source_id_query))
            session.execute(Source.__table__.delete().where(Source.url == source_url))
            session.commit()
        engine.dispose()


@pytest.mark.parametrize("_repeat", range(3))
@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL فقط در اجرای یکپارچگی PostgreSQL تنظیم می‌شود",
)
def test_postgres_skip_locked_claims_an_unlocked_job_without_waiting(_repeat: int):
    """قفل ردیف قدیمی باید با SKIP LOCKED رد شود و Job بعدی قابل claim بماند."""
    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_pre_ping=True)
    first_url = f"https://example.com/locked/{uuid4()}.html"
    second_url = f"https://example.com/available/{uuid4()}.html"
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    fetch_started = Event()
    now = datetime.now(UTC)
    html = (Path(__file__).parent / "fixtures" / "html" / "english_article.html").read_bytes()
    first_source_id = None
    second_source_id = None
    first_job_id = None
    second_job_id = None
    locked_session = None
    locked_transaction = None

    try:
        with Session(engine) as session:
            first_source = Source(name="Locked PostgreSQL source", url=first_url)
            second_source = Source(name="Available PostgreSQL source", url=second_url)
            session.add_all([first_source, second_source])
            session.flush()
            first_source_id = first_source.id
            second_source_id = second_source.id
            first_job = IngestionJob(
                source_id=first_source_id,
                scheduled_for=now - timedelta(minutes=2),
                status="pending",
                attempts=0,
                max_attempts=3,
                available_at=now - timedelta(minutes=2),
            )
            second_job = IngestionJob(
                source_id=second_source_id,
                scheduled_for=now - timedelta(minutes=1),
                status="pending",
                attempts=0,
                max_attempts=3,
                available_at=now - timedelta(minutes=1),
            )
            session.add_all([first_job, second_job])
            session.commit()
            first_job_id = first_job.id
            second_job_id = second_job.id

        # Keep the oldest eligible Job row locked on a dedicated connection.
        locked_session = Session(engine)
        locked_transaction = locked_session.begin()
        locked_row = locked_session.scalar(
            select(IngestionJob).where(IngestionJob.id == first_job_id).with_for_update()
        )
        assert locked_row is not None

        def fetch_second_source(url: str) -> FetchResponse:
            assert url == second_url
            fetch_started.set()
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status_code=200,
                headers={"content-type": "text/html; charset=utf-8"},
                body=html,
            )

        with ThreadPoolExecutor(max_workers=1) as executor:
            worker = executor.submit(
                run_next_job,
                factory,
                fetcher=fetch_second_source,
                now=now,
                lease_seconds=60,
            )
            try:
                result = worker.result(timeout=5)
            except TimeoutError:
                # Release the lock so a failed implementation cannot strand the worker.
                locked_transaction.rollback()
                locked_session.close()
                locked_transaction = None
                locked_session = None
                worker.result(timeout=10)
                raise AssertionError(
                    "claim waited on the locked row instead of using SKIP LOCKED"
                ) from None

        assert fetch_started.is_set()
        assert result.status == "succeeded"
        assert result.source_id == second_source_id
        with Session(engine) as session:
            first_job = session.get(IngestionJob, first_job_id)
            second_job = session.get(IngestionJob, second_job_id)
            article = session.scalar(
                select(Article).where(
                    Article.source_id == second_source_id,
                    Article.original_url == second_url,
                )
            )
            assert first_job is not None
            assert first_job.status == "pending"
            assert first_job.attempts == 0
            assert second_job is not None
            assert second_job.status == "succeeded"
            assert second_job.attempts == 1
            assert article is not None
            assert article.processing_status == "extracted"
    finally:
        if locked_transaction is not None:
            locked_transaction.rollback()
        if locked_session is not None:
            locked_session.close()
        with Session(engine) as session:
            source_ids = select(Source.id).where(Source.url.in_([first_url, second_url]))
            session.execute(
                IngestionJob.__table__.delete().where(IngestionJob.source_id.in_(source_ids))
            )
            session.execute(Article.__table__.delete().where(Article.source_id.in_(source_ids)))
            session.execute(
                Source.__table__.delete().where(Source.url.in_([first_url, second_url]))
            )
            session.commit()
        engine.dispose()
