"""
Sharp-book normalization layer: turns SportsGameOdds' raw event/odds data
into NormalizedSharp* records with the SAME match_key/game_key format
(the literal functions are imported and reused, not re-implemented) as
bot/nfl_ingest.py and bot/cfb_ingest.py — so bot/ev_matcher.py can join a
sharp record against a Kalshi or Polymarket US record with a plain
dict-key lookup, the same way those two venues already join to each other.

WHICH books feed the "fair" probability is intentionally NOT hardcoded to
Pinnacle. Per bot/book_backtest.py's module docstring: Michael's own
experience running PickTheOdds is that no single book (Pinnacle included)
is reliable enough alone, and which book is sharpest genuinely varies by
market type. This module instead de-vigs EACH available book's own quote
independently, then averages every book's fair probability into one
consensus per outcome (an unweighted mean for now — a defensible,
transparent default; upgrading to book_backtest-informed weights later is
a config/aggregation change, not a re-ingest, because every per-book
fair probability is KEPT, not discarded — see SharpQuote.per_book).
`SHARP_BOOKS` swapped to the real sharp books 2026-09-15 once Pro access
was confirmed live (`GET /account/usage/` returned `"tier":"pro"`,
unlimited monthly objects) — matches Michael's own PickTheOdds
combination (Pinnacle + Circa + BetOnline + Bookmaker). `bookmakereu` is
the confirmed real bookmakerID for Bookmaker.eu (found by listing every
key under one real event's `byBookmaker` dict, not guessed — SportsGameOdds'
own docs don't enumerate every ID). No other code in this module changed.

Team names: reuses nfl_teams.resolve()/cfb_teams.normalize_team() (the
SAME resolvers Kalshi/Polymarket US ingestion already uses) against
SportsGameOdds' team.names.long field — confirmed live (2026-09-13) to be
the full "City Mascot"/school-name form those resolvers already handle. A
name that doesn't resolve is rejected, never guessed, matching every
other ingest module's discipline in this project.

Spread has one real gotcha, confirmed live: different books can and do
quote a DIFFERENT line under the same oddID (e.g. one NFL game showed
seven books agreeing on +7.5 and Bovada alone quoting +8.5) — so a book
is only included in a given line's consensus if its own per-book line
matches that oddID's reference line (`bookSpread`/`bookOverUnder`); a
book quoting a different line is silently excluded from THIS line's
consensus rather than blended in, the same "never blend different lines"
discipline used everywhere else in this project (MLB/CFB/NFL totals and
spread ladders).
"""

from __future__ import annotations

import functools
from dataclasses import dataclass, field
from datetime import date

from . import cfb_ingest, mlb_ingest, nfl_ingest, sharp_odds_client as sgo, tennis_ingest
from .cfb_teams import resolve as _resolve_cfb_team
from .devig import devig_market
from .mlb_teams import resolve as _resolve_mlb_team
from .nfl_teams import resolve as _resolve_nfl_team
from .tennis_players import resolve as _resolve_tennis_player

SHARP_BOOKS = ("pinnacle", "circa", "betonline", "bookmakereu")

_RESOLVERS = {
    "nfl": _resolve_nfl_team, "cfb": _resolve_cfb_team, "mlb": _resolve_mlb_team,
    "tennis_atp": _resolve_tennis_player, "tennis_wta": _resolve_tennis_player,
}

_MATCH_KEY = {
    # team_total added to NFL 2026-09-19 (Michael: "attempt to expand to
    # more market" - CFB's team_total had already proven itself as a real
    # +EV family, see cfb's entry below; nfl_ingest.py already has the
    # identical NormalizedTeamTotal/_teamtotal_match_key shape from the
    # arb side, so this is wiring, not new decode logic).
    "nfl": {"game": nfl_ingest._match_key, "total": nfl_ingest._total_match_key,
            "spread": nfl_ingest._spread_match_key,
            "team_total": nfl_ingest._teamtotal_match_key},
    "cfb": {"game": cfb_ingest._match_key, "total": cfb_ingest._total_match_key,
            "spread": cfb_ingest._spread_match_key,
            "team_total": cfb_ingest._teamtotal_match_key},
    # mlb added 2026-09-21 (live-confirmed identical SportsGameOdds oddID
    # convention to nfl/cfb - see CLAUDE.md's MLB +EV wiring note). Same
    # match_key/game_key functions the arb-side mlb_ingest.py already has.
    "mlb": {"game": mlb_ingest._match_key, "total": mlb_ingest._total_match_key,
            "spread": mlb_ingest._spread_match_key,
            "team_total": mlb_ingest._teamtotal_match_key},
    "tennis_atp": {"match": functools.partial(tennis_ingest._match_key, "atp")},
    "tennis_wta": {"match": functools.partial(tennis_ingest._match_key, "wta")},
}
_GAME_KEY = {
    "nfl": {"game": nfl_ingest._game_key, "total": nfl_ingest._total_game_key,
            "spread": nfl_ingest._spread_game_key,
            "team_total": nfl_ingest._teamtotal_game_key},
    "cfb": {"game": cfb_ingest._game_key, "total": cfb_ingest._total_game_key,
            "spread": cfb_ingest._spread_game_key,
            "team_total": cfb_ingest._teamtotal_game_key},
    "mlb": {"game": mlb_ingest._game_key, "total": mlb_ingest._total_game_key,
            "spread": mlb_ingest._spread_game_key,
            "team_total": mlb_ingest._teamtotal_game_key},
    "tennis_atp": {"match": functools.partial(tennis_ingest._match_game_key, "atp")},
    "tennis_wta": {"match": functools.partial(tennis_ingest._match_game_key, "wta")},
}

# Both sports' *_ingest modules build this identically (a plain ISO 8601
# UTC parse + America/New_York conversion) - reusing nfl_ingest's copy
# rather than a third duplicate.
_parse_iso_utc = nfl_ingest._parse_iso_utc
_ET = nfl_ingest._ET


@dataclass
class SharpQuote:
    outcome: str        # canonical team code | "over" | "under" | "cover" | "no_cover"
    fair_prob: float     # consensus (mean of per-book de-vigged probabilities)
    n_books: int
    per_book: dict = field(default_factory=dict)  # {book: fair_prob} - kept for audit/future weighting
    # {book: unix time of that book's OLDER side update} (2026-11-29) - lets the
    # paper bot refuse a lone in-play sharp book whose price is stale.
    book_updated: dict = field(default_factory=dict)


@dataclass
class NormalizedSharpGame:
    sport: str
    game_date: date
    away: str
    home: str
    event_ref: str
    sides: dict           # {team_code: SharpQuote}
    match_key: str
    game_key: str
    raw: dict | None = None


@dataclass
class NormalizedSharpTotal:
    sport: str
    game_date: date
    away: str
    home: str
    line: float
    event_ref: str
    sides: dict           # {"over": SharpQuote, "under": SharpQuote}
    match_key: str
    game_key: str
    raw: dict | None = None


@dataclass
class NormalizedSharpSpread:
    sport: str
    game_date: date
    away: str
    home: str
    team: str
    line: float
    event_ref: str
    sides: dict           # {"cover": SharpQuote, "no_cover": SharpQuote}
    match_key: str
    game_key: str
    raw: dict | None = None


@dataclass
class NormalizedSharpTeamTotal:
    sport: str
    game_date: date
    away: str
    home: str
    team: str
    line: float
    event_ref: str
    sides: dict           # {"yes": SharpQuote, "no": SharpQuote}
    match_key: str
    game_key: str
    raw: dict | None = None


@dataclass
class SharpReject:
    ref: str
    reason: str


def _game_date(event: dict) -> date | None:
    starts_at = (event.get("status") or {}).get("startsAt")
    dt = _parse_iso_utc(starts_at)
    if dt is None:
        return None
    return dt.astimezone(_ET).date()


def _team_names(event: dict) -> tuple[str | None, str | None]:
    teams = event.get("teams") or {}
    # "school" is set only on Owls college events (Pinnacle's school name, bot/owls_pinnacle.py);
    # SportsGameOdds events never have it, so they still read "long".
    an = (teams.get("away") or {}).get("names") or {}
    hn = (teams.get("home") or {}).get("names") or {}
    return an.get("school") or an.get("long"), hn.get("school") or hn.get("long")


def _consensus(odds_by_outcome: dict, books, line_field: str | None = None,
               reference_lines: dict | None = None,
               weights: dict[str, float] | None = None) -> dict[str, SharpQuote] | None:
    """
    odds_by_outcome: {outcome_key: raw SportsGameOdds odds entry (has
    byBookmaker)}. De-vigs EACH book's own quote across all outcomes
    independently, then averages each outcome's fair probability across
    every book that qualified. A book missing any outcome's quote, or
    (when line_field/reference_lines are given) quoting a DIFFERENT line
    for that SPECIFIC outcome, is silently excluded from this consensus.

    reference_lines is PER OUTCOME, not one shared scalar - confirmed live
    this matters for spread, where the home and away sides carry opposite-
    sign lines (e.g. home +7.5 / away -7.5); comparing both sides against
    one reference silently zeroed out every book on one side. Total's two
    outcomes (over/under) just pass the same value for both keys.

    `weights` (added 2026-09-19, Michael: "determine which sharp book and
    how much weight should be for each events"): optional {book: weight}
    - when given, the average is weighted instead of a plain mean. Left
    as None (unweighted, unchanged behavior) for every EXISTING caller
    except normalize_sharp_moneyline(), on real evidence: a book_backtest
    run against 4,696 real predictions (295 completed NFL+CFB games, the
    4 real SHARP_BOOKS) found moneyline calibration genuinely differs by
    book (Pinnacle/Bookmaker.eu Brier ~0.077-0.079, BetOnline/Circa
    ~0.157-0.160 - roughly TWICE as good), but spread/total showed NO
    meaningful difference between books at all (~0.248-0.254 across every
    book, both markets) - weighting spread/total would add complexity for
    no real benefit, so they stay unweighted on purpose, not an oversight.
    A book missing from `weights` falls back to weight 1.0 (equal to the
    unweighted average) rather than being silently dropped.

    Returns None if no book qualified at all.
    """
    per_book_fair: dict[str, dict[str, float]] = {}
    per_book_ts: dict[str, float] = {}
    for book in books:
        book_odds = {}
        ts_seen = []
        ok = True
        for outcome, entry in odds_by_outcome.items():
            bb = (entry.get("byBookmaker") or {}).get(book)
            if not bb or bb.get("odds") is None:
                ok = False
                break
            if line_field is not None and reference_lines is not None:
                try:
                    book_line = float(bb.get(line_field))
                except (TypeError, ValueError):
                    ok = False
                    break
                if abs(book_line - reference_lines[outcome]) > 1e-9:
                    ok = False  # this book is quoting a different bet entirely
                    break
            book_odds[outcome] = bb["odds"]
            ts_seen.append(_updated_ts(bb.get("lastUpdatedAt")))
        if not ok:
            continue
        fair = devig_market(book_odds)
        if fair is not None:
            per_book_fair[book] = fair
            if ts_seen and all(t is not None for t in ts_seen):
                per_book_ts[book] = min(ts_seen)

    if not per_book_fair:
        return None

    quotes = {}
    for outcome in odds_by_outcome:
        vals = {b: pf[outcome] for b, pf in per_book_fair.items() if outcome in pf}
        if not vals:
            return None
        if weights:
            w = {b: weights.get(b, 1.0) for b in vals}
            total_w = sum(w.values())
            fair_prob = sum(vals[b] * w[b] for b in vals) / total_w
        else:
            fair_prob = sum(vals.values()) / len(vals)
        quotes[outcome] = SharpQuote(
            outcome=outcome, fair_prob=fair_prob,
            n_books=len(vals), per_book=vals,
            book_updated={b: per_book_ts[b] for b in vals if b in per_book_ts},
        )
    return quotes


def _updated_ts(v) -> float | None:
    """SportsGameOdds' lastUpdatedAt ("2026-11-29T18:04:11.000Z") -> unix seconds, or None."""
    if not v:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# Empirically derived 2026-09-19 from bot/book_backtest.py run against
# 4,696 real moneyline/spread/total predictions across 295 completed
# NFL+CFB games (see _consensus()'s `weights` docstring for the full
# numbers) - inverse-Brier weight (1/brier, normalized) on the ALL-games
# moneyline scores specifically. NOT derived from/applied to spread or
# total, where the same backtest found no real book-to-book difference.
# A book missing from a specific market's byBookmaker data still falls
# back to weight 1.0 via _consensus()'s own default, not zero.
MONEYLINE_BOOK_WEIGHTS = {
    "pinnacle": 0.338, "bookmakereu": 0.332, "betonline": 0.167, "circa": 0.164,
}


# --------------------------------------------------------------------------
# moneyline
# --------------------------------------------------------------------------

def normalize_sharp_moneyline(event: dict, sport: str, books=SHARP_BOOKS) -> tuple:
    ref = event.get("eventID", "?")
    resolve = _RESOLVERS[sport]

    away_name, home_name = _team_names(event)
    away = resolve(away_name)
    home = resolve(home_name)
    if not (away and home):
        return None, SharpReject(
            ref, f"unresolved team name(s): away={away_name!r} home={home_name!r}")
    if away == home:
        return None, SharpReject(ref, f"away == home ({away})")

    game_date = _game_date(event)
    if game_date is None:
        return None, SharpReject(ref, "missing/unparseable status.startsAt")

    odds = event.get("odds") or {}
    home_o = odds.get("points-home-game-ml-home")
    away_o = odds.get("points-away-game-ml-away")
    if not home_o or not away_o:
        return None, SharpReject(ref, "missing moneyline oddIDs")

    # Weighted by real calibration evidence (MONEYLINE_BOOK_WEIGHTS, see
    # _consensus()'s docstring) - NFL/CFB only. Tennis moneyline
    # (normalize_sharp_tennis_match(), below) stays unweighted: this
    # backtest never covered tennis books, and the "don't guess" rule
    # applies here just like everywhere else in this project - no
    # evidence, no weighting.
    quotes = _consensus({"home": home_o, "away": away_o}, books,
                        weights=MONEYLINE_BOOK_WEIGHTS)
    if quotes is None:
        return None, SharpReject(ref, "no book quoted both sides of the moneyline")

    away_q = quotes["away"]
    home_q = quotes["home"]
    sides = {
        away: SharpQuote(outcome=away, fair_prob=away_q.fair_prob,
                         n_books=away_q.n_books, per_book=away_q.per_book,
                         book_updated=away_q.book_updated),
        home: SharpQuote(outcome=home, fair_prob=home_q.fair_prob,
                         n_books=home_q.n_books, per_book=home_q.per_book,
                         book_updated=home_q.book_updated),
    }

    fns_match = _MATCH_KEY[sport]["game"]
    fns_game = _GAME_KEY[sport]["game"]
    game = NormalizedSharpGame(
        sport=sport, game_date=game_date, away=away, home=home, event_ref=ref,
        sides=sides, match_key=fns_match(game_date, away, home),
        game_key=fns_game(game_date, away, home), raw={"event": event},
    )
    return game, None


# --------------------------------------------------------------------------
# total
# --------------------------------------------------------------------------

def normalize_sharp_total(event: dict, sport: str, books=SHARP_BOOKS) -> tuple:
    ref = event.get("eventID", "?")
    resolve = _RESOLVERS[sport]

    away_name, home_name = _team_names(event)
    away = resolve(away_name)
    home = resolve(home_name)
    if not (away and home):
        return None, SharpReject(
            ref, f"unresolved team name(s): away={away_name!r} home={home_name!r}")
    if away == home:
        return None, SharpReject(ref, f"away == home ({away})")

    game_date = _game_date(event)
    if game_date is None:
        return None, SharpReject(ref, "missing/unparseable status.startsAt")

    odds = event.get("odds") or {}
    over_o = odds.get("points-all-game-ou-over")
    under_o = odds.get("points-all-game-ou-under")
    if not over_o or not under_o:
        return None, SharpReject(ref, "missing total oddIDs")

    try:
        line = float(over_o.get("bookOverUnder"))
    except (TypeError, ValueError):
        return None, SharpReject(ref, "total oddID has no usable bookOverUnder line")

    quotes = _consensus({"over": over_o, "under": under_o}, books,
                        line_field="overUnder",
                        reference_lines={"over": line, "under": line})
    if quotes is None:
        return None, SharpReject(
            ref, f"no book quoted both sides of the total at line {line}")

    fns_match = _MATCH_KEY[sport]["total"]
    fns_game = _GAME_KEY[sport]["total"]
    total = NormalizedSharpTotal(
        sport=sport, game_date=game_date, away=away, home=home, line=line,
        event_ref=ref, sides=quotes,
        match_key=fns_match(game_date, away, home, line),
        game_key=fns_game(game_date, away, home, line), raw={"event": event},
    )
    return total, None


# --------------------------------------------------------------------------
# spread
# --------------------------------------------------------------------------

def normalize_sharp_spreads(event: dict, sport: str, books=SHARP_BOOKS) -> tuple:
    """
    One SportsGameOdds spread market covers BOTH teams' lines at once
    (home-covers-its-line vs away-covers-its-line, a complementary pair),
    but bot/nfl_ingest.py and bot/cfb_ingest.py each model spread as ONE
    RECORD PER (team, line) - matching Kalshi's own per-team-per-line
    market shape. So this returns up to TWO records (one per team) rather
    than the (value, reject) shape every other normalizer here uses.
    """
    ref = event.get("eventID", "?")
    resolve = _RESOLVERS[sport]

    away_name, home_name = _team_names(event)
    away = resolve(away_name)
    home = resolve(home_name)
    if not (away and home):
        return [], [SharpReject(
            ref, f"unresolved team name(s): away={away_name!r} home={home_name!r}")]
    if away == home:
        return [], [SharpReject(ref, f"away == home ({away})")]

    game_date = _game_date(event)
    if game_date is None:
        return [], [SharpReject(ref, "missing/unparseable status.startsAt")]

    odds = event.get("odds") or {}
    home_o = odds.get("points-home-game-sp-home")
    away_o = odds.get("points-away-game-sp-away")
    if not home_o or not away_o:
        return [], [SharpReject(ref, "missing spread oddIDs")]

    try:
        home_line = float(home_o.get("bookSpread"))
        away_line = float(away_o.get("bookSpread"))
    except (TypeError, ValueError):
        return [], [SharpReject(ref, "spread oddID has no usable bookSpread line")]

    home_quotes = _consensus({"home": home_o, "away": away_o}, books,
                             line_field="spread",
                             reference_lines={"home": home_line, "away": away_line})
    if home_quotes is None:
        return [], [SharpReject(
            ref, f"no book quoted both sides of the spread at line {home_line}")]

    fns_match = _MATCH_KEY[sport]["spread"]
    fns_game = _GAME_KEY[sport]["spread"]

    home_cover = home_quotes["home"]
    away_cover = home_quotes["away"]  # same devig_market() call - sums to 1.0 with home_cover

    records = [
        NormalizedSharpSpread(
            sport=sport, game_date=game_date, away=away, home=home, team=home,
            line=home_line, event_ref=ref,
            sides={
                "cover": SharpQuote("cover", home_cover.fair_prob,
                                    home_cover.n_books, home_cover.per_book,
                                    home_cover.book_updated),
                "no_cover": SharpQuote("no_cover", 1.0 - home_cover.fair_prob,
                                       away_cover.n_books, away_cover.per_book,
                                    away_cover.book_updated),
            },
            match_key=fns_match(game_date, home, home_line),
            game_key=fns_game(game_date, away, home, home, home_line),
            raw={"event": event},
        ),
        NormalizedSharpSpread(
            sport=sport, game_date=game_date, away=away, home=home, team=away,
            line=away_line, event_ref=ref,
            sides={
                "cover": SharpQuote("cover", away_cover.fair_prob,
                                    away_cover.n_books, away_cover.per_book,
                                    away_cover.book_updated),
                "no_cover": SharpQuote("no_cover", 1.0 - away_cover.fair_prob,
                                       home_cover.n_books, home_cover.per_book,
                                    home_cover.book_updated),
            },
            match_key=fns_match(game_date, away, away_line),
            game_key=fns_game(game_date, away, home, away, away_line),
            raw={"event": event},
        ),
    ]
    return records, []


# --------------------------------------------------------------------------
# team total (CFB only) - added 2026-09-18
# --------------------------------------------------------------------------

def normalize_sharp_team_totals(event: dict, sport: str, books=SHARP_BOOKS) -> tuple:
    """
    Michael, 2026-09-18: "lets try to find more pre game markets that is
    acceptable (like all the cfb market)". Confirmed live BEFORE writing
    this that SportsGameOdds actually carries the data needed:
    points-<away|home>-game-ou-<over|under> oddIDs are each team's OWN
    total (confirmed live on a real event: away line 28.5 + home line
    21.5 = the SAME game's combined points-all-game-ou line of 49.5,
    within normal half-point rounding) — NOT the same as points-all-
    game-ou-* (the combined total normalize_sharp_total() already reads).
    Real Pinnacle/BetOnline coverage confirmed (303/260 events out of
    1,286 checked), not just an "unknown" consensus-only field.

    Deliberately simpler than normalize_sharp_spreads(): a team's own
    total oddID is ALREADY the correct, directly-comparable number, with
    no Kalshi-ladder-vs-signed-line mismatch to reconstruct around (see
    bot/ev_spread_reconstruct.py's docstring for why spread needed that
    and this doesn't) - bot/cfb_ingest.py's own NormalizedTeamTotal
    already models this as a genuine two-sided "does TEAM score more
    than N" yes/no proposition on both venues, matching here directly.

    Extended to NFL 2026-09-19 (Michael: "attempt to expand to more
    market") - nfl_ingest.py already has the identical NormalizedTeamTotal
    shape and points-<away|home>-game-ou-<over|under> is the same real
    SportsGameOdds oddID convention for both sports (already confirmed
    live for CFB above; not separately re-verified live for NFL before
    this extension, so treat NFL team_total coverage as UNVERIFIED until
    a live bot.ev_main run confirms real matched records - same "guess,
    but fail closed" posture this project used rolling tennis out before
    Pro-tier access existed). Tennis is still not in scope for this pass.
    Mirrors normalize_sharp_spreads()'s shape: returns up to TWO records
    (one per team), since each team's total is an independent bet.
    """
    ref = event.get("eventID", "?")
    resolve = _RESOLVERS[sport]

    away_name, home_name = _team_names(event)
    away = resolve(away_name)
    home = resolve(home_name)
    if not (away and home):
        return [], [SharpReject(
            ref, f"unresolved team name(s): away={away_name!r} home={home_name!r}")]
    if away == home:
        return [], [SharpReject(ref, f"away == home ({away})")]

    game_date = _game_date(event)
    if game_date is None:
        return [], [SharpReject(ref, "missing/unparseable status.startsAt")]

    odds = event.get("odds") or {}
    fns_match = _MATCH_KEY[sport]["team_total"]
    fns_game = _GAME_KEY[sport]["team_total"]

    records, rejects = [], []
    for team, side_key in ((away, "away"), (home, "home")):
        over_o = odds.get(f"points-{side_key}-game-ou-over")
        under_o = odds.get(f"points-{side_key}-game-ou-under")
        if not over_o or not under_o:
            rejects.append(SharpReject(ref, f"missing team total oddIDs for {team}"))
            continue
        try:
            line = float(over_o.get("bookOverUnder"))
        except (TypeError, ValueError):
            rejects.append(SharpReject(
                ref, f"team total oddID has no usable bookOverUnder line for {team}"))
            continue

        quotes = _consensus({"yes": over_o, "no": under_o}, books,
                            line_field="overUnder", reference_lines={"yes": line, "no": line})
        if quotes is None:
            rejects.append(SharpReject(
                ref, f"no book quoted both sides of {team}'s team total at line {line}"))
            continue

        records.append(NormalizedSharpTeamTotal(
            sport=sport, game_date=game_date, away=away, home=home, team=team,
            line=line, event_ref=ref, sides=quotes,
            match_key=fns_match(game_date, team, line),
            game_key=fns_game(game_date, away, home, team, line),
            raw={"event": event},
        ))
    return records, rejects


def ingest_sharp_team_totals(sport: str, books=SHARP_BOOKS) -> SharpIngestResult:
    records, rejects = [], []
    for event in sgo.iter_events(sport, odds_available=True):
        recs, rejs = normalize_sharp_team_totals(event, sport, books)
        records.extend(recs)
        rejects.extend(rejs)
    return SharpIngestResult(records, rejects)


# --------------------------------------------------------------------------
# tennis match winner
# --------------------------------------------------------------------------

def normalize_sharp_tennis_match(event: dict, sport: str, books=SHARP_BOOKS) -> tuple:
    """
    CONFIRMED LIVE 2026-09-15 against real Pro-tier WTA data (ATP had 0
    open events at verification time — off-hours, the same pattern
    already seen elsewhere in this project, not a bug). Every guess made
    building this blind on 2026-09-14 (before Pro access existed) turned
    out correct on the first real check: `teams.away`/`teams.home` IS the
    real schema tennis events use, `.names.long` carries the real full
    player name, and `points-away-game-ml-away`/`points-home-game-ml-home`
    ARE the real moneyline oddIDs (identical to NFL/CFB's) — confirmed by
    running `python -m bot.sharp_ingest` for real: 12 real WTA match
    records produced, 0 unresolved-name rejects, 5 benign "no book quoted
    both sides" rejects (matches not yet priced by all of pinnacle/circa/
    betonline/bookmakereu simultaneously — expected, not a bug, same
    reasoning as the NFL/CFB reject-rate note below). Mirrors
    normalize_sharp_moneyline() structurally: `_team_names()`/`_consensus()`
    are reused UNCHANGED (both are schema-generic — "away"/"home" there are
    just dict-key labels, not real physical positions), only the resolver
    swaps to tennis_players.resolve().
    """
    ref = event.get("eventID", "?")
    resolve = _RESOLVERS[sport]

    a_name, b_name = _team_names(event)
    player_a = resolve(a_name)
    player_b = resolve(b_name)
    if not (player_a and player_b):
        return None, SharpReject(
            ref, f"unresolved player name(s): a={a_name!r} b={b_name!r}")
    if player_a == player_b:
        return None, SharpReject(ref, f"player_a == player_b ({player_a})")

    match_date = _game_date(event)
    if match_date is None:
        return None, SharpReject(ref, "missing/unparseable status.startsAt")

    odds = event.get("odds") or {}
    a_o = odds.get("points-away-game-ml-away")
    b_o = odds.get("points-home-game-ml-home")
    if not a_o or not b_o:
        return None, SharpReject(ref, "missing moneyline oddIDs")

    quotes = _consensus({"a": a_o, "b": b_o}, books)
    if quotes is None:
        return None, SharpReject(ref, "no book quoted both sides of the match")

    a_q, b_q = quotes["a"], quotes["b"]
    sides = {
        player_a: SharpQuote(outcome=player_a, fair_prob=a_q.fair_prob,
                             n_books=a_q.n_books, per_book=a_q.per_book,
                             book_updated=a_q.book_updated),
        player_b: SharpQuote(outcome=player_b, fair_prob=b_q.fair_prob,
                             n_books=b_q.n_books, per_book=b_q.per_book,
                             book_updated=b_q.book_updated),
    }

    fns_match = _MATCH_KEY[sport]["match"]
    fns_game = _GAME_KEY[sport]["match"]
    lo, hi = sorted((player_a, player_b))
    match = NormalizedSharpGame(
        sport=sport, game_date=match_date, away=lo, home=hi, event_ref=ref,
        sides=sides, match_key=fns_match(match_date, player_a, player_b),
        game_key=fns_game(match_date, player_a, player_b), raw={"event": event},
    )
    return match, None


def ingest_sharp_tennis_match(sport: str, books=SHARP_BOOKS) -> SharpIngestResult:
    records, rejects = [], []
    for event in sgo.iter_events(sport, odds_available=True):
        match, reject = normalize_sharp_tennis_match(event, sport, books)
        if match is not None:
            records.append(match)
        elif reject is not None:
            rejects.append(reject)
    return SharpIngestResult(records, rejects)


# --------------------------------------------------------------------------
# top-level ingest
# --------------------------------------------------------------------------

@dataclass
class SharpIngestResult:
    records: list
    rejects: list


def ingest_sharp_moneylines(sport: str, books=SHARP_BOOKS) -> SharpIngestResult:
    records, rejects = [], []
    for event in sgo.iter_events(sport, odds_available=True):
        game, reject = normalize_sharp_moneyline(event, sport, books)
        if game is not None:
            records.append(game)
        elif reject is not None:
            rejects.append(reject)
    return SharpIngestResult(records, rejects)


def ingest_sharp_totals(sport: str, books=SHARP_BOOKS) -> SharpIngestResult:
    records, rejects = [], []
    for event in sgo.iter_events(sport, odds_available=True):
        total, reject = normalize_sharp_total(event, sport, books)
        if total is not None:
            records.append(total)
        elif reject is not None:
            rejects.append(reject)
    return SharpIngestResult(records, rejects)


def ingest_sharp_spreads(sport: str, books=SHARP_BOOKS) -> SharpIngestResult:
    records, rejects = [], []
    for event in sgo.iter_events(sport, odds_available=True):
        recs, rejs = normalize_sharp_spreads(event, sport, books)
        records.extend(recs)
        rejects.extend(rejs)
    return SharpIngestResult(records, rejects)


def _main():
    for sport in ("nfl", "cfb"):
        for name, fn in (("moneyline", ingest_sharp_moneylines),
                         ("total", ingest_sharp_totals),
                         ("spread", ingest_sharp_spreads)):
            result = fn(sport)
            print(f"{sport} {name}: {len(result.records)} records, "
                 f"{len(result.rejects)} rejects")
            for rej in result.rejects[:5]:
                print(f"    reject {rej.ref}: {rej.reason}")
    for sport in ("tennis_atp", "tennis_wta"):
        result = ingest_sharp_tennis_match(sport)
        print(f"{sport} match: {len(result.records)} records, "
             f"{len(result.rejects)} rejects")
        for rej in result.rejects[:5]:
            print(f"    reject {rej.ref}: {rej.reason}")


if __name__ == "__main__":
    _main()
