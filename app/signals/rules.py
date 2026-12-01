"""The signal rules registry (Stages 11-12): which rules version scores which timeframe, and every rules version this
build can re-compute (``verify``). Each version is a pure function with its own parameter class; a stored signal names
its version and is always re-computed with it - a new version never re-scores an old signal.

* ``signal-rules-1`` (Stage 11, ``scoring.py``) - 1H and 4H, unchanged;
* ``signal-rules-intraday-1`` (Stage 12, ``scoring_intraday.py``) - 5m and 15m, experimental.

Timeframe names follow the OKX bar sizes used by the derivatives analytics: ``5m``, ``15m``, ``1H``, ``4H``; ``1h`` and
``4h`` are accepted as aliases of ``1H`` and ``4H``. Nothing else (OKX's ``1M`` means one MONTH, so case matters).
"""

from dataclasses import fields
from typing import Any

from app.signals import scoring, scoring_intraday

REGISTRY: dict[str, tuple[Any, Any]] = {
    scoring.RULES_VERSION: (scoring.score, scoring.Params),
    scoring_intraday.RULES_VERSION: (scoring_intraday.score, scoring_intraday.IntradayParams),
}
TIMEFRAME_RULES = {"5m": scoring_intraday.RULES_VERSION, "15m": scoring_intraday.RULES_VERSION,
                   "1H": scoring.RULES_VERSION, "4H": scoring.RULES_VERSION}
TIMEFRAMES = tuple(TIMEFRAME_RULES)
ALIASES = {"5m": "5m", "15m": "15m", "1H": "1H", "1h": "1H", "4H": "4H", "4h": "4H"}


def normalize_timeframe(text: str | None) -> str | None:
    """'1h' -> '1H'; an unknown spelling -> None."""
    return ALIASES.get((text or "").strip())


def params_for(timeframe: str, settings: Any) -> Any:
    _, params_cls = REGISTRY[TIMEFRAME_RULES[timeframe]]
    return params_cls.from_settings(settings)


def score_for(timeframe: str, inputs: dict[str, Any], params: Any) -> dict[str, Any]:
    fn, _ = REGISTRY[TIMEFRAME_RULES[timeframe]]
    return fn(inputs, params)


def recompute(rules_version: str, inputs: dict[str, Any], params: dict[str, Any]) -> dict[str, Any] | None:
    """Re-compute with a stored rules version and stored parameters; None if this build lacks the version."""
    entry = REGISTRY.get(rules_version)
    if entry is None:
        return None
    fn, params_cls = entry
    expected = {f.name for f in fields(params_cls)}
    if not isinstance(params, dict) or set(params) != expected:  # a missing key must not be filled by a default
        raise ValueError(f"stored parameters do not match {rules_version}: "
                         f"missing {sorted(expected - set(params or {}))}, unknown {sorted(set(params or {}) - expected)}")
    return fn(inputs, params_cls.from_dict(params))


def description(timeframe: str | None, settings: Any) -> dict[str, Any]:
    """The rules a new signal of ``timeframe`` would use (default: the 1H / 4H rules, plus the timeframe map)."""
    if timeframe in scoring_intraday.TIMEFRAMES:
        out = scoring_intraday.rules_description(scoring_intraday.IntradayParams.from_settings(settings))
    else:
        out = scoring.rules_description(scoring.Params.from_settings(settings))
    return {**out, "verifiable_rules_versions": sorted(REGISTRY), "timeframe_rules": dict(TIMEFRAME_RULES)}
