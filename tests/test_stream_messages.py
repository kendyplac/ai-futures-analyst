"""WebSocket message parsing: real recorded OKX frames first, then synthetic malformed input."""

import json
from decimal import Decimal

import pytest

from app.market_data.stream.messages import (
    CHANNEL_TO_TIMEFRAME,
    CandleUpdate,
    ErrorEvent,
    Ignored,
    MessageError,
    Notice,
    Pong,
    SubscribeAck,
    TickerUpdate,
    candle_channel,
    parse_message,
)
from app.market_data.timeframes import Timeframe, from_millis
from tests.stream_helpers import real_frames, real_raw


def test_real_ticker_frame():
    raw = real_raw("public", lambda d: "data" in d and d["arg"]["instId"] == "BTC-USDT-SWAP")
    (msg,) = parse_message(raw)
    row = json.loads(raw)["data"][0]
    assert isinstance(msg, TickerUpdate)
    t = msg.ticker
    assert (t.exchange, t.symbol, t.source) == ("okx", "BTC-USDT-SWAP", "okx_ws_v5")
    assert t.last_price == Decimal(row["last"]) and t.volume_24h_base == Decimal(row["volCcy24h"])
    assert t.ts == from_millis(int(row["ts"])) and t.ts.utcoffset().total_seconds() == 0


def test_real_open_candle_frame_is_not_final():
    raw = real_raw("business", lambda d: "data" in d and d["data"][0][8] == "0")
    (msg,) = parse_message(raw)
    row = json.loads(raw)["data"][0]
    c = msg.candle
    assert isinstance(msg, CandleUpdate) and c.is_final is False
    assert c.timeframe is Timeframe.M1 and c.source == "okx_ws_v5" and c.exchange == "okx"
    assert c.open_time == from_millis(int(row[0]))
    assert (c.open, c.high, c.low, c.close) == tuple(Decimal(x) for x in row[1:5])
    assert c.volume == Decimal(row[6]) and c.quote_volume == Decimal(row[7])  # base volume, not contracts
    assert (c.close_time - c.open_time).total_seconds() == 59.999


def test_real_confirmed_candle_frame_is_final():
    raws = [r["raw"] for r in real_frames("business") if r["raw"] != "pong" and "data" in json.loads(r["raw"])
            and json.loads(r["raw"])["data"][0][8] == "1"]
    assert len(raws) == 2  # BTC and ETH, from a real minute rollover
    assert {parse_message(r)[0].candle.symbol for r in raws} == {"BTC-USDT-SWAP", "ETH-USDT-SWAP"}
    assert all(parse_message(r)[0].candle.is_final for r in raws)


def test_real_ack_error_and_pong_frames():
    acks = [m for r in real_frames() if r["raw"] != "pong" and '"event":"subscribe"' in r["raw"] for m in parse_message(r["raw"])]
    assert acks and all(isinstance(a, SubscribeAck) for a in acks)
    assert {(a.channel, a.inst_id) for a in acks} >= {("tickers", "BTC-USDT-SWAP"), ("candle1m", "ETH-USDT-SWAP")}
    err = [parse_message(r["raw"])[0] for r in real_frames() if '"event":"error"' in r["raw"]]
    assert len(err) == 1 and isinstance(err[0], ErrorEvent) and err[0].code == "60018"
    assert "NOPE-USDT-SWAP" in err[0].message
    assert parse_message("pong") == [Pong()]


def test_documented_service_upgrade_notice():
    # Built from the documented format (code 64008); not a recorded frame.
    raw = json.dumps({"event": "notice", "code": "64008", "msg": "The connection will soon be closed for a service upgrade. Please reconnect.", "connId": "x"})
    (msg,) = parse_message(raw)
    assert isinstance(msg, Notice) and msg.code == "64008"


def test_unknown_events_and_channels_are_ignored_not_errors():
    assert isinstance(parse_message('{"event":"channel-conn-count","channel":"orders","connCount":"1"}')[0], Ignored)
    other = {"arg": {"channel": "trades", "instId": "BTC-USDT-SWAP"}, "data": [{"x": 1}]}
    assert isinstance(parse_message(json.dumps(other))[0], Ignored)


def test_all_timeframes_have_a_candle_channel():
    assert {candle_channel(tf) for tf in Timeframe} == {
        "candle1m", "candle5m", "candle15m", "candle1H", "candle4H", "candle1Dutc"}
    assert set(CHANNEL_TO_TIMEFRAME.values()) == set(Timeframe)


def test_multiple_rows_in_one_frame():
    row = lambda ts: [str(ts), "100", "102", "98", "101", "5", "0.5", "50", "1"]
    frame = {"arg": {"channel": "candle1m", "instId": "BTC-USDT-SWAP"}, "data": [row(1795784040000), row(1795784100000)]}
    assert [m.candle.open_time for m in parse_message(json.dumps(frame))] == [from_millis(1795784040000), from_millis(1795784100000)]


def _ticker(**over):
    row = {"instId": "BTC-USDT-SWAP", "last": "100", "volCcy24h": "5", "ts": "1795784071763", **over}
    return json.dumps({"arg": {"channel": "tickers", "instId": "BTC-USDT-SWAP"}, "data": [row]})


def _candle(row):
    return json.dumps({"arg": {"channel": "candle1m", "instId": "BTC-USDT-SWAP"}, "data": [row]})


GOOD = ["1795784040000", "100", "102", "98", "101", "5", "0.5", "50", "0"]


def _mut(index, value):
    row = list(GOOD)
    row[index] = value
    return row


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        "42",
        "{}",
        '{"foo": 1}',
        json.dumps({"arg": {"channel": "tickers", "instId": "BTC-USDT-SWAP"}, "data": []}),
        json.dumps({"arg": {"channel": "tickers"}, "data": [{}]}),
        json.dumps({"arg": "x", "data": []}),
        _ticker(instId="ETH-USDT-SWAP"),  # does not match the subscription
        _ticker(last="NaN"),
        _ticker(last="0"),
        _ticker(last="-5"),
        _ticker(volCcy24h="-1"),
        _ticker(ts="abc"),
        _ticker(last="oops"),
        json.dumps({"arg": {"channel": "tickers", "instId": "BTC-USDT-SWAP"}, "data": ["x"]}),
        _candle(_mut(2, "50")),  # high below open/close
        _candle(_mut(3, "0")),
        _candle(_mut(8, "2")),  # invalid confirm flag
        _candle(_mut(0, "1795784040001")),  # not aligned to the minute
        _candle(_mut(1, "NaN")),
        _candle(GOOD[:5]),  # truncated
        _candle("not-a-row"),
        '{"event": "subscribe"}',  # ack without arg
        b"\x01\x02",  # binary frame
    ],
)
def test_malformed_frames_raise_message_error(raw):
    with pytest.raises(MessageError):
        parse_message(raw)
