import json

from bot import bet_test as bt

NOW = 1000.0


def brow(**k):
    b = {"book": "kalshi_bot", "live": False, "ev": .05, "fair_p": .56, "start_ts": NOW + 7200, "event_id": "E", "league": "NBA", "event": "A @ B", "market": "m",
         "selection": "s", "odd_id": "points-X_1_NBA-game-ou-over", "bet_type": "ou", "line": 2.5, "odds": -110, "eff_decimal": 1.9,
         "liq": {"ok": True, "ref": "T", "side": "yes", "levels": [[.50, 5], [.51, 100]], "ev_usd": 40.0, "ev_worst": .53},
         "sharp_books": {"pinnacle": .56, "circa": .57}, "mkt_books": {"fanduel": .55, "draftkings": .54, "kalshi_bot": .9}, "check": {"ok": True, "flags": []},
         "opp": {"prices": {}}, "n_sharp": 2}
    b.update(k)
    return b


def test_build_uses_the_real_fill_and_fee():
    r = bt.build(brow(), NOW)
    assert .50 < r["price"] < .51 and abs(r["cost"] - (r["price"] + .07 * r["price"] * (1 - r["price"]))) < 1e-9 and abs(r["stake"] - 10) < .02
    assert (r["n_sharp"], r["n_books"], r["n_agree"], r["prop"]) == (2, 4, 4, 1)         # its own price never counts as another book
    assert r["cls"] == "0.04|1|1|1" and r["ref"] == "T"


def test_build_refuses_what_could_not_be_bet():
    assert bt.build(brow(liq={"ok": False}), NOW) is None
    assert bt.build(brow(liq=None), NOW) is None
    assert bt.build(brow(liq={**brow()["liq"], "ev_usd": .5}), NOW) is None
    assert bt.build(brow(ev=.3), NOW) is None and bt.build(brow(start_ts=NOW + 60), NOW) is None
    assert bt.build(brow(live=True, sharp_age_s=None), NOW) is None and bt.build(brow(live=True, sharp_age_s=60), NOW) is None
    assert bt.build(brow(fair_p=.515), NOW) is None                                       # the fee eats the edge at the real fill
    assert bt.build(brow(book="fanduel", ev=.01), NOW) is None                            # sportsbooks only from 2%


def bet(i=1, **k):
    r = dict(id=i, ts=float(i), phase="pregame", book="kalshi_bot", bkey=f"k{i}", event_id=f"E{i}", league="NBA", start=9e9, bet_type="ou", prop=1, ref="T", spread=.02,
             price=.50, cost=.5175, stake=10.0, avail=50.0, fair=.55, ev=.06, n_sharp=2, n_books=5, n_agree=5, check_ok=1, mk={"1": [.50, .50, 9]}, close_mid=.53,
             close_fair=.55, close_done=1, result="win")
    r.update(k)
    return r


def test_pick_takes_the_first_moment_that_passes():
    rows = [bet(1, bkey="a", ev=.01), bet(2, bkey="a", ev=.03), bet(3, bkey="a", ev=.05)]
    assert [r["id"] for r in bt.pick(rows, lambda r: True)] == [1] and [r["id"] for r in bt.pick(rows, lambda r: r["ev"] >= .02)] == [2]


def test_missed_bets_are_not_bets():
    gone, worse, none = bet(1, mk={"1": None}), bet(2, mk={"1": [.55, .56, 9]}), bet(3, mk={})
    assert bt.filled(gone) is False and bt.filled(worse) is False and bt.filled(none) is None and bt.filled(bet(4)) is True
    s = bt.stats([gone, worse, none, bet(4)])
    assert (s["n"], s["missed"], s["graded"]) == (2, 2, 2)


def test_clv_and_verdicts():
    good = [bet(i, close_mid=.56 + .002 * (i % 3)) for i in range(60)]
    s = bt.stats(good)
    assert s["verdict"] == "promising" and abs(s["clv"][0] - (.562 / .5175 - 1)) < 1e-3 and s["beat"] == 1
    assert bt.stats([bet(i, close_mid=.50 + .002 * (i % 3)) for i in range(60)])["verdict"] == "fails"
    assert bt.stats(good[:20])["verdict"] == "early"
    assert bt.stats([bet(i, close_mid=.5175 + .02 * (-1) ** i) for i in range(60)])["verdict"] == "unclear"
    assert bt.stats([bet(i, event_id="one game", close_mid=.6) for i in range(60)])["verdict"] == "early"      # one game is one opinion
    assert bt.later(bet(1, phase="live", mk={"60": [.6, .61, 1]})) == .6 and bt.later(bet(1, phase="live", mk={"60": None})) is None


def test_step_reset_and_settle(monkeypatch):
    monkeypatch.setattr(bt, "own_top", lambda *a: (.495, .50, 5.0, .01))
    t = bt.Test()
    monkeypatch.setattr(bt, "T", t)
    assert t.step([brow()], NOW, "pregame") == 1
    assert t.due[0][0] > NOW + 1e6                               # timers run from the save, not from the scan's start
    assert t.step([brow()], NOW + 60, "pregame") == 0         # once
    assert t.step([brow(sharp_books={"pinnacle": .56})], NOW + 60, "pregame") == 1                        # its class changed (one sharp book)
    assert t.step([brow(book="fanduel", liq=None, ev=.04, eff_decimal=1.9, fair_p=.56), brow(book="draftkings", liq=None, ev=.06, eff_decimal=1.93)], NOW, "pregame") == 1
    run = bt.current_run()
    rows = bt.load(run)
    assert len(rows) == 3 and [r["book"] for r in rows if not r["ref"]] == ["draftkings"]                 # the best sportsbook only
    n = bt.settle(NOW + 99999, kalshi=lambda tk: {"T": "no"}, fetch=lambda ids: [])
    assert n == 2 and {r["result"] for r in bt.load(run) if r["ref"]} == {"loss"}
    a = bt.api(None, "pregame", "bet", "all")
    assert a["counts"]["pregame"] == 2 and a["board"][0]["v"]["kalshi"]["n"] + a["board"][0]["v"]["kalshi"]["missed"] == 1 and a["split"]
    assert bt.bet(rows[0]["id"])["detail"]["sharp"]["pinnacle"] == .56
    bt.reset("second")
    assert not bt.load(bt.current_run()) and len(bt.load(run)) == 3
    json.dumps(a)


def test_no_order_code():
    src = open(bt.__file__).read()
    assert "executor" not in src and "_place_" not in src
