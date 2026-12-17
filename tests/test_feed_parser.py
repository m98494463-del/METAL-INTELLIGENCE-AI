"""آزمون parser آفلاین RSS و Atom."""

import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from metal_intelligence.feeds import FeedParseError, parse_feed

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "feeds"


def test_parses_rss_and_normalizes_relative_links_and_dates():
    document = parse_feed(
        (FIXTURE_DIR / "metals-rss.xml").read_bytes(),
        "https://news.example/feeds/metals.xml",
    )

    assert document.version == "rss20"
    assert document.title == "Metal Intelligence Feed"
    assert len(document.entries) == 2
    assert document.entries[0].url == "https://news.example/feeds/stories/copper-expansion"
    assert document.entries[0].title == "Copper expansion announced"
    assert document.entries[0].published_at == datetime(
        2025,
        3,
        18,
        10,
        15,
        tzinfo=timezone(timedelta(hours=3, minutes=30)),
    )
    assert document.entries[1].published_at is None


def test_parses_atom_published_not_updated_and_preserves_timezone():
    document = parse_feed(
        (FIXTURE_DIR / "metals-atom.xml").read_bytes(),
        "https://atom.example/feeds/metals.atom",
    )

    assert document.version == "atom10"
    assert len(document.entries) == 2
    assert document.entries[0].url == "https://atom.example/articles/rare-earth-1"
    assert document.entries[0].published_at == datetime(
        2025,
        3,
        18,
        10,
        15,
        tzinfo=timezone(timedelta(hours=3, minutes=30)),
    )
    assert document.entries[1].published_at is None


def test_parser_receives_bytes_not_a_url(monkeypatch):
    received = {}

    def fake_parse(payload, **kwargs):
        received["payload"] = payload
        received["kwargs"] = kwargs
        return SimpleNamespace(
            version="rss20",
            bozo=False,
            feed={"title": "Test"},
            entries=[],
        )

    monkeypatch.setattr("metal_intelligence.feeds.parser.feedparser.parse", fake_parse)
    payload = b'<rss version="2.0"><channel><title>Test</title></channel></rss>'
    result = parse_feed(payload, "https://news.example/feed.xml")

    assert result.version == "rss20"
    assert received["payload"] == payload
    assert isinstance(received["payload"], bytes)
    assert received["kwargs"]["resolve_relative_uris"] is False


def test_real_parser_reads_the_supplied_payload_without_opening_sockets(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Feed parsing must not open network sockets")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    payload = (FIXTURE_DIR / "metals-rss.xml").read_bytes()
    result = parse_feed(payload, "https://news.example/feeds/metals.xml")
    assert result.version == "rss20"


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (b"", "empty"),
        (b"<html><body>not a feed</body></html>", "not a supported"),
        (b'<!DOCTYPE rss [<!ENTITY x "boom">]><rss version="2.0"/>', "DOCTYPE"),
        (b"<rss version=\"2.0\"><channel><item><title>unclosed</channel></rss>", "malformed"),
        (b"\xff\xfe<\x00!\x00D\x00O\x00C\x00T\x00Y\x00P\x00E\x00", "DOCTYPE"),
    ],
)
def test_rejects_empty_unsupported_dtd_and_malformed_feeds(payload, message):
    with pytest.raises(FeedParseError, match=message):
        parse_feed(payload, "https://news.example/feed.xml")


def test_feed_byte_and_entry_limits_are_enforced():
    payload = (FIXTURE_DIR / "metals-rss.xml").read_bytes()
    with pytest.raises(FeedParseError, match="byte limit"):
        parse_feed(payload, "https://news.example/feed.xml", max_bytes=8)
    with pytest.raises(FeedParseError, match="entry limit"):
        parse_feed(payload, "https://news.example/feed.xml", max_entries=1)


def test_rejects_invalid_feed_url():
    with pytest.raises(FeedParseError, match="HTTP"):
        parse_feed(b"<rss version=\"2.0\"><channel/></rss>", "file:///etc/passwd")


def test_rejects_string_input_so_callers_cannot_pass_a_network_url():
    with pytest.raises(TypeError, match="bytes"):
        parse_feed("https://news.example/feed.xml", "https://news.example/feed.xml")  # type: ignore[arg-type]
