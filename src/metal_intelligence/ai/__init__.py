"""Article intelligence provider contracts and offline mock."""

from metal_intelligence.ai.openai_compatible import OpenAICompatibleProvider
from metal_intelligence.ai.provider import (
    AiAnalysisResult,
    AiTokenUsage,
    RelationResults,
    AiProvider,
    AiProviderError,
    ArticleContext,
    MockAiProvider,
    RelationContext,
    RelationDecision,
    validate_analysis_result,
    validate_relation_decisions,
)

__all__ = [
    "AiAnalysisResult",
    "AiTokenUsage",
    "RelationResults",
    "AiProvider",
    "AiProviderError",
    "ArticleContext",
    "MockAiProvider",
    "OpenAICompatibleProvider",
    "RelationContext",
    "RelationDecision",
    "validate_analysis_result",
    "validate_relation_decisions",
]
