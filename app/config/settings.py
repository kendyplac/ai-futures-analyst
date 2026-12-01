"""Typed application settings.

All values come from environment variables (optionally a local ``.env`` file,
which is git-ignored). Secrets use ``SecretStr`` so they are masked in
``repr()``, logs and any serialized output.

List-like settings (symbols, timeframes) are comma-separated in the environment,
e.g. ``AFA_MARKET_SYMBOLS=BTCUSDT,ETHUSDT``. The lookback mapping is JSON,
e.g. ``AFA_HISTORY_LOOKBACK_DAYS='{"1m": 1}'`` (missing keys keep their defaults).
"""

import math
import re
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.risk.engine import (
    DEFAULT_MAX_ATR_PERCENT,
    DEFAULT_MAX_SIGNAL_AGE_BARS,
    DEFAULT_MAX_STOP_PERCENT,
    DEFAULT_MIN_REWARD_RISK,
    DEFAULT_MIN_STOP_PERCENT,
    DEFAULT_STOP_ATR_MULTIPLE,
    DEFAULT_TAKE_PROFIT_RATIOS,
)

SUPPORTED_TIMEFRAMES = ("1m", "5m", "15m", "1h", "4h", "1d")

# Scanner input bounds (also applied to POST /scanner/run, which is validated through these settings).
SCANNER_MAX_SYMBOL_LIST = 500  # include / exclude lists
SCANNER_MAX_STALENESS_BARS = 50.0
_SYMBOL_SHAPE = re.compile(r"[A-Z0-9]{1,30}(-[A-Z0-9]{1,30}){0,3}")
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

DEFAULT_SCANNER_WEIGHTS = {
    "trend_strength": 0.25, "trend_consistency": 0.15, "timeframe_agreement": 0.20,
    "relative_volume": 0.15, "volatility": 0.10, "structure": 0.15,
}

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

    # --- Real-time stream (Stage 4): OKX public WebSocket, no API keys. ---
    stream_enabled: bool = False  # master switch for the stream service
    stream_embedded: bool = False  # also start it inside the FastAPI process (see README)
    stream_exchange: Literal["okx"] = "okx"
    stream_symbols: Annotated[list[str], NoDecode] = []  # empty -> use okx_symbols
    stream_timeframes: Annotated[list[str], NoDecode] = ["1m"]  # candle channels to subscribe
    stream_channels: Annotated[list[str], NoDecode] = ["tickers", "candles"]
    stream_public_url: str = "wss://ws.okx.com/ws/v5/public"
    stream_business_url: str = "wss://ws.okx.com/ws/v5/business"
    stream_connect_timeout_seconds: float = 10.0
    stream_heartbeat_seconds: float = 20.0  # idle time before sending 'ping' (OKX limit: 30 s)
    stream_reconnect_base_seconds: float = 1.0
    stream_reconnect_max_seconds: float = 60.0
    stream_stable_after_seconds: float = 30.0  # connection must live this long to reset backoff
    stream_stale_after_seconds: float = 30.0  # no data for this long => reported as stale
    stream_snapshot_interval_seconds: float = 2.0  # how often status is written for the API
    stream_lock_retry_seconds: float = 15.0  # standby instances retry the single-instance lock
    stream_recover_on_connect: bool = True  # REST catch-up after every (re)connect
    stream_recovery_max_candles: int = 1000  # per series, per recovery run (<= 1500)
    stream_recovery_retry_seconds: float = 30.0

    # --- Market scanner (Stage 6): read-only discovery and ranking, NOT trading signals. ---
    scanner_enabled: bool = False  # periodic scans inside the API process (manual runs always allowed)
    scanner_exchange: Literal["okx", "binance_usdm"] = "okx"
    scanner_interval_seconds: int = 900  # periodic scan interval when enabled
    scanner_min_run_interval_seconds: int = 60  # cooldown between manual runs
    scanner_max_concurrency: int = 4  # worker threads analysing instruments
    scanner_max_symbols: int = 50  # instruments analysed per scan (largest liquidity first)
    scanner_timeframes: Annotated[list[str], NoDecode] = ["1h", "4h", "1d"]
    scanner_primary_timeframe: str = "1h"  # conditions/ranking are read from this timeframe
    scanner_candles: int = 1000  # analysis window per timeframe (as GET /analysis)
    scanner_min_candles: int = 200  # minimum stored history on the primary timeframe
    scanner_max_staleness_bars: float = 2.0  # primary timeframe older than this -> excluded
    scanner_min_quote_volume_24h: float = 0.0  # 0 = liquidity filter off (approximate USDT turnover)
    scanner_min_atr_percent: float | None = None  # volatility filter on the primary timeframe
    scanner_max_atr_percent: float | None = None
    scanner_allowed_conditions: Annotated[list[str], NoDecode] = []  # empty = all conditions allowed
    scanner_include_symbols: Annotated[list[str], NoDecode] = []  # empty = whole universe
    scanner_exclude_symbols: Annotated[list[str], NoDecode] = []
    scanner_universe_ttl_seconds: int = 3600  # instrument list refresh interval
    scanner_fill_missing: bool = True  # fetch missing candles via REST, within the budget below
    scanner_max_fill_series: int = 60  # REST-filled (symbol, timeframe) series per scan
    scanner_fill_candles: int = 300  # candles requested per filled series (1 OKX request)
    scanner_instrument_timeout_seconds: float = 120.0
    scanner_scan_timeout_seconds: float = 1800.0
    scanner_fill_max_consecutive_failures: int = 3  # circuit breaker: stop REST fills after N failures in a row
    scanner_lock_check_seconds: float = 5.0  # how often a running scan verifies its PostgreSQL advisory lock
    scanner_lock_check_timeout_seconds: float = 5.0  # a check without an answer within this counts as lost
    scanner_universe_refresh_cooldown_seconds: int = 300  # min. time between forced instrument-list refreshes
    scanner_keep_runs: int = 50  # stored scan runs; older RUN records (not market data) are pruned
    scanner_weights: dict[str, float] = dict(DEFAULT_SCANNER_WEIGHTS)  # partial overrides merge with defaults

    # --- Derivatives (Stage 7): public, read-only market data; manual collectors, nothing scheduled. ---
    derivatives_enabled: bool = False  # gates collection only (commands that call OKX); reads always work
    derivatives_exchange: Literal["okx"] = "okx"  # the only exchange with the needed public endpoints
    derivatives_max_symbols: int = 50  # instruments tracked at most (most liquid first)
    derivatives_long_short_symbols: Annotated[list[str], NoDecode] = []  # empty = most liquid, up to the max below
    derivatives_long_short_max_symbols: int = 50  # long/short costs ~3 requests per instrument and hour
    derivatives_history_max_days: int = 90  # backfill depth limit (OKX keeps ~3 months of funding history)
    derivatives_backfill_max_requests: int = 300  # REST budget of one backfill run
    derivatives_request_budget_per_cycle: int = 120  # REST budget of one collection cycle
    derivatives_batch_size: int = 500  # rows per database statement
    derivatives_cooldown_seconds: int = 60  # minimum time between manual collection runs
    derivatives_job_timeout_seconds: float = 600.0  # one collection / backfill run
    derivatives_max_consecutive_failures: int = 3  # circuit breaker for REST errors within a run
    derivatives_freshness_funding_seconds: int = 1800  # max age of the newest funding value
    derivatives_freshness_open_interest_seconds: int = 900
    derivatives_freshness_long_short_seconds: int = 7200  # hourly buckets are final ~1 h after their start
    derivatives_freshness_liquidations_seconds: int = 300  # max silence of the liquidation stream
    derivatives_liquidations_min_coverage: float = 0.9  # below this share of a window: PARTIAL
    derivatives_snapshot_min_interval_seconds: int = 300  # store at most one snapshot per series and interval
    # An exchange interval (e.g. a 1H bucket) is stored as FINAL only when received at least this long
    # after its end; before that it stays provisional and can still be replaced. A conservative safety
    # margin, NOT a measured exchange delay.
    derivatives_interval_finality_grace_seconds: int = 300
    # RESERVED for a future stage: no retention / deletion exists yet, so only 0 (keep all history) is
    # accepted - a non-zero value would suggest a cleanup that does not happen.
    derivatives_retention_days: int = 0

    # --- News (Stage 8): public official sources only (no keys, no article text); manual collection. ---
    news_enabled: bool = False  # gates collection only (commands that fetch); reads always work
    news_sources: Annotated[list[str], NoDecode] = [  # ids of app.news.sources.SOURCES
        "okx_announcements", "okx_system_status", "fed_press_all", "fed_press_monetary",
        "cftc_press_general", "cftc_press_enforcement"]
    news_user_agent: str = "afa-news/1.0"  # generic on purpose: no personal or contact data
    news_request_timeout_seconds: float = 10.0
    news_max_response_bytes: int = 2_000_000  # a larger feed body is refused, never truncated silently
    news_max_items_per_source: int = 200  # items taken from one response (the rest are counted, not stored)
    news_requests_per_minute_per_host: int = 6  # feed hosts; OKX endpoints have their own documented pacing
    news_min_poll_seconds: int = 300  # minimum time between two fetches of one source (a source may need more)
    news_max_retries: int = 2  # retries after the first attempt, retryable failures only
    news_request_budget_per_run: int = 30  # HTTP requests of one collection run, all sources together
    news_job_timeout_seconds: float = 300.0
    news_max_consecutive_failures: int = 3  # then the source is backed off
    news_failure_backoff_seconds: int = 1800
    news_okx_announcement_max_pages: int = 2  # 20 announcements per page
    news_story_window_hours: int = 48  # items with the same normalised title within this window form one story
    news_summary_max_chars: int = 500
    news_max_query_items: int = 20000  # rows one read may examine; narrow the window beyond that
    # RESERVED (no deletion is implemented): only 0 (keep all history) is accepted.
    news_retention_days: int = 0

    # --- Macro calendar (Stage 9): verified official sources only (no keys); manual collection. ---
    macro_enabled: bool = False  # gates collection only (fetch / run); reads always work
    macro_sources: Annotated[list[str], NoDecode] = ["fed_calendar", "fed_rate_decisions"]  # app.macro.sources
    macro_user_agent: str = "afa-macro/1.0"  # generic on purpose: no personal or contact data
    macro_request_timeout_seconds: float = 15.0
    macro_max_response_bytes: int = 5_000_000  # the Fed calendar is ~0.55 MB
    macro_requests_per_minute_per_host: int = 6
    macro_min_poll_seconds: int = 3600  # minimum time between two fetches of one source
    macro_max_retries: int = 2
    macro_request_budget_per_run: int = 10
    macro_job_timeout_seconds: float = 120.0
    macro_max_consecutive_failures: int = 3
    macro_failure_backoff_seconds: int = 3600
    # A scheduled event missing from a successful fetch is marked "no longer listed" only if the fetch still lists
    # at least this share of the previously listed upcoming events (protects against a truncated response).
    macro_unlist_min_fraction: float = 0.5
    # Risk windows, minutes "before,during,after" the scheduled time, per importance; overrides per canonical name.
    macro_window_critical: str = "240,60,240"
    macro_window_high: str = "120,30,180"
    macro_window_medium: str = "60,15,60"
    macro_window_low: str = "15,5,15"
    macro_window_overrides: dict[str, str] = {"FOMC Meeting": "1440,120,720"}
    macro_max_query_items: int = 20000
    # RESERVED (no deletion is implemented): only 0 (keep all history) is accepted.
    macro_retention_days: int = 0

    # --- AI analyst (Stage 10): LLM news classification and commentary; analysis only, no trading authority. ---
    ai_enabled: bool = False  # gates every model request (classify-news / commentary); reads and --dry-run always work
    ai_provider: Literal["anthropic"] = "anthropic"
    # Optional: without it the Anthropic SDK resolves its own credentials (ANTHROPIC_API_KEY, ...). Never logged.
    ai_api_key: SecretStr | None = None
    ai_model: str = "claude-opus-5-5"
    ai_effort_news: str = "low"  # classification: low effort is the documented fit
    ai_effort_commentary: str = "medium"
    ai_max_output_tokens_news: int = 4000
    ai_max_output_tokens_commentary: int = 12000
    ai_request_timeout_seconds: float = 120.0
    ai_max_retries: int = 2  # the SDK's own retries (429 / 5xx / connection errors)
    ai_refusal_fallback: bool = True  # server-side fallback model when the requested model declines
    ai_max_input_chars: int = 60000  # a larger request is refused (never truncated)
    ai_max_requests_per_run: int = 20
    ai_daily_token_budget: int = 2_000_000  # all tokens of all requests in the last 24 h (rolling)
    ai_daily_cost_budget_usd: float = 10.0  # estimated, last 24 h (rolling)
    ai_price_input_usd_per_mtok: float | None = None  # only for a model missing from the price table
    ai_price_output_usd_per_mtok: float | None = None
    ai_news_max_items_per_run: int = 20
    ai_news_max_age_hours: int = 72  # only revisions first seen this recently are classified
    ai_commentary_max_as_of_age_seconds: int = 21600  # no commentary for older as_of (model knowledge look-ahead)
    ai_max_query_items: int = 20000
    # RESERVED (no deletion is implemented): only 0 (keep all history) is accepted.
    ai_retention_days: int = 0

    # --- Signals (Stage 11): explainable rule-based LONG / SHORT / NO TRADE; analysis only, nothing is traded. ---
    # Thresholds of the scoring rules (app.signals.scoring); they are stored with every signal.
    signal_min_abs_score: int = 40  # |score| (-100..100, after cautions) needed for LONG / SHORT
    signal_min_agreement: float = 0.67  # share of directional strength agreeing with the direction
    signal_min_coverage: float = 0.75  # share of directional weight that must be available
    signal_min_quality: int = 60  # round(100 x coverage x agreement)
    signal_conflict_min: float = 0.5  # a component at least this strong against the direction blocks it
    signal_required_components: Annotated[list[str], NoDecode] = ["technical", "derivatives"]
    signal_require_macro_coverage: bool = True  # unknown event risk blocks LONG / SHORT
    signal_macro_block_level: str = "high"  # event risk at or above this level blocks LONG / SHORT
    signal_funding_crowded_8h: float = 0.0005  # |funding per 8 h| marking the paying side as crowded
    signal_long_share_crowded: float = 0.80  # long share of accounts (or 1 - it) marking crowding
    signal_news_strength_full: float = 100.0  # summed news item weight at which news counts fully
    signal_news_hours: int = 24
    signal_news_coverage_hours: int = 48  # news counts only if some item was first seen this recently
    signal_max_symbols_per_run: int = 50
    signal_max_query_items: int = 20000
    # RESERVED (no deletion is implemented): only 0 (keep all history) is accepted.
    signal_retention_days: int = 0
    # Short timeframes 5m / 15m (Stage 12, experimental, app.signals.scoring_intraday): stricter thresholds against noise.
    signal_intraday_min_abs_score: int = 50
    signal_intraday_min_agreement: float = 0.70
    signal_intraday_min_coverage: float = 0.75
    signal_intraday_min_quality: int = 65
    signal_intraday_conflict_min: float = 0.5
    signal_intraday_required_components: Annotated[list[str], NoDecode] = ["technical", "alignment"]
    signal_intraday_require_macro_coverage: bool = True
    signal_intraday_macro_block_level: str = "elevated"  # a scheduled event dwarfs a 5-minute pattern
    signal_intraday_block_full_countertrend: bool = True  # both 1h and 4h against the signal: NO TRADE
    signal_intraday_round_trip_fee_bps: float = 10.0  # ASSUMED taker fees entry + exit (not measured)
    signal_intraday_cost_atr_multiple: float = 2.0  # ATR must be at least this many round-trip fees
    signal_intraday_news_against_min: float = 0.5  # net news direction against the signal that counts as a caution

    # Risk management (Stage 12.5, app.risk, rules risk-rules-1). GENERAL ENGINE DEFAULTS - editorial, not optimised,
    # NOT backtested. Per-timeframe settings are JSON objects keyed 5m / 15m / 1H / 4H (1h / 4h accepted); a partial
    # object overrides only the timeframes it names.
    risk_stop_atr_multiple: dict[str, float] = dict(DEFAULT_STOP_ATR_MULTIPLE)
    risk_min_stop_percent: dict[str, float] = dict(DEFAULT_MIN_STOP_PERCENT)
    risk_max_stop_percent: dict[str, float] = dict(DEFAULT_MAX_STOP_PERCENT)
    risk_max_atr_percent: dict[str, float] = dict(DEFAULT_MAX_ATR_PERCENT)  # above: excessive volatility, rejected
    risk_take_profit_ratios: dict[str, list[float]] = {k: list(v) for k, v in DEFAULT_TAKE_PROFIT_RATIOS.items()}
    risk_min_reward_risk: dict[str, float] = dict(DEFAULT_MIN_REWARD_RISK)  # best target, after the assumed fees
    risk_max_signal_age_bars: dict[str, int] = dict(DEFAULT_MAX_SIGNAL_AGE_BARS)
    risk_round_trip_fee_bps: float = 10.0  # ASSUMED entry + exit fees (not measured)
    risk_min_signal_quality: int = 60
    risk_min_signal_coverage: float = 0.75
    risk_macro_block_level: str = "high"
    risk_require_macro_coverage: bool = True  # unknown event risk rejects (fail closed)
    risk_funding_caution_8h: float = 0.0005
    risk_funding_veto_8h: float = 0.0015
    risk_min_candles: int = 100
    risk_require_sizing: bool = False  # true: no approval without a position size (account inputs required)
    risk_max_risk_percent: float = 1.0  # the most a supplied risk % may be; never a default risk %
    risk_max_leverage: float = 3.0
    risk_max_exposure_percent: float = 200.0  # notional as % of account equity
    risk_max_aggregate_risk_percent: float = 3.0  # with a supplied open risk %
    risk_structure_max_age_bars: int = 50
    risk_structure_buffer_atr: float = 0.25
    risk_structure_max_atr: float = 3.0
    risk_max_signals_per_run: int = 50
    risk_max_query_items: int = 20000
    # USER-SUPPLIED ACCOUNT PREFERENCES (optional; unset: give them per assessment). The account equity is never
    # configured - it is supplied with each assessment only.
    risk_account_risk_percent: float | None = None
    risk_account_leverage: float | None = None

    request_timeout_seconds: float = 10.0
    retry_max_attempts: int = 4  # retries after the first attempt
    retry_backoff_base_seconds: float = 1.0
    retry_backoff_max_seconds: float = 30.0
    rate_limit_weight_per_minute: int = 1200  # deliberately below the exchange limit
    klines_page_size: int = 1000

    @field_validator(
        "market_symbols", "okx_symbols", "market_timeframes",
        "stream_symbols", "stream_timeframes", "stream_channels", "scanner_timeframes",
        "scanner_allowed_conditions", "scanner_include_symbols", "scanner_exclude_symbols",
        "derivatives_long_short_symbols", "news_sources", "macro_sources", "signal_required_components",
        "signal_intraday_required_components", mode="before",
    )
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

    @field_validator("risk_stop_atr_multiple", "risk_min_stop_percent", "risk_max_stop_percent",
                     "risk_max_atr_percent", "risk_take_profit_ratios", "risk_min_reward_risk",
                     "risk_max_signal_age_bars")
    @classmethod
    def _risk_per_timeframe(cls, value: dict, info: ValidationInfo) -> dict:
        aliases = {"5m": "5m", "15m": "15m", "1H": "1H", "1h": "1H", "4H": "4H", "4h": "4H"}
        bad = [k for k in value if k not in aliases]
        if bad:
            raise ValueError(f"unknown timeframes {bad}; allowed: 5m, 15m, 1H, 4H (1h / 4h accepted)")
        normalized = {aliases[k]: v for k, v in value.items()}
        if len(normalized) != len(value):
            raise ValueError("a timeframe is given twice (e.g. 1h and 1H)")
        default = cls.model_fields[info.field_name].default
        return {**default, **normalized}

    @field_validator("history_lookback_days")
    @classmethod
    def _validate_lookback(cls, value: dict[str, int]) -> dict[str, int]:
        bad = [k for k in value if k not in SUPPORTED_TIMEFRAMES]
        if bad:
            raise ValueError(f"unknown timeframes in history_lookback_days: {bad}")
        if any(v < 1 for v in value.values()):
            raise ValueError("lookback days must be >= 1")
        return {**DEFAULT_LOOKBACK_DAYS, **value}

    @field_validator("stream_symbols")
    @classmethod
    def _validate_stream_symbols(cls, value: list[str]) -> list[str]:
        symbols = [s.strip().upper() for s in value]
        if len(set(symbols)) != len(symbols):
            raise ValueError("stream_symbols contains duplicates")
        if len(symbols) > MAX_SYMBOLS:
            raise ValueError(f"at most {MAX_SYMBOLS} symbols supported")
        return symbols

    @field_validator("stream_timeframes")
    @classmethod
    def _validate_stream_timeframes(cls, value: list[str]) -> list[str]:
        bad = [t for t in value if t not in SUPPORTED_TIMEFRAMES]
        if bad or not value:
            raise ValueError(f"unsupported stream timeframes {bad}; allowed: {SUPPORTED_TIMEFRAMES}")
        return list(dict.fromkeys(value))

    @field_validator("stream_channels")
    @classmethod
    def _validate_stream_channels(cls, value: list[str]) -> list[str]:
        bad = [c for c in value if c not in ("tickers", "candles")]
        if bad or not value:
            raise ValueError("stream_channels must be a non-empty subset of: tickers, candles")
        return list(dict.fromkeys(value))

    @field_validator("stream_public_url", "stream_business_url")
    @classmethod
    def _validate_ws_url(cls, value: str) -> str:
        if not value.startswith(("wss://", "ws://")):
            raise ValueError("WebSocket URL must start with wss:// (or ws:// for local tests)")
        return value

    @field_validator(
        "stream_connect_timeout_seconds",
        "stream_reconnect_base_seconds",
        "stream_reconnect_max_seconds",
        "stream_stable_after_seconds",
        "stream_stale_after_seconds",
        "stream_snapshot_interval_seconds",
        "stream_lock_retry_seconds",
        "stream_recovery_retry_seconds",
    )
    @classmethod
    def _positive_stream_float(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("must be > 0")
        return value

    @field_validator("stream_heartbeat_seconds")
    @classmethod
    def _validate_heartbeat(cls, value: float) -> float:
        if not 1 <= value < 30:
            raise ValueError("stream_heartbeat_seconds must be >= 1 and < 30 (OKX closes idle connections after 30 s)")
        return value

    @field_validator("stream_recovery_max_candles")
    @classmethod
    def _validate_recovery_candles(cls, value: int) -> int:
        if not 1 <= value <= 1500:
            raise ValueError("stream_recovery_max_candles must be between 1 and 1500")
        return value

    @field_validator("scanner_timeframes")
    @classmethod
    def _validate_scanner_timeframes(cls, value: list[str]) -> list[str]:
        bad = [t for t in value if t not in SUPPORTED_TIMEFRAMES]
        if bad or not value:
            raise ValueError(f"unsupported scanner timeframes {bad}; allowed: {SUPPORTED_TIMEFRAMES}")
        return list(dict.fromkeys(value))

    @field_validator("scanner_include_symbols", "scanner_exclude_symbols", "derivatives_long_short_symbols")
    @classmethod
    def _upper_symbols(cls, value: list[str]) -> list[str]:
        if len(value) > SCANNER_MAX_SYMBOL_LIST:
            raise ValueError(f"at most {SCANNER_MAX_SYMBOL_LIST} symbols per list")
        symbols = list(dict.fromkeys(s.strip().upper() for s in value))
        bad = [s for s in symbols if not _SYMBOL_SHAPE.fullmatch(s)]
        if bad:
            raise ValueError(f"invalid symbol format {[b[:40] for b in bad[:5]]}")
        return symbols

    @field_validator("scanner_allowed_conditions")
    @classmethod
    def _validate_conditions(cls, value: list[str]) -> list[str]:
        from app.scanner.conditions import ALL_CONDITIONS  # local import: avoid a config -> scanner cycle

        bad = [c for c in value if c not in ALL_CONDITIONS]
        if bad:
            raise ValueError(f"unknown scanner conditions {bad}; allowed: {sorted(ALL_CONDITIONS)}")
        return list(dict.fromkeys(value))

    @field_validator("scanner_weights")
    @classmethod
    def _validate_weights(cls, value: dict[str, float]) -> dict[str, float]:
        from app.scanner.ranking import COMPONENTS

        bad = [k for k in value if k not in COMPONENTS]
        if bad:
            raise ValueError(f"unknown score components {bad}; allowed: {list(COMPONENTS)}")
        merged = {**DEFAULT_SCANNER_WEIGHTS, **value}
        if any(isinstance(w, bool) or not math.isfinite(w) or w < 0 for w in merged.values()) \
                or max(merged.values()) <= 0:
            raise ValueError("scanner weights must be finite numbers >= 0 and not all zero")
        from app.scanner.ranking import normalised_weights

        normalised_weights(merged)  # the exact computation used for scoring must succeed (no overflow)
        return merged

    @model_validator(mode="after")
    def _validate_scanner(self) -> "Settings":
        checks = [
            (self.scanner_primary_timeframe in self.scanner_timeframes, "scanner_primary_timeframe must be one of scanner_timeframes"),
            (60 <= self.scanner_interval_seconds <= 86400, "scanner_interval_seconds must be 60..86400"),
            (0 <= self.scanner_min_run_interval_seconds <= 86400, "scanner_min_run_interval_seconds must be 0..86400"),
            (1 <= self.scanner_max_concurrency <= 16, "scanner_max_concurrency must be 1..16"),
            (1 <= self.scanner_max_symbols <= 500, "scanner_max_symbols must be 1..500"),
            (30 <= self.scanner_candles <= 1500, "scanner_candles must be 30..1500"),
            (30 <= self.scanner_min_candles <= self.scanner_candles, "scanner_min_candles must be 30..scanner_candles"),
            (0 < self.scanner_max_staleness_bars <= SCANNER_MAX_STALENESS_BARS,
             f"scanner_max_staleness_bars must be > 0 and <= {SCANNER_MAX_STALENESS_BARS:g}"),
            (all(math.isfinite(x) for x in (self.scanner_min_quote_volume_24h, self.scanner_instrument_timeout_seconds,
                                            self.scanner_scan_timeout_seconds, self.scanner_lock_check_seconds)
                 if x is not None)
             and all(x is None or math.isfinite(x) for x in (self.scanner_min_atr_percent, self.scanner_max_atr_percent)),
             "scanner numeric settings must be finite"),
            (self.scanner_min_quote_volume_24h >= 0, "scanner_min_quote_volume_24h must be >= 0"),
            (self.scanner_min_atr_percent is None or self.scanner_min_atr_percent >= 0, "scanner_min_atr_percent must be >= 0"),
            (self.scanner_max_atr_percent is None or self.scanner_max_atr_percent > 0, "scanner_max_atr_percent must be > 0"),
            (self.scanner_min_atr_percent is None or self.scanner_max_atr_percent is None
             or self.scanner_min_atr_percent <= self.scanner_max_atr_percent, "scanner_min_atr_percent > scanner_max_atr_percent"),
            (60 <= self.scanner_universe_ttl_seconds <= 86400, "scanner_universe_ttl_seconds must be 60..86400"),
            (0 <= self.scanner_max_fill_series <= 2000, "scanner_max_fill_series must be 0..2000"),
            (30 <= self.scanner_fill_candles <= 1500, "scanner_fill_candles must be 30..1500"),
            (self.scanner_instrument_timeout_seconds > 0 and self.scanner_scan_timeout_seconds > 0, "scanner timeouts must be > 0"),
            (1 <= self.scanner_keep_runs <= 10000, "scanner_keep_runs must be 1..10000"),
            (1 <= self.scanner_fill_max_consecutive_failures <= 100, "scanner_fill_max_consecutive_failures must be 1..100"),
            (0.1 <= self.scanner_lock_check_seconds <= 300, "scanner_lock_check_seconds must be 0.1..300"),
            (0.1 <= self.scanner_lock_check_timeout_seconds <= 60, "scanner_lock_check_timeout_seconds must be 0.1..60"),
            (0 <= self.scanner_universe_refresh_cooldown_seconds <= 86400,
             "scanner_universe_refresh_cooldown_seconds must be 0..86400"),
        ]
        from app.scanner.universe import SYMBOL_PATTERNS  # local import: avoid a config -> scanner cycle

        pattern = SYMBOL_PATTERNS.get(self.scanner_exchange)
        if pattern is not None:
            bad = [s for s in (*self.scanner_include_symbols, *self.scanner_exclude_symbols) if not pattern.match(s)]
            if bad:
                checks.append((False, f"symbols do not match the {self.scanner_exchange} perpetual format: {bad[:5]}"))
        checks.extend(self._derivatives_checks(SYMBOL_PATTERNS.get(self.derivatives_exchange)))
        checks.extend(self._news_checks())
        checks.extend(self._macro_checks())
        checks.extend(self._ai_checks())
        checks.extend(self._signal_checks())
        checks.extend(self._risk_checks())
        errors = [msg for ok, msg in checks if not ok]
        if errors:
            raise ValueError("; ".join(errors))
        return self

    def _signal_checks(self) -> list[tuple[bool, str]]:
        allowed = ("technical", "derivatives", "news", "macro")
        floats = (self.signal_min_agreement, self.signal_min_coverage, self.signal_conflict_min,
                  self.signal_funding_crowded_8h, self.signal_long_share_crowded, self.signal_news_strength_full)
        finite = all(math.isfinite(x) for x in floats)
        req = self.signal_required_components
        return [
            (1 <= self.signal_min_abs_score <= 100, "signal_min_abs_score must be 1..100"),
            (finite and 0 < self.signal_min_agreement <= 1, "signal_min_agreement must be > 0 and <= 1"),
            (finite and 0 < self.signal_min_coverage <= 1, "signal_min_coverage must be > 0 and <= 1"),
            (0 <= self.signal_min_quality <= 100, "signal_min_quality must be 0..100"),
            (finite and 0 < self.signal_conflict_min <= 1, "signal_conflict_min must be > 0 and <= 1"),
            (bool(req) and all(c in allowed for c in req) and len(set(req)) == len(req) and "technical" in req,
             f"signal_required_components must be distinct values of {list(allowed)} and include technical"),
            (self.signal_macro_block_level in ("elevated", "high", "critical"),
             "signal_macro_block_level must be elevated, high or critical"),
            (finite and 0 < self.signal_funding_crowded_8h <= 0.01, "signal_funding_crowded_8h must be > 0 and <= 0.01"),
            (finite and 0.5 < self.signal_long_share_crowded < 1, "signal_long_share_crowded must be > 0.5 and < 1"),
            (finite and 1 <= self.signal_news_strength_full <= 10_000, "signal_news_strength_full must be 1..10000"),
            (1 <= self.signal_news_hours <= 168, "signal_news_hours must be 1..168"),
            (1 <= self.signal_news_coverage_hours <= 720, "signal_news_coverage_hours must be 1..720"),
            (1 <= self.signal_max_symbols_per_run <= 200, "signal_max_symbols_per_run must be 1..200"),
            (100 <= self.signal_max_query_items <= 200_000, "signal_max_query_items must be 100..200000"),
            (self.signal_retention_days == 0,
             "signal_retention_days is reserved (no deletion is implemented); only 0 is accepted"),
            *self._signal_intraday_checks(),
        ]

    def _signal_intraday_checks(self) -> list[tuple[bool, str]]:
        allowed = ("technical", "alignment", "derivatives", "news", "macro")
        floats = (self.signal_intraday_min_agreement, self.signal_intraday_min_coverage, self.signal_intraday_conflict_min,
                  self.signal_intraday_round_trip_fee_bps, self.signal_intraday_cost_atr_multiple,
                  self.signal_intraday_news_against_min)
        finite = all(math.isfinite(x) for x in floats)
        req = self.signal_intraday_required_components
        return [
            (1 <= self.signal_intraday_min_abs_score <= 100, "signal_intraday_min_abs_score must be 1..100"),
            (finite and 0 < self.signal_intraday_min_agreement <= 1, "signal_intraday_min_agreement must be > 0 and <= 1"),
            (finite and 0 < self.signal_intraday_min_coverage <= 1, "signal_intraday_min_coverage must be > 0 and <= 1"),
            (0 <= self.signal_intraday_min_quality <= 100, "signal_intraday_min_quality must be 0..100"),
            (finite and 0 < self.signal_intraday_conflict_min <= 1, "signal_intraday_conflict_min must be > 0 and <= 1"),
            (bool(req) and all(c in allowed for c in req) and len(set(req)) == len(req) and "technical" in req,
             f"signal_intraday_required_components must be distinct values of {list(allowed)} and include technical"),
            (self.signal_intraday_macro_block_level in ("elevated", "high", "critical"),
             "signal_intraday_macro_block_level must be elevated, high or critical"),
            (finite and 0 <= self.signal_intraday_round_trip_fee_bps <= 200,
             "signal_intraday_round_trip_fee_bps must be 0..200"),
            (finite and 0 <= self.signal_intraday_cost_atr_multiple <= 50,
             "signal_intraday_cost_atr_multiple must be 0..50"),
            (finite and 0 < self.signal_intraday_news_against_min <= 1,
             "signal_intraday_news_against_min must be > 0 and <= 1"),
        ]

    def _risk_checks(self) -> list[tuple[bool, str]]:
        tfs = ("5m", "15m", "1H", "4H")
        floats = [self.risk_round_trip_fee_bps, self.risk_min_signal_coverage, self.risk_funding_caution_8h,
                  self.risk_funding_veto_8h, self.risk_max_risk_percent, self.risk_max_leverage,
                  self.risk_max_exposure_percent, self.risk_max_aggregate_risk_percent, self.risk_structure_buffer_atr,
                  self.risk_structure_max_atr, *[x for x in (self.risk_account_risk_percent, self.risk_account_leverage)
                                                 if x is not None]]
        for name in ("risk_stop_atr_multiple", "risk_min_stop_percent", "risk_max_stop_percent", "risk_max_atr_percent",
                     "risk_min_reward_risk"):
            floats.extend(getattr(self, name).values())
        floats.extend(r for v in self.risk_take_profit_ratios.values() for r in v)
        finite = all(not isinstance(x, bool) and math.isfinite(x) for x in floats)
        ratios = self.risk_take_profit_ratios
        return [
            (finite, "risk numeric settings must be finite numbers"),
            (all(0.5 <= self.risk_stop_atr_multiple[t] <= 10 for t in tfs), "risk_stop_atr_multiple must be 0.5..10"),
            (all(0 < self.risk_min_stop_percent[t] < self.risk_max_stop_percent[t] <= 50 for t in tfs),
             "risk_min_stop_percent must be > 0 and below risk_max_stop_percent (<= 50) for every timeframe"),
            (all(0 < self.risk_max_atr_percent[t] <= 50 for t in tfs), "risk_max_atr_percent must be > 0 and <= 50"),
            (all(1 <= len(ratios[t]) <= 5 and all(0 < r <= 20 for r in ratios[t])
                 and all(a < b for a, b in zip(ratios[t], ratios[t][1:], strict=False)) for t in tfs),
             "risk_take_profit_ratios: 1..5 increasing ratios, each > 0 and <= 20, per timeframe"),
            (all(0 <= self.risk_min_reward_risk[t] <= 10 for t in tfs), "risk_min_reward_risk must be 0..10"),
            (all(isinstance(self.risk_max_signal_age_bars[t], int) and 1 <= self.risk_max_signal_age_bars[t] <= 10
                 for t in tfs), "risk_max_signal_age_bars must be 1..10"),
            (finite and 0 <= self.risk_round_trip_fee_bps <= 200, "risk_round_trip_fee_bps must be 0..200"),
            (0 <= self.risk_min_signal_quality <= 100, "risk_min_signal_quality must be 0..100"),
            (finite and 0 < self.risk_min_signal_coverage <= 1, "risk_min_signal_coverage must be > 0 and <= 1"),
            (self.risk_macro_block_level in ("elevated", "high", "critical"),
             "risk_macro_block_level must be elevated, high or critical"),
            (finite and 0 < self.risk_funding_caution_8h < self.risk_funding_veto_8h <= 0.01,
             "risk funding limits: 0 < risk_funding_caution_8h < risk_funding_veto_8h <= 0.01"),
            (30 <= self.risk_min_candles <= 1000, "risk_min_candles must be 30..1000"),
            (finite and 0 < self.risk_max_risk_percent <= 5, "risk_max_risk_percent must be > 0 and <= 5"),
            (finite and 1 <= self.risk_max_leverage <= 20, "risk_max_leverage must be 1..20"),
            (finite and 1 <= self.risk_max_exposure_percent <= 2000, "risk_max_exposure_percent must be 1..2000"),
            (finite and self.risk_max_risk_percent <= self.risk_max_aggregate_risk_percent <= 20,
             "risk_max_aggregate_risk_percent must be risk_max_risk_percent..20"),
            (5 <= self.risk_structure_max_age_bars <= 500, "risk_structure_max_age_bars must be 5..500"),
            (finite and 0 <= self.risk_structure_buffer_atr <= 2, "risk_structure_buffer_atr must be 0..2"),
            (finite and 0.5 <= self.risk_structure_max_atr <= 10, "risk_structure_max_atr must be 0.5..10"),
            (1 <= self.risk_max_signals_per_run <= 200, "risk_max_signals_per_run must be 1..200"),
            (100 <= self.risk_max_query_items <= 200000, "risk_max_query_items must be 100..200000"),
            (self.risk_account_risk_percent is None or (finite and 0 < self.risk_account_risk_percent
                                                        <= self.risk_max_risk_percent),
             "risk_account_risk_percent must be > 0 and <= risk_max_risk_percent (or unset)"),
            (self.risk_account_leverage is None or (finite and 1 <= self.risk_account_leverage
                                                    <= self.risk_max_leverage),
             "risk_account_leverage must be 1..risk_max_leverage (or unset)"),
        ]

    def _ai_checks(self) -> list[tuple[bool, str]]:
        # local import: a plain data module that does not import the config
        from app.ai_analyst.pricing import PRICES_USD_PER_MTOK

        efforts = ("low", "medium", "high", "xhigh", "max")
        prices = (self.ai_price_input_usd_per_mtok, self.ai_price_output_usd_per_mtok)
        given = [p for p in prices if p is not None]
        prices_ok = (len(given) in (0, 2) and all(math.isfinite(p) and 0 < p <= 1000 for p in given))
        floats = (self.ai_request_timeout_seconds, self.ai_daily_cost_budget_usd)
        finite = all(math.isfinite(x) for x in floats)
        return [
            (bool(re.fullmatch(r"[a-z0-9][a-z0-9.\-]{2,63}", self.ai_model)),
             "ai_model must be a model id such as claude-opus-5-5"),
            (self.ai_model in PRICES_USD_PER_MTOK or len(given) == 2,
             (f"ai_model {self.ai_model!r} has no list price: set ai_price_input_usd_per_mtok and "
              "ai_price_output_usd_per_mtok")),
            (prices_ok, "ai_price_*_usd_per_mtok must both be set (0 < price <= 1000) or both be empty"),
            (self.ai_effort_news in efforts and self.ai_effort_commentary in efforts,
             f"ai_effort_news / ai_effort_commentary must be one of {list(efforts)}"),
            (256 <= self.ai_max_output_tokens_news <= 16000 and 256 <= self.ai_max_output_tokens_commentary <= 16000,
             "ai_max_output_tokens_* must be 256..16000"),
            (finite and 5 <= self.ai_request_timeout_seconds <= 600, "ai_request_timeout_seconds must be 5..600"),
            (0 <= self.ai_max_retries <= 5, "ai_max_retries must be 0..5"),
            (1000 <= self.ai_max_input_chars <= 400_000, "ai_max_input_chars must be 1000..400000"),
            (1 <= self.ai_max_requests_per_run <= 200, "ai_max_requests_per_run must be 1..200"),
            (1000 <= self.ai_daily_token_budget <= 100_000_000, "ai_daily_token_budget must be 1000..100000000"),
            (finite and 0 < self.ai_daily_cost_budget_usd <= 10_000, "ai_daily_cost_budget_usd must be > 0 and <= 10000"),
            (1 <= self.ai_news_max_items_per_run <= 200, "ai_news_max_items_per_run must be 1..200"),
            (1 <= self.ai_news_max_age_hours <= 720, "ai_news_max_age_hours must be 1..720"),
            (0 <= self.ai_commentary_max_as_of_age_seconds <= 604_800,
             "ai_commentary_max_as_of_age_seconds must be 0..604800"),
            (100 <= self.ai_max_query_items <= 200_000, "ai_max_query_items must be 100..200000"),
            (self.ai_retention_days == 0, "ai_retention_days is reserved (no deletion is implemented); only 0 is accepted"),
        ]

    def _macro_checks(self) -> list[tuple[bool, str]]:
        # local imports: plain data modules that do not import the config
        from app.macro.risk import parse_window
        from app.macro.sources import SOURCES as MACRO_SOURCES

        unknown = [s for s in self.macro_sources if s not in MACRO_SOURCES]
        finite = all(math.isfinite(x) for x in (self.macro_request_timeout_seconds, self.macro_job_timeout_seconds,
                                                self.macro_unlist_min_fraction))
        windows_ok = True
        for text in (self.macro_window_critical, self.macro_window_high, self.macro_window_medium,
                     self.macro_window_low, *self.macro_window_overrides.values()):
            try:
                parse_window(text)
            except ValueError:
                windows_ok = False
        agent = self.macro_user_agent
        return [
            (not unknown, f"macro_sources has unknown ids {unknown[:5]}; known: {sorted(MACRO_SOURCES)}"),
            (len(set(self.macro_sources)) == len(self.macro_sources), "macro_sources lists a source twice"),
            (bool(agent) and len(agent) <= 120 and agent.isprintable() and "@" not in agent,
             "macro_user_agent must be 1..120 printable characters without an e-mail address"),
            (finite and 1 <= self.macro_request_timeout_seconds <= 120, "macro_request_timeout_seconds must be 1..120"),
            (100_000 <= self.macro_max_response_bytes <= 50_000_000, "macro_max_response_bytes must be 100000..50000000"),
            (1 <= self.macro_requests_per_minute_per_host <= 60, "macro_requests_per_minute_per_host must be 1..60"),
            (300 <= self.macro_min_poll_seconds <= 86400, "macro_min_poll_seconds must be 300..86400"),
            (0 <= self.macro_max_retries <= 5, "macro_max_retries must be 0..5"),
            (1 <= self.macro_request_budget_per_run <= 100, "macro_request_budget_per_run must be 1..100"),
            (finite and 10 <= self.macro_job_timeout_seconds <= 3600, "macro_job_timeout_seconds must be 10..3600"),
            (1 <= self.macro_max_consecutive_failures <= 100, "macro_max_consecutive_failures must be 1..100"),
            (60 <= self.macro_failure_backoff_seconds <= 86400, "macro_failure_backoff_seconds must be 60..86400"),
            (finite and 0.0 <= self.macro_unlist_min_fraction <= 1.0, "macro_unlist_min_fraction must be 0..1"),
            (windows_ok, "macro risk windows must be 'before,during,after' minutes, each 0..10080, during >= 1"),
            (100 <= self.macro_max_query_items <= 200_000, "macro_max_query_items must be 100..200000"),
            (self.macro_retention_days == 0,
             "macro_retention_days is reserved (no deletion is implemented); only 0 is accepted"),
        ]

    def _news_checks(self) -> list[tuple[bool, str]]:
        # local import: the registry is plain data and does not import the config
        from app.news.sources import SOURCES

        unknown = [s for s in self.news_sources if s not in SOURCES]
        finite = all(math.isfinite(x) for x in (self.news_request_timeout_seconds, self.news_job_timeout_seconds))
        agent = self.news_user_agent
        return [
            (not unknown, f"news_sources has unknown ids {unknown[:5]}; known: {sorted(SOURCES)}"),
            (len(set(self.news_sources)) == len(self.news_sources), "news_sources lists a source twice"),
            (bool(agent) and len(agent) <= 120 and agent.isprintable() and "@" not in agent,
             "news_user_agent must be 1..120 printable characters without an e-mail address"),
            (finite and 1 <= self.news_request_timeout_seconds <= 60, "news_request_timeout_seconds must be 1..60"),
            (10_000 <= self.news_max_response_bytes <= 20_000_000, "news_max_response_bytes must be 10000..20000000"),
            (1 <= self.news_max_items_per_source <= 1000, "news_max_items_per_source must be 1..1000"),
            (1 <= self.news_requests_per_minute_per_host <= 60, "news_requests_per_minute_per_host must be 1..60"),
            (60 <= self.news_min_poll_seconds <= 86400, "news_min_poll_seconds must be 60..86400"),
            (0 <= self.news_max_retries <= 5, "news_max_retries must be 0..5"),
            (1 <= self.news_request_budget_per_run <= 500, "news_request_budget_per_run must be 1..500"),
            (finite and 10 <= self.news_job_timeout_seconds <= 3600, "news_job_timeout_seconds must be 10..3600"),
            (1 <= self.news_max_consecutive_failures <= 100, "news_max_consecutive_failures must be 1..100"),
            (60 <= self.news_failure_backoff_seconds <= 86400, "news_failure_backoff_seconds must be 60..86400"),
            (1 <= self.news_okx_announcement_max_pages <= 10, "news_okx_announcement_max_pages must be 1..10"),
            (1 <= self.news_story_window_hours <= 168, "news_story_window_hours must be 1..168"),
            (50 <= self.news_summary_max_chars <= 2000, "news_summary_max_chars must be 50..2000"),
            (100 <= self.news_max_query_items <= 200_000, "news_max_query_items must be 100..200000"),
            (self.news_retention_days == 0,
             "news_retention_days is reserved (no deletion is implemented); only 0 is accepted"),
        ]

    def _derivatives_checks(self, pattern) -> list[tuple[bool, str]]:
        finite = all(math.isfinite(x) for x in (self.derivatives_job_timeout_seconds,
                                                self.derivatives_liquidations_min_coverage))
        bad = [s for s in self.derivatives_long_short_symbols if pattern is not None and not pattern.match(s)]
        return [
            (1 <= self.derivatives_max_symbols <= 500, "derivatives_max_symbols must be 1..500"),
            (1 <= self.derivatives_long_short_max_symbols <= 300, "derivatives_long_short_max_symbols must be 1..300"),
            (self.derivatives_long_short_max_symbols <= self.derivatives_max_symbols,
             "derivatives_long_short_max_symbols cannot exceed derivatives_max_symbols"),
            (len(self.derivatives_long_short_symbols) <= self.derivatives_long_short_max_symbols,
             "derivatives_long_short_symbols has more entries than derivatives_long_short_max_symbols"),
            (not bad, f"derivatives_long_short_symbols do not match the {self.derivatives_exchange} format: {bad[:5]}"),
            (1 <= self.derivatives_history_max_days <= 1500, "derivatives_history_max_days must be 1..1500"),
            (0 <= self.derivatives_backfill_max_requests <= 20000, "derivatives_backfill_max_requests must be 0..20000"),
            (1 <= self.derivatives_request_budget_per_cycle <= 5000, "derivatives_request_budget_per_cycle must be 1..5000"),
            (1 <= self.derivatives_batch_size <= 5000, "derivatives_batch_size must be 1..5000"),
            (0 <= self.derivatives_cooldown_seconds <= 86400, "derivatives_cooldown_seconds must be 0..86400"),
            (finite, "derivatives numeric settings must be finite"),
            (finite and 1 <= self.derivatives_job_timeout_seconds <= 7200, "derivatives_job_timeout_seconds must be 1..7200"),
            (1 <= self.derivatives_max_consecutive_failures <= 100, "derivatives_max_consecutive_failures must be 1..100"),
            (60 <= self.derivatives_freshness_funding_seconds <= 86400, "derivatives_freshness_funding_seconds must be 60..86400"),
            (60 <= self.derivatives_freshness_open_interest_seconds <= 86400,
             "derivatives_freshness_open_interest_seconds must be 60..86400"),
            (300 <= self.derivatives_freshness_long_short_seconds <= 172800,
             "derivatives_freshness_long_short_seconds must be 300..172800"),
            (30 <= self.derivatives_freshness_liquidations_seconds <= 86400,
             "derivatives_freshness_liquidations_seconds must be 30..86400"),
            (finite and 0.0 <= self.derivatives_liquidations_min_coverage <= 1.0,
             "derivatives_liquidations_min_coverage must be 0..1"),
            (60 <= self.derivatives_snapshot_min_interval_seconds <= 86400,
             "derivatives_snapshot_min_interval_seconds must be 60..86400"),
            (1 <= self.derivatives_interval_finality_grace_seconds <= 86400,
             "derivatives_interval_finality_grace_seconds must be 1..86400"),
            (self.derivatives_retention_days == 0,
             "derivatives_retention_days is reserved for a future stage (no deletion is implemented); only 0 is accepted"),
        ]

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

    def stream_symbol_list(self) -> list[str]:
        return self.stream_symbols or self.okx_symbols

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
            "stream_enabled": self.stream_enabled,
            "stream_embedded": self.stream_embedded,
            "scanner_enabled": self.scanner_enabled,
            "market_timeframes": ",".join(self.market_timeframes),
            "ai_enabled": self.ai_enabled,
            "ai_api_key_configured": self.ai_api_key is not None,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
