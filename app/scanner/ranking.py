"""Transparent attention score for scanner candidates.

The score orders instruments by how pronounced their DESCRIPTIVE conditions are. It is NOT a
probability of success, NOT a prediction accuracy and NOT a profitability measure.

score = 100 * sum(weight_i * component_i) / sum(weight_i) * quality_factor
with every component in [0, 1] and quality_factor in (0, 1] (data problems can only lower it).
"""

from typing import Any

COMPONENTS = ("trend_strength", "trend_consistency", "timeframe_agreement", "relative_volume", "volatility", "structure")

# Quality penalties (multiplicative, never > 1).
PENALTIES = {
    "UNSTABLE_INDICATORS": 0.8,  # some primary-timeframe indicators not converged
    "MISSING_CANDLES": 0.8,  # gaps in the primary timeframe (analysis restarted after the gap)
    "PARTIAL_HISTORY": 0.9,  # fewer candles than needed for every indicator to converge
    "OTHER_TIMEFRAME_STALE": 0.9,  # per stale non-primary timeframe
    "OTHER_TIMEFRAME_UNUSABLE": 0.9,  # per non-primary timeframe without a usable trend
}


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def score_instrument(primary: dict[str, Any], mtf: dict[str, Any], conditions: list[dict[str, Any]],
                     weights: dict[str, float], other_timeframes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    trend = primary.get("trend", {})
    cls = trend.get("classification")
    directional = cls in ("BULLISH_TREND", "BEARISH_TREND")
    adx = (trend.get("strength") or {}).get("adx")
    vol = primary.get("volatility", {})
    volume = primary.get("volume", {})
    names = {c["condition"] for c in conditions}

    comp: dict[str, tuple[float, str]] = {}
    if directional and adx is not None:
        comp["trend_strength"] = (_clamp((adx - 20) / 30), f"ADX {adx:.1f}: (ADX-20)/30 clamped to 0..1")
    else:
        comp["trend_strength"] = (0.0, "no directional trend on the primary timeframe")
    if directional and trend.get("score") is not None:
        comp["trend_consistency"] = (abs(trend["score"]) / 3, f"|trend vote score| {abs(trend['score'])} of 3")
    else:
        comp["trend_consistency"] = (0.0, "no directional trend")
    agreement = mtf.get("agreement")
    comp["timeframe_agreement"] = (
        {"ALIGNED_BULLISH": 1.0, "ALIGNED_BEARISH": 1.0, "MIXED": 0.25}.get(agreement, 0.0),
        f"multi-timeframe state {agreement} (aligned trend 1.0, mixed 0.25, sideways/conflicting/insufficient 0)",
    )
    ratio = volume.get("recent_5_to_previous_20_ratio")
    comp["relative_volume"] = (
        (_clamp((ratio - 1) / 2), f"recent/baseline volume {ratio:.2f}: (ratio-1)/2 clamped") if ratio is not None
        else (0.0, "volume ratio unavailable")
    )
    pct = vol.get("atr_percentile")
    comp["volatility"] = (
        (abs(pct - 50) / 50, f"ATR percentile {pct:.0f}: distance from the median, |p-50|/50") if pct is not None
        else (0.0, "volatility percentile unavailable")
    )
    if names & {"RECENT_BREAKOUT_UP", "RECENT_BREAKOUT_DOWN"}:
        comp["structure"] = (1.0, "recent close outside the 20-candle range")
    else:
        dists = []
        for side in ("support_zones", "resistance_zones"):
            zones = (primary.get("structure") or {}).get(side, [])
            atr_pct = vol.get("atr_percent_of_price")
            if zones and atr_pct:
                dists.append(min(z["distance_percent"] for z in zones) / atr_pct)
        near = min(dists) if dists else None
        if near is not None and near <= 1.0:
            comp["structure"] = (1.0 - near, f"nearest historical zone {near:.2f} ATR away: 1 - distance")
        elif "CONSOLIDATION" in names:
            comp["structure"] = (0.5, "consolidation detected")
        else:
            comp["structure"] = (0.0, "no breakout, consolidation or nearby zone")

    total_w = sum(weights[k] for k in COMPONENTS)
    components = {}
    for k in COMPONENTS:
        value, why = comp[k]
        components[k] = {"value": round(value, 6), "weight": weights[k],
                         "points": round(100 * weights[k] * value / total_w, 4), "explanation": why}
    raw = sum(c["points"] for c in components.values())

    factor, reasons = 1.0, []
    codes = {w["code"] for w in primary.get("warnings", [])}
    if "INDICATOR_NOT_CONVERGED" in codes:
        factor *= PENALTIES["UNSTABLE_INDICATORS"]; reasons.append("UNSTABLE_INDICATORS")
    if "MISSING_CANDLES" in codes:
        factor *= PENALTIES["MISSING_CANDLES"]; reasons.append("MISSING_CANDLES")
    if "PARTIAL_HISTORY" in codes:
        factor *= PENALTIES["PARTIAL_HISTORY"]; reasons.append("PARTIAL_HISTORY")
    for tf, r in other_timeframes.items():
        if (r.get("freshness") or {}).get("status") == "STALE":
            factor *= PENALTIES["OTHER_TIMEFRAME_STALE"]; reasons.append(f"OTHER_TIMEFRAME_STALE:{tf}")
        elif (r.get("trend") or {}).get("classification") not in ("BULLISH_TREND", "BEARISH_TREND", "SIDEWAYS"):
            factor *= PENALTIES["OTHER_TIMEFRAME_UNUSABLE"]; reasons.append(f"OTHER_TIMEFRAME_UNUSABLE:{tf}")
    return {
        "score": round(raw * factor, 2),
        "score_before_quality": round(raw, 2),
        "quality_factor": round(factor, 4),
        "quality_penalties": reasons,
        "components": components,
        "formula": "100 * sum(weight * component) / sum(weights) * quality_factor",
        "meaning": "attention ranking of descriptive conditions; NOT a probability of profit or a prediction",
    }
