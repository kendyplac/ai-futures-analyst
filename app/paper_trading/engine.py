"""Forward paper testing (Stage 14): evaluate a FROZEN strategy version on newly arriving market data and keep a
SIMULATED portfolio. No order is ever placed: there is no order endpoint, no trading credential and no private API
anywhere in this module.

Decisions (``forward_decisions``, append-only, one per run x instrument x bar close):

* a decision at ``t`` is the close of a bar of the timeframe, strictly after the run's start. It is evaluated with
  the PRODUCTION readers and engines (``app.backtesting.replay.evaluate``) under the run's STORED parameters, with
  ``as_of = t``: closed candles, derivatives by availability time, news by first sighting, macro revisions by when
  seen - never a later value. Only FINAL candles are used;
* the decision bar itself must be stored: until ``decision_candle_wait_seconds`` after ``t`` the engine waits (the
  run's processing stops there, so decisions stay in time order); after that the decision is recorded as NO TRADE
  ``decision_candle_missing`` - missing data is never filled;
* a decision evaluated more than one bar after ``t`` (e.g. after an outage) is ``catch_up``: still point-in-time,
  but labelled, because live delays did not apply.

Simulated positions (``paper_positions`` + append-only ``paper_position_events``):

* a LONG / SHORT outcome creates a position: a market (taker) entry at the OPEN of the next bar, the assessment's
  stop and targets (scaled by the version's ``stop_scale``), partial exits at the targets, the stop never moved,
  a time exit after ``max_holding_bars``. Fills, costs and funding are the Stage 13 simulator's
  (``simulate_trade``), run on the stored final bars that exist at each moment;
* conservative by construction: a bar reaching the stop and a target counts as a stop for the remainder (finer bars
  are NOT used forward: they may arrive later and would change history); a gap through the stop fills at the open;
* a position is re-simulated from stored bars at every step; new fills are APPENDED as events. If a re-simulation
  disagrees with stored events (e.g. a missing bar was filled later), the position is marked ``conflict`` and frozen
  - history is never rewritten.

Portfolio: one simulated account per run, realized equity for sizing (``size_position`` of the risk engine), one
position per symbol, the maximum number of concurrent positions, an exposure cap, the aggregate risk cap and an
optional cooldown, exactly as configured in the frozen version.
"""

import hashlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any

from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.orm import Session

from app.paper_trading.strategies import (
    DEFINITIONS,
    STARTABLE,
    StrategyError,
    canonical,
    config_hash,
    materialize,
    verify_config,
)

log = logging.getLogger(__name__)
TF_SECONDS = {"5m": 300, "15m": 900, "1H": 3600, "4H": 14400}
CANDLE_TF = {"5m": "5m", "15m": "15m", "1H": "1h", "4H": "4h"}
OPEN_STATUSES = ("pending_entry", "open")
LOCK_STALE_AFTER = timedelta(minutes=30)
REASON_CATEGORIES = {
    "insufficient_score": ("score_below_threshold", "quality_below_minimum", "coverage_below_minimum",
                           "factors_disagree", "no_direction", "no_directional_input", "conflicting_factor",
                           "signal_quality_below_minimum", "signal_coverage_insufficient", "rsi_overextended"),
    "poor_reward_risk": ("insufficient_reward_risk", "stop_distance_too_small", "stop_distance_too_large",
                         "volatility_below_cost_floor", "cost_check_unavailable", "take_profit_invalid",
                         "stop_invalid", "stop_beyond_max_stop_percent", "no_valid_levels"),
    "high_volatility": ("excessive_volatility", "high_volatility"),
    "missing_or_stale_data": ("required_component_missing", "required_component_stale", "required_component_error",
                              "market_data_unavailable", "market_data_stale", "market_data_incomplete",
                              "entry_unavailable", "atr_unavailable", "decision_candle_missing", "signal_stale",
                              "macro_risk_unknown", "evaluation_error"),
    "funding_or_crowding": ("funding_crowded", "funding_cost_excessive", "long_short_crowded"),
    "conflicting_higher_timeframe": ("countertrend_blocked",),
    "event_risk": ("event_risk", "macro_event_risk", "macro_elevated", "ai_high_importance_news"),
    "risk_limits": ("max_concurrent_positions", "portfolio_exposure_limit", "insufficient_margin", "no_equity",
                    "position_size_unavailable", "aggregate_risk_capped", "aggregate_risk_exhausted",
                    "exposure_capped", "below_minimum_size", "position_rounds_to_zero", "leverage_above_maximum",
                    "size_unavailable"),
    "existing_position": ("existing_position",),
    "cooldown": ("cooldown",),
}


class PaperError(RuntimeError):
    pass


def category(reason: str) -> str:
    for cat, codes in REASON_CATEGORIES.items():
        if reason in codes or reason.startswith("filter:") and cat == "poor_reward_risk":
            return cat
    return "other"


def _sha(obj: Any) -> str:
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


def _utc(x: datetime) -> datetime:
    return x.astimezone(UTC) if x.tzinfo else x.replace(tzinfo=UTC)


def bar_closes(tf: str, after: datetime, until: datetime) -> list[datetime]:
    """Bar closes t (multiples of the bar length since the epoch, UTC) with after < t <= until."""
    step = TF_SECONDS[tf]
    first = (int(after.timestamp()) // step + 1) * step
    out, t = [], first
    last = int(until.timestamp())
    while t <= last:
        out.append(datetime.fromtimestamp(t, UTC))
        t += step
    return out


# ------------------------------------------------------------------ strategy versions and runs


def freeze(engine: Engine, settings: Any, version: str, *, now: datetime) -> dict[str, Any]:
    """Store a version's configuration once. Same configuration again = no-op; a different one is refused."""
    from app.database.models import StrategyVersion

    definition = DEFINITIONS.get(version)
    if definition is None:
        raise StrategyError(f"unknown strategy version {version!r}; defined: {sorted(DEFINITIONS)}")
    config = materialize(definition, settings)
    h = config_hash(config)
    with Session(engine) as session, session.begin():
        row = session.scalar(select(StrategyVersion).where(StrategyVersion.version == version))
        if row is not None:
            if row.config_hash != h:
                raise StrategyError(f"{version} is already stored with a DIFFERENT configuration (hash "
                                    f"{row.config_hash[:12]} != {h[:12]}): a changed strategy needs a new version name")
            return {"version": version, "created": False, "config_hash": h, "status": row.status}
        session.add(StrategyVersion(version=version, status=definition.status, designation=config["designation"],
                                    description=definition.description, config=config, config_hash=h,
                                    engine_version=config["engine_version"], created_at=now))
    return {"version": version, "created": True, "config_hash": h, "status": definition.status}


def start_run(engine: Engine, version: str, *, now: datetime) -> dict[str, Any]:
    from app.database.models import ForwardRun, StrategyVersion

    with Session(engine) as session:  # the admission gate reads stored data outside the write transaction
        stored = session.scalar(select(StrategyVersion).where(StrategyVersion.version == version))
        symbols = list(stored.config["symbols"]) if stored is not None else []
    admission = _admission(engine, version, symbols, now) if stored is not None else None
    with Session(engine) as session, session.begin():
        sv = session.scalar(select(StrategyVersion).where(StrategyVersion.version == version))
        if sv is None:
            raise StrategyError(f"{version} is not frozen: run `python -m app.paper_trading freeze {version}` first")
        if sv.status not in STARTABLE:
            raise StrategyError(f"{version} is {sv.status}: only {list(STARTABLE)} versions can be forward-tested")
        problems = verify_config(sv.config, sv.config_hash)
        if problems:
            raise StrategyError(f"{version} cannot start: {'; '.join(problems)}")
        active = session.scalar(select(ForwardRun).where(ForwardRun.version == version, ForwardRun.status == "active"))
        if active is not None:
            raise StrategyError(f"{version} already has an active forward run ({active.id}); stop it first")
        run = ForwardRun(strategy_version_id=sv.id, version=version, config_hash=sv.config_hash, status="active",
                         created_at=now, started_at=now)
        session.add(run)
        session.flush()
        return {"run_id": run.id, "version": version, "started_at": now, "config_hash": sv.config_hash,
                "admission": admission}


def _admission(engine: Engine, version: str, symbols: list[str], now: datetime) -> dict[str, str] | None:
    """Stage 14.1 gate: a version that requires admission starts only when no symbol is NOT_ADMISSIBLE."""
    definition = DEFINITIONS.get(version)
    if definition is None or not definition.requires_admission:
        return None
    from app.research.instruments import readiness

    coins = readiness(engine, symbols, now=now)
    bad = [c for c in coins if c["status"] == "NOT_ADMISSIBLE"]
    if bad:
        raise StrategyError(f"{version} cannot start: not admissible: " + "; ".join(
            f"{c['symbol']}: {c['failures'][0]}" for c in bad) + " (see `python -m app.research readiness`)")
    return {c["symbol"]: c["status"] for c in coins}


# ------------------------------------------------------------------ market data access


class MarketView:
    """Stored final bars and settled funding, read once per run step and cut to ``as_of`` on use."""

    def __init__(self, engine: Engine, symbols: list[str], timeframes: list[str], start: datetime, end: datetime):
        from app.backtesting.simulator import Bar, FundingSchedule
        from app.database.models import DerivativeFundingRate
        from app.market_data.repository import CandleRepository
        from app.market_data.timeframes import Timeframe

        repo = CandleRepository(engine)
        self.bars: dict[tuple[str, str], list[Any]] = {}
        self.ingested: dict[tuple[str, str, datetime], datetime | None] = {}
        for symbol in symbols:
            for tf in timeframes:
                t = Timeframe(CANDLE_TF[tf])
                rows = repo.get_candles("okx", symbol, t, limit=1_000_000, start=start - t.delta, end=end)
                bars = []
                for c in rows:
                    if c.is_final:
                        bars.append(Bar(_utc(c.open_time), _utc(c.open_time) + t.delta, c.open, c.high, c.low,
                                        c.close))
                        self.ingested[(symbol, tf, _utc(c.open_time))] = getattr(c, "ingested_at", None)
                self.bars[(symbol, tf)] = bars
        self.funding: dict[str, Any] = {}
        with Session(engine) as session:
            for symbol in symbols:
                rows = session.scalars(select(DerivativeFundingRate).where(
                    DerivativeFundingRate.exchange == "okx", DerivativeFundingRate.symbol == symbol,
                    DerivativeFundingRate.kind == "settled",
                    DerivativeFundingRate.funding_time >= start - timedelta(hours=8),
                    DerivativeFundingRate.funding_time <= end + timedelta(hours=8))
                    .order_by(DerivativeFundingRate.funding_time)).all()
                events = {_utc(r.funding_time): (r.realized_rate if r.realized_rate is not None else r.rate)
                          for r in rows}
                self.funding[symbol] = FundingSchedule(sorted(events.items()))

    def has_bar(self, symbol: str, tf: str, open_time: datetime) -> bool:
        return (symbol, tf, open_time) in self.ingested


def frontier(bars: list[Any], start: datetime, as_of: datetime, gap_wait: timedelta) -> tuple[list[Any], int]:
    """Bars from ``start`` that ended by ``as_of`` and are contiguous; a gap younger than ``gap_wait`` stops the
    list (the missing bar may still arrive), an older one is crossed and counted."""
    out, gaps = [], 0
    for b in bars:
        if b.open_time < start:
            continue
        if b.end > as_of:
            break
        if out and b.open_time != out[-1].end:
            if as_of - out[-1].end < gap_wait:
                break
            gaps += 1
        out.append(b)
    return out, gaps


# ------------------------------------------------------------------ one simulated position


def position_as_of(plan: dict[str, Any], market: MarketView, *, as_of: datetime, scenario: Any,
                   max_holding_bars: int, entry_wait: timedelta, gap_wait: timedelta) -> dict[str, Any]:
    """The simulated state of one position at ``as_of``, from the stored bars that existed by then."""
    from app.backtesting.simulator import simulate_trade

    t = datetime.fromisoformat(plan["decision_time"])
    bars, gaps = frontier(market.bars.get((plan["symbol"], plan["timeframe"])) or [], t, as_of, gap_wait)
    side = 1 if plan["side"] == "LONG" else -1
    sim = simulate_trade(bars=bars, decision_time=t, side=side, stop=Decimal(plan["stop"]),
                         targets=[Decimal(x) for x in plan["targets"]], fractions=tuple(plan["fractions"]),
                         quantity=Decimal(plan["quantity"]), lot=Decimal(plan["lot"]), scenario=scenario,
                         max_holding_bars=max_holding_bars, end_time=as_of,
                         funding=market.funding.get(plan["symbol"]), sub_bars=None)
    if sim["status"] != "filled":
        reason = sim["skip_reason"]
        if reason in ("entry_bar_missing", "no_bar_before_end"):
            if as_of >= t + timedelta(seconds=TF_SECONDS[plan["timeframe"]]) + entry_wait:
                return {"status": "cancelled", "reason": "entry_bar_missing", "realized": Decimal(0)}
            return {"status": "pending_entry", "realized": Decimal(0)}
        return {"status": "cancelled", "reason": reason, "realized": Decimal(0)}
    legs = sim["legs"]
    open_leg = next((lg for lg in legs if lg["reason"] == "end_of_period"), None)
    closed_legs = [lg for lg in legs if lg["reason"] != "end_of_period"]
    realized = -sim["entry_fee"] + sum((lg["pnl_net"] for lg in closed_legs), Decimal(0))
    risk_unit = sim["risk_per_unit"]
    window = [b for b in bars if b.open_time >= sim["entry_time"] and b.end <= sim["exit_time"]]
    lo, hi = min(b.low for b in window), max(b.high for b in window)
    ref = sim["entry_ref"]
    adverse = max(Decimal(0), (ref - lo) if side > 0 else (hi - ref))
    favorable = max(Decimal(0), (hi - ref) if side > 0 else (ref - lo))
    out = {"sim": sim, "closed_legs": closed_legs, "entry_time": sim["entry_time"], "entry_ref": ref,
           "entry_fill": sim["entry_fill"], "entry_fee": sim["entry_fee"], "risk_per_unit": risk_unit,
           "mae_r": adverse / risk_unit, "mfe_r": favorable / risk_unit, "mae_price": adverse,
           "mfe_price": favorable, "data_gaps": gaps + sim["flags"]["data_gaps"], "last_bar_end": bars[-1].end}
    if open_leg is None:
        return {**out, "status": "closed", "realized": realized + sim["funding"], "open_qty": Decimal(0),
                "unrealized": Decimal(0)}
    return {**out, "status": "open", "realized": realized, "open_qty": open_leg["quantity"],
            "unrealized": open_leg["pnl_net"] + sim["funding"], "mark": open_leg["ref_price"]}


def events_of(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The append-only event list implied by a simulated state."""
    from app.backtesting.service import clean

    if state["status"] == "cancelled":
        return [{"kind": "cancelled", "time": None, "data": {"reason": state["reason"]}}]
    if state["status"] == "pending_entry":
        return []
    sim = state["sim"]
    ev = [{"kind": "entry", "time": sim["entry_time"], "data": {"ref_price": sim["entry_ref"],
                                                                "fill_price": sim["entry_fill"],
                                                                "quantity": sim["quantity"],
                                                                "fee": sim["entry_fee"]}}]
    for lg in state["closed_legs"]:
        ev.append({"kind": lg["reason"], "time": lg["time"], "data": {
            k: lg[k] for k in ("quantity", "ref_price", "fill_price", "fee", "pnl_gross", "pnl_net")}})
    if state["status"] == "closed":
        ev.append({"kind": "funding", "time": sim["exit_time"], "data": {
            "amount": sim["funding"], "events": sim["funding_events"], "assumed": sim["funding_assumed"]}})
    return [{**e, "data": clean(e["data"])} for e in ev]


# ------------------------------------------------------------------ run step


def _params(config: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    from app.risk.engine import RiskParams
    from app.signals.rules import REGISTRY

    sig = {tf: REGISTRY[config["signal"]["rules"][tf]][1].from_dict(p) for tf, p in config["signal"]["params"].items()}
    return sig, RiskParams.from_dict(config["risk"]["params"])


def _scenarios(config: dict[str, Any]) -> dict[str, Any]:
    from app.backtesting.config import CostScenario

    return {k: CostScenario(**v) for k, v in config["costs"]["scenarios"].items()}


def _cost_estimates(entry: Decimal, stop: Decimal, scenarios: dict[str, Any], funding_8h: Any, side: int,
                    holding_hours: float) -> dict[str, Any]:
    dist = abs(entry - stop)
    out: dict[str, Any] = {}
    for name, sc in scenarios.items():
        entry_bps = sc.taker_fee_bps + sc.spread_bps / 2 + sc.slippage_bps
        stop_bps = sc.taker_fee_bps + sc.spread_bps / 2 + sc.stop_slippage_bps
        out[name] = {"entry_bps": entry_bps, "stop_exit_bps": stop_bps,
                     "fees_bps_round_trip": 2 * sc.taker_fee_bps,
                     "slippage_and_spread_bps_round_trip": sc.spread_bps + sc.slippage_bps + sc.stop_slippage_bps,
                     "round_trip_cost_r": float(entry * Decimal(str(entry_bps + stop_bps)) / Decimal(10000) / dist)
                     if dist else None}
    rate = None
    try:
        rate = Decimal(str(funding_8h)) if funding_8h is not None else None
    except Exception:  # noqa: BLE001 - an unreadable rate is reported as unknown
        rate = None
    out["funding"] = {"rate_8h_at_decision": funding_8h, "max_holding_hours": holding_hours,
                      "estimated_cost_r_if_held_to_time_exit": float(
                          side * rate * Decimal(str(holding_hours / 8)) * entry / dist) if rate is not None and dist
                      else None,
                      "note": "positive = paid by the position at the decision's rate (an estimate, not a forecast)"}
    return out


def _signal_reasons(ev: dict[str, Any]) -> list[str]:
    reasons = [x["rule"] for x in ev["result"].get("no_trade_reasons") or []]
    return reasons or ([] if ev["result"]["decision"] != "NO_TRADE" else ["no_direction"])


def _freshness(ev: dict[str, Any], market: MarketView, symbol: str, tf: str, t: datetime,
               now: datetime) -> dict[str, Any]:
    inputs = ev["inputs"]
    tech = inputs.get("technical") or {}
    primary = tech.get("primary") or {}
    ingested = market.ingested.get((symbol, tf, t - timedelta(seconds=TF_SECONDS[tf])))
    der = inputs.get("derivatives") or {}
    return {"decision_candle": {"open_time": t - timedelta(seconds=TF_SECONDS[tf]), "close_time": t,
                                "ingested_at": ingested,
                                "ingestion_delay_seconds": int((ingested - t).total_seconds()) if ingested else None},
            "technical_freshness": primary.get("freshness"),
            "components": {k: v.get("status") for k, v in (ev["result"].get("components") or {}).items()},
            "derivatives_data_quality": der.get("data_quality"),
            "funding_age_seconds": (der.get("funding") or {}).get("age_seconds"),
            "evaluated_at": now, "evaluation_delay_seconds": int((now - t).total_seconds())}


class Book:
    """The run's positions as known at a decision time (re-simulated, never read from the cached state)."""

    def __init__(self, positions: list[Any], market: MarketView, config: dict[str, Any], scenario: Any):
        self.positions = positions
        self.market = market
        self.config = config
        self.scenario = scenario
        d = config["data"]
        self.entry_wait = timedelta(seconds=d["decision_candle_wait_seconds"])
        self.gap_wait = timedelta(seconds=d["gap_wait_seconds"])
        self.closed_exits: dict[str, datetime] = {}  # last exit per symbol of positions final before this step

    def state(self, pos: Any, as_of: datetime) -> dict[str, Any]:
        plan = pos["plan"] if isinstance(pos, dict) else pos.plan
        return position_as_of(plan, self.market, as_of=as_of, scenario=self.scenario,
                              max_holding_bars=self.config["exits"]["max_holding_bars"][plan["timeframe"]],
                              entry_wait=self.entry_wait, gap_wait=self.gap_wait)

    def snapshot(self, as_of: datetime, initial: Decimal, closed_cash: Decimal) -> dict[str, Any]:
        cash, opened, exits = initial + closed_cash, [], dict(self.closed_exits)
        for pos in self.positions:
            plan = pos["plan"] if isinstance(pos, dict) else pos.plan
            if datetime.fromisoformat(plan["decision_time"]) > as_of:
                continue
            st = self.state(pos, as_of)
            cash += st["realized"]
            if st["status"] in OPEN_STATUSES:
                opened.append((plan, st))
            elif st["status"] == "closed":
                prev = exits.get(plan["symbol"])
                exit_time = st["sim"]["exit_time"]
                exits[plan["symbol"]] = max(prev, exit_time) if prev else exit_time
        return {"cash": cash, "open": opened, "last_exit": exits}


def _load(engine: Engine, run_id: int) -> tuple[Any, Any]:
    from app.database.models import ForwardRun, StrategyVersion

    with Session(engine) as session:
        run = session.get(ForwardRun, run_id)
        sv = session.get(StrategyVersion, run.strategy_version_id) if run else None
        return run, sv


def _invalidate(engine: Engine, run_id: int, reason: str, now: datetime) -> None:
    from app.database.models import ForwardRun

    with Session(engine) as session, session.begin():
        session.execute(update(ForwardRun).where(ForwardRun.id == run_id, ForwardRun.status == "active")
                        .values(status="invalidated", stopped_at=now, stop_reason=reason))


def advance_run(engine: Engine, settings: Any, run_id: int, *, now: datetime,
                evaluator: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Record every due decision of one active run, in time order, then bring its positions and account to
    ``now``. Safe to repeat: recorded decisions are never evaluated again."""
    from app.backtesting.replay import decision_record
    from app.backtesting.replay import evaluate as production_evaluate
    from app.database.models import ForwardDecision, PaperPosition

    evaluator = evaluator or production_evaluate
    run, sv = _load(engine, run_id)
    if run is None or run.status != "active":
        raise PaperError(f"forward run {run_id} is not active")
    config = sv.config
    problems = verify_config(config, sv.config_hash) + ([] if run.config_hash == sv.config_hash else
                                                        ["run hash differs from the version hash"])
    if problems:
        _invalidate(engine, run_id, "integrity: " + "; ".join(problems), now)
        raise PaperError(f"forward run {run_id} invalidated: {'; '.join(problems)}")
    signal_params, risk_params = _params(config)
    scenarios = _scenarios(config)
    base = scenarios[config["costs"]["primary_scenario"]]
    started = _utc(run.started_at)
    symbols, tfs = config["symbols"], config["timeframes"]
    with Session(engine) as session:
        last = {(s, tf): _utc(t) for s, tf, t in session.execute(
            select(ForwardDecision.symbol, ForwardDecision.timeframe, func.max(ForwardDecision.decision_time))
            .where(ForwardDecision.run_id == run_id).group_by(ForwardDecision.symbol, ForwardDecision.timeframe))}
        positions = [{"id": p.id, "plan": p.plan, "status": p.status, "closed_at": p.closed_at,
                      "state": p.state} for p in session.scalars(
            select(PaperPosition).where(PaperPosition.run_id == run_id).order_by(PaperPosition.id))]
    plan = sorted((t, s, tf) for s in symbols for tf in tfs
                  for t in bar_closes(tf, max(last.get((s, tf), started), started), now))
    plan = plan[:config["data"]["max_decisions_per_tick"]]
    first_t = plan[0][0] if plan else now
    # positions whose state may differ at the pending decision times (re-simulated as of each of them); positions
    # final before them contribute their stored result; a position in conflict is frozen at its stored state
    live = [p for p in positions if p["status"] in OPEN_STATUSES or (
        p["status"] in ("closed", "cancelled") and p["closed_at"] is not None and _utc(p["closed_at"]) > first_t)]
    final = [p for p in positions if p not in live]
    closed_cash = sum((Decimal(str((p["state"] or {}).get("realized") or 0)) for p in final), Decimal(0))
    horizon = min([datetime.fromisoformat(p["plan"]["decision_time"]) for p in live] + [first_t, now])
    market = MarketView(engine, symbols, tfs, horizon - timedelta(days=3), now)
    book = Book(live, market, config, base)
    for p in final:
        exit_time = (p["state"] or {}).get("exit_time")
        if exit_time:
            sym = p["plan"]["symbol"]
            t_exit = datetime.fromisoformat(exit_time)
            book.closed_exits[sym] = max(book.closed_exits.get(sym, t_exit), t_exit)
    initial = Decimal(config["portfolio"]["initial_capital"])
    wait = timedelta(seconds=config["data"]["decision_candle_wait_seconds"])
    summary: dict[str, Any] = {"run_id": run_id, "decisions": 0, "trades_opened": 0, "deferred": None,
                               "errors": []}
    for t, symbol, tf in plan:
        bar_open = t - timedelta(seconds=TF_SECONDS[tf])
        have_bar = market.has_bar(symbol, tf, bar_open)
        if not have_bar and now < t + wait:
            summary["deferred"] = {"decision_time": t, "symbol": symbol, "timeframe": tf,
                                   "reason": "waiting for the decision candle"}
            break  # strict time order: later decisions wait too
        delay = int((now - t).total_seconds())
        mode = "live" if delay <= TF_SECONDS[tf] else "catch_up"
        base_row = {"run_id": run_id, "symbol": symbol, "timeframe": tf, "decision_time": t, "created_at": now,
                    "strategy_version": run.version, "config_hash": run.config_hash, "mode": mode,
                    "evaluation_delay_seconds": delay}
        if not have_bar:
            row = {**base_row, "signal_decision": None, "score": None, "outcome": "NO_TRADE",
                   "reasons": ["decision_candle_missing"], "snapshot_hash": None,
                   "record": {"note": "the decision bar was not stored within the data wait; never filled",
                              "freshness": {"decision_candle": {"open_time": bar_open, "close_time": t,
                                                                "ingested_at": None}}}}
            _store_decision(engine, row, None)
            summary["decisions"] += 1
            continue
        try:
            ev = evaluator(engine, settings, symbol=symbol, timeframe=tf, at=t, signal_params=signal_params[tf],
                           risk_params=risk_params, ai_mode="disabled",
                           tick_size=config["instruments"][symbol].get("tick_size"))
        except Exception as exc:  # noqa: BLE001 - one failing evaluation is recorded, never fatal for the run
            row = {**base_row, "signal_decision": None, "score": None, "outcome": "NO_TRADE",
                   "reasons": ["evaluation_error"], "snapshot_hash": None,
                   "record": {"error": f"{type(exc).__name__}: {exc}"[:500]}}
            _store_decision(engine, row, None)
            summary["decisions"] += 1
            summary["errors"].append(row["record"]["error"])
            continue
        record = decision_record(ev, symbol=symbol, timeframe=tf, at=t)
        outcome, reasons, position = _decide(ev, record, config, book, t, initial, closed_cash, symbol, tf,
                                             risk_params, scenarios)
        rec = {**record, "component_details": {k: {"status": v.get("status"), "score": v.get("score"),
                                                    "weight": v.get("weight"), "reason": v.get("reason"),
                                                    "evidence": v.get("evidence")}
                                                for k, v in (ev["result"].get("components") or {}).items()},
               "timeframe_alignment": ev["result"].get("timeframe_alignment"),
               "freshness": _freshness(ev, market, symbol, tf, t, now),
               "costs": position["plan"]["cost_estimates"] if position else None,
               "portfolio": position["plan"]["sizing"] if position else None}
        row = {**base_row, "signal_decision": record["signal"]["decision"], "score": record["signal"]["score"],
               "outcome": outcome, "reasons": reasons, "record": rec,
               "snapshot_hash": _sha({"signal_inputs": ev["inputs"], "risk_inputs": ev["risk_inputs"]})}
        pos_id = _store_decision(engine, row, position)
        summary["decisions"] += 1
        if position is not None:
            position["id"] = pos_id
            book.positions.append(position)
            summary["trades_opened"] += 1
    summary.update(_update_positions(engine, book, now))
    summary["equity"] = _equity_point(engine, run_id, book, now, initial, closed_cash)
    from app.database.models import ForwardRun

    with Session(engine) as session, session.begin():
        session.execute(update(ForwardRun).where(ForwardRun.id == run_id).values(last_tick_at=now))
    return summary


def _decide(ev: dict[str, Any], record: dict[str, Any], config: dict[str, Any], book: Book, t: datetime,
            initial: Decimal, closed_cash: Decimal, symbol: str, tf: str, risk_params: Any,
            scenarios: dict[str, Any]) -> tuple[str, list[str], dict[str, Any] | None]:
    from app.backtesting.simulator import QUANTUM
    from app.risk.engine import PRECISION, size_position

    if record["signal"]["decision"] == "NO_TRADE":
        return "NO_TRADE", _signal_reasons(ev), None
    if record["risk"]["decision"] not in ("APPROVED", "REDUCED"):
        return "NO_TRADE", record["risk"]["block_reasons"] or ["risk_" + record["risk"]["decision"].lower()], None
    lv = record["levels"]
    if lv is None:
        return "NO_TRADE", ["no_valid_levels"], None
    side = 1 if lv["side"] == "LONG" else -1
    entry, stop = Decimal(record["risk"]["entry_reference"]), Decimal(record["risk"]["stop"])
    targets = [Decimal(x) for x in record["risk"]["targets"]]
    scale = Decimal(str(config["overlays"]["stop_scale"]))
    if scale != 1:
        dist = abs(entry - stop)
        new = dist * scale
        if new / entry * 100 > Decimal(str(risk_params.max_stop_percent[tf])):
            return "NO_TRADE", ["stop_beyond_max_stop_percent"], None
        targets = [entry + side * abs(x - entry) / dist * new for x in targets]
        stop = entry - side * new
    snap = book.snapshot(t, initial, closed_cash)
    if any(p["symbol"] == symbol for p, _ in snap["open"]):
        return "NO_TRADE", ["existing_position"], None
    cooldown = config["portfolio"]["cooldown_bars"]
    last_exit = snap["last_exit"].get(symbol)
    if cooldown and last_exit and t < last_exit + timedelta(seconds=TF_SECONDS[tf] * cooldown):
        return "NO_TRADE", ["cooldown"], None
    pf = config["portfolio"]
    if len(snap["open"]) >= pf["max_concurrent_positions"]:
        return "NO_TRADE", ["max_concurrent_positions"], None
    cash = snap["cash"]
    if cash <= 0:
        return "NO_TRADE", ["no_equity"], None
    open_risk = sum((Decimal(st.get("open_qty") or p["quantity"]) * Decimal(p["loss_per_unit"])
                     for p, st in snap["open"]), Decimal(0))
    spec = config["instruments"][symbol]
    fee = Decimal(str(record["risk"]["fee_per_unit"]))
    account = {"equity": format(cash, "f"), "risk_percent": pf["risk_percent"], "leverage": pf["leverage"],
               "open_risk_percent": format(open_risk / cash * 100, "f")}
    with localcontext() as ctx:
        ctx.prec = PRECISION
        sizing = size_position(entry=entry, stop_distance=abs(entry - stop), fee=fee, account=account,
                               instrument=dict(spec), params=risk_params, suitability=record["risk"]["suitability"])
    if sizing["status"] not in ("ok", "reduced"):
        return "NO_TRADE", [(sizing["reasons"] or [{"code": "size_unavailable"}])[0]["code"]], None
    qty = sizing["quantity_base"]
    notional = qty * entry
    exposure = sum((Decimal(st.get("open_qty") or p["quantity"]) * Decimal(p["entry_reference"])
                    for p, st in snap["open"]), Decimal(0)) + notional
    if exposure > cash * Decimal(pf["max_portfolio_exposure_percent"]) / 100:
        return "NO_TRADE", ["portfolio_exposure_limit"], None
    if pf["leverage"] is not None:
        lev = Decimal(pf["leverage"])
        if (exposure - notional) / lev + notional / lev > cash:
            return "NO_TRADE", ["insufficient_margin"], None
    hours = config["exits"]["max_holding_bars"][tf] * TF_SECONDS[tf] / 3600
    from app.backtesting.service import clean

    plan = clean({
        "symbol": symbol, "timeframe": tf, "side": lv["side"], "decision_time": t.isoformat(),
        "entry_reference": entry, "stop": stop, "targets": targets,
        "fractions": config["exits"]["take_profit_fractions"], "quantity": qty,
        "lot": Decimal(spec["contract_value"]) * Decimal(spec["lot_size"]) if spec else QUANTUM,
        "loss_per_unit": sizing["loss_per_unit"], "notional": notional,
        "sizing": {"status": sizing["status"], "risk_percent_applied": sizing["risk_percent_applied"],
                   "adjustments": [a["code"] for a in sizing["adjustments"]], "equity_at_decision": cash,
                   "open_risk_at_decision": open_risk, "contracts": sizing.get("contracts"),
                   "planned_risk": sizing["actual_risk_amount"], "exposure_after": exposure},
        "cost_estimates": _cost_estimates(entry, stop, scenarios, record["risk"]["funding_rate_8h"], side, hours),
        "score": record["signal"]["score"], "regime": record["signal"]["regime"],
        "higher_regime": record["signal"]["higher_regime"], "risk_decision": record["risk"]["decision"],
        "volatility_state": record["risk"]["volatility_state"], "stop_scale": config["overlays"]["stop_scale"]})
    return lv["side"], [], {"plan": plan, "status": "pending_entry", "closed_at": None, "state": {"realized": "0"}}


def _store_decision(engine: Engine, row: dict[str, Any], position: dict[str, Any] | None) -> int | None:
    from app.backtesting.service import clean
    from app.database.models import ForwardDecision, PaperPosition

    with Session(engine) as session, session.begin():
        d = ForwardDecision(**{**row, "record": clean(row["record"])})
        session.add(d)
        session.flush()
        if position is None:
            return None
        p = PaperPosition(run_id=row["run_id"], decision_id=d.id, symbol=row["symbol"], timeframe=row["timeframe"],
                          side=position["plan"]["side"], decision_time=row["decision_time"], plan=position["plan"],
                          status="pending_entry", state={"realized": "0", "status": "pending_entry"},
                          created_at=row["created_at"], updated_at=row["created_at"])
        session.add(p)
        session.flush()
        return p.id


def _stress(book: Book, pos: dict[str, Any], as_of: datetime) -> dict[str, Any] | None:
    scen = _scenarios(book.config).get("stress")
    if scen is None:
        return None
    plan = pos["plan"]
    st = position_as_of(plan, book.market, as_of=as_of, scenario=scen,
                        max_holding_bars=book.config["exits"]["max_holding_bars"][plan["timeframe"]],
                        entry_wait=book.entry_wait, gap_wait=book.gap_wait)
    if st["status"] != "closed":
        return None
    return {"net_pnl": st["sim"]["net_pnl"], "r_net": st["sim"]["r_net"]}


def _summary_state(st: dict[str, Any], stress: dict[str, Any] | None) -> dict[str, Any]:
    from app.backtesting.service import clean

    if st["status"] in ("pending_entry", "cancelled"):
        return clean({"status": st["status"], "reason": st.get("reason"), "realized": st["realized"]})
    sim = st["sim"]
    out = {"status": st["status"], "entry_time": sim["entry_time"], "entry_ref": sim["entry_ref"],
           "entry_fill": sim["entry_fill"], "quantity": sim["quantity"], "realized": st["realized"],
           "unrealized": st["unrealized"], "open_quantity": st["open_qty"], "mae_r": st["mae_r"],
           "mfe_r": st["mfe_r"], "mae_price": st["mae_price"], "mfe_price": st["mfe_price"],
           "data_gaps": st["data_gaps"], "last_bar_end": st["last_bar_end"], "fees": sim["fees"],
           "spread_cost": sim["spread_cost"], "slippage_cost": sim["slippage_cost"], "funding": sim["funding"],
           "funding_assumed": sim["funding_assumed"], "risk_per_unit": sim["risk_per_unit"],
           "flags": sim["flags"]}
    if st["status"] == "closed":
        out.update({"exit_time": sim["exit_time"], "exit_reason": sim["exit_reason"], "gross_pnl": sim["gross_pnl"],
                    "net_pnl": sim["net_pnl"], "r_net": sim["r_net"], "r_gross": sim["r_gross"],
                    "holding_seconds": sim["holding_seconds"], "holding_bars": sim["holding_bars"],
                    "stress": stress})
    else:
        out.update({"mark": st.get("mark"), "unrealized_r": (st["unrealized"] + st["realized"]) / (
            sim["quantity"] * sim["risk_per_unit"])})
    return clean(out)


def _update_positions(engine: Engine, book: Book, now: datetime) -> dict[str, Any]:
    """Bring every live position to ``now``: append new events, refresh the state summary."""
    from app.database.models import PaperPosition, PaperPositionEvent

    counts = {"positions_closed": 0, "positions_cancelled": 0, "conflicts": 0, "events_appended": 0}
    for pos in book.positions:
        if pos.get("status") in ("closed", "cancelled", "conflict") and pos.get("closed_at") is not None:
            continue
        st = book.state(pos, now)
        new_events = events_of(st)
        with Session(engine) as session, session.begin():
            row = session.get(PaperPosition, pos["id"])
            if row.status in ("closed", "cancelled", "conflict"):
                continue
            stored = list(session.scalars(select(PaperPositionEvent).where(
                PaperPositionEvent.position_id == row.id).order_by(PaperPositionEvent.seq)))
            prefix = [{"kind": e.kind, "time": _utc(e.event_time) if e.kind != "cancelled" else None,
                       "data": e.data} for e in stored]
            if [canonical(x) for x in prefix] != [canonical(x) for x in new_events[:len(prefix)]]:
                row.status = "conflict"
                row.state = {**(row.state or {}), "conflict": "a re-simulation disagrees with stored events "
                             "(data changed after they were recorded); the position is frozen, never rewritten",
                             "detected_at": now.isoformat()}
                row.updated_at = now
                row.closed_at = now
                counts["conflicts"] += 1
                continue
            for seq, e in enumerate(new_events[len(prefix):], start=len(prefix) + 1):
                session.add(PaperPositionEvent(position_id=row.id, seq=seq, kind=e["kind"],
                                               event_time=e["time"] or now, data=e["data"], recorded_at=now))
                counts["events_appended"] += 1
            stress = _stress(book, pos, now) if st["status"] == "closed" else None
            row.state = _summary_state(st, stress)
            row.status = st["status"]
            row.updated_at = now
            if st["status"] in ("closed", "cancelled"):
                row.closed_at = st["sim"]["exit_time"] if st["status"] == "closed" else now
                counts["positions_closed" if st["status"] == "closed" else "positions_cancelled"] += 1
            pos.update({"status": row.status, "closed_at": row.closed_at, "state": row.state})
    return counts


def _equity_point(engine: Engine, run_id: int, book: Book, now: datetime, initial: Decimal,
                  closed_cash: Decimal) -> dict[str, Any]:
    from app.backtesting.service import clean
    from app.database.models import PaperEquityPoint

    snap = book.snapshot(now, initial, closed_cash)
    unrealized = sum((st.get("unrealized") or Decimal(0) for _, st in snap["open"]), Decimal(0))
    open_risk = sum((Decimal(st.get("open_qty") or p["quantity"]) * Decimal(p["loss_per_unit"])
                     for p, st in snap["open"]), Decimal(0))
    exposure = sum((Decimal(st.get("open_qty") or p["quantity"]) * Decimal(p["entry_reference"])
                    for p, st in snap["open"]), Decimal(0))
    values = clean({"equity": snap["cash"], "mtm_equity": snap["cash"] + unrealized, "unrealized": unrealized,
                    "open_positions": len(snap["open"]), "open_risk": open_risk, "exposure": exposure,
                    "initial_capital": initial})
    with Session(engine) as session, session.begin():
        exists = session.scalar(select(PaperEquityPoint.id).where(PaperEquityPoint.run_id == run_id,
                                                                  PaperEquityPoint.time == now))
        if exists is None:
            session.add(PaperEquityPoint(run_id=run_id, time=now, values=values))
    return values


# ------------------------------------------------------------------ stop


def stop_run(engine: Engine, run_id: int, *, now: datetime, reason: str) -> dict[str, Any]:
    """End an evaluation period: open positions are closed at the last stored close (a simulated market exit with
    the primary scenario's costs, event ``run_stopped``); the run becomes final."""
    from app.backtesting.service import clean
    from app.database.models import ForwardRun, PaperPosition, PaperPositionEvent

    run, sv = _load(engine, run_id)
    if run is None or run.status != "active":
        raise PaperError(f"forward run {run_id} is not active")
    if not reason.strip():
        raise PaperError("give a reason for stopping the run")
    closed = 0
    with Session(engine) as session:
        positions = [{"id": p.id, "plan": p.plan, "status": p.status, "closed_at": p.closed_at, "state": p.state}
                     for p in session.scalars(select(PaperPosition).where(
                         PaperPosition.run_id == run_id, PaperPosition.status.in_(OPEN_STATUSES)))]
    if positions:
        start = min(datetime.fromisoformat(p["plan"]["decision_time"]) for p in positions)
        market = MarketView(engine, sv.config["symbols"], sv.config["timeframes"], start - timedelta(days=1), now)
        book = Book(positions, market, sv.config, _scenarios(sv.config)[sv.config["costs"]["primary_scenario"]])
        _update_positions(engine, book, now)
        for pos in positions:
            if pos["status"] not in OPEN_STATUSES:
                continue
            st = book.state(pos, now)
            with Session(engine) as session, session.begin():
                row = session.get(PaperPosition, pos["id"])
                n = session.scalar(select(func.count(PaperPositionEvent.id)).where(
                    PaperPositionEvent.position_id == row.id)) or 0
                if st["status"] == "open":
                    leg = next(lg for lg in st["sim"]["legs"] if lg["reason"] == "end_of_period")
                    session.add(PaperPositionEvent(position_id=row.id, seq=n + 1, kind="run_stopped",
                                                   event_time=leg["time"], recorded_at=now, data=clean({
                                                       k: leg[k] for k in ("quantity", "ref_price", "fill_price",
                                                                           "fee", "pnl_gross", "pnl_net")})))
                    session.add(PaperPositionEvent(position_id=row.id, seq=n + 2, kind="funding",
                                                   event_time=leg["time"], recorded_at=now, data=clean({
                                                       "amount": st["sim"]["funding"],
                                                       "events": st["sim"]["funding_events"],
                                                       "assumed": st["sim"]["funding_assumed"]})))
                    summary = _summary_state({**st, "status": "closed", "realized": st["realized"] +
                                              st["unrealized"]}, None)
                    summary.update({"exit_reason": "run_stopped", "exit_time": clean(leg["time"])})
                    row.state, row.status, row.closed_at = summary, "closed", leg["time"]
                else:
                    row.state = {**(row.state or {}), "status": "cancelled", "reason": "run_stopped_before_entry"}
                    row.status, row.closed_at = "cancelled", now
                row.updated_at = now
                closed += 1
    with Session(engine) as session, session.begin():
        session.execute(update(ForwardRun).where(ForwardRun.id == run_id, ForwardRun.status == "active")
                        .values(status="stopped", stopped_at=now, stop_reason=reason.strip()[:500]))
    return {"run_id": run_id, "status": "stopped", "positions_closed": closed, "reason": reason.strip()}


# ------------------------------------------------------------------ tick (collection + every active run)

TICK_COLLECTION = {"candles": {"5m": 1, "15m": 2, "1h": 3, "4h": 5, "1d": 10},
                   "open_interest": {"5m": 1, "15m": 1, "1H": 2, "4H": 3},
                   "funding_days": 3, "long_short": {"5m": 1, "1H": 2}}
# Stage 14.1: after an outage the tick reaches back to the newest STORED row of each series (+1 day), up to this many
# days per item; a longer outage needs `python -m app.research collect` before the next tick (its missing decisions
# would otherwise be recorded as decision_candle_missing - never filled).
TICK_MAX_BACKFILL_DAYS = 7
TICK_LIMITS = {"max_items": 400, "max_estimated_requests": 6000}
TICK_LOCK_KEY = 0x7A5E_0014  # PostgreSQL advisory transaction lock that serializes tick starts
CONTEXT_REFRESH = {"macro": timedelta(hours=12), "news": timedelta(hours=1)}


def tick_plan(engine: Engine, symbols: list[str], now: datetime) -> tuple[list[Any], dict[str, int]]:
    """The tick's collection plan: the fixed recent window of every series, widened after an outage to the newest
    stored row (+1 day), capped at ``TICK_MAX_BACKFILL_DAYS`` per item. Scales with the number of symbols."""
    from app.research import collect as col

    items, _ = col.build_plan(symbols=symbols, candles=TICK_COLLECTION["candles"],
                              open_interest=TICK_COLLECTION["open_interest"],
                              funding_days=TICK_COLLECTION["funding_days"],
                              long_short=TICK_COLLECTION["long_short"], limits=TICK_LIMITS)
    widened = []
    for it in items:
        probe = col.Item(it.dataset, it.symbol, it.series, TICK_MAX_BACKFILL_DAYS)
        last = col.stored_state(engine, probe, now)["last"]
        if last is None:
            days = TICK_MAX_BACKFILL_DAYS
        else:
            gap_days = (now - _utc(last)).total_seconds() / 86400
            days = min(TICK_MAX_BACKFILL_DAYS, max(it.days, int(gap_days) + 1))
        widened.append(col.Item(it.dataset, it.symbol, it.series, days))
    return widened, {**col.DEFAULT_LIMITS, **TICK_LIMITS}


def _acquire(engine: Engine, now: datetime) -> int:
    from app.database.models import PaperTick

    with Session(engine) as session, session.begin():
        # check-then-insert must be atomic across processes: PostgreSQL - an advisory transaction lock; SQLite - take
        # the database write lock first (a no-op UPDATE), so a concurrent tick waits instead of reading "no tick"
        if engine.dialect.name == "postgresql":
            session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": TICK_LOCK_KEY})
        else:
            session.execute(update(PaperTick).where(PaperTick.id == -1).values(status="running"))
        running = list(session.scalars(select(PaperTick).where(PaperTick.status == "running")))
        for t in running:
            if now - _utc(t.heartbeat_at) > LOCK_STALE_AFTER:
                t.status, t.finished_at, t.error = "abandoned", now, "no heartbeat: marked abandoned by a later tick"
            else:
                raise PaperError(f"tick {t.id} is still running (started {t.started_at}); not starting another")
        tick = PaperTick(started_at=now, heartbeat_at=now, status="running", summary={})
        session.add(tick)
        session.flush()
        return tick.id


def _heartbeat(engine: Engine, tick_id: int, now: datetime) -> None:
    from app.database.models import PaperTick

    with Session(engine) as session, session.begin():
        session.execute(update(PaperTick).where(PaperTick.id == tick_id).values(heartbeat_at=now))


def _finish(engine: Engine, tick_id: int, *, status: str, now: datetime, summary: dict[str, Any],
            collection_run_id: int | None, error: str | None) -> None:
    from app.backtesting.service import clean
    from app.database.models import PaperTick

    with Session(engine) as session, session.begin():
        session.execute(update(PaperTick).where(PaperTick.id == tick_id).values(
            status=status, finished_at=now, heartbeat_at=now, summary=clean(summary),
            collection_run_id=collection_run_id, error=error))


def tick(engine: Engine, settings: Any, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
         collect: bool = True, executors: dict[str, Any] | None = None,
         evaluator: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """One bounded cycle: incremental collection, then every active forward run. Errors are isolated per stage and
    per run; the outcome is stored in ``paper_ticks``."""
    from app.database.models import ForwardRun
    from app.research import collect as col

    now = clock()
    tick_id = _acquire(engine, now)
    summary: dict[str, Any] = {"collection": None, "runs": [], "active_runs": 0}
    collection_run_id = None
    status, error = "completed", None
    try:
        with Session(engine) as session:
            runs = list(session.scalars(select(ForwardRun).where(ForwardRun.status == "active")
                                        .order_by(ForwardRun.id)))
        summary["active_runs"] = len(runs)
        symbols = sorted({s for r in runs for s in _load(engine, r.id)[1].config["symbols"]})
        if collect and symbols:
            if not settings.derivatives_enabled:
                summary["collection"] = {"status": "skipped", "reason": "AFA_DERIVATIVES_ENABLED is false"}
                status = "partial"
            else:
                items, limits = tick_plan(engine, symbols, now)
                collection_run_id = col.CollectionRepository(engine).create(
                    now=now, exchange="okx", items=items, limits=limits,
                    source={"purpose": "forward test tick", "tick_id": tick_id})
                result = col.execute(engine, collection_run_id,
                                     executors=executors or col.default_executors(engine, settings), clock=clock)
                summary["collection"] = {"run_id": collection_run_id, "status": result["status"],
                                         "done": result["done"], "failed": result["failed"],
                                         "failures": [{"dataset": i["dataset"], "symbol": i["symbol"],
                                                       "series": i["series"], "error": i.get("error")}
                                                      for i in result["items"] if i["status"] == "failed"]}
                if result["status"] != "completed":
                    status = "partial"
        _heartbeat(engine, tick_id, clock())
        if collect and runs:
            summary["context"] = refresh_context(engine, settings, now=clock())
            _heartbeat(engine, tick_id, clock())
        for r in runs:
            _heartbeat(engine, tick_id, clock())
            try:
                summary["runs"].append(advance_run(engine, settings, r.id, now=clock(), evaluator=evaluator))
            except Exception as exc:
                log.exception("forward run %s failed", r.id)
                summary["runs"].append({"run_id": r.id, "error": f"{type(exc).__name__}: {exc}"[:500]})
                status = "partial"
        if runs and all("error" in x for x in summary["runs"]):
            status = "failed"
    except KeyboardInterrupt:
        _finish(engine, tick_id, status="interrupted", now=clock(), summary=summary,
                collection_run_id=collection_run_id, error="interrupted; the next tick resumes")
        raise
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:1000]
        _finish(engine, tick_id, status="failed", now=clock(), summary=summary,
                collection_run_id=collection_run_id, error=error)
        raise
    _finish(engine, tick_id, status=status, now=clock(), summary=summary, collection_run_id=collection_run_id,
            error=error)
    return {"tick_id": tick_id, "status": status, **summary}


def _context_due(engine: Engine, model: Any, every: timedelta, now: datetime) -> tuple[bool, datetime | None]:
    with Session(engine) as session:
        last = session.scalar(select(func.max(model.last_attempt_at)))
    return (last is None or now - _utc(last) >= every), last


def refresh_context(engine: Engine, settings: Any, *, now: datetime,
                    collectors: dict[str, Callable[[], dict[str, Any]]] | None = None) -> dict[str, Any]:
    """Keep the macro calendar (every 12 h) and the news (every hour) current, with the EXISTING collectors (their
    own sources, limits, retries and single-instance locks). Each is optional (AFA_MACRO_ENABLED / AFA_NEWS_ENABLED)
    and isolated: a failure is reported here and in ``health`` and never stops the tick or a run."""
    from app.database.models import MacroSourceState, NewsSourceState

    collectors = collectors or _context_collectors(engine, settings)
    out: dict[str, Any] = {}
    for name, enabled, model in (("macro", settings.macro_enabled, MacroSourceState),
                                 ("news", settings.news_enabled, NewsSourceState)):
        if not enabled:
            out[name] = {"status": "disabled", "reason": f"AFA_{name.upper()}_ENABLED is false"}
            continue
        due, last = _context_due(engine, model, CONTEXT_REFRESH[name], now)
        if not due:
            out[name] = {"status": "not_due", "last_attempt_at": last}
            continue
        try:
            report = collectors[name]()
            failed = [r.get("source") or r.get("id") for r in report.get("sources", []) if r.get("status") == "failed"]
            out[name] = {"status": "partial" if failed else "completed", "failed_sources": failed}
        except Exception as exc:  # noqa: BLE001 - isolated: reported, the tick continues
            log.warning("%s refresh failed: %s", name, exc)
            out[name] = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]}
    return out


def _context_collectors(engine: Engine, settings: Any) -> dict[str, Callable[[], dict[str, Any]]]:
    def macro() -> dict[str, Any]:
        from app.macro.__main__ import LOCK_NAME
        from app.macro.collector import MacroCollector, build_fetcher
        from app.macro.repository import MacroRepository
        from app.market_data.stream.lock import SingleInstanceLock

        lock = SingleInstanceLock(engine, LOCK_NAME)
        if not lock.try_acquire():
            return {"sources": [], "skipped": "another macro collector is running"}
        try:
            return MacroCollector(settings, MacroRepository(engine), fetcher=build_fetcher(settings)).collect()
        finally:
            lock.release()

    def news() -> dict[str, Any]:
        from app.market_data.exchange import create_adapter
        from app.market_data.stream.lock import SingleInstanceLock
        from app.news.__main__ import LOCK_NAME
        from app.news.collector import NewsCollector
        from app.news.fetch import FeedFetcher
        from app.news.repository import NewsRepository

        lock = SingleInstanceLock(engine, LOCK_NAME)
        if not lock.try_acquire():
            return {"sources": [], "skipped": "another news collector is running"}
        okx = create_adapter(settings, "okx")
        try:
            fetcher = FeedFetcher(user_agent=settings.news_user_agent, timeout_seconds=settings.news_request_timeout_seconds,
                                  max_bytes=settings.news_max_response_bytes,
                                  requests_per_minute_per_host=settings.news_requests_per_minute_per_host,
                                  max_retries=settings.news_max_retries)
            return NewsCollector(settings, NewsRepository(engine), fetcher=fetcher, okx=okx).collect()
        finally:
            okx.close()
            lock.release()

    return {"macro": macro, "news": news}


__all__ = ["PaperError", "advance_run", "bar_closes", "category", "freeze", "frontier", "position_as_of",
           "refresh_context", "start_run", "stop_run", "tick", "tick_plan"]
