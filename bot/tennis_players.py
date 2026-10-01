"""
Tennis player-name resolver — the tennis analogue of bot/mlb_teams.py
(hand-typed roster) and bot/cfb_teams.py (normalize + small alias table).

Tennis needed a THIRD design, different from both precedents: there is no
fixed roster at all (thousands of active ATP/WTA players, turning over
every season — nothing like MLB's stable 30 teams or even CFB's ~260
schools), so a hand-typed table is out. Unlike CFB, there's also no
systematic abbreviation rule to apply (Kalshi and Polymarket US both use
the player's plain full name, not a school-name-with-abbreviations
convention) — so `resolve()` here is NORMALIZE ONLY, no alias table
needed for the common case.

Confirmed live 2026-09-13, cross-referencing every ATP+WTA player name
appearing in currently-open Kalshi matches (42 names, parsed from
`rules_primary`'s "If <player> wins the..." clause) against every
currently-listed Polymarket US ATP+WTA player name (244 names, from each
event's `teams[].safeName`): both venues render names in the SAME plain
form with NO accents/diacritics (e.g. "Valdmannova", "Salkova" — not
"Valdmannová"/"Šalková") — so a defensive unicodedata NFKD strip is kept
for safety, but isn't actually needed to explain any live mismatch found.
39 of 42 Kalshi names matched an exact normalized Polymarket name
immediately. The 3 that didn't were NOT spelling differences at all —
they were MIDDLE NAME inconsistency, in BOTH directions:
  - Kalshi "Nauhany Vitoria Leme Da Silva" vs Polymarket "Nauhany Leme Da
    Silva" (Polymarket drops a middle name Kalshi keeps)
  - Kalshi "Victoria Luiza Barros" vs Polymarket "Victoria Barros" (same
    direction)
  - Kalshi "Carolina Alves" vs Polymarket "Carolina M. Alves" (the
    OPPOSITE direction — Polymarket ADDS a middle initial Kalshi doesn't
    have)
Because the direction isn't consistent, no single "always drop/keep the
middle name" rule works — but a FIRST-token + LAST-token canonical key
(ignoring everything in between) resolves all three cases at once, since
it happens to be a general rule about how these players are consistently
identified by their first and last name, not a memorized exception per
player the way CFB's alias table is. `resolve()` uses that as the
canonical key, with a small ALIASES override table (currently empty —
seeded structurally, ready for the first genuine exception, e.g. a
hyphenated or multi-word surname that this reduction handles wrong) for
whatever future case the first+last rule doesn't cover, mirroring
cfb_teams.py's exact "normalize + verified alias" precedent.

**Known, accepted limitation, not a guess**: a first+last reduction could
theoretically collide two different real players who share both a first
and a last name but differ only by a middle name/initial (the reverse of
what actually happened in the 3 cases found) — the safe way this could go
wrong is a FALSE match, not a missed one. This is the same class of
residual risk CLAUDE.md already accepts for CFB's normalize-not-guess
design; call it out in a match_key collision test rather than pretend it
can't happen. Two players sharing an exact first+last name inside the
same currently-open event pool has not been observed live.
"""

from __future__ import annotations

import re
import unicodedata

# Seeded empty on purpose — see the module docstring. Add an entry only
# after finding a REAL cross-venue name that the first+last reduction
# gets wrong (key: the raw normalized full name that fails; value: the
# canonical key to use instead).
ALIASES: dict[str, str] = {}


def _strip_accents(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")


def normalize_full(name: str) -> str:
    """Full-name normalized form: accent-stripped, lowercased, punctuation
    collapsed to single spaces. Not the match key by itself (see
    resolve()) — exposed for tests and for anyone needing the whole name."""
    s = _strip_accents(name or "")
    s = re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()
    return s


def resolve(name: str | None) -> str | None:
    """
    Canonical player key: normalized FIRST token + normalized LAST token
    of the name, dropping any middle names/initials. Returns None for an
    empty/unparseable name — callers must reject, not guess, exactly like
    mlb_teams.resolve()/cfb_teams.resolve().
    """
    if not name:
        return None
    full = normalize_full(name)
    if not full:
        return None
    if full in ALIASES:
        return ALIASES[full]
    tokens = full.split(" ")
    if len(tokens) == 1:
        return tokens[0]
    return f"{tokens[0]} {tokens[-1]}"
