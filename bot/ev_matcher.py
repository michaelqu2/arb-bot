"""
Pairs a Kalshi or Polymarket US NormalizedGame/Total/Spread record against
the matching sharp-book NormalizedSharp* record from bot/sharp_ingest.py,
for +EV comparison instead of cross-venue arb pairing. Deliberately
mirrors bot/nfl_matcher.py / bot/cfb_matcher.py's own join pattern (group
by match_key, one venue record pairs with exactly one sharp record,
reject rather than guess on ambiguity) instead of inventing a new
algorithm — the same "verify, don't guess" discipline CLAUDE.md's
core-risk section holds every matcher in this project to.

ONE shared function, match_against_sharp(), is called twice per market
family — once with Kalshi's records, once with Polymarket US's — rather
than writing four near-identical matchers. This is generic join plumbing
(group by match_key, reject on ambiguity/team-set mismatch), not a
market-family-specific rule, so sharing it doesn't cross the line
CLAUDE.md draws around keeping each market family's ingest/matching
functions independent.
"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field

from . import config, db, ev_scanner

# Added 2026-09-21 alongside bot/ev_recalibrate.py (Michael: "dont keep it
# stale. keep adapting based on the results... This should be dynamic.") -
# sharp_flags() is called on EVERY outcome of EVERY match evaluation
# (thousands of times per cycle across all families), so reading
# db.get_dynamic_param() fresh every single call would mean thousands of
# new sqlite3 connections per cycle for a value that only actually changes
# once a day (bot/ev_recalibrate.py's own cadence - see config.
# EV_RECALIBRATE_INTERVAL_SECONDS). A tiny in-process cache with a short
# TTL gets the "dynamic" behavior (a live-adjusted value is picked up
# within this TTL, no process restart needed) without paying a DB round
# trip on every flag check.
_DYNAMIC_PARAM_CACHE_TTL_S = 60.0
_dynamic_param_cache: dict[str, tuple[float, float]] = {}  # name -> (cached_at, value)


def _dynamic_param(name: str, default: float) -> float:
    cached = _dynamic_param_cache.get(name)
    now = time.time()
    if cached is not None and now - cached[0] < _DYNAMIC_PARAM_CACHE_TTL_S:
        return cached[1]
    value = db.get_dynamic_param(name, default)
    _dynamic_param_cache[name] = (now, value)
    return value


@dataclass
class MatchedVsSharp:
    match_key: str
    game_date: object
    away: str
    home: str
    venue: str           # "kalshi" | "polymarket_us"
    sport: str            # "nfl" | "cfb"
    family: str            # "game" | "spread" | "total"
    venue_record: object
    sharp_record: object
    team: str | None = None
    line: float | None = None
    flags: list = field(default_factory=list)

    def tradeable(self) -> bool:
        return not self.flags and self.venue_record.two_sided()


@dataclass
class MatchReject:
    match_key: str
    reason: str


def _sharp_in_play(sharp_record) -> bool:
    """SportsGameOdds' own event.status.live for this sharp record (False if unknown)."""
    try:
        return bool(sharp_record.raw["event"]["status"]["live"])
    except (AttributeError, KeyError, TypeError):
        return False


def sharp_flags(venue_record, sharp_record) -> list:
    """
    Re-callable flag-derivation (same stale-flags-safe pattern as
    mlb_matcher.game_flags() etc — see that module's docstring for why
    this is a standalone function rather than being inlined once at
    match time): missing liquidity on the venue side, or a sharp
    consensus that isn't actually trustworthy.

    NOTE on a check that was tried and reverted here, 2026-09-15: Kalshi's
    raw `liquidity_dollars` field looked at first like a real "is this ask
    fillable" signal (a suspicious NFL spread showed 0.0 for it). It
    wasn't — checked directly against KNOWN-liquid categories (KXFED,
    KXHIGHNY) and found `liquidity_dollars: 0.0000` there too, on markets
    with real $10K+ volume. It's dead/always-zero on this account, not a
    real signal, so a flag built on it fired on every single Kalshi row
    uniformly - useless, not just wrong. The REAL, correctly-diagnosed
    version of that same finding (Kalshi's REST ask SIZE being unreliable
    for NFL/CFB spread/total, the same pattern already documented for MLB)
    is instead a warning in bot/ev_report.py, matching how bot/report.py
    already handles the identical MLB finding — a report-level caveat, not
    a per-row auto-flag with a guessed threshold.

    REDESIGNED 2026-09-21 (Michael, after a first pass simply raised the
    n_books floor 2->3): "it might just be variance for now... for single
    book edge, if it is big then you should bet it. for multiple, see if
    these sharp book disagree with one another to see if it misses
    stuff." A blanket book-COUNT floor throws away real signal - a lone
    sharp book can still be right (especially when it disagrees with the
    market by a lot), and among 2+ books, COUNT doesn't distinguish
    "books that agree closely" from "books all over the place", which is
    the thing that actually matters. See config.EV_SINGLE_BOOK_MIN_EDGE /
    EV_MAX_BOOK_DISAGREEMENT for the two replacement checks below - both
    forward-looking design choices (not yet backtested against real
    per-book history, which was never logged historically), to be
    monitored as real results accumulate under them.
    """
    single_book_min_edge = _dynamic_param(
        "EV_SINGLE_BOOK_MIN_EDGE", config.EV_SINGLE_BOOK_MIN_EDGE)
    # Paper only (2026-11-29, Michael: "start first step"): the simulation bets a
    # lone sharp book at the normal bar, so the paper bot does too - but in play
    # only while that book's price is fresh (the simulation's rule). Real orders
    # (EV_DRY_RUN=0) keep the self-tuned single-book bar above.
    paper = config.EV_DRY_RUN
    if paper:
        single_book_min_edge = min(single_book_min_edge, config.EV_PAPER_SINGLE_BOOK_MIN_EDGE)
    in_play = paper and _sharp_in_play(sharp_record)
    max_book_disagreement = _dynamic_param(
        "EV_MAX_BOOK_DISAGREEMENT", config.EV_MAX_BOOK_DISAGREEMENT)

    flags = []
    if not venue_record.two_sided():
        flags.append("venue record is not two-sided (missing an ask)")
    for outcome, quote in sharp_record.sides.items():
        if quote.n_books == 1:
            venue_side = venue_record.sides.get(outcome)
            ask = getattr(venue_side, "ask", None)
            if ask is None:
                flags.append(
                    f"sharp consensus for {outcome!r} backed by only 1 "
                    f"book - low confidence (no venue ask to size the "
                    f"apparent edge against)")
                continue
            edge_estimate = quote.fair_prob - ask
            if in_play:
                ts = min((quote.book_updated or {}).values(), default=None) \
                    if getattr(quote, "book_updated", None) else None
                if ts is None or time.time() - ts > config.EV_PAPER_LIVE_MAX_SHARP_AGE_S:
                    age = "unknown" if ts is None else f"{time.time() - ts:.0f}s"
                    flags.append(
                        f"sharp consensus for {outcome!r} backed by only 1 "
                        f"book, in play, and that book's price is {age} old "
                        f"(need <= {config.EV_PAPER_LIVE_MAX_SHARP_AGE_S:.0f}s)")
                    continue
            if abs(edge_estimate) < single_book_min_edge:
                flags.append(
                    f"sharp consensus for {outcome!r} backed by only 1 "
                    f"book - low confidence, and the {edge_estimate:+.1%} "
                    f"apparent edge isn't big enough to trust a single book "
                    f"(need >= {single_book_min_edge:.0%})")
            # else: single book, but a big enough edge against it that
            # it's worth trusting - deliberately NOT flagged.
        elif quote.n_books >= 2 and quote.per_book:
            spread = ev_scanner.book_disagreement(quote)
            if spread is not None and spread > max_book_disagreement:
                flags.append(
                    f"sharp books disagree on {outcome!r}: {spread:.1%} "
                    f"spread across {quote.n_books} books (> "
                    f"{max_book_disagreement:.0%}) - not a "
                    f"reliable consensus")
    return flags


def _away_home_date(r):
    """
    Team-sport records (nfl_ingest/cfb_ingest/sharp_ingest's own
    NormalizedSharpGame) already carry .away/.home/.game_date directly.
    Tennis's NormalizedMatch (bot/tennis_ingest.py) has no home team at
    all - it carries .player_a/.player_b/.match_date instead (sorted
    alphabetically, since neither player is "home"). Falling back to
    those here, rather than writing a second copy of this join function,
    keeps match_against_sharp genuinely sport-agnostic join plumbing (its
    own stated job) without changing anything for NFL/CFB, whose records
    always take the first branch.
    """
    away = getattr(r, "away", None)
    home = getattr(r, "home", None)
    if away is None or home is None:
        away = getattr(r, "player_a", None)
        home = getattr(r, "player_b", None)
    game_date = getattr(r, "game_date", None) or getattr(r, "match_date", None)
    return away, home, game_date


def match_against_sharp(venue_records, sharp_records, venue: str, sport: str,
                        family: str) -> tuple:
    """
    Group both lists by .match_key; a venue record pairs with a sharp
    record only when EXACTLY one of each shares a key. A key with no
    sharp coverage at all is silently skipped (not every venue market has
    a sharp-book counterpart — not an error). A key shared by more than
    one record on either side is a REJECT, not a guess (the same
    doubleheader-ambiguity discipline every venue-vs-venue matcher in
    this project already uses).
    """
    k_by_key = defaultdict(list)
    for r in venue_records:
        k_by_key[r.match_key].append(r)
    s_by_key = defaultdict(list)
    for r in sharp_records:
        s_by_key[r.match_key].append(r)

    matched, rejects = [], []
    for key, venue_group in k_by_key.items():
        sharp_group = s_by_key.get(key)
        if not sharp_group:
            continue
        if len(venue_group) > 1 or len(sharp_group) > 1:
            rejects.append(MatchReject(
                key, f"ambiguous: {len(venue_group)} venue record(s), "
                    f"{len(sharp_group)} sharp record(s) share this key"))
            continue

        v, s = venue_group[0], sharp_group[0]
        v_away, v_home, v_date = _away_home_date(v)
        s_away, s_home, _s_date = _away_home_date(s)
        if {v_away, v_home} != {s_away, s_home}:
            rejects.append(MatchReject(
                key, f"team-set mismatch: venue {v_away}/{v_home} vs "
                    f"sharp {s_away}/{s_home}"))
            continue

        matched.append(MatchedVsSharp(
            match_key=key, game_date=v_date, away=v_away, home=v_home,
            venue=venue, sport=sport, family=family, venue_record=v,
            sharp_record=s, team=getattr(v, "team", None),
            line=getattr(v, "line", None), flags=sharp_flags(v, s),
        ))
    return matched, rejects
