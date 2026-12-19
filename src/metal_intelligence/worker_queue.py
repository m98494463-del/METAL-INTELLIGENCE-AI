"""صف پایدار PostgreSQL برای دریافت امن Feed و استخراج مقاله."""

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
from metal_intelligence.models import Article, ArticleUrlAlias, IngestionJob, Source

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_POLL_INTERVAL_MINUTES = 15
DEFAULT_JOB_LEASE_SECONDS = 1800
DEFAULT_JOB_TIMEOUT_SECONDS = 300
DEFAULT_RETRY_BASE_SECONDS = 30
DEFAULT_RETRY_MAX_SECONDS = 3600
DEFAULT_FETCH_TIMEOUT_SECONDS = 15
_MAX_JOB_ATTEMPTS = 20


class _LeaseLostError(RuntimeError):
    """Worker دیگر مالک lease نیست و نباید اثر جانبی جدیدی ثبت کند."""


class _JobTimeoutError(TimeoutError):
    """سقف کل زمان اجرای یک Job تمام شده است."""


class ArticleIdentityConflictError(RuntimeError):
    """یک URL ورودی قبلاً به Article دیگری نگاشت شده است."""


@dataclass(frozen=True, slots=True)
class JobRunResult:
    """نتیجهٔ یک Job بدون نگهداری متن استثنا یا دادهٔ خصوصی."""

    status: str
    job_id: UUID | None = None
    source_id: UUID | None = None
    extracted_articles: int = 0


@dataclass(frozen=True, slots=True)
class WorkerCycleResult:
    """آمار یک نوبت اجرای کوتاه Worker."""

    enqueued: int
    succeeded: int
    retried: int
    failed: int
    lease_lost: int = 0


@dataclass(frozen=True, slots=True)
class _ArticleOutcome:
    """نتیجهٔ دریافت و استخراج؛ تا تأیید مالکیت Job فقط در حافظه می‌ماند."""

    entry: FeedEntry
    response: FetchResponse | None
    extracted: ExtractedHTML | None
    error_type: str | None = None


Fetcher = Callable[[str], FetchResponse]


def _utc_now(value: datetime | None = None) -> datetime:
    current = value or datetime.now(UTC)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("Worker timestamps must be timezone-aware")
    return current.astimezone(UTC)


def _positive_int(value: int, name: str, *, maximum: int | None = None) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must not exceed {maximum}")


def _schedule_slot(value: datetime, interval_minutes: int) -> datetime:
    _positive_int(interval_minutes, "interval_minutes", maximum=1440)
    current = _utc_now(value)
    interval_seconds = interval_minutes * 60
    slot = int(current.timestamp()) // interval_seconds * interval_seconds
    return datetime.fromtimestamp(slot, tz=UTC)


def _constraint_name(error: IntegrityError) -> str | None:
    diagnostic = getattr(error.orig, "diag", None)
    name = getattr(diagnostic, "constraint_name", None)
    return name if isinstance(name, str) else None


def _is_schedule_unique_violation(error: IntegrityError) -> bool:
    name = _constraint_name(error)
    if name is not None:
        return name == "uq_ingestion_jobs_source_schedule"
    message = str(error.orig).lower()
    return (
        "unique constraint failed: ingestion_jobs.source_id, ingestion_jobs.scheduled_for"
        in message
    )


def _is_article_url_unique_violation(error: IntegrityError) -> bool:
    name = _constraint_name(error)
    if name is not None:
        return name == "uq_articles_url"
    return "unique constraint failed: articles.url" in str(error.orig).lower()


def _is_alias_url_unique_violation(error: IntegrityError) -> bool:
    name = _constraint_name(error)
    if name is not None:
        return name == "uq_article_url_aliases_requested_url"
    return "unique constraint failed: article_url_aliases.requested_url" in str(error.orig).lower()


def enqueue_enabled_sources(
    session_factory: sessionmaker[Session],
    scheduled_for: datetime,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> int:
    """هر Source فعال را در هر schedule slot فقط یک‌بار به صف اضافه می‌کند."""
    scheduled_at = _utc_now(scheduled_for)
    _positive_int(max_attempts, "max_attempts", maximum=_MAX_JOB_ATTEMPTS)

    created = 0
    with session_factory() as session:
        source_ids = session.scalars(
            select(Source.id).where(Source.enabled.is_(True)).order_by(Source.id)
        ).all()
        for source_id in source_ids:
            try:
                # Savepoint تعارض زمان‌بندی هم‌زمان را بدون abort کردن تراکنش اصلی حل می‌کند.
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
            except IntegrityError as exc:
                if not _is_schedule_unique_violation(exc):
                    raise
        session.commit()
    return created


def reap_expired_jobs(
    session_factory: sessionmaker[Session],
    *,
    now: datetime | None = None,
) -> int:
    """Jobهای running منقضی‌شده‌ای را که تمام تلاش‌ها را مصرف کرده‌اند نهایی می‌کند."""
    current = _utc_now(now)
    with session_factory() as session:
        result = session.execute(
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
        session.commit()
        return int(result.rowcount or 0)


def _claim_next_job(
    session_factory: sessionmaker[Session],
    now: datetime,
    lease_seconds: int,
) -> tuple[UUID, UUID, int, int] | None:
    """Claim اتمیک با SKIP LOCKED؛ attempts همان fencing token نسل Job است."""
    current = _utc_now(now)
    _positive_int(lease_seconds, "lease_seconds", maximum=86_400)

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
    with session_factory() as session:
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
        job.finished_at = None
        session.commit()
        return job.id, job.source_id, job.attempts, job.max_attempts


class _LeaseHeartbeat:
    """تمدید lease با Session مستقل و fencing بر اساس attempt."""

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
        self._thread: threading.Thread | None = None

    def current_time(self) -> datetime:
        elapsed = max(0.0, time.monotonic() - self._started_monotonic)
        return self._started_at + timedelta(seconds=elapsed)

    def renew_once(self) -> bool:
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
        return renewed

    def _run(self) -> None:
        while not self._stop_event.wait(self._interval):
            if not self.renew_once():
                return

    def start(self) -> None:
        bind = self._session_factory.kw.get("bind")
        # SQLite in-memory هر thread را به اتصال مستقل می‌فرستد؛ heartbeat آنجا دستی تست می‌شود.
        is_memory_sqlite = (
            bind is not None
            and bind.dialect.name == "sqlite"
            and bind.url.database in (None, "", ":memory:")
        )
        if is_memory_sqlite:
            return
        self._thread = threading.Thread(
            target=self._run,
            name=f"ingestion-lease-{self._job_id}",
            daemon=True,
        )
        self._thread.start()

    def check(self) -> None:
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


def _response_media_type(response: FetchResponse) -> str:
    for key, value in response.headers.items():
        if key.lower() == "content-type":
            return value.split(";", maxsplit=1)[0].strip().lower()
    return ""


def _is_html_response(response: FetchResponse) -> bool:
    media_type = _response_media_type(response)
    prefix = response.body[:4096].replace(b"\x00", b"").lstrip(b"\xef\xbb\xbf \t\r\n")
    feed_root = re.search(
        rb"<\s*(?:rss\b|feed\b|rdf:rdf\b|[a-z0-9._-]+:feed\b)",
        prefix,
        re.IGNORECASE,
    )
    html_root = re.search(
        rb"<!doctype\s+html\b|<\s*(?:html|article|main)\b",
        prefix,
        re.IGNORECASE,
    )
    if feed_root and (html_root is None or feed_root.start() < html_root.start()):
        return False
    if media_type in {"application/rss+xml", "application/atom+xml", "application/feed+xml"}:
        return False
    if media_type in {"text/html", "application/xhtml+xml"}:
        return True
    return html_root is not None


def _fetch_response(
    url: str,
    fetcher: Fetcher | None,
    *,
    timeout_seconds: float,
) -> FetchResponse:
    if timeout_seconds <= 0:
        raise _JobTimeoutError("Job execution deadline exceeded")
    if fetcher is None:
        return fetch_url(url, timeout=min(DEFAULT_FETCH_TIMEOUT_SECONDS, timeout_seconds))
    return fetcher(url)


def _article_is_extracted(
    session_factory: sessionmaker[Session],
    entry_url: str,
) -> bool:
    """فقط وقتی یک Article هویت یکتای URL را تشکیل می‌دهد، دریافت مجدد را رد می‌کند."""
    with session_factory() as session:
        candidates = session.scalars(
            select(Article).where(
                or_(Article.url == entry_url, Article.requested_url == entry_url)
            )
        ).all()
        alias = session.scalar(
            select(ArticleUrlAlias).where(ArticleUrlAlias.requested_url == entry_url)
        )
        if alias is not None:
            aliased_article = session.get(Article, alias.article_id)
            if aliased_article is not None:
                candidates.append(aliased_article)

        # URL درخواست‌شده ممکن است در Article.requested_url و aliasها به دو رکورد
        # متفاوت اشاره کند. در این حالت هرگز زودهنگام skip نکن؛ مرحلهٔ نهایی‌سازی
        # باید تعارض هویت را ثبت کند، نه اینکه یک رکورد دلخواه را پنهان کند.
        unique_candidates = {article.id: article for article in candidates}
        if len(unique_candidates) != 1:
            return False

        article = next(iter(unique_candidates.values()))
        return article.status in {"extracted", "published"} and bool(article.extracted_text.strip())


def _process_source(
    session_factory: sessionmaker[Session],
    source_id: UUID,
    fetcher: Fetcher | None,
    check_lease: Callable[[], float],
) -> list[_ArticleOutcome]:
    """تمام شبکه و استخراج را بیرون از تراکنش نوشتن انجام می‌دهد."""
    with session_factory() as session:
        source_row = session.execute(
            select(Source.url, Source.enabled).where(Source.id == source_id)
        ).one_or_none()
    if source_row is None or not source_row.enabled:
        return []
    source_url = source_row.url

    response = _fetch_response(
        source_url,
        fetcher,
        timeout_seconds=min(DEFAULT_FETCH_TIMEOUT_SECONDS, check_lease()),
    )
    preloaded_response = response if _is_html_response(response) else None
    if preloaded_response is not None:
        entries = (FeedEntry(url=source_url, title=None, published_at=None),)
    else:
        feed = parse_feed(response.body, response.final_url)
        check_lease()
        entries = feed.entries

    outcomes: list[_ArticleOutcome] = []
    for entry in entries:
        check_lease()
        if _article_is_extracted(session_factory, entry.url):
            continue
        try:
            if preloaded_response is not None:
                article_response = preloaded_response
            else:
                article_response = _fetch_response(
                    entry.url,
                    fetcher,
                    timeout_seconds=min(DEFAULT_FETCH_TIMEOUT_SECONDS, check_lease()),
                )
            check_lease()
            extracted = extract_html(article_response)
            check_lease()
            outcomes.append(
                _ArticleOutcome(
                    entry=entry,
                    response=article_response,
                    extracted=extracted,
                )
            )
        except _LeaseLostError:
            raise
        except Exception as exc:  # noqa: BLE001 - فقط نام کلاس خطا نگهداری می‌شود.
            outcomes.append(
                _ArticleOutcome(
                    entry=entry,
                    response=None,
                    extracted=None,
                    error_type=type(exc).__name__[:100],
                )
            )
    return outcomes


def _existing_article_for_response(
    session: Session,
    *,
    entry_url: str,
    final_url: str,
) -> Article | None:
    by_final = session.scalar(select(Article).where(Article.url == final_url))
    by_request = session.scalar(
        select(Article).where(Article.requested_url == entry_url)
    )
    alias = session.scalar(
        select(ArticleUrlAlias).where(ArticleUrlAlias.requested_url == entry_url)
    )
    by_alias = session.get(Article, alias.article_id) if alias is not None else None
    candidates = [item for item in (by_final, by_request, by_alias) if item is not None]
    ids = {item.id for item in candidates}
    if len(ids) > 1:
        raise ArticleIdentityConflictError("An input URL resolves to conflicting Article records")
    return candidates[0] if candidates else None


def _ensure_alias(session: Session, article: Article, entry_url: str) -> None:
    if entry_url == article.url:
        return
    alias = session.scalar(
        select(ArticleUrlAlias).where(ArticleUrlAlias.requested_url == entry_url)
    )
    if alias is not None:
        if alias.article_id != article.id:
            raise ArticleIdentityConflictError("An input URL is already mapped to another Article")
        return
    try:
        with session.begin_nested():
            session.add(ArticleUrlAlias(article_id=article.id, requested_url=entry_url))
            session.flush()
    except IntegrityError as exc:
        if not _is_alias_url_unique_violation(exc):
            raise
        alias = session.scalar(
            select(ArticleUrlAlias).where(ArticleUrlAlias.requested_url == entry_url)
        )
        if alias is None or alias.article_id != article.id:
            raise ArticleIdentityConflictError(
                "An input URL was concurrently mapped to another Article"
            ) from exc


def _persist_article_outcome(
    session: Session,
    source_id: UUID,
    outcome: _ArticleOutcome,
) -> bool:
    """Article و URL alias را زیر تراکنش قفل‌شدهٔ Job ذخیره می‌کند."""
    if outcome.response is None or outcome.extracted is None:
        return False

    entry_url = outcome.entry.url
    response = outcome.response
    extracted = outcome.extracted
    existing = _existing_article_for_response(
        session,
        entry_url=entry_url,
        final_url=response.final_url,
    )
    if existing is not None:
        _ensure_alias(session, existing, entry_url)
        if existing.status not in {"extracted", "published"} or not existing.extracted_text.strip():
            existing.title = existing.title or extracted.title or outcome.entry.title
            existing.published_at = (
                existing.published_at or extracted.published_at or outcome.entry.published_at
            )
            existing.extracted_text = extracted.text
            existing.content_hash = extracted.content_hash
            existing.status = "extracted"
        return False

    candidate = Article(
        source_id=source_id,
        requested_url=response.requested_url,
        url=response.final_url,
        title=extracted.title or outcome.entry.title,
        published_at=extracted.published_at or outcome.entry.published_at,
        extracted_text=extracted.text,
        content_hash=extracted.content_hash,
        status="extracted",
    )
    try:
        with session.begin_nested():
            session.add(candidate)
            session.flush()
            _ensure_alias(session, candidate, entry_url)
        return True
    except IntegrityError as exc:
        if _is_article_url_unique_violation(exc):
            winner = session.scalar(select(Article).where(Article.url == response.final_url))
            if winner is None:
                raise
            _ensure_alias(session, winner, entry_url)
            return False
        if _is_alias_url_unique_violation(exc):
            alias = session.scalar(
                select(ArticleUrlAlias).where(ArticleUrlAlias.requested_url == entry_url)
            )
            winner = session.get(Article, alias.article_id) if alias is not None else None
            if winner is None or winner.url != response.final_url:
                raise ArticleIdentityConflictError(
                    "An input URL was concurrently mapped to a different Article"
                ) from exc
            return False
        raise


def _commit_job_result(
    session_factory: sessionmaker[Session],
    job_id: UUID,
    attempt: int,
    *,
    outcomes: list[_ArticleOutcome],
    fatal_error_type: str | None,
    current: datetime,
    retry_base_seconds: int,
    retry_max_seconds: int,
) -> JobRunResult:
    """Job، Articleها و Aliasها را در یک تراکنش اتمیک نهایی می‌کند."""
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
        if job is None or job.lease_expires_at is None:
            session.rollback()
            return JobRunResult(status="lease_lost", job_id=job_id)

        lease_expiry = job.lease_expires_at
        if lease_expiry.tzinfo is None:
            lease_expiry = lease_expiry.replace(tzinfo=UTC)
        if lease_expiry <= current:
            session.rollback()
            return JobRunResult(status="lease_lost", job_id=job_id)

        extracted_count = 0
        identity_conflict = False
        for outcome in outcomes:
            if outcome.extracted is None:
                continue
            try:
                # هر Article در savepoint مستقل ذخیره می‌شود تا تعارض یک URL
                # باعث rollback نتایج سالم سایر ورودی‌های همان Feed نشود.
                with session.begin_nested():
                    inserted = _persist_article_outcome(session, job.source_id, outcome)
                if inserted:
                    extracted_count += 1
            except ArticleIdentityConflictError:
                identity_conflict = True

        has_item_failures = any(outcome.error_type is not None for outcome in outcomes)
        failed = fatal_error_type is not None or has_item_failures or identity_conflict
        if identity_conflict and not has_item_failures and fatal_error_type is None:
            # نگاشت متناقض URL با retry رفع نمی‌شود؛ Job به وضعیت نهایی می‌رود.
            status = "failed"
            available_at = None
            error_type = "ArticleIdentityConflictError"
        elif failed:
            if attempt >= job.max_attempts:
                status = "failed"
                available_at = None
            else:
                status = "pending"
                delay = min(retry_base_seconds * (2 ** (attempt - 1)), retry_max_seconds)
                available_at = current + timedelta(seconds=delay)
            error_type = fatal_error_type or (
                "ArticleIdentityConflictError" if identity_conflict else "SourceProcessingError"
            )
        else:
            status = "succeeded"
            available_at = None
            error_type = None

        job.status = status
        job.lease_expires_at = None
        job.finished_at = current if status in {"succeeded", "failed"} else None
        job.last_error_type = error_type
        job.updated_at = current
        if available_at is not None:
            job.available_at = available_at
        session.commit()

        result_status = (
            "failed" if status == "failed" else "retry" if status == "pending" else "succeeded"
        )
        return JobRunResult(
            status=result_status,
            job_id=job_id,
            source_id=job.source_id,
            extracted_articles=extracted_count,
        )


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
    """یک Job را با Lease، heartbeat، fencing و retry محدود اجرا می‌کند."""
    current = _utc_now(now)
    _positive_int(lease_seconds, "lease_seconds", maximum=86_400)
    _positive_int(job_timeout_seconds, "job_timeout_seconds", maximum=86_400)
    _positive_int(retry_base_seconds, "retry_base_seconds", maximum=86_400)
    _positive_int(retry_max_seconds, "retry_max_seconds", maximum=86_400)
    if retry_max_seconds < retry_base_seconds:
        raise ValueError("retry_max_seconds must be >= retry_base_seconds")

    reap_expired_jobs(session_factory, now=current)
    claimed = _claim_next_job(session_factory, current, lease_seconds)
    if claimed is None:
        return JobRunResult(status="idle")

    job_id, source_id, attempt, _max_attempts = claimed
    heartbeat = _LeaseHeartbeat(session_factory, job_id, attempt, current, lease_seconds)
    heartbeat.start()
    deadline = time.monotonic() + job_timeout_seconds

    def check_progress() -> float:
        heartbeat.check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _JobTimeoutError("Job execution deadline exceeded")
        return remaining

    outcomes: list[_ArticleOutcome] = []
    fatal_error_type: str | None = None
    try:
        outcomes = _process_source(session_factory, source_id, fetcher, check_progress)
        check_progress()
    except _LeaseLostError:
        heartbeat.lost_event.set()
    except Exception as exc:  # noqa: BLE001 - فقط نوع خطا ذخیره می‌شود.
        fatal_error_type = type(exc).__name__[:100]
    finally:
        heartbeat.stop()

    if heartbeat.lost_event.is_set():
        return JobRunResult(status="lease_lost", job_id=job_id, source_id=source_id)

    finished_at = heartbeat.current_time()
    result = _commit_job_result(
        session_factory,
        job_id,
        attempt,
        outcomes=outcomes,
        fatal_error_type=fatal_error_type,
        current=finished_at,
        retry_base_seconds=retry_base_seconds,
        retry_max_seconds=retry_max_seconds,
    )
    if result.status == "lease_lost":
        return JobRunResult(status="lease_lost", job_id=job_id, source_id=source_id)
    return result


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
    max_jobs: int | None = None,
) -> WorkerCycleResult:
    """یک schedule slot را enqueue کرده و تمام Jobهای حاضر و آماده را اجرا می‌کند."""
    current = _utc_now(now)
    slot = _schedule_slot(current, poll_interval_minutes)
    if max_jobs is not None:
        _positive_int(max_jobs, "max_jobs", maximum=10_000)

    enqueued = enqueue_enabled_sources(
        session_factory,
        slot,
        max_attempts=max_attempts,
    )
    succeeded = 0
    retried = 0
    failed = 0
    lease_lost = 0
    processed = 0

    while max_jobs is None or processed < max_jobs:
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
        processed += 1
        if result.status == "succeeded":
            succeeded += 1
        elif result.status == "retry":
            retried += 1
        elif result.status == "failed":
            failed += 1
        elif result.status == "lease_lost":
            lease_lost += 1

    return WorkerCycleResult(
        enqueued=enqueued,
        succeeded=succeeded,
        retried=retried,
        failed=failed,
        lease_lost=lease_lost,
    )
