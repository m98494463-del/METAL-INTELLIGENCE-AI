"""مدل بازبین و تاریخچهٔ تغییر وضعیت بازبینی مقاله."""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from metal_intelligence.db.base import Base


class Reviewer(Base):
    """هویت بازبین ثبت‌شده در یک ارائه‌دهندهٔ هویت معتبر."""

    __tablename__ = "reviewers"
    __table_args__ = (
        UniqueConstraint("identity_provider", "subject", name="uq_reviewer_identity"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    identity_provider: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ArticleReviewEvent(Base):
    """رویداد ثبت‌شده برای ممیزی تصمیم بازبینی."""

    __tablename__ = "article_review_events"
    __table_args__ = (
        CheckConstraint("decision IN ('approved', 'rejected')", name="review_decision"),
        Index("ix_article_review_events_article_id", "article_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # سابقهٔ ممیزی با حذف مقاله از بین نمی‌رود: RESTRICT است و حذف مقاله
    # تا تعیین تکلیف رویدادها (بایگانی یا حذف نرم) در دیتابیس رد می‌شود.
    article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("articles.id", ondelete="RESTRICT"), nullable=False
    )
    reviewer_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("reviewers.id", ondelete="RESTRICT"), nullable=False
    )
    previous_status: Mapped[str] = mapped_column(String(20), nullable=False)
    decision: Mapped[str] = mapped_column(String(20), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # مبنای حقوقی اعلام‌شده در لحظهٔ تأیید؛ برای ممیزی جدا از رکورد مقاله نگه داشته می‌شود.
    legal_basis: Mapped[str | None] = mapped_column(String(50), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
