"""Live Polymarket US order books for the +EV side (2026-11-30, Michael: "how about polymarket
us" - after the arb bots' Kalshi stream was wired in, bot/kalshi_live_books.py).

Uses the arb bots' Polymarket US market-data stream (bot/polymarket_ws: the SDK's
markets WebSocket, a full book snapshot per message) for every Polymarket market
bot/pm_map.py matched. A book is used only while the socket is connected and the market has
had a snapshot; otherwise callers fall back (exchange_depth's one-off read). New markets are
added by starting a fresh stream with the larger list (at most every RESTART_MIN_S); the old
one keeps serving for HANDOVER_S. Needs POLYMARKET_US_KEY_ID / _SECRET_KEY (.env).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time

log = logging.getLogger("arb_bot.pm_live_books")
RESTART_MIN_S = float(os.getenv("PM_LIVE_RESTART_MIN_S", "60"))
MAX_SLUGS = int(os.getenv("PM_LIVE_MAX_SLUGS", "4000"))
HANDOVER_S = 20
ON = os.getenv("PM_LIVE_BOOKS", "1") != "0"


class _Run:
    def __init__(self, slugs):
        from .polymarket_ws import PolymarketOrderBookStream
        self.slugs = set(slugs)
        self.stream = PolymarketOrderBookStream(sorted(slugs))
        self.connected = False
        self.started = time.time()
        self.loop = asyncio.new_event_loop()
        self.stop_ev: asyncio.Event | None = None
        threading.Thread(target=self._main, daemon=True, name="pm-live-books").start()

    def _main(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._go())
        except Exception:  # noqa: BLE001
            log.exception("polymarket live books stream ended")

    async def _go(self):
        from .polymarket_ws import _markets_ws
        self.stop_ev = asyncio.Event()
        backoff = 1.0
        while not self.stop_ev.is_set():
            ws, errs = _markets_ws(), []
            ws.on("message", self.stream.handle_message)
            ws.on("error", lambda e: errs.append(e))
            try:
                await ws.connect()
                await ws.subscribe_market_data("ev-screener", sorted(self.slugs))
                self.connected, backoff = True, 1.0
                while not self.stop_ev.is_set() and ws.is_connected and not errs:
                    await asyncio.sleep(0.5)
                if errs:
                    log.warning("polymarket live books ws error: %s", errs[0])
            except Exception as e:  # noqa: BLE001
                log.warning("polymarket live books connect failed: %s", e)
            finally:
                self.connected = False
                with contextlib.suppress(Exception):
                    await ws.close()
            if self.stop_ev.is_set():
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    def stop(self):
        if self.stop_ev is not None:
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self.stop_ev.set)

    def book(self, slug):
        b = self.stream.books.get(slug) if self.connected else None
        return b if b is not None and b.is_ready() else None


class LiveBooks:
    def __init__(self):
        self.cur: _Run | None = None
        self.old: _Run | None = None
        self.lock = threading.Lock()
        self.last_start = 0.0
        self.error: str | None = None

    def want(self, slugs, now: float | None = None) -> None:
        if not ON:
            return
        now = time.time() if now is None else now
        need = {s for s in slugs if s}
        with self.lock:
            have = self.cur.slugs if self.cur else set()
            if self.old and self.cur and now - self.cur.started > HANDOVER_S:
                self.old.stop()
                self.old = None
            if need <= have or (self.cur and now - self.last_start < RESTART_MIN_S):
                return
            try:
                new = _Run(sorted(have | need)[:MAX_SLUGS])
            except Exception as e:  # noqa: BLE001 - no key: callers fall back
                self.error, self.last_start = str(e)[:200], now
                log.warning("polymarket live books not started: %s", e)
                return
            if self.old:
                self.old.stop()
            self.old, self.cur, self.last_start, self.error = self.cur, new, now, None
            log.info("polymarket live books: streaming %d markets", len(new.slugs))

    def ladders(self, slug: str) -> dict | None:
        """{'long': [(ask, qty), ...], 'short': [...]} from the live book, else None."""
        from .exchange_depth import pm_ladders
        for run in (self.cur, self.old):
            b = run.book(slug) if run else None
            if b is not None:
                for _ in range(3):
                    try:
                        return pm_ladders(b)
                    except RuntimeError:          # stream thread mid-update: retry
                        continue
        return None

    def status(self) -> dict:
        c = self.cur
        ready = sum(1 for b in c.stream.books.values() if b.is_ready()) if c else 0
        return {"on": ON, "connected": bool(c and c.connected), "markets": len(c.slugs) if c else 0,
                "with_book": ready, "error": self.error}


LIVE = LiveBooks()
