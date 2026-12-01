"""Stage 14: forward paper testing - strategy versions (immutable, hashed, status), forward decisions (point in time,
bar closes after the start, no duplicates, waiting for / never filling missing candles, NO TRADE reasons), simulated
positions (entry at the next open, stop, partial take profits, costs, funding, sizing, MAE / MFE), portfolio limits,
append-only events, conflicts, interruption and recovery, the tick lock and collection, stop. SIMULATED only.

A scripted evaluator stands in for the production engines where a test needs a specific signal; one test runs the
REAL production evaluator and checks the forward record equals the backtest replay of the same bar."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.backtesting.simulator import Bar
from app.database.models import (
    ForwardDecision,
    ForwardRun,
    MarketCandle,
    PaperEquityPoint,
    PaperPosition,
    PaperPositionEvent,
    PaperTick,
    StrategyVersion,
)
from app.market_data.models import Candle
from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe
from app.paper_trading import engine as pe
from app.paper_trading import strategies as st
from app.paper_trading.views import (
    INSUFFICIENT,
    breakdown_view,
    equity_view,
    evaluation_view,
    metrics_view,
    no_trade_view,
    verdict_for,
)

BTC, ETH = "BTC-USDT-SWAP", "ETH-USDT-SWAP"
T0 = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
H = timedelta(hours=1)
M = timedelta(minutes=1)


def settings(**kw):
    from app.config import Settings

    return Settings(_env_file=None, **kw)


def put(engine, rows, *, symbol=BTC, start=T0, final=True, tf=Timeframe.H1):
    """Candles with exact OHLC: rows[i] = (open, high, low, close) for the bar starting at start + i bars."""
    out = []
    for i, (o, h, lo, c) in enumerate(rows):
        t = start + tf.delta * i
        out.append(Candle(exchange="okx", symbol=symbol, timeframe=tf, open_time=t,
                          close_time=t + tf.delta - timedelta(milliseconds=1), open=D(str(o)), high=D(str(h)),
                          low=D(str(lo)), close=D(str(c)), volume=D(10), quote_volume=None, trade_count=None,
                          is_final=final, source="test"))
    CandleRepository(engine).save_candles(out)


FLAT = (100, 101, 99, 100)


def ev(decision="NO_TRADE", *, entry="100", stop="95", targets=("105", "110", "115"), risk="APPROVED",
       reasons=("score_below_threshold",), score=60, regime="BULLISH_TREND", funding=None):
    """A minimal evaluation in the shape of app.backtesting.replay.evaluate."""
    direction = {"LONG": "up", "SHORT": "down"}.get(decision)
    assessment = {"rules_version": "risk-rules-1", "decision": risk if decision != "NO_TRADE" else "NO_TRADE",
                  "block_reasons": [] if decision != "NO_TRADE" and risk in ("APPROVED", "REDUCED") else
                  ["signal_no_trade" if decision == "NO_TRADE" else "excessive_volatility"],
                  "cautions": [], "suitability": 1.0, "entry_reference": entry, "direction": decision,
                  "stop": {"price": stop}, "execution_costs": {"fee_per_unit": "0.1"},
                  "take_profits": [{"price": t, "valid": True, "reward_risk_after_fees": 2.9} for t in targets]}
    result = {"rules_version": "signal-rules-1", "decision": decision, "direction": direction, "score": score,
              "raw_score": score / 100, "quality": 80, "coverage": 1.0,
              "no_trade_reasons": [{"rule": r} for r in reasons] if decision == "NO_TRADE" else [],
              "cautions": [], "components": {"technical": {"status": "ok", "score": 0.6, "weight": 0.5}},
              "timeframe_alignment": {"countertrend": False}}
    return {"inputs": {"technical": {"primary": {"trend": {"classification": regime}, "freshness": "fresh"}}},
            "result": result, "signal_input_hash": "x" * 64,
            "risk_inputs": {"market": {"volatility_state": "NORMAL_VOLATILITY", "atr_percent": "1"},
                            "funding": {"status": "OK" if funding else "MISSING", "rate_8h_equivalent": funding}},
            "assessment": assessment, "levels": assessment}


class Script:
    """Scripted evaluator: {(symbol, decision_time): ev(...)}; NO TRADE otherwise. Records every call."""

    def __init__(self, plan=None, fail=None):
        self.plan, self.fail, self.calls = plan or {}, fail or {}, []

    def __call__(self, engine, settings, *, symbol, timeframe, at, signal_params, risk_params, ai_mode, tick_size):
        self.calls.append((symbol, timeframe, at, ai_mode))
        if (symbol, at) in self.fail:
            raise self.fail[(symbol, at)]
        return self.plan.get((symbol, at), ev())


@pytest.fixture
def version(monkeypatch):
    """Register test versions (1H only) next to the real ones."""
    defs = dict(st.DEFINITIONS)

    def add(name, status="frozen_forward", **kw):
        defs[name] = st.Definition(name, status, f"test {name}", symbols=kw.pop("symbols", (BTC,)),
                                   timeframes=("1H",), **kw)
        monkeypatch.setattr(st, "DEFINITIONS", defs)
        monkeypatch.setattr(pe, "DEFINITIONS", defs)
        return name

    return add


def start(engine, name, at=T0):
    pe.freeze(engine, settings(), name, now=at)
    return pe.start_run(engine, name, now=at)["run_id"]


def rows(engine, model, **where):
    with Session(engine) as s:
        stmt = select(model)
        for k, v in where.items():
            stmt = stmt.where(getattr(model, k) == v)
        return list(s.scalars(stmt.order_by(model.id)))


# ------------------------------------------------------------------ strategy versions


def test_versions_are_complete_hashed_and_deterministic():
    s = settings()
    cfg = st.materialize(st.DEFINITIONS["forward-candidate-1"], s)
    assert cfg["designation"] == "UNVALIDATED — FORWARD OBSERVATION ONLY" and cfg["status"] == "frozen_forward"
    assert st.config_hash(cfg) == st.config_hash(st.materialize(st.DEFINITIONS["forward-candidate-1"], s))
    for key in ("signal", "risk", "entry", "exits", "portfolio", "costs", "funding", "instruments", "invalidation",
                "outcomes", "overlays", "data"):
        assert cfg[key], key
    assert cfg["overlays"] == {"stop_scale": 1.0, "filters": []} and "SIMULATED" in cfg["mode"]
    assert cfg["portfolio"]["max_concurrent_positions"] == 3 and cfg["costs"]["primary_scenario"] == "base"
    assert st.DESIGNATIONS["validated"].startswith("VALIDATED") and "validated" not in st.STARTABLE
    other = st.materialize(st.DEFINITIONS["candidate-wider-stop-1"], s)
    assert other["overlays"]["stop_scale"] == 1.5 and st.config_hash(other) != st.config_hash(cfg)


def test_freeze_is_idempotent_and_refuses_a_changed_configuration(engine):
    first = pe.freeze(engine, settings(), "forward-candidate-1", now=T0)
    again = pe.freeze(engine, settings(), "forward-candidate-1", now=T0 + H)
    assert first["created"] and not again["created"] and first["config_hash"] == again["config_hash"]
    with pytest.raises(st.StrategyError, match="DIFFERENT configuration"):
        pe.freeze(engine, settings(signal_min_abs_score=55), "forward-candidate-1", now=T0)
    with pytest.raises(st.StrategyError, match="unknown strategy version"):
        pe.freeze(engine, settings(), "no-such-version", now=T0)
    assert len(rows(engine, StrategyVersion)) == 1


def test_only_frozen_or_baseline_versions_start_and_one_active_run_each(engine):
    pe.freeze(engine, settings(), "candidate-wider-stop-1", now=T0)
    with pytest.raises(st.StrategyError, match="experimental"):
        pe.start_run(engine, "candidate-wider-stop-1", now=T0)
    with pytest.raises(st.StrategyError, match="not frozen"):
        pe.start_run(engine, "forward-candidate-1", now=T0)
    pe.freeze(engine, settings(), "forward-candidate-1", now=T0)
    pe.start_run(engine, "forward-candidate-1", now=T0)
    with pytest.raises(st.StrategyError, match="already has an active forward run"):
        pe.start_run(engine, "forward-candidate-1", now=T0)


def test_a_tampered_configuration_invalidates_the_run(engine, version):
    run = start(engine, version("t-int"))
    put(engine, [FLAT] * 3)
    with Session(engine) as s, s.begin():
        sv = s.scalar(select(StrategyVersion).where(StrategyVersion.version == "t-int"))
        cfg = dict(sv.config)
        cfg["portfolio"] = {**cfg["portfolio"], "risk_percent": "1.0"}
        sv.config = cfg
    assert st.verify_config(cfg, rows(engine, StrategyVersion)[0].config_hash) == ["configuration hash mismatch"]
    with pytest.raises(pe.PaperError, match="invalidated"):
        pe.advance_run(engine, settings(), run, now=T0 + 2 * H, evaluator=Script())
    r = rows(engine, ForwardRun)[0]
    assert r.status == "invalidated" and "hash mismatch" in r.stop_reason
    assert rows(engine, ForwardDecision) == []


# ------------------------------------------------------------------ decisions


def test_decisions_at_bar_closes_after_the_start_point_in_time_and_never_twice(engine, version):
    run = start(engine, version("t-dec"), at=T0 + 10 * M)
    put(engine, [FLAT] * 4)
    script = Script()
    out = pe.advance_run(engine, settings(), run, now=T0 + 3 * H + 30 * M, evaluator=script)
    assert [c[2] for c in script.calls] == [T0 + H, T0 + 2 * H, T0 + 3 * H]  # bar closes after start, by now
    assert all(c[3] == "disabled" for c in script.calls)
    assert out["decisions"] == 3 and out["deferred"] is None
    again = pe.advance_run(engine, settings(), run, now=T0 + 3 * H + 40 * M, evaluator=script)
    assert again["decisions"] == 0 and len(script.calls) == 3  # never evaluated twice
    ds = rows(engine, ForwardDecision)
    assert [d.outcome for d in ds] == ["NO_TRADE"] * 3 and ds[0].reasons == ["score_below_threshold"]
    assert ds[0].strategy_version == "t-dec" and len(ds[0].config_hash) == 64 and len(ds[0].snapshot_hash) == 64
    assert ds[0].mode == "catch_up" and ds[-1].mode == "live"  # 2 h 30 late vs 30 min late on a 1 h bar
    rec = ds[-1].record
    assert rec["freshness"]["decision_candle"]["close_time"] == (T0 + 3 * H).isoformat()
    assert rec["freshness"]["evaluation_delay_seconds"] == 1800 and rec["component_details"]["technical"]["status"]


def test_a_missing_or_unfinished_decision_candle_is_waited_for_then_recorded_never_filled(engine, version):
    run = start(engine, version("t-miss"))
    put(engine, [FLAT])  # the bar closing at T0 + 1 h only
    put(engine, [FLAT], start=T0 + H, final=False)  # the next one is still provisional
    script = Script()
    out = pe.advance_run(engine, settings(), run, now=T0 + 2 * H + 5 * M, evaluator=script)
    assert out["decisions"] == 1 and out["deferred"]["decision_time"] == T0 + 2 * H
    assert [c[2] for c in script.calls] == [T0 + H]
    out = pe.advance_run(engine, settings(), run, now=T0 + 2 * H + 11 * M, evaluator=script)
    d = rows(engine, ForwardDecision)[-1]
    assert (d.decision_time, d.outcome, d.reasons) == (T0 + 2 * H, "NO_TRADE", ["decision_candle_missing"])
    assert len(script.calls) == 1 and d.snapshot_hash is None  # nothing evaluated on missing data
    assert no_trade_view(engine, run)["categories"]["missing_or_stale_data"] == 1


def test_evaluation_errors_are_isolated_and_an_interruption_resumes_without_duplicates(engine, version):
    run = start(engine, version("t-err"))
    put(engine, [FLAT] * 5)
    script = Script(fail={(BTC, T0 + 2 * H): ValueError("boom"), (BTC, T0 + 4 * H): KeyboardInterrupt()})
    with pytest.raises(KeyboardInterrupt):
        pe.advance_run(engine, settings(), run, now=T0 + 5 * H + 5 * M, evaluator=script)
    ds = rows(engine, ForwardDecision)
    assert [(d.decision_time, d.reasons) for d in ds] == [
        (T0 + H, ["score_below_threshold"]), (T0 + 2 * H, ["evaluation_error"]), (T0 + 3 * H, ["score_below_threshold"])]
    assert "boom" in ds[1].record["error"]
    pe.advance_run(engine, settings(), run, now=T0 + 5 * H + 6 * M, evaluator=Script())
    times = [d.decision_time for d in rows(engine, ForwardDecision)]
    assert times == [T0 + k * H for k in range(1, 6)] and len(set(times)) == 5


# ------------------------------------------------------------------ simulated positions


def test_a_long_with_partial_take_profits_costs_events_and_equity(engine, version):
    run = start(engine, version("t-tp"))
    put(engine, [FLAT, (100, 104, 99, 103), (103, 106, 102, 105), (105, 116, 104, 115), FLAT])
    script = Script({(BTC, T0 + H): ev("LONG")})
    pe.advance_run(engine, settings(), run, now=T0 + H + 2 * M, evaluator=script)
    pos = rows(engine, PaperPosition)[0]
    assert pos.status == "pending_entry" and pos.side == "LONG"  # the entry bar has not closed yet
    plan = pos.plan
    assert (plan["stop"], plan["targets"], plan["fractions"]) == ("95", ["105", "110", "115"], [0.5, 0.25, 0.25])
    # sizing: 0.5 % of the simulated 10,000 over (stop distance + fee per unit), rounded down to the 0.01 contract lot
    from app.risk.engine import RiskParams, size_position

    ref = size_position(entry=D(100), stop_distance=D(5), fee=D("0.1"),
                        account={"equity": "10000", "risk_percent": "0.5", "leverage": None, "open_risk_percent": "0"},
                        instrument=st.INSTRUMENTS[BTC], params=RiskParams.from_dict(
                            rows(engine, StrategyVersion)[0].config["risk"]["params"]), suitability=1.0)
    assert D(plan["quantity"]) == ref["quantity_base"] and D(plan["sizing"]["planned_risk"]) <= D(50)
    pe.advance_run(engine, settings(), run, now=T0 + 4 * H + 2 * M, evaluator=script)
    pos = rows(engine, PaperPosition)[0]
    s = pos.state
    assert pos.status == "closed" and s["exit_reason"] == "take_profit" and s["entry_ref"] == "100"
    kinds = [(e.seq, e.kind) for e in rows(engine, PaperPositionEvent)]
    assert kinds == [(1, "entry"), (2, "take_profit"), (3, "take_profit"), (4, "take_profit"), (5, "funding")]
    gross, net = D(s["gross_pnl"]), D(s["net_pnl"])
    legs = [e.data for e in rows(engine, PaperPositionEvent) if e.kind == "take_profit"]
    assert [D(x["quantity"]) for x in legs] == [D("4.9019"), D("2.4509"), D("2.4511")]  # 50/25/25 % at the lot
    assert gross == sum(D(x["quantity"]) * (D(x["ref_price"]) - 100) for x in legs) == D("85.785")
    assert gross - net == D(s["fees"]) + D(s["spread_cost"]) + D(s["slippage_cost"]) - D(s["funding"])
    assert abs(D(s["r_gross"]) - D("1.75")) < D("0.001") and D(s["r_net"]) < D(s["r_gross"])
    assert D(s["stress"]["r_net"]) < D(s["r_net"])  # stress costs reported alongside
    # excursions on full bar ranges up to and including the exit bar (documented upper bound): 16 / 5 and 1 / 5
    assert D(s["mfe_r"]) == D("3.2") and D(s["mae_r"]) == D("0.2")
    eq = rows(engine, PaperEquityPoint)
    assert D(eq[-1].values["equity"]) == D(10000) + net and eq[-1].values["open_positions"] == 0
    m = metrics_view(engine, run)
    assert m["closed_trades"] == 1 and m["expectancy_r"] == float(D(s["r_net"]).quantize(D("0.000001")))
    ev_ = evaluation_view(engine, run, now=T0 + 5 * H)
    assert ev_["verdict"] == INSUFFICIENT and ev_["remaining"]["closed_trades"] == 99
    b = breakdown_view(engine, run)
    assert b["by_side"]["LONG"]["trades"] == 1 and "fewer than 30" in b["by_side"]["LONG"]["warning"]
    assert equity_view(engine, run)["points"]


def test_stop_first_on_an_ambiguous_bar_and_gaps_through_the_stop(engine, version):
    run = start(engine, version("t-stop"))
    put(engine, [FLAT, (100, 106, 94, 100), FLAT])  # one bar reaches the stop AND the first target
    pe.advance_run(engine, settings(), run, now=T0 + 3 * H + M, evaluator=Script({(BTC, T0 + H): ev("LONG")}))
    s = rows(engine, PaperPosition)[0].state
    assert s["exit_reason"] == "stop" and s["flags"]["stop_first_assumed"] == 1 and D(s["r_gross"]) == D(-1)


def test_existing_position_max_concurrent_cooldown_and_risk_blocks_are_no_trade(engine, version):
    run = start(engine, version("t-pf", symbols=(BTC, ETH), portfolio={"max_concurrent_positions": 1,
                                                                        "cooldown_bars": 3}))
    for sym in (BTC, ETH):
        put(engine, [FLAT, FLAT, (100, 100, 94, 95), FLAT, FLAT, FLAT, FLAT], symbol=sym)
    script = Script({(BTC, T0 + H): ev("LONG"), (ETH, T0 + H): ev("LONG"), (BTC, T0 + 2 * H): ev("LONG"),
                     (BTC, T0 + 4 * H): ev("LONG"), (ETH, T0 + 5 * H): ev("LONG", risk="REJECTED")})
    pe.advance_run(engine, settings(), run, now=T0 + 7 * H + M, evaluator=script)
    by = {(d.symbol, d.decision_time): d for d in rows(engine, ForwardDecision)}
    assert by[(BTC, T0 + H)].outcome == "LONG"
    assert by[(ETH, T0 + H)].reasons == ["max_concurrent_positions"] and by[(ETH, T0 + H)].signal_decision == "LONG"
    assert by[(BTC, T0 + 2 * H)].reasons == ["existing_position"]  # no duplicate entry on a held symbol
    assert by[(BTC, T0 + 4 * H)].reasons == ["cooldown"]  # stopped at T0 + 3 h, 3 bars of cooldown
    assert by[(ETH, T0 + 5 * H)].reasons == ["excessive_volatility"]
    assert len(rows(engine, PaperPosition)) == 1
    cats = no_trade_view(engine, run)["categories"]
    assert cats["risk_limits"] == 1 and cats["existing_position"] == 1 and cats["cooldown"] == 1
    assert cats["high_volatility"] == 1


def test_stop_scale_overlay_widens_the_stop_with_targets_at_the_same_r(engine, version):
    run = start(engine, version("t-wide", overlays={"stop_scale": 1.5}))
    put(engine, [FLAT, FLAT, FLAT])
    script = Script({(BTC, T0 + H): ev("LONG"),  # 5 % x 1.5 = 7.5 % > the 1H maximum stop distance of 4 %
                     (BTC, T0 + 2 * H): ev("LONG", stop="98", targets=("102", "104", "106"))})
    pe.advance_run(engine, settings(), run, now=T0 + 2 * H + M, evaluator=script)
    assert rows(engine, ForwardDecision)[0].reasons == ["stop_beyond_max_stop_percent"]
    plan = rows(engine, PaperPosition)[0].plan
    assert (plan["stop"], plan["targets"], plan["stop_scale"]) == ("97", ["103", "106", "109"], 1.5)


def test_funding_is_charged_while_open(engine, version):
    run = start(engine, version("t-fund"), at=T0 + 5 * H)
    put(engine, [FLAT] * 12)  # no stored settled funding: the base scenario's assumed rate, against the position
    pe.advance_run(engine, settings(), run, now=T0 + 6 * H + M, evaluator=Script({(BTC, T0 + 6 * H): ev("LONG")}))
    pe.advance_run(engine, settings(), run, now=T0 + 12 * H + M, evaluator=Script())
    pos = rows(engine, PaperPosition)[0]
    s = pos.state
    assert pos.status == "open" and D(s["funding"]) == -D(s["quantity"]) * D(100) * D("0.0001")  # 08:00 UTC
    assert s["funding_assumed"] is True and D(s["unrealized"]) < 0


def test_stop_closes_open_positions_and_is_final(engine, version):
    run = start(engine, version("t-end"))
    put(engine, [FLAT] * 4)
    pe.advance_run(engine, settings(), run, now=T0 + 3 * H + M, evaluator=Script({(BTC, T0 + H): ev("LONG")}))
    assert rows(engine, PaperPosition)[0].status == "open"
    out = pe.stop_run(engine, run, now=T0 + 3 * H + 2 * M, reason="test end of the evaluation period")
    pos = rows(engine, PaperPosition)[0]
    assert out["positions_closed"] == 1 and pos.status == "closed" and pos.state["exit_reason"] == "run_stopped"
    assert [e.kind for e in rows(engine, PaperPositionEvent)][-2:] == ["run_stopped", "funding"]
    assert rows(engine, ForwardRun)[0].status == "stopped"
    with pytest.raises(pe.PaperError, match="not active"):
        pe.advance_run(engine, settings(), run, now=T0 + 4 * H, evaluator=Script())
    with pytest.raises(pe.PaperError):
        pe.stop_run(engine, run, now=T0 + 4 * H, reason="again")


def test_changed_history_is_a_conflict_never_a_rewrite(engine, version):
    run = start(engine, version("t-conf"))
    put(engine, [FLAT, (100, 104, 99, 103), (103, 106, 102, 105)])
    pe.advance_run(engine, settings(), run, now=T0 + 3 * H + M, evaluator=Script({(BTC, T0 + H): ev("LONG")}))
    before = [(e.seq, e.kind, e.data) for e in rows(engine, PaperPositionEvent)]
    assert [k for _, k, _ in before] == ["entry", "take_profit"]
    with Session(engine) as s, s.begin():  # a stored bar changes (it never should): history must not be rewritten
        s.execute(delete(MarketCandle).where(MarketCandle.open_time == T0 + 2 * H))
    put(engine, [(103, 104, 94, 95)], start=T0 + 2 * H)
    pe.advance_run(engine, settings(), run, now=T0 + 3 * H + 2 * M, evaluator=Script())
    pos = rows(engine, PaperPosition)[0]
    assert pos.status == "conflict" and "never rewritten" in pos.state["conflict"]
    assert [(e.seq, e.kind, e.data) for e in rows(engine, PaperPositionEvent)] == before


def test_frontier_waits_for_a_young_gap_and_crosses_an_old_one():
    b = [Bar(T0 + H * i, T0 + H * (i + 1), D(1), D(1), D(1), D(1)) for i in (0, 1, 3)]
    young, gaps = pe.frontier(b, T0, T0 + 4 * H, timedelta(hours=3))
    assert [x.open_time for x in young] == [T0, T0 + H] and gaps == 0
    old, gaps = pe.frontier(b, T0, T0 + 4 * H, timedelta(minutes=30))
    assert len(old) == 3 and gaps == 1
    assert pe.bar_closes("1H", T0, T0 + 2 * H + M) == [T0 + H, T0 + 2 * H]
    assert pe.bar_closes("15m", T0 + 10 * M, T0 + 30 * M) == [T0 + 15 * M, T0 + 30 * M]


def test_verdict_thresholds():
    assert verdict_for(99, 60, [0.1, 0.5], 0.2) == (INSUFFICIENT, "insufficient")
    assert verdict_for(150, 29.9, [0.1, 0.5], 0.2)[1] == "insufficient"
    v, lvl = verdict_for(150, 40, [0.1, 0.5], 0.2)
    assert lvl == "preliminary" and "POSITIVE" in v and "NOT VALIDATED" in v
    assert "INCONCLUSIVE" in verdict_for(250, 70, [-0.1, 0.5], 0.2)[0]
    assert verdict_for(250, 70, [-0.5, -0.1], -0.4)[0].startswith("STRONGER: NEGATIVE")
    assert "INCONCLUSIVE" in verdict_for(150, 40, [0.1, 0.5], -0.1)[0]  # stress costs must also be positive


# ------------------------------------------------------------------ tick: lock, collection, isolation


def test_tick_collects_then_advances_and_holds_a_lock(engine, version):
    run = start(engine, version("t-tick"))
    put(engine, [FLAT] * 2)
    calls = []

    def fake(item, now):
        calls.append((item.dataset, item.series))
        return {"inserted": 0}

    execs = {"candles": fake, "open_interest": fake, "funding": fake, "long_short": fake}
    s = settings(derivatives_enabled=True)
    out = pe.tick(engine, s, clock=lambda: T0 + H + 5 * M, executors=execs, evaluator=Script())
    assert out["status"] == "completed" and out["collection"]["status"] == "completed"
    assert ("candles", "5m") in calls and ("open_interest", "4H") in calls and ("funding", None) in calls
    assert out["runs"][0]["run_id"] == run and out["runs"][0]["decisions"] == 1
    tick_row = rows(engine, PaperTick)[0]
    assert tick_row.status == "completed" and tick_row.collection_run_id == out["collection"]["run_id"]
    with Session(engine) as ss, ss.begin():
        ss.add(PaperTick(started_at=T0 + 2 * H, heartbeat_at=T0 + 2 * H, status="running", summary={}))
    with pytest.raises(pe.PaperError, match="still running"):
        pe.tick(engine, s, clock=lambda: T0 + 2 * H + M, collect=False, evaluator=Script())
    out = pe.tick(engine, s, clock=lambda: T0 + 3 * H, collect=False, evaluator=Script())  # stale lock: abandoned
    assert out["status"] == "completed"
    assert [t.status for t in rows(engine, PaperTick)] == ["completed", "abandoned", "completed"]


def test_a_failing_run_does_not_stop_the_tick_and_collection_failures_are_reported(engine, version):
    start(engine, version("t-a"))
    start(engine, version("t-b"))
    put(engine, [FLAT] * 2)
    with Session(engine) as ss, ss.begin():  # break run 2's version
        ss.execute(update(StrategyVersion).where(StrategyVersion.version == "t-b").values(config_hash="0" * 64))

    def failing(item, now):
        return {"inserted": 0, "error": "http 503"} if item.dataset == "long_short" else {"inserted": 0}

    out = pe.tick(engine, settings(derivatives_enabled=True), clock=lambda: T0 + H + 5 * M,
                  executors={"candles": failing, "open_interest": failing, "funding": failing,
                             "long_short": failing}, evaluator=Script())
    assert out["status"] == "partial" and out["collection"]["failed"] == 2
    assert {f["dataset"] for f in out["collection"]["failures"]} == {"long_short"}
    assert "decisions" in out["runs"][0] and "error" in out["runs"][1]
    assert [r.status for r in rows(engine, ForwardRun)] == ["active", "invalidated"]
    disabled = pe.tick(engine, settings(derivatives_enabled=False), clock=lambda: T0 + 2 * H, evaluator=Script())
    assert disabled["collection"]["status"] == "skipped" and disabled["status"] == "partial"


# ------------------------------------------------------------------ the real production evaluator


def test_forward_records_equal_the_backtest_replay_of_the_same_bar(engine, version):
    from app.backtesting.config import build
    from app.backtesting.replay import parameters, replay_decision
    from tests.signals_helpers import (
        AS_OF,
        RISING_OI,
        SYM,
        seed_candles,
        seed_macro,
        seed_open_interest,
    )
    from tests.signals_helpers import settings as sig_settings

    s = sig_settings()
    seed_candles(engine, 6.0)
    seed_open_interest(engine, RISING_OI)
    seed_macro(engine, s)
    name = version("t-real")
    pe.freeze(engine, s, name, now=AS_OF - 2 * H - M)
    run = pe.start_run(engine, name, now=AS_OF - 2 * H - M)["run_id"]
    pe.advance_run(engine, s, run, now=AS_OF + M)  # the PRODUCTION evaluator
    ds = rows(engine, ForwardDecision)
    assert [d.decision_time for d in ds] == [AS_OF - 2 * H, AS_OF - H, AS_OF]
    cfg = build(s, now=AS_OF + M, symbols=[SYM], timeframes=["1H"], start=AS_OF - 3 * H, end=AS_OF + M,
                instruments={SYM: st.INSTRUMENTS[SYM]})
    sp, rp = parameters(s, cfg)
    for d in ds:
        ref = replay_decision(engine, s, cfg, symbol=SYM, timeframe="1H", at=d.decision_time,
                              signal_params=sp["1H"], risk_params=rp)
        assert {k: d.record[k] for k in ("signal", "risk", "levels")} == {k: ref[k] for k in ("signal", "risk",
                                                                                              "levels")}
        assert d.record["signal"]["rules_version"] == "signal-rules-1" and d.snapshot_hash


def test_the_stored_versions_are_never_updated_by_the_engine(engine, version):
    run = start(engine, version("t-imm"))
    put(engine, [FLAT] * 3)
    before = [(v.config, v.config_hash) for v in rows(engine, StrategyVersion)]
    pe.advance_run(engine, settings(), run, now=T0 + 3 * H, evaluator=Script({(BTC, T0 + H): ev("LONG")}))
    assert [(v.config, v.config_hash) for v in rows(engine, StrategyVersion)] == before
    assert replace(st.DEFINITIONS["t-imm"], status="validated").status == "validated"  # a definition is just data
