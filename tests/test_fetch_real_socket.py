"""آزمون Fetcher با socket واقعی روی loopback."""

import ipaddress
import socket
import threading
import time

import pytest

from metal_intelligence.fetching import http as fetch_module
from metal_intelligence.fetching.http import FetchError, FetchTimeoutError, fetch_url
from metal_intelligence.urls import normalize_source_url

OK = b"HTTP/1.1 200 OK\r\n"


@pytest.fixture
def serve(monkeypatch):
    # فقط دامنهٔ test.example در این آزمون به loopback نگاشت می‌شود.
    monkeypatch.setattr(
        fetch_module,
        "_resolve_public_addresses",
        lambda host, port, timeout=5.0: [ipaddress.ip_address("127.0.0.1")],
    )
    servers = []
    threads = []

    def start(parts=(), delay=0.0, *, scheme="http", tls_stall=False):
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(3.0)
        servers.append(server)

        def run():
            try:
                client, _ = server.accept()
                with client:
                    client.settimeout(2.0)
                    try:
                        client.recv(4096)
                        if tls_stall:
                            # ClientHello دریافت می‌شود، اما سرور handshake را کامل نمی‌کند.
                            time.sleep(2.0)
                            return
                        for part in parts:
                            client.sendall(part)
                            if delay:
                                time.sleep(delay)
                    except OSError:
                        pass
            except OSError:
                pass

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        threads.append(worker)
        return f"{scheme}://test.example:{server.getsockname()[1]}/"

    yield start

    for server in servers:
        server.close()
    for worker in threads:
        worker.join(timeout=0.1)


@pytest.mark.parametrize(
    "reply",
    [
        OK + b"Content-Length: 5\r\nConnection: close\r\n\r\nhello",
        b"HTTP/1.0 200 OK\r\n\r\nhello",
    ],
)
def test_server_that_closes_the_connection(serve, reply):
    assert fetch_url(serve([reply])).body == b"hello"


def test_duplicate_content_length_headers_are_rejected_on_real_socket(serve):
    reply = (
        OK
        + b"Content-Length: 5\\r\\n"
        + b"Content-Length: 5\\r\\n"
        + b"Connection: close\\r\\n\\r\\nhello"
    )
    # http.client may reject combined Content-Length values before our
    # raw-header duplicate check; either path must fail closed.
    with pytest.raises(FetchError):
        fetch_url(serve([reply]))


def test_malformed_content_length_is_rejected_on_real_socket(serve):
    reply = OK + b"Content-Length: 5, 5\\r\\nConnection: close\\r\\n\\r\\nhello"
    with pytest.raises(FetchError, match="Malformed|Content-Length"):
        fetch_url(serve([reply]))


def test_truncated_body_is_rejected(serve):
    with pytest.raises(FetchError, match="truncated"):
        fetch_url(serve([OK + b"Content-Length: 100\r\n\r\nhello"]))


@pytest.mark.parametrize(
    "parts",
    [
        [OK + b"Content-Length: 30\r\n\r\n"] + [b"x"] * 30,
        [bytes([value]) for value in OK + b"Content-Length: 0\r\n\r\n"],
        [OK + b"Connection: close\r\n\r\n"] + [b"x"] * 30,
    ],
)
def test_total_deadline_stops_slow_server(serve, parts):
    url = serve(parts, delay=0.15)
    started = time.monotonic()
    with pytest.raises(FetchTimeoutError):
        fetch_url(url, timeout=0.5)
    assert time.monotonic() - started < 1.5


def test_total_deadline_includes_tls_handshake(serve):
    url = serve(scheme="https", tls_stall=True)
    started = time.monotonic()

    with pytest.raises(FetchTimeoutError):
        fetch_url(url, timeout=0.5)

    assert time.monotonic() - started < 1.5


@pytest.mark.parametrize(
    "address",
    ["224.0.1.1", "ff02::1", "64:ff9b::7f00:1", "64:ff9b:1::7f00:1"],
)
def test_multicast_and_nat64_are_rejected(address):
    with pytest.raises(fetch_module.UnsafeTargetError):
        fetch_module._validated_public_addresses([ipaddress.ip_address(address)])


def test_url_too_long_after_encoding_is_rejected():
    with pytest.raises(ValueError, match="2048"):
        normalize_source_url("https://example.com/" + "خبر-معدن-" * 50)
