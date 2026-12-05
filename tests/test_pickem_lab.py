from bot import db, ev_screener as es, pickem_lab as pl


def _side(d):
    return {"byBookmaker": {k: {"odds": o, "available": True, "overUnder": ln, "lastUpdatedAt": None} for k, (o, ln) in d.items()}}


def test_a_one_sided_exchange_price_never_enters_the_market_average():
    o = _side({"fanduel": ("-113", 19.5), "draftkings": ("-110", 19.5), "polymarket_bot": ("-108.33", 19.5)})
    u = _side({"fanduel": ("-113", 19.5), "draftkings": ("-114", 19.5), "polymarket_bot": ("-4900", 19.5)})
    r = es.pickem_fair(o, u, 19.5, "receiving_yds", True)
    assert "polymarket_bot" in r["mkt_dropped"] and set(r["mkt_books"]) == {"fanduel", "draftkings"}
    assert abs(r["p_over_mkt"] - .4977) < .001 and "polymarket_bot" not in r["quotes"]
    assert es.bad_two_way("polymarket_bot", .12) and not es.bad_two_way("fanduel", .07)
    assert es.bad_two_way("fanduel", -.02)


def test_books_at_another_number_are_kept_as_moved_prices():
    o = _side({"pinnacle": ("-110", 21.5), "fanduel": ("-113", 19.5)})
    u = _side({"pinnacle": ("-110", 21.5), "fanduel": ("-113", 19.5)})
    r = es.pickem_fair(o, u, 19.5, "points", True)
    assert r["moved"]["pinnacle"] > .55 and "fanduel" not in r["moved"]
    assert r["quotes"]["pinnacle"][0] == 21.5


def _row(**k):
    return dict({"source": "underdog_board", "period": "", "live": False, "player": "P", "quotes": {"fanduel": [19.5, .52]},
                 "start_ts": 10_000.0, "line": 19.5, "event_id": "nba:A@B-20261130", "odd_id": "points-P_1_NBA-game-ou-over",
                 "book": "underdog", "league": "NBA", "event": "A @ B", "stat": "Points", "ls_stat": "points",
                 "mult_over": 1.0, "mult_under": .9, "mkt_dropped": {}}, **k)


def test_lab_records_first_and_last_and_grades(monkeypatch):
    lab = pl.Lab()
    lab.last_settle = 1e18
    assert lab.record([_row(), _row(live=True), _row(source="x"), _row(line=20.0), _row(period="1H")], 1000.0)["new"] == 1
    assert lab.record([_row(quotes={"fanduel": [19.5, .60]})], 1060.0) == {"new": 0, "updated": 0}
    assert lab.record([_row(quotes={"fanduel": [19.5, .55]})], 9000.0)["updated"] == 1
    r = db._acct_select("SELECT * FROM pk_lab")[0]
    assert ".52" in r["first_json"] and ".55" in r["last_json"]
    ev = {"eventID": "nba:A@B-20261130", "odds": {"points-P_1_NBA-game-ou-over": {"score": 20.0}}}
    assert pl.settle(10_000.0 + 3600, lambda ids: [ev]) == 0                 # too early
    assert pl.settle(10_000.0 + 4 * 3600, lambda ids: [ev]) == 1
    assert db._acct_select("SELECT actual, result FROM pk_lab")[0] == {"actual": 20.0, "result": "over"}


def test_lab_voids_a_player_with_no_stat_only_once_stats_are_in():
    lab = pl.Lab()
    lab.last_settle = 1e18
    lab.record([_row()], 1000.0)
    other = {"eventID": "nba:A@B-20261130", "odds": {"points-Q_1_NBA-game-ou-over": {"score": 3.0}}}
    bare = {"eventID": "nba:A@B-20261130", "odds": {"points-home-game-ml-home": {"score": 100.0}}}
    assert pl.settle(10_000.0 + 9 * 3600, lambda ids: [bare]) == 0
    assert pl.settle(10_000.0 + 9 * 3600, lambda ids: [other]) == 1
    assert db._acct_select("SELECT result FROM pk_lab")[0]["result"] == "void"


def test_best_price_averages_every_book_at_the_number():
    # 2026-12-02 (tools/pickem_accuracy.py): every book at the number, plain average; a book at another
    # number is used only when NO book is at the number
    o = _side({"pinnacle": ("-110", 21.5), "fanduel": ("-113", 19.5), "draftkings": ("-120", 19.5)})
    u = _side({"pinnacle": ("-110", 21.5), "fanduel": ("-113", 19.5), "draftkings": ("-105", 19.5)})
    r = es.pickem_fair(o, u, 19.5, "points", True)
    assert r["n_best"] == 2 and "pinnacle" not in r["best_books"] and .50 < r["p_over_best"] < .53
    assert r["fair_basis"] == "1-2" and r["need_edge"] == .04
    o["byBookmaker"]["pinnacle"]["overUnder"] = u["byBookmaker"]["pinnacle"]["overUnder"] = 19.5
    r = es.pickem_fair(o, u, 19.5, "points", True)
    assert r["n_best"] == 3 and abs(r["p_over_best"] - sum(r["best_books"].values()) / 3) < 1e-9
    assert r["fair_basis"] == "3+" and r["need_edge"] == .02


def test_single_book_above_60_is_pulled_in():
    assert es.single_book_adjust(.58) == .58
    assert abs(es.single_book_adjust(.65) - .6125) < 1e-9
    assert abs(es.single_book_adjust(.35) - .3875) < 1e-9
    assert abs(es.single_book_adjust(.70) - (.70 - .01875)) < 1e-9          # tapering
    assert es.single_book_adjust(.19) == .19 and es.single_book_adjust(.85) == .85   # long shots untouched
    o = _side({"fanduel": ("-200", 19.5)})
    u = _side({"fanduel": ("+165", 19.5)})
    r = es.pickem_fair(o, u, 19.5, "points", True)
    assert r["n_best"] == 1 and r["p_over_best"] < r["p_over_mkt"] and r["p_over_best"] > .6


def test_nearby_number_only_when_no_book_at_it():
    o = _side({"fanduel": ("-110", 20.5), "draftkings": ("-110", 20.5)})
    u = _side({"fanduel": ("-110", 20.5), "draftkings": ("-110", 20.5)})
    r = es.pickem_fair(o, u, 19.5, "points", True)
    assert r["n_best"] == 0 and r["fair_basis"] == "nearby" and r["need_edge"] == .04
    raw = sum(r["moved"].values()) / len(r["moved"])
    k, bar, cap = es.nearby_trust(r["nearby_jump"], 19.5)
    assert raw > .5 and abs(r["p_over_best"] - min(.5 + k * (raw - .5), cap)) < 1e-9 and r["need_edge"] == bar
    assert set(r["nearby_src"]) == {"fanduel", "draftkings"} and r["nearby_src"]["fanduel"][0] == 20.5     # where it came from
    assert abs(r["nearby_src"]["fanduel"][2] - r["moved"]["fanduel"]) < 1e-4


def test_nearby_trust_depends_on_jump_and_line():
    assert es.nearby_trust(.05, 20.5) == (1.0, .04, .85)       # lines 6+: the converted chance as is (refit 2026-12-04)
    assert es.nearby_trust(.15, 20.5) == (1.0, .04, .85)
    assert es.nearby_trust(.25, 20.5) == (.85, .05, .80)
    assert es.nearby_trust(.40, 20.5) is None
    assert es.nearby_trust(.05, 1.5) == (.60, .08, .70)        # small lines: little trust, capped
    assert es.nearby_trust(.05, 3.5) == (.90, .05, .75)


def test_nearby_estimate_caps_small_lines():
    p, bar = es.nearby_estimate(.90, .1, 1.5)
    assert abs(p - .70) < 1e-9 and bar == .08                  # .5 + .6 * .4 = .74 -> capped at 70%
    p, _ = es.nearby_estimate(.10, .1, 1.5)
    assert abs(p - .30) < 1e-9                                 # same cap on the under side


def test_half_lines_need_two_books_and_no_nearby():
    one = _side({"fanduel": ("+150", .5)})
    r = es.pickem_fair(one, _side({"fanduel": ("-180", .5)}), .5, "points", True)
    assert r["p_over_best"] is None and r["fair_basis"] is None          # one book at 0.5: no price
    two_o = _side({"fanduel": ("+150", .5), "draftkings": ("+145", .5)})
    two_u = _side({"fanduel": ("-180", .5), "draftkings": ("-175", .5)})
    assert es.pickem_fair(two_o, two_u, .5, "points", True)["p_over_best"] is not None
    assert es.nearby_trust(.05, .5) is None


def test_no_nearby_estimate_for_low_yards_lines():
    from bot import ev_screener as es
    assert not es.nearby_ok("rushing_yds", 1.5)
    assert not es.nearby_ok("receiving_yds", 9.5)
    assert es.nearby_ok("rushing_yds", 45.5)
    assert es.nearby_ok("rushing_att", 1.5)
    assert es.nearby_ok(None, 1.5)


def test_nhl_nearby_keeps_the_whole_conversion():
    from bot import ev_screener as es
    assert es.nearby_trust(0.30, 1.5, "NHL") == (1.0, 0.05, 0.97)       # NBA rule would cap at 70% / give None
    assert es.nearby_estimate(0.92, 0.30, 1.5, "NHL") == (0.92, 0.05)
    assert es.nearby_estimate(0.92, 0.30, 1.5)[0] == 0.70                # other leagues unchanged
    assert es.nearby_trust(0.50, 1.5, "NHL") is None
    assert es.nearby_trust(0.10, 0.5, "NHL") is None


def _ou(book_lines):
    """over/under entries: {book: (line, over_american, under_american)}"""
    ov = {"byBookmaker": {b: {"odds": str(o), "overUnder": str(l), "available": True} for b, (l, o, u) in book_lines.items()}}
    un = {"byBookmaker": {b: {"odds": str(u), "overUnder": str(l), "available": True} for b, (l, o, u) in book_lines.items()}}
    return ov, un


def test_qb_rush_yards_step_per_yard():
    from bot import ev_screener as es
    ov, un = _ou({"fanduel": (2.5, -105, -115), "draftkings": (2.5, -105, -115)})
    f = es.pickem_fair(ov, un, 1.5, "rushing_yds", True, league="NFL", is_qb=True)
    assert f["fair_basis"] == "nearby"
    p25 = f["p_over_best"] - es.QB_RUSH_STEP
    assert 0.48 < p25 < 0.53                                   # the books' own ~51% at 2.5, plus 4.5 pts
    assert es.pickem_fair(ov, un, 1.5, "rushing_yds", True, league="NFL", is_qb=False)["p_over_best"] is None


def test_passers_are_players_with_passing_props():
    from bot import ev_screener as es
    ev = {"odds": {"passing_yards-BRYCE_YOUNG_1_NFL-game-ou-over": {}, "rushing_yards-CHUBA_HUBBARD_1_NFL-game-ou-over": {}}}
    assert es.passers(ev) == {"BRYCE_YOUNG_1_NFL"}
