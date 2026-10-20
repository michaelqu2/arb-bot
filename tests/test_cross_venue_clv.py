"""Cross-venue kickoff lines (bot/cross_venue_clv.py) and Pinnacle game lines
(bot/pinnacle_props.py game section) - the pure pieces: which named side of a
record is a given real contract, and which Pinnacle price is a given bet."""
from types import SimpleNamespace as NS

import pytest

from bot import devig
from bot import cross_venue_clv as x, pinnacle_props as pp


def _side(ref, ps="kalshi_top_of_book", **kw):
    return NS(ref=ref, price_source=ps, **kw)


def _rec(venue, sides, **kw):
    return NS(venue=venue, sides=sides, **kw)


def test_kalshi_single_ticker_sides_are_yes_then_no_by_position():
    rec = _rec("kalshi", {"over": _side("T"), "under": _side("T")}, line=3.5)
    assert x.contract_of(rec, "over") == ("T", "yes")
    assert x.contract_of(rec, "under") == ("T", "no")      # MLB records carry no kalshi_side tag
    assert x.side_of_bet(rec, "T", "no") == "under"


def test_kalshi_moneyline_no_on_one_team_is_the_other_teams_yes():
    rec = _rec("kalshi", {"CLE": _side("K-CLE", team="CLE"), "TB": _side("K-TB", team="TB")})
    assert x.side_of_bet(rec, "K-CLE", "yes") == "CLE"
    assert x.side_of_bet(rec, "K-CLE", "no") == "TB"


def test_polymarket_sides_by_long_short_and_spread_cover_flag():
    rec = _rec("polymarket_us", {"over": _side("S", "pmus_long_quote"), "under": _side("S", "pmus_short_quote")})
    assert x.side_of_bet(rec, "S", "short") == "under"
    sp = _rec("polymarket_us", {"cover": _side("P", "pmus_decoded_quote"), "no_cover": _side("P", "pmus_decoded_quote")},
              cover_is_long=False)
    assert x.contract_of(sp, "cover") == ("P", "short") and x.contract_of(sp, "no_cover") == ("P", "long")


def test_pinnacle_target_per_family():
    ml = _rec("kalshi", {"CLE": _side("a", team="CLE"), "TB": _side("b", team="TB")}, away="CLE", home="TB")
    assert x.pinnacle_target(("mlb", "game"), ml, "TB")["designation"] == "home"
    tot = _rec("kalshi", {}, away="A", home="B", line=48.5)
    t = x.pinnacle_target(("cfb", "total"), tot, "under")
    assert (t["mtype"], t["designation"], t["points"], t["period"]) == ("total", "under", 48.5, 0)
    sp = _rec("kalshi", {}, away="A", home="B", team="B", line=9.5)
    assert x.pinnacle_target(("cfb", "spread"), sp, "cover")[("designation")] == "home"
    assert x.pinnacle_target(("cfb", "spread"), sp, "cover")["points"] == -9.5          # B wins by >9.5 = B -9.5
    no = x.pinnacle_target(("cfb", "spread"), sp, "no_cover")
    assert (no["designation"], no["points"]) == ("away", 9.5)                             # = A +9.5
    f5 = x.pinnacle_target(("mlb", "f5_total"), tot, "over")
    assert f5["period"] == 1
    assert x.pinnacle_target(("mlb", "f5_winner"), tot, "yes") is None                    # 3-way, Pinnacle 2-way
    tt = _rec("kalshi", {}, away="A", home="B", team="A", line=17.5)
    t = x.pinnacle_target(("nfl", "team_total"), tt, "no")
    assert (t["tt_side"], t["designation"]) == ("away", "under")


def test_pinnacle_game_close_devigs_exact_points_before_kickoff():
    t = {"away": "A", "home": "B", "mtype": "spread", "period": 0, "tt_side": None, "designation": "home", "points": -7.0}
    snap = {"ts": 100.0, "away": "A", "home": "B", "start_ts": 1000.0, "mtype": "spread", "period": 0, "tt_side": None,
            "d1": "home", "p1": -7.0, "dec1": 1.943, "d2": "away", "p2": 7.0, "dec2": 1.926}
    p = pp.game_close(t, [snap], 1000.0)
    assert p == pytest.approx(devig.power_two_way(1 / 1.943, 1 / 1.926))
    assert pp.game_close({**t, "points": -7.5}, [snap], 1000.0) is None    # no line at your number
    assert pp.game_close(t, [{**snap, "ts": 1001.0}], 1000.0) is None    # after kickoff never counts


def test_parse_games_maps_teams_and_both_sides():
    mu = [{"id": 1, "type": "matchup", "units": "Regular", "startTime": "2026-10-18T17:00:00Z",
           "participants": [{"alignment": "home", "name": "New York Giants"}, {"alignment": "away", "name": "New Orleans Saints"}]}]
    mk = [{"matchupId": 1, "type": "moneyline", "period": 0, "prices": [{"designation": "home", "price": -102},
                                                                       {"designation": "away", "price": -110}]}]
    [g] = pp.parse_games("nfl", mu, mk)
    assert (g["away"], g["home"], g["d1"]) == ("saints", "giants", "home")
    assert g["dec1"] == pytest.approx(1 + 100 / 102)
