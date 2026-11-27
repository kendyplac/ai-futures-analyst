"""Candle persistence."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from app.database.models import MarketCandle
from app.market_data.models import Candle
from app.market_data.timeframes import Timeframe
from app.market_data.validation import validate_candle

_KEY = ("exchange", "symbol", "timeframe")
_VALUE_COLUMNS = (
    "close_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "trade_count",
    "is_final",
    "source",
    "ingested_at",
)
_CHUNK = 500


@dataclass(frozen=True, slots=True)
class SaveResult:
    inserted: int = 0
    updated: int = 0  # provisional rows replaced by newer data
    skipped_duplicates: int = 0  # already stored as final (immutable) or repeated in the batch
    skipped_provisional: int = 0  # provisional candles dropped because not requested


class CandleRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._sessions: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    def _insert(self):
        return sqlite_insert if self._engine.dialect.name == "sqlite" else pg_insert

    # ----------------------------------------------------------------- write

    def save_candles(self, candles: list[Candle], *, include_provisional: bool = False) -> SaveResult:
        """Idempotent upsert.

        * Every candle is validated again before it is stored.
        * Provisional candles are dropped unless ``include_provisional`` is set;
          when stored they are flagged ``is_final = False``.
        * An already-stored final candle is never modified.
        * A stored provisional candle is replaced by newer data.
        """
        skipped_provisional = 0
        unique: dict[tuple, Candle] = {}
        duplicates_in_batch = 0
        for candle in candles:
            if not candle.is_final and not include_provisional:
                skipped_provisional += 1
                continue
            validate_candle(candle)
            key = (candle.exchange, candle.symbol, candle.timeframe.value, candle.open_time)
            if key in unique:
                duplicates_in_batch += 1
            unique[key] = candle  # last occurrence wins

        by_series: dict[tuple, list[Candle]] = defaultdict(list)
        for candle in unique.values():
            by_series[(candle.exchange, candle.symbol, candle.timeframe.value)].append(candle)

        inserted = updated = skipped = 0
        now = datetime.now(UTC)
        with self._sessions() as session:
            for (exchange, symbol, timeframe), series in by_series.items():
                times = [c.open_time for c in series]
                existing = dict(
                    session.execute(
                        select(MarketCandle.open_time, MarketCandle.is_final).where(
                            MarketCandle.exchange == exchange,
                            MarketCandle.symbol == symbol,
                            MarketCandle.timeframe == timeframe,
                            MarketCandle.open_time >= min(times),
                            MarketCandle.open_time <= max(times),
                        )
                    ).all()
                )
                rows = []
                for candle in series:
                    state = existing.get(candle.open_time)
                    if state is True:
                        skipped += 1
                        continue
                    if state is False:
                        updated += 1
                    else:
                        inserted += 1
                    rows.append(
                        {
                            "exchange": exchange,
                            "symbol": symbol,
                            "timeframe": timeframe,
                            "open_time": candle.open_time,
                            "close_time": candle.close_time,
                            "open": candle.open,
                            "high": candle.high,
                            "low": candle.low,
                            "close": candle.close,
                            "volume": candle.volume,
                            "quote_volume": candle.quote_volume,
                            "trade_count": candle.trade_count,
                            "is_final": candle.is_final,
                            "source": candle.source,
                            "ingested_at": now,
                        }
                    )
                for i in range(0, len(rows), _CHUNK):
                    stmt = self._insert()(MarketCandle)
                    stmt = stmt.on_conflict_do_update(
                        index_elements=[*_KEY, "open_time"],
                        set_={c: getattr(stmt.excluded, c) for c in _VALUE_COLUMNS},
                        # Race guard: a final row is never overwritten.
                        where=MarketCandle.is_final.is_(False),
                    )
                    session.execute(stmt, rows[i : i + _CHUNK])
            session.commit()
        return SaveResult(
            inserted=inserted,
            updated=updated,
            skipped_duplicates=skipped + duplicates_in_batch,
            skipped_provisional=skipped_provisional,
        )

    # ------------------------------------------------------------------ read

    def get_candles(
        self,
        exchange: str,
        symbol: str,
        timeframe: Timeframe,
        *,
        limit: int = 100,
        start: datetime | None = None,
        end: datetime | None = None,
        include_provisional: bool = False,
    ) -> list[MarketCandle]:
        """Most recent ``limit`` candles in the window, oldest first."""
        stmt = select(MarketCandle).where(
            MarketCandle.exchange == exchange,
            MarketCandle.symbol == symbol,
            MarketCandle.timeframe == timeframe.value,
        )
        if start is not None:
            stmt = stmt.where(MarketCandle.open_time >= start)
        if end is not None:
            stmt = stmt.where(MarketCandle.open_time <= end)
        if not include_provisional:
            stmt = stmt.where(MarketCandle.is_final.is_(True))
        stmt = stmt.order_by(MarketCandle.open_time.desc()).limit(limit)
        with self._sessions() as session:
            rows = list(session.scalars(stmt))
        rows.reverse()
        return rows

    def list_open_times(
        self,
        exchange: str,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        *,
        final_only: bool = True,
    ) -> list[datetime]:
        stmt = select(MarketCandle.open_time).where(
            MarketCandle.exchange == exchange,
            MarketCandle.symbol == symbol,
            MarketCandle.timeframe == timeframe.value,
            MarketCandle.open_time >= start,
            MarketCandle.open_time <= end,
        )
        if final_only:
            stmt = stmt.where(MarketCandle.is_final.is_(True))
        with self._sessions() as session:
            return sorted(session.scalars(stmt))
