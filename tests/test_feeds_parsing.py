"""آزمون پارس امن RSS/Atom: استانداردها، namespace، تاریخ و ورودی مخرب."""

import pytest

from metal_intelligence.feeds.parsing import (
    MAX_ENTRIES_PER_POLL,
    FeedParseError,
    entry_identity_key,
    parse_feed,
)

BASE = "https://news.example/feed.xml"

RSS_2_0 = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>Metal News</title>
<link>https://news.example/</link>
<item>
  <title>Copper rally continues</title>
  <link>https://news.example/copper-rally</link>
  <guid isPermaLink="false">urn:item:1001</guid>
  <pubDate>Tue, 01 Dec 2026 08:00:00 +0330</pubDate>
  <description>Short summary of copper rally.</description>
</item>
<item>
  <title>Zinc output rises</title>
  <link>https://news.example/zinc-output</link>
  <guid>urn:item:1002</guid>
</item>
</channel></rss>
"""

ATOM_1_0 = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<title>Minerals Wire</title>
<link href="https://wire.example/"/>
<updated>2026-12-01T09:30:00Z</updated>
<entry>
  <id>urn:uuid:1225c695-cfb8-4ebb-aaaa-80da344efa6a</id>
  <title>Nickel demand forecast</title>
  <link rel="alternate" href="https://wire.example/nickel-2026"/>
  <updated>2026-12-01T09:30:00Z</updated>
  <summary>Forecast summary.</summary>
</entry>
</feed>
"""

RSS_NAMESPACED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:dc="http://purl.org/dc/elements/1.1/"
     xmlns:content="http://purl.org/rss/1.0/modules/content/">
<channel><title>DC Feed</title>
<item>
  <title>Aluminium update</title>
  <link>https://news.example/aluminium</link>
  <guid>urn:item:2001</guid>
  <dc:creator>Reuters</dc:creator>
  <dc:date>2026-11-30T10:00:00+00:00</dc:date>
  <content:encoded><![CDATA[<p>Full story with <b>markup</b>.</p>]]></content:encoded>
</item>
</channel></rss>
"""

RSS_NO_GUID = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Legacy Feed</title>
<item>
  <title>Lead price steady</title>
  <link>https://news.example/lead-steady</link>
</item>
</channel></rss>
"""

RSS_EMPTY_CHANNEL = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<rss version="2.0"><channel><title>Empty</title>'
    b"<link>https://news.example/</link></channel></rss>"
)

RSS_BAD_DATE = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Bad Date</title>
<item>
  <title>Unparseable date</title>
  <link>https://news.example/bad-date</link>
  <guid>urn:item:3001</guid>
  <pubDate>not-a-date-at-all</pubDate>
</item>
</channel></rss>
"""

RSS_RELATIVE_LINK = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Relative</title>
<item>
  <title>Relative link item</title>
  <link>/articles/relative-link</link>
  <guid>urn:item:4001</guid>
</item>
</channel></rss>
"""

RSS_DANGEROUS_LINKS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Evil Links</title>
<item><title>credentials</title><link>https://user:pass@news.example/steal</link><guid>urn:e:1</guid></item>
<item><title>script</title><link>javascript:alert(1)</link><guid>urn:e:2</guid></item>
<item><title>metadata</title><link>http://169.254.169.254/latest/meta-data/</link><guid>urn:e:3</guid></item>
<item><title>private</title><link>http://192.168.1.10/admin</link><guid>urn:e:4</guid></item>
<item><title>loopback</title><link>http://127.0.0.1:8090/wp-json/</link><guid>urn:e:5</guid></item>
<item><title>no identity at all</title><description>guidless and linkless</description></item>
</channel></rss>
"""

BILLION_LAUGHS = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [
  <!ENTITY lol "lol">
  <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
  <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
]>
<rss version="2.0"><channel><title>&lol3;</title>
<item><title>t</title><link>https://news.example/x</link><guid>urn:bl:1</guid></item>
</channel></rss>
"""

EXTERNAL_ENTITY = b"""<?xml version="1.0"?>
<!DOCTYPE rss [
  <!ENTITY secret SYSTEM "file:///etc/passwd">
]>
<rss version="2.0"><channel><title>&secret;</title></channel></rss>
"""

TRUNCATED_XML = b'<?xml version="1.0"?><rss version="2.0"><channel><title>Cut'


def test_parses_rss_2_0_with_guid_link_title_and_tz_date():
    entries = parse_feed(RSS_2_0, base_url=BASE)

    assert len(entries) == 2
    first = entries[0]
    assert first.guid == "urn:item:1001"
    assert first.link == "https://news.example/copper-rally"
    assert first.title == "Copper rally continues"
    assert first.summary == "Short summary of copper rally."
    # 08:00 به وقت +03:30 برابر 04:30 UTC است؛ تاریخ همیشه UTC آگاه ذخیره می‌شود.
    assert first.published_at is not None
    assert first.published_at.tzinfo is not None
    assert first.published_at.isoformat().startswith("2026-12-01T04:30:00")
    assert entry_identity_key(guid=first.guid, link=first.link) == "guid:urn:item:1001"


def test_parses_atom_1_0_entries_without_promoting_updated():
    entries = parse_feed(ATOM_1_0, base_url=BASE)

    assert len(entries) == 1
    entry = entries[0]
    assert entry.guid == "urn:uuid:1225c695-cfb8-4ebb-aaaa-80da344efa6a"
    assert entry.link == "https://wire.example/nickel-2026"
    # این fixture فقط updated دارد؛ updated نباید published_at شود.
    assert entry.published_at is None


def test_parses_rss_with_xml_namespaces_without_promoting_updated():
    entries = parse_feed(RSS_NAMESPACED, base_url=BASE)

    assert len(entries) == 1
    assert entries[0].link == "https://news.example/aluminium"
    # dc:date در feedparser به updated_parsed می‌رود؛ بدون pubDate،
    # published_at باید None بماند.
    assert entries[0].published_at is None


def test_entry_without_guid_uses_normalized_link_as_identity():
    entries = parse_feed(RSS_NO_GUID, base_url=BASE)

    assert len(entries) == 1
    assert entries[0].guid is None
    assert entry_identity_key(guid=None, link=entries[0].link) == (
        "link:https://news.example/lead-steady"
    )


def test_long_identity_value_is_hashed_not_truncated():
    long_guid = "urn:very-long:" + "a" * 3000
    key = entry_identity_key(guid=long_guid, link=None)

    assert key.startswith("guid:sha256:")
    assert len(key) < 100
    # دو مقدار متفاوت با پیشوند مشترک هرگز یکی تلقی نمی‌شوند.
    other = "urn:very-long:" + "a" * 2999 + "b"
    assert entry_identity_key(guid=other, link=None) != key


def test_parse_feed_truncates_stored_guid_but_keeps_both_entries():
    # کوتاه‌شدن GUID فقط برای ذخیرهٔ ستون است؛ هویت آیتم از مقدار کامل
    # GUID ساخته می‌شود (ادعای dedup در تست سرویس پوشش داده می‌شود).
    shared = "a" * 2048
    feed = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0"><channel><title>T</title>\n'
        "<item><guid>urn:x:" + shared + "1</guid>"
        "<link>https://news.example/one</link></item>\n"
        "<item><guid>urn:x:" + shared + "2</guid>"
        "<link>https://news.example/two</link></item>\n"
        "</channel></rss>\n"
    ).encode("utf-8")

    entries = parse_feed(feed, base_url=BASE)

    assert len(entries) == 2
    # ستون guid به سقف ۲۰۴۸ کوتاه می‌شود؛ مقدار کوتاه‌شده برای هر دو
    # یکسان است ولی کلید هویت از GUID کامل ساخته شده و متمایز می‌ماند.
    assert all(e.guid == ("urn:x:" + shared)[:2048] for e in entries)
    assert len({e.identity_key for e in entries}) == 2


def test_unparseable_body_raises_feed_parse_error():
    with pytest.raises(FeedParseError):
        parse_feed(TRUNCATED_XML, base_url=BASE)
    with pytest.raises(FeedParseError):
        parse_feed(b"", base_url=BASE)
    with pytest.raises(FeedParseError):
        parse_feed(b"\x00\x01\x02\x03garbage", base_url=BASE)


def test_html_page_is_not_a_feed():
    with pytest.raises(FeedParseError):
        parse_feed(b"<html><body><p>not a feed</p></body></html>", base_url=BASE)


def test_empty_but_valid_channel_is_success_with_zero_entries():
    entries = parse_feed(RSS_EMPTY_CHANNEL, base_url=BASE)
    assert entries == ()


def test_entity_expansion_and_external_entities_are_not_processed():
    # هر دو payload باید بدون گسترش entity، بدون خواندن فایل محلی و بدون
    # توقف طولانی، به نتیجهٔ امن برسند؛ نه اطلاعاتی افشا و نه crash.
    entries = parse_feed(BILLION_LAUGHS, base_url=BASE)
    assert len(entries) == 1
    assert entries[0].link == "https://news.example/x"

    with pytest.raises(FeedParseError):
        parse_feed(EXTERNAL_ENTITY, base_url=BASE)


def test_invalid_dates_become_none_without_breaking_entry():
    entries = parse_feed(RSS_BAD_DATE, base_url=BASE)

    assert len(entries) == 1
    assert entries[0].published_at is None
    assert entries[0].link == "https://news.example/bad-date"


def test_relative_links_resolve_against_feed_final_url():
    entries = parse_feed(RSS_RELATIVE_LINK, base_url=BASE)

    assert entries[0].link == "https://news.example/articles/relative-link"


def test_dangerous_or_unidentifiable_entries_are_rejected():
    entries = parse_feed(RSS_DANGEROUS_LINKS, base_url=BASE)

    # همهٔ آیتم‌های لینک‌دار با لینک بی‌خطر نگه داشته می‌شوند ولی لینک
    # مخرب حذف شده؛ آیتم بدون guid و بدون لینک معتبر کلاً رد می‌شود.
    assert len(entries) == 5
    by_guid = {entry.guid: entry for entry in entries}
    assert by_guid["urn:e:1"].link is None  # credentials در URL ممنوع
    assert by_guid["urn:e:2"].link is None  # scheme غیر http(s) ممنوع
    assert by_guid["urn:e:3"].link is None  # IP metadata/link-local ممنوع
    assert by_guid["urn:e:4"].link is None  # IP خصوصی ممنوع
    assert by_guid["urn:e:5"].link is None  # loopback ممنوع


def test_entry_cap_limits_processed_items_per_poll():
    items = "".join(
        f"<item><title>Item {i}</title><guid>urn:cap:{i}</guid>"
        f"<link>https://news.example/item-{i}</link></item>"
        for i in range(MAX_ENTRIES_PER_POLL + 50)
    )
    body = (
        b'<?xml version="1.0"?><rss version="2.0"><channel><title>Big</title>'
        + items.encode()
        + b"</channel></rss>"
    )

    entries = parse_feed(body, base_url=BASE)

    assert len(entries) == MAX_ENTRIES_PER_POLL


def test_identity_key_requires_at_least_one_stable_identifier():
    assert entry_identity_key(guid=None, link=None) is None
    # شناسهٔ خالی یا فقط whitespace به‌عنوان غایب تلقی می‌شود، نه خطا.
    assert entry_identity_key(guid="   ", link=None) is None
    assert entry_identity_key(guid="g", link="https://x.example/a") == "guid:g"
    assert entry_identity_key(guid=None, link="https://x.example/a") == ("link:https://x.example/a")


def test_atom_published_is_not_replaced_by_updated():
    body = b"""<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom"><title>Minerals</title>
    <entry><id>urn:atom:published</id><title>Published story</title>
    <link href="https://wire.example/published"/>
    <published>2026-11-01T09:30:00+03:30</published>
    <updated>2026-12-01T09:30:00Z</updated></entry></feed>
    """

    entry = parse_feed(body, base_url=BASE)[0]

    assert entry.published_at is not None
    assert entry.published_at.tzinfo is not None
    # published با offset به UTC تبدیل می‌شود؛ updated بعدی استفاده نمی‌شود.
    assert entry.published_at.isoformat().startswith("2026-11-01T06:00:00")


def test_rss_pubdate_is_not_replaced_by_namespaced_updated_date():
    body = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>
    <title>RSS dates</title><item><guid>urn:rss:dates</guid>
    <link>https://news.example/dates</link>
    <pubDate>Tue, 01 Dec 2026 08:00:00 +0330</pubDate>
    <dc:date>2026-11-30T10:00:00+00:00</dc:date></item>
    </channel></rss>
    """

    entry = parse_feed(body, base_url=BASE)[0]

    assert entry.published_at is not None
    assert entry.published_at.tzinfo is not None
    assert entry.published_at.isoformat().startswith("2026-12-01T04:30:00")
