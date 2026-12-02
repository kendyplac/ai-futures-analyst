"""OKX public market-data adapter for USDT-margined perpetual swaps (no API keys).

Official REST domain: ``https://www.okx.com``. Endpoints used (public, GET):

* ``/api/v5/public/time``              connectivity / server time
* ``/api/v5/public/instruments``       instrument list (``instType=SWAP``)
* ``/api/v5/market/candles``           recent candles (newest first, max 300/request)
* ``/api/v5/market/history-candles``   older candles (newest first, max 100/request)
* ``/api/v5/market/ticker``            last price and 24h volume
* ``/api/v5/public/funding-rate``      funding rate
* ``/api/v5/public/open-interest``     open interest
* ``/api/v5/public/mark-price``        mark price
* ``/api/v5/market/index-tickers``     index price

Wire-format facts below were checked against REAL responses from this endpoint
(recorded in ``tests/fixtures/okx_real_*.json``):

* Every response is ``{"code": "0", "msg": "", "data": [...]}``. Errors come with
  HTTP 200 and a non-"0" ``code`` (e.g. 51001 unknown instrument).
* Candle row: ``[ts, o, h, l, c, vol_contracts, vol_base, vol_quote, confirm]``,
  newest first. ``confirm`` "1" = closed, "0" = still forming (provisional); the
  exchange's flag is used instead of any local clock.
* Linear USDT swaps: ``vol_contracts * ctVal = vol_base`` (checked: 44038.44 * 0.01
  = 440.3844 BTC). We store base-asset volume so it is comparable with Binance.
* Bar ``1D`` opens at 16:00 UTC (UTC+8 day); ``1Dutc`` opens at 00:00 UTC, so
  ``1Dutc`` is used for our 1d timeframe.
* ``instCategory``: "1" crypto, "3" tokenized stocks, "4" commodities.
"""

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from typing import Any

import httpx

from app.config import Settings
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.http_base import HttpExchangeAdapter
from app.market_data.models import (
    Candle,
    ConnectivityReport,
    ContractInfo,
    FundingRate,
    FundingRateSettlement,
    FundingRateSnapshot,
    FundingRateSnapshotBatch,
    LongShortBucket,
    MarkPrice,
    OpenInterest,
    OpenInterestBucket,
    OpenInterestSnapshot,
    OpenInterestSnapshotBatch,
    OrderBook,
    Ticker,
)
from app.market_data.rate_limit import WeightRateLimiter
from app.market_data.timeframes import Timeframe, from_millis, to_millis
from app.market_data.validation import CandleValidationError, validate_candle

# Long/short dataset -> source tag (the source also names the bar size, so 1D and 1Dutc never mix).
LS_SOURCE_TAGS: dict[str, str] = {"accounts": "contract", "top_accounts": "top_acct", "top_positions": "top_pos",
                                  "currency_accounts": "ccy"}

# Our Timeframe -> OKX "bar" parameter. NOTE "1Dutc": plain "1D" is UTC+8 aligned.
BAR_MAP: dict[Timeframe, str] = {
    Timeframe.M1: "1m",
    Timeframe.M5: "5m",
    Timeframe.M15: "15m",
    Timeframe.H1: "1H",
    Timeframe.H4: "4H",
    Timeframe.D1: "1Dutc",
}

RECENT_PAGE = 300  # /market/candles max rows per request
HISTORY_PAGE = 100  # /market/history-candles max rows per request
MAX_CANDLES_PER_CALL = 1500
MAX_REQUESTS_PER_CALL = 100  # safety net

# OKX body-level error codes we treat specially (everything else non-"0" -> HTTP_ERROR).
_RATE_LIMIT_CODES = {"50011", "50061"}  # too many requests
_SERVER_CODES = {"50001", "50013", "50026"}  # service unavailable / system busy
_TIMEOUT_CODES = {"50004"}
_REGION_CODES = {"51155"}  # local compliance restriction (mapping not verified live)

_ONE_MS = timedelta(milliseconds=1)
_ASSET_CLASSES = {"1": "crypto", "3": "equity", "4": "commodity"}


def _dec(value: Any, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"bad decimal in {field}") from None
    if not number.is_finite():
        raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"non-finite {field}")
    return number


def _opt_dec(value: Any, field: str) -> Decimal | None:
    return None if value in ("", None) else _dec(value, field)


def _required(row: dict[str, Any], name: str) -> Any:
    """A required field: absent, null or empty string is 'missing' (never read as zero)."""
    value = row.get(name)
    if value in (None, ""):
        raise KeyError(name)
    return value


def _opt_positive_dec(value: Any, field: str) -> Decimal | None:
    """Optional contract-spec number: missing -> None; present but not > 0 -> malformed."""
    number = _opt_dec(value, field)
    if number is not None and number <= 0:
        raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"non-positive {field}")
    return number


def _opt_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _ts(value: Any, field: str) -> datetime:
    try:
        return from_millis(int(value))
    except (TypeError, ValueError, OverflowError):
        raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"bad timestamp in {field}") from None


class OkxSwapAdapter(HttpExchangeAdapter):
    name = "okx"
    source = "okx_rest_v5"
    pagination = "backward"  # OKX returns the newest rows first and pages with `after`

    def __init__(
        self,
        *,
        base_url: str = "https://www.okx.com",
        client: httpx.Client | None = None,
        timeout_seconds: float = 10.0,
        max_retries: int = 4,
        backoff_base_seconds: float = 1.0,
        backoff_max_seconds: float = 30.0,
        jitter: float = 0.1,
        requests_per_2s: int = 8,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        rate_limiter: WeightRateLimiter | None = None,
    ) -> None:
        sleep = sleep or time.sleep
        super().__init__(
            base_url=base_url,
            client=client,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            backoff_base_seconds=backoff_base_seconds,
            backoff_max_seconds=backoff_max_seconds,
            jitter=jitter,
            sleep=sleep,
            clock=clock,
            rate_limiter=rate_limiter
            or WeightRateLimiter(requests_per_2s, sleep=sleep, window_seconds=2.0),
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> "OkxSwapAdapter":
        return cls(
            base_url=settings.okx_base_url,
            timeout_seconds=settings.request_timeout_seconds,
            max_retries=settings.retry_max_attempts,
            backoff_base_seconds=settings.retry_backoff_base_seconds,
            backoff_max_seconds=settings.retry_backoff_max_seconds,
            requests_per_2s=settings.okx_rate_limit_requests_per_2s,
        )

    # ------------------------------------------------------------ envelope

    def _check_payload(self, data: Any) -> ExchangeError | None:
        if not isinstance(data, dict) or "code" not in data or not isinstance(data.get("data"), list):
            return ExchangeError(FailureCategory.MALFORMED_RESPONSE, "unexpected envelope")
        code = str(data["code"])
        if code == "0":
            return None
        detail = f"okx_code={code}"
        if code in _RATE_LIMIT_CODES:
            return ExchangeError(FailureCategory.RATE_LIMITED, detail)
        if code in _SERVER_CODES:
            return ExchangeError(FailureCategory.SERVER_ERROR, detail)
        if code in _TIMEOUT_CODES:
            return ExchangeError(FailureCategory.TIMEOUT, detail)
        if code in _REGION_CODES:
            return ExchangeError(FailureCategory.REGIONAL_RESTRICTION, detail)
        return ExchangeError(FailureCategory.HTTP_ERROR, detail)

    def _rows(self, path: str, params: dict[str, Any]) -> list[Any]:
        return self._get_json(path, params, weight=1)["data"]

    def _first_row(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        rows = self._rows(path, params)
        if not rows or not isinstance(rows[0], dict):
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "empty or invalid data")
        return rows[0]

    # --------------------------------------------------------- connectivity

    def server_time(self) -> datetime:
        row = self._first_row("/api/v5/public/time", {})
        return _ts(row.get("ts"), "ts")

    def check_connectivity(self) -> ConnectivityReport:
        started = time.monotonic()
        try:
            server_time = self.server_time()
        except ExchangeError as exc:
            return ConnectivityReport(ok=False, exchange=self.name, failure_category=exc.category)
        latency_ms = int((time.monotonic() - started) * 1000)
        skew = to_millis(server_time) - to_millis(self._clock())
        return ConnectivityReport(
            ok=True,
            exchange=self.name,
            server_time=server_time,
            clock_skew_ms=skew,
            latency_ms=latency_ms,
        )

    # ----------------------------------------------------------- instruments

    def list_contracts(self) -> list[ContractInfo]:
        """All SWAP instruments, normalized so the shared universe filter applies."""
        contracts = []
        for raw in self._rows("/api/v5/public/instruments", {"instType": "SWAP"}):
            if not isinstance(raw, dict) or not isinstance(raw.get("instId"), str):
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "instrument entry invalid")
            family = str(raw.get("instFamily", ""))
            base, _, quote = family.partition("-")
            live = raw.get("state") == "live" and raw.get("ruleType", "normal") == "normal"
            list_time = raw.get("listTime")
            contracts.append(
                ContractInfo(
                    symbol=raw["instId"],
                    base_asset=base,
                    # Inverse swaps (BTC-USD-SWAP) settle in the coin and are not USDT-quoted.
                    quote_asset=quote if raw.get("ctType") == "linear" else "USD",
                    contract_type="PERPETUAL" if raw.get("instType") == "SWAP" else "OTHER",
                    status="TRADING" if live else f"{raw.get('state')}/{raw.get('ruleType')}",
                    onboard_date=_ts(list_time, "listTime") if list_time else None,
                    asset_class=_ASSET_CLASSES.get(str(raw.get("instCategory")), "other"),
                    contract_value=_opt_positive_dec(raw.get("ctVal"), "ctVal"),
                    contract_value_ccy=_opt_text(raw.get("ctValCcy")),
                    contract_multiplier=_opt_positive_dec(raw.get("ctMult"), "ctMult"),
                    settle_ccy=_opt_text(raw.get("settleCcy")),
                    contract_kind=_opt_text(raw.get("ctType")),
                )
            )
        return contracts

    # Contract fields position sizing and price rounding depend on (Stage 14.1), kept as the exchange's strings.
    SPEC_FIELDS = ("instId", "instType", "state", "ruleType", "ctType", "settleCcy", "ctVal", "ctValCcy", "ctMult",
                   "lotSz", "minSz", "tickSz", "lever", "listTime", "maxMktSz", "maxLmtSz")

    def fetch_instrument_specs(self, symbols: list[str] | None = None) -> dict[str, dict[str, str | None]]:
        """The published contract specification of each SWAP (all of them, or only ``symbols``): one public request.
        Values are returned as published - never converted, rounded or defaulted (a missing field is None)."""
        wanted = None if symbols is None else {s.strip().upper() for s in symbols}
        out: dict[str, dict[str, str | None]] = {}
        for raw in self._rows("/api/v5/public/instruments", {"instType": "SWAP"}):
            if not isinstance(raw, dict) or not isinstance(raw.get("instId"), str):
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "instrument entry invalid")
            if wanted is None or raw["instId"] in wanted:
                out[raw["instId"]] = {k: _opt_text(raw.get(k)) for k in self.SPEC_FIELDS}
        return out

    ORDER_BOOK_MAX_DEPTH = 400  # documented maximum levels per side of /api/v5/market/books

    def fetch_order_book(self, symbol: str, depth: int = 400) -> OrderBook:
        """A public order-book snapshot (``/api/v5/market/books``): up to ``depth`` levels per side, sizes in
        contracts. Read-only market data for measuring spread and depth - this project never places orders."""
        if not 1 <= depth <= self.ORDER_BOOK_MAX_DEPTH:
            raise ValueError(f"depth must be 1..{self.ORDER_BOOK_MAX_DEPTH}")
        row = self._first_row("/api/v5/market/books", {"instId": symbol, "sz": depth})

        def side(name: str) -> tuple[tuple[Decimal, Decimal], ...]:
            levels = row.get(name)
            if not isinstance(levels, list):
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"missing {name}")
            out = []
            for lvl in levels:
                if not isinstance(lvl, list) or len(lvl) < 2:
                    raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"invalid {name} level")
                price, size = _dec(lvl[0], f"{name}.price"), _dec(lvl[1], f"{name}.size")
                if price <= 0 or size < 0:
                    raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"invalid {name} level values")
                out.append((price, size))
            return tuple(out)

        bids, asks = side("bids"), side("asks")
        if any(a[0] <= b[0] for a, b in pairwise(bids)) or any(b[0] <= a[0] for a, b in pairwise(asks)):
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "order book levels out of order")
        if bids and asks and bids[0][0] >= asks[0][0]:
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "crossed order book")
        return OrderBook(exchange=self.name, symbol=symbol, bids=bids, asks=asks,
                         ts=_ts(row.get("ts"), "ts"), source="okx_rest_books")

    # --------------------------------------------------------------- candles

    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        limit: int = 500,
    ) -> list[Candle]:
        """Newest ``limit`` candles with open time in ``[start_time, end_time]``, ascending.

        Pages backwards with ``after`` (OKX returns newest first): first through
        ``/market/candles`` (recent data), then ``/market/history-candles``.
        """
        bar = BAR_MAP.get(timeframe)
        if bar is None:
            raise ExchangeError(FailureCategory.UNSUPPORTED, f"timeframe {timeframe}")
        if not 1 <= limit <= MAX_CANDLES_PER_CALL:
            raise ValueError(f"limit must be between 1 and {MAX_CANDLES_PER_CALL}")
        start_ms = to_millis(start_time) if start_time else None
        cursor = to_millis(end_time) + 1 if end_time else None  # `after` is exclusive
        collected: dict[int, Candle] = {}
        use_recent = True

        for _ in range(MAX_REQUESTS_PER_CALL):
            remaining = limit - len(collected)
            if remaining <= 0:
                break
            page = min(RECENT_PAGE if use_recent else HISTORY_PAGE, remaining)
            path = "/api/v5/market/candles" if use_recent else "/api/v5/market/history-candles"
            params: dict[str, Any] = {"instId": symbol, "bar": bar, "limit": page}
            if cursor is not None:
                params["after"] = cursor
            rows = self._rows(path, params)
            if not rows:
                if use_recent:
                    use_recent = False  # recent window exhausted; continue in history
                    continue
                break
            parsed = [self._parse_candle(symbol, timeframe, row) for row in rows]
            oldest_ms = min(to_millis(c.open_time) for c in parsed)
            if cursor is not None and oldest_ms >= cursor:
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "pagination did not advance")
            reached_start = False
            for candle in parsed:
                open_ms = to_millis(candle.open_time)
                if start_ms is not None and open_ms < start_ms:
                    reached_start = True
                    continue
                if end_time is not None and open_ms > to_millis(end_time):
                    continue
                collected[open_ms] = candle
            if reached_start:
                break
            cursor = oldest_ms
            if len(rows) < page:
                if use_recent:
                    use_recent = False
                else:
                    break  # history has nothing older
        return [collected[k] for k in sorted(collected)]

    def _parse_candle(self, symbol: str, timeframe: Timeframe, row: Any) -> Candle:
        try:
            return build_candle(symbol, timeframe, row, exchange=self.name, source=self.source)
        except CANDLE_ERRORS as exc:
            raise ExchangeError(
                FailureCategory.MALFORMED_RESPONSE, f"invalid candle: {exc}"
            ) from None

    # ------------------------------------------------- ticker / derivatives

    def fetch_ticker(self, symbol: str) -> Ticker:
        row = self._first_row("/api/v5/market/ticker", {"instId": symbol})
        return self._ticker(row)

    def fetch_tickers(self) -> dict[str, Ticker]:
        """All SWAP tickers in one request (e.g. for later liquidity ranking)."""
        rows = self._rows("/api/v5/market/tickers", {"instType": "SWAP"})
        return {t.symbol: t for t in (self._ticker(r) for r in rows if isinstance(r, dict))}

    def _ticker(self, row: dict[str, Any]) -> Ticker:
        try:
            return Ticker(
                exchange=self.name,
                symbol=str(row["instId"]),
                last_price=_dec(row["last"], "last"),
                # volCcy24h = base-asset volume for linear swaps (vol24h is in contracts)
                volume_24h_base=_dec(row["volCcy24h"], "volCcy24h"),
                ts=_ts(row["ts"], "ts"),
                source=self.source,
            )
        except KeyError as exc:
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"missing {exc}") from None

    def fetch_funding_rate(self, symbol: str) -> FundingRate:
        row = self._first_row("/api/v5/public/funding-rate", {"instId": symbol})
        try:
            next_time = row.get("nextFundingTime")
            return FundingRate(
                exchange=self.name,
                symbol=str(row["instId"]),
                rate=_dec(row["fundingRate"], "fundingRate"),
                funding_time=_ts(row["fundingTime"], "fundingTime"),
                next_funding_time=_ts(next_time, "nextFundingTime") if next_time else None,
                ts=_ts(row["ts"], "ts"),
                source=self.source,
            )
        except KeyError as exc:
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"missing {exc}") from None

    # ----------------------------------------------------- funding (Stage 7.1)

    FUNDING_HISTORY_MAX_LIMIT = 400  # documented maximum rows per funding-rate-history request

    def fetch_funding_rates_all(self) -> FundingRateSnapshotBatch:
        """Current funding view of every perpetual in ONE request (``instId=ANY``).

        Each row is validated on its own: a malformed row is reported in ``rejected`` and does not
        discard the valid rows. The response also contains inverse and X-Perps instruments; the
        caller filters by its own instrument universe.
        """
        rows = self._rows("/api/v5/public/funding-rate", {"instId": "ANY"})
        items: list[FundingRateSnapshot] = []
        rejected: dict[str, str] = {}
        for n, row in enumerate(rows):
            inst = row.get("instId") if isinstance(row, dict) else None
            label = inst if isinstance(inst, str) and inst else f"<row {n}>"
            try:
                items.append(self._funding_snapshot(row))
            except ExchangeError as exc:
                rejected[label] = exc.detail or exc.category.value
        return FundingRateSnapshotBatch(items=items, rejected=rejected)

    def _funding_snapshot(self, row: Any) -> FundingRateSnapshot:
        if not isinstance(row, dict):
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "funding row is not an object")
        try:
            symbol = row["instId"]
            if not isinstance(symbol, str) or not symbol:
                raise KeyError("instId")
            opt_ts = lambda name: _ts(row[name], name) if row.get(name) not in (None, "") else None  # noqa: E731
            return FundingRateSnapshot(
                exchange=self.name,
                symbol=symbol,
                inst_type=str(row.get("instType", "")),
                rate=_dec(_required(row, "fundingRate"), "fundingRate"),
                funding_time=_ts(_required(row, "fundingTime"), "fundingTime"),
                next_funding_time=opt_ts("nextFundingTime"),
                prev_funding_time=opt_ts("prevFundingTime"),
                settled_rate=_opt_dec(row.get("settFundingRate"), "settFundingRate"),
                settle_state=_opt_text(row.get("settState")),
                method=_opt_text(row.get("method")),
                formula_type=_opt_text(row.get("formulaType")),
                ts=_ts(_required(row, "ts"), "ts"),
                source="okx_rest_funding_rate",
            )
        except KeyError as exc:
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"missing {exc}") from None

    def fetch_funding_rate_history(self, symbol: str, *, after: datetime | None = None,
                                   limit: int = FUNDING_HISTORY_MAX_LIMIT) -> list[FundingRateSettlement]:
        """Settled funding periods of ``symbol``, newest first, strictly EARLIER than ``after``
        (OKX pagination cursor; None = the newest). One request; the caller pages. OKX keeps about
        three months of funding history."""
        if not 1 <= limit <= self.FUNDING_HISTORY_MAX_LIMIT:
            raise ValueError(f"limit must be 1..{self.FUNDING_HISTORY_MAX_LIMIT}")
        params: dict[str, Any] = {"instId": symbol, "limit": str(limit)}
        if after is not None:
            params["after"] = str(to_millis(after))
        out = []
        for row in self._rows("/api/v5/public/funding-rate-history", params):
            if not isinstance(row, dict):
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "funding history row is not an object")
            try:
                if row["instId"] != symbol:
                    raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "funding history for another instrument")
                out.append(FundingRateSettlement(
                    exchange=self.name,
                    symbol=symbol,
                    funding_time=_ts(_required(row, "fundingTime"), "fundingTime"),
                    rate=_dec(_required(row, "fundingRate"), "fundingRate"),
                    realized_rate=_opt_dec(row.get("realizedRate"), "realizedRate"),
                    method=_opt_text(row.get("method")),
                    formula_type=_opt_text(row.get("formulaType")),
                    source="okx_rest_funding_history",
                ))
            except KeyError as exc:
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"missing {exc}") from None
        return out

    # ----------------------------------------------------- open interest (Stage 7.2)

    OI_HISTORY_MAX_LIMIT = 100  # documented maximum rows per open-interest-history request
    # Documented fixed-length bar sizes. 6H..1W are aligned to UTC+8 (a "1D" bar starts 16:00 UTC), the
    # "...utc" variants to UTC. 1M / 3M exist but have no fixed length and are not supported here.
    OI_HISTORY_PERIODS: dict[str, int] = {
        "5m": 300, "15m": 900, "30m": 1800, "1H": 3600, "2H": 7200, "4H": 14400,
        "6H": 21600, "12H": 43200, "1D": 86400, "2D": 172800, "3D": 259200, "5D": 432000, "1W": 604800,
        "6Hutc": 21600, "12Hutc": 43200, "1Dutc": 86400, "2Dutc": 172800, "3Dutc": 259200, "5Dutc": 432000,
        "1Wutc": 604800,
    }

    def fetch_open_interest_all(self) -> OpenInterestSnapshotBatch:
        """Current open interest of every SWAP in ONE request (``instType=SWAP``). Each row is validated
        on its own: a malformed row is reported in ``rejected`` and does not discard the others."""
        items: list[OpenInterestSnapshot] = []
        rejected: dict[str, str] = {}
        for n, row in enumerate(self._rows("/api/v5/public/open-interest", {"instType": "SWAP"})):
            inst = row.get("instId") if isinstance(row, dict) else None
            label = inst if isinstance(inst, str) and inst else f"<row {n}>"
            try:
                if not isinstance(row, dict):
                    raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "open interest row is not an object")
                if not isinstance(inst, str) or not inst:
                    raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "missing 'instId'")
                values = [_opt_dec(row.get(k), k) for k in ("oi", "oiCcy", "oiUsd")]
                items.append(OpenInterestSnapshot(
                    exchange=self.name, symbol=inst, inst_type=str(row.get("instType", "")),
                    contracts=values[0], coin=values[1], usd=values[2],
                    ts=_ts(_required(row, "ts"), "ts"), source="okx_rest_open_interest"))
            except KeyError as exc:
                rejected[label] = f"missing {exc}"
            except ExchangeError as exc:
                rejected[label] = exc.detail or exc.category.value
        return OpenInterestSnapshotBatch(items=items, rejected=rejected)

    def fetch_open_interest_history(self, symbol: str, period: str, *, end: datetime | None = None,
                                    limit: int = OI_HISTORY_MAX_LIMIT) -> list[OpenInterestBucket]:
        """One page of ``symbol``'s open-interest bars, newest first, strictly EARLIER than ``end``
        (OKX ``end`` cursor; None = the newest). OKX keeps the latest 1,440 bars per period (1D since
        2024-01-01, other periods since early February 2024). The newest bar may still be open."""
        if period not in self.OI_HISTORY_PERIODS:
            raise ValueError(f"unsupported period {period!r}; supported: {list(self.OI_HISTORY_PERIODS)}")
        if not 1 <= limit <= self.OI_HISTORY_MAX_LIMIT:
            raise ValueError(f"limit must be 1..{self.OI_HISTORY_MAX_LIMIT}")
        params: dict[str, Any] = {"instId": symbol, "period": period, "limit": str(limit)}
        if end is not None:
            params["end"] = str(to_millis(end))
        out = []
        for row in self._rows("/api/v5/rubik/stat/contracts/open-interest-history", params):
            if not isinstance(row, list) or len(row) < 4:
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "open interest history row is not [ts, oi, oiCcy, oiUsd]")
            if row[0] in (None, ""):
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "open interest history row without ts")
            out.append(OpenInterestBucket(
                exchange=self.name, symbol=symbol, period=period, period_seconds=self.OI_HISTORY_PERIODS[period],
                period_start=_ts(row[0], "ts"), contracts=_opt_dec(row[1], "oi"), coin=_opt_dec(row[2], "oiCcy"),
                usd=_opt_dec(row[3], "oiUsd"), source=f"okx_rubik_oi_{period}"))
        return out

    # ----------------------------------------------------- long/short ratios (Stage 7.3)

    LS_MAX_LIMIT = 100  # documented maximum rows per contract long/short request (more is silently capped)
    LS_REQUESTS_PER_2S = 4  # OKX allows 5 per 2 s for these endpoints; stay below it
    # dataset -> (path, query parameter naming the series). Verified live 2026-11-28.
    LS_ENDPOINTS: dict[str, tuple[str, str]] = {
        "accounts": ("/api/v5/rubik/stat/contracts/long-short-account-ratio-contract", "instId"),
        "top_accounts": ("/api/v5/rubik/stat/contracts/long-short-account-ratio-contract-top-trader", "instId"),
        "top_positions": ("/api/v5/rubik/stat/contracts/long-short-position-ratio-contract-top-trader", "instId"),
        "currency_accounts": ("/api/v5/rubik/stat/contracts/long-short-account-ratio", "ccy"),
    }
    # The three contract endpoints document the same bar sizes as open-interest history (1M / 3M excluded:
    # no fixed length). The currency endpoint accepts only 5m / 1H / 1D (other values: code 51000) and
    # serves a fixed window back from now (2 days / 30 days / 180 days) in ONE response, no limit parameter.
    LS_CONTRACT_PERIODS: dict[str, int] = OI_HISTORY_PERIODS
    LS_CURRENCY_PERIODS: dict[str, int] = {"5m": 300, "1H": 3600, "1D": 86400}
    LS_CURRENCY_WINDOW_DAYS: dict[str, int] = {"5m": 2, "1H": 30, "1D": 180}

    def ls_periods(self, dataset: str) -> dict[str, int]:
        if dataset not in self.LS_ENDPOINTS:
            raise ValueError(f"unknown long/short dataset {dataset!r}; supported: {list(self.LS_ENDPOINTS)}")
        return self.LS_CURRENCY_PERIODS if dataset == "currency_accounts" else self.LS_CONTRACT_PERIODS

    def fetch_long_short_history(self, dataset: str, symbol: str, period: str, *, end: datetime | None = None,
                                 begin: datetime | None = None, limit: int = LS_MAX_LIMIT) -> list[LongShortBucket]:
        """One page of a long/short ratio series, newest first. ``symbol`` is an instrument id, or a
        currency (e.g. "BTC") for ``currency_accounts``.

        Cursor semantics differ (verified live 2026-11-28): the contract endpoints return rows strictly
        EARLIER than ``end`` and strictly NEWER than ``begin``, at most 100 per request, from the latest
        1,440 bars; the currency endpoint treats ``begin`` / ``end`` as INCLUSIVE, ignores ``limit`` and
        rejects times outside its window (code 50030). The newest bar may still be open."""
        periods = self.ls_periods(dataset)
        if period not in periods:
            raise ValueError(f"unsupported period {period!r} for {dataset}; supported: {list(periods)}")
        if not 1 <= limit <= self.LS_MAX_LIMIT:
            raise ValueError(f"limit must be 1..{self.LS_MAX_LIMIT}")
        path, key = self.LS_ENDPOINTS[dataset]
        params: dict[str, Any] = {key: symbol, "period": period}
        if dataset != "currency_accounts":
            params["limit"] = str(limit)
        if end is not None:
            params["end"] = str(to_millis(end))
        if begin is not None:
            params["begin"] = str(to_millis(begin))
        budget = getattr(self._limiter, "_budget", self.LS_REQUESTS_PER_2S)
        weight = max(1, -(-budget // self.LS_REQUESTS_PER_2S))  # ceil: at most ~4 of these per 2 s
        out = []
        for row in self._get_json(path, params, weight=weight)["data"]:
            if not isinstance(row, list) or len(row) < 2:
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "long/short row is not [ts, ratio]")
            if row[0] in (None, ""):
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "long/short row without ts")
            out.append(LongShortBucket(
                exchange=self.name, symbol=symbol, dataset=dataset, period=period, period_seconds=periods[period],
                period_start=_ts(row[0], "ts"), ratio=_opt_dec(row[1], "ratio"),
                source=f"okx_rubik_ls_{LS_SOURCE_TAGS[dataset]}_{period}"))
        return out

    ANNOUNCEMENTS_PATH = "/api/v5/support/announcements"
    ANNOUNCEMENTS_REQUESTS_PER_2S = 5  # documented: 5 requests per 2 s per IP (public)
    SYSTEM_STATUS_PATH = "/api/v5/system/status"  # documented: 1 request per 5 s

    def fetch_announcements(self, *, page: int = 1, ann_type: str | None = None) -> dict[str, Any]:
        """One page of OKX announcements (20 per page, newest first; public, keyless). Stage 8 news.

        Keyless results are "restricted based on your request IP" (OKX docs): a collector in another
        region sees other announcements. Returns the raw page object ``{"details": [...], "totalPage": ...}``;
        ``app.news.parse`` validates the rows."""
        if not 1 <= page <= 1000:
            raise ValueError("page must be 1..1000")
        params: dict[str, Any] = {"page": str(page)}
        if ann_type:
            params["annType"] = ann_type
        budget = getattr(self._limiter, "_budget", self.ANNOUNCEMENTS_REQUESTS_PER_2S)
        weight = max(1, -(-budget // self.ANNOUNCEMENTS_REQUESTS_PER_2S))  # ceil: at most 5 of these per 2 s
        data = self._get_json(self.ANNOUNCEMENTS_PATH, params, weight=weight)["data"]
        if not data or not isinstance(data[0], dict) or not isinstance(data[0].get("details"), list):
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "announcements page without details")
        return data[0]

    def fetch_system_status(self) -> list[dict[str, Any]]:
        """Scheduled, ongoing and pre-open OKX maintenance events (public, keyless). Stage 8 news.
        The documented limit is 1 request per 5 s; one request takes this adapter's whole 2 s window and the
        news collector polls a source at most once per its minimum interval."""
        budget = getattr(self._limiter, "_budget", 1)
        rows = self._get_json(self.SYSTEM_STATUS_PATH, None, weight=max(1, budget))["data"]
        if not all(isinstance(r, dict) for r in rows):
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "system status row is not an object")
        return rows

    def fetch_open_interest(self, symbol: str) -> OpenInterest:
        row = self._first_row(
            "/api/v5/public/open-interest", {"instType": "SWAP", "instId": symbol}
        )
        try:
            return OpenInterest(
                exchange=self.name,
                symbol=str(row["instId"]),
                contracts=_dec(row["oi"], "oi"),
                base_amount=_opt_dec(row.get("oiCcy"), "oiCcy"),
                usd_value=_opt_dec(row.get("oiUsd"), "oiUsd"),
                ts=_ts(row["ts"], "ts"),
                source=self.source,
            )
        except KeyError as exc:
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"missing {exc}") from None

    def fetch_mark_price(self, symbol: str) -> MarkPrice:
        row = self._first_row("/api/v5/public/mark-price", {"instType": "SWAP", "instId": symbol})
        index_price: Decimal | None = None
        try:
            index_id = symbol.removesuffix("-SWAP")  # BTC-USDT-SWAP -> BTC-USDT
            index_row = self._first_row("/api/v5/market/index-tickers", {"instId": index_id})
            index_price = _dec(index_row["idxPx"], "idxPx")
        except ExchangeError as exc:
            # Index price is optional ("if available"): only a clean "not found" is tolerated.
            if exc.category is not FailureCategory.HTTP_ERROR:
                raise
        except KeyError:
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "missing idxPx") from None
        try:
            return MarkPrice(
                exchange=self.name,
                symbol=str(row["instId"]),
                mark_price=_dec(row["markPx"], "markPx"),
                index_price=index_price,
                ts=_ts(row["ts"], "ts"),
                source=self.source,
            )
        except KeyError as exc:
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, f"missing {exc}") from None


CANDLE_ERRORS = (ValueError, TypeError, InvalidOperation, CandleValidationError, OverflowError)


def build_candle(
    symbol: str, timeframe: Timeframe, row: Any, *, exchange: str = "okx", source: str = "okx_rest_v5"
) -> Candle:
    """Build and validate a Candle from an OKX candle row (REST and WebSocket share this).

    Row: ``[ts, o, h, l, c, vol_contracts, vol_base, vol_quote, confirm]``. Raises one of
    ``CANDLE_ERRORS`` on malformed input.
    """
    if not isinstance(row, list) or len(row) < 9:
        raise ValueError("row too short")
    open_time = from_millis(int(row[0]))
    candle = Candle(
        exchange=exchange,
        symbol=symbol,
        timeframe=timeframe,
        open_time=open_time,
        close_time=open_time + timeframe.delta - _ONE_MS,
        open=Decimal(str(row[1])),
        high=Decimal(str(row[2])),
        low=Decimal(str(row[3])),
        close=Decimal(str(row[4])),
        volume=Decimal(str(row[6])),  # base-asset volume (row[5] is contracts)
        quote_volume=Decimal(str(row[7])),
        trade_count=None,  # OKX candles do not include a trade count
        is_final=_confirm(row[8]),
        source=source,
    )
    validate_candle(candle)
    return candle


def _confirm(value: Any) -> bool:
    if str(value) not in ("0", "1"):
        raise ValueError("confirm flag must be 0 or 1")
    return str(value) == "1"
