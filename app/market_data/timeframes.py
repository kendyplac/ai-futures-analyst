"""Exchange-independent timeframes."""

from datetime import UTC, datetime, timedelta
from enum import StrEnum


class Timeframe(StrEnum):
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"

    @property
    def seconds(self) -> int:
        return _SECONDS[self]

    @property
    def milliseconds(self) -> int:
        return _SECONDS[self] * 1000

    @property
    def delta(self) -> timedelta:
        return timedelta(seconds=_SECONDS[self])

    def floor(self, moment: datetime) -> datetime:
        """Start of the candle containing ``moment`` (UTC-aligned)."""
        ts = int(ensure_utc(moment).timestamp())
        return datetime.fromtimestamp(ts - ts % self.seconds, UTC)


_SECONDS = {
    Timeframe.M1: 60,
    Timeframe.M5: 300,
    Timeframe.M15: 900,
    Timeframe.H1: 3600,
    Timeframe.H4: 14400,
    Timeframe.D1: 86400,
}


def ensure_utc(moment: datetime) -> datetime:
    """Return ``moment`` as timezone-aware UTC. Naive datetimes are rejected."""
    if moment.tzinfo is None:
        raise ValueError("naive datetime is not allowed; use timezone-aware UTC")
    return moment.astimezone(UTC)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def from_millis(ms: int) -> datetime:
    """Exact conversion (no float rounding)."""
    return _EPOCH + timedelta(milliseconds=ms)


def to_millis(moment: datetime) -> int:
    return (ensure_utc(moment) - _EPOCH) // timedelta(milliseconds=1)
