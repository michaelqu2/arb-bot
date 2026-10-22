"""
Tennis resolution-rule review — the written record of comparing Kalshi vs
Polymarket US tennis settlement rules, 2026-09-14. Same job as
mlb_resolution.py/cfb_resolution.py/nfl_resolution.py: confirm the two
venues actually pay out the same way for the same real-world outcome, and
flag it loudly the moment live text drifts from what was verified here.

*** THE MOST IMPORTANT FINDING IN THIS FILE — READ BEFORE TRUSTING MATCH
WINNER AS AN ARB SIGNAL ***

Kalshi and Polymarket US settle a MID-MATCH RETIREMENT differently for
the match-winner family, and this is NOT a rare tail risk the way MLB's
rainout/tie-handling divergence is — professional tennis retirements
happen with real, ongoing frequency (injuries, heat, cramping — multiple
retirements most tournament weeks across both tours), not like a
once-a-season rainout.

Confirmed live, both sides read directly from the real product:

  - Polymarket US (from a real match-winner market's own `description`):
    "...If a player retires during the match, the opponent will be
    recorded as the winner." — a clean, deterministic $1.00/$0.00
    settlement, no exception.

  - Kalshi: KXATPMATCH/KXWTAMATCH's own `contract_url` is BROKEN — it
    points at a file literally titled "ACHIEVEMENTS Amendment" in its own
    PDF metadata (confirmed via `pdftotext`), not a tennis document at
    all. The closest VERIFIED official document is Kalshi's
    TENNISSETWINNER contract-terms PDF (downloaded and read directly),
    which states: "If <player> retires due to injury or other
    circumstance during the match, all markets affected by the
    retirement of <player> will resolve to the last fair price AS
    DETERMINED AT THE SOLE DISCRETION OF THE EXCHANGE." Every other
    Kalshi tennis PDF checked (TENNISGAMEDIFF, TENNISWINMARGIN,
    TENNISTOTALGAMES, TENNISTOTALSETS) uses the same "fair price at the
    Exchange's discretion" mechanism for a still-live-at-retirement
    contract. There is no live-readable Kalshi document proving
    match-winner behaves any differently — and every sibling family
    that IS readable uses fair price, not a clean opponent-wins rule.

**Concrete consequence for a two-legged arb**: if you're holding both
legs of a match-winner "arb" when a player retires mid-match, Polymarket
US pays the surviving player's leg a clean $1.00. Kalshi may NOT pay
$1.00 for the equivalent leg — it can settle to whatever the Exchange
determines as a "fair price" estimate, which is not contractually
pinned to $1.00 just because the match has a declared winner in the
official record. That gap is a real, uncompensated loss on one leg
without a guaranteed offsetting gain on the other — this is exactly the
failure mode CLAUDE.md's core-risk section warns about (two venues
paying out differently for what looks like the same bet), just
discovered in a new sport instead of a new market family.

**Interestingly, this ONLY affects match winner.** Every one of the
other five families (game total, game spread, set winner, set spread,
total sets) uses the SAME "settle definitively if the contract was
already unconditionally decided before the retirement, else fair price"
template on BOTH venues — confirmed by reading Polymarket US's own
description text for all five ("...If a player retires during the match
and the market can be unconditionally settled based on play already
completed, the market will settle accordingly; otherwise the market will
settle to the last fair market price...") side by side with Kalshi's
TENNISGAMEDIFF/TENNISWINMARGIN/TENNISTOTALGAMES/TENNISTOTALSETS PDFs,
which use nearly identical language. Those five are NOT flagged here —
only match winner carries this specific, structural divergence.

**How this is handled, deliberately, not by accident**: this is NOT
flagged per-match by `match_resolution_flags()` below (a retirement risk
applies identically to every match, so a per-match flag would just be
permanent noise on 100% of rows, defeating the purpose of a flag).
Instead it's documented here, repeated in bot/tennis_ingest.py's module
docstring, and called out explicitly in CLAUDE.md as a standing,
elevated-severity caveat: **match winner should be treated as
monitor-only indefinitely** — a decision distinct from, and in ADDITION
to, the standard "no sport has proven a real edge yet" gate every other
family here is under. `match_resolution_flags()` only checks that the
KNOWN template (both sides) hasn't silently drifted further, the same
narrow job every other sport's resolution-drift checker does.

**A second, smaller, but also new-to-tennis risk**: professional tennis
matches get RESCHEDULED to a different day within the same tournament far
more routinely than a team sport's fixed kickoff time does (order-of-play
changes, rain delays, a preceding match running long) — see
tennis_ingest.py's own scheduling-quirk note for the live-confirmed
example. This isn't a resolution-RULE mismatch (both venues handle it via
the same "remains open, closes after the rescheduled match" idea), so it
isn't flagged here either — it only meant tennis_ingest.py's ticker/slug
date cross-check couldn't be a hard reject the way every other sport's is.
"""

import re

_LFP_RE = re.compile(r"(?:fair market price|fair price)", re.I)
_TWO_WEEK_RE = re.compile(r"within two weeks", re.I)
# Polymarket reworded this 2026-10-21: "If a player retires or is
# disqualified during the match, the market will settle to the official
# winner of the match." In tennis the official winner after a retirement is
# the opponent, so both wordings mean the same thing.
_RETIRE_OPPONENT_WINS_RE = re.compile(
    r"if a player retires(?: or is disqualified)? during the match,\s*"
    r"(?:the opponent will be recorded as the winner"
    r"|the market will settle to the official winner of the match)", re.I)
# Added by Polymarket in the same 2026-10-21 rewording: a match moved more
# than two days settles at fair price there, while Kalshi keeps the market
# open up to two weeks and settles on the real result. Flagged (blocks
# trading) until Michael accepts it, like the NFL/MLB window gaps were.
_POLY_TWO_DAY_RESCHEDULE_RE = re.compile(
    r"rescheduled to a date and time not within two days", re.I)
_RETIRE_DISCRETION_RE = re.compile(
    r"retires? due to injury or other circumstance.*?"
    r"(?:last fair price|sole discretion of the Exchange)", re.I | re.S)


def _kalshi_text(record) -> str:
    raw = record.raw or {}
    if "markets" in raw:
        return " ".join(
            (mk.get("rules_primary", "") + " " + mk.get("rules_secondary", ""))
            for mk in raw["markets"])
    mk = raw.get("market") or {}
    return (mk.get("rules_primary", "") or "") + " " + (mk.get("rules_secondary", "") or "")


def _poly_text(record) -> str:
    raw = record.raw or {}
    mk = raw.get("market") or {}
    return mk.get("description", "") or ""


def match_resolution_flags(kalshi_match, polymarket_match) -> list:
    """Verifies the KNOWN retirement/cancellation template on each venue
    hasn't silently drifted — does NOT flag the retirement-mismatch
    itself (see module docstring for why: it's structural, not per-match)."""
    flags: list = []

    poly_text = _poly_text(polymarket_match)
    if poly_text:
        if not _LFP_RE.search(poly_text):
            flags.append("Polymarket US description no longer mentions a "
                        "fair-price fallback for pre-match cancellation - "
                        "resolution wording may have drifted")
        if not _RETIRE_OPPONENT_WINS_RE.search(poly_text):
            flags.append("Polymarket US description no longer states the "
                        "'opponent wins on retirement' rule - re-verify the "
                        "match-winner retirement mismatch finding is still "
                        "accurate (see this module's docstring)")
        if _POLY_TWO_DAY_RESCHEDULE_RE.search(poly_text):
            flags.append("Polymarket US settles a match moved 2+ days at "
                        "fair price, Kalshi waits up to two weeks for the "
                        "real result - replay-window gap not yet accepted")

    # Kalshi's own contract_url for match winner is broken (see docstring)
    # so there is no live per-market text confirming its retirement rule
    # to check for drift against - only the pre-match/postponement clauses
    # that ARE visible in rules_secondary are checked.
    kalshi_text = _kalshi_text(kalshi_match)
    if kalshi_text.strip():
        if not _LFP_RE.search(kalshi_text):
            flags.append("Kalshi rules_secondary no longer mentions a "
                        "fair-price fallback for pre-match cancellation - "
                        "resolution wording may have drifted")
        if not _TWO_WEEK_RE.search(kalshi_text):
            flags.append("Kalshi rules_secondary no longer mentions the "
                        "two-week postponement replay window - resolution "
                        "wording may have drifted")

    return flags


# --------------------------------------------------------------------------
# game total / total sets / game spread / set spread / set winner — all
# five confirmed live to share the SAME "settle definitively if already
# decided before a retirement, else fair price" template on BOTH venues
# (see module docstring) - unlike match winner, this is aligned, so these
# checks only verify the KNOWN template hasn't silently drifted, exactly
# like every other sport's resolution-drift checker.
# --------------------------------------------------------------------------

_UNCONDITIONAL_RE = re.compile(
    r"unconditionally settled based on play already completed", re.I)
_DELAY_TWO_WEEK_RE = re.compile(
    r"delayed, postponed, or suspended.*?within two weeks", re.I | re.S)


def _poly_market_desc(record) -> str:
    raw = record.raw or {}
    mk = raw.get("market") or {}
    return mk.get("description", "") or ""


def _generic_resolution_flags(kalshi_record, polymarket_record, *, label: str) -> list:
    flags: list = []
    poly_text = _poly_market_desc(polymarket_record)
    if poly_text:
        if not _LFP_RE.search(poly_text):
            flags.append(f"Polymarket US {label} description no longer mentions "
                        f"a fair-price fallback - resolution wording may have drifted")
        if not _UNCONDITIONAL_RE.search(poly_text):
            flags.append(f"Polymarket US {label} description no longer states the "
                        f"'settles definitively if already decided' clause - "
                        f"resolution wording may have drifted")

    kalshi_text = _kalshi_text(kalshi_record)
    if kalshi_text.strip() and not _LFP_RE.search(kalshi_text):
        flags.append(f"Kalshi {label} text no longer mentions a fair-price "
                    f"fallback - resolution wording may have drifted")

    return flags


def total_resolution_flags(kalshi_total, polymarket_total) -> list:
    return _generic_resolution_flags(kalshi_total, polymarket_total,
                                     label=f"total {kalshi_total.unit}")


def spread_resolution_flags(kalshi_spread, polymarket_spread) -> list:
    return _generic_resolution_flags(kalshi_spread, polymarket_spread,
                                     label=f"{kalshi_spread.unit} spread")


def set_winner_resolution_flags(kalshi_set_winner, polymarket_set_winner) -> list:
    return _generic_resolution_flags(kalshi_set_winner, polymarket_set_winner,
                                     label="set winner")
