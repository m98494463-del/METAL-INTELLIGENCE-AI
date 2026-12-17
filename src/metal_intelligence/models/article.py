"""مدل مقالهٔ دریافت‌شده از یکی از منابع پیکربندی‌شده."""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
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
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from metal_intelligence.db.base import Base
from metal_intelligence.urls import normalize_source_url

if TYPE_CHECKING:
    from metal_intelligence.models.source import Source

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class Article(Base):
    """مقاله با URL اصلی منبع، تاریخ انتشار واقعی و وضعیت‌های مستقل پردازش/حقوق نشر."""

    __tablename__ = "articles"
    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "original_url",
            name="uq_articles_source_original_url",
        ),
        Index("ix_articles_source_published_at", "source_id", "published_at"),
        Index("ix_articles_content_hash", "content_hash"),
        CheckConstraint(
            "processing_status IN ('pending', 'processing', 'extracted', 'failed')",
            name="processing_status_valid",
        ),
        CheckConstraint(
            "copyright_status IN ('unknown', 'review_required', 'cleared', 'restricted')",
            name="copyright_status_valid",
        ),
        CheckConstraint(
            "content_hash IS NULL OR length(content_hash) = 64",
            name="content_hash_length",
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
    original_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    title: Mapped[str | None] = mapped_column(String(1000))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    content: Mapped[str | None] = mapped_column(Text)
    content_hash: Mapped[str | None] = mapped_column(String(64))
    processing_status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    copyright_status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="unknown",
        server_default=text("'unknown'"),
    )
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

    source: Mapped[Source] = relationship(back_populates="articles")

    @validates("original_url")
    def validate_and_normalize_original_url(self, _key: str, value: str) -> str:
        """فقط URL ورودی خبر را نرمال می‌کند؛ canonical صفحه در این تصمیم دخیل نیست."""
        return normalize_source_url(value)

    @validates("published_at")
    def validate_published_at(self, _key: str, value: datetime | None) -> datetime | None:
        """تاریخ انتشار باید timezone صریح داشته باشد؛ زمان دریافت جایگزین آن نیست."""
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("published_at must be timezone-aware")
        return value

    @validates("content")
    def hash_content(self, _key: str, value: str | None) -> str | None:
        """با هر تغییر متن، hash از خود متن محاسبه می‌شود."""
        if value is not None and not isinstance(value, str):
            raise TypeError("content must be text or None")
        self.content_hash = (
            hashlib.sha256(value.encode("utf-8")).hexdigest() if value is not None else None
        )
        return value

    @validates("content_hash")
    def validate_content_hash(self, _key: str, value: str | None) -> str | None:
        """در صورت وجود، hash باید SHA-256 متن و هگزادسیمال کوچک باشد."""
        if value is not None and not _SHA256_RE.fullmatch(value):
            raise ValueError("content_hash must be a lowercase SHA-256 hex digest")
        current_content = self.__dict__.get("content")
        if value is not None and current_content is not None:
            expected = hashlib.sha256(current_content.encode("utf-8")).hexdigest()
            if value != expected:
                raise ValueError("content_hash does not match content")
        return value
