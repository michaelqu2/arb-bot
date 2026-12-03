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
    o = s.open[("KXNBAPTS-X-Y", "yes", "fav")]
    assert o["price"] == 93 and o["ahead"] == 50
    trade = lambda n, yp=0.93, taker="no": {"market_ticker": "KXNBAPTS-X-Y", "yes_price_dollars": str(yp), "count_fp": str(n), "taker_side": taker}  # noqa: E731
    s.on_trade(trade(40), now=1001)                 # eats queue ahead only
    assert o["ahead"] == 10 and o["filled"] == 0
    s.on_trade(trade(5, taker="yes"), now=1002)     # a buyer of YES doesn't touch YES bids
    assert o["ahead"] == 10
    s.on_trade(trade(15), now=1003)                 # 10 ahead, then 5 to us
    assert o["filled"] == 5
    s.on_trade(trade(3, yp=0.92), now=1004)         # traded through our price: the rest is ours
    assert ("KXNBAPTS-X-Y", "yes", "fav") not in s.open
    r = s.db.execute("SELECT status, filled FROM orders WHERE strat='fav'").fetchone()
    assert r == ("filled", 10)


def test_cancels_behind_us_assumed_and_not_favourite(tmp_path):
    s = sim(tmp_path)
    s.on_book(Book({93: 50}, {6: 30}), now=1000)
    s.on_book(Book({93: 20}, {6: 30}), now=1001)    # level shrank with no trade: queue ahead at most 20
    assert s.open[("KXNBAPTS-X-Y", "yes", "fav")]["ahead"] == 20
    s.on_book(Book({80: 5}, {18: 30}), now=1002)    # YES ask now 82: not a favourite
    assert ("KXNBAPTS-X-Y", "yes", "fav") not in s.open
    assert s.db.execute("SELECT status, reason FROM orders WHERE strat='fav'").fetchone() == ("cancelled", "price left the range")


def test_no_order_on_wide_gap_or_right_before_start(tmp_path):
    s = sim(tmp_path)
    s.on_book(Book({88: 5}, {6: 3}), now=1000)                 # ask 94, gap 6c: no
    assert not [k for k in s.open if k[2] == "fav"]
    s.on_book(Book({93: 5}, {6: 3}), now=10_000 - 30)          # 30 s before the start: no
    assert not [k for k in s.open if k[2] == "fav"]
    s.on_book(Book({93: 5}, {6: 3}), now=10_000 + 200)         # in-game
    assert s.open[("KXNBAPTS-X-Y", "yes", "fav")]["phase"] == "in-game"


def test_pregame_order_cancelled_at_start_and_marks(tmp_path):
    s = sim(tmp_path, start=2000)
    s.on_book(Book({93: 1}, {6: 3}), now=1000)
    s.on_trade({"market_ticker": "KXNBAPTS-X-Y", "yes_price_dollars": "0.93", "count_fp": "4", "taker_side": "no"}, now=1001)
    s.on_book(Book({95: 5}, {4: 3}), now=2001)                  # game started: closes as partial (1 ahead, 3 to us)
    assert s.db.execute("SELECT status, filled, reason FROM orders WHERE strat='fav'").fetchone() == ("partial", 3, "game started")
    s.tick(now=2400)
    marks = json.loads(s.db.execute("SELECT marks FROM orders WHERE strat='fav'").fetchone()[0])
    assert marks["300"] == 95.5 and "start" in marks


def test_maker_fee():
    assert rp.maker_fee(95, "prop") == 0
    assert abs(rp.maker_fee(95, "ml") - 0.0175 * .95 * .05) < 1e-12


def test_sharp_move_rests_at_the_slow_books_old_price(tmp_path):
    s = sim(tmp_path, start=5000)
    s.on_book(Book({30: 20}, {62: 50}), now=1000)          # YES bid 30, ask 38 (gap 8: no book-strategy order)
    assert not s.open
    mv = {"id": 7, "ref": "KXNBAPTS-X-Y", "d": .05, "v0": .36, "v1": .41,
          "others": {"fanduel": [.358, 30], "draftkings_owls": [.40, 20], "pinnacle": [.41, 5]}}
    w = s.sharp_move(mv, now=1000)                                 # 4000 s before the start
    assert w["sharp"] == "outside the window" and w["sharp_3h"].startswith("rested at 34c")
    what = s.sharp_move(mv, now=2000)                              # 50 min before
    assert what["sharp"].startswith("rested at 34c")               # FanDuel's old 35.8% -> 35c - 1c cushion
    assert what["sharp_fair"] == "took the ask"                    # Pinnacle's new 41% - 3c = 38c = Kalshi's ask
    o = s.open[("KXNBAPTS-X-Y", "yes", "sharp")]
    assert o["price"] == 34 and o["ahead"] == 0
    assert s.sharp_move(mv, now=2001)["sharp"] == "skip"           # one try per market
    s.on_trade({"market_ticker": "KXNBAPTS-X-Y", "yes_price_dollars": "0.34", "count_fp": "12", "taker_side": "no"}, now=2100)
    assert s.db.execute("SELECT strat, status, filled, price, fair, soft FROM orders WHERE strat='sharp'").fetchone() == ("sharp", "filled", 10, 34, .41, .358)


def test_sharp_move_toward_the_under_only_in_both_side_variants(tmp_path):
    s = sim(tmp_path, start=5000)
    s.on_book(Book({30: 20}, {62: 50}), now=2000)          # NO bid 62, NO ask 70
    mv = {"id": 9, "ref": "KXNBAPTS-X-Y", "d": -.05, "v0": .36, "v1": .31, "others": {"fanduel": [.362, 30]}}
    w = s.sharp_move(mv, now=2000)
    assert "sharp" not in w                                 # the video's version: overs only
    assert w["sharp_both"].startswith("rested at 62c")     # NO at FanDuel's old 63.8% -> 63c - 1c cushion
    assert w["sharp_fair"].startswith("rested at 66c")     # Pinnacle's new NO 69% - 3c


def test_sharp_move_needs_a_slow_book_and_edge(tmp_path):
    s = sim(tmp_path, start=5000)
    s.on_book(Book({30: 20}, {62: 50}), now=2000)
    moved = {"id": 1, "ref": "KXNBAPTS-X-Y", "d": .05, "v0": .36, "v1": .41, "others": {"fanduel": [.40, 3]}}
    assert s.sharp_move(moved, now=2000)["sharp"] == "no slow book left"
    thin = {"id": 2, "ref": "KXNBAPTS-X-Y", "d": .03, "v0": .37, "v1": .385, "others": {"fanduel": [.37, 30]}}
    assert s.sharp_move(thin, now=2000)["sharp"] == "not enough edge"


def test_every_book_variant_rests_its_own_order(tmp_path):
    s = sim(tmp_path)
    s.on_book(Book({93: 50}, {5: 30}), now=1000)           # YES ask 95, gap 2: fav at 93, fav_front at 94; NO ask 7: none
    assert s.open[("KXNBAPTS-X-Y", "yes", "fav")]["price"] == 93
    assert s.open[("KXNBAPTS-X-Y", "yes", "fav_front")]["price"] == 94 and s.open[("KXNBAPTS-X-Y", "yes", "fav_front")]["ahead"] == 0
    s.on_book(Book({50: 10, 93: 0}, {48: 10}), now=1001)   # a coin flip now: favourites cancelled, coin rests on both sides
    assert {k[2] for k in s.open} == {"coin"}


def test_follow_rests_after_a_fanduel_move_kalshi_hasnt_followed(tmp_path):
    s = sim(tmp_path, start=5000)
    s.on_book(Book({46: 20}, {51: 30}), now=1000)          # YES bid 46, ask 49 (gap 3)
    mv = {"id": 3, "ref": "KXNBAPTS-X-Y", "book": "fanduel", "kind": "step", "d": .04, "v0": .48, "v1": .52, "k0": .475, "mid": .475, "width": .03}
    w = s.follow_move(mv, now=2000)
    assert w["follow_bid"].startswith("rested at 46c") and w["follow_front"].startswith("rested at 47c")
    assert s.open[("KXNBAPTS-X-Y", "yes", "follow_front")]["ahead"] == 0
    assert s.follow_move({**mv, "id": 4, "book": "fanduel_owls"}, now=2001)["follow_bid"] == "skip"    # one try (both feeds)
    s.on_book(Book({49: 5}, {50: 30}), now=2010)           # Kalshi's bid jumped 3c past ours: it followed without us
    assert ("KXNBAPTS-X-Y", "yes", "follow_bid") not in s.open
    assert s.db.execute("SELECT reason FROM orders WHERE strat='follow_bid'").fetchone() == ("Kalshi moved without us",)


def test_follow_needs_rule_a(tmp_path):
    s = sim(tmp_path, start=5000)
    s.on_book(Book({46: 20}, {51: 30}), now=1000)
    base = {"id": 1, "ref": "KXNBAPTS-X-Y", "book": "fanduel", "kind": "step", "d": .04, "v0": .48, "v1": .52, "k0": .475, "mid": .475, "width": .03}
    assert s.follow_move({**base, "v0": .52, "v1": .56}, now=2000) == {"all": "not rule A"}              # FanDuel already ahead
    assert s.follow_move({**base, "mid": .49}, now=2000) == {"all": "Kalshi already moved / thin"}      # Kalshi followed
    assert s.follow_move(base, now=4700) == {"all": "outside the window"}                               # 5 min to the start
    w = s.follow_move({**base, "d": -.04, "v1": .44}, now=2000)                                        # toward the under: NO
    assert w["follow_bid"].startswith("rested at 51c")
