import time

from bot import sgo_sharp as sg

NOW = 1_796_000_000.0


def ISO(s):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(NOW - s))


START = ISO(3600)


def _x(am, age=3, **k):
    return {"odds": am, "available": True, "lastUpdatedAt": ISO(age), **k}


def _board(live=True):
    return {"eventID": "nba:OKC@BKN", "leagueID": "NBA", "status": {"live": live, "startsAt": START},
            "teams": {"home": {"names": {"long": "Brooklyn Nets"}}, "away": {"names": {"long": "Oklahoma City Thunder"}}},
            "odds": {f"points-{s}-game-ml-{s}": {"byBookmaker": {"pinnacle": _x(a), "caesars": _x("-400")}}
                     for s, a in (("home", "-115"), ("away", "+105"))}}


def _sgo(live=True, age=3, away="Oklahoma City Thunder", avail=True, started=None):
    o = {}
    for s, a, opp in (("home", "+260", "away"), ("away", "-313", "home")):
        o[f"points-{s}-game-ml-{s}"] = {"opposingOddID": f"points-{opp}-game-ml-{opp}",
                                        "byBookmaker": {"pinnacle": {**_x(a, age), "available": avail}, "fanduel": _x(a, 30),
                                                        "circa": _x("+999"), "kalshi": _x("+111")}}
    return {"leagueID": "NBA", "status": {"live": live, "started": live if started is None else started, "startsAt": START}, "odds": o,
            "teams": {"home": {"names": {"long": "Brooklyn Nets"}}, "away": {"names": {"long": away}}}}


AW = "points-away-game-ml-away"


def test_every_owls_price_is_replaced_in_play():
    b = _board()
    n = sg.apply("NBA", [b], [sg.compact(_sgo())], NOW, [], NOW)
    bb = b["odds"][AW]["byBookmaker"]
    assert bb["pinnacle"]["odds"] == "-313" and set(bb) == {"pinnacle", "fanduel"}        # no Owls caesars, circa in play or exchange copy
    assert n["live_games"] == 1


def test_no_fresh_price_means_none_at_all():
    for kw, ts in (({"age": 60}, NOW), ({"avail": False}, NOW), ({"away": "Somebody Else"}, NOW), ({}, NOW - 60), ({"live": False}, NOW)):
        b = _board()
        c = sg.compact(_sgo(**kw))
        sg.apply("NBA", [b], [c] if c else [], ts, [], NOW)
        assert "pinnacle" not in (b["odds"].get(AW) or {"byBookmaker": {}})["byBookmaker"], kw


def test_pregame_from_sportsgameodds_or_owls_when_it_is_not_answering():
    b = _board(live=False)
    sg.apply("NBA", [b], [], NOW, [sg.compact(_sgo(live=False))], NOW)
    assert b["odds"][AW]["byBookmaker"]["pinnacle"]["odds"] == "-313" and "circa" in b["odds"][AW]["byBookmaker"]
    b = _board(live=False)
    sg.apply("NBA", [b], [], NOW, None, NOW)
    assert b["odds"][AW]["byBookmaker"]["pinnacle"]["odds"] == "+105"
    b = _board(live=False)
    sg.apply("NBA", [b], [sg.compact(_sgo())], NOW, [], NOW)                     # started on SportsGameOdds first: live from now on
    assert b["status"]["live"] and b["odds"][AW]["byBookmaker"]["pinnacle"]["odds"] == "-313"


def test_started_but_not_live_and_one_sided_events_are_dropped():
    assert sg.compact(_sgo(live=False, started=True)) is None
    s = _sgo()
    s["odds"][AW]["byBookmaker"]["pinnacle"]["available"] = False
    assert "pinnacle" not in sg.compact(s)["odds"]["points-home-game-ml-home"]["books"]


def test_a_slow_feed_error_is_remembered_and_the_board_survives(monkeypatch):
    monkeypatch.setattr(sg, "ON", True)
    monkeypatch.setattr(sg, "start", lambda: None)
    monkeypatch.setattr(sg, "apply", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    b = [_board()]
    assert sg.overlay("NBA", b, NOW) is b
