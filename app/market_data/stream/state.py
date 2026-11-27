"""Stream runtime state, JSON snapshot and health evaluation (pure, easily tested)."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.market_data.models import Candle, Ticker


def iso(moment: datetime | None) -> str | None:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z") if moment else None


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass(slots=True)
class ConnectionState:
    name: str
    url_host: str
    connected: bool = False
    connected_since: datetime | None = None
    connect_attempts: int = 0
    reconnects: int = 0  # successful connections after the first one
    last_error: str | None = None
    last_error_at: datetime | None = None
    last_message_at: datetime | None = None
    last_disconnect_at: datetime | None = None
    messages: int = 0


@dataclass(slots=True)
class StreamState:
    exchange: str
    started_at: datetime
    state: str = "starting"  # starting | standby | running | stopping | stopped
    connections: dict[str, ConnectionState] = field(default_factory=dict)
    requested_subscriptions: set[tuple[str, str]] = field(default_factory=set)
    acked_subscriptions: set[tuple[str, str]] = field(default_factory=set)
    failed_subscriptions: dict[str, str] = field(default_factory=dict)
    channels: list[str] = field(default_factory=list)
    timeframes: list[str] = field(default_factory=list)
    instruments: list[str] = field(default_factory=list)
    unavailable_instruments: dict[str, str] = field(default_factory=dict)
    tickers: dict[str, tuple[Ticker, datetime]] = field(default_factory=dict)
    open_candles: dict[tuple[str, str], tuple[Candle, datetime]] = field(default_factory=dict)
    last_message_at: datetime | None = None
    last_data_at: datetime | None = None
    last_ticker_at: datetime | None = None
    last_candle_message_at: datetime | None = None
    last_confirmed: dict[str, Any] | None = None
    last_disconnect: dict[str, Any] | None = None
    recovery: dict[str, Any] = field(
        default_factory=lambda: {"pending": 0, "running": False, "last_run_at": None,
                                  "last_result": None, "last_error": None, "recovered_candles_total": 0, "runs": 0}
    )
    counters: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(
            (
                "messages", "malformed", "tickers", "candle_updates", "confirmed_saved",
                "duplicates_ignored", "out_of_order_ignored", "gaps_detected",
                "persist_errors", "handler_errors", "service_notices",
            ),
            0,
        )
    )

    def count(self, name: str, n: int = 1) -> None:
        self.counters[name] += n

    def snapshot(self, now: datetime) -> dict[str, Any]:
        """JSON-serialisable view stored in the database for the API. Contains no secrets."""
        return {
            "exchange": self.exchange,
            "state": self.state,
            "started_at": iso(self.started_at),
            "snapshot_at": iso(now),
            "connections": {
                c.name: {
                    "host": c.url_host,
                    "connected": c.connected,
                    "connected_since": iso(c.connected_since),
                    "connect_attempts": c.connect_attempts,
                    "reconnects": c.reconnects,
                    "last_error": c.last_error,
                    "last_error_at": iso(c.last_error_at),
                    "last_message_at": iso(c.last_message_at),
                    "last_disconnect_at": iso(c.last_disconnect_at),
                    "messages": c.messages,
                }
                for c in self.connections.values()
            },
            "subscriptions": {
                "requested": len(self.requested_subscriptions),
                "active": len(self.acked_subscriptions & self.requested_subscriptions),
                "failed": dict(self.failed_subscriptions),
            },
            "channels": list(self.channels),
            "timeframes": list(self.timeframes),
            "instruments": list(self.instruments),
            "unavailable_instruments": dict(self.unavailable_instruments),
            "last_message_at": iso(self.last_message_at),
            "last_data_at": iso(self.last_data_at),
            "last_ticker_at": iso(self.last_ticker_at),
            "last_candle_message_at": iso(self.last_candle_message_at),
            "last_confirmed_candle": self.last_confirmed,
            "last_disconnect": self.last_disconnect,
            "recovery": self.recovery,
            "counters": dict(self.counters),
            "tickers": {
                sym: {
                    "last": format(t.last_price, "f"),
                    "volume_24h_base": format(t.volume_24h_base, "f"),
                    "exchange_ts": iso(t.ts),
                    "received_at": iso(rx),
                }
                for sym, (t, rx) in self.tickers.items()
            },
            "open_candles": {
                f"{sym}|{tf}": {
                    "symbol": sym,
                    "timeframe": tf,
                    "open_time": iso(c.open_time),
                    "open": format(c.open, "f"),
                    "high": format(c.high, "f"),
                    "low": format(c.low, "f"),
                    "close": format(c.close, "f"),
                    "volume": format(c.volume, "f"),
                    "is_final": c.is_final,
                    "received_at": iso(rx),
                }
                for (sym, tf), (c, rx) in self.open_candles.items()
            },
        }


def _age(now: datetime, value: str | None) -> float | None:
    moment = parse_iso(value)
    return None if moment is None else max(0.0, (now - moment).total_seconds())


def evaluate_health(
    payload: dict[str, Any] | None,
    updated_at: datetime | None,
    now: datetime,
    *,
    stale_after_seconds: float,
    snapshot_ttl_seconds: float,
) -> dict[str, Any]:
    """Turn a stored snapshot into an honest health verdict.

    ``healthy`` requires a live process (fresh snapshot), every connection up and BOTH
    ticker and candle data arriving within ``stale_after_seconds``. A connected but silent
    stream is ``stale``, never ``healthy``.
    """
    if payload is None or updated_at is None:
        return {"health": "not_running", "reasons": ["no stream snapshot found"]}
    snapshot_age = max(0.0, (now - updated_at).total_seconds())
    connections = payload.get("connections", {})
    channels = payload.get("channels") or ["tickers", "candles"]
    expect_tickers, expect_candles = "tickers" in channels, "candles" in channels
    ticker_age = _age(now, payload.get("last_ticker_at"))
    candle_age = _age(now, payload.get("last_candle_message_at"))
    data_age = _age(now, payload.get("last_data_at"))
    uptimes = [
        _age(now, c.get("connected_since")) for c in connections.values() if c.get("connected")
    ]
    out: dict[str, Any] = {
        "snapshot_age_seconds": round(snapshot_age, 2),
        "data_age_seconds": None if data_age is None else round(data_age, 2),
        "ticker_age_seconds": None if ticker_age is None else round(ticker_age, 2),
        "candle_message_age_seconds": None if candle_age is None else round(candle_age, 2),
        "uptime_seconds": round(min(uptimes), 1) if uptimes and len(uptimes) == len(connections) else None,
        "stale_after_seconds": stale_after_seconds,
    }
    reasons: list[str] = []
    state = payload.get("state")
    if state == "stopped":
        return {**out, "health": "stopped", "reasons": ["stream was stopped"]}
    if snapshot_age > snapshot_ttl_seconds:
        return {**out, "health": "down", "reasons": [
            f"snapshot not updated for {snapshot_age:.0f}s - the stream process is not running or is hung"]}
    if state in ("standby", "starting"):
        return {**out, "health": state, "reasons": [f"stream is {state}"]}
    if state == "stopping":
        return {**out, "health": "stopping", "reasons": ["stream is shutting down"]}

    down = [n for n, c in connections.items() if not c.get("connected")]
    if down:
        reasons.append(f"not connected: {', '.join(sorted(down))}")
        return {**out, "health": "disconnected" if len(down) == len(connections) else "degraded", "reasons": reasons}
    subs = payload.get("subscriptions", {})
    if subs.get("requested", 0) and subs.get("active", 0) < subs.get("requested", 0):
        reasons.append(f"only {subs.get('active')} of {subs.get('requested')} subscriptions acknowledged")
    stale = []
    if expect_tickers and (ticker_age is None or ticker_age > stale_after_seconds):
        stale.append("ticker")
    if expect_candles and (candle_age is None or candle_age > stale_after_seconds):
        stale.append("candle")
    if stale:
        reasons.append(f"no {' / '.join(stale)} data within {stale_after_seconds:g}s")
        return {**out, "health": "stale", "reasons": reasons}
    if reasons:
        return {**out, "health": "degraded", "reasons": reasons}
    return {**out, "health": "healthy", "reasons": []}
