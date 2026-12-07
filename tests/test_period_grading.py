"""1st-quarter / 1st-half / 1st-period player-prop grading from play-by-play (2026-12-07):
bot/espn_football.py, bot/espn_basketball.py, bot/nhl_stats.period_stats."""
from bot import espn_basketball as eb
from bot import espn_football as ef
from bot import nhl_stats as ns


def _ath(i):
    return {"athlete": {"$ref": f"http://x/athletes/{i}?lang=en"}}


def _fb_play(kind, per, yds, **roles):
    return {"type": {"text": kind}, "period": {"number": per}, "statYardage": yds,
            "participants": [{**_ath(i), "type": r} for r, i in roles.items()]}


def _fb_box(rows):
    groups = {"passing": ["passingYards", "passingTouchdowns"], "rushing": ["rushingYards", "rushingTouchdowns"],
              "receiving": ["receptions", "receivingYards", "receivingTouchdowns"]}
    stats = []
    for name, keys in groups.items():
        stats.append({"name": name, "keys": keys,
                      "athletes": [{"athlete": {"id": i, "displayName": n}, "stats": [str(x) for x in v]}
                                   for i, n, g, v in rows if g == name]})
    return {"boxscore": {"players": [{"statistics": stats}]}}


def test_football_period_stats_add_up_by_quarter_and_need_the_box_score_to_agree():
    plays = [_fb_play("Pass Reception", 1, 18, passer="1", receiver="2"),
             _fb_play("Passing Touchdown", 2, 10, passer="1", receiver="2"),
             _fb_play("Pass Reception", 3, 5, passer="1", receiver="2"),
             _fb_play("Rushing Touchdown", 1, 3, rusher="3"),
             _fb_play("Rush", 4, 20, rusher="3")]
    box = _fb_box([("1", "Joe Passer", "passing", [33, 1]), ("2", "Wide Out", "receiving", [3, 33, 1]),
                   ("3", "Run Back", "rushing", [23, 1])])
    s = ef.period_stats(box, plays, "NFL")
    wr, rb, qb = s["WIDE_OUT_1_NFL"], s["RUN_BACK_1_NFL"], s["JOE_PASSER_1_NFL"]
    assert wr[("receiving_yards", "1q")] == 18 and wr[("receiving_yards", "1h")] == 28
    assert wr[("receiving_receptions", "1h")] == 2 and wr[("touchdowns", "1q")] == 0 and wr[("touchdowns", "1h")] == 1
    assert rb[("touchdowns", "1q")] == 1 and rb[("rushing_yards", "1h")] == 3
    assert qb[("passing_yards", "1h")] == 28 and qb[("passing_touchdowns", "1h")] == 1
    # the box score says 40 receiving yards (a play the feed missed): his yards aren't graded, his TDs still are
    box = _fb_box([("2", "Wide Out", "receiving", [3, 40, 1])])
    wr = ef.period_stats(box, plays, "NFL")["WIDE_OUT_1_NFL"]
    assert ("receiving_yards", "1q") not in wr and ("receiving_receptions", "1q") in wr


def test_football_game_must_be_the_only_match():
    ev = lambda i, a, h, t: {"id": i, "date": t, "competitions": [{"competitors": [  # noqa: E731
        {"homeAway": "away", "team": {"displayName": a, "location": a.split()[0]}},
        {"homeAway": "home", "team": {"displayName": h, "location": h.split()[0]}}]}]}
    start = ef._ts("2026-12-06T18:00:00Z")
    games = [ev("1", "Detroit Lions", "Atlanta Falcons", "2026-12-06T18:00Z"), ev("2", "Detroit Lions", "Atlanta Falcons", "2026-12-13T18:00Z")]
    assert ef.find_game(games, "Detroit Lions", "Atlanta Falcons", start)["id"] == "1"
    assert ef.find_game(games[:1] * 2, "Detroit Lions", "Atlanta Falcons", start) is None


def test_basketball_period_stats_scorer_assister_rebounder():
    p = lambda per, kind, ids, **x: {"period": {"number": per}, "type": {"text": kind},  # noqa: E731
                                     "participants": [{"athlete": {"id": i}} for i in ids], **x}
    plays = [p(1, "Jump Shot", ["1", "2"], scoringPlay=True, scoreValue=3),
             p(1, "Free Throw - 1 of 2", ["1"], scoringPlay=True, scoreValue=1),
             p(2, "Layup", ["2", "1"], scoringPlay=True, scoreValue=2),
             p(1, "Defensive Rebound", ["2"]), p(3, "Offensive Rebound", ["2"]), p(1, "Defensive Rebound", [])]
    keys = ["points", "rebounds", "assists", "threePointFieldGoalsMade-threePointFieldGoalsAttempted"]
    box = {"boxscore": {"players": [{"statistics": [{"keys": keys, "athletes": [
        {"athlete": {"id": "1", "displayName": "Al One"}, "stats": ["4", "0", "1", "1-3"]},
        {"athlete": {"id": "2", "displayName": "Bo Two"}, "stats": ["2", "2", "1", "0-0"]}]}]}]}}
    s = eb.period_stats(box, plays)
    assert s["AL_ONE_1_NBA"][("points", "1q")] == 4 and s["AL_ONE_1_NBA"][("threePointersMade", "1q")] == 1
    assert s["AL_ONE_1_NBA"][("assists", "1h")] == 1 and s["AL_ONE_1_NBA"][("assists", "1q")] == 0
    assert s["BO_TWO_1_NBA"][("rebounds", "1q")] == 1 and s["BO_TWO_1_NBA"][("points+rebounds+assists", "1q")] == 2
    box["boxscore"]["players"][0]["statistics"][0]["athletes"][1]["stats"][1] = "5"     # box disagrees on rebounds
    assert ("rebounds", "1q") not in eb.period_stats(box, plays)["BO_TWO_1_NBA"]


def test_nhl_first_period_shots_saves_and_the_box_score_check():
    pl = lambda per, kind, **d: {"typeDescKey": kind, "periodDescriptor": {"number": per, "periodType": "REG"}, "details": d}  # noqa: E731
    pbp = {"rosterSpots": [{"playerId": 1, "firstName": {"default": "Sid"}, "lastName": {"default": "Shooter"}},
                           {"playerId": 9, "firstName": {"default": "Gus"}, "lastName": {"default": "Goalie"}}],
           "plays": [pl(1, "shot-on-goal", shootingPlayerId=1, goalieInNetId=9), pl(1, "goal", scoringPlayerId=1, goalieInNetId=9),
                     pl(2, "shot-on-goal", shootingPlayerId=1, goalieInNetId=9),
                     {"typeDescKey": "goal", "periodDescriptor": {"number": 5, "periodType": "SO"}, "details": {"scoringPlayerId": 1}}]}
    box = {"playerByGameStats": {"awayTeam": {"forwards": [{"playerId": 1, "sog": 3, "goals": 1, "assists": 0}]},
                                 "homeTeam": {"goalies": [{"playerId": 9, "saves": 2, "goalsAgainst": 1}]}}}
    s = ns.period_stats(box, pbp)
    assert s["SID_SHOOTER_1_NHL"]["shots_onGoal"] == 2 and s["SID_SHOOTER_1_NHL"]["goals"] == 1
    assert s["GUS_GOALIE_1_NHL"]["goalie_saves"] == 1 and s["GUS_GOALIE_1_NHL"]["goalie_goalsAgainst"] == 1
    box["playerByGameStats"]["awayTeam"]["forwards"][0]["sog"] = 4                       # box disagrees
    assert "shots_onGoal" not in ns.period_stats(box, pbp)["SID_SHOOTER_1_NHL"]
