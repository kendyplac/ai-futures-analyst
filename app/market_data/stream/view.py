"""Read side: turn the stored snapshot into API/CLI responses (shared by both)."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine

from app.config import Settings
from app.market_data.stream.snapshots import SnapshotRepository
from app.market_data.stream.state import evaluate_health, parse_iso


def _health(settings: Settings, loaded, now: datetime) -> dict[str, Any]:
    payload, updated = (loaded if loaded else (None, None))
    ttl = max(3 * settings.stream_snapshot_interval_seconds, 10.0)
    return evaluate_health(
        payload, updated, now, stale_after_seconds=settings.stream_stale_after_seconds, snapshot_ttl_seconds=ttl
    )


def stream_status(engine: Engine, settings: Settings, exchange: str, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    loaded = SnapshotRepository(engine).load(exchange)
    health = _health(settings, loaded, now)
    out: dict[str, Any] = {"exchange": exchange, "enabled": settings.stream_enabled, **health}
    if not loaded:
        return out
    p = loaded[0]
    conns = p.get("connections", {})
    errors = [(c.get("last_error_at"), c.get("last_error")) for c in conns.values() if c.get("last_error")]
    out.update(
        state=p.get("state"),
        started_at=p.get("started_at"),
        snapshot_at=p.get("snapshot_at"),
        connections=conns,
        subscriptions=p.get("subscriptions"),
        channels=p.get("channels"),
        timeframes=p.get("timeframes"),
        monitored_instruments=len(p.get("instruments", [])),
        instruments=p.get("instruments", []),
        unavailable_instruments=p.get("unavailable_instruments", {}),
        reconnect_count=sum(c.get("reconnects", 0) for c in conns.values()),
        last_error=max(errors)[1] if errors else None,
        last_message_at=p.get("last_message_at"),
        last_ticker_at=p.get("last_ticker_at"),
        last_confirmed_candle=p.get("last_confirmed_candle"),
        last_disconnect=p.get("last_disconnect"),
        recovery=p.get("recovery"),
        counters=p.get("counters"),
    )
    return out


def stream_latest(
    engine: Engine, settings: Settings, exchange: str, symbol: str | None = None, now: datetime | None = None
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    loaded = SnapshotRepository(engine).load(exchange)
    health = _health(settings, loaded, now)
    out: dict[str, Any] = {"exchange": exchange, "health": health["health"], "tickers": {}, "open_candles": []}
    if not loaded:
        return out
    p = loaded[0]

    def with_age(item: dict[str, Any], key: str) -> dict[str, Any]:
        rx = parse_iso(item.get(key))
        return {**item, "age_seconds": None if rx is None else round(max(0.0, (now - rx).total_seconds()), 2)}

    out["tickers"] = {
        s: with_age(t, "received_at") for s, t in p.get("tickers", {}).items() if symbol in (None, s)
    }
    out["open_candles"] = [
        with_age(c, "received_at") for c in p.get("open_candles", {}).values() if symbol in (None, c["symbol"])
    ]
    return out
