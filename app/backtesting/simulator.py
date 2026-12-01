"""Deterministic trade simulation (Stage 13) on stored OHLC bars. Pure: no database, no clock, Decimal arithmetic.

Execution model (documented defaults, see docs/BACKTESTING.md):

* the decision is taken when a bar closes; the entry is a market (taker) order at the OPEN of the next bar - a price
  that existed. No next bar (missing data) = the signal expired. An open already beyond the stop or the last target
  cancels the entry (the setup no longer exists);
* stop and targets are the risk assessment's levels. Each bar from the entry bar on: first the OPEN (a gap through
  the stop fills the whole remainder at the open, never at the better stop price; targets the open already passed
  fill at the target price, never better), then the bar's range;
* a bar whose range reaches the stop AND a target: the order is unknown from OHLC. If complete finer bars (5m) exist
  for it they are walked; otherwise the STOP is assumed first (the conservative choice), for the whole remainder;
* targets close the configured fractions (partial exits); the stop applies to whatever remains; the stop is never
  moved;
* a time exit at the close of the last allowed bar; an end-of-period exit at the last close before the period end;
* costs: taker fee + half the spread + slippage on market fills (entry, stop, time, end), maker fee on target fills
  (limit orders filled when touched - an assumption); funding paid / received at each funding time while open, from
  the stored settled history or, where none covers the trade, an ASSUMED rate against the position.

Gross = the same fills at reference prices without fees, spread, slippage or funding. Net = with them.
"""

from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Any

BPS = Decimal(10000)
QUANTUM = Decimal("1e-8")
FUNDING_GRID = timedelta(hours=8)


@dataclass(frozen=True)
class Bar:
    open_time: datetime
    end: datetime  # exclusive: open_time + the bar length
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass
class FundingSchedule:
    """Settled funding events of one symbol (time, rate as a fraction); the window they cover."""

    events: list[tuple[datetime, Decimal]] = field(default_factory=list)

    def for_window(self, start: datetime, end: datetime) -> tuple[list[tuple[datetime, Decimal | None]], bool]:
        """Funding times in (start, end]: the stored events when they cover the window, else the 8 h grid with an
        unknown (assumed) rate."""
        times = [t for t, _ in self.events]
        if self.events and times[0] <= start + FUNDING_GRID and times[-1] + FUNDING_GRID >= end:
            i = bisect_left(times, start)
            return [(t, r) for t, r in self.events[i:] if start < t <= end], False
        grid = start.replace(minute=0, second=0, microsecond=0)
        grid -= timedelta(hours=grid.hour % 8)
        out = []
        while grid <= end:
            if grid > start:
                out.append((grid, None))
            grid += FUNDING_GRID
        return out, True


def _floor(x: Decimal, quantum: Decimal) -> Decimal:
    return (x / quantum).to_integral_value(rounding=ROUND_FLOOR) * quantum


def split_quantity(quantity: Decimal, fractions: tuple[float, ...], lot: Decimal | None) -> list[Decimal]:
    """Leg sizes per target, rounded DOWN to the lot; the last leg takes the remainder (never more than the total)."""
    q = lot or QUANTUM
    legs = [_floor(quantity * Decimal(str(f)), q) for f in fractions[:-1]]
    legs.append(quantity - sum(legs, Decimal(0)))
    return legs


def simulate_trade(*, bars: list[Bar], decision_time: datetime, side: int, stop: Decimal, targets: list[Decimal],
                   fractions: tuple[float, ...], quantity: Decimal, lot: Decimal | None, scenario: Any,
                   max_holding_bars: int, end_time: datetime, funding: FundingSchedule | None = None,
                   sub_bars: Callable[[Bar], list[Bar] | None] | None = None) -> dict[str, Any]:
    """One hypothetical trade. ``side`` +1 LONG / -1 SHORT; ``bars`` sorted by open time."""
    starts = [b.open_time for b in bars]
    i = bisect_left(starts, decision_time)
    if i >= len(bars) or bars[i].open_time != decision_time or bars[i].end > end_time:
        return {"status": "skipped", "skip_reason": "entry_bar_missing" if i >= len(bars) or
                bars[i].open_time != decision_time else "no_bar_before_end"}
    entry = bars[i]
    if (entry.open - stop) * side <= 0:
        return {"status": "skipped", "skip_reason": "entry_gap_through_stop", "entry_open": entry.open}
    if (entry.open - targets[-1]) * side >= 0:
        return {"status": "skipped", "skip_reason": "entry_gap_beyond_target", "entry_open": entry.open}
    half_spread = Decimal(str(scenario.spread_bps)) / 2 / BPS
    slip, stop_slip = Decimal(str(scenario.slippage_bps)) / BPS, Decimal(str(scenario.stop_slippage_bps)) / BPS
    taker, maker = Decimal(str(scenario.taker_fee_bps)) / BPS, Decimal(str(scenario.maker_fee_bps)) / BPS
    remaining = [(tp, q) for tp, q in zip(targets, split_quantity(quantity, fractions, lot), strict=True) if q > 0]
    legs: list[dict[str, Any]] = []
    flags = {"data_gaps": 0, "ambiguous_bars": 0, "resolved_by_finer_bars": 0, "stop_first_assumed": 0}

    def fill(kind: str, ref: Decimal, qty: Decimal, at: datetime) -> None:
        market = kind != "take_profit"
        cost = (half_spread + (stop_slip if kind in ("stop", "stop_gap") else slip)) if market else Decimal(0)
        legs.append({"reason": kind, "time": at, "quantity": qty, "ref_price": ref,
                     "fill_price": ref * (1 - side * cost), "fee_rate": taker if market else maker,
                     "spread_rate": half_spread if market else Decimal(0),
                     "slippage_rate": (cost - half_spread) if market else Decimal(0)})

    def close_all(kind: str, ref: Decimal, at: datetime) -> None:
        """One market fill for everything still open (the stop applies to the whole remainder)."""
        nonlocal remaining
        fill(kind, ref, sum((q for _, q in remaining), Decimal(0)), at)
        remaining = []

    def process(bar: Bar, first: bool) -> bool:
        """Apply one bar to the open legs; True when nothing remains."""
        nonlocal remaining
        if not first:
            if (bar.open - stop) * side <= 0:  # gapped through the stop: the open, not the stop price
                close_all("stop_gap", bar.open, bar.open_time)
                return True
            passed = [(tp, q) for tp, q in remaining if (bar.open - tp) * side >= 0]
            for tp, q in passed:
                fill("take_profit", tp, q, bar.open_time)
            remaining = [x for x in remaining if x not in passed]
            if not remaining:
                return True
        extreme_bad, extreme_good = (bar.low, bar.high) if side > 0 else (bar.high, bar.low)
        stop_hit = (extreme_bad - stop) * side <= 0
        hit = [(tp, q) for tp, q in remaining if (extreme_good - tp) * side >= 0]
        if stop_hit and hit:
            flags["ambiguous_bars"] += 1
            finer = sub_bars(bar) if sub_bars else None
            if finer:
                flags["resolved_by_finer_bars"] += 1
                for j, sb in enumerate(finer):
                    if process(sb, first and j == 0):
                        return True
                return not remaining
            flags["stop_first_assumed"] += 1
            close_all("stop", stop, bar.end)
            return True
        if stop_hit:
            close_all("stop", stop, bar.end)
            return True
        for tp, q in hit:
            fill("take_profit", tp, q, bar.end)
        remaining = [x for x in remaining if x not in hit]
        return not remaining

    last, held = entry, 0
    for k, bar in enumerate(bars[i:]):
        if bar.end > end_time:
            break
        if k and bar.open_time != last.end:
            flags["data_gaps"] += 1
        last, held = bar, k + 1
        if process(bar, k == 0):
            break
        if held >= max_holding_bars:
            close_all("time_exit", bar.close, bar.end)
            break
    if remaining:  # nothing hit and no more bars in the period: the end-of-period mark
        close_all("end_of_period", last.close, last.end)

    entry_ref = entry.open
    entry_fill = entry_ref * (1 + side * (half_spread + slip))
    fees = quantity * entry_fill * taker + sum((lg["quantity"] * lg["fill_price"] * lg["fee_rate"] for lg in legs),
                                               Decimal(0))
    spread_cost = quantity * entry_ref * half_spread + sum(
        (lg["quantity"] * lg["ref_price"] * lg["spread_rate"] for lg in legs), Decimal(0))
    slippage_cost = quantity * entry_ref * slip + sum(
        (lg["quantity"] * lg["ref_price"] * lg["slippage_rate"] for lg in legs), Decimal(0))
    gross = sum((lg["quantity"] * (lg["ref_price"] - entry_ref) * side for lg in legs), Decimal(0))
    for lg in legs:  # per-leg cash: what the exit adds to the account when it happens
        lg["fee"] = lg["quantity"] * lg["fill_price"] * lg["fee_rate"]
        lg["pnl_gross"] = lg["quantity"] * (lg["ref_price"] - entry_ref) * side
        lg["pnl_net"] = lg["quantity"] * (lg["fill_price"] - entry_fill) * side - lg["fee"]
    exit_time = max(lg["time"] for lg in legs)
    funding_paid, funding_assumed, funding_events = _funding(funding, bars, entry, legs, exit_time, side, scenario)
    net = gross - fees - spread_cost - slippage_cost + funding_paid
    risk_per_unit = abs(entry_ref - stop)
    final = max(legs, key=lambda lg: (lg["time"], lg["reason"] != "take_profit"))
    return {"status": "filled", "entry_time": entry.open_time, "entry_ref": entry_ref, "entry_fill": entry_fill,
            "quantity": quantity, "legs": [{k: v for k, v in lg.items() if not k.endswith("_rate")} for lg in legs],
            "exit_time": exit_time, "exit_reason": final["reason"], "holding_bars": held,
            "holding_seconds": int((exit_time - entry.open_time).total_seconds()),
            "entry_fee": quantity * entry_fill * taker, "gross_pnl": gross, "net_pnl": net, "fees": fees, "spread_cost": spread_cost,
            "slippage_cost": slippage_cost, "funding": funding_paid, "funding_events": funding_events,
            "funding_assumed": funding_assumed, "risk_per_unit": risk_per_unit,
            "r_gross": gross / (quantity * risk_per_unit), "r_net": net / (quantity * risk_per_unit), "flags": flags}


def _funding(schedule: FundingSchedule | None, bars: list[Bar], entry: Bar, legs: list[dict[str, Any]],
             exit_time: datetime, side: int, scenario: Any) -> tuple[Decimal, bool, int]:
    """Funding while open: + received, - paid. The quantity open at a funding time is the legs not yet closed."""
    events, assumed = (schedule or FundingSchedule()).for_window(entry.open_time, exit_time)
    total = Decimal(0)
    ends = [b.end for b in bars]
    for t, rate in events:
        open_qty = sum((lg["quantity"] for lg in legs if lg["time"] > t), Decimal(0))
        if open_qty <= 0:
            continue
        j = bisect_left(ends, t + timedelta(microseconds=1)) - 1  # the last bar closed by the funding time
        mark = bars[j].close if j >= 0 and bars[j].end >= entry.end else entry.open
        if rate is None:  # assumed: always a cost against the position
            total -= open_qty * mark * abs(Decimal(str(scenario.assumed_funding_rate_8h)))
        else:  # longs pay positive funding, shorts pay negative funding
            total -= side * open_qty * mark * rate
    return total, assumed and bool(events), len(events)
