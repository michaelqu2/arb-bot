import pytest

from bot import devig, ev_screener as s
from bot import ev_screener as es

NOW = 1_800_000_000.0


def _q(odds, **kw):
    return {"odds": f"{odds:+d}", **kw}


def _event(books_a, books_b, a_id="points-home-game-ml-home", b_id="points-away-game-ml-away", **extra):
    return {"eventID": "E1", "leagueID": "NFL", "status": {"startsAt": "2027-01-01T18:00:00Z"},
            "teams": {"home": {"names": {"long": "Chiefs"}}, "away": {"names": {"long": "Bills"}}},
            "odds": {a_id: {"byBookmaker": books_a, **extra.get("a", {})},
                     b_id: {"byBookmaker": books_b, **extra.get("b", {})}}}


def test_finds_soft_book_above_the_sharp_fair_price():
    ev = _event({"pinnacle": _q(-110), "draftkings": _q(+110)}, {"pinnacle": _q(-110), "draftkings": _q(-130)})
    bets, compared = s.scan_event(ev, sharp_books=["pinnacle"], now=NOW)
    assert compared == 2          # draftkings both sides (pinnacle has no other sharp to judge it)
    [b] = bets
    assert b["book"] == "draftkings" and b["selection"] == "Chiefs" and b["market"] == "Moneyline"
    assert abs(b["fair_p"] - 0.5) < 1e-9 and abs(b["ev"] - 0.05) < 1e-9
    assert abs(b["kelly"] - 0.05 / 1.1) < 1e-9     # EV / (decimal - 1)


def test_fair_price_uses_power_devig_and_weights():
    ev = _event({"pinnacle": _q(-150), "circa": _q(-120), "fanduel": _q(+100)},
                {"pinnacle": _q(+130), "circa": _q(+100), "fanduel": _q(-120)})
    bets, _ = s.scan_event(ev, sharp_books=["pinnacle", "circa"], now=NOW, weights={"pinnacle": 3, "circa": 1})
    pin = devig.power_two_way(1 / s.american_to_decimal(-150), 1 / s.american_to_decimal(130))
    cir = devig.power_two_way(1 / s.american_to_decimal(-120), 1 / s.american_to_decimal(100))
    want = (3 * pin + cir) / 4
    fd = [b for b in bets if b["book"] == "fanduel" and b["selection"] == "Chiefs"][0]
    assert abs(fd["fair_p"] - want) < 1e-12


def test_a_sharp_book_is_never_judged_against_itself():
    ev = _event({"pinnacle": _q(+120), "circa": _q(-110)}, {"pinnacle": _q(-140), "circa": _q(-110)})
    bets, _ = s.scan_event(ev, sharp_books=["pinnacle", "circa"], now=NOW)
    pin = [b for b in bets if b["book"] == "pinnacle"]
    assert pin and pin[0]["sharp_books"].keys() == {"circa"}


def test_only_the_same_line_is_compared():
    a = {"pinnacle": _q(-110, overUnder="45.5"), "draftkings": _q(+120, overUnder="46.5")}
    b = {"pinnacle": _q(-110, overUnder="45.5"), "draftkings": _q(-150, overUnder="46.5")}
    ev = _event(a, b, "points-all-game-ou-over", "points-all-game-ou-under")
    assert s.scan_event(ev, sharp_books=["pinnacle"], now=NOW) == ([], 0)


def test_spread_sides_carry_opposite_lines():
    a = {"pinnacle": _q(-110, spread="-3.5"), "betmgm": _q(+105, spread="-3.5")}
    b = {"pinnacle": _q(-110, spread="3.5"), "betmgm": _q(-125, spread="3.5")}
    bets, _ = s.scan_event(_event(a, b, "points-home-game-sp-home", "points-away-game-sp-away"), sharp_books=["pinnacle"], now=NOW)
    [x] = bets
    assert x["selection"] == "Chiefs -3.5" and x["line"] == -3.5


def test_player_prop_label_and_opposing_id_fallback():
    pid = "JOSH_ALLEN_1_NFL"
    a = {"pinnacle": _q(-110, overUnder="245.5"), "fanduel": _q(+105, overUnder="245.5")}
    b = {"pinnacle": _q(-110, overUnder="245.5"), "fanduel": _q(-135, overUnder="245.5")}
    ev = _event(a, b, f"passing_yards-{pid}-game-ou-over", f"passing_yards-{pid}-game-ou-under")
    ev["players"] = {pid: {"name": "Josh Allen"}}
    [x] = s.scan_event(ev, sharp_books=["pinnacle"], now=NOW)[0]
    assert x["selection"] == "Josh Allen Over 245.5 Passing Yards"
    assert s.opposing_id("points-home-game-ml-home", {}) == "points-away-game-ml-away"
    assert s.opposing_id("points-all-game-ou-over", {}) == "points-all-game-ou-under"


def test_unavailable_and_ended_are_skipped():
    ev = _event({"pinnacle": _q(-110), "draftkings": _q(+120, available=False)}, {"pinnacle": _q(-110), "draftkings": _q(-140)})
    assert s.scan_event(ev, sharp_books=["pinnacle"], now=NOW)[0] == []
    ev2 = _event({"pinnacle": _q(-110), "draftkings": _q(+120)}, {"pinnacle": _q(-110), "draftkings": _q(-140)})
    ev2["status"]["ended"] = True
    assert s.scan_event(ev2, sharp_books=["pinnacle"], now=NOW) == ([], 0)


def test_select_push_filters_and_dedupes():
    base = {"ev": 0.04, "n_sharp": 2, "stale": False, "live": False, "book": "draftkings"}
    bets = [{**base, "key": "a"}, {**base, "key": "b", "ev": 0.01}, {**base, "key": "c", "n_sharp": 1},
            {**base, "key": "d", "book": "bovada"}, {**base, "key": "e", "stale": True}]
    got = s.select_push(bets, pushed={"x"}, min_ev=0.03, books=["draftkings"], min_sharp=2)
    assert [b["key"] for b in got] == ["a"]
    assert s.select_push(bets, pushed={"a"}, min_ev=0.03, books=["draftkings"], min_sharp=2) == []


def test_log_bet_and_closing_line_clv():
    bet = {"bet_key": "E1|points-home-game-ml-home|None", "event_id": "E1", "league": "NFL", "event": "Bills @ Chiefs",
           "start_ts": NOW + 3600, "market": "Moneyline", "selection": "Chiefs", "book": "draftkings",
           "odds": 110.0, "fair_p": 0.5}
    bid = s.log_bet(bet, stake=20, odds=None)
    assert s.update_closes({bet["bet_key"]: 0.53}, now=NOW) == 1
    assert s.update_closes({bet["bet_key"]: 0.60}, now=NOW + 7200) == 0     # after the start: not the close
    [row] = s.list_bets()
    assert row["id"] == bid and abs(row["close_fair_p"] - 0.53) < 1e-12
    assert abs(s.bet_clv(row) - (0.53 - 1 / 2.1)) < 1e-12
    s.set_result(bid, "win")
    assert s.list_bets()[0]["result"] == "win"


def test_demo_data_scans_cleanly():
    st = s.Screener().scan({"": s.demo_events(now=NOW, seed=1)}, NOW)
    assert st["events"] == 8 and st["bets"] and all(b["ev"] > 0 for b in st["bets"])


# --- sportsbook arbitrage ------------------------------------------------------------

def test_arb_found_across_two_books_with_equal_payout_stakes():
    ev = _event({"draftkings": _q(+110), "fanduel": _q(-120)}, {"draftkings": _q(-130), "fanduel": _q(+105)})
    [a] = s.scan_arbs(ev, now=NOW)
    da, db_ = s.american_to_decimal(110), s.american_to_decimal(105)
    assert abs(a["implied"] - (1 / da + 1 / db_)) < 1e-12 and a["profit"] > 0
    assert [lg["book"] for lg in a["legs"]] == ["draftkings", "fanduel"]
    # the stake shares pay the same whichever side wins
    pay = [lg["share"] * lg["decimal"] for lg in a["legs"]]
    assert abs(pay[0] - pay[1]) < 1e-12 and abs(pay[0] - (1 + a["profit"])) < 1e-12


def test_no_arb_when_the_best_prices_add_up_to_100_or_more():
    ev = _event({"draftkings": _q(-110), "fanduel": _q(-105)}, {"draftkings": _q(-110), "fanduel": _q(-115)})
    assert s.scan_arbs(ev, now=NOW) == []


def test_arb_spread_pairs_only_opposite_numbers():
    a_id, b_id = "points-home-game-sp-home", "points-away-game-sp-away"
    # +3.5 home at one book and -2.5 away at another: different numbers, not an arb (that's a middle)
    ev = _event({"draftkings": _q(+150, spread="3.5")}, {"fanduel": _q(+150, spread="-2.5")}, a_id, b_id)
    assert s.scan_arbs(ev, now=NOW) == []
    ev = _event({"draftkings": _q(+110, spread="3.5")}, {"fanduel": _q(+105, spread="-3.5")}, a_id, b_id)
    [a] = s.scan_arbs(ev, now=NOW)
    assert a["legs"][0]["line"] == 3.5 and a["legs"][1]["line"] == -3.5


def test_arb_total_pairs_the_same_number_only():
    a_id, b_id = "points-all-game-ou-over", "points-all-game-ou-under"
    ev = _event({"draftkings": _q(+110, overUnder="47.5")}, {"fanduel": _q(+110, overUnder="48.5")}, a_id, b_id)
    assert s.scan_arbs(ev, now=NOW) == []
    ev = _event({"draftkings": _q(+110, overUnder="47.5")}, {"fanduel": _q(+105, overUnder="47.5")}, a_id, b_id)
    assert len(s.scan_arbs(ev, now=NOW)) == 1


def test_select_arb_push_skips_stale_live_and_other_books():
    a = {"key": "k", "profit": 0.02, "stale": False, "live": False, "books": ["draftkings", "fanduel"]}
    assert s.select_arb_push([a], set(), 0.01, []) == [a]
    assert s.select_arb_push([a], {"k"}, 0.01, []) == []
    assert s.select_arb_push([a], set(), 0.03, []) == []
    assert s.select_arb_push([a], set(), 0.01, ["draftkings"]) == []
    assert s.select_arb_push([{**a, "stale": True}], set(), 0.01, []) == []


def test_log_arb_writes_both_legs_with_one_tag():
    ev = _event({"draftkings": _q(+110)}, {"fanduel": _q(+105)})
    [a] = s.scan_arbs(ev, now=NOW)
    ids = s.log_arb(a, [{"odds": 110, "stake": 49.4}, {"odds": "", "stake": 50.6}])
    rows = {r["id"]: r for r in s.list_bets()}
    assert rows[ids[0]]["arb_key"] == rows[ids[1]]["arb_key"] is not None
    assert rows[ids[1]]["odds"] == 105 and rows[ids[0]]["book"] == "draftkings"


def test_event_page_links_reach_bets_and_arb_legs():
    ev = _event({"pinnacle": _q(-110), "draftkings": _q(+110), "fanduel": _q(-120)},
                {"pinnacle": _q(-110), "draftkings": _q(-130), "fanduel": _q(+105)})
    ev["links"] = {"bookmakers": {"draftkings": "https://sportsbook.draftkings.com/event/1", "fanduel": "nope"}}
    bets, _ = s.scan_event(ev, sharp_books=["pinnacle"], now=NOW)
    dk = [b for b in bets if b["book"] == "draftkings"][0]
    assert dk["event_link"] == "https://sportsbook.draftkings.com/event/1"
    [a] = s.scan_arbs(ev, now=NOW)
    assert a["legs"][0]["event_link"] == "https://sportsbook.draftkings.com/event/1"
    assert a["legs"][1]["event_link"] is None          # not a URL -> ignored


def test_pickem_apps_are_never_used_as_a_price():
    ev = _event({"pinnacle": _q(-110), "underdog": _q(+100), "draftkings": _q(-105)},
                {"pinnacle": _q(-110), "underdog": _q(+100), "draftkings": _q(-115)})
    bets, _ = s.scan_event(ev, sharp_books=["pinnacle"], now=NOW)
    assert all(b["book"] != "underdog" for b in bets)
    assert s.scan_arbs(ev, now=NOW) == []     # underdog +100 / +100 would have been a fake 0% "arb" pair


def test_exchange_fees_come_off_ev_and_arbs():
    # Kalshi at +110 (p = 0.476): fee 0.07*p*(1-p) per contract
    d = s.american_to_decimal(110)
    p = 1 / d
    # (kalshi_bot = Kalshi's raw ask; SportsGameOdds' "kalshi" price already includes the fee)
    assert abs(s.eff_decimal("kalshi_bot", d) - 1 / (p + 0.07 * p * (1 - p))) < 1e-12
    assert s.eff_decimal("kalshi", d) == d
    assert s.eff_decimal("draftkings", d) == d
    ev = _event({"pinnacle": _q(-110), "kalshi_bot": _q(+110)}, {"pinnacle": _q(-110), "kalshi_bot": _q(-130)})
    [b] = s.scan_event(ev, sharp_books=["pinnacle"], now=NOW)[0]
    assert abs(b["ev"] - (0.5 * s.eff_decimal("kalshi_bot", d) - 1)) < 1e-12 and b["ev"] < 0.05
    # an arb that only exists before fees is not an arb
    ev = _event({"kalshi": _q(+102)}, {"polymarket": _q(+101)})
    assert s.scan_arbs(ev, now=NOW) == []


def test_lone_outlier_sharp_book_is_dropped_but_a_sharp_move_is_kept():
    # Pinnacle and Circa ~50%, BetOnline says 62% on its own; soft books agree with ~50%
    a = {"pinnacle": _q(-110), "circa": _q(-110), "betonline": _q(-180), "draftkings": _q(+110),
         "fanduel": _q(-110), "betmgm": _q(-108)}
    b = {"pinnacle": _q(-110), "circa": _q(-110), "betonline": _q(+150), "draftkings": _q(-130),
         "fanduel": _q(-110), "betmgm": _q(-112)}
    bets, _ = s.scan_event(_event(a, b), sharp_books=["pinnacle", "circa", "betonline"], now=NOW)
    dk = [x for x in bets if x["book"] == "draftkings" and x["selection"] == "Chiefs"][0]
    assert dk["sharp_books"].keys() == {"pinnacle", "circa"}
    assert dk["sharp_detail"]["betonline"]["used"] is False and dk["sharp_detail"]["betonline"]["reason"]
    assert abs(dk["fair_p"] - 0.5) < 1e-9
    # all sharp books moved together to ~62%: that's the edge, nobody is dropped
    a2 = {**a, "pinnacle": _q(-170), "circa": _q(-165)}
    b2 = {**b, "pinnacle": _q(+150), "circa": _q(+145)}
    bets2, _ = s.scan_event(_event(a2, b2), sharp_books=["pinnacle", "circa", "betonline"], now=NOW)
    fd = [x for x in bets2 if x["book"] == "fanduel" and x["selection"] == "Chiefs"][0]
    assert fd["sharp_books"].keys() == {"pinnacle", "circa", "betonline"}


def test_sharp_book_with_a_broken_two_way_is_dropped():
    s_ = s.sharp_check({"pinnacle": 0.5, "circa": 0.52}, {"pinnacle": 0.04, "circa": -0.03}, {})
    kept, dropped, _ = s_
    assert kept.keys() == {"pinnacle"} and "under 100%" in dropped["circa"]


def test_single_sharp_book_against_the_market_is_flagged():
    kept, dropped, info = s.sharp_check({"pinnacle": 0.62}, {"pinnacle": 0.03},
                                        {"dk": 0.5, "fd": 0.51, "mgm": 0.49})
    assert kept == {"pinnacle": 0.62} and not dropped and info["flags"]


def test_in_play_outliers_are_flagged_not_dropped():
    kept, dropped, info = s.sharp_check({"pinnacle": 0.38, "circa": 0.47, "betonline": 0.465},
                                        {"pinnacle": 0.04, "circa": 0.04, "betonline": 0.04},
                                        {"dk": 0.46, "fd": 0.45}, live=True)
    assert "pinnacle" in kept and not dropped and any("moved first" in f for f in info["flags"])


def test_two_exchanges_agreeing_flag_a_lone_sharp_book():
    from bot import ev_screener as es

    def ev(pm_home, k_home, circa=-110):
        mk = lambda o: {"odds": f"{o:+.0f}", "available": True, "spread": None}  # noqa: E731
        def side(h, odd):
            return {"byBookmaker": {"circa": {"odds": f"{circa:+.0f}", "spread": h},
                                    "kalshi_bot": {"odds": f"{odd[0]:+.0f}", "spread": h},
                                    "polymarket_bot": {"odds": f"{odd[1]:+.0f}", "spread": h}}}
        return {"eventID": "E", "leagueID": "NFL", "status": {"startsAt": "2026-12-06T18:00:00Z"},
                "teams": {"home": {"names": {"long": "Browns"}}, "away": {"names": {"long": "Bengals"}}},
                "odds": {"points-home-game-sp-home": side(4.5, (k_home[0], pm_home[0])),
                         "points-away-game-sp-away": side(-4.5, (k_home[1], pm_home[1]))}}
    # Circa 50/50; Kalshi and Polymarket both ~40% on the Browns -> flagged
    bets, _ = es.scan_event(ev((147, -222), (138, -244)), sharp_books=["circa"], now=0)
    b = [x for x in bets if x["book"] == "polymarket_bot" and x["odd_id"] == "points-home-game-sp-home"][0]
    assert not b["check"]["ok"] and any("probably stale" in f for f in b["check"]["flags"])
    # Kalshi agrees with Circa instead -> no exchange flag on Polymarket's price
    bets, _ = es.scan_event(ev((147, -222), (100, -120)), sharp_books=["circa"], now=0)
    b = [x for x in bets if x["book"] == "polymarket_bot" and x["odd_id"] == "points-home-game-sp-home"][0]
    assert not any("probably stale" in f for f in b["check"]["flags"])


def test_draftkings_predictions_tiered_fee():
    from bot import ev_screener as es
    assert es.flat_fee("dkpredictions", 0.10) == 0.01 and es.flat_fee("dkpredictions", 0.50) == 0.02 and es.flat_fee("dkpredictions", 0.98) == 0.01
    assert abs(es.eff_decimal("dkpredictions", 2.0) - 1 / 0.52) < 1e-9          # 50c + 2c
    assert abs(es.eff_decimal("fanduelpredicts", 2.0) - 1 / 0.52) < 1e-9


# --- 2026-12-07: alternate and one-sided lines in the pick'em fair price -------------------------------

def _alt_pair(alts, main=None):
    over = {"oddID": "points-P_1_NBA-game-ou-over", "byBookmaker": {}, "alts": alts}
    under = {"oddID": "points-P_1_NBA-game-ou-under", "byBookmaker": {}}
    for bk, (ln, o, u) in (main or {}).items():
        over["byBookmaker"][bk] = {"odds": o, "overUnder": ln, "available": True}
        under["byBookmaker"][bk] = {"odds": u, "overUnder": ln, "available": True}
    return over, under


def test_one_sided_fair_takes_off_the_margin_and_stays_inside_its_range():
    assert es.one_sided_fair("fanduel", 0.55) == pytest.approx(0.55 * 0.9, abs=0.01)
    assert es.one_sided_fair("fanduel", 0.55) < 0.55
    assert es.one_sided_fair("somebook", 0.5) is not None          # pooled table for an unknown book
    assert es.one_sided_fair("fanduel", 0.95) is None


def test_an_alternate_two_way_line_at_the_number_counts_as_a_book_at_the_number():
    over, under = _alt_pair({"caesars": [[13.5, "-110", "-110", 0], [14.5, "130", "-160", 0]]},
                            main={"caesars": (13.5, "-110", "-110")})
    f = es.pickem_fair(over, under, 14.5, "points", True, league="NBA")
    assert f["n_best"] == 1 and f["fair_basis"] == "1-2"
    assert f["p_over_best"] < 0.5


def test_one_sided_prices_need_two_books_and_a_near_even_chance():
    one = lambda o: [[14.5, o, None, 0]]  # noqa: E731
    over, under = _alt_pair({"fanduel": one("-110"), "draftkings": one("-115")})
    f = es.pickem_fair(over, under, 14.5, "points", True, league="NBA")
    assert f["fair_basis"] == "1-sided" and f["n_best"] == 0 and 0.45 < f["p_over_best"] < 0.5
    over, under = _alt_pair({"fanduel": one("-110")})                       # one book alone: no price
    assert es.pickem_fair(over, under, 14.5, "points", True, league="NBA")["fair_basis"] != "1-sided"
    over, under = _alt_pair({"fanduel": one("1000"), "draftkings": one("900")})   # long shots: no price
    assert es.pickem_fair(over, under, 14.5, "points", True, league="NBA")["fair_basis"] != "1-sided"


def test_a_two_way_book_at_the_number_beats_one_sided_prices():
    one = lambda o: [[14.5, o, None, 0]]  # noqa: E731
    over, under = _alt_pair({"fanduel": one("-300"), "draftkings": one("-300")}, main={"caesars": (14.5, "-110", "-110")})
    f = es.pickem_fair(over, under, 14.5, "points", True, league="NBA")
    assert f["fair_basis"] == "1-2" and f["p_over_best"] == pytest.approx(0.5, abs=0.01)
