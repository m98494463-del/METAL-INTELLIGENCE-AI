"""استخراج امن متن، عنوان و تاریخ انتشار از HTML.

محتوای دریافت‌شده از وب داده غیرقابل‌اعتماد است. این ماژول HTML را فقط
به‌عنوان داده parse می‌کند: هیچ اسکریپت، URL خارجی یا محتوای جانبی
(نظیر iframe و object) در خروجی نمی‌آید و تنها متن پاراگراف‌ها، عنوان
و تاریخ انتشار بازگردانده می‌شود.

استخراج metadata و تاریخ با ``html.parser`` استاندارد انجام می‌شود؛ استخراج متن اصلی
با Trafilatura از بایت‌های پاسخ دریافت‌شده انجام می‌گیرد و هیچ درخواست شبکه‌ای نمی‌سازد.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from html import unescape
from html.parser import HTMLParser

from metal_intelligence.fetching import FetchResponse
from metal_intelligence.urls import normalize_source_url

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RUN = re.compile(r"[ \t\r\f\v]+")
_META_PUBLISHED_PROPERTIES = (
    ("property", "article:published_time"),
    ("name", "article:published_time"),
    ("name", "publish-date"),
    ("name", "publication_date"),
    ("name", "date"),
    ("itemprop", "datePublished"),
    # dateModified عمداً پذیرفته نمی‌شود: تاریخ ویرایش معنای متفاوتی از
    # تاریخ انتشار دارد و نباید به‌عنوان published_at ذخیره شود.
)


class ExtractionError(Exception):
    """ورودی قابل پردازش نیست."""


class EmptyArticleError(ExtractionError):
    """هیچ متنی از سند استخراج نشده است.

    این حالت گذرا در نظر گرفته می‌شود (صفحهٔ JS-رندر یا محتوای غیرمتنی)
    و نباید در دیتابیس ذخیره شود تا اجرای بعدی دوباره تلاش کند.
    """


class UnsupportedContentTypeError(ExtractionError):
    """پاسخ با Content-Type غیر HTML است (نظیر PDF یا دادهٔ باینری).

    برخلاف EmptyArticleError گذرا نیست: هر تلاش مجدد همان پاسخ را
    می‌گیرد، بنابراین پردازش دوباره نتیجهٔ متفاوتی ندارد.
    """


@dataclass(frozen=True)
class ExtractedArticle:
    """نتیجهٔ استخراج محتوا از یک سند HTML."""

    title: str | None
    published_at: datetime | None
    paragraphs: tuple[str, ...]
    text: str

    @property
    def is_empty(self) -> bool:
        """درستی اگر هیچ متنی استخراج نشده باشد."""
        return not self.paragraphs


@dataclass
class _ParserState:
    title_parts: list[str] = field(default_factory=list)
    in_title: bool = False
    h1_parts: list[str] = field(default_factory=list)
    h1_depth: int = 0
    paragraph_parts: list[str] = field(default_factory=list)
    paragraphs: list[str] = field(default_factory=list)
    paragraph_depth: int = 0
    layout_depth: int = 0
    skip_depth: int = 0
    # متادیتای صریح انتشار و عنصرهای <time> جدا جمع می‌شوند؛
    # اولویت با متادیتای صریح است (بخش اولویت در extract_article).
    meta_published_candidates: list[str] = field(default_factory=list)
    time_candidates: list[str] = field(default_factory=list)


# عناصری که متن آن‌ها هرگز وارد خروجی نمی‌شود.
# head جداگانه رد نمی‌شود چون title و meta در آن قرار دارند.
_SKIP_TAGS = {"script", "style", "noscript", "template", "svg"}

# بخش‌های چیدمان صفحه: متن پاراگرافی آن‌ها بخشی از بدنهٔ مقاله نیست؛
# برخلاف skip کامل، عنوان سند و h1 داخل آن‌ها (نظیر h1 در header) حفظ می‌شود.
_LAYOUT_TAGS = {"nav", "aside", "footer", "header"}

# عناصری که متن آن‌ها بخشی از بدنهٔ مقاله نیست.
# عنوان سند و h1 جداگانه استخراج می‌شوند.
_PARAGRAPH_TAGS = {"p", "li", "blockquote"}


def _clean_text(raw: str) -> str:
    """نویسه‌های کنترلی و فاصله‌های اضافی را حذف و entityها را گشوده می‌کند."""
    text = unescape(raw)
    text = _CONTROL_CHARS.sub("", text)
    text = _WHITESPACE_RUN.sub(" ", text)
    return text.strip()


class _ArticleHTMLParser(HTMLParser):
    """Parser فقط‌خواندنی که عنوان، پاراگراف‌ها و زمان انتشار را جمع می‌کند."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.state = _ParserState()

    # -- ساختار --

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        state = self.state
        normalized_tag = tag.lower()
        attribute_map = {name.lower(): (value or "") for name, value in attrs}

        if normalized_tag in _SKIP_TAGS:
            state.skip_depth += 1
            return
        if state.skip_depth:
            return

        if normalized_tag in _LAYOUT_TAGS:
            state.layout_depth += 1
        elif normalized_tag == "title":
            state.in_title = True
        elif normalized_tag == "h1":
            state.h1_depth += 1
        elif normalized_tag in _PARAGRAPH_TAGS:
            # HTML ناقص: <p> بسته‌نشده نباید با پاراگراف بعدی ادغام شود؛
            # شروع تگ پاراگراف جدید، پاراگراف جاری را ضمنی می‌بندد.
            if state.paragraph_depth:
                self._flush_paragraph()
            state.paragraph_depth += 1
        elif normalized_tag == "meta":
            self._collect_meta(attribute_map)
        elif normalized_tag == "time":
            datetime_value = attribute_map.get("datetime")
            if datetime_value:
                # <time> داخل بخش‌های چیدمان (نظیر فهرست مقاله‌های مرتبط در
                # aside) متعلق به این مقاله نیست و کاندیدای انتشار نمی‌شود.
                if not state.layout_depth:
                    state.time_candidates.append(datetime_value)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "meta":
            self._collect_meta({name.lower(): (value or "") for name, value in attrs})

    def handle_endtag(self, tag: str) -> None:
        state = self.state
        normalized_tag = tag.lower()

        if normalized_tag in _SKIP_TAGS:
            if state.skip_depth:
                state.skip_depth -= 1
            return
        if state.skip_depth:
            return

        if normalized_tag in _LAYOUT_TAGS:
            state.layout_depth = max(0, state.layout_depth - 1)
        elif normalized_tag == "title":
            state.in_title = False
        elif normalized_tag == "h1":
            state.h1_depth = max(0, state.h1_depth - 1)
        elif normalized_tag in _PARAGRAPH_TAGS:
            state.paragraph_depth = max(0, state.paragraph_depth - 1)
            if state.paragraph_depth == 0:
                self._flush_paragraph()

    def handle_data(self, data: str) -> None:
        state = self.state
        if state.skip_depth:
            return
        if state.in_title:
            state.title_parts.append(data)
        if state.h1_depth:
            state.h1_parts.append(data)
        # متن پاراگرافی داخل بخش‌های چیدمان (nav، aside، footer، header)
        # وارد بدنهٔ مقاله نمی‌شود.
        if state.paragraph_depth and not state.layout_depth:
            state.paragraph_parts.append(data)

    # -- متادیتا --

    def _collect_meta(self, attribute_map: dict[str, str]) -> None:
        state = self.state
        content = attribute_map.get("content", "")
        if not content:
            return
        for key, expected in _META_PUBLISHED_PROPERTIES:
            if attribute_map.get(key, "").lower() == expected.lower():
                state.meta_published_candidates.append(content)
                return

    def _flush_paragraph(self) -> None:
        state = self.state
        paragraph = _clean_text("".join(state.paragraph_parts))
        state.paragraph_parts.clear()
        if paragraph:
            state.paragraphs.append(paragraph)

    def result(
        self,
    ) -> tuple[str | None, tuple[str, ...], list[str], list[str]]:
        state = self.state
        if state.paragraph_depth:
            self._flush_paragraph()

        title = _clean_text("".join(state.title_parts)) or None
        if title is None:
            title = _clean_text("".join(state.h1_parts)) or None

        return (
            title,
            tuple(state.paragraphs),
            state.meta_published_candidates,
            state.time_candidates,
        )


def _decode_body(body: bytes, headers: Mapping[str, str] | None) -> str:
    """بدنهٔ بایت‌ها را با ترتیب charset هدر HTTP، متا و UTF-8 رمزگشایی می‌کند."""
    declared: str | None = None
    if headers:
        content_type = _header_value(headers, "content-type")
        match = re.search(r"charset=([^\s;]+)", content_type, re.IGNORECASE)
        if match:
            declared = match.group(1).strip("\"'")

    candidates: list[str] = []
    if declared:
        candidates.append(declared)

    meta_match = re.search(
        rb"""<meta[^>]+charset\s*=\s*["']?\s*([a-zA-Z0-9_\-]+)""",
        body[:4096],
        re.IGNORECASE,
    )
    if meta_match:
        candidates.append(meta_match.group(1).decode("ascii", errors="ignore"))

    candidates.append("utf-8")

    for encoding in candidates:
        try:
            return body.decode(encoding, errors="strict")
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", errors="replace")


def _parse_published_at(candidates: list[str]) -> datetime | None:
    """نخستین مقدار قابل‌اعتماد ISO-8601 را به datetime آگاه از منطقهٔ زمانی تبدیل می‌کند."""
    for candidate in candidates:
        value = candidate.strip()
        if not value:
            continue
        # قالب‌های رایج W3C/ISO؛ جداکنندهٔ فضا و تاریخ فقط-شماری نیز پذیرفته می‌شود.
        normalized = value.replace("Z", "+00:00") if value.endswith("Z") else value
        if " " in normalized and "T" not in normalized:
            normalized = normalized.replace(" ", "T", 1)
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            continue
        if parsed.tzinfo is not None:
            return parsed
        # مقدار بدون منطقهٔ زمانی معتبر محسوب نمی‌شود؛ ردیابی به منبع نیازمند قطعیت است.
    return None


# انواع محتوایی که به‌عنوان سند HTML قابل استخراج‌اند.
_HTML_MEDIA_TYPES = {"text/html", "application/xhtml+xml"}


def _header_value(headers: Mapping[str, str], name: str) -> str:
    """جست‌وجوی هدر بدون حساسیت به بزرگی حروف (پاسخ واقعی و تست‌ها dict ساده)."""
    direct = headers.get(name)
    if direct is not None:
        return direct
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return ""


def _media_type_of(content_type: str) -> str:
    """بخش media type هدر Content-Type را جدا از پارامترها برمی‌گرداند."""
    return content_type.split(";", 1)[0].strip().lower()


def extract_article(
    body: bytes,
    *,
    headers: Mapping[str, str] | None = None,
    max_paragraphs: int = 500,
) -> ExtractedArticle:
    """متن، عنوان و زمان انتشار را از HTML غیرقابل‌اعتماد استخراج می‌کند.

    ورودی باید بایت‌های خام پاسخ HTTP باشد. اگر هدر Content-Type موجود
    باشد و نوع آن HTML نباشد (نظیر PDF یا دادهٔ باینری)، پیش از هر پردازشی
    ``UnsupportedContentTypeError`` پرتاب می‌شود. خروجی فقط متن پاک‌شده
    است؛ هیچ محتوای اجراشدنی از سند منتقل نمی‌شود.
    """
    if not isinstance(body, (bytes, bytearray)):
        raise ExtractionError("Article body must be bytes.")
    valid_max_paragraphs = (
        not isinstance(max_paragraphs, bool)
        and isinstance(max_paragraphs, int)
        and max_paragraphs >= 0
    )
    if not valid_max_paragraphs:
        raise ValueError("max_paragraphs must be a non-negative integer.")

    if headers is not None:
        content_type = _header_value(headers, "content-type")
        media_type = _media_type_of(content_type)
        # نبود Content-Type پذیرفته می‌شود (بعضی سرورها هدر را نمی‌فرستند)؛
        # اما اعلام صریح نوع غیر HTML رد می‌شود.
        if media_type and media_type not in _HTML_MEDIA_TYPES:
            raise UnsupportedContentTypeError("Response content type is not HTML.")

    document = _decode_body(bytes(body), headers)

    parser = _ArticleHTMLParser()
    try:
        parser.feed(document)
        parser.close()
    except Exception as exc:  # html.parser در برابر ورودی خراب مقاوم است اما برای اطمینان
        raise ExtractionError("Malformed HTML could not be parsed.") from exc

    title, paragraphs, meta_candidates, time_candidates = parser.result()

    if len(paragraphs) > max_paragraphs:
        paragraphs = paragraphs[:max_paragraphs]

    # اولویت تاریخ انتشار: ابتدا متادیتای صریح سند، سپس عنصر <time>.
    # مقاله‌های مرتبط یا قدیمی ممکن است <time> زودتری در سند داشته باشند؛
    # ترتیب سند نباید بر اعلام صریح منبع غلبه کند.
    published_at = _parse_published_at(meta_candidates)
    if published_at is None:
        published_at = _parse_published_at(time_candidates)

    return ExtractedArticle(
        title=title,
        published_at=published_at,
        paragraphs=paragraphs,
        text="\n\n".join(paragraphs),
    )


@dataclass(frozen=True)
class ExtractedHTML:
    """متن اصلی استخراج‌شده از یک FetchResponse، همراه هش محتوای پایدار."""

    title: str | None
    text: str
    published_at: datetime | None
    content_hash: str


class HTMLExtractionError(ExtractionError):
    """پاسخ HTML قابل استخراج یا دارای متن مقالهٔ کافی نیست."""


def extract_html(
    response: FetchResponse,
    *,
    max_bytes: int = 2_000_000,
    min_content_chars: int = 100,
) -> ExtractedHTML:
    """متن مقاله را فقط از پاسخ امن دریافت‌شده استخراج می‌کند؛ شبکه‌ای ایجاد نمی‌شود."""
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
    if not response.body:
        raise HTMLExtractionError("HTML response is empty")
    if len(response.body) > max_bytes:
        raise HTMLExtractionError("HTML response exceeds the configured size limit")

    content_type = _header_value(response.headers, "content-type")
    media_type = _media_type_of(content_type)
    if media_type and media_type not in _HTML_MEDIA_TYPES:
        raise HTMLExtractionError("HTTP response is not HTML")
    try:
        page_url = normalize_source_url(response.final_url)
    except ValueError as exc:
        raise HTMLExtractionError("Final response URL is not a valid HTTP(S) URL") from exc

    parser = _ArticleHTMLParser()
    try:
        document_text = _decode_body(response.body, response.headers)
        parser.feed(document_text)
        parser.close()
        _parser_title, _paragraphs, meta_dates, time_dates = parser.result()
    except Exception as exc:  # noqa: BLE001 - خطای parser بدون افشای بدنه گزارش می‌شود.
        raise HTMLExtractionError("HTML metadata could not be parsed") from exc

    published_at = _parse_published_at(meta_dates) or _parse_published_at(time_dates)

    # دریافت شبکه فقط در fetch_url انجام شده است؛ trafilatura فقط bytes می‌گیرد.
    try:
        from trafilatura import extract_with_metadata

        document = extract_with_metadata(
            response.body,
            url=page_url,
            include_comments=False,
            include_tables=True,
            include_images=False,
        )
    except Exception as exc:  # noqa: BLE001 - دادهٔ وب نباید وارد log یا error response شود.
        raise HTMLExtractionError("HTML extraction engine failed") from exc

    if document is None:
        raise HTMLExtractionError("No article content was found in the HTML response")

    extracted_text = str(getattr(document, "text", None) or "")
    normalized_text = extracted_text.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = [
        re.sub(r"\s+", " ", paragraph).strip()
        for paragraph in re.split(r"\n\s*\n", normalized_text)
        if paragraph.strip()
    ]
    extracted_text = "\n\n".join(paragraphs)
    if len(extracted_text) < min_content_chars:
        raise HTMLExtractionError("Extracted article text is shorter than the minimum length")

    raw_title = getattr(document, "title", None)
    title = re.sub(r"\s+", " ", raw_title).strip() if isinstance(raw_title, str) else None
    title = title[:500] if title else None
    if published_at is None:
        metadata_date = getattr(document, "date", None)
        if isinstance(metadata_date, str):
            published_at = _parse_published_at([metadata_date])

    digest = hashlib.sha256(extracted_text.encode("utf-8")).hexdigest()
    return ExtractedHTML(
        title=title,
        text=extracted_text,
        published_at=published_at,
        content_hash=digest,
    )
