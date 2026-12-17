"""آزمون worker، اجرای تکرارپذیر و retry محدود."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from metal_intelligence.fetching import FetchResponse
from metal_intelligence.models import Article, IngestionJob, Source
from metal_intelligence.worker import run_next_job, run_worker_cycle
from metal_intelligence.worker import runner as worker_runner
from metal_intelligence.worker.runner import _LeaseHeartbeat

FIXTURE_DIR = Path(__file__).parent / "fixtures"
FEED_URL = "https://news.example/feeds/metals.xml"
COPPER_URL = "https://news.example/feeds/stories/copper-expansion"
ALUMINIUM_URL = "https://news.example/stories/aluminium-outlook"


def _session_factory():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    from metal_intelligence.db.base import Base

    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _response(url: str, body: bytes, content_type: str) -> FetchResponse:
    return FetchResponse(
        requested_url=url,
        final_url=url,
        status_code=200,
        headers={"content-type": content_type},
        body=body,
    )


def _rss_response():
    body = (FIXTURE_DIR / "feeds" / "metals-rss.xml").read_bytes()
    return _response(FEED_URL, body, "application/rss+xml; charset=utf-8")


def _html_response(url: str, filename: str):
    body = (FIXTURE_DIR / "html" / filename).read_bytes()
    return _response(url, body, "text/html; charset=utf-8")


def test_worker_extracts_full_html_for_rss_entries_and_is_idempotent():
    engine, factory = _session_factory()
    try:
        with factory() as session:
            session.add(Source(name="Metal RSS", url=FEED_URL))
            session.commit()

        fetched = []

        def fake_fetch(url: str) -> FetchResponse:
            fetched.append(url)
            if url == FEED_URL:
                return _rss_response()
            if url == COPPER_URL:
                return _html_response(url, "persian_article.html")
            if url == ALUMINIUM_URL:
                return _html_response(url, "english_article.html")
            raise AssertionError(f"Unexpected URL: {url}")

        now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
        first = run_worker_cycle(factory, fetcher=fake_fetch, now=now)
        assert first.enqueued == 1
        assert first.succeeded == 1
        assert first.retried == 0
        assert first.failed == 0
        assert fetched == [FEED_URL, COPPER_URL, ALUMINIUM_URL]

        with factory() as session:
            articles = session.scalars(select(Article).order_by(Article.original_url)).all()
            assert len(articles) == 2
            copper = next(article for article in articles if article.original_url == COPPER_URL)
            aluminium = next(
                article for article in articles if article.original_url == ALUMINIUM_URL
            )
            assert copper.processing_status == "extracted"
            assert aluminium.processing_status == "extracted"
            assert copper.title == "Copper expansion announced"
            assert "زنجیره معدن و صنایع معدنی" in copper.content
            assert "Brief summary only" not in copper.content
            assert "expanding critical minerals processing capacity" in aluminium.content
            assert copper.published_at is not None
            assert aluminium.published_at is None
            assert copper.content_hash is not None
            assert aluminium.content_hash is not None

            jobs = session.scalars(select(IngestionJob)).all()
            assert len(jobs) == 1
            assert jobs[0].status == "succeeded"
            assert jobs[0].attempts == 1

        # Same 15-minute schedule slot is deduplicated and extracted rows are not fetched again.
        second = run_worker_cycle(factory, fetcher=fake_fetch, now=now + timedelta(minutes=3))
        assert second.enqueued == 0
        assert second.succeeded == 0
        assert fetched == [FEED_URL, COPPER_URL, ALUMINIUM_URL]
    finally:
        engine.dispose()


def test_worker_supports_a_direct_html_article_source():
    engine, factory = _session_factory()
    url = "https://news.example/reports/direct-article"
    try:
        with factory() as session:
            session.add(Source(name="Direct article", url=url))
            session.commit()

        fetched = []

        def fake_fetch(requested_url: str) -> FetchResponse:
            fetched.append(requested_url)
            assert requested_url == url
            return _html_response(url, "english_article.html")

        result = run_worker_cycle(
            factory,
            fetcher=fake_fetch,
            now=datetime(2025, 3, 20, 10, 7, tzinfo=UTC),
        )
        assert result.succeeded == 1
        assert fetched == [url]

        with factory() as session:
            article = session.scalar(select(Article).where(Article.original_url == url))
            assert article is not None
            assert article.processing_status == "extracted"
            assert article.title == "New investment in critical minerals processing"
            assert article.published_at is None
    finally:
        engine.dispose()


def test_retry_is_bounded_and_reuses_the_same_job_and_article():
    engine, factory = _session_factory()
    try:
        with factory() as session:
            session.add(Source(name="Retry RSS", url=FEED_URL))
            session.commit()

        failures_remaining = 1

        def flaky_fetch(url: str) -> FetchResponse:
            nonlocal failures_remaining
            if url == FEED_URL:
                return _rss_response()
            if url == COPPER_URL and failures_remaining:
                failures_remaining -= 1
                raise RuntimeError("private message must not be persisted")
            if url == COPPER_URL:
                return _html_response(url, "persian_article.html")
            if url == ALUMINIUM_URL:
                return _html_response(url, "english_article.html")
            raise AssertionError(f"Unexpected URL: {url}")

        now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
        first = run_worker_cycle(factory, fetcher=flaky_fetch, now=now, max_attempts=2)
        assert first.retried == 1

        with factory() as session:
            job = session.scalar(select(IngestionJob))
            assert job is not None
            assert job.status == "pending"
            assert job.attempts == 1
            assert job.last_error_type == "SourceProcessingError"
            assert "private message" not in (job.last_error_type or "")
            failed_article = session.scalar(
                select(Article).where(Article.original_url == COPPER_URL)
            )
            assert failed_article is not None
            assert failed_article.processing_status == "failed"

        second = run_worker_cycle(
            factory,
            fetcher=flaky_fetch,
            now=now + timedelta(seconds=31),
            max_attempts=2,
        )
        assert second.enqueued == 0
        assert second.succeeded == 1
        with factory() as session:
            job = session.scalar(select(IngestionJob))
            assert job is not None
            assert job.status == "succeeded"
            assert job.attempts == 2
            articles = session.scalars(select(Article)).all()
            assert len(articles) == 2
            assert all(article.processing_status == "extracted" for article in articles)
    finally:
        engine.dispose()


def test_job_reaches_failed_state_after_final_attempt():
    engine, factory = _session_factory()
    url = "https://news.example/direct/fails"
    try:
        with factory() as session:
            session.add(Source(name="Fail source", url=url))
            session.commit()

        def broken_fetch(requested_url: str) -> FetchResponse:
            assert requested_url == url
            return _response(url, b"<html><body></body></html>", "text/html")

        result = run_worker_cycle(
            factory,
            fetcher=broken_fetch,
            now=datetime(2025, 3, 20, 10, 7, tzinfo=UTC),
            max_attempts=1,
        )
        assert result.failed == 1
        with factory() as session:
            job = session.scalar(select(IngestionJob))
            article = session.scalar(select(Article))
            assert job is not None
            assert article is not None
            assert job.status == "failed"
            assert job.attempts == 1
            assert job.last_error_type == "SourceProcessingError"
            assert article.processing_status == "failed"
    finally:
        engine.dispose()


def test_disabled_sources_are_not_enqueued_or_fetched():
    engine, factory = _session_factory()
    try:
        with factory() as session:
            session.add(Source(name="Disabled", url=FEED_URL, enabled=False))
            session.commit()

        called = []

        def never_fetch(url: str) -> FetchResponse:
            called.append(url)
            raise AssertionError("disabled source must not be fetched")

        result = run_worker_cycle(
            factory,
            fetcher=never_fetch,
            now=datetime(2025, 3, 20, 10, 7, tzinfo=UTC),
        )
        assert result.enqueued == 0
        assert result.succeeded == 0
        assert called == []
    finally:
        engine.dispose()


def test_run_next_job_recovers_expired_worker_lease():
    engine, factory = _session_factory()
    url = "https://news.example/direct/recover"
    now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
    try:
        with factory() as session:
            source = Source(name="Recover source", url=url)
            session.add(source)
            session.flush()
            session.add(
                IngestionJob(
                    source_id=source.id,
                    scheduled_for=now,
                    status="running",
                    attempts=1,
                    max_attempts=2,
                    available_at=now,
                    lease_expires_at=now - timedelta(seconds=1),
                )
            )
            session.commit()

        result = run_next_job(
            factory,
            fetcher=lambda requested_url: _html_response(url, "english_article.html"),
            now=now,
        )
        assert result.status == "succeeded"
        with factory() as session:
            job = session.scalar(select(IngestionJob))
            assert job is not None
            assert job.status == "succeeded"
            assert job.attempts == 2
    finally:
        engine.dispose()


def test_mislabeled_feed_uses_final_feed_url_for_relative_article_links():
    engine, factory = _session_factory()
    redirected_feed_url = "https://cdn.example/feeds/metals.xml"
    redirected_copper_url = "https://cdn.example/feeds/stories/copper-expansion"
    try:
        with factory() as session:
            session.add(Source(name="Mislabelled RSS", url=FEED_URL))
            session.commit()

        feed_body = (FIXTURE_DIR / "feeds" / "metals-rss.xml").read_bytes()
        feed_response = FetchResponse(
            requested_url=FEED_URL,
            final_url=redirected_feed_url,
            status_code=200,
            headers={"content-type": "text/html; charset=utf-8"},
            body=feed_body,
        )

        def fake_fetch(url: str) -> FetchResponse:
            if url == FEED_URL:
                return feed_response
            if url == redirected_copper_url:
                return _html_response(url, "persian_article.html")
            if url == ALUMINIUM_URL:
                return _html_response(url, "english_article.html")
            raise AssertionError(f"Unexpected URL: {url}")

        result = run_worker_cycle(
            factory,
            fetcher=fake_fetch,
            now=datetime(2025, 3, 20, 10, 7, tzinfo=UTC),
        )
        assert result.succeeded == 1
        with factory() as session:
            copper = session.scalar(
                select(Article).where(Article.original_url == redirected_copper_url)
            )
            assert copper is not None
            assert copper.processing_status == "extracted"
    finally:
        engine.dispose()


def test_redirected_direct_article_retains_configured_original_url():
    engine, factory = _session_factory()
    source_url = "https://news.example/original-story"
    final_url = "https://cdn.example/articles/rewritten-path"
    try:
        with factory() as session:
            session.add(Source(name="Redirected page", url=source_url))
            session.commit()

        body = (FIXTURE_DIR / "html" / "english_article.html").read_bytes()

        def fake_fetch(url: str) -> FetchResponse:
            assert url == source_url
            return FetchResponse(
                requested_url=source_url,
                final_url=final_url,
                status_code=200,
                headers={"content-type": "text/html; charset=utf-8"},
                body=body,
            )

        result = run_worker_cycle(
            factory,
            fetcher=fake_fetch,
            now=datetime(2025, 3, 20, 10, 7, tzinfo=UTC),
        )
        assert result.succeeded == 1
        with factory() as session:
            article = session.scalar(select(Article).where(Article.original_url == source_url))
            assert article is not None
            assert article.processing_status == "extracted"
            assert article.original_url != final_url
    finally:
        engine.dispose()


def _seed_pending_job(factory, source_url: str, now: datetime) -> None:
    with factory() as session:
        source = Source(name="Lease fencing source", url=source_url)
        session.add(source)
        session.flush()
        session.add(
            IngestionJob(
                source_id=source.id,
                scheduled_for=now,
                status="pending",
                attempts=0,
                max_attempts=3,
                available_at=now,
            )
        )
        session.commit()


def _simulate_job_reclaim(factory, now: datetime) -> None:
    with factory() as session:
        job = session.scalar(select(IngestionJob))
        assert job is not None
        assert job.attempts == 1
        job.status = "running"
        job.attempts = 2
        job.lease_expires_at = now + timedelta(minutes=10)
        job.last_error_type = None
        session.commit()


def test_stale_worker_success_cannot_finalize_a_reclaimed_job():
    engine, factory = _session_factory()
    url = "https://news.example/direct/stale-success"
    now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
    try:
        _seed_pending_job(factory, url, now)

        def fetch_after_reclaim(requested_url: str) -> FetchResponse:
            assert requested_url == url
            _simulate_job_reclaim(factory, now)
            return _html_response(url, "english_article.html")

        result = run_next_job(
            factory,
            fetcher=fetch_after_reclaim,
            now=now,
            lease_seconds=1,
        )
        assert result.status == "lease_lost"
        with factory() as session:
            job = session.scalar(select(IngestionJob))
            article = session.scalar(select(Article).where(Article.original_url == url))
            assert job is not None
            assert job.status == "running"
            assert job.attempts == 2
            lease_expires_at = job.lease_expires_at
            if lease_expires_at is not None and lease_expires_at.tzinfo is None:
                # SQLite drops timezone metadata for DateTime(timezone=True) values.
                lease_expires_at = lease_expires_at.replace(tzinfo=UTC)
            assert lease_expires_at == now + timedelta(minutes=10)
            assert job.last_error_type is None
            # Article persistence and Job finalization are one transaction.
            # A stale attempt must therefore leave no Article side effect behind.
            assert article is None
    finally:
        engine.dispose()


def test_stale_worker_failure_cannot_schedule_retry_over_newer_attempt():
    engine, factory = _session_factory()
    url = "https://news.example/direct/stale-failure"
    now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
    try:
        _seed_pending_job(factory, url, now)

        def fail_after_reclaim(requested_url: str) -> FetchResponse:
            assert requested_url == url
            _simulate_job_reclaim(factory, now)
            raise RuntimeError("private response detail must not be persisted")

        result = run_next_job(
            factory,
            fetcher=fail_after_reclaim,
            now=now,
            lease_seconds=1,
        )
        assert result.status == "lease_lost"
        with factory() as session:
            job = session.scalar(select(IngestionJob))
            assert job is not None
            assert job.status == "running"
            assert job.attempts == 2
            lease_expires_at = job.lease_expires_at
            if lease_expires_at is not None and lease_expires_at.tzinfo is None:
                # SQLite drops timezone metadata for DateTime(timezone=True) values.
                lease_expires_at = lease_expires_at.replace(tzinfo=UTC)
            assert lease_expires_at == now + timedelta(minutes=10)
            assert job.last_error_type is None
            assert session.scalar(select(Article)) is None
    finally:
        engine.dispose()


def test_heartbeat_renews_only_the_current_fenced_attempt():
    engine, factory = _session_factory()
    now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
    url = "https://news.example/direct/heartbeat"
    try:
        with factory() as session:
            source = Source(name="Heartbeat source", url=url)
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

        heartbeat = _LeaseHeartbeat(factory, job_id, 1, now, lease_seconds=30)
        assert heartbeat.renew_once() is True
        with factory() as session:
            job = session.get(IngestionJob, job_id)
            assert job is not None
            assert job.lease_expires_at is not None
            renewed_until = job.lease_expires_at
            if renewed_until.tzinfo is None:
                renewed_until = renewed_until.replace(tzinfo=UTC)
            assert renewed_until > now + timedelta(seconds=20)

            # A reclaimed attempt is fenced out from refreshing the newer lease.
            job.attempts = 2
            job.lease_expires_at = now + timedelta(minutes=5)
            session.commit()

        assert heartbeat.renew_once() is False
        assert heartbeat.lost_event.is_set()
        with factory() as session:
            job = session.get(IngestionJob, job_id)
            assert job is not None
            lease_expires_at = job.lease_expires_at
            if lease_expires_at is not None and lease_expires_at.tzinfo is None:
                lease_expires_at = lease_expires_at.replace(tzinfo=UTC)
            assert lease_expires_at == now + timedelta(minutes=5)
    finally:
        engine.dispose()


def test_stale_worker_success_does_not_overwrite_an_existing_article():
    engine, factory = _session_factory()
    url = "https://news.example/direct/stale-existing"
    now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
    original_title = "Existing article title"
    original_content = "Existing article body must remain unchanged."
    try:
        _seed_pending_job(factory, url, now)
        with factory() as session:
            source = session.scalar(select(Source).where(Source.url == url))
            assert source is not None
            article = Article(
                source_id=source.id,
                original_url=url,
                title=original_title,
                content=original_content,
                processing_status="pending",
            )
            session.add(article)
            session.commit()
            article_id = article.id
            original_hash = article.content_hash

        def fetch_after_reclaim(requested_url: str) -> FetchResponse:
            assert requested_url == url
            _simulate_job_reclaim(factory, now)
            return _html_response(url, "english_article.html")

        result = run_next_job(
            factory,
            fetcher=fetch_after_reclaim,
            now=now,
            lease_seconds=60,
        )
        assert result.status == "lease_lost"
        with factory() as session:
            article = session.get(Article, article_id)
            job = session.scalar(select(IngestionJob))
            assert article is not None
            assert article.title == original_title
            assert article.content == original_content
            assert article.content_hash == original_hash
            assert article.processing_status == "pending"
            assert job is not None
            assert job.status == "running"
            assert job.attempts == 2
    finally:
        engine.dispose()


def test_stale_worker_stops_before_fetching_the_next_feed_article():
    engine, factory = _session_factory()
    now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
    try:
        with factory() as session:
            source = Source(name="Stop after reclaim", url=FEED_URL)
            session.add(source)
            session.flush()
            session.add(
                IngestionJob(
                    source_id=source.id,
                    scheduled_for=now,
                    status="pending",
                    attempts=0,
                    max_attempts=3,
                    available_at=now,
                )
            )
            session.commit()

        fetched = []

        def reclaim_on_first_article(url: str) -> FetchResponse:
            fetched.append(url)
            if url == FEED_URL:
                return _rss_response()
            if url == COPPER_URL:
                _simulate_job_reclaim(factory, now)
                return _html_response(url, "persian_article.html")
            if url == ALUMINIUM_URL:
                pytest.fail("stale worker must stop before fetching the second feed article")
            raise AssertionError(f"Unexpected URL: {url}")

        result = run_next_job(
            factory,
            fetcher=reclaim_on_first_article,
            now=now,
            lease_seconds=60,
        )
        assert result.status == "lease_lost"
        assert fetched == [FEED_URL, COPPER_URL]
        with factory() as session:
            assert session.scalar(select(Article)) is None
            job = session.scalar(select(IngestionJob))
            assert job is not None
            assert job.status == "running"
            assert job.attempts == 2
    finally:
        engine.dispose()


def test_worker_job_timeout_stops_before_article_persistence(monkeypatch):
    engine, factory = _session_factory()
    url = "https://news.example/direct/job-timeout"
    now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
    clock = {"value": 100.0}

    def fake_monotonic():
        return clock["value"]

    class FakeClock:
        monotonic = staticmethod(fake_monotonic)

    monkeypatch.setattr(worker_runner, "time", FakeClock())
    try:
        with factory() as session:
            source = Source(name="Job timeout", url=url)
            session.add(source)
            session.flush()
            session.add(
                IngestionJob(
                    source_id=source.id,
                    scheduled_for=now,
                    status="pending",
                    attempts=0,
                    max_attempts=3,
                    available_at=now,
                )
            )
            session.commit()

        def slow_fetch(requested_url: str) -> FetchResponse:
            assert requested_url == url
            clock["value"] = 102.0
            return _html_response(url, "english_article.html")

        result = run_next_job(
            factory,
            fetcher=slow_fetch,
            now=now,
            job_timeout_seconds=1,
        )
        assert result.status == "retry"
        with factory() as session:
            job = session.scalar(select(IngestionJob))
            assert job is not None
            assert job.status == "pending"
            assert job.last_error_type == "_JobTimeoutError"
            assert session.scalar(select(Article)) is None
    finally:
        engine.dispose()


def test_heartbeat_database_failure_marks_lease_as_lost():
    def unavailable_session_factory():
        raise RuntimeError("database temporarily unavailable")

    heartbeat = _LeaseHeartbeat(
        unavailable_session_factory,
        uuid4(),
        attempt=1,
        started_at=datetime(2025, 3, 20, 10, 7, tzinfo=UTC),
        lease_seconds=30,
    )
    with pytest.raises(worker_runner._LeaseLostError):
        heartbeat.check()
    assert heartbeat.lost_event.is_set()
    assert heartbeat.renew_once() is False
