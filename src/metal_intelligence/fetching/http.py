"""HTTP fetcher با جلوگیری از SSRF و DNS rebinding.

DNS با مهلت محدود resolve می‌شود. تمام پاسخ‌های IP باید عمومی باشند؛
سپس socket مستقیماً به IP اعتبارسنجی‌شده متصل می‌شود. در HTTPS نام
میزبان اصلی برای SNI و اعتبارسنجی گواهی حفظ می‌شود. Redirectها
دستی دنبال و در هر مرحله از نو اعتبارسنجی می‌شوند.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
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


class HTTPStatusError(FetchError):
    """سرور پاسخ HTTP غیرموفق داده است."""

    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"Unexpected HTTP status: {status_code}")


class FetchTimeoutError(FetchError):
    """مهلت کلی دریافت به پایان رسیده است."""


@dataclass(frozen=True)
class FetchResponse:
    """پاسخ محدودشده HTTP."""

    requested_url: str
    final_url: str
    status_code: int
    headers: Mapping[str, str]
    body: bytes


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection که فقط به IP از قبل اعتبارسنجی‌شده متصل می‌شود."""

    def __init__(self, host: str, port: int, address: str, timeout: float):
        self._pinned_address = address
        super().__init__(host, port, timeout=timeout)

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._pinned_address, self.port),
            timeout=self.timeout,
        )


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
        raw_socket = socket.create_connection(
            (self._pinned_address, self.port),
            timeout=self.timeout,
        )
        try:
            self.sock = self._context.wrap_socket(
                raw_socket,
                server_hostname=self.host,
            )
        except Exception:
            raw_socket.close()
            raise


def _validated_public_addresses(
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address],
):
    """تمام پاسخ‌های DNS را بررسی می‌کند؛ پاسخ mixed نیز رد می‌شود."""
    unique_addresses = set(addresses)
    if not unique_addresses:
        raise UnsafeTargetError("Hostname did not resolve to an IP address.")

    unsafe = [address for address in unique_addresses if not address.is_global]
    if unsafe:
        raise UnsafeTargetError("Hostname resolves to a non-public IP address.")

    return sorted(unique_addresses, key=lambda address: (address.version, int(address)))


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
                        raise UnsafeTargetError(
                            "Resolver returned an invalid IP address."
                        ) from exc
                    if isinstance(resolved_address, ipaddress.IPv6Address):
                        if resolved_address.ipv4_mapped is not None:
                            resolved_address = resolved_address.ipv4_mapped
                    resolved.append(resolved_address)

        return _validated_public_addresses(resolved)

    if isinstance(literal_address, ipaddress.IPv6Address):
        if literal_address.ipv4_mapped is not None:
            literal_address = literal_address.ipv4_mapped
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


def _read_bounded_response(response, connection, max_bytes: int, deadline: float) -> bytes:
    headers = {key.lower(): value.strip() for key, value in response.getheaders()}

    content_encoding = headers.get("content-encoding", "identity").lower()
    if content_encoding not in {"", "identity"}:
        raise UnsupportedContentEncodingError("Compressed response bodies are not accepted.")

    transfer_encoding = headers.get("transfer-encoding", "").lower()
    if transfer_encoding and transfer_encoding != "chunked":
        raise FetchError("Unsupported Transfer-Encoding.")
    if transfer_encoding and "content-length" in headers:
        raise FetchError("Ambiguous response framing is not accepted.")

    content_length = headers.get("content-length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError as exc:
            raise FetchError("Invalid Content-Length header.") from exc
        if declared_size < 0:
            raise FetchError("Invalid Content-Length header.")
        if declared_size > max_bytes:
            raise ResponseTooLargeError("Response exceeds the configured size limit.")

    body = bytearray()
    while True:
        connection.sock.settimeout(_remaining_time(deadline))
        chunk = response.read(min(_READ_CHUNK_SIZE, max_bytes - len(body) + 1))
        if not chunk:
            break
        body.extend(chunk)
        if len(body) > max_bytes:
            raise ResponseTooLargeError("Response exceeds the configured size limit.")

    return bytes(body)


def _request_one_ip(
    parsed_url,
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    deadline: float,
    user_agent: str,
    max_bytes: int,
):
    connection = _build_pinned_connection(parsed_url, address, _remaining_time(deadline))
    response = None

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
    target = urlunsplit(("", "", parsed_url.path or "/", parsed_url.query, ""))

    try:
        connection.request("GET", target, headers=headers)
        connection.sock.settimeout(_remaining_time(deadline))
        response = connection.getresponse()
        response_headers = {key.lower(): value.strip() for key, value in response.getheaders()}

        if response.status in _REDIRECT_STATUSES or not 200 <= response.status < 300:
            return response.status, response_headers, b""

        body = _read_bounded_response(response, connection, max_bytes, deadline)
        return response.status, response_headers, body
    finally:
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
) -> FetchResponse:
    """یک URL عمومی HTTP(S) را با محدودیت منابع دریافت می‌کند.

    DNS برای هر hop از ابتدا resolve می‌شود. تمام IPهای برگشتی باید
    عمومی باشند و socket به IP اعتبارسنجی‌شده متصل می‌شود؛ بنابراین
    تغییر پاسخ DNS بین اعتبارسنجی و اتصال نمی‌تواند مقصد socket را
    عوض کند. هر redirect نیز همین روند را تکرار می‌کند.
    """
    if timeout <= 0:
        raise ValueError("timeout must be greater than zero.")
    if max_bytes <= 0:
        raise ValueError("max_bytes must be greater than zero.")
    if max_redirects < 0:
        raise ValueError("max_redirects cannot be negative.")
    if not user_agent or any(ord(char) < 0x20 or ord(char) == 0x7F for char in user_agent):
        raise ValueError("user_agent contains invalid characters.")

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
