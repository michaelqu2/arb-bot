from bot import pick_categories as pc, pick_test as pt


def test_kickoff_estimate_moves_books_back_to_the_picks_number():
    q = {"fanduel": [21.5, 0.50], "draftkings": [21.5, 0.52], "pinnacle": [40.5, 0.5]}
    p, n, med = pt.kickoff_estimate(q, 20.5, "points", "over")
    assert n == 2 and med == 21.5
    assert p > 0.51                       # the books moved UP: an over at 20.5 is likelier than their 50-52% at 21.5
    pu, _, _ = pt.kickoff_estimate(q, 20.5, "points", "under")
    assert abs(p + pu - 1) < 1e-9


def test_kickoff_estimate_needs_two_books_and_a_known_stat():
    assert pt.kickoff_estimate({"fanduel": [21.5, 0.5]}, 20.5, "points", "over")[0] is None
    assert pt.kickoff_estimate({"a": [21.5, 0.5], "b": [21.5, 0.5]}, 20.5, None, "over")[0] is None


def test_verdicts():
    r = lambda m, lo, hi: {"m": m, "lo": lo, "hi": hi}  # noqa: E731
    assert pc.verdict({"games": 10}) == "Too early"
    assert pc.verdict({"games": 80, "kick_all": r(.01, .002, .02), "result": r(.02, -.1, .1)}) == "Usable"
    assert pc.verdict({"games": 30, "kick_all": r(.01, -.01, .02), "result": r(.02, -.1, .1)}) == "Promising"
    assert pc.verdict({"games": 80, "kick_all": r(-.02, -.03, -.01), "result": r(.02, -.1, .1)}) == "Not working"


def test_every_category_runs_on_a_bare_pick():
    p = {"app": "sleeper", "edge": .03, "n_best": 3, "mult": 1.0, "be": .55, "p_best": .57, "p_exch": None, "p_sharp": None,
         "books": {}, "spread": .01, "side": "under", "line": 1.5, "league": "NHL", "stat": "shots", "ts": 0, "start": 3600,
         "fbasis": None, "n_agree": 3, "n_fresh": 3}
    for key, _, _, _, f in pc.CATEGORIES:
        f(p)
