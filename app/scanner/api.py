"""Scanner API.

SECURITY: like the rest of this API there is no authentication yet. ``POST /scanner/run``,
``POST /scanner/cancel`` and ``GET /scanner/universe?refresh=true`` trigger read-only exchange
requests (bounded by cooldowns, the configured limits, the fill budget and rate limits). Run the
API ONLY on localhost (docker-compose publishes it on 127.0.0.1) or behind a protected reverse
proxy that authenticates callers. Never expose it directly to the internet.
"""

from functools import lru_cache
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app.config import get_settings
from app.config.settings import SCANNER_MAX_SYMBOL_LIST, SUPPORTED_TIMEFRAMES
from app.database import get_engine
from app.market_data.errors import ExchangeError
from app.scanner.conditions import ALL_CONDITIONS
from app.scanner.service import (
    ScanBusyError,
    ScanCooldownError,
    ScannerService,
    create_scanner_service,
    manual_scan_params,
)
from app.scanner.universe import RefreshCooldownError

router = APIRouter(prefix="/scanner", tags=["scanner"])


@lru_cache
def _service() -> ScannerService | None:
    engine = get_engine()
    return None if engine is None else create_scanner_service(get_settings(), engine)


def get_scanner() -> ScannerService | None:
    return _service()


def _error(status: int, category: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, headers=headers,
                        content={"error": {"category": category, "message": message}})


def _no_db() -> JSONResponse:
    return _error(503, "database_not_configured", "No database is configured.")


_Short = Annotated[str, StringConstraints(max_length=40)]


class RunRequest(BaseModel):
    """Optional overrides of the AFA_SCANNER_* defaults for one scan.

    Validated like the settings, then checked against them: a request may lower the configured
    cost limits (max_symbols, max_fill_series, number of timeframes, fill_missing) but never raise them.
    """

    model_config = ConfigDict(extra="forbid")  # NaN / inf are rejected by the Settings checks (422)
    timeframes: list[_Short] | None = Field(None, max_length=len(SUPPORTED_TIMEFRAMES))
    primary_timeframe: _Short | None = None
    max_symbols: int | None = None
    min_candles: int | None = None
    max_staleness_bars: float | None = None
    min_quote_volume_24h: float | None = None
    min_atr_percent: float | None = None
    max_atr_percent: float | None = None
    allowed_conditions: list[_Short] | None = Field(None, max_length=len(ALL_CONDITIONS))
    include_symbols: list[_Short] | None = Field(None, max_length=SCANNER_MAX_SYMBOL_LIST)
    exclude_symbols: list[_Short] | None = Field(None, max_length=SCANNER_MAX_SYMBOL_LIST)
    fill_missing: bool | None = None
    max_fill_series: int | None = None
    refresh_universe: bool = False


def _cooldown(category: str, message: str, retry_after: float) -> JSONResponse:
    return _error(429, category, message, headers={"Retry-After": str(int(retry_after) + 1)})


@router.get("/universe")
def universe(refresh: bool = False, scanner: ScannerService | None = Depends(get_scanner)) -> Any:
    """Eligible instruments from the exchange's live instrument list (cached), with exclusion reasons."""
    if scanner is None:
        return _no_db()
    try:
        snap = scanner.universe.get(refresh=refresh, throttle=True)  # every API-triggered fetch is throttled
    except RefreshCooldownError as exc:
        return _cooldown("universe_refresh_cooldown", str(exc), exc.retry_after)
    except ExchangeError as exc:
        return _error(503, exc.category.value, exc.public_message)
    return JSONResponse(content=jsonable_encoder({
        **snap.summary(), "instruments": [i.as_dict() for i in snap.eligible], "excluded_instruments": snap.excluded}))


@router.get("/status")
def status(scanner: ScannerService | None = Depends(get_scanner)) -> Any:
    if scanner is None:
        return _no_db()
    latest = scanner.runs.latest(scanner.exchange)
    last = None if latest is None else {
        "run_id": latest.id, "status": latest.status, "started_at": latest.started_at,
        "finished_at": latest.finished_at, "progress": latest.progress, "error": latest.error}
    return JSONResponse(content=jsonable_encoder({**scanner.status(), "latest_run": last}))


@router.get("/results")
def results(
    status: Literal["CANDIDATE", "PRELIMINARY", "EXCLUDED", "ERROR", "NOT_SELECTED", "ALL"] = "CANDIDATE",
    condition: Annotated[str | None, Query(description="only results with this condition")] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
    scanner: ScannerService | None = Depends(get_scanner),
) -> Any:
    """Results of the latest finished scan. CANDIDATE = main ranking (converged indicators only);
    PRELIMINARY = separate ranking of instruments with partial history / unconverged indicators."""
    if scanner is None:
        return _no_db()
    if condition is not None and condition not in ALL_CONDITIONS:
        return _error(422, "invalid_condition", f"condition must be one of {sorted(ALL_CONDITIONS)}")
    run = scanner.runs.latest(scanner.exchange, completed_only=True)
    if run is None:
        return _error(404, "no_scan_results", "No finished scan yet. Start one with POST /scanner/run.")
    items = [r for r in (run.results or []) if status == "ALL" or r["status"] == status]
    if condition:
        items = [r for r in items if condition in {c["condition"] for c in r.get("conditions", [])}]
    return JSONResponse(content=jsonable_encoder({
        "run_id": run.id, "status": run.status, "started_at": run.started_at, "finished_at": run.finished_at,
        "summary": run.summary, "count": len(items[:limit]), "total_matching": len(items), "results": items[:limit]}))


@router.get("/results/{exchange}/{symbol}")
def result_for(
    exchange: Annotated[Literal["okx", "binance_usdm"], Path()],
    symbol: Annotated[str, Path(pattern=r"^[A-Za-z0-9-]{2,40}$")],
    scanner: ScannerService | None = Depends(get_scanner),
) -> Any:
    if scanner is None:
        return _no_db()
    if exchange != scanner.exchange:
        return _error(404, "exchange_not_scanned", f"the scanner runs on {scanner.exchange}")
    run = scanner.runs.latest(scanner.exchange, completed_only=True)
    found = next((r for r in (run.results or []) if r["instrument"] == symbol.upper()), None) if run else None
    if found is None:
        return _error(404, "not_in_latest_scan", "instrument not part of the latest finished scan")
    return JSONResponse(content=jsonable_encoder({"run_id": run.id, "result": found}))


@router.post("/run", status_code=202)
async def run(body: RunRequest | None = None, scanner: ScannerService | None = Depends(get_scanner)) -> Any:
    """Start one background scan. 409 while a scan runs (any process), 429 during the cooldown."""
    if scanner is None:
        return _no_db()
    body = body or RunRequest()
    overrides = body.model_dump(exclude={"refresh_universe"}, exclude_none=True)
    try:
        params = manual_scan_params(get_settings(), **overrides)
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        return _error(422, "invalid_scan_parameters", str(first.get("msg", exc))[:300])
    except ValueError as exc:
        return _error(422, "invalid_scan_parameters", str(exc).splitlines()[0][:300])
    if body.refresh_universe:
        wait = scanner.universe.refresh_retry_after()
        if wait > 0:
            return _cooldown("universe_refresh_cooldown",
                             f"instrument list was requested recently; retry after {wait:.0f}s", wait)
    try:
        run_id = await scanner.start(params, refresh_universe=body.refresh_universe)
    except ScanBusyError as exc:
        return _error(409, "scan_running", str(exc))
    except ScanCooldownError as exc:
        return _cooldown("scan_cooldown", f"manual scans are limited; {exc}", exc.retry_after)
    return JSONResponse(status_code=202, content={"run_id": run_id, "status": "running",
                                                  "status_url": "/scanner/status", "results_url": "/scanner/results"})


@router.post("/cancel", status_code=202)
def cancel(scanner: ScannerService | None = Depends(get_scanner)) -> Any:
    if scanner is None:
        return _no_db()
    if not scanner.request_cancel():
        return _error(409, "no_scan_running", "no scan is running in this process")
    return JSONResponse(status_code=202, content={"status": "cancelling", "run_id": scanner.state.run_id})
