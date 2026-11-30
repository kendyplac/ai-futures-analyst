"""Stage 9: macro persistence - events and revisions (merge of calendar fields and values), unlisting with its
guard, FOMC value attachment, analyses and point-in-time reads. SQLite always, PostgreSQL when configured."""

from datetime import date, datetime, timedelta

import pytest

from app.macro.analysis import RULES_VERSION, classify
from app.macro.normalize import normalize_calendar
from app.macro.parse import RateChange, parse_calendar
from app.macro.repository import MacroRepository, QueryTooLarge, content_hash
from app.macro.sources import FED_TIMEZONE, SOURCES
from tests.macro_helpers import T0, calendar_body, fixture_bytes, row

CAL, RATES = SOURCES["fed_calendar"], SOURCES["fed_rate_decisions"]
DAY = timedelta(days=1)


def events_from(rows):
    events, _ = normalize_calendar(parse_calendar(calendar_body(rows)).entries, FED_TIMEZONE)
    return events


def ingest(repo, rows, at, fraction=0.5):
    result = repo.ingest_calendar(CAL, events_from(rows), seen_at=at, unlist_min_fraction=fraction)
    repo.save_analyses([(i, classify(e.name, e.meta)) for i, e in result.new_events], at)
    return result


def snap(repo, at, **kw):
    return {s.event.event_key: s for s in repo.snapshot(as_of=at, **kw)}


MEETING = row("FOMC Meeting", "2026-12", "9", kind="FOMC", description="&lt;p&gt;Two-day meeting&lt;/p&gt;")
MINUTES = row("FOMC Minutes", "2026-12", "30", kind="FOMC")
KEY = "US|fomc meeting|2026-12-09|1"


@pytest.fixture
def repo(engine):
    return MacroRepository(engine)


def test_insert_unchanged_and_revision(repo):
    first = ingest(repo, [MEETING, MINUTES], T0)
    assert (first.inserted, first.revised, first.unchanged) == (2, 0, 0) and len(first.new_events) == 2
    again = ingest(repo, [MEETING, MINUTES], T0 + DAY)
    assert (again.inserted, again.revised, again.unchanged) == (0, 0, 2)
    moved = ingest(repo, [{**MEETING, "time": "2:30 p.m."}, MINUTES], T0 + 2 * DAY)
    assert (moved.inserted, moved.revised, moved.unchanged) == (0, 1, 1)
    got = snap(repo, T0 + 3 * DAY)[KEY]
    assert got.event.current_revision == 2 and [r.revision for r in got.revisions] == [1, 2]
    assert got.revision.scheduled_local == "2026-12-09T14:30" and got.revision.changed_by == "fed_calendar"
    assert got.event.first_seen_at == T0 and got.event.last_seen_at == T0 + 2 * DAY
    assert got.revisions[0].scheduled_local == "2026-12-09T14:00"  # nothing overwritten
    assert got.revision.content_hash == content_hash({c.name: getattr(got.revision, c.name)
                                                      for c in got.revision.__table__.columns})


def test_fixed_first_sight_fields_and_duplicates(repo):
    assert len(events_from([MEETING, MEETING])) == 1  # a verbatim repeat is one event
    twice = events_from([MEETING]) * 2
    result = repo.ingest_calendar(CAL, twice, seen_at=T0, unlist_min_fraction=0.5)
    assert (result.inserted, result.duplicates_in_response) == (1, 1)
    ingest(repo, [{**MEETING, "description": "changed"}], T0 + DAY)
    got = snap(repo, T0 + DAY)[KEY]
    assert (got.event.name, got.event.country, got.event.original_timezone, got.event.local_date) == (
        "FOMC Meeting", "US", FED_TIMEZONE, "2026-12-09")
    assert got.event.source_meta == {"fed_type": "FOMC"} and got.revision.description == "changed"


def test_values_survive_a_later_calendar_revision(repo):
    ingest(repo, [MEETING], T0)
    attached = repo.attach_rate_changes(RATES, [RateChange(date(2026, 9, 1), 0, 25, "3.50-3.75"),
                                                RateChange(date(2026, 12, 10), 25, 0, "3.75-4.00")], seen_at=T0 + DAY)
    assert (attached.attached, attached.unmatched) == (1, ["2026-09-01"])
    ingest(repo, [{**MEETING, "location": "Washington"}], T0 + 2 * DAY)
    got = snap(repo, T0 + 2 * DAY)[KEY]
    assert [r.changed_by for r in got.revisions] == ["fed_calendar", "fed_rate_decisions", "fed_calendar"]
    r = got.revision
    assert (r.actual, r.previous, r.change_bp, r.unit, r.values_source, r.forecast, r.location) == (
        "3.75-4.00", "3.50-3.75", 25, "percent (federal funds target range)", "fed_rate_decisions", None, "Washington")


def test_rate_attachment_rules(repo):
    ingest(repo, [MEETING, row("FOMC Meeting", "2026-10", "28", kind="FOMC")], T0)
    changes = [RateChange(date(2026, 10, 29), 0, 25, "3.50-3.75"),  # decision day 10-28: attached
               RateChange(date(2026, 11, 2), 0, 50, "3.00-3.25"),  # no meeting the day before: unmatched
               RateChange(date(2026, 12, 9), 25, 0, "3.25-3.50"),  # the meeting day itself is not the decision day+1
               RateChange(date(2026, 12, 10), None, 0, "3.50")]  # an ambiguous change keeps change_bp None
    result = repo.attach_rate_changes(RATES, changes, seen_at=T0 + DAY)
    assert (result.attached, result.unchanged, result.unmatched) == (2, 0, ["2026-11-02", "2026-12-09"])
    got = snap(repo, T0 + DAY)
    october = got["US|fomc meeting|2026-10-28|1"].revision
    assert (october.actual, october.previous, october.change_bp) == ("3.50-3.75", None, -25)
    december = got[KEY].revision
    assert (december.actual, december.previous, december.change_bp, december.unit) == (
        "3.50", "3.25-3.50", None, "percent (federal funds target rate)")
    repeat = repo.attach_rate_changes(RATES, changes, seen_at=T0 + 2 * DAY)
    assert (repeat.attached, repeat.unchanged) == (0, 2)  # idempotent: no new revisions
    assert snap(repo, T0 + 2 * DAY)[KEY].event.current_revision == 2


def test_unlisting_relisting_and_the_guard(repo):
    rows = [row(f"Speech - Governor G{i}", "2026-12", str(i + 1), kind="Speeches") for i in range(4)]
    past = row("Beige Book", "2026-11", "1", kind="Beige")
    ingest(repo, [*rows, past], T0)
    # one future event gone, the past one gone too: only the future one is unlisted
    result = ingest(repo, rows[1:], T0 + DAY)
    assert (result.unlisted, result.unlisting_skipped) == (1, None)
    got = snap(repo, T0 + DAY)
    assert not got["US|speech - governor g0|2026-12-01|1"].revision.listed
    assert got["US|beige book|2026-11-01|1"].revision.listed  # past events are never unlisted
    # a response with too few future events unlists nothing
    guarded = ingest(repo, rows[1:2], T0 + 2 * DAY)
    assert guarded.unlisted == 0 and "fewer than 50%" in guarded.unlisting_skipped
    assert all(s.revision.listed for k, s in snap(repo, T0 + 2 * DAY).items() if "g0" not in k)
    # it comes back: listed again by a new revision
    back = ingest(repo, rows, T0 + 3 * DAY)
    assert back.revised == 1 and snap(repo, T0 + 3 * DAY)["US|speech - governor g0|2026-12-01|1"].revision.listed


def test_snapshot_is_point_in_time(repo):
    ingest(repo, [MEETING], T0)
    ingest(repo, [MEETING, MINUTES], T0 + DAY)
    ingest(repo, [{**MEETING, "days": "9", "time": "4:00 p.m."}, MINUTES], T0 + 2 * DAY)
    assert snap(repo, T0 - timedelta(seconds=1)) == {}
    assert set(snap(repo, T0)) == {KEY}  # minutes not yet seen
    assert set(snap(repo, T0 + DAY)) == {KEY, "US|fomc minutes|2026-12-30|1"}
    assert snap(repo, T0 + DAY)[KEY].revision.scheduled_local == "2026-12-09T14:00"  # later revision not visible
    assert snap(repo, T0 + 2 * DAY)[KEY].revision.scheduled_local == "2026-12-09T16:00"
    # analyses are gated by when they were computed
    assert snap(repo, T0)[KEY].analysis.rules_version == RULES_VERSION
    ingest(repo, [row("Beige Book", "2026-12", "2", kind="Beige")], T0 + 3 * DAY)
    assert snap(repo, T0 + 3 * DAY)["US|beige book|2026-12-02|1"].analysis is not None


def test_the_window_uses_the_schedule_known_at_as_of(repo):
    ingest(repo, [MEETING], T0)
    ingest(repo, [{**MEETING, "time": "11:00 p.m."}], T0 + DAY)  # 2026-12-10 04:00 UTC after the change
    start, end = datetime.fromisoformat("2026-12-09T00:00+00:00"), datetime.fromisoformat("2026-12-10T00:00+00:00")
    assert set(snap(repo, T0, start=start, end=end)) == {KEY}
    assert snap(repo, T0 + DAY, start=start, end=end) == {}  # the revision known now is outside the window
    assert set(snap(repo, T0 + DAY, start=end)) == {KEY}
    assert set(snap(repo, T0 + DAY, end=start)) == set()
    assert set(snap(repo, T0, countries=["US"])) == {KEY} and snap(repo, T0, countries=["EU"]) == {}


def test_an_analysis_computed_after_as_of_is_not_visible(repo):
    result = repo.ingest_calendar(CAL, events_from([MEETING]), seen_at=T0, unlist_min_fraction=0.5)
    repo.save_analyses([(i, classify(e.name, e.meta)) for i, e in result.new_events], T0 + DAY)
    assert snap(repo, T0)[KEY].analysis is None
    assert snap(repo, T0 + DAY)[KEY].analysis.analyzed_at == T0 + DAY


def test_query_limit_and_ids(repo):
    ingest(repo, [MEETING, MINUTES, row("Beige Book", "2026-12", "2", kind="Beige")], T0)
    with pytest.raises(QueryTooLarge):
        repo.snapshot(as_of=T0, max_items=2)
    only = repo.snapshot(as_of=T0, event_ids=[snap(repo, T0)[KEY].event.id])
    assert [s.event.event_key for s in only] == [KEY]
    assert [s.event.event_key for s in repo.snapshot(as_of=T0)] == [  # ordered by scheduled time
        "US|beige book|2026-12-02|1", KEY, "US|fomc minutes|2026-12-30|1"]


def test_analyses_are_idempotent_and_reanalysis_finds_the_missing(repo):
    result = repo.ingest_calendar(CAL, events_from([MEETING, MINUTES]), seen_at=T0, unlist_min_fraction=0.5)
    assert len(repo.events_to_analyze(RULES_VERSION)) == 2
    items = [(i, classify(e.name, e.meta)) for i, e in result.new_events]
    assert repo.save_analyses(items[:1], T0) == 1 and repo.save_analyses(items, T0) == 1
    assert repo.events_to_analyze(RULES_VERSION) == [] and repo.counts()["macro_event_analyses"] == 2
    a = snap(repo, T0)[KEY].analysis
    assert (a.category, a.importance, a.btc_relevance, a.evidence["rule"], a.evidence["market_wide"]) == (
        "monetary_policy", "critical", 100, "fomc_meeting", True)


def test_source_state_round_trip(repo):
    assert repo.state("fed_calendar") == {}
    repo.save_state("fed_calendar", last_status="ok", etag='"1"', consecutive_failures=0)
    repo.save_state("fed_calendar", last_status="failed", consecutive_failures=1)
    assert {k: repo.state("fed_calendar")[k] for k in ("last_status", "etag", "consecutive_failures")} == {
        "last_status": "failed", "etag": '"1"', "consecutive_failures": 1}
    with pytest.raises(ValueError):
        repo.save_state("fed_calendar", password="x")


def test_the_recorded_responses_round_trip(repo):
    from app.macro.parse import parse_openmarket

    events, _ = normalize_calendar(parse_calendar(fixture_bytes("macro_fed_calendar_2026.json")).entries, FED_TIMEZONE)
    result = repo.ingest_calendar(CAL, events, seen_at=T0, unlist_min_fraction=0.5)
    assert result.inserted == 896
    changes, _ = parse_openmarket(fixture_bytes("macro_fed_openmarket.htm"))
    values = repo.attach_rate_changes(RATES, changes, seen_at=T0)
    assert values.attached == 1 and len(values.unmatched) == 59  # the fixture holds the 2026 calendar only
    sept = snap(repo, T0)["US|fomc meeting|2026-09-16|1"].revision
    assert (sept.actual, sept.previous, sept.change_bp) == ("3.75-4.00", "3.50-3.75", 25)
    assert repo.latest_seen() == T0
