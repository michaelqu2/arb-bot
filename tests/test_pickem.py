"""Pick'em screener (2026-11-27): SportsGameOdds pick'em lines and Underdog's
own board, both priced against the sharp books at the same line."""
from bot import ev_screener as s, pickem_board as pb

START = "2026-11-28T01:00:00Z"


def _event(sharp_line=24.5, pick_line=24.5, over="-120", under="+100", apps=("underdog", "prizepicks")):
    def side(o_or_u, odds):
        bb = {bk: {"odds": odds, "overUnder": str(sharp_line), "available": True} for bk in ("pinnacle", "betonline")}
        bb["draftkings"] = {"odds": odds, "overUnder": str(pick_line), "available": True}
        for a in apps:
            bb[a] = {"odds": "+100", "overUnder": str(pick_line), "available": True}
        return bb
    o = "points-JOE_SMITH_1_NBA-game-ou-over"
    u = "points-JOE_SMITH_1_NBA-game-ou-under"
    return {"eventID": "E1", "leagueID": "NBA", "status": {"startsAt": START},
            "teams": {"away": {"names": {"long": "Away"}}, "home": {"names": {"long": "Home"}}},
            "players": {"JOE_SMITH_1_NBA": {"name": "Joe Smith"}},
            "odds": {o: {"oddID": o, "opposingOddID": u, "byBookmaker": side("o", over)},
                     u: {"oddID": u, "opposingOddID": o, "byBookmaker": side("u", under)}}}


def test_pickem_same_line_uses_sharp_books():
    rows = s.scan_pickem(_event(), now=0)
    assert {r["book"] for r in rows} == {"underdog", "prizepicks"}
    r = rows[0]
    assert not r["estimated"] and r["n_sharp"] == 2
    assert 0.5 < r["p_over"] < 0.56          # -120 / +100 devigged
    assert r["has_over"] and r["has_under"]
    assert r["mult_over"] is None              # odds feed has no payouts


def test_pickem_skip_apps_and_no_placeholder_as_fair():
    rows = s.scan_pickem(_event(), now=0, skip_apps=("underdog",))
    assert [r["book"] for r in rows] == ["prizepicks"]
    # the pick'em apps' own "+100" never feeds the market average
    assert set(rows[0]["mkt_books"]) == {"draftkings"}


def test_pickem_different_line_only_estimated_when_allowed():
    rows = s.scan_pickem(_event(sharp_line=25.5, pick_line=24.5), now=0)
    r = rows[0]
    assert r["estimated"] and r["p_over"] > 0.53     # half a point lower -> over more likely
    far = s.scan_pickem(_event(sharp_line=35.5, pick_line=24.5), now=0)[0]
    assert far["p_over"] is None                     # too far to move


def _board(stat="points", line=24.5, start=START, mult=("0.9", "1.1"), first="Joe", last="Smith Jr."):
    return {"appearances": [{"id": "A", "player_id": "P", "match_id": 7}],
            "players": [{"id": "P", "first_name": first, "last_name": last, "sport_id": "NBA"}],
            "games": [{"id": 7, "scheduled_at": start, "full_team_names_title": "Away @ Home"}],
            "over_under_lines": [{"id": "L", "status": "active", "stat_value": str(line),
                                  "over_under": {"appearance_stat": {"appearance_id": "A", "match_id": 7, "stat": stat, "display_stat": "Points"}},
                                  "options": [{"choice": "higher", "payout_multiplier": mult[0], "status": "active"},
                                              {"choice": "lower", "payout_multiplier": mult[1], "status": "active"}]}]}


def test_underdog_board_matches_same_prop_with_real_multipliers():
    picks = pb.parse_board(_board())
    rows = pb.underdog_rows(picks, pb.index_events([_event()]), now=0, app="underdog_std")
    assert len(rows) == 1
    r = rows[0]
    assert r["book"] == "underdog_std" and r["source"] == "underdog_std_board"
    assert pb.underdog_rows(picks, pb.index_events([_event()]), now=0) == []      # single picks: only lines with their own price
    assert abs(r["mult_over"] - 0.9 * 3.5 ** .5) < 1e-9 and abs(r["mult_under"] - 1.1 * 3.5 ** .5) < 1e-9   # old Pick'em: as a per-pick price
    assert r["n_sharp"] == 2 and 0.5 < r["p_over"] < 0.56


def test_underdog_own_prices_and_standard_pickem_lines_both_kept():
    """Michael's account (2026-12-01): each pick has its own price (x1.90 / x1.86); lines without one aren't in his app."""
    b = _board()
    for o, d in zip(b["over_under_lines"][0]["options"], ("1.9", "1.86")):
        o["odds"] = {"fantasy": None, "prediction": {"american": "-112", "decimal": d}}
    other = {**b["over_under_lines"][0], "id": "L2", "stat_value": "30.5", "options": [{"choice": "higher", "payout_multiplier": "1.0", "status": "active"}]}
    b["over_under_lines"].append(other)
    picks = {p["line"]: p for p in pb.parse_board(b)}
    assert (picks[24.5]["dec_over"], picks[24.5]["dec_under"], picks[24.5]["ud_kind"]) == (1.9, 1.86, "price")
    assert picks[30.5]["ud_kind"] == "pickem" and abs(picks[30.5]["mult_over"] - 3.5 ** .5) < 1e-9     # a standard line: old fixed payout
    assert (picks[24.5]["mult_over"], picks[24.5]["mult_under"]) == (1.9, 1.86)          # exactly the app's prices


def test_underdog_board_never_guesses():
    ev = [_event()]
    idx = pb.index_events(ev)
    assert pb.underdog_rows(pb.parse_board(_board(stat="rebounds")), idx, now=0) == []          # different stat
    assert pb.underdog_rows(pb.parse_board(_board(first="John")), idx, now=0) == []             # different player
    assert pb.underdog_rows(pb.parse_board(_board(start="2026-11-29T01:00:00Z")), idx, now=0) == []   # another day
    assert pb.underdog_rows(pb.parse_board(_board(stat="double_doubles")), idx, now=0) == []    # unmapped stat


def test_norm_name():
    assert pb.norm_name("Joe Smith Jr.") == pb.norm_name("joe smith") == "joesmith"
    assert pb.norm_name("Nikola Jokić") == "nikolajokic"


def test_board_thread_check_uses_etag_and_reports_changes(monkeypatch):
    from bot import pickem_board as pb
    calls = []
    boards = iter([({"x": 1}, "e1"), (None, "e1"), ({"x": 2}, "e2")])

    def fake_fetch(etag=None, params=None):
        calls.append(etag)
        return next(boards)
    monkeypatch.setattr(pb, "fetch_board", fake_fetch)
    monkeypatch.setattr(pb, "parse_board", lambda b: [b])
    bd = pb.Board()
    assert bd.refresh(1.0) is True and bd.picks == [{"x": 1}] and bd.version == 1
    assert bd.refresh(11.0) is False and bd.picks == [{"x": 1}]        # 304: unchanged, nothing re-parsed
    assert bd.refresh(21.0) is True and bd.picks == [{"x": 2}] and bd.changed_ts == 21.0
    assert calls == [None, "e1", "e1"]
