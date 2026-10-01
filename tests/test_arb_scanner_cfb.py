"""
CFB arb math tests. Same shape as test_arb_scanner_mlb.py, but also pins
CFB's own (higher) Kalshi fee coefficient - the one number in this whole
family that's genuinely different from MLB, not just relabeled.
"""

from datetime import date

from bot import config
from bot.cfb_ingest import (GameSide, NormalizedGame, SpreadSide,
                            NormalizedSpread)
from bot.cfb_matcher import MatchedGame, MatchedSpread
from bot.arb_scanner import (compute_cfb_fees, best_cfb_combo,
                             check_matched_cfb_game, best_cfb_spread_combo,
                             check_matched_cfb_spread)


def test_cfb_fee_coefficient_is_double_mlbs():
    # Kalshi's fee_multiplier is 1 for CFB vs MLB's unique 0.5 - confirmed
    # live via /series/<ticker>. Pin the ratio so a future edit can't
    # silently drift this back toward MLB's number.
    assert config.KALSHI_CFB_FEE_COEF == config.KALSHI_FEE_BASE_RATE
    assert config.KALSHI_CFB_FEE_COEF == 2 * config.KALSHI_FEE_COEF
    assert config.POLYMARKET_CFB_FEE_COEF == config.POLYMARKET_FEE_COEF  # both 0.06


def test_compute_cfb_fees_higher_than_mlb_at_same_prices():
    from bot.arb_scanner import compute_mlb_fees
    cfb_fee = compute_cfb_fees(0.5, 0.5)
    mlb_fee = compute_mlb_fees(0.5, 0.5)
    assert cfb_fee > mlb_fee


def _game(venue, away_ask, home_ask):
    sides = {
        "purdue": GameSide("purdue", f"{venue}-pur", None, home_ask, "test"),
        "wake forest": GameSide("wake forest", f"{venue}-wake", None, away_ask, "test"),
    }
    return NormalizedGame(
        venue=venue, sport="cfb", game_date=date(2026, 9, 12),
        away="wake forest", home="purdue", event_ref=f"{venue}-g", sides=sides,
        match_key="cfbgame|2026-09-12|purdue-wake forest",
        game_key="cfb|2026-09-12|wake forest@purdue",
    )


def _matched_game(k_away, k_home, p_away, p_home):
    return MatchedGame(
        match_key="cfbgame|2026-09-12|purdue-wake forest",
        game_date=date(2026, 9, 12), away="wake forest", home="purdue",
        kalshi=_game("kalshi", k_away, k_home),
        polymarket=_game("polymarket_us", p_away, p_home), flags=[])


def test_cfb_single_direction_arb():
    opps = check_matched_cfb_game(_matched_game(k_away=0.42, k_home=0.55,
                                                p_away=0.55, p_home=0.42))
    assert len(opps) == 1
    assert opps[0]["net_edge"] > config.MIN_ARB_EDGE


def test_cfb_no_arb_when_prices_are_fair():
    assert check_matched_cfb_game(_matched_game(0.52, 0.52, 0.52, 0.52)) == []


def test_best_cfb_combo_none_without_any_live_ask():
    matched = _matched_game(None, None, None, None)
    assert best_cfb_combo(matched) is None


def _spread_side(venue, side, ask):
    return SpreadSide(side=side, ref=f"{venue}-{side}", bid=None, ask=ask,
                      price_source="test")


def _spread(venue, cover_ask, no_cover_ask):
    return NormalizedSpread(
        venue=venue, sport="cfb", game_date=date(2026, 9, 12),
        away="wake forest", home="purdue", team="purdue", line=7.5,
        event_ref=f"{venue}-s",
        sides={"cover": _spread_side(venue, "cover", cover_ask),
              "no_cover": _spread_side(venue, "no_cover", no_cover_ask)},
        match_key="cfbspread|2026-09-12|purdue|7.5",
        game_key="cfbspread|2026-09-12|wake forest@purdue|purdue+7.5",
    )


def _matched_spread(k_cover, k_no_cover, p_cover, p_no_cover):
    return MatchedSpread(
        match_key="cfbspread|2026-09-12|purdue|7.5",
        game_date=date(2026, 9, 12), away="wake forest", home="purdue",
        team="purdue", line=7.5,
        kalshi=_spread("kalshi", k_cover, k_no_cover),
        polymarket=_spread("polymarket_us", p_cover, p_no_cover), flags=[])


def test_cfb_spread_single_direction_arb():
    opps = check_matched_cfb_spread(
        _matched_spread(k_cover=0.40, k_no_cover=0.62,
                        p_cover=0.62, p_no_cover=0.40))
    assert len(opps) == 1
    assert opps[0]["team"] == "purdue"
    assert opps[0]["line"] == 7.5


def test_best_cfb_spread_combo_none_without_asks():
    matched = _matched_spread(None, None, None, None)
    assert best_cfb_spread_combo(matched) is None
