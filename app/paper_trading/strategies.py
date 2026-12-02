"""Versioned strategy configurations (Stage 14) - what a forward test is allowed to run.

A strategy VERSION is the complete, explicit configuration of a trading rule set: the signal and risk rule versions
and every parameter, the overlays of a candidate, entry and exit rules, position sizing and portfolio limits, cost
and funding assumptions, data requirements and the conditions that invalidate a forward run. It is materialized ONCE
(``freeze``), hashed and stored; the forward engine then reads ONLY the stored configuration - never the current
settings - so a later change of settings or defaults cannot silently change a running test. A changed configuration
is refused under the same version name: it needs a new version and a new forward run.

Statuses (never promoted automatically):

* ``baseline``        - the production rules as they are, the reference every candidate is compared with;
* ``experimental``    - a candidate under research; NOT frozen, cannot be forward-tested;
* ``frozen_forward``  - a frozen candidate for forward observation. Freezing proves nothing: until a forward
  evaluation says otherwise it is ``UNVALIDATED — FORWARD OBSERVATION ONLY``;
* ``validated``       - reserved for a strategy that passed a forward evaluation AND a human review. No code path
  in this project sets it;
* ``retired``         - no longer used.

Stage 13.6 result (docs/STRATEGY_RESEARCH.md): no variant passed the pre-registered protocol, so the frozen forward
candidate is the CURRENT strategy, unchanged, labelled UNVALIDATED. SIMULATED trading only: nothing here can place
an order.
"""

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

ENGINE_VERSION = "paper-engine-1"
STATUSES = ("baseline", "experimental", "frozen_forward", "validated", "retired")
DESIGNATIONS = {
    "baseline": "BASELINE — CURRENT PRODUCTION RULES (REFERENCE, NOT VALIDATED)",
    "experimental": "EXPERIMENTAL — NOT FROZEN, NOT FORWARD-TESTED",
    "frozen_forward": "UNVALIDATED — FORWARD OBSERVATION ONLY",
    "validated": "VALIDATED (HUMAN REVIEW REQUIRED)",
    "retired": "RETIRED",
}
STARTABLE = ("baseline", "frozen_forward")
SIMULATED = "SIMULATED — paper trading with hypothetical capital; no order is placed, no real money is involved"
SYMBOLS = ("BTC-USDT-SWAP", "ETH-USDT-SWAP")
TIMEFRAMES = ("5m", "15m", "1H", "4H")
# OKX contract specifications (public instrument list, as used for the Stage 13 / 13.5 backtests): contract value,
# lot size and minimum size in contracts, tick size in USDT
INSTRUMENTS = {"BTC-USDT-SWAP": {"contract_value": "0.01", "lot_size": "0.01", "min_size": "0.01", "tick_size": "0.1"},
               "ETH-USDT-SWAP": {"contract_value": "0.1", "lot_size": "0.01", "min_size": "0.01", "tick_size": "0.01"}}
# Stage 14.1 target universe: the published OKX specifications (public instruments API, read 2026-12-02). A version
# stores the specifications of its own symbols only, so adding entries here never changes an existing version.
INSTRUMENTS.update({
    "SOL-USDT-SWAP": {"contract_value": "1", "lot_size": "0.01", "min_size": "0.01", "tick_size": "0.01"},
    "XRP-USDT-SWAP": {"contract_value": "100", "lot_size": "0.01", "min_size": "0.01", "tick_size": "0.0001"},
    "BNB-USDT-SWAP": {"contract_value": "0.01", "lot_size": "1", "min_size": "1", "tick_size": "0.01"},
    "DOGE-USDT-SWAP": {"contract_value": "1000", "lot_size": "0.01", "min_size": "0.01", "tick_size": "0.00001"},
    "ZEC-USDT-SWAP": {"contract_value": "0.01", "lot_size": "1", "min_size": "1", "tick_size": "0.01"},
    "HYPE-USDT-SWAP": {"contract_value": "0.1", "lot_size": "1", "min_size": "1", "tick_size": "0.001"},
    "NEAR-USDT-SWAP": {"contract_value": "10", "lot_size": "0.1", "min_size": "0.1", "tick_size": "0.001"},
    "PEPE-USDT-SWAP": {"contract_value": "10000000", "lot_size": "0.1", "min_size": "0.1",
                       "tick_size": "0.0000000001"},
    "ADA-USDT-SWAP": {"contract_value": "100", "lot_size": "0.1", "min_size": "0.1", "tick_size": "0.0001"},
    "LINK-USDT-SWAP": {"contract_value": "1", "lot_size": "0.1", "min_size": "0.1", "tick_size": "0.001"},
    "LTC-USDT-SWAP": {"contract_value": "1", "lot_size": "0.1", "min_size": "0.1", "tick_size": "0.01"},
    "AVAX-USDT-SWAP": {"contract_value": "1", "lot_size": "0.1", "min_size": "0.1", "tick_size": "0.001"},
    "SUI-USDT-SWAP": {"contract_value": "1", "lot_size": "1", "min_size": "1", "tick_size": "0.0001"},
})
INVALIDATION = [
    "the stored configuration no longer matches its hash (tampering or corruption): the run is invalidated",
    "this build no longer has a signal / risk rules version the configuration names: the run is invalidated",
    "the paper engine version differs from the configuration's: the run is invalidated (a new run is required)",
    "a stopped run is final; changing any parameter requires a NEW version and a NEW forward run",
]


class StrategyError(ValueError):
    pass


@dataclass(frozen=True)
class Definition:
    version: str
    status: str
    description: str
    overlays: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    symbols: tuple[str, ...] = SYMBOLS
    timeframes: tuple[str, ...] = TIMEFRAMES
    portfolio: dict[str, Any] = field(default_factory=dict)  # overrides of the default portfolio limits
    # Stage 14.1: start only when every symbol passes app.research.instruments.readiness (not part of the config)
    requires_admission: bool = False


RESEARCH_SUMMARY = {
    "document": "docs/STRATEGY_RESEARCH.md",
    "historical_result": ("no measurable edge: 15m / 5m lose about 0.23 R per trade after assumed base costs in "
                          "training (95 % bootstrap intervals below 0); 1H / 4H samples too small"),
    "stage_13_5": "8 pre-registered single filters: none survived training",
    "stage_13_6": ("4 pre-registered variants (wider stop 1.5x, confirmation entry, strong trend, cost <= 0.20 R): "
                   "none survived training under the protocol; nothing is statistically credible"),
    "conclusion": "the current strategy is frozen unchanged for forward OBSERVATION; it is not validated",
}

# Stage 14.1: the target universe in stages of 5 / 10 / 15 (the owner's order - never chosen by results). Same
# rules and parameters as forward-candidate-1; only the instruments differ. Each stage is a separate version and run.
_UNIVERSE = ("BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "ZEC", "HYPE", "NEAR", "PEPE", "ADA", "LINK", "LTC", "AVAX",
             "SUI")
UNIVERSE_STAGES = {n: tuple(f"{c}-USDT-SWAP" for c in _UNIVERSE[:n]) for n in (5, 10, 15)}
UNIVERSE_EVIDENCE = {**RESEARCH_SUMMARY,
                     "universe": ("Stage 14.1 target universe: 15 OKX USDT perpetuals in the owner's order; a stage is "
                                  "the first 5 / 10 / 15 of that list, never chosen by results"),
                     "instrument_source": "OKX public instruments API, read 2026-12-02",
                     "admission": "app.research.instruments.readiness (data and instrument quality only)"}


def _universe_definition(n: int) -> Definition:
    return Definition(f"forward-u{n}-1", "frozen_forward",
                      f"The current strategy, unchanged (as forward-candidate-1), on the first {n} coins of the Stage "
                      "14.1 target universe. UNVALIDATED — FORWARD OBSERVATION ONLY. Starts only when every coin is "
                      "admissible.", evidence=UNIVERSE_EVIDENCE, symbols=UNIVERSE_STAGES[n], requires_admission=True)


DEFINITIONS: dict[str, Definition] = {d.version: d for d in (
    Definition("production-baseline-1", "baseline",
               "The current production signal and risk rules with the Stage 13 execution model: the reference "
               "every candidate is compared with.", evidence=RESEARCH_SUMMARY),
    Definition("forward-candidate-1", "frozen_forward",
               "The current strategy, unchanged (no Stage 13.6 variant passed), frozen for forward observation. "
               "UNVALIDATED — FORWARD OBSERVATION ONLY.", evidence=RESEARCH_SUMMARY),
    Definition("candidate-wider-stop-1", "experimental",
               "Research variant: the risk engine's stop distance x1.5 with targets at the same R multiples. Best "
               "Stage 13.6 direction on 5m (+0.16 R in training) but still negative under stress costs; NOT "
               "frozen, not forward-tested.", overlays={"stop_scale": 1.5},
               evidence={**RESEARCH_SUMMARY, "variant": "wider_stop_1_5x (research-candidates-2)"}),
    *(_universe_definition(n) for n in (5, 10, 15)),
)}


def canonical(obj: Any) -> str:
    from app.derivatives.api import exact_json

    return json.dumps(exact_json(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def config_hash(config: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(config).encode()).hexdigest()


def materialize(definition: Definition, settings: Any) -> dict[str, Any]:
    """The complete configuration of a version, from the production rule parameters in effect NOW (with the
    documented modes of the Stage 13 research) and the definition's overlays."""
    from app.backtesting.config import (
        DEFAULT_EXIT_FRACTIONS,
        DEFAULT_MAX_HOLDING_BARS,
        DEFAULT_SCENARIOS,
    )
    from app.backtesting.replay import _override
    from app.risk.engine import RULES_VERSION as RISK_RULES
    from app.risk.engine import RiskParams
    from app.signals.rules import TIMEFRAME_RULES, params_for

    if definition.status not in STATUSES:
        raise StrategyError(f"unknown status {definition.status!r}")
    macro = {"require_macro_coverage": False}  # the research mode: macro coverage not required (event risk applies)
    signal = {tf: _override(params_for(tf, settings), macro).as_dict() for tf in TIMEFRAMES}
    risk = _override(RiskParams.from_settings(settings), macro)
    scale = float(definition.overlays.get("stop_scale", 1.0))
    if not 1.0 <= scale <= 3.0:
        raise StrategyError("stop_scale must be 1.0..3.0")
    if not definition.symbols or any(s not in INSTRUMENTS for s in definition.symbols):
        raise StrategyError(f"symbols must be among {sorted(INSTRUMENTS)} (contract specifications needed)")
    if not definition.timeframes or any(tf not in TIMEFRAMES for tf in definition.timeframes):
        raise StrategyError(f"timeframes must be among {list(TIMEFRAMES)}")
    portfolio = {"initial_capital": "10000", "risk_percent": "0.5", "leverage": None,
                 "max_concurrent_positions": 3, "max_portfolio_exposure_percent": "300",
                 "max_aggregate_risk_percent": risk.max_aggregate_risk_percent,
                 "one_position_per_symbol": True, "cooldown_bars": 0,
                 "sizing": "risk engine size_position on the simulated REALIZED equity at the decision",
                 **definition.portfolio}
    return {
        "version": definition.version, "status": definition.status, "designation": DESIGNATIONS[definition.status],
        "description": definition.description, "engine_version": ENGINE_VERSION, "mode": SIMULATED,
        "exchange": "okx", "symbols": list(definition.symbols), "timeframes": list(definition.timeframes),
        "signal": {"rules": {tf: TIMEFRAME_RULES[tf] for tf in definition.timeframes},
                   "params": {tf: signal[tf] for tf in definition.timeframes},
                   "modes": {"macro": "coverage not required (documented research mode); known event risk applies",
                             "ai": "disabled (AI outputs are not used)"}},
        "risk": {"rules": RISK_RULES, "params": risk.as_dict()},
        "overlays": {"stop_scale": scale, "filters": list(definition.overlays.get("filters", []))},
        "outcomes": {"LONG": "signal LONG, risk APPROVED / REDUCED, overlays and portfolio limits pass",
                     "SHORT": "signal SHORT, risk APPROVED / REDUCED, overlays and portfolio limits pass",
                     "NO_TRADE": "anything else, with every reason recorded"},
        "entry": {"order": "simulated market (taker) order at the OPEN of the bar after the decision bar",
                  "valid_for_bars": 1, "cancelled_if": ["the entry bar opens beyond the stop",
                                                        "the entry bar opens beyond the last target",
                                                        "the entry bar is still missing after the data wait"]},
        "exits": {"stop": "the risk assessment's stop (scaled by stop_scale), never moved",
                  "take_profits": "the assessment's targets (1R / 2R / 3R by default), simulated limit fills on touch",
                  "take_profit_fractions": list(DEFAULT_EXIT_FRACTIONS),
                  "max_holding_bars": dict(DEFAULT_MAX_HOLDING_BARS),
                  "ambiguous_bar": "stop first (a bar reaching the stop and a target is a loss for the remainder)",
                  "gap": "a bar opening through the stop fills the remainder at the open"},
        "portfolio": portfolio,
        "costs": {"primary_scenario": "base", "report_scenarios": ["base", "stress"],
                  "scenarios": {k: v.as_dict() for k, v in DEFAULT_SCENARIOS.items()},
                  "note": "ASSUMPTIONS (basis points per fill); no order-book or fill data exists"},
        "funding": ("stored OKX settled funding while a position is open; where none is stored yet, the scenario's "
                    "assumed rate against the position"),
        "instruments": {s: INSTRUMENTS[s] for s in definition.symbols},
        "data": {"final_candles_only": True, "decision_candle_wait_seconds": 600,
                 "catch_up_after_seconds": "one bar of the timeframe", "max_decisions_per_tick": 2000,
                 "gap_wait_seconds": 1800},
        "invalidation": INVALIDATION,
        "evidence": definition.evidence,
    }


def verify_config(config: dict[str, Any], stored_hash: str) -> list[str]:
    """Integrity problems of a stored configuration in THIS build (empty = usable)."""
    from app.risk.engine import RULES_VERSION as RISK_RULES
    from app.signals.rules import REGISTRY, TIMEFRAME_RULES

    problems = []
    if config_hash(config) != stored_hash:
        problems.append("configuration hash mismatch")
    if config.get("engine_version") != ENGINE_VERSION:
        problems.append(f"paper engine {config.get('engine_version')} != this build's {ENGINE_VERSION}")
    for tf, rules in (config.get("signal") or {}).get("rules", {}).items():
        if rules not in REGISTRY or TIMEFRAME_RULES.get(tf) != rules:
            problems.append(f"signal rules {rules} for {tf} not available in this build")
    if (config.get("risk") or {}).get("rules") != RISK_RULES:
        problems.append(f"risk rules {(config.get('risk') or {}).get('rules')} != this build's {RISK_RULES}")
    return problems


def definitions_view() -> list[dict[str, Any]]:
    return [{"version": d.version, "status": d.status, "designation": DESIGNATIONS[d.status],
             "description": d.description, "overlays": d.overlays, "startable": d.status in STARTABLE,
             "symbols": list(d.symbols), "requires_admission": d.requires_admission}
            for d in DEFINITIONS.values()]
