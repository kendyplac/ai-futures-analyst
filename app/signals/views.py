"""Read side of signals (Stage 11): latest signals, history, one signal with its inputs, its explanation, its
verification and the current rules. Shared by the API and the CLI (identical JSON). Reads the database only.

Everything is "as known at ``as_of``": a signal appears only once it was created (at or before ``as_of``).
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from app.signals.repository import SignalRepository
from app.signals.rules import REGISTRY, description
from app.signals.scoring import DECISIONS, MEANING
from app.signals.service import verify

MAX_HISTORY_SPAN = timedelta(days=366)
LIMITATIONS = [
    ("The score is an editorial, rule-based measure; it is not a probability of profit, an expected return or a win "
     "rate. No statistical model has been validated yet (Stage 13 backtesting)."),
    "Signals are analytical results for a human. Nothing is traded and no order is placed.",
    ("A signal is only as good as its inputs: missing, stale or failing components are excluded and listed, and the "
     "required ones lead to NO TRADE."),
    ("Candles are read by market time once closed; a candle backfilled later can change a re-generated signal for an "
     "old as_of (a stored signal never changes)."),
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


def _compact(s: Any) -> dict[str, Any]:
    r = s.result
    return {"id": s.id, "exchange": s.exchange, "symbol": s.symbol, "timeframe": s.timeframe, "as_of": s.as_of,
            "created_at": s.created_at, "rules_version": s.rules_version, "decision": s.decision, "score": s.score,
            "quality": s.quality, "coverage": r.get("coverage"), "agreement": r.get("agreement"),
            "summary": (r.get("explanation") or {}).get("summary"),
            "no_trade_reasons": [x["rule"] for x in r.get("no_trade_reasons") or []]}


def latest_view(repo: SignalRepository, settings: Any, *, as_of: datetime, symbols: Sequence[str] = (),
                timeframe: str | None = None) -> dict[str, Any]:
    rows = repo.latest(as_of=as_of, exchange="okx", symbols=symbols, timeframe=timeframe,
                       max_items=settings.signal_max_query_items)
    return {"as_of": as_of, "filters": {"symbols": list(symbols), "timeframe": timeframe}, "count": len(rows),
            "signals": [_compact(s) for s in rows], "meaning": MEANING, "limitations": LIMITATIONS}


def history_view(repo: SignalRepository, settings: Any, *, as_of: datetime, symbol: str, timeframe: str | None,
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
            "signals": [_compact(s) for s in rows], "meaning": MEANING, "limitations": LIMITATIONS}


def signal_view(repo: SignalRepository, signal_id: int, *, as_of: datetime) -> dict[str, Any] | None:
    s = repo.get(signal_id, as_of=as_of)
    if s is None:
        return None
    return {"as_of": as_of, "signal": {**_compact(s), "input_hash": s.input_hash, "params": s.params,
                                       "result": s.result, "inputs": s.inputs,
                                       "verifiable": s.rules_version in REGISTRY},
            "meaning": MEANING, "limitations": LIMITATIONS}


def explanation_view(repo: SignalRepository, signal_id: int, *, as_of: datetime) -> dict[str, Any] | None:
    s = repo.get(signal_id, as_of=as_of)
    if s is None:
        return None
    r = s.result
    return {"as_of": as_of, "id": s.id, "symbol": s.symbol, "timeframe": s.timeframe, "signal_as_of": s.as_of,
            "created_at": s.created_at, "rules_version": s.rules_version, "decision": s.decision, "score": s.score,
            "raw_score": r.get("raw_score"), "quality": s.quality, "coverage": r.get("coverage"),
            "agreement": r.get("agreement"), "explanation": r.get("explanation"),
            "components": {name: {k: c.get(k) for k in ("status", "score", "weight", "contribution", "reason",
                                                         "evidence")}
                           for name, c in (r.get("components") or {}).items()},
            "cautions": r.get("cautions"), "no_trade_reasons": r.get("no_trade_reasons"), "params": s.params,
            **{k: r[k] for k in ("timeframe_alignment", "execution_costs", "experimental") if k in r},
            "meaning": r.get("meaning") or MEANING}


def verify_view(repo: SignalRepository, signal_id: int, *, as_of: datetime) -> dict[str, Any] | None:
    s = repo.get(signal_id, as_of=as_of)
    return None if s is None else {"as_of": as_of, **verify(s)}


def rules_view(settings: Any, timeframe: str | None = None) -> dict[str, Any]:
    return description(timeframe, settings)
