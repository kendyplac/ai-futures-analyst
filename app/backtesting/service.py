"""Backtest orchestration (Stage 13): replay the decisions with the production engines, simulate the hypothetical
trades per segment and cost scenario, compute metrics and the rule analysis, hash everything and store the run.

Order of work (the lookahead boundary): 1. decisions are replayed first, each from the readers' point-in-time view
at its own decision time; 2. only then is the stored price and funding history loaded for OUTCOMES, which can never
flow back into a decision. Hypothetical simulation only: no order is placed, nothing is traded.
"""

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.backtesting import analysis
from app.backtesting.config import ENGINE_VERSION, BacktestConfig, config_from_dict
from app.backtesting.metrics import decision_summary, drawdown_series, trade_metrics
from app.backtesting.portfolio import Market, shadow_outcome, simulate_portfolio
from app.backtesting.replay import parameter_record, parameters, replay
from app.backtesting.repository import BacktestRepository
from app.backtesting.simulator import Bar, FundingSchedule
from app.derivatives.api import exact_json

LIMITATIONS = [
    "Historical performance does not guarantee future results. Every result is a hypothetical simulation.",
    ("Costs are ASSUMPTIONS (fees from the configuration, fixed spread and slippage in basis points, an assumed "
     "funding rate where no settled history is stored): no historical order-book or fill data exists."),
    ("Target fills are assumed on a touch (limit order at the target); stops fill at the stop price minus the stop "
     "slippage, or at the open when the price gapped through them."),
    "When a bar reaches the stop and a target, the stop is assumed first unless complete 5m bars resolve the order.",
    ("The macro calendar and news are only known from the day collection started: for older decisions macro event "
     "risk is unknown and, with macro_mode=unavailable, not required (it is never filled with today's calendar)."),
    ("Derivatives history (open interest, long/short) is limited by what was backfilled; without it the 1H / 4H "
     "rules (which require derivatives) give NO TRADE - reported, never substituted."),
    "Win rates and scores describe the past sample; they are not probabilities of future success.",
]


def clean(obj: Any) -> Any:
    """Exact JSON with every Decimal in canonical form (trailing zeros removed - exact, never rounded), so a result
    and its re-computation from stored strings print identically."""
    from decimal import Decimal

    from app.database.types import canonical_decimal

    def walk(x: Any) -> Any:
        if isinstance(x, Decimal):
            return canonical_decimal(x)
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items()}
        if isinstance(x, (list, tuple)):
            return [walk(v) for v in x]
        return x

    return exact_json(walk(x=obj))


def _canonical(obj: Any) -> str:
    return json.dumps(exact_json(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(obj: Any) -> str:
    return hashlib.sha256(_canonical(obj).encode()).hexdigest()


def rules_versions(cfg: BacktestConfig) -> dict[str, Any]:
    from app.risk.engine import RULES_VERSION as RISK
    from app.signals.rules import TIMEFRAME_RULES

    return {"signals": {tf: TIMEFRAME_RULES[tf] for tf in cfg.timeframes}, "risk": RISK, "engine": ENGINE_VERSION}


def _timeframes_read(cfg: BacktestConfig) -> set[str]:
    from app.signals.inputs import INTRADAY, TIMEFRAMES

    tfs = set()
    for tf in cfg.timeframes:
        if tf in INTRADAY:
            tfs |= {INTRADAY[tf]["primary"].value, *(t.value for _, t in INTRADAY[tf]["context"])}
        else:
            tfs |= {TIMEFRAMES[tf][0].value, TIMEFRAMES[tf][1].value}
    tfs.add("5m")  # the finer bars that may resolve an ambiguous bar
    return tfs


def data_fingerprint(engine: Any, cfg: BacktestConfig) -> dict[str, Any]:
    """What the run read: a hash of every candle in reach of a decision or outcome, and the number of other stored
    rows known by the end of the period. A later backfill of this period changes it (and the run must be re-run)."""
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from app.database import models as m
    from app.market_data.repository import CandleRepository
    from app.market_data.timeframes import Timeframe

    repo = CandleRepository(engine)
    candles = {}
    for symbol in cfg.symbols:
        for tfv in sorted(_timeframes_read(cfg)):
            tf = Timeframe(tfv)
            rows = repo.get_candles("okx", symbol, tf, limit=1_000_000, start=cfg.start - tf.delta * 1001,
                                    end=cfg.end)
            h = hashlib.sha256()
            for c in rows:
                h.update(f"{c.open_time.isoformat()}|{c.open}|{c.high}|{c.low}|{c.close}|{c.volume}|{c.is_final}\n"
                         .encode())
            candles[f"{symbol}/{tfv}"] = {"rows": len(rows), "sha256": h.hexdigest()}
    counts: dict[str, int] = {}
    with Session(engine) as session:
        for name, model in (("funding", m.DerivativeFundingRate), ("open_interest", m.DerivativeOpenInterest),
                            ("long_short", m.DerivativeLongShortRatio), ("liquidations", m.DerivativeLiquidation)):
            counts[name] = session.scalar(select(func.count(model.id)).where(
                model.symbol.in_(list(cfg.symbols)), model.available_at <= cfg.end)) or 0
        counts["news_items"] = session.scalar(select(func.count(m.NewsItem.id)).where(
            m.NewsItem.first_seen_at <= cfg.end)) or 0
        counts["macro_revisions"] = session.scalar(select(func.count(m.MacroEventRevision.id)).where(
            m.MacroEventRevision.seen_at <= cfg.end)) or 0
        counts["ai_classifications"] = session.scalar(select(func.count(m.AiNewsClassification.id)).where(
            m.AiNewsClassification.created_at <= cfg.end)) or 0
        counts["ai_commentaries"] = session.scalar(select(func.count(m.AiCommentary.id)).where(
            m.AiCommentary.created_at <= cfg.end)) or 0
    return {"candles": candles, "rows_known_by_end": counts}


def load_market(engine: Any, cfg: BacktestConfig) -> Market:
    """Final candles of the period (outcomes only) and the stored settled funding."""
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from app.database.models import DerivativeFundingRate
    from app.market_data.repository import CandleRepository
    from app.market_data.timeframes import Timeframe

    repo = CandleRepository(engine)

    def bars(symbol: str, tfv: str) -> list[Bar]:
        tf = Timeframe(tfv)
        rows = repo.get_candles("okx", symbol, tf, limit=1_000_000, start=cfg.start, end=cfg.end - tf.delta)
        return [Bar(c.open_time, c.open_time + tf.delta, c.open, c.high, c.low, c.close) for c in rows if c.is_final]

    market = Market()
    for symbol in cfg.symbols:
        for tf in cfg.timeframes:
            market.bars[(symbol, tf)] = bars(symbol, {"1H": "1h", "4H": "4h"}.get(tf, tf))
        if any(tf != "5m" for tf in cfg.timeframes):
            market.fine[symbol] = bars(symbol, "5m")
        with Session(engine) as session:
            rows = session.scalars(select(DerivativeFundingRate).where(
                DerivativeFundingRate.exchange == "okx", DerivativeFundingRate.symbol == symbol,
                DerivativeFundingRate.kind == "settled",
                DerivativeFundingRate.funding_time >= cfg.start - timedelta(hours=8),
                DerivativeFundingRate.funding_time <= cfg.end + timedelta(hours=8))
                .order_by(DerivativeFundingRate.funding_time)).all()
        events = {r.funding_time: (r.realized_rate if r.realized_rate is not None else r.rate) for r in rows}
        market.funding[symbol] = FundingSchedule(sorted(events.items()))
    return market


def segment_of(cfg: BacktestConfig, at: datetime) -> str:
    for name, start, end in cfg.segments():
        if start <= at < end:
            return name
    return "outside"


def simulate_all(decisions: list[dict[str, Any]], market: Market, cfg: BacktestConfig,
                 risk_params: Any) -> dict[str, Any]:
    for d in decisions:
        at = datetime.fromisoformat(d["decision_time"])
        d["segment"] = segment_of(cfg, at)
        d["shadow"] = shadow_outcome(d, market, cfg, cfg.scenarios)
    scenarios: dict[str, Any] = {}
    trades_all: list[dict[str, Any]] = []
    for name, scenario in cfg.scenarios.items():
        scenarios[name] = {}
        for seg in cfg.segments():
            sim = simulate_portfolio(decisions, market, cfg, scenario=scenario, segment=seg, risk_params=risk_params)
            seg_decisions = [d for d in decisions if d["segment"] == seg[0]]
            metrics = trade_metrics(sim["trades"], sim["curve"], cfg.initial_capital,
                                    bootstrap_samples=cfg.bootstrap_samples, seed=cfg.seed)
            scenarios[name][seg[0]] = {
                "start": seg[1], "end": seg[2], "metrics": metrics,
                "decisions": decision_summary(seg_decisions, sim["skipped"], sim["trades"]),
                "skipped": sim["skipped"], "curve": sim["curve"], "drawdown": drawdown_series(sim["curve"])}
            trades_all += [{**t, "scenario": name} for t in sim["trades"]]
    walk = {}
    for win in cfg.walk_forward_windows():
        sim = simulate_portfolio(decisions, market, cfg, scenario=cfg.scenarios["base"], segment=win,
                                 risk_params=risk_params)
        m = trade_metrics(sim["trades"], sim["curve"], cfg.initial_capital, bootstrap_samples=cfg.bootstrap_samples,
                          seed=cfg.seed)
        walk[win[0]] = {"start": win[1], "end": win[2], **{k: m[k] for k in (
            "trades", "net_profit", "return_percent", "expectancy_r", "win_rate", "profit_factor",
            "max_drawdown_percent", "warnings")}}
    sensitivity = {seg: {name: {k: scenarios[name][seg]["metrics"][k] for k in (
        "trades", "pnl_before_costs", "net_profit", "costs_total", "expectancy_r", "expectancy_r_before_costs",
        "profit_factor", "max_drawdown_percent")} for name in cfg.scenarios} for seg, _, _ in cfg.segments()}
    return {
        "segments": [{"name": n, "start": s, "end": e} for n, s, e in cfg.segments()],
        "scenarios": scenarios, "walk_forward": walk, "cost_sensitivity": sensitivity,
        "rule_analysis": analysis.rule_analysis(decisions, seed=cfg.seed),
        "threshold_sweep": analysis.threshold_sweep(decisions),
        "shadow_by_timeframe": analysis.by_dimension(decisions, lambda d: d["timeframe"]),
        "shadow_by_side": analysis.by_dimension(decisions, lambda d: d["levels"]["side"]),
        "shadow_by_symbol": analysis.by_dimension(decisions, lambda d: d["symbol"]),
        "limitations": LIMITATIONS,
        "trades": trades_all,
    }


def summarize(result: dict[str, Any]) -> dict[str, Any]:
    keys = ("trades", "net_profit", "pnl_before_costs", "return_percent", "expectancy_r", "win_rate",
            "profit_factor", "max_drawdown_percent", "warnings")
    return {name: {seg: {k: v["metrics"][k] for k in keys} for seg, v in segs.items()}
            for name, segs in result["scenarios"].items()}


def run_hash(payload: dict[str, Any]) -> str:
    return _sha(payload)


def _hash_payload(meta: dict[str, Any], decisions: list[dict[str, Any]], trades: list[dict[str, Any]],
                  result: dict[str, Any]) -> dict[str, Any]:
    return {"meta": meta, "decisions": decisions, "trades": trades, "result": result}


def execute(engine: Any, settings: Any, cfg: BacktestConfig, *, progress: Callable[[int, int], None] | None = None,
            should_stop: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Replay + simulate in memory (nothing stored)."""
    _, risk_params = parameters(settings, cfg)
    meta = {"engine_version": ENGINE_VERSION, "config": cfg.as_dict(), "config_hash": cfg.config_hash(),
            "rules_versions": rules_versions(cfg), "parameters": parameter_record(settings, cfg),
            "data_fingerprint": data_fingerprint(engine, cfg)}
    decisions = replay(engine, settings, cfg, progress=progress, should_stop=should_stop)
    market = load_market(engine, cfg)  # only now: outcomes never feed a decision
    full = simulate_all(decisions, market, cfg, risk_params)
    trades = clean(full.pop("trades"))
    decisions_json, result = clean(decisions), clean(full)
    digest = run_hash(_hash_payload(clean(meta), decisions_json, trades, result))
    return {"meta": clean(meta), "decisions": decisions_json, "trades": trades, "result": result,
            "summary": clean(summarize(full)), "run_hash": digest}


def run(engine: Any, settings: Any, cfg: BacktestConfig, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        dry_run: bool = False, progress: Callable[[int, int], None] | None = None,
        should_stop: Callable[[], bool] | None = None) -> dict[str, Any]:
    repo = BacktestRepository(engine)
    run_id = None
    if not dry_run:
        meta0 = {"engine_version": ENGINE_VERSION, "config": clean(cfg.as_dict()), "config_hash": cfg.config_hash(),
                 "rules_versions": rules_versions(cfg), "parameters": clean(parameter_record(settings, cfg)),
                 "data_fingerprint": {"status": "computed at completion"}}
        run_id = repo.create({"created_at": clock(), "status": "running", "start_at": cfg.start, "end_at": cfg.end,
                              "symbols": list(cfg.symbols), "timeframes": list(cfg.timeframes),
                              **{k: meta0[k] for k in ("engine_version", "config", "config_hash", "rules_versions",
                                                       "parameters", "data_fingerprint")}})
    try:
        out = execute(engine, settings, cfg, progress=progress, should_stop=should_stop)
    except KeyboardInterrupt:
        if run_id is not None:
            repo.abort(run_id, status="interrupted", error="interrupted by the user", at=clock())
        raise
    except Exception as exc:
        if run_id is not None:
            repo.abort(run_id, status="failed", error=f"{type(exc).__name__}: {exc}", at=clock())
        raise
    if run_id is not None:
        _store(repo, run_id, out, completed_at=clock())
    return {"id": run_id, "dry_run": dry_run, "status": "completed", "run_hash": out["run_hash"],
            "config": out["meta"]["config"], "rules_versions": out["meta"]["rules_versions"],
            "decisions": len(out["decisions"]), "trades": len(out["trades"]), "summary": out["summary"],
            "cost_sensitivity": out["result"]["cost_sensitivity"], "limitations": LIMITATIONS}


def _store(repo: BacktestRepository, run_id: int, out: dict[str, Any], *, completed_at: datetime) -> None:
    decisions = [{"seq": i, "symbol": d["symbol"], "timeframe": d["timeframe"],
                  "decision_time": datetime.fromisoformat(d["decision_time"]), "segment": d["segment"],
                  "signal_decision": d["signal"]["decision"], "risk_decision": d["risk"]["decision"], "record": d}
                 for i, d in enumerate(out["decisions"])]
    trades = [{"scenario": t["scenario"], "segment": t["segment"], "seq": t["n"], "symbol": t["symbol"],
               "timeframe": t["timeframe"], "side": t["side"], "entry_time": datetime.fromisoformat(t["entry_time"]),
               "exit_time": datetime.fromisoformat(t["exit_time"]), "exit_reason": t["exit_reason"], "record": t}
              for t in out["trades"]]
    repo.complete(run_id, completed_at=completed_at, decisions=decisions, trades=trades, summary=out["summary"],
                  result=out["result"], run_hash=out["run_hash"],
                  data_fingerprint=out["meta"]["data_fingerprint"])  # part of the hashed meta


def stored_payload(repo: BacktestRepository, run: Any) -> tuple[dict[str, Any], list[dict[str, Any]],
                                                                list[dict[str, Any]]]:
    meta = {"engine_version": run.engine_version, "config": run.config, "config_hash": run.config_hash,
            "rules_versions": run.rules_versions, "parameters": run.parameters,
            "data_fingerprint": run.data_fingerprint}
    decisions = [d.record for d in repo.decisions(run.id)[0]]
    trades_rows = repo.trades(run.id)[0]
    order = {name: i for i, name in enumerate(run.config["scenarios"])}
    trades_rows.sort(key=lambda t: (order.get(t.scenario, 99), ["in_sample", "validation", "out_of_sample"].index(
        t.segment) if t.segment in ("in_sample", "validation", "out_of_sample") else 9, t.seq))
    return meta, decisions, [t.record for t in trades_rows]


def verify(repo: BacktestRepository, run: Any) -> dict[str, Any]:
    """Integrity: the stored decisions, trades and results still hash to the stored run hash, the stored metrics are
    re-computed from the stored trades and curves, and the configuration hash matches."""
    out: dict[str, Any] = {"id": run.id, "status": run.status, "run_hash_matches": None, "metrics_match": None,
                           "config_hash_matches": None, "verified": None, "differences": [], "reason": None}
    if run.status != "completed":
        out["reason"] = f"the run is {run.status}: only completed runs carry results to verify"
        return out
    try:
        return _verify(repo, run, out)
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError) as exc:  # a corrupted stored run
        out.update({"verified": False, "reason": f"the stored run cannot be re-computed: {type(exc).__name__}"})
        return out


def _verify(repo: BacktestRepository, run: Any, out: dict[str, Any]) -> dict[str, Any]:
    meta, decisions, trades = stored_payload(repo, run)
    out["config_hash_matches"] = hashlib.sha256(json.dumps(run.config, sort_keys=True, separators=(",", ":"))
                                                .encode()).hexdigest() == run.config_hash
    out["run_hash_matches"] = run_hash(_hash_payload(meta, decisions, trades, run.result)) == run.run_hash
    diffs = []
    cfg = run.config
    for name, segs in (run.result.get("scenarios") or {}).items():
        for seg, v in segs.items():
            rows = [t for t in trades if t["scenario"] == name and t["segment"] == seg]
            again = clean(trade_metrics(rows, v["curve"], cfg["initial_capital"],
                                        bootstrap_samples=cfg["bootstrap_samples"], seed=cfg["seed"]))
            if again != v["metrics"]:
                diffs.append(f"metrics:{name}/{seg}")
    out["metrics_match"] = not diffs
    out["differences"] = diffs + ([] if out["run_hash_matches"] else ["run_hash"]) + (
        [] if out["config_hash_matches"] else ["config_hash"])
    out["verified"] = bool(out["run_hash_matches"] and out["metrics_match"] and out["config_hash_matches"])
    return out


def verify_replay(engine: Any, settings: Any, run: Any, *, now: datetime) -> dict[str, Any]:
    """Re-run the backtest from the stored configuration against the stored data and compare the run hash."""
    out: dict[str, Any] = {"id": run.id, "data_unchanged": None, "rules_unchanged": None, "run_hash_matches": None,
                           "verified": None, "reason": None}
    cfg = config_from_dict(run.config, settings, now=now)
    out["data_unchanged"] = data_fingerprint(engine, cfg) == run.data_fingerprint
    out["rules_unchanged"] = rules_versions(cfg) == run.rules_versions and \
        clean(parameter_record(settings, cfg)) == run.parameters
    if not out["data_unchanged"]:
        out["reason"] = "the stored data of the period changed since the run (e.g. a backfill): a replay cannot match"
        return out
    if not out["rules_unchanged"]:
        out["reason"] = "the rules or parameters in this build differ from the run's: a replay cannot match"
        return out
    again = execute(engine, settings, cfg)
    out["run_hash_matches"] = again["run_hash"] == run.run_hash
    out["verified"] = out["run_hash_matches"]
    return out


__all__ = ["LIMITATIONS", "data_fingerprint", "execute", "load_market", "run", "simulate_all", "stored_payload",
           "verify", "verify_replay"]
