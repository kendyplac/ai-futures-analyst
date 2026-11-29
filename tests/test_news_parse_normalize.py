"""Stage 8: feed / OKX parsing and normalisation. REAL recorded fixtures + synthetic hostile inputs; no network."""

from datetime import UTC, datetime, timedelta

import pytest

from app.news.normalize import (
    CLOCK_SKEW,
    InvalidEntry,
    canonical_url,
    clean_text,
    effective_time,
    item_id,
    normalize,
    parse_epoch_ms,
    parse_timestamp,
    safe_url,
    title_fingerprint,
)
from app.news.parse import (
    FeedFormatError,
    parse_feed,
    parse_okx_announcements,
    parse_okx_status,
)
from tests.news_helpers import STATUS_EVENT, fixture_bytes, fixture_json

# ------------------------------------------------------------------ RSS (real recorded feeds)


@pytest.mark.parametrize("name,count", [("news_fed_press_all.xml", 20), ("news_fed_press_monetary.xml", 15),
                                        ("news_cftc_press_general.xml", 10), ("news_cftc_press_enforcement.xml", 10)])
def test_real_rss_feeds_parse_completely(name, count):
    feed = parse_feed(fixture_bytes(name))
    assert len(feed.entries) == count and feed.invalid == 0
    assert all(e.title and e.link and e.guid and parse_timestamp(e.published) for e in feed.entries)


@pytest.mark.parametrize("name", ["news_fed_press_all.xml", "news_fed_press_monetary.xml",
                                  "news_cftc_press_general.xml", "news_cftc_press_enforcement.xml"])
def test_official_feeds_have_one_unique_guid_per_release_equal_to_its_url(name):
    entries = parse_feed(fixture_bytes(name)).entries
    assert len({e.guid for e in entries}) == len(entries) and all(e.guid == e.link for e in entries)


def test_a_release_listed_in_both_fed_feeds_has_the_same_guid():
    every = {e.guid for e in parse_feed(fixture_bytes("news_fed_press_all.xml")).entries}
    monetary = {e.guid for e in parse_feed(fixture_bytes("news_fed_press_monetary.xml")).entries}
    assert len(every & monetary) == 6  # recorded: six monetary-policy releases appear in both feeds


def test_rss_fields_and_publisher_categories():
    first = parse_feed(fixture_bytes("news_fed_press_all.xml")).entries[0]
    assert first.categories == ("Banking and Consumer Regulatory Policy",)
    assert parse_timestamp(first.published) == datetime(2026, 11, 25, 20, 0, tzinfo=UTC)
    cftc = parse_feed(fixture_bytes("news_cftc_press_general.xml")).entries[0]
    assert cftc.summary is None and cftc.guid == cftc.link  # headline-only feed


def test_atom_is_supported():
    body = b"""<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom"><title>t</title>
      <entry><title>Bitcoin &amp; <b>markets</b></title><id>urn:x:1</id>
        <link rel="self" href="https://ex.org/self"/><link rel="alternate" href="https://ex.org/post?utm_source=rss"/>
        <published>2026-11-20T10:00:00Z</published><updated>2026-11-21T10:00:00+02:00</updated>
        <summary type="html">&lt;p&gt;Short &lt;script&gt;x()&lt;/script&gt;text&lt;/p&gt;</summary>
        <category term="crypto"/></entry></feed>"""
    [e] = parse_feed(body).entries
    assert (e.guid, e.link, e.categories) == ("urn:x:1", "https://ex.org/post?utm_source=rss", ("crypto",))
    assert parse_timestamp(e.updated) == datetime(2026, 11, 21, 8, 0, tzinfo=UTC)
    assert clean_text(e.summary, 500) == "Short text"


@pytest.mark.parametrize("body,reason", [
    (b"<rss><channel><item><title>x</title></item>", "malformed"),
    (b"not xml at all", "malformed"),
    (b"<rss version='2.0'></rss>", "without a channel"),
    (b"<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'></rdf:RDF>", "unsupported feed format"),
    (b"<html><body>error page</body></html>", "unsupported feed format"),
])
def test_malformed_or_unsupported_feeds_are_format_errors(body, reason):
    with pytest.raises(FeedFormatError, match=reason):
        parse_feed(body)


@pytest.mark.parametrize("body", [
    # entity expansion ("billion laughs")
    b"""<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;">
       <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;">]><rss><channel><item><title>&lol3;</title></item></channel></rss>""",
    # external entity (file disclosure)
    b"""<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]>
       <rss><channel><item><title>&x;</title></item></channel></rss>""",
    # external DTD retrieval
    b"""<?xml version="1.0"?><!DOCTYPE rss SYSTEM "http://attacker.example/x.dtd"><rss><channel/></rss>""",
])
def test_xml_entity_and_dtd_attacks_are_refused_not_expanded(body):
    with pytest.raises(FeedFormatError, match="forbidden XML construct"):
        parse_feed(body)


# ------------------------------------------------------------------ OKX JSON (real recorded responses)


def test_real_okx_announcements_page():
    page = fixture_json("news_okx_announcements_page1.json")["data"][0]
    feed = parse_okx_announcements(page)
    assert len(feed.entries) == 20 and feed.invalid == 0 and feed.total_pages == 7
    first = feed.entries[0]
    assert first.link.startswith("https://www.okx.com/") and parse_epoch_ms(first.published) is not None
    assert first.extra["ann_type"] == "announcements-new-listings"


def test_okx_rows_missing_fields_are_counted_not_used():
    page = {"details": [{"title": "x", "url": "https://www.okx.com/a"}, "not a row",
                        {"title": "", "url": "https://www.okx.com/b", "pTime": "1"},
                        {"title": "ok", "url": "https://www.okx.com/c", "pTime": "1790000000000"}], "totalPage": "x"}
    feed = parse_okx_announcements(page)
    assert (len(feed.entries), feed.invalid, feed.total_pages) == (1, 3, None)


def test_okx_status_rows():
    assert parse_okx_status(fixture_json("news_okx_system_status.json")["data"]).entries == []  # real: none scheduled
    demo = {**STATUS_EVENT, "env": "2"}
    feed = parse_okx_status([STATUS_EVENT, demo, {"title": "no begin"}, "bad"])
    assert len(feed.entries) == 1 and feed.invalid == 2  # the demo-trading event is skipped, not invalid
    assert feed.entries[0].extra["serviceType"] == "8"


# ------------------------------------------------------------------ text, URLs, timestamps


def test_clean_text_strips_markup_controls_and_caps_length():
    raw = "<p>Fed&#39;s <b>rate</b>\u202e decision</p><script>alert(1)</script><style>p{}</style>\x00\x07 now"
    assert clean_text(raw, 500) == "Fed's rate decision now"
    long = clean_text("word " * 200, 50)
    assert len(long) <= 50 and long.endswith("…")
    assert clean_text(None, 10) == "" and clean_text("   ", 10) == ""


@pytest.mark.parametrize("url", ["javascript:alert(1)", "data:text/html,x", "ftp://x.org/f", "https://user:pw@x.org/",
                                 "https:///nohost", "https://x.org/a b", "https://x.org/\x00", "//x.org/rel",
                                 "https://x.org:99999/", "https://x.org/" + "a" * 2100, "", None])
def test_unsafe_or_invalid_urls_are_rejected(url):
    assert safe_url(url) is None


def test_canonical_url():
    assert canonical_url("HTTP://WWW.Example.org:80/Path/?utm_source=x&b=2&a=1&fbclid=z#frag") == \
        "https://www.example.org/Path?a=1&b=2"
    assert canonical_url("https://x.org/") == "https://x.org/"
    assert canonical_url("https://x.org:8443/p") == "https://x.org:8443/p"


@pytest.mark.parametrize("raw,expected", [
    ("Wed, 25 Nov 2026 20:00:00 GMT", datetime(2026, 11, 25, 20, 0, tzinfo=UTC)),
    ("Mon, 23 Nov 2026 22:00:00 +0000", datetime(2026, 11, 23, 22, 0, tzinfo=UTC)),
    ("2026-11-20T10:00:00+02:00", datetime(2026, 11, 20, 8, 0, tzinfo=UTC)),
    ("2026-11-20T10:00:00Z", datetime(2026, 11, 20, 10, 0, tzinfo=UTC)),
    ("2026-11-20T10:00:00", None),  # no timezone: never guessed
    ("Wed, 25 Nov 2026 20:00:00 -0000", None),  # RFC 822 "unknown zone"
    ("1890-01-01T00:00:00Z", None), ("2200-01-01T00:00:00Z", None), ("yesterday", None), ("", None), (None, None),
])
def test_timestamps(raw, expected):
    assert parse_timestamp(raw) == expected


def test_epoch_milliseconds():
    assert parse_epoch_ms("1792751410619") == datetime(2026, 10, 23, 10, 30, 10, 619000, tzinfo=UTC)
    assert all(parse_epoch_ms(v) is None for v in (None, True, "", "abc", "-5", "1" * 20, "1"))  # 1 ms: before 2000


def test_effective_time_is_never_later_than_first_sight():
    seen = datetime(2026, 11, 29, 12, tzinfo=UTC)
    assert effective_time(None, seen) == (seen, "missing")
    assert effective_time(seen - timedelta(hours=3), seen) == (seen - timedelta(hours=3), "source")
    assert effective_time(seen + CLOCK_SKEW, seen) == (seen, "source")  # within the skew: clipped to first sight
    assert effective_time(seen + CLOCK_SKEW + timedelta(seconds=1), seen) == (seen, "future")


def test_item_ids():
    t = datetime(2026, 11, 1, tzinfo=UTC)
    assert item_id("guid", guid="g1", link="https://x/1", published=None, extra={}) == "g1"
    assert item_id("guid", guid=None, link="https://x/1", published=None, extra={}) == "https://x/1"
    with pytest.raises(InvalidEntry, match="no guid and no link"):
        item_id("guid", guid="  ", link=None, published=t, extra={})
    assert item_id("okx_status", guid=None, link=None, published=None,
                   extra={"system": "unified", "serviceType": "8", "begin": "B"}) == "unified|8|B"
    with pytest.raises(InvalidEntry):
        item_id("okx_status", guid=None, link=None, published=None, extra={})
    assert item_id("url", guid=None, link="https://x/" + "a" * 300, published=None, extra={}).startswith("sha256:")


def test_normalize_validates_and_fingerprints():
    base = {"link": "https://www.cftc.gov/PressRoom/PressReleases/1", "guid": None, "published": None, "updated": None,
            "tags": {}, "summary_max_chars": 500}
    item = normalize("cftc_press_general", "guid", title="  CFTC   Charges Firm  ", summary="CFTC Charges Firm", **base)
    assert item.title == "CFTC Charges Firm" and item.summary == ""  # a summary repeating the title is dropped
    assert item.title_fingerprint == title_fingerprint("cftc charges, firm!")
    with pytest.raises(InvalidEntry, match="no title"):
        normalize("cftc_press_general", "guid", title="<b> </b>", summary="", **base)
    with pytest.raises(InvalidEntry, match="unsafe url"):
        normalize("cftc_press_general", "guid", title="x", summary="", **{**base, "link": "javascript:alert(1)"})
