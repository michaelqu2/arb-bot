"""bot/rest_paper.py: paper resting orders - queue position, fills only from real trades, cancels."""
import json

from bot import rest_paper as rp


class Book:
    def __init__(self, yes, no, t="KXNBAPTS-X-Y"):
        self.yes, self.no, self.market_ticker, self.seq = dict(yes), dict(no), t, 1


def sim(tmp_path, start=10_000.0, kind="prop"):
    s = rp.RestSim(str(tmp_path / "r.db"))
    s.set_meta("KXNBAPTS-X-Y", "G1", start, "NBA", kind)
    return s


def test_places_at_back_of_queue_and_fills_only_after_queue(tmp_path):
    s = sim(tmp_path)
    # YES bids best 93 (50 resting), NO bids best 6 -> YES ask 94: a favourite, gap 1c
    s.on_book(Book({93: 50, 90: 5}, {6: 30}), now=1000)
    o = s.open[("KXNBAPTS-X-Y", "yes")]
    assert o["price"] == 93 and o["ahead"] == 50
    trade = lambda n, yp=0.93, taker="no": {"market_ticker": "KXNBAPTS-X-Y", "yes_price_dollars": str(yp), "count_fp": str(n), "taker_side": taker}  # noqa: E731
    s.on_trade(trade(40), now=1001)                 # eats queue ahead only
    assert o["ahead"] == 10 and o["filled"] == 0
    s.on_trade(trade(5, taker="yes"), now=1002)     # a buyer of YES doesn't touch YES bids
    assert o["ahead"] == 10
    s.on_trade(trade(15), now=1003)                 # 10 ahead, then 5 to us
    assert o["filled"] == 5
    s.on_trade(trade(3, yp=0.92), now=1004)         # traded through our price: the rest is ours
    assert ("KXNBAPTS-X-Y", "yes") not in s.open
    r = s.db.execute("SELECT status, filled FROM orders").fetchone()
    assert r == ("filled", 10)


def test_cancels_behind_us_assumed_and_not_favourite(tmp_path):
    s = sim(tmp_path)
    s.on_book(Book({93: 50}, {6: 30}), now=1000)
    s.on_book(Book({93: 20}, {6: 30}), now=1001)    # level shrank with no trade: queue ahead at most 20
    assert s.open[("KXNBAPTS-X-Y", "yes")]["ahead"] == 20
    s.on_book(Book({80: 5}, {18: 30}), now=1002)    # YES ask now 82: not a favourite
    assert ("KXNBAPTS-X-Y", "yes") not in s.open
    assert s.db.execute("SELECT status, reason FROM orders").fetchone() == ("cancelled", "no longer a favourite")


def test_no_order_on_wide_gap_or_right_before_start(tmp_path):
    s = sim(tmp_path)
    s.on_book(Book({88: 5}, {6: 3}), now=1000)                 # ask 94, gap 6c: no
    assert not s.open
    s.on_book(Book({93: 5}, {6: 3}), now=10_000 - 30)          # 30 s before the start: no
    assert not s.open
    s.on_book(Book({93: 5}, {6: 3}), now=10_000 + 200)         # in-game
    assert s.open[("KXNBAPTS-X-Y", "yes")]["phase"] == "in-game"


def test_pregame_order_cancelled_at_start_and_marks(tmp_path):
    s = sim(tmp_path, start=2000)
    s.on_book(Book({93: 1}, {6: 3}), now=1000)
    s.on_trade({"market_ticker": "KXNBAPTS-X-Y", "yes_price_dollars": "0.93", "count_fp": "4", "taker_side": "no"}, now=1001)
    s.on_book(Book({95: 5}, {4: 3}), now=2001)                  # game started: closes as partial (1 ahead, 3 to us)
    assert s.db.execute("SELECT status, filled, reason FROM orders").fetchone() == ("partial", 3, "game started")
    s.tick(now=2400)
    marks = json.loads(s.db.execute("SELECT marks FROM orders").fetchone()[0])
    assert marks["300"] == 95.5 and "start" in marks


def test_maker_fee():
    assert rp.maker_fee(95, "prop") == 0
    assert abs(rp.maker_fee(95, "ml") - 0.0175 * .95 * .05) < 1e-12
