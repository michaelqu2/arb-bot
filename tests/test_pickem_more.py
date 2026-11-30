"""bot/pickem_more.py - Sleeper and Pick6 boards."""
import copy

import pytest

from bot import ev_screener as es
from bot import pickem_board as pb
from bot import pickem_more as pm
from bot import screener_sim as sim


def _sl(**kw):
    o = lambda side, m: {"outcome": side, "status": "active", "outcome_value": 24.5, "payout_multiplier": m}  # noqa: E731
    return {"sport": "nba", "wager_type": "points", "status": "active", "game_status": "pre_game", "subject_type": "player", "subject_id": "7",
            "game_id": "G1", "updated_at": 1796038172290, "options": [o("over", "1.52"), o("under", "2.12")], **kw}


NAMES, DATES = {"nba": {"7": "Nikola Jokić"}}, {"nba": {"G1": "2026-11-30"}}


def test_sleeper_payouts_are_relative_to_its_standard_pick():
    p = pm.parse_sleeper([_sl()], NAMES, DATES)[0]
    assert (p["league"], p["target"], p["line"], p["et_date"]) == ("NBA", ("points", "game"), 24.5, "2026-11-30")
    assert p["mult_over"] == pytest.approx(1.52 / 1.78) and p["norm"] == pb.norm_name("Nikola Jokic")


def test_sleeper_skips_what_it_cannot_place():
    bad = [_sl(game_status="in_game"), _sl(subject_id="99"), _sl(game_id="nope"), _sl(wager_type="fantasy_points"), _sl(subject_type="team")]
    two = copy.deepcopy(_sl())
    two["options"][1]["outcome_value"] = 25.5
    assert pm.parse_sleeper(bad + [two], NAMES, DATES) == []


def _p6(**kw):
    m = {"pickableMarketId": 1, "promoPickTypeId": 1, "pickSixMarketId": 66, "isPaused": False, "isLive": False, "targetValue": 12.5,
         "activeSelections": [{"statLinePropositionId": 1, "standingsMultiplier": 0.9}, {"statLinePropositionId": 2, "standingsMultiplier": 1.1}], **kw}
    alt = {**m, "pickableMarketId": 2, "targetValue": 15.5, "activeSelections": [{"statLinePropositionId": 1, "standingsMultiplier": 1.7}]}
    return {"cards-1-2": {"pickSixMarketById": {"66": {"name": "Rebounds", "propositionNameById": {"1": "More", "2": "Less"}}},
                          "entityInfoByDkId": {"5": {"fullName": "Nikola Jokic"}}, "competitionById": {"8": {"startTime": "2026-12-01T00:10:00.0000000+00:00"}},
                          "pickCardByPickableId": {"1": {"entities": [{"dkId": 5, "compIds": [8]}], "defaultPickableMarketId": 2, "activePickableMarkets": [alt, m]}}}}


def test_pick6_prefers_the_more_less_line_and_skips_paused():
    p = pm.parse_pick6("NBA", _p6())
    assert [(x["line"], x["mult_over"], x["mult_under"], x["target"]) for x in p] == [(12.5, 0.9, 1.1, ("rebounds", "game"))]
    assert pm.parse_pick6("NBA", _p6(isPaused=True)) == []
    combo = _p6()
    combo["cards-1-2"]["pickCardByPickableId"]["1"]["entities"].append({"dkId": 6, "compIds": [8]})
    assert pm.parse_pick6("NBA", combo) == []


def _event(start="2026-12-01T00:10:00Z"):
    e = {"eventID": "E", "leagueID": "NBA", "status": {"startsAt": start}, "players": {"J": {"name": "Nikola Jokic"}},
         "teams": {"home": {"names": {"long": "H"}}, "away": {"names": {"long": "A"}}}, "odds": {}}
    for s, o in (("over", "-110"), ("under", "-110")):
        e["odds"][f"points-J-game-ou-{s}"] = {"oddID": f"points-J-game-ou-{s}", "statID": "points", "statEntityID": "J", "playerID": "J", "periodID": "game",
                                              "betTypeID": "ou", "sideID": s, "byBookmaker": {"pinnacle": {"odds": o, "available": True, "overUnder": 24.5}}}
    return e


def test_sleeper_matches_by_us_date_and_never_another_day():
    picks = pm.parse_sleeper([_sl()], NAMES, DATES)
    r = pb.match_rows(picks, pb.index_events([_event()]), "sleeper", "Sleeper", "sleeper_board")
    assert len(r) == 1 and r[0]["book"] == "sleeper" and r[0]["p_over"] == pytest.approx(0.5)
    assert pb.match_rows(picks, pb.index_events([_event("2026-12-02T00:10:00Z")]), "sleeper", "Sleeper", "sleeper_board") == []


def test_sleeper_edge_is_chance_times_its_real_payout():
    picks = pm.parse_sleeper([_sl()], NAMES, DATES)
    r = pb.match_rows(picks, pb.index_events([_event()]), "sleeper", "Sleeper", "sleeper_board")[0]
    s = sim.pickem_side(r, sim.DEFAULTS)
    assert s["side"] == "under" and s["ev"] == pytest.approx(0.5 * 2.12 - 1, abs=0.002)


def test_boards_too_old_are_dropped():
    m = pm.More()
    m.picks["sleeper"], m.ts["sleeper"] = [1], 1000.0
    m._busy.acquire()                     # a refresh is already running
    assert m.get(1000.0 + pm.MAX_AGE_S + 1)["sleeper"] == []
    assert m.get(1010.0)["sleeper"] == [1]


def test_pickem_apps_are_never_odds():
    assert "pick6" in es.PICKEM_BOOKS
