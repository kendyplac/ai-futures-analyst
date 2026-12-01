"""Stage 13.6: pre-registered candidate variants - wider stops with targets at the same R multiples (capped by the
risk engine's maximum stop distance), confirmation entry one bar later, the estimated cost in R, and that the
re-simulation of an unchanged decision reproduces the stored Stage 13 outcome exactly. No database."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import ClassVar

from app.backtesting.config import DEFAULT_SCENARIOS
from app.backtesting.portfolio import Market, shadow_outcome
from app.backtesting.service import clean
from app.backtesting.simulator import Bar
from app.research.variants import (
    RULES_VERSION,
    VARIANTS,
    Variant,
    _scaled_levels,
    estimated_cost_r,
    protocol,
    resimulate,
)

T0 = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
H = timedelta(hours=1)


class Cfg:
    scenarios = DEFAULT_SCENARIOS
    exit_fractions = (0.5, 0.25, 0.25)
    max_holding_bars: ClassVar[dict[str, int]] = {"1H": 48}
    end = T0 + 48 * H


def decision(stop="95", targets=("105", "110", "115"), side="LONG", at=T0):
    return {"symbol": "BTC-USDT-SWAP", "timeframe": "1H", "decision_time": at.isoformat(),
            "risk": {"decision": "APPROVED"},
            "levels": {"side": side, "entry_reference": "100", "stop": stop, "targets": list(targets),
                       "shadow": False}}


def market(rows):
    bars = [Bar(T0 + H * i, T0 + H * (i + 1), *(D(str(x)) for x in r)) for i, r in enumerate(rows)]
    return Market(bars={("BTC-USDT-SWAP", "1H"): bars})


def test_the_registry_is_fixed_and_documented():
    keys = [v.key for v in VARIANTS]
    assert keys == ["wider_stop_1_5x", "confirmation_entry", "strong_trend", "max_cost_0_20r"]
    p = protocol()
    assert p["rules_version"] == RULES_VERSION == "research-candidates-2"
    assert p["protocol"]["training"]["min_improvement_r"] == 0.10 and "side" in p["stratifications"]
    assert {v["key"] for v in p["variants"] if v["post_hoc"]} == {"strong_trend", "max_cost_0_20r"}


def test_wider_stop_keeps_r_multiples_and_respects_the_maximum_stop():
    lv = _scaled_levels(decision(), 1.5, 8.0)
    assert lv == {"stop": D("92.5"), "targets": [D("107.5"), D("115.0"), D("122.5")]}
    assert _scaled_levels(decision(), 1.5, 7.0) is None  # 7.5 % > 7 %
    short = _scaled_levels(decision(stop="105", targets=("95", "90", "85"), side="SHORT"), 2.0, 20.0)
    assert short == {"stop": D(110), "targets": [D(90), D(80), D(70)]}


def test_estimated_cost_in_r_from_the_base_assumptions():
    # base: taker 5 x 2 + spread 2 + slippage 3 + stop slippage 5 = 20 bps of 100 = 0.2 over a 5 stop = 0.04 R
    assert estimated_cost_r(decision(), DEFAULT_SCENARIOS["base"]) == 0.04
    assert estimated_cost_r({"levels": None}, DEFAULT_SCENARIOS["base"]) is None


def test_identity_resimulation_equals_the_stored_outcome():
    rows = [(100, 104, 99, 103), (103, 106, 102, 105), (105, 116, 104, 115)]
    m = market(rows)
    d = decision()
    stored = clean(shadow_outcome(d, m, Cfg, Cfg.scenarios))
    assert resimulate(d, m, Cfg, Variant("identity", "", "", {}), {"1H": 4.0}) == stored


def test_confirmation_entry_enters_one_bar_later_or_not_at_all():
    up = market([(100, 102, 99, 101.5), (101.5, 106, 101, 105), (105, 116, 104, 115)])
    out = resimulate(decision(), up, Cfg, Variant("c", "", "", {}, confirm_entry=True), {"1H": 4.0})
    assert out["status"] == "filled" and out["entry_time"] == (T0 + H).isoformat()
    down = market([(100, 101, 98, 99), (99, 106, 98, 105)])
    assert resimulate(decision(), down, Cfg, Variant("c", "", "", {}, confirm_entry=True),
                      {"1H": 4.0}) == {"status": "not_traded", "reason": "not_confirmed"}
    touched = market([(100, 103, 94, 102), (102, 106, 101, 105)])  # closed up but touched the stop
    assert resimulate(decision(), touched, Cfg, Variant("c", "", "", {}, confirm_entry=True),
                      {"1H": 4.0})["reason"] == "not_confirmed"
