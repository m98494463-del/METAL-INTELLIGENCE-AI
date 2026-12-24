"""HTTP fetcher با جلوگیری از SSRF و DNS rebinding.

DNS با مهلت محدود resolve می‌شود. تمام پاسخ‌های IP باید عمومی باشند؛
سپس socket مستقیماً به IP اعتبارسنجی‌شده متصل می‌شود. در HTTPS نام
میزبان اصلی برای SNI و اعتبارسنجی گواهی حفظ می‌شود. Redirectها
دستی دنبال و در هر مرحله از نو اعتبارسنجی می‌شوند.
"""

from __future__ import annotations

import http.client
import ipaddress
import math
import re
import socket
import ssl
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit

import dns.exception
import dns.resolver

from metal_intelligence.urls import normalize_source_url

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_DEFAULT_PORTS = {"http": 80, "https": 443}
_READ_CHUNK_SIZE = 64 * 1024
_SECURITY_SENSITIVE_HEADERS = {
    "content-encoding",
    "content-type",
    "content-length",
    "location",
    "transfer-encoding",
}
# Prefixهای استاندارد translation که می‌توانند IPv4 مقصد را در IPv6 پنهان کنند.
_NAT64_PREFIXES = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)
# Known platform endpoints that can be internally routed despite global-looking IPs.
# Azure WireServer is a virtual public IP; IBM reserves these ranges for private endpoints.
_BLOCKED_SPECIAL_IPV4_NETWORKS = (
    ipaddress.ip_network("168.63.129.16/32"),
    ipaddress.ip_network("161.26.0.0/16"),
    ipaddress.ip_network("166.8.0.0/14"),
)
# Special-purpose or deprecated IPv6 ranges blocked explicitly. ``is_global`` follows the
# registry bundled with the running interpreter and differs between patch releases (for
# example 3fff::/20 is only non-global in newer Python builds), so the policy must not
# depend on the interpreter version.
_BLOCKED_SPECIAL_IPV6_NETWORKS = (
    ipaddress.ip_network("::/96"),  # deprecated IPv4-compatible addresses (RFC 4291)
    ipaddress.ip_network("fec0::/10"),  # deprecated site-local unicast (RFC 3879)
    ipaddress.ip_network("3fff::/20"),  # documentation prefix (RFC 9637)
    ipaddress.ip_network("5f00::/16"),  # SRv6 segment identifiers (RFC 9602)
)


class FetchError(Exception):
    """خطای عمومی در دریافت HTTP."""


class UnsafeTargetError(FetchError):
    """مقصد به IP عمومی قابل‌دسترسی محدود نشده است."""


class RedirectError(FetchError):
    """Redirect نامعتبر یا دارای چرخه."""


class TooManyRedirectsError(RedirectError):
    """تعداد Redirectها از سقف تنظیم‌شده بیشتر شده است."""


class ResponseTooLargeError(FetchError):
    """اندازه پاسخ از سقف مجاز عبور کرده است."""


class UnsupportedContentEncodingError(FetchError):
    """سرور برخلاف درخواست، محتوای فشرده ارسال کرده است."""


class UnsupportedResponseMediaTypeError(FetchError):
    """نوع رسانهٔ پاسخ با نوع مورد انتظار مصرف‌کننده سازگار نیست."""


class HTTPStatusError(FetchError):
    """سرور پاسخ HTTP غیرموفق داده است."""

    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"Unexpected HTTP status: {status_code}")


class FetchTimeoutError(FetchError):
    """مهلت کلی دریافت به پایان رسیده است."""


# سقف مقادیر هدرهای شرطی: ETag/Last-Modified واقعی بسیار کوتاه‌اند؛ مقدار
# بلندتر نشانهٔ دادهٔ مخرب یا خراب است و به‌عنوان هدر بازتاب داده نمی‌شود.
_CONDITIONAL_HEADER_MAX_LENGTH = 1024


def validate_conditional_header(name: str, value: str | None) -> str | None:
    """مقدار هدر شرطی درخواست را برای بازتاب ایمن اعتبارسنجی می‌کند.

    None مجاز است (بدون شرط)، اما رشتهٔ خالی نامعتبر است. مقدار باید ASCII\r
    printable، بدون نویسهٔ کنترلی (شامل CR/LF) و در سقف طول باشد؛ در غیر این صورت
    ValueError می‌دهد تا مقادیر خراب هرگز به‌عنوان هدر HTTP نوشته نشوند.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} header value must be a non-empty string or None.")
    if len(value) > _CONDITIONAL_HEADER_MAX_LENGTH or any(
        ord(char) < 0x20 or ord(char) > 0x7E for char in value
    ):
        # هدر HTTP در این مسیر ASCII printable است؛ نویسهٔ غیرASCII می‌تواند
        # در encoding http.client خطا یا رفتار ناسازگار بسازد.
        raise ValueError(f"{name} header value is invalid.")
    return value


@dataclass(frozen=True)
class FetchResponse:
    """پاسخ محدودشده HTTP."""

    requested_url: str
    final_url: str
    status_code: int
    headers: Mapping[str, str]
    body: bytes


def require_response_media_type(
    headers: Mapping[str, str] | None,
    allowed_media_types: set[str] | frozenset[str],
) -> str:
    """وجود Content-Type و عضویت آن در allow-list مصرف‌کننده را الزامی می‌کند."""
    values = [
        value
        for name, value in (headers or {}).items()
        if isinstance(name, str) and name.lower() == "content-type"
    ]
    if len(values) != 1 or not isinstance(values[0], str):
        raise UnsupportedResponseMediaTypeError("Response Content-Type is missing or ambiguous.")
    media_type = values[0].split(";", 1)[0].strip().lower()
    if not media_type or media_type not in allowed_media_types:
        raise UnsupportedResponseMediaTypeError("Response media type is not supported.")
    return media_type


def _getresponse_preserving_socket(connection):
    """پاسخ را parse می‌کند، اما socket را تا پایان خواندن بدنه باز نگه می‌دارد.

    HTTPConnection.getresponse() برای پاسخ‌های Connection: close سوکت را
    می‌بندد. ساخت مستقیم HTTPResponse با response_class همان parser استاندارد
    را به‌کار می‌گیرد، بدون وابستگی به state و attributeهای خصوصی http.client.
    اتصال در finally پس از اتمام یا رد پاسخ بسته می‌شود.
    """
    if connection.sock is None:
        raise http.client.RemoteDisconnected("Connection closed before response headers.")
    response = connection.response_class(connection.sock, method="GET")
    try:
        response.begin()
    except ValueError as exc:
        response.close()
        raise FetchError("Malformed HTTP response status line or framing.") from exc
    except Exception:
        response.close()
        raise
    return response


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection که فقط به IP از قبل اعتبارسنجی‌شده متصل می‌شود."""

    def __init__(self, host: str, port: int, address: str, timeout: float):
        self._pinned_address = address
        super().__init__(host, port, timeout=timeout)

    def connect(self) -> None:
        deadline = getattr(self, "_fetch_deadline", None)
        timeout = _remaining_time(deadline) if deadline is not None else self.timeout
        self.sock = socket.create_connection(
            (self._pinned_address, self.port),
            timeout=timeout,
        )

    def getresponse(self):
        return _getresponse_preserving_socket(self)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection با اتصال IP-pinned و TLS hostname verification."""

    def __init__(
        self,
        host: str,
        port: int,
        address: str,
        timeout: float,
        context: ssl.SSLContext,
    ):
        self._pinned_address = address
        super().__init__(host, port, timeout=timeout, context=context)

    def connect(self) -> None:
        deadline = getattr(self, "_fetch_deadline", None)
        timeout = _remaining_time(deadline) if deadline is not None else self.timeout
        raw_socket = socket.create_connection(
            (self._pinned_address, self.port),
            timeout=timeout,
        )
        # قبل از TLS handshake مرجع socket را منتشر می‌کنیم تا watchdog
        # بتواند handshake معطل‌شده را نیز با shutdown قطع کند.
        self.sock = raw_socket
        try:
            tls_socket = self._context.wrap_socket(
                raw_socket,
                server_hostname=self.host,
                do_handshake_on_connect=False,
            )
            self.sock = tls_socket
            tls_socket.settimeout(
                _remaining_time(deadline) if deadline is not None else self.timeout
            )
            tls_socket.do_handshake()
        except Exception:
            self.close()
            raise

    def getresponse(self):
        return _getresponse_preserving_socket(self)


def _is_unsafe_public_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """آدرس‌های غیرعمومی و IPv4های پنهان‌شده در قالب IPv6 را رد می‌کند."""
    if isinstance(address, ipaddress.IPv4Address) and any(
        address in network for network in _BLOCKED_SPECIAL_IPV4_NETWORKS
    ):
        return True
    if not address.is_global or address.is_multicast:
        return True

    if isinstance(address, ipaddress.IPv6Address):
        if any(address in network for network in _BLOCKED_SPECIAL_IPV6_NETWORKS):
            return True

        if any(address in prefix for prefix in _NAT64_PREFIXES):
            return True

        # Teredo یک تونل IPv6/IPv4 است؛ برای جلوگیری از دور زدن سیاست،
        # این نوع آدرس به‌صورت محافظه‌کارانه پذیرفته نمی‌شود.
        if address.teredo is not None:
            return True

        # 6to4 آدرس IPv4 را در 32 بیت ابتدایی بخش interface-id حمل می‌کند.
        embedded_ipv4 = address.sixtofour
        if embedded_ipv4 is not None and (
            not embedded_ipv4.is_global
            or embedded_ipv4.is_multicast
            or any(embedded_ipv4 in network for network in _BLOCKED_SPECIAL_IPV4_NETWORKS)
        ):
            return True

    return False


def _validated_public_addresses(
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address],
):
    """تمام پاسخ‌های DNS را بررسی می‌کند؛ پاسخ mixed نیز رد می‌شود."""
    normalized_addresses = set()
    for address in addresses:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        normalized_addresses.add(address)

    if not normalized_addresses:
        raise UnsafeTargetError("Hostname did not resolve to an IP address.")

    if any(_is_unsafe_public_address(address) for address in normalized_addresses):
        raise UnsafeTargetError("Hostname resolves to a non-public IP address.")

    return sorted(
        normalized_addresses,
        key=lambda address: (address.version, int(address)),
    )


def _resolve_public_addresses(host: str, port: int, timeout: float = 5.0):
    """Resolve محدودشده DNS و رد هر IP غیرعمومی."""
    del port  # رکوردهای A و AAAA به پورت وابسته نیستند.
    if "%" in host:
        raise UnsafeTargetError("Scoped IP addresses are not allowed.")

    try:
        literal_address = ipaddress.ip_address(host)
    except ValueError:
        resolver = dns.resolver.Resolver()
        dns_deadline = time.monotonic() + timeout
        resolved: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []

        for record_type in ("A", "AAAA"):
            remaining = dns_deadline - time.monotonic()
            if remaining <= 0:
                raise FetchTimeoutError("DNS resolution deadline exceeded.") from None
            try:
                answer = resolver.resolve(
                    host,
                    record_type,
                    lifetime=remaining,
                    search=False,
                    raise_on_no_answer=False,
                )
            except dns.resolver.NXDOMAIN:
                continue
            except dns.exception.Timeout as exc:
                raise FetchTimeoutError("DNS resolution deadline exceeded.") from exc
            except dns.exception.DNSException as exc:
                raise FetchError("Hostname resolution failed.") from exc

            if answer.rrset is not None:
                for record in answer:
                    try:
                        resolved_address = ipaddress.ip_address(record.address)
                    except ValueError as exc:
                        raise UnsafeTargetError("Resolver returned an invalid IP address.") from exc
                    resolved.append(resolved_address)

        return _validated_public_addresses(resolved)

    return _validated_public_addresses([literal_address])


def _build_pinned_connection(
    parsed_url,
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    timeout: float,
):
    """Connectionی می‌سازد که DNS lookup مجدد انجام نمی‌دهد."""
    host = parsed_url.hostname
    port = parsed_url.port or _DEFAULT_PORTS[parsed_url.scheme]
    pinned_ip = address.compressed

    if parsed_url.scheme == "https":
        return _PinnedHTTPSConnection(
            host,
            port,
            pinned_ip,
            timeout,
            ssl.create_default_context(),
        )
    return _PinnedHTTPConnection(host, port, pinned_ip, timeout)


def _remaining_time(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FetchTimeoutError("HTTP fetch deadline exceeded.")
    return remaining


def _normalize_response_headers(raw_headers) -> dict[str, str]:
    """هدرها را بدون پنهان‌کردن تکرارهای حساس نرمال می‌کند."""
    grouped: dict[str, list[str]] = {}
    for name, value in raw_headers:
        normalized_name = name.lower()
        grouped.setdefault(normalized_name, []).append(value.strip())

    for name in _SECURITY_SENSITIVE_HEADERS:
        if len(grouped.get(name, ())) > 1:
            raise FetchError(f"Duplicate {name} response header is not accepted.")

    headers = {
        name: values[0] if len(values) == 1 else ", ".join(values)
        for name, values in grouped.items()
    }

    content_length = headers.get("content-length")
    if content_length is not None and re.fullmatch(r"[0-9]+", content_length) is None:
        raise FetchError("Invalid Content-Length header.")

    transfer_encoding = headers.get("transfer-encoding", "").lower()
    if transfer_encoding and transfer_encoding != "chunked":
        raise FetchError("Unsupported Transfer-Encoding.")
    if transfer_encoding and content_length is not None:
        raise FetchError("Ambiguous response framing is not accepted.")

    return headers


def _abort_connection_socket(connection, expired: threading.Event) -> None:
    """پس از پایان مهلت کلی، هر socket فعال این اتصال را قطع می‌کند."""
    expired.set()
    sock = connection.sock
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except (OSError, ValueError):
            pass


def _read_bounded_response(
    response,
    sock,
    max_bytes: int,
    deadline: float,
    headers: Mapping[str, str],
) -> bytes:
    content_encoding = headers.get("content-encoding", "identity").lower()
    if content_encoding not in {"", "identity"}:
        raise UnsupportedContentEncodingError("Compressed response bodies are not accepted.")

    content_length = headers.get("content-length")
    try:
        declared_size = int(content_length) if content_length is not None else None
    except ValueError as exc:
        # از عبور ValueError پایتون برای ارقام بسیار طولانی به لایهٔ فراخوانی جلوگیری می‌کنیم.
        raise FetchError("Invalid Content-Length header.") from exc
    if declared_size is not None and declared_size > max_bytes:
        raise ResponseTooLargeError("Response exceeds the configured size limit.")

    body = bytearray()
    while True:
        sock.settimeout(_remaining_time(deadline))
        try:
            # read1 به‌جای پرکردن کامل buffer، دادهٔ موجود را برمی‌گرداند؛
            # این رفتار امکان اعمال deadline کلی روی پاسخ‌های تدریجی را می‌دهد.
            chunk = response.read1(min(_READ_CHUNK_SIZE, max_bytes - len(body) + 1))
        except http.client.IncompleteRead as exc:
            raise FetchError("Response body was truncated.") from exc
        if not chunk:
            break
        body.extend(chunk)
        if len(body) > max_bytes:
            raise ResponseTooLargeError("Response exceeds the configured size limit.")

    _remaining_time(deadline)
    if declared_size is not None and len(body) != declared_size:
        raise FetchError("Response body was truncated.")

    return bytes(body)


def _request_one_ip(
    parsed_url,
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    deadline: float,
    user_agent: str,
    max_bytes: int,
    conditional_headers: Mapping[str, str] | None = None,
):
    remaining = _remaining_time(deadline)
    connection = _build_pinned_connection(parsed_url, address, remaining)
    # اتصال TCP و TLS نیز باید از زمان deadline مطلق استفاده کنند، نه timeout اولیه.
    connection._fetch_deadline = deadline
    response = None
    expired = threading.Event()
    watchdog = threading.Timer(
        remaining,
        _abort_connection_socket,
        args=(connection, expired),
    )
    watchdog.daemon = True

    headers = {
        "Host": parsed_url.netloc,
        "User-Agent": user_agent,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml,text/xml,"
            "application/rss+xml,application/atom+xml,*/*;q=0.1"
        ),
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    if conditional_headers:
        # مقادیر پیش‌تر با validate_conditional_header اعتبارسنجی شده‌اند.
        headers.update(conditional_headers)
    target = urlunsplit(("", "", parsed_url.path or "/", parsed_url.query, ""))

    try:
        # watchdog پیش از request شروع می‌شود تا انتظار برای TLS handshake،
        # دریافت status line، headerها و body همگی زیر یک deadline باشند.
        watchdog.start()
        connection.request("GET", target, headers=headers)
        if expired.is_set():
            raise FetchTimeoutError("HTTP fetch deadline exceeded.")

        sock = connection.sock
        if sock is None:
            raise FetchError("Connection closed before the response was received.")
        sock.settimeout(_remaining_time(deadline))
        response = connection.getresponse()
        if expired.is_set():
            raise FetchTimeoutError("HTTP fetch deadline exceeded.")

        response_headers = _normalize_response_headers(response.getheaders())
        _remaining_time(deadline)

        if response.status in _REDIRECT_STATUSES or not 200 <= response.status < 300:
            return response.status, response_headers, b""

        body = _read_bounded_response(
            response,
            sock,
            max_bytes,
            deadline,
            response_headers,
        )
        if expired.is_set():
            raise FetchTimeoutError("HTTP fetch deadline exceeded.")
        return response.status, response_headers, body
    finally:
        watchdog.cancel()
        if response is not None:
            response.close()
        connection.close()


def fetch_url(
    url: str,
    *,
    timeout: float = 15.0,
    max_bytes: int = 2_000_000,
    max_redirects: int = 5,
    user_agent: str = "MetalIntelligenceAI/0.1 (+secure-fetch)",
    if_none_match: str | None = None,
    if_modified_since: str | None = None,
    allow_not_modified: bool = False,
) -> FetchResponse:
    """یک URL عمومی HTTP(S) را با محدودیت منابع دریافت می‌کند.

    DNS برای هر hop از ابتدا resolve می‌شود. تمام IPهای برگشتی باید
    عمومی باشند و socket به IP اعتبارسنجی‌شده متصل می‌شود؛ بنابراین
    تغییر پاسخ DNS بین اعتبارسنجی و اتصال نمی‌تواند مقصد socket را
    عوض کند. هر redirect نیز همین روند را تکرار می‌کند. مهلت کلی شامل
    TCP/TLS، دریافت headerها و خواندن body است.

    if_none_match و if_modified_since برای Conditional GET (ETag/
    Last-Modified) است و هر دو باید با validate_conditional_header
    پاک‌سازی شده باشند. این هدها فقط در درخواست اولیه ارسال می‌شوند و در
    redirect به مقصد دیگر منتقل نمی‌شوند. با allow_not_modified=True فقط
    پاسخ 304 همان URL اولیه و پس از ارسال Validator به‌صورت موفق با بدنهٔ
    خالی برمی‌گردد؛ 304 مقصد redirect یا پاسخ بدون شرط خطای HTTP است.
    """
    finite_timeout = False
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
        try:
            finite_timeout = math.isfinite(timeout)
        except OverflowError:
            pass
    if not finite_timeout or timeout <= 0 or timeout > threading.TIMEOUT_MAX:
        raise ValueError("timeout must be finite, positive, and within the platform timer limit.")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer.")
    if isinstance(max_redirects, bool) or not isinstance(max_redirects, int) or max_redirects < 0:
        raise ValueError("max_redirects must be a non-negative integer.")
    if (
        not isinstance(user_agent, str)
        or not user_agent
        or len(user_agent) > 512
        or any(ord(char) < 0x20 or ord(char) > 0x7E for char in user_agent)
    ):
        raise ValueError("user_agent must contain 1-512 printable ASCII characters.")
    if not isinstance(allow_not_modified, bool):
        raise ValueError("allow_not_modified must be a boolean.")
    conditional_headers: dict[str, str] = {}
    if_none_match = validate_conditional_header("If-None-Match", if_none_match)
    if if_none_match is not None:
        conditional_headers["If-None-Match"] = if_none_match
    if_modified_since = validate_conditional_header("If-Modified-Since", if_modified_since)
    if if_modified_since is not None:
        conditional_headers["If-Modified-Since"] = if_modified_since

    try:
        current_url = normalize_source_url(url)
    except ValueError as exc:
        raise UnsafeTargetError("The requested URL is not a valid HTTP(S) URL.") from exc

    requested_url = current_url
    deadline = time.monotonic() + timeout
    visited: set[str] = set()

    for redirect_count in range(max_redirects + 1):
        _remaining_time(deadline)
        if current_url in visited:
            raise RedirectError("Redirect loop detected.")
        visited.add(current_url)

        parsed_url = urlsplit(current_url)
        host = parsed_url.hostname
        port = parsed_url.port or _DEFAULT_PORTS[parsed_url.scheme]
        addresses = _resolve_public_addresses(host, port, _remaining_time(deadline))

        last_error: Exception | None = None
        result = None
        for address in addresses:
            try:
                result = _request_one_ip(
                    parsed_url,
                    address,
                    deadline,
                    user_agent,
                    max_bytes,
                    # Validator فقط متعلق به URL اولیه است؛ در هیچ hop
                    # redirect به مقصد دیگری ارسال نمی‌شود.
                    (conditional_headers or None) if redirect_count == 0 else None,
                )
                break
            except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
                last_error = exc
                _remaining_time(deadline)

        if result is None:
            if time.monotonic() >= deadline:
                raise FetchTimeoutError("HTTP fetch deadline exceeded.") from last_error
            raise FetchError("Could not connect to a validated public IP address.") from last_error

        status_code, response_headers, body = result

        if status_code in _REDIRECT_STATUSES:
            location = response_headers.get("location")
            if not location:
                raise RedirectError("Redirect response did not include a Location header.")
            if redirect_count >= max_redirects:
                raise TooManyRedirectsError("Redirect limit exceeded.")

            try:
                next_url = normalize_source_url(urljoin(current_url, location))
            except ValueError as exc:
                raise RedirectError("Redirect target is not a valid HTTP(S) URL.") from exc
            if next_url in visited:
                raise RedirectError("Redirect loop detected.")
            current_url = next_url
            continue

        if (
            status_code == 304
            and allow_not_modified
            and redirect_count == 0
            and bool(conditional_headers)
        ):
            # فقط 304 همان URL اولیه و پس از Conditional GET معتبر است. اگر
            # redirect رخ داده باشد هدرهای شرطی ارسال نشده‌اند و 304 مقصد،
            # تغییر نکردن feed اصلی را اثبات نمی‌کند.
            return FetchResponse(
                requested_url=requested_url,
                final_url=current_url,
                status_code=304,
                headers=response_headers,
                body=b"",
            )

        if not 200 <= status_code < 300:
            raise HTTPStatusError(status_code)

        return FetchResponse(
            requested_url=requested_url,
            final_url=current_url,
            status_code=status_code,
            headers=response_headers,
            body=body,
        )

    raise TooManyRedirectsError("Redirect limit exceeded.")
