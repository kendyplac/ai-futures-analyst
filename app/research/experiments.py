"""Strategy research on a stored backtest run (Stage 13.5): factor analysis and pre-registered filter experiments.

Unit of evidence - non-overlapping R trades. Every replayed decision whose risk assessment is APPROVED / REDUCED has
a counterfactual one-unit outcome in R (Stage 13 "shadow" outcome, per cost scenario). Consecutive decisions on the
same symbol produce nearly the same trade, so counting them all would inflate the sample. A research trade is taken
only when no earlier research trade on that symbol is still open (decision time >= its exit time, plus an optional
cooldown): one position per symbol, as the portfolio does. R is the risk unit, so results do not depend on account
size; they ignore compounding and capital shared across symbols (documented).

Protocol (fixed BEFORE looking at any experiment result; ``PROTOCOL``):

1. baseline = the production rules (``signal-rules-1`` / ``signal-rules-intraday-1`` + ``risk-rules-1``) unchanged;
2. every experiment = the baseline plus ONE filter with ONE parameter value fixed a priori (no grid, no search);
3. training segment (the run's in-sample): accept only if baseline and filtered n >= 30, the mean net R (base costs)
   improves by >= 0.10 R and the mean net R under STRESS costs is > 0;
4. validation segment (only for training survivors): filtered n >= 20, mean net R (base) > 0 and above the
   validation baseline, stress mean R >= 0;
5. a survivor is FROZEN (parameters + hash + time). Its out-of-sample result is computed only on decisions AFTER
   the freeze time - data that did not exist when it was chosen. Nothing here ever reads the run's out-of-sample
   segment for an experiment: periods already looked at (e.g. by Stage 13) are not "untouched".

Multiple testing: about 8 filters x 4 timeframes are tried; at the usual 5 % level one or two spurious "improvements"
are expected by chance. The validation step on a later, separate period is the guard; it is not a significance test.
"""

import hashlib
import json
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app.backtesting.config import BAR_SECONDS
from app.backtesting.metrics import wilson

RULES_VERSION = "research-filters-1"
PROTOCOL = {"training": {"min_n": 30, "min_improvement_r": 0.10, "stress_mean_r_above": 0.0},
            "validation": {"min_n": 20, "mean_r_above": 0.0, "beats_baseline": True, "stress_mean_r_at_least": 0.0},
            "scenarios": ["optimistic", "base", "stress"], "selection_scenario": "base",
            "oos": "forward only: decisions after the freeze time; the run's out-of-sample segment is never used"}
TRADEABLE = ("APPROVED", "REDUCED")


def _r(d: dict[str, Any], scenario: str) -> float:
    return float(Decimal(str(d["shadow"]["r_net"][scenario])))


def _t(x: str) -> datetime:
    return datetime.fromisoformat(x)


def select_trades(decisions: list[dict[str, Any]], *, segment: str | None = None, start: datetime | None = None,
                  keep: Callable[[dict[str, Any]], bool] = lambda d: True,
                  cooldown_bars: int = 0) -> list[dict[str, Any]]:
    """Non-overlapping research trades (one open per symbol) from tradeable decisions that pass ``keep``."""
    open_until: dict[str, datetime] = {}
    out = []
    for d in sorted(decisions, key=lambda x: (x["decision_time"], x["symbol"], x["timeframe"])):
        if segment is not None and d.get("segment") != segment:
            continue
        at = _t(d["decision_time"])
        if start is not None and at < start:
            continue
        sh = d.get("shadow") or {}
        if d["risk"]["decision"] not in TRADEABLE or sh.get("status") != "filled" or "exit_time" not in sh:
            continue
        if at < open_until.get(d["symbol"], at):
            continue
        if not keep(d):
            continue
        out.append(d)
        open_until[d["symbol"]] = _t(sh["exit_time"]) + timedelta(seconds=BAR_SECONDS[d["timeframe"]] * cooldown_bars)
    return out


def r_metrics(trades: list[dict[str, Any]], *, seed: int = 13, samples: int = 2000) -> dict[str, Any]:
    n = len(trades)
    out: dict[str, Any] = {"n": n}
    for sc in PROTOCOL["scenarios"]:
        rs = [_r(d, sc) for d in trades]
        out[f"mean_r_{sc}"] = round(sum(rs) / n, 6) if n else None
        out[f"total_r_{sc}"] = round(sum(rs), 6)
    rs = [_r(d, "base") for d in trades]
    gross = [float(Decimal(str(d["shadow"]["r_gross"]))) for d in trades]
    out["mean_r_before_costs"] = round(sum(gross) / n, 6) if n else None
    wins = sum(1 for x in rs if x > 0)
    out["win_rate"] = round(wins / n, 6) if n else None
    out["win_rate_ci95"] = wilson(wins, n)
    peak = cum = worst = 0.0
    for x in rs:
        cum += x
        peak = max(peak, cum)
        worst = max(worst, peak - cum)
    out["max_drawdown_r"] = round(worst, 6)
    pos, neg = sum(x for x in rs if x > 0), -sum(x for x in rs if x < 0)
    out["profit_factor_r"] = round(pos / neg, 4) if neg > 0 else None
    if n >= 2:
        rng = random.Random(seed)
        means = sorted(sum(rng.choice(rs) for _ in range(n)) / n for _ in range(samples))
        out["mean_r_base_ci95"] = [round(means[int(0.025 * samples)], 6), round(means[int(0.975 * samples) - 1], 6)]
    else:
        out["mean_r_base_ci95"] = None
    out["average_holding_hours"] = round(sum(d["shadow"]["holding_seconds"] for d in trades) / n / 3600, 2) if n \
        else None
    exits: dict[str, int] = {}
    for d in trades:
        exits[d["shadow"]["exit_reason"]] = exits.get(d["shadow"]["exit_reason"], 0) + 1
    out["exits"] = exits
    out["long"] = sum(1 for d in trades if d["levels"]["side"] == "LONG")
    out["short"] = n - out["long"]
    return out


# ------------------------------------------------------------------ factors


def _side_sign(d: dict[str, Any]) -> int:
    return 1 if d["levels"]["side"] == "LONG" else -1


def _trend_sign(cls: str | None) -> int | None:
    return {"BULLISH_TREND": 1, "BEARISH_TREND": -1, "SIDEWAYS": 0}.get(cls or "", None)


def _bucket(x: float | None, edges: tuple[float, ...], labels: tuple[str, ...]) -> str:
    if x is None:
        return "unknown"
    for e, label in zip(edges, labels, strict=False):
        if x < e:
            return label
    return labels[-1]


FACTORS: dict[str, Callable[[dict[str, Any]], str]] = {
    "symbol": lambda d: d["symbol"],
    "timeframe": lambda d: d["timeframe"],
    "side": lambda d: d["levels"]["side"],
    "score": lambda d: _bucket(abs(d["signal"]["score"] or 0), (50, 60, 70, 80), ("<50", "50-59", "60-69", "70-79",
                                                                                 ">=80")),
    "risk_decision": lambda d: d["risk"]["decision"],
    "volatility": lambda d: str(d["risk"].get("volatility_state")),
    "trend_vs_side": lambda d: {1: "aligned", -1: "against", 0: "sideways", None: "unknown"}[
        None if _trend_sign(d["signal"].get("regime")) is None else _trend_sign(d["signal"]["regime"]) * _side_sign(d)],
    "higher_trend_vs_side": lambda d: {1: "aligned", -1: "against", 0: "sideways", None: "unknown"}[
        None if _trend_sign(d["signal"].get("higher_regime")) is None
        else _trend_sign(d["signal"]["higher_regime"]) * _side_sign(d)],
    "funding_vs_side": lambda d: _bucket(None if d["risk"].get("funding_rate_8h") is None else
                                         float(Decimal(str(d["risk"]["funding_rate_8h"]))) * _side_sign(d),
                                         (-0.0001, 0.0001, 0.0003), ("received", "neutral", "paid", "paid_high")),
    "holding": lambda d: _bucket(d["shadow"]["holding_seconds"] / 3600, (2, 8, 24), ("<2h", "2-8h", "8-24h", ">=24h")),
    "exit_reason": lambda d: d["shadow"]["exit_reason"],
    "technical_vs_side": lambda d: _sign_vs_side(d, "technical"),
    "derivatives_vs_side": lambda d: _sign_vs_side(d, "derivatives"),
    "alignment_vs_side": lambda d: _sign_vs_side(d, "alignment"),
    "cautions": lambda d: "with_caution" if (d["signal"].get("cautions") or d["risk"].get("cautions")) else "none",
}


def _sign_vs_side(d: dict[str, Any], component: str) -> str:
    v = (d["signal"].get("component_scores") or {}).get(component)
    if v is None:
        return "unavailable"
    s = (v > 0) - (v < 0)
    return {1: "agrees", -1: "opposes", 0: "flat"}[s * _side_sign(d)]


def factor_analysis(decisions: list[dict[str, Any]], *, segment: str | None) -> dict[str, Any]:
    """Baseline research trades grouped by every factor. Descriptive: groups overlap across factors."""
    trades = select_trades(decisions, segment=segment)
    out: dict[str, Any] = {"segment": segment, "trades": len(trades), "baseline": r_metrics(trades), "factors": {}}
    for name, key in FACTORS.items():
        groups: dict[str, list[dict[str, Any]]] = {}
        for d in trades:
            try:
                groups.setdefault(key(d), []).append(d)
            except (KeyError, TypeError):
                groups.setdefault("unavailable", []).append(d)
        out["factors"][name] = {k: {**{m: v for m, v in r_metrics(g).items() if m in (
            "n", "mean_r_base", "mean_r_stress", "mean_r_before_costs", "win_rate", "win_rate_ci95")},
            "sample_warning": None if len(g) >= 30 else "fewer than 30 trades: no conclusion"}
            for k, g in sorted(groups.items())}
    return out


# ------------------------------------------------------------------ experiments (pre-registered)


@dataclass(frozen=True)
class Experiment:
    key: str
    hypothesis: str
    rationale: str
    parameter: dict[str, Any]
    keep: Callable[[dict[str, Any]], bool]
    cooldown_bars: int = 0
    applies_to: tuple[str, ...] = ("5m", "15m", "1H", "4H")


def _funding_against(d: dict[str, Any]) -> float | None:
    rate = d["risk"].get("funding_rate_8h")
    return None if rate is None else float(Decimal(str(rate))) * _side_sign(d)


EXPERIMENTS: tuple[Experiment, ...] = (
    Experiment("min_score_60", "A stricter minimum |score| of 60 selects better trades.",
               "Higher scores mean the components agree more strongly; one step above the strictest production "
               "threshold (50).", {"min_abs_score": 60}, lambda d: abs(d["signal"]["score"] or 0) >= 60),
    Experiment("trend_aligned", "Trading only in the direction of the signal timeframe's own trend helps.",
               "Counter-trend entries fight the prevailing move; the trend classification is part of the input "
               "snapshot.", {"regime": "aligned with the side"},
               lambda d: _trend_sign(d["signal"].get("regime")) == _side_sign(d)),
    Experiment("higher_timeframe_aligned", "Requiring the next higher timeframe's trend to agree helps.",
               "A higher-timeframe trend against the trade is a common cause of failed entries (1H->4h, 4H->1d, "
               "5m->15m, 15m->1h).", {"higher_regime": "aligned with the side"},
               lambda d: _trend_sign(d["signal"].get("higher_regime")) == _side_sign(d)),
    Experiment("no_high_volatility", "Skipping HIGH_VOLATILITY bars improves results.",
               "Stops placed by ATR are hit more often by noise when volatility is in its top quintile.",
               {"exclude_volatility_state": "HIGH_VOLATILITY"},
               lambda d: d["risk"].get("volatility_state") != "HIGH_VOLATILITY"),
    Experiment("no_low_volume", "Skipping signals with the low-volume caution improves short-timeframe results.",
               "Moves on contracting volume are thin and reverse easily; only the intraday rules report volume.",
               {"exclude_caution": "low_volume"}, lambda d: "low_volume" not in (d["signal"].get("cautions") or []),
               applies_to=("5m", "15m")),
    Experiment("no_funding_extreme", "Avoiding trades on the side paying high funding improves results.",
               "A side paying >= 0.03 % per 8 h is crowded and pays to hold; three times the typical 0.01 %.",
               {"max_funding_against_8h": 0.0003},
               lambda d: (_funding_against(d) or 0.0) < 0.0003),
    Experiment("min_reward_risk_2", "Requiring a best reward/risk after assumed fees of 2.0 improves results.",
               "One step above the production minimum (1.5): targets far enough beyond costs.",
               {"min_best_reward_risk_after_fees": 2.0},
               lambda d: (d["levels"].get("best_reward_risk_after_fees") or 0) >= 2.0),
    Experiment("cooldown_4_bars", "Waiting 4 bars after a trade closes before the next one on the same symbol "
               "improves results.", "Immediate re-entries after a stop often repeat the same failed setup.",
               {"cooldown_bars": 4}, lambda d: True, cooldown_bars=4),
)
NOT_RUN = {
    "time_of_day": "no hypothesis independent of the data: choosing hours after looking at results is data "
                   "snooping; not tested",
    "parameter_grids": "deliberately not run: grids of thresholds overfit a short history",
}


def _hash(obj: Any) -> str:
    from app.derivatives.api import exact_json

    return hashlib.sha256(json.dumps(exact_json(obj), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def evaluate(decisions: list[dict[str, Any]], experiment: Experiment | None, *, timeframes: list[str],
             segments: list[str]) -> dict[str, Any]:
    """Baseline vs filtered on the training and validation segments only."""
    res: dict[str, Any] = {}
    for seg in ("in_sample", "validation"):
        if seg not in segments:
            continue
        base = select_trades(decisions, segment=seg)
        res[seg] = {"baseline": r_metrics(base)}
        if experiment is not None:
            filt = select_trades(decisions, segment=seg, keep=experiment.keep, cooldown_bars=experiment.cooldown_bars)
            res[seg]["filtered"] = r_metrics(filt)
    return res


def verdict(results: dict[str, Any]) -> tuple[str, list[str]]:
    p, why = PROTOCOL, []
    tr = results.get("in_sample")
    if not tr:
        return "insufficient_data", ["no training segment"]
    b, f = tr["baseline"], tr["filtered"]
    if b["n"] < p["training"]["min_n"] or f["n"] < p["training"]["min_n"]:
        return "insufficient_data", [f"training n: baseline {b['n']}, filtered {f['n']} (< {p['training']['min_n']})"]
    gain = f["mean_r_base"] - b["mean_r_base"]
    if gain < p["training"]["min_improvement_r"]:
        why.append(f"training improvement {gain:+.3f} R < {p['training']['min_improvement_r']}")
    if f["mean_r_stress"] <= p["training"]["stress_mean_r_above"]:
        why.append(f"training stress mean R {f['mean_r_stress']:+.3f} <= 0")
    if why:
        return "rejected_training", why
    va = results.get("validation")
    if not va:
        return "insufficient_data", ["no validation segment"]
    vb, vf = va["baseline"], va["filtered"]
    if vf["n"] < p["validation"]["min_n"]:
        return "insufficient_data", [f"validation filtered n {vf['n']} < {p['validation']['min_n']}"]
    if vf["mean_r_base"] <= p["validation"]["mean_r_above"]:
        why.append(f"validation mean R {vf['mean_r_base']:+.3f} <= 0")
    if vb["n"] and vf["mean_r_base"] <= vb["mean_r_base"]:
        why.append(f"validation does not beat its baseline ({vf['mean_r_base']:+.3f} vs {vb['mean_r_base']:+.3f})")
    if vf["mean_r_stress"] < p["validation"]["stress_mean_r_at_least"]:
        why.append(f"validation stress mean R {vf['mean_r_stress']:+.3f} < 0")
    return ("rejected_validation", why) if why else ("candidate_frozen", ["passed training and validation"])


def run_experiments(engine: Any, run_id: int, *, clock: Callable[[], datetime]) -> list[dict[str, Any]]:
    """Baseline + every applicable pre-registered experiment on one completed run; stored append-only."""
    from sqlalchemy.orm import Session

    from app.backtesting.repository import BacktestRepository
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
    segments = [s["name"] for s in run.result["segments"]]
    rows = []
    now = clock()
    plan: list[tuple[str, Experiment | None]] = [("baseline", None)] + [(e.key, e) for e in EXPERIMENTS]
    for key, exp in plan:
        applicable = exp is None or any(tf in exp.applies_to for tf in run.timeframes)
        config = {"run_id": run_id, "timeframes": run.timeframes, "rules_version": RULES_VERSION,
                  "protocol": PROTOCOL, "parameter": exp.parameter if exp else {},
                  "cooldown_bars": exp.cooldown_bars if exp else 0, "run_hash": run.run_hash}
        if not applicable:
            results, status, reasons = {}, "not_applicable", [f"applies to {list(exp.applies_to)} only"]
        else:
            results = evaluate(decisions, exp, timeframes=run.timeframes, segments=segments)
            status, reasons = ("baseline", ["the production rules, unchanged"]) if exp is None else verdict(results)
        results = exact_json({**results, "verdict_reasons": reasons,
                              "rationale": exp.rationale if exp else "reference for every experiment"})
        row = {"run_id": run_id, "created_at": now, "rules_version": RULES_VERSION, "key": key,
               "hypothesis": exp.hypothesis if exp else "The production rules, as they are.",
               "config": exact_json(config), "config_hash": _hash(config), "status": status, "results": results,
               "result_hash": _hash(results), "frozen_at": now if status == "candidate_frozen" else None}
        rows.append(row)
    with Session(engine) as session, session.begin():
        for row in rows:
            session.add(ResearchExperiment(**row))
    return rows


def forward_oos(engine: Any, experiment_id: int, new_run_id: int) -> dict[str, Any]:
    """Out-of-sample result of a FROZEN candidate on a later run: only decisions after the freeze time count."""
    from sqlalchemy.orm import Session

    from app.backtesting.repository import BacktestRepository
    from app.database.models import ResearchExperiment

    with Session(engine) as session:
        exp_row = session.get(ResearchExperiment, experiment_id)
    if exp_row is None or exp_row.status != "candidate_frozen" or exp_row.frozen_at is None:
        raise ValueError("only a frozen candidate has an out-of-sample evaluation")
    exp = next(e for e in EXPERIMENTS if e.key == exp_row.key)
    repo = BacktestRepository(engine)
    decisions = [d.record for d in repo.decisions(new_run_id)[0]]
    after = [d for d in decisions if _t(d["decision_time"]) >= exp_row.frozen_at]
    if not after:
        raise ValueError("no decisions after the freeze time yet: the out-of-sample period does not exist")
    return {"experiment_id": experiment_id, "frozen_at": exp_row.frozen_at, "run_id": new_run_id,
            "baseline": r_metrics(select_trades(after)),
            "filtered": r_metrics(select_trades(after, keep=exp.keep, cooldown_bars=exp.cooldown_bars))}
