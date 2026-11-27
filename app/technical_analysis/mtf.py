"""Multi-timeframe comparison (descriptive only)."""

from typing import Any

from app.market_data.timeframes import Timeframe

_DIRECTION = {"BULLISH_TREND": 1, "BEARISH_TREND": -1, "SIDEWAYS": 0}
NOTE = ("Agreement between timeframes describes the current state of past data; it is not "
        "evidence of future price movement.")


def compare_timeframes(per_tf: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Compare trend classifications and volatility across the analysed timeframes.

    * agreement: ALIGNED_BULLISH / ALIGNED_BEARISH / ALIGNED_SIDEWAYS when every usable timeframe
      has the same classification; CONFLICTING when both bullish and bearish appear; MIXED otherwise
      (e.g. trend on some, sideways on others); INSUFFICIENT_DATA with fewer than two usable timeframes.
      STALE timeframes and those without a trend classification are excluded (see excluded_reasons).
    * volatility: annualized realized volatility of the shortest vs the longest usable timeframe
      (ratio > 1.25 -> SHORT_TERM_ELEVATED, < 0.8 -> SHORT_TERM_SUBDUED, else SIMILAR).
    """
    order = sorted(per_tf, key=lambda tf: Timeframe(tf).seconds)
    trends = {tf: per_tf[tf].get("trend", {}).get("classification") for tf in order}
    reasons: dict[str, str] = {}
    for tf in order:
        if trends[tf] not in _DIRECTION:
            reasons[tf] = trends[tf] or per_tf[tf].get("status") or "NO_RESULT"
        elif (per_tf[tf].get("freshness") or {}).get("status") == "STALE":
            reasons[tf] = "STALE_DATA"  # an old state must not be compared with a current one
    usable = {tf: c for tf, c in trends.items() if tf not in reasons}
    excluded = list(reasons)
    dirs = set(usable.values())
    if len(usable) < 2:
        agreement = "INSUFFICIENT_DATA"
    elif len(dirs) == 1:
        agreement = {"BULLISH_TREND": "ALIGNED_BULLISH", "BEARISH_TREND": "ALIGNED_BEARISH",
                     "SIDEWAYS": "ALIGNED_SIDEWAYS"}[dirs.pop()]
    elif {"BULLISH_TREND", "BEARISH_TREND"} <= dirs:
        agreement = "CONFLICTING"
    else:
        agreement = "MIXED"

    vols = {tf: per_tf[tf].get("volatility", {}).get("realized_volatility_annualized") for tf in usable}
    vols = {tf: v for tf, v in vols.items() if v is not None}
    vol_cmp: dict[str, Any] = {"state": "INSUFFICIENT_DATA", "annualized_by_timeframe": vols}
    if len(vols) >= 2:
        short_tf, long_tf = min(vols, key=lambda x: Timeframe(x).seconds), max(vols, key=lambda x: Timeframe(x).seconds)
        ratio = vols[short_tf] / vols[long_tf] if vols[long_tf] > 0 else None
        vol_cmp.update(
            short_timeframe=short_tf, long_timeframe=long_tf, ratio=ratio,
            state=("INSUFFICIENT_DATA" if ratio is None else "SHORT_TERM_ELEVATED" if ratio > 1.25
                   else "SHORT_TERM_SUBDUED" if ratio < 0.8 else "SIMILAR"),
        )
    return {
        "trend_by_timeframe": trends,
        "agreement": agreement,
        "timeframes_compared": list(usable),
        "timeframes_excluded": excluded,
        "excluded_reasons": reasons,
        "volatility_comparison": vol_cmp,
        "note": NOTE,
    }
