"""تست‌های هم‌زمانی صف که روی PostgreSQL واقعی اجرا می‌شوند."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, inspect, select
from sqlalchemy.orm import sessionmaker

from metal_intelligence.models import IngestionJob, Source
from metal_intelligence.worker_queue import (
    _claim_next_job,
    _LeaseHeartbeat,
    enqueue_enabled_sources,
    reap_expired_jobs,
)

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL is required for PostgreSQL queue tests",
)


def _factory():
    engine = create_engine(
        os.environ["TEST_DATABASE_URL"],
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
    )
    return engine, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _cleanup(factory, source_ids: list) -> None:
    if not source_ids:
        return
    with factory() as session:
        # درgestion_jobs با RESTRICT به Source وصل است؛ ابتدا Jobها را پاک کنید.
        session.execute(delete(IngestionJob).where(IngestionJob.source_id.in_(source_ids)))
        session.execute(delete(Source).where(Source.id.in_(source_ids)))
        session.commit()


def test_concurrent_schedulers_create_one_job_per_source_and_slot():
    engine, factory = _factory()
    now = datetime(2036, 1, 1, 10, 0, tzinfo=UTC)
    source_id = None
    try:
        with factory() as session:
            source = Source(name="Concurrent queue source", url=f"https://example.com/{uuid4()}")
            session.add(source)
            session.commit()
            source_id = source.id

        with ThreadPoolExecutor(max_workers=2) as executor:
            counts = list(
                executor.map(lambda _index: enqueue_enabled_sources(factory, now), range(2))
            )

        assert sorted(counts) == [0, 1]
        with factory() as session:
            jobs = session.scalars(
                select(IngestionJob).where(IngestionJob.source_id == source_id)
            ).all()
            assert len(jobs) == 1
            assert jobs[0].scheduled_for == now
    finally:
        _cleanup(factory, [source_id] if source_id is not None else [])
        engine.dispose()


def test_skip_locked_claims_an_unlocked_job_without_waiting_for_locked_row():
    engine, factory = _factory()
    now = datetime(2036, 1, 2, 10, 0, tzinfo=UTC)
    source_ids: list = []
    holder = None
    try:
        # Jobهای سایر آزمون‌ها نباید در این claim دخالت کنند.
        with factory() as session:
            session.execute(delete(IngestionJob))
            session.commit()
            sources = [
                Source(name=f"SKIP LOCKED queue {index}", url=f"https://example.com/{uuid4()}")
                for index in range(2)
            ]
            session.add_all(sources)
            session.flush()
            source_ids = [source.id for source in sources]
            session.add_all(
                [
                    IngestionJob(
                        source_id=source_id,
                        scheduled_for=now,
                        available_at=now,
                    )
                    for source_id in source_ids
                ]
            )
            session.commit()

        holder = factory()
        holder.begin()
        locked_job = holder.scalar(
            select(IngestionJob).where(IngestionJob.source_id == source_ids[0]).with_for_update()
        )
        assert locked_job is not None

        claimed = _claim_next_job(factory, now, lease_seconds=60)
        assert claimed is not None
        claimed_job_id, claimed_source_id, claimed_attempt, _ = claimed
        assert claimed_source_id != source_ids[0]
        assert claimed_attempt == 1
        assert claimed_job_id != locked_job.id

        with factory() as session:
            claimed_job = session.get(IngestionJob, claimed_job_id)
            assert claimed_job is not None
            assert claimed_job.status == "running"
            assert claimed_job.lease_expires_at is not None
    finally:
        if holder is not None:
            holder.rollback()
            holder.close()
        _cleanup(factory, source_ids)
        engine.dispose()


def test_expired_worker_lease_can_be_reclaimed_then_reaped_after_last_attempt():
    engine, factory = _factory()
    now = datetime.now(UTC)
    source_id = None
    try:
        with factory() as session:
            session.execute(delete(IngestionJob))
            session.commit()
            source = Source(name="Queue crash recovery", url=f"https://example.com/{uuid4()}")
            session.add(source)
            session.flush()
            source_id = source.id
            session.add(
                IngestionJob(
                    source_id=source.id,
                    scheduled_for=now - timedelta(minutes=15),
                    status="running",
                    attempts=1,
                    max_attempts=2,
                    available_at=now - timedelta(minutes=15),
                    lease_expires_at=now - timedelta(seconds=1),
                )
            )
            session.commit()

        assert reap_expired_jobs(factory, now=now) == 0
        reclaimed = _claim_next_job(factory, now, lease_seconds=60)
        assert reclaimed is not None
        job_id, claimed_source_id, attempt, max_attempts = reclaimed
        assert claimed_source_id == source_id
        assert attempt == 2
        assert max_attempts == 2

        with factory() as session:
            job = session.get(IngestionJob, job_id)
            assert job is not None
            job.lease_expires_at = now - timedelta(seconds=1)
            session.commit()

        assert reap_expired_jobs(factory, now=now) == 1
        with factory() as session:
            job = session.get(IngestionJob, job_id)
            assert job is not None
            assert job.status == "failed"
            assert job.lease_expires_at is None
            assert job.last_error_type == "WorkerLeaseExpired"
        assert _claim_next_job(factory, now, lease_seconds=60) is None
    finally:
        _cleanup(factory, [source_id] if source_id is not None else [])
        engine.dispose()


def test_postgres_heartbeat_renews_only_the_current_fenced_attempt():
    engine, factory = _factory()
    now = datetime.now(UTC)
    source_id = None
    try:
        with factory() as session:
            session.execute(delete(IngestionJob))
            session.commit()
            source = Source(name="Queue heartbeat", url=f"https://example.com/{uuid4()}")
            session.add(source)
            session.flush()
            source_id = source.id
            job = IngestionJob(
                source_id=source.id,
                scheduled_for=now,
                status="running",
                attempts=1,
                max_attempts=3,
                available_at=now,
                lease_expires_at=now + timedelta(seconds=5),
            )
            session.add(job)
            session.commit()
            job_id = job.id

        heartbeat = _LeaseHeartbeat(
            factory,
            job_id,
            attempt=1,
            started_at=now,
            lease_seconds=60,
        )
        assert heartbeat.renew_once() is True
        with factory() as session:
            job = session.get(IngestionJob, job_id)
            assert job is not None
            assert job.lease_expires_at is not None
            assert job.lease_expires_at >= now + timedelta(seconds=59)

            job.attempts = 2
            job.lease_expires_at = now + timedelta(minutes=5)
            session.commit()

        assert heartbeat.renew_once() is False
        with factory() as session:
            job = session.get(IngestionJob, job_id)
            assert job is not None
            assert job.attempts == 2
            assert job.lease_expires_at == now + timedelta(minutes=5)
    finally:
        _cleanup(factory, [source_id] if source_id is not None else [])
        engine.dispose()


def test_queue_job_source_foreign_key_is_restrict():
    engine, _factory_value = _factory()
    try:
        inspector = inspect(engine)
        job_fks = inspector.get_foreign_keys("ingestion_jobs")
        source_fk = next(fk for fk in job_fks if fk["referred_table"] == "sources")
        assert source_fk["options"].get("ondelete", "").upper() == "RESTRICT"
    finally:
        engine.dispose()
