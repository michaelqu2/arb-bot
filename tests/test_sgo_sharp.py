import time

from bot import sgo_sharp as sg

NOW = 1_796_000_000.0
ISO = lambda s: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(NOW - s))  # noqa: E731
START = ISO(3600)


def _x(am, age=5, **k):
    return {"odds": am, "available": True, "lastUpdatedAt": ISO(age), **k}


def _board(live=True):
    return {"eventID": "nba:OKC@BKN", "leagueID": "NBA", "status": {"live": live, "startsAt": START},
            "teams": {"home": {"names": {"long": "Brooklyn Nets"}}, "away": {"names": {"long": "Oklahoma City Thunder"}}},
            "odds": {f"points-{s}-game-ml-{s}": {"byBookmaker": {"pinnacle": _x(a), "fanduel": _x("-440", 30), "caesars": _x("-400")}}
                     for s, a in (("home", "-115"), ("away", "+105"))}}


def _sgo(live=True, age=5, away="Oklahoma City Thunder", avail=True):
    o = {}
    for s, a, opp in (("home", "+260", "away"), ("away", "-313", "home")):
        o[f"points-{s}-game-ml-{s}"] = {"opposingOddID": f"points-{opp}-game-ml-{opp}",
                                        "byBookmaker": {"pinnacle": {**_x(a, age), "available": avail}, "fanduel": _x(a, 2), "circa": _x("+999")}}
    return {"leagueID": "NBA", "status": {"live": live, "started": live, "startsAt": START}, "odds": o,
            "teams": {"home": {"names": {"long": "Brooklyn Nets"}}, "away": {"names": {"long": away}}}}


def test_live_pinnacle_comes_from_sportsgameodds_and_owls_copy_is_dropped():
    b = _board()
    n = sg.apply("NBA", [b], [_sgo()], NOW, [], NOW)
    bb = b["odds"]["points-away-game-ml-away"]["byBookmaker"]
    assert bb["pinnacle"]["odds"] == "-313" and bb["pinnacle"]["sgo"] and bb["fanduel"]["odds"] == "-313"
    assert bb["caesars"]["odds"] == "-400" and "circa" not in bb and n["live_games"] == 1


def test_no_fresh_price_means_no_live_pinnacle_at_all():
    for kw, ts in (({"age": 120}, NOW), ({"avail": False}, NOW), ({"away": "Somebody Else"}, NOW), ({}, NOW - 300), ({"live": False}, NOW)):
        b = _board()
        sg.apply("NBA", [b], [_sgo(**kw)], ts, [], NOW)
        assert "pinnacle" not in b["odds"]["points-away-game-ml-away"]["byBookmaker"], kw


def test_pregame_uses_it_when_recent_and_keeps_owls_otherwise():
    for age, want in ((10, "-313"), (2000, "+105")):
        b = _board(live=False)
        sg.apply("NBA", [b], [], NOW, [_sgo(live=False, age=age)], NOW)
        bb = b["odds"]["points-away-game-ml-away"]["byBookmaker"]
        assert bb["pinnacle"]["odds"] == want and bb["fanduel"]["odds"] == "-440"     # fast books: in play only
    b = _board(live=False)
    sg.apply("NBA", [b], [_sgo(live=True)], NOW, [], NOW)                              # an in-play price never on a pre-game board
    assert b["odds"]["points-away-game-ml-away"]["byBookmaker"]["pinnacle"]["odds"] == "+105"


def test_owls_real_time_takes_over_when_it_is_up(monkeypatch):
    from bot import owls_realtime
    monkeypatch.setattr(sg, "ON", True)
    monkeypatch.setitem(owls_realtime._state, "nba", {"up": True})
    monkeypatch.setattr(sg, "start", lambda: (_ for _ in ()).throw(AssertionError("should not start")))
    b = [_board()]
    assert sg.overlay("NBA", b, NOW) is b and b[0]["odds"]["points-away-game-ml-away"]["byBookmaker"]["pinnacle"]["odds"] == "+105"
