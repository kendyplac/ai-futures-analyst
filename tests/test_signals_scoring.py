"""Stage 11: the pure scoring rules - each component, LONG / SHORT / NO TRADE, conflicts, missing and stale data,
risk blocks, cautions, the caution-only AI, explanations and determinism. No database, no network."""

import json

import pytest

from app.signals.scoring import (
    MEANING,
    PENALTIES,
    RULES,
    RULES_VERSION,
    WEIGHTS,
    Params,
    news_factor,
    rules_description,
    score,
    technical_factor,
)
from tests.signals_helpers import BASE_INPUTS, inputs, news_item, settings, tf_analysis

P = Params()
SHORT = {"technical.primary": tf_analysis("BEARISH_TREND", -3, rsi=40.0, macd=-5.0),
         "technical.higher": tf_analysis("BEARISH_TREND", -3, timeframe="4h", rsi=40.0, macd=-5.0),
         "derivatives.price_oi.combination": "price_down_oi_up"}


def rules(result):
    return [r["rule"] for r in result["no_trade_reasons"]]


# ------------------------------------------------------------------ decisions


def test_a_clear_long():
    r = score(inputs(), P)
    assert (r["decision"], r["score"], r["raw_score"], r["quality"], r["coverage"], r["agreement"]) == (
        "LONG", 80, 0.8, 100, 1.0, 1.0)
    assert r["direction"] == "up" and r["cautions"] == [] and r["no_trade_reasons"] == []
    c = r["components"]
    assert (c["technical"]["score"], c["derivatives"]["score"], c["news"]["score"]) == (1.0, 1.0, 0.0)
    assert (c["technical"]["contribution"], c["derivatives"]["contribution"], c["news"]["contribution"]) == (
        0.45, 0.35, 0.0)
    assert c["macro"]["score"] is None and c["ai"]["status"] == "not_applicable"
    assert r["rules_version"] == RULES_VERSION and r["meaning"] == MEANING


def test_a_clear_short():
    r = score(inputs(**SHORT), P)
    assert (r["decision"], r["score"], r["direction"], r["quality"]) == ("SHORT", -80, "down", 100)


@pytest.mark.parametrize("change,rule", [
    ({"technical.primary.status": "NO_DATA"}, "required_component_missing"),
    ({"technical.primary.status": "INSUFFICIENT_DATA"}, "required_component_missing"),
    ({"technical.primary.freshness.status": "STALE"}, "required_component_stale"),
    ({"technical.primary.status": "ERROR"}, "required_component_error"),
    ({"technical.status": "error"}, "required_component_error"),
    ({"technical.primary.trend.classification": "INSUFFICIENT_DATA"}, "required_component_missing"),
    ({"derivatives.price_oi.status": "STALE"}, "required_component_stale"),
    ({"derivatives.price_oi.status": "NO_DATA"}, "required_component_missing"),
    ({"derivatives.price_oi.status": "UNALIGNED"}, "required_component_missing"),
    ({"derivatives.status": "error"}, "required_component_error"),
])
def test_missing_stale_or_failing_required_components_give_no_trade(change, rule):
    r = score(inputs(**change), P)
    assert r["decision"] == "NO_TRADE" and rule in rules(r)
    assert "coverage_below_minimum" in rules(r)  # 0.55 or 0.65 of the weight is left
    component = "technical" if any(k.startswith("technical") for k in change) else "derivatives"
    assert r["components"][component]["contribution"] is None  # excluded, never counted as 0


def test_missing_data_is_never_counted_as_zero():
    r = score(inputs(**{"news.coverage_ok": False}), P)
    assert r["components"]["news"]["status"] == "missing" and r["components"]["news"]["score"] is None
    assert r["coverage"] == 0.8 and r["raw_score"] == 1.0  # (0.45 + 0.35) / 0.8: news excluded, not averaged in
    assert r["decision"] == "LONG" and r["score"] == 100
    none = score(inputs(**{"technical.primary.status": "NO_DATA", "derivatives.price_oi.status": "NO_DATA",
                           "news.status": "error"}), P)
    assert (none["score"], none["raw_score"], none["quality"], none["coverage"]) == (None, None, 0, 0.0)
    assert "no_directional_input" in rules(none)


def test_coverage_minimum_on_its_own():
    p = Params(required_components=("technical",))
    r = score(inputs(**{"derivatives.price_oi.status": "NO_DATA"}), p)
    assert rules(r) == ["coverage_below_minimum"] and r["coverage"] == 0.65


def test_score_below_threshold():
    weak = {"technical.primary": tf_analysis("SIDEWAYS", 1, rsi=50.0, macd=0.0),
            "technical.higher": tf_analysis("SIDEWAYS", 0, timeframe="4h"),
            "derivatives.price_oi.combination": "price_up_oi_down"}
    r = score(inputs(**weak), P)
    assert r["score"] == 18 and rules(r) == ["score_below_threshold"]  # 0.35 x 0.5 = 0.175
    assert score(inputs(**weak), Params(min_abs_score=15))["decision"] == "LONG"


def test_conflicting_factors():
    r = score(inputs(**{"derivatives.price_oi.combination": "price_down_oi_up"}), P)
    assert r["score"] == 10 and r["agreement"] == 0.5625 and r["quality"] == 56
    assert set(rules(r)) == {"score_below_threshold", "factors_disagree", "conflicting_factor", "quality_below_minimum"}
    assert next(x for x in r["no_trade_reasons"] if x["rule"] == "conflicting_factor")["component"] == "derivatives"


def test_a_strong_opposing_component_blocks_on_its_own():
    bearish_news = [news_item("bearish", (100, 100, 100, 100))]  # weight 100: full strength
    r = score(inputs(**{"news.items": bearish_news}), P)
    assert r["components"]["news"]["score"] == -1.0
    assert (r["score"], r["agreement"], r["quality"]) == (60, 0.8, 80)
    assert rules(r) == ["conflicting_factor"]
    assert score(inputs(**{"news.items": bearish_news}), Params(conflict_min=1.01))["decision"] == "LONG"


def test_no_direction_when_everything_is_flat():
    flat = {"technical.primary": tf_analysis("SIDEWAYS", 0, rsi=50.0, macd=0.0),
            "technical.higher": tf_analysis("SIDEWAYS", 0, timeframe="4h"),
            "derivatives.price_oi.combination": None, "derivatives.price_oi.note": "price unchanged"}
    r = score(inputs(**flat), P)
    assert (r["score"], r["direction"], rules(r)) == (0, "none", ["no_direction"])
    assert r["components"]["derivatives"]["evidence"][0]["basis"] == "price unchanged"


# ------------------------------------------------------------------ macro risk


@pytest.mark.parametrize("level,decision,score_", [("none", "LONG", 80), ("low", "LONG", 80),
                                                    ("elevated", "LONG", 72), ("high", "NO_TRADE", 80),
                                                    ("critical", "NO_TRADE", 80)])
def test_event_risk_levels(level, decision, score_):
    r = score(inputs(**{"macro.crypto_volatility_risk": {"score": 60, "level": level}}), P)
    assert (r["decision"], r["score"]) == (decision, score_)
    assert ("event_risk" in rules(r)) is (decision == "NO_TRADE")
    assert (any(c["rule"] == "macro_elevated" for c in r["cautions"])) is (level == "elevated")


def test_the_block_level_is_configurable():
    elevated = inputs(**{"macro.crypto_volatility_risk": {"score": 30, "level": "elevated"}})
    assert score(elevated, Params(macro_block_level="elevated"))["decision"] == "NO_TRADE"
    high = inputs(**{"macro.crypto_volatility_risk": {"score": 60, "level": "high"}})
    assert score(high, Params(macro_block_level="critical"))["decision"] == "LONG"


def test_unknown_macro_risk():
    unknown = inputs(**{"macro.coverage.status": "NO_DATA"})
    r = score(unknown, P)
    assert r["decision"] == "NO_TRADE" and rules(r) == ["macro_risk_unknown"]
    relaxed = score(unknown, Params(require_macro_coverage=False))
    assert relaxed["decision"] == "LONG" and any(m.startswith("macro: missing") for m in relaxed["explanation"]["missing"])
    failed = score(inputs(**{"macro.status": "error"}), Params(require_macro_coverage=False))
    assert failed["decision"] == "NO_TRADE" and rules(failed) == ["macro_risk_unknown"]


# ------------------------------------------------------------------ cautions


@pytest.mark.parametrize("change,rule,expected", [
    ({"derivatives.funding.rate_8h_equivalent": "0.0006"}, "funding_crowded", 60),
    ({"derivatives.long_short.to_long_share": "0.85"}, "long_short_crowded", 68),
    ({"technical.primary.rsi_14.value": 75.0}, "rsi_overextended", 68),
    ({"technical.primary.volatility_state": "HIGH_VOLATILITY"}, "high_volatility", 72),
    ({"ai.classifications": [{"id": 1, "importance": "high", "category": "regulation_policy", "market_wide": True,
                              "assets": []}]}, "ai_high_importance_news", 72),
])
def test_cautions_reduce_the_score(change, rule, expected):
    r = score(inputs(**change), P)
    assert [c["rule"] for c in r["cautions"]] == [rule] and r["cautions"][0]["penalty"] == PENALTIES[rule]
    assert r["score"] == expected and r["raw_score"] == 0.8 and r["decision"] == "LONG"


def test_cautions_against_the_other_side_do_not_apply_and_penalties_multiply():
    assert score(inputs(**{"derivatives.funding.rate_8h_equivalent": "-0.0006"}), P)["cautions"] == []
    assert score(inputs(**{"derivatives.long_short.to_long_share": "0.15"}), P)["cautions"] == []
    short = score(inputs(**{**SHORT, "derivatives.funding.rate_8h_equivalent": "-0.0006",
                            "derivatives.long_short.to_long_share": "0.15"}), P)
    assert [c["rule"] for c in short["cautions"]] == ["funding_crowded", "long_short_crowded"]
    assert short["score"] == round(-0.8 * 0.75 * 0.85 * 100) == -51
    stale_funding = score(inputs(**{"derivatives.funding.status": "STALE",
                                    "derivatives.funding.rate_8h_equivalent": "0.01"}), P)
    assert stale_funding["cautions"] == []  # a not-OK value is never used
    oversold = score(inputs(**{**SHORT, "technical.primary.rsi_14.value": 25.0}), P)
    assert [c["rule"] for c in oversold["cautions"]] == ["rsi_overextended"]


def test_enough_cautions_turn_a_long_into_no_trade():
    r = score(inputs(**{"derivatives.funding.rate_8h_equivalent": "0.001", "derivatives.long_short.to_long_share": "0.9",
                        "technical.primary.rsi_14.value": 80.0, "technical.primary.volatility_state": "HIGH_VOLATILITY"}),
              P)
    assert r["score"] == round(0.8 * 0.75 * 0.85 * 0.85 * 0.9 * 100) == 39
    assert rules(r) == ["score_below_threshold"]


def test_ai_can_only_add_caution():
    ai = {"ai.classifications": [{"id": 9, "importance": "high", "category": "listing", "market_wide": False,
                                  "assets": ["BTC"]}],
          "ai.commentary": {"id": 3, "confidence": "high", "headline": "x"}}
    variants = [{}, SHORT, {"derivatives.price_oi.combination": "price_down_oi_up"},
                {"technical.primary": tf_analysis("SIDEWAYS", 0, rsi=50.0, macd=0.0)},
                {"macro.crypto_volatility_risk": {"score": 60, "level": "high"}}, {"news.coverage_ok": False},
                {"derivatives.price_oi.status": "STALE"}]
    for v in variants:
        without, with_ai = score(inputs(**v), P), score(inputs(**{**v, **ai}), P)
        assert abs(with_ai["score"] or 0) <= abs(without["score"] or 0)
        assert with_ai["decision"] in (without["decision"], "NO_TRADE")
        assert with_ai["raw_score"] == without["raw_score"] and with_ai["components"]["ai"]["score"] is None
    medium = score(inputs(**{"ai.classifications": [{"id": 1, "importance": "medium", "category": "listing",
                                                     "market_wide": False, "assets": ["BTC"]}]}), P)
    assert medium["cautions"] == [] and medium["score"] == 80


# ------------------------------------------------------------------ components


def test_technical_parts():
    f = technical_factor(inputs())
    assert f.score == 1.0 and [e["part"] for e in f.evidence] == ["trend", "momentum", "higher_timeframe"]
    sideways = technical_factor(inputs(**{"technical.primary": tf_analysis("SIDEWAYS", 3, rsi=60.0, macd=5.0)}))
    assert sideways.score == 0.5  # (0 x 0.5 + 1 x 0.25 + 1 x 0.25) / 1: SIDEWAYS (ADX) counts 0 whatever the votes
    no_momentum = inputs(**{"technical.primary.rsi_14.status": "UNSTABLE", "technical.primary.macd_histogram.status":
                            "INSUFFICIENT_DATA"})
    assert technical_factor(no_momentum).score == 1.0  # renormalised over trend + higher timeframe
    stale_higher = technical_factor(inputs(**{"technical.higher.freshness.status": "STALE"}))
    assert stale_higher.score == 1.0 and "(stale)" in stale_higher.evidence[2]["basis"]
    opposite_higher = technical_factor(inputs(**{"technical.higher": tf_analysis("BEARISH_TREND", -2, timeframe="4h")}))
    assert opposite_higher.score == 0.5  # (0.5 + 0.25 - 0.25) / 1
    weak_trend = technical_factor(inputs(**{"technical.primary": tf_analysis("BULLISH_TREND", 2, rsi=50.0, macd=0.0)}))
    assert weak_trend.score == round((0.5 * 2 / 3 + 0.25 * 0 + 0.25 * 1), 4)


def test_news_component():
    assert news_factor(inputs(**{"news.items": [news_item("bullish")]}), P).score == 0.72  # 100 x 80 x 90 x 100 / 1e6
    mixed = news_factor(inputs(**{"news.items": [news_item("bullish"), news_item("bearish", (100, 40, 90, 100))]}), P)
    assert mixed.score == round((72 - 36) / 108, 4)  # strength 1 (108 >= 100)
    with_mixed = news_factor(inputs(**{"news.items": [news_item("bullish"), news_item("mixed")]}), P)
    assert with_mixed.score == round(72 / 144, 4)
    neutral = news_factor(inputs(**{"news.items": [news_item("unknown"), news_item("neutral")]}), P)
    assert neutral.score == 0.0 and neutral.status == "ok"
    assert news_factor(inputs(**{"news.items": [news_item("bullish")]}), Params(news_strength_full=50)).score == 1.0
    assert news_factor(inputs(**{"news.status": "error", "news.error": "boom"}), P).status == "error"


def test_price_oi_combinations():
    for combo, value in (("price_up_oi_up", 1.0), ("price_down_oi_up", -1.0), ("price_up_oi_down", 0.5),
                         ("price_down_oi_down", -0.5), (None, 0.0)):
        r = score(inputs(**{"derivatives.price_oi.combination": combo}), P)
        assert r["components"]["derivatives"]["score"] == value


# ------------------------------------------------------------------ explanation, determinism, rules


def test_explanation():
    r = score(inputs(**{"news.items": [news_item("bearish", (50, 50, 50, 100))],
                        "derivatives.funding.rate_8h_equivalent": "0.0007"}), P)
    e = r["explanation"]
    assert [x.split()[0] for x in e["positive"]] == ["technical", "derivatives"]
    assert [x.split()[0] for x in e["negative"]] == ["news"] and e["neutral"] == [] and e["missing"] == []
    assert e["risks"] and "crowded" in e["risks"][0] and e["summary"].startswith("LONG: score +")
    assert "not a probability" in e["not_a_probability"]
    no = score(inputs(**{"technical.primary.status": "NO_DATA"}), P)["explanation"]
    assert no["summary"].startswith("NO TRADE: required component missing") and no["missing"][0].startswith("technical")
    flat = score(inputs(**{"news.items": []}), P)["explanation"]
    assert flat["neutral"] == ["news +0.00 (weight 0.2)"]


def test_scoring_is_deterministic_and_json_stable():
    a = score(inputs(), P)
    b = score(json.loads(json.dumps(inputs())), Params.from_dict(json.loads(json.dumps(P.as_dict()))))
    assert a == b and json.loads(json.dumps(a)) == a
    assert inputs() == BASE_INPUTS  # the input is not modified


def test_no_probability_or_expected_return_fields():
    def keys(node):
        if isinstance(node, dict):
            for k, v in node.items():
                yield k
                yield from keys(v)
        elif isinstance(node, list):
            for v in node:
                yield from keys(v)

    found = {k for k in keys(score(inputs(), P)) if any(w in k for w in ("probab", "win_rate", "expected", "profit"))}
    assert found == {"not_a_probability"}


def test_params_and_rules_description():
    s = settings(signal_min_abs_score=30, signal_required_components="technical,news", signal_macro_block_level="critical")
    p = Params.from_settings(s)
    assert (p.min_abs_score, p.required_components, p.macro_block_level) == (30, ("technical", "news"), "critical")
    assert Params.from_dict(p.as_dict()) == p
    d = rules_description(p)
    assert d["rules_version"] == RULES_VERSION and d["weights"] == WEIGHTS and sum(WEIGHTS.values()) == 1.0
    assert d["params"]["required_components"] == ["technical", "news"] and d["verifiable_rules_versions"] == sorted(RULES)


@pytest.mark.parametrize("overrides,message", [
    ({"signal_min_abs_score": 0}, "min_abs_score"), ({"signal_min_agreement": 1.5}, "min_agreement"),
    ({"signal_min_coverage": 0}, "min_coverage"), ({"signal_min_quality": 101}, "min_quality"),
    ({"signal_conflict_min": 0}, "conflict_min"), ({"signal_required_components": "derivatives"}, "required"),
    ({"signal_required_components": "technical,ai"}, "required"),
    ({"signal_required_components": "technical,technical"}, "required"),
    ({"signal_macro_block_level": "low"}, "block_level"), ({"signal_funding_crowded_8h": 0.5}, "funding"),
    ({"signal_long_share_crowded": 0.4}, "long_share"), ({"signal_news_strength_full": 0}, "strength"),
    ({"signal_news_hours": 0}, "news_hours"), ({"signal_news_coverage_hours": 1000}, "coverage_hours"),
    ({"signal_max_symbols_per_run": 0}, "symbols"), ({"signal_max_query_items": 1}, "query_items"),
    ({"signal_retention_days": 1}, "retention"), ({"signal_min_agreement": float("nan")}, "min_agreement"),
])
def test_invalid_settings(overrides, message):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match=message):
        settings(**overrides)


# ------------------------------------------------------------------ exact boundaries (found by mutation testing)


def test_thresholds_are_inclusive_where_documented():
    base = score(inputs(), P)  # LONG 80, coverage 1, agreement 1, quality 100
    assert score(inputs(), Params(min_abs_score=80))["decision"] == "LONG"  # |score| >= threshold passes
    assert rules(score(inputs(), Params(min_abs_score=81))) == ["score_below_threshold"]
    news_missing = inputs(**{"news.coverage_ok": False})  # coverage 0.8
    assert score(news_missing, Params(min_coverage=0.8))["decision"] == "LONG"
    assert rules(score(news_missing, Params(min_coverage=0.81))) == ["coverage_below_minimum"]
    bearish = inputs(**{"news.items": [news_item("bearish", (100, 100, 100, 100))]})  # agreement 0.8, quality 80
    assert score(bearish, Params(min_agreement=0.8, conflict_min=1.01))["decision"] == "LONG"
    assert rules(score(bearish, Params(min_agreement=0.81, conflict_min=1.01))) == ["factors_disagree"]
    assert score(bearish, Params(min_quality=80, conflict_min=1.01))["decision"] == "LONG"
    assert rules(score(bearish, Params(min_quality=81, conflict_min=1.01))) == ["quality_below_minimum"]
    assert rules(score(bearish, Params(conflict_min=1.0))) == ["conflicting_factor"]  # |-1.0| >= 1.0 blocks
    weaker = inputs(**{"news.items": [news_item("bearish")]})  # news -0.72
    assert rules(score(weaker, Params(conflict_min=0.72))) == ["conflicting_factor"]
    assert score(weaker, Params(conflict_min=0.73))["decision"] == "LONG"
    assert base["decision"] == "LONG"


def test_caution_boundaries_are_inclusive():
    def cautions(**change):
        return [c["rule"] for c in score(inputs(**change), P)["cautions"]]

    assert cautions(**{"derivatives.funding.rate_8h_equivalent": "0.0005"}) == ["funding_crowded"]
    assert cautions(**{"derivatives.funding.rate_8h_equivalent": "0.000499"}) == []
    assert cautions(**{"derivatives.long_short.to_long_share": "0.8"}) == ["long_short_crowded"]
    assert cautions(**{"derivatives.long_short.to_long_share": "0.799"}) == []
    assert cautions(**{"technical.primary.rsi_14.value": 70.0}) == ["rsi_overextended"]
    assert cautions(**{"technical.primary.rsi_14.value": 69.9}) == []


@pytest.mark.parametrize("rsi,expected", [(55.0, 0.0), (55.1, 1.0), (52.0, 0.0), (45.0, 0.0), (44.9, -1.0)])
def test_rsi_momentum_boundaries(rsi, expected):
    from app.signals.scoring import _momentum_part

    value, _ = _momentum_part(tf_analysis(rsi=rsi, macd=0.0))
    assert value == expected / 2  # the MACD histogram of 0 counts 0
