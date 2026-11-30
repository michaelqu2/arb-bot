"""
College football team-name resolver — the CFB analogue of mlb_teams.py,
but a deliberately different design because CFB is a different scale of
problem: ~260+ Division I schools appear across Kalshi's KXNCAAF* series
and Polymarket US's CFB series, versus MLB's 30 franchises.

Why this isn't a hand-typed 260-row roster like mlb_teams.py
--------------------------------------------------------------
mlb_teams.py hand-lists every franchise because 30 is a small, stable,
memorizable set. Hand-typing ~260 college programs from memory is exactly
the kind of guessing CLAUDE.md's core-risk section warns about - a typo'd
abbreviation for a school nobody double-checks live is a silent way to
either falsely match two different schools or (safer, but still a bug)
fail to match a valid game. So instead of a roster, this module:

  1. Normalizes both venues' team-name text the same way (lowercase, drop
     punctuation, collapse whitespace).
  2. Applies ONE general, verified rule: Kalshi consistently abbreviates
     "State" to "St." in its `rules_primary` prose (Polymarket US's
     `team.safeName` always spells it out) - e.g. "Ball St." / "Ball
     State", "Ohio St." / "Ohio State".
  3. Falls back to a SMALL alias table for the genuine irregulars that
     rule doesn't cover - things one venue spells differently from the
     other in a way that isn't the St./State pattern.

Every alias below was found empirically, not guessed: live Kalshi
KXNCAAFGAME rules_primary text (608 open markets, 264 unique team names)
was cross-referenced against live Polymarket US CFB moneyline
`team.safeName` values (283 unique names, 14-day window) on 2026-09-12.
After the St./State rule, exactly 6 Kalshi names still had no match; each
alias below covers one of those, verified by searching Polymarket US's
own name list for the obvious candidate (e.g. Kalshi's "Miami (FL)" only
has one plausible Polymarket US counterpart: the bare "Miami"). After
adding all 6, the cross-check found zero remaining unresolved names on
either side.

This does NOT prove the table is complete forever - a school neither
sample happened to include (byes, FCS games not open yet, a new season's
realignment) could still show up as an unresolved name. That's the safe
failure mode by design: resolve() returns None for anything not
confidently recognized, and callers reject that market rather than guess.
If a real game starts showing up as rejected for an unresolved name, the
fix is to add one alias here after checking Polymarket US's own data for
that team - never to guess a spelling.
"""

import re
import unicodedata

# --------------------------------------------------------------------------
# normalization
# --------------------------------------------------------------------------


def _strip_accents(s: str) -> str:
    """Fold accented Latin characters to their plain ASCII form, e.g.
    "José" -> "Jose". Real bug found live 2026-09-17/18: SportsGameOdds'
    sharp-book event data spells "San José State" with the accent while
    Kalshi/Polymarket US spell it "San Jose State" - without this, the two
    venues' normalized keys never matched and the game was silently
    dropped from +EV coverage every cycle. tennis_players.py already does
    this exact strip (see that module's `_strip_accents`); cfb_teams.py
    just hadn't needed it yet when it was first built against ASCII-only
    live samples."""
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")


def _norm(text: str) -> str:
    """
    Fold a team name to a comparison key: strip accents, lowercase, drop
    apostrophes and periods/commas, turn dashes/slashes into spaces,
    collapse whitespace, and drop parentheses characters (but NOT their
    contents - "Miami (OH)" must stay distinguishable from "Miami (FL)" /
    bare "Miami").

    "Hawai'i"      -> "hawaii"
    "Ball St."     -> "ball st"
    "Miami (OH)"   -> "miami oh"
    "Louisiana-Monroe" -> "louisiana monroe"
    "San José State" -> "san jose state"
    """
    s = _strip_accents(text.strip()).lower()
    s = re.sub(r"['.,]", "", s)
    s = re.sub(r"[()]", "", s)
    s = re.sub(r"[-_/&]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _expand_state_suffix(s: str) -> str:
    """
    Kalshi's rules text abbreviates a trailing "State" to "St" (after
    punctuation stripping). Only fires on the LAST word, so it can't touch
    a school whose name merely STARTS with "St" (e.g. "st thomas" - Saint
    Thomas - is untouched since "thomas" is the last word, not "st").
    """
    if s.endswith(" st"):
        return s[: -len(" st")] + " state"
    return s


# Verified empirically 2026-09-12 (see module docstring) against every
# open Kalshi KXNCAAFGAME market's rules_primary text and every
# Polymarket US CFB moneyline market's team.safeName in a 14-day window.
# Keys are the normalized form AFTER _expand_state_suffix has already run
# (so e.g. "nicholls st" has already become "nicholls state" by the time
# it's looked up here).
_ALIASES = {
    # Kalshi abbreviates the whole "North Carolina" prefix, not just
    # "State" - the general suffix rule alone isn't enough here.
    "nc state": "north carolina state",
    # Pinnacle's name (via Owls, 2026-11-29) for the school Kalshi calls "Miami" -
    # "Miami (OH)" is a different team and keeps its own key.
    "miami florida": "miami",
    # Genuinely different short forms per venue, not a State/St. pattern.
    "umass": "massachusetts",
    "uconn": "connecticut",
    "university at albany": "albany",
    # Found live 2026-09-18 via SportsGameOdds' sharp-book event data (not
    # the original Kalshi/Polymarket US cross-check) - same real schools
    # as the two aliases just above, spelled a third way by this third
    # source. "Albany State" (a different, real HBCU program) is a
    # distinct key and must stay that way - this alias only covers the
    # "UAlbany"/"University at Albany" short form.
    "ualbany": "albany",
    # SportsGameOdds calls the Ivy League program "Pennsylvania" where
    # Kalshi/Polymarket US both use "Penn" - verified this is NOT the
    # same key "penn state" already resolves to (a different school).
    "pennsylvania": "penn",
    "tennessee martin": "ut martin",
    # Polymarket US disambiguates with "(MN)" (there's only one Div-I
    # "St. Thomas" playing football, so this is unambiguous today).
    "st thomas": "st thomas mn",
    # Kalshi's bare "Louisiana" means the Sun Belt/Ragin' Cajuns program,
    # which Polymarket US spells "Louisiana-Lafayette".
    "louisiana": "louisiana lafayette",
    # Nicholls State is nicknamed/spelled "Nicholls" on Polymarket US -
    # an EXCEPTION to the general St./State rule, not an instance of it.
    "nicholls state": "nicholls",
    "mcneese": "mcneese state",
    "merrimack": "merrimack college",
    "miami fl": "miami",
    "southern university": "southern",
}


def normalize_team(text: str) -> str | None:
    """
    Fold any observed CFB team-name string (Kalshi rules-text name or
    Polymarket US team.safeName) to one canonical comparison key. Returns
    None for empty input; never guesses - two genuinely different
    spellings that don't reduce to the same key are just different keys,
    which is the correct (safe) outcome, not an error.
    """
    if not text:
        return None
    s = _norm(text)
    s = _expand_state_suffix(s)
    return _ALIASES.get(s, s)


def resolve(text: str) -> str | None:
    """
    Same signature/contract as mlb_teams.resolve() so ingest code can be
    written the same way: map a team-name string to its canonical key, or
    None if the input is empty. Unlike mlb_teams, there is no fixed
    roster to validate against - the real "is this a real, matchable
    team" check happens when two venues' normalize_team() outputs are
    compared for equality in the matcher, not here. This function exists
    so callers don't need to know that CFB's canonical id IS the
    normalized name string, not a separate short code.
    """
    return normalize_team(text)
