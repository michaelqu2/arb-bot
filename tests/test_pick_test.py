from bot import bet_test as bt, board_health as bh, pick_test as pt

NOW = 1000.0
UD = 3.5 ** .5          # an Underdog price equal to the old standard pick (a 2-pick paying 3.5x): x1.87


def row(**k):
    r = {"book": "underdog", "source": "underdog_board", "live": False, "player": "X", "start_ts": NOW + 7200, "event_id": "E", "league": "NBA", "event": "A @ B", "stat": "Points",
         "odd_id": "points-X_1_NBA-game-ou-over", "line": 24.5, "has_over": True, "has_under": True, "mult_over": UD, "mult_under": UD, "p_over_best": .56, "n_best": 4,
         "best_books": {"pinnacle": .56, "fanduel": .56, "draftkings": .55, "novig": .57}, "best_upd": {"pinnacle": NOW - 20, "fanduel": NOW - 60, "draftkings": NOW - 900},
         "p_over": .56, "n_sharp": 1, "estimated": False, "mkt_books": {"fanduel": .56, "draftkings": .55, "novig": .57}, "moved": {}, "quotes": {"pinnacle": [24.5, .56]},
         "spread_best": .02, "check_flags": [], "first_seen_ts": NOW - 100}
    r.update(k)
    return r


BE = pt.breakeven("underdog")


def test_break_evens():
    assert BE == 1.0 and abs(pt.breakeven("sleeper") - 1 / 1.78) < 1e-9 and abs(pt.breakeven("pick6") - (1 / 6) ** (1 / 3)) < 1e-9


def test_sides_use_the_real_payout():
    p = pt.sides(row(), NOW, BE)
    assert [x["side"] for x in p] == ["over"] and abs(p[0]["edge"] - (.56 * UD / BE - 1)) < 1e-9 and (p[0]["n_agree"], p[0]["n_fresh"]) == (4, 2)
    assert not pt.sides(row(mult_over=.9 * UD), NOW, BE)                                     # the reduced payout eats it
    u = pt.sides(row(p_over_best=.44, p_over=.44, best_books={"pinnacle": .44, "fanduel": .45}, mkt_books={"fanduel": .45}), NOW, BE)
    assert [x["side"] for x in u] == ["under"]
    assert not pt.sides(row(mult_over=None, mult_under=None), NOW, BE)                  # payout unknown on a board with real payouts
    assert not pt.sides(row(source="sportsgameodds"), NOW, BE) and not pt.sides(row(live=True), NOW, BE) and not pt.sides(row(start_ts=NOW + 60), NOW, BE)
    assert not pt.sides(row(book="prizepicks", source="sportsgameodds", mult_over=None, mult_under=None, p_over_best=.60, p_over=.60), NOW, .5425)     # lopsided, unknown payout


def test_books_moved_needs_all_of_them_the_same_way():
    q = {k: [26.5, .5] for k in "abcd"}
    r = row(n_best=0, best_books={}, p_over_best=None, p_over=None, n_sharp=0, mkt_books={}, quotes=q, moved={k: .58 for k in "abcd"})
    assert pt.sides(r, NOW, BE)[0]["p_moved"] == .58
    assert not pt.sides({**r, "quotes": {**q, "e": [22.5, .5]}, "moved": {**r["moved"], "e": .42}}, NOW, BE)


def test_ready_checks_say_why():
    p = {**pt.sides(row(), NOW, BE)[0], "seen_s": 100}
    assert pt.check(p, NOW) == []
    for k, v in (("edge", .01), ("n_best", 2), ("n_fresh", 0), ("spread", .09), ("n_agree", 1), ("seen_s", 5), ("flags", 1), ("start", NOW + 60), ("app", "prizepicks")):
        assert pt.check({**p, k: v}, NOW), k
    assert pt.check({**p, "p_exch": None}, NOW) == ["no betting exchange at this number"]
    assert "betting exchanges say" in pt.check({**p, "p_exch": p["be"] / p["mult"]}, NOW)[0]       # exchange says break-even, not 2%+


def test_step_follow_close_and_settle(monkeypatch):
    t = pt.PickTest()
    monkeypatch.setattr(pt, "T", t)
    t.last_settle = NOW * 10
    assert t.step([row()], NOW, {"underdog"}) == 1 and t.step([row()], NOW + 12, {"underdog"}) == 0
    t.step([row(line=25.5, p_over_best=None, p_over=None, n_sharp=0, quotes={"a": [24.5, .58], "b": [24.5, .6]})], NOW + 70, {"underdog"})            # the app moved off it
    t.step([row(line=25.5, p_over_best=None, p_over=None, n_sharp=0, quotes={"a": [24.5, .58], "b": [24.5, .6]})], NOW + 7190, {"underdog"})
    t.step([], NOW + 7300, {"underdog"})
    d = pt.conn().execute("SELECT * FROM picks").fetchone()
    assert d["marks"] == '{"10": 1, "60": 0}' and d["app_line"] == 25.5 and abs(d["close_p"] - .59) < 1e-9 and d["close_done"] == 1
    n = pt.settle(NOW + 99999, fetch=lambda ids: [{"eventID": "E", "odds": {"points-X_1_NBA-game-ou-over": {"score": 30}}}])
    a = pt.api()
    s = a["board"][0]["v"]["underdog"]
    assert n == 1 and (s["n"], s["won"], s["app_moved"]["with"]) == (1, 1, 1) and abs(s["clv"][0] - (.59 * UD / BE - 1)) < 1e-9


def test_ready_builds_two_pick_entries_from_different_games(monkeypatch):
    t = pt.PickTest()
    monkeypatch.setattr(pt, "T", t)
    mk = lambda e, pl: {**pt.sides(row(event_id=e, player=pl, odd_id=f"points-{pl}_1_NBA-game-ou-over", book="underdog_std", source="underdog_std_board"), NOW, BE)[0], "seen_s": 100}  # noqa: E731
    t.now_picks = [mk("E1", "A"), mk("E1", "B"), mk("E2", "C")]
    r = pt.ready(NOW)
    assert len(r["entries"]) == 1 and {p["event_id"] for p in r["entries"][0]["picks"]} == {"E1", "E2"} and abs(r["entries"][0]["ev"] - (3.5 * .56 * .56 - 1)) < 1e-9
    assert [p["player"] for p in r["singles"]] == ["B"]


def test_board_health_flags_a_book_far_from_the_rest():
    def ev(i):
        e = {"eventID": f"E{i}", "leagueID": "NBA", "status": {"startsAt": "2099-01-01T00:00:00Z"}, "odds": {}}
        for s, o in (("home", -110), ("away", -110)):
            e["odds"][f"points-{s}-game-ml-{s}"] = {"opposingOddID": f"points-{'away' if s == 'home' else 'home'}-game-ml-{'away' if s == 'home' else 'home'}", "byBookmaker": {
                **{b: {"odds": str(o), "available": True, "lastUpdatedAt": "2026-01-01T00:00:00Z"} for b in ("fanduel", "draftkings", "pinnacle", "caesars")},
                "bovada": {"odds": "-300" if s == "home" else "+240", "available": True, "lastUpdatedAt": "2026-01-01T00:00:00Z"}}}
        return e
    now = bh.es._parse_ts("2026-01-01T00:01:00Z")
    m = {r["book"]: r for r in bh.measure([ev(i) for i in range(30)], now)}
    assert m["bovada"]["status"] == "off" and m["fanduel"]["status"] == "ok" and abs(m["fanduel"]["age"] - 60) < 1


def test_wide_exchange_prices_never_make_a_fair_price():
    from bot import ev_screener as es
    for b in ("novig", "prophetexchange", "polymarket", "polymarket_bot", "kalshi_bot", "matchbook"):
        assert es.bad_two_way(b, .06) and not es.bad_two_way(b, .03)
    assert not es.bad_two_way("fanduel", .07)


def test_old_prices_leave_the_consensus_only_while_others_remain():
    from bot import ev_screener as es
    iso = lambda s: f"2026-01-01T{s}Z"  # noqa: E731
    def en(o, times):
        return {"oddID": "x", "byBookmaker": {b: {"odds": o, "overUnder": "2.5", "available": True, "lastUpdatedAt": iso(t)} for b, t in times.items()}}
    T = {"fanduel": "12:00:00", "draftkings": "12:00:30", "betmgm": "11:59:00", "caesars": "11:30:00"}
    f = es.pickem_fair(en("-110", T), en("-110", T), 2.5, None, True)
    assert set(f["best_books"]) == {"fanduel", "draftkings", "betmgm"} and "caesars" in f["mkt_dropped"]
    T2 = {k: T[k] for k in ("fanduel", "draftkings", "caesars")}
    assert set(es.pickem_fair(en("-110", T2), en("-110", T2), 2.5, None, True)["best_books"]) == set(T2)


def test_nothing_is_ready_when_the_last_full_scan_is_old(monkeypatch):
    t = pt.PickTest()
    monkeypatch.setattr(pt, "T", t)
    t.now_picks = [{"start": 1e12}]
    t.scan_ts = NOW - 3000                       # the computer slept
    r = pt.ready(NOW)
    assert r["old"] == 3000 and r["entries"] == r["singles"] == r["near"] == []
    from bot import entry
    monkeypatch.setattr(entry.time, "time", lambda: NOW)
    t.now_picks = [{"start": 1e12, "app": "underdog", "edge": .1, "flags": [], "event_id": "e"}]
    assert entry.auto("underdog", 2)["legs"] == []


def test_underdog_update_is_ignored_when_book_prices_are_old(monkeypatch):
    from bot import ev_screener as es, pickem_board
    s = es.Screener()
    s._ud_idx = {1: 1}
    s.state = {"updated_ts": NOW - 3000, "pickem": ["x"]}
    monkeypatch.setattr(pickem_board, "underdog_rows", lambda *a: [{"key": "k", "book": "underdog"}])
    s.on_underdog_board([], NOW)
    assert s.state["pickem"] == ["x"]


def test_underdog_update_rebuilds_its_rows_when_prices_are_fresh(monkeypatch):
    """Regression 2026-12-01: a misplaced line made every quick Underdog update crash (NameError)."""
    from bot import ev_screener, pickem_board
    s = ev_screener.Screener()
    s._ud_idx, s.state = {"x": 1}, {"updated_ts": NOW - 10, "pickem": [{"book": "sleeper"}]}
    monkeypatch.setattr(pickem_board, "underdog_rows", lambda *a: [{"key": "k", "book": "underdog"}])
    monkeypatch.setattr(pt.T, "step", lambda *a, **k: 0)
    s.on_underdog_board([], NOW)
    assert [x["book"] for x in s.state["pickem"]] == ["sleeper", "underdog"]


def test_kickoff_price_must_come_from_a_book_at_the_exact_number(monkeypatch):
    """A nearby-number estimate is what picked the pick; it must never be its kickoff price too."""
    t = pt.PickTest()
    monkeypatch.setattr(pt, "T", t)
    t.last_settle = NOW * 10
    est = row(n_best=0, best_books={}, p_over_best=.56, p_over=None, n_sharp=0, quotes={})
    t.step([est], NOW, {"underdog"})
    t.step([est], NOW + 7100, {"underdog"})                      # still only the estimate near the start
    t.step([], NOW + 7300, {"underdog"})
    d = pt.conn().execute("SELECT close_p, close_done FROM picks").fetchone()
    assert d["close_done"] == 1 and d["close_p"] is None
