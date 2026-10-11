"""
Resolution-rule comparison for MLB game moneyline markets.

Two markets can look identical — same teams, same date, prices that agree —
and still pay out differently when the game doesn't happen normally. This
module is the written record of comparing Kalshi's KXMLBGAME rules against
**Polymarket US**'s full-game winner rules (done 2026-09, from the live
rules text on both platforms plus Polymarket US's Sports FAQ), and a check
that keeps that comparison honest over time.

------------------------------------------------------------------------
                     Kalshi (KXMLBGAME)          Polymarket US
------------------------------------------------------------------------
 a team wins          that side pays $1           same
 extra innings        included                    included
 game called /        official game -> resolves   official game -> resolves
   shortened            on the official result      on the official result
 postponed, replayed  stays open, resolves on     stays open, resolves on
   soon                 the replayed game           the replayed game
                        (within ~2 DAYS)            (within ~2 WEEKS)
 postponed past that   resolves to a "fair price"  settles at "last fair
   window / cancelled                               market price" (LFMP)
 ends in a tie        not specified -> "fair       settles at $0.50
   (not resumed)         price" territory
 settlement source    ESPN / Fox Sports /        MLB (primary), then
                        MLB.com                     official scorecards, then
                                                    AP / Reuters / ESPN / ...
------------------------------------------------------------------------

Both are now CFTC-regulated with filed rulebooks, and BOTH settle the
cancellation tail at a fair-market-value estimate rather than a flat
50-50. (The old *international* Polymarket settled cancellations 50-50 —
that mismatch is the main reason for the pivot to Polymarket US.)

### What still diverges

1. **The replay window.** Kalshi closes a postponed game at a fair price
   after ~2 days; Polymarket US waits ~2 weeks for the replay. A game
   replayed 3-13 days later leaves you with a settled Kalshi leg and a
   still-open Polymarket US leg — unhedged until the replay. This is the
   main residual tail risk.
2. **Cancellation pricing.** Kalshi "fair price" vs Polymarket US "LFMP"
   are both discretionary fair-value estimates near the market mid, but
   not guaranteed identical.
3. **Ties.** Kalshi ~fair-price vs Polymarket US exactly $0.50. MLB ties
   effectively don't happen (suspended tie games are resumed), so this is
   negligible.

### Accepted vs. flagged

The divergences above are KNOWN and ACCEPTED as small tail risks,
mitigated by small position sizes (risk_manager) and — once built —
unwinding the still-open leg when a game is postponed (next-steps item 6).
They are NOT flagged per game.

What IS flagged: a game whose rules text on either venue no longer matches
the template reviewed here, meaning the terms changed and this comparison
may be stale. `resolution_mismatch_flags()` does that check and
`bot/mlb_matcher.py` calls it for every pair.
"""

import re

# Phrases expected in every KXMLBGAME market's rules text.
_KALSHI_EXPECTED = {
    "postpone/delay handling": re.compile(r"postponed or delayed", re.I),
    "2-day replay window": re.compile(r"within two days", re.I),
    "cancellation -> fair price": re.compile(
        r"cancelled or rescheduled.*fair price", re.I | re.S),
}

# Phrases expected in every Polymarket US full-game winner market description.
_POLY_EXPECTED = {
    "settles to winner": re.compile(r"settle to the winner", re.I),
    "2-week replay window": re.compile(r"within two weeks", re.I),
    "past window -> LFMP": re.compile(r"last fair market price", re.I),
    "MLB as source": re.compile(r"sourced from MLB", re.I),
}


def _kalshi_rules_text(kalshi_game) -> str:
    raw = kalshi_game.raw or {}
    chunks = []
    for market in raw.get("markets", []):
        chunks.append(market.get("rules_primary", "") or "")
        chunks.append(market.get("rules_secondary", "") or "")
    return "\n".join(chunks).strip()


def _poly_rules_text(polymarket_game) -> str:
    raw = polymarket_game.raw or {}
    return (raw.get("moneyline", {}).get("description") or "").strip()


# --------------------------------------------------------------------------
# totals (over/under combined runs) — reviewed 2026-09-11 against Kalshi's
# OFFICIAL contract terms (assets.kalshi.com/contract_terms/BASEBALLTOTALS.pdf)
# rather than per-market API text, for a structural reason explained below.
#
# The BASEBALLTOTALS contract terms use the SAME 48-hour postponement/
# suspension window and "last fair market price" fallback as BASEBALLGAMEWIN
# (moneyline) — confirmed by reading both PDFs side by side, not assumed.
# Polymarket US's total-market description also mirrors its moneyline
# language almost verbatim ("...within two weeks... last fair market
# price... sourced from MLB"). So the SAME accepted tail-risk divergence
# documented above for moneyline (Kalshi ~2 days vs Polymarket US ~2 weeks)
# applies identically here — this is not a new risk category.
#
# IMPORTANT LIMITATION: unlike moneyline, Kalshi's per-market `rules_primary`
# / `rules_secondary` for a KXMLBTOTAL market does NOT restate the
# postponement/fair-price clause anywhere — that text only exists in the
# static contract-terms PDF, which isn't part of the live market API. So the
# live drift check below can only verify the payout-description phrasing
# hasn't changed (catches "a different market template got substituted");
# it CANNOT detect a live change to Kalshi's postponement policy the way
# resolution_mismatch_flags() can for moneyline. If Kalshi's actual
# contract terms change, this needs a manual PDF re-read to catch it.
# --------------------------------------------------------------------------

_KALSHI_TOTAL_EXPECTED = {
    "over/under payout phrasing": re.compile(
        r"collectively score more .+? runs in the .+? vs .+? professional "
        r"baseball game originally scheduled for", re.I),
}

_POLY_TOTAL_EXPECTED = {
    "settles Yes on combined runs": re.compile(
        r"settle to yes if .+? combine for over .+? runs", re.I),
    "2-week replay window": re.compile(r"within two weeks", re.I),
    "past window -> LFMP": re.compile(r"last fair market price", re.I),
    "MLB as source": re.compile(r"sourced from MLB", re.I),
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
    """
    The totals analogue of resolution_mismatch_flags() below — same idea,
    narrower guarantee (see the LIMITATION note above): this catches the
    payout phrasing changing shape, not a live postponement-policy change.
    """
    flags: list = []

    k_text = _kalshi_total_rules_text(kalshi_total)
    if not k_text:
        flags.append("Kalshi total rules text is missing — cannot verify "
                     "the payout phrasing matches what was reviewed")
    else:
        missing = [name for name, rx in _KALSHI_TOTAL_EXPECTED.items()
                   if not rx.search(k_text)]
        if missing:
            flags.append(
                "Kalshi total payout phrasing changed from the reviewed "
                f"template (missing: {', '.join(missing)}) — re-review "
                "bot/mlb_resolution.py before trusting this match")

    p_text = _poly_total_rules_text(polymarket_total)
    if not p_text:
        flags.append("Polymarket US total rules text is missing — cannot "
                     "verify the resolution terms match Kalshi's")
    else:
        missing = [name for name, rx in _POLY_TOTAL_EXPECTED.items()
                   if not rx.search(p_text)]
        if missing:
            flags.append(
                "Polymarket US total resolution terms changed from the "
                f"reviewed template (missing: {', '.join(missing)}) — "
                "re-review bot/mlb_resolution.py before trusting this match")

    return flags


# --------------------------------------------------------------------------
# spread (run line) — reviewed 2026-09-11 against Kalshi's OFFICIAL
# BASEBALLSPREAD contract terms PDF, same reasoning and same LIMITATION as
# totals above: Kalshi's per-market rules text for a KXMLBSPREAD market
# doesn't restate the postponement/fair-price clause either (only the
# static PDF does), and the PDF confirms the SAME 48-hour window / fair-
# price fallback as moneyline and totals. Polymarket US's spread
# description mirrors its total/moneyline language almost verbatim.
# --------------------------------------------------------------------------

_KALSHI_SPREAD_EXPECTED = {
    "run-line payout phrasing": re.compile(
        r"wins by more than .+? runs in the .+? vs .+? professional "
        r"baseball game originally scheduled for", re.I),
}

_POLY_SPREAD_EXPECTED = {
    "settles Yes on covering": re.compile(
        r"settle to yes if the .+? covers? an? [+-]\d+(?:\.\d+)? run spread "
        r"in the ", re.I),
    "2-week replay window": re.compile(r"within two weeks", re.I),
    "past window -> LFMP": re.compile(r"last fair market price", re.I),
    "MLB as source": re.compile(r"sourced from MLB", re.I),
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
    """
    The spread analogue of resolution_mismatch_flags() below - same idea,
    same narrower guarantee as total_resolution_mismatch_flags() (catches
    the payout phrasing changing shape, not a live postponement-policy
    change - see the LIMITATION note above that function).
    """
    flags: list = []

    k_text = _kalshi_spread_rules_text(kalshi_spread)
    if not k_text:
        flags.append("Kalshi spread rules text is missing — cannot verify "
                     "the payout phrasing matches what was reviewed")
    else:
        missing = [name for name, rx in _KALSHI_SPREAD_EXPECTED.items()
                   if not rx.search(k_text)]
        if missing:
            flags.append(
                "Kalshi spread payout phrasing changed from the reviewed "
                f"template (missing: {', '.join(missing)}) — re-review "
                "bot/mlb_resolution.py before trusting this match")

    p_text = _poly_spread_rules_text(polymarket_spread)
    if not p_text:
        flags.append("Polymarket US spread rules text is missing — cannot "
                     "verify the resolution terms match Kalshi's")
    else:
        missing = [name for name, rx in _POLY_SPREAD_EXPECTED.items()
                   if not rx.search(p_text)]
        if missing:
            flags.append(
                "Polymarket US spread resolution terms changed from the "
                f"reviewed template (missing: {', '.join(missing)}) — "
                "re-review bot/mlb_resolution.py before trusting this match")

    return flags


# --------------------------------------------------------------------------
# first 5 innings (F5) — reviewed 2026-09-11 against the SAME official
# contract-terms PDFs as the full game (confirmed: KXMLBF5/KXMLBF5SPREAD/
# KXMLBF5TOTAL's own `contract_url` fields point at the identical
# BASEBALLGAMEWIN/SPREAD/TOTALS PDFs already reviewed for the full game).
#
# ONE PLEASANT DIFFERENCE from full-game spread/total: Kalshi's live
# rules_secondary for F5 spread/total DOES restate the postponement clause
# ("...market will remain open and close after the rescheduled game has
# finished (within two days)"), unlike the full-game versions (whose
# rules_secondary is just the generic trademark disclaimer - see the
# LIMITATION note on total_resolution_mismatch_flags above). So the F5
# spread/total checks below can verify live postponement-policy drift too,
# not just payout phrasing - no LIMITATION carried over here.
# --------------------------------------------------------------------------

_KALSHI_F5WIN_EXPECTED = {
    "F5 result payout phrasing": re.compile(
        r"(wins the first 5 innings of|tie in the first 5 innings of) the "
        r".+? vs .+? professional baseball game originally scheduled for", re.I),
    "2-day replay window": re.compile(r"within two days", re.I),
}
_KALSHI_F5WIN_TEAM_ONLY_EXPECTED = {
    "tie resolves the Tie strike, not team strikes": re.compile(
        r'"Tie" strike will resolve to Yes and all team strikes will '
        r"resolve to No", re.I),
}
_POLY_F5WIN_EXPECTED = {
    "2-week replay window": re.compile(r"within two weeks", re.I),
    "past window -> LFMP": re.compile(r"last fair market price", re.I),
    "MLB as source": re.compile(r"sourced from MLB", re.I),
}
_POLY_F5WIN_TEAM_ONLY_EXPECTED = {
    "settles Yes on leading after 5, No on a tie": re.compile(
        r"settle to yes if the .+? lead after the first 5 innings.*"
        r"if the score is tied at the end of the first 5 innings, this "
        r"market will settle to no", re.I | re.S),
}
_POLY_F5WIN_TIE_ONLY_EXPECTED = {
    "settles Yes on a tie after 5": re.compile(
        r"settle to yes if the score is tied after the first 5 innings", re.I),
}

_KALSHI_F5TOTAL_EXPECTED = {
    "F5 total payout phrasing": re.compile(
        r"collectively score more (?:than )?.+? runs in the first 5 "
        r"innings of .+? vs .+? professional baseball game originally "
        r"scheduled for", re.I),
    "2-day replay window": re.compile(r"within two days", re.I),
}
_POLY_F5TOTAL_EXPECTED = {
    "settles Yes on F5 combined runs": re.compile(
        r"settle to yes if .+? combine for over .+? runs in the first 5 "
        r"innings", re.I),
    "2-week replay window": re.compile(r"within two weeks", re.I),
    "past window -> LFMP": re.compile(r"last fair market price", re.I),
    "MLB as source": re.compile(r"sourced from MLB", re.I),
}

_KALSHI_F5SPREAD_EXPECTED = {
    "F5 run-line payout phrasing": re.compile(
        r"wins by more than .+? runs in the first 5 innings of .+? vs "
        r".+? professional baseball game originally scheduled for", re.I),
    "2-day replay window": re.compile(r"within two days", re.I),
}
_POLY_F5SPREAD_EXPECTED = {
    "settles Yes on F5 covering": re.compile(
        r"settle to yes if the .+? covers? an? [+-]\d+(?:\.\d+)? run spread "
        r"at the end of the first 5 innings", re.I),
    "2-week replay window": re.compile(r"within two weeks", re.I),
    "past window -> LFMP": re.compile(r"last fair market price", re.I),
    "MLB as source": re.compile(r"sourced from MLB", re.I),
}


def _kalshi_f5_rules_text(record) -> str:
    raw = record.raw or {}
    market = raw.get("market", {})
    return "\n".join([market.get("rules_primary", "") or "",
                      market.get("rules_secondary", "") or ""]).strip()


def _poly_f5_rules_text(record) -> str:
    raw = record.raw or {}
    return (raw.get("market", {}).get("description") or "").strip()


def f5_winner_resolution_mismatch_flags(kalshi_f5win, polymarket_f5win) -> list:
    """
    The F5-winner analogue of resolution_mismatch_flags(). Branches on
    outcome (TIE vs a specific team) because the expected wording genuinely
    differs between the two - see the module note above NormalizedF5Winner
    in bot/mlb_ingest.py for why F5 needs a third, tie, proposition at all.
    """
    from .mlb_ingest import TIE

    flags: list = []
    is_tie = kalshi_f5win.outcome == TIE

    k_text = _kalshi_f5_rules_text(kalshi_f5win)
    if not k_text:
        flags.append("Kalshi F5 winner rules text is missing — cannot "
                     "verify the payout phrasing matches what was reviewed")
    else:
        expected = dict(_KALSHI_F5WIN_EXPECTED)
        if not is_tie:
            expected.update(_KALSHI_F5WIN_TEAM_ONLY_EXPECTED)
        missing = [name for name, rx in expected.items() if not rx.search(k_text)]
        if missing:
            flags.append(
                "Kalshi F5 winner payout phrasing changed from the "
                f"reviewed template (missing: {', '.join(missing)}) — "
                "re-review bot/mlb_resolution.py before trusting this match")

    p_text = _poly_f5_rules_text(polymarket_f5win)
    if not p_text:
        flags.append("Polymarket US F5 winner rules text is missing — "
                     "cannot verify the resolution terms match Kalshi's")
    else:
        expected = dict(_POLY_F5WIN_EXPECTED)
        expected.update(_POLY_F5WIN_TIE_ONLY_EXPECTED if is_tie
                        else _POLY_F5WIN_TEAM_ONLY_EXPECTED)
        missing = [name for name, rx in expected.items() if not rx.search(p_text)]
        if missing:
            flags.append(
                "Polymarket US F5 winner resolution terms changed from the "
                f"reviewed template (missing: {', '.join(missing)}) — "
                "re-review bot/mlb_resolution.py before trusting this match")

    return flags


def f5_total_resolution_mismatch_flags(kalshi_f5total, polymarket_f5total) -> list:
    """The F5-total analogue of total_resolution_mismatch_flags()."""
    flags: list = []

    k_text = _kalshi_f5_rules_text(kalshi_f5total)
    if not k_text:
        flags.append("Kalshi F5 total rules text is missing — cannot "
                     "verify the payout phrasing matches what was reviewed")
    else:
        missing = [name for name, rx in _KALSHI_F5TOTAL_EXPECTED.items()
                   if not rx.search(k_text)]
        if missing:
            flags.append(
                "Kalshi F5 total payout phrasing changed from the "
                f"reviewed template (missing: {', '.join(missing)}) — "
                "re-review bot/mlb_resolution.py before trusting this match")

    p_text = _poly_f5_rules_text(polymarket_f5total)
    if not p_text:
        flags.append("Polymarket US F5 total rules text is missing — "
                     "cannot verify the resolution terms match Kalshi's")
    else:
        missing = [name for name, rx in _POLY_F5TOTAL_EXPECTED.items()
                   if not rx.search(p_text)]
        if missing:
            flags.append(
                "Polymarket US F5 total resolution terms changed from the "
                f"reviewed template (missing: {', '.join(missing)}) — "
                "re-review bot/mlb_resolution.py before trusting this match")

    return flags


def f5_spread_resolution_mismatch_flags(kalshi_f5spread, polymarket_f5spread) -> list:
    """The F5-spread analogue of spread_resolution_mismatch_flags()."""
    flags: list = []

    k_text = _kalshi_f5_rules_text(kalshi_f5spread)
    if not k_text:
        flags.append("Kalshi F5 spread rules text is missing — cannot "
                     "verify the payout phrasing matches what was reviewed")
    else:
        missing = [name for name, rx in _KALSHI_F5SPREAD_EXPECTED.items()
                   if not rx.search(k_text)]
        if missing:
            flags.append(
                "Kalshi F5 spread payout phrasing changed from the "
                f"reviewed template (missing: {', '.join(missing)}) — "
                "re-review bot/mlb_resolution.py before trusting this match")

    p_text = _poly_f5_rules_text(polymarket_f5spread)
    if not p_text:
        flags.append("Polymarket US F5 spread rules text is missing — "
                     "cannot verify the resolution terms match Kalshi's")
    else:
        missing = [name for name, rx in _POLY_F5SPREAD_EXPECTED.items()
                   if not rx.search(p_text)]
        if missing:
            flags.append(
                "Polymarket US F5 spread resolution terms changed from the "
                f"reviewed template (missing: {', '.join(missing)}) — "
                "re-review bot/mlb_resolution.py before trusting this match")

    return flags


# --------------------------------------------------------------------------
# team total (one team's own runs) and extra innings — reviewed 2026-09-12
# against Kalshi's official contract terms: team total uses the generic
# BASEBALLENTITYSTAT rulebook, extra innings uses MLBEXTRAINNINGS. Both
# confirmed to use the same 48h postponement / fair-price fallback as
# every other MLB market here — read start to finish, not assumed from
# the series name.
#
# Team total's live rules_secondary on Kalshi is JUST the generic
# disclaimer (same LIMITATION as full-game total/spread — see that
# function's docstring). Extra innings is the SAME on the Kalshi side.
#
# ONE GENUINELY DIFFERENT number, confirmed live 2026-09-12 across every
# open extra-innings market checked: Polymarket US's own postponement
# clause for THIS market says "within two days", not the usual "within
# two weeks" every other PM market family uses. Not a typo in our review —
# it's the literal, consistent text on every market checked. This actually
# REDUCES the known tail risk for extra-innings specifically (PM matches
# Kalshi's ~48h window here instead of diverging to ~2 weeks), so the
# expected-template check below looks for "within two days", not the
# "two weeks" pattern every other _POLY_*_EXPECTED dict uses.
# --------------------------------------------------------------------------

_KALSHI_TEAM_TOTAL_EXPECTED = {
    "team total payout phrasing": re.compile(
        r"scores \d+\+ runs in the .+? vs .+? professional baseball game "
        r"originally scheduled for", re.I),
}
_POLY_TEAM_TOTAL_EXPECTED = {
    "settles Yes on team runs": re.compile(
        r"settle to yes if the .+? score over .+? runs", re.I),
    "2-week replay window": re.compile(r"within two weeks", re.I),
    "past window -> LFMP": re.compile(r"last fair market price", re.I),
    "MLB as source": re.compile(r"sourced from MLB", re.I),
}

_KALSHI_EXTRAS_EXPECTED = {
    "extras payout phrasing": re.compile(
        r"at least 1 extra inning is played in the .+? vs .+? professional "
        r"baseball game originally scheduled for", re.I),
}
_POLY_EXTRAS_EXPECTED = {
    "settles Yes on extra innings": re.compile(
        r"settle to yes if the .+? vs .+? MLB\b.*? scheduled for .+? goes "
        r"to extra innings", re.I | re.S),
    "2-day replay window": re.compile(r"within two days", re.I),
    "past window -> LFMP": re.compile(r"last fair market price", re.I),
    "MLB as source": re.compile(r"sourced from MLB", re.I),
}


def _kalshi_market_rules_text(record) -> str:
    raw = record.raw or {}
    market = raw.get("market", {})
    return "\n".join([market.get("rules_primary", "") or "",
                      market.get("rules_secondary", "") or ""]).strip()


def _poly_market_rules_text(record) -> str:
    raw = record.raw or {}
    return (raw.get("market", {}).get("description") or "").strip()


def team_total_resolution_mismatch_flags(kalshi_total, polymarket_total) -> list:
    """The team-total analogue of total_resolution_mismatch_flags()."""
    flags: list = []

    k_text = _kalshi_market_rules_text(kalshi_total)
    if not k_text:
        flags.append("Kalshi team total rules text is missing — cannot "
                     "verify the payout phrasing matches what was reviewed")
    else:
        missing = [name for name, rx in _KALSHI_TEAM_TOTAL_EXPECTED.items()
                   if not rx.search(k_text)]
        if missing:
            flags.append(
                "Kalshi team total payout phrasing changed from the "
                f"reviewed template (missing: {', '.join(missing)}) — "
                "re-review bot/mlb_resolution.py before trusting this match")

    p_text = _poly_market_rules_text(polymarket_total)
    if not p_text:
        flags.append("Polymarket US team total rules text is missing — "
                     "cannot verify the resolution terms match Kalshi's")
    else:
        missing = [name for name, rx in _POLY_TEAM_TOTAL_EXPECTED.items()
                   if not rx.search(p_text)]
        if missing:
            flags.append(
                "Polymarket US team total resolution terms changed from "
                f"the reviewed template (missing: {', '.join(missing)}) — "
                "re-review bot/mlb_resolution.py before trusting this match")

    return flags


def extras_resolution_mismatch_flags(kalshi_extras, polymarket_extras) -> list:
    """The extra-innings analogue of total_resolution_mismatch_flags()."""
    flags: list = []

    k_text = _kalshi_market_rules_text(kalshi_extras)
    if not k_text:
        flags.append("Kalshi extras rules text is missing — cannot "
                     "verify the payout phrasing matches what was reviewed")
    else:
        missing = [name for name, rx in _KALSHI_EXTRAS_EXPECTED.items()
                   if not rx.search(k_text)]
        if missing:
            flags.append(
                "Kalshi extras payout phrasing changed from the reviewed "
                f"template (missing: {', '.join(missing)}) — re-review "
                "bot/mlb_resolution.py before trusting this match")

    p_text = _poly_market_rules_text(polymarket_extras)
    if not p_text:
        flags.append("Polymarket US extras rules text is missing — "
                     "cannot verify the resolution terms match Kalshi's")
    else:
        missing = [name for name, rx in _POLY_EXTRAS_EXPECTED.items()
                   if not rx.search(p_text)]
        if missing:
            flags.append(
                "Polymarket US extras resolution terms changed from the "
                f"reviewed template (missing: {', '.join(missing)}) — "
                "re-review bot/mlb_resolution.py before trusting this match")

    return flags


def resolution_mismatch_flags(kalshi_game, polymarket_game) -> list:
    """
    Return a list of human-readable flags if either venue's rules text has
    drifted from the reviewed template (or is missing entirely). Empty list
    == rules text still matches what was reviewed; the known tail-risk
    divergences are expected and not reported here.
    """
    flags: list = []

    k_text = _kalshi_rules_text(kalshi_game)
    if not k_text:
        flags.append("Kalshi rules text is missing — cannot verify the "
                     "resolution terms match Polymarket US's")
    else:
        missing = [name for name, rx in _KALSHI_EXPECTED.items()
                   if not rx.search(k_text)]
        if missing:
            flags.append(
                "Kalshi resolution terms changed from the reviewed template "
                f"(missing: {', '.join(missing)}) — re-review "
                "bot/mlb_resolution.py before trusting this match")

    p_text = _poly_rules_text(polymarket_game)
    if not p_text:
        flags.append("Polymarket US rules text is missing — cannot verify "
                     "the resolution terms match Kalshi's")
    else:
        missing = [name for name, rx in _POLY_EXPECTED.items()
                   if not rx.search(p_text)]
        if missing:
            flags.append(
                "Polymarket US resolution terms changed from the reviewed "
                f"template (missing: {', '.join(missing)}) — re-review "
                "bot/mlb_resolution.py before trusting this match")

    return flags
