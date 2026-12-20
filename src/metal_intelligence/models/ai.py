"""Derived AI analysis and relations between articles.

These records never participate in human review or WordPress publication.
They are derived data and can be rebuilt from the source article.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from metal_intelligence.db.base import Base

AI_ANALYSIS_STATUSES = ("completed", "failed")
AI_RELATION_TYPES = ("related", "same_event", "contradicts")


class ArticleAnalysis(Base):
    """The current provider/model result for one article."""

    __tablename__ = "article_analyses"
    __table_args__ = (
        Index("ix_article_analyses_provider_model", "provider", "model"),
        CheckConstraint(
            "status IN ('completed', 'failed')",
            name="ai_analysis_status_valid",
        ),
    )

    article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("articles.id", ondelete="CASCADE"),
        primary_key=True,
    )
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    relation_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="completed", server_default=text("'completed'")
    )
    summary: Mapped[str | None] = mapped_column(Text)
    translated_title: Mapped[str | None] = mapped_column(String(500))
    translated_text: Mapped[str | None] = mapped_column(Text)
    extracted_data: Mapped[dict] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ArticleRelation(Base):
    """A canonical pair relation owned by the analyzing source article."""

    __tablename__ = "article_relations"
    __table_args__ = (
        Index("ix_article_relations_article", "article_id"),
        Index("ix_article_relations_related", "related_article_id"),
        Index("ix_article_relations_source", "source_article_id"),
        UniqueConstraint(
            "article_id",
            "related_article_id",
            "relation_type",
            "source_article_id",
            name="uq_article_relations_pair_type_source",
        ),
        CheckConstraint(
            "article_id <> related_article_id",
            name="ai_relation_distinct_articles",
        ),
        CheckConstraint(
            "source_article_id = article_id OR source_article_id = related_article_id",
            name="ai_relation_source_is_endpoint",
        ),
        CheckConstraint(
            "relation_type IN ('related', 'same_event', 'contradicts')",
            name="ai_relation_type_valid",
        ),
        CheckConstraint(
            "confidence >= 0 AND confidence <= 1",
            name="ai_relation_confidence_bounded",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("articles.id", ondelete="CASCADE"), nullable=False
    )
    related_article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("articles.id", ondelete="CASCADE"), nullable=False
    )
    source_article_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("articles.id", ondelete="CASCADE"), nullable=False
    )
    relation_type: Mapped[str] = mapped_column(String(30), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AiProviderControl(Base):
    """Database row lock serializing distributed request-budget reservations."""

    __tablename__ = "ai_provider_controls"

    provider_name: Mapped[str] = mapped_column(String(50), primary_key=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AiUsageEvent(Base):
    """Redacted, durable token/cost ledger; article content is never stored here."""

    __tablename__ = "ai_usage_events"
    __table_args__ = (
        Index("ix_ai_usage_events_run_created", "run_id", "created_at"),
        Index("ix_ai_usage_events_status_lease", "status", "lease_expires_at"),
        Index("ix_ai_usage_events_created", "created_at"),
        CheckConstraint(
            "status IN ('reserved', 'completed', 'uncertain')",
            name="ai_usage_status_valid",
        ),
        CheckConstraint("request_count >= 1 AND request_count <= 2", name="ai_usage_request_count"),
        CheckConstraint("reserved_cost_microusd >= 0", name="ai_usage_reserved_cost"),
        CheckConstraint(
            "actual_cost_microusd IS NULL OR actual_cost_microusd >= 0",
            name="ai_usage_actual_cost",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    article_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("articles.id", ondelete="SET NULL"), nullable=True
    )
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="reserved")
    request_count: Mapped[int] = mapped_column(Integer, nullable=False)
    reserved_cost_microusd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    actual_cost_microusd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
