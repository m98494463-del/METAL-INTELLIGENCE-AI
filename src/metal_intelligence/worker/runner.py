"""Worker پایدار با lease، قفل ردیفی، retry نمایی و استخراج فقط از fetch_url."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.extraction import extract_html
from metal_intelligence.feeds import FeedEntry, parse_feed
from metal_intelligence.fetching import FetchResponse, fetch_url
from metal_intelligence.models import Article, IngestionJob, Source

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_POLL_INTERVAL_MINUTES = 15
DEFAULT_JOB_LEASE_SECONDS = 1800
DEFAULT_RETRY_BASE_SECONDS = 30
DEFAULT_RETRY_MAX_SECONDS = 3600
ARTICLE_PROCESSING_LEASE_SECONDS = 300
_MAX_ARTICLE_TITLE_CHARS = 1000


class SourceProcessingError(RuntimeError):
    """حداقل یک صفحهٔ مقاله در این نوبت با موفقیت استخراج نشد."""


@dataclass(frozen=True, slots=True)
class JobRunResult:
    """نتیجهٔ اجرای یک Job بدون نگهداری متن استثنا یا دادهٔ محرمانه."""

    status: str
    job_id: UUID | None = None
    source_id: UUID | None = None
    extracted_articles: int = 0


@dataclass(frozen=True, slots=True)
class WorkerCycleResult:
    """آمار یک نوبت کوتاه Worker."""

    enqueued: int
    succeeded: int
    retried: int
    failed: int


Fetcher = Callable[[str], FetchResponse]


def _utc_now(value: datetime | None = None) -> datetime:
    current = value or datetime.now(UTC)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("Worker timestamps must be timezone-aware")
    return current.astimezone(UTC)


def _schedule_slot(value: datetime, interval_minutes: int) -> datetime:
    if isinstance(interval_minutes, bool) or not isinstance(interval_minutes, int):
        raise ValueError("interval_minutes must be a positive integer")
    if interval_minutes < 1 or interval_minutes > 1440:
        raise ValueError("interval_minutes must be between 1 and 1440")
    current = _utc_now(value)
    interval_seconds = interval_minutes * 60
    slot = int(current.timestamp()) // interval_seconds * interval_seconds
    return datetime.fromtimestamp(slot, tz=UTC)


def enqueue_enabled_sources(
    session_factory: sessionmaker[Session],
    scheduled_for: datetime,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> int:
    """Enqueue each enabled source once per schedule slot; unique index resolves races."""
    scheduled_at = _utc_now(scheduled_for)
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
        raise ValueError("max_attempts must be an integer")
    if not 1 <= max_attempts <= 20:
        raise ValueError("max_attempts must be between 1 and 20")

    created = 0
    with session_factory() as session:
        source_ids = session.scalars(select(Source.id).where(Source.enabled.is_(True))).all()
        for source_id in source_ids:
            try:
                # A savepoint lets a concurrent scheduler hit the unique constraint safely.
                with session.begin_nested():
                    session.add(
                        IngestionJob(
                            source_id=source_id,
                            scheduled_for=scheduled_at,
                            max_attempts=max_attempts,
                            available_at=scheduled_at,
                        )
                    )
                    session.flush()
                created += 1
            except IntegrityError:
                # Another scheduler already enqueued the same source and time slot.
                continue
        session.commit()
    return created


def _claim_next_job(
    session_factory: sessionmaker[Session],
    now: datetime,
    lease_seconds: int,
) -> tuple[UUID, UUID, int, int] | None:
    current = _utc_now(now)
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds < 1:
        raise ValueError("lease_seconds must be a positive integer")

    with session_factory() as session:
        # A worker that exhausted attempts and then crashed is finalized after lease expiry.
        session.execute(
            update(IngestionJob)
            .where(
                IngestionJob.status == "running",
                IngestionJob.lease_expires_at <= current,
                IngestionJob.attempts >= IngestionJob.max_attempts,
            )
            .values(
                status="failed",
                lease_expires_at=None,
                finished_at=current,
                last_error_type="WorkerLeaseExpired",
                updated_at=current,
            )
        )

        available = or_(
            and_(
                IngestionJob.status == "pending",
                IngestionJob.available_at <= current,
                IngestionJob.attempts < IngestionJob.max_attempts,
            ),
            and_(
                IngestionJob.status == "running",
                IngestionJob.lease_expires_at <= current,
                IngestionJob.attempts < IngestionJob.max_attempts,
            ),
        )
        job = session.scalar(
            select(IngestionJob)
            .where(available)
            .order_by(IngestionJob.available_at, IngestionJob.created_at, IngestionJob.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if job is None:
            session.commit()
            return None

        job.status = "running"
        job.attempts += 1
        job.lease_expires_at = current + timedelta(seconds=lease_seconds)
        job.last_error_type = None
        session.commit()
        return job.id, job.source_id, job.attempts, job.max_attempts


def _finalize_claimed_job(
    session_factory: sessionmaker[Session],
    job_id: UUID,
    attempt: int,
    *,
    status: str,
    current: datetime,
    last_error_type: str | None = None,
    available_at: datetime | None = None,
) -> bool:
    """Finalize only the exact attempt that still owns the Job lease.

    The attempt counter is a fencing token: if another Worker reclaimed an expired
    lease, a late result from the older attempt must not overwrite the newer state.
    """
    values = {
        "status": status,
        "lease_expires_at": None,
        "finished_at": current if status in {"succeeded", "failed"} else None,
        "last_error_type": last_error_type,
        "updated_at": current,
    }
    if available_at is not None:
        values["available_at"] = available_at

    with session_factory() as session:
        result = session.execute(
            update(IngestionJob)
            .where(
                IngestionJob.id == job_id,
                IngestionJob.status == "running",
                IngestionJob.attempts == attempt,
            )
            .values(**values)
        )
        session.commit()
        return result.rowcount == 1


def _is_html_response(response: FetchResponse) -> bool:
    media_type = next(
        (
            value.split(";", maxsplit=1)[0].strip().lower()
            for key, value in response.headers.items()
            if key.lower() == "content-type"
        ),
        "",
    )
    # Strip common BOM/whitespace and NUL padding from UTF-16/32 XML for sniffing.
    prefix = response.body[:4096].replace(b"\x00", b"").lstrip(b"\xef\xbb\xbf \t\r\n")
    feed_root = re.search(
        rb"<\s*(?:rss\b|feed\b|rdf:rdf\b|[a-z0-9._-]+:feed\b)",
        prefix,
        re.IGNORECASE,
    )
    html_root = re.search(
        rb"<!doctype\s+html\b|<\s*html\b",
        prefix,
        re.IGNORECASE,
    )
    if feed_root and (html_root is None or feed_root.start() < html_root.start()):
        return False
    if media_type in {
        "application/rss+xml",
        "application/atom+xml",
        "application/feed+xml",
    }:
        return False
    if media_type in {"text/html", "application/xhtml+xml"}:
        return True
    return prefix.lower().startswith((b"<!doctype html", b"<html", b"<article", b"<main"))


def _get_or_create_article(
    session_factory: sessionmaker[Session],
    source_id: UUID,
    entry: FeedEntry,
) -> tuple[UUID, bool]:
    """رکورد را با قید یکتایی DB ایجاد/بازیابی می‌کند؛ خلاصه Feed وارد content نمی‌شود."""
    with session_factory() as session:
        article = session.scalar(
            select(Article).where(
                Article.source_id == source_id,
                Article.original_url == entry.url,
            )
        )
        if article is None:
            article = Article(
                source_id=source_id,
                original_url=entry.url,
                title=entry.title,
                published_at=entry.published_at,
            )
            session.add(article)
            try:
                session.commit()
            except IntegrityError:
                # If two workers race, the unique (source_id, original_url) wins.
                session.rollback()
                article = session.scalar(
                    select(Article).where(
                        Article.source_id == source_id,
                        Article.original_url == entry.url,
                    )
                )
                if article is None:
                    raise

        changed = False
        if article.title is None and entry.title:
            article.title = entry.title[:_MAX_ARTICLE_TITLE_CHARS]
            changed = True
        if article.published_at is None and entry.published_at is not None:
            article.published_at = entry.published_at
            changed = True

        if article.content is not None and article.processing_status == "extracted":
            if changed:
                session.commit()
            return article.id, False

        # Do not let overlapping schedule slots re-fetch an article another worker owns.
        if article.processing_status == "processing":
            updated_at = article.updated_at
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=UTC)
            if updated_at > datetime.now(UTC) - timedelta(seconds=ARTICLE_PROCESSING_LEASE_SECONDS):
                if changed:
                    session.commit()
                return article.id, False

        article.processing_status = "processing"
        session.commit()
        return article.id, True


def _mark_article_failed(session_factory: sessionmaker[Session], article_id: UUID) -> None:
    with session_factory() as session:
        article = session.get(Article, article_id)
        if article is not None and article.content is None:
            article.processing_status = "failed"
            session.commit()


def _extract_article(
    session_factory: sessionmaker[Session],
    source_id: UUID,
    entry: FeedEntry,
    fetcher: Fetcher,
    *,
    preloaded_response: FetchResponse | None = None,
) -> bool:
    article_id, should_extract = _get_or_create_article(session_factory, source_id, entry)
    if not should_extract:
        return False

    try:
        # Direct HTML source bytes were already fetched and validated by the caller.
        # Feed entry URLs are always fetched separately through the SSRF-safe fetcher.
        response = preloaded_response or fetcher(entry.url)
        extracted = extract_html(response)
    except Exception:
        _mark_article_failed(session_factory, article_id)
        raise

    with session_factory() as session:
        article = session.get(Article, article_id)
        if article is None:
            raise SourceProcessingError("Article record disappeared during extraction")
        article.content = extracted.text
        if article.title is None and extracted.title:
            article.title = extracted.title[:_MAX_ARTICLE_TITLE_CHARS]
        # Feed publication time has priority; page metadata is fallback only.
        if article.published_at is None and extracted.published_at is not None:
            article.published_at = extracted.published_at
        article.processing_status = "extracted"
        session.commit()
    return True


def _process_source(
    session_factory: sessionmaker[Session],
    source_id: UUID,
    fetcher: Fetcher,
) -> int:
    with session_factory() as session:
        source = session.get(Source, source_id)
        if source is None or not source.enabled:
            return 0
        source_url = source.url

    response = fetcher(source_url)
    preloaded_response = response if _is_html_response(response) else None
    if preloaded_response is not None:
        entries = (
            FeedEntry(
                url=source_url,
                title=None,
                published_at=None,
            ),
        )
    else:
        feed = parse_feed(response.body, response.final_url)
        entries = feed.entries

    extracted_count = 0
    failures = 0
    for entry in entries:
        try:
            if _extract_article(
                session_factory,
                source_id,
                entry,
                fetcher,
                preloaded_response=preloaded_response,
            ):
                extracted_count += 1
        except Exception:
            # Continue other entries; failed entries remain retryable and are not lost.
            failures += 1

    if failures:
        raise SourceProcessingError("One or more article pages could not be extracted")
    return extracted_count


def run_next_job(
    session_factory: sessionmaker[Session],
    *,
    fetcher: Fetcher = fetch_url,
    now: datetime | None = None,
    lease_seconds: int = DEFAULT_JOB_LEASE_SECONDS,
    retry_base_seconds: int = DEFAULT_RETRY_BASE_SECONDS,
    retry_max_seconds: int = DEFAULT_RETRY_MAX_SECONDS,
) -> JobRunResult:
    """اجرای یک Job؛ خطاها محدود، backoff نمایی و بدون ذخیره پیام استثنا."""
    current = _utc_now(now)
    if (
        isinstance(retry_base_seconds, bool)
        or not isinstance(retry_base_seconds, int)
        or retry_base_seconds < 1
    ):
        raise ValueError("retry_base_seconds must be a positive integer")
    if (
        isinstance(retry_max_seconds, bool)
        or not isinstance(retry_max_seconds, int)
        or retry_max_seconds < retry_base_seconds
    ):
        raise ValueError("retry_max_seconds must be >= retry_base_seconds")

    claimed = _claim_next_job(session_factory, current, lease_seconds)
    if claimed is None:
        return JobRunResult(status="idle")

    job_id, source_id, attempt, max_attempts = claimed
    try:
        extracted_count = _process_source(session_factory, source_id, fetcher)
    except Exception as exc:  # noqa: BLE001 - خطای کامل در DB فقط به شکل class ذخیره می‌شود.
        if attempt >= max_attempts:
            status = "failed"
            delay = 0
        else:
            status = "pending"
            delay = min(retry_base_seconds * (2 ** (attempt - 1)), retry_max_seconds)

        finalized = _finalize_claimed_job(
            session_factory,
            job_id,
            attempt,
            status=status,
            current=current,
            available_at=current + timedelta(seconds=delay),
            last_error_type=type(exc).__name__[:100],
        )
        if not finalized:
            return JobRunResult(
                status="lease_lost",
                job_id=job_id,
                source_id=source_id,
            )
        return JobRunResult(
            status="retry" if status == "pending" else "failed",
            job_id=job_id,
            source_id=source_id,
        )

    finalized = _finalize_claimed_job(
        session_factory,
        job_id,
        attempt,
        status="succeeded",
        current=current,
        last_error_type=None,
    )
    return JobRunResult(
        status="succeeded" if finalized else "lease_lost",
        job_id=job_id,
        source_id=source_id,
        extracted_articles=extracted_count if finalized else 0,
    )


def run_worker_cycle(
    session_factory: sessionmaker[Session],
    *,
    fetcher: Fetcher = fetch_url,
    now: datetime | None = None,
    poll_interval_minutes: int = DEFAULT_POLL_INTERVAL_MINUTES,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    lease_seconds: int = DEFAULT_JOB_LEASE_SECONDS,
    retry_base_seconds: int = DEFAULT_RETRY_BASE_SECONDS,
    retry_max_seconds: int = DEFAULT_RETRY_MAX_SECONDS,
) -> WorkerCycleResult:
    """یک نوبت زمان‌بندی‌شده را enqueue کرده و همهٔ Jobهای آماده را پردازش می‌کند."""
    current = _utc_now(now)
    slot = _schedule_slot(current, poll_interval_minutes)
    enqueued = enqueue_enabled_sources(
        session_factory,
        slot,
        max_attempts=max_attempts,
    )

    succeeded = 0
    retried = 0
    failed = 0
    while True:
        result = run_next_job(
            session_factory,
            fetcher=fetcher,
            now=current,
            lease_seconds=lease_seconds,
            retry_base_seconds=retry_base_seconds,
            retry_max_seconds=retry_max_seconds,
        )
        if result.status == "idle":
            break
        if result.status == "succeeded":
            succeeded += 1
        elif result.status == "retry":
            retried += 1
        elif result.status == "failed":
            failed += 1

    return WorkerCycleResult(
        enqueued=enqueued,
        succeeded=succeeded,
        retried=retried,
        failed=failed,
    )
