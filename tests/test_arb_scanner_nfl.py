"""
NFL arb math tests. Same shape as test_arb_scanner_cfb.py. Pins NFL's fee
coefficient (identical to CFB's, both fee_multiplier=1) and the overtime
combo shape's missing `line` key (NFL overtime has no line dimension).
"""

from datetime import date

from bot import config
from bot.nfl_ingest import (GameSide, NormalizedGame, SpreadSide, TotalSide,
                            NormalizedSpread, NormalizedOvertime,
                            NormalizedFirstHalfWinner, NormalizedFirstHalfSpread,
                            NormalizedFirstHalfTeamTotal, NormalizedFirstHalfTotal,
                            FIRST_HALF_TIE)
from bot.nfl_matcher import (MatchedGame, MatchedSpread, MatchedOvertime,
                             MatchedFirstHalfWinner, MatchedFirstHalfSpread,
                             MatchedFirstHalfTeamTotal, MatchedFirstHalfTotal)
from bot.arb_scanner import (compute_nfl_fees, best_nfl_combo,
                             check_matched_nfl_game, best_nfl_spread_combo,
                             check_matched_nfl_spread, best_nfl_overtime_combo,
                             check_matched_nfl_overtime,
                             best_nfl_first_half_winner_combo,
                             check_matched_nfl_first_half_winner,
                             best_nfl_first_half_spread_combo,
                             check_matched_nfl_first_half_spread,
                             best_nfl_first_half_team_total_combo,
                             check_matched_nfl_first_half_team_total,
                             best_nfl_first_half_total_combo,
                             check_matched_nfl_first_half_total)


def test_nfl_fee_coefficient_matches_cfbs():
    # Both CFB and NFL report Kalshi fee_multiplier 1 (confirmed live) -
    # double MLB's unique 0.5 discount.
    assert config.KALSHI_NFL_FEE_COEF == config.KALSHI_FEE_BASE_RATE
    assert config.KALSHI_NFL_FEE_COEF == config.KALSHI_CFB_FEE_COEF
    assert config.POLYMARKET_NFL_FEE_COEF == config.POLYMARKET_FEE_COEF  # both 0.06


def test_compute_nfl_fees_higher_than_mlb_at_same_prices():
    from bot.arb_scanner import compute_mlb_fees
    assert compute_nfl_fees(0.5, 0.5) > compute_mlb_fees(0.5, 0.5)


def _game(venue, away_ask, home_ask):
    sides = {
        "panthers": GameSide("panthers", f"{venue}-car", None, home_ask, "test"),
        "bears": GameSide("bears", f"{venue}-chi", None, away_ask, "test"),
    }
    return NormalizedGame(
        venue=venue, sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", event_ref=f"{venue}-g", sides=sides,
        match_key="nflgame|2026-09-13|bears-panthers",
        game_key="nfl|2026-09-13|bears@panthers",
    )


def _matched_game(k_away, k_home, p_away, p_home):
    return MatchedGame(
        match_key="nflgame|2026-09-13|bears-panthers",
        game_date=date(2026, 9, 13), away="bears", home="panthers",
        kalshi=_game("kalshi", k_away, k_home),
        polymarket=_game("polymarket_us", p_away, p_home), flags=[])


def test_nfl_single_direction_arb():
    opps = check_matched_nfl_game(_matched_game(k_away=0.42, k_home=0.55,
                                                p_away=0.55, p_home=0.42))
    assert len(opps) == 1
    assert opps[0]["net_edge"] > config.MIN_ARB_EDGE


def test_nfl_no_arb_when_prices_are_fair():
    assert check_matched_nfl_game(_matched_game(0.52, 0.52, 0.52, 0.52)) == []


def test_best_nfl_combo_none_without_any_live_ask():
    matched = _matched_game(None, None, None, None)
    assert best_nfl_combo(matched) is None


def _spread_side(venue, side, ask):
    return SpreadSide(side=side, ref=f"{venue}-{side}", bid=None, ask=ask,
                      price_source="test")


def _spread(venue, cover_ask, no_cover_ask):
    return NormalizedSpread(
        venue=venue, sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", team="panthers", line=16.5,
        event_ref=f"{venue}-s",
        sides={"cover": _spread_side(venue, "cover", cover_ask),
              "no_cover": _spread_side(venue, "no_cover", no_cover_ask)},
        match_key="nflspread|2026-09-13|panthers|16.5",
        game_key="nflspread|2026-09-13|bears@panthers|panthers|16.5",
    )


def _matched_spread(k_cover, k_no_cover, p_cover, p_no_cover):
    return MatchedSpread(
        match_key="nflspread|2026-09-13|panthers|16.5",
        game_date=date(2026, 9, 13), away="bears", home="panthers",
        team="panthers", line=16.5,
        kalshi=_spread("kalshi", k_cover, k_no_cover),
        polymarket=_spread("polymarket_us", p_cover, p_no_cover), flags=[])


def test_nfl_spread_single_direction_arb():
    opps = check_matched_nfl_spread(
        _matched_spread(k_cover=0.40, k_no_cover=0.62,
                        p_cover=0.62, p_no_cover=0.40))
    assert len(opps) == 1
    assert opps[0]["team"] == "panthers"
    assert opps[0]["line"] == 16.5


def test_best_nfl_spread_combo_none_without_asks():
    matched = _matched_spread(None, None, None, None)
    assert best_nfl_spread_combo(matched) is None


def _ot_side(venue, side, ask):
    return SpreadSide(side=side, ref=f"{venue}-{side}", bid=None, ask=ask,
                      price_source="test")


def _overtime(venue, yes_ask, no_ask):
    return NormalizedOvertime(
        venue=venue, sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", event_ref=f"{venue}-ot",
        sides={"yes": _ot_side(venue, "yes", yes_ask),
              "no": _ot_side(venue, "no", no_ask)},
        match_key="nflot|2026-09-13|bears-panthers",
        game_key="nflot|2026-09-13|bears@panthers",
    )


def _matched_overtime(k_yes, k_no, p_yes, p_no):
    return MatchedOvertime(
        match_key="nflot|2026-09-13|bears-panthers",
        game_date=date(2026, 9, 13), away="bears", home="panthers",
        kalshi=_overtime("kalshi", k_yes, k_no),
        polymarket=_overtime("polymarket_us", p_yes, p_no), flags=[])


def test_nfl_overtime_single_direction_arb_has_no_line_key():
    opps = check_matched_nfl_overtime(
        _matched_overtime(k_yes=0.10, k_no=0.85, p_yes=0.85, p_no=0.10))
    assert len(opps) == 1
    assert "line" not in opps[0]  # unlike CFB's overtime, no line dimension


def test_best_nfl_overtime_combo_none_without_asks():
    matched = _matched_overtime(None, None, None, None)
    assert best_nfl_overtime_combo(matched) is None


# --------------------------------------------------------------------------
# 1st Half — a fourth NFL market WINDOW (the NFL analogue of MLB's F5).
# Same compute_nfl_fees()/coefficients as every other NFL family -
# confirmed live (see bot/arb_scanner.py's module note).
# --------------------------------------------------------------------------

def _1h_winner_side(venue, side, ask):
    return SpreadSide(side=side, ref=f"{venue}-{side}", bid=None, ask=ask,
                      price_source="test")


def _1h_winner(venue, yes_ask, no_ask, outcome="panthers"):
    return NormalizedFirstHalfWinner(
        venue=venue, sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", outcome=outcome, event_ref=f"{venue}-1hw",
        sides={"yes": _1h_winner_side(venue, "yes", yes_ask),
              "no": _1h_winner_side(venue, "no", no_ask)},
        match_key=f"nfl1hwin|2026-09-13|bears-panthers|{outcome}",
        game_key=f"nfl1hwin|2026-09-13|bears@panthers|{outcome}",
    )


def _matched_1h_winner(k_yes, k_no, p_yes, p_no, outcome="panthers"):
    return MatchedFirstHalfWinner(
        match_key=f"nfl1hwin|2026-09-13|bears-panthers|{outcome}",
        game_date=date(2026, 9, 13), away="bears", home="panthers",
        outcome=outcome,
        kalshi=_1h_winner("kalshi", k_yes, k_no, outcome),
        polymarket=_1h_winner("polymarket_us", p_yes, p_no, outcome), flags=[])


def test_nfl_first_half_winner_single_direction_arb():
    opps = check_matched_nfl_first_half_winner(
        _matched_1h_winner(k_yes=0.40, k_no=0.55, p_yes=0.55, p_no=0.40))
    assert len(opps) == 1
    assert opps[0]["outcome"] == "panthers"


def test_nfl_first_half_winner_tie_outcome_arb():
    opps = check_matched_nfl_first_half_winner(
        _matched_1h_winner(k_yes=0.05, k_no=0.90, p_yes=0.90, p_no=0.05,
                           outcome=FIRST_HALF_TIE))
    assert len(opps) == 1
    assert opps[0]["outcome"] == FIRST_HALF_TIE


def test_best_nfl_first_half_winner_combo_none_without_asks():
    matched = _matched_1h_winner(None, None, None, None)
    assert best_nfl_first_half_winner_combo(matched) is None


def _1h_spread_side(venue, side, ask):
    return SpreadSide(side=side, ref=f"{venue}-{side}", bid=None, ask=ask,
                      price_source="test")


def _1h_spread(venue, cover_ask, no_cover_ask):
    return NormalizedFirstHalfSpread(
        venue=venue, sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", team="panthers", line=6.5,
        event_ref=f"{venue}-1hs",
        sides={"cover": _1h_spread_side(venue, "cover", cover_ask),
              "no_cover": _1h_spread_side(venue, "no_cover", no_cover_ask)},
        match_key="nfl1hspread|2026-09-13|panthers|6.5",
        game_key="nfl1hspread|2026-09-13|bears@panthers|panthers|6.5",
    )


def _matched_1h_spread(k_cover, k_no_cover, p_cover, p_no_cover):
    return MatchedFirstHalfSpread(
        match_key="nfl1hspread|2026-09-13|panthers|6.5",
        game_date=date(2026, 9, 13), away="bears", home="panthers",
        team="panthers", line=6.5,
        kalshi=_1h_spread("kalshi", k_cover, k_no_cover),
        polymarket=_1h_spread("polymarket_us", p_cover, p_no_cover), flags=[])


def test_nfl_first_half_spread_single_direction_arb():
    opps = check_matched_nfl_first_half_spread(
        _matched_1h_spread(k_cover=0.40, k_no_cover=0.62,
                           p_cover=0.62, p_no_cover=0.40))
    assert len(opps) == 1
    assert opps[0]["team"] == "panthers"
    assert opps[0]["line"] == 6.5


def test_best_nfl_first_half_spread_combo_none_without_asks():
    matched = _matched_1h_spread(None, None, None, None)
    assert best_nfl_first_half_spread_combo(matched) is None


def _1h_team_total_side(venue, side, ask):
    return SpreadSide(side=side, ref=f"{venue}-{side}", bid=None, ask=ask,
                      price_source="test")


def _1h_team_total(venue, yes_ask, no_ask):
    return NormalizedFirstHalfTeamTotal(
        venue=venue, sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", team="panthers", line=10.5,
        event_ref=f"{venue}-1htt",
        sides={"yes": _1h_team_total_side(venue, "yes", yes_ask),
              "no": _1h_team_total_side(venue, "no", no_ask)},
        match_key="nfl1hteamtotal|2026-09-13|panthers|10.5",
        game_key="nfl1hteamtotal|2026-09-13|bears@panthers|panthers|10.5",
    )


def _matched_1h_team_total(k_yes, k_no, p_yes, p_no):
    return MatchedFirstHalfTeamTotal(
        match_key="nfl1hteamtotal|2026-09-13|panthers|10.5",
        game_date=date(2026, 9, 13), away="bears", home="panthers",
        team="panthers", line=10.5,
        kalshi=_1h_team_total("kalshi", k_yes, k_no),
        polymarket=_1h_team_total("polymarket_us", p_yes, p_no), flags=[])


def test_nfl_first_half_team_total_single_direction_arb():
    opps = check_matched_nfl_first_half_team_total(
        _matched_1h_team_total(k_yes=0.42, k_no=0.60, p_yes=0.60, p_no=0.42))
    assert len(opps) == 1
    assert opps[0]["team"] == "panthers"
    assert opps[0]["line"] == 10.5


def test_best_nfl_first_half_team_total_combo_none_without_asks():
    matched = _matched_1h_team_total(None, None, None, None)
    assert best_nfl_first_half_team_total_combo(matched) is None


def _1h_total_side(venue, side, ask):
    return TotalSide(side=side, ref=f"{venue}-{side}", bid=None, ask=ask,
                     price_source="test")


def _1h_total(venue, over_ask, under_ask):
    return NormalizedFirstHalfTotal(
        venue=venue, sport="nfl", game_date=date(2026, 9, 13),
        away="bears", home="panthers", line=16.5, event_ref=f"{venue}-1ht",
        sides={"over": _1h_total_side(venue, "over", over_ask),
              "under": _1h_total_side(venue, "under", under_ask)},
        match_key="nfl1htotal|2026-09-13|bears-panthers|16.5",
        game_key="nfl1htotal|2026-09-13|bears@panthers|16.5",
    )


def _matched_1h_total(k_over, k_under, p_over, p_under):
    return MatchedFirstHalfTotal(
        match_key="nfl1htotal|2026-09-13|bears-panthers|16.5",
        game_date=date(2026, 9, 13), away="bears", home="panthers",
        line=16.5,
        kalshi=_1h_total("kalshi", k_over, k_under),
        polymarket=_1h_total("polymarket_us", p_over, p_under), flags=[])


def test_nfl_first_half_total_single_direction_arb():
    opps = check_matched_nfl_first_half_total(
        _matched_1h_total(k_over=0.42, k_under=0.60, p_over=0.60, p_under=0.42))
    assert len(opps) == 1
    assert opps[0]["line"] == 16.5


def test_best_nfl_first_half_total_combo_none_without_asks():
    matched = _matched_1h_total(None, None, None, None)
    assert best_nfl_first_half_total_combo(matched) is None
