"""Read side of research (Stage 13.5): coverage, the 4H open-interest derivation check, collection runs, the
experiment protocol and stored experiments, factor analysis of a stored backtest run. Shared by the API and the CLI
(identical JSON). Reads only; nothing here fetches, fills or trades."""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

DISCLAIMER = ("Research on stored history with assumed costs. Results describe the past sample; they are not "
              "probabilities and do not guarantee future results.")


class ParamError(ValueError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


def coverage_view(engine: Engine, *, symbols: list[str], now: datetime) -> dict[str, Any]:
    from app.research.coverage import report, summary_table

    rep = report(engine, symbols=symbols, now=now)
    return {**rep, "summary": summary_table(rep)}


def oi_check_view(engine: Engine, *, symbol: str, days: int, as_of: datetime) -> dict[str, Any]:
    from app.derivatives.open_interest import history_source
    from app.derivatives.repository import DerivativesRepository
    from app.research.oi_aggregation import consistency, derive_4h

    if not 1 <= days <= 366:
        raise ParamError("invalid_parameter", "days must be 1..366")
    repo = DerivativesRepository(engine)
    start = as_of - timedelta(days=days)
    q = {"exchange": "okx", "symbol": symbol, "as_of": as_of, "start": start - timedelta(hours=4)}
    hourly = repo.query("open_interest", **q, filters={"source": history_source("1H"), "period_seconds": 3600})
    native = repo.query("open_interest", **q, filters={"source": history_source("4H"), "period_seconds": 14400})
    derived = derive_4h(hourly, as_of=as_of, start=start, end=as_of)
    check = consistency(derived["bars"], native, as_of=as_of)
    return {"symbol": symbol, "as_of": as_of, "window": {"start": start, "end": as_of},
            "hourly_rows": len(hourly), "native_4h_rows": len(native), "derived_bars": len(derived["bars"]),
            "derived_missing": derived["missing"][:50], "derived_missing_count": len(derived["missing"]),
            "method": derived["method"], "source": derived["source"], "consistency": check,
            "used_by_signals": False,
            "basis": ("Open interest is a stock: a 4H value is the 1H observation ending exactly at the 4H boundary, "
                      "never a sum; a missing observation stays missing. The signal rules read the native OKX 4H "
                      "series; the derivation is a cross-check.")}


def collections_view(engine: Engine, *, limit: int = 50) -> dict[str, Any]:
    from app.research.collect import CollectionRepository, run_view

    if not 1 <= limit <= 200:
        raise ParamError("invalid_parameter", "limit must be 1..200")
    runs = CollectionRepository(engine).runs(limit)
    return {"count": len(runs), "collections": [
        {k: v for k, v in run_view(r).items() if k != "items"} for r in runs]}


def collection_view(engine: Engine, run_id: int) -> dict[str, Any] | None:
    from app.research.collect import CollectionRepository, run_view

    r = CollectionRepository(engine).get(run_id)
    return None if r is None else run_view(r)


def protocol_view() -> dict[str, Any]:
    from app.research.experiments import EXPERIMENTS, NOT_RUN, PROTOCOL, RULES_VERSION

    return {"rules_version": RULES_VERSION, "protocol": PROTOCOL,
            "experiments": [{"key": e.key, "hypothesis": e.hypothesis, "rationale": e.rationale,
                             "parameter": e.parameter, "cooldown_bars": e.cooldown_bars,
                             "applies_to": list(e.applies_to)} for e in EXPERIMENTS],
            "not_run": NOT_RUN, "candidates": _variants_protocol(), "disclaimer": DISCLAIMER}


def _variants_protocol() -> dict[str, Any]:
    from app.research.variants import protocol

    return protocol()


def _exp(row: Any, full: bool) -> dict[str, Any]:
    out = {"id": row.id, "run_id": row.run_id, "created_at": row.created_at, "rules_version": row.rules_version,
           "key": row.key, "status": row.status, "hypothesis": row.hypothesis, "frozen_at": row.frozen_at,
           "verdict_reasons": (row.results or {}).get("verdict_reasons")}
    if full:
        out.update({"config": row.config, "config_hash": row.config_hash, "results": row.results,
                    "result_hash": row.result_hash})
    return out


def experiments_view(engine: Engine, *, run_id: int | None = None, limit: int = 100) -> dict[str, Any]:
    from app.database.models import ResearchExperiment

    if not 1 <= limit <= 500:
        raise ParamError("invalid_parameter", "limit must be 1..500")
    q = select(ResearchExperiment).order_by(ResearchExperiment.id.desc()).limit(limit)
    if run_id is not None:
        q = q.where(ResearchExperiment.run_id == run_id)
    with Session(engine) as session:
        rows = list(session.scalars(q))
    return {"count": len(rows), "experiments": [_exp(r, False) for r in rows], "disclaimer": DISCLAIMER}


def experiment_view(engine: Engine, experiment_id: int) -> dict[str, Any] | None:
    from app.database.models import ResearchExperiment

    with Session(engine) as session:
        row = session.get(ResearchExperiment, experiment_id)
    return None if row is None else {"experiment": _exp(row, True), "disclaimer": DISCLAIMER}


def factors_view(engine: Engine, run_id: int, *, segment: str | None) -> dict[str, Any] | None:
    from app.backtesting.repository import BacktestRepository
    from app.research.experiments import factor_analysis

    if segment not in (None, "in_sample", "validation"):
        raise ParamError("invalid_parameter", "segment must be in_sample or validation (the out-of-sample segment is "
                                              "never used for research)")
    repo = BacktestRepository(engine)
    run = repo.get(run_id)
    if run is None:
        return None
    if run.status != "completed":
        raise ParamError("not_completed", f"run {run_id} is {run.status}")
    decisions = [d.record for d in repo.decisions(run_id)[0]]
    filled = [d for d in decisions if (d.get("shadow") or {}).get("status") == "filled"]
    if filled and "exit_time" not in filled[0]["shadow"]:
        raise ParamError("invalid_parameter", f"run {run_id} predates backtest-engine-2: re-run it for research")
    seg = segment or "in_sample"
    return {"run_id": run_id, "timeframes": run.timeframes, "symbols": run.symbols,
            **factor_analysis(decisions, segment=seg), "disclaimer": DISCLAIMER}
