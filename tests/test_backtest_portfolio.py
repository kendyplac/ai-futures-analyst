"""Stage 13: portfolio accounting, metrics, statistics, configuration, chronological splits and rule analysis - pure,
with synthetic decisions and bars whose outcomes are checked by hand. The capital is a HYPOTHETICAL simulation
account. No database."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.backtesting import analysis
from app.backtesting.config import (
    DEFAULT_SCENARIOS,
    ConfigError,
    CostScenario,
    build,
    config_from_dict,
)
from app.backtesting.metrics import (
    bootstrap_mean,
    decision_summary,
    max_drawdown,
    score_bucket,
    trade_metrics,
    wilson,
)
from app.backtesting.portfolio import Market, simulate_portfolio
from app.backtesting.replay import decision_times
from app.backtesting.simulator import Bar
from app.risk.engine import RiskParams
from tests.signals_helpers import settings

T0 = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
NOW = datetime(2026, 11, 30, tzinfo=UTC)
ZERO = CostScenario(0, 0, 0, 0, 0, 0)
P = RiskParams()


def hourly(rows, start=T0):
    return [Bar(start + timedelta(hours=i), start + timedelta(hours=i + 1), *(D(str(x)) for x in r))
            for i, r in enumerate(rows)]


def decision(at, *, symbol="BTC-USDT-SWAP", side="LONG", entry="100", stop="95", targets=("105", "110", "115"),
             risk="APPROVED", suitability=1.0, score=60, reasons=(), blocks=(), cautions=(), shadow=None):
    d = {"symbol": symbol, "timeframe": "1H", "decision_time": at.isoformat(),
         "signal": {"decision": side if risk != "NO_TRADE" else "NO_TRADE", "score": score, "quality": 80,
                    "reasons": list(reasons), "cautions": [], "regime": "BULLISH_TREND"},
         "risk": {"decision": risk, "block_reasons": list(blocks), "cautions": list(cautions),
                  "suitability": suitability, "entry_reference": entry, "stop": stop, "targets": list(targets),
                  "fee_per_unit": "0.1"},
         "levels": {"side": side, "entry_reference": entry, "stop": stop, "targets": list(targets), "shadow": False,
                    "block_reasons": list(blocks)}}
    if shadow is not None:
        d["shadow"] = shadow
    return d


def config(**kw):
    values = {"symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"], "timeframes": ["1H"], "start": T0,
              "end": T0 + timedelta(hours=48), "fractional_units": True, **kw}
    return build(settings(), now=NOW, **values)


def run(decisions, market, cfg=None, scenario=ZERO, segment=None):
    cfg = cfg or config()
    return simulate_portfolio(decisions, market, cfg, scenario=scenario,
                              segment=segment or ("in_sample", cfg.start, cfg.end), risk_params=P)


FLAT = [(100, 101, 99, 100)] * 48
TP_PATH = [(100, 101, 99, 100), (100, 116, 99, 115)] + [(115, 116, 114, 115)] * 46  # every target on bar 2
STOP_PATH = [(100, 101, 99, 100), (100, 101, 94, 95)] + [(95, 96, 94, 95)] * 46


# ------------------------------------------------------------------ portfolio


def test_sizing_uses_the_risk_engine_and_the_realized_equity():
    m = Market(bars={("BTC-USDT-SWAP", "1H"): hourly(TP_PATH)})
    out = run([decision(T0)], m)
    t = out["trades"][0]
    # 0.5 % of 10000 = 50; loss per unit = stop distance 5 + fee 0.1 = 5.1 -> 9.80392156 units (rounded down)
    assert t["quantity"] == D("9.80392156") and t["sizing"]["equity_at_decision"] == D(10000)
    assert t["exit_reason"] == "take_profit" and t["gross_pnl"] == t["net_pnl"]
    assert out["final_equity"] == D(10000) + t["net_pnl"] and out["curve"][-1]["equity"] == out["final_equity"]


def test_equity_compounds_between_trades():
    rows = STOP_PATH[:3] + [(95, 96, 94, 95)] * 45
    m = Market(bars={("BTC-USDT-SWAP", "1H"): hourly(rows)})
    second = T0 + timedelta(hours=3)
    out = run([decision(T0), decision(second, entry="95", stop="90", targets=("100", "105", "110"))], m)
    first, nxt = out["trades"]
    assert first["exit_reason"] == "stop" and nxt["sizing"]["equity_at_decision"] == D(10000) + first["net_pnl"]
    assert nxt["quantity"] == ((D(10000) + first["net_pnl"]) * D("0.005") / D("5.1")).quantize(D("1e-8"),
                                                                                                rounding="ROUND_FLOOR")


def test_position_conflicts_concurrency_and_tradeable_decisions():
    m = Market(bars={("BTC-USDT-SWAP", "1H"): hourly(FLAT), ("ETH-USDT-SWAP", "1H"): hourly(FLAT)})
    later = T0 + timedelta(hours=1)
    out = run([decision(T0), decision(later), decision(later, symbol="ETH-USDT-SWAP"),
               decision(later + timedelta(hours=1), symbol="ETH-USDT-SWAP", risk="REJECTED"),
               decision(later + timedelta(hours=2), symbol="ETH-USDT-SWAP", risk="NO_TRADE")], m,
              cfg=config(max_concurrent_positions=1))
    assert [s["reason"] for s in out["skipped"]] == ["position_open_on_symbol", "max_concurrent_positions"]
    assert len(out["trades"]) == 1  # REJECTED and NO_TRADE are never traded
    both = run([decision(T0), decision(T0, symbol="ETH-USDT-SWAP")], m)
    assert len(both["trades"]) == 2 and both["trades"][1]["sizing"]["open_risk_at_decision"] > 0


def test_exposure_and_margin_limits():
    m = Market(bars={("BTC-USDT-SWAP", "1H"): hourly(FLAT), ("ETH-USDT-SWAP", "1H"): hourly(FLAT)})
    pair = [decision(T0), decision(T0, symbol="ETH-USDT-SWAP")]
    out = run(pair, m, cfg=config(max_portfolio_exposure_percent="15"))  # each position ~9.8 % of equity
    assert [s["reason"] for s in out["skipped"]] == ["portfolio_exposure_limit"]
    tight = [decision(T0, stop="99.8", targets=("100.2", "100.4", "100.6")),  # 50 / 0.3 = 167 units = 167 %
             decision(T0, symbol="ETH-USDT-SWAP", stop="99.8", targets=("100.2", "100.4", "100.6"))]
    out = run(tight, m, cfg=config(leverage="1"))  # each position is capped at 100 % of equity by the risk engine
    assert out["trades"][0]["sizing"]["adjustments"] == ["exposure_capped"]
    assert [s["reason"] for s in out["skipped"]] == ["insufficient_margin"]


def test_contract_specifications_are_required_or_explicitly_hypothetical():
    m = Market(bars={("BTC-USDT-SWAP", "1H"): hourly(TP_PATH)})
    refused = run([decision(T0)], m, cfg=config(fractional_units=None))
    assert refused["trades"] == [] and refused["skipped"][0]["reason"] == "no_contract_specification"
    spec = config(fractional_units=None, instruments={"BTC-USDT-SWAP": {"contract_value": "0.1", "lot_size": "1",
                                                                        "min_size": "1"}})
    t = run([decision(T0)], m, cfg=spec)["trades"][0]
    assert t["sizing"]["contracts"] == D(98) and t["quantity"] == D("9.8")  # 9.8039 units -> 98 contracts of 0.1
    tiny = config(fractional_units=None, initial_capital="10",
                  instruments={"BTC-USDT-SWAP": {"contract_value": "1", "lot_size": "1", "min_size": "1"}})
    assert run([decision(T0)], m, cfg=tiny)["skipped"][0]["reason"] == "below_minimum_size"


def test_segments_start_fresh_and_close_at_their_end():
    m = Market(bars={("BTC-USDT-SWAP", "1H"): hourly(FLAT)})
    cfg = config(in_sample_end=T0 + timedelta(hours=24))
    seg = ("in_sample", cfg.start, cfg.in_sample_end)
    out = run([decision(T0), decision(T0 + timedelta(hours=30))], m, cfg=cfg, segment=seg)
    assert len(out["trades"]) == 1  # the later decision belongs to the next segment
    t = out["trades"][0]
    assert t["exit_reason"] in ("time_exit", "end_of_period") and t["exit_time"] <= cfg.in_sample_end
    oos = run([decision(T0), decision(T0 + timedelta(hours=30))], m, cfg=cfg,
              segment=("out_of_sample", cfg.in_sample_end, cfg.end))
    assert oos["trades"][0]["sizing"]["equity_at_decision"] == D(10000)  # its own account


def test_funding_reaches_the_account():
    m = Market(bars={("BTC-USDT-SWAP", "1H"): hourly(FLAT)})
    out = run([decision(T0)], m, scenario=DEFAULT_SCENARIOS["stress"])  # held 48 h: assumed funding every 8 h
    t = out["trades"][0]
    assert t["funding"] < 0 and t["funding_assumed"] and t["exit_reason"] == "time_exit"
    assert out["final_equity"] == D(10000) + t["net_pnl"]
    funding_points = [p for p in out["curve"] if p["event"] == "funding"]
    assert len(funding_points) == 1


def test_cautions_reduce_the_size():
    m = Market(bars={("BTC-USDT-SWAP", "1H"): hourly(TP_PATH)})
    full = run([decision(T0)], m)["trades"][0]
    half = run([decision(T0, suitability=0.5, risk="REDUCED")], m)["trades"][0]
    assert half["quantity"] == (full["quantity"] / 2).quantize(D("1e-8"), rounding="ROUND_FLOOR")
    assert half["sizing"]["risk_percent_applied"] == 0.25


def test_a_decision_at_a_segment_boundary_belongs_to_the_next_segment():
    from app.backtesting.service import segment_of

    m = Market(bars={("BTC-USDT-SWAP", "1H"): hourly(FLAT)})
    cfg = config(in_sample_end=T0 + timedelta(hours=24))
    first = run([decision(cfg.in_sample_end)], m, cfg=cfg, segment=("in_sample", cfg.start, cfg.in_sample_end))
    assert first["trades"] == [] and first["skipped"] == []  # not even considered by the earlier segment
    assert [p["event"] for p in first["curve"]] == ["start", "end"]
    assert segment_of(cfg, cfg.in_sample_end) == "out_of_sample" and segment_of(cfg, cfg.start) == "in_sample"


def test_costs_reduce_equity_exactly():
    m = Market(bars={("BTC-USDT-SWAP", "1H"): hourly(STOP_PATH)})
    out = run([decision(T0)], m, scenario=DEFAULT_SCENARIOS["stress"])
    t = out["trades"][0]
    assert t["net_pnl"] == t["gross_pnl"] - t["fees"] - t["spread_cost"] - t["slippage_cost"] + t["funding"]
    assert out["final_equity"] == D(10000) + t["net_pnl"] and t["net_pnl"] < t["gross_pnl"] < 0


# ------------------------------------------------------------------ metrics


def tr(net, *, side="LONG", r=None, exit_reason="take_profit", gross=None, notional="1000"):
    return {"net_pnl": D(str(net)), "gross_pnl": D(str(gross if gross is not None else net)),
            "r_net": D(str(r if r is not None else net / 10)), "r_gross": D(str(r if r is not None else net / 10)),
            "side": side, "timeframe": "1H", "symbol": "BTC-USDT-SWAP", "score": 65, "risk_decision": "APPROVED",
            "regime": "BULLISH_TREND", "exit_reason": exit_reason, "holding_seconds": 3600, "fees": D("0.5"),
            "spread_cost": D("0.1"), "slippage_cost": D("0.2"), "funding": D("-0.05"), "funding_assumed": False,
            "notional": D(notional), "flags": {"ambiguous_bars": 0, "stop_first_assumed": 0,
                                               "resolved_by_finer_bars": 0, "data_gaps": 0}}


def curve(values):
    return [{"time": T0 + timedelta(hours=i), "equity": D(v), "mtm_equity": D(v)} for i, v in enumerate(values)]


def test_metrics_by_hand():
    trades = [tr(10), tr(-5, side="SHORT", exit_reason="stop"), tr(0, exit_reason="time_exit"), tr(20)]
    m = trade_metrics(trades, curve([10000, 10010, 10005, 10025]), 10000)
    assert (m["trades"], m["long_trades"], m["short_trades"]) == (4, 3, 1)
    assert (m["wins"], m["losses"], m["break_even"]) == (2, 1, 1)
    assert (m["win_rate"], m["loss_rate"], m["break_even_rate"]) == (0.5, 0.25, 0.25)
    assert (m["gross_profit"], m["gross_loss"], m["net_profit"]) == (D(30), D(-5), D(25))
    assert m["profit_factor"] == 6.0 and m["expectancy"] == D("6.25") and m["return_percent"] == 0.25
    assert (m["largest_win"], m["largest_loss"], m["average_win"], m["average_loss"]) == (D(20), D(-5), D(15), D(-5))
    assert m["fees"] == D(2) and m["funding_paid"] == D("-0.2") and m["funding_received"] == 0
    assert (m["stop_exits"], m["take_profit_exits"], m["time_exits"]) == (1, 2, 1)
    assert m["by_side"]["SHORT"]["trades"] == 1 and m["by_score"]["60-69"]["trades"] == 4
    assert m["max_drawdown"] == D(5) and m["warnings"] == ["only 4 trades (< 30): far too few for any conclusion"]


def test_drawdown_uses_the_mark_to_market_equity():
    points = [{"time": T0, "equity": D(10000), "mtm_equity": D(10000)},
              {"time": T0, "equity": D(10000), "mtm_equity": D(9000)},  # an open loss, not yet realized
              {"time": T0, "equity": D(10100), "mtm_equity": D(10100)}]
    m = trade_metrics([tr(100)], points, 10000)
    assert m["max_drawdown"] == D(1000) and m["max_drawdown_percent"] == 10.0 and m["max_drawdown_realized"] == 0


def test_streaks_reset_and_sample_warnings():
    m = trade_metrics([tr(-1), tr(1), tr(-1), tr(1)] * 3, curve([10000]), 10000)
    assert (m["max_consecutive_wins"], m["max_consecutive_losses"]) == (1, 1)
    assert m["warnings"] == ["only 12 trades (< 30): far too few for any conclusion"]
    many = trade_metrics([tr(1)] * 50, curve([10000]), 10000)
    assert many["warnings"] == ["50 trades (< 100): a small sample; intervals are wide"]


def test_streaks_and_end_of_period_pnl():
    trades = [tr(10), tr(20), tr(-5), tr(-5), tr(-5), tr(3, exit_reason="end_of_period")]
    m = trade_metrics(trades, curve([10000]), 10000)
    assert (m["max_consecutive_wins"], m["max_consecutive_losses"]) == (2, 3)
    assert m["end_of_period_pnl"] == D(3) and m["realized_pnl"] == D(15) and m["end_of_period_exits"] == 1


def test_zero_trades_and_zero_gross_loss():
    m = trade_metrics([], curve([10000, 10000]), 10000)
    assert m["trades"] == 0 and m["win_rate"] is None and m["profit_factor"] is None
    assert m["expectancy"] is None and m["profit_factor_note"] == "undefined: no trades"
    assert m["warnings"] == ["no trades: nothing can be concluded"] and m["max_drawdown"] == 0
    winners = trade_metrics([tr(5), tr(7)], curve([10000, 10012]), 10000)
    assert winners["profit_factor"] is None and winners["profit_factor_note"] == "undefined: no losing trade"


def test_drawdown_and_break_even_cost():
    dd, pct = max_drawdown([D(100), D(120), D(90), D(130), D(100)])
    assert dd == D(30) and pct == D(25)  # 120 -> 90 is the deepest in %, 130 -> 100 ties in money
    dd, pct = max_drawdown([D(100), D(50), D(1000), D(800)])
    assert dd == D(200) and pct == D(50)  # the largest money fall (20 %) and the largest % fall differ
    m = trade_metrics([tr(5, gross=10, notional="1000")], curve([10000]), 10000)
    assert m["break_even_cost_bps_per_side"] == 50.0  # 10 / (2 x 1000) = 0.5 %


def test_wilson_and_bootstrap():
    lo, hi = wilson(7, 10)
    assert (round(lo, 4), round(hi, 4)) == (0.3968, 0.8922)
    assert wilson(0, 0) is None and wilson(0, 5)[0] == 0.0
    a = bootstrap_mean([1.0, -1.0, 2.0, -0.5, 0.5], samples=500, seed=1)
    assert a == bootstrap_mean([1.0, -1.0, 2.0, -0.5, 0.5], samples=500, seed=1) and a["includes_zero"]
    assert bootstrap_mean([1.0], samples=500, seed=1) is None
    assert bootstrap_mean([1.0, 1.2, 0.9, 1.1], samples=500, seed=1)["includes_zero"] is False


def test_score_buckets_and_decision_summary():
    assert [score_bucket(s) for s in (None, 39, -45, 55, 100)] == ["0-39", "0-39", "40-49", "50-59", "80-100"]
    ds = decision_summary([decision(T0), decision(T0, risk="NO_TRADE", reasons=["score_below_threshold"])],
                          [{"reason": "position_open_on_symbol"}], [])
    assert ds["signals"] == {"LONG": 1, "NO_TRADE": 1} and ds["signal_no_trade_reasons"] == {"score_below_threshold": 1}
    assert ds["skipped"] == {"position_open_on_symbol": 1} and ds["trades_taken"] == 0


# ------------------------------------------------------------------ configuration and splits


def test_configuration_defaults_and_hash():
    cfg = config()
    assert cfg.risk_percent == D("0.5") and cfg.macro_mode == "unavailable" and cfg.ai_mode == "disabled"
    assert set(cfg.scenarios) == {"optimistic", "base", "stress"} and cfg.segments() == [("in_sample", cfg.start,
                                                                                          cfg.end)]
    assert cfg.config_hash() == config().config_hash() != config(risk_percent="0.4").config_hash()
    again = config_from_dict(cfg.as_dict(), settings(), now=NOW)
    assert again == cfg and again.config_hash() == cfg.config_hash()


def test_chronological_splits_and_walk_forward():
    a, b = T0 + timedelta(hours=24), T0 + timedelta(hours=36)
    cfg = config(in_sample_end=a, validation_end=b, walk_forward_days=1)
    assert cfg.segments() == [("in_sample", T0, a), ("validation", a, b), ("out_of_sample", b, cfg.end)]
    assert cfg.walk_forward_windows() == [("window_1", T0, a), ("window_2", a, cfg.end)]
    assert config(in_sample_end=a).segments()[-1] == ("out_of_sample", a, cfg.end)


@pytest.mark.parametrize("bad", [
    {"symbols": ["BTCUSDT"]}, {"timeframes": ["30m"]}, {"end": NOW + timedelta(days=1)},
    {"start": T0 + timedelta(days=5), "end": T0}, {"start": T0 - timedelta(days=400)},
    {"in_sample_end": T0 + timedelta(hours=60)}, {"validation_end": T0 + timedelta(hours=10)},
    {"in_sample_end": T0 + timedelta(hours=30), "validation_end": T0 + timedelta(hours=20)},
    {"exit_fractions": [0.5, 0.5, 0.5]}, {"exit_fractions": [0.5, 0.5]}, {"risk_percent": "1.5"},
    {"risk_percent": "0"}, {"leverage": "5"}, {"max_concurrent_positions": 0}, {"step_bars": 0},
    {"scenarios": {"stress": {"taker_fee_bps": 5}}}, {"scenarios": {"base": {"slippage_bps": -1}}},
    {"macro_mode": "today"}, {"ai_mode": "always"}, {"instruments": {"BTC-USDT-SWAP": {"contract_value": "0.01"}}},
    {"instruments": {"SOL-USDT-SWAP": {"contract_value": "1", "lot_size": "1"}}},
    {"signal_overrides": {"no_such_rule": 1}}, {"risk_overrides": {"max_leverage_x": 1}}, {"walk_forward_days": 0},
    {"bootstrap_samples": 5}, {"initial_capital": "-1"}, {"unknown_key": 1},
])
def test_configuration_validation(bad):
    with pytest.raises(ConfigError):
        config(**bad)


def test_decision_times_are_bar_closes_with_a_bar_left():
    times = list(decision_times("1H", T0 + timedelta(minutes=30), T0 + timedelta(hours=4), 1))
    assert times == [T0 + timedelta(hours=h) for h in (1, 2, 3)]  # 04:00 has no bar left before the end
    assert list(decision_times("4H", T0, T0 + timedelta(hours=16), 2)) == [T0, T0 + timedelta(hours=8)]
    assert list(decision_times("5m", T0, T0 + timedelta(minutes=15), 1)) == [T0, T0 + timedelta(minutes=5),
                                                                             T0 + timedelta(minutes=10)]
    off_grid = list(decision_times("1H", T0, T0 + timedelta(hours=3, minutes=30), 1))
    assert off_grid == [T0, T0 + timedelta(hours=1), T0 + timedelta(hours=2)]  # 03:00 has no full bar before 03:30


# ------------------------------------------------------------------ rule analysis


def shadow(r):
    return {"status": "filled", "side": "LONG", "shadow": True, "exit_reason": "stop", "r_gross": D(str(r)),
            "r_net": {"base": D(str(r))}}


def test_rule_analysis_and_threshold_sweep():
    ds = [decision(T0, shadow=shadow(1.0), score=70), decision(T0, shadow=shadow(0.5), score=55),
          decision(T0, risk="NO_TRADE", reasons=["score_below_threshold"], shadow=shadow(-1.0), score=30),
          decision(T0, risk="NO_TRADE", reasons=["macro_risk_unknown"], shadow=shadow(-0.5), score=80),
          decision(T0, risk="REJECTED", blocks=["insufficient_reward_risk"], shadow=shadow(-1.0), score=65)]
    ra = analysis.rule_analysis(ds, samples=200)
    assert ra["approved"]["n"] == 2 and ra["approved"]["mean_r_net"] == 0.75
    sb = ra["rules"]["signal_block:score_below_threshold"]
    assert (sb["n"], sb["mean_r_net"], sb["difference_vs_approved_r"]) == (1, -1.0, -1.75)
    assert ra["rules"]["signal_block:macro_risk_unknown"]["safety_rule"] is True
    assert ra["rules"]["risk_block:insufficient_reward_risk"]["n"] == 1 and sb["sample_warning"]
    sweep = {x["min_abs_score"]: x for x in analysis.threshold_sweep(ds)}
    # only the threshold varies: the macro- and risk-blocked decisions never enter the sweep
    assert sweep[0]["n"] == 3 and sweep[50]["n"] == 2 and sweep[60]["n"] == 1 and sweep[80]["n"] == 0
    assert sweep[50]["mean_r_net"] == 0.75
