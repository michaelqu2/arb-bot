from types import SimpleNamespace as NS

from bot import ev_bridge as br, exchange_depth as xd
from bot.polymarket_orderbook import OrderBook


def test_kalshi_ladders_invert_the_other_sides_bids():
    lad = xd.kalshi_ladders({"no_dollars": [["0.40", "10"], ["0.45", "3"]], "yes_dollars": [["0.50", "7"]]})
    assert lad["yes"] == [(0.55, 3.0), (0.6, 10.0)]      # YES ask = 1 - NO bid, cheapest first
    assert lad["no"] == [(0.5, 7.0)]


def test_pm_ladders_long_offers_short_from_bids():
    b = OrderBook("s")
    b.offers, b.bids = [(0.41, 5.0), (0.43, 9.0)], [(0.39, 4.0), (0.37, 2.0)]
    lad = xd.pm_ladders(b)
    assert lad["long"] == [(0.41, 5.0), (0.43, 9.0)]
    assert lad["short"] == [(0.61, 4.0), (0.63, 2.0)]


def test_summarize_stops_where_ev_turns_negative_after_fee():
    # fair 50%: 0.45 (+EV), 0.47 (+EV after 0.07 fee? 0.47+0.0174=0.4874 -> +2.6%), 0.49 (0.5075 -> -1.5%)
    s = xd.summarize([(0.45, 10), (0.47, 5), (0.49, 100)], 0.5, 0.07, quoted=0.45)
    assert s["best"] == 0.45 and s["top_qty"] == 10
    assert s["ev_qty"] == 15 and abs(s["ev_usd"] - (4.5 + 2.35)) < 1e-9 and s["ev_worst"] == 0.47
    assert "moved" not in s and s["ev_now"] > 0


def test_summarize_flags_a_book_far_from_the_board_price():
    s = xd.summarize([(0.52, 10)], 0.5, 0.07, quoted=0.45)
    assert s["moved"] and s["ev_now"] < 0 and s["ev_qty"] == 0
    assert xd.summarize([], 0.5, 0.07)["empty"]


def test_book_side_from_bot_records():
    k = NS(venue="kalshi", venue_record=NS())
    assert br.book_side(k, "under", NS(kalshi_side="no")) == "no"
    assert br.book_side(k, "over", NS()) == "yes"
    p = NS(venue="polymarket_us", venue_record=NS(cover_is_long=False))
    assert br.book_side(p, "away", NS(price_source="pmus_long_quote")) == "long"
    assert br.book_side(p, "cover", NS(price_source="pmus_decoded_quote")) == "short"
    assert br.book_side(p, "no_cover", NS(price_source="pmus_decoded_quote")) == "long"
    assert br.book_side(NS(venue="polymarket_us", venue_record=NS(cover_is_long=None)),
                        "cover", NS(price_source="pmus_decoded_quote")) is None


def test_attach_reads_the_matching_market_and_feed_rows_reuse_it(monkeypatch):
    monkeypatch.setattr(xd, "_cache", {})
    calls = []
    monkeypatch.setattr(xd, "_kalshi_fetch", lambda t: calls.append(t) or {"yes": [(0.40, 20.0)], "no": []})
    q = [{"venue": "kalshi_bot", "event_id": "E1", "odd_id": "o1", "line": None, "ref": "T1", "side": "yes"}]
    bets = [{"book": "kalshi_bot", "event_id": "E1", "odd_id": "o1", "line": None, "fair_p": 0.5, "decimal": 2.5, "ev": 0.1},
            {"book": "kalshi", "event_id": "E1", "odd_id": "o1", "line": None, "fair_p": 0.5, "decimal": 2.5, "ev": 0.1},
            {"book": "kalshi", "event_id": "E2", "odd_id": "o1", "line": None, "fair_p": 0.5, "decimal": 2.5, "ev": 0.1},
            {"book": "draftkings", "event_id": "E1", "odd_id": "o1"}]
    n = xd.attach(bets, q, lambda bk: 0.07, now=1000.0)
    assert calls == ["T1"] and n["kalshi"] == 2
    assert bets[0]["liq"]["ev_qty"] == 20 and bets[1]["liq"]["ref"] == "T1"
    assert bets[2]["liq"] == {"ok": False, "reason": "no_market_id"}
    assert "liq" not in bets[3]
    xd.attach(bets[:1], q, lambda bk: 0.07, now=1010.0)        # cached: no second read
    assert calls == ["T1"]


def test_fill_walks_the_book_and_stops_at_the_price_cap():
    f = xd.fill([(0.40, 10), (0.45, 10), (0.60, 100)], 7.0, max_price=0.45)
    assert abs(f["usd"] - 7.0) < 1e-9 and abs(f["qty"] - (10 + 3 / 0.45)) < 1e-9
    f2 = xd.fill([(0.40, 10), (0.45, 10), (0.60, 100)], 50.0, max_price=0.45)
    assert abs(f2["usd"] - 8.5) < 1e-9          # 4.00 + 4.50, the 0.60 level is not +EV
    assert xd.fill([], 5.0) is None


def test_at_price_depth_for_arb_legs():
    s = xd.summarize([(0.40, 10), (0.41, 5), (0.50, 100)], None, 0.07, quoted=0.41)
    assert s["at_qty"] == 15 and abs(s["at_usd"] - 6.05) < 1e-9
