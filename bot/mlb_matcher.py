"""
MLB matcher — pairs a Kalshi game with the Polymarket game for the same
real-world matchup, working from the canonical `NormalizedGame` records
that `bot/mlb_ingest.py` produces.

The rule is still strict and structured (same reasoning as always for
sports): two games pair only if they have the exact same team pair and the
exact same ET calendar date. That equality is already encoded in
`NormalizedGame.match_key`, so matching here is: group by key, then run a
set of sanity checks and REJECT or FLAG anything that isn't clean.

  reject  -> the two games are not safe to treat as one bet at all
             (doubleheader ambiguity, team-set mismatch)
  flag    -> paired, but not auto-executable yet: a side has no live
             price, the home/away orientation differs, the resolution
             rules text drifted, OR the venues disagree on the price.

A price DISAGREEMENT flag is not a rejection. For MLB moneylines the
resolution rules are verified equivalent (bot/mlb_resolution.py), so a
sharp gap is most likely one book lagging a live-game move — that is the
arb, not a trap. It's flagged only because a single snapshot can't tell a
real lagging quote (fillable, will converge) from a stale/phantom one
(not fillable, or a rules problem after all). `tradeable()` stays False
until we have a way to confirm the cheap quote is live; `bot/report.py`
measures, per disagreement window, whether it converged or persisted.
"""

import re
from dataclasses import dataclass, field
from datetime import date

from . import config
from .mlb_ingest import (NormalizedGame, NormalizedTotal, NormalizedSpread,
                         NormalizedF5Winner, NormalizedF5Total, NormalizedF5Spread,
                         NormalizedTeamTotal, NormalizedExtras)
from .mlb_resolution import (resolution_mismatch_flags,
                             total_resolution_mismatch_flags,
                             spread_resolution_mismatch_flags,
                             f5_winner_resolution_mismatch_flags,
                             f5_total_resolution_mismatch_flags,
                             f5_spread_resolution_mismatch_flags,
                             team_total_resolution_mismatch_flags,
                             extras_resolution_mismatch_flags)

# --------------------------------------------------------------------------
# REAL BUG found and fixed 2026-09-14, discovered in tennis but confirmed to
# apply here identically: `record.flags` (set once by mlb_ingest.py's
# normalize_* functions, e.g. "SD: no live ask quoted") is an INGEST-TIME
# SNAPSHOT — live_detector.py's update_kalshi()/update_polymarket() refresh
# `.sides[...].ask` on every WebSocket tick but never touch `.flags`, so a
# "no live ask quoted" note baked in because the market had no live ask at
# the moment `bot.main`/`live_detector` first ingested it sits there
# FOREVER, even once a real price has arrived — stapled onto an otherwise-
# fresh, correct DISAGREEMENT flag on every single recompute(). See
# bot/tennis_matcher.py's identical fix for the concrete live example (a
# tennis match logged the stale note on 1028 consecutive events across 90+
# minutes while its own DISAGREEMENT flag, computed from that same now-live
# price, proved the ask had been real the whole time). `_fresh_venue_notes()`
# re-checks each ingest-time note against the record's CURRENT
# `.sides[...].ask` before re-surfacing it.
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
class MatchedGame:
    match_key: str
    game_date: date
    away: str                 # canonical code, Kalshi's orientation
    home: str
    kalshi: NormalizedGame
    polymarket: NormalizedGame
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return f"mlb|{self.game_date.isoformat()}|{self.away}@{self.home}"

    def tradeable(self) -> bool:
        """
        Safe to hand to the executor: no flags at all, and both venues have
        a live two-sided market. Anything less is log-only.
        """
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


@dataclass
class MatchReject:
    match_key: str
    reason: str


def _implied_home_prob(game: NormalizedGame) -> float | None:
    """
    The probability this venue is implicitly assigning to the home team,
    from its two asks normalized to sum to 1. Rough (asks include the
    spread and the vig) but good enough to catch venues that flatly
    disagree about who is favored.
    """
    home = game.sides.get(game.home)
    away = game.sides.get(game.away)
    if not home or not away or home.ask is None or away.ask is None:
        return None
    total = home.ask + away.ask
    if total <= 0:
        return None
    return home.ask / total


def game_flags(k: NormalizedGame, p: NormalizedGame, *,
              max_odds_disagreement: float | None = None) -> list:
    """
    Every flag check for one Kalshi/Polymarket moneyline pair, given their
    CURRENT `.sides[...].ask` values. Factored out of match_games() so it
    can be called again later, not just once at match time — see
    bot/live_detector.py, which re-derives flags on every live price tick
    instead of trusting the snapshot taken when the stream first connected
    (a stale-quote gap that grows for hours would otherwise never get
    flagged, since match_games() only ran once at startup).
    """
    if max_odds_disagreement is None:
        max_odds_disagreement = config.MAX_VENUE_ODDS_DISAGREEMENT

    flags: list = []

    if (k.away, k.home) != (p.away, p.home):
        flags.append(
            f"home/away orientation differs (Kalshi {k.away}@{k.home}, "
            f"Polymarket {p.away}@{p.home}); using Kalshi's")

    if not k.two_sided():
        flags.append("Kalshi market is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket market is missing a live ask on one side")

    # A venue disagreement is NOT automatically bad — for MLB
    # moneylines the resolution rules are verified equivalent
    # (bot/mlb_resolution.py), so a sharp gap is most likely one book
    # lagging a live-game move, which is the whole point of the arb.
    # But we flag it because a snapshot can't tell a real lagging quote
    # from a stale/phantom one you can't fill: `tradeable()` stays
    # False, and the report tracks whether each gap converges (real) or
    # persists (stale/structural).
    ik = _implied_home_prob(k)
    ip = _implied_home_prob(p)
    if ik is not None and ip is not None:
        gap = abs(ik - ip)
        if gap > max_odds_disagreement:
            flags.append(
                f"DISAGREEMENT {gap * 100:.0f}pt on the odds "
                f"(Kalshi home ~{ik * 100:.0f}%, Polymarket ~{ip * 100:.0f}%)"
                f" - candidate lagging-book arb; verify the cheap quote is live")

    # The implied-prob gap above is blind to disagreement buried in a
    # near-zero underdog price (Kalshi 0.04 vs PM US 0.10 barely moves
    # it). Flag a large per-team ask gap directly.
    for team in (k.away, k.home):
        ka = k.sides.get(team)
        pa = p.sides.get(team)
        if ka and pa and ka.ask is not None and pa.ask is not None:
            if abs(ka.ask - pa.ask) > config.MAX_VENUE_ASK_GAP:
                flags.append(
                    f"DISAGREEMENT {team} ask {abs(ka.ask - pa.ask) * 100:.0f}c apart "
                    f"(Kalshi {ka.ask:.2f}, Polymarket {pa.ask:.2f}) "
                    f"- candidate lagging-book arb; verify the cheap quote is live")

    # the resolution rules must still match the reviewed template
    # (see bot/mlb_resolution.py — the known tail-risk divergence is
    # expected and not flagged here; drift from the template is)
    flags.extend(resolution_mismatch_flags(k, p))

    # carry through the per-venue data-quality notes from ingestion
    for game in (k, p):
        for note in _fresh_venue_notes(game):
            flags.append(f"{game.venue}: {note}")

    return flags


def match_games(kalshi_games: list, polymarket_games: list, *,
                max_odds_disagreement: float | None = None) -> tuple:
    """
    kalshi_games / polymarket_games: lists of NormalizedGame (one venue each).
    Returns (matched, rejects) — list[MatchedGame], list[MatchReject].

    Games that appear on only one venue are simply left out (not rejected)
    — that's the normal case, not an error.
    """
    k_by_key: dict = {}
    for game in kalshi_games:
        k_by_key.setdefault(game.match_key, []).append(game)
    p_by_key: dict = {}
    for game in polymarket_games:
        p_by_key.setdefault(game.match_key, []).append(game)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        # Two games with the same teams on the same date == a doubleheader.
        # We can't tell which Kalshi game lines up with which Polymarket
        # game from the key alone, and guessing wrong means trading two
        # unrelated games against each other. Refuse.
        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket games share this "
                f"date + matchup (doubleheader?) - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.away, k.home} != {p.away, p.home}:
            rejects.append(MatchReject(
                key,
                f"team sets differ: Kalshi {k.away}/{k.home} vs "
                f"Polymarket {p.away}/{p.home}"))
            continue

        matched.append(MatchedGame(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home,
            kalshi=k, polymarket=p,
            flags=game_flags(k, p, max_odds_disagreement=max_odds_disagreement),
        ))

    return matched, rejects


# --------------------------------------------------------------------------
# totals (over/under combined runs)
# --------------------------------------------------------------------------
#
# Reuses the SAME strict shape as match_games above: group by match_key,
# reject ambiguity, flag the rest. The one structural difference is that
# NormalizedTotal.match_key already folds in the line value (see
# bot/mlb_ingest.py), so grouping by match_key here can never silently pair
# two different lines — that safety is inherited "for free", not
# re-implemented. There is no home/away orientation concept for a total
# (it's Over/Under, not team-vs-team), so that flag doesn't apply here.

@dataclass
class MatchedTotal:
    match_key: str
    game_date: date
    away: str                 # canonical code, Kalshi's spelling
    home: str
    line: float
    kalshi: NormalizedTotal
    polymarket: NormalizedTotal
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return f"mlbtotal|{self.game_date.isoformat()}|{self.away}@{self.home}|{self.line}"

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def total_flags(k: NormalizedTotal, p: NormalizedTotal, *,
               max_ask_gap: float | None = None) -> list:
    """Every flag check for one Kalshi/Polymarket total pair, given their
    CURRENT asks — see the module note above game_flags() for why this is
    a standalone, re-callable function rather than inlined in match_totals()."""
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi total is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket total is missing a live ask on one side")

    # A venue disagreement on Over/Under pricing is NOT automatically
    # bad, same reasoning as match_games's DISAGREEMENT flag: it's
    # flagged, not dismissed, because a snapshot can't tell a real
    # lagging quote from a stale one.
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

    flags.extend(total_resolution_mismatch_flags(k, p))

    for total in (k, p):
        for note in _fresh_venue_notes(total):
            flags.append(f"{total.venue}: {note}")

    return flags


def match_totals(kalshi_totals: list, polymarket_totals: list, *,
                 max_ask_gap: float | None = None) -> tuple:
    """
    kalshi_totals / polymarket_totals: lists of NormalizedTotal (one venue
    each). Returns (matched, rejects) — list[MatchedTotal], list[MatchReject].

    A (game, line) on only one venue is simply left out, not rejected —
    Polymarket US lists far fewer lines per game than Kalshi's ladder, so
    most Kalshi lines have no Polymarket counterpart; that's normal.
    """
    k_by_key: dict = {}
    for total in kalshi_totals:
        k_by_key.setdefault(total.match_key, []).append(total)
    p_by_key: dict = {}
    for total in polymarket_totals:
        p_by_key.setdefault(total.match_key, []).append(total)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        # Same team pair + date + line shouldn't legitimately appear twice
        # from one venue; if it does, don't guess which is which.
        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket total markets "
                f"share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.away, k.home} != {p.away, p.home} or k.line != p.line:
            rejects.append(MatchReject(
                key,
                f"total details differ: Kalshi {k.away}/{k.home}@{k.line} "
                f"vs Polymarket {p.away}/{p.home}@{p.line}"))
            continue

        matched.append(MatchedTotal(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, line=k.line,
            kalshi=k, polymarket=p,
            flags=total_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


# --------------------------------------------------------------------------
# spread (run line)
# --------------------------------------------------------------------------
#
# Same strict shape again. NormalizedSpread.match_key already folds in the
# SPECIFIC covering team + line (see bot/mlb_ingest.py), so "PIT covers 2.5"
# and "CHC covers 2.5" - two different bets on the same game - can never
# collide here. No home/away-orientation flag (the team is explicit, not
# inferred from which side is listed first).

@dataclass
class MatchedSpread:
    match_key: str
    game_date: date
    away: str                 # canonical code, Kalshi's spelling
    home: str
    team: str                 # canonical code of the team the line is about
    line: float
    kalshi: NormalizedSpread
    polymarket: NormalizedSpread
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return (f"mlbspread|{self.game_date.isoformat()}|{self.away}@{self.home}"
               f"|{self.team}+{self.line}")

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def spread_flags(k: NormalizedSpread, p: NormalizedSpread, *,
                 max_ask_gap: float | None = None) -> list:
    """Every flag check for one Kalshi/Polymarket spread pair, given their
    CURRENT asks — see the module note above game_flags()."""
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi spread is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket spread is missing a live ask on one side")

    # Same reasoning as match_games/match_totals: a venue disagreement
    # is flagged, not dismissed - it's a candidate lagging-book arb that
    # a snapshot alone can't confirm is fillable.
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

    flags.extend(spread_resolution_mismatch_flags(k, p))

    for spread in (k, p):
        for note in _fresh_venue_notes(spread):
            flags.append(f"{spread.venue}: {note}")

    return flags


def match_spreads(kalshi_spreads: list, polymarket_spreads: list, *,
                  max_ask_gap: float | None = None) -> tuple:
    """
    kalshi_spreads / polymarket_spreads: lists of NormalizedSpread (one
    venue each). Returns (matched, rejects) - list[MatchedSpread],
    list[MatchReject].

    A (team, line) on only one venue is simply left out, not rejected -
    Polymarket US lists far fewer lines per game than Kalshi's ladder, so
    most Kalshi lines have no Polymarket counterpart; that's normal.
    """
    k_by_key: dict = {}
    for spread in kalshi_spreads:
        k_by_key.setdefault(spread.match_key, []).append(spread)
    p_by_key: dict = {}
    for spread in polymarket_spreads:
        p_by_key.setdefault(spread.match_key, []).append(spread)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket spread markets "
                f"share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if ({k.away, k.home} != {p.away, p.home} or k.team != p.team
                or k.line != p.line):
            rejects.append(MatchReject(
                key,
                f"spread details differ: Kalshi {k.away}/{k.home} "
                f"{k.team}+{k.line} vs Polymarket {p.away}/{p.home} "
                f"{p.team}+{p.line}"))
            continue

        matched.append(MatchedSpread(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, team=k.team, line=k.line,
            kalshi=k, polymarket=p,
            flags=spread_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


# --------------------------------------------------------------------------
# first 5 innings (F5) — added 2026-09-11. Same strict shape a third time,
# mirroring match_totals/match_spreads. F5 winner's match_key already
# includes the SPECIFIC outcome (a team code, or the literal "TIE"), so
# grouping by it can never mix up "does AWAY lead after 5" with "is it
# tied after 5" - two genuinely different bets. No home/away-orientation
# flag for F5 winner or F5 spread (outcome/team is explicit, not
# inferred) - same reasoning as full-game spread.

@dataclass
class MatchedF5Winner:
    match_key: str
    game_date: date
    away: str
    home: str
    outcome: str               # canonical team code | "TIE"
    kalshi: NormalizedF5Winner
    polymarket: NormalizedF5Winner
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return f"mlbf5win|{self.game_date.isoformat()}|{self.away}@{self.home}|{self.outcome}"

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def f5_winner_flags(k: NormalizedF5Winner, p: NormalizedF5Winner, *,
                    max_ask_gap: float | None = None) -> list:
    """Every flag check for one Kalshi/Polymarket F5 winner pair, given
    their CURRENT asks — see the module note above game_flags()."""
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi F5 winner is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket F5 winner is missing a live ask on one side")

    for side in ("yes", "no"):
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

    flags.extend(f5_winner_resolution_mismatch_flags(k, p))

    for r in (k, p):
        for note in _fresh_venue_notes(r):
            flags.append(f"{r.venue}: {note}")

    return flags


def match_f5_winners(kalshi_results: list, polymarket_results: list, *,
                     max_ask_gap: float | None = None) -> tuple:
    """
    kalshi_results / polymarket_results: lists of NormalizedF5Winner (one
    venue each). Returns (matched, rejects) - list[MatchedF5Winner],
    list[MatchReject].
    """
    k_by_key: dict = {}
    for r in kalshi_results:
        k_by_key.setdefault(r.match_key, []).append(r)
    p_by_key: dict = {}
    for r in polymarket_results:
        p_by_key.setdefault(r.match_key, []).append(r)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket F5 winner "
                f"markets share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.away, k.home} != {p.away, p.home} or k.outcome != p.outcome:
            rejects.append(MatchReject(
                key,
                f"F5 winner details differ: Kalshi {k.away}/{k.home}"
                f"={k.outcome} vs Polymarket {p.away}/{p.home}={p.outcome}"))
            continue

        matched.append(MatchedF5Winner(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, outcome=k.outcome,
            kalshi=k, polymarket=p,
            flags=f5_winner_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


@dataclass
class MatchedF5Total:
    match_key: str
    game_date: date
    away: str
    home: str
    line: float
    kalshi: NormalizedF5Total
    polymarket: NormalizedF5Total
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return f"mlbf5total|{self.game_date.isoformat()}|{self.away}@{self.home}|{self.line}"

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def f5_total_flags(k: NormalizedF5Total, p: NormalizedF5Total, *,
                   max_ask_gap: float | None = None) -> list:
    """Every flag check for one Kalshi/Polymarket F5 total pair, given
    their CURRENT asks — see the module note above game_flags()."""
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi F5 total is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket F5 total is missing a live ask on one side")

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

    flags.extend(f5_total_resolution_mismatch_flags(k, p))

    for total in (k, p):
        for note in _fresh_venue_notes(total):
            flags.append(f"{total.venue}: {note}")

    return flags


def match_f5_totals(kalshi_totals: list, polymarket_totals: list, *,
                    max_ask_gap: float | None = None) -> tuple:
    """F5 analogue of match_totals()."""
    k_by_key: dict = {}
    for total in kalshi_totals:
        k_by_key.setdefault(total.match_key, []).append(total)
    p_by_key: dict = {}
    for total in polymarket_totals:
        p_by_key.setdefault(total.match_key, []).append(total)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket F5 total "
                f"markets share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.away, k.home} != {p.away, p.home} or k.line != p.line:
            rejects.append(MatchReject(
                key,
                f"F5 total details differ: Kalshi {k.away}/{k.home}@{k.line} "
                f"vs Polymarket {p.away}/{p.home}@{p.line}"))
            continue

        matched.append(MatchedF5Total(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, line=k.line,
            kalshi=k, polymarket=p,
            flags=f5_total_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


@dataclass
class MatchedF5Spread:
    match_key: str
    game_date: date
    away: str
    home: str
    team: str
    line: float
    kalshi: NormalizedF5Spread
    polymarket: NormalizedF5Spread
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return (f"mlbf5spread|{self.game_date.isoformat()}|{self.away}@{self.home}"
               f"|{self.team}+{self.line}")

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def f5_spread_flags(k: NormalizedF5Spread, p: NormalizedF5Spread, *,
                    max_ask_gap: float | None = None) -> list:
    """Every flag check for one Kalshi/Polymarket F5 spread pair, given
    their CURRENT asks — see the module note above game_flags()."""
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi F5 spread is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket F5 spread is missing a live ask on one side")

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

    flags.extend(f5_spread_resolution_mismatch_flags(k, p))

    for spread in (k, p):
        for note in _fresh_venue_notes(spread):
            flags.append(f"{spread.venue}: {note}")

    return flags


def match_f5_spreads(kalshi_spreads: list, polymarket_spreads: list, *,
                     max_ask_gap: float | None = None) -> tuple:
    """F5 analogue of match_spreads()."""
    k_by_key: dict = {}
    for spread in kalshi_spreads:
        k_by_key.setdefault(spread.match_key, []).append(spread)
    p_by_key: dict = {}
    for spread in polymarket_spreads:
        p_by_key.setdefault(spread.match_key, []).append(spread)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket F5 spread "
                f"markets share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if ({k.away, k.home} != {p.away, p.home} or k.team != p.team
                or k.line != p.line):
            rejects.append(MatchReject(
                key,
                f"F5 spread details differ: Kalshi {k.away}/{k.home} "
                f"{k.team}+{k.line} vs Polymarket {p.away}/{p.home} "
                f"{p.team}+{p.line}"))
            continue

        matched.append(MatchedF5Spread(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, team=k.team, line=k.line,
            kalshi=k, polymarket=p,
            flags=f5_spread_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


# --------------------------------------------------------------------------
# team total (one team's own runs) and extra innings — added 2026-09-12.
# Team total's match_key already folds in the SPECIFIC team + line (same
# reasoning as spread). Extra innings has no team or line dimension at
# all - its match_key is just (date, sorted team pair), the simplest
# shape here. Neither needs a home/away-orientation flag.

@dataclass
class MatchedTeamTotal:
    match_key: str
    game_date: date
    away: str
    home: str
    team: str
    line: float
    kalshi: NormalizedTeamTotal
    polymarket: NormalizedTeamTotal
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return (f"mlbteamtotal|{self.game_date.isoformat()}|{self.away}@{self.home}"
               f"|{self.team}+{self.line}")

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def team_total_flags(k: NormalizedTeamTotal, p: NormalizedTeamTotal, *,
                     max_ask_gap: float | None = None) -> list:
    """Every flag check for one Kalshi/Polymarket team total pair, given
    their CURRENT asks — see the module note above game_flags()."""
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi team total is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket team total is missing a live ask on one side")

    for side in ("yes", "no"):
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

    flags.extend(team_total_resolution_mismatch_flags(k, p))

    for total in (k, p):
        for note in _fresh_venue_notes(total):
            flags.append(f"{total.venue}: {note}")

    return flags


def match_team_totals(kalshi_totals: list, polymarket_totals: list, *,
                      max_ask_gap: float | None = None) -> tuple:
    """
    kalshi_totals / polymarket_totals: lists of NormalizedTeamTotal (one
    venue each). Returns (matched, rejects) - list[MatchedTeamTotal],
    list[MatchReject].
    """
    k_by_key: dict = {}
    for total in kalshi_totals:
        k_by_key.setdefault(total.match_key, []).append(total)
    p_by_key: dict = {}
    for total in polymarket_totals:
        p_by_key.setdefault(total.match_key, []).append(total)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket team total "
                f"markets share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if ({k.away, k.home} != {p.away, p.home} or k.team != p.team
                or k.line != p.line):
            rejects.append(MatchReject(
                key,
                f"team total details differ: Kalshi {k.away}/{k.home} "
                f"{k.team}+{k.line} vs Polymarket {p.away}/{p.home} "
                f"{p.team}+{p.line}"))
            continue

        matched.append(MatchedTeamTotal(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, team=k.team, line=k.line,
            kalshi=k, polymarket=p,
            flags=team_total_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


@dataclass
class MatchedExtras:
    match_key: str
    game_date: date
    away: str
    home: str
    kalshi: NormalizedExtras
    polymarket: NormalizedExtras
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return f"mlbextras|{self.game_date.isoformat()}|{self.away}@{self.home}"

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def extras_flags(k: NormalizedExtras, p: NormalizedExtras, *,
                 max_ask_gap: float | None = None) -> list:
    """Every flag check for one Kalshi/Polymarket extras pair, given their
    CURRENT asks — see the module note above game_flags()."""
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi extras is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket extras is missing a live ask on one side")

    for side in ("yes", "no"):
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

    flags.extend(extras_resolution_mismatch_flags(k, p))

    for extras in (k, p):
        for note in _fresh_venue_notes(extras):
            flags.append(f"{extras.venue}: {note}")

    return flags


def match_extras(kalshi_extras: list, polymarket_extras: list, *,
                 max_ask_gap: float | None = None) -> tuple:
    """
    kalshi_extras / polymarket_extras: lists of NormalizedExtras (one venue
    each). Returns (matched, rejects) - list[MatchedExtras], list[MatchReject].
    """
    k_by_key: dict = {}
    for extras in kalshi_extras:
        k_by_key.setdefault(extras.match_key, []).append(extras)
    p_by_key: dict = {}
    for extras in polymarket_extras:
        p_by_key.setdefault(extras.match_key, []).append(extras)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket extras markets "
                f"share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.away, k.home} != {p.away, p.home}:
            rejects.append(MatchReject(
                key,
                f"team sets differ: Kalshi {k.away}/{k.home} vs "
                f"Polymarket {p.away}/{p.home}"))
            continue

        matched.append(MatchedExtras(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home,
            kalshi=k, polymarket=p,
            flags=extras_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects
