"""Stream data integrity: dedupe, ordering, closed-candle persistence, gap detection.

Rules (all unit-tested):

* only ``confirm = 1`` candles are written to the database - interim updates live in memory
  and in the status snapshot, so the database sees one write per closed candle;
* a candle at or before the last confirmed open time is a duplicate / stale update and is
  ignored, so late or repeated messages can never overwrite newer data;
* an update for an older bar than the one already open is ignored;
* a jump of more than one bar between confirmed candles - or a new bar appearing while the
  previous bar was never confirmed - is a gap: it is counted and handed to the recovery
  callback, which refills it from REST;
* if the database write fails the series is queued for REST recovery instead of being lost.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from app.market_data.models import Candle, Ticker
from app.market_data.repository import CandleRepository
from app.market_data.stream.state import StreamState, iso
from app.market_data.timeframes import Timeframe

logger = logging.getLogger(__name__)

GapCallback = Callable[[str, Timeframe], None]


class StreamProcessor:
    def __init__(
        self,
        *,
        state: StreamState,
        repository: CandleRepository,
        on_gap: GapCallback,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._state = state
        self._repo = repository
        self._on_gap = on_gap
        self._clock = clock
        self._confirmed: dict[tuple[str, str], datetime] = {}  # newest confirmed open_time
        self._open_bar: dict[tuple[str, str], datetime] = {}  # open_time of the bar being formed

    # -------------------------------------------------------------- ticker

    def handle_ticker(self, ticker: Ticker) -> None:
        st, now = self._state, self._clock()
        known = st.tickers.get(ticker.symbol)
        if known is not None and ticker.ts < known[0].ts:
            st.count("out_of_order_ignored")
            return
        st.tickers[ticker.symbol] = (ticker, now)
        st.last_ticker_at = st.last_data_at = now
        st.count("tickers")

    # -------------------------------------------------------------- candle

    async def handle_candle(self, candle: Candle) -> None:
        st, now = self._state, self._clock()
        key = (candle.symbol, candle.timeframe.value)
        st.last_candle_message_at = st.last_data_at = now
        st.count("candle_updates")
        confirmed = self._confirmed.get(key)

        if not candle.is_final:
            if confirmed is not None and candle.open_time <= confirmed:
                st.count("out_of_order_ignored")  # late update of a bar that is already closed
                return
            current = self._open_bar.get(key)
            if current is not None and candle.open_time < current:
                st.count("out_of_order_ignored")
                return
            if current is not None and candle.open_time > current:
                # A newer bar started but the previous one was never confirmed: its final
                # candle was lost. Recover it from REST.
                st.count("gaps_detected")
                self._on_gap(candle.symbol, candle.timeframe)
            self._open_bar[key] = candle.open_time
            st.open_candles[key] = (candle, now)
            return

        # Confirmed (closed) candle.
        if confirmed is not None and candle.open_time <= confirmed:
            st.count("duplicates_ignored" if candle.open_time == confirmed else "out_of_order_ignored")
            return
        gap = confirmed is not None and candle.open_time - confirmed > candle.timeframe.delta
        try:
            result = await asyncio.to_thread(self._repo.save_candles, [candle])
        except Exception as exc:  # noqa: BLE001
            st.count("persist_errors")
            logger.error("Saving confirmed candle failed (%s); queued for REST recovery", type(exc).__name__)
            self._on_gap(candle.symbol, candle.timeframe)
            return
        self._confirmed[key] = candle.open_time
        if gap:
            # Queue recovery only after this candle is stored, so the live candle is the one kept.
            st.count("gaps_detected")
            self._on_gap(candle.symbol, candle.timeframe)
        if self._open_bar.get(key) is not None and self._open_bar[key] <= candle.open_time:
            self._open_bar.pop(key, None)
            st.open_candles.pop(key, None)
        st.count("confirmed_saved", result.inserted)
        if result.skipped_duplicates:
            st.count("duplicates_ignored", result.skipped_duplicates)
        st.last_confirmed = {
            "symbol": candle.symbol,
            "timeframe": candle.timeframe.value,
            "open_time": iso(candle.open_time),
            "close": format(candle.close, "f"),
            "saved_at": iso(now),
        }
