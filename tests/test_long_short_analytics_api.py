"""Stage 7.3: long/short analytics (math), read-only API and CLI. SYNTHETIC data; no network."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.database import get_engine
from app.derivatives.long_short import LongShortCollector, long_short_view
from app.derivatives.long_short_analytics import LSPoint, analyze, shares
from app.derivatives.repository import DerivativesRepository
from app.main import app
from tests.test_long_short_collector import FakeLS, bar, contract, settings

T = datetime(2026, 11, 28, 19, tzinfo=UTC)
H = timedelta(hours=1)


def pts(values, *, step=H):
    n = len(values)
    return [LSPoint(T - step * (n - 1 - i), Decimal(v) if v is not None else None) for i, v in enumerate(values)]


# ------------------------------------------------------------------ analytics


def test_changes_min_max_mean_and_previous_are_exact():
    a = analyze(pts(["2.5", "3", "2", "3.2"]), period_seconds=3600, dataset="accounts")
    assert a["status"] == "OK" and a["count"] == 4 and a["dataset"] == "accounts"
    assert a["latest"] == {"time": T, "ratio": Decimal("3.2")} and a["previous"] == {"time": T - H, "ratio": Decimal(2)}
    prev = a["change_from_previous"]
    assert prev["absolute"] == Decimal("1.2") and prev["percent"] == Decimal(60) and prev["regular"]
    win = a["change_over_window"]
    assert win["absolute"] == Decimal("0.7") and win["percent"] == Decimal(28)
    assert (a["min"], a["min_time"], a["max"], a["max_time"]) == (Decimal(2), T - H, Decimal("3.2"), T)
    assert a["mean"] == Decimal("2.675") and a["dynamics"] == {"regular_steps": 3, "up": 2, "down": 1, "flat": 0}


def test_shares_are_calculated_labelled_and_defined_for_every_finite_non_negative_ratio():
    assert shares(Decimal(3)) == {"long_share": Decimal("0.75"), "short_share": Decimal("0.25")}
    assert shares(Decimal(1)) == {"long_share": Decimal("0.5"), "short_share": Decimal("0.5")}
    s = shares(Decimal("0.8938285482846256"))
    assert abs(s["long_share"] + s["short_share"] - 1) < Decimal("1e-45")  # 50 significant digits each
    zero = shares(Decimal(0))  # ratio 0 = no net-long accounts: exactly 0 and 1, not undefined
    assert zero == {"long_share": Decimal(0), "short_share": Decimal(1)}
    assert zero["long_share"].is_zero() and zero["short_share"] == 1 and not zero["long_share"].is_signed()
    for bad in (Decimal(-1), Decimal("-0.0001"), Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), None, 0, 0.5):
        assert shares(bad) is None
    a = analyze(pts(["2", "3"]), period_seconds=3600, dataset="top_positions")
    calc = a["latest_calculated_shares"]
    assert calc["long_share"] == Decimal("0.75") and calc["share_of"] == "position size (top 5% traders)"
    assert calc["label"].startswith("calculated") and a["latest"]["ratio"] == Decimal(3)  # the ratio is kept
    assert analyze(pts(["2", "3"]), period_seconds=3600, dataset="accounts")["latest_calculated_shares"]["share_of"] == "accounts"
    to_zero = analyze(pts(["2", "0"]), period_seconds=3600, dataset="accounts")
    calc0 = to_zero["latest_calculated_shares"]
    assert (calc0["long_share"], calc0["short_share"]) == (Decimal(0), Decimal(1)) and calc0["share_of"] == "accounts"
    assert "latest_calculated_shares_reason" not in to_zero


def test_zero_base_gives_no_percent_and_missing_bars_are_not_bridged():
    z = analyze(pts(["0", "2"]), period_seconds=3600, dataset="accounts")
    assert z["change_from_previous"]["absolute"] == Decimal(2) and z["change_from_previous"]["percent"] is None
    p = pts(["1", "1.1", "1.2", "1.3"])
    del p[1]  # 17:00 missing
    g = analyze(p, period_seconds=3600, dataset="currency_accounts")
    assert g["missing_bars"] == {"expected": 4, "present": 3, "missing": 1, "first_missing_starts": [T - 2 * H]}
    assert g["dynamics"]["regular_steps"] == 1 and not g["change_over_window"]["regular"]  # 16->18 is not one period


def test_anomalies_need_samples_and_spread():
    calm = ["2.0", "2.02"] * 10 + ["2.0"]
    spike = calm[:-1] + ["2.6"]  # +30 % after +-1 % steps
    a = analyze(pts(spike), period_seconds=3600, dataset="accounts")
    assert [x["time"] for x in a["anomalies"]] == [T] and a["anomalies"][0]["zscore"] >= 3
    few = analyze(pts(spike[-5:]), period_seconds=3600, dataset="accounts")
    assert few["anomalies"] is None and "needs >= 10" in few["anomalies_reason"]
    flat = analyze(pts(["1.5"] * 14), period_seconds=3600, dataset="accounts")
    assert flat["anomalies"] is None and flat["anomalies_reason"] == "no spread in step changes"


def test_validation_empty_and_no_signal_vocabulary():
    for kw in ({"zscore": 0}, {"min_samples": 1}, {"dataset": "liquidations"}, {"period_seconds": 0}):
        args = {"period_seconds": 3600, "dataset": "accounts"} | kw
        with pytest.raises(ValueError):
            analyze([], **args)
    assert analyze([], period_seconds=3600, dataset="accounts") == {
        "dataset": "accounts", "period_seconds": 3600, "count": 0, "missing_values": 0, "status": "NO_DATA"}
    text = json.dumps(analyze(pts(["2.0", "2.1"] * 8), period_seconds=3600, dataset="top_positions"), default=str).lower()
    for word in ("bullish", "bearish", "buy", "sell", "signal", "predict", "forecast", "open a"):
        assert word not in text


# ------------------------------------------------------------------ view (dataset isolation on the read side)


def fill(engine, now):
    newest = (now - timedelta(minutes=5)).replace(minute=0, second=0, microsecond=0)  # exactly one provisional bar
    hist = {}
    for ds, sym, base in (("accounts", "BTC-USDT-SWAP", 3), ("top_accounts", "BTC-USDT-SWAP", 2),
                          ("top_positions", "BTC-USDT-SWAP", 0), ("currency_accounts", "BTC", 5)):
        hist[(ds, sym)] = [bar(ds, sym, newest - i * H, value=f"{base}.{30 - i:02d}") for i in range(30)]
    d1 = [bar("accounts", "BTC-USDT-SWAP", (newest - (i + 1) * 24 * H).replace(hour=16), value="7.7", period="1D")
          for i in range(3)]
    hist[("accounts", "BTC-USDT-SWAP")] += d1
    ad = FakeLS([contract("BTC-USDT-SWAP")], hist)
    c = LongShortCollector(settings(), DerivativesRepository(engine), ad, clock=lambda: now)
    c.backfill(["BTC-USDT-SWAP"], None, "1H", now - 26 * H, now)
    c.backfill(["BTC-USDT-SWAP"], ["accounts"], "1D", now - 5 * 24 * H, now)
    return newest


def test_view_reads_exactly_one_series(engine):
    now = datetime.now(UTC)
    fill(engine, now)
    repo = DerivativesRepository(engine)
    views = {d: long_short_view(repo, settings(), exchange="okx", symbol="BTC" if d == "currency_accounts" else "BTC-USDT-SWAP",
                                dataset=d, period="1H", as_of=now, start=now - 2 * 24 * H)
             for d in ("accounts", "top_accounts", "top_positions", "currency_accounts")}
    firsts = {d: {r["ratio"] for r in v["rows"]} for d, v in views.items()}
    assert all(a.isdisjoint(b) for x, a in firsts.items() for y, b in firsts.items() if x != y)
    assert {d: str(next(iter(v)))[0] for d, v in firsts.items()} == {
        "accounts": "3", "top_accounts": "2", "top_positions": "0", "currency_accounts": "5"}
    assert views["top_positions"]["metric"] == "top_trader_positions" and "size ratio" in views["top_positions"]["measures"]
    assert views["currency_accounts"]["scope"] == "currency" and "not market-wide" in views["currency_accounts"]["measures"]
    d1 = long_short_view(repo, settings(), exchange="okx", symbol="BTC-USDT-SWAP", dataset="accounts", period="1D",
                         as_of=now, start=now - 6 * 24 * H)
    assert {r["ratio"] for r in d1["rows"]} == {Decimal("7.7")} and d1["period_seconds"] == 86400
    assert all(v["freshness"]["status"] == "OK" for v in views.values())
    with pytest.raises(ValueError, match="unsupported period"):
        long_short_view(repo, settings(), exchange="okx", symbol="BTC", dataset="currency_accounts", period="4H", as_of=now)


def test_stale_and_no_data():
    from sqlalchemy import create_engine

    from app.database.base import Base

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    then = datetime(2026, 11, 20, 12, 30, tzinfo=UTC)
    fill(engine, then)
    repo = DerivativesRepository(engine)
    later = then + 10 * 24 * H
    v = long_short_view(repo, settings(), exchange="okx", symbol="BTC-USDT-SWAP", dataset="accounts", period="1H",
                        as_of=later, start=then - 2 * 24 * H)
    assert v["freshness"]["status"] == "STALE" and v["analytics"]["count"] > 0
    none = long_short_view(repo, settings(), exchange="okx", symbol="ZZZ-USDT-SWAP", dataset="accounts", period="1H",
                           as_of=later)
    assert none["freshness"]["status"] == "NO_DATA" and none["analytics"]["status"] == "NO_DATA" and none["rows"] == []


# ------------------------------------------------------------------ API


@pytest.fixture
def filled(engine, monkeypatch):
    now = datetime.now(UTC)
    newest = fill(engine, now)
    import app.derivatives.api as api_mod

    monkeypatch.setattr(api_mod, "get_settings", lambda: settings())
    app.dependency_overrides[get_engine] = lambda: engine
    client = TestClient(app)
    client.newest = newest
    yield client
    app.dependency_overrides.clear()


def test_api_returns_one_series_with_exact_decimals(filled):
    r = filled.get("/derivatives/long-short/okx/btc-usdt-swap", params={"dataset": "top_positions", "days": 2})
    assert r.status_code == 200, r.text
    b = r.json()
    assert (b["dataset"], b["scope"], b["metric"], b["source"], b["period"]) == (
        "top_positions", "instrument", "top_trader_positions", "okx_rubik_ls_top_pos_1H", "1H")
    assert all(isinstance(row["ratio"], str) and row["ratio"].startswith("0.") for row in b["rows"])
    assert all(row["is_final"] for row in b["rows"]) and b["rows"][-1]["slot_time"].endswith("+00:00")
    assert b["analytics"]["latest_calculated_shares"]["label"].startswith("calculated")
    assert "not a signal" in b["meaning"] and b["freshness"]["status"] == "OK"
    c = filled.get("/derivatives/long-short/okx/btc", params={"dataset": "currency_accounts", "scope": "currency"}).json()
    assert c["symbol"] == "BTC" and c["rows"][-1]["ratio"].startswith("5.")
    d1 = filled.get("/derivatives/long-short/okx/BTC-USDT-SWAP", params={"timeframe": "1D", "days": 10}).json()
    assert {row["ratio"] for row in d1["rows"]} == {"7.7"}


def test_api_provisional_and_as_of(filled):
    newest = filled.newest
    base = {"dataset": "accounts", "days": 2}
    final = filled.get("/derivatives/long-short/okx/BTC-USDT-SWAP", params=base).json()
    prov = filled.get("/derivatives/long-short/okx/BTC-USDT-SWAP", params=base | {"include_provisional": "true"}).json()
    assert len(prov["rows"]) == len(final["rows"]) + 1 and prov["rows"][-1]["is_final"] is False
    assert prov["analytics"]["count"] == final["analytics"]["count"]  # analytics: final bars only
    past = newest - 5 * H
    old = filled.get("/derivatives/long-short/okx/BTC-USDT-SWAP", params=base | {"as_of": past.isoformat()}).json()
    assert len(old["rows"]) == len(final["rows"]) - 5
    assert all(datetime.fromisoformat(row["available_at"]) <= past for row in old["rows"])


@pytest.mark.parametrize("path, params", [
    ("/derivatives/long-short/binance_usdm/BTC-USDT-SWAP", {}), ("/derivatives/long-short/okx/BTC-USD-SWAP", {}),
    ("/derivatives/long-short/okx/BTC", {"dataset": "accounts"}),
    ("/derivatives/long-short/okx/BTC-USDT-SWAP", {"dataset": "currency_accounts"}),
    ("/derivatives/long-short/okx/BTC-USDT-SWAP", {"dataset": "signals"}),
    ("/derivatives/long-short/okx/BTC-USDT-SWAP", {"dataset": "accounts", "scope": "currency"}),
    ("/derivatives/long-short/okx/BTC-USDT-SWAP", {"dataset": "top_accounts", "metric": "top_trader_positions"}),
    ("/derivatives/long-short/okx/BTC", {"dataset": "currency_accounts", "timeframe": "4H"}),
    ("/derivatives/long-short/okx/BTC-USDT-SWAP", {"timeframe": "1M"}),
    ("/derivatives/long-short/okx/BTC-USDT-SWAP", {"days": 0}), ("/derivatives/long-short/okx/BTC-USDT-SWAP", {"limit": 5000}),
    ("/derivatives/long-short/okx/BTC-USDT-SWAP", {"zscore": -1}),
    ("/derivatives/long-short/okx/BTC-USDT-SWAP", {"as_of": "2999-01-01T00:00:00Z"}),
    ("/derivatives/long-short/okx/BTC-USDT-SWAP", {"as_of": "2026-11-28T00:00:00"}),
])
def test_api_validation(filled, path, params):
    assert filled.get(path, params=params).status_code == 422


def test_api_without_database_and_no_data(engine):
    app.dependency_overrides[get_engine] = lambda: None
    try:
        assert TestClient(app).get("/derivatives/long-short/okx/BTC-USDT-SWAP").status_code == 503
        app.dependency_overrides[get_engine] = lambda: engine
        body = TestClient(app).get("/derivatives/long-short/okx/ZZZ-USDT-SWAP", params={"dataset": "top_accounts"}).json()
    finally:
        app.dependency_overrides.clear()
    assert body["freshness"]["status"] == "NO_DATA" and body["analytics"]["count"] == 0 and body["rows"] == []


def test_api_has_no_write_or_trading_routes():
    paths = {p: sorted(ops) for p, ops in app.openapi()["paths"].items() if p.startswith("/derivatives")}
    assert all(ops == ["get"] for ops in paths.values())  # read-only (later stages add more GET routes)
    assert {"/derivatives/funding/{exchange}/{symbol}", "/derivatives/open-interest/{exchange}/{symbol}",
            "/derivatives/long-short/{exchange}/{symbol}"} <= set(paths)


# ------------------------------------------------------------------ CLI


def run_cli(args, engine, adapter=None, monkeypatch=None, enabled=True):
    import app.derivatives.__main__ as cli

    monkeypatch.setattr(cli, "get_settings", lambda: settings(derivatives_enabled=enabled))
    return cli.main(args, engine=engine, adapter_factory=(lambda s: adapter) if adapter else None)


def test_cli_commands(engine, monkeypatch, capsys):
    now = datetime.now(UTC)
    newest = (now - timedelta(minutes=5)).replace(minute=0, second=0, microsecond=0)  # exactly one provisional bar
    hist = {(d, s): [bar(d, s, newest - i * H, value=f"{k}.{30 - i:02d}") for i in range(30)]
            for d, s, k in (("accounts", "BTC-USDT-SWAP", 3), ("top_accounts", "BTC-USDT-SWAP", 2),
                            ("top_positions", "BTC-USDT-SWAP", 0), ("currency_accounts", "BTC", 5))}
    ad = FakeLS([contract("BTC-USDT-SWAP")], hist)
    assert run_cli(["ls-current", "--symbols", "BTC-USDT-SWAP", "--period", "1H"], engine, ad, monkeypatch) == 0
    rep = json.loads(capsys.readouterr().out)
    assert [s["dataset"] for s in rep["series"]] == ["accounts", "top_accounts", "top_positions", "currency_accounts"]
    assert all(s["in_range"] == 2 for s in rep["series"])
    assert run_cli(["ls-backfill", "--symbols", "BTC-USDT-SWAP", "--period", "1H", "--days", "1",
                    "--datasets", "accounts,top_positions"], engine, ad, monkeypatch) == 0
    rep = json.loads(capsys.readouterr().out)
    assert [s["dataset"] for s in rep["series"]] == ["accounts", "top_positions"]
    assert run_cli(["ls-backfill", "--currencies", "BTC", "--period", "1H", "--days", "1",
                    "--datasets", "currency_accounts"], engine, ad, monkeypatch) == 0
    capsys.readouterr()
    assert run_cli(["ls-latest", "--symbols", "BTC-USDT-SWAP", "--dataset", "top_positions"], engine, None, monkeypatch) == 0
    [lat] = json.loads(capsys.readouterr().out)
    assert lat["latest"]["ratio"].startswith("0.") and lat["metric"] == "top_trader_positions"
    assert lat["latest_calculated_shares"]["label"].startswith("calculated")
    assert run_cli(["ls-history", "--symbols", "BTC", "--dataset", "currency_accounts", "--rows", "3"], engine, None, monkeypatch) == 0
    [hist_view] = json.loads(capsys.readouterr().out)
    assert len(hist_view["rows"]) == 3 and "analytics" not in hist_view and hist_view["scope"] == "currency"
    assert run_cli(["ls-analytics", "--symbols", "BTC-USDT-SWAP", "--days", "2"], engine, None, monkeypatch) == 0
    [ana] = json.loads(capsys.readouterr().out)
    assert "rows" not in ana and ana["analytics"]["status"] == "OK" and ana["dataset"] == "accounts"
    assert run_cli(["ls-status", "--symbols", "BTC-USDT-SWAP", "--currencies", "BTC", "--timeframes", "1H,4H"],
                   engine, None, monkeypatch) == 0
    st = json.loads(capsys.readouterr().out)
    by = {(e["symbol"], e["dataset"]): e for e in st["series"]}
    assert st["scheduled_collection"] is False and len(by) == 4
    assert by[("BTC", "currency_accounts")]["4H"]["freshness"]["status"] == "UNSUPPORTED"
    assert by[("BTC-USDT-SWAP", "accounts")]["1H"]["freshness"]["status"] == "OK"
    assert by[("BTC-USDT-SWAP", "top_accounts")]["4H"]["freshness"]["status"] == "NO_DATA"
    # exit codes: disabled 3, invalid request 2, collection error 1
    assert run_cli(["ls-current", "--symbols", "BTC-USDT-SWAP"], engine, ad, monkeypatch, enabled=False) == 3
    assert run_cli(["ls-backfill", "--symbols", "BTC-USDT-SWAP", "--period", "1M", "--days", "1"], engine, ad, monkeypatch) == 2
    assert run_cli(["ls-backfill", "--symbols", "BTC-USDT-SWAP", "--period", "1H", "--days", "1", "--datasets", "x"],
                   engine, ad, monkeypatch) == 2
    assert run_cli(["ls-history", "--symbols", "BTC", "--dataset", "currency_accounts", "--timeframe", "4H"],
                   engine, None, monkeypatch) == 2
    assert run_cli(["ls-status", "--timeframes", "weekly"], engine, None, monkeypatch) == 2
    capsys.readouterr()
    from app.market_data.errors import ExchangeError, FailureCategory

    bad = FakeLS([contract("BTC-USDT-SWAP")], hist, errors={("accounts", "BTC-USDT-SWAP"): ExchangeError(FailureCategory.TIMEOUT)})
    assert run_cli(["ls-current", "--symbols", "BTC-USDT-SWAP", "--period", "1H"], engine, bad, monkeypatch) == 1
