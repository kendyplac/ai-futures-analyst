"""Backtest metrics and uncertainty (Stage 13). Pure: from trade records and an equity curve (Decimals or their
string form, so a stored run can be re-computed exactly).

Definitions (net = after the scenario's assumed fees, spread, slippage and funding):

* win / loss / break-even: net PnL > 0 / < 0 / == 0;
* gross_profit / gross_loss: the summed net PnL of the winning / losing trades (the usual "profit factor"
  terms - "gross" there means "before netting wins against losses", not "before costs");
* pnl_before_costs: the same trades at reference prices without fees, spread, slippage and funding;
* profit factor: gross_profit / |gross_loss|; None (undefined) when there is no losing trade;
* expectancy: mean net PnL per trade; expectancy_r: mean net R (net PnL / planned risk at the entry reference);
* drawdowns: on the mark-to-market equity sampled at every decision and on the realized equity;
* end-of-period PnL: trades still open at the end of a period are closed at its last close and reported apart
  (that PnL was unrealized when the period ended).

Win rate and the score are descriptive statistics of the past, never probabilities of future success.
"""

import math
import random
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

SCORE_BUCKETS = ((0, 39), (40, 49), (50, 59), (60, 69), (70, 79), (80, 100))
MIN_TRADES_ANY = 30
MIN_TRADES_STABLE = 100


def D(x: Any) -> Decimal:
    return x if isinstance(x, Decimal) else Decimal(str(x))


def _f(x: Decimal | None, places: int = 6) -> float | None:
    return None if x is None else round(float(x), places)


def wilson(wins: int, n: int, z: float = 1.96) -> list[float] | None:
    """95 % Wilson score interval of a proportion; None without observations."""
    if n == 0:
        return None
    p = wins / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return [round(max(0.0, centre - half), 6), round(min(1.0, centre + half), 6)]


def bootstrap_mean(values: list[float], *, samples: int, seed: int) -> dict[str, Any] | None:
    """Percentile bootstrap 95 % interval of the mean (seeded: reproducible). Resampling assumes independent trades,
    which overlapping or serially correlated trades violate: the interval is optimistic, not a significance test."""
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    n = len(values)
    means = sorted(sum(rng.choice(values) for _ in range(n)) / n for _ in range(samples))
    lo, hi = means[int(0.025 * samples)], means[min(samples - 1, int(0.975 * samples))]
    return {"mean": round(sum(values) / n, 6), "ci95": [round(lo, 6), round(hi, 6)], "samples": samples,
            "includes_zero": lo <= 0 <= hi}


def max_drawdown(points: Iterable[Decimal]) -> tuple[Decimal, Decimal | None]:
    """(largest peak-to-trough fall in money, largest peak-to-trough fall in % of its peak) - tracked separately:
    the two can come from different falls."""
    peak, worst, worst_pct = None, Decimal(0), None
    for v in points:
        if peak is None or v > peak:
            peak = v
        fall = peak - v
        worst = max(worst, fall)
        if peak > 0:
            pct = fall / peak * 100
            worst_pct = pct if worst_pct is None or pct > worst_pct else worst_pct
    return worst, worst_pct


def drawdown_series(curve: list[dict[str, Any]], key: str = "mtm_equity") -> list[dict[str, Any]]:
    peak, out = None, []
    for p in curve:
        if p.get(key) is None:
            continue
        v = D(p[key])
        peak = v if peak is None or v > peak else peak
        out.append({"time": p["time"], "drawdown": peak - v, "drawdown_percent": _f((peak - v) / peak * 100, 4)
                    if peak > 0 else None})
    return out


def _streaks(outcomes: list[int]) -> tuple[int, int]:
    best_w = best_l = cur_w = cur_l = 0
    for o in outcomes:
        cur_w, cur_l = (cur_w + 1, 0) if o > 0 else (0, cur_l + 1) if o < 0 else (0, 0)
        best_w, best_l = max(best_w, cur_w), max(best_l, cur_l)
    return best_w, best_l


def group_stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(trades)
    nets = [D(t["net_pnl"]) for t in trades]
    wins = sum(1 for x in nets if x > 0)
    return {"trades": n, "wins": wins, "win_rate": round(wins / n, 6) if n else None,
            "net_pnl": sum(nets, Decimal(0)), "expectancy_r": _f(sum((D(t["r_net"]) for t in trades), Decimal(0)) / n)
            if n else None}


def score_bucket(score: int | None) -> str:
    s = abs(score or 0)
    for lo, hi in SCORE_BUCKETS:
        if lo <= s <= hi:
            return f"{lo}-{hi}"
    return "unknown"


def trade_metrics(trades: list[dict[str, Any]], curve: list[dict[str, Any]], initial_capital: Any, *,
                  bootstrap_samples: int = 2000, seed: int = 13) -> dict[str, Any]:
    cap = D(initial_capital)
    n = len(trades)
    nets = [D(t["net_pnl"]) for t in trades]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x < 0]
    gross_profit, gross_loss = sum(wins, Decimal(0)), sum(losses, Decimal(0))
    net = sum(nets, Decimal(0))
    before_costs = sum((D(t["gross_pnl"]) for t in trades), Decimal(0))
    r_net = [float(D(t["r_net"])) for t in trades]
    r_gross = [float(D(t["r_gross"])) for t in trades]
    mtm = [D(p["mtm_equity"]) for p in curve if p.get("mtm_equity") is not None]
    realized = [D(p["equity"]) for p in curve]
    dd_mtm, dd_mtm_pct = max_drawdown(mtm)
    dd_real, dd_real_pct = max_drawdown(realized)
    funding = [D(t["funding"]) for t in trades]
    reasons: dict[str, int] = {}
    for t in trades:
        reasons[t["exit_reason"]] = reasons.get(t["exit_reason"], 0) + 1
    streak_w, streak_l = _streaks([1 if x > 0 else -1 if x < 0 else 0 for x in nets])
    end_trades = [t for t in trades if t["exit_reason"] == "end_of_period"]
    notional = sum((D(t["notional"]) for t in trades), Decimal(0))
    warnings = []
    if n == 0:
        warnings.append("no trades: nothing can be concluded")
    elif n < MIN_TRADES_ANY:
        warnings.append(f"only {n} trades (< {MIN_TRADES_ANY}): far too few for any conclusion")
    elif n < MIN_TRADES_STABLE:
        warnings.append(f"{n} trades (< {MIN_TRADES_STABLE}): a small sample; intervals are wide")

    def by(key: Any) -> dict[str, Any]:
        groups: dict[str, list[dict[str, Any]]] = {}
        for t in trades:
            groups.setdefault(str(key(t)), []).append(t)
        return {k: group_stats(v) for k, v in sorted(groups.items())}

    boot_r = bootstrap_mean(r_net, samples=bootstrap_samples, seed=seed)
    return {
        "trades": n, "long_trades": sum(1 for t in trades if t["side"] == "LONG"),
        "short_trades": sum(1 for t in trades if t["side"] == "SHORT"),
        "wins": len(wins), "losses": len(losses), "break_even": n - len(wins) - len(losses),
        "win_rate": round(len(wins) / n, 6) if n else None, "loss_rate": round(len(losses) / n, 6) if n else None,
        "break_even_rate": round((n - len(wins) - len(losses)) / n, 6) if n else None,
        "win_rate_ci95": wilson(len(wins), n),
        "gross_profit": gross_profit, "gross_loss": gross_loss, "net_profit": net,
        "pnl_before_costs": before_costs, "costs_total": before_costs - net,
        "return_percent": _f(net / cap * 100, 4),
        "return_before_costs_percent": _f(before_costs / cap * 100, 4),
        "average_trade": net / n if n else None, "average_win": gross_profit / len(wins) if wins else None,
        "average_loss": gross_loss / len(losses) if losses else None,
        "largest_win": max(wins) if wins else None, "largest_loss": min(losses) if losses else None,
        "expectancy": net / n if n else None,
        "expectancy_r": round(sum(r_net) / n, 6) if n else None,
        "expectancy_r_before_costs": round(sum(r_gross) / n, 6) if n else None,
        "expectancy_r_bootstrap": boot_r,
        "profit_factor": _f(gross_profit / -gross_loss, 4) if gross_loss < 0 else None,
        "profit_factor_note": None if gross_loss < 0 else ("undefined: no losing trade" if n else "undefined: no trades"),
        "max_drawdown": dd_mtm, "max_drawdown_percent": _f(dd_mtm_pct, 4),
        "max_drawdown_realized": dd_real, "max_drawdown_realized_percent": _f(dd_real_pct, 4),
        "average_holding_seconds": round(sum(t["holding_seconds"] for t in trades) / n) if n else None,
        "fees": sum((D(t["fees"]) for t in trades), Decimal(0)),
        "spread_cost": sum((D(t["spread_cost"]) for t in trades), Decimal(0)),
        "slippage_cost": sum((D(t["slippage_cost"]) for t in trades), Decimal(0)),
        "funding_net": sum(funding, Decimal(0)), "funding_paid": sum((x for x in funding if x < 0), Decimal(0)),
        "funding_received": sum((x for x in funding if x > 0), Decimal(0)),
        "funding_assumed_trades": sum(1 for t in trades if t.get("funding_assumed")),
        "exits": reasons, "stop_exits": reasons.get("stop", 0) + reasons.get("stop_gap", 0),
        "take_profit_exits": reasons.get("take_profit", 0), "time_exits": reasons.get("time_exit", 0),
        "end_of_period_exits": len(end_trades),
        "realized_pnl": sum((D(t["net_pnl"]) for t in trades if t["exit_reason"] != "end_of_period"), Decimal(0)),
        "end_of_period_pnl": sum((D(t["net_pnl"]) for t in end_trades), Decimal(0)),
        "max_consecutive_wins": streak_w, "max_consecutive_losses": streak_l,
        "break_even_cost_bps_per_side": _f(before_costs / (2 * notional) * 10000, 4) if notional > 0 else None,
        "ambiguous_bars": sum(t["flags"]["ambiguous_bars"] for t in trades),
        "stop_first_assumed": sum(t["flags"]["stop_first_assumed"] for t in trades),
        "resolved_by_finer_bars": sum(t["flags"]["resolved_by_finer_bars"] for t in trades),
        "data_gaps_in_trades": sum(t["flags"]["data_gaps"] for t in trades),
        "by_side": by(lambda t: t["side"]), "by_timeframe": by(lambda t: t["timeframe"]),
        "by_symbol": by(lambda t: t["symbol"]), "by_score": by(lambda t: score_bucket(t["score"])),
        "by_risk_decision": by(lambda t: t["risk_decision"]), "by_regime": by(lambda t: t.get("regime")),
        "final_equity": cap + net, "warnings": warnings,
        "significance": ("not tested: no valid significance test is claimed; the bootstrap interval of expectancy_r "
                         "assumes independent trades" + (" and includes 0 - no evidence of an edge" if boot_r and
                                                         boot_r["includes_zero"] else "")),
    }


def decision_summary(decisions: list[dict[str, Any]], skipped: list[dict[str, Any]],
                     trades: list[dict[str, Any]]) -> dict[str, Any]:
    def count(values: Iterable[str]) -> dict[str, int]:
        out: dict[str, int] = {}
        for v in values:
            out[v] = out.get(v, 0) + 1
        return dict(sorted(out.items()))

    return {"decisions": len(decisions),
            "signals": count(d["signal"]["decision"] for d in decisions),
            "risk": count(d["risk"]["decision"] for d in decisions),
            "signal_no_trade_reasons": count(r for d in decisions for r in d["signal"]["reasons"]),
            "risk_block_reasons": count(r for d in decisions for r in d["risk"]["block_reasons"]),
            "trades_taken": len(trades), "skipped": count(s["reason"] for s in skipped)}
