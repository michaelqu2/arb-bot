"""bot/open_questions.py: running results with ranges over games, and the status rule."""
from bot import open_questions as oq


def test_running_counts_games_and_ends_on_the_last_item():
    items = [(t, f"g{t % 10}", (1.0 if t % 3 else -1.0), 1.0) for t in range(200)]
    pts = oq.running(items)
    assert pts[-1]["n"] == 200 and pts[-1]["games"] == 10 and len(pts) <= oq.MAX_POINTS + 1
    assert [p["t"] for p in pts] == sorted(p["t"] for p in pts)


def test_status_needs_the_minimum_and_a_range_clear_of_zero():
    assert oq.status(None, 0, 10) == "early"
    assert oq.status({"m": .05, "lo": .01, "hi": .09}, 5, 10) == "early"
    assert oq.status({"m": .05, "lo": .01, "hi": .09}, 20, 10) == "holding"
    assert oq.status({"m": -.05, "lo": -.09, "hi": -.01}, 20, 10) == "failing"
    assert oq.status({"m": .01, "lo": -.03, "hi": .05}, 20, 10) == "unclear"
    assert oq.status({"m": .01, "lo": None, "hi": None}, 20, 10) == "early"


def test_combo_incentive_eligibility_and_estimate():
    from bot import combo_incentive as ci
    assert ci.eligible("KXNBAPTS-26DEC04PHIATL-PHITMAXEY0-15") and ci.eligible("KXNBA1HSPREAD-26DEC03CLECHI-CHI11")
    assert not ci.eligible("KXNBAGAME-26DEC04PHIATL-PHI") and not ci.eligible("KXNBASPREAD-26DEC04PHIATL-PHI5")
    assert not ci.eligible("KXNBATOTAL-26DEC04PHIATL-220") and ci.eligible("KXNBATEAMTOTAL-26DEC04PHIATL-PHI110")
    import json
    legs = [{"ticker": "KXNBAPTS-X-A-15"}, {"ticker": "KXNBAGAME-X-A"}]
    e = ci.estimate([{"legs": json.dumps(legs), "fill_price": .5, "fill_count": 100, "ts": 0}], {"KXNBAPTS-X-A-15": 50}, 2.0, 1)
    pool = 100 * .07 * .25 * .25 * .5          # fee x CLIFF x half the legs eligible
    assert abs(e["pool_sampled"] - pool) < 1e-9 and abs(e["top"][0]["per_contract"] - 2 * pool / 50) < 1e-9


def test_leg_edge_registration_needs_every_leg_underpriced_and_ev_after_fee():
    import json
    from bot import combo_watch as cw
    legs = [{"ticker": "A", "side": "yes", "yes_bid": .48, "yes_ask": .50, "sharp_p_yes": .55},
            {"ticker": "B", "side": "no", "yes_bid": .38, "yes_ask": .40, "sharp_p_yes": .35}]   # no side: Kalshi mid .61, sharp .65
    r = {"ts": cw.REG3_TS + 1, "same_game": 0, "n_legs": 2, "sharp_legs": 2, "indep_sharp": .55 * .65, "legs": json.dumps(legs), "fill_price": .31}
    assert cw.registered_leg_edge(r)
    assert not cw.registered_leg_edge({**r, "ts": cw.REG3_TS - 1})                       # before registration
    assert not cw.registered_leg_edge({**r, "same_game": 1})
    assert not cw.registered_leg_edge({**r, "fill_price": .355})                         # +EV before the fee, not after
    bad = [dict(legs[0]), {**legs[1], "sharp_p_yes": .41}]                                # leg B not underpriced
    assert not cw.registered_leg_edge({**r, "legs": json.dumps(bad)})
    assert abs(cw.combo_fee(.5) - .0175) < 1e-12


def test_fill_leg_prices_carry_forward_and_fall_back():
    from bot import combo_watch as cw
    legs = [{"ticker": "A", "side": "yes", "yes_bid": .40, "yes_ask": .42}, {"ticker": "B", "side": "no", "yes_bid": .30, "yes_ask": .32}]
    cd = lambda t, b, a: {"end_period_ts": t, "yes_bid": {"close_dollars": str(b)}, "yes_ask": {"close_dollars": str(a)}}  # noqa: E731
    candles = {"A": [cd(940, .41, .43), cd(1020, .30, .32), cd(1080, .25, .27)], "B": []}
    fl = cw.fill_leg_prices(legs, req_ts=1000, fill_ts=1050, candles=candles)
    assert (fl[0]["b"], fl[0]["a"]) == (.30, .32) and (fl[0]["b2"], fl[0]["a2"]) == (.25, .27)   # last minute before the fill / the fill's minute
    assert (fl[1]["b"], fl[1]["a"]) == (.30, .32)                                                  # no candle: the request-time price stood
    pre, post = cw._fill_mids(legs, fl)
    assert abs(pre - .31 * .69) < 1e-9 and abs(post - .26 * .69) < 1e-9
