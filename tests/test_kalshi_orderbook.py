"""
The local order-book replica. The point of these tests is the YES/NO
inversion: Kalshi streams BIDS on both sides, and "what does it cost to buy
YES" is 100 minus the best NO bid. Get that backwards and every price the
bot sees is wrong, so it is pinned down here with concrete numbers.
"""

import pytest

from bot.kalshi_orderbook import OrderBook, SequenceGap


def _snap(yes, no):
    return {"market_ticker": "KXMLBGAME-X-Y", "yes": yes, "no": no}


def test_snapshot_loads_both_sides():
    b = OrderBook("KXMLBGAME-X-Y")
    b.apply_snapshot(_snap([[40, 100], [39, 250]], [[58, 30], [57, 80]]), seq=1)
    assert b.yes == {40: 100, 39: 250}
    assert b.no == {58: 30, 57: 80}
    assert b.seq == 1
    assert b.is_ready()


def test_yes_ask_is_100_minus_best_no_bid():
    b = OrderBook("m")
    # best NO bid is 58c -> you can buy YES for 42c, and 30 contracts are there
    b.apply_snapshot(_snap([[40, 100]], [[58, 30], [55, 500]]), seq=1)
    assert b.best_no_bid_cents() == 58
    assert b.yes_ask_cents() == 42
    assert b.yes_ask() == (42, 30)
    assert b.yes_ask_dollars() == 0.42


def test_no_ask_is_100_minus_best_yes_bid():
    b = OrderBook("m")
    b.apply_snapshot(_snap([[40, 100], [38, 70]], [[58, 30]]), seq=1)
    assert b.best_yes_bid_cents() == 40
    assert b.no_ask_cents() == 60
    assert b.no_ask() == (60, 100)


def test_yes_bid_is_just_the_best_yes_bid():
    b = OrderBook("m")
    b.apply_snapshot(_snap([[41, 12], [40, 100]], [[58, 30]]), seq=1)
    assert b.best_yes_bid_cents() == 41
    assert b.yes_bid_dollars() == 0.41


def test_ask_ladder_is_cheapest_first_and_from_the_no_side():
    b = OrderBook("m")
    b.apply_snapshot(
        _snap([[30, 5]], [[58, 30], [57, 80], [55, 200], [50, 999]]), seq=1)
    # highest NO bids first (58, 57, 55) -> YES asks 42c(30), 43c(80), 45c(200)
    assert b.yes_ask_ladder(3) == [(42, 30), (43, 80), (45, 200)]


def test_no_ask_ladder_is_cheapest_first_and_from_the_yes_side():
    """The NO-side analogue of the test above, added 2026-09-15/16 after a
    real bug: live_detector.py's depth/realistic-fill checks had only
    ever been given the YES ladder (this function didn't exist yet), so a
    "no"-side leg (no_cover, under, ...) on a two-sided single-ticker
    market silently swept the WRONG side's ladder."""
    b = OrderBook("m")
    b.apply_snapshot(
        _snap([[40, 100], [42, 300], [45, 900]], [[20, 5]]), seq=1)
    # highest YES bids first (45, 42, 40) -> NO asks 55c(900), 58c(300), 60c(100)
    assert b.no_ask_ladder(3) == [(55, 900), (58, 300), (60, 100)]


def test_depth_within_a_price_sums_the_right_levels():
    b = OrderBook("m")
    b.apply_snapshot(
        _snap([[30, 5]], [[58, 30], [57, 80], [55, 200], [50, 999]]), seq=1)
    # buyable at <= 43c: the 42c(30) and 43c(80) levels only
    assert b.yes_depth_within(43) == 110
    assert b.yes_depth_within(41) == 0
    assert b.yes_depth_within(60) == 30 + 80 + 200 + 999


def test_delta_adds_updates_and_removes_levels():
    b = OrderBook("m")
    b.apply_snapshot(_snap([[40, 100]], [[58, 30]]), seq=1)

    b.apply_delta({"side": "no", "price": 59, "delta": 45}, seq=2)   # new level
    assert b.no == {58: 30, 59: 45}
    assert b.yes_ask_cents() == 41  # best NO bid is now 59

    b.apply_delta({"side": "no", "price": 59, "delta": -20}, seq=3)  # shrink
    assert b.no[59] == 25

    b.apply_delta({"side": "no", "price": 59, "delta": -25}, seq=4)  # to zero
    assert 59 not in b.no
    assert b.yes_ask_cents() == 42


def test_delta_below_zero_removes_rather_than_going_negative():
    b = OrderBook("m")
    b.apply_snapshot(_snap([[40, 100]], [[58, 30]]), seq=1)
    b.apply_delta({"side": "no", "price": 58, "delta": -999}, seq=2)
    assert 58 not in b.no
    assert b.yes_ask() is None  # NO side is now empty


def test_sequence_gap_raises():
    b = OrderBook("m")
    b.apply_snapshot(_snap([[40, 100]], [[58, 30]]), seq=10)
    with pytest.raises(SequenceGap):
        b.apply_delta({"side": "no", "price": 58, "delta": 5}, seq=12)


def test_sequence_gap_can_be_bypassed_when_the_stream_tracks_seq():
    b = OrderBook("m")
    b.apply_snapshot(_snap([[40, 100]], [[58, 30]]), seq=10)
    b.apply_delta({"side": "no", "price": 58, "delta": 5}, seq=12, check_seq=False)
    assert b.no[58] == 35
    assert b.seq == 12


def test_snapshot_after_a_gap_resets_the_book_and_seq():
    b = OrderBook("m")
    b.apply_snapshot(_snap([[40, 100]], [[58, 30]]), seq=10)
    b.apply_snapshot(_snap([[42, 7]], [[55, 900]]), seq=1)
    assert b.yes == {42: 7}
    assert b.no == {55: 900}
    assert b.seq == 1
    assert b.yes_ask_cents() == 45


def test_empty_book_reads_are_none_not_crashes():
    b = OrderBook("m")
    assert b.yes_ask() is None
    assert b.yes_ask_cents() is None
    assert b.yes_ask_dollars() is None
    assert b.best_yes_bid_cents() is None
    assert b.yes_ask_ladder() == []
    assert not b.is_ready()


def test_snapshot_drops_zero_quantity_levels():
    b = OrderBook("m")
    b.apply_snapshot(_snap([[40, 0], [39, 50]], [[58, 30], [57, 0]]), seq=1)
    assert b.yes == {39: 50}
    assert b.no == {58: 30}


def test_record_trade_sets_last_trade_ts_independent_of_book_state():
    """A trade is a SEPARATE signal from quote/book changes - added
    2026-09-14 after finding a real market whose top-of-book looked tight
    and live but whose last actual fill was 11 hours old. record_trade()
    must not require or touch yes/no/seq at all."""
    b = OrderBook("m")
    assert b.last_trade_ts is None
    b.record_trade(12345.0)
    assert b.last_trade_ts == 12345.0
    assert b.last_trade_price is None  # no price given
    assert b.seq is None  # untouched - a trade isn't a book update


def test_record_trade_also_stores_the_traded_price():
    """Added the same day as the recency check: recency alone can't tell a
    real, live price apart from a recent trade at a totally different
    price. The traded price rides alongside the timestamp."""
    b = OrderBook("m")
    b.record_trade(12345.0, 0.24)
    assert b.last_trade_ts == 12345.0
    assert b.last_trade_price == 0.24


def test_dust_at_the_top_is_skipped_for_the_best_ask():
    # 0.01 of a contract left at a stale 70c NO bid must not make YES look 30c
    b = OrderBook("m")
    b.apply_snapshot(_snap([[40, 100], [45, 0.01]], [[70, 0.01], [58, 30]]), seq=1)
    assert b.yes_ask() == (42, 30)
    assert b.no_ask() == (60, 100)
