"""
Resolution-rule comparison for NFL markets — the NFL analogue of
cfb_resolution.py, added 2026-09-13.

Reviewed against LIVE rules text on both platforms plus the official
Kalshi contract-terms PDFs (FOOTBALLGAMEWIN/SPREAD/TOTALS/ENTITYSTAT -
the SAME PDFs already reviewed for CFB, since Kalshi shares one football
rulebook across both sports; NFLOVERTIME.pdf is genuinely new and was
read separately), 2026-09-13:

------------------------------------------------------------------------
                     Kalshi (KXNFL*)              Polymarket US
------------------------------------------------------------------------
 a team wins/covers   that side pays $1            same
 GAME ENDS IN A TIE   $0.50 to EACH team           $0.50 (same convention)
 overtime             included                     included
 postponed, replayed  stays open, resolves on      stays open, resolves on
   soon (48h)           the replayed game            the replayed game
                        (within 48 HOURS)            (within TWO DAYS - the
                                                      SAME window, unlike
                                                      MLB/CFB's usual 2-day-
                                                      vs-2-week divergence)
 postponed past that   resolves to a fair price    settles at "last fair
   window / cancelled                                market price" (LFMP)
------------------------------------------------------------------------

**Genuinely new resolution wrinkle, confirmed live, that neither MLB nor
CFB has**: an NFL regular-season game CAN end in a tie (one overtime
period, still tied). BOTH venues settle it identically: Kalshi's
KXNFLGAME rules_secondary explicitly says "If the game ends in a tie, the
market will resolve to $0.50 for each team"; Polymarket US's moneyline
description says "If the game ends in a tie, the market will settle to
$0.50." Same convention, confirmed by reading both live, not assumed
from precedent. The arb math is unaffected either way (0.50 + 0.50 =
1.00, the same total payout as a normal win/loss), so this doesn't need
special handling in cfb_ingest.py-style matching code - only this
resolution check needs to verify the tie-handling clause is still there,
the same way it verifies the postponement clause hasn't drifted.

**Better replay-window alignment than MLB/CFB**: every NFL family here
uses "within two days" / "within 48 hours" on BOTH venues - unlike MLB
(2 days vs 2 weeks) and CFB (2 days vs 2 weeks, except overtime). This
was confirmed for ALL FIVE families' Polymarket US descriptions, not
assumed from the moneyline case alone.

**Same LIMITATION as MLB/CFB's spread/total/team_total**: Kalshi's live
`rules_secondary` for KXNFLSPREAD/KXNFLTOTAL/KXNFLTEAMTOTAL doesn't
restate the postponement clause (only the generic disclaimer) - only
KXNFLGAME and KXNFLOT do, live-verified. The official PDFs fill that gap
for the other three (confirmed to use the same 48h/fair-price template),
but a live drift in Kalshi's postponement POLICY for those three families
specifically wouldn't be caught by the live check below the way it would
for game/overtime - only a manual PDF re-read would catch that.
"""

import re

_LFMP_RE = re.compile(r"last[ -]fair[ -]market[ -]price", re.I)


def _check_kalshi_text(text: str, expected: dict, family: str) -> list:
    if not text:
        return [f"Kalshi {family} rules text is missing — cannot verify "
               f"the postponement terms match what was reviewed"]
    missing = [name for name, rx in expected.items() if not rx.search(text)]
    if missing:
        return [f"Kalshi {family} postponement terms changed from the "
               f"reviewed template (missing: {', '.join(missing)}) — "
               f"re-review bot/nfl_resolution.py before trusting this match"]
    return []


def _check_poly_text(text: str, expected: dict, family: str) -> list:
    if not text:
        return [f"Polymarket US {family} rules text is missing — cannot "
               f"verify the resolution terms match Kalshi's"]
    missing = [name for name, rx in expected.items() if not rx.search(text)]
    if missing:
        return [f"Polymarket US {family} resolution terms changed from the "
               f"reviewed template (missing: {', '.join(missing)}) — "
               f"re-review bot/nfl_resolution.py before trusting this match"]
    return []


# --------------------------------------------------------------------------
# moneyline (game winner) — the only family with tie-handling to verify
# --------------------------------------------------------------------------

_KALSHI_GAME_EXPECTED = {
    "postpone/delay handling": re.compile(
        r"postponed but begins within 48 hours", re.I),
    # Confirmed live 2026-09-13: KXNFLGAME uses TWO templates for this
    # clause depending on the game - "resolve to a fair price" for games
    # further out, "resolve to a fair MARKET price" for at least some
    # closer/live ones (same games that also use the "professional
    # football" + bare-city wording variant elsewhere in this file) -
    # both accepted rather than assuming either is the only one. This
    # was found live, immediately, wiring NFL into bot/main.py and
    # running it for real - every live NFL moneyline match got flagged
    # "drifted" until this was loosened, and no unit test caught it
    # because the hand-built fixtures only used the "fair price" form.
    "48h cutoff -> fair price": re.compile(
        r"not started within 48 hours.*?resolve to a fair (?:market )?price",
        re.I | re.S),
    "tie -> 0.50 each": re.compile(
        r"ends in a tie.*?resolve to \$?0\.50", re.I | re.S),
}

# 2026-10-09 (Michael approved): Polymarket US now gives every NFL family
# EXCEPT overtime "within two weeks" to reschedule a postponed game before
# last-fair-market-price settlement (confirmed live across all families);
# Kalshi stays 48h. This is the SAME 2-day-vs-2-week tail divergence
# already accepted for MLB/CFB (see bot/mlb_resolution.py), so the
# templates now EXPECT two weeks - a change back to "two days" (or to
# anything else) still flags as drift. Overtime still says two days.
# 2026-10-24: Polymarket moved most families back to "within two days"
# (= Kalshi's 48h, live-checked on CFB+NFL spreads/totals/team totals), so
# either reviewed window now passes; any other window still flags.
_POLY_GAME_EXPECTED = {
    "settles to winner": re.compile(r"settle to the winner", re.I),
    "tie -> 0.50": re.compile(r"ends in a tie.*?settle to \$?0\.50", re.I | re.S),
    "2-day or 2-week replay window": re.compile(r"within two (?:days|weeks)", re.I),
    "past window -> LFMP": _LFMP_RE,
}


def _kalshi_game_rules_text(kalshi_game) -> str:
    raw = kalshi_game.raw or {}
    chunks = []
    for market in raw.get("markets", []):
        chunks.append(market.get("rules_primary", "") or "")
        chunks.append(market.get("rules_secondary", "") or "")
    return "\n".join(chunks).strip()


def _poly_game_rules_text(polymarket_game) -> str:
    raw = polymarket_game.raw or {}
    return (raw.get("moneyline", {}).get("description") or "").strip()


def resolution_mismatch_flags(kalshi_game, polymarket_game) -> list:
    flags: list = []
    flags.extend(_check_kalshi_text(
        _kalshi_game_rules_text(kalshi_game), _KALSHI_GAME_EXPECTED, "game"))
    flags.extend(_check_poly_text(
        _poly_game_rules_text(polymarket_game), _POLY_GAME_EXPECTED, "game"))
    return flags


# --------------------------------------------------------------------------
# total (combined points)
# --------------------------------------------------------------------------

_KALSHI_GENERIC_EXPECTED = {
    "postpone/delay handling": re.compile(
        r"postponed but begins within 48 hours", re.I),
    "48h cutoff -> fair price": re.compile(
        r"not started within 48 hours.*?resolve to a fair price", re.I | re.S),
}

# LIMITATION confirmed live 2026-09-13, same shape as MLB's/CFB's own
# totals/spread/team_total: Kalshi's live rules_secondary for KXNFLTOTAL/
# KXNFLSPREAD/KXNFLTEAMTOTAL does NOT restate the 48h postponement clause
# (only the generic disclaimer) - only KXNFLGAME and KXNFLOT do. A first
# version of this file wrongly expected _KALSHI_GENERIC_EXPECTED here too,
# which meant EVERY real NFL total/spread/team_total match was flagged as
# "drifted" the moment this was wired into main.py and run against live
# data - caught by that live smoke test, not by the unit tests (whose
# hand-built fixtures happened to include the postpone clause and never
# exercised the real shape). Fixed to check payout PHRASING from
# rules_primary instead - the only thing actually guaranteed present live
# for these three families - exactly like mlb_resolution.py's own
# `_KALSHI_TOTAL_EXPECTED`. The official contract-terms PDFs (reviewed for
# CFB, which shares the same FOOTBALLTOTALS/SPREAD/ENTITYSTAT rulebook)
# still back up the 48h template itself; this check can only catch the
# payout phrasing changing shape, not a live postponement-policy change -
# the same LIMITATION already documented for MLB/CFB.
_KALSHI_TOTAL_PAYOUT_EXPECTED = {
    "combined-points payout phrasing": re.compile(
        r"collectively score more than .+? points in the .+? vs .+? "
        r"(?:Pro Football|professional football) game originally "
        r"scheduled for", re.I),
}
_KALSHI_SPREAD_PAYOUT_EXPECTED = {
    "points-line payout phrasing": re.compile(
        r"wins by more than .+? points in the .+? vs .+? "
        r"(?:Pro Football|professional football) game originally "
        r"scheduled for", re.I),
}
_KALSHI_TEAM_TOTAL_PAYOUT_EXPECTED = {
    "team-points payout phrasing": re.compile(
        r"scores over .+? points in the .+? vs .+? "
        r"(?:Pro Football|professional football) game originally "
        r"scheduled for", re.I),
}

_POLY_TOTAL_EXPECTED = {
    "settles Yes on combined points": re.compile(
        r"settle to yes if .+? combine for over", re.I),
    "2-day or 2-week replay window": re.compile(r"within two (?:days|weeks)", re.I),
    "past window -> LFMP": _LFMP_RE,
}


def _kalshi_total_rules_text(kalshi_total) -> str:
    raw = kalshi_total.raw or {}
    market = raw.get("market", {})
    return "\n".join([market.get("rules_primary", "") or "",
                      market.get("rules_secondary", "") or ""]).strip()


def _poly_total_rules_text(polymarket_total) -> str:
    raw = polymarket_total.raw or {}
    return (raw.get("market", {}).get("description") or "").strip()


def total_resolution_mismatch_flags(kalshi_total, polymarket_total) -> list:
    flags: list = []
    flags.extend(_check_kalshi_text(
        _kalshi_total_rules_text(kalshi_total), _KALSHI_TOTAL_PAYOUT_EXPECTED, "total"))
    flags.extend(_check_poly_text(
        _poly_total_rules_text(polymarket_total), _POLY_TOTAL_EXPECTED, "total"))
    return flags


# --------------------------------------------------------------------------
# spread (points line)
# --------------------------------------------------------------------------

_POLY_SPREAD_EXPECTED = {
    "settles Yes on covering": re.compile(
        r"settle to yes if .+? covers? an? [+-]\d+(?:\.\d+)? point spread "
        r"in the (?!first|second|third|fourth)", re.I),
    "2-day or 2-week replay window": re.compile(r"within two (?:days|weeks)", re.I),
    "past window -> LFMP": _LFMP_RE,
}


def _kalshi_spread_rules_text(kalshi_spread) -> str:
    raw = kalshi_spread.raw or {}
    market = raw.get("market", {})
    return "\n".join([market.get("rules_primary", "") or "",
                      market.get("rules_secondary", "") or ""]).strip()


def _poly_spread_rules_text(polymarket_spread) -> str:
    raw = polymarket_spread.raw or {}
    return (raw.get("market", {}).get("description") or "").strip()


def spread_resolution_mismatch_flags(kalshi_spread, polymarket_spread) -> list:
    flags: list = []
    flags.extend(_check_kalshi_text(
        _kalshi_spread_rules_text(kalshi_spread), _KALSHI_SPREAD_PAYOUT_EXPECTED,
        "spread"))
    flags.extend(_check_poly_text(
        _poly_spread_rules_text(polymarket_spread), _POLY_SPREAD_EXPECTED,
        "spread"))
    return flags


# --------------------------------------------------------------------------
# team total (one team's own points)
# --------------------------------------------------------------------------

_POLY_TEAM_TOTAL_EXPECTED = {
    "settles Yes on team points": re.compile(
        # 2026-10-24: also "settle to Yes if <TEAM> scores over <L> points in
        # the <A> vs <B> professional football game" (overtime included)
        r"(?:settles over if .+? scores more than .+? points in the full game"
        r"|settles? (?:to )?yes if .+? scores over .+? points in the .+? football game)", re.I),
    "2-day or 2-week replay window": re.compile(r"within two (?:days|weeks)", re.I),
    "past window -> LFMP": _LFMP_RE,
}


def _kalshi_team_total_rules_text(kalshi_total) -> str:
    raw = kalshi_total.raw or {}
    market = raw.get("market", {})
    return "\n".join([market.get("rules_primary", "") or "",
                      market.get("rules_secondary", "") or ""]).strip()


def _poly_team_total_rules_text(polymarket_total) -> str:
    raw = polymarket_total.raw or {}
    return (raw.get("market", {}).get("description") or "").strip()


def team_total_resolution_mismatch_flags(kalshi_total, polymarket_total) -> list:
    flags: list = []
    flags.extend(_check_kalshi_text(
        _kalshi_team_total_rules_text(kalshi_total), _KALSHI_TEAM_TOTAL_PAYOUT_EXPECTED,
        "team total"))
    flags.extend(_check_poly_text(
        _poly_team_total_rules_text(polymarket_total),
        _POLY_TEAM_TOTAL_EXPECTED, "team total"))
    return flags


# --------------------------------------------------------------------------
# overtime — a single yes/no proposition (see bot/nfl_ingest.py); unlike
# CFB's overtime, NFL uses the SAME "two days" window as every other NFL
# family, not a shorter exception - confirmed live, not assumed.
# --------------------------------------------------------------------------

_POLY_OVERTIME_EXPECTED = {
    "settles Yes on overtime": re.compile(
        r"settles? (?:to )?yes if overtime is played", re.I),
    "2-day replay window": re.compile(r"within two days", re.I),
    "past window -> LFMP": _LFMP_RE,
}


def _kalshi_overtime_rules_text(kalshi_ot) -> str:
    raw = kalshi_ot.raw or {}
    market = raw.get("market", {})
    return "\n".join([market.get("rules_primary", "") or "",
                      market.get("rules_secondary", "") or ""]).strip()


def _poly_overtime_rules_text(polymarket_ot) -> str:
    raw = polymarket_ot.raw or {}
    return (raw.get("market", {}).get("description") or "").strip()


def overtime_resolution_mismatch_flags(kalshi_ot, polymarket_ot) -> list:
    flags: list = []
    flags.extend(_check_kalshi_text(
        _kalshi_overtime_rules_text(kalshi_ot), _KALSHI_GENERIC_EXPECTED,
        "overtime"))
    flags.extend(_check_poly_text(
        _poly_overtime_rules_text(polymarket_ot), _POLY_OVERTIME_EXPECTED,
        "overtime"))
    return flags


# --------------------------------------------------------------------------
# 1st Half — a fourth NFL market WINDOW (the NFL analogue of MLB's F5),
# added 2026-09-13. Same LIMITATION as spread/total/team_total above:
# confirmed live that NONE of the three 1st-half families' Kalshi
# rules_secondary restates the 48h postponement clause (only the generic
# disclaimer plus, for the winner family, the tie-handling note) - so all
# three check rules_primary PAYOUT PHRASING, same pattern as the
# full-game spread/total/team_total above, learned from the real bug
# those caused when NFL was first wired in (see the module note on
# _KALSHI_GENERIC_EXPECTED above; do not repeat that mistake here).
#
# 1st half winner does NOT need MLB's F5-winner-style branching on
# outcome (team vs TIE): confirmed live that Kalshi's rules_secondary is
# byte-identical across all three sibling markets in one event (checked
# a team-outcome market against the tie market directly), and
# Polymarket US's description is likewise generic/shared across all
# three siblings - so one shared expected-text set covers every outcome.
# --------------------------------------------------------------------------

_KALSHI_1H_WINNER_EXPECTED = {
    "1H result payout phrasing": re.compile(
        r"(wins the 1st Half of the|neither team wins the 1st Half of the) "
        r".+? vs .+? Pro Football game originally scheduled for", re.I),
    "tie resolves the Tie strike, not team strikes": re.compile(
        r"all team strikes resolve to No and the Tie strike resolves to Yes",
        re.I),
}
_POLY_1H_WINNER_EXPECTED = {
    "settles to winner of the half": re.compile(
        r"settle to the team that scores more points in the first half", re.I),
    "tie -> settle to Tie": re.compile(
        r"same number of points.*?settle to Tie", re.I | re.S),
    "2-day or 2-week replay window": re.compile(r"within two (?:days|weeks)", re.I),
    "past window -> LFMP": _LFMP_RE,
}
_KALSHI_1H_SPREAD_PAYOUT_EXPECTED = {
    "1H points-line payout phrasing": re.compile(
        r"wins by more than .+? points in the 1st half of the .+? vs .+? "
        r"Pro Football game originally scheduled for", re.I),
}
_POLY_1H_SPREAD_EXPECTED = {
    "settles Yes on 1H covering": re.compile(
        r"settle to yes if .+? covers? an? [+-]\d+(?:\.\d+)? point spread "
        r"in the first half", re.I),
    "2-day or 2-week replay window": re.compile(r"within two (?:days|weeks)", re.I),
    "past window -> LFMP": _LFMP_RE,
}
_KALSHI_1H_TEAM_TOTAL_PAYOUT_EXPECTED = {
    "1H team-points payout phrasing": re.compile(
        r"scores over .+? points in the 1st half of the .+? vs .+? "
        r"Pro Football game originally scheduled for", re.I),
}
_POLY_1H_TEAM_TOTAL_EXPECTED = {
    "settles Yes on 1H team points": re.compile(
        r"settles over if .+? scores more than .+? points in the first half",
        re.I),
    "2-day or 2-week replay window": re.compile(r"within two (?:days|weeks)", re.I),
    "past window -> LFMP": _LFMP_RE,
}
_KALSHI_1H_TOTAL_PAYOUT_EXPECTED = {
    "1H combined-points payout phrasing": re.compile(
        r"collectively score more than .+? points in the 1st half of the "
        r".+? vs .+? Pro Football game originally scheduled for", re.I),
}
_POLY_1H_TOTAL_EXPECTED = {
    "settles Yes on 1H combined points": re.compile(
        r"settle to yes if .+? and .+? combine for over .+? points in "
        r"the first half", re.I),
    "2-day or 2-week replay window": re.compile(r"within two (?:days|weeks)", re.I),
    "past window -> LFMP": _LFMP_RE,
}


def _kalshi_1h_rules_text(record) -> str:
    raw = record.raw or {}
    market = raw.get("market", {})
    return "\n".join([market.get("rules_primary", "") or "",
                      market.get("rules_secondary", "") or ""]).strip()


def _poly_1h_rules_text(record) -> str:
    raw = record.raw or {}
    return (raw.get("market", {}).get("description") or "").strip()


def first_half_winner_resolution_mismatch_flags(kalshi_winner, polymarket_winner) -> list:
    flags: list = []
    flags.extend(_check_kalshi_text(
        _kalshi_1h_rules_text(kalshi_winner), _KALSHI_1H_WINNER_EXPECTED,
        "1st half winner"))
    flags.extend(_check_poly_text(
        _poly_1h_rules_text(polymarket_winner), _POLY_1H_WINNER_EXPECTED,
        "1st half winner"))
    return flags


def first_half_total_resolution_mismatch_flags(kalshi_total, polymarket_total) -> list:
    flags: list = []
    flags.extend(_check_kalshi_text(
        _kalshi_1h_rules_text(kalshi_total), _KALSHI_1H_TOTAL_PAYOUT_EXPECTED,
        "1st half total"))
    flags.extend(_check_poly_text(
        _poly_1h_rules_text(polymarket_total), _POLY_1H_TOTAL_EXPECTED,
        "1st half total"))
    return flags


def first_half_spread_resolution_mismatch_flags(kalshi_spread, polymarket_spread) -> list:
    flags: list = []
    flags.extend(_check_kalshi_text(
        _kalshi_1h_rules_text(kalshi_spread), _KALSHI_1H_SPREAD_PAYOUT_EXPECTED,
        "1st half spread"))
    flags.extend(_check_poly_text(
        _poly_1h_rules_text(polymarket_spread), _POLY_1H_SPREAD_EXPECTED,
        "1st half spread"))
    return flags


def first_half_team_total_resolution_mismatch_flags(kalshi_total, polymarket_total) -> list:
    flags: list = []
    flags.extend(_check_kalshi_text(
        _kalshi_1h_rules_text(kalshi_total), _KALSHI_1H_TEAM_TOTAL_PAYOUT_EXPECTED,
        "1st half team total"))
    flags.extend(_check_poly_text(
        _poly_1h_rules_text(polymarket_total), _POLY_1H_TEAM_TOTAL_EXPECTED,
        "1st half team total"))
    return flags
