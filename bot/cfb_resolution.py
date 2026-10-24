"""
Resolution-rule comparison for college football (CFB) markets — the CFB
analogue of mlb_resolution.py, added 2026-09-12.

Reviewed against LIVE rules text on both platforms (not a PDF read, unlike
some of the MLB families — CFB's live API text is more complete, see
below), 2026-09-12:

------------------------------------------------------------------------
                     Kalshi (KXNCAAF*)           Polymarket US
------------------------------------------------------------------------
 a team wins/covers   that side pays $1           same
 overtime             included                    included
 game called /        official game -> resolves   official game -> resolves
   shortened            on the official result      on the official result
 postponed, replayed  stays open, resolves on     stays open, resolves on
   soon (48h)           the replayed game            the replayed game
                                                    (within ~2 WEEKS, except
                                                     overtime: ~2 DAYS - see
                                                     below)
 postponed past that   resolves to a fair price   settles at "last fair
   window / cancelled                               market price" (LFMP)
------------------------------------------------------------------------

Better data than MLB had: ALL FIVE Kalshi CFB series (KXNCAAFGAME/SPREAD/
TOTAL/TEAMTOTAL/OT) restate the 48h postponement -> fair-price template
live in `rules_secondary` and use IDENTICAL wording across all five -
confirmed by reading each series' text side by side, not assumed. MLB
only had that live restatement for some families (see mlb_resolution.py's
totals/spread LIMITATION note); CFB's live drift check below can
therefore verify the postponement policy itself for every family, not
just the payout phrasing.

**Confirmed exception, same pattern as MLB's extra innings**: Polymarket
US's overtime market gives itself only ~2 DAYS to reschedule a postponed
game before falling back to fair-price settlement, not the ~2 WEEKS every
other CFB family here uses - checked across every open overtime market
2026-09-12, 100% consistent. This actually reduces the Kalshi-vs-PM tail
risk divergence for this one market (PM now roughly matches Kalshi's 48h
window). The expected template below reflects that instead of assuming
consistency with the other four families.

**Confirmed wording quirk**: Polymarket US phrases "last fair market
price" with a space for winner/spread/total, but "last-fair-market-price"
(hyphenated) for team_total/overtime - both forms are accepted below via
one regex rather than assumed identical.

What IS flagged: any market whose rules text no longer matches the
template reviewed here - NOT the accepted tail-risk divergence itself
(the replay-window length difference, same acceptance as MLB).
"""

import re

# --------------------------------------------------------------------------
# Kalshi: identical wording across all five KXNCAAF* series - confirmed
# live 2026-09-12, unlike MLB where each family's rules_secondary differed.
# --------------------------------------------------------------------------

_KALSHI_CFB_EXPECTED = {
    "postpone/delay handling": re.compile(
        r"postponed but begins within 48 hours", re.I),
    "48h cutoff -> fair price": re.compile(
        r"not started within 48 hours.*?resolve to a fair price", re.I | re.S),
}

_LFMP_RE = re.compile(r"last[ -]fair[ -]market[ -]price", re.I)


def _check_kalshi_text(text: str, missing_label: str, family: str) -> list:
    if not text:
        return [f"Kalshi {family} rules text is missing — cannot verify "
               f"the postponement terms match what was reviewed"]
    missing = [name for name, rx in _KALSHI_CFB_EXPECTED.items()
              if not rx.search(text)]
    if missing:
        return [f"Kalshi {family} postponement terms changed from the "
               f"reviewed template (missing: {', '.join(missing)}) — "
               f"re-review bot/cfb_resolution.py before trusting this match"]
    return []


def _check_poly_text(text: str, expected: dict, family: str) -> list:
    if not text:
        return [f"Polymarket US {family} rules text is missing — cannot "
               f"verify the resolution terms match Kalshi's"]
    missing = [name for name, rx in expected.items() if not rx.search(text)]
    if missing:
        return [f"Polymarket US {family} resolution terms changed from the "
               f"reviewed template (missing: {', '.join(missing)}) — "
               f"re-review bot/cfb_resolution.py before trusting this match"]
    return []


# --------------------------------------------------------------------------
# moneyline (game winner)
# --------------------------------------------------------------------------

_POLY_GAME_EXPECTED = {
    "settles to winner": re.compile(r"settle to the winner", re.I),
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
        _kalshi_game_rules_text(kalshi_game), "postponement", "game"))
    flags.extend(_check_poly_text(
        _poly_game_rules_text(polymarket_game), _POLY_GAME_EXPECTED, "game"))
    return flags


# --------------------------------------------------------------------------
# total (combined points)
# --------------------------------------------------------------------------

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
        _kalshi_total_rules_text(kalshi_total), "postponement", "total"))
    flags.extend(_check_poly_text(
        _poly_total_rules_text(polymarket_total), _POLY_TOTAL_EXPECTED, "total"))
    return flags


# --------------------------------------------------------------------------
# spread (points line)
# --------------------------------------------------------------------------

_POLY_SPREAD_EXPECTED = {
    "settles Yes on covering": re.compile(
        r"settle to yes if .+? covers? an? [+-]\d+(?:\.\d+)? point spread", re.I),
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
        _kalshi_spread_rules_text(kalshi_spread), "postponement", "spread"))
    flags.extend(_check_poly_text(
        _poly_spread_rules_text(polymarket_spread), _POLY_SPREAD_EXPECTED,
        "spread"))
    return flags


# --------------------------------------------------------------------------
# team total (one team's own points)
# --------------------------------------------------------------------------

_POLY_TEAM_TOTAL_EXPECTED = {
    "settles Over on team points": re.compile(
        # 2026-10-24: also "settle to Yes if <TEAM> scores over <L> points"
        r"(?:settles over|settles? (?:to )?yes) if .+? scores (?:more than|over)", re.I),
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
        _kalshi_team_total_rules_text(kalshi_total), "postponement",
        "team total"))
    flags.extend(_check_poly_text(
        _poly_team_total_rules_text(polymarket_total),
        _POLY_TEAM_TOTAL_EXPECTED, "team total"))
    return flags


# --------------------------------------------------------------------------
# overtime — the "two days, not two weeks" exception, confirmed live (see
# module docstring). Do NOT copy _POLY_TOTAL_EXPECTED's "within two weeks"
# check here - that phrase should NOT appear on this specific market.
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
        _kalshi_overtime_rules_text(kalshi_ot), "postponement", "overtime"))
    flags.extend(_check_poly_text(
        _poly_overtime_rules_text(polymarket_ot), _POLY_OVERTIME_EXPECTED,
        "overtime"))
    return flags
