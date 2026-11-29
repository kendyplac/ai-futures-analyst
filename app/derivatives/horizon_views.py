"""Stage 7.5-C.1: read side of the horizon analytics (B.1 / B.2 / B.3) for the API. Reads the database only.

Each view reads ONE series of ONE instrument from ``DerivativesRepository`` as known at ``as_of`` (``Knowledge.AVAILABLE``:
``available_at <= as_of``, final rows only), passes the rows unchanged to the pure analytics and returns their
results unchanged (``as_dict()``) in a small envelope. Nothing is recomputed here: statuses, reasons, coverage,
caveats and limitations are the analytics' own. Horizons are fixed (``alignment.HORIZONS``: 1h, 4h, 24h).

Thresholds come from the settings, with the formulas of the existing Stage 7.2-7.4 views, and are reported in
``parameters``:
* open interest / long-short (bar series): max age = the metric's freshness setting + one bar + the finality grace
  (a final bar is stored only after its end + grace; this also satisfies the analytics' "at least one bar" rule);
* funding: max age = the funding freshness setting (settled: the analytics add the latest funding interval, as
  ``funding_view``); estimate tolerance = the same setting - it must stay below the smallest horizon;
* liquidations: max silence = the liquidation freshness setting; minimum coverage = the liquidation coverage setting.

Lookback (the oldest slot read), so that a horizon is never missing its start because of the read window:
* bar series: as_of - (largest horizon + max age + one bar): the latest usable bar may be max age old and the
  start bar of the largest horizon begins one horizon and one bar before it;
* funding: as_of - 48 h: a settled start lies at most 24 h + max age + interval (<= 8 h on OKX) back, an estimate
  start at most 24 h + max age + tolerance;
* liquidations: [as_of - largest horizon, as_of) and the stream coverage as known at as_of for that window.

Price + open interest (Stage 7.5-C.2, ``price_oi_view``): the OI bars as above plus the stored candles of the
mapped timeframe (``alignment.map_timeframe``: 1H -> 1h, 4H -> 4h, 1Dutc -> 1d; OKX candles are requested with
``BAR_MAP``, whose 1d bar is OKX "1Dutc", so they are UTC-aligned). Candles are read from the same lookback start
up to open_time <= as_of - one bar, i.e. only candles that have ENDED by as_of (a candle still forming at as_of is not
even read, so no count reveals it), final only, enough of them for the span, and paired by ``alignment.align``: a candle counts only if
final, consistent and ENDED by as_of (market time); its ``ingested_at`` is not consulted - the same "what the
market had published" basis as the OI rows. A period without a verified candle mapping (e.g. OKX 1D, UTC+8) reads
no candles and is reported UNALIGNED / UNSUPPORTED by the analytics.

Not a signal, not a forecast, not a recommendation.
"""

from datetime import datetime, timedelta
from typing import Any

from app.derivatives.alignment import HORIZONS, map_timeframe
from app.derivatives.freshness import Metric, max_age_seconds
from app.derivatives.funding_changes import MEANING as FUNDING_MEANING
from app.derivatives.funding_changes import funding_changes
from app.derivatives.liquidation_windows import MEANING as LIQUIDATION_MEANING
from app.derivatives.liquidation_windows import liquidation_windows
from app.derivatives.liquidations import DATASET as LIQUIDATION_DATASET
from app.derivatives.liquidations import SCOPE as LIQUIDATION_SCOPE
from app.derivatives.long_short import DATASETS as LS_DATASETS
from app.derivatives.long_short import dataset_periods, series_source
from app.derivatives.long_short_changes import MEANING as LS_MEANING
from app.derivatives.long_short_changes import long_short_changes
from app.derivatives.models import finality_grace
from app.derivatives.oi_price import MEANING as OI_MEANING
from app.derivatives.oi_price import open_interest_changes, price_oi_analysis
from app.derivatives.open_interest import history_source
from app.derivatives.repository import DerivativesRepository, Knowledge
from app.market_data.okx import OkxSwapAdapter
from app.market_data.repository import CandleRepository

LARGEST_HORIZON = timedelta(seconds=max(HORIZONS.values()))
FUNDING_LOOKBACK = timedelta(hours=48)
KNOWLEDGE_NOTE = ("Values are as known at as_of by available_at - what the exchange had published by then - not what "
                  "this bot had already received; data exists only for periods in which the collectors ran.")
THRESHOLD_NOTE = "Freshness / coverage thresholds come from the settings and are listed in 'parameters'."


class HorizonConfigError(RuntimeError):
    """The settings give a threshold the analytics cannot use (a server configuration problem, not a bad request)."""


def _envelope(*, exchange: str, symbol: str, as_of: datetime, series: dict[str, Any], parameters: dict[str, Any],
              results: dict[str, Any], meaning: str) -> dict[str, Any]:
    return {"exchange": exchange, "symbol": symbol, "as_of": as_of, "series": series,
            "parameters": {"horizons": dict(HORIZONS), "knowledge": Knowledge.AVAILABLE.value, **parameters},
            "results": {name: result.as_dict() for name, result in results.items()},
            "meaning": meaning, "limitations": [KNOWLEDGE_NOTE, THRESHOLD_NOTE]}


def _bar_max_age(settings: Any, metric: Metric, period_seconds: int) -> int:
    return max_age_seconds(settings, metric) + period_seconds + int(finality_grace(settings).total_seconds())


def open_interest_changes_view(repo: DerivativesRepository, settings: Any, *, exchange: str, symbol: str,
                               period: str, as_of: datetime, unit: str = "coin") -> dict[str, Any]:
    """OI change per horizon of ONE OKX history series (an OI bar period; snapshots have no bars)."""
    seconds = OkxSwapAdapter.OI_HISTORY_PERIODS.get(period)
    if seconds is None:
        raise ValueError(f"timeframe must be an OKX open-interest bar period, one of "
                         f"{list(OkxSwapAdapter.OI_HISTORY_PERIODS)} (snapshots have no bars to compare)")
    source = history_source(period)
    max_age = _bar_max_age(settings, Metric.OPEN_INTEREST, seconds)
    start = as_of - (LARGEST_HORIZON + timedelta(seconds=max_age + seconds))
    rows = repo.query("open_interest", exchange=exchange, symbol=symbol, as_of=as_of, start=start,
                      filters={"source": source, "period_seconds": seconds})
    results = open_interest_changes(rows, period, as_of=as_of, max_age_seconds=max_age, unit=unit)
    return _envelope(exchange=exchange, symbol=symbol, as_of=as_of,
                     series={"timeframe": period, "source": source, "period_seconds": seconds, "unit": unit},
                     parameters={"max_age_seconds": max_age, "lookback_start": start, "rows_read": len(rows)},
                     results=results, meaning=OI_MEANING)


def long_short_changes_view(repo: DerivativesRepository, settings: Any, *, exchange: str, symbol: str, dataset: str,
                            period: str, as_of: datetime) -> dict[str, Any]:
    """Ratio change per horizon of ONE long/short series (dataset + bar period)."""
    seconds = dataset_periods(dataset).get(period)  # ValueError for an unknown dataset
    if seconds is None:
        raise ValueError(f"timeframe {period!r} is not offered for {dataset}; supported: {list(dataset_periods(dataset))}")
    spec = LS_DATASETS[dataset]
    source = series_source(dataset, period)
    max_age = _bar_max_age(settings, Metric.LONG_SHORT, seconds)
    start = as_of - (LARGEST_HORIZON + timedelta(seconds=max_age + seconds))
    rows = repo.query("long_short", exchange=exchange, symbol=symbol, as_of=as_of, start=start,
                      filters={"scope": spec.scope.value, "metric": spec.metric.value, "source": source,
                               "period_seconds": seconds})
    results = long_short_changes(rows, dataset, period, as_of=as_of, max_age_seconds=max_age)
    return _envelope(exchange=exchange, symbol=symbol, as_of=as_of,
                     series={"dataset": dataset, "scope": spec.scope.value, "metric": spec.metric.value,
                             "measures": spec.measures, "timeframe": period, "source": source, "period_seconds": seconds},
                     parameters={"max_age_seconds": max_age, "lookback_start": start, "rows_read": len(rows)},
                     results=results, meaning=LS_MEANING)


def funding_changes_view(repo: DerivativesRepository, settings: Any, *, exchange: str, symbol: str, kind: str,
                         as_of: datetime) -> dict[str, Any]:
    """Funding level and change per horizon of ONE kind (settled: realized_rate; estimate: rate)."""
    max_age = max_age_seconds(settings, Metric.FUNDING)
    tolerance = None
    if kind == "estimate":
        tolerance = max_age
        if tolerance >= min(HORIZONS.values()):
            raise HorizonConfigError(f"derivatives_freshness_funding_seconds ({tolerance}) is used as the estimate "
                                     f"tolerance and must be below the smallest horizon ({min(HORIZONS.values())} s)")
    start = as_of - FUNDING_LOOKBACK
    rows = repo.query("funding", exchange=exchange, symbol=symbol, as_of=as_of, start=start, filters={"kind": kind})
    results = funding_changes(rows, kind, as_of=as_of, max_age_seconds=max_age, tolerance_seconds=tolerance)
    return _envelope(exchange=exchange, symbol=symbol, as_of=as_of, series={"kind": kind},
                     parameters={"max_age_seconds": max_age, "tolerance_seconds": tolerance, "lookback_start": start,
                                 "rows_read": len(rows)},
                     results=results, meaning=FUNDING_MEANING)


def liquidation_windows_view(repo: DerivativesRepository, settings: Any, *, exchange: str, symbol: str,
                             as_of: datetime) -> dict[str, Any]:
    """Observed liquidations per horizon window [as_of - h, as_of) of ONE instrument, with stream coverage."""
    max_silence = max_age_seconds(settings, Metric.LIQUIDATIONS)
    min_coverage = settings.derivatives_liquidations_min_coverage
    start = as_of - LARGEST_HORIZON
    rows = repo.query(LIQUIDATION_DATASET, exchange=exchange, symbol=symbol, as_of=as_of, start=start, end=as_of)
    intervals = repo.coverage(exchange=exchange, dataset=LIQUIDATION_DATASET, scope=LIQUIDATION_SCOPE, start=start,
                              end=as_of, as_of=as_of)
    results = liquidation_windows(rows, intervals, exchange=exchange, symbol=symbol, as_of=as_of,
                                  max_silence_seconds=max_silence, min_coverage=min_coverage)
    return _envelope(exchange=exchange, symbol=symbol, as_of=as_of,
                     series={"dataset": LIQUIDATION_DATASET, "coverage_scope": LIQUIDATION_SCOPE},
                     parameters={"max_silence_seconds": max_silence, "min_coverage": min_coverage,
                                 "lookback_start": start, "rows_read": len(rows), "coverage_intervals": len(intervals)},
                     results=results, meaning=LIQUIDATION_MEANING)


CANDLE_NOTE = ("Price is the close of the final candle that ends when the open-interest bar ends, used by market time "
               "(ended by as_of), not by when it was stored; OKX's open-interest bar value is the exchange's own "
               "snapshot shortly before the bar end.")


def price_oi_view(repo: DerivativesRepository, candles: CandleRepository, settings: Any, *, exchange: str, symbol: str,
                  period: str, as_of: datetime, unit: str = "coin") -> dict[str, Any]:
    """Price change vs OI change per horizon of ONE instrument and ONE OKX OI bar period (Stage 7.5-B.1 analytics)."""
    seconds = OkxSwapAdapter.OI_HISTORY_PERIODS.get(period)
    if seconds is None:
        raise ValueError(f"timeframe must be an OKX open-interest bar period, one of "
                         f"{list(OkxSwapAdapter.OI_HISTORY_PERIODS)} (snapshots have no bars to compare)")
    source = history_source(period)
    max_age = _bar_max_age(settings, Metric.OPEN_INTEREST, seconds)
    start = as_of - (LARGEST_HORIZON + timedelta(seconds=max_age + seconds))
    rows = repo.query("open_interest", exchange=exchange, symbol=symbol, as_of=as_of, start=start,
                      filters={"source": source, "period_seconds": seconds})
    mapping = map_timeframe(period)
    candle_rows: list[Any] = []
    candle_limit = None
    if mapping.aligned:  # otherwise the analytics refuse the period; no candles are needed
        tf = mapping.candle_timeframe
        candle_limit = int((as_of - start) / tf.delta) + 2  # every candle that can start in [start, as_of]
        # end filters open_time: open_time <= as_of - bar <=> the candle ends (close_time + 1 ms) by as_of
        candle_rows = candles.get_candles(exchange, symbol, tf, limit=candle_limit, start=start, end=as_of - tf.delta)
    results = price_oi_analysis(rows, candle_rows, period, as_of=as_of, max_age_seconds=max_age, unit=unit)
    out = _envelope(exchange=exchange, symbol=symbol, as_of=as_of,
                    series={"timeframe": period, "source": source, "period_seconds": seconds, "unit": unit,
                            "candle_timeframe": mapping.candle_timeframe.value if mapping.candle_timeframe else None,
                            "alignment": mapping.as_dict()},
                    parameters={"max_age_seconds": max_age, "lookback_start": start, "rows_read": len(rows),
                                "candles_read": len(candle_rows), "candle_limit": candle_limit},
                    results=results, meaning=OI_MEANING)
    out["limitations"].append(CANDLE_NOTE)
    return out
