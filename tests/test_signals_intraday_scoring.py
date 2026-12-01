"""Stage 12: the short-timeframe (5m / 15m) scoring rules - pure. Decisions, timeframe alignment, countertrend
handling, missing / stale context, the cost floor, noise cautions, the caution-only AI, boundaries, determinism and the
rules registry (the 1H / 4H rules are untouched). No database, no network."""

import copy
import json

import pytest

from app.signals import rules, scoring, scoring_intraday
from app.signals.scoring_intraday import PENALTIES, RULES_VERSION, IntradayParams, score
from tests.signals_helpers import AS_OF, BASE_INPUTS, news_item, settings, tf_analysis

P = IntradayParams()


def primary(classification="BULLISH_TREND", votes=3, *, timeframe="5m", rsi=60.0, macd=5.0, atr=0.3,
            volume="NORMAL_VOLUME", volatility="NORMAL_VOLATILITY", breakouts=(), fresh=True):
    out = tf_analysis(classification, votes, timeframe=timeframe, rsi=rsi, macd=macd, volatility=volatility, fresh=fresh)
    out.update({"atr_percent": atr, "volume_state": volume, "breakouts": list(breakouts),
                "data_quality": {"missing_candles": 0, "gaps": 0, "excluded_before_last_gap": 0}})
    return out


def ctx(classification="BULLISH_TREND", votes=3, *, timeframe="1h", fresh=True, status="OK"):
    return tf_analysis(classification, votes, timeframe=timeframe, fresh=fresh, status=status)


def intraday(timeframe="5m", **changes):
    """A clear 5m (or 15m) LONG; derivatives price/OI UNSUPPORTED at that bar size, as Stage 7.5 reports today."""
    out = copy.deepcopy(BASE_INPUTS)
    out["instrument"]["timeframe"] = timeframe
    context = {"15m": ctx(timeframe="15m"), "1h": ctx(), "4h": ctx(timeframe="4h")}
    if timeframe == "15m":
        del context["15m"]
    out["technical"] = {"status": "available", "primary": primary(timeframe=timeframe), "context": context}
    out["derivatives"]["horizon"] = "1h"
    out["derivatives"]["price_oi"] = {"status": "UNSUPPORTED", "reason": f"'{timeframe}' has no verified candle mapping",
                                      "combination": None, "note": None, "price_change_percent": None,
                                      "oi_change_percent": None}
    for path, value in changes.items():
        node = out
        keys = path.split(".")
        for k in keys[:-1]:
            node = node[k]
        node[keys[-1]] = value
    return out


SHORT = {"technical.primary": primary("BEARISH_TREND", -3, rsi=40.0, macd=-5.0),
         "technical.context.15m": ctx("BEARISH_TREND", -3, timeframe="15m"),
         "technical.context.1h": ctx("BEARISH_TREND", -3), "technical.context.4h": ctx("BEARISH_TREND", -3, timeframe="4h")}


def reasons(r):
    return [x["rule"] for x in r["no_trade_reasons"]]


def cautions(r):
    return [c["rule"] for c in r["cautions"]]


# ------------------------------------------------------------------ decisions and alignment


def test_a_clear_5m_long_without_derivatives():
    r = score(intraday(), P)
    assert (r["decision"], r["score"], r["raw_score"], r["coverage"], r["agreement"], r["quality"]) == (
        "LONG", 100, 1.0, 0.75, 1.0, 75)
    assert r["rules_version"] == RULES_VERSION and r["timeframe"] == "5m"
    der = r["components"]["derivatives"]
    assert der["status"] == "missing" and "UNSUPPORTED" in der["reason"] and der["contribution"] is None
    al = r["timeframe_alignment"]
    assert (al["agreeing"], al["conflicting"], al["missing"], al["countertrend"], al["confirmation_strength"]) == (
        ["15m", "1h", "4h"], [], [], False, 1.0)
    assert r["explanation"]["missing"][0].startswith("derivatives: missing")
    assert "experimental" in r["explanation"] and r["experimental"].startswith("Short-timeframe signals are experimental")


def test_a_clear_short_and_a_15m_signal():
    assert (score(intraday(**SHORT), P)["decision"], score(intraday(**SHORT), P)["score"]) == ("SHORT", -100)
    r15 = score(intraday("15m"), P)
    assert r15["decision"] == "LONG" and list(r15["timeframe_alignment"]["timeframes"]) == ["1h", "4h"]


def test_derivatives_count_when_stage_7_5_supports_them():
    r = score(intraday(**{"derivatives.price_oi": {**BASE_INPUTS["derivatives"]["price_oi"]}}), P)
    assert r["coverage"] == 1.0 and r["components"]["derivatives"]["score"] == 1.0 and r["quality"] == 100


def test_the_alignment_component():
    mixed = score(intraday(**{"technical.context.15m": ctx("SIDEWAYS", 1, timeframe="15m"),
                              "technical.context.4h": ctx("BEARISH_TREND", -2, timeframe="4h")}), P)
    a = mixed["components"]["alignment"]
    assert a["score"] == round((0 + 0.4 - 0.3) / 1.0, 4)
    al = mixed["timeframe_alignment"]
    assert (al["agreeing"], al["conflicting"], al["neutral"], al["countertrend"]) == (["1h"], ["4h"], ["15m"], True)
    assert al["timeframes"]["4h"]["agrees"] is False and al["timeframes"]["15m"]["agrees"] is False
    assert cautions(mixed) == ["countertrend"] and reasons(mixed) == ["score_below_threshold"]  # 0.58 x 0.7 -> 41


def test_the_15m_context_weights():
    r = score(intraday("15m", **{"technical.context.4h": ctx("SIDEWAYS", 0, timeframe="4h")}), P)
    assert r["components"]["alignment"]["score"] == 0.5  # 1h 0.5 x +1, 4h 0.5 x 0
    assert {k: v["weight"] for k, v in r["timeframe_alignment"]["timeframes"].items()} == {"1h": 0.5, "4h": 0.5}
    five = score(intraday(**{"technical.context.4h": ctx("SIDEWAYS", 0, timeframe="4h")}), P)
    assert {k: v["weight"] for k, v in five["timeframe_alignment"]["timeframes"].items()} == {"15m": 0.3, "1h": 0.4,
                                                                                               "4h": 0.3}


def test_technical_without_momentum_is_the_trend_part():
    no_momentum = primary(rsi=None, macd=None)
    no_momentum["rsi_14"]["status"] = no_momentum["macd_histogram"]["status"] = "INSUFFICIENT_DATA"
    r = score(intraday(**{"technical.primary": no_momentum}), P)
    assert r["components"]["technical"]["score"] == 1.0 and r["decision"] == "LONG"
    half = primary("BULLISH_TREND", 2, rsi=None, macd=None)  # trend 2/3 alone, not halved
    half["rsi_14"]["status"] = half["macd_histogram"]["status"] = "INSUFFICIENT_DATA"
    assert score(intraday(**{"technical.primary": half}), P)["components"]["technical"]["score"] == round(2 / 3, 4)


@pytest.mark.parametrize("change,why", [({"status": "NO_DATA"}, "NO_DATA"), ({"fresh": False}, "STALE"),
                                        ({"status": "ERROR"}, "ERROR"),
                                        ({"status": "INSUFFICIENT_DATA"}, "INSUFFICIENT_DATA")])
def test_missing_or_stale_context_is_reported_and_excluded(change, why):
    status = change.get("status", "OK")
    four = ctx(timeframe="4h", fresh=change.get("fresh", True), status=status)
    r = score(intraday(**{"technical.context.4h": four}), P)
    tf = r["timeframe_alignment"]["timeframes"]["4h"]
    assert (tf["status"], tf["reason"], tf["direction"], tf["agrees"]) == ("missing", why, None, None)
    assert r["timeframe_alignment"]["missing"] == ["4h"] and r["timeframe_alignment"]["confirmation_strength"] == 0.7
    assert r["components"]["alignment"]["score"] == 1.0 and r["decision"] == "LONG"
    assert any(m.startswith("4h context") for m in r["explanation"]["missing"])


def test_no_usable_context_gives_no_trade():
    gone = {f"technical.context.{k}": ctx(timeframe=k, status="NO_DATA") for k in ("15m", "1h", "4h")}
    r = score(intraday(**gone), P)
    assert r["components"]["alignment"]["status"] == "missing" and r["coverage"] == 0.4
    assert set(reasons(r)) == {"required_component_missing", "coverage_below_minimum", "quality_below_minimum"}


@pytest.mark.parametrize("change,rule", [
    ({"technical.primary.status": "NO_DATA"}, "required_component_missing"),
    ({"technical.primary.freshness.status": "STALE"}, "required_component_stale"),
    ({"technical.primary.status": "ERROR"}, "required_component_error"),
    ({"technical.status": "error"}, "required_component_error"),
])
def test_signal_timeframe_problems_give_no_trade(change, rule):
    r = score(intraday(**change), P)
    assert r["decision"] == "NO_TRADE" and rule in reasons(r)


# ------------------------------------------------------------------ countertrend


def test_one_broader_trend_against_is_a_penalised_countertrend():
    r = score(intraday(**{"technical.context.4h": ctx("BEARISH_TREND", -3, timeframe="4h")}), P)
    assert cautions(r) == ["countertrend"] and r["cautions"][0]["penalty"] == PENALTIES["countertrend"] == 0.3
    raw = round((0.4 * 1.0 + 0.35 * 0.4) / 0.75, 4)
    assert r["raw_score"] == raw and r["score"] == round(raw * 0.7 * 100) == 50
    assert r["decision"] == "LONG" and "COUNTERTREND" in r["explanation"]["summary"]  # exactly at the threshold


def test_both_broader_trends_against_block_the_signal():
    against = {"technical.context.1h": ctx("BEARISH_TREND", -3), "technical.context.4h": ctx("BEARISH_TREND", -3,
                                                                                              timeframe="4h")}
    r = score(intraday(**against), P)
    assert "countertrend_blocked" in reasons(r) and r["decision"] == "NO_TRADE"
    assert cautions(r) == []  # the block replaces the caution: not counted twice
    assert r["timeframe_alignment"]["conflicting"] == ["1h", "4h"] and r["timeframe_alignment"]["countertrend"]
    relaxed = score(intraday(**against), IntradayParams(block_full_countertrend=False))
    assert "countertrend_blocked" not in reasons(relaxed) and cautions(relaxed) == ["countertrend"]
    assert r["explanation"]["risks"][-1] == "both the 1h and the 4h trend point the other way"


def test_a_sideways_broader_trend_is_not_countertrend():
    r = score(intraday(**{"technical.context.1h": ctx("SIDEWAYS", 0), "technical.context.4h": ctx("SIDEWAYS", 0,
                                                                                                  timeframe="4h")}), P)
    assert not r["timeframe_alignment"]["countertrend"] and "countertrend" not in cautions(r)


# ------------------------------------------------------------------ costs, noise and risk


def test_the_cost_floor():
    assert reasons(score(intraday(**{"technical.primary.atr_percent": 0.19}), P)) == ["volatility_below_cost_floor"]
    assert score(intraday(**{"technical.primary.atr_percent": 0.2}), P)["decision"] == "LONG"  # 2 x 0.10 %, inclusive
    assert reasons(score(intraday(**{"technical.primary.atr_percent": None}), P)) == ["cost_check_unavailable"]
    cheap = IntradayParams(round_trip_fee_bps=5.0)
    assert score(intraday(**{"technical.primary.atr_percent": 0.11}), cheap)["decision"] == "LONG"
    costs = score(intraday(), P)["execution_costs"]
    assert costs["validated_against_execution_costs"] is False and costs["spread"].startswith("not measured")
    assert costs["slippage"].startswith("not measured") and "assumption" in costs["fee_basis"]
    assert (costs["assumed_round_trip_fee_percent"], costs["cost_floor_percent"], costs["atr_covers_cost_floor"]) == (
        0.1, 0.2, True)


@pytest.mark.parametrize("change,rule,penalty", [
    ({"technical.primary.volatility_state": "HIGH_VOLATILITY"}, "high_volatility", 0.20),
    ({"technical.primary.volume_state": "VOLUME_CONTRACTION"}, "low_volume", 0.15),
    ({"technical.primary.breakouts": [{"type": "CLOSE_ABOVE_RECENT_RANGE", "time": "t", "volume_above_average": False}]},
     "unconfirmed_breakout", 0.15),
    ({"technical.primary.breakouts": [{"type": "CLOSE_ABOVE_RECENT_RANGE", "time": "t", "volume_above_average": None}]},
     "unconfirmed_breakout", 0.15),
    ({"derivatives.funding.rate_8h_equivalent": "0.0005"}, "funding_crowded", 0.25),
    ({"derivatives.long_short.to_long_share": "0.8"}, "long_short_crowded", 0.15),
    ({"technical.primary.rsi_14.value": 70.0}, "rsi_overextended", 0.15),
    ({"news.items": [news_item("bearish", (100, 100, 100, 100))]}, "news_against_direction", 0.15),
    ({"ai.classifications": [{"id": 1, "importance": "high", "category": "listing", "market_wide": True,
                              "assets": []}]}, "ai_high_importance_news", 0.10),
])
def test_cautions(change, rule, penalty):
    r = score(intraday(**change), P)
    assert cautions(r) == [rule] and r["cautions"][0]["penalty"] == penalty
    assert r["score"] == round(100 * (1 - penalty))


def test_cautions_that_do_not_apply():
    confirmed = [{"type": "CLOSE_ABOVE_RECENT_RANGE", "time": "t", "volume_above_average": True},
                 {"type": "CLOSE_BELOW_RECENT_RANGE", "time": "t", "volume_above_average": False}]  # the other way
    assert cautions(score(intraday(**{"technical.primary.breakouts": confirmed}), P)) == []
    assert cautions(score(intraday(**{"news.items": [news_item("bearish")]}), P)) == ["news_against_direction"]  # -0.72
    weak_news = [news_item("bearish", (50, 50, 50, 100))]  # weight 12.5 -> strength 0.125
    assert cautions(score(intraday(**{"news.items": weak_news}), P)) == []
    assert cautions(score(intraday(**{"news.items": [news_item("bullish")]}), P)) == []
    against = intraday(**{"news.items": [news_item("bearish")]})
    strength = abs(score(against, P)["components"]["news"]["score"])
    assert cautions(score(against, IntradayParams(news_against_min=strength))) == ["news_against_direction"]  # inclusive
    assert cautions(score(against, IntradayParams(news_against_min=round(strength + 0.01, 4)))) == []
    assert score(intraday(**{"news.items": [news_item("bearish", (100, 100, 100, 100))]}), P)["components"]["news"][
        "weight"] == 0.0  # news is never directional on short timeframes


def test_macro_risk_on_short_timeframes():
    elevated = intraday(**{"macro.crypto_volatility_risk": {"score": 30, "level": "elevated"}})
    assert reasons(score(elevated, P)) == ["event_risk"]  # the short-timeframe default blocks at elevated
    relaxed = score(elevated, IntradayParams(macro_block_level="high"))
    assert relaxed["decision"] == "LONG" and cautions(relaxed) == ["macro_elevated"] and relaxed["score"] == 90
    assert reasons(score(intraday(**{"macro.coverage.status": "HORIZON_SHORT"}), P)) == ["macro_risk_unknown"]


def test_ai_is_caution_only_on_short_timeframes():
    ai = {"ai.classifications": [{"id": 9, "importance": "high", "category": "listing", "market_wide": False,
                                  "assets": ["BTC"]}]}
    for v in ({}, SHORT, {"technical.context.4h": ctx("BEARISH_TREND", -3, timeframe="4h")},
              {"technical.primary.atr_percent": 0.1}, {"technical.primary": primary("SIDEWAYS", 0, rsi=50, macd=0)}):
        without, with_ai = score(intraday(**v), P), score(intraday(**{**v, **ai}), P)
        assert abs(with_ai["score"] or 0) <= abs(without["score"] or 0) and with_ai["raw_score"] == without["raw_score"]
        assert with_ai["decision"] in (without["decision"], "NO_TRADE")


# ------------------------------------------------------------------ thresholds and determinism


def test_thresholds_are_inclusive():
    one_against = intraday(**{"technical.context.4h": ctx("BEARISH_TREND", -3, timeframe="4h")})  # score 50, quality 75
    assert score(one_against, P)["decision"] == "LONG"
    assert reasons(score(one_against, IntradayParams(min_abs_score=51))) == ["score_below_threshold"]
    assert score(intraday(), IntradayParams(min_quality=75))["decision"] == "LONG"
    assert reasons(score(intraday(), IntradayParams(min_quality=76))) == ["quality_below_minimum"]
    assert score(intraday(), IntradayParams(min_coverage=0.75))["decision"] == "LONG"
    assert reasons(score(intraday(), IntradayParams(min_coverage=0.76))) == ["coverage_below_minimum"]
    opposed = intraday(**{"technical.primary": primary("SIDEWAYS", 1, rsi=40.0, macd=-5.0)})  # tech -0.5, align +1
    r = score(opposed, P)
    assert r["components"]["technical"]["score"] == -0.5 and "conflicting_factor" in reasons(r)
    assert "conflicting_factor" not in reasons(score(opposed, IntradayParams(conflict_min=0.51)))
    agreement = r["agreement"]
    assert "factors_disagree" not in reasons(score(opposed, IntradayParams(min_agreement=agreement)))
    assert "factors_disagree" in reasons(score(opposed, IntradayParams(min_agreement=agreement + 0.01)))


def test_determinism_and_json_stability():
    a = score(intraday(), P)
    b = score(json.loads(json.dumps(intraday())), IntradayParams.from_dict(json.loads(json.dumps(P.as_dict()))))
    assert a == b and json.loads(json.dumps(a)) == a


def test_no_probability_fields():
    def keys(node):
        if isinstance(node, dict):
            for k, v in node.items():
                yield k
                yield from keys(v)
        elif isinstance(node, list):
            for v in node:
                yield from keys(v)

    found = {k for k in keys(score(intraday(), P)) if any(w in k for w in ("probab", "win_rate", "expected", "profit"))}
    assert found == {"not_a_probability"}


# ------------------------------------------------------------------ registry and settings


def test_the_registry_keeps_the_stage_11_rules_for_1h_and_4h():
    assert rules.TIMEFRAME_RULES == {"5m": RULES_VERSION, "15m": RULES_VERSION, "1H": scoring.RULES_VERSION,
                                     "4H": scoring.RULES_VERSION}
    assert rules.score_for("1H", BASE_INPUTS, scoring.Params()) == scoring.score(BASE_INPUTS, scoring.Params())
    assert rules.score_for("1H", BASE_INPUTS, scoring.Params())["score"] == 80  # the Stage 11 reference LONG
    with pytest.raises(ValueError, match="intraday rules apply"):
        scoring_intraday.score(BASE_INPUTS, P)  # a 1H snapshot is never scored with the short-timeframe rules
    assert rules.recompute("unknown-9", BASE_INPUTS, {}) is None
    assert isinstance(rules.params_for("15m", settings()), IntradayParams)


@pytest.mark.parametrize("text,canonical", [("5m", "5m"), ("15m", "15m"), ("1H", "1H"), ("1h", "1H"), ("4H", "4H"),
                                            ("4h", "4H"), (" 1h ", "1H"), ("1M", None), ("5M", None), ("30m", None),
                                            ("1d", None), ("", None), (None, None)])
def test_timeframe_names(text, canonical):
    assert rules.normalize_timeframe(text) == canonical


def test_params_from_settings_and_validation():
    from pydantic import ValidationError

    p = IntradayParams.from_settings(settings(signal_intraday_min_abs_score=60, signal_intraday_round_trip_fee_bps=8,
                                              signal_intraday_required_components="technical,alignment,derivatives"))
    assert (p.min_abs_score, p.round_trip_fee_bps, p.required_components) == (60, 8.0, ("technical", "alignment",
                                                                                         "derivatives"))
    assert IntradayParams.from_dict(p.as_dict()) == p
    for bad, message in (({"signal_intraday_min_abs_score": 0}, "intraday_min_abs_score"),
                         ({"signal_intraday_required_components": "alignment"}, "intraday_required"),
                         ({"signal_intraday_required_components": "technical,funding"}, "intraday_required"),
                         ({"signal_intraday_required_components": "technical,technical"}, "intraday_required"),
                         ({"signal_intraday_min_abs_score": 101}, "intraday_min_abs_score"),
                         ({"signal_intraday_min_coverage": 0}, "intraday_min_coverage"),
                         ({"signal_intraday_min_coverage": 1.01}, "intraday_min_coverage"),
                         ({"signal_intraday_min_quality": 101}, "intraday_min_quality"),
                         ({"signal_intraday_conflict_min": 0}, "intraday_conflict_min"),
                         ({"signal_intraday_round_trip_fee_bps": 201}, "round_trip_fee"),
                         ({"signal_intraday_macro_block_level": "low"}, "intraday_macro_block_level"),
                         ({"signal_intraday_round_trip_fee_bps": -1}, "round_trip_fee"),
                         ({"signal_intraday_cost_atr_multiple": 99}, "cost_atr_multiple"),
                         ({"signal_intraday_news_against_min": 0}, "news_against_min"),
                         ({"signal_intraday_min_agreement": float("nan")}, "intraday_min_agreement")):
        with pytest.raises(ValidationError, match=message):
            settings(**bad)
    edge = settings(signal_intraday_min_abs_score=1, signal_intraday_min_coverage=1, signal_intraday_round_trip_fee_bps=0,
                    signal_intraday_cost_atr_multiple=50, signal_intraday_news_against_min=1,
                    signal_intraday_macro_block_level="critical", signal_intraday_required_components="technical")
    assert IntradayParams.from_settings(edge).required_components == ("technical",)  # the inclusive limits are valid


def test_rules_description():
    d = rules.description("5m", settings())
    assert d["rules_version"] == RULES_VERSION and d["context_weights"]["5m"] == {"15m": 0.3, "1h": 0.4, "4h": 0.3}
    assert d["verifiable_rules_versions"] == sorted(rules.REGISTRY) and d["experimental"]
    default = rules.description(None, settings())
    assert default["rules_version"] == scoring.RULES_VERSION and default["timeframe_rules"]["5m"] == RULES_VERSION
    assert AS_OF.tzinfo is not None
