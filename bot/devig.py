"""
Devigging: convert a sharp sportsbook's posted American odds (each side
priced with the book's built-in margin/"vig" baked in) into that book's
implied FAIR probability, with the margin removed.

This is the riskiest new math in the +EV-vs-sharp-book comparison
subsystem — this subsystem's analogue of CLAUDE.md's "core risk" section
(a wrong devig silently produces a false +EV signal the same way a bad
team-match silently produces a false arb). Treat any change here with the
same suspicion: test adversarially, never assume a formula is right just
because it looks right.

Method: proportional (multiplicative) no-vig. Convert each side's American
odds to its own implied probability (these sum to MORE than 1.0 — that
excess is the vig), then rescale every side by the same factor so they sum
to exactly 1.0. This is the standard baseline "no-vig fair odds" method
(what OddsJam/PickTheOdds-style tools compute by default). It is not the
most accurate method for extreme longshot markets — Shin's method / power
devigging correct for a favorite-longshot bias sharp books' own odds show
at the far tails — but for the near-even two- and three-way sports markets
this project targets (moneyline/spread/total), proportional devigging is
standard and defensible. A more accurate method can replace the body of
devig_market() later without changing any caller — every caller only sees
its dict-in/dict-out shape.
"""

from __future__ import annotations


def american_to_implied_prob(odds) -> float | None:
    """
    Convert one side's American odds to its own implied probability (the
    vig is still baked in — this is NOT the fair probability by itself).

    Returns None for anything that isn't a legitimate American odds value:
    not a number, exactly 0, or strictly between -100 and +100 (no real
    American price ever falls in that gap — a value like +50 there is a
    unit mistake, not a real quote, and is rejected rather than silently
    turned into a nonsense probability).
    """
    if odds is None:
        return None
    try:
        odds = float(odds)
    except (TypeError, ValueError):
        return None
    if odds == 0:
        return None
    if -100 < odds < 100:
        return None
    if odds > 0:
        return 100.0 / (odds + 100.0)
    return -odds / (-odds + 100.0)


def devig_market(odds: dict) -> dict | None:
    """
    Take a market's full set of American odds — one entry per outcome,
    e.g. {"home": -150, "away": +130} for a two-way moneyline, or a
    three-way market with a tie — and return the no-vig FAIR probability
    per outcome, proportionally rescaled to sum to exactly 1.0.

    Returns None (never guesses) if: fewer than 2 outcomes are given, ANY
    single odds value fails to parse per american_to_implied_prob's
    contract above (one bad price taints the whole market, so the whole
    market is rejected, not just that side), or the implied probabilities
    don't sum to something devig-able (<= 0 — can't happen with valid
    American odds, but checked rather than trusting that blindly).
    """
    if not odds or len(odds) < 2:
        return None

    implied = {}
    for outcome, american in odds.items():
        prob = american_to_implied_prob(american)
        if prob is None:
            return None
        implied[outcome] = prob

    total = sum(implied.values())
    if total <= 0:
        return None

    return {outcome: prob / total for outcome, prob in implied.items()}
