"""Stage 7.2: open-interest collector. SYNTHETIC exchange (FakeOI) unless stated; no network."""

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config.settings import Settings
from app.database import models as dbm
from app.derivatives.collecting import CollectorDisabled
from app.derivatives.open_interest import (
    SOURCE_CURRENT,
    OpenInterestCollector,
    coin_consistency,
    coin_currency,
    history_source,
)
from app.derivatives.repository import DerivativesRepository
from app.market_data.cancellation import current_token
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.models import (
    ContractInfo,
    OpenInterestBucket,
    OpenInterestSnapshot,
    OpenInterestSnapshotBatch,
    Ticker,
)
from app.market_data.okx import OkxSwapAdapter
from tests.test_okx_adapter import make_okx, real

NOW = datetime(2026, 11, 28, 10, 10, tzinfo=UTC)
H = timedelta(hours=1)
SNAP = {"source": SOURCE_CURRENT, "period_seconds": 0}
H1 = {"source": history_source("1H"), "period_seconds": 3600}


def contract(sym, *, ct_val="0.01", ct_ccy=None, kind="linear", quote="USDT", asset_class="crypto"):
    base = sym.split("-")[0]
    return ContractInfo(sym, base, quote, "PERPETUAL", "TRADING", asset_class=asset_class,
                        contract_value=Decimal(ct_val) if ct_val else None, contract_value_ccy=ct_ccy or base,
                        contract_multiplier=Decimal(1), settle_ccy=quote, contract_kind=kind)


def snap(sym, c="1000", k="10", u="590000", *, ts=NOW - timedelta(seconds=30)):
    dec = lambda v: Decimal(v) if v is not None else None  # noqa: E731
    return OpenInterestSnapshot("okx", sym, "SWAP", dec(c), dec(k), dec(u), ts, SOURCE_CURRENT)


def bar(sym, start, c="1000", k="10", u="590000", period="1H", seconds=3600):
    dec = lambda v: Decimal(v) if v is not None else None  # noqa: E731
    return OpenInterestBucket("okx", sym, period, seconds, start, dec(c), dec(k), dec(u), f"okx_rubik_oi_{period}")


def hourly(sym, n, *, newest=datetime(2026, 11, 28, 10, tzinfo=UTC)):
    return [bar(sym, newest - i * H, c=str(1000 + i), k=str(10 + i), u=str(590000 + i)) for i in range(n)]


class FakeOI:
    """SYNTHETIC OKX: instruments, tickers, OI for all SWAPs, paged OI history (newest first, `end` exclusive)."""

    name = "okx"
    OI_HISTORY_PERIODS = OkxSwapAdapter.OI_HISTORY_PERIODS

    def __init__(self, contracts, snapshots=(), history=None, *, tickers=None, page_size=100, history_errors=None,
                 rejected=None, delay=0.0):
        self.contracts, self.snapshots, self.history = list(contracts), list(snapshots), history or {}
        self.tickers, self.page_size, self.rejected = tickers or {}, page_size, rejected or {}
        self.history_errors, self.delay = history_errors or {}, delay
        self.calls: list[tuple] = []

    def list_contracts(self):
        self.calls.append(("instruments",))
        return self.contracts

    def fetch_tickers(self):
        self.calls.append(("tickers",))
        if isinstance(self.tickers, Exception):
            raise self.tickers
        return {s: Ticker("okx", s, Decimal(px), Decimal(vol), NOW, "synthetic") for s, (px, vol) in self.tickers.items()}

    def fetch_open_interest_all(self):
        self.calls.append(("oi_all",))
        return OpenInterestSnapshotBatch(list(self.snapshots), dict(self.rejected))

    def fetch_open_interest_history(self, symbol, period, *, end=None, limit=100):
        self.calls.append(("history", symbol, period, end))
        if self.delay:
            current_token().sleep(self.delay)
        err = self.history_errors.get(symbol)
        if err:
            raise err
        rows = sorted((b for b in self.history.get(symbol, []) if b.period == period and (end is None or b.period_start < end)),
                      key=lambda b: b.period_start, reverse=True)
        return rows[: min(limit, self.page_size)]


def settings(**kw):
    base = dict(derivatives_enabled=True, derivatives_interval_finality_grace_seconds=300,
                derivatives_snapshot_min_interval_seconds=300)
    base.update(kw)
    return Settings(_env_file=None, **base)


def collector(engine, adapter, *, now=NOW, **kw):
    return OpenInterestCollector(settings(**kw), DerivativesRepository(engine), adapter, clock=lambda: now)


def stored(engine):
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(dbm.DerivativeOpenInterest))


def q(engine, sym, filters, as_of=NOW + 10 * H, **kw):
    return DerivativesRepository(engine).query("open_interest", exchange="okx", symbol=sym, as_of=as_of,
                                               filters=filters, **kw)


# ------------------------------------------------------------------ current


def test_disabled_by_default_and_no_requests_made(engine):
    ad = FakeOI([contract("BTC-USDT-SWAP")])
    c = OpenInterestCollector(Settings(_env_file=None), DerivativesRepository(engine), ad)
    with pytest.raises(CollectorDisabled):
        c.collect_current()
    with pytest.raises(CollectorDisabled):
        c.backfill(["BTC-USDT-SWAP"], "1H", NOW - H, NOW)
    assert ad.calls == [] and stored(engine) == 0


def test_nothing_runs_on_import():
    import importlib

    import app.derivatives.open_interest as mod
    import app.derivatives.open_interest_analytics as ana

    importlib.reload(mod)
    importlib.reload(ana)  # no network, no thread, no schedule: only definitions


def test_current_three_units_stored_separately_with_explicit_currencies(engine):
    ad = FakeOI([contract("BTC-USDT-SWAP"), contract("ETH-USDT-SWAP", ct_val="0.1"), contract("NOD-USDT-SWAP"),
                 contract("BTC-USD-SWAP", quote="USD", ct_ccy="USD", ct_val="100", kind="inverse"),
                 contract("AAPL-USDT-SWAP", asset_class="equity", ct_val="1")],
                [snap("BTC-USDT-SWAP", "3220104.83000001492", "32201.0483000001492", "1912355856.4404088606896"),
                 snap("ETH-USDT-SWAP", "100", "10", "30000"), snap("BTC-USD-SWAP"), snap("AAPL-USDT-SWAP")],
                tickers={"BTC-USDT-SWAP": ("59000", "10"), "ETH-USDT-SWAP": ("3000", "5"), "NOD-USDT-SWAP": ("1", "1")})
    r = collector(engine, ad).collect_current()
    assert r.error is None and r.stopped is None and r.requests == 3 and r.instruments_selected == 3
    assert r.stored == 2 and r.missing == ["NOD-USDT-SWAP"] and stored(engine) == 2  # no zero for NOD; no inverse/equity
    [btc] = q(engine, "BTC-USDT-SWAP", SNAP)
    assert btc.oi_contracts == Decimal("3220104.83000001492") and btc.oi_coin == Decimal("32201.0483000001492")
    assert btc.oi_coin_ccy == "BTC" and btc.oi_usd == Decimal("1912355856.4404088606896") and btc.oi_usd_ccy == "USD"
    assert btc.period_seconds == 0 and btc.source == SOURCE_CURRENT and btc.is_final
    assert btc.event_time == btc.available_at == NOW - timedelta(seconds=30) and btc.received_at == NOW
    # the CALCULATED consistency check is in the report only; the stored coin is the exchange's own oiCcy
    chk = r.consistency["BTC-USDT-SWAP"]
    assert chk["calculated_coin"] == Decimal("32201.0483000001492") and chk["deviation_percent"] == 0
    assert chk["label"].startswith("calculated") and q(engine, "BTC-USDT-SWAP", H1) == []


def test_missing_unit_stays_null_and_empty_record_is_rejected(engine):
    ad = FakeOI([contract("A-USDT-SWAP"), contract("B-USDT-SWAP")],
                [snap("A-USDT-SWAP", c=None, k="5", u=None), snap("B-USDT-SWAP", c=None, k=None, u=None)])
    r = collector(engine, ad).collect_current(["A-USDT-SWAP", "B-USDT-SWAP"])
    [a] = q(engine, "A-USDT-SWAP", SNAP)
    assert a.oi_contracts is None and a.oi_usd is None and a.oi_usd_ccy is None and a.oi_coin == Decimal(5)
    assert "at least one value" in r.rejected["B-USDT-SWAP"] and r.stored == 1


def test_coin_is_withheld_when_its_currency_is_unclear(engine):
    odd = contract("ODD-USDT-SWAP", ct_ccy="USD")  # contract value not in the base coin: oiCcy currency unclear
    ad = FakeOI([odd], [snap("ODD-USDT-SWAP", "7", "3", "21")])
    r = collector(engine, ad).collect_current(["ODD-USDT-SWAP"])
    [row] = q(engine, "ODD-USDT-SWAP", SNAP)
    assert r.coin_unit_withheld == ["ODD-USDT-SWAP"] and row.oi_coin is None and row.oi_coin_ccy is None
    assert row.oi_contracts == Decimal(7) and row.oi_usd == Decimal(21) and "ODD-USDT-SWAP" not in r.consistency


def test_coin_currency_and_consistency_helpers():
    assert coin_currency(contract("BTC-USDT-SWAP")) == "BTC"
    assert coin_currency(contract("BTC-USD-SWAP", kind="inverse", ct_ccy="USD")) is None
    assert coin_currency(contract("X-USDT-SWAP", ct_ccy="ETH")) is None
    no_size = contract("BTC-USDT-SWAP", ct_val=None)
    assert coin_consistency(Decimal(10), Decimal("0.1"), no_size) is None  # ctVal unknown: nothing calculated
    assert coin_consistency(None, Decimal(1), contract("BTC-USDT-SWAP")) is None
    chk = coin_consistency(Decimal(100), Decimal("0.9"), contract("BTC-USDT-SWAP"))
    assert chk["calculated_coin"] == Decimal("1.00")  # 100 contracts x 0.01 BTC x 1
    assert chk["deviation_percent"].quantize(Decimal("0.0001")) == Decimal("11.1111")  # (1.00 - 0.9) / 0.9 x 100
    assert coin_consistency(Decimal(100), Decimal(0), contract("BTC-USDT-SWAP"))["deviation_percent"] is None  # zero base


def test_explicit_symbols_rejected_rows_and_ineligible_requests(engine):
    ad = FakeOI([contract("BTC-USDT-SWAP"), contract("ETH-USDT-SWAP")], [snap("BTC-USDT-SWAP")],
                rejected={"ETH-USDT-SWAP": "non-finite oi", "<row 9>": "open interest row is not an object",
                          "SOL-USDT-SWAP": "missing 'ts'"})
    r = collector(engine, ad).collect_current(["btc-usdt-swap", "ETH-USDT-SWAP", "XYZ-USDT-SWAP"])
    assert r.not_eligible == ["XYZ-USDT-SWAP"] and r.missing == [] and r.stored == 1 and r.requests == 2
    assert r.rejected == {"ETH-USDT-SWAP": "non-finite oi", "<row 9>": "open interest row is not an object"}
    assert ("tickers",) not in ad.calls


def test_value_that_does_not_fit_and_negative_value_are_rejected_alone(engine):
    ad = FakeOI([contract("A-USDT-SWAP"), contract("B-USDT-SWAP"), contract("C-USDT-SWAP")],
                [snap("A-USDT-SWAP", c="1E+500"), snap("B-USDT-SWAP"), snap("C-USDT-SWAP", u="-1")])
    r = collector(engine, ad).collect_current(["A-USDT-SWAP", "B-USDT-SWAP", "C-USDT-SWAP"])
    assert "does not fit" in r.rejected["A-USDT-SWAP"] and "negative" in r.rejected["C-USDT-SWAP"] and r.stored == 1


def test_repeated_collection_is_idempotent_and_respects_the_snapshot_interval(engine):
    ad = FakeOI([contract("BTC-USDT-SWAP")], [snap("BTC-USDT-SWAP")])
    assert collector(engine, ad).collect_current(["BTC-USDT-SWAP"]).stored == 1
    again = collector(engine, ad).collect_current(["BTC-USDT-SWAP"])
    assert again.stored == 0 and again.skipped_recent == 1 and stored(engine) == 1
    ad.snapshots = [snap("BTC-USDT-SWAP", "2000", ts=NOW + timedelta(minutes=2))]
    assert collector(engine, ad, now=NOW + timedelta(minutes=3)).collect_current(["BTC-USDT-SWAP"]).skipped_recent == 1
    ad.snapshots = [snap("BTC-USDT-SWAP", "3000", ts=NOW + timedelta(minutes=6))]
    assert collector(engine, ad, now=NOW + timedelta(minutes=7)).collect_current(["BTC-USDT-SWAP"]).stored == 1
    assert [x.oi_contracts for x in q(engine, "BTC-USDT-SWAP", SNAP)] == [Decimal(1000), Decimal(3000)]


def test_snapshot_is_not_visible_before_its_exchange_time(engine):
    ts = NOW - timedelta(seconds=30)
    collector(engine, FakeOI([contract("BTC-USDT-SWAP")], [snap("BTC-USDT-SWAP", ts=ts)])).collect_current(["BTC-USDT-SWAP"])
    assert q(engine, "BTC-USDT-SWAP", SNAP, as_of=ts - timedelta(microseconds=1)) == []
    assert len(q(engine, "BTC-USDT-SWAP", SNAP, as_of=ts)) == 1


def test_exchange_error_budget_and_database_error(engine, monkeypatch):
    class Down(FakeOI):
        def fetch_open_interest_all(self):
            raise ExchangeError(FailureCategory.TIMEOUT)

    r = collector(engine, Down([contract("BTC-USDT-SWAP")])).collect_current(["BTC-USDT-SWAP"])
    assert r.error == "exchange error: timeout" and stored(engine) == 0
    r2 = collector(engine, FakeOI([contract("BTC-USDT-SWAP")]), derivatives_request_budget_per_cycle=1).collect_current()
    assert r2.stopped == "request_budget_exhausted(1)" and stored(engine) == 0
    ad = FakeOI([contract("A-USDT-SWAP"), contract("B-USDT-SWAP")], [snap("A-USDT-SWAP"), snap("B-USDT-SWAP")])
    c = collector(engine, ad)
    monkeypatch.setattr(c._repo, "save", lambda records: (_ for _ in ()).throw(OperationalError("x", {}, Exception("down"))))
    r3 = c.collect_current(["A-USDT-SWAP", "B-USDT-SWAP"])
    assert r3.error == "database error: OperationalError" and stored(engine) == 0


def test_real_adapter_end_to_end_on_recorded_responses(engine):
    """REAL recorded OKX responses (instruments, open interest for all SWAPs) through the real adapter."""
    bodies = {"/api/v5/public/instruments": real("instruments_subset"),
              "/api/v5/public/open-interest": real("open_interest_swap_subset")}
    ad = make_okx(lambda request: httpx.Response(200, json=bodies[request.url.path]))
    r = collector(engine, ad, now=datetime(2026, 11, 28, 10, 11, tzinfo=UTC)).collect_current(
        ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "BTC-USD-SWAP", "AAPL-USDT-SWAP"])
    assert r.not_eligible == ["BTC-USD-SWAP", "AAPL-USDT-SWAP"] and r.stored == 2 and r.rejected == {}
    [btc] = q(engine, "BTC-USDT-SWAP", SNAP)
    assert (btc.oi_contracts, btc.oi_coin, btc.oi_coin_ccy, btc.oi_usd) == (
        Decimal("3220104.83000001492"), Decimal("32201.0483000001492"), "BTC", Decimal("1912355856.4404088606896"))
    # ctVal 0.01 BTC x ctMult 1 (real instrument metadata): calculated coin equals the exchange's oiCcy
    assert r.consistency["BTC-USDT-SWAP"]["deviation_percent"] == 0
    assert r.consistency["ETH-USDT-SWAP"]["currency"] == "ETH"


# ------------------------------------------------------------------ history


def test_backfill_pages_with_exclusive_end_and_marks_the_open_bar_provisional(engine):
    ad = FakeOI([contract("BTC-USDT-SWAP")], history={"BTC-USDT-SWAP": hourly("BTC-USDT-SWAP", 40)}, page_size=10)
    start = datetime(2026, 11, 27, 10, tzinfo=UTC)
    [r] = collector(engine, ad).backfill(["BTC-USDT-SWAP"], "1H", start, NOW)
    assert r.error is None and r.stopped is None and r.pages == 3 and r.fetched == 30 and r.in_range == 25
    assert r.final == 24 and r.provisional == 1 and r.save.inserted == 25 and r.requests == 4  # + instruments
    cursors = [c[3] for c in ad.calls if c[0] == "history"]
    assert cursors[0] == NOW + timedelta(milliseconds=1) and all(a > b for a, b in zip(cursors, cursors[1:]))
    rows = q(engine, "BTC-USDT-SWAP", H1)  # provisional rows hidden by default
    assert len(rows) == 24 and rows[0].period_start == start and rows[-1].period_start == datetime(2026, 11, 28, 9, tzinfo=UTC)
    assert rows[-1].available_at == rows[-1].period_end == datetime(2026, 11, 28, 10, tzinfo=UTC)
    assert {(x.oi_coin_ccy, x.oi_usd_ccy) for x in rows} == {("BTC", "USD")}
    [open_bar] = [x for x in q(engine, "BTC-USDT-SWAP", H1, include_provisional=True) if not x.is_final]
    assert open_bar.period_start == datetime(2026, 11, 28, 10, tzinfo=UTC) and open_bar.available_at == NOW


def test_no_lookahead_for_history_bars(engine):
    ad = FakeOI([contract("BTC-USDT-SWAP")], history={"BTC-USDT-SWAP": hourly("BTC-USDT-SWAP", 5)})
    collector(engine, ad).backfill(["BTC-USDT-SWAP"], "1H", NOW - 5 * H, NOW)
    bar_end = datetime(2026, 11, 28, 9, tzinfo=UTC)  # bar 08:00-09:00
    before = q(engine, "BTC-USDT-SWAP", H1, as_of=bar_end - timedelta(microseconds=1), include_provisional=True)
    assert datetime(2026, 11, 28, 8, tzinfo=UTC) not in [x.period_start for x in before]
    assert datetime(2026, 11, 28, 8, tzinfo=UTC) in [x.period_start for x in q(engine, "BTC-USDT-SWAP", H1, as_of=bar_end)]


def test_backfill_is_idempotent_and_provisional_bar_is_replaced_by_the_final_one(engine):
    ad = FakeOI([contract("BTC-USDT-SWAP")], history={"BTC-USDT-SWAP": hourly("BTC-USDT-SWAP", 10)})
    [first] = collector(engine, ad).backfill(["BTC-USDT-SWAP"], "1H", NOW - 5 * H, NOW)
    [same] = collector(engine, ad).backfill(["BTC-USDT-SWAP"], "1H", NOW - 5 * H, NOW)
    assert first.save.inserted == 5 and same.save.inserted == 0 and same.save.skipped_duplicates == 5
    later = NOW + H  # 10:00 bar closed (and a new 11:00 bar opened with a different value)
    ad.history["BTC-USDT-SWAP"] = [bar("BTC-USDT-SWAP", datetime(2026, 11, 28, 11, tzinfo=UTC), c="1500")] + \
        [bar("BTC-USDT-SWAP", datetime(2026, 11, 28, 10, tzinfo=UTC), c="1100")] + hourly("BTC-USDT-SWAP", 10)[1:]
    [upd] = collector(engine, ad, now=later).backfill(["BTC-USDT-SWAP"], "1H", NOW - 5 * H, later)
    assert upd.save.updated == 1 and upd.save.inserted == 1 and upd.save.conflicts == 0
    ten = [x for x in q(engine, "BTC-USDT-SWAP", H1, as_of=later) if x.period_start == datetime(2026, 11, 28, 10, tzinfo=UTC)]
    assert ten[0].is_final and ten[0].oi_contracts == Decimal(1100)
    assert stored(engine) == 6  # bars 06:00..11:00


def test_final_bar_is_never_overwritten(engine):
    ad = FakeOI([contract("W-USDT-SWAP")], history={"W-USDT-SWAP": hourly("W-USDT-SWAP", 4)})
    collector(engine, ad).backfill(["W-USDT-SWAP"], "1H", NOW - 3 * H, NOW)
    ad.history["W-USDT-SWAP"] = [hourly("W-USDT-SWAP", 4)[0], bar("W-USDT-SWAP", datetime(2026, 11, 28, 9, tzinfo=UTC), c="9")] \
        + hourly("W-USDT-SWAP", 4)[2:]
    [r] = collector(engine, ad).backfill(["W-USDT-SWAP"], "1H", NOW - 3 * H, NOW)
    assert r.save.conflicts == 1
    nine = [x for x in q(engine, "W-USDT-SWAP", H1) if x.period_start == datetime(2026, 11, 28, 9, tzinfo=UTC)]
    assert nine[0].oi_contracts == Decimal(1001)


def test_periods_are_separate_series(engine):
    d1 = [bar("BTC-USDT-SWAP", datetime(2026, 11, 26, 16, tzinfo=UTC) - i * 24 * H, c=str(5000 + i), period="1D", seconds=86400)
          for i in range(3)]
    d1utc = [bar("BTC-USDT-SWAP", datetime(2026, 11, 27, tzinfo=UTC) - i * 24 * H, c=str(7000 + i), period="1Dutc",
                 seconds=86400) for i in range(3)]
    ad = FakeOI([contract("BTC-USDT-SWAP")], history={"BTC-USDT-SWAP": hourly("BTC-USDT-SWAP", 3) + d1 + d1utc})
    for period in ("1H", "1D", "1Dutc"):
        collector(engine, ad).backfill(["BTC-USDT-SWAP"], period, NOW - 4 * 24 * H, NOW)
    by = {p: q(engine, "BTC-USDT-SWAP", {"source": history_source(p), "period_seconds": s})
          for p, s in (("1H", 3600), ("1D", 86400), ("1Dutc", 86400))}
    assert {x.period_start.hour for x in by["1D"]} == {16} and {x.period_start.hour for x in by["1Dutc"]} == {0}
    assert {x.oi_contracts for x in by["1D"]}.isdisjoint({x.oi_contracts for x in by["1Dutc"]})
    assert len(q(engine, "BTC-USDT-SWAP", SNAP)) == 0 and stored(engine) == 3 + 3 + 3


def test_history_limits_unsupported_period_and_arguments(engine):
    ad = FakeOI([contract("BTC-USDT-SWAP")], history={})
    for bad in ("1M", "7m", "1h"):
        with pytest.raises(ValueError, match="unsupported period"):
            collector(engine, ad).backfill(["BTC-USDT-SWAP"], bad, NOW - H, NOW)
    assert ad.calls == []
    [r] = collector(engine, ad).backfill(["BTC-USDT-SWAP"], "5m", NOW - timedelta(days=10), NOW)
    assert r.start == NOW - timedelta(minutes=5 * 1440) and "1440-bar window" in r.history_limit_note
    [r] = collector(engine, ad, derivatives_history_max_days=2).backfill(["BTC-USDT-SWAP"], "1D", NOW - timedelta(days=60), NOW)
    assert r.start == NOW - timedelta(days=2) and r.reached_history_start
    [r] = collector(engine, ad).backfill(["BTC-USDT-SWAP"], "1H", NOW - H, NOW + 10 * H)
    assert r.end == NOW  # never in the future
    with pytest.raises(ValueError):
        collector(engine, ad).backfill(["BTC-USDT-SWAP"], "1H", NOW, NOW - H)
    with pytest.raises(ValueError):
        collector(engine, ad).backfill(["BTC-USDT-SWAP"], "1H", datetime(2026, 11, 1), NOW)  # naive
    with pytest.raises(ValueError):
        collector(engine, ad).backfill([], "1H", NOW - H, NOW)
    with pytest.raises(ValueError):
        collector(engine, ad, derivatives_max_symbols=1, derivatives_long_short_max_symbols=1).backfill(
            ["A-USDT-SWAP", "B-USDT-SWAP"], "1H", NOW - H, NOW)


def test_not_eligible_symbol_and_history_start(engine):
    ad = FakeOI([contract("NEW-USDT-SWAP"), contract("AAPL-USDT-SWAP", asset_class="equity")],
                history={"NEW-USDT-SWAP": hourly("NEW-USDT-SWAP", 3)})
    a, b, c = collector(engine, ad).backfill(["AAPL-USDT-SWAP", "NEW-USDT-SWAP", "NOPE-USDT-SWAP"], "1H", NOW - 24 * H, NOW)
    assert a.error.startswith("not_eligible") and c.error.startswith("not_eligible")
    assert b.reached_history_start and b.oldest_available == datetime(2026, 11, 28, 8, tzinfo=UTC) and b.in_range == 3
    assert [x[1] for x in ad.calls if x[0] == "history"] == ["NEW-USDT-SWAP", "NEW-USDT-SWAP"]


def test_shared_budget_breaker_and_fatal_errors(engine):
    syms = [f"Z{i}-USDT-SWAP" for i in range(4)]
    timeout = ExchangeError(FailureCategory.TIMEOUT)
    ad = FakeOI([contract(s) for s in syms], history_errors={s: timeout for s in syms})
    reports = collector(engine, ad, derivatives_max_consecutive_failures=2).backfill(syms, "1H", NOW - 24 * H, NOW)
    assert [r.error for r in reports[:2]] == ["exchange error: timeout"] * 2
    assert reports[2].stopped.startswith("circuit_open(2") and reports[3].stopped
    assert len([c for c in ad.calls if c[0] == "history"]) == 2
    fatal = FakeOI([contract(s) for s in syms], history_errors={syms[0]: ExchangeError(FailureCategory.REGIONAL_RESTRICTION)})
    reports = collector(engine, fatal).backfill(syms, "1H", NOW - 24 * H, NOW)
    assert reports[1].stopped == "fatal_exchange_error(regional_restriction)"
    budget = FakeOI([contract(s) for s in syms], history={s: hourly(s, 50) for s in syms}, page_size=5)
    reports = collector(engine, budget, derivatives_backfill_max_requests=4).backfill(syms, "1H", NOW - 48 * H, NOW)
    assert sum(r.requests for r in reports) == 4 and reports[0].stopped == "request_budget_exhausted(4)"
    assert stored(engine) == 0  # the stopped instrument saved nothing (atomic per instrument)


def test_backfill_job_timeout_cancels_cooperatively(engine):
    ad = FakeOI([contract("BTC-USDT-SWAP")], history={"BTC-USDT-SWAP": hourly("BTC-USDT-SWAP", 40)}, page_size=1, delay=0.2)
    t0 = time.monotonic()
    [r] = collector(engine, ad, derivatives_job_timeout_seconds=1).backfill(["BTC-USDT-SWAP"], "1H", NOW - 30 * H, NOW)
    assert r.stopped == "job_timeout" and time.monotonic() - t0 < 3 and stored(engine) == 0


def test_misbehaving_cursor_cannot_loop_forever(engine):
    class Stuck(FakeOI):
        def fetch_open_interest_history(self, symbol, period, *, end=None, limit=100):
            self.calls.append(("history",))
            return [bar(symbol, NOW + H)]  # not older than the cursor

    [r] = collector(engine, Stuck([contract("BTC-USDT-SWAP")])).backfill(["BTC-USDT-SWAP"], "1H", NOW - 24 * H, NOW)
    assert r.error == "exchange error: malformed_response" and r.pages == 1


def test_invalid_bar_is_skipped_alone_and_database_error_stops(engine, monkeypatch):
    t = datetime(2026, 11, 28, 8, tzinfo=UTC)
    hist = [bar("V-USDT-SWAP", t, c="1E+500"), bar("V-USDT-SWAP", t - H), bar("V-USDT-SWAP", t - 2 * H, c=None, k=None, u=None)]
    [r] = collector(engine, FakeOI([contract("V-USDT-SWAP")], history={"V-USDT-SWAP": hist})).backfill(
        ["V-USDT-SWAP"], "1H", t - 3 * H, t)
    assert set(r.invalid) == {t.isoformat(), (t - 2 * H).isoformat()} and r.save.inserted == 1
    ad = FakeOI([contract("A-USDT-SWAP"), contract("B-USDT-SWAP")], history={s: hourly(s, 3) for s in ("A-USDT-SWAP", "B-USDT-SWAP")})
    c = collector(engine, ad)
    monkeypatch.setattr(c._repo, "save", lambda records: (_ for _ in ()).throw(OperationalError("x", {}, Exception("down"))))
    a, b = c.backfill(["A-USDT-SWAP", "B-USDT-SWAP"], "1H", NOW - 3 * H, NOW)
    assert a.error == "database error: OperationalError" and b.stopped == "database_error"


def test_real_history_page_through_the_real_adapter(engine):
    """REAL recorded 1H history (12 newest bars) + REAL instrument list through the real adapter."""
    bodies = {"/api/v5/public/instruments": real("instruments_subset"),
              "/api/v5/rubik/stat/contracts/open-interest-history": real("open_interest_history_1h")}
    ad = make_okx(lambda request: httpx.Response(200, json=bodies[request.url.path]))
    now = datetime(2026, 11, 28, 10, 11, tzinfo=UTC)
    [r] = collector(engine, ad, now=now).backfill(["BTC-USDT-SWAP"], "1H", now - 5 * H, now)
    assert r.error is None and r.pages == 1 and r.in_range == 5 and r.final == 4 and r.provisional == 1
    rows = q(engine, "BTC-USDT-SWAP", H1, as_of=now, include_provisional=True)
    newest = rows[-1]
    assert newest.period_start == datetime(2026, 11, 28, 10, tzinfo=UTC) and not newest.is_final
    assert newest.oi_contracts == Decimal("3219465.42000001508") and newest.oi_usd == Decimal("1912269094.98282895708268")
