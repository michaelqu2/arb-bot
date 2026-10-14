"""
Polymarket US order-book replica. The fixture below is a trimmed real
message (captured 2026-09-10 for aec-mlb-bal-tor-2026-09-11, cross-checked
against a REST GET /markets/<slug>/book call for the same market at the
same time) — not synthetic. The point of these tests is the long/short
inversion: this book quotes the AWAY (long) token, so the HOME team's price
is 1 - the opposite side, the same idea as Kalshi's YES/NO complement.
"""

import pytest

from bot.polymarket_orderbook import OrderBook, _amount

REAL_MARKET_DATA = {
    "marketSlug": "aec-mlb-bal-tor-2026-09-11",
    "bids": [
        {"px": {"value": "0.4600", "currency": "USD"}, "qty": "100196.8800"},
        {"px": {"value": "0.4550", "currency": "USD"}, "qty": "38995.6600"},
        {"px": {"value": "0.4500", "currency": "USD"}, "qty": "30605.2300"},
    ],
    "offers": [
        {"px": {"value": "0.4650", "currency": "USD"}, "qty": "12000.0000"},
        {"px": {"value": "0.4700", "currency": "USD"}, "qty": "5000.0000"},
    ],
    "state": "MARKET_STATE_OPEN",
    "transactTime": "2026-09-11T01:09:41.778402481Z",
}


def test_amount_parses_the_px_object():
    assert _amount({"value": "0.4650", "currency": "USD"}) == 0.465
    assert _amount(None) is None


def test_apply_loads_bids_and_offers_best_first():
    b = OrderBook("aec-mlb-bal-tor-2026-09-11")
    b.apply(REAL_MARKET_DATA, ts=1000.0)
    assert b.bids[0] == (0.46, 100196.88)
    assert b.offers[0] == (0.465, 12000.0)
    assert b.is_ready()
    assert b.is_open()


def test_long_ask_is_the_away_teams_buy_price():
    # BAL is away (long) on this slug; matches the real REST bbo captured
    # alongside this message: longQuote 0.4650 == bestAsk == offers[0].
    b = OrderBook("m")
    b.apply(REAL_MARKET_DATA)
    assert b.long_ask() == (0.465, 12000.0)
    assert b.long_ask_price() == 0.465


def test_short_ask_is_100_minus_best_long_bid():
    # matches the real REST bbo: shortQuote 0.5400 == 1 - bestBid (0.46).
    b = OrderBook("m")
    b.apply(REAL_MARKET_DATA)
    assert b.short_ask() == (0.54, 100196.88)
    assert b.short_ask_price() == 0.54


def test_short_bid_is_100_minus_best_long_ask():
    b = OrderBook("m")
    b.apply(REAL_MARKET_DATA)
    assert b.short_bid() == (0.535, 12000.0)


def test_partial_update_only_replaces_the_fields_present():
    b = OrderBook("m")
    b.apply(REAL_MARKET_DATA, ts=1000.0)
    b.apply({"marketSlug": "m", "stats": {"lastTradePx": {"value": "0.47"}}},
           ts=1001.0)
    # bids/offers/state untouched by a stats-only update
    assert b.bids[0] == (0.46, 100196.88)
    assert b.offers[0] == (0.465, 12000.0)
    assert b.state == "MARKET_STATE_OPEN"
    assert b.ts == 1001.0


def test_empty_book_reads_are_none_not_crashes():
    b = OrderBook("m")
    assert b.long_ask() is None
    assert b.short_ask() is None
    assert b.long_ask_price() is None
    assert not b.is_ready()
    assert not b.is_open()


def test_closed_market_state_is_not_open():
    b = OrderBook("m")
    b.apply({**REAL_MARKET_DATA, "state": "MARKET_STATE_CLOSED"})
    assert not b.is_open()


def test_apply_parses_last_trade_set_time_from_stats():
    """Real bug context, 2026-09-14: a market's `transactTime` moves on any
    book/mark update, but `stats.lastTradeSetTime` only moves on an actual
    fill - confirmed live to lag transactTime by over an hour on a
    perfectly normal-looking quote. This is the field live_detector.py's
    trade-freshness check reads, so it has to parse correctly."""
    b = OrderBook("m")
    b.apply({**REAL_MARKET_DATA,
            "stats": {"lastTradeSetTime": "2026-09-14T07:44:22.490727454Z"}})
    assert b.last_trade_ts == pytest.approx(1789371862.490727, abs=0.01)


def test_apply_parses_last_trade_px_from_stats():
    """Real captured shape, 2026-09-14: stats.lastTradePx is the LONG
    token's actual traded price - what live_detector.py's price-proximity
    check compares a leg's current ask against."""
    b = OrderBook("m")
    b.apply({**REAL_MARKET_DATA,
            "stats": {"lastTradePx": {"value": "0.3250", "currency": "USD"}}})
    assert b.last_trade_price == 0.325


def test_apply_without_stats_leaves_last_trade_ts_untouched():
    b = OrderBook("m")
    b.apply({**REAL_MARKET_DATA,
            "stats": {"lastTradeSetTime": "2026-09-14T07:44:22.490727454Z"}})
    b.apply({"marketSlug": "m", "bids": REAL_MARKET_DATA["bids"]})
    assert b.last_trade_ts is not None  # no "stats" key in this update - kept


def test_apply_with_stats_but_no_last_trade_set_time_stays_none():
    b = OrderBook("m")
    b.apply({"marketSlug": "m", "stats": {"lastTradePx": {"value": "0.47"}}})
    assert b.last_trade_ts is None


def test_only_bids_present_leaves_offers_empty():
    b = OrderBook("m")
    b.apply({"marketSlug": "m", "bids": REAL_MARKET_DATA["bids"]})
    assert b.long_bid() == (0.46, 100196.88)
    assert b.long_ask() is None
    assert b.short_ask() == (0.54, 100196.88)  # derived from the bid we have


def test_dust_at_the_top_is_skipped_for_the_best_ask():
    b = OrderBook("m")
    b.offers = [(0.30, 0.01), (0.45, 20.0)]
    b.bids = [(0.60, 0.5), (0.40, 50.0)]
    assert b.long_ask() == (0.45, 20.0)
    assert b.short_ask() == (0.6, 50.0)
