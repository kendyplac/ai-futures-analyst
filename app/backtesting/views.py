"""Read side of backtests (Stage 13): runs, one run, metrics, trades, decisions, the equity curve, the rule analysis,
comparisons, verification and the default configuration. Shared by the API and the CLI (identical JSON)."""

from typing import Any

from app.backtesting.config import (
    DEFAULT_EXIT_FRACTIONS,
    DEFAULT_MAX_HOLDING_BARS,
    DEFAULT_SCENARIOS,
    ENGINE_VERSION,
)
from app.backtesting.repository import BacktestRepository
from app.backtesting.service import LIMITATIONS, verify

DISCLAIMER = ("Hypothetical simulation on stored historical data with assumed costs. Historical performance does not "
              "guarantee future results; win rates and scores are not probabilities.")
SEGMENTS = ("in_sample", "validation", "out_of_sample")
# Stage 14.1 (audit 2026-12-02): "out_of_sample" stays the STORED key - it is part of every stored result and run hash
# - but it is only the last, held-out segment of the run's own historical period. Every response that shows a segment
# says so explicitly: a period that has been examined is not independent evidence (only forward data after a strategy
# freeze is out-of-sample; see docs/STRATEGY_RESEARCH.md).
SEGMENT_LABELS = {"in_sample": "training", "validation": "validation",
                  "out_of_sample": "later period (held-out part of the same history) - NOT an independent out-of-sample "
                                   "test"}
SEGMENT_NOTE = ("'out_of_sample' is the stored name of a run's last segment, a holdout of the SAME historical data. Every "
                "stored period has already been examined in research, so none of them is an independent "
                "out-of-sample test; only forward data collected after a strategy freeze is.")


def segment_info(segment: str) -> dict[str, Any]:
    """The honest label of a stored segment key (independent_out_of_sample is always False for history)."""
    return {"segment_label": SEGMENT_LABELS.get(segment, segment), "independent_out_of_sample": False}


class ParamError(ValueError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


def _compact(r: Any) -> dict[str, Any]:
    base = (r.summary or {}).get("base") or {}
    return {"id": r.id, "created_at": r.created_at, "completed_at": r.completed_at, "status": r.status,
            "engine_version": r.engine_version, "start": r.start_at, "end": r.end_at, "symbols": r.symbols,
            "timeframes": r.timeframes, "rules_versions": r.rules_versions, "decisions": r.decisions_count,
            "trades": r.trades_count, "run_hash": r.run_hash, "base_scenario": base, "error": r.error}


def _run(repo: BacktestRepository, run_id: int) -> Any:
    r = repo.get(run_id)
    if r is None:
        return None
    return r


def _check(r: Any, scenario: str | None, segment: str | None) -> tuple[str, str]:
    if r.status != "completed":
        raise ParamError("not_completed", f"run {r.id} is {r.status}: no results")
    scenarios = list((r.result or {}).get("scenarios") or {})
    scenario = scenario or "base"
    if scenario not in scenarios:
        raise ParamError("invalid_parameter", f"unknown scenario {scenario!r}; this run has {scenarios}")
    segs = list(r.result["scenarios"][scenario])
    segment = segment or ("out_of_sample" if "out_of_sample" in segs else segs[0])
    if segment not in segs:
        raise ParamError("invalid_parameter", f"unknown segment {segment!r}; this run has {segs}")
    return scenario, segment


def runs_view(repo: BacktestRepository, *, status: str | None = None, limit: int = 50,
              offset: int = 0) -> dict[str, Any]:
    if status is not None and status not in ("running", "completed", "failed", "interrupted"):
        raise ParamError("invalid_parameter", "status must be running, completed, failed or interrupted")
    if not 1 <= limit <= 200 or not 0 <= offset <= 100_000:
        raise ParamError("invalid_parameter", "limit must be 1..200 and offset 0..100000")
    rows, total = repo.runs(status=status, limit=limit, offset=offset)
    return {"count": len(rows), "total": total, "offset": offset, "limit": limit, "runs": [_compact(r) for r in rows],
            "disclaimer": DISCLAIMER}


def run_view(repo: BacktestRepository, run_id: int) -> dict[str, Any] | None:
    r = _run(repo, run_id)
    if r is None:
        return None
    res = r.result or {}
    return {"run": {**_compact(r), "config": r.config, "config_hash": r.config_hash, "parameters": r.parameters,
                    "data_fingerprint": r.data_fingerprint, "summary": r.summary,
                    "segments": [{**sg, **segment_info(sg["name"])} for sg in res.get("segments") or []],
                    "segment_note": SEGMENT_NOTE, "cost_sensitivity": res.get("cost_sensitivity"),
                    "walk_forward": res.get("walk_forward"), "limitations": res.get("limitations") or LIMITATIONS},
            "disclaimer": DISCLAIMER}


def metrics_view(repo: BacktestRepository, run_id: int, *, scenario: str | None = None,
                 segment: str | None = None) -> dict[str, Any] | None:
    r = _run(repo, run_id)
    if r is None:
        return None
    scenario, segment = _check(r, scenario, segment)
    v = r.result["scenarios"][scenario][segment]
    return {"id": r.id, "scenario": scenario, "scenario_costs": r.config["scenarios"][scenario],
            "segment": segment, **segment_info(segment), "segment_note": SEGMENT_NOTE, "start": v["start"],
            "end": v["end"], "metrics": v["metrics"], "decisions": v["decisions"], "disclaimer": DISCLAIMER}


def trades_view(repo: BacktestRepository, run_id: int, *, scenario: str | None = None, segment: str | None = None,
                limit: int = 100, offset: int = 0) -> dict[str, Any] | None:
    r = _run(repo, run_id)
    if r is None:
        return None
    scenario, segment = _check(r, scenario, segment)
    if not 1 <= limit <= 1000 or not 0 <= offset <= 1_000_000:
        raise ParamError("invalid_parameter", "limit must be 1..1000 and offset >= 0")
    rows, total = repo.trades(run_id, scenario=scenario, segment=segment, limit=limit, offset=offset)
    return {"id": r.id, "scenario": scenario, "segment": segment, **segment_info(segment), "count": len(rows),
            "total": total,
            "offset": offset, "limit": limit, "trades": [t.record for t in rows], "disclaimer": DISCLAIMER}


def decisions_view(repo: BacktestRepository, run_id: int, *, symbol: str | None = None, timeframe: str | None = None,
                   segment: str | None = None, limit: int = 100, offset: int = 0) -> dict[str, Any] | None:
    r = _run(repo, run_id)
    if r is None:
        return None
    if r.status != "completed":
        raise ParamError("not_completed", f"run {r.id} is {r.status}: no results")
    if segment is not None and segment not in SEGMENTS:
        raise ParamError("invalid_parameter", f"segment must be one of {list(SEGMENTS)}")
    if not 1 <= limit <= 1000 or not 0 <= offset <= 1_000_000:
        raise ParamError("invalid_parameter", "limit must be 1..1000 and offset >= 0")
    rows, total = repo.decisions(run_id, symbol=symbol, timeframe=timeframe, segment=segment, limit=limit,
                                 offset=offset)
    return {"id": r.id, "count": len(rows), "total": total, "offset": offset, "limit": limit,
            "decisions": [d.record for d in rows], "disclaimer": DISCLAIMER}


def equity_view(repo: BacktestRepository, run_id: int, *, scenario: str | None = None,
                segment: str | None = None) -> dict[str, Any] | None:
    r = _run(repo, run_id)
    if r is None:
        return None
    scenario, segment = _check(r, scenario, segment)
    v = r.result["scenarios"][scenario][segment]
    return {"id": r.id, "scenario": scenario, "segment": segment, **segment_info(segment),
            "initial_capital": r.config["initial_capital"],
            "curve": v["curve"], "drawdown": v["drawdown"],
            "basis": ("equity = realized cash; mtm_equity (at decisions) adds open positions at the last close; "
                      "drawdowns in the metrics are on mtm_equity"), "disclaimer": DISCLAIMER}


def analysis_view(repo: BacktestRepository, run_id: int) -> dict[str, Any] | None:
    r = _run(repo, run_id)
    if r is None:
        return None
    if r.status != "completed":
        raise ParamError("not_completed", f"run {r.id} is {r.status}: no results")
    res = r.result
    return {"id": r.id, **{k: res.get(k) for k in ("rule_analysis", "threshold_sweep", "shadow_by_timeframe",
                                                   "shadow_by_side", "shadow_by_symbol", "walk_forward",
                                                   "cost_sensitivity")}, "disclaimer": DISCLAIMER}


def compare_view(repo: BacktestRepository, run_ids: list[int], *, scenario: str = "base",
                 segment: str | None = None) -> dict[str, Any]:
    if not 2 <= len(run_ids) <= 10 or len(set(run_ids)) != len(run_ids):
        raise ParamError("invalid_parameter", "give 2..10 distinct run ids")
    rows = []
    for rid in run_ids:
        r = repo.get(rid)
        if r is None:
            raise ParamError("not_found", f"no run {rid}")
        sc, seg = _check(r, scenario, segment)
        m = r.result["scenarios"][sc][seg]["metrics"]
        rows.append({"id": r.id, "scenario": sc, "segment": seg, **segment_info(seg), "start": r.start_at,
                     "end": r.end_at,
                     "symbols": r.symbols, "timeframes": r.timeframes, "rules_versions": r.rules_versions,
                     "config_hash": r.config_hash, **{k: m[k] for k in (
                         "trades", "net_profit", "pnl_before_costs", "return_percent", "expectancy_r",
                         "expectancy_r_bootstrap", "win_rate", "win_rate_ci95", "profit_factor",
                         "max_drawdown_percent", "warnings")}})
    counts = {x["trades"] for x in rows}
    periods = {(x["start"], x["end"]) for x in rows}
    notes = []
    if len(counts) > 1:
        notes.append("the runs have different trade counts: their metrics come from different sample sizes")
    if len(periods) > 1:
        notes.append("the runs cover different periods: market conditions differ, not only the rules")
    notes.append("do not pick a configuration by the highest historical profit: compare out-of-sample results, "
                 "sample sizes and intervals")
    return {"runs": rows, "notes": notes, "disclaimer": DISCLAIMER}


def verify_view(repo: BacktestRepository, run_id: int) -> dict[str, Any] | None:
    r = _run(repo, run_id)
    return None if r is None else verify(repo, r)


def config_view() -> dict[str, Any]:
    from app.risk.engine import RULES_VERSION as RISK
    from app.signals.rules import TIMEFRAME_RULES

    return {"engine_version": ENGINE_VERSION, "rules_versions": {"signals": dict(TIMEFRAME_RULES), "risk": RISK},
            "defaults": {"initial_capital": "10000 (hypothetical)", "risk_percent": "0.5",
                         "max_concurrent_positions": 3, "max_portfolio_exposure_percent": "300",
                         "exit_fractions": list(DEFAULT_EXIT_FRACTIONS),
                         "max_holding_bars": dict(DEFAULT_MAX_HOLDING_BARS), "macro_mode": "unavailable",
                         "ai_mode": "disabled", "step_bars": 1},
            "cost_scenarios": {k: v.as_dict() for k, v in DEFAULT_SCENARIOS.items()},
            "cost_basis": "ASSUMPTIONS in basis points of the fill price; not measured historical execution",
            "execution": {
                "entry": "market order at the open of the bar after the decision (taker + half spread + slippage)",
                "stop": "at the stop price minus stop slippage, or at the open when the price gapped through it",
                "targets": "limit orders filled on a touch at the target price (maker fee), partial exits",
                "same_bar_stop_and_target": "stop first, unless complete 5m bars resolve the order",
                "time_exit": "at the close of the last allowed bar", "end": "at the last close of the period"},
            "limitations": LIMITATIONS, "disclaimer": DISCLAIMER}
