"""استخراج متن مقاله از پاسخ HTML که قبلاً با fetch_url دریافت شده است."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime

from metal_intelligence.fetching import FetchResponse
from metal_intelligence.urls import normalize_source_url

DEFAULT_MAX_HTML_BYTES = 2_000_000
DEFAULT_MIN_CONTENT_CHARS = 100


class HTMLExtractionError(ValueError):
    """پاسخ دریافت‌شده HTML معتبر یا متن مقالهٔ کافی ندارد."""


@dataclass(frozen=True, slots=True)
class ExtractedHTML:
    """خروجی استخراج HTML؛ تاریخ تنها در صورت یافتن تاریخ قابل‌اتکا مقدار می‌گیرد."""

    title: str | None
    text: str
    published_at: datetime | None
    content_hash: str


def _normalize_text(value: str) -> str:
    """فاصله‌ها را استاندارد می‌کند، بدون آنکه مرز پاراگراف‌ها حذف شود."""
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = []
    for paragraph in re.split(r"\n\s*\n", value):
        normalized = re.sub(r"[\t\f\v ]+", " ", paragraph)
        normalized = "\n".join(line.strip() for line in normalized.splitlines())
        normalized = normalized.strip()
        if normalized:
            paragraphs.append(normalized)
    return "\n\n".join(paragraphs)


def _parse_source_datetime(value: object) -> datetime | None:
    """تاریخ منبع را بدون حدس timezone یا جایگزینی با زمان دریافت parse می‌کند."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        candidate = value.strip()
        try:
            parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
        except ValueError:
            try:
                parsed = parsedate_to_datetime(candidate)
            except (TypeError, ValueError, OverflowError):
                return None
    else:
        return None

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def extract_html(
    response: FetchResponse,
    *,
    max_bytes: int = DEFAULT_MAX_HTML_BYTES,
    min_content_chars: int = DEFAULT_MIN_CONTENT_CHARS,
) -> ExtractedHTML:
    """متن اصلی را فقط از بدنهٔ FetchResponse استخراج می‌کند؛ هیچ درخواست شبکه‌ای نمی‌سازد.

    response.final_url صرفاً context پردازش است. URL اصلی مقاله باید از ورودی Feed/Source
    جداگانه در Article ذخیره شود. تگ canonical صفحه خوانده یا برای deduplication استفاده نمی‌شود.
    """
    if not isinstance(response, FetchResponse):
        raise TypeError("response must be a FetchResponse returned by fetch_url")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    if (
        isinstance(min_content_chars, bool)
        or not isinstance(min_content_chars, int)
        or min_content_chars < 1
    ):
        raise ValueError("min_content_chars must be a positive integer")
    if not isinstance(response.body, bytes):
        raise TypeError("FetchResponse.body must be bytes")
    if not 200 <= response.status_code < 300:
        raise HTMLExtractionError("Only successful HTTP responses can be extracted")
    if len(response.body) > max_bytes:
        raise HTMLExtractionError("HTML response exceeds the configured size limit")
    if not response.body:
        raise HTMLExtractionError("HTML response is empty")

    content_type = next(
        (value for key, value in response.headers.items() if key.lower() == "content-type"),
        "",
    )
    media_type = content_type.split(";", maxsplit=1)[0].strip().lower()
    if media_type and media_type not in {"text/html", "application/xhtml+xml"}:
        raise HTMLExtractionError("HTTP response is not HTML")

    try:
        page_url = normalize_source_url(response.final_url)
    except ValueError as exc:
        raise HTMLExtractionError("Final response URL is not a valid HTTP(S) URL") from exc

    # عمداً از trafilatura.fetch_url استفاده نمی‌شود؛ دریافت شبکه فقط fetch_url انجام می‌دهد.
    try:
        from trafilatura import extract_with_metadata

        document = extract_with_metadata(
            response.body,
            url=page_url,
            include_comments=False,
            include_tables=True,
            include_images=False,
        )
    except Exception as exc:  # noqa: BLE001 - خطای parser نباید بدنه یا دادهٔ منبع را افشا کند.
        raise HTMLExtractionError("Trafilatura could not parse the HTML response") from exc

    if document is None:
        raise HTMLExtractionError("No article content was found in the HTML response")

    text = _normalize_text(getattr(document, "text", None) or "")
    if len(text) < min_content_chars:
        raise HTMLExtractionError("Extracted article text is shorter than the minimum length")

    raw_title = getattr(document, "title", None)
    title = re.sub(r"\s+", " ", raw_title).strip() if isinstance(raw_title, str) else None
    if title:
        title = title[:1000]
    else:
        title = None

    published_at = _parse_source_datetime(getattr(document, "date", None))
    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return ExtractedHTML(
        title=title,
        text=text,
        published_at=published_at,
        content_hash=content_hash,
    )
