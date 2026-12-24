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
from uuid import UUID, uuid4

from sqlalchemy import delete, func, or_, select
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
from metal_intelligence.security.excerpts import ApprovedExcerptError, get_approved_excerpt
from metal_intelligence.services.ai_budget import (
    AiBudgetError,
    AiBudgetPolicy,
    AiUsageReservation,
    mark_ai_usage_uncertain,
    reserve_ai_usage,
    settle_ai_usage,
)

_PROMPT_VERSION = "article-analysis-v2"
_EXCERPT_OUTPUT_POLICY_VERSION = "verbatim-v2"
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


def _authorized_article_text(article: Article) -> str:
    """Return only text covered by the article's current legal basis."""
    if article.legal_basis == "excerpt_only":
        try:
            return get_approved_excerpt(article)
        except ApprovedExcerptError as exc:
            raise AiAnalysisError("ApprovedExcerptMissingOrStale") from exc
    return article.extracted_text or ""


def _require_external_ai_clearance(article: Article) -> None:
    """Require human approval and an explicit full-text or approved-excerpt basis."""
    if article.review_status != "approved":
        raise AiAnalysisError("ArticleNotApprovedForExternalAI")
    if article.legal_basis == "excerpt_only":
        _authorized_article_text(article)
        return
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
    """Hash the article, provider/model, prompt, and excerpt output policy."""
    name, model = _provider_identity(provider)
    payload = {
        "article": {
            "id": str(article.id),
            "title": article.title,
            "text": _authorized_article_text(article),
            "legal_basis": article.legal_basis,
            "approved_excerpt_hash": article.excerpt_source_hash,
            "url": article.url,
        },
        "provider": name,
        "model": model,
        "prompt_version": _PROMPT_VERSION,
    }
    if article.legal_basis == "excerpt_only":
        payload["article"]["output_policy_version"] = _EXCERPT_OUTPUT_POLICY_VERSION
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _analysis_context(
    article: Article, *, max_text_chars: int = _MAX_ARTICLE_ANALYSIS_CHARS
) -> ArticleContext:
    """Build only the legally authorized, bounded primary input."""
    excerpt_only = article.legal_basis == "excerpt_only"
    authorized_text = _authorized_article_text(article)
    return ArticleContext(
        article_id=article.id,
        title=None if excerpt_only else article.title,
        text=authorized_text[: min(_MAX_ARTICLE_ANALYSIS_CHARS, max_text_chars)],
        url=article.url,
        rights_scope="excerpt_only" if excerpt_only else "full_text",
    )


def _excerpt(text: str | None, maximum: int) -> str:
    normalized = " ".join((text or "").split())
    if not normalized:
        return ""
    sentences = re.split(r"(?<=[.!?؟])\s+", normalized)
    excerpt = " ".join(sentences[:3]) or normalized
    return excerpt[:maximum]


def _relation_context(
    article: Article, *, max_excerpt_chars: int = _MAX_SOURCE_RELATION_EXCERPT_CHARS
) -> RelationContext:
    excerpt_only = article.legal_basis == "excerpt_only"
    authorized_text = _authorized_article_text(article)
    return RelationContext(
        article_id=article.id,
        title=None if excerpt_only else (article.title or "")[:_MAX_CANDIDATE_TITLE_CHARS],
        excerpt=_excerpt(
            authorized_text, min(_MAX_SOURCE_RELATION_EXCERPT_CHARS, max_excerpt_chars)
        ),
        rights_scope="excerpt_only" if excerpt_only else "full_text",
    )


def _candidate_contexts(
    session: Session,
    article: Article,
    *,
    external_provider: bool,
    max_context_chars: int = _MAX_RELATION_CONTEXT_CHARS,
) -> list[RelationContext]:
    """Rank a bounded local pool by keyword overlap; send excerpts for top matches only."""
    source = _relation_context(article, max_excerpt_chars=max_context_chars // 3)
    source_terms = _relation_terms(f"{source.title or ''} {source.excerpt}")
    if not source_terms:
        return []

    query = (
        select(Article)
        .where(Article.id != article.id, Article.status == "extracted")
        .order_by(Article.created_at.desc(), Article.id.desc())
        .limit(_MAX_CANDIDATE_POOL)
    )
    if external_provider:
        query = query.where(
            Article.review_status == "approved",
            or_(
                Article.legal_basis.in_(_EXTERNAL_AI_LEGAL_BASES),
                (Article.legal_basis == "excerpt_only") & Article.approved_excerpt.is_not(None),
            ),
        )

    rows = session.scalars(query).all()
    ranked: list[tuple[int, int, RelationContext]] = []
    for position, row in enumerate(rows):
        excerpt_only = row.legal_basis == "excerpt_only"
        try:
            source_text = (
                get_approved_excerpt(row) if excerpt_only else (row.extracted_text or "")[:2_000]
            )
        except ApprovedExcerptError:
            continue
        title = None if excerpt_only else (row.title or "")[:_MAX_CANDIDATE_TITLE_CHARS]
        excerpt = _excerpt(source_text, min(_MAX_CANDIDATE_EXCERPT_CHARS, max_context_chars // 4))
        overlap = len(source_terms.intersection(_relation_terms(f"{title or ''} {excerpt}")))
        if overlap:
            ranked.append(
                (
                    overlap,
                    position,
                    RelationContext(
                        article_id=row.id,
                        title=title,
                        excerpt=excerpt,
                        rights_scope="excerpt_only" if excerpt_only else "full_text",
                    ),
                )
            )

    # Position is the stable recency tie-breaker; keyword overlap ranks first.
    ranked.sort(key=lambda item: (-item[0], item[1]))
    remaining = max_context_chars - len(source.title or "") - len(source.excerpt)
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
                rights_scope=candidate.rights_scope,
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


def _is_approved_excerpt_text(value: str | None, excerpt: str) -> bool:
    """Accept only empty values or exact, contiguous, case-sensitive excerpt spans."""
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    return value == "" or value in excerpt


def _validate_excerpt_derived_output(result: AiAnalysisResult, excerpt: str) -> None:
    """Allow only output that is traceable to the reviewer-approved excerpt."""
    if result.translated_title is not None:
        raise AiAnalysisError("ExcerptOnlyOutputExpandedBeyondApprovedText")
    if any(
        not _is_approved_excerpt_text(value, excerpt)
        for value in (result.summary, result.translated_text)
    ):
        raise AiAnalysisError("ExcerptOnlyOutputExpandedBeyondApprovedText")
    if not isinstance(result.extracted_data, dict) or result.extracted_data:
        raise AiAnalysisError("ExcerptOnlyOutputExpandedBeyondApprovedText")
    if (result.summary is not None and len(result.summary) > len(excerpt)) or (
        result.translated_text is not None and len(result.translated_text) > len(excerpt)
    ):
        raise AiAnalysisError("ExcerptOnlyOutputExpandedBeyondApprovedText")


def _stored_excerpt_output_is_valid(
    session: Session, article: Article, analysis: ArticleAnalysis
) -> bool:
    """Check persisted excerpt-only fields and owned relation reasons."""
    try:
        excerpt: str | None = None
        if article.legal_basis == "excerpt_only":
            excerpt = get_approved_excerpt(article)
            _validate_excerpt_derived_output(
                AiAnalysisResult(
                    summary=analysis.summary,
                    translated_title=analysis.translated_title,
                    translated_text=analysis.translated_text,
                    extracted_data=analysis.extracted_data,
                ),
                excerpt,
            )
        if not analysis.relation_count:
            return True

        relations = session.scalars(
            select(ArticleRelation).where(ArticleRelation.source_article_id == article.id)
        ).all()
        if excerpt is not None and any(
            not _is_approved_excerpt_text(relation.reason, excerpt) for relation in relations
        ):
            return False
        for relation in relations:
            target_id = (
                relation.related_article_id
                if relation.article_id == article.id
                else relation.article_id
            )
            target = session.get(Article, target_id)
            if target is None:
                return False
            if target.legal_basis == "excerpt_only" and not _is_approved_excerpt_text(
                relation.reason, get_approved_excerpt(target)
            ):
                return False
        return True
    except (AiAnalysisError, ApprovedExcerptError):
        return False


def analyze_article(
    session_factory: sessionmaker[Session],
    article_id: UUID,
    provider: AiProvider,
    *,
    budget_policy: AiBudgetPolicy | None = None,
    run_id: UUID | None = None,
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
        if external_provider and budget_policy is None:
            raise AiAnalysisError("ExternalAiBudgetPolicyRequired")
        input_char_budget = (
            max(128, budget_policy.max_input_tokens // 4)
            if external_provider and budget_policy is not None
            else _MAX_ARTICLE_ANALYSIS_CHARS
        )
        relation_char_budget = (
            min(_MAX_RELATION_CONTEXT_CHARS, budget_policy.max_input_tokens // 4)
            if external_provider and budget_policy is not None
            else _MAX_RELATION_CONTEXT_CHARS
        )
        context = _analysis_context(article, max_text_chars=input_char_budget)
        relation_context = _relation_context(
            article, max_excerpt_chars=max(128, relation_char_budget // 3)
        )
        candidates = _candidate_contexts(
            session,
            article,
            external_provider=external_provider,
            max_context_chars=relation_char_budget,
        )
        excerpt_text = (
            _authorized_article_text(article) if article.legal_basis == "excerpt_only" else None
        )
        existing = session.get(ArticleAnalysis, article_id)
        if existing is not None and existing.status == "completed":
            if not _stored_excerpt_output_is_valid(session, article, existing):
                try:
                    session.execute(
                        delete(ArticleRelation).where(
                            ArticleRelation.source_article_id == article_id
                        )
                    )
                    session.delete(existing)
                    session.commit()
                except SQLAlchemyError as exc:
                    session.rollback()
                    raise AiAnalysisError("AnalysisPersistenceFailed") from exc
                existing = None
        if (
            existing is not None
            and existing.status == "completed"
            and existing.input_hash == input_hash
            and existing.relation_count == _owned_relation_count(session, article_id)
        ):
            return existing

    reservation: AiUsageReservation | None = None
    if external_provider:
        assert budget_policy is not None
        reservation = reserve_ai_usage(
            session_factory,
            run_id=run_id or uuid4(),
            article_id=article_id,
            provider=getattr(provider, "name", "unknown"),
            model=getattr(provider, "model", "unknown"),
            request_count=1 + int(bool(candidates)),
            policy=budget_policy,
        )
    try:
        # Primary analysis is independent of candidate discovery and is never
        # invalidated when another article arrives.
        result = validate_analysis_result(provider.analyze(context))
        raw_relations = provider.find_relations(relation_context, candidates)
        relations = validate_relation_decisions(raw_relations, relation_context, candidates)
        if excerpt_text is not None:
            _validate_excerpt_derived_output(result, excerpt_text)
            if any(
                not _is_approved_excerpt_text(decision.reason, excerpt_text)
                for decision in relations
            ):
                raise AiAnalysisError("ExcerptOnlyRelationOutputExpandedBeyondApprovedText")
        candidate_by_id = {candidate.article_id: candidate for candidate in candidates}
        for decision in relations:
            candidate = candidate_by_id[decision.target_id]
            if candidate.rights_scope == "excerpt_only" and not _is_approved_excerpt_text(
                decision.reason, candidate.excerpt
            ):
                raise AiAnalysisError("ExcerptOnlyRelationOutputExpandedBeyondApprovedCandidate")
        if external_provider:
            analysis_usage = getattr(result, "usage", None)
            relation_usage = getattr(raw_relations, "usage", None)
            if analysis_usage is None or (candidates and relation_usage is None):
                raise AiAnalysisError("ProviderUsageUnavailable")
            input_tokens = analysis_usage.input_tokens + (
                relation_usage.input_tokens if relation_usage is not None else 0
            )
            output_tokens = analysis_usage.output_tokens + (
                relation_usage.output_tokens if relation_usage is not None else 0
            )
            assert budget_policy is not None and reservation is not None
            settle_ai_usage(
                session_factory,
                reservation=reservation,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                policy=budget_policy,
            )
    except Exception as exc:  # noqa: BLE001 - only safe classifications cross this boundary
        if reservation is not None:
            try:
                mark_ai_usage_uncertain(
                    session_factory,
                    reservation=reservation,
                    error_code=_safe_error_type(type(exc).__name__),
                )
            except Exception:  # noqa: BLE001 - preserve the original safe failure
                pass
        if isinstance(exc, AiAnalysisError):
            raise
        if isinstance(exc, AiProviderError):
            raise AiAnalysisError(_safe_error_type(str(exc))) from exc
        if isinstance(exc, AiBudgetError):
            raise AiAnalysisError(_safe_error_type(str(exc))) from exc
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
                and _stored_excerpt_output_is_valid(session, article, existing)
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
        # result only after revalidating the current input and every excerpt boundary.
        try:
            with session_factory() as session:
                current_article = session.scalar(
                    select(Article)
                    .where(Article.id == article_id)
                    .with_for_update()
                )
                existing = session.scalar(
                    select(ArticleAnalysis)
                    .where(ArticleAnalysis.article_id == article_id)
                    .with_for_update()
                )
                current_hash = None
                if current_article is not None and current_article.status == "extracted":
                    if external_provider:
                        _require_external_ai_clearance(current_article)
                    current_hash = _input_hash(current_article, provider)
                if (
                    current_hash == input_hash
                    and existing is not None
                    and existing.status == "completed"
                    and existing.input_hash == input_hash
                    and existing.relation_count == _owned_relation_count(session, article_id)
                    and _stored_excerpt_output_is_valid(session, current_article, existing)
                ):
                    return existing
        except (AiAnalysisError, SQLAlchemyError):
            # A failed revalidation is a conflict, never a reason to trust stored data.
            pass
        raise AiAnalysisError("AnalysisConflict") from exc
    except SQLAlchemyError as exc:
        raise AiAnalysisError("AnalysisPersistenceFailed") from exc


def analyze_articles(
    session_factory: sessionmaker[Session],
    provider: AiProvider,
    *,
    limit: int | None = None,
    budget_policy: AiBudgetPolicy | None = None,
    run_id: UUID | None = None,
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
                if budget_policy is None:
                    raise AiAnalysisError("ExternalAiBudgetPolicyRequired")
                query = query.where(
                    Article.review_status == "approved",
                    or_(
                        Article.legal_basis.in_(_EXTERNAL_AI_LEGAL_BASES),
                        (Article.legal_basis == "excerpt_only")
                        & Article.approved_excerpt.is_not(None),
                    ),
                )
            article_ids: list[UUID] = []
            for article, analysis in session.execute(query).yield_per(100):
                expected_hash = _input_hash(article, provider)
                if (
                    analysis is None
                    or analysis.status != "completed"
                    or analysis.input_hash != expected_hash
                    or analysis.relation_count != _owned_relation_count(session, article.id)
                    or not _stored_excerpt_output_is_valid(session, article, analysis)
                ):
                    article_ids.append(article.id)
                    if limit is not None and len(article_ids) >= limit:
                        break
    except SQLAlchemyError as exc:
        raise AiAnalysisError("AnalysisSelectionFailed") from exc

    analyzed = 0
    errors: list[str] = []
    batch_run_id = run_id or uuid4()
    for article_id in article_ids:
        try:
            analyze_article(
                session_factory,
                article_id,
                provider,
                budget_policy=budget_policy,
                run_id=batch_run_id,
            )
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
