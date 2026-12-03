import math

from bot import account_clv, line_shift


def test_same_line_returns_the_same_chance():
    for stat, line in (("shots", 2.5), ("rushing_yds", 55.5), ("fantasy_points", 18.35), ("goals", 0.5), ("passing_yds", 230.5)):
        for choice in ("higher", "lower"):
            assert math.isclose(line_shift.prob_at_line(0.56, line, line, choice, stat), 0.56, abs_tol=1e-6)


def test_easier_number_means_a_higher_chance_for_both_sides():
    # Higher at a lower number, or lower at a higher number, is easier to hit.
    assert line_shift.prob_at_line(0.5, 2.5, 1.5, "higher", "shots") > 0.5
    assert line_shift.prob_at_line(0.5, 2.5, 3.5, "lower", "shots") > 0.5
    assert line_shift.prob_at_line(0.5, 79.5, 89.5, "lower", "rush_rec_yds") > 0.5
    assert line_shift.prob_at_line(0.5, 79.5, 89.5, "higher", "rush_rec_yds") < 0.5


def test_poisson_matches_a_hand_calculation():
    # 50% over 2.5 -> lambda ~ 2.674; P(X >= 2) = 1 - e^-l (1 + l)
    q = line_shift.prob_at_line(0.5, 2.5, 1.5, "higher", "goals")
    lam = line_shift._solve(lambda x: line_shift._pois_over(x, 2.5), 0.5, 1e-6, 30)
    assert math.isclose(q, 1 - math.exp(-lam) * (1 + lam), abs_tol=1e-9)


def test_model_choice_uses_underdogs_stat_ids():
    # Regression (2026-10-20): Underdog sends "rushing_yds", not "Rush Yards";
    # the first version matched display names and gave yards the default.
    assert line_shift.model_for("rushing_yds", 55.5)[:2] == ("negbin", 2.5)
    assert line_shift.model_for("receiving_yds", 40.5)[2] == "fitted"
    assert line_shift.model_for("points", 24.5)[:2] == ("negbin", 12.0)
    assert line_shift.model_for("goals", 0.5)[0] == "poisson"
    assert line_shift.model_for("fantasy_points", 18.35)[0] == "normal"
    assert line_shift.model_for("kills_on_maps_1_2", 30.5)[0] == "normal"
    assert line_shift.model_for("rushing_yds", 55.3)[0] == "normal"        # decimal line can't be a count


def test_negative_binomial_matches_a_hand_calculation():
    # NB size r, mean m: P(X=0) = (r/(r+m))**r; P(X>0.5) = 1 - that.
    m, r = 3.0, 2.0
    assert math.isclose(line_shift._nb_over(m, r, 0.5), 1 - (r / (r + m)) ** r, abs_tol=1e-12)
    # huge r tends to Poisson
    assert math.isclose(line_shift._nb_over(3.0, 1e7, 2.5), line_shift._pois_over(3.0, 2.5), abs_tol=1e-5)


def test_lumpy_yards_move_less_than_a_tight_stat():
    # The same 10-yard move shifts a running back's (lumpy) yards less than
    # a QB's (steadier) passing yards at a similar distance in sd terms.
    rb = line_shift.prob_at_line(0.5, 60.5, 70.5, "higher", "rushing_yds")
    flat = line_shift.prob_at_line(0.5, 60.5, 70.5, "higher", "passing_yds")    # normal, CV .30
    assert 0.5 - rb < 0.5 - flat


def test_unknown_stat_gets_no_estimate_and_receptions_use_the_count_model():
    # 2026-12-02: unknown stats fell back to a narrow normal curve (Woody Marks over 1.5 receptions: 83%)
    assert line_shift.prob_at_line(0.5, 60.5, 70.5, "higher", "unknown_stat") is None
    assert abs(line_shift.prob_at_line(0.388, 2.5, 1.5, "higher", "receiving_rec") - 0.649) < 0.01


def test_huge_moves_and_bad_inputs_are_left_out():
    assert line_shift.prob_at_line(0.5, 24.5, 60.5, "higher", "points") is None
    assert line_shift.prob_at_line(None, 2.5, 1.5, "higher", "shots") is None
    assert line_shift.prob_at_line(0.5, 2.5, 1.5, "pick", "shots") is None
    assert line_shift.prob_at_line(0.999, 2.5, 1.5, "higher", "shots") is None


def test_moved_leg_prefers_pinnacle_then_underdog():
    leg = {"line": 2.5, "choice": "higher", "stat": "shots",
           "p_pinnacle_at_line": 0.5, "pin_line": 1.5, "p_close_at_line": 0.6, "close_line": 3.5}
    q, how = account_clv.moved_line_estimate(leg)
    assert how["book"] == "Pinnacle" and q < 0.5        # 2.5+ is harder than 1.5+
    leg.pop("p_pinnacle_at_line")
    q, how = account_clv.moved_line_estimate(leg)
    assert how["book"] == "Underdog" and q > 0.6        # 2.5+ is easier than 3.5+
    assert account_clv.moved_line_estimate({"line": 2.5, "choice": "higher"}) is None


def test_pikkit_row_for_a_moved_line_gets_clv_and_expected_profit():
    leg = {"label": "A Higher 2.5 Shots", "sport": "NHL", "beat": True, "beat_basis": "line",
           "payout_odds": 1.87, "p_close_best": None, "line": 2.5, "choice": "higher",
           "stat": "shots", "close_line": 3.5, "line_move": 1.0, "ud_status": "line_moved",
           "p_close_at_line": 0.45, "scheduled_ts": 2_000}
    row = {"venue": "underdog", "market": "m", "label": "slip", "sport": "NHL", "type": "pick'em",
           "origin": "manual", "status": "settled", "result": "win", "first_ts": 1_000, "pnl": 2.0,
           "cost": 10.0, "legs": [leg, dict(leg)], "multiplier": 3.5}
    out = account_clv.pikkit_rows([row])
    r = out[0]
    assert r["estimated"]["book"] == "Underdog"
    assert r["kick_prob"]["novig"] > 0.45 and r["clv"]["novig"] is not None and r["ev"]["novig"] is not None
    assert r["beat"]["novig"] == (r["kick_prob"]["novig"] > 1 / 1.87)


def test_all_or_nothing_stats_get_no_estimate():
    # "Longest reception higher 0.5" is really "makes any catch" - a lump at 0.
    assert line_shift.prob_at_line(0.6, 1.5, 0.5, "higher", "receiving_long") is None
    assert line_shift.prob_at_line(0.6, 0.5, 1.5, "higher", "anytime_td") is None
