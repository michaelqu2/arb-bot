import pytest

from bot import owls_realtime as rt


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(rt, "_state", {})
    monkeypatch.setattr(rt, "STATUS_FILE", str(tmp_path / "s.jsonl"))
    monkeypatch.setattr(rt, "ON", True)


NOW = 1_796_000_000.0
MS = lambda s: int((NOW - s) * 1000)  # noqa: E731
EID = "nba:A Town@B City-20261130"


def _ev(live=True):
    def e(am, **k):
        return {"byBookmaker": {"pinnacle": {"odds": am, "lastUpdatedAt": "x", **k}, "fanduel": {"odds": "-105", **k}}}
    return {"eventID": EID, "status": {"live": live, "startsAt": "2026-11-30T20:00:00Z"},
            "teams": {"home": {"names": {"long": "B City"}}, "away": {"names": {"long": "A Town"}}},
            "odds": {"points-home-game-ml-home": e("+100"), "points-away-game-ml-away": e("-120"),
                     "points-all-game-ou-over": e("-110", overUnder=210.5), "points-all-game-ou-under": e("-110", overUnder=210.5)}}


def _rt(phase="live", seen=2, **mk):
    return {"eventId": EID, "home_team": "B City", "away_team": "A Town", "phase": phase, "isLive": True,
            "bookmakers": [{"key": "pinnacle", "markets": [
                {"key": "h2h", "last_update": MS(500), "last_seen": MS(seen), **mk,
                 "outcomes": [{"name": "B City", "price": -300}, {"name": "A Town", "price": 250}]}]}]}


def _body(*ev, **meta):
    return {"success": True, "data": list(ev), "meta": {"source": "pinnacle", "available": True, "freshness": {"stale": False}, **meta}}


def test_down_feed_is_not_used_and_rechecked_only_every_5_minutes(monkeypatch):
    calls = []
    down = {"success": True, "data": [], "meta": {"available": False, "source": "pinnacle", "freshness": {"stale": True}}}
    replies = [down, _body(_rt())]
    monkeypatch.setattr(rt.owls_client, "get", lambda *a, **k: calls.append(1) or replies[len(calls) - 1])
    assert rt.read("nba", True, NOW) is None
    assert rt.read("nba", True, NOW + 60) is None and len(calls) == 1
    assert rt.read("nba", True, NOW + 301) is not None       # back by itself
    assert "true" in open(rt.STATUS_FILE).read()
    assert rt.status(NOW + 302)["up"] == ["nba"]


def test_up_feed_replaces_pinnacle_only_and_is_dated_when_last_confirmed():
    ev = _ev()
    n = rt.apply("NBA", [ev], _body(_rt()), NOW)
    h = ev["odds"]["points-home-game-ml-home"]["byBookmaker"]
    assert h["pinnacle"]["odds"] == "-300" and h["pinnacle"]["realtime"] and h["fanduel"]["odds"] == "-105"
    from bot.owls_feed import _ts
    assert abs(_ts(h["pinnacle"]["lastUpdatedAt"]) - (NOW - 2)) < 0.01
    assert ev["odds"]["points-away-game-ml-away"]["byBookmaker"]["pinnacle"]["odds"] == "+250"
    assert n["set"] == 2


def test_an_unconfirmed_or_wrong_phase_or_stalled_price_is_never_used():
    for body in (_body(_rt(seen=300)), _body(_rt(phase="scheduled")), _body(_rt(), feed={"stalled": True}),
                 _body(dict(_rt(), home_team="A Town", away_team="B City")), _body({"junk": 1}, None)):
        ev = _ev()
        rt.apply("NBA", [ev], body, NOW)
        assert ev["odds"]["points-home-game-ml-home"]["byBookmaker"]["pinnacle"]["odds"] == "+100"


def test_a_suspended_game_or_market_removes_pinnacles_leftover_price():
    ev = _ev()
    rt.apply("NBA", [ev], _body(_rt(phase="suspended")), NOW)
    assert all("pinnacle" not in e["byBookmaker"] and "fanduel" in e["byBookmaker"] for e in ev["odds"].values())
    ev = _ev()
    rt.apply("NBA", [ev], _body(_rt(suspended=True)), NOW)
    assert "pinnacle" not in ev["odds"]["points-home-game-ml-home"]["byBookmaker"]
    assert "pinnacle" in ev["odds"]["points-all-game-ou-over"]["byBookmaker"]


def test_live_reads_slow_down_on_a_small_budget(monkeypatch):
    rt._state.update({"nba": {"up": True, "live": True}, "nhl": {"up": True, "live": True}})
    monkeypatch.setattr(rt.owls_client, "allowed_per_minute", lambda: 100.0)
    assert rt.interval("nba", True) == 5 and rt.interval("nba", False) == 60
    monkeypatch.setattr(rt.owls_client, "allowed_per_minute", lambda: 7.0)
    assert rt.interval("nba", True) == 30


def test_overlay_never_raises_and_keeps_the_board(monkeypatch):
    monkeypatch.setattr(rt.owls_client, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    ev = [_ev()]
    assert rt.overlay("NBA", ev, NOW) is ev
    monkeypatch.setattr(rt, "read", lambda *a: {"data": 5, "meta": 3})
    assert rt.overlay("NBA", ev, NOW) is ev
