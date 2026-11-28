"""Stage 7.1: funding collector. SYNTHETIC exchange (FakeOkx) unless stated; no network."""

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config.settings import Settings
from app.database import models as dbm
from app.derivatives.funding import CollectorDisabled, FundingCollector
from app.derivatives.repository import DerivativesRepository
from app.market_data.cancellation import current_token
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.models import (
    ContractInfo,
    FundingRateSettlement,
    FundingRateSnapshot,
    FundingRateSnapshotBatch,
    Ticker,
)
from tests.test_okx_adapter import make_okx, real

NOW = datetime(2026, 11, 28, 10, 10, tzinfo=UTC)
H = timedelta(hours=1)
GRACE = timedelta(minutes=5)
SETTLED, ESTIMATE = {"kind": "settled"}, {"kind": "estimate"}


def contract(sym, **kw):
    base = sym.split("-")[0]
    return ContractInfo(sym, base, kw.pop("quote", "USDT"), "PERPETUAL", "TRADING", asset_class=kw.pop("asset_class", "crypto"))


def snap(sym, rate, *, ft=datetime(2026, 11, 28, 16, tzinfo=UTC), hours=8, ts=NOW - timedelta(seconds=30)):
    return FundingRateSnapshot("okx", sym, "SWAP", Decimal(rate), ft, ft + timedelta(hours=hours),
                               ft - timedelta(hours=hours) if hours else None, None, None, "current_period",
                               "withRate", ts, "okx_rest_funding_rate")


def settlement(sym, t, rate="0.0001", realized="0.0001"):
    return FundingRateSettlement("okx", sym, t, Decimal(rate), Decimal(realized) if realized else None,
                                 "current_period", "withRate", "okx_rest_funding_history")


class FakeOkx:
    """SYNTHETIC OKX: instruments, tickers, funding view, paged history (newest first, `after` exclusive)."""

    name = "okx"

    def __init__(self, contracts, snapshots=(), history=None, *, tickers=None, page_size=400, history_errors=None,
                 rejected=None, delay=0.0):
        self.contracts, self.snapshots, self.history = list(contracts), list(snapshots), history or {}
        self.tickers, self.page_size, self.rejected = tickers or {}, page_size, rejected or {}
        self.history_errors = history_errors or {}
        self.delay = delay
        self.calls: list[tuple] = []

    def list_contracts(self):
        self.calls.append(("instruments",))
        return self.contracts

    def fetch_tickers(self):
        self.calls.append(("tickers",))
        if isinstance(self.tickers, Exception):
            raise self.tickers
        return {s: Ticker("okx", s, Decimal(px), Decimal(vol), NOW, "synthetic") for s, (px, vol) in self.tickers.items()}

    def fetch_funding_rates_all(self):
        self.calls.append(("funding_any",))
        return FundingRateSnapshotBatch(list(self.snapshots), dict(self.rejected))

    def fetch_funding_rate_history(self, symbol, *, after=None, limit=400):
        self.calls.append(("history", symbol, after))
        if self.delay:
            current_token().sleep(self.delay)  # cooperative, like the real adapter's retry sleeps
        err = self.history_errors.get(symbol)
        if err:
            raise err
        rows = sorted((r for r in self.history.get(symbol, []) if after is None or r.funding_time < after),
                      key=lambda r: r.funding_time, reverse=True)
        return rows[: min(limit, self.page_size)]


def settings(**kw):
    base = dict(derivatives_enabled=True, derivatives_interval_finality_grace_seconds=300,
                derivatives_snapshot_min_interval_seconds=300)
    base.update(kw)
    return Settings(_env_file=None, **base)


def collector(engine, adapter, *, now=NOW, **kw):
    return FundingCollector(settings(**kw), DerivativesRepository(engine), adapter, clock=lambda: now)


def stored(engine):
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(dbm.DerivativeFundingRate))


def q(engine, sym, kind, as_of=NOW + 10 * H, **kw):
    return DerivativesRepository(engine).query("funding", exchange="okx", symbol=sym, as_of=as_of,
                                               filters={"kind": kind}, **kw)


def series(sym, n, *, end=datetime(2026, 11, 28, 8, tzinfo=UTC), hours=8):
    return [settlement(sym, end - timedelta(hours=hours * i), rate=f"0.0000{i + 1}", realized=f"0.0000{i + 1}")
            for i in range(n)]


# ------------------------------------------------------------------ current funding


def test_disabled_by_default_and_no_requests_made(engine):
    ad = FakeOkx([contract("BTC-USDT-SWAP")])
    c = FundingCollector(Settings(_env_file=None), DerivativesRepository(engine), ad)
    with pytest.raises(CollectorDisabled):
        c.collect_current()
    with pytest.raises(CollectorDisabled):
        c.backfill(["BTC-USDT-SWAP"], NOW - H, NOW)
    assert ad.calls == []


def test_current_funding_is_stored_as_estimates_with_real_intervals(engine):
    ad = FakeOkx([contract(s) for s in ("BTC-USDT-SWAP", "CHIP-USDT-SWAP", "H100-USDT-SWAP", "NOD-USDT-SWAP")]
                 + [contract("BTC-USD-SWAP", quote="USD"), contract("AAPL-USDT-SWAP", asset_class="equity")],
                 [snap("BTC-USDT-SWAP", "0.0000481744138886"), snap("CHIP-USDT-SWAP", "-0.0001932061668401", hours=4),
                  snap("H100-USDT-SWAP", "-0.0072656820562155", hours=1), snap("BTC-USD-SWAP", "0.00001"),
                  snap("AAPL-USDT-SWAP", "0.0001")],
                 tickers={"BTC-USDT-SWAP": ("59000", "10"), "CHIP-USDT-SWAP": ("1", "5"), "H100-USDT-SWAP": ("2", "1")})
    report = collector(engine, ad).collect_current()
    assert report.error is None and report.stopped is None and report.requests == 3
    assert report.instruments_selected == 4 and report.stored == 3 and report.missing == ["NOD-USDT-SWAP"]
    assert stored(engine) == 3  # inverse and equity swaps are not USDT crypto perpetuals; NOD has no value (no zero)
    intervals = {s: q(engine, s, "estimate")[0].interval_seconds for s in ("BTC-USDT-SWAP", "CHIP-USDT-SWAP", "H100-USDT-SWAP")}
    assert intervals == {"BTC-USDT-SWAP": 8 * 3600, "CHIP-USDT-SWAP": 4 * 3600, "H100-USDT-SWAP": 3600}
    [btc] = q(engine, "BTC-USDT-SWAP", "estimate")
    assert btc.rate == Decimal("0.0000481744138886") and btc.funding_time == datetime(2026, 11, 28, 16, tzinfo=UTC)
    assert btc.event_time == btc.available_at == NOW - timedelta(seconds=30) and btc.received_at == NOW
    assert btc.is_final and btc.realized_rate is None and q(engine, "BTC-USDT-SWAP", "settled") == []


def test_unknown_previous_settlement_gives_no_interval_not_8h(engine):
    ad = FakeOkx([contract("NEW-USDT-SWAP")], [snap("NEW-USDT-SWAP", "0.0001", hours=0)])
    collector(engine, ad).collect_current(["NEW-USDT-SWAP"])
    assert q(engine, "NEW-USDT-SWAP", "estimate")[0].interval_seconds is None


def test_explicit_symbols_rejected_rows_and_ineligible_requests(engine):
    ad = FakeOkx([contract("BTC-USDT-SWAP"), contract("ETH-USDT-SWAP")], [snap("BTC-USDT-SWAP", "0.0001")],
                 rejected={"ETH-USDT-SWAP": "missing 'fundingRate'", "<row 7>": "funding row is not an object"})
    r = collector(engine, ad).collect_current(["btc-usdt-swap", "ETH-USDT-SWAP", "XYZ-USDT-SWAP"])
    assert r.not_eligible == ["XYZ-USDT-SWAP"] and r.missing == [] and r.stored == 1
    assert r.rejected == {"ETH-USDT-SWAP": "missing 'fundingRate'", "<row 7>": "funding row is not an object"}
    assert ("tickers",) not in ad.calls and r.requests == 2


def test_value_that_does_not_fit_is_rejected_alone(engine):
    ad = FakeOkx([contract("A-USDT-SWAP"), contract("B-USDT-SWAP")],
                 [snap("A-USDT-SWAP", "1E+9999999999"), snap("B-USDT-SWAP", "0.0001")])
    r = collector(engine, ad).collect_current(["A-USDT-SWAP", "B-USDT-SWAP"])
    assert "does not fit" in r.rejected["A-USDT-SWAP"] and r.stored == 1


def test_liquidity_order_limit_and_ticker_fallback(engine):
    syms = [f"S{i}-USDT-SWAP" for i in range(5)]
    snaps = [snap(s, "0.0001") for s in syms]
    ad = FakeOkx([contract(s) for s in syms], snaps, tickers={"S3-USDT-SWAP": ("1", "100"), "S1-USDT-SWAP": ("1", "50")})
    r = collector(engine, ad, derivatives_max_symbols=2, derivatives_long_short_max_symbols=2).collect_current()
    assert r.liquidity_order and {x.symbol for x in DerivativesRepository(engine).query(
        "funding", exchange="okx", symbol="S3-USDT-SWAP", as_of=NOW, filters=ESTIMATE)} == {"S3-USDT-SWAP"}
    assert r.instruments_selected == 2 and stored(engine) == 2
    ad2 = FakeOkx([contract(s) for s in syms], snaps, tickers=ExchangeError(FailureCategory.SERVER_ERROR))
    r2 = collector(engine, ad2, now=NOW + H, derivatives_max_symbols=2, derivatives_long_short_max_symbols=2).collect_current()
    assert not r2.liquidity_order and r2.instruments_selected == 2


def test_repeated_collection_is_idempotent_and_respects_the_snapshot_interval(engine):
    ad = FakeOkx([contract("BTC-USDT-SWAP")], [snap("BTC-USDT-SWAP", "0.0001")])
    c = collector(engine, ad)
    assert c.collect_current(["BTC-USDT-SWAP"]).stored == 1
    again = c.collect_current(["BTC-USDT-SWAP"])  # same exchange ts
    assert again.stored == 0 and again.skipped_recent == 1 and stored(engine) == 1
    ad.snapshots = [snap("BTC-USDT-SWAP", "0.0002", ts=NOW + timedelta(minutes=2))]
    assert collector(engine, ad, now=NOW + timedelta(minutes=3)).collect_current(["BTC-USDT-SWAP"]).skipped_recent == 1
    ad.snapshots = [snap("BTC-USDT-SWAP", "0.0003", ts=NOW + timedelta(minutes=6))]
    assert collector(engine, ad, now=NOW + timedelta(minutes=7)).collect_current(["BTC-USDT-SWAP"]).stored == 1
    assert stored(engine) == 2


def test_estimate_is_not_visible_before_its_exchange_time(engine):
    ts = NOW - timedelta(seconds=30)
    ad = FakeOkx([contract("BTC-USDT-SWAP")], [snap("BTC-USDT-SWAP", "0.0001", ts=ts)])
    collector(engine, ad).collect_current(["BTC-USDT-SWAP"])
    assert q(engine, "BTC-USDT-SWAP", "estimate", as_of=ts - timedelta(microseconds=1)) == []
    assert len(q(engine, "BTC-USDT-SWAP", "estimate", as_of=ts)) == 1


def test_exchange_error_and_budget(engine):
    class Down(FakeOkx):
        def fetch_funding_rates_all(self):
            raise ExchangeError(FailureCategory.TIMEOUT)

    r = collector(engine, Down([contract("BTC-USDT-SWAP")])).collect_current(["BTC-USDT-SWAP"])
    assert r.error == "exchange error: timeout" and stored(engine) == 0
    r2 = collector(engine, FakeOkx([contract("BTC-USDT-SWAP")]), derivatives_request_budget_per_cycle=1).collect_current()
    assert r2.stopped == "request_budget_exhausted(1)" and stored(engine) == 0


def test_database_error_writes_nothing(engine, monkeypatch):
    from sqlalchemy.exc import OperationalError

    ad = FakeOkx([contract("A-USDT-SWAP"), contract("B-USDT-SWAP")], [snap("A-USDT-SWAP", "1"), snap("B-USDT-SWAP", "2")])
    c = collector(engine, ad)
    monkeypatch.setattr(c._repo, "save", lambda records: (_ for _ in ()).throw(OperationalError("x", {}, Exception("db down"))))
    r = c.collect_current(["A-USDT-SWAP", "B-USDT-SWAP"])
    assert r.error == "database error: OperationalError" and stored(engine) == 0


def test_real_adapter_end_to_end_on_recorded_responses(engine):
    """REAL recorded OKX responses (instruments, funding ANY) through the real adapter."""
    bodies = {"/api/v5/public/instruments": real("instruments_subset"), "/api/v5/public/funding-rate": real("funding_rate_any_subset")}

    def handler(request):
        return httpx.Response(200, json=bodies[request.url.path])

    r = collector(engine, make_okx(handler), now=datetime(2026, 11, 28, 10, 11, tzinfo=UTC)).collect_current(
        ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "BTC-USD-SWAP"])
    assert r.not_eligible == ["BTC-USD-SWAP"] and r.stored == 2
    [eth] = q(engine, "ETH-USDT-SWAP", "estimate")
    assert eth.rate == Decimal("-0.0000306655014472") and eth.interval_seconds == 8 * 3600


# ------------------------------------------------------------------ history


def test_backfill_pages_until_before_the_range_and_computes_intervals(engine):
    hist = series("BTC-USDT-SWAP", 30)  # 30 x 8 h, newest 2026-11-28 08:00
    ad = FakeOkx([], history={"BTC-USDT-SWAP": hist}, page_size=7)
    start, end = datetime(2026, 11, 24, 0, tzinfo=UTC), datetime(2026, 11, 28, 8, tzinfo=UTC)
    [r] = collector(engine, ad).backfill(["BTC-USDT-SWAP"], start, end)
    assert r.error is None and r.stopped is None and r.pages == 3 and r.in_range == 14  # 24 Nov 00:00 .. 28 Nov 08:00
    assert r.interval_unknown == 0 and r.save.inserted == 14 and not r.reached_history_start
    cursors = [c[2] for c in ad.calls]
    assert cursors[0] == end + timedelta(milliseconds=1) and all(a > b for a, b in zip(cursors[1:], cursors[2:]))
    rows = q(engine, "BTC-USDT-SWAP", "settled")
    assert rows[0].funding_time == start and rows[-1].funding_time == end  # both boundaries inclusive
    assert {x.interval_seconds for x in rows} == {8 * 3600} and all(x.is_final for x in rows)
    assert rows[-1].available_at == end + GRACE  # usable only after the finality grace


def test_backfill_is_idempotent_and_overlapping_ranges_do_not_duplicate(engine):
    ad = FakeOkx([], history={"BTC-USDT-SWAP": series("BTC-USDT-SWAP", 20)}, page_size=5)
    c = collector(engine, ad)
    end = datetime(2026, 11, 28, 8, tzinfo=UTC)
    [first] = c.backfill(["BTC-USDT-SWAP"], end - timedelta(days=3), end)
    [second] = c.backfill(["BTC-USDT-SWAP"], end - timedelta(days=4), end)
    assert first.save.inserted == 10 and second.save.inserted == 3 and second.save.skipped_duplicates == 10
    assert stored(engine) == 13 and second.save.conflicts == 0


def test_mixed_intervals_and_history_start(engine):
    t = datetime(2026, 11, 28, 8, tzinfo=UTC)
    hist = [settlement("X-USDT-SWAP", t), settlement("X-USDT-SWAP", t - 4 * H), settlement("X-USDT-SWAP", t - 12 * H)]
    [r] = collector(engine, FakeOkx([], history={"X-USDT-SWAP": hist})).backfill(["X-USDT-SWAP"], t - 2 * 24 * H, t)
    assert r.reached_history_start and r.interval_unknown == 1  # the oldest settlement has no known predecessor
    assert [x.interval_seconds for x in q(engine, "X-USDT-SWAP", "settled")] == [None, 8 * 3600, 4 * 3600]


def test_settlements_inside_the_finality_grace_are_skipped(engine):
    t = datetime(2026, 11, 28, 8, tzinfo=UTC)
    hist = [settlement("Y-USDT-SWAP", t), settlement("Y-USDT-SWAP", t - 8 * H), settlement("Y-USDT-SWAP", t - 16 * H)]
    for now, skipped in ((t + GRACE - timedelta(microseconds=1), 1), (t + GRACE, 0)):
        [r] = collector(engine, FakeOkx([], history={"Y-USDT-SWAP": hist}), now=now).backfill(
            ["Y-USDT-SWAP"], t - 9 * H, t)
        assert r.skipped_too_recent == skipped
    rows = q(engine, "Y-USDT-SWAP", "settled", as_of=t + GRACE - timedelta(microseconds=1))
    assert t not in [x.funding_time for x in rows]  # no lookahead: not available before funding_time + grace


def test_history_limit_is_enforced(engine):
    ad = FakeOkx([], history={"BTC-USDT-SWAP": series("BTC-USDT-SWAP", 30)})
    [r] = collector(engine, ad, derivatives_history_max_days=2).backfill(["BTC-USDT-SWAP"], NOW - timedelta(days=60), NOW)
    assert r.start == NOW - timedelta(days=2)  # never more than AFA_DERIVATIVES_HISTORY_MAX_DAYS
    with pytest.raises(ValueError):
        collector(engine, ad).backfill(["BTC-USDT-SWAP"], NOW, NOW - H)
    with pytest.raises(ValueError):
        collector(engine, ad).backfill(["BTC-USDT-SWAP"], datetime(2026, 11, 1), NOW)  # naive


def test_shared_budget_breaker_and_fatal_errors(engine):
    syms = [f"Z{i}-USDT-SWAP" for i in range(4)]
    timeout = ExchangeError(FailureCategory.TIMEOUT)
    ad = FakeOkx([], history={}, history_errors={s: timeout for s in syms})
    reports = collector(engine, ad, derivatives_max_consecutive_failures=2).backfill(syms, NOW - 24 * H, NOW)
    assert [r.error for r in reports[:2]] == ["exchange error: timeout"] * 2
    assert reports[2].stopped.startswith("circuit_open(2") and reports[3].stopped and len(ad.calls) == 2
    fatal = FakeOkx([], history_errors={syms[0]: ExchangeError(FailureCategory.REGIONAL_RESTRICTION)})
    reports = collector(engine, fatal).backfill(syms, NOW - 24 * H, NOW)
    assert reports[1].stopped == "fatal_exchange_error(regional_restriction)" and len(fatal.calls) == 1
    budget = FakeOkx([], history={s: series(s, 30) for s in syms}, page_size=5)
    reports = collector(engine, budget, derivatives_backfill_max_requests=3).backfill(syms, NOW - 10 * 24 * H, NOW)
    assert sum(r.requests for r in reports) == 3 and reports[0].stopped == "request_budget_exhausted(3)"


def test_backfill_job_timeout_cancels_cooperatively(engine):
    ad = FakeOkx([], history={"BTC-USDT-SWAP": series("BTC-USDT-SWAP", 30)}, page_size=1, delay=0.2)
    t0 = time.monotonic()
    [r] = collector(engine, ad, derivatives_job_timeout_seconds=1).backfill(["BTC-USDT-SWAP"], NOW - 10 * 24 * H, NOW)
    assert r.stopped == "job_timeout" and time.monotonic() - t0 < 3 and stored(engine) == 0


def test_malformed_history_cursor_cannot_loop_forever(engine):
    class Stuck(FakeOkx):
        def fetch_funding_rate_history(self, symbol, *, after=None, limit=400):
            self.calls.append(("history",))
            return [settlement(symbol, NOW + H)]  # newer than the cursor: misbehaving exchange

    [r] = collector(engine, Stuck([])).backfill(["BTC-USDT-SWAP"], NOW - 24 * H, NOW)
    assert r.error == "exchange error: malformed_response" and r.pages == 1


def test_settled_values_are_never_overwritten(engine):
    t = datetime(2026, 11, 28, 8, tzinfo=UTC)
    good = [settlement("W-USDT-SWAP", t, "0.0001", "0.0001"), settlement("W-USDT-SWAP", t - 8 * H)]
    collector(engine, FakeOkx([], history={"W-USDT-SWAP": good})).backfill(["W-USDT-SWAP"], t - H, t)
    changed = [settlement("W-USDT-SWAP", t, "0.0009", "0.0009"), settlement("W-USDT-SWAP", t - 8 * H)]
    [r] = collector(engine, FakeOkx([], history={"W-USDT-SWAP": changed})).backfill(["W-USDT-SWAP"], t - H, t)
    assert r.save.conflicts == 1
    assert q(engine, "W-USDT-SWAP", "settled")[0].rate == Decimal("0.0001")


def test_invalid_settlement_is_skipped_alone(engine):
    t = datetime(2026, 11, 28, 8, tzinfo=UTC)
    hist = [settlement("V-USDT-SWAP", t, "1E+9999999999", None), settlement("V-USDT-SWAP", t - 8 * H),
            settlement("V-USDT-SWAP", t - 16 * H)]
    [r] = collector(engine, FakeOkx([], history={"V-USDT-SWAP": hist})).backfill(["V-USDT-SWAP"], t - 9 * H, t)
    assert list(r.invalid) == [t.isoformat()] and r.save.inserted == 1
