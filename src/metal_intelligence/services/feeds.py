"""Poll یک منبع feed و اتصال آیتم‌های آن به صف استاندارد منابع صفحه‌ای.

این سرویس جایگزین هیچ بخشی از pipeline نمی‌شود: خروجی آن فقط
الف) به‌روزرسانی وضعیت دریافت مشروط feed، ب) ثبت entryهای مشاهده‌شده
با شناسهٔ پایدار (idempotency) و ج) materialize کردن لینک‌های جدید
به‌صورت Source صفحه‌ای است. دریافت محتوا، استخراج، بازبینی انسانی و
انتشار دست‌نخورده در مسیرهای قبلی خود باقی می‌مانند و هیچ مقاله‌ای
مستقیم از محتوای feed ساخته نمی‌شوند.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from metal_intelligence.feeds.parsing import ParsedFeedEntry, parse_feed
from metal_intelligence.fetching.http import (
    require_response_media_type,
    validate_conditional_header,
)
from metal_intelligence.models import SOURCE_KIND_PAGE, FeedEntry, FeedState, Source
from metal_intelligence.urls import normalize_source_url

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


def _integrity_constraint_name(error: IntegrityError) -> str | None:
    """نام قید نقض‌شده را از driver پشتیبانی‌شده استخراج می‌کند."""
    diagnostic = getattr(error.orig, "diag", None)
    constraint_name = getattr(diagnostic, "constraint_name", None)
    return constraint_name if isinstance(constraint_name, str) else None


def _is_feed_entry_unique_violation(error: IntegrityError) -> bool:
    """فقط تعارض یکتایی (feed, entry_key) رقابت قابل‌بازیابی است."""
    constraint_name = _integrity_constraint_name(error)
    if constraint_name is not None:
        return constraint_name == "uq_feed_entries_source_entry_key"
    message = str(error.orig).lower()
    return (
        "unique constraint failed: feed_entries.feed_source_id, feed_entries.entry_key" in message
    )


def _is_source_url_unique_violation(error: IntegrityError) -> bool:
    """فقط تعارض یکتایی URL منبع را رقابت materialize می‌شناسد."""
    constraint_name = _integrity_constraint_name(error)
    if constraint_name is not None:
        return constraint_name == "uq_sources_url"
    message = str(error.orig).lower()
    return "unique constraint failed: sources.url" in message


def _is_feed_state_unique_violation(error: IntegrityError) -> bool:
    """تعارض ساخت هم‌زمان row وضعیت feed، رقابت طبیعی است."""
    constraint_name = _integrity_constraint_name(error)
    if constraint_name is not None:
        return constraint_name == "pk_feed_states"
    message = str(error.orig).lower()
    return "unique constraint failed: feed_states.source_id" in message


def _is_recoverable_integrity_error(error: IntegrityError) -> bool:
    return (
        _is_feed_entry_unique_violation(error)
        or _is_source_url_unique_violation(error)
        or _is_feed_state_unique_violation(error)
    )


def _same_url(left: str, right: str) -> bool:
    """دو URL را پس از canonicalization مقایسه می‌کند."""
    try:
        return normalize_source_url(left) == normalize_source_url(right)
    except (TypeError, ValueError):
        return False


def _get_or_new_state(session: Session, source_id: uuid.UUID) -> FeedState:
    # session.get فقط identity mapِ persistent را بررسی می‌کند و شیء pending
    # را برنمی‌گرداند؛ در feed خالی این باعث ساخت دو row با یک PK می‌شد.
    for pending in session.new:
        if isinstance(pending, FeedState) and pending.source_id == source_id:
            return pending
    state = session.get(FeedState, source_id)
    if state is None:
        state = FeedState(source_id=source_id)
        session.add(state)
    return state


def poll_feed_source(
    session: Session,
    *,
    source_id: uuid.UUID,
    source_url: str,
    fetch,
    before_commit: Callable[[], None] | None = None,
) -> FeedPollResult:
    """یک feed را با Conditional GET دریافت و آیتم‌های آن را ثبت می‌کند.

    همهٔ FeedEntryها، Sourceهای materialize‌شده و Validatorهای پاسخ 200
    در یک تراکنش نهایی commit می‌شوند. بنابراین شکست در میانهٔ پردازش،
    نه Validator تازه را ذخیره می‌کند و نه بخشی از آیتم‌ها را به‌صورت
    ناقص پایدار می‌سازد. در رقابت واقعی یکتایی، تراکنش rollback و همان
    پاسخ یک‌بار از نو پردازش می‌شود؛ خطاهای دیگر مستقیماً به caller می‌روند.
    """
    try:
        state = _get_or_new_state(session, source_id)
        if_none_match = _safe_conditional_header(state.etag)
        if_modified_since = _safe_conditional_header(state.last_modified)
        response = fetch(
            source_url,
            if_none_match=if_none_match,
            if_modified_since=if_modified_since,
            allow_not_modified=True,
        )
        now = datetime.now(UTC)
        try:
            status_code = int(response.status_code)
        except (TypeError, ValueError) as exc:
            raise FeedPollError("Feed response has an invalid status code.") from exc
        final_url = str(response.final_url)
        same_url = _same_url(final_url, source_url)

        if status_code == 304:
            # 304 فقط برای همان URL و فقط پس از ارسال Validator معتبر معنا دارد.
            # پاسخ 304 مقصد redirect یا پاسخ بدون شرط، تغییر feed را ثابت نمی‌کند.
            if not same_url or not (if_none_match or if_modified_since):
                raise FeedPollError("Unexpected 304 response for feed source.")
            state.last_fetched_at = now
            state.last_status = _STATUS_NOT_MODIFIED
            state.last_error = None
            if before_commit is not None:
                before_commit()
            session.commit()
            return FeedPollResult(not_modified=True, new_entries=0, total_entries=0)
        if not 200 <= status_code < 300:
            # fetcher وضعیت‌های غیر 2xx را با HTTPStatusError رد می‌کند؛ این
            # بررسی محافظ مسیر fetchهای سفارشی (آزمون/جانشین) است.
            raise FeedPollError(f"Unexpected feed response status: {status_code}")

        headers = response.headers or {}
        require_response_media_type(
            headers,
            {
                "application/atom+xml",
                "application/rdf+xml",
                "application/rss+xml",
                "application/xml",
                "text/xml",
            },
        )
        body = bytes(response.body)
        entries = parse_feed(body, base_url=final_url)

        for attempt in range(2):
            try:
                new_entries = 0
                for entry in entries:
                    if _upsert_feed_entry(session, feed_source_id=source_id, entry=entry):
                        new_entries += 1

                # Validator متعلق به URL نهایی است. اگر redirect مقصد را عوض کرده
                # باشد، نه Validator مقصد و نه مقدار قدیمی نباید برای درخواست بعدی
                # بازتاب شوند؛ مقادیر NULL درخواست کامل بعدی را تضمین می‌کند.
                state = _get_or_new_state(session, source_id)
                if same_url:
                    state.etag = _safe_conditional_header(headers.get("etag"))
                    state.last_modified = _safe_conditional_header(headers.get("last-modified"))
                else:
                    state.etag = None
                    state.last_modified = None
                state.last_fetched_at = now
                state.last_success_at = now
                state.last_status = _STATUS_FETCHED
                state.last_error = None
                if before_commit is not None:
                    before_commit()
                session.commit()
                return FeedPollResult(
                    not_modified=False,
                    new_entries=new_entries,
                    total_entries=len(entries),
                )
            except IntegrityError as exc:
                # diagnostics برخی driverها lazy است؛ نام قید را قبل از rollback
                # بخوان تا بعد از بستن اتصال نیز قابل‌تشخیص بماند.
                recoverable = _is_recoverable_integrity_error(exc)
                # هر IntegrityError ابتدا کل تراکنش را rollback می‌کند. فقط
                # قیدهای یکتایی مشخص، رقابت طبیعی پولر محسوب و با بازپردازش همان
                # پاسخ بازیابی می‌شوند؛ FK، CHECK و Schema خطای واقعی باقی می‌مانند.
                session.rollback()
                if attempt == 0 and recoverable:
                    # اشیای pending/persistent قبلی را از identity map خارج کن تا
                    # retry وضعیت feed را از دیتابیس تازه بخواند، نه INSERT تکراری.
                    session.expunge_all()
                    continue
                raise
    except Exception:
        # هر خطا، از جمله خطای دیتابیس یک entry، تراکنش جاری را به حالت
        # قبلی برمی‌گرداند؛ وضعیت موفق و Validator تازه پایدار نمی‌شوند.
        session.rollback()
        raise


def _upsert_feed_entry(
    session: Session,
    *,
    feed_source_id: uuid.UUID,
    entry: ParsedFeedEntry,
) -> bool:
    """entry را idempotent ثبت می‌کند؛ True یعنی آیتم تازه‌ای دیده شد.

    این تابع commit نمی‌کند؛ IntegrityError به poll برمی‌گردد تا فقط رقابت
    یکتایی مشخص با rollback و بازپردازش کل پاسخ مدیریت شود.
    """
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
        link_changed = existing.link != entry.link
        metadata_changed = existing.content_hash != content_hash

        # NULL شدن materialized_source_id می‌تواند به‌دلیل حذف Source باشد.
        # طبق قرارداد مدل، poll identical نباید آن Source حذف‌شده را احیا کند.
        # Materialize فقط برای entry تازه یا تغییر واقعی لینک انجام می‌شود؛
        # collision با یک Source غیر-page نیز هر بار نوشت تکراری نمی‌سازد.
        materialized_source_id = existing.materialized_source_id
        if link_changed:
            materialized_source_id = (
                _materialize_article_source(session, link=entry.link, title=entry.title)
                if entry.link is not None
                else None
            )
        elif entry.link is None:
            materialized_source_id = None

        if not (
            metadata_changed
            or link_changed
            or materialized_source_id != existing.materialized_source_id
        ):
            return False

        # لینک جدید (حتی زیر GUID ثابت) به Source صفحه‌ای معتبر متصل می‌شود.
        # Source قبلی حذف یا بازنویسی نمی‌شود؛ منبع دستی/مشترک نیز فقط reuse می‌شود.
        existing.link = entry.link
        existing.title = entry.title
        existing.summary = entry.summary
        existing.published_at = entry.published_at
        existing.content_hash = content_hash
        existing.materialized_source_id = materialized_source_id
        existing.last_changed_at = datetime.now(UTC)
        session.flush()
        return False

    materialized_source_id = (
        _materialize_article_source(session, link=entry.link, title=entry.title)
        if entry.link is not None
        else None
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
    session.flush()
    return True


def _materialize_article_source(
    session: Session,
    *,
    link: str,
    title: str | None,
) -> uuid.UUID | None:
    """لینک مقاله را به Source صفحه‌ای ثبت یا reuse می‌کند.

    تنها Sourceهای از نوع page قابل reuse هستند؛ اگر URL متعلق به feed باشد،
    نوع آن تغییر داده نمی‌شود و entry بدون materialized_source_id می‌ماند.
    خطای یکتایی URL به poll برمی‌گردد تا رقابت حل شود.
    """
    existing_source = session.scalar(select(Source).where(Source.url == link))
    if existing_source is not None:
        return existing_source.id if existing_source.kind == SOURCE_KIND_PAGE else None

    source = Source(
        name=(title or link)[:200],
        url=link,
        kind=SOURCE_KIND_PAGE,
    )
    session.add(source)
    session.flush()
    return source.id


def _entry_content_hash(entry: ParsedFeedEntry) -> str:
    """اثر انگشت metadata شامل لینک نرمال‌شده برای تشخیص هر تغییر معنی‌دار."""
    payload = json.dumps(
        [
            entry.link or "",
            entry.title or "",
            entry.summary or "",
            entry.published_at.isoformat() if entry.published_at else "",
        ],
        ensure_ascii=True,
        separators=(",", ":"),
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
