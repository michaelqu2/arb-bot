"""
NFL ingestion + normalization layer — the NFL analogue of cfb_ingest.py,
added 2026-09-13. Same job, same discipline: pull upcoming NFL game
markets from Kalshi + Polymarket US, turn each into a canonical
Normalized* record, cross-check everything, hand anything unverifiable to
`rejects`. Does NOT pair venues - that's nfl_matcher.py.

Five market families, confirmed live to mirror CFB's exactly by name:

    Kalshi series          Polymarket US sportsMarketType
    KXNFLGAME              football_team_full_game_winner
    KXNFLSPREAD            football_team_full_game_spread
    KXNFLTOTAL             football_team_full_game_total
    KXNFLTEAMTOTAL         football_team_points_full_game_total
    KXNFLOT                football_game_overtime

Confirmed differences from CFB worth remembering (each found by checking
live data, not assumed from the CFB pattern):

  * Team names: Kalshi's rules_primary uses TWO different conventions in
    ONE sentence - "If New York G wins the NY Giants vs LA Rams Pro
    Football game..." The leading "<team> wins" clause names the team by
    bare CITY only ("Arizona", "Denver"), with a single disambiguating
    letter for the two cities fielding two teams ("New York G"/"New York
    J", "Los Angeles C"/"Los Angeles R"). The trailing "vs" clause uses
    "<code> <Mascot>" ("NY Giants", "LA Rams"). Confirmed live: the bare-
    city form is IDENTICAL to Polymarket US's own `team.safeName` field.
    `bot/nfl_teams.py` is a full hand-typed 32-team roster (NFL is small
    and stable enough for that, unlike CFB's 260+ schools) whose alias
    set covers all three conventions plus Polymarket US's `team.name`/
    `abbreviation`.

  * A genuinely new resolution wrinkle neither MLB nor CFB has: an NFL
    regular-season game CAN end in a tie. Confirmed live: BOTH venues
    settle a tie identically (moneyline pays $0.50 to each side) - the
    arb math is unaffected (0.50 + 0.50 = 1.00, same total payout as a
    normal win/loss), so ingest/matching code doesn't need to treat ties
    specially; only bot/nfl_resolution.py's template check does (verifies
    the tie-handling clause is still there, not that it changed anything
    here).

  * Total's Kalshi wording differs from CFB's: "If Detroit and Buffalo
    collectively score more than 72.5 points..." (explicit team names)
    vs CFB's generic "If the teams collectively score...". Needs its own
    regex, not a copy of CFB's.

  * Overtime's Kalshi wording differs even more, AND the shape itself is
    simpler: KXNFLOT is a SINGLE yes/no proposition per game (ticker
    suffix always "-Y", no floor_strike/strike_type at all) - confirmed
    live, matching MLB's KXMLBEXTRAS shape, NOT CFB's KXNCAAFOT ladder.
    `NormalizedOvertime` here therefore has NO `line` field, mirroring
    mlb_ingest.py's NormalizedExtras rather than cfb_ingest.py's
    NormalizedOvertime.

  * Polymarket US descriptions name teams by FULL "City Mascot" name
    ("Carolina Panthers wins by more than 16.5") consistently across
    EVERY family, including spread - unlike CFB, which mixed mascot-only
    and school-name-only conventions per family. This means spread's
    covering-team decode here resolves the description text directly via
    nfl_teams.resolve() and compares against the already-resolved slug
    away/home, with NO same-market mascot self-match trick needed. The
    pos/neg-reads-backwards gotcha itself is still present and still not
    trusted, exactly like MLB/CFB spread - only the decode mechanics are
    simpler because the name space is uniform.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from . import config, kalshi_client, polymarket_client, polymarket_price_filter
from . import pm_spread_wording
from .nfl_teams import resolve

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - zoneinfo data missing (needs `tzdata` on Windows)
    _ET = timezone(timedelta(hours=-4))

VENUE_PM = "polymarket_us"
SPORT = "nfl"


# --------------------------------------------------------------------------
# canonical records
# --------------------------------------------------------------------------

@dataclass
class GameSide:
    team: str
    ref: str
    bid: float | None
    ask: float | None
    price_source: str
    ask_size: float | None = None
    kalshi_side: str = "yes"  # "yes" or "no" - which real Kalshi side this ask/ref trades


@dataclass
class NormalizedGame:
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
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

    def all_games(self) -> list:
        return self.kalshi + self.polymarket


@dataclass
class TotalSide:
    side: str
    ref: str
    bid: float | None
    ask: float | None
    price_source: str
    ask_size: float | None = None
    kalshi_side: str = "yes"  # "yes" or "no" - which real Kalshi side this ask/ref trades


@dataclass
class NormalizedTotal:
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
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


@dataclass
class TotalsIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_totals(self) -> list:
        return self.kalshi + self.polymarket


@dataclass
class SpreadSide:
    side: str
    ref: str
    bid: float | None
    ask: float | None
    price_source: str
    ask_size: float | None = None
    kalshi_side: str = "yes"  # "yes" or "no" - which real Kalshi side this ask/ref trades


@dataclass
class NormalizedSpread:
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
    team: str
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
    cover_is_long: bool | None = None  # Polymarket US only; None on Kalshi

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values())


@dataclass
class SpreadsIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_spreads(self) -> list:
        return self.kalshi + self.polymarket


@dataclass
class NormalizedTeamTotal:
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
    team: str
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


@dataclass
class TeamTotalsIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_team_totals(self) -> list:
        return self.kalshi + self.polymarket


@dataclass
class NormalizedOvertime:
    """Does this game go to overtime? A single yes/no proposition, no
    line dimension at all - mirrors mlb_ingest.py's NormalizedExtras, NOT
    cfb_ingest.py's NormalizedOvertime (which has a ladder line)."""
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
            s.ask is not None for s in self.sides.values())


@dataclass
class OvertimeIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_overtimes(self) -> list:
        return self.kalshi + self.polymarket


# --------------------------------------------------------------------------
# 1st Half — a fourth NFL market WINDOW (the NFL analogue of MLB's F5),
# added 2026-09-13. Three families, each its own dataclass and match_key
# namespace (never shared with the full-game classes above), matching
# every other window addition in this codebase (mlb_ingest.py's F5,
# cfb_ingest.py has none yet). See bot/config.py and
# bot/polymarket_client.py for the series/type discovery notes; there is
# deliberately NO 1st-half combined total here - Kalshi's KXNFL1HTOTAL
# has no Polymarket US counterpart (see NFL_1H_TEAM_TOTAL_TYPE's
# docstring), so it's left unmatched rather than guessed at.
#
# 1st half winner is a THREE-outcome proposition per game (away/home/tie)
# - confirmed live via KXNFL1H (three tickers per event, team suffixes
# plus "-TIE") and Polymarket US (three markets per event, slugs suffixed
# "-winner-1h-<team>" and "-winner-1h-draw") - same shape as MLB's F5
# winner, for the same underlying reason: a half can end level far more
# often than a full game can. `outcome` is a canonical team code or the
# literal string TIE.
# --------------------------------------------------------------------------

FIRST_HALF_TIE = "TIE"


@dataclass
class NormalizedFirstHalfWinner:
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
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
            s.ask is not None for s in self.sides.values())


@dataclass
class FirstHalfWinnersIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_first_half_winners(self) -> list:
        return self.kalshi + self.polymarket


@dataclass
class NormalizedFirstHalfSpread:
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
    team: str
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
    cover_is_long: bool | None = None  # Polymarket US only; None on Kalshi

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values())


@dataclass
class FirstHalfSpreadsIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_first_half_spreads(self) -> list:
        return self.kalshi + self.polymarket


@dataclass
class NormalizedFirstHalfTotal:
    """Combined-game 1st-half total (Over/Under). Added after discovering
    the original 1st-half build had wrongly concluded Kalshi's combined
    KXNFL1HTOTAL had no Polymarket US counterpart - re-checking live data
    with more games populated showed `football_game_first_half_total` IS
    the genuine combined-total type (distinct from the team-scoped
    `football_team_first_half_total` already wired) - see
    NFL_1H_TOTAL_TYPE's docstring in bot/polymarket_client.py."""
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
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


@dataclass
class FirstHalfTotalsIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_first_half_totals(self) -> list:
        return self.kalshi + self.polymarket


@dataclass
class NormalizedFirstHalfTeamTotal:
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
    team: str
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


@dataclass
class FirstHalfTeamTotalsIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_first_half_team_totals(self) -> list:
        return self.kalshi + self.polymarket


# --------------------------------------------------------------------------
# parsing helpers
# --------------------------------------------------------------------------

_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}
_TICKER_MONTHS = {k.upper(): v for k, v in _MONTHS.items()}

# --- Kalshi ticker date cross-check --------------------------------------
# NFL event tickers are the same simple shape as CFB's - YYMONDD + the
# concatenated team blob, no MLB-style extra digit group - confirmed live.
_KALSHI_EVENT_RE = re.compile(
    r"^KXNFL[A-Z0-9]*-(\d{2})([A-Z]{3})(\d{2})([A-Z0-9]{4,20})$")
_KALSHI_GAME_MARKET_RE = re.compile(
    r"^KXNFLGAME-(\d{2})([A-Z]{3})(\d{2})([A-Z0-9]{4,20})-([A-Z0-9]{2,10})$")

_KALSHI_GAME_RULES_RE = re.compile(
    r"If (?P<yes>.+?) wins the (?P<away>.+?) vs (?P<home>.+?) "
    r"(?:Pro Football|professional football) game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
# NFL's own wording, NOT CFB's "If the teams collectively score..." -
# confirmed live 2026-09-13. KNOWN, ACCEPTED LIMITATION also confirmed
# live: Kalshi's total vs-clause sometimes drops the disambiguating
# letter for the two ambiguous cities ("Dallas vs New York" instead of
# "...New York G") even though the SAME real game's team_total/spread
# markets keep it. A bare "New York"/"Los Angeles" is genuinely
# ambiguous (Giants/Jets, Rams/Chargers) and correctly fails to resolve
# via nfl_teams - this rejects that one market rather than guessing,
# which is the safe outcome, not a bug to route around.
_KALSHI_TOTAL_RULES_RE = re.compile(
    r"If .+? and .+? collectively score more than (?P<line>\d+(?:\.5)?) "
    r"points in the (?P<away>.+?) vs (?P<home>.+?) Pro Football game "
    r"originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_KALSHI_SPREAD_RULES_RE = re.compile(
    r"If (?P<team>.+?) wins by more than (?P<line>\d+(?:\.5)?) points in "
    r"the (?P<away>.+?) vs (?P<home>.+?) Pro Football game originally "
    r"scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_KALSHI_TEAM_TOTAL_RULES_RE = re.compile(
    r"If (?P<team>.+?) scores over (?P<line>\d+(?:\.5)?) points in the "
    r"(?P<away>.+?) vs (?P<home>.+?) Pro Football game originally "
    r"scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
# NFL overtime is a simple yes/no, worded entirely differently from CFB's
# ladder ("at least N periods played") - confirmed live.
_KALSHI_OT_RULES_RE = re.compile(
    r"If the (?P<away>.+?) vs (?P<home>.+?) Pro Football game originally "
    r"scheduled for (?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), "
    r"(?P<year>\d{4}) goes to overtime"
)

# --- 1st Half patterns ---------------------------------------------------
# Kalshi's "yes" clause uses bare city ("Kansas City") for a team outcome,
# or the literal "neither team" for the tie market - confirmed live,
# same bare-city convention as the full-game moneyline's "yes" clause.
_KALSHI_1H_WINNER_RULES_RE = re.compile(
    r"If (?P<yes>.+?) wins the 1st Half of the (?P<away>.+?) vs "
    r"(?P<home>.+?) Pro Football game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_KALSHI_1H_SPREAD_RULES_RE = re.compile(
    r"If (?P<team>.+?) wins by more than (?P<line>\d+(?:\.5)?) points in "
    r"the 1st half of the (?P<away>.+?) vs (?P<home>.+?) Pro Football "
    r"game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_KALSHI_1H_TEAM_TOTAL_RULES_RE = re.compile(
    r"If (?P<team>.+?) scores over (?P<line>\d+(?:\.5)?) points in the "
    r"1st half of the (?P<away>.+?) vs (?P<home>.+?) Pro Football game "
    r"originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
# Combined 1st-half total (Kalshi KXNFL1HTOTAL) - added after the original
# 1st-half build wrongly concluded this had no Polymarket US counterpart.
_KALSHI_1H_TOTAL_RULES_RE = re.compile(
    r"If .+? and .+? collectively score more than (?P<line>\d+(?:\.5)?) "
    r"points in the 1st half of the (?P<away>.+?) vs (?P<home>.+?) Pro "
    r"Football game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)

# Polymarket US 1st-half slugs: confirmed live to insert "1h" into the
# same slug shapes the full-game families use.
_PM_1H_WINNER_SLUG_RE = re.compile(
    r"^atc-nfl-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-winner-1h-"
    r"([a-z0-9]+|draw)$")
_PM_1H_SPREAD_SLUG_RE = re.compile(
    r"^asc-nfl-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-1h-(pos|neg)-.+$")
_PM_1H_TEAM_TOTAL_SLUG_RE = re.compile(
    r"^tsc-nfl-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-tt1h-[a-z0-9]+-.+$")
# Combined 1st-half total slug: "tsc-nfl-<away>-<home>-<date>-1h-<line>" -
# distinct from team total's "tt1h" segment (never collides with it).
_PM_1H_TOTAL_SLUG_RE = re.compile(
    r"^tsc-nfl-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-1h-.+$")

# The winner description is generic/shared across all three sibling
# markets (team/team/draw) - confirmed live, unlike MLB's F5 winner whose
# description names the specific outcome. It is used here only to
# cross-check the date and confirm the tie-handling clause is present;
# WHICH outcome a given market is about comes from the slug suffix,
# cross-checked against the physical marketSide's own team tag (both
# team-outcome markets carry that team on BOTH sides; the draw market
# carries no team tag on either side, confirmed live) - never trusted
# from one signal alone.
# 2026-10-09: reworded live to "settle to the team that scores more
# points in the first half of the <A> vs <B> professional football game".
_PM_1H_WINNER_DESC_RE = re.compile(
    r"settle to the team that scores more points in the first half of the "
    r".+? vs .+? professional "
    r"football game scheduled for "
    r"(?P<month>[A-Za-z]{3})[A-Za-z]*\.? (?P<day>\d{1,2}), (?P<year>\d{4})",
    re.I,
)
_PM_1H_SPREAD_DESC_RE = re.compile(
    r"settle to Yes if (?P<team>.+?) outscores .+? by more than "
    r"(?P<line>\d+(?:\.5)?) points in the first half of the .+? vs .+? "
    r"professional football game scheduled for "
    r"(?P<month>[A-Za-z]{3})[A-Za-z]*\.? (?P<day>\d{1,2}), (?P<year>\d{4})",
    re.I,
)
# 2026-10-09: reworded live to "Team 1st Half Point Total settles Over if
# <TEAM> scores more than <L> points in the first half of the ..." (long
# side = Over, unchanged).
_PM_1H_TEAM_TOTAL_DESC_RE = re.compile(
    r"Team 1st Half Point Total settles Over if (?P<team>.+?) scores more "
    r"than (?P<line>\d+(?:\.5)?) "
    r"points in the first half of the .+? vs .+? professional football "
    r"game scheduled for "
    r"(?P<month>[A-Za-z]{3})[A-Za-z]*\.? (?P<day>\d{1,2}), (?P<year>\d{4})",
    re.I,
)
_PM_1H_TOTAL_DESC_RE = re.compile(
    r"settle to Yes if .+? and .+? combine for over "
    r"(?P<line>\d+(?:\.5)?) points in the first half of the .+? vs .+? "
    r"professional football game scheduled for "
    r"(?P<month>[A-Za-z]{3})[A-Za-z]*\.? (?P<day>\d{1,2}), (?P<year>\d{4})",
    re.I,
)

# --- Polymarket US slug / description patterns ---------------------------
_PM_SLUG_RE = re.compile(r"^nfl-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})$")
_PM_SPREAD_SLUG_RE = re.compile(
    r"^asc-nfl-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-(pos|neg)-.+$")
_PM_TOTAL_SLUG_RE = re.compile(
    r"^tsc-nfl-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-total-.+$")
_PM_TEAM_TOTAL_SLUG_RE = re.compile(
    r"^tsc-nfl-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-tt-[a-z0-9]+-.+$")
_PM_OT_SLUG_RE = re.compile(
    r"^astatc-nfl-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-ot-.+$")

# Descriptions use "Sep 13, 2026" (month name), matching CFB not MLB's ISO.
# Team names in the description are the FULL "City Mascot" form
# consistently across every family - confirmed live, unlike CFB's mixed
# mascot/school-name split - so no same-market self-match decode is
# needed here; nfl_teams.resolve() handles the parsed text directly.
_PM_SPREAD_DESC_RE = re.compile(
    r"settle to Yes if (?P<team>.+?) wins by more than "
    r"(?P<line>\d+(?:\.5)?) in the .+? vs .+? professional football "
    r"game scheduled for "
    r"(?P<month>[A-Za-z]{3})[A-Za-z]*\.? (?P<day>\d{1,2}), (?P<year>\d{4})",
    re.I,
)
_PM_TOTAL_DESC_RE = re.compile(
    r"settle to Yes if .+? and .+? combine for over "
    r"(?P<line>\d+(?:\.5)?) points in the .+? vs .+? professional "
    r"football game scheduled for "
    r"(?P<month>[A-Za-z]{3})[A-Za-z]*\.? (?P<day>\d{1,2}), (?P<year>\d{4})",
    re.I,
)
# 2026-10-09: reworded live to "Team Point Total settles Over if <TEAM>
# scores more than <L> points in the full game of the ..." (long = Over).
_PM_TEAM_TOTAL_DESC_RE = re.compile(
    # 2026-10-24: reworded again to "settle to Yes if <TEAM> scores over <L>
    # points in the <A> vs <B> professional football game" (long = Over still).
    r"(?:Team Point Total settles Over|settles? (?:to )?Yes) if (?P<team>.+?) "
    r"scores (?:more than|over) (?P<line>\d+(?:\.5)?) "
    r"points in the (?:full game of the )?.+? vs .+? professional football game scheduled for "
    r"(?P<month>[A-Za-z]{3})[A-Za-z]*\.? (?P<day>\d{1,2}), (?P<year>\d{4})",
    re.I,
)
# 2026-10-09: "settle to Yes" became "This market settles Yes" live.
_PM_OT_DESC_RE = re.compile(
    r"settles? (?:to )?Yes if overtime is played in .+? vs .+? professional "
    r"football game scheduled for "
    r"(?P<month>[A-Za-z]{3})[A-Za-z]*\.? (?P<day>\d{1,2}), (?P<year>\d{4})",
    re.I,
)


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


def _match_key(game_date: date, a: str, b: str) -> str:
    lo, hi = sorted((a, b))
    return f"nflgame|{game_date.isoformat()}|{lo}-{hi}"


def _game_key(game_date: date, away: str, home: str) -> str:
    return f"nflgame|{game_date.isoformat()}|{away}@{home}"


def _total_match_key(game_date: date, a: str, b: str, line: float) -> str:
    lo, hi = sorted((a, b))
    return f"nfltotal|{game_date.isoformat()}|{lo}-{hi}|{line}"


def _total_game_key(game_date: date, away: str, home: str, line: float) -> str:
    return f"nfltotal|{game_date.isoformat()}|{away}@{home}|{line}"


def _spread_match_key(game_date: date, team: str, line: float) -> str:
    return f"nflspread|{game_date.isoformat()}|{team}|{line}"


def _spread_game_key(game_date: date, away: str, home: str, team: str,
                     line: float) -> str:
    return f"nflspread|{game_date.isoformat()}|{away}@{home}|{team}|{line}"


def _teamtotal_match_key(game_date: date, team: str, line: float) -> str:
    return f"nflteamtotal|{game_date.isoformat()}|{team}|{line}"


def _teamtotal_game_key(game_date: date, away: str, home: str, team: str,
                        line: float) -> str:
    return f"nflteamtotal|{game_date.isoformat()}|{away}@{home}|{team}|{line}"


def _ot_match_key(game_date: date, a: str, b: str) -> str:
    lo, hi = sorted((a, b))
    return f"nflot|{game_date.isoformat()}|{lo}-{hi}"


def _ot_game_key(game_date: date, away: str, home: str) -> str:
    return f"nflot|{game_date.isoformat()}|{away}@{home}"


def _1h_win_match_key(game_date: date, a: str, b: str, outcome: str) -> str:
    lo, hi = sorted((a, b))
    return f"nfl1hwin|{game_date.isoformat()}|{lo}-{hi}|{outcome}"


def _1h_win_game_key(game_date: date, away: str, home: str, outcome: str) -> str:
    return f"nfl1hwin|{game_date.isoformat()}|{away}@{home}|{outcome}"


def _1h_spread_match_key(game_date: date, team: str, line: float) -> str:
    return f"nfl1hspread|{game_date.isoformat()}|{team}|{line}"


def _1h_spread_game_key(game_date: date, away: str, home: str, team: str,
                        line: float) -> str:
    return f"nfl1hspread|{game_date.isoformat()}|{away}@{home}|{team}|{line}"


def _1h_total_match_key(game_date: date, a: str, b: str, line: float) -> str:
    lo, hi = sorted((a, b))
    return f"nfl1htotal|{game_date.isoformat()}|{lo}-{hi}|{line}"


def _1h_total_game_key(game_date: date, away: str, home: str, line: float) -> str:
    return f"nfl1htotal|{game_date.isoformat()}|{away}@{home}|{line}"


def _1h_teamtotal_match_key(game_date: date, team: str, line: float) -> str:
    return f"nfl1hteamtotal|{game_date.isoformat()}|{team}|{line}"


def _1h_teamtotal_game_key(game_date: date, away: str, home: str, team: str,
                           line: float) -> str:
    return f"nfl1hteamtotal|{game_date.isoformat()}|{away}@{home}|{team}|{line}"


def _parse_kalshi_game_rules(text: str) -> dict | None:
    m = _KALSHI_GAME_RULES_RE.search(text or "")
    if not m:
        return None
    month = _TICKER_MONTHS.get(m.group("month").upper()[:3])
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"yes": m.group("yes"), "away": m.group("away"),
            "home": m.group("home"), "date": d}


def _parse_kalshi_total_rules(text: str) -> dict | None:
    m = _KALSHI_TOTAL_RULES_RE.search(text or "")
    if not m:
        return None
    month = _TICKER_MONTHS.get(m.group("month").upper()[:3])
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"line": float(m.group("line")), "away": m.group("away"),
            "home": m.group("home"), "date": d}


def _parse_kalshi_spread_rules(text: str) -> dict | None:
    m = _KALSHI_SPREAD_RULES_RE.search(text or "")
    if not m:
        return None
    month = _TICKER_MONTHS.get(m.group("month").upper()[:3])
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"team": m.group("team"), "line": float(m.group("line")),
            "away": m.group("away"), "home": m.group("home"), "date": d}


def _parse_polymarket_spread_description(text: str) -> dict | None:
    m = _PM_SPREAD_DESC_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m.group("month")[:3].title())
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"team": m.group("team"), "line": float(m.group("line")), "date": d}


def _parse_kalshi_team_total_rules(text: str) -> dict | None:
    m = _KALSHI_TEAM_TOTAL_RULES_RE.search(text or "")
    if not m:
        return None
    month = _TICKER_MONTHS.get(m.group("month").upper()[:3])
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"team": m.group("team"), "line": float(m.group("line")),
            "away": m.group("away"), "home": m.group("home"), "date": d}


def _parse_polymarket_team_total_description(text: str) -> dict | None:
    m = _PM_TEAM_TOTAL_DESC_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m.group("month")[:3].title())
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"team": m.group("team"), "line": float(m.group("line")), "date": d}


def _parse_polymarket_total_description(text: str) -> dict | None:
    m = _PM_TOTAL_DESC_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m.group("month")[:3].title())
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"line": float(m.group("line")), "date": d}


def _parse_kalshi_ot_rules(text: str) -> dict | None:
    m = _KALSHI_OT_RULES_RE.search(text or "")
    if not m:
        return None
    month = _TICKER_MONTHS.get(m.group("month").upper()[:3])
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"away": m.group("away"), "home": m.group("home"), "date": d}


def _parse_polymarket_ot_description(text: str) -> dict | None:
    m = _PM_OT_DESC_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m.group("month")[:3].title())
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"date": d}


def _parse_kalshi_1h_winner_rules(text: str) -> dict | None:
    m = _KALSHI_1H_WINNER_RULES_RE.search(text or "")
    if not m:
        return None
    month = _TICKER_MONTHS.get(m.group("month").upper()[:3])
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"yes": m.group("yes"), "away": m.group("away"),
            "home": m.group("home"), "date": d}


def _parse_kalshi_1h_spread_rules(text: str) -> dict | None:
    m = _KALSHI_1H_SPREAD_RULES_RE.search(text or "")
    if not m:
        return None
    month = _TICKER_MONTHS.get(m.group("month").upper()[:3])
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"team": m.group("team"), "line": float(m.group("line")),
            "away": m.group("away"), "home": m.group("home"), "date": d}


def _parse_kalshi_1h_team_total_rules(text: str) -> dict | None:
    m = _KALSHI_1H_TEAM_TOTAL_RULES_RE.search(text or "")
    if not m:
        return None
    month = _TICKER_MONTHS.get(m.group("month").upper()[:3])
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"team": m.group("team"), "line": float(m.group("line")),
            "away": m.group("away"), "home": m.group("home"), "date": d}


def _parse_kalshi_1h_total_rules(text: str) -> dict | None:
    m = _KALSHI_1H_TOTAL_RULES_RE.search(text or "")
    if not m:
        return None
    month = _TICKER_MONTHS.get(m.group("month").upper()[:3])
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"line": float(m.group("line")), "away": m.group("away"),
            "home": m.group("home"), "date": d}


def _parse_polymarket_1h_total_description(text: str) -> dict | None:
    m = _PM_1H_TOTAL_DESC_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m.group("month")[:3].title())
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"line": float(m.group("line")), "date": d}


def _parse_polymarket_1h_winner_description(text: str) -> dict | None:
    m = _PM_1H_WINNER_DESC_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m.group("month")[:3].title())
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"date": d}


def _parse_polymarket_1h_spread_description(text: str) -> dict | None:
    m = _PM_1H_SPREAD_DESC_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m.group("month")[:3].title())
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"team": m.group("team"), "line": float(m.group("line")), "date": d}


def _parse_polymarket_1h_team_total_description(text: str) -> dict | None:
    m = _PM_1H_TEAM_TOTAL_DESC_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m.group("month")[:3].title())
    if not month:
        return None
    try:
        d = date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None
    return {"team": m.group("team"), "line": float(m.group("line")), "date": d}


def _kalshi_ticker_date(event_ticker: str) -> tuple[date | None, str | None]:
    m = _KALSHI_EVENT_RE.match(event_ticker or "")
    if not m:
        return None, None
    yy, mon, dd, blob = m.groups()
    month = _TICKER_MONTHS.get(mon)
    if not month:
        return None, blob
    try:
        return date(2000 + int(yy), month, int(dd)), blob
    except ValueError:
        return None, blob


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


def _event_team_names(event: dict, slug_away_abbr: str,
                      slug_home_abbr: str) -> tuple[str | None, str | None]:
    """Bridge Polymarket US's slug abbreviations to canonical team codes
    via the EVENT's own `teams` list (carries both `abbreviation` and
    `safeName`) - needed for total/overtime, whose physical marketSides
    carry no team tag at all, and team_total, whose two sides carry the
    SAME team tag (not a complementary away/home pair). Same bridge as
    cfb_ingest.py's identically-named helper, same reason."""
    by_abbr = {(t.get("abbreviation") or "").lower(): t.get("safeName")
              for t in (event.get("teams") or [])}
    away = resolve(by_abbr.get(slug_away_abbr))
    home = resolve(by_abbr.get(slug_home_abbr))
    return away, home


def _pm_side_team(side: dict) -> str | None:
    """Resolve a marketSide to a canonical team via its team.name (full
    "City Mascot") - confirmed live to always resolve cleanly here,
    unlike CFB where the mascot/school-name split needed care."""
    team = side.get("team") or {}
    return (resolve(team.get("name")) or resolve(team.get("safeName"))
           or resolve(side.get("description")))


# --------------------------------------------------------------------------
# normalization: moneyline (game winner)
# --------------------------------------------------------------------------

def normalize_kalshi_event(markets: list) -> tuple:
    """markets: raw KXNFLGAME market dicts sharing one event_ticker
    (normally 2). Returns (NormalizedGame, None) or (None, Reject)."""
    event_ref = (markets[0].get("event_ticker") or "?") if markets else "?"

    parsed = []
    for mk in markets:
        rules = _parse_kalshi_game_rules(mk.get("rules_primary", ""))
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

    ticker_date, blob = _kalshi_ticker_date(event_ref)
    if ticker_date is not None and ticker_date != game_date:
        return None, Reject(
            "kalshi", event_ref,
            f"ticker date {ticker_date} != rules_primary date {game_date}")

    # cross-check: concatenated ticker team blob vs per-market suffixes -
    # purely structural (raw-code string comparison), same as cfb_ingest.py.
    suffixes = {}
    for mk, _rules, _a, _h, yes in parsed:
        mm = _KALSHI_GAME_MARKET_RE.match(mk.get("ticker", ""))
        if mm:
            suffixes[yes] = mm.group(5).upper()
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
        venue="kalshi", sport=SPORT, game_date=game_date, away=away, home=home,
        event_ref=event_ref, sides=sides,
        match_key=_match_key(game_date, away, home),
        game_key=_game_key(game_date, away, home),
        scheduled_text=scheduled_text,
        # start_utc intentionally None: Kalshi's own market object has no
        # reliable real kickoff timestamp - `occurrence_datetime` was
        # tried (2026-09-15) and DISPROVEN live, not just left unused:
        # confirmed against SportsGameOdds' own status.startsAt AND
        # Polymarket US's real startTime for the same real games that
        # Kalshi's occurrence_datetime is consistently ~3 hours LATER
        # than actual kickoff (verified across primetime AND 1pm-ET-slot
        # games, so not a one-off or a DST/timezone artifact - looks more
        # like an approximate resolution/settlement-target time). Live
        # detection for Kalshi-venue matches instead uses
        # bot/ev_liveness.py's sharp-record-status signal (SportsGameOdds'
        # own event.status.live field - confirmed live to be reliable),
        # which doesn't need this field at all. See that module's
        # docstring for the full incident writeup.
        start_utc=None, flags=flags, raw={"markets": markets},
    )
    return game, None


def normalize_polymarket_game(enriched: dict) -> tuple:
    """enriched: one {"event", "moneyline", "bbo"} dict from
    polymarket_client.list_nfl_games(). Returns (NormalizedGame, None) or
    (None, Reject)."""
    event = enriched.get("event", {})
    market = enriched.get("moneyline", {})
    bbo = enriched.get("bbo") or {}
    ref = market.get("slug") or event.get("slug", "?")

    slug_match = _PM_SLUG_RE.match(event.get("slug", ""))
    if not slug_match:
        return None, Reject(VENUE_PM, ref,
                            f"event slug is not a game slug: {event.get('slug')!r}")
    slug_away_abbr, slug_home_abbr, yr, mo, dy = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, "unparseable date in event slug")

    if market.get("sportsMarketType") != polymarket_client.NFL_MONEYLINE_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a full-game winner market: "
                            f"{market.get('sportsMarketType')!r}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    away = _pm_side_team(sides_by_long[True])
    home = _pm_side_team(sides_by_long[False])
    if not (away and home):
        return None, Reject(VENUE_PM, ref,
                            f"unresolved team(s): long={sides_by_long[True].get('description')!r} "
                            f"short={sides_by_long[False].get('description')!r}")
    if away == home:
        return None, Reject(VENUE_PM, ref, f"away == home ({away})")

    long_abbr = ((sides_by_long[True].get("team") or {}).get("abbreviation") or "").lower()
    short_abbr = ((sides_by_long[False].get("team") or {}).get("abbreviation") or "").lower()
    if not long_abbr or not short_abbr or \
            {slug_away_abbr, slug_home_abbr} != {long_abbr, short_abbr}:
        return None, Reject(
            VENUE_PM, ref,
            f"slug abbreviations {slug_away_abbr}/{slug_home_abbr} disagree "
            f"with market side abbreviations {long_abbr}/{short_abbr}")

    flags: list = []
    if slug_away_abbr != long_abbr:
        flags.append(f"slug lists {slug_away_abbr} first but the long side "
                     f"is {away} - using the long side as away")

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
    away_bid = _money(bbo.get("bestBid"))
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
        venue=VENUE_PM, sport=SPORT, game_date=game_date, away=away, home=home,
        event_ref=ref, sides=sides,
        match_key=_match_key(game_date, away, home),
        game_key=_game_key(game_date, away, home),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "moneyline": market, "bbo": bbo},
    )
    return game, None


# --------------------------------------------------------------------------
# normalization: total (combined points)
# --------------------------------------------------------------------------

def normalize_kalshi_total(mk: dict) -> tuple:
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
                           price_source="kalshi_top_of_book", kalshi_side="no"),
    }

    total = NormalizedTotal(
        venue="kalshi", sport=SPORT, game_date=rules["date"], away=away,
        home=home, line=line, event_ref=ticker, sides=sides,
        match_key=_total_match_key(rules["date"], away, home, line),
        game_key=_total_game_key(rules["date"], away, home, line),
        # start_utc intentionally None - see normalize_kalshi_event()'s
        # comment on this same field, same reasoning applies here.
        flags=flags, raw={"market": mk},
    )
    return total, None


def normalize_polymarket_total(entry: dict) -> tuple:
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.NFL_TOTAL_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a full-game total market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_TOTAL_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected total slug shape: {ref!r}")
    slug_away_abbr, slug_home_abbr, yr, mo, dy = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long (Over) and one short "
                            "(Under) marketSide")

    line = _num(market.get("line"))
    if line is None:
        return None, Reject(VENUE_PM, ref, "market has no `line` field")

    desc = market.get("description") or ""
    parsed = _parse_polymarket_total_description(desc)
    if not parsed:
        return None, Reject(VENUE_PM, ref,
                            "description did not match expected total wording")
    if abs(parsed["line"] - line) > 1e-9:
        return None, Reject(
            VENUE_PM, ref,
            f"description line {parsed['line']} != market line {line}")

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

    away, home = _event_team_names(event, slug_away_abbr, slug_home_abbr)
    if not (away and home):
        return None, Reject(
            VENUE_PM, ref,
            f"unresolved team(s) via event.teams for abbreviations "
            f"{slug_away_abbr!r}/{slug_home_abbr!r}")
    if away == home:
        return None, Reject(VENUE_PM, ref, f"away == home ({away})")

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
    total = NormalizedTotal(
        venue=VENUE_PM, sport=SPORT, game_date=game_date, away=away, home=home,
        line=line, event_ref=ref, sides=sides,
        match_key=_total_match_key(game_date, away, home, line),
        game_key=_total_game_key(game_date, away, home, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return total, None


# --------------------------------------------------------------------------
# normalization: spread (points line)
# --------------------------------------------------------------------------

def normalize_kalshi_spread(mk: dict) -> tuple:
    """Kalshi names the covering team directly in rules_primary - no
    pos/neg decoding needed on this side (that's Polymarket US-only)."""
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
                            f"plain points line, refusing to guess the shape")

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
                               price_source="kalshi_top_of_book", kalshi_side="no"),
    }

    spread = NormalizedSpread(
        venue="kalshi", sport=SPORT, game_date=rules["date"], away=away,
        home=home, team=team, line=line, event_ref=ticker, sides=sides,
        match_key=_spread_match_key(rules["date"], team, line),
        game_key=_spread_game_key(rules["date"], away, home, team, line),
        # start_utc intentionally None - see normalize_kalshi_event()'s
        # comment on this same field, same reasoning applies here.
        flags=flags, raw={"market": mk},
    )
    return spread, None


def normalize_polymarket_spread(entry: dict) -> tuple:
    """
    Same pos/neg-reads-backwards gotcha as MLB/CFB spread - the slug's
    anchor team + sign is NOT trusted. Simpler decode than CFB's, though:
    the description names the covering team by FULL "City Mascot" name
    consistently (confirmed live), so it resolves directly via
    nfl_teams.resolve() and compares against the already-resolved slug
    away/home - no same-market mascot self-match trick needed.
    """
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.NFL_SPREAD_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a full-game spread market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_SPREAD_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected spread slug shape: {ref!r}")
    slug_away_abbr, slug_home_abbr, yr, mo, dy, _sign = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    slug_away = _pm_side_team(sides_by_long[True])
    slug_home = _pm_side_team(sides_by_long[False])
    if not (slug_away and slug_home):
        return None, Reject(VENUE_PM, ref,
                            "unresolved team on a physical marketSide")
    if slug_away == slug_home:
        return None, Reject(VENUE_PM, ref, f"away == home ({slug_away})")

    long_abbr = ((sides_by_long[True].get("team") or {}).get("abbreviation") or "").lower()
    short_abbr = ((sides_by_long[False].get("team") or {}).get("abbreviation") or "").lower()
    if not long_abbr or not short_abbr or \
            {slug_away_abbr, slug_home_abbr} != {long_abbr, short_abbr}:
        return None, Reject(
            VENUE_PM, ref,
            f"slug abbreviations {slug_away_abbr}/{slug_home_abbr} disagree "
            f"with market side abbreviations {long_abbr}/{short_abbr}")

    # Which team must cover - decoded from the "covers a +/-L point spread"
    # wording (2026-10-09) AND cross-checked against each physical side's
    # own signed line; see bot/pm_spread_wording.py.
    info, why = pm_spread_wording.decode(
        market, "point", scope=r" in the (?!first|second|third|fourth)",
        same_team=lambda subj, side: resolve(subj) is not None
        and resolve(subj) == _pm_side_team(side))
    if info is None:
        return None, Reject(VENUE_PM, ref, why)
    parsed = {"line": info["line"], "date": info["date"]}
    cover_is_long = info["cover_is_long"]
    team = slug_away if cover_is_long else slug_home

    line = parsed["line"]
    struct_line = _num(market.get("line"))
    if struct_line is not None and abs(abs(struct_line) - line) > 1e-9:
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
    spread = NormalizedSpread(
        venue=VENUE_PM, sport=SPORT, game_date=game_date, away=slug_away,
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
# normalization: team total (one team's own points)
# --------------------------------------------------------------------------

def normalize_kalshi_team_total(mk: dict) -> tuple:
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
            "kalshi", ticker, f"team {team} is neither side ({away}/{home})")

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
                         price_source="kalshi_top_of_book", kalshi_side="no"),
    }

    total = NormalizedTeamTotal(
        venue="kalshi", sport=SPORT, game_date=rules["date"], away=away,
        home=home, team=team, line=line, event_ref=ticker, sides=sides,
        match_key=_teamtotal_match_key(rules["date"], team, line),
        game_key=_teamtotal_game_key(rules["date"], away, home, team, line),
        flags=flags, raw={"market": mk},
    )
    return total, None


def normalize_polymarket_team_total(entry: dict) -> tuple:
    """`long` is always the "Yes"/Over outcome (confirmed live - both
    physical marketSides carry the same team tag), same as MLB/CFB team
    total. The description names the team by full "City Mascot" too,
    same convention as spread."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.NFL_TEAM_TOTAL_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a team total market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_TEAM_TOTAL_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected team total slug shape: {ref!r}")
    slug_away_abbr, slug_home_abbr, yr, mo, dy = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    slug_away, slug_home = _event_team_names(event, slug_away_abbr, slug_home_abbr)
    if not (slug_away and slug_home):
        return None, Reject(
            VENUE_PM, ref,
            f"unresolved team(s) via event.teams for abbreviations "
            f"{slug_away_abbr!r}/{slug_home_abbr!r}")
    if slug_away == slug_home:
        return None, Reject(VENUE_PM, ref, f"away == home ({slug_away})")

    long_abbr = ((sides_by_long[True].get("team") or {}).get("abbreviation") or "").lower()
    short_abbr = ((sides_by_long[False].get("team") or {}).get("abbreviation") or "").lower()
    if not long_abbr or long_abbr != short_abbr:
        return None, Reject(
            VENUE_PM, ref,
            f"expected both marketSides to carry the same subject team "
            f"abbreviation, got {long_abbr!r}/{short_abbr!r}")
    if long_abbr not in (slug_away_abbr, slug_home_abbr):
        return None, Reject(
            VENUE_PM, ref,
            f"subject team abbreviation {long_abbr!r} is neither slug team "
            f"({slug_away_abbr!r}/{slug_home_abbr!r})")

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

    subject = _pm_side_team(sides_by_long[True])
    if not subject:
        return None, Reject(VENUE_PM, ref,
                            "unresolved subject team on marketSide")
    if subject != team:
        return None, Reject(
            VENUE_PM, ref,
            f"description team {team} != marketSide subject team {subject}")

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
        venue=VENUE_PM, sport=SPORT, game_date=game_date, away=slug_away,
        home=slug_home, team=team, line=line, event_ref=ref, sides=sides,
        match_key=_teamtotal_match_key(game_date, team, line),
        game_key=_teamtotal_game_key(game_date, slug_away, slug_home, team, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return total, None


# --------------------------------------------------------------------------
# normalization: overtime (single yes/no, no line)
# --------------------------------------------------------------------------

def normalize_kalshi_overtime(mk: dict) -> tuple:
    """mk: one raw KXNFLOT market dict - a single yes/no proposition per
    game, unlike CFB's ladder. No floor_strike/strike_type to cross-check
    (Kalshi's API returns both as None/empty here, confirmed live)."""
    ticker = mk.get("ticker", "?")
    rules = _parse_kalshi_ot_rules(mk.get("rules_primary", ""))
    if not rules:
        return None, Reject("kalshi", ticker,
                            "rules_primary did not match expected overtime wording")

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
                         price_source="kalshi_top_of_book", kalshi_side="no"),
    }

    ot = NormalizedOvertime(
        venue="kalshi", sport=SPORT, game_date=rules["date"], away=away,
        home=home, event_ref=ticker, sides=sides,
        match_key=_ot_match_key(rules["date"], away, home),
        game_key=_ot_game_key(rules["date"], away, home),
        flags=flags, raw={"market": mk},
    )
    return ot, None


def normalize_polymarket_overtime(entry: dict) -> tuple:
    """entry: one {"event", "market", "bbo"} dict from
    polymarket_client.list_nfl_overtimes(). `long` = Yes, same convention
    as MLB/CFB. Polymarket US's structured `line` is always 0.5 here
    (confirmed live) - checked defensively but not used for matching,
    since this family has no line dimension at all (unlike CFB's ladder)."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.NFL_OVERTIME_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not an overtime market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_OT_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref, f"unexpected overtime slug shape: {ref!r}")
    slug_away_abbr, slug_home_abbr, yr, mo, dy = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long (Yes) and one short "
                            "(No) marketSide")

    line = _num(market.get("line"))
    if line is not None and abs(line - 0.5) > 1e-9:
        return None, Reject(
            VENUE_PM, ref,
            f"unexpected overtime line {line} (expected 0.5) - refusing "
            f"to guess whether this is still a single yes/no proposition")

    desc = market.get("description") or ""
    parsed = _parse_polymarket_ot_description(desc)
    if not parsed:
        return None, Reject(VENUE_PM, ref,
                            "description did not match expected overtime wording")

    away, home = _event_team_names(event, slug_away_abbr, slug_home_abbr)
    if not (away and home):
        return None, Reject(
            VENUE_PM, ref,
            f"unresolved team(s) via event.teams for abbreviations "
            f"{slug_away_abbr!r}/{slug_home_abbr!r}")
    if away == home:
        return None, Reject(VENUE_PM, ref, f"away == home ({away})")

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
    ot = NormalizedOvertime(
        venue=VENUE_PM, sport=SPORT, game_date=game_date, away=away,
        home=home, event_ref=ref, sides=sides,
        match_key=_ot_match_key(game_date, away, home),
        game_key=_ot_game_key(game_date, away, home),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return ot, None


# --------------------------------------------------------------------------
# normalization: 1st half total (combined game score, Over/Under)
# --------------------------------------------------------------------------

def normalize_kalshi_first_half_total(mk: dict) -> tuple:
    """Mirrors normalize_kalshi_total() with "in the 1st half of the"
    wording. Added after the original 1st-half build wrongly concluded
    this had no Polymarket US counterpart."""
    ticker = mk.get("ticker", "?")
    rules = _parse_kalshi_1h_total_rules(mk.get("rules_primary", ""))
    if not rules:
        return None, Reject("kalshi", ticker,
                            "rules_primary did not match expected 1st half "
                            "total wording")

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
                           price_source="kalshi_top_of_book", kalshi_side="no"),
    }

    total = NormalizedFirstHalfTotal(
        venue="kalshi", sport=SPORT, game_date=rules["date"], away=away,
        home=home, line=line, event_ref=ticker, sides=sides,
        match_key=_1h_total_match_key(rules["date"], away, home, line),
        game_key=_1h_total_game_key(rules["date"], away, home, line),
        flags=flags, raw={"market": mk},
    )
    return total, None


def normalize_polymarket_first_half_total(entry: dict) -> tuple:
    """The combined-game analogue of normalize_polymarket_first_half_
    team_total() - `football_game_first_half_total`, distinct from the
    team-scoped `football_team_first_half_total` (both marketSides carry
    team=None here, confirmed live)."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.NFL_1H_TOTAL_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a 1st half combined total market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_1H_TOTAL_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref,
                            f"unexpected 1st half total slug shape: {ref!r}")
    slug_away_abbr, slug_home_abbr, yr, mo, dy = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long (Over) and one short "
                            "(Under) marketSide")

    line = _num(market.get("line"))
    if line is None:
        return None, Reject(VENUE_PM, ref, "market has no `line` field")

    desc = market.get("description") or ""
    parsed = _parse_polymarket_1h_total_description(desc)
    if not parsed:
        return None, Reject(VENUE_PM, ref,
                            "description did not match expected 1st half "
                            "total wording")
    if abs(parsed["line"] - line) > 1e-9:
        return None, Reject(
            VENUE_PM, ref,
            f"description line {parsed['line']} != market line {line}")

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

    away, home = _event_team_names(event, slug_away_abbr, slug_home_abbr)
    if not (away and home):
        return None, Reject(
            VENUE_PM, ref,
            f"unresolved team(s) via event.teams for abbreviations "
            f"{slug_away_abbr!r}/{slug_home_abbr!r}")
    if away == home:
        return None, Reject(VENUE_PM, ref, f"away == home ({away})")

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
    total = NormalizedFirstHalfTotal(
        venue=VENUE_PM, sport=SPORT, game_date=game_date, away=away, home=home,
        line=line, event_ref=ref, sides=sides,
        match_key=_1h_total_match_key(game_date, away, home, line),
        game_key=_1h_total_game_key(game_date, away, home, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return total, None


# --------------------------------------------------------------------------
# normalization: 1st half winner (three-way: away / home / tie)
# --------------------------------------------------------------------------

def normalize_kalshi_first_half_winner(mk: dict) -> tuple:
    """mk: one raw KXNFL1H market dict - one of THREE per event (away,
    home, or TIE). Each is a complete two-sided yes/no instrument on its
    own, same shape as normalize_kalshi_spread. Returns
    (NormalizedFirstHalfWinner, None) or (None, Reject)."""
    ticker = mk.get("ticker", "?")
    rules = _parse_kalshi_1h_winner_rules(mk.get("rules_primary", ""))
    if not rules:
        return None, Reject("kalshi", ticker,
                            "rules_primary did not match expected 1st half "
                            "winner wording")

    away = resolve(rules["away"])
    home = resolve(rules["home"])
    if not (away and home):
        return None, Reject(
            "kalshi", ticker,
            f"unresolved team name(s): away={rules['away']!r} home={rules['home']!r}")
    if away == home:
        return None, Reject("kalshi", ticker, f"away == home ({away})")

    if rules["yes"].strip().lower() == "neither team":
        outcome = FIRST_HALF_TIE
    else:
        outcome = resolve(rules["yes"])
        if not outcome:
            return None, Reject(
                "kalshi", ticker,
                f"unresolved outcome team: {rules['yes']!r}")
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
                         price_source="kalshi_top_of_book", kalshi_side="no"),
    }

    result = NormalizedFirstHalfWinner(
        venue="kalshi", sport=SPORT, game_date=rules["date"], away=away,
        home=home, outcome=outcome, event_ref=ticker, sides=sides,
        match_key=_1h_win_match_key(rules["date"], away, home, outcome),
        game_key=_1h_win_game_key(rules["date"], away, home, outcome),
        flags=flags, raw={"market": mk},
    )
    return result, None


def normalize_polymarket_first_half_winner(entry: dict) -> tuple:
    """entry: one {"event", "market", "bbo"} dict from
    polymarket_client.list_nfl_first_half_winners(). The description is
    generic/shared across all three sibling markets (confirmed live), so
    it is used only to cross-check the date - WHICH outcome this specific
    market is about comes from the slug suffix, cross-checked against the
    physical marketSide's own team tag (both team-outcome markets carry
    that team on BOTH sides; the draw market carries no team tag on
    either side)."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.NFL_1H_WINNER_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a 1st half winner market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_1H_WINNER_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref,
                            f"unexpected 1st half winner slug shape: {ref!r}")
    slug_away_abbr, slug_home_abbr, yr, mo, dy, suffix = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    away, home = _event_team_names(event, slug_away_abbr, slug_home_abbr)
    if not (away and home):
        return None, Reject(
            VENUE_PM, ref,
            f"unresolved team(s) via event.teams for abbreviations "
            f"{slug_away_abbr!r}/{slug_home_abbr!r}")
    if away == home:
        return None, Reject(VENUE_PM, ref, f"away == home ({away})")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")
    side_team = _pm_side_team(sides_by_long[True])

    if suffix == "draw":
        outcome = FIRST_HALF_TIE
        if side_team:
            return None, Reject(
                VENUE_PM, ref,
                f"slug says draw but marketSide carries a team tag "
                f"({side_team!r}) - refusing to guess")
    else:
        if suffix == slug_away_abbr:
            outcome = away
        elif suffix == slug_home_abbr:
            outcome = home
        else:
            return None, Reject(
                VENUE_PM, ref,
                f"slug outcome suffix {suffix!r} is neither slug team "
                f"({slug_away_abbr!r}/{slug_home_abbr!r})")
        if not side_team:
            return None, Reject(
                VENUE_PM, ref,
                "slug names a team outcome but marketSide carries no team tag")
        if side_team != outcome:
            return None, Reject(
                VENUE_PM, ref,
                f"slug outcome {outcome} disagrees with marketSide team tag "
                f"{side_team}")

    desc = market.get("description") or ""
    parsed = _parse_polymarket_1h_winner_description(desc)
    if not parsed:
        return None, Reject(VENUE_PM, ref,
                            "description did not match expected 1st half "
                            "winner wording")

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
    result = NormalizedFirstHalfWinner(
        venue=VENUE_PM, sport=SPORT, game_date=game_date, away=away,
        home=home, outcome=outcome, event_ref=ref, sides=sides,
        match_key=_1h_win_match_key(game_date, away, home, outcome),
        game_key=_1h_win_game_key(game_date, away, home, outcome),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return result, None


# --------------------------------------------------------------------------
# normalization: 1st half spread
# --------------------------------------------------------------------------

def normalize_kalshi_first_half_spread(mk: dict) -> tuple:
    ticker = mk.get("ticker", "?")
    rules = _parse_kalshi_1h_spread_rules(mk.get("rules_primary", ""))
    if not rules:
        return None, Reject("kalshi", ticker,
                            "rules_primary did not match expected 1st half "
                            "spread wording")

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
                            f"plain points line, refusing to guess the shape")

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
                               price_source="kalshi_top_of_book", kalshi_side="no"),
    }

    spread = NormalizedFirstHalfSpread(
        venue="kalshi", sport=SPORT, game_date=rules["date"], away=away,
        home=home, team=team, line=line, event_ref=ticker, sides=sides,
        match_key=_1h_spread_match_key(rules["date"], team, line),
        game_key=_1h_spread_game_key(rules["date"], away, home, team, line),
        flags=flags, raw={"market": mk},
    )
    return spread, None


def normalize_polymarket_first_half_spread(entry: dict) -> tuple:
    """Same pos/neg-reads-backwards gotcha as the full-game spread - the
    slug's anchor team + sign is NOT trusted. Confirmed live: the covering
    team resolves the same way full-game spread does (description names
    the team by full "City Mascot"), just with a different verb
    ("outscores <opponent>" instead of "wins by more than")."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.NFL_1H_SPREAD_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a 1st half spread market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_1H_SPREAD_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref,
                            f"unexpected 1st half spread slug shape: {ref!r}")
    slug_away_abbr, slug_home_abbr, yr, mo, dy, _sign = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    slug_away = _pm_side_team(sides_by_long[True])
    slug_home = _pm_side_team(sides_by_long[False])
    if not (slug_away and slug_home):
        return None, Reject(VENUE_PM, ref,
                            "unresolved team on a physical marketSide")
    if slug_away == slug_home:
        return None, Reject(VENUE_PM, ref, f"away == home ({slug_away})")

    long_abbr = ((sides_by_long[True].get("team") or {}).get("abbreviation") or "").lower()
    short_abbr = ((sides_by_long[False].get("team") or {}).get("abbreviation") or "").lower()
    if not long_abbr or not short_abbr or \
            {slug_away_abbr, slug_home_abbr} != {long_abbr, short_abbr}:
        return None, Reject(
            VENUE_PM, ref,
            f"slug abbreviations {slug_away_abbr}/{slug_home_abbr} disagree "
            f"with market side abbreviations {long_abbr}/{short_abbr}")

    # Which team must cover - decoded from the "covers a +/-L point spread"
    # wording (2026-10-09) AND cross-checked against each physical side's
    # own signed line; see bot/pm_spread_wording.py.
    info, why = pm_spread_wording.decode(
        market, "point", scope=r" in the first half of the ",
        same_team=lambda subj, side: resolve(subj) is not None
        and resolve(subj) == _pm_side_team(side))
    if info is None:
        return None, Reject(VENUE_PM, ref, why)
    parsed = {"line": info["line"], "date": info["date"]}
    cover_is_long = info["cover_is_long"]
    team = slug_away if cover_is_long else slug_home

    line = parsed["line"]
    struct_line = _num(market.get("line"))
    if struct_line is not None and abs(abs(struct_line) - line) > 1e-9:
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
    spread = NormalizedFirstHalfSpread(
        venue=VENUE_PM, sport=SPORT, game_date=game_date, away=slug_away,
        home=slug_home, team=team, line=line, event_ref=ref, sides=sides,
        match_key=_1h_spread_match_key(game_date, team, line),
        game_key=_1h_spread_game_key(game_date, slug_away, slug_home, team, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
        cover_is_long=cover_is_long,
    )
    return spread, None


# --------------------------------------------------------------------------
# normalization: 1st half team total (one team's own points in the half)
# --------------------------------------------------------------------------

def normalize_kalshi_first_half_team_total(mk: dict) -> tuple:
    ticker = mk.get("ticker", "?")
    rules = _parse_kalshi_1h_team_total_rules(mk.get("rules_primary", ""))
    if not rules:
        return None, Reject("kalshi", ticker,
                            "rules_primary did not match expected 1st half "
                            "team total wording")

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
            "kalshi", ticker, f"team {team} is neither side ({away}/{home})")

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
                         price_source="kalshi_top_of_book", kalshi_side="no"),
    }

    total = NormalizedFirstHalfTeamTotal(
        venue="kalshi", sport=SPORT, game_date=rules["date"], away=away,
        home=home, team=team, line=line, event_ref=ticker, sides=sides,
        match_key=_1h_teamtotal_match_key(rules["date"], team, line),
        game_key=_1h_teamtotal_game_key(rules["date"], away, home, team, line),
        flags=flags, raw={"market": mk},
    )
    return total, None


def normalize_polymarket_first_half_team_total(entry: dict) -> tuple:
    """`long` is always the "Yes"/Over outcome (confirmed live - both
    physical marketSides carry the same team tag), same as the full-game
    team total. IMPORTANT: this Polymarket US type
    ("football_team_first_half_total") is genuinely team-scoped despite
    its name closely resembling the full-game COMBINED total's type - see
    NFL_1H_TEAM_TOTAL_TYPE's docstring in bot/polymarket_client.py."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.NFL_1H_TEAM_TOTAL_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a 1st half team total market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = _PM_1H_TEAM_TOTAL_SLUG_RE.match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref,
                            f"unexpected 1st half team total slug shape: {ref!r}")
    slug_away_abbr, slug_home_abbr, yr, mo, dy = slug_match.groups()
    try:
        slug_date = date(int(yr), int(mo), int(dy))
    except ValueError:
        return None, Reject(VENUE_PM, ref, f"bad date in slug: {ref!r}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    slug_away, slug_home = _event_team_names(event, slug_away_abbr, slug_home_abbr)
    if not (slug_away and slug_home):
        return None, Reject(
            VENUE_PM, ref,
            f"unresolved team(s) via event.teams for abbreviations "
            f"{slug_away_abbr!r}/{slug_home_abbr!r}")
    if slug_away == slug_home:
        return None, Reject(VENUE_PM, ref, f"away == home ({slug_away})")

    long_abbr = ((sides_by_long[True].get("team") or {}).get("abbreviation") or "").lower()
    short_abbr = ((sides_by_long[False].get("team") or {}).get("abbreviation") or "").lower()
    if not long_abbr or long_abbr != short_abbr:
        return None, Reject(
            VENUE_PM, ref,
            f"expected both marketSides to carry the same subject team "
            f"abbreviation, got {long_abbr!r}/{short_abbr!r}")
    if long_abbr not in (slug_away_abbr, slug_home_abbr):
        return None, Reject(
            VENUE_PM, ref,
            f"subject team abbreviation {long_abbr!r} is neither slug team "
            f"({slug_away_abbr!r}/{slug_home_abbr!r})")

    desc = market.get("description") or ""
    parsed = _parse_polymarket_1h_team_total_description(desc)
    if not parsed:
        return None, Reject(VENUE_PM, ref,
                            "description did not match expected 1st half "
                            "team total wording")

    team = resolve(parsed["team"])
    if not team:
        return None, Reject(VENUE_PM, ref,
                            f"unresolved team in description: {parsed['team']!r}")
    if team not in (slug_away, slug_home):
        return None, Reject(
            VENUE_PM, ref,
            f"description team {team} is neither slug team "
            f"({slug_away}/{slug_home})")

    subject = _pm_side_team(sides_by_long[True])
    if not subject:
        return None, Reject(VENUE_PM, ref,
                            "unresolved subject team on marketSide")
    if subject != team:
        return None, Reject(
            VENUE_PM, ref,
            f"description team {team} != marketSide subject team {subject}")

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
    total = NormalizedFirstHalfTeamTotal(
        venue=VENUE_PM, sport=SPORT, game_date=game_date, away=slug_away,
        home=slug_home, team=team, line=line, event_ref=ref, sides=sides,
        match_key=_1h_teamtotal_match_key(game_date, team, line),
        game_key=_1h_teamtotal_game_key(game_date, slug_away, slug_home, team, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return total, None


# --------------------------------------------------------------------------
# top-level ingest
# --------------------------------------------------------------------------

def ingest(kalshi_markets: list | None = None,
          polymarket_games: list | None = None, *,
          today: date | None = None,
          max_days_ahead: int | None = None,
          relevant_match_keys: set | None = None) -> IngestResult:
    """`relevant_match_keys` (added 2026-09-21, Michael: "lets fix this
    completely"): see bot/cfb_ingest.ingest_spreads()'s docstring for the
    full design - only fetch a Polymarket price for a market that could
    plausibly match something on Kalshi (always) or sharp data (when the
    caller, bot/ev_registry.py's +EV wrapper, supplies its own match_keys
    here)."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_NFL_GAME_SERIES_TICKER, status="open")

    by_event: dict[str, list] = {}
    for mk in kalshi_markets:
        by_event.setdefault(mk.get("event_ticker", "?"), []).append(mk)

    kalshi_out, rejects = [], []
    for _event_ticker, markets in by_event.items():
        game, reject = normalize_kalshi_event(markets)
        if game:
            kalshi_out.append(game)
        else:
            rejects.append(reject)

    if polymarket_games is None:
        raw_entries = polymarket_client.list_nfl_games(max_days_ahead, fetch_prices=False)
        poly_out, poly_rejects = polymarket_price_filter.filter_and_price(
            raw_entries, normalize_polymarket_game, kalshi_out, relevant_match_keys,
            market_key="moneyline")
        rejects.extend(poly_rejects)
    else:
        poly_out = []
        for enriched in polymarket_games:
            game, reject = normalize_polymarket_game(enriched)
            if game:
                poly_out.append(game)
            else:
                rejects.append(reject)

    return IngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def ingest_totals(kalshi_markets: list | None = None,
                  polymarket_totals: list | None = None, *,
                  today: date | None = None,
                  max_days_ahead: int | None = None,
                  relevant_match_keys: set | None = None) -> TotalsIngestResult:
    """`relevant_match_keys`: see ingest()'s docstring."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_NFL_TOTAL_SERIES_TICKER, status="open")

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        total, reject = normalize_kalshi_total(mk)
        if total:
            kalshi_out.append(total)
        else:
            rejects.append(reject)

    if polymarket_totals is None:
        raw_entries = polymarket_client.list_nfl_totals(max_days_ahead, fetch_prices=False)
        poly_out, poly_rejects = polymarket_price_filter.filter_and_price(
            raw_entries, normalize_polymarket_total, kalshi_out, relevant_match_keys)
        rejects.extend(poly_rejects)
    else:
        poly_out = []
        for entry in polymarket_totals:
            total, reject = normalize_polymarket_total(entry)
            if total:
                poly_out.append(total)
            else:
                rejects.append(reject)

    return TotalsIngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def ingest_spreads(kalshi_markets: list | None = None,
                   polymarket_spreads: list | None = None, *,
                   today: date | None = None,
                   max_days_ahead: int | None = None,
                   relevant_match_keys: set | None = None) -> SpreadsIngestResult:
    """`relevant_match_keys`: see ingest()'s docstring."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_NFL_SPREAD_SERIES_TICKER, status="open")

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        spread, reject = normalize_kalshi_spread(mk)
        if spread:
            kalshi_out.append(spread)
        else:
            rejects.append(reject)

    if polymarket_spreads is None:
        raw_entries = polymarket_client.list_nfl_spreads(max_days_ahead, fetch_prices=False)
        poly_out, poly_rejects = polymarket_price_filter.filter_and_price(
            raw_entries, normalize_polymarket_spread, kalshi_out, relevant_match_keys)
        rejects.extend(poly_rejects)
    else:
        poly_out = []
        for entry in polymarket_spreads:
            spread, reject = normalize_polymarket_spread(entry)
            if spread:
                poly_out.append(spread)
            else:
                rejects.append(reject)

    return SpreadsIngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def ingest_team_totals(kalshi_markets: list | None = None,
                       polymarket_team_totals: list | None = None, *,
                       today: date | None = None,
                       max_days_ahead: int | None = None,
                       relevant_match_keys: set | None = None) -> TeamTotalsIngestResult:
    """`relevant_match_keys`: see ingest()'s docstring."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_NFL_TEAM_TOTAL_SERIES_TICKER, status="open")

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        total, reject = normalize_kalshi_team_total(mk)
        if total:
            kalshi_out.append(total)
        else:
            rejects.append(reject)

    if polymarket_team_totals is None:
        raw_entries = polymarket_client.list_nfl_team_totals(max_days_ahead, fetch_prices=False)
        poly_out, poly_rejects = polymarket_price_filter.filter_and_price(
            raw_entries, normalize_polymarket_team_total, kalshi_out, relevant_match_keys)
        rejects.extend(poly_rejects)
    else:
        poly_out = []
        for entry in polymarket_team_totals:
            total, reject = normalize_polymarket_team_total(entry)
            if total:
                poly_out.append(total)
            else:
                rejects.append(reject)

    return TeamTotalsIngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def ingest_overtimes(kalshi_markets: list | None = None,
                     polymarket_overtimes: list | None = None, *,
                     today: date | None = None,
                     max_days_ahead: int | None = None,
                     relevant_match_keys: set | None = None) -> OvertimeIngestResult:
    """`relevant_match_keys`: see ingest()'s docstring. Overtime has no
    sharp-book coverage (not wired into +EV), so this always stays None
    in practice - the Kalshi-match filtering alone still applies."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_NFL_OVERTIME_SERIES_TICKER, status="open")

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        ot, reject = normalize_kalshi_overtime(mk)
        if ot:
            kalshi_out.append(ot)
        else:
            rejects.append(reject)

    if polymarket_overtimes is None:
        raw_entries = polymarket_client.list_nfl_overtimes(max_days_ahead, fetch_prices=False)
        poly_out, poly_rejects = polymarket_price_filter.filter_and_price(
            raw_entries, normalize_polymarket_overtime, kalshi_out, relevant_match_keys)
        rejects.extend(poly_rejects)
    else:
        poly_out = []
        for entry in polymarket_overtimes:
            ot, reject = normalize_polymarket_overtime(entry)
            if ot:
                poly_out.append(ot)
            else:
                rejects.append(reject)

    return OvertimeIngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def ingest_first_half_winners(kalshi_markets: list | None = None,
                              polymarket_winners: list | None = None, *,
                              today: date | None = None,
                              max_days_ahead: int | None = None) -> FirstHalfWinnersIngestResult:
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_NFL_1H_WINNER_SERIES_TICKER, status="open")
    if polymarket_winners is None:
        polymarket_winners = polymarket_client.list_nfl_first_half_winners(max_days_ahead)

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        winner, reject = normalize_kalshi_first_half_winner(mk)
        if winner:
            kalshi_out.append(winner)
        else:
            rejects.append(reject)

    poly_out = []
    for entry in polymarket_winners:
        winner, reject = normalize_polymarket_first_half_winner(entry)
        if winner:
            poly_out.append(winner)
        else:
            rejects.append(reject)

    return FirstHalfWinnersIngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def ingest_first_half_totals(kalshi_markets: list | None = None,
                             polymarket_totals: list | None = None, *,
                             today: date | None = None,
                             max_days_ahead: int | None = None) -> FirstHalfTotalsIngestResult:
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_NFL_1H_TOTAL_SERIES_TICKER, status="open")
    if polymarket_totals is None:
        polymarket_totals = polymarket_client.list_nfl_first_half_totals(max_days_ahead)

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        total, reject = normalize_kalshi_first_half_total(mk)
        if total:
            kalshi_out.append(total)
        else:
            rejects.append(reject)

    poly_out = []
    for entry in polymarket_totals:
        total, reject = normalize_polymarket_first_half_total(entry)
        if total:
            poly_out.append(total)
        else:
            rejects.append(reject)

    return FirstHalfTotalsIngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def ingest_first_half_spreads(kalshi_markets: list | None = None,
                              polymarket_spreads: list | None = None, *,
                              today: date | None = None,
                              max_days_ahead: int | None = None) -> FirstHalfSpreadsIngestResult:
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_NFL_1H_SPREAD_SERIES_TICKER, status="open")
    if polymarket_spreads is None:
        polymarket_spreads = polymarket_client.list_nfl_first_half_spreads(max_days_ahead)

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        spread, reject = normalize_kalshi_first_half_spread(mk)
        if spread:
            kalshi_out.append(spread)
        else:
            rejects.append(reject)

    poly_out = []
    for entry in polymarket_spreads:
        spread, reject = normalize_polymarket_first_half_spread(entry)
        if spread:
            poly_out.append(spread)
        else:
            rejects.append(reject)

    return FirstHalfSpreadsIngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def ingest_first_half_team_totals(kalshi_markets: list | None = None,
                                  polymarket_team_totals: list | None = None, *,
                                  today: date | None = None,
                                  max_days_ahead: int | None = None) -> FirstHalfTeamTotalsIngestResult:
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_NFL_1H_TEAM_TOTAL_SERIES_TICKER, status="open")
    if polymarket_team_totals is None:
        polymarket_team_totals = polymarket_client.list_nfl_first_half_team_totals(max_days_ahead)

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        total, reject = normalize_kalshi_first_half_team_total(mk)
        if total:
            kalshi_out.append(total)
        else:
            rejects.append(reject)

    poly_out = []
    for entry in polymarket_team_totals:
        total, reject = normalize_polymarket_first_half_team_total(entry)
        if total:
            poly_out.append(total)
        else:
            rejects.append(reject)

    return FirstHalfTeamTotalsIngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def index_by_match_key(games: list) -> dict:
    out: dict[str, list] = {}
    for g in games:
        out.setdefault(g.match_key, []).append(g)
    return out


if __name__ == "__main__":  # pragma: no cover - manual live check
    result = ingest()
    print(f"Kalshi: {len(result.kalshi)} games, "
         f"Polymarket US: {len(result.polymarket)} games, "
         f"{len(result.rejects)} rejects")
    for r in result.rejects[:20]:
        print(" reject:", r)
