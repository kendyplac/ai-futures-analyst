"""Stage 8: the read-only /news API and the news CLI - envelopes, filters, paging, validation, errors, point-in-time
stability, CLI parity and exit codes, and the untouched Stage 7.5 contracts. REAL recorded fixtures served by fakes
plus SYNTHETIC items; no network."""

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import app.news.__main__ as cli
import app.news.api as news_api
from app.database import get_engine
from app.derivatives.alignment import OVERVIEW_KEYS
from app.main import app
from app.news.analysis import analyze
from app.news.collector import NewsCollector
from app.news.repository import NewsRepository
from app.news.sources import SOURCES
from tests.news_helpers import T0, Clock, FakeFetcher, FakeOkx, item, settings

H = timedelta(hours=1)
AS_OF = T0 + 2 * H
NEWS_ROUTES = {"/news/items", "/news/items/{item_id}", "/news/instrument/{exchange}/{symbol}",
               "/news/instrument/{exchange}/{symbol}/summary", "/news/summary", "/news/sources"}


@pytest.fixture
def client(engine, monkeypatch):
    s = settings()
    monkeypatch.setattr(news_api, "get_settings", lambda: s)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    app.dependency_overrides[get_engine] = lambda: engine
    c = TestClient(app)
    c.engine, c.repo, c.settings = engine, NewsRepository(engine), s
    yield c
    app.dependency_overrides.clear()


def seed(c, at=T0):
    """All approved sources from the recorded fixtures (collected at T0) plus SYNTHETIC crypto items."""
    NewsCollector(c.settings, c.repo, fetcher=FakeFetcher(), okx=FakeOkx(), clock=lambda: at, sleep=lambda s: None,
                  pacing_clock=iter(range(0, 10**6, 3)).__next__).collect()
    synthetic = [("okx_announcements", "OKX will launch ZZTOP/USD for spot trading", "announcements-new-listings", 30),
                 ("okx_announcements", "OKX to delist QQX spot trading pairs", "announcements-delistings", 50),
                 ("okx_announcements", "OKX maintenance for BTC-USDT-SWAP perpetual", "announcements-api", 70)]
    for i, (sid, title, ann, minutes) in enumerate(synthetic):
        it = item(sid, title, link=f"https://www.okx.com/help/synthetic-{i}", published=at - timedelta(minutes=minutes),
                  tags={"ann_type": ann})
        res = c.repo.ingest(SOURCES[sid], [it], seen_at=at, story_window=timedelta(hours=48))
        for rev_id, x in res.new_revisions:
            c.repo.save_analysis(rev_id, analyze(SOURCES[sid], title=x.title, summary="", tags=x.source_tags), at)


def get(c, path, **params):
    r = c.get(path, params=params)
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------ /news/items


def test_items_envelope_and_item_shape(client):
    seed(client)
    body = get(client, "/news/items", as_of=AS_OF.isoformat(), hours=720)
    assert set(body) == {"as_of", "window", "filters", "sort", "offset", "limit", "count", "total_matching",
                         "next_offset", "items", "attribution", "meaning", "limitations"}
    assert body["as_of"] == AS_OF.isoformat() and "not a price prediction" in body["meaning"]
    first = body["items"][0]
    assert set(first) >= {"id", "story_id", "source", "title", "summary", "url", "published_at", "effective_at",
                          "timestamp_quality", "first_seen_at", "revision", "revisions_known", "analysis", "scores",
                          "association", "corroborating_publishers", "stale"}
    s = first["scores"]
    assert set(s) == {"relevance", "impact", "confidence", "freshness", "attention", "components"}
    assert all(0 <= s[k] <= 100 for k in ("relevance", "impact", "confidence", "freshness", "attention"))
    assert set(s["components"]) >= {"credibility", "base_impact", "corroboration_bonus", "age_seconds", "half_life_seconds"}


def test_items_default_window_sorting_and_paging(client):
    seed(client)
    recent = get(client, "/news/items", as_of=AS_OF.isoformat())  # default: the last 24 h by effective time
    assert {i["title"] for i in recent["items"]} >= {"OKX will launch ZZTOP/USD for spot trading"}
    assert all(AS_OF - timedelta(hours=24) <= _t(i["effective_at"]) <= AS_OF for i in recent["items"])
    everything = get(client, "/news/items", as_of=AS_OF.isoformat(), hours=720, limit=200)
    keys = [(_t(i["effective_at"]), i["id"]) for i in everything["items"]]
    assert keys == sorted(keys, reverse=True)  # newest first, ties by id
    pages, offset = [], 0
    while offset is not None:
        page = get(client, "/news/items", as_of=AS_OF.isoformat(), hours=720, limit=7, offset=offset)
        pages += [i["id"] for i in page["items"]]
        offset = page["next_offset"]
    assert pages == [i["id"] for i in everything["items"]]  # no gap, no duplicate
    ranked = get(client, "/news/items", as_of=AS_OF.isoformat(), hours=720, sort="attention", limit=200)["items"]
    att = [i["scores"]["attention"] for i in ranked]
    assert att == sorted(att, reverse=True)


def _t(text):
    from datetime import datetime

    return datetime.fromisoformat(text)


def test_filters(client):
    seed(client)
    base = {"as_of": AS_OF.isoformat(), "hours": 720, "limit": 200}
    listings = get(client, "/news/items", **base, category="listing")["items"]
    assert listings and {i["analysis"]["category"] for i in listings} == {"listing"}
    bearish = get(client, "/news/items", **base, direction="bearish")["items"]
    assert [i["title"] for i in bearish] == ["OKX to delist QQX spot trading pairs"]
    cftc = get(client, "/news/items", **base, source="cftc_press_general,cftc_press_enforcement")["items"]
    everything = get(client, "/news/items", **base)["items"]
    assert cftc and [i["id"] for i in cftc] == [i["id"] for i in everything if i["source"]["publisher"] == "cftc"]
    strong = get(client, "/news/items", **base, min_impact=70)["items"]
    assert strong and all(i["scores"]["impact"] >= 70 for i in strong)
    btc = get(client, "/news/items", **base, symbol="btc")
    assert btc["filters"]["currency"] == "BTC"
    kinds = {i["association"]["association"] for i in btc["items"]}
    assert kinds == {"direct", "market_wide"}  # the synthetic maintenance names BTC; macro / OKX ops are market-wide
    direct = get(client, "/news/items", **base, symbol="BTC-USDT-SWAP", include_market_wide="false")["items"]
    assert [i["title"] for i in direct] == ["OKX maintenance for BTC-USDT-SWAP perpetual"]
    assert direct[0]["association"]["direction"] == "neutral"


@pytest.mark.parametrize("params,category", [
    ({"category": "bogus"}, "invalid_parameter"), ({"direction": "up"}, "invalid_parameter"),
    ({"source": "decrypt"}, "invalid_parameter"), ({"symbol": "BTC/USDT"}, "invalid_symbol"),
    ({"start": "2026-11-29T00:00:00"}, "invalid_parameter"), ({"start": "2026-08-01T00:00:00Z"}, "invalid_parameter"),
    ({"as_of": "2026-11-29T00:00:00"}, "invalid_as_of"), ({"as_of": "2999-01-01T00:00:00Z"}, "invalid_as_of"),
])
def test_invalid_parameters_use_the_error_envelope(client, params, category):
    params = {"as_of": AS_OF.isoformat(), **params}
    r = client.get("/news/items", params=params)
    assert r.status_code == 422 and r.json()["error"]["category"] == category


@pytest.mark.parametrize("params", [{"hours": 0}, {"hours": 2161}, {"limit": 0}, {"limit": 201}, {"offset": 10_001},
                                    {"min_impact": 101}, {"sort": "random"}])
def test_bounds_are_enforced(client, params):
    assert client.get("/news/items", params=params).status_code == 422


def test_start_after_as_of_is_refused(client):
    r = client.get("/news/items", params={"as_of": AS_OF.isoformat(), "start": (AS_OF + H).isoformat()})
    assert r.status_code == 422 and "after as_of" in r.json()["error"]["message"]


# ------------------------------------------------------------------ point in time


def test_answers_for_a_past_as_of_never_change(client):
    seed(client)
    before = get(client, "/news/items", as_of=AS_OF.isoformat(), hours=720, limit=200)
    later = T0 + 5 * H
    extra = item("cftc_press_general", "CFTC Charges Crypto Firm in Bitcoin Fraud", link="https://www.cftc.gov/new",
                 published=T0 + H)  # published before AS_OF, first seen after it
    client.repo.ingest(SOURCES["cftc_press_general"], [extra], seen_at=later, story_window=timedelta(hours=48))
    assert get(client, "/news/items", as_of=AS_OF.isoformat(), hours=720, limit=200) == before
    after = get(client, "/news/items", as_of=(later + H).isoformat(), hours=720, limit=200)
    assert after["total_matching"] == before["total_matching"] + 1
    assert get(client, "/news/items", as_of=(T0 - H).isoformat(), hours=720)["total_matching"] == 0  # nothing seen yet


def test_item_detail_revisions_and_visibility(client):
    seed(client)
    first = get(client, "/news/items", as_of=AS_OF.isoformat(), hours=720, limit=1)["items"][0]
    detail = get(client, f"/news/items/{first['id']}", as_of=AS_OF.isoformat())
    assert detail["item"]["id"] == first["id"] and detail["item"]["revisions"][0]["revision"] == 1
    assert detail["item"]["story"][0]["id"] == first["id"]
    hidden = client.get(f"/news/items/{first['id']}", params={"as_of": (T0 - H).isoformat()})
    assert hidden.status_code == 404 and hidden.json()["error"]["category"] == "not_found"
    assert client.get("/news/items/0").status_code == 422


# ------------------------------------------------------------------ instrument, summaries, sources


def test_instrument_routes(client):
    seed(client)
    body = get(client, "/news/instrument/okx/btc-usdt-swap", as_of=AS_OF.isoformat(), hours=720)
    assert (body["exchange"], body["symbol"], body["filters"]["currency"]) == ("okx", "BTC-USDT-SWAP", "BTC")
    summary = get(client, "/news/instrument/okx/BTC-USDT-SWAP/summary", as_of=AS_OF.isoformat())
    assert list(summary["windows"]) == ["1h", "4h", "24h"] and summary["currency"] == "BTC"
    day = summary["windows"]["24h"]
    assert day["direct"] == 1 and set(day) >= {"items", "by_category", "directions", "max_impact", "top_items"}
    for bad in ("/news/instrument/okx/BTC", "/news/instrument/binance/BTC-USDT-SWAP"):
        assert client.get(bad).status_code == 422
    assert client.get("/news/instrument/okx/BTC/summary").json()["error"]["category"] == "invalid_symbol"


def test_market_summary_and_sources(client):
    seed(client)
    summary = get(client, "/news/summary", as_of=AS_OF.isoformat(), hours=168)
    assert set(summary) >= {"window", "items", "analyzed", "by_category", "by_source", "currencies", "top_items"}
    assert {"currency": "QQX", "items": 1, "directions": {"bearish": 1}} in summary["currencies"]
    sources = get(client, "/news/sources")
    assert [s["id"] for s in sources["sources"]] == list(SOURCES) and sources["scheduled_collection"] is False
    health = {s["id"]: s["health"] for s in sources["sources"]}
    assert set(health.values()) <= {"OK", "STALE"}  # collected at T0 (in the past relative to now)
    assert all(s["attribution"] and s["terms"] for s in sources["sources"])


# ------------------------------------------------------------------ infrastructure


def test_no_database_missing_tables_and_read_only(client):
    app.dependency_overrides[get_engine] = lambda: None
    for path in ("/news/items", "/news/summary", "/news/sources", "/news/items/1",
                 "/news/instrument/okx/BTC-USDT-SWAP/summary"):
        r = client.get(path)
        assert r.status_code == 503 and r.json()["error"]["category"] == "database_not_configured"
    bare = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    app.dependency_overrides[get_engine] = lambda: bare
    r = client.get("/news/items")
    assert r.status_code == 503 and r.json()["error"]["category"] == "database_error"
    bare.dispose()
    app.dependency_overrides[get_engine] = lambda: client.engine
    assert client.post("/news/items").status_code == 405 and client.delete("/news/items/1").status_code == 405


def test_routes_are_additive_and_the_stage_7_5_contracts_are_unchanged(client):
    paths = {p: sorted(ops) for p, ops in app.openapi()["paths"].items()}
    news = {p for p in paths if p.startswith("/news")}
    assert news == NEWS_ROUTES and all(paths[p] == ["get"] for p in news)
    assert OVERVIEW_KEYS == ("contract_version", "exchange", "symbol", "as_of", "components", "price_alignment",
                             "horizons", "data_quality", "limitations", "meaning")
    seed(client)  # news data present: the derivatives overview is not affected by it
    overview = get(client, "/derivatives/overview/okx/BTC-USDT-SWAP", as_of=AS_OF.isoformat())
    assert list(overview) == list(OVERVIEW_KEYS)
    assert list(overview["components"]) == ["funding", "open_interest", "long_short", "liquidations", "price"]
    assert "news" not in json.dumps(overview["components"]).lower()


# ------------------------------------------------------------------ CLI


def run_cli(c, capsys, *args, **kw):
    code = cli.main(list(args), engine=c.engine, fetcher_factory=lambda s: FakeFetcher(), okx_factory=lambda s: FakeOkx(),
                    **kw)
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_list_and_summaries_equal_the_api(client, capsys):
    seed(client)
    code, out, _ = run_cli(client, capsys, "list", "--as-of", AS_OF.isoformat(), "--hours", "720", "--rows", "200")
    assert code == 0 and json.loads(out) == get(client, "/news/items", as_of=AS_OF.isoformat(), hours=720, limit=200)
    code, out, _ = run_cli(client, capsys, "list", "--symbol", "BTC", "--as-of", AS_OF.isoformat(), "--hours", "720",
                           "--direct-only")
    assert [i["title"] for i in json.loads(out)["items"]] == ["OKX maintenance for BTC-USDT-SWAP perpetual"]
    code, out, _ = run_cli(client, capsys, "summary", "--as-of", AS_OF.isoformat(), "--hours", "168")
    assert json.loads(out) == get(client, "/news/summary", as_of=AS_OF.isoformat(), hours=168)
    code, out, _ = run_cli(client, capsys, "summary", "--symbol", "BTC", "--as-of", AS_OF.isoformat())
    assert json.loads(out) == get(client, "/news/instrument/okx/BTC-USDT-SWAP/summary", as_of=AS_OF.isoformat())


def test_cli_fetch_sources_and_analyze(client, capsys):
    clock = Clock(T0)
    code, out, _ = run_cli(client, capsys, "fetch", "--sources", "fed_press_all,cftc_press_general", clock=clock)
    report = json.loads(out)
    assert code == 0 and [s["status"] for s in report["sources"]] == ["ok", "ok"]
    code, out, _ = run_cli(client, capsys, "sources")
    assert code == 0 and {s["id"]: s["health"] for s in json.loads(out)["sources"]}["fed_press_all"] in ("OK", "STALE")
    code, out, _ = run_cli(client, capsys, "analyze", "--since", "2026-11-01T00:00:00Z")
    assert code == 0 and json.loads(out)["analyzed"] == 0  # everything was analysed during the fetch


def test_cli_exit_codes(client, capsys, monkeypatch):
    disabled = settings(news_enabled=False)
    monkeypatch.setattr(cli, "get_settings", lambda: disabled)
    assert run_cli(client, capsys, "fetch")[0] == 3
    monkeypatch.setattr(cli, "get_settings", lambda: client.settings)
    failing = FakeFetcher(failures={"https://www.cftc.gov/RSS/RSSGP/rssgp.xml": [__import__(
        "tests.news_helpers", fromlist=["server_error"]).server_error(503)]})
    code = cli.main(["fetch", "--sources", "cftc_press_general,fed_press_all"], engine=client.engine,
                    fetcher_factory=lambda s: failing, okx_factory=lambda s: FakeOkx(), clock=Clock(T0))
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and [s["status"] for s in out["sources"]] == ["failed", "ok"]
    assert run_cli(client, capsys, "fetch", "--sources", "decrypt")[0] == 2
    assert run_cli(client, capsys, "list", "--category", "bogus")[0] == 2
    assert run_cli(client, capsys, "list", "--as-of", "2999-01-01T00:00:00Z")[0] == 2
    assert run_cli(client, capsys, "summary", "--hours", "500")[0] == 2
    with pytest.raises(SystemExit) as exc:
        cli.main(["list", "--as-of", "2026-11-29T00:00:00"], engine=client.engine)  # naive timestamp
    assert exc.value.code == 2
    monkeypatch.setattr("app.database.get_engine", lambda: None)
    assert cli.main(["sources"]) == 2 and "AFA_DATABASE_URL is not set" in capsys.readouterr().err


def test_cli_run_loops_in_the_foreground_and_holds_a_single_instance_lock(client, capsys):
    clock = Clock(T0)
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock.advance(seconds=seconds)

    code, out, _ = run_cli(client, capsys, "run", "--interval", "600", "--duration", "1500",
                           "--sources", "fed_press_all", clock=clock, sleep=sleep)
    report = json.loads(out)
    assert code == 0 and report["runs"] == 3 and report["stop_reason"] == "duration_elapsed"
    assert [s["status"] for s in report["last_report"]["sources"]] == ["not_modified"]
    from app.market_data.stream.lock import SingleInstanceLock

    holder = SingleInstanceLock(client.engine, cli.LOCK_NAME)
    assert holder.try_acquire()
    try:
        assert run_cli(client, capsys, "run", "--interval", "600", "--duration", "1")[0] == 1
    finally:
        holder.release()
    assert run_cli(client, capsys, "run", "--interval", "5")[0] == 2
