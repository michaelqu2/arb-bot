"""
CFB resolution-rule drift tests — the CFB analogue of test_mlb_resolution.py.

Confirms the reviewed templates pass silently, drift gets flagged, and
(the case that matters most here) overtime's "two days" replay window is
NOT confused with every other family's "two weeks" - a market that
mistakenly showed "two weeks" on overtime should be flagged as drift.
"""

from bot.cfb_ingest import (NormalizedGame, NormalizedTotal, NormalizedSpread,
                            NormalizedTeamTotal, NormalizedOvertime)
from bot.cfb_resolution import (
    resolution_mismatch_flags, total_resolution_mismatch_flags,
    spread_resolution_mismatch_flags, team_total_resolution_mismatch_flags,
    overtime_resolution_mismatch_flags,
)

_GOOD_SECONDARY = (
    "If the game is postponed but begins within 48 hours of its "
    "originally scheduled start time, the market will remain open and "
    "resolve based on the official final result. If the game is "
    "cancelled or not started within 48 hours of its originally "
    "scheduled start, the market will resolve to a fair price.")

_GOOD_WINNER_DESC = (
    "This market will settle to the winner of the X vs Y College Football "
    "game scheduled for Sep 12, 2026. If a tied final score is reported "
    "and no official winner is declared, this market will not resolve "
    "automatically. If the game is delayed, postponed, or suspended and "
    "not rescheduled to a date within two weeks of the originally "
    "scheduled date, the market will settle to the last fair market "
    "price. Outcome sourced from the relevant governing body.")

_GOOD_TOTAL_DESC = (
    "This market will settle to Yes if X and Y combine for over 57.5 "
    "points in the X vs Y College Football game scheduled for Sep 12, "
    "2026. If the game is delayed, postponed, or suspended and not "
    "rescheduled to a date within two weeks of the originally scheduled "
    "date, the market will settle to the last fair market price.")

_GOOD_SPREAD_DESC = (
    "This market will settle to Yes if Boilermakers covers a -7.5 point "
    "spread in the Boilermakers vs Demon Deacons College Football game scheduled "
    "for Sep 12, 2026. If the game is delayed, postponed, or suspended "
    "and not rescheduled to a date within two weeks of the originally "
    "scheduled date, the market will settle to the last fair market "
    "price.")

_GOOD_TEAM_TOTAL_DESC = (
    "Team Point Total settles Over if Purdue scores more than 17.5 "
    "points in the full game of Wake Forest vs Purdue College Football "
    "game scheduled for Sep 12, 2026. If the game is delayed, postponed, "
    "or suspended before this market is determined and is not resumed or "
    "rescheduled within two weeks of the originally scheduled date, it "
    "will be flagged for manual last-fair-market-price settlement.")

_GOOD_OVERTIME_DESC = (
    "Overtime? settles Yes if overtime is played in the Wake Forest vs "
    "Purdue College Football game scheduled for Sep 12, 2026. If the "
    "game is delayed, postponed, or suspended before this market is "
    "determined and is not resumed or rescheduled within two days of the "
    "originally scheduled date, it will be flagged for manual "
    "last-fair-market-price settlement.")


def _kalshi_raw(secondary=_GOOD_SECONDARY):
    return {"markets": [{"rules_primary": "x", "rules_secondary": secondary}]}


def _kalshi_single_raw(secondary=_GOOD_SECONDARY):
    return {"market": {"rules_primary": "x", "rules_secondary": secondary}}


def test_game_template_match_is_silent():
    k = NormalizedGame(venue="kalshi", sport="cfb", game_date=None, away="a",
                       home="b", event_ref="k", sides={}, match_key="k",
                       game_key="k", raw=_kalshi_raw())
    p = NormalizedGame(venue="polymarket_us", sport="cfb", game_date=None,
                       away="a", home="b", event_ref="p", sides={}, match_key="p",
                       game_key="p", raw={"moneyline": {"description": _GOOD_WINNER_DESC}})
    assert resolution_mismatch_flags(k, p) == []


def test_game_flags_kalshi_drift():
    k = NormalizedGame(venue="kalshi", sport="cfb", game_date=None, away="a",
                       home="b", event_ref="k", sides={}, match_key="k",
                       game_key="k", raw=_kalshi_raw("a totally different template"))
    p = NormalizedGame(venue="polymarket_us", sport="cfb", game_date=None,
                       away="a", home="b", event_ref="p", sides={}, match_key="p",
                       game_key="p", raw={"moneyline": {"description": _GOOD_WINNER_DESC}})
    flags = resolution_mismatch_flags(k, p)
    assert flags and "Kalshi" in flags[0]


def test_game_flags_poly_missing_replay_window():
    k = NormalizedGame(venue="kalshi", sport="cfb", game_date=None, away="a",
                       home="b", event_ref="k", sides={}, match_key="k",
                       game_key="k", raw=_kalshi_raw())
    p = NormalizedGame(venue="polymarket_us", sport="cfb", game_date=None,
                       away="a", home="b", event_ref="p", sides={}, match_key="p",
                       game_key="p", raw={"moneyline": {"description":
                       _GOOD_WINNER_DESC.replace("two weeks", "three weeks")}})
    flags = resolution_mismatch_flags(k, p)
    assert any("Polymarket" in f for f in flags)


def test_total_template_match_is_silent():
    k = NormalizedTotal(venue="kalshi", sport="cfb", game_date=None, away="a",
                        home="b", line=57.5, event_ref="k", sides={},
                        match_key="k", game_key="k", raw=_kalshi_single_raw())
    p = NormalizedTotal(venue="polymarket_us", sport="cfb", game_date=None,
                        away="a", home="b", line=57.5, event_ref="p", sides={},
                        match_key="p", game_key="p",
                        raw={"market": {"description": _GOOD_TOTAL_DESC}})
    assert total_resolution_mismatch_flags(k, p) == []


def test_spread_template_match_is_silent():
    k = NormalizedSpread(venue="kalshi", sport="cfb", game_date=None, away="a",
                         home="b", team="b", line=7.5, event_ref="k", sides={},
                         match_key="k", game_key="k", raw=_kalshi_single_raw())
    p = NormalizedSpread(venue="polymarket_us", sport="cfb", game_date=None,
                         away="a", home="b", team="b", line=7.5, event_ref="p",
                         sides={}, match_key="p", game_key="p",
                         raw={"market": {"description": _GOOD_SPREAD_DESC}})
    assert spread_resolution_mismatch_flags(k, p) == []


def test_team_total_template_match_is_silent():
    k = NormalizedTeamTotal(venue="kalshi", sport="cfb", game_date=None,
                            away="a", home="b", team="b", line=17.5,
                            event_ref="k", sides={}, match_key="k",
                            game_key="k", raw=_kalshi_single_raw())
    p = NormalizedTeamTotal(venue="polymarket_us", sport="cfb", game_date=None,
                            away="a", home="b", team="b", line=17.5,
                            event_ref="p", sides={}, match_key="p", game_key="p",
                            raw={"market": {"description": _GOOD_TEAM_TOTAL_DESC}})
    assert team_total_resolution_mismatch_flags(k, p) == []


def test_overtime_template_match_is_silent():
    k = NormalizedOvertime(venue="kalshi", sport="cfb", game_date=None,
                           away="a", home="b", line=0.5, event_ref="k",
                           sides={}, match_key="k", game_key="k",
                           raw=_kalshi_single_raw())
    p = NormalizedOvertime(venue="polymarket_us", sport="cfb", game_date=None,
                           away="a", home="b", line=0.5, event_ref="p",
                           sides={}, match_key="p", game_key="p",
                           raw={"market": {"description": _GOOD_OVERTIME_DESC}})
    assert overtime_resolution_mismatch_flags(k, p) == []


def test_overtime_two_week_window_is_flagged_as_drift():
    """The one that matters most: overtime is expected to say "two days",
    not the "two weeks" every other CFB family here uses. If "two weeks"
    ever shows up on this specific market, that's drift, not normal."""
    k = NormalizedOvertime(venue="kalshi", sport="cfb", game_date=None,
                           away="a", home="b", line=0.5, event_ref="k",
                           sides={}, match_key="k", game_key="k",
                           raw=_kalshi_single_raw())
    wrong_desc = _GOOD_OVERTIME_DESC.replace("two days", "two weeks")
    p = NormalizedOvertime(venue="polymarket_us", sport="cfb", game_date=None,
                           away="a", home="b", line=0.5, event_ref="p",
                           sides={}, match_key="p", game_key="p",
                           raw={"market": {"description": wrong_desc}})
    flags = overtime_resolution_mismatch_flags(k, p)
    assert any("2-day replay window" in f for f in flags)


def test_overtime_hyphenated_lfmp_is_accepted():
    """Confirmed live: team_total/overtime hyphenate "last-fair-market-
    price"; winner/spread/total space it. Both forms must pass."""
    k = NormalizedOvertime(venue="kalshi", sport="cfb", game_date=None,
                           away="a", home="b", line=0.5, event_ref="k",
                           sides={}, match_key="k", game_key="k",
                           raw=_kalshi_single_raw())
    p = NormalizedOvertime(venue="polymarket_us", sport="cfb", game_date=None,
                           away="a", home="b", line=0.5, event_ref="p",
                           sides={}, match_key="p", game_key="p",
                           raw={"market": {"description": _GOOD_OVERTIME_DESC}})
    assert "last-fair-market-price" in _GOOD_OVERTIME_DESC
    assert overtime_resolution_mismatch_flags(k, p) == []


def test_missing_rules_text_is_flagged_not_silently_skipped():
    k = NormalizedGame(venue="kalshi", sport="cfb", game_date=None, away="a",
                       home="b", event_ref="k", sides={}, match_key="k",
                       game_key="k", raw={"markets": []})
    p = NormalizedGame(venue="polymarket_us", sport="cfb", game_date=None,
                       away="a", home="b", event_ref="p", sides={}, match_key="p",
                       game_key="p", raw={})
    flags = resolution_mismatch_flags(k, p)
    assert any("missing" in f for f in flags)
