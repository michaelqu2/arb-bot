"""
NFL matcher — pairs a Kalshi NFL market with the Polymarket US market for
the same real-world matchup. The NFL analogue of cfb_matcher.py, added
2026-09-13; same strict shape throughout: group by match_key (which
already encodes team pair + date, and line/team where relevant - see
bot/nfl_ingest.py), REJECT anything ambiguous, FLAG anything not
auto-executable yet.

Each family's flag-building logic is a standalone function (game_flags(),
total_flags(), spread_flags(), team_total_flags(), overtime_flags()) so it
can be re-called later on live prices, not just once at match time — the
same reason mlb_matcher.py's/cfb_matcher.py's equivalents exist (see
mlb_matcher.py's note on the real live_detector.py stale-flags bug this
pattern was built to prevent). If NFL is ever wired into a live streaming
detector the same way MLB/CFB were, that code MUST call these fresh on
every price tick, not trust the flags list from match time.

NFL-specific note: overtime here has no `line` dimension at all (a single
yes/no proposition, unlike CFB's ladder - see bot/nfl_ingest.py), so
`match_overtimes()` groups purely by team pair + date, mirroring
mlb_matcher.py's `match_extras()` rather than cfb_matcher.py's
`match_overtimes()`.
"""

import re
from dataclasses import dataclass, field
from datetime import date

from . import config
from .nfl_ingest import (NormalizedGame, NormalizedTotal, NormalizedSpread,
                         NormalizedTeamTotal, NormalizedOvertime,
                         NormalizedFirstHalfWinner, NormalizedFirstHalfSpread,
                         NormalizedFirstHalfTeamTotal, NormalizedFirstHalfTotal,
                         FIRST_HALF_TIE)
from .nfl_resolution import (resolution_mismatch_flags,
                             total_resolution_mismatch_flags,
                             spread_resolution_mismatch_flags,
                             team_total_resolution_mismatch_flags,
                             overtime_resolution_mismatch_flags,
                             first_half_winner_resolution_mismatch_flags,
                             first_half_total_resolution_mismatch_flags,
                             first_half_spread_resolution_mismatch_flags,
                             first_half_team_total_resolution_mismatch_flags)

# --------------------------------------------------------------------------
# REAL BUG found and fixed 2026-09-14, discovered in tennis but confirmed to
# apply here identically: `record.flags` (set once by nfl_ingest.py's
# normalize_* functions) is an INGEST-TIME SNAPSHOT — live_detector.py's
# update_kalshi()/update_polymarket() refresh `.sides[...].ask` on every
# WebSocket tick but never touch `.flags`, so a "no live ask quoted" note
# baked in because the market had no live ask at the moment it was first
# ingested sits there FOREVER, even once a real price has arrived —
# stapled onto an otherwise-fresh, correct DISAGREEMENT flag on every
# single recompute(). See bot/tennis_matcher.py's identical fix for the
# concrete live example. `_fresh_venue_notes()` re-checks each ingest-time
# note against the record's CURRENT `.sides[...].ask` before re-surfacing it.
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
    away: str
    home: str
    kalshi: NormalizedGame
    polymarket: NormalizedGame
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return f"nfl|{self.game_date.isoformat()}|{self.away}@{self.home}"

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


@dataclass
class MatchReject:
    match_key: str
    reason: str


def _implied_home_prob(game: NormalizedGame) -> float | None:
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
    """Every flag check for one Kalshi/Polymarket moneyline pair, given
    their CURRENT `.sides[...].ask` values — see the module note above on
    why this must stay a standalone, re-callable function."""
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

    ik = _implied_home_prob(k)
    ip = _implied_home_prob(p)
    if ik is not None and ip is not None:
        gap = abs(ik - ip)
        if gap > max_odds_disagreement:
            flags.append(
                f"DISAGREEMENT {gap * 100:.0f}pt on the odds "
                f"(Kalshi home ~{ik * 100:.0f}%, Polymarket ~{ip * 100:.0f}%)"
                f" - candidate lagging-book arb; verify the cheap quote is live")

    for team in (k.away, k.home):
        ka = k.sides.get(team)
        pa = p.sides.get(team)
        if ka and pa and ka.ask is not None and pa.ask is not None:
            if abs(ka.ask - pa.ask) > config.MAX_VENUE_ASK_GAP:
                flags.append(
                    f"DISAGREEMENT {team} ask {abs(ka.ask - pa.ask) * 100:.0f}c apart "
                    f"(Kalshi {ka.ask:.2f}, Polymarket {pa.ask:.2f}) "
                    f"- candidate lagging-book arb; verify the cheap quote is live")

    flags.extend(resolution_mismatch_flags(k, p))

    for game in (k, p):
        for note in _fresh_venue_notes(game):
            flags.append(f"{game.venue}: {note}")

    return flags


def match_games(kalshi_games: list, polymarket_games: list, *,
                max_odds_disagreement: float | None = None) -> tuple:
    """Returns (matched, rejects) — list[MatchedGame], list[MatchReject].
    Games on only one venue are simply left out, not rejected."""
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

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket games share this "
                f"date + matchup - pair by hand, don't auto-match"))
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
# total (combined points)
# --------------------------------------------------------------------------

@dataclass
class MatchedTotal:
    match_key: str
    game_date: date
    away: str
    home: str
    line: float
    kalshi: NormalizedTotal
    polymarket: NormalizedTotal
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return f"nfltotal|{self.game_date.isoformat()}|{self.away}@{self.home}|{self.line}"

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
        flags.append("Kalshi total is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket total is missing a live ask on one side")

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
    """A (game, line) on only one venue is simply left out, not rejected -
    Polymarket US lists far fewer lines per game than Kalshi's ladder."""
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
# spread (points line) — no home/away-orientation flag (the team is
# explicit, not inferred), same reasoning as MLB's spread.
# --------------------------------------------------------------------------

@dataclass
class MatchedSpread:
    match_key: str
    game_date: date
    away: str
    home: str
    team: str
    line: float
    kalshi: NormalizedSpread
    polymarket: NormalizedSpread
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return (f"nflspread|{self.game_date.isoformat()}|{self.away}@{self.home}"
               f"|{self.team}+{self.line}")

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
        flags.append("Kalshi spread is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket spread is missing a live ask on one side")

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
# team total (one team's own points)
# --------------------------------------------------------------------------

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
        return (f"nflteamtotal|{self.game_date.isoformat()}|{self.away}@{self.home}"
               f"|{self.team}+{self.line}")

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def team_total_flags(k: NormalizedTeamTotal, p: NormalizedTeamTotal, *,
                     max_ask_gap: float | None = None) -> list:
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


# --------------------------------------------------------------------------
# overtime — a single yes/no proposition on BOTH venues (see
# bot/nfl_ingest.py's module note on why this differs from CFB's ladder);
# match_key is just team pair + date, same shape as match_games/match_totals.
# --------------------------------------------------------------------------

@dataclass
class MatchedOvertime:
    """No `line` field - unlike CFB's ladder, NFL overtime is a single
    yes/no proposition per game (see bot/nfl_ingest.py), so match_key is
    just team pair + date, mirroring mlb_matcher.py's MatchedExtras."""
    match_key: str
    game_date: date
    away: str
    home: str
    kalshi: NormalizedOvertime
    polymarket: NormalizedOvertime
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return f"nflot|{self.game_date.isoformat()}|{self.away}@{self.home}"

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def overtime_flags(k: NormalizedOvertime, p: NormalizedOvertime, *,
                   max_ask_gap: float | None = None) -> list:
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi overtime is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket overtime is missing a live ask on one side")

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

    flags.extend(overtime_resolution_mismatch_flags(k, p))

    for ot in (k, p):
        for note in _fresh_venue_notes(ot):
            flags.append(f"{ot.venue}: {note}")

    return flags


def match_overtimes(kalshi_overtimes: list, polymarket_overtimes: list, *,
                    max_ask_gap: float | None = None) -> tuple:
    k_by_key: dict = {}
    for ot in kalshi_overtimes:
        k_by_key.setdefault(ot.match_key, []).append(ot)
    p_by_key: dict = {}
    for ot in polymarket_overtimes:
        p_by_key.setdefault(ot.match_key, []).append(ot)

    matched: list = []
    rejects: list = []

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket overtime "
                f"markets share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.away, k.home} != {p.away, p.home}:
            rejects.append(MatchReject(
                key,
                f"overtime details differ: Kalshi {k.away}/{k.home} "
                f"vs Polymarket {p.away}/{p.home}"))
            continue

        matched.append(MatchedOvertime(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home,
            kalshi=k, polymarket=p,
            flags=overtime_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


# --------------------------------------------------------------------------
# 1st Half — a fourth NFL market WINDOW (the NFL analogue of MLB's F5),
# added 2026-09-13. Originally three families (winner, spread, team
# total); a fourth (combined total) was added after re-checking live
# data showed the original "no counterpart" conclusion was wrong - see
# bot/nfl_ingest.py's NormalizedFirstHalfTotal docstring.
# --------------------------------------------------------------------------

@dataclass
class MatchedFirstHalfTotal:
    match_key: str
    game_date: date
    away: str
    home: str
    line: float
    kalshi: NormalizedFirstHalfTotal
    polymarket: NormalizedFirstHalfTotal
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return f"nfl1htotal|{self.game_date.isoformat()}|{self.away}@{self.home}|{self.line}"

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def first_half_total_flags(k: NormalizedFirstHalfTotal, p: NormalizedFirstHalfTotal, *,
                           max_ask_gap: float | None = None) -> list:
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi 1st half total is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket 1st half total is missing a live ask on one side")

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

    flags.extend(first_half_total_resolution_mismatch_flags(k, p))

    for total in (k, p):
        for note in _fresh_venue_notes(total):
            flags.append(f"{total.venue}: {note}")

    return flags


def match_first_half_totals(kalshi_totals: list, polymarket_totals: list, *,
                            max_ask_gap: float | None = None) -> tuple:
    """A (game, line) on only one venue is simply left out, not rejected -
    same reasoning as full-game match_totals()."""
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
                f"{len(ks)} Kalshi and {len(ps)} Polymarket 1st half total "
                f"markets share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.away, k.home} != {p.away, p.home} or k.line != p.line:
            rejects.append(MatchReject(
                key,
                f"1st half total details differ: Kalshi {k.away}/{k.home}@{k.line} "
                f"vs Polymarket {p.away}/{p.home}@{p.line}"))
            continue

        matched.append(MatchedFirstHalfTotal(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, line=k.line,
            kalshi=k, polymarket=p,
            flags=first_half_total_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


@dataclass
class MatchedFirstHalfWinner:
    match_key: str
    game_date: date
    away: str
    home: str
    outcome: str               # canonical team code | FIRST_HALF_TIE
    kalshi: NormalizedFirstHalfWinner
    polymarket: NormalizedFirstHalfWinner
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return (f"nfl1hwin|{self.game_date.isoformat()}|{self.away}@{self.home}"
               f"|{self.outcome}")

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def first_half_winner_flags(k: NormalizedFirstHalfWinner,
                            p: NormalizedFirstHalfWinner, *,
                            max_ask_gap: float | None = None) -> list:
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi 1st half winner is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket 1st half winner is missing a live ask on one side")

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

    flags.extend(first_half_winner_resolution_mismatch_flags(k, p))

    for r in (k, p):
        for note in _fresh_venue_notes(r):
            flags.append(f"{r.venue}: {note}")

    return flags


def match_first_half_winners(kalshi_results: list, polymarket_results: list, *,
                             max_ask_gap: float | None = None) -> tuple:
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
                f"{len(ks)} Kalshi and {len(ps)} Polymarket 1st half winner "
                f"markets share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.away, k.home} != {p.away, p.home} or k.outcome != p.outcome:
            rejects.append(MatchReject(
                key,
                f"1st half winner details differ: Kalshi {k.away}/{k.home}"
                f"={k.outcome} vs Polymarket {p.away}/{p.home}={p.outcome}"))
            continue

        matched.append(MatchedFirstHalfWinner(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, outcome=k.outcome,
            kalshi=k, polymarket=p,
            flags=first_half_winner_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


@dataclass
class MatchedFirstHalfSpread:
    match_key: str
    game_date: date
    away: str
    home: str
    team: str
    line: float
    kalshi: NormalizedFirstHalfSpread
    polymarket: NormalizedFirstHalfSpread
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return (f"nfl1hspread|{self.game_date.isoformat()}|{self.away}@{self.home}"
               f"|{self.team}+{self.line}")

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def first_half_spread_flags(k: NormalizedFirstHalfSpread,
                            p: NormalizedFirstHalfSpread, *,
                            max_ask_gap: float | None = None) -> list:
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi 1st half spread is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket 1st half spread is missing a live ask on one side")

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

    flags.extend(first_half_spread_resolution_mismatch_flags(k, p))

    for spread in (k, p):
        for note in _fresh_venue_notes(spread):
            flags.append(f"{spread.venue}: {note}")

    return flags


def match_first_half_spreads(kalshi_spreads: list, polymarket_spreads: list, *,
                             max_ask_gap: float | None = None) -> tuple:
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
                f"{len(ks)} Kalshi and {len(ps)} Polymarket 1st half spread "
                f"markets share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if ({k.away, k.home} != {p.away, p.home} or k.team != p.team
                or k.line != p.line):
            rejects.append(MatchReject(
                key,
                f"1st half spread details differ: Kalshi {k.away}/{k.home} "
                f"{k.team}+{k.line} vs Polymarket {p.away}/{p.home} "
                f"{p.team}+{p.line}"))
            continue

        matched.append(MatchedFirstHalfSpread(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, team=k.team, line=k.line,
            kalshi=k, polymarket=p,
            flags=first_half_spread_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


@dataclass
class MatchedFirstHalfTeamTotal:
    match_key: str
    game_date: date
    away: str
    home: str
    team: str
    line: float
    kalshi: NormalizedFirstHalfTeamTotal
    polymarket: NormalizedFirstHalfTeamTotal
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return (f"nfl1hteamtotal|{self.game_date.isoformat()}|{self.away}@{self.home}"
               f"|{self.team}+{self.line}")

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def first_half_team_total_flags(k: NormalizedFirstHalfTeamTotal,
                                p: NormalizedFirstHalfTeamTotal, *,
                                max_ask_gap: float | None = None) -> list:
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP

    flags: list = []

    if not k.two_sided():
        flags.append("Kalshi 1st half team total is missing a live ask on one side")
    if not p.two_sided():
        flags.append("Polymarket 1st half team total is missing a live ask on one side")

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

    flags.extend(first_half_team_total_resolution_mismatch_flags(k, p))

    for total in (k, p):
        for note in _fresh_venue_notes(total):
            flags.append(f"{total.venue}: {note}")

    return flags


def match_first_half_team_totals(kalshi_totals: list, polymarket_totals: list, *,
                                 max_ask_gap: float | None = None) -> tuple:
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
                f"{len(ks)} Kalshi and {len(ps)} Polymarket 1st half team "
                f"total markets share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if ({k.away, k.home} != {p.away, p.home} or k.team != p.team
                or k.line != p.line):
            rejects.append(MatchReject(
                key,
                f"1st half team total details differ: Kalshi {k.away}/{k.home} "
                f"{k.team}+{k.line} vs Polymarket {p.away}/{p.home} "
                f"{p.team}+{p.line}"))
            continue

        matched.append(MatchedFirstHalfTeamTotal(
            match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, team=k.team, line=k.line,
            kalshi=k, polymarket=p,
            flags=first_half_team_total_flags(k, p, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


def index_by_match_key(records: list) -> dict:
    out: dict[str, list] = {}
    for r in records:
        out.setdefault(r.match_key, []).append(r)
    return out
