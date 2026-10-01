"""
Resolution-rule drift check. The known Kalshi/Polymarket US tail-risk
divergence (replay window, cancel -> fair-price vs LFMP, tie) is expected
and NOT flagged; what must be flagged is rules text that no longer matches
the template that comparison was based on.
"""

import json
from pathlib import Path
from types import SimpleNamespace

from bot.mlb_resolution import resolution_mismatch_flags

FIXTURES = Path(__file__).parent / "fixtures"

_KALSHI_OK = {
    "markets": [{
        "rules_primary": "If San Francisco wins the San Diego vs San "
                         "Francisco professional baseball game...",
        "rules_secondary": "If this game is postponed or delayed, the market "
                           "will remain open and close after the rescheduled "
                           "game has finished (within two days). If the game "
                           "is cancelled or rescheduled to over two days "
                           "away, the market will resolve to a fair price.",
    }]
}
_POLY_OK = {
    "moneyline": {
        "description": "This market will settle to the winner of the San "
                       "Diego Padres vs San Francisco Giants MLB game. If "
                       "the game is delayed, postponed, or suspended and "
                       "not rescheduled to a date within two weeks of the "
                       "originally scheduled date, the market will settle "
                       "to the last fair market price. Outcome sourced "
                       "from MLB.",
    }
}


def g(raw):
    return SimpleNamespace(raw=raw)


def test_matching_templates_produce_no_flags():
    assert resolution_mismatch_flags(g(_KALSHI_OK), g(_POLY_OK)) == []


def test_real_fixture_text_matches_the_reviewed_template():
    kalshi = json.loads((FIXTURES / "kalshi_mlb_markets.json").read_text())
    poly = json.loads((FIXTURES / "polymarket_us_mlb_games.json").read_text())
    k_game = g({"markets": kalshi["markets"][:2]})
    p_game = g({"moneyline": poly[0]["moneyline"]})
    assert resolution_mismatch_flags(k_game, p_game) == []


def test_kalshi_rule_change_is_flagged():
    changed = {"markets": [{
        "rules_primary": "If SF wins ...",
        "rules_secondary": "If the game is cancelled the market resolves 50-50.",
    }]}
    flags = resolution_mismatch_flags(g(changed), g(_POLY_OK))
    assert len(flags) == 1
    assert "Kalshi resolution terms changed" in flags[0]


def test_polymarket_rule_change_is_flagged():
    changed = {"moneyline": {"description": "If the game is postponed or "
                             "canceled, this market resolves 50-50."}}
    flags = resolution_mismatch_flags(g(_KALSHI_OK), g(changed))
    assert len(flags) == 1
    assert "Polymarket US resolution terms changed" in flags[0]


def test_missing_text_is_flagged_on_both_sides():
    flags = resolution_mismatch_flags(g({}), g({}))
    assert len(flags) == 2
    assert all("missing" in f for f in flags)


# ==========================================================================
# totals (over/under) — added 2026-09-11, reviewed against Kalshi's OFFICIAL
# BASEBALLTOTALS contract terms PDF (not just per-market API text — see the
# module docstring note above total_resolution_mismatch_flags for why).
# ==========================================================================

from bot.mlb_resolution import total_resolution_mismatch_flags  # noqa: E402

_KALSHI_TOTAL_OK = {"market": {
    "rules_primary": "If Pittsburgh and Chicago C collectively score more "
                     "8.5 runs in the Pittsburgh vs Chicago C professional "
                     "baseball game originally scheduled for Sep 11, 2026 "
                     "at 2:20 PM EDT, then the market resolves to Yes.",
    "rules_secondary": "Kalshi is not affiliated...",
}}
_POLY_TOTAL_OK = {"market": {
    "description": "This market will settle to Yes if the Pittsburgh "
                   "Pirates and Chicago Cubs combine for over 8.5 runs in "
                   "the Pittsburgh Pirates vs Chicago Cubs MLB game "
                   "scheduled for 2026-09-11 at 2:20PM ET. If the game is "
                   "delayed, postponed, or suspended and not rescheduled "
                   "to a date within two weeks of the originally scheduled "
                   "date, the market will settle to the last fair market "
                   "price. Outcome sourced from MLB.",
}}


def test_total_matching_templates_produce_no_flags():
    assert total_resolution_mismatch_flags(g(_KALSHI_TOTAL_OK), g(_POLY_TOTAL_OK)) == []


def test_total_kalshi_payout_phrasing_change_is_flagged():
    changed = {"market": {"rules_primary": "If the total is weird now",
                          "rules_secondary": ""}}
    flags = total_resolution_mismatch_flags(g(changed), g(_POLY_TOTAL_OK))
    assert len(flags) == 1
    assert "Kalshi total payout phrasing changed" in flags[0]


def test_total_polymarket_rule_change_is_flagged():
    changed = {"market": {"description": "This market resolves 50-50 if "
                          "postponed, no matter what."}}
    flags = total_resolution_mismatch_flags(g(_KALSHI_TOTAL_OK), g(changed))
    assert len(flags) == 1
    assert "Polymarket US total resolution terms changed" in flags[0]


def test_total_missing_text_is_flagged_on_both_sides():
    flags = total_resolution_mismatch_flags(g({}), g({}))
    assert len(flags) == 2
    assert all("missing" in f for f in flags)


# ==========================================================================
# spread (run line) — added 2026-09-11, reviewed against Kalshi's OFFICIAL
# BASEBALLSPREAD contract terms PDF (same 48h/fair-price template as
# moneyline and totals — see the module note above spread_resolution_
# mismatch_flags in bot/mlb_resolution.py).
# ==========================================================================

from bot.mlb_resolution import spread_resolution_mismatch_flags  # noqa: E402

_KALSHI_SPREAD_OK = {"market": {
    "rules_primary": "If Pittsburgh wins by more than 3.5 runs in the "
                     "Pittsburgh vs Chicago C professional baseball game "
                     "originally scheduled for Sep 11, 2026 at 2:20 PM EDT, "
                     "then the market resolves to Yes.",
    "rules_secondary": "Kalshi is not affiliated...",
}}
_POLY_SPREAD_OK = {"market": {
    "description": "This market will settle to Yes if the Arizona "
                   "Diamondbacks win by more than 2.5 runs in the Arizona "
                   "Diamondbacks vs Texas Rangers MLB game scheduled for "
                   "2026-09-11 at 9:40PM ET. If the game is delayed, "
                   "postponed, or suspended and not rescheduled to a date "
                   "within two weeks of the originally scheduled date, the "
                   "market will settle to the last fair market price. "
                   "Outcome sourced from MLB.",
}}


def test_spread_matching_templates_produce_no_flags():
    assert spread_resolution_mismatch_flags(g(_KALSHI_SPREAD_OK), g(_POLY_SPREAD_OK)) == []


def test_spread_kalshi_payout_phrasing_change_is_flagged():
    changed = {"market": {"rules_primary": "If the spread is weird now",
                          "rules_secondary": ""}}
    flags = spread_resolution_mismatch_flags(g(changed), g(_POLY_SPREAD_OK))
    assert len(flags) == 1
    assert "Kalshi spread payout phrasing changed" in flags[0]


def test_spread_polymarket_rule_change_is_flagged():
    changed = {"market": {"description": "This market resolves 50-50 if "
                          "postponed, no matter what."}}
    flags = spread_resolution_mismatch_flags(g(_KALSHI_SPREAD_OK), g(changed))
    assert len(flags) == 1
    assert "Polymarket US spread resolution terms changed" in flags[0]


def test_spread_missing_text_is_flagged_on_both_sides():
    flags = spread_resolution_mismatch_flags(g({}), g({}))
    assert len(flags) == 2
    assert all("missing" in f for f in flags)


# ==========================================================================
# first 5 innings (F5) — added 2026-09-11, reviewed against the SAME
# official contract-terms PDFs as the full game (confirmed live: F5's own
# `contract_url` fields point at the identical PDFs). F5 winner's check
# branches on outcome (TIE vs a specific team) - tested both ways below,
# since the expected wording genuinely differs (see bot/mlb_resolution.py).
# ==========================================================================

from bot.mlb_ingest import TIE  # noqa: E402
from bot.mlb_resolution import (  # noqa: E402
    f5_spread_resolution_mismatch_flags, f5_total_resolution_mismatch_flags,
    f5_winner_resolution_mismatch_flags,
)


def f5win(raw, outcome):
    return SimpleNamespace(raw=raw, outcome=outcome)


_KALSHI_F5WIN_TEAM_OK = {"market": {
    "rules_primary": "If Pittsburgh wins the first 5 innings of the "
                     "Pittsburgh vs Chicago C professional baseball game "
                     "originally scheduled for Sep 11, 2026 at 2:20 PM "
                     "EDT, then the market resolves to Yes.",
    "rules_secondary": "This market refers to the first 5 innings of the "
                       "game. If the score at the end of the first 5 "
                       'innings is tied, the "Tie" strike will resolve to '
                       "Yes and all team strikes will resolve to No. If "
                       "this game is postponed or delayed, the market "
                       "will remain open and close after the rescheduled "
                       "game has finished (within two days).",
}}
_KALSHI_F5WIN_TIE_OK = {"market": {
    "rules_primary": "If Pittsburgh and Chicago C tie in the first 5 "
                     "innings of the Pittsburgh vs Chicago C professional "
                     "baseball game originally scheduled for Sep 11, 2026 "
                     "at 2:20 PM EDT, then the market resolves to Yes.",
    "rules_secondary": _KALSHI_F5WIN_TEAM_OK["market"]["rules_secondary"],
}}
_POLY_F5WIN_TEAM_OK = {"market": {
    "description": "This market will settle to Yes if the Pittsburgh "
                   "Pirates lead after the first 5 innings in the "
                   "Pittsburgh Pirates vs Chicago Cubs MLB game scheduled "
                   "for 2026-09-11 at 2:20PM ET. If the score is tied at "
                   "the end of the first 5 innings, this market will "
                   "settle to No. If the game is delayed, postponed, or "
                   "suspended before the first 5 innings are completed "
                   "and not rescheduled to a date within two weeks of the "
                   "originally scheduled date, the market will settle to "
                   "the last fair market price. Outcome sourced from MLB.",
}}
_POLY_F5WIN_TIE_OK = {"market": {
    "description": "This market will settle to Yes if the score is tied "
                   "after the first 5 innings in the Pittsburgh Pirates "
                   "vs Chicago Cubs MLB game scheduled for 2026-09-11 at "
                   "2:20PM ET. If the game is delayed, postponed, or "
                   "suspended before the first 5 innings are completed "
                   "and not rescheduled to a date within two weeks of the "
                   "originally scheduled date, the market will settle to "
                   "the last fair market price. Outcome sourced from MLB.",
}}


def test_f5_winner_team_matching_templates_produce_no_flags():
    flags = f5_winner_resolution_mismatch_flags(
        f5win(_KALSHI_F5WIN_TEAM_OK, "PIT"), f5win(_POLY_F5WIN_TEAM_OK, "PIT"))
    assert flags == []


def test_f5_winner_tie_matching_templates_produce_no_flags():
    flags = f5_winner_resolution_mismatch_flags(
        f5win(_KALSHI_F5WIN_TIE_OK, TIE), f5win(_POLY_F5WIN_TIE_OK, TIE))
    assert flags == []


def test_f5_winner_team_text_missing_the_tie_clause_is_flagged():
    # a team-outcome market MUST restate the tie -> No handling; if that
    # clause vanished from Kalshi's text, the reviewed equivalence may no
    # longer hold
    changed = {"market": {
        "rules_primary": _KALSHI_F5WIN_TEAM_OK["market"]["rules_primary"],
        "rules_secondary": "If this game is postponed, market resolves "
                           "within two days.",
    }}
    flags = f5_winner_resolution_mismatch_flags(
        f5win(changed, "PIT"), f5win(_POLY_F5WIN_TEAM_OK, "PIT"))
    assert len(flags) == 1
    assert "Kalshi F5 winner payout phrasing changed" in flags[0]
    assert "tie resolves the Tie strike" in flags[0]


def test_f5_winner_poly_rule_change_is_flagged():
    changed = {"market": {"description": "This market resolves 50-50 if "
                          "postponed, no matter what."}}
    flags = f5_winner_resolution_mismatch_flags(
        f5win(_KALSHI_F5WIN_TEAM_OK, "PIT"), f5win(changed, "PIT"))
    assert len(flags) == 1
    assert "Polymarket US F5 winner resolution terms changed" in flags[0]


def test_f5_winner_missing_text_is_flagged_on_both_sides():
    flags = f5_winner_resolution_mismatch_flags(f5win({}, "PIT"), f5win({}, "PIT"))
    assert len(flags) == 2
    assert all("missing" in f for f in flags)


_KALSHI_F5TOTAL_OK = {"market": {
    "rules_primary": "If Pittsburgh and Chicago C collectively score more "
                     "than 2.5 runs in the first 5 innings of the "
                     "Pittsburgh vs Chicago C professional baseball game "
                     "originally scheduled for Sep 11, 2026 at 2:20 PM "
                     "EDT, then the market resolves to Yes.",
    "rules_secondary": "If this game is postponed or delayed, the market "
                       "will remain open and close after the rescheduled "
                       "game has finished (within two days).",
}}
_POLY_F5TOTAL_OK = {"market": {
    "description": "This market will settle to Yes if the Pittsburgh "
                   "Pirates and Chicago Cubs combine for over 2.5 runs in "
                   "the first 5 innings in the Pittsburgh Pirates vs "
                   "Chicago Cubs MLB game scheduled for 2026-09-11 at "
                   "2:20PM ET. If the game is delayed, postponed, or "
                   "suspended before the first 5 innings are completed "
                   "and not rescheduled to a date within two weeks of the "
                   "originally scheduled date, the market will settle to "
                   "the last fair market price. Outcome sourced from MLB.",
}}


def test_f5_total_matching_templates_produce_no_flags():
    assert f5_total_resolution_mismatch_flags(g(_KALSHI_F5TOTAL_OK), g(_POLY_F5TOTAL_OK)) == []


def test_f5_total_kalshi_phrasing_change_is_flagged():
    changed = {"market": {"rules_primary": "If the F5 total is weird now",
                          "rules_secondary": ""}}
    flags = f5_total_resolution_mismatch_flags(g(changed), g(_POLY_F5TOTAL_OK))
    assert len(flags) == 1
    assert "Kalshi F5 total payout phrasing changed" in flags[0]


def test_f5_total_missing_text_is_flagged_on_both_sides():
    flags = f5_total_resolution_mismatch_flags(g({}), g({}))
    assert len(flags) == 2
    assert all("missing" in f for f in flags)


_KALSHI_F5SPREAD_OK = {"market": {
    "rules_primary": "If Pittsburgh wins by more than 1.5 runs in the "
                     "first 5 innings of the Pittsburgh vs Chicago C "
                     "professional baseball game originally scheduled for "
                     "Sep 11, 2026 at 2:20 PM EDT, then the market "
                     "resolves to Yes.",
    "rules_secondary": "If this game is postponed or delayed, the market "
                       "will remain open and close after the rescheduled "
                       "game has finished (within two days).",
}}
_POLY_F5SPREAD_OK = {"market": {
    "description": "This market will settle to Yes if the Pittsburgh "
                   "Pirates lead by more than 1.5 runs at the end of the "
                   "first 5 innings in the Pittsburgh Pirates vs Chicago "
                   "Cubs MLB game scheduled for 2026-09-11 at 2:20PM ET. "
                   "If the game is delayed, postponed, or suspended "
                   "before the first 5 innings are completed and not "
                   "rescheduled to a date within two weeks of the "
                   "originally scheduled date, the market will settle to "
                   "the last fair market price. Outcome sourced from MLB.",
}}


def test_f5_spread_matching_templates_produce_no_flags():
    assert f5_spread_resolution_mismatch_flags(g(_KALSHI_F5SPREAD_OK), g(_POLY_F5SPREAD_OK)) == []


def test_f5_spread_kalshi_phrasing_change_is_flagged():
    changed = {"market": {"rules_primary": "If the F5 spread is weird now",
                          "rules_secondary": ""}}
    flags = f5_spread_resolution_mismatch_flags(g(changed), g(_POLY_F5SPREAD_OK))
    assert len(flags) == 1
    assert "Kalshi F5 spread payout phrasing changed" in flags[0]


def test_f5_spread_missing_text_is_flagged_on_both_sides():
    flags = f5_spread_resolution_mismatch_flags(g({}), g({}))
    assert len(flags) == 2
    assert all("missing" in f for f in flags)


# ==========================================================================
# team total (one team's own runs) and extra innings — added 2026-09-12,
# reviewed against Kalshi's official contract terms (BASEBALLENTITYSTAT /
# MLBEXTRAINNINGS). Extra innings is the one case in this whole project
# where Polymarket US's replay window genuinely differs from its usual
# "two weeks" - confirmed live it says "two days" for this market
# specifically - so its expected template checks for that, not the usual
# phrase every other _POLY_*_EXPECTED dict in mlb_resolution.py uses.
# ==========================================================================

from bot.mlb_resolution import (  # noqa: E402
    extras_resolution_mismatch_flags, team_total_resolution_mismatch_flags,
)

_KALSHI_TEAM_TOTAL_OK = {"market": {
    "rules_primary": "If Milwaukee scores 8+ runs in the Cincinnati vs "
                     "Milwaukee professional baseball game originally "
                     "scheduled for Sep 12, 2026 at 7:10 PM EDT, then the "
                     "market resolves to Yes.",
    "rules_secondary": "Kalshi is not affiliated...",
}}
_POLY_TEAM_TOTAL_OK = {"market": {
    "description": "This market will settle to Yes if the Milwaukee "
                   "Brewers score over 7.5 runs in the Milwaukee Brewers "
                   "vs Cincinnati Reds MLB game scheduled for 2026-09-12. "
                   "If the game is delayed, postponed, or suspended and "
                   "not rescheduled to a date within two weeks of the "
                   "originally scheduled date, the market will settle to "
                   "the last fair market price. Outcome sourced from MLB.",
}}


def test_team_total_matching_templates_produce_no_flags():
    assert team_total_resolution_mismatch_flags(g(_KALSHI_TEAM_TOTAL_OK), g(_POLY_TEAM_TOTAL_OK)) == []


def test_team_total_kalshi_phrasing_change_is_flagged():
    changed = {"market": {"rules_primary": "If the team total is weird now",
                          "rules_secondary": ""}}
    flags = team_total_resolution_mismatch_flags(g(changed), g(_POLY_TEAM_TOTAL_OK))
    assert len(flags) == 1
    assert "Kalshi team total payout phrasing changed" in flags[0]


def test_team_total_missing_text_is_flagged_on_both_sides():
    flags = team_total_resolution_mismatch_flags(g({}), g({}))
    assert len(flags) == 2
    assert all("missing" in f for f in flags)


_KALSHI_EXTRAS_OK = {"market": {
    "rules_primary": "If at least 1 extra inning is played in the "
                     "Pittsburgh vs Chicago C professional baseball game "
                     "originally scheduled for Sep 12, 2026 at 2:20 PM "
                     "EDT, then the market resolves to Yes.",
    "rules_secondary": "Kalshi is not affiliated...",
}}
_POLY_EXTRAS_OK = {"market": {
    "description": "This market will settle to Yes if the Pittsburgh "
                   "Pirates vs Chicago Cubs MLB game scheduled for "
                   "2026-09-12 at 2:20PM ET goes to extra innings. If the "
                   "game is delayed, postponed, or suspended and not "
                   "rescheduled to a date within two days of the "
                   "originally scheduled date, the market will settle to "
                   "the last fair market price. Outcome sourced from MLB.",
}}


def test_extras_matching_templates_produce_no_flags():
    assert extras_resolution_mismatch_flags(g(_KALSHI_EXTRAS_OK), g(_POLY_EXTRAS_OK)) == []


def test_extras_kalshi_phrasing_change_is_flagged():
    changed = {"market": {"rules_primary": "If the game is weird now",
                          "rules_secondary": ""}}
    flags = extras_resolution_mismatch_flags(g(changed), g(_POLY_EXTRAS_OK))
    assert len(flags) == 1
    assert "Kalshi extras payout phrasing changed" in flags[0]


def test_extras_poly_two_week_window_is_flagged_as_drift():
    # extras is the one case where PM's usual "two weeks" would actually be
    # WRONG - confirm the reviewed template catches the more common phrase
    # showing up here instead of the real "two days"
    changed = {"market": {
        "description": _POLY_EXTRAS_OK["market"]["description"].replace(
            "two days", "two weeks"),
    }}
    flags = extras_resolution_mismatch_flags(g(_KALSHI_EXTRAS_OK), g(changed))
    assert len(flags) == 1
    assert "Polymarket US extras resolution terms changed" in flags[0]


def test_extras_missing_text_is_flagged_on_both_sides():
    flags = extras_resolution_mismatch_flags(g({}), g({}))
    assert len(flags) == 2
    assert all("missing" in f for f in flags)
