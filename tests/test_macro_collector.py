"""Stage 9: collection runs from the REAL recorded responses (served by a fake, no network) - the enable gate,
source selection, poll intervals, conditional GET, failure isolation, back-off, budget and job timeout; the
settings that govern them; and the shared fetcher's per-source content types."""

from datetime import timedelta

import httpx
import pytest
from pydantic import ValidationError

import app.macro.collector as collector_mod
from app.macro.collector import (
    MacroCollectionDisabled,
    MacroCollector,
    build_fetcher,
    reanalyze,
)
from app.macro.repository import MacroRepository
from app.market_data.cancellation import OperationCancelled
from app.market_data.errors import FailureCategory as F
from app.news.fetch import FeedFetcher, FetchError
from tests.macro_helpers import (
    CAL_URL,
    RATES_URL,
    T0,
    Clock,
    FakeFetcher,
    calendar_body,
    fetch_error,
    row,
    settings,
)


@pytest.fixture
def env(engine):
    clock = Clock()
    repo = MacroRepository(engine)
    fetcher = FakeFetcher()

    def build(**overrides):
        return MacroCollector(settings(**overrides), repo, fetcher=fetcher, clock=clock)

    return {"clock": clock, "repo": repo, "fetcher": fetcher, "build": build}


def by_source(report):
    return {r["source"]: r for r in report["sources"]}


def test_a_full_run_collects_both_sources(env):
    report = env["build"]().collect()
    got = by_source(report)
    cal, rates = got["fed_calendar"], got["fed_rate_decisions"]
    assert (cal["status"], cal["http_status"], cal["entries"], cal["inserted"], cal["analyzed"]) == ("ok", 200, 896, 896, 896)
    assert cal["invalid"] == {"no month": 3} and cal["unlisted"] == 0 and cal["unlisting_skipped"] is None
    assert (rates["status"], rates["entries"], rates["attached"], rates["unmatched"]) == ("ok", 60, 1, 59)
    assert report["requests"] == 2 and report["stopped"] is None and report["rules_version"] == "macro-rules-1"
    assert [c[3] for c in env["fetcher"].calls] == [("json",), ("html",)]  # each source's own content types
    assert env["repo"].counts() == {"macro_events": 896, "macro_event_revisions": 897, "macro_event_analyses": 896}
    state = env["repo"].state("fed_calendar")
    assert (state["last_status"], state["last_items_seen"], state["consecutive_failures"]) == ("ok", 896, 0)


def test_calendars_run_before_value_sources_whatever_the_order(env):
    report = env["build"](macro_sources=["fed_rate_decisions", "fed_calendar"]).collect()
    assert [r["source"] for r in report["sources"]] == ["fed_calendar", "fed_rate_decisions"]
    assert by_source(report)["fed_rate_decisions"]["attached"] == 1


def test_the_poll_interval_and_conditional_get(env):
    collector = env["build"]()
    collector.collect()
    env["clock"].advance(minutes=30)
    skipped = by_source(collector.collect())
    assert {r["status"] for r in skipped.values()} == {"skipped_poll_interval"}
    assert skipped["fed_calendar"]["next_allowed_at"] == T0 + timedelta(hours=1)
    env["clock"].advance(minutes=31)
    again = by_source(collector.collect())
    assert {r["status"] for r in again.values()} == {"not_modified"}
    assert env["fetcher"].calls[-2][1] is not None  # the stored ETag was sent
    assert env["repo"].state("fed_calendar")["etag"] is not None
    assert env["repo"].counts()["macro_event_revisions"] == 897
    # the configured floor can only raise the source floor
    env["clock"].advance(hours=1, minutes=1)
    assert {r["status"] for r in env["build"](macro_min_poll_seconds=7200).collect()["sources"]} == {
        "skipped_poll_interval"}


def test_disabled_unknown_and_not_enabled_sources_are_refused(env):
    with pytest.raises(MacroCollectionDisabled):
        env["build"](macro_enabled=False).collect()
    with pytest.raises(ValueError, match="unknown"):
        env["build"]().collect(["bls_cpi"])
    with pytest.raises(ValueError, match="not enabled"):
        env["build"](macro_sources=["fed_calendar"]).collect(["fed_rate_decisions"])
    assert env["fetcher"].calls == []
    assert [r["source"] for r in env["build"]().collect(["fed_rate_decisions"])["sources"]] == ["fed_rate_decisions"]


def test_a_failing_source_never_stops_the_other_and_backs_off_after_repeated_failures(env):
    env["fetcher"].failures[CAL_URL] = fetch_error(F.SERVER_ERROR, 503)
    collector = env["build"](macro_max_consecutive_failures=2, macro_failure_backoff_seconds=7200)
    first = by_source(collector.collect())
    assert first["fed_calendar"]["status"] == "failed" and first["fed_rate_decisions"]["status"] == "ok"
    assert first["fed_calendar"]["error"] == {"category": "server_error", "http_status": 503, "detail": None,
                                              "retry_after": None}
    assert first["fed_calendar"]["backoff_until"] is None and first["fed_calendar"]["consecutive_failures"] == 1
    env["clock"].advance(hours=2)
    second = by_source(collector.collect())["fed_calendar"]
    assert second["consecutive_failures"] == 2 and second["backoff_until"] == env["clock"].now + timedelta(hours=2)
    env["clock"].advance(hours=1)
    assert by_source(collector.collect())["fed_calendar"]["status"] == "skipped_backoff"
    del env["fetcher"].failures[CAL_URL]
    env["clock"].advance(hours=1, seconds=1)
    recovered = by_source(collector.collect())["fed_calendar"]
    assert recovered["status"] == "ok" and env["repo"].state("fed_calendar")["consecutive_failures"] == 0


@pytest.mark.parametrize("error,category,status", [
    (fetch_error(F.ACCESS_DENIED, 403), "access_denied", 403),
    (fetch_error(F.REGIONAL_RESTRICTION, 451), "regional_restriction", 451),
    (fetch_error(F.TIMEOUT), "timeout", None),
    (FetchError(F.MALFORMED_RESPONSE, "response larger than 5000000 bytes", http_status=200), "malformed_response", 200),
])
def test_restrictions_are_reported_not_worked_around(env, error, category, status):
    env["fetcher"].failures[CAL_URL] = error
    got = by_source(env["build"]().collect())["fed_calendar"]
    assert (got["status"], got["error"]["category"], got["error"]["http_status"]) == ("failed", category, status)
    assert len([c for c in env["fetcher"].calls if c[0] == CAL_URL]) == 1  # no work-around attempt


def test_a_long_retry_after_backs_the_source_off_at_once(env):
    env["fetcher"].failures[RATES_URL] = fetch_error(F.RATE_LIMITED, 429, retry_after=5400)
    got = by_source(env["build"]().collect())["fed_rate_decisions"]
    assert got["consecutive_failures"] == 1 and got["backoff_until"] == T0 + timedelta(seconds=5400)


def test_a_response_in_another_format_is_a_failure_and_stores_nothing(env):
    env["fetcher"].bodies[CAL_URL] = b"<html>maintenance</html>"
    env["fetcher"].bodies[RATES_URL] = b"<html><body>no table</body></html>"
    got = by_source(env["build"]().collect())
    assert got["fed_calendar"]["error"]["category"] == "malformed_response"
    assert got["fed_rate_decisions"]["error"]["detail"] == "no target range rows found"
    assert env["repo"].counts()["macro_events"] == 0


def test_invalid_rows_are_counted_and_unlisting_is_reported(env):
    env["fetcher"].bodies[CAL_URL] = calendar_body([row("FOMC Meeting", "2026-12", "9", kind="FOMC"),
                                                    row("Beige Book", "2026-12", "2", kind="Beige"),
                                                    row("Bad", "2026-12", "40")])
    collector = env["build"]()
    first = by_source(collector.collect(["fed_calendar"]))["fed_calendar"]
    assert (first["inserted"], first["invalid"], first["invalid_total"]) == (2, {"impossible day": 1}, 1)
    env["fetcher"].bodies[CAL_URL] = calendar_body([row("FOMC Meeting", "2026-12", "9", kind="FOMC")])
    env["clock"].advance(hours=2)
    second = by_source(collector.collect(["fed_calendar"]))["fed_calendar"]
    assert (second["unchanged"], second["unlisted"]) == (1, 1)


def test_the_request_budget_stops_the_run_and_reports_the_rest(env):
    report = env["build"](macro_request_budget_per_run=1).collect()
    got = by_source(report)
    assert got["fed_calendar"]["status"] == "ok" and got["fed_rate_decisions"]["status"] == "not_attempted"
    assert "request_budget_exhausted" in report["stopped"]


def test_the_job_timeout_stops_the_run(env, monkeypatch):
    def timed_out(seconds, fn):
        raise OperationCancelled("job_timeout")

    monkeypatch.setattr(collector_mod, "run_with_timeout", timed_out)
    report = env["build"]().collect()
    assert report["stopped"].startswith("job_timeout") and {r["status"] for r in report["sources"]} == {"not_attempted"}


def test_reanalysis_classifies_events_without_an_analysis(env):
    from app.macro.normalize import normalize_calendar
    from app.macro.parse import parse_calendar
    from app.macro.sources import SOURCES

    rows = [row("FOMC Meeting", "2026-12", "9", kind="FOMC"), row("Beige Book", "2026-12", "2", kind="Beige")]
    events, _ = normalize_calendar(parse_calendar(calendar_body(rows)).entries, "America/New_York")
    env["repo"].ingest_calendar(SOURCES["fed_calendar"], events, seen_at=T0, unlist_min_fraction=0.5)  # no analyses
    assert reanalyze(env["repo"], at=T0) == {"rules_version": "macro-rules-1", "analyzed": 2, "already_analyzed": 0}
    assert reanalyze(env["repo"], at=T0)["analyzed"] == 0


# ------------------------------------------------------------------ settings and the shared fetcher


def test_collection_is_disabled_by_default_and_the_defaults_are_valid():
    from app.config import Settings

    s = Settings(_env_file=None)
    assert s.macro_enabled is False and s.macro_sources == ["fed_calendar", "fed_rate_decisions"]
    assert s.macro_window_overrides == {"FOMC Meeting": "1440,120,720"}
    fetcher = build_fetcher(s)
    assert isinstance(fetcher, FeedFetcher)
    fetcher.close()


def test_csv_sources_from_the_environment(monkeypatch):
    from app.config import Settings

    monkeypatch.setenv("AFA_MACRO_SOURCES", "fed_calendar")
    monkeypatch.setenv("AFA_MACRO_WINDOW_OVERRIDES", '{"FOMC Meeting": "600,60,600", "Beige Book": "5,5,5"}')
    s = Settings(_env_file=None)
    assert s.macro_sources == ["fed_calendar"]
    assert s.macro_window_overrides == {"FOMC Meeting": "600,60,600", "Beige Book": "5,5,5"}


@pytest.mark.parametrize("overrides,message", [
    ({"macro_sources": ["fed_calendar", "bls_cpi"]}, "unknown ids"),
    ({"macro_sources": ["fed_calendar", "fed_calendar"]}, "twice"),
    ({"macro_user_agent": "me@example.org"}, "e-mail"),
    ({"macro_user_agent": ""}, "macro_user_agent"),
    ({"macro_request_timeout_seconds": 0.5}, "timeout"),
    ({"macro_request_timeout_seconds": float("nan")}, "timeout"),
    ({"macro_max_response_bytes": 10}, "response_bytes"),
    ({"macro_requests_per_minute_per_host": 61}, "per_minute"),
    ({"macro_min_poll_seconds": 60}, "min_poll"),
    ({"macro_max_retries": 6}, "retries"),
    ({"macro_request_budget_per_run": 0}, "budget"),
    ({"macro_job_timeout_seconds": 5}, "job_timeout"),
    ({"macro_max_consecutive_failures": 0}, "consecutive"),
    ({"macro_failure_backoff_seconds": 10}, "backoff"),
    ({"macro_unlist_min_fraction": 1.5}, "unlist"),
    ({"macro_window_high": "120,0,180"}, "windows"),
    ({"macro_window_low": "15,5"}, "windows"),
    ({"macro_window_medium": "60,15,99999"}, "windows"),
    ({"macro_window_overrides": {"FOMC Meeting": "-1,1,1"}}, "windows"),
    ({"macro_max_query_items": 10}, "max_query"),
    ({"macro_retention_days": 30}, "retention"),
])
def test_invalid_settings_are_refused(overrides, message):
    from app.config import Settings

    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, **overrides)


def _json_fetcher(content_type):
    transport = httpx.MockTransport(lambda r: httpx.Response(200, headers={"content-type": content_type},
                                                             content=b"{}"))
    return FeedFetcher(user_agent="afa-macro/1.0", timeout_seconds=5, max_bytes=1000, requests_per_minute_per_host=60,
                       jitter=0.0, client=httpx.Client(transport=transport), sleep=lambda s: None,
                       limiter_clock=lambda: 0.0)


def test_the_fetcher_accepts_each_sources_content_types():
    assert _json_fetcher("application/json").get(CAL_URL, content_types=("json",)).body == b"{}"
    with pytest.raises(FetchError) as exc:  # the feed default (XML) still refuses JSON
        _json_fetcher("application/json").get(CAL_URL)
    assert exc.value.category is F.MALFORMED_RESPONSE
    with pytest.raises(FetchError):  # and a JSON source refuses an HTML error page
        _json_fetcher("text/html; charset=utf-8").get(CAL_URL, content_types=("json",))
