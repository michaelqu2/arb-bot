"""bot/cdna_map.py - Crypto.com's order books on the screener's bets."""
import pytest

from bot import cdna_map as c
from bot import exchange_depth as xd
from bot import owls_books as ob

NOW = ob._ts("2026-11-30T12:00:00Z")
START = "2026-12-01T00:00:00Z"


def _m(sym, group, oc, line=None, typ=None, title=None, per="Full Game"):
    return {"symbol": sym, "group": group, "outcomeType": oc, "line": line, "marketGroupTypeName": typ, "title": title, "periodType": per}


def _fm(**mk):
    base = {"moneyline": [_m("MH", "moneyline", "HOME", typ="Winner", title="Detroit Pistons"),
                          _m("MA", "moneyline", "AWAY", typ="Winner", title="Denver Nuggets")],
            "spread": [_m("SH", "spread", "HOME", -1.5, "Spread", "Detroit Pistons"), _m("SA", "spread", "AWAY", -1.5, "Spread", "Denver Nuggets")],
            "over_and_under": [_m("T", "over_and_under", "OVER", 218.5, "Total Points")],
            "player_prop_milestone": [_m("P1", "x", "OVER", 24.5, "Total Points", "Nikola Jokic"), _m("P2", "x", "OVER", 29.5, "Total Points", "Nikola Jokic"),
                                      _m("PQ", "x", "OVER", 24.5, "Total Points", "Nikola Jokic", per="1st Half"),
                                      _m("PX", "x", "OVER", 24.5, "Total Deflections", "Nikola Jokic")]}
    return {"isMatchupEvent": True, "startTime": ob._ts(START) * 1000, "markets": {**base, **mk},
            "matchupProps": {"sideA": {"name": "Denver Nuggets", "homeAway": "AWAY"}, "sideB": {"name": "Detroit Pistons", "homeAway": "HOME"}}}


def _ev(live=False):
    return {"eventID": "E", "leagueID": "NBA", "status": {"startsAt": START, "live": live, "started": live}, "odds": {},
            "teams": {"home": {"names": {"long": "Detroit Pistons"}}, "away": {"names": {"long": "Denver Nuggets"}}}}


def test_every_contract_names_the_bet_its_yes_and_no_really_are():
    k = c.parse_event("NBA", _fm())["contracts"]
    assert k["MH"] == [("points-home-game-ml-home", "yes", None), ("points-away-game-ml-away", "no", None)]
    assert k["SH"] == [("points-home-game-sp-home", "yes", -1.5), ("points-away-game-sp-away", "no", 1.5)]
    assert k["SA"] == [("points-away-game-sp-away", "yes", -1.5), ("points-home-game-sp-home", "no", 1.5)]
    assert k["T"] == [("points-all-game-ou-over", "yes", 218.5), ("points-all-game-ou-under", "no", 218.5)]
    assert k["P1"][0] == ("points-NIKOLA_JOKIC_1_NBA-game-ou-over", "yes", 24.5)
    assert "PQ" not in k and "PX" not in k


def test_unexpected_contracts_are_skipped():
    bad = _fm(moneyline=[_m("MH", "moneyline", "HOME", typ="Winner", title="Denver Nuggets")],         # title isn't the home team
              spread=[_m("S1", "spread", "HOME", 1.5, "Spread", "Detroit Pistons"),                     # not a "wins by more than" line
                      _m("S2", "spread", "HOME", -2, "Spread", "Detroit Pistons")],                      # whole number (pushes)
              over_and_under=[_m("T1", "x", "OVER", 218.5, "Total Points"), _m("T2", "x", "OVER", 218.5, "Total Points")],  # same bet twice
              player_prop_milestone=[])
    assert c.parse_event("NBA", bad) is None
    assert c.parse_event("NBA", {**_fm(), "isMatchupEvent": False}) is None


def _book(yes, no):
    f = lambda rows: {"asks": [{"price": str(p), "size": str(q)} for p, q in rows], "bids": []}  # noqa: E731
    return {"live": True, "yes": f(yes), "no": f(no)}


@pytest.fixture
def cd(monkeypatch):
    x = c.Cdna()
    monkeypatch.setattr(c, "CDNA", x)
    monkeypatch.setattr(x, "refresh", lambda lg, now: None)
    x.meta[("NBA", "1")] = (NOW, c.parse_event("NBA", _fm()))
    for sym, y, n in (("MH", [(0.53, 45000), (0.54, 9)], [(0.48, 100)]), ("MA", [(0.48, 5)], [(0.52, 20)]),
                      ("SH", [(0.51, 100)], [(0.50, 70)]), ("P1", [(0.55, 40)], [(0.47, 50)]), ("P2", [(0.35, 40)], [(0.67, 50)])):
        x.books[sym] = (NOW, c.ladders(_book(y, n)))
    return x


def _full():
    ev = _ev()
    for odd in ("points-home-game-ml-home", "points-away-game-ml-away", "points-home-game-sp-home", "points-away-game-sp-away",
                "points-NIKOLA_JOKIC_1_NBA-game-ou-over"):
        ev["odds"][odd] = {"byBookmaker": {}}
    for odd, ln in (("points-home-game-sp-home", -1.5), ("points-away-game-sp-away", 1.5)):
        ev["odds"][odd]["byBookmaker"]["pinnacle"] = {"odds": "-105", "spread": ln}
    ev["odds"]["points-NIKOLA_JOKIC_1_NBA-game-ou-over"]["byBookmaker"]["pinnacle"] = {"odds": "-110", "overUnder": 29.5}
    return ev


def test_prices_take_the_cheaper_moneyline_contract_and_the_sharp_rung(cd):
    ev = _full()
    ev["odds"]["points-home-game-sp-home"]["byBookmaker"]["underdogpredict"] = {"odds": "-108", "spread": -1.5}
    assert c.add_prices([ev], NOW) == 5
    b = lambda o: ev["odds"][o]["byBookmaker"]["cdna"]  # noqa: E731
    assert (b("points-home-game-ml-home")["cdnaSymbol"], b("points-home-game-ml-home")["cdnaSide"]) == ("MA", "no")   # 0.52 < 0.53
    assert (b("points-away-game-sp-away")["cdnaSymbol"], b("points-away-game-sp-away")["spread"]) == ("SH", 1.5)
    assert b("points-NIKOLA_JOKIC_1_NBA-game-ou-over")["overUnder"] == 29.5
    assert "underdogpredict" not in ev["odds"]["points-home-game-sp-home"]["byBookmaker"]      # the same book


def test_no_prices_on_live_games_or_old_books(cd):
    ev = _full()
    ev["status"].update(live=True, started=True)
    assert c.add_prices([ev], NOW) == 0
    assert c.add_prices([_full()], NOW + 600) == 0


def test_depth_is_read_for_the_exact_contract_and_side(cd):
    ev = _full()
    c.add_prices([ev], NOW)
    bet = {"book": "cdna", "event_id": "E", "odd_id": "points-home-game-ml-home", "line": None, "fair_p": 0.6, "decimal": 1 / 0.52, "ev": 0.1}
    xd.attach([bet], c.depth_quotes([ev]), lambda b: 0.07, NOW)
    assert bet["liq"]["ok"] and bet["liq"]["ref"] == "MA" and bet["liq"]["side"] == "no" and bet["liq"]["top_qty"] == 20


def test_the_fee_is_added_to_the_raw_price():
    from bot import ev_screener as es
    assert es.eff_decimal("cdna", 2.0) == pytest.approx(1 / (0.5 + 0.07 * 0.25))
