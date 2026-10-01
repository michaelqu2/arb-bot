"""
Adversarial tests for the tennis functions in bot/arb_scanner.py — same
shape as test_arb_scanner_nfl.py: confirm a real cross-venue mispricing
clears MIN_ARB_EDGE, confirm a missing ask never fabricates a combo.
"""

from datetime import date

from bot import config
from bot.arb_scanner import (best_tennis_match_combo, best_tennis_set_winner_combo,
                             best_tennis_spread_combo, best_tennis_total_combo,
                             check_matched_tennis_match)
from bot.tennis_ingest import NormalizedMatch, NormalizedSetWinner, NormalizedSpread, NormalizedTotal, Side
from bot.tennis_matcher import MatchedMatch, MatchedSetWinner, MatchedSpread, MatchedTotal


def _side(venue, s, ask):
    return Side(side=s, ref=f"{venue}-{s}", bid=None, ask=ask, price_source="t")


def _matched_match(k_a_ask=0.30, k_b_ask=0.65, p_a_ask=0.65, p_b_ask=0.30):
    def nm(venue, a_ask, b_ask):
        return NormalizedMatch(venue=venue, sport="tennis", tour="atp",
                               match_date=date(2026, 9, 14), player_a="a", player_b="b",
                               event_ref=venue,
                               sides={"a": _side(venue, "a", a_ask), "b": _side(venue, "b", b_ask)},
                               match_key="k", game_key="k")
    return MatchedMatch(tour="atp", match_key="k", match_date=date(2026, 9, 14),
                        player_a="a", player_b="b",
                        kalshi=nm("kalshi", k_a_ask, k_b_ask),
                        polymarket=nm("polymarket_us", p_a_ask, p_b_ask), flags=[])


def test_match_combo_clears_edge_on_a_real_mispricing():
    m = _matched_match()
    combo = best_tennis_match_combo(m)
    assert combo is not None
    assert combo["net_edge"] > config.MIN_ARB_EDGE
    opps = check_matched_tennis_match(m)
    assert len(opps) >= 1


def test_match_combo_none_without_asks():
    m = _matched_match()
    m.kalshi.sides["a"].ask = None
    m.kalshi.sides["b"].ask = None
    combo = best_tennis_match_combo(m)
    assert combo is None


def test_match_combo_no_edge_when_prices_agree():
    m = _matched_match(k_a_ask=0.52, k_b_ask=0.52, p_a_ask=0.52, p_b_ask=0.52)
    for c in check_matched_tennis_match(m):
        assert c["net_edge"] <= config.MIN_ARB_EDGE


def _matched_total(k_over=0.30, k_under=0.65, p_over=0.65, p_under=0.30):
    def nt(venue, over, under):
        return NormalizedTotal(venue=venue, sport="tennis", tour="atp", unit="games",
                               match_date=date(2026, 9, 14), player_a="a", player_b="b",
                               line=47.5, event_ref=venue,
                               sides={"over": _side(venue, "over", over),
                                     "under": _side(venue, "under", under)},
                               match_key="k", game_key="k")
    return MatchedTotal(tour="atp", unit="games", match_key="k", match_date=date(2026, 9, 14),
                        player_a="a", player_b="b", line=47.5,
                        kalshi=nt("kalshi", k_over, k_under),
                        polymarket=nt("polymarket_us", p_over, p_under), flags=[])


def test_total_combo_clears_edge():
    t = _matched_total()
    combo = best_tennis_total_combo(t)
    assert combo is not None and combo["net_edge"] > config.MIN_ARB_EDGE


def _matched_spread(k_cover=0.30, k_no_cover=0.65, p_cover=0.65, p_no_cover=0.30):
    def ns(venue, cover, no_cover):
        return NormalizedSpread(venue=venue, sport="tennis", tour="atp", unit="games",
                                match_date=date(2026, 9, 14), player_a="a", player_b="b",
                                player="a", line=4.5, event_ref=venue,
                                sides={"cover": _side(venue, "cover", cover),
                                      "no_cover": _side(venue, "no_cover", no_cover)},
                                match_key="k", game_key="k")
    return MatchedSpread(tour="atp", unit="games", match_key="k", match_date=date(2026, 9, 14),
                         player_a="a", player_b="b", player="a", line=4.5,
                         kalshi=ns("kalshi", k_cover, k_no_cover),
                         polymarket=ns("polymarket_us", p_cover, p_no_cover), flags=[])


def test_spread_combo_clears_edge():
    s = _matched_spread()
    combo = best_tennis_spread_combo(s)
    assert combo is not None and combo["net_edge"] > config.MIN_ARB_EDGE


def _matched_set_winner(k_a_ask=0.30, k_b_ask=0.65, p_a_ask=0.65, p_b_ask=0.30):
    def nsw(venue, a_ask, b_ask):
        return NormalizedSetWinner(venue=venue, sport="tennis", tour="atp", set_number=1,
                                   match_date=date(2026, 9, 14), player_a="a", player_b="b",
                                   event_ref=venue,
                                   sides={"a": _side(venue, "a", a_ask), "b": _side(venue, "b", b_ask)},
                                   match_key="k", game_key="k")
    return MatchedSetWinner(tour="atp", set_number=1, match_key="k", match_date=date(2026, 9, 14),
                            player_a="a", player_b="b",
                            kalshi=nsw("kalshi", k_a_ask, k_b_ask),
                            polymarket=nsw("polymarket_us", p_a_ask, p_b_ask), flags=[])


def test_set_winner_combo_clears_edge():
    sw = _matched_set_winner()
    combo = best_tennis_set_winner_combo(sw)
    assert combo is not None and combo["net_edge"] > config.MIN_ARB_EDGE
