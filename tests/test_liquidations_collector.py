"""Stage 7.4: liquidation collector over a scripted WebSocket (SYNTHETIC transport; payloads synthetic
unless they come from the REAL recorded fixture). No network."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config.settings import Settings
from app.database import models as dbm
from app.derivatives.collecting import CollectorDisabled
from app.derivatives.liquidations import LiquidationCollector, liquidation_record
from app.derivatives.repository import DerivativesRepository
from app.market_data.cancellation import CancelToken
from app.market_data.models import ContractInfo, LiquidationEvent
from tests.stream_helpers import FakeWs, ScriptedConnect, auto_ack, eventually, run

ARG = {"channel": "liquidation-orders", "instType": "SWAP"}
FIX = Path(__file__).parent / "fixtures" / "okx_ws_real_liquidations.jsonl"


def contract(sym, *, quote="USDT", asset_class="crypto", ct_val="0.01", kind="linear"):
    base = sym.split("-")[0]
    return ContractInfo(sym, base, quote, "PERPETUAL", "TRADING", asset_class=asset_class,
                        contract_value=Decimal(ct_val) if ct_val else None, contract_value_ccy=base if ct_val else None,
                        contract_multiplier=Decimal(1) if ct_val else None, settle_ccy=quote, contract_kind=kind)


class Adapter:
    def __init__(self, contracts, fail=False):
        self.contracts, self.fail, self.calls = contracts, fail, 0

    def list_contracts(self):
        self.calls += 1
        if self.fail:
            raise RuntimeError("instruments down")
        return self.contracts


CONTRACTS = [contract("BTC-USDT-SWAP"), contract("ETH-USDT-SWAP", ct_val="0.1"),
             contract("AAPL-USDT-SWAP", asset_class="equity", ct_val="1"), contract("BTC-USD-SWAP", quote="USD")]


def ms(t: datetime) -> str:
    return str(int(t.timestamp() * 1000))


def det(t=None, side="sell", pos="long", sz="2", px="59000.5", loss="0"):
    return {"bkLoss": loss, "bkPx": px, "ccy": "", "posSide": pos, "side": side, "sz": sz,
            "ts": ms(t or datetime.now(UTC))}


def frame(*groups):
    return json.dumps({"arg": ARG, "data": [{"details": list(d), "instId": inst, "instType": "SWAP"} for inst, *d in groups]})


def settings(**kw):
    base = dict(derivatives_enabled=True, stream_heartbeat_seconds=1, stream_reconnect_base_seconds=0.01,
                stream_reconnect_max_seconds=0.02, stream_connect_timeout_seconds=1)
    base.update(kw)
    return Settings(_env_file=None, **base)


def make(engine, connect, *, adapter=None, s=None, **kw):
    kw.setdefault("flush_seconds", 0.05)
    return LiquidationCollector(s or settings(), DerivativesRepository(engine), adapter or Adapter(CONTRACTS),
                                connect=connect, **kw)


def stored(engine):
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(dbm.DerivativeLiquidation))


def coverage_rows(engine):
    with Session(engine) as s:
        return list(s.scalars(select(dbm.DerivativeCoverageInterval).order_by(dbm.DerivativeCoverageInterval.started_at)))


async def started(c, connect, n=1):
    task = asyncio.ensure_future(c.run())
    await eventually(lambda: len(connect.sockets) >= n and c.report is not None and c.report.subscriptions_acked >= n)
    return task


def q(engine, sym, as_of=None, **kw):
    return DerivativesRepository(engine).query("liquidations", exchange="okx", symbol=sym,
                                               as_of=as_of or datetime.now(UTC) + timedelta(hours=1), **kw)


# ------------------------------------------------------------------ control


def test_disabled_by_default_and_nothing_on_import(engine):
    import importlib

    import app.derivatives.liquidations as mod

    importlib.reload(mod)  # no connection, no task, no thread on import
    connect = ScriptedConnect()
    c = LiquidationCollector(Settings(_env_file=None), DerivativesRepository(engine), Adapter(CONTRACTS), connect=connect)
    with pytest.raises(CollectorDisabled):
        run(c.run(duration_seconds=1))
    assert connect.calls == []
    with pytest.raises(ValueError):
        LiquidationCollector(settings(), DerivativesRepository(engine), Adapter([]), batch_max=10, buffer_max=5)


def test_subscribe_store_and_stop_with_final_flush(engine):
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect, flush_seconds=30)  # nothing is flushed before the stop
        task = await started(c, connect)
        ws = connect.sockets[0]
        assert ws.subscribed_args() == [ARG]
        t = datetime.now(UTC) - timedelta(seconds=2)
        ws.push(frame(("BTC-USDT-SWAP", det(t), det(t + timedelta(milliseconds=1), side="buy", pos="short", sz="0.5")),
                      ("AAPL-USDT-SWAP", det(t)), ("BTC-USD-SWAP", det(t)), ("NEW-USDT-SWAP", det(t))))
        await eventually(lambda: c.report.events_received == 5)
        c.request_stop()
        return await task, t

    report, t = run(go())
    assert report.stop_reason == "stop_requested" and report.error is None and report.unsaved == 0
    assert report.inserted == 2 and report.skipped_instruments == {"not_eligible_or_unknown": 3}
    assert stored(engine) == 2  # received events are written on a normal stop
    long_, short_ = q(engine, "BTC-USDT-SWAP")
    assert (long_.liquidated_side, long_.order_side, long_.pos_side) == ("long", "sell", "long")
    assert long_.size_contracts == Decimal(2) and long_.size_coin == Decimal("0.02") and long_.size_coin_ccy == "BTC"
    assert long_.contract_value == Decimal("0.01") and long_.contract_value_ccy == "BTC"
    assert long_.bankruptcy_price == Decimal("59000.5") and long_.price_ccy == "USDT" and long_.bankruptcy_loss == 0
    assert long_.event_time == t.replace(microsecond=t.microsecond // 1000 * 1000)
    assert long_.available_at == long_.received_at and long_.available_at > long_.event_time
    assert (short_.liquidated_side, short_.size_contracts) == ("short", Decimal("0.5"))
    [iv] = coverage_rows(engine)
    assert iv.ended_at is not None and iv.end_reason == "stop_requested" and iv.last_seen_at >= iv.started_at


def test_real_recorded_frames_through_the_collector(engine):
    rows = [json.loads(line) for line in FIX.read_text().splitlines()]
    when = [datetime.fromtimestamp(rows[0]["received_at_unix"], UTC)]  # the collector sees the recorded times

    async def go():
        connect = ScriptedConnect()
        contracts = [contract(s) for s in ("GRVT-USDT-SWAP", "O-USDT-SWAP", "SNXX-USDT-SWAP")] + [
            contract("SNDK-USDT-SWAP", asset_class="equity"), contract("SOXL-USDT-SWAP", asset_class="equity")]
        c = make(engine, connect, adapter=Adapter(contracts), clock=lambda: when[0])
        task = await started(c, connect)
        for n, row in enumerate(rows[1:], start=2):  # after the recorded ack
            when[0] = datetime.fromtimestamp(row["received_at_unix"], UTC)
            connect.sockets[0].push(row["raw"])
            await eventually(lambda: c.report.frames >= n)
        await eventually(lambda: c.report.frames >= len(rows))
        await eventually(lambda: c.report.inserted == 11)
        c.request_stop()
        return await task

    report = run(go())
    assert report.events_received == 13 and report.skipped_instruments == {"not_eligible_or_unknown": 2}
    assert report.late_events == 1 and report.malformed_frames == 0  # SNXX: ts ~26 h before delivery (REAL)
    # (SNDK / SOXL, also ~26 h late, are equity swaps and not stored)
    assert stored(engine) == 11
    [snxx] = q(engine, "SNXX-USDT-SWAP")
    assert snxx.event_time == datetime(2026, 11, 27, 17, 56, 9, 797000, tzinfo=UTC)
    assert snxx.available_at - snxx.event_time > timedelta(hours=20)  # usable only from delivery
    assert q(engine, "SNXX-USDT-SWAP", as_of=snxx.event_time + timedelta(hours=1)) == []  # no lookahead


def test_late_and_future_events(engine):
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect)
        task = await started(c, connect)
        now = datetime.now(UTC)
        connect.sockets[0].push(frame(("BTC-USDT-SWAP", det(now - timedelta(hours=26)), det(now + timedelta(hours=1)),
                                       det(now + timedelta(minutes=1), sz="3"))))
        await eventually(lambda: c.report.inserted == 2)
        c.request_stop()
        return await task

    report = run(go())
    assert report.late_events == 1 and report.inserted == 2
    assert [k for k in report.events_rejected if "future" in k]  # 1 h ahead: beyond the tolerated clock skew
    old, ahead = q(engine, "BTC-USDT-SWAP")
    assert old.available_at == old.received_at and ahead.available_at == ahead.event_time  # within the skew


def test_duplicates_across_flushes_and_reconnects_are_not_conflicts(engine):
    t = datetime.now(UTC) - timedelta(seconds=5)
    raw = frame(("BTC-USDT-SWAP", det(t)))

    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect)
        task = await started(c, connect)
        connect.sockets[0].push(raw)
        await eventually(lambda: c.report.inserted == 1)
        connect.sockets[0].push(raw)  # the same event again, later
        await eventually(lambda: c.report.duplicates == 1)
        connect.sockets[0].drop()
        await eventually(lambda: len(connect.sockets) == 2 and c.report.subscriptions_acked == 2)
        connect.sockets[1].push(raw)  # re-pushed after the reconnect
        await eventually(lambda: c.report.duplicates == 2)
        c.request_stop()
        return await task

    report = run(go())
    assert report.inserted == 1 and report.duplicates == 2 and report.conflicts == 0 and stored(engine) == 1


def test_malformed_frames_and_bad_details_do_not_drop_the_connection(engine):
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect)
        task = await started(c, connect)
        ws = connect.sockets[0]
        for raw in ("{not json", b"\x01", json.dumps({"weird": 1}), json.dumps({"event": "login"}),
                    frame(("BTC-USDT-SWAP", det(sz="NaN"), det(sz="1.25"), det(px="0")))):
            ws.push(raw)
        await eventually(lambda: c.report.inserted == 1)
        c.request_stop()
        return await task

    report = run(go())
    assert report.malformed_frames == 3 and report.reconnects == 0 and report.connect_attempts == 1
    assert report.events_rejected == {"non-finite sz": 1, "non-positive bkPx": 1} and report.inserted == 1


def test_disconnect_reconnect_with_backoff_and_resubscription(engine):
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)
        await asyncio.sleep(0)

    async def go():
        connect = ScriptedConnect([None, OSError("refused"), None])
        c = make(engine, connect, sleep=fake_sleep)
        task = await started(c, connect)
        connect.sockets[0].drop()
        await eventually(lambda: c.report.subscriptions_acked == 2)
        connect.sockets[1].push(frame(("ETH-USDT-SWAP", det())))
        await eventually(lambda: c.report.inserted == 1)
        c.request_stop()
        return await task, connect

    report, connect = run(go())
    assert len(connect.calls) == 3 and report.reconnects == 1 and len(sleeps) >= 2
    assert all(ws.subscribed_args() == [ARG] for ws in connect.sockets)  # full re-subscription
    first, second = coverage_rows(engine)
    assert first.end_reason.startswith("connection_closed") and second.end_reason == "stop_requested"
    assert second.started_at >= first.ended_at  # the outage is a gap, never covered


def test_ping_pong_keeps_coverage_alive_and_silence_reconnects(engine):
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect)
        task = await started(c, connect)
        await eventually(lambda: c.report.pongs >= 1, timeout=4)  # idle 1 s -> 'ping' -> OKX 'pong'
        c.request_stop()
        return await task, connect

    report, connect = run(go())
    assert "ping" in connect.sockets[0].sent and report.pongs >= 1 and report.reconnects == 0
    [iv] = coverage_rows(engine)
    assert iv.last_seen_at > iv.started_at  # a pong proves the connection is alive

    def no_pong(ws, message):
        if message != "ping":
            auto_ack(ws, message)

    async def silent():
        connect = ScriptedConnect(on_send=no_pong)
        c = make(engine, connect)
        task = asyncio.ensure_future(c.run())
        await eventually(lambda: len(connect.sockets) >= 2, timeout=6)  # heartbeat timeout -> reconnect
        c.request_stop()
        return await task

    report = run(silent())
    assert report.reconnects >= 1 and report.last_connection_error in ("heartbeat_timeout", None)


def test_circuit_breaker_on_failed_connects(engine):
    connect = ScriptedConnect([OSError("down")] * 20)
    report = run(make(engine, connect, max_connect_failures=3).run(duration_seconds=10))
    assert report.stop_reason.startswith("circuit_open(3") and len(connect.calls) == 3
    assert coverage_rows(engine) == [] and report.subscriptions_acked == 0


def test_subscription_rejected_and_notice(engine):
    def reject(ws, message):
        if message != "ping":
            ws.push(json.dumps({"event": "error", "code": "60012", "msg": "Illegal request", "connId": "x"}))

    report = run(make(engine, ScriptedConnect(on_send=reject)).run(duration_seconds=5))
    assert report.stop_reason == "subscription_rejected" and "60012" in report.error

    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect)
        task = await started(c, connect)
        connect.sockets[0].push(json.dumps({"event": "notice", "code": "64008", "msg": "service upgrade"}))
        await eventually(lambda: c.report.subscriptions_acked == 2)  # reconnected on the notice
        c.request_stop()
        return await task

    assert run(go()).reconnects == 1


def test_cancel_token_and_duration(engine):
    token = CancelToken()

    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect)
        task = asyncio.ensure_future(c.run(token=token))
        await eventually(lambda: c.report is not None and c.report.subscriptions_acked == 1)
        token.cancel("job_timeout")
        return await asyncio.wait_for(task, 3)

    assert run(go()).stop_reason == "cancelled(job_timeout)"
    report = run(make(engine, ScriptedConnect()).run(duration_seconds=0.3))
    assert report.stop_reason == "duration_elapsed"
    with pytest.raises(ValueError):
        run(make(engine, ScriptedConnect()).run(duration_seconds=0))


def test_bounded_buffer_overflow_is_counted_and_closes_coverage(engine):
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect, flush_seconds=30, batch_max=2, buffer_max=3)
        task = await started(c, connect)
        t = datetime.now(UTC)
        connect.sockets[0].push(frame(("BTC-USDT-SWAP", *[det(t + timedelta(milliseconds=i)) for i in range(5)])))
        await eventually(lambda: c.report.events_received == 5)
        await eventually(lambda: any(r.end_reason == "buffer_overflow" for r in coverage_rows(engine)))
        c.request_stop()
        return await task

    report = run(go())
    assert report.events_buffered == 3 and report.dropped_buffer_full == 2 and report.inserted == 3
    assert [r.end_reason for r in coverage_rows(engine)] == ["buffer_overflow"]  # data loss is visible


def test_batch_limit_per_save(engine, monkeypatch):
    sizes = []

    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect, flush_seconds=30, batch_max=2, buffer_max=10)
        real_save = c._repo.save
        monkeypatch.setattr(c._repo, "save", lambda records: (sizes.append(len(records)), real_save(records))[1])
        task = await started(c, connect)
        t = datetime.now(UTC)
        connect.sockets[0].push(frame(("BTC-USDT-SWAP", *[det(t + timedelta(milliseconds=i)) for i in range(5)])))
        await eventually(lambda: c.report.events_buffered == 5)
        c.request_stop()
        return await task

    report = run(go())
    assert sizes == [2, 2, 1] and report.inserted == 5


def test_database_errors_stop_the_run_and_are_reported(engine, monkeypatch):
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect)
        monkeypatch.setattr(c._repo, "save", lambda records: (_ for _ in ()).throw(OperationalError("x", {}, Exception("db"))))
        task = await started(c, connect)
        connect.sockets[0].push(frame(("BTC-USDT-SWAP", det())))
        return await asyncio.wait_for(task, 5)

    report = run(go())
    assert report.stop_reason == "database_error(OperationalError)" and report.database_errors >= 3
    assert report.unsaved == 1 and stored(engine) == 0  # nothing half-written; the loss is reported


def test_symbol_filter_unknown_symbols_instruments_failure_and_lock(engine):
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect, symbols=["eth-usdt-swap"])
        task = await started(c, connect)
        connect.sockets[0].push(frame(("BTC-USDT-SWAP", det()), ("ETH-USDT-SWAP", det())))
        await eventually(lambda: c.report.inserted == 1)
        c.request_stop()
        return await task

    report = run(go())
    assert report.skipped_instruments == {"not_selected": 1} and q(engine, "ETH-USDT-SWAP") and not q(engine, "BTC-USDT-SWAP")
    connect = ScriptedConnect()
    bad = run(make(engine, connect, symbols=["AAPL-USDT-SWAP"]).run(duration_seconds=1))
    assert "not active USDT-margined" in bad.error and connect.calls == []
    down = run(make(engine, connect, adapter=Adapter([], fail=True)).run(duration_seconds=1))
    assert down.error == "instrument list unavailable (RuntimeError)" and connect.calls == []

    class Held:
        def try_acquire(self):
            return False

        def release(self):
            raise AssertionError("not held")

    held = run(make(engine, connect, lock=Held()).run(duration_seconds=1))
    assert "single-instance lock" in held.error and connect.calls == []


def test_record_builder_unknown_contract_size_and_oversized_values():
    t = datetime(2026, 11, 28, 12, tzinfo=UTC)
    ev = LiquidationEvent("okx", "SWAP", "X-USDT-SWAP", "sell", "long", "long", Decimal(3), Decimal("1.5"), None, None, t,
                          "okx_ws_liquidation_orders")
    rec = liquidation_record(ev, t + timedelta(seconds=1), contract("X-USDT-SWAP", ct_val=None))
    row = rec.to_row()
    assert row["size_coin"] is None and row["contract_value"] is None and row["size_contracts"] == Decimal(3)
    assert row["available_at"] == t + timedelta(seconds=1) and row["event_time"] == t
    big = LiquidationEvent("okx", "SWAP", "X-USDT-SWAP", "sell", "long", "long", Decimal("1E+30"), Decimal(1), None, None,
                           t, "okx_ws_liquidation_orders")
    with pytest.raises(ValueError, match="does not fit"):
        liquidation_record(big, t, contract("X-USDT-SWAP"))
    assert isinstance(FakeWs(), FakeWs)


def test_repository_redelivery_is_a_duplicate_only_for_liquidations(engine):
    """Stage 7.0 repository, dataset-specific: a liquidation re-delivered later (later available_at) is a
    duplicate and the FIRST delivery stays stored; any other differing field is still a conflict."""
    repo = DerivativesRepository(engine)
    t = datetime(2026, 11, 28, 12, tzinfo=UTC)
    ev = LiquidationEvent("okx", "SWAP", "BTC-USDT-SWAP", "sell", "long", "long", Decimal(2), Decimal(100), Decimal(0),
                          None, t, "okx_ws_liquidation_orders")
    first = liquidation_record(ev, t + timedelta(seconds=1), contract("BTC-USDT-SWAP"))
    again = liquidation_record(ev, t + timedelta(hours=2), contract("BTC-USDT-SWAP"))
    assert repo.save([first]).inserted == 1
    r = repo.save([again])
    assert r.skipped_duplicates == 1 and r.conflicts == 0
    [row] = q(engine, "BTC-USDT-SWAP")
    assert row.available_at == t + timedelta(seconds=1)  # the earliest delivery is kept
    other = LiquidationEvent("okx", "SWAP", "BTC-USDT-SWAP", "sell", "long", "long", Decimal(2), Decimal(100),
                             Decimal(5), None, t, "okx_ws_liquidation_orders")
    assert repo.save([liquidation_record(other, t + timedelta(seconds=3), contract("BTC-USDT-SWAP"))]).conflicts == 1
    from app.derivatives.schemas import DATASETS

    assert {n: d.ignored_for_conflict for n, d in DATASETS.items()} == {
        "funding": frozenset(), "open_interest": frozenset(), "long_short": frozenset(),
        "liquidations": frozenset({"available_at"})}


# ------------------------------------------------------------------ M-1: poison events, flusher, shutdown


def _poison(t):
    return det(t, sz="0.000000000000000001")  # 18 decimals: valid as sz, but size_coin (x ctVal 0.01) cannot fit


def test_m1_poison_event_is_rejected_alone_and_the_flusher_survives(engine):
    """size_coin = sz x ctVal is validated BEFORE buffering: the bad event is rejected on its own, the valid
    one in the same frame is stored, and later events keep being stored (the flusher is alive)."""
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect, flush_seconds=0.05)
        task = await started(c, connect)
        t = datetime.now(UTC) - timedelta(seconds=3)
        connect.sockets[0].push(frame(("BTC-USDT-SWAP", _poison(t), det(t, sz="3"))))
        await eventually(lambda: c.report.inserted == 1)
        connect.sockets[0].push(frame(("BTC-USDT-SWAP", det(t + timedelta(milliseconds=5), sz="4"))))
        await eventually(lambda: c.report.inserted == 2)  # stored while running: not only at shutdown
        c.request_stop()
        return await task

    report = run(go())
    assert stored(engine) == 2 and report.unsaved == 0 and report.events_unsavable == 0 and report.error is None
    assert report.events_received == 3 and report.events_buffered == 2
    assert [k for k in report.events_rejected if k.startswith("invalid: size_coin")]
    with pytest.raises(ValueError, match="size_coin"):
        liquidation_record(LiquidationEvent("okx", "SWAP", "BTC-USDT-SWAP", "sell", "long", "long",
                                            Decimal("0.000000000000000001"), Decimal(1), None, None,
                                            datetime(2026, 11, 28, tzinfo=UTC), "s"),
                           datetime(2026, 11, 28, tzinfo=UTC), contract("BTC-USDT-SWAP"))


def test_m1_unsavable_record_is_isolated_valid_ones_are_stored(engine, monkeypatch):
    """Defence in depth: if the repository still rejects a batch for a data reason (a non-database
    exception), the records are saved one by one: valid ones stored, the bad one counted as unsavable."""
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect, flush_seconds=30)
        real = c._repo.save

        def picky(records):
            if any(r.size.value == 7 for r in records):
                raise ValueError("liquidations.size_coin: does not fit")  # what the repository does
            return real(records)

        monkeypatch.setattr(c._repo, "save", picky)
        task = await started(c, connect)
        t = datetime.now(UTC) - timedelta(seconds=3)
        connect.sockets[0].push(frame(("BTC-USDT-SWAP", det(t, sz="1"), det(t, sz="7"), det(t, sz="2"))))
        await eventually(lambda: c.report.events_buffered == 3)
        await c._flush_once()  # the periodic flush, called directly
        assert [r.size_contracts for r in q(engine, "BTC-USDT-SWAP")] == [Decimal(1), Decimal(2)]
        assert c.report.events_unsavable == 1 and c._buffer == []
        c.request_stop()
        return await task

    report = run(go())
    assert report.inserted == 2 and report.events_unsavable == 1 and report.unsaved == 0
    assert report.events_rejected == {"unsavable: ValueError": 1} and report.error is None


def test_m1_flusher_crash_is_detected_and_stops_the_run_with_a_reason(engine, monkeypatch):
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect, flush_seconds=0.05)

        async def boom():
            raise RuntimeError("flusher bug")

        monkeypatch.setattr(c, "_flush_once", boom)
        task = asyncio.ensure_future(c.run())
        return await asyncio.wait_for(task, 5)  # the run ends by itself: no silent zombie

    report = run(go())
    assert report.stop_reason == "flusher_failed(RuntimeError)" and "flusher crashed" in report.error


def test_m1_non_database_error_on_coverage_write_is_counted_not_fatal(engine, monkeypatch):
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect, flush_seconds=0.05, s=settings(derivatives_max_consecutive_failures=3))
        monkeypatch.setattr(c._repo, "save_coverage", lambda iv: (_ for _ in ()).throw(RuntimeError("x")))
        task = await started(c, connect)
        connect.sockets[0].push(frame(("BTC-USDT-SWAP", det(datetime.now(UTC) - timedelta(seconds=3)))))
        return await asyncio.wait_for(task, 5)

    report = run(go())
    assert report.stop_reason == "database_error(RuntimeError)" and report.database_errors >= 3
    assert stored(engine) == 1  # events were still written; the loss of coverage rows is reported


def test_m1_shutdown_with_unsavable_events_terminates_and_accounts_for_them(engine, monkeypatch):
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect, flush_seconds=30, batch_max=2, buffer_max=10)
        calls = []

        def always_bad(records):
            calls.append(len(records))
            raise ValueError("does not fit")

        monkeypatch.setattr(c._repo, "save", always_bad)
        task = await started(c, connect)
        t = datetime.now(UTC) - timedelta(seconds=3)
        connect.sockets[0].push(frame(("BTC-USDT-SWAP", *[det(t + timedelta(milliseconds=i)) for i in range(5)])))
        await eventually(lambda: c.report.events_buffered == 5)
        c.request_stop()
        return await asyncio.wait_for(task, 5), calls

    report, calls = run(go())
    assert report.events_unsavable == 5 and report.unsaved == 0 and stored(engine) == 0
    assert len(calls) <= 3 * 3 + 5 and report.events_rejected == {"unsavable: ValueError": 5}  # bounded, no endless retries


def test_m1_shutdown_drain_failure_is_reported_not_raised(engine, monkeypatch):
    async def go():
        connect = ScriptedConnect()
        c = make(engine, connect, flush_seconds=30)
        task = await started(c, connect)
        connect.sockets[0].push(frame(("BTC-USDT-SWAP", det(datetime.now(UTC) - timedelta(seconds=3)))))
        await eventually(lambda: c.report.events_buffered == 1)

        async def boom():
            raise RuntimeError("late failure")

        monkeypatch.setattr(c, "_flush_once", boom)
        c.request_stop()
        return await asyncio.wait_for(task, 5)

    report = run(go())
    assert report.unsaved == 1 and "final flush failed (RuntimeError)" in report.error  # the loss is visible
