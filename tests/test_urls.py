"""آزمون اعتبارسنجی و canonicalization URL منابع."""

import pytest

from metal_intelligence.urls import normalize_source_url


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" HTTPS://ExAmPle.COM:443/article#section ", "https://example.com/article"),
        ("http://ExAmPle.COM:80", "http://example.com/"),
        ("https://example.com./feed.xml", "https://example.com/feed.xml"),
        (
            "https://مثال.إختبار/خبر",
            "https://xn--mgbh0fb.xn--kgbechtv/%D8%AE%D8%A8%D8%B1",
        ),
        ("https://example.com/a?b=1#fragment", "https://example.com/a?b=1"),
        (
            "http://[2001:4860:4860::8888]:80/",
            "http://[2001:4860:4860::8888]/",
        ),
    ],
)
def test_normalize_source_url(value, expected):
    assert normalize_source_url(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "file:///etc/passwd",
        "ftp://example.com/feed",
        "https:///missing-host",
        "https://user:password@example.com/feed",
        "https://example.com:bad/feed",
        "https://example.com:70000/feed",
        "https://example.com/%zz",
        "https://example.com\\@127.0.0.1/",
        "https://[fe80::1%25eth0]/",
    ],
)
def test_reject_invalid_or_unsafe_url_syntax(value):
    with pytest.raises(ValueError):
        normalize_source_url(value)


def test_url_length_is_checked_after_percent_encoding():
    value = "https://example.com/" + "خبر-معدن-" * 50

    with pytest.raises(ValueError, match="Normalized source URL exceeds 2048"):
        normalize_source_url(value)
