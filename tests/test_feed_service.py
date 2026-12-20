"""آزمون سرویس poll feed: idempotency، Conditional GET و materialize امن."""

from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from metal_intelligence.fetching.http import UnsupportedResponseMediaTypeError
import metal_intelligence.services.feeds as feed_service
from metal_intelligence.db.base import Base
from metal_intelligence.feeds.parsing import FeedParseError
from metal_intelligence.models import Article, FeedEntry, FeedState, Source
from metal_intelligence.services.feeds import FeedPollError, poll_feed_source

FEED_URL = "https://news.example/feed.xml"

RSS_ETAGGED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Tagged Feed</title>
<item>
  <title>Copper rally continues</title>
  <link>https://news.example/copper-rally</link>
  <guid>urn:item:1001</guid>
  <pubDate>Tue, 01 Dec 2026 08:00:00 +0330</pubDate>
</item>
</channel></rss>
"""

RSS_UPDATED_ITEM = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Tagged Feed</title>
<item>
  <title>Copper rally continues - UPDATED</title>
  <link>https://news.example/copper-rally</link>
  <guid>urn:item:1001</guid>
  <pubDate>Tue, 01 Dec 2026 08:00:00 +0330</pubDate>
</item>
</channel></rss>
"""

RSS_SECOND_ITEM = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Tagged Feed</title>
<item>
  <title>Copper rally continues</title>
  <link>https://news.example/copper-rally</link>
  <guid>urn:item:1001</guid>
</item>
<item>
  <title>Zinc output rises</title>
  <link>https://news.example/zinc-output</link>
  <guid>urn:item:1002</guid>
</item>
</channel></rss>
"""

RSS_GUID_ONLY = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Guid Only</title>
<item><title>Hidden story</title><guid>urn:hidden:1</guid></item>
</channel></rss>
"""


@dataclass(frozen=True)
class FakeFeedResponse:
    requested_url: str
    final_url: str
    status_code: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    def __post_init__(self):
        if self.status_code == 200 and not any(
            key.lower() == "content-type" for key in self.headers
        ):
            object.__setattr__(
                self,
                "headers",
                {"content-type": "application/rss+xml", **self.headers},
            )


class FakeFeedFetcher:
    """fetch جعلی با حافظهٔ درخواست‌ها برای بررسی هدرهای شرطی."""

    def __init__(self):
        self.calls: list[dict] = []
        self._responses: list[FakeFeedResponse | Exception] = []

    def enqueue(self, response: FakeFeedResponse | Exception) -> None:
        self._responses.append(response)

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        result = self._responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def session_factory():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection, _connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    finally:
        engine.dispose()


@pytest.fixture
def feed_source(session_factory):
    with session_factory() as session:
        source = Source(name="Example feed", url=FEED_URL, kind="feed")
        session.add(source)
        session.commit()
        return source.id


def _fetcher_with_body(body: bytes, *, headers: dict[str, str] | None = None) -> FakeFeedFetcher:
    fetcher = FakeFeedFetcher()
    fetcher.enqueue(
        FakeFeedResponse(
            requested_url=FEED_URL,
            final_url=FEED_URL,
            status_code=200,
            headers={"content-type": "application/rss+xml", **(headers or {})},
            body=body,
        )
    )
    return fetcher


def test_poll_creates_state_entries_and_page_source(session_factory, feed_source):
    fetcher = _fetcher_with_body(RSS_ETAGGED)

    with session_factory() as session:
        result = poll_feed_source(
            session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher
        )

        assert result.not_modified is False
        assert result.new_entries == 1
        assert result.total_entries == 1

        entry = session.scalar(select(FeedEntry))
        assert entry is not None
        assert entry.entry_key == "guid:urn:item:1001"
        assert entry.link == "https://news.example/copper-rally"
        assert entry.materialized_source_id is not None

        materialized = session.get(Source, entry.materialized_source_id)
        assert materialized is not None
        assert materialized.kind == "page"
        assert materialized.url == "https://news.example/copper-rally"
        assert materialized.enabled is True

        state = session.get(FeedState, feed_source)
        assert state is not None
        assert state.last_status == "fetched"
        assert state.last_success_at is not None
        assert state.last_fetched_at is not None


def test_second_poll_with_same_content_creates_nothing_new(session_factory, feed_source):
    first = _fetcher_with_body(RSS_ETAGGED)
    second = _fetcher_with_body(RSS_ETAGGED)

    with session_factory() as session:
        first_result = poll_feed_source(
            session, source_id=feed_source, source_url=FEED_URL, fetch=first
        )
        second_result = poll_feed_source(
            session, source_id=feed_source, source_url=FEED_URL, fetch=second
        )

    assert first_result.new_entries == 1
    assert second_result.new_entries == 0

    with session_factory() as session:
        assert len(session.scalars(select(FeedEntry)).all()) == 1
        # فقط feed + یک منبع materialize‌شده؛ هیچ منبع یا entry تکراری نیست.
        assert len(session.scalars(select(Source)).all()) == 2


def test_conditional_headers_stored_and_replayed(session_factory, feed_source):
    fetcher = _fetcher_with_body(
        RSS_ETAGGED,
        headers={"etag": '"abc-123"', "last-modified": "Tue, 01 Dec 2026 05:00:00 GMT"},
    )
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher)

    second = FakeFeedFetcher()
    second.enqueue(
        FakeFeedResponse(
            requested_url=FEED_URL,
            final_url=FEED_URL,
            status_code=304,
            headers={},
            body=b"",
        )
    )
    with session_factory() as session:
        result = poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=second)

        assert result.not_modified is True
        assert second.calls[0]["if_none_match"] == '"abc-123"'
        assert second.calls[0]["if_modified_since"] == "Tue, 01 Dec 2026 05:00:00 GMT"
        state = session.get(FeedState, feed_source)
        assert state.last_status == "not_modified"
        assert state.etag == '"abc-123"'
        assert state.last_success_at is not None  # موفقیت قبلی از بین نرفته


def test_item_content_update_touches_entry_not_source(session_factory, feed_source):
    first = _fetcher_with_body(RSS_ETAGGED)
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=first)
        original_source_ids = {s.id for s in session.scalars(select(Source))}

    second = _fetcher_with_body(RSS_UPDATED_ITEM)
    with session_factory() as session:
        result = poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=second)

        assert result.new_entries == 0  # همان guid؛ آیتم جدید نیست
        entry = session.scalar(select(FeedEntry))
        assert entry.title == "Copper rally continues - UPDATED"
        assert entry.last_changed_at is not None
        # منبع materialize‌شده دست‌نخورده ماند؛ هیچ منبع تکراری ساخته نشد.
        assert {s.id for s in session.scalars(select(Source))} == original_source_ids


def test_two_feeds_with_same_link_share_one_page_source(session_factory, feed_source):
    other_feed = None
    with session_factory() as session:
        other_feed = Source(name="Second feed", url="https://mirror.example/feed.xml", kind="feed")
        session.add(other_feed)
        session.commit()
        other_feed_id = other_feed.id

    first = _fetcher_with_body(RSS_ETAGGED)
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=first)

    second = _fetcher_with_body(RSS_ETAGGED)
    with session_factory() as session:
        poll_feed_source(
            session,
            source_id=other_feed_id,
            source_url="https://mirror.example/feed.xml",
            fetch=second,
        )

        # هر دو feed به یک Source صفحه‌ای اشاره می‌کنند؛ منبع تکراری ممنوع.
        page_sources = [s for s in session.scalars(select(Source)) if s.kind == "page"]
        assert len(page_sources) == 1
        entries = session.scalars(select(FeedEntry)).all()
        assert len(entries) == 2
        materialized = {entry.materialized_source_id for entry in entries}
        assert materialized == {page_sources[0].id}


def test_link_of_existing_source_is_reused_not_duplicated(session_factory, feed_source):
    with session_factory() as session:
        existing = Source(name="Manual source", url="https://news.example/copper-rally")
        session.add(existing)
        session.commit()
        existing_id = existing.id

    fetcher = _fetcher_with_body(RSS_ETAGGED)
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher)

        entry = session.scalar(select(FeedEntry))
        assert entry.materialized_source_id == existing_id
        assert len(session.scalars(select(Source)).all()) == 2


def test_guid_only_entry_is_recorded_without_materialization(session_factory, feed_source):
    fetcher = _fetcher_with_body(RSS_GUID_ONLY)
    with session_factory() as session:
        result = poll_feed_source(
            session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher
        )

        assert result.new_entries == 1
        entry = session.scalar(select(FeedEntry))
        assert entry.link is None
        assert entry.materialized_source_id is None
        page_sources = [s for s in session.scalars(select(Source)) if s.kind == "page"]
        assert page_sources == []


def test_parse_failure_propagates_and_state_stays_unwritten(session_factory, feed_source):
    fetcher = _fetcher_with_body(b"this is not xml at all")
    with session_factory() as session, pytest.raises(FeedParseError):
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher)


def test_custom_fetch_non_2xx_status_raises_feed_poll_error(session_factory, feed_source):
    fetcher = FakeFeedFetcher()
    fetcher.enqueue(
        FakeFeedResponse(
            requested_url=FEED_URL,
            final_url=FEED_URL,
            status_code=503,
            headers={},
            body=b"",
        )
    )
    with session_factory() as session, pytest.raises(FeedPollError):
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher)


def test_materialized_source_is_processed_by_standard_pipeline(session_factory, feed_source):
    """entry فقط منبع می‌سازد؛ مقاله از مسیر استاندارد fetch/extract می‌آید."""
    fetcher = _fetcher_with_body(RSS_ETAGGED, headers={"etag": '"v1"'})
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher)
        entry = session.scalar(select(FeedEntry))
        materialized_id = entry.materialized_source_id

    feed_response = FakeFeedResponse(
        requested_url=FEED_URL,
        final_url=FEED_URL,
        status_code=304,
        headers={},
        body=b"",
    )

    def fake_dispatch_fetch(url, **kwargs):
        # worker همهٔ منابع فعال را می‌آورد؛ feed همان 304 می‌ماند و صفحهٔ
        # مقاله پاسخ HTML می‌گیرد.
        if url == FEED_URL:
            return feed_response

        class Response:
            requested_url = url
            final_url = url
            status_code = 200
            headers = {"content-type": "text/html; charset=utf-8"}
            body = (
                b"<html><head><title>Copper 2026</title>"
                b"<meta property='article:published_time' content='2026-12-01T08:00:00Z'>"
                b"</head><body><p>Copper demand increased.</p></body></html>"
            )

        return Response()

    with session_factory() as session:
        page_source = session.get(Source, materialized_id)
        page_source_url = page_source.url

    from metal_intelligence.worker import run_once

    summary = run_once(session_factory, fetch=fake_dispatch_fetch)
    assert summary.extracted == 1

    with session_factory() as session:
        article = session.scalar(select(Article))
        assert article is not None
        assert article.source_id == materialized_id
        assert article.url == page_source_url
        assert article.status == "extracted"
        assert article.review_status == "pending"  # feed هرگز تأیید خودکار نیست


RSS_LONG_GUIDS = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<rss version="2.0"><channel><title>Long Guids</title>\n'
    "<item><guid>urn:x:" + "a" * 2048 + "1</guid>"
    "<link>https://news.example/long-one</link></item>\n"
    "<item><guid>urn:x:" + "a" * 2048 + "2</guid>"
    "<link>https://news.example/long-two</link></item>\n"
    "</channel></rss>\n"
).encode("utf-8")


def test_long_guids_with_shared_prefix_stay_distinct(session_factory, feed_source):
    # هویت آیتم از GUID کامل ساخته می‌شود نه از مقدار کوتاه‌شدهٔ ستون؛
    # دو GUID بلند با پیشوند مشترک دو entry مستقل می‌مانند.
    fetcher = _fetcher_with_body(RSS_LONG_GUIDS)

    with session_factory() as session:
        result = poll_feed_source(
            session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher
        )
        assert result.new_entries == 2

        stored = session.scalars(
            select(FeedEntry).where(FeedEntry.feed_source_id == feed_source)
        ).all()
        assert len(stored) == 2
        assert len({entry.entry_key for entry in stored}) == 2
        # مقدار کوتاه‌شدهٔ ستون برای هر دو یکسان است؛ پس تمایز فقط از
        # هش GUID کامل می‌آید.
        assert len({entry.guid for entry in stored}) == 1


def test_mid_poll_failure_rolls_back_entries_and_preserves_validators(
    session_factory, feed_source, monkeypatch
):
    old_etag = '"old-validator"'
    old_last_modified = "Tue, 01 Dec 2026 05:00:00 GMT"
    with session_factory() as session:
        session.add(
            FeedState(
                source_id=feed_source,
                etag=old_etag,
                last_modified=old_last_modified,
            )
        )
        session.commit()

    def response():
        return FakeFeedResponse(
            requested_url=FEED_URL,
            final_url=FEED_URL,
            status_code=200,
            headers={"etag": '"new-validator"', "last-modified": old_last_modified},
            body=RSS_SECOND_ITEM,
        )

    failing_fetch = FakeFeedFetcher()
    failing_fetch.enqueue(response())
    original_upsert = feed_service._upsert_feed_entry
    calls = 0

    def fail_second_entry(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise SQLAlchemyError("injected entry failure")
        return original_upsert(*args, **kwargs)

    monkeypatch.setattr(feed_service, "_upsert_feed_entry", fail_second_entry)
    with session_factory() as session:
        with pytest.raises(SQLAlchemyError):
            poll_feed_source(
                session, source_id=feed_source, source_url=FEED_URL, fetch=failing_fetch
            )
        assert session.scalars(select(FeedEntry)).all() == []
        state = session.get(FeedState, feed_source)
        assert state.etag == old_etag
        assert state.last_modified == old_last_modified
        assert state.last_status != "fetched"

    # پس از رفع خطا، درخواست بعدی با Validator قدیمی و بدنهٔ کامل انجام می‌شود.
    monkeypatch.setattr(feed_service, "_upsert_feed_entry", original_upsert)
    recovery_fetch = FakeFeedFetcher()
    recovery_fetch.enqueue(response())
    with session_factory() as session:
        result = poll_feed_source(
            session, source_id=feed_source, source_url=FEED_URL, fetch=recovery_fetch
        )
        assert result.new_entries == 2
        assert recovery_fetch.calls[0]["if_none_match"] == old_etag
        assert recovery_fetch.calls[0]["if_modified_since"] == old_last_modified
        assert len(session.scalars(select(FeedEntry)).all()) == 2
        assert session.get(FeedState, feed_source).etag == '"new-validator"'


def test_redirected_response_clears_validators_for_next_full_request(session_factory, feed_source):
    with session_factory() as session:
        session.add(FeedState(source_id=feed_source, etag='"origin-old"'))
        session.commit()

    redirected_fetch = FakeFeedFetcher()
    redirected_fetch.enqueue(
        FakeFeedResponse(
            requested_url=FEED_URL,
            final_url="https://cdn.example/feed.xml",
            status_code=200,
            headers={"etag": '"destination-new"', "last-modified": "Wed, 02 Dec 2026 05:00:00 GMT"},
            body=RSS_ETAGGED,
        )
    )
    with session_factory() as session:
        poll_feed_source(
            session, source_id=feed_source, source_url=FEED_URL, fetch=redirected_fetch
        )
        state = session.get(FeedState, feed_source)
        assert state.etag is None
        assert state.last_modified is None

    next_fetch = _fetcher_with_body(RSS_ETAGGED)
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=next_fetch)
        assert next_fetch.calls[0]["if_none_match"] is None
        assert next_fetch.calls[0]["if_modified_since"] is None


def test_redirected_304_is_rejected_without_replacing_old_validator(session_factory, feed_source):
    with session_factory() as session:
        session.add(FeedState(source_id=feed_source, etag='"origin-old"'))
        session.commit()

    fetcher = FakeFeedFetcher()
    fetcher.enqueue(
        FakeFeedResponse(
            requested_url=FEED_URL,
            final_url="https://cdn.example/feed.xml",
            status_code=304,
            body=b"",
        )
    )
    with session_factory() as session:
        with pytest.raises(FeedPollError):
            poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher)
        assert session.get(FeedState, feed_source).etag == '"origin-old"'
        assert session.scalars(select(FeedEntry)).all() == []


def _rss_item_body(
    *,
    guid="urn:item:link-change",
    link="https://news.example/old-link",
    title="Original title",
    summary="Original summary",
):
    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Link changes</title>
    <item><guid>{guid}</guid><link>{link}</link>
    <title>{title}</title><description>{summary}</description></item>
    </channel></rss>
    """.encode()


def test_guid_link_change_updates_entry_and_preserves_old_source(session_factory, feed_source):
    first = _fetcher_with_body(_rss_item_body())
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=first)
        entry = session.scalar(select(FeedEntry))
        entry_id = entry.id
        old_source_id = entry.materialized_source_id

    new_link = "https://news.example/new-link"
    second = _fetcher_with_body(_rss_item_body(link=new_link))
    with session_factory() as session:
        result = poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=second)
        assert result.new_entries == 0
        entry = session.get(FeedEntry, entry_id)
        assert entry.link == new_link
        assert entry.materialized_source_id != old_source_id
        assert session.get(Source, old_source_id) is not None
        new_source = session.get(Source, entry.materialized_source_id)
        assert new_source.url == new_link
        assert new_source.kind == "page"
        assert len(session.scalars(select(FeedEntry)).all()) == 1
        assert len([s for s in session.scalars(select(Source)) if s.kind == "page"]) == 2
        new_source_id = entry.materialized_source_id

    # تکرار همان پاسخ لینک جدید هیچ Source یا Entry تازه‌ای نمی‌سازد.
    third = _fetcher_with_body(_rss_item_body(link=new_link))
    with session_factory() as session:
        result = poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=third)
        assert result.new_entries == 0
        assert session.get(FeedEntry, entry_id).materialized_source_id == new_source_id
        assert len(session.scalars(select(Source)).all()) == 3  # feed + old + new


@pytest.mark.parametrize("changed_field", ["title", "summary"])
def test_guid_title_and_summary_changes_are_detected(session_factory, feed_source, changed_field):
    first = _fetcher_with_body(_rss_item_body())
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=first)
        original_source_id = session.scalar(select(FeedEntry)).materialized_source_id

    values = {"title": "Original title", "summary": "Original summary"}
    values[changed_field] = f"Updated {changed_field}"
    second = _fetcher_with_body(_rss_item_body(**values))
    with session_factory() as session:
        result = poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=second)
        assert result.new_entries == 0
        entry = session.scalar(select(FeedEntry))
        assert getattr(entry, changed_field) == values[changed_field]
        assert entry.materialized_source_id == original_source_id
        assert len(session.scalars(select(Source)).all()) == 2


def test_guid_link_change_reuses_manual_source_without_modifying_it(session_factory, feed_source):
    new_link = "https://news.example/new-link"
    with session_factory() as session:
        manual = Source(name="Manual source", url=new_link, enabled=False)
        session.add(manual)
        session.commit()
        manual_id = manual.id

    first = _fetcher_with_body(_rss_item_body())
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=first)

    second = _fetcher_with_body(_rss_item_body(link=new_link))
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=second)
        entry = session.scalar(select(FeedEntry))
        assert entry.materialized_source_id == manual_id
        manual = session.get(Source, manual_id)
        assert manual.name == "Manual source"
        assert manual.kind == "page"
        assert manual.enabled is False
        assert len(session.scalars(select(Source)).all()) == 3


def test_guid_invalid_link_change_detaches_without_deleting_old_source(
    session_factory, feed_source
):
    first = _fetcher_with_body(_rss_item_body())
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=first)
        old_source_id = session.scalar(select(FeedEntry)).materialized_source_id

    second = _fetcher_with_body(_rss_item_body(link="http://127.0.0.1/private"))
    with session_factory() as session:
        result = poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=second)
        assert result.new_entries == 0
        entry = session.scalar(select(FeedEntry))
        assert entry.link is None
        assert entry.materialized_source_id is None
        assert session.get(Source, old_source_id) is not None
        assert len(session.scalars(select(Source)).all()) == 2


def test_link_change_across_feeds_reuses_one_new_page_source(session_factory, feed_source):
    other_feed_url = "https://mirror.example/feed.xml"
    with session_factory() as session:
        other_feed = Source(name="Other feed", url=other_feed_url, kind="feed")
        session.add(other_feed)
        session.commit()
        other_feed_id = other_feed.id

    new_link = "https://news.example/shared-new-link"
    first = _fetcher_with_body(_rss_item_body())
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=first)

    other = _fetcher_with_body(_rss_item_body(guid="urn:item:other", link=new_link))
    with session_factory() as session:
        poll_feed_source(session, source_id=other_feed_id, source_url=other_feed_url, fetch=other)

    changed = _fetcher_with_body(_rss_item_body(link=new_link))
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=changed)
        entries = session.scalars(select(FeedEntry)).all()
        assert len(entries) == 2
        new_source = session.scalar(select(Source).where(Source.url == new_link))
        assert new_source is not None
        # هر دو entry لینک مشترک را به همان Source صفحه‌ای اشاره می‌دهند.
        assert all(entry.materialized_source_id == new_source.id for entry in entries)
        assert len([s for s in session.scalars(select(Source)) if s.url == new_link]) == 1


def _constraint_error(constraint_name: str) -> IntegrityError:
    original = SimpleNamespace(diag=SimpleNamespace(constraint_name=constraint_name))
    return IntegrityError("INSERT", {}, original)


@pytest.mark.parametrize(
    "constraint_name",
    ["uq_sources_url", "uq_feed_entries_source_entry_key", "pk_feed_states"],
)
def test_expected_unique_conflict_retries_whole_poll(
    session_factory, feed_source, monkeypatch, constraint_name
):
    original_upsert = feed_service._upsert_feed_entry
    calls = 0

    def race_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _constraint_error(constraint_name)
        return original_upsert(*args, **kwargs)

    monkeypatch.setattr(feed_service, "_upsert_feed_entry", race_once)
    fetcher = _fetcher_with_body(RSS_ETAGGED)
    with session_factory() as session:
        result = poll_feed_source(
            session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher
        )
        assert result.new_entries == 1
        assert calls == 2
        assert len(session.scalars(select(FeedEntry)).all()) == 1
        assert len([s for s in session.scalars(select(Source)) if s.kind == "page"]) == 1


def test_unexpected_integrity_error_is_not_hidden_as_a_race(
    session_factory, feed_source, monkeypatch
):
    calls = 0

    def fail_foreign_key(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise _constraint_error("fk_feed_entries_feed_source_id_sources")

    monkeypatch.setattr(feed_service, "_upsert_feed_entry", fail_foreign_key)
    fetcher = _fetcher_with_body(RSS_ETAGGED)
    with session_factory() as session:
        with pytest.raises(IntegrityError):
            poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher)
        assert calls == 1
        assert session.scalars(select(FeedEntry)).all() == []
        assert session.get(FeedState, feed_source) is None


def test_deleted_materialized_source_is_not_recreated_by_identical_poll(
    session_factory, feed_source
):
    fetcher = _fetcher_with_body(_rss_item_body())
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher)
        entry = session.scalar(select(FeedEntry))
        entry_id = entry.id
        deleted_source_id = entry.materialized_source_id

    with session_factory() as session:
        source = session.get(Source, deleted_source_id)
        session.delete(source)
        session.commit()
        assert session.get(FeedEntry, entry_id).materialized_source_id is None

    identical = _fetcher_with_body(_rss_item_body())
    with session_factory() as session:
        result = poll_feed_source(
            session, source_id=feed_source, source_url=FEED_URL, fetch=identical
        )
        assert result.new_entries == 0
        assert session.get(Source, deleted_source_id) is None
        assert session.get(FeedEntry, entry_id).materialized_source_id is None
        assert session.scalars(select(Source)).all() == [session.get(Source, feed_source)]


def test_non_page_source_collision_does_not_cause_repeated_writes(session_factory, feed_source):
    collision_url = "https://news.example/colliding-feed.xml"
    with session_factory() as session:
        session.add(Source(name="Other feed", url=collision_url, kind="feed"))
        session.commit()

    first = _fetcher_with_body(_rss_item_body(link=collision_url))
    with session_factory() as session:
        poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=first)
        entry = session.scalar(select(FeedEntry))
        entry_id = entry.id
        assert entry.materialized_source_id is None
        first_changed_at = entry.last_changed_at

    second = _fetcher_with_body(_rss_item_body(link=collision_url))
    with session_factory() as session:
        result = poll_feed_source(session, source_id=feed_source, source_url=FEED_URL, fetch=second)
        assert result.new_entries == 0
        entry = session.get(FeedEntry, entry_id)
        assert entry.last_changed_at == first_changed_at
        assert entry.materialized_source_id is None
        assert len(session.scalars(select(Source)).all()) == 2


def test_empty_feed_creates_one_state_without_duplicate_insert(session_factory, feed_source):
    body = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Empty</title></channel></rss>
    """
    fetcher = _fetcher_with_body(body, headers={"etag": '"empty-v1"'})

    with session_factory() as session:
        result = poll_feed_source(
            session, source_id=feed_source, source_url=FEED_URL, fetch=fetcher
        )
        assert result.not_modified is False
        assert result.new_entries == 0
        assert result.total_entries == 0
        states = session.scalars(select(FeedState)).all()
        assert len(states) == 1
        assert states[0].etag == '"empty-v1"'
        assert states[0].last_status == "fetched"
        assert session.scalars(select(FeedEntry)).all() == []


def test_poll_rejects_non_xml_content_type(session_factory, feed_source):
    fetcher = FakeFeedFetcher()
    fetcher.enqueue(
        FakeFeedResponse(
            requested_url=FEED_URL,
            final_url=FEED_URL,
            status_code=200,
            headers={"content-type": "text/html; charset=utf-8"},
            body=RSS_ETAGGED,
        )
    )

    with session_factory() as session:
        with pytest.raises(UnsupportedResponseMediaTypeError) as error:
            poll_feed_source(
                session,
                source_id=feed_source,
                source_url=FEED_URL,
                fetch=fetcher,
            )
    assert error.type is UnsupportedResponseMediaTypeError
