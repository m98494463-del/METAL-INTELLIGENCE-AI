"""Validation helpers for excerpt-only rights boundaries."""

from __future__ import annotations

import hashlib
from typing import Any


MAX_APPROVED_EXCERPT_CHARS = 10_000


class ApprovedExcerptError(ValueError):
    """The excerpt is absent, stale, or missing reviewer provenance."""


def get_approved_excerpt(article: Any) -> str:
    """Return only the exact, still-current excerpt approved by a reviewer."""
    excerpt = getattr(article, "approved_excerpt", None)
    source_url = getattr(article, "excerpt_source_url", None)
    start = getattr(article, "excerpt_start_offset", None)
    end = getattr(article, "excerpt_end_offset", None)
    reviewer_id = getattr(article, "excerpt_reviewed_by", None)
    reviewed_at = getattr(article, "excerpt_reviewed_at", None)
    source_hash = getattr(article, "excerpt_source_hash", None)
    source_text = getattr(article, "extracted_text", None)
    article_url = getattr(article, "url", None)
    if (
        not isinstance(excerpt, str)
        or not excerpt.strip()
        or len(excerpt) > MAX_APPROVED_EXCERPT_CHARS
        or not isinstance(source_text, str)
        or not isinstance(start, int)
        or isinstance(start, bool)
        or not isinstance(end, int)
        or isinstance(end, bool)
        or start < 0
        or end <= start
        or end > len(source_text)
        or source_text[start:end] != excerpt
        or source_url != article_url
        or reviewer_id is None
        or reviewed_at is None
        or not isinstance(source_hash, str)
        or len(source_hash) != 64
        or hashlib.sha256(source_text.encode("utf-8")).hexdigest() != source_hash
    ):
        raise ApprovedExcerptError("A current reviewer-approved excerpt is required.")
    return excerpt
