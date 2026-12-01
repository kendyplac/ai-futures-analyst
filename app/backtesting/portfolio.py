"""Portfolio simulation (Stage 13): the replayed decisions traded on ONE shared, hypothetical account, in time order.

* sizing: the Stage 12.5 ``size_position`` with the account's REALIZED equity at the decision time, the configured
  risk %, leverage and the open risk of the positions already held (aggregate risk budget), the suitability of the
  assessment and the instrument specification (refused without one, unless ``fractional_units`` is configured as an
  explicit hypothetical);
* one position per symbol (a new signal on a symbol already held is skipped: no pyramiding, no netting), at most
  ``max_concurrent_positions``, the summed notional within ``max_portfolio_exposure_percent`` of equity and, with a
  leverage, the summed initial margin within the equity;
* cash moves when it happens: the entry fee at the entry, each exit leg (net of its fee) at its exit, the funding of
  a trade at its final exit. The mark-to-market equity at each decision adds the open positions at the last close.

Every simulation (segment x cost scenario) starts from the initial capital: segments never share an account.
"""

from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, localcontext
from itertools import pairwise
from typing import Any

from app.backtesting.simulator import QUANTUM, Bar, FundingSchedule, simulate_trade

TRADEABLE = ("APPROVED", "REDUCED")


@dataclass
class Market:
    """Stored price history the simulation may use for OUTCOMES (never for decisions)."""

    bars: dict[tuple[str, str], list[Bar]] = field(default_factory=dict)
    fine: dict[str, list[Bar]] = field(default_factory=dict)  # 5m bars per symbol, for ambiguous bars
    funding: dict[str, FundingSchedule] = field(default_factory=dict)

    def sub_bars(self, symbol: str) -> Callable[[Bar], list[Bar] | None]:
        fine = self.fine.get(symbol) or []
        starts = [b.open_time for b in fine]

        def provider(bar: Bar) -> list[Bar] | None:
            if not fine or (bar.end - bar.open_time).total_seconds() <= 300:
                return None
            i = bisect_right(starts, bar.open_time) - 1
            if i < 0 or starts[i] != bar.open_time:
                return None
            want = int((bar.end - bar.open_time).total_seconds() // 300)
            out = fine[i:i + want]
            contiguous = len(out) == want and all(a.end == b.open_time for a, b in pairwise(out))
            return out if contiguous and out[-1].end == bar.end else None

        return provider

    def mark(self, symbol: str, timeframe: str, at: datetime) -> Decimal | None:
        bars = self.bars.get((symbol, timeframe)) or []
        ends = [b.end for b in bars]
        i = bisect_right(ends, at) - 1
        return bars[i].close if i >= 0 else None


def _lot_in_base(spec: dict[str, str]) -> Decimal:
    return Decimal(spec["contract_value"]) * Decimal(spec["lot_size"])


def simulate_portfolio(decisions: list[dict[str, Any]], market: Market, cfg: Any, *, scenario: Any,
                       segment: tuple[str, datetime, datetime], risk_params: Any) -> dict[str, Any]:
    from app.risk.engine import PRECISION, size_position

    name, seg_start, seg_end = segment
    cash = cfg.initial_capital
    open_pos: list[dict[str, Any]] = []
    pending: list[tuple[datetime, int, Decimal, dict[str, Any]]] = []  # (time, order, cash change, position)
    trades, skipped, curve = [], [], [{"time": seg_start, "equity": cash, "mtm_equity": cash, "event": "start"}]

    def realize(until: datetime | None) -> None:
        nonlocal cash
        pending.sort(key=lambda x: (x[0], x[1]))
        while pending and (until is None or pending[0][0] <= until):
            at, order, change, pos = pending.pop(0)
            cash += change
            pos["remaining_events"] -= 1
            if pos["remaining_events"] == 0:
                open_pos.remove(pos)
            curve.append({"time": at, "equity": cash, "mtm_equity": None,
                          "event": ("entry_fee", "exit", "funding")[order]})

    seq = 0
    for d in decisions:
        at = datetime.fromisoformat(d["decision_time"])
        if not seg_start <= at < seg_end:
            continue
        realize(at)
        for pos in open_pos:  # legs not yet closed shrink the open quantity
            pos["open_qty"] = pos["quantity"] - sum((lg["quantity"] for lg in pos["legs"]
                                                     if lg["time"] <= at), Decimal(0))
        mtm = cash + sum((p["open_qty"] * ((market.mark(p["symbol"], p["timeframe"], at) or p["entry_fill"])
                                           - p["entry_fill"]) * p["side"] for p in open_pos), Decimal(0))
        curve.append({"time": at, "equity": cash, "mtm_equity": mtm, "event": "decision"})
        risk = d["risk"]
        if risk["decision"] not in TRADEABLE or d.get("levels") is None:
            continue

        def skip(reason: str, decision: dict[str, Any] = d, when: datetime = at) -> None:
            skipped.append({"decision_time": when, "symbol": decision["symbol"], "timeframe": decision["timeframe"],
                            "reason": reason})

        symbol, tf = d["symbol"], d["timeframe"]
        if any(p["symbol"] == symbol for p in open_pos):
            skip("position_open_on_symbol")
            continue
        if len(open_pos) >= cfg.max_concurrent_positions:
            skip("max_concurrent_positions")
            continue
        spec = cfg.instruments.get(symbol)
        if spec is None and not cfg.fractional_units:
            skip("no_contract_specification")
            continue
        entry, stop = Decimal(risk["entry_reference"]), Decimal(risk["stop"])
        side = 1 if d["levels"]["side"] == "LONG" else -1
        open_risk = sum((p["open_qty"] * p["loss_per_unit"] for p in open_pos), Decimal(0))
        account = {"equity": format(cash, "f"), "risk_percent": format(cfg.risk_percent, "f"),
                   "leverage": None if cfg.leverage is None else format(cfg.leverage, "f"),
                   "open_risk_percent": format(open_risk / cash * 100, "f") if cash > 0 else None}
        if cash <= 0:
            skip("no_equity")
            continue
        with localcontext() as ctx:
            ctx.prec = PRECISION
            sizing = size_position(entry=entry, stop_distance=abs(entry - stop), fee=Decimal(risk["fee_per_unit"]),
                                   account=account, instrument=dict(spec or {}), params=risk_params,
                                   suitability=risk["suitability"])
        if sizing["status"] not in ("ok", "reduced"):
            skip((sizing["reasons"] or [{"code": sizing["status"]}])[0]["code"])
            continue
        qty = sizing["quantity_base"]
        notional = qty * entry
        exposure = sum((p["open_qty"] * p["entry_ref"] for p in open_pos), Decimal(0)) + notional
        if exposure > cash * cfg.max_portfolio_exposure_percent / 100:
            skip("portfolio_exposure_limit")
            continue
        if cfg.leverage is not None:
            margin = sum((p["open_qty"] * p["entry_ref"] for p in open_pos), Decimal(0)) / cfg.leverage
            if margin + notional / cfg.leverage > cash:
                skip("insufficient_margin")
                continue
        out = simulate_trade(bars=market.bars.get((symbol, tf)) or [], decision_time=at, side=side, stop=stop,
                             targets=[Decimal(x) for x in risk["targets"]], fractions=cfg.exit_fractions,
                             quantity=qty, lot=_lot_in_base(spec) if spec else QUANTUM, scenario=scenario,
                             max_holding_bars=cfg.max_holding_bars[tf], end_time=seg_end,
                             funding=market.funding.get(symbol), sub_bars=market.sub_bars(symbol))
        if out["status"] != "filled":
            skip(out["skip_reason"])
            continue
        seq += 1
        pos = {"symbol": symbol, "timeframe": tf, "side": side, "quantity": qty, "open_qty": qty,
               "entry_ref": out["entry_ref"], "entry_fill": out["entry_fill"], "legs": out["legs"],
               "loss_per_unit": sizing["loss_per_unit"], "remaining_events": 0}
        events = [(out["entry_time"], 0, -out["entry_fee"])]
        events += [(lg["time"], 1, lg["pnl_net"]) for lg in out["legs"]]
        events.append((out["exit_time"], 2, out["funding"]))
        for when, order, change in events:
            pending.append((when, order, change, pos))
        pos["remaining_events"] = len(events)
        open_pos.append(pos)
        realize(at)  # the entry fee is paid now: a decision at the same time sizes from the reduced cash
        trades.append({
            "n": seq, "segment": name, "symbol": symbol, "timeframe": tf, "decision_time": at,
            "side": "LONG" if side > 0 else "SHORT", "score": d["signal"]["score"], "quality": d["signal"]["quality"],
            "regime": d["signal"].get("regime"), "risk_decision": risk["decision"],
            "risk_cautions": risk.get("cautions") or [], "signal_cautions": d["signal"].get("cautions") or [],
            "stop": stop, "targets": [Decimal(x) for x in risk["targets"]],
            "sizing": {"status": sizing["status"], "risk_percent_applied": sizing["risk_percent_applied"],
                       "adjustments": [a["code"] for a in sizing["adjustments"]],
                       "equity_at_decision": cash, "open_risk_at_decision": open_risk,
                       "contracts": sizing.get("contracts"), "planned_risk": sizing["actual_risk_amount"]},
            "notional": notional, **{k: out[k] for k in (
                "entry_time", "entry_ref", "entry_fill", "quantity", "legs", "exit_time", "exit_reason",
                "holding_bars", "holding_seconds", "gross_pnl", "net_pnl", "fees", "spread_cost", "slippage_cost",
                "funding", "funding_events", "funding_assumed", "r_gross", "r_net", "flags")}})
    realize(None)
    curve.append({"time": seg_end, "equity": cash, "mtm_equity": cash, "event": "end"})
    return {"segment": name, "start": seg_start, "end": seg_end, "trades": trades, "skipped": skipped,
            "curve": curve, "final_equity": cash}


def shadow_outcome(d: dict[str, Any], market: Market, cfg: Any, scenarios: dict[str, Any]) -> dict[str, Any] | None:
    """The counterfactual outcome of a decision's levels, in R, for ONE base unit and independent of any account
    (not a portfolio): used only to analyse what the rules did."""
    lv = d.get("levels")
    if lv is None:
        return None
    at = datetime.fromisoformat(d["decision_time"])
    out: dict[str, Any] = {"side": lv["side"], "shadow": lv["shadow"], "r_net": {}}
    for name, scenario in scenarios.items():
        sim = simulate_trade(bars=market.bars.get((d["symbol"], d["timeframe"])) or [], decision_time=at,
                             side=1 if lv["side"] == "LONG" else -1, stop=Decimal(lv["stop"]),
                             targets=[Decimal(x) for x in lv["targets"]], fractions=cfg.exit_fractions,
                             quantity=Decimal(1), lot=QUANTUM, scenario=scenario,
                             max_holding_bars=cfg.max_holding_bars[d["timeframe"]], end_time=cfg.end,
                             funding=market.funding.get(d["symbol"]), sub_bars=market.sub_bars(d["symbol"]))
        if sim["status"] != "filled":
            return {**out, "status": "skipped", "skip_reason": sim["skip_reason"]}
        out.update({"status": "filled", "exit_reason": sim["exit_reason"], "r_gross": sim["r_gross"],
                    "entry_time": sim["entry_time"], "exit_time": sim["exit_time"],
                    "holding_seconds": sim["holding_seconds"]})
        out["r_net"][name] = sim["r_net"]
    return out
