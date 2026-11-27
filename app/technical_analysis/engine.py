"""Read-only analysis engine: candles -> structured, descriptive analysis (no signals).

The engine only READS candles (through ``CandleRepository``) and never writes anything.
All classifications are descriptive states of past data, not trade recommendations.
"""

import logging
import math
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe
from app.technical_analysis import indicators as ind
from app.technical_analysis import structure as st
from app.technical_analysis.mtf import compare_timeframes
from app.technical_analysis.series import CandleSeries, DataWarning, build_series

logger = logging.getLogger(__name__)

DEFAULT_CANDLES = 1000  # enough for every indicator to converge (EMA 200 needs 661)
MIN_CANDLES = 30  # below this nothing meaningful can be computed
ADX_TRENDING = 20.0
VOLATILITY_HIGH_PCTL, VOLATILITY_LOW_PCTL = 80.0, 20.0
VOLATILITY_LOOKBACK = 100
VOLUME_EXPANSION, VOLUME_CONTRACTION = 1.5, 1 / 1.5
SECONDS_PER_YEAR = 365 * 24 * 3600  # crypto trades continuously

DISCLAIMER = (
    "Descriptive analysis of historical market data only. Classifications such as "
    "BULLISH_TREND describe past price behaviour; they are not trading signals, forecasts or "
    "recommendations, and agreement between timeframes does not imply future price movement."
)


def _clean(x: float | None) -> float | None:
    return x if x is not None and math.isfinite(x) else None


def _indicator(series: Sequence[float | None], name: str, available: int) -> dict[str, Any]:
    """Latest value with an honest status.

    INSUFFICIENT_DATA: still in warm-up (no value). UNDEFINED: mathematically undefined.
    UNSTABLE: defined, but the start-up seed still weighs > 1% - the value depends on where the
    window starts, so it must not be relied on (and is not used for classification). OK: converged.
    """
    needed = ind.WARMUP[name] + 1
    out = {"value": None, "required_candles": needed, "converged_candles": ind.converged_candles(name),
           "available_candles": available}
    value = _clean(ind.last_defined(series))
    if available < needed:
        return {**out, "status": "INSUFFICIENT_DATA"}
    if value is None:
        return {**out, "status": "UNDEFINED"}
    sw = ind.seed_weight(name, available)
    status = "UNSTABLE" if sw is not None and sw > ind.CONVERGENCE_TOLERANCE else "OK"
    return {**out, "value": value, "status": status, "seed_weight": sw}


def _usable(item: dict[str, Any]) -> float | None:
    """Value only if converged (OK); classifications never use warm-up or unstable values."""
    return item["value"] if item.get("status") == "OK" else None


def classify_trend(close: float, ema20: float | None, ema50: float | None, ema200: float | None,
                   adx_value: float | None, structure: str) -> dict[str, Any]:
    """Transparent vote, each in {-1, 0, +1}:

    * ema_alignment: EMA20 > EMA50 > EMA200 (+1) / reverse (-1); EMA20 vs EMA50 if EMA200 is missing
    * price_vs_long_ema: close above/below EMA200 (EMA50 if EMA200 is missing)
    * swing_structure: UPTREND (+1) / DOWNTREND (-1)

    score >= +2 -> BULLISH_TREND, <= -2 -> BEARISH_TREND, otherwise SIDEWAYS. If ADX is known and
    below 20 the trend is too weak to call -> SIDEWAYS. Without EMA50 -> INSUFFICIENT_DATA.
    """
    if ema50 is None or ema20 is None:
        return {"classification": "INSUFFICIENT_DATA", "score": None, "votes": {},
                "reason": "EMA 20/50 not available (needs at least 50 candles)"}
    votes: dict[str, int] = {}
    if ema200 is not None:
        votes["ema_alignment"] = 1 if ema20 > ema50 > ema200 else -1 if ema20 < ema50 < ema200 else 0
        ref = ema200
    else:
        votes["ema_alignment"] = 1 if ema20 > ema50 else -1 if ema20 < ema50 else 0
        ref = ema50
    votes["price_vs_long_ema"] = 1 if close > ref else -1 if close < ref else 0
    votes["swing_structure"] = {"UPTREND": 1, "DOWNTREND": -1}.get(structure, 0)
    score = sum(votes.values())
    if adx_value is not None and adx_value < ADX_TRENDING:
        cls, reason = "SIDEWAYS", f"ADX {adx_value:.1f} < {ADX_TRENDING:g}: no strong directional movement"
    elif score >= 2:
        cls, reason = "BULLISH_TREND", "majority of trend votes positive"
    elif score <= -2:
        cls, reason = "BEARISH_TREND", "majority of trend votes negative"
    else:
        cls, reason = "SIDEWAYS", "trend votes are mixed"
    return {"classification": cls, "score": score, "votes": votes, "reason": reason,
            "long_ema_used": "ema_200" if ema200 is not None else "ema_50"}


def _adx_category(value: float | None) -> str | None:
    if value is None:
        return None
    if value < 20:
        return "WEAK_OR_ABSENT"
    if value < 25:
        return "DEVELOPING"
    if value < 50:
        return "STRONG"
    return "VERY_STRONG"


class AnalysisEngine:
    def __init__(self, repository: CandleRepository, clock: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self._repo = repository
        self._clock = clock

    # ---------------------------------------------------------------------- public

    def analyze(
        self,
        exchange: str,
        symbol: str,
        timeframes: Sequence[Timeframe],
        *,
        candles: int = DEFAULT_CANDLES,
        include_provisional: bool = False,
    ) -> dict[str, Any]:
        now = self._clock()
        per_tf: dict[str, dict[str, Any]] = {}
        sources: set[str] = set()
        for tf in timeframes:
            try:
                rows = self._repo.get_candles(exchange, symbol, tf, limit=candles,
                                              include_provisional=include_provisional)
                series = build_series(rows, tf, include_provisional=include_provisional, now=now)
                sources |= series.sources
                per_tf[tf.value] = analyze_series(series, now)
            except Exception as exc:  # noqa: BLE001 - report, never crash the whole response
                logger.exception("Analysis failed for %s %s %s", exchange, symbol, tf.value)
                per_tf[tf.value] = {"timeframe": tf.value, "status": "ERROR",
                                    "error": f"calculation error: {type(exc).__name__}"}
        statuses = {r["status"] for r in per_tf.values()}
        if statuses <= {"OK"}:
            overall = "OK"
        elif statuses <= {"NO_DATA", "INSUFFICIENT_DATA", "ERROR"}:
            overall = "ERROR" if "ERROR" in statuses else "INSUFFICIENT_DATA"
        else:
            overall = "PARTIAL"
        warnings = [
            {"timeframe": tf, **w} for tf, r in per_tf.items() for w in r.get("warnings", [])
        ]
        return {
            "instrument": symbol,
            "exchange": exchange,
            "sources": sorted(sources),
            "generated_at": now,
            "timeframes_requested": [tf.value for tf in timeframes],
            "timeframes_analyzed": [tf for tf, r in per_tf.items() if r["status"] in ("OK", "PARTIAL")],
            "candle_count_total": sum(r.get("candle_count", 0) for r in per_tf.values()),
            "stale_timeframes": [tf for tf, r in per_tf.items() if (r.get("freshness") or {}).get("status") == "STALE"],
            "calculation_status": overall,
            "timeframes": per_tf,
            "multi_timeframe": compare_timeframes(per_tf),
            "warnings": warnings,
            "uses_provisional_candles": include_provisional,
            "disclaimer": DISCLAIMER,
        }


def analyze_series(series: CandleSeries, now: datetime) -> dict[str, Any]:
    """Full single-timeframe analysis of a prepared series."""
    tf = series.timeframe
    n = len(series)
    warnings: list[DataWarning] = list(series.warnings)
    base: dict[str, Any] = {
        "timeframe": tf.value,
        "candle_count": n,
        "first_open_time": series.open_time[0] if n else None,
        "last_open_time": series.open_time[-1] if n else None,
        "last_close_time": series.close_time[-1] if n else None,
        "data_quality": {
            "missing_candles": series.missing_candles,
            "gaps": series.gaps,
            "duplicates_removed": series.duplicates_removed,
            "invalid_removed": series.invalid_removed,
            "zero_volume_candles": series.zero_volume,
            "provisional_included": series.provisional_count,
            "unclosed_excluded": series.unclosed_excluded,
            "misaligned_removed": series.misaligned_removed,
            "excluded_before_last_gap": series.excluded_before_last_gap,
        },
    }
    if n == 0:
        warnings.append(DataWarning("NO_DATA", "no candles stored for this timeframe"))
        return {**base, "status": "NO_DATA", "freshness": None, "warnings": [w.as_dict() for w in warnings]}

    age = (now - series.close_time[-1]).total_seconds()
    max_age = 2 * tf.seconds
    fresh = age <= max_age
    freshness = {"status": "FRESH" if fresh else "STALE", "age_seconds": round(max(age, 0.0), 1),
                 "max_age_seconds": max_age}
    if series.close_time[-1] > now and not series.provisional_count:
        # Defensive: callers that bypass build_series(now=...) must not get an open candle as closed.
        warnings.append(DataWarning("UNCLOSED_LAST_CANDLE", "the latest candle is not closed at analysis time; "
                                                            "results include a still-changing candle"))
    if not fresh:
        warnings.append(DataWarning("STALE_DATA", f"latest candle closed {age / tf.seconds:.1f} bars ago "
                                               f"(limit {max_age // tf.seconds} bars); data is not current"))
    if n < MIN_CANDLES:
        warnings.append(DataWarning("INSUFFICIENT_DATA", f"{n} candles; at least {MIN_CANDLES} are needed for any analysis"))
        return {**base, "status": "INSUFFICIENT_DATA", "freshness": freshness,
                "states": ["INSUFFICIENT_DATA"], "warnings": [w.as_dict() for w in warnings]}
    full = ind.converged_candles("ema_200")
    if n < full:
        warnings.append(DataWarning("PARTIAL_HISTORY", f"{n} candles; {full} are needed for every indicator to "
                                                    "converge (EMA 200); unconverged values are marked UNSTABLE"))

    o, h, lo, c, v, t = series.open, series.high, series.low, series.close, series.volume, series.open_time
    e20, e50, e200 = ind.ema(c, 20), ind.ema(c, 50), ind.ema(c, 200)
    r14 = ind.rsi(c, 14)
    m = ind.macd(c)
    a14 = ind.atr(h, lo, c, 14)
    dmi = ind.adx(h, lo, c, 14)
    bb = ind.bollinger(c, 20, 2.0)
    vsma = ind.sma(v, 20)
    rvol = ind.relative_volume(v, 20)
    obv_s = ind.obv(c, v)
    vwap = ind.session_vwap(t, h, lo, c, v) if tf != Timeframe.D1 else None
    rstd = ind.log_return_std(c, 20)

    last = c[-1]
    atr_now = _clean(a14[-1])
    indicators = {
        "ema_20": _indicator(e20, "ema_20", n),
        "ema_50": _indicator(e50, "ema_50", n),
        "ema_200": _indicator(e200, "ema_200", n),
        "rsi_14": _indicator(r14, "rsi_14", n),
        "macd_12_26_9": {
            **_indicator(m["histogram"], "macd", n),  # status/warm-up of the full set (line+signal+hist)
            "value": _clean(m["macd"][-1]) if n >= ind.WARMUP["macd"] + 1 else None,  # value = MACD line
            "convention": "line from candle 26 (fast EMA seeded at 12); TA-Lib starts both at candle 34",
            "macd": _clean(m["macd"][-1]), "signal": _clean(m["signal"][-1]), "histogram": _clean(m["histogram"][-1]),
        },
        "atr_14": {**_indicator(a14, "atr_14", n),
                   "percent_of_price": None if atr_now is None else 100.0 * atr_now / last},
        "adx_14": {**_indicator(dmi["adx"], "adx_14", n),
                   "plus_di": _clean(dmi["plus_di"][-1]), "minus_di": _clean(dmi["minus_di"][-1])},
        "bollinger_20_2": {**_indicator(bb["middle"], "bollinger_20_2", n),
                           "upper": _clean(bb["upper"][-1]), "middle": _clean(bb["middle"][-1]),
                           "lower": _clean(bb["lower"][-1]), "bandwidth": _clean(bb["bandwidth"][-1]),
                           "percent_b": _clean(bb["percent_b"][-1])},
        "volume_sma_20": _indicator(vsma, "volume_sma_20", n),
        "relative_volume_20": _indicator(rvol, "relative_volume_20", n),
        "obv": {**_indicator(obv_s, "obv", n), "note": "relative level: starts at 0 on the first analysed candle"},
    }
    if vwap is None:
        indicators["vwap_session"] = {"value": None, "status": "NOT_APPLICABLE",
                                      "note": "session (UTC day) VWAP is not defined for daily candles"}
    else:
        first_session_full = t[0].hour == 0 and t[0].minute == 0
        same_session_as_first = t[-1].date() == t[0].date()
        partial = same_session_as_first and not first_session_full
        indicators["vwap_session"] = {
            "value": _clean(vwap[-1]),
            "status": "PARTIAL_SESSION" if partial else ("OK" if vwap[-1] is not None else "UNDEFINED"),
            "anchor": "00:00 UTC",
            "note": "the session started before the analysed window" if partial else None,
        }
        if any(s_ is None for s_ in vwap[-1:]):
            warnings.append(DataWarning("VWAP_UNDEFINED", "session volume is zero; VWAP undefined"))
    if indicators["rsi_14"]["status"] == "UNDEFINED":
        warnings.append(DataWarning("RSI_UNDEFINED", "no price change in the RSI window; RSI is undefined"))

    # ---- structure
    tol = 0.1 * atr_now if atr_now else 0.0005 * last
    pivots = st.find_pivots(h, lo, t)
    swings = st.swing_structure(pivots, tol)
    zone_info = st.zones(pivots[-60:], last, atr_now)
    cons = st.consolidation(bb["bandwidth"], _usable(indicators["adx_14"]) if "adx_14" in indicators else None)
    events = st.breakout_events(h, lo, c, t, rvol)

    ok20, ok50, ok200 = (_usable(indicators[k]) for k in ("ema_20", "ema_50", "ema_200"))
    adx_ok = _usable(indicators["adx_14"])
    trend = classify_trend(last, ok20, ok50, ok200, adx_ok, swings["structure"])
    trend["strength"] = {
        "adx": _clean(dmi["adx"][-1]),
        "category": _adx_category(_clean(dmi["adx"][-1])),
        "plus_di": _clean(dmi["plus_di"][-1]),
        "minus_di": _clean(dmi["minus_di"][-1]),
        "close_vs_ema_50_percent": None if e50[-1] is None else 100.0 * (last - e50[-1]) / e50[-1],
        "close_vs_ema_200_percent": None if e200[-1] is None else 100.0 * (last - e200[-1]) / e200[-1],
    }

    # ---- volatility
    first_stable = ind.converged_candles("atr_14") - 1  # ignore ATR values still dominated by the seed
    atr_pct_hist = [a / c[i] for i, a in enumerate(a14) if a is not None and i >= first_stable][-VOLATILITY_LOOKBACK:]
    vol_state, atr_pctl = "INSUFFICIENT_DATA", None
    if atr_now is not None and len(atr_pct_hist) >= 30:
        atr_pctl = ind.percentile_rank(atr_pct_hist, atr_now / last)
        vol_state = ("HIGH_VOLATILITY" if atr_pctl >= VOLATILITY_HIGH_PCTL else
                     "LOW_VOLATILITY" if atr_pctl <= VOLATILITY_LOW_PCTL else "NORMAL_VOLATILITY")
    rv = _clean(rstd[-1])
    volatility = {
        "state": vol_state,
        "atr_14": atr_now,
        "atr_percent_of_price": None if atr_now is None else 100.0 * atr_now / last,
        "atr_percentile": atr_pctl,
        "percentile_lookback_bars": min(len(atr_pct_hist), VOLATILITY_LOOKBACK),
        "bollinger_bandwidth": _clean(bb["bandwidth"][-1]),
        "realized_volatility_20": rv,
        "realized_volatility_annualized": None if rv is None else rv * math.sqrt(SECONDS_PER_YEAR / tf.seconds),
    }

    # ---- volume
    vol_ratio, vol_state2 = None, "INSUFFICIENT_DATA"
    if n >= 25:
        recent, baseline = sum(v[-5:]) / 5, sum(v[-25:-5]) / 20
        if baseline > 0:
            vol_ratio = recent / baseline
            vol_state2 = ("VOLUME_EXPANSION" if vol_ratio >= VOLUME_EXPANSION else
                          "VOLUME_CONTRACTION" if vol_ratio <= VOLUME_CONTRACTION else "NORMAL_VOLUME")
        else:
            vol_state2 = "UNDEFINED"
            warnings.append(DataWarning("VOLUME_BASELINE_ZERO", "baseline volume is zero; volume state undefined"))
    volume = {
        "state": vol_state2,
        "recent_5_to_previous_20_ratio": vol_ratio,
        "relative_volume_last_candle": _clean(rvol[-1]),
        "volume_sma_20": _clean(vsma[-1]),
    }

    statuses = [x.get("status") for x in indicators.values()]
    status = "OK" if all(s_ in ("OK", "NOT_APPLICABLE") for s_ in statuses) else "PARTIAL"
    unstable = [k for k, x in indicators.items() if x.get("status") == "UNSTABLE"]
    if unstable:
        warnings.append(DataWarning("INDICATOR_NOT_CONVERGED",
                                    f"{', '.join(unstable)} not converged (start-up seed > 1%); values are window-"
                                    "dependent and excluded from classifications"))
    states = [s_ for s_ in (trend["classification"], vol_state, vol_state2)
              if s_ not in ("NORMAL_VOLATILITY", "NORMAL_VOLUME", "UNDEFINED")]
    if cons.get("detected"):
        states.append("CONSOLIDATION")
    return {
        **base,
        "status": status,
        "freshness": freshness,
        "last_close": last,
        "states": sorted(set(states), key=states.index),
        "trend": trend,
        "indicators": indicators,
        "volatility": volatility,
        "volume": volume,
        "structure": {
            **swings,
            "pivot_lookback_bars": st.PIVOT_LOOKBACK,
            "consolidation": cons,
            "support_zones": zone_info["support"],
            "resistance_zones": zone_info["resistance"],
            "zones_at_price": zone_info["at_price"],
            "zone_tolerance": zone_info["tolerance"],
            "events": events,
            "note": "zones are areas of past price reaction, not guaranteed levels; events are descriptive",
        },
        "warnings": [w.as_dict() for w in warnings],
    }

