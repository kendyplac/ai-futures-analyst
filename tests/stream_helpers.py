"""Helpers for stream tests: a scripted fake WebSocket and access to the REAL recorded session.

The fake socket only simulates transport behaviour (closing, silence, errors); the market
payloads used with it are either real recorded frames or clearly synthetic.
"""

import asyncio
import json
from pathlib import Path

from websockets.exceptions import ConnectionClosedError

FIX = Path(__file__).parent / "fixtures"


def real_frames(channel: str | None = None) -> list[dict]:
    """The REAL recorded OKX WebSocket session (see tests/fixtures/README.md)."""
    rows = [json.loads(line) for line in (FIX / "okx_ws_real_session.jsonl").read_text().splitlines()]
    return [r for r in rows if channel in (None, r["channel"])]


def real_raw(channel: str, predicate) -> str:
    for r in real_frames(channel):
        if r["raw"] != "pong" and predicate(json.loads(r["raw"])):
            return r["raw"]
    raise LookupError("no matching real frame")


def run(coro):
    return asyncio.run(coro)


async def eventually(predicate, timeout: float = 6.0, interval: float = 0.01):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("condition not met in time")


class FakeWs:
    """Minimal WebSocket double. ``push`` queues frames; ``drop`` simulates a lost connection."""

    def __init__(self, on_send=None):
        self.sent: list[str] = []
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self._on_send = on_send

    async def send(self, message: str) -> None:
        if self.closed:
            raise ConnectionClosedError(None, None)
        self.sent.append(message)
        if self._on_send:
            self._on_send(self, message)

    async def recv(self):
        item = await self.inbox.get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True

    def push(self, raw: str | bytes) -> None:
        self.inbox.put_nowait(raw)

    def drop(self) -> None:
        self.inbox.put_nowait(ConnectionClosedError(None, None))

    def subscribed_args(self) -> list[dict]:
        out = []
        for m in self.sent:
            if m != "ping":
                doc = json.loads(m)
                if doc.get("op") == "subscribe":
                    out.extend(doc["args"])
        return out


def auto_ack(ws: FakeWs, message: str) -> None:
    """Behave like OKX: acknowledge every subscribed channel."""
    if message == "ping":
        ws.push("pong")
        return
    for arg in json.loads(message).get("args", []):
        ws.push(json.dumps({"event": "subscribe", "arg": arg, "connId": "test"}))


class ScriptedConnect:
    """ConnectFn double. ``script`` items: an exception instance (raised) or anything else (ok)."""

    def __init__(self, script=(), on_send=auto_ack, on_open=None):
        self.script = list(script)
        self.calls: list[str] = []
        self.sockets: list[FakeWs] = []
        self.by_url: dict[str, list[FakeWs]] = {}
        self._on_send, self._on_open = on_send, on_open

    async def __call__(self, url: str, timeout: float):
        self.calls.append(url)
        item = self.script.pop(0) if self.script else None
        if isinstance(item, BaseException):
            raise item
        ws = FakeWs(self._on_send)
        self.sockets.append(ws)
        self.by_url.setdefault(url, []).append(ws)
        if self._on_open:
            self._on_open(ws, len(self.sockets) - 1, url)
        return ws
