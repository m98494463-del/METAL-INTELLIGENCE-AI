"""آزمون صف پایدار RSS/Atom، lease، retry و idempotency."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from metal_intelligence.db.base import Base
from metal_intelligence.fetching import FetchResponse
from metal_intelligence.models import Article, ArticleUrlAlias, IngestionJob, Source
from metal_intelligence.worker_queue import (
    _claim_next_job,
    reap_expired_jobs,
    run_next_job,
    run_worker_cycle,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures"
FEED_URL = "https://news.example/feeds/metals.xml"
COPPER_URL = "https://news.example/feeds/stories/copper-expansion"
ALUMINIUM_URL = "https://news.example/stories/aluminium-outlook"


def _session_factory():
    engine = create_engine("sqlite+pysqlite:///:memory:")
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


def _feed_response() -> FetchResponse:
    body = (FIXTURE_DIR / "feeds" / "metals-rss.xml").read_bytes()
    return _response(FEED_URL, body, "application/rss+xml; charset=utf-8")


def _html_response(url: str, filename: str) -> FetchResponse:
    body = (FIXTURE_DIR / "html" / filename).read_bytes()
    return _response(url, body, "text/html; charset=utf-8")


def test_worker_extracts_rss_entries_and_is_idempotent():
    engine, factory = _session_factory()
    try:
        with factory() as session:
            session.add(Source(name="Metal RSS", url=FEED_URL))
            session.commit()

        fetched: list[str] = []

        def fake_fetch(url: str) -> FetchResponse:
            fetched.append(url)
            if url == FEED_URL:
                return _feed_response()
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
        assert first.lease_lost == 0
        assert fetched == [FEED_URL, COPPER_URL, ALUMINIUM_URL]

        with factory() as session:
            articles = session.scalars(select(Article).order_by(Article.url)).all()
            assert len(articles) == 2
            copper = next(article for article in articles if article.requested_url == COPPER_URL)
            aluminium = next(
                article for article in articles if article.requested_url == ALUMINIUM_URL
            )
            assert copper.status == "extracted"
            assert aluminium.status == "extracted"
            assert copper.title == "Copper expansion announced"
            assert "زنجیره معدن و صنایع معدنی" in copper.extracted_text
            assert "Brief summary only" not in copper.extracted_text
            assert "expanding critical minerals processing capacity" in aluminium.extracted_text
            assert copper.published_at is not None
            assert aluminium.published_at is None
            assert copper.content_hash is not None and len(copper.content_hash) == 64
            assert aluminium.content_hash is not None and len(aluminium.content_hash) == 64
            jobs = session.scalars(select(IngestionJob)).all()
            assert len(jobs) == 1
            assert jobs[0].status == "succeeded"
            assert jobs[0].attempts == 1

        # همان schedule slot دوباره Job نمی‌سازد و مقاله‌های استخراج‌شده دریافت نمی‌شوند.
        second = run_worker_cycle(factory, fetcher=fake_fetch, now=now + timedelta(minutes=3))
        assert second.enqueued == 0
        assert second.succeeded == 0
        assert fetched == [FEED_URL, COPPER_URL, ALUMINIUM_URL]
    finally:
        engine.dispose()


def test_worker_supports_direct_html_source_and_redirect_alias():
    engine, factory = _session_factory()
    source_url = "https://news.example/reports/direct-article"
    final_url = "https://cdn.example/reports/direct-article"
    try:
        with factory() as session:
            session.add(Source(name="Direct article", url=source_url))
            session.commit()

        calls: list[str] = []

        def fake_fetch(url: str) -> FetchResponse:
            calls.append(url)
            return FetchResponse(
                requested_url=url,
                final_url=final_url,
                status_code=200,
                headers={"content-type": "text/html; charset=utf-8"},
                body=(FIXTURE_DIR / "html" / "english_article.html").read_bytes(),
            )

        now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
        first = run_worker_cycle(factory, fetcher=fake_fetch, now=now)
        assert first.succeeded == 1
        assert calls == [source_url]

        with factory() as session:
            article = session.scalar(select(Article).where(Article.url == final_url))
            assert article is not None
            assert article.requested_url == source_url
            assert article.status == "extracted"
            assert article.title == "New investment in critical minerals processing"

        second = run_worker_cycle(
            factory,
            fetcher=fake_fetch,
            now=now + timedelta(minutes=16),
        )
        assert second.enqueued == 1
        assert second.succeeded == 1
        # Alias منبع به URL نهایی وصل شده؛ اجرای بعدی بدون HTTP رد می‌شود.
        assert calls == [source_url]
    finally:
        engine.dispose()


def test_retry_reuses_job_and_does_not_refetch_already_extracted_entries():
    engine, factory = _session_factory()
    try:
        with factory() as session:
            session.add(Source(name="Retry RSS", url=FEED_URL))
            session.commit()

        failures_remaining = 1

        def flaky_fetch(url: str) -> FetchResponse:
            nonlocal failures_remaining
            if url == FEED_URL:
                return _feed_response()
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
        assert first.failed == 0

        with factory() as session:
            job = session.scalar(select(IngestionJob))
            assert job is not None
            saved_job_id = job.id
            assert job.status == "pending"
            assert job.attempts == 1
            assert job.last_error_type == "SourceProcessingError"
            assert "private message" not in (job.last_error_type or "")
            aluminium = session.scalar(
                select(Article).where(Article.requested_url == ALUMINIUM_URL)
            )
            assert aluminium is not None
            assert aluminium.status == "extracted"
            assert session.scalar(
                select(Article).where(Article.requested_url == COPPER_URL)
            ) is None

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
            assert job.id == saved_job_id
            assert job.status == "succeeded"
            assert job.attempts == 2
            articles = session.scalars(select(Article)).all()
            assert len(articles) == 2
            assert all(article.status == "extracted" for article in articles)
    finally:
        engine.dispose()


def test_invalid_feed_reaches_terminal_failure_after_final_attempt():
    engine, factory = _session_factory()
    try:
        with factory() as session:
            session.add(Source(name="Broken feed", url=FEED_URL))
            session.commit()

        def malformed_feed(url: str) -> FetchResponse:
            return _response(url, b"<rss><channel><item></channel>", "application/rss+xml")

        result = run_worker_cycle(
            factory,
            fetcher=malformed_feed,
            now=datetime(2025, 3, 20, 10, 7, tzinfo=UTC),
            max_attempts=1,
        )
        assert result.failed == 1
        with factory() as session:
            job = session.scalar(select(IngestionJob))
            assert job is not None
            assert job.status == "failed"
            assert job.attempts == 1
            assert job.last_error_type == "FeedParseError"
            assert session.scalar(select(Article)) is None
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


def test_expired_running_job_is_reclaimed_with_new_fencing_attempt():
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
                    scheduled_for=now - timedelta(minutes=15),
                    status="running",
                    attempts=1,
                    max_attempts=2,
                    available_at=now - timedelta(minutes=15),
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


def test_reaper_finalizes_expired_job_after_last_attempt():
    engine, factory = _session_factory()
    now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
    try:
        with factory() as session:
            source = Source(name="Reaper source", url="https://news.example/reaper")
            session.add(source)
            session.flush()
            session.add(
                IngestionJob(
                    source_id=source.id,
                    scheduled_for=now - timedelta(minutes=30),
                    status="running",
                    attempts=2,
                    max_attempts=2,
                    available_at=now - timedelta(minutes=30),
                    lease_expires_at=now - timedelta(seconds=1),
                )
            )
            session.commit()

        assert reap_expired_jobs(factory, now=now) == 1
        with factory() as session:
            job = session.scalar(select(IngestionJob))
            assert job is not None
            assert job.status == "failed"
            assert job.lease_expires_at is None
            assert job.finished_at == now
            assert job.last_error_type == "WorkerLeaseExpired"
        assert _claim_next_job(factory, now, 30) is None
    finally:
        engine.dispose()


def test_worker_stale_attempt_cannot_persist_article_after_reclaim():
    engine, factory = _session_factory()
    url = "https://news.example/direct/stale"
    now = datetime(2025, 3, 20, 10, 7, tzinfo=UTC)
    try:
        with factory() as session:
            source = Source(name="Stale source", url=url)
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

        def reclaim_then_fetch(requested_url: str) -> FetchResponse:
            with factory() as session:
                job = session.scalar(select(IngestionJob))
                assert job is not None
                job.status = "running"
                job.attempts = 2
                job.lease_expires_at = now + timedelta(minutes=10)
                session.commit()
            return _html_response(requested_url, "english_article.html")

        result = run_next_job(
            factory,
            fetcher=reclaim_then_fetch,
            now=now,
            lease_seconds=60,
        )
        assert result.status == "lease_lost"
        with factory() as session:
            job = session.scalar(select(IngestionJob))
            assert job is not None
            assert job.status == "running"
            assert job.attempts == 2
            assert session.scalar(select(Article)) is None
    finally:
        engine.dispose()

def test_article_skip_does_not_hide_conflicting_requested_url_and_alias():
    from metal_intelligence.worker_queue import _article_is_extracted

    engine, factory = _session_factory()
    requested_url = "https://news.example/ambiguous-entry"
    try:
        with factory() as session:
            source = Source(name="Identity conflict", url=FEED_URL)
            session.add(source)
            session.flush()
            requested_match = Article(
                source_id=source.id,
                requested_url=requested_url,
                url="https://news.example/final-a",
                extracted_text="A" * 150,
                status="extracted",
            )
            alias_target = Article(
                source_id=source.id,
                requested_url="https://news.example/original-b",
                url="https://news.example/final-b",
                extracted_text="B" * 150,
                status="extracted",
            )
            session.add_all([requested_match, alias_target])
            session.flush()
            session.add(
                ArticleUrlAlias(
                    article_id=alias_target.id,
                    requested_url=requested_url,
                )
            )
            session.commit()

        # دو Article متفاوت به یک URL ورودی اشاره می‌کنند؛ early-skip باید
        # اجازه دهد مرحلهٔ persist تعارض هویت را تشخیص دهد.
        assert _article_is_extracted(factory, requested_url) is False
    finally:
        engine.dispose()

