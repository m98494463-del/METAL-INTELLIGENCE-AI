"""صف پایدار PostgreSQL برای پردازش Sourceهای فعلی.

این ماژول منطق دریافت Feed یا استخراج مقاله را کپی نمی‌کند. Job فقط نوبت
پردازش یک Source است؛ اجرای واقعی از طریق ``worker.run_once`` و
``services.feeds.poll_feed_source`` انجام می‌شود. بنابراین Feed هنوز فقط لینک
کشف می‌کند و محتوا‌ی آن مستقیماً Article نمی‌شود.
"""

from __future__ import annotations

import inspect
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.fetching import FetchResponse, fetch_url
from metal_intelligence.models import IngestionJob, Source
from metal_intelligence.worker import LeaseLostError, WorkerRunSummary, run_once

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_POLL_INTERVAL_MINUTES = 15
DEFAULT_JOB_LEASE_SECONDS = 1800
DEFAULT_JOB_TIMEOUT_SECONDS = 300
DEFAULT_RETRY_BASE_SECONDS = 30
DEFAULT_RETRY_MAX_SECONDS = 3600
DEFAULT_FETCH_TIMEOUT_SECONDS = 15
_MAX_JOB_ATTEMPTS = 20

# نام private قبلی برای سازگاری با callerهای آزمون نگه‌داری می‌شود.
_LeaseLostError = LeaseLostError


class _JobTimeoutError(RuntimeError):
    """سقف کل زمان اجرای یک Job تمام شده است."""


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


Fetcher = Callable[..., FetchResponse]


def _utc_now(value: datetime | None = None) -> datetime:
    current = value or datetime.now(UTC)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("Worker timestamps must be timezone-aware")
    return current.astimezone(UTC)


def _database_utc(value: datetime) -> datetime:
    """Normalize a datetime loaded from SQLite or PostgreSQL."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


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


def _safe_error_type(value: object, fallback: str = "SourceProcessingError") -> str:
    """فقط شناسهٔ امن کلاس خطا را در صف ذخیره می‌کند."""
    if isinstance(value, str) and value.isidentifier() and len(value) <= 100:
        return value
    return fallback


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
                # Savepoint تعارض زمان‌بندی هم‌زمان را بدون abort کردن تراکنش
                # اصلی حل می‌کند؛ خطاهای FK/CHECK/schema به caller می‌رسند.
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
    """Jobهای running منقضی‌شده‌ای را که تلاش‌ها را مصرف کرده‌اند نهایی می‌کند."""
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
    *,
    current_factory: Callable[[], datetime] | None = None,
) -> tuple[UUID, UUID, int, int] | None:
    """Claim اتمیک با SKIP LOCKED؛ attempts همان fencing token است."""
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

        # The row lock may have waited longer than the initial timestamp.
        # Start the new lease from the time the lock was actually acquired.
        if current_factory is not None:
            current = _utc_now(current_factory())
        job.status = "running"
        job.attempts += 1
        job.lease_expires_at = current + timedelta(seconds=lease_seconds)
        job.last_error_type = None
        job.finished_at = None
        claimed = (job.id, job.source_id, job.attempts, job.max_attempts)
        session.commit()
        return claimed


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
        bind = getattr(self._session_factory, "kw", {}).get("bind")
        self._memory_sqlite = (
            bind is not None
            and bind.dialect.name == "sqlite"
            and bind.url.database in (None, "", ":memory:")
        )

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
        # SQLite in-memory هر اتصال جدید را به دیتابیس جدا می‌فرستد؛ بررسی
        # مالکیت در همان Session پردازش انجام می‌شود و thread راه نمی‌افتد.
        if self._memory_sqlite:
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
        if self._memory_sqlite:
            # اتصال جدا در SQLite in-memory دیتابیس متفاوتی می‌سازد. مالک در
            # lock_owner با همان Session پردازش بررسی می‌شود.
            return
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

    def lock_owner(self, session: Session) -> None:
        """مالکیت را در تراکنش نوشت Source نیز با FOR UPDATE ثابت می‌کند."""
        if self._memory_sqlite:
            if self.lost_event.is_set():
                raise _LeaseLostError("Job lease is no longer owned by this attempt")
        else:
            self.check()
        try:
            owner = session.scalar(
                select(IngestionJob)
                .where(
                    IngestionJob.id == self._job_id,
                    IngestionJob.status == "running",
                    IngestionJob.attempts == self._attempt,
                )
                .with_for_update()
            )
        except Exception as exc:
            self.lost_event.set()
            raise _LeaseLostError("Job lease ownership could not be locked") from exc
        if owner is None or owner.lease_expires_at is None:
            self.lost_event.set()
            raise _LeaseLostError("Job lease is no longer owned by this attempt")
        # Re-read the clock after FOR UPDATE; waiting for the lock must not
        # validate a lease that expired while we were waiting.
        if _database_utc(owner.lease_expires_at) <= self.current_time():
            self.lost_event.set()
            raise _LeaseLostError("Job lease is no longer owned by this attempt")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=max(1.0, self._interval * 2))


def _invoke_fetcher(fetcher: Fetcher, url: str, kwargs: dict) -> FetchResponse:
    """از doubleهای سادهٔ آزمون نیز پشتیبانی می‌کند؛ fetcher واقعی همهٔ kwargs را دارد."""
    if not kwargs:
        return fetcher(url)
    try:
        parameters = inspect.signature(fetcher).parameters
        accepts_kwargs = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        ) or all(name in parameters for name in kwargs)
    except (TypeError, ValueError):
        accepts_kwargs = True
    if accepts_kwargs:
        return fetcher(url, **kwargs)
    # یک double ساده ممکن است Conditional GET را پشتیبانی نکند؛ حذف این kwargs
    # فقط درخواست کامل را نتیجه می‌دهد و هرگز امنیت fetch واقعی را تضعیف نمی‌کند.
    return fetcher(url)


def _process_source(
    session_factory: sessionmaker[Session],
    source_id: UUID,
    fetcher: Fetcher | None,
    *,
    job_id: UUID,
    attempt: int,
    heartbeat: _LeaseHeartbeat,
    check_progress: Callable[[], float],
) -> WorkerRunSummary:
    """یک Source را از مسیر استاندارد Worker و با guard Lease پردازش می‌کند."""

    def queued_fetch(url: str, **kwargs) -> FetchResponse:
        remaining = check_progress()
        if fetcher is None:
            kwargs["timeout"] = min(DEFAULT_FETCH_TIMEOUT_SECONDS, remaining)
            return fetch_url(url, **kwargs)
        return _invoke_fetcher(fetcher, url, kwargs)

    def guard(session: Session) -> None:
        check_progress()
        heartbeat.lock_owner(session)

    return run_once(
        session_factory,
        fetch=queued_fetch,
        source_ids=(source_id,),
        before_commit=guard,
    )


def _commit_job_result(
    session_factory: sessionmaker[Session],
    job_id: UUID,
    attempt: int,
    *,
    error_type: str | None,
    extracted_count: int,
    current: datetime,
    retry_base_seconds: int,
    retry_max_seconds: int,
    current_factory: Callable[[], datetime] | None = None,
) -> JobRunResult:
    """وضعیت Job را با قفل و fencing اتمیک نهایی می‌کند."""
    current = _utc_now(current)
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
        if current_factory is not None:
            # Use a fresh timestamp after waiting for the row lock, including
            # for retry backoff and terminal timestamps.
            current = _utc_now(current_factory())

        lease_expiry = _database_utc(job.lease_expires_at)
        if lease_expiry <= current:
            session.rollback()
            return JobRunResult(status="lease_lost", job_id=job_id)

        source_id = job.source_id
        max_attempts = job.max_attempts
        if error_type is None:
            status = "succeeded"
            available_at = None
            final_error = None
        elif attempt >= max_attempts:
            status = "failed"
            available_at = None
            final_error = error_type
        else:
            status = "pending"
            delay = min(
                retry_base_seconds * (2 ** max(0, attempt - 1)),
                retry_max_seconds,
            )
            available_at = current + timedelta(seconds=delay)
            final_error = error_type

        job.status = status
        job.lease_expires_at = None
        job.finished_at = current if status in {"succeeded", "failed"} else None
        job.last_error_type = final_error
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
            source_id=source_id,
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

    run_started_monotonic = time.monotonic()

    def current_time() -> datetime:
        if now is None:
            return _utc_now()
        elapsed = max(0.0, time.monotonic() - run_started_monotonic)
        return current + timedelta(seconds=elapsed)

    reap_expired_jobs(session_factory, now=current_time())
    claimed = _claim_next_job(
        session_factory,
        current,
        lease_seconds,
        current_factory=current_time,
    )
    if claimed is None:
        return JobRunResult(status="idle")

    job_id, source_id, attempt, _max_attempts = claimed
    heartbeat = _LeaseHeartbeat(
        session_factory,
        job_id,
        attempt,
        current_time(),
        lease_seconds,
    )
    heartbeat.start()
    deadline = time.monotonic() + job_timeout_seconds

    def check_progress() -> float:
        heartbeat.check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _JobTimeoutError("Job execution deadline exceeded")
        return remaining

    error_type: str | None = None
    extracted_count = 0
    try:
        summary = _process_source(
            session_factory,
            source_id,
            fetcher,
            job_id=job_id,
            attempt=attempt,
            heartbeat=heartbeat,
            check_progress=check_progress,
        )
        check_progress()
        failed_outcome = next((outcome for outcome in summary.outcomes if not outcome.ok), None)
        if summary.failed or failed_outcome is not None:
            error_type = _safe_error_type(
                failed_outcome.error if failed_outcome is not None else None
            )
        extracted_count = summary.extracted
    except _LeaseLostError:
        heartbeat.lost_event.set()
    except Exception as exc:  # noqa: BLE001 - فقط نوع خطا ذخیره می‌شود.
        error_type = _safe_error_type(type(exc).__name__)
    finally:
        heartbeat.stop()

    if heartbeat.lost_event.is_set():
        return JobRunResult(status="lease_lost", job_id=job_id, source_id=source_id)

    result = _commit_job_result(
        session_factory,
        job_id,
        attempt,
        error_type=error_type,
        extracted_count=extracted_count,
        current=current_time(),
        retry_base_seconds=retry_base_seconds,
        retry_max_seconds=retry_max_seconds,
        current_factory=current_time,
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
    """یک schedule slot را enqueue کرده و Jobهای آماده را اجرا می‌کند."""
    current = _utc_now(now)
    cycle_started_monotonic = time.monotonic()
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
        # A cycle can outlive a lease.  Anchor every claim to monotonic elapsed
        # time instead of reusing the cycle's initial wall-clock timestamp.
        job_now = current + timedelta(seconds=max(0.0, time.monotonic() - cycle_started_monotonic))
        result = run_next_job(
            session_factory,
            fetcher=fetcher,
            now=job_now,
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


__all__ = [
    "JobRunResult",
    "WorkerCycleResult",
    "enqueue_enabled_sources",
    "reap_expired_jobs",
    "run_next_job",
    "run_worker_cycle",
]
