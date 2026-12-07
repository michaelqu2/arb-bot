"""bot/owls_feed.py: Owls Insight board -> screener events, Kalshi prices, grading."""
import pytest

from bot import ev_screener as es
from bot import owls_feed as of


def _ev(book_key, home="Tampa Bay Buccaneers", away="Carolina Panthers", markets=None, eid=None,
        start="2026-12-01T01:15:00Z", status="scheduled", updated="2026-11-30T04:00:00Z"):
    return {"id": "1", "eventId": eid or f"nfl:{away}@{home}-20261201", "home_team": home, "away_team": away,
            "commence_time": start, "status": status,
            "bookmakers": [{"key": book_key, "last_update": updated, "markets": markets or [
                {"key": "h2h", "outcomes": [{"name": home, "price": -180}, {"name": away, "price": 155}]},
                {"key": "spreads", "outcomes": [{"name": home, "price": -110, "point": -3.5},
                                                {"name": away, "price": -110, "point": 3.5}]},
                {"key": "totals", "outcomes": [{"name": "Over", "price": -105, "point": 44.5},
                                               {"name": "Under", "price": -115, "point": 44.5}]}]}]}


def test_board_becomes_one_event_with_every_books_prices():
    board = {"pinnacle": [_ev("pinnacle")], "fanduel": [_ev("fanduel")], "hardrock": [_ev("hardrock")]}
    [e] = of.build_events("NFL", board, now=0)
    assert e["eventID"] == "nfl:Carolina Panthers@Tampa Bay Buccaneers-20261201"
    assert e["teams"]["home"]["names"]["long"] == "Tampa Bay Buccaneers"
    o = e["odds"]
    assert set(o["points-home-game-ml-home"]["byBookmaker"]) == {"pinnacle", "fanduel", "hardrockbet"}
    assert o["points-home-game-ml-home"]["byBookmaker"]["pinnacle"]["odds"] == "-180"
    assert o["points-away-game-sp-away"]["byBookmaker"]["fanduel"]["spread"] == 3.5
    assert o["points-home-game-sp-home"]["byBookmaker"]["fanduel"]["spread"] == -3.5
    assert o["points-all-game-ou-under"]["byBookmaker"]["pinnacle"]["overUnder"] == 44.5
    assert o["points-all-game-ou-over"]["bookOverUnder"] == 44.5
    # the screener pairs both sides of each line
    assert es.opposing_id("points-home-game-sp-home", o["points-home-game-sp-home"]) == "points-away-game-sp-away"


def test_outcome_not_exactly_a_team_is_skipped_not_guessed():
    bad = _ev("fanduel", markets=[{"key": "h2h", "outcomes": [{"name": "Tampa Bay", "price": -180},
                                                               {"name": "Carolina Panthers", "price": 155}]}])
    assert of.build_events("NFL", {"fanduel": [bad]}, now=0) == []


def test_same_id_different_teams_never_merge_and_newest_copy_wins():
    a = _ev("fanduel", updated="2026-11-30T04:00:00Z")
    b = _ev("fanduel", updated="2026-11-30T04:05:00Z", markets=[
        {"key": "h2h", "outcomes": [{"name": "Tampa Bay Buccaneers", "price": -200},
                                    {"name": "Carolina Panthers", "price": 170}]}])
    other = _ev("draftkings", home="Miami Dolphins", away="Denver Broncos",
                eid="nfl:Carolina Panthers@Tampa Bay Buccaneers-20261201")
    [e] = of.build_events("NFL", {"fanduel": [a, b], "draftkings": [other]}, now=0)
    assert e["odds"]["points-home-game-ml-home"]["byBookmaker"]["fanduel"]["odds"] == "-200"
    assert "draftkings" not in e["odds"]["points-home-game-ml-home"]["byBookmaker"]


def test_pinnacle_start_time_and_live_status():
    board = {"fanduel": [_ev("fanduel", start="2026-12-01T01:20:00Z", status="live")],
             "pinnacle": [_ev("pinnacle", start="2026-12-01T01:15:00Z")]}
    [e] = of.build_events("NFL", board, now=0)
    assert e["status"]["startsAt"] == "2026-12-01T01:15:00Z" and e["status"]["live"] is True


def test_screener_finds_an_edge_on_owls_events():
    sharp = _ev("pinnacle", markets=[{"key": "h2h", "outcomes": [{"name": "Tampa Bay Buccaneers", "price": -150},
                                                                  {"name": "Carolina Panthers", "price": 140}]}])
    soft = _ev("fanduel", markets=[{"key": "h2h", "outcomes": [{"name": "Tampa Bay Buccaneers", "price": -120},
                                                                {"name": "Carolina Panthers", "price": 100}]}])
    [e] = of.build_events("NFL", {"pinnacle": [sharp], "fanduel": [soft]}, now=0)
    bets, _ = es.scan_event(e, sharp_books=["pinnacle"], now=0)
    tb = [b for b in bets if b["book"] == "fanduel" and b["odd_id"] == "points-home-game-ml-home"]
    assert tb and tb[0]["ev"] > 0


def test_kalshi_rung_kept_is_the_one_at_the_sharp_line(monkeypatch):
    from bot import kalshi_map
    [e] = of.build_events("NFL", {"pinnacle": [_ev("pinnacle")]}, now=0)
    eid = e["eventID"]
    quotes = [{"event_id": eid, "odd_id": "points-all-game-ou-over", "line": 43.5, "ref": "T43", "side": "yes"},
              {"event_id": eid, "odd_id": "points-all-game-ou-over", "line": 44.5, "ref": "T44", "side": "yes"},
              {"event_id": eid, "odd_id": "points-home-game-ml-home", "line": None, "ref": "G", "side": "yes"},
              {"event_id": eid, "odd_id": "points-away-game-ml-away", "line": None, "ref": "GX", "side": "yes"}]
    monkeypatch.setattr(kalshi_map.KMAP, "quotes", lambda evs, now=None: quotes)
    monkeypatch.setattr(kalshi_map.KMAP, "markets", {"NFL": {"x": [
        {"ticker": "T43", "yes_ask_dollars": "0.60"}, {"ticker": "T44", "yes_ask_dollars": "0.52"},
        {"ticker": "G", "yes_ask_dollars": "0.63"}, {"ticker": "GX", "yes_ask_dollars": "0.995"}]}})
    monkeypatch.setattr(kalshi_map.KMAP, "ts", 100.0)
    assert of.add_kalshi([e], now=100) == 2
    k = e["odds"]["points-all-game-ou-over"]["byBookmaker"]["kalshi_bot"]
    assert k["overUnder"] == 44.5 and k["kalshiTicker"] == "T44"
    assert 1 / es.american_to_decimal(k["odds"]) == pytest.approx(0.52, abs=1e-3)   # raw ask, fee charged later
    assert "kalshi_bot" not in e["odds"]["points-away-game-ml-away"]["byBookmaker"]  # 0.995: no real price


def test_owls_ids_and_grading_a_finished_game():
    from bot import screener_sim as ss
    assert of.is_owls_id("nba:New Orleans Pelicans@Portland Trail Blazers-20261129")
    assert not of.is_owls_id("Ux36DHBCYx78wv6CwQ1g")
    g = {"eventId": "nba:A@B-20261129", "homeTeam": "B", "awayTeam": "A", "homeScore": 112, "awayScore": 109,
         "periodScores": [{"period": "Q1", "home": 25, "away": 23}, {"period": "Q2", "home": 25, "away": 31},
                          {"period": "Q3", "home": 25, "away": 28}, {"period": "Q4", "home": 37, "away": 27}]}
    e = of.scored_event(g)
    assert ss.grade({"odd_id": "points-home-game-ml-home", "bet_type": "ml", "line": None}, e)[0] == "win"
    assert ss.grade({"odd_id": "points-away-game-sp-away", "bet_type": "sp", "line": 2.5}, e)[0] == "loss"
    assert ss.grade({"odd_id": "points-away-game-sp-away", "bet_type": "sp", "line": 3}, e)[0] == "push"
    assert ss.grade({"odd_id": "points-all-1h-ou-under", "bet_type": "ou", "line": 105.5}, e)[0] == "win"
    assert ss.grade({"odd_id": "points-all-2h-ou-over", "bet_type": "ou", "line": 100.5}, e) == ("void", "no score")
    assert of.scored_event({**g, "homeScore": None}) is None       # no final yet: not gradeable


def test_budget_paces_to_last_the_month(monkeypatch):
    from bot import owls_client as oc
    monkeypatch.setitem(oc._state, "remaining_month", 600)
    monkeypatch.setitem(oc._state, "reset_month", 60 * 300.0)      # 300 minutes left
    monkeypatch.setitem(oc._state, "remaining_minute", 100)
    monkeypatch.setitem(oc._state, "recent", [])
    assert oc.allowed_per_minute(now=0) == 2.0
    assert oc.budget_ok(now=0) and oc.budget_ok(now=1) and not oc.budget_ok(now=2)


def test_vegas_books_left_out_of_live_games_and_deeplinks_kept():
    mk = [{"key": "h2h", "outcomes": [{"name": "Tampa Bay Buccaneers", "price": -180, "deepLink": "https://dk/slip1"},
                                      {"name": "Carolina Panthers", "price": 155}]}]
    board = {"circa": [_ev("circa", status="live")], "draftkings": [_ev("draftkings", status="live", markets=mk)]}
    [e] = of.build_events("NFL", board, now=0)
    bb = e["odds"]["points-home-game-ml-home"]["byBookmaker"]
    assert "circa" not in bb and bb["draftkings"]["deeplink"] == "https://dk/slip1"
    assert "deeplink" not in e["odds"]["points-away-game-ml-away"]["byBookmaker"]["draftkings"]
    [pre] = of.build_events("NFL", {"circa": [_ev("circa")]}, now=0)          # pre-game: Circa kept
    assert "circa" in pre["odds"]["points-home-game-ml-home"]["byBookmaker"]


def test_reference_line_comes_from_the_sharp_books():
    def tot(book, pt):
        return _ev(book, markets=[{"key": "totals", "outcomes": [{"name": "Over", "price": -110, "point": pt},
                                                                 {"name": "Under", "price": -110, "point": pt}]}])
    board = {"pinnacle": [tot("pinnacle", 45.5)], "fanduel": [tot("fanduel", 44.5)],
             "draftkings": [tot("draftkings", 44.5)], "betmgm": [tot("betmgm", 44.5)]}
    [e] = of.build_events("NFL", board, now=0)
    assert e["odds"]["points-all-game-ou-over"]["bookOverUnder"] == 45.5      # Pinnacle's, not the majority's


def test_bots_sharp_client_reads_owls(monkeypatch):
    from bot import sharp_odds_client as sgo
    monkeypatch.setattr(sgo, "_owls_mode", lambda: True)
    [e] = of.build_events("NFL", {"pinnacle": [_ev("pinnacle")]}, now=0)
    monkeypatch.setattr(of, "fetch_league", lambda lg, now=None: [e] if lg == "NFL" else [])
    monkeypatch.setattr(of, "fetch_finished", lambda ids: [{"eventID": i, "status": {"finalized": True}} for i in ids])
    assert [x["eventID"] for x in sgo.iter_events("nfl", odds_available=True)] == [e["eventID"]]
    assert list(sgo.iter_events("tennis_atp", odds_available=True)) == []
    got = sgo.get_events_by_ids([e["eventID"], "nfl:A@B-20261101"])
    assert got[0] is e and got[1]["eventID"] == "nfl:A@B-20261101"      # on the board / finished


class _Resp:
    def __init__(self, body, remaining=1000):
        self.status_code, self._b = 200, body
        self.headers = {"x-ratelimit-remaining-month": str(remaining), "x-ratelimit-remaining-minute": "300",
                        "x-ratelimit-reset-month": "2099-01-01T00:00:00.000Z"}

    def json(self):
        return self._b

    def raise_for_status(self):
        pass


def test_shared_cache_serves_every_process_one_copy(monkeypatch):
    from bot import owls_client as oc
    calls = []
    monkeypatch.setenv("OWLS_API_KEY", "k")
    monkeypatch.setattr(oc.requests, "get", lambda *a, **k: calls.append(1) or _Resp({"n": len(calls)}))
    assert oc.get("/x", cache_s=60, a=1) == {"n": 1}
    oc._state.update(recent=[])                         # a second process: empty memory, same files
    assert oc.get("/x", cache_s=60, a=1) == {"n": 1} and len(calls) == 1
    assert oc.get("/x", cache_s=60, a=2) == {"n": 2}    # other params = other copy


def test_spent_budget_serves_the_last_copy_or_raises(monkeypatch):
    import pytest
    from bot import owls_client as oc
    monkeypatch.setenv("OWLS_API_KEY", "k")
    monkeypatch.setattr(oc.requests, "get", lambda *a, **k: _Resp({"v": 1}))
    oc.get("/y", cache_s=1)
    monkeypatch.setattr(oc, "_budget_ok_locked", lambda now, low=False: False)
    import time
    time.sleep(1.1)
    assert oc.get("/y", cache_s=1) == {"v": 1}           # stale, but better than nothing
    with pytest.raises(RuntimeError):
        oc.get("/never-fetched", cache_s=1)


def test_prop_scores_grade_player_props():
    from bot import screener_sim as ss
    ev = of.scored_event({"eventId": "nfl:A@B-20261129", "homeScore": 20, "awayScore": 17})
    of.add_prop_scores(ev, "nfl", [
        {"playerName": "Aaron Jones Sr.", "category": "rushing_yards", "actual": 61, "status": "ok"},
        {"playerName": "Aaron Jones Sr.", "category": "receiving_yards", "actual": 14, "status": "ok"},
        {"playerName": "Aaron Jones Sr.", "category": "rushing_tds", "actual": 0, "status": "ok"},
        {"playerName": "Aaron Jones Sr.", "category": "receiving_tds", "actual": 1, "status": "ok"},
        {"playerName": "Sat Out", "category": "rushing_yards", "actual": None, "status": "dnp"}])
    g = lambda odd, line: ss.grade({"odd_id": odd, "bet_type": odd.split("-")[-2], "line": line}, ev)[0]  # noqa: E731
    assert g("rushing_yards-AARON_JONES_1_NFL-game-ou-over", 55.5) == "win"
    assert g("rushing+receiving_yards-AARON_JONES_1_NFL-game-ou-under", 74.5) == "loss"     # 75 total
    assert g("touchdowns-AARON_JONES_1_NFL-game-yn-yes", None) == "win"
    assert g("touchdowns-AARON_JONES_1_NFL-game-ou-under", 0.5) == "loss"
    assert g("rushing_yards-SAT_OUT_1_NFL-game-ou-over", 20.5)[0:4] == "void"               # didn't play


def test_tennis_results_join_by_player_and_keep_the_boards_order():
    from bot import owls_feed as f
    assert f.tennis_same_player("Daniel Dutra da Silva", "Dutra Da Silva D.")
    assert f.tennis_same_player("Sergio Luis Hernandez Ramirez", "Hernandez R. S. L.")
    assert f.tennis_same_player("Anna-Lena Friedsam", "Friedsam A-L.") or f.tennis_same_player("Anna-Lena Friedsam", "Friedsam A.")
    assert not f.tennis_same_player("Venus Williams", "Williams S.")
    assert not f.tennis_same_player("Diego Fernandez Flores", "Flores J.")
    assert not f.tennis_same_player("Shuai Zhang", "Zhang")                 # no initial: not proof
    g = {"homeTeam": "Kuhar M.", "awayTeam": "Dutra Da Silva D.", "homeScore": 2, "awayScore": 0,
         "gameDate": "2026-11-30T00:00:00.000Z"}
    i = "tennis:Matt Kuhar@Daniel Dutra da Silva-20261130"                  # away@home: swapped vs the archive
    e = f.tennis_result(i, [g])
    assert e["eventID"] == i
    assert e["odds"]["points-away-game-ml-away"]["score"] == 2             # Kuhar won
    assert e["odds"]["points-home-game-ml-home"]["score"] == 0
    assert f.tennis_result(i, [dict(g, homeScore=1)]) is None               # retired part-way
    assert f.tennis_result(i, [dict(g, gameDate="2026-11-27T00:00:00.000Z")]) is None
    assert f.tennis_result(i, [g, dict(g, homeScore=0, awayScore=2)]) is None   # two different results
    assert f.tennis_result(i, [dict(g, homeTeam="Kuhar M./Li A.")]) is None


def test_live_boards_refresh_fast_only_while_the_budget_allows(monkeypatch):
    from bot import owls_feed as f
    ev = {"status": {"live": True}}
    monkeypatch.setattr(f, "_cache", {"NBA": (0, [ev]), "ATP": (0, [ev]), "WTA": (0, [ev]), "NFL": (0, [{"status": {"live": False}}])})
    monkeypatch.setattr(f, "LIVE_REFETCH_S", 12.0)       # the code default (.env may set it lower)
    monkeypatch.setattr(f.owls_client, "allowed_per_minute", lambda: 70.0)
    assert f.live_refetch_s() == 12                      # 2 boards (ATP/WTA share one)
    monkeypatch.setattr(f.owls_client, "allowed_per_minute", lambda: 7.0)
    assert 30 < f.live_refetch_s() <= 55
    monkeypatch.setattr(f.owls_client, "allowed_per_minute", lambda: 2.0)
    assert f.live_refetch_s() == 55
