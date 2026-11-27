"""Read-only connectivity check for the OKX public REST and WebSocket APIs (no keys).

    python scripts/check_okx.py

Exit code 0 only if every check passed. Prints status codes and timings, nothing secret.
"""

import asyncio
import json
import sys
import time

import httpx
import websockets

REST = "https://www.okx.com/api/v5/public/time"
WS = {
    "public (tickers)": ("wss://ws.okx.com/ws/v5/public", {"channel": "tickers", "instId": "BTC-USDT-SWAP"}),
    "business (candle1m)": ("wss://ws.okx.com/ws/v5/business", {"channel": "candle1m", "instId": "BTC-USDT-SWAP"}),
}


def check_rest() -> bool:
    started = time.monotonic()
    try:
        r = httpx.get(REST, timeout=10)
        ok = r.status_code == 200 and r.json().get("code") == "0"
        print(f"REST  {REST}: HTTP {r.status_code} in {time.monotonic() - started:.2f}s -> {'OK' if ok else 'FAIL'}")
        return ok
    except Exception as exc:  # noqa: BLE001
        print(f"REST  {REST}: FAIL ({type(exc).__name__})")
        return False


async def check_ws(name: str, url: str, arg: dict) -> bool:
    started = time.monotonic()
    try:
        async with websockets.connect(url, open_timeout=15, ping_interval=None) as ws:
            await ws.send(json.dumps({"op": "subscribe", "args": [arg]}))
            acked = data = False
            while not (acked and data) and time.monotonic() - started < 20:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 15))  # data may arrive before the ack
                acked |= msg.get("event") == "subscribe"
                data |= "data" in msg
                if msg.get("event") == "error":
                    break
        ok = acked and data
        print(f"WS    {name}: ack={acked} data={data} in {time.monotonic() - started:.2f}s -> {'OK' if ok else 'FAIL'}")
        return ok
    except Exception as exc:  # noqa: BLE001
        print(f"WS    {name}: FAIL ({type(exc).__name__})")
        return False


async def main() -> int:
    results = [check_rest()]
    for name, (url, arg) in WS.items():
        results.append(await check_ws(name, url, arg))
    print("ALL OK" if all(results) else "SOME CHECKS FAILED")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
