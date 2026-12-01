"""Historical decision replay (Stage 13): at each decision time the PRODUCTION code builds the point-in-time inputs
(``signals.inputs.gather``, ``risk.inputs.gather``) and the PRODUCTION versioned engines decide (``signals.rules
.score_for``, ``risk.engine.assess``). Nothing is re-implemented, nothing is stored in the production ``signals`` or
``risk_assessments`` tables.

Point in time: a decision at ``t`` is the moment a bar of the signal timeframe closes. Every reader only sees what was
known at ``t``: candles closed by ``t`` (higher timeframes: their last CLOSED candle), derivatives by their
availability time, news by first sighting, macro event revisions by when they were seen, AI outputs by creation (or
not at all). Two documented backtest modes change PARAMETERS only, never code:

* ``macro_mode=unavailable`` (default): the macro calendar is only known from the day this installation started
  collecting it, so for older ``t`` the coverage is unknown. Production rules then block every signal
  (``macro_risk_unknown``); this mode sets ``require_macro_coverage=false`` for the signal and risk rules. Event risk
  that WAS known at ``t`` still applies. ``strict`` keeps the production parameters;
* ``ai_mode=disabled`` (default): the AI component is recorded as disabled (caution-only in production anyway);
  ``point_in_time`` uses stored AI outputs created by ``t``.

Counterfactual ("shadow") levels: for a signal that is NO TRADE but has a raw direction, the risk engine is also run
on a COPY of its snapshot with that direction, so the rule analysis can ask what a blocked signal would have done.
The copy is never a signal and never traded in the portfolio.
"""

import copy
from collections.abc import Callable, Iterator
from dataclasses import fields, replace
from datetime import datetime
from typing import Any

from app.derivatives.api import exact_json

AI_DISABLED = {"status": "disabled", "classifications": [], "commentary": None,
               "reason": "AI outputs are not used in backtests (ai_mode=disabled)"}


def decision_times(timeframe: str, start: datetime, end: datetime, step_bars: int) -> Iterator[datetime]:
    """Bar closes ``t`` with start <= t and t + one bar <= end (at least one bar left to trade)."""
    from app.risk.inputs import TF

    tf = TF[timeframe]
    t = tf.floor(start)
    if t < start:
        t += tf.delta
    while t + tf.delta <= end:
        yield t
        t += tf.delta * step_bars


def _override(params: Any, overrides: dict[str, Any]) -> Any:
    names = {f.name: f for f in fields(params)}
    changes = {}
    for k, v in overrides.items():
        if k in names:
            current = getattr(params, k)
            changes[k] = tuple(v) if isinstance(current, tuple) and isinstance(v, list) else v
    return replace(params, **changes)


def parameters(settings: Any, cfg: Any) -> tuple[dict[str, Any], Any]:
    """Signal parameters per timeframe and the risk parameters for this run (production + documented overrides)."""
    from app.risk.engine import RiskParams
    from app.signals.rules import params_for

    macro = {"require_macro_coverage": False} if cfg.macro_mode == "unavailable" else {}
    signal = {tf: _override(params_for(tf, settings), {**cfg.signal_overrides, **macro}) for tf in cfg.timeframes}
    risk = _override(RiskParams.from_settings(settings), {**cfg.risk_overrides, **macro})
    return signal, risk


def evaluate(engine: Any, settings: Any, *, symbol: str, timeframe: str, at: datetime, signal_params: Any,
             risk_params: Any, ai_mode: str = "disabled", tick_size: str | None = None) -> dict[str, Any]:
    """One point-in-time evaluation with the PRODUCTION readers and engines (also used by the Stage 14 forward
    test): the signal inputs and result, the risk inputs and assessment, and the levels (the counterfactual
    "shadow" levels for a NO TRADE signal with a raw direction)."""
    from app.database.models import Signal
    from app.risk.engine import assess
    from app.risk.inputs import gather as risk_gather
    from app.signals.inputs import gather
    from app.signals.rules import score_for
    from app.signals.service import input_hash

    inputs = gather(engine, settings, exchange="okx", symbol=symbol, timeframe=timeframe, as_of=at)
    if ai_mode == "disabled":
        inputs["ai"] = dict(AI_DISABLED)
    result = score_for(timeframe, inputs, signal_params)
    signal = Signal(id=None, exchange="okx", symbol=symbol, timeframe=timeframe, as_of=at, created_at=at,
                    rules_version=result["rules_version"], decision=result["decision"], score=result["score"],
                    quality=result["quality"], input_hash=input_hash(inputs), inputs=inputs,
                    params=signal_params.as_dict(), result=result)  # transient: never added to a session
    risk_inputs = risk_gather(engine, settings, signal=signal, as_of=at, account=None,
                              instrument={"tick_size": tick_size} if tick_size else None)
    assessment = exact_json(assess(risk_inputs, risk_params))
    levels = assessment
    if result["decision"] == "NO_TRADE" and result.get("direction") in ("up", "down"):
        shadow = copy.deepcopy(risk_inputs)
        shadow["signal"]["decision"] = "LONG" if result["direction"] == "up" else "SHORT"
        levels = exact_json(assess(shadow, risk_params))
    return {"inputs": inputs, "result": result, "signal_input_hash": signal.input_hash, "risk_inputs": risk_inputs,
            "assessment": assessment, "levels": levels}


def decision_record(ev: dict[str, Any], *, symbol: str, timeframe: str, at: datetime) -> dict[str, Any]:
    """The compact decision record stored by backtests (and embedded in forward decisions)."""
    from app.signals.service import input_hash

    inputs, result, risk_inputs = ev["inputs"], ev["result"], ev["risk_inputs"]
    assessment, levels = ev["assessment"], ev["levels"]
    tech = inputs.get("technical") or {}
    primary = tech.get("primary") or {}
    higher = tech.get("higher") or (tech.get("context") or {}).get({"5m": "15m", "15m": "1h"}.get(timeframe, "")) or {}
    market = risk_inputs.get("market") or {}
    funding = risk_inputs.get("funding") or {}
    stop = (levels.get("stop") or {}).get("price")
    targets = [t["price"] for t in levels.get("take_profits") or []]
    valid_levels = bool(stop and targets and levels.get("direction") and all(t["valid"] for t in
                                                                              levels.get("take_profits") or []))
    return {
        "symbol": symbol, "timeframe": timeframe, "decision_time": at.isoformat(),
        "signal": {"rules_version": result["rules_version"], "decision": result["decision"],
                   "direction": result.get("direction"), "score": result["score"], "raw_score": result.get("raw_score"),
                   "quality": result["quality"], "coverage": result.get("coverage"),
                   "reasons": [x["rule"] for x in result.get("no_trade_reasons") or []],
                   "cautions": [x["rule"] for x in result.get("cautions") or []], "input_hash": ev["signal_input_hash"],
                   "components": {k: v.get("status") for k, v in (result.get("components") or {}).items()},
                   "component_scores": {k: v.get("score") for k, v in (result.get("components") or {}).items()},
                   "regime": (primary.get("trend") or {}).get("classification"),
                   "higher_regime": (higher.get("trend") or {}).get("classification"),
                   "countertrend": (result.get("timeframe_alignment") or {}).get("countertrend")},
        "risk": {"rules_version": assessment["rules_version"], "decision": assessment["decision"],
                 "block_reasons": assessment["block_reasons"],
                 "cautions": [c["code"] for c in assessment.get("cautions") or []],
                 "suitability": assessment.get("suitability"), "entry_reference": assessment.get("entry_reference"),
                 "stop": (assessment.get("stop") or {}).get("price"),
                 "targets": [t["price"] for t in assessment.get("take_profits") or []],
                 "fee_per_unit": (assessment.get("execution_costs") or {}).get("fee_per_unit"),
                 "volatility_state": market.get("volatility_state"), "atr_percent": market.get("atr_percent"),
                 "atr_percentile": market.get("atr_percentile"),
                 "funding_rate_8h": funding.get("rate_8h_equivalent") if funding.get("status") == "OK" else None,
                 "input_hash": input_hash(risk_inputs)},
        "levels": {"side": levels.get("direction"), "entry_reference": levels.get("entry_reference"), "stop": stop,
                   "targets": targets, "shadow": levels is not assessment,
                   "best_reward_risk_after_fees": max(t["reward_risk_after_fees"] for t in levels["take_profits"]),
                   "block_reasons": levels["block_reasons"]} if valid_levels else None,
    }


def replay_decision(engine: Any, settings: Any, cfg: Any, *, symbol: str, timeframe: str, at: datetime,
                    signal_params: Any, risk_params: Any) -> dict[str, Any]:
    ev = evaluate(engine, settings, symbol=symbol, timeframe=timeframe, at=at, signal_params=signal_params,
                  risk_params=risk_params, ai_mode=cfg.ai_mode,
                  tick_size=(cfg.instruments.get(symbol) or {}).get("tick_size"))
    return decision_record(ev, symbol=symbol, timeframe=timeframe, at=at)


def replay(engine: Any, settings: Any, cfg: Any, *, progress: Callable[[int, int], None] | None = None,
           should_stop: Callable[[], bool] | None = None) -> list[dict[str, Any]]:
    """Every decision of the run, in time order (then symbol, timeframe)."""
    signal_params, risk_params = parameters(settings, cfg)
    plan = sorted(((at, symbol, tf) for tf in cfg.timeframes for symbol in cfg.symbols
                   for at in decision_times(tf, cfg.start, cfg.end, cfg.step_bars)),
                  key=lambda x: (x[0], x[1], x[2]))
    if len(plan) > cfg.max_decisions:
        raise ValueError(f"{len(plan)} decisions > max_decisions {cfg.max_decisions}: shorten the period, raise "
                         "step_bars or max_decisions")
    out = []
    for n, (at, symbol, tf) in enumerate(plan, start=1):
        if should_stop and should_stop():
            raise KeyboardInterrupt
        out.append(replay_decision(engine, settings, cfg, symbol=symbol, timeframe=tf, at=at,
                                   signal_params=signal_params[tf], risk_params=risk_params))
        if progress:
            progress(n, len(plan))
    return out


def parameter_record(settings: Any, cfg: Any) -> dict[str, Any]:
    signal, risk = parameters(settings, cfg)
    return {"signal": {tf: p.as_dict() for tf, p in signal.items()}, "risk": risk.as_dict()}


def bar_end(timeframe: str, at: datetime) -> datetime:
    from app.risk.inputs import TF

    return at + TF[timeframe].delta


__all__ = ["AI_DISABLED", "bar_end", "decision_record", "decision_times", "evaluate", "parameter_record", "parameters",
           "replay", "replay_decision"]
