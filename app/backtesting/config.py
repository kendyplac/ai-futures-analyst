"""Backtest configuration (Stage 13): everything a run depends on, validated, hashed and stored with the run.

Cost scenarios are ASSUMPTIONS (no historical order-book data exists in this project): fees from the configuration
(OKX's published regular-tier perpetual fees are 0.02 % maker / 0.05 % taker), spread and slippage as fixed basis
points per fill, and an assumed funding rate only where no historical settled funding is stored.
"""

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any

from app.signals.rules import normalize_timeframe

ENGINE_VERSION = "backtest-engine-2"  # 2: richer decision records for research (Stage 13.5)
TIMEFRAMES = ("5m", "15m", "1H", "4H")
BAR_SECONDS = {"5m": 300, "15m": 900, "1H": 3600, "4H": 14400}
DEFAULT_MAX_HOLDING_BARS = {"5m": 48, "15m": 32, "1H": 48, "4H": 30}  # 4 h, 8 h, 2 days, 5 days
DEFAULT_EXIT_FRACTIONS = (0.5, 0.25, 0.25)  # of the position at TP1 / TP2 / TP3
MAX_SPAN = timedelta(days=366)
_SYMBOL = re.compile(r"[A-Z0-9]{1,30}-USDT-SWAP")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class CostScenario:
    """Per-fill costs in basis points of the fill price; all ASSUMPTIONS, never measurements."""

    maker_fee_bps: float
    taker_fee_bps: float
    spread_bps: float  # full bid/ask spread; a market fill pays half of it
    slippage_bps: float  # market entries and time / end exits
    stop_slippage_bps: float  # stop exits (fast markets)
    assumed_funding_rate_8h: float  # only where no historical settled funding is stored; against the position

    def as_dict(self) -> dict[str, float]:
        return asdict(self)


DEFAULT_SCENARIOS = {
    "optimistic": CostScenario(2.0, 5.0, 1.0, 1.0, 2.0, 0.0),
    "base": CostScenario(2.0, 5.0, 2.0, 3.0, 5.0, 0.0001),
    "stress": CostScenario(5.0, 10.0, 5.0, 10.0, 20.0, 0.0003),
}


@dataclass(frozen=True)
class BacktestConfig:
    symbols: tuple[str, ...]
    timeframes: tuple[str, ...]
    start: datetime  # first decision time (inclusive)
    end: datetime  # end of the test period: no decision at or after it, positions closed by it
    initial_capital: Decimal = Decimal(10000)  # HYPOTHETICAL capital of the simulation
    risk_percent: Decimal = Decimal("0.5")
    leverage: Decimal | None = None
    max_concurrent_positions: int = 3
    max_portfolio_exposure_percent: Decimal = Decimal(300)
    step_bars: int = 1
    max_holding_bars: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_MAX_HOLDING_BARS))
    exit_fractions: tuple[float, ...] = DEFAULT_EXIT_FRACTIONS
    scenarios: dict[str, CostScenario] = field(default_factory=lambda: dict(DEFAULT_SCENARIOS))
    instruments: dict[str, dict[str, str]] = field(default_factory=dict)  # symbol -> contract specification
    instrument_source: str = "not supplied"
    fractional_units: bool = False  # explicit HYPOTHETICAL: base-asset quantities at 1e-8, no lot constraints
    macro_mode: str = "unavailable"  # unavailable: historical macro coverage not required (documented); strict
    ai_mode: str = "disabled"  # disabled | point_in_time (stored outputs created by the decision time)
    signal_overrides: dict[str, Any] = field(default_factory=dict)
    risk_overrides: dict[str, Any] = field(default_factory=dict)
    in_sample_end: datetime | None = None
    validation_end: datetime | None = None
    walk_forward_days: int | None = None
    bootstrap_samples: int = 2000
    seed: int = 13
    max_decisions: int = 20000

    def as_dict(self) -> dict[str, Any]:
        d = {f.name: getattr(self, f.name) for f in fields(self)}
        d["symbols"], d["timeframes"], d["exit_fractions"] = list(self.symbols), list(self.timeframes), list(
            self.exit_fractions)
        d["scenarios"] = {k: v.as_dict() for k, v in self.scenarios.items()}
        for k in ("initial_capital", "risk_percent", "leverage", "max_portfolio_exposure_percent"):
            d[k] = None if d[k] is None else format(d[k], "f")
        for k in ("start", "end", "in_sample_end", "validation_end"):
            d[k] = None if d[k] is None else d[k].isoformat()
        return d

    def config_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.as_dict(), sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def segments(self) -> list[tuple[str, datetime, datetime]]:
        """Chronological, non-overlapping segments; no split configured = one in-sample segment."""
        if self.in_sample_end is None:
            return [("in_sample", self.start, self.end)]
        if self.validation_end is None:
            return [("in_sample", self.start, self.in_sample_end), ("out_of_sample", self.in_sample_end, self.end)]
        return [("in_sample", self.start, self.in_sample_end), ("validation", self.in_sample_end, self.validation_end),
                ("out_of_sample", self.validation_end, self.end)]

    def walk_forward_windows(self) -> list[tuple[str, datetime, datetime]]:
        if not self.walk_forward_days:
            return []
        out, t, size = [], self.start, timedelta(days=self.walk_forward_days)
        while t < self.end:
            out.append((f"window_{len(out) + 1}", t, min(t + size, self.end)))
            t += size
        return out


def _dec(name: str, value: Any, *, positive: bool = True) -> Decimal:
    try:
        d = Decimal(str(value))
    except Exception:  # noqa: BLE001 - any parse failure is a configuration error
        raise ConfigError(f"{name} must be a number") from None
    if not d.is_finite() or (positive and d <= 0) or d < 0:
        raise ConfigError(f"{name} must be a finite number {'> 0' if positive else '>= 0'}")
    return d


def _aware(name: str, value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        raise ConfigError(f"{name} needs a timezone")
    return value.astimezone(UTC)


def build(settings: Any, *, now: datetime, **values: Any) -> BacktestConfig:
    """A validated configuration. Risk % and leverage limits come from the Stage 12.5 settings; nothing is assumed
    about a real account (the capital is the simulation's own, hypothetical)."""
    from app.risk.engine import RiskParams
    from app.signals import scoring, scoring_intraday

    v = dict(values)
    symbols = tuple(dict.fromkeys(s.strip().upper() for s in v.pop("symbols", ()) if s.strip()))
    if not symbols or len(symbols) > 20 or any(not _SYMBOL.fullmatch(s) for s in symbols):
        raise ConfigError("give 1..20 OKX USDT perpetuals, e.g. BTC-USDT-SWAP")
    tfs = []
    for t in v.pop("timeframes", ()):
        canonical = normalize_timeframe(t)
        if canonical is None:
            raise ConfigError(f"timeframe {t!r}: allowed 5m, 15m, 1H, 4H (1h / 4h accepted)")
        tfs.append(canonical)
    timeframes = tuple(dict.fromkeys(tfs))
    if not timeframes:
        raise ConfigError("give at least one timeframe")
    start, end = _aware("start", v.pop("start", None)), _aware("end", v.pop("end", None))
    if start is None or end is None or not start < end:
        raise ConfigError("start and end are required, with start < end")
    if end > now:
        raise ConfigError("end cannot be in the future")
    if end - start > MAX_SPAN:
        raise ConfigError("the period may span at most 366 days")
    cfg = BacktestConfig(symbols=symbols, timeframes=timeframes, start=start, end=end)
    changes: dict[str, Any] = {}
    for key in ("initial_capital", "risk_percent", "max_portfolio_exposure_percent"):
        if v.get(key) is not None:
            changes[key] = _dec(key, v.pop(key))
        v.pop(key, None)
    if v.get("leverage") is not None:
        changes["leverage"] = _dec("leverage", v.pop("leverage"))
    v.pop("leverage", None)
    for key in ("max_concurrent_positions", "step_bars", "walk_forward_days", "bootstrap_samples", "seed",
                "max_decisions", "fractional_units", "macro_mode", "ai_mode", "instrument_source"):
        if v.get(key) is not None:
            changes[key] = v.pop(key)
        v.pop(key, None)
    for key in ("in_sample_end", "validation_end"):
        changes[key] = _aware(key, v.pop(key, None))
    if v.get("max_holding_bars"):
        merged = dict(DEFAULT_MAX_HOLDING_BARS)
        for k, n in v.pop("max_holding_bars").items():
            if normalize_timeframe(k) is None:
                raise ConfigError(f"max_holding_bars: unknown timeframe {k!r}")
            merged[normalize_timeframe(k)] = n
        changes["max_holding_bars"] = merged
    v.pop("max_holding_bars", None)
    if v.get("exit_fractions") is not None:
        changes["exit_fractions"] = tuple(float(x) for x in v.pop("exit_fractions"))
    v.pop("exit_fractions", None)
    if v.get("scenarios") is not None:
        scen = {}
        for name, spec in v.pop("scenarios").items():
            base = DEFAULT_SCENARIOS.get(name, DEFAULT_SCENARIOS["base"])
            scen[name] = spec if isinstance(spec, CostScenario) else replace(base, **spec)
        changes["scenarios"] = scen
    v.pop("scenarios", None)
    if v.get("instruments"):
        changes["instruments"] = {s.upper(): {k: str(x) for k, x in spec.items() if x is not None}
                                  for s, spec in v.pop("instruments").items()}
    v.pop("instruments", None)
    for key in ("signal_overrides", "risk_overrides"):
        if v.get(key):
            changes[key] = dict(v.pop(key))
        v.pop(key, None)
    if v:
        raise ConfigError(f"unknown configuration keys {sorted(v)}")
    cfg = replace(cfg, **changes)

    risk = RiskParams.from_settings(settings)
    problems = []
    if not 0 < cfg.risk_percent <= Decimal(str(risk.max_risk_percent)):
        problems.append(f"risk_percent must be > 0 and <= the risk engine maximum {risk.max_risk_percent:g}")
    if cfg.leverage is not None and not 1 <= cfg.leverage <= Decimal(str(risk.max_leverage)):
        problems.append(f"leverage must be 1..{risk.max_leverage:g} (the risk engine maximum)")
    if not 1 <= cfg.max_concurrent_positions <= 20:
        problems.append("max_concurrent_positions must be 1..20")
    if not 1 <= cfg.step_bars <= 100:
        problems.append("step_bars must be 1..100")
    if any(not isinstance(cfg.max_holding_bars.get(t), int) or not 1 <= cfg.max_holding_bars[t] <= 1000
           for t in TIMEFRAMES):
        problems.append("max_holding_bars must be 1..1000 per timeframe")
    if not cfg.exit_fractions or any(not 0 < f <= 1 for f in cfg.exit_fractions) or \
            abs(sum(cfg.exit_fractions) - 1) > 1e-9:
        problems.append("exit_fractions must be > 0 and sum to 1")
    ratios = {t: len(risk.take_profit_ratios[t]) for t in timeframes}
    if any(n != len(cfg.exit_fractions) for n in ratios.values()):
        problems.append(f"exit_fractions need one fraction per take-profit target {ratios}")
    if not cfg.scenarios or "base" not in cfg.scenarios:
        problems.append("a 'base' cost scenario is required")
    for name, sc in cfg.scenarios.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,23}", name):
            problems.append(f"scenario name {name!r} must be lower-case letters, digits, _")
        vals = list(asdict(sc).values())
        if any(not isinstance(x, (int, float)) or math.isnan(x) or not 0 <= x <= 500 for x in vals[:5]) or \
                not -0.01 <= sc.assumed_funding_rate_8h <= 0.01:
            problems.append(f"scenario {name}: costs 0..500 bps, assumed funding -0.01..0.01")
    if cfg.macro_mode not in ("unavailable", "strict"):
        problems.append("macro_mode must be unavailable or strict")
    if cfg.ai_mode not in ("disabled", "point_in_time"):
        problems.append("ai_mode must be disabled or point_in_time")
    if cfg.in_sample_end is None and cfg.validation_end is not None:
        problems.append("validation_end needs in_sample_end")
    bounds = [b for b in (cfg.start, cfg.in_sample_end, cfg.validation_end, cfg.end) if b is not None]
    if any(not a < b for a, b in pairwise(bounds)):
        problems.append("split boundaries must satisfy start < in_sample_end < validation_end < end")
    if cfg.walk_forward_days is not None and not 1 <= cfg.walk_forward_days <= 366:
        problems.append("walk_forward_days must be 1..366")
    if not 100 <= cfg.bootstrap_samples <= 20000:
        problems.append("bootstrap_samples must be 100..20000")
    if not 1 <= cfg.max_decisions <= 200000:
        problems.append("max_decisions must be 1..200000")
    unknown_sym = [s for s in cfg.instruments if s not in cfg.symbols]
    if unknown_sym:
        problems.append(f"instrument specifications for symbols not in the run: {unknown_sym}")
    for s, spec in cfg.instruments.items():
        if set(spec) - {"contract_value", "lot_size", "min_size", "tick_size", "max_leverage"} or \
                "contract_value" not in spec or "lot_size" not in spec:
            problems.append(f"{s}: a specification needs contract_value and lot_size (optional min_size, "
                            "tick_size, max_leverage)")
            continue
        for k, x in spec.items():
            try:
                ok = Decimal(x).is_finite() and Decimal(x) > 0
            except Exception:  # noqa: BLE001
                ok = False
            if not ok:
                problems.append(f"{s}: {k} must be a positive number")
    sig_fields = {f.name for f in fields(scoring.Params)} | {f.name for f in fields(scoring_intraday.IntradayParams)}
    bad = sorted(set(cfg.signal_overrides) - sig_fields)
    if bad:
        problems.append(f"unknown signal parameters {bad}")
    bad = sorted(set(cfg.risk_overrides) - {f.name for f in fields(RiskParams)})
    if bad:
        problems.append(f"unknown risk parameters {bad}")
    if problems:
        raise ConfigError("; ".join(problems))
    return cfg


def config_from_dict(d: dict[str, Any], settings: Any, *, now: datetime) -> BacktestConfig:
    """The configuration stored with a run, rebuilt (for verification by replay)."""
    values = dict(d)
    for k in ("start", "end", "in_sample_end", "validation_end"):
        values[k] = datetime.fromisoformat(values[k]) if values.get(k) else None
    values["scenarios"] = {k: CostScenario(**v) for k, v in values["scenarios"].items()}
    return build(settings, now=now, **values)
