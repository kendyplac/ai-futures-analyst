"""Descriptive statistics of stored liquidations of ONE instrument, plus stream coverage (Stage 7.4).
Pure functions: no network, no database.

Rules:
* the stream is a SAMPLE (OKX: "doesn't represent the total number of liquidations"); every number
  here describes what was received, never the market total;
* sizes are added up only within one instrument and unit: contracts (OKX ``sz``) and, separately per
  currency, the coin size derived from the contract value; different instruments are never combined
  (``instrument_counts`` in the collector module gives counts only);
* ``bankruptcy_loss`` is OKX ``bkLoss`` as published; its currency is not documented, so it is only
  counted and summed per instrument and labelled as such;
* a time bucket with no coverage has an UNKNOWN count (``events`` is reported together with that
  bucket's coverage; a 0 with coverage 0 means "not observed", not "no liquidations");
* no signal, no forecast, no interpretation of long vs short liquidations.
"""

from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.derivatives.freshness import coverage_fraction
from app.derivatives.models import CoverageInterval
from app.derivatives.units import rounded

LATE_AFTER = timedelta(seconds=60)
MAX_BUCKETS = 1000
LIMITATIONS = [
    "OKX states the liquidation stream does not represent all liquidations: this is a sample (live check: the "
    "stream delivered 5 of 8 liquidations of one instrument that OKX's REST listed for the same span)",
    "events published while the collector was disconnected are lost; reconnects do not replay them",
    "there is no documented historical endpoint, so missed periods cannot be backfilled",
    "bankruptcy price (bkPx) is the price of the transaction with the liquidation account, not a market fill",
    "bankruptcy loss (bkLoss) is shown as published; OKX documents no currency for it",
    "sizes are contracts of THIS instrument (coin size derived from the contract value); never comparable "
    "across instruments",
    "events can arrive late and out of order; each is usable only from when it was received",
    "OKX sends no event id: two identical liquidations (same time, side, size, price) are stored once",
]


def _ts(value: datetime) -> float:
    return value.timestamp()


def coverage_summary(intervals: list[CoverageInterval], start: datetime, end: datetime, as_of: datetime,
                     max_gaps: int = 20) -> dict[str, Any]:
    stop = min(end, as_of)
    spans = sorted((max(iv.started_at, start), min(iv.covered_until, stop)) for iv in intervals)
    gaps, cursor = [], start
    for a, b in spans:
        if a > cursor:
            gaps.append({"start": cursor, "end": a, "seconds": (a - cursor).total_seconds()})
        cursor = max(cursor, b)
    if cursor < stop:
        gaps.append({"start": cursor, "end": stop, "seconds": (stop - cursor).total_seconds(),
                     "open_ended": True})
    window = (stop - start).total_seconds()
    frac = coverage_fraction(intervals, start, end, as_of) if stop > start else 0.0
    return {
        "fraction": frac, "window_seconds": window, "covered_seconds": frac * window,
        "sessions": len(intervals), "reconnects": max(0, len(intervals) - 1),
        "end_reasons": dict(Counter(iv.end_reason for iv in intervals if iv.end_reason)),
        "open_session": any(iv.ended_at is None for iv in intervals),
        "gaps": gaps[:max_gaps], "gap_count": len(gaps),
        "meaning": "share of the window during which the collector was subscribed and receiving frames; "
                   "even full coverage is a sample of all liquidations",
    }


def _covered(t: datetime, intervals: list[CoverageInterval]) -> bool:
    return any(iv.started_at <= t <= iv.covered_until for iv in intervals)


def _side_stats(rows: list[Any]) -> dict[str, Any]:
    coin: dict[str, Decimal] = {}
    for r in rows:
        if r.size_coin is not None:
            coin[r.size_coin_ccy] = coin.get(r.size_coin_ccy, Decimal(0)) + r.size_coin
    return {"events": len(rows), "contracts": sum((r.size_contracts for r in rows), Decimal(0)),
            "coin_by_currency": coin, "events_without_coin_size": sum(1 for r in rows if r.size_coin is None)}


def analyze(rows: list[Any], intervals: list[CoverageInterval], *, start: datetime, end: datetime,
            bucket_seconds: int = 3600, latest: int = 5) -> dict[str, Any]:
    """``rows``: stored liquidations of ONE instrument in [start, end), oldest first."""
    if bucket_seconds < 60:
        raise ValueError("bucket_seconds must be >= 60")
    if end <= start:
        raise ValueError("the window must end after it starts")
    symbols = {r.symbol for r in rows}
    if len(symbols) > 1:
        raise ValueError("analytics are per instrument: sizes of different contracts are different units")
    n_buckets = int(-(-(end - start).total_seconds() // bucket_seconds))
    if n_buckets > MAX_BUCKETS:
        raise ValueError(f"too many buckets ({n_buckets} > {MAX_BUCKETS}); use a larger bucket")
    out: dict[str, Any] = {"events": len(rows), "window": {"start": start, "end": end}}
    if not rows:
        out["status"] = "NO_EVENTS"
        out["note"] = "no liquidation received in the window; with incomplete coverage this is not evidence of none"
    else:
        out["status"] = "OK"
    out["by_side"] = {side: _side_stats([r for r in rows if r.liquidated_side == side]) for side in ("long", "short")}
    if rows:
        sizes = [r.size_contracts for r in rows]
        prices = {r.price_ccy for r in rows}
        out["size_contracts"] = {"min": min(sizes), "max": max(sizes), "mean": rounded(lambda: sum(sizes) / len(sizes)),
                                 "unit": "contracts of this instrument"}
        if len(prices) == 1:
            px = [r.bankruptcy_price for r in rows]
            out["bankruptcy_price"] = {"min": min(px), "max": max(px), "currency": prices.pop(),
                                       "note": "bankruptcy price, not a fill price"}
        else:
            out["bankruptcy_price"] = {"status": "MIXED_CURRENCY", "currencies": sorted(prices)}
        losses = [r.bankruptcy_loss for r in rows if r.bankruptcy_loss is not None]
        out["bankruptcy_loss"] = {"events_with_value": len(losses), "nonzero": sum(1 for v in losses if v != 0),
                                  "sum_as_published": sum(losses, Decimal(0)) if losses else None,
                                  "currency": None, "note": "OKX bkLoss; currency not documented"}
        out["latest"] = [{"event_time": r.event_time, "liquidated_side": r.liquidated_side,
                          "size_contracts": r.size_contracts, "bankruptcy_price": r.bankruptcy_price}
                         for r in rows[-latest:]][::-1]
        out["delivery"] = {
            "late_events": sum(1 for r in rows if r.received_at - r.event_time > LATE_AFTER),
            "late_after_seconds": LATE_AFTER.total_seconds(),
            "events_outside_coverage": sum(1 for r in rows if not _covered(r.event_time, intervals)),
            "note": "late events were delivered more than late_after_seconds after their exchange time",
        }
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    first = epoch + timedelta(seconds=(_ts(start) // bucket_seconds) * bucket_seconds)
    buckets = []
    b = first
    as_of_cap = end
    while b < end:
        b_end = b + timedelta(seconds=bucket_seconds)
        lo, hi = max(b, start), min(b_end, end)
        inside = [r for r in rows if lo <= r.event_time < hi]
        buckets.append({"start": b, "end": b_end, "events": len(inside),
                        "long": sum(1 for r in inside if r.liquidated_side == "long"),
                        "short": sum(1 for r in inside if r.liquidated_side == "short"),
                        "contracts_long": sum((r.size_contracts for r in inside if r.liquidated_side == "long"), Decimal(0)),
                        "contracts_short": sum((r.size_contracts for r in inside if r.liquidated_side == "short"), Decimal(0)),
                        "coverage": coverage_fraction(intervals, lo, hi, as_of_cap) if hi > lo else 0.0})
        b = b_end
    out["buckets"] = buckets
    out["bucket_seconds"] = bucket_seconds
    out["meaning"] = "descriptive counts of a sample; not market totals, not a signal, not a forecast"
    return out
