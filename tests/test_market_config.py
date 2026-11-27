import pytest
from pydantic import ValidationError

from app.config.settings import Settings


def test_defaults_are_sane():
    s = Settings(_env_file=None)
    assert s.market_exchange == "binance_usdm" and 20 <= len(s.market_symbols) <= 30
    assert s.market_timeframes == ["1m", "5m", "15m", "1h", "4h", "1d"]
    assert set(s.history_lookback_days) == set(s.market_timeframes)


def test_env_overrides(monkeypatch):
    monkeypatch.setenv("AFA_MARKET_SYMBOLS", "btcusdt, ethusdt")
    monkeypatch.setenv("AFA_MARKET_TIMEFRAMES", "1h,4h")
    monkeypatch.setenv("AFA_HISTORY_LOOKBACK_DAYS", '{"1h": 5}')
    monkeypatch.setenv("AFA_RETRY_MAX_ATTEMPTS", "2")
    s = Settings(_env_file=None)
    assert s.market_symbols == ["BTCUSDT", "ETHUSDT"] and s.market_timeframes == ["1h", "4h"]
    assert s.history_lookback_days["1h"] == 5 and s.history_lookback_days["1d"] == 730
    assert s.retry_max_attempts == 2


def test_symbol_universe_can_grow_to_100_but_not_beyond():
    assert len(Settings(_env_file=None, market_symbols=[f"S{i}USDT" for i in range(100)]).market_symbols) == 100
    with pytest.raises(ValidationError):
        Settings(_env_file=None, market_symbols=[f"S{i}USDT" for i in range(101)])


@pytest.mark.parametrize(
    "kwargs",
    [
        {"market_timeframes": ["2m"]},
        {"market_symbols": ["BTCUSDT", "BTCUSDT"]},
        {"market_symbols": []},
        {"history_lookback_days": {"3m": 1}},
        {"history_lookback_days": {"1h": 0}},
        {"request_timeout_seconds": 0},
        {"retry_max_attempts": 11},
        {"klines_page_size": 1501},
        {"rate_limit_weight_per_minute": 1},
    ],
)
def test_invalid_settings_rejected(kwargs):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **kwargs)
