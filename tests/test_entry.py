import pytest

from bot import entry as en

NOW = 1_800_000_000.0


def prop(live=False, **k):
    p = {"key": "E|points-X_1_NBA-game-ou-over", "event_id": "E", "odd_id": "points-X_1_NBA-game-ou-over", "league": "NBA", "game": "A @ B", "live": live, "start": NOW + 3600, "player": "X",
         "stat": "Points", "period": "", "ls_stat": "points", "apps": {}, "quotes": {"pinnacle": [24.5, .56, NOW - 5], "fanduel": [24.5, .54, NOW - 20], "draftkings": [25.5, .50, NOW - 10]}}
    p.update(k)
    return p


def test_price_uses_books_at_exactly_that_number():
    v = en.price(prop(), 24.5, "over", NOW)
    assert abs(v["p"] - .55) < 1e-9 and (v["n"], v["n_sharp"], v["est"]) == (2, 1, False) and v["number"] == 24.5
    assert abs(en.price(prop(), 24.5, "under", NOW)["p"] - .45) < 1e-9


def test_live_is_never_estimated_and_never_old():
    assert en.price(prop(), 23.5, "over", NOW)["est"] and en.price(prop(live=True), 23.5, "over", NOW)["p"] is None
    v = en.price(prop(live=True, quotes={"fanduel": [24.5, .6, NOW - 200], "draftkings": [24.5, .52, NOW - 8]}), 24.5, "over", NOW)
    assert (v["p"], v["n"]) == (.52, 1)                                  # the 200-second-old live price is ignored


def owls(**k):
    pr = {"playerName": "Tyrese Maxey", "category": "points", "line": 24.5, "overPrice": -110, "underPrice": -110, "lastUpdate": "2027-01-15T08:00:00Z"}
    return {"data": [{"gameId": "nba:A@B-1", "isLive": True, "awayTeam": "A", "homeTeam": "B", "commenceTime": "2027-01-15T07:00:00Z",
                      "books": [{"key": "fanduel", "props": [{**pr, **k}, {**pr, "line": 30.5, "overPrice": 300, "underPrice": -420}]}]}]}


def test_owls_live_props():
    q, m = en.from_owls(owls(), "NBA", NOW)
    assert list(q.values()) == [{"fanduel": [24.5, pytest.approx(.5), pytest.approx(1800000000, abs=1)],
                                 "fanduel@30.5": [30.5, pytest.approx(.2124, abs=1e-3), pytest.approx(1800000000, abs=1)]}]
    assert list(m.values())[0]["key"] == "nba:A@B-1|points-TYRESE_MAXEY_1_NBA-game-ou-over"
    b = owls()
    b["data"][0]["isLive"] = False
    assert en.from_owls(b, "NBA", NOW) == ({}, {}) and not en.from_owls(owls(underPrice=None), "NBA", NOW)[0].get("x")


def test_sgo_live_props_land_on_our_event_ids():
    t = {"home": {"names": {"long": "Boston Celtics"}}, "away": {"names": {"long": "Miami Heat"}}}
    bk = lambda o: {"fanduel": {"odds": o, "overUnder": "24.5", "available": True, "lastUpdatedAt": "2027-01-15T08:00:00Z"}, "circa": {"odds": o, "overUnder": "24.5", "available": True, "lastUpdatedAt": "2027-01-15T08:00:00Z"},  # noqa: E731
                    "prizepicks": {"odds": "100", "overUnder": "23.5", "available": True, "lastUpdatedAt": "2027-01-15T08:00:00Z"}}
    o, u = "points-JT_1_NBA-game-ou-over", "points-JT_1_NBA-game-ou-under"
    ev = {"eventID": "sgo1", "leagueID": "NBA", "status": {"live": True, "startsAt": "2027-01-15T07:00:00Z"}, "teams": t, "players": {"JT_1_NBA": {"name": "Jayson Tatum"}},
          "odds": {o: {"oddID": o, "opposingOddID": u, "byBookmaker": bk("-110")}, u: {"oddID": u, "opposingOddID": o, "byBookmaker": bk("-110")}}}
    ours = [{"eventID": "nba:Miami Heat@Boston Celtics-20270115", "status": {"startsAt": "2027-01-15T07:00:00Z"}, "teams": t}]
    p = en.from_sgo([ev], ours)["nba:Miami Heat@Boston Celtics-20270115|" + o]
    assert p["live"] and list(p["quotes"]) == ["fanduel"] and p["apps"]["prizepicks"][0] == 23.5          # Nevada books never live
    assert en.from_sgo([{**ev, "status": {**ev["status"], "ended": True}}], ours) == {}


def leg(k, line=24.5, side="over", **x):
    return {"key": k, "player": k, "stat": "Points", "game": "g" + k, "line": line, "side": side, "mult": 1, "p": .55, "live": False, "start": NOW, **x}


def test_placed_entries_save_settle_and_delete(monkeypatch):
    with pytest.raises(ValueError):
        en.save({"app": "underdog_std", "stake": 10, "payout": 3.5, "legs": [leg("A|o")]})   # an entry needs 2+ (a single is "underdog")
    i = en.save({"app": "underdog", "stake": 10, "payout": 3.5, "legs": [leg("A|o"), leg("B|o", side="under")]})["id"]
    j = en.save({"app": "underdog", "stake": 20, "payout": 3.5, "legs": [leg("A|o"), leg("B|o")]})["id"]
    ev = [{"eventID": "A", "odds": {"o": {"score": 30}}}, {"eventID": "B", "odds": {"o": {"score": 20}}}]
    assert en.settle(NOW + 4 * 3600, fetch=lambda ids: ev) == 2
    r = {e["id"]: e for e in en.placed()["entries"]}
    assert (r[i]["result"], r[i]["won"], r[j]["result"]) == ("won", 35.0, "lost") and abs(r[i]["chance"] - .55 ** 2) < 1e-9
    k = en.save({"app": "sleeper", "stake": 5, "payout": 3, "legs": [leg("A|o", line=30.0), leg("B|o", side="under")]})["id"]
    en.settle(NOW + 4 * 3600, fetch=lambda ids: ev)
    assert next(e for e in en.placed()["entries"] if e["id"] == k)["result"] == "check"
    en.delete(k)
    assert len(en.placed()["entries"]) == 2
