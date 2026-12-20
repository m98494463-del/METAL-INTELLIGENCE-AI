"""تبدیل بدنهٔ دریافت‌شدهٔ feed به آیتم‌های نرمال و امن.

مرز ورودی غیرقابل اعتماد: بدنهٔ feed هرگز به‌عنوان XML با گسترش
entity پردازش نمی‌شود (feedparser/sgmllib نه DTD خارجی می‌خواند و
نه entityهای تو در تو را گسترش می‌دهد) و هیچ درخواست شبکه‌ای از این
ماژول صادر نمی‌شود. لینک هر آیتم پیش از خروج از این لایه نرمال و
اعتبارسنجی می‌شود تا schemeهای ناامن و مقصدهای IP خصوصی از منبع
خبر حذف شوند؛ نام‌های DNS در زمان دریافتِ واقعی توسط fetcher امن
با پینینگ IP بررسی می‌شوند.
"""

from __future__ import annotations

import calendar
import hashlib
import ipaddress
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit

import feedparser

from metal_intelligence.urls import normalize_source_url

# سقف پردازش آیتم در هر poll: feedهای دارای تاریخچهٔ بلند نباید یک دور
# Worker را به کار سنگین تبدیل کنند. آیتم‌های بعدی در pollهای بعدی (پس از
# به‌روزرسانی feed) فرصت پردازش می‌یابند.
MAX_ENTRIES_PER_POLL = 200

_TITLE_MAX_LENGTH = 500
_SUMMARY_MAX_LENGTH = 4000
_GUID_MAX_LENGTH = 2048
_KEY_VALUE_MAX_LENGTH = 2048


class FeedParseError(Exception):
    """بدنهٔ پاسخ یک feed قابل‌اتکای RSS/Atom نیست."""


@dataclass(frozen=True)
class ParsedFeedEntry:
    """یک آیتم نرمال‌شدهٔ feed با شناسهٔ پایدار و لینک اعتبارسنجی‌شده."""

    guid: str | None
    link: str | None
    title: str | None
    summary: str | None
    published_at: datetime | None
    # کلید هویت یک‌بار از GUID/لینک کامل ساخته می‌شود؛ ستون‌های guid/link
    # برای ذخیره کوتاه می‌شوند و دیگر نباید مبنای هویت باشند.
    identity_key: str


def entry_identity_key(*, guid: str | None, link: str | None) -> str | None:
    """کلید یکتای پایدار آیتم را برمی‌گرداند؛ در نبود هر دو None.

    GUID/ID اولویت دارد؛ در نبود آن لینک نرمال‌شده هویت آیتم است.
    مقادیر بسیار بلند به hash قطعی تبدیل می‌شوند تا ستون کلید سرریز
    نکند و دو مقدار متفاوت با پیشوند مشترک یکی تلقی نشوند.
    """
    if isinstance(guid, str) and guid.strip():
        return _stable_key("guid", guid)
    if isinstance(link, str) and link.strip():
        return _stable_key("link", link)
    return None


def parse_feed(body: bytes, *, base_url: str) -> tuple[ParsedFeedEntry, ...]:
    """بدنهٔ feed را می‌پارسد و حداکثر MAX_ENTRIES_PER_POLL آیتم می‌دهد.

    feed معتبر بدون آیتم (channel خالی) نتیجهٔ موفق خالی می‌دهد؛
    بدنهٔ خرابی که هیچ آیتمی از آن درنیامده خطاست تا در feed_state
    ثبت شود و poll بعدی دوباره تلاش کند.
    """
    if not isinstance(body, (bytes, bytearray)) or not bytes(body).strip():
        raise FeedParseError("Feed body is empty or not bytes.")

    try:
        parsed = feedparser.parse(bytes(body))
    except Exception as exc:
        # ورودی feed دشمن‌پسند است؛ هیچ استثنای از پارسر نباید مرز این
        # ماژول را بشکند و Worker را از کار بیندازد.
        raise FeedParseError("Feed parser failed on the response body.") from exc
    raw_entries = list(getattr(parsed, "entries", None) or [])
    bozo = bool(getattr(parsed, "bozo", False))
    version = getattr(parsed, "version", None) or ""

    if not raw_entries and (bozo or not version):
        raise FeedParseError("Response body is not a parseable RSS/Atom feed.")

    entries: list[ParsedFeedEntry] = []
    for raw_entry in raw_entries[:MAX_ENTRIES_PER_POLL]:
        try:
            parsed_entry = _convert_entry(raw_entry, base_url=base_url)
        except FeedParseError:
            raise
        except Exception as exc:
            # ورودی غیرقابل اعتماد است؛ خطای تبدیل یک آیتم نباید Worker را
            # برای سایر منابع متوقف کند.
            raise FeedParseError("Feed entry could not be processed.") from exc
        if parsed_entry is not None:
            entries.append(parsed_entry)
    return tuple(entries)


def _convert_entry(raw_entry, *, base_url: str) -> ParsedFeedEntry | None:
    """یک آیتم feedparser را نرمال می‌کند؛ آیتم بدون شناسهٔ پایدار رد می‌شود."""
    full_guid = _clean_text(getattr(raw_entry, "id", None))
    raw_link = getattr(raw_entry, "link", None)
    link = _validated_entry_link(raw_link, base_url=base_url)

    if entry_identity_key(guid=full_guid, link=link) is None:
        # نه GUID/ID دارد و نه لینک معتبر: نه قابل dedup است و نه قابل
        # materialize؛ ثبت آن فقط منجر به entryهای تکراری می‌شد.
        return None

    # کلید هویت از مقدار کامل GUID ساخته می‌شود؛ فقط ذخیرهٔ ستون به سقف
    # کوتاه می‌شود تا دو GUID بلند با پیشوند مشترک یکی تلقی نشوند.
    guid = full_guid[:_GUID_MAX_LENGTH] if full_guid is not None else None

    title = _clean_text(getattr(raw_entry, "title", None))
    if title is not None:
        title = title[:_TITLE_MAX_LENGTH]
    summary = _clean_text(getattr(raw_entry, "summary", None))
    if summary is not None:
        summary = summary[:_SUMMARY_MAX_LENGTH]

    # published تنها مبنای تاریخ انتشار است. updated زمان آخرین تغییر
    # محتواست و نباید به‌صورت پنهان به‌عنوان published_at ثبت شود.
    published_at = _feed_datetime(raw_entry.get("published_parsed"))
    return ParsedFeedEntry(
        guid=guid,
        link=link,
        title=title,
        summary=summary,
        published_at=published_at,
        identity_key=entry_identity_key(guid=full_guid, link=link),
    )


def _validated_entry_link(raw_link, *, base_url: str) -> str | None:
    """لینک آیتم را نرمال و مقصد IP literal غیرعمومی را رد می‌کند."""
    if not isinstance(raw_link, str):
        return None
    candidate = raw_link.strip()
    if not candidate:
        return None
    # feedهای واقعی گاهی لینک نسبی می‌دهند؛ مرجع، URL نهایی feed پس از
    # redirect است تا لینک به دامنهٔ منبع برسد نه دامنهٔ میانی.
    try:
        absolute = urljoin(base_url, candidate)
        normalized = normalize_source_url(absolute)
        host = urlsplit(normalized).hostname
    except (TypeError, ValueError):
        return None
    if host is None:
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # نام DNS: اعتبار عمومی‌بودن مقصد در زمان دریافت (پینینگ IP) سنجیده می‌شود.
        return normalized
    if not address.is_global or address.is_multicast:
        # لینک خبری به IP خصوصی/loopback/link-local (از جمله metadata) هرگز
        # به صف دریافت نمی‌رود؛ حمله‌کننده کنترل‌کنندهٔ feed است.
        return None
    return normalized


def _clean_text(value) -> str | None:
    """متن feed را به str تمیز تبدیل می‌کند؛ خالی و غیرمتن None."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _feed_datetime(struct_time) -> datetime | None:
    """زمان feed را به UTC آگاه تبدیل می‌کند؛ مقدار غیرقابل‌تبدیل None.

    feedparser ساختار زمان را پیش‌تر به UTC نرمال کرده است
    (تاریخ‌های بدون timezone هم به‌عنوان UTC تفسیر می‌شوند).
    """
    if struct_time is None:
        return None
    try:
        epoch = calendar.timegm(struct_time)
        return datetime.fromtimestamp(epoch, tz=UTC)
    except (TypeError, ValueError, OverflowError, IndexError):
        return None


def _stable_key(prefix: str, value: str) -> str:
    value = value.strip()
    if not value:
        # خالی از نظر entry_identity_key رد شده؛ محافظ داخلی.
        raise ValueError("identity value cannot be empty.")
    if len(value) > _KEY_VALUE_MAX_LENGTH:
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        return f"{prefix}:sha256:{digest}"
    return f"{prefix}:{value}"
