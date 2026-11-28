"""Transparent attention score for scanner candidates.

The score orders instruments by how pronounced their DESCRIPTIVE conditions are. It is NOT a
probability of success, NOT a prediction accuracy and NOT a profitability measure.

score = 100 * sum(weight_i * component_i) / sum(weight_i) * quality_factor
(computed with normalised weight shares, so weight magnitudes cannot overflow)
with every component in [0, 1] and quality_factor in (0, 1] (data problems can only lower it).
"""

import math
from typing import Any

COMPONENTS = ("trend_strength", "trend_consistency", "timeframe_agreement", "relative_volume", "volatility", "structure")

# Quality penalties (multiplicative, never > 1).
PENALTIES = {
    "UNSTABLE_INDICATORS": 0.8,  # some primary-timeframe indicators not converged
    "MISSING_CANDLES": 0.8,  # gaps in the primary timeframe (analysis restarted after the gap)
    "PARTIAL_HISTORY": 0.9,  # fewer candles than needed for every indicator to converge
    "OTHER_TIMEFRAME_STALE": 0.9,  # per stale non-primary timeframe
    "OTHER_TIMEFRAME_UNUSABLE": 0.9,  # per non-primary timeframe without a usable trend
    "INVALID_INPUT": 0.8,  # a component input was NaN / infinite and was treated as missing
}

# Every other Stage 5 data-quality warning on the primary timeframe, with an explicit policy.
# Known-harmless ones are 1.0 (they describe data that was already removed or is not scored).
# A code that is NOT in this table is penalised with UNKNOWN_WARNING_PENALTY: an unrecognised
# warning can never leave the score unchanged by accident.
WARNING_PENALTIES = {
    "INDICATOR_NOT_CONVERGED": None,  # handled above (UNSTABLE_INDICATORS)
    "MISSING_CANDLES": None,
    "PARTIAL_HISTORY": None,
    "DUPLICATE_CANDLES": 0.95,
    "INVALID_CANDLES": 0.9,
    "MISALIGNED_CANDLES": 0.9,
    "CANDLES_IN_FUTURE": 0.8,
    "ZERO_VOLUME_CANDLES": 0.9,
    "PROVISIONAL_CANDLE_INCLUDED": 0.9,
    "UNCLOSED_LAST_CANDLE": 0.8,
    "STALE_DATA": 0.8,
    "VOLUME_BASELINE_ZERO": 0.95,
    "UNCLOSED_CANDLES_EXCLUDED": 1.0,  # the open candle was removed before analysis
    "RSI_UNDEFINED": 1.0,  # RSI is not a score input
    "VWAP_UNDEFINED": 1.0,  # VWAP is not a score input
}
UNKNOWN_WARNING_PENALTY = 0.9


def _finite(x: Any) -> float | None:
    """A real finite number, or None (None, NaN, +-inf, bool and non-numbers are all 'missing')."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    return float(x) if math.isfinite(x) else None


def _clamp(x: float) -> float:
    """Clamp to [0, 1]; a non-finite value maps to 0 (never to the maximum)."""
    v = _finite(x)
    return 0.0 if v is None else max(0.0, min(1.0, v))


def validate_weights(weights: Any) -> dict[str, float]:
    """Every component weight present, finite, >= 0, and not all zero; ValueError otherwise.

    Also used by the settings validator, so any weights the configuration accepts can be scored.
    Their magnitude does not matter (only proportions do): see normalised_weights.
    """
    if not isinstance(weights, dict):
        raise ValueError("weights must be a mapping of component -> weight")
    unknown = set(weights) - set(COMPONENTS)
    missing = [k for k in COMPONENTS if k not in weights]
    if unknown or missing:
        raise ValueError(f"weights must cover exactly {list(COMPONENTS)} (unknown {sorted(unknown)}, missing {missing})")
    out = {}
    for k in COMPONENTS:
        w = _finite(weights[k])
        if w is None or w < 0:
            raise ValueError(f"weight {k} must be a finite number >= 0")
        out[k] = w
    if max(out.values()) <= 0:
        raise ValueError("weights must not all be zero")
    return out


def normalised_weights(weights: dict[str, float]) -> dict[str, float]:
    """Validated weights as shares that sum to 1.

    Each weight is first divided by the largest one (so every value is in [0, 1]) and only then
    summed: no intermediate value can overflow, even for weights near the float maximum (1e308).
    """
    w = validate_weights(weights)
    top = max(w.values())
    scaled = {k: v / top for k, v in w.items()}  # in [0, 1]; the largest is exactly 1
    total = sum(scaled.values())  # in [1, len(COMPONENTS)]
    return {k: v / total for k, v in scaled.items()}


def score_instrument(primary: dict[str, Any], mtf: dict[str, Any], conditions: list[dict[str, Any]],
                     weights: dict[str, float], other_timeframes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    weights = validate_weights(weights)
    shares = normalised_weights(weights)  # overflow-free: only the proportions of the weights matter
    trend = primary.get("trend") or {}
    cls = trend.get("classification")
    directional = cls in ("BULLISH_TREND", "BEARISH_TREND")
    adx_raw = (trend.get("strength") or {}).get("adx")
    vol = primary.get("volatility") or {}
    volume = primary.get("volume") or {}
    names = {c["condition"] for c in conditions}
    invalid: list[str] = []  # inputs that were present but not finite numbers

    def num(name: str, raw: Any) -> float | None:
        v = _finite(raw)
        if v is None and raw is not None:
            invalid.append(name)
        return v

    adx = num("adx", adx_raw)
    comp: dict[str, tuple[float, str]] = {}
    if directional and adx is not None:
        comp["trend_strength"] = (_clamp((adx - 20) / 30), f"ADX {adx:.1f}: (ADX-20)/30 clamped to 0..1")
    else:
        comp["trend_strength"] = (0.0, "no directional trend on the primary timeframe" if not directional
                                  else "ADX unavailable")
    tscore = num("trend_score", trend.get("score"))
    if directional and tscore is not None:
        comp["trend_consistency"] = (_clamp(abs(tscore) / 3), f"|trend vote score| {abs(tscore):g} of 3, clamped to 0..1")
    else:
        comp["trend_consistency"] = (0.0, "no directional trend")
    agreement = mtf.get("agreement")
    comp["timeframe_agreement"] = (
        {"ALIGNED_BULLISH": 1.0, "ALIGNED_BEARISH": 1.0, "MIXED": 0.25}.get(agreement, 0.0),
        f"multi-timeframe state {agreement} (aligned trend 1.0, mixed 0.25, sideways/conflicting/insufficient 0)",
    )
    ratio = num("volume_ratio", volume.get("recent_5_to_previous_20_ratio"))
    comp["relative_volume"] = (
        (_clamp((ratio - 1) / 2), f"recent/baseline volume {ratio:.2f}: (ratio-1)/2 clamped") if ratio is not None
        else (0.0, "volume ratio unavailable")
    )
    pct = num("atr_percentile", vol.get("atr_percentile"))
    comp["volatility"] = (
        (_clamp(abs(pct - 50) / 50), f"ATR percentile {pct:.0f}: distance from the median, |p-50|/50 clamped")
        if pct is not None else (0.0, "volatility percentile unavailable")
    )
    if names & {"RECENT_BREAKOUT_UP", "RECENT_BREAKOUT_DOWN"}:
        comp["structure"] = (1.0, "recent close outside the 20-candle range")
    else:
        dists = []
        atr_pct = num("atr_percent_of_price", vol.get("atr_percent_of_price"))
        for side in ("support_zones", "resistance_zones"):
            zones = (primary.get("structure") or {}).get(side) or []
            if zones and atr_pct is not None and atr_pct > 0:
                zd = [d for d in (num("zone_distance", z.get("distance_percent")) for z in zones) if d is not None]
                if zd:
                    dists.append(max(0.0, min(zd)) / atr_pct)  # a negative distance is treated as "at the zone"
        near = min(dists) if dists else None
        if near is not None and near <= 1.0:
            comp["structure"] = (_clamp(1.0 - near), f"nearest historical zone {near:.2f} ATR away: 1 - distance")
        elif "CONSOLIDATION" in names:
            comp["structure"] = (0.5, "consolidation detected")
        else:
            comp["structure"] = (0.0, "no breakout, consolidation or nearby zone")

    components = {}
    raw = 0.0
    for k in COMPONENTS:
        value, why = comp[k]
        value = _clamp(value)  # every component is in [0, 1], whatever produced it
        points = 100 * shares[k] * value  # shares sum to 1 -> raw in [0, 100]
        raw += points  # summed unrounded: the total stays within [0, 100]
        components[k] = {"value": round(value, 6), "weight": weights[k], "points": round(points, 4),
                         "explanation": why}

    factor, reasons = 1.0, []
    codes = {w.get("code") for w in primary.get("warnings", []) if isinstance(w, dict)}
    if "INDICATOR_NOT_CONVERGED" in codes:
        factor *= PENALTIES["UNSTABLE_INDICATORS"]; reasons.append("UNSTABLE_INDICATORS")
    if "MISSING_CANDLES" in codes:
        factor *= PENALTIES["MISSING_CANDLES"]; reasons.append("MISSING_CANDLES")
    if "PARTIAL_HISTORY" in codes:
        factor *= PENALTIES["PARTIAL_HISTORY"]; reasons.append("PARTIAL_HISTORY")
    for code in sorted(c for c in codes if c is not None):
        if code in WARNING_PENALTIES:
            policy, label = WARNING_PENALTIES[code], code
            if policy is None:
                continue  # already applied above
        else:
            policy, label = UNKNOWN_WARNING_PENALTY, f"UNRECOGNISED_WARNING:{code}"
        if policy < 1.0:
            factor *= policy
            reasons.append(label)
    if invalid:
        factor *= PENALTIES["INVALID_INPUT"]; reasons.append(f"INVALID_INPUT:{','.join(sorted(set(invalid)))}")
    for tf, r in other_timeframes.items():
        if (r.get("freshness") or {}).get("status") == "STALE":
            factor *= PENALTIES["OTHER_TIMEFRAME_STALE"]; reasons.append(f"OTHER_TIMEFRAME_STALE:{tf}")
        elif (r.get("trend") or {}).get("classification") not in ("BULLISH_TREND", "BEARISH_TREND", "SIDEWAYS"):
            factor *= PENALTIES["OTHER_TIMEFRAME_UNUSABLE"]; reasons.append(f"OTHER_TIMEFRAME_UNUSABLE:{tf}")
    score = raw * factor
    if not math.isfinite(score) or not 0.0 <= score <= 100.0 + 1e-9:  # cannot happen after clamping; never emit it
        raise ValueError(f"score out of range: {score!r}")
    return {
        "score": round(min(score, 100.0), 2),
        "score_before_quality": round(raw, 2),
        "quality_factor": round(factor, 4),
        "quality_penalties": reasons,
        "components": components,
        "formula": "100 * sum(weight * component) / sum(weights) * quality_factor",
        "meaning": "attention ranking of descriptive conditions; NOT a probability of profit or a prediction",
    }
