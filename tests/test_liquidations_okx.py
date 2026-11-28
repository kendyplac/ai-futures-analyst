"""Stage 7.4: parsing of OKX liquidation-orders frames (REAL recorded frames + synthetic variants)."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.market_data.okx_liquidations import CHANNEL, SOURCE, MessageError, liquidated_side, parse_frame, subscription

FIX = Path(__file__).parent / "fixtures" / "okx_ws_real_liquidations.jsonl"
ARG = {"channel": "liquidation-orders", "instType": "SWAP"}


def real_frames():
    return [json.loads(line) for line in FIX.read_text().splitlines()]


def detail(**kw):
    base = {"bkLoss": "0", "bkPx": "59278.5", "ccy": "", "posSide": "long", "side": "sell", "sz": "0.71",
            "ts": "1795894221839"}
    base.update(kw)
    return {k: v for k, v in base.items() if v is not ...}


def frame(*groups):
    return json.dumps({"arg": ARG, "data": list(groups)})


def group(inst="BTC-USDT-SWAP", *details):
    return {"details": list(details) or [detail()], "instFamily": inst.rsplit("-", 1)[0], "instId": inst,
            "instType": "SWAP", "uly": inst.rsplit("-", 1)[0]}


def test_real_recorded_session_parses():
    frames = [parse_frame(f["raw"]) for f in real_frames()]
    kinds = [f.kind for f in frames]
    assert kinds[0] == "subscribed" and kinds.count("pong") == 2 and kinds.count("data") == 13
    events = [e for f in frames for e in f.events]
    assert len(events) == 13 and not any(f.rejected for f in frames)
    first = events[0]
    assert (first.symbol, first.side, first.pos_side, first.liquidated_side) == ("SNXX-USDT-SWAP", "buy", "short", "short")
    assert first.size == Decimal(8) and first.bankruptcy_price == Decimal("1.906") and first.bankruptcy_loss == Decimal(0)
    assert first.ts == datetime(2026, 11, 27, 17, 56, 9, 797000, tzinfo=UTC) and first.ccy is None
    assert first.source == SOURCE and first.inst_type == "SWAP"
    assert {e.liquidated_side for e in events if e.side == "sell"} == {"long"}
    assert any(e.size == Decimal("2.016") for e in events)  # fractional contracts are kept exactly


def test_several_groups_and_details_one_bad_detail_is_isolated():
    f = parse_frame(frame(group("BTC-USDT-SWAP", detail(), detail(sz="NaN"), detail(sz="1.5", ts="1795894221840")),
                          group("ETH-USDT-SWAP", detail(side="buy", posSide="short", bkPx="3000")),
                          {"details": [detail()]}, group("SOL-USDT-SWAP", *[]) | {"details": []}))
    assert f.kind == "data" and [(e.symbol, e.size) for e in f.events] == [
        ("BTC-USDT-SWAP", Decimal("0.71")), ("BTC-USDT-SWAP", Decimal("1.5")), ("ETH-USDT-SWAP", Decimal("0.71"))]
    assert f.rejected == [("BTC-USDT-SWAP", "non-finite sz"), ("<group 2>", "group without instId"),
                          ("SOL-USDT-SWAP", "group without details")]


@pytest.mark.parametrize("change, reason", [
    ({"sz": ...}, "missing sz"), ({"bkPx": ""}, "missing bkPx"), ({"ts": ...}, "missing or bad ts"),
    ({"ts": "soon"}, "missing or bad ts"), ({"side": ...}, "missing side"), ({"sz": "1,5"}, "bad decimal in sz"),
    ({"bkPx": "Infinity"}, "non-finite bkPx"), ({"sz": "-1"}, "non-positive sz"), ({"bkPx": "0"}, "non-positive bkPx"),
    ({"sz": 1.5}, "invalid sz"), ({"side": "hold"}, "unknown side"), ({"posSide": "both"}, "unknown posSide"),
    ({"side": "buy", "posSide": "long"}, "contradicts"), ({"bkLoss": "abc"}, "bad decimal in bkLoss"),
])
def test_invalid_details_are_rejected_with_a_reason(change, reason):
    f = parse_frame(frame(group("BTC-USDT-SWAP", detail(**change))))
    assert f.events == [] and len(f.rejected) == 1 and reason in f.rejected[0][1]


def test_optional_fields_and_net_mode():
    f = parse_frame(frame(group("BTC-USDT-SWAP", detail(bkLoss="", ccy="", posSide="net", side="buy"),
                                detail(posSide=..., side="sell", bkLoss="12.5"))))
    a, b = f.events
    assert a.bankruptcy_loss is None and a.pos_side == "net" and a.liquidated_side == "short"
    assert b.pos_side is None and b.liquidated_side == "long" and b.bankruptcy_loss == Decimal("12.5")
    assert liquidated_side("sell", "long") == "long" and liquidated_side("buy", "") == "short"
    with pytest.raises(MessageError):
        liquidated_side("sell", "short")


@pytest.mark.parametrize("raw", [b"\x00", "not json", "[1, 2]", json.dumps({"arg": ARG}), json.dumps({"data": []}),
                                 json.dumps({"arg": "x", "data": []})])
def test_malformed_frames_raise(raw):
    with pytest.raises(MessageError):
        parse_frame(raw)


def test_events_acks_errors_notices_and_other_channels():
    assert parse_frame("pong").kind == "pong"
    assert parse_frame(json.dumps({"event": "subscribe", "arg": ARG, "connId": "x"})).kind == "subscribed"
    assert parse_frame(json.dumps({"event": "unsubscribe", "arg": ARG})).kind == "unsubscribed"
    other = parse_frame(json.dumps({"event": "subscribe", "arg": {"channel": "tickers", "instId": "BTC-USDT-SWAP"}}))
    assert other.kind == "ignored"
    err = parse_frame(json.dumps({"event": "error", "code": "60012", "msg": "Illegal request", "connId": "x"}))
    assert (err.kind, err.code, err.message) == ("error", "60012", "Illegal request")
    notice = parse_frame(json.dumps({"event": "notice", "code": "64008", "msg": "service upgrade"}))
    assert (notice.kind, notice.code) == ("notice", "64008")
    assert parse_frame(json.dumps({"event": "login"})).kind == "ignored"
    assert parse_frame(json.dumps({"arg": {"channel": "tickers"}, "data": [{}]})).kind == "ignored"
    empty = parse_frame(json.dumps({"arg": ARG, "data": []}))
    assert empty.kind == "data" and empty.events == [] and empty.rejected == []
    assert subscription() == {"channel": CHANNEL, "instType": "SWAP"}
