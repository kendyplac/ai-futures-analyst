"""The risk engine (Stage 12.5): a pure, deterministic, versioned assessment of ONE stored LONG / SHORT signal.

    result = assess(inputs, params)

It never creates a direction: the direction is the signal's. It can approve the signal from a risk perspective
(APPROVED), approve it with reduced suitability or size (REDUCED), reject it (REJECTED, every veto listed) or pass
through a signal that is itself NO TRADE (NO_TRADE). Nothing here reads a database, a clock or the network; the input
snapshot is built by ``app.risk.inputs`` and stored with the result, so every assessment can be re-computed.

Rules ``risk-rules-1`` - editorial, NOT optimised, NOT backtested (Stage 13 must measure them):

* entry reference: the close of the last candle CLOSED by the assessment ``as_of`` on the signal's timeframe - a
  reference price, not a fill;
* stop: ``entry -/+ k x ATR(14)`` with a timeframe-specific ``k``; when a recent confirmed swing low (LONG) / high
  (SHORT) lies within ``structure_max_atr`` ATR of the entry, the stop goes beyond it by ``structure_buffer_atr`` ATR
  if that is wider. Rounded AWAY from the entry (to the tick size when supplied). Never invented: no entry or no ATR
  means no stop and a veto;
* targets: ``entry +/- r x stop distance`` for the configured ratios (1R, 2R, 3R by default), rounded TOWARD the entry:
  mathematical levels, not predictions. The reward/risk after the ASSUMED round-trip fee of the last target must reach
  the timeframe's minimum;
* position size: only from explicitly supplied account inputs (equity, risk %). ``quantity = equity x risk % /
  (stop distance + assumed fee per unit)`` for linear USDT contracts, reduced by the cautions, the aggregate risk
  budget and the exposure / leverage caps, and rounded DOWN (to the lot size when the contract is specified) - the
  budget is never exceeded by rounding. Slippage is not included: the realised loss can be larger than planned.
"""

from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation, localcontext
from typing import Any

RULES_VERSION = "risk-rules-1"
TIMEFRAMES = ("5m", "15m", "1H", "4H")
TF_SECONDS = {"5m": 300, "15m": 900, "1H": 3600, "4H": 14400}
DECISIONS = ("APPROVED", "REDUCED", "REJECTED", "NO_TRADE")
RISK_LEVELS = ("none", "low", "elevated", "high", "critical")
# caution -> multiplier of the suitability (and of the risk % used for sizing); constants of this rules version
CAUTIONS = {"high_volatility": 0.5, "macro_elevated": 0.5, "funding_against": 0.75}
PRICE_QUANTUM = Decimal("1e-8")  # without a supplied tick size
QUANTITY_QUANTUM = Decimal("1e-8")  # base-asset units without a supplied contract specification
MONEY_QUANTUM = Decimal("1e-8")
PRECISION = 34  # Decimal context of every computation (fixed: results are reproducible)

DEFAULT_STOP_ATR_MULTIPLE = {"5m": 2.0, "15m": 2.0, "1H": 1.75, "4H": 1.5}
DEFAULT_MIN_STOP_PERCENT = {"5m": 0.30, "15m": 0.40, "1H": 0.60, "4H": 1.00}
DEFAULT_MAX_STOP_PERCENT = {"5m": 1.5, "15m": 2.5, "1H": 4.0, "4H": 8.0}
DEFAULT_MAX_ATR_PERCENT = {"5m": 1.0, "15m": 1.5, "1H": 3.0, "4H": 6.0}
DEFAULT_TAKE_PROFIT_RATIOS = {"5m": (1.0, 2.0, 3.0), "15m": (1.0, 2.0, 3.0), "1H": (1.0, 2.0, 3.0),
                              "4H": (1.0, 2.0, 3.0)}
DEFAULT_MIN_REWARD_RISK = {"5m": 1.5, "15m": 1.5, "1H": 1.5, "4H": 1.5}
DEFAULT_MAX_SIGNAL_AGE_BARS = {"5m": 1, "15m": 1, "1H": 1, "4H": 1}

NOT_A_GUARANTEE = ("The stop is a proposed level, not a guaranteed maximum loss: prices can gap through it, orders can "
                   "fill worse (slippage is not measured), and fees and funding add to the loss. Targets are "
                   "mathematical multiples of the stop distance, not predictions.")
UNVALIDATED = ("Every parameter of risk-rules-1 (ATR multiples, stop limits, targets, minimum reward/risk, caps) is an "
               "editorial default: not optimised, not backtested. Stage 13 must measure them.")
MEANING = ("A risk assessment of an existing signal: a proposed stop, mathematical targets, the reward/risk after "
           "assumed fees and, only with explicitly supplied account inputs, a position size within the configured "
           "caps. " + NOT_A_GUARANTEE + " Analysis only: nothing is traded, no order is placed.")


@dataclass(frozen=True)
class RiskParams:
    """The parameters an assessment is computed with (stored with every assessment)."""

    stop_atr_multiple: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_STOP_ATR_MULTIPLE))
    min_stop_percent: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_MIN_STOP_PERCENT))
    max_stop_percent: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_MAX_STOP_PERCENT))
    max_atr_percent: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_MAX_ATR_PERCENT))
    take_profit_ratios: dict[str, tuple[float, ...]] = field(default_factory=lambda: dict(DEFAULT_TAKE_PROFIT_RATIOS))
    min_reward_risk: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_MIN_REWARD_RISK))
    max_signal_age_bars: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_MAX_SIGNAL_AGE_BARS))
    round_trip_fee_bps: float = 10.0  # ASSUMED entry + exit fees (configuration, not measured)
    min_signal_quality: int = 60
    min_signal_coverage: float = 0.75
    macro_block_level: str = "high"
    require_macro_coverage: bool = True
    funding_caution_8h: float = 0.0005
    funding_veto_8h: float = 0.0015
    min_candles: int = 100
    require_sizing: bool = False
    max_risk_percent: float = 1.0
    max_leverage: float = 3.0
    max_exposure_percent: float = 200.0
    max_aggregate_risk_percent: float = 3.0
    structure_max_age_bars: int = 50
    structure_buffer_atr: float = 0.25
    structure_max_atr: float = 3.0

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["take_profit_ratios"] = {k: list(v) for k, v in self.take_profit_ratios.items()}
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "RiskParams":
        expected = {f.name for f in fields(cls)}
        if set(d) != expected:  # a missing key must not be filled by a default
            raise ValueError(f"risk parameters do not match {RULES_VERSION}: missing {sorted(expected - set(d))}, "
                             f"unknown {sorted(set(d) - expected)}")
        return cls(**{**d, "take_profit_ratios": {k: tuple(v) for k, v in d["take_profit_ratios"].items()}})

    @classmethod
    def from_settings(cls, s: Any) -> "RiskParams":
        return cls(stop_atr_multiple=dict(s.risk_stop_atr_multiple), min_stop_percent=dict(s.risk_min_stop_percent),
                   max_stop_percent=dict(s.risk_max_stop_percent), max_atr_percent=dict(s.risk_max_atr_percent),
                   take_profit_ratios={k: tuple(v) for k, v in s.risk_take_profit_ratios.items()},
                   min_reward_risk=dict(s.risk_min_reward_risk), max_signal_age_bars=dict(s.risk_max_signal_age_bars),
                   round_trip_fee_bps=s.risk_round_trip_fee_bps, min_signal_quality=s.risk_min_signal_quality,
                   min_signal_coverage=s.risk_min_signal_coverage, macro_block_level=s.risk_macro_block_level,
                   require_macro_coverage=s.risk_require_macro_coverage, funding_caution_8h=s.risk_funding_caution_8h,
                   funding_veto_8h=s.risk_funding_veto_8h, min_candles=s.risk_min_candles,
                   require_sizing=s.risk_require_sizing, max_risk_percent=s.risk_max_risk_percent,
                   max_leverage=s.risk_max_leverage, max_exposure_percent=s.risk_max_exposure_percent,
                   max_aggregate_risk_percent=s.risk_max_aggregate_risk_percent,
                   structure_max_age_bars=s.risk_structure_max_age_bars,
                   structure_buffer_atr=s.risk_structure_buffer_atr, structure_max_atr=s.risk_structure_max_atr)


# ------------------------------------------------------------------ helpers


def dec(value: Any) -> Decimal | None:
    """A finite Decimal from a stored number / numeric string; None for anything else (never a guess)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _f(x: Decimal | None, places: int = 6) -> float | None:
    return None if x is None else round(float(x), places)


def _q(x: Decimal, quantum: Decimal, rounding: str) -> Decimal:
    """Round to a multiple of ``quantum`` (which may be a tick or lot size like 0.5 or 25)."""
    return (x / quantum).to_integral_value(rounding=rounding) * quantum


def _time(text: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


# ------------------------------------------------------------------ stop and targets


def compute_stop(*, entry: Decimal, atr: Decimal, direction: int, timeframe: str, market: dict[str, Any],
                 as_of: datetime, params: RiskParams, tick: Decimal | None) -> dict[str, Any]:
    """The proposed stop: the wider of the ATR stop and (when reliable) the stop beyond the recent swing."""
    k = Decimal(str(params.stop_atr_multiple[timeframe]))
    atr_distance = k * atr
    out: dict[str, Any] = {"method": "atr", "atr_multiple": float(k), "atr_distance": atr_distance,
                           "structure": None}
    key = "swing_lows" if direction > 0 else "swing_highs"
    oldest = as_of.timestamp() - params.structure_max_age_bars * TF_SECONDS[timeframe]
    candidates = []
    for s in market.get(key) or []:
        price, t = dec(s.get("price")), _time(s.get("time"))
        if price is None or t is None or price <= 0:
            continue
        if (price < entry if direction > 0 else price > entry) and t.timestamp() >= oldest:
            candidates.append((t, price))
    distance = atr_distance
    if candidates:
        t, swing = max(candidates)  # the most recent confirmed swing beyond the entry
        buffer = Decimal(str(params.structure_buffer_atr)) * atr
        level = swing - buffer if direction > 0 else swing + buffer
        s_distance = (entry - level) * direction
        reliable = 0 < s_distance <= Decimal(str(params.structure_max_atr)) * atr
        out["structure"] = {"swing": swing, "swing_time": t.isoformat(), "buffer": buffer, "distance": s_distance,
                            "used": bool(reliable and s_distance > atr_distance), "reliable": reliable,
                            "reason": None if reliable else
                            f"beyond {params.structure_max_atr:g} ATR from the entry: too far to be a usable stop"}
        if reliable and s_distance > atr_distance:
            distance, out["method"] = s_distance, "structure"
    else:
        out["structure"] = {"used": False, "reliable": False,
                            "reason": f"no confirmed swing {'low below' if direction > 0 else 'high above'} the entry "
                                      f"in the last {params.structure_max_age_bars} bars"}
    quantum = tick or PRICE_QUANTUM
    raw = entry - distance if direction > 0 else entry + distance
    stop = _q(raw, quantum, ROUND_FLOOR if direction > 0 else ROUND_CEILING)  # away from the entry
    out.update({"price": stop, "distance": abs(entry - stop),
                "distance_percent": _f(abs(entry - stop) / entry * 100) if entry else None,
                "rounding": f"away from the entry to {'the tick size ' + format(tick, 'f') if tick else '1e-8'}"})
    return out


def compute_targets(*, entry: Decimal, stop_distance: Decimal, direction: int, ratios: tuple[float, ...],
                    fee: Decimal, tick: Decimal | None) -> list[dict[str, Any]]:
    """Targets at ``r x stop distance`` from the entry, rounded toward the entry; reward/risk gross and after fees."""
    quantum = tick or PRICE_QUANTUM
    out = []
    for i, r in enumerate(ratios, start=1):
        raw = entry + direction * Decimal(str(r)) * stop_distance
        price = _q(raw, quantum, ROUND_FLOOR if direction > 0 else ROUND_CEILING)  # toward the entry
        reward = (price - entry) * direction
        out.append({"name": f"TP{i}", "ratio": float(r), "price": price, "distance": reward,
                    "valid": price > 0 and reward > 0,
                    "reward_risk": _f(reward / stop_distance, 4),
                    "reward_risk_after_fees": _f((reward - fee) / (stop_distance + fee), 4)})
    return out


# ------------------------------------------------------------------ position sizing


def size_position(*, entry: Decimal, stop_distance: Decimal, fee: Decimal, account: dict[str, Any] | None,
                  instrument: dict[str, Any], params: RiskParams, suitability: float) -> dict[str, Any]:
    """Position size for a linear USDT perpetual from EXPLICIT account inputs only; never a default account."""
    required = {"account_equity": (account or {}).get("equity"), "risk_percent": (account or {}).get("risk_percent")}
    missing = [k for k, v in required.items() if v is None]
    base = {"status": "unavailable", "reasons": [], "adjustments": [], "missing_inputs": missing,
            "contract_type": "linear USDT perpetual: profit and loss per 1 base-asset unit = price change in USDT"}
    if missing:
        base["reasons"].append({"code": "missing_account_inputs",
                                "detail": f"position size not computed: {', '.join(missing)} not supplied (the "
                                          "engine never assumes an account size or risk tolerance)"})
        return base

    def blocked(code: str, detail: str) -> dict[str, Any]:
        return {**base, "status": "blocked", "reasons": [{"code": code, "detail": detail}]}

    equity, risk_pct = dec(account.get("equity")), dec(account.get("risk_percent"))
    leverage, open_risk = account.get("leverage"), account.get("open_risk_percent")
    lev = dec(leverage) if leverage is not None else None
    opened = dec(open_risk) if open_risk is not None else None
    if equity is None or equity <= 0 or risk_pct is None or risk_pct <= 0 or (leverage is not None and lev is None) \
            or (open_risk is not None and (opened is None or opened < 0)):
        return blocked("invalid_account_input", "equity and risk % must be positive numbers; leverage and open risk "
                                                "(when given) valid numbers")
    max_risk = Decimal(str(params.max_risk_percent))
    if risk_pct > max_risk:
        return blocked("risk_percent_above_maximum",
                       f"requested risk {format(risk_pct, 'f')} % > the maximum {params.max_risk_percent:g} % per trade")
    spec = {k: dec(instrument.get(k)) for k in ("contract_value", "lot_size", "min_size", "max_leverage")}
    given = {k: v for k, v in spec.items() if instrument.get(k) is not None}
    if any(v is None or v <= 0 for v in given.values()):
        return blocked("invalid_instrument_input", "contract value, lot size, minimum size and maximum leverage must "
                                                   "be positive numbers when given")
    if ("lot_size" in given or "min_size" in given) and "contract_value" not in given:
        return blocked("incomplete_contract_specification",
                       "lot size / minimum size are in contracts: the contract value (base units per contract) is "
                       "needed too")
    caps = {"engine_max_leverage": Decimal(str(params.max_leverage))}
    if "max_leverage" in given:
        caps["instrument_max_leverage"] = spec["max_leverage"]
    if lev is not None:
        if lev < 1:
            return blocked("invalid_account_input", "leverage must be at least 1")
        over = [f"{k} {format(v, 'f')}" for k, v in caps.items() if lev > v]
        if over:
            return blocked("leverage_above_maximum", f"requested leverage {format(lev, 'f')} > {', '.join(over)}")
        caps["requested_leverage"] = lev

    adjustments = []
    applied = risk_pct * Decimal(str(suitability))
    if suitability < 1:
        adjustments.append({"code": "suitability_reduced",
                            "detail": f"risk % x {suitability:g} for the cautions: {format(risk_pct, 'f')} -> "
                                      f"{format(applied, 'f')}"})
    aggregate: dict[str, Any] = {"evaluated": False, "reason": "no open-risk information supplied (not assumed zero)"}
    if opened is not None:
        remaining = Decimal(str(params.max_aggregate_risk_percent)) - opened
        aggregate = {"evaluated": True, "open_risk_percent": opened, "max_aggregate_risk_percent":
                     params.max_aggregate_risk_percent, "remaining_percent": remaining}
        if remaining <= 0:
            return blocked("aggregate_risk_exhausted", f"open risk {format(opened, 'f')} % already uses the aggregate "
                                                       f"budget of {params.max_aggregate_risk_percent:g} %")
        if applied > remaining:
            adjustments.append({"code": "aggregate_risk_capped",
                                "detail": f"risk % {format(applied, 'f')} -> {format(remaining, 'f')} (aggregate "
                                          f"budget {params.max_aggregate_risk_percent:g} % minus open risk)"})
            applied = remaining
    loss_per_unit = stop_distance + fee
    risk_amount = equity * applied / 100
    quantity = risk_amount / loss_per_unit
    requested_exposure = quantity * entry / equity * 100
    leverage_cap = min(caps.values())
    exposure_caps = {"max_exposure_percent": Decimal(str(params.max_exposure_percent)),
                     "leverage": leverage_cap * 100}
    binding = min(exposure_caps, key=lambda k: (exposure_caps[k], k))
    allowed_exposure = exposure_caps[binding]
    if requested_exposure > allowed_exposure:
        quantity = equity * allowed_exposure / 100 / entry
        adjustments.append({"code": "exposure_capped",
                            "detail": f"notional {_f(requested_exposure, 2)} % of equity > the allowed "
                                      f"{_f(allowed_exposure, 2)} % ({binding}): quantity reduced"})
    contracts = None
    notes = []
    if "contract_value" in given:
        unit = spec["contract_value"]
        lot = spec["lot_size"] if "lot_size" in given else None
        contracts = _q(quantity / unit, lot or QUANTITY_QUANTUM, ROUND_FLOOR)
        if lot is None:
            notes.append("lot size not supplied: contracts rounded down to 1e-8; round down to the lot size before use")
        if "min_size" in given and contracts < spec["min_size"]:
            return blocked("below_minimum_size", f"{format(contracts, 'f')} contracts < the minimum size "
                                                 f"{format(spec['min_size'], 'f')}: the risk budget is too small")
        quantity = contracts * unit
    else:
        quantity = _q(quantity, QUANTITY_QUANTUM, ROUND_FLOOR)
        notes.append("no contract specification supplied: quantity in base-asset units, rounded down to 1e-8; convert "
                     "to contracts and round down to the exchange lot size before use")
    if quantity <= 0:
        return blocked("position_rounds_to_zero", "the position rounds down to zero at this precision")
    exact_notional = quantity * entry
    notional = _q(exact_notional, MONEY_QUANTUM, ROUND_CEILING)  # never understated
    actual_risk = quantity * loss_per_unit
    return {**base, "status": "reduced" if adjustments else "ok", "adjustments": adjustments, "notes": notes,
            "inputs": {"account_equity": equity, "risk_percent": risk_pct, "leverage": lev,
                       "open_risk_percent": opened, **given},
            "risk_percent_requested": _f(risk_pct), "risk_percent_applied": _f(applied),
            "risk_amount": _q(risk_amount, MONEY_QUANTUM, ROUND_FLOOR), "fee_per_unit": fee,
            "loss_per_unit": loss_per_unit, "quantity_base": quantity, "contracts": contracts,
            "notional": notional, "requested_exposure_percent": _f(requested_exposure, 4),
            "allowed_exposure_percent": _f(allowed_exposure, 4), "binding_exposure_cap": binding,
            "exposure_percent": _f(exact_notional / equity * 100, 4),
            "effective_leverage": _f(exact_notional / equity, 4),
            "leverage_caps": dict(caps), "leverage": lev,
            "margin_estimate": None if lev is None else _q(exact_notional / lev, MONEY_QUANTUM, ROUND_CEILING),
            "margin_basis": ("notional / requested leverage (initial margin estimate; exchange margin tiers, fees "
                             "and maintenance margin are not modelled)") if lev is not None else
                            "not estimated: no leverage supplied",
            "actual_risk_amount": _q(actual_risk, MONEY_QUANTUM, ROUND_CEILING),
            "actual_risk_percent": _f(actual_risk / equity * 100, 6), "aggregate_risk": aggregate,
            "slippage": "not included: the realised loss can be larger"}


# ------------------------------------------------------------------ assessment


def assess(inputs: dict[str, Any], params: RiskParams) -> dict[str, Any]:
    """The risk assessment of one signal snapshot. Pure and deterministic."""
    with localcontext() as ctx:
        ctx.prec = PRECISION
        return _assess(inputs, params)


def _assess(inputs: dict[str, Any], params: RiskParams) -> dict[str, Any]:
    sig = inputs.get("signal") or {}
    timeframe = sig.get("timeframe")
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"risk rules apply to {list(TIMEFRAMES)}, not {timeframe!r}")
    as_of = _time((inputs.get("assessment") or {}).get("as_of"))
    signal_as_of = _time(sig.get("as_of"))
    if as_of is None or signal_as_of is None:
        raise ValueError("the snapshot needs the assessment as_of and the signal as_of with a timezone")
    direction = {"LONG": 1, "SHORT": -1}.get(sig.get("decision"), 0)
    vetoes: list[dict[str, Any]] = []
    cautions: list[dict[str, Any]] = []

    def veto(code: str, detail: str) -> None:
        vetoes.append({"code": code, "detail": detail})

    def caution(code: str, detail: str) -> None:
        cautions.append({"code": code, "multiplier": CAUTIONS[code], "detail": detail})

    out: dict[str, Any] = {"rules_version": RULES_VERSION, "signal_id": sig.get("id"), "timeframe": timeframe,
                           "direction": sig.get("decision") if direction else None, "entry_reference": None,
                           "stop": None, "take_profits": [], "sizing": None}
    if not direction:
        reasons = sig.get("no_trade_reasons") or []
        veto("signal_no_trade", "the signal is NO TRADE (" + (", ".join(reasons) or "no direction") +
             "): the risk engine never creates a direction")
        return _finish(out, "NO_TRADE", vetoes, cautions, 1.0, inputs, params)

    # ---- the signal
    if sig.get("verified") is False:
        veto("signal_integrity_failed", "the stored signal did not verify (altered or not reproducible)")
    elif sig.get("verified") is None:
        veto("signal_unverifiable", "the signal's rules version cannot be re-computed in this build")
    quality, coverage = sig.get("quality"), sig.get("coverage")
    if not isinstance(quality, int) or quality < params.min_signal_quality:
        veto("signal_quality_below_minimum", f"signal quality {quality} < {params.min_signal_quality}")
    if not isinstance(coverage, (int, float)) or coverage < params.min_signal_coverage:
        veto("signal_coverage_insufficient", f"signal coverage {coverage} < {params.min_signal_coverage:g}")
    age = (as_of - signal_as_of).total_seconds()
    max_age = params.max_signal_age_bars[timeframe] * TF_SECONDS[timeframe]
    if age < 0 or age > max_age:
        veto("signal_stale", f"the signal is {age:g} s old at the assessment (limit {max_age} s = "
                             f"{params.max_signal_age_bars[timeframe]} bar(s) of {timeframe})")

    # ---- market data on the signal timeframe
    market = inputs.get("market") or {}
    entry, atr = dec(market.get("entry_reference")), dec(market.get("atr_14"))
    status = market.get("status")
    if status in (None, "NO_DATA", "INSUFFICIENT_DATA", "ERROR", "error"):
        veto("market_data_unavailable", f"market data on {timeframe}: {status or 'missing'}"
                                        + (f" - {market.get('error')}" if market.get("error") else ""))
    else:
        if (market.get("freshness") or {}).get("status") != "FRESH":
            fr = market.get("freshness") or {}
            veto("market_data_stale", f"last {timeframe} candle closed {fr.get('age_seconds')} s before the assessment "
                                      f"(limit {fr.get('max_age_seconds')} s)")
        count = market.get("candle_count")
        if not isinstance(count, int) or count < params.min_candles:
            veto("market_data_incomplete", f"{count} usable consecutive {timeframe} candles < {params.min_candles} "
                                           "(gaps are never filled: only candles after the last gap count)")
    if entry is None or entry <= 0:
        veto("entry_unavailable", "no valid entry reference (last closed candle)")
        entry = None
    out["entry_reference"] = entry
    if atr is None or atr <= 0:
        veto("atr_unavailable", f"no valid ATR(14) on {timeframe}: a stop is never invented")
        atr = None
    atr_pct = atr / entry * 100 if atr is not None and entry is not None else None
    if atr_pct is not None and atr_pct > Decimal(str(params.max_atr_percent[timeframe])):
        veto("excessive_volatility", f"ATR {_f(atr_pct, 4)} % of price > {params.max_atr_percent[timeframe]:g} % "
                                     f"on {timeframe}")
    if market.get("volatility_state") == "HIGH_VOLATILITY":
        caution("high_volatility", f"ATR percentile {market.get('atr_percentile')} on {timeframe}: in the top 20 % of "
                                   "the last 100 bars")

    # ---- macro event risk (fail closed when unknown)
    macro = inputs.get("macro") or {}
    level = (macro.get("crypto_volatility_risk") or {}).get("level")
    if macro.get("status") == "error":
        veto("macro_risk_unknown", f"macro event risk could not be read: {macro.get('error')}")
    elif (macro.get("coverage") or {}).get("status") != "OK" and params.require_macro_coverage:
        veto("macro_risk_unknown", f"macro calendar coverage {(macro.get('coverage') or {}).get('status')}: event "
                                   "risk unknown")
    if level in RISK_LEVELS and RISK_LEVELS.index(level) >= RISK_LEVELS.index(params.macro_block_level):
        veto("macro_event_risk", f"crypto-volatility event risk {level} is at or above {params.macro_block_level}")
    elif level == "elevated":
        caution("macro_elevated", "an elevated scheduled macro event risk is active")

    # ---- funding (a holding cost; only when reliably known)
    funding = inputs.get("funding") or {}
    rate = dec(funding.get("rate_8h_equivalent")) if funding.get("status") == "OK" else None
    funding_out: dict[str, Any] = {"evaluated": rate is not None, "rate_8h": funding.get("rate_8h_equivalent"),
                                   "reason": None if rate is not None else
                                   f"funding not evaluated: {funding.get('status') or 'missing'}"}
    if rate is not None:
        against = rate * direction  # LONG pays positive funding, SHORT pays negative funding
        funding_out["cost_against_position_8h"] = against
        if against >= Decimal(str(params.funding_veto_8h)):
            veto("funding_cost_excessive", f"funding {format(rate, 'f')} per 8 h against the position >= "
                                           f"{params.funding_veto_8h:g}")
        elif against >= Decimal(str(params.funding_caution_8h)):
            caution("funding_against", f"funding {format(rate, 'f')} per 8 h against the position >= "
                                       f"{params.funding_caution_8h:g}")
    out["funding"] = funding_out

    # ---- stop and targets
    instrument = inputs.get("instrument") or {}
    tick = dec(instrument.get("tick_size")) if instrument.get("tick_size") is not None else None
    if instrument.get("tick_size") is not None and (tick is None or tick <= 0):
        veto("invalid_instrument_input", "the tick size must be a positive number")
        tick = None
    fee = entry * Decimal(str(params.round_trip_fee_bps)) / 10000 if entry is not None else None
    stop_ok = False
    if entry is not None and atr is not None:
        stop = compute_stop(entry=entry, atr=atr, direction=direction, timeframe=timeframe, market=market,
                            as_of=as_of, params=params, tick=tick)
        out["stop"] = stop
        d = stop["distance"]
        lo, hi = params.min_stop_percent[timeframe], params.max_stop_percent[timeframe]
        if stop["price"] <= 0 or d <= 0 or (stop["price"] - entry) * direction >= 0:
            veto("stop_invalid", f"the stop {format(stop['price'], 'f')} is not on the loss side of the entry "
                                 f"{format(entry, 'f')} at a positive distance")
        elif stop["distance_percent"] < lo:
            veto("stop_distance_too_small", f"stop distance {stop['distance_percent']:g} % < {lo:g} % on {timeframe}: "
                                            "inside the noise and the costs")
        elif stop["distance_percent"] > hi:
            veto("stop_distance_too_large", f"stop distance {stop['distance_percent']:g} % > {hi:g} % on {timeframe}")
        else:
            stop_ok = True
        if stop["price"] > 0 and d > 0:
            targets = compute_targets(entry=entry, stop_distance=d, direction=direction,
                                      ratios=params.take_profit_ratios[timeframe], fee=fee, tick=tick)
            out["take_profits"] = targets
            if not all(t["valid"] for t in targets):
                veto("take_profit_invalid", "a target is not on the profit side of the entry at a positive price")
            else:
                best = max(t["reward_risk_after_fees"] for t in targets)
                if best < params.min_reward_risk[timeframe]:
                    veto("insufficient_reward_risk", f"best reward/risk after the assumed fees {best:g} < "
                                                     f"{params.min_reward_risk[timeframe]:g} on {timeframe}")
    out["execution_costs"] = {"assumed_round_trip_fee_bps": params.round_trip_fee_bps,
                              "fee_per_unit": fee, "fee_basis": "an assumption from the configuration, not measured",
                              "spread": "not measured: the project has no order-book data",
                              "slippage": "not measured: the project has no order-book data",
                              "liquidity": "not evaluated: no order-book data (no liquidity or spread veto exists)"}

    # ---- suitability and position size
    suitability = 1.0
    for c in cautions:
        suitability *= c["multiplier"]
    suitability = round(suitability, 6)
    account = inputs.get("account")
    if stop_ok and not vetoes:
        out["sizing"] = size_position(entry=entry, stop_distance=out["stop"]["distance"], fee=fee, account=account,
                                      instrument=instrument, params=params, suitability=suitability)
        sz = out["sizing"]
        if sz["status"] == "blocked":
            veto("position_size_unavailable", sz["reasons"][0]["detail"])
        elif sz["status"] == "unavailable" and params.require_sizing:
            veto("position_size_unavailable", "position sizing is required (risk_require_sizing) but "
                                              f"{', '.join(sz['missing_inputs'])} not supplied")
    else:
        out["sizing"] = {"status": "not_computed", "reasons": [{"code": "assessment_rejected", "detail":
                         "no position size for a rejected assessment"}], "adjustments": [],
                         "missing_inputs": []}
    if vetoes:
        decision = "REJECTED"
    elif suitability < 1 or (out["sizing"] or {}).get("status") == "reduced":
        decision = "REDUCED"
    else:
        decision = "APPROVED"
    return _finish(out, decision, vetoes, cautions, suitability, inputs, params)


def _finish(out: dict[str, Any], decision: str, vetoes: list[dict[str, Any]], cautions: list[dict[str, Any]],
            suitability: float, inputs: dict[str, Any], params: RiskParams) -> dict[str, Any]:
    out.update({"decision": decision, "block_reasons": [v["code"] for v in vetoes], "vetoes": vetoes,
                "cautions": cautions, "suitability": suitability})
    out["explanation"] = explain(out, inputs, params)
    out.update({"not_a_guarantee": NOT_A_GUARANTEE, "unvalidated": UNVALIDATED, "meaning": MEANING})
    return out


def _show(x: Decimal) -> str:
    """A long computed number rounded to 1e-8 for reading (the result keeps the exact value)."""
    return format(x.quantize(MONEY_QUANTUM).normalize(), "f")


def explain(out: dict[str, Any], inputs: dict[str, Any], params: RiskParams) -> dict[str, Any]:
    decision, tf = out["decision"], out["timeframe"]
    lines = []
    stop = out.get("stop")
    if stop:
        entry = format(out["entry_reference"], "f")
        lines.append(f"entry reference {entry} = close of the last {tf} candle closed by the assessment as_of")
        lines.append(f"ATR stop: {stop['atr_multiple']:g} x ATR(14) = {_show(stop['atr_distance'])} from the entry")
        st = stop["structure"] or {}
        if st.get("swing") is not None:
            lines.append(f"structure: swing {format(st['swing'], 'f')} ({st['swing_time']}) with a "
                         f"{params.structure_buffer_atr:g} ATR buffer = {_show(st['distance'])} from the entry"
                         + ("" if st.get("reliable") else f" - ignored: {st['reason']}"))
        else:
            lines.append(f"structure: {st.get('reason')}")
        lines.append(f"stop {format(stop['price'], 'f')} ({stop['method']}: the wider usable distance, "
                     f"{stop['distance_percent']:g} % of the entry; rounded {stop['rounding']})")
    for t in out.get("take_profits") or []:
        lines.append(f"{t['name']} {format(t['price'], 'f')}: {t['ratio']:g}R (reward/risk {t['reward_risk']:g}, "
                     f"{t['reward_risk_after_fees']:g} after the assumed fees)")
    sz = out.get("sizing") or {}
    if sz.get("status") in ("ok", "reduced"):
        lines.append(f"size {format(sz['quantity_base'], 'f')} base units"
                     + (f" = {format(sz['contracts'], 'f')} contracts" if sz.get("contracts") is not None else "")
                     + f", notional {format(sz['notional'], 'f')} USDT ({sz['exposure_percent']:g} % of equity), "
                       f"risk {format(sz['actual_risk_amount'], 'f')} USDT ({sz['actual_risk_percent']:g} %)")
    elif sz.get("reasons"):
        lines.append(f"size: {sz['reasons'][0]['detail']}")
    if decision == "NO_TRADE":
        summary = "NO TRADE: the signal is NO TRADE"
    elif decision == "REJECTED":
        summary = "REJECTED: " + "; ".join(v["code"].replace("_", " ") for v in out["vetoes"])
    else:
        summary = (f"{decision} ({out['direction']} {tf}): stop {format(stop['price'], 'f')}, "
                   + ", ".join(f"{t['name']} {format(t['price'], 'f')}" for t in out["take_profits"])
                   + (f"; suitability {out['suitability']:g} ({', '.join(c['code'] for c in out['cautions'])})"
                      if out["cautions"] else ""))
    return {"summary": summary, "steps": lines, "vetoes": [v["detail"] for v in out["vetoes"]],
            "cautions": [c["detail"] for c in out["cautions"]], "not_a_guarantee": NOT_A_GUARANTEE}


def rules_description(params: RiskParams) -> dict[str, Any]:
    return {"rules_version": RULES_VERSION, "timeframes": list(TIMEFRAMES), "decisions": list(DECISIONS),
            "caution_multipliers": dict(CAUTIONS), "risk_levels": list(RISK_LEVELS), "params": params.as_dict(),
            "contract_type": "linear USDT perpetuals only (OKX *-USDT-SWAP)",
            "formulas": {
                "stop": "entry -/+ max(k x ATR(14), distance to the recent swing + buffer x ATR when within "
                        "structure_max_atr ATR); rounded away from the entry",
                "targets": "entry +/- ratio x stop distance; rounded toward the entry",
                "reward_risk_after_fees": "(target distance - fee per unit) / (stop distance + fee per unit); fee per "
                                          "unit = entry x round_trip_fee_bps / 10000",
                "risk_amount": "account equity x risk % x suitability (capped by the aggregate budget) / 100",
                "quantity": "risk amount / (stop distance + fee per unit), capped at equity x min(max exposure %, "
                            "leverage cap) / entry, rounded down to the lot size",
                "margin_estimate": "notional / requested leverage (only when a leverage is supplied)"},
            "not_a_guarantee": NOT_A_GUARANTEE, "unvalidated": UNVALIDATED, "meaning": MEANING}
