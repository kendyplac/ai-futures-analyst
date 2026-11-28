"""Stage 7.1: funding statistics (math), read-only API and CLI. SYNTHETIC data; no network."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext

import pytest
from fastapi.testclient import TestClient

from app.database import get_engine
from app.derivatives.funding_analytics import FundingPoint, eight_hour_equivalent, summarize
from app.derivatives.repository import DerivativesRepository
from app.main import app
from tests.test_funding_collector import FakeOkx, contract, series, settings, snap

T = datetime(2026, 11, 28, 8, tzinfo=UTC)
H = timedelta(hours=1)


def pts(rates, hours=8):
    return [FundingPoint(T - timedelta(hours=hours * i), Decimal(r), hours * 3600) for i, r in enumerate(reversed(rates))]


# ------------------------------------------------------------------ analytics


def test_summary_statistics_are_exact():
    s = summarize(pts(["0.0001", "0.0003", "-0.0002", "0.0006"]))
    raw = s["raw"]
    assert raw["min"] == Decimal("-0.0002") and raw["max"] == Decimal("0.0006") and raw["count"] == 4
    assert raw["mean"] == Decimal("0.0002") and raw["interval_seconds"] == 8 * 3600
    assert s["latest"]["rate"] == Decimal("0.0006") and s["latest"]["rate_8h_equivalent"] == Decimal("0.0006")
    ch = s["change_from_previous"]
    assert ch["absolute"] == Decimal("0.0008") and ch["percent"] == Decimal("400") and ch["comparable"]
    with localcontext() as c:
        c.prec = 50
        values = [Decimal(x) for x in ("0.0001", "0.0003", "-0.0002", "0.0006")]
        mean = sum(values) / 4
        expected_sd = (sum((v - mean) ** 2 for v in values) / 3).sqrt()
    assert s["normalized"]["stdev"] == expected_sd  # 50 significant digits, as documented


def test_mixed_intervals_are_compared_only_normalized():
    p = [FundingPoint(T - 12 * H, Decimal("0.0001"), 8 * 3600), FundingPoint(T - 4 * H, Decimal("0.0001"), 4 * 3600),
         FundingPoint(T, Decimal("0.00002"), 3600)]
    s = summarize(p)
    assert s["raw"] is None and "mixed" in s["raw_unavailable_reason"]
    n = s["normalized"]
    assert n["min"] == Decimal("0.0001") and n["max"] == Decimal("0.0002") and n["max_time"] == T - 4 * H
    assert s["latest"]["rate_8h_equivalent"] == Decimal("0.00016")  # 0.00002 per 1 h x 8
    assert s["change_from_previous"]["comparable"] is False


def test_unknown_intervals_are_excluded_not_guessed():
    p = [FundingPoint(T - H, Decimal("0.0001"), None), FundingPoint(T, Decimal("0.0002"), 8 * 3600)]
    s = summarize(p)
    assert s["excluded_unknown_interval"] == 1 and s["normalized"]["count"] == 1 and s["raw"] is None
    assert eight_hour_equivalent(p[0]) is None


def test_extremes_need_enough_samples_and_use_zscores():
    calm = ["0.0001"] * 11 + ["0.0101"]
    s = summarize(pts(calm), zscore=3.0)
    [ext] = s["normalized"]["extremes"]
    assert ext["rate_8h_equivalent"] == Decimal("0.0101") and ext["zscore"] >= 3
    few = summarize(pts(["0.0001", "0.01"]))
    assert few["normalized"]["extremes"] is None and "needs >= 10" in few["normalized"]["extremes_reason"]
    flat = summarize(pts(["0.0001"] * 12))
    assert flat["normalized"]["stdev"] == 0 and flat["normalized"]["extremes"] is None


def test_empty_and_boundary_inputs():
    assert summarize([]) == {"count": 0, "status": "NO_DATA", "latest": None}
    one = summarize(pts(["0"]))
    assert one["count"] == 1 and "change_from_previous" not in one and one["normalized"]["stdev"] is None
    zero_base = summarize(pts(["0", "0.0001"]))
    assert zero_base["change_from_previous"]["percent"] is None  # undefined, not infinite
    for bad in (dict(zscore=0), dict(min_samples=1)):
        with pytest.raises(ValueError):
            summarize(pts(["0.1"]), **bad)


# ------------------------------------------------------------------ API


@pytest.fixture
def filled(engine, monkeypatch):
    from app.derivatives.funding import FundingCollector

    ad = FakeOkx([contract("BTC-USDT-SWAP")], [snap("BTC-USDT-SWAP", "0.0000481744138886")],
                 history={"BTC-USDT-SWAP": series("BTC-USDT-SWAP", 12)})
    now = datetime.now(UTC)
    c = FundingCollector(settings(), DerivativesRepository(engine), ad, clock=lambda: now)
    hist = series("BTC-USDT-SWAP", 12, end=now.replace(minute=0, second=0, microsecond=0) - 2 * H)
    ad.history = {"BTC-USDT-SWAP": hist}
    ad.snapshots = [snap("BTC-USDT-SWAP", "0.0000481744138886", ft=now + 2 * H, ts=now - timedelta(seconds=5))]
    c.collect_current(["BTC-USDT-SWAP"])
    c.backfill(["BTC-USDT-SWAP"], now - timedelta(days=4), now)
    import app.derivatives.api as api_mod

    monkeypatch.setattr(api_mod, "get_settings", lambda: settings())
    app.dependency_overrides[get_engine] = lambda: engine
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_api_returns_stored_settled_funding_with_exact_decimals(filled):
    r = filled.get("/derivatives/funding/okx/BTC-USDT-SWAP", params={"kind": "settled", "days": 5})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kind"] == "settled" and body["summary"]["count"] == 12 and body["freshness"]["status"] == "OK"
    assert isinstance(body["rows"][0]["rate"], str) and body["value_field"] == "realized_rate"
    assert "not a signal" in body["meaning"]
    est = filled.get("/derivatives/funding/okx/btc-usdt-swap", params={"kind": "estimate"}).json()
    assert est["rows"][0]["rate"] == "0.0000481744138886" and est["summary"]["count"] == 1


@pytest.mark.parametrize("path, params", [
    ("/derivatives/funding/binance_usdm/BTC-USDT-SWAP", {}), ("/derivatives/funding/okx/BTC-USD-SWAP", {}),
    ("/derivatives/funding/okx/BTC-USDT-SWAP", {"kind": "signal"}), ("/derivatives/funding/okx/BTC-USDT-SWAP", {"days": 0}),
    ("/derivatives/funding/okx/BTC-USDT-SWAP", {"limit": 5000}), ("/derivatives/funding/okx/BTC-USDT-SWAP", {"zscore": -1}),
])
def test_api_validation(filled, path, params):
    assert filled.get(path, params=params).status_code == 422


def test_api_without_database_and_no_data():
    app.dependency_overrides[get_engine] = lambda: None
    try:
        assert TestClient(app).get("/derivatives/funding/okx/BTC-USDT-SWAP").status_code == 503
    finally:
        app.dependency_overrides.clear()


def test_api_no_data_is_no_data(engine):
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        body = TestClient(app).get("/derivatives/funding/okx/ZZZ-USDT-SWAP").json()
    finally:
        app.dependency_overrides.clear()
    assert body["freshness"]["status"] == "NO_DATA" and body["summary"]["count"] == 0 and body["rows"] == []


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
    t = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - 2 * H
    ad = FakeOkx([contract("BTC-USDT-SWAP")], [snap("BTC-USDT-SWAP", "0.0001", ft=t + 8 * H, ts=datetime.now(UTC))],
                 history={"BTC-USDT-SWAP": series("BTC-USDT-SWAP", 10, end=t)})
    assert run_cli(["funding-current", "--symbols", "BTC-USDT-SWAP"], engine, ad, monkeypatch) == 0
    assert json.loads(capsys.readouterr().out)["stored"] == 1
    assert run_cli(["funding-history", "--symbols", "BTC-USDT-SWAP", "--days", "2"], engine, ad, monkeypatch) == 0
    [rep] = json.loads(capsys.readouterr().out)
    assert rep["save"]["inserted"] == 6
    assert run_cli(["funding-latest", "--symbols", "BTC-USDT-SWAP", "--rows", "2"], engine, None, monkeypatch) == 0
    [view] = json.loads(capsys.readouterr().out)
    assert len(view["rows"]) == 2 and view["summary"]["count"] == 6
    assert run_cli(["funding-status", "--symbols", "BTC-USDT-SWAP"], engine, None, monkeypatch) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["scheduled_collection"] is False and st["instruments"][0]["settled"]["stored_rows_in_window"] == 6
    assert run_cli(["funding-current"], engine, ad, monkeypatch, enabled=False) == 3  # disabled: refused
    assert run_cli(["funding-history", "--symbols", "BTC-USDT-SWAP", "--start", "2026-11-01T00:00:00Z",
                    "--end", "2026-10-01T00:00:00Z"], engine, ad, monkeypatch) == 2


def test_reads_are_canonical_on_every_backend():
    """PostgreSQL returns NUMERIC(38, 18) padded to its scale; the type returns the same canonical value
    as SQLite, so API output does not depend on the database (found by CI on PostgreSQL)."""
    from sqlalchemy.dialects import postgresql, sqlite

    from app.database.types import ExactDecimal

    t = ExactDecimal(38, 18)
    padded = Decimal("0.000048174413888600")
    for dialect, raw in ((postgresql.dialect(), padded), (sqlite.dialect(), "0.0000481744138886")):
        got = t.process_result_value(raw, dialect)
        assert got == padded and format(got, "f") == "0.0000481744138886"
    assert format(t.process_result_value(Decimal("100.000000000000000000"), postgresql.dialect()), "f") == "100"
