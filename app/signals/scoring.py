"""Signal scoring (Stage 11): a pure, deterministic function of a stored input snapshot and a parameter set.

    result = score(inputs, params)

No I/O, no clock, no randomness: the same inputs and parameters always give the same result, so every stored signal
can be re-computed and verified (``verify``). The rules carry a version (``RULES_VERSION``); a stored signal keeps the
version, parameters and inputs it was made with, and changing the rules later never changes it.

Components and what they may do:
* ``technical`` (directional, weight 0.45) - Stage 5 analysis at ``as_of`` on the signal timeframe: the trend vote
  (BULLISH_TREND / BEARISH_TREND only; SIDEWAYS counts 0), momentum (MACD histogram sign, RSI above 55 / below 45; only
  converged values) and the trend of the next higher timeframe as confirmation;
* ``derivatives`` (directional, weight 0.35) - the Stage 7.5 price vs open interest combination over the signal
  horizon, read with its conventional association: price up + OI up +1, price down + OI up -1, price up + OI down
  +0.5, price down + OI down -0.5, a flat side 0. Funding and the long/short account share are NOT directional: at
  extremes they mark crowding, a caution against the crowded side;
* ``news`` (directional, weight 0.20) - Stage 8 items associated with the currency over the last hours with a rule
  direction (bullish / bearish), weighted by relevance x impact x confidence x freshness;
* ``macro`` (risk only) - Stage 9 event risk at ``as_of``: a crypto-volatility risk at or above the block level stops a
  signal; an elevated one is a caution; unknown coverage stops a signal when macro coverage is required;
* ``ai`` (caution only) - validated Stage 10 outputs: a high-importance model classification of news on the currency
  is a caution. The model can only lower a score or contribute to NO TRADE; it never adds direction, never changes a
  rule, threshold or weight, and never removes a block.

Decision: the directional score is the weight-normalised mean of the AVAILABLE directional components (missing ones
are excluded, never counted as 0; ``coverage`` says how much weight was available), reduced by the cautions that apply
against its direction. LONG / SHORT only if NO block applies; every applying block is listed as a NO TRADE reason:
a required component missing, stale or in error; coverage below the minimum; event risk at or above the block level;
macro coverage unknown (when required); the score below the threshold; agreement below the minimum; a strong
component opposing the direction; quality below the minimum.

The score (-100..100) is an editorial measure of how strongly and consistently the inputs point one way. It is not a
probability, an expected return or a win rate: no statistical model has been validated (that is Stage 13's job).
"""

from dataclasses import asdict, dataclass, field
from typing import Any

RULES_VERSION = "signal-rules-1"
DIRECTIONAL = ("technical", "derivatives", "news")
COMPONENTS = ("technical", "derivatives", "news", "macro", "ai")
WEIGHTS = {"technical": 0.45, "derivatives": 0.35, "news": 0.20}
TECHNICAL_PARTS = {"trend": 0.5, "momentum": 0.25, "higher_timeframe": 0.25}
COMBINATION_SCORE = {"price_up_oi_up": 1.0, "price_down_oi_up": -1.0, "price_up_oi_down": 0.5,
                     "price_down_oi_down": -0.5}
COMBINATION_BASIS = {
    "price_up_oi_up": "price and open interest rose together (conventionally read as positions added with the move)",
    "price_down_oi_up": "price fell while open interest rose (conventionally read as positions added against price)",
    "price_up_oi_down": "price rose while open interest fell (conventionally read as short covering: weaker)",
    "price_down_oi_down": "price and open interest fell together (conventionally read as long liquidation: weaker)",
}
PENALTIES = {"funding_crowded": 0.25, "long_short_crowded": 0.15, "rsi_overextended": 0.15, "high_volatility": 0.10,
             "macro_elevated": 0.10, "ai_high_importance_news": 0.10}
RISK_LEVELS = ("none", "low", "elevated", "high", "critical")
DECISIONS = ("LONG", "SHORT", "NO_TRADE")
RSI_UP, RSI_DOWN, RSI_OVERBOUGHT, RSI_OVERSOLD = 55.0, 45.0, 70.0, 30.0

MEANING = ("An explainable, rule-based reading of the point-in-time inputs as LONG, SHORT or NO TRADE. The score "
           "(-100..100) measures how strongly and consistently the available inputs point one way; it is not a "
           "probability of profit, an expected return or a win rate, and no statistical model stands behind it yet. "
           "Analysis only: nothing is traded, no order is placed.")


@dataclass(frozen=True)
class Params:
    """The thresholds a signal is computed with (stored with every signal)."""

    min_abs_score: int = 40
    min_agreement: float = 0.67
    min_coverage: float = 0.75
    min_quality: int = 60
    conflict_min: float = 0.5
    required_components: tuple[str, ...] = ("technical", "derivatives")
    require_macro_coverage: bool = True
    macro_block_level: str = "high"
    funding_crowded_8h: float = 0.0005
    long_share_crowded: float = 0.80
    news_strength_full: float = 100.0  # summed item weight at which news counts fully

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["required_components"] = list(self.required_components)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Params":
        return cls(**{**d, "required_components": tuple(d["required_components"])})

    @classmethod
    def from_settings(cls, s: Any) -> "Params":
        return cls(min_abs_score=s.signal_min_abs_score, min_agreement=s.signal_min_agreement,
                   min_coverage=s.signal_min_coverage, min_quality=s.signal_min_quality,
                   conflict_min=s.signal_conflict_min, required_components=tuple(s.signal_required_components),
                   require_macro_coverage=s.signal_require_macro_coverage, macro_block_level=s.signal_macro_block_level,
                   funding_crowded_8h=s.signal_funding_crowded_8h, long_share_crowded=s.signal_long_share_crowded,
                   news_strength_full=s.signal_news_strength_full)


@dataclass
class Factor:
    name: str
    status: str  # ok | missing | stale | error | not_applicable
    score: float | None = None  # -1..1 (directional components only)
    weight: float = 0.0
    evidence: list[dict[str, Any]] = field(default_factory=list)
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status, "score": self.score, "weight": self.weight,
                "evidence": self.evidence, "reason": self.reason}


def _r(x: float) -> float:
    return round(x, 4)


def _sign(x: float | None) -> int:
    return 0 if not x else (1 if x > 0 else -1)


def _num(x: Any) -> float | None:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ directional components


def _trend_part(tf: dict[str, Any]) -> tuple[float | None, dict[str, Any]]:
    trend = tf.get("trend") or {}
    cls, votes = trend.get("classification"), trend.get("score")
    if cls in (None, "INSUFFICIENT_DATA") or votes is None:
        return None, {"part": "trend", "value": None, "basis": trend.get("reason") or "trend not available"}
    value = votes / 3 if cls in ("BULLISH_TREND", "BEARISH_TREND") else 0.0
    return value, {"part": "trend", "value": _r(value), "classification": cls, "votes": trend.get("votes"),
                   "basis": trend.get("reason")}


def _momentum_part(tf: dict[str, Any]) -> tuple[float | None, dict[str, Any]]:
    signs, used = [], {}
    macd = tf.get("macd_histogram") or {}
    if macd.get("status") == "OK" and macd.get("value") is not None:
        signs.append(_sign(macd["value"]))
        used["macd_histogram"] = macd["value"]
    rsi = tf.get("rsi_14") or {}
    if rsi.get("status") == "OK" and rsi.get("value") is not None:
        v = rsi["value"]
        signs.append(1 if v > RSI_UP else -1 if v < RSI_DOWN else 0)
        used["rsi_14"] = v
    if not signs:
        return None, {"part": "momentum", "value": None, "basis": "no converged MACD or RSI value"}
    value = sum(signs) / len(signs)
    return value, {"part": "momentum", "value": _r(value), "inputs": used,
                   "basis": f"MACD histogram sign; RSI above {RSI_UP:g} up, below {RSI_DOWN:g} down"}


def technical_factor(inputs: dict[str, Any]) -> Factor:
    tech = inputs.get("technical") or {}
    f = Factor("technical", "ok", weight=WEIGHTS["technical"])
    primary = tech.get("primary") or {}
    if tech.get("status") == "error" or primary.get("status") == "ERROR":
        f.status, f.reason = "error", (tech.get("error") or primary.get("error") or "technical analysis failed")
        return f
    if primary.get("status") in (None, "NO_DATA", "INSUFFICIENT_DATA"):
        f.status, f.reason = "missing", f"primary timeframe: {primary.get('status') or 'no analysis'}"
        return f
    if (primary.get("freshness") or {}).get("status") == "STALE":
        f.status = "stale"
        f.reason = (f"primary timeframe stale: last candle closed {primary['freshness']['age_seconds']} s before as_of "
                    f"(limit {primary['freshness']['max_age_seconds']} s)")
        return f
    trend, ev_trend = _trend_part(primary)
    if trend is None:
        f.status, f.reason = "missing", f"primary trend: {ev_trend['basis']}"
        return f
    parts = {"trend": trend}
    f.evidence.append(ev_trend)
    momentum, ev_m = _momentum_part(primary)
    f.evidence.append(ev_m)
    if momentum is not None:
        parts["momentum"] = momentum
    higher = tech.get("higher") or {}
    h_trend = None
    if higher.get("status") in ("OK", "PARTIAL") and (higher.get("freshness") or {}).get("status") == "FRESH":
        h_trend, ev_h = _trend_part(higher)
        ev_h = {**ev_h, "part": "higher_timeframe", "timeframe": higher.get("timeframe")}
    else:
        ev_h = {"part": "higher_timeframe", "value": None, "timeframe": higher.get("timeframe"),
                "basis": f"not usable: {higher.get('status') or 'missing'}"
                         + (" (stale)" if (higher.get("freshness") or {}).get("status") == "STALE" else "")}
    f.evidence.append(ev_h)
    if h_trend is not None:
        parts["higher_timeframe"] = 1.0 if h_trend > 0 else -1.0 if h_trend < 0 else 0.0
    weight = sum(TECHNICAL_PARTS[k] for k in parts)
    f.score = _r(sum(TECHNICAL_PARTS[k] * v for k, v in parts.items()) / weight)
    return f


def derivatives_factor(inputs: dict[str, Any]) -> Factor:
    der = inputs.get("derivatives") or {}
    f = Factor("derivatives", "ok", weight=WEIGHTS["derivatives"])
    if der.get("status") == "error":
        f.status, f.reason = "error", der.get("error") or "derivatives analytics failed"
        return f
    po = der.get("price_oi") or {}
    status = po.get("status")
    if status != "OK":
        f.status = "stale" if status == "STALE" else "missing"
        f.reason = f"price vs open interest ({der.get('horizon')}): {status or 'missing'}" + (
            f" - {po['reason']}" if po.get("reason") else "")
        return f
    combo = po.get("combination")
    value = COMBINATION_SCORE.get(combo, 0.0)
    f.score = _r(value)
    f.evidence.append({"part": "price_oi", "horizon": der.get("horizon"), "combination": combo,
                       "price_change_percent": po.get("price_change_percent"),
                       "oi_change_percent": po.get("oi_change_percent"), "value": _r(value),
                       "basis": COMBINATION_BASIS.get(combo) or (po.get("note") or "no combination: a flat side")})
    return f


def news_factor(inputs: dict[str, Any], params: Params) -> Factor:
    news = inputs.get("news") or {}
    f = Factor("news", "ok", weight=WEIGHTS["news"])
    if news.get("status") == "error":
        f.status, f.reason = "error", news.get("error") or "news read failed"
        return f
    if not news.get("coverage_ok"):
        f.status = "missing"
        f.reason = (f"no news item first seen within {news.get('coverage_hours')} h before as_of: collection is not "
                    "running, so the absence of news means nothing")
        return f
    signed = total = 0.0
    counted = 0
    for item in news.get("items") or []:
        direction = item.get("direction")
        weight = (item.get("relevance") or 0) * (item.get("impact") or 0) * (item.get("confidence") or 0) * (
            item.get("freshness") or 0) / 1_000_000
        if direction in ("bullish", "bearish") and weight > 0:
            signed += weight if direction == "bullish" else -weight
            total += weight
            counted += 1
        elif direction == "mixed" and weight > 0:
            total += weight
            counted += 1
    if total == 0:
        f.score = 0.0
        f.evidence.append({"part": "news", "items": len(news.get("items") or []), "directional_items": 0,
                           "basis": f"no item with a rule direction in the last {news.get('hours')} h"})
        return f
    strength = min(1.0, total / params.news_strength_full)
    f.score = _r(signed / total * strength)
    f.evidence.append({"part": "news", "items": len(news.get("items") or []), "directional_items": counted,
                       "net_direction": _r(signed / total), "strength": _r(strength),
                       "basis": "rule directions weighted by relevance x impact x confidence x freshness / 100^3; "
                                f"full strength at a summed weight of {params.news_strength_full:g}"})
    return f


# ------------------------------------------------------------------ risk and caution components


def macro_factor(inputs: dict[str, Any]) -> Factor:
    macro = inputs.get("macro") or {}
    f = Factor("macro", "ok")
    if macro.get("status") == "error":
        f.status, f.reason = "error", macro.get("error") or "macro risk read failed"
        return f
    coverage = (macro.get("coverage") or {}).get("status")
    if coverage != "OK":
        f.status, f.reason = "missing", f"macro calendar coverage {coverage or 'unknown'}"
    risk = macro.get("crypto_volatility_risk") or {}
    f.evidence.append({"part": "event_risk", "crypto_volatility_risk": risk.get("score"), "level": risk.get("level"),
                       "active_events": macro.get("active_events") or [],
                       "next_high_impact_event": macro.get("next_high_impact_event"), "coverage": coverage})
    return f


def ai_factor(inputs: dict[str, Any]) -> Factor:
    ai = inputs.get("ai") or {}
    f = Factor("ai", "ok")
    if ai.get("status") == "error":
        f.status, f.reason = "error", ai.get("error") or "AI outputs could not be read"
        return f
    if not ai.get("classifications") and not ai.get("commentary"):
        f.status, f.reason = "not_applicable", "no validated AI output known at as_of"
    high = [c for c in ai.get("classifications") or [] if c.get("importance") == "high"]
    f.evidence.append({"part": "ai", "classifications": len(ai.get("classifications") or []),
                       "high_importance": [c.get("id") for c in high], "commentary": ai.get("commentary"),
                       "basis": "caution only: AI outputs never add direction or remove a block"})
    return f


def _cautions(inputs: dict[str, Any], direction: int, params: Params) -> list[dict[str, Any]]:
    """Cautions that apply against ``direction`` (or regardless of it), each with its penalty and basis."""
    out = []
    tech = (inputs.get("technical") or {}).get("primary") or {}
    der = inputs.get("derivatives") or {}
    funding = der.get("funding") or {}
    rate = _num(funding.get("rate_8h_equivalent")) if funding.get("status") == "OK" else None
    if rate is not None and direction and (rate >= params.funding_crowded_8h if direction > 0
                                           else rate <= -params.funding_crowded_8h):
        out.append({"rule": "funding_crowded", "penalty": PENALTIES["funding_crowded"],
                    "basis": f"funding {rate:.6f} per 8 h is beyond +/-{params.funding_crowded_8h:g}: the "
                             f"{'long' if direction > 0 else 'short'} side is crowded"})
    ls = der.get("long_short") or {}
    share = _num(ls.get("to_long_share")) if ls.get("status") == "OK" else None
    if share is not None and direction and (share >= params.long_share_crowded if direction > 0
                                            else share <= 1 - params.long_share_crowded):
        out.append({"rule": "long_short_crowded", "penalty": PENALTIES["long_short_crowded"],
                    "basis": f"long share of accounts {share:.3f} is beyond the crowding limit "
                             f"({params.long_share_crowded:g} / {1 - params.long_share_crowded:g})"})
    rsi = tech.get("rsi_14") or {}
    if rsi.get("status") == "OK" and rsi.get("value") is not None and direction and (
            rsi["value"] >= RSI_OVERBOUGHT if direction > 0 else rsi["value"] <= RSI_OVERSOLD):
        out.append({"rule": "rsi_overextended", "penalty": PENALTIES["rsi_overextended"],
                    "basis": f"RSI {rsi['value']:.1f} is {'overbought' if direction > 0 else 'oversold'} "
                             f"({RSI_OVERBOUGHT:g} / {RSI_OVERSOLD:g})"})
    if tech.get("volatility_state") == "HIGH_VOLATILITY":
        out.append({"rule": "high_volatility", "penalty": PENALTIES["high_volatility"],
                    "basis": "ATR in the top 20% of its recent range on the signal timeframe"})
    level = ((inputs.get("macro") or {}).get("crypto_volatility_risk") or {}).get("level")
    if level == "elevated":
        out.append({"rule": "macro_elevated", "penalty": PENALTIES["macro_elevated"],
                    "basis": "an elevated scheduled macro event risk is active"})
    high = [c for c in (inputs.get("ai") or {}).get("classifications") or [] if c.get("importance") == "high"]
    if high:
        out.append({"rule": "ai_high_importance_news", "penalty": PENALTIES["ai_high_importance_news"],
                    "basis": f"{len(high)} news item(s) on this currency or the whole market were classified high "
                             "importance by the AI analyst (caution only)"})
    return out


# ------------------------------------------------------------------ decision


def score(inputs: dict[str, Any], params: Params) -> dict[str, Any]:
    """The signal for one input snapshot. Pure and deterministic."""
    factors = {"technical": technical_factor(inputs), "derivatives": derivatives_factor(inputs),
               "news": news_factor(inputs, params), "macro": macro_factor(inputs), "ai": ai_factor(inputs)}
    available = {n: factors[n] for n in DIRECTIONAL if factors[n].status == "ok" and factors[n].score is not None}
    total_weight = sum(WEIGHTS.values())
    weight = sum(f.weight for f in available.values())
    coverage = _r(weight / total_weight)
    raw = _r(sum(f.weight * f.score for f in available.values()) / weight) if weight else None
    direction = _sign(raw)
    magnitude = sum(f.weight * abs(f.score) for f in available.values())
    agreeing = sum(f.weight * abs(f.score) for f in available.values() if _sign(f.score) == direction and direction)
    agreement = _r(agreeing / magnitude) if magnitude else (1.0 if raw is not None else None)
    cautions = _cautions(inputs, direction, params) if raw is not None else []
    multiplier = 1.0
    for c in cautions:
        multiplier *= 1 - c["penalty"]
    adjusted = _r(raw * multiplier) if raw is not None else None
    score_100 = round(adjusted * 100) if adjusted is not None else None
    quality = round(100 * coverage * agreement) if agreement is not None else 0

    reasons: list[dict[str, Any]] = []
    for name in params.required_components:
        f = factors[name]
        if f.status != "ok" or (name in DIRECTIONAL and f.score is None):
            reasons.append({"rule": f"required_component_{f.status}", "component": name, "detail": f.reason})
    if coverage < params.min_coverage:
        reasons.append({"rule": "coverage_below_minimum", "detail": f"{coverage:.2f} < {params.min_coverage:.2f} of "
                                                                    "the directional weight is available"})
    macro = factors["macro"]
    risk = ((inputs.get("macro") or {}).get("crypto_volatility_risk") or {})
    level = risk.get("level")
    if macro.status == "error" or (macro.status == "missing" and params.require_macro_coverage):
        reasons.append({"rule": "macro_risk_unknown", "detail": macro.reason})
    if level in RISK_LEVELS and RISK_LEVELS.index(level) >= RISK_LEVELS.index(params.macro_block_level):
        reasons.append({"rule": "event_risk", "detail": f"crypto-volatility event risk {risk.get('score')} ({level}) "
                                                        f"is at or above the block level {params.macro_block_level}"})
    if raw is None:
        reasons.append({"rule": "no_directional_input", "detail": "no directional component is available"})
    elif direction == 0:
        reasons.append({"rule": "no_direction", "detail": "the available components cancel out or are flat"})
    else:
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
    return {"rules_version": RULES_VERSION, "decision": decision, "score": score_100, "raw_score": raw,
            "adjusted_score": adjusted, "direction": {1: "up", -1: "down", 0: "none"}[direction],
            "quality": quality, "coverage": coverage, "agreement": agreement,
            "components": {n: {**f.as_dict(), "contribution": (_r(f.weight * f.score / weight)
                                                               if n in available and weight else None)}
                           for n, f in factors.items()},
            "cautions": cautions, "no_trade_reasons": reasons,
            "explanation": explain(decision, factors, available, direction, cautions, reasons, score_100, quality,
                                   coverage, agreement),
            "meaning": MEANING}


def explain(decision: str, factors: dict[str, Factor], available: dict[str, Factor], direction: int,
            cautions: list[dict[str, Any]], reasons: list[dict[str, Any]], score_100: int | None, quality: int,
            coverage: float, agreement: float | None) -> dict[str, Any]:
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
    for name in ("macro", "ai"):
        f = factors[name]
        if f.status in ("missing", "error"):
            missing.append(f"{name}: {f.status}" + (f" - {f.reason}" if f.reason else ""))
    risks = [c["basis"] for c in cautions]
    risks += [r["detail"] for r in reasons if r["rule"] in ("event_risk", "macro_risk_unknown") and r.get("detail")]
    if decision == "NO_TRADE":
        summary = "NO TRADE: " + "; ".join(r["rule"].replace("_", " ") for r in reasons)
    else:
        summary = (f"{decision}: score {score_100:+d} (threshold met), quality {quality}, coverage {coverage:.2f}, "
                   f"agreement {agreement:.2f}; no blocking condition")
    return {"summary": summary, "positive": positive, "negative": negative, "neutral": neutral, "missing": missing,
            "risks": risks, "not_a_probability": "The score is not a probability of profit, an expected return or a "
                                                 "win rate."}


RULES = {RULES_VERSION: score}  # every rules version this build can re-compute (verify)


def rules_description(params: Params) -> dict[str, Any]:
    return {"rules_version": RULES_VERSION, "weights": dict(WEIGHTS), "technical_parts": dict(TECHNICAL_PARTS),
            "price_oi_combinations": dict(COMBINATION_SCORE), "caution_penalties": dict(PENALTIES),
            "rsi_levels": {"up_above": RSI_UP, "down_below": RSI_DOWN, "overbought": RSI_OVERBOUGHT,
                           "oversold": RSI_OVERSOLD},
            "risk_levels": list(RISK_LEVELS), "decisions": list(DECISIONS), "params": params.as_dict(),
            "verifiable_rules_versions": sorted(RULES), "meaning": MEANING}
