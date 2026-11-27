"""Technical indicators as pure functions (no I/O, no state).

Conventions
-----------
* Inputs are sequences of finite floats ordered oldest -> newest. Non-finite input raises
  ``ValueError`` - values are never silently replaced by zeros.
* Outputs have the same length as the input and contain ``None`` wherever the indicator is
  not defined yet (warm-up) or is mathematically undefined (e.g. RSI of a flat series).
* ``warmup(...)`` helpers give the index of the first defined value, so callers can report
  exactly how many candles an indicator needs.

Formulas follow the standard definitions (Wilder for RSI/ATR/ADX, Appel for MACD, Bollinger
with population standard deviation, Granville for OBV); details in docs/ANALYSIS.md.
"""

import math
from collections.abc import Sequence
from datetime import datetime

Series = list[float | None]


def _require_finite(name: str, values: Sequence[float]) -> None:
    for i, v in enumerate(values):
        if v is None or not math.isfinite(v):
            raise ValueError(f"{name}[{i}] is not a finite number")


def _require_period(n: int) -> None:
    if not isinstance(n, int) or n < 1:
        raise ValueError("period must be a positive integer")


def _same_length(*seqs: Sequence) -> int:
    lengths = {len(s) for s in seqs}
    if len(lengths) != 1:
        raise ValueError("input series must have the same length")
    return lengths.pop()


# --------------------------------------------------------------------------- averages


def sma(values: Sequence[float], n: int) -> Series:
    """Simple moving average; first value at index n-1."""
    _require_period(n)
    _require_finite("values", values)
    out: Series = [None] * len(values)
    window = 0.0
    for i, v in enumerate(values):
        window += v
        if i >= n:
            window -= values[i - n]
        if i >= n - 1:
            out[i] = window / n
    return out


def ema(values: Sequence[float | None], n: int) -> Series:
    """Exponential moving average, alpha = 2 / (n + 1), seeded with the SMA of the first n values.

    Leading ``None`` values are allowed (used for the MACD signal line); after the first
    number the input must be gap-free. First value at index ``first_number + n - 1``.
    """
    _require_period(n)
    out: Series = [None] * len(values)
    start = next((i for i, v in enumerate(values) if v is not None), None)
    if start is None:
        return out
    body = values[start:]
    _require_finite("values", body)  # type: ignore[arg-type]
    if len(body) < n:
        return out
    alpha = 2.0 / (n + 1)
    current = sum(body[:n]) / n  # type: ignore[arg-type]
    out[start + n - 1] = current
    for i in range(start + n, len(values)):
        current = alpha * values[i] + (1 - alpha) * current  # type: ignore[operator]
        out[i] = current
    return out


# ----------------------------------------------------------------------------- momentum


def rsi(close: Sequence[float], n: int = 14) -> Series:
    """Wilder's RSI. First value at index n (needs n price changes).

    avg_gain/avg_loss start as simple means of the first n changes, then
    avg = (prev * (n - 1) + current) / n.  RSI = 100 - 100 / (1 + avg_gain / avg_loss).
    avg_loss == 0 -> 100; avg_gain == avg_loss == 0 (flat prices) -> undefined (None).
    """
    _require_period(n)
    _require_finite("close", close)
    out: Series = [None] * len(close)
    if len(close) <= n:
        return out
    gains = [max(close[i] - close[i - 1], 0.0) for i in range(1, len(close))]
    losses = [max(close[i - 1] - close[i], 0.0) for i in range(1, len(close))]
    avg_gain = sum(gains[:n]) / n
    avg_loss = sum(losses[:n]) / n
    out[n] = _rsi_value(avg_gain, avg_loss)
    for i in range(n + 1, len(close)):
        avg_gain = (avg_gain * (n - 1) + gains[i - 1]) / n
        avg_loss = (avg_loss * (n - 1) + losses[i - 1]) / n
        out[i] = _rsi_value(avg_gain, avg_loss)
    return out


def _rsi_value(avg_gain: float, avg_loss: float) -> float | None:
    if avg_loss == 0:
        return None if avg_gain == 0 else 100.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def macd(close: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9) -> dict[str, Series]:
    """MACD line = EMA(fast) - EMA(slow); signal = EMA(signal) of the MACD line; histogram = line - signal.

    MACD line from index slow-1; signal/histogram from index slow + signal - 2.
    """
    if fast >= slow:
        raise ValueError("fast period must be shorter than slow period")
    ef, es = ema(close, fast), ema(close, slow)
    line: Series = [None if a is None or b is None else a - b for a, b in zip(ef, es)]
    sig = ema(line, signal)
    hist: Series = [None if a is None or b is None else a - b for a, b in zip(line, sig)]
    return {"macd": line, "signal": sig, "histogram": hist}


# --------------------------------------------------------------------------- volatility


def true_range(high: Sequence[float], low: Sequence[float], close: Sequence[float]) -> Series:
    """TR_t = max(H-L, |H-C_prev|, |L-C_prev|); undefined at index 0 (no previous close)."""
    length = _same_length(high, low, close)
    for name, s in (("high", high), ("low", low), ("close", close)):
        _require_finite(name, s)
    out: Series = [None] * length
    for i in range(1, length):
        out[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
    return out


def atr(high: Sequence[float], low: Sequence[float], close: Sequence[float], n: int = 14) -> Series:
    """Wilder's ATR. First value at index n = mean(TR_1..TR_n); then (prev*(n-1) + TR)/n."""
    _require_period(n)
    tr = true_range(high, low, close)
    out: Series = [None] * len(tr)
    if len(tr) <= n:
        return out
    current = sum(tr[1 : n + 1]) / n  # type: ignore[arg-type]
    out[n] = current
    for i in range(n + 1, len(tr)):
        current = (current * (n - 1) + tr[i]) / n  # type: ignore[operator]
        out[i] = current
    return out


def adx(high: Sequence[float], low: Sequence[float], close: Sequence[float], n: int = 14) -> dict[str, Series]:
    """Wilder's ADX with +DI / -DI.

    +DM = up if up > down and up > 0 else 0 (up = H_t - H_{t-1}, down = L_{t-1} - L_t), -DM mirrored.
    TR, +DM, -DM are Wilder-smoothed sums: first = sum over bars 1..n, then S - S/n + x.
    DI = 100 * smoothed DM / smoothed TR (from index n); DX = 100 * |+DI - -DI| / (+DI + -DI).
    ADX first value at index 2n-1 = mean(DX_n..DX_{2n-1}); then (prev*(n-1) + DX)/n.
    When +DI + -DI == 0 (no directional movement) DX is taken as 0, as in TA-Lib.
    """
    _require_period(n)
    tr = true_range(high, low, close)
    length = len(tr)
    plus_di: Series = [None] * length
    minus_di: Series = [None] * length
    adx_out: Series = [None] * length
    if length <= n:
        return {"adx": adx_out, "plus_di": plus_di, "minus_di": minus_di}
    pdm = [0.0] * length
    mdm = [0.0] * length
    for i in range(1, length):
        up, down = high[i] - high[i - 1], low[i - 1] - low[i]
        pdm[i] = up if up > down and up > 0 else 0.0
        mdm[i] = down if down > up and down > 0 else 0.0
    s_tr = sum(tr[1 : n + 1])  # type: ignore[arg-type]
    s_p, s_m = sum(pdm[1 : n + 1]), sum(mdm[1 : n + 1])
    dx: Series = [None] * length
    for i in range(n, length):
        if i > n:
            s_tr = s_tr - s_tr / n + tr[i]  # type: ignore[operator]
            s_p = s_p - s_p / n + pdm[i]
            s_m = s_m - s_m / n + mdm[i]
        pdi = 100.0 * s_p / s_tr if s_tr > 0 else 0.0
        mdi = 100.0 * s_m / s_tr if s_tr > 0 else 0.0
        plus_di[i], minus_di[i] = pdi, mdi
        total = pdi + mdi
        dx[i] = 100.0 * abs(pdi - mdi) / total if total > 0 else 0.0
    first = 2 * n - 1
    if length > first:
        current = sum(dx[n : first + 1]) / n  # type: ignore[arg-type]
        adx_out[first] = current
        for i in range(first + 1, length):
            current = (current * (n - 1) + dx[i]) / n  # type: ignore[operator]
            adx_out[i] = current
    return {"adx": adx_out, "plus_di": plus_di, "minus_di": minus_di}


def bollinger(close: Sequence[float], n: int = 20, k: float = 2.0) -> dict[str, Series]:
    """Bollinger Bands: middle = SMA(n); upper/lower = middle +/- k * population stdev(n).

    bandwidth = (upper - lower) / middle; percent_b = (close - lower) / (upper - lower)
    (None when the bands have zero width or the middle is 0).
    """
    _require_period(n)
    mid = sma(close, n)
    length = len(close)
    upper: Series = [None] * length
    lower: Series = [None] * length
    bandwidth: Series = [None] * length
    pct_b: Series = [None] * length
    for i in range(n - 1, length):
        m = mid[i]
        window = close[i - n + 1 : i + 1]
        sd = math.sqrt(max(sum((x - m) ** 2 for x in window) / n, 0.0))  # type: ignore[operator]
        upper[i], lower[i] = m + k * sd, m - k * sd  # type: ignore[operator]
        width = upper[i] - lower[i]  # type: ignore[operator]
        bandwidth[i] = width / m if m else None  # type: ignore[operator]
        pct_b[i] = (close[i] - lower[i]) / width if width > 0 else None  # type: ignore[operator]
    return {"middle": mid, "upper": upper, "lower": lower, "bandwidth": bandwidth, "percent_b": pct_b}


def log_return_std(close: Sequence[float], n: int) -> Series:
    """Sample standard deviation of the last n log returns (per bar). First value at index n."""
    _require_period(n)
    _require_finite("close", close)
    if any(c <= 0 for c in close):
        raise ValueError("close prices must be positive for log returns")
    out: Series = [None] * len(close)
    rets = [math.log(close[i] / close[i - 1]) for i in range(1, len(close))]
    if n < 2:
        return out
    for i in range(n, len(close)):
        window = rets[i - n : i]
        mean = sum(window) / n
        out[i] = math.sqrt(sum((r - mean) ** 2 for r in window) / (n - 1))
    return out


# ------------------------------------------------------------------------------- volume


def relative_volume(volume: Sequence[float], n: int = 20) -> Series:
    """volume_t / mean(volume_{t-n} .. volume_{t-1}) - the current bar is NOT in its own baseline.

    First value at index n; None where the baseline volume is 0.
    """
    _require_period(n)
    _require_finite("volume", volume)
    out: Series = [None] * len(volume)
    window = sum(volume[:n]) if len(volume) >= n else 0.0
    for i in range(n, len(volume)):
        if i > n:
            window += volume[i - 1] - volume[i - n - 1]
        base = window / n
        out[i] = volume[i] / base if base > 0 else None
    return out


def obv(close: Sequence[float], volume: Sequence[float]) -> list[float]:
    """On-Balance Volume, starting at 0 on the first bar of the window (the level is relative)."""
    length = _same_length(close, volume)
    _require_finite("close", close)
    _require_finite("volume", volume)
    out = [0.0] * length
    for i in range(1, length):
        if close[i] > close[i - 1]:
            out[i] = out[i - 1] + volume[i]
        elif close[i] < close[i - 1]:
            out[i] = out[i - 1] - volume[i]
        else:
            out[i] = out[i - 1]
    return out


def session_vwap(
    open_times: Sequence[datetime],
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    volume: Sequence[float],
) -> Series:
    """Session VWAP anchored at 00:00 UTC: cumsum(typical * volume) / cumsum(volume), typical = (H+L+C)/3.

    Resets at every UTC day boundary. Values before the first full session in the window are
    still computed from the session's available bars; callers must flag that (see engine).
    None while the session's cumulative volume is 0.
    """
    length = _same_length(open_times, high, low, close, volume)
    for name, s in (("high", high), ("low", low), ("close", close), ("volume", volume)):
        _require_finite(name, s)
    out: Series = [None] * length
    day = None
    pv = vol = 0.0
    for i in range(length):
        d = open_times[i].date()
        if d != day:
            day, pv, vol = d, 0.0, 0.0
        typical = (high[i] + low[i] + close[i]) / 3.0
        pv += typical * volume[i]
        vol += volume[i]
        out[i] = pv / vol if vol > 0 else None
    return out


# ------------------------------------------------------------------------------ helpers


def last_defined(series: Sequence[float | None]) -> float | None:
    """Value at the LAST position (latest candle); None if undefined there."""
    return series[-1] if series else None


def percentile_rank(history: Sequence[float], value: float) -> float:
    """Share (0..100) of history values strictly below ``value`` plus half of the ties."""
    if not history:
        raise ValueError("history must not be empty")
    below = sum(1 for h in history if h < value)
    equal = sum(1 for h in history if h == value)
    return 100.0 * (below + 0.5 * equal) / len(history)


# Index of the first defined output (number of candles needed = index + 1).
WARMUP = {
    "ema_20": 19,
    "ema_50": 49,
    "ema_200": 199,
    "rsi_14": 14,
    "macd": 33,  # signal/histogram; the MACD line alone needs 26 candles
    "atr_14": 14,
    "adx_14": 27,
    "bollinger_20_2": 19,
    "volume_sma_20": 19,
    "relative_volume_20": 20,
    "obv": 0,
    "vwap_session": 0,
}


# --------------------------------------------------------------------- convergence
#
# EMA-type indicators (EMA, MACD, and Wilder's RSI/ATR/ADX) start from a seed (an SMA) and keep a
# fraction (1 - alpha)^k of it k bars later. While that fraction is large the value depends on
# WHERE the analysed window starts - two windows ending at the same candle give different values.
# A value is treated as converged once the seed contributes at most CONVERGENCE_TOLERANCE.

CONVERGENCE_TOLERANCE = 0.01


def _ema_decay(n: int) -> float:
    return 1.0 - 2.0 / (n + 1)


def _wilder_decay(n: int) -> float:
    return (n - 1) / n


def seed_weight(name: str, available: int) -> float | None:
    """Share of the initial seed still contained in the latest value (None if not computed yet)."""
    def w(decay: float, seed_index: int) -> float | None:
        bars = available - 1 - seed_index
        return None if bars < 0 else decay ** bars

    if name in ("ema_20", "ema_50", "ema_200"):
        n = int(name.split("_")[1])
        return w(_ema_decay(n), n - 1)
    if name in ("rsi_14", "atr_14"):
        return w(_wilder_decay(14), 14)
    if name == "adx_14":  # DI smoothing seeded at 14, ADX smoothing seeded at 27
        parts = [w(_wilder_decay(14), 14), w(_wilder_decay(14), 27)]
        return None if None in parts else max(parts)  # type: ignore[type-var]
    if name == "macd":  # slow EMA seeded at 25, signal EMA seeded at 33
        parts = [w(_ema_decay(26), 25), w(_ema_decay(9), 33)]
        return None if None in parts else max(parts)  # type: ignore[type-var]
    return 0.0  # SMA / Bollinger / rolling / cumulative: no seed dependence beyond the warm-up


def converged_candles(name: str) -> int:
    """Smallest number of candles for which seed_weight(name) <= CONVERGENCE_TOLERANCE."""
    n = WARMUP[name] + 1
    while (sw := seed_weight(name, n)) is not None and sw > CONVERGENCE_TOLERANCE:
        n += 1
    return n
