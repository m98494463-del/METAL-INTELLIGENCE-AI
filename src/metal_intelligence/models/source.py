"""مدل منبع خبری قابل‌پیکربندی."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, validates

from metal_intelligence.db.base import Base
from metal_intelligence.urls import normalize_source_url

SOURCE_CONFIG_TYPE = JSON().with_variant(JSONB(), "postgresql")

# انواع منبع: صفحهٔ منفرد مقاله یا feed کامل (RSS/Atom). مقدار پیش‌فرض 'page'
# رفتار همهٔ رکوردها و تست‌های پیشین را بدون تغییر نگه می‌دارد.
SOURCE_KIND_PAGE = "page"
SOURCE_KIND_FEED = "feed"
SOURCE_KINDS = (SOURCE_KIND_PAGE, SOURCE_KIND_FEED)


class Source(Base):
    """یک منبع خبر یا مقاله که توسط مدیر سامانه تعریف می‌شود."""

    __tablename__ = "sources"
    __table_args__ = (
        Index("ix_sources_enabled", "enabled"),
        CheckConstraint(
            "url LIKE 'http://%' OR url LIKE 'https://%'",
            name="url_http_scheme",
        ),
        CheckConstraint(
            "kind IN ('page', 'feed')",
            name="source_kind",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    url: Mapped[str] = mapped_column(String(2048), nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=SOURCE_KIND_PAGE,
        server_default=text("'page'"),
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    config: Mapped[dict[str, Any]] = mapped_column(
        SOURCE_CONFIG_TYPE,
        nullable=False,
        default=dict,
        server_default=text("'{}'"),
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

    @validates("url")
    def validate_and_normalize_url(self, _key: str, value: str) -> str:
        """URL را پیش از ذخیره canonical می‌کند و scheme ناامن را رد می‌کند."""
        return normalize_source_url(value)
