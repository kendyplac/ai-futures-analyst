"""Stage 7.0: time model, records, point-in-time repository, freshness, settings, migration 0005.

Synthetic values only (shaped like the real OKX responses recorded on 2026-11-28); no network.
"""

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect

from app.config.settings import Settings
from app.derivatives.freshness import (
    FreshnessStatus,
    LookaheadError,
    Metric,
    assess,
    coverage_fraction,
    max_age_seconds,
)
from app.derivatives.models import (
    CoverageInterval,
    FundingKind,
    FundingRateRecord,
    LiquidationRecord,
    LongShortRatioRecord,
    OpenInterestRecord,
    Timing,
    TimingError,
)
from app.derivatives.repository import DerivativesRepository, Knowledge
from app.derivatives.schemas import DATASETS
from app.derivatives.units import ContractSize, UnitError, coin, contracts, fraction, percent, price, ratio, usd_notional

T0 = datetime(2026, 11, 28, 8, 0, tzinfo=UTC)
H = timedelta(hours=1)
GRACE = timedelta(minutes=5)  # test value of AFA_DERIVATIVES_INTERVAL_FINALITY_GRACE_SECONDS
SNAP = {"source": "okx_rest_snapshot", "period_seconds": 0}
BUCKET = {"source": "okx_rubik_1h", "period_seconds": 3600}
SETTLED = {"kind": "settled"}
ROOT = Path(__file__).resolve().parents[1]


def oi_snapshot(minute: int, oi: str = "3220104.83000001492", *, source="okx_rest_snapshot", symbol="BTC-USDT-SWAP"):
    t = T0 + timedelta(minutes=minute)
    return OpenInterestRecord("okx", symbol, source, Timing.point(t, t + timedelta(seconds=1)),
                              oi_contracts=contracts(oi), oi_coin=coin("32201.0483000001492", "BTC"),
                              oi_usd=usd_notional("1912355856.4404088606896", "USD"))


def oi_bucket(start: datetime, received: datetime, oi: str = "100"):
    return OpenInterestRecord("okx", "BTC-USDT-SWAP", "okx_rubik_1h", Timing.interval(start, start + H, received, finality_grace=GRACE),
                              oi_contracts=contracts(oi))


def settled(funding_time: datetime, rate: str = "0.0000361273158726"):
    return FundingRateRecord("okx", "BTC-USDT-SWAP", "okx_rest_history", Timing.point(funding_time, funding_time + H),
                             kind=FundingKind.SETTLED, funding_time=funding_time, rate=fraction(rate),
                             realized_rate=fraction(rate), interval_seconds=8 * 3600, method="current_period")


# ------------------------------------------------------------------ timing


def test_timestamps_are_utc_and_naive_ones_rejected():
    plus3 = timezone(timedelta(hours=3))
    t = Timing.point(datetime(2026, 11, 28, 11, 0, tzinfo=plus3), datetime(2026, 11, 28, 11, 0, 5, tzinfo=plus3))
    assert t.event_time == datetime(2026, 11, 28, 8, 0, tzinfo=UTC) and t.event_time.tzinfo is UTC
    with pytest.raises(TimingError, match="naive"):
        Timing.point(datetime(2026, 11, 28, 8, 0), T0)


def test_point_timing_is_available_from_its_event_time():
    t = Timing.point(T0, T0 + timedelta(seconds=2))
    assert (t.available_at, t.is_final, t.period_seconds, t.slot_time) == (T0, True, 0, T0)


def test_closed_interval_is_final_and_available_only_at_its_end():
    t = Timing.interval(T0, T0 + H, T0 + 2 * H, finality_grace=GRACE)
    assert t.is_final and t.available_at == T0 + H and t.slot_time == T0 and t.period_seconds == 3600


def test_open_interval_is_provisional_and_available_from_received_at():
    """OKX labels a 1H bucket with its START but fills it with later snapshots: at 08:10 the
    08:00 bucket already holds the 08:10 value. It must never be treated as known at 08:00."""
    t = Timing.interval(T0, T0 + H, T0 + timedelta(minutes=10), finality_grace=GRACE)
    assert not t.is_final and t.available_at == T0 + timedelta(minutes=10) and t.event_time == t.available_at


@pytest.mark.parametrize("kw", [
    dict(event_time=T0, available_at=T0 - timedelta(seconds=1), received_at=T0 + H),  # available before the event
    dict(event_time=T0 + H, available_at=T0 + H, received_at=T0),  # event in the future of received_at
    dict(event_time=T0, available_at=T0 + 2 * H, received_at=T0 + H),  # available after we received it
    dict(event_time=T0, available_at=T0, received_at=T0, is_final=False),  # provisional point
    dict(event_time=T0, available_at=T0, received_at=T0, period_start=T0),  # half an interval
    dict(event_time=T0 + H, available_at=T0 + H, received_at=T0 + H, period_start=T0 + H, period_end=T0),  # reversed
    dict(event_time=T0 + 30 * timedelta(minutes=1), available_at=T0 + 30 * timedelta(minutes=1),
         received_at=T0 + 2 * H, period_start=T0, period_end=T0 + H),  # final but available before the end
])
def test_inconsistent_timing_is_rejected(kw):
    with pytest.raises(TimingError):
        Timing(**kw)


# ------------------------------------------------------------------ records


def test_records_enforce_their_units():
    t = Timing.point(T0, T0)
    with pytest.raises(UnitError):  # funding rate given as percent
        FundingRateRecord("okx", "X", "s", t, funding_time=T0, rate=percent("0.01"))
    with pytest.raises(UnitError):  # OI with no value at all (never a zero default)
        OpenInterestRecord("okx", "X", "s", t)
    with pytest.raises(UnitError):  # OI coin given as contracts
        OpenInterestRecord("okx", "X", "s", t, oi_coin=contracts(1))
    with pytest.raises(UnitError):
        LongShortRatioRecord("okx", "X", "s", t, ratio=percent(50))
    with pytest.raises(UnitError):
        LiquidationRecord("okx", "X", "s", t, size=coin(1, "BTC"), bankruptcy_price=price(1, "USDT", "BTC"))


def test_funding_record_time_rules():
    with pytest.raises(TimingError):  # settled rate observed at another time than its settlement
        FundingRateRecord("okx", "X", "s", Timing.point(T0, T0 + H), kind="settled", funding_time=T0 + H,
                          rate=fraction("0.0001"))
    with pytest.raises(TimingError):  # an estimate after its funding time
        FundingRateRecord("okx", "X", "s", Timing.point(T0 + H, T0 + H), kind="estimate", funding_time=T0,
                          rate=fraction("0.0001"))
    est = FundingRateRecord("okx", "X", "s", Timing.point(T0, T0), kind="estimate", funding_time=T0 + 8 * H,
                            rate=fraction("0.0000481744138886"))
    assert est.to_row()["rate"] == Decimal("0.0000481744138886")


def test_liquidation_record_converts_contracts_explicitly():
    t = Timing.point(T0, T0)
    rec = LiquidationRecord("okx", "WLFI-USDT-SWAP", "okx_ws", t, liquidated_side="long", size=contracts("967"),
                            bankruptcy_price=price("0.01954", "USDT", "WLFI"),
                            contract_size=ContractSize(Decimal("10"), Decimal("1"), "WLFI"), pos_side="long", order_side="sell")
    row = rec.to_row()
    assert row["size_contracts"] == Decimal("967") and row["size_coin"] == Decimal("9670") and row["size_coin_ccy"] == "WLFI"
    unknown = LiquidationRecord("okx", "X-USDT-SWAP", "okx_ws", t, liquidated_side="short", size=contracts("1"),
                                bankruptcy_price=price("1", "USDT", "X"))
    assert unknown.to_row()["size_coin"] is None  # unknown contract size: no coin size invented


# ------------------------------------------------------------------ repository


def test_batch_insert_and_idempotent_repeat(engine):
    repo = DerivativesRepository(engine, batch_size=7)  # several statements per call
    batch = [oi_snapshot(m) for m in range(0, 100, 5)]
    first = repo.save(batch)
    assert first.inserted == 20 and first.updated == 0
    again = repo.save(batch)
    assert again.inserted == 0 and again.skipped_duplicates == 20 and again.conflicts == 0
    rows = repo.query("open_interest", exchange="okx", symbol="BTC-USDT-SWAP", as_of=T0 + 3 * H, filters=SNAP)
    assert len(rows) == 20 and rows[0].slot_time == T0


def test_duplicates_inside_a_batch_keep_the_latest_received(engine):
    repo = DerivativesRepository(engine)
    t = T0 + H
    older = OpenInterestRecord("okx", "BTC-USDT-SWAP", "s", Timing.point(t, t + timedelta(seconds=1)), oi_contracts=contracts("1"))
    newer = OpenInterestRecord("okx", "BTC-USDT-SWAP", "s", Timing.point(t, t + timedelta(seconds=5)), oi_contracts=contracts("2"))
    res = repo.save([newer, older])
    assert res.inserted == 1 and res.skipped_duplicates == 1


def test_final_rows_are_immutable_and_conflicts_are_counted(engine):
    repo = DerivativesRepository(engine)
    repo.save([settled(T0)])
    res = repo.save([settled(T0, rate="0.0009")])  # a different value for an already final key
    assert res.conflicts == 1 and res.inserted == res.updated == 0
    [row] = repo.query("funding", exchange="okx", symbol="BTC-USDT-SWAP", as_of=T0 + 2 * H, filters=SETTLED)
    assert row.rate == Decimal("0.0000361273158726")  # the first final value is kept


def test_provisional_bucket_is_replaced_by_newer_and_final_versions(engine):
    repo = DerivativesRepository(engine)
    assert repo.save([oi_bucket(T0, T0 + timedelta(minutes=10), "100")]).inserted == 1
    assert repo.save([oi_bucket(T0, T0 + timedelta(minutes=20), "110")]).updated == 1
    assert repo.save([oi_bucket(T0, T0 + timedelta(minutes=15), "105")]).skipped_stale == 1  # older provisional
    assert repo.save([oi_bucket(T0, T0 + H + timedelta(minutes=2), "118")]).updated == 1  # after end, inside grace
    assert repo.save([oi_bucket(T0, T0 + H + GRACE, "120")]).updated == 1  # final
    late = repo.save([oi_bucket(T0, T0 + timedelta(minutes=30), "999")])  # provisional after final: stale, no conflict
    assert late.skipped_stale == 1 and late.conflicts == 0
    rows = repo.query("open_interest", exchange="okx", symbol="BTC-USDT-SWAP", as_of=T0 + 3 * H, filters=BUCKET)
    assert len(rows) == 1 and rows[0].is_final and rows[0].oi_contracts == Decimal("120")


def test_available_at_filter_prevents_lookahead(engine):
    repo = DerivativesRepository(engine)
    # 08:00 and 09:00 buckets, both received (final) at 10:05 = after the 09:00 bucket's end + grace
    repo.save([oi_bucket(T0, T0 + 2 * H + GRACE, "120"), oi_bucket(T0 + H, T0 + 2 * H + GRACE, "130")])
    q = lambda as_of, **kw: [r.oi_contracts for r in repo.query("open_interest", exchange="okx", symbol="BTC-USDT-SWAP",
                                                                 as_of=as_of, filters=BUCKET, **kw)]
    assert q(T0 + timedelta(minutes=59)) == []  # 08:00 bucket not finished yet: invisible
    assert q(T0 + H) == [Decimal("120")]  # available exactly at its end
    assert q(T0 + 2 * H) == [Decimal("120"), Decimal("130")]
    assert q(T0 + H + timedelta(minutes=30), knowledge=Knowledge.RECEIVED) == []  # the bot received both at 10:05
    assert q(T0 + 2 * H, knowledge=Knowledge.RECEIVED) == []
    assert q(T0 + 2 * H + GRACE, knowledge=Knowledge.RECEIVED) == [Decimal("120"), Decimal("130")]
    latest = repo.latest("open_interest", exchange="okx", symbol="BTC-USDT-SWAP", as_of=T0 + H + timedelta(minutes=30),
                         filters=BUCKET)
    assert latest.oi_contracts == Decimal("120")  # not the 09:00 bucket, which ends at 10:00


def test_provisional_rows_are_excluded_unless_requested(engine):
    repo = DerivativesRepository(engine)
    repo.save([oi_bucket(T0, T0 + timedelta(minutes=10), "100")])
    args = dict(exchange="okx", symbol="BTC-USDT-SWAP", as_of=T0 + timedelta(minutes=30), filters=BUCKET)
    assert repo.query("open_interest", **args) == []
    [row] = repo.query("open_interest", include_provisional=True, **args)
    assert not row.is_final and row.available_at == T0 + timedelta(minutes=10)
    assert repo.query("open_interest", include_provisional=True, exchange="okx", symbol="BTC-USDT-SWAP",
                      as_of=T0 + timedelta(minutes=5), filters=BUCKET) == []  # not yet received at 08:05


def test_time_range_filters_order_and_limits(engine):
    repo = DerivativesRepository(engine)
    repo.save([oi_snapshot(m) for m in (0, 5, 10, 15)] + [oi_snapshot(5, source="okx_ws")])
    base = dict(exchange="okx", symbol="BTC-USDT-SWAP", as_of=T0 + H)
    rows = repo.query("open_interest", start=T0 + timedelta(minutes=5), end=T0 + timedelta(minutes=15), filters=SNAP, **base)
    assert [(r.slot_time.minute, r.source) for r in rows] == [(5, "okx_rest_snapshot"), (10, "okx_rest_snapshot")]
    ws = repo.query("open_interest", filters={"source": "okx_ws", "period_seconds": 0}, **base)
    assert len(ws) == 1
    newest = repo.query("open_interest", newest_first=True, limit=2, filters=SNAP, **base)
    assert [r.slot_time.minute for r in newest] == [15, 10]
    with pytest.raises(ValueError, match="not allowed"):  # filters come from an allowlist only
        repo.query("open_interest", filters={**SNAP, "oi_usd; DROP TABLE x": 1}, **base)
    with pytest.raises(ValueError):
        repo.query("unknown_dataset", **base)
    with pytest.raises(TimingError):  # as_of must be timezone-aware
        repo.query("open_interest", exchange="okx", symbol="BTC-USDT-SWAP", as_of=datetime(2026, 11, 28))


def test_decimal_precision_and_utc_survive_the_database(engine):
    repo = DerivativesRepository(engine)
    repo.save([oi_snapshot(0)])
    [row] = repo.query("open_interest", exchange="okx", symbol="BTC-USDT-SWAP", as_of=T0 + H, filters=SNAP)
    assert row.oi_contracts == Decimal("3220104.83000001492")
    assert row.oi_usd == Decimal("1912355856.4404088606896") and row.oi_usd_ccy == "USD"
    assert row.oi_coin_ccy == "BTC" and row.event_time.tzinfo is not None and row.event_time.utcoffset() == timedelta(0)


def test_liquidations_dedupe_across_sources(engine):
    repo = DerivativesRepository(engine)
    t = Timing.point(T0, T0 + timedelta(seconds=1))
    mk = lambda source, sz: LiquidationRecord("okx", "BTC-USDT-SWAP", source, t, liquidated_side="long", size=contracts(sz),
                                              bankruptcy_price=price("59361.3", "USDT", "BTC"))
    assert repo.save([mk("okx_ws", "0.01")]).inserted == 1
    assert repo.save([mk("okx_rest", "0.010")]).skipped_duplicates == 1  # same event via REST, same numeric size
    assert repo.save([mk("okx_ws", "0.02")]).inserted == 1


def test_long_short_metrics_are_stored_separately(engine):
    repo = DerivativesRepository(engine)
    timing = Timing.interval(T0, T0 + H, T0 + 2 * H, finality_grace=GRACE)
    recs = [LongShortRatioRecord("okx", "BTC-USDT-SWAP", "okx_rubik", timing, metric=m, ratio=ratio(v))
            for m, v in (("accounts", "2.7079145198074162"), ("top_trader_accounts", "1.9972222222222222"),
                         ("top_trader_positions", "0.9046015203355529"))]
    assert repo.save(recs).inserted == 3
    pos = repo.query("long_short", exchange="okx", symbol="BTC-USDT-SWAP", as_of=T0 + 2 * H,
                     filters={"metric": "top_trader_positions", "scope": "instrument", "source": "okx_rubik",
                              "period_seconds": 3600})
    assert [r.ratio for r in pos] == [Decimal("0.9046015203355529")]  # exact, as published (16 decimals)


def test_mixed_datasets_in_one_call_are_rejected(engine):
    with pytest.raises(ValueError, match="one dataset"):
        DerivativesRepository(engine).save([oi_snapshot(0), settled(T0)])


def test_repository_has_no_exchange_access():
    import app.derivatives.repository as mod

    src = Path(mod.__file__).read_text()
    assert "httpx" not in src and "adapter" not in src.lower().replace("adapters", "")


def test_coverage_intervals_extend_and_close(engine):
    repo = DerivativesRepository(engine)
    iv = CoverageInterval("okx", "liquidations", "SWAP", "okx_ws", T0, T0 + timedelta(minutes=5))
    assert repo.save_coverage(iv) == "inserted"
    assert repo.save_coverage(CoverageInterval("okx", "liquidations", "SWAP", "okx_ws", T0, T0 + timedelta(minutes=9))) == "updated"
    assert repo.save_coverage(CoverageInterval("okx", "liquidations", "SWAP", "okx_ws", T0, T0 + timedelta(minutes=7))) == "unchanged"
    closed = CoverageInterval("okx", "liquidations", "SWAP", "okx_ws", T0, T0 + timedelta(minutes=10),
                              ended_at=T0 + timedelta(minutes=10), end_reason="disconnect")
    assert repo.save_coverage(closed) == "updated"
    assert repo.save_coverage(CoverageInterval("okx", "liquidations", "SWAP", "okx_ws", T0, T0 + H)) == "unchanged"
    [got] = repo.coverage(exchange="okx", dataset="liquidations", scope="SWAP", start=T0, end=T0 + H, as_of=T0 + H)
    assert got.covered_until == T0 + timedelta(minutes=10) and got.end_reason == "disconnect"
    assert repo.coverage(exchange="okx", dataset="liquidations", scope="SWAP", start=T0, end=T0 + H,
                         as_of=T0 - timedelta(minutes=1)) == []  # not started yet at as_of


# ------------------------------------------------------------------ freshness


def test_freshness_statuses():
    as_of = T0 + H
    ok = assess(as_of=as_of, max_age_seconds=900, latest_event_time=as_of - timedelta(minutes=5))
    assert ok.status is FreshnessStatus.OK and ok.age_seconds == 300
    stale = assess(as_of=as_of, max_age_seconds=900, latest_event_time=as_of - timedelta(minutes=20))
    assert stale.status is FreshnessStatus.STALE
    none = assess(as_of=as_of, max_age_seconds=900, latest_event_time=None)
    assert none.status is FreshnessStatus.NO_DATA and none.age_seconds is None  # never 0
    unsupported = assess(as_of=as_of, max_age_seconds=900, supported=False, latest_event_time=as_of)
    assert unsupported.status is FreshnessStatus.UNSUPPORTED
    partial = assess(as_of=as_of, max_age_seconds=900, latest_event_time=as_of, coverage=0.5, min_coverage=0.9)
    assert partial.status is FreshnessStatus.PARTIAL and "50.0%" in partial.reason
    unknown_cov = assess(as_of=as_of, max_age_seconds=900, latest_event_time=as_of, min_coverage=0.9)
    assert unknown_cov.status is FreshnessStatus.PARTIAL  # unknown coverage is not full coverage
    items = assess(as_of=as_of, max_age_seconds=900, latest_event_time=as_of, expected_items=3, present_items=2)
    assert items.status is FreshnessStatus.PARTIAL


def test_freshness_refuses_lookahead():
    with pytest.raises(LookaheadError):
        assess(as_of=T0, max_age_seconds=900, latest_event_time=T0 - timedelta(minutes=1), latest_available_at=T0 + H)
    with pytest.raises(LookaheadError):
        assess(as_of=T0, max_age_seconds=900, latest_event_time=T0 + timedelta(seconds=1))


def test_coverage_fraction_merges_overlaps_and_never_extends_past_last_seen_or_as_of():
    mk = lambda a, b, end=None: CoverageInterval("okx", "liquidations", "SWAP", "ws", T0 + timedelta(minutes=a),
                                                 T0 + timedelta(minutes=b), ended_at=end)
    ivs = [mk(0, 20, T0 + timedelta(minutes=20)), mk(10, 30, T0 + timedelta(minutes=30)), mk(40, 45)]  # last one open
    assert coverage_fraction(ivs, T0, T0 + H, as_of=T0 + H) == pytest.approx(35 / 60)
    assert coverage_fraction(ivs, T0, T0 + H, as_of=T0 + timedelta(minutes=15)) == pytest.approx(1.0)
    assert coverage_fraction([], T0, T0 + H, as_of=T0 + H) == 0.0


def test_freshness_thresholds_are_per_metric_and_configurable():
    s = Settings(_env_file=None, derivatives_freshness_funding_seconds=600)
    assert max_age_seconds(s, Metric.FUNDING) == 600
    assert max_age_seconds(s, "open_interest") == s.derivatives_freshness_open_interest_seconds
    assert {max_age_seconds(s, m) for m in Metric} == {600, 900, 7200, 300}


# ------------------------------------------------------------------ settings


def test_derivatives_defaults_are_safe():
    s = Settings(_env_file=None)
    assert s.derivatives_enabled is False and s.derivatives_exchange == "okx"
    assert s.derivatives_long_short_symbols == [] and s.derivatives_retention_days == 0  # keep all history
    assert not any("key" in name or "secret" in name for name in s.model_dump() if name.startswith("derivatives_"))


def test_derivatives_env_overrides(monkeypatch):
    monkeypatch.setenv("AFA_DERIVATIVES_ENABLED", "true")
    monkeypatch.setenv("AFA_DERIVATIVES_LONG_SHORT_SYMBOLS", "btc-usdt-swap, ETH-USDT-SWAP")
    monkeypatch.setenv("AFA_DERIVATIVES_FRESHNESS_LONG_SHORT_SECONDS", "3600")
    s = Settings(_env_file=None)
    assert s.derivatives_enabled and s.derivatives_long_short_symbols == ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]
    assert s.derivatives_freshness_long_short_seconds == 3600


@pytest.mark.parametrize("kw", [
    {"derivatives_exchange": "binance_usdm"}, {"derivatives_max_symbols": 0}, {"derivatives_max_symbols": 501},
    {"derivatives_long_short_max_symbols": 301}, {"derivatives_max_symbols": 10, "derivatives_long_short_max_symbols": 20},
    {"derivatives_long_short_symbols": ["BTCUSDT"]}, {"derivatives_long_short_symbols": ["bad symbol"]},
    {"derivatives_long_short_symbols": [f"S{i}-USDT-SWAP" for i in range(51)]},
    {"derivatives_history_max_days": 0}, {"derivatives_backfill_max_requests": -1},
    {"derivatives_request_budget_per_cycle": 0}, {"derivatives_batch_size": 5001}, {"derivatives_cooldown_seconds": -1},
    {"derivatives_job_timeout_seconds": float("inf")}, {"derivatives_job_timeout_seconds": 0},
    {"derivatives_max_consecutive_failures": 0}, {"derivatives_freshness_funding_seconds": 10},
    {"derivatives_freshness_long_short_seconds": 10}, {"derivatives_liquidations_min_coverage": 1.5},
    {"derivatives_liquidations_min_coverage": float("nan")}, {"derivatives_snapshot_min_interval_seconds": 1},
    {"derivatives_retention_days": -1},
])
def test_invalid_derivatives_settings(kw):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **kw)


# ------------------------------------------------------------------ registry and migration


def test_dataset_registry_matches_the_tables():
    for ds in DATASETS.values():
        table = ds.model.__table__
        unique = {tuple(c.name for c in uc.columns) for uc in table.constraints if uc.__class__.__name__ == "UniqueConstraint"}
        assert ds.key in unique, ds.name
        assert set(ds.filters) <= set(table.columns.keys())
        assert set(ds.units) <= set(table.columns.keys())


def test_migration_0005_upgrade_and_downgrade_on_an_isolated_sqlite_file(tmp_path):
    url = f"sqlite:///{tmp_path / 'm.db'}"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.attributes["sqlalchemy_url"] = url
    command.upgrade(cfg, "0004")
    before = set(inspect(create_engine(url)).get_table_names())
    command.upgrade(cfg, "0005")
    tables = set(inspect(create_engine(url)).get_table_names())
    new = {"derivative_funding_rates", "derivative_open_interest", "derivative_long_short_ratios",
           "derivative_liquidations", "derivative_coverage_intervals"}
    assert tables - before == new and before <= tables  # only new tables; existing ones untouched
    command.downgrade(cfg, "0004")
    assert set(inspect(create_engine(url)).get_table_names()) == before
