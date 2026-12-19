"""Poll یک منبع feed و اتصال آیتم‌های آن به صف استاندارد منابع صفحه‌ای.

این سرویس جایگزین هیچ بخشی از pipeline نمی‌شود: خروجی آن فقط
الف) به‌روزرسانی وضعیت دریافت مشروط feed، ب) ثبت entryهای مشاهده‌شده
با شناسهٔ پایدار (idempotency) و ج) materialize کردن لینک‌های جدید
به‌صورت Source صفحه‌ای است. دریافت محتوا، استخراج، بازبینی انسانی و
انتشار دست‌نخورده در مسیرهای قبلی خود باقی می‌مانند و هیچ مقاله‌ای
مستقیم از محتوای feed ساخته نمی‌شود.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from metal_intelligence.feeds.parsing import (
    ParsedFeedEntry,
    parse_feed,
)
from metal_intelligence.fetching.http import validate_conditional_header
from metal_intelligence.models import SOURCE_KIND_PAGE, FeedEntry, FeedState, Source

_STATUS_FETCHED = "fetched"
_STATUS_NOT_MODIFIED = "not_modified"

__all__ = ["FeedPollError", "FeedPollResult", "poll_feed_source"]


class FeedPollError(Exception):
    """خطای عمومی poll feed (مانند پاسخ ناسازگار از fetch)."""


@dataclass(frozen=True)
class FeedPollResult:
    """نتیجهٔ یک poll موفق feed."""

    not_modified: bool
    new_entries: int
    total_entries: int


def poll_feed_source(
    session: Session,
    *,
    source_id: uuid.UUID,
    source_url: str,
    fetch,
) -> FeedPollResult:
    """یک feed را با Conditional GET دریافت و آیتم‌های آن را ثبت می‌کند.

    فراخوانی باید در مرز خطای per-source Worker انجام شود؛ خطاهای
    FetchError/FeedParseError/SQLAlchemyError به بالا منتقل می‌شوند تا
    هم‌مانند منبع صفحه‌ای ثبت و در دور بعد تکرار شوند.
    """
    state = session.get(FeedState, source_id)
    if state is None:
        state = FeedState(source_id=source_id)
        session.add(state)

    response = fetch(
        source_url,
        if_none_match=_safe_conditional_header(state.etag),
        if_modified_since=_safe_conditional_header(state.last_modified),
        allow_not_modified=True,
    )
    now = datetime.now(UTC)
    status_code = int(response.status_code)

    if status_code == 304:
        state.last_fetched_at = now
        state.last_status = _STATUS_NOT_MODIFIED
        state.last_error = None
        session.commit()
        return FeedPollResult(not_modified=True, new_entries=0, total_entries=0)
    if not 200 <= status_code < 300:
        # fetcher وضعیت‌های غیر 2xx را با HTTPStatusError رد می‌کند؛ این
        # بررسی محافظ مسیر fetchهای سفارشی (آزمون/جانشین) است.
        raise FeedPollError(f"Unexpected feed response status: {status_code}")

    body = bytes(response.body)
    final_url = str(response.final_url)
    headers = response.headers or {}
    entries = parse_feed(body, base_url=final_url)

    # هدرهای شرطی پاسخ فقط پس از پاک‌سازی ذخیره می‌شوند؛ مقدار خراب یا
    # بسیار بلند نادیده گرفته می‌شود نه اینکه poll را شکست دهد.
    state.etag = _safe_conditional_header(headers.get("etag"))
    state.last_modified = _safe_conditional_header(headers.get("last-modified"))
    state.last_fetched_at = now
    state.last_success_at = now
    state.last_status = _STATUS_FETCHED
    state.last_error = None
    # وضعیت feed پیش از آیتم‌ها ثبت می‌شود؛ خطای یک آیتم، وضعیت دریافت
    # موفق feed و هدرهای شرطی تازه را از بین نمی‌برد.
    session.commit()

    new_entries = 0
    for entry in entries:
        if _upsert_feed_entry(session, feed_source_id=source_id, entry=entry):
            new_entries += 1
    return FeedPollResult(
        not_modified=False,
        new_entries=new_entries,
        total_entries=len(entries),
    )


def _upsert_feed_entry(
    session: Session,
    *,
    feed_source_id: uuid.UUID,
    entry: ParsedFeedEntry,
) -> bool:
    """entry را idempotent ثبت می‌کند؛ True یعنی آیتم تازه‌ای دیده شد."""
    # کلید هویت در لایهٔ پارس از GUID/لینک کامل ساخته شده است؛ بازسازی
    # آن از ستون‌های کوتاه‌شده دو آیتم متمایز را یکی می‌کرد.
    key = entry.identity_key
    if key is None:  # محافظ دوباره: parse_feed چنین entryای نمی‌دهد.
        return False

    content_hash = _entry_content_hash(entry)
    existing = session.scalar(
        select(FeedEntry).where(
            FeedEntry.feed_source_id == feed_source_id,
            FeedEntry.entry_key == key,
        )
    )
    if existing is not None:
        if existing.content_hash != content_hash:
            # آیتم به‌روزرسانی شده: فقط متادیتای entry تغییر می‌کند؛ مقاله و
            # منبع materialize‌شده دست‌نخورده می‌مانند (انتشار مجدد و لینک
            # جدیدِ زیر یک GUID هرگز منبع تکراری نمی‌سازد).
            existing.link = entry.link
            existing.title = entry.title
            existing.summary = entry.summary
            existing.published_at = entry.published_at
            existing.content_hash = content_hash
            existing.last_changed_at = datetime.now(UTC)
            session.commit()
        return False

    materialized_source_id = None
    if entry.link is not None:
        materialized_source_id = _materialize_article_source(
            session, link=entry.link, title=entry.title
        )

    feed_entry = FeedEntry(
        feed_source_id=feed_source_id,
        entry_key=key,
        guid=entry.guid,
        link=entry.link,
        title=entry.title,
        summary=entry.summary,
        published_at=entry.published_at,
        content_hash=content_hash,
        materialized_source_id=materialized_source_id,
    )
    session.add(feed_entry)
    try:
        session.commit()
    except IntegrityError:
        # poller هم‌زمان همین entry را ثبت کرده؛ برندهٔ موجود کافی است.
        session.rollback()
        return False
    return True


def _materialize_article_source(
    session: Session,
    *,
    link: str,
    title: str | None,
) -> uuid.UUID | None:
    """لینک مقالهٔ جدید را به‌صورت Source صفحه‌ای ثبت می‌کند.

    اگر Source با همان URL وجود دارد (منبع دستی، materialize قبلی یا
    feed دیگر)، همان استفاده می‌شود؛ sources.url یکتاست و رکورد
    تکراری ساخته نمی‌شود. دور بعدی Worker این منبع را از مسیر
    استاندارد دریافت/استخراج پردازش می‌کند.
    """
    existing_source = session.scalar(select(Source).where(Source.url == link))
    if existing_source is not None:
        return existing_source.id

    source = Source(
        name=(title or link)[:200],
        url=link,
        kind=SOURCE_KIND_PAGE,
    )
    session.add(source)
    try:
        session.flush()
    except IntegrityError:
        # poll هم‌زمان همین منبع را ساخته است.
        session.rollback()
        winner = session.scalar(select(Source).where(Source.url == link))
        return winner.id if winner is not None else None
    return source.id


def _entry_content_hash(entry: ParsedFeedEntry) -> str:
    """اثر انگشت محتوای آیتم برای تشخیص به‌روزرسانی feed."""
    payload = "\x1f".join(
        (
            entry.title or "",
            entry.summary or "",
            entry.published_at.isoformat() if entry.published_at else "",
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _safe_conditional_header(value: object) -> str | None:
    """مقدار هدر شرطی را بدون شکستن poll پاک‌سازی می‌کند."""
    if not isinstance(value, str):
        return None
    try:
        return validate_conditional_header("conditional header", value)
    except ValueError:
        return None
