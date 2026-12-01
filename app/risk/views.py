"""Read side of risk assessments (Stage 12.5): latest assessments, history, the assessments of one signal, one
assessment with its inputs, its explanation, its verification and the current rules. Shared by the API and the CLI
(identical JSON). Reads the database only.

Everything is "as known at ``as_of``": an assessment appears only once it was created (at or before ``as_of``).
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from app.risk.engine import (
    DECISIONS,
    MEANING,
    NOT_A_GUARANTEE,
    TIMEFRAMES,
    UNVALIDATED,
    RiskParams,
    rules_description,
)
from app.risk.repository import RiskRepository
from app.risk.service import REGISTRY, verify

MAX_HISTORY_SPAN = timedelta(days=366)
LIMITATIONS = [
    NOT_A_GUARANTEE,
    UNVALIDATED,
    ("Fees are a configured assumption; spread, slippage and liquidity are not measured (no order-book data). "
     "Position sizes assume linear USDT perpetuals and exist only when account inputs were supplied explicitly."),
    "Risk assessments are analytical results for a human. Nothing is traded and no order is placed.",
]


class ParamError(ValueError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


def parse_decisions(text: str | None) -> tuple[str, ...]:
    if text is None or not text.strip():
        return ()
    values = tuple(dict.fromkeys(v.strip().upper().replace(" ", "_") for v in text.split(",") if v.strip()))
    bad = [v for v in values if v not in DECISIONS]
    if bad:
        raise ParamError("invalid_parameter", f"unknown decision {bad[:5]}; allowed: {list(DECISIONS)}")
    return values


def _compact(a: Any) -> dict[str, Any]:
    r = a.result
    sizing = a.sizing or {}
    return {"id": a.id, "signal_id": a.signal_id, "exchange": a.exchange, "symbol": a.symbol,
            "timeframe": a.timeframe, "as_of": a.as_of, "signal_as_of": a.signal_as_of, "created_at": a.created_at,
            "rules_version": a.rules_version, "signal_decision": a.signal_decision, "direction": a.direction,
            "decision": a.decision, "entry_reference": a.entry_reference, "stop_loss": a.stop_loss,
            "stop_distance": a.stop_distance, "take_profits": a.take_profits, "suitability": r.get("suitability"),
            "sizing_status": sizing.get("status"), "quantity": a.quantity, "notional": a.notional,
            "leverage": a.leverage, "margin_estimate": a.margin_estimate, "block_reasons": a.block_reasons,
            "summary": (r.get("explanation") or {}).get("summary")}


def latest_view(repo: RiskRepository, settings: Any, *, as_of: datetime, symbols: Sequence[str] = (),
                timeframe: str | None = None) -> dict[str, Any]:
    rows = repo.latest(as_of=as_of, exchange="okx", symbols=symbols, timeframe=timeframe,
                       max_items=settings.risk_max_query_items)
    return {"as_of": as_of, "filters": {"symbols": list(symbols), "timeframe": timeframe}, "count": len(rows),
            "assessments": [_compact(a) for a in rows], "meaning": MEANING, "limitations": LIMITATIONS}


def history_view(repo: RiskRepository, settings: Any, *, as_of: datetime, symbol: str, timeframe: str | None,
                 start: datetime | None, end: datetime | None, decisions: tuple[str, ...] = (), limit: int = 100,
                 offset: int = 0) -> dict[str, Any]:
    for name, value in (("start", start), ("end", end)):
        if value is not None and value.tzinfo is None:
            raise ParamError("invalid_parameter", f"{name} needs a timezone, e.g. 2026-11-28T12:00:00Z")
    end = end or as_of
    start = start or end - timedelta(days=7)
    if start > end:
        raise ParamError("invalid_parameter", "start must not be after end")
    if end - start > MAX_HISTORY_SPAN:
        raise ParamError("invalid_parameter", "the window may span at most 366 days")
    if not 1 <= limit <= 500 or not 0 <= offset <= 10_000:
        raise ParamError("invalid_parameter", "limit must be 1..500 and offset 0..10000")
    rows, total = repo.history(as_of=as_of, exchange="okx", symbol=symbol, timeframe=timeframe, start=start, end=end,
                               decisions=decisions, limit=limit, offset=offset)
    return {"as_of": as_of, "symbol": symbol, "window": {"start": start, "end": end},
            "filters": {"timeframe": timeframe, "decisions": list(decisions)}, "offset": offset, "limit": limit,
            "count": len(rows), "total_matching": total,
            "next_offset": offset + limit if offset + limit < total else None,
            "assessments": [_compact(a) for a in rows], "meaning": MEANING, "limitations": LIMITATIONS}


def signal_assessments_view(repo: RiskRepository, signal_id: int, *, as_of: datetime) -> dict[str, Any]:
    rows = repo.for_signal(signal_id, as_of=as_of)
    return {"as_of": as_of, "signal_id": signal_id, "count": len(rows), "assessments": [_compact(a) for a in rows],
            "meaning": MEANING, "limitations": LIMITATIONS}


def assessment_view(repo: RiskRepository, assessment_id: int, *, as_of: datetime) -> dict[str, Any] | None:
    a = repo.get(assessment_id, as_of=as_of)
    if a is None:
        return None
    return {"as_of": as_of, "assessment": {**_compact(a), "input_hash": a.input_hash, "sizing_inputs": a.sizing_inputs,
                                           "sizing": a.sizing, "params": a.params, "result": a.result,
                                           "inputs": a.inputs, "verifiable": a.rules_version in REGISTRY},
            "meaning": MEANING, "limitations": LIMITATIONS}


def explanation_view(repo: RiskRepository, assessment_id: int, *, as_of: datetime) -> dict[str, Any] | None:
    a = repo.get(assessment_id, as_of=as_of)
    if a is None:
        return None
    r = a.result
    return {"as_of": as_of, "id": a.id, "signal_id": a.signal_id, "symbol": a.symbol, "timeframe": a.timeframe,
            "assessment_as_of": a.as_of, "signal_as_of": a.signal_as_of, "created_at": a.created_at,
            "rules_version": a.rules_version, "signal_decision": a.signal_decision, "direction": a.direction,
            "decision": a.decision, "explanation": r.get("explanation"), "entry_reference": r.get("entry_reference"),
            "stop": r.get("stop"), "take_profits": r.get("take_profits"), "sizing": r.get("sizing"),
            "vetoes": r.get("vetoes"), "cautions": r.get("cautions"), "suitability": r.get("suitability"),
            "funding": r.get("funding"), "execution_costs": r.get("execution_costs"), "params": a.params,
            "not_a_guarantee": r.get("not_a_guarantee"), "unvalidated": r.get("unvalidated"),
            "meaning": r.get("meaning") or MEANING}


def verify_view(repo: RiskRepository, assessment_id: int, *, as_of: datetime) -> dict[str, Any] | None:
    a = repo.get(assessment_id, as_of=as_of)
    return None if a is None else {"as_of": as_of, **verify(a)}


def rules_view(settings: Any, timeframe: str | None = None) -> dict[str, Any]:
    """The rules a new assessment would use; with a timeframe, its parameters picked out."""
    params = RiskParams.from_settings(settings)
    out = rules_description(params)
    out["verifiable_rules_versions"] = sorted(REGISTRY)
    if timeframe in TIMEFRAMES:
        per_tf = {k: v[timeframe] for k, v in params.as_dict().items() if isinstance(v, dict)}
        out["timeframe"] = {"name": timeframe, "params": per_tf}
    out["account_preferences"] = {
        "risk_percent": settings.risk_account_risk_percent, "leverage": settings.risk_account_leverage,
        "basis": "user-supplied preferences from the configuration (unset = give them per assessment); the account "
                 "equity is never configured"}
    return out
