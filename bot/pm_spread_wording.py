"""
Polymarket US's "covers a +/-L spread" description wording - found live
2026-10-09, when every Polymarket US spread market across every sport
started being rejected ("description did not match expected spread
wording": 2,158 CFB, 574 NFL, every MLB/tennis/NFL-1H/NFL-period spread).

OLD wording (what every spread normalizer here was built against):
    "...settle to Yes if <TEAM> wins by more than <L> ..."
    - always an unsigned "wins by more than", whichever way the slug's
      pos/neg suffix read.
NEW wording (confirmed live across MLB/CFB/NFL/NFL-1H/NFL-periods/tennis):
    "...settle to Yes if [the] <S> cover[s] a <+|-><L> <point|run|game|set>
     spread ..."
    and each physical marketSide's own `description` is the SIGNED line
    from that side's perspective ("+2.50" / "-2.50").

This is a SEMANTIC change, not a reword, so it is decoded here once,
carefully, and every spread normalizer calls it instead of re-deriving it:

    "S covers -L"  ==  "S wins by more than L"           (Yes = S covers)
    "S covers +L"  ==  NOT("other team wins by more than L")
                       (for half-point L - a margin can never equal L)

This codebase models every spread as "<TEAM> wins by more than <L>" (the
covering team, Kalshi's own phrasing). So:
    sign "-": covering team = S (the market's long/Yes side), cover_is_long = True
    sign "+": covering team = the OTHER team (the short/No side),
              cover_is_long = False
Equivalently: the physical side whose own description is "-L" always
belongs to the covering team. That gives a SECOND, independent signal, and
decode() rejects the market unless BOTH agree (description subject == the
long side's team, description sign == the long side's own signed line,
short side == the exact negation). A wrong decode here would pair two
non-equivalent contracts - the core risk in CLAUDE.md - so any
disagreement is a reject, never a guess.
"""

from __future__ import annotations

import re
from datetime import date

COVERS_RE = re.compile(
    r"settle to Yes if (?:the )?(?P<subject>.+?) covers? an? "
    r"(?P<sign>[+-])(?P<line>\d+(?:\.\d+)?) (?P<unit>point|run|game|set) spread",
    re.I,
)

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}

_DATE_RE = re.compile(
    r"scheduled for (?:(?P<y1>\d{4})-(?P<m1>\d{2})-(?P<d1>\d{2})"
    r"|(?P<mon>[A-Za-z]+)\.? (?P<d2>\d{1,2}), (?P<y2>\d{4}))",
)


def parse_scheduled_date(text: str) -> date | None:
    """First "scheduled for <date>" in a Polymarket US description. Handles
    "2026-10-11", "Oct 11, 2026" and "October 9, 2026" - all three are
    live, varying by sport."""
    m = _DATE_RE.search(text or "")
    if not m:
        return None
    try:
        if m["y1"]:
            return date(int(m["y1"]), int(m["m1"]), int(m["d1"]))
        month = _MONTHS.get(m["mon"][:3].lower())
        if not month:
            return None
        return date(int(m["y2"]), month, int(m["d2"]))
    except ValueError:
        return None


def _signed(value) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _team_texts(side: dict) -> set[str]:
    team = side.get("team") or {}
    return {str(v).strip().lower() for k, v in team.items()
            if isinstance(v, str) and v.strip()}


def decode(market: dict, unit: str, same_team=None,
           scope: str | None = None) -> tuple[dict | None, str | None]:
    """
    Decode one Polymarket US spread market in the "covers +/-L" wording.

    unit: the expected spread unit ("point", "run", "game", "set") - a
        different unit is a reject (e.g. a game spread showing up where a
        set spread is expected).
    scope: optional regex that must match IMMEDIATELY after "... spread"
        - pins which part of the game the spread covers (e.g. r" in the
        first half of the ", or r" in the (?!first|second|third|fourth)"
        for a full-game market), so a market for the wrong window is a
        reject even if its sportsMarketType were ever mislabeled.
    same_team: optional callable(subject_text, long_side_dict) -> bool, for
        sports whose description names a team differently from the side's
        team object (falls back to case-insensitive equality with any of
        the side team's string fields).

    Returns ({"subject", "sign", "line", "cover_is_long", "date"}, None)
    or (None, reason).
    """
    desc = market.get("description") or ""
    m = COVERS_RE.search(desc)
    if not m:
        return None, "description did not match expected 'covers a +/-L spread' wording"
    if m["unit"].lower() != unit:
        return None, f"spread unit {m['unit']!r} != expected {unit!r}"
    if scope is not None and not re.match(scope, desc[m.end():], re.I):
        return None, (f"spread scope {desc[m.end():m.end() + 40]!r} does not "
                      f"match expected {scope!r}")
    sign = m["sign"]
    line = float(m["line"])
    subject = m["subject"].strip()

    sides = {s.get("long"): s for s in market.get("marketSides") or []}
    if set(sides) != {True, False}:
        return None, "expected exactly one long and one short marketSide"
    long_side, short_side = sides[True], sides[False]

    long_val = _signed(long_side.get("description"))
    short_val = _signed(short_side.get("description"))
    if long_val is None or short_val is None:
        return None, (f"marketSide lines not signed numbers: "
                      f"{long_side.get('description')!r}/{short_side.get('description')!r}")
    desc_val = -line if sign == "-" else line
    if abs(long_val - desc_val) > 1e-9 or abs(short_val + long_val) > 1e-9:
        return None, (f"description line {sign}{line} disagrees with marketSide "
                      f"lines long={long_val} short={short_val}")

    # Two more independent signals, both confirmed live to agree with the
    # description: the market's structured (signed) `line` field, and the
    # slug's "-pos-"/"-neg-" segment.
    struct_line = _signed(market.get("line"))
    if struct_line is not None and abs(struct_line - desc_val) > 1e-9:
        return None, (f"description line {sign}{line} disagrees with market "
                      f"line field {struct_line}")
    slug = market.get("slug") or ""
    slug_sign = "+" if "-pos-" in slug else "-" if "-neg-" in slug else None
    if slug_sign is not None and slug_sign != sign:
        return None, f"description sign {sign} disagrees with slug {slug!r}"

    matches = subject.lower() in _team_texts(long_side)
    if not matches and same_team is not None:
        matches = bool(same_team(subject, long_side))
    if not matches:
        return None, (f"description subject {subject!r} is not the long "
                      f"(Yes) side's team")

    game_date = parse_scheduled_date(desc)
    if game_date is None:
        return None, "no parseable 'scheduled for <date>' in description"

    return {
        "subject": subject,
        "sign": sign,
        "line": line,
        "cover_is_long": sign == "-",
        "date": game_date,
    }, None
