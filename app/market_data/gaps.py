"""Missing-interval detection (pure functions)."""

from dataclasses import dataclass
from datetime import datetime

from app.market_data.timeframes import Timeframe


@dataclass(frozen=True, slots=True)
class GapRange:
    """Missing candles, as inclusive open times of the first and last missing candle."""

    start: datetime
    end: datetime
    missing_count: int


def find_missing_ranges(
    open_times: list[datetime], timeframe: Timeframe, start: datetime, end: datetime
) -> list[GapRange]:
    """Gaps in ``[start, end]`` (inclusive, timeframe-aligned open times).

    ``open_times`` may be unsorted and contain duplicates or values outside the
    window (ignored).
    """
    step = timeframe.delta
    present = sorted({t for t in open_times if start <= t <= end})
    gaps: list[GapRange] = []
    previous = start - step
    for current in [*present, end + step]:
        if current - previous > step:
            first, last = previous + step, current - step
            gaps.append(GapRange(first, last, int((last - first) / step) + 1))
        previous = current
    return gaps
