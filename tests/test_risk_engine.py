"""Stage 12.5: the risk engine - pure. Stops (ATR, structure, direction, rounding), targets and reward/risk after fees,
position sizing (formula, contracts, precision, caps, aggregate risk, missing inputs), vetoes and cautions, timeframe
rules, determinism and the parameter contract. No database, no network. Every account number here is HYPOTHETICAL
test data, not anyone's account."""

import copy
import json
import random
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.risk.engine import (
    CAUTIONS,
    DECISIONS,
    RULES_VERSION,
    TIMEFRAMES,
    RiskParams,
    assess,
    rules_description,
    size_position,
)

P = RiskParams()
ACCOUNT = {"equity": "10000", "risk_percent": "1", "leverage": None, "open_risk_percent": None}  # hypothetical


def snapshot(timeframe="1H", decision="LONG", **changes):
    """A LONG 1H signal at 12:00 assessed at 12:02: entry 60000, ATR 600 (1 %), everything fresh and known."""
    snap = {
        "assessment": {"as_of": "2026-11-28T12:02:00+00:00", "timeframe": timeframe},
        "signal": {"id": 7, "exchange": "okx", "symbol": "BTC-USDT-SWAP", "timeframe": timeframe,
                   "as_of": "2026-11-28T12:00:00+00:00", "created_at": "2026-11-28T12:00:30+00:00",
                   "decision": decision, "score": 70 if decision == "LONG" else -70, "quality": 80, "coverage": 1.0,
                   "rules_version": "signal-rules-1", "input_hash": "0" * 64, "no_trade_reasons": [],
                   "verified": True},
        "market": {"timeframe": timeframe, "status": "OK", "candle_count": 900,
                   "freshness": {"status": "FRESH", "age_seconds": 120.0, "max_age_seconds": 7200},
                   "last_close_time": "2026-11-28T11:59:59.999000+00:00",
                   "data_quality": {"missing_candles": 0, "excluded_before_last_gap": 0, "unclosed_excluded": 0},
                   "entry_reference": "60000", "atr_14": "600", "atr_percent": 1.0, "atr_percentile": 50.0,
                   "volatility_state": "NORMAL_VOLATILITY", "swing_lows": [], "swing_highs": [],
                   "pivot_lookback_bars": 3},
        "funding": {"status": "OK", "reason": None, "rate_8h_equivalent": "0.0001", "sign": "POSITIVE",
                    "age_seconds": 3600.0},
        "macro": {"status": "available", "contract_version": "1",
                  "coverage": {"status": "OK", "events_known": 900, "horizon_end": "2026-12-31"},
                  "crypto_volatility_risk": {"score": 0, "level": "none"}, "active_events": []},
        "account": None,
        "instrument": {},
    }
    for path, value in changes.items():
        node, keys = snap, path.split(".")
        for k in keys[:-1]:
            node = node[k]
        node[keys[-1]] = value
    return snap


def codes(r):
    return r["block_reasons"]


def with_params(**changes):
    d = P.as_dict()
    for k, v in changes.items():
        if isinstance(v, dict) and isinstance(d[k], dict):
            d[k] = {**d[k], **v}
        else:
            d[k] = v
    return RiskParams.from_dict(d)


# ------------------------------------------------------------------ stop and targets


def test_long_stop_below_entry_and_targets_above():
    r = assess(snapshot(), P)
    assert (r["decision"], r["direction"], r["entry_reference"]) == ("APPROVED", "LONG", D(60000))
    stop = r["stop"]
    assert (stop["method"], stop["price"], stop["distance"], stop["distance_percent"]) == ("atr", D(58950), D(1050),
                                                                                          1.75)
    assert [t["price"] for t in r["take_profits"]] == [D(61050), D(62100), D(63150)]
    assert [t["reward_risk"] for t in r["take_profits"]] == [1.0, 2.0, 3.0]
    fee = 60  # 60000 x 10 bp
    assert [t["reward_risk_after_fees"] for t in r["take_profits"]] == [
        round((1050 * k - fee) / (1050 + fee), 4) for k in (1, 2, 3)]
    assert all(t["price"] > r["entry_reference"] > stop["price"] for t in r["take_profits"])
    assert r["rules_version"] == RULES_VERSION and r["block_reasons"] == [] and r["suitability"] == 1.0


def test_short_stop_above_entry_and_targets_below():
    r = assess(snapshot(decision="SHORT"), P)
    assert (r["decision"], r["direction"], r["stop"]["price"]) == ("APPROVED", "SHORT", D(61050))
    assert [t["price"] for t in r["take_profits"]] == [D(58950), D(57900), D(56850)]
    assert all(t["price"] < r["entry_reference"] < r["stop"]["price"] for t in r["take_profits"])


@pytest.mark.parametrize("timeframe,multiple,atr", [("5m", 2.0, 300), ("15m", 2.0, 300), ("1H", 1.75, 300),
                                                    ("4H", 1.5, 600)])
def test_timeframe_specific_atr_multiples(timeframe, multiple, atr):
    # ATRs inside every timeframe's own stop limits; the age limit is one bar of the timeframe
    snap = snapshot(timeframe, **{"market.atr_14": str(atr), "assessment.as_of": "2026-11-28T12:01:00+00:00"})
    r = assess(snap, P)
    assert r["stop"]["distance"] == D(str(atr * multiple)) and r["stop"]["atr_multiple"] == multiple
    assert r["decision"] == "APPROVED", r["block_reasons"]


def test_stop_limits_differ_by_timeframe():
    snap = {"market.atr_14": "120", "assessment.as_of": "2026-11-28T12:01:00+00:00"}  # ATR 0.2 %
    assert codes(assess(snapshot("5m", **snap), P)) == []  # 0.40 % >= 0.30 %
    assert codes(assess(snapshot("15m", **snap), P)) == []  # 0.40 % >= 0.40 % (inclusive)
    assert "stop_distance_too_small" in codes(assess(snapshot("1H", **snap), P))  # 0.35 % < 0.60 %
    assert "stop_distance_too_small" in codes(assess(snapshot("4H", **snap), P))  # 0.30 % < 1.00 %


def test_structure_stop_is_used_when_wider_and_reliable():
    swing = [{"time": "2026-11-28T09:00:00+00:00", "price": "58500"}]  # 1500 below: 2.5 ATR
    r = assess(snapshot(**{"market.swing_lows": swing}), P)
    st = r["stop"]["structure"]
    assert r["stop"]["method"] == "structure" and st["used"] and st["reliable"]
    assert r["stop"]["price"] == D(58350)  # 58500 - 0.25 x 600
    assert r["stop"]["distance"] == D(1650) and r["take_profits"][0]["price"] == D(61650)


def test_structure_stop_is_ignored_when_unreliable_or_narrower():
    far = [{"time": "2026-11-28T09:00:00+00:00", "price": "58000"}]  # 2000 + 150 = 3.58 ATR > 3
    r = assess(snapshot(**{"market.swing_lows": far}), P)
    assert r["stop"]["method"] == "atr" and r["stop"]["structure"]["reliable"] is False
    near = [{"time": "2026-11-28T09:00:00+00:00", "price": "59700"}]  # 300 + 150 < 1050
    r = assess(snapshot(**{"market.swing_lows": near}), P)
    assert r["stop"]["method"] == "atr" and r["stop"]["structure"]["reliable"] and not r["stop"]["structure"]["used"]
    old = [{"time": "2026-11-25T00:00:00+00:00", "price": "58500"}]  # 84 bars before: older than 50 bars
    assert assess(snapshot(**{"market.swing_lows": old}), P)["stop"]["structure"]["used"] is False
    above = [{"time": "2026-11-28T09:00:00+00:00", "price": "60500"}]  # a swing low above the entry is no support
    assert assess(snapshot(**{"market.swing_lows": above}), P)["stop"]["method"] == "atr"
    highs = [{"time": "2026-11-28T09:00:00+00:00", "price": "61500"}]  # SHORT uses swing HIGHS
    r = assess(snapshot(decision="SHORT", **{"market.swing_highs": highs}), P)
    assert r["stop"]["method"] == "structure" and r["stop"]["price"] == D(61650)


def test_structure_limit_is_inclusive_and_the_swing_must_be_beyond_the_entry():
    exact = [{"time": "2026-11-28T09:00:00+00:00", "price": "58350"}]  # 1650 + 150 = 1800 = exactly 3 ATR
    r = assess(snapshot(**{"market.swing_lows": exact}), P)
    assert r["stop"]["method"] == "structure" and r["stop"]["price"] == D(58200)
    swings = [{"time": "2026-11-28T08:00:00+00:00", "price": "58500"},  # below the entry: support
              {"time": "2026-11-28T10:00:00+00:00", "price": "60500"}]  # newer, but above the entry: ignored
    assert assess(snapshot(**{"market.swing_lows": swings}), P)["stop"]["price"] == D(58350)
    lift = with_params(structure_buffer_atr=2.0, stop_atr_multiple={"1H": 0.5}, min_stop_percent={"1H": 0.1})
    above = [{"time": "2026-11-28T10:00:00+00:00", "price": "60060"}]  # a swing low ABOVE the entry is no stop
    r = assess(snapshot(**{"market.swing_lows": above}), lift)
    assert r["stop"]["method"] == "atr" and r["stop"]["price"] == D(59700)


def test_the_most_recent_swing_is_used():
    swings = [{"time": "2026-11-28T08:00:00+00:00", "price": "58400"},
              {"time": "2026-11-28T10:00:00+00:00", "price": "58600"}]
    assert assess(snapshot(**{"market.swing_lows": swings}), P)["stop"]["price"] == D(58450)


def test_tick_rounding_is_conservative():
    snap = {"market.atr_14": "600.37", "instrument": {"tick_size": "0.5"}}
    long = assess(snapshot(**snap), P)
    assert long["stop"]["price"] == D("58949.0")  # 58949.3525 rounded DOWN (away from the entry)
    assert long["take_profits"][0]["price"] == D("61051.0")  # 61051.0 exact multiple; toward the entry
    short = assess(snapshot(decision="SHORT", **snap), P)
    assert short["stop"]["price"] == D("61051.0")  # rounded UP (away)
    assert short["take_profits"][0]["price"] == D("58949.0")  # rounded UP (toward the entry)
    assert long["stop"]["distance"] == D("1051.0") and short["stop"]["distance"] == D("1051.0")


def test_targets_off_the_tick_grid_are_rounded_toward_the_entry():
    params = with_params(take_profit_ratios={"1H": (1.0, 2.0, 2.5)})
    snap = {"market.atr_14": "600.37", "instrument": {"tick_size": "0.3"}}
    long = assess(snapshot(**snap), params)
    assert long["stop"]["price"] == D("58949.1") and long["stop"]["distance"] == D("1050.9")
    assert long["take_profits"][2]["price"] == D("62627.1")  # 62627.25 rounded DOWN (toward the entry)
    short = assess(snapshot(decision="SHORT", **snap), params)
    assert short["stop"]["price"] == D("61050.9")
    assert short["take_profits"][2]["price"] == D("57372.9")  # 57372.75 rounded UP (toward the entry)
    assert long["take_profits"][2]["reward_risk"] < 2.5 and short["take_profits"][2]["reward_risk"] < 2.5


def test_missing_or_invalid_atr_means_no_stop():
    for atr in (None, "0", "-5", "abc", "NaN"):
        r = assess(snapshot(**{"market.atr_14": atr}), P)
        assert r["decision"] == "REJECTED" and "atr_unavailable" in codes(r), atr
        assert r["stop"] is None and r["take_profits"] == [] and r["sizing"]["status"] == "not_computed"


@pytest.mark.parametrize("entry", [None, "0", "-60000", "abc", "Infinity"])
def test_invalid_entry_means_no_stop(entry):
    r = assess(snapshot(**{"market.entry_reference": entry}), P)
    assert "entry_unavailable" in codes(r) and r["stop"] is None and r["entry_reference"] is None


def test_a_stop_below_zero_is_invalid():
    r = assess(snapshot(**{"market.entry_reference": "1", "market.atr_14": "0.02"}), with_params(
        max_atr_percent={"1H": 50.0}, max_stop_percent={"1H": 50.0}, stop_atr_multiple={"1H": 10.0},
        structure_max_atr=10.0))
    assert r["stop"]["price"] == D("0.8") and codes(r) == []  # 1 - 10 x 0.02
    r = assess(snapshot(**{"market.entry_reference": "1", "market.atr_14": "0.2"}), with_params(
        max_atr_percent={"1H": 50.0}, max_stop_percent={"1H": 50.0}, stop_atr_multiple={"1H": 10.0}))
    assert r["stop"]["price"] == D(-1) and "stop_invalid" in codes(r)


def test_extreme_stop_distances():
    small = assess(snapshot(**{"market.atr_14": "180"}), P)  # 1.75 x 0.3 % = 0.525 % < 0.6 %
    assert codes(small) == ["stop_distance_too_small"]
    large = assess(snapshot(**{"market.atr_14": "1500"}), P)  # 1.75 x 2.5 % = 4.375 % > 4 % (ATR 2.5 % <= 3 %)
    assert codes(large) == ["stop_distance_too_large"]


def test_stop_limits_are_inclusive():
    assert codes(assess(snapshot(), with_params(min_stop_percent={"1H": 1.75}))) == []
    assert codes(assess(snapshot(), with_params(min_stop_percent={"1H": 1.76}))) == ["stop_distance_too_small"]
    assert codes(assess(snapshot(), with_params(max_stop_percent={"1H": 1.75}))) == []
    assert codes(assess(snapshot(), with_params(max_stop_percent={"1H": 1.74}))) == ["stop_distance_too_large"]


def test_minimum_reward_risk_after_fees():
    best = round((3150 - 60) / (1050 + 60), 4)  # TP3 after the assumed fees
    assert codes(assess(snapshot(), with_params(min_reward_risk={"1H": best}))) == []  # inclusive
    assert codes(assess(snapshot(), with_params(min_reward_risk={"1H": best + 0.01}))) == ["insufficient_reward_risk"]
    no_fee = assess(snapshot(), with_params(round_trip_fee_bps=0.0))
    assert [t["reward_risk_after_fees"] for t in no_fee["take_profits"]] == [1.0, 2.0, 3.0]
    short_targets = assess(snapshot(), with_params(take_profit_ratios={"1H": (1.0, 1.5)}))
    assert codes(short_targets) == ["insufficient_reward_risk"]  # 1.5R becomes 1.36 after fees
    assert [t["name"] for t in short_targets["take_profits"]] == ["TP1", "TP2"]


def test_excessive_volatility_is_rejected():
    assert codes(assess(snapshot(**{"market.atr_14": "1800"}), with_params(max_stop_percent={"1H": 8.0}))) == []
    hot = assess(snapshot(**{"market.atr_14": "1801"}), with_params(max_stop_percent={"1H": 8.0}))
    assert codes(hot) == ["excessive_volatility"]  # 3.0017 % > 3 %
    five = codes(assess(snapshot("5m", **{"market.atr_14": "660", "assessment.as_of": "2026-11-28T12:01:00+00:00"}), P))
    assert five == ["excessive_volatility", "stop_distance_too_large"]  # ATR 1.1 % > 1 %; stop 2.2 % > 1.5 %


# ------------------------------------------------------------------ signal, market, macro, funding


def test_a_no_trade_signal_gives_no_trade():
    r = assess(snapshot(decision="NO_TRADE", **{"signal.no_trade_reasons": ["score_below_threshold"]}), P)
    assert (r["decision"], r["direction"], r["stop"], r["take_profits"]) == ("NO_TRADE", None, None, [])
    assert codes(r) == ["signal_no_trade"] and "score_below_threshold" in r["vetoes"][0]["detail"]


def test_the_engine_never_creates_or_flips_a_direction():
    for decision in ("LONG", "SHORT"):
        r = assess(snapshot(decision=decision), P)
        assert r["direction"] == decision
    for blocked in ({"market.atr_14": None}, {"macro.crypto_volatility_risk.level": "critical"}):
        assert assess(snapshot(**blocked), P)["direction"] == "LONG"  # a rejection keeps the signal's direction


@pytest.mark.parametrize("change,code", [
    ({"signal.verified": False}, "signal_integrity_failed"),
    ({"signal.verified": None}, "signal_unverifiable"),
    ({"signal.quality": 59}, "signal_quality_below_minimum"),
    ({"signal.coverage": 0.74}, "signal_coverage_insufficient"),
    ({"assessment.as_of": "2026-11-28T13:00:01+00:00", "market.freshness.status": "FRESH"}, "signal_stale"),
    ({"market.status": "NO_DATA"}, "market_data_unavailable"),
    ({"market.status": "error", "market.error": "OperationalError: down"}, "market_data_unavailable"),
    ({"market.freshness.status": "STALE"}, "market_data_stale"),
    ({"market.candle_count": 99}, "market_data_incomplete"),
    ({"macro.crypto_volatility_risk.level": "high"}, "macro_event_risk"),
    ({"macro.coverage.status": "HORIZON_SHORT"}, "macro_risk_unknown"),
    ({"macro.status": "error", "macro.error": "x"}, "macro_risk_unknown"),
    ({"funding.rate_8h_equivalent": "0.0015"}, "funding_cost_excessive"),
    ({"instrument": {"tick_size": "0"}}, "invalid_instrument_input"),
])
def test_vetoes(change, code):
    r = assess(snapshot(**change), P)
    assert r["decision"] == "REJECTED" and code in codes(r)
    assert all(v["detail"] for v in r["vetoes"]) and r["sizing"]["status"] == "not_computed"


def test_veto_boundaries_are_inclusive():
    assert codes(assess(snapshot(**{"signal.quality": 60, "signal.coverage": 0.75, "market.candle_count": 100}), P)) == []
    assert codes(assess(snapshot(**{"assessment.as_of": "2026-11-28T13:00:00+00:00"}), P)) == []  # exactly 1 bar
    assert codes(assess(snapshot(**{"funding.rate_8h_equivalent": "0.00149"}), P)) == []  # a caution, not a veto


def test_a_signal_assessed_before_its_as_of_is_stale():
    assert "signal_stale" in codes(assess(snapshot(**{"assessment.as_of": "2026-11-28T11:59:00+00:00"}), P))


def test_macro_and_funding_cautions_reduce_suitability():
    r = assess(snapshot(**{"macro.crypto_volatility_risk.level": "elevated"}), P)
    assert (r["decision"], r["suitability"], [c["code"] for c in r["cautions"]]) == ("REDUCED", 0.5, ["macro_elevated"])
    r = assess(snapshot(**{"funding.rate_8h_equivalent": "0.0005"}), P)
    assert (r["decision"], r["suitability"]) == ("REDUCED", 0.75)
    r = assess(snapshot(**{"market.volatility_state": "HIGH_VOLATILITY", "market.atr_percentile": 95.0,
                           "macro.crypto_volatility_risk.level": "elevated"}), P)
    assert r["suitability"] == 0.25 and r["decision"] == "REDUCED"
    assert CAUTIONS == {"high_volatility": 0.5, "macro_elevated": 0.5, "funding_against": 0.75}


def test_funding_direction():
    assert codes(assess(snapshot(decision="SHORT", **{"funding.rate_8h_equivalent": "-0.0015"}), P)) == [
        "funding_cost_excessive"]  # shorts pay negative funding
    favourable = assess(snapshot(**{"funding.rate_8h_equivalent": "-0.002"}), P)  # longs are paid
    assert favourable["decision"] == "APPROVED" and favourable["funding"]["cost_against_position_8h"] == D("-0.002")
    unknown = assess(snapshot(**{"funding.status": "NO_DATA"}), P)
    assert unknown["decision"] == "APPROVED" and unknown["funding"]["evaluated"] is False


def test_macro_coverage_can_be_relaxed_and_the_block_level_raised():
    assert codes(assess(snapshot(**{"macro.coverage.status": "HORIZON_SHORT"}),
                        with_params(require_macro_coverage=False))) == []
    r = assess(snapshot(**{"macro.crypto_volatility_risk.level": "high"}), with_params(macro_block_level="critical"))
    assert r["decision"] == "APPROVED" and r["cautions"] == []  # high below critical: no veto, not "elevated"


# ------------------------------------------------------------------ position sizing (hypothetical accounts)


def test_missing_account_inputs_give_no_size():
    r = assess(snapshot(), P)
    sz = r["sizing"]
    assert (r["decision"], sz["status"], sz["missing_inputs"]) == ("APPROVED", "unavailable",
                                                                    ["account_equity", "risk_percent"])
    assert "never assumes" in sz["reasons"][0]["detail"] and "quantity_base" not in sz
    equity_only = assess(snapshot(account={**ACCOUNT, "risk_percent": None}), P)["sizing"]
    assert equity_only["missing_inputs"] == ["risk_percent"]
    required = assess(snapshot(), with_params(require_sizing=True))
    assert required["decision"] == "REJECTED" and codes(required) == ["position_size_unavailable"]


def test_the_sizing_formula():
    sz = assess(snapshot(account=ACCOUNT), P)["sizing"]
    # risk 10000 x 1 % = 100; loss per unit = stop distance 1050 + fee 60 = 1110; 100 / 1110 = 0.09009009...
    assert (sz["status"], sz["risk_amount"], sz["loss_per_unit"], sz["fee_per_unit"]) == ("ok", D(100), D(1110),
                                                                                          D(60))
    assert sz["quantity_base"] == D("0.09009009")  # rounded DOWN to 1e-8
    assert sz["notional"] == D("5405.40540000") and sz["exposure_percent"] == 54.0541
    assert sz["actual_risk_amount"] == D("99.99999990") and sz["actual_risk_amount"] <= sz["risk_amount"]
    assert sz["contracts"] is None and sz["margin_estimate"] is None and "lot size" in sz["notes"][0]
    assert sz["effective_leverage"] == 0.5405 and sz["aggregate_risk"]["evaluated"] is False


@pytest.mark.parametrize("value,lot,contracts,quantity", [("0.01", "0.01", "9.00", "0.09"), ("0.01", "1", "9", "0.09"),
                                                          ("0.001", "1", "90", "0.09"), ("0.0001", "10", "900", "0.09"),
                                                          ("0.1", "1", "0", None)])
def test_contract_multipliers_and_lot_rounding(value, lot, contracts, quantity):
    sz = assess(snapshot(account=ACCOUNT, instrument={"contract_value": value, "lot_size": lot}), P)["sizing"]
    if quantity is None:
        assert sz["status"] == "blocked" and sz["reasons"][0]["code"] == "position_rounds_to_zero"
        return
    assert sz["contracts"] == D(contracts) and sz["quantity_base"] == D(quantity)
    assert sz["actual_risk_amount"] == D("99.9") and sz["notional"] == D(5400)


def test_minimum_size_and_incomplete_specifications():
    r = assess(snapshot(account={**ACCOUNT, "equity": "1000"},
                        instrument={"contract_value": "0.01", "lot_size": "0.01", "min_size": "1"}), P)
    assert r["decision"] == "REJECTED" and codes(r) == ["position_size_unavailable"]
    assert r["sizing"]["reasons"][0]["code"] == "below_minimum_size"
    for spec in ({"lot_size": "0.01"}, {"min_size": "1"}):
        partial = assess(snapshot(account=ACCOUNT, instrument=spec), P)["sizing"]
        assert partial["reasons"][0]["code"] == "incomplete_contract_specification", spec
    bad = assess(snapshot(account=ACCOUNT, instrument={"contract_value": "-1"}), P)["sizing"]
    assert bad["reasons"][0]["code"] == "invalid_instrument_input"


def test_risk_percent_boundaries():
    assert assess(snapshot(account={**ACCOUNT, "risk_percent": "1.0"}), P)["sizing"]["status"] == "ok"  # = maximum
    over = assess(snapshot(account={**ACCOUNT, "risk_percent": "1.01"}), P)
    assert codes(over) == ["position_size_unavailable"] and over["sizing"]["reasons"][0]["code"] == \
        "risk_percent_above_maximum"
    for bad in ("0", "-1", "x"):
        sz = assess(snapshot(account={**ACCOUNT, "risk_percent": bad}), P)["sizing"]
        assert sz["reasons"][0]["code"] == "invalid_account_input", bad
    for bad in ({"equity": "0"}, {"leverage": "0.5"}, {"open_risk_percent": "-1"}):
        assert assess(snapshot(account={**ACCOUNT, **bad}), P)["sizing"]["status"] == "blocked"


def test_leverage_limits():
    for lev, cap in (("3.01", "engine_max_leverage"), ("5", "engine_max_leverage")):
        sz = assess(snapshot(account={**ACCOUNT, "leverage": lev}), P)["sizing"]
        assert sz["reasons"][0]["code"] == "leverage_above_maximum" and cap in sz["reasons"][0]["detail"]
    sz = assess(snapshot(account={**ACCOUNT, "leverage": "2"}, instrument={"max_leverage": "1.5"}), P)["sizing"]
    assert sz["reasons"][0]["code"] == "leverage_above_maximum" and "instrument_max_leverage" in sz["reasons"][0]["detail"]
    ok = assess(snapshot(account={**ACCOUNT, "leverage": "3"}), P)["sizing"]
    assert ok["status"] == "ok" and ok["margin_estimate"] == D("1801.80180000")  # 5405.4054 / 3, rounded up


def test_leverage_caps_the_notional_and_never_reduces_the_risk_estimate():
    """A tight stop wants a large position: the leverage cap reduces the quantity (and the real risk with it)."""
    tight = {"market.atr_14": "240", "account": {**ACCOUNT, "leverage": "1"}}  # stop 420 (0.7 %)
    sz = assess(snapshot(**tight), P)["sizing"]
    # uncapped: 100 / (420 + 60) = 0.2083 -> 12500 USDT = 125 % of equity > 1 x leverage = 100 %
    assert sz["status"] == "reduced" and sz["requested_exposure_percent"] == 125.0
    assert sz["allowed_exposure_percent"] == 100.0 and sz["binding_exposure_cap"] == "leverage"
    assert sz["quantity_base"] == D("0.16666666") and sz["notional"] <= D(10000)
    assert sz["actual_risk_percent"] < 1.0 and sz["adjustments"][0]["code"] == "exposure_capped"
    assert assess(snapshot(**tight), P)["decision"] == "REDUCED"
    assert sz["margin_estimate"] == D("9999.99960000")  # notional / leverage 1: leverage changes the margin, not the risk


def test_exposure_cap():
    sz = assess(snapshot(account=ACCOUNT), with_params(max_exposure_percent=50.0))["sizing"]
    assert sz["status"] == "reduced" and sz["binding_exposure_cap"] == "max_exposure_percent"
    assert sz["quantity_base"] == D("0.08333333") and sz["exposure_percent"] <= 50.0


def test_aggregate_risk_budget():
    capped = assess(snapshot(account={**ACCOUNT, "open_risk_percent": "2.5"}), P)["sizing"]
    assert capped["status"] == "reduced" and capped["risk_percent_applied"] == 0.5
    assert capped["adjustments"][0]["code"] == "aggregate_risk_capped" and capped["risk_amount"] == D(50)
    gone = assess(snapshot(account={**ACCOUNT, "open_risk_percent": "3"}), P)
    assert gone["sizing"]["reasons"][0]["code"] == "aggregate_risk_exhausted" and gone["decision"] == "REJECTED"
    room = assess(snapshot(account={**ACCOUNT, "open_risk_percent": "1.5"}), P)["sizing"]
    assert room["status"] == "ok" and room["aggregate_risk"]["remaining_percent"] == D("1.5")


def test_cautions_reduce_the_risk_used_for_sizing():
    sz = assess(snapshot(account=ACCOUNT, **{"market.volatility_state": "HIGH_VOLATILITY"}), P)["sizing"]
    assert sz["status"] == "reduced" and sz["risk_percent_applied"] == 0.5 and sz["risk_amount"] == D(50)


def test_sizing_never_exceeds_the_budget_or_the_caps():
    rng = random.Random(7)
    for _ in range(300):
        equity = D(str(rng.choice([50, 500, 2000, 10000, 250000]))) + D(rng.randint(0, 99)) / 100
        risk = D(rng.randint(1, 100)) / 100
        entry = D(str(rng.choice([0.05, 1.7, 250, 3100, 60000, 98000.5])))
        stop_distance = entry * D(rng.randint(5, 400)) / 10000
        lev = rng.choice([None, "1", "2", "3"])
        account = {"equity": str(equity), "risk_percent": str(risk), "leverage": lev, "open_risk_percent": None}
        sz = size_position(entry=entry, stop_distance=stop_distance, fee=entry * D("0.001"), account=account,
                           instrument={}, params=P, suitability=1.0)
        if sz["status"] == "blocked":
            assert sz["reasons"][0]["code"] == "position_rounds_to_zero"
            continue
        assert sz["actual_risk_amount"] <= equity * risk / 100 + D("1e-8")
        cap = min(D(200), D(lev or "3") * 100)
        assert sz["quantity_base"] * entry <= equity * cap / 100 + D("1e-8")
        assert sz["quantity_base"] > 0


# ------------------------------------------------------------------ determinism and contract


def test_determinism_and_json_stability():
    from app.derivatives.api import exact_json

    a = exact_json(assess(snapshot(account=ACCOUNT), P))
    b = exact_json(assess(json.loads(json.dumps(snapshot(account=ACCOUNT))),
                          RiskParams.from_dict(json.loads(json.dumps(P.as_dict())))))
    assert a == b and json.loads(json.dumps(a)) == a


def test_the_input_snapshot_is_not_mutated():
    snap = snapshot(account=ACCOUNT, **{"market.swing_lows": [{"time": "2026-11-28T09:00:00+00:00", "price": "58500"}]})
    before = copy.deepcopy(snap)
    assess(snap, P)
    assert snap == before


def test_parameters_contract():
    d = P.as_dict()
    assert RiskParams.from_dict(d) == P
    del d["max_leverage"]
    with pytest.raises(ValueError, match="missing"):
        RiskParams.from_dict(d)
    with pytest.raises(ValueError, match="unknown"):
        RiskParams.from_dict({**P.as_dict(), "extra": 1})
    with pytest.raises(ValueError, match="risk rules apply"):
        assess(snapshot(**{"signal.timeframe": "30m"}), P)
    desc = rules_description(P)
    assert desc["rules_version"] == RULES_VERSION and desc["timeframes"] == list(TIMEFRAMES)
    assert set(desc["formulas"]) >= {"stop", "targets", "quantity", "margin_estimate"} and list(DECISIONS) == [
        "APPROVED", "REDUCED", "REJECTED", "NO_TRADE"]


def test_every_result_says_what_it_is_not():
    r = assess(snapshot(), P)
    assert "not a guaranteed maximum loss" in r["not_a_guarantee"] and "not backtested" in r["unvalidated"]
    assert r["execution_costs"]["spread"].startswith("not measured") and "no liquidity" in r["execution_costs"][
        "liquidity"]
    text = json.dumps(r, default=str).lower()
    assert "probability" not in text and "win rate" not in text and "expected return" not in text


# ------------------------------------------------------------------ settings


def test_settings_defaults_and_partial_overrides():
    s = Settings(_env_file=None)
    assert RiskParams.from_settings(s) == P
    s = Settings(_env_file=None, risk_stop_atr_multiple={"1h": 2.5}, risk_take_profit_ratios={"4h": [1, 1.5]})
    assert s.risk_stop_atr_multiple == {"5m": 2.0, "15m": 2.0, "1H": 2.5, "4H": 1.5}
    assert s.risk_take_profit_ratios["4H"] == [1.0, 1.5] and s.risk_take_profit_ratios["5m"] == [1.0, 2.0, 3.0]
    assert s.risk_account_risk_percent is None and s.risk_account_leverage is None  # never a default account


@pytest.mark.parametrize("bad,message", [
    ({"risk_stop_atr_multiple": {"30m": 2}}, "unknown timeframes"),
    ({"risk_stop_atr_multiple": {"1h": 2, "1H": 3}}, "given twice"),
    ({"risk_stop_atr_multiple": {"5m": 0.4}}, "risk_stop_atr_multiple"),
    ({"risk_min_stop_percent": {"1H": 4.0}}, "risk_min_stop_percent"),
    ({"risk_max_stop_percent": {"4H": 51}}, "risk_min_stop_percent"),
    ({"risk_max_atr_percent": {"5m": 0}}, "risk_max_atr_percent"),
    ({"risk_take_profit_ratios": {"1H": [2, 1]}}, "risk_take_profit_ratios"),
    ({"risk_take_profit_ratios": {"1H": []}}, "risk_take_profit_ratios"),
    ({"risk_min_reward_risk": {"1H": 11}}, "risk_min_reward_risk"),
    ({"risk_max_signal_age_bars": {"1H": 0}}, "risk_max_signal_age_bars"),
    ({"risk_round_trip_fee_bps": 201}, "risk_round_trip_fee_bps"),
    ({"risk_min_signal_coverage": 0}, "risk_min_signal_coverage"),
    ({"risk_macro_block_level": "low"}, "risk_macro_block_level"),
    ({"risk_funding_caution_8h": 0.002}, "risk funding limits"),
    ({"risk_min_candles": 29}, "risk_min_candles"),
    ({"risk_max_risk_percent": 5.01}, "risk_max_risk_percent"),
    ({"risk_max_risk_percent": 0}, "risk_max_risk_percent"),
    ({"risk_max_leverage": 21}, "risk_max_leverage"),
    ({"risk_max_leverage": 0.5}, "risk_max_leverage"),
    ({"risk_max_exposure_percent": 0.5}, "risk_max_exposure_percent"),
    ({"risk_max_aggregate_risk_percent": 0.5}, "risk_max_aggregate_risk_percent"),
    ({"risk_structure_max_atr": 0.4}, "risk_structure_max_atr"),
    ({"risk_structure_buffer_atr": 3}, "risk_structure_buffer_atr"),
    ({"risk_structure_max_age_bars": 4}, "risk_structure_max_age_bars"),
    ({"risk_account_risk_percent": 1.5}, "risk_account_risk_percent"),
    ({"risk_account_leverage": 4}, "risk_account_leverage"),
    ({"risk_max_signals_per_run": 0}, "risk_max_signals_per_run"),
    ({"risk_round_trip_fee_bps": float("nan")}, "finite"),
])
def test_settings_validation(bad, message):
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, **bad)


def test_settings_inclusive_limits_are_valid():
    s = Settings(_env_file=None, risk_max_risk_percent=5, risk_max_aggregate_risk_percent=5, risk_max_leverage=20,
                 risk_account_risk_percent=5, risk_account_leverage=20, risk_funding_veto_8h=0.01,
                 risk_stop_atr_multiple={"5m": 10}, risk_take_profit_ratios={"1H": [20]})
    assert RiskParams.from_settings(s).max_leverage == 20
