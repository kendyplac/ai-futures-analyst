"""Stage 13: the trade simulator - pure, synthetic bars with hand-checked outcomes. Entry at the next open, stops,
targets, partial exits, same-bar ambiguity (stop first, or resolved by finer bars), gaps, time and end-of-period
exits, fees, spread, slippage, funding, R. No database."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.backtesting.config import CostScenario
from app.backtesting.simulator import (
    Bar,
    FundingSchedule,
    simulate_trade,
    split_quantity,
)

T0 = datetime(2026, 11, 20, 7, 0, tzinfo=UTC)  # the decision time = the entry bar's open
ZERO = CostScenario(0, 0, 0, 0, 0, 0)
COSTS = CostScenario(maker_fee_bps=2, taker_fee_bps=5, spread_bps=2, slippage_bps=3, stop_slippage_bps=5,
                     assumed_funding_rate_8h=0.0001)


def bars(rows, start=T0, minutes=60):
    out = []
    for i, (o, h, lo, c) in enumerate(rows):
        t = start + timedelta(minutes=minutes * i)
        out.append(Bar(t, t + timedelta(minutes=minutes), D(str(o)), D(str(h)), D(str(lo)), D(str(c))))
    return out


def trade(rows, *, side=1, stop="95", targets=("105", "110", "115"), qty="4", scenario=ZERO, hold=48, end=None,
          funding=None, sub=None, start=T0, lot=D(1)):
    b = rows if isinstance(rows[0], Bar) else bars(rows, start)
    return simulate_trade(bars=b, decision_time=start, side=side, stop=D(stop), targets=[D(t) for t in targets],
                          fractions=(0.5, 0.25, 0.25), quantity=D(qty), lot=lot, scenario=scenario,
                          max_holding_bars=hold, end_time=end or b[-1].end, funding=funding, sub_bars=sub)


def legs(r):
    return [(lg["reason"], lg["quantity"], lg["ref_price"]) for lg in r["legs"]]


def test_take_profits_with_partial_exits():
    r = trade([(100, 104, 99, 103), (103, 106, 102, 105), (105, 116, 104, 115)])
    assert r["status"] == "filled" and r["entry_ref"] == D(100) and r["entry_time"] == T0
    assert legs(r) == [("take_profit", D(2), D(105)), ("take_profit", D(1), D(110)), ("take_profit", D(1), D(115))]
    assert r["gross_pnl"] == D(35) == r["net_pnl"] and r["r_gross"] == D("1.75")  # 35 / (4 x 5)
    assert (r["exit_reason"], r["holding_bars"]) == ("take_profit", 3)


def test_stop_loss():
    r = trade([(100, 101, 99, 100), (100, 100, 94, 96)])
    assert legs(r) == [("stop", D(4), D(95))] and r["gross_pnl"] == D(-20) and r["r_gross"] == D(-1)


def test_the_entry_bar_itself_can_stop_out():
    r = trade([(100, 101, 94, 96)])
    assert r["exit_reason"] == "stop" and r["holding_bars"] == 1


def test_same_bar_stop_and_target_assumes_the_stop_first():
    r = trade([(100, 101, 99, 100), (100, 106, 94, 100)])
    assert legs(r) == [("stop", D(4), D(95))] and r["flags"]["stop_first_assumed"] == 1
    assert r["flags"]["ambiguous_bars"] == 1 and r["gross_pnl"] == D(-20)


def test_finer_bars_resolve_the_order():
    def target_first(bar):
        return bars([(100, 106, 101, 104), (104, 104, 94, 95)], start=bar.open_time, minutes=30)

    r = trade([(100, 101, 99, 100), (100, 106, 94, 100)], sub=target_first)
    assert legs(r) == [("take_profit", D(2), D(105)), ("stop", D(2), D(95))] and r["gross_pnl"] == D(0)
    assert r["flags"]["resolved_by_finer_bars"] == 1 and r["flags"]["stop_first_assumed"] == 0

    def stop_first(bar):
        return bars([(100, 101, 94, 95), (95, 106, 95, 105)], start=bar.open_time, minutes=30)

    assert legs(trade([(100, 101, 99, 100), (100, 106, 94, 100)], sub=stop_first)) == [("stop", D(4), D(95))]


def test_a_gap_through_the_stop_fills_at_the_open():
    r = trade([(100, 101, 99, 100), (90, 92, 88, 91)])
    assert legs(r) == [("stop_gap", D(4), D(90))] and r["gross_pnl"] == D(-40) and r["r_gross"] == D(-2)


def test_a_gap_through_a_target_fills_at_the_target_not_better():
    r = trade([(100, 101, 99, 100), (107, 108, 106, 107)], end=None)
    assert legs(r)[0] == ("take_profit", D(2), D(105))


def test_entry_gaps_cancel_the_trade():
    assert trade([(94, 96, 93, 95)])["skip_reason"] == "entry_gap_through_stop"
    assert trade([(116, 117, 115, 116)])["skip_reason"] == "entry_gap_beyond_target"
    short = trade([(106, 107, 104, 105)], side=-1, stop="105", targets=("95", "90", "85"))
    assert short["skip_reason"] == "entry_gap_through_stop"


def test_missing_entry_bar_means_the_signal_expired():
    later = bars([(100, 101, 99, 100)], start=T0 + timedelta(hours=1))
    r = simulate_trade(bars=later, decision_time=T0, side=1, stop=D(95), targets=[D(105)], fractions=(1.0,),
                       quantity=D(1), lot=D(1), scenario=ZERO, max_holding_bars=5, end_time=later[-1].end)
    assert r == {"status": "skipped", "skip_reason": "entry_bar_missing"}


def test_time_exit_and_end_of_period():
    flat = [(100, 101, 99, 100), (100, 101, 99, 101), (101, 102, 100, 102), (102, 103, 101, 103)]
    r = trade(flat, hold=2)
    assert legs(r) == [("time_exit", D(4), D(101))] and r["holding_bars"] == 2
    r = trade(flat, end=T0 + timedelta(hours=3))  # the 4th bar ends after the period
    assert legs(r) == [("end_of_period", D(4), D(102))] and r["exit_time"] == T0 + timedelta(hours=3)
    assert trade(flat, end=T0 + timedelta(minutes=30))["skip_reason"] == "no_bar_before_end"


def test_missing_candles_are_flagged_not_filled():
    b = bars([(100, 101, 99, 100)]) + bars([(100, 101, 99, 100), (100, 100, 94, 96)], start=T0 + timedelta(hours=3))
    r = trade(b)
    assert r["flags"]["data_gaps"] == 1 and r["exit_reason"] == "stop" and r["holding_bars"] == 3


def test_short_trades_mirror_long_ones():
    r = trade([(100, 101, 99, 100), (100, 101, 94, 95), (95, 96, 84, 85)], side=-1, stop="105",
              targets=("95", "90", "85"))
    assert legs(r) == [("take_profit", D(2), D(95)), ("take_profit", D(1), D(90)), ("take_profit", D(1), D(85))]
    assert r["gross_pnl"] == D(35)
    stop = trade([(100, 106, 99, 104)], side=-1, stop="105", targets=("95", "90", "85"))
    assert legs(stop) == [("stop", D(4), D(105))] and stop["gross_pnl"] == D(-20)


def test_costs_are_exact():
    r = trade([(100, 101, 99, 100), (100, 100, 94, 96)], scenario=COSTS)
    # entry 100 x (1 + 0.0001 half spread + 0.0003 slippage); stop 95 x (1 - 0.0001 - 0.0005 stop slippage)
    assert r["entry_fill"] == D("100.04") and r["legs"][0]["fill_price"] == D("94.943")
    assert r["fees"] == D(4) * D("100.04") * D("0.0005") + D(4) * D("94.943") * D("0.0005")
    assert r["spread_cost"] == D("0.078") and r["slippage_cost"] == D("0.31")
    assert r["funding"] == D("-0.04") and r["funding_assumed"]  # 08:00 falls inside: 4 x 100 x 0.0001 assumed
    assert r["net_pnl"] == r["gross_pnl"] - r["fees"] - r["spread_cost"] - r["slippage_cost"] + r["funding"]
    assert r["net_pnl"] == D("-20.817966") and r["r_net"] == D("-20.817966") / 20


def test_targets_pay_the_maker_fee_without_spread_or_slippage():
    r = trade([(100, 104, 99, 103), (103, 106, 102, 105), (105, 116, 104, 115)], scenario=COSTS)
    tp = r["legs"][0]
    assert tp["fill_price"] == D(105) and tp["fee"] == D(2) * D(105) * D("0.0002")
    assert r["spread_cost"] == D("0.04") and r["slippage_cost"] == D("0.12")  # the entry only


def test_historical_funding_while_holding():
    rows = [(100, 101, 99, 100)] * 4
    sched = FundingSchedule([(T0 - timedelta(hours=8), D("0.0001")), (T0 + timedelta(hours=1), D("0.0003")),
                             (T0 + timedelta(hours=9), D("0.0001"))])
    long = trade(rows, hold=3, funding=sched)
    assert long["funding_events"] == 1 and not long["funding_assumed"]
    assert long["funding"] == D(-4) * D(100) * D("0.0003")  # longs pay positive funding
    short = trade(rows, side=-1, stop="105", targets=("95", "90", "85"), hold=3, funding=sched)
    assert short["funding"] == D(4) * D(100) * D("0.0003")  # shorts receive it
    assert long["net_pnl"] == long["gross_pnl"] + long["funding"]


def test_assumed_funding_is_always_a_cost_and_labelled():
    rows = [(100, 101, 99, 100)] * 4
    r = trade(rows, hold=3, start=datetime(2026, 11, 20, 6, 0, tzinfo=UTC), scenario=COSTS)
    assert r["funding_assumed"] and r["funding_events"] == 1  # 08:00 on the 8 h grid
    assert r["funding"] == -D(4) * D(100) * D("0.0001")
    short = trade(rows, side=-1, stop="105", targets=("95", "90", "85"), hold=3,
                  start=datetime(2026, 11, 20, 6, 0, tzinfo=UTC), scenario=COSTS)
    assert short["funding"] == r["funding"]  # against the short too
    no_window = trade(rows, hold=3, scenario=COSTS, start=datetime(2026, 11, 20, 9, 0, tzinfo=UTC))  # 09-12 h
    assert no_window["funding"] == 0 and not no_window["funding_assumed"]


def test_split_quantity_never_exceeds_the_position():
    assert split_quantity(D(4), (0.5, 0.25, 0.25), D(1)) == [D(2), D(1), D(1)]
    assert split_quantity(D(3), (0.5, 0.25, 0.25), D(1)) == [D(1), D(0), D(2)]
    assert sum(split_quantity(D("0.0531"), (0.5, 0.25, 0.25), D("0.01"))) == D("0.0531")
    r = trade([(100, 104, 99, 103), (103, 106, 102, 105), (105, 116, 104, 115)], qty="3")
    assert legs(r) == [("take_profit", D(1), D(105)), ("take_profit", D(2), D(115))]  # the empty leg is skipped


@pytest.mark.parametrize("side", [1, -1])
def test_net_equals_gross_minus_costs(side):
    stop, targets = ("95", ("105", "110", "115")) if side > 0 else ("105", ("95", "90", "85"))
    rows = [(100, 103, 97, 101), (101, 108, 99, 107), (107, 109, 93, 94), (94, 96, 92, 95)]
    r = trade(rows, side=side, stop=stop, targets=targets, scenario=COSTS)
    assert r["net_pnl"] == r["gross_pnl"] - r["fees"] - r["spread_cost"] - r["slippage_cost"] + r["funding"]
    assert sum(lg["quantity"] for lg in r["legs"]) == D(4)
    per_leg = sum((lg["pnl_net"] for lg in r["legs"]), D(0)) - r["entry_fee"] + r["funding"]
    assert per_leg == r["net_pnl"]


# ------------------------------------------------------------------ boundaries (exact touches)


def test_entry_exactly_at_the_stop_or_the_last_target_is_cancelled():
    assert trade([(95, 96, 94, 95)])["skip_reason"] == "entry_gap_through_stop"
    assert trade([(115, 116, 114, 115)])["skip_reason"] == "entry_gap_beyond_target"


def test_a_touch_of_the_stop_or_a_target_counts():
    assert legs(trade([(100, 101, 99, 100), (100, 101, 95, 96)])) == [("stop", D(4), D(95))]
    touched = trade([(100, 101, 99, 100), (100, 105, 99, 104)], hold=2)
    assert legs(touched)[0] == ("take_profit", D(2), D(105))


def test_funding_applies_to_the_quantity_still_open():
    rows = [(100, 106, 99, 104)] + [(104, 105, 103, 104)] * 3  # TP1 (half) on the entry bar, then held
    sched = FundingSchedule([(T0 - timedelta(hours=8), D("0.0001")), (T0 + timedelta(hours=2), D("0.001")),
                             (T0 + timedelta(hours=10), D("0.0001"))])
    r = trade(rows, hold=4, funding=sched)
    assert legs(r)[0] == ("take_profit", D(2), D(105))
    assert r["funding"] == -D(2) * D(104) * D("0.001")  # 2 units open at 09:00, marked at the 09:00 close


def test_funding_history_must_cover_the_trade():
    rows = [(100, 101, 99, 100)] * 4
    stale = FundingSchedule([(T0 - timedelta(days=5), D("0.002"))])  # history ending long before the trade
    r = trade(rows, hold=3, funding=stale, scenario=COSTS, start=datetime(2026, 11, 20, 6, 0, tzinfo=UTC))
    assert r["funding_assumed"] and r["funding"] == -D(4) * D(100) * D("0.0001")  # the assumed rate, not 0.002
