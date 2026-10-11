"""
Kalshi private "fill" WebSocket channel - this account's own fills, pushed
the instant they happen (added 2026-10-11 for maker mode, bot/maker.py).

Why a stream and not polling: verified live 2026-10-11 that the REST order
lookup (GET /portfolio/orders/{id}) LAGS - right after a cancel it still
said "resting", and a brand-new order returned 404. A resting maker order
must be hedged within a fraction of a second of filling, so fills come
from this feed instead.

Channel "fill" with no market filter = every fill on the account (docs:
"omit to receive all your fills"). Message shape (docs.kalshi.com, user
fills): {"type": "fill", "sid": ..., "msg": {"trade_id", "order_id",
"client_order_id", "market_ticker", "side", "yes_price_dollars",
"count_fp", "fee_cost", "purchased_side", "book_side", "is_taker",
"post_position_fp", "ts_ms", ...}}. Callers get the inner "msg" dict.

Separate connection from bot/kalshi_ws.py's market-data stream on purpose:
that stream reconnects on any sequence gap in a market's book, and a fill
notification must never be lost to a book resync.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Callable

import websockets

from .kalshi_auth import auth_headers, load_private_key
from .kalshi_ws import WS_SIGNING_PATH, WS_URL

log = logging.getLogger("kalshi_fills")


class KalshiFillStream:
    def __init__(self, on_fill: Callable[[dict], None]):
        self.on_fill = on_fill
        self._stop = asyncio.Event()
        self._private_key = load_private_key()
        self.subscribed = False

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                await self._connect_and_stream()
                backoff = 1.0
            except Exception as e:  # noqa: BLE001 - keep the fill feed alive
                self.subscribed = False
                log.warning("fill stream error (%s: %s); reconnecting in %.0fs",
                            type(e).__name__, e, backoff)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                backoff = min(backoff * 2, 30.0)

    async def _connect_and_stream(self) -> None:
        headers = auth_headers("GET", WS_SIGNING_PATH, private_key=self._private_key)
        async with websockets.connect(
                WS_URL, additional_headers=headers,
                ping_interval=10, ping_timeout=10, open_timeout=15) as ws:
            await ws.send(json.dumps({"id": 1, "cmd": "subscribe",
                                      "params": {"channels": ["fill"]}}))
            async for raw in ws:
                if self._stop.is_set():
                    return
                self.handle(json.loads(raw))
        self.subscribed = False

    def handle(self, m: dict) -> None:
        mtype = m.get("type")
        if mtype == "subscribed":
            self.subscribed = True
            log.info("fill feed subscribed sid=%s", (m.get("msg") or {}).get("sid"))
        elif mtype == "fill":
            try:
                self.on_fill(m.get("msg") or {})
            except Exception:  # noqa: BLE001 - one bad fill handler must not kill the feed
                log.exception("fill handler raised for %s", m)
        elif mtype == "error":
            log.error("kalshi fill ws error: %s", m.get("msg"))
