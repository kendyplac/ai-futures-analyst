"""Parsing and validation of OKX WebSocket frames (public + business endpoints).

Wire formats were verified against real frames recorded from ``wss://ws.okx.com``
(see ``tests/fixtures/okx_ws_real_session.jsonl``) and the official docs:

* ``pong`` — plain text reply to the text frame ``ping``.
* ``{"event": "subscribe", "arg": {...}, "connId": ...}`` — subscription ack.
* ``{"event": "error", "code": "60018", "msg": ...}`` — error (e.g. unknown instrument).
* ``{"event": "notice", "code": "64008", ...}`` — service upgrade; reconnect soon.
* ``{"arg": {"channel": "tickers", "instId": ...}, "data": [ {...ticker...} ]}``
* ``{"arg": {"channel": "candle1m", "instId": ...}, "data": [[ts,o,h,l,c,vol,volCcy,volCcyQuote,confirm]]}``
  with ``confirm`` "0" = forming, "1" = closed.

Anything that does not validate raises :class:`MessageError`; callers drop the frame.
"""

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from app.market_data.models import Candle, Ticker
from app.market_data.okx import BAR_MAP, CANDLE_ERRORS, build_candle
from app.market_data.timeframes import Timeframe, from_millis

EXCHANGE = "okx"
SOURCE = "okx_ws_v5"

CHANNEL_TO_TIMEFRAME: dict[str, Timeframe] = {f"candle{bar}": tf for tf, bar in BAR_MAP.items()}


def candle_channel(timeframe: Timeframe) -> str:
    return f"candle{BAR_MAP[timeframe]}"


class MessageError(ValueError):
    """The frame is not a valid OKX message; it must be ignored."""


@dataclass(frozen=True, slots=True)
class Pong:
    pass


@dataclass(frozen=True, slots=True)
class SubscribeAck:
    channel: str
    inst_id: str


@dataclass(frozen=True, slots=True)
class ErrorEvent:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class Notice:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class TickerUpdate:
    ticker: Ticker


@dataclass(frozen=True, slots=True)
class CandleUpdate:
    candle: Candle


@dataclass(frozen=True, slots=True)
class Ignored:
    reason: str


Message = Pong | SubscribeAck | ErrorEvent | Notice | TickerUpdate | CandleUpdate | Ignored


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise MessageError(f"missing or invalid {field}")
    return value


def _dec(row: dict[str, Any], field: str) -> Decimal:
    try:
        number = Decimal(str(row[field]))
    except (KeyError, InvalidOperation):
        raise MessageError(f"missing or invalid {field}") from None
    if not number.is_finite():
        raise MessageError(f"non-finite {field}")
    return number


def _parse_ticker(inst_id: str, row: Any) -> TickerUpdate:
    if not isinstance(row, dict):
        raise MessageError("ticker row is not an object")
    if row.get("instId") != inst_id:
        raise MessageError("ticker instId does not match subscription")
    last = _dec(row, "last")
    volume = _dec(row, "volCcy24h")
    if last <= 0 or volume < 0:
        raise MessageError("ticker has non-positive price or negative volume")
    try:
        ts = from_millis(int(row["ts"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        raise MessageError("missing or invalid ts") from None
    return TickerUpdate(
        Ticker(
            exchange=EXCHANGE,
            symbol=inst_id,
            last_price=last,
            volume_24h_base=volume,
            ts=ts,
            source=SOURCE,
        )
    )


def _parse_candle(inst_id: str, timeframe: Timeframe, row: Any) -> CandleUpdate:
    try:
        return CandleUpdate(build_candle(inst_id, timeframe, row, exchange=EXCHANGE, source=SOURCE))
    except CANDLE_ERRORS as exc:
        raise MessageError(f"invalid candle: {exc}") from None


def parse_message(raw: str | bytes) -> list[Message]:
    """Parse one text frame into zero or more messages. Raises :class:`MessageError`."""
    if isinstance(raw, bytes):
        raise MessageError("unexpected binary frame")
    if raw == "pong":
        return [Pong()]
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
            return [SubscribeAck(_text(arg.get("channel"), "arg.channel"), _text(arg.get("instId"), "arg.instId"))]
        if event == "error":
            return [ErrorEvent(str(doc.get("code", "")), str(doc.get("msg", ""))[:200])]
        if event == "notice":
            return [Notice(str(doc.get("code", "")), str(doc.get("msg", ""))[:200])]
        return [Ignored(f"event:{event}")]

    arg, data = doc.get("arg"), doc.get("data")
    if not isinstance(arg, dict) or not isinstance(data, list):
        raise MessageError("unrecognized frame")
    channel, inst_id = _text(arg.get("channel"), "arg.channel"), _text(arg.get("instId"), "arg.instId")
    if not data:
        raise MessageError("empty data")
    if channel == "tickers":
        return [_parse_ticker(inst_id, row) for row in data]
    timeframe = CHANNEL_TO_TIMEFRAME.get(channel)
    if timeframe is not None:
        return [_parse_candle(inst_id, timeframe, row) for row in data]
    return [Ignored(f"channel:{channel}")]
