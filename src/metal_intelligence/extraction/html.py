"""استخراج امن متن، عنوان و تاریخ انتشار از HTML.

محتوای دریافت‌شده از وب داده غیرقابل‌اعتماد است. این ماژول HTML را فقط
به‌عنوان داده parse می‌کند: هیچ اسکریپت، URL خارجی یا محتوای جانبی
(نظیر iframe و object) در خروجی نمی‌آید و تنها متن پاراگراف‌ها، عنوان
و تاریخ انتشار بازگردانده می‌شود.

وابستگی خارجی ندارد و با ``html.parser`` استاندارد کار می‌کند.
"""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from html import unescape
from html.parser import HTMLParser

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


class EncodingError(ExtractionError):
    """رمزگشایی متن مبهم یا نامعتبر است و نباید ذخیره شود."""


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
    article_meta_published_candidates: list[str] = field(default_factory=list)
    meta_published_candidates: list[str] = field(default_factory=list)
    jsonld_published_candidates: list[str] = field(default_factory=list)
    jsonld_script_parts: list[str] = field(default_factory=list)
    jsonld_script_active: bool = False
    jsonld_script_overflow: bool = False
    jsonld_script_chars: int = 0
    jsonld_script_count: int = 0
    article_depth: int = 0
    main_depth: int = 0
    time_candidates: list[str] = field(default_factory=list)


# سقف metadata ساخت‌یافته از سند شخص ثالث؛ JSON-LD فقط به‌عنوان داده parse می‌شود.
_MAX_JSONLD_SCRIPT_CHARS = 65_536
_MAX_JSONLD_SCRIPTS = 8
_MAX_JSONLD_NODES = 5_000
_MAX_JSONLD_DEPTH = 16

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

        if normalized_tag == "script":
            if (
                not state.skip_depth
                and attribute_map.get("type", "").split(";", 1)[0].strip().lower()
                == "application/ld+json"
                and state.jsonld_script_count < _MAX_JSONLD_SCRIPTS
            ):
                state.jsonld_script_active = True
                state.jsonld_script_overflow = False
                state.jsonld_script_chars = 0
                state.jsonld_script_parts = []
                state.jsonld_script_count += 1
            state.skip_depth += 1
            return
        if normalized_tag in _SKIP_TAGS:
            state.skip_depth += 1
            return
        if state.skip_depth:
            return

        if normalized_tag in _LAYOUT_TAGS:
            state.layout_depth += 1
        elif normalized_tag == "article":
            state.article_depth += 1
        elif normalized_tag == "main":
            state.main_depth += 1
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
                if not state.layout_depth and (state.article_depth or state.main_depth):
                    state.time_candidates.append(datetime_value)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "meta":
            self._collect_meta({name.lower(): (value or "") for name, value in attrs})

    def handle_endtag(self, tag: str) -> None:
        state = self.state
        normalized_tag = tag.lower()

        if normalized_tag == "script":
            if state.jsonld_script_active:
                if not state.jsonld_script_overflow:
                    raw_json = "".join(state.jsonld_script_parts)
                    state.jsonld_published_candidates.extend(_jsonld_published_values(raw_json))
                state.jsonld_script_active = False
                state.jsonld_script_parts.clear()
            if state.skip_depth:
                state.skip_depth -= 1
            return
        if normalized_tag in _SKIP_TAGS:
            if state.skip_depth:
                state.skip_depth -= 1
            return
        if state.skip_depth:
            return

        if normalized_tag in _LAYOUT_TAGS:
            state.layout_depth = max(0, state.layout_depth - 1)
        elif normalized_tag == "article":
            state.article_depth = max(0, state.article_depth - 1)
        elif normalized_tag == "main":
            state.main_depth = max(0, state.main_depth - 1)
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
            if state.jsonld_script_active and not state.jsonld_script_overflow:
                remaining = _MAX_JSONLD_SCRIPT_CHARS - state.jsonld_script_chars
                if len(data) > remaining:
                    state.jsonld_script_overflow = True
                    state.jsonld_script_parts.clear()
                else:
                    state.jsonld_script_parts.append(data)
                    state.jsonld_script_chars += len(data)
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
                if expected.lower() == "article:published_time":
                    state.article_meta_published_candidates.append(content)
                else:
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
    ) -> tuple[str | None, tuple[str, ...], list[str], list[str], list[str], list[str]]:
        state = self.state
        if state.paragraph_depth:
            self._flush_paragraph()

        title = _clean_text("".join(state.title_parts)) or None
        if title is None:
            title = _clean_text("".join(state.h1_parts)) or None

        return (
            title,
            tuple(state.paragraphs),
            state.article_meta_published_candidates,
            state.jsonld_published_candidates,
            state.meta_published_candidates,
            state.time_candidates,
        )


def _known_encoding(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return codecs.lookup(value).name
    except LookupError:
        return None


def _try_decode(body: bytes, encoding: str | None) -> str | None:
    if encoding is None:
        return None
    try:
        return body.decode(encoding, errors="strict")
    except (LookupError, UnicodeDecodeError):
        return None


def _require_clean_decoding(text: str) -> str:
    if "\ufffd" in text:
        raise EncodingError("Article text contains replacement characters.")
    return text


def _decode_body(body: bytes, headers: Mapping[str, str] | None) -> str:
    """Decode strictly and reject ambiguous or undecodable text.

    A declared legacy charset must not silently turn valid UTF-8 into mojibake.
    An explicit UTF-8 HTTP header retains precedence over a conflicting meta tag;
    otherwise conflicting successful decodings are rejected fail-closed.
    """
    declared: str | None = None
    if headers:
        content_type = _header_value(headers, "content-type")
        match = re.search(r"charset=([^\s;]+)", content_type, re.IGNORECASE)
        if match:
            declared = match.group(1).strip("\"'")

    meta_match = re.search(
        rb"""<meta[^>]+charset\s*=\s*["']?\s*([a-zA-Z0-9_\-]+)""",
        body[:4096],
        re.IGNORECASE,
    )
    meta_declared = meta_match.group(1).decode("ascii", errors="ignore") if meta_match else None

    header_encoding = _known_encoding(declared)
    meta_encoding = _known_encoding(meta_declared)
    header_text = _try_decode(body, header_encoding)
    meta_text = _try_decode(body, meta_encoding)
    utf8_text = _try_decode(body, "utf-8")

    if header_encoding == "utf-8" and header_text is not None:
        return _require_clean_decoding(header_text)

    if header_encoding not in (None, "utf-8") and header_text is not None:
        if utf8_text is not None and header_text != utf8_text:
            raise EncodingError("Conflicting declared and UTF-8 text encodings.")
        return _require_clean_decoding(header_text)

    if meta_encoding is not None and meta_text is not None:
        if utf8_text is not None and meta_text != utf8_text:
            raise EncodingError("Conflicting meta and UTF-8 text encodings.")
        return _require_clean_decoding(meta_text)

    if utf8_text is not None:
        return _require_clean_decoding(utf8_text)

    raise EncodingError("Article text encoding is missing, invalid, or ambiguous.")


def _jsonld_published_values(raw_json: str) -> list[str]:
    """استخراج محدود و فقط‌خواندنی datePublished از JSON-LD، بدون اجرای کد."""
    try:
        document = json.loads(raw_json)
    except (TypeError, ValueError, RecursionError):
        return []

    values: list[str] = []
    visited = 0
    article_types = {
        "article",
        "newsarticle",
        "blogposting",
        "report",
        "reportagenewsarticle",
    }

    def visit(value: object, depth: int) -> None:
        nonlocal visited
        if depth > _MAX_JSONLD_DEPTH or visited >= _MAX_JSONLD_NODES:
            return
        visited += 1

        if isinstance(value, list):
            for item in value:
                visit(item, depth + 1)
            return
        if not isinstance(value, dict):
            return

        raw_type = value.get("@type")
        type_values = raw_type if isinstance(raw_type, list) else [raw_type]
        normalized_types = {
            item.rsplit("/", 1)[-1].lower() for item in type_values if isinstance(item, str)
        }
        # اگر نوع صریحاً غیرمقاله‌ای است، تاریخ آن را به مقاله نسبت نده.
        article_like = not normalized_types or bool(normalized_types & article_types)
        published = value.get("datePublished")
        if article_like:
            if isinstance(published, str):
                values.append(published)
            elif isinstance(published, list):
                values.extend(item for item in published if isinstance(item, str))

        for key, child in value.items():
            if key in {"datePublished", "dateModified"}:
                continue
            if isinstance(child, (dict, list)):
                visit(child, depth + 1)

    visit(document, 0)
    return values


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

    (
        title,
        paragraphs,
        article_meta_candidates,
        jsonld_candidates,
        meta_candidates,
        time_candidates,
    ) = parser.result()

    if len(paragraphs) > max_paragraphs:
        paragraphs = paragraphs[:max_paragraphs]

    # اولویت تاریخ انتشار: article:published_time، سپس JSON-LD و بعد
    # <time> در ناحیهٔ مقاله. metaهای عمومی فقط fallback نهایی‌اند.
    # JSON-LD صرفاً parse می‌شود؛ هیچ اسکریپتی اجرا نمی‌شود.
    published_at = _parse_published_at(article_meta_candidates)
    if published_at is None:
        published_at = _parse_published_at(jsonld_candidates)
    if published_at is None:
        published_at = _parse_published_at(time_candidates)
    if published_at is None:
        published_at = _parse_published_at(meta_candidates)

    return ExtractedArticle(
        title=title,
        published_at=published_at,
        paragraphs=paragraphs,
        text="\n\n".join(paragraphs),
    )
