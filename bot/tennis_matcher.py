"""
Tennis matcher — pairs a Kalshi tennis record with the Polymarket US
record for the same real match. Same strict shape as every other sport's
matcher here: group by match_key (already encodes tour + date + sorted
player pair, and line/set-number/subject-player where relevant - see
bot/tennis_ingest.py), REJECT anything ambiguous, FLAG anything not
auto-executable yet.

No home/away-style orientation flag is needed here (unlike moneyline in
every team sport) — tennis has no home/away, and both venues' match_key
already sorts the two players the same way, so an "orientation differs"
case can't arise structurally, not just because it hasn't been observed.

Each family's flag-building logic is a standalone function
(match_flags()/game_total_flags()/game_spread_flags()/set_winner_flags()/
set_spread_flags()/total_sets_flags()) so it can be re-called later on
live prices, not just once at match time — the same stale-flags-safe
pattern as every other sport's matcher, ready for a future
live_detector.py wiring pass (this build wires it in immediately, not
deferred — see bot/live_detector.py's TennisLive* classes).

**Known, accepted limitation, not engineered around**: because tennis
matches get rescheduled between days within a tournament far more
routinely than a team sport's fixed kickoff (see tennis_ingest.py's
scheduling-quirk note), the two venues' `occurrence_datetime`/`startTime`
can briefly disagree on which DATE a given match is on if one venue's
feed hasn't caught up to a very recent reschedule yet — since match_key
folds in that date, this could cause a real match to be MISSED for one
ingest cycle (both records land under different match_keys and never
meet) rather than mismatched. This is the safe failure direction (a
missed match, never a false match), so it's accepted rather than solved
with extra cross-referencing logic.
"""

import re
from dataclasses import dataclass, field
from datetime import date

from . import config
from .tennis_ingest import NormalizedMatch, NormalizedSetWinner, NormalizedSpread, NormalizedTotal
from .tennis_resolution import (match_resolution_flags, total_resolution_flags,
                                spread_resolution_flags, set_winner_resolution_flags)

# --------------------------------------------------------------------------
# REAL BUG found and fixed 2026-09-14: `record.flags` (set once by
# tennis_ingest.py's normalize_* functions, e.g. "julia riera: no live ask
# quoted") is an INGEST-TIME SNAPSHOT - live_detector.py's update_kalshi()/
# update_polymarket() refresh `.sides[...].ask` on every WebSocket tick but
# NEVER touch `.flags`, so a "no live ask quoted" note baked in because a
# rate-limited bbo() call came back empty at startup sat there FOREVER,
# even hours later once a real price had arrived - stapled onto an
# otherwise-fresh, correct DISAGREEMENT flag every single recompute().
# Confirmed live 2026-09-13/14: `tenniswtamatch|...|elina avanesyan-julia
# riera` carried "polymarket_us: julia riera: no live ask quoted" on every
# one of 1028 logged events across 90+ minutes, while the SAME record's
# `.sides["julia riera"].ask` was a genuine, live 0.55 the entire time
# (proven by the DISAGREEMENT flag computed from that very same live ask
# appearing right next to the stale note). This isn't tennis-specific -
# every sport's matcher here has the identical "for record in (k, p): for
# note in record.flags: ..." tail - it just became visible in tennis
# because tennis's ingest ran during the tail end of a Polymarket rate-
# limit ban (see bot/tennis_ingest.py's module docstring), so an unusually
# large fraction of tennis records got a false "no ask" note baked in at
# birth. `_fresh_venue_notes()` re-checks each ingest-time note against
# the record's CURRENT `.sides[...].ask` before re-surfacing it, so a note
# that's since been overtaken by a real live price stops appearing instead
# of persisting for the life of the process.
# --------------------------------------------------------------------------

_NO_ASK_NOTE_RE = re.compile(r"^(?P<who>.+?): no (?:live )?ask quoted")


def _fresh_venue_notes(record) -> list:
    """record.flags filtered to drop any '<side>: no (live) ask quoted'
    note whose side now HAS a live ask - see the module note above."""
    out = []
    for note in record.flags:
        m = _NO_ASK_NOTE_RE.match(note)
        if m:
            side = record.sides.get(m.group("who"))
            if side is not None and side.ask is not None:
                continue  # stale - a live ask has since arrived
        out.append(note)
    return out


@dataclass
class MatchedMatch:
    tour: str
    match_key: str
    match_date: date
    player_a: str
    player_b: str
    kalshi: NormalizedMatch
    polymarket: NormalizedMatch
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return f"tennis{self.tour}match|{self.match_date.isoformat()}|{self.player_a}-{self.player_b}"

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


@dataclass
class MatchReject:
    match_key: str
    reason: str


def match_flags(k: NormalizedMatch, p: NormalizedMatch, *,
                max_ask_gap: float | None = None) -> list:
    """Every flag check for one Kalshi/Polymarket match-winner pair, given
    their CURRENT `.sides[...].ask` values — see the module note above on
    why this must stay a standalone, re-callable function."""
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi match is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket match is missing a live ask on one side")

    for player in (k.player_a, k.player_b):
        ka = k.sides.get(player)
        pa = p.sides.get(player)
        if ka and pa and ka.ask is not None and pa.ask is not None:
            gap = abs(ka.ask - pa.ask)
            if gap > max_ask_gap:
                flags.append(
                    f"DISAGREEMENT {player} ask {gap * 100:.0f}c apart "
                    f"(Kalshi {ka.ask:.2f}, Polymarket {pa.ask:.2f}) "
                    f"- candidate lagging-book arb; verify the cheap "
                    f"quote is live")

    flags.extend(match_resolution_flags(k, p))

    for m in (k, p):
        for note in _fresh_venue_notes(m):
            flags.append(f"{m.venue}: {note}")

    return flags


def match_matches(kalshi_matches: list, polymarket_matches: list, *,
                  max_ask_gap: float | None = None) -> tuple:
    """Returns (matched, rejects). A match on only one venue is simply
    left out, not rejected."""
    k_by_key: dict = {}
    for m in kalshi_matches:
        k_by_key.setdefault(m.match_key, []).append(m)
    p_by_key: dict = {}
    for m in polymarket_matches:
        p_by_key.setdefault(m.match_key, []).append(m)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket matches share "
                f"this date + player pair - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.player_a, k.player_b} != {p.player_a, p.player_b}:
            rejects.append(MatchReject(
                key,
                f"player sets differ: Kalshi {k.player_a}/{k.player_b} vs "
                f"Polymarket {p.player_a}/{p.player_b}"))
            continue

        matched.append(MatchedMatch(
            tour=k.tour, match_key=key, match_date=k.match_date,
            player_a=k.player_a, player_b=k.player_b,
            kalshi=k, polymarket=p,
            flags=match_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


# --------------------------------------------------------------------------
# game total / total sets — identical shape, one shared implementation
# parametrized by `unit`, mirroring tennis_ingest.py's own choice not to
# duplicate these two families.
# --------------------------------------------------------------------------

@dataclass
class MatchedTotal:
    tour: str
    unit: str
    match_key: str
    match_date: date
    player_a: str
    player_b: str
    line: float
    kalshi: NormalizedTotal
    polymarket: NormalizedTotal
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return (f"tennis{self.tour}total{self.unit}|{self.match_date.isoformat()}|"
               f"{self.player_a}-{self.player_b}|{self.line}")

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def total_flags(k: NormalizedTotal, p: NormalizedTotal, *,
                max_ask_gap: float | None = None) -> list:
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []
    if not k.two_sided():
        flags.append(f"Kalshi total {k.unit} is missing a live ask on one side")
    if not p.two_sided():
        flags.append(f"Polymarket total {p.unit} is missing a live ask on one side")

    for side in ("over", "under"):
        ka = k.sides.get(side)
        pa = p.sides.get(side)
        if ka and pa and ka.ask is not None and pa.ask is not None:
            gap = abs(ka.ask - pa.ask)
            if gap > max_ask_gap:
                flags.append(
                    f"DISAGREEMENT {side} ask {gap * 100:.0f}c apart "
                    f"(Kalshi {ka.ask:.2f}, Polymarket {pa.ask:.2f}) "
                    f"- candidate lagging-book arb; verify the cheap "
                    f"quote is live")

    flags.extend(total_resolution_flags(k, p))

    for t in (k, p):
        for note in _fresh_venue_notes(t):
            flags.append(f"{t.venue}: {note}")

    return flags


def match_totals(kalshi_totals: list, polymarket_totals: list, *,
                 max_ask_gap: float | None = None) -> tuple:
    """A (match, line) on only one venue is simply left out, not rejected."""
    k_by_key: dict = {}
    for t in kalshi_totals:
        k_by_key.setdefault(t.match_key, []).append(t)
    p_by_key: dict = {}
    for t in polymarket_totals:
        p_by_key.setdefault(t.match_key, []).append(t)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket totals share this "
                f"key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.player_a, k.player_b} != {p.player_a, p.player_b} or k.line != p.line:
            rejects.append(MatchReject(
                key,
                f"total details differ: Kalshi {k.player_a}/{k.player_b}@{k.line} "
                f"vs Polymarket {p.player_a}/{p.player_b}@{p.line}"))
            continue

        matched.append(MatchedTotal(
            tour=k.tour, unit=k.unit, match_key=key, match_date=k.match_date,
            player_a=k.player_a, player_b=k.player_b, line=k.line,
            kalshi=k, polymarket=p,
            flags=total_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


# --------------------------------------------------------------------------
# game spread / set spread — identical shape, one shared implementation
# parametrized by `unit`.
# --------------------------------------------------------------------------

@dataclass
class MatchedSpread:
    tour: str
    unit: str
    match_key: str
    match_date: date
    player_a: str
    player_b: str
    player: str
    line: float
    kalshi: NormalizedSpread
    polymarket: NormalizedSpread
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return (f"tennis{self.tour}spread{self.unit}|{self.match_date.isoformat()}|"
               f"{self.player_a}-{self.player_b}|{self.player}|{self.line}")

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def spread_flags(k: NormalizedSpread, p: NormalizedSpread, *,
                 max_ask_gap: float | None = None) -> list:
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []
    if not k.two_sided():
        flags.append(f"Kalshi {k.unit} spread is missing a live ask on one side")
    if not p.two_sided():
        flags.append(f"Polymarket {p.unit} spread is missing a live ask on one side")

    for side in ("cover", "no_cover"):
        ka = k.sides.get(side)
        pa = p.sides.get(side)
        if ka and pa and ka.ask is not None and pa.ask is not None:
            gap = abs(ka.ask - pa.ask)
            if gap > max_ask_gap:
                flags.append(
                    f"DISAGREEMENT {side} ask {gap * 100:.0f}c apart "
                    f"(Kalshi {ka.ask:.2f}, Polymarket {pa.ask:.2f}) "
                    f"- candidate lagging-book arb; verify the cheap "
                    f"quote is live")

    flags.extend(spread_resolution_flags(k, p))

    for s in (k, p):
        for note in _fresh_venue_notes(s):
            flags.append(f"{s.venue}: {note}")

    return flags


def match_spreads(kalshi_spreads: list, polymarket_spreads: list, *,
                  max_ask_gap: float | None = None) -> tuple:
    """A (subject player, line) on only one venue is simply left out."""
    k_by_key: dict = {}
    for s in kalshi_spreads:
        k_by_key.setdefault(s.match_key, []).append(s)
    p_by_key: dict = {}
    for s in polymarket_spreads:
        p_by_key.setdefault(s.match_key, []).append(s)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket spreads share this "
                f"key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if ({k.player_a, k.player_b} != {p.player_a, p.player_b}
                or k.player != p.player or k.line != p.line):
            rejects.append(MatchReject(
                key,
                f"spread details differ: Kalshi {k.player_a}/{k.player_b} "
                f"{k.player}+{k.line} vs Polymarket {p.player_a}/{p.player_b} "
                f"{p.player}+{p.line}"))
            continue

        matched.append(MatchedSpread(
            tour=k.tour, unit=k.unit, match_key=key, match_date=k.match_date,
            player_a=k.player_a, player_b=k.player_b, player=k.player, line=k.line,
            kalshi=k, polymarket=p,
            flags=spread_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


# --------------------------------------------------------------------------
# set winner
# --------------------------------------------------------------------------

@dataclass
class MatchedSetWinner:
    tour: str
    set_number: int
    match_key: str
    match_date: date
    player_a: str
    player_b: str
    kalshi: NormalizedSetWinner
    polymarket: NormalizedSetWinner
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return (f"tennis{self.tour}setwinner|{self.match_date.isoformat()}|"
               f"{self.player_a}-{self.player_b}|{self.set_number}")

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def set_winner_flags(k: NormalizedSetWinner, p: NormalizedSetWinner, *,
                     max_ask_gap: float | None = None) -> list:
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []
    if not k.two_sided():
        flags.append("Kalshi set winner is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket set winner is missing a live ask on one side")

    for player in (k.player_a, k.player_b):
        ka = k.sides.get(player)
        pa = p.sides.get(player)
        if ka and pa and ka.ask is not None and pa.ask is not None:
            gap = abs(ka.ask - pa.ask)
            if gap > max_ask_gap:
                flags.append(
                    f"DISAGREEMENT {player} ask {gap * 100:.0f}c apart "
                    f"(Kalshi {ka.ask:.2f}, Polymarket {pa.ask:.2f}) "
                    f"- candidate lagging-book arb; verify the cheap "
                    f"quote is live")

    flags.extend(set_winner_resolution_flags(k, p))

    for r in (k, p):
        for note in _fresh_venue_notes(r):
            flags.append(f"{r.venue}: {note}")

    return flags


def match_set_winners(kalshi_set_winners: list, polymarket_set_winners: list, *,
                      max_ask_gap: float | None = None) -> tuple:
    k_by_key: dict = {}
    for sw in kalshi_set_winners:
        k_by_key.setdefault(sw.match_key, []).append(sw)
    p_by_key: dict = {}
    for sw in polymarket_set_winners:
        p_by_key.setdefault(sw.match_key, []).append(sw)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket set winner markets "
                f"share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.player_a, k.player_b} != {p.player_a, p.player_b}:
            rejects.append(MatchReject(
                key,
                f"player sets differ: Kalshi {k.player_a}/{k.player_b} vs "
                f"Polymarket {p.player_a}/{p.player_b}"))
            continue

        matched.append(MatchedSetWinner(
            tour=k.tour, set_number=k.set_number, match_key=key,
            match_date=k.match_date, player_a=k.player_a, player_b=k.player_b,
            kalshi=k, polymarket=p,
            flags=set_winner_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects
