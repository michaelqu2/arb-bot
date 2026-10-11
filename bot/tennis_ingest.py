"""
Tennis ingestion + normalization — a FOURTH SPORT, added 2026-09-14
(Michael: "can we expand it into tennis now since all the other markets
are close... expand into all the tennis market and double check with all
the fix and stuff"). Same discipline as every prior sport here: research
live data first, then ingest -> resolution review -> matcher -> fee/arb
math -> tests, each layer checked against live data before the next.

**Scope, stated explicitly (the same way CLAUDE.md scopes every sport)**:
lawn tennis only, NOT table tennis (a completely different Kalshi
category - KXTTMATCH/KXTABLETENNIS/etc - despite the name similarity).
ATP (men's) and WTA (women's) tours. Doubles (Kalshi KXATPDOUBLES/
KXWTADOUBLES, Polymarket US series 266/275) and every prop/futures market
(aces, exact score, rankings, "player to reach round", tournament-winner
futures, per-tournament brackets like "ATP Miami") are OUT of scope for
this pass, the same way MLB stayed out of player props and CFB stayed out
of quarter-scoped markets on its first pass - candidates for later, not
missed by accident. Six CORE families confirmed live to exist on BOTH
venues with a genuine cross-venue counterpart:

    Kalshi series      Polymarket US sportsMarketType         Shape
    KX<TOUR>MATCH       tennis_match_winner                   match winner (anchor)
    KX<TOUR>GTOTAL      tennis_match_total_games               combined games, O/U ladder
    KX<TOUR>GSPREAD     tennis_match_games_spread              game differential
    KX<TOUR>SETWINNER   tennis_set_<N>_winner (N=1..5)         who wins set N
    KX<TOUR>SSPREAD     tennis_match_sets_spread                set differential
    KX<TOUR>TOTALSETS   tennis_match_total_sets                 total sets, O/U ladder

**CONFIRMED LIVE ASYMMETRY, not a bug**: WTA has NO KXWTAGSPREAD /
KXWTASSPREAD / KXWTATOTALSETS series on Kalshi at all (checked directly:
`GET /series/KXWTAGSPREAD` -> 404, while `GET /series/KXWTASETWINNER` ->
200) even though Polymarket US lists all six types for BOTH tours. So
`ingest_game_spreads("wta")` / `ingest_set_spreads("wta")` /
`ingest_total_sets("wta")` will simply never produce a Kalshi record and
therefore never match — verified this doesn't need special-casing:
Kalshi's own `/markets?series_ticker=<nonexistent>` returns `{markets:
[]}`, not an error, so the ingest code below is genuinely identical for
both tours; the asymmetry falls out of live data, not a code branch.

**Built as ONE parametrized module per family (not two per family)**,
mirroring bot/nfl_periods.py's justified exception: ATP and WTA wording
was confirmed live to be byte-parallel modulo the player names/tournament
(checked directly for match/game_total/set_winner - the three families
both tours actually have), and both tours' Kalshi series follow one
mechanical naming rule confirmed for all nine real series that exist
(`KX<TOUR><SUFFIX>`, TOUR in {ATP,WTA}, SUFFIX in {MATCH,GTOTAL,GSPREAD,
SETWINNER,SSPREAD,TOTALSETS}) - so `TOURS[tour]["kalshi_prefix"]` is
concatenated with a family suffix rather than needing 9 separately
hand-typed config constants (nfl_periods.py's own precedent used explicit
constants because NFL's period-to-ticker mapping wasn't this mechanical;
tennis's tour-to-ticker mapping is, confirmed against all 9 real series,
so the shortcut is verified, not guessed).

**Player-name resolution — a new design, neither mlb_teams.py's
hand-typed roster nor cfb_teams.py's normalize+alias table fit.** See
bot/tennis_players.py's own module docstring for the full research
writeup: thousands of active players rules out a fixed roster; both
venues use the player's real name (no systematic abbreviation split like
CFB's "St."/"State"), so `resolve()` there is a first-name+last-name
reduction rule, confirmed live against every name in this project's
currently-open Kalshi ATP+WTA matches (39/42 resolved on an exact
normalized match; the 3 that didn't were inconsistent middle-name
handling in BOTH directions, all fixed by the same first+last rule).
Never trust Kalshi's 3-letter ticker-suffix player code (e.g. "-ZVE"
for Zverev) as an identifier by itself - a real collision risk with two
different surnames sharing a 3-letter prefix - the literal rules_primary
sentence is always parsed for the full name instead, same "ticker codes
are for humans, text is for computers" discipline as every other sport.

**Match winner's "<p1> vs <p2>" clause is SURNAMES ONLY, unlike every
other family (confirmed live)**: "If Alexander Zverev wins the Zverev vs
Shelton professional tennis match in the 2026 US Open Men Singles Final
after a ball has been played..." - so match winner can't get its second
player from that clause. Instead it's grouped by `event_ticker` exactly
like moneyline in every other sport (two Kalshi markets share one event,
each contributing ITS OWN player's full name via its own "If <player>
wins..." clause) - normalize_kalshi_match() mirrors
mlb_ingest.normalize_kalshi_event()'s grouping shape, not a single-market
parse. The other five families' "<p1> vs <p2>" clause DOES use full names
(confirmed: "Alexander Zverev vs Ben Shelton professional tennis
match...") - those are single-market parses, one Kalshi market already
being a complete two-sided (or one-of-a-ladder) instrument.

**The pos/neg-reads-backwards gotcha strikes again, confirmed live,
same shape as MLB/CFB/NFL spread**: Polymarket US's game/set spread
slugs anchor on ONE player (the event's `long` side) with a pos/neg
suffix - `asc-wta-tatmar-taytow-2026-09-13-gs-neg-1pt5` is about the
ANCHOR player (Maria, `long=True`), `-gs-pos-4pt5` is about the OTHER
player (Townsend) - confirmed by reading the literal `description` text
("This market will settle to Yes if Taylor Townsend wins by more than
4.5 games...") side by side with the slug, exactly the way this was
caught for MLB/CFB/NFL. The slug's pos/neg + anchor is NOT trusted;
`normalize_polymarket_game_spread()`/`_set_spread()` parse the
description's literal subject player, resolve it, and compare against
the market's own two physical `marketSides` to decide which physical
side (long/short) prices "the subject player covers this line" - same
`subject_is_long` field name pattern as every other spread family's
`cover_is_long` (renamed since "covers a spread" doesn't read naturally
for "wins by more than N games", but the mechanics are identical).

**No explicit date clause in ANY tennis rules_primary sentence**, unlike
every team sport's "originally scheduled for <Month> <Day>, <Year>"
clause - tennis's sentences only name the tournament/round
("...in the 2026 US Open Men Singles Final..."). The date instead comes
from Kalshi's own `occurrence_datetime` field, converted to ET (same
_ET conversion this project already uses for MLB/CFB/NFL) and
cross-checked against the ticker's embedded date - confirmed live across
8 real open WTA matches that these always agree (a match at
"2026-09-15T02:00:00Z" is a "26SEP14" ticker because 10pm ET Sep 14 is
2am UTC Sep 15 - the same UTC-crosses-midnight pattern already handled
for other sports, not a new failure mode).

**A real, confirmed-live scheduling quirk that broke the naive
ticker/slug-date cross-check every other sport here uses**: tennis
matches get bumped between days within a tournament far more often than
a team sport's fixed kickoff time ever does (order-of-play changes, a
rain delay, the preceding match running long) - confirmed live: a real
open WTA match's Polymarket US event slug read "...-2026-09-13" (fixed
at creation) while its live `startTime` had since moved to
"2026-09-14T19:30:00Z" - a full calendar day later, not a UTC/ET
boundary artifact (the event's own `createdAt`/`updatedAt` timestamps
were two days apart, confirming a real reschedule happened after the
slug was assigned). Every other sport in this codebase treats a ticker/
slug-vs-actual-date disagreement as a hard reject, because for a fixed
weekly kickoff time it really would mean a bug; here it's the NORMAL
case (the very first live batch pulled showed the large majority of
open matches with this exact "slug date != current start date"
pattern). So tennis does NOT hard-reject on this - the actual current
scheduled date (from Kalshi's `occurrence_datetime` / Polymarket US's
`startTime`) is used as the canonical match date, and the ticker/slug's
original date is only used as a FALLBACK when the live date is missing,
never as a rejection trigger.

*** THE MOST IMPORTANT FINDING OF THIS BUILD - A REAL, CONFIRMED
RESOLUTION-RULE MISMATCH, NOT A RARE TAIL RISK ***

See bot/tennis_resolution.py for the full writeup and the flags this
produces. Short version: when a player RETIRES mid-match (this is not
rare in professional tennis - it happens with real, ongoing frequency,
not like a rainout), Polymarket US's match-winner rule is a clean,
deterministic "the opponent will be recorded as the winner" (confirmed
live from the market's own settlement `description`). Kalshi's official
contract-terms PDF for the closest documented family (TENNISSETWINNER,
downloaded and read directly since KXATPMATCH/KXWTAMATCH's own
`contract_url` turned out to be a WRONG/mislabeled link - literally
titled "ACHIEVEMENTS Amendment" in its own PDF metadata, not a tennis
document at all) states retirement resolves to "the last fair price as
determined at the sole discretion of the Exchange" - a discretionary
ESTIMATE, not a guaranteed $1.00 to the surviving player. Polymarket
US's OTHER five families (game total, game spread, set winner, set
spread, total sets) use a "settle definitively if already decided before
the retirement, else fair price" template that DOES match Kalshi's
GAMEDIFF/WINMARGIN/TOTALSETS/TOTALGAMES PDFs almost word for word - only
MATCH WINNER is the outlier. This means an arb built on match winner
carries a REAL, non-negligible risk of the two legs failing to hedge
cleanly during a mid-match retirement: Polymarket US pays the surviving
player's leg $1.00 while Kalshi could settle its leg to some Exchange-
discretion estimate well short of $1.00 (or above $0.00 on the "losing"
side) - a real, uncompensated loss on one leg without an offsetting gain
on the other, not just a data-quality nit. This is NOT treated as
accepted small tail risk the way MLB's rainout/tie mismatches are -
retirements are common enough in tennis that this needs to be surfaced
loudly, which is why it's repeated here, in tennis_resolution.py, and in
CLAUDE.md, rather than filed away as one bullet point.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from . import config, kalshi_client, polymarket_client
from . import pm_spread_wording
from .tennis_players import resolve

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - zoneinfo data missing (needs `tzdata` on Windows)
    _ET = timezone(timedelta(hours=-4))

VENUE_KALSHI = "kalshi"
VENUE_PM = "polymarket_us"
SPORT = "tennis"

# --------------------------------------------------------------------------
# tour metadata — the one place the ATP/WTA substitution table lives,
# mirroring bot/nfl_periods.py's PERIODS dict. See module docstring for
# why this level of parametrization (by tour, not by family) is the
# justified one here.
# --------------------------------------------------------------------------

TOURS: dict[str, dict] = {
    # extra_match_series (2026-10-11, Michael: "add atp market"): Kalshi lists
    # ATP Challenger match winners as their OWN series (KXATPCHALLENGERMATCH,
    # 134 open markets at add time) with rules text word-for-word identical
    # to KXATPMATCH (same "after a ball has been played" / fair-price
    # template, same fee_multiplier 1) - while Polymarket US lists those same
    # matches inside its main ATP series (16): 128 of 133 Kalshi Challenger
    # players were present there. So they flow through the identical
    # match-winner normalize/match path; only the Kalshi series list grows.
    # Like main-tour match winner, these inherit the retirement-settlement
    # mismatch (bot/tennis_resolution.py) and stay monitor-only.
    "atp": dict(label="ATP", kalshi_prefix="KXATP",
               pm_series_id=config.POLYMARKET_US_TENNIS_ATP_SERIES_ID,
               extra_match_series=("KXATPCHALLENGERMATCH",)),
    "wta": dict(label="WTA", kalshi_prefix="KXWTA",
               pm_series_id=config.POLYMARKET_US_TENNIS_WTA_SERIES_ID),
}

_FAMILY_SUFFIX = dict(match="MATCH", game_total="GTOTAL", game_spread="GSPREAD",
                      set_winner="SETWINNER", set_spread="SSPREAD",
                      total_sets="TOTALSETS")


def _kalshi_series(tour: str, family: str) -> str:
    return TOURS[tour]["kalshi_prefix"] + _FAMILY_SUFFIX[family]


# --------------------------------------------------------------------------
# shared records
# --------------------------------------------------------------------------

@dataclass
class Side:
    """One priceable outcome. `side` is the outcome label - a canonical
    player key for match/set-winner, "over"/"under" for the two totals
    families, "cover"/"no_cover" for the two spread families (kept as
    "cover" rather than inventing a new label, even though "wins by more
    than N" doesn't use the word "cover" - same shape as every other
    spread family in this codebase, easiest for arb_scanner to share)."""
    side: str
    ref: str
    bid: float | None
    ask: float | None
    price_source: str
    ask_size: float | None = None


@dataclass
class Reject:
    venue: str
    ref: str
    reason: str


@dataclass
class IngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_records(self) -> list:
        return self.kalshi + self.polymarket


# --------------------------------------------------------------------------
# family 1: match winner
# --------------------------------------------------------------------------

@dataclass
class NormalizedMatch:
    venue: str
    sport: str
    tour: str
    match_date: date
    player_a: str
    player_b: str
    event_ref: str
    sides: dict
    match_key: str
    game_key: str
    scheduled_text: str | None = None
    start_utc: datetime | None = None
    live_state: str | None = None
    flags: list = field(default_factory=list)
    raw: dict | None = None

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values())


def _match_key(tour: str, match_date: date, a: str, b: str) -> str:
    lo, hi = sorted((a, b))
    return f"tennis{tour}match|{match_date.isoformat()}|{lo}-{hi}"


def _match_game_key(tour: str, match_date: date, a: str, b: str) -> str:
    return f"tennis{tour}match|{match_date.isoformat()}|{a}-{b}"


# --------------------------------------------------------------------------
# parsing helpers
# --------------------------------------------------------------------------

def _num(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


def _money(value) -> float | None:
    if isinstance(value, dict):
        value = value.get("value")
    return _num(value)


def _parse_iso_utc(value: str) -> datetime | None:
    if not value:
        return None
    txt = value.strip().replace(" ", "T", 1)
    txt = re.sub(r"([+-]\d{2})$", r"\1:00", txt)
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_MONTH_NUM = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], start=1)}


def _ticker_date(event_ticker: str) -> date | None:
    """Pull the embedded YYMONDD date out of a Kalshi event ticker.
    Works for the plain "<prefix>-<yymondd><blob>" shape every family
    except set_winner uses, and set_winner's
    "<prefix>-<yymondd><blob>-<setnum>" shape too, since this just
    searches for a yymondd-shaped run anywhere in the string rather than
    anchoring on a fixed trailing shape - verified against real tickers
    from all six families."""
    m = re.search(r"(\d{2})([A-Z]{3})(\d{2})", event_ticker or "")
    if not m:
        return None
    yy, mon, dd = m.groups()
    month = _MONTH_NUM.get(mon)
    if not month:
        return None
    try:
        return date(2000 + int(yy), month, int(dd))
    except ValueError:
        return None


def _occurrence_et_date(mk: dict) -> date | None:
    dt = _parse_iso_utc(mk.get("occurrence_datetime") or mk.get("expiration_time") or "")
    return dt.astimezone(_ET).date() if dt else None


# --- Kalshi rules_primary patterns, one per family (confirmed live) -----

_KALSHI_MATCH_RE = re.compile(
    r"If (?P<player>.+?) wins the .+? vs .+? professional tennis match in "
    r"the (?P<tournament>.+?) after a ball has been played")

_KALSHI_GAME_TOTAL_RE = re.compile(
    r"If the number of completed games in the full match is above "
    r"(?P<line>\d+(?:\.5)?) in the (?P<p1>.+?) vs (?P<p2>.+?) professional "
    r"tennis match in the (?P<tournament>.+?), then")

_KALSHI_GAME_SPREAD_RE = re.compile(
    r"If the game differential in favor of (?P<player>.+?) across the full "
    r"match is above (?P<line>\d+(?:\.5)?) games in the (?P<p1>.+?) vs "
    r"(?P<p2>.+?) professional tennis match in the (?P<tournament>.+?), then")

_KALSHI_SET_WINNER_RE = re.compile(
    r"If (?P<player>.+?) wins set (?P<set_number>\d) in the (?P<p1>.+?) vs "
    r"(?P<p2>.+?) professional tennis match in the (?P<tournament>.+?), then")

_KALSHI_SET_SPREAD_RE = re.compile(
    r"If (?P<player>.+?) wins by over (?P<line>\d+(?:\.5)?) sets in the "
    r"(?P<p1>.+?) vs (?P<p2>.+?) professional tennis match in the "
    r"(?P<tournament>.+?), then")

_KALSHI_TOTAL_SETS_RE = re.compile(
    r"If above (?P<line>\d+(?:\.5)?) sets are played in the (?P<p1>.+?) vs "
    r"(?P<p2>.+?) professional tennis match in the (?P<tournament>.+?), then")


# --- Polymarket US slug/description patterns, one per family -------------

_PM_MATCH_DESC_RE = re.compile(
    r"settle to the winner of the .+? (?P<tour>ATP|WTA) match", re.I)

_PM_GAME_TOTAL_DESC_RE = re.compile(
    r"settle to Yes if over (?P<line>\d+(?:\.5)?) games are played across "
    r"the full .+? (?:ATP|WTA) match", re.I)

_PM_GAME_SPREAD_DESC_RE = re.compile(
    r"settle to Yes if (?P<player>.+?) wins by more than (?P<line>\d+(?:\.5)?) "
    r"games across the full .+? (?:ATP|WTA) match", re.I)

_PM_SET_WINNER_DESC_RE = re.compile(
    r"settle to the winner of Set (?P<set_number>\d) in the .+? "
    r"(?:ATP|WTA) match", re.I)

_PM_SET_SPREAD_DESC_RE = re.compile(
    r"settle to Yes if (?P<player>.+?) wins by more than (?P<line>\d+(?:\.5)?) "
    r"sets in the .+? (?:ATP|WTA) match", re.I)

_PM_TOTAL_SETS_DESC_RE = re.compile(
    r"settle to Yes if over (?P<line>\d+(?:\.5)?) sets are played in the "
    r".+? (?:ATP|WTA) match", re.I)

_PM_EVENT_TICKER_RE = re.compile(
    r"^(atp|wta)-([a-z0-9]{2,20})-([a-z0-9]{2,20})-(\d{4})-(\d{2})-(\d{2})$")


def _pm_players(event: dict) -> tuple[str | None, str | None, dict, dict]:
    """Returns (player_a_key, player_b_key, team_a_raw, team_b_raw) from
    the event's own `teams` list, in event order (a=teams[0], b=teams[1])
    - NOT necessarily the long/short physical order, which callers must
    read from each market's own marketSides."""
    teams = event.get("teams") or []
    if len(teams) != 2:
        return None, None, {}, {}
    a, b = teams[0], teams[1]
    return (resolve(a.get("safeName") or a.get("name")),
           resolve(b.get("safeName") or b.get("name")), a, b)


def _pm_side_player(side: dict) -> str | None:
    team = side.get("team") or {}
    return resolve(team.get("name") or team.get("safeName")) or resolve(
        side.get("description"))


# --------------------------------------------------------------------------
# normalization: match winner
# --------------------------------------------------------------------------

def normalize_kalshi_match(tour: str, markets: list) -> tuple:
    """markets: raw Kalshi market dicts sharing one event_ticker (normally
    2 - one per player). Mirrors mlb_ingest.normalize_kalshi_event()'s
    grouping shape, since match winner's "<p1> vs <p2>" clause is
    surnames-only and can't give us the second player directly - see
    module docstring."""
    event_ref = (markets[0].get("event_ticker") or "?") if markets else "?"

    parsed = []
    for mk in markets:
        m = _KALSHI_MATCH_RE.search(mk.get("rules_primary", ""))
        if not m:
            return None, Reject(VENUE_KALSHI, mk.get("ticker", event_ref),
                                "rules_primary did not match expected match wording")
        player = resolve(m.group("player"))
        if not player:
            return None, Reject(VENUE_KALSHI, mk.get("ticker", event_ref),
                                f"unresolved player name: {m.group('player')!r}")
        et_date = _occurrence_et_date(mk)
        parsed.append((mk, player, et_date))

    dates = {p[2] for p in parsed if p[2] is not None}
    if len(dates) > 1:
        return None, Reject(VENUE_KALSHI, event_ref,
                            f"markets in event disagree on date: {dates}")
    match_date = dates.pop() if dates else None

    players = [p[1] for p in parsed]
    if len(set(players)) != len(players):
        return None, Reject(VENUE_KALSHI, event_ref,
                            f"duplicate player across sibling markets: {players}")
    if len(players) != 2:
        return None, Reject(VENUE_KALSHI, event_ref,
                            f"expected exactly 2 sibling markets, found {len(players)}")

    ticker_date = _ticker_date(event_ref)
    flags: list = []
    if match_date is None:
        match_date = ticker_date
    if match_date is None:
        return None, Reject(VENUE_KALSHI, event_ref, "could not determine match date")
    # NOT a reject — see module docstring's scheduling-quirk note: tennis
    # matches get bumped between days within a tournament routinely, and
    # the ticker's date is fixed at creation while occurrence_datetime
    # tracks the current actual time. Informational only.
    if ticker_date is not None and ticker_date != match_date:
        flags.append(f"ticker date {ticker_date} != current occurrence date "
                    f"{match_date} (match likely rescheduled within the tournament)")

    sides = {}
    for mk, player, _d in parsed:
        ask = _num(mk.get("yes_ask_dollars"))
        if not ask:
            flags.append(f"{player}: no ask quoted (illiquid)")
        status = (mk.get("status") or "").lower()
        if status not in ("active", "open"):
            flags.append(f"{player}: market status {status!r}")
        sides[player] = Side(side=player, ref=mk.get("ticker", ""),
                             bid=_num(mk.get("yes_bid_dollars")), ask=ask,
                             price_source="kalshi_top_of_book",
                             ask_size=_num(mk.get("yes_ask_size_fp")))

    player_a, player_b = sorted(players)
    match = NormalizedMatch(
        venue=VENUE_KALSHI, sport=SPORT, tour=tour, match_date=match_date,
        player_a=player_a, player_b=player_b, event_ref=event_ref, sides=sides,
        match_key=_match_key(tour, match_date, player_a, player_b),
        game_key=_match_game_key(tour, match_date, players[0], players[1]),
        flags=flags, raw={"markets": markets},
    )
    return match, None


def normalize_polymarket_match(tour: str, enriched: dict) -> tuple:
    """enriched: one {"event", "match", "bbo"} dict from
    polymarket_client.list_tennis_matches()."""
    event = enriched.get("event", {})
    market = enriched.get("match", {})
    bbo = enriched.get("bbo") or {}
    ref = market.get("slug") or event.get("slug", "?")

    slug_match = _PM_EVENT_TICKER_RE.match(event.get("ticker", ""))
    if not slug_match:
        return None, Reject(VENUE_PM, ref,
                            f"event ticker is not a match ticker: {event.get('ticker')!r}")
    slug_tour, _a_abbr, _b_abbr, yr, mo, dy = slug_match.groups()
    if slug_tour != tour:
        return None, Reject(VENUE_PM, ref, f"tour mismatch: slug={slug_tour} expected={tour}")
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, "unparseable date in event ticker")

    if market.get("sportsMarketType") != polymarket_client.TENNIS_MATCH_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a match-winner market: {market.get('sportsMarketType')!r}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    p_long = _pm_side_player(sides_by_long[True])
    p_short = _pm_side_player(sides_by_long[False])
    if not (p_long and p_short):
        return None, Reject(VENUE_PM, ref, "unresolved player on a physical marketSide")
    if p_long == p_short:
        return None, Reject(VENUE_PM, ref, f"both sides resolved to the same player ({p_long})")

    state = bbo.get("state")
    if state and state != "MARKET_STATE_OPEN":
        return None, Reject(VENUE_PM, ref, f"market state is {state}")
    if market.get("closed"):
        return None, Reject(VENUE_PM, ref, "market is closed")

    flags: list = []
    start_utc = _parse_iso_utc(event.get("startTime") or market.get("gameStartTime"))
    if start_utc is not None:
        et_date = start_utc.astimezone(_ET).date()
        # NOT a reject — see module docstring's scheduling-quirk note:
        # the slug's date is fixed at creation; startTime tracks the
        # match's CURRENT actual scheduled time, which routinely moves a
        # day within a tournament (order-of-play changes, rain delays).
        if et_date != slug_date:
            flags.append(f"slug date {slug_date} != current start ET date "
                        f"{et_date} (match likely rescheduled within the tournament)")
        match_date = et_date
    else:
        match_date = slug_date

    long_ask = _money(bbo.get("longQuote"))
    short_ask = _money(bbo.get("shortQuote"))
    long_bid = _money(bbo.get("bestBid"))
    short_bid = round(1 - long_ask, 4) if long_ask is not None else None

    if long_ask is None:
        flags.append(f"{p_long}: no live ask quoted")
    if short_ask is None:
        flags.append(f"{p_short}: no live ask quoted")

    sides = {
        p_long: Side(side=p_long, ref=ref, bid=long_bid, ask=long_ask,
                    price_source="pmus_long_quote"),
        p_short: Side(side=p_short, ref=ref, bid=short_bid, ask=short_ask,
                     price_source="pmus_short_quote"),
    }

    player_a, player_b = sorted((p_long, p_short))
    period = (event.get("period") or "").strip()
    match = NormalizedMatch(
        venue=VENUE_PM, sport=SPORT, tour=tour, match_date=match_date,
        player_a=player_a, player_b=player_b, event_ref=ref, sides=sides,
        match_key=_match_key(tour, match_date, player_a, player_b),
        game_key=_match_game_key(tour, match_date, p_long, p_short),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return match, None


def ingest_matches(tour: str, kalshi_markets: list | None = None,
                   polymarket_matches: list | None = None, *,
                   max_days_ahead: int | None = None) -> IngestResult:
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=_kalshi_series(tour, "match"), status="open")
        for extra in TOURS[tour].get("extra_match_series", ()):
            kalshi_markets = kalshi_markets + kalshi_client.list_markets(
                series_ticker=extra, status="open")
    if polymarket_matches is None:
        polymarket_matches = polymarket_client.list_tennis_matches(
            TOURS[tour]["pm_series_id"], max_days_ahead)

    by_event: dict[str, list] = {}
    for mk in kalshi_markets:
        by_event.setdefault(mk.get("event_ticker", "?"), []).append(mk)

    kalshi_out, rejects = [], []
    for event_ref, markets in by_event.items():
        m, reject = normalize_kalshi_match(tour, markets)
        if m:
            kalshi_out.append(m)
        else:
            rejects.append(reject)

    poly_out = []
    for enriched in polymarket_matches:
        m, reject = normalize_polymarket_match(tour, enriched)
        if m:
            poly_out.append(m)
        else:
            rejects.append(reject)

    return IngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


# --------------------------------------------------------------------------
# family 2 & 6: game total / total sets — identical shape (one Kalshi
# market is already a complete Over/Under instrument, ladder of lines;
# Polymarket US's `long`=Over/`short`=Under with team=None on both sides,
# confirmed live), so both share ONE pair of normalize functions
# parametrized by `unit` ("games"/"sets") rather than being duplicated.
# --------------------------------------------------------------------------

@dataclass
class NormalizedTotal:
    venue: str
    sport: str
    tour: str
    unit: str  # "games" | "sets"
    match_date: date
    player_a: str
    player_b: str
    line: float
    event_ref: str
    sides: dict
    match_key: str
    game_key: str
    scheduled_text: str | None = None
    start_utc: datetime | None = None
    live_state: str | None = None
    flags: list = field(default_factory=list)
    raw: dict | None = None

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values())


def _total_match_key(tour: str, unit: str, match_date: date, a: str, b: str,
                     line: float) -> str:
    lo, hi = sorted((a, b))
    return f"tennis{tour}total{unit}|{match_date.isoformat()}|{lo}-{hi}|{line}"


_TOTAL_RULES_RE = {
    "games": _KALSHI_GAME_TOTAL_RE,
    "sets": _KALSHI_TOTAL_SETS_RE,
}
_TOTAL_PM_DESC_RE = {
    "games": _PM_GAME_TOTAL_DESC_RE,
    "sets": _PM_TOTAL_SETS_DESC_RE,
}


def normalize_kalshi_total(tour: str, unit: str, mk: dict) -> tuple:
    ticker = mk.get("ticker", "?")
    rules_re = _TOTAL_RULES_RE[unit]
    m = rules_re.search(mk.get("rules_primary", ""))
    if not m:
        return None, Reject(VENUE_KALSHI, ticker,
                            f"rules_primary did not match expected total {unit} wording")

    p1 = resolve(m.group("p1"))
    p2 = resolve(m.group("p2"))
    if not (p1 and p2):
        return None, Reject(VENUE_KALSHI, ticker,
                            f"unresolved player name(s): {m.group('p1')!r}/{m.group('p2')!r}")
    if p1 == p2:
        return None, Reject(VENUE_KALSHI, ticker, f"p1 == p2 ({p1})")

    line = float(m.group("line"))
    floor_strike = _num(mk.get("floor_strike"))
    if floor_strike is not None and abs(floor_strike - line) > 1e-9:
        return None, Reject(VENUE_KALSHI, ticker,
                            f"rules_primary line {line} != floor_strike {floor_strike}")
    strike_type = (mk.get("strike_type") or "").lower()
    if strike_type and strike_type != "greater":
        return None, Reject(VENUE_KALSHI, ticker,
                            f"unexpected strike_type {strike_type!r}")

    event_ticker = mk.get("event_ticker", "")
    ticker_date = _ticker_date(event_ticker)
    occ_date = _occurrence_et_date(mk)
    match_date = occ_date or ticker_date
    if match_date is None:
        return None, Reject(VENUE_KALSHI, ticker, "could not determine match date")

    flags: list = []
    if ticker_date is not None and occ_date is not None and ticker_date != occ_date:
        flags.append(f"ticker date {ticker_date} != current occurrence date "
                    f"{occ_date} (match likely rescheduled within the tournament)")

    over_ask = _num(mk.get("yes_ask_dollars"))
    under_ask = _num(mk.get("no_ask_dollars"))
    if over_ask is None:
        flags.append("over: no ask quoted (illiquid)")
    if under_ask is None:
        flags.append("under: no ask quoted (illiquid)")

    sides = {
        "over": Side(side="over", ref=ticker, bid=_num(mk.get("yes_bid_dollars")),
                    ask=over_ask, price_source="kalshi_top_of_book",
                    ask_size=_num(mk.get("yes_ask_size_fp"))),
        "under": Side(side="under", ref=ticker, bid=_num(mk.get("no_bid_dollars")),
                     ask=under_ask, price_source="kalshi_top_of_book"),
    }

    total = NormalizedTotal(
        venue=VENUE_KALSHI, sport=SPORT, tour=tour, unit=unit, match_date=match_date,
        player_a=min(p1, p2), player_b=max(p1, p2), line=line, event_ref=ticker,
        sides=sides, match_key=_total_match_key(tour, unit, match_date, p1, p2, line),
        game_key=_total_match_key(tour, unit, match_date, p1, p2, line),
        flags=flags, raw={"market": mk},
    )
    return total, None


def normalize_polymarket_total(tour: str, unit: str, entry: dict) -> tuple:
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    expected_type = (polymarket_client.TENNIS_GAME_TOTAL_TYPE if unit == "games"
                     else polymarket_client.TENNIS_TOTAL_SETS_TYPE)
    if market.get("sportsMarketType") != expected_type:
        return None, Reject(VENUE_PM, ref,
                            f"not a total {unit} market: {market.get('sportsMarketType')!r}")

    slug_match = _PM_EVENT_TICKER_RE.match(event.get("ticker", ""))
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected event ticker: {event.get('ticker')!r}")
    slug_tour, _a, _b, yr, mo, dy = slug_match.groups()
    if slug_tour != tour:
        return None, Reject(VENUE_PM, ref, f"tour mismatch: slug={slug_tour} expected={tour}")
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, "unparseable date in event ticker")

    p1, p2, _t1, _t2 = _pm_players(event)
    if not (p1 and p2):
        return None, Reject(VENUE_PM, ref, "unresolved player(s) on the event")
    if p1 == p2:
        return None, Reject(VENUE_PM, ref, f"p1 == p2 ({p1})")

    desc = market.get("description") or ""
    m = _TOTAL_PM_DESC_RE[unit].search(desc)
    if not m:
        return None, Reject(VENUE_PM, ref,
                            f"description did not match expected total {unit} wording")
    line = float(m.group("line"))
    struct_line = _num(market.get("line"))
    if struct_line is not None and abs(struct_line - line) > 1e-9:
        return None, Reject(VENUE_PM, ref,
                            f"description line {line} != market line {struct_line}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    state = bbo.get("state")
    if state and state != "MARKET_STATE_OPEN":
        return None, Reject(VENUE_PM, ref, f"market state is {state}")
    if market.get("closed"):
        return None, Reject(VENUE_PM, ref, "market is closed")

    flags: list = []
    start_utc = _parse_iso_utc(event.get("startTime") or market.get("gameStartTime"))
    if start_utc is not None:
        et_date = start_utc.astimezone(_ET).date()
        if et_date != slug_date:
            flags.append(f"slug date {slug_date} != current start ET date "
                        f"{et_date} (match likely rescheduled within the tournament)")
        match_date = et_date
    else:
        match_date = slug_date

    over_ask = _money(bbo.get("longQuote"))
    under_ask = _money(bbo.get("shortQuote"))
    over_bid = _money(bbo.get("bestBid"))
    under_bid = round(1 - over_ask, 4) if over_ask is not None else None
    if over_ask is None:
        flags.append("over: no live ask quoted")
    if under_ask is None:
        flags.append("under: no live ask quoted")

    sides = {
        "over": Side(side="over", ref=ref, bid=over_bid, ask=over_ask,
                    price_source="pmus_long_quote"),
        "under": Side(side="under", ref=ref, bid=under_bid, ask=under_ask,
                     price_source="pmus_short_quote"),
    }

    period = (event.get("period") or "").strip()
    total = NormalizedTotal(
        venue=VENUE_PM, sport=SPORT, tour=tour, unit=unit, match_date=match_date,
        player_a=min(p1, p2), player_b=max(p1, p2), line=line, event_ref=ref,
        sides=sides, match_key=_total_match_key(tour, unit, match_date, p1, p2, line),
        game_key=_total_match_key(tour, unit, match_date, p1, p2, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return total, None


def ingest_totals(tour: str, unit: str, kalshi_markets: list | None = None,
                  polymarket_totals: list | None = None, *,
                  max_days_ahead: int | None = None) -> IngestResult:
    if kalshi_markets is None:
        family = "game_total" if unit == "games" else "total_sets"
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=_kalshi_series(tour, family), status="open")
    if polymarket_totals is None:
        series_id = TOURS[tour]["pm_series_id"]
        polymarket_totals = (polymarket_client.list_tennis_game_totals(series_id, max_days_ahead)
                            if unit == "games"
                            else polymarket_client.list_tennis_total_sets(series_id, max_days_ahead))

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        t, reject = normalize_kalshi_total(tour, unit, mk)
        if t:
            kalshi_out.append(t)
        else:
            rejects.append(reject)

    poly_out = []
    for entry in polymarket_totals:
        t, reject = normalize_polymarket_total(tour, unit, entry)
        if t:
            poly_out.append(t)
        else:
            rejects.append(reject)

    return IngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def ingest_game_totals(tour: str, **kwargs) -> IngestResult:
    return ingest_totals(tour, "games", **kwargs)


def ingest_total_sets(tour: str, **kwargs) -> IngestResult:
    return ingest_totals(tour, "sets", **kwargs)


# --------------------------------------------------------------------------
# family 3 & 5: game spread / set spread — identical shape (a player-
# specific "wins by more than N <unit>" proposition), same pos/neg-reads-
# backwards gotcha on Polymarket US as every other spread family in this
# codebase (see module docstring) - parametrized by `unit` for the same
# reason totals above are.
# --------------------------------------------------------------------------

@dataclass
class NormalizedSpread:
    venue: str
    sport: str
    tour: str
    unit: str  # "games" | "sets"
    match_date: date
    player_a: str
    player_b: str
    player: str  # the SUBJECT of "wins by more than N <unit>"
    line: float
    event_ref: str
    sides: dict
    match_key: str
    game_key: str
    scheduled_text: str | None = None
    start_utc: datetime | None = None
    live_state: str | None = None
    flags: list = field(default_factory=list)
    raw: dict | None = None
    subject_is_long: bool | None = None  # Polymarket US only

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values())


def _spread_match_key(tour: str, unit: str, match_date: date, player: str,
                      line: float) -> str:
    return f"tennis{tour}spread{unit}|{match_date.isoformat()}|{player}|{line}"


def _spread_game_key(tour: str, unit: str, match_date: date, a: str, b: str,
                     player: str, line: float) -> str:
    lo, hi = sorted((a, b))
    return f"tennis{tour}spread{unit}|{match_date.isoformat()}|{lo}-{hi}|{player}|{line}"


_SPREAD_RULES_RE = {"games": _KALSHI_GAME_SPREAD_RE, "sets": _KALSHI_SET_SPREAD_RE}
_SPREAD_PM_DESC_RE = {"games": _PM_GAME_SPREAD_DESC_RE, "sets": _PM_SET_SPREAD_DESC_RE}


def normalize_kalshi_spread(tour: str, unit: str, mk: dict) -> tuple:
    ticker = mk.get("ticker", "?")
    m = _SPREAD_RULES_RE[unit].search(mk.get("rules_primary", ""))
    if not m:
        return None, Reject(VENUE_KALSHI, ticker,
                            f"rules_primary did not match expected {unit} spread wording")

    player = resolve(m.group("player"))
    p1 = resolve(m.group("p1"))
    p2 = resolve(m.group("p2"))
    if not (player and p1 and p2):
        return None, Reject(
            VENUE_KALSHI, ticker,
            f"unresolved name(s): player={m.group('player')!r} p1={m.group('p1')!r} "
            f"p2={m.group('p2')!r}")
    if p1 == p2:
        return None, Reject(VENUE_KALSHI, ticker, f"p1 == p2 ({p1})")
    if player not in (p1, p2):
        return None, Reject(VENUE_KALSHI, ticker,
                            f"subject player {player} is neither side ({p1}/{p2})")

    line = float(m.group("line"))
    floor_strike = _num(mk.get("floor_strike"))
    if floor_strike is not None and abs(floor_strike - line) > 1e-9:
        return None, Reject(VENUE_KALSHI, ticker,
                            f"rules_primary line {line} != floor_strike {floor_strike}")
    strike_type = (mk.get("strike_type") or "").lower()
    if strike_type and strike_type != "greater":
        return None, Reject(VENUE_KALSHI, ticker,
                            f"unexpected strike_type {strike_type!r}")

    event_ticker = mk.get("event_ticker", "")
    ticker_date = _ticker_date(event_ticker)
    occ_date = _occurrence_et_date(mk)
    match_date = occ_date or ticker_date
    if match_date is None:
        return None, Reject(VENUE_KALSHI, ticker, "could not determine match date")

    flags: list = []
    if ticker_date is not None and occ_date is not None and ticker_date != occ_date:
        flags.append(f"ticker date {ticker_date} != current occurrence date "
                    f"{occ_date} (match likely rescheduled within the tournament)")

    cover_ask = _num(mk.get("yes_ask_dollars"))
    no_cover_ask = _num(mk.get("no_ask_dollars"))
    if cover_ask is None:
        flags.append("cover: no ask quoted (illiquid)")
    if no_cover_ask is None:
        flags.append("no_cover: no ask quoted (illiquid)")

    sides = {
        "cover": Side(side="cover", ref=ticker, bid=_num(mk.get("yes_bid_dollars")),
                     ask=cover_ask, price_source="kalshi_top_of_book",
                     ask_size=_num(mk.get("yes_ask_size_fp"))),
        "no_cover": Side(side="no_cover", ref=ticker, bid=_num(mk.get("no_bid_dollars")),
                        ask=no_cover_ask, price_source="kalshi_top_of_book"),
    }

    spread = NormalizedSpread(
        venue=VENUE_KALSHI, sport=SPORT, tour=tour, unit=unit, match_date=match_date,
        player_a=min(p1, p2), player_b=max(p1, p2), player=player, line=line,
        event_ref=ticker, sides=sides,
        match_key=_spread_match_key(tour, unit, match_date, player, line),
        game_key=_spread_game_key(tour, unit, match_date, p1, p2, player, line),
        flags=flags, raw={"market": mk},
    )
    return spread, None


def normalize_polymarket_spread(tour: str, unit: str, entry: dict) -> tuple:
    """Same pos/neg-reads-backwards gotcha as every other spread family
    (see module docstring) - the slug's anchor + sign is NOT trusted; the
    description's literal subject player is resolved and compared against
    the market's own two physical marketSides to decide `subject_is_long`."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    expected_type = (polymarket_client.TENNIS_GAME_SPREAD_TYPE if unit == "games"
                     else polymarket_client.TENNIS_SET_SPREAD_TYPE)
    if market.get("sportsMarketType") != expected_type:
        return None, Reject(VENUE_PM, ref,
                            f"not a {unit} spread market: {market.get('sportsMarketType')!r}")

    slug_match = _PM_EVENT_TICKER_RE.match(event.get("ticker", ""))
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected event ticker: {event.get('ticker')!r}")
    slug_tour, _a, _b, yr, mo, dy = slug_match.groups()
    if slug_tour != tour:
        return None, Reject(VENUE_PM, ref, f"tour mismatch: slug={slug_tour} expected={tour}")
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, "unparseable date in event ticker")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    slug_p1 = _pm_side_player(sides_by_long[True])
    slug_p2 = _pm_side_player(sides_by_long[False])
    if not (slug_p1 and slug_p2):
        return None, Reject(VENUE_PM, ref, "unresolved player on a physical marketSide")
    if slug_p1 == slug_p2:
        return None, Reject(VENUE_PM, ref, f"p1 == p2 ({slug_p1})")

    desc = market.get("description") or ""
    # Which player must cover ("wins by more than L") - decoded from the
    # "covers a +/-L game|set spread" wording (2026-10-09) AND
    # cross-checked against each physical side's own signed line; see
    # bot/pm_spread_wording.py.
    info, why = pm_spread_wording.decode(
        market, "game" if unit == "games" else "set",
        scope=(r" against .+? across the full " if unit == "games"
               else r" against .+? in the "),
        same_team=lambda subj, side: resolve(subj) is not None
        and resolve(subj) == _pm_side_player(side))
    if info is None:
        return None, Reject(VENUE_PM, ref, why)
    subject_is_long = info["cover_is_long"]
    player = slug_p1 if subject_is_long else slug_p2

    line = info["line"]
    struct_line = _num(market.get("line"))
    if struct_line is not None and abs(abs(struct_line) - line) > 1e-9:
        return None, Reject(VENUE_PM, ref,
                            f"description line {line} != market line {struct_line}")

    state = bbo.get("state")
    if state and state != "MARKET_STATE_OPEN":
        return None, Reject(VENUE_PM, ref, f"market state is {state}")
    if market.get("closed"):
        return None, Reject(VENUE_PM, ref, "market is closed")

    flags: list = []
    start_utc = _parse_iso_utc(event.get("startTime") or market.get("gameStartTime"))
    if start_utc is not None:
        et_date = start_utc.astimezone(_ET).date()
        if et_date != slug_date:
            flags.append(f"slug date {slug_date} != current start ET date "
                        f"{et_date} (match likely rescheduled within the tournament)")
        match_date = et_date
    else:
        match_date = slug_date

    long_ask = _money(bbo.get("longQuote"))
    short_ask = _money(bbo.get("shortQuote"))
    long_bid = _money(bbo.get("bestBid"))
    short_bid = round(1 - long_ask, 4) if long_ask is not None else None

    if subject_is_long:
        cover_ask, cover_bid = long_ask, long_bid
        no_cover_ask, no_cover_bid = short_ask, short_bid
    else:
        cover_ask, cover_bid = short_ask, short_bid
        no_cover_ask, no_cover_bid = long_ask, long_bid

    if cover_ask is None:
        flags.append("cover: no live ask quoted")
    if no_cover_ask is None:
        flags.append("no_cover: no live ask quoted")

    sides = {
        "cover": Side(side="cover", ref=ref, bid=cover_bid, ask=cover_ask,
                     price_source="pmus_decoded_quote"),
        "no_cover": Side(side="no_cover", ref=ref, bid=no_cover_bid, ask=no_cover_ask,
                        price_source="pmus_decoded_quote"),
    }

    period = (event.get("period") or "").strip()
    spread = NormalizedSpread(
        venue=VENUE_PM, sport=SPORT, tour=tour, unit=unit, match_date=match_date,
        player_a=min(slug_p1, slug_p2), player_b=max(slug_p1, slug_p2), player=player,
        line=line, event_ref=ref, sides=sides,
        match_key=_spread_match_key(tour, unit, match_date, player, line),
        game_key=_spread_game_key(tour, unit, match_date, slug_p1, slug_p2, player, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
        subject_is_long=subject_is_long,
    )
    return spread, None


def ingest_spreads(tour: str, unit: str, kalshi_markets: list | None = None,
                   polymarket_spreads: list | None = None, *,
                   max_days_ahead: int | None = None) -> IngestResult:
    if kalshi_markets is None:
        family = "game_spread" if unit == "games" else "set_spread"
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=_kalshi_series(tour, family), status="open")
    if polymarket_spreads is None:
        series_id = TOURS[tour]["pm_series_id"]
        polymarket_spreads = (polymarket_client.list_tennis_game_spreads(series_id, max_days_ahead)
                             if unit == "games"
                             else polymarket_client.list_tennis_set_spreads(series_id, max_days_ahead))

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        s, reject = normalize_kalshi_spread(tour, unit, mk)
        if s:
            kalshi_out.append(s)
        else:
            rejects.append(reject)

    poly_out = []
    for entry in polymarket_spreads:
        s, reject = normalize_polymarket_spread(tour, unit, entry)
        if s:
            poly_out.append(s)
        else:
            rejects.append(reject)

    return IngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def ingest_game_spreads(tour: str, **kwargs) -> IngestResult:
    return ingest_spreads(tour, "games", **kwargs)


def ingest_set_spreads(tour: str, **kwargs) -> IngestResult:
    return ingest_spreads(tour, "sets", **kwargs)


# --------------------------------------------------------------------------
# family 4: set winner — who wins set N. Kalshi lists TWO markets per
# (match, set) sharing one event_ticker (one per player), exactly like
# match winner - grouped the same way, just with `set_number` folded into
# match_key/game_key so set 1 and set 2 of the same match can never
# collide. Polymarket US lists ONE market per (match, set), anchored on
# ONE specific player (confirmed live: both physical marketSides carry
# the SAME team tag, Yes/No by description - same "long is always Yes"
# shape as team_total in every other sport, not a complementary pair) -
# the OTHER player's identity is bridged via the event's own `teams` list
# (_pm_players()), the same bridge CFB/NFL use for team-tagged-on-one-
# side-only families.
# --------------------------------------------------------------------------

@dataclass
class NormalizedSetWinner:
    venue: str
    sport: str
    tour: str
    set_number: int
    match_date: date
    player_a: str
    player_b: str
    event_ref: str
    sides: dict
    match_key: str
    game_key: str
    scheduled_text: str | None = None
    start_utc: datetime | None = None
    live_state: str | None = None
    flags: list = field(default_factory=list)
    raw: dict | None = None

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values())


def _set_winner_match_key(tour: str, set_number: int, match_date: date,
                          a: str, b: str) -> str:
    lo, hi = sorted((a, b))
    return f"tennis{tour}setwinner|{match_date.isoformat()}|{lo}-{hi}|{set_number}"


def normalize_kalshi_set_winner(tour: str, markets: list) -> tuple:
    """markets: raw Kalshi market dicts sharing one event_ticker (which
    already embeds the set number) - normally 2, one per player."""
    event_ref = (markets[0].get("event_ticker") or "?") if markets else "?"

    parsed = []
    for mk in markets:
        m = _KALSHI_SET_WINNER_RE.search(mk.get("rules_primary", ""))
        if not m:
            return None, Reject(VENUE_KALSHI, mk.get("ticker", event_ref),
                                "rules_primary did not match expected set winner wording")
        player = resolve(m.group("player"))
        p1 = resolve(m.group("p1"))
        p2 = resolve(m.group("p2"))
        if not (player and p1 and p2):
            return None, Reject(VENUE_KALSHI, mk.get("ticker", event_ref),
                                f"unresolved name(s): {m.group('player')!r}/"
                                f"{m.group('p1')!r}/{m.group('p2')!r}")
        if player not in (p1, p2):
            return None, Reject(VENUE_KALSHI, mk.get("ticker", event_ref),
                                f"player {player} is neither side ({p1}/{p2})")
        set_number = int(m.group("set_number"))
        et_date = _occurrence_et_date(mk)
        parsed.append((mk, player, p1, p2, set_number, et_date))

    set_numbers = {p[4] for p in parsed}
    pairs = {frozenset((p[2], p[3])) for p in parsed}
    if len(set_numbers) != 1 or len(pairs) != 1:
        return None, Reject(VENUE_KALSHI, event_ref,
                            f"markets in event disagree: sets={set_numbers} pairs={pairs}")
    set_number = set_numbers.pop()

    dates = {p[5] for p in parsed if p[5] is not None}
    if len(dates) > 1:
        return None, Reject(VENUE_KALSHI, event_ref, f"markets in event disagree on date: {dates}")
    match_date = dates.pop() if dates else None

    players = [p[1] for p in parsed]
    if len(set(players)) != len(players):
        return None, Reject(VENUE_KALSHI, event_ref,
                            f"duplicate player across sibling markets: {players}")
    if len(players) != 2:
        return None, Reject(VENUE_KALSHI, event_ref,
                            f"expected exactly 2 sibling markets, found {len(players)}")

    ticker_date = _ticker_date(event_ref)
    flags: list = []
    if match_date is None:
        match_date = ticker_date
    if match_date is None:
        return None, Reject(VENUE_KALSHI, event_ref, "could not determine match date")
    if ticker_date is not None and ticker_date != match_date:
        flags.append(f"ticker date {ticker_date} != current occurrence date "
                    f"{match_date} (match likely rescheduled within the tournament)")

    sides = {}
    for mk, player, _p1, _p2, _sn, _d in parsed:
        ask = _num(mk.get("yes_ask_dollars"))
        if not ask:
            flags.append(f"{player}: no ask quoted (illiquid)")
        sides[player] = Side(side=player, ref=mk.get("ticker", ""),
                             bid=_num(mk.get("yes_bid_dollars")), ask=ask,
                             price_source="kalshi_top_of_book",
                             ask_size=_num(mk.get("yes_ask_size_fp")))

    player_a, player_b = sorted(players)
    sw = NormalizedSetWinner(
        venue=VENUE_KALSHI, sport=SPORT, tour=tour, set_number=set_number,
        match_date=match_date, player_a=player_a, player_b=player_b,
        event_ref=event_ref, sides=sides,
        match_key=_set_winner_match_key(tour, set_number, match_date, player_a, player_b),
        game_key=_set_winner_match_key(tour, set_number, match_date, players[0], players[1]),
        flags=flags, raw={"markets": markets},
    )
    return sw, None


def normalize_polymarket_set_winner(tour: str, entry: dict) -> tuple:
    """entry: one {"event","market","bbo","set_number"} dict from
    polymarket_client.list_tennis_set_winners(). The market is anchored on
    ONE player (both physical sides carry that player's team tag) - the
    OTHER player comes from the event's own `teams` list."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    set_number = entry.get("set_number")
    ref = market.get("slug") or "?"

    expected_type = polymarket_client.TENNIS_SET_WINNER_TYPES.get(set_number)
    if market.get("sportsMarketType") != expected_type:
        return None, Reject(VENUE_PM, ref,
                            f"not a set {set_number} winner market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_EVENT_TICKER_RE.match(event.get("ticker", ""))
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected event ticker: {event.get('ticker')!r}")
    slug_tour, _a, _b, yr, mo, dy = slug_match.groups()
    if slug_tour != tour:
        return None, Reject(VENUE_PM, ref, f"tour mismatch: slug={slug_tour} expected={tour}")
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, "unparseable date in event ticker")

    p1, p2, _t1, _t2 = _pm_players(event)
    if not (p1 and p2):
        return None, Reject(VENUE_PM, ref, "unresolved player(s) on the event")

    m = _PM_SET_WINNER_DESC_RE.search(market.get("description") or "")
    if not m:
        return None, Reject(VENUE_PM, ref,
                            "description did not match expected set winner wording")
    if int(m.group("set_number")) != set_number:
        return None, Reject(VENUE_PM, ref,
                            f"description set {m.group('set_number')} != "
                            f"requested set {set_number}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    anchor = _pm_side_player(sides_by_long[True])
    anchor_no = _pm_side_player(sides_by_long[False])
    if not anchor or anchor != anchor_no:
        return None, Reject(VENUE_PM, ref,
                            "expected both marketSides to tag the SAME anchor player")
    if anchor == p1:
        other = p2
    elif anchor == p2:
        other = p1
    else:
        return None, Reject(VENUE_PM, ref,
                            f"anchor player {anchor} is neither event player ({p1}/{p2})")

    state = bbo.get("state")
    if state and state != "MARKET_STATE_OPEN":
        return None, Reject(VENUE_PM, ref, f"market state is {state}")
    if market.get("closed"):
        return None, Reject(VENUE_PM, ref, "market is closed")

    flags: list = []
    start_utc = _parse_iso_utc(event.get("startTime") or market.get("gameStartTime"))
    if start_utc is not None:
        et_date = start_utc.astimezone(_ET).date()
        if et_date != slug_date:
            flags.append(f"slug date {slug_date} != current start ET date "
                        f"{et_date} (match likely rescheduled within the tournament)")
        match_date = et_date
    else:
        match_date = slug_date

    anchor_ask = _money(bbo.get("longQuote"))
    other_ask = _money(bbo.get("shortQuote"))
    anchor_bid = _money(bbo.get("bestBid"))
    other_bid = round(1 - anchor_ask, 4) if anchor_ask is not None else None
    if anchor_ask is None:
        flags.append(f"{anchor}: no live ask quoted")
    if other_ask is None:
        flags.append(f"{other}: no live ask quoted")

    sides = {
        anchor: Side(side=anchor, ref=ref, bid=anchor_bid, ask=anchor_ask,
                    price_source="pmus_long_quote"),
        other: Side(side=other, ref=ref, bid=other_bid, ask=other_ask,
                   price_source="pmus_short_quote"),
    }

    player_a, player_b = sorted((anchor, other))
    period = (event.get("period") or "").strip()
    sw = NormalizedSetWinner(
        venue=VENUE_PM, sport=SPORT, tour=tour, set_number=set_number,
        match_date=match_date, player_a=player_a, player_b=player_b,
        event_ref=ref, sides=sides,
        match_key=_set_winner_match_key(tour, set_number, match_date, player_a, player_b),
        game_key=_set_winner_match_key(tour, set_number, match_date, anchor, other),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return sw, None


def ingest_set_winners(tour: str, kalshi_markets: list | None = None,
                       polymarket_set_winners: list | None = None, *,
                       max_days_ahead: int | None = None) -> IngestResult:
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=_kalshi_series(tour, "set_winner"), status="open")
    if polymarket_set_winners is None:
        polymarket_set_winners = polymarket_client.list_tennis_set_winners(
            TOURS[tour]["pm_series_id"], max_days_ahead)

    by_event: dict[str, list] = {}
    for mk in kalshi_markets:
        by_event.setdefault(mk.get("event_ticker", "?"), []).append(mk)

    kalshi_out, rejects = [], []
    for event_ref, markets in by_event.items():
        sw, reject = normalize_kalshi_set_winner(tour, markets)
        if sw:
            kalshi_out.append(sw)
        else:
            rejects.append(reject)

    poly_out = []
    for entry in polymarket_set_winners:
        sw, reject = normalize_polymarket_set_winner(tour, entry)
        if sw:
            poly_out.append(sw)
        else:
            rejects.append(reject)

    return IngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)
