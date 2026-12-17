"""تبدیل بایت‌های از قبل دریافت‌شدهٔ RSS/Atom به رکوردهای ساده و قابل‌اعتمادتر.

این ماژول فقط feedparser.parse را روی bytes اجرا می‌کند. هیچ URL یا تابع downloader
به feedparser داده نمی‌شود؛ دریافت شبکه باید پیش‌تر با fetch_url انجام شده باشد.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin

import feedparser

from metal_intelligence.urls import normalize_source_url

DEFAULT_MAX_FEED_BYTES = 2_000_000
DEFAULT_MAX_FEED_ENTRIES = 100
_MAX_TITLE_CHARS = 1000
_DTD_OR_ENTITY_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


class FeedParseError(ValueError):
    """فید RSS/Atom قابل‌پردازش نیست یا محدودیت ورودی را نقض می‌کند."""


@dataclass(frozen=True, slots=True)
class FeedEntry:
    """اطلاعات فهرست‌شده در Feed؛ summary عمداً به‌عنوان متن مقاله ذخیره نمی‌شود."""

    url: str
    title: str | None
    published_at: datetime | None


@dataclass(frozen=True, slots=True)
class FeedDocument:
    """فید معتبر به همراه ورودی‌های دارای URL مجاز."""

    version: str
    title: str | None
    entries: tuple[FeedEntry, ...]


class _PlainTextParser(HTMLParser):
    """حذف markup عنوان فید بدون اجرای HTML یا بارگذاری محتوای خارجی."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _plain_title(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    parser = _PlainTextParser()
    parser.feed(value)
    parser.close()
    title = re.sub(r"\s+", " ", " ".join(parser.parts)).strip()
    return title[:_MAX_TITLE_CHARS] or None


def _published_at(value: object) -> datetime | None:
    """تاریخ انتشار اصلی را حفظ می‌کند؛ updated و زمان دریافت جایگزین آن نیستند."""
    if not isinstance(value, str) or not value.strip():
        return None

    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            return None

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _entry_link(entry: object) -> str | None:
    links = entry.get("links", []) if hasattr(entry, "get") else []
    if isinstance(links, list):
        for link in links:
            if not hasattr(link, "get"):
                continue
            href = link.get("href")
            rel = str(link.get("rel", "alternate")).lower()
            media_type = str(link.get("type", "")).lower()
            if (
                isinstance(href, str)
                and rel == "alternate"
                and (not media_type or "html" in media_type or "xhtml" in media_type)
            ):
                return href

    link = entry.get("link") if hasattr(entry, "get") else None
    return link if isinstance(link, str) else None


def parse_feed(
    body: bytes,
    feed_url: str,
    *,
    max_bytes: int = DEFAULT_MAX_FEED_BYTES,
    max_entries: int = DEFAULT_MAX_FEED_ENTRIES,
) -> FeedDocument:
    """فقط یک payload بایتی RSS/Atom را parse می‌کند؛ این تابع هرگز شبکه را لمس نمی‌کند."""
    if not isinstance(body, bytes):
        raise TypeError("Feed body must be bytes; pass FetchResponse.body, not a URL")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries <= 0:
        raise ValueError("max_entries must be a positive integer")
    if not body:
        raise FeedParseError("Feed response is empty")
    if len(body) > max_bytes:
        raise FeedParseError("Feed response exceeds the configured byte limit")
    # Removing NUL bytes also detects ASCII DTD/entity declarations in UTF-16/32 XML.
    if _DTD_OR_ENTITY_RE.search(body.replace(b"\x00", b"")):
        raise FeedParseError("DOCTYPE and ENTITY declarations are not accepted in feeds")

    try:
        base_url = normalize_source_url(feed_url)
    except ValueError as exc:
        raise FeedParseError("Feed URL must be a valid HTTP(S) URL") from exc

    try:
        # Passing bytes (never a URL string) prevents feedparser from performing HTTP I/O.
        parsed = feedparser.parse(
            body,
            resolve_relative_uris=False,
            sanitize_html=True,
        )
    except Exception as exc:  # noqa: BLE001 - خطای parser بدون افشای محتوا گزارش می‌شود.
        raise FeedParseError("Feed parser rejected the supplied payload") from exc

    version = getattr(parsed, "version", "")
    if not isinstance(version, str) or not version:
        raise FeedParseError("Payload is not a supported RSS or Atom feed")
    if getattr(parsed, "bozo", False):
        raise FeedParseError("Feed XML is malformed")

    raw_entries = getattr(parsed, "entries", [])
    if not isinstance(raw_entries, list):
        raise FeedParseError("Feed entries have an invalid structure")
    if len(raw_entries) > max_entries:
        raise FeedParseError("Feed contains more entries than the configured limit")

    raw_feed = getattr(parsed, "feed", {})
    title = _plain_title(raw_feed.get("title")) if hasattr(raw_feed, "get") else None
    entries: list[FeedEntry] = []
    seen_urls: set[str] = set()

    for raw_entry in raw_entries:
        href = _entry_link(raw_entry)
        if not href:
            continue
        try:
            article_url = normalize_source_url(urljoin(base_url, href))
        except ValueError:
            # Enclosure, javascript:, file: and malformed links are not article URLs.
            continue
        if article_url in seen_urls:
            continue
        seen_urls.add(article_url)

        title_value = raw_entry.get("title") if hasattr(raw_entry, "get") else None
        published_value = raw_entry.get("published") if hasattr(raw_entry, "get") else None
        entries.append(
            FeedEntry(
                url=article_url,
                title=_plain_title(title_value),
                published_at=_published_at(published_value),
            )
        )

    return FeedDocument(version=version, title=title, entries=tuple(entries))
