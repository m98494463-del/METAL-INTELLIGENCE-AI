"""اعتبارسنجی نحوی و نرمال‌سازی URL منابع."""

import ipaddress
import re
from urllib.parse import quote, urlsplit, urlunsplit

_INVALID_PERCENT_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def normalize_source_url(value: str) -> str:
    """URL منبع را اعتبارسنجی و شکل canonical آن را برمی‌گرداند.

    این تابع فقط اعتبار نحوی URL را بررسی می‌کند. عمومی‌بودن مقصد IP
    باید هنگام دریافت، بعد از هر resolve و هر redirect بررسی شود.
    """
    if not isinstance(value, str):
        raise ValueError("Source URL must be a string.")

    candidate = value.strip()
    if not candidate:
        raise ValueError("Source URL cannot be empty.")
    if len(candidate) > 2048:
        raise ValueError("Source URL exceeds 2048 characters.")
    if any(ord(char) <= 0x20 or ord(char) == 0x7F for char in candidate):
        raise ValueError("Source URL contains whitespace or control characters.")
    if "\\" in candidate:
        raise ValueError("Backslashes are not allowed in source URLs.")
    if _INVALID_PERCENT_ESCAPE.search(candidate):
        raise ValueError("Source URL contains an invalid percent escape.")

    try:
        parts = urlsplit(candidate)
        scheme = parts.scheme.lower()
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ValueError("Source URL has an invalid authority or port.") from exc

    if scheme not in {"http", "https"}:
        raise ValueError("Only HTTP and HTTPS source URLs are allowed.")
    if not parts.netloc or not host:
        raise ValueError("Source URL must include a hostname.")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Credentials in source URLs are not allowed.")
    if "%" in host:
        raise ValueError("IPv6 zone identifiers are not allowed.")
    if parts.netloc.endswith(":"):
        raise ValueError("Source URL contains an empty port.")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Source URL port is outside the valid range.")

    normalized_host = host.rstrip(".").lower()
    if not normalized_host:
        raise ValueError("Source URL must include a hostname.")

    try:
        ip_address = ipaddress.ip_address(normalized_host)
    except ValueError:
        try:
            ascii_host = normalized_host.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise ValueError("Source URL hostname is not valid IDNA.") from exc

        if len(ascii_host) > 253:
            raise ValueError("Source URL hostname is too long.") from None
        labels = ascii_host.split(".")
        if any(not label or len(label) > 63 or not _DNS_LABEL.fullmatch(label) for label in labels):
            raise ValueError("Source URL hostname contains an invalid DNS label.") from None
        netloc_host = ascii_host
    else:
        if isinstance(ip_address, ipaddress.IPv6Address):
            netloc_host = f"[{ip_address.compressed}]"
        else:
            netloc_host = ip_address.compressed

    default_port = 80 if scheme == "http" else 443
    netloc = netloc_host if port in {None, default_port} else f"{netloc_host}:{port}"

    # Fragments are not sent to servers and must not create duplicate sources.
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(parts.query, safe="/?@!$&'()*+,;=:-._~%")
    normalized = urlunsplit((scheme, netloc, path, query, ""))
    # حروف غیراسکی (مثلاً فارسی) پس از percent-encoding طول بیشتری دارند.
    if len(normalized) > 2048:
        raise ValueError("Normalized source URL exceeds 2048 characters.")
    return normalized
