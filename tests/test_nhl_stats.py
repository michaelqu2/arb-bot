from bot import nhl_stats as N

GAMES = [
    {"id": 1, "startTimeUTC": "2026-12-02T00:00:00Z", "gameState": "OFF",
     "awayTeam": {"name": {"default": "Flames"}}, "homeTeam": {"name": {"default": "Red Wings"}}},
    {"id": 2, "startTimeUTC": "2026-12-03T00:00:00Z", "gameState": "OFF",
     "awayTeam": {"name": {"default": "Flames"}}, "homeTeam": {"name": {"default": "Red Wings"}}},
]


def test_find_game_needs_both_names_and_the_start_time():
    t = N._ts("2026-12-02T00:30:00Z")
    assert N.find_game(GAMES, "Calgary Flames", "Detroit Red Wings", t)["id"] == 1
    assert N.find_game(GAMES, "Detroit Red Wings", "Calgary Flames", t) is None     # sides swapped
    assert N.find_game(GAMES, "Calgary Flames", "Detroit Red Wings", t + 10 * 3600) is None


def test_player_stats_full_names_and_spellings():
    pbp = {"rosterSpots": [
        {"playerId": 10, "firstName": {"default": "Ryan"}, "lastName": {"default": "Nugent-Hopkins"}},
        {"playerId": 11, "firstName": {"default": "Stuart"}, "lastName": {"default": "Skinner"}},
        {"playerId": 12, "firstName": {"default": "Not"}, "lastName": {"default": "Dressed"}}]}
    box = {"playerByGameStats": {"awayTeam": {
        "forwards": [{"playerId": 10, "goals": 1, "assists": 2, "points": 3, "sog": 4, "blockedShots": 0}],
        "defense": [], "goalies": [{"playerId": 11, "saves": 31}]}, "homeTeam": {}}}
    s = N.player_stats(box, pbp)
    for pid in ("RYAN_NUGENTHOPKINS_1_NHL", "RYAN_NUGENT_HOPKINS_1_NHL"):
        assert s[pid] == {"goals": 1.0, "assists": 2.0, "goals+assists": 3.0, "shots_onGoal": 4.0, "blocks": 0.0}
    assert s["STUART_SKINNER_1_NHL"] == {"goalie_saves": 31.0}
    assert not any("DRESSED" in k for k in s)      # on the roster, no box-score row: didn't play


def test_two_players_with_one_id_are_both_dropped():
    pbp = {"rosterSpots": [{"playerId": 1, "firstName": {"default": "Sebastian"}, "lastName": {"default": "Aho"}},
                           {"playerId": 2, "firstName": {"default": "Sebastian"}, "lastName": {"default": "Aho"}}]}
    row = {"goals": 0, "assists": 0, "points": 0, "sog": 1, "blockedShots": 0}
    box = {"playerByGameStats": {"awayTeam": {"forwards": [{"playerId": 1, **row}]},
                                 "homeTeam": {"defense": [{"playerId": 2, **row}]}}}
    assert N.player_stats(box, pbp) == {}
