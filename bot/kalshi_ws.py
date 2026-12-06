"""
Kalshi order-book WebSocket stream.

Connects to Kalshi's `orderbook_delta` channel, keeps a live local `OrderBook`
for every market it is told to watch, and calls a callback on every change.
Handles the three things a long-lived market-data socket has to get right:

  * auth        — a fresh RSA-PSS signature per connection (bot/kalshi_auth)
  * desync      — a `seq` gap means a missed message; the local book is now
                  wrong, so we drop the connection and re-subscribe for a
                  clean snapshot rather than trading on a corrupted book
  * disconnects — reconnect with exponential backoff, forever

WHY THIS EXISTS
---------------
The REST poller cycles about every 6 seconds and only sees top-of-book plus a
size. The rigorous studies of this kind of arb find the windows last a few
seconds and the useful question is depth, not just the top price. This stream
gets updates in ~milliseconds with the full ladder, so we can finally measure
whether the fat cross-venue gaps seen in-game are real, fillable liquidity or
a stale quote that vanishes the instant you touch it.

Run `python -m bot.kalshi_ws` to stream today's MLB markets and write every
book change to data/kalshi_ws_<date>.jsonl with millisecond timestamps.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable, Iterable

import websockets

from . import config
from .kalshi_auth import KalshiAuthError, auth_headers, load_private_key
from . import latency
from .kalshi_orderbook import OrderBook, SequenceGap

log = logging.getLogger("kalshi_ws")

WS_SIGNING_PATH = "/trade-api/ws/v2"
WS_URL = "wss://api.elections.kalshi.com" + WS_SIGNING_PATH


# --- wire-format translation ---------------------------------------------
#
# bot/kalshi_orderbook.py works in integer cents, matching what the Kalshi
# docs describe. Live data (2026-09-10) showed the real orderbook_delta
# body doesn't match the docs: it's
#   {"market_ticker": ..., "market_id": ..., "price_dollars": "0.0600",
#    "delta_fp": "5.00", "side": "yes", "ts": ..., "ts_ms": ...}
# i.e. decimal-DOLLAR strings and a fractional-looking quantity string, the
# same "_dollars" / "_fp" convention bot/kalshi_client.py already had to
# handle for REST. These helpers translate the real wire shape into what
# OrderBook expects; keeping the conversion here (not in OrderBook itself)
# means the well-tested cents-based book logic doesn't have to change.

def _cents(price) -> int:
    """'0.4600' -> 46. Tolerates an already-integer-cents value too, in
    case a snapshot level ever arrives in the legacy shape."""
    val = float(price)
    return round(val) if val > 1 else round(val * 100)


def _qty(quantity) -> float:
    """'5.37' -> 5.37. Kept EXACT (2026-10-11 fix): Kalshi now trades
    fractional contracts, and the old round-to-int left GHOST levels - e.g.
    +1.5 (->2), -0.5 (->0), -1.0 (->-1) leaves 1 contract that no longer
    exists. A ghost NO bid at the top makes the YES ask look cheaper than it
    is; a live REST comparison found 42/320 mismatches, most of them exactly
    a phantom 1-lot top level, and every real lead-lag/IOC order chasing
    such a price missed."""
    return round(float(quantity), 4)


def _translate_delta(raw: dict) -> dict:
    """Real orderbook_delta `msg` -> OrderBook.apply_delta's expected shape."""
    return {
        "side": raw["side"],
        "price": _cents(raw["price_dollars"]),
        "delta": _qty(raw["delta_fp"]),
    }


def _convert_level(level) -> list:
    """
    One snapshot price level -> [price_cents, qty]. The snapshot shape has
    NOT been separately confirmed against live data (only the delta shape
    has) — this tolerates both a {"price_dollars":..,"quantity_fp":..}
    object, matching the confirmed delta shape, and a legacy [price, qty]
    pair, so a mismatch here fails loudly instead of silently.
    """
    if isinstance(level, dict):
        price = level.get("price_dollars", level.get("price"))
        qty = level.get("quantity_fp", level.get("quantity", level.get("qty")))
        return [_cents(price), _qty(qty)]
    price, qty = level
    return [_cents(price), _qty(qty)]


def _translate_book(body: dict) -> dict:
    """
    Real orderbook_snapshot `msg` -> OrderBook.apply_snapshot's shape.
    Confirmed live 2026-09-10: the real keys are `yes_dollars_fp` /
    `no_dollars_fp` (each level a ["0.0100", "44924.44"] price/qty STRING
    pair) - not the `yes`/`no` the docs implied. This silently produced an
    EMPTY book under the old key names (no crash, just no data), which is
    why the first snapshot got logged in full rather than assumed correct.
    `yes`/`no` are kept as a defensive fallback only.
    """
    yes_raw = body.get("yes_dollars_fp", body.get("yes", []))
    no_raw = body.get("no_dollars_fp", body.get("no", []))
    return {
        "market_ticker": body.get("market_ticker"),
        "yes": [_convert_level(lvl) for lvl in yes_raw],
        "no": [_convert_level(lvl) for lvl in no_raw],
    }


class KalshiOrderBookStream:
    """
    Maintains live OrderBooks for `tickers`. `on_change(book, event)` fires
    after every applied message (`event` is "snapshot" or "delta"). The
    callback must not block for long — it runs on the read loop.
    """

    def __init__(self, tickers: Iterable[str],
                 on_change: Callable[[OrderBook, str], None] | None = None,
                 *, private_key=None):
        self.tickers = list(dict.fromkeys(tickers))  # de-dupe, keep order
        self.on_change = on_change
        self.books: dict[str, OrderBook] = {t: OrderBook(t) for t in self.tickers}
        self._seq_by_sid: dict[int, int] = {}
        self._ticker_by_sid: dict[int, str] = {}
        # load the signing key now so bad credentials fail loudly at startup,
        # not on the first reconnect; tests inject one to stay offline
        self._private_key = private_key or load_private_key()
        self._stop = asyncio.Event()
        self._logged_first_snapshot = False
        self.connected = False      # True only while subscribed (bot/kalshi_live_books.py trusts books then)

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                await self._connect_and_stream()
                backoff = 1.0
            except (SequenceGap, websockets.ConnectionClosed) as e:
                log.warning("reconnecting after: %s", e)
            except Exception as e:  # noqa: BLE001 - keep the stream alive
                log.warning("stream error (%s: %s); reconnecting in %.0fs",
                            type(e).__name__, e, backoff)
                await self._sleep_or_stop(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            # clean drop (server closed, or desync) — reconnect promptly
            await self._sleep_or_stop(0.5)

    async def _sleep_or_stop(self, seconds: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)

    async def _connect_and_stream(self) -> None:
        # reset per-connection sequencing; books get fresh snapshots on resub
        self._seq_by_sid.clear()
        self._ticker_by_sid.clear()
        headers = auth_headers("GET", WS_SIGNING_PATH,
                               private_key=self._private_key)
        async with websockets.connect(
                WS_URL, additional_headers=headers,
                ping_interval=10, ping_timeout=10, open_timeout=15) as ws:
            log.info("connected; subscribing to %d markets", len(self.tickers))
            self.connected = True
            if not self.tickers:   # nothing to watch (e.g. no live games): Kalshi rejects an empty list
                await self._stop.wait()
                return
            await ws.send(json.dumps({
                "id": 1,
                "cmd": "subscribe",
                "params": {
                    # "trade" added 2026-09-14: fires one message per real
                    # fill (confirmed live - {"market_ticker", "ts", ...}),
                    # separate from and much rarer than orderbook_delta's
                    # quote-level noise. Lets callers tell a genuinely
                    # traded market apart from a resting, untouched quote -
                    # see OrderBook.record_trade().
                    "channels": ["orderbook_delta", "trade"],
                    "market_tickers": self.tickers,
                },
            }))
            try:
                async for raw in ws:
                    if self._stop.is_set():
                        return
                    self._handle(json.loads(raw))
            finally:
                self.connected = False

    # --- message routing ------------------------------------------------

    def _handle(self, m: dict) -> None:
        mtype = m.get("type")
        try:
            if mtype == "orderbook_snapshot":
                self._on_snapshot(m)
            elif mtype == "orderbook_delta":
                self._on_delta(m)
            elif mtype == "trade":
                self._on_trade(m)
            elif mtype == "subscribed":
                sid = m.get("msg", {}).get("sid")
                log.info("subscribed sid=%s", sid)
            elif mtype == "error":
                # a bad ticker in the list shouldn't kill the whole stream, but
                # a blanket auth/subscribe error should surface loudly
                log.error("kalshi ws error: %s", m.get("msg"))
            # ignore "ok"/pong/unknown
        except SequenceGap:
            raise  # a real desync - let run() reconnect for a clean snapshot
        except Exception:  # noqa: BLE001 - a shape surprise shouldn't kill the
            # whole stream (and definitely shouldn't silently loop-reconnect
            # forever). Log the exact raw message so the assumed schema can
            # be fixed against real data, then skip it and keep going.
            log.exception("failed to handle message, skipping it: %s",
                          json.dumps(m)[:2000])

    def _on_snapshot(self, m: dict) -> None:
        sid, seq = m.get("sid"), m.get("seq")
        body = m["msg"]
        ticker = body["market_ticker"]

        # Confirmed live 2026-09-10: Kalshi's real `orderbook_delta` messages
        # use `price_dollars` (decimal-dollar string) / `delta_fp` (decimal
        # string), not the integer `price`/`delta` the docs implied. We have
        # not yet confirmed the SNAPSHOT level shape the same way, so log the
        # very first one in full to check the translation below against it.
        if not self._logged_first_snapshot:
            self._logged_first_snapshot = True
            log.info("RAW FIRST SNAPSHOT (for schema confirmation): %s",
                     json.dumps(body)[:3000])

        book = self.books.get(ticker)
        if book is None:
            return
        book.apply_snapshot(_translate_book(body), seq, ts=time.time())
        if sid is not None:
            self._seq_by_sid[sid] = seq
            self._ticker_by_sid[sid] = ticker
        self._emit(book, "snapshot")

    def _on_delta(self, m: dict) -> None:
        sid, seq = m.get("sid"), m.get("seq")
        raw = m["msg"]
        ticker = raw.get("market_ticker") or self._ticker_by_sid.get(sid)
        book = self.books.get(ticker) if ticker else None
        if book is None:
            return

        if sid is not None and sid in self._seq_by_sid:
            expected = self._seq_by_sid[sid] + 1
            if seq != expected:
                raise SequenceGap(
                    f"sid {sid} ({ticker}): expected seq {expected}, got {seq}")
            self._seq_by_sid[sid] = seq

        book.apply_delta(_translate_delta(raw), seq, ts=time.time(),
                         check_seq=False)
        _note_exchange_time(book, raw)
        self._emit(book, "delta")

    def _on_trade(self, m: dict) -> None:
        """A real fill happened. Confirmed live 2026-09-14: the `trade`
        channel's own sid/seq is a SEPARATE counter from orderbook_delta's -
        the trade carries `market_ticker` directly in `msg`, so this doesn't
        need (and shouldn't use) the sid->ticker map or seq-gap checking
        that channel uses. Also carries `yes_price_dollars` - the actual
        traded price for this ticker's own yes side, directly comparable to
        a side's `.ask` (every Kalshi ticker here already IS one side's own
        yes-ask instrument - see mlb_ingest.py) - kept so a caller can check
        not just THAT a trade happened, but whether it happened anywhere
        near the currently quoted price."""
        raw = m.get("msg", {})
        ticker = raw.get("market_ticker")
        book = self.books.get(ticker) if ticker else None
        if book is None:
            return
        price = raw.get("yes_price_dollars")
        book.record_trade(time.time(), round(float(price), 4) if price is not None else None)
        _note_exchange_time(book, raw)
        self._emit(book, "trade")

    def _emit(self, book: OrderBook, event: str) -> None:
        if self.on_change is None:
            return
        try:
            with latency.timed("kalshi_handle_ms"):
                self.on_change(book, event)
        except Exception:  # noqa: BLE001 - a bad callback must not kill the stream
            log.exception("on_change callback raised")


def _note_exchange_time(book, raw: dict) -> None:
    """Kalshi stamps every delta/trade with its own event time (`ts_ms`,
    confirmed live 2026-10-21). Kept on the book so a later decision can be
    timed from the exchange event, and recorded as feed delay."""
    ts_ms = raw.get("ts_ms")
    book.exchange_ts_ms = ts_ms
    latency.record("kalshi_feed_ms", latency.since_epoch_ms(ts_ms))


# --- observer entrypoint -------------------------------------------------

def _mlb_tickers() -> list[str]:
    from . import kalshi_client
    markets = kalshi_client.list_markets(
        series_ticker=config.KALSHI_MLB_SERIES_TICKER, status="open")
    return sorted(m["ticker"] for m in markets if m.get("ticker"))


async def _check() -> None:
    """
    One-shot credential + connectivity test: connect, subscribe to a single
    live MLB market, print the first snapshot, exit. Run this right after
    setting KALSHI_API_KEY_ID / KALSHI_PRIVATE_KEY_PATH.
    """
    tickers = _mlb_tickers()
    if not tickers:
        print("No open KXMLBGAME markets right now — try again near game time.")
        return
    one = tickers[:1]
    print(f"connecting and subscribing to {one[0]} ...")

    got = asyncio.get_event_loop().create_future()

    def on_change(book: OrderBook, event: str) -> None:
        if event == "snapshot" and not got.done():
            got.set_result(book)

    stream = KalshiOrderBookStream(one, on_change=on_change)
    task = asyncio.ensure_future(stream.run())
    try:
        book = await asyncio.wait_for(got, timeout=20)
        print(f"OK - {book.market_ticker}: "
              f"YES ask {book.yes_ask()}  YES bid {book.best_yes_bid_cents()}c  "
              f"seq {book.seq}")
        print("Credentials work. Order-book stream is live.")
    except asyncio.TimeoutError:
        print("Connected but no snapshot in 20s — check the logs above for an "
              "auth or subscribe error.")
    finally:
        stream.stop()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _observe() -> None:
    import os

    os.makedirs("data", exist_ok=True)
    out_path = time.strftime("data/kalshi_ws_%Y%m%d.jsonl")
    tickers = _mlb_tickers()
    log.info("watching %d MLB markets -> %s", len(tickers), out_path)

    out = open(out_path, "a", buffering=1)  # line-buffered
    last_line: dict[str, tuple] = {}

    def on_change(book: OrderBook, event: str) -> None:
        ask = book.yes_ask()          # (price_cents, contracts) or None
        bid = book.best_yes_bid_cents()
        key = (ask, bid)
        if last_line.get(book.market_ticker) == key and event == "delta":
            return  # top of book didn't move — skip the noise
        last_line[book.market_ticker] = key
        rec = {
            "t": round(book.ts, 3),
            "ticker": book.market_ticker,
            "event": event,
            "yes_ask_c": ask[0] if ask else None,
            "yes_ask_qty": ask[1] if ask else None,
            "yes_bid_c": bid,
            "ladder": book.yes_ask_ladder(3),
            "seq": book.seq,
        }
        out.write(json.dumps(rec) + "\n")

    stream = KalshiOrderBookStream(tickers, on_change=on_change)
    try:
        await stream.run()
    finally:
        out.close()


if __name__ == "__main__":
    import sys

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    entry = _check if "--check" in sys.argv else _observe
    try:
        asyncio.run(entry())
    except KeyboardInterrupt:
        pass
    except KalshiAuthError as e:
        print(f"\nCredential problem: {e}\n")
        sys.exit(1)
