"""
check_matched_game() math. It looks only at prices — flag handling is the
caller's job — so these build MatchedGame directly.
"""

from datetime import date

from bot import config
from bot.mlb_ingest import GameSide, NormalizedGame
from bot.mlb_matcher import MatchedGame
from bot.arb_scanner import best_combo, check_matched_game


def _game(venue, away_ask, home_ask, away_size=None):
    sides = {
        "SD": GameSide("SD", f"{venue}-SD", None, away_ask, "test",
                       ask_size=away_size),
        "SF": GameSide("SF", f"{venue}-SF", None, home_ask, "test"),
    }
    return NormalizedGame(
        venue=venue, sport="mlb", game_date=date(2026, 9, 11),
        away="SD", home="SF", event_ref=f"{venue}-SDSF", sides=sides,
        match_key="mlb|2026-09-11|SD-SF", game_key="mlb|2026-09-11|SD@SF",
    )


def _matched(k_away, k_home, p_away, p_home):
    return MatchedGame(
        match_key="mlb|2026-09-11|SD-SF", game_date=date(2026, 9, 11),
        away="SD", home="SF",
        kalshi=_game("kalshi", k_away, k_home),
        polymarket=_game("polymarket_us", p_away, p_home),
        flags=[],
    )


def test_single_direction_arb():
    # cheap to buy SD on Kalshi and SF on Polymarket
    opps = check_matched_game(_matched(k_away=0.44, k_home=0.60,
                                       p_away=0.60, p_home=0.45))
    assert len(opps) == 1
    opp = opps[0]
    assert opp["leg_1"] == "kalshi:SD"
    assert opp["leg_2"] == "polymarket_us:SF"
    assert opp["leg_1_ref"] == "kalshi-SD"
    assert opp["leg_2_ref"] == "polymarket_us-SF"
    assert opp["combined_cost"] == 0.89
    assert opp["net_edge"] > config.MIN_ARB_EDGE


def test_both_directions_arb():
    opps = check_matched_game(_matched(0.44, 0.44, 0.44, 0.44))
    assert len(opps) == 2
    assert {o["leg_1"] for o in opps} == {"kalshi:SD", "kalshi:SF"}


def test_no_arb_when_prices_are_fair():
    assert check_matched_game(_matched(0.52, 0.52, 0.52, 0.52)) == []


def test_side_with_no_ask_is_skipped():
    # Kalshi SD has no ask -> the (SD on Kalshi, SF on Poly) combo can't form
    opps = check_matched_game(_matched(k_away=None, k_home=0.44,
                                       p_away=0.44, p_home=0.44))
    assert len(opps) == 1
    assert opps[0]["leg_1"] == "kalshi:SF"


def test_best_combo_reports_the_better_direction_even_when_negative():
    m = _matched(k_away=0.55, k_home=0.55, p_away=0.55, p_home=0.50)
    combo = best_combo(m)
    # buy SF on Kalshi (0.55) + SD on Poly (0.55) = 1.10  -> edge very negative
    # buy SD on Kalshi (0.55) + SF on Poly (0.50) = 1.05  -> the better one
    assert combo["direction"] == "kalshi:SD+pmus:SF"
    assert combo["net_edge"] < 0
    assert combo["combined_cost"] == 1.05


def test_best_combo_carries_kalshi_size_and_is_none_without_asks():
    m = _matched(k_away=0.44, k_home=0.60, p_away=0.60, p_home=0.45)
    m.kalshi.sides["SD"].ask_size = 250.0
    assert best_combo(m)["kalshi_ask_size"] == 250.0

    dead = _matched(k_away=None, k_home=None, p_away=0.5, p_home=0.5)
    assert best_combo(dead) is None


# ==========================================================================
# totals (over/under) — same math, Over/Under legs instead of team legs
# ==========================================================================

from bot.mlb_ingest import TotalSide, NormalizedTotal  # noqa: E402
from bot.mlb_matcher import MatchedTotal  # noqa: E402
from bot.arb_scanner import best_total_combo, check_matched_total  # noqa: E402


def _total_side(venue, over_ask, under_ask, over_size=None):
    sides = {
        "over": TotalSide("over", f"{venue}-over", None, over_ask, "test",
                          ask_size=over_size),
        "under": TotalSide("under", f"{venue}-under", None, under_ask, "test"),
    }
    return NormalizedTotal(
        venue=venue, sport="mlb", game_date=date(2026, 9, 11),
        away="SD", home="SF", line=8.5, event_ref=f"{venue}-ref", sides=sides,
        match_key="mlbtotal|2026-09-11|SD-SF|8.5",
        game_key="mlbtotal|2026-09-11|SD@SF|8.5",
    )


def _matched_total(k_over, k_under, p_over, p_under):
    return MatchedTotal(
        match_key="mlbtotal|2026-09-11|SD-SF|8.5", game_date=date(2026, 9, 11),
        away="SD", home="SF", line=8.5,
        kalshi=_total_side("kalshi", k_over, k_under),
        polymarket=_total_side("polymarket_us", p_over, p_under),
        flags=[],
    )


def test_total_single_direction_arb():
    # cheap to buy Over on Kalshi and Under on Polymarket
    opps = check_matched_total(_matched_total(k_over=0.40, k_under=0.62,
                                              p_over=0.60, p_under=0.42))
    assert len(opps) == 1
    opp = opps[0]
    assert opp["leg_1"] == "kalshi:over"
    assert opp["leg_2"] == "polymarket_us:under"
    assert opp["combined_cost"] == 0.82
    assert opp["line"] == 8.5
    assert opp["net_edge"] > config.MIN_ARB_EDGE


def test_total_both_directions_arb():
    opps = check_matched_total(_matched_total(0.40, 0.40, 0.40, 0.40))
    assert len(opps) == 2
    assert {o["leg_1"] for o in opps} == {"kalshi:over", "kalshi:under"}


def test_total_no_arb_when_prices_are_fair():
    assert check_matched_total(_matched_total(0.52, 0.52, 0.52, 0.52)) == []


def test_total_side_with_no_ask_is_skipped():
    opps = check_matched_total(_matched_total(k_over=None, k_under=0.40,
                                              p_over=0.40, p_under=0.40))
    assert len(opps) == 1
    assert opps[0]["leg_1"] == "kalshi:under"


def test_best_total_combo_carries_kalshi_size_and_is_none_without_asks():
    m = _matched_total(k_over=0.40, k_under=0.62, p_over=0.60, p_under=0.42)
    m.kalshi.sides["over"].ask_size = 300.0
    assert best_total_combo(m)["kalshi_ask_size"] == 300.0

    dead = _matched_total(k_over=None, k_under=None, p_over=0.5, p_under=0.5)
    assert best_total_combo(dead) is None


# ==========================================================================
# spread (run line) — same math, cover/no_cover legs for ONE (team, line)
# ==========================================================================

from bot.mlb_ingest import SpreadSide, NormalizedSpread  # noqa: E402
from bot.mlb_matcher import MatchedSpread  # noqa: E402
from bot.arb_scanner import best_spread_combo, check_matched_spread  # noqa: E402


def _spread_side(venue, cover_ask, no_cover_ask, cover_size=None):
    sides = {
        "cover": SpreadSide("cover", f"{venue}-cover", None, cover_ask, "test",
                            ask_size=cover_size),
        "no_cover": SpreadSide("no_cover", f"{venue}-no_cover", None,
                               no_cover_ask, "test"),
    }
    return NormalizedSpread(
        venue=venue, sport="mlb", game_date=date(2026, 9, 11),
        away="SD", home="SF", team="SD", line=1.5, event_ref=f"{venue}-ref",
        sides=sides, match_key="mlbspread|2026-09-11|SD|1.5",
        game_key="mlbspread|2026-09-11|SD@SF|SD+1.5",
    )


def _matched_spread(k_cover, k_no_cover, p_cover, p_no_cover):
    return MatchedSpread(
        match_key="mlbspread|2026-09-11|SD|1.5", game_date=date(2026, 9, 11),
        away="SD", home="SF", team="SD", line=1.5,
        kalshi=_spread_side("kalshi", k_cover, k_no_cover),
        polymarket=_spread_side("polymarket_us", p_cover, p_no_cover),
        flags=[],
    )


def test_spread_single_direction_arb():
    # cheap to buy cover on Kalshi and no_cover on Polymarket
    opps = check_matched_spread(_matched_spread(k_cover=0.20, k_no_cover=0.82,
                                                p_cover=0.30, p_no_cover=0.62))
    assert len(opps) == 1
    opp = opps[0]
    assert opp["leg_1"] == "kalshi:cover"
    assert opp["leg_2"] == "polymarket_us:no_cover"
    assert opp["combined_cost"] == 0.82
    assert opp["team"] == "SD"
    assert opp["line"] == 1.5
    assert opp["net_edge"] > config.MIN_ARB_EDGE


def test_spread_both_directions_arb():
    opps = check_matched_spread(_matched_spread(0.30, 0.30, 0.30, 0.30))
    assert len(opps) == 2
    assert {o["leg_1"] for o in opps} == {"kalshi:cover", "kalshi:no_cover"}


def test_spread_no_arb_when_prices_are_fair():
    assert check_matched_spread(_matched_spread(0.52, 0.52, 0.52, 0.52)) == []


def test_spread_side_with_no_ask_is_skipped():
    opps = check_matched_spread(_matched_spread(k_cover=None, k_no_cover=0.40,
                                                p_cover=0.40, p_no_cover=0.40))
    assert len(opps) == 1
    assert opps[0]["leg_1"] == "kalshi:no_cover"


def test_best_spread_combo_carries_kalshi_size_and_is_none_without_asks():
    m = _matched_spread(k_cover=0.20, k_no_cover=0.82, p_cover=0.30, p_no_cover=0.62)
    m.kalshi.sides["cover"].ask_size = 220.0
    assert best_spread_combo(m)["kalshi_ask_size"] == 220.0

    dead = _matched_spread(k_cover=None, k_no_cover=None, p_cover=0.5, p_no_cover=0.5)
    assert best_spread_combo(dead) is None


# ==========================================================================
# first 5 innings (F5) — same math a third time, on the F5 window
# ==========================================================================

from bot.mlb_ingest import (  # noqa: E402
    TIE, NormalizedF5Spread, NormalizedF5Total, NormalizedF5Winner,
)
from bot.mlb_matcher import MatchedF5Spread, MatchedF5Total, MatchedF5Winner  # noqa: E402
from bot.arb_scanner import (  # noqa: E402
    best_f5_spread_combo, best_f5_total_combo, best_f5_winner_combo,
    check_matched_f5_spread, check_matched_f5_total, check_matched_f5_winner,
)


def _f5win_side(venue, yes_ask, no_ask):
    sides = {
        "yes": SpreadSide("yes", f"{venue}-yes", None, yes_ask, "test"),
        "no": SpreadSide("no", f"{venue}-no", None, no_ask, "test"),
    }
    return NormalizedF5Winner(
        venue=venue, sport="mlb", game_date=date(2026, 9, 11),
        away="SD", home="SF", outcome=TIE, event_ref=f"{venue}-ref",
        sides=sides, match_key="mlbf5win|2026-09-11|SD-SF|TIE",
        game_key="mlbf5win|2026-09-11|SD@SF|TIE",
    )


def _matched_f5_winner(k_yes, k_no, p_yes, p_no):
    return MatchedF5Winner(
        match_key="mlbf5win|2026-09-11|SD-SF|TIE", game_date=date(2026, 9, 11),
        away="SD", home="SF", outcome=TIE,
        kalshi=_f5win_side("kalshi", k_yes, k_no),
        polymarket=_f5win_side("polymarket_us", p_yes, p_no),
        flags=[],
    )


def test_f5_winner_single_direction_arb():
    opps = check_matched_f5_winner(_matched_f5_winner(k_yes=0.10, k_no=0.94,
                                                       p_yes=0.20, p_no=0.85))
    assert len(opps) == 1
    assert opps[0]["leg_1"] == "kalshi:yes"
    assert opps[0]["leg_2"] == "polymarket_us:no"
    assert opps[0]["outcome"] == TIE
    assert opps[0]["net_edge"] > config.MIN_ARB_EDGE


def test_f5_winner_no_arb_when_prices_are_fair():
    assert check_matched_f5_winner(_matched_f5_winner(0.52, 0.52, 0.52, 0.52)) == []


def test_best_f5_winner_combo_is_none_without_asks():
    dead = _matched_f5_winner(None, None, 0.5, 0.5)
    assert best_f5_winner_combo(dead) is None


def _f5total_side(venue, over_ask, under_ask):
    sides = {
        "over": TotalSide("over", f"{venue}-over", None, over_ask, "test"),
        "under": TotalSide("under", f"{venue}-under", None, under_ask, "test"),
    }
    return NormalizedF5Total(
        venue=venue, sport="mlb", game_date=date(2026, 9, 11),
        away="SD", home="SF", line=2.5, event_ref=f"{venue}-ref", sides=sides,
        match_key="mlbf5total|2026-09-11|SD-SF|2.5",
        game_key="mlbf5total|2026-09-11|SD@SF|2.5",
    )


def _matched_f5_total(k_over, k_under, p_over, p_under):
    return MatchedF5Total(
        match_key="mlbf5total|2026-09-11|SD-SF|2.5", game_date=date(2026, 9, 11),
        away="SD", home="SF", line=2.5,
        kalshi=_f5total_side("kalshi", k_over, k_under),
        polymarket=_f5total_side("polymarket_us", p_over, p_under),
        flags=[],
    )


def test_f5_total_single_direction_arb():
    opps = check_matched_f5_total(_matched_f5_total(k_over=0.40, k_under=0.62,
                                                     p_over=0.60, p_under=0.42))
    assert len(opps) == 1
    assert opps[0]["line"] == 2.5
    assert opps[0]["net_edge"] > config.MIN_ARB_EDGE


def test_f5_total_no_arb_when_prices_are_fair():
    assert check_matched_f5_total(_matched_f5_total(0.52, 0.52, 0.52, 0.52)) == []


def _f5spread_side(venue, cover_ask, no_cover_ask):
    sides = {
        "cover": SpreadSide("cover", f"{venue}-cover", None, cover_ask, "test"),
        "no_cover": SpreadSide("no_cover", f"{venue}-no_cover", None,
                               no_cover_ask, "test"),
    }
    return NormalizedF5Spread(
        venue=venue, sport="mlb", game_date=date(2026, 9, 11),
        away="SD", home="SF", team="SD", line=1.5, event_ref=f"{venue}-ref",
        sides=sides, match_key="mlbf5spread|2026-09-11|SD|1.5",
        game_key="mlbf5spread|2026-09-11|SD@SF|SD+1.5",
    )


def _matched_f5_spread(k_cover, k_no_cover, p_cover, p_no_cover):
    return MatchedF5Spread(
        match_key="mlbf5spread|2026-09-11|SD|1.5", game_date=date(2026, 9, 11),
        away="SD", home="SF", team="SD", line=1.5,
        kalshi=_f5spread_side("kalshi", k_cover, k_no_cover),
        polymarket=_f5spread_side("polymarket_us", p_cover, p_no_cover),
        flags=[],
    )


def test_f5_spread_single_direction_arb():
    opps = check_matched_f5_spread(_matched_f5_spread(k_cover=0.20, k_no_cover=0.82,
                                                       p_cover=0.30, p_no_cover=0.62))
    assert len(opps) == 1
    assert opps[0]["team"] == "SD" and opps[0]["line"] == 1.5
    assert opps[0]["net_edge"] > config.MIN_ARB_EDGE


def test_f5_spread_no_arb_when_prices_are_fair():
    assert check_matched_f5_spread(_matched_f5_spread(0.52, 0.52, 0.52, 0.52)) == []


def test_best_f5_spread_combo_carries_kalshi_size():
    m = _matched_f5_spread(k_cover=0.20, k_no_cover=0.82, p_cover=0.30, p_no_cover=0.62)
    m.kalshi.sides["cover"].ask_size = 150.0
    assert best_f5_spread_combo(m)["kalshi_ask_size"] == 150.0


# ==========================================================================
# team total (one team's own runs) and extra innings — added 2026-09-12
# ==========================================================================

from bot.mlb_ingest import NormalizedExtras, NormalizedTeamTotal  # noqa: E402
from bot.mlb_matcher import MatchedExtras, MatchedTeamTotal  # noqa: E402
from bot.arb_scanner import (  # noqa: E402
    best_extras_combo, best_team_total_combo, check_matched_extras,
    check_matched_team_total,
)


def _team_total_side(venue, yes_ask, no_ask):
    sides = {
        "yes": SpreadSide("yes", f"{venue}-yes", None, yes_ask, "test"),
        "no": SpreadSide("no", f"{venue}-no", None, no_ask, "test"),
    }
    return NormalizedTeamTotal(
        venue=venue, sport="mlb", game_date=date(2026, 9, 11),
        away="SD", home="SF", team="SD", line=7.5, event_ref=f"{venue}-ref",
        sides=sides, match_key="mlbteamtotal|2026-09-11|SD|7.5",
        game_key="mlbteamtotal|2026-09-11|SD@SF|SD+7.5",
    )


def _matched_team_total(k_yes, k_no, p_yes, p_no):
    return MatchedTeamTotal(
        match_key="mlbteamtotal|2026-09-11|SD|7.5", game_date=date(2026, 9, 11),
        away="SD", home="SF", team="SD", line=7.5,
        kalshi=_team_total_side("kalshi", k_yes, k_no),
        polymarket=_team_total_side("polymarket_us", p_yes, p_no),
        flags=[],
    )


def test_team_total_single_direction_arb():
    opps = check_matched_team_total(_matched_team_total(k_yes=0.20, k_no=0.82,
                                                        p_yes=0.30, p_no=0.62))
    assert len(opps) == 1
    assert opps[0]["team"] == "SD" and opps[0]["line"] == 7.5
    assert opps[0]["net_edge"] > config.MIN_ARB_EDGE


def test_team_total_no_arb_when_prices_are_fair():
    assert check_matched_team_total(_matched_team_total(0.52, 0.52, 0.52, 0.52)) == []


def test_best_team_total_combo_is_none_without_asks():
    dead = _matched_team_total(None, None, 0.5, 0.5)
    assert best_team_total_combo(dead) is None


def _extras_side(venue, yes_ask, no_ask):
    sides = {
        "yes": SpreadSide("yes", f"{venue}-yes", None, yes_ask, "test"),
        "no": SpreadSide("no", f"{venue}-no", None, no_ask, "test"),
    }
    return NormalizedExtras(
        venue=venue, sport="mlb", game_date=date(2026, 9, 11),
        away="SD", home="SF", event_ref=f"{venue}-ref", sides=sides,
        match_key="mlbextras|2026-09-11|SD-SF",
        game_key="mlbextras|2026-09-11|SD@SF",
    )


def _matched_extras(k_yes, k_no, p_yes, p_no):
    return MatchedExtras(
        match_key="mlbextras|2026-09-11|SD-SF", game_date=date(2026, 9, 11),
        away="SD", home="SF",
        kalshi=_extras_side("kalshi", k_yes, k_no),
        polymarket=_extras_side("polymarket_us", p_yes, p_no),
        flags=[],
    )


def test_extras_single_direction_arb():
    opps = check_matched_extras(_matched_extras(k_yes=0.10, k_no=0.94,
                                                p_yes=0.20, p_no=0.85))
    assert len(opps) == 1
    assert opps[0]["net_edge"] > config.MIN_ARB_EDGE


def test_extras_no_arb_when_prices_are_fair():
    assert check_matched_extras(_matched_extras(0.52, 0.52, 0.52, 0.52)) == []


def test_best_extras_combo_carries_kalshi_size():
    m = _matched_extras(k_yes=0.10, k_no=0.94, p_yes=0.20, p_no=0.85)
    m.kalshi.sides["yes"].ask_size = 80.0
    assert best_extras_combo(m)["kalshi_ask_size"] == 80.0
