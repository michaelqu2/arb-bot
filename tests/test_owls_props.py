"""bot/owls_props.py: FanDuel / DraftKings player props from Owls on top of the SportsGameOdds copy."""
from bot import owls_props as op

NOW = 1_000_000.0
iso = __import__("bot.owls_books", fromlist=["_iso"])._iso


def _body(line=20.5, o=-120, u=100, age=5, live=False, name="Tyrese Maxey", book="fanduel", **kw):
    return {"data": [{"awayTeam": "Boston Celtics", "homeTeam": "Philadelphia 76ers", "commenceTime": iso(NOW + 7200), "isLive": live,
                      "books": [{"key": book, "props": [{"playerName": name, "category": "points", "line": line, "overPrice": o, "underPrice": u,
                                                         "lastUpdate": iso(NOW - age), **kw}]}]}]}


def _event(started=False, age=120, players=None):
    mk = lambda am: {"byBookmaker": {"fanduel": {"odds": am, "available": True, "lastUpdatedAt": iso(NOW - age), "overUnder": 20.5, "deeplink": "L"},  # noqa: E731
                                     "pinnacle": {"odds": am, "available": True, "lastUpdatedAt": iso(NOW - 5), "overUnder": 20.5}}}
    return {"eventID": "e", "leagueID": "NBA", "status": {"startsAt": iso(NOW + 7200), "live": False, "started": started},
            "teams": {"away": {"names": {"long": "Boston Celtics"}}, "home": {"names": {"long": "Philadelphia 76ers"}}},
            "players": players or {"TM_1_NBA": {"name": "Tyrese Maxey"}},
            "odds": {"points-TM_1_NBA-game-ou-over": mk("-110"), "points-TM_1_NBA-game-ou-under": mk("-110")}}


def _fd(e, side="over"):
    return e["odds"][f"points-TM_1_NBA-game-ou-{side}"]["byBookmaker"]["fanduel"]


def test_a_newer_owls_quote_replaces_both_sides_and_only_that_book():
    e = _event()
    seen = e["odds"]["points-TM_1_NBA-game-ou-over"]["byBookmaker"]
    assert op.put([e], op.parse(_body(), "NBA"), NOW)["set"] == 1
    assert (_fd(e)["odds"], _fd(e, "under")["odds"]) == ("-120", "100") or (float(_fd(e)["odds"]), float(_fd(e, "under")["odds"])) == (-120, 100)
    assert _fd(e)["deeplink"] == "L" and _fd(e)["owls"]
    assert e["odds"]["points-TM_1_NBA-game-ou-over"]["byBookmaker"]["pinnacle"]["odds"] == "-110"
    assert seen["fanduel"]["odds"] == "-110"            # the dict another thread may hold was not changed


def test_old_live_started_one_sided_or_unknown_player_quotes_are_never_used():
    for body, e in ((_body(age=130), _event()), (_body(age=400), _event(age=900)), (_body(live=True), _event()), (_body(), _event(started=True)),
                    (_body(o=-2000, u=-2000), _event()), (_body(u=None), _event()), (_body(withdrawn=True), _event()), (_body(name="Someone Else"), _event()),
                    (_body(book="pinnacle"), _event()),
                    (_body(), _event(players={"TM_1_NBA": {"name": "Tyrese Maxey"}, "TM_2_NBA": {"name": "Tyrese Maxey"}}))):
        op.put([e], op.parse(body, "NBA"), NOW)
        assert _fd(e)["odds"] == "-110"


def test_a_moved_line_moves_and_drops_the_old_link():
    e = _event()
    op.put([e], op.parse(_body(line=21.5), "NBA"), NOW)
    assert _fd(e)["overUnder"] == 21.5 and "deeplink" not in _fd(e)


def test_a_prop_the_other_feed_lacks_is_added_only_in_a_full_scan():
    for add, want in ((False, 0), (True, 1)):
        e = _event()
        e["odds"] = {}
        assert op.put([e], op.parse(_body(), "NBA"), NOW, add)["set"] == want
        assert bool(e["odds"]) == bool(want)
