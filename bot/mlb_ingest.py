"""
MLB ingestion + normalization layer.

This is the piece that replaces "Michael hand-types pairs into
event_mapping.py". It does two jobs and stops:

  1. Ingestion  — pull upcoming MLB game markets from Kalshi and
     Polymarket US (read-only).
  2. Normalization — turn each platform's very different market shape into
     ONE canonical record (`NormalizedGame`): which two teams, what
     calendar date, and the per-side trading identifiers + current prices.

It deliberately does NOT decide that a Kalshi game and a Polymarket US
game are "the same bet". That pairing is the next layer (mlb_matcher.py)
and is the part this project treats as dangerous. All this layer promises
is: every record it emits is internally consistent and cross-checked, and
anything it can't verify goes into `rejects` with a reason instead of
being guessed at.

What the real APIs look like (verified against live data, 2026):

  Kalshi: series KXMLBGAME. TWO markets per game — "<Away> wins" and
    "<Home> wins", each a YES/NO contract. Example tickers:
      event : KXMLBGAME-26SEP112215SDSF
      market: KXMLBGAME-26SEP112215SDSF-SF   ("San Francisco wins")
    Team codes in the ticker are 2-3 letters, concatenated, and Kalshi
    uses its own spellings ("AZ", "ATH", "Chicago WS"). The reliable
    source of truth per market is `rules_primary`:
      "If San Francisco wins the San Diego vs San Francisco professional
       baseball game originally scheduled for Sep 11, 2026 at 10:15 PM EDT..."
    Prices are decimal-dollar strings: yes_bid_dollars, yes_ask_dollars.

  Polymarket US: an event per game (ticker "mlb-<away>-<home>-<date>")
    with ONE full-game winner market (sportsMarketType
    "baseball_team_full_game_winner", slug "aec-mlb-<away>-<home>-<date>").
    That market has two `marketSides`: `long: true` is the AWAY team,
    `long: false` the HOME team, each carrying a structured `team` object
    with an `abbreviation`. Prices come from the bbo call: `longQuote` =
    ask to buy the away team, `shortQuote` = ask to buy the home team;
    `state` must be "MARKET_STATE_OPEN". `bot/polymarket_client.py`
    fetches these as enriched {event, moneyline, bbo} dicts.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from . import config, kalshi_client, polymarket_client, polymarket_price_filter
from . import pm_spread_wording
from .mlb_teams import resolve

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - zoneinfo data missing (needs `tzdata` on Windows)
    # EDT is in effect mid-March .. early-November, i.e. the entire MLB
    # regular season and playoffs, so a fixed -4 is a safe fallback here.
    _ET = timezone(timedelta(hours=-4))


# --------------------------------------------------------------------------
# canonical record
# --------------------------------------------------------------------------

@dataclass
class GameSide:
    """One team's 'this team wins' contract on one venue."""
    team: str                 # canonical code, e.g. "SF"
    ref: str                  # kalshi market ticker | polymarket US market slug
    bid: float | None         # best price someone will buy this side at (0-1)
    ask: float | None         # best price you can buy this side at now (0-1)
    price_source: str         # how bid/ask were obtained (see below)
    ask_size: float | None = None   # contracts available at `ask` (None if unknown)


@dataclass
class NormalizedGame:
    venue: str                        # "kalshi" | "polymarket_us"
    sport: str                        # always "mlb" here
    game_date: date                   # ET calendar date of first pitch
    away: str                         # canonical code
    home: str                         # canonical code
    event_ref: str                    # kalshi event_ticker | polymarket conditionId
    sides: dict                       # {canonical_code: GameSide} (1 or 2 entries)
    match_key: str                    # order-independent key for pairing venues
    game_key: str                     # away@home key (for display / logging)
    scheduled_text: str | None = None # raw "scheduled for ..." string, for audit
    start_utc: datetime | None = None # Polymarket gameStartTime; None for Kalshi
    live_state: str | None = None     # PM US game period ("Bot 6th"); "" pre-game
    flags: list = field(default_factory=list)
    raw: dict | None = None

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values()
        )


@dataclass
class Reject:
    venue: str
    ref: str
    reason: str


@dataclass
class IngestResult:
    kalshi: list          # list[NormalizedGame]
    polymarket: list       # list[NormalizedGame]
    rejects: list           # list[Reject]

    def all_games(self) -> list:
        return self.kalshi + self.polymarket


# --------------------------------------------------------------------------
# totals (over/under combined runs) — a SEPARATE market family from the
# moneyline above, added 2026-09. A Kalshi KXMLBTOTAL market is a complete
# two-sided over/under instrument on its own (yes=over, no=under) — unlike
# moneyline it does NOT need pairing across two markets. Polymarket US's
# equivalent (sportsMarketType "baseball_team_full_game_total") mirrors its
# moneyline shape exactly, just relabeled: `long` = Over, `short` = Under.
#
# The one genuinely new risk here, beyond team+date: Kalshi lists a much
# wider LADDER of lines per game (e.g. every half-run from ~2.5 to ~12.5)
# than Polymarket US does (usually 2-3 lines centered near the market
# consensus). Two markets are the same bet only if team pair, date, AND
# line value all match exactly — line is folded into match_key/game_key
# below so mismatched lines can never be silently paired.
# --------------------------------------------------------------------------

@dataclass
class TotalSide:
    """One side ('over' or 'under') of a combined-runs total market."""
    side: str                  # "over" | "under"
    ref: str                   # kalshi market ticker | polymarket US market slug
    bid: float | None
    ask: float | None
    price_source: str
    ask_size: float | None = None


@dataclass
class NormalizedTotal:
    venue: str                        # "kalshi" | "polymarket_us"
    sport: str                        # always "mlb" here
    game_date: date                   # ET calendar date of first pitch
    away: str                         # canonical code
    home: str                         # canonical code
    line: float                       # e.g. 8.5 — combined runs threshold
    event_ref: str                    # kalshi ticker | polymarket US slug
    sides: dict                       # {"over": TotalSide, "under": TotalSide}
    match_key: str                    # order-independent key, INCLUDES the line
    game_key: str                     # for display / logging, includes the line
    scheduled_text: str | None = None
    start_utc: datetime | None = None
    live_state: str | None = None
    flags: list = field(default_factory=list)
    raw: dict | None = None

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values()
        )


@dataclass
class TotalsIngestResult:
    kalshi: list           # list[NormalizedTotal]
    polymarket: list        # list[NormalizedTotal]
    rejects: list            # list[Reject]

    def all_totals(self) -> list:
        return self.kalshi + self.polymarket


# --------------------------------------------------------------------------
# spread (run line) — a THIRD MLB market family, added 2026-09-11. A run
# line asks "does TEAM win by more than N runs?" — unlike totals, this is
# team-specific: "PIT wins by more than 2.5" and "CHC wins by more than 2.5"
# are two DIFFERENT markets on the same numeric line, not two sides of one
# (a team can fail to cover without the other team covering either — e.g.
# PIT wins by 1). Both venues list one complete two-sided (covers / doesn't
# cover) market per (team, line): Kalshi's ticker suffix names the team
# directly (e.g. "...-PIT4"); Polymarket US's slug ALSO looks like it names
# the team + a pos/neg line ("asc-mlb-tex-az-...-pos-2pt5"), but that naming
# reads BACKWARDS from intuition for "pos" markets — confirmed live
# 2026-09-11:
#
#   slug ...-tex-az-...-pos-2pt5 (anchor team tex, line +2.5) settles Yes if
#     the OPPONENT (az) wins by more than 2.5 - the anchor team does NOT
#     need to cover.
#   slug ...-tex-az-...-neg-1pt5 (anchor team tex, line -1.5) settles Yes if
#     the ANCHOR team (tex) wins by more than 1.5.
#
# So the anchor team + pos/neg sign is NOT used at all here. Instead, the
# market's own settlement `description` text is parsed directly (same
# discipline as every other market in this file) to find the team that
# actually must win by more than the line for a Yes, and that decoded team
# is matched against the market's two physical marketSides (by team
# abbreviation) to find which one (long or short) to price as "covers" -
# also NOT assumed to always be the same side, since the two examples above
# put the "covers" outcome on opposite physical sides (long, then short).
# --------------------------------------------------------------------------

@dataclass
class SpreadSide:
    """One side ('cover' or 'no_cover') of a run-line market for ONE team."""
    side: str                  # "cover" | "no_cover"
    ref: str                   # kalshi market ticker | polymarket US market slug
    bid: float | None
    ask: float | None
    price_source: str
    ask_size: float | None = None
    # Added 2026-09-21, wiring MLB into +EV (Michael: "expand market...
    # since there is no volumn") - matches nfl_ingest.py's/cfb_ingest.py's
    # identical field, needed by bot/ev_spread_reconstruct.py's
    # reconstruct_kalshi_spread_covers() (dataclasses.replace() requires
    # the field to exist - a real gap found live by checking compatibility
    # BEFORE wiring MLB spread into the +EV path, not discovered by a
    # crash after the fact). "yes" is correct for every EXISTING raw
    # ladder record (this field never existed before, so nothing could
    # have been reading it) - only reconstructed records ever need "no".
    kalshi_side: str = "yes"


@dataclass
class NormalizedSpread:
    venue: str                        # "kalshi" | "polymarket_us"
    sport: str                        # always "mlb" here
    game_date: date                   # ET calendar date of first pitch
    away: str                         # canonical code
    home: str                         # canonical code
    team: str                         # canonical code of the team this run
                                       # line is about (must cover to pay Yes)
    line: float                       # positive run threshold, e.g. 2.5
    event_ref: str                    # kalshi ticker | polymarket US slug
    sides: dict                       # {"cover": SpreadSide, "no_cover": SpreadSide}
    match_key: str                    # includes team + line (see module note)
    game_key: str                     # for display / logging
    scheduled_text: str | None = None
    start_utc: datetime | None = None
    live_state: str | None = None
    flags: list = field(default_factory=list)
    raw: dict | None = None
    # Polymarket US only: which physical marketSide ("long" if True, "short"
    # if False) is the "covers" outcome for THIS market — decided once here,
    # at normalize time, from the literal description text (see the module
    # note above). Live order-book updates (bot/live_detector.py) need this
    # to know which physical side's price to treat as "cover" vs "no_cover"
    # without re-decoding the description on every tick. None for a
    # Kalshi-origin NormalizedSpread, where yes is always "cover" - no
    # decoding involved there.
    cover_is_long: bool | None = None

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values()
        )


@dataclass
class SpreadsIngestResult:
    kalshi: list            # list[NormalizedSpread]
    polymarket: list         # list[NormalizedSpread]
    rejects: list             # list[Reject]

    def all_spreads(self) -> list:
        return self.kalshi + self.polymarket


# --------------------------------------------------------------------------
# first 5 innings (F5) — a FOURTH MLB market window, added 2026-09-11. Same
# three shapes as the full game (winner / spread / total), scoped to just
# the first 5 innings. F5 total and F5 spread mirror their full-game
# counterparts almost exactly (same instrument shape, same pos/neg gotcha
# for spread) — see normalize_kalshi_f5_total/spread and
# normalize_polymarket_f5_total/spread below for the small wording
# differences that needed their own regexes.
#
# F5 WINNER is the one genuinely new shape: unlike the full game (which
# always has a winner - extra innings if needed), the first 5 innings can
# end TIED. Both venues model this as THREE independent two-sided
# propositions per game - "does AWAY lead after 5?", "does HOME lead after
# 5?", "is it tied after 5?" - each its own market, confirmed live
# 2026-09-11 (Kalshi: three tickers per KXMLBF5 event, suffixes for each
# team plus "-TIE"; Polymarket US: three markets per event, slugs suffixed
# "-f5-<team>" and "-f5-draw"). A team's market resolves NO on a tie on
# BOTH venues (confirmed by reading the literal text, not assumed), so a
# Kalshi "AWAY leads" market and a Polymarket US "AWAY leads" market are
# the exact same bet - no cross-venue arb needs to touch the tie market at
# all, it's just also independently listed and tradeable if wanted.
# `outcome` below is the specific proposition this record is about: a
# canonical team code, or the literal string "TIE".
# --------------------------------------------------------------------------

TIE = "TIE"


@dataclass
class NormalizedF5Winner:
    venue: str                        # "kalshi" | "polymarket_us"
    sport: str
    game_date: date
    away: str                         # canonical code
    home: str                         # canonical code
    outcome: str                      # canonical team code | "TIE"
    event_ref: str
    sides: dict                       # {"yes": SpreadSide, "no": SpreadSide}
    match_key: str
    game_key: str
    scheduled_text: str | None = None
    start_utc: datetime | None = None
    live_state: str | None = None
    flags: list = field(default_factory=list)
    raw: dict | None = None

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values()
        )


@dataclass
class F5WinnersIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_f5_winners(self) -> list:
        return self.kalshi + self.polymarket


@dataclass
class NormalizedF5Total:
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
    line: float
    event_ref: str
    sides: dict                       # {"over": TotalSide, "under": TotalSide}
    match_key: str
    game_key: str
    scheduled_text: str | None = None
    start_utc: datetime | None = None
    live_state: str | None = None
    flags: list = field(default_factory=list)
    raw: dict | None = None

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values()
        )


@dataclass
class F5TotalsIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_f5_totals(self) -> list:
        return self.kalshi + self.polymarket


@dataclass
class NormalizedF5Spread:
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
    team: str
    line: float
    event_ref: str
    sides: dict                       # {"cover": SpreadSide, "no_cover": SpreadSide}
    match_key: str
    game_key: str
    scheduled_text: str | None = None
    start_utc: datetime | None = None
    live_state: str | None = None
    flags: list = field(default_factory=list)
    raw: dict | None = None
    cover_is_long: bool | None = None  # Polymarket US only - see NormalizedSpread

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values()
        )


@dataclass
class F5SpreadsIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_f5_spreads(self) -> list:
        return self.kalshi + self.polymarket


# --------------------------------------------------------------------------
# team total (one team's own runs) and extra innings — added 2026-09-12,
# reviewed against Kalshi's official contract terms: team total uses the
# generic BASEBALLENTITYSTAT rulebook (the same one covers player props,
# which stay out of scope entirely - only the team-runs strike is used
# here); extra innings uses MLBEXTRAINNINGS. Both confirmed to use the
# same 48h postponement / fair-price fallback template as everything else
# in this file - no new resolution-risk category.
#
# Both are structurally SIMPLER than spread: Polymarket US's `long` side
# is fixed as the Yes outcome for both (confirmed live - both physical
# marketSides carry the same team tag, not a complementary team-vs-team
# pair), so neither needs a cover_is_long-style decode.
#
# Extra innings additionally has no team or line dimension at all - it's
# one plain yes/no proposition per game, the simplest shape in this file.
# --------------------------------------------------------------------------

@dataclass
class NormalizedTeamTotal:
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
    team: str                         # the team this total is about
    line: float
    event_ref: str
    sides: dict                       # {"yes": SpreadSide, "no": SpreadSide}
    match_key: str
    game_key: str
    scheduled_text: str | None = None
    start_utc: datetime | None = None
    live_state: str | None = None
    flags: list = field(default_factory=list)
    raw: dict | None = None

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values()
        )


@dataclass
class TeamTotalsIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_team_totals(self) -> list:
        return self.kalshi + self.polymarket


@dataclass
class NormalizedExtras:
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
    event_ref: str
    sides: dict                       # {"yes": SpreadSide, "no": SpreadSide}
    match_key: str
    game_key: str
    scheduled_text: str | None = None
    start_utc: datetime | None = None
    live_state: str | None = None
    flags: list = field(default_factory=list)
    raw: dict | None = None

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values()
        )


@dataclass
class ExtrasIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_extras(self) -> list:
        return self.kalshi + self.polymarket


# --------------------------------------------------------------------------
# parsing helpers
# --------------------------------------------------------------------------

_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}
_TICKER_MONTHS = {k.upper(): v for k, v in _MONTHS.items()}

_KALSHI_RULES_RE = re.compile(
    r"If (?P<yes>.+?) wins the (?P<away>.+?) vs (?P<home>.+?) "
    r"professional baseball game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_KALSHI_EVENT_RE = re.compile(
    r"^KXMLB[A-Z0-9]+-(\d{2})([A-Z]{3})(\d{2})(\d{4})([A-Z]{4,6})$")
_KALSHI_MARKET_RE = re.compile(
    r"^KXMLBGAME-(\d{2})([A-Z]{3})(\d{2})(\d{4})([A-Z]{4,6})-([A-Z0-9]{2,4})$")
_PM_SLUG_RE = re.compile(r"^mlb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})$")

# --- totals (over/under) patterns ------------------------------------
# Kalshi rules_primary for a total, e.g.:
#   "If Pittsburgh and Chicago C collectively score more 8.5 runs in the
#    Pittsburgh vs Chicago C professional baseball game originally
#    scheduled for Sep 11, 2026 at 2:20 PM EDT, then the market resolves
#    to Yes." — the "<A> vs <B> professional baseball game..." clause is
# the same shape as the moneyline rules text above, so away/home/date
# parse the same way; only the leading clause (and the line value) differ.
_KALSHI_TOTAL_RULES_RE = re.compile(
    r"If .+? collectively score more (?P<line>\d+(?:\.5)?) runs in the "
    r"(?P<away>.+?) vs (?P<home>.+?) "
    r"professional baseball game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_KALSHI_TOTAL_MARKET_RE = re.compile(
    r"^KXMLBTOTAL-(\d{2})([A-Z]{3})(\d{2})(\d{4})([A-Z]{4,6})-(\d{1,3})$")
# Polymarket US total slug: "tsc-mlb-<away>-<home>-<yyyy>-<mm>-<dd>-<line>",
# e.g. "tsc-mlb-pit-chc-2026-09-11-8pt5". The line itself comes from the
# market's own structured `line` field, not parsed out of this suffix.
_PM_TOTAL_SLUG_RE = re.compile(
    r"^tsc-mlb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-.+$")

# --- spread (run line) patterns --------------------------------------
# Kalshi rules_primary for a spread, e.g.:
#   "If Pittsburgh wins by more than 3.5 runs in the Pittsburgh vs Chicago C
#    professional baseball game originally scheduled for Sep 11, 2026 at
#    2:20 PM EDT, then the market resolves to Yes." — same "<A> vs <B>
# professional baseball game..." clause as moneyline/totals for away/home/
# date; "team" here is whichever team must win by more than the line.
_KALSHI_SPREAD_RULES_RE = re.compile(
    r"If (?P<team>.+?) wins by more than (?P<line>\d+(?:\.5)?) runs in the "
    r"(?P<away>.+?) vs (?P<home>.+?) "
    r"professional baseball game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
# Polymarket US spread slug: "asc-mlb-<away>-<home>-<yyyy>-<mm>-<dd>-<pos|neg>-<line>",
# e.g. "asc-mlb-tex-az-2026-09-11-pos-2pt5". Used only for the away/home/date
# sanity check (the same one totals and moneyline do) - the pos/neg + anchor
# team encoded here is deliberately NOT trusted for which team must cover;
# see the module note above NormalizedSpread for why.
_PM_SPREAD_SLUG_RE = re.compile(
    r"^asc-mlb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-(pos|neg)-.+$")
# Polymarket US spread description, e.g.:
#   "This market will settle to Yes if the Arizona Diamondbacks win by more
#    than 2.5 runs in the Arizona Diamondbacks vs Texas Rangers MLB game
#    scheduled for 2026-09-11 at 9:40PM ET. ..." — the ONLY reliable source
# for which team must cover; the "<X> vs <Y>" clause here is NOT in
# away/home order (it puts the covering team first), so it's not used for
# that - away/home comes from the event-level slug instead, like everywhere
# else in this file.
_PM_SPREAD_DESC_RE = re.compile(
    r"settle to Yes if the (?P<team>.+?) win by more than "
    r"(?P<line>\d+(?:\.5)?) runs in the .+? vs .+? MLB\b[^.]{0,60}? scheduled for "
    r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})",
    re.I,
)

# --- first 5 innings (F5) patterns -------------------------------------
# Same shapes as full-game totals/spread, with "in the first 5 innings"
# inserted and small wording differences confirmed live 2026-09-11 (F5
# total says "score more THAN X runs", full-game total omits "than"; F5
# spread says a team "leads by" on Polymarket US vs full-game's "win by").

_KALSHI_F5_TEAM_RULES_RE = re.compile(
    r"If (?P<team>.+?) wins the first 5 innings of the (?P<away>.+?) vs "
    r"(?P<home>.+?) professional baseball game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_KALSHI_F5_TIE_RULES_RE = re.compile(
    r"tie in the first 5 innings of the (?P<away>.+?) vs (?P<home>.+?) "
    r"professional baseball game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_PM_F5_TEAM_DESC_RE = re.compile(
    r"settle to Yes if the (?P<team>.+?) lead after the first 5 innings in "
    r".+? vs .+? MLB\b[^.]{0,60}? scheduled for "
    r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})",
    re.I,
)
_PM_F5_TIE_DESC_RE = re.compile(
    r"settle to Yes if the score is tied after the first 5 innings in "
    r".+? vs .+? MLB\b[^.]{0,60}? scheduled for "
    r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})",
    re.I,
)
# Polymarket US F5 winner slug: "atc-mlb-<away>-<home>-<yyyy>-<mm>-<dd>-f5-<team|draw>"
_PM_F5_WINNER_SLUG_RE = re.compile(
    r"^atc-mlb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-f5-([a-z0-9]+|draw)$")

_KALSHI_F5_TOTAL_RULES_RE = re.compile(
    r"If .+? collectively score more (?:than )?(?P<line>\d+(?:\.5)?) runs "
    r"in the first 5 innings of the (?P<away>.+?) vs (?P<home>.+?) "
    r"professional baseball game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_PM_F5_TOTAL_DESC_RE = re.compile(
    r"settle to Yes if the .+? and .+? combine for over "
    r"(?P<line>\d+(?:\.5)?) runs in the first 5 innings in .+? vs .+? MLB\b[^.]{0,60}? "
    r"scheduled for (?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})",
    re.I,
)
# Polymarket US F5 total slug: "tsc-mlb-<away>-<home>-<yyyy>-<mm>-<dd>-f5-<line>"
_PM_F5_TOTAL_SLUG_RE = re.compile(
    r"^tsc-mlb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-f5-.+$")

_KALSHI_F5_SPREAD_RULES_RE = re.compile(
    r"If (?P<team>.+?) wins by more than (?P<line>\d+(?:\.5)?) runs in the "
    r"first 5 innings of the (?P<away>.+?) vs (?P<home>.+?) "
    r"professional baseball game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_PM_F5_SPREAD_DESC_RE = re.compile(
    r"settle to Yes if the (?P<team>.+?) lead by more than "
    r"(?P<line>\d+(?:\.5)?) runs at the end of the first 5 innings in "
    r".+? vs .+? MLB\b[^.]{0,60}? scheduled for "
    r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})",
    re.I,
)
# Polymarket US F5 spread slug: "asc-mlb-<away>-<home>-<yyyy>-<mm>-<dd>-f5-<pos|neg>-<line>"
_PM_F5_SPREAD_SLUG_RE = re.compile(
    r"^asc-mlb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-f5-(pos|neg)-.+$")

# --- team total (one team's own runs) patterns -------------------------
# Kalshi rules_primary, e.g. "If Milwaukee scores 8+ runs in the
# Cincinnati vs Milwaukee professional baseball game originally scheduled
# for Sep 12, 2026...". Note "8+" (an integer with a literal "+"), not
# "more than 7.5" - the line is n - 0.5, cross-checked against floor_strike.
_KALSHI_TEAM_TOTAL_RULES_RE = re.compile(
    r"If (?P<team>.+?) scores (?P<n>\d+)\+ runs in the (?P<away>.+?) vs "
    r"(?P<home>.+?) professional baseball game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_PM_TEAM_TOTAL_DESC_RE = re.compile(
    r"settle to Yes if the (?P<team>.+?) score over (?P<line>\d+(?:\.5)?) "
    r"runs in .+? vs .+? MLB\b[^.]{0,60}? scheduled for "
    r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})",
    re.I,
)
# Polymarket US team total slug: "tsc-mlb-<away>-<home>-<yyyy>-<mm>-<dd>-tt-<team>-<line>"
_PM_TEAM_TOTAL_SLUG_RE = re.compile(
    r"^tsc-mlb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-tt-[a-z0-9]+-.+$")

# --- extra innings patterns ---------------------------------------------
# The simplest shape here: no team, no line, just "does this game go to
# extra innings" - one Kalshi market, one Polymarket US market, per game.
_KALSHI_EXTRAS_RULES_RE = re.compile(
    r"If at least 1 extra inning is played in the (?P<away>.+?) vs "
    r"(?P<home>.+?) professional baseball game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
# 2026-10-09: "MLB game scheduled for" became e.g. "MLB AL Division Series
# Game 5 scheduled for" in the postseason (confirmed live), which silently
# broke every MLB family below that pinned the literal "MLB game" - hence
# the bounded `MLB\b[^.]{0,60}? scheduled for` in these patterns.
_PM_EXTRAS_DESC_RE = re.compile(
    r"settle to Yes if the .+? vs .+? MLB\b[^.]{0,60}? scheduled for "
    r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2}).*?goes to extra innings",
    re.I | re.S,
)
# Polymarket US extras slug: "astatc-mlb-<away>-<home>-<yyyy>-<mm>-<dd>-xi"
_PM_EXTRAS_SLUG_RE = re.compile(
    r"^astatc-mlb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-xi$")


def _num(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


def _match_key(game_date: date, a: str, b: str) -> str:
    lo, hi = sorted([a, b])
    return f"mlb|{game_date.isoformat()}|{lo}-{hi}"


def _game_key(game_date: date, away: str, home: str) -> str:
    return f"mlb|{game_date.isoformat()}|{away}@{home}"


def _total_match_key(game_date: date, a: str, b: str, line: float) -> str:
    # the LINE is part of the key on purpose: two markets on the same
    # game but different lines are not the same bet, and must never be
    # silently paired just because the teams and date match.
    lo, hi = sorted([a, b])
    return f"mlbtotal|{game_date.isoformat()}|{lo}-{hi}|{line}"


def _total_game_key(game_date: date, away: str, home: str, line: float) -> str:
    return f"mlbtotal|{game_date.isoformat()}|{away}@{home}|{line}"


def _spread_match_key(game_date: date, team: str, line: float) -> str:
    # team here is the SPECIFIC team this run line is about, not a sorted
    # pair - "PIT covers 2.5" and "CHC covers 2.5" are different bets on the
    # same game, so the key must not collapse them together.
    return f"mlbspread|{game_date.isoformat()}|{team}|{line}"


def _spread_game_key(game_date: date, away: str, home: str, team: str,
                     line: float) -> str:
    return f"mlbspread|{game_date.isoformat()}|{away}@{home}|{team}+{line}"


def _f5win_match_key(game_date: date, a: str, b: str, outcome: str) -> str:
    lo, hi = sorted([a, b])
    return f"mlbf5win|{game_date.isoformat()}|{lo}-{hi}|{outcome}"


def _f5win_game_key(game_date: date, away: str, home: str, outcome: str) -> str:
    return f"mlbf5win|{game_date.isoformat()}|{away}@{home}|{outcome}"


def _f5total_match_key(game_date: date, a: str, b: str, line: float) -> str:
    lo, hi = sorted([a, b])
    return f"mlbf5total|{game_date.isoformat()}|{lo}-{hi}|{line}"


def _f5total_game_key(game_date: date, away: str, home: str, line: float) -> str:
    return f"mlbf5total|{game_date.isoformat()}|{away}@{home}|{line}"


def _f5spread_match_key(game_date: date, team: str, line: float) -> str:
    return f"mlbf5spread|{game_date.isoformat()}|{team}|{line}"


def _f5spread_game_key(game_date: date, away: str, home: str, team: str,
                       line: float) -> str:
    return f"mlbf5spread|{game_date.isoformat()}|{away}@{home}|{team}+{line}"


def _teamtotal_match_key(game_date: date, team: str, line: float) -> str:
    return f"mlbteamtotal|{game_date.isoformat()}|{team}|{line}"


def _teamtotal_game_key(game_date: date, away: str, home: str, team: str,
                        line: float) -> str:
    return f"mlbteamtotal|{game_date.isoformat()}|{away}@{home}|{team}+{line}"


def _extras_match_key(game_date: date, a: str, b: str) -> str:
    lo, hi = sorted([a, b])
    return f"mlbextras|{game_date.isoformat()}|{lo}-{hi}"


def _extras_game_key(game_date: date, away: str, home: str) -> str:
    return f"mlbextras|{game_date.isoformat()}|{away}@{home}"


def _parse_kalshi_rules(text: str) -> dict | None:
    m = _KALSHI_RULES_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m["month"])
    if not month:
        return None
    try:
        game_date = date(int(m["year"]), month, int(m["day"]))
    except ValueError:
        return None
    return {
        "yes": m["yes"].strip(),
        "away": m["away"].strip(),
        "home": m["home"].strip(),
        "date": game_date,
    }


def _parse_kalshi_total_rules(text: str) -> dict | None:
    m = _KALSHI_TOTAL_RULES_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m["month"])
    if not month:
        return None
    try:
        game_date = date(int(m["year"]), month, int(m["day"]))
    except ValueError:
        return None
    return {
        "away": m["away"].strip(),
        "home": m["home"].strip(),
        "date": game_date,
        "line": float(m["line"]),
    }


def _parse_kalshi_spread_rules(text: str) -> dict | None:
    m = _KALSHI_SPREAD_RULES_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m["month"])
    if not month:
        return None
    try:
        game_date = date(int(m["year"]), month, int(m["day"]))
    except ValueError:
        return None
    return {
        "team": m["team"].strip(),
        "away": m["away"].strip(),
        "home": m["home"].strip(),
        "date": game_date,
        "line": float(m["line"]),
    }


def _parse_polymarket_spread_description(text: str) -> dict | None:
    m = _PM_SPREAD_DESC_RE.search(text or "")
    if not m:
        return None
    try:
        game_date = date(int(m["year"]), int(m["month"]), int(m["day"]))
    except ValueError:
        return None
    return {
        "team": m["team"].strip(),
        "date": game_date,
        "line": float(m["line"]),
    }


def _parse_kalshi_f5_winner_rules(text: str) -> dict | None:
    """Returns {"away","home","date","outcome"} where outcome is a raw team
    name string, or the literal "TIE" - resolved to a code by the caller."""
    m = _KALSHI_F5_TEAM_RULES_RE.search(text or "")
    if m:
        month = _MONTHS.get(m["month"])
        if not month:
            return None
        try:
            game_date = date(int(m["year"]), month, int(m["day"]))
        except ValueError:
            return None
        return {"away": m["away"].strip(), "home": m["home"].strip(),
               "date": game_date, "outcome": m["team"].strip()}
    m = _KALSHI_F5_TIE_RULES_RE.search(text or "")
    if m:
        month = _MONTHS.get(m["month"])
        if not month:
            return None
        try:
            game_date = date(int(m["year"]), month, int(m["day"]))
        except ValueError:
            return None
        return {"away": m["away"].strip(), "home": m["home"].strip(),
               "date": game_date, "outcome": TIE}
    return None


def _parse_polymarket_f5_winner_description(text: str) -> dict | None:
    m = _PM_F5_TEAM_DESC_RE.search(text or "")
    if m:
        try:
            game_date = date(int(m["year"]), int(m["month"]), int(m["day"]))
        except ValueError:
            return None
        return {"date": game_date, "outcome": m["team"].strip()}
    m = _PM_F5_TIE_DESC_RE.search(text or "")
    if m:
        try:
            game_date = date(int(m["year"]), int(m["month"]), int(m["day"]))
        except ValueError:
            return None
        return {"date": game_date, "outcome": TIE}
    return None


def _parse_kalshi_f5_total_rules(text: str) -> dict | None:
    m = _KALSHI_F5_TOTAL_RULES_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m["month"])
    if not month:
        return None
    try:
        game_date = date(int(m["year"]), month, int(m["day"]))
    except ValueError:
        return None
    return {"away": m["away"].strip(), "home": m["home"].strip(),
           "date": game_date, "line": float(m["line"])}


def _parse_polymarket_f5_total_description(text: str) -> dict | None:
    m = _PM_F5_TOTAL_DESC_RE.search(text or "")
    if not m:
        return None
    try:
        game_date = date(int(m["year"]), int(m["month"]), int(m["day"]))
    except ValueError:
        return None
    return {"date": game_date, "line": float(m["line"])}


def _parse_kalshi_f5_spread_rules(text: str) -> dict | None:
    m = _KALSHI_F5_SPREAD_RULES_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m["month"])
    if not month:
        return None
    try:
        game_date = date(int(m["year"]), month, int(m["day"]))
    except ValueError:
        return None
    return {"team": m["team"].strip(), "away": m["away"].strip(),
           "home": m["home"].strip(), "date": game_date,
           "line": float(m["line"])}


def _parse_polymarket_f5_spread_description(text: str) -> dict | None:
    m = _PM_F5_SPREAD_DESC_RE.search(text or "")
    if not m:
        return None
    try:
        game_date = date(int(m["year"]), int(m["month"]), int(m["day"]))
    except ValueError:
        return None
    return {"team": m["team"].strip(), "date": game_date,
           "line": float(m["line"])}


def _parse_kalshi_team_total_rules(text: str) -> dict | None:
    m = _KALSHI_TEAM_TOTAL_RULES_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m["month"])
    if not month:
        return None
    try:
        game_date = date(int(m["year"]), month, int(m["day"]))
    except ValueError:
        return None
    return {"team": m["team"].strip(), "away": m["away"].strip(),
           "home": m["home"].strip(), "date": game_date,
           "line": float(m["n"]) - 0.5}


def _parse_polymarket_team_total_description(text: str) -> dict | None:
    m = _PM_TEAM_TOTAL_DESC_RE.search(text or "")
    if not m:
        return None
    try:
        game_date = date(int(m["year"]), int(m["month"]), int(m["day"]))
    except ValueError:
        return None
    return {"team": m["team"].strip(), "date": game_date,
           "line": float(m["line"])}


def _parse_kalshi_extras_rules(text: str) -> dict | None:
    m = _KALSHI_EXTRAS_RULES_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m["month"])
    if not month:
        return None
    try:
        game_date = date(int(m["year"]), month, int(m["day"]))
    except ValueError:
        return None
    return {"away": m["away"].strip(), "home": m["home"].strip(),
           "date": game_date}


def _parse_polymarket_extras_description(text: str) -> dict | None:
    m = _PM_EXTRAS_DESC_RE.search(text or "")
    if not m:
        return None
    try:
        game_date = date(int(m["year"]), int(m["month"]), int(m["day"]))
    except ValueError:
        return None
    return {"date": game_date}


def _kalshi_ticker_date(event_ticker: str) -> tuple[date | None, str | None]:
    m = _KALSHI_EVENT_RE.match(event_ticker or "")
    if not m:
        return None, None
    yy, mon, dd, _hhmm, blob = m.groups()
    month = _TICKER_MONTHS.get(mon)
    if not month:
        return None, blob
    try:
        return date(2000 + int(yy), month, int(dd)), blob
    except ValueError:
        return None, blob


def _parse_iso_utc(value: str) -> datetime | None:
    """
    Parse an ISO-8601 timestamp to an aware UTC datetime. Handles the
    Polymarket US form ('2026-09-09T22:45:00Z') and a spaced
    '+00'-offset form defensively.
    """
    if not value:
        return None
    txt = value.strip().replace(" ", "T", 1)
    txt = re.sub(r"([+-]\d{2})$", r"\1:00", txt)  # '+00' -> '+00:00'
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# --------------------------------------------------------------------------
# normalization: Kalshi
# --------------------------------------------------------------------------

def normalize_kalshi_event(markets: list) -> tuple:
    """
    markets: raw market dicts that all share one event_ticker (normally 2).
    Returns (NormalizedGame, None) or (None, Reject).
    """
    event_ref = (markets[0].get("event_ticker") or "?") if markets else "?"

    parsed = []
    for mk in markets:
        rules = _parse_kalshi_rules(mk.get("rules_primary", ""))
        if not rules:
            return None, Reject("kalshi", mk.get("ticker", event_ref),
                                "rules_primary did not match expected wording")
        away = resolve(rules["away"])
        home = resolve(rules["home"])
        yes = resolve(rules["yes"])
        if not (away and home and yes):
            return None, Reject(
                "kalshi", mk.get("ticker", event_ref),
                f"unresolved team name(s): away={rules['away']!r} "
                f"home={rules['home']!r} yes={rules['yes']!r}")
        if yes not in (away, home):
            return None, Reject("kalshi", mk.get("ticker", event_ref),
                                f"YES team {yes} is neither side ({away}/{home})")
        parsed.append((mk, rules, away, home, yes))

    aways = {p[2] for p in parsed}
    homes = {p[3] for p in parsed}
    dates = {p[1]["date"] for p in parsed}
    if len(aways) != 1 or len(homes) != 1 or len(dates) != 1:
        return None, Reject(
            "kalshi", event_ref,
            f"markets in event disagree: aways={aways} homes={homes} dates={dates}")

    away, home, game_date = aways.pop(), homes.pop(), dates.pop()
    if away == home:
        return None, Reject("kalshi", event_ref, f"away == home ({away})")

    # cross-check 1: the date baked into the ticker string
    ticker_date, blob = _kalshi_ticker_date(event_ref)
    if ticker_date is not None and ticker_date != game_date:
        return None, Reject(
            "kalshi", event_ref,
            f"ticker date {ticker_date} != rules_primary date {game_date}")

    # cross-check 2: the concatenated team blob vs the per-market suffixes
    suffixes = {}
    for mk, _rules, _a, _h, yes in parsed:
        mm = _KALSHI_MARKET_RE.match(mk.get("ticker", ""))
        if mm:
            suffixes[yes] = mm.group(6).upper()
    if blob and len(suffixes) == 2:
        raw_away, raw_home = suffixes.get(away), suffixes.get(home)
        if raw_away and raw_home and blob.upper() not in (
                raw_away + raw_home, raw_home + raw_away):
            return None, Reject(
                "kalshi", event_ref,
                f"ticker team blob {blob!r} != market suffixes "
                f"{raw_away}/{raw_home}")

    sides, flags = {}, []
    for mk, _rules, _a, _h, yes in parsed:
        bid = _num(mk.get("yes_bid_dollars"))
        ask = _num(mk.get("yes_ask_dollars"))
        if not ask:
            flags.append(f"{yes}: no ask quoted (illiquid)")
        status = (mk.get("status") or "").lower()
        if status not in ("active", "open"):
            flags.append(f"{yes}: market status {status!r}")
        sides[yes] = GameSide(team=yes, ref=mk.get("ticker", ""),
                              bid=bid, ask=ask,
                              price_source="kalshi_top_of_book",
                              ask_size=_num(mk.get("yes_ask_size_fp")))

    if len(sides) < 2:
        flags.append("only_one_side - no arb possible until both contracts exist")

    scheduled_text = None
    rp = parsed[0][0].get("rules_primary", "")
    if "scheduled for " in rp:
        scheduled_text = rp.split("scheduled for ", 1)[1].split(", then")[0].rstrip(". ")

    game = NormalizedGame(
        venue="kalshi", sport="mlb", game_date=game_date, away=away, home=home,
        event_ref=event_ref, sides=sides,
        match_key=_match_key(game_date, away, home),
        game_key=_game_key(game_date, away, home),
        scheduled_text=scheduled_text, start_utc=None, flags=flags,
        raw={"markets": markets},
    )
    return game, None


# --------------------------------------------------------------------------
# normalization: Polymarket US
# --------------------------------------------------------------------------

VENUE_PM = "polymarket_us"


def _money(value) -> float | None:
    """Polymarket US quotes prices as {"value": "0.3450", "currency": "USD"}."""
    if isinstance(value, dict):
        value = value.get("value")
    return _num(value)


def normalize_polymarket_game(enriched: dict) -> tuple:
    """
    enriched: one {"event", "moneyline", "bbo"} dict from
    polymarket_client.list_mlb_games(). Returns (NormalizedGame, None) or
    (None, Reject).
    """
    event = enriched.get("event", {})
    market = enriched.get("moneyline", {})
    bbo = enriched.get("bbo") or {}
    ref = market.get("slug") or event.get("slug", "?")

    slug_match = _PM_SLUG_RE.match(event.get("slug", ""))
    if not slug_match:
        return None, Reject(VENUE_PM, ref,
                            f"event slug is not a game slug: {event.get('slug')!r}")
    slug_away_raw, slug_home_raw, yr, mo, dy = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, "unparseable date in event slug")

    if market.get("sportsMarketType") != polymarket_client.MONEYLINE_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a full-game winner market: "
                            f"{market.get('sportsMarketType')!r}")

    # long side == away team, short side == home team
    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    def _side_team(side):
        team = side.get("team") or {}
        return resolve(team.get("abbreviation")) or resolve(side.get("description"))

    away = _side_team(sides_by_long[True])
    home = _side_team(sides_by_long[False])
    if not (away and home):
        return None, Reject(VENUE_PM, ref,
                            f"unresolved team(s): long={sides_by_long[True].get('description')!r} "
                            f"short={sides_by_long[False].get('description')!r}")
    if away == home:
        return None, Reject(VENUE_PM, ref, f"away == home ({away})")

    slug_away, slug_home = resolve(slug_away_raw), resolve(slug_home_raw)
    if {slug_away, slug_home} != {away, home}:
        return None, Reject(VENUE_PM, ref,
                            f"slug teams {slug_away}/{slug_home} disagree with "
                            f"market sides {away}/{home}")

    flags: list = []
    if slug_away != away:
        flags.append(f"slug lists {slug_away} first but the long side is "
                     f"{away} - using the long side as away")

    state = bbo.get("state")
    if state and state != "MARKET_STATE_OPEN":
        return None, Reject(VENUE_PM, ref, f"market state is {state}")
    if market.get("closed"):
        return None, Reject(VENUE_PM, ref, "market is closed")

    start_utc = _parse_iso_utc(event.get("startTime") or market.get("gameStartTime"))
    if start_utc is not None:
        et_date = start_utc.astimezone(_ET).date()
        if et_date != slug_date:
            return None, Reject(
                VENUE_PM, ref,
                f"slug date {slug_date} != start ET date {et_date}")
        game_date = et_date
    else:
        game_date = slug_date

    away_ask = _money(bbo.get("longQuote"))
    home_ask = _money(bbo.get("shortQuote"))
    away_bid = _money(bbo.get("bestBid"))   # bestBid/bestAsk track the long side
    home_bid = round(1 - away_ask, 4) if away_ask is not None else None
    for code, ask in ((away, away_ask), (home, home_ask)):
        if ask is None:
            flags.append(f"{code}: no live ask quoted")

    sides = {
        away: GameSide(team=away, ref=ref, bid=away_bid, ask=away_ask,
                       price_source="pmus_long_quote"),
        home: GameSide(team=home, ref=ref, bid=home_bid, ask=home_ask,
                       price_source="pmus_short_quote"),
    }

    period = (event.get("period") or "").strip()
    game = NormalizedGame(
        venue=VENUE_PM, sport="mlb", game_date=game_date, away=away, home=home,
        event_ref=ref, sides=sides,
        match_key=_match_key(game_date, away, home),
        game_key=_game_key(game_date, away, home),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "moneyline": market, "bbo": bbo},
    )
    return game, None


# --------------------------------------------------------------------------
# normalization: totals (over/under combined runs)
# --------------------------------------------------------------------------

def normalize_kalshi_total(mk: dict) -> tuple:
    """
    mk: one raw KXMLBTOTAL market dict. Unlike moneyline, ONE market is a
    complete two-sided over/under instrument on its own — yes_ask/yes_bid
    price the OVER side, no_ask/no_bid price the UNDER side directly, so
    no pairing across markets is needed.

    Returns (NormalizedTotal, None) or (None, Reject).
    """
    ticker = mk.get("ticker", "?")
    rules = _parse_kalshi_total_rules(mk.get("rules_primary", ""))
    if not rules:
        return None, Reject("kalshi", ticker,
                            "rules_primary did not match expected total wording")

    away = resolve(rules["away"])
    home = resolve(rules["home"])
    if not (away and home):
        return None, Reject(
            "kalshi", ticker,
            f"unresolved team name(s): away={rules['away']!r} home={rules['home']!r}")
    if away == home:
        return None, Reject("kalshi", ticker, f"away == home ({away})")

    # cross-check 1: the line parsed from rules_primary vs the market's own
    # structured floor_strike field
    line = rules["line"]
    floor_strike = _num(mk.get("floor_strike"))
    if floor_strike is not None and abs(floor_strike - line) > 1e-9:
        return None, Reject(
            "kalshi", ticker,
            f"rules_primary line {line} != floor_strike {floor_strike}")

    # cross-check 2: this is a plain "over the line" contract, not some
    # other strike_type we haven't reviewed (e.g. "between")
    strike_type = (mk.get("strike_type") or "").lower()
    if strike_type and strike_type != "greater":
        return None, Reject("kalshi", ticker,
                            f"unexpected strike_type {strike_type!r} - not a "
                            f"plain over/under, refusing to guess the shape")

    # cross-check 3: the date baked into the event ticker
    event_ticker = mk.get("event_ticker", "")
    ticker_date, _blob = _kalshi_ticker_date(event_ticker)
    if ticker_date is not None and ticker_date != rules["date"]:
        return None, Reject(
            "kalshi", ticker,
            f"ticker date {ticker_date} != rules_primary date {rules['date']}")

    flags: list = []
    status = (mk.get("status") or "").lower()
    if status not in ("active", "open"):
        flags.append(f"market status {status!r}")

    over_ask = _num(mk.get("yes_ask_dollars"))
    under_ask = _num(mk.get("no_ask_dollars"))
    if over_ask is None:
        flags.append("over: no ask quoted (illiquid)")
    if under_ask is None:
        flags.append("under: no ask quoted (illiquid)")

    sides = {
        "over": TotalSide(side="over", ref=ticker,
                          bid=_num(mk.get("yes_bid_dollars")), ask=over_ask,
                          price_source="kalshi_top_of_book",
                          ask_size=_num(mk.get("yes_ask_size_fp"))),
        # Kalshi doesn't expose a no_ask_size_fp field; under-side depth is
        # unknown from this endpoint (same "ask_size None = unknown" as
        # elsewhere in this codebase, not treated as illiquid on that basis
        # alone).
        "under": TotalSide(side="under", ref=ticker,
                           bid=_num(mk.get("no_bid_dollars")), ask=under_ask,
                           price_source="kalshi_top_of_book"),
    }

    total = NormalizedTotal(
        venue="kalshi", sport="mlb", game_date=rules["date"], away=away,
        home=home, line=line, event_ref=ticker, sides=sides,
        match_key=_total_match_key(rules["date"], away, home, line),
        game_key=_total_game_key(rules["date"], away, home, line),
        flags=flags, raw={"market": mk},
    )
    return total, None


def normalize_polymarket_total(entry: dict) -> tuple:
    """
    entry: one {"event", "market", "bbo"} dict from
    polymarket_client.list_mlb_totals(). Mirrors normalize_polymarket_game:
    `long` side = Over, `short` side = Under (bbo.longQuote/shortQuote).

    Returns (NormalizedTotal, None) or (None, Reject).
    """
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.TOTAL_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a full-game total market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_TOTAL_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected total slug shape: {ref!r}")
    slug_away_raw, slug_home_raw, yr, mo, dy = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    away = resolve(slug_away_raw)
    home = resolve(slug_home_raw)
    if not (away and home):
        return None, Reject(VENUE_PM, ref,
                            f"unresolved team(s) in slug: {slug_away_raw!r}/"
                            f"{slug_home_raw!r}")
    if away == home:
        return None, Reject(VENUE_PM, ref, f"away == home ({away})")

    line = _num(market.get("line"))
    if line is None:
        return None, Reject(VENUE_PM, ref, "market has no `line` field")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long (Over) and one short "
                            "(Under) marketSide")

    state = bbo.get("state")
    if state and state != "MARKET_STATE_OPEN":
        return None, Reject(VENUE_PM, ref, f"market state is {state}")
    if market.get("closed"):
        return None, Reject(VENUE_PM, ref, "market is closed")

    start_utc = _parse_iso_utc(event.get("startTime") or market.get("gameStartTime"))
    if start_utc is not None:
        et_date = start_utc.astimezone(_ET).date()
        if et_date != slug_date:
            return None, Reject(
                VENUE_PM, ref,
                f"slug date {slug_date} != start ET date {et_date}")
        game_date = et_date
    else:
        game_date = slug_date

    over_ask = _money(bbo.get("longQuote"))
    under_ask = _money(bbo.get("shortQuote"))
    over_bid = _money(bbo.get("bestBid"))   # bestBid/bestAsk track the long (Over) side
    under_bid = round(1 - over_ask, 4) if over_ask is not None else None

    flags: list = []
    if over_ask is None:
        flags.append("over: no live ask quoted")
    if under_ask is None:
        flags.append("under: no live ask quoted")

    sides = {
        "over": TotalSide(side="over", ref=ref, bid=over_bid, ask=over_ask,
                          price_source="pmus_long_quote"),
        "under": TotalSide(side="under", ref=ref, bid=under_bid, ask=under_ask,
                           price_source="pmus_short_quote"),
    }

    period = (event.get("period") or "").strip()
    total = NormalizedTotal(
        venue=VENUE_PM, sport="mlb", game_date=game_date, away=away, home=home,
        line=line, event_ref=ref, sides=sides,
        match_key=_total_match_key(game_date, away, home, line),
        game_key=_total_game_key(game_date, away, home, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return total, None


# --------------------------------------------------------------------------
# normalization: spread (run line)
# --------------------------------------------------------------------------

def normalize_kalshi_spread(mk: dict) -> tuple:
    """
    mk: one raw KXMLBSPREAD market dict. Like totals, ONE market is a
    complete two-sided instrument on its own for ONE (team, line): yes_ask
    prices "this team covers", no_ask prices "it doesn't". Kalshi's own
    rules text names the covering team directly - no pos/neg decoding
    needed on this side (that's a Polymarket US-only wrinkle).

    Returns (NormalizedSpread, None) or (None, Reject).
    """
    ticker = mk.get("ticker", "?")
    rules = _parse_kalshi_spread_rules(mk.get("rules_primary", ""))
    if not rules:
        return None, Reject("kalshi", ticker,
                            "rules_primary did not match expected spread wording")

    team = resolve(rules["team"])
    away = resolve(rules["away"])
    home = resolve(rules["home"])
    if not (team and away and home):
        return None, Reject(
            "kalshi", ticker,
            f"unresolved team name(s): team={rules['team']!r} "
            f"away={rules['away']!r} home={rules['home']!r}")
    if away == home:
        return None, Reject("kalshi", ticker, f"away == home ({away})")
    if team not in (away, home):
        return None, Reject(
            "kalshi", ticker,
            f"covering team {team} is neither side ({away}/{home})")

    # cross-check 1: the line parsed from rules_primary vs the market's own
    # structured floor_strike field
    line = rules["line"]
    floor_strike = _num(mk.get("floor_strike"))
    if floor_strike is not None and abs(floor_strike - line) > 1e-9:
        return None, Reject(
            "kalshi", ticker,
            f"rules_primary line {line} != floor_strike {floor_strike}")

    # cross-check 2: plain "over the line" contract, same guard as totals
    strike_type = (mk.get("strike_type") or "").lower()
    if strike_type and strike_type != "greater":
        return None, Reject("kalshi", ticker,
                            f"unexpected strike_type {strike_type!r} - not a "
                            f"plain run line, refusing to guess the shape")

    # cross-check 3: the date baked into the event ticker
    event_ticker = mk.get("event_ticker", "")
    ticker_date, _blob = _kalshi_ticker_date(event_ticker)
    if ticker_date is not None and ticker_date != rules["date"]:
        return None, Reject(
            "kalshi", ticker,
            f"ticker date {ticker_date} != rules_primary date {rules['date']}")

    flags: list = []
    status = (mk.get("status") or "").lower()
    if status not in ("active", "open"):
        flags.append(f"market status {status!r}")

    cover_ask = _num(mk.get("yes_ask_dollars"))
    no_cover_ask = _num(mk.get("no_ask_dollars"))
    if cover_ask is None:
        flags.append("cover: no ask quoted (illiquid)")
    if no_cover_ask is None:
        flags.append("no_cover: no ask quoted (illiquid)")

    sides = {
        "cover": SpreadSide(side="cover", ref=ticker,
                            bid=_num(mk.get("yes_bid_dollars")), ask=cover_ask,
                            price_source="kalshi_top_of_book",
                            ask_size=_num(mk.get("yes_ask_size_fp"))),
        "no_cover": SpreadSide(side="no_cover", ref=ticker,
                               bid=_num(mk.get("no_bid_dollars")), ask=no_cover_ask,
                               price_source="kalshi_top_of_book"),
    }

    spread = NormalizedSpread(
        venue="kalshi", sport="mlb", game_date=rules["date"], away=away,
        home=home, team=team, line=line, event_ref=ticker, sides=sides,
        match_key=_spread_match_key(rules["date"], team, line),
        game_key=_spread_game_key(rules["date"], away, home, team, line),
        flags=flags, raw={"market": mk},
    )
    return spread, None


def normalize_polymarket_spread(entry: dict) -> tuple:
    """
    entry: one {"event", "market", "bbo"} dict from
    polymarket_client.list_mlb_spreads(). Unlike moneyline/totals, which
    side (long/short) prices the "Yes" outcome is NOT fixed here - it's
    decided per-market by matching the team decoded from the literal
    `description` text against each physical marketSide's team, because the
    slug's pos/neg + anchor-team naming reads backwards on "pos" markets
    (see the module note above NormalizedSpread).

    Returns (NormalizedSpread, None) or (None, Reject).
    """
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.SPREAD_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a full-game spread market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_SPREAD_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected spread slug shape: {ref!r}")
    slug_away_raw, slug_home_raw, yr, mo, dy, _sign = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    slug_away = resolve(slug_away_raw)
    slug_home = resolve(slug_home_raw)
    if not (slug_away and slug_home):
        return None, Reject(VENUE_PM, ref,
                            f"unresolved team(s) in slug: {slug_away_raw!r}/"
                            f"{slug_home_raw!r}")
    if slug_away == slug_home:
        return None, Reject(VENUE_PM, ref, f"away == home ({slug_away})")

    # which team must cover - decoded from the "covers a +/-L run spread"
    # wording (2026-10-09) AND cross-checked against each physical side's
    # own signed line; see bot/pm_spread_wording.py
    info, why = pm_spread_wording.decode(
        market, "run", scope=r" in the (?!first)",
        same_team=lambda subj, side: resolve(subj) is not None and resolve(subj)
        == resolve((side.get("team") or {}).get("abbreviation")))
    if info is None:
        return None, Reject(VENUE_PM, ref, why)
    parsed = {"line": info["line"], "date": info["date"]}

    # cross-check: the line in the description vs the market's own
    # structured `line` field (signed on Polymarket US - compare magnitude)
    line = parsed["line"]
    struct_line = _num(market.get("line"))
    if struct_line is not None and abs(abs(struct_line) - line) > 1e-9:
        return None, Reject(
            VENUE_PM, ref,
            f"description line {line} != market line {struct_line}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    def _side_team(side):
        t = side.get("team") or {}
        return resolve(t.get("abbreviation")) or resolve(side.get("description"))

    long_team = _side_team(sides_by_long[True])
    short_team = _side_team(sides_by_long[False])
    if not (long_team and short_team):
        return None, Reject(VENUE_PM, ref,
                            "unresolved team on a physical marketSide")
    if {long_team, short_team} != {slug_away, slug_home}:
        return None, Reject(
            VENUE_PM, ref,
            f"marketSide teams {long_team}/{short_team} disagree with slug "
            f"teams {slug_away}/{slug_home}")

    # decide which PHYSICAL side ("long" or "short") is the "covers" (Yes)
    # outcome by matching team codes - deliberately not assumed to always be
    # the same physical side, since it flips between pos/neg markets (see
    # module note)
    team = long_team if info["cover_is_long"] else short_team
    if team == long_team:
        cover_is_long = True
    elif team == short_team:
        cover_is_long = False
    else:  # pragma: no cover - already excluded above, kept as a hard guard
        return None, Reject(VENUE_PM, ref,
                            "covering team matches neither physical side")

    state = bbo.get("state")
    if state and state != "MARKET_STATE_OPEN":
        return None, Reject(VENUE_PM, ref, f"market state is {state}")
    if market.get("closed"):
        return None, Reject(VENUE_PM, ref, "market is closed")

    start_utc = _parse_iso_utc(event.get("startTime") or market.get("gameStartTime"))
    if start_utc is not None:
        et_date = start_utc.astimezone(_ET).date()
        if et_date != slug_date:
            return None, Reject(
                VENUE_PM, ref,
                f"slug date {slug_date} != start ET date {et_date}")
        game_date = et_date
    else:
        game_date = slug_date
    if game_date != parsed["date"]:
        return None, Reject(
            VENUE_PM, ref,
            f"description date {parsed['date']} != slug/start date {game_date}")

    long_ask = _money(bbo.get("longQuote"))
    short_ask = _money(bbo.get("shortQuote"))
    long_bid = _money(bbo.get("bestBid"))   # bestBid/bestAsk track the long side
    short_bid = round(1 - long_ask, 4) if long_ask is not None else None

    if cover_is_long:
        cover_ask, cover_bid = long_ask, long_bid
        no_cover_ask, no_cover_bid = short_ask, short_bid
    else:
        cover_ask, cover_bid = short_ask, short_bid
        no_cover_ask, no_cover_bid = long_ask, long_bid

    flags: list = []
    if cover_ask is None:
        flags.append("cover: no live ask quoted")
    if no_cover_ask is None:
        flags.append("no_cover: no live ask quoted")

    sides = {
        "cover": SpreadSide(side="cover", ref=ref, bid=cover_bid, ask=cover_ask,
                            price_source="pmus_decoded_quote"),
        "no_cover": SpreadSide(side="no_cover", ref=ref, bid=no_cover_bid,
                               ask=no_cover_ask, price_source="pmus_decoded_quote"),
    }

    period = (event.get("period") or "").strip()
    spread = NormalizedSpread(
        venue=VENUE_PM, sport="mlb", game_date=game_date, away=slug_away,
        home=slug_home, team=team, line=line, event_ref=ref, sides=sides,
        match_key=_spread_match_key(game_date, team, line),
        game_key=_spread_game_key(game_date, slug_away, slug_home, team, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
        cover_is_long=cover_is_long,
    )
    return spread, None


# --------------------------------------------------------------------------
# normalization: first 5 innings (F5)
# --------------------------------------------------------------------------

def normalize_kalshi_f5_winner(mk: dict) -> tuple:
    """
    mk: one raw KXMLBF5 market dict - one of THREE per event (away, home, or
    TIE). Each is a complete two-sided yes/no instrument on its own, same
    as normalize_kalshi_spread. Returns (NormalizedF5Winner, None) or
    (None, Reject).
    """
    ticker = mk.get("ticker", "?")
    rules = _parse_kalshi_f5_winner_rules(mk.get("rules_primary", ""))
    if not rules:
        return None, Reject("kalshi", ticker,
                            "rules_primary did not match expected F5 winner wording")

    away = resolve(rules["away"])
    home = resolve(rules["home"])
    if not (away and home):
        return None, Reject(
            "kalshi", ticker,
            f"unresolved team name(s): away={rules['away']!r} home={rules['home']!r}")
    if away == home:
        return None, Reject("kalshi", ticker, f"away == home ({away})")

    if rules["outcome"] == TIE:
        outcome = TIE
    else:
        outcome = resolve(rules["outcome"])
        if not outcome:
            return None, Reject(
                "kalshi", ticker,
                f"unresolved outcome team: {rules['outcome']!r}")
        if outcome not in (away, home):
            return None, Reject(
                "kalshi", ticker,
                f"outcome team {outcome} is neither side ({away}/{home})")

    event_ticker = mk.get("event_ticker", "")
    ticker_date, _blob = _kalshi_ticker_date(event_ticker)
    if ticker_date is not None and ticker_date != rules["date"]:
        return None, Reject(
            "kalshi", ticker,
            f"ticker date {ticker_date} != rules_primary date {rules['date']}")

    flags: list = []
    status = (mk.get("status") or "").lower()
    if status not in ("active", "open"):
        flags.append(f"market status {status!r}")

    yes_ask = _num(mk.get("yes_ask_dollars"))
    no_ask = _num(mk.get("no_ask_dollars"))
    if yes_ask is None:
        flags.append("yes: no ask quoted (illiquid)")
    if no_ask is None:
        flags.append("no: no ask quoted (illiquid)")

    sides = {
        "yes": SpreadSide(side="yes", ref=ticker,
                          bid=_num(mk.get("yes_bid_dollars")), ask=yes_ask,
                          price_source="kalshi_top_of_book",
                          ask_size=_num(mk.get("yes_ask_size_fp"))),
        "no": SpreadSide(side="no", ref=ticker,
                         bid=_num(mk.get("no_bid_dollars")), ask=no_ask,
                         price_source="kalshi_top_of_book"),
    }

    result = NormalizedF5Winner(
        venue="kalshi", sport="mlb", game_date=rules["date"], away=away,
        home=home, outcome=outcome, event_ref=ticker, sides=sides,
        match_key=_f5win_match_key(rules["date"], away, home, outcome),
        game_key=_f5win_game_key(rules["date"], away, home, outcome),
        flags=flags, raw={"market": mk},
    )
    return result, None


def normalize_polymarket_f5_winner(entry: dict) -> tuple:
    """
    entry: one {"event", "market", "bbo"} dict from
    polymarket_client.list_mlb_f5_winners(). Unlike spread, `long` is
    always the "Yes" outcome here (confirmed live 2026-09-11 - both
    physical marketSides carry the SAME team tag, they're not a
    complementary team-vs-team pair like moneyline/spread), so no
    cover_is_long-style decode is needed.

    Returns (NormalizedF5Winner, None) or (None, Reject).
    """
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.F5_WINNER_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not an F5 winner market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_F5_WINNER_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected F5 winner slug shape: {ref!r}")
    slug_away_raw, slug_home_raw, yr, mo, dy, suffix = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    away = resolve(slug_away_raw)
    home = resolve(slug_home_raw)
    if not (away and home):
        return None, Reject(VENUE_PM, ref,
                            f"unresolved team(s) in slug: {slug_away_raw!r}/"
                            f"{slug_home_raw!r}")
    if away == home:
        return None, Reject(VENUE_PM, ref, f"away == home ({away})")

    desc = market.get("description") or ""
    parsed = _parse_polymarket_f5_winner_description(desc)
    if not parsed:
        return None, Reject(VENUE_PM, ref,
                            "description did not match expected F5 winner wording")

    if parsed["outcome"] == TIE:
        outcome = TIE
        if suffix != "draw":
            return None, Reject(
                VENUE_PM, ref,
                f"description says tied but slug suffix is {suffix!r}, not 'draw'")
    else:
        outcome = resolve(parsed["outcome"])
        if not outcome:
            return None, Reject(VENUE_PM, ref,
                                f"unresolved outcome team in description: "
                                f"{parsed['outcome']!r}")
        if outcome not in (away, home):
            return None, Reject(
                VENUE_PM, ref,
                f"description outcome {outcome} is neither slug team "
                f"({away}/{home})")
        suffix_team = resolve(suffix)
        if suffix_team and suffix_team != outcome:
            return None, Reject(
                VENUE_PM, ref,
                f"slug team suffix {suffix!r} disagrees with description "
                f"outcome {outcome}")

    state = bbo.get("state")
    if state and state != "MARKET_STATE_OPEN":
        return None, Reject(VENUE_PM, ref, f"market state is {state}")
    if market.get("closed"):
        return None, Reject(VENUE_PM, ref, "market is closed")

    start_utc = _parse_iso_utc(event.get("startTime") or market.get("gameStartTime"))
    if start_utc is not None:
        et_date = start_utc.astimezone(_ET).date()
        if et_date != slug_date:
            return None, Reject(
                VENUE_PM, ref,
                f"slug date {slug_date} != start ET date {et_date}")
        game_date = et_date
    else:
        game_date = slug_date
    if game_date != parsed["date"]:
        return None, Reject(
            VENUE_PM, ref,
            f"description date {parsed['date']} != slug/start date {game_date}")

    yes_ask = _money(bbo.get("longQuote"))
    no_ask = _money(bbo.get("shortQuote"))
    yes_bid = _money(bbo.get("bestBid"))
    no_bid = round(1 - yes_ask, 4) if yes_ask is not None else None

    flags: list = []
    if yes_ask is None:
        flags.append("yes: no live ask quoted")
    if no_ask is None:
        flags.append("no: no live ask quoted")

    sides = {
        "yes": SpreadSide(side="yes", ref=ref, bid=yes_bid, ask=yes_ask,
                          price_source="pmus_long_quote"),
        "no": SpreadSide(side="no", ref=ref, bid=no_bid, ask=no_ask,
                         price_source="pmus_short_quote"),
    }

    period = (event.get("period") or "").strip()
    result = NormalizedF5Winner(
        venue=VENUE_PM, sport="mlb", game_date=game_date, away=away,
        home=home, outcome=outcome, event_ref=ref, sides=sides,
        match_key=_f5win_match_key(game_date, away, home, outcome),
        game_key=_f5win_game_key(game_date, away, home, outcome),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return result, None


def normalize_kalshi_f5_total(mk: dict) -> tuple:
    """F5 analogue of normalize_kalshi_total() - identical shape, "in the
    first 5 innings" wording."""
    ticker = mk.get("ticker", "?")
    rules = _parse_kalshi_f5_total_rules(mk.get("rules_primary", ""))
    if not rules:
        return None, Reject("kalshi", ticker,
                            "rules_primary did not match expected F5 total wording")

    away = resolve(rules["away"])
    home = resolve(rules["home"])
    if not (away and home):
        return None, Reject(
            "kalshi", ticker,
            f"unresolved team name(s): away={rules['away']!r} home={rules['home']!r}")
    if away == home:
        return None, Reject("kalshi", ticker, f"away == home ({away})")

    line = rules["line"]
    floor_strike = _num(mk.get("floor_strike"))
    if floor_strike is not None and abs(floor_strike - line) > 1e-9:
        return None, Reject(
            "kalshi", ticker,
            f"rules_primary line {line} != floor_strike {floor_strike}")

    strike_type = (mk.get("strike_type") or "").lower()
    if strike_type and strike_type != "greater":
        return None, Reject("kalshi", ticker,
                            f"unexpected strike_type {strike_type!r} - not a "
                            f"plain over/under, refusing to guess the shape")

    event_ticker = mk.get("event_ticker", "")
    ticker_date, _blob = _kalshi_ticker_date(event_ticker)
    if ticker_date is not None and ticker_date != rules["date"]:
        return None, Reject(
            "kalshi", ticker,
            f"ticker date {ticker_date} != rules_primary date {rules['date']}")

    flags: list = []
    status = (mk.get("status") or "").lower()
    if status not in ("active", "open"):
        flags.append(f"market status {status!r}")

    over_ask = _num(mk.get("yes_ask_dollars"))
    under_ask = _num(mk.get("no_ask_dollars"))
    if over_ask is None:
        flags.append("over: no ask quoted (illiquid)")
    if under_ask is None:
        flags.append("under: no ask quoted (illiquid)")

    sides = {
        "over": TotalSide(side="over", ref=ticker,
                          bid=_num(mk.get("yes_bid_dollars")), ask=over_ask,
                          price_source="kalshi_top_of_book",
                          ask_size=_num(mk.get("yes_ask_size_fp"))),
        "under": TotalSide(side="under", ref=ticker,
                           bid=_num(mk.get("no_bid_dollars")), ask=under_ask,
                           price_source="kalshi_top_of_book"),
    }

    total = NormalizedF5Total(
        venue="kalshi", sport="mlb", game_date=rules["date"], away=away,
        home=home, line=line, event_ref=ticker, sides=sides,
        match_key=_f5total_match_key(rules["date"], away, home, line),
        game_key=_f5total_game_key(rules["date"], away, home, line),
        flags=flags, raw={"market": mk},
    )
    return total, None


def normalize_polymarket_f5_total(entry: dict) -> tuple:
    """F5 analogue of normalize_polymarket_total()."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.F5_TOTAL_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not an F5 total market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_F5_TOTAL_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected F5 total slug shape: {ref!r}")
    slug_away_raw, slug_home_raw, yr, mo, dy = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    away = resolve(slug_away_raw)
    home = resolve(slug_home_raw)
    if not (away and home):
        return None, Reject(VENUE_PM, ref,
                            f"unresolved team(s) in slug: {slug_away_raw!r}/"
                            f"{slug_home_raw!r}")
    if away == home:
        return None, Reject(VENUE_PM, ref, f"away == home ({away})")

    line = _num(market.get("line"))
    if line is None:
        return None, Reject(VENUE_PM, ref, "market has no `line` field")

    desc = market.get("description") or ""
    parsed = _parse_polymarket_f5_total_description(desc)
    if not parsed:
        return None, Reject(VENUE_PM, ref,
                            "description did not match expected F5 total wording")
    if abs(parsed["line"] - line) > 1e-9:
        return None, Reject(
            VENUE_PM, ref,
            f"description line {parsed['line']} != market line {line}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long (Over) and one short "
                            "(Under) marketSide")

    state = bbo.get("state")
    if state and state != "MARKET_STATE_OPEN":
        return None, Reject(VENUE_PM, ref, f"market state is {state}")
    if market.get("closed"):
        return None, Reject(VENUE_PM, ref, "market is closed")

    start_utc = _parse_iso_utc(event.get("startTime") or market.get("gameStartTime"))
    if start_utc is not None:
        et_date = start_utc.astimezone(_ET).date()
        if et_date != slug_date:
            return None, Reject(
                VENUE_PM, ref,
                f"slug date {slug_date} != start ET date {et_date}")
        game_date = et_date
    else:
        game_date = slug_date
    if game_date != parsed["date"]:
        return None, Reject(
            VENUE_PM, ref,
            f"description date {parsed['date']} != slug/start date {game_date}")

    over_ask = _money(bbo.get("longQuote"))
    under_ask = _money(bbo.get("shortQuote"))
    over_bid = _money(bbo.get("bestBid"))
    under_bid = round(1 - over_ask, 4) if over_ask is not None else None

    flags: list = []
    if over_ask is None:
        flags.append("over: no live ask quoted")
    if under_ask is None:
        flags.append("under: no live ask quoted")

    sides = {
        "over": TotalSide(side="over", ref=ref, bid=over_bid, ask=over_ask,
                          price_source="pmus_long_quote"),
        "under": TotalSide(side="under", ref=ref, bid=under_bid, ask=under_ask,
                           price_source="pmus_short_quote"),
    }

    period = (event.get("period") or "").strip()
    total = NormalizedF5Total(
        venue=VENUE_PM, sport="mlb", game_date=game_date, away=away, home=home,
        line=line, event_ref=ref, sides=sides,
        match_key=_f5total_match_key(game_date, away, home, line),
        game_key=_f5total_game_key(game_date, away, home, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return total, None


def normalize_kalshi_f5_spread(mk: dict) -> tuple:
    """F5 analogue of normalize_kalshi_spread()."""
    ticker = mk.get("ticker", "?")
    rules = _parse_kalshi_f5_spread_rules(mk.get("rules_primary", ""))
    if not rules:
        return None, Reject("kalshi", ticker,
                            "rules_primary did not match expected F5 spread wording")

    team = resolve(rules["team"])
    away = resolve(rules["away"])
    home = resolve(rules["home"])
    if not (team and away and home):
        return None, Reject(
            "kalshi", ticker,
            f"unresolved team name(s): team={rules['team']!r} "
            f"away={rules['away']!r} home={rules['home']!r}")
    if away == home:
        return None, Reject("kalshi", ticker, f"away == home ({away})")
    if team not in (away, home):
        return None, Reject(
            "kalshi", ticker,
            f"covering team {team} is neither side ({away}/{home})")

    line = rules["line"]
    floor_strike = _num(mk.get("floor_strike"))
    if floor_strike is not None and abs(floor_strike - line) > 1e-9:
        return None, Reject(
            "kalshi", ticker,
            f"rules_primary line {line} != floor_strike {floor_strike}")

    strike_type = (mk.get("strike_type") or "").lower()
    if strike_type and strike_type != "greater":
        return None, Reject("kalshi", ticker,
                            f"unexpected strike_type {strike_type!r} - not a "
                            f"plain run line, refusing to guess the shape")

    event_ticker = mk.get("event_ticker", "")
    ticker_date, _blob = _kalshi_ticker_date(event_ticker)
    if ticker_date is not None and ticker_date != rules["date"]:
        return None, Reject(
            "kalshi", ticker,
            f"ticker date {ticker_date} != rules_primary date {rules['date']}")

    flags: list = []
    status = (mk.get("status") or "").lower()
    if status not in ("active", "open"):
        flags.append(f"market status {status!r}")

    cover_ask = _num(mk.get("yes_ask_dollars"))
    no_cover_ask = _num(mk.get("no_ask_dollars"))
    if cover_ask is None:
        flags.append("cover: no ask quoted (illiquid)")
    if no_cover_ask is None:
        flags.append("no_cover: no ask quoted (illiquid)")

    sides = {
        "cover": SpreadSide(side="cover", ref=ticker,
                            bid=_num(mk.get("yes_bid_dollars")), ask=cover_ask,
                            price_source="kalshi_top_of_book",
                            ask_size=_num(mk.get("yes_ask_size_fp"))),
        "no_cover": SpreadSide(side="no_cover", ref=ticker,
                               bid=_num(mk.get("no_bid_dollars")), ask=no_cover_ask,
                               price_source="kalshi_top_of_book"),
    }

    spread = NormalizedF5Spread(
        venue="kalshi", sport="mlb", game_date=rules["date"], away=away,
        home=home, team=team, line=line, event_ref=ticker, sides=sides,
        match_key=_f5spread_match_key(rules["date"], team, line),
        game_key=_f5spread_game_key(rules["date"], away, home, team, line),
        flags=flags, raw={"market": mk},
    )
    return spread, None


def normalize_polymarket_f5_spread(entry: dict) -> tuple:
    """F5 analogue of normalize_polymarket_spread() - same pos/neg
    backwards-reading gotcha, decoded the same way (from the literal
    description text, matched against the physical marketSides)."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.F5_SPREAD_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not an F5 spread market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_F5_SPREAD_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected F5 spread slug shape: {ref!r}")
    slug_away_raw, slug_home_raw, yr, mo, dy, _sign = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    slug_away = resolve(slug_away_raw)
    slug_home = resolve(slug_home_raw)
    if not (slug_away and slug_home):
        return None, Reject(VENUE_PM, ref,
                            f"unresolved team(s) in slug: {slug_away_raw!r}/"
                            f"{slug_home_raw!r}")
    if slug_away == slug_home:
        return None, Reject(VENUE_PM, ref, f"away == home ({slug_away})")

    # which team must cover - decoded from the "covers a +/-L run spread"
    # wording (2026-10-09) AND cross-checked against each physical side's
    # own signed line; see bot/pm_spread_wording.py
    info, why = pm_spread_wording.decode(
        market, "run", scope=r" at the end of the first 5 innings in the ",
        same_team=lambda subj, side: resolve(subj) is not None and resolve(subj)
        == resolve((side.get("team") or {}).get("abbreviation")))
    if info is None:
        return None, Reject(VENUE_PM, ref, why)
    parsed = {"line": info["line"], "date": info["date"]}

    line = parsed["line"]
    struct_line = _num(market.get("line"))
    if struct_line is not None and abs(abs(struct_line) - line) > 1e-9:
        return None, Reject(
            VENUE_PM, ref,
            f"description line {line} != market line {struct_line}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    def _side_team(side):
        t = side.get("team") or {}
        return resolve(t.get("abbreviation")) or resolve(side.get("description"))

    long_team = _side_team(sides_by_long[True])
    short_team = _side_team(sides_by_long[False])
    if not (long_team and short_team):
        return None, Reject(VENUE_PM, ref,
                            "unresolved team on a physical marketSide")
    if {long_team, short_team} != {slug_away, slug_home}:
        return None, Reject(
            VENUE_PM, ref,
            f"marketSide teams {long_team}/{short_team} disagree with slug "
            f"teams {slug_away}/{slug_home}")

    team = long_team if info["cover_is_long"] else short_team
    if team == long_team:
        cover_is_long = True
    elif team == short_team:
        cover_is_long = False
    else:  # pragma: no cover - already excluded above, kept as a hard guard
        return None, Reject(VENUE_PM, ref,
                            "covering team matches neither physical side")

    state = bbo.get("state")
    if state and state != "MARKET_STATE_OPEN":
        return None, Reject(VENUE_PM, ref, f"market state is {state}")
    if market.get("closed"):
        return None, Reject(VENUE_PM, ref, "market is closed")

    start_utc = _parse_iso_utc(event.get("startTime") or market.get("gameStartTime"))
    if start_utc is not None:
        et_date = start_utc.astimezone(_ET).date()
        if et_date != slug_date:
            return None, Reject(
                VENUE_PM, ref,
                f"slug date {slug_date} != start ET date {et_date}")
        game_date = et_date
    else:
        game_date = slug_date
    if game_date != parsed["date"]:
        return None, Reject(
            VENUE_PM, ref,
            f"description date {parsed['date']} != slug/start date {game_date}")

    long_ask = _money(bbo.get("longQuote"))
    short_ask = _money(bbo.get("shortQuote"))
    long_bid = _money(bbo.get("bestBid"))
    short_bid = round(1 - long_ask, 4) if long_ask is not None else None

    if cover_is_long:
        cover_ask, cover_bid = long_ask, long_bid
        no_cover_ask, no_cover_bid = short_ask, short_bid
    else:
        cover_ask, cover_bid = short_ask, short_bid
        no_cover_ask, no_cover_bid = long_ask, long_bid

    flags: list = []
    if cover_ask is None:
        flags.append("cover: no live ask quoted")
    if no_cover_ask is None:
        flags.append("no_cover: no live ask quoted")

    sides = {
        "cover": SpreadSide(side="cover", ref=ref, bid=cover_bid, ask=cover_ask,
                            price_source="pmus_decoded_quote"),
        "no_cover": SpreadSide(side="no_cover", ref=ref, bid=no_cover_bid,
                               ask=no_cover_ask, price_source="pmus_decoded_quote"),
    }

    period = (event.get("period") or "").strip()
    spread = NormalizedF5Spread(
        venue=VENUE_PM, sport="mlb", game_date=game_date, away=slug_away,
        home=slug_home, team=team, line=line, event_ref=ref, sides=sides,
        match_key=_f5spread_match_key(game_date, team, line),
        game_key=_f5spread_game_key(game_date, slug_away, slug_home, team, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
        cover_is_long=cover_is_long,
    )
    return spread, None


# --------------------------------------------------------------------------
# normalization: team total (one team's own runs)
# --------------------------------------------------------------------------

def normalize_kalshi_team_total(mk: dict) -> tuple:
    """
    mk: one raw KXMLBTEAMTOTAL market dict - a complete two-sided
    instrument for ONE (team, line), same shape as normalize_kalshi_spread.
    Returns (NormalizedTeamTotal, None) or (None, Reject).
    """
    ticker = mk.get("ticker", "?")
    rules = _parse_kalshi_team_total_rules(mk.get("rules_primary", ""))
    if not rules:
        return None, Reject("kalshi", ticker,
                            "rules_primary did not match expected team total wording")

    team = resolve(rules["team"])
    away = resolve(rules["away"])
    home = resolve(rules["home"])
    if not (team and away and home):
        return None, Reject(
            "kalshi", ticker,
            f"unresolved team name(s): team={rules['team']!r} "
            f"away={rules['away']!r} home={rules['home']!r}")
    if away == home:
        return None, Reject("kalshi", ticker, f"away == home ({away})")
    if team not in (away, home):
        return None, Reject(
            "kalshi", ticker,
            f"team {team} is neither side ({away}/{home})")

    line = rules["line"]
    floor_strike = _num(mk.get("floor_strike"))
    if floor_strike is not None and abs(floor_strike - line) > 1e-9:
        return None, Reject(
            "kalshi", ticker,
            f"rules_primary line {line} != floor_strike {floor_strike}")

    strike_type = (mk.get("strike_type") or "").lower()
    if strike_type and strike_type != "greater":
        return None, Reject("kalshi", ticker,
                            f"unexpected strike_type {strike_type!r} - not a "
                            f"plain over/under, refusing to guess the shape")

    event_ticker = mk.get("event_ticker", "")
    ticker_date, _blob = _kalshi_ticker_date(event_ticker)
    if ticker_date is not None and ticker_date != rules["date"]:
        return None, Reject(
            "kalshi", ticker,
            f"ticker date {ticker_date} != rules_primary date {rules['date']}")

    flags: list = []
    status = (mk.get("status") or "").lower()
    if status not in ("active", "open"):
        flags.append(f"market status {status!r}")

    yes_ask = _num(mk.get("yes_ask_dollars"))
    no_ask = _num(mk.get("no_ask_dollars"))
    if yes_ask is None:
        flags.append("yes: no ask quoted (illiquid)")
    if no_ask is None:
        flags.append("no: no ask quoted (illiquid)")

    sides = {
        "yes": SpreadSide(side="yes", ref=ticker,
                          bid=_num(mk.get("yes_bid_dollars")), ask=yes_ask,
                          price_source="kalshi_top_of_book",
                          ask_size=_num(mk.get("yes_ask_size_fp"))),
        "no": SpreadSide(side="no", ref=ticker,
                         bid=_num(mk.get("no_bid_dollars")), ask=no_ask,
                         price_source="kalshi_top_of_book"),
    }

    total = NormalizedTeamTotal(
        venue="kalshi", sport="mlb", game_date=rules["date"], away=away,
        home=home, team=team, line=line, event_ref=ticker, sides=sides,
        match_key=_teamtotal_match_key(rules["date"], team, line),
        game_key=_teamtotal_game_key(rules["date"], away, home, team, line),
        flags=flags, raw={"market": mk},
    )
    return total, None


def normalize_polymarket_team_total(entry: dict) -> tuple:
    """
    entry: one {"event", "market", "bbo"} dict from
    polymarket_client.list_mlb_team_totals(). `long` is always the "Yes"
    outcome here (confirmed live - both physical marketSides carry the
    same team tag, not a complementary pair like spread), so no
    cover_is_long-style decode is needed.

    Returns (NormalizedTeamTotal, None) or (None, Reject).
    """
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.TEAM_TOTAL_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a team total market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_TEAM_TOTAL_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected team total slug shape: {ref!r}")
    slug_away_raw, slug_home_raw, yr, mo, dy = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    slug_away = resolve(slug_away_raw)
    slug_home = resolve(slug_home_raw)
    if not (slug_away and slug_home):
        return None, Reject(VENUE_PM, ref,
                            f"unresolved team(s) in slug: {slug_away_raw!r}/"
                            f"{slug_home_raw!r}")
    if slug_away == slug_home:
        return None, Reject(VENUE_PM, ref, f"away == home ({slug_away})")

    desc = market.get("description") or ""
    parsed = _parse_polymarket_team_total_description(desc)
    if not parsed:
        return None, Reject(VENUE_PM, ref,
                            "description did not match expected team total wording")

    team = resolve(parsed["team"])
    if not team:
        return None, Reject(VENUE_PM, ref,
                            f"unresolved team in description: {parsed['team']!r}")
    if team not in (slug_away, slug_home):
        return None, Reject(
            VENUE_PM, ref,
            f"description team {team} is neither slug team "
            f"({slug_away}/{slug_home})")

    line = parsed["line"]
    struct_line = _num(market.get("line"))
    if struct_line is not None and abs(struct_line - line) > 1e-9:
        return None, Reject(
            VENUE_PM, ref,
            f"description line {line} != market line {struct_line}")

    state = bbo.get("state")
    if state and state != "MARKET_STATE_OPEN":
        return None, Reject(VENUE_PM, ref, f"market state is {state}")
    if market.get("closed"):
        return None, Reject(VENUE_PM, ref, "market is closed")

    start_utc = _parse_iso_utc(event.get("startTime") or market.get("gameStartTime"))
    if start_utc is not None:
        et_date = start_utc.astimezone(_ET).date()
        if et_date != slug_date:
            return None, Reject(
                VENUE_PM, ref,
                f"slug date {slug_date} != start ET date {et_date}")
        game_date = et_date
    else:
        game_date = slug_date
    if game_date != parsed["date"]:
        return None, Reject(
            VENUE_PM, ref,
            f"description date {parsed['date']} != slug/start date {game_date}")

    yes_ask = _money(bbo.get("longQuote"))
    no_ask = _money(bbo.get("shortQuote"))
    yes_bid = _money(bbo.get("bestBid"))
    no_bid = round(1 - yes_ask, 4) if yes_ask is not None else None

    flags: list = []
    if yes_ask is None:
        flags.append("yes: no live ask quoted")
    if no_ask is None:
        flags.append("no: no live ask quoted")

    sides = {
        "yes": SpreadSide(side="yes", ref=ref, bid=yes_bid, ask=yes_ask,
                          price_source="pmus_long_quote"),
        "no": SpreadSide(side="no", ref=ref, bid=no_bid, ask=no_ask,
                         price_source="pmus_short_quote"),
    }

    period = (event.get("period") or "").strip()
    total = NormalizedTeamTotal(
        venue=VENUE_PM, sport="mlb", game_date=game_date, away=slug_away,
        home=slug_home, team=team, line=line, event_ref=ref, sides=sides,
        match_key=_teamtotal_match_key(game_date, team, line),
        game_key=_teamtotal_game_key(game_date, slug_away, slug_home, team, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return total, None


# --------------------------------------------------------------------------
# normalization: extra innings
# --------------------------------------------------------------------------

def normalize_kalshi_extras(mk: dict) -> tuple:
    """mk: one raw KXMLBEXTRAS market dict - a single yes/no proposition
    per game, no team or line dimension at all."""
    ticker = mk.get("ticker", "?")
    rules = _parse_kalshi_extras_rules(mk.get("rules_primary", ""))
    if not rules:
        return None, Reject("kalshi", ticker,
                            "rules_primary did not match expected extras wording")

    away = resolve(rules["away"])
    home = resolve(rules["home"])
    if not (away and home):
        return None, Reject(
            "kalshi", ticker,
            f"unresolved team name(s): away={rules['away']!r} home={rules['home']!r}")
    if away == home:
        return None, Reject("kalshi", ticker, f"away == home ({away})")

    event_ticker = mk.get("event_ticker", "")
    ticker_date, _blob = _kalshi_ticker_date(event_ticker)
    if ticker_date is not None and ticker_date != rules["date"]:
        return None, Reject(
            "kalshi", ticker,
            f"ticker date {ticker_date} != rules_primary date {rules['date']}")

    flags: list = []
    status = (mk.get("status") or "").lower()
    if status not in ("active", "open"):
        flags.append(f"market status {status!r}")

    yes_ask = _num(mk.get("yes_ask_dollars"))
    no_ask = _num(mk.get("no_ask_dollars"))
    if yes_ask is None:
        flags.append("yes: no ask quoted (illiquid)")
    if no_ask is None:
        flags.append("no: no ask quoted (illiquid)")

    sides = {
        "yes": SpreadSide(side="yes", ref=ticker,
                          bid=_num(mk.get("yes_bid_dollars")), ask=yes_ask,
                          price_source="kalshi_top_of_book",
                          ask_size=_num(mk.get("yes_ask_size_fp"))),
        "no": SpreadSide(side="no", ref=ticker,
                         bid=_num(mk.get("no_bid_dollars")), ask=no_ask,
                         price_source="kalshi_top_of_book"),
    }

    extras = NormalizedExtras(
        venue="kalshi", sport="mlb", game_date=rules["date"], away=away,
        home=home, event_ref=ticker, sides=sides,
        match_key=_extras_match_key(rules["date"], away, home),
        game_key=_extras_game_key(rules["date"], away, home),
        flags=flags, raw={"market": mk},
    )
    return extras, None


def normalize_polymarket_extras(entry: dict) -> tuple:
    """entry: one {"event", "market", "bbo"} dict from
    polymarket_client.list_mlb_extras(). `long` is always the "Yes"
    outcome here, same as team total."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.EXTRAS_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not an extra innings market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_EXTRAS_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected extras slug shape: {ref!r}")
    slug_away_raw, slug_home_raw, yr, mo, dy = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    slug_away = resolve(slug_away_raw)
    slug_home = resolve(slug_home_raw)
    if not (slug_away and slug_home):
        return None, Reject(VENUE_PM, ref,
                            f"unresolved team(s) in slug: {slug_away_raw!r}/"
                            f"{slug_home_raw!r}")
    if slug_away == slug_home:
        return None, Reject(VENUE_PM, ref, f"away == home ({slug_away})")

    desc = market.get("description") or ""
    parsed = _parse_polymarket_extras_description(desc)
    if not parsed:
        return None, Reject(VENUE_PM, ref,
                            "description did not match expected extras wording")

    state = bbo.get("state")
    if state and state != "MARKET_STATE_OPEN":
        return None, Reject(VENUE_PM, ref, f"market state is {state}")
    if market.get("closed"):
        return None, Reject(VENUE_PM, ref, "market is closed")

    start_utc = _parse_iso_utc(event.get("startTime") or market.get("gameStartTime"))
    if start_utc is not None:
        et_date = start_utc.astimezone(_ET).date()
        if et_date != slug_date:
            return None, Reject(
                VENUE_PM, ref,
                f"slug date {slug_date} != start ET date {et_date}")
        game_date = et_date
    else:
        game_date = slug_date
    if game_date != parsed["date"]:
        return None, Reject(
            VENUE_PM, ref,
            f"description date {parsed['date']} != slug/start date {game_date}")

    yes_ask = _money(bbo.get("longQuote"))
    no_ask = _money(bbo.get("shortQuote"))
    yes_bid = _money(bbo.get("bestBid"))
    no_bid = round(1 - yes_ask, 4) if yes_ask is not None else None

    flags: list = []
    if yes_ask is None:
        flags.append("yes: no live ask quoted")
    if no_ask is None:
        flags.append("no: no live ask quoted")

    sides = {
        "yes": SpreadSide(side="yes", ref=ref, bid=yes_bid, ask=yes_ask,
                          price_source="pmus_long_quote"),
        "no": SpreadSide(side="no", ref=ref, bid=no_bid, ask=no_ask,
                         price_source="pmus_short_quote"),
    }

    period = (event.get("period") or "").strip()
    extras = NormalizedExtras(
        venue=VENUE_PM, sport="mlb", game_date=game_date, away=slug_away,
        home=slug_home, event_ref=ref, sides=sides,
        match_key=_extras_match_key(game_date, slug_away, slug_home),
        game_key=_extras_game_key(game_date, slug_away, slug_home),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return extras, None


# --------------------------------------------------------------------------
# top-level ingestion
# --------------------------------------------------------------------------

def ingest(kalshi_markets: list | None = None,
           polymarket_games: list | None = None,
           *, today: date | None = None,
           max_days_ahead: int | None = None,
           relevant_match_keys: set | None = None) -> IngestResult:
    """
    Fetch (or accept pre-fetched) catalogs from Kalshi + Polymarket US and
    return normalized, date-windowed games plus a list of everything
    rejected and why.

    Pass `kalshi_markets` (raw Kalshi market dicts) / `polymarket_games`
    (enriched {event, moneyline, bbo} dicts) explicitly in tests to run
    against fixtures with no network.

    `relevant_match_keys` (added 2026-09-21, wiring MLB into +EV -
    Michael: "expand market... since there is no volumn"): only
    meaningful when `polymarket_games` is left None (the real production
    path). See bot/cfb_ingest.ingest_spreads()'s docstring / bot/
    polymarket_price_filter.py's module docstring for the full two-phase
    "only fetch a Polymarket price for a market actually worth pricing"
    design - Kalshi's own match_keys are always kept; this lets the +EV
    wrapper (bot/ev_registry.py) ALSO keep Polymarket markets with real
    sharp coverage but no Kalshi counterpart.
    """
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_MLB_SERIES_TICKER, status="open")

    if today is None:
        today = datetime.now(_ET).date()
    if max_days_ahead is None:
        max_days_ahead = config.INGEST_MAX_GAME_DAYS_AHEAD
    horizon = today + timedelta(days=max_days_ahead)

    rejects: list = []

    # Kalshi: group markets into games by event_ticker
    by_event: dict = {}
    for mk in kalshi_markets:
        et = mk.get("event_ticker")
        if not et:
            rejects.append(Reject("kalshi", mk.get("ticker", "?"), "no event_ticker"))
            continue
        by_event.setdefault(et, []).append(mk)

    kalshi_games = []
    for et, group in by_event.items():
        game, rej = normalize_kalshi_event(group)
        if rej:
            rejects.append(rej)
            continue
        if not (today <= game.game_date <= horizon):
            rejects.append(Reject("kalshi", et,
                                  f"game_date {game.game_date} outside "
                                  f"[{today} .. {horizon}]"))
            continue
        kalshi_games.append(game)

    # Polymarket US: one game per enriched {event, moneyline, bbo} dict
    if polymarket_games is None:
        raw_entries = polymarket_client.list_mlb_games(fetch_prices=False)
        pm_candidates, poly_rejects = polymarket_price_filter.filter_and_price(
            raw_entries, normalize_polymarket_game, kalshi_games, relevant_match_keys,
            market_key="moneyline")
        rejects.extend(poly_rejects)
    else:
        pm_candidates = []
        for enriched in polymarket_games:
            game, rej = normalize_polymarket_game(enriched)
            if rej:
                rejects.append(rej)
            else:
                pm_candidates.append(game)

    pm_games = []
    for game in pm_candidates:
        if not (today <= game.game_date <= horizon):
            rejects.append(Reject(VENUE_PM, game.event_ref,
                                  f"game_date {game.game_date} outside "
                                  f"[{today} .. {horizon}]"))
            continue
        pm_games.append(game)

    return IngestResult(kalshi=kalshi_games, polymarket=pm_games, rejects=rejects)


def ingest_totals(kalshi_markets: list | None = None,
                  polymarket_totals: list | None = None, *,
                  today: date | None = None,
                  max_days_ahead: int | None = None,
                  relevant_match_keys: set | None = None) -> TotalsIngestResult:
    """
    Same shape as ingest(), for the totals (over/under) market family.
    A SEPARATE function, not folded into ingest(), so moneyline's behavior
    is untouched — pass fixtures explicitly in tests, same convention.
    `relevant_match_keys`: see ingest()'s docstring.
    """
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_MLB_TOTAL_SERIES_TICKER, status="open")

    if today is None:
        today = datetime.now(_ET).date()
    if max_days_ahead is None:
        max_days_ahead = config.INGEST_MAX_GAME_DAYS_AHEAD
    horizon = today + timedelta(days=max_days_ahead)

    rejects: list = []

    kalshi_totals = []
    for mk in kalshi_markets:
        total, rej = normalize_kalshi_total(mk)
        if rej:
            rejects.append(rej)
            continue
        if not (today <= total.game_date <= horizon):
            rejects.append(Reject(
                "kalshi", mk.get("ticker", "?"),
                f"game_date {total.game_date} outside [{today} .. {horizon}]"))
            continue
        kalshi_totals.append(total)

    if polymarket_totals is None:
        raw_entries = polymarket_client.list_mlb_totals(fetch_prices=False)
        pm_candidates, poly_rejects = polymarket_price_filter.filter_and_price(
            raw_entries, normalize_polymarket_total, kalshi_totals, relevant_match_keys)
        rejects.extend(poly_rejects)
    else:
        pm_candidates = []
        for entry in polymarket_totals:
            total, rej = normalize_polymarket_total(entry)
            if rej:
                rejects.append(rej)
            else:
                pm_candidates.append(total)

    pm_totals = []
    for total in pm_candidates:
        if not (today <= total.game_date <= horizon):
            rejects.append(Reject(
                VENUE_PM, total.event_ref,
                f"game_date {total.game_date} outside [{today} .. {horizon}]"))
            continue
        pm_totals.append(total)

    return TotalsIngestResult(kalshi=kalshi_totals, polymarket=pm_totals,
                              rejects=rejects)


def ingest_spreads(kalshi_markets: list | None = None,
                   polymarket_spreads: list | None = None, *,
                   today: date | None = None,
                   max_days_ahead: int | None = None,
                   relevant_match_keys: set | None = None) -> SpreadsIngestResult:
    """
    Same shape as ingest()/ingest_totals(), for the spread (run line) market
    family. A SEPARATE function, same convention - pass fixtures explicitly
    in tests. `relevant_match_keys`: see ingest()'s docstring - like NFL/
    CFB's own ingest_spreads(), the +EV wrapper (bot/ev_registry.py)
    deliberately does NOT thread sharp match_keys through here (Kalshi's
    run-line ladder is unsigned "wins by more than N", sharp's own spread
    match_keys use the signed-line convention - passing them in here would
    silently fail to overlap Polymarket's own match_key convention, which
    matches raw Kalshi's). Kalshi-only filtering still applies.
    """
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_MLB_SPREAD_SERIES_TICKER, status="open")

    if today is None:
        today = datetime.now(_ET).date()
    if max_days_ahead is None:
        max_days_ahead = config.INGEST_MAX_GAME_DAYS_AHEAD
    horizon = today + timedelta(days=max_days_ahead)

    rejects: list = []

    kalshi_spreads = []
    for mk in kalshi_markets:
        spread, rej = normalize_kalshi_spread(mk)
        if rej:
            rejects.append(rej)
            continue
        if not (today <= spread.game_date <= horizon):
            rejects.append(Reject(
                "kalshi", mk.get("ticker", "?"),
                f"game_date {spread.game_date} outside [{today} .. {horizon}]"))
            continue
        kalshi_spreads.append(spread)

    if polymarket_spreads is None:
        raw_entries = polymarket_client.list_mlb_spreads(fetch_prices=False)
        pm_candidates, poly_rejects = polymarket_price_filter.filter_and_price(
            raw_entries, normalize_polymarket_spread, kalshi_spreads, relevant_match_keys)
        rejects.extend(poly_rejects)
    else:
        pm_candidates = []
        for entry in polymarket_spreads:
            spread, rej = normalize_polymarket_spread(entry)
            if rej:
                rejects.append(rej)
            else:
                pm_candidates.append(spread)

    pm_spreads = []
    for spread in pm_candidates:
        if not (today <= spread.game_date <= horizon):
            rejects.append(Reject(
                VENUE_PM, spread.event_ref,
                f"game_date {spread.game_date} outside [{today} .. {horizon}]"))
            continue
        pm_spreads.append(spread)

    return SpreadsIngestResult(kalshi=kalshi_spreads, polymarket=pm_spreads,
                               rejects=rejects)


def ingest_f5_winners(kalshi_markets: list | None = None,
                      polymarket_winners: list | None = None, *,
                      today: date | None = None,
                      max_days_ahead: int | None = None) -> F5WinnersIngestResult:
    """Same shape as ingest()/ingest_totals()/ingest_spreads(), for F5 winner."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_MLB_F5_SERIES_TICKER, status="open")
    if polymarket_winners is None:
        polymarket_winners = polymarket_client.list_mlb_f5_winners()

    if today is None:
        today = datetime.now(_ET).date()
    if max_days_ahead is None:
        max_days_ahead = config.INGEST_MAX_GAME_DAYS_AHEAD
    horizon = today + timedelta(days=max_days_ahead)

    rejects: list = []

    kalshi_results = []
    for mk in kalshi_markets:
        result, rej = normalize_kalshi_f5_winner(mk)
        if rej:
            rejects.append(rej)
            continue
        if not (today <= result.game_date <= horizon):
            rejects.append(Reject(
                "kalshi", mk.get("ticker", "?"),
                f"game_date {result.game_date} outside [{today} .. {horizon}]"))
            continue
        kalshi_results.append(result)

    pm_results = []
    for entry in polymarket_winners:
        result, rej = normalize_polymarket_f5_winner(entry)
        if rej:
            rejects.append(rej)
            continue
        if not (today <= result.game_date <= horizon):
            rejects.append(Reject(
                VENUE_PM, result.event_ref,
                f"game_date {result.game_date} outside [{today} .. {horizon}]"))
            continue
        pm_results.append(result)

    return F5WinnersIngestResult(kalshi=kalshi_results, polymarket=pm_results,
                                 rejects=rejects)


def ingest_f5_totals(kalshi_markets: list | None = None,
                     polymarket_totals: list | None = None, *,
                     today: date | None = None,
                     max_days_ahead: int | None = None) -> F5TotalsIngestResult:
    """Same shape as ingest_totals(), for F5 total."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_MLB_F5_TOTAL_SERIES_TICKER, status="open")
    if polymarket_totals is None:
        polymarket_totals = polymarket_client.list_mlb_f5_totals()

    if today is None:
        today = datetime.now(_ET).date()
    if max_days_ahead is None:
        max_days_ahead = config.INGEST_MAX_GAME_DAYS_AHEAD
    horizon = today + timedelta(days=max_days_ahead)

    rejects: list = []

    kalshi_totals = []
    for mk in kalshi_markets:
        total, rej = normalize_kalshi_f5_total(mk)
        if rej:
            rejects.append(rej)
            continue
        if not (today <= total.game_date <= horizon):
            rejects.append(Reject(
                "kalshi", mk.get("ticker", "?"),
                f"game_date {total.game_date} outside [{today} .. {horizon}]"))
            continue
        kalshi_totals.append(total)

    pm_totals = []
    for entry in polymarket_totals:
        total, rej = normalize_polymarket_f5_total(entry)
        if rej:
            rejects.append(rej)
            continue
        if not (today <= total.game_date <= horizon):
            rejects.append(Reject(
                VENUE_PM, total.event_ref,
                f"game_date {total.game_date} outside [{today} .. {horizon}]"))
            continue
        pm_totals.append(total)

    return F5TotalsIngestResult(kalshi=kalshi_totals, polymarket=pm_totals,
                                rejects=rejects)


def ingest_f5_spreads(kalshi_markets: list | None = None,
                      polymarket_spreads: list | None = None, *,
                      today: date | None = None,
                      max_days_ahead: int | None = None) -> F5SpreadsIngestResult:
    """Same shape as ingest_spreads(), for F5 spread."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_MLB_F5_SPREAD_SERIES_TICKER, status="open")
    if polymarket_spreads is None:
        polymarket_spreads = polymarket_client.list_mlb_f5_spreads()

    if today is None:
        today = datetime.now(_ET).date()
    if max_days_ahead is None:
        max_days_ahead = config.INGEST_MAX_GAME_DAYS_AHEAD
    horizon = today + timedelta(days=max_days_ahead)

    rejects: list = []

    kalshi_spreads = []
    for mk in kalshi_markets:
        spread, rej = normalize_kalshi_f5_spread(mk)
        if rej:
            rejects.append(rej)
            continue
        if not (today <= spread.game_date <= horizon):
            rejects.append(Reject(
                "kalshi", mk.get("ticker", "?"),
                f"game_date {spread.game_date} outside [{today} .. {horizon}]"))
            continue
        kalshi_spreads.append(spread)

    pm_spreads = []
    for entry in polymarket_spreads:
        spread, rej = normalize_polymarket_f5_spread(entry)
        if rej:
            rejects.append(rej)
            continue
        if not (today <= spread.game_date <= horizon):
            rejects.append(Reject(
                VENUE_PM, spread.event_ref,
                f"game_date {spread.game_date} outside [{today} .. {horizon}]"))
            continue
        pm_spreads.append(spread)

    return F5SpreadsIngestResult(kalshi=kalshi_spreads, polymarket=pm_spreads,
                                 rejects=rejects)


def ingest_team_totals(kalshi_markets: list | None = None,
                       polymarket_totals: list | None = None, *,
                       today: date | None = None,
                       max_days_ahead: int | None = None,
                       relevant_match_keys: set | None = None) -> TeamTotalsIngestResult:
    """Same shape as ingest_totals(), for team total (one team's own runs).
    `relevant_match_keys`: see ingest()'s docstring - team_total's match_key
    (team + date, no sign ambiguity like spread) matches sharp's own
    convention directly, so unlike ingest_spreads() this CAN be threaded
    through by the +EV wrapper."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_MLB_TEAM_TOTAL_SERIES_TICKER, status="open")

    if today is None:
        today = datetime.now(_ET).date()
    if max_days_ahead is None:
        max_days_ahead = config.INGEST_MAX_GAME_DAYS_AHEAD
    horizon = today + timedelta(days=max_days_ahead)

    rejects: list = []

    kalshi_totals = []
    for mk in kalshi_markets:
        total, rej = normalize_kalshi_team_total(mk)
        if rej:
            rejects.append(rej)
            continue
        if not (today <= total.game_date <= horizon):
            rejects.append(Reject(
                "kalshi", mk.get("ticker", "?"),
                f"game_date {total.game_date} outside [{today} .. {horizon}]"))
            continue
        kalshi_totals.append(total)

    if polymarket_totals is None:
        raw_entries = polymarket_client.list_mlb_team_totals(fetch_prices=False)
        pm_candidates, poly_rejects = polymarket_price_filter.filter_and_price(
            raw_entries, normalize_polymarket_team_total, kalshi_totals, relevant_match_keys)
        rejects.extend(poly_rejects)
    else:
        pm_candidates = []
        for entry in polymarket_totals:
            total, rej = normalize_polymarket_team_total(entry)
            if rej:
                rejects.append(rej)
            else:
                pm_candidates.append(total)

    pm_totals = []
    for total in pm_candidates:
        if not (today <= total.game_date <= horizon):
            rejects.append(Reject(
                VENUE_PM, total.event_ref,
                f"game_date {total.game_date} outside [{today} .. {horizon}]"))
            continue
        pm_totals.append(total)

    return TeamTotalsIngestResult(kalshi=kalshi_totals, polymarket=pm_totals,
                                  rejects=rejects)


def ingest_extras(kalshi_markets: list | None = None,
                  polymarket_extras: list | None = None, *,
                  today: date | None = None,
                  max_days_ahead: int | None = None) -> ExtrasIngestResult:
    """Same shape again, for extra innings."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_MLB_EXTRAS_SERIES_TICKER, status="open")
    if polymarket_extras is None:
        polymarket_extras = polymarket_client.list_mlb_extras()

    if today is None:
        today = datetime.now(_ET).date()
    if max_days_ahead is None:
        max_days_ahead = config.INGEST_MAX_GAME_DAYS_AHEAD
    horizon = today + timedelta(days=max_days_ahead)

    rejects: list = []

    kalshi_extras = []
    for mk in kalshi_markets:
        extras, rej = normalize_kalshi_extras(mk)
        if rej:
            rejects.append(rej)
            continue
        if not (today <= extras.game_date <= horizon):
            rejects.append(Reject(
                "kalshi", mk.get("ticker", "?"),
                f"game_date {extras.game_date} outside [{today} .. {horizon}]"))
            continue
        kalshi_extras.append(extras)

    pm_extras = []
    for entry in polymarket_extras:
        extras, rej = normalize_polymarket_extras(entry)
        if rej:
            rejects.append(rej)
            continue
        if not (today <= extras.game_date <= horizon):
            rejects.append(Reject(
                VENUE_PM, extras.event_ref,
                f"game_date {extras.game_date} outside [{today} .. {horizon}]"))
            continue
        pm_extras.append(extras)

    return ExtrasIngestResult(kalshi=kalshi_extras, polymarket=pm_extras,
                              rejects=rejects)


def index_by_match_key(games: list) -> dict:
    """
    Bucket games by their order-independent match key. This is a plain
    grouping for the NEXT layer (mlb_matcher) to consume — it does not
    assert that two markets in the same bucket are actually the same bet.
    That decision still needs the strict check in mlb_matcher plus a human
    look at both platforms' resolution rules.
    """
    out: dict = {}
    for game in games:
        out.setdefault(game.match_key, []).append(game)
    return out


if __name__ == "__main__":
    # Live sanity check — hits both APIs, prints a summary. Read-only.
    result = ingest()
    print(f"Kalshi games:     {len(result.kalshi)}")
    print(f"Polymarket games: {len(result.polymarket)}")
    print(f"Rejected:         {len(result.rejects)}")
    print()

    buckets = index_by_match_key(result.all_games())
    both = {k: v for k, v in buckets.items()
            if {g.venue for g in v} == {"kalshi", VENUE_PM}}
    print(f"Match keys present on BOTH venues: {len(both)}")
    for key, games in sorted(both.items()):
        line = " | ".join(
            f"{g.venue}: " + ", ".join(
                f"{code} ask={side.ask}" for code, side in g.sides.items())
            for g in games)
        print(f"  {key}")
        print(f"    {line}")

    if result.rejects:
        print("\nRejects (first 15):")
        for rej in result.rejects[:15]:
            print(f"  [{rej.venue}] {rej.ref}: {rej.reason}")
