"""Persistent, provider-neutral article intelligence.

Analysis is an explicit, derived-data operation.  It never approves an article,
changes its review state, or creates a WordPress publication.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.ai.provider import (
    AiAnalysisResult,
    AiProvider,
    AiProviderError,
    ArticleContext,
    validate_analysis_result,
)
from metal_intelligence.models import Article, ArticleAnalysis, ArticleRelation

_MAX_CANDIDATES = 100
_MAX_BATCH_LIMIT = 1_000


class AiAnalysisError(RuntimeError):
    """Safe error whose message contains no article or provider payload."""

    def __init__(self, error_type: str) -> None:
        self.error_type = error_type
        super().__init__(error_type)


@dataclass(frozen=True, slots=True)
class AiRunSummary:
    analyzed: int = 0
    failed: int = 0
    errors: tuple[str, ...] = ()


def _safe_error_type(value: object, fallback: str = "ProviderError") -> str:
    if isinstance(value, str) and value.isidentifier() and len(value) <= 100:
        return value
    return fallback


def _provider_identity(provider: AiProvider) -> tuple[str, str]:
    name = getattr(provider, "name", None)
    model = getattr(provider, "model", None)
    for value, maximum in ((name, 50), (model, 100)):
        if (
            not isinstance(value, str)
            or not value
            or len(value) > maximum
            or any(ord(char) < 32 for char in value)
        ):
            raise AiAnalysisError("InvalidProviderIdentity")
    return name, model


def _context(article: Article) -> ArticleContext:
    return ArticleContext(
        article_id=article.id,
        title=article.title,
        text=article.extracted_text,
        url=article.url,
    )


def _input_hash(
    article: Article,
    candidates: Sequence[ArticleContext],
    provider: AiProvider,
) -> str:
    name, model = _provider_identity(provider)
    payload = {
        "article": {
            "id": str(article.id),
            "title": article.title,
            "text": article.extracted_text,
            "url": article.url,
        },
        "candidates": [
            {
                "id": str(candidate.article_id),
                "title": candidate.title,
                "text": candidate.text,
                "url": candidate.url,
            }
            for candidate in sorted(candidates, key=lambda item: str(item.article_id))
        ],
        "provider": name,
        "model": model,
    }
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _candidate_contexts(session: Session, article_id: UUID) -> list[ArticleContext]:
    rows = session.scalars(
        select(Article)
        .where(Article.id != article_id, Article.status == "extracted")
        .order_by(Article.created_at.desc(), Article.id.desc())
        .limit(_MAX_CANDIDATES)
    ).all()
    return [_context(article) for article in rows]


def _owned_relation_count(session: Session, article_id: UUID) -> int:
    return (
        session.scalar(
            select(func.count(ArticleRelation.id)).where(
                ArticleRelation.source_article_id == article_id
            )
        )
        or 0
    )


def _apply_result(
    analysis: ArticleAnalysis,
    *,
    provider: AiProvider,
    input_hash: str,
    result: AiAnalysisResult,
    now: datetime,
) -> None:
    name, model = _provider_identity(provider)
    analysis.provider = name
    analysis.model = model
    analysis.input_hash = input_hash
    analysis.relation_count = len(result.relations)
    analysis.status = "completed"
    analysis.summary = result.summary
    analysis.translated_title = result.translated_title
    analysis.translated_text = result.translated_text
    analysis.extracted_data = result.extracted_data
    analysis.completed_at = now
    analysis.updated_at = now


def _canonical_pair(left: UUID, right: UUID) -> tuple[UUID, UUID]:
    return (left, right) if str(left) <= str(right) else (right, left)


def analyze_article(
    session_factory: sessionmaker[Session],
    article_id: UUID,
    provider: AiProvider,
) -> ArticleAnalysis:
    """Analyze one extracted article and atomically replace its derived data."""
    if not isinstance(article_id, UUID):
        raise AiAnalysisError("InvalidArticleId")
    _provider_identity(provider)

    with session_factory() as session:
        article = session.get(Article, article_id)
        if article is None or article.status != "extracted":
            raise AiAnalysisError("ArticleNotReady")
        context = _context(article)
        candidates = _candidate_contexts(session, article_id)
        input_hash = _input_hash(article, candidates, provider)
        existing = session.get(ArticleAnalysis, article_id)
        if (
            existing is not None
            and existing.status == "completed"
            and existing.input_hash == input_hash
            and existing.relation_count == _owned_relation_count(session, article_id)
        ):
            return existing

    try:
        result = provider.analyze(context, candidates)
        result = validate_analysis_result(result, context, candidates)
    except AiProviderError as exc:
        raise AiAnalysisError(_safe_error_type(str(exc))) from exc
    except Exception as exc:  # noqa: BLE001 - only the safe class name crosses the boundary
        raise AiAnalysisError(_safe_error_type(type(exc).__name__)) from exc

    try:
        with session_factory() as session:
            article = session.scalar(
                select(Article).where(Article.id == article_id).with_for_update()
            )
            if article is None or article.status != "extracted":
                raise AiAnalysisError("ArticleNotReady")
            candidates = _candidate_contexts(session, article_id)
            if _input_hash(article, candidates, provider) != input_hash:
                raise AiAnalysisError("ArticleChangedDuringAnalysis")

            existing = session.get(ArticleAnalysis, article_id)
            if (
                existing is not None
                and existing.status == "completed"
                and existing.input_hash == input_hash
                and existing.relation_count == _owned_relation_count(session, article_id)
            ):
                session.rollback()
                return existing

            now = datetime.now(UTC)
            # Only this analyzer's decisions are replaced.  Edges owned by a
            # neighboring article remain intact, including differing perspectives.
            session.execute(
                delete(ArticleRelation).where(ArticleRelation.source_article_id == article_id)
            )
            if existing is None:
                analysis = ArticleAnalysis(article_id=article_id)
                session.add(analysis)
            else:
                analysis = existing
            _apply_result(
                analysis,
                provider=provider,
                input_hash=input_hash,
                result=result,
                now=now,
            )
            session.flush()
            for decision in result.relations:
                left, right = _canonical_pair(article_id, decision.target_id)
                session.add(
                    ArticleRelation(
                        article_id=left,
                        related_article_id=right,
                        source_article_id=article_id,
                        relation_type=decision.relation_type,
                        confidence=decision.confidence,
                        reason=decision.reason,
                    )
                )
            session.commit()
            return analysis
    except AiAnalysisError:
        raise
    except IntegrityError as exc:
        # A concurrent analyzer may have won the same article row.  Return its
        # result only when it is for the exact same input and provider/model.
        with session_factory() as session:
            existing = session.get(ArticleAnalysis, article_id)
            if (
                existing is not None
                and existing.status == "completed"
                and existing.input_hash == input_hash
                and existing.relation_count == _owned_relation_count(session, article_id)
            ):
                return existing
        raise AiAnalysisError("AnalysisConflict") from exc
    except SQLAlchemyError as exc:
        raise AiAnalysisError("AnalysisPersistenceFailed") from exc


def analyze_articles(
    session_factory: sessionmaker[Session],
    provider: AiProvider,
    *,
    limit: int | None = None,
) -> AiRunSummary:
    """Analyze extracted articles independently; one failure does not stop a batch."""
    if limit is not None and (
        isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_BATCH_LIMIT
    ):
        raise ValueError("limit must be between 1 and 1000")
    try:
        with session_factory() as session:
            query = (
                select(Article.id)
                .where(Article.status == "extracted")
                .order_by(Article.created_at, Article.id)
            )
            if limit is not None:
                query = query.limit(limit)
            article_ids = list(session.scalars(query).all())
    except SQLAlchemyError as exc:
        raise AiAnalysisError("AnalysisSelectionFailed") from exc

    analyzed = 0
    errors: list[str] = []
    for article_id in article_ids:
        try:
            analyze_article(session_factory, article_id, provider)
        except AiAnalysisError as exc:
            errors.append(exc.error_type)
        else:
            analyzed += 1
    return AiRunSummary(analyzed=analyzed, failed=len(errors), errors=tuple(errors))


__all__ = [
    "AiAnalysisError",
    "AiRunSummary",
    "analyze_articles",
    "analyze_article",
]
