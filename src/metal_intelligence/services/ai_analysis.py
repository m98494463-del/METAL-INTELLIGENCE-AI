"""Persistent, provider-neutral article intelligence.

The primary analysis hash depends only on the source article, provider/model,
and prompt version. Candidate discovery is a separate, bounded operation so
new articles do not invalidate previous summaries or translations.
"""

from __future__ import annotations

import hashlib
import json
import re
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
    RelationContext,
    validate_analysis_result,
    validate_relation_decisions,
)
from metal_intelligence.models import Article, ArticleAnalysis, ArticleRelation

_PROMPT_VERSION = "article-analysis-v2"
_MAX_ARTICLE_ANALYSIS_CHARS = 32_000
_MAX_CANDIDATES = 15
_MAX_CANDIDATE_POOL = 100
_MAX_SOURCE_RELATION_EXCERPT_CHARS = 1_200
_MAX_CANDIDATE_EXCERPT_CHARS = 500
_MAX_CANDIDATE_TITLE_CHARS = 300
_MAX_RELATION_CONTEXT_CHARS = 10_000
_MAX_BATCH_LIMIT = 1_000
_EXTERNAL_AI_LEGAL_BASES = {"licensed", "permission", "fair_use", "public_domain"}
_RELATION_STOPWORDS = {
    "about",
    "after",
    "also",
    "from",
    "have",
    "into",
    "more",
    "that",
    "their",
    "there",
    "these",
    "this",
    "those",
    "with",
    "would",
    "است",
    "برای",
    "شده",
    "شود",
    "درباره",
    "توسط",
    "این",
    "آنها",
    "های",
    "هایش",
    "روی",
    "بین",
}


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


def _provider_sends_data_externally(provider: AiProvider) -> bool:
    """Fail closed: only providers explicitly marked local bypass legal review."""
    value = getattr(provider, "sends_data_externally", True)
    if not isinstance(value, bool):
        raise AiAnalysisError("InvalidProviderDataBoundary")
    return value


def _require_external_ai_clearance(article: Article) -> None:
    """Require human approval and an explicit full-text processing basis."""
    if article.review_status != "approved":
        raise AiAnalysisError("ArticleNotApprovedForExternalAI")
    if article.legal_basis == "excerpt_only":
        raise AiAnalysisError("ExcerptOnlyBlocksFullTextExternalAI")
    if article.legal_basis not in _EXTERNAL_AI_LEGAL_BASES:
        raise AiAnalysisError("ArticleMissingExternalAILegalBasis")


def _relation_terms(text: str) -> set[str]:
    return {
        term
        for term in re.findall(r"[\w-]{4,}", text.casefold(), flags=re.UNICODE)
        if term not in _RELATION_STOPWORDS
    }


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


def _input_hash(article: Article, provider: AiProvider) -> str:
    """Hash only this article plus provider/model and the prompt version."""
    name, model = _provider_identity(provider)
    payload = {
        "article": {
            "id": str(article.id),
            "title": article.title,
            "text": article.extracted_text,
            "url": article.url,
        },
        "provider": name,
        "model": model,
        "prompt_version": _PROMPT_VERSION,
    }
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _analysis_context(article: Article) -> ArticleContext:
    """Bound the primary article input before it crosses the provider boundary."""
    return ArticleContext(
        article_id=article.id,
        title=article.title,
        text=(article.extracted_text or "")[:_MAX_ARTICLE_ANALYSIS_CHARS],
        url=article.url,
    )


def _excerpt(text: str | None, maximum: int) -> str:
    normalized = " ".join((text or "").split())
    if not normalized:
        return ""
    sentences = re.split(r"(?<=[.!?؟])\s+", normalized)
    excerpt = " ".join(sentences[:3]) or normalized
    return excerpt[:maximum]


def _relation_context(article: Article) -> RelationContext:
    return RelationContext(
        article_id=article.id,
        title=(article.title or "")[:_MAX_CANDIDATE_TITLE_CHARS],
        excerpt=_excerpt(article.extracted_text, _MAX_SOURCE_RELATION_EXCERPT_CHARS),
    )


def _candidate_contexts(
    session: Session,
    article: Article,
    *,
    external_provider: bool,
) -> list[RelationContext]:
    """Rank a bounded local pool by keyword overlap; send excerpts for top matches only."""
    source = _relation_context(article)
    source_terms = _relation_terms(f"{source.title or ''} {source.excerpt}")
    if not source_terms:
        return []

    query = (
        select(
            Article.id,
            Article.title,
            func.substr(Article.extracted_text, 1, 2_000).label("candidate_text"),
        )
        .where(Article.id != article.id, Article.status == "extracted")
        .order_by(Article.created_at.desc(), Article.id.desc())
        .limit(_MAX_CANDIDATE_POOL)
    )
    if external_provider:
        query = query.where(
            Article.review_status == "approved",
            Article.legal_basis.in_(_EXTERNAL_AI_LEGAL_BASES),
        )

    rows = session.execute(query).all()
    ranked: list[tuple[int, int, RelationContext]] = []
    for position, row in enumerate(rows):
        title = (row.title or "")[:_MAX_CANDIDATE_TITLE_CHARS]
        excerpt = _excerpt(row.candidate_text, _MAX_CANDIDATE_EXCERPT_CHARS)
        overlap = len(source_terms.intersection(_relation_terms(f"{title} {excerpt}")))
        if overlap:
            ranked.append(
                (
                    overlap,
                    position,
                    RelationContext(article_id=row.id, title=title, excerpt=excerpt),
                )
            )

    # Position is the stable recency tie-breaker; keyword overlap ranks first.
    ranked.sort(key=lambda item: (-item[0], item[1]))
    remaining = _MAX_RELATION_CONTEXT_CHARS - len(source.title or "") - len(source.excerpt)
    candidates: list[RelationContext] = []
    for _score, _position, candidate in ranked[:_MAX_CANDIDATES]:
        remaining_for_excerpt = remaining - len(candidate.title or "") - 16
        if remaining_for_excerpt <= 0:
            break
        excerpt = candidate.excerpt[:remaining_for_excerpt]
        candidates.append(
            RelationContext(
                article_id=candidate.article_id,
                title=candidate.title,
                excerpt=excerpt,
            )
        )
        remaining -= len(candidate.title or "") + len(excerpt) + 16
    return candidates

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
    relation_count: int,
    now: datetime,
) -> None:
    name, model = _provider_identity(provider)
    analysis.provider = name
    analysis.model = model
    analysis.input_hash = input_hash
    analysis.relation_count = relation_count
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
        external_provider = _provider_sends_data_externally(provider)
        if external_provider:
            _require_external_ai_clearance(article)
        input_hash = _input_hash(article, provider)
        context = _analysis_context(article)
        relation_context = _relation_context(article)
        candidates = _candidate_contexts(
            session, article, external_provider=external_provider
        )
        existing = session.get(ArticleAnalysis, article_id)
        if (
            existing is not None
            and existing.status == "completed"
            and existing.input_hash == input_hash
            and existing.relation_count == _owned_relation_count(session, article_id)
        ):
            return existing

    try:
        # Primary analysis is independent of candidate discovery and is never
        # invalidated when another article arrives.
        result = validate_analysis_result(provider.analyze(context))
        relations = validate_relation_decisions(
            provider.find_relations(relation_context, candidates),
            relation_context,
            candidates,
        )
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
            # Candidate changes are deliberately ignored here. Only a change to
            # this article's own hashed input aborts the paid provider result.
            if _input_hash(article, provider) != input_hash:
                raise AiAnalysisError("ArticleChangedDuringAnalysis")

            candidate_ids = {candidate.article_id for candidate in candidates}
            existing_candidate_ids = (
                set(session.scalars(select(Article.id).where(Article.id.in_(candidate_ids))).all())
                if candidate_ids
                else set()
            )
            persisted_relations = tuple(
                decision for decision in relations if decision.target_id in existing_candidate_ids
            )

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
            # Replace only this article's own relation decisions. Relations
            # created by neighboring articles retain their provenance.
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
                relation_count=len(persisted_relations),
                now=now,
            )
            session.flush()
            for decision in persisted_relations:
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
        # A concurrent analyzer may have won the same article row. Return its
        # result only when it represents the exact same article/provider input.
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
    """Analyze only missing or stale analyses; apply limit after filtering."""
    if limit is not None and (
        isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_BATCH_LIMIT
    ):
        raise ValueError("limit must be between 1 and 1000")
    try:
        with session_factory() as session:
            query = (
                select(Article, ArticleAnalysis)
                .outerjoin(ArticleAnalysis, ArticleAnalysis.article_id == Article.id)
                .where(Article.status == "extracted")
                .order_by(Article.created_at, Article.id)
            )
            if _provider_sends_data_externally(provider):
                query = query.where(
                    Article.review_status == "approved",
                    Article.legal_basis.in_(_EXTERNAL_AI_LEGAL_BASES),
                )
            article_ids: list[UUID] = []
            for article, analysis in session.execute(query).yield_per(100):
                expected_hash = _input_hash(article, provider)
                if (
                    analysis is None
                    or analysis.status != "completed"
                    or analysis.input_hash != expected_hash
                ):
                    article_ids.append(article.id)
                    if limit is not None and len(article_ids) >= limit:
                        break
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
