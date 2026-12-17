from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.extraction import ExtractedHTML, extract_html
from metal_intelligence.feeds import FeedEntry, parse_feed
from metal_intelligence.fetching import FetchResponse, fetch_url
from metal_intelligence.models import Article, IngestionJob, Source

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_POLL_INTERVAL_MINUTES = 15
DEFAULT_JOB_LEASE_SECONDS = 1800
DEFAULT_JOB_TIMEOUT_SECONDS = 300
DEFAULT_RETRY_BASE_SECONDS = 30
DEFAULT_RETRY_MAX_SECONDS = 3600
DEFAULT_FETCH_TIMEOUT_SECONDS = 15
_MAX_ARTICLE_TITLE_CHARS = 1000


class SourceProcessingError(RuntimeError):
    """حداقل یک صفحهٔ مقاله در این نوبت با موفقیت استخراج نشد."""


class _LeaseLostError(RuntimeError):
    """Worker دیگر مالک lease نیست و نباید اثر جانبی جدیدی ثبت کند."""


class _JobTimeoutError(TimeoutError):
    """سقف کل زمان اجرای یک Job تمام شده است."""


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


@dataclass(frozen=True, slots=True)
class _ArticleOutcome:
    """نتیجهٔ استخراج که تا اعتبارسنجی مالکیت Job در حافظه می‌ماند."""

    entry: FeedEntry
    extracted: ExtractedHTML | None
    error_type: str | None = None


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

        # Claim, fencing-token increment, and lease assignment share this transaction.
        job.status = "running"
        job.attempts += 1
        job.lease_expires_at = current + timedelta(seconds=lease_seconds)
        job.last_error_type = None
        job.finished_at = None
        session.commit()
        return job.id, job.source_id, job.attempts, job.max_attempts


class _LeaseHeartbeat:
    """تمدید lease با session مستقل و شرط fencing؛ خطا به معنی از دست‌رفتن مالکیت است."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        job_id: UUID,
        attempt: int,
        started_at: datetime,
        lease_seconds: int,
    ) -> None:
        self._session_factory = session_factory
        self._job_id = job_id
        self._attempt = attempt
        self._started_at = _utc_now(started_at)
        self._started_monotonic = time.monotonic()
        self._lease_seconds = lease_seconds
        self._interval = max(0.05, lease_seconds / 3)
        self._stop_event = threading.Event()
        self.lost_event = threading.Event()
        self.renewed_event = threading.Event()
        self._thread: threading.Thread | None = None

    def current_time(self) -> datetime:
        elapsed = max(0.0, time.monotonic() - self._started_monotonic)
        return self._started_at + timedelta(seconds=elapsed)

    def renew_once(self) -> bool:
        """تمدید یک‌باره؛ در تست‌ها نیز می‌توان آن را بدون زمان‌بندی thread سنجید."""
        if self.lost_event.is_set():
            return False
        current = self.current_time()
        try:
            with self._session_factory() as session:
                result = session.execute(
                    update(IngestionJob)
                    .where(
                        IngestionJob.id == self._job_id,
                        IngestionJob.status == "running",
                        IngestionJob.attempts == self._attempt,
                        IngestionJob.lease_expires_at > current,
                    )
                    .values(
                        lease_expires_at=current + timedelta(seconds=self._lease_seconds),
                        updated_at=current,
                    )
                )
                session.commit()
                renewed = result.rowcount == 1
        except Exception:
            self.lost_event.set()
            return False
        if not renewed:
            self.lost_event.set()
        else:
            self.renewed_event.set()
        return renewed

    def _run(self) -> None:
        while not self._stop_event.wait(self._interval):
            if not self.renew_once():
                return

    def start(self) -> None:
        bind = self._session_factory.kw.get("bind")
        # SQLite in-memory engines commonly allocate one isolated database per thread.
        # Production PostgreSQL and file-backed databases use the independent heartbeat.
        is_memory_sqlite = (
            bind is not None
            and bind.dialect.name == "sqlite"
            and bind.url.database in (None, "", ":memory:")
        )
        if is_memory_sqlite:
            return
        self._thread = threading.Thread(
            target=self._run,
            name=f"job-lease-{self._job_id}",
            daemon=True,
        )
        self._thread.start()

    def check(self) -> None:
        """مالکیت را در مرز هر مرحله دوباره می‌سنجد تا لغو به heartbeat بعدی موکول نشود."""
        if self.lost_event.is_set():
            raise _LeaseLostError("Job lease is no longer owned by this attempt")

        current = self.current_time()
        try:
            with self._session_factory() as session:
                owner_id = session.scalar(
                    select(IngestionJob.id).where(
                        IngestionJob.id == self._job_id,
                        IngestionJob.status == "running",
                        IngestionJob.attempts == self._attempt,
                        IngestionJob.lease_expires_at > current,
                    )
                )
        except Exception as exc:
            self.lost_event.set()
            raise _LeaseLostError("Job lease ownership could not be verified") from exc

        if owner_id is None:
            self.lost_event.set()
            raise _LeaseLostError("Job lease is no longer owned by this attempt")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=max(1.0, self._interval * 2))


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


def _fetch_response(
    url: str,
    fetcher: Fetcher | None,
    *,
    timeout_seconds: float,
) -> FetchResponse:
    """دریافت واقعی را به timeout باقیماندهٔ Job محدود می‌کند؛ fetcher تزریقی برای تست است."""
    if timeout_seconds <= 0:
        raise _JobTimeoutError("Job execution deadline exceeded")
    if fetcher is None:
        return fetch_url(url, timeout=min(DEFAULT_FETCH_TIMEOUT_SECONDS, timeout_seconds))
    return fetcher(url)


def _article_is_extracted(
    session_factory: sessionmaker[Session],
    source_id: UUID,
    original_url: str,
) -> bool:
    with session_factory() as session:
        article_id = session.scalar(
            select(Article.id).where(
                Article.source_id == source_id,
                Article.original_url == original_url,
                Article.processing_status == "extracted",
                Article.content.is_not(None),
            )
        )
        return article_id is not None


def _process_source(
    session_factory: sessionmaker[Session],
    source_id: UUID,
    fetcher: Fetcher | None,
    check_lease: Callable[[], float],
) -> list[_ArticleOutcome]:
    """شبکه و استخراج را بدون نوشتن Article انجام می‌دهد؛ commit نهایی مالکیت را می‌سنجد."""
    with session_factory() as session:
        source = session.get(Source, source_id)
        if source is None or not source.enabled:
            return []
        source_url = source.url

    remaining = check_lease()
    response = _fetch_response(
        source_url,
        fetcher,
        timeout_seconds=min(DEFAULT_FETCH_TIMEOUT_SECONDS, remaining),
    )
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
        check_lease()
        entries = feed.entries

    outcomes: list[_ArticleOutcome] = []
    for entry in entries:
        check_lease()
        if _article_is_extracted(session_factory, source_id, entry.url):
            continue
        try:
            # Direct HTML source bytes were already fetched and validated by the caller.
            # Feed entry URLs are always fetched separately through the SSRF-safe fetcher.
            if preloaded_response is not None:
                article_response = preloaded_response
            else:
                remaining = check_lease()
                article_response = _fetch_response(
                    entry.url,
                    fetcher,
                    timeout_seconds=min(DEFAULT_FETCH_TIMEOUT_SECONDS, remaining),
                )
            check_lease()
            extracted = extract_html(article_response)
            check_lease()
            outcomes.append(_ArticleOutcome(entry=entry, extracted=extracted))
        except _LeaseLostError:
            raise
        except Exception as exc:
            outcomes.append(
                _ArticleOutcome(
                    entry=entry,
                    extracted=None,
                    error_type=type(exc).__name__[:100],
                )
            )
    return outcomes


def _commit_job_result(
    session_factory: sessionmaker[Session],
    job_id: UUID,
    attempt: int,
    *,
    outcomes: list[_ArticleOutcome],
    status: str,
    current: datetime,
    last_error_type: str | None,
    available_at: datetime | None = None,
) -> bool:
    """Articleها و وضعیت نهایی Job را در یک تراکنش و زیر قفل ردیف Job ثبت می‌کند.

    قفل Job قبل از هر نوشتن Article گرفته می‌شود. در نتیجه reclaim و نوشتن قدیمی
    ترتیب سریال دارند: یا Worker قدیمی هنوز مالک است و هر دو تغییر با هم commit
    می‌شوند، یا Worker جدید مالک شده و Worker قدیمی هیچ Articleای نمی‌نویسد.
    """
    with session_factory() as session:
        job = session.scalar(
            select(IngestionJob)
            .where(
                IngestionJob.id == job_id,
                IngestionJob.status == "running",
                IngestionJob.attempts == attempt,
            )
            .with_for_update()
        )
        if job is None:
            session.rollback()
            return False
        lease_expires_at = job.lease_expires_at
        if lease_expires_at is None:
            session.rollback()
            return False
        # SQLite drops tzinfo from DateTime(timezone=True); interpret stored UTC values as UTC.
        if lease_expires_at.tzinfo is None:
            lease_expires_at = lease_expires_at.replace(tzinfo=UTC)
        if lease_expires_at <= current:
            session.rollback()
            return False

        for outcome in outcomes:
            entry = outcome.entry
            article = session.scalar(
                select(Article)
                .where(
                    Article.source_id == job.source_id,
                    Article.original_url == entry.url,
                )
                .with_for_update()
            )
            if article is None:
                candidate = Article(
                    source_id=job.source_id,
                    original_url=entry.url,
                    title=(entry.title[:_MAX_ARTICLE_TITLE_CHARS] if entry.title else None),
                    published_at=entry.published_at,
                )
                try:
                    # Another schedule slot may insert the same URL concurrently.
                    with session.begin_nested():
                        session.add(candidate)
                        session.flush()
                    article = candidate
                except IntegrityError:
                    article = session.scalar(
                        select(Article)
                        .where(
                            Article.source_id == job.source_id,
                            Article.original_url == entry.url,
                        )
                        .with_for_update()
                    )
                    if article is None:
                        raise

            if article.title is None and entry.title:
                article.title = entry.title[:_MAX_ARTICLE_TITLE_CHARS]
            if article.published_at is None and entry.published_at is not None:
                article.published_at = entry.published_at

            if outcome.extracted is not None:
                # An already-extracted row from a concurrent schedule is never overwritten.
                if article.content is None or article.processing_status != "extracted":
                    article.content = outcome.extracted.text
                    if article.title is None and outcome.extracted.title:
                        article.title = outcome.extracted.title[:_MAX_ARTICLE_TITLE_CHARS]
                    if article.published_at is None and outcome.extracted.published_at is not None:
                        article.published_at = outcome.extracted.published_at
                    article.processing_status = "extracted"
            elif article.content is None:
                article.processing_status = "failed"

        job.status = status
        job.lease_expires_at = None
        job.finished_at = current if status in {"succeeded", "failed"} else None
        job.last_error_type = last_error_type
        job.updated_at = current
        if available_at is not None:
            job.available_at = available_at
        session.commit()
        return True


def run_next_job(
    session_factory: sessionmaker[Session],
    *,
    fetcher: Fetcher | None = None,
    now: datetime | None = None,
    lease_seconds: int = DEFAULT_JOB_LEASE_SECONDS,
    job_timeout_seconds: int = DEFAULT_JOB_TIMEOUT_SECONDS,
    retry_base_seconds: int = DEFAULT_RETRY_BASE_SECONDS,
    retry_max_seconds: int = DEFAULT_RETRY_MAX_SECONDS,
) -> JobRunResult:
    """اجرای یک Job؛ heartbeat مستقل و commit اتمیک Article و Job را تضمین می‌کند."""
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

    if (
        isinstance(job_timeout_seconds, bool)
        or not isinstance(job_timeout_seconds, int)
        or job_timeout_seconds < 1
    ):
        raise ValueError("job_timeout_seconds must be a positive integer")

    claimed = _claim_next_job(session_factory, current, lease_seconds)
    if claimed is None:
        return JobRunResult(status="idle")

    job_id, source_id, attempt, max_attempts = claimed
    heartbeat = _LeaseHeartbeat(
        session_factory,
        job_id,
        attempt,
        current,
        lease_seconds,
    )
    heartbeat.start()
    job_deadline = time.monotonic() + job_timeout_seconds

    def check_job_progress() -> float:
        heartbeat.check()
        remaining = job_deadline - time.monotonic()
        if remaining <= 0:
            raise _JobTimeoutError("Job execution deadline exceeded")
        return remaining

    outcomes: list[_ArticleOutcome] = []
    fatal_error_type: str | None = None
    try:
        outcomes = _process_source(session_factory, source_id, fetcher, check_job_progress)
        check_job_progress()
    except _LeaseLostError:
        heartbeat.lost_event.set()
    except Exception as exc:  # noqa: BLE001 - فقط نام کلاس خطا ذخیره می‌شود.
        fatal_error_type = type(exc).__name__[:100]
    finally:
        heartbeat.stop()

    finished_at = heartbeat.current_time()
    if heartbeat.lost_event.is_set():
        return JobRunResult(status="lease_lost", job_id=job_id, source_id=source_id)

    has_article_failures = any(outcome.extracted is None for outcome in outcomes)
    failed = fatal_error_type is not None or has_article_failures
    if failed:
        status = "failed" if attempt >= max_attempts else "pending"
        delay = (
            0
            if status == "failed"
            else min(
                retry_base_seconds * (2 ** (attempt - 1)),
                retry_max_seconds,
            )
        )
        error_type = fatal_error_type or "SourceProcessingError"
        available_at = finished_at + timedelta(seconds=delay)
    else:
        status = "succeeded"
        error_type = None
        available_at = None

    finalized = _commit_job_result(
        session_factory,
        job_id,
        attempt,
        outcomes=outcomes,
        status=status,
        current=finished_at,
        last_error_type=error_type,
        available_at=available_at,
    )
    if not finalized:
        return JobRunResult(status="lease_lost", job_id=job_id, source_id=source_id)

    result_status = (
        "failed" if status == "failed" else "retry" if status == "pending" else "succeeded"
    )
    extracted_count = sum(outcome.extracted is not None for outcome in outcomes)
    return JobRunResult(
        status=result_status,
        job_id=job_id,
        source_id=source_id,
        extracted_articles=extracted_count,
    )


def run_worker_cycle(
    session_factory: sessionmaker[Session],
    *,
    fetcher: Fetcher | None = None,
    now: datetime | None = None,
    poll_interval_minutes: int = DEFAULT_POLL_INTERVAL_MINUTES,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    lease_seconds: int = DEFAULT_JOB_LEASE_SECONDS,
    job_timeout_seconds: int = DEFAULT_JOB_TIMEOUT_SECONDS,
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
            job_timeout_seconds=job_timeout_seconds,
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
