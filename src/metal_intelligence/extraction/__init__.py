"""آداپتورهای استخراج محتوای مقاله."""

from metal_intelligence.extraction.html import (
    DEFAULT_MAX_HTML_BYTES,
    DEFAULT_MIN_CONTENT_CHARS,
    ExtractedHTML,
    HTMLExtractionError,
    extract_html,
)

__all__ = [
    "DEFAULT_MAX_HTML_BYTES",
    "DEFAULT_MIN_CONTENT_CHARS",
    "ExtractedHTML",
    "HTMLExtractionError",
    "extract_html",
]
