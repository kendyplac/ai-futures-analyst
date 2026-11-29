"""Stage 7.4: liquidation analytics (math), read-only API and CLI. SYNTHETIC data; no network."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.database import get_engine
from app.derivatives.liquidations import instrument_counts, liquidation_record, liquidation_view
from app.derivatives.liquidations_analytics import analyze, coverage_summary
from app.derivatives.models import CoverageInterval
from app.derivatives.repository import DerivativesRepository
from app.main import app
from app.market_data.models import LiquidationEvent
from tests.stream_helpers import ScriptedConnect
from tests.test_liquidations_collector import ARG, Adapter, contract, det, frame, settings

H = timedelta(hours=1)
M = timedelta(minutes=1)


def event(sym, t, side="long", sz="2", px="100", loss="0", delay=timedelta(seconds=1)):
    ev = LiquidationEvent("okx", "SWAP", sym, "sell" if side == "long" else "buy", side, side, Decimal(sz), Decimal(px),
                          Decimal(loss) if loss is not None else None, None, t, "okx_ws_liquidation_orders")
    return ev, t + delay


def fill(engine, now):
    """3 h window: covered 0-60 min and 90-180 min (a 30 min outage); events in both sessions + a late one."""
    repo = DerivativesRepository(engine)
    t0 = now - 3 * H
    repo.save_coverage(CoverageInterval("okx", "liquidations", "SWAP", "okx_ws_liquidation_orders", t0, t0 + H, t0 + H,
                                        "connection_closed(code=1006)"))
    repo.save_coverage(CoverageInterval("okx", "liquidations", "SWAP", "okx_ws_liquidation_orders", t0 + 90 * M,
                                        now - 30 * 1e-6 * M))
    btc, eth = contract("BTC-USDT-SWAP"), contract("ETH-USDT-SWAP", ct_val="0.1")
    recs = [liquidation_record(*event("BTC-USDT-SWAP", t0 + 10 * M, "long", "2", "59000"), btc),
            liquidation_record(*event("BTC-USDT-SWAP", t0 + 20 * M, "short", "0.5", "59100", "1.5"), btc),
            liquidation_record(*event("BTC-USDT-SWAP", t0 + 100 * M, "long", "4", "58900"), btc),
            liquidation_record(*event("BTC-USDT-SWAP", t0 + 70 * M, "long", "1", "58950", None,
                                      delay=50 * M), btc),  # happened in the outage, delivered late
            liquidation_record(*event("ETH-USDT-SWAP", t0 + 30 * M, "short", "7", "3000"), eth)]
    repo.save(recs)
    return t0


# ------------------------------------------------------------------ analytics


def test_counts_sides_units_buckets_and_delivery(engine):
    now = datetime(2026, 11, 28, 12, tzinfo=UTC)
    t0 = fill(engine, now)
    v = liquidation_view(DerivativesRepository(engine), settings(), exchange="okx", symbol="BTC-USDT-SWAP", as_of=now,
                         start=t0, bucket_seconds=3600)
    a = v["analytics"]
    assert a["events"] == 4 and a["status"] == "OK"
    lo, sh = a["by_side"]["long"], a["by_side"]["short"]
    assert (lo["events"], lo["contracts"], lo["coin_by_currency"]) == (3, Decimal(7), {"BTC": Decimal("0.07")})
    assert (sh["events"], sh["contracts"], sh["coin_by_currency"]) == (1, Decimal("0.5"), {"BTC": Decimal("0.005")})
    assert a["size_contracts"] == {"min": Decimal("0.5"), "max": Decimal(4), "mean": Decimal("1.875"),
                                   "unit": "contracts of this instrument"}
    assert a["bankruptcy_price"]["currency"] == "USDT" and a["bankruptcy_price"]["min"] == Decimal(58900)
    bl = a["bankruptcy_loss"]
    assert bl == {"events_with_value": 3, "nonzero": 1, "sum_as_published": Decimal("1.5"), "currency": None,
                  "note": "OKX bkLoss; currency not documented"}
    assert a["delivery"]["late_events"] == 1 and a["delivery"]["events_outside_coverage"] == 1
    # hour buckets 09-10 (+10, +20 min), 10-11 (+70 late, +100 min), 11-12 (none)
    assert [b["events"] for b in a["buckets"]] == [2, 2, 0] and [b["long"] for b in a["buckets"]] == [1, 2, 0]
    cov = [round(b["coverage"], 3) for b in a["buckets"]]
    assert cov == [1.0, 0.5, 1.0]  # the outage (10:00-10:30) is visible per bucket; 11-12: covered, zero events
    assert a["latest"][0]["event_time"] == t0 + 100 * M  # newest first
    c = v["coverage"]
    assert c["sessions"] == 2 and c["reconnects"] == 1 and c["gap_count"] >= 1
    assert c["gaps"][0]["start"] == t0 + H and c["gaps"][0]["end"] == t0 + 90 * M
    assert c["end_reasons"] == {"connection_closed(code=1006)": 1} and c["open_session"]
    assert 0.8 < c["fraction"] < 0.85  # 150 of 180 min
    assert v["freshness"]["status"] == "PARTIAL" and "not the last liquidation" in v["freshness"]["basis"]


def test_instruments_are_never_mixed_and_counts_only_across_instruments(engine):
    now = datetime(2026, 11, 28, 12, tzinfo=UTC)
    t0 = fill(engine, now)
    eth = liquidation_view(DerivativesRepository(engine), settings(), exchange="okx", symbol="ETH-USDT-SWAP", as_of=now,
                           start=t0)["analytics"]
    assert eth["events"] == 1 and eth["by_side"]["short"]["coin_by_currency"] == {"ETH": Decimal("0.7")}
    with pytest.raises(ValueError, match="per instrument"):
        analyze([type("R", (), {"symbol": s})() for s in ("A", "B")], [], start=t0, end=now)
    counts = instrument_counts(engine, exchange="okx", as_of=now, start=t0, end=now)
    assert counts == [{"symbol": "BTC-USDT-SWAP", "events": 4, "long_liquidations": 3, "short_liquidations": 1},
                      {"symbol": "ETH-USDT-SWAP", "events": 1, "long_liquidations": 0, "short_liquidations": 1}]
    assert all("contracts" not in row for row in counts)  # sizes of different contracts are never added


def test_no_lookahead_side_filter_and_empty_window(engine):
    now = datetime(2026, 11, 28, 12, tzinfo=UTC)
    t0 = fill(engine, now)
    repo = DerivativesRepository(engine)
    early = liquidation_view(repo, settings(), exchange="okx", symbol="BTC-USDT-SWAP", as_of=t0 + 75 * M, start=t0)
    assert early["analytics"]["events"] == 2  # the late event (ts 70 min) was delivered at 120 min
    assert early["end"] == t0 + 75 * M and early["coverage"]["open_session"] is False
    shorts = liquidation_view(repo, settings(), exchange="okx", symbol="BTC-USDT-SWAP", as_of=now, start=t0, side="short")
    assert shorts["analytics"]["events"] == 1 and all(r["liquidated_side"] == "short" for r in shorts["rows"])
    none = liquidation_view(repo, settings(), exchange="okx", symbol="SOL-USDT-SWAP", as_of=now, start=t0)
    assert none["analytics"]["status"] == "NO_EVENTS" and "not evidence of none" in none["analytics"]["note"]
    assert none["coverage"]["sessions"] == 2  # coverage is the stream's, not the instrument's
    nothing = liquidation_view(repo, settings(), exchange="okx", symbol="BTC-USDT-SWAP", as_of=t0 - H, start=t0 - 2 * H)
    assert nothing["freshness"]["status"] == "NO_DATA" and nothing["coverage"]["fraction"] == 0.0
    later = liquidation_view(repo, settings(), exchange="okx", symbol="BTC-USDT-SWAP", as_of=now + 2 * H, start=now)
    assert later["freshness"]["status"] == "STALE"
    with pytest.raises(ValueError):
        liquidation_view(repo, settings(), exchange="okx", symbol="BTC-USDT-SWAP", as_of=now, start=now)
    with pytest.raises(ValueError, match="too many buckets"):
        liquidation_view(repo, settings(), exchange="okx", symbol="BTC-USDT-SWAP", as_of=now, start=now - 30 * 24 * H,
                         bucket_seconds=60)


def test_coverage_summary_edges():
    t0 = datetime(2026, 11, 28, tzinfo=UTC)
    iv = CoverageInterval("okx", "liquidations", "SWAP", "s", t0 + 10 * M, t0 + 20 * M)
    s = coverage_summary([iv], t0, t0 + H, t0 + H)
    assert [(g["start"], g["end"]) for g in s["gaps"]] == [(t0, t0 + 10 * M), (t0 + 20 * M, t0 + H)]
    assert s["gaps"][-1]["open_ended"] and round(s["fraction"], 6) == round(10 / 60, 6) and s["reconnects"] == 0
    empty = coverage_summary([], t0, t0 + H, t0 + H)
    assert empty["fraction"] == 0.0 and empty["gap_count"] == 1 and empty["sessions"] == 0
    text = json.dumps(s, default=str).lower()
    assert "sample" in text and not any(w in text for w in ("buy signal", "sell signal", "bullish", "bearish"))


# ------------------------------------------------------------------ API


@pytest.fixture
def client(engine, monkeypatch):
    now = datetime.now(UTC)
    t0 = fill(engine, now)
    import app.derivatives.api as api_mod

    monkeypatch.setattr(api_mod, "get_settings", lambda: settings())
    app.dependency_overrides[get_engine] = lambda: engine
    c = TestClient(app)
    c.t0, c.now = t0, now
    yield c
    app.dependency_overrides.clear()


def test_api_returns_exact_decimals_utc_and_coverage(client):
    r = client.get("/derivatives/liquidations/okx/btc-usdt-swap", params={"hours": 4})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["symbol"] == "BTC-USDT-SWAP" and b["analytics"]["events"] == 4 and len(b["rows"]) == 4
    row = b["rows"][-1]
    assert row["size_contracts"] == "4" and row["size_coin"] == "0.04" and row["bankruptcy_price"] == "58900"
    assert row["event_time"].endswith("+00:00") and row["price_ccy"] == "USDT"
    assert b["coverage"]["sessions"] == 2 and "sample" in b["meaning"] and b["limitations"]
    assert b["analytics"]["by_side"]["long"]["contracts"] == "7"


def test_api_window_as_of_and_side(client):
    t0 = client.t0
    p = {"start": (t0 - H).isoformat(), "end": (t0 + 75 * M).isoformat()}
    b = client.get("/derivatives/liquidations/okx/BTC-USDT-SWAP", params=p).json()
    assert b["analytics"]["events"] == 3  # as_of = now: the late event (ts +70 min) is known by now
    asof = client.get("/derivatives/liquidations/okx/BTC-USDT-SWAP",
                      params={"start": t0.isoformat(), "as_of": (t0 + 75 * M).isoformat()}).json()
    assert asof["analytics"]["events"] == 2 and asof["end"] == (t0 + 75 * M).isoformat()  # end capped at as_of
    assert client.get("/derivatives/liquidations/okx/BTC-USDT-SWAP",
                      params={"hours": 4, "side": "short"}).json()["analytics"]["events"] == 1


@pytest.mark.parametrize("path, params", [
    ("/derivatives/liquidations/binance_usdm/BTC-USDT-SWAP", {}), ("/derivatives/liquidations/okx/BTC-USD-SWAP", {}),
    ("/derivatives/liquidations/okx/BTC-USDT-SWAP", {"hours": 0}),
    ("/derivatives/liquidations/okx/BTC-USDT-SWAP", {"hours": 1000}),
    ("/derivatives/liquidations/okx/BTC-USDT-SWAP", {"side": "both"}),
    ("/derivatives/liquidations/okx/BTC-USDT-SWAP", {"bucket_seconds": 10}),
    ("/derivatives/liquidations/okx/BTC-USDT-SWAP", {"limit": 5000}),
    ("/derivatives/liquidations/okx/BTC-USDT-SWAP", {"as_of": "2999-01-01T00:00:00Z"}),
    ("/derivatives/liquidations/okx/BTC-USDT-SWAP", {"as_of": "2026-11-28T00:00:00"}),
    ("/derivatives/liquidations/okx/BTC-USDT-SWAP", {"start": "2026-11-28T00:00:00"}),
    ("/derivatives/liquidations/okx/BTC-USDT-SWAP", {"start": "2026-11-28T10:00:00Z", "end": "2026-11-28T09:00:00Z"}),
    ("/derivatives/liquidations/okx/BTC-USDT-SWAP", {"hours": 720, "bucket_seconds": 60}),
])
def test_api_validation(client, path, params):
    assert client.get(path, params=params).status_code == 422


def test_api_without_database_no_data_and_get_only(engine):
    app.dependency_overrides[get_engine] = lambda: None
    try:
        assert TestClient(app).get("/derivatives/liquidations/okx/BTC-USDT-SWAP").status_code == 503
        app.dependency_overrides[get_engine] = lambda: engine
        b = TestClient(app).get("/derivatives/liquidations/okx/ZZZ-USDT-SWAP").json()
    finally:
        app.dependency_overrides.clear()
    assert b["freshness"]["status"] == "NO_DATA" and b["analytics"]["events"] == 0 and b["rows"] == []
    paths = {p: sorted(ops) for p, ops in app.openapi()["paths"].items() if p.startswith("/derivatives")}
    assert paths == {"/derivatives/funding/{exchange}/{symbol}": ["get"],
                     "/derivatives/open-interest/{exchange}/{symbol}": ["get"],
                     "/derivatives/long-short/{exchange}/{symbol}": ["get"],
                     "/derivatives/liquidations/{exchange}/{symbol}": ["get"],
                     "/derivatives/open-interest/{exchange}/{symbol}/changes": ["get"],
                     "/derivatives/long-short/{exchange}/{symbol}/changes": ["get"],
                     "/derivatives/funding/{exchange}/{symbol}/changes": ["get"],
                     "/derivatives/liquidations/{exchange}/{symbol}/windows": ["get"],
                     "/derivatives/price-oi/{exchange}/{symbol}/changes": ["get"],
                     "/derivatives/overview/{exchange}/{symbol}": ["get"]}


# ------------------------------------------------------------------ CLI


def run_cli(args, engine, monkeypatch, *, enabled=True, adapter=None, connect=None):
    import app.derivatives.__main__ as cli

    monkeypatch.setattr(cli, "get_settings", lambda: settings(derivatives_enabled=enabled))
    return cli.main(args, engine=engine, adapter_factory=(lambda s: adapter) if adapter else None, ws_connect=connect)


def test_cli_start_reads_and_exit_codes(engine, monkeypatch, capsys):
    def ack_and_push(ws, message):
        if message == "ping":
            ws.push("pong")
            return
        ws.push(json.dumps({"event": "subscribe", "arg": ARG, "connId": "t"}))
        ws.push(frame(("BTC-USDT-SWAP", det(datetime.now(UTC) - timedelta(seconds=3)))))

    connect = ScriptedConnect(on_send=ack_and_push)
    adapter = Adapter([contract("BTC-USDT-SWAP")])
    assert run_cli(["liquidations-start", "--duration", "0.5"], engine, monkeypatch, adapter=adapter, connect=connect) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["stop_reason"] == "duration_elapsed" and rep["inserted"] == 1 and "not all liquidations" in rep["limitations"]
    assert run_cli(["liquidations-latest", "--symbols", "BTC-USDT-SWAP"], engine, monkeypatch) == 0
    [lat] = json.loads(capsys.readouterr().out)
    assert lat["events_in_window"] == 1 and lat["latest"][0]["size_contracts"] == "2"
    assert run_cli(["liquidations-history", "--symbols", "BTC-USDT-SWAP", "--hours", "2"], engine, monkeypatch) == 0
    [hist] = json.loads(capsys.readouterr().out)
    assert len(hist["rows"]) == 1 and "analytics" not in hist
    assert run_cli(["liquidations-analytics", "--symbols", "BTC-USDT-SWAP", "--bucket", "600"], engine, monkeypatch) == 0
    [ana] = json.loads(capsys.readouterr().out)
    assert "rows" not in ana and ana["analytics"]["bucket_seconds"] == 600
    assert run_cli(["liquidations-status"], engine, monkeypatch) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["scheduled_collection"] is False and st["coverage"]["sessions"] == 1
    assert st["events_per_instrument"][0]["symbol"] == "BTC-USDT-SWAP"
    # exit codes
    assert run_cli(["liquidations-start", "--duration", "1"], engine, monkeypatch, enabled=False, adapter=adapter,
                   connect=connect) == 3
    capsys.readouterr()
    assert run_cli(["liquidations-start", "--duration", "0"], engine, monkeypatch, adapter=adapter, connect=connect) == 2
    assert run_cli(["liquidations-start", "--duration", "1", "--symbols", "AAPL-USDT-SWAP"], engine, monkeypatch,
                   adapter=adapter, connect=connect) == 1
    capsys.readouterr()
    assert run_cli(["liquidations-history", "--symbols", "BTC-USDT-SWAP", "--hours", "0"], engine, monkeypatch) == 2
    assert run_cli(["liquidations-analytics", "--symbols", "BTC-USDT-SWAP", "--hours", "720", "--bucket", "60"],
                   engine, monkeypatch) == 2
    failing = ScriptedConnect([OSError("down")] * 30)
    assert run_cli(["liquidations-start", "--duration", "10"], engine, monkeypatch, adapter=adapter, connect=failing) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["stop_reason"].startswith("circuit_open")


def test_cli_exit_code_is_1_when_events_were_unsavable(engine, monkeypatch, capsys):
    """M-1: a run that lost events must not report success."""
    def ack_and_push(ws, message):
        if message == "ping":
            ws.push("pong")
            return
        ws.push(json.dumps({"event": "subscribe", "arg": ARG, "connId": "t"}))
        ws.push(frame(("BTC-USDT-SWAP", det(datetime.now(UTC) - timedelta(seconds=3)))))

    monkeypatch.setattr(DerivativesRepository, "save", lambda self, records: (_ for _ in ()).throw(ValueError("does not fit")))
    rc = run_cli(["liquidations-start", "--duration", "0.5"], engine, monkeypatch,
                 adapter=Adapter([contract("BTC-USDT-SWAP")]), connect=ScriptedConnect(on_send=ack_and_push))
    rep = json.loads(capsys.readouterr().out)
    assert rc == 1 and rep["events_unsavable"] == 1 and rep["unsaved"] == 0
