"""Stage 14.1: instrument checks (public order books and specifications), per-coin readiness under fixed admission
rules, the staged target universe (5 / 10 / 15), the admission gate at start, the tick's outage backfill and
scaling, the atomic tick lock, macro / news refresh, live vs catch-up evaluation, health context and backups.
Nothing touches the network; order-book parsing uses a REAL recorded OKX response."""

import json
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base, get_engine
from app.database.models import DerivativeFundingRate, DerivativeOpenInterest
from app.main import app
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.models import OrderBook
from app.market_data.timeframes import Timeframe
from app.paper_trading import engine as pe
from app.paper_trading import strategies as st
from app.paper_trading.backup import BackupError, backup
from app.paper_trading.views import (
    evaluation_view,
    health_view,
    metrics_view,
    trades_view,
)
from app.research import collect as col
from app.research import instruments as ins
from tests.test_okx_adapter import make_okx, real, routes
from tests.test_paper_trading import (  # noqa: F401
    BTC,
    FLAT,
    T0,
    H,
    M,
    Script,
    ev,
    put,
    settings,
    version,
)

FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)


# ------------------------------------------------------------------ OKX: order books and specifications


def test_order_book_parses_the_real_public_response():
    body = json.loads((FIX / "okx_real_books_btc_5.json").read_text())
    okx = make_okx(routes({"/api/v5/market/books": body}))
    book = okx.fetch_order_book("BTC-USDT-SWAP", 5)
    assert book.bids[0] == (D("59639.9"), D("367.39")) and book.asks[0] == (D(59640), D("71.69"))
    assert len(book.bids) == len(book.asks) == 5 and book.source == "okx_rest_books"
    with pytest.raises(ValueError):
        okx.fetch_order_book("BTC-USDT-SWAP", 401)


@pytest.mark.parametrize("bids,asks", [
    ([["100", "1", "0", "1"], ["101", "1", "0", "1"]], [["102", "1", "0", "1"]]),  # bids not descending
    ([["100", "1", "0", "1"]], [["100", "1", "0", "1"]]),  # crossed
    ([["100", "-1", "0", "1"]], [["101", "1", "0", "1"]]),  # negative size
])
def test_invalid_order_books_are_rejected_never_repaired(bids, asks):
    body = {"code": "0", "msg": "", "data": [{"bids": bids, "asks": asks, "ts": "1796170000000"}]}
    with pytest.raises(ExchangeError) as exc:
        make_okx(routes({"/api/v5/market/books": body})).fetch_order_book("X-USDT-SWAP", 5)
    assert exc.value.category is FailureCategory.MALFORMED_RESPONSE


def test_instrument_specifications_are_returned_as_published():
    okx = make_okx(routes({"/api/v5/public/instruments": real("instruments_subset")}))
    specs = okx.fetch_instrument_specs(["BTC-USDT-SWAP", "NOPE-USDT-SWAP"])
    assert set(specs) == {"BTC-USDT-SWAP"}
    b = specs["BTC-USDT-SWAP"]
    assert (b["ctVal"], b["lotSz"], b["minSz"], b["tickSz"], b["ctType"], b["settleCcy"]) == \
        ("0.01", "0.01", "0.01", "0.1", "linear", "USDT")
    assert st.INSTRUMENTS["BTC-USDT-SWAP"] == {"contract_value": b["ctVal"], "lot_size": b["lotSz"],
                                               "min_size": b["minSz"], "tick_size": b["tickSz"]}


# ------------------------------------------------------------------ cost arithmetic and assessment


def book(bids, asks):
    return OrderBook("okx", "X", tuple((D(p), D(c)) for p, c in bids), tuple((D(p), D(c)) for p, c in asks),
                     NOW, "test")


def test_walking_the_book_is_exact_and_never_extrapolates():
    asks = ((D(100), D(10)), (D(101), D(10)))  # contract value 1: 1000 + 1010 USDT of depth
    assert ins.walk_book(asks, D(1), D(1000)) == D(100)
    avg = ins.walk_book(asks, D(1), D(1505))  # 10 at 100, 5 at 101
    assert avg == D(1505) / (D(10) + D(505) / D(101))
    assert ins.walk_book(asks, D(1), D(5000)) is None


def test_book_metrics_spread_and_costs():
    m = ins.book_metrics(book([("99.9", "1000")], [("100.1", "1000")]), D(1), (1000,))
    assert m["spread_bps"] == pytest.approx(20.0) and m["fills"]["1000"]["buy_cost_bps"] == pytest.approx(10.0)
    assert m["fills"]["1000"]["buy_impact_bps"] == 0.0
    assert ins.book_metrics(book([], []), D(1))["status"] == "empty_book"


SPEC = {"state": "live", "ctType": "linear", "settleCcy": "USDT", "ctVal": "1", "lotSz": "1", "minSz": "1",
        "tickSz": "0.01"}


def snap(cost):
    f = {str(n): {"buy_cost_bps": cost, "sell_cost_bps": cost, "buy_impact_bps": 0, "sell_impact_bps": 0}
         for n in ins.NOTIONALS}
    return {"status": "ok", "mid": 100, "spread_bps": 2 * cost, "fills": f}


@pytest.mark.parametrize("cost,status", [(1.0, "ok"), (6.0, "warning"), (20.0, "failed")])
def test_assess_compares_measured_costs_with_the_assumptions(cost, status):
    from app.backtesting.config import DEFAULT_SCENARIOS

    got, res = ins.assess(SPEC, [snap(cost)] * 3, ins.cost_assumptions(DEFAULT_SCENARIOS))
    assert got == status and res["fees"]["measured"] is False
    assert res["measured"]["price_step_bps"] == pytest.approx(1.0)


def test_assess_not_listed_and_incomplete_specifications():
    from app.backtesting.config import DEFAULT_SCENARIOS

    a = ins.cost_assumptions(DEFAULT_SCENARIOS)
    assert ins.assess(None, [], a)[0] == "not_listed"
    status, res = ins.assess({**SPEC, "state": "suspend", "tickSz": None}, [snap(1)], a)
    assert status == "failed" and any("specification incomplete" in r for r in res["reasons"])


class FakeAdapter:
    def __init__(self, broken=()):
        self.broken = set(broken)

    def fetch_instrument_specs(self, symbols):
        return {s: dict(SPEC) for s in symbols if not s.startswith("GONE")}

    def fetch_order_book(self, symbol, depth):
        if symbol in self.broken:
            raise ExchangeError(FailureCategory.TIMEOUT, "slow")
        return book([("99.99", "100000")], [("100.01", "100000")])


def test_run_check_isolates_failures_and_stores_append_only(engine):
    rows = ins.run_check(FakeAdapter(broken={"B-USDT-SWAP"}), ["A-USDT-SWAP", "B-USDT-SWAP", "GONE-USDT-SWAP"],
                         samples=2, interval_seconds=0, sleep=lambda s: None, clock=lambda: NOW)
    assert [r["status"] for r in rows] == ["ok", "failed", "not_listed"]
    ins.store_checks(engine, rows)
    ins.store_checks(engine, ins.run_check(FakeAdapter(), ["A-USDT-SWAP"], samples=1, interval_seconds=0,
                                           sleep=lambda s: None, clock=lambda: NOW + H))
    view = ins.checks_view(engine, symbols=["A-USDT-SWAP", "B-USDT-SWAP", "C-USDT-SWAP"])
    by = {i["symbol"]: i for i in view["instruments"]}
    assert by["A-USDT-SWAP"]["checked_at"] == NOW + H and by["C-USDT-SWAP"]["status"] == "never_checked"
    assert by["B-USDT-SWAP"]["status"] == "failed"


# ------------------------------------------------------------------ readiness


def seed_ready(engine, symbol, now=NOW, *, short=None, gap=None, oi=True):
    for tf in Timeframe:
        if tf is Timeframe.M1:
            continue
        n = ins.CONVERGED_CANDLES
        start = tf.floor(now) - tf.delta * n
        rows = [FLAT] * n
        if short == tf.value:
            rows = rows[: n // 2]
            start = tf.floor(now) - tf.delta * len(rows)
        put(engine, rows, symbol=symbol, start=start, tf=tf)
        if gap == tf.value:
            from sqlalchemy import delete

            from app.database.models import MarketCandle

            with Session(engine) as s, s.begin():
                s.execute(delete(MarketCandle).where(MarketCandle.symbol == symbol, MarketCandle.timeframe == tf.value,
                                                     MarketCandle.open_time == start + tf.delta * 5))
    with Session(engine) as s, s.begin():
        if oi:
            for period, sec in ins.OI_PERIODS.items():
                end = now - timedelta(hours=1)
                s.add(DerivativeOpenInterest(exchange="okx", symbol=symbol, source=f"okx_rubik_oi_{period}",
                                             slot_time=end, event_time=end, period_start=end - timedelta(seconds=sec),
                                             period_end=end, period_seconds=sec, available_at=end, received_at=end,
                                             is_final=True, oi_contracts=D(1)))
        t = now - timedelta(hours=8)
        s.add(DerivativeFundingRate(exchange="okx", symbol=symbol, source="okx_rest_funding_history", slot_time=t,
                                    event_time=t, period_seconds=0, available_at=t, received_at=t, is_final=True,
                                    kind="settled", funding_time=t, rate=D("0.0001")))
    ins.store_checks(engine, [{"symbol": symbol, "checked_at": now - H, "status": "ok",
                               "check_version": ins.CHECK_VERSION,
                               "result": {"reasons": [], "warnings": [], "measured": {"spread_bps_median": 1}}}])


def status_of(engine, symbol, now=NOW):
    return ins.readiness(engine, [symbol], now=now)[0]


def test_a_complete_coin_is_admissible_with_only_the_documented_warnings(engine):
    seed_ready(engine, "SOL-USDT-SWAP")
    r = status_of(engine, "SOL-USDT-SWAP")
    assert r["status"] == "ADMISSIBLE_WITH_WARNINGS" and not r["failures"]
    assert all("long/short" in w for w in r["warnings"])  # nothing else is missing
    assert r["candles"]["5m"]["final_candles"] == 661 and r["candles"]["5m"]["missing_in_latest_window"] == 0


@pytest.mark.parametrize("kw,needle", [
    ({"short": "15m"}, "15m: 330 final candles"), ({"gap": "1h"}, "1h: 1 missing candles"),
    ({"oi": False}, "open interest 1H"),
])
def test_missing_history_gaps_or_open_interest_are_not_admissible(engine, kw, needle):
    seed_ready(engine, "SOL-USDT-SWAP", **kw)
    r = status_of(engine, "SOL-USDT-SWAP")
    assert r["status"] == "NOT_ADMISSIBLE" and any(needle in f for f in r["failures"]), r["failures"]


def test_a_stale_or_missing_instrument_check_is_not_admissible(engine):
    seed_ready(engine, "SOL-USDT-SWAP")
    assert "instrument check is 8 days old" in " ".join(status_of(engine, "SOL-USDT-SWAP", NOW + timedelta(days=8))
                                                       ["failures"])
    assert "no instrument check" in status_of(engine, "AVAX-USDT-SWAP")["failures"][0]


def test_short_daily_history_and_unknown_news_entities_are_warnings(engine):
    seed_ready(engine, "ZEC-USDT-SWAP", short="1d")
    r = status_of(engine, "ZEC-USDT-SWAP")
    assert r["status"] == "ADMISSIBLE_WITH_WARNINGS" and r["news_entity"] == "unknown"
    assert any(w.startswith("1d: 330 candles") for w in r["warnings"])
    assert r["candles"]["1d"]["missing_in_latest_window"] == 0  # a young series is short, not gapped


def test_backtest_results_are_reported_but_never_admit_a_coin(engine):
    from app.database.models import BacktestRun

    seed_ready(engine, "SOL-USDT-SWAP", oi=False)
    great = {"segments": [{"name": "in_sample"}], "scenarios": {"base": {"in_sample": {"metrics": {
        "trades": 500, "expectancy_r": 2.0, "expectancy_r_bootstrap": {"ci95": [1.5, 2.5]}}}}}}
    with Session(engine) as s, s.begin():
        s.add(BacktestRun(created_at=NOW, completed_at=NOW, status="completed", engine_version="x", start_at=T0,
                          end_at=NOW, symbols=["SOL-USDT-SWAP"], timeframes=["1H"], config={}, config_hash="0" * 64,
                          rules_versions={}, parameters={}, data_fingerprint={}, decisions_count=1, trades_count=500,
                          summary={}, result=great, run_hash="h"))
    view = ins.readiness_view(engine, symbols=["SOL-USDT-SWAP"], now=NOW)
    coin = view["coins"][0]
    assert coin["status"] == "NOT_ADMISSIBLE" and coin["backtests"][0]["segments"]["training"]["base"]["trades"] == 500
    assert "NEVER used for admission" in view["rules"][-1]


# ------------------------------------------------------------------ staged universe and the admission gate


def test_the_target_universe_and_its_stages_are_fixed_in_the_owner_order():
    assert ins.TARGET_COINS == ("BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "ZEC", "HYPE", "NEAR", "PEPE", "ADA",
                                "LINK", "LTC", "AVAX", "SUI")
    assert [len(v) for v in ins.STAGES.values()] == [5, 10, 15] and ins.STAGES[10][:5] == ins.STAGES[5]
    for n in (5, 10, 15):
        d = st.DEFINITIONS[f"forward-u{n}-1"]
        assert d.status == "frozen_forward" and d.requires_admission and d.symbols == st.UNIVERSE_STAGES[n]
        assert d.symbols == ins.STAGES[n] and all(s in st.INSTRUMENTS for s in d.symbols)
        cfg = st.materialize(d, settings())
        base = st.materialize(st.DEFINITIONS["forward-candidate-1"], settings())
        same = {k for k in cfg if cfg[k] == base[k]}
        assert set(cfg) - same <= {"version", "description", "symbols", "instruments", "evidence"}
    with pytest.raises(ins.InstrumentError):
        ins.symbols_for(7, None)


def test_existing_versions_are_unchanged_by_the_new_instruments():
    # forward-candidate-1 as frozen on 2026-12-01 (default settings): adding coins must not change its hash
    cfg = st.materialize(st.DEFINITIONS["forward-candidate-1"], settings())
    assert st.config_hash(cfg) == "8357d18bf943114a7c7d35a715a5866ddd4226651afe1021759836c52fcd7c5b"


def test_a_version_requiring_admission_starts_only_when_every_coin_is_admissible(engine, monkeypatch):
    pe.freeze(engine, settings(), "forward-u5-1", now=NOW)
    with pytest.raises(st.StrategyError, match="not admissible: BTC-USDT-SWAP: no instrument check"):
        pe.start_run(engine, "forward-u5-1", now=NOW)
    from app.research import instruments as mod

    monkeypatch.setattr(mod, "readiness", lambda e, symbols, now: [
        {"symbol": s, "status": "ADMISSIBLE_WITH_WARNINGS", "failures": []} for s in symbols])
    out = pe.start_run(engine, "forward-u5-1", now=NOW)
    assert out["admission"] == dict.fromkeys(st.UNIVERSE_STAGES[5], "ADMISSIBLE_WITH_WARNINGS")


# ------------------------------------------------------------------ tick: backfill after an outage, scaling


def test_the_tick_plan_reaches_back_after_an_outage_and_scales_to_15_symbols(engine):
    put(engine, [FLAT] * 3, start=NOW - timedelta(days=3, minutes=15), tf=Timeframe.M5)
    items, _ = pe.tick_plan(engine, [BTC], NOW)
    days = {(i.dataset, i.series): i.days for i in items}
    assert days[("candles", "5m")] == 4  # newest stored 3 days ago -> 3 + 1
    assert days[("candles", "1d")] == pe.TICK_MAX_BACKFILL_DAYS  # nothing stored: the cap, never more
    assert days[("open_interest", "4H")] == pe.TICK_MAX_BACKFILL_DAYS
    put(engine, [FLAT], start=NOW - timedelta(minutes=10), tf=Timeframe.M5)
    assert {(i.dataset, i.series): i.days for i in pe.tick_plan(engine, [BTC], NOW)[0]}[("candles", "5m")] == 1
    items15, limits15 = pe.tick_plan(engine, list(ins.TARGET_UNIVERSE), NOW)  # 180 items: no PlanError
    assert len(items15) == 15 * 12 <= limits15["max_items"]
    assert all(1 <= i.days <= pe.TICK_MAX_BACKFILL_DAYS for i in items15)
    assert col.stored_state(engine, col.Item("candles", BTC, "5m", 1), NOW)["last"] is not None


# ------------------------------------------------------------------ the tick lock is atomic


def test_concurrent_tick_starts_never_both_acquire(stream_engine):
    results, barrier = [], threading.Barrier(4)

    def go():
        barrier.wait()
        try:
            results.append(pe._acquire(stream_engine, NOW))
        except pe.PaperError:
            results.append("refused")
        except Exception as exc:  # noqa: BLE001 - a lock timeout would also be a refusal, never a second tick
            results.append(f"error {type(exc).__name__}")

    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(isinstance(r, int) for r in results) == 1, results


# ------------------------------------------------------------------ macro / news refresh


def test_context_refresh_is_optional_due_based_and_isolated(engine):
    s = settings(macro_enabled=True, news_enabled=False)
    calls = []

    def macro():
        calls.append("macro")
        return {"sources": [{"source": "fed_calendar", "status": "ok"}]}

    out = pe.refresh_context(engine, s, now=NOW, collectors={"macro": macro, "news": lambda: 1 / 0})
    assert out["macro"]["status"] == "completed" and out["news"]["status"] == "disabled" and calls == ["macro"]
    s2 = settings(macro_enabled=True, news_enabled=True)

    def broken():
        raise RuntimeError("feed down")

    out = pe.refresh_context(engine, s2, now=NOW, collectors={"macro": broken, "news": broken})
    assert out["macro"]["status"] == "failed" and "feed down" in out["news"]["error"]
    from app.database.models import MacroSourceState

    with Session(engine) as ss, ss.begin():
        ss.add(MacroSourceState(source="fed_calendar", last_attempt_at=NOW - H, consecutive_failures=0))
    assert pe.refresh_context(engine, s, now=NOW, collectors={"macro": macro})["macro"]["status"] == "not_due"


# ------------------------------------------------------------------ live vs catch-up, health


def test_catch_up_trades_are_reported_apart_and_not_in_the_verdict(engine, version):  # noqa: F811
    s = settings(derivatives_enabled=True)
    name = version("t-141")
    pe.freeze(engine, s, name, now=T0)
    run = pe.start_run(engine, name, now=T0)["run_id"]
    put(engine, [FLAT, (100, 104, 99, 103), (103, 106, 102, 105), (105, 116, 104, 115), FLAT])
    pe.advance_run(engine, s, run, now=T0 + 5 * H + M, evaluator=Script({(BTC, T0 + H): ev("LONG")}))
    trades = trades_view(engine, run)["trades"]
    assert len(trades) == 1 and trades[0]["decision_mode"] == "catch_up"  # decided 4 h after the bar closed
    m = metrics_view(engine, run)
    assert m["closed_trades"] == 1 and m["by_decision_mode"]["catch_up"]["closed_trades"] == 1
    assert m["by_decision_mode"]["live"]["closed_trades"] == 0
    e = evaluation_view(engine, run, now=T0 + 6 * H)
    assert e["observed"]["live"]["closed_trades"] == 0 and e["observed"]["all_trades"]["closed_trades"] == 1
    assert e["verdict"].startswith("INSUFFICIENT DATA") and "LIVE trades only" in e["verdict_basis"]


def test_status_and_evaluation_never_mix_live_and_catch_up(engine, version):  # noqa: F811
    """Regression (audit 2026-12-02, views.py status): the trade count came from LIVE trades while expectancy and
    profit came from ALL trades. Each group now carries its own count, expectancy and PnL."""
    from app.paper_trading.views import status_view

    s = settings(derivatives_enabled=True)
    name = version("t-mix")
    pe.freeze(engine, s, name, now=T0)
    run = pe.start_run(engine, name, now=T0)["run_id"]
    put(engine, [FLAT, (100, 104, 99, 103), (103, 106, 102, 105), (105, 116, 104, 115), FLAT])
    pe.advance_run(engine, s, run, now=T0 + 5 * H + M, evaluator=Script({(BTC, T0 + H): ev("LONG")}))
    trade = trades_view(engine, run)["trades"][0]
    assert trade["decision_mode"] == "catch_up"
    st = status_view(engine, now=T0 + 6 * H)["active_runs"][0]
    assert not {"closed_trades", "expectancy_r", "net_profit", "max_drawdown_percent"} & set(st)  # nothing mixed
    assert st["live"]["closed_trades"] == 0 and st["live"]["expectancy_r"] is None and st["live"]["net_pnl"] == 0
    r = round(float(D(trade["r_net"])), 6)
    assert st["catch_up"]["closed_trades"] == 1 and st["catch_up"]["expectancy_r"] == r
    assert st["catch_up"]["net_pnl"] == D(trade["net_pnl"]) and st["catch_up"]["profit_factor"] is None
    assert st["all_trades"]["closed_trades"] == 1 and st["all_trades"]["expectancy_r"] == r
    o = evaluation_view(engine, run, now=T0 + 6 * H)["observed"]
    assert set(o) == {"days", "live", "catch_up", "all_trades"}
    assert o["catch_up"]["win_rate"] == 1.0 and o["live"]["win_rate"] is None
    m = metrics_view(engine, run)["by_decision_mode"]
    assert m["catch_up"]["costs"] > 0 and m["live"]["costs"] == 0


def test_health_watches_the_run_symbols_and_the_macro_news_context(engine, version):  # noqa: F811
    name = version("t-health", symbols=("SOL-USDT-SWAP",))
    pe.freeze(engine, settings(), name, now=T0)
    pe.start_run(engine, name, now=T0)
    h = health_view(engine, now=NOW)
    assert {x["symbol"] for x in h["series"]} == {"SOL-USDT-SWAP"}
    assert any("macro calendar coverage" in w for w in h["warnings"])
    assert any("no news item first seen" in w for w in h["warnings"])
    assert h["context"]["news"]["status"] == "stale"


# ------------------------------------------------------------------ backup


def test_sqlite_backup_is_verified_and_never_overwrites(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    Base.metadata.create_all(eng)
    put(eng, [FLAT] * 3)
    out = backup(eng, tmp_path / "copy.sqlite", now=NOW)
    assert out["status"] == "verified" and out["integrity_check"] == "ok" and out["tables"]["market_candles"] == 3
    assert out["counts_equal_to_source"]
    with pytest.raises(BackupError, match="never overwrites"):
        backup(eng, tmp_path / "copy.sqlite", now=NOW)
    restored = create_engine(f"sqlite:///{tmp_path / 'copy.sqlite'}")
    from app.market_data.repository import CandleRepository

    assert len(CandleRepository(restored).get_candles("okx", BTC, Timeframe.H1, limit=10)) == 3


def test_postgres_backup_is_refused_with_the_server_tool_hint(stream_engine):
    if stream_engine.dialect.name != "postgresql":
        pytest.skip("the PostgreSQL refusal is checked on PostgreSQL")
    with pytest.raises(BackupError, match="pg_dump"):
        backup(stream_engine, "/nonexistent/x", now=NOW)


# ------------------------------------------------------------------ CLI and API


@pytest.fixture
def client(engine):
    app.dependency_overrides[get_engine] = lambda: engine
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_research_cli_and_api_agree_and_checks_are_opt_in(engine, client, capsys, monkeypatch):
    from app.research import __main__ as cli

    seed_ready(engine, "SOL-USDT-SWAP")
    monkeypatch.setattr(cli, "get_settings", lambda: settings())
    assert cli.main(["instruments", "--stage", "5", "--check"], engine=engine, clock=lambda: NOW) == 3
    assert cli.main(["instruments", "--symbols", "SOL-USDT-SWAP"], engine=engine, clock=lambda: NOW) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == client.get("/research/instruments", params={"symbols": "SOL-USDT-SWAP"}).json()
    assert cli.main(["readiness", "--stage", "5"], engine=engine, clock=lambda: NOW) == 0
    view = json.loads(capsys.readouterr().out)
    assert [c["symbol"] for c in view["coins"]] == list(ins.STAGES[5]) and "summary" in view
    assert client.get("/research/readiness", params={"stage": 7}).status_code == 422
    assert client.get("/research/readiness", params={"stage": 5}).status_code == 200


def test_live_check_cli_stores_with_an_injected_adapter(engine, capsys, monkeypatch):
    from app.research import __main__ as cli

    monkeypatch.setattr(cli, "get_settings", lambda: settings(derivatives_enabled=True))
    import argparse

    args = argparse.Namespace(cmd="instruments", stage=None, symbols="A-USDT-SWAP", check=True, samples=1,
                              interval=0.0)
    monkeypatch.setattr(cli, "parse_symbols", lambda text, s: [text])
    assert cli._instruments(args, engine, settings(derivatives_enabled=True), lambda: NOW, lambda s: None,
                            adapter=FakeAdapter()) == 0
    assert json.loads(capsys.readouterr().out)["instruments"][0]["status"] == "ok"


def test_backup_cli_refuses_postgres_and_reports_sqlite(tmp_path, capsys):
    from app.paper_trading import __main__ as pcli

    eng = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    Base.metadata.create_all(eng)
    assert pcli.main(["backup", "--to", str(tmp_path / "b.sqlite")], engine=eng, clock=lambda: NOW) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "verified"
    assert pcli.main(["backup", "--to", str(tmp_path / "b.sqlite")], engine=eng, clock=lambda: NOW) == 3


def test_paper_status_lists_universe_versions_as_startable_only_with_admission(engine):
    from app.paper_trading.views import strategies_view

    defined = {d["version"]: d for d in strategies_view(engine)["defined_in_code"]}
    assert defined["forward-u15-1"]["requires_admission"] and len(defined["forward-u15-1"]["symbols"]) == 15
    assert not defined["forward-candidate-1"]["requires_admission"]


def test_no_order_execution_in_the_new_code():
    root = Path(__file__).resolve().parents[1] / "app"
    for path in (root / "research" / "instruments.py", root / "paper_trading" / "backup.py"):
        text = path.read_text().lower()
        for word in ("/api/v5/trade", "/api/v5/account", "place_order", "api_secret", "passphrase", "withdraw("):
            assert word not in text, f"{path.name}: {word}"
    assert "httpx" not in (root / "research" / "instruments.py").read_text()  # only through the adapter
    assert httpx  # imported for the fixtures of the adapter tests


def test_the_instrument_list_is_fetched_once_per_collection_run():
    calls = []

    class Adapter:
        name = "okx"

        def list_contracts(self):
            calls.append(1)
            return ["contracts"]

        def fetch_open_interest_history(self, *a):
            return "delegated"

    cache = {}
    first, second = col.SharedContracts(Adapter(), cache), col.SharedContracts(Adapter(), cache)
    assert first.list_contracts() == second.list_contracts() == ["contracts"] and len(calls) == 1
    assert second.fetch_open_interest_history() == "delegated" and second.name == "okx"
    assert col.SharedContracts(Adapter(), {}).list_contracts() and len(calls) == 2  # a new run fetches again


def test_historical_segments_are_never_presented_as_independent_out_of_sample():
    """Regression (audit 2026-12-02): the later, already examined period was shown as plain "out_of_sample". The stored
    key stays (results and run hashes are unchanged) but every view labels it and says it is not independent."""
    from app.backtesting import views as bv
    from app.research.instruments import SEGMENT_NAMES

    assert bv.segment_info("out_of_sample") == {
        "segment_label": bv.SEGMENT_LABELS["out_of_sample"], "independent_out_of_sample": False}
    assert "NOT an independent out-of-sample" in bv.SEGMENT_LABELS["out_of_sample"]
    assert all(not bv.segment_info(k)["independent_out_of_sample"] for k in bv.SEGMENTS)
    assert SEGMENT_NAMES["out_of_sample"] == "later_period_seen"
