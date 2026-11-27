"""Descriptive market conditions derived from Stage 5 analysis results (no indicator maths here)."""

from typing import Any

STRONG_ADX = 25.0  # ADX at or above this with a trend classification -> STRONG_TREND
ABNORMAL_RVOL = 3.0  # last candle volume >= 3x its 20-candle baseline
VOLATILITY_CHANGE = 1.5  # ATR now / ATR 20 candles ago >= 1.5 (or <= 1/1.5)
VOLATILITY_CHANGE_LOOKBACK = 20
NEAR_LEVEL_ATR = 1.0  # a zone within 1 ATR of the last close counts as "near"

CONDITION_GROUPS: dict[str, tuple[str, ...]] = {
    "trend": ("BULLISH_TREND", "BEARISH_TREND", "SIDEWAYS", "STRONG_TREND", "TIMEFRAMES_ALIGNED",
              "TIMEFRAMES_CONFLICTING"),
    "volatility": ("HIGH_VOLATILITY", "LOW_VOLATILITY", "VOLATILITY_EXPANSION", "VOLATILITY_CONTRACTION"),
    "volume": ("VOLUME_EXPANSION", "VOLUME_CONTRACTION", "ABNORMAL_RELATIVE_VOLUME"),
    "structure": ("RECENT_BREAKOUT_UP", "RECENT_BREAKOUT_DOWN", "NEAR_SUPPORT", "NEAR_RESISTANCE",
                  "CONSOLIDATION", "EXPANDING_RANGE"),
}
ALL_CONDITIONS = frozenset(c for group in CONDITION_GROUPS.values() for c in group)


def nearest_zone_distance_atr(zones: list[dict[str, Any]], atr_percent: float | None) -> float | None:
    """Distance of the nearest zone in ATRs (distance_percent / ATR%)."""
    if not zones or not atr_percent:
        return None
    return min(z["distance_percent"] for z in zones) / atr_percent


def derive_conditions(primary: dict[str, Any], mtf: dict[str, Any], volatility_change: float | None) -> list[dict[str, Any]]:
    """Observed conditions on the primary timeframe plus multi-timeframe agreement.

    Each item: {"condition", "group", "evidence"}. Only facts present in the analysis are used;
    values that are UNSTABLE/INSUFFICIENT in Stage 5 are already excluded from its states.
    """
    out: list[dict[str, Any]] = []

    def add(name: str, evidence: str) -> None:
        group = next(g for g, names in CONDITION_GROUPS.items() if name in names)
        out.append({"condition": name, "group": group, "evidence": evidence})

    trend = primary.get("trend", {})
    cls = trend.get("classification")
    adx = (trend.get("strength") or {}).get("adx")
    if cls in ("BULLISH_TREND", "BEARISH_TREND", "SIDEWAYS"):
        add(cls, f"trend votes {trend.get('votes')} (score {trend.get('score')}); {trend.get('reason')}")
    if cls in ("BULLISH_TREND", "BEARISH_TREND") and adx is not None and adx >= STRONG_ADX:
        add("STRONG_TREND", f"ADX {adx:.1f} >= {STRONG_ADX:g}")
    agreement = mtf.get("agreement")
    if agreement in ("ALIGNED_BULLISH", "ALIGNED_BEARISH"):
        add("TIMEFRAMES_ALIGNED", f"{agreement} across {mtf.get('timeframes_compared')}")
    elif agreement == "CONFLICTING":
        add("TIMEFRAMES_CONFLICTING", f"bullish and bearish timeframes: {mtf.get('trend_by_timeframe')}")

    vol = primary.get("volatility", {})
    if vol.get("state") in ("HIGH_VOLATILITY", "LOW_VOLATILITY"):
        add(vol["state"], f"ATR percentile {vol.get('atr_percentile'):.0f} of the last {vol.get('percentile_lookback_bars')} candles")
    if volatility_change is not None:
        if volatility_change >= VOLATILITY_CHANGE:
            add("VOLATILITY_EXPANSION", f"ATR now / {VOLATILITY_CHANGE_LOOKBACK} candles ago = {volatility_change:.2f}")
        elif volatility_change <= 1 / VOLATILITY_CHANGE:
            add("VOLATILITY_CONTRACTION", f"ATR now / {VOLATILITY_CHANGE_LOOKBACK} candles ago = {volatility_change:.2f}")

    volume = primary.get("volume", {})
    if volume.get("state") in ("VOLUME_EXPANSION", "VOLUME_CONTRACTION"):
        add(volume["state"], f"last 5 / previous 20 candles volume = {volume.get('recent_5_to_previous_20_ratio'):.2f}")
    rvol = volume.get("relative_volume_last_candle")
    if rvol is not None and rvol >= ABNORMAL_RVOL:
        add("ABNORMAL_RELATIVE_VOLUME", f"last candle volume = {rvol:.1f}x its 20-candle average")

    structure = primary.get("structure", {})
    for ev in structure.get("events", []):
        name = "RECENT_BREAKOUT_UP" if ev["type"] == "CLOSE_ABOVE_RECENT_RANGE" else "RECENT_BREAKOUT_DOWN"
        if name not in {c["condition"] for c in out}:
            add(name, f"{ev['type']} at {ev['time']} (range of {ev['range_lookback_bars']} candles)")
    atr_pct = vol.get("atr_percent_of_price")
    for side, name in (("support_zones", "NEAR_SUPPORT"), ("resistance_zones", "NEAR_RESISTANCE")):
        d = nearest_zone_distance_atr(structure.get(side, []), atr_pct)
        if d is not None and d <= NEAR_LEVEL_ATR:
            add(name, f"nearest historical {side.split('_')[0]} zone {d:.2f} ATR away (past reactions, not guaranteed)")
    if (structure.get("consolidation") or {}).get("detected"):
        add("CONSOLIDATION", f"Bollinger bandwidth percentile {structure['consolidation']['bandwidth_percentile']:.0f}, ADX < 20")
    if structure.get("structure") == "EXPANDING":
        add("EXPANDING_RANGE", "higher swing high and lower swing low")
    return out
