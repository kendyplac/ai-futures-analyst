"""Read side of the forward test (Stage 14): status, strategies, runs, positions, trades, decisions, metrics,
breakdowns, equity, NO TRADE reasons, the evaluation verdict and collection health. Shared by the read-only API and
the CLI (identical JSON). Every view carries the SIMULATED label: nothing here is a real account or a real profit.

Evaluation thresholds (``THRESHOLDS``) are targets fixed BEFORE any forward result, not guarantees of statistical
validity. Below the preliminary threshold the verdict is always ``INSUFFICIENT DATA — CONTINUE FORWARD TESTING``.
Nothing is ever promoted automatically: even a positive verdict only means "ready for a human review".
"""

from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app.paper_trading.engine import OPEN_STATUSES, REASON_CATEGORIES, category
from app.paper_trading.strategies import DESIGNATIONS, SIMULATED, definitions_view

THRESHOLDS = {"preliminary": {"closed_trades": 100, "days": 30},
              "stronger": {"closed_trades": 200, "days": 60},
              "preferred_days": 90}
INSUFFICIENT = "INSUFFICIENT DATA — CONTINUE FORWARD TESTING"
CAVEATS = [
    "SIMULATED results: hypothetical capital, assumed costs and fills; they are not real profits or losses.",
    ("Trades are not independent (overlapping market conditions, one market phase can dominate a period): the "
     "bootstrap intervals assume independence and are therefore optimistic."),
    ("No order-book data: spread and slippage are fixed assumptions; target fills on a touch are optimistic, the "
     "stop-first rule for ambiguous bars is pessimistic."),
    ("A frozen version is UNVALIDATED until a forward evaluation and a human review say otherwise; a positive "
     "verdict is never applied automatically."),
]


class ParamError(ValueError):
    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category


def _utc(x: datetime | None) -> datetime | None:
    if x is None:
        return None
    return x.astimezone(UTC) if x.tzinfo else x.replace(tzinfo=UTC)


def _D(x: Any) -> Decimal:
    return Decimal(str(x)) if x is not None else Decimal(0)


def _run_row(engine: Engine, run_id: int) -> tuple[Any, Any]:
    from app.database.models import ForwardRun, StrategyVersion

    with Session(engine) as session:
        run = session.get(ForwardRun, run_id)
        if run is None:
            raise ParamError("not_found", f"forward run {run_id} not found")
        return run, session.get(StrategyVersion, run.strategy_version_id)


def _run_summary(run: Any, sv: Any) -> dict[str, Any]:
    return {"id": run.id, "version": run.version, "status": run.status, "strategy_status": sv.status,
            "designation": sv.designation, "config_hash": run.config_hash, "created_at": run.created_at,
            "started_at": run.started_at, "stopped_at": run.stopped_at, "stop_reason": run.stop_reason,
            "last_tick_at": run.last_tick_at, "mode": SIMULATED}


# ------------------------------------------------------------------ strategies and runs


def strategies_view(engine: Engine) -> dict[str, Any]:
    from app.database.models import StrategyVersion

    with Session(engine) as session:
        rows = list(session.scalars(select(StrategyVersion).order_by(StrategyVersion.id)))
    return {"mode": SIMULATED, "statuses": DESIGNATIONS,
            "stored": [{"version": r.version, "status": r.status, "designation": r.designation,
                        "config_hash": r.config_hash, "engine_version": r.engine_version, "created_at": r.created_at,
                        "description": r.description} for r in rows],
            "defined_in_code": definitions_view(),
            "note": "a stored version is immutable; 'validated' is never set by code"}


def strategy_view(engine: Engine, version: str) -> dict[str, Any]:
    from app.database.models import StrategyVersion
    from app.paper_trading.strategies import verify_config

    with Session(engine) as session:
        row = session.scalar(select(StrategyVersion).where(StrategyVersion.version == version))
    if row is None:
        raise ParamError("not_found", f"strategy version {version!r} is not stored (freeze it first)")
    problems = verify_config(row.config, row.config_hash)
    return {"mode": SIMULATED, "version": row.version, "status": row.status, "designation": row.designation,
            "config_hash": row.config_hash, "integrity": {"ok": not problems, "problems": problems},
            "created_at": row.created_at, "config": row.config}


def runs_view(engine: Engine) -> dict[str, Any]:
    from app.database.models import ForwardRun, StrategyVersion

    with Session(engine) as session:
        rows = list(session.execute(select(ForwardRun, StrategyVersion).join(
            StrategyVersion, StrategyVersion.id == ForwardRun.strategy_version_id).order_by(ForwardRun.id.desc())))
    return {"mode": SIMULATED, "runs": [_run_summary(r, sv) for r, sv in rows]}


def run_view(engine: Engine, run_id: int) -> dict[str, Any]:
    from app.database.models import ForwardDecision, PaperPosition

    run, sv = _run_row(engine, run_id)
    with Session(engine) as session:
        decisions = session.scalar(select(func.count(ForwardDecision.id)).where(ForwardDecision.run_id == run_id))
        by_status = dict(session.execute(select(PaperPosition.status, func.count(PaperPosition.id)).where(
            PaperPosition.run_id == run_id).group_by(PaperPosition.status)).all())
        last = session.scalar(select(func.max(ForwardDecision.decision_time)).where(ForwardDecision.run_id == run_id))
    return {**_run_summary(run, sv), "decisions": decisions or 0, "positions": by_status,
            "last_decision_time": last, "symbols": sv.config["symbols"], "timeframes": sv.config["timeframes"]}


# ------------------------------------------------------------------ positions, trades, decisions


def _positions(engine: Engine, run_id: int, statuses: tuple[str, ...] | None = None) -> list[Any]:
    from app.database.models import PaperPosition

    with Session(engine) as session:
        stmt = select(PaperPosition).where(PaperPosition.run_id == run_id)
        if statuses:
            stmt = stmt.where(PaperPosition.status.in_(statuses))
        return list(session.scalars(stmt.order_by(PaperPosition.id)))


def _position_dict(p: Any, events: list[Any] | None = None) -> dict[str, Any]:
    out = {"id": p.id, "decision_id": p.decision_id, "symbol": p.symbol, "timeframe": p.timeframe, "side": p.side,
           "decision_time": p.decision_time, "status": p.status, "plan": p.plan, "state": p.state,
           "closed_at": p.closed_at, "updated_at": p.updated_at, "simulated": True}
    if events is not None:
        out["events"] = [{"seq": e.seq, "kind": e.kind, "time": e.event_time, "data": e.data,
                          "recorded_at": e.recorded_at} for e in events]
    return out


def positions_view(engine: Engine, run_id: int, *, status: str | None = None) -> dict[str, Any]:
    from app.database.models import PaperPositionEvent

    _run_row(engine, run_id)
    if status not in (None, "open", "closed", "all", "cancelled", "conflict"):
        raise ParamError("invalid_parameter", "status must be open, closed, cancelled, conflict or all")
    statuses = {"open": OPEN_STATUSES, "closed": ("closed",), "cancelled": ("cancelled",),
                "conflict": ("conflict",)}.get(status or "open")
    rows = _positions(engine, run_id, statuses)
    with Session(engine) as session:
        events = {p.id: list(session.scalars(select(PaperPositionEvent).where(
            PaperPositionEvent.position_id == p.id).order_by(PaperPositionEvent.seq))) for p in rows}
    return {"mode": SIMULATED, "run_id": run_id, "status_filter": status or "open",
            "positions": [_position_dict(p, events[p.id]) for p in rows]}


def _decision_modes(engine: Engine, run_id: int) -> dict[int, str]:
    """decision id -> ``live`` / ``catch_up`` (Stage 14.1: the two are evaluated separately)."""
    from app.database.models import ForwardDecision

    with Session(engine) as session:
        return dict(session.execute(select(ForwardDecision.id, ForwardDecision.mode).where(
            ForwardDecision.run_id == run_id)).all())


def _trade(p: Any, mode: str | None = None) -> dict[str, Any]:
    s, plan = p.state, p.plan
    return {"position_id": p.id, "decision_mode": mode, "symbol": p.symbol, "timeframe": p.timeframe, "side": p.side,
            "decision_time": p.decision_time, "entry_time": s.get("entry_time"), "exit_time": s.get("exit_time"),
            "exit_reason": s.get("exit_reason"), "score": plan.get("score"), "regime": plan.get("regime"),
            "higher_regime": plan.get("higher_regime"), "volatility_state": plan.get("volatility_state"),
            "risk_decision": plan.get("risk_decision"), "notional": plan.get("notional"),
            "net_pnl": s.get("net_pnl", s.get("realized")), "gross_pnl": s.get("gross_pnl"),
            "r_net": s.get("r_net"), "r_gross": s.get("r_gross"), "fees": s.get("fees"),
            "spread_cost": s.get("spread_cost"), "slippage_cost": s.get("slippage_cost"),
            "funding": s.get("funding"), "funding_assumed": s.get("funding_assumed"),
            "holding_seconds": s.get("holding_seconds"), "mae_r": s.get("mae_r"), "mfe_r": s.get("mfe_r"),
            "stress": s.get("stress"), "flags": s.get("flags") or {}}


def trades_view(engine: Engine, run_id: int) -> dict[str, Any]:
    _run_row(engine, run_id)
    modes = _decision_modes(engine, run_id)
    return {"mode": SIMULATED, "run_id": run_id,
            "trades": [_trade(p, modes.get(p.decision_id)) for p in _positions(engine, run_id, ("closed",))]}


def decisions_view(engine: Engine, run_id: int, *, outcome: str | None = None, symbol: str | None = None,
                   timeframe: str | None = None, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    from app.database.models import ForwardDecision

    _run_row(engine, run_id)
    if outcome not in (None, "LONG", "SHORT", "NO_TRADE"):
        raise ParamError("invalid_parameter", "outcome must be LONG, SHORT or NO_TRADE")
    if not 1 <= limit <= 1000 or offset < 0:
        raise ParamError("invalid_parameter", "limit must be 1..1000 and offset >= 0")
    with Session(engine) as session:
        stmt = select(ForwardDecision).where(ForwardDecision.run_id == run_id)
        for col, val in ((ForwardDecision.outcome, outcome), (ForwardDecision.symbol, symbol),
                         (ForwardDecision.timeframe, timeframe)):
            if val is not None:
                stmt = stmt.where(col == val)
        total = session.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = list(session.scalars(stmt.order_by(ForwardDecision.decision_time.desc(), ForwardDecision.id.desc())
                                    .offset(offset).limit(limit)))
    return {"mode": SIMULATED, "run_id": run_id, "total": total, "offset": offset, "limit": limit,
            "decisions": [{"id": d.id, "symbol": d.symbol, "timeframe": d.timeframe, "decision_time": d.decision_time,
                           "created_at": d.created_at, "strategy_version": d.strategy_version,
                           "config_hash": d.config_hash, "signal": d.signal_decision, "score": d.score,
                           "outcome": d.outcome, "reasons": d.reasons, "mode": d.mode,
                           "evaluation_delay_seconds": d.evaluation_delay_seconds, "snapshot_hash": d.snapshot_hash,
                           "record": d.record} for d in rows]}


def no_trade_view(engine: Engine, run_id: int) -> dict[str, Any]:
    from app.database.models import ForwardDecision

    _run_row(engine, run_id)
    with Session(engine) as session:
        rows = list(session.execute(select(ForwardDecision.timeframe, ForwardDecision.outcome,
                                           ForwardDecision.signal_decision, ForwardDecision.reasons)
                                    .where(ForwardDecision.run_id == run_id)))
    no = [r for r in rows if r.outcome == "NO_TRADE"]
    reasons = Counter(x for r in no for x in r.reasons)
    cats = Counter(category(x) for r in no for x in set(r.reasons))
    return {"mode": SIMULATED, "run_id": run_id, "decisions": len(rows), "no_trade": len(no),
            "trades_signalled": len(rows) - len(no),
            "no_trade_by_timeframe": dict(Counter(r.timeframe for r in no)),
            "directional_signals_blocked": sum(1 for r in no if r.signal_decision in ("LONG", "SHORT")),
            "reasons": dict(reasons.most_common()), "categories": dict(cats.most_common()),
            "category_definitions": {k: list(v) for k, v in REASON_CATEGORIES.items()},
            "note": "NO TRADE is a valid result; a decision can have several reasons (categories count decisions)"}


# ------------------------------------------------------------------ metrics, breakdowns, equity, evaluation


def _equity(engine: Engine, run_id: int) -> list[dict[str, Any]]:
    from app.database.models import PaperEquityPoint

    with Session(engine) as session:
        rows = list(session.scalars(select(PaperEquityPoint).where(PaperEquityPoint.run_id == run_id)
                                    .order_by(PaperEquityPoint.time)))
    return [{"time": r.time, **r.values} for r in rows]


def equity_view(engine: Engine, run_id: int) -> dict[str, Any]:
    from app.backtesting.metrics import max_drawdown

    _, sv = _run_row(engine, run_id)
    points = _equity(engine, run_id)
    dd, dd_pct = max_drawdown([_D(p["mtm_equity"]) for p in points]) if points else (Decimal(0), None)
    daily: dict[str, dict[str, Any]] = {}
    for p in points:
        daily[_utc(p["time"]).date().isoformat()] = p  # the last point of each UTC day
    days = sorted(daily)
    prev = _D(sv.config["portfolio"]["initial_capital"])
    per_day = []
    for d in days:
        eq = _D(daily[d]["mtm_equity"])
        per_day.append({"day": d, "mtm_equity": eq, "change": eq - prev})
        prev = eq
    return {"mode": SIMULATED, "run_id": run_id, "initial_capital": sv.config["portfolio"]["initial_capital"],
            "points": points, "max_drawdown": dd, "max_drawdown_percent": dd_pct, "daily": per_day}


def _r_stats(values: list[float], seed: int = 13) -> dict[str, Any]:
    from app.backtesting.metrics import bootstrap_mean

    n = len(values)
    return {"n": n, "mean_r": round(sum(values) / n, 6) if n else None,
            "bootstrap": bootstrap_mean(values, samples=2000, seed=seed) if n >= 2 else None}


def _historical_reference(engine: Engine) -> list[dict[str, Any]]:
    """The Stage 13.5 research baseline per backtest run (production rules, historical, already seen data)."""
    from app.database.models import BacktestRun, ResearchExperiment

    out = []
    with Session(engine) as session:
        rows = list(session.execute(select(ResearchExperiment, BacktestRun.timeframes).join(
            BacktestRun, BacktestRun.id == ResearchExperiment.run_id).where(
            ResearchExperiment.key == "baseline", ResearchExperiment.rules_version == "research-filters-1")
            .order_by(ResearchExperiment.id)))
    for exp, tfs in rows:
        for seg in ("in_sample", "validation"):
            b = ((exp.results or {}).get(seg) or {}).get("baseline")
            if b:
                out.append({"backtest_run": exp.run_id, "timeframes": tfs, "segment": seg, "n": b["n"],
                            "mean_r_base": b["mean_r_base"], "mean_r_stress": b["mean_r_stress"],
                            "mean_r_base_ci95": b.get("mean_r_base_ci95")})
    return out


def _mode_stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """Statistics of ONE group of closed trades (live or catch-up) from those trades only - never mixed with the
    other group. Drawdown needs the portfolio equity curve and is reported for all trades only."""
    r = [float(_D(t["r_net"])) for t in trades]
    net = [_D(t["net_pnl"]) for t in trades]
    won = sum((x for x in net if x > 0), Decimal(0))
    lost = -sum((x for x in net if x < 0), Decimal(0))
    costs = sum((_D(t.get("fees")) + _D(t.get("spread_cost")) + _D(t.get("slippage_cost")) for t in trades),
                Decimal(0))
    return {"closed_trades": len(trades), "expectancy_r": _r_stats(r),
            "expectancy_r_stress": _r_stats([float(_D(t["stress"]["r_net"])) for t in trades if t.get("stress")]),
            "net_pnl": sum(net, Decimal(0)),
            "gross_pnl": sum((_D(t.get("gross_pnl")) for t in trades), Decimal(0)),
            "costs": costs, "funding": sum((_D(t.get("funding")) for t in trades), Decimal(0)),
            "win_rate": round(sum(1 for x in r if x > 0) / len(r), 6) if r else None,
            "profit_factor": round(float(won / lost), 4) if lost else None}


def metrics_view(engine: Engine, run_id: int) -> dict[str, Any]:
    from app.backtesting.metrics import trade_metrics

    run, sv = _run_row(engine, run_id)
    closed = _positions(engine, run_id, ("closed",))
    trades = [{**_trade(p), "score": p.plan.get("score")} for p in closed]
    points = _equity(engine, run_id)
    curve = [{"equity": _D(p["equity"]), "mtm_equity": _D(p["mtm_equity"])} for p in points] or [
        {"equity": _D(sv.config["portfolio"]["initial_capital"]),
         "mtm_equity": _D(sv.config["portfolio"]["initial_capital"])}]
    base = trade_metrics(trades, curve, sv.config["portfolio"]["initial_capital"], bootstrap_samples=2000, seed=13)
    stress = [float(_D(t["stress"]["r_net"])) for t in trades if t.get("stress")]
    r_net = [float(_D(t["r_net"])) for t in trades]
    wins = [x for x in r_net if x > 0]
    losses = [x for x in r_net if x < 0]
    open_pos = _positions(engine, run_id, OPEN_STATUSES)
    modes = _decision_modes(engine, run_id)
    by_mode = {m: _mode_stats([t for t, p in zip(trades, closed, strict=True) if modes.get(p.decision_id) == m])
               for m in ("live", "catch_up")}
    for k in ("by_side", "by_timeframe", "by_symbol", "by_score", "by_regime", "by_risk_decision"):
        base.pop(k, None)
    return {"mode": SIMULATED, "run_id": run_id, "version": run.version, **base,
            "expectancy_r_stress": _r_stats(stress),
            "average_win_r": round(sum(wins) / len(wins), 6) if wins else None,
            "average_loss_r": round(sum(losses) / len(losses), 6) if losses else None,
            "realized_reward_risk": round((sum(wins) / len(wins)) / abs(sum(losses) / len(losses)), 4)
            if wins and losses else None,
            "average_mae_r": round(sum(float(_D(t["mae_r"])) for t in trades) / len(trades), 6) if trades else None,
            "average_mfe_r": round(sum(float(_D(t["mfe_r"])) for t in trades) / len(trades), 6) if trades else None,
            "open_positions": len(open_pos),
            "unrealized_pnl": sum((_D(p.state.get("unrealized")) for p in open_pos), Decimal(0)),
            "closed_trades": len(trades), "by_decision_mode": by_mode,
            "decision_mode_note": ("live = decided within one bar of its close; catch_up = decided later (e.g. after an "
                                   "outage): point in time by availability but without live delays. The verdict uses "
                                   "live trades only."),
            "caveats": CAVEATS}


def breakdown_view(engine: Engine, run_id: int) -> dict[str, Any]:
    _run_row(engine, run_id)
    trades = [_trade(p) for p in _positions(engine, run_id, ("closed",))]

    def group(key: Any) -> dict[str, Any]:
        groups: dict[str, list[dict[str, Any]]] = {}
        for t in trades:
            groups.setdefault(str(key(t)), []).append(t)
        out = {}
        for k, ts in sorted(groups.items()):
            r = [float(_D(t["r_net"])) for t in ts]
            st = [float(_D(t["stress"]["r_net"])) for t in ts if t.get("stress")]
            out[k] = {"trades": len(ts), "net_pnl": sum((_D(t["net_pnl"]) for t in ts), Decimal(0)),
                      "mean_r": round(sum(r) / len(r), 6), "mean_r_stress": round(sum(st) / len(st), 6) if st
                      else None, "win_rate": round(sum(1 for x in r if x > 0) / len(r), 6),
                      "warning": "fewer than 30 trades: descriptive only" if len(ts) < 30 else None}
        return out

    def day(t: dict[str, Any]) -> str:
        return datetime.fromisoformat(t["exit_time"]).date().isoformat()

    def week(t: dict[str, Any]) -> str:
        y, w, _ = datetime.fromisoformat(t["exit_time"]).isocalendar()
        return f"{y}-W{w:02d}"

    weeks = group(week)
    return {"mode": SIMULATED, "run_id": run_id, "closed_trades": len(trades),
            "by_symbol": group(lambda t: t["symbol"]), "by_timeframe": group(lambda t: t["timeframe"]),
            "by_side": group(lambda t: t["side"]), "by_regime": group(lambda t: t["regime"]),
            "by_higher_regime": group(lambda t: t["higher_regime"]),
            "by_volatility": group(lambda t: t["volatility_state"]), "by_exit_reason": group(lambda t: t["exit_reason"]),
            "by_day": group(day), "by_week": weeks,
            "consistency": {"weeks": len(weeks), "positive_weeks": sum(1 for w in weeks.values() if w["net_pnl"] > 0)}}


def verdict_for(n: int, days: float, ci: list[float] | None, stress_mean: float | None) -> tuple[str, str]:
    """The verdict for ``n`` closed trades over ``days``: INSUFFICIENT DATA below the preliminary thresholds;
    otherwise the direction the base-cost interval and the stress-cost mean support. Never a promotion."""
    p, s = THRESHOLDS["preliminary"], THRESHOLDS["stronger"]
    if n < p["closed_trades"] or days < p["days"]:
        return INSUFFICIENT, "insufficient"
    level = "stronger" if n >= s["closed_trades"] and days >= s["days"] else "preliminary"
    if ci and ci[0] > 0 and stress_mean is not None and stress_mean > 0:
        direction = "POSITIVE AFTER BASE AND STRESS COSTS — NOT VALIDATED, HUMAN REVIEW REQUIRED"
    elif ci and ci[1] < 0:
        direction = "NEGATIVE — THE CANDIDATE LOSES AFTER COSTS"
    else:
        direction = "INCONCLUSIVE — THE INTERVAL INCLUDES ZERO"
    return f"{level.upper()}: {direction}", level


def evaluation_view(engine: Engine, run_id: int, *, now: datetime) -> dict[str, Any]:
    run, sv = _run_row(engine, run_id)
    m = metrics_view(engine, run_id)
    end = _utc(run.stopped_at) or now
    days = (end - _utc(run.started_at)).total_seconds() / 86400
    live = m["by_decision_mode"]["live"]
    n = live["closed_trades"]  # Stage 14.1: the verdict reads LIVE decisions only (catch-up is reported apart)
    p = THRESHOLDS["preliminary"]
    boot = live["expectancy_r"].get("bootstrap") or {}
    ci = boot.get("ci95") if isinstance(boot, dict) else None
    stress_mean = live["expectancy_r_stress"].get("mean_r")
    verdict, level = verdict_for(n, days, ci, stress_mean)
    return {"mode": SIMULATED, "run_id": run_id, "version": run.version, "designation": sv.designation,
            "verdict": verdict, "level": level, "promotion": "never automatic",
            "verdict_basis": ("LIVE trades only; CATCH_UP trades (decided more than one bar late) are reported "
                              "separately; ALL_TRADES is the whole simulated portfolio"),
            "observed": {
                "days": round(days, 2),
                "live": {**_group(live), "expectancy_r_ci95": ci},
                "catch_up": _group(m["by_decision_mode"]["catch_up"]),
                "all_trades": {"closed_trades": m["closed_trades"], "expectancy_r": m["expectancy_r"],
                               "net_profit": m["net_profit"], "pnl_before_costs": m["pnl_before_costs"],
                               "max_drawdown_percent": m["max_drawdown_percent"],
                               "profit_factor": m["profit_factor"], "win_rate": m["win_rate"],
                               "win_rate_ci95": m["win_rate_ci95"],
                               "realized_reward_risk": m["realized_reward_risk"],
                               "note": "portfolio totals (live + catch-up); the drawdown exists only at this level"}},
            "thresholds": THRESHOLDS,
            "remaining": {"closed_trades": max(0, p["closed_trades"] - n), "days": max(0.0, round(p["days"] - days, 2))},
            "historical_baseline": _historical_reference(engine),
            "comparison_note": ("the historical baseline is the same production rules in Stage 13.5 backtests (seen "
                                "data, assumed costs); it is a reference, not a benchmark the forward run must beat"),
            "caveats": CAVEATS}


def _group(g: dict[str, Any]) -> dict[str, Any]:
    """The flat summary of one trade group (live or catch-up) of ``metrics_view(...)["by_decision_mode"]``."""
    return {"closed_trades": g["closed_trades"], "expectancy_r": g["expectancy_r"]["mean_r"],
            "expectancy_r_stress": g["expectancy_r_stress"]["mean_r"], "net_pnl": g["net_pnl"],
            "win_rate": g["win_rate"], "profit_factor": g["profit_factor"]}


# ------------------------------------------------------------------ health and status


def health_view(engine: Engine, *, now: datetime) -> dict[str, Any]:
    from app.database.models import (
        CollectionRun,
        DerivativeFundingRate,
        DerivativeLiquidation,
        DerivativeLongShortRatio,
        DerivativeOpenInterest,
        MarketCandle,
        PaperTick,
    )

    warnings: list[str] = []
    with Session(engine) as session:
        ticks = list(session.scalars(select(PaperTick).order_by(PaperTick.started_at.desc(), PaperTick.id.desc())
                                     .limit(50)))
        last_tick = ticks[0] if ticks else None
        failing = 0
        for t in ticks:
            if t.status in ("completed", "running"):
                break
            failing += 1
        coll = session.get(CollectionRun, last_tick.collection_run_id) if last_tick and \
            last_tick.collection_run_id else None
        series = []
        for symbol in _observed_symbols(session):
            for tf, sec in (("5m", 300), ("15m", 900), ("1h", 3600), ("4h", 14400)):
                last = session.scalar(select(func.max(MarketCandle.open_time)).where(
                    MarketCandle.exchange == "okx", MarketCandle.symbol == symbol, MarketCandle.timeframe == tf,
                    MarketCandle.is_final.is_(True)))
                series.append(_fresh("candles", symbol, tf, _utc(last) + timedelta(seconds=sec) if last else None,
                                     sec, now))
            for period, sec in (("5m", 300), ("1H", 3600), ("4H", 14400)):
                last = session.scalar(select(func.max(DerivativeOpenInterest.period_end)).where(
                    DerivativeOpenInterest.symbol == symbol, DerivativeOpenInterest.period_seconds == sec,
                    DerivativeOpenInterest.is_final.is_(True)))
                series.append(_fresh("open_interest", symbol, period, _utc(last), sec, now))
            last = session.scalar(select(func.max(DerivativeFundingRate.funding_time)).where(
                DerivativeFundingRate.symbol == symbol, DerivativeFundingRate.kind == "settled"))
            series.append(_fresh("funding_settled", symbol, "8h", _utc(last), 28800, now))
            last = session.scalar(select(func.max(DerivativeLongShortRatio.period_end)).where(
                DerivativeLongShortRatio.symbol.in_([symbol, symbol.split("-")[0]]),
                DerivativeLongShortRatio.period_seconds == 3600))
            series.append(_fresh("long_short", symbol, "1H", _utc(last), 3600, now))
        liq_last = session.scalar(select(func.max(DerivativeLiquidation.event_time)))
        liq_24h = session.scalar(select(func.count(DerivativeLiquidation.id)).where(
            DerivativeLiquidation.event_time >= now - timedelta(hours=24))) or 0
    from app.database.models import ForwardRun

    with Session(engine) as session:
        active = session.scalar(select(func.count(ForwardRun.id)).where(ForwardRun.status == "active")) or 0
    if not active:
        warnings.append("no active forward run: nothing is being observed")
    if last_tick is None:
        warnings.append("no forward-test tick has run yet")
    elif now - _utc(last_tick.started_at) > timedelta(minutes=15):
        warnings.append(f"the last tick started {int((now - _utc(last_tick.started_at)).total_seconds() // 60)} min ago:"
                        " is the scheduler running?")
    if failing:
        warnings.append(f"the last {failing} tick(s) did not complete")
    stale = [f"{s['dataset']} {s['symbol']} {s['series']}" for s in series if s["status"] != "ok"]
    if stale:
        warnings.append(f"stale or missing series: {', '.join(stale)}")
    if liq_last is None or now - _utc(liq_last) > timedelta(hours=1):
        warnings.append("no liquidation events in the last hour: the liquidation stream is not running (it is a "
                        "separate WebSocket process; OKX offers no liquidation history)")
    context = _context_health(engine, now)
    warnings += context.pop("warnings")
    return {"mode": SIMULATED, "now": now, "active_runs": active,
            "last_tick": None if last_tick is None else {
                "id": last_tick.id, "status": last_tick.status, "started_at": last_tick.started_at,
                "finished_at": last_tick.finished_at, "error": last_tick.error},
            "consecutive_failed_ticks": failing,
            "ticks_24h": dict(Counter(t.status for t in ticks if now - _utc(t.started_at) <= timedelta(hours=24))),
            "last_collection": None if coll is None else {
                "id": coll.id, "status": coll.status, "finished_at": coll.finished_at,
                "failed_items": [{**pl, **pr} for pl, pr in zip(coll.plan, coll.progress, strict=True)
                                 if pr.get("status") == "failed"]},
            "series": series, "liquidations": {"last_event": liq_last, "events_24h": liq_24h},
            "context": context, "healthy": not warnings, "warnings": warnings}


def _observed_symbols(session: Session) -> list[str]:
    """The symbols of the active forward runs (Stage 14.1: any universe size); BTC / ETH when none is active."""
    from app.database.models import ForwardRun, StrategyVersion

    rows = session.scalars(select(StrategyVersion.config).join(ForwardRun, ForwardRun.strategy_version_id ==
                                                               StrategyVersion.id).where(ForwardRun.status == "active"))
    symbols = sorted({sym for cfg in rows for sym in cfg["symbols"]})
    return symbols or ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]


def _context_health(engine: Engine, now: datetime) -> dict[str, Any]:
    """Macro calendar coverage and news freshness at ``now`` (Stage 14.1): without them the event-risk blocks and the
    news component silently stop applying, so a lapse is a health warning."""
    from app.config import get_settings
    from app.database.models import NewsItem
    from app.macro.repository import MacroRepository
    from app.macro.views import risk_view

    settings = get_settings()
    warnings = []
    try:
        cov = risk_view(MacroRepository(engine), settings, as_of=now)["coverage"]
        macro = {"status": cov["status"], "horizon_end": cov.get("horizon_end")}
    except Exception as exc:  # noqa: BLE001 - reported, never fatal for health
        macro = {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:200]}
    if macro["status"] != "OK":
        warnings.append(f"macro calendar coverage {macro['status']}: event-risk blocks do not apply (refresh the "
                        "calendar: AFA_MACRO_ENABLED=true lets the tick do it)")
    with Session(engine) as session:
        newest = session.scalar(select(func.max(NewsItem.first_seen_at)).where(NewsItem.first_seen_at <= now))
    hours = settings.signal_news_coverage_hours
    news_ok = newest is not None and now - _utc(newest) <= timedelta(hours=hours)
    if not news_ok:
        warnings.append(f"no news item first seen in the last {hours} h: the news component is missing from signals "
                        "(AFA_NEWS_ENABLED=true lets the tick collect news)")
    return {"macro": macro, "news": {"newest_first_seen_at": newest, "status": "ok" if news_ok else "stale"},
            "warnings": warnings}


def _fresh(dataset: str, symbol: str, series: str, last_end: datetime | None, step: int,
           now: datetime) -> dict[str, Any]:
    lag = int((now - last_end).total_seconds()) if last_end else None
    ok = lag is not None and lag <= 2 * step + 600
    return {"dataset": dataset, "symbol": symbol, "series": series, "last_period_end": last_end,
            "lag_seconds": lag, "status": "ok" if ok else ("missing" if last_end is None else "stale")}


def ticks_view(engine: Engine, *, limit: int = 50) -> dict[str, Any]:
    from app.database.models import PaperTick

    if not 1 <= limit <= 500:
        raise ParamError("invalid_parameter", "limit must be 1..500")
    with Session(engine) as session:
        rows = list(session.scalars(select(PaperTick).order_by(PaperTick.started_at.desc(), PaperTick.id.desc())
                                    .limit(limit)))
    return {"mode": SIMULATED, "ticks": [{"id": t.id, "status": t.status, "started_at": t.started_at,
                                          "finished_at": t.finished_at, "collection_run_id": t.collection_run_id,
                                          "summary": t.summary, "error": t.error} for t in rows]}


def status_view(engine: Engine, *, now: datetime) -> dict[str, Any]:
    from app.database.models import ForwardRun

    with Session(engine) as session:
        active = [r.id for r in session.scalars(select(ForwardRun).where(ForwardRun.status == "active")
                                                .order_by(ForwardRun.id))]
    runs = []
    for rid in active:
        r = run_view(engine, rid)
        ev = evaluation_view(engine, rid, now=now)
        m = metrics_view(engine, rid)
        o = ev["observed"]
        runs.append({**r, "verdict": ev["verdict"], "verdict_basis": "LIVE trades only", "days": o["days"],
                     "live": o["live"], "catch_up": o["catch_up"],
                     "all_trades": {k: o["all_trades"][k] for k in ("closed_trades", "expectancy_r", "net_profit",
                                                                     "max_drawdown_percent")},
                     "open_positions": m["open_positions"], "unrealized_pnl": m["unrealized_pnl"]})
    h = health_view(engine, now=now)
    return {"mode": SIMULATED, "now": now, "active_runs": runs,
            "health": {"healthy": h["healthy"], "warnings": h["warnings"], "last_tick": h["last_tick"]},
            "safety": "analysis and paper trading only: no exchange order endpoint, no trading credentials, "
                      "no real money"}
