"""Stage 7.2: open-interest analytics (math), read-only API and CLI. SYNTHETIC data; no network."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.database import get_engine
from app.derivatives.api import oi_series, parse_units
from app.derivatives.open_interest import SOURCE_CURRENT, OpenInterestCollector, history_source
from app.derivatives.open_interest_analytics import OIPoint, analyze, pct_change
from app.derivatives.repository import DerivativesRepository
from app.main import app
from tests.test_open_interest_collector import FakeOI, bar, contract, settings, snap

T = datetime(2026, 11, 28, 10, tzinfo=UTC)
H = timedelta(hours=1)


def pts(values, *, step=H, coin_ccy="BTC", usd=True):
    n = len(values)
    return [OIPoint(T - step * (n - 1 - i), Decimal(v) if v is not None else None,
                    Decimal(v) / 100 if v is not None else None, coin_ccy,
                    Decimal(v) * 590 if v is not None and usd else None, "USD" if usd else None)
            for i, v in enumerate(values)]


# ------------------------------------------------------------------ analytics


def test_percent_change_needs_a_positive_base():
    assert pct_change(Decimal(100), Decimal(110)) == Decimal(10)
    assert pct_change(Decimal(0), Decimal(5)) is None and pct_change(Decimal(-1), Decimal(5)) is None
    assert pct_change(Decimal(3), Decimal(4)) == Decimal("33.333333333333333333333333333333333333333333333333")


def test_changes_min_max_mean_are_exact_per_unit():
    a = analyze(pts(["1000", "1100", "990", "1210"]), period_seconds=3600)
    c = a["units"]["contracts"]
    assert c["status"] == "OK" and c["unit"] == "contracts" and c["count"] == 4
    assert c["latest"] == {"time": T, "value": Decimal(1210)}
    prev = c["change_from_previous"]
    assert prev["absolute"] == Decimal(220) and prev["percent"].quantize(Decimal("0.0001")) == Decimal("22.2222")
    assert prev["regular"] and prev["elapsed_seconds"] == 3600
    win = c["change_over_window"]
    assert win["from"] == Decimal(1000) and win["absolute"] == Decimal(210) and win["percent"] == Decimal(21)
    assert (c["min"], c["min_time"], c["max"], c["max_time"]) == (Decimal(990), T - H, Decimal(1210), T)
    assert c["mean"] == Decimal("1075")
    k, u = a["units"]["coin"], a["units"]["usd"]
    assert k["currency"] == "BTC" and k["latest"]["value"] == Decimal("12.10") and k["mean"] == Decimal("10.75")
    assert u["currency"] == "USD" and u["unit"].startswith("USD notional") and u["latest"]["value"] == Decimal(1210 * 590)
    assert c["dynamics"] == {"regular_steps": 3, "up": 2, "down": 1, "flat": 0}


def test_missing_values_are_skipped_never_zero_and_gaps_are_not_bridged():
    p = pts(["1000", None, "1200", "1200"])
    p.pop(1)  # a missing bar (gap) ...
    p.insert(1, OIPoint(T - 2 * H, Decimal(1100), None, None, None, None))  # ... and a bar with only contracts
    p = [p[0]] + p[2:]  # drop it again: 07:00, 09:00, 10:00 (08:00 missing)
    a = analyze(p, period_seconds=3600)
    c = a["units"]["contracts"]
    assert a["missing_bars"] == {"expected": 4, "present": 3, "missing": 1, "first_missing_starts": [T - 2 * H]}
    assert c["dynamics"] == {"regular_steps": 1, "up": 0, "down": 0, "flat": 1}  # 07->09 is not one period
    assert c["change_from_previous"]["regular"] and not c["change_over_window"]["regular"]
    only = [OIPoint(T - H, Decimal(5), None, None, None, None), OIPoint(T, Decimal(6), None, None, Decimal(9), "USD")]
    b = analyze(only, period_seconds=3600)
    assert b["units"]["coin"]["status"] == "NO_DATA" and b["units"]["coin"]["missing_values"] == 2
    assert b["units"]["usd"]["count"] == 1 and "change_from_previous" not in b["units"]["usd"]


def test_zero_base_gives_no_percent():
    a = analyze(pts(["0", "5"]), period_seconds=3600)["units"]["contracts"]
    assert a["change_from_previous"]["absolute"] == Decimal(5) and a["change_from_previous"]["percent"] is None
    assert a["dynamics"]["regular_steps"] == 0


def test_currencies_are_never_mixed():
    p = pts(["1", "2"])
    p[0] = OIPoint(p[0].time, p[0].contracts, p[0].coin, "ETH", p[0].usd, "USD")
    a = analyze(p, period_seconds=3600)["units"]["coin"]
    assert a["status"] == "MIXED_CURRENCY" and a["currencies"] == ["BTC", "ETH"] and "mean" not in a


def test_anomalies_need_samples_spread_and_bar_series():
    calm = ["1000", "1010"] * 10 + ["1000"]
    spike = calm[:-1] + ["1300"]  # last step +30 % after +-1 % steps
    a = analyze(pts(spike), period_seconds=3600)["units"]["contracts"]
    assert [x["time"] for x in a["anomalies"]] == [T] and a["anomalies"][0]["zscore"] >= 3 and a["zscore_threshold"] == 3
    assert a["dynamics"]["regular_steps"] == 20
    few = analyze(pts(spike[-6:]), period_seconds=3600)["units"]["contracts"]
    assert few["anomalies"] is None and "needs >= 10" in few["anomalies_reason"]
    flat = analyze(pts(["5"] * 15), period_seconds=3600)["units"]["contracts"]
    assert flat["anomalies"] is None and flat["anomalies_reason"] == "no spread in step changes"
    snaps = analyze(pts(spike, step=timedelta(minutes=7)), period_seconds=0)
    assert snaps["missing_bars"] is None and snaps["units"]["contracts"]["anomalies"] is None
    assert "dynamics" not in snaps["units"]["contracts"]
    strict = analyze(pts(spike), period_seconds=3600, zscore=4.5)["units"]["contracts"]
    assert strict["anomalies"] == [] and a["anomalies"][0]["zscore"] < Decimal("4.5")  # threshold is applied as given


def test_validation_empty_and_no_signal_vocabulary():
    with pytest.raises(ValueError):
        analyze([], period_seconds=3600, zscore=0)
    with pytest.raises(ValueError):
        analyze([], period_seconds=3600, units=("btc",))
    with pytest.raises(ValueError):
        analyze([], period_seconds=3600, units=())
    empty = analyze([], period_seconds=3600, units=("usd",))
    assert empty == {"count": 0, "status": "NO_DATA", "units": {"usd": {"status": "NO_DATA"}}}
    text = json.dumps(analyze(pts(["1000", "1010"] * 8), period_seconds=3600), default=str).lower()
    for word in ("bullish", "bearish", "buy", "sell", "signal", "long", "short", "predict", "forecast"):
        assert word not in text


def test_series_and_units_parsing():
    assert oi_series("snapshot") == (SOURCE_CURRENT, 0)
    assert oi_series("1H") == (history_source("1H"), 3600) and oi_series("1Dutc") == ("okx_rubik_oi_1Dutc", 86400)
    for bad in ("1M", "1h", "", "hourly"):
        with pytest.raises(ValueError):
            oi_series(bad)
    assert parse_units("USD, coin,usd") == ("usd", "coin")
    for bad in ("", "btc", "contracts,notional"):
        with pytest.raises(ValueError):
            parse_units(bad)


# ------------------------------------------------------------------ API


def hours_back(sym, n, newest, base=1000):
    return [bar(sym, newest - i * H, c=str(base + n - i), k=str((base + n - i) / 100), u=str((base + n - i) * 590))
            for i in range(n)]


@pytest.fixture
def filled(engine, monkeypatch):
    now = datetime.now(UTC)
    newest = (now - timedelta(minutes=5)).replace(minute=0, second=0, microsecond=0)  # exactly one provisional bar
    ad = FakeOI([contract("BTC-USDT-SWAP")], [snap("BTC-USDT-SWAP", "3220104.83000001492", "32201.0483000001492",
                                                   "1912355856.4404088606896", ts=now - timedelta(seconds=5))],
                history={"BTC-USDT-SWAP": hours_back("BTC-USDT-SWAP", 30, newest)})
    c = OpenInterestCollector(settings(), DerivativesRepository(engine), ad, clock=lambda: now)
    c.collect_current(["BTC-USDT-SWAP"])
    c.backfill(["BTC-USDT-SWAP"], "1H", now - 26 * H, now)
    import app.derivatives.api as api_mod

    monkeypatch.setattr(api_mod, "get_settings", lambda: settings())
    app.dependency_overrides[get_engine] = lambda: engine
    client = TestClient(app)
    client.newest = newest
    yield client
    app.dependency_overrides.clear()


def test_api_snapshot_exact_decimals_and_units(filled):
    r = filled.get("/derivatives/open-interest/okx/btc-usdt-swap")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["timeframe"] == "snapshot" and body["period_seconds"] == 0 and body["freshness"]["status"] == "OK"
    [row] = body["rows"]
    assert row["oi_contracts"] == "3220104.83000001492" and row["oi_coin"] == "32201.0483000001492"
    assert row["oi_coin_ccy"] == "BTC" and row["oi_usd"] == "1912355856.4404088606896" and row["oi_usd_ccy"] == "USD"
    assert "not a signal" in body["meaning"] and body["analytics"]["units"]["contracts"]["anomalies"] is None
    usd = filled.get("/derivatives/open-interest/okx/BTC-USDT-SWAP", params={"units": "usd"}).json()
    assert set(usd["analytics"]["units"]) == {"usd"} and "oi_contracts" not in usd["rows"][0] and "oi_coin" not in usd["rows"][0]


def test_api_bars_final_only_by_default_and_no_lookahead(filled):
    newest = filled.newest
    body = filled.get("/derivatives/open-interest/okx/BTC-USDT-SWAP", params={"timeframe": "1H", "days": 2}).json()
    assert body["source"] == "okx_rubik_oi_1H" and body["period_seconds"] == 3600
    times = [row["slot_time"] for row in body["rows"]]
    assert all(row["is_final"] for row in body["rows"]) and body["analytics"]["count"] == len(times)
    assert newest.isoformat().replace("+00:00", "") not in "".join(times)  # the open bar is provisional
    prov = filled.get("/derivatives/open-interest/okx/BTC-USDT-SWAP",
                      params={"timeframe": "1H", "days": 2, "include_provisional": "true"}).json()
    assert len(prov["rows"]) == len(times) + 1 and prov["rows"][-1]["is_final"] is False
    assert prov["analytics"]["count"] == len(times)  # analytics use final bars only
    past = (newest - 5 * H).isoformat()
    old = filled.get("/derivatives/open-interest/okx/BTC-USDT-SWAP", params={"timeframe": "1H", "days": 2, "as_of": past}).json()
    assert all(datetime.fromisoformat(r["available_at"]) <= newest - 5 * H for r in old["rows"])
    assert len(old["rows"]) == len(times) - 5


@pytest.mark.parametrize("path, params", [
    ("/derivatives/open-interest/binance_usdm/BTC-USDT-SWAP", {}), ("/derivatives/open-interest/okx/BTC-USD-SWAP", {}),
    ("/derivatives/open-interest/okx/BTC-USDT-SWAP", {"timeframe": "1M"}),
    ("/derivatives/open-interest/okx/BTC-USDT-SWAP", {"units": "btc"}),
    ("/derivatives/open-interest/okx/BTC-USDT-SWAP", {"days": 0}),
    ("/derivatives/open-interest/okx/BTC-USDT-SWAP", {"limit": 5000}),
    ("/derivatives/open-interest/okx/BTC-USDT-SWAP", {"zscore": -1}),
    ("/derivatives/open-interest/okx/BTC-USDT-SWAP", {"as_of": "2999-01-01T00:00:00Z"}),
    ("/derivatives/open-interest/okx/BTC-USDT-SWAP", {"as_of": "2026-11-28T00:00:00"}),
])
def test_api_validation(filled, path, params):
    assert filled.get(path, params=params).status_code == 422


def test_api_without_database_and_no_data(engine):
    app.dependency_overrides[get_engine] = lambda: None
    try:
        assert TestClient(app).get("/derivatives/open-interest/okx/BTC-USDT-SWAP").status_code == 503
        app.dependency_overrides[get_engine] = lambda: engine
        body = TestClient(app).get("/derivatives/open-interest/okx/ZZZ-USDT-SWAP", params={"timeframe": "1D"}).json()
    finally:
        app.dependency_overrides.clear()
    assert body["freshness"]["status"] == "NO_DATA" and body["analytics"]["count"] == 0 and body["rows"] == []


def test_api_has_no_write_or_trading_routes():
    paths = {p: sorted(ops) for p, ops in app.openapi()["paths"].items() if p.startswith("/derivatives")}
    assert all(ops == ["get"] for ops in paths.values())  # read-only (later stages add more GET routes)
    assert {"/derivatives/funding/{exchange}/{symbol}", "/derivatives/open-interest/{exchange}/{symbol}"} <= set(paths)


# ------------------------------------------------------------------ CLI


def run_cli(args, engine, adapter=None, monkeypatch=None, enabled=True):
    import app.derivatives.__main__ as cli

    monkeypatch.setattr(cli, "get_settings", lambda: settings(derivatives_enabled=enabled))
    return cli.main(args, engine=engine, adapter_factory=(lambda s: adapter) if adapter else None)


def test_cli_commands(engine, monkeypatch, capsys):
    now = datetime.now(UTC)
    newest = (now - timedelta(minutes=5)).replace(minute=0, second=0, microsecond=0)  # exactly one provisional bar
    ad = FakeOI([contract("BTC-USDT-SWAP")], [snap("BTC-USDT-SWAP", ts=now - timedelta(seconds=5))],
                history={"BTC-USDT-SWAP": hours_back("BTC-USDT-SWAP", 30, newest)})
    assert run_cli(["oi-current", "--symbols", "BTC-USDT-SWAP"], engine, ad, monkeypatch) == 0
    assert json.loads(capsys.readouterr().out)["stored"] == 1
    assert run_cli(["oi-backfill", "--symbols", "BTC-USDT-SWAP", "--period", "1H", "--days", "1"], engine, ad, monkeypatch) == 0
    [rep] = json.loads(capsys.readouterr().out)
    expected = sum(1 for i in range(30) if newest - i * H >= now - timedelta(days=1))  # bars inside the 1-day window
    assert rep["in_range"] == expected and rep["provisional"] == 1 and rep["save"]["inserted"] == rep["in_range"]
    assert run_cli(["oi-latest", "--symbols", "BTC-USDT-SWAP"], engine, None, monkeypatch) == 0
    [latest] = json.loads(capsys.readouterr().out)
    assert latest["latest"]["oi_contracts"] == "1000" and latest["source"] == SOURCE_CURRENT
    assert run_cli(["oi-history", "--symbols", "BTC-USDT-SWAP", "--rows", "3", "--units", "usd"], engine, None, monkeypatch) == 0
    [hist] = json.loads(capsys.readouterr().out)
    assert len(hist["rows"]) == 3 and "analytics" not in hist and set(hist["rows"][0]) >= {"oi_usd", "oi_usd_ccy"}
    assert "oi_contracts" not in hist["rows"][0]
    assert run_cli(["oi-analytics", "--symbols", "BTC-USDT-SWAP", "--days", "2"], engine, None, monkeypatch) == 0
    [ana] = json.loads(capsys.readouterr().out)
    assert "rows" not in ana and ana["analytics"]["units"]["contracts"]["dynamics"]["up"] >= 20
    assert run_cli(["oi-status", "--symbols", "BTC-USDT-SWAP", "--timeframes", "snapshot,1H,1D"], engine, None, monkeypatch) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["scheduled_collection"] is False and st["instruments"][0]["1D"]["freshness"]["status"] == "NO_DATA"
    assert st["instruments"][0]["snapshot"]["stored_rows_in_window"] == 1
    assert run_cli(["oi-current"], engine, ad, monkeypatch, enabled=False) == 3  # disabled: refused
    assert run_cli(["oi-backfill", "--symbols", "BTC-USDT-SWAP", "--period", "1M", "--days", "1"], engine, ad, monkeypatch) == 2
    assert run_cli(["oi-history", "--symbols", "BTC-USDT-SWAP", "--timeframe", "1M"], engine, None, monkeypatch) == 2
    assert run_cli(["oi-status", "--timeframes", "weekly"], engine, None, monkeypatch) == 2
