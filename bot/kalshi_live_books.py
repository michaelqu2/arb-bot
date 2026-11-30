"""Live Kalshi order books for the +EV side (2026-11-30, Michael: "wire the arb-bot kalshi
feed to +ev bot feed").

The arb bots read Kalshi through bot/kalshi_ws.KalshiOrderBookStream (orderbook_delta
WebSocket: one full snapshot per market, then every change). The +EV screener used Kalshi's
REST market listing (refreshed every 2 min, 2-17c behind during games) and one REST
/orderbook call per bet. This runs the same stream inside the tracker for every Kalshi market
bot/kalshi_map.py matched, so:
  - screener prices = the live best ask (bot/owls_feed.add_kalshi),
  - order-book reads = the live book in memory (bot/exchange_depth), REST only as fallback.

A book is used only while the stream is connected and the market has had its snapshot;
otherwise callers fall back to REST. New markets are added by starting a fresh stream with
the larger list (at most once every RESTART_MIN_S); the old stream keeps serving until the
new one has its snapshots, so there is no gap.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time

log = logging.getLogger("arb_bot.kalshi_live_books")
RESTART_MIN_S = float(os.getenv("KALSHI_LIVE_RESTART_MIN_S", "60"))
MAX_TICKERS = int(os.getenv("KALSHI_LIVE_MAX_TICKERS", "12000"))
HANDOVER_S = 20          # old stream keeps serving this long after a new one starts
ON = os.getenv("KALSHI_LIVE_BOOKS", "1") != "0"


def ladders_from_book(book, min_qty: float = 0.0) -> dict | None:
    """kalshi_orderbook.OrderBook -> {'yes': [(ask $, qty), ...], 'no': [...]} cheapest first,
    the same shape as exchange_depth.kalshi_ladders(). None until the book has a snapshot. Pure."""
    if book is None or book.seq is None:
        return None
    for _ in range(3):                    # the stream thread may be changing the dicts: retry
        try:
            yes = sorted((round(1 - p / 100, 4), float(q)) for p, q in list(book.no.items()) if float(q) >= min_qty)
            no = sorted((round(1 - p / 100, 4), float(q)) for p, q in list(book.yes.items()) if float(q) >= min_qty)
            return {"yes": yes, "no": no}
        except RuntimeError:
            continue
    return None


class _Run:
    def __init__(self, tickers):
        from .kalshi_ws import KalshiOrderBookStream
        self.tickers = set(tickers)
        self.stream = KalshiOrderBookStream(sorted(tickers))
        self.loop = asyncio.new_event_loop()
        self.started = time.time()
        self.thread = threading.Thread(target=self._main, daemon=True, name="kalshi-live-books")
        self.thread.start()

    def _main(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self.stream.run())
        except Exception:  # noqa: BLE001
            log.exception("kalshi live books stream ended")

    def stop(self):
        try:
            self.loop.call_soon_threadsafe(self.stream.stop)
        except RuntimeError:
            pass

    def book(self, ticker):
        return self.stream.books.get(ticker) if self.stream.connected else None


class LiveBooks:
    def __init__(self):
        self.cur: _Run | None = None
        self.old: _Run | None = None
        self.lock = threading.Lock()
        self.last_start = 0.0
        self.error: str | None = None

    def want(self, tickers, now: float | None = None) -> None:
        """Make sure these markets are streamed (adds new ones; never drops current ones)."""
        if not ON:
            return
        now = time.time() if now is None else now
        need = {t for t in tickers if t}
        with self.lock:
            have = self.cur.tickers if self.cur else set()
            if self.old and now - (self.cur.started if self.cur else 0) > HANDOVER_S:
                self.old.stop()
                self.old = None
            if need <= have or (self.cur and now - self.last_start < RESTART_MIN_S):
                return
            union = sorted(have | need)[:MAX_TICKERS]
            try:
                new = _Run(union)
            except Exception as e:  # noqa: BLE001 - no key / no network: callers use REST
                self.error = str(e)[:200]
                log.warning("kalshi live books not started: %s", e)
                self.last_start = now
                return
            if self.old:
                self.old.stop()
            self.old, self.cur, self.last_start, self.error = self.cur, new, now, None
            log.info("kalshi live books: streaming %d markets", len(union))

    def ladders(self, ticker: str) -> dict | None:
        """Live ladders for one market, or None (not streamed / not connected / no snapshot yet)."""
        from .exchange_depth import _min_qty
        for run in (self.cur, self.old):
            lad = ladders_from_book(run.book(ticker), _min_qty()) if run else None
            if lad is not None:
                return lad
        return None

    def status(self) -> dict:
        c = self.cur
        ready = sum(1 for b in c.stream.books.values() if b.seq is not None) if c else 0
        return {"on": ON, "connected": bool(c and c.stream.connected), "markets": len(c.tickers) if c else 0,
                "with_book": ready, "error": self.error}


LIVE = LiveBooks()
