"""Risk assessment and verification (Stage 12.5). Assessing is a separate, deliberate operation (the CLI); the API only
reads stored assessments. Nothing is traded, no order is placed, no exchange trading API exists in this project.

``assess``: for each stored signal, gather the point-in-time risk inputs at ONE ``as_of`` (``inputs.gather``), run
the pure engine (``engine.assess``) and store the assessment with its inputs, parameters, rules version and input hash
- the signal itself is never modified. ``dry_run`` computes and returns without storing (account inputs included).

``verify``: re-compute a stored assessment from its stored inputs and parameters with the rules version it was made
with and compare - the proof that an assessment is reproducible and was not altered by later rule changes.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.derivatives.api import exact_json
from app.risk import engine as risk_engine
from app.risk.inputs import InputError, gather
from app.risk.repository import RiskRepository
from app.signals.repository import SignalRepository
from app.signals.service import input_hash

# rules version -> (assess function, parameter class); a stored assessment is always re-computed with its own version
REGISTRY: dict[str, tuple[Any, Any]] = {risk_engine.RULES_VERSION: (risk_engine.assess, risk_engine.RiskParams)}


class InvalidRequest(ValueError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def compute(engine: Any, settings: Any, *, signal: Any, as_of: datetime, account: dict[str, Any] | None,
            instrument: dict[str, Any] | None) -> dict[str, Any]:
    """Inputs, parameters, result and hash of one assessment (nothing stored)."""
    params = risk_engine.RiskParams.from_settings(settings)
    inputs = gather(engine, settings, signal=signal, as_of=as_of, account=account, instrument=instrument)
    return {"inputs": inputs, "params": params.as_dict(), "result": exact_json(risk_engine.assess(inputs, params)),
            "input_hash": input_hash(inputs)}


def row_for(signal: Any, c: dict[str, Any], *, as_of: datetime, created_at: datetime) -> dict[str, Any]:
    r, inputs = c["result"], c["inputs"]
    stop = r.get("stop") or {}
    sizing = r.get("sizing") or {}
    sized = sizing.get("status") in ("ok", "reduced")
    supplied = {k: inputs.get(k) for k in ("account", "instrument") if inputs.get(k)}
    return {"signal_id": signal.id, "exchange": signal.exchange, "symbol": signal.symbol,
            "timeframe": signal.timeframe, "signal_decision": signal.decision, "direction": r.get("direction"),
            "as_of": as_of, "signal_as_of": signal.as_of, "created_at": created_at,
            "rules_version": r["rules_version"], "decision": r["decision"],
            "entry_reference": _dec(r.get("entry_reference")), "stop_loss": _dec(stop.get("price")),
            "stop_distance": _dec(stop.get("distance")),
            "take_profits": [{k: t[k] for k in ("name", "ratio", "price", "reward_risk", "reward_risk_after_fees")}
                             for t in r.get("take_profits") or []],
            "sizing_inputs": supplied or None, "sizing": sizing,
            "quantity": _dec(sizing.get("quantity_base")) if sized else None,
            "notional": _dec(sizing.get("notional")) if sized else None,
            "leverage": _dec((inputs.get("account") or {}).get("leverage")),
            "margin_estimate": _dec(sizing.get("margin_estimate")) if sized else None,
            "block_reasons": r["block_reasons"], "input_hash": c["input_hash"], "inputs": inputs,
            "params": c["params"], "result": r}


def assess(engine: Any, settings: Any, *, signal_ids: list[int], as_of: datetime | None = None,
           account: dict[str, Any] | None = None, instrument: dict[str, Any] | None = None,
           clock: Callable[[], datetime] = lambda: datetime.now(UTC), dry_run: bool = False) -> dict[str, Any]:
    now = clock()
    as_of = now if as_of is None else as_of
    if as_of.tzinfo is None:
        raise InvalidRequest("invalid_as_of", "as_of needs a timezone")
    if as_of > now:
        raise InvalidRequest("invalid_as_of", "as_of cannot be in the future")
    as_of = as_of.astimezone(UTC)
    ids = list(dict.fromkeys(signal_ids))
    if not ids or any(not isinstance(i, int) or i < 1 for i in ids):
        raise InvalidRequest("invalid_parameter", "give at least one signal id (a positive integer)")
    if len(ids) > settings.risk_max_signals_per_run:
        raise InvalidRequest("invalid_parameter", f"at most {settings.risk_max_signals_per_run} signals per run")
    signals = SignalRepository(engine)
    found = {i: signals.get(i, as_of=as_of) for i in ids}
    unknown = [i for i, s in found.items() if s is None]
    if unknown:
        raise InvalidRequest("not_found", f"no such signal known at as_of: {unknown[:10]}")
    repo = RiskRepository(engine)
    items = []
    for signal_id, signal in found.items():
        c = compute(engine, settings, signal=signal, as_of=as_of, account=account, instrument=instrument)
        r = c["result"]
        assessment_id = None
        if not dry_run:
            assessment_id = repo.save(row_for(signal, c, as_of=as_of, created_at=clock()))
        items.append({"id": assessment_id, "signal_id": signal_id, "symbol": signal.symbol,
                      "timeframe": signal.timeframe, "signal_decision": signal.decision, "decision": r["decision"],
                      "direction": r["direction"], "entry_reference": r["entry_reference"],
                      "stop_loss": (r.get("stop") or {}).get("price"),
                      "take_profits": [{"name": t["name"], "price": t["price"]} for t in r["take_profits"]],
                      "sizing_status": (r.get("sizing") or {}).get("status"), "block_reasons": r["block_reasons"],
                      "summary": r["explanation"]["summary"], "input_hash": c["input_hash"],
                      **({"result": r, "inputs": c["inputs"]} if dry_run else {})})
    return {"as_of": as_of, "assessed_at": now, "dry_run": dry_run, "rules_version": risk_engine.RULES_VERSION,
            "params": risk_engine.RiskParams.from_settings(settings).as_dict(), "assessments": items}


def recompute(rules_version: str, inputs: dict[str, Any], params: dict[str, Any]) -> dict[str, Any] | None:
    entry = REGISTRY.get(rules_version)
    if entry is None:
        return None
    fn, params_cls = entry
    if not isinstance(params, dict):
        raise TypeError("stored parameters are not an object")
    return exact_json(fn(inputs, params_cls.from_dict(params)))  # from_dict refuses a missing or unknown key


def verify(assessment: Any) -> dict[str, Any]:
    """Re-compute a stored assessment from its stored inputs and parameters with its own rules version."""
    out = {"id": assessment.id, "signal_id": assessment.signal_id, "rules_version": assessment.rules_version,
           "input_hash_matches": input_hash(assessment.inputs) == assessment.input_hash, "result_matches": None,
           "columns_match": None, "verified": None, "differences": [], "reason": None}
    try:
        recomputed = recompute(assessment.rules_version, assessment.inputs, assessment.params)
    except (TypeError, KeyError, ValueError, ArithmeticError) as exc:  # corrupted parameters or snapshot
        out["result_matches"], out["verified"] = False, False
        out["reason"] = f"the stored snapshot or parameters cannot be re-computed: {type(exc).__name__}"
        return out
    if recomputed is None:
        out["reason"] = f"rules version {assessment.rules_version} is not available in this build: cannot re-compute"
        return out
    stored = assessment.result
    out["differences"] = sorted(k for k in set(stored) | set(recomputed) if stored.get(k) != recomputed.get(k))
    out["result_matches"] = not out["differences"]
    stop, sizing = recomputed.get("stop") or {}, recomputed.get("sizing") or {}
    sized = sizing.get("status") in ("ok", "reduced")
    columns = {"decision": recomputed["decision"], "direction": recomputed["direction"],
               "block_reasons": recomputed["block_reasons"],
               "entry_reference": _dec(recomputed.get("entry_reference")), "stop_loss": _dec(stop.get("price")),
               "stop_distance": _dec(stop.get("distance")),
               "quantity": _dec(sizing.get("quantity_base")) if sized else None,
               "notional": _dec(sizing.get("notional")) if sized else None,
               "margin_estimate": _dec(sizing.get("margin_estimate")) if sized else None}
    mismatched = sorted(k for k, v in columns.items() if getattr(assessment, k) != v)
    out["columns_match"] = not mismatched
    out["differences"] += [f"column:{k}" for k in mismatched]
    out["verified"] = out["input_hash_matches"] and out["result_matches"] and out["columns_match"]
    return out


__all__ = ["REGISTRY", "InputError", "InvalidRequest", "assess", "compute", "recompute", "verify"]
