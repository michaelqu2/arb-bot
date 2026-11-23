"""bot/pinnacle_sharp.py - Pinnacle's free feed as a +EV sharp source.
Fixtures copy the real wire shape seen live 2026-10-21."""

from datetime import date

from bot import pinnacle_sharp as ps
from bot.nfl_ingest import _match_key, _spread_match_key, _teamtotal_match_key, _total_match_key
from bot.nfl_teams import resolve

D = date(2026, 10, 25)                      # 2026-10-26T00:20Z is Oct 25 evening ET
SEA, KC = resolve("Seattle Seahawks"), resolve("Kansas City Chiefs")


def _matchup(mid=1, live=False, home="Seattle Seahawks", away="Kansas City Chiefs", typ="matchup"):
    return {"id": mid, "type": typ, "units": "Regular", "isLive": live,
            "startTime": "2026-10-26T00:20:00Z",
            "participants": [{"alignment": "home", "name": home}, {"alignment": "away", "name": away}]}


def _mk(mid, typ, prices, key, period=0, side=None, status="open"):
    m = {"matchupId": mid, "type": typ, "period": period, "key": key, "status": status, "prices": prices}
    if side:
        m["side"] = side
    return m


ML = [{"designation": "home", "price": -142}, {"designation": "away", "price": 126}]


def _sp(points):
    return [{"designation": "home", "points": points, "price": -112},
            {"designation": "away", "points": -points, "price": -100}]


def _ou(points, over=-118, under=101):
    return [{"designation": "over", "points": points, "price": over},
            {"designation": "under", "points": points, "price": under}]


def test_moneyline_devigged_and_keyed_like_the_venues():
    out = ps.normalize("nfl", [_matchup()], [_mk(1, "moneyline", ML, "s;0;m")])
    (g,) = out["game"].records
    assert g.match_key == _match_key(D, KC, SEA)
    assert abs(g.sides[SEA].fair_prob + g.sides[KC].fair_prob - 1) < 1e-9
    assert 0.55 < g.sides[SEA].fair_prob < 0.58          # -142 / +126, vig removed
    assert g.sides[SEA].n_books == 1 and set(g.sides[SEA].per_book) == {"pinnacle"}


def test_spread_gives_both_teams_with_signed_lines():
    out = ps.normalize("nfl", [_matchup()], [_mk(1, "spread", _sp(-2.5), "s;0;s;-2.5")])
    recs = {(r.team, r.line): r for r in out["spread"].records}
    assert set(recs) == {(SEA, -2.5), (KC, 2.5)}
    assert recs[(SEA, -2.5)].match_key == _spread_match_key(D, SEA, -2.5)
    p_home = recs[(SEA, -2.5)].sides["cover"].fair_prob
    assert abs(recs[(KC, 2.5)].sides["cover"].fair_prob - (1 - p_home)) < 1e-9


def test_whole_number_lines_are_skipped():
    """A whole line can push at Pinnacle (refund) but loses on Kalshi."""
    out = ps.normalize("nfl", [_matchup()], [_mk(1, "spread", _sp(-3.0), "s;0;s;-3"),
                                             _mk(1, "total", _ou(42.0), "s;0;ou;42")])
    assert out["spread"].records == [] and out["total"].records == []


def test_total_and_team_total():
    out = ps.normalize("nfl", [_matchup()], [
        _mk(1, "total", _ou(43.5), "s;0;ou;43.5"),
        _mk(1, "team_total", _ou(21.5, -110, -106), "s;0;tt;21.5;home", side="home")])
    (t,) = out["total"].records
    assert t.match_key == _total_match_key(D, KC, SEA, 43.5) and t.sides["over"].fair_prob > 0.5
    (tt,) = out["team_total"].records
    assert tt.team == SEA and tt.match_key == _teamtotal_match_key(D, SEA, 21.5)
    assert set(tt.sides) == {"yes", "no"}


def test_only_full_game_open_pregame_markets():
    out = ps.normalize("nfl", [_matchup(1), _matchup(2, live=True)], [
        _mk(1, "moneyline", ML, "s;1;m", period=1),          # 1st half
        _mk(1, "total", _ou(43.5), "s;0;ou;43.5", status="closed"),
        _mk(2, "moneyline", ML, "s;0;m")])                   # live game
    assert all(not v.records for v in out.values())


def test_market_keys_only_unique_per_game():
    """Regression: 'key' repeats across games ('s;0;m' on every game), so
    de-duplicating on it alone kept just one game per league."""
    mus = [_matchup(1), _matchup(2, home="Chicago Bears", away="New England Patriots")]
    out = ps.normalize("nfl", mus, [_mk(1, "moneyline", ML, "s;0;m"), _mk(2, "moneyline", ML, "s;0;m")])
    assert len(out["game"].records) == 2


def test_unresolved_team_rejected_not_guessed():
    out = ps.normalize("nfl", [_matchup(home="Springfield Atoms")], [_mk(1, "moneyline", ML, "s;0;m")])
    assert out["game"].records == [] and out["game"].rejects
