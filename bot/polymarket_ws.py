"""
Polymarket US market-data WebSocket.

The `polymarket-us` SDK ships a markets WebSocket
(`wss://api.polymarket.us/v1/ws/markets`, `SUBSCRIPTION_TYPE_MARKET_DATA`
= full order book). Unlike Kalshi's REST market data it needs auth: the
same Ed25519 key pair you get from polymarket.us/developer for order
placement (config.POLYMARKET_US_KEY_ID / POLYMARKET_US_SECRET_KEY).

A real `marketData` message was captured 2026-09-10 and cross-checked
against a live REST bbo + order-book call for the same market at the same
time (see bot/polymarket_orderbook.py's docstring) — so, unlike the first
version of this file, we now know the shape: each message is a FULL book
snapshot (no delta/seq protocol), quoting the AWAY ("long") team, with the
HOME price derived as the complement.

    python -m bot.polymarket_ws --check     # one parsed book, then exit
    python -m bot.polymarket_ws             # capture today's MLB games to
                                             # data/polymarket_ws_<date>.jsonl,
                                             # in the same per-team top-of-
                                             # book-change format kalshi_ws.py
                                             # writes, so bot/ws_capture.py
                                             # reads either.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable, Iterable

from . import config, latency
from .polymarket_orderbook import OrderBook

log = logging.getLogger("polymarket_ws")


class PolymarketCredentialsError(RuntimeError):
    pass


def _markets_ws():
    """A fresh SDK MarketsWebSocket, or a clear error if creds are missing."""
    if not config.POLYMARKET_US_KEY_ID or not config.POLYMARKET_US_SECRET_KEY:
        raise PolymarketCredentialsError(
            "Polymarket US WebSocket needs an Ed25519 key. Set "
            "POLYMARKET_US_KEY_ID and POLYMARKET_US_SECRET_KEY (from "
            "polymarket.us/developer).")
    from polymarket_us import PolymarketUS
    client = PolymarketUS(key_id=config.POLYMARKET_US_KEY_ID,
                          secret_key=config.POLYMARKET_US_SECRET_KEY)
    return client.ws.markets()


def _mlb_moneyline_slugs() -> list[str]:
    from . import polymarket_client
    slugs = []
    for game in polymarket_client.list_mlb_games():
        slug = (game.get("moneyline") or {}).get("slug")
        if slug:
            slugs.append(slug)
    return sorted(set(slugs))


async def stream_raw(slugs: list[str], on_message, *, stop: asyncio.Event | None = None):
    """
    Connect, subscribe to `slugs` for full market data, and hand every
    decoded message to `on_message(message: dict)`. Reconnects with backoff
    until `stop` is set. Does not interpret messages.
    """
    stop = stop or asyncio.Event()
    backoff = 1.0
    while not stop.is_set():
        ws = _markets_ws()  # PolymarketCredentialsError propagates - fail fast
        got_error: list = []
        ws.on("message", on_message)
        ws.on("error", lambda e: got_error.append(e))
        try:
            await ws.connect()
            await ws.subscribe_market_data("mlb-capture", slugs)
            log.info("subscribed to %d markets", len(slugs))
            while not stop.is_set() and ws.is_connected and not got_error:
                await asyncio.sleep(0.5)
            if got_error:
                log.warning("ws error: %s", got_error[0])
        except Exception as e:  # noqa: BLE001 - keep the capture alive
            log.warning("connect/subscribe failed: %s", e)
        finally:
            with contextlib.suppress(Exception):
                await ws.close()
        if stop.is_set():
            break
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 30.0)


class PolymarketOrderBookStream:
    """
    Keeps a live OrderBook per market slug. `on_change(book)` fires after
    every applied `marketData` message.
    """

    def __init__(self, slugs: Iterable[str],
                 on_change: Callable[[OrderBook], None] | None = None):
        self.slugs = list(dict.fromkeys(slugs))
        self.on_change = on_change
        self.books: dict[str, OrderBook] = {s: OrderBook(s) for s in self.slugs}

    def handle_message(self, m: dict) -> None:
        md = m.get("marketData")
        if not md:
            return
        book = self.books.get(md.get("marketSlug"))
        if book is None:
            return
        book.apply(md, ts=time.time())
        latency.record("pm_feed_ms", latency.since_iso(md.get("transactTime")))
        if self.on_change is None:
            return
        try:
            with latency.timed("pm_handle_ms"):
                self.on_change(book)
        except Exception:  # noqa: BLE001 - a bad callback must not kill the stream
            log.exception("on_change callback raised")

    async def run(self, stop: asyncio.Event | None = None) -> None:
        await stream_raw(self.slugs, self.handle_message, stop=stop)


async def _check() -> None:
    _markets_ws()  # validate credentials before anything else
    slugs = _mlb_moneyline_slugs()
    if not slugs:
        print("No MLB moneyline markets on Polymarket US right now.")
        return
    one = slugs[:1]
    print(f"connecting and subscribing to {one[0]} ...")

    stop = asyncio.Event()

    def on_change(book: OrderBook) -> None:
        stop.set()

    stream = PolymarketOrderBookStream(one, on_change=on_change)
    task = asyncio.ensure_future(stream.run(stop=stop))
    try:
        await asyncio.wait_for(stop.wait(), timeout=20)
        book = stream.books[one[0]]
        print(f"OK - {book.market_slug} (state {book.state}):")
        print(f"  away (long) ask  {book.long_ask()}")
        print(f"  home (short) ask {book.short_ask()}")
        print("\nCredentials work. Market-data stream is live.")
    except asyncio.TimeoutError:
        print("Connected but no market_data in 20s - check the logs above.")
    finally:
        stop.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _observe() -> None:
    import os
    _markets_ws()  # validate credentials before opening the capture file
    os.makedirs("data", exist_ok=True)
    out_path = time.strftime("data/polymarket_ws_%Y%m%d.jsonl")
    slugs = _mlb_moneyline_slugs()
    log.info("capturing %d MLB markets -> %s", len(slugs), out_path)

    out = open(out_path, "a", buffering=1)
    last: dict[str, tuple] = {}

    def on_change(book: OrderBook) -> None:
        # write one row per side (away/home), same field names kalshi_ws.py
        # uses (prices in cents) so bot/ws_capture.py reads either capture
        for side, quote, ticker in (
                ("away", book.long_ask(), f"{book.market_slug}:away"),
                ("home", book.short_ask(), f"{book.market_slug}:home")):
            key = quote
            if last.get(ticker) == key:
                continue
            last[ticker] = key
            rec = {
                "t": round(book.ts, 3) if book.ts else None,
                "ticker": ticker,
                "event": "market_data",
                "side": side,
                "yes_ask_c": round(quote[0] * 100, 2) if quote else None,
                "yes_ask_qty": quote[1] if quote else None,
                "yes_bid_c": None,
                "state": book.state,
            }
            out.write(json.dumps(rec) + "\n")

    stop = asyncio.Event()
    stream = PolymarketOrderBookStream(slugs, on_change=on_change)
    try:
        await stream.run(stop=stop)
    finally:
        out.close()


if __name__ == "__main__":
    import sys

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("polymarket_us").setLevel(logging.WARNING)
    entry = _check if "--check" in sys.argv else _observe
    try:
        asyncio.run(entry())
    except KeyboardInterrupt:
        pass
    except PolymarketCredentialsError as e:
        print(f"\nCredential problem: {e}\n")
        sys.exit(1)
