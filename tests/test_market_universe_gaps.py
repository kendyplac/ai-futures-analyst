from datetime import UTC, datetime, timedelta

from app.market_data.gaps import find_missing_ranges
from app.market_data.timeframes import Timeframe
from app.market_data.universe import select_universe
from tests.market_helpers import contract


def test_universe_filters_and_reports_reasons():
    contracts = [
        contract("BTCUSDT"),
        contract("ETHUSDT"),
        contract("OLDUSDT", status="SETTLING"),
        contract("BTCUSDT_260327", contract_type="CURRENT_QUARTER"),
        contract("BTCUSDC", quote_asset="USDC"),
    ]
    result = select_universe(
        contracts, ["btcusdt", "ETHUSDT", "OLDUSDT", "BTCUSDT_260327", "BTCUSDC", "MISSINGUSDT", "ETHUSDT"]
    )
    assert result.selected == ["BTCUSDT", "ETHUSDT"]
    assert result.unavailable == {
        "OLDUSDT": "not_trading(status=SETTLING)",
        "BTCUSDT_260327": "not_perpetual(contract_type=CURRENT_QUARTER)",
        "BTCUSDC": "not_usdt_quoted(quote_asset=USDC)",
        "MISSINGUSDT": "not_listed",
    }


def test_universe_never_assumes_symbols_exist():
    assert select_universe([], ["BTCUSDT"]).selected == []


def test_universe_supports_up_to_max_and_reports_overflow():
    names = [f"A{i}USDT" for i in range(5)]
    result = select_universe([contract(n) for n in names], names, max_symbols=3)
    assert result.selected == names[:3]
    assert result.unavailable == {n: "over_max_symbols" for n in names[3:]}
    big = [f"S{i}USDT" for i in range(100)]
    assert len(select_universe([contract(n) for n in big], big).selected) == 100


def _times(tf, start, offsets):
    return [start + tf.delta * i for i in offsets]


def test_find_missing_ranges():
    tf = Timeframe.M15
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + tf.delta * 9
    assert find_missing_ranges(_times(tf, start, range(10)), tf, start, end) == []
    gaps = find_missing_ranges(_times(tf, start, [0, 1, 4, 5, 8]), tf, start, end)
    assert [(g.start, g.end, g.missing_count) for g in gaps] == [
        (start + tf.delta * 2, start + tf.delta * 3, 2),
        (start + tf.delta * 6, start + tf.delta * 7, 2),
        (start + tf.delta * 9, start + tf.delta * 9, 1),
    ]
    only_one = find_missing_ranges([], tf, start, start + tf.delta * 2)
    assert [g.missing_count for g in only_one] == [3]


def test_find_missing_ranges_ignores_duplicates_unsorted_and_outside():
    tf = Timeframe.H1
    start = datetime(2026, 1, 1, tzinfo=UTC)
    present = _times(tf, start, [3, 0, 1, 1, 2]) + [start - timedelta(hours=5)]
    assert find_missing_ranges(present, tf, start, start + tf.delta * 3) == []
