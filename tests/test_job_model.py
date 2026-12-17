"""آزمون محدودیت‌ها و idempotency مدل IngestionJob."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from metal_intelligence.db.base import Base
from metal_intelligence.models import IngestionJob, Source


@pytest.fixture
def session():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db_session:
        yield db_session
    engine.dispose()


def test_job_defaults_and_source_relationship(session):
    source = Source(name="Mining feed", url="https://news.example/feed.xml")
    job = IngestionJob(
        source=source,
        scheduled_for=datetime(2025, 3, 20, 10, 0, tzinfo=timezone.utc),
    )
    session.add(job)
    session.commit()

    saved = session.scalar(select(IngestionJob).where(IngestionJob.id == job.id))
    assert saved is not None
    assert saved.status == "pending"
    assert saved.attempts == 0
    assert saved.max_attempts == 3
    assert saved.lease_expires_at is None
    assert saved.last_error_type is None
    assert saved.source.name == "Mining feed"


def test_job_unique_schedule_prevents_duplicate_enqueue(session):
    source = Source(name="Mining feed", url="https://news.example/feed.xml")
    scheduled_for = datetime(2025, 3, 20, 10, 0, tzinfo=timezone.utc)
    session.add_all(
        [
            IngestionJob(source=source, scheduled_for=scheduled_for),
            IngestionJob(source=source, scheduled_for=scheduled_for),
        ]
    )
    with pytest.raises(IntegrityError):
        session.commit()


def test_job_requires_timezone_aware_schedule(session):
    with pytest.raises(ValueError, match="timezone-aware"):
        IngestionJob(
            source=Source(name="Mining feed", url="https://news.example/feed.xml"),
            scheduled_for=datetime(2025, 3, 20, 10, 0),
        )


@pytest.mark.parametrize("max_attempts", [0, -1, 21, True, 1.5])
def test_job_rejects_unbounded_or_invalid_retry_counts(session, max_attempts):
    with pytest.raises(ValueError):
        IngestionJob(
            source=Source(name="Mining feed", url="https://news.example/feed.xml"),
            scheduled_for=datetime(2025, 3, 20, 10, 0, tzinfo=timezone.utc),
            max_attempts=max_attempts,
        )


@pytest.mark.parametrize("attempts", [-1, True, 2.5])
def test_job_rejects_invalid_attempt_counts(session, attempts):
    with pytest.raises(ValueError):
        IngestionJob(
            source=Source(name="Mining feed", url="https://news.example/feed.xml"),
            scheduled_for=datetime(2025, 3, 20, 10, 0, tzinfo=timezone.utc),
            attempts=attempts,
        )
