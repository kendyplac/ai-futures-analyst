"""Rule analysis (Stage 13) on counterfactual ("shadow") outcomes: every decision whose levels could be computed is
simulated for ONE base unit, independently of any account, and measured in R. Grouping these outcomes by the rule
that blocked or cautioned a decision asks what the rule did historically - without changing a single rule:

* a block that mostly removed losing setups shows a lower R for the blocked group than for the approved group;
* a threshold sweep re-asks only the score threshold (the other rules held as they were).

The outcomes are not a portfolio (positions overlap, nothing shares capital), small groups are flagged, and no rule
is judged by profit alone - safety rules (macro, stale data, integrity) are reported, never "optimised away".
"""

from typing import Any

from app.backtesting.metrics import MIN_TRADES_ANY, D, bootstrap_mean, wilson

THRESHOLDS = (0, 30, 40, 50, 60, 70, 80)
SAFETY_RULES = {"macro_risk_unknown", "macro_event_risk", "event_risk", "signal_integrity_failed",
                "signal_unverifiable", "market_data_stale", "market_data_unavailable", "market_data_incomplete",
                "entry_unavailable", "atr_unavailable", "stop_invalid", "required_component_missing",
                "required_component_stale", "required_component_error", "position_size_unavailable"}


def _stats(rows: list[dict[str, Any]], scenario: str, *, seed: int, samples: int) -> dict[str, Any]:
    r = [float(D(x["shadow"]["r_net"][scenario])) for x in rows]
    g = [float(D(x["shadow"]["r_gross"])) for x in rows]
    wins = sum(1 for v in r if v > 0)
    return {"n": len(r), "mean_r_net": round(sum(r) / len(r), 6) if r else None,
            "mean_r_before_costs": round(sum(g) / len(g), 6) if g else None,
            "win_rate": round(wins / len(r), 6) if r else None, "win_rate_ci95": wilson(wins, len(r)),
            "mean_r_net_bootstrap": bootstrap_mean(r, samples=samples, seed=seed) if len(r) >= MIN_TRADES_ANY else None,
            "sample_warning": None if len(r) >= MIN_TRADES_ANY else f"only {len(r)} outcomes: no conclusion"}


def rule_analysis(decisions: list[dict[str, Any]], *, scenario: str = "base", seed: int = 13,
                  samples: int = 1000) -> dict[str, Any]:
    rows = [d for d in decisions if (d.get("shadow") or {}).get("status") == "filled"]
    approved = [d for d in rows if d["risk"]["decision"] in ("APPROVED", "REDUCED")]
    groups: dict[str, list[dict[str, Any]]] = {}
    for d in rows:
        codes = {f"signal_block:{r}" for r in d["signal"]["reasons"]}
        codes |= {f"signal_caution:{r}" for r in d["signal"]["cautions"]}
        codes |= {f"risk_block:{r}" for r in (d.get("levels") or {}).get("block_reasons") or []}
        codes |= {f"risk_caution:{r}" for r in d["risk"]["cautions"]}
        for c in codes:
            groups.setdefault(c, []).append(d)
    base = _stats(approved, scenario, seed=seed, samples=samples)
    rules = {}
    for code, members in sorted(groups.items()):
        s = _stats(members, scenario, seed=seed, samples=samples)
        rule = code.split(":", 1)[1]
        s["difference_vs_approved_r"] = (round(s["mean_r_net"] - base["mean_r_net"], 6)
                                         if s["mean_r_net"] is not None and base["mean_r_net"] is not None else None)
        s["safety_rule"] = rule in SAFETY_RULES
        rules[code] = s
    return {"scenario": scenario, "basis": "counterfactual one-unit outcomes in R, independent (not a portfolio)",
            "outcomes": len(rows), "approved": base, "rules": rules,
            "reading": ("a blocking rule whose group has a LOWER mean R than the approved group removed weaker "
                        "setups in this sample; overlapping groups (one decision can carry several rules) and small "
                        "samples make this descriptive, not causal. Safety rules are never removed for profit.")}


def threshold_sweep(decisions: list[dict[str, Any]], *, scenario: str = "base") -> list[dict[str, Any]]:
    """Only the score threshold is varied: decisions whose ONLY signal block is the threshold (or none) and whose
    risk assessment (actual or shadow) has no veto."""
    rows = [d for d in decisions if (d.get("shadow") or {}).get("status") == "filled"
            and set(d["signal"]["reasons"]) <= {"score_below_threshold"}
            and not (d.get("levels") or {}).get("block_reasons")]
    out = []
    for t in THRESHOLDS:
        sel = [d for d in rows if abs(d["signal"]["score"] or 0) >= t]
        r = [float(D(d["shadow"]["r_net"][scenario])) for d in sel]
        wins = sum(1 for v in r if v > 0)
        out.append({"min_abs_score": t, "n": len(r), "mean_r_net": round(sum(r) / len(r), 6) if r else None,
                    "win_rate": round(wins / len(r), 6) if r else None, "win_rate_ci95": wilson(wins, len(r)),
                    "sample_warning": None if len(r) >= MIN_TRADES_ANY else "fewer than 30 outcomes"})
    return out


def by_dimension(decisions: list[dict[str, Any]], key: Any, *, scenario: str = "base") -> dict[str, Any]:
    groups: dict[str, list[float]] = {}
    for d in decisions:
        if (d.get("shadow") or {}).get("status") == "filled":
            groups.setdefault(str(key(d)), []).append(float(D(d["shadow"]["r_net"][scenario])))
    return {k: {"n": len(v), "mean_r_net": round(sum(v) / len(v), 6), "win_rate": round(sum(1 for x in v if x > 0)
                                                                                         / len(v), 6)}
            for k, v in sorted(groups.items())}
