"""
A local replica of one Kalshi market's order book, driven by the
`orderbook_delta` WebSocket channel.

WHAT KALSHI SENDS
-----------------
Kalshi streams *resting bids on both sides* of the market, never "asks":

    msg["yes"] = [[price_cents, quantity], ...]   bids to BUY the YES contract
    msg["no"]  = [[price_cents, quantity], ...]   bids to BUY the NO contract

A YES contract and a NO contract on the same market always sum to $1, so a
bid to buy NO at 40c is the same standing offer as "sell YES at 60c". That
means the cheapest price you can BUY YES right now is:

    yes_ask_cents = 100 - (highest NO bid price)

and the number of contracts available at that price is the *size of that NO
bid*. This inversion is the whole ballgame — get the sign wrong and every
price the bot sees is backwards. It is tested hard in
tests/test_kalshi_orderbook.py.

SEQUENCING
----------
Each message on a subscription carries a `seq` that increases by exactly 1.
A snapshot resets it. If a delta arrives with seq != last_seq + 1 we have
missed a message and the local book is now unreliable — `apply_delta` raises
`SequenceGap`, and the stream layer throws the connection away and
re-subscribes to get a fresh snapshot.

Prices are integer cents (1-99) everywhere in this module; `*_dollars`
helpers convert at the edge.
"""

from __future__ import annotations


class SequenceGap(Exception):
    """A delta's seq was not last_seq + 1 — the local book has desynced."""


_CONFIG = []   # the config module, imported once (an import per call was a hot spot)


def _min_qty() -> float:
    try:
        if not _CONFIG:
            from . import config
            _CONFIG.append(config)
        return _CONFIG[0].MIN_QUOTE_QTY
    except Exception:  # noqa: BLE001 - standalone use
        return 0.0


def _best(levels: dict) -> int | None:
    """Highest bid price with at least MIN_QUOTE_QTY contracts behind it -
    dust (e.g. 0.01 of a contract left at a stale price) is skipped."""
    m = _min_qty()
    good = [p for p, q in levels.items() if q >= m - 1e-9]
    return max(good) if good else None


class OrderBook:
    def __init__(self, market_ticker: str):
        self.market_ticker = market_ticker
        # price_cents -> total resting quantity at that price (exact; may be fractional)
        self.yes: dict[int, int] = {}
        self.no: dict[int, int] = {}
        self.seq: int | None = None
        # monotonic-ish wall clock (time.time()) of the last applied message,
        # set by the stream layer so downstream logging has a timestamp
        self.ts: float | None = None
        # wall clock of the last REAL trade seen on this ticker (from the
        # `trade` WS channel, set by kalshi_ws.py's record_trade()) - NOT
        # updated by quote/book changes. A resting ask can sit unchanged for
        # hours with zero trades behind it (real example, 2026-09-14: a
        # tennis set-winner quote looked tight/live but its last actual fill
        # was 11 hours old); this lets callers tell "quoted" apart from
        # "actually being traded right now".
        self.last_trade_ts: float | None = None
        self.exchange_ts_ms = None   # Kalshi's own time for the last update (bot/latency.py)
        # the traded price (dollars, this ticker's own yes side) from that
        # SAME trade - lets a caller check not just recency but whether the
        # trade happened anywhere near the currently quoted ask, catching a
        # quote that's technically "fresh" by recency but has drifted away
        # from where the market is actually trading.
        self.last_trade_price: float | None = None

    def record_trade(self, ts: float, price: float | None = None) -> None:
        self.last_trade_ts = ts
        self.last_trade_price = price

    # --- feed handlers ----------------------------------------------------

    def apply_snapshot(self, msg: dict, seq: int, ts: float | None = None) -> None:
        # quantities kept exact (fractional contracts exist) - see kalshi_ws._qty
        self.yes = {int(p): float(q) for p, q in msg.get("yes", []) if float(q) > 1e-9}
        self.no = {int(p): float(q) for p, q in msg.get("no", []) if float(q) > 1e-9}
        self.seq = seq
        self.ts = ts

    def apply_delta(self, msg: dict, seq: int, ts: float | None = None,
                    *, check_seq: bool = True) -> None:
        if check_seq and self.seq is not None and seq != self.seq + 1:
            raise SequenceGap(
                f"{self.market_ticker}: expected seq {self.seq + 1}, got {seq}")

        book = self.yes if msg["side"] == "yes" else self.no
        price = int(msg["price"])
        new_qty = round(book.get(price, 0) + float(msg["delta"]), 4)
        if new_qty > 1e-9:
            book[price] = new_qty
        else:
            book.pop(price, None)

        self.seq = seq
        self.ts = ts

    # --- reads ----------------------------------------------------------

    def best_yes_bid_cents(self) -> int | None:
        return _best(self.yes)

    def best_no_bid_cents(self) -> int | None:
        return _best(self.no)

    def yes_ask_cents(self) -> int | None:
        """Cheapest price (cents) at which you can BUY YES right now."""
        best_no = self.best_no_bid_cents()
        return None if best_no is None else 100 - best_no

    def no_ask_cents(self) -> int | None:
        """Cheapest price (cents) at which you can BUY NO right now."""
        best_yes = self.best_yes_bid_cents()
        return None if best_yes is None else 100 - best_yes

    def yes_ask(self) -> tuple[int, int] | None:
        """(price_cents, contracts_available) at the best YES ask."""
        best_no = self.best_no_bid_cents()
        if best_no is None:
            return None
        return (100 - best_no, self.no[best_no])

    def no_ask(self) -> tuple[int, int] | None:
        """(price_cents, contracts_available) at the best NO ask."""
        best_yes = self.best_yes_bid_cents()
        if best_yes is None:
            return None
        return (100 - best_yes, self.yes[best_yes])

    def yes_ask_ladder(self, levels: int = 5) -> list[tuple[int, int]]:
        """
        Up to `levels` price steps you could sweep to buy YES, cheapest
        first: [(price_cents, contracts), ...]. Built from the NO bids,
        best (highest) bid first.
        """
        return [(100 - p, self.no[p])
                for p in sorted(self.no, reverse=True)[:levels]]

    def no_ask_ladder(self, levels: int = 5) -> list[tuple[int, int]]:
        """
        Up to `levels` price steps you could sweep to buy NO, cheapest
        first: [(price_cents, contracts), ...]. Built from the YES bids,
        best (highest) bid first - the NO-side analogue of yes_ask_ladder().
        Added 2026-09-15/16: a two-sided single-ticker family (spread,
        total, team_total, ...) prices its "no" leg (no_cover, under, ...)
        from no_ask(), but nothing built the matching depth LADDER for
        that side until this - live_detector.py's depth/realistic-fill
        checks were silently sweeping the YES ladder for a NO-side leg,
        the only ladder that existed, producing a real but wrong price.
        """
        return [(100 - p, self.yes[p])
                for p in sorted(self.yes, reverse=True)[:levels]]

    def yes_depth_within(self, max_price_cents: int) -> int:
        """Total YES contracts buyable at or below `max_price_cents`."""
        return sum(qty for p, qty in self.yes_ask_ladder(levels=len(self.no))
                   if p <= max_price_cents)

    # --- convenience --------------------------------------------------

    def yes_ask_dollars(self) -> float | None:
        c = self.yes_ask_cents()
        return None if c is None else round(c / 100.0, 4)

    def yes_bid_dollars(self) -> float | None:
        c = self.best_yes_bid_cents()
        return None if c is None else round(c / 100.0, 4)

    def is_ready(self) -> bool:
        """True once a snapshot has been applied."""
        return self.seq is not None
