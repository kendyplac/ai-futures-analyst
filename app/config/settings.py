"""Typed application settings.

All values come from environment variables (optionally a local ``.env`` file,
which is git-ignored). Secrets use ``SecretStr`` so they are masked in
``repr()``, logs and any serialized output.

List-like settings (symbols, timeframes) are comma-separated in the environment,
e.g. ``AFA_MARKET_SYMBOLS=BTCUSDT,ETHUSDT``. The lookback mapping is JSON,
e.g. ``AFA_HISTORY_LOOKBACK_DAYS='{"1m": 1}'`` (missing keys keep their defaults).
"""

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

SUPPORTED_TIMEFRAMES = ("1m", "5m", "15m", "1h", "4h", "1d")
MAX_SYMBOLS = 100

# Starting point only. Whether each symbol exists / is an active USDT perpetual
# is checked against the live exchange listing at runtime; unavailable symbols
# are reported, never silently assumed.
DEFAULT_SYMBOLS = (
    "BTCUSDT,ETHUSDT,BNBUSDT,SOLUSDT,XRPUSDT,DOGEUSDT,ADAUSDT,AVAXUSDT,LINKUSDT,"
    "DOTUSDT,LTCUSDT,TRXUSDT,BCHUSDT,ATOMUSDT,NEARUSDT,APTUSDT,ARBUSDT,OPUSDT,"
    "SUIUSDT,UNIUSDT,AAVEUSDT,FILUSDT,ETCUSDT,INJUSDT,TIAUSDT"
)

# OKX instrument ids of USDT-margined perpetual swaps (same coins as the Binance list).
DEFAULT_OKX_SYMBOLS = ",".join(
    f"{c}-USDT-SWAP" for c in DEFAULT_SYMBOLS.replace("USDT", "").split(",")
)

DEFAULT_LOOKBACK_DAYS = {"1m": 3, "5m": 14, "15m": 30, "1h": 90, "4h": 365, "1d": 730}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="AFA_",
        extra="ignore",
    )

    app_name: str = "AI Futures Analyst Bot"
    environment: Literal["development", "testing", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Secrets: never log or return these values; read via get_secret_value().
    database_url: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None

    # --- Market data (Stage 3). Public endpoints only: no exchange API keys. ---
    market_exchange: Literal["binance_usdm", "okx"] = "binance_usdm"  # default for API/CLI
    market_base_url: str = "https://fapi.binance.com"
    market_symbols: Annotated[list[str], NoDecode] = DEFAULT_SYMBOLS.split(",")  # Binance
    # OKX (public API, no keys). Requested list only; checked against the live listing.
    okx_base_url: str = "https://www.okx.com"
    okx_symbols: Annotated[list[str], NoDecode] = DEFAULT_OKX_SYMBOLS.split(",")
    okx_rate_limit_requests_per_2s: int = 8  # OKX allows 10-40 per 2s depending on endpoint
    market_timeframes: Annotated[list[str], NoDecode] = list(SUPPORTED_TIMEFRAMES)
    history_lookback_days: dict[str, int] = dict(DEFAULT_LOOKBACK_DAYS)

    request_timeout_seconds: float = 10.0
    retry_max_attempts: int = 4  # retries after the first attempt
    retry_backoff_base_seconds: float = 1.0
    retry_backoff_max_seconds: float = 30.0
    rate_limit_weight_per_minute: int = 1200  # deliberately below the exchange limit
    klines_page_size: int = 1000

    @field_validator("market_symbols", "okx_symbols", "market_timeframes", mode="before")
    @classmethod
    def _split_csv(cls, value):
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("market_symbols", "okx_symbols")
    @classmethod
    def _validate_symbols(cls, value: list[str]) -> list[str]:
        symbols = [s.strip().upper() for s in value]
        if len(set(symbols)) != len(symbols):
            raise ValueError("symbol list contains duplicates")
        if not symbols:
            raise ValueError("symbol list must not be empty")
        if len(symbols) > MAX_SYMBOLS:
            raise ValueError(f"at most {MAX_SYMBOLS} symbols supported")
        return symbols

    @field_validator("market_timeframes")
    @classmethod
    def _validate_timeframes(cls, value: list[str]) -> list[str]:
        bad = [t for t in value if t not in SUPPORTED_TIMEFRAMES]
        if bad or not value:
            raise ValueError(f"unsupported timeframes {bad}; allowed: {SUPPORTED_TIMEFRAMES}")
        return list(dict.fromkeys(value))

    @field_validator("history_lookback_days")
    @classmethod
    def _validate_lookback(cls, value: dict[str, int]) -> dict[str, int]:
        bad = [k for k in value if k not in SUPPORTED_TIMEFRAMES]
        if bad:
            raise ValueError(f"unknown timeframes in history_lookback_days: {bad}")
        if any(v < 1 for v in value.values()):
            raise ValueError("lookback days must be >= 1")
        return {**DEFAULT_LOOKBACK_DAYS, **value}

    @field_validator("okx_rate_limit_requests_per_2s")
    @classmethod
    def _validate_okx_rate(cls, value: int) -> int:
        if not 1 <= value <= 40:
            raise ValueError("okx_rate_limit_requests_per_2s must be between 1 and 40")
        return value

    @field_validator("klines_page_size")
    @classmethod
    def _validate_page_size(cls, value: int) -> int:
        if not 1 <= value <= 1500:
            raise ValueError("klines_page_size must be between 1 and 1500")
        return value

    @field_validator(
        "request_timeout_seconds",
        "retry_backoff_base_seconds",
        "retry_backoff_max_seconds",
    )
    @classmethod
    def _positive_float(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("must be > 0")
        return value

    @field_validator("retry_max_attempts")
    @classmethod
    def _validate_retries(cls, value: int) -> int:
        if not 0 <= value <= 10:
            raise ValueError("retry_max_attempts must be between 0 and 10")
        return value

    @field_validator("rate_limit_weight_per_minute")
    @classmethod
    def _validate_weight(cls, value: int) -> int:
        if value < 10:
            raise ValueError("rate_limit_weight_per_minute must be >= 10")
        return value

    def symbols_for(self, exchange: str) -> list[str]:
        return self.okx_symbols if exchange == "okx" else self.market_symbols

    def safe_summary(self) -> dict[str, str | bool | int]:
        """Non-sensitive view of the configuration, safe to log."""
        return {
            "app_name": self.app_name,
            "environment": self.environment,
            "log_level": self.log_level,
            "database_configured": self.database_url is not None,
            "telegram_configured": self.telegram_bot_token is not None,
            "market_exchange": self.market_exchange,
            "market_symbol_count": len(self.market_symbols),
            "okx_symbol_count": len(self.okx_symbols),
            "market_timeframes": ",".join(self.market_timeframes),
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
