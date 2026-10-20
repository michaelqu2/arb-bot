import math

from bot import account_clv, line_shift


def test_same_line_returns_the_same_chance():
    for stat, line in (("Shots on Goal", 2.5), ("Rush Yards", 55.5), ("Fantasy Points", 18.35)):
        for choice in ("higher", "lower"):
            assert math.isclose(line_shift.prob_at_line(0.56, line, line, choice, stat), 0.56, abs_tol=1e-6)


def test_easier_number_means_a_higher_chance_for_both_sides():
    # Higher at a lower number, or lower at a higher number, is easier to hit.
    assert line_shift.prob_at_line(0.5, 2.5, 1.5, "higher", "Shots on Goal") > 0.5
    assert line_shift.prob_at_line(0.5, 2.5, 3.5, "lower", "Shots on Goal") > 0.5
    assert line_shift.prob_at_line(0.5, 79.5, 89.5, "lower", "Rush + Rec Yards") > 0.5
    assert line_shift.prob_at_line(0.5, 79.5, 89.5, "higher", "Rush + Rec Yards") < 0.5


def test_poisson_matches_a_hand_calculation():
    # 50% over 2.5 -> lambda ~ 2.674; P(X >= 2) = 1 - e^-l (1 + l)
    q = line_shift.prob_at_line(0.5, 2.5, 1.5, "higher", "Shots on Goal")
    lam = line_shift._solve(lambda x: line_shift._pois_over(x, 2.5), 0.5, 1e-6, 30)
    assert math.isclose(q, 1 - math.exp(-lam) * (1 + lam), abs_tol=1e-9)


def test_model_choice():
    assert line_shift.model_for("Shots on Goal", 2.5)[0] == "poisson"
    assert line_shift.model_for("Fantasy Points", 12.5)[0] == "normal"     # decimals/fantasy
    assert line_shift.model_for("Rush Yards", 9.5)[0] == "normal"
    assert line_shift.model_for("Points", 24.5)[0] == "normal"             # big line


def test_huge_moves_and_bad_inputs_are_left_out():
    assert line_shift.prob_at_line(0.5, 24.5, 60.5, "higher", "Points") is None
    assert line_shift.prob_at_line(None, 2.5, 1.5, "higher", "Shots") is None
    assert line_shift.prob_at_line(0.5, 2.5, 1.5, "pick", "Shots") is None
    assert line_shift.prob_at_line(0.999, 2.5, 1.5, "higher", "Shots") is None


def test_moved_leg_prefers_pinnacle_then_underdog():
    leg = {"line": 2.5, "choice": "higher", "stat": "Shots on Goal",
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
           "stat": "Shots on Goal", "close_line": 3.5, "line_move": 1.0, "ud_status": "line_moved",
           "p_close_at_line": 0.45, "scheduled_ts": 2_000}
    row = {"venue": "underdog", "market": "m", "label": "slip", "sport": "NHL", "type": "pick'em",
           "origin": "manual", "status": "settled", "result": "win", "first_ts": 1_000, "pnl": 2.0,
           "cost": 10.0, "legs": [leg, dict(leg)], "multiplier": 3.5}
    out = account_clv.pikkit_rows([row])
    r = out[0]
    assert r["estimated"]["book"] == "Underdog"
    assert r["kick_prob"]["novig"] > 0.45 and r["clv"]["novig"] is not None and r["ev"]["novig"] is not None
    assert r["beat"]["novig"] == (r["kick_prob"]["novig"] > 1 / 1.87)
