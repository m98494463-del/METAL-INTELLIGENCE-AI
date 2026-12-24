"""آزمون‌های امنیتی Fetcher بدون وابستگی به اینترنت عمومی."""

import ipaddress
import socket
import threading

import dns.exception
import pytest

from metal_intelligence.fetching import http as fetch_module
from metal_intelligence.fetching.http import (
    FetchError,
    FetchTimeoutError,
    HTTPStatusError,
    RedirectError,
    ResponseTooLargeError,
    UnsafeTargetError,
    fetch_url,
    validate_conditional_header,
)


class FakeResponse:
    def __init__(self, status, headers=None, body=b""):
        self.status = status
        self._headers = headers or {}
        self._body = body
        self._position = 0

    def getheaders(self):
        if isinstance(self._headers, dict):
            return list(self._headers.items())
        return list(self._headers)

    def read(self, size=-1):
        if size < 0:
            size = len(self._body) - self._position
        end = min(self._position + size, len(self._body))
        chunk = self._body[self._position : end]
        self._position = end
        return chunk

    def read1(self, size=-1):
        return self.read(size)

    def close(self):
        pass


class FakeSocket:
    def __init__(self):
        self.timeouts = []
        self.shutdown_calls = []
        self.closed = False
        self.handshakes = 0

    def settimeout(self, value):
        self.timeouts.append(value)

    def shutdown(self, how):
        self.shutdown_calls.append(how)

    def do_handshake(self):
        self.handshakes += 1

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, response):
        self.response = response
        self.sock = FakeSocket()
        self.request_args = None
        self.closed = False

    def request(self, method, target, headers):
        self.request_args = (method, target, headers)

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


class FakeRecord:
    def __init__(self, address):
        self.address = address


class FakeAnswer(list):
    def __init__(self, records=()):
        super().__init__(records)
        self.rrset = object() if records else None


class FakeResolver:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def resolve(self, host, record_type, lifetime, search, raise_on_no_answer):
        self.calls.append((host, record_type, lifetime, search, raise_on_no_answer))
        return self.answers.get(record_type, FakeAnswer())


def public_ip():
    return ipaddress.ip_address("93.184.216.34")


def patch_public_destination(monkeypatch, connection):
    monkeypatch.setattr(
        fetch_module,
        "_resolve_public_addresses",
        lambda host, port, timeout=5.0: [public_ip()],
    )
    monkeypatch.setattr(
        fetch_module,
        "_build_pinned_connection",
        lambda *args: connection,
    )


def test_fetch_success_connects_using_prevalidated_ip(monkeypatch):
    connection = FakeConnection(FakeResponse(200, {"Content-Type": "text/html"}, b"article"))
    pinned_addresses = []
    monkeypatch.setattr(
        fetch_module,
        "_resolve_public_addresses",
        lambda host, port, timeout=5.0: [public_ip()],
    )

    def build_connection(parsed, address, timeout):
        pinned_addresses.append((parsed.hostname, address.compressed))
        return connection

    monkeypatch.setattr(fetch_module, "_build_pinned_connection", build_connection)

    result = fetch_url("HTTPS://Example.COM:443/article#top")

    assert result.requested_url == "https://example.com/article"
    assert result.final_url == "https://example.com/article"
    assert result.status_code == 200
    assert result.body == b"article"
    assert pinned_addresses == [("example.com", "93.184.216.34")]
    assert connection.request_args[0] == "GET"
    assert connection.request_args[1] == "/article"
    assert connection.request_args[2]["Host"] == "example.com"
    assert connection.closed is True


def test_private_literal_destination_is_rejected_before_connecting(monkeypatch):
    connection_attempts = []
    monkeypatch.setattr(
        fetch_module,
        "_build_pinned_connection",
        lambda *args: connection_attempts.append(args),
    )

    with pytest.raises(UnsafeTargetError):
        fetch_url("http://127.0.0.1/admin")

    assert connection_attempts == []


def test_dns_answer_with_any_private_ip_is_rejected(monkeypatch):
    resolver = FakeResolver(
        {
            "A": FakeAnswer(
                [
                    FakeRecord("93.184.216.34"),
                    FakeRecord("10.0.0.8"),
                ]
            ),
            "AAAA": FakeAnswer(),
        }
    )
    monkeypatch.setattr(fetch_module.dns.resolver, "Resolver", lambda: resolver)

    with pytest.raises(UnsafeTargetError):
        fetch_module._resolve_public_addresses("news.example", 80, timeout=1.0)

    assert [call[1] for call in resolver.calls] == ["A", "AAAA"]


def test_empty_dns_answer_is_rejected(monkeypatch):
    resolver = FakeResolver({"A": FakeAnswer(), "AAAA": FakeAnswer()})
    monkeypatch.setattr(fetch_module.dns.resolver, "Resolver", lambda: resolver)

    with pytest.raises(UnsafeTargetError):
        fetch_module._resolve_public_addresses("news.example", 80, timeout=1.0)


def test_dns_timeout_is_bounded(monkeypatch):
    class TimedOutResolver:
        def resolve(self, *args, **kwargs):
            raise dns.exception.Timeout

    monkeypatch.setattr(fetch_module.dns.resolver, "Resolver", TimedOutResolver)

    with pytest.raises(FetchTimeoutError):
        fetch_module._resolve_public_addresses("slow.example", 80, timeout=0.1)


def test_redirect_to_private_destination_is_rejected(monkeypatch):
    first_connection = FakeConnection(FakeResponse(302, {"Location": "http://127.0.0.1/private"}))
    created = []
    resolver = FakeResolver(
        {
            "A": FakeAnswer([FakeRecord("93.184.216.34")]),
            "AAAA": FakeAnswer(),
        }
    )
    monkeypatch.setattr(fetch_module.dns.resolver, "Resolver", lambda: resolver)
    monkeypatch.setattr(
        fetch_module,
        "_build_pinned_connection",
        lambda *args: created.append(args) or first_connection,
    )

    with pytest.raises(UnsafeTargetError):
        fetch_url("https://news.example/article")

    assert len(created) == 1


def test_redirect_to_domain_with_private_dns_is_rejected(monkeypatch):
    first_connection = FakeConnection(
        FakeResponse(302, {"Location": "http://internal.example/article"})
    )
    created = []

    class PerHostResolver:
        def resolve(self, host, record_type, lifetime, search, raise_on_no_answer):
            if record_type == "AAAA":
                return FakeAnswer()
            if host == "news.example":
                return FakeAnswer([FakeRecord("93.184.216.34")])
            return FakeAnswer([FakeRecord("192.168.1.10")])

    monkeypatch.setattr(fetch_module.dns.resolver, "Resolver", PerHostResolver)
    monkeypatch.setattr(
        fetch_module,
        "_build_pinned_connection",
        lambda *args: created.append(args) or first_connection,
    )

    with pytest.raises(UnsafeTargetError):
        fetch_url("https://news.example/article")

    assert len(created) == 1


def test_redirect_loop_is_rejected(monkeypatch):
    first_connection = FakeConnection(
        FakeResponse(302, {"Location": "https://news.example/article"})
    )
    monkeypatch.setattr(
        fetch_module,
        "_resolve_public_addresses",
        lambda host, port, timeout=5.0: [public_ip()],
    )
    monkeypatch.setattr(
        fetch_module,
        "_build_pinned_connection",
        lambda *args: first_connection,
    )

    with pytest.raises(RedirectError, match="loop"):
        fetch_url("https://news.example/article")


def test_redirect_limit_is_enforced(monkeypatch):
    responses = [
        FakeConnection(FakeResponse(302, {"Location": "/two"})),
        FakeConnection(FakeResponse(302, {"Location": "/three"})),
    ]
    monkeypatch.setattr(
        fetch_module,
        "_resolve_public_addresses",
        lambda host, port, timeout=5.0: [public_ip()],
    )
    monkeypatch.setattr(
        fetch_module,
        "_build_pinned_connection",
        lambda *args: responses.pop(0),
    )

    with pytest.raises(RedirectError, match="limit"):
        fetch_url("https://news.example/one", max_redirects=1)


def test_response_larger_than_limit_is_rejected(monkeypatch):
    connection = FakeConnection(FakeResponse(200, {"Content-Length": "6"}, b"123456"))
    patch_public_destination(monkeypatch, connection)

    with pytest.raises(ResponseTooLargeError):
        fetch_url("https://news.example/article", max_bytes=5)


def test_streamed_body_is_limited_even_without_content_length(monkeypatch):
    connection = FakeConnection(FakeResponse(200, {}, b"123456"))
    patch_public_destination(monkeypatch, connection)

    with pytest.raises(ResponseTooLargeError):
        fetch_url("https://news.example/article", max_bytes=5)


def test_compressed_response_is_rejected(monkeypatch):
    connection = FakeConnection(FakeResponse(200, {"Content-Encoding": "gzip"}, b"compressed"))
    patch_public_destination(monkeypatch, connection)

    with pytest.raises(fetch_module.UnsupportedContentEncodingError):
        fetch_url("https://news.example/article")


def test_non_success_status_is_rejected(monkeypatch):
    connection = FakeConnection(FakeResponse(404))
    patch_public_destination(monkeypatch, connection)

    with pytest.raises(fetch_module.HTTPStatusError) as error:
        fetch_url("https://news.example/missing")
    assert error.value.status_code == 404


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (200, [("Content-Type", "text/html"), ("content-type", "application/rss+xml")]),
        (200, [("Content-Length", "5"), ("content-length", "5")]),
        (200, [("Transfer-Encoding", "chunked"), ("transfer-encoding", "chunked")]),
        (200, [("Content-Encoding", "identity"), ("content-encoding", "identity")]),
        (302, [("Location", "/one"), ("location", "/two")]),
    ],
)
def test_duplicate_security_sensitive_response_headers_are_rejected(
    monkeypatch,
    status,
    headers,
):
    connection = FakeConnection(FakeResponse(status, headers, b"hello"))
    patch_public_destination(monkeypatch, connection)

    with pytest.raises(FetchError, match="Duplicate"):
        fetch_url("https://news.example/article")


@pytest.mark.parametrize("value", ["+5", "-1", "5, 5", "five"])
def test_invalid_content_length_is_rejected(monkeypatch, value):
    connection = FakeConnection(FakeResponse(200, {"Content-Length": value}, b"hello"))
    patch_public_destination(monkeypatch, connection)

    with pytest.raises(FetchError, match="Content-Length"):
        fetch_url("https://news.example/article")


def test_content_length_with_excessive_digit_count_is_rejected(monkeypatch):
    connection = FakeConnection(FakeResponse(200, {"Content-Length": "9" * 5000}, b""))
    patch_public_destination(monkeypatch, connection)

    with pytest.raises(FetchError, match="Invalid Content-Length"):
        fetch_url("https://news.example/article")


def test_content_length_larger_than_received_body_is_rejected(monkeypatch):
    connection = FakeConnection(FakeResponse(200, {"Content-Length": "10"}, b"short"))
    patch_public_destination(monkeypatch, connection)

    with pytest.raises(FetchError, match="truncated"):
        fetch_url("https://news.example/article")


def test_invalid_response_framing_is_rejected(monkeypatch):
    connection = FakeConnection(
        FakeResponse(
            200,
            {"Transfer-Encoding": "chunked", "Content-Length": "5"},
            b"hello",
        )
    )
    patch_public_destination(monkeypatch, connection)

    with pytest.raises(FetchError, match="framing"):
        fetch_url("https://news.example/article")


@pytest.mark.parametrize(
    "address",
    [
        "224.0.1.1",
        "ff02::1",
        "169.254.169.254",
        "100.100.100.200",
        "fd00:ec2::254",
        "fe80::1",
        "64:ff9b::7f00:1",
        "64:ff9b:1::7f00:1",
        "2002:7f00:1::1",
        "168.63.129.16",
        "161.26.0.10",
        "166.8.0.1",
        "2002:a83f:8110::1",
        "2002:a11a:a::1",
        "2002:a608:1::1",
    ],
)
def test_multicast_nat64_private_6to4_and_azure_platform_targets_are_rejected(address):
    with pytest.raises(UnsafeTargetError):
        fetch_module._validated_public_addresses([ipaddress.ip_address(address)])


@pytest.mark.parametrize(
    "address",
    [
        "::7f00:1",  # IPv4-compatible 127.0.0.1
        "::a00:1",  # IPv4-compatible 10.0.0.1
        "::a9fe:a9fe",  # IPv4-compatible 169.254.169.254
        "fec0::1",
        "fec0:0:0:1::1",
        "3fff::1",
        "3fff:fff:ffff:ffff::1",
        "5f00::1",
        "5f00:ffff::1",
    ],
)
def test_deprecated_reserved_and_documentation_ipv6_ranges_are_rejected(address):
    with pytest.raises(UnsafeTargetError):
        fetch_module._validated_public_addresses([ipaddress.ip_address(address)])


def test_explicit_ipv6_blocklist_does_not_depend_on_interpreter_is_global():
    # Every edge of every explicit range must be rejected by _is_unsafe_public_address
    # itself, regardless of what this Python version's is_global says about it.
    for network in fetch_module._BLOCKED_SPECIAL_IPV6_NETWORKS:
        for address in (
            network.network_address,
            network.network_address + 1,
            network.broadcast_address,
        ):
            assert fetch_module._is_unsafe_public_address(address), str(address)


@pytest.mark.parametrize(
    "address",
    ["2606:4700:4700::1111", "2001:4860:4860::8888", "2a00:1450:4001:81b::200e", "8.8.8.8"],
)
def test_ordinary_public_addresses_remain_allowed(address):
    resolved = fetch_module._validated_public_addresses([ipaddress.ip_address(address)])

    assert [str(item) for item in resolved] == [address]


def test_ipv4_mapped_ipv6_is_validated_as_ipv4():
    mapped_private = ipaddress.ip_address("::ffff:10.0.0.1")

    with pytest.raises(UnsafeTargetError):
        fetch_module._validated_public_addresses([mapped_private])


def test_http_connection_uses_pinned_ip(monkeypatch):
    calls = []
    fake_socket = FakeSocket()
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda address, timeout: calls.append((address, timeout)) or fake_socket,
    )
    connection = fetch_module._PinnedHTTPConnection(
        "news.example",
        80,
        "93.184.216.34",
        timeout=2.0,
    )

    connection.connect()

    assert calls == [(("93.184.216.34", 80), 2.0)]
    assert connection.sock is fake_socket
    connection.close()


def test_https_connection_uses_original_hostname_and_explicit_handshake(monkeypatch):
    raw_socket = FakeSocket()
    tls_socket = FakeSocket()
    calls = []

    class FakeTLSContext:
        def wrap_socket(self, raw, server_hostname, do_handshake_on_connect):
            calls.append((raw, server_hostname, do_handshake_on_connect))
            return tls_socket

    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda address, timeout: raw_socket,
    )
    connection = fetch_module._PinnedHTTPSConnection(
        "news.example",
        443,
        "93.184.216.34",
        timeout=2.0,
        context=FakeTLSContext(),
    )

    connection.connect()

    assert calls == [(raw_socket, "news.example", False)]
    assert connection.sock is tls_socket
    assert tls_socket.handshakes == 1
    connection.close()


def test_tcp_connect_uses_remaining_absolute_deadline(monkeypatch):
    calls = []
    fake_socket = FakeSocket()
    monkeypatch.setattr(
        fetch_module,
        "_remaining_time",
        lambda deadline: 0.375,
    )
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda address, timeout: calls.append((address, timeout)) or fake_socket,
    )
    connection = fetch_module._PinnedHTTPConnection(
        "news.example",
        80,
        "93.184.216.34",
        timeout=2.0,
    )
    connection._fetch_deadline = 123.0

    connection.connect()

    assert calls == [(("93.184.216.34", 80), 0.375)]
    connection.close()


def test_tls_handshake_uses_remaining_absolute_deadline(monkeypatch):
    raw_socket = FakeSocket()
    tls_socket = FakeSocket()
    calls = []
    monkeypatch.setattr(fetch_module, "_remaining_time", lambda deadline: 0.25)
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda address, timeout: calls.append((address, timeout)) or raw_socket,
    )

    class FakeTLSContext:
        def wrap_socket(self, raw, server_hostname, do_handshake_on_connect):
            return tls_socket

    connection = fetch_module._PinnedHTTPSConnection(
        "news.example",
        443,
        "93.184.216.34",
        timeout=2.0,
        context=FakeTLSContext(),
    )
    connection._fetch_deadline = 123.0

    connection.connect()

    assert calls == [(("93.184.216.34", 443), 0.25)]
    assert tls_socket.timeouts == [0.25]
    assert tls_socket.handshakes == 1
    connection.close()


def test_watchdog_shutdowns_the_active_socket():
    connection = FakeConnection(FakeResponse(200))
    expired = threading.Event()

    fetch_module._abort_connection_socket(connection, expired)

    assert expired.is_set()
    assert connection.sock.shutdown_calls == [socket.SHUT_RDWR]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"timeout": 0},
        {"timeout": -1},
        {"timeout": float("nan")},
        {"timeout": float("inf")},
        {"timeout": 10**400},
        {"timeout": fetch_module.threading.TIMEOUT_MAX * 2},
        {"timeout": True},
        {"timeout": None},
        {"timeout": "15"},
        {"max_bytes": 0},
        {"max_bytes": 1.5},
        {"max_bytes": True},
        {"max_redirects": -1},
        {"max_redirects": 1.5},
        {"max_redirects": True},
    ],
)
def test_invalid_limits_are_rejected(kwargs):
    with pytest.raises(ValueError):
        fetch_url("https://news.example", **kwargs)


@pytest.mark.parametrize("user_agent", ["", "bad\nagent", "métal-news"])
def test_invalid_user_agent_is_rejected(user_agent):
    with pytest.raises(ValueError):
        fetch_url("https://news.example", user_agent=user_agent)


# --- Conditional GET (ETag / Last-Modified / 304) ---


def test_conditional_headers_are_sent_on_request(monkeypatch):
    connection = FakeConnection(FakeResponse(200, {"ETag": '"v2"'}, b"feed-body"))
    patch_public_destination(monkeypatch, connection)

    result = fetch_url(
        "https://news.example/feed.xml",
        if_none_match='"v1"',
        if_modified_since="Tue, 01 Dec 2026 05:00:00 GMT",
        allow_not_modified=True,
    )

    request_headers = connection.request_args[2]
    assert request_headers["If-None-Match"] == '"v1"'
    assert request_headers["If-Modified-Since"] == "Tue, 01 Dec 2026 05:00:00 GMT"
    assert result.status_code == 200
    assert result.body == b"feed-body"


def test_304_raises_http_status_error_by_default(monkeypatch):
    connection = FakeConnection(FakeResponse(304, {}, b""))
    patch_public_destination(monkeypatch, connection)

    with pytest.raises(HTTPStatusError) as excinfo:
        fetch_url("https://news.example/feed.xml", if_none_match='"v1"')

    assert excinfo.value.status_code == 304


def test_304_is_successful_response_with_allow_not_modified(monkeypatch):
    connection = FakeConnection(FakeResponse(304, {"ETag": '"v1"'}, b""))
    patch_public_destination(monkeypatch, connection)

    result = fetch_url(
        "https://news.example/feed.xml",
        if_none_match='"v1"',
        allow_not_modified=True,
    )

    assert result.status_code == 304
    assert result.body == b""
    assert result.headers["etag"] == '"v1"'


def test_conditional_header_values_are_validated():
    assert validate_conditional_header("If-None-Match", None) is None
    assert validate_conditional_header("If-None-Match", '"etag-1"') == '"etag-1"'

    # CRLF تزریق هدر را می‌شکند.
    with pytest.raises(ValueError):
        validate_conditional_header("If-None-Match", "bad" + chr(13) + chr(10) + "Injected: 1")
    # نویسهٔ کنترلی ممنوع.
    with pytest.raises(ValueError):
        validate_conditional_header("If-None-Match", "bad" + chr(0) + "value")
    # سقف طول.
    with pytest.raises(ValueError):
        validate_conditional_header("If-None-Match", "x" * 2000)
    # رشتهٔ خالی مجاز نیست (None یعنی بدون شرط).
    with pytest.raises(ValueError):
        validate_conditional_header("If-Modified-Since", "")


def test_fetch_url_rejects_invalid_conditional_header_before_connecting(monkeypatch):
    created = []
    monkeypatch.setattr(
        fetch_module,
        "_build_pinned_connection",
        lambda *args: created.append(args),
    )

    with pytest.raises(ValueError):
        fetch_url(
            "https://news.example/feed.xml", if_none_match="bad" + chr(13) + chr(10) + "Injected: 1"
        )

    # هیچ اتصالی ساخته نشده است.
    assert created == []


def _use_ordered_connections(monkeypatch, connections):
    monkeypatch.setattr(
        fetch_module,
        "_resolve_public_addresses",
        lambda host, port, timeout=5.0: [public_ip()],
    )
    monkeypatch.setattr(
        fetch_module,
        "_build_pinned_connection",
        lambda *args: connections.pop(0),
    )


@pytest.mark.parametrize(
    ("location", "final_url"),
    [
        ("https://cdn.example/feed.xml", "https://cdn.example/feed.xml"),
        ("/final.xml", "https://news.example/final.xml"),
    ],
)
def test_redirect_drops_conditional_headers_for_any_new_destination(
    monkeypatch, location, final_url
):
    first = FakeConnection(FakeResponse(302, {"Location": location}))
    second = FakeConnection(
        FakeResponse(200, {"Content-Type": "application/rss+xml"}, b"feed-body")
    )
    _use_ordered_connections(monkeypatch, [first, second])

    result = fetch_url(
        "https://news.example/feed.xml",
        if_none_match='"origin-v1"',
        if_modified_since="Tue, 01 Dec 2026 05:00:00 GMT",
        allow_not_modified=True,
    )

    assert result.final_url == final_url
    assert first.request_args[2]["If-None-Match"] == '"origin-v1"'
    assert first.request_args[2]["If-Modified-Since"] == "Tue, 01 Dec 2026 05:00:00 GMT"
    assert "If-None-Match" not in second.request_args[2]
    assert "If-Modified-Since" not in second.request_args[2]


def test_redirect_destination_304_is_not_accepted_as_origin_not_modified(monkeypatch):
    first = FakeConnection(FakeResponse(302, {"Location": "https://cdn.example/feed.xml"}))
    second = FakeConnection(FakeResponse(304, {}, b""))
    _use_ordered_connections(monkeypatch, [first, second])

    with pytest.raises(HTTPStatusError) as excinfo:
        fetch_url(
            "https://news.example/feed.xml",
            if_none_match='"origin-v1"',
            allow_not_modified=True,
        )

    assert excinfo.value.status_code == 304
    assert "If-None-Match" not in second.request_args[2]


def test_non_ascii_conditional_header_is_rejected_before_connecting(monkeypatch):
    created = []
    monkeypatch.setattr(
        fetch_module,
        "_build_pinned_connection",
        lambda *args: created.append(args),
    )

    with pytest.raises(ValueError):
        fetch_url("https://news.example/feed.xml", if_none_match='"etag-😀"')

    assert created == []
