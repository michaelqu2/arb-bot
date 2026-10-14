"""
Local replica of one Polymarket US market's order book, from the
`marketData` WebSocket message (bot/polymarket_ws.py).

Confirmed against live data (2026-09-10), not guessed: a WS `marketData`
message for a market was diffed against a REST GET /markets/<slug>/book
call for the SAME market moments later — identical shape (marketSlug,
bids, offers, state, stats, transactTime). So each message is a FULL
snapshot, best-price-first in both arrays. There is no delta/seq protocol
here like Kalshi's — just replace whichever of bids/offers/state the
message includes (fields are optional per the SDK's types.py).

WHICH SIDE IS THIS THE BOOK FOR?
A PM US moneyline market trades one token, "long" (bot/mlb_ingest.py:
`marketSides[].long == True` is the AWAY team). This book's bids/offers
are quotes on that long token:

    long_ask()  = cheapest offer  -> what it costs to buy the AWAY team
    long_bid()  = best (highest) bid
    short_ask() = 1 - long_bid    -> what it costs to buy the HOME team
    short_bid() = 1 - long_ask

Verified against a live REST bbo for the same market at the same time:
bestAsk (== offers[0]) matched `longQuote`, and 1 - bestBid matched
`shortQuote` to the cent. That inversion is the same idea as Kalshi's
YES/NO complementary pricing, just phrased as long/short here.

Prices are decimal dollars (PM US ticks in half-cents, e.g. 0.4650);
`qty` is contract count (confirmed against the REST book's own
`stats.sharesTraded` / `notionalTraded`, which are consistent with `qty`
being shares, not dollars).
"""

from __future__ import annotations

from datetime import datetime


def _amount(obj) -> float | None:
    """Parse a PM US {"value": "0.4650", "currency": "USD"} Amount."""
    if not obj:
        return None
    return round(float(obj["value"]), 4)


def _levels(raw: list[dict]) -> list[tuple[float, float]]:
    return [(_amount(lvl["px"]), float(lvl["qty"])) for lvl in raw]


def _parse_iso(value: str | None) -> float | None:
    """RFC3339 'Z'-suffixed timestamp -> epoch seconds, or None."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _first_real(levels):
    try:
        from . import config
        m = config.MIN_QUOTE_QTY
    except Exception:  # noqa: BLE001 - standalone use
        m = 0.0
    return next((lv for lv in levels if lv[1] >= m - 1e-9), None)


class OrderBook:
    def __init__(self, market_slug: str):
        self.market_slug = market_slug
        self.bids: list[tuple[float, float]] = []    # (price, qty), best (highest) first
        self.offers: list[tuple[float, float]] = []   # (price, qty), best (lowest) first
        self.state: str | None = None
        self.transact_time: str | None = None
        self.ts: float | None = None  # wall-clock time this update was applied
        # wall clock (epoch seconds) of the last REAL trade on this market,
        # from the message's own `stats.lastTradeSetTime` - confirmed live
        # 2026-09-14 this is NOT the same as `transactTime` (which moves on
        # any book/mark update, trade or not): a real market showed
        # transactTime == "right now" while stats.lastTradeSetTime was
        # ~1h38m old on one market and ~8h15m old on another, both still
        # showing tight, plausible-looking quotes. `transact_time` is kept
        # as-is for compatibility; this is the field that actually answers
        # "is anyone trading this right now".
        self.last_trade_ts: float | None = None
        # the traded price from that SAME trade - `stats.lastTradePx`, on
        # the LONG token specifically (confirmed live). A trade at price P
        # on the long side is the identical transaction as a trade at 1-P
        # on the short side, so a caller checking "did a leg's ask trade
        # recently AT THIS PRICE" should compare against both P and 1-P
        # rather than needing to know which physical side its own leg is.
        self.last_trade_price: float | None = None

    def apply(self, market_data: dict, ts: float | None = None) -> None:
        """Merge a `marketData` payload — only replaces the fields present."""
        if "bids" in market_data:
            self.bids = _levels(market_data["bids"])
        if "offers" in market_data:
            self.offers = _levels(market_data["offers"])
        if "state" in market_data:
            self.state = market_data["state"]
        if "transactTime" in market_data:
            self.transact_time = market_data["transactTime"]
        stats = market_data.get("stats")
        if stats and "lastTradeSetTime" in stats:
            self.last_trade_ts = _parse_iso(stats["lastTradeSetTime"])
        if stats and "lastTradePx" in stats:
            self.last_trade_price = _amount(stats["lastTradePx"])
        self.ts = ts

    # --- reads ------------------------------------------------------

    def long_ask(self) -> tuple[float, float] | None:
        """(price, qty) to buy the AWAY team right now, or None. Levels with
        fewer than MIN_QUOTE_QTY contracts (dust) are skipped."""
        return _first_real(self.offers)

    def long_bid(self) -> tuple[float, float] | None:
        return _first_real(self.bids)

    def short_ask(self) -> tuple[float, float] | None:
        """(price, qty) to buy the HOME team right now, or None."""
        bid = self.long_bid()
        return None if bid is None else (round(1 - bid[0], 4), bid[1])

    def short_bid(self) -> tuple[float, float] | None:
        ask = self.long_ask()
        return None if ask is None else (round(1 - ask[0], 4), ask[1])

    def long_ask_price(self) -> float | None:
        a = self.long_ask()
        return a[0] if a else None

    def short_ask_price(self) -> float | None:
        a = self.short_ask()
        return a[0] if a else None

    def is_ready(self) -> bool:
        return bool(self.bids or self.offers)

    def is_open(self) -> bool:
        return self.state == "MARKET_STATE_OPEN"
