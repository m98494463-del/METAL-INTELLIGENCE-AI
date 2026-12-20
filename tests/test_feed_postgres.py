"""آزمون‌های هم‌زمانی Poll feed روی PostgreSQL واقعی."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, local
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

import metal_intelligence.services.feeds as feed_service
from metal_intelligence.fetching import FetchResponse
from metal_intelligence.models import FeedEntry, FeedState, Source
from metal_intelligence.services.feeds import poll_feed_source

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL is required for PostgreSQL feed concurrency tests",
)


def _poll_twice(factory, feed_id, feed_url: str, body: bytes):
    barrier = Barrier(2)

    def concurrent_fetch(url: str, **kwargs) -> FetchResponse:
        assert url == feed_url
        # هر دو Poll قبل از نوشتن، پاسخ یکسان را آماده می‌کنند تا race واقعی
        # بین بررسی Existing و درج Source/Entry/FeedState رخ دهد.
        barrier.wait(timeout=20)
        return FetchResponse(
            requested_url=url,
            final_url=url,
            status_code=200,
            headers={"content-type": "application/rss+xml", "etag": '"concurrent-v1"'},
            body=body,
        )

    def poll():
        with factory() as session:
            return poll_feed_source(
                session, source_id=feed_id, source_url=feed_url, fetch=concurrent_fetch
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        return list(executor.map(lambda _index: poll(), range(2)))


def test_concurrent_polls_persist_entries_and_page_sources_without_duplicates(monkeypatch) -> None:
    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_pre_ping=True)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    feed_url = f"https://example.com/feed-{uuid4()}.xml"
    article_urls = [
        f"https://example.com/article-{uuid4()}",
        f"https://example.com/article-{uuid4()}",
    ]
    feed_id = None
    body = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Concurrent feed</title>
    <item><guid>urn:concurrent:{uuid4()}</guid><link>{article_urls[0]}</link>
    <title>First article</title></item>
    <item><guid>urn:concurrent:{uuid4()}</guid><link>{article_urls[1]}</link>
    <title>Second article</title></item></channel></rss>
    """.encode()

    # هر دو نخ قبل از اولین upsert همگام می‌شوند؛ بنابراین یکی از آن‌ها
    # حتماً با قید یکتایی Source/Entry رقیب برخورد می‌کند، نه فقط با fetch هم‌زمان.
    original_upsert = feed_service._upsert_feed_entry
    first_upsert = Barrier(2)
    thread_state = local()

    def synchronized_upsert(*args, **kwargs):
        if not getattr(thread_state, "synchronized", False):
            thread_state.synchronized = True
            first_upsert.wait(timeout=20)
        return original_upsert(*args, **kwargs)

    monkeypatch.setattr(feed_service, "_upsert_feed_entry", synchronized_upsert)

    try:
        with factory() as session:
            feed = Source(name="Concurrent feed", url=feed_url, kind="feed")
            session.add(feed)
            session.commit()
            feed_id = feed.id

        results = _poll_twice(factory, feed_id, feed_url, body)

        assert sum(result.new_entries for result in results) == 2
        with factory() as session:
            entries = session.scalars(
                select(FeedEntry).where(FeedEntry.feed_source_id == feed_id)
            ).all()
            assert len(entries) == 2
            for article_url in article_urls:
                page_sources = session.scalars(
                    select(Source).where(Source.url == article_url)
                ).all()
                assert len(page_sources) == 1
                entry = next(item for item in entries if item.link == article_url)
                assert entry.materialized_source_id == page_sources[0].id
            state = session.get(FeedState, feed_id)
            assert state is not None
            assert state.etag == '"concurrent-v1"'
    finally:
        if feed_id is not None:
            with factory() as session:
                # حذف feed، entry/state مربوط به آن را cascade می‌کند؛ سپس
                # Sourceهای صفحه‌ای باقی‌مانده را بدون لمس داده‌های دیگر حذف می‌کنیم.
                session.execute(delete(Source).where(Source.id == feed_id))
                session.execute(delete(Source).where(Source.url.in_(article_urls)))
                session.commit()
        engine.dispose()


def test_concurrent_empty_polls_create_one_feed_state(monkeypatch) -> None:
    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_pre_ping=True)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    feed_url = f"https://example.com/empty-feed-{uuid4()}.xml"
    feed_id = None
    body = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Empty feed</title></channel></rss>
    """

    # در feed خالی، تنها نوشت نهایی FeedState است. هر دو نخ را درست قبل از
    # commit همگام می‌کنیم تا تعارض واقعی pk_feed_states تمرین شود.
    original_get_state = feed_service._get_or_new_state
    state_insert = Barrier(2)
    thread_state = local()

    def synchronized_get_state(session, source_id):
        state = original_get_state(session, source_id)
        thread_state.calls = getattr(thread_state, "calls", 0) + 1
        if thread_state.calls == 2:
            state_insert.wait(timeout=20)
        return state

    monkeypatch.setattr(feed_service, "_get_or_new_state", synchronized_get_state)

    try:
        with factory() as session:
            feed = Source(name="Empty concurrent feed", url=feed_url, kind="feed")
            session.add(feed)
            session.commit()
            feed_id = feed.id

        results = _poll_twice(factory, feed_id, feed_url, body)

        assert all(result.new_entries == 0 for result in results)
        with factory() as session:
            states = session.scalars(select(FeedState).where(FeedState.source_id == feed_id)).all()
            assert len(states) == 1
            assert states[0].etag == '"concurrent-v1"'
            assert (
                session.scalars(select(FeedEntry).where(FeedEntry.feed_source_id == feed_id)).all()
                == []
            )
    finally:
        if feed_id is not None:
            with factory() as session:
                session.execute(delete(Source).where(Source.id == feed_id))
                session.commit()
        engine.dispose()
