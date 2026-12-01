"""bot/owls_pinnacle.py: Pinnacle's own feed (via Owls) -> props and game lines on board events."""
from bot import owls_feed as of
from bot import owls_pinnacle as op


def _board_event(home="Tampa Bay Buccaneers", away="Carolina Panthers", start="2026-12-01T01:15:00Z"):
    e = {"home_team": home, "away_team": away, "commence_time": start, "status": "scheduled",
         "eventId": f"nfl:{away}@{home}-20261201",
         "bookmakers": [{"key": "fanduel", "last_update": "2026-11-30T04:00:00Z", "markets": [
             {"key": "h2h", "outcomes": [{"name": home, "price": -180}, {"name": away, "price": 155}]}]}]}
    return of.build_events("NFL", {"fanduel": [e]}, now=0)


def _game(mid=10, home="Tampa Bay Buccaneers", away="Carolina Panthers", start="2026-12-01T01:15:00Z", markets=None):
    return {str(mid): {"id": mid, "topics": {"t": {
        "id": mid, "type": "matchup", "parentId": None, "units": "Regular", "status": "pending", "startTime": start,
        "version": 1, "participants": [{"name": home, "alignment": "home"}, {"name": away, "alignment": "away"}],
        "markets": markets or []}}}}


def _prop(mid, parent, desc, over=-110, under=-110, line=24.5):
    return {str(mid): {"id": mid, "topics": {"t": {
        "id": mid, "type": "special", "parentId": parent, "status": "pending", "version": 1,
        "special": {"category": "Player Props", "description": desc},
        "participants": [{"id": mid * 10 + 1, "name": "Over"}, {"id": mid * 10 + 2, "name": "Under"}],
        "markets": [{"matchupId": mid, "period": 0, "type": "total", "limits": [{"type": "maxRiskStake", "amount": 250}],
                     "prices": [{"participantId": mid * 10 + 1, "price": over, "points": line},
                                {"participantId": mid * 10 + 2, "price": under, "points": line}]}]}}}}


def _mk(t, period, prices, side=None, alt=False):
    return {"type": t, "period": period, "side": side, "isAlternate": alt, "status": "open", "prices": prices}


def test_props_land_on_the_right_game_with_player_ids():
    evs = _board_event()
    data = {**_game(), **_prop(20, 10, "Baker Mayfield Total Passing Yards", line=245.5),
            **_prop(21, 10, "Baker Mayfield Total Passing Yards (1st Half)"),      # not full game
            **_prop(22, 10, "Baker Mayfield Total Punts"),                         # unknown stat
            **_prop(23, 99, "Someone Total Receptions")}                           # unknown game
    assert op.add_props("NFL", evs, data, "2026-11-30T04:00:00Z") == 1
    e = evs[0]
    assert e["players"] == {"BAKER_MAYFIELD_1_NFL": {"name": "Baker Mayfield"}}
    bb = e["odds"]["passing_yards-BAKER_MAYFIELD_1_NFL-game-ou-over"]["byBookmaker"]["pinnacle"]
    assert bb["overUnder"] == 245.5 and bb["odds"] == "-110" and bb["limit"] == 250
    assert "passing_yards-BAKER_MAYFIELD_1_NFL-game-ou-under" in e["odds"]


def test_games_link_only_with_both_names_and_close_start():
    evs = _board_event()
    assert op.link_games(op.flatten(_game()), evs)
    assert not op.link_games(op.flatten(_game(home="Tampa Bay Lightning")), evs)
    assert not op.link_games(op.flatten(_game(start="2026-12-02T01:15:00Z")), evs)    # a day off
    # college short names: "Georgia" = "Georgia Bulldogs", never "Georgia Southern"
    cb = of.build_events("NCAAF", {"fanduel": [{
        "home_team": "Georgia Bulldogs", "away_team": "Texas Longhorns", "commence_time": "2026-12-01T01:15:00Z",
        "eventId": "ncaaf:Texas Longhorns@Georgia Bulldogs-20261201", "status": "scheduled",
        "bookmakers": [{"key": "fanduel", "markets": [{"key": "h2h", "outcomes": [
            {"name": "Georgia Bulldogs", "price": -300}, {"name": "Texas Longhorns", "price": 240}]}]}]}]}, now=0)
    assert op.link_games(op.flatten(_game(home="Georgia", away="Texas")), cb)
    assert not op.link_games(op.flatten(_game(home="Georgia Southern", away="Texas")), cb)


def test_game_lines_periods_and_team_totals():
    evs = _board_event()
    markets = [
        _mk("total", 0, [{"designation": "over", "price": -105, "points": 43.5}, {"designation": "under", "price": -115, "points": 43.5}]),
        _mk("total", 1, [{"designation": "over", "price": -110, "points": 21.5}, {"designation": "under", "price": -110, "points": 21.5}]),
        _mk("spread", 3, [{"designation": "home", "price": -126, "points": -0.5}, {"designation": "away", "price": 112, "points": 0.5}]),
        _mk("total", 3, [{"designation": "over", "price": -110, "points": 7.5}, {"designation": "under", "price": -110, "points": 7.5}]),
        _mk("team_total", 0, [{"designation": "over", "price": -122, "points": 23.5}, {"designation": "under", "price": 105, "points": 23.5}], side="home"),
        _mk("total", 0, [{"designation": "over", "price": 150, "points": 50.5}, {"designation": "under", "price": -180, "points": 50.5}], alt=True),
        _mk("moneyline", 0, [{"designation": "home", "price": -194}, {"designation": "away", "price": 169}]),
    ]
    op.add_games("NFL", evs, _game(markets=markets), "t")
    o = evs[0]["odds"]
    assert o["points-all-game-ou-over"]["byBookmaker"]["pinnacle"]["overUnder"] == 43.5      # main, not the alternate
    assert o["points-all-1h-ou-under"]["byBookmaker"]["pinnacle"]["overUnder"] == 21.5
    assert o["points-home-1q-sp-home"]["byBookmaker"]["pinnacle"]["spread"] == -0.5
    assert o["points-away-1q-sp-away"]["byBookmaker"]["pinnacle"]["spread"] == 0.5
    assert o["points-home-game-ou-over"]["byBookmaker"]["pinnacle"]["overUnder"] == 23.5     # team total
    assert o["points-home-game-ml-home"]["byBookmaker"]["pinnacle"]["odds"] == "-194"
    assert o["points-home-game-ml-home"]["byBookmaker"]["fanduel"]["odds"] == "-180"         # board kept


def test_a_period_whose_total_doesnt_fit_is_skipped():
    evs = _board_event()
    markets = [
        _mk("total", 0, [{"designation": "over", "price": -110, "points": 43.5}, {"designation": "under", "price": -110, "points": 43.5}]),
        # "period 1" with a full-game-sized total: the numbering is wrong for this game -> skip it
        _mk("total", 1, [{"designation": "over", "price": -110, "points": 42.5}, {"designation": "under", "price": -110, "points": 42.5}]),
        _mk("spread", 1, [{"designation": "home", "price": -110, "points": -3}, {"designation": "away", "price": -110, "points": 3}]),
    ]
    op.add_games("NFL", evs, _game(markets=markets), "t")
    assert not any(k.split("-")[2] == "1h" for k in evs[0]["odds"])


def test_player_id_matches_kalshi_name_rules():
    assert op.player_id("Deebo Samuel Sr.", "NFL") == op.player_id("Deebo Samuel", "NFL") == "DEEBO_SAMUEL_1_NFL"


def test_pre_game_prices_never_land_on_a_game_in_progress():
    from bot import owls_pinnacle as op
    data = {**_game(10),
            **_prop(11, 10, "Baker Mayfield Total Passing Yards")}
    ev = _board_event()[0] if isinstance(_board_event(), list) else _board_event()
    assert op.add_props("NFL", [ev], data) == 1
    for flag in ("live", "started"):
        ev = _board_event()[0] if isinstance(_board_event(), list) else _board_event()
        ev["status"][flag] = True
        assert op.add_props("NFL", [ev], data) == 0
        assert op.add_games("NFL", [ev], data) == 0
    rec = next(iter(data["10"]["topics"].values()))
    both = {"10": {"id": 10, "topics": {"reg/lg/1/pre": {**rec, "version": 9}, "reg/lg/1/live/ld": {**rec, "version": 2, "isLive": True}}}}
    assert op.flatten(both, True)[0]["version"] == 2 and op.flatten(both, False)[0]["version"] == 9
