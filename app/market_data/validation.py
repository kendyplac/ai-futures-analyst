"""Candle sanity checks. Invalid candles are never stored."""

from decimal import Decimal

from app.market_data.models import Candle
from app.market_data.timeframes import to_millis

# Must match the Numeric(30, 10) columns: more decimals would be silently rounded.
MAX_DECIMAL_PLACES = 10


class CandleValidationError(ValueError):
    pass


def _check_decimal(name: str, value: Decimal, *, allow_zero: bool) -> None:
    if not value.is_finite():
        raise CandleValidationError(f"{name} is not finite")
    if value < 0 or (value == 0 and not allow_zero):
        raise CandleValidationError(f"{name} must be {'>= 0' if allow_zero else '> 0'}")
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and -exponent > MAX_DECIMAL_PLACES:
        # Trailing zeros are fine; real extra precision is not.
        if value != value.quantize(Decimal(1).scaleb(-MAX_DECIMAL_PLACES)):
            raise CandleValidationError(f"{name} has more than {MAX_DECIMAL_PLACES} decimals")


def validate_candle(candle: Candle) -> None:
    for name in ("open", "high", "low", "close"):
        _check_decimal(name, getattr(candle, name), allow_zero=False)
    _check_decimal("volume", candle.volume, allow_zero=True)
    if candle.quote_volume is not None:
        _check_decimal("quote_volume", candle.quote_volume, allow_zero=True)
    if candle.trade_count is not None and candle.trade_count < 0:
        raise CandleValidationError("trade_count must be >= 0")
    if candle.high < candle.low:
        raise CandleValidationError("high < low")
    if candle.high < max(candle.open, candle.close):
        raise CandleValidationError("high below open/close")
    if candle.low > min(candle.open, candle.close):
        raise CandleValidationError("low above open/close")

    tf_ms = candle.timeframe.milliseconds
    open_ms = to_millis(candle.open_time)
    close_ms = to_millis(candle.close_time)
    if open_ms % tf_ms != 0:
        raise CandleValidationError("open_time is not aligned to the timeframe (UTC)")
    if not open_ms < close_ms < open_ms + tf_ms:
        raise CandleValidationError("close_time is not inside the candle period")
