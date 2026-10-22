"""
Adversarial tests for bot/tennis_resolution.py — the drift-detection
checks only (match winner's retirement-mismatch finding itself is a
structural, permanent fact documented in the module, not a per-match
condition a test can meaningfully assert on).
"""

from bot.tennis_ingest import NormalizedMatch, NormalizedTotal, Side
from bot.tennis_resolution import match_resolution_flags, total_resolution_flags

_GOOD_KALSHI_MATCH_SECONDARY = (
    "The following market refers to the match after a ball has been played. "
    "If the match does not occur (signaled by a ball being played) due to a "
    "player injury, walkover, forfeiture, or any other cancellation (all "
    "before the match starts), the market will resolve to a fair price in "
    "accordance with the rules. If this match is postponed or delayed, the "
    "market will remain open and close after the rescheduled match has "
    "finished (within two weeks).")

_GOOD_POLY_MATCH_DESC = (
    "This market will settle to the winner of the match. If the match does "
    "not begin due to a walkover, forfeit, injury, or any other "
    "cancellation prior to the first point being played, the market will "
    "settle to fair market price. If a player retires during the match, "
    "the opponent will be recorded as the winner. Outcome sourced from WTA.")


def _match(venue, raw):
    return NormalizedMatch(venue=venue, sport="tennis", tour="wta",
                           match_date=None, player_a="a", player_b="b",
                           event_ref="r", sides={}, match_key="k", game_key="k",
                           raw=raw)


def test_match_template_match_is_silent():
    k = _match("kalshi", {"markets": [{"rules_primary": "x",
                                       "rules_secondary": _GOOD_KALSHI_MATCH_SECONDARY}]})
    p = _match("polymarket_us", {"market": {"description": _GOOD_POLY_MATCH_DESC}})
    assert match_resolution_flags(k, p) == []


def test_match_flags_when_polymarket_drops_the_retirement_clause():
    """If Polymarket US's retirement clause ever disappears, that's itself
    worth knowing immediately (it might mean the mismatch this project
    found got fixed, or the rule changed some other way)."""
    bad_desc = _GOOD_POLY_MATCH_DESC.replace(
        "If a player retires during the match, the opponent will be "
        "recorded as the winner. ", "")
    k = _match("kalshi", {"markets": [{"rules_primary": "x",
                                       "rules_secondary": _GOOD_KALSHI_MATCH_SECONDARY}]})
    p = _match("polymarket_us", {"market": {"description": bad_desc}})
    flags = match_resolution_flags(k, p)
    assert any("opponent wins" in f for f in flags)


def test_match_flags_when_kalshi_drops_the_two_week_window():
    bad_secondary = _GOOD_KALSHI_MATCH_SECONDARY.replace("within two weeks", "")
    k = _match("kalshi", {"markets": [{"rules_primary": "x",
                                       "rules_secondary": bad_secondary}]})
    p = _match("polymarket_us", {"market": {"description": _GOOD_POLY_MATCH_DESC}})
    flags = match_resolution_flags(k, p)
    assert any("two-week" in f for f in flags)


# Polymarket's real match-winner text from 2026-10-21 on.
_NEW_POLY_MATCH_DESC = (
    "This market will settle to the winner of the Alexander Ritschard vs Raul "
    "Brancaccio ATP match scheduled for October 21, 2026 at 5:00AM ET (as of "
    "the listing of the event's first instrument). If the match does not "
    "begin due to a walkover, withdrawal, or cancellation, the market will "
    "settle to the last fair market price. If a player retires or is "
    "disqualified during the match, the market will settle to the official "
    "winner of the match. If the match is delayed, postponed, suspended or "
    "otherwise rescheduled to a date and time not within two days of the "
    "originally scheduled date and time, the market will settle to the last "
    "fair market price. Outcome sourced from ATP.")


def test_reworded_retirement_rule_is_accepted_but_the_two_day_window_is_flagged():
    k = _match("kalshi", {"markets": [{"rules_primary": "x",
                                       "rules_secondary": _GOOD_KALSHI_MATCH_SECONDARY}]})
    p = _match("polymarket_us", {"market": {"description": _NEW_POLY_MATCH_DESC}})
    flags = match_resolution_flags(k, p)
    assert not any("opponent wins" in f for f in flags)
    assert len(flags) == 1 and "2+ days" in flags[0]


_GOOD_POLY_TOTAL_DESC = (
    "This market will settle to Yes if over 47.5 games are played. If the "
    "match does not begin due to a walkover, withdrawal, or cancellation, "
    "the market will settle to the last fair market price. If a player "
    "retires during the match and the market can be unconditionally "
    "settled based on play already completed, the market will settle "
    "accordingly; otherwise the market will settle to the last fair "
    "market price. Outcome sourced from ATP.")

_GOOD_KALSHI_TOTAL_TEXT = (
    "If the number of completed games in the full match is above 47.5... "
    "If the match is cancelled after the beginning of the first set, all "
    "markets that are not able to be already settled will resolve to the "
    "last fair price as determined at the sole discretion of the Exchange.")


def _total(venue, raw):
    return NormalizedTotal(venue=venue, sport="tennis", tour="atp", unit="games",
                           match_date=None, player_a="a", player_b="b", line=47.5,
                           event_ref="r", sides={}, match_key="k", game_key="k", raw=raw)


def test_total_template_match_is_silent():
    k = _total("kalshi", {"market": {"rules_primary": _GOOD_KALSHI_TOTAL_TEXT,
                                     "rules_secondary": ""}})
    p = _total("polymarket_us", {"market": {"description": _GOOD_POLY_TOTAL_DESC}})
    assert total_resolution_flags(k, p) == []


def test_total_flags_when_the_unconditional_clause_disappears():
    bad_desc = _GOOD_POLY_TOTAL_DESC.replace(
        "and the market can be unconditionally settled based on play "
        "already completed, the market will settle accordingly; otherwise "
        "the market will settle to the last fair market price", "")
    k = _total("kalshi", {"market": {"rules_primary": _GOOD_KALSHI_TOTAL_TEXT,
                                     "rules_secondary": ""}})
    p = _total("polymarket_us", {"market": {"description": bad_desc}})
    flags = total_resolution_flags(k, p)
    assert any("settles definitively" in f for f in flags)
