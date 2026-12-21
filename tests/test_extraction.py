"""آزمون استخراج امن محتوای HTML."""

import pytest

from metal_intelligence.extraction import (
    ExtractionError,
    UnsupportedContentTypeError,
    extract_article,
)

HTML_SAMPLE = b"""<!doctype html>
<html>
  <head>
    <meta charset="utf-8">
    <meta property="article:published_time" content="2026-12-17T10:52:10Z">
    <title>  Copper prices   rise </title>
    <script>window.track("evil");</script>
    <style>.ad { display: none }</style>
  </head>
  <body>
    <nav>Navigation menu</nav>
    <h1>Copper prices rise</h1>
    <p>Global copper demand increased in 2026.</p>
    <p>Miners reported <strong>record</strong> output &amp; exports.</p>
    <aside>Advertisement</aside>
    <script>alert("more evil")</script>
    <blockquote>Analysts expect the trend to continue.</blockquote>
    <p>   </p>
  </body>
</html>
"""


def test_extracts_title_paragraphs_and_published_time():
    result = extract_article(HTML_SAMPLE)

    assert result.title == "Copper prices rise"
    assert result.paragraphs == (
        "Global copper demand increased in 2026.",
        "Miners reported record output & exports.",
        "Analysts expect the trend to continue.",
    )
    assert result.published_at is not None
    assert result.published_at.year == 2026
    assert result.published_at.tzinfo is not None
    assert not result.is_empty


def test_script_and_style_content_never_reaches_output():
    result = extract_article(HTML_SAMPLE)

    assert "evil" not in result.text
    assert "alert" not in result.text
    assert "display" not in result.text


def test_navigation_and_aside_are_excluded():
    result = extract_article(HTML_SAMPLE)

    assert "Navigation menu" not in result.text
    assert "Advertisement" not in result.text


@pytest.mark.parametrize(
    "layout_tag",
    ["nav", "aside", "footer", "header"],
)
def test_paragraphs_inside_layout_sections_are_excluded(layout_tag):
    document = (
        f"<html><body><{layout_tag}><p>Layout paragraph</p></{layout_tag}>"
        "<p>Real content.</p></body></html>".encode()
    )
    result = extract_article(document)

    assert result.paragraphs == ("Real content.",)


def test_layout_sections_nested_in_article_are_excluded():
    document = (
        b"<html><body><article>"
        b"<nav><ul><li><p>Menu entry</p></li></ul></nav>"
        b"<p>Article body.</p>"
        b"<footer><p>Copyright notice</p></footer>"
        b"</article></body></html>"
    )
    result = extract_article(document)

    assert result.paragraphs == ("Article body.",)


def test_h1_inside_header_is_still_used_as_title_fallback():
    document = (
        b"<html><body><header><h1>Article headline</h1><p>Header text</p></header>"
        b"<p>Body paragraph.</p></body></html>"
    )
    result = extract_article(document)

    assert result.title == "Article headline"
    assert result.paragraphs == ("Body paragraph.",)


def test_entities_and_control_characters_are_cleaned():
    document = b"<html><body><p>Copper &amp; zinc\x00  prices</p></body></html>"
    result = extract_article(document)

    assert result.paragraphs == ("Copper & zinc prices",)


def test_title_falls_back_to_h1_when_title_missing():
    document = b"<html><body><h1>Fallback headline</h1><p>Body text.</p></body></html>"
    result = extract_article(document)

    assert result.title == "Fallback headline"


def test_http_header_charset_wins_over_meta():
    document = (
        "<html><head><meta charset='windows-1255'></head><body><p>مسی</p></body></html>".encode()
    )
    result = extract_article(document, headers={"content-type": "text/html; charset=utf-8"})

    assert result.paragraphs == ("مسی",)


def test_invalid_http_charset_falls_back_to_utf8():
    document = "<html><body><p>فلزات</p></body></html>".encode()
    result = extract_article(document, headers={"content-type": "text/html; charset=x-not-real"})

    assert result.paragraphs == ("فلزات",)


def test_conflicting_known_charset_is_rejected():
    document = "<html><body><p>نص فارسی</p></body></html>".encode()

    with pytest.raises(ExtractionError):
        extract_article(
            document,
            headers={"content-type": "text/html; charset=windows-1256"},
        )


def test_undecodable_body_is_rejected_instead_of_replaced():
    document = "<html><body><p>سلام</p></body></html>".encode("cp1256")

    with pytest.raises(ExtractionError):
        extract_article(document, headers={"content-type": "text/html"})


def test_correct_legacy_charset_is_preserved():
    document = "<html><body><p>سلام</p></body></html>".encode("cp1256")

    result = extract_article(
        document,
        headers={"content-type": "text/html; charset=cp1256"},
    )

    assert result.paragraphs == ("سلام",)


def test_replacement_character_is_rejected():
    document = "<html><body><p>bad \ufffd text</p></body></html>".encode("utf-8")

    with pytest.raises(ExtractionError):
        extract_article(document)


def test_time_element_datetime_is_collected():
    document = (
        b"<html><body><article><time datetime='2026-01-02T03:04:05+02:00'>"
        b"Jan 2</time><p>Text.</p></article></body></html>"
    )
    result = extract_article(document)

    assert result.published_at is not None
    assert result.published_at.utcoffset().total_seconds() == 2 * 3600


def test_naive_published_time_is_rejected():
    document = (
        b"<html><head><meta name='date' content='2026-01-02 03:04:05'></head>"
        b"<body><p>Text.</p></body></html>"
    )
    result = extract_article(document)

    assert result.published_at is None


def test_date_modified_is_not_used_as_published_time():
    document = (
        b"<html><head>"
        b"<meta itemprop='dateModified' content='2026-06-30T12:00:00Z'>"
        b"</head><body><p>Text.</p></body></html>"
    )
    result = extract_article(document)

    assert result.published_at is None


def test_date_published_is_accepted_as_published_time():
    document = (
        b"<html><head>"
        b"<meta itemprop='datePublished' content='2026-01-02T03:04:05Z'>"
        b"</head><body><p>Text.</p></body></html>"
    )
    result = extract_article(document)

    assert result.published_at is not None
    assert result.published_at.year == 2026


def test_garbage_published_time_is_ignored():
    document = (
        b"<html><head><meta name='date' content='not-a-date'></head>"
        b"<body><p>Text.</p></body></html>"
    )
    result = extract_article(document)

    assert result.published_at is None


def test_explicit_meta_beats_time_element():
    # <time> قدیمی مقالهٔ مرتبط در سند نباید بر متای صریح انتشار غلبه کند.
    document = (
        b"<html><head>"
        b"<meta property='article:published_time' content='2026-12-17T10:52:10Z'>"
        b"</head><body>"
        b"<article><p>Text.</p>"
        b"<time datetime='2020-01-02T03:04:05Z'>Jan 2</time></article>"
        b"</body></html>"
    )
    result = extract_article(document)

    assert result.published_at is not None
    assert result.published_at.year == 2026


def test_time_element_used_when_no_explicit_meta():
    document = (
        b"<html><body><article>"
        b"<time datetime='2026-01-02T03:04:05+02:00'>Jan 2</time><p>Text.</p>"
        b"</article></body></html>"
    )
    result = extract_article(document)

    assert result.published_at is not None
    assert result.published_at.year == 2026


def test_time_inside_layout_sections_is_not_collected():
    # <time> در فهرست مقاله‌های مرتبط (aside) کاندیدای انتشار نیست.
    document = (
        b"<html><body>"
        b"<aside><time datetime='2020-01-02T03:04:05Z'>Related</time></aside>"
        b"<p>Text.</p>"
        b"</body></html>"
    )
    result = extract_article(document)

    assert result.published_at is None


def test_malformed_html_still_yields_paragraphs():
    document = b"<html><body><p>Unclosed paragraph <b>bold"
    result = extract_article(document)

    assert "Unclosed paragraph bold" in result.text


def test_empty_body_yields_empty_article():
    result = extract_article(b"")

    assert result.is_empty
    assert result.text == ""
    assert result.title is None


def test_max_paragraphs_limits_output():
    document = b"".join(b"<p>Paragraph %d</p>" % index for index in range(10))
    result = extract_article(document, max_paragraphs=3)

    assert len(result.paragraphs) == 3


def test_non_bytes_body_is_rejected():
    with pytest.raises(ExtractionError):
        extract_article("<p>text</p>")  # type: ignore[arg-type]


def test_invalid_max_paragraphs_is_rejected():
    with pytest.raises(ValueError):
        extract_article(HTML_SAMPLE, max_paragraphs=-1)
    with pytest.raises(ValueError):
        extract_article(HTML_SAMPLE, max_paragraphs=True)


def test_unclosed_paragraph_tags_are_implicitly_closed():
    document = b"<html><body><p>first<p>second<p>third</body></html>"
    result = extract_article(document)

    assert result.paragraphs == ("first", "second", "third")


def test_unclosed_li_items_are_implicitly_closed():
    document = b"<html><body><ul><li>alpha<li>beta</ul></body></html>"
    result = extract_article(document)

    assert result.paragraphs == ("alpha", "beta")


def test_non_html_content_type_is_rejected():
    # پاسخ باینری (نظیر PDF) پیش از هر پردازشی رد می‌شود.
    document = b"%PDF-1.7 fake binary content"
    with pytest.raises(UnsupportedContentTypeError) as exc_info:
        extract_article(document, headers={"content-type": "application/pdf"})

    assert isinstance(exc_info.value, ExtractionError)


def test_binary_content_type_rejected_even_with_html_like_body():
    document = b"<html><body><p>Text.</p></body></html>"
    with pytest.raises(UnsupportedContentTypeError):
        extract_article(document, headers={"content-type": "application/octet-stream"})


def test_content_type_checked_case_insensitively():
    document = b"<html><body><p>Text.</p></body></html>"
    with pytest.raises(UnsupportedContentTypeError):
        extract_article(document, headers={"Content-Type": "application/pdf"})


def test_html_content_types_are_accepted():
    document = b"<html><body><p>Text.</p></body></html>"
    for content_type in (
        "text/html",
        "text/html; charset=utf-8",
        "application/xhtml+xml; charset=utf-8",
    ):
        result = extract_article(document, headers={"content-type": content_type})
        assert result.paragraphs == ("Text.",)


def test_missing_content_type_header_is_accepted():
    # بعضی سرورها Content-Type نمی‌فرستند؛ نبود هدر رد نمی‌شود.
    document = b"<html><body><p>Text.</p></body></html>"
    result = extract_article(document, headers={})

    assert result.paragraphs == ("Text.",)


def test_http_header_charset_checked_case_insensitively():
    # سرورها گاهی هدر را با «Content-Type» می‌فرستند؛ خواندن charset هم باید
    # بدون حساسیت به بزرگی حروف باشد.
    document = (
        "<html><head><meta charset='windows-1255'></head><body><p>مسی درخشان</p></body></html>"
    ).encode()
    result = extract_article(document, headers={"Content-Type": "text/html; charset=utf-8"})

    assert "مسی درخشان" in result.text


def test_jsonld_date_published_is_used_before_time_element():
    document = (
        b"<html><head><script type='application/ld+json'>"
        b'{"@context":"https://schema.org","@type":"NewsArticle",'
        b'"datePublished":"2026-03-04T05:06:07+02:00",'
        b'"dateModified":"2026-03-09T05:06:07+02:00"}'
        b"</script></head><body>"
        b"<aside><time datetime='2020-01-02T03:04:05Z'>Related story</time></aside>"
        b"<article><p>Article body.</p>"
        b"<time datetime='2021-01-02T03:04:05Z'>Updated label</time></article>"
        b"</body></html>"
    )
    result = extract_article(document)

    assert result.published_at is not None
    assert result.published_at.year == 2026
    assert result.published_at.month == 3
    assert result.published_at.utcoffset().total_seconds() == 2 * 3600


def test_article_published_meta_has_priority_over_jsonld():
    document = (
        b"<html><head>"
        b"<meta property='article:published_time' content='2026-12-17T10:52:10Z'>"
        b"<script type='application/ld+json'>"
        b'{"@type":"NewsArticle","datePublished":"2025-01-01T00:00:00Z"}'
        b"</script></head><body><p>Text.</p></body></html>"
    )
    result = extract_article(document)

    assert result.published_at is not None
    assert result.published_at.year == 2026


def test_jsonld_graph_article_is_supported_but_webpage_date_is_ignored():
    document = (
        b"<html><head><script type='application/ld+json'>"
        b'{"@graph":['
        b'{"@type":"WebPage","datePublished":"2018-01-01T00:00:00Z"},'
        b'{"@type":"https://schema.org/NewsArticle",'
        b'"datePublished":"2026-08-09T10:11:12Z"}]}'
        b"</script></head><body><p>Text.</p></body></html>"
    )
    result = extract_article(document)

    assert result.published_at is not None
    assert result.published_at.year == 2026


def test_malformed_or_oversized_jsonld_does_not_break_extraction():
    malformed = b"<script type='application/ld+json'>{not valid json}</script><p>Article body.</p>"
    result = extract_article(malformed)
    assert result.published_at is None
    assert result.text == "Article body."

    oversized_payload = b" " * 65_537
    oversized = (
        b"<script type='application/ld+json'>"
        + oversized_payload
        + b"</script><p>Article body.</p>"
    )
    result = extract_article(oversized)
    assert result.published_at is None
    assert result.text == "Article body."


def test_article_published_meta_beats_earlier_generic_date_meta():
    document = (
        b"<html><head>"
        b"<meta name='date' content='2020-01-02T03:04:05Z'>"
        b"<meta property='article:published_time' content='2026-12-17T10:52:10Z'>"
        b"</head><body><article><p>Text.</p></article></body></html>"
    )
    result = extract_article(document)

    assert result.published_at is not None
    assert result.published_at.year == 2026


def test_jsonld_beats_generic_meta_date():
    document = (
        b"<html><head>"
        b"<meta name='date' content='2020-01-02T03:04:05Z'>"
        b"<script type='application/ld+json'>"
        b'{"@type":"NewsArticle","datePublished":"2026-07-08T09:10:11Z"}'
        b"</script></head><body><article><p>Text.</p></article></body></html>"
    )
    result = extract_article(document)

    assert result.published_at is not None
    assert result.published_at.year == 2026


def test_time_outside_article_or_main_is_not_a_published_date():
    document = (
        b"<html><body>"
        b"<div><time datetime='2020-01-02T03:04:05Z'>A page date</time></div>"
        b"<article><p>Article body.</p></article>"
        b"</body></html>"
    )
    result = extract_article(document)

    assert result.published_at is None


def test_article_time_beats_generic_meta_date():
    document = (
        b"<html><head><meta name='date' content='2020-01-02T03:04:05Z'></head>"
        b"<body><article><p>Article body.</p>"
        b"<time datetime='2026-10-11T12:13:14Z'>Published</time>"
        b"</article></body></html>"
    )
    result = extract_article(document)

    assert result.published_at is not None
    assert result.published_at.year == 2026
