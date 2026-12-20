"""Provider-neutral contracts for article intelligence.

Article analysis and relation discovery are deliberately separate operations.
Only the article being analyzed is sent as full (bounded) text. Relation
discovery receives short excerpts for a bounded set of candidates.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from metal_intelligence.models.ai import AI_RELATION_TYPES

_MAX_SUMMARY_LENGTH = 10_000
_MAX_TRANSLATED_TITLE_LENGTH = 500
_MAX_TRANSLATED_TEXT_LENGTH = 2_000_000
_MAX_EXTRACTED_JSON_LENGTH = 1_000_000
_MAX_REASON_LENGTH = 1_000
_MAX_RELATION_DECISIONS = 20


class AiProviderError(RuntimeError):
    """A safe, non-sensitive provider contract error."""


@dataclass(frozen=True, slots=True)
class ArticleContext:
    """Bounded primary-article input used for summary/translation/data extraction."""

    article_id: UUID
    title: str | None
    text: str
    url: str
    rights_scope: str = "full_text"


@dataclass(frozen=True, slots=True)
class RelationContext:
    """Small, non-full-text context used only for relation discovery."""

    article_id: UUID
    title: str | None
    excerpt: str
    rights_scope: str = "full_text"


@dataclass(frozen=True, slots=True)
class RelationDecision:
    target_id: UUID
    relation_type: str
    confidence: float
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class AiTokenUsage:
    input_tokens: int
    output_tokens: int


class RelationResults(tuple):
    """Tuple-compatible relation output carrying the second call's token usage."""

    def __new__(cls, values=(), *, usage: AiTokenUsage | None = None):
        instance = super().__new__(cls, values)
        instance.usage = usage
        return instance


@dataclass(frozen=True, slots=True)
class AiAnalysisResult:
    summary: str | None
    translated_title: str | None
    translated_text: str | None
    extracted_data: dict[str, Any]
    usage: AiTokenUsage | None = None


class AiProvider(Protocol):
    name: str
    model: str
    # True means the provider sends article data to a third-party service.
    # Unknown implementations are treated as external by the service layer.
    sends_data_externally: bool

    def analyze(self, article: ArticleContext) -> AiAnalysisResult:
        """Summarize, translate, and extract structured data for one article."""
        ...

    def find_relations(
        self,
        article: RelationContext,
        candidates: Sequence[RelationContext],
    ) -> Sequence[RelationDecision]:
        """Find relations against bounded title/excerpt candidate contexts."""
        ...


_STOPWORDS = {
    "about",
    "after",
    "from",
    "have",
    "into",
    "with",
    "that",
    "this",
    "will",
    "would",
    "است",
    "برای",
    "شده",
    "شود",
    "در",
    "از",
    "به",
}


def _keywords(text: str) -> list[str]:
    words = re.findall(r"[\w-]{4,}", text.lower(), flags=re.UNICODE)
    return list(dict.fromkeys(word for word in words if word not in _STOPWORDS))


def _clip(value: str, maximum: int) -> str:
    return value[:maximum]


class MockAiProvider:
    """Deterministic offline contract test double, not a real AI provider."""

    name = "mock"
    sends_data_externally = False

    def __init__(self, model: str = "mock-v1") -> None:
        if not model or len(model) > 100 or any(ord(char) < 32 for char in model):
            raise ValueError("model must be a non-empty safe identifier")
        self.model = model

    def analyze(self, article: ArticleContext) -> AiAnalysisResult:
        keywords = _keywords(article.text)
        source_text = article.text or article.title or "No article text"
        if article.rights_scope == "excerpt_only":
            # The offline provider must obey the same rights boundary as a remote provider.
            return AiAnalysisResult(
                summary=_clip(source_text, min(len(source_text), _MAX_SUMMARY_LENGTH)),
                translated_title=None,
                translated_text=_clip(
                    source_text, min(len(source_text), _MAX_TRANSLATED_TEXT_LENGTH)
                ),
                extracted_data={},
            )
        return AiAnalysisResult(
            summary=_clip(f"[mock] {source_text}", _MAX_SUMMARY_LENGTH),
            translated_title=_clip(
                f"[mock-fa] {article.title or 'Untitled'}", _MAX_TRANSLATED_TITLE_LENGTH
            ),
            translated_text=_clip(f"[mock-fa] {source_text}", _MAX_TRANSLATED_TEXT_LENGTH),
            extracted_data={
                "mock": True,
                "entities": keywords[:20],
                "facts": [{"name": "source_url", "value": article.url}],
                "keywords": keywords[:20],
            },
        )

    def find_relations(
        self,
        article: RelationContext,
        candidates: Sequence[RelationContext],
    ) -> Sequence[RelationDecision]:
        article_keywords = set(_keywords(f"{article.title or ''} {article.excerpt}"))
        relations: list[RelationDecision] = []
        for candidate in candidates:
            if candidate.article_id == article.article_id:
                continue
            shared = article_keywords.intersection(
                _keywords(f"{candidate.title or ''} {candidate.excerpt}")
            )
            if not shared:
                continue
            relations.append(
                RelationDecision(
                    target_id=candidate.article_id,
                    relation_type="related",
                    confidence=min(0.9, 0.4 + 0.1 * len(shared)),
                    reason=(
                        None
                        if article.rights_scope == "excerpt_only"
                        or candidate.rights_scope == "excerpt_only"
                        else "mock-shared-keywords"
                    ),
                )
            )
            if len(relations) >= _MAX_RELATION_DECISIONS:
                break
        return tuple(relations)


def _validate_text(value: object, maximum: int) -> None:
    if value is None:
        return
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise AiProviderError("InvalidProviderField")


def validate_analysis_result(result: AiAnalysisResult) -> AiAnalysisResult:
    """Validate summary/translation/data output independently of relation output."""
    if not isinstance(result, AiAnalysisResult):
        raise AiProviderError("InvalidProviderResult")
    _validate_text(result.summary, _MAX_SUMMARY_LENGTH)
    _validate_text(result.translated_title, _MAX_TRANSLATED_TITLE_LENGTH)
    _validate_text(result.translated_text, _MAX_TRANSLATED_TEXT_LENGTH)
    if not isinstance(result.extracted_data, dict):
        raise AiProviderError("InvalidExtractedData")
    try:
        encoded = json.dumps(
            result.extracted_data,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise AiProviderError("InvalidExtractedData") from exc
    if len(encoded) > _MAX_EXTRACTED_JSON_LENGTH:
        raise AiProviderError("ExtractedDataTooLarge")
    return result


def validate_relation_decisions(
    relations: Sequence[RelationDecision],
    article: RelationContext,
    candidates: Sequence[RelationContext],
) -> tuple[RelationDecision, ...]:
    """Validate relation output against the exact bounded candidate set."""
    if not isinstance(relations, (tuple, list)):
        raise AiProviderError("InvalidRelations")
    if len(relations) > _MAX_RELATION_DECISIONS:
        raise AiProviderError("TooManyRelations")
    candidate_ids = {candidate.article_id for candidate in candidates}
    seen: set[tuple[UUID, str]] = set()
    validated: list[RelationDecision] = []
    for relation in relations:
        if not isinstance(relation, RelationDecision):
            raise AiProviderError("InvalidRelation")
        if relation.target_id not in candidate_ids or relation.target_id == article.article_id:
            raise AiProviderError("InvalidRelationTarget")
        if relation.relation_type not in AI_RELATION_TYPES:
            raise AiProviderError("InvalidRelationType")
        confidence = relation.confidence
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not math.isfinite(confidence)
            or not 0 <= confidence <= 1
        ):
            raise AiProviderError("InvalidRelationConfidence")
        _validate_text(relation.reason, _MAX_REASON_LENGTH)
        key = (relation.target_id, relation.relation_type)
        if key in seen:
            raise AiProviderError("DuplicateRelation")
        seen.add(key)
        validated.append(relation)
    return tuple(validated)


__all__ = [
    "AiAnalysisResult",
    "AiTokenUsage",
    "RelationResults",
    "AiProvider",
    "AiProviderError",
    "ArticleContext",
    "MockAiProvider",
    "RelationContext",
    "RelationDecision",
    "validate_analysis_result",
    "validate_relation_decisions",
]
