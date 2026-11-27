"""Descriptive market structure: swing points, trend structure, consolidation, zones, events.

Everything here DESCRIBES the past. Zones are areas where price reacted before; they are not
guaranteed to hold. Breakouts are reported as events, not as trade signals.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from app.technical_analysis.indicators import percentile_rank

PIVOT_LOOKBACK = 3  # bars on each side that a swing high/low must exceed
RANGE_LOOKBACK = 20  # bars defining the "recent range" for breakout events
CONSOLIDATION_BANDWIDTH_PCTL = 20.0  # bandwidth at or below this percentile ...
CONSOLIDATION_ADX_MAX = 20.0  # ... with ADX below this => consolidation
ZONE_ATR_TOLERANCE = 0.5  # pivots closer than this many ATRs belong to one zone
MAX_ZONES_PER_SIDE = 3


@dataclass(frozen=True, slots=True)
class Pivot:
    index: int
    time: datetime
    price: float
    kind: str  # "high" | "low"


def find_pivots(
    high: Sequence[float], low: Sequence[float], times: Sequence[datetime], k: int = PIVOT_LOOKBACK
) -> list[Pivot]:
    """Confirmed fractal pivots: a swing high is higher than the k bars before it and not lower
    than the k bars after it (mirror for lows). The last k bars can never be confirmed pivots."""
    pivots: list[Pivot] = []
    for i in range(k, len(high) - k):
        if high[i] > max(high[i - k : i]) and high[i] >= max(high[i + 1 : i + k + 1]):
            pivots.append(Pivot(i, times[i], high[i], "high"))
        if low[i] < min(low[i - k : i]) and low[i] <= min(low[i + 1 : i + k + 1]):
            pivots.append(Pivot(i, times[i], low[i], "low"))
    return pivots


def _compare(prev: float, last: float, tol: float, up: str, down: str) -> str:
    if last > prev + tol:
        return up
    if last < prev - tol:
        return down
    return "EQUAL"


def swing_structure(pivots: Sequence[Pivot], tolerance: float) -> dict:
    """Compare the last two swing highs and the last two swing lows.

    HIGHER_HIGHS + HIGHER_LOWS -> UPTREND; LOWER_HIGHS + LOWER_LOWS -> DOWNTREND;
    LOWER_HIGHS + HIGHER_LOWS -> CONTRACTING; HIGHER_HIGHS + LOWER_LOWS -> EXPANDING;
    anything involving EQUAL -> RANGE. Fewer than two of either -> INSUFFICIENT_DATA.
    """
    highs = [p for p in pivots if p.kind == "high"]
    lows = [p for p in pivots if p.kind == "low"]
    result = {
        "swing_highs": [{"time": p.time, "price": p.price} for p in highs[-3:]],
        "swing_lows": [{"time": p.time, "price": p.price} for p in lows[-3:]],
        "highs": None,
        "lows": None,
        "structure": "INSUFFICIENT_DATA",
    }
    if len(highs) < 2 or len(lows) < 2:
        return result
    h = _compare(highs[-2].price, highs[-1].price, tolerance, "HIGHER_HIGHS", "LOWER_HIGHS")
    lo = _compare(lows[-2].price, lows[-1].price, tolerance, "HIGHER_LOWS", "LOWER_LOWS")
    structure = {
        ("HIGHER_HIGHS", "HIGHER_LOWS"): "UPTREND",
        ("LOWER_HIGHS", "LOWER_LOWS"): "DOWNTREND",
        ("LOWER_HIGHS", "HIGHER_LOWS"): "CONTRACTING",
        ("HIGHER_HIGHS", "LOWER_LOWS"): "EXPANDING",
    }.get((h, lo), "RANGE")
    result.update(highs=h if h != "EQUAL" else "EQUAL_HIGHS", lows=lo if lo != "EQUAL" else "EQUAL_LOWS",
                  structure=structure)
    return result


def zones(pivots: Sequence[Pivot], last_close: float, atr_value: float | None) -> dict:
    """Cluster pivot prices into historical reaction zones.

    Pivots (highs and lows together) are sorted by price; a pivot joins the current zone while it
    is within 2 * tolerance of the zone's LOWEST price (tolerance = ZONE_ATR_TOLERANCE * ATR, or
    0.25% of price if ATR is unknown), so a zone is never wider than 1 ATR (no chaining). A zone
    spans the min..max of its pivots. Zones entirely below the last close are support, entirely above
    are resistance; a zone containing the close is reported as "at_price". Ranked by number of
    touches, then by recency; at most MAX_ZONES_PER_SIDE per side, nearest first.
    """
    tol = ZONE_ATR_TOLERANCE * atr_value if atr_value else 0.0025 * last_close
    clusters: list[list[Pivot]] = []
    for p in sorted(pivots, key=lambda p: p.price):
        if clusters and p.price - clusters[-1][0].price <= 2 * tol:
            clusters[-1].append(p)
        else:
            clusters.append([p])
    support, resistance, at_price = [], [], []
    for c in clusters:
        lo, hi = min(p.price for p in c), max(p.price for p in c)
        zone = {
            "low": lo,
            "high": hi,
            "touches": len(c),
            "last_touch": max(p.time for p in c),
            "distance_percent": None,
        }
        if hi < last_close:
            zone["distance_percent"] = 100.0 * (last_close - hi) / last_close
            support.append(zone)
        elif lo > last_close:
            zone["distance_percent"] = 100.0 * (lo - last_close) / last_close
            resistance.append(zone)
        else:
            zone["distance_percent"] = 0.0
            at_price.append(zone)

    def pick(items: list[dict]) -> list[dict]:
        ranked = sorted(items, key=lambda z: (-z["touches"], -z["last_touch"].timestamp()))[:MAX_ZONES_PER_SIDE]
        return sorted(ranked, key=lambda z: z["distance_percent"])

    return {"support": pick(support), "resistance": pick(resistance), "at_price": pick(at_price),
            "tolerance": tol}


def consolidation(bandwidth: Sequence[float | None], adx_value: float | None, lookback: int = 120) -> dict:
    """Consolidation = Bollinger bandwidth in the lowest CONSOLIDATION_BANDWIDTH_PCTL percent of
    its last ``lookback`` values AND ADX below CONSOLIDATION_ADX_MAX."""
    history = [b for b in bandwidth[-lookback:] if b is not None]
    current = bandwidth[-1] if bandwidth else None
    if current is None or len(history) < 30 or adx_value is None:
        return {"detected": None, "status": "INSUFFICIENT_DATA", "bandwidth_percentile": None}
    pct = percentile_rank(history, current)
    detected = pct <= CONSOLIDATION_BANDWIDTH_PCTL and adx_value < CONSOLIDATION_ADX_MAX
    return {"detected": detected, "status": "OK", "bandwidth_percentile": pct, "adx": adx_value}


def breakout_events(
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    times: Sequence[datetime],
    rvol: Sequence[float | None],
    lookback: int = RANGE_LOOKBACK,
    recent: int = 3,
) -> list[dict]:
    """Descriptive events in the last ``recent`` closed bars: a close above the highest high (or
    below the lowest low) of the ``lookback`` bars BEFORE it. ``volume_above_average`` is true
    when that bar's relative volume >= 1.5. These are observations, not trade signals."""
    events = []
    for i in range(max(lookback, len(close) - recent), len(close)):
        prior_high = max(high[i - lookback : i])
        prior_low = min(low[i - lookback : i])
        kind = None
        if close[i] > prior_high:
            kind, level = "CLOSE_ABOVE_RECENT_RANGE", prior_high
        elif close[i] < prior_low:
            kind, level = "CLOSE_BELOW_RECENT_RANGE", prior_low
        if kind:
            rv = rvol[i] if i < len(rvol) else None
            events.append({
                "type": kind,
                "time": times[i],
                "close": close[i],
                "range_level": level,
                "range_lookback_bars": lookback,
                "relative_volume": rv,
                "volume_above_average": None if rv is None else rv >= 1.5,
            })
    return events
