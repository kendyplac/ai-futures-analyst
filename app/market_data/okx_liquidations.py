"""Parsing of OKX public ``liquidation-orders`` WebSocket frames (Stage 7.4). Pure functions, no I/O.

Verified against the official docs and a live session on ``wss://ws.okx.com/ws/v5/public``
(2026-11-28, see ``tests/fixtures/okx_ws_real_liquidations.jsonl``):

* subscribe: ``{"op": "subscribe", "args": [{"channel": "liquidation-orders", "instType": "SWAP"}]}``;
  ack ``{"event": "subscribe", "arg": {"channel": "liquidation-orders", "instType": "SWAP"}, "connId": ..}``;
* push: ``{"arg": {...}, "data": [{"instId", "instType", "instFamily", "uly", "details": [{"side",
  "posSide", "sz", "bkPx", "bkLoss", "ccy", "ts"}, ...]}, ...]}`` - one group per instrument, each with
  one or more liquidations;
* ``side`` = side of the liquidation order (buy / sell); ``posSide`` = long / short (hedge mode) or net;
* ``sz`` = quantity, in CONTRACTS for SWAP / FUTURES; ``bkPx`` = "liquidation mark price" (the price
  of the transaction with the system's liquidation account - not a market fill); ``bkLoss`` =
  bankruptcy loss (no currency documented); ``ccy`` only for MARGIN; ``ts`` = liquidation time (ms).

OKX: "This data doesn't represent the total number of liquidations on OKX" and "the updated data is
not necessarily in chronological order" (live: events up to ~26 h old were pushed after subscribing).

Each liquidation is validated on its own: a bad one is reported in ``rejected`` and the valid others
of the same frame are kept. A frame that is not a recognizable OKX message raises :class:`MessageError`.
"""

import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from app.market_data.models import LiquidationEvent
from app.market_data.timeframes import from_millis

CHANNEL = "liquidation-orders"
SOURCE = "okx_ws_liquidation_orders"
EXCHANGE = "okx"


class MessageError(ValueError):
    """The frame is not a valid OKX message; it is counted and ignored."""


@dataclass
class ParsedFrame:
    kind: str  # pong | subscribed | unsubscribed | error | notice | data | ignored
    events: list[LiquidationEvent] = field(default_factory=list)
    rejected: list[tuple[str, str]] = field(default_factory=list)  # (label, reason) per bad liquidation
    code: str | None = None
    message: str | None = None


def subscription(inst_type: str = "SWAP") -> dict[str, str]:
    return {"channel": CHANNEL, "instType": inst_type}


def liquidated_side(side: str, pos_side: str | None) -> str:
    """The liquidated position: a SELL liquidation order closes a long, a BUY order closes a short.
    ``posSide`` long/short must agree with that; ``net`` or empty is decided by ``side`` alone."""
    if side not in ("buy", "sell"):
        raise MessageError(f"unknown side {side!r}")
    derived = "long" if side == "sell" else "short"
    if pos_side in (None, "", "net"):
        return derived
    if pos_side not in ("long", "short"):
        raise MessageError(f"unknown posSide {pos_side!r}")
    if pos_side != derived:
        raise MessageError(f"side {side!r} contradicts posSide {pos_side!r}")
    return derived


def _dec(value: Any, name: str, *, optional: bool = False) -> Decimal | None:
    if value in (None, ""):
        if optional:
            return None
        raise MessageError(f"missing {name}")
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise MessageError(f"invalid {name}")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise MessageError(f"bad decimal in {name}") from None
    if not number.is_finite():
        raise MessageError(f"non-finite {name}")
    return number


def _detail(group: dict[str, Any], detail: Any, inst_type: str) -> LiquidationEvent:
    if not isinstance(detail, dict):
        raise MessageError("liquidation detail is not an object")
    side = detail.get("side")
    if not isinstance(side, str) or not side:
        raise MessageError("missing side")
    pos_side = detail.get("posSide") if isinstance(detail.get("posSide"), str) else None
    size = _dec(detail.get("sz"), "sz")
    px = _dec(detail.get("bkPx"), "bkPx")
    if size <= 0:
        raise MessageError("non-positive sz")
    if px <= 0:
        raise MessageError("non-positive bkPx")
    try:
        ts = from_millis(int(str(detail.get("ts"))))
    except (TypeError, ValueError, OverflowError):
        raise MessageError("missing or bad ts") from None
    ccy = detail.get("ccy")
    return LiquidationEvent(
        exchange=EXCHANGE, inst_type=inst_type, symbol=group["instId"], side=side, pos_side=pos_side or None,
        liquidated_side=liquidated_side(side, pos_side), size=size, bankruptcy_price=px,
        bankruptcy_loss=_dec(detail.get("bkLoss"), "bkLoss", optional=True),
        ccy=ccy if isinstance(ccy, str) and ccy else None, ts=ts, source=SOURCE)


def parse_frame(raw: str | bytes) -> ParsedFrame:
    if isinstance(raw, bytes):
        raise MessageError("unexpected binary frame")
    if raw == "pong":
        return ParsedFrame("pong")
    try:
        doc = json.loads(raw)
    except ValueError:
        raise MessageError("frame is not JSON") from None
    if not isinstance(doc, dict):
        raise MessageError("frame is not a JSON object")
    event = doc.get("event")
    if event is not None:
        arg = doc.get("arg") if isinstance(doc.get("arg"), dict) else {}
        if event in ("subscribe", "unsubscribe"):
            if arg.get("channel") != CHANNEL:
                return ParsedFrame("ignored", message=f"ack for channel {arg.get('channel')!r}")
            return ParsedFrame("subscribed" if event == "subscribe" else "unsubscribed")
        if event == "error":
            return ParsedFrame("error", code=str(doc.get("code", "")), message=str(doc.get("msg", ""))[:200])
        if event == "notice":
            return ParsedFrame("notice", code=str(doc.get("code", "")), message=str(doc.get("msg", ""))[:200])
        return ParsedFrame("ignored", message=f"event {str(event)[:40]}")
    arg, data = doc.get("arg"), doc.get("data")
    if not isinstance(arg, dict) or not isinstance(data, list):
        raise MessageError("unrecognized frame")
    if arg.get("channel") != CHANNEL:
        return ParsedFrame("ignored", message=f"channel {str(arg.get('channel'))[:40]}")
    out = ParsedFrame("data")
    for n, group in enumerate(data):
        inst = group.get("instId") if isinstance(group, dict) else None
        label = inst if isinstance(inst, str) and inst else f"<group {n}>"
        if not isinstance(group, dict) or not isinstance(inst, str) or not inst:
            out.rejected.append((label, "group without instId"))
            continue
        details = group.get("details")
        if not isinstance(details, list) or not details:
            out.rejected.append((label, "group without details"))
            continue
        inst_type = group.get("instType") if isinstance(group.get("instType"), str) else str(arg.get("instType", ""))
        for detail in details:
            try:
                out.events.append(_detail(group, detail, inst_type))
            except MessageError as exc:
                out.rejected.append((label, str(exc)))
    return out
