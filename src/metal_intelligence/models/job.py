"""مدل صف پایدار Jobهای دریافت و استخراج منابع خبری."""

from __future__ import annotations

from datetime import datetime
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, validates

from metal_intelligence.db.base import Base


JOB_STATUSES = ("pending", "running", "succeeded", "failed")


class IngestionJob(Base):
    """یک نوبت زمان‌بندی‌شده برای پردازش Source با retry و lease."""

    __tablename__ = "ingestion_jobs"
    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "scheduled_for",
            name="uq_ingestion_jobs_source_schedule",
        ),
        Index("ix_ingestion_jobs_status_available", "status", "available_at"),
        Index("ix_ingestion_jobs_status_lease", "status", "lease_expires_at"),
        CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed')",
            name="status_valid",
        ),
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        CheckConstraint("max_attempts BETWEEN 1 AND 20", name="max_attempts_bounded"),
        CheckConstraint("attempts <= max_attempts", name="attempts_within_limit"),
        CheckConstraint(
            "(status = 'running' AND lease_expires_at IS NOT NULL) OR "
            "(status <> 'running' AND lease_expires_at IS NULL)",
            name="lease_matches_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("sources.id", ondelete="RESTRICT"),
        nullable=False,
    )
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=3,
        server_default=text("3"),
    )
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_type: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    @validates("scheduled_for")
    def require_aware_schedule(self, _key: str, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("scheduled_for must be timezone-aware")
        return value

    @validates("available_at", "lease_expires_at", "finished_at")
    def require_aware_timestamps(
        self, _key: str, value: datetime | None
    ) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("job timestamps must be timezone-aware")
        return value

    @validates("max_attempts")
    def validate_max_attempts(self, _key: str, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 20:
            raise ValueError("max_attempts must be an integer between 1 and 20")
        return value

    @validates("attempts")
    def validate_attempts(self, _key: str, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("attempts must be a nonnegative integer")
        return value
