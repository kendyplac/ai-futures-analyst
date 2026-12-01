"""Final strategy research (Stage 13.6): pre-registered candidate VARIANTS of the production strategy, evaluated on a
stored backtest run (backtest-engine-2 records) under the same protocol as Stage 13.5.

A variant may change three things, never the production signal / risk rules themselves:

* a FILTER on what was known at the decision (like the Stage 13.5 experiments);
* the LEVELS: the stop distance of the risk assessment scaled by a fixed factor, the targets kept at the same R
  multiples of the new distance. Risk per trade is unchanged in R (a hypothetical position would be smaller), so a
  wider stop does not increase the risk taken - it changes where noise stops the trade and the cost per unit of R. A
  wider stop that exceeds the risk engine's maximum stop distance for the timeframe is NOT traded;
* the ENTRY TIMING: enter one bar later, only when that bar closed in the signal's direction without touching the
  stop (the stop and targets stay those of the assessment, so R is measured on the actual, later entry).

Outcomes are re-simulated with the Stage 13 simulator (same cost scenarios, same execution model) on the stored
bars of the run's period - nothing is invented, and decisions never see the bars used for outcomes.

Honesty notes (also stored with each result):

* ``strong_trend`` and ``max_cost_0_20r`` were formulated AFTER the Stage 13.5 factor analysis of the same training
  periods (sideways trades worst, costs ~0.25 R). Training is therefore not independent evidence for them; validation
  is the real test - and some validation figures of trend filters were already published in Stage 13.5;
* ``wider_stop_1_5x`` and ``confirmation_entry`` follow from the Stage 13.5 observation that losers are stopped
  quickly; their parameters (1.5x, one bar) are fixed here, before any result, and not searched;
* LONG / SHORT and volatility regimes are reported as STRATIFICATIONS (``python -m app.research factors``), not as
  filters: each period is dominated by one side, so a side filter would select a market phase, not a rule.
"""

import copy
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app.backtesting.config import BAR_SECONDS
from app.research.experiments import (
    PROTOCOL,
    _hash,
    _trend_sign,
    r_metrics,
    select_trades,
    verdict,
)

RULES_VERSION = "research-candidates-2"
TIMEFRAMES = ("5m", "15m", "1H", "4H")


def _side(d: dict[str, Any]) -> int:
    return 1 if d["levels"]["side"] == "LONG" else -1


def estimated_cost_r(d: dict[str, Any], scenario: Any) -> float | None:
    """Estimated round-trip cost of a stopped-out trade in R: entry (taker + half spread + slippage) and stop exit
    (taker + half spread + stop slippage), against the planned stop distance. Known at the decision."""
    lv = d.get("levels") or {}
    if not lv.get("entry_reference") or not lv.get("stop"):
        return None
    entry, stop = Decimal(str(lv["entry_reference"])), Decimal(str(lv["stop"]))
    dist = abs(entry - stop)
    if dist <= 0:
        return None
    bps = 2 * scenario.taker_fee_bps + scenario.spread_bps + scenario.slippage_bps + scenario.stop_slippage_bps
    return float(entry * Decimal(str(bps)) / Decimal(10000) / dist)


@dataclass(frozen=True)
class Variant:
    key: str
    hypothesis: str
    rationale: str
    parameter: dict[str, Any]
    keep: Callable[[dict[str, Any]], bool] = lambda d: True
    stop_scale: float = 1.0
    confirm_entry: bool = False
    post_hoc: bool = False
    applies_to: tuple[str, ...] = TIMEFRAMES


def _cost_within(d: dict[str, Any]) -> bool:
    from app.backtesting.config import DEFAULT_SCENARIOS

    c = estimated_cost_r(d, DEFAULT_SCENARIOS["base"])
    return c is not None and c <= MAX_COST_R


MAX_COST_R = 0.20


def _strong_trend(d: dict[str, Any]) -> bool:
    side = _side(d)
    return _trend_sign(d["signal"].get("regime")) == side and _trend_sign(d["signal"].get("higher_regime")) == side


VARIANTS: tuple[Variant, ...] = (
    Variant("wider_stop_1_5x", "A 1.5x wider stop (targets at the same R multiples, the same risk in R) improves net "
            "R by avoiding stops placed inside short-term noise.",
            "Stage 13.5: losers are stopped quickly (15m < 2 h: -0.83 R; 5m < 2 h: -0.67 R); a wider stop also cuts "
            "the cost per R by a third. 1.5x is fixed a priori (halfway to 2x), not searched.",
            {"stop_scale": 1.5, "targets": "same R multiples", "cap": "risk engine max_stop_percent"},
            stop_scale=1.5),
    Variant("confirmation_entry", "Entering one bar later, only after a bar that closed in the signal's direction "
            "without touching the stop, reduces immediate stop-outs.",
            "Stage 13.5: most losses are fast stop-outs right after entry. One bar is the smallest possible delay.",
            {"confirmation_bars": 1, "condition": "close beyond open in the signal direction, stop not touched"},
            confirm_entry=True),
    Variant("strong_trend", "Trading only when BOTH the signal timeframe's trend and the higher timeframe's trend "
            "agree with the side (no sideways at either) improves net R.",
            "Stage 13.5 factor analysis: sideways-trend trades did worst; single trend filters helped but failed stress "
            "costs. POST HOC: formulated after looking at the same training periods.",
            {"signal_trend": "aligned", "higher_trend": "aligned"}, keep=_strong_trend, post_hoc=True),
    Variant("max_cost_0_20r", "Skipping setups whose estimated round-trip cost exceeds 0.20 R (base-cost assumptions, "
            "planned stop) improves net R after costs.",
            "Stage 13.5: costs take ~0.22-0.27 R per trade on 5m / 15m while the gross edge is ~0. POST HOC: "
            "formulated after looking at the same training periods. 0.20 R fixed, not searched.",
            {"max_estimated_cost_r": MAX_COST_R, "scenario": "base (default)"}, keep=_cost_within, post_hoc=True),
)


def _scaled_levels(d: dict[str, Any], scale: float, max_stop_percent: float) -> dict[str, Any] | None:
    lv = d["levels"]
    entry = Decimal(str(lv["entry_reference"]))
    stop = Decimal(str(lv["stop"]))
    side = _side(d)
    dist = abs(entry - stop)
    new_dist = dist * Decimal(str(scale))
    if new_dist / entry * 100 > Decimal(str(max_stop_percent)):
        return None
    ratios = [abs(Decimal(str(t)) - entry) / dist for t in lv["targets"]]
    return {"stop": entry - side * new_dist, "targets": [entry + side * r * new_dist for r in ratios]}


def resimulate(d: dict[str, Any], market: Any, cfg: Any, variant: Variant, max_stop_percent: dict[str, float]
               ) -> dict[str, Any] | None:
    """The decision's research outcome under the variant's levels / entry; None = not traded by the variant."""
    from app.backtesting.service import clean
    from app.backtesting.simulator import QUANTUM, simulate_trade

    lv = d.get("levels")
    if lv is None:
        return None
    side = _side(d)
    stop, targets = Decimal(str(lv["stop"])), [Decimal(str(t)) for t in lv["targets"]]
    at = datetime.fromisoformat(d["decision_time"])
    bars = market.bars.get((d["symbol"], d["timeframe"])) or []
    if variant.stop_scale != 1.0:
        scaled = _scaled_levels(d, variant.stop_scale, max_stop_percent[d["timeframe"]])
        if scaled is None:
            return {"status": "not_traded", "reason": "stop_beyond_max_stop_percent"}
        stop, targets = scaled["stop"], scaled["targets"]
    if variant.confirm_entry:
        bar = next((b for b in bars if b.open_time == at), None)
        if bar is None:
            return {"status": "not_traded", "reason": "confirmation_bar_missing"}
        touched = (bar.low <= stop) if side > 0 else (bar.high >= stop)
        if (bar.close - bar.open) * side <= 0 or touched:
            return {"status": "not_traded", "reason": "not_confirmed"}
        at = at + timedelta(seconds=BAR_SECONDS[d["timeframe"]])
    out: dict[str, Any] = {"side": lv["side"], "shadow": lv.get("shadow"), "r_net": {}}
    for name, scenario in cfg.scenarios.items():
        sim = simulate_trade(bars=bars, decision_time=at, side=side, stop=stop, targets=targets,
                             fractions=cfg.exit_fractions, quantity=Decimal(1), lot=QUANTUM, scenario=scenario,
                             max_holding_bars=cfg.max_holding_bars[d["timeframe"]], end_time=cfg.end,
                             funding=market.funding.get(d["symbol"]), sub_bars=market.sub_bars(d["symbol"]))
        if sim["status"] != "filled":
            return {**out, "status": "skipped", "skip_reason": sim["skip_reason"]}
        out.update({"status": "filled", "exit_reason": sim["exit_reason"], "r_gross": sim["r_gross"],
                    "entry_time": sim["entry_time"], "exit_time": sim["exit_time"],
                    "holding_seconds": sim["holding_seconds"]})
        out["r_net"][name] = sim["r_net"]
    return clean(out)  # the same JSON form as the stored records (ISO times, canonical exact decimals)


def apply_variant(decisions: list[dict[str, Any]], market: Any, cfg: Any, variant: Variant,
                  max_stop_percent: dict[str, float]) -> list[dict[str, Any]]:
    """Copies of the decisions with the variant's research outcome; decisions it does not trade get no outcome."""
    from app.backtesting.portfolio import TRADEABLE

    out = []
    for d in decisions:
        if d["risk"]["decision"] not in TRADEABLE or d.get("levels") is None or (
                variant.stop_scale == 1.0 and not variant.confirm_entry):
            out.append(d)
            continue
        c = copy.copy(d)
        c["shadow"] = resimulate(d, market, cfg, variant, max_stop_percent)
        out.append(c)
    return out


def evaluate_variant(decisions: list[dict[str, Any]], transformed: list[dict[str, Any]], variant: Variant,
                     segments: list[str]) -> dict[str, Any]:
    res: dict[str, Any] = {}
    for seg in ("in_sample", "validation"):
        if seg not in segments:
            continue
        base = select_trades(decisions, segment=seg)
        filt = select_trades(transformed, segment=seg, keep=variant.keep)
        res[seg] = {"baseline": r_metrics(base), "filtered": r_metrics(filt)}
    return res


def run_variants(engine: Any, settings: Any, run_id: int, *, clock: Callable[[], datetime],
                 store: bool = True) -> list[dict[str, Any]]:
    """Baseline + every pre-registered variant on one completed engine-2 run; stored append-only."""
    from sqlalchemy.orm import Session

    from app.backtesting.config import config_from_dict
    from app.backtesting.repository import BacktestRepository
    from app.backtesting.service import load_market
    from app.database.models import ResearchExperiment
    from app.derivatives.api import exact_json

    repo = BacktestRepository(engine)
    run = repo.get(run_id)
    if run is None or run.status != "completed":
        raise ValueError(f"run {run_id} is not a completed backtest run")
    decisions = [d.record for d in repo.decisions(run_id)[0]]
    filled = [d for d in decisions if (d.get("shadow") or {}).get("status") == "filled"]
    if filled and "exit_time" not in filled[0]["shadow"]:
        raise ValueError(f"run {run_id} predates backtest-engine-2: re-run it (its records lack research fields)")
    now = clock()
    cfg = config_from_dict(run.config, settings, now=now)
    market = load_market(engine, cfg)
    max_stop = run.parameters["risk"]["max_stop_percent"]
    segments = [s["name"] for s in run.result["segments"]]
    rows = []
    for variant in (None, *VARIANTS):
        config = {"run_id": run_id, "timeframes": run.timeframes, "rules_version": RULES_VERSION,
                  "protocol": PROTOCOL, "parameter": variant.parameter if variant else {},
                  "post_hoc": variant.post_hoc if variant else False, "run_hash": run.run_hash}
        if variant is None:
            results = {seg: {"baseline": r_metrics(select_trades(decisions, segment=seg))}
                       for seg in ("in_sample", "validation") if seg in segments}
            status, reasons = "baseline", ["the production rules, unchanged"]
        else:
            transformed = apply_variant(decisions, market, cfg, variant, max_stop)
            results = evaluate_variant(decisions, transformed, variant, segments)
            not_traded: dict[str, int] = {}
            for d in transformed:
                sh = d.get("shadow") or {}
                if sh.get("status") == "not_traded":
                    not_traded[sh["reason"]] = not_traded.get(sh["reason"], 0) + 1
            results["not_traded_by_variant"] = not_traded
            status, reasons = verdict(results)
        results = exact_json({**results, "verdict_reasons": reasons,
                              "rationale": variant.rationale if variant else "reference for every variant",
                              "post_hoc": variant.post_hoc if variant else False})
        rows.append({"run_id": run_id, "created_at": now, "rules_version": RULES_VERSION,
                     "key": variant.key if variant else "baseline",
                     "hypothesis": variant.hypothesis if variant else "The production rules, as they are.",
                     "config": exact_json(config), "config_hash": _hash(config), "status": status,
                     "results": results, "result_hash": _hash(results),
                     "frozen_at": now if status == "candidate_frozen" else None})
    if store:
        with Session(engine) as session, session.begin():
            for row in rows:
                session.add(ResearchExperiment(**row))
    return rows


def protocol() -> dict[str, Any]:
    return {"rules_version": RULES_VERSION, "protocol": PROTOCOL,
            "variants": [{"key": v.key, "hypothesis": v.hypothesis, "rationale": v.rationale,
                          "parameter": v.parameter, "post_hoc": v.post_hoc, "applies_to": list(v.applies_to)}
                         for v in VARIANTS],
            "stratifications": {"side": "LONG / SHORT reported per segment (factors), not a filter: each period is "
                                        "dominated by one side, so a side filter would select a market phase",
                                "volatility": "volatility regimes reported per segment (factors), not a filter"}}
