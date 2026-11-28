"""Regression tests for the Stage 7.0 audit findings F1-F10 and F12 (synthetic data, no network)."""

import math
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, func, insert, select, text
from sqlalchemy.orm import Session

from app.config.settings import Settings
from app.database import models as dbm
from app.database.types import ExactDecimal, fit_decimal
from app.derivatives.freshness import FreshnessStatus, assess, coverage_fraction
from app.derivatives.models import (
    CoverageInterval,
    FundingRateRecord,
    LongShortRatioRecord,
    OpenInterestRecord,
    Timing,
    TimingError,
    finality_grace,
)
from app.derivatives.repository import ORDER_COLUMNS, DerivativesRepository, Knowledge
from app.derivatives.schemas import DATASETS
from app.derivatives.units import (
    ContractSize,
    UnitError,
    coin,
    coin_to_notional,
    contracts,
    contracts_to_size_ccy,
    exact,
    fraction,
    fraction_to_percent,
    price,
    ratio,
)

T0 = datetime(2026, 11, 28, 8, 0, tzinfo=UTC)
H, M = timedelta(hours=1), timedelta(minutes=1)
GRACE = timedelta(minutes=5)
SNAP = {"source": "snap", "period_seconds": 0}
BUCKET = {"source": "rubik", "period_seconds": 3600}
Q = dict(exchange="okx", symbol="BTC-USDT-SWAP")


def point(t, recv, v="1", source="snap"):
    return OpenInterestRecord("okx", "BTC-USDT-SWAP", source, Timing(event_time=t, available_at=t, received_at=recv),
                              oi_contracts=contracts(v))


def bucket(start, recv, v):
    return OpenInterestRecord("okx", "BTC-USDT-SWAP", "rubik", Timing.interval(start, start + H, recv, finality_grace=GRACE),
                              oi_contracts=contracts(v))


def count(engine):
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(dbm.DerivativeOpenInterest))


# ------------------------------------------------------------------ F1


def test_f1_received_mode_never_returns_values_not_yet_available(engine):
    """Exchange clock 4 min ahead: received_at = 08:00, event/available = 08:04 (within skew tolerance)."""
    repo = DerivativesRepository(engine)
    repo.save([point(T0 + 4 * M, T0, "7")])
    for knowledge in Knowledge:
        assert repo.query("open_interest", as_of=T0, knowledge=knowledge, filters=SNAP, **Q) == []
        assert repo.query("open_interest", as_of=T0 + 3 * M, knowledge=knowledge, filters=SNAP, **Q) == []
        [row] = repo.query("open_interest", as_of=T0 + 4 * M, knowledge=knowledge, filters=SNAP, **Q)
        assert row.oi_contracts == Decimal("7")


# ------------------------------------------------------------------ F2


class RacyRepository(DerivativesRepository):
    """Another writer stores a PROVISIONAL version of the same key between our check and our write."""

    def __init__(self, engine, intruder):
        super().__init__(engine)
        self._intruder = intruder

    def _upsert(self, ds, rows):
        if self._intruder is not None:
            intruder, self._intruder = self._intruder, None
            assert DerivativesRepository(self._engine).save([intruder]).inserted == 1
        return super()._upsert(ds, rows)


def test_f2_final_version_wins_a_race_with_a_provisional_writer(stream_engine):
    repo = RacyRepository(stream_engine, intruder=bucket(T0, T0 + 10 * M, "100"))
    res = repo.save([bucket(T0, T0 + H + GRACE, "120")])  # our FINAL version
    assert res.inserted + res.updated == 1 and res.skipped_duplicates == res.skipped_stale == res.conflicts == 0
    [row] = DerivativesRepository(stream_engine).query("open_interest", as_of=T0 + 3 * H, filters=BUCKET, **Q)
    assert row.is_final and row.oi_contracts == Decimal("120")


def test_f2_a_final_row_is_never_overwritten_by_the_upsert(stream_engine):
    repo = DerivativesRepository(stream_engine)
    repo.save([bucket(T0, T0 + H + GRACE, "120")])
    racy = RacyRepository(stream_engine, intruder=None)
    other_final = bucket(T0, T0 + 2 * H, "130")
    assert racy.save([other_final]).conflicts == 1
    [row] = repo.query("open_interest", as_of=T0 + 3 * H, filters=BUCKET, **Q)
    assert row.oi_contracts == Decimal("120")


# ------------------------------------------------------------------ F3


def test_f3_invalid_value_in_the_last_record_writes_nothing(engine):
    repo = DerivativesRepository(engine, batch_size=2)
    batch = [point(T0 + i * M, T0 + i * M) for i in range(4)] + [point(T0 + 9 * M, T0 + 9 * M, "0.0000000000000000001")]
    with pytest.raises(ValueError, match="does not fit"):
        repo.save(batch)
    assert count(engine) == 0


def test_f3_database_error_in_a_later_chunk_rolls_back_the_whole_call(engine):
    class FailsOnThirdChunk(DerivativesRepository):
        calls = 0

        def _upsert(self, ds, rows):
            FailsOnThirdChunk.calls += 1
            if FailsOnThirdChunk.calls == 3:
                raise RuntimeError("database failure in chunk 3")
            return super()._upsert(ds, rows)

    with pytest.raises(RuntimeError):
        FailsOnThirdChunk(engine, batch_size=2).save([point(T0 + i * M, T0 + i * M) for i in range(5)])
    assert count(engine) == 0  # chunks 1 and 2 were rolled back too


def test_f3_large_batch_is_saved_completely(engine):
    res = DerivativesRepository(engine, batch_size=500).save([point(T0 + i * timedelta(seconds=1), T0 + H) for i in range(2500)])
    assert res.inserted == 2500 and count(engine) == 2500


# ------------------------------------------------------------------ F4


@pytest.mark.parametrize("received, final", [
    (T0 + H, False),  # exactly period_end
    (T0 + H + GRACE - timedelta(microseconds=1), False),
    (T0 + H + GRACE, True),
    (T0 + 3 * H, True),
])
def test_f4_finality_needs_the_grace_period(received, final):
    t = Timing.interval(T0, T0 + H, received, finality_grace=GRACE)
    assert t.is_final is final
    assert t.available_at == (T0 + H if final else received)


@pytest.mark.parametrize("kw", [
    dict(period_start=T0, period_end=T0 + H, received_at=T0 - M, finality_grace=GRACE),  # received before start
    dict(period_start=T0 + H, period_end=T0, received_at=T0 + 2 * H, finality_grace=GRACE),  # reversed
    dict(period_start=datetime(2026, 11, 28), period_end=T0 + H, received_at=T0 + 2 * H, finality_grace=GRACE),  # naive
    dict(period_start=T0, period_end=T0 + H, received_at=T0 + 2 * H, finality_grace=timedelta(0)),
    dict(period_start=T0, period_end=T0 + H, received_at=T0 + 2 * H, finality_grace=300),  # not a timedelta
])
def test_f4_invalid_interval_timing(kw):
    with pytest.raises(TimingError):
        Timing.interval(**kw)


def test_f4_grace_is_configurable_with_a_safe_default():
    assert finality_grace(Settings(_env_file=None)) == timedelta(seconds=300)
    assert finality_grace(Settings(_env_file=None, derivatives_interval_finality_grace_seconds=60)) == timedelta(seconds=60)
    for bad in (0, -1, 86401):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, derivatives_interval_finality_grace_seconds=bad)


# ------------------------------------------------------------------ F5


def _sqlite_table():
    eng = create_engine("sqlite://")
    t = Table("t", MetaData(), Column("id", Integer, primary_key=True), Column("v", ExactDecimal(38, 18)))
    t.create(eng)
    return eng, t


@pytest.mark.parametrize("value", ["-12345678901234567890.123456789012345678", "99999999999999999999.999999999999999999",
                                   "0.000000000000000001", "-0.10", "100.000"])
def test_f5_full_precision_values_round_trip_exactly(value):
    eng, t = _sqlite_table()
    with eng.begin() as c:
        c.execute(insert(t).values(id=1, v=Decimal(value)))
        got = c.execute(select(t.c.v)).scalar()
    assert got == Decimal(value)


@pytest.mark.parametrize("value", ["1.0000000000000000000000000000001", "0.1234567890123456789",
                                   "123456789012345678901", "1E-19"])
def test_f5_values_that_do_not_fit_are_rejected_on_every_backend(value):
    from sqlalchemy.dialects import postgresql, sqlite

    for dialect in (postgresql.dialect(), sqlite.dialect()):
        with pytest.raises(ValueError, match="does not fit"):
            ExactDecimal(38, 18).process_bind_param(Decimal(value), dialect)


def test_f5_canonicalisation_never_changes_the_value_even_with_a_tiny_context():
    v = Decimal("-12345678901234567890.123456789012345678")
    with localcontext() as ctx:
        ctx.prec = 5  # a hostile global context must not matter
        assert fit_decimal(v, 38, 18) == v
        assert fit_decimal(Decimal("1.2300"), 38, 18).as_tuple() == Decimal("1.23").as_tuple()
        assert fit_decimal(Decimal("-0.000"), 38, 18) == 0


# ------------------------------------------------------------------ F6


def test_f6_exact_conversions_keep_every_digit():
    amount = coin("1234567890.123456789012", "BTC")
    px = price("98765.43210987654", "USDT", "BTC")
    with localcontext() as ctx:
        ctx.prec = 200
        expected = Decimal("1234567890.123456789012") * Decimal("98765.43210987654")
        expected_coin = Decimal("98765432109876.5432109") * Decimal("0.0001234567891234567891") * Decimal("1.000000001")
    assert coin_to_notional(amount, px).value == expected
    size = ContractSize(Decimal("0.0001234567891234567891"), Decimal("1.000000001"), "BTC")
    assert contracts_to_size_ccy(contracts("98765432109876.5432109"), size).value == expected_coin
    big = coin("12345678901234567890.123456789012345678", "BTC")
    assert (big + big).value == Decimal("24691357802469135780.246913578024691356")
    assert fraction_to_percent(fraction("0.123456789012345678901234567890123")).value == Decimal(
        "12.3456789012345678901234567890123")


def test_f6_inexact_results_raise_instead_of_rounding():
    with pytest.raises(UnitError, match="exactly"):
        exact(lambda: Decimal(1) / Decimal(3))


# ------------------------------------------------------------------ F7


def test_f7_late_provisional_after_final_is_a_stale_skip_not_a_conflict(engine, caplog):
    repo = DerivativesRepository(engine)
    repo.save([bucket(T0, T0 + H + GRACE, "120")])
    with caplog.at_level("WARNING"):
        res = repo.save([bucket(T0, T0 + 30 * M, "110")])
    assert res.skipped_stale == 1 and res.conflicts == 0
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    [row] = repo.query("open_interest", as_of=T0 + 3 * H, filters=BUCKET, **Q)
    assert row.oi_contracts == Decimal("120")


# ------------------------------------------------------------------ F8


@pytest.mark.parametrize("dataset, partial", [
    ("funding", {}), ("open_interest", {}), ("open_interest", {"source": "snap"}),
    ("open_interest", {"period_seconds": 0}), ("long_short", {"metric": "accounts"}),
    ("long_short", {"metric": "accounts", "scope": "instrument"}),
    ("long_short", {"metric": "accounts", "scope": "instrument", "period_seconds": 86400}),  # source missing (7.3)
])
def test_f8_ambiguous_reads_require_discriminating_filters(engine, dataset, partial):
    repo = DerivativesRepository(engine)
    with pytest.raises(ValueError, match="ambiguous"):
        repo.latest(dataset, as_of=T0, filters=partial, **Q)
    with pytest.raises(ValueError, match="ambiguous"):
        repo.query(dataset, as_of=T0, filters=partial, **Q)


def test_f8_filtered_reads_return_the_requested_measurement(engine):
    repo = DerivativesRepository(engine)
    repo.save([FundingRateRecord("okx", "BTC-USDT-SWAP", "s", Timing.point(T0, T0 + M), kind="settled",
                                 funding_time=T0, rate=fraction("0.0001"))])
    repo.save([FundingRateRecord("okx", "BTC-USDT-SWAP", "s", Timing.point(T0 + 2 * H, T0 + 2 * H), kind="estimate",
                                 funding_time=T0 + 8 * H, rate=fraction("0.0009"))])
    assert repo.latest("funding", as_of=T0 + 3 * H, filters={"kind": "settled"}, **Q).rate == Decimal("0.0001")
    assert repo.latest("funding", as_of=T0 + 3 * H, filters={"kind": "estimate"}, **Q).rate == Decimal("0.0009")
    tm = Timing.interval(T0, T0 + H, T0 + 2 * H, finality_grace=GRACE)
    repo.save([LongShortRatioRecord("okx", "BTC-USDT-SWAP", "s", tm, metric=m, ratio=ratio(v))
               for m, v in (("accounts", "2.7"), ("top_trader_positions", "0.9"))])
    got = repo.latest("long_short", as_of=T0 + 3 * H, filters={"metric": "accounts", "scope": "instrument",
                                                               "source": "s", "period_seconds": 3600}, **Q)
    assert got.ratio == Decimal("2.7")
    repo.save([point(T0, T0, "1", "snap"), point(T0, T0, "2", "ws")])
    assert repo.latest("open_interest", as_of=T0, filters={"source": "ws", "period_seconds": 0}, **Q).oi_contracts == 2
    assert all(DATASETS[n].required_filters for n in ("funding", "open_interest", "long_short"))


# ------------------------------------------------------------------ F9


def test_f9_coverage_never_reveals_what_happened_after_as_of(engine):
    repo = DerivativesRepository(engine)
    repo.save_coverage(CoverageInterval("okx", "liquidations", "SWAP", "ws", T0, T0 + 50 * M,
                                        ended_at=T0 + 50 * M, end_reason="disconnect"))
    [iv] = repo.coverage(exchange="okx", dataset="liquidations", scope="SWAP", start=T0, end=T0 + H, as_of=T0 + 10 * M)
    assert iv.ended_at is None and iv.end_reason is None and iv.last_seen_at == T0 + 10 * M
    assert coverage_fraction([iv], T0, T0 + H, as_of=T0 + 10 * M) == pytest.approx(1.0)
    [later] = repo.coverage(exchange="okx", dataset="liquidations", scope="SWAP", start=T0, end=T0 + H, as_of=T0 + H)
    assert later.ended_at == T0 + 50 * M and later.end_reason == "disconnect"
    assert coverage_fraction([later], T0, T0 + H, as_of=T0 + H) == pytest.approx(50 / 60)


# ------------------------------------------------------------------ F10


@pytest.mark.parametrize("kw", [
    dict(max_age_seconds=float("nan")), dict(max_age_seconds=float("inf")), dict(max_age_seconds=-1),
    dict(max_age_seconds=True), dict(max_age_seconds=900, coverage=float("nan")),
    dict(max_age_seconds=900, coverage=1.5), dict(max_age_seconds=900, coverage=-0.1),
    dict(max_age_seconds=900, coverage=0.5, min_coverage=float("inf")), dict(max_age_seconds=900, min_coverage=1.5),
    dict(max_age_seconds=900, min_coverage=float("nan")), dict(max_age_seconds=900, expected_items=-1),
])
def test_f10_invalid_freshness_arguments_are_rejected(kw):
    with pytest.raises(ValueError):
        assess(as_of=T0, latest_event_time=T0 - timedelta(days=30), **kw)


def test_f10_valid_edges():
    assert assess(as_of=T0, max_age_seconds=0, latest_event_time=T0).status is FreshnessStatus.OK
    assert assess(as_of=T0, max_age_seconds=0, latest_event_time=T0 - M).status is FreshnessStatus.STALE
    assert assess(as_of=T0, max_age_seconds=900, latest_event_time=T0, coverage=0.0, min_coverage=0.0).status \
        is FreshnessStatus.OK
    assert math.isfinite(assess(as_of=T0, max_age_seconds=900, latest_event_time=T0).max_age_seconds)


# ------------------------------------------------------------------ F11 / F12


def test_f11_retention_is_reserved_and_only_zero_is_accepted():
    assert Settings(_env_file=None).derivatives_retention_days == 0
    with pytest.raises(ValidationError, match="reserved"):
        Settings(_env_file=None, derivatives_retention_days=30)


def test_f12_reads_never_order_by_numeric_columns():
    numeric = {c.name for ds in DATASETS.values() for c in ds.model.__table__.columns if isinstance(c.type, ExactDecimal)}
    assert set(ORDER_COLUMNS).isdisjoint(numeric)
    src = Path("app/derivatives/repository.py").read_text()
    for col in numeric:
        assert not re.search(rf"order_by\([^)]*\b{col}\b", src), col


def test_f12_sqlite_text_ordering_is_not_numeric_documented_hazard():
    eng, t = _sqlite_table()
    with eng.begin() as c:
        for i, v in enumerate(("10", "9", "-1")):
            c.execute(insert(t).values(id=i, v=Decimal(v)))
        lexicographic = [r[0] for r in c.execute(text("SELECT v FROM t ORDER BY v"))]
    assert lexicographic == ["-1", "10", "9"]  # NOT numeric: never sort ExactDecimal columns in SQL
