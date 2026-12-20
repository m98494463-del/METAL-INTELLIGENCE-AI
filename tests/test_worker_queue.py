"""آزمون صف پایدار روی معماری Feed و Worker فعلی."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import metal_intelligence.worker_queue as queue
from metal_intelligence.db.base import Base
from metal_intelligence.fetching import FetchError, FetchResponse
from metal_intelligence.models import Article, FeedEntry, FeedState, IngestionJob, Source
from metal_intelligence.worker_queue import (
    _claim_next_job,
    _commit_job_result,
    reap_expired_jobs,
    run_next_job,
    run_worker_cycle,
)

FEED_URL = "https://news.example/feed.xml"
ARTICLE_URL = "https://news.example/copper-rally"
NOW = datetime(2026, 12, 19, 10, 7, tzinfo=UTC)
HTML_PAGE = (
    b"<html><head><title>Copper 2026</title></head>"
    b"<body><p>Copper demand increased from the standard page.</p></body></html>"
)
RSS_BODY = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Metal feed</title>
<item><guid>urn:item:1</guid><link>https://news.example/copper-rally</link>
<title>Feed title</title><description>FEED_ONLY_SUMMARY_MUST_NOT_BECOME_ARTICLE</description>
</item></channel></rss>
"""


def _factory():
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


def _add_source(factory, url: str, *, kind: str = "page", enabled: bool = True) -> Source:
    with factory() as session:
        source = Source(name=f"Source {url}", url=url, kind=kind, enabled=enabled)
        session.add(source)
        session.commit()
        return source


def test_queue_page_uses_standard_worker_and_deduplicates_next_slot():
    engine, factory = _factory()
    try:
        source = _add_source(factory, ARTICLE_URL)
        calls: list[str] = []

        def fake_fetch(url: str, **_kwargs) -> FetchResponse:
            calls.append(url)
            return _response(url, HTML_PAGE, "text/html; charset=utf-8")

        first = run_worker_cycle(factory, fetcher=fake_fetch, now=NOW)
        assert first.enqueued == 1
        assert first.succeeded == 1
        assert first.failed == 0

        second = run_worker_cycle(factory, fetcher=fake_fetch, now=NOW + timedelta(minutes=16))
        assert second.enqueued == 1
        assert second.succeeded == 1
        assert calls == [ARTICLE_URL]

        with factory() as session:
            articles = session.scalars(select(Article)).all()
            assert len(articles) == 1
            assert articles[0].source_id == source.id
            assert articles[0].review_status == "pending"
            jobs = session.scalars(select(IngestionJob)).all()
            assert len(jobs) == 2
            assert all(job.status == "succeeded" for job in jobs)
    finally:
        engine.dispose()


def test_queue_feed_only_discovers_page_then_standard_pipeline_extracts():
    engine, factory = _factory()
    try:
        _add_source(factory, FEED_URL, kind="feed")
        page_calls: list[str] = []

        def fake_fetch(url: str, **_kwargs) -> FetchResponse:
            if url == FEED_URL:
                return _response(url, RSS_BODY, "application/rss+xml; charset=utf-8")
            page_calls.append(url)
            return _response(url, HTML_PAGE, "text/html; charset=utf-8")

        first = run_worker_cycle(factory, fetcher=fake_fetch, now=NOW)
        assert first.enqueued == 1
        assert first.succeeded == 1
        assert page_calls == []
        with factory() as session:
            assert len(session.scalars(select(FeedEntry)).all()) == 1
            assert len(session.scalars(select(Article)).all()) == 0
            page_source = session.scalar(select(Source).where(Source.url == ARTICLE_URL))
            assert page_source is not None
            assert page_source.kind == "page"

        second = run_worker_cycle(factory, fetcher=fake_fetch, now=NOW + timedelta(minutes=16))
        assert second.succeeded == 2
        assert page_calls == [ARTICLE_URL]
        with factory() as session:
            article = session.scalar(select(Article))
            assert article is not None
            assert article.url == ARTICLE_URL
            assert article.review_status == "pending"
            assert "standard page" in article.extracted_text
            assert "FEED_ONLY_SUMMARY_MUST_NOT_BECOME_ARTICLE" not in article.extracted_text
    finally:
        engine.dispose()


def test_queue_retry_reuses_job_and_stores_only_error_class():
    engine, factory = _factory()
    try:
        _add_source(factory, ARTICLE_URL)
        calls = 0

        def flaky_fetch(url: str, **_kwargs) -> FetchResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FetchError("private-token-must-not-be-persisted")
            return _response(url, HTML_PAGE, "text/html; charset=utf-8")

        first = run_worker_cycle(
            factory,
            fetcher=flaky_fetch,
            now=NOW,
            max_attempts=2,
            retry_base_seconds=30,
        )
        assert first.retried == 1
        assert first.failed == 0
        with factory() as session:
            job = session.scalar(select(IngestionJob))
            assert job is not None
            assert job.status == "pending"
            assert job.attempts == 1
            assert job.last_error_type == "FetchError"
            assert "private-token" not in (job.last_error_type or "")
            job_id = job.id

        second = run_worker_cycle(
            factory,
            fetcher=flaky_fetch,
            now=NOW + timedelta(seconds=31),
            max_attempts=2,
            retry_base_seconds=30,
        )
        assert second.enqueued == 0
        assert second.succeeded == 1
        with factory() as session:
            job = session.get(IngestionJob, job_id)
            assert job is not None
            assert job.status == "succeeded"
            assert job.attempts == 2
            assert len(session.scalars(select(Article)).all()) == 1
    finally:
        engine.dispose()


def test_queue_invalid_feed_reaches_terminal_failure_without_article():
    engine, factory = _factory()
    try:
        _add_source(factory, FEED_URL, kind="feed")

        def malformed_fetch(url: str, **_kwargs) -> FetchResponse:
            return _response(url, b"this is not xml at all", "application/rss+xml")

        result = run_worker_cycle(factory, fetcher=malformed_fetch, now=NOW, max_attempts=1)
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


def test_queue_disabled_source_is_not_enqueued_or_fetched():
    engine, factory = _factory()
    try:
        _add_source(factory, ARTICLE_URL, enabled=False)

        def unexpected_fetch(_url: str, **_kwargs) -> FetchResponse:
            raise AssertionError("disabled source must not be fetched")

        result = run_worker_cycle(factory, fetcher=unexpected_fetch, now=NOW)
        assert result.enqueued == 0
        assert result.succeeded == 0
        assert result.failed == 0
    finally:
        engine.dispose()


def test_expired_lease_is_reclaimed_and_last_attempt_is_reaped():
    engine, factory = _factory()
    try:
        source = _add_source(factory, ARTICLE_URL)
        with factory() as session:
            session.add(
                IngestionJob(
                    source_id=source.id,
                    scheduled_for=NOW - timedelta(minutes=15),
                    status="running",
                    attempts=1,
                    max_attempts=2,
                    available_at=NOW - timedelta(minutes=15),
                    lease_expires_at=NOW - timedelta(seconds=1),
                )
            )
            session.commit()

        assert reap_expired_jobs(factory, now=NOW) == 0
        claimed = _claim_next_job(factory, NOW, lease_seconds=60)
        assert claimed is not None
        assert claimed[2] == 2

        with factory() as session:
            job = session.get(IngestionJob, claimed[0])
            assert job is not None
            job.lease_expires_at = NOW - timedelta(seconds=1)
            session.commit()

        assert reap_expired_jobs(factory, now=NOW) == 1
        with factory() as session:
            job = session.get(IngestionJob, claimed[0])
            assert job is not None
            assert job.status == "failed"
            assert job.lease_expires_at is None
            assert job.last_error_type == "WorkerLeaseExpired"
        assert _claim_next_job(factory, NOW, lease_seconds=60) is None
    finally:
        engine.dispose()


def test_stale_attempt_cannot_persist_article_after_reclaim(tmp_path, monkeypatch):
    database = tmp_path / "queue-fencing.sqlite"
    engine = create_engine(f"sqlite+pysqlite:///{database.as_posix()}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(queue._LeaseHeartbeat, "start", lambda _self: None)
    try:
        source = _add_source(factory, ARTICLE_URL)
        with factory() as session:
            session.add(
                IngestionJob(
                    source_id=source.id,
                    scheduled_for=NOW,
                    available_at=NOW,
                )
            )
            session.commit()

        def reclaim_then_fetch(url: str, **_kwargs) -> FetchResponse:
            with factory() as session:
                job = session.scalar(select(IngestionJob))
                assert job is not None
                job.status = "running"
                job.attempts = 2
                job.lease_expires_at = NOW + timedelta(minutes=10)
                session.commit()
            return _response(url, HTML_PAGE, "text/html; charset=utf-8")

        result = run_next_job(factory, fetcher=reclaim_then_fetch, now=NOW, lease_seconds=60)
        assert result.status == "lease_lost"
        with factory() as session:
            job = session.scalar(select(IngestionJob))
            assert job is not None
            assert job.attempts == 2
            assert session.scalar(select(Article)) is None
    finally:
        engine.dispose()


def test_stale_feed_attempt_cannot_persist_entries_or_validators(tmp_path, monkeypatch):
    database = tmp_path / "queue-feed-fencing.sqlite"
    engine = create_engine(f"sqlite+pysqlite:///{database.as_posix()}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(queue._LeaseHeartbeat, "start", lambda _self: None)
    try:
        source = _add_source(factory, FEED_URL, kind="feed")
        with factory() as session:
            session.add(FeedState(source_id=source.id, etag='"old-validator"'))
            session.add(
                IngestionJob(
                    source_id=source.id,
                    scheduled_for=NOW,
                    available_at=NOW,
                )
            )
            session.commit()

        def reclaim_then_fetch(url: str, **_kwargs) -> FetchResponse:
            with factory() as session:
                job = session.scalar(select(IngestionJob))
                assert job is not None
                job.status = "running"
                job.attempts = 2
                job.lease_expires_at = NOW + timedelta(minutes=10)
                session.commit()
            response = _response(url, RSS_BODY, "application/rss+xml")
            return FetchResponse(
                requested_url=response.requested_url,
                final_url=response.final_url,
                status_code=200,
                headers={"content-type": "application/rss+xml", "etag": '"new-validator"'},
                body=response.body,
            )

        result = run_next_job(factory, fetcher=reclaim_then_fetch, now=NOW, lease_seconds=60)
        assert result.status == "lease_lost"
        with factory() as session:
            assert session.scalars(select(FeedEntry)).all() == []
            state = session.get(FeedState, source.id)
            assert state is not None
            assert state.etag == '"old-validator"'
    finally:
        engine.dispose()


def test_queue_migration_is_the_single_child_of_feed_revision():
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = Path(__file__).parents[1]
    config = Config()
    config.set_main_option("script_location", str(root / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["20261220_0009"]
    revision = scripts.get_revision("20261219_0005")
    assert revision is not None
    assert revision.down_revision == "20261218_0005"
    ai_revision = scripts.get_revision("20261220_0006")
    assert ai_revision is not None
    assert ai_revision.down_revision == "20261219_0005"


def test_job_timestamps_must_be_timezone_aware():
    engine, factory = _factory()
    try:
        source = _add_source(factory, ARTICLE_URL)
        with factory() as session, pytest.raises(ValueError):
            session.add(
                IngestionJob(
                    source_id=source.id,
                    scheduled_for=datetime(2026, 12, 19, 10, 7),
                )
            )
            session.commit()
    finally:
        engine.dispose()


def test_worker_cycle_uses_fresh_time_for_each_claim(monkeypatch):
    engine, factory = _factory()
    clock_value = 1000.0
    monkeypatch.setattr(queue.time, "monotonic", lambda: clock_value)
    real_run_next_job = queue.run_next_job
    calls = 0
    observed_leases = []
    try:
        _add_source(factory, ARTICLE_URL)
        _add_source(factory, "https://news.example/second-article")

        def fake_fetch(url: str, **_kwargs) -> FetchResponse:
            with factory() as session:
                job = session.scalar(select(IngestionJob).where(IngestionJob.status == "running"))
                assert job is not None
                observed_leases.append(job.lease_expires_at)
            return _response(url, HTML_PAGE, "text/html; charset=utf-8")

        def advance_after_first_job(*args, **kwargs):
            nonlocal calls, clock_value
            result = real_run_next_job(*args, **kwargs)
            calls += 1
            if calls == 1:
                # Simulate a cycle that outlives the lease before the next claim.
                clock_value += 120
            return result

        monkeypatch.setattr(queue, "run_next_job", advance_after_first_job)
        result = run_worker_cycle(
            factory,
            fetcher=fake_fetch,
            now=NOW,
            lease_seconds=60,
            max_jobs=2,
        )

        assert result.succeeded == 2
        assert len(observed_leases) == 2
        second_lease = observed_leases[-1]
        if second_lease.tzinfo is None:
            second_lease = second_lease.replace(tzinfo=UTC)
        assert second_lease == NOW + timedelta(seconds=180)
    finally:
        engine.dispose()


def test_commit_result_rechecks_lease_after_acquiring_lock():
    engine, factory = _factory()
    try:
        source = _add_source(factory, ARTICLE_URL)
        with factory() as session:
            job = IngestionJob(
                source_id=source.id,
                scheduled_for=NOW,
                status="running",
                attempts=1,
                max_attempts=2,
                available_at=NOW,
                lease_expires_at=NOW + timedelta(seconds=60),
            )
            session.add(job)
            session.commit()
            job_id = job.id

        result = _commit_job_result(
            factory,
            job_id,
            1,
            error_type=None,
            extracted_count=0,
            current=NOW,
            retry_base_seconds=30,
            retry_max_seconds=3600,
            current_factory=lambda: NOW + timedelta(seconds=61),
        )

        assert result.status == "lease_lost"
        with factory() as session:
            job = session.get(IngestionJob, job_id)
            assert job is not None
            assert job.status == "running"
            assert job.attempts == 1
    finally:
        engine.dispose()
