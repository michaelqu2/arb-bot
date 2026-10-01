"""
Matcher tests. The job of match_games() is to hand downstream code only
pairs it can trust, so the important cases are the ones that must be
rejected (doubleheaders) or flagged (venues disagreeing, missing prices).
"""

from datetime import date

from bot.mlb_ingest import GameSide, NormalizedGame
from bot.mlb_matcher import match_games

# rules text that matches the reviewed template in bot/mlb_resolution.py,
# so a plain make_game() produces a match with no resolution flag
_KALSHI_RULES_SECONDARY = (
    "The following market refers to the A vs B game. If this game is "
    "postponed or delayed, the market will remain open and close after the "
    "rescheduled game has finished (within two days). If the game is "
    "cancelled or rescheduled to over two days away, the market will "
    "resolve to a fair price."
)
_POLY_DESCRIPTION = (
    "This market will settle to the winner of the A vs B MLB game. Extra "
    "innings are included. If the game is delayed, postponed, or suspended "
    "and not rescheduled to a date within two weeks of the originally "
    "scheduled date, the market will settle to the last fair market price. "
    "Outcome sourced from MLB."
)


def make_game(venue, away, home, *, d=date(2026, 9, 11),
              away_ask=0.50, home_ask=0.50, away_bid=None, home_bid=None,
              flags=None, rules_ok=True):
    lo, hi = sorted([away, home])
    sides = {
        away: GameSide(away, f"{venue}-{away}-ref", away_bid, away_ask, "test"),
        home: GameSide(home, f"{venue}-{home}-ref", home_bid, home_ask, "test"),
    }
    if not rules_ok:
        raw = {}
    elif venue == "kalshi":
        raw = {"markets": [{"rules_primary": "If X wins ...",
                            "rules_secondary": _KALSHI_RULES_SECONDARY}]}
    else:
        raw = {"moneyline": {"description": _POLY_DESCRIPTION}}
    return NormalizedGame(
        venue=venue, sport="mlb", game_date=d, away=away, home=home,
        event_ref=f"{venue}-{away}{home}", sides=sides,
        match_key=f"mlb|{d.isoformat()}|{lo}-{hi}",
        game_key=f"mlb|{d.isoformat()}|{away}@{home}",
        flags=list(flags or []), raw=raw,
    )


def test_clean_match_has_no_flags_and_is_tradeable():
    k = make_game("kalshi", "SD", "SF", away_ask=0.48, home_ask=0.55)
    p = make_game("polymarket_us", "SD", "SF", away_ask=0.49, home_ask=0.54)
    matched, rejects = match_games([k], [p])
    assert rejects == []
    assert len(matched) == 1
    m = matched[0]
    assert (m.away, m.home) == ("SD", "SF")
    assert m.flags == []
    assert m.tradeable()


def test_game_on_only_one_venue_is_ignored_not_rejected():
    k = make_game("kalshi", "SD", "SF")
    matched, rejects = match_games([k], [])
    assert matched == []
    assert rejects == []


def test_doubleheader_is_rejected():
    k1 = make_game("kalshi", "SD", "SF")
    k2 = make_game("kalshi", "SD", "SF")  # same teams, same date
    p = make_game("polymarket_us", "SD", "SF")
    matched, rejects = match_games([k1, k2], [p])
    assert matched == []
    assert len(rejects) == 1
    assert "doubleheader" in rejects[0].reason.lower()


def test_odds_disagreement_is_flagged_and_blocks_trading():
    # Kalshi thinks home ~80%, Polymarket thinks home ~35%
    k = make_game("kalshi", "SD", "SF", away_ask=0.20, home_ask=0.80)
    p = make_game("polymarket_us", "SD", "SF", away_ask=0.65, home_ask=0.35)
    matched, _ = match_games([k], [p])
    m = matched[0]
    assert any("DISAGREEMENT" in f for f in m.flags)
    assert not m.tradeable()   # flagged, but the flag is "verify", not "discard"


def test_small_odds_difference_is_not_flagged():
    k = make_game("kalshi", "SD", "SF", away_ask=0.47, home_ask=0.55)
    p = make_game("polymarket_us", "SD", "SF", away_ask=0.50, home_ask=0.52)
    matched, _ = match_games([k], [p])
    assert matched[0].flags == []


def test_underdog_price_disagreement_is_flagged():
    # Kalshi says the away team is a 4c dog, Polymarket US says ~10c — the
    # home-prob gap barely moves, but the per-team ask gap catches it.
    k = make_game("kalshi", "SD", "SF", away_ask=0.04, home_ask=0.97)
    p = make_game("polymarket_us", "SD", "SF", away_ask=0.10, home_ask=0.91)
    matched, _ = match_games([k], [p])
    m = matched[0]
    assert not any("on the odds" in f for f in m.flags)        # prob gap missed it
    assert any("SD ask" in f and "apart" in f for f in m.flags)  # per-team gap caught it
    assert not m.tradeable()


def test_missing_ask_is_flagged():
    k = make_game("kalshi", "SD", "SF")
    p = make_game("polymarket_us", "SD", "SF", home_ask=None)
    matched, _ = match_games([k], [p])
    m = matched[0]
    assert any("missing a live ask" in f for f in m.flags)
    assert not m.tradeable()


def test_home_away_orientation_mismatch_is_flagged():
    k = make_game("kalshi", "SD", "SF")       # SD away, SF home
    p = make_game("polymarket_us", "SF", "SD")   # flipped, same match_key
    matched, rejects = match_games([k], [p])
    assert rejects == []
    m = matched[0]
    assert (m.away, m.home) == ("SD", "SF")   # Kalshi's orientation wins
    assert any("orientation" in f for f in m.flags)


def test_per_venue_ingest_flags_are_carried_through():
    k = make_game("kalshi", "SD", "SF")
    p = make_game("polymarket_us", "SD", "SF",
                  flags=["SD: no live book, using last-trade price"])
    matched, _ = match_games([k], [p])
    assert any(f == "polymarket_us: SD: no live book, using last-trade price"
               for f in matched[0].flags)


def test_resolution_rule_drift_is_flagged():
    # Kalshi rules text missing -> the reviewed equivalence can't be confirmed
    k = make_game("kalshi", "SD", "SF", rules_ok=False)
    p = make_game("polymarket_us", "SD", "SF")
    matched, rejects = match_games([k], [p])
    assert rejects == []
    assert any("rules text is missing" in f.lower()
               or "resolution terms" in f.lower()
               for f in matched[0].flags)
    assert not matched[0].tradeable()


# ==========================================================================
# totals (over/under combined runs) — added 2026-09-11
#
# The one case that matters most here, beyond everything match_games
# already covers: a Kalshi total and a Polymarket total on the SAME game
# but a DIFFERENT line must never be treated as the same bet, even though
# they share a team pair and date.
# ==========================================================================

from bot.mlb_ingest import TotalSide, NormalizedTotal  # noqa: E402
from bot.mlb_matcher import MatchedTotal, match_totals  # noqa: E402

_KALSHI_TOTAL_RULES_TEXT = (
    "If A and B collectively score more 8.5 runs in the A vs B "
    "professional baseball game originally scheduled for Sep 11, 2026."
)
_POLY_TOTAL_DESCRIPTION = (
    "This market will settle to Yes if the A and B combine for over 8.5 "
    "runs in the A vs B MLB game. Extra innings included. If the game is "
    "delayed, postponed, or suspended and not rescheduled to a date within "
    "two weeks of the originally scheduled date, the market will settle to "
    "the last fair market price. Outcome sourced from MLB."
)


def make_total(venue, away, home, line, *, d=date(2026, 9, 11),
              over_ask=0.50, under_ask=0.50, over_bid=None, under_bid=None,
              flags=None, rules_ok=True, match_key=None):
    sides = {
        "over": TotalSide("over", f"{venue}-over-ref", over_bid, over_ask, "test"),
        "under": TotalSide("under", f"{venue}-under-ref", under_bid, under_ask, "test"),
    }
    if not rules_ok:
        raw = {}
    elif venue == "kalshi":
        raw = {"market": {"rules_primary": _KALSHI_TOTAL_RULES_TEXT,
                          "rules_secondary": ""}}
    else:
        raw = {"market": {"description": _POLY_TOTAL_DESCRIPTION}}
    lo, hi = sorted([away, home])
    return NormalizedTotal(
        venue=venue, sport="mlb", game_date=d, away=away, home=home, line=line,
        event_ref=f"{venue}-ref", sides=sides,
        match_key=match_key or f"mlbtotal|{d.isoformat()}|{lo}-{hi}|{line}",
        game_key=f"mlbtotal|{d.isoformat()}|{away}@{home}|{line}",
        flags=flags or [], raw=raw,
    )


def test_total_happy_path_matches_and_is_tradeable():
    k = make_total("kalshi", "SD", "SF", 8.5)
    p = make_total("polymarket_us", "SD", "SF", 8.5)
    matched, rejects = match_totals([k], [p])
    assert rejects == []
    assert len(matched) == 1
    assert matched[0].line == 8.5
    assert matched[0].tradeable()


def test_different_lines_on_the_same_game_never_match():
    # the core risk this whole family of markets adds: a Kalshi 8.5 and a
    # Polymarket 7.5 total for the SAME real game must not be paired
    k = make_total("kalshi", "SD", "SF", 8.5)
    p = make_total("polymarket_us", "SD", "SF", 7.5)
    matched, rejects = match_totals([k], [p])
    assert matched == []       # no match_key overlap -> simply not paired
    assert rejects == []       # not an error either - just no counterpart


def test_matched_totals_at_different_lines_are_independent():
    k85 = make_total("kalshi", "SD", "SF", 8.5)
    p85 = make_total("polymarket_us", "SD", "SF", 8.5)
    k75 = make_total("kalshi", "SD", "SF", 7.5)
    p75 = make_total("polymarket_us", "SD", "SF", 7.5)
    matched, rejects = match_totals([k85, k75], [p85, p75])
    assert rejects == []
    assert {m.line for m in matched} == {7.5, 8.5}


def test_total_details_disagreeing_under_the_same_key_is_rejected():
    # simulates a data-integrity corruption: same match_key string but the
    # underlying fields don't actually agree - must not be trusted
    k = make_total("kalshi", "SD", "SF", 8.5, match_key="shared-key")
    p = make_total("polymarket_us", "SD", "SF", 7.5, match_key="shared-key")
    matched, rejects = match_totals([k], [p])
    assert matched == []
    assert len(rejects) == 1 and "total details differ" in rejects[0].reason


def test_total_doubleheader_style_ambiguity_is_rejected():
    k1 = make_total("kalshi", "SD", "SF", 8.5, match_key="shared-key")
    k2 = make_total("kalshi", "SD", "SF", 8.5, match_key="shared-key")
    p = make_total("polymarket_us", "SD", "SF", 8.5, match_key="shared-key")
    matched, rejects = match_totals([k1, k2], [p])
    assert matched == []
    assert len(rejects) == 1 and "share this key" in rejects[0].reason


def test_total_missing_liquidity_is_flagged():
    k = make_total("kalshi", "SD", "SF", 8.5, over_ask=None)
    p = make_total("polymarket_us", "SD", "SF", 8.5)
    matched, _ = match_totals([k], [p])
    assert any("missing a live ask" in f for f in matched[0].flags)
    assert not matched[0].tradeable()


def test_total_over_under_ask_disagreement_is_flagged():
    k = make_total("kalshi", "SD", "SF", 8.5, over_ask=0.40, under_ask=0.62)
    p = make_total("polymarket_us", "SD", "SF", 8.5, over_ask=0.55, under_ask=0.47)
    matched, _ = match_totals([k], [p])
    assert any("DISAGREEMENT over" in f for f in matched[0].flags)


def test_total_resolution_rule_drift_is_flagged():
    k = make_total("kalshi", "SD", "SF", 8.5, rules_ok=False)
    p = make_total("polymarket_us", "SD", "SF", 8.5)
    matched, rejects = match_totals([k], [p])
    assert rejects == []
    assert any("rules text is missing" in f.lower()
               or "resolution terms" in f.lower()
               for f in matched[0].flags)
    assert not matched[0].tradeable()


def test_total_per_venue_ingest_flags_are_carried_through_when_still_true():
    k = make_total("kalshi", "SD", "SF", 8.5)
    p = make_total("polymarket_us", "SD", "SF", 8.5, over_ask=None,
                   flags=["over: no live ask quoted"])
    matched, _ = match_totals([k], [p])
    assert "polymarket_us: over: no live ask quoted" in matched[0].flags


def test_total_per_venue_ingest_flag_is_dropped_once_stale():
    """REAL BUG found live 2026-09-13/14 (see bot/mlb_matcher.py's module
    note): a '<side>: no live ask quoted' note baked in at ingest time must
    stop being reported once a live price has since arrived for that side -
    live_detector.py's update_kalshi()/update_polymarket() refresh
    `.sides[...].ask` but never touch `.flags` itself, so match_totals()
    is the only place that can tell the note has gone stale."""
    k = make_total("kalshi", "SD", "SF", 8.5)
    # over_ask defaults to 0.50 - a real ask is already present, so this
    # ingest-time note is stale from the moment it's constructed here.
    p = make_total("polymarket_us", "SD", "SF", 8.5,
                   flags=["over: no live ask quoted"])
    matched, _ = match_totals([k], [p])
    assert "polymarket_us: over: no live ask quoted" not in matched[0].flags


def test_total_game_key_includes_the_line():
    k = make_total("kalshi", "SD", "SF", 8.5)
    p = make_total("polymarket_us", "SD", "SF", 8.5)
    matched, _ = match_totals([k], [p])
    assert matched[0].game_key == "mlbtotal|2026-09-11|SD@SF|8.5"


# ==========================================================================
# spread (run line) — added 2026-09-11
#
# Same discipline as totals, with team in place of line as the extra
# dimension folded into match_key: "SD covers 1.5" and "SF covers 1.5" are
# different bets on the same game, so a team mismatch under a shared key
# must be rejected, never guessed at.
# ==========================================================================

from bot.mlb_ingest import SpreadSide, NormalizedSpread  # noqa: E402
from bot.mlb_matcher import MatchedSpread, match_spreads  # noqa: E402

_KALSHI_SPREAD_RULES_TEXT = (
    "If A wins by more than 1.5 runs in the A vs B professional baseball "
    "game originally scheduled for Sep 11, 2026."
)
_POLY_SPREAD_DESCRIPTION = (
    "This market will settle to Yes if the A win by more than 1.5 runs in "
    "the A vs B MLB game. Extra innings included. If the game is delayed, "
    "postponed, or suspended and not rescheduled to a date within two "
    "weeks of the originally scheduled date, the market will settle to "
    "the last fair market price. Outcome sourced from MLB."
)


def make_spread(venue, away, home, team, line, *, d=date(2026, 9, 11),
                cover_ask=0.30, no_cover_ask=0.68, cover_bid=None,
                no_cover_bid=None, flags=None, rules_ok=True, match_key=None):
    sides = {
        "cover": SpreadSide("cover", f"{venue}-cover-ref", cover_bid, cover_ask, "test"),
        "no_cover": SpreadSide("no_cover", f"{venue}-no_cover-ref", no_cover_bid,
                               no_cover_ask, "test"),
    }
    if not rules_ok:
        raw = {}
    elif venue == "kalshi":
        raw = {"market": {"rules_primary": _KALSHI_SPREAD_RULES_TEXT,
                          "rules_secondary": ""}}
    else:
        raw = {"market": {"description": _POLY_SPREAD_DESCRIPTION}}
    return NormalizedSpread(
        venue=venue, sport="mlb", game_date=d, away=away, home=home, team=team,
        line=line, event_ref=f"{venue}-ref", sides=sides,
        match_key=match_key or f"mlbspread|{d.isoformat()}|{team}|{line}",
        game_key=f"mlbspread|{d.isoformat()}|{away}@{home}|{team}+{line}",
        flags=flags or [], raw=raw,
    )


def test_spread_happy_path_matches_and_is_tradeable():
    k = make_spread("kalshi", "SD", "SF", "SD", 1.5)
    p = make_spread("polymarket_us", "SD", "SF", "SD", 1.5)
    matched, rejects = match_spreads([k], [p])
    assert rejects == []
    assert len(matched) == 1
    assert matched[0].team == "SD" and matched[0].line == 1.5
    assert matched[0].tradeable()


def test_different_teams_on_the_same_line_never_match():
    # "SD covers 1.5" and "SF covers 1.5" are different bets even though
    # they share a game and a line - the covering team is part of the key
    k = make_spread("kalshi", "SD", "SF", "SD", 1.5)
    p = make_spread("polymarket_us", "SD", "SF", "SF", 1.5)
    matched, rejects = match_spreads([k], [p])
    assert matched == []       # no match_key overlap -> simply not paired
    assert rejects == []       # not an error either - just no counterpart


def test_matched_spreads_for_different_teams_are_independent():
    k_sd = make_spread("kalshi", "SD", "SF", "SD", 1.5)
    p_sd = make_spread("polymarket_us", "SD", "SF", "SD", 1.5)
    k_sf = make_spread("kalshi", "SD", "SF", "SF", 1.5)
    p_sf = make_spread("polymarket_us", "SD", "SF", "SF", 1.5)
    matched, rejects = match_spreads([k_sd, k_sf], [p_sd, p_sf])
    assert rejects == []
    assert {m.team for m in matched} == {"SD", "SF"}


def test_spread_details_disagreeing_under_the_same_key_is_rejected():
    k = make_spread("kalshi", "SD", "SF", "SD", 1.5, match_key="shared-key")
    p = make_spread("polymarket_us", "SD", "SF", "SF", 1.5, match_key="shared-key")
    matched, rejects = match_spreads([k], [p])
    assert matched == []
    assert len(rejects) == 1 and "spread details differ" in rejects[0].reason


def test_spread_doubleheader_style_ambiguity_is_rejected():
    k1 = make_spread("kalshi", "SD", "SF", "SD", 1.5, match_key="shared-key")
    k2 = make_spread("kalshi", "SD", "SF", "SD", 1.5, match_key="shared-key")
    p = make_spread("polymarket_us", "SD", "SF", "SD", 1.5, match_key="shared-key")
    matched, rejects = match_spreads([k1, k2], [p])
    assert matched == []
    assert len(rejects) == 1 and "share this key" in rejects[0].reason


def test_spread_missing_liquidity_is_flagged():
    k = make_spread("kalshi", "SD", "SF", "SD", 1.5, cover_ask=None)
    p = make_spread("polymarket_us", "SD", "SF", "SD", 1.5)
    matched, _ = match_spreads([k], [p])
    assert any("missing a live ask" in f for f in matched[0].flags)
    assert not matched[0].tradeable()


def test_spread_cover_no_cover_ask_disagreement_is_flagged():
    k = make_spread("kalshi", "SD", "SF", "SD", 1.5, cover_ask=0.20, no_cover_ask=0.78)
    p = make_spread("polymarket_us", "SD", "SF", "SD", 1.5, cover_ask=0.32, no_cover_ask=0.66)
    matched, _ = match_spreads([k], [p])
    assert any("DISAGREEMENT cover" in f for f in matched[0].flags)


def test_spread_resolution_rule_drift_is_flagged():
    k = make_spread("kalshi", "SD", "SF", "SD", 1.5, rules_ok=False)
    p = make_spread("polymarket_us", "SD", "SF", "SD", 1.5)
    matched, rejects = match_spreads([k], [p])
    assert rejects == []
    assert any("rules text is missing" in f.lower()
               or "resolution terms" in f.lower()
               for f in matched[0].flags)
    assert not matched[0].tradeable()


def test_spread_per_venue_ingest_flags_are_carried_through_when_still_true():
    k = make_spread("kalshi", "SD", "SF", "SD", 1.5)
    p = make_spread("polymarket_us", "SD", "SF", "SD", 1.5, cover_ask=None,
                    flags=["cover: no live ask quoted"])
    matched, _ = match_spreads([k], [p])
    assert "polymarket_us: cover: no live ask quoted" in matched[0].flags


def test_spread_per_venue_ingest_flag_is_dropped_once_stale():
    """Same real bug as totals above, for spread's cover/no_cover shape."""
    k = make_spread("kalshi", "SD", "SF", "SD", 1.5)
    # cover_ask defaults to 0.30 - already a real ask, so this note is
    # stale the moment it's constructed here.
    p = make_spread("polymarket_us", "SD", "SF", "SD", 1.5,
                    flags=["cover: no live ask quoted"])
    matched, _ = match_spreads([k], [p])
    assert "polymarket_us: cover: no live ask quoted" not in matched[0].flags


def test_spread_game_key_includes_team_and_line():
    k = make_spread("kalshi", "SD", "SF", "SD", 1.5)
    p = make_spread("polymarket_us", "SD", "SF", "SD", 1.5)
    matched, _ = match_spreads([k], [p])
    assert matched[0].game_key == "mlbspread|2026-09-11|SD@SF|SD+1.5"


# ==========================================================================
# first 5 innings (F5) — added 2026-09-11
# ==========================================================================

from bot.mlb_ingest import (  # noqa: E402
    NormalizedF5Spread, NormalizedF5Total, NormalizedF5Winner, TIE,
)
from bot.mlb_matcher import (  # noqa: E402
    MatchedF5Spread, MatchedF5Total, MatchedF5Winner,
    match_f5_spreads, match_f5_totals, match_f5_winners,
)

_KALSHI_F5WIN_RULES_TEXT = (
    "If A wins the first 5 innings of the A vs B professional baseball "
    "game originally scheduled for Sep 11, 2026. "
    '"Tie" strike will resolve to Yes and all team strikes will '
    "resolve to No. within two days."
)
_POLY_F5WIN_TEAM_DESCRIPTION = (
    "This market will settle to Yes if the A lead after the first 5 "
    "innings in the A vs B MLB game. If the score is tied at the end of "
    "the first 5 innings, this market will settle to No. If delayed, "
    "postponed, or suspended, not rescheduled within two weeks, settles "
    "to the last fair market price. Outcome sourced from MLB."
)
_KALSHI_F5TOTAL_RULES_TEXT = (
    "If A and B collectively score more than 2.5 runs in the first 5 "
    "innings of the A vs B professional baseball game originally "
    "scheduled for Sep 11, 2026. within two days."
)
_POLY_F5TOTAL_DESCRIPTION = (
    "This market will settle to Yes if the A and B combine for over 2.5 "
    "runs in the first 5 innings in the A vs B MLB game. If delayed, "
    "postponed, or suspended, not rescheduled within two weeks, settles "
    "to the last fair market price. Outcome sourced from MLB."
)
_KALSHI_F5SPREAD_RULES_TEXT = (
    "If A wins by more than 1.5 runs in the first 5 innings of the A vs B "
    "professional baseball game originally scheduled for Sep 11, 2026. "
    "within two days."
)
_POLY_F5SPREAD_DESCRIPTION = (
    "This market will settle to Yes if the A lead by more than 1.5 runs "
    "at the end of the first 5 innings in the A vs B MLB game. If "
    "delayed, postponed, or suspended, not rescheduled within two weeks, "
    "settles to the last fair market price. Outcome sourced from MLB."
)


def make_f5_winner(venue, away, home, outcome, *, d=date(2026, 9, 11),
                   yes_ask=0.30, no_ask=0.72, flags=None, rules_ok=True,
                   match_key=None):
    sides = {
        "yes": SpreadSide("yes", f"{venue}-yes-ref", None, yes_ask, "test"),
        "no": SpreadSide("no", f"{venue}-no-ref", None, no_ask, "test"),
    }
    if not rules_ok:
        raw = {}
    elif venue == "kalshi":
        raw = {"market": {"rules_primary": _KALSHI_F5WIN_RULES_TEXT,
                          "rules_secondary": ""}}
    else:
        raw = {"market": {"description": _POLY_F5WIN_TEAM_DESCRIPTION}}
    return NormalizedF5Winner(
        venue=venue, sport="mlb", game_date=d, away=away, home=home,
        outcome=outcome, event_ref=f"{venue}-ref", sides=sides,
        match_key=match_key or f"mlbf5win|{d.isoformat()}|{'-'.join(sorted([away, home]))}|{outcome}",
        game_key=f"mlbf5win|{d.isoformat()}|{away}@{home}|{outcome}",
        flags=flags or [], raw=raw,
    )


def test_f5_winner_happy_path_matches_and_is_tradeable():
    k = make_f5_winner("kalshi", "SD", "SF", "SD")
    p = make_f5_winner("polymarket_us", "SD", "SF", "SD")
    matched, rejects = match_f5_winners([k], [p])
    assert rejects == []
    assert len(matched) == 1
    assert matched[0].outcome == "SD"
    assert matched[0].tradeable()


def test_f5_winner_tie_outcome_matches_independently_of_team_outcomes():
    k_tie = make_f5_winner("kalshi", "SD", "SF", TIE)
    p_tie = make_f5_winner("polymarket_us", "SD", "SF", TIE)
    k_sd = make_f5_winner("kalshi", "SD", "SF", "SD")
    p_sd = make_f5_winner("polymarket_us", "SD", "SF", "SD")
    matched, rejects = match_f5_winners([k_tie, k_sd], [p_tie, p_sd])
    assert rejects == []
    assert {m.outcome for m in matched} == {TIE, "SD"}


def test_f5_winner_team_and_tie_outcomes_never_collide():
    # different propositions on the same game must never be treated as
    # the same bet even though they share a team pair and date
    k = make_f5_winner("kalshi", "SD", "SF", "SD")
    p = make_f5_winner("polymarket_us", "SD", "SF", TIE)
    matched, rejects = match_f5_winners([k], [p])
    assert matched == []
    assert rejects == []   # no match_key overlap -> simply not paired


def test_f5_winner_details_disagreeing_under_the_same_key_is_rejected():
    k = make_f5_winner("kalshi", "SD", "SF", "SD", match_key="shared-key")
    p = make_f5_winner("polymarket_us", "SD", "SF", "SF", match_key="shared-key")
    matched, rejects = match_f5_winners([k], [p])
    assert matched == []
    assert len(rejects) == 1 and "F5 winner details differ" in rejects[0].reason


def test_f5_winner_missing_liquidity_is_flagged():
    k = make_f5_winner("kalshi", "SD", "SF", "SD", yes_ask=None)
    p = make_f5_winner("polymarket_us", "SD", "SF", "SD")
    matched, _ = match_f5_winners([k], [p])
    assert any("missing a live ask" in f for f in matched[0].flags)
    assert not matched[0].tradeable()


def test_f5_winner_resolution_rule_drift_is_flagged():
    k = make_f5_winner("kalshi", "SD", "SF", "SD", rules_ok=False)
    p = make_f5_winner("polymarket_us", "SD", "SF", "SD")
    matched, rejects = match_f5_winners([k], [p])
    assert rejects == []
    assert any("rules text is missing" in f.lower()
               or "resolution terms" in f.lower()
               for f in matched[0].flags)


def test_f5_winner_game_key_includes_the_outcome():
    k = make_f5_winner("kalshi", "SD", "SF", TIE)
    p = make_f5_winner("polymarket_us", "SD", "SF", TIE)
    matched, _ = match_f5_winners([k], [p])
    assert matched[0].game_key == "mlbf5win|2026-09-11|SD@SF|TIE"


def make_f5_total(venue, away, home, line, *, d=date(2026, 9, 11),
                  over_ask=0.48, under_ask=0.53, flags=None, rules_ok=True,
                  match_key=None):
    sides = {
        "over": TotalSide("over", f"{venue}-over-ref", None, over_ask, "test"),
        "under": TotalSide("under", f"{venue}-under-ref", None, under_ask, "test"),
    }
    if not rules_ok:
        raw = {}
    elif venue == "kalshi":
        raw = {"market": {"rules_primary": _KALSHI_F5TOTAL_RULES_TEXT,
                          "rules_secondary": ""}}
    else:
        raw = {"market": {"description": _POLY_F5TOTAL_DESCRIPTION}}
    lo, hi = sorted([away, home])
    return NormalizedF5Total(
        venue=venue, sport="mlb", game_date=d, away=away, home=home, line=line,
        event_ref=f"{venue}-ref", sides=sides,
        match_key=match_key or f"mlbf5total|{d.isoformat()}|{lo}-{hi}|{line}",
        game_key=f"mlbf5total|{d.isoformat()}|{away}@{home}|{line}",
        flags=flags or [], raw=raw,
    )


def test_f5_total_happy_path_matches_and_is_tradeable():
    k = make_f5_total("kalshi", "SD", "SF", 2.5)
    p = make_f5_total("polymarket_us", "SD", "SF", 2.5)
    matched, rejects = match_f5_totals([k], [p])
    assert rejects == []
    assert matched[0].line == 2.5
    assert matched[0].tradeable()


def test_f5_different_lines_on_the_same_game_never_match():
    k = make_f5_total("kalshi", "SD", "SF", 2.5)
    p = make_f5_total("polymarket_us", "SD", "SF", 3.5)
    matched, rejects = match_f5_totals([k], [p])
    assert matched == []
    assert rejects == []


def test_f5_total_resolution_rule_drift_is_flagged():
    k = make_f5_total("kalshi", "SD", "SF", 2.5, rules_ok=False)
    p = make_f5_total("polymarket_us", "SD", "SF", 2.5)
    matched, _ = match_f5_totals([k], [p])
    assert any("rules text is missing" in f.lower()
               or "resolution terms" in f.lower()
               for f in matched[0].flags)


def make_f5_spread(venue, away, home, team, line, *, d=date(2026, 9, 11),
                   cover_ask=0.20, no_cover_ask=0.82, flags=None,
                   rules_ok=True, match_key=None):
    sides = {
        "cover": SpreadSide("cover", f"{venue}-cover-ref", None, cover_ask, "test"),
        "no_cover": SpreadSide("no_cover", f"{venue}-no_cover-ref", None,
                               no_cover_ask, "test"),
    }
    if not rules_ok:
        raw = {}
    elif venue == "kalshi":
        raw = {"market": {"rules_primary": _KALSHI_F5SPREAD_RULES_TEXT,
                          "rules_secondary": ""}}
    else:
        raw = {"market": {"description": _POLY_F5SPREAD_DESCRIPTION}}
    return NormalizedF5Spread(
        venue=venue, sport="mlb", game_date=d, away=away, home=home, team=team,
        line=line, event_ref=f"{venue}-ref", sides=sides,
        match_key=match_key or f"mlbf5spread|{d.isoformat()}|{team}|{line}",
        game_key=f"mlbf5spread|{d.isoformat()}|{away}@{home}|{team}+{line}",
        flags=flags or [], raw=raw,
    )


def test_f5_spread_happy_path_matches_and_is_tradeable():
    k = make_f5_spread("kalshi", "SD", "SF", "SD", 1.5)
    p = make_f5_spread("polymarket_us", "SD", "SF", "SD", 1.5)
    matched, rejects = match_f5_spreads([k], [p])
    assert rejects == []
    assert matched[0].team == "SD" and matched[0].line == 1.5
    assert matched[0].tradeable()


def test_f5_spread_different_teams_on_the_same_line_never_match():
    k = make_f5_spread("kalshi", "SD", "SF", "SD", 1.5)
    p = make_f5_spread("polymarket_us", "SD", "SF", "SF", 1.5)
    matched, rejects = match_f5_spreads([k], [p])
    assert matched == []
    assert rejects == []


def test_f5_spread_resolution_rule_drift_is_flagged():
    k = make_f5_spread("kalshi", "SD", "SF", "SD", 1.5, rules_ok=False)
    p = make_f5_spread("polymarket_us", "SD", "SF", "SD", 1.5)
    matched, _ = match_f5_spreads([k], [p])
    assert any("rules text is missing" in f.lower()
               or "resolution terms" in f.lower()
               for f in matched[0].flags)


# ==========================================================================
# team total (one team's own runs) and extra innings — added 2026-09-12
# ==========================================================================

from bot.mlb_ingest import NormalizedExtras, NormalizedTeamTotal  # noqa: E402
from bot.mlb_matcher import (  # noqa: E402
    MatchedExtras, MatchedTeamTotal, match_extras, match_team_totals,
)

_KALSHI_TEAM_TOTAL_RULES_TEXT = (
    "If A scores 8+ runs in the A vs B professional baseball game "
    "originally scheduled for Sep 12, 2026. within two days."
)
_POLY_TEAM_TOTAL_DESCRIPTION = (
    "This market will settle to Yes if the A score over 7.5 runs in the "
    "A vs B MLB game. If delayed, postponed, or suspended, not "
    "rescheduled within two weeks, settles to the last fair market "
    "price. Outcome sourced from MLB."
)
_KALSHI_EXTRAS_RULES_TEXT = (
    "If at least 1 extra inning is played in the A vs B professional "
    "baseball game originally scheduled for Sep 12, 2026. within two days."
)
_POLY_EXTRAS_DESCRIPTION = (
    "This market will settle to Yes if the A vs B MLB game scheduled for "
    "2026-09-12 goes to extra innings. If delayed, postponed, or "
    "suspended, not rescheduled within two days, settles to the last "
    "fair market price. Outcome sourced from MLB."
)


def make_team_total(venue, away, home, team, line, *, d=date(2026, 9, 11),
                    yes_ask=0.21, no_ask=0.81, flags=None, rules_ok=True,
                    match_key=None):
    sides = {
        "yes": SpreadSide("yes", f"{venue}-yes-ref", None, yes_ask, "test"),
        "no": SpreadSide("no", f"{venue}-no-ref", None, no_ask, "test"),
    }
    if not rules_ok:
        raw = {}
    elif venue == "kalshi":
        raw = {"market": {"rules_primary": _KALSHI_TEAM_TOTAL_RULES_TEXT,
                          "rules_secondary": ""}}
    else:
        raw = {"market": {"description": _POLY_TEAM_TOTAL_DESCRIPTION}}
    return NormalizedTeamTotal(
        venue=venue, sport="mlb", game_date=d, away=away, home=home, team=team,
        line=line, event_ref=f"{venue}-ref", sides=sides,
        match_key=match_key or f"mlbteamtotal|{d.isoformat()}|{team}|{line}",
        game_key=f"mlbteamtotal|{d.isoformat()}|{away}@{home}|{team}+{line}",
        flags=flags or [], raw=raw,
    )


def test_team_total_happy_path_matches_and_is_tradeable():
    k = make_team_total("kalshi", "SD", "SF", "SD", 7.5)
    p = make_team_total("polymarket_us", "SD", "SF", "SD", 7.5)
    matched, rejects = match_team_totals([k], [p])
    assert rejects == []
    assert matched[0].team == "SD" and matched[0].line == 7.5
    assert matched[0].tradeable()


def test_team_total_different_teams_on_the_same_line_never_match():
    k = make_team_total("kalshi", "SD", "SF", "SD", 7.5)
    p = make_team_total("polymarket_us", "SD", "SF", "SF", 7.5)
    matched, rejects = match_team_totals([k], [p])
    assert matched == []
    assert rejects == []


def test_team_total_details_disagreeing_under_the_same_key_is_rejected():
    k = make_team_total("kalshi", "SD", "SF", "SD", 7.5, match_key="shared-key")
    p = make_team_total("polymarket_us", "SD", "SF", "SF", 7.5, match_key="shared-key")
    matched, rejects = match_team_totals([k], [p])
    assert matched == []
    assert len(rejects) == 1 and "team total details differ" in rejects[0].reason


def test_team_total_missing_liquidity_is_flagged():
    k = make_team_total("kalshi", "SD", "SF", "SD", 7.5, yes_ask=None)
    p = make_team_total("polymarket_us", "SD", "SF", "SD", 7.5)
    matched, _ = match_team_totals([k], [p])
    assert any("missing a live ask" in f for f in matched[0].flags)
    assert not matched[0].tradeable()


def test_team_total_resolution_rule_drift_is_flagged():
    k = make_team_total("kalshi", "SD", "SF", "SD", 7.5, rules_ok=False)
    p = make_team_total("polymarket_us", "SD", "SF", "SD", 7.5)
    matched, _ = match_team_totals([k], [p])
    assert any("rules text is missing" in f.lower()
               or "resolution terms" in f.lower()
               for f in matched[0].flags)


def test_team_total_game_key_includes_team_and_line():
    k = make_team_total("kalshi", "SD", "SF", "SD", 7.5)
    p = make_team_total("polymarket_us", "SD", "SF", "SD", 7.5)
    matched, _ = match_team_totals([k], [p])
    assert matched[0].game_key == "mlbteamtotal|2026-09-11|SD@SF|SD+7.5"


def make_extras(venue, away, home, *, d=date(2026, 9, 11), yes_ask=0.11,
                no_ask=0.90, flags=None, rules_ok=True, match_key=None):
    sides = {
        "yes": SpreadSide("yes", f"{venue}-yes-ref", None, yes_ask, "test"),
        "no": SpreadSide("no", f"{venue}-no-ref", None, no_ask, "test"),
    }
    if not rules_ok:
        raw = {}
    elif venue == "kalshi":
        raw = {"market": {"rules_primary": _KALSHI_EXTRAS_RULES_TEXT,
                          "rules_secondary": ""}}
    else:
        raw = {"market": {"description": _POLY_EXTRAS_DESCRIPTION}}
    lo, hi = sorted([away, home])
    return NormalizedExtras(
        venue=venue, sport="mlb", game_date=d, away=away, home=home,
        event_ref=f"{venue}-ref", sides=sides,
        match_key=match_key or f"mlbextras|{d.isoformat()}|{lo}-{hi}",
        game_key=f"mlbextras|{d.isoformat()}|{away}@{home}",
        flags=flags or [], raw=raw,
    )


def test_extras_happy_path_matches_and_is_tradeable():
    k = make_extras("kalshi", "SD", "SF")
    p = make_extras("polymarket_us", "SD", "SF")
    matched, rejects = match_extras([k], [p])
    assert rejects == []
    assert len(matched) == 1
    assert matched[0].tradeable()


def test_extras_game_on_only_one_venue_is_ignored_not_rejected():
    k = make_extras("kalshi", "SD", "SF")
    matched, rejects = match_extras([k], [])
    assert matched == []
    assert rejects == []


def test_extras_doubleheader_style_ambiguity_is_rejected():
    k1 = make_extras("kalshi", "SD", "SF", match_key="shared-key")
    k2 = make_extras("kalshi", "SD", "SF", match_key="shared-key")
    p = make_extras("polymarket_us", "SD", "SF", match_key="shared-key")
    matched, rejects = match_extras([k1, k2], [p])
    assert matched == []
    assert len(rejects) == 1 and "share this key" in rejects[0].reason


def test_extras_missing_liquidity_is_flagged():
    k = make_extras("kalshi", "SD", "SF", yes_ask=None)
    p = make_extras("polymarket_us", "SD", "SF")
    matched, _ = match_extras([k], [p])
    assert any("missing a live ask" in f for f in matched[0].flags)
    assert not matched[0].tradeable()


def test_extras_resolution_rule_drift_is_flagged():
    k = make_extras("kalshi", "SD", "SF", rules_ok=False)
    p = make_extras("polymarket_us", "SD", "SF")
    matched, _ = match_extras([k], [p])
    assert any("rules text is missing" in f.lower()
               or "resolution terms" in f.lower()
               for f in matched[0].flags)
