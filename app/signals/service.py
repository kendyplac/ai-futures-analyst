"""Signal generation and verification (Stage 11). Generation is a separate, deliberate operation (the CLI); the API only
reads stored signals. Nothing is traded, no order is placed, no exchange trading API exists in this project.

``generate``: for each symbol, gather the point-in-time inputs at ONE ``as_of`` (``inputs.gather``), score them
(``scoring.score``, pure) and store the signal with its inputs, parameters, rules version and input hash. A NO TRADE is a
full result, stored like any other. ``dry_run`` computes and returns without storing.

``verify``: re-compute a stored signal from its stored inputs and parameters with the rules version it was made with
and compare - the proof that a signal is reproducible and was not altered by later rule changes.
"""

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.signals.inputs import TIMEFRAMES, gather
from app.signals.repository import SignalRepository
from app.signals.scoring import RULES, RULES_VERSION, Params, score

_USDT_SWAP = re.compile(r"[A-Z0-9]{1,30}-USDT-SWAP")


class InvalidRequest(ValueError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


def input_hash(inputs: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def parse_symbols(text: str | None, settings: Any) -> list[str]:
    symbols = list(dict.fromkeys(s.strip().upper() for s in (text or "").split(",") if s.strip()))
    if not symbols:
        raise InvalidRequest("invalid_symbol", "give at least one OKX USDT perpetual, e.g. BTC-USDT-SWAP")
    bad = [s for s in symbols if not _USDT_SWAP.fullmatch(s)]
    if bad:
        raise InvalidRequest("invalid_symbol", f"not OKX USDT perpetuals: {bad[:5]}")
    if len(symbols) > settings.signal_max_symbols_per_run:
        raise InvalidRequest("invalid_parameter", f"at most {settings.signal_max_symbols_per_run} symbols per run")
    return symbols


def check_timeframe(timeframe: str) -> str:
    if timeframe not in TIMEFRAMES:
        raise InvalidRequest("invalid_timeframe", f"timeframe must be one of {list(TIMEFRAMES)}")
    return timeframe


def compute(engine: Any, settings: Any, *, symbol: str, timeframe: str, as_of: datetime) -> dict[str, Any]:
    """Inputs, parameters, result and hash of one signal (nothing stored)."""
    params = Params.from_settings(settings)
    inputs = gather(engine, settings, exchange="okx", symbol=symbol, timeframe=timeframe, as_of=as_of)
    return {"inputs": inputs, "params": params.as_dict(), "result": score(inputs, params), "input_hash": input_hash(inputs)}


def generate(engine: Any, settings: Any, *, symbols: list[str], timeframe: str, as_of: datetime | None = None,
             clock: Callable[[], datetime] = lambda: datetime.now(UTC), dry_run: bool = False) -> dict[str, Any]:
    check_timeframe(timeframe)
    now = clock()
    as_of = now if as_of is None else as_of
    if as_of.tzinfo is None:
        raise InvalidRequest("invalid_as_of", "as_of needs a timezone")
    if as_of > now:
        raise InvalidRequest("invalid_as_of", "as_of cannot be in the future")
    as_of = as_of.astimezone(UTC)
    repo = SignalRepository(engine)
    items = []
    for symbol in symbols:
        c = compute(engine, settings, symbol=symbol, timeframe=timeframe, as_of=as_of)
        r = c["result"]
        signal_id = None
        if not dry_run:
            signal_id = repo.save({"exchange": "okx", "symbol": symbol, "timeframe": timeframe, "as_of": as_of,
                                   "created_at": clock(), "rules_version": r["rules_version"], "decision": r["decision"],
                                   "score": r["score"], "quality": r["quality"], "input_hash": c["input_hash"],
                                   "inputs": c["inputs"], "params": c["params"], "result": r})
        items.append({"id": signal_id, "symbol": symbol, "timeframe": timeframe, "decision": r["decision"],
                      "score": r["score"], "quality": r["quality"], "coverage": r["coverage"],
                      "agreement": r["agreement"], "summary": r["explanation"]["summary"],
                      "no_trade_reasons": [x["rule"] for x in r["no_trade_reasons"]], "input_hash": c["input_hash"],
                      **({"result": r, "inputs": c["inputs"]} if dry_run else {})})
    return {"as_of": as_of, "generated_at": now, "timeframe": timeframe, "dry_run": dry_run,
            "rules_version": RULES_VERSION, "params": Params.from_settings(settings).as_dict(), "signals": items}


def verify(signal: Any) -> dict[str, Any]:
    """Re-compute a stored signal from its stored inputs and parameters with its own rules version."""
    out = {"id": signal.id, "rules_version": signal.rules_version, "input_hash_matches": None, "result_matches": None,
           "verified": None, "differences": [], "reason": None}
    out["input_hash_matches"] = input_hash(signal.inputs) == signal.input_hash
    rules = RULES.get(signal.rules_version)
    if rules is None:
        out["reason"] = f"rules version {signal.rules_version} is not available in this build: cannot re-compute"
        return out
    recomputed = rules(signal.inputs, Params.from_dict(signal.params))
    stored = signal.result
    out["differences"] = sorted(k for k in set(stored) | set(recomputed) if stored.get(k) != recomputed.get(k))
    out["result_matches"] = not out["differences"]
    out["verified"] = out["input_hash_matches"] and out["result_matches"]
    return out
