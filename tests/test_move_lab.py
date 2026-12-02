import json

from bot import move_lab as ml


def ent(o, line=None, f="overUnder", u="2026-12-01T00:00:00.000Z"):
    return {"byBookmaker": {"fanduel": {"odds": o, "available": True, "lastUpdatedAt": u, **({f: line} if line is not None else {})}}}


def test_book_p_exact_line_and_mismatched_lines():
    oid = "points-X_1_NHL-game-ou-over"
    assert abs(ml.book_p(ent("-110", "2.5"), ent("-110", "2.5"), "fanduel", oid, 2.5, None)[0] - .5) < 1e-6
    assert ml.book_p(ent("-110", "2.5"), ent("-110", "3.5"), "fanduel", oid, 2.5, None) is None      # two sides, two numbers
    assert ml.book_p(ent("-110", "3.5"), ent("-110", "3.5"), "fanduel", oid, 2.5, None) is None      # other number, no model
    p = ml.book_p(ent("-110", "24.5"), ent("-110", "24.5"), "fanduel", "points-X_1_NBA-game-ou-over", 22.5, "points")
    assert p[0] > .52                                                                                # easier number = more likely
    assert ml.book_p(ent("-110", "24.5"), ent("-110", "24.5"), "fanduel", "points-X_1_NBA-game-ou-over", 10.5, "points") is None
    assert ml.book_p(ent("-108"), ent("-4900"), "fanduel", "points-home-game-ml-home", None, None) is None   # one-sided
    # spread: the two sides carry opposite signs
    assert ml.book_p(ent("-110", "-3.5", "spread"), ent("-110", "3.5", "spread"), "fanduel", "points-home-game-sp-home", -3.5, None)
    assert ml.book_p(ent("-110", "3.5", "spread"), ent("-110", "-3.5", "spread"), "fanduel", "points-home-game-sp-home", -3.5, None) is None


def test_book_state_moves():
    s = ml.BookState()
    assert s.add(.50, 2.5, 100, 101) is None
    assert s.add(.50, 2.5, 110, 111) is None
    mv = s.add(.54, 2.5, 130, 131)
    assert mv["kind"] == "step" and abs(mv["d"] - .04) < 1e-9 and mv["v0"] == .50 and mv["upd0"] == 110
    assert s.add(.50, 2.5, 120, 133) is None and s.v == .54          # an older copy never counts
    assert s.add(.60, 2.5, 3000, 3000) is None                       # unseen for a long time: not a move
    for i, v in enumerate((.61, .62)):
        assert s.add(v, 2.5, 3010 + i, 3010 + i) is None
    assert s.add(.63, 2.5, 3020, 3020)["kind"] == "ten"              # small steps adding up


def row(**k):
    r = dict(id=1, ts=1000.0, venue="kalshi", ref="T", event_id="E", league="NBA", odd_id="o", line=1.5, start=1000 + 7200, book="fanduel", kind="step",
             d=.04, v0=.50, v1=.54, side=1, k0=.50, mid=.50, width=.02, marks=json.dumps({"1": [.50, .51, 100, .54]}), close_mid=.55, result="yes")
    r.update(k)
    return r


A, B = ml.RULES[0], ml.RULES[1]


def test_rules_and_sides():
    b = ml.bets_for([row()], A)
    assert len(b) == 1 and abs(b[0]["cost"] - (.51 + .07 * .51 * .49)) < 1e-9 and b[0]["close"] == .55 and b[0]["won"]
    assert not ml.bets_for([row()], B)
    assert not ml.bets_for([row(mid=.52)], A)                        # the exchange already followed
    assert not ml.bets_for([row(k0=.47)], A) and ml.bets_for([row(k0=.47, mid=.47)], B)
    assert not ml.bets_for([row(k0=None)], A)                        # we weren't watching before the move
    assert not ml.bets_for([row(marks="{}")], A)
    d = ml.bets_for([row(d=-.04, v1=.46, side=-1, close_mid=.45, result="no")], A)
    assert d[0]["close"] == 1 - .45 and d[0]["won"]                  # down move = the NO side


def test_one_bet_per_proposition_nearest_rung():
    rows = [row(ref="T1", mid=.20, k0=.20, v0=.20, v1=.24), row(ref="T2", ts=1000.1), row(ref="T3", ts=1500.0)]
    b = ml.bets_for(rows, A)
    assert [x["ref"] for x in b] == ["T2"]
    assert len(ml.bets_for(rows + [row(venue="polymarket", ref="P")], A)) == 2


def test_mid_at_and_cluster():
    assert ml.mid_at([(10, .4), (20, .5)], 15) == .4 and ml.mid_at([(10, .4)], 5) is None
    assert ml.cluster([]) is None
    m, lo, hi = ml.cluster([(str(i), .01 * (-1) ** i, .5) for i in range(20)])
    assert abs(m) < 1e-9 and lo < 0 < hi


def test_no_order_code():
    src = open(ml.__file__).read()
    assert "executor" not in src and "_place_" not in src


def test_race():
    k = ("fanduel", "E", "o")
    rows = [(100, "owls", *k, 2.5, -110, -110), (140, "sgo", *k, 2.5, -110, -110), (500, "sgo", *k, 2.5, -120, 100), (503, "owls", *k, 2.5, -120, 100),
            (900, "owls", *k, 3.5, -110, -110), (5000, "sgo", *k, 2.5, -110, -110)]
    r = ml.race(rows)["fanduel"]
    assert (r["n"], r["owls_first"], r["sgo_first"], r["only_owls"], r["only_sgo"]) == (2, 1, 1, 1, 1)


def test_owls_props_exact_player_only():
    ev = {"eventID": "E", "leagueID": "NBA", "status": {"startsAt": "2026-12-02T00:10:00Z"}, "players": {"A_B_1_NBA": {"name": "A B"}},
          "teams": {"home": {"names": {"long": "Philadelphia 76ers"}}, "away": {"names": {"long": "Memphis Grizzlies"}}}}
    pr = lambda n, **k: {"playerName": n, "category": "points", "line": 24.5, "overPrice": -114, "underPrice": -106, "lastUpdate": "2026-12-01T07:53:51.049Z", **k}  # noqa: E731
    g = {"homeTeam": "Philadelphia 76ers", "awayTeam": "Memphis Grizzlies", "commenceTime": "2026-12-02T00:10:00Z", "isLive": False,
         "books": [{"key": "fanduel", "props": [pr("A B"), pr("Someone Else"), pr("A B", line=30.5, overPrice=300, underPrice=-400), pr("A B", underPrice=None)]},
                   {"key": "novig", "props": [pr("A B")]}]}
    out = ml.owls_props({"data": [g]}, "NBA", [ev])
    assert [(x[1], x[2], x[3], x[4]) for x in out] == [("points-A_B_1_NBA-game-ou-over", "fanduel", 24.5, -114.0)]
    assert ml.owls_props({"data": [{**g, "isLive": True}]}, "NBA", [ev]) == []


def test_sharp_pairs():
    R = ml.RULES[[x[0] for x in ml.RULES].index("SHARPS")]
    a = row(book="pinnacle", ts=1000.0, d=.02, v0=.50, v1=.52)
    b = row(book="circa", ts=1200.0, d=.025, v0=.505, v1=.53)
    assert len(ml.bets_for([a, b], R)) == 1
    assert not ml.bets_for([a], R) and not ml.bets_for([a, {**b, "book": "pinnacle"}], R)       # one book twice is not two
    assert not ml.bets_for([a, {**b, "ts": 1700.0}], R) and not ml.bets_for([a, {**b, "side": -1, "d": -.025}], R)
    assert not ml.bets_for([a, {**b, "mid": .52}], R)                                            # the exchange followed the first
    assert len({x[0] for x in ml.RULES}) == len(ml.RULES)


def test_gap_tags():
    six = {b: .56 for b in ("pinnacle", "circa", "novig", "fanduel", "draftkings", "caesars")}
    t, n, yes, med = ml.gap_tags(six, .50, "kalshi")
    assert set(t) == {"M1", "M3", "U6", "S2"} and (n, yes) == (6, 6)
    assert "U6" not in ml.gap_tags({**six, "fanduel": .49}, .50, "kalshi")[0]
    assert ml.gap_tags({**six, "fanduel": .90}, .50, "kalshi")[0] == []                 # one wild quote
    soft = {"fanduel": .54, "draftkings": .54, "caesars": .54}
    assert ml.gap_tags({**soft, "pinnacle": .50}, .50, "kalshi")[0] == ["M1", "M3", "NOPIN"]
    assert "NOPIN" not in ml.gap_tags(soft, .50, "kalshi")[0]                           # no Pinnacle = not a "no"
    assert ml.gap_tags(six, .56, "kalshi")[0] == []                                     # the fee eats it


def test_gap_summary_one_per_proposition():
    r = dict(tag="M1", venue="kalshi", event_id="E", odd_id="o", side=1, mid=.5, ask=.51, n=6, med=.02, close_mid=.55, result="yes")
    out = ml.gap_summary([r, {**r, "mid": .2, "ask": .21}])
    k = next(x for x in out if x["tag"] == "M1" and x["venue"] == "kalshi")
    assert k["n"] == 1 and abs(k["move"] - .05) < 1e-9 and k["beat"] == 1 and k["graded"] == 1


def test_polymarket_results_read_from_the_market():
    from bot import move_lab as ml
    assert ml.pm_result({"status": "MARKET_STATUS_RESOLVED", "outcomePrices": '["1","0"]'}) == "yes"
    assert ml.pm_result({"status": "MARKET_STATUS_RESOLVED", "outcomePrices": '["0","1"]'}) == "no"
    assert ml.pm_result({"status": "MARKET_STATUS_RESOLVED", "outcomePrices": '["0.5","0.5"]'}) is None     # fair-price settlement: not graded
    assert ml.pm_result({"status": "MARKET_STATUS_OPEN", "outcomePrices": '["1","0"]'}) is None
