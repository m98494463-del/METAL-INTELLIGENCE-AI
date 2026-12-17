"""آزمون‌های امنیتی Fetcher بدون وابستگی به اینترنت عمومی."""

import ipaddress
import socket

import dns.exception
import pytest

from metal_intelligence.fetching import http as fetch_module
from metal_intelligence.fetching.http import (
    FetchError,
    FetchTimeoutError,
    RedirectError,
    ResponseTooLargeError,
    UnsafeTargetError,
    fetch_url,
)


class FakeResponse:
    def __init__(self, status, headers=None, body=b""):
        self.status = status
        self._headers = headers or {}
        self._body = body
        self._position = 0

    def getheaders(self):
        return list(self._headers.items())

    def read(self, size=-1):
        if size < 0:
            size = len(self._body) - self._position
        end = min(self._position + size, len(self._body))
        chunk = self._body[self._position : end]
        self._position = end
        return chunk

    def close(self):
        pass


class FakeSocket:
    def __init__(self):
        self.timeouts = []

    def settimeout(self, value):
        self.timeouts.append(value)

    def close(self):
        pass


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

    monkeypatch.setattr(
        fetch_module.dns.resolver,
        "Resolver",
        PerHostResolver,
    )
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

    with pytest.raises(ResponseTooLargeError):
        fetch_url("https://news.example/article", max_bytes=5)


def test_streamed_body_is_limited_even_without_content_length(monkeypatch):
    connection = FakeConnection(FakeResponse(200, {}, b"123456"))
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

    with pytest.raises(ResponseTooLargeError):
        fetch_url("https://news.example/article", max_bytes=5)


def test_compressed_response_is_rejected(monkeypatch):
    connection = FakeConnection(FakeResponse(200, {"Content-Encoding": "gzip"}, b"compressed"))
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

    with pytest.raises(fetch_module.UnsupportedContentEncodingError):
        fetch_url("https://news.example/article")


def test_non_success_status_is_rejected(monkeypatch):
    connection = FakeConnection(FakeResponse(404))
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

    with pytest.raises(fetch_module.HTTPStatusError) as error:
        fetch_url("https://news.example/missing")
    assert error.value.status_code == 404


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


def test_https_connection_uses_original_hostname_for_tls_sni(monkeypatch):
    calls = []
    fake_socket = FakeSocket()

    class FakeTLSContext:
        def wrap_socket(self, raw_socket, server_hostname):
            calls.append(server_hostname)
            return raw_socket

    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda address, timeout: fake_socket,
    )
    connection = fetch_module._PinnedHTTPSConnection(
        "news.example",
        443,
        "93.184.216.34",
        timeout=2.0,
        context=FakeTLSContext(),
    )

    connection.connect()

    assert calls == ["news.example"]
    connection.close()


def test_invalid_limits_are_rejected():
    with pytest.raises(ValueError):
        fetch_url("https://news.example", timeout=0)
    with pytest.raises(ValueError):
        fetch_url("https://news.example", max_bytes=0)
    with pytest.raises(ValueError):
        fetch_url("https://news.example", max_redirects=-1)


def test_invalid_response_framing_is_rejected(monkeypatch):
    connection = FakeConnection(
        FakeResponse(
            200,
            {"Transfer-Encoding": "chunked", "Content-Length": "5"},
            b"hello",
        )
    )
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

    with pytest.raises(FetchError, match="framing"):
        fetch_url("https://news.example/article")
