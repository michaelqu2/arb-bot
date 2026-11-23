"""
Reconstructs the traditional, SIGNED "covers the spread" price for Kalshi
NFL/CFB spread markets, for +EV comparison against sharp-book consensus
only. Added 2026-09-15 after a real, live-confirmed finding (Michael:
"lets see" -> "yes dig it in first", on a persistent ~20-30 percentage
point "edge" showing up on nearly every NFL/CFB spread row).

**The real finding, not a data-quality issue**: Kalshi's spread markets
are a LADDER of "does TEAM win by more than N points" contracts — one
market per (team, N). For the FAVORITE, that phrasing genuinely IS the
standard spread bet ("Chiefs -6.5" == "Chiefs wins by more than 6.5").
For the UNDERDOG, it is NOT: "Colts wins by more than 6.5" is a genuine
longshot (an outright blowout win), completely different from the
standard underdog bet ("Colts +6.5" == Colts loses by fewer than 6.5
points, or wins by any amount). Kalshi does not sell a "Colts +6.5"
contract directly at all — only the "wins by more than N" ladder, for
BOTH teams.

Confirmed live (Colts @ Chiefs, 2026-09-20, line 6.5): Kalshi's own
Colts-side ask was $0.14 (correctly pricing the longshot "Colts wins by
7+" proposition — internally consistent with the rest of that team's
own ladder, e.g. $0.09 at line 9.5, $0.04 at line 14.5). Meanwhile
Circa+BetOnline's devigged consensus said the STANDARD "Colts +6.5
covers" is a genuine ~49.6% coinflip — the expected shape for a
well-set line. These are simply two different bets that happen to share
a (team, line) label — comparing them produced a fake "+35 point edge"
on this one match alone, and the same shape on nearly every other
matched NFL/CFB spread row that day.

**Why the favorite side ALSO never matched (a second, related effect)**:
bot/sharp_ingest.py stores SIGNED lines from the book's own reported
spread (confirmed live: home=-6.5, away=+6.5 for this exact game) — but
bot/nfl_ingest.py's/bot/cfb_ingest.py's Kalshi spread records store only
the UNSIGNED magnitude (parsed from "wins by more than 6.5", which has
no sign at all). Kalshi's favorite-side match_key ("chiefs|6.5") can
never equal sharp's favorite match_key ("chiefs|-6.5") — so the favorite
side silently never finds sharp coverage either (treated by
bot/ev_matcher.py's match_against_sharp() as "no sharp counterpart", the
same as any other genuinely-unmatched market — not an error, just wrong
in this specific case). Only the underdog side ever accidentally lined
up in sign (Colts +6.5 kalshi == Colts +6.5 sharp), which is exactly why
100% of the observed "opportunities" were underdog-side mismatches, not
a roughly-even mix of both sides.

**The fix**: the traditional signed "TEAM covers ±L" price, for EITHER
team, is always derivable from the OTHER team's own raw Kalshi ticker at
the same magnitude L, because the two teams' game margins are exact
negatives of each other:

    team_A covers +L  ==  NOT(team_B wins by more than L)
                       ==  team_B's own "no_cover" side (Kalshi already
                           quotes this directly - a real no_ask/no_bid,
                           not a derived 1-minus-yes-ask)
    team_A covers -L   ==  team_A's own "cover" side, UNCHANGED
                           (this is exactly what "wins by more than L"
                           already means for the favorite - no fix needed
                           for the VALUE, only for the match_key's sign
                           so it can actually find sharp's -L record)

For each (game, |line|) pair where BOTH teams have their own raw Kalshi
ticker, this emits all four signed combinations (team_A@+L, team_A@-L,
team_B@+L, team_B@-L). Only ONE of a team's two signed variants will
ever find a sharp counterpart (sharp only ever quotes a team at ONE
sign - the market's real line) - the other is harmless, unmatched
output, exactly like any other Kalshi line with no sharp coverage.
Reusing bot/ev_matcher.match_against_sharp()'s EXISTING "no sharp
coverage is silently skipped" behavior this way means no new join logic
is needed at all - just correctly-signed candidate records to feed it.

A (game, |line|) pair where only ONE team has a raw Kalshi ticker at
that magnitude is DROPPED, never guessed - matching every other
ingest/match discipline in this project.

**Scoped deliberately narrow**: only wired into bot/ev_registry.py's
VENUE_INGEST for ("nfl","spread")/("cfb","spread") - the +EV pipeline
specifically (bot/ev_main.py, bot/ev_live.py, bot/ev_executor.py all
share that one registry). The cross-venue ARB pipeline
(bot/main.py/bot/live_detector.py) calls bot/nfl_ingest.ingest_spreads()/
bot/cfb_ingest.ingest_spreads() directly and is completely untouched -
this fix is specific to comparing against SHARP data's signed-line
convention, not a claim that the arb side has the same issue (Polymarket
US's own spread market is a single genuine two-sided "covers" contract,
not a magnitude ladder - see the Spread architecture bullet in
CLAUDE.md - so this sign mismatch is Kalshi-vs-sharp specific).

**Known follow-up, not yet needed**: a reconstructed record's `ref`
points at the COUNTERPART team's ticker (the contract you'd actually
have to trade - buying NO on it, not YES on the named team's own
ticker) and carries a flag saying so. bot/executor.py's
`_place_kalshi_order` currently always sends "yes" - if real Kalshi
order placement is ever built (still deliberately unimplemented
project-wide), it will need to special-case this flag to send "no"
instead. DRY_RUN's `_dry_run_order` doesn't reference side at all, so
this is not a live risk today.
"""

from __future__ import annotations

import dataclasses
from collections import defaultdict

RECONSTRUCTED_FLAG = (
    "reconstructed: this side's price comes from the OTHER team's own "
    "Kalshi market (see bot/ev_spread_reconstruct.py) - .ref points at "
    "the contract you'd actually need to trade (NO, not YES)"
)


def reconstruct_kalshi_spread_covers(
    kalshi_records: list, match_key_fn, game_key_fn,
) -> list:
    """
    kalshi_records: bot.nfl_ingest.NormalizedSpread-shaped records (or
    bot.cfb_ingest's identically-shaped equivalent) from ingest_spreads().
    match_key_fn/game_key_fn: that sport's own `_spread_match_key`/
    `_spread_game_key` module functions, reused as-is (never
    re-implemented) so the produced match_key format is byte-identical to
    what bot/sharp_ingest.py already generates for the same sport.

    Returns a NEW list of records (never mutates the input) - up to four
    per (game, |line|) pair that has both teams' raw tickers, using the
    same dataclass type as the input records.
    """
    by_key: dict = defaultdict(dict)
    for r in kalshi_records:
        key = (r.game_date, frozenset((r.away, r.home)), abs(r.line))
        by_key[key][r.team] = r

    out: list = []
    for (game_date, _teams, mag), by_team in by_key.items():
        if len(by_team) != 2:
            continue  # no same-line counterpart for the other team - drop, don't guess
        (team_a, rec_a), (team_b, rec_b) = by_team.items()
        out.append(_own_signed(rec_a, -mag, match_key_fn, game_key_fn))
        out.append(_own_signed(rec_b, -mag, match_key_fn, game_key_fn))
        out.append(_swapped_signed(rec_a, rec_b, +mag, match_key_fn, game_key_fn))
        out.append(_swapped_signed(rec_b, rec_a, +mag, match_key_fn, game_key_fn))
    return out


def _own_signed(rec, signed_line, match_key_fn, game_key_fn):
    """rec's own raw sides are ALREADY the correct "covers <signed_line>"
    price when signed_line is negative (== "wins by more than |line|",
    exactly rec's own ticker's real meaning) - only the line/match_key
    sign needs fixing so it can find sharp's own negative-line record."""
    return dataclasses.replace(
        rec,
        line=signed_line,
        match_key=match_key_fn(rec.game_date, rec.team, signed_line),
        game_key=game_key_fn(rec.game_date, rec.away, rec.home, rec.team, signed_line),
    )


def _swapped_signed(rec, other, signed_line, match_key_fn, game_key_fn):
    """rec's team's TRUE "covers <signed_line>" (positive) price is the
    OTHER team's own no_cover/cover sides, swapped - see this module's
    docstring for the derivation. ref intentionally comes from `other`
    (the contract that would actually need to be traded), not from
    `rec` - see the "Known follow-up" note above."""
    other_cover = other.sides["cover"]
    other_no_cover = other.sides["no_cover"]
    new_sides = {
        # kalshi_side is explicitly re-pinned here, not just carried over
        # from `other`'s own sides: rec's team's "cover" trades through
        # OTHER's "no_cover" contract, i.e. you must BUY NO on other's
        # ticker to realize it (other_no_cover.kalshi_side is already
        # "no" by construction, but pinning it explicitly makes the
        # swap's intent obvious rather than relying on that coincidence).
        # Symmetrically, rec's "no_cover" trades through OTHER's own
        # "cover" contract - BUY YES on other's ticker.
        "cover": dataclasses.replace(other_no_cover, side="cover", kalshi_side="no"),
        "no_cover": dataclasses.replace(other_cover, side="no_cover", kalshi_side="yes"),
    }
    return dataclasses.replace(
        rec,
        line=signed_line,
        sides=new_sides,
        match_key=match_key_fn(rec.game_date, rec.team, signed_line),
        game_key=game_key_fn(rec.game_date, rec.away, rec.home, rec.team, signed_line),
        flags=list(rec.flags) + [RECONSTRUCTED_FLAG],
    )


# --------------------------------------------------------------------------
# Polymarket US spreads (added 2026-10-21)
# --------------------------------------------------------------------------
# Same convention problem as Kalshi's ladder, found 2026-10-21 while wiring
# the Pinnacle paper test: since the 2026-10-09 wording change every
# Polymarket spread normalizer decodes "S covers -/+L" into this codebase's
# UNSIGNED "<TEAM> wins by more than L" shape (bot/pm_spread_wording.py) -
# good for arb (Kalshi uses the same shape), wrong for +EV, whose sharp
# records are SIGNED ("team|-6.5" / "team|+6.5"). Unconverted, the favorite
# side never matched, and "dog|6.5" (dog wins by MORE than 6.5) could match
# sharp's "dog|+6.5" (dog loses by less than 6.5, or wins) - a different bet.
# Unlike Kalshi, one Polymarket market already prices both teams (it is a
# genuine two-sided cover/no-cover contract), so no second market is needed.

def sign_polymarket_spreads(pm_records: list, match_key_fn, game_key_fn) -> list:
    """Each Polymarket "TEAM wins by more than L" record becomes two signed
    records: TEAM covers -L (same sides) and OTHER covers +L (cover/no_cover
    swapped, cover_is_long flipped so bot/ev_executor.py buys the right
    physical side). Returns new records; never mutates the input."""
    out = []
    for rec in pm_records:
        mag = abs(rec.line)
        other = rec.home if rec.team == rec.away else rec.away
        if rec.team not in (rec.away, rec.home) or "cover" not in rec.sides or "no_cover" not in rec.sides:
            continue
        out.append(dataclasses.replace(
            rec, line=-mag,
            match_key=match_key_fn(rec.game_date, rec.team, -mag),
            game_key=game_key_fn(rec.game_date, rec.away, rec.home, rec.team, -mag)))
        flipped = None if rec.cover_is_long is None else not rec.cover_is_long
        out.append(dataclasses.replace(
            rec, team=other, line=mag, cover_is_long=flipped,
            sides={"cover": dataclasses.replace(rec.sides["no_cover"], side="cover"),
                   "no_cover": dataclasses.replace(rec.sides["cover"], side="no_cover")},
            match_key=match_key_fn(rec.game_date, other, mag),
            game_key=game_key_fn(rec.game_date, rec.away, rec.home, other, mag)))
    return out
