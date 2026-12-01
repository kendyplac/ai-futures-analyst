"""Short-timeframe signal scoring (Stage 12): 5m and 15m. A pure, deterministic function of a stored input snapshot
and a parameter set, with its own rules version - the 1H / 4H rules (``scoring.py``, ``signal-rules-1``) are not
touched and keep producing exactly what they did.

    result = score(inputs, params)

EXPERIMENTAL until Stage 13 backtesting has measured these rules (including execution costs). The score (-100..100)
is an editorial measure of how strongly and consistently the inputs point one way - not a probability, a win rate, an
expected return or a guarantee.

Timeframe roles: 5m = entry timing and short-term momentum; 15m = intraday confirmation; 1h = the broader intraday
trend; 4h = the higher-level trend. They are not forced to agree; instead:

* ``technical`` (directional, weight 0.40) - the signal timeframe's own trend (BULLISH / BEARISH_TREND: votes / 3,
  SIDEWAYS 0) and momentum (MACD histogram sign, RSI above 55 / below 45), converged values only;
* ``alignment`` (directional, weight 0.35) - the trends of the context timeframes (5m: 15m 0.3, 1h 0.4, 4h 0.3;
  15m: 1h 0.5, 4h 0.5) as +1 / -1 / 0, weight-normalised over the context timeframes that are available and fresh.
  Every context timeframe is reported with its direction, whether it agrees, conflicts or is missing;
* ``derivatives`` (directional, weight 0.25) - the Stage 7.5 price vs open interest combination at the SIGNAL's bar
  size over 1 h. Stage 7.5 verifies that pairing only for 1H / 4H / 1Dutc, so for 5m / 15m it is UNSUPPORTED today:
  the component is then unavailable (coverage 0.75), never filled with hourly data;
* news, macro, AI - as in Stage 11, but news is a caution here (a net rule direction of at least 0.5 against the
  signal), not a directional input: a 24-hour news window says nothing about 5-minute timing.

Cautions (multiplied, against the signal's direction where it has one): ``countertrend`` 30 % (one of 1h / 4h points
the other way), ``high_volatility`` 20 %, ``low_volume`` 15 % (volume contraction: thin, noisy moves),
``unconfirmed_breakout`` 15 % (a recent range breakout in the signal's direction without above-average volume: a
false-breakout risk), ``funding_crowded`` 25 %, ``long_short_crowded`` 15 %, ``rsi_overextended`` 15 %,
``news_against_direction`` 15 %, ``macro_elevated`` 10 %, ``ai_high_importance_news`` 10 % (AI is caution-only).

Blocks (NO TRADE, every one listed): a required component (technical, alignment) missing / stale / failing; coverage
below the minimum; ``countertrend_blocked`` (both 1h and 4h point the other way); event risk at or above the block
level (``elevated`` by default: a scheduled event dwarfs a 5-minute pattern) or unknown macro coverage; the ATR of the
signal timeframe below ``cost_atr_multiple`` x the ASSUMED round-trip fee (a typical bar move that cannot cover costs;
``volatility_below_cost_floor``), or no ATR to check (``cost_check_unavailable``); no direction; the score below the
threshold; agreement or quality below the minimum; a strong component against the direction.

Execution costs: fees are an ASSUMPTION from the configuration, not a measurement; spread and slippage are NOT
measured (the project has no order-book data). Every result says ``validated_against_execution_costs: false``.
"""

from dataclasses import asdict, dataclass
from typing import Any

from app.signals.scoring import (
    DECISIONS,
    RISK_LEVELS,
    RSI_OVERBOUGHT,
    RSI_OVERSOLD,
    Factor,
    _momentum_part,
    _num,
    _r,
    _sign,
    _trend_part,
    ai_factor,
    derivatives_factor,
    macro_factor,
    news_factor,
)

RULES_VERSION = "signal-rules-intraday-1"
TIMEFRAMES = ("5m", "15m")
DIRECTIONAL = ("technical", "alignment", "derivatives")
WEIGHTS = {"technical": 0.40, "alignment": 0.35, "derivatives": 0.25}
TECHNICAL_PARTS = {"trend": 0.5, "momentum": 0.5}
CONTEXT_WEIGHTS = {"5m": {"15m": 0.3, "1h": 0.4, "4h": 0.3}, "15m": {"1h": 0.5, "4h": 0.5}}
TREND_TIMEFRAMES = ("1h", "4h")  # the broader trend: against both = countertrend block, against one = caution
TREND_DIRECTION = {"BULLISH_TREND": 1, "BEARISH_TREND": -1, "SIDEWAYS": 0}
PENALTIES = {"countertrend": 0.30, "high_volatility": 0.20, "low_volume": 0.15, "unconfirmed_breakout": 0.15,
             "funding_crowded": 0.25, "long_short_crowded": 0.15, "rsi_overextended": 0.15,
             "news_against_direction": 0.15, "macro_elevated": 0.10, "ai_high_importance_news": 0.10}
EXPERIMENTAL = ("Short-timeframe signals are experimental until validated by Stage 13 backtesting, including fees, "
                "spread and slippage.")
MEANING = ("An explainable, rule-based reading of the point-in-time short-timeframe inputs as LONG, SHORT or NO TRADE. "
           "The score (-100..100) measures how strongly and consistently the available inputs point one way; it is not "
           "a probability of profit, a win rate, an expected return or a guarantee. " + EXPERIMENTAL +
           " Analysis only: nothing is traded, no order is placed.")


@dataclass(frozen=True)
class IntradayParams:
    """The thresholds a short-timeframe signal is computed with (stored with every signal)."""

    min_abs_score: int = 50
    min_agreement: float = 0.70
    min_coverage: float = 0.75
    min_quality: int = 65
    conflict_min: float = 0.5
    required_components: tuple[str, ...] = ("technical", "alignment")
    require_macro_coverage: bool = True
    macro_block_level: str = "elevated"
    block_full_countertrend: bool = True
    round_trip_fee_bps: float = 10.0  # ASSUMED taker fees for entry + exit (configuration, not measured)
    cost_atr_multiple: float = 2.0
    news_against_min: float = 0.5
    funding_crowded_8h: float = 0.0005
    long_share_crowded: float = 0.80
    news_strength_full: float = 100.0

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["required_components"] = list(self.required_components)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "IntradayParams":
        return cls(**{**d, "required_components": tuple(d["required_components"])})

    @classmethod
    def from_settings(cls, s: Any) -> "IntradayParams":
        return cls(min_abs_score=s.signal_intraday_min_abs_score, min_agreement=s.signal_intraday_min_agreement,
                   min_coverage=s.signal_intraday_min_coverage, min_quality=s.signal_intraday_min_quality,
                   conflict_min=s.signal_intraday_conflict_min,
                   required_components=tuple(s.signal_intraday_required_components),
                   require_macro_coverage=s.signal_intraday_require_macro_coverage,
                   macro_block_level=s.signal_intraday_macro_block_level,
                   block_full_countertrend=s.signal_intraday_block_full_countertrend,
                   round_trip_fee_bps=s.signal_intraday_round_trip_fee_bps,
                   cost_atr_multiple=s.signal_intraday_cost_atr_multiple,
                   news_against_min=s.signal_intraday_news_against_min,
                   funding_crowded_8h=s.signal_funding_crowded_8h, long_share_crowded=s.signal_long_share_crowded,
                   news_strength_full=s.signal_news_strength_full)


# ------------------------------------------------------------------ components


def _usable(tf: dict[str, Any]) -> tuple[bool, str | None]:
    """A context timeframe counts only if analysed, fresh and with a trend classification."""
    status = tf.get("status")
    if status in (None, "NO_DATA", "INSUFFICIENT_DATA", "ERROR"):
        return False, status or "missing"
    if (tf.get("freshness") or {}).get("status") != "FRESH":
        return False, "STALE"
    if (tf.get("trend") or {}).get("classification") not in TREND_DIRECTION:
        return False, (tf.get("trend") or {}).get("classification") or "no trend"
    return True, None


def technical_factor(inputs: dict[str, Any]) -> Factor:
    tech = inputs.get("technical") or {}
    f = Factor("technical", "ok", weight=WEIGHTS["technical"])
    primary = tech.get("primary") or {}
    if tech.get("status") == "error" or primary.get("status") == "ERROR":
        f.status, f.reason = "error", (tech.get("error") or primary.get("error") or "technical analysis failed")
        return f
    if primary.get("status") in (None, "NO_DATA", "INSUFFICIENT_DATA"):
        f.status, f.reason = "missing", f"signal timeframe: {primary.get('status') or 'no analysis'}"
        return f
    if (primary.get("freshness") or {}).get("status") == "STALE":
        f.status = "stale"
        f.reason = (f"signal timeframe stale: last candle closed {primary['freshness']['age_seconds']} s before as_of "
                    f"(limit {primary['freshness']['max_age_seconds']} s = 2 bars)")
        return f
    trend, ev_trend = _trend_part(primary)
    if trend is None:
        f.status, f.reason = "missing", f"signal timeframe trend: {ev_trend['basis']}"
        return f
    parts = {"trend": trend}
    f.evidence.append(ev_trend)
    momentum, ev_m = _momentum_part(primary)
    f.evidence.append(ev_m)
    if momentum is not None:
        parts["momentum"] = momentum
    weight = sum(TECHNICAL_PARTS[k] for k in parts)
    f.score = _r(sum(TECHNICAL_PARTS[k] * v for k, v in parts.items()) / weight)
    return f


def alignment_factor(inputs: dict[str, Any], timeframe: str) -> tuple[Factor, dict[str, dict[str, Any]]]:
    """The context trends and a per-timeframe report (direction, status, why missing)."""
    tech = inputs.get("technical") or {}
    f = Factor("alignment", "ok", weight=WEIGHTS["alignment"])
    weights = CONTEXT_WEIGHTS[timeframe]
    report: dict[str, dict[str, Any]] = {}
    if tech.get("status") == "error":
        f.status, f.reason = "error", tech.get("error") or "technical analysis failed"
        return f, {k: {"direction": None, "status": "error", "weight": w} for k, w in weights.items()}
    context = tech.get("context") or {}
    total = signed = 0.0
    for label, w in weights.items():
        tf = context.get(label) or {}
        ok, why = _usable(tf)
        if not ok:
            report[label] = {"direction": None, "status": "missing", "reason": why, "weight": w}
            continue
        cls = tf["trend"]["classification"]
        d = TREND_DIRECTION[cls]
        report[label] = {"direction": d, "classification": cls, "status": "ok", "weight": w}
        total += w
        signed += w * d
    if total == 0:
        f.status, f.reason = "missing", "no context timeframe is analysed and fresh"
        return f, report
    f.score = _r(signed / total)
    f.evidence.append({"part": "alignment", "context": {k: v.get("direction") for k, v in report.items()},
                       "confirmation_strength": _r(total / sum(weights.values())),
                       "basis": "context trends +1 / -1 / 0 weighted " +
                                ", ".join(f"{k} {w:g}" for k, w in weights.items())})
    return f, report


# ------------------------------------------------------------------ cautions and blocks


def _cautions(inputs: dict[str, Any], direction: int, params: IntradayParams, report: dict[str, dict[str, Any]],
              news: Factor) -> list[dict[str, Any]]:
    out = []

    def add(rule: str, basis: str) -> None:
        out.append({"rule": rule, "penalty": PENALTIES[rule], "basis": basis})

    primary = (inputs.get("technical") or {}).get("primary") or {}
    against = [k for k in TREND_TIMEFRAMES if direction and (report.get(k) or {}).get("direction") == -direction]
    if len(against) == 1 or (against and not params.block_full_countertrend):  # both against + block on: a block
        add("countertrend", f"the {' and '.join(against)} trend points the other way: a countertrend signal")
    if primary.get("volatility_state") == "HIGH_VOLATILITY":
        add("high_volatility", "ATR % at or above the 80th percentile of the last 100 bars on the signal timeframe: "
                               "noisy, fast moves")
    if primary.get("volume_state") == "VOLUME_CONTRACTION":
        add("low_volume", "volume of the last 5 bars is at most 2/3 of the 20 bars before: thin, noisy moves")
    wanted = {1: "CLOSE_ABOVE_RECENT_RANGE", -1: "CLOSE_BELOW_RECENT_RANGE"}.get(direction)
    weak = [b for b in primary.get("breakouts") or [] if b.get("type") == wanted and b.get("volume_above_average") is not True]
    if weak:
        add("unconfirmed_breakout", f"{len(weak)} recent range breakout(s) in the signal direction without "
                                    "above-average volume: a false-breakout risk")
    der = inputs.get("derivatives") or {}
    funding = der.get("funding") or {}
    rate = _num(funding.get("rate_8h_equivalent")) if funding.get("status") == "OK" else None
    if rate is not None and direction and (rate >= params.funding_crowded_8h if direction > 0
                                           else rate <= -params.funding_crowded_8h):
        add("funding_crowded", f"funding {rate:.6f} per 8 h: the {'long' if direction > 0 else 'short'} side is crowded "
                               "(and pays funding while holding)")
    ls = der.get("long_short") or {}
    share = _num(ls.get("to_long_share")) if ls.get("status") == "OK" else None
    if share is not None and direction and (share >= params.long_share_crowded if direction > 0
                                            else share <= 1 - params.long_share_crowded):
        add("long_short_crowded", f"long share of accounts {share:.3f} is beyond the crowding limit")
    rsi = primary.get("rsi_14") or {}
    if rsi.get("status") == "OK" and rsi.get("value") is not None and direction and (
            rsi["value"] >= RSI_OVERBOUGHT if direction > 0 else rsi["value"] <= RSI_OVERSOLD):
        add("rsi_overextended", f"RSI {rsi['value']:.1f} is {'overbought' if direction > 0 else 'oversold'}")
    if news.status == "ok" and news.score is not None and direction and _sign(news.score) == -direction and \
            abs(news.score) >= params.news_against_min:
        add("news_against_direction", f"news over the last hours points the other way ({news.score:+.2f})")
    if ((inputs.get("macro") or {}).get("crypto_volatility_risk") or {}).get("level") == "elevated":
        add("macro_elevated", "an elevated scheduled macro event risk is active")
    high = [c for c in (inputs.get("ai") or {}).get("classifications") or [] if c.get("importance") == "high"]
    if high:
        add("ai_high_importance_news", f"{len(high)} news item(s) classified high importance by the AI analyst "
                                       "(caution only)")
    return out


def execution_costs(inputs: dict[str, Any], params: IntradayParams) -> dict[str, Any]:
    primary = (inputs.get("technical") or {}).get("primary") or {}
    funding = ((inputs.get("derivatives") or {}).get("funding") or {})
    atr = _num(primary.get("atr_percent"))
    floor = params.cost_atr_multiple * params.round_trip_fee_bps / 100
    return {"assumed_round_trip_fee_percent": _r(params.round_trip_fee_bps / 100),
            "fee_basis": "an assumption from the configuration (AFA_SIGNAL_INTRADAY_ROUND_TRIP_FEE_BPS), not measured",
            "spread": "not measured: the project has no order-book data",
            "slippage": "not measured: the project has no order-book data",
            "funding_rate_8h": funding.get("rate_8h_equivalent") if funding.get("status") == "OK" else None,
            "atr_percent": None if atr is None else _r(atr), "cost_floor_percent": _r(floor),
            "atr_covers_cost_floor": None if atr is None else atr >= floor,
            "validated_against_execution_costs": False}


# ------------------------------------------------------------------ decision


def score(inputs: dict[str, Any], params: IntradayParams) -> dict[str, Any]:
    """The short-timeframe signal for one input snapshot. Pure and deterministic."""
    timeframe = (inputs.get("instrument") or {}).get("timeframe")
    if timeframe not in CONTEXT_WEIGHTS:
        raise ValueError(f"intraday rules apply to {list(TIMEFRAMES)}, not {timeframe!r}")
    tech = technical_factor(inputs)
    align, report = alignment_factor(inputs, timeframe)
    der = derivatives_factor(inputs)
    der.weight = WEIGHTS["derivatives"]
    news = news_factor(inputs, params)
    news.weight = 0.0
    factors = {"technical": tech, "alignment": align, "derivatives": der, "news": news, "macro": macro_factor(inputs),
               "ai": ai_factor(inputs)}
    available = {n: factors[n] for n in DIRECTIONAL if factors[n].status == "ok" and factors[n].score is not None}
    weight = sum(f.weight for f in available.values())
    coverage = _r(weight / sum(WEIGHTS.values()))
    raw = _r(sum(f.weight * f.score for f in available.values()) / weight) if weight else None
    direction = _sign(raw)
    magnitude = sum(f.weight * abs(f.score) for f in available.values())
    agreeing = sum(f.weight * abs(f.score) for f in available.values() if _sign(f.score) == direction and direction)
    agreement = _r(agreeing / magnitude) if magnitude else (1.0 if raw is not None else None)
    cautions = _cautions(inputs, direction, params, report, news) if raw is not None else []
    multiplier = 1.0
    for c in cautions:
        multiplier *= 1 - c["penalty"]
    adjusted = _r(raw * multiplier) if raw is not None else None
    score_100 = round(adjusted * 100) if adjusted is not None else None
    quality = round(100 * coverage * agreement) if agreement is not None else 0
    costs = execution_costs(inputs, params)

    reasons: list[dict[str, Any]] = []
    for name in params.required_components:
        f = factors[name]
        if f.status != "ok" or (name in DIRECTIONAL and f.score is None):
            reasons.append({"rule": f"required_component_{f.status}", "component": name, "detail": f.reason})
    if coverage < params.min_coverage:
        reasons.append({"rule": "coverage_below_minimum",
                        "detail": f"{coverage:.2f} < {params.min_coverage:.2f} of the directional weight is available"})
    macro = factors["macro"]
    risk = (inputs.get("macro") or {}).get("crypto_volatility_risk") or {}
    level = risk.get("level")
    if macro.status == "error" or (macro.status == "missing" and params.require_macro_coverage):
        reasons.append({"rule": "macro_risk_unknown", "detail": macro.reason})
    if level in RISK_LEVELS and RISK_LEVELS.index(level) >= RISK_LEVELS.index(params.macro_block_level):
        reasons.append({"rule": "event_risk", "detail": f"crypto-volatility event risk {risk.get('score')} ({level}) is at "
                                                        f"or above the block level {params.macro_block_level}"})
    if costs["atr_percent"] is None:
        reasons.append({"rule": "cost_check_unavailable",
                        "detail": "no ATR on the signal timeframe: the move size cannot be compared with costs"})
    elif not costs["atr_covers_cost_floor"]:
        reasons.append({"rule": "volatility_below_cost_floor",
                        "detail": f"ATR {costs['atr_percent']:.4f}% < {params.cost_atr_multiple:g} x the assumed "
                                  f"round-trip fee ({costs['cost_floor_percent']:.4f}%)"})
    if raw is None:
        reasons.append({"rule": "no_directional_input", "detail": "no directional component is available"})
    elif direction == 0:
        reasons.append({"rule": "no_direction", "detail": "the available components cancel out or are flat"})
    else:
        against = [k for k in TREND_TIMEFRAMES if (report.get(k) or {}).get("direction") == -direction]
        if params.block_full_countertrend and len(against) == len(TREND_TIMEFRAMES):
            reasons.append({"rule": "countertrend_blocked",
                            "detail": "both the 1h and the 4h trend point the other way"})
        if abs(score_100) < params.min_abs_score:
            reasons.append({"rule": "score_below_threshold",
                            "detail": f"|{score_100}| < {params.min_abs_score} after cautions"})
        if agreement < params.min_agreement:
            reasons.append({"rule": "factors_disagree", "detail": f"agreement {agreement:.2f} < {params.min_agreement:.2f}"})
        for f in available.values():
            if _sign(f.score) == -direction and abs(f.score) >= params.conflict_min:
                reasons.append({"rule": "conflicting_factor", "component": f.name,
                                "detail": f"{f.name} {f.score:+.2f} opposes the direction (limit {params.conflict_min:g})"})
        if quality < params.min_quality:
            reasons.append({"rule": "quality_below_minimum", "detail": f"quality {quality} < {params.min_quality}"})
    decision = "NO_TRADE" if reasons else ("LONG" if direction > 0 else "SHORT")
    alignment = {"signal_timeframe": timeframe, "signal_direction": {1: "up", -1: "down", 0: "none"}[direction],
                 "timeframes": {label: {**r, "agrees": (None if r["direction"] is None or not direction
                                                        else r["direction"] == direction)}
                                for label, r in report.items()},
                 "agreeing": [k for k, r in report.items() if direction and r["direction"] == direction],
                 "conflicting": [k for k, r in report.items() if direction and r["direction"] == -direction],
                 "neutral": [k for k, r in report.items() if r["direction"] == 0],
                 "missing": [k for k, r in report.items() if r["direction"] is None],
                 "countertrend": bool(direction) and any((report.get(k) or {}).get("direction") == -direction
                                                         for k in TREND_TIMEFRAMES),
                 "confirmation_strength": (align.evidence[0]["confirmation_strength"] if align.evidence else 0.0)}
    return {"rules_version": RULES_VERSION, "timeframe": timeframe, "decision": decision, "score": score_100,
            "raw_score": raw, "adjusted_score": adjusted, "direction": {1: "up", -1: "down", 0: "none"}[direction],
            "quality": quality, "coverage": coverage, "agreement": agreement,
            "components": {n: {**f.as_dict(), "contribution": (_r(f.weight * f.score / weight)
                                                               if n in available and weight else None)}
                           for n, f in factors.items()},
            "timeframe_alignment": alignment, "execution_costs": costs, "cautions": cautions,
            "no_trade_reasons": reasons,
            "explanation": explain(decision, factors, available, direction, cautions, reasons, score_100, quality,
                                   coverage, agreement, alignment),
            "experimental": EXPERIMENTAL, "meaning": MEANING}


def explain(decision: str, factors: dict[str, Factor], available: dict[str, Factor], direction: int,
            cautions: list[dict[str, Any]], reasons: list[dict[str, Any]], score_100: int | None, quality: int,
            coverage: float, agreement: float | None, alignment: dict[str, Any]) -> dict[str, Any]:
    positive, negative, neutral, missing = [], [], [], []
    for name in DIRECTIONAL:
        f = factors[name]
        if name not in available:
            missing.append(f"{name}: {f.status}" + (f" - {f.reason}" if f.reason else ""))
            continue
        line = f"{name} {f.score:+.2f} (weight {f.weight:g})"
        if direction and _sign(f.score) == direction:
            positive.append(line)
        elif direction and _sign(f.score) == -direction:
            negative.append(line)
        else:
            neutral.append(line)
    for label in alignment["missing"]:
        missing.append(f"{label} context: {alignment['timeframes'][label].get('reason')}")
    for name in ("news", "macro", "ai"):
        f = factors[name]
        if f.status in ("missing", "error"):
            missing.append(f"{name}: {f.status}" + (f" - {f.reason}" if f.reason else ""))
    risks = [c["basis"] for c in cautions]
    risks += [r["detail"] for r in reasons if r["rule"] in ("event_risk", "macro_risk_unknown", "countertrend_blocked",
                                                             "volatility_below_cost_floor") and r.get("detail")]
    tfs = ", ".join(f"{k} {'+' if v['direction'] == 1 else '-' if v['direction'] == -1 else '0' if v['direction'] == 0 else '?'}"
                    for k, v in alignment["timeframes"].items())
    if decision == "NO_TRADE":
        summary = "NO TRADE: " + "; ".join(r["rule"].replace("_", " ") for r in reasons)
    else:
        summary = (f"{decision} ({alignment['signal_timeframe']}, experimental): score {score_100:+d}, quality {quality}, "
                   f"coverage {coverage:.2f}, agreement {agreement:.2f}; context {tfs}"
                   + ("; COUNTERTREND" if alignment["countertrend"] else ""))
    return {"summary": summary, "positive": positive, "negative": negative, "neutral": neutral, "missing": missing,
            "risks": risks, "timeframe_alignment": tfs,
            "not_a_probability": "The score is not a probability of profit, a win rate, an expected return or a "
                                 "guarantee.", "experimental": EXPERIMENTAL}


def rules_description(params: IntradayParams) -> dict[str, Any]:
    return {"rules_version": RULES_VERSION, "timeframes": list(TIMEFRAMES), "weights": dict(WEIGHTS),
            "technical_parts": dict(TECHNICAL_PARTS), "context_weights": {k: dict(v) for k, v in CONTEXT_WEIGHTS.items()},
            "trend_timeframes": list(TREND_TIMEFRAMES), "caution_penalties": dict(PENALTIES),
            "risk_levels": list(RISK_LEVELS), "decisions": list(DECISIONS), "params": params.as_dict(),
            "experimental": EXPERIMENTAL, "meaning": MEANING}
