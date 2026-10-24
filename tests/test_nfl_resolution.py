"""
NFL resolution-rule drift tests — the NFL analogue of test_cfb_resolution.py.

Confirms the reviewed templates pass silently, drift gets flagged, and
the two things unique to NFL: the tie-handling clause (moneyline only)
and the replay window: "two weeks" for every family EXCEPT overtime,
which still says "two days" (Polymarket moved the rest to two weeks,
confirmed live 2026-10-09 - previously all NFL families said two days).
"""

from bot.nfl_ingest import (NormalizedGame, NormalizedTotal, NormalizedSpread,
                            NormalizedTeamTotal, NormalizedOvertime,
                            NormalizedFirstHalfWinner, NormalizedFirstHalfSpread,
                            NormalizedFirstHalfTeamTotal, NormalizedFirstHalfTotal,
                            FIRST_HALF_TIE)
from bot.nfl_resolution import (
    resolution_mismatch_flags, total_resolution_mismatch_flags,
    spread_resolution_mismatch_flags, team_total_resolution_mismatch_flags,
    overtime_resolution_mismatch_flags,
    first_half_winner_resolution_mismatch_flags,
    first_half_spread_resolution_mismatch_flags,
    first_half_team_total_resolution_mismatch_flags,
    first_half_total_resolution_mismatch_flags,
)

_GOOD_SECONDARY = (
    "The following market refers to the team who wins the X vs Y Pro "
    "Football game originally scheduled for Sep 13, 2026. If the game "
    "ends in a tie, the market will resolve to $0.50 for each team. If "
    "the game is postponed but begins within 48 hours from its "
    "originally scheduled start time, the market will remain open and "
    "resolve based on the official final result. If the game is not "
    "started within 48 hours, the market will resolve to a fair price.")

_GENERIC_SECONDARY = (
    "If the game is postponed but begins within 48 hours of its "
    "originally scheduled start time, the market will remain open and "
    "resolve based on the official final result. If the game is not "
    "started within 48 hours, the market will resolve to a fair price.")

_GOOD_WINNER_DESC = (
    "This market will settle to the winner of the X vs Y professional "
    "football game scheduled for Sep 13, 2026. If the game ends in a "
    "tie, the market will settle to $0.50. If the game is delayed, "
    "postponed, or suspended and not rescheduled to a date within two "
    "weeks of the originally scheduled date, the market will settle to "
    "the last fair market price. Outcome sourced from the relevant "
    "governing body.")

_GOOD_TOTAL_DESC = (
    "This market will settle to Yes if X and Y combine for over 57.5 "
    "points in the X vs Y professional football game scheduled for Sep "
    "13, 2026. If the game is delayed, postponed, or suspended and not "
    "rescheduled to a date within two weeks of the originally scheduled "
    "date, the market will settle to the last fair market price.")

_GOOD_SPREAD_DESC = (
    "This market will settle to Yes if Carolina Panthers covers a -16.5 "
    "point spread in the Carolina Panthers vs Chicago Bears professional "
    "football game scheduled for Sep 13, 2026. If the game is delayed, "
    "postponed, or suspended and not rescheduled to a date within two "
    "weeks of the originally scheduled date, the market will settle to "
    "the last fair market price.")

_GOOD_TEAM_TOTAL_DESC = (
    "Team Point Total settles Over if Carolina Panthers scores more than "
    "17.5 points in the full game of the Chicago Bears vs Carolina Panthers professional "
    "football game scheduled for Sep 13, 2026. If the game is delayed, "
    "postponed, or suspended and not rescheduled to a date within two "
    "weeks of the originally scheduled date, the market will settle to "
    "the last fair market price.")

_GOOD_OVERTIME_DESC = (
    "This market settles Yes if overtime is played in the "
    "Chicago Bears vs Carolina Panthers professional football game "
    "scheduled for Sep 13, 2026. If the game is delayed, postponed, or "
    "suspended and not rescheduled to a date within two days of the "
    "originally scheduled date, the market will settle to the last fair "
    "market price.")


def _kalshi_raw(secondary):
    return {"markets": [{"rules_primary": "x", "rules_secondary": secondary}]}


def _kalshi_single_raw(secondary=_GENERIC_SECONDARY):
    return {"market": {"rules_primary": "x", "rules_secondary": secondary}}


def _kalshi_single_raw_with_primary(primary, secondary=_GENERIC_SECONDARY):
    return {"market": {"rules_primary": primary, "rules_secondary": secondary}}


def test_game_template_match_is_silent():
    k = NormalizedGame(venue="kalshi", sport="nfl", game_date=None, away="a",
                       home="b", event_ref="k", sides={}, match_key="k",
                       game_key="k", raw=_kalshi_raw(_GOOD_SECONDARY))
    p = NormalizedGame(venue="polymarket_us", sport="nfl", game_date=None,
                       away="a", home="b", event_ref="p", sides={}, match_key="p",
                       game_key="p", raw={"moneyline": {"description": _GOOD_WINNER_DESC}})
    assert resolution_mismatch_flags(k, p) == []


def test_game_flags_when_tie_clause_missing_from_kalshi():
    k = NormalizedGame(venue="kalshi", sport="nfl", game_date=None, away="a",
                       home="b", event_ref="k", sides={}, match_key="k",
                       game_key="k", raw=_kalshi_raw(_GENERIC_SECONDARY))
    p = NormalizedGame(venue="polymarket_us", sport="nfl", game_date=None,
                       away="a", home="b", event_ref="p", sides={}, match_key="p",
                       game_key="p", raw={"moneyline": {"description": _GOOD_WINNER_DESC}})
    flags = resolution_mismatch_flags(k, p)
    assert any("tie" in f for f in flags)


def test_game_flags_when_tie_clause_missing_from_polymarket():
    k = NormalizedGame(venue="kalshi", sport="nfl", game_date=None, away="a",
                       home="b", event_ref="k", sides={}, match_key="k",
                       game_key="k", raw=_kalshi_raw(_GOOD_SECONDARY))
    wrong_desc = _GOOD_WINNER_DESC.replace(
        "If the game ends in a tie, the market will settle to $0.50. ", "")
    p = NormalizedGame(venue="polymarket_us", sport="nfl", game_date=None,
                       away="a", home="b", event_ref="p", sides={}, match_key="p",
                       game_key="p", raw={"moneyline": {"description": wrong_desc}})
    flags = resolution_mismatch_flags(k, p)
    assert any("tie" in f for f in flags)


def test_game_template_match_is_silent_with_fair_market_price_wording():
    # Confirmed live 2026-09-13: some KXNFLGAME markets (closer/live
    # games) say "resolve to a fair MARKET price" instead of "a fair
    # price" - a real bug this exact case caught the first time NFL was
    # wired into bot/main.py and run for real (every live NFL moneyline
    # got flagged "drifted" until this was accepted too).
    secondary_with_market = _GOOD_SECONDARY.replace(
        "resolve to a fair price", "resolve to a fair market price")
    k = NormalizedGame(venue="kalshi", sport="nfl", game_date=None, away="a",
                       home="b", event_ref="k", sides={}, match_key="k",
                       game_key="k", raw=_kalshi_raw(secondary_with_market))
    p = NormalizedGame(venue="polymarket_us", sport="nfl", game_date=None,
                       away="a", home="b", event_ref="p", sides={}, match_key="p",
                       game_key="p", raw={"moneyline": {"description": _GOOD_WINNER_DESC}})
    assert resolution_mismatch_flags(k, p) == []


_GOOD_KALSHI_TOTAL_PRIMARY = (
    "If Chicago and Carolina collectively score more than 57.5 points in "
    "the Chicago vs Carolina Pro Football game originally scheduled for "
    "Sep 13, 2026, then the market resolves to Yes.")
_GOOD_KALSHI_SPREAD_PRIMARY = (
    "If Carolina wins by more than 16.5 points in the Chicago vs Carolina "
    "Pro Football game originally scheduled for Sep 13, 2026, then the "
    "market resolves to Yes.")
_GOOD_KALSHI_TEAM_TOTAL_PRIMARY = (
    "If Carolina scores over 17.5 points in the Chicago vs Carolina Pro "
    "Football game originally scheduled for Sep 13, 2026, then the "
    "market resolves to Yes.")


def test_total_template_match_is_silent():
    # NFL's total/spread/team_total do NOT restate the 48h postponement
    # clause live (same LIMITATION as MLB/CFB's own totals/spread) - the
    # check verifies rules_primary's payout phrasing instead. A first
    # version of this file (and of bot/nfl_resolution.py) wrongly expected
    # the postpone clause here too, which flagged EVERY real NFL total as
    # "drifted" the moment this was wired into main.py - caught by that
    # live run, not by this test (whose old rules_primary="x" placeholder
    # never exercised the real check). This fixture now uses real payout
    # text on purpose so a regression here would be caught again.
    k = NormalizedTotal(venue="kalshi", sport="nfl", game_date=None, away="a",
                        home="b", line=57.5, event_ref="k", sides={},
                        match_key="k", game_key="k",
                        raw=_kalshi_single_raw_with_primary(_GOOD_KALSHI_TOTAL_PRIMARY))
    p = NormalizedTotal(venue="polymarket_us", sport="nfl", game_date=None,
                        away="a", home="b", line=57.5, event_ref="p", sides={},
                        match_key="p", game_key="p",
                        raw={"market": {"description": _GOOD_TOTAL_DESC}})
    assert total_resolution_mismatch_flags(k, p) == []


def test_total_flags_when_payout_phrasing_changes():
    k = NormalizedTotal(venue="kalshi", sport="nfl", game_date=None, away="a",
                        home="b", line=57.5, event_ref="k", sides={},
                        match_key="k", game_key="k",
                        raw=_kalshi_single_raw_with_primary("some unrelated text"))
    p = NormalizedTotal(venue="polymarket_us", sport="nfl", game_date=None,
                        away="a", home="b", line=57.5, event_ref="p", sides={},
                        match_key="p", game_key="p",
                        raw={"market": {"description": _GOOD_TOTAL_DESC}})
    flags = total_resolution_mismatch_flags(k, p)
    assert any("payout phrasing" in f for f in flags)


def test_spread_template_match_is_silent():
    k = NormalizedSpread(venue="kalshi", sport="nfl", game_date=None, away="a",
                         home="b", team="b", line=16.5, event_ref="k", sides={},
                         match_key="k", game_key="k",
                         raw=_kalshi_single_raw_with_primary(_GOOD_KALSHI_SPREAD_PRIMARY))
    p = NormalizedSpread(venue="polymarket_us", sport="nfl", game_date=None,
                         away="a", home="b", team="b", line=16.5, event_ref="p",
                         sides={}, match_key="p", game_key="p",
                         raw={"market": {"description": _GOOD_SPREAD_DESC}})
    assert spread_resolution_mismatch_flags(k, p) == []


def test_team_total_template_match_is_silent():
    k = NormalizedTeamTotal(venue="kalshi", sport="nfl", game_date=None,
                            away="a", home="b", team="b", line=17.5,
                            event_ref="k", sides={}, match_key="k",
                            game_key="k",
                            raw=_kalshi_single_raw_with_primary(_GOOD_KALSHI_TEAM_TOTAL_PRIMARY))
    p = NormalizedTeamTotal(venue="polymarket_us", sport="nfl", game_date=None,
                            away="a", home="b", team="b", line=17.5,
                            event_ref="p", sides={}, match_key="p", game_key="p",
                            raw={"market": {"description": _GOOD_TEAM_TOTAL_DESC}})
    assert team_total_resolution_mismatch_flags(k, p) == []


def test_overtime_template_match_is_silent():
    k = NormalizedOvertime(venue="kalshi", sport="nfl", game_date=None,
                           away="a", home="b", event_ref="k",
                           sides={}, match_key="k", game_key="k",
                           raw=_kalshi_single_raw())
    p = NormalizedOvertime(venue="polymarket_us", sport="nfl", game_date=None,
                           away="a", home="b", event_ref="p",
                           sides={}, match_key="p", game_key="p",
                           raw={"market": {"description": _GOOD_OVERTIME_DESC}})
    assert overtime_resolution_mismatch_flags(k, p) == []


def test_overtime_two_week_window_is_flagged_as_drift():
    """NFL overtime is expected to say "two days" - since 2026-10-09 the
    ONE NFL family that still does (every other NFL family moved to "two
    weeks"). If "two weeks" ever shows up here, that's drift."""
    k = NormalizedOvertime(venue="kalshi", sport="nfl", game_date=None,
                           away="a", home="b", event_ref="k",
                           sides={}, match_key="k", game_key="k",
                           raw=_kalshi_single_raw())
    wrong_desc = _GOOD_OVERTIME_DESC.replace("two days", "two weeks")
    p = NormalizedOvertime(venue="polymarket_us", sport="nfl", game_date=None,
                           away="a", home="b", event_ref="p",
                           sides={}, match_key="p", game_key="p",
                           raw={"market": {"description": wrong_desc}})
    flags = overtime_resolution_mismatch_flags(k, p)
    assert any("2-day replay window" in f for f in flags)


def test_missing_rules_text_is_flagged_not_silently_skipped():
    k = NormalizedGame(venue="kalshi", sport="nfl", game_date=None, away="a",
                       home="b", event_ref="k", sides={}, match_key="k",
                       game_key="k", raw={"markets": []})
    p = NormalizedGame(venue="polymarket_us", sport="nfl", game_date=None,
                       away="a", home="b", event_ref="p", sides={}, match_key="p",
                       game_key="p", raw={})
    flags = resolution_mismatch_flags(k, p)
    assert any("missing" in f for f in flags)


# --------------------------------------------------------------------------
# 1st Half — a fourth NFL market WINDOW (the NFL analogue of MLB's F5).
# Confirmed live: none of the three families restate the 48h postponement
# clause in Kalshi's rules_secondary (same LIMITATION as full-game total/
# spread/team_total above) - these check rules_primary payout phrasing
# instead. Fixtures use REAL payout text on purpose (not "x" placeholders)
# so a regression like NFL's original resolution bug would be caught here.
# --------------------------------------------------------------------------

_GOOD_1H_WINNER_SECONDARY = (
    "The following market refers to the team that scores the most points "
    "during the 1st Half. Only points scored during the 1st Half of play "
    "count towards this market. If both teams score the same amount of "
    "points during the half, all team strikes resolve to No and the Tie "
    "strike resolves to Yes.")

_GOOD_1H_WINNER_TEAM_PRIMARY = (
    "If Carolina wins the 1st Half of the Chicago vs Carolina Pro "
    "Football game originally scheduled for Sep 13, 2026, then the "
    "market resolves to Yes.")
_GOOD_1H_WINNER_TIE_PRIMARY = (
    "If neither team wins the 1st Half of the Chicago vs Carolina Pro "
    "Football game originally scheduled for Sep 13, 2026, then the "
    "market resolves to Yes.")
_GOOD_1H_WINNER_DESC = (
    "This market will settle to the team that scores more points in the first half of the "
    "Chicago Bears vs Carolina Panthers professional football game "
    "scheduled for Sep 13, 2026. If both teams score the same number of "
    "points in the first half, the market will settle to Tie. If the "
    "game is delayed, postponed, or suspended and not rescheduled to a "
    "date within two weeks of the originally scheduled date, the market "
    "will settle to the last fair market price.")

_GOOD_1H_SPREAD_PRIMARY = (
    "If Carolina wins by more than 6.5 points in the 1st half of the "
    "Chicago vs Carolina Pro Football game originally scheduled for Sep "
    "13, 2026, then the market resolves to Yes.")
_GOOD_1H_SPREAD_DESC = (
    "This market will settle to Yes if Carolina Panthers covers a -6.5 "
    "point spread in the first half of the "
    "Chicago Bears vs Carolina Panthers professional football game "
    "scheduled for Sep 13, 2026. If the game is delayed, postponed, or "
    "suspended and not rescheduled to a date within two weeks of the "
    "originally scheduled date, the market will settle to the last fair "
    "market price.")

_GOOD_1H_TEAM_TOTAL_PRIMARY = (
    "If Carolina scores over 10.5 points in the 1st half of the Chicago "
    "vs Carolina Pro Football game originally scheduled for Sep 13, "
    "2026, then the market resolves to Yes.")
_GOOD_1H_TEAM_TOTAL_DESC = (
    "Team 1st Half Point Total settles Over if Carolina Panthers scores more than "
    "10.5 points in the first half of the Chicago Bears vs Carolina "
    "Panthers professional football game scheduled for Sep 13, 2026. If "
    "the game is delayed, postponed, or suspended and not rescheduled to "
    "a date within two weeks of the originally scheduled date, the market "
    "will settle to the last fair market price.")


def test_first_half_winner_template_match_is_silent_team():
    k = NormalizedFirstHalfWinner(
        venue="kalshi", sport="nfl", game_date=None, away="a", home="b",
        outcome="b", event_ref="k", sides={}, match_key="k", game_key="k",
        raw=_kalshi_single_raw_with_primary(_GOOD_1H_WINNER_TEAM_PRIMARY,
                                            _GOOD_1H_WINNER_SECONDARY))
    p = NormalizedFirstHalfWinner(
        venue="polymarket_us", sport="nfl", game_date=None, away="a",
        home="b", outcome="b", event_ref="p", sides={}, match_key="p",
        game_key="p", raw={"market": {"description": _GOOD_1H_WINNER_DESC}})
    assert first_half_winner_resolution_mismatch_flags(k, p) == []


def test_first_half_winner_template_match_is_silent_tie():
    k = NormalizedFirstHalfWinner(
        venue="kalshi", sport="nfl", game_date=None, away="a", home="b",
        outcome=FIRST_HALF_TIE, event_ref="k", sides={}, match_key="k",
        game_key="k", raw=_kalshi_single_raw_with_primary(
            _GOOD_1H_WINNER_TIE_PRIMARY, _GOOD_1H_WINNER_SECONDARY))
    p = NormalizedFirstHalfWinner(
        venue="polymarket_us", sport="nfl", game_date=None, away="a",
        home="b", outcome=FIRST_HALF_TIE, event_ref="p", sides={},
        match_key="p", game_key="p",
        raw={"market": {"description": _GOOD_1H_WINNER_DESC}})
    assert first_half_winner_resolution_mismatch_flags(k, p) == []


def test_first_half_winner_flags_when_tie_strike_clause_missing():
    bad_secondary = _GOOD_1H_WINNER_SECONDARY.replace(
        "all team strikes resolve to No and the Tie strike resolves to Yes",
        "the market resolves per the official box score")
    k = NormalizedFirstHalfWinner(
        venue="kalshi", sport="nfl", game_date=None, away="a", home="b",
        outcome="b", event_ref="k", sides={}, match_key="k", game_key="k",
        raw=_kalshi_single_raw_with_primary(_GOOD_1H_WINNER_TEAM_PRIMARY,
                                            bad_secondary))
    p = NormalizedFirstHalfWinner(
        venue="polymarket_us", sport="nfl", game_date=None, away="a",
        home="b", outcome="b", event_ref="p", sides={}, match_key="p",
        game_key="p", raw={"market": {"description": _GOOD_1H_WINNER_DESC}})
    flags = first_half_winner_resolution_mismatch_flags(k, p)
    assert any("Tie strike" in f for f in flags)


def test_first_half_spread_template_match_is_silent():
    k = NormalizedFirstHalfSpread(
        venue="kalshi", sport="nfl", game_date=None, away="a", home="b",
        team="b", line=6.5, event_ref="k", sides={}, match_key="k",
        game_key="k",
        raw=_kalshi_single_raw_with_primary(_GOOD_1H_SPREAD_PRIMARY))
    p = NormalizedFirstHalfSpread(
        venue="polymarket_us", sport="nfl", game_date=None, away="a",
        home="b", team="b", line=6.5, event_ref="p", sides={},
        match_key="p", game_key="p",
        raw={"market": {"description": _GOOD_1H_SPREAD_DESC}})
    assert first_half_spread_resolution_mismatch_flags(k, p) == []


def test_first_half_spread_flags_when_payout_phrasing_changes():
    k = NormalizedFirstHalfSpread(
        venue="kalshi", sport="nfl", game_date=None, away="a", home="b",
        team="b", line=6.5, event_ref="k", sides={}, match_key="k",
        game_key="k",
        raw=_kalshi_single_raw_with_primary("some unrelated text"))
    p = NormalizedFirstHalfSpread(
        venue="polymarket_us", sport="nfl", game_date=None, away="a",
        home="b", team="b", line=6.5, event_ref="p", sides={},
        match_key="p", game_key="p",
        raw={"market": {"description": _GOOD_1H_SPREAD_DESC}})
    flags = first_half_spread_resolution_mismatch_flags(k, p)
    assert any("payout phrasing" in f for f in flags)


def test_first_half_team_total_template_match_is_silent():
    k = NormalizedFirstHalfTeamTotal(
        venue="kalshi", sport="nfl", game_date=None, away="a", home="b",
        team="b", line=10.5, event_ref="k", sides={}, match_key="k",
        game_key="k",
        raw=_kalshi_single_raw_with_primary(_GOOD_1H_TEAM_TOTAL_PRIMARY))
    p = NormalizedFirstHalfTeamTotal(
        venue="polymarket_us", sport="nfl", game_date=None, away="a",
        home="b", team="b", line=10.5, event_ref="p", sides={},
        match_key="p", game_key="p",
        raw={"market": {"description": _GOOD_1H_TEAM_TOTAL_DESC}})
    assert first_half_team_total_resolution_mismatch_flags(k, p) == []


def test_first_half_team_total_unreviewed_window_is_flagged_as_drift():
    # two days or two weeks both pass since 2026-10-24; anything else flags
    k = NormalizedFirstHalfTeamTotal(
        venue="kalshi", sport="nfl", game_date=None, away="a", home="b",
        team="b", line=10.5, event_ref="k", sides={}, match_key="k",
        game_key="k",
        raw=_kalshi_single_raw_with_primary(_GOOD_1H_TEAM_TOTAL_PRIMARY))
    wrong_desc = _GOOD_1H_TEAM_TOTAL_DESC.replace("two weeks", "three weeks")
    p = NormalizedFirstHalfTeamTotal(
        venue="polymarket_us", sport="nfl", game_date=None, away="a",
        home="b", team="b", line=10.5, event_ref="p", sides={},
        match_key="p", game_key="p",
        raw={"market": {"description": wrong_desc}})
    flags = first_half_team_total_resolution_mismatch_flags(k, p)
    assert any("replay window" in f for f in flags)


# --- 1st half combined total (added after correcting the original
# "no Polymarket US counterpart" conclusion) --------------------------

_GOOD_1H_TOTAL_PRIMARY = (
    "If Chicago and Carolina collectively score more than 16.5 points in "
    "the 1st half of the Chicago vs Carolina Pro Football game originally "
    "scheduled for Sep 13, 2026, then the market resolves to Yes.")
_GOOD_1H_TOTAL_DESC = (
    "This market will settle to Yes if Chicago Bears and Carolina "
    "Panthers combine for over 16.5 points in the first half of the "
    "Chicago Bears vs Carolina Panthers professional football game "
    "scheduled for Sep 13, 2026. If the game is delayed, postponed, or "
    "suspended and not rescheduled to a date within two weeks of the "
    "originally scheduled date, the market will settle to the last fair "
    "market price.")


def test_first_half_total_template_match_is_silent():
    k = NormalizedFirstHalfTotal(
        venue="kalshi", sport="nfl", game_date=None, away="a", home="b",
        line=16.5, event_ref="k", sides={}, match_key="k", game_key="k",
        raw=_kalshi_single_raw_with_primary(_GOOD_1H_TOTAL_PRIMARY))
    p = NormalizedFirstHalfTotal(
        venue="polymarket_us", sport="nfl", game_date=None, away="a",
        home="b", line=16.5, event_ref="p", sides={}, match_key="p",
        game_key="p", raw={"market": {"description": _GOOD_1H_TOTAL_DESC}})
    assert first_half_total_resolution_mismatch_flags(k, p) == []


def test_first_half_total_flags_when_payout_phrasing_changes():
    k = NormalizedFirstHalfTotal(
        venue="kalshi", sport="nfl", game_date=None, away="a", home="b",
        line=16.5, event_ref="k", sides={}, match_key="k", game_key="k",
        raw=_kalshi_single_raw_with_primary("some unrelated text"))
    p = NormalizedFirstHalfTotal(
        venue="polymarket_us", sport="nfl", game_date=None, away="a",
        home="b", line=16.5, event_ref="p", sides={}, match_key="p",
        game_key="p", raw={"market": {"description": _GOOD_1H_TOTAL_DESC}})
    flags = first_half_total_resolution_mismatch_flags(k, p)
    assert any("payout phrasing" in f for f in flags)


def test_first_half_team_total_two_day_window_now_passes():
    k = NormalizedFirstHalfTeamTotal(
        venue="kalshi", sport="nfl", game_date=None, away="a", home="b",
        team="b", line=10.5, event_ref="k", sides={}, match_key="k",
        game_key="k",
        raw=_kalshi_single_raw_with_primary(_GOOD_1H_TEAM_TOTAL_PRIMARY))
    p = NormalizedFirstHalfTeamTotal(
        venue="polymarket_us", sport="nfl", game_date=None, away="a",
        home="b", team="b", line=10.5, event_ref="p", sides={},
        match_key="p", game_key="p",
        raw={"market": {"description": _GOOD_1H_TEAM_TOTAL_DESC.replace("two weeks", "two days")}})
    assert first_half_team_total_resolution_mismatch_flags(k, p) == []
