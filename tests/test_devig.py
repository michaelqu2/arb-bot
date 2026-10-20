"""
Adversarial tests for bot/devig.py — the math this subsystem's +EV signal
lives or dies on (see the module docstring's "core risk" note). Plain
pytest functions, no classes/fixtures, matching this repo's existing style
(test_nfl_ingest.py etc).
"""

import pytest

from bot.devig import american_to_implied_prob, devig_market


# --- american_to_implied_prob ---------------------------------------


def test_favorite_odds_give_implied_prob_above_half():
    assert american_to_implied_prob(-150) == pytest.approx(0.6)


def test_underdog_odds_give_implied_prob_below_half():
    assert american_to_implied_prob(+130) == pytest.approx(100 / 230)


def test_even_money_is_exactly_half():
    assert american_to_implied_prob(-100) == pytest.approx(0.5)
    assert american_to_implied_prob(+100) == pytest.approx(0.5)


def test_zero_odds_is_invalid():
    assert american_to_implied_prob(0) is None


def test_odds_strictly_between_negative_100_and_100_is_invalid():
    # No real American price ever falls in this gap - a value like +50
    # here is a unit mistake (decimal odds? a typo?), not a real quote.
    assert american_to_implied_prob(50) is None
    assert american_to_implied_prob(-50) is None
    assert american_to_implied_prob(1) is None


def test_non_numeric_odds_is_invalid():
    assert american_to_implied_prob("N/A") is None
    assert american_to_implied_prob(None) is None


def test_numeric_string_odds_still_parses():
    assert american_to_implied_prob("-150") == pytest.approx(0.6)


def test_extreme_favorite_stays_a_valid_probability_below_one():
    p = american_to_implied_prob(-10000)
    assert p is not None
    assert 0.99 < p < 1.0


# --- devig_market -----------------------------------------------------


def test_symmetric_vig_devigs_to_exactly_fifty_fifty():
    # -110/-110 is the canonical "standard vig" quote on a pick'em game -
    # since both sides carry identical vig, the fair split must come out
    # exactly even once it's removed.
    fair = devig_market({"home": -110, "away": -110})
    assert fair == pytest.approx({"home": 0.5, "away": 0.5})


def test_asymmetric_odds_hand_computed():
    # home -150, away +130: implied probs are 0.6 and 100/230, which sum
    # to more than 1.0 (the vig) - devig rescales both by that same sum.
    fair = devig_market({"home": -150, "away": +130})
    implied_home = 0.6
    implied_away = 100 / 230
    total = implied_home + implied_away
    assert fair == pytest.approx({
        "home": implied_home / total,
        "away": implied_away / total,
    })


def test_fair_probabilities_always_sum_to_one():
    fair = devig_market({"home": -150, "away": +130})
    assert sum(fair.values()) == pytest.approx(1.0)


def test_three_way_market_sums_to_one():
    # NFL moneyline can genuinely have a tie outcome (see bot/config.py's
    # NFL note) - devig_market must handle N outcomes, not just 2.
    fair = devig_market({"home": -120, "away": +250, "tie": +1000})
    assert sum(fair.values()) == pytest.approx(1.0)
    # the heavy favorite should still end up with the largest fair share
    assert fair["home"] > fair["away"] > fair["tie"]


def test_favorite_keeps_larger_share_after_devig():
    fair = devig_market({"home": -150, "away": +130})
    assert fair["home"] > fair["away"]


def test_missing_side_returns_none_not_a_guess():
    assert devig_market({"home": -150, "away": None}) is None


def test_single_sided_market_returns_none():
    assert devig_market({"home": -150}) is None


def test_empty_market_returns_none():
    assert devig_market({}) is None


def test_invalid_price_anywhere_taints_the_whole_market():
    # One bad price (here, in the unit-mistake gap) rejects the WHOLE
    # market rather than silently devigging just the other side against
    # a garbage number.
    assert devig_market({"home": -150, "away": 50}) is None


def test_none_market_returns_none():
    assert devig_market(None) is None


def test_power_two_way_sums_to_one_and_shades_the_longshot():
    from bot import devig
    a, b = 1 / 1.5, 1 / 2.6                       # favourite / longshot with margin
    pa, pb = devig.power_two_way(a, b), devig.power_two_way(b, a)
    assert abs(pa + pb - 1) < 1e-9
    mult_b = b / (a + b)
    assert pb < mult_b                            # power takes more margin off the longshot
    assert devig.power_two_way(0.5, 0.5) == 0.5   # no margin -> unchanged
    assert devig.power_two_way(0, 0.5) is None
