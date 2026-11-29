"""Stage 8: collection runs - all approved sources from REAL recorded responses (served by fakes, no network),
conditional GET, poll intervals, failure isolation, back-off, budgets, paging, invalid entries."""

from datetime import timedelta

import pytest

import app.news.collector as collector_mod
from app.market_data.cancellation import OperationCancelled
from app.market_data.errors import ExchangeError, FailureCategory
from app.news.collector import NewsCollectionDisabled, NewsCollector, reanalyze
from app.news.fetch import FetchError
from app.news.repository import NewsRepository
from tests.news_helpers import (
    STATUS_EVENT,
    Clock,
    FakeFetcher,
    FakeOkx,
    fixture_json,
    settings,
)

FED = "https://www.federalreserve.gov/feeds/press_all.xml"


@pytest.fixture
def env(engine):
    clock = Clock()
    repo = NewsRepository(engine)
    fetcher, okx = FakeFetcher(), FakeOkx()
    sleeps: list[float] = []
    virtual = [0.0]  # the pacing clock advances only when the collector sleeps (no real waiting)

    def sleep(seconds):
        sleeps.append(seconds)
        virtual[0] += seconds

    def build(**overrides):
        return NewsCollector(settings(**overrides), repo, fetcher=fetcher, okx=okx, clock=clock, sleep=sleep,
                             pacing_clock=lambda: virtual[0])

    return {"clock": clock, "repo": repo, "fetcher": fetcher, "okx": okx, "build": build, "sleeps": sleeps}


def by_source(report):
    return {r["source"]: r for r in report["sources"]}


def test_a_full_run_collects_every_approved_source(env):
    report = env["build"]().collect()
    got = by_source(report)
    assert [r["source"] for r in report["sources"]] == ["okx_announcements", "okx_system_status", "fed_press_all",
                                                        "fed_press_monetary", "cftc_press_general",
                                                        "cftc_press_enforcement"]
    assert {s: (r["status"], r["inserted"], r["analyzed"]) for s, r in got.items()} == {
        "okx_announcements": ("ok", 20, 20), "okx_system_status": ("ok", 0, 0), "fed_press_all": ("ok", 20, 20),
        "fed_press_monetary": ("ok", 15, 15), "cftc_press_general": ("ok", 10, 10),
        "cftc_press_enforcement": ("ok", 10, 10)}
    assert report["stopped"] is None and report["requests"] == 7  # OKX announcements: page 1 all new -> page 2
    assert env["okx"].calls == ["announcements:1", "announcements:2", "status"]
    assert env["repo"].counts()["news_items"] == 75
    state = env["repo"].state("fed_press_all")
    assert (state["last_status"], state["etag"], state["consecutive_failures"]) == ("ok", f'W/"{FED}"', 0)


def test_the_poll_interval_and_conditional_get(env):
    collector = env["build"]()
    collector.collect()
    soon = by_source(collector.collect())  # within every source's minimum interval
    assert {r["status"] for r in soon.values()} == {"skipped_poll_interval"}
    env["clock"].advance(hours=1)
    later = by_source(collector.collect())
    assert later["fed_press_all"]["status"] == "not_modified" and later["cftc_press_general"]["status"] == "not_modified"
    assert env["fetcher"].calls[-1][1] is not None  # the stored ETag was sent
    assert (later["okx_announcements"]["inserted"], later["okx_announcements"]["unchanged"]) == (0, 20)
    assert env["okx"].calls.count("announcements:2") == 1  # page 1 already known: no second page this time


def test_disabled_unknown_and_not_enabled_sources_are_refused(env):
    with pytest.raises(NewsCollectionDisabled):
        env["build"](news_enabled=False).collect()
    with pytest.raises(ValueError, match="unknown sources"):
        env["build"]().collect(["decrypt"])
    with pytest.raises(ValueError, match="not enabled"):
        env["build"](news_sources=["fed_press_all"]).collect(["cftc_press_general"])
    only = env["build"]().collect(["cftc_press_enforcement"])
    assert [r["source"] for r in only["sources"]] == ["cftc_press_enforcement"]


def test_a_failing_source_never_stops_the_others_and_backs_off_after_repeated_failures(env):
    env["fetcher"].failures[FED] = FetchError(FailureCategory.SERVER_ERROR, http_status=503)
    collector = env["build"]()
    got = by_source(collector.collect())
    assert got["fed_press_all"]["status"] == "failed"
    assert got["fed_press_all"]["error"]["category"] == "server_error" and got["fed_press_all"]["error"]["http_status"] == 503
    assert all(r["status"] == "ok" for s, r in got.items() if s != "fed_press_all")
    for _ in range(2):
        env["clock"].advance(minutes=11)
        collector.collect(["fed_press_all"])
    state = env["repo"].state("fed_press_all")
    assert state["consecutive_failures"] == 3 and state["backoff_until"] == env["clock"].now + timedelta(seconds=1800)
    env["clock"].advance(minutes=11)
    assert by_source(collector.collect(["fed_press_all"]))["fed_press_all"]["status"] == "skipped_backoff"
    env["clock"].advance(minutes=31)
    del env["fetcher"].failures[FED]
    assert by_source(collector.collect(["fed_press_all"]))["fed_press_all"]["status"] == "ok"
    assert env["repo"].state("fed_press_all")["consecutive_failures"] == 0


@pytest.mark.parametrize("error,category,status", [
    (FetchError(FailureCategory.ACCESS_DENIED, http_status=403), "access_denied", 403),
    (FetchError(FailureCategory.REGIONAL_RESTRICTION, http_status=451), "regional_restriction", 451),
    (FetchError(FailureCategory.MALFORMED_RESPONSE, "response larger than 2000000 bytes", http_status=200),
     "malformed_response", 200),
])
def test_restrictions_are_reported_not_worked_around(env, error, category, status):
    env["fetcher"].failures[FED] = error
    r = by_source(env["build"]().collect(["fed_press_all"]))["fed_press_all"]
    assert (r["status"], r["error"]["category"], r["error"]["http_status"], r["requests"]) == ("failed", category, status, 1)


def test_a_long_retry_after_backs_the_source_off_at_once(env):
    env["fetcher"].failures[FED] = FetchError(FailureCategory.RATE_LIMITED, http_status=429, retry_after=3600)
    r = by_source(env["build"]().collect(["fed_press_all"]))["fed_press_all"]
    assert r["error"]["retry_after"] == 3600 and r["backoff_until"] == env["clock"].now + timedelta(hours=1)


def test_okx_errors_and_malformed_feeds_are_isolated(env):
    env["okx"].error = ExchangeError(FailureCategory.SERVER_ERROR, "okx_code=50001")
    env["fetcher"].bodies[FED] = b"<html>not a feed</html>"
    got = by_source(env["build"]().collect())
    assert got["okx_announcements"]["status"] == "failed" and got["okx_system_status"]["status"] == "failed"
    assert got["fed_press_all"]["error"]["category"] == "malformed_response"
    assert got["cftc_press_general"]["status"] == "ok"


def test_invalid_entries_are_counted_by_reason_and_never_stored(env):
    env["fetcher"].bodies[FED] = b"""<rss version="2.0"><channel>
      <item><title>Good</title><link>https://www.federalreserve.gov/a</link><guid>a</guid>
            <pubDate>Wed, 25 Nov 2026 20:00:00 GMT</pubDate></item>
      <item><title></title><link>https://www.federalreserve.gov/b</link></item>
      <item><title>Script link</title><link>javascript:alert(1)</link></item>
      <item><title>No date is fine</title><link>https://www.federalreserve.gov/c</link></item></channel></rss>"""
    r = by_source(env["build"]().collect(["fed_press_all"]))["fed_press_all"]
    assert (r["entries"], r["inserted"], r["invalid"]) == (4, 2, {"no title": 1, "missing or unsafe url": 1})


def test_the_item_limit_per_source(env):
    r = by_source(env["build"](news_max_items_per_source=5).collect(["fed_press_all"]))["fed_press_all"]
    assert (r["inserted"], r["invalid"]) == (5, {"over_item_limit": 15})


def test_the_request_budget_stops_the_run_and_reports_the_rest(env):
    report = env["build"](news_request_budget_per_run=3).collect()
    got = by_source(report)
    assert got["okx_announcements"]["status"] == "ok" and got["okx_system_status"]["status"] == "ok"
    assert got["fed_press_all"]["status"] == "not_attempted" and "request_budget_exhausted" in report["stopped"]
    assert got["cftc_press_enforcement"]["status"] == "not_attempted"


def test_okx_paging_stops_at_known_items_and_the_page_limit(env):
    page = fixture_json("news_okx_announcements_page1.json")["data"][0]
    older = {"details": [{**row, "url": row["url"] + "-older"} for row in page["details"]], "totalPage": "7"}
    env["okx"].pages = [page, older, older]
    first = by_source(env["build"](news_okx_announcement_max_pages=3).collect(["okx_announcements"]))
    assert first["okx_announcements"]["inserted"] == 40 and env["okx"].calls == ["announcements:1", "announcements:2",
                                                                                 "announcements:3"]
    assert first["okx_announcements"]["duplicates_in_response"] == 20  # page 3 repeats page 2 in this fake


def test_okx_maintenance_events_become_items_with_their_state_as_revisions(env):
    env["okx"].status = [STATUS_EVENT]
    collector = env["build"]()
    collector.collect(["okx_system_status"])
    env["clock"].advance(minutes=6)
    env["okx"].status = [{**STATUS_EVENT, "state": "ongoing"}]
    r = by_source(collector.collect(["okx_system_status"]))["okx_system_status"]
    assert (r["inserted"], r["revised"]) == (0, 1)
    snap = env["repo"].snapshot(as_of=env["clock"].now)[0]
    assert snap.revision.summary.startswith("State: ongoing.") and snap.item.timestamp_quality == "missing"
    assert snap.item.url == "https://www.okx.com/api/v5/system/status"  # no href: the API endpoint is the provenance


def test_an_analysis_failure_is_isolated_per_item(env, monkeypatch):
    real = collector_mod.analyze

    def flaky(source, *, title, summary, tags):
        if "College Fed Challenge" in title:
            raise ValueError("boom")
        return real(source, title=title, summary=summary, tags=tags)

    monkeypatch.setattr(collector_mod, "analyze", flaky)
    r = by_source(env["build"]().collect(["fed_press_all"]))["fed_press_all"]
    assert (r["inserted"], r["analyzed"], r["analysis_failed"]) == (20, 19, 1)
    monkeypatch.setattr(collector_mod, "analyze", real)
    assert reanalyze(env["repo"], since=None, at=env["clock"].now)["analyzed"] == 1  # the failed one, retried


def test_the_job_timeout_stops_the_run(env, monkeypatch):
    def timed_out(seconds, fn):
        raise OperationCancelled("job_timeout")

    monkeypatch.setattr(collector_mod, "run_with_timeout", timed_out)
    report = env["build"]().collect()
    assert report["stopped"].startswith("job_timeout") and {r["status"] for r in report["sources"]} == {"not_attempted"}


def test_okx_announcement_pages_are_paced(env):
    env["okx"].pages = [fixture_json("news_okx_announcements_page1.json")["data"][0]] * 2
    env["build"]().collect(["okx_announcements"])
    assert env["sleeps"] and all(1.9 <= s <= 2.0 for s in env["sleeps"])  # at most one page per 2 s
