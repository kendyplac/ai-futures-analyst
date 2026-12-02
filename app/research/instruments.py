"""Target instrument universe and instrument readiness (Stage 14.1). Nothing here trades or places orders.

The project's TARGET universe is fixed in advance (``TARGET_UNIVERSE``: 15 OKX USDT-margined perpetual swaps, in the
order given by the owner) and is enabled in stages (``STAGES``: the first 5, the first 10, all 15) - a stage is
chosen by its position in that list, never by results.

Two layers, both public market data only:

* ``check`` (LIVE, writes ``instrument_checks``): the published contract specification (``/public/instruments``)
  and a few order-book snapshots (``/market/books``) per instrument. From the books: the spread, the price step in
  bps, the depth near the mid and the cost of a simulated market order of 1k / 5k / 10k / 25k USDT walked through the
  book (half spread + impact). The measured cost is compared with the CONFIGURED cost assumptions (base / stress
  scenarios of the simulator). Fees are not measured: OKX fee rates need an account (a private endpoint this project
  never calls), so the configured fee assumption is reported as such.
* ``readiness`` (READ-ONLY, stored data): per coin and against rules fixed BEFORE any result (``ADMISSION_RULES``),
  whether the stored data can support the frozen strategy - candles of every timeframe the decisions read, open
  interest where a decision requires it, funding, long/short, liquidation coverage, news entity support - plus the
  latest instrument check. Backtest and paper results are REPORTED next to it but are never an admission criterion
  (no coin is selected for its past results).

Missing data is reported as missing - never as zero, never filled, never replaced by synthetic values.
"""

import statistics
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

TARGET_COINS = ("BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "ZEC", "HYPE", "NEAR", "PEPE", "ADA", "LINK", "LTC",
                "AVAX", "SUI")
TARGET_UNIVERSE = tuple(f"{c}-USDT-SWAP" for c in TARGET_COINS)
STAGES = {5: TARGET_UNIVERSE[:5], 10: TARGET_UNIVERSE[:10], 15: TARGET_UNIVERSE}
CHECK_VERSION = "instrument-check-1"
READINESS_VERSION = "readiness-1"
NOTIONALS = (1000, 5000, 10000, 25000)  # USDT per simulated market order
REFERENCE_NOTIONAL = 10000  # about the largest single position of the paper portfolio (0.5 % risk, 10k capital)
CHECK_MAX_AGE = timedelta(days=7)
CONVERGED_CANDLES = 661  # candles for EMA 200 to converge (app.technical_analysis.indicators.converged_candles)
TF_SECONDS = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
# the candle timeframes each signal timeframe reads (signal + context / higher timeframes; app.signals.inputs)
SIGNAL_TF_NEEDS = {"5m": ("5m", "15m", "1h", "4h"), "15m": ("15m", "1h", "4h"), "1H": ("1h", "4h"),
                   "4H": ("4h", "1d")}
OI_PERIODS = {"5m": 300, "15m": 900, "1H": 3600, "4H": 14400}
OI_REQUIRED = ("1H", "4H")  # price vs open interest is a REQUIRED component of 1H / 4H signals (signal-rules-1)
ADMISSION_RULES = [
    ("instrument: listed and live on OKX, linear, settled in USDT, contract value / lot / minimum size / price step "
     "published; a check no older than 7 days exists (else NOT ADMISSIBLE)"),
    ("costs: the median simulated market order of 10k USDT (half spread + book impact) must not exceed the STRESS "
     "assumption (else NOT ADMISSIBLE); above the BASE assumption is a warning (base-cost results are optimistic)"),
    ("candles 5m / 15m / 1h / 4h: at least 661 final candles (EMA 200 converged) and no missing candle in the latest "
     "661 (else NOT ADMISSIBLE); 1d: fewer than 661 is a warning (the 4H higher-timeframe trend is not converged)"),
    ("open interest 1H and 4H: stored final bars in the last 2 days / 6 days (else NOT ADMISSIBLE: 1H / 4H decisions "
     "require price vs open interest); 5m / 15m open interest: a warning if missing (recorded only)"),
    "funding (settled) in the last 3 days and long/short (1H accounts) in the last 2 days: a warning if missing",
    "liquidations: informational (the public stream only; no history exists)",
    "news: a warning when the news analysis has no entity for the coin (its news is never associated)",
    "backtest and paper results are reported, NEVER used for admission",
]


# stored backtest segment keys -> the names shown here ("out_of_sample" is a held-out part of already examined history)
SEGMENT_NAMES = {"in_sample": "training", "validation": "validation", "out_of_sample": "later_period_seen"}


class InstrumentError(ValueError):
    pass


def symbols_for(stage: int | None, symbols: list[str] | None) -> list[str]:
    if stage is not None and symbols:
        raise InstrumentError("give a stage or symbols, not both")
    if stage is not None:
        if stage not in STAGES:
            raise InstrumentError(f"stage must be one of {sorted(STAGES)}")
        return list(STAGES[stage])
    return list(symbols or TARGET_UNIVERSE)


# ------------------------------------------------------------------ pure order-book arithmetic


def walk_book(levels: tuple[tuple[Decimal, Decimal], ...], contract_value: Decimal,
              notional: Decimal) -> Decimal | None:
    """Average fill price of a market order of ``notional`` USDT through ``levels`` (best first); None when the
    published depth is not enough (never extrapolated)."""
    remaining, base, spent = notional, Decimal(0), Decimal(0)
    for price, contracts in levels:
        take = min(remaining, price * contracts * contract_value)
        base += take / price
        spent += take
        remaining -= take
        if remaining <= 0:
            return spent / base
    return None


def book_metrics(book: Any, contract_value: Decimal, notionals: tuple[int, ...] = NOTIONALS) -> dict[str, Any]:
    """Spread, depth near the mid and the cost of market orders (bps of the mid) from one snapshot."""
    if not book.bids or not book.asks:
        return {"status": "empty_book"}
    bid, ask = book.bids[0][0], book.asks[0][0]
    mid = (bid + ask) / 2
    bps = Decimal(10000)

    def depth(levels: tuple[tuple[Decimal, Decimal], ...], limit: Decimal) -> float:
        return float(sum(p * c * contract_value for p, c in levels if abs(p - mid) <= limit))

    fills: dict[str, Any] = {}
    for n in notionals:
        buy, sell = walk_book(book.asks, contract_value, Decimal(n)), walk_book(book.bids, contract_value, Decimal(n))
        fills[str(n)] = {
            "buy_cost_bps": None if buy is None else float((buy - mid) / mid * bps),
            "sell_cost_bps": None if sell is None else float((mid - sell) / mid * bps),
            "buy_impact_bps": None if buy is None else float((buy - ask) / mid * bps),
            "sell_impact_bps": None if sell is None else float((bid - sell) / mid * bps),
        }
    return {"status": "ok", "ts": book.ts, "mid": mid, "best_bid": bid, "best_ask": ask,
            "spread_bps": float((ask - bid) / mid * bps), "levels": [len(book.bids), len(book.asks)],
            "depth_usdt_within_10bps": {"bids": depth(book.bids, mid * 10 / bps),
                                        "asks": depth(book.asks, mid * 10 / bps)},
            "fills": fills}


def cost_assumptions(scenarios: dict[str, Any]) -> dict[str, Any]:
    """Cost of ONE simulated market fill (half spread + slippage) and of a stop fill, in bps, per scenario."""
    out = {}
    for name, sc in scenarios.items():
        d = sc.as_dict() if hasattr(sc, "as_dict") else dict(sc)
        out[name] = {"market_fill_bps": d["spread_bps"] / 2 + d["slippage_bps"],
                     "stop_fill_bps": d["spread_bps"] / 2 + d["stop_slippage_bps"],
                     "taker_fee_bps": d["taker_fee_bps"], "maker_fee_bps": d["maker_fee_bps"]}
    return out


def assess(spec: dict[str, Any] | None, snapshots: list[dict[str, Any]],
           assumptions: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Status (ok / warning / failed / not_listed) and result of one instrument from its specification and book
    snapshots. Pure."""
    if spec is None:
        return "not_listed", {"reasons": ["not listed on OKX as a USDT perpetual swap"]}
    reasons, warnings = [], []
    if spec.get("state") != "live":
        reasons.append(f"state {spec.get('state')!r}, not live")
    if spec.get("ctType") != "linear" or spec.get("settleCcy") != "USDT":
        reasons.append(f"not a linear USDT-settled swap ({spec.get('ctType')}, {spec.get('settleCcy')})")
    missing = [k for k in ("ctVal", "lotSz", "minSz", "tickSz") if not spec.get(k)]
    if missing:
        reasons.append(f"specification incomplete: {missing}")
    ok = [s for s in snapshots if s.get("status") == "ok"]
    ref = str(REFERENCE_NOTIONAL)
    costs = [max(c for c in (s["fills"][ref]["buy_cost_bps"], s["fills"][ref]["sell_cost_bps"]))
             for s in ok if s["fills"][ref]["buy_cost_bps"] is not None and s["fills"][ref]["sell_cost_bps"] is not None]
    spreads = [s["spread_bps"] for s in ok]
    result: dict[str, Any] = {"specification": spec, "snapshots": snapshots, "assumptions": assumptions}
    if not ok:
        reasons.append("no usable order-book snapshot")
    elif len(costs) < len(ok):
        reasons.append(f"published depth (400 levels) does not fill a {REFERENCE_NOTIONAL} USDT order in every snapshot")
    if ok:
        mid = statistics.median(float(s["mid"]) for s in ok)
        tick = float(Decimal(spec["tickSz"])) if spec.get("tickSz") else None
        ct = float(Decimal(spec["ctVal"])) if spec.get("ctVal") else None
        result["measured"] = {
            "samples": len(ok), "mid": mid, "spread_bps_median": statistics.median(spreads),
            "spread_bps_max": max(spreads),
            "price_step_bps": None if tick is None else tick / mid * 10000,
            "min_order_usdt": None if ct is None or not spec.get("minSz") else float(Decimal(spec["minSz"])) * ct * mid,
            "cost_bps_at_reference_median": statistics.median(costs) if costs else None,
            "cost_bps_at_reference_max": max(costs) if costs else None,
            "reference_notional_usdt": REFERENCE_NOTIONAL,
        }
        cost = result["measured"]["cost_bps_at_reference_median"]
        if cost is not None:
            if cost > assumptions["stress"]["market_fill_bps"]:
                reasons.append(f"measured cost {cost:.2f} bps per fill > the stress assumption "
                               f"{assumptions['stress']['market_fill_bps']:g} bps")
            elif cost > assumptions["base"]["market_fill_bps"]:
                warnings.append(f"measured cost {cost:.2f} bps per fill > the base assumption "
                                f"{assumptions['base']['market_fill_bps']:g} bps: base-cost results are optimistic "
                                "for this instrument")
    result["fees"] = {"measured": False, "assumed_taker_bps": assumptions["base"]["taker_fee_bps"],
                      "assumed_maker_bps": assumptions["base"]["maker_fee_bps"],
                      "note": "OKX fee rates need an account (private endpoint, never called): fees are the configured "
                              "assumption"}
    result["reasons"], result["warnings"] = reasons, warnings
    return ("failed" if reasons else "warning" if warnings else "ok"), result


# ------------------------------------------------------------------ live check (public endpoints)


def run_check(adapter: Any, symbols: list[str], *, samples: int = 3, interval_seconds: float = 10.0,
              depth: int = 400, sleep: Callable[[float], None], clock: Callable[[], datetime],
              scenarios: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Specifications (one request) and ``samples`` book snapshots per instrument. A failing instrument is recorded
    and the others continue."""
    from app.backtesting.config import DEFAULT_SCENARIOS
    from app.market_data.errors import ExchangeError

    if not 1 <= samples <= 20:
        raise InstrumentError("samples must be 1..20")
    assumptions = cost_assumptions(scenarios or DEFAULT_SCENARIOS)
    specs = adapter.fetch_instrument_specs(symbols)
    snaps: dict[str, list[dict[str, Any]]] = {s: [] for s in symbols}
    for i in range(samples):
        if i:
            sleep(interval_seconds)
        for s in symbols:
            if s not in specs or not specs[s].get("ctVal"):
                continue
            try:
                snaps[s].append(book_metrics(adapter.fetch_order_book(s, depth), Decimal(specs[s]["ctVal"])))
            except ExchangeError as exc:
                snaps[s].append({"status": "error", "error": f"{exc.category.value}: {exc}"[:200]})
    now = clock()
    rows = []
    for s in symbols:
        status, result = assess(specs.get(s), snaps[s], assumptions)
        rows.append({"symbol": s, "checked_at": now, "status": status, "check_version": CHECK_VERSION,
                     "result": result})
    return rows


def store_checks(engine: Engine, rows: list[dict[str, Any]], *, exchange: str = "okx") -> None:
    from app.backtesting.service import clean
    from app.database.models import InstrumentCheck

    with Session(engine) as session, session.begin():
        for r in rows:
            session.add(InstrumentCheck(checked_at=r["checked_at"], exchange=exchange, symbol=r["symbol"],
                                        check_version=r["check_version"], status=r["status"],
                                        result=clean(r["result"])))


def latest_checks(engine: Engine, symbols: list[str], *, exchange: str = "okx") -> dict[str, Any]:
    from app.database.models import InstrumentCheck

    out: dict[str, Any] = {}
    with Session(engine) as session:
        for s in symbols:
            row = session.scalar(select(InstrumentCheck).where(InstrumentCheck.exchange == exchange,
                                                                InstrumentCheck.symbol == s)
                                 .order_by(InstrumentCheck.checked_at.desc(), InstrumentCheck.id.desc()).limit(1))
            out[s] = None if row is None else {"id": row.id, "checked_at": row.checked_at, "status": row.status,
                                               "check_version": row.check_version, "result": row.result}
    return out


def checks_view(engine: Engine, *, symbols: list[str]) -> dict[str, Any]:
    latest = latest_checks(engine, symbols)
    return {"check_version": CHECK_VERSION, "symbols": symbols,
            "instruments": [{"symbol": s, **({k: v for k, v in c.items() if k != "result"} if c else
                                             {"status": "never_checked"}),
                             "measured": (c or {}).get("result", {}).get("measured"),
                             "reasons": (c or {}).get("result", {}).get("reasons"),
                             "warnings": (c or {}).get("result", {}).get("warnings"),
                             "fees": (c or {}).get("result", {}).get("fees")} for s, c in latest.items()],
            "note": "public market data only; costs measured from order-book snapshots, fees are assumptions"}


# ------------------------------------------------------------------ readiness (stored data, read-only)


def _candles(engine: Engine, symbol: str, tf: str, now: datetime, exchange: str) -> dict[str, Any]:
    from app.database.models import MarketCandle
    from app.market_data.gaps import find_missing_ranges
    from app.market_data.timeframes import Timeframe

    t = Timeframe(tf)
    with Session(engine) as session:
        n, newest = session.execute(select(func.count(), func.max(MarketCandle.open_time)).where(
            MarketCandle.exchange == exchange, MarketCandle.symbol == symbol, MarketCandle.timeframe == tf,
            MarketCandle.is_final.is_(True))).one()
    out: dict[str, Any] = {"final_candles": n, "newest_open_time": newest}
    if not newest:
        out["missing_in_latest_window"] = None
        return out
    newest = newest if newest.tzinfo else newest.replace(tzinfo=UTC)
    start = newest - t.delta * (CONVERGED_CANDLES - 1)
    from app.market_data.repository import CandleRepository

    times = CandleRepository(engine).list_open_times(exchange, symbol, t, start, newest)
    # a series younger than the window (a recent listing) is SHORT, not gapped: gaps count from its first candle
    gaps = find_missing_ranges(times, t, max(start, times[0]) if times else start, newest)
    out["missing_in_latest_window"] = sum(g.missing_count for g in gaps)
    out["newest_close_age_hours"] = round((now - newest - t.delta).total_seconds() / 3600, 2)
    return out


def _series(engine: Engine, model: Any, symbol_scope: list[str], since: datetime, exchange: str,
            *filters: Any, time_col: Any = None) -> dict[str, Any]:
    col = time_col if time_col is not None else model.event_time
    with Session(engine) as session:
        n, newest, total = session.execute(select(
            func.count().filter(col >= since), func.max(col), func.count()).where(
            model.exchange == exchange, model.symbol.in_(symbol_scope), *filters)).one()
    return {"rows_recent": n, "rows_total": total, "newest": newest}


def readiness(engine: Engine, symbols: list[str], *, now: datetime, exchange: str = "okx") -> list[dict[str, Any]]:
    """Per coin, the admission verdict under ``ADMISSION_RULES`` (read-only; stored data and stored checks)."""
    from app.database.models import (
        DerivativeCoverageInterval,
        DerivativeFundingRate,
        DerivativeLiquidation,
        DerivativeLongShortRatio,
        DerivativeOpenInterest,
    )
    from app.derivatives.open_interest import history_source
    from app.news.entities import AMBIGUOUS_TICKERS, CURRENCIES

    checks = latest_checks(engine, symbols, exchange=exchange)
    out = []
    for s in symbols:
        coin = s.split("-")[0]
        fails, warns = [], []
        chk = checks[s]
        if chk is None:
            fails.append("no instrument check stored (run `python -m app.research instruments`)")
        else:
            age = now - (chk["checked_at"] if chk["checked_at"].tzinfo else chk["checked_at"].replace(tzinfo=UTC))
            if age > CHECK_MAX_AGE:
                fails.append(f"the latest instrument check is {age.days} days old (max {CHECK_MAX_AGE.days})")
            fails += [f"instrument: {r}" for r in chk["result"].get("reasons") or []]
            warns += [f"instrument: {w}" for w in chk["result"].get("warnings") or []]
        candles = {tf: _candles(engine, s, tf, now, exchange) for tf in TF_SECONDS}
        for tf, c in candles.items():
            short = c["final_candles"] < CONVERGED_CANDLES
            gap = c["missing_in_latest_window"]
            if tf == "1d":
                if short:
                    warns.append(f"1d: {c['final_candles']} candles < {CONVERGED_CANDLES}: the 4H higher-timeframe "
                                 "trend is not converged")
            elif short:
                fails.append(f"{tf}: {c['final_candles']} final candles < {CONVERGED_CANDLES}")
            if gap:
                (warns if tf == "1d" else fails).append(f"{tf}: {gap} missing candles in the latest {CONVERGED_CANDLES}")
            if c.get("newest_close_age_hours") is not None and c["newest_close_age_hours"] > 24:
                warns.append(f"{tf}: newest candle closed {c['newest_close_age_hours']} h ago (collection not "
                             "running; the tick collects before deciding)")
        oi = {}
        for period, sec in OI_PERIODS.items():
            since = now - timedelta(days=2 if sec <= 3600 else 6)
            oi[period] = _series(engine, DerivativeOpenInterest, [s], since, exchange,
                                 DerivativeOpenInterest.period_seconds == sec,
                                 DerivativeOpenInterest.source == history_source(period),
                                 DerivativeOpenInterest.is_final.is_(True), time_col=DerivativeOpenInterest.period_end)
            if not oi[period]["rows_recent"]:
                (fails if period in OI_REQUIRED else warns).append(
                    f"open interest {period}: no final bar in the last {2 if sec <= 3600 else 6} days" +
                    (" (1H / 4H decisions require it)" if period in OI_REQUIRED else " (recorded only)"))
        funding = _series(engine, DerivativeFundingRate, [s], now - timedelta(days=3), exchange,
                          DerivativeFundingRate.kind == "settled", time_col=DerivativeFundingRate.funding_time)
        if not funding["rows_recent"]:
            warns.append("funding: no settled rate in the last 3 days (the simulator would assume a rate)")
        ls = _series(engine, DerivativeLongShortRatio, [s, coin], now - timedelta(days=2), exchange,
                     DerivativeLongShortRatio.period_seconds == 3600, time_col=DerivativeLongShortRatio.period_end)
        if not ls["rows_recent"]:
            warns.append("long/short (1H): nothing in the last 2 days (crowding cautions unavailable)")
        liq = _series(engine, DerivativeLiquidation, [s], now - timedelta(days=1), exchange)
        with Session(engine) as session:
            stream_hours = sum(((r.ended_at or r.last_seen_at) - r.started_at).total_seconds() for r in
                               session.scalars(select(DerivativeCoverageInterval).where(
                                   DerivativeCoverageInterval.exchange == exchange,
                                   DerivativeCoverageInterval.dataset == "liquidations"))) / 3600
        news = "known" if coin in CURRENCIES and coin not in AMBIGUOUS_TICKERS else \
            "ambiguous_ticker" if coin in CURRENCIES else "unknown"
        if news == "unknown":
            warns.append(f"news: no entity for {coin} in the news analysis: its news is never associated")
        status = "NOT_ADMISSIBLE" if fails else "ADMISSIBLE_WITH_WARNINGS" if warns else "ADMISSIBLE"
        out.append({"symbol": s, "status": status, "failures": fails, "warnings": warns,
                    "instrument": None if chk is None else {"checked_at": chk["checked_at"], "status": chk["status"],
                                                            "measured": chk["result"].get("measured")},
                    "candles": candles, "open_interest": oi, "funding": funding, "long_short_1h": ls,
                    "liquidations": {**liq, "stream_coverage_hours_total": round(stream_hours, 2),
                                     "note": "public stream only, no history"},
                    "news_entity": news})
    return out


def _coin_backtests(engine: Engine, symbol: str) -> list[dict[str, Any]]:
    """Single-symbol backtest runs of ``symbol``: per timeframe, segment and scenario (reported, never admission)."""
    from app.backtesting.repository import BacktestRepository
    from app.database.models import BacktestRun

    with Session(engine) as session:
        runs = [r for r in session.scalars(select(BacktestRun).where(BacktestRun.status == "completed")
                                           .order_by(BacktestRun.id)) if list(r.symbols) == [symbol]]
    out = []
    for r in runs:
        res = BacktestRepository(engine).get(r.id).result or {}
        seg_names = [sg["name"] for sg in res.get("segments") or []]
        rows = {}
        for sc in ("base", "stress"):
            for seg in seg_names:
                m = ((res.get("scenarios") or {}).get(sc) or {}).get(seg) or {}
                met = m.get("metrics") or {}
                boot = met.get("expectancy_r_bootstrap") or {}
                rows.setdefault(seg, {})[sc] = {"trades": met.get("trades"), "expectancy_r": met.get("expectancy_r"),
                                                "ci95": boot.get("ci95") if isinstance(boot, dict) else None,
                                                "win_rate": met.get("win_rate"),
                                                "profit_factor": met.get("profit_factor"),
                                                "max_drawdown_percent": met.get("max_drawdown_percent")}
        out.append({"run_id": r.id, "timeframes": list(r.timeframes), "start": r.start_at, "end": r.end_at,
                    "segments": {SEGMENT_NAMES.get(k, k): v for k, v in rows.items()},
                    "note": "training / validation / later_period_seen: all historical; none is an independent "
                            "out-of-sample test"})
    return out


def _coin_paper(engine: Engine, symbol: str) -> dict[str, Any]:
    from app.database.models import ForwardDecision, ForwardRun, PaperPosition

    with Session(engine) as session:
        runs = [r for r in session.scalars(select(ForwardRun).order_by(ForwardRun.id))]
        rows = []
        for r in runs:
            n_dec = session.scalar(select(func.count()).where(ForwardDecision.run_id == r.id,
                                                              ForwardDecision.symbol == symbol))
            if not n_dec:
                continue
            closed = session.scalar(select(func.count()).where(PaperPosition.run_id == r.id,
                                                               PaperPosition.symbol == symbol,
                                                               PaperPosition.status == "closed"))
            rows.append({"run_id": r.id, "version": r.version, "status": r.status, "decisions": n_dec,
                         "closed_trades": closed})
    return {"runs": rows, "verdict": "INSUFFICIENT DATA — CONTINUE FORWARD TESTING",
            "note": "per-coin paper results need >= 100 closed trades and >= 30 days before any reading"}


def readiness_view(engine: Engine, *, symbols: list[str], now: datetime) -> dict[str, Any]:
    coins = readiness(engine, symbols, now=now)
    for c in coins:
        c["backtests"] = _coin_backtests(engine, c["symbol"])
        c["paper"] = _coin_paper(engine, c["symbol"])
    counts: dict[str, int] = {}
    for c in coins:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    return {"readiness_version": READINESS_VERSION, "as_of": now, "rules": ADMISSION_RULES,
            "stages": {str(k): list(v) for k, v in STAGES.items()}, "summary": counts, "coins": coins,
            "disclaimer": ("Admission means the data and instrument can support SIMULATED forward observation of the "
                           "frozen, UNVALIDATED strategy. It says nothing about profitability.")}
