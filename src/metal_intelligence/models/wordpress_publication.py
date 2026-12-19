"""مدل وضعیت و دفتر عملیات ایجاد WordPress Draft."""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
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
from sqlalchemy.orm import Mapped, mapped_column

from metal_intelligence.db.base import Base


class WordPressPublication(Base):
    """یک عملیات پایدار انتشار؛ operation_id در تمام retryها ثابت می‌ماند."""

    __tablename__ = "wordpress_publications"
    __table_args__ = (
        UniqueConstraint("article_id", name="uq_wordpress_publication_article"),
        UniqueConstraint("operation_id", name="uq_wordpress_publication_operation"),
        UniqueConstraint("wordpress_post_id", name="uq_wordpress_publication_post"),
        CheckConstraint(
            "status IN ('creating', 'uncertain', 'conflict', 'failed', 'created')",
            name="wordpress_publication_status",
        ),
        Index("ix_wordpress_publications_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("articles.id", ondelete="RESTRICT"), nullable=False
    )
    operation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, default=uuid.uuid4
    )
    wordpress_post_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    wordpress_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="creating", server_default=text("'creating'")
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # فقط کد خطا و status code ذخیره می‌شود؛ body پاسخ یا اطلاعات احراز هویت هرگز ذخیره نمی‌شود.
    last_error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
