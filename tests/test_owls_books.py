"""bot/owls_books.py - BetOnline, Bookmaker, Underdog Predict and player props on the Owls board."""
import copy

import pytest

from bot import owls_books as ob
from bot import owls_client as oc

NOW = ob._ts("2026-11-30T10:43:00Z")


def _ev(home="Sacramento Kings", away="New Orleans Pelicans", start="2026-12-01T03:10:00Z", live=False, eid="nba:1"):
    return {"eventID": eid, "leagueID": "NBA", "odds": {}, "status": {"startsAt": start, "live": live, "started": live},
            "teams": {"home": {"names": {"long": home}}, "away": {"names": {"long": away}}}}


def _bol(**ev):
    e = {"id": 1, "start": "2026-12-01T03:10:00.000Z", "isLive": False, "_inplay": False,
         "participants": [{"name": ["New Orleans Pelicans"]}, {"name": ["Sacramento Kings"]}], **ev}
    pick = lambda lb, am, pts=None: {"detailLabel": lb, "oddsContainer": {"american": am}, **({} if pts is None else {"points": pts})}  # noqa: E731
    return {"meta": {"cacheTimestamp": "2026-11-30T10:42:38.055Z"}, "data": {
        "1-event": e,
        "1-moneyline": {"title": "Moneyline", "picks": {"away": pick("New Orleans Pelicans", -137), "home": pick("Sacramento Kings", 117)}},
        "1-spread": {"title": "Spread", "picks": {"away": pick("New Orleans Pelicans -2.5", -115, -2.5), "home": pick("Sacramento Kings +2.5", -105, 2.5)}},
        "1-total": {"title": "Total", "picks": {"over": pick("Over 228", -110, 228), "under": pick("Under 228", -112, 228)}}}}


def _b(ev, odd, book):
    return ev["odds"][odd]["byBookmaker"][book]


def test_betonline_puts_each_price_on_the_right_team():
    ev = _ev()
    assert ob.add_betonline([ev], _bol(), NOW) == 6
    assert _b(ev, "points-away-game-ml-away", "betonline")["odds"] == "-137"
    assert _b(ev, "points-home-game-ml-home", "betonline")["odds"] == "+117"
    assert _b(ev, "points-away-game-sp-away", "betonline") == {"odds": "-115", "available": True, "spread": -2.5,
                                                             "lastUpdatedAt": "2026-11-30T10:42:38.000Z"}
    assert _b(ev, "points-all-game-ou-under", "betonline")["overUnder"] == 228


def test_betonline_skips_held_flipped_old_and_pregame_prices_on_live_games():
    for body, ev in ((_bol(), _ev(home="New Orleans Pelicans", away="Sacramento Kings")),      # flipped home/away
                     (_bol(), _ev(live=True)),                                               # pre-game price, live game
                     (_bol(isLive=True), _ev()),
                     (_bol(), _ev(start="2026-12-02T03:10:00Z"))):                            # another day
        assert ob.add_betonline([ev], body, NOW) == 0
    held = _bol()
    held["data"]["1-moneyline"]["isOnHold"] = True
    held["data"]["1-spread"]["picks"]["away"]["detailLabel"] = "Sacramento Kings +2.5"       # label names the other team
    assert ob.add_betonline([_ev()], held, NOW) == 2                                           # only the total
    assert ob.add_betonline([_ev()], _bol(), NOW + 3600) == 0
    live = _bol(isLive=True)
    assert ob.add_betonline([_ev(live=True)], live, NOW) == 6
    assert ob.add_betonline([_ev(live=True)], live, NOW + 120) == 0                            # live: 60 s at most


def test_two_board_games_that_fit_means_none():
    assert ob.add_betonline([_ev(), _ev(eid="nba:2")], _bol(), NOW) == 0


def _bm(page="2026-11-30T10:30:00Z", **kw):
    s = lambda t, sp, ln, tot, ml: {"team": t, "spread": {"line": ln, "price": sp}, "total": {"line": tot, "price": "-110"},  # noqa: E731
                                    "moneyline": {"line": None, "price": ml}}
    return {"data": {"x": {"kind": "game", "startsAt": "2026-12-01T03:10:00Z", "live": False, "startPassed": False, "draw": None,
                           "pageGeneratedAt": page, **kw,
                           "sides": [s("New Orleans Pelicans", "-107", "-2½", "O 215½", "-148"),
                                     s("Sacramento Kings", "EV", "+2½", "U 215½", "+126")]}}}


def test_bookmaker_is_dated_by_its_page_not_by_owls_copy_time():
    ev = _ev()
    assert ob.add_bookmaker([ev], _bm(), NOW) == 6
    assert _b(ev, "points-home-game-sp-home", "bookmakereu")["odds"] == "+100"
    assert _b(ev, "points-all-game-ou-over", "bookmakereu")["overUnder"] == 215.5
    assert ob.add_bookmaker([_ev()], _bm(page="2026-11-30T07:53:26Z"), NOW) == 0               # the 3-hour-old page
    assert ob.add_bookmaker([_ev()], _bm(startPassed=True), NOW) == 0
    assert ob.add_bookmaker([_ev(live=True)], _bm(), NOW) == 0


@pytest.mark.parametrize("s,v", [("+1½", 1.5), ("-3", -3.0), ("½", 0.5), ("-½", -0.5), ("PK", 0.0), ("215½", 215.5),
                                 ("", None), ("-", None), ("abc", None), ("1¼", None)])
def test_half(s, v):
    assert ob.half(s) == v


def _udp():
    opt = lambda ch, hd, sub, am: {"choice": ch, "selection_header": hd, "selection_subheader": sub, "american_price": am, "status": "active"}  # noqa: E731
    ln = lambda stat, o: {"status": "active", "live_event": False, "options": o,  # noqa: E731
                          "over_under": {"appearance_stat": {"stat": stat, "match_id": 7, "match_type": "Game"}}}
    a, h = "New Orleans Pelicans", "Sacramento Kings"
    return {"meta": {"timestamp": "2026-11-30T10:42:52Z"}, "data": {
        "games": [{"id": 7, "status": "scheduled", "full_team_names_title": f"{a} @ {h}", "scheduled_at": "2026-12-01T03:00:00Z"}],
        "over_under_lines": [
            ln("moneyline", [opt("home", h, "To win", "+105"), opt("away", a, "To win", "-127")]),
            ln("spread", [opt("away", a, "-2.5 Spread", "-112"), opt("home", h, "+2.5 Spread", "-108")]),
            ln("points", [opt("higher", "x", "Over 228.5 Total Points", "-112"), opt("lower", "x", "Under 228.5 Total Points", "-108")]),
            ln("coach_of_the_year", [opt("a", a, "x", "+105"), opt("b", h, "y", "-127")])]}}


def test_underdog_predict_lines_and_its_price_already_holds_the_fee():
    ev = _ev()
    assert ob.add_predict([ev], _udp(), NOW) == 6
    assert _b(ev, "points-home-game-ml-home", "underdogpredict")["odds"] == "+105"
    assert _b(ev, "points-away-game-sp-away", "underdogpredict")["spread"] == -2.5
    from bot import ev_screener as es
    assert es.eff_decimal("underdogpredict", 2.05) == 2.05


def test_underdog_predict_skips_what_it_cannot_read():
    for change in (lambda b: b["data"]["games"][0].update(status="in_progress"),
                   lambda b: b["data"]["games"][0].update(full_team_names_title="Kings vs Pelicans"),
                   lambda b: [x.update(live_event=True) for x in b["data"]["over_under_lines"]]):
        body = copy.deepcopy(_udp())
        change(body)
        assert ob.add_predict([_ev()], body, NOW) == 0
    body = copy.deepcopy(_udp())
    body["data"]["over_under_lines"][1]["options"][1]["selection_subheader"] = "+3.5 Spread"    # sides disagree
    body["data"]["over_under_lines"][0]["options"][0]["selection_header"] = "Los Angeles Lakers"
    assert ob.add_predict([_ev()], body, NOW) == 2


def test_short_college_names_join_but_another_school_does_not():
    assert ob.same_team("Missouri State Bears", {"long": "Missouri St"})
    assert ob.same_team("Georgia", {"long": "Georgia Bulldogs"})
    assert not ob.same_team("Georgia Southern Eagles", {"long": "Georgia"})
    assert not ob.same_team("Texas State Bobcats", {"long": "Texas"})
    assert not ob.same_team("Mississippi State Bulldogs", {"long": "Mississippi"})


def _props(**kw):
    p = lambda ln, o, u, **x: {"playerName": "Jared McCain", "category": "points", "line": ln, "overPrice": o, "underPrice": u,  # noqa: E731
                               "lastUpdate": "2026-11-30T10:42:36Z", **x}
    return {"data": [{"gameId": "nba:1", "homeTeam": "Sacramento Kings", "awayTeam": "New Orleans Pelicans", "isLive": False, **kw,
                      "books": [{"key": "caesars", "props": [p(12.5, -150, 120), p(13.5, -115, -115), p(14.5, 130, -160)]},
                                {"key": "fanduel", "props": [p(13.5, -120, None)]},            # one-sided
                                {"key": "pointsbet", "props": [p(13.5, -120, -110)]}]}]}     # a book not read


def test_props_keep_the_line_at_pinnacles_number_else_the_even_one():
    ev = _ev()
    assert ob.add_props("NBA", [ev], _props(), NOW) == 1
    odd = "points-JARED_MCCAIN_1_NBA-game-ou-over"
    assert set(ev["odds"][odd]["byBookmaker"]) == {"caesars"}
    assert _b(ev, odd, "caesars")["overUnder"] == 13.5
    assert ev["players"]["JARED_MCCAIN_1_NBA"]["name"] == "Jared McCain"
    ev = _ev()
    ev["odds"][odd] = {"byBookmaker": {"pinnacle": {"odds": "-110", "overUnder": 14.5}}}
    ob.add_props("NBA", [ev], _props(), NOW)
    assert _b(ev, odd, "caesars")["overUnder"] == 14.5


def test_props_need_the_same_game_teams_and_state():
    assert ob.add_props("NBA", [_ev()], _props(homeTeam="Utah Jazz"), NOW) == 0
    assert ob.add_props("NBA", [_ev(live=True)], _props(), NOW) == 0
    assert ob.add_props("NBA", [_ev()], _props(), NOW + 7200) == 0


def test_one_book_failing_does_not_stop_the_others(monkeypatch):
    def get(path, **kw):
        assert kw["low"]
        if "betonline" in path:
            return _bol()
        raise ValueError("bad json")
    monkeypatch.setattr(oc, "get", get)
    assert ob.add_all("NBA", [_ev()], NOW) == {"betonline": 6}


def test_low_priority_reads_leave_room_for_the_board(monkeypatch):
    monkeypatch.setattr(oc, "allowed_per_minute", lambda now=None: 10.0)
    oc._state.update(remaining_minute=None, recent=[1000.0] * 6)
    assert not oc._budget_ok_locked(1001.0, low=True)
    assert oc._budget_ok_locked(1001.0)
    oc._state["recent"] = []


def test_props_keep_every_line_and_read_whole_number_one_sided_lines_as_n_or_more():
    # 2026-12-07: alternate lines are kept per book (entry["alts"]); a one-sided whole-number line N is "N or more"
    ev = _ev()
    body = _props()
    body["data"][0]["books"][1]["props"].append({"playerName": "Jared McCain", "category": "points", "line": 15,
                                                 "overPrice": 200, "underPrice": None, "lastUpdate": "2026-11-30T10:42:36Z"})
    ob.add_props("NBA", [ev], body, NOW)
    alts = ev["odds"]["points-JARED_MCCAIN_1_NBA-game-ou-over"]["alts"]
    assert [r[0] for r in alts["caesars"]] == [12.5, 13.5, 14.5]
    assert sorted(r[0] for r in alts["fanduel"]) == [13.5, 14.5]          # 15 -> over 14.5
    assert "fanduel" not in ev["odds"]["points-JARED_MCCAIN_1_NBA-game-ou-over"]["byBookmaker"]   # never a main price


def test_one_sided_only_props_still_get_both_sides_and_a_period():
    ev = _ev()
    p = lambda bk, ln, o: {"key": bk, "props": [{"playerName": "Jared McCain", "category": "touchdowns_1h", "line": ln,  # noqa: E731
                                                 "overPrice": o, "underPrice": None, "lastUpdate": "2026-11-30T10:42:36Z"}]}
    body = {"data": [{"gameId": "nba:1", "homeTeam": "Sacramento Kings", "awayTeam": "New Orleans Pelicans", "isLive": False,
                      "books": [p("draftkings", 1, 150), p("novig", 1, 140)]}]}
    assert ob.add_props("NFL", [ev], body, NOW) == 0
    over = ev["odds"]["touchdowns-JARED_MCCAIN_1_NFL-1h-ou-over"]
    assert "touchdowns-JARED_MCCAIN_1_NFL-1h-ou-under" in ev["odds"]
    assert set(over["alts"]) == {"draftkings"}                            # an exchange's one-sided quote isn't a price
    assert over["alts"]["draftkings"][0][0] == 0.5
