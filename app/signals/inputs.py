"""Point-in-time inputs of a signal (Stage 11; short timeframes Stage 12): every component is read through the
existing interfaces of its stage with ONE ``as_of``, isolated from the others, and reduced to the fields the scorer uses. The result is the snapshot that
is stored with the signal and from which it can be re-computed. Nothing is recomputed here and nothing is invented:
a missing or failing component is recorded as such.

* technical - Stage 5 ``build_series`` + ``analyze_series`` on the candles CLOSED by ``as_of`` (``get_candles`` up to the
  open time ``as_of - one bar``; ``build_series(now=as_of)`` guards again), for the signal timeframe and the next
  higher one. The
  Stage 5 ``AnalysisEngine`` itself always reads the latest candles, so it is not used: this keeps the analysis
  point-in-time without changing Stage 5;
* technical, 5m / 15m (Stage 12) - the same Stage 5 analysis on the short timeframe plus its context timeframes (5m:
  15m, 1h, 4h; 15m: 1h, 4h), each from its own candles closed by ``as_of`` (a higher timeframe contributes its last
  CLOSED candle, never the forming one); the short timeframe also records data gaps, ATR %, volume state and recent
  range breakouts with their volume confirmation;
* derivatives - the Stage 7.5 ``overview_view`` at ``as_of`` with the signal's own bar size (its own knowledge rules:
  values available by then, candles by market time once ended); 5m / 15m also record the open-interest change at that
  resolution. Stage 7.5 verifies price vs open interest only for 1H, 4H and 1Dutc, so for 5m / 15m it reports
  UNSUPPORTED - recorded as such, never replaced by hourly data;
* news - the Stage 8 ``items_view`` for the currency over the last ``signal_news_hours``, plus a coverage check: was any
  new item (any source) first seen within ``signal_news_coverage_hours`` before ``as_of``? (the point-in-time evidence
  that collection was running; without it the absence of news means nothing);
* macro - the Stage 9 ``risk_view`` at ``as_of``;
* ai - validated Stage 10 outputs created by ``as_of`` (classifications of the last 24 h on the currency or the whole
  market; the latest commentary on the instrument if its inputs are at most 6 h old).
"""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.market_data.timeframes import Timeframe

# signal timeframe (OKX bar) -> (analysis timeframe, higher timeframe, price/OI horizon)
TIMEFRAMES: dict[str, tuple[Timeframe, Timeframe, str]] = {"1H": (Timeframe.H1, Timeframe.H4, "4h"),
                                                          "4H": (Timeframe.H4, Timeframe.D1, "24h")}
# Stage 12 short timeframes: the primary analysis timeframe, the context timeframes (label, timeframe) whose trends are
# compared with it, and the price/OI horizon of the Stage 7.5 overview (12 bars of 5m, 4 bars of 15m).
INTRADAY: dict[str, dict[str, Any]] = {
    "5m": {"primary": Timeframe.M5, "context": (("15m", Timeframe.M15), ("1h", Timeframe.H1), ("4h", Timeframe.H4)),
           "horizon": "1h"},
    "15m": {"primary": Timeframe.M15, "context": (("1h", Timeframe.H1), ("4h", Timeframe.H4)), "horizon": "1h"},
}
AI_WINDOW = timedelta(hours=24)
COMMENTARY_MAX_INPUT_AGE = timedelta(hours=6)
CANDLES = 1000  # the Stage 5 default: enough for every indicator to converge
_MAX_NEWS_ITEMS = 50


def _error(exc: Exception) -> dict[str, Any]:
    category = ("database_error" if isinstance(exc, SQLAlchemyError) else
                "invalid_parameter" if isinstance(exc, ValueError) else "internal_error")
    return {"status": "error", "error": f"{category}: {type(exc).__name__}: {exc}"[:240]}


def _analyze(rows: list[Any], tf: Timeframe, as_of: datetime) -> dict[str, Any]:
    from app.technical_analysis.engine import analyze_series
    from app.technical_analysis.series import build_series

    return analyze_series(build_series(rows, tf, now=as_of), as_of)


def _analysis(rows: list[Any], tf: Timeframe, as_of: datetime) -> dict[str, Any]:
    return _compact(_analyze(rows, tf, as_of), tf)


def _compact(r: dict[str, Any], tf: Timeframe) -> dict[str, Any]:
    ind = r.get("indicators") or {}
    macd = ind.get("macd_12_26_9") or {}
    out = {"timeframe": tf.value, "status": r["status"], "freshness": r.get("freshness"),
           "candle_count": r["candle_count"], "last_close_time": r.get("last_close_time"),
           "warnings": sorted({w["code"] for w in r.get("warnings") or []})}
    if r["status"] in ("NO_DATA", "INSUFFICIENT_DATA"):
        return out
    trend = r["trend"]
    return {**out, "last_close": r.get("last_close"),
            "trend": {"classification": trend["classification"], "score": trend["score"], "votes": trend["votes"],
                      "reason": trend["reason"]},
            "rsi_14": {"value": ind["rsi_14"]["value"], "status": ind["rsi_14"]["status"]},
            "macd_histogram": {"value": macd.get("histogram"), "status": macd.get("status")},
            "adx_14": {"value": ind["adx_14"]["value"], "status": ind["adx_14"]["status"]},
            "volatility_state": r["volatility"]["state"], "structure": r["structure"]["structure"],
            "states": r.get("states")}


def _intraday_analysis(rows: list[Any], tf: Timeframe, as_of: datetime) -> dict[str, Any]:
    """The 1H/4H compact analysis plus what short timeframes need: data gaps, ATR as % of price, volume state and the
    recent range breakouts with their volume confirmation (all from the same Stage 5 result)."""
    r = _analyze(rows, tf, as_of)
    out = _compact(r, tf)
    dq = r.get("data_quality") or {}
    out["data_quality"] = {"missing_candles": dq.get("missing_candles"), "gaps": len(dq.get("gaps") or []),
                           "excluded_before_last_gap": dq.get("excluded_before_last_gap")}
    if r["status"] in ("NO_DATA", "INSUFFICIENT_DATA"):
        return out
    out["atr_percent"] = r["volatility"].get("atr_percent_of_price")
    out["volume_state"] = r["volume"]["state"]
    out["relative_volume_last_candle"] = r["volume"].get("relative_volume_last_candle")
    out["breakouts"] = [{"type": e["type"], "time": e["time"], "volume_above_average": e["volume_above_average"]}
                        for e in (r.get("structure") or {}).get("events") or []]
    return out


def technical_intraday(engine: Any, *, exchange: str, symbol: str, timeframe: str, as_of: datetime) -> dict[str, Any]:
    """The short-timeframe analysis and its context timeframes, each from candles CLOSED by ``as_of`` only (a higher
    timeframe uses its last closed candle - never the still-forming one)."""
    from app.market_data.repository import CandleRepository

    cfg = INTRADAY[timeframe]
    repo = CandleRepository(engine)
    out: dict[str, Any] = {"status": "available", "context": {}}
    for key, tf in (("primary", cfg["primary"]), *cfg["context"]):
        try:
            rows = repo.get_candles(exchange, symbol, tf, limit=CANDLES, end=as_of - tf.delta)
            value = _intraday_analysis(rows, tf, as_of) if key == "primary" else _analysis(rows, tf, as_of)
        except Exception as exc:  # noqa: BLE001 - isolated: recorded, the other parts still count
            value = {"timeframe": tf.value, "status": "ERROR", "error": _error(exc)["error"]}
        if key == "primary":
            out["primary"] = value
        else:
            out["context"][key] = value
    return out


def technical(engine: Any, *, exchange: str, symbol: str, timeframe: str, as_of: datetime) -> dict[str, Any]:
    from app.market_data.repository import CandleRepository

    primary_tf, higher_tf, _ = TIMEFRAMES[timeframe]
    repo = CandleRepository(engine)
    out: dict[str, Any] = {"status": "available"}
    for key, tf in (("primary", primary_tf), ("higher", higher_tf)):
        try:
            # open_time <= as_of - one bar: only candles CLOSED by as_of are read at all (a candle opening at as_of
            # is not even looked at, so its later existence cannot leak through a data-quality counter)
            rows = repo.get_candles(exchange, symbol, tf, limit=CANDLES, end=as_of - tf.delta)
            out[key] = _analysis(rows, tf, as_of)
        except Exception as exc:  # noqa: BLE001 - isolated: recorded, the other parts still count
            out[key] = {"timeframe": tf.value, "status": "ERROR", "error": _error(exc)["error"]}
    return out


def derivatives(engine: Any, settings: Any, *, exchange: str, symbol: str, timeframe: str,
                as_of: datetime) -> dict[str, Any]:
    from app.derivatives.api import exact_json
    from app.derivatives.horizon_views import overview_view
    from app.derivatives.repository import DerivativesRepository
    from app.market_data.repository import CandleRepository

    horizon = TIMEFRAMES[timeframe][2] if timeframe in TIMEFRAMES else INTRADAY[timeframe]["horizon"]
    ov = exact_json(overview_view(DerivativesRepository(engine), CandleRepository(engine), settings, exchange=exchange,
                                  symbol=symbol, as_of=as_of, timeframe=timeframe))
    comps = ov["components"]

    def result(name: str, h: str) -> dict[str, Any]:
        c = comps[name]
        if c["outcome"] != "available":
            return {"status": "ERROR", "reason": (c.get("error") or {}).get("message")}
        return c["analytics"]["results"][h]

    po, fu, ls, lq = result("price", horizon), result("funding", "24h"), result("long_short", "24h"), \
        result("liquidations", "1h")
    extra: dict[str, Any] = {}
    if timeframe in INTRADAY:  # short timeframes also record the open-interest change at their own resolution
        oi = result("open_interest", horizon)
        extra["open_interest"] = {"status": oi.get("status"), "reason": oi.get("reason"), "period": timeframe,
                                  "change_percent": (oi.get("change") or {}).get("percent"),
                                  "direction": (oi.get("change") or {}).get("direction")}
    return {
        **extra,
        "status": "available", "horizon": horizon, "data_quality": ov["data_quality"],
        "price_oi": {"status": po.get("status"), "reason": po.get("reason"), "combination": po.get("combination"),
                     "note": po.get("note"),
                     "price_change_percent": (po.get("price") or {}).get("percent"),
                     "oi_change_percent": ((po.get("oi") or {}).get("change") or {}).get("percent")},
        "funding": {"status": fu.get("status"), "reason": fu.get("reason"),
                    "rate_8h_equivalent": (fu.get("latest") or {}).get("rate_8h_equivalent"),
                    "sign": (fu.get("latest") or {}).get("sign"), "age_seconds": (fu.get("latest") or {}).get("age_seconds")},
        "long_short": {"status": ls.get("status"), "reason": ls.get("reason"), "dataset": ls.get("dataset"),
                       "to_long_share": (ls.get("long_share") or {}).get("to_long_share")},
        "liquidations": {"status": lq.get("status"), "reason": lq.get("reason"), "distribution": lq.get("distribution")},
    }


def news(engine: Any, settings: Any, *, currency: str, as_of: datetime) -> dict[str, Any]:
    from app.derivatives.api import exact_json
    from app.news.repository import NewsRepository
    from app.news.views import Query, items_view

    repo = NewsRepository(engine)
    hours, coverage_hours = settings.signal_news_hours, settings.signal_news_coverage_hours
    newest = _newest_news_sighting(engine, as_of)
    view = exact_json(items_view(repo, settings, Query(as_of=as_of, start=as_of - timedelta(hours=hours),
                                                       currency=currency, sort="attention", limit=_MAX_NEWS_ITEMS)))
    items = []
    for it in view["items"]:
        assoc, sc = it.get("association") or {}, it.get("scores") or {}
        items.append({"id": it["id"], "title": it["title"], "source": it["source"]["id"],
                      "effective_at": it["effective_at"], "association": assoc.get("association"),
                      "direction": assoc.get("direction"), "relevance": sc.get("relevance"),
                      "impact": sc.get("impact"), "confidence": sc.get("confidence"), "freshness": sc.get("freshness")})
    return {"status": "available", "currency": currency, "hours": hours, "coverage_hours": coverage_hours,
            "newest_item_first_seen_at": newest.isoformat() if newest else None,
            "coverage_ok": newest is not None and as_of - newest <= timedelta(hours=coverage_hours),
            "items_total": view["total_matching"], "items": items}


def _newest_news_sighting(engine: Any, as_of: datetime) -> datetime | None:
    """When this bot last saw a NEW news item (any source) at or before ``as_of`` - the point-in-time evidence that
    news collection was running. Publication times cannot tell: official sources publish irregularly."""
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from app.database.models import NewsItem

    with Session(engine) as session:
        return session.scalar(select(func.max(NewsItem.first_seen_at)).where(NewsItem.first_seen_at <= as_of))


def macro(engine: Any, settings: Any, *, as_of: datetime) -> dict[str, Any]:
    from app.derivatives.api import exact_json
    from app.macro.repository import MacroRepository
    from app.macro.views import risk_view

    risk = exact_json(risk_view(MacroRepository(engine), settings, as_of=as_of))
    return {"status": "available", "contract_version": risk["contract_version"],
            "coverage": {k: risk["coverage"][k] for k in ("status", "events_known", "horizon_end")},
            "crypto_volatility_risk": {k: risk["crypto_volatility_risk"][k] for k in ("score", "level")},
            "market_wide_risk": {k: risk["market_wide_risk"][k] for k in ("score", "level")},
            "active_events": [{"name": e["name"], "importance": e["importance"], "status": e["status"],
                               "phase": e["risk"]["phase"], "minutes_until": e["risk"]["minutes_until"]}
                              for e in risk["active_events"]],
            "next_high_impact_event": risk["next_high_impact_event"]}


def ai(engine: Any, settings: Any, *, exchange: str, symbol: str, currency: str, as_of: datetime) -> dict[str, Any]:
    from app.ai_analyst.repository import AiRepository
    from app.derivatives.api import exact_json

    repo = AiRepository(engine)
    rows = repo.classifications(as_of=as_of, start=as_of - AI_WINDOW, max_items=settings.ai_max_query_items)
    classifications = [{"id": r.id, "created_at": r.created_at, "item_id": r.item_id, "category": r.category,
                        "importance": r.importance, "market_wide": r.market_wide,
                        "assets": [a["symbol"] for a in r.assets]}
                       for r in rows if r.market_wide or currency in {a["symbol"] for a in r.assets}]
    commentary = None
    latest = repo.commentaries(exchange=exchange, symbol=symbol, as_of=as_of, limit=1)
    if latest and as_of - latest[0].input_as_of <= COMMENTARY_MAX_INPUT_AGE:
        c = latest[0]
        commentary = {"id": c.id, "created_at": c.created_at, "input_as_of": c.input_as_of,
                      "confidence": (c.output or {}).get("confidence"), "headline": (c.output or {}).get("headline")}
    return exact_json({"status": "available", "classifications": classifications, "commentary": commentary})


def gather(engine: Any, settings: Any, *, exchange: str, symbol: str, timeframe: str, as_of: datetime) -> dict[str, Any]:
    """The full input snapshot of one signal; each component isolated."""
    from app.derivatives.api import exact_json

    currency = symbol.split("-")[0]
    readers = {
        "technical": lambda: (technical_intraday if timeframe in INTRADAY else technical)(
            engine, exchange=exchange, symbol=symbol, timeframe=timeframe, as_of=as_of),
        "derivatives": lambda: derivatives(engine, settings, exchange=exchange, symbol=symbol, timeframe=timeframe,
                                           as_of=as_of),
        "news": lambda: news(engine, settings, currency=currency, as_of=as_of),
        "macro": lambda: macro(engine, settings, as_of=as_of),
        "ai": lambda: ai(engine, settings, exchange=exchange, symbol=symbol, currency=currency, as_of=as_of),
    }
    snapshot: dict[str, Any] = {"instrument": {"exchange": exchange, "symbol": symbol, "currency": currency,
                                               "timeframe": timeframe, "as_of": as_of}}
    for name, read in readers.items():
        try:
            snapshot[name] = read()
        except Exception as exc:  # noqa: BLE001 - isolated: one failing component never stops the others
            snapshot[name] = _error(exc)
    return exact_json(snapshot)
