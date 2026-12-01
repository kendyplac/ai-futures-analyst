"""Point-in-time inputs of a risk assessment (Stage 12.5). One ``as_of`` (the assessment time, at or after the signal
was created), every component isolated, nothing invented - a missing or failing part is recorded as such:

* signal - reference fields of the STORED signal (never modified) and whether it still verifies (``signals.verify``);
* market - the Stage 5 analysis (``build_series`` + ``analyze_series``) of the signal's timeframe on candles CLOSED by
  ``as_of``: entry reference (the exact stored close of the last closed candle), ATR(14), ATR percentile and state,
  freshness, the consecutive candle count after the last gap, recent confirmed swing highs / lows;
* funding - the Stage 7.5 overview at ``as_of`` (through the Stage 11 reader ``signals.inputs.derivatives``);
* macro - the Stage 9 event risk at ``as_of`` (through ``signals.inputs.macro``);
* account / instrument - ONLY what the user explicitly supplied for this assessment (validated here; nothing is
  defaulted, nothing is fetched).
"""

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.market_data.timeframes import Timeframe

TF = {"5m": Timeframe.M5, "15m": Timeframe.M15, "1H": Timeframe.H1, "4H": Timeframe.H4}
CANDLES = 1000  # as the signals: enough for every Stage 5 indicator to converge
SWINGS_KEPT = 5
ACCOUNT_FIELDS = ("equity", "risk_percent", "leverage", "open_risk_percent")
INSTRUMENT_FIELDS = ("contract_value", "lot_size", "min_size", "tick_size", "max_leverage")
# decimals allowed per instrument field: contracts x contract value must stay within 18 decimals (exact storage)
INSTRUMENT_DECIMALS = {"contract_value": 9, "lot_size": 9, "min_size": 9, "tick_size": 12, "max_leverage": 4}


class InputError(ValueError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


def _positive(name: str, value: Any, *, minimum: Decimal | None = None, zero_ok: bool = False,
              max_decimals: int = 18) -> str:
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise InputError("invalid_parameter", f"{name} must be a number, not {str(value)[:40]!r}") from None
    if not d.is_finite() or d < 0 or (d == 0 and not zero_ok):
        raise InputError("invalid_parameter", f"{name} must be a finite number {'>= 0' if zero_ok else '> 0'}")
    if minimum is not None and d < minimum:
        raise InputError("invalid_parameter", f"{name} must be at least {minimum}")
    if d.as_tuple().exponent < -max_decimals or (d != 0 and d.adjusted() >= 20):
        raise InputError("invalid_parameter", f"{name} must be below 1e20 with at most {max_decimals} decimals")
    return format(d, "f")


def account_inputs(*, equity: Any = None, risk_percent: Any = None, leverage: Any = None,
                   open_risk_percent: Any = None) -> dict[str, str | None] | None:
    """The account inputs EXPLICITLY supplied, validated; None when none were supplied (no sizing)."""
    given = {"equity": equity, "risk_percent": risk_percent, "leverage": leverage,
             "open_risk_percent": open_risk_percent}
    if all(v is None for v in given.values()):
        return None
    out: dict[str, str | None] = dict.fromkeys(ACCOUNT_FIELDS)
    if equity is not None:
        out["equity"] = _positive("account equity", equity, max_decimals=8)
    if risk_percent is not None:
        out["risk_percent"] = _positive("risk percent", risk_percent, max_decimals=6)
    if leverage is not None:
        out["leverage"] = _positive("leverage", leverage, minimum=Decimal(1), max_decimals=4)
    if open_risk_percent is not None:
        out["open_risk_percent"] = _positive("open risk percent", open_risk_percent, zero_ok=True, max_decimals=6)
    return out


def instrument_inputs(**values: Any) -> dict[str, str | None]:
    """Contract specification EXPLICITLY supplied (e.g. from the exchange's instrument list); never assumed."""
    unknown = set(values) - set(INSTRUMENT_FIELDS)
    if unknown:
        raise InputError("invalid_parameter", f"unknown instrument fields {sorted(unknown)}")
    return {k: (_positive(k.replace("_", " "), values[k], max_decimals=INSTRUMENT_DECIMALS[k])
                if values.get(k) is not None else None) for k in INSTRUMENT_FIELDS}


def _error(exc: Exception) -> dict[str, Any]:
    return {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:240]}


def signal_ref(signal: Any) -> dict[str, Any]:
    from app.signals.service import verify

    r = signal.result or {}
    return {"id": signal.id, "exchange": signal.exchange, "symbol": signal.symbol, "timeframe": signal.timeframe,
            "as_of": signal.as_of, "created_at": signal.created_at, "decision": signal.decision,
            "score": signal.score, "quality": signal.quality, "coverage": r.get("coverage"),
            "rules_version": signal.rules_version, "input_hash": signal.input_hash,
            "no_trade_reasons": [x["rule"] for x in r.get("no_trade_reasons") or []],
            "verified": verify(signal)["verified"]}


def market(engine: Any, *, exchange: str, symbol: str, timeframe: str, as_of: datetime) -> dict[str, Any]:
    from app.database.types import canonical_decimal
    from app.market_data.repository import CandleRepository
    from app.technical_analysis.engine import analyze_series
    from app.technical_analysis.series import build_series

    tf = TF[timeframe]
    rows = CandleRepository(engine).get_candles(exchange, symbol, tf, limit=CANDLES, end=as_of - tf.delta)
    series = build_series(rows, tf, now=as_of)
    r = analyze_series(series, as_of)
    out: dict[str, Any] = {"timeframe": timeframe, "status": r["status"], "candle_count": r["candle_count"],
                           "freshness": r.get("freshness"), "last_close_time": r.get("last_close_time"),
                           "data_quality": {k: (r.get("data_quality") or {}).get(k)
                                            for k in ("missing_candles", "excluded_before_last_gap",
                                                      "unclosed_excluded")},
                           "entry_reference": None, "atr_14": None, "atr_percent": None, "atr_percentile": None,
                           "volatility_state": None, "swing_lows": [], "swing_highs": []}
    if len(series):
        last_open = series.open_time[-1]
        exact = [c.close for c in rows if c.open_time == last_open]  # the stored Decimal, not a float copy
        out["entry_reference"] = canonical_decimal(exact[-1]) if exact else None
    vol = r.get("volatility") or {}
    atr = vol.get("atr_14")
    if atr is not None:
        out["atr_14"] = Decimal(repr(float(atr)))
        out["atr_percent"] = vol.get("atr_percent_of_price")
        out["atr_percentile"] = vol.get("atr_percentile")
        out["volatility_state"] = vol.get("state")
    st = r.get("structure") or {}
    out["pivot_lookback_bars"] = st.get("pivot_lookback_bars")
    for key in ("swing_lows", "swing_highs"):  # confirmed pivots: every confirming bar closed by as_of
        out[key] = [{"time": s["time"], "price": Decimal(repr(float(s["price"])))}
                    for s in (st.get(key) or [])[-SWINGS_KEPT:]]
    return out


def funding(engine: Any, settings: Any, *, exchange: str, symbol: str, timeframe: str,
            as_of: datetime) -> dict[str, Any]:
    from app.signals.inputs import derivatives

    return {"status_source": "Stage 7.5 overview",
            **derivatives(engine, settings, exchange=exchange, symbol=symbol, timeframe=timeframe, as_of=as_of)["funding"]}


def macro(engine: Any, settings: Any, *, as_of: datetime) -> dict[str, Any]:
    from app.signals.inputs import macro as macro_reader

    m = macro_reader(engine, settings, as_of=as_of)
    return {k: m[k] for k in ("status", "contract_version", "coverage", "crypto_volatility_risk", "active_events")}


def gather(engine: Any, settings: Any, *, signal: Any, as_of: datetime, account: dict[str, Any] | None,
           instrument: dict[str, Any] | None) -> dict[str, Any]:
    """The full snapshot of one assessment; each component isolated."""
    from app.derivatives.api import exact_json

    readers = {
        "market": lambda: market(engine, exchange=signal.exchange, symbol=signal.symbol, timeframe=signal.timeframe,
                                 as_of=as_of),
        "funding": lambda: funding(engine, settings, exchange=signal.exchange, symbol=signal.symbol,
                                   timeframe=signal.timeframe, as_of=as_of),
        "macro": lambda: macro(engine, settings, as_of=as_of),
    }
    out: dict[str, Any] = {"assessment": {"as_of": as_of, "timeframe": signal.timeframe},
                           "signal": signal_ref(signal)}
    for name, read in readers.items():
        try:
            out[name] = read()
        except Exception as exc:  # noqa: BLE001 - isolated: recorded, the other parts still count
            out[name] = _error(exc)
    out["account"] = account
    out["instrument"] = {k: v for k, v in (instrument or {}).items() if v is not None}
    return exact_json(out)
