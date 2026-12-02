"""bot/screener_sim.py - paper +EV bets, pick'em entries and arbs."""

import json
import time

import pytest

from bot import ev_screener as es
from bot import screener_sim as sim


@pytest.fixture
def st():
    sim._settings_cache.update(ts=0.0, v=None)
    sim.ensure()
    return sim.settings(fresh=True)


def _ev_bet(**kw):
    b = {"key": "E1|points-home-game-ml-home|None|draftkings", "bet_key": "E1|points-home-game-ml-home|None",
         "event_id": "E1", "league": "NBA", "event": "A @ B", "start_ts": 10_000.0, "live": False,
         "market": "Moneyline", "selection": "B", "odd_id": "points-home-game-ml-home", "bet_type": "ml", "line": None,
         "book": "draftkings", "book_name": "DraftKings", "odds": 120.0, "decimal": 2.2, "eff_decimal": 2.2,
         "fair_p": 0.48, "ev": 0.056, "kelly": 0.05, "n_sharp": 3, "updated_ts": 990.0, "stale": False,
         "first_seen_ts": 900.0, "sharp_age_s": 10.0, "opp": {"selection": "A", "fair_p": 0.52, "prices": {}}}
    b.update(kw)
    return b


def _pick(book="underdog", event="E1", p=0.6, mult=3.5 ** .5, side_key=None, start=10_000.0):
    return {"kind": "pickem", "phase": "pregame", "score": 90, "ev": p * mult - 1, "fair_p": p, "mult": mult,
            "side_key": side_key or f"{event}|pts-X-game-ou-over|{book}", "event_id": event, "odd_id": "pts-X-game-ou-over",
            "line": 10.5, "book": book, "selection": "X Over 10.5", "league": "NBA", "event": "A @ B", "start_ts": start}


def test_score_rewards_sharp_count_freshness_and_persistence():
    good = sim.placeable_score(0.04, 3, 30, 120, -110, False, False)
    assert good == 100.0
    assert sim.placeable_score(0.04, 1, 30, 120, -110, False, False) < good
    assert sim.placeable_score(0.04, 3, 900, 120, -110, False, False) < good
    assert sim.placeable_score(0.04, 3, 30, 10, -110, False, False) < good
    assert sim.placeable_score(0.30, 3, 30, 120, -110, False, False) < 20
    assert sim.placeable_score(0.04, 3, 30, 120, 900, False, False) < good
    assert sim.placeable_score(0.04, 3, 30, 120, -110, True, False) == 0


def test_live_score_wants_two_fast_polls_and_a_fresh_price():
    assert sim.placeable_score(0.04, 3, 5, 6, -110, False, True) == 100
    assert sim.placeable_score(0.04, 3, 5, 0, -110, False, True) < 100
    assert sim.placeable_score(0.04, 3, 90, 6, -110, False, True) < 100


def test_live_bet_on_old_sharp_quotes_scores_zero(st):
    c = sim.candidates({"bets": [_ev_bet(live=True, sharp_age_s=900.0)]}, 1000.0, st)
    assert c[0]["score"] == 0
    c = sim.candidates({"bets": [_ev_bet(live=True, sharp_age_s=15.0, updated_ts=998.0, first_seen_ts=990.0)]}, 1000.0, st)
    assert c[0]["score"] == 100


def test_candidates_select_once_per_side_per_book_and_skip_non_us_books(st):
    now = 1000.0
    state = {"bets": [_ev_bet(), _ev_bet(key="x2"),
                      _ev_bet(book="fanduel", book_name="FanDuel", key="x3"),
                      _ev_bet(book="novig", key="x4"),            # 21+: kept (Michael: "u dont need to remove them")
                      _ev_bet(book="1xbet", key="x5")]}           # not US
    c = sim.candidates(state, now, st)
    assert {x["book"] for x in c} == {"draftkings", "fanduel", "novig"}
    picked = sim.select(c, now, set(), st)
    assert sorted(p["book"] for p in picked) == ["draftkings", "fanduel", "novig"]
    assert not sim.book_allowed("novig", "california")
    assert sim.book_allowed("fanduelpredicts", "california")
    assert sim.select(c, now, {p["side_key"] for p in picked}, st) == []


def test_ev_threshold_setting_changes_what_is_recorded(st):
    c = sim.candidates({"bets": [_ev_bet(ev=0.03)]}, 1000.0, st)
    assert len(sim.select(c, 1000.0, set(), st)) == 1
    st2 = sim.save_settings({"ev_min_ev": 0.04})
    assert sim.candidates({"bets": [_ev_bet(ev=0.03)]}, 1000.0, st2) == []
    with pytest.raises(ValueError):
        sim.save_settings({"ev_min_ev": -1})
    with pytest.raises(ValueError):
        sim.save_settings({"nope": 1})
    sim.save_settings({"ev_min_ev": 0.02})


def test_select_skips_pregame_too_close_to_start(st):
    c = sim.candidates({"bets": [_ev_bet(start_ts=1060.0)]}, 1000.0, st)
    assert sim.select(c, 1000.0, set(), st) == []


def test_pickem_side_uses_real_multiplier_and_hides_unknown_payout_favourites(st):
    ud = {"p_over": 0.6, "has_over": True, "has_under": True, "mult_over": 0.8 * 3.5 ** .5, "mult_under": 1.1 * 3.5 ** .5,
          "source": "underdog_board", "book": "underdog"}
    s = sim.pickem_side(ud, st)
    assert s["side"] == "over" and s["be"] == 1.0     # Underdog: each pick pays its own price
    assert sim.pickem_side({"p_over": 0.65, "has_over": True, "has_under": True, "source": "sportsgameodds",
                            "book": "prizepicks"}, st) is None


def test_unknown_payout_pickem_scores_lower(st):
    row = {"p_over": 0.56, "has_over": True, "has_under": True, "source": "sportsgameodds", "book": "sleeper",
           "n_sharp": 3, "updated_ts": 990.0, "first_seen_ts": 900.0, "stale": False, "live": False, "odd_id": "p-X-game-ou-over",
           "key": "k", "event_id": "E1", "league": "NBA", "event": "A @ B", "market": "m", "line": 10.5, "book_name": "Sleeper"}
    assert sim.candidates({"pickem": [row]}, 1000.0, st) == []          # 56% < 57.7% break-even of a 3x 2-pick
    # a lopsided line (> 55%) at an app whose payout we can't see is skipped:
    # on Underdog's real board most such picks pay a reduced multiplier
    assert sim.candidates({"pickem": [{**row, "p_over": 0.59}]}, 1000.0, st) == []
    st4 = {**st, "pk_payouts": {**st["pk_payouts"], "sleeper": {"2": 3.5}}}   # needs 53.5%
    (c,) = sim.candidates({"pickem": [{**row, "p_over": 0.55}]}, 1000.0, st4)
    assert c["score"] == 100 * sim.UNKNOWN_PAYOUT_FACTOR
    (u,) = sim.candidates({"pickem": [{**row, "p_over": 0.56, "source": "underdog_board", "book": "underdog",
                                       "mult_over": 3.5 ** .5, "mult_under": 3.5 ** .5}]}, 1000.0, st)
    assert u["score"] == 100


def test_build_slips_distinct_games_each_pick_once_and_entry_threshold(st):
    picks = [_pick(event="E1", p=0.62), _pick(event="E1", p=0.61, side_key="E1|other|underdog"),
             _pick(event="E2", p=0.6), _pick(event="E3", p=0.59), _pick(event="E4", p=0.58)]
    st = {**st, "pk_sizes": [2]}
    slips = sim.build_slips(picks, set(), st, 1000.0)
    assert slips
    for s in slips:
        assert len({lg["event_id"] for lg in s["legs"]}) == 2
        assert abs(s["ev"] - (3.5 * s["prob"] - 1)) < 1e-12
    used = [lg["side_key"] for s in slips for lg in s["legs"]]
    assert len(used) == len(set(used))
    assert sim.build_slips(picks, set(), {**st, "pk_min_entry_ev": 0.5}, 1000.0) == []
    again = sim.build_slips(picks, set(used), st, 1000.0)
    assert all(lg["side_key"] not in used for s in again for lg in s["legs"])


def test_slip_result_like_the_app():
    table = {"2": 3.5, "3": 6.5}
    slip = {"stake": 10.0, "n": 3, "payout": 6.5, "legs": [{"mult": 1.0}, {"mult": 1.1}, {"mult": 0.9}]}
    assert sim.slip_result(slip, ["win", None, "loss"], table) == ("loss", -10.0)
    assert sim.slip_result(slip, ["win", None, "win"], table) == (None, None)
    r, p = sim.slip_result(slip, ["win", "win", "win"], table)
    assert r == "win" and abs(p - 10 * (6.5 * 0.99 - 1)) < 1e-9
    r, p = sim.slip_result(slip, ["win", "void", "win"], table)      # drops to a 2-pick
    assert r == "win" and abs(p - 10 * (3.5 * 0.9 - 1)) < 1e-9
    assert sim.slip_result(slip, ["win", "void", "void"], table) == ("refund", 0.0)


def test_arb_pnl_locks_profit_and_refunds_pushes():
    arb = {"stake": 100.0, "legs_json": json.dumps([{"share": 0.5, "eff_decimal": 2.06}, {"share": 0.5, "eff_decimal": 2.06}])}
    assert abs(sim.arb_pnl(arb, ["win", "loss"]) - 3.0) < 1e-9
    assert abs(sim.arb_pnl(arb, ["loss", "win"]) - 3.0) < 1e-9
    assert abs(sim.arb_pnl(arb, ["push", "push"])) < 1e-9
    assert sim.arb_pnl(arb, ["win", None]) is None


def _event(odds, finalized=True, cancelled=False):
    return {"eventID": "E1", "status": {"finalized": finalized, "ended": finalized, "cancelled": cancelled}, "odds": odds}


ML = {"points-home-game-ml-home": {"score": 111, "opposingOddID": "points-away-game-ml-away"},
      "points-away-game-ml-away": {"score": 104, "opposingOddID": "points-home-game-ml-home"}}


def test_grade_every_bet_type():
    assert sim.grade({"odd_id": "points-home-game-ml-home", "bet_type": "ml", "line": None}, _event(ML))[0] == "win"
    assert sim.grade({"odd_id": "points-away-game-ml-away", "bet_type": "ml", "line": None}, _event(ML))[0] == "loss"
    sp = {"points-away-game-sp-away": {"score": 104, "opposingOddID": "points-home-game-sp-home"},
          "points-home-game-sp-home": {"score": 111, "opposingOddID": "points-away-game-sp-away"}}
    assert sim.grade({"odd_id": "points-away-game-sp-away", "bet_type": "sp", "line": 7.5}, _event(sp))[0] == "win"
    assert sim.grade({"odd_id": "points-away-game-sp-away", "bet_type": "sp", "line": 7.0}, _event(sp))[0] == "push"
    assert sim.grade({"odd_id": "points-home-game-sp-home", "bet_type": "sp", "line": -7.5}, _event(sp))[0] == "loss"
    ou = {"assists-X_1_NBA-game-ou-over": {"score": 3}, "assists-X_1_NBA-game-ou-under": {"score": 3}}
    assert sim.grade({"odd_id": "assists-X_1_NBA-game-ou-over", "bet_type": "ou", "line": 3.5}, _event(ou))[0] == "loss"
    assert sim.grade({"odd_id": "assists-X_1_NBA-game-ou-under", "bet_type": "ou", "line": 3.5}, _event(ou))[0] == "win"
    assert sim.grade({"odd_id": "points-all-game-eo-even", "bet_type": "eo", "line": None},
                     _event({"points-all-game-eo-even": {"score": 228}}))[0] == "win"
    assert sim.grade({"odd_id": "points-home-1q-yn-no", "bet_type": "yn", "line": None},
                     _event({"points-home-1q-yn-no": {"score": 0}}))[0] == "win"


def test_grade_voids_and_waits():
    b = {"odd_id": "pts-X_1_NBA-game-ou-over", "bet_type": "ou", "line": 10.5}
    assert sim.grade(b, _event({"pts-X_1_NBA-game-ou-over": {"cancelled": True}}))[0] == "void"
    assert sim.grade(b, _event({"pts-X_1_NBA-game-ou-over": {}}))[0] == "void"
    assert sim.grade(b, _event({"pts-X_1_NBA-game-ou-over": {"score": 12}}, finalized=False)) == (None, None)


def test_live_markouts_start_seconds_after_the_bet_and_never_backfill():
    bet = {"placed_ts": 0.0, "phase": "live"}
    assert sim.due_slot(bet, set(), 3) is None
    assert sim.due_slot(bet, set(), 6) == 5
    assert sim.due_slot(bet, {5}, 11) == 10
    assert sim.due_slot(bet, {5, 10}, 31) == 30            # 20 was missed: skipped, not filled with a later price
    assert sim.due_slot({"placed_ts": 0.0, "phase": "pregame"}, set(), 65) == 60


def test_end_to_end_pregame_record_track_close_settle(monkeypatch, st):
    now = 1000.0
    state = {"bets": [_ev_bet()], "pickem": [], "arbs": []}
    sim.SIM.last_settle = now
    events = [{"eventID": "E1", "odds": {}}]
    monkeypatch.setattr(sim.es, "fair_by_bet_key", lambda evs: {"E1|points-home-game-ml-home|None": 0.51})
    sim.SIM.step(state, events, now)
    rows = sim.db._acct_select("SELECT * FROM sim_bets")
    assert len(rows) == 1 and rows[0]["phase"] == "pregame" and rows[0]["close_fair_p"] == 0.51
    sim.SIM.step(state, events, now + 65)
    assert len(sim.db._acct_select("SELECT * FROM sim_bets")) == 1
    assert [m["offset_s"] for m in sim.db._acct_select("SELECT * FROM sim_marks")] == [60]
    assert sim.settle(now=20_000.0, fetch=lambda ids: [_event(ML)]) == 1
    r = sim.db._acct_select("SELECT * FROM sim_bets")[0]
    assert r["result"] == "win" and abs(r["pnl"] - 10 * 1.2) < 1e-9
    b = sim.api_data(days=3650, now=20_000.0)["bets"][0]
    assert not b["closed"] and b["clv_ev"] is None        # its last reading was hours before the start: not a closing price
    with sim.db.get_conn() as c:
        c.execute("UPDATE sim_bets SET close_ts = start_ts - 60")
    d = sim.api_data(days=3650, now=20_000.0)
    b = d["bets"][0]
    assert b["closed"] and abs(b["clv_ev"] - (0.51 * 2.2 - 1)) < 1e-9 and b["opp"]["selection"] == "A"


def test_live_step_records_and_takes_markouts(monkeypatch, st):
    fair = {"v": 0.50}
    monkeypatch.setattr(sim.es, "scan_event", lambda ev, now=None: ([_ev_bet(live=True, odds=110.0, eff_decimal=2.1,
                                                                              updated_ts=now - 1, sharp_age_s=5.0,
                                                                              fair_p=0.5, ev=0.05)], 1))
    monkeypatch.setattr(sim.es, "scan_arbs", lambda ev, now=None: [])
    monkeypatch.setattr(sim.es, "fair_by_bet_key", lambda evs: {"E1|points-home-game-ml-home|None": fair["v"]})
    sim_ = sim.Sim()
    ev = [{"eventID": "E1", "odds": {}}]
    sim_.live_step(now=1000.0, events=ev)                  # first sighting: not held yet
    assert sim.db._acct_select("SELECT * FROM sim_bets") == []
    sim_.live_step(now=1006.0, events=ev)                  # held 6 s -> recorded
    assert len(sim.db._acct_select("SELECT * FROM sim_bets WHERE phase='live'")) == 1
    fair["v"] = 0.53
    sim_.live_step(now=1012.0, events=ev)
    d = sim.api_data(days=3650, now=1013.0)
    assert abs(d["bets"][0]["markouts"][5] - 0.03) < 1e-9


def test_scan_event_carries_the_other_side():
    from bot import ev_screener as es
    bets = []
    for ev in es.demo_events(1000.0, seed=3):
        bets += es.scan_event(ev, now=1000.0)[0]
    assert bets
    b = bets[0]
    assert abs(b["opp"]["fair_p"] - (1 - b["fair_p"])) < 1e-12 and b["opp"]["selection"] != b["selection"]


def test_live_one_fresh_pinnacle_price_is_enough(st):
    b = _ev_bet(live=True, n_sharp=1, sharp_books={"pinnacle": 0.48}, updated_ts=950.0, first_seen_ts=990.0)
    assert sim.candidates({"bets": [b]}, 1000.0, st)[0]["score"] == 80
    b2 = {**b, "sharp_books": {"circa": 0.48}}
    assert sim.candidates({"bets": [b2]}, 1000.0, st)[0]["score"] < 60


def _arb(books=("betmgm", "fanduel"), upd=995.0, live=True, swap=False):
    legs = [{"book": books[0], "book_name": books[0], "odds": 110, "eff_decimal": 2.1, "share": 0.5, "selection": "A",
             "odd_id": "points-home-game-ml-home", "line": None, "updated_ts": upd},
            {"book": books[1], "book_name": books[1], "odds": 110, "eff_decimal": 2.1, "share": 0.5, "selection": "B",
             "odd_id": "points-away-game-ml-away", "line": None, "updated_ts": upd}]
    if swap:
        legs = legs[::-1]
    return {"key": f"E1|{legs[0]['odd_id']}|None|{legs[0]['book']}|{legs[1]['book']}", "event_id": "E1", "league": "NBA",
            "event": "A @ B", "start_ts": 900.0, "live": live, "market": "Moneyline", "bet_type": "ml", "line": None,
            "profit": 0.05, "legs": legs, "books": [lg["book"] for lg in legs], "first_seen_ts": 980.0, "stale": False}


def test_live_arbs_need_fresh_legs_and_swapped_duplicates_merge(st):
    assert sim.arb_candidates([_arb(upd=900.0)], 1000.0, st, "live") == []          # a leg 100 s old: probably frozen
    a, b = sim.arb_candidates([_arb(), _arb(swap=True)], 1000.0, st, "live")
    assert a["canon_key"] == b["canon_key"]
    assert sim.record_arbs([a, b], 1000.0, st) == 1
    st_ca = {**st, "arb_books": "california"}
    assert sim.arb_candidates([_arb(books=("novig", "fanduel"))], 1000.0, st_ca, "live") == []


def test_one_arb_per_market_every_two_minutes(st):
    recent = {}
    a = sim.arb_candidates([_arb()], 1000.0, st, "live")
    b = sim.arb_candidates([_arb(books=("caesars", "fanduel"))], 1000.0, st, "live")
    assert len(sim.throttle_arbs(a + b, recent, 1000.0)) == 1
    assert sim.throttle_arbs(b, recent, 1060.0) == []
    assert len(sim.throttle_arbs(b, recent, 1130.0)) == 1


def _fair_line(live=False):
    return {"key": "E1|points-home-game-ml-home|None", "event_id": "E1", "league": "NFL", "event": "A @ B",
            "start_ts": 5000.0, "live": live, "market": "Moneyline", "bet_type": "ml",
            "a": {"odd_id": "points-home-game-ml-home", "line": None, "selection": "B", "fair_p": 0.55,
                  "bet_key": "E1|points-home-game-ml-home|None"},
            "b": {"odd_id": "points-away-game-ml-away", "line": None, "selection": "A", "fair_p": 0.45,
                  "bet_key": "E1|points-away-game-ml-away|None"}, "n_sharp": 2}


def test_fanduel_predicts_flat_fee_and_manual_record(st):
    # 50 cents + 2 cent fee: you pay 52 cents for $1
    assert es.eff_decimal("fanduelpredicts", 2.0) == pytest.approx(1 / 0.52)
    assert es.price_to_american(0.5) == pytest.approx(-100)
    assert es.price_to_american(0.25) == pytest.approx(300)
    with pytest.raises(ValueError):
        es.price_to_american(1.0)
    out = sim.record_manual(_fair_line(), "a", 0.50, now=1000.0, st=st)
    assert out["recorded"] and out["ev"] == pytest.approx(0.55 / 0.52 - 1)
    assert sim.record_manual(_fair_line(), "a", 0.50, now=1001.0, st=st)["recorded"] is False   # same price twice
    assert sim.record_manual(_fair_line(), "b", 0.40, now=1002.0, st=st)["recorded"]
    rows = {r["selection"]: r for r in sim.api_data(now=1003.0)["bets"]}
    assert rows["B"]["book"] == "fanduelpredicts" and rows["B"]["region"] == "california"
    assert rows["A"]["opp"]["selection"] == "B" and rows["A"]["fair_p"] == pytest.approx(0.45)
    with pytest.raises(ValueError):
        sim.record_manual(_fair_line(), "c", 0.5, st=st)


def test_fair_lines_lists_game_lines_both_sides_and_skips_player_props():
    def q(odds, line=None, book="pinnacle"):
        d = {"odds": str(odds), "available": True}
        if line is not None:
            d["overUnder"] = str(line)
        return {book: d}
    ev = {"eventID": "E1", "leagueID": "NFL", "status": {"startsAt": "2026-12-01T18:00:00Z"},
          "teams": {"home": {"names": {"long": "Home"}}, "away": {"names": {"long": "Away"}}},
          "odds": {"points-home-game-ml-home": {"byBookmaker": {**q(-150), **q(-140, book="circa"), "kalshi": {"odds": "-160"}}},
                   "points-away-game-ml-away": {"byBookmaker": {**q(130), **q(120, book="circa")}},
                   "points-all-game-ou-over": {"byBookmaker": q(-110, 45.5)},
                   "points-all-game-ou-under": {"byBookmaker": q(-110, 45.5)},
                   "passing_yards-PLAYER_1_NFL-game-ou-over": {"byBookmaker": q(-110, 250.5)},
                   "passing_yards-PLAYER_1_NFL-game-ou-under": {"byBookmaker": q(-110, 250.5)}}}
    rows = es.fair_lines([ev], sharp_books=["pinnacle", "circa"])
    assert len(rows) == 2                                   # moneyline + total, no player prop
    ml = next(r for r in rows if r["bet_type"] == "ml")
    assert ml["a"]["fair_p"] + ml["b"]["fair_p"] == pytest.approx(1.0)
    assert ml["n_sharp"] == 2 and ml["a"]["fair_p"] > 0.5
    side_home = ml["a"] if ml["a"]["odd_id"].endswith("home") else ml["b"]
    assert side_home["selection"] == "Home"
    tot = next(r for r in rows if r["bet_type"] == "ou")
    assert tot["a"]["line"] == 45.5 and tot["a"]["fair_p"] == pytest.approx(0.5)


def _evc(**kw):
    c = {"kind": "ev", "book": "kalshi", "odds": 150.0, "eff_decimal": 2.4, "ev": 0.08, "fair_p": 0.45}
    c.update(kw)
    return c


def test_exchange_bet_is_sized_to_the_order_book():
    from bot import screener_sim as ss
    liq = {"ok": True, "best": 0.40, "ev_usd": 4.0, "ev_worst": 0.41, "levels": [[0.40, 5], [0.41, 5], [0.60, 50]]}
    z = ss.size_for_liquidity(_evc(liq=liq), 10.0)
    assert z["liq_status"] == "partial" and abs(z["stake"] - 4.0) < 1e-9 and z["req_stake"] == 10.0
    assert 0.40 <= 1 / (1 + (z["odds"] / 100 if z["odds"] > 0 else 100 / -z["odds"])) <= 0.41   # avg fill price
    full = ss.size_for_liquidity(_evc(liq={**liq, "ev_usd": 50.0, "levels": [[0.40, 100]], "ev_worst": 0.40}), 10.0)
    assert full["liq_status"] == "full" and abs(full["stake"] - 10.0) < 1e-9


def test_exchange_bet_skipped_when_price_gone_or_too_thin_and_unknown_is_marked():
    from bot import screener_sim as ss
    assert ss.size_for_liquidity(_evc(liq={"ok": True, "moved": True}), 10) is None
    assert ss.size_for_liquidity(_evc(liq={"ok": True, "empty": True}), 10) is None
    assert ss.size_for_liquidity(_evc(liq={"ok": True, "ev_usd": 0.5, "levels": [[0.4, 1]]}), 10) is None
    assert ss.size_for_liquidity(_evc(liq={"ok": False, "reason": "no_market_id"}), 10)["liq_status"] == "unknown"
    assert ss.size_for_liquidity(_evc(book="draftkings"), 10)["liq_status"] is None       # not an exchange


def test_arb_stake_capped_by_the_thinnest_exchange_leg():
    from bot import screener_sim as ss
    a = {"legs": [{"share": 0.5, "liq": {"ok": True, "at_usd": 20.0}}, {"share": 0.5}]}
    assert ss.arb_stake_for_liquidity(a, 100.0) == (40.0, "partial")
    assert ss.arb_stake_for_liquidity({"legs": [{"share": 0.5, "liq": {"ok": True, "moved": True}}]}, 100.0) is None
    assert ss.arb_stake_for_liquidity({"legs": [{"share": 0.5}, {"share": 0.5}]}, 100.0) == (100.0, None)


# --- your book's move with its margin removed (2026-11-28) ---------------------

def test_no_vig_removes_the_books_margin():
    assert sim.no_vig(-110, -110) == pytest.approx(0.5)
    assert sim.no_vig(-110, None) is None
    # a margin change with no real move: posted price moves, no-vig stays put
    assert sim.no_vig(-115, -115) == pytest.approx(0.5)


def test_other_side_odds_matches_the_line():
    ev = {"eventID": "E", "odds": {"points-home-game-sp-home": {"opposingOddID": "points-away-game-sp-away"}}}
    prices = {"E|points-away-game-sp-away": {"dk": (-105, 3.5)}}
    by_id = {"E": ev}
    assert sim.other_side_odds(by_id, prices, "E", "points-home-game-sp-home", "dk", -3.5) == -105
    assert sim.other_side_odds(by_id, prices, "E", "points-home-game-sp-home", "dk", -4.5) is None
    assert sim.other_side_odds(by_id, prices, "E", "points-home-game-sp-home", "fd", -3.5) is None


def test_day_ranges_are_local_calendar_days():
    from bot import screener_sim as ss
    # California (UTC-8 in November): Nov 28 local = Nov 28 08:00 UTC .. Nov 29 08:00 UTC
    (a, b), = ss._day_ranges(["2026-11-28"], 480)
    assert time.strftime("%Y-%m-%d %H:%M", time.gmtime(a)) == "2026-11-28 08:00" and b - a == 86400
    assert ss._local_day(a, 480) == "2026-11-28" and ss._local_day(a - 1, 480) == "2026-11-27"
    assert ss._day_ranges(["bad"], 0) == []


def test_strict_liquidity_skips_unread_exchange_books():
    c = {"book": "kalshi", "odds": 100, "eff_decimal": 1.95, "ev": 0.05, "fair_p": 0.54,
         "liq": {"ok": False, "reason": "no_market_id"}}
    assert sim.size_for_liquidity(c, 10.0, require=True) is None
    assert sim.size_for_liquidity(c, 10.0)["liq_status"] == "unknown"
    assert sim.size_for_liquidity({**c, "book": "novig", "liq": None}, 10.0, require=True) is None
    assert sim.size_for_liquidity({**c, "book": "fliff", "liq": None}, 10.0, require=True)["stake"] == 10.0
    arb = {"legs": [{"book": "kalshi", "share": 0.5, "liq": {"ok": False}}, {"book": "fliff", "share": 0.5}]}
    assert sim.arb_stake_for_liquidity(arb, 20.0, require=True) is None
    assert "polymarket" not in sim.CALIFORNIA and "polymarket_bot" in sim.CALIFORNIA


# --- runs (2026-11-30): start a fresh simulation, keep the old one whole -------------

def _record_one(st, now, **kw):
    c = sim.candidates({"bets": [_ev_bet(updated_ts=now - 5, first_seen_ts=now - 100, start_ts=now + 9000, **kw)]}, now, st)
    return sim.record(sim.select(c, now, sim._existing_side_keys(), st), now, st)


def test_new_run_starts_empty_keeps_the_old_one_and_can_record_the_same_bet_again(st):
    assert _record_one(st, 1000.0) == 1
    assert _record_one(st, 1010.0) == 0                 # once per run
    r = sim.new_run("Fresh", now=2000.0)
    assert r == {"id": 2, "ended": 1}
    assert sim.api_data(now=2001.0)["bets"] == []
    old = sim.api_data(days=0.0001, now=99_999_999.0, run=1)      # a finished run ignores the period
    assert [b["side_key"] for b in old["bets"]] == ["E1|points-home-game-ml-home|draftkings"]
    assert _record_one(st, 2100.0) == 1                 # same bet, new run
    assert _record_one(st, 2110.0) == 0
    assert len(sim.api_data(days=3650, now=2200.0)["bets"]) == 1
    assert len(sim.api_data(now=2200.0, run=1)["bets"]) == 1
    assert [(x["id"], x["bets"]) for x in sim.list_runs()] == [(2, 1), (1, 1)]
    assert sum(x[6] for x in sim.daily_counts(0, 1)) == 1


def test_an_old_run_with_no_bets_cannot_be_replaced_and_runs_can_be_renamed(st):
    with pytest.raises(ValueError):
        sim.new_run(now=5.0)
    sim.rename_run(1, "  Old  ")
    assert sim.list_runs()[0]["name"] == "Old"
    with pytest.raises(ValueError):
        sim.rename_run(9, "x")


def test_bet_placed_before_the_new_run_stays_in_the_old_one(st):
    _record_one(st, 1000.0)
    sim.new_run(now=2000.0)
    _record_one(st, 1500.0, event_id="E2", key="E2|k")  # e.g. a bot bet imported late
    assert len(sim.api_data(now=2001.0, run=1)["bets"]) == 2


def test_an_old_runs_open_arb_is_still_followed_on_the_board(st):
    with sim.db.get_conn() as conn:
        conn.execute("INSERT INTO sim_arbs (placed_ts, arb_key, phase, event_id, profit, stake, legs_json)"
                     " VALUES (1000, 'E1|x@None@a|y@None@b', 'live', 'E1', .02, 100, '[]')")
    sim.new_run(now=2000.0)
    a = {"key": "k", "event_id": "E1", "profit": .03,
         "legs": [{"odd_id": "x", "line": None, "book": "a"}, {"odd_id": "y", "line": None, "book": "b"}]}
    sim.track_arbs([a], {"E1"}, 2100.0)
    row = sim.db._acct_select("SELECT * FROM sim_arbs")[0]
    assert row["gone_ts"] is None and row["last_profit"] == .03


def test_every_exchange_experiment_records_all_apart_from_the_main_run(st):
    liq = {"ok": True, "best": .45, "ev_usd": 500.0, "ev_worst": .47, "levels": [[.45, 1000.0]]}
    b = {"book": "kalshi_bot", "event_id": "e", "odd_id": "points-home-game-ml-home", "bet_key": "e|k", "league": "NBA",
         "event": "A @ B", "market": "Moneyline", "selection": "B", "bet_type": "ml", "line": None, "odds": 122.0,
         "eff_decimal": 2.1, "fair_p": .48, "ev": .008, "n_sharp": 1, "live": False, "liq": liq,
         "check": {"ok": False, "flags": ["x"]}, "start_ts": 1e12}
    c = sim.all_candidates([b, dict(b, book="fanduel"), dict(b, ev=.5), dict(b, ev=-.01), dict(b, liq=None)], 1000.0, "pregame")
    assert len(c) == 1 and c[0]["source"] == "check failed"
    main = sim.current_run()
    assert sim.record_all([b], 1000.0, "pregame", st) == 1
    assert sim.record_all([b], 1001.0, "pregame", st) == 0          # once
    run = sim.all_run()
    assert run != main and sim.current_run() == main                # the main run is untouched
    d = sim.api_data(run=run, now=1002.0)
    assert len(d["bets"]) == 1 and not d["bets"][0]["side_key"].startswith("all~")
    assert sim.api_data(now=1002.0)["bets"] == []
    assert next(r for r in d["runs"] if r["id"] == run)["side"] == 1
