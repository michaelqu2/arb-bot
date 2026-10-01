"""
arb_scanner.same_venue_arb() — added 2026-09-14 after rechecking a live
run's flagged windows by hand, at Michael's request, found a real Kalshi
tennis match-winner market (two separately-quoted tickers) sitting at a
combined ask of ~0.79-0.83 for over an hour: a same-venue arb needs no
cross-venue settlement-correlation assumption at all, unlike every other
combo in arb_scanner.py. Uses the real GameSide/NormalizedGame shape
(moneyline's) since same_venue_arb() only cares about the generic
`.venue`/`.sides` shape every Normalized* record shares.
"""

from datetime import date

from bot.arb_scanner import same_venue_arb
from bot.mlb_ingest import GameSide, NormalizedGame

FEE_COEF = 0.07  # a real per-sport Kalshi coefficient - the exact value doesn't matter here


def _game(*, a_ask, b_ask, a_ref="T-A", b_ref="T-B", a_size=None, b_size=None):
    sides = {
        "A": GameSide("A", a_ref, None, a_ask, "test", ask_size=a_size),
        "B": GameSide("B", b_ref, None, b_ask, "test", ask_size=b_size),
    }
    return NormalizedGame(
        venue="kalshi", sport="mlb", game_date=date(2026, 9, 14),
        away="A", home="B", event_ref="evt", sides=sides,
        match_key="k", game_key="k",
    )


def test_returns_none_for_a_record_with_more_or_fewer_than_two_sides():
    g = _game(a_ask=0.4, b_ask=0.4)
    g.sides["C"] = GameSide("C", "T-C", None, 0.1, "test")
    assert same_venue_arb(g, FEE_COEF) is None


def test_returns_none_when_the_two_sides_share_one_ref():
    """A totals/spread-style yes/no pair on ONE ticker is mathematically
    linked (yes_ask = 100 - no_bid) and always sums to ~$1 by
    construction - not a real finding, so this must not report it."""
    g = _game(a_ask=0.4, b_ask=0.55, a_ref="SAME-TICKER", b_ref="SAME-TICKER")
    assert same_venue_arb(g, FEE_COEF) is None


def test_returns_none_when_either_ask_is_missing():
    g = _game(a_ask=None, b_ask=0.4)
    assert same_venue_arb(g, FEE_COEF) is None


def test_finds_a_real_same_venue_arb_below_a_dollar():
    """Modeled directly on the real case: two independently-quoted Kalshi
    tickers summing to ~0.80."""
    g = _game(a_ask=0.14, b_ask=0.67, a_size=100, b_size=50)
    combo = same_venue_arb(g, FEE_COEF)
    assert combo is not None
    assert combo["combined_cost"] == 0.81
    assert combo["net_edge"] > 0.15  # ~19c gross, fees are small at these prices
    assert combo["kalshi_ask_size"] == 50  # the binding (smaller) size
    assert combo["direction"] == "kalshi:A+kalshi:B"
    assert combo["leg_1_ref"] == "T-A" and combo["leg_2_ref"] == "T-B"


def test_no_edge_when_the_two_sides_sum_to_about_a_dollar():
    g = _game(a_ask=0.45, b_ask=0.55)
    combo = same_venue_arb(g, FEE_COEF)
    assert combo is not None
    assert combo["net_edge"] < 0  # fees alone push a fair-priced pair negative


def test_ask_size_is_none_when_either_side_size_is_unknown():
    g = _game(a_ask=0.4, b_ask=0.4, a_size=100, b_size=None)
    combo = same_venue_arb(g, FEE_COEF)
    assert combo["kalshi_ask_size"] is None
