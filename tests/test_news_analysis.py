"""Stage 8: deterministic analysis - symbols, categories, scores, direction rules and evidence. Pure; no network."""

import hashlib
import json
from dataclasses import replace

import pytest

from app.news.analysis import (
    BASE_IMPACT,
    CATEGORIES,
    DIRECTIONS,
    DISCLAIMER,
    RULES_VERSION,
    analyze,
    categorize,
)
from app.news.entities import MAX_SYMBOLS, extract
from app.news.parse import parse_feed, parse_okx_announcements
from app.news.sources import SOURCES
from tests.news_helpers import fixture_bytes, fixture_json

OKX = SOURCES["okx_announcements"]
FED = SOURCES["fed_press_all"]
CFTC = SOURCES["cftc_press_general"]
MEDIA = replace(CFTC, id="test_media", publisher="test_media", name="Test media", credibility=70)  # synthetic source


def okx(title, ann_type):
    return analyze(OKX, title=title, summary="", tags={"ann_type": ann_type})


def by_currency(result):
    return {s.currency: s for s in result.symbols}


# ------------------------------------------------------------------ symbols


def test_symbol_match_types_strengths_and_relevance():
    m = {s.currency: s for s in extract("Bitcoin and $SOL rise as BTC-USDT-SWAP and ETH move", "XRP in the summary")}
    assert (m["BTC"].match_type, m["BTC"].strength, m["BTC"].relevance) == ("instrument", 95, 100)  # strongest wins
    assert (m["SOL"].match_type, m["SOL"].relevance) == ("cashtag", 100)
    assert (m["ETH"].match_type, m["ETH"].strength, m["ETH"].relevance) == ("ticker", 70, 80)
    assert (m["XRP"].location, m["XRP"].relevance) == ("summary", 50)


def test_names_longest_match_and_case():
    m = {s.currency for s in extract("Bitcoin Cash forks; ethereum classic too", "")}
    assert m == {"BCH", "ETC"}  # never BTC / ETH from inside the longer names
    assert extract("eth and btc in lower case", "") == []


@pytest.mark.parametrize("title", ["OP rally", "LINK holders", "NEAR the top", "ONE more time", "AI tokens", "GAS fees"])
def test_ambiguous_tickers_are_never_matched_bare(title):
    assert extract(title, "") == []


def test_ambiguous_tickers_match_as_cashtag_instrument_or_okx_listing_ticker():
    assert {s.currency for s in extract("$OP and LINK-USDT-SWAP", "")} == {"OP", "LINK"}
    assert {s.currency for s in extract("OKX to list ONE spot trading", "", exchange_listing=True)} == {"ONE"}
    assert extract("OKX to list ONE spot trading", "") == []


def test_okx_listing_tickers_skip_stopwords_and_pairs_take_the_base():
    m = extract("OKX to delist DORA, ICX and ELF spot trading pairs - OKX INC. USD", "", exchange_listing=True)
    assert {s.currency for s in m} == {"DORA", "ICX", "ELF"}
    assert [s.currency for s in extract("OKX will launch GRVT/USD for spot trading", "", exchange_listing=True)] == ["GRVT"]


def test_symbol_count_is_capped():
    title = "OKX to delist " + ", ".join(f"TK{i:02d}" for i in range(30))
    assert len(extract(title, "", exchange_listing=True)) == MAX_SYMBOLS


# ------------------------------------------------------------------ categories


@pytest.mark.parametrize("ann_type,category", [("announcements-new-listings", "listing"),
                                               ("announcements-delistings", "delisting"),
                                               ("announcements-api", "exchange_operations"),
                                               ("trading-updates-us-aus", "exchange_operations")])
def test_okx_announcement_type_is_a_fact(ann_type, category):
    r = okx("Anything at all", ann_type)
    assert (r.category, r.category_basis, r.rule_strength) == (category, "okx_announcement_type", 95)
    assert r.evidence[0] == {"basis": "okx_announcement_type", "category": category, "value": ann_type}


def test_feed_scope_and_publisher_tags_are_facts():
    r = analyze(SOURCES["fed_press_monetary"], title="Minutes of the Board's meetings", summary="", tags={})
    assert (r.category, r.category_basis, r.rule_strength) == ("macro_policy", "source_feed", 90)
    r = analyze(FED, title="Board announces winners", summary="", tags={"categories": ["Other Announcements"]})
    assert (r.category, r.category_basis) == ("other", "source_category")
    r = analyze(FED, title="x", summary="", tags={"categories": ["Enforcement Actions"]})
    assert r.category == "regulation_enforcement"


def test_keyword_rules_precedence_and_strength():
    assert categorize(CFTC, "Exchange hacked; withdrawals suspended", "", {})[:3] == ("security_incident", "keyword_rule", 70)
    assert categorize(CFTC, "CFTC Charges Firm in Fraud Scheme", "", {})[:3] == ("regulation_enforcement", "keyword_rule", 90)
    assert categorize(CFTC, "CFTC Announces Agenda", "a new final rule", {})[:3] == ("regulation_policy", "keyword_rule", 55)
    assert categorize(CFTC, "CFTC Issues Interpretation", "", {})[:3] == ("other", "default", 30)
    unknown_okx = okx("Notice: OKX WebSocket maintenance", "announcements-something-new")
    assert (unknown_okx.category, unknown_okx.category_basis) == ("exchange_operations", "keyword_rule")


# ------------------------------------------------------------------ scores


def _all_fixture_analyses():
    out = []
    page = fixture_json("news_okx_announcements_page1.json")["data"][0]
    for e in parse_okx_announcements(page).entries:
        out.append(analyze(OKX, title=e.title, summary="", tags={"ann_type": e.extra["ann_type"]}))
    for sid, name in (("fed_press_all", "news_fed_press_all.xml"), ("fed_press_monetary", "news_fed_press_monetary.xml"),
                      ("cftc_press_general", "news_cftc_press_general.xml"),
                      ("cftc_press_enforcement", "news_cftc_press_enforcement.xml")):
        for e in parse_feed(fixture_bytes(name)).entries:
            out.append(analyze(SOURCES[sid], title=e.title.strip(), summary=e.summary or "",
                               tags={"categories": list(e.categories)}))
    return out


def test_every_score_is_an_integer_in_0_100_and_follows_its_formula():
    for r in _all_fixture_analyses():
        for value in (r.rule_strength, r.credibility, r.base_impact, r.confidence, r.relevance, r.market_relevance):
            assert isinstance(value, int) and 0 <= value <= 100
        assert r.base_impact == round(BASE_IMPACT[r.category] * r.credibility / 100)
        assert r.confidence == round(r.rule_strength * r.credibility / 100)
        assert r.category in CATEGORIES and r.rules_version == RULES_VERSION
        for s in r.symbols:
            assert 0 <= s.confidence <= 100 and 0 <= s.relevance <= 100 and s.direction in DIRECTIONS
            assert s.direction_confidence is None if s.direction == "unknown" else s.direction_confidence <= 70


def test_market_wide_relevance():
    macro = analyze(SOURCES["fed_press_monetary"], title="Federal Reserve issues FOMC statement", summary="", tags={})
    assert (macro.market_wide, macro.market_relevance, macro.relevance) == (True, 40, 40)
    crypto_rule = analyze(CFTC, title="CFTC Staff Issues Advisory Concerning the Use of Crypto Assets", summary="", tags={})
    assert (crypto_rule.market_wide, crypto_rule.relevance) == (True, 60)
    plain = analyze(CFTC, title="CFTC Publishes Final Rule on Data Reporting", summary="", tags={})
    assert (plain.market_wide, plain.relevance) == (False, 15)
    ops = okx("OKX WebSocket Port 8443 Discontinuation Announcement", "announcements-api")
    assert (ops.market_wide, ops.relevance) == (True, 50)


def test_analysis_is_deterministic_golden():
    digest = hashlib.sha256(json.dumps([
        [r.category, r.category_basis, r.rule_strength, r.base_impact, r.confidence, r.relevance, r.market_wide,
         r.market_relevance, r.evidence, r.explanation, [s.as_dict() for s in r.symbols]]
        for r in _all_fixture_analyses()], sort_keys=True).encode()).hexdigest()
    assert digest == GOLDEN, f"rules output changed: bump RULES_VERSION and regenerate ({digest})"


GOLDEN = "1b85ad60dc9122e230edd8e3f4ccf23bde2197b47ddc0ccafca6e5bcbe2c41fe"


# ------------------------------------------------------------------ direction


def test_listing_and_delisting_rules():
    listing = by_currency(okx("OKX will launch GRVT/USD for spot trading", "announcements-new-listings"))["GRVT"]
    assert listing.direction == "bullish" and listing.direction_basis.startswith("rule listing:")
    assert DISCLAIMER in listing.direction_basis and listing.direction_confidence == 70
    delist = by_currency(okx("OKX to delist DORA, ICX and ELF spot trading pairs", "announcements-delistings"))
    assert {c: s.direction for c, s in delist.items()} == {"DORA": "bearish", "ICX": "bearish", "ELF": "bearish"}


def test_a_listing_type_without_a_listing_phrase_stays_unknown():
    s = by_currency(okx("OKX to support VELODROME crypto migration", "announcements-new-listings"))["VELODROME"]
    assert (s.direction, s.direction_basis, s.direction_confidence) == ("unknown", None, None)


def test_conflicting_phrases_are_mixed():
    s = by_currency(okx("OKX to list ABC and delist XYZ spot trading pairs", "announcements-new-listings"))
    assert {s["ABC"].direction, s["XYZ"].direction} == {"mixed"} and "both" in s["ABC"].direction_basis


@pytest.mark.parametrize("title,direction", [("SEC approves spot $ETH ETF", "bullish"),
                                             ("SEC rejects spot $ETH ETF filing", "bearish"),
                                             ("SEC approves one and denies another $ETH ETF", "mixed"),
                                             ("Spot $ETH ETF decision delayed", "unknown")])
def test_etf_rules(title, direction):
    assert by_currency(analyze(MEDIA, title=title, summary="", tags={}))["ETH"].direction == direction


def test_security_incident_names_the_asset_bearish():
    s = by_currency(analyze(MEDIA, title="Protocol exploited: $SOL bridge drained", summary="", tags={}))["SOL"]
    assert s.direction == "bearish" and s.direction_basis.startswith("rule security_incident")


@pytest.mark.parametrize("title", ["Bitcoin surges to a record as traders cheer", "$ETH crashes on weak demand",
                                   "Strong week for bitcoin", "Bitcoin outlook is very bullish, analysts say"])
def test_adjectives_never_set_a_direction(title):
    r = analyze(MEDIA, title=title, summary="", tags={})
    assert all(s.direction == "unknown" for s in r.symbols) and r.symbols


def test_macro_is_unknown_and_operations_are_neutral():
    macro = analyze(SOURCES["fed_press_monetary"], title="FOMC statement: bitcoin markets watch rates", summary="",
                    tags={})
    assert by_currency(macro)["BTC"].direction == "unknown"
    ops = by_currency(okx("Notice: Fee Update for USDT-USD — Effective July 13, 2026", "trading-updates-us-aus"))
    assert ops["USDT"].direction == "neutral" and "no conventional price association" in ops["USDT"].direction_basis


def test_symbols_only_in_the_summary_get_no_direction():
    r = analyze(MEDIA, title="Exchange news", summary="OKX will list $ABC tomorrow", tags={})
    assert by_currency(r)["ABC"].direction == "unknown"


def test_explanations_carry_the_disclaimer_and_no_trading_vocabulary():
    for r in _all_fixture_analyses():
        assert DISCLAIMER in r.explanation
        text = (r.explanation + json.dumps(r.evidence)).lower()
        assert not any(word in text for word in ("buy", "sell", "bullish", "bearish", "go long", "go short"))
