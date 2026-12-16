from bot import combo_buy as cb


def test_buy_price_is_one_minus_the_no_bid():
    qs = [{"status": "open", "yes_bid_dollars": "0.69", "no_bid_dollars": "0.261", "id": "a"},
          {"status": "open", "yes_bid_dollars": "0.70", "no_bid_dollars": "0.29", "id": "b"},
          {"status": "cancelled", "yes_bid_dollars": "0.7", "no_bid_dollars": "0.40", "id": "c"},
          {"status": "open", "yes_bid_dollars": "0.7", "no_bid_dollars": "0", "id": "d"}]
    got = cb.buy_yes_prices(qs)
    assert [(p, q["id"]) for p, q in got] == [(0.739, "a"), (0.71, "b")]
    assert min(got, key=lambda x: x[0])[1]["id"] == "b"


def test_accept_cap():
    assert cb.accept_ok(0.60, 0.596, 1.03)
    assert not cb.accept_ok(0.62, 0.596, 1.03)


def test_sum_fills_counts_yes_side_even_when_action_says_sell():
    fills = [{"side": "yes", "action": "sell", "yes_price_dollars": "0.739", "count_fp": "1.00", "fee_cost": "0.0136", "order_id": "new"},
             {"side": "no", "action": "buy", "no_price_dollars": "0.31", "count_fp": "1.00", "fee_cost": "0.015", "order_id": "old"}]
    n, cost, fee, px, wrong = cb.sum_fills(fills, "new")
    assert (n, round(cost, 3), round(fee, 4), round(px, 3), wrong) == (1.0, 0.739, 0.0136, 0.739, 0.0)
    assert cb.sum_fills(fills)[4] == 1.0      # a NO fill is flagged


def test_line_and_events():
    assert cb.line_of("KXNHLSPREAD-26DEC16NYRPHI-NYR3") == 2.5
    assert cb.allowed_event("KXNCAAMBSPREAD-26DEC16DUKEUNC")
    assert not cb.allowed_event("KXNBASPREAD-26DEC16LALBOS")
    assert not cb.allowed_event("KXNCAAMB1HSPREAD-26DEC16DUKEUNC")


def test_leg_options_both_sides_in_range():
    m = [{"ticker": "KXNHLSPREAD-X-NYR2", "event_ticker": "KXNHLSPREAD-X", "yes_bid_dollars": "0.14", "yes_ask_dollars": "0.16"},
         {"ticker": "KXNHLSPREAD-X-NYR9", "event_ticker": "KXNHLSPREAD-X", "yes_bid_dollars": "0.80", "yes_ask_dollars": "0.82"}]
    o = cb.leg_options(m)
    assert [(x["market_ticker"][-4:], x["side"]) for x in o] == [("NYR2", "no")]


def test_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(cb, "DB", str(tmp_path / "b.db"))
    monkeypatch.setattr(cb, "STOP_FILE", str(tmp_path / "STOP"))
    c = cb.conn()
    now = 1797390000.0
    assert cb.caps(c, now) is None
    for _ in range(cb.MAX_FILLS_PER_DAY):
        c.execute("INSERT INTO buys (ts, accepted, contracts, cost, fee) VALUES (?,1,7,1,0.1)", (now,))
    assert "buys today" in cb.caps(c, now)
    (tmp_path / "STOP").write_text("x")
    assert cb.caps(c, now) == "stop file"
