"""Stage 9: the read-only /macro API and the macro CLI - envelopes, filters, windows, paging, validation, errors,
point-in-time answers (no look-ahead), the risk contract, CLI parity and exit codes, and the untouched Stage 7.5
contract. REAL recorded fixtures served by a fake plus SYNTHETIC past events; no network."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import app.macro.__main__ as cli
import app.macro.api as macro_api
from app.database import get_engine
from app.derivatives.alignment import OVERVIEW_KEYS
from app.macro.analysis import classify
from app.macro.collector import MacroCollector
from app.macro.normalize import normalize_calendar
from app.macro.parse import RateChange, parse_calendar
from app.macro.repository import MacroRepository
from app.macro.sources import FED_TIMEZONE, SOURCES
from app.main import app
from tests.macro_helpers import (
    CAL_URL,
    T0,
    Clock,
    FakeFetcher,
    calendar_body,
    fetch_error,
    row,
    settings,
)

H = timedelta(hours=1)
AS_OF = T0 + H
MACRO_ROUTES = {"/macro/events", "/macro/events/{event_id}", "/macro/upcoming", "/macro/risk", "/macro/summary",
                "/macro/sources"}
EVENT_KEYS = {"id", "event_key", "name", "title", "country", "source", "category", "importance", "btc_relevance",
              "market_wide", "scheduled_at", "scheduled_local", "original_timezone", "local_date", "time_known",
              "status", "status_basis", "listed", "source_status", "values", "description", "location", "link",
              "first_seen_at", "revision", "revisions_known", "revision_seen_at", "revision_changed_by", "analysis",
              "risk"}
# SYNTHETIC past events (the real calendar's next FOMC meeting is still in the future, where as_of cannot go)
SEEN = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
PAST_MEETING = datetime(2026, 11, 18, 19, 0, tzinfo=UTC)  # 2:00 p.m. EST
SYNTHETIC = [row("FOMC Meeting", "2026-11", "18", kind="FOMC", description="Synthetic two-day meeting"),
             row("Speech - Chair Test Person", "2026-11", "19", "10:00 a.m.", kind="Speeches"),
             row("Holiday - Thanksgiving Day", "2026-11", "26", "", kind="Other"),
             row("G.17 - Industrial Production and Capacity Utilization", "2026-11", "1", "10:00 a.m.")]


@pytest.fixture
def client(engine, monkeypatch):
    s = settings()
    monkeypatch.setattr(macro_api, "get_settings", lambda: s)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    app.dependency_overrides[get_engine] = lambda: engine
    c = TestClient(app)
    c.engine, c.repo, c.settings = engine, MacroRepository(engine), s
    yield c
    app.dependency_overrides.clear()


def seed(c, at=T0):
    """Both sources from the recorded fixtures, collected at ``at``."""
    MacroCollector(c.settings, c.repo, fetcher=FakeFetcher(), clock=lambda: at).collect()


def seed_synthetic(c, rows=SYNTHETIC, at=SEEN):
    events, _ = normalize_calendar(parse_calendar(calendar_body(rows)).entries, FED_TIMEZONE)
    result = c.repo.ingest_calendar(SOURCES["fed_calendar"], events, seen_at=at, unlist_min_fraction=0.0)
    c.repo.save_analyses([(i, classify(e.name, e.meta)) for i, e in result.new_events], at)


def get(c, path, **params):
    r = c.get(path, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def iso(t):
    return t.isoformat()


# ------------------------------------------------------------------ events


def test_events_envelope_and_event_shape(client):
    seed(client)
    body = get(client, "/macro/events", as_of=iso(AS_OF))
    assert set(body) == {"as_of", "window", "filters", "offset", "limit", "count", "total_matching", "next_offset",
                         "events", "attribution", "meaning", "limitations"}
    assert body["window"] == {"start": iso(AS_OF - timedelta(days=7)), "end": iso(AS_OF + timedelta(days=30))}
    assert body["attribution"] == ["Source: Board of Governors of the Federal Reserve System"]
    events = body["events"]
    assert events and all(set(e) == EVENT_KEYS for e in events)
    assert [e["scheduled_at"] for e in events] == sorted(e["scheduled_at"] for e in events)
    meeting = next(e for e in events if e["event_key"] == "US|fomc meeting|2026-12-09|1")
    assert (meeting["status"], meeting["importance"], meeting["category"], meeting["market_wide"]) == (
        "upcoming", "critical", "monetary_policy", True)
    assert (meeting["scheduled_at"], meeting["scheduled_local"], meeting["original_timezone"]) == (
        "2026-12-09T19:00:00+00:00", "2026-12-09T14:00", "America/New_York")
    assert meeting["values"] == {"forecast": None, "previous": None, "actual": None, "unit": None, "change_bp": None,
                                 "values_source": None}
    risk = meeting["risk"]
    assert risk["phase"] == "outside" and risk["market_risk"] == 0 and risk["direction"]["direction"] == "unknown"
    assert risk["minutes_until"] == (datetime(2026, 12, 9, 19, tzinfo=UTC) - AS_OF).total_seconds() / 60
    assert set(risk["components"]) == {"importance", "importance_base", "phase", "phase_weight", "status_factor",
                                       "btc_relevance", "formula"}
    assert meeting["analysis"]["rule"] == "fomc_meeting" and meeting["analysis"]["rules_version"] == "macro-rules-1"
    assert meeting["first_seen_at"] == meeting["revision_seen_at"] == "2026-11-29T12:00:00+00:00"


def test_events_window_paging_and_filters(client):
    seed(client)
    params = {"as_of": iso(AS_OF), "start": "2026-12-01T00:00:00+00:00", "end": "2027-01-01T00:00:00Z"}
    full = get(client, "/macro/events", **params, limit=500)
    total = full["total_matching"]
    assert total == full["count"] > 50 and full["next_offset"] is None
    pages, offset = [], 0
    while offset is not None:
        page = get(client, "/macro/events", **params, limit=37, offset=offset)
        pages.extend(page["events"])
        offset = page["next_offset"]
    assert [e["id"] for e in pages] == [e["id"] for e in full["events"]]  # stable, complete paging
    crit = get(client, "/macro/events", **params, importance="critical")["events"]
    assert [e["name"] for e in crit] == ["FOMC Meeting"]
    mp = get(client, "/macro/events", **params, category="monetary_policy,manufacturing", importance="HIGH,critical")
    assert {e["category"] for e in mp["events"]} == {"monetary_policy"} and mp["filters"]["importance"] == ["high",
                                                                                                             "critical"]
    assert get(client, "/macro/events", **params, country="us")["total_matching"] == total
    assert get(client, "/macro/events", **params, status="released")["total_matching"] == 0


@pytest.mark.parametrize("params,category", [
    ({"category": "crypto"}, "invalid_parameter"), ({"country": "EU"}, "invalid_parameter"),
    ({"importance": "extreme"}, "invalid_parameter"), ({"status": "pending"}, "invalid_parameter"),
    ({"start": "2026-12-01T00:00:00+00:00", "end": "2026-11-01T00:00:00Z"}, "invalid_parameter"),
    ({"start": "2026-01-01T00:00:00+00:00", "end": "2027-06-01T00:00:00Z"}, "invalid_parameter"),
    ({"start": "2026-12-01T00:00:00"}, "invalid_parameter"),
    ({"as_of": "2999-01-01T00:00:00Z"}, "invalid_as_of"), ({"as_of": "2026-11-29T00:00:00"}, "invalid_as_of"),
])
def test_invalid_parameters_use_the_error_envelope(client, params, category):
    r = client.get("/macro/events", params=params)
    assert r.status_code == 422 and r.json()["error"]["category"] == category


@pytest.mark.parametrize("path,params", [("/macro/events", {"limit": 501}), ("/macro/events", {"offset": 10_001}),
                                         ("/macro/events", {"limit": 0}), ("/macro/upcoming", {"hours": 2161}),
                                         ("/macro/summary", {"days": 91}), ("/macro/events/0", {})])
def test_bounds_are_enforced(client, path, params):
    assert client.get(path, params=params).status_code == 422


def test_point_in_time_answers_never_change_and_never_look_ahead(client):
    seed_synthetic(client)
    at = SEEN + H
    before = {p: get(client, p, as_of=iso(at)) for p in ("/macro/events", "/macro/risk", "/macro/upcoming")}
    # later: the meeting moves, a new event appears, a decision value is attached
    moved = [{**SYNTHETIC[0], "time": "3:00 p.m."}, *SYNTHETIC[1:], row("Beige Book", "2026-11", "20", kind="Beige")]
    seed_synthetic(client, moved, at=SEEN + 2 * H)
    client.repo.attach_rate_changes(SOURCES["fed_rate_decisions"],
                                    [RateChange(date(2026, 11, 19), 0, 25, "3.50-3.75")], seen_at=SEEN + 3 * H)
    after = {p: get(client, p, as_of=iso(at)) for p in before}
    assert after == before
    now = get(client, "/macro/events", as_of=iso(SEEN + 3 * H))["events"]
    meeting = next(e for e in now if e["name"] == "FOMC Meeting")
    assert meeting["scheduled_local"] == "2026-11-18T15:00" and meeting["values"]["actual"] == "3.50-3.75"
    assert meeting["status"] == "delayed" and meeting["revisions_known"] == 3
    assert "Beige Book" in {e["name"] for e in now} and "Beige Book" not in {e["name"] for e in before["/macro/events"]["events"]}
    assert get(client, "/macro/events", as_of=iso(SEEN - H))["total_matching"] == 0  # nothing known yet


def test_event_detail_revisions_and_visibility(client):
    seed_synthetic(client)
    seed_synthetic(client, [{**SYNTHETIC[0], "time": "2:30 p.m."}, *SYNTHETIC[1:]], at=SEEN + 2 * H)
    event_id = get(client, "/macro/events", as_of=iso(SEEN + 3 * H), importance="critical")["events"][0]["id"]
    detail = get(client, f"/macro/events/{event_id}", as_of=iso(SEEN + 3 * H))
    assert set(detail) == {"as_of", "event", "meaning", "limitations"}
    revs = detail["event"]["revisions"]
    assert [(r["revision"], r["scheduled_local"], r["changed_by"]) for r in revs] == [
        (1, "2026-11-18T14:00", "fed_calendar"), (2, "2026-11-18T14:30", "fed_calendar")]
    early = get(client, f"/macro/events/{event_id}", as_of=iso(SEEN + H))["event"]
    assert [r["revision"] for r in early["revisions"]] == [1]  # the later revision is not visible
    for as_of, ident in ((SEEN - H, event_id), (SEEN + H, 999_999)):
        r = client.get(f"/macro/events/{ident}", params={"as_of": iso(as_of)})
        assert r.status_code == 404 and r.json()["error"]["category"] == "not_found"


def test_dst_and_date_only_events(client):
    seed_synthetic(client, [row("Speech - Governor Edt Day", "2026-11", "1", "10:00 a.m.", kind="Speeches"),
                            row("Speech - Governor Est Day", "2026-11", "2", "10:00 a.m.", kind="Speeches"),
                            row("Holiday - Veterans Day", "2026-11", "11", "", kind="Other")],
                   at=datetime(2026, 10, 20, tzinfo=UTC))
    events = {e["name"]: e for e in get(client, "/macro/events", as_of=iso(datetime(2026, 11, 11, 12, tzinfo=UTC)),
                                        start="2026-10-31T00:00:00+00:00", end="2026-11-12T00:00:00+00:00")["events"]}
    assert events["Speech - Governor Edt Day"]["scheduled_at"] == "2026-11-01T15:00:00+00:00"  # EST from 02:00 that day
    assert events["Speech - Governor Est Day"]["scheduled_at"] == "2026-11-02T15:00:00+00:00"
    holiday = events["Holiday - Veterans Day"]
    assert (holiday["time_known"], holiday["scheduled_at"], holiday["status"]) == (False, "2026-11-11T05:00:00+00:00",
                                                                                    "unknown")
    assert holiday["risk"]["phase"] == "during" and holiday["risk"]["window"]["date_only_covers_local_day"] is True


# ------------------------------------------------------------------ upcoming, risk, summary, sources


def test_upcoming_includes_delayed_events_and_unanalysed_events_are_unknown(client):
    seed_synthetic(client)
    seed_synthetic(client, [SYNTHETIC[0], {**SYNTHETIC[1], "time": "3:00 p.m."}, *SYNTHETIC[2:]],
                   at=SEEN + H)  # the Chair now speaks later the same day
    body = get(client, "/macro/upcoming", as_of=iso(SEEN + 2 * H), hours=24 * 14, min_importance="high")
    assert [(e["name"], e["status"]) for e in body["events"]] == [("FOMC Meeting", "upcoming"),
                                                                  ("Speech - Chair Test Person", "delayed")]
    assert "rescheduled later" in body["events"][1]["status_basis"]
    events, _ = normalize_calendar(parse_calendar(calendar_body([row("Beige Book", "2026-11", "25", kind="Beige")]))
                                   .entries, FED_TIMEZONE)
    client.repo.ingest_calendar(SOURCES["fed_calendar"], events, seen_at=SEEN, unlist_min_fraction=0.0)  # no analysis
    beige = next(e for e in get(client, "/macro/events", as_of=iso(SEEN + H))["events"] if e["name"] == "Beige Book")
    assert (beige["status"], beige["status_basis"], beige["importance"], beige["risk"]) == (
        "unknown", "not analysed at as_of", None, None)



def test_upcoming(client):
    seed(client)
    body = get(client, "/macro/upcoming", as_of=iso(AS_OF), hours=24 * 30, min_importance="high")
    assert [(e["name"], e["scheduled_local"]) for e in body["events"]] == [
        ("FOMC Meeting", "2026-12-09T14:00"), ("FOMC Press Conference", "2026-12-09T14:30")]  # minutes: 12-30
    assert all(e["importance"] in ("high", "critical") and e["status"] == "upcoming" for e in body["events"])
    assert all(e["scheduled_at"] >= iso(AS_OF) for e in body["events"])
    assert body["window"]["hours"] == 720 and body["filters"]["min_importance"] == "high"
    low = get(client, "/macro/upcoming", as_of=iso(AS_OF), hours=48, min_importance="low")
    assert low["total_matching"] > get(client, "/macro/upcoming", as_of=iso(AS_OF), hours=48)["total_matching"]
    r = client.get("/macro/upcoming", params={"min_importance": "huge"})
    assert r.status_code == 422 and r.json()["error"]["category"] == "invalid_parameter"


@pytest.mark.parametrize("offset_minutes,phase,market", [(-1441, None, 0), (-1440, "pre", 60), (-1, "pre", 60),
                                                         (0, "during", 100), (119, "during", 100), (120, "post", 40),
                                                         (839, "post", 40), (840, None, 0)])
def test_risk_follows_the_fomc_window(client, offset_minutes, phase, market):
    seed_synthetic(client)
    body = get(client, "/macro/risk", as_of=iso(PAST_MEETING + timedelta(minutes=offset_minutes)))
    assert body["contract_version"] == 1 and body["direction"]["direction"] == "unknown"
    assert body["market_wide_risk"]["score"] == market
    meeting = [e for e in body["active_events"] if e["name"] == "FOMC Meeting"]
    if phase is None:
        assert meeting == []
    else:
        assert meeting[0]["risk"]["phase"] == phase and meeting[0]["risk"]["market_risk"] == market
        assert body["market_wide_risk"]["contributors"][0]["name"] == "FOMC Meeting"


def test_risk_contract_contributors_next_event_and_coverage(client):
    empty = get(client, "/macro/risk", as_of=iso(SEEN))
    assert empty["coverage"]["status"] == "NO_DATA" and empty["market_wide_risk"]["level"] == "none"
    seed_synthetic(client)
    at = PAST_MEETING + timedelta(hours=19)  # FOMC post window over (09:00Z); the Chair speaks at 15:00Z: pre phase
    body = get(client, "/macro/risk", as_of=iso(at))
    assert set(body) == {"contract_version", "as_of", "rules_version", "risk_rules_version", "market_wide_risk",
                         "crypto_volatility_risk", "direction", "active_events", "next_high_impact_event", "coverage",
                         "windows", "meaning", "limitations"}
    assert [e["name"] for e in body["active_events"]] == ["Speech - Chair Test Person"]
    assert body["market_wide_risk"]["score"] == round(75 * 0.6)  # high importance, pre phase
    assert body["next_high_impact_event"]["name"] == "Speech - Chair Test Person"
    assert body["coverage"]["status"] == "HORIZON_SHORT" and body["coverage"]["events_known"] == 4
    assert body["windows"]["overrides"] == {"FOMC Meeting": {"before_minutes": 1440, "during_minutes": 120,
                                                             "after_minutes": 720}}
    seed(client)
    assert get(client, "/macro/risk", as_of=iso(AS_OF))["coverage"]["status"] == "OK"
    text = json.dumps(body).lower()
    assert "bullish" not in text and "bearish" not in text


def test_summary_and_sources(client):
    seed(client)
    body = get(client, "/macro/summary", as_of=iso(AS_OF), days=14)
    assert body["window"]["days"] == 14 and body["events_ahead"] > 0
    assert body["by_importance"]["critical"] == 1 and set(body["by_importance"]) == {"low", "medium", "high",
                                                                                     "critical"}
    assert body["risk_now"]["direction"]["direction"] == "unknown"
    assert (body["by_importance"], body["by_status"]) == ({"low": 30, "medium": 1, "high": 1, "critical": 1},
                                                         {"upcoming": 33})
    nxt = body["next_high_impact_event"]
    assert (nxt["name"], nxt["minutes_until"], nxt["phase"]) == ("FOMC Meeting", 14760.0, "outside")
    assert body["risk_now"]["market_wide_risk"] == {"score": 0, "level": "none"}
    sources = get(client, "/macro/sources")  # collected at T0, more than 3 poll intervals before the wall clock
    assert {s["id"]: s["health"] for s in sources["sources"]} == {"fed_calendar": "STALE", "fed_rate_decisions": "STALE"}
    assert sources["collection_enabled"] is True and sources["scheduled_collection"] is False
    assert {u["publisher"] for u in sources["unavailable_sources"]} >= {"U.S. Bureau of Labor Statistics"}


# ------------------------------------------------------------------ infrastructure


def test_no_database_missing_tables_and_read_only(client):
    app.dependency_overrides[get_engine] = lambda: None
    for path in MACRO_ROUTES:
        r = client.get(path.replace("{event_id}", "1"))
        assert r.status_code == 503 and r.json()["error"]["category"] == "database_not_configured"
    bare = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    app.dependency_overrides[get_engine] = lambda: bare
    for path in ("/macro/events", "/macro/risk", "/macro/sources"):
        r = client.get(path)
        assert r.status_code == 503 and r.json()["error"]["category"] == "database_error"
    bare.dispose()
    app.dependency_overrides[get_engine] = lambda: client.engine
    assert client.post("/macro/events").status_code == 405 and client.delete("/macro/events/1").status_code == 405


def test_routes_are_additive_and_the_stage_7_5_contract_is_unchanged(client):
    paths = {p: sorted(ops) for p, ops in app.openapi()["paths"].items()}
    macro = {p for p in paths if p.startswith("/macro")}
    assert macro == MACRO_ROUTES and all(paths[p] == ["get"] for p in macro)
    assert OVERVIEW_KEYS == ("contract_version", "exchange", "symbol", "as_of", "components", "price_alignment",
                             "horizons", "data_quality", "limitations", "meaning")
    seed(client)  # macro data present: the derivatives overview is not affected by it
    overview = get(client, "/derivatives/overview/okx/BTC-USDT-SWAP", as_of=iso(AS_OF))
    assert list(overview) == list(OVERVIEW_KEYS)
    assert list(overview["components"]) == ["funding", "open_interest", "long_short", "liquidations", "price"]
    assert "macro" not in json.dumps(overview).lower()


# ------------------------------------------------------------------ CLI


def run_cli(c, capsys, *args, fetcher=None, **kw):
    code = cli.main(list(args), engine=c.engine, fetcher_factory=lambda s: fetcher or FakeFetcher(), **kw)
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_output_equals_the_api(client, capsys):
    seed(client)
    seed_synthetic(client)
    a = iso(AS_OF)
    cases = [(["events", "--as-of", a, "--start", "2026-11-01T00:00:00+00:00", "--end", "2027-01-01T00:00:00+00:00",
               "--importance", "high,critical", "--rows", "50", "--offset", "2"],
              ("/macro/events", {"as_of": a, "start": "2026-11-01T00:00:00+00:00", "end": "2027-01-01T00:00:00+00:00",
                                 "importance": "high,critical", "limit": 50, "offset": 2})),
             (["upcoming", "--as-of", a, "--hours", "720", "--min-importance", "low", "--category", "monetary_policy"],
              ("/macro/upcoming", {"as_of": a, "hours": 720, "min_importance": "low", "category": "monetary_policy"})),
             (["risk", "--as-of", iso(PAST_MEETING)], ("/macro/risk", {"as_of": iso(PAST_MEETING)})),
             (["summary", "--as-of", a, "--days", "30"], ("/macro/summary", {"as_of": a, "days": 30}))]
    for argv, (path, params) in cases:
        code, out, _ = run_cli(client, capsys, *argv)
        assert code == 0 and json.loads(out) == get(client, path, **params), argv
    event_id = get(client, "/macro/events", as_of=a, importance="critical")["events"][0]["id"]
    code, out, _ = run_cli(client, capsys, "event", str(event_id), "--as-of", a)
    assert code == 0 and json.loads(out) == get(client, f"/macro/events/{event_id}", as_of=a)
    code, out, _ = run_cli(client, capsys, "sources", clock=Clock(T0 + H))
    cli_sources, api_sources = json.loads(out), get(client, "/macro/sources")
    for body in (cli_sources, api_sources):
        body.pop("now")
        for s in body["sources"]:
            s.pop("last_success_age_seconds"), s.pop("health")
    assert cli_sources == api_sources


def test_cli_fetch_and_analyze(client, capsys):
    code, out, _ = run_cli(client, capsys, "fetch", "--sources", "fed_calendar", clock=Clock(T0))
    report = json.loads(out)
    assert code == 0 and [(s["source"], s["status"], s["inserted"]) for s in report["sources"]] == [
        ("fed_calendar", "ok", 896)]
    code, out, _ = run_cli(client, capsys, "analyze")
    assert code == 0 and json.loads(out)["analyzed"] == 0  # everything was classified during the fetch


def test_cli_exit_codes(client, capsys, monkeypatch):
    monkeypatch.setattr(cli, "get_settings", lambda: settings(macro_enabled=False))
    assert run_cli(client, capsys, "fetch")[0] == 3 and run_cli(client, capsys, "run", "--interval", "60")[0] == 3
    monkeypatch.setattr(cli, "get_settings", lambda: client.settings)
    failing = FakeFetcher(failures={CAL_URL: fetch_error(__import__("app.market_data.errors", fromlist=["x"])
                                                         .FailureCategory.ACCESS_DENIED, 403)})
    code, out, _ = run_cli(client, capsys, "fetch", fetcher=failing, clock=Clock(T0))
    assert code == 1 and [s["status"] for s in json.loads(out)["sources"]] == ["failed", "ok"]
    assert run_cli(client, capsys, "fetch", "--sources", "bls_cpi")[0] == 2
    assert run_cli(client, capsys, "events", "--category", "bogus")[0] == 2
    assert run_cli(client, capsys, "events", "--as-of", "2999-01-01T00:00:00Z")[0] == 2
    assert run_cli(client, capsys, "events", "--rows", "501")[0] == 2
    assert run_cli(client, capsys, "upcoming", "--hours", "5000")[0] == 2
    assert run_cli(client, capsys, "summary", "--days", "91")[0] == 2
    assert run_cli(client, capsys, "event", "424242")[0] == 2
    with pytest.raises(SystemExit) as exc:
        cli.main(["events", "--as-of", "2026-11-29T00:00:00"], engine=client.engine)  # naive timestamp
    assert exc.value.code == 2
    monkeypatch.setattr("app.database.get_engine", lambda: None)
    assert cli.main(["sources"]) == 2 and "AFA_DATABASE_URL is not set" in capsys.readouterr().err


def test_cli_run_loops_in_the_foreground_and_holds_a_single_instance_lock(client, capsys):
    clock = Clock(T0)
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock.advance(seconds=seconds)

    code, out, _ = run_cli(client, capsys, "run", "--interval", "3600", "--duration", "9000", clock=clock, sleep=sleep)
    report = json.loads(out)
    assert code == 0 and report["runs"] == 3 and report["stop_reason"] == "duration_elapsed"
    assert [s["status"] for s in report["last_report"]["sources"]] == ["not_modified", "not_modified"]
    from app.market_data.stream.lock import SingleInstanceLock

    holder = SingleInstanceLock(client.engine, cli.LOCK_NAME)
    assert holder.try_acquire()
    try:
        assert run_cli(client, capsys, "run", "--interval", "600", "--duration", "1")[0] == 1
    finally:
        holder.release()
    assert run_cli(client, capsys, "run", "--interval", "5")[0] == 2
