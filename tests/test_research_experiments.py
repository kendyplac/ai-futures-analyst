"""Stage 13.5: research trades (non-overlapping, cooldown), R metrics by hand, factor analysis, the pre-registered
experiments and their verdicts, persistence on a stored backtest run, forward-only out-of-sample, and the rule that
the run's out-of-sample segment is never used for research."""

from datetime import UTC, datetime, timedelta

import pytest

from app.research.experiments import (
    EXPERIMENTS,
    PROTOCOL,
    evaluate,
    factor_analysis,
    r_metrics,
    select_trades,
    verdict,
)

T = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
H = timedelta(hours=1)
BY_KEY = {e.key: e for e in EXPERIMENTS}


def dec(i, *, r=0.5, stress=None, opt=None, hold=2, symbol="BTC-USDT-SWAP", side="LONG", score=55, risk="APPROVED",
        segment="in_sample", regime="BULLISH_TREND", higher="BULLISH_TREND", vol="NORMAL_VOLATILITY", funding=None,
        cautions=(), best_rr=2.5, status="filled", gross=None):
    at = T + H * i
    return {"symbol": symbol, "timeframe": "1H", "decision_time": at.isoformat(), "segment": segment,
            "signal": {"decision": side, "score": score, "regime": regime, "higher_regime": higher,
                       "cautions": list(cautions), "component_scores": {"technical": 0.5, "derivatives": -1.0}},
            "risk": {"decision": risk, "cautions": [], "volatility_state": vol, "funding_rate_8h": funding},
            "levels": {"side": side, "best_reward_risk_after_fees": best_rr},
            "shadow": {"status": status, "exit_reason": "take_profit" if r > 0 else "stop",
                       "r_gross": gross if gross is not None else r + 0.1,
                       "r_net": {"base": r, "stress": stress if stress is not None else r - 0.2,
                                 "optimistic": opt if opt is not None else r + 0.05},
                       "entry_time": at.isoformat(), "exit_time": (at + H * hold).isoformat(),
                       "holding_seconds": hold * 3600}}


def test_research_trades_never_overlap_on_a_symbol():
    ds = [dec(0, hold=3), dec(1), dec(2), dec(3, hold=1), dec(3, symbol="ETH-USDT-SWAP"), dec(4)]
    picked = select_trades(ds)
    assert [(d["symbol"], d["decision_time"]) for d in picked] == [
        ("BTC-USDT-SWAP", (T).isoformat()), ("BTC-USDT-SWAP", (T + 3 * H).isoformat()),
        ("ETH-USDT-SWAP", (T + 3 * H).isoformat()), ("BTC-USDT-SWAP", (T + 4 * H).isoformat())]
    cooled = select_trades(ds, cooldown_bars=2)  # exit 03:00 + 2 bars -> next at 05:00 or later
    assert [d["decision_time"] for d in cooled if d["symbol"] == "BTC-USDT-SWAP"] == [T.isoformat()]


def test_only_tradeable_filled_decisions_of_the_segment_count():
    ds = [dec(0, risk="REJECTED"), dec(1, status="skipped"), dec(2, segment="validation"), dec(3, risk="REDUCED"),
          dec(5, risk="NO_TRADE")]
    assert [d["decision_time"] for d in select_trades(ds, segment="in_sample")] == [(T + 3 * H).isoformat()]
    assert len(select_trades(ds, segment="validation")) == 1


def test_r_metrics_by_hand():
    ds = [dec(0, r=1.0, hold=1), dec(1, r=-1.0, hold=1), dec(2, r=-1.0, hold=1), dec(3, r=2.0, hold=1)]
    m = r_metrics(select_trades(ds))
    assert (m["n"], m["mean_r_base"], m["total_r_base"], m["win_rate"]) == (4, 0.25, 1.0, 0.5)
    assert m["mean_r_stress"] == 0.05 and m["mean_r_before_costs"] == 0.35
    assert m["max_drawdown_r"] == 2.0 and m["profit_factor_r"] == 1.5  # 1 -> 0 -> -1 ; wins 3 / losses 2
    assert m["exits"] == {"take_profit": 2, "stop": 2} and (m["long"], m["short"]) == (4, 0)
    empty = r_metrics([])
    assert empty["n"] == 0 and empty["mean_r_base"] is None and empty["profit_factor_r"] is None


def test_filters_do_what_they_say():
    keep = {k: e.keep for k, e in BY_KEY.items()}
    assert keep["min_score_60"](dec(0, score=-60)) and not keep["min_score_60"](dec(0, score=59))
    assert keep["trend_aligned"](dec(0)) and not keep["trend_aligned"](dec(0, regime="SIDEWAYS"))
    assert keep["trend_aligned"](dec(0, side="SHORT", regime="BEARISH_TREND"))
    assert not keep["higher_timeframe_aligned"](dec(0, side="SHORT"))
    assert not keep["no_high_volatility"](dec(0, vol="HIGH_VOLATILITY"))
    assert not keep["no_low_volume"](dec(0, cautions=("low_volume",))) and BY_KEY["no_low_volume"].applies_to == (
        "5m", "15m")
    assert not keep["no_funding_extreme"](dec(0, funding="0.0003")) and keep["no_funding_extreme"](
        dec(0, funding="0.00029"))
    assert keep["no_funding_extreme"](dec(0, side="SHORT", funding="0.0005"))  # shorts are paid positive funding
    assert not keep["no_funding_extreme"](dec(0, side="SHORT", funding="-0.0003"))
    assert keep["no_funding_extreme"](dec(0, funding=None))  # unknown funding is kept, not guessed
    assert keep["min_reward_risk_2"](dec(0, best_rr=2.0)) and not keep["min_reward_risk_2"](dec(0, best_rr=1.99))
    assert BY_KEY["cooldown_4_bars"].cooldown_bars == 4


def _res(b, f, vb=None, vf=None):
    out = {"in_sample": {"baseline": b, "filtered": f}}
    if vf is not None:
        out["validation"] = {"baseline": vb, "filtered": vf}
    return out


def m(n, base, stress):
    return {"n": n, "mean_r_base": base, "mean_r_stress": stress}


def test_the_verdict_follows_the_preregistered_protocol():
    assert verdict(_res(m(29, 0, 0), m(40, 1, 1))) == ("insufficient_data",
                                                         ["training n: baseline 29, filtered 40 (< 30)"])
    exactly = verdict(_res(m(40, 0.0, -0.1), m(30, 0.1, 0.05)))  # +0.10 R exactly is enough (inclusive)
    assert exactly == ("insufficient_data", ["no validation segment"])
    assert verdict(_res(m(40, 0.0, -0.1), m(30, 0.09, 0.2))) == ("rejected_training",
                                                                 ["training improvement +0.090 R < 0.1"])
    assert verdict(_res(m(40, 0.0, -0.1), m(30, 0.2, 0.0)))[0] == "rejected_training"  # stress must be > 0
    assert verdict(_res(m(40, 0.0, -0.1), m(30, 0.2, 0.1)))[0] == "insufficient_data"  # no validation segment
    assert verdict(_res(m(40, 0, -0.1), m(30, 0.2, 0.1), m(25, 0.1, 0), m(19, 0.3, 0.1)))[0] == "insufficient_data"
    status, why = verdict(_res(m(40, 0, -0.1), m(30, 0.2, 0.1), m(25, 0.1, 0), m(20, 0.05, -0.01)))
    assert status == "rejected_validation" and len(why) == 2  # below its baseline and negative under stress
    assert verdict(_res(m(40, 0, -0.1), m(30, 0.2, 0.1), m(25, 0.1, 0), m(20, 0.15, 0.0)))[0] == "candidate_frozen"
    assert PROTOCOL["training"]["min_n"] == 30 and "forward only" in PROTOCOL["oos"]


def test_evaluation_never_reads_the_out_of_sample_segment():
    ds = [dec(i, segment=s, hold=1)
          for i, s in enumerate(["in_sample"] * 3 + ["validation"] * 3 + ["out_of_sample"] * 3)]
    res = evaluate(ds, BY_KEY["min_score_60"], timeframes=["1H"], segments=["in_sample", "validation", "out_of_sample"])
    assert set(res) == {"in_sample", "validation"} and res["in_sample"]["baseline"]["n"] == 3


def test_factor_analysis():
    ds = [dec(0, r=1.0, hold=1), dec(1, r=-1.0, hold=1, side="SHORT", regime="BULLISH_TREND"),
          dec(2, r=0.5, hold=1, vol="HIGH_VOLATILITY", score=75)]
    fa = factor_analysis(ds, segment="in_sample")
    f = fa["factors"]
    assert fa["trades"] == 3 and f["side"]["SHORT"]["mean_r_base"] == -1.0
    assert f["trend_vs_side"] == {"aligned": f["trend_vs_side"]["aligned"], "against": f["trend_vs_side"]["against"]}
    assert f["trend_vs_side"]["against"]["n"] == 1 and f["score"]["70-79"]["n"] == 1
    assert f["derivatives_vs_side"]["opposes"]["n"] == 2 and f["technical_vs_side"]["agrees"]["n"] == 2
    assert f["volatility"]["HIGH_VOLATILITY"]["sample_warning"] == "fewer than 30 trades: no conclusion"


# ------------------------------------------------------------------ on a stored backtest run


@pytest.fixture
def stored_run(engine):
    from app.backtesting.config import build
    from app.backtesting.service import run
    from tests.signals_helpers import (
        AS_OF,
        RISING_OI,
        SYM,
        seed_candles,
        seed_macro,
        seed_news,
        seed_open_interest,
        settings,
    )

    s = settings()
    seed_candles(engine, 6.0, intraday=True, slopes={})
    seed_open_interest(engine, RISING_OI)
    seed_macro(engine, s)
    seed_news(engine, s)
    cfg = build(s, now=AS_OF + timedelta(days=1), symbols=[SYM], timeframes=["15m"], start=AS_OF - timedelta(hours=6),
                end=AS_OF, in_sample_end=AS_OF - timedelta(hours=4), validation_end=AS_OF - timedelta(hours=2),
                fractional_units=True)
    rid = run(engine, s, cfg, clock=lambda: AS_OF + timedelta(hours=1))["id"]
    return engine, rid


def test_experiments_are_stored_with_their_protocol(stored_run):
    from app.research.experiments import run_experiments
    from app.research.views import experiment_view, experiments_view

    engine, rid = stored_run
    rows = run_experiments(engine, rid, clock=lambda: T)
    assert rows[0]["key"] == "baseline" and len(rows) == 1 + len(EXPERIMENTS)
    assert rows[0]["status"] == "baseline"
    assert {r["status"] for r in rows[1:]} <= {"insufficient_data", "rejected_training", "rejected_validation",
                                               "not_applicable"}  # a 6-hour sample proves nothing
    listed = experiments_view(engine, run_id=rid)
    assert listed["count"] == len(rows)
    one = experiment_view(engine, listed["experiments"][0]["id"])["experiment"]
    assert one["config"]["protocol"] == PROTOCOL and len(one["config_hash"]) == 64
    assert set(one["results"]) >= {"in_sample", "validation", "verdict_reasons"}
    assert "out_of_sample" not in one["results"]


def test_forward_oos_only_for_frozen_candidates_and_only_after_the_freeze(stored_run):
    from sqlalchemy.orm import Session

    from app.database.models import ResearchExperiment
    from app.research.experiments import forward_oos, run_experiments

    engine, rid = stored_run
    rows = run_experiments(engine, rid, clock=lambda: T)
    with Session(engine) as session:
        ids = [r.id for r in session.query(ResearchExperiment).order_by(ResearchExperiment.id)]
    with pytest.raises(ValueError, match="frozen candidate"):
        forward_oos(engine, ids[1], rid)
    from tests.signals_helpers import AS_OF

    with Session(engine) as session, session.begin():
        frozen = ResearchExperiment(**{**rows[1], "status": "candidate_frozen", "frozen_at": AS_OF + timedelta(days=1)})
        session.add(frozen)
        session.flush()
        later = ResearchExperiment(**{**rows[1], "status": "candidate_frozen", "frozen_at": AS_OF - timedelta(hours=1)})
        session.add(later)
        session.flush()
        frozen_id, later_id = frozen.id, later.id
    with pytest.raises(ValueError, match="no decisions after the freeze"):
        forward_oos(engine, frozen_id, rid)
    out = forward_oos(engine, later_id, rid)
    assert out["frozen_at"] == AS_OF - timedelta(hours=1) and set(out) >= {"baseline", "filtered"}


def test_engine_1_runs_are_refused(stored_run):
    from sqlalchemy import update

    from app.database.models import BacktestDecision
    from app.research.experiments import run_experiments

    engine, rid = stored_run
    with engine.begin() as conn:
        for row in conn.execute(BacktestDecision.__table__.select().where(BacktestDecision.run_id == rid)):
            rec = dict(row.record)
            if rec.get("shadow"):
                rec["shadow"] = {k: v for k, v in rec["shadow"].items() if k not in ("entry_time", "exit_time")}
            conn.execute(update(BacktestDecision).where(BacktestDecision.id == row.id).values(record=rec))
    with pytest.raises(ValueError, match="predates backtest-engine-2"):
        run_experiments(engine, rid, clock=lambda: T)
