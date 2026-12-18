"""مدل مقالهٔ ذخیره‌شده از یک منبع."""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, validates

from metal_intelligence.db.base import Base

# چرخهٔ حیات مقاله: new (دریافت‌شده) → extracted (محتوا پردازش‌شده).
# وضعیت published تنها پس از تأیید محتوایی و حقوقی و انتشار Draft در WordPress
# (مرحلهٔ بعدی) تنظیم می‌شود.
ARTICLE_STATUSES = ("new", "extracted", "published")


class Article(Base):
    """یک مقالهٔ دریافت‌شده از منبع با محتوای استخراج‌شده."""

    __tablename__ = "articles"
    __table_args__ = (
        Index("ix_articles_source_id", "source_id"),
        Index("ix_articles_status", "status"),
        Index("ix_articles_requested_url", "requested_url"),
        CheckConstraint(
            "status IN ('new', 'extracted', 'published')",
            name="article_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("sources.id", ondelete="CASCADE"),
        nullable=False,
    )
    # URL درخواستی منبع؛ ممکن است پیش از redirect با URL نهایی یکسان نباشد.
    # این ستون جست‌وجوی تکراری را بدون دریافت دوبارهٔ HTTP ممکن می‌کند.
    requested_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    # URL نهایی پس از redirectها؛ همیشه canonical و یکتا است.
    url: Mapped[str] = mapped_column(String(2048), nullable=False, unique=True)
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    extracted_text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="new",
        server_default=text("'new'"),
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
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

    @validates("title")
    def truncate_title(self, _key: str, value: str | None) -> str | None:
        """عنوان را به سقف ستون (۵۰۰ نویسه) کوتاه می‌کند.

        عنوان‌های غیرعادی از صفحات خراب نباید کل دور Worker را با
        DataError بشکنند؛ کوتاه‌سازی در لایهٔ مدل، همهٔ مسیرهای نوشتن
        را پوشش می‌دهد.
        """
        if value is None:
            return None
        return value[:500]


class ArticleUrlAlias(Base):
    """URL درخواستی جایگزین که به همان مقاله می‌رسد.

    چند منبع می‌توانند پس از redirect به یک URL نهایی برسند. برای هر
    URL درخواستی یک alias ذخیره می‌شود تا اجرای بعدی Worker بتواند همهٔ
    منابع را بدون دریافت مجدد HTTP شناسایی کند.
    """

    __tablename__ = "article_url_aliases"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("articles.id", ondelete="CASCADE"),
        nullable=False,
    )
    requested_url: Mapped[str] = mapped_column(String(2048), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
