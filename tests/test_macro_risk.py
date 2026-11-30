"""Stage 9: event risk - windows (half-open phases, DST-length days), status precedence, scores with every
component, levels, aggregation and the fixed "unknown" direction. Pure: no database, no network."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.macro.risk import (
    CONTRACT_VERSION,
    DIRECTION,
    IMPORTANCE_BASE,
    PHASE_WEIGHT,
    EventFacts,
    Window,
    WindowConfig,
    aggregate,
    assess,
    bounds,
    level,
    local_day_minutes,
    parse_window,
    phase,
    status_at,
)
from tests.macro_helpers import settings

ET = "America/New_York"
T = datetime(2026, 12, 9, 19, 0, tzinfo=UTC)  # the FOMC meeting of the recorded calendar, 2:00 p.m. EST
US = timedelta(microseconds=1)


def facts(**kw) -> EventFacts:
    base = {"name": "FOMC Meeting", "importance": "critical", "btc_relevance": 100, "market_wide": True,
            "scheduled_at": T, "time_known": True, "timezone": ET, "listed": True, "source_status": None,
            "first_scheduled_at": T, "values_source": None}
    base.update(kw)
    if "scheduled_at" in kw and "first_scheduled_at" not in kw:
        base["first_scheduled_at"] = kw["scheduled_at"]
    return EventFacts(**base)


WINDOWS = WindowConfig.from_settings(settings())


# ------------------------------------------------------------------ windows


@pytest.mark.parametrize("text,expected", [("240,60,240", Window(240, 60, 240)), (" 0 , 1 , 0 ", Window(0, 1, 0)),
                                           ("10080,10080,10080", Window(10080, 10080, 10080))])
def test_parse_window(text, expected):
    assert parse_window(text) == expected


@pytest.mark.parametrize("text", ["1,2", "1,2,3,4", "a,1,1", "-1,1,1", "1,0,1", "1.5,1,1", "10081,1,1", ""])
def test_parse_window_refuses(text):
    with pytest.raises(ValueError):
        parse_window(text)


def test_window_resolution_from_settings():
    assert WINDOWS.resolve("FOMC Meeting", "critical") == (Window(1440, 120, 720), "event override for 'FOMC Meeting'")
    assert WINDOWS.resolve("FOMC Minutes", "high") == (Window(120, 30, 180), "default window for high importance")
    assert WINDOWS.resolve("Beige Book", "medium")[0] == Window(60, 15, 60)
    assert WINDOWS.resolve("Holiday - Labor Day", "low")[0] == Window(15, 5, 15)
    assert WINDOWS.resolve("CPI", "critical")[0] == Window(240, 60, 240)
    custom = WindowConfig.from_settings(settings(macro_window_high="10,20,30",
                                                 macro_window_overrides={"Beige Book": "5,6,7"}))
    assert custom.resolve("FOMC Minutes", "high")[0] == Window(10, 20, 30)
    assert custom.resolve("Beige Book", "medium")[0] == Window(5, 6, 7)
    assert custom.resolve("FOMC Meeting", "critical")[0] == Window(240, 60, 240)  # override map replaced
    assert WINDOWS.max_before() == 1440 and WINDOWS.max_tail() == 1500 + 720


def test_phases_are_half_open():
    b = bounds(facts(), Window(60, 30, 90))
    assert (b.pre_start, b.during_end, b.post_end) == (T - timedelta(minutes=60), T + timedelta(minutes=30),
                                                       T + timedelta(minutes=120))
    assert phase(b.pre_start - US, b) == "outside"
    assert phase(b.pre_start, b) == "pre"
    assert phase(T - US, b) == "pre"
    assert phase(T, b) == "during"
    assert phase(b.during_end - US, b) == "during"
    assert phase(b.during_end, b) == "post"
    assert phase(b.post_end - US, b) == "post"
    assert phase(b.post_end, b) == "outside"


@pytest.mark.parametrize("midnight,minutes", [
    (datetime(2026, 3, 8, 5, 0, tzinfo=UTC), 1380),  # spring change: a 23-hour day
    (datetime(2026, 11, 1, 4, 0, tzinfo=UTC), 1500),  # autumn change: a 25-hour day
    (datetime(2026, 12, 25, 5, 0, tzinfo=UTC), 1440),
    (datetime(2026, 7, 3, 4, 0, tzinfo=UTC), 1440),
])
def test_a_date_only_event_covers_its_whole_local_day(midnight, minutes):
    assert local_day_minutes(midnight, ET) == minutes
    b = bounds(facts(name="Holiday", importance="low", scheduled_at=midnight, time_known=False), Window(15, 5, 15))
    assert b.during_end - b.start == timedelta(minutes=minutes)
    assert b.post_end - b.during_end == timedelta(minutes=15) and b.start - b.pre_start == timedelta(minutes=15)


# ------------------------------------------------------------------ status


def status(f, at):
    return status_at(f, at, bounds(f, WINDOWS.resolve(f.name, f.importance)[0]))


def test_status_precedence():
    assert status(facts(source_status="cancelled", listed=False), T - US)[0] == "cancelled"
    assert status(facts(listed=False, source_status="postponed"), T - US) == (
        "unknown", "the source no longer lists this event (moved or dropped: the source does not say which)")
    assert status(facts(source_status="postponed"), T + timedelta(days=1))[0] == "delayed"
    assert status(facts(), T - US) == ("upcoming", "the scheduled time is still ahead")
    assert status(facts(), T)[0] == "released"
    assert "not verified" in status(facts(), T)[1]
    assert status(facts(values_source="fed_rate_decisions"), T)[1].endswith("values attached from fed_rate_decisions")


def test_a_later_schedule_is_delayed_until_it_passes_and_an_earlier_one_is_not():
    later = facts(scheduled_at=T + timedelta(hours=2), first_scheduled_at=T)
    got = status(later, T + timedelta(hours=1))
    assert got[0] == "delayed" and T.isoformat() in got[1]
    assert status(later, T + timedelta(hours=2))[0] == "released"
    assert status(facts(scheduled_at=T - timedelta(hours=2), first_scheduled_at=T), T - timedelta(hours=3))[0] == \
        "upcoming"


def test_a_date_only_event_is_unknown_on_its_day():
    midnight = datetime(2026, 12, 25, 5, 0, tzinfo=UTC)
    day = facts(name="Holiday - Christmas Day", importance="low", scheduled_at=midnight, time_known=False)
    assert status(day, midnight - US)[0] == "upcoming"
    assert status(day, midnight)[0] == "unknown"
    assert status(day, midnight + timedelta(minutes=1439))[0] == "unknown"
    assert status(day, midnight + timedelta(minutes=1440))[0] == "released"


# ------------------------------------------------------------------ scores


@pytest.mark.parametrize("at,ph,market", [
    (T - timedelta(minutes=1441), "outside", 0),
    (T - timedelta(minutes=1440), "pre", 60),
    (T, "during", 100),
    (T + timedelta(minutes=120), "post", 40),
    (T + timedelta(minutes=840), "outside", 0),
])
def test_fomc_meeting_scores_by_phase(at, ph, market):
    a = assess(facts(), at, WINDOWS)
    assert (a["phase"], a["market_risk"], a["crypto_volatility_risk"]) == (ph, market, market)  # btc relevance 100
    c = a["components"]
    assert (c["importance_base"], c["phase_weight"], c["status_factor"], c["btc_relevance"]) == (100, PHASE_WEIGHT[ph],
                                                                                                 1, 100)
    assert a["window"]["basis"] == "event override for 'FOMC Meeting'" and a["window"]["start"] == T
    assert a["direction"] == DIRECTION and a["market_wide"] is True


def test_scores_follow_the_formula_for_every_importance_and_relevance():
    for importance, base in IMPORTANCE_BASE.items():
        for relevance in (0, 20, 50, 80, 90, 100):
            a = assess(facts(name="X", importance=importance, btc_relevance=relevance), T, WINDOWS)
            assert a["market_risk"] == base and a["crypto_volatility_risk"] == round(base * relevance / 100)
    holiday = assess(facts(name="Holiday", importance="low", btc_relevance=20, market_wide=False), T, WINDOWS)
    assert (holiday["market_risk"], holiday["crypto_volatility_risk"], holiday["crypto_volatility_risk_level"]) == (
        20, 4, "low")


def test_cancelled_and_unlisted_events_carry_no_risk():
    for f in (facts(source_status="cancelled"), facts(listed=False)):
        a = assess(f, T, WINDOWS)
        assert a["market_risk"] == 0 and a["components"]["status_factor"] == 0 and a["market_risk_level"] == "none"
    assert assess(facts(source_status="postponed"), T, WINDOWS)["components"]["status_factor"] == 1


def test_minutes_until():
    assert assess(facts(), T - timedelta(minutes=90), WINDOWS)["minutes_until"] == 90.0
    assert assess(facts(), T + timedelta(seconds=30), WINDOWS)["minutes_until"] == -0.5


@pytest.mark.parametrize("score,name", [(0, "none"), (1, "low"), (24, "low"), (25, "elevated"), (49, "elevated"),
                                        (50, "high"), (74, "high"), (75, "critical"), (100, "critical")])
def test_levels(score, name):
    assert level(score) == name


# ------------------------------------------------------------------ aggregation and direction


def test_aggregate_takes_the_maximum_and_separates_market_wide():
    def ev(i, **kw):
        f = facts(**kw)
        return {"id": i, "name": f.name}, assess(f, T, WINDOWS)

    rows = [ev(1, name="Speech - Governor A", importance="medium", market_wide=False),  # 50 / 50
            ev(2, name="FOMC Minutes", importance="high", scheduled_at=T + timedelta(minutes=60)),  # pre: 45 / 45
            ev(3, name="Holiday", importance="low", btc_relevance=20, market_wide=False),  # 20 / 4
            ev(4, name="FOMC Meeting", source_status="cancelled")]  # 0
    got = aggregate(rows)
    assert got["market_wide_risk"]["score"] == 45 and got["market_wide_risk"]["level"] == "elevated"
    assert [c["id"] for c in got["market_wide_risk"]["contributors"]] == [2]
    assert got["crypto_volatility_risk"]["score"] == 50
    assert [c["id"] for c in got["crypto_volatility_risk"]["contributors"]] == [1, 2, 3]
    assert got["direction"] == DIRECTION
    empty = aggregate([])
    assert empty["market_wide_risk"] == {"score": 0, "level": "none", "contributors": [],
                                         "basis": "maximum over market-wide events in a risk window"}


def test_no_output_ever_names_a_direction():
    outputs = [assess(replace(facts(), importance=i), T + timedelta(minutes=m), WINDOWS)
               for i in IMPORTANCE_BASE for m in (-2000, -60, 0, 60, 2000)]
    text = json.dumps(outputs, default=str).lower()
    assert all(a["direction"]["direction"] == "unknown" for a in outputs)
    for word in ("bullish", "bearish", "buy", "sell", "long", "short", "up", "down"):
        assert f'"{word}"' not in text
    assert CONTRACT_VERSION == 1
