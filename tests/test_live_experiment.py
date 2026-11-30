import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import live_experiment as L  # noqa: E402


def _r(**k):
    return dict({"run_id": 1, "phase": "live", "bet_key": "a", "event_id": "g", "book": "fanduel", "ev": .03, "odds": 110,
                 "stake": 10.0, "eff_decimal": 2.1, "result": "win", "pnl": 11.0, "mk": {}}, **k)


def test_best_only_picks_by_ev_not_by_result():
    got = L.best_only([_r(ev=.03, pnl=11.0), _r(ev=.05, result="loss", pnl=-10.0)])
    assert [g["pnl"] for g in got] == [-10.0]


def test_wait_rule_uses_the_later_price_and_skips_vanished_ones():
    later = {30: {"fair_p": .55, "book_odds": 100}}
    got = L.wait_rule([_r(mk=later)], 30, .04)
    assert got[0]["pnl"] == 10.0 and abs(got[0]["ev"] - .10) < 1e-9       # +100, not the +110 first seen
    assert L.wait_rule([_r(mk={30: {"fair_p": .55, "book_odds": None}})], 30, .02) == []
    assert L.wait_rule([_r(mk={30: {"fair_p": .50, "book_odds": 100}})], 30, .02) == []
    assert L.wait_rule([_r(mk=later)], 60, .02) == []


def test_same_game_bets_count_as_one_for_luck():
    many = [_r(bet_key=str(i)) for i in range(100)]
    assert abs(L.stats(many)["z0"]) <= 1.0001          # one game: never more than one sigma
