"""آزمون استخراج HTML با نمونه‌های آفلاین فارسی و انگلیسی."""

import hashlib
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from metal_intelligence.extraction import HTMLExtractionError, extract_html
from metal_intelligence.fetching import FetchResponse
from metal_intelligence.models import Article, Source

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "html"


def _response(filename: str, *, url: str = "https://news.example/story/123") -> FetchResponse:
    return FetchResponse(
        requested_url=url,
        final_url=url,
        status_code=200,
        headers={"content-type": "text/html; charset=utf-8"},
        body=(FIXTURE_DIR / filename).read_bytes(),
    )


def test_extracts_persian_article_and_does_not_trust_canonical():
    response = _response("persian_article.html")
    extracted = extract_html(response)

    assert extracted.title == "افزایش ظرفیت تولید مس در ایران"
    assert "زنجیره معدن و صنایع معدنی" in extracted.text
    assert "مدیریت باطله" in extracted.text
    assert "تبلیغات" not in extracted.text
    assert "این متن نباید استخراج شود" not in extracted.text
    assert extracted.published_at == datetime(
        2025,
        3,
        18,
        10,
        15,
        tzinfo=timezone(timedelta(hours=3, minutes=30)),
    )
    assert extracted.content_hash == hashlib.sha256(extracted.text.encode("utf-8")).hexdigest()

    article = Article(
        source=Source(name="Mining News", url="https://news.example/feed.xml"),
        original_url=response.requested_url,
        title=extracted.title,
        published_at=extracted.published_at,
        content=extracted.text,
    )
    assert article.original_url == "https://news.example/story/123"
    assert "canonical-elsewhere.example" not in article.original_url


def test_extracts_english_article_and_drops_navigation():
    extracted = extract_html(_response("english_article.html"))

    assert extracted.title == "New investment in critical minerals processing"
    assert "expanding critical minerals processing capacity" in extracted.text
    assert "environmental permits" in extracted.text
    assert "Advertise" not in extracted.text
    assert "untrusted page script" not in extracted.text
    assert extracted.published_at is None


def test_non_html_content_type_is_rejected():
    response = _response("english_article.html")
    response = FetchResponse(
        requested_url=response.requested_url,
        final_url=response.final_url,
        status_code=200,
        headers={"Content-Type": "application/pdf"},
        body=response.body,
    )
    with pytest.raises(HTMLExtractionError, match="not HTML"):
        extract_html(response)


def test_response_size_limit_is_enforced():
    with pytest.raises(HTMLExtractionError, match="size limit"):
        extract_html(_response("english_article.html"), max_bytes=10)


def test_bad_final_url_is_rejected_before_parser_runs():
    response = _response("english_article.html")
    response = FetchResponse(
        requested_url=response.requested_url,
        final_url="file:///etc/passwd",
        status_code=200,
        headers=response.headers,
        body=response.body,
    )
    with pytest.raises(HTMLExtractionError, match="valid HTTP"):
        extract_html(response)


def test_wrong_input_type_is_rejected():
    with pytest.raises(TypeError, match="FetchResponse"):
        extract_html(b"<html></html>")  # type: ignore[arg-type]


def test_missing_timezone_does_not_create_publication_date():
    from metal_intelligence.extraction.html import _parse_source_datetime

    assert _parse_source_datetime("2025-03-18T10:15:00") is None
    assert _parse_source_datetime(None) is None
    assert _parse_source_datetime("not a date") is None
    assert _parse_source_datetime(datetime(2025, 3, 18, 10, 15)) is None
    parsed = _parse_source_datetime("2025-03-18T10:15:00+03:30")
    assert parsed is not None
    assert parsed.utcoffset() == timedelta(hours=3, minutes=30)


def test_extract_rejects_non_success_response():
    response = _response("english_article.html")
    response = FetchResponse(
        requested_url=response.requested_url,
        final_url=response.final_url,
        status_code=503,
        headers=response.headers,
        body=response.body,
    )
    with pytest.raises(HTMLExtractionError, match="successful"):
        extract_html(response)
