"""آزمون یکپارچگی Worker با منابع feed: دو دور، خطاها و سازگاری منبع صفحه."""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from metal_intelligence.db.base import Base
from metal_intelligence.fetching.http import (
    FetchError,
    FetchTimeoutError,
    HTTPStatusError,
    ResponseTooLargeError,
    UnsafeTargetError,
)
from metal_intelligence.models import Article, FeedEntry, FeedState, Reviewer, Source
from metal_intelligence.services.feeds import FeedPollError
from metal_intelligence.worker import run_once

FEED_URL = "https://news.example/feed.xml"
ARTICLE_URL = "https://news.example/copper-rally"

RSS_FULL = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Worker Feed</title>
<item>
  <title>Copper rally continues</title>
  <link>https://news.example/copper-rally</link>
  <guid>urn:item:1001</guid>
  <pubDate>Tue, 01 Dec 2026 08:00:00 +0330</pubDate>
</item>
<item>
  <title>Unsafe deep link</title>
  <link>http://169.254.169.254/latest/meta-data/</link>
  <guid>urn:item:1002</guid>
</item>
<item>
  <title>Guid-only story</title>
  <guid>urn:item:1003</guid>
</item>
</channel></rss>
"""

PAGE_HTML = (
    b"<html><head><title>Copper 2026</title>"
    b"<meta property='article:published_time' content='2026-12-01T08:00:00Z'>"
    b"</head><body><p>Copper demand increased.</p></body></html>"
)


@dataclass(frozen=True)
class FakeResponse:
    requested_url: str
    final_url: str
    status_code: int = 200
    headers: dict = None
    body: bytes = b""


class DispatchFetcher:
    """fetch جعلی: URL feed پاسخ feed می‌دهد، بقیه HTML مقاله."""

    def __init__(self, *, feed_response, page_body=PAGE_HTML, feed_headers=None):
        self.feed_response = feed_response
        self.page_body = page_body
        self.feed_headers = feed_headers or {}
        self.page_calls: list[str] = []
        self.calls: list[dict] = []

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if url == FEED_URL:
            return FakeResponse(
                requested_url=url,
                final_url=url,
                status_code=self.feed_response[0],
                headers={
                    "content-type": "application/rss+xml",
                    **self.feed_headers,
                    **dict(self.feed_response[1] or {}),
                },
                body=self.feed_response[2],
            )
        self.page_calls.append(url)
        return FakeResponse(
            requested_url=url,
            final_url=url,
            status_code=200,
            headers={"content-type": "text/html; charset=utf-8"},
            body=self.page_body,
        )


@pytest.fixture
def session_factory():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    finally:
        engine.dispose()


def _add_feed_source(
    session_factory,
    url=FEED_URL,
    *,
    kind="feed",
    enabled=True,
    order_key=0,
):
    # created_at صریح: دقت CURRENT_TIMESTAMP در SQLite ثانیه‌ای است و ترتیب
    # منابع هم‌ثانیه به id تصادفی وابسته می‌شود؛ ترتیب دور باید قطعی باشد.
    with session_factory() as session:
        source = Source(
            name=f"Source {url}",
            url=url,
            kind=kind,
            enabled=enabled,
            created_at=datetime(2026, 12, 1, 12, 0, order_key, tzinfo=UTC),
        )
        session.add(source)
        session.commit()
        return source.id


def _feed_response(status=200, headers=None, body=RSS_FULL):
    return (status, headers, body)


def test_feed_source_is_polled_and_articles_arrive_next_pass(session_factory):
    _add_feed_source(session_factory)
    fetcher = DispatchFetcher(feed_response=_feed_response())

    # دور اول: poll feed؛ منبع صفحه‌ای materialize می‌شود اما هنوز fetch نمی‌شود.
    first = run_once(session_factory, fetch=fetcher)
    assert first.feeds_polled == 1
    assert first.feed_entries_new == 3  # آیتم لینک مخرب هم entry دارد ولی منبع نمی‌سازد
    assert first.extracted == 0
    assert fetcher.page_calls == []

    with session_factory() as session:
        # لینک IP metadata هرگز materialize نشد.
        page_sources = [s for s in session.scalars(select(Source)) if s.kind == "page"]
        assert [s.url for s in page_sources] == [ARTICLE_URL]
        assert len(session.scalars(select(FeedEntry)).all()) == 3

    # دور دوم: منبع صفحه‌ای استاندارد پردازش می‌شود و مقاله ساخته می‌شود.
    second = run_once(session_factory, fetch=fetcher)
    assert second.extracted == 1
    assert second.feeds_polled == 1
    assert second.feed_entries_new == 0
    assert fetcher.page_calls == [ARTICLE_URL]

    with session_factory() as session:
        article = session.scalar(select(Article))
        assert article.url == ARTICLE_URL
        assert article.status == "extracted"
        assert article.review_status == "pending"
        assert article.published_at is not None


def test_feed_poll_is_idempotent_across_runs(session_factory):
    _add_feed_source(session_factory)
    fetcher = DispatchFetcher(feed_response=_feed_response())

    run_once(session_factory, fetch=fetcher)
    second = run_once(session_factory, fetch=fetcher)

    assert second.feed_entries_new == 0
    with session_factory() as session:
        assert len(session.scalars(select(FeedEntry)).all()) == 3
        page_sources = [s for s in session.scalars(select(Source)) if s.kind == "page"]
        assert len(page_sources) == 1


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (HTTPStatusError(500), "failed:HTTPStatusError"),
        (FetchTimeoutError("deadline"), "failed:FetchTimeoutError"),
        (ResponseTooLargeError("too big"), "failed:ResponseTooLargeError"),
        (UnsafeTargetError("private destination"), "failed:UnsafeTargetError"),
        (FeedPollError("bad feed response"), "failed:FeedPollError"),
    ],
)
def test_feed_fetch_failures_are_isolated_and_recorded(session_factory, error, expected_status):
    feed_id = _add_feed_source(session_factory)
    page_id = _add_feed_source(
        session_factory, "https://news.example/article", kind="page", order_key=1
    )

    calls: list[str] = []

    def failing_fetch(url, **kwargs):
        calls.append(url)
        if url == FEED_URL:
            raise error
        return FakeResponse(
            requested_url=url,
            final_url=url,
            headers={"content-type": "text/html; charset=utf-8"},
            body=PAGE_HTML,
        )

    summary = run_once(session_factory, fetch=failing_fetch)

    # منبع page بعد از شکست feed همچنان پردازش شده است.
    assert calls == [FEED_URL, "https://news.example/article"]
    assert summary.failed == 1
    assert summary.extracted == 1
    failed_outcome = next(o for o in summary.outcomes if not o.ok)
    assert failed_outcome.source_id == feed_id
    assert failed_outcome.error == type(error).__name__

    with session_factory() as session:
        state = session.get(FeedState, feed_id)
        assert state is not None
        assert state.last_status == expected_status
        assert state.last_error == type(error).__name__
        assert state.last_fetched_at is not None
        # منبع page سالم از مسیر عادی رفته و feed_state آن وجود ندارد.
        assert session.get(FeedState, page_id) is None


def test_feed_parse_failure_is_recorded_and_run_continues(session_factory):
    feed_id = _add_feed_source(session_factory)
    fetcher = DispatchFetcher(feed_response=_feed_response(body=b"<rss><channel>"))

    summary = run_once(session_factory, fetch=fetcher)

    assert summary.failed == 1
    failed_outcome = next(o for o in summary.outcomes if not o.ok)
    assert failed_outcome.source_id == feed_id
    assert failed_outcome.error == "FeedParseError"
    with session_factory() as session:
        state = session.get(FeedState, feed_id)
        assert state.last_status == "failed:FeedParseError"


def test_304_poll_updates_state_without_entries(session_factory):
    _add_feed_source(session_factory)

    # دور اول با ETag؛ دور دوم 304 با همان ETag پخش‌شده.
    fetcher = DispatchFetcher(
        feed_response=_feed_response(headers={"etag": '"v1"'}),
        feed_headers={},
    )
    run_once(session_factory, fetch=fetcher)
    second_fetcher = DispatchFetcher(
        feed_response=_feed_response(status=304, headers={}, body=b""),
    )
    second = run_once(session_factory, fetch=second_fetcher)

    assert second.feeds_polled == 1
    assert second.feed_entries_new == 0
    assert second_fetcher.calls[0]["if_none_match"] == '"v1"'


def test_disabled_feed_source_is_not_polled(session_factory):
    _add_feed_source(session_factory, enabled=False)
    fetcher = DispatchFetcher(feed_response=_feed_response())

    summary = run_once(session_factory, fetch=fetcher)

    assert summary.feeds_polled == 0
    assert summary.processed == 0


def test_page_sources_keep_default_kind_and_existing_behavior(session_factory):
    _add_feed_source(session_factory, "https://news.example/article", kind="page")
    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        return FakeResponse(
            requested_url=url,
            final_url=url + "/final",
            headers={"content-type": "text/html; charset=utf-8"},
            body=PAGE_HTML,
        )

    summary = run_once(session_factory, fetch=fake_fetch)

    assert summary.extracted == 1
    assert calls == ["https://news.example/article"]
    with session_factory() as session:
        source = session.scalar(select(Source))
        assert source.kind == "page"
        article = session.scalar(select(Article))
        assert article.requested_url == "https://news.example/article"
        assert article.url == "https://news.example/article/final"


def test_feed_item_for_existing_article_does_not_touch_review_state(session_factory):
    """آیتم feed با لینک مقالهٔ موجود: نه منبع جدید، نه تغییر وضعیت مقاله."""
    _add_feed_source(session_factory)
    fetcher = DispatchFetcher(feed_response=_feed_response())
    run_once(session_factory, fetch=fetcher)
    run_once(session_factory, fetch=fetcher)  # دور دوم: مقالهٔ صفحه ساخته شد

    with session_factory() as session:
        # شبیه‌سازی بازبینی ثبت‌شدهٔ کامل (CHECK attribution نیازمند بازبین است).
        reviewer = Reviewer(
            identity_provider="https://idp.example",
            subject="reviewer-1",
            display_name="Reviewer One",
        )
        session.add(reviewer)
        session.flush()
        article = session.scalar(select(Article))
        article.review_status = "approved"
        article.legal_basis = "licensed"
        article.reviewed_by = reviewer.id
        article.reviewed_at = datetime.now(UTC)
        session.commit()

    # poll دوباره: guid/لینک تکراری است؛ نباید مقاله یا review را دست بزند.
    third = run_once(session_factory, fetch=fetcher)
    assert third.feed_entries_new == 0

    with session_factory() as session:
        article = session.scalar(select(Article))
        assert article.review_status == "approved"
        assert article.legal_basis == "licensed"
        page_sources = [s for s in session.scalars(select(Source)) if s.kind == "page"]
        assert len(page_sources) == 1


def test_materialized_sources_respect_limit_and_order(session_factory):
    """limit فقط روی منابع ورودی اعمال می‌شود؛ منابع جدید دور بعد پردازش می‌شوند."""
    _add_feed_source(session_factory)
    _add_feed_source(
        session_factory, "https://news.example/first-article", kind="page", order_key=1
    )
    _add_feed_source(
        session_factory, "https://news.example/second-article", kind="page", order_key=2
    )

    fetcher = DispatchFetcher(feed_response=_feed_response())
    summary = run_once(session_factory, fetch=fetcher, limit=1)

    # فقط feed پردازش شد (اولین منبع)؛ دو منبع page در این دور پردازش نشدند.
    assert summary.feeds_polled == 1
    assert summary.extracted == 0
    assert fetcher.page_calls == []


def test_worker_run_summary_defaults_are_backward_compatible():
    from metal_intelligence.worker import SourceOutcome, WorkerRunSummary

    outcome = SourceOutcome(source_id=uuid.uuid4(), source_url="https://x.example/a", ok=True)
    summary = WorkerRunSummary(processed=1, extracted=1, failed=0, skipped=0)
    assert outcome.new_entries == 0
    assert outcome.article_id is None
    assert summary.feeds_polled == 0
    assert summary.feed_entries_new == 0


def test_worker_logs_only_source_id_and_error_class(session_factory, caplog):
    sensitive_url = "https://news.example/feed.xml?api_key=do-not-log&signature=private"
    feed_id = _add_feed_source(session_factory, sensitive_url)

    def failing_fetch(url, **kwargs):
        raise FetchError("do-not-log-exception")

    with caplog.at_level(logging.WARNING):
        summary = run_once(session_factory, fetch=failing_fetch)

    assert summary.failed == 1
    assert str(feed_id) in caplog.text
    assert "FetchError" in caplog.text
    assert "do-not-log" not in caplog.text
    assert "api_key" not in caplog.text
    assert "signature=private" not in caplog.text
