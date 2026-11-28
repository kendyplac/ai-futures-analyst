"""Universe discovery, conditions, ranking, configuration and rate-limiter thread safety (synthetic)."""

import threading
from datetime import timedelta

import pytest
from pydantic import ValidationError

from app.config.settings import Settings
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.rate_limit import WeightRateLimiter
from app.scanner.conditions import ALL_CONDITIONS, derive_conditions
from app.scanner.ranking import COMPONENTS, score_instrument
from app.scanner.universe import UniverseService, validate_contract
from tests.scanner_helpers import INVALID_CONTRACTS, NOW, ScanAdapter, c

VALID = [c("AAA-USDT-SWAP"), c("BBB-USDT-SWAP"), c("CCC-USDT-SWAP")]


# ------------------------------------------------------------------- universe

def test_contract_validation_reasons():
    reasons = {x.symbol: validate_contract("okx", x) for x in INVALID_CONTRACTS}
    assert reasons == {
        "AAPL-USDT-SWAP": "not_crypto(asset_class=equity)",
        "XAU-USDT-SWAP": "not_crypto(asset_class=commodity)",
        "BTC-USD-SWAP": "not_usdt_quoted(quote_asset=USD)",
        "OLD-USDT-SWAP": "not_trading(status=suspend/normal)",
        "BTC-USDT-260327": "not_perpetual(contract_type=OTHER)",
        "bad_symbol": "invalid_symbol_format",
        "GGG-USDT-SWAP": "metadata_mismatch(symbol vs base asset)",
        "EMPTY-USDT-SWAP": "invalid_base_asset",
    }
    assert validate_contract("okx", VALID[0]) is None
    assert validate_contract("binance_usdm", c("BTCUSDT", base_asset="BTC")) is None
    assert validate_contract("binance_usdm", c("BTC-USDT-SWAP")) == "invalid_symbol_format"
    assert validate_contract("kraken", VALID[0]).startswith("unsupported_exchange")


def test_universe_eligible_excluded_and_liquidity():
    ad = ScanAdapter(VALID + INVALID_CONTRACTS, tickers={"AAA-USDT-SWAP": (2.0, 1000), "BBB-USDT-SWAP": (10.0, 50)})
    snap = UniverseService(ad, 3600, clock=lambda: NOW).get()
    assert [i.symbol for i in snap.eligible] == ["AAA-USDT-SWAP", "BBB-USDT-SWAP", "CCC-USDT-SWAP"]
    assert len(snap.excluded) == len(INVALID_CONTRACTS) and snap.total_listed == 11
    liq = {i.symbol: i.quote_volume_24h for i in snap.eligible}
    assert liq == {"AAA-USDT-SWAP": 2000.0, "BBB-USDT-SWAP": 500.0, "CCC-USDT-SWAP": None}
    assert snap.http_requests == 2 and snap.summary()["excluded_by_reason"]["not_crypto"] == 2


def test_universe_cache_ttl_and_refresh():
    t = {"now": 0.0}
    ad = ScanAdapter(VALID)
    us = UniverseService(ad, 60, clock=lambda: NOW, monotonic=lambda: t["now"])
    us.get(); us.get()
    assert ad.list_calls == 1  # cached
    t["now"] = 61.0
    us.get()
    assert ad.list_calls == 2  # TTL expired
    us.get(refresh=True)
    assert ad.list_calls == 3


def test_universe_ticker_failure_is_not_fatal_and_listing_failure_is():
    ad = ScanAdapter(VALID, ticker_error=ExchangeError(FailureCategory.RATE_LIMITED))
    snap = UniverseService(ad, 60).get()
    assert len(snap.eligible) == 3 and snap.liquidity_error == "rate_limited"
    assert all(i.quote_volume_24h is None for i in snap.eligible)
    bad = ScanAdapter(VALID, fail_on=ExchangeError(FailureCategory.REGIONAL_RESTRICTION))
    with pytest.raises(ExchangeError):
        UniverseService(bad, 60).get()


def test_adapter_without_tickers_still_works():
    class NoTickers(ScanAdapter):
        fetch_tickers = None

    snap = UniverseService(NoTickers(VALID), 60).get()
    assert len(snap.eligible) == 3 and snap.liquidity_error == "unsupported"


# ----------------------------------------------------------------- conditions

def primary(**over):
    base = {
        "trend": {"classification": "BULLISH_TREND", "score": 3, "votes": {}, "reason": "r",
                  "strength": {"adx": 35.0}},
        "volatility": {"state": "HIGH_VOLATILITY", "atr_percentile": 90.0, "percentile_lookback_bars": 100,
                       "atr_percent_of_price": 1.0},
        "volume": {"state": "VOLUME_EXPANSION", "recent_5_to_previous_20_ratio": 2.0, "relative_volume_last_candle": 3.5},
        "structure": {"events": [], "support_zones": [{"distance_percent": 0.5}], "resistance_zones": [{"distance_percent": 3.0}],
                      "consolidation": {"detected": False}, "structure": "EXPANDING"},
        "warnings": [],
    }
    for k, v in over.items():
        base[k] = {**base[k], **v} if isinstance(v, dict) else v
    return base


def names(conds):
    return {x["condition"] for x in conds}


def test_conditions_derived_with_evidence():
    conds = derive_conditions(primary(), {"agreement": "ALIGNED_BULLISH", "timeframes_compared": ["1h", "4h"]}, 1.6)
    assert names(conds) == {"BULLISH_TREND", "STRONG_TREND", "TIMEFRAMES_ALIGNED", "HIGH_VOLATILITY",
                            "VOLATILITY_EXPANSION", "VOLUME_EXPANSION", "ABNORMAL_RELATIVE_VOLUME", "NEAR_SUPPORT",
                            "EXPANDING_RANGE"}
    assert all(x["evidence"] and x["condition"] in ALL_CONDITIONS for x in conds)
    assert "not guaranteed" in next(x for x in conds if x["condition"] == "NEAR_SUPPORT")["evidence"]


def test_condition_thresholds_and_breakout():
    p = primary(trend={"strength": {"adx": 24.9}}, volume={"relative_volume_last_candle": 2.9},
                structure={"events": [{"type": "CLOSE_BELOW_RECENT_RANGE", "time": NOW, "range_lookback_bars": 20}],
                           "support_zones": [{"distance_percent": 1.01}], "consolidation": {"detected": True, "bandwidth_percentile": 5}})
    conds = names(derive_conditions(p, {"agreement": "CONFLICTING", "trend_by_timeframe": {}}, 0.6))
    assert "STRONG_TREND" not in conds and "ABNORMAL_RELATIVE_VOLUME" not in conds and "NEAR_SUPPORT" not in conds
    assert {"RECENT_BREAKOUT_DOWN", "CONSOLIDATION", "TIMEFRAMES_CONFLICTING", "VOLATILITY_CONTRACTION"} <= conds


# -------------------------------------------------------------------- ranking

W = {"trend_strength": 0.25, "trend_consistency": 0.15, "timeframe_agreement": 0.20, "relative_volume": 0.15,
     "volatility": 0.10, "structure": 0.15}


def test_score_components_exact():
    p = primary()
    conds = derive_conditions(p, {"agreement": "ALIGNED_BULLISH"}, None)
    r = score_instrument(p, {"agreement": "ALIGNED_BULLISH"}, conds, W, {})
    comp = {k: v["value"] for k, v in r["components"].items()}
    assert comp == {"trend_strength": pytest.approx(0.5), "trend_consistency": 1.0, "timeframe_agreement": 1.0,
                    "relative_volume": pytest.approx(0.5), "volatility": pytest.approx(0.8), "structure": pytest.approx(0.5)}
    expected = 100 * (0.25 * 0.5 + 0.15 * 1 + 0.20 * 1 + 0.15 * 0.5 + 0.10 * 0.8 + 0.15 * 0.5) / 1.0
    assert r["score"] == pytest.approx(expected, abs=0.01) and r["quality_factor"] == 1.0
    assert r["score"] == pytest.approx(sum(v["points"] for v in r["components"].values()), abs=0.01)
    assert set(r["components"]) == set(COMPONENTS)
    assert "NOT a probability" in r["meaning"]


def test_weights_are_normalised():
    p = primary()
    a = score_instrument(p, {"agreement": "MIXED"}, [], W, {})
    b = score_instrument(p, {"agreement": "MIXED"}, [], {k: v * 10 for k, v in W.items()}, {})
    assert a["score"] == pytest.approx(b["score"])


def test_data_quality_problems_never_increase_the_score():
    p = primary()
    clean = score_instrument(p, {"agreement": "ALIGNED_BULLISH"}, [], W, {})
    dirty_p = primary(warnings=[{"code": "INDICATOR_NOT_CONVERGED"}, {"code": "MISSING_CANDLES"}, {"code": "PARTIAL_HISTORY"}])
    others = {"4h": {"freshness": {"status": "STALE"}, "trend": {"classification": "BULLISH_TREND"}},
              "1d": {"freshness": {"status": "FRESH"}, "trend": {"classification": "INSUFFICIENT_DATA"}}}
    dirty = score_instrument(dirty_p, {"agreement": "ALIGNED_BULLISH"}, [], W, others)
    assert dirty["score_before_quality"] == clean["score_before_quality"]
    assert dirty["quality_factor"] == pytest.approx(0.8 * 0.8 * 0.9 * 0.9 * 0.9, abs=1e-4)
    assert dirty["score"] < clean["score"] and dirty["quality_factor"] <= 1
    assert set(dirty["quality_penalties"]) == {"UNSTABLE_INDICATORS", "MISSING_CANDLES", "PARTIAL_HISTORY",
                                               "OTHER_TIMEFRAME_STALE:4h", "OTHER_TIMEFRAME_UNUSABLE:1d"}


def test_sideways_has_no_trend_points():
    r = score_instrument(primary(trend={"classification": "SIDEWAYS", "score": 1}), {"agreement": "ALIGNED_SIDEWAYS"}, [], W, {})
    assert r["components"]["trend_strength"]["value"] == 0 and r["components"]["trend_consistency"]["value"] == 0
    assert r["components"]["timeframe_agreement"]["value"] == 0


# ---------------------------------------------------------------- configuration

def test_scanner_defaults_are_safe():
    s = Settings(_env_file=None)
    assert s.scanner_enabled is False and s.scanner_exchange == "okx" and s.scanner_min_quote_volume_24h == 0
    assert s.scanner_allowed_conditions == [] and s.scanner_include_symbols == [] and s.scanner_max_concurrency == 4
    assert abs(sum(s.scanner_weights.values()) - 1.0) < 1e-9


def test_scanner_env_overrides(monkeypatch):
    monkeypatch.setenv("AFA_SCANNER_TIMEFRAMES", "15m,1h")
    monkeypatch.setenv("AFA_SCANNER_PRIMARY_TIMEFRAME", "15m")
    monkeypatch.setenv("AFA_SCANNER_EXCLUDE_SYMBOLS", "btc-usdt-swap")
    monkeypatch.setenv("AFA_SCANNER_ALLOWED_CONDITIONS", "STRONG_TREND,VOLUME_EXPANSION")
    monkeypatch.setenv("AFA_SCANNER_WEIGHTS", '{"structure": 0}')
    s = Settings(_env_file=None)
    assert s.scanner_timeframes == ["15m", "1h"] and s.scanner_exclude_symbols == ["BTC-USDT-SWAP"]
    assert s.scanner_weights["structure"] == 0 and s.scanner_weights["trend_strength"] == 0.25


@pytest.mark.parametrize("kw", [
    {"scanner_timeframes": ["2m"]}, {"scanner_primary_timeframe": "4h", "scanner_timeframes": ["1h"]},
    {"scanner_max_concurrency": 0}, {"scanner_max_concurrency": 17}, {"scanner_max_symbols": 501},
    {"scanner_min_candles": 2000}, {"scanner_max_staleness_bars": 0}, {"scanner_min_quote_volume_24h": -1},
    {"scanner_min_atr_percent": 2, "scanner_max_atr_percent": 1}, {"scanner_allowed_conditions": ["BUY_NOW"]},
    {"scanner_weights": {"profit": 1}}, {"scanner_weights": {k: 0 for k in COMPONENTS}},
    {"scanner_weights": {"structure": -1}}, {"scanner_interval_seconds": 10}, {"scanner_universe_ttl_seconds": 1},
    # audit fixes: bounded lists, symbol format, staleness range, finite numbers, new knobs
    {"scanner_include_symbols": [f"S{i}-USDT-SWAP" for i in range(501)]}, {"scanner_include_symbols": ["a b"]},
    {"scanner_exclude_symbols": ["BTCUSDT"]}, {"scanner_max_staleness_bars": 50.5},
    {"scanner_max_staleness_bars": float("nan")}, {"scanner_min_quote_volume_24h": float("inf")},
    {"scanner_instrument_timeout_seconds": float("inf")}, {"scanner_fill_max_consecutive_failures": 0},
    {"scanner_lock_check_seconds": 0}, {"scanner_universe_refresh_cooldown_seconds": -1},
])
def test_invalid_scanner_settings(kw):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **kw)


def test_scanner_symbol_lists_accept_the_exchange_format():
    s = Settings(_env_file=None, scanner_include_symbols="btc-usdt-swap, ETH-USDT-SWAP,btc-usdt-swap")
    assert s.scanner_include_symbols == ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]
    b = Settings(_env_file=None, scanner_exchange="binance_usdm", scanner_include_symbols=["BTCUSDT"])
    assert b.scanner_include_symbols == ["BTCUSDT"]


# ------------------------------------------------------------- rate limiter

def test_rate_limiter_is_thread_safe():
    clock = {"t": 0.0}
    lock = threading.Lock()
    granted = []

    def sleep(d):
        with lock:
            clock["t"] += d

    lim = WeightRateLimiter(10, clock=lambda: clock["t"], sleep=sleep, window_seconds=2.0)

    def worker():
        for _ in range(20):
            lim.acquire(1)
            with lock:
                granted.append(clock["t"])

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(granted) == 160
    for t0 in granted:  # never more than 10 requests inside any 2-second window
        assert sum(1 for t in granted if t0 <= t < t0 + 2.0) <= 10
