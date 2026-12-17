"""مدل منبع خبری قابل‌پیکربندی."""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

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
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from metal_intelligence.db.base import Base
from metal_intelligence.urls import normalize_source_url

if TYPE_CHECKING:
    from metal_intelligence.models.article import Article
    from metal_intelligence.models.job import IngestionJob

SOURCE_CONFIG_TYPE = JSON().with_variant(JSONB(), "postgresql")


class Source(Base):
    """یک منبع خبر یا مقاله که توسط مدیر سامانه تعریف می‌شود."""

    __tablename__ = "sources"
    __table_args__ = (
        Index("ix_sources_enabled", "enabled"),
        CheckConstraint(
            "url LIKE 'http://%' OR url LIKE 'https://%'",
            name="url_http_scheme",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    url: Mapped[str] = mapped_column(String(2048), nullable=False, unique=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    articles: Mapped[list["Article"]] = relationship(
        back_populates="source",
        passive_deletes=True,
    )
    jobs: Mapped[list["IngestionJob"]] = relationship(
        back_populates="source",
        passive_deletes=True,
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
