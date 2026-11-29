"""Stage 7.5-B.3: liquidation windows over 1h/4h/24h. Pure unit tests; SYNTHETIC rows plus the recorded OKX
fixture; no network, no DB."""

import json
import random
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.derivatives.horizon_change import ChangeStatus as S
from app.derivatives.liquidation_windows import (
    COVERAGE_CAVEAT,
    NOTIONAL_LABEL,
    SAMPLE_CAVEAT,
    liquidation_windows,
)
from app.derivatives.liquidations import liquidation_record
from app.derivatives.liquidations_analytics import LIMITATIONS
from app.derivatives.models import CoverageInterval, TimingError
from app.market_data.models import ContractInfo
from app.market_data.okx_liquidations import parse_frame

H = timedelta(hours=1)
M = timedelta(minutes=1)
AS_OF = datetime(2026, 11, 3, 12, tzinfo=UTC)
SYM = "BTC-USDT-SWAP"
SRC = "okx_ws_liquidation_orders"


@dataclass
class Row:
    event_time: datetime
    liquidated_side: str
    size_contracts: object
    bankruptcy_price: object = Decimal(60000)
    size_coin: object = None
    size_coin_ccy: object = None
    available_at: datetime | None = None
    received_at: datetime | None = None
    exchange: str = "okx"
    symbol: str = SYM
    source: str = SRC
    is_final: bool = True
    price_ccy: object = "USDT"
    pos_side: object = None
    order_side: object = None
    contract_value: object = Decimal("0.01")
    contract_value_ccy: object = "BTC"
    bankruptcy_loss: object = Decimal(0)

    def __post_init__(self):
        self.available_at = self.available_at or self.event_time
        self.received_at = self.received_at or self.available_at


def D(x):
    return Decimal(str(x))


def liq(before, side, contracts, px="60000", *, coin="auto", **kw):
    """A liquidation ``before`` (timedelta) before AS_OF; coin size = contracts x 0.01 BTC unless given."""
    size = D(contracts)
    coin_size = size * D("0.01") if coin == "auto" else (None if coin is None else D(coin))
    kw.setdefault("size_coin_ccy", None if coin_size is None else "BTC")
    return Row(AS_OF - before, side, size, D(px), coin_size, **kw)


def iv(start, last_seen, ended=None, reason=None, **kw):
    fields = {"exchange": "okx", "dataset": "liquidations", "scope": "SWAP", "source": SRC, **kw}
    return CoverageInterval(fields["exchange"], fields["dataset"], fields["scope"], fields["source"], start, last_seen,
                            ended, reason)


FULL = [iv(AS_OF - 30 * H, AS_OF)]  # listening for the whole 24 h and still open


def lw(rows, intervals=None, **kw):
    kw.setdefault("exchange", "okx")
    kw.setdefault("symbol", SYM)
    kw.setdefault("as_of", AS_OF)
    kw.setdefault("max_silence_seconds", 300)
    kw.setdefault("min_coverage", 0.9)
    return liquidation_windows(rows, FULL if intervals is None else intervals, **kw)


def ROWS():
    return [liq(10 * M, "long", "3", "60000"), liq(50 * M, "short", "2", "60500"),  # inside 1h
            liq(2 * H, "long", "1.5", "61000"), liq(3 * H + 59 * M, "short", "4", "61500"),  # inside 4h
            liq(10 * H, "long", "7", "59000"), liq(23 * H, "short", "0.5", "58000")]  # inside 24h


def exact_notional(rows):
    return sum((Fraction(str(r.size_coin)) * Fraction(str(r.bankruptcy_price)) for r in rows), Fraction(0))


# ------------------------------------------------------------------ exact metrics


def test_counts_contracts_coin_and_notional_are_exact_per_side_and_horizon():
    rows = ROWS()
    r = lw(rows)
    assert list(r) == ["1h", "4h", "24h"] and all(x.status is S.OK and x.reason is None for x in r.values())
    for name, hours in (("1h", 1), ("4h", 4), ("24h", 24)):
        x = r[name]
        inside = [row for row in rows if AS_OF - hours * H <= row.event_time < AS_OF]
        assert (x.window_start, x.window_end) == (AS_OF - hours * H, AS_OF)
        for side, agg in (("long", x.long), ("short", x.short), (None, x.total)):
            mine = [row for row in inside if side is None or row.liquidated_side == side]
            assert agg.events == len(mine)
            assert agg.contracts == sum((row.size_contracts for row in mine), Decimal(0))
            assert agg.coin == sum((row.size_coin for row in mine), Decimal(0)) and agg.coin_currency in ("BTC", None)
            assert Fraction(str(agg.estimated_notional_at_bankruptcy_price)) == exact_notional(mine)
            assert agg.notional_currency == "USDT" and agg.notional_reason is None and agg.coin_reason is None
    one = r["1h"]
    assert (one.long.events, one.short.events, one.total.contracts) == (1, 1, D(5))
    assert one.long.estimated_notional_at_bankruptcy_price == D("1800") and one.short.coin == D("0.02")


def test_distribution_uses_exact_totals_and_handles_zero_denominators():
    x = lw(ROWS())["4h"]  # long: 3 + 1.5 contracts, short: 2 + 4
    assert x.distribution["events"] == {"long": D("0.5"), "short": D("0.5"), "reason": None}
    assert x.distribution["contracts"]["long"] == rounded_share("4.5", "10.5")  # exact total, 50 digits
    assert x.distribution["contracts"]["short"] == rounded_share("6", "10.5")
    assert abs(x.distribution["contracts"]["long"] + x.distribution["contracts"]["short"] - 1) < Decimal("1e-45")
    only_long = lw([liq(5 * M, "long", "2")])["1h"]
    assert only_long.distribution["events"] == {"long": 1, "short": 0, "reason": None}
    none = lw([])["1h"]
    for measure in ("events", "contracts", "coin", "estimated_notional_at_bankruptcy_price"):
        assert none.distribution[measure]["long"] is None and "zero denominator" in none.distribution[measure]["reason"]


def test_decimal_sums_are_exact_beyond_the_default_28_digit_context():
    big, tiny = D("12345678901234567890.123456789012345678"), D("0.000000000000000001")  # fit NUMERIC(38, 18)
    x = lw([liq(5 * M, "long", big, coin=None), liq(6 * M, "long", tiny, coin=None)])["1h"]
    assert x.long.contracts == D("12345678901234567890.123456789012345679")  # Python's sum() would round this
    assert x.long.contracts != sum((big, tiny), Decimal(0))


# ------------------------------------------------------------------ windows, as_of and look-ahead


def test_window_is_half_open_by_event_time():
    rows = [liq(H, "long", "1"), liq(timedelta(0), "long", "2"), liq(H + timedelta(microseconds=1), "short", "4")]
    r = lw(rows)
    assert r["1h"].total.contracts == 1  # as_of - 1h included, as_of itself excluded
    assert r["4h"].total.contracts == 5  # the event just before as_of - 1h belongs to the 4h window


def test_rows_not_yet_available_at_as_of_are_ignored_and_not_even_counted():
    base = ROWS()
    late = liq(20 * M, "short", "9", available_at=AS_OF + timedelta(seconds=1))  # happened in the window, known later
    future = liq(-5 * M, "long", "9")  # event after as_of
    with_future = lw(base + [late, future])
    assert {k: v.as_dict() for k, v in with_future.items()} == {k: v.as_dict() for k, v in lw(base).items()}
    assert with_future["1h"].excluded == {}  # no count that would reveal what was learned after as_of


def test_available_exactly_at_as_of_is_visible_and_late_deliveries_are_counted():
    x = lw([liq(30 * M, "long", "1", available_at=AS_OF), liq(40 * M, "short", "1", available_at=AS_OF - 10 * M)])["1h"]
    assert x.total.events == 2 and x.coverage["late_events"] == 2  # both delivered more than 60 s after their time
    on_time = lw([liq(30 * M, "long", "1", available_at=AS_OF - 30 * M + timedelta(seconds=60))])["1h"]
    assert on_time.coverage["late_events"] == 0


def test_provisional_rows_not_yet_available_have_no_effect_at_all():
    """F1: a row with available_at > as_of must not change ANY output - not even the exclusion counters."""
    base = {k: v.as_dict() for k, v in lw(ROWS()).items()}
    future_provisional = [liq(20 * M, "long", "9", is_final=False, available_at=AS_OF + timedelta(seconds=1)),
                          liq(-5 * M, "short", "4", is_final=False)]  # happened (or arrived) after as_of
    r = lw(ROWS() + future_provisional)
    assert {k: v.as_dict() for k, v in r.items()} == base
    assert all(x.excluded == {} for x in r.values())
    known = lw(ROWS() + [liq(20 * M, "long", "9", is_final=False)])  # provisional but known at as_of: still counted
    assert all(x.excluded == {"rows_not_final": 1} for x in known.values())
    assert known["1h"].total.events == 2 and known["1h"].total.contracts == 5


def test_not_final_rows_are_excluded_and_counted():
    rows = ROWS() + [liq(5 * M, "long", "8", is_final=False)]
    x = lw(rows)["1h"]
    assert x.total.events == 2 and x.excluded == {"rows_not_final": 1}


def test_naive_and_non_utc_as_of():
    assert lw(ROWS(), as_of=AS_OF.astimezone(timezone(timedelta(hours=8)))) == lw(ROWS())
    with pytest.raises(TimingError):
        lw(ROWS(), as_of=datetime(2026, 11, 3, 12))  # noqa: DTZ001 - naive on purpose


# ------------------------------------------------------------------ coverage, liveness and statuses


def test_no_events_with_full_coverage_is_ok_with_observed_zeros():
    x = lw([])["24h"]
    assert x.status is S.OK and x.total.events == 0 and x.total.contracts == 0 and x.total.coin == 0
    assert x.total.estimated_notional_at_bankruptcy_price == 0 and x.coverage["fully_covered"] is True


def test_no_events_and_no_coverage_is_no_data_without_numbers():
    r = lw([], [])
    assert all(x.status is S.NO_DATA and x.total is None and x.distribution is None and x.coverage is None
               and "nothing is known" in x.reason for x in r.values())


def test_partial_coverage_keeps_observed_values_and_says_they_are_incomplete():
    half = [iv(AS_OF - 30 * M, AS_OF)]
    x = lw(ROWS(), half)["1h"]
    assert x.status is S.INSUFFICIENT_HISTORY and "50.0%" in x.reason and "incomplete" in x.reason
    assert x.total.events == 2 and x.total.contracts == 5  # D3: observed values are not discarded
    assert x.coverage["fraction"] == 0.5 and x.coverage["fully_covered"] is False
    assert x.coverage["gaps"] == [{"start": AS_OF - H, "end": AS_OF - 30 * M, "seconds": 1800.0}]
    assert x.coverage["events_outside_coverage"] == 1  # the event at -50 min fell into the gap


def test_events_without_any_known_coverage_are_insufficient_not_no_data():
    x = lw(ROWS(), [])["1h"]
    assert x.status is S.INSUFFICIENT_HISTORY and "no coverage of the stream is known" in x.reason
    assert x.total.events == 2 and x.coverage["fraction"] == 0 and x.coverage["events_outside_coverage"] == 2


def test_silent_stream_is_stale_but_keeps_observed_values():
    died = [iv(AS_OF - 30 * H, AS_OF - 2 * H, AS_OF - 2 * H, "disconnected")]
    r = lw([liq(3 * H, "long", "1")], died)
    four = r["4h"]
    assert four.status is S.STALE and "silent" in four.reason and four.total.events == 1
    assert four.coverage["stream_silence_seconds"] == 7200 and four.coverage["end_reasons"] == {"disconnected": 1}
    assert r["1h"].status is S.NO_DATA  # no event and no coverage in the last hour
    assert lw([], [iv(AS_OF - 30 * H, AS_OF - timedelta(seconds=300))])["1h"].status is S.OK  # silence == limit


def test_coverage_is_used_only_as_known_at_as_of():
    raw = [iv(AS_OF - 30 * H, AS_OF + 3 * H, AS_OF + 3 * H, "stopped"),  # learned after as_of: still open at as_of
           iv(AS_OF + H, AS_OF + 2 * H)]  # starts after as_of: unknown at as_of
    capped = [iv(AS_OF - 30 * H, AS_OF)]
    assert {k: v.as_dict() for k, v in lw(ROWS(), raw).items()} == {k: v.as_dict() for k, v in lw(ROWS(), capped).items()}
    c = lw(ROWS(), raw)["24h"].coverage
    assert c["open_session"] is True and c["end_reasons"] == {} and c["sessions"] == 1 and c["stream_last_seen"] == AS_OF


def test_gaps_sessions_and_scope_are_reported():
    two = [iv(AS_OF - 24 * H, AS_OF - 10 * H, AS_OF - 10 * H, "disconnected"), iv(AS_OF - 9 * H, AS_OF)]
    c = lw(ROWS(), two)["24h"].coverage
    assert c["sessions"] == 2 and c["reconnects"] == 1 and c["gap_count"] == 1
    assert c["gaps"] == [{"start": AS_OF - 10 * H, "end": AS_OF - 9 * H, "seconds": 3600.0}]
    assert c["fraction"] == 23 / 24 and "stream-wide" in c["scope"]


# ------------------------------------------------------------------ duplicates and conflicts (D7)


def test_identical_redeliveries_count_once():
    first = liq(10 * M, "long", "3")
    again = replace(first, received_at=AS_OF - 2 * M, available_at=AS_OF - 2 * M, source="another_feed")
    x = lw([first, again, liq(20 * M, "short", "1")])["1h"]
    assert x.status is S.OK and x.long.events == 1 and x.long.contracts == 3 and x.duplicates_merged == 1
    assert x.coverage["late_events"] == 0  # the FIRST delivery counts (on time)


def test_numerically_equal_values_are_not_a_conflict():
    a = liq(10 * M, "long", "3")
    b = replace(a, size_coin=D("0.030"), received_at=AS_OF - 5 * M)
    assert lw([a, b])["1h"].duplicates_merged == 1


@pytest.mark.parametrize("field,value", [("size_coin", D("0.04")), ("bankruptcy_loss", D("5")), ("pos_side", "long"),
                                         ("price_ccy", "USDC"), ("contract_value", D("0.1"))])
def test_same_key_with_different_values_is_invalid_and_never_resolved(field, value):
    a = liq(2 * H, "long", "3")
    b = replace(a, **{field: value})
    r1, r2 = lw(ROWS() + [a, b]), lw([b, a] + ROWS())
    assert r1["1h"].status is S.OK  # the conflict is outside the 1h window
    assert r1["4h"].status is S.INVALID and r1["24h"].status is S.INVALID and "none is chosen" in r1["4h"].reason
    assert r1["4h"].total is None and r1 == r2


# ------------------------------------------------------------------ coin size and notional (D4, requirement 5)


def test_missing_coin_size_is_unavailable_never_zero():
    rows = [liq(10 * M, "long", "3", coin=None), liq(20 * M, "long", "1"), liq(30 * M, "short", "2")]
    x = lw(rows)["1h"]
    assert x.long.coin is None and "1 of 2 events have no coin size" in x.long.coin_reason and x.long.events_without_coin_size == 1
    assert x.long.estimated_notional_at_bankruptcy_price is None and x.long.events_without_verified_notional == 1
    assert x.long.contracts == 4 and x.short.coin == D("0.02") and x.total.coin is None
    assert x.distribution["coin"]["long"] is None and x.distribution["contracts"]["long"] == rounded_share(4, 6)


def rounded_share(a, total):
    from app.derivatives.units import rounded
    return rounded(lambda: Decimal(a) / Decimal(total))


def test_mixed_coin_currencies_are_never_added():
    x = lw([liq(10 * M, "long", "3"), liq(20 * M, "short", "1", size_coin_ccy="ETH")])["1h"]
    assert x.long.coin == D("0.03") and x.short.coin == D("0.01") and x.total.coin is None
    assert "several currencies" in x.total.coin_reason and x.distribution["coin"]["long"] is None


@pytest.mark.parametrize("change,why", [
    ({"price_ccy": "USDC"}, "quote"),  # price not in the instrument's quote currency
    ({"size_coin_ccy": "ETH"}, "base"),  # coin size not in the instrument's base currency
])
def test_notional_needs_a_verified_currency_conversion(change, why):
    x = lw([liq(10 * M, "long", "3", **change)])["1h"]
    assert x.long.estimated_notional_at_bankruptcy_price is None and x.long.events_without_verified_notional == 1
    assert "verified currency conversion" in x.long.notional_reason


def test_notional_is_none_for_non_okx_ids_or_non_usd_quotes():
    eur = lw([Row(AS_OF - 10 * M, "long", D(1), D(50000), D("0.01"), "BTC", symbol="BTC-EUR-SWAP", price_ccy="EUR")],
             symbol="BTC-EUR-SWAP")["1h"]
    assert eur.long.estimated_notional_at_bankruptcy_price is None
    odd = lw([Row(AS_OF - 10 * M, "long", D(1), D(50000), D("0.01"), "BTC", symbol="BTCUSDT")], symbol="BTCUSDT")["1h"]
    assert odd.long.estimated_notional_at_bankruptcy_price is None and "instrument id" in odd.long.notional_reason
    assert odd.long.coin == D("0.01")  # the coin size itself is still a verified stored value


# ------------------------------------------------------------------ invalid values and extremes


@pytest.mark.parametrize("field,value", [("size_contracts", D(0)), ("size_contracts", D(-1)),
                                         ("size_contracts", D("NaN")), ("size_contracts", 1.5),
                                         ("size_contracts", "abc"), ("bankruptcy_price", D(0)),
                                         ("liquidated_side", "both"), ("size_coin_ccy", None), ("price_ccy", None),
                                         ("size_coin", D(-1))])
def test_unusable_values_in_a_window_are_invalid(field, value):
    bad = replace(liq(2 * H, "long", "3"), **{field: value})
    r = lw(ROWS() + [bad])
    assert r["1h"].status is S.OK and r["4h"].status is S.INVALID and r["4h"].total is None


def test_numeric_text_and_ints_are_accepted_as_parse_decimal_does():
    x = lw([replace(liq(10 * M, "long", "3"), size_contracts=3, bankruptcy_price="60000")])["1h"]
    assert x.status is S.OK and x.long.contracts == 3


def test_extreme_values_are_invalid_not_exceptions():
    x = lw([liq(10 * M, "long", "1E+2000", coin=None), liq(20 * M, "long", "1", coin=None)])["1h"]
    assert x.status is S.INVALID and "cannot be computed exactly" in x.reason


# ------------------------------------------------------------------ identity, exchanges, arguments


@pytest.mark.parametrize("field,value,match", [("symbol", "ETH-USDT-SWAP", "mixed liquidation rows: symbol"),
                                               ("exchange", "binance_usdm", "mixed liquidation rows: exchange")])
def test_mixed_rows_are_rejected(field, value, match):
    rows = ROWS()
    rows[2] = replace(rows[2], **{field: value})
    with pytest.raises(ValueError, match=match):
        lw(rows)


def test_rows_or_coverage_of_another_series_are_rejected():
    with pytest.raises(ValueError, match="requested ETH-USDT-SWAP"):
        lw(ROWS(), symbol="ETH-USDT-SWAP")
    for field, value in (("dataset", "funding"), ("scope", "BTC-USDT-SWAP"), ("exchange", "binance_usdm")):
        with pytest.raises(ValueError, match=f"coverage intervals are {field}="):
            lw(ROWS(), [iv(AS_OF - 30 * H, AS_OF, **{field: value})])


@pytest.mark.parametrize("exchange", ["binance_usdm", "binance", "bybit", "OKX"])
def test_exchanges_without_a_liquidation_source_are_unsupported(exchange):
    r = lw([], [], exchange=exchange)
    assert all(x.status is S.UNSUPPORTED and "no liquidation source" in x.reason and x.total is None for x in r.values())


def test_bad_arguments_and_malformed_rows_raise():
    for bad in (-1, float("nan"), True, "300"):
        with pytest.raises(ValueError, match="max_silence_seconds"):
            lw([], max_silence_seconds=bad)
    for bad in (-0.1, 1.1, float("inf")):
        with pytest.raises(ValueError, match="min_coverage"):
            lw([], min_coverage=bad)
    with pytest.raises(ValueError, match="horizons"):
        lw([], horizons={"x": 0})

    class Bare:
        pass

    with pytest.raises(ValueError, match="liquidation row Bare lacks required attribute"):
        lw([Bare()])
    with pytest.raises(ValueError, match="coverage interval row Bare lacks required attribute"):
        lw([], [Bare()])


# ------------------------------------------------------------------ determinism, labels


def test_results_do_not_depend_on_input_order():
    rng = random.Random(7_5_3)
    rows = ROWS() + [replace(ROWS()[1], received_at=AS_OF - M, available_at=AS_OF - M)]
    intervals = [iv(AS_OF - 24 * H, AS_OF - 10 * H, AS_OF - 10 * H, "disconnected"), iv(AS_OF - 9 * H, AS_OF)]
    ref = {k: v.as_dict() for k, v in lw(rows, intervals).items()}
    for _ in range(20):
        r, i = rows[:], intervals[:]
        rng.shuffle(r)
        rng.shuffle(i)
        assert {k: v.as_dict() for k, v in lw(r, i).items()} == ref


def test_every_result_carries_the_sample_and_coverage_caveats_and_labels():
    for x in [*lw(ROWS()).values(), *lw([], []).values(), *lw([], [], exchange="binance_usdm").values()]:
        d = x.as_dict()
        assert d["caveats"] == [SAMPLE_CAVEAT, COVERAGE_CAVEAT] and d["limitations"] == LIMITATIONS
        assert "partial sample" in d["meaning"] and "not a trading signal" in d["meaning"]
        assert "PARTIAL SAMPLE" in SAMPLE_CAVEAT and "never the total market" in SAMPLE_CAVEAT
        assert "STREAM-WIDE" in COVERAGE_CAVEAT and "subset of symbols" in COVERAGE_CAVEAT
    d = lw(ROWS())["1h"].as_dict()
    assert d["long"]["notional_label"] == NOTIONAL_LABEL
    assert NOTIONAL_LABEL.startswith("estimated notional at bankruptcy price")
    assert "not an execution value" in NOTIONAL_LABEL and "not a realized loss" in NOTIONAL_LABEL
    assert "bankruptcy_loss" not in json.dumps(d, default=str)  # never used as a monetary metric


# ------------------------------------------------------------------ the recorded OKX stream, end to end


def _fixture_rows():
    path = Path(__file__).parent / "fixtures" / "okx_ws_real_liquidations.jsonl"
    rows, raw_events = [], []
    for line in path.read_text().splitlines():
        rec = json.loads(line)
        received = datetime.fromtimestamp(rec["received_at_unix"], UTC)
        frame = parse_frame(rec["raw"])
        for event in frame.events:
            base = event.symbol.split("-")[0]
            info = ContractInfo(event.symbol, base, "USDT", "PERPETUAL", "TRADING", contract_value=D("0.01"),
                                contract_value_ccy=base, contract_multiplier=D(1), settle_ccy="USDT",
                                contract_kind="linear")
            rows.append(SimpleNamespace(**liquidation_record(event, received, info).to_row()))
        if rec["raw"].startswith("{") and "data" in rec["raw"]:
            for group in json.loads(rec["raw"])["data"]:
                raw_events += [(group["instId"], d, received) for d in group["details"]]
    return rows, raw_events


def test_recorded_okx_events_map_to_exact_sides_sizes_and_notional():
    rows, raw = _fixture_rows()
    as_of = max(r.received_at for r in rows) + timedelta(seconds=1)
    first = min(r.received_at for r in rows) - timedelta(seconds=5)
    intervals = [iv(first, as_of)]
    for symbol in sorted({r.symbol for r in rows}):
        mine = [r for r in rows if r.symbol == symbol]
        x = liquidation_windows(mine, intervals, exchange="okx", symbol=symbol, as_of=as_of, max_silence_seconds=300,
                                min_coverage=0.9, horizons={"48h": 48 * 3600})["48h"]
        details = [d for inst, d, _ in raw if inst == symbol]
        longs = [d for d in details if d["side"] == "sell"]  # a SELL liquidation order closes a LONG position
        shorts = [d for d in details if d["side"] == "buy"]
        assert (x.long.events, x.short.events) == (len(longs), len(shorts))
        assert x.long.contracts == sum((D(d["sz"]) for d in longs), Decimal(0))
        notional = sum((Fraction(d["sz"]) * Fraction("0.01") * Fraction(d["bkPx"]) for d in details), Fraction(0))
        assert Fraction(str(x.total.estimated_notional_at_bankruptcy_price)) == notional
        late = [d for inst, d, received in raw if inst == symbol
                and (received - datetime.fromtimestamp(int(d["ts"]) / 1000, UTC)).total_seconds() > 60]
        assert x.coverage["late_events"] == len(late)
        outside = [d for d in details if not first <= datetime.fromtimestamp(int(d["ts"]) / 1000, UTC) <= as_of]
        assert x.coverage["events_outside_coverage"] == len(outside)  # happened before the session began
        # the recorded session lasted seconds: the 48 h window is far from covered -> incomplete, never complete
        assert x.status is S.INSUFFICIENT_HISTORY and x.coverage["fully_covered"] is False
