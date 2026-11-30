"""Stage 9: parsing of the REAL recorded Fed responses, normalisation (names, identity, US Eastern -> UTC across
DST changes) and the taxonomy rules. Pure functions: no database, no network."""

from datetime import UTC, date, datetime, time

import pytest

from app.macro.analysis import (
    CATEGORIES,
    CATEGORY_RELEVANCE,
    IMPORTANCE,
    RULES,
    RULES_VERSION,
    classify,
)
from app.macro.normalize import (
    canonical,
    clean_title,
    html_to_text,
    local_to_utc,
    normalize_calendar,
)
from app.macro.parse import (
    CalendarEntry,
    RateChange,
    SourceFormatError,
    parse_calendar,
    parse_openmarket,
    parse_time,
)
from app.macro.sources import FED_TIMEZONE, SOURCES
from tests.macro_helpers import calendar_body, fixture_bytes, openmarket_body, row

ET = FED_TIMEZONE


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


# ------------------------------------------------------------------ calendar parsing


def test_the_recorded_calendar_parses_with_its_byte_order_mark_and_day_lists():
    body = fixture_bytes("macro_fed_calendar_2026.json")
    assert body.startswith(b"\xef\xbb\xbf")
    parsed = parse_calendar(body)
    assert len(parsed.entries) == 896 and dict(parsed.invalid) == {"no month": 3}  # undated legacy rows skipped
    cp = [e for e in parsed.entries if e.title == "CP - Commercial Paper" and e.local_date.month == 1]
    assert len(cp) > 15 and len({e.local_date for e in cp}) == len(cp)  # one row per month -> one entry per day
    meeting = next(e for e in parsed.entries if e.title == "FOMC Meeting" and e.local_date == date(2026, 12, 9))
    assert meeting.local_time == time(14, 0) and meeting.event_type == "FOMC"
    assert sum(e.local_time is None for e in parsed.entries) == 23  # holidays and G.20 list no time


@pytest.mark.parametrize("text,expected", [("2:00 p.m.", time(14, 0)), ("9:15 a.m.", time(9, 15)),
                                           ("12:00 p.m.", time(12, 0)), ("12:30 a.m.", time(0, 30)),
                                           ("4:30 PM", time(16, 30)), ("", None), ("  ", None)])
def test_times(text, expected):
    assert parse_time(text) == expected


@pytest.mark.parametrize("text", ["13:00 p.m.", "2:60 p.m.", "noon", "14:00", "0:30 a.m."])
def test_unreadable_times_raise(text):
    with pytest.raises(ValueError):
        parse_time(text)


def test_invalid_rows_are_counted_by_reason_and_skipped():
    body = calendar_body([row("Good", "2026-12", "1, 3"), row("", "2026-12", "1"), row("No month", "", "1"),
                          row("Feb 30", "2026-02", "30"), row("Month 13", "2026-13", "1"),
                          row("Bad time", "2026-12", "1", "half past two"), row("No days", "2026-12", ""),
                          row("Text day", "2026-12", "first"), {}, "not a row"])
    parsed = parse_calendar(body)
    assert [(e.title, e.local_date.day) for e in parsed.entries] == [("Good", 1), ("Good", 3)]
    assert dict(parsed.invalid) == {"no title": 1, "no month": 1, "impossible day": 3, "impossible month": 1,
                                    "unreadable time": 1, "empty row": 2}


def test_a_repeated_day_in_a_list_is_one_entry():
    parsed = parse_calendar(calendar_body([row("H.15 - Selected Interest Rates", "2026-12", "1, 1, 2")]))
    assert [e.local_date.day for e in parsed.entries] == [1, 2]


@pytest.mark.parametrize("body", [b"<html>not json</html>", b"\xff\xfe\x00", b'{"announcement": []}', b"[]",
                                  b'{"events": {}}'])
def test_a_response_in_another_format_is_refused(body):
    with pytest.raises(SourceFormatError):
        parse_calendar(body)


def test_an_oversized_row_count_is_refused(monkeypatch):
    import app.macro.parse as parse_mod

    monkeypatch.setattr(parse_mod, "MAX_ROWS", 2)
    with pytest.raises(SourceFormatError):
        parse_calendar(calendar_body([row("A", "2026-12", "1")] * 3))


# ------------------------------------------------------------------ rate page parsing


def test_the_recorded_rate_page_parses_every_change():
    changes, invalid = parse_openmarket(fixture_bytes("macro_fed_openmarket.htm"))
    assert len(changes) == 60 and dict(invalid) == {}
    assert changes == sorted(changes, key=lambda c: c.effective_date)
    assert changes[-1] == RateChange(date(2026, 9, 17), 25, 0, "3.75-4.00") and changes[-1].change_bp == 25
    by_date = {c.effective_date: c for c in changes}
    assert by_date[date(2025, 12, 11)].change_bp == -25 and by_date[date(2025, 12, 11)].level == "3.50-3.75"
    assert by_date[date(2020, 3, 4)].level == "1.00-1.25"  # footnote mark dropped ("March 4*")
    dec_2008 = by_date[date(2008, 12, 16)]  # decrease published as the range "75-100": not one number
    assert (dec_2008.decrease_bp, dec_2008.change_bp, dec_2008.level) == (None, None, "0.00-0.25")
    assert by_date[date(2006, 6, 29)] == RateChange(date(2006, 6, 29), 25, 0, "5.25")  # "..." = no change


def test_rate_rows_that_cannot_be_read_are_counted():
    body = openmarket_body({2026: [("September 17", "25", "0", "3.75-4.00"), ("Sept 99", "0", "25", "1.00"),
                                   ("June 1", "abc", "0", "1.00"), ("June 2", "0", "25", "4.00-3.75"),
                                   ("June 3", "0", "25", "n/a")]})
    changes, invalid = parse_openmarket(body)
    assert [c.effective_date for c in changes] == [date(2026, 9, 17)] and dict(invalid) == {"unreadable row": 4}


def test_a_page_without_rate_rows_is_refused():
    with pytest.raises(SourceFormatError):
        parse_openmarket(b"<html><body><h4>2026</h4><p>moved</p></body></html>")
    changes, invalid = parse_openmarket(
        b"<table><tr><td>May 1</td><td>25</td><td>0</td><td>1.00</td></tr></table>"
        b"<h4>2026</h4><table><tr><td>May 2</td><td>25</td><td>0</td><td>1.25</td></tr></table>")
    assert len(changes) == 1 and dict(invalid) == {"row without a year": 1}


# ------------------------------------------------------------------ normalisation


@pytest.mark.parametrize("title,kind,name,key,meta", [
    ("FOMC meeting", "FOMC", "FOMC Meeting", "fomc meeting", {}),
    (" FOMC Minutes ", "Board", "FOMC Minutes", "fomc minutes", {}),
    ("CP- Commercial Paper", "Stat", "CP - Commercial Paper", "CP", {"release_code": "CP"}),
    ("Commercial Paper", "Stat", "CP - Commercial Paper", "CP", {"release_code": "CP"}),
    ("H.4.1 - Factors Affecting Rerserve Balances", "Stat", "H.4.1 - Factors Affecting Reserve Balances", "H.4.1",
     {"release_code": "H.4.1"}),
    ("H.6 - Money Stock and Debt Measures", "Stat", "H.6 - Money Stock Measures", "H.6", {"release_code": "H.6"}),
    ("Q.9 - A New Release", "Stat", "Q.9 - A New Release", "Q.9", {"release_code": "Q.9"}),
    ("Speech--Chairman Jerome H. Powell", "Speeches", "Speech - Chair Jerome H. Powell",
     "speech - chair jerome h. powell", {"speaker_role": "chair", "speaker": "Jerome H. Powell"}),
    ("Testimony -- Vice Chairman for Supervision Randal K. Quarles", "Testimony",
     "Testimony - Vice Chair for Supervision Randal K. Quarles", None, {"speaker_role": "vice_chair_supervision"}),
    ("Discussion - Vice Chair Philip N. Jefferson", "Speeches", "Discussion - Vice Chair Philip N. Jefferson", None,
     {"speaker_role": "vice_chair"}),
    ("Speech -  Governor Michael S. Barr", "Speeches", "Speech - Governor Michael S. Barr", None,
     {"speaker_role": "governor"}),
    ("Testimony - Mark Van Der Weide, General Counsel", "Testimony", "Testimony - Mark Van Der Weide, General Counsel",
     None, {"speaker_role": "other"}),
    ("Speech", "Speeches", "Speech", "speech", {"remarks": "speech"}),
    ("Holiday - New Year&#39;s Day", "Other", "Holiday - New Year's Day", "holiday - new year's day", {"holiday": True}),
    ("Charge-Off and Delinquency Rates on Loans and Leases at Commercial Banks", "Stat",
     "Charge-Off and Delinquency Rates on Loans and Leases at Commercial Banks", None, {}),
])
def test_canonical_names(title, kind, name, key, meta):
    got_name, got_key, got_meta = canonical(clean_title(title), kind)
    assert got_name == name and got_meta["fed_type"] == kind
    assert got_key == (key if key is not None else name.lower())
    assert meta.items() <= got_meta.items()


def test_descriptions_are_plain_text_and_escaped_tags_stay_text():
    raw = "&lt;p&gt;Two-day meeting, December 8 - 9&lt;/p&gt;&#10;&#10;&lt;p&gt;Press Conference&lt;/p&gt;"
    assert html_to_text(raw) == "Two-day meeting, December 8 - 9 Press Conference"
    assert html_to_text("&amp;lt;script&amp;gt;x") == "&lt;script&gt;x"  # decoded once only
    assert len(html_to_text("a " * 5000)) == 2000


@pytest.mark.parametrize("day,at,expected", [
    (date(2026, 9, 16), time(14, 0), utc(2026, 9, 16, 18, 0)),  # EDT (UTC-4)
    (date(2026, 12, 9), time(14, 0), utc(2026, 12, 9, 19, 0)),  # EST (UTC-5)
    (date(2026, 3, 7), time(10, 0), utc(2026, 3, 7, 15, 0)),  # the day before the spring change: EST
    (date(2026, 3, 8), time(10, 0), utc(2026, 3, 8, 14, 0)),  # spring change day (02:00 -> 03:00): EDT
    (date(2026, 10, 31), time(10, 0), utc(2026, 10, 31, 14, 0)),  # the day before the autumn change: EDT
    (date(2026, 11, 1), time(10, 0), utc(2026, 11, 1, 15, 0)),  # autumn change day (02:00 -> 01:00): EST
    (date(2026, 11, 1), time(1, 30), utc(2026, 11, 1, 5, 30)),  # the repeated hour: first occurrence (EDT)
    (date(2026, 12, 25), None, utc(2026, 12, 25, 5, 0)),  # date only: local midnight, EST
    (date(2026, 7, 3), None, utc(2026, 7, 3, 4, 0)),  # date only: local midnight, EDT
])
def test_eastern_time_to_utc_across_dst(day, at, expected):
    from zoneinfo import ZoneInfo

    got, text = local_to_utc(day, at, ZoneInfo(ET))
    assert got == expected and got.tzinfo == UTC
    assert text == (f"{day.isoformat()}T{at.strftime('%H:%M')}" if at else day.isoformat())


def test_the_recorded_calendar_normalises_with_unique_stable_keys():
    parsed = parse_calendar(fixture_bytes("macro_fed_calendar_2026.json"))
    events, invalid = normalize_calendar(parsed.entries, ET)
    again, _ = normalize_calendar(list(reversed(parsed.entries)), ET)
    assert len(events) == 896 and not invalid and len({e.event_key for e in events}) == 896
    assert [e.event_key for e in events] == [e.event_key for e in again]  # independent of the response order
    assert events == sorted(events, key=lambda e: (e.scheduled_at, e.event_key))
    meeting = next(e for e in events if e.event_key == "US|fomc meeting|2026-12-09|1")
    assert (meeting.name, meeting.scheduled_at, meeting.scheduled_local, meeting.time_known) == (
        "FOMC Meeting", utc(2026, 12, 9, 19, 0), "2026-12-09T14:00", True)
    assert meeting.description == "Two-day meeting, December 8 - 9 Press Conference"
    assert (meeting.country, meeting.original_timezone, meeting.meta["fed_type"]) == ("US", ET, "FOMC")
    holiday = next(e for e in events if e.name == "Holiday - Christmas Day")
    assert not holiday.time_known and holiday.scheduled_local == "2026-12-25"


def test_same_name_entries_on_one_day_are_numbered_in_time_order():
    entries = [CalendarEntry("Speech - Governor A B", "Speeches", date(2026, 12, 1), at, "", "", None)
               for at in (time(15, 0), time(9, 0))]
    events, _ = normalize_calendar(entries, ET)
    assert [(e.event_key.rsplit("|", 1)[1], e.scheduled_local) for e in events] == [
        ("1", "2026-12-01T09:00"), ("2", "2026-12-01T15:00")]


def test_a_verbatim_repeat_is_one_event_but_a_different_time_is_another():
    entry = CalendarEntry("H.10 - Foreign Exchange Rates", "Stat", date(2026, 12, 1), time(16, 15), "", "", None)
    later = CalendarEntry(entry.title, "Stat", entry.local_date, time(17), "", "", None)
    events, invalid = normalize_calendar([entry, entry, later], ET)
    assert [e.event_key for e in events] == ["US|H.10|2026-12-01|1", "US|H.10|2026-12-01|2"]
    assert dict(invalid) == {"duplicate entry": 1}


def test_status_is_read_from_the_title_only():
    def status(title, description=""):
        events, _ = normalize_calendar([CalendarEntry(title, "Speeches", date(2026, 12, 1), time(9), description,
                                                      "", None)], ET)
        return events[0].source_status

    assert status("Speech - Governor A B (Cancelled)") == "cancelled"
    assert status("Speech - Governor A B - canceled") == "cancelled"
    assert status("Open Board Meeting - Postponed") == "postponed"
    assert status("Speech - Governor A B", "Why the recovery was cancelled, postponed and delayed") is None


def test_a_very_long_name_keeps_a_bounded_unique_key():
    long_a, long_b = "x" * 300 + "a", "x" * 300 + "b"
    events, _ = normalize_calendar([CalendarEntry(t, "Other", date(2026, 12, 1), None, "", "", None)
                                    for t in (long_a, long_b)], ET)
    keys = {e.event_key for e in events}
    assert len(keys) == 2 and all(len(k) <= 255 for k in keys) and all(len(e.name) <= 255 for e in events)


# ------------------------------------------------------------------ taxonomy


@pytest.mark.parametrize("title,kind,rule,category,importance,market_wide", [
    ("FOMC Meeting", "FOMC", "fomc_meeting", "monetary_policy", "critical", True),
    ("FOMC Press Conference", "FOMC", "fomc_press_conference", "monetary_policy", "high", True),
    ("FOMC Minutes", "FOMC", "fomc_minutes", "monetary_policy", "high", True),
    ("Testimony - Chairman Kevin Warsh", "Testimony", "chair_remarks", "monetary_policy", "high", True),
    ("Speech - Vice Chair Philip N. Jefferson", "Speeches", "vice_chair_remarks", "monetary_policy", "medium", False),
    ("Speech - Vice Chair for Supervision Michelle W. Bowman", "Speeches", "vice_chair_supervision_remarks",
     "monetary_policy", "medium", False),
    ("Speech - Governor Lisa D. Cook", "Speeches", "governor_remarks", "monetary_policy", "medium", False),
    ("Beige Book", "Beige", "beige_book", "monetary_policy", "medium", False),
    ("Monetary Policy Report", "Testimony", "monetary_policy_report", "monetary_policy", "medium", False),
    ("H.4.1 - Factors Affecting Reserve Balances", "Stat", "release_h41", "monetary_policy", "low", False),
    ("H.15 - Selected Interest Rates", "Stat", "release_h15", "monetary_policy", "low", False),
    ("G.17 - Industrial Production and Capacity Utilization", "Stat", "release_g17", "manufacturing", "medium", False),
    ("G.19 - Consumer Credit", "Stat", "release_g19", "consumer_activity", "low", False),
    ("Senior Loan Officer Opinion Survey on Bank Lending Practices (SLOOS)", "Stat", "sloos", "other", "medium", False),
    ("Holiday - Christmas Day", "Other", "holiday", "other", "low", False),
    ("CP - Commercial Paper", "Stat", "default", "other", "low", False),
    ("Testimony - Randall D. Guynn, Director", "Testimony", "default", "other", "low", False),
    # rules prepared for sources that are not available yet (docs/MACRO.md)
    ("Consumer Price Index", "Stat", "cpi", "inflation", "critical", True),
    ("Employment Situation", "Stat", "employment_situation", "employment", "critical", True),
    ("Personal Income and Outlays", "Stat", "pce", "inflation", "high", True),
    ("Producer Price Index", "Stat", "ppi", "inflation", "high", False),
    ("Gross Domestic Product, Third Estimate", "Stat", "gdp", "growth", "high", True),
    ("Unemployment Insurance Weekly Claims", "Stat", "jobless_claims", "employment", "medium", False),
    ("Jobless Claims", "Stat", "jobless_claims", "employment", "medium", False),
    ("ISM Manufacturing PMI", "Stat", "ism_manufacturing", "manufacturing", "medium", False),
    ("Advance Retail Sales", "Stat", "retail_sales", "consumer_activity", "medium", False),
    ("Monthly Treasury Statement", "Stat", "treasury_statement", "government_fiscal", "low", False),
])
def test_classification_rules(title, kind, rule, category, importance, market_wide):
    name, _, meta = canonical(clean_title(title), kind)
    c = classify(name, meta)
    assert (c.evidence["rule"], c.category, c.importance, c.market_wide) == (rule, category, importance, market_wide)
    assert c.btc_relevance == round(CATEGORY_RELEVANCE[category] * 100) and c.rules_version == RULES_VERSION
    assert c.evidence["basis"] and c.evidence["btc_relevance_basis"].endswith(category)


def test_rules_only_use_declared_categories_and_importances():
    assert set(CATEGORY_RELEVANCE) == set(CATEGORIES)
    assert {r.category for r in RULES} <= set(CATEGORIES) and {r.importance for r in RULES} <= set(IMPORTANCE)
    assert len({r.id for r in RULES}) == len(RULES)
    assert all(0.0 <= w <= 1.0 for w in CATEGORY_RELEVANCE.values())


def test_every_recorded_event_is_classified():
    events, _ = normalize_calendar(parse_calendar(fixture_bytes("macro_fed_calendar_2026.json")).entries, ET)
    counts: dict[str, int] = {}
    for e in events:
        c = classify(e.name, e.meta)
        counts[c.importance] = counts.get(c.importance, 0) + 1
    assert counts["critical"] == 8 and counts["high"] >= 16  # 8 meetings; minutes, press conferences, the Chair
    assert sum(counts.values()) == 896


def test_the_registry_holds_only_the_verified_sources():
    assert set(SOURCES) == {"fed_calendar", "fed_rate_decisions"}
    assert all(s.url.startswith("https://www.federalreserve.gov/") for s in SOURCES.values())
    assert all(s.timezone == ET and s.min_poll_seconds >= 3600 for s in SOURCES.values())
    assert SOURCES["fed_calendar"].content_types == ("json",) and SOURCES["fed_rate_decisions"].content_types == ("html",)
    assert all({"id", "url", "terms", "attribution"} <= set(s.as_dict()) for s in SOURCES.values())
