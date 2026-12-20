"""مدل مقالهٔ ذخیره‌شده از یک منبع."""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, validates

from metal_intelligence.db.base import Base

# Article.status tracks the ingestion/extraction lifecycle, not WordPress state.
# Creating a WordPress Draft leaves Article.status="extracted"; the external
# operation lifecycle is tracked independently by WordPressPublication.status.
# "published" is reserved for an explicitly confirmed public publication.
ARTICLE_STATUSES = ("new", "extracted", "published")
REVIEW_STATUSES = ("pending", "approved", "rejected")
# مبنای حقوقی انتشار؛ فقط برای تأیید معنا دارد و در رد باید تهی بماند.
LEGAL_BASES = ("licensed", "permission", "fair_use", "public_domain", "excerpt_only")
_LEGAL_BASIS_SQL = ", ".join(f"'{basis}'" for basis in LEGAL_BASES)
# تأیید بدون مبنای حقوقی معتبر مجاز نیست: بازبینی باید محتوایی «و» حقوقی باشد.
_EXCERPT_ATTRIBUTION_CHECK = (
    "(approved_excerpt IS NULL AND excerpt_source_url IS NULL "
    "AND excerpt_start_offset IS NULL AND excerpt_end_offset IS NULL "
    "AND excerpt_reviewed_by IS NULL AND excerpt_reviewed_at IS NULL "
    "AND excerpt_source_hash IS NULL) OR "
    "(approved_excerpt IS NOT NULL AND length(trim(approved_excerpt)) > 0 "
    "AND excerpt_source_url IS NOT NULL AND excerpt_start_offset IS NOT NULL "
    "AND excerpt_end_offset IS NOT NULL AND excerpt_start_offset >= 0 "
    "AND excerpt_end_offset > excerpt_start_offset "
    "AND excerpt_reviewed_by IS NOT NULL AND excerpt_reviewed_at IS NOT NULL "
    "AND excerpt_source_hash IS NOT NULL)"
)
_REVIEW_ATTRIBUTION_CHECK = (
    "(review_status = 'pending' AND reviewed_by IS NULL AND reviewed_at IS NULL "
    "AND legal_basis IS NULL) OR "
    "(review_status = 'rejected' AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL "
    "AND legal_basis IS NULL) OR "
    "(review_status = 'approved' AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL "
    "AND legal_basis IS NOT NULL)"
)


class Article(Base):
    """یک مقالهٔ دریافت‌شده از منبع با محتوای استخراج‌شده و وضعیت بازبینی مستقل."""

    __tablename__ = "articles"
    __table_args__ = (
        Index("ix_articles_source_id", "source_id"),
        Index("ix_articles_status", "status"),
        Index("ix_articles_requested_url", "requested_url"),
        Index("ix_articles_review_status", "review_status"),
        CheckConstraint(
            "status IN ('new', 'extracted', 'published')",
            name="article_status",
        ),
        CheckConstraint(
            "review_status IN ('pending', 'approved', 'rejected')",
            name="article_review_status",
        ),
        CheckConstraint(
            _REVIEW_ATTRIBUTION_CHECK,
            name="article_review_attribution",
        ),
        CheckConstraint(
            f"legal_basis IS NULL OR legal_basis IN ({_LEGAL_BASIS_SQL})",
            name="article_legal_basis",
        ),
        CheckConstraint(_EXCERPT_ATTRIBUTION_CHECK, name="article_excerpt_attribution"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("sources.id", ondelete="CASCADE"), nullable=False
    )
    requested_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    url: Mapped[str] = mapped_column(String(2048), nullable=False, unique=True)
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    extracted_text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="new", server_default=text("'new'")
    )
    review_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", server_default=text("'pending'")
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("reviewers.id", ondelete="RESTRICT"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    legal_basis: Mapped[str | None] = mapped_column(String(50), nullable=True)
    approved_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    excerpt_source_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    excerpt_start_offset: Mapped[int | None] = mapped_column(Integer, nullable=True)
    excerpt_end_offset: Mapped[int | None] = mapped_column(Integer, nullable=True)
    excerpt_reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("reviewers.id", ondelete="RESTRICT"), nullable=True
    )
    excerpt_reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    excerpt_source_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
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
    """URL درخواستی جایگزین که به همان مقاله می‌رسد."""

    __tablename__ = "article_url_aliases"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("articles.id", ondelete="CASCADE"), nullable=False
    )
    requested_url: Mapped[str] = mapped_column(String(2048), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
