"""مدل‌های feed: وضعیت دریافت مشروط و شناسه‌های یکتای آیتم‌های RSS/Atom.

idempotency پایش feed روی unique(feed_source_id, entry_key) سوار است:
کلید از GUID/ID یا لینک نرمال‌شده ساخته می‌شود و pollهای مکرر رکورد
تکراری نمی‌سازند. محتوای feed هرگز مستقیم مقاله نمی‌شود؛ لینک معتبر
به‌صورت Source صفحه‌ای materialize می‌شود تا از مسیر استاندارد
دریافت/استخراج/بازبینی عبور کند.
"""

import uuid
from datetime import datetime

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
)
from sqlalchemy.orm import Mapped, mapped_column, validates

from metal_intelligence.db.base import Base


class FeedState(Base):
    """وضعیت آخرین poll یک منبع از نوع feed (رکورد 1:1 با sources).

    etag و last_modified برای Conditional GET ذخیره می‌شوند؛ مقادیر
    پیش از نوشتن پاک‌سازی می‌شوند (سقف طول و بدون نویسهٔ کنترلی) تا
    هیچ‌گاه به‌عنوان هدر درخواست بازتاب داده نشوند. last_error فقط
    نام کلاس خطا را نگه می‌دارد؛ پیام خطا می‌تواند دادهٔ غیرعمومی
    داشته باشد.
    """

    __tablename__ = "feed_states"

    source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("sources.id", ondelete="CASCADE"),
        primary_key=True,
    )
    etag: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    last_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(100), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class FeedEntry(Base):
    """یک آیتم مشاهده‌شدهٔ feed با شناسهٔ پایدار برای جلوگیری از تکرار.

    entry_key ترکیب پیشوند نوع شناسه و مقدار آن است (GUID/ID در اولویت،
    در نبود آن لینک نرمال‌شده؛ مقدار بسیار بلند به hash تبدیل می‌شود).
    materialized_source_id به Source صفحه‌ایِ ساخته‌شده از لینک اشاره
    می‌کند و با حذف آن منبع NULL می‌شود؛ خود entry به‌عنوان سابقهٔ
    مشاهده می‌ماند تا pollهای بعدی دوباره منبع نسازند. first_seen_at
    نخستین مشاهده و last_changed_at آخرین تغییر محتوای آیتم است.
    """

    __tablename__ = "feed_entries"
    __table_args__ = (
        Index("ix_feed_entries_feed_source_id", "feed_source_id"),
        # لنگر idempotency پایش feed: باید با تعریف migration هماهنگ بماند.
        UniqueConstraint(
            "feed_source_id",
            "entry_key",
            name="uq_feed_entries_source_entry_key",
        ),
        CheckConstraint(
            "entry_key LIKE 'guid:%' OR entry_key LIKE 'link:%'",
            name="feed_entry_key_prefix",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    feed_source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("sources.id", ondelete="CASCADE"), nullable=False
    )
    entry_key: Mapped[str] = mapped_column(String(2200), nullable=False)
    guid: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    link: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # عمداً unique نیست: دو feed مختلف می‌توانند به یک منبع صفحه‌ای مشترک
    # برسند؛ هویت entry همان (feed_source_id, entry_key) است.
    materialized_source_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("sources.id", ondelete="SET NULL"),
        nullable=True,
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    @validates("title")
    def truncate_title(self, _key: str, value: str | None) -> str | None:
        """عنوان feed را به سقف ستون (۵۰۰ نویسه) کوتاه می‌کند.

        مثل Article.title: عنوان بلند از feed بدفرمت نباید نوشتن روی
        PostgreSQL را با DataError بشکند.
        """
        if value is None:
            return None
        return value[:500]
