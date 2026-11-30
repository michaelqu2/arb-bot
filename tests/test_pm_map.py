"""bot/pm_map.py + bot/pm_live_books.py: Polymarket US moneylines on the screener, live."""
import pytest

from bot import ev_screener as es
from bot import owls_feed as of
from bot import pm_live_books as plb
from bot import pm_map

WORDS = "Overtime is included"


def _screener_event(home="Houston Rockets", away="Los Angeles Lakers", start="2026-12-01T00:30:00Z"):
    ev = {"home_team": home, "away_team": away, "commence_time": start, "status": "scheduled",
          "eventId": f"nba:{away}@{home}-20261201",
          "bookmakers": [{"key": "pinnacle", "markets": [{"key": "h2h", "outcomes": [
              {"name": home, "price": -150}, {"name": away, "price": 130}]}]}]}
    return of.build_events("NBA", {"pinnacle": [ev]}, now=0)[0]


def _pm_event(long_team=("Los Angeles Lakers", "away"), short_team=("Houston Rockets", "home"),
              start="2026-12-01T00:30:00Z", desc="This market will settle to the winner of ... Overtime is included if played."):
    side = lambda long_, t: {"long": long_, "team": {"name": t[0], "ordering": t[1]}}  # noqa: E731
    return {"slug": "nba-lal-hou", "startTime": start, "markets": [
        {"slug": "aec-nba-lal-hou", "sportsMarketType": "basketball_team_full_game_winner", "description": desc,
         "marketSides": [side(True, long_team), side(False, short_team)]}]}


def test_moneyline_sides_come_from_team_names():
    e = _screener_event()
    q = {(x["odd_id"], x["side"]) for x in pm_map.match_events([_pm_event()], [e], WORDS)}
    assert q == {("points-away-game-ml-away", "long"), ("points-home-game-ml-home", "short")}


def test_rejects_ordering_disagreement_wrong_terms_and_ambiguity():
    e = _screener_event()
    assert pm_map.match_events([_pm_event(long_team=("Los Angeles Lakers", "home"),
                                          short_team=("Houston Rockets", "away"))], [e], WORDS) == []
    assert pm_map.match_events([_pm_event(desc="settles on regulation time only")], [e], WORDS) == []
    assert pm_map.match_events([_pm_event(start="2026-12-02T00:30:00Z")], [e], WORDS) == []   # other day
    twin = {**_screener_event(), "eventID": "dup"}
    assert pm_map.match_events([_pm_event()], [e, twin], WORDS) == []


class _FakeLive:
    def __init__(self, lad): self.lad, self.wanted = lad, set()
    def want(self, slugs, now=None): self.wanted |= set(slugs)
    def ladders(self, s): return self.lad.get(s)


def test_live_book_prices_and_the_bots_copy_doesnt_overwrite(monkeypatch):
    from bot import ev_bridge
    e = _screener_event()
    monkeypatch.setattr(pm_map.PM, "_list", lambda lg, now: [_pm_event()])
    fake = _FakeLive({"aec-nba-lal-hou": {"long": [(0.44, 300.0)], "short": [(0.58, 120.0)]}})
    monkeypatch.setattr(plb, "LIVE", fake)
    assert of.add_polymarket([e], now=1000) == 2
    away = e["odds"]["points-away-game-ml-away"]["byBookmaker"]["polymarket_bot"]
    assert 1 / es.american_to_decimal(away["odds"]) == pytest.approx(0.44, abs=1e-3) and away["liveBook"]
    old = [{"venue": "polymarket_bot", "event_id": e["eventID"], "odd_id": "points-away-game-ml-away",
            "line": None, "ask": 0.30, "ts": 900, "ref": "x", "side": "long"}]
    ev_bridge.overlay([e], old)
    assert 1 / es.american_to_decimal(e["odds"]["points-away-game-ml-away"]["byBookmaker"]["polymarket_bot"]["odds"]) == \
        pytest.approx(0.44, abs=1e-3)


def test_depth_reads_prefer_live_polymarket_books(monkeypatch):
    from bot import exchange_depth as xd
    monkeypatch.setattr(plb, "LIVE", _FakeLive({"a": {"long": [(0.4, 5.0)], "short": []}}))
    monkeypatch.setattr(xd, "_pm_read", lambda *a, **k: (_ for _ in ()).throw(AssertionError("socket read used")))
    assert xd._pm_fetch(["a"]) == {"a": {"long": [(0.4, 5.0)], "short": []}}


# --- stage 2: spreads / totals / team totals / props of a matched game -------------------

def _full_event(extra):
    lak = {"id": 24, "name": "Los Angeles Lakers", "ordering": "away"}
    hou = {"id": 25, "name": "Houston Rockets", "ordering": "home"}
    winner = {"slug": "aec", "sportsMarketType": "basketball_team_full_game_winner",
              "description": "settle to the winner of ... Overtime is included if played.",
              "marketSides": [{"long": True, "team": lak}, {"long": False, "team": hou}]}
    return {"slug": "nba-lal-hou", "startTime": "2026-12-01T00:30:00Z", "markets": [winner] + extra}, lak, hou


def _mk(slug, desc, long_desc, short_desc, long_team=None, short_team=None, line=None):
    return {"slug": slug, "sportsMarketType": "x", "line": line, "description": desc,
            "marketSides": [{"long": True, "description": long_desc, "team": long_team},
                            {"long": False, "description": short_desc, "team": short_team}]}


OT = " in the X vs Y professional basketball game scheduled for ... Overtime is included if played."


def test_spreads_both_orientations_totals_team_totals_props():
    e = _screener_event()
    e["players"] = {"KYRIE_IRVING_1_NBA": {"name": "Kyrie Irving"}}
    _, lak, hou = _full_event([])
    pe, _, _ = _full_event([
        _mk("s1", "This market will settle to Yes if Los Angeles Lakers covers a +6.5 point spread" + OT, "+6.50", "-6.50", lak, hou, 6.5),
        _mk("s2", "This market will settle to Yes if Houston Rockets covers a -3.5 point spread" + OT, "-3.50", "+3.50", hou, lak, -3.5),
        _mk("t1", "This market will settle to Yes if A and B combine for over 220.5 points" + OT, "Over", "Under", line=220.5),
        _mk("tt", "This market will settle to Yes if HOU Rockets scores over 110.5 points" + OT, "Over", "Under", hou, hou, 110.5),
        _mk("h1", "This market will settle to Yes if A and B combine for over 110.5 points in the first half of the X vs Y game",
            "Over", "Under", line=110.5),
        _mk("pr", "This market will settle to Yes if Kyrie Irving records 6 or more assists" + OT, "Yes", "No", lak, lak, 6),
    ])
    q = {(x["odd_id"], x["line"], x["side"], x["ref"]) for x in pm_map.match_events([pe], [e], WORDS)}
    assert ("points-away-game-sp-away", 6.5, "long", "s1") in q and ("points-home-game-sp-home", -6.5, "short", "s1") in q
    assert ("points-home-game-sp-home", -3.5, "long", "s2") in q and ("points-away-game-sp-away", 3.5, "short", "s2") in q
    assert ("points-all-game-ou-over", 220.5, "long", "t1") in q and ("points-all-game-ou-under", 220.5, "short", "t1") in q
    assert ("points-home-game-ou-over", 110.5, "long", "tt") in q
    assert ("points-all-1h-ou-under", 110.5, "short", "h1") in q
    assert ("assists-KYRIE_IRVING_1_NBA-game-ou-over", 5.5, "long", "pr") in q


def test_stage2_traps_are_skipped():
    e = _screener_event()
    _, lak, hou = _full_event([])
    pe, _, _ = _full_event([
        # side labels disagree with the sentence's line
        _mk("bad1", "This market will settle to Yes if Los Angeles Lakers covers a +6.5 point spread" + OT, "-6.50", "+6.50", lak, hou),
        # the named team is not the long side's team
        _mk("bad2", "This market will settle to Yes if Houston Rockets covers a +6.5 point spread" + OT, "+6.50", "-6.50", lak, hou),
        # second half / fourth quarter: overtime treatment not handled
        _mk("bad3", "This market will settle to Yes if A and B combine for over 100.5 points in the second half of the X game. "
            "Overtime is included if played.", "Over", "Under", line=100.5),
        _mk("bad4", "This market will settle to Yes if A and B combine for over 50.5 points in the fourth quarter of the X game",
            "Over", "Under", line=50.5),
        # full game without the overtime clause
        _mk("bad5", "This market will settle to Yes if A and B combine for over 220.5 points in the X game", "Over", "Under", line=220.5),
        # player not in the game's props
        _mk("bad6", "This market will settle to Yes if Someone Else records 6 or more assists" + OT, "Yes", "No", lak, lak, 6),
    ])
    q = [x for x in pm_map.match_events([pe], [e], WORDS) if not x["odd_id"].endswith(("ml-away", "ml-home"))]
    assert q == []


def test_ladder_keeps_the_rung_at_the_sharp_line(monkeypatch):
    e = _screener_event()
    e["odds"]["points-all-game-ou-over"] = {"byBookmaker": {"pinnacle": {"odds": "-110", "overUnder": 221.5}}}
    e["odds"]["points-all-game-ou-under"] = {"byBookmaker": {"pinnacle": {"odds": "-110", "overUnder": 221.5}}}
    quotes = [{"venue": "polymarket_bot", "event_id": e["eventID"], "odd_id": "points-all-game-ou-over", "line": L,
               "ref": f"t{L}", "side": "long"} for L in (219.5, 221.5, 223.5)]
    monkeypatch.setattr(pm_map.PM, "quotes", lambda evs, now=None: quotes)
    fake = _FakeLive({f"t{L}": {"long": [(0.4 + L / 10000, 50.0)], "short": []} for L in (219.5, 221.5, 223.5)})
    monkeypatch.setattr(plb, "LIVE", fake)
    assert of.add_polymarket([e], now=1) == 1
    pm = e["odds"]["points-all-game-ou-over"]["byBookmaker"]["polymarket_bot"]
    assert pm["overUnder"] == 221.5 and pm["pmSlug"] == "t221.5" and fake.wanted == {"t221.5"}
