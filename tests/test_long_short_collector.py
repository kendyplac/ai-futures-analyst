"""Stage 7.3: long/short collector and dataset isolation. SYNTHETIC exchange (FakeLS) unless stated; no network."""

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
from app.derivatives.long_short import DATASETS, LongShortCollector, parse_datasets, series_source
from app.derivatives.repository import DerivativesRepository
from app.market_data.cancellation import current_token
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.models import ContractInfo, LongShortBucket, Ticker
from app.market_data.okx import LS_SOURCE_TAGS, OkxSwapAdapter
from tests.test_okx_adapter import make_okx, real

NOW = datetime(2026, 11, 28, 19, 25, tzinfo=UTC)
H = timedelta(hours=1)
NEWEST = datetime(2026, 11, 28, 19, tzinfo=UTC)
ALL = tuple(DATASETS)


def contract(sym, *, quote="USDT", asset_class="crypto"):
    return ContractInfo(sym, sym.split("-")[0], quote, "PERPETUAL", "TRADING", asset_class=asset_class)


def bar(dataset, sym, start, value="1.5", period="1H"):
    seconds = (OkxSwapAdapter.LS_CURRENCY_PERIODS if dataset == "currency_accounts"
               else OkxSwapAdapter.LS_CONTRACT_PERIODS)[period]
    return LongShortBucket("okx", sym, dataset, period, seconds, start, Decimal(value) if value is not None else None,
                           f"okx_rubik_ls_{LS_SOURCE_TAGS[dataset]}_{period}")


def hourly(dataset, sym, n, *, newest=NEWEST, base="2.0"):
    return [bar(dataset, sym, newest - i * H, value=str(Decimal(base) + Decimal(i) / 100)) for i in range(n)]


class FakeLS:
    """SYNTHETIC OKX: instruments, tickers and the four long/short endpoints with OKX cursor semantics
    (contract: newest first, `end` exclusive, `limit`; currency: whole window, `begin`/`end` inclusive)."""

    name = "okx"

    def __init__(self, contracts, history=None, *, tickers=None, page_size=100, errors=None, delay=0.0):
        self.contracts, self.history = list(contracts), history or {}
        self.tickers, self.page_size, self.errors, self.delay = tickers or {}, page_size, errors or {}, delay
        self.calls: list[tuple] = []

    def list_contracts(self):
        self.calls.append(("instruments",))
        return self.contracts

    def fetch_tickers(self):
        self.calls.append(("tickers",))
        return {s: Ticker("okx", s, Decimal(px), Decimal(vol), NOW, "synthetic") for s, (px, vol) in self.tickers.items()}

    def fetch_long_short_history(self, dataset, symbol, period, *, end=None, begin=None, limit=100):
        self.calls.append((dataset, symbol, period, end, begin, limit))
        if self.delay:
            current_token().sleep(self.delay)
        err = self.errors.get((dataset, symbol))
        if err:
            raise err
        rows = sorted((b for b in self.history.get((dataset, symbol), []) if b.period == period),
                      key=lambda b: b.period_start, reverse=True)
        if dataset == "currency_accounts":
            return [b for b in rows if (begin is None or b.period_start >= begin) and (end is None or b.period_start <= end)]
        rows = [b for b in rows if end is None or b.period_start < end]
        return rows[: min(limit, self.page_size)]


def settings(**kw):
    base = dict(derivatives_enabled=True, derivatives_interval_finality_grace_seconds=300)
    base.update(kw)
    return Settings(_env_file=None, **base)


def collector(engine, adapter, *, now=NOW, **kw):
    return LongShortCollector(settings(**kw), DerivativesRepository(engine), adapter, clock=lambda: now)


def stored(engine):
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(dbm.DerivativeLongShortRatio))


def q(engine, sym, dataset, period="1H", as_of=NOW + 10 * H, **kw):
    spec = DATASETS[dataset]
    seconds = (OkxSwapAdapter.LS_CURRENCY_PERIODS if dataset == "currency_accounts"
               else OkxSwapAdapter.LS_CONTRACT_PERIODS)[period]
    return DerivativesRepository(engine).query(
        "long_short", exchange="okx", symbol=sym, as_of=as_of, filters={
            "scope": spec.scope.value, "metric": spec.metric.value, "source": series_source(dataset, period),
            "period_seconds": seconds}, **kw)


def all_four(sym="BTC-USDT-SWAP", ccy="BTC", n=6):
    return {("accounts", sym): hourly("accounts", sym, n, base="3.0"),
            ("top_accounts", sym): hourly("top_accounts", sym, n, base="2.1"),
            ("top_positions", sym): hourly("top_positions", sym, n, base="0.89"),
            ("currency_accounts", ccy): hourly("currency_accounts", ccy, n, base="3.1")}


# ------------------------------------------------------------------ basics


def test_disabled_by_default_and_no_requests():
    ad = FakeLS([contract("BTC-USDT-SWAP")])
    c = LongShortCollector(Settings(_env_file=None), DerivativesRepository(None), ad)
    with pytest.raises(CollectorDisabled):
        c.collect_current(["BTC-USDT-SWAP"])
    with pytest.raises(CollectorDisabled):
        c.backfill(["BTC-USDT-SWAP"], None, "1H", NOW - H, NOW)
    assert ad.calls == []


def test_nothing_runs_on_import():
    import importlib

    import app.derivatives.long_short as mod
    import app.derivatives.long_short_analytics as ana

    importlib.reload(mod)
    importlib.reload(ana)


def test_dataset_definitions_and_validation(engine):
    assert {d: (s.scope.value, s.metric.value) for d, s in DATASETS.items()} == {
        "accounts": ("instrument", "accounts"), "top_accounts": ("instrument", "top_trader_accounts"),
        "top_positions": ("instrument", "top_trader_positions"), "currency_accounts": ("currency", "accounts")}
    assert parse_datasets(["Accounts", " top_positions", "accounts"]) == ("accounts", "top_positions")
    for bad in (["liquidations"], [""], ["accounts", "signal"]):
        with pytest.raises(ValueError):
            parse_datasets(bad)
    ad = FakeLS([contract("BTC-USDT-SWAP")])
    for datasets, period in ((ALL, "4H"), (["currency_accounts"], "1Dutc"), (["accounts"], "1M"), (["top_accounts"], "7m")):
        with pytest.raises(ValueError, match="unsupported period"):
            collector(engine, ad).backfill(["BTC-USDT-SWAP"], datasets, period, NOW - H, NOW)
    with pytest.raises(ValueError):
        collector(engine, ad).backfill([], ALL, "1H", NOW - H, NOW)
    with pytest.raises(ValueError):
        collector(engine, ad).backfill(["BTC-USDT-SWAP"], ALL, "1H", NOW, NOW - H)
    with pytest.raises(ValueError):
        collector(engine, ad).backfill(["BTC-USDT-SWAP"], ALL, "1H", datetime(2026, 11, 1), NOW)  # naive
    with pytest.raises(ValueError):
        collector(engine, ad, derivatives_max_symbols=1, derivatives_long_short_max_symbols=1).backfill(
            ["A-USDT-SWAP", "B-USDT-SWAP"], ALL, "1H", NOW - H, NOW)
    assert ad.calls == []


# ------------------------------------------------------------------ every dataset type, isolation


def test_every_dataset_is_stored_as_its_own_series(engine):
    ad = FakeLS([contract("BTC-USDT-SWAP")], all_four())
    r = collector(engine, ad).backfill(["BTC-USDT-SWAP"], ALL, "1H", NOW - 5 * H, NOW)
    assert r.error is None and r.stopped is None and r.requests == 5  # instruments + one per series
    assert [(s.symbol, s.dataset, s.scope, s.metric) for s in r.series] == [
        ("BTC-USDT-SWAP", "accounts", "instrument", "accounts"),
        ("BTC-USDT-SWAP", "top_accounts", "instrument", "top_trader_accounts"),
        ("BTC-USDT-SWAP", "top_positions", "instrument", "top_trader_positions"),
        ("BTC", "currency_accounts", "currency", "accounts")]
    assert all(s.in_range == 5 and s.final == 4 and s.provisional == 1 for s in r.series)  # 15:00..19:00
    assert stored(engine) == 20
    acc, top_a, top_p = (q(engine, "BTC-USDT-SWAP", d) for d in INSTR)
    ccy = q(engine, "BTC", "currency_accounts")
    assert [x.ratio for x in acc] == [Decimal("3.04"), Decimal("3.03"), Decimal("3.02"), Decimal("3.01")]
    assert {x.ratio for x in top_a} == {Decimal("2.14"), Decimal("2.13"), Decimal("2.12"), Decimal("2.11")}
    assert {x.ratio for x in top_p}.isdisjoint({x.ratio for x in acc} | {x.ratio for x in top_a})
    assert {(x.scope, x.metric, x.source) for x in ccy} == {("currency", "accounts", "okx_rubik_ls_ccy_1H")}
    assert {(x.scope, x.metric) for x in acc} == {("instrument", "accounts")}  # same metric, different scope
    assert q(engine, "BTC-USDT-SWAP", "currency_accounts") == [] and q(engine, "BTC", "accounts") == []
    row = acc[-1]
    assert row.period_start == datetime(2026, 11, 28, 18, tzinfo=UTC) and row.period_end == NEWEST
    assert row.available_at == row.period_end and row.is_final and row.received_at == NOW


INSTR = ("accounts", "top_accounts", "top_positions")


def test_periods_and_alignments_never_mix(engine):
    sym = "BTC-USDT-SWAP"
    d1 = [bar("accounts", sym, datetime(2026, 11, 27, 16, tzinfo=UTC) - i * 24 * H, value=f"1.{i}", period="1D") for i in range(3)]
    d1utc = [bar("accounts", sym, datetime(2026, 11, 28, tzinfo=UTC) - (i + 1) * 24 * H, value=f"4.{i}", period="1Dutc")
             for i in range(3)]
    ad = FakeLS([contract(sym)], {("accounts", sym): hourly("accounts", sym, 3) + d1 + d1utc})
    for period in ("1H", "1D", "1Dutc"):
        collector(engine, ad).backfill([sym], ["accounts"], period, NOW - 5 * 24 * H, NOW)
    by = {p: q(engine, sym, "accounts", p) for p in ("1H", "1D", "1Dutc")}
    assert {x.period_start.hour for x in by["1D"]} == {16} and {x.period_start.hour for x in by["1Dutc"]} == {0}
    assert {x.ratio for x in by["1D"]}.isdisjoint({x.ratio for x in by["1Dutc"]})
    assert {x.period_seconds for x in by["1D"]} == {x.period_seconds for x in by["1Dutc"]} == {86400}
    with pytest.raises(ValueError, match="ambiguous"):  # same period_seconds, no source: refused, never merged
        DerivativesRepository(engine).query("long_short", exchange="okx", symbol=sym, as_of=NOW,
                                            filters={"scope": "instrument", "metric": "accounts", "period_seconds": 86400})


def test_symbols_never_mix(engine):
    h = all_four("BTC-USDT-SWAP", "BTC", 3) | all_four("ETH-USDT-SWAP", "ETH", 3)
    h[("accounts", "ETH-USDT-SWAP")] = hourly("accounts", "ETH-USDT-SWAP", 3, base="9.0")
    ad = FakeLS([contract("BTC-USDT-SWAP"), contract("ETH-USDT-SWAP")], h)
    collector(engine, ad).backfill(["BTC-USDT-SWAP", "ETH-USDT-SWAP"], ["accounts", "currency_accounts"], "1H", NOW - 3 * H, NOW)
    assert {x.ratio for x in q(engine, "ETH-USDT-SWAP", "accounts")} == {Decimal("9.01"), Decimal("9.02")}
    assert {x.symbol for x in q(engine, "BTC-USDT-SWAP", "accounts")} == {"BTC-USDT-SWAP"}
    assert {x.symbol for x in q(engine, "ETH", "currency_accounts")} == {"ETH"}


# ------------------------------------------------------------------ selection and scopes


def test_current_selection_most_liquid_settings_list_and_currencies(engine):
    syms = ["A-USDT-SWAP", "B-USDT-SWAP", "C-USDT-SWAP"]
    h = {}
    for s in syms:
        h |= all_four(s, s.split("-")[0], 3)
    ad = FakeLS([contract(s) for s in syms] + [contract("BTC-USD-SWAP", quote="USD"),
                                              contract("AAPL-USDT-SWAP", asset_class="equity")], h,
                tickers={"C-USDT-SWAP": ("10", "100"), "A-USDT-SWAP": ("1", "5")})
    r = collector(engine, ad, derivatives_max_symbols=2, derivatives_long_short_max_symbols=2).collect_current(period="1H")
    assert r.liquidity_order and [s.symbol for s in r.series] == ["C-USDT-SWAP"] * 3 + ["A-USDT-SWAP"] * 3 + ["C", "A"]
    assert all(s.start == NOW - 2 * H - timedelta(minutes=5) and s.in_range == 2 and s.final == 1 and s.provisional == 1
               for s in r.series)  # two periods + the finality grace
    assert {c[5] for c in ad.calls if c[0] in INSTR} == {4}  # small pages for "current"
    ad.calls.clear()
    r2 = collector(engine, ad, derivatives_long_short_symbols=["B-USDT-SWAP"]).collect_current(
        datasets=["top_positions"], period="1H")
    assert [s.symbol for s in r2.series] == ["B-USDT-SWAP"] and ("tickers",) not in ad.calls
    r3 = collector(engine, ad).collect_current(["A-USDT-SWAP", "BTC-USD-SWAP", "AAPL-USDT-SWAP"],
                                               ["currency_accounts"], "1H", currencies=["b", "AAPL", "NOPE"])
    assert [s.symbol for s in r3.series] == ["B"] and r3.not_eligible == ["BTC-USD-SWAP", "AAPL-USDT-SWAP", "AAPL", "NOPE"]


def test_currency_only_backfill_selects_no_instruments(engine):
    ad = FakeLS([contract("BTC-USDT-SWAP")], all_four())
    r = collector(engine, ad).backfill(None, ALL, "1H", NOW - 3 * H, NOW, currencies=["BTC"])
    assert [(s.symbol, s.dataset) for s in r.series] == [("BTC", "currency_accounts")]
    assert ("tickers",) not in ad.calls and r.requests == 2


def test_currency_window_and_inclusive_cursors(engine):
    ccy = [bar("currency_accounts", "BTC", NEWEST - i * H, value="3.1") for i in range(800)]
    ad = FakeLS([contract("BTC-USDT-SWAP")], {("currency_accounts", "BTC"): ccy})
    r = collector(engine, ad).backfill(None, ["currency_accounts"], "1H", NOW - 60 * 24 * H, NOW, currencies=["BTC"])
    [s] = r.series
    assert s.start == NOW - 30 * 24 * H + H and "30-day window" in s.history_limit_note
    [call] = [c for c in ad.calls if c[0] == "currency_accounts"]
    assert call[4] is None and call[3] is None  # at the window edges no begin / end is sent (OKX: 50030 otherwise)
    assert s.in_range == 719 and s.reached_history_start is False
    ad.calls.clear()
    r = collector(engine, ad).backfill(None, ["currency_accounts"], "1H", NOW - 5 * H, NOW - 2 * H, currencies=["BTC"])
    [call] = [c for c in ad.calls if c[0] == "currency_accounts"]
    assert call[4] == NOW - 5 * H and call[3] == NOW - 2 * H  # inclusive begin and end
    assert r.series[0].in_range == 3


# ------------------------------------------------------------------ history, finality, idempotency


def test_paging_with_exclusive_end_stops_at_start(engine):
    sym = "BTC-USDT-SWAP"
    ad = FakeLS([contract(sym)], {("top_positions", sym): hourly("top_positions", sym, 60)}, page_size=10)
    r = collector(engine, ad).backfill([sym], ["top_positions"], "1H", NOW - 25 * H, NOW)
    [s] = r.series
    cursors = [c[3] for c in ad.calls if c[0] == "top_positions"]
    assert cursors[0] == NOW + timedelta(milliseconds=1) and all(a > b for a, b in zip(cursors, cursors[1:]))
    assert s.pages == 3 and s.in_range == 25 and s.final == 24 and s.provisional == 1 and not s.reached_history_start
    assert s.requests == 3 and r.requests == 4


def test_current_5m_always_contains_the_newest_final_bar(engine):
    sym = "BTC-USDT-SWAP"
    now = datetime(2026, 11, 28, 19, 30, 35, tzinfo=UTC)  # as in the live check: 19:25 bar closed 35 s ago
    five = [bar("accounts", sym, datetime(2026, 11, 28, 19, 30, tzinfo=UTC) - timedelta(minutes=5 * i), period="5m",
                value=f"3.0{i}") for i in range(6)]
    r = collector(engine, FakeLS([contract(sym)], {("accounts", sym): five}), now=now).collect_current(
        [sym], ["accounts"], "5m")
    [s] = r.series
    assert (s.in_range, s.final, s.provisional) == (3, 1, 2)  # 19:20 final; 19:25 (inside the grace) and 19:30 open
    rows = q(engine, sym, "accounts", "5m", as_of=now)
    assert [x.period_start.minute for x in rows] == [20]


def test_empty_history_and_history_start(engine):
    ad = FakeLS([contract("NEW-USDT-SWAP")], {("accounts", "NEW-USDT-SWAP"): hourly("accounts", "NEW-USDT-SWAP", 3)})
    r = collector(engine, ad).backfill(["NEW-USDT-SWAP"], ["accounts", "top_accounts"], "1H", NOW - 24 * H, NOW)
    a, t = r.series
    assert a.reached_history_start and a.oldest_available == NEWEST - 2 * H and a.in_range == 3
    assert t.reached_history_start and t.in_range == 0 and t.save is None and t.error is None


def test_history_limits_are_enforced(engine):
    ad = FakeLS([contract("BTC-USDT-SWAP")], {})
    r = collector(engine, ad).backfill(["BTC-USDT-SWAP"], ["accounts"], "5m", NOW - 10 * 24 * H, NOW)
    assert r.series[0].start == NOW - timedelta(minutes=5 * 1440) and "1440-bar window" in r.series[0].history_limit_note
    r = collector(engine, ad, derivatives_history_max_days=2).backfill(["BTC-USDT-SWAP"], ["accounts"], "1D",
                                                                       NOW - 60 * 24 * H, NOW)
    assert r.series[0].start == NOW - 2 * 24 * H
    r = collector(engine, ad).backfill(["BTC-USDT-SWAP"], ["accounts"], "1H", NOW - H, NOW + 10 * H)
    assert r.series[0].end == NOW  # never in the future


def test_repeated_collection_is_idempotent_and_provisional_bar_becomes_final(engine):
    sym = "BTC-USDT-SWAP"
    ad = FakeLS([contract(sym)], {("accounts", sym): hourly("accounts", sym, 5)})
    first = collector(engine, ad).backfill([sym], ["accounts"], "1H", NOW - 4 * H, NOW).series[0]
    again = collector(engine, ad).backfill([sym], ["accounts"], "1H", NOW - 4 * H, NOW).series[0]
    assert first.save.inserted == 4 and again.save.inserted == 0 and again.save.skipped_duplicates == 4
    ad.history[("accounts", sym)] = [bar("accounts", sym, NEWEST + H, "3.5"), bar("accounts", sym, NEWEST, "3.3")] + \
        hourly("accounts", sym, 5)[1:]
    later = NOW + H
    upd = collector(engine, ad, now=later).backfill([sym], ["accounts"], "1H", NOW - 4 * H, later).series[0]
    assert upd.save.updated == 1 and upd.save.inserted == 1 and upd.save.conflicts == 0
    nineteen = [x for x in q(engine, sym, "accounts", as_of=later) if x.period_start == NEWEST]
    assert nineteen[0].is_final and nineteen[0].ratio == Decimal("3.3")  # the provisional 2.00 was replaced
    changed = [bar("accounts", sym, NEWEST, "3.3"), bar("accounts", sym, NEWEST - H, "9.9")] + hourly("accounts", sym, 5)[2:]
    ad.history[("accounts", sym)] = changed
    r = collector(engine, ad, now=later).backfill([sym], ["accounts"], "1H", NOW - 4 * H, NOW).series[0]
    assert r.save.conflicts == 1  # a final bar is never overwritten
    assert [x.ratio for x in q(engine, sym, "accounts", as_of=later) if x.period_start == NEWEST - H] == [Decimal("2.01")]


def test_provisional_bars_are_hidden_and_there_is_no_lookahead(engine):
    sym = "BTC-USDT-SWAP"
    collector(engine, FakeLS([contract(sym)], {("accounts", sym): hourly("accounts", sym, 4)})).backfill(
        [sym], ["accounts"], "1H", NOW - 4 * H, NOW)
    assert NEWEST not in [x.period_start for x in q(engine, sym, "accounts")]
    [prov] = [x for x in q(engine, sym, "accounts", include_provisional=True) if not x.is_final]
    assert prov.period_start == NEWEST and prov.available_at == NOW
    bar_end = NEWEST - H  # bar 17:00-18:00
    early = q(engine, sym, "accounts", as_of=bar_end - timedelta(microseconds=1), include_provisional=True)
    assert NEWEST - 2 * H not in [x.period_start for x in early]
    assert NEWEST - 2 * H in [x.period_start for x in q(engine, sym, "accounts", as_of=bar_end)]
    assert q(engine, sym, "accounts", as_of=NOW - timedelta(microseconds=1), include_provisional=True)[-1].is_final


def test_invalid_values_are_rejected_alone(engine):
    sym = "V-USDT-SWAP"
    rows = [bar("accounts", sym, NEWEST - H, None), bar("accounts", sym, NEWEST - 2 * H, "-0.5"),
            bar("accounts", sym, NEWEST - 3 * H, "1E+500"), bar("accounts", sym, NEWEST - 4 * H, "0"),
            bar("accounts", sym, NEWEST - 5 * H, "1.2345678901234567")]
    r = collector(engine, FakeLS([contract(sym)], {("accounts", sym): rows})).backfill(
        [sym], ["accounts"], "1H", NEWEST - 5 * H, NEWEST - H)
    s = r.series[0]
    assert set(s.invalid) == {(NEWEST - k * H).isoformat() for k in (1, 2, 3)}
    assert "never replaced by 0" in s.invalid[(NEWEST - H).isoformat()] and "negative" in s.invalid[(NEWEST - 2 * H).isoformat()]
    assert "does not fit" in s.invalid[(NEWEST - 3 * H).isoformat()]
    assert [x.ratio for x in q(engine, sym, "accounts")] == [Decimal("1.2345678901234567"), Decimal(0)]  # 0 as published


# ------------------------------------------------------------------ errors, limits, cancellation


def test_partial_errors_breaker_fatal_and_budget(engine):
    sym = "BTC-USDT-SWAP"
    timeout = ExchangeError(FailureCategory.TIMEOUT)
    ad = FakeLS([contract(sym)], all_four(), errors={("accounts", sym): timeout})
    r = collector(engine, ad).backfill([sym], ALL, "1H", NOW - 3 * H, NOW)
    assert r.series[0].error == "exchange error: timeout" and all(s.error is None for s in r.series[1:])
    assert stored(engine) == 9  # the other series were stored (partial error)
    errs = {(d, sym): timeout for d in INSTR}
    ad = FakeLS([contract(sym)], all_four(), errors=errs)
    r = collector(engine, ad, derivatives_max_consecutive_failures=2).backfill([sym], ALL, "1H", NOW - 3 * H, NOW)
    assert [s.error for s in r.series[:2]] == ["exchange error: timeout"] * 2
    assert r.series[2].stopped.startswith("circuit_open(2") and r.series[3].stopped and r.stopped
    fatal = FakeLS([contract(sym)], all_four(), errors={("accounts", sym): ExchangeError(FailureCategory.REGIONAL_RESTRICTION)})
    r = collector(engine, fatal).backfill([sym], ALL, "1H", NOW - 3 * H, NOW)
    assert r.series[1].stopped == "fatal_exchange_error(regional_restriction)"
    many = FakeLS([contract(sym)], {("top_positions", sym): hourly("top_positions", sym, 60)}, page_size=5)
    r = collector(engine, many, derivatives_backfill_max_requests=3).backfill([sym], ["top_positions"], "1H", NOW - 40 * H, NOW)
    assert r.requests == 3 and r.series[0].stopped == "request_budget_exhausted(3)" and r.series[0].save is None
    down = FakeLS([contract(sym)])
    down.list_contracts = lambda: (_ for _ in ()).throw(ExchangeError(FailureCategory.SERVER_ERROR))
    r = collector(engine, down).backfill([sym], ALL, "1H", NOW - 3 * H, NOW)
    assert r.error == "exchange error: server_error" and r.series == []
    r = collector(engine, FakeLS([contract(sym)]), derivatives_request_budget_per_cycle=1).collect_current()
    assert r.stopped == "request_budget_exhausted(1)"


def test_unknown_currency_error_detail_is_reported(engine):
    ad = FakeLS([contract("BTC-USDT-SWAP")],
                errors={("currency_accounts", "BTC"): ExchangeError(FailureCategory.HTTP_ERROR, "okx_code=51012")})
    r = collector(engine, ad).backfill(None, ["currency_accounts"], "1H", NOW - 3 * H, NOW, currencies=["BTC"])
    assert r.series[0].error == "exchange error: http_error (okx_code=51012)"


def test_job_timeout_cancels_cooperatively(engine):
    sym = "BTC-USDT-SWAP"
    ad = FakeLS([contract(sym)], {("accounts", sym): hourly("accounts", sym, 60)}, page_size=1, delay=0.2)
    t0 = time.monotonic()
    r = collector(engine, ad, derivatives_job_timeout_seconds=1).backfill([sym], ["accounts"], "1H", NOW - 50 * H, NOW)
    assert r.series[0].stopped == "job_timeout" and time.monotonic() - t0 < 3 and stored(engine) == 0


def test_misbehaving_cursor_and_database_error(engine, monkeypatch):
    class Stuck(FakeLS):
        def fetch_long_short_history(self, dataset, symbol, period, *, end=None, begin=None, limit=100):
            self.calls.append((dataset,))
            return [bar(dataset, symbol, NOW + H)]

    r = collector(engine, Stuck([contract("BTC-USDT-SWAP")])).backfill(["BTC-USDT-SWAP"], ["accounts"], "1H", NOW - 3 * H, NOW)
    assert r.series[0].error.startswith("exchange error: malformed_response") and r.series[0].pages == 1
    ad = FakeLS([contract("BTC-USDT-SWAP")], all_four())
    c = collector(engine, ad)
    monkeypatch.setattr(c._repo, "save", lambda records: (_ for _ in ()).throw(OperationalError("x", {}, Exception("down"))))
    r = c.backfill(["BTC-USDT-SWAP"], ALL, "1H", NOW - 3 * H, NOW)
    assert r.series[0].error == "database error: OperationalError" and r.series[1].stopped == "database_error"
    assert stored(engine) == 0


# ------------------------------------------------------------------ real recorded responses


def test_real_adapter_end_to_end_on_recorded_responses(engine):
    """REAL recorded OKX responses (instruments + all four long/short endpoints) through the real adapter."""
    base = "/api/v5/rubik/stat/contracts/"
    bodies = {"/api/v5/public/instruments": real("instruments_subset"),
              base + "long-short-account-ratio-contract": real("long_short_accounts_1h"),
              base + "long-short-account-ratio-contract-top-trader": real("long_short_top_accounts_1h"),
              base + "long-short-position-ratio-contract-top-trader": real("long_short_top_positions_1h"),
              base + "long-short-account-ratio": real("long_short_currency_1h")}
    ad = make_okx(lambda request: httpx.Response(200, json=bodies[request.url.path]))
    now = datetime(2026, 11, 28, 19, 18, tzinfo=UTC)  # when the responses were recorded
    r = collector(engine, ad, now=now).backfill(["BTC-USDT-SWAP", "BTC-USD-SWAP"], ALL, "1H", now - 4 * H, now)
    assert r.not_eligible == ["BTC-USD-SWAP"] and r.error is None
    assert [(s.dataset, s.in_range, s.final, s.provisional) for s in r.series] == [
        ("accounts", 4, 3, 1), ("top_accounts", 4, 3, 1), ("top_positions", 4, 3, 1), ("currency_accounts", 4, 3, 1)]
    acc = q(engine, "BTC-USDT-SWAP", "accounts", as_of=now)
    assert acc[-1].period_start == datetime(2026, 11, 28, 18, tzinfo=UTC) and acc[-1].ratio == Decimal("3.0065193123465059")
    assert q(engine, "BTC-USDT-SWAP", "top_positions", as_of=now)[-1].ratio == Decimal("0.893733038658743")
    assert q(engine, "BTC", "currency_accounts", as_of=now)[-1].ratio == Decimal("3.12")
