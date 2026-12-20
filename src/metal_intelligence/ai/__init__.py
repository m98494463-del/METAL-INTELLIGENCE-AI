"""Article intelligence provider contracts and offline mock."""

from metal_intelligence.ai.provider import (
    AiAnalysisResult,
    AiProvider,
    AiProviderError,
    ArticleContext,
    MockAiProvider,
    RelationDecision,
    validate_analysis_result,
)

__all__ = [
    "AiAnalysisResult",
    "AiProvider",
    "AiProviderError",
    "ArticleContext",
    "MockAiProvider",
    "RelationDecision",
    "validate_analysis_result",
]
