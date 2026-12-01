"""Historical data coverage and quality (Stage 13.5): what is stored, from when to when, what is missing, and what
looks wrong - per symbol, timeframe and source. Read-only; nothing is filled, repaired or invented.

Candles (per symbol x timeframe): first / last open time, bars, expected bars over that span on the UTC grid,
missing bars and gap %, gap ranges and the largest gap, provisional (not final) bars, sources, timestamps off the
grid, zero-volume bars, OHLC inconsistencies, and statistical outliers (descriptive warnings, never removed):

* return outliers: |close-to-close return| above ``OUTLIER_MAD`` x the median absolute deviation of the series;
* range outliers: (high - low) / close above ``OUTLIER_RANGE`` x the median range.

Derivatives (per symbol x dataset x source): open interest and long/short bars, settled funding, liquidations and
the liquidation stream's coverage intervals - first / last time, rows, expected rows at the series' own interval,
missing and gap %, provisional rows and the publication lag (``available_at - period_end``).

Chronological order and duplicates: every query is ordered by time and the stores have unique keys per instant, so a
duplicate cannot exist; the report still checks strictly increasing times and says so.
"""

from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from statistics import median
from typing import Any

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

OUTLIER_MAD = 12.0
OUTLIER_RANGE = 10.0
GAP_WARN_PERCENT = 1.0
CANDLE_TIMEFRAMES = ("5m", "15m", "1h", "4h", "1d")


def _f(x: Any, places: int = 4) -> float | None:
    return None if x is None else round(float(x), places)


def _gaps(times: list[datetime], step: timedelta) -> list[tuple[datetime, datetime, int]]:
    out = []
    for a, b in pairwise(times):
        if b - a > step:
            out.append((a + step, b - step, int((b - a) / step) - 1))
    return out


def candle_coverage(rows: list[Any], tf_value: str, *, now: datetime) -> dict[str, Any]:
    """Coverage and quality of one stored candle series (rows ordered by open time)."""
    from app.market_data.timeframes import Timeframe

    tf = Timeframe(tf_value)
    if not rows:
        return {"timeframe": tf_value, "bars": 0, "first": None, "last": None,
                "warnings": ["no data stored"]}
    times = [r.open_time for r in rows]
    ordered = all(a < b for a, b in pairwise(times))
    expected = int((times[-1] - times[0]) / tf.delta) + 1
    gaps = _gaps(times, tf.delta)
    missing = sum(g[2] for g in gaps)
    off_grid = sum(1 for t in times if tf.floor(t) != t)
    provisional = sum(1 for r in rows if not r.is_final)
    zero_volume = sum(1 for r in rows if r.volume == 0)
    bad_ohlc = sum(1 for r in rows if r.high < max(r.open, r.close) or r.low > min(r.open, r.close) or r.low <= 0)
    closes = [Decimal(r.close) for r in rows]
    rets = [float(b / a - 1) for a, b in pairwise(closes) if a > 0]
    ranges = [float((Decimal(r.high) - Decimal(r.low)) / Decimal(r.close)) for r in rows if r.close > 0]
    ret_out, range_out = [], []
    if len(rets) >= 30:
        med = median(rets)
        mad = median(abs(x - med) for x in rets) or 1e-12
        ret_out = [(times[i + 1], rets[i]) for i in range(len(rets)) if abs(rets[i] - med) > OUTLIER_MAD * mad]
        mr = median(ranges) or 1e-12
        range_out = [(times[i], ranges[i]) for i in range(len(ranges)) if ranges[i] > OUTLIER_RANGE * mr]
    sources = Counter(r.source for r in rows)
    lag = now - (times[-1] + tf.delta)
    warnings = []
    gap_pct = missing / expected * 100
    if gap_pct > GAP_WARN_PERCENT:
        warnings.append(f"{gap_pct:.2f} % of bars missing ({missing} in {len(gaps)} gaps)")
    elif missing:
        warnings.append(f"{missing} bars missing in {len(gaps)} gaps")
    if provisional:
        warnings.append(f"{provisional} provisional (not final) bars stored")
    if off_grid or not ordered:
        warnings.append("timestamps off the UTC grid or out of order")
    if bad_ohlc:
        warnings.append(f"{bad_ohlc} bars with inconsistent OHLC")
    if ret_out or range_out:
        warnings.append(f"{len(ret_out)} return and {len(range_out)} range outliers (descriptive; kept as stored)")
    if lag > tf.delta * 2:
        warnings.append(f"the last closed bar ended {int(lag.total_seconds() // 60)} min ago (not current)")
    largest = max(gaps, key=lambda g: g[2]) if gaps else None
    return {"timeframe": tf_value, "first": times[0], "last": times[-1], "bars": len(rows), "expected_bars": expected,
            "missing_bars": missing, "gap_percent": round(gap_pct, 4), "gap_ranges": len(gaps),
            "largest_gap": {"from": largest[0], "to": largest[1], "bars": largest[2]} if largest else None,
            "gaps": [{"from": a, "to": b, "bars": n} for a, b, n in gaps[:20]],
            "provisional_bars": provisional, "zero_volume_bars": zero_volume, "inconsistent_ohlc_bars": bad_ohlc,
            "off_grid_timestamps": off_grid, "strictly_increasing": ordered, "duplicates": 0,
            "duplicates_basis": "impossible: unique key (exchange, symbol, timeframe, open_time)",
            "return_outliers": [{"time": t, "return": _f(x, 6)} for t, x in sorted(ret_out, key=lambda y: -abs(y[1]))[:5]],
            "return_outlier_count": len(ret_out),
            "range_outliers": [{"time": t, "range": _f(x, 6)} for t, x in sorted(range_out, key=lambda y: -y[1])[:5]],
            "range_outlier_count": len(range_out), "sources": dict(sources),
            "last_ingested_at": max(r.ingested_at for r in rows), "warnings": warnings}


def series_coverage(rows: list[Any], *, time_attr: str, step: timedelta | None, now: datetime,
                    lag_from: str | None = None) -> dict[str, Any]:
    """Coverage of one derivatives series (rows ordered by ``time_attr``)."""
    if not rows:
        return {"rows": 0, "first": None, "last": None, "warnings": ["no data stored"]}
    times = [getattr(r, time_attr) for r in rows]
    ordered = all(a < b for a, b in pairwise(times))
    out: dict[str, Any] = {"first": times[0], "last": times[-1], "rows": len(rows), "strictly_increasing": ordered,
                           "provisional_rows": sum(1 for r in rows if not r.is_final)}
    warnings = []
    if step is not None:
        expected = int((times[-1] - times[0]) / step) + 1
        gaps = _gaps(times, step)
        missing = sum(g[2] for g in gaps)
        out.update({"interval_seconds": int(step.total_seconds()), "expected_rows": expected,
                    "missing_rows": missing, "gap_percent": round(missing / expected * 100, 4),
                    "gap_ranges": len(gaps), "gaps": [{"from": a, "to": b, "rows": n} for a, b, n in gaps[:20]]})
        if missing:
            warnings.append(f"{missing} rows missing in {len(gaps)} gaps ({missing / expected * 100:.2f} %)")
    if lag_from:
        lags = [(r.available_at - getattr(r, lag_from)).total_seconds() for r in rows]
        out["publication_lag_seconds"] = {"median": median(lags), "max": max(lags)}
    if out["provisional_rows"]:
        warnings.append(f"{out['provisional_rows']} provisional rows (hidden from analytics until final)")
    if not ordered:
        warnings.append("times out of order")
    out["warnings"] = warnings
    return out


def report(engine: Engine, *, symbols: list[str], now: datetime, exchange: str = "okx",
           timeframes: tuple[str, ...] = CANDLE_TIMEFRAMES) -> dict[str, Any]:
    """The full coverage report (read-only)."""
    from app.database import models as m
    from app.market_data.repository import CandleRepository
    from app.market_data.timeframes import Timeframe

    repo = CandleRepository(engine)
    candles = []
    for symbol in symbols:
        for tfv in timeframes:
            rows = repo.get_candles(exchange, symbol, Timeframe(tfv), limit=10_000_000)
            candles.append({"symbol": symbol, **candle_coverage(rows, tfv, now=now)})
    derivatives = []
    with Session(engine) as session:
        for symbol in symbols:
            currency = symbol.split("-")[0]
            for dataset, model, scopes in (("open_interest", m.DerivativeOpenInterest, (symbol,)),
                                           ("long_short", m.DerivativeLongShortRatio, (symbol, currency))):
                keys = session.execute(select(model.source, model.period_seconds, func.count(model.id))
                                       .where(model.exchange == exchange, model.symbol.in_(scopes))
                                       .group_by(model.source, model.period_seconds)).all()
                for source, period, _ in sorted(keys):
                    rows = list(session.scalars(select(model).where(
                        model.exchange == exchange, model.symbol.in_(scopes), model.source == source,
                        model.period_seconds == period).order_by(model.slot_time)))
                    if period:
                        cov = series_coverage(rows, time_attr="period_end", step=timedelta(seconds=period), now=now,
                                              lag_from="period_end")
                    else:
                        cov = series_coverage(rows, time_attr="event_time", step=None, now=now)
                    derivatives.append({"symbol": symbol, "dataset": dataset, "source": source,
                                        "scope": rows[0].symbol if rows else None,
                                        "period_seconds": period, **cov})
            settled = list(session.scalars(select(m.DerivativeFundingRate).where(
                m.DerivativeFundingRate.exchange == exchange, m.DerivativeFundingRate.symbol == symbol,
                m.DerivativeFundingRate.kind == "settled").order_by(m.DerivativeFundingRate.funding_time)))
            intervals = Counter(r.interval_seconds for r in settled if r.interval_seconds)
            step = timedelta(seconds=intervals.most_common(1)[0][0]) if intervals else None
            derivatives.append({"symbol": symbol, "dataset": "funding", "source": "settled",
                                "period_seconds": int(step.total_seconds()) if step else None,
                                **series_coverage(settled, time_attr="funding_time", step=step, now=now)})
            liq = session.execute(select(func.count(m.DerivativeLiquidation.id), func.min(m.DerivativeLiquidation.event_time),
                                         func.max(m.DerivativeLiquidation.event_time))
                                  .where(m.DerivativeLiquidation.exchange == exchange,
                                         m.DerivativeLiquidation.symbol == symbol)).one()
            derivatives.append({"symbol": symbol, "dataset": "liquidations", "source": "stream", "rows": liq[0],
                                "first": liq[1], "last": liq[2],
                                "warnings": [] if liq[0] else ["no liquidations stored (stream not run)"]})
        streams = list(session.scalars(select(m.DerivativeCoverageInterval).where(
            m.DerivativeCoverageInterval.exchange == exchange).order_by(m.DerivativeCoverageInterval.started_at)))
    covered = sum((((s.ended_at or s.last_seen_at) - s.started_at).total_seconds() for s in streams), 0.0)
    warnings = [f"{c['symbol']} {c['timeframe']}: {w}" for c in candles for w in c["warnings"]]
    warnings += [f"{d['symbol']} {d['dataset']} {d['source']}: {w}" for d in derivatives for w in d.get("warnings", [])]
    return {"generated_at": now, "exchange": exchange, "symbols": symbols, "timezone": "UTC",
            "candles": candles, "derivatives": derivatives,
            "liquidation_stream_coverage": {"intervals": len(streams), "covered_hours": round(covered / 3600, 2)},
            "warnings": warnings,
            "notes": ["Nothing is filled or repaired: gaps are reported, outliers are flagged and kept as stored.",
                      "Expected bars are counted on the UTC grid between the first and last stored bar of a series."]}


def summary_table(rep: dict[str, Any]) -> list[dict[str, Any]]:
    """One compact row per series, for the CLI and the research report."""
    rows = []
    for c in rep["candles"]:
        rows.append({"symbol": c["symbol"], "dataset": "candles", "series": c["timeframe"], "first": c["first"],
                     "last": c["last"], "rows": c["bars"], "missing": c.get("missing_bars"),
                     "gap_percent": c.get("gap_percent"), "warnings": len(c["warnings"])})
    for d in rep["derivatives"]:
        rows.append({"symbol": d["symbol"], "dataset": d["dataset"],
                     "series": f"{d['source']}" + (f" ({d['period_seconds']} s)" if d.get("period_seconds") else ""),
                     "first": d.get("first"), "last": d.get("last"), "rows": d.get("rows"),
                     "missing": d.get("missing_rows"), "gap_percent": d.get("gap_percent"),
                     "warnings": len(d.get("warnings", []))})
    return rows


__all__ = ["CANDLE_TIMEFRAMES", "UTC", "candle_coverage", "report", "series_coverage", "summary_table"]
