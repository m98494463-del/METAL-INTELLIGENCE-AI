"""آزمون استخراج امن محتوای HTML."""

import pytest

from metal_intelligence.extraction import ExtractionError, extract_article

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
