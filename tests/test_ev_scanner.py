"""
Adversarial tests for bot/ev_scanner.py. Plain pytest functions with
`_`-prefixed factory helpers, matching test_arb_scanner_nfl.py's style.
"""

from datetime import date

import pytest

from bot import config
from bot.ev_matcher import MatchedVsSharp
from bot.ev_scanner import (
    best_ev_opportunity,
    check_ev_opportunities,
    compute_edge,
    compute_trade_size,
)
from bot.nfl_ingest import GameSide, NormalizedGame
from bot.sharp_ingest import NormalizedSharpGame, SharpQuote


def _matched(venue="kalshi", sport="nfl", away_ask=0.40, home_ask=0.60,
            away_fair=0.50, home_fair=0.50, flags=None):
    venue_sides = {
        "bears": GameSide(team="bears", ref="v-bears", bid=None, ask=away_ask,
                          price_source="test"),
        "panthers": GameSide(team="panthers", ref="v-panthers", bid=None,
                             ask=home_ask, price_source="test"),
    }
    venue_record = NormalizedGame(
        venue=venue, sport=sport, game_date=date(2026, 9, 13), away="bears",
        home="panthers", event_ref="v-g", sides=venue_sides,
        match_key="k", game_key="k",
    )
    sharp_sides = {
        "bears": SharpQuote(outcome="bears", fair_prob=away_fair, n_books=3),
        "panthers": SharpQuote(outcome="panthers", fair_prob=home_fair, n_books=3),
    }
    sharp_record = NormalizedSharpGame(
        sport=sport, game_date=date(2026, 9, 13), away="bears", home="panthers",
        event_ref="s-g", sides=sharp_sides, match_key="k", game_key="k",
    )
    return MatchedVsSharp(
        match_key="k", game_date=date(2026, 9, 13), away="bears", home="panthers",
        venue=venue, sport=sport, family="game", venue_record=venue_record,
        sharp_record=sharp_record, flags=flags or [],
    )


def test_compute_edge_matches_hand_calculation():
    fee_coef = config.KALSHI_NFL_FEE_COEF
    edge = compute_edge(0.40, 0.50, fee_coef)
    expected = 0.50 - 0.40 - fee_coef * 0.40 * 0.60
    assert edge == pytest.approx(expected)


def test_underpriced_side_clears_threshold():
    # away ask 0.40 but sharp consensus says fair is 0.50 - a real edge
    m = _matched(away_ask=0.40, home_ask=0.60, away_fair=0.50, home_fair=0.50)
    opps = check_ev_opportunities(m)
    assert any(o["outcome"] == "bears" for o in opps)


def test_fairly_priced_sides_clear_nothing():
    # ask matches fair prob exactly - after fees this must be negative, never positive
    m = _matched(away_ask=0.50, home_ask=0.50, away_fair=0.50, home_fair=0.50)
    opps = check_ev_opportunities(m)
    assert opps == []


def test_missing_ask_is_skipped_not_errored():
    m = _matched()
    m.venue_record.sides["bears"].ask = None
    opps = check_ev_opportunities(m)
    assert all(o["outcome"] != "bears" for o in opps)


def test_missing_sharp_quote_for_a_side_is_skipped():
    m = _matched()
    del m.sharp_record.sides["bears"]
    opps = check_ev_opportunities(m)
    assert all(o["outcome"] != "bears" for o in opps)


def test_unknown_venue_sport_pair_returns_nothing():
    m = _matched(venue="draftkings", sport="nfl")  # not a real tradeable venue
    assert check_ev_opportunities(m) == []
    assert best_ev_opportunity(m) is None


def test_check_ev_opportunities_ignores_flags_on_purpose():
    m = _matched(away_ask=0.40, home_ask=0.60, away_fair=0.50, home_fair=0.50,
                 flags=["some flag"])
    opps = check_ev_opportunities(m)
    assert any(o["outcome"] == "bears" for o in opps)


def test_best_ev_opportunity_picks_the_highest_edge_even_if_negative():
    m = _matched(away_ask=0.55, home_ask=0.55, away_fair=0.50, home_fair=0.50)
    best = best_ev_opportunity(m)
    assert best is not None
    assert best["net_edge"] < 0


def test_best_ev_opportunity_none_when_no_sides_scoreable():
    m = _matched()
    m.venue_record.sides["bears"].ask = None
    m.venue_record.sides["panthers"].ask = None
    assert best_ev_opportunity(m) is None


def test_compute_trade_size_at_zero_edge_is_the_minimum():
    assert compute_trade_size(0.0) == config.EV_TRADE_SIZE_MIN_DOLLARS


def test_compute_trade_size_negative_edge_floors_at_the_minimum():
    # Defensive only - check_ev_opportunities never hands this function a
    # negative edge in practice, but it must not bet a negative amount.
    assert compute_trade_size(-0.05) == config.EV_TRADE_SIZE_MIN_DOLLARS


def test_compute_trade_size_at_or_above_the_cap_edge_is_the_maximum():
    assert compute_trade_size(config.EV_TRADE_SIZE_EDGE_AT_MAX) == config.EV_TRADE_SIZE_MAX_DOLLARS
    # A huge, likely-thin-quote-artifact edge must still be CAPPED, not
    # scaled up further - the whole point of not using unclamped Kelly.
    assert compute_trade_size(0.90) == config.EV_TRADE_SIZE_MAX_DOLLARS


def test_compute_trade_size_scales_linearly_between_the_bounds():
    half_edge = config.EV_TRADE_SIZE_EDGE_AT_MAX / 2
    size = compute_trade_size(half_edge)
    expected_midpoint = (config.EV_TRADE_SIZE_MIN_DOLLARS + config.EV_TRADE_SIZE_MAX_DOLLARS) / 2
    assert size == pytest.approx(expected_midpoint, abs=0.01)


# --- odds-based size scaling, added 2026-09-20 (Michael: "size the bet
# based on how much ev it has as well as its odds. if the odds are low
# the bet size should be low too") -------------------------------------


def test_compute_trade_size_without_fair_prob_is_unchanged(monkeypatch):
    # Backwards compatible - every existing caller that only cares about
    # edge-based sizing must see identical behavior to before this change.
    assert compute_trade_size(0.05) == compute_trade_size(0.05, None)


def test_compute_trade_size_at_the_fair_prob_floor_is_scaled_to_the_min_multiplier(monkeypatch):
    monkeypatch.setattr(config, "EV_MIN_FAIR_PROB", 0.10)
    monkeypatch.setattr(config, "EV_TRADE_SIZE_MIN_ODDS_MULTIPLIER", 0.25)
    monkeypatch.setattr(config, "EV_TRADE_SIZE_FAIR_PROB_AT_FULL_SIZE", 0.50)
    full_size = compute_trade_size(config.EV_TRADE_SIZE_EDGE_AT_MAX)
    longshot_size = compute_trade_size(config.EV_TRADE_SIZE_EDGE_AT_MAX, fair_prob=0.10)
    assert longshot_size == pytest.approx(
        max(config.EV_TRADE_SIZE_MIN_DOLLARS, full_size * 0.25), abs=0.01)
    assert longshot_size < full_size


def test_compute_trade_size_at_or_above_full_size_fair_prob_has_no_penalty(monkeypatch):
    monkeypatch.setattr(config, "EV_TRADE_SIZE_FAIR_PROB_AT_FULL_SIZE", 0.50)
    full_size = compute_trade_size(config.EV_TRADE_SIZE_EDGE_AT_MAX)
    favorite_size = compute_trade_size(config.EV_TRADE_SIZE_EDGE_AT_MAX, fair_prob=0.70)
    assert favorite_size == full_size


def test_compute_trade_size_odds_penalty_never_drops_below_the_dollar_minimum(monkeypatch):
    monkeypatch.setattr(config, "EV_MIN_FAIR_PROB", 0.10)
    monkeypatch.setattr(config, "EV_TRADE_SIZE_MIN_ODDS_MULTIPLIER", 0.01)
    size = compute_trade_size(0.0, fair_prob=0.10)  # zero edge AND worst odds
    assert size == config.EV_TRADE_SIZE_MIN_DOLLARS


def test_compute_trade_size_scales_smoothly_between_the_odds_bounds(monkeypatch):
    monkeypatch.setattr(config, "EV_MIN_FAIR_PROB", 0.10)
    monkeypatch.setattr(config, "EV_TRADE_SIZE_MIN_ODDS_MULTIPLIER", 0.25)
    monkeypatch.setattr(config, "EV_TRADE_SIZE_FAIR_PROB_AT_FULL_SIZE", 0.50)
    midpoint_fair_prob = (0.10 + 0.50) / 2  # 0.30
    full_size = compute_trade_size(config.EV_TRADE_SIZE_EDGE_AT_MAX)
    mid_size = compute_trade_size(config.EV_TRADE_SIZE_EDGE_AT_MAX, fair_prob=midpoint_fair_prob)
    expected_multiplier = 0.25 + 0.5 * (1.0 - 0.25)  # halfway between floor and 1.0
    assert mid_size == pytest.approx(full_size * expected_multiplier, abs=0.01)


def test_tennis_atp_and_wta_fee_coefficients_are_wired():
    # Both tours must resolve a real fee coefficient on both venues -
    # before this was added, an unknown (venue, sport) pair silently
    # scored nothing (see test_unknown_venue_sport_pair_returns_nothing
    # above), which is exactly what would have happened here by accident.
    for sport in ("tennis_atp", "tennis_wta"):
        for venue in ("kalshi", "polymarket_us"):
            m = _matched(venue=venue, sport=sport, away_ask=0.40, home_ask=0.60,
                        away_fair=0.50, home_fair=0.50)
            opps = check_ev_opportunities(m)
            assert any(o["outcome"] == "bears" for o in opps), (venue, sport)
