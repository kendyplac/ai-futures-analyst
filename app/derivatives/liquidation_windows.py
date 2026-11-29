"""Stage 7.5-B.3: liquidation window analytics of ONE OKX instrument over 1h / 4h / 24h. Pure: no I/O.

What the data is (Stage 7.4, ``liquidations.py`` / ``okx_liquidations.py``): a PARTIAL SAMPLE of OKX's public
``liquidation-orders`` stream (OKX: it "doesn't represent the total number of liquidations"), received live,
with no backfill; events arrive late and out of order. There is NO Binance liquidation source in this
repository: any exchange other than OKX is UNSUPPORTED. Nothing here is a market total, a forecast or a signal.

Inputs (already read point-in-time by the caller): the stored liquidation rows of ONE instrument
(``DerivativesRepository.query("liquidations", ...)``) and the stream's coverage intervals as known at
``as_of`` (``DerivativesRepository.coverage(dataset="liquidations", scope="SWAP", ...)``) covering at least the
largest window. Rows of another exchange or instrument, or intervals of another exchange / dataset / scope,
raise ValueError. ``source`` is provenance, not identity: the natural key (exchange, symbol, event_time,
liquidated side, size, bankruptcy price) excludes it and the repository keeps the first delivery of the same
event whatever its source.

Window (per horizon h): [as_of - h, as_of) by ``event_time``; a row counts only if final and
``available_at <= as_of`` (an event is usable from when it was received). Rows not yet available at as_of are
ignored WITHOUT being counted (a count of them would reveal what was learned after as_of). Coverage intervals are
used only as known at as_of: started after as_of -> ignored; last_seen capped at as_of; an end after as_of ->
still open. Results are "as known at as_of": late events received later can still add to a window.

Rows in a window: identical rows with the same natural key are ONE event (a re-delivery; counted in
``duplicates_merged``); rows with the same key but different values -> INVALID (never one chosen). A row whose
side is not long/short, whose size / bankruptcy price is not a positive number (a Decimal, an int or numeric
text is accepted, as ``units.parse_decimal``; floats, NaN and infinities are rejected), or whose coin size is
inconsistent -> INVALID.

Metrics (exact Decimal arithmetic, ``units.exact``; shares rounded to 50 digits), per side (long = liquidated
long positions, short = liquidated short positions) and in total:
* events: count;
* contracts: sum of ``size_contracts`` (contracts of THIS instrument only);
* coin: sum of ``size_coin`` (derived from the contract value at collection) in its one currency - None if any
  event has no coin size (never treated as 0) or the currencies differ;
* estimated notional at bankruptcy price: sum of size_coin x bankruptcy_price, ONLY when every event's currency
  conversion is verified (``size_coin_ccy`` = the base and ``price_ccy`` = the USD-like quote of the OKX instId
  BASE-QUOTE-SWAP, via ``units.coin_to_notional``); otherwise None. It is NOT an execution value and NOT a
  realized loss (the bankruptcy price is the price of the transaction with OKX's liquidation account);
* distribution: long / (long + short) and short / (long + short) per measure; None for a zero denominator or an
  unavailable measure. ``bankruptcy_loss`` is never used as money (its currency is undocumented).

Coverage (``liquidations_analytics.coverage_summary``, Stage 7.4): the share of the window during which the
collector was listening, its gaps and sessions; the stream's last sign of life; events outside coverage and late
deliveries. Coverage is STREAM-WIDE, not instrument-specific (see ``COVERAGE_CAVEAT``).

Statuses (``horizon_change.ChangeStatus``), first matching wins: UNSUPPORTED (exchange); INVALID (see above);
NO_DATA (no usable event AND no coverage in the window: nothing is known); STALE (the stream's last sign of life
is older than ``max_silence_seconds``); INSUFFICIENT_HISTORY (coverage below ``min_coverage``, or events but no
known listening period); OK. Unlike the B.1/B.2 changes, STALE and INSUFFICIENT_HISTORY results still carry the
OBSERVED counts and sums (approved D3), always with their coverage: they are incomplete, never complete. Even OK
is a sample.
"""

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app.derivatives.alignment import _require
from app.derivatives.freshness import FreshnessStatus, assess
from app.derivatives.horizon_change import ChangeStatus, Fail, check_horizons
from app.derivatives.liquidations_analytics import (
    LATE_AFTER,
    LIMITATIONS,
    _covered,
    coverage_summary,
)
from app.derivatives.models import CoverageInterval, as_utc
from app.derivatives.units import (
    UnitError,
    coin,
    coin_to_notional,
    exact,
    parse_decimal,
    price,
    rounded,
)
from app.market_data.okx_liquidations import EXCHANGE as OKX

SUPPORTED_EXCHANGES = (OKX,)
DATASET, SCOPE = "liquidations", "SWAP"  # the Stage 7.4 coverage of the whole OKX SWAP liquidation stream
SIDES = ("long", "short")
MEASURES = ("events", "contracts", "coin", "estimated_notional_at_bankruptcy_price")
_ROW_ATTRS = ("exchange", "symbol", "source", "event_time", "available_at", "received_at", "is_final",
              "liquidated_side", "size_contracts", "size_coin", "size_coin_ccy", "bankruptcy_price", "price_ccy",
              "pos_side", "order_side", "contract_value", "contract_value_ccy", "bankruptcy_loss")
_VALUE_FIELDS = ("size_coin", "size_coin_ccy", "price_ccy", "pos_side", "order_side", "contract_value",
                 "contract_value_ccy", "bankruptcy_loss")  # must agree between rows with the same natural key
_INTERVAL_ATTRS = ("exchange", "dataset", "scope", "source", "started_at", "last_seen_at", "ended_at", "end_reason")
_OKX_SWAP = re.compile(r"^(?P<base>[A-Z0-9]{1,30})-(?P<quote>[A-Z0-9]{1,30})-SWAP$")

SAMPLE_CAVEAT = ("OKX liquidation data is a PARTIAL SAMPLE of OKX's public liquidation stream (OKX: it does not "
                 "represent all liquidations): it is never the total market liquidation volume and never a "
                 "trading signal.")
COVERAGE_CAVEAT = ("Coverage is STREAM-WIDE (the whole OKX SWAP liquidation stream), not specific to this "
                   "instrument: if the collector ran for a subset of symbols, an instrument outside that subset can "
                   "show coverage although none of its liquidations were stored, so instrument-level coverage can "
                   "be misleading.")
NOTIONAL_LABEL = ("estimated notional at bankruptcy price (size_coin x bankruptcy price): not an execution value, "
                  "not a realized loss")
MEANING = ("Observed liquidations of one OKX instrument in the window, as known at as_of: a partial sample, not "
           "total market liquidation volume, not a forecast and not a trading signal.")


@dataclass(frozen=True, slots=True)
class SideAggregate:
    """Observed totals of one side (or both) in the window. A None value is UNAVAILABLE (see its reason)."""

    events: int
    contracts: Decimal
    coin: Decimal | None
    coin_currency: str | None
    coin_reason: str | None
    events_without_coin_size: int
    estimated_notional_at_bankruptcy_price: Decimal | None
    notional_currency: str | None
    notional_reason: str | None
    events_without_verified_notional: int

    def as_dict(self) -> dict[str, Any]:
        return {"events": self.events, "contracts": self.contracts, "coin": self.coin,
                "coin_currency": self.coin_currency, "coin_reason": self.coin_reason,
                "events_without_coin_size": self.events_without_coin_size,
                "estimated_notional_at_bankruptcy_price": self.estimated_notional_at_bankruptcy_price,
                "notional_currency": self.notional_currency, "notional_reason": self.notional_reason,
                "events_without_verified_notional": self.events_without_verified_notional,
                "notional_label": NOTIONAL_LABEL}


@dataclass(frozen=True, slots=True)
class LiquidationWindow:
    horizon: str
    status: ChangeStatus
    reason: str | None
    exchange: str
    symbol: str
    window_start: datetime
    window_end: datetime  # = as_of (exclusive)
    long: SideAggregate | None = None
    short: SideAggregate | None = None
    total: SideAggregate | None = None
    distribution: dict[str, dict[str, Any]] | None = None  # measure -> {"long", "short", "reason"}
    coverage: dict[str, Any] | None = None
    duplicates_merged: int = 0
    excluded: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"horizon": self.horizon, "status": self.status.value, "reason": self.reason,
                "exchange": self.exchange, "symbol": self.symbol, "window_start": self.window_start,
                "window_end": self.window_end, "long": self.long.as_dict() if self.long else None,
                "short": self.short.as_dict() if self.short else None,
                "total": self.total.as_dict() if self.total else None,
                "distribution": {m: dict(v) for m, v in self.distribution.items()} if self.distribution else None,
                "coverage": dict(self.coverage) if self.coverage is not None else None,
                "duplicates_merged": self.duplicates_merged, "excluded": dict(self.excluded),
                "caveats": [SAMPLE_CAVEAT, COVERAGE_CAVEAT], "limitations": list(LIMITATIONS), "meaning": MEANING}


# ------------------------------------------------------------------ helpers


def _check_number(value: float, name: str, low: float, high: float | None = None) -> None:
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < low
            or (high is not None and value > high)):
        bounds = f"{low}..{high}" if high is not None else f">= {low}"
        raise ValueError(f"{name} must be a finite number {bounds}, got {value!r}")


def _single(items: Sequence[Any], name: str, kind: str, expected: Any = None) -> None:
    values = {getattr(x, name) for x in items}
    if len(values) > 1:
        raise ValueError(f"mixed {kind}: {name} has several values {sorted(map(str, values))}")
    if values and expected is not None and next(iter(values)) != expected:
        raise ValueError(f"{kind} are {name}={next(iter(values))!s}, requested {expected!s}")


def _known_intervals(intervals: Sequence[Any], as_of: datetime) -> list[CoverageInterval]:
    """Coverage as known at as_of (as ``DerivativesRepository.coverage``): nothing learned after as_of."""
    out = []
    for iv in intervals:
        started = as_utc(iv.started_at, "started_at")
        if started > as_of:
            continue
        ended = as_utc(iv.ended_at, "ended_at") if iv.ended_at is not None else None
        ended = ended if ended is not None and ended <= as_of else None
        out.append(CoverageInterval(iv.exchange, iv.dataset, iv.scope, iv.source, started,
                                    min(as_utc(iv.last_seen_at, "last_seen_at"), as_of), ended,
                                    iv.end_reason if ended else None))
    return sorted(out, key=lambda iv: (iv.started_at, iv.covered_until))


@dataclass(frozen=True, slots=True)
class _Event:
    event_time: datetime
    received_at: datetime
    side: str
    contracts: Decimal
    coin: Decimal | None
    coin_ccy: str | None
    price: Decimal
    price_ccy: str
    values: tuple  # the non-key value fields, for conflict detection

    @property
    def key(self) -> tuple:
        return self.event_time, self.side, self.contracts, self.price


def _same_value(value: Any) -> Any:
    """For conflict detection: numbers compare by value (Decimal("1.0") == 1), anything else as given."""
    if value is None:
        return None
    try:
        return parse_decimal(value)
    except UnitError:
        return value


def _positive(value: Any, name: str) -> Decimal:
    try:
        number = parse_decimal(value, name)
    except UnitError as exc:
        raise Fail(ChangeStatus.INVALID, f"a liquidation {name} is rejected: {exc}") from None
    if number <= 0:
        raise Fail(ChangeStatus.INVALID, f"a liquidation {name} must be > 0, got {number}")
    return number


def _event(row: Any) -> _Event:
    side = row.liquidated_side
    if side not in SIDES:
        raise Fail(ChangeStatus.INVALID, f"a liquidation has liquidated_side {side!r}; expected long or short")
    size_coin, coin_ccy = row.size_coin, row.size_coin_ccy
    if (size_coin is None) != (coin_ccy is None) or (coin_ccy is not None and not (isinstance(coin_ccy, str) and coin_ccy)):
        raise Fail(ChangeStatus.INVALID, "a liquidation's coin size and its currency must be given together")
    if not (isinstance(row.price_ccy, str) and row.price_ccy):
        raise Fail(ChangeStatus.INVALID, "a liquidation's bankruptcy price has no currency")
    return _Event(as_utc(row.event_time, "event_time"), as_utc(row.received_at, "received_at"), str(side),
                  _positive(row.size_contracts, "size_contracts"),
                  None if size_coin is None else _positive(size_coin, "size_coin"), coin_ccy,
                  _positive(row.bankruptcy_price, "bankruptcy_price"), row.price_ccy,
                  tuple(_same_value(getattr(row, f)) for f in _VALUE_FIELDS))


def _dedupe(events: list[_Event]) -> tuple[list[_Event], int]:
    groups: dict[tuple, list[_Event]] = {}
    for e in events:
        groups.setdefault(e.key, []).append(e)
    out, merged = [], 0
    for key in sorted(groups, key=lambda k: (k[0], k[1], k[2], k[3])):
        group = groups[key]
        if len({e.values for e in group}) > 1:
            raise Fail(ChangeStatus.INVALID, f"{len(group)} rows share the natural key of the liquidation at "
                                             f"{key[0].isoformat()} ({key[1]}, size {key[2]}, price {key[3]}) but "
                                             "differ in other values: none is chosen")
        out.append(min(group, key=lambda e: e.received_at))  # a re-delivery: the first delivery counts
        merged += len(group) - 1
    return out, merged


def _sum(values: list[Decimal], what: str) -> Decimal:
    def run() -> Decimal:
        total = Decimal(0)
        for v in values:
            total += v
        return total

    try:
        return exact(run, what)
    except UnitError as exc:
        raise Fail(ChangeStatus.INVALID, f"{what} cannot be computed exactly ({exc})") from None


def _aggregate(events: list[_Event], base: str | None, quote: str | None) -> SideAggregate:
    n = len(events)
    contracts = _sum([e.contracts for e in events], "contracts")
    without_coin = sum(1 for e in events if e.coin is None)
    currencies = {e.coin_ccy for e in events if e.coin is not None}
    coin_total = coin_ccy = coin_reason = None
    if without_coin:
        coin_reason = (f"{without_coin} of {n} events have no coin size (contract size unknown when collected): "
                       "unavailable, never treated as 0")
    elif len(currencies) > 1:
        coin_reason = f"coin sizes in several currencies {sorted(currencies)}: never added up"
    else:
        coin_total, coin_ccy = _sum([e.coin for e in events], "coin size"), next(iter(currencies), None)
    notionals, unverified = [], 0
    for e in events:
        if e.coin is None or base is None or quote is None:
            unverified += 1
            continue
        try:  # verified only if the coin is the instrument's base and the price its USD-like quote, per that base
            q = coin_to_notional(coin(e.coin, e.coin_ccy), price(e.price, e.price_ccy, base))
        except UnitError:
            unverified += 1
            continue
        if e.coin_ccy != base or e.price_ccy != quote:
            unverified += 1
            continue
        notionals.append(q.value)
    notional = notional_ccy = None
    if unverified:
        why = "the instrument id is not an OKX BASE-QUOTE-SWAP id" if base is None else (
            "the coin size is missing or not the base currency, or the price is not in the USD-like quote currency")
        notional_reason = f"{unverified} of {n} events lack a verified currency conversion ({why}): unavailable"
    else:
        notional, notional_ccy, notional_reason = _sum(notionals, "estimated notional"), quote, None
    return SideAggregate(n, contracts, coin_total, coin_ccy, coin_reason, without_coin, notional, notional_ccy,
                         notional_reason, unverified)


def _distribution(long: SideAggregate, short: SideAggregate, total: SideAggregate) -> dict[str, dict[str, Any]]:
    """long / total and short / total per measure, with the exact window total as the denominator; None when
    the measure is unavailable (for a side or in total, e.g. mixed currencies) or the total is zero."""
    out: dict[str, dict[str, Any]] = {}
    for measure in MEASURES:
        a, b, t = getattr(long, measure), getattr(short, measure), getattr(total, measure)
        if a is None or b is None or t is None:
            out[measure] = {"long": None, "short": None, "reason": "measure unavailable for a side or in total"}
            continue
        denominator = Decimal(t)
        if denominator == 0:
            out[measure] = {"long": None, "short": None, "reason": "zero denominator: no liquidation received"}
            continue
        out[measure] = {"long": rounded(lambda a=a, d=denominator: Decimal(a) / d),
                        "short": rounded(lambda b=b, d=denominator: Decimal(b) / d), "reason": None}
    return out


# ------------------------------------------------------------------ public API


def liquidation_windows(rows: Sequence[Any], intervals: Sequence[Any], *, exchange: str, symbol: str,
                        as_of: datetime, max_silence_seconds: float, min_coverage: float,
                        horizons: Mapping[str, int] | None = None) -> dict[str, LiquidationWindow]:
    """Observed liquidations of ONE instrument per horizon window [as_of - h, as_of), as known at ``as_of``.

    ``max_silence_seconds``: the stream is STALE when its last sign of life is older (recommended: the
    liquidation freshness setting, 300 s). ``min_coverage`` (0..1): below it the window is INSUFFICIENT_HISTORY
    (recommended: ``derivatives_liquidations_min_coverage``, 0.9). Neither is read from settings here."""
    _check_number(max_silence_seconds, "max_silence_seconds", 0)
    _check_number(min_coverage, "min_coverage", 0, 1)
    chosen = check_horizons(horizons)
    as_of = as_utc(as_of, "as_of")
    for r in rows:
        _require(r, _ROW_ATTRS, "liquidation")
    for iv in intervals:
        _require(iv, _INTERVAL_ATTRS, "coverage interval")
    supported = exchange in SUPPORTED_EXCHANGES
    _single(rows, "exchange", "liquidation rows", exchange if supported else None)
    _single(rows, "symbol", "liquidation rows", symbol if supported else None)
    if supported:
        _single(intervals, "exchange", "coverage intervals", exchange)
        _single(intervals, "dataset", "coverage intervals", DATASET)
        _single(intervals, "scope", "coverage intervals", SCOPE)
    known = _known_intervals(intervals, as_of) if supported else []
    seen = max((iv.covered_until for iv in known), default=None)
    parsed = _OKX_SWAP.match(symbol) if isinstance(symbol, str) else None
    base, quote = (parsed["base"], parsed["quote"]) if parsed else (None, None)
    usable, not_final = [], 0
    if supported:
        for r in rows:
            event_time, available_at = as_utc(r.event_time, "event_time"), as_utc(r.available_at, "available_at")
            if max(event_time, available_at) > as_of:  # not yet available: no effect at all, not even counted
                continue
            if not r.is_final:
                not_final += 1
            else:
                usable.append((event_time, r))
    excluded = {"rows_not_final": not_final} if not_final else {}
    out: dict[str, LiquidationWindow] = {}
    for name, seconds in chosen.items():
        start = as_of - timedelta(seconds=seconds)
        meta = {"exchange": exchange, "symbol": symbol, "window_start": start, "window_end": as_of,
                "excluded": dict(excluded)}
        try:
            if not supported:
                raise Fail(ChangeStatus.UNSUPPORTED, f"no liquidation source for exchange {exchange!r} in this "
                                                     f"repository; supported: {list(SUPPORTED_EXCHANGES)}")
            events, merged = _dedupe([_event(r) for t, r in usable if start <= t < as_of])
            window_intervals = [iv for iv in known if iv.started_at < as_of and iv.covered_until > start]
            cov = coverage_summary(window_intervals, start, as_of, as_of)
            if cov["fraction"] == 0 and not events:
                raise Fail(ChangeStatus.NO_DATA, "no liquidation received and no stream coverage in the window: "
                                                 "nothing is known about it")
            by_side = {s: _aggregate([e for e in events if e.side == s], base, quote) for s in SIDES}
            total = _aggregate(events, base, quote)
        except Fail as fail:
            out[name] = LiquidationWindow(name, fail.status, fail.reason, **meta)
            continue
        fresh = assess(as_of=as_of, max_age_seconds=max_silence_seconds, latest_event_time=seen,
                       coverage=cov["fraction"], min_coverage=min_coverage)
        if fresh.status is FreshnessStatus.OK:
            status, reason = ChangeStatus.OK, None
        elif fresh.status is FreshnessStatus.STALE:
            status, reason = ChangeStatus.STALE, f"the liquidation stream is silent: {fresh.reason}"
        elif fresh.status is FreshnessStatus.PARTIAL:
            status, reason = ChangeStatus.INSUFFICIENT_HISTORY, (f"{fresh.reason} of the window: observed values are "
                                                                 "incomplete")
        else:  # events but no known listening period at all
            status, reason = ChangeStatus.INSUFFICIENT_HISTORY, ("events were observed but no coverage of the "
                                                                 "stream is known: observed values are incomplete")
        cov.update(min_coverage=min_coverage, fully_covered=cov["fraction"] >= 1.0, stream_last_seen=seen,
                   stream_silence_seconds=(as_of - seen).total_seconds() if seen is not None else None,
                   max_silence_seconds=max_silence_seconds,
                   events_outside_coverage=sum(1 for e in events if not _covered(e.event_time, known)),
                   late_events=sum(1 for e in events if e.received_at - e.event_time > LATE_AFTER),
                   late_after_seconds=LATE_AFTER.total_seconds(), scope="stream-wide (OKX SWAP), not this instrument")
        out[name] = LiquidationWindow(name, status, reason, **meta, long=by_side["long"], short=by_side["short"],
                                      total=total, distribution=_distribution(by_side["long"], by_side["short"], total),
                                      coverage=cov, duplicates_merged=merged)
    return out
