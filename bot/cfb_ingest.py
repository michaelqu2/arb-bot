"""
College football (CFB) ingestion + normalization layer — the CFB analogue
of mlb_ingest.py, added 2026-09-12. Same job, same discipline: pull
upcoming CFB game markets from Kalshi + Polymarket US, turn each into a
canonical Normalized* record, cross-check everything, and hand anything
it can't verify to `rejects` instead of guessing. Does NOT pair venues -
that's cfb_matcher.py.

Five market families, verified against live data 2026-09-12 to map
directly onto the five already-built MLB families of the same shape:

    Kalshi series          Polymarket US sportsMarketType          MLB analogue
    KXNCAAFGAME            football_team_full_game_winner          moneyline
    KXNCAAFSPREAD          football_team_full_game_spread          spread
    KXNCAAFTOTAL           football_team_full_game_total           totals
    KXNCAAFTEAMTOTAL       football_team_points_full_game_total    team total
    KXNCAAFOT              football_game_overtime                  (see below)

Confirmed differences from MLB worth remembering (each found by checking
live data, not assumed from the MLB pattern):

  * Team names: Kalshi's rules_primary spells out full school names but
    abbreviates "State" to "St." ("Ball St.", "Ohio St."); Polymarket US's
    structured team.safeName always spells it out. See cfb_teams.py for
    the normalizer + the small alias table for the handful of names that
    don't follow that rule (UMass/Massachusetts, Ole Miss stays Ole Miss,
    etc). CFB's canonical team id IS the normalized full-name string —
    there's no separate short-code roster like mlb_teams.py, because
    hand-typing ~260 programs from memory is exactly the kind of guessing
    CLAUDE.md warns against; see cfb_teams.py's docstring for why that's
    still safe.

  * Polymarket US settlement `description` text names teams by MASCOT
    ("Boilermakers", "Demon Deacons") for winner/spread/total, but by
    SCHOOL NAME ("Purdue", "Wake Forest") for team_total/overtime -
    confirmed by reading the literal text for all five families live, not
    assumed consistent. Where a mascot appears, this file decodes it by
    matching against the SAME market's own physical marketSide's
    team.name field (also a mascot - confirmed live). The marketSide's
    own top-level `description` field is NOT usable for this on a spread
    market: there it's the SIGNED LINE ("+7.50"/"-7.50"), not a mascot -
    a real bug caught the first time this was run against live data (it
    IS the mascot on the winner market, which is what led to the wrong
    assumption). Where a school name appears, it resolves normally via
    cfb_teams. **SPREAD SPECIFICALLY has a second, worse inconsistency,
    also found only by running the finished code against live data**: the
    covering team named in ITS OWN description is not reliably a mascot
    either - some spread markets name it by mascot ("Boilermakers"),
    others by school name ("Virginia Tech", for a real live Old Dominion
    vs Virginia Tech market), with no pattern found to predict which.
    normalize_polymarket_spread() therefore tries BOTH a same-market
    mascot self-match AND a cfb_teams-resolved school-name match before
    giving up - see that function for the live example that forced this.

  * Spread has the identical "pos/neg anchor team reads backwards" gotcha
    already found in MLB (see mlb_ingest.py's NormalizedSpread note) -
    confirmed live 2026-09-12 with a real example. Decoded the same way:
    parse the literal description for the covering team, ignore the
    slug's pos/neg entirely.

  * KXNCAAFOT is a LADDER (>=1, >=2, ... >=6 overtime periods), NOT a
    single yes/no like MLB's KXMLBEXTRAS. Polymarket US only ever lists
    ONE overtime market per game (line 0.5, "any OT at all"), so only
    Kalshi's ">=1" market has a Polymarket US counterpart - the same
    "most ladder lines have no counterpart" situation as totals, so the
    line is folded into match_key/game_key here too, canonicalized the
    same way MLB team totals convert "N+" to "N - 0.5" (Kalshi's ">= 1"
    becomes line 0.5, directly comparable to Polymarket US's own `line`).

  * All FIVE Kalshi CFB series restate the 48h postponement -> fair-price
    template live in rules_secondary (better than MLB, where only some
    families did) - see cfb_resolution.py.

  * Polymarket US CFB descriptions give dates as "Sep 12, 2026" (month
    name), not MLB's ISO "2026-09-12" - confirmed live, handled by the
    same month-name parsing already used for Kalshi's rules_primary.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from . import config, kalshi_client, polymarket_client, polymarket_price_filter
from .cfb_teams import resolve

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - zoneinfo data missing (needs `tzdata` on Windows)
    _ET = timezone(timedelta(hours=-4))

VENUE_PM = "polymarket_us"
SPORT = "cfb"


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
    """Will (at least) `line + 0.5` overtime periods be played? line=0.5
    means ">= 1" - the only line Polymarket US ever lists (see module
    docstring)."""
    venue: str
    sport: str
    game_date: date
    away: str
    home: str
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
            s.ask is not None for s in self.sides.values())


@dataclass
class OvertimeIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_overtimes(self) -> list:
        return self.kalshi + self.polymarket


# --------------------------------------------------------------------------
# parsing helpers
# --------------------------------------------------------------------------

_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}
_TICKER_MONTHS = {k.upper(): v for k, v in _MONTHS.items()}

# --- Kalshi ticker date cross-check --------------------------------------
# CFB event tickers are SIMPLER than MLB's - just YYMONDD + the
# concatenated team blob, no extra digit group (MLB's had a mystery
# 4-digit segment between date and teams; CFB's doesn't - confirmed live).
_KALSHI_EVENT_RE = re.compile(
    r"^KXNCAAF[A-Z0-9]*-(\d{2})([A-Z]{3})(\d{2})([A-Z0-9]{4,20})$")
_KALSHI_GAME_MARKET_RE = re.compile(
    r"^KXNCAAFGAME-(\d{2})([A-Z]{3})(\d{2})([A-Z0-9]{4,20})-([A-Z0-9]{2,10})$")

_KALSHI_GAME_RULES_RE = re.compile(
    r"If (?P<yes>.+?) wins the (?P<away>.+?) vs (?P<home>.+?) college "
    r"football game originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_KALSHI_TOTAL_RULES_RE = re.compile(
    r"If the teams collectively score more than (?P<line>\d+(?:\.5)?) "
    r"points in the (?P<away>.+?) vs (?P<home>.+?) college football game "
    r"originally scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_KALSHI_SPREAD_RULES_RE = re.compile(
    r"If (?P<team>.+?) wins by more than (?P<line>\d+(?:\.5)?) points in "
    r"the (?P<away>.+?) vs (?P<home>.+?) college football game originally "
    r"scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_KALSHI_TEAM_TOTAL_RULES_RE = re.compile(
    r"If (?P<team>.+?) scores over (?P<line>\d+(?:\.5)?) points in the "
    r"(?P<away>.+?) vs (?P<home>.+?) college football game originally "
    r"scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)
_KALSHI_OT_RULES_RE = re.compile(
    r"If at least (?P<n>\d+) overtime periods? (?:is|are) played in the "
    r"(?P<away>.+?) vs (?P<home>.+?) college football game originally "
    r"scheduled for "
    r"(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}), (?P<year>\d{4})"
)

# --- Polymarket US slug / description patterns ---------------------------
# Event slug: "cfb-<away>-<home>-<yyyy>-<mm>-<dd>" (moneyline reads this
# one directly, like MLB's aec- market has no separate slug of its own).
_PM_SLUG_RE = re.compile(r"^cfb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})$")
_PM_SPREAD_SLUG_RE = re.compile(
    r"^asc-cfb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-(pos|neg)-.+$")
# NOTE the "-total-" infix - CFB's total slug shape differs from MLB's
# bare "tsc-mlb-<away>-<home>-<date>-<line>" (no infix) - confirmed live.
_PM_TOTAL_SLUG_RE = re.compile(
    r"^tsc-cfb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-total-.+$")
_PM_TEAM_TOTAL_SLUG_RE = re.compile(
    r"^tsc-cfb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-tt-[a-z0-9]+-.+$")
_PM_OT_SLUG_RE = re.compile(
    r"^astatc-cfb-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})-ot-.+$")

# Descriptions use "Sep 12, 2026" (month name), NOT MLB's ISO date - confirmed live.
_PM_SPREAD_DESC_RE = re.compile(
    r"settle to Yes if (?P<team>.+?) wins by more than "
    r"(?P<line>\d+(?:\.5)?) in the .+? vs .+? College Football game "
    r"scheduled for (?P<month>[A-Za-z]{3}) (?P<day>\d{1,2}), (?P<year>\d{4})",
    re.I,
)
_PM_TOTAL_DESC_RE = re.compile(
    r"settle to Yes if .+? and .+? combine for over "
    r"(?P<line>\d+(?:\.5)?) points in the .+? vs .+? College Football "
    r"game scheduled for "
    r"(?P<month>[A-Za-z]{3}) (?P<day>\d{1,2}), (?P<year>\d{4})",
    re.I,
)
_PM_TEAM_TOTAL_DESC_RE = re.compile(
    r"settles Over if (?P<team>.+?) scores more than (?P<line>\d+(?:\.5)?) "
    r"points in the full game of .+? vs .+? College Football game "
    r"scheduled for "
    r"(?P<month>[A-Za-z]{3}) (?P<day>\d{1,2}), (?P<year>\d{4})",
    re.I,
)
_PM_OT_DESC_RE = re.compile(
    r"settles Yes if overtime is played in .+? vs .+? College Football "
    r"game scheduled for "
    r"(?P<month>[A-Za-z]{3}) (?P<day>\d{1,2}), (?P<year>\d{4})",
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
    return f"cfbgame|{game_date.isoformat()}|{lo}-{hi}"


def _game_key(game_date: date, away: str, home: str) -> str:
    return f"cfbgame|{game_date.isoformat()}|{away}@{home}"


def _total_match_key(game_date: date, a: str, b: str, line: float) -> str:
    lo, hi = sorted((a, b))
    return f"cfbtotal|{game_date.isoformat()}|{lo}-{hi}|{line}"


def _total_game_key(game_date: date, away: str, home: str, line: float) -> str:
    return f"cfbtotal|{game_date.isoformat()}|{away}@{home}|{line}"


def _spread_match_key(game_date: date, team: str, line: float) -> str:
    return f"cfbspread|{game_date.isoformat()}|{team}|{line}"


def _spread_game_key(game_date: date, away: str, home: str, team: str,
                     line: float) -> str:
    return f"cfbspread|{game_date.isoformat()}|{away}@{home}|{team}|{line}"


def _teamtotal_match_key(game_date: date, team: str, line: float) -> str:
    return f"cfbteamtotal|{game_date.isoformat()}|{team}|{line}"


def _teamtotal_game_key(game_date: date, away: str, home: str, team: str,
                        line: float) -> str:
    return f"cfbteamtotal|{game_date.isoformat()}|{away}@{home}|{team}|{line}"


def _ot_match_key(game_date: date, a: str, b: str, line: float) -> str:
    lo, hi = sorted((a, b))
    return f"cfbot|{game_date.isoformat()}|{lo}-{hi}|{line}"


def _ot_game_key(game_date: date, away: str, home: str, line: float) -> str:
    return f"cfbot|{game_date.isoformat()}|{away}@{home}|{line}"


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
    # NOTE: `team` here is a MASCOT, not a school name (see module
    # docstring) - decoded by same-market self-match, never via cfb_teams.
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
    # `team` here IS a school name (unlike spread's mascot) - confirmed live.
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
    return {"n": int(m.group("n")), "away": m.group("away"),
            "home": m.group("home"), "date": d}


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


# --------------------------------------------------------------------------
# normalization: moneyline (game winner)
# --------------------------------------------------------------------------

def normalize_kalshi_event(markets: list) -> tuple:
    """markets: raw KXNCAAFGAME market dicts sharing one event_ticker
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
    # purely structural (raw-code string comparison), doesn't need those
    # raw codes to be resolvable through cfb_teams at all.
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
        # start_utc intentionally None - Kalshi's `occurrence_datetime`
        # was tried and disproven live 2026-09-15 (see
        # bot/nfl_ingest.py's normalize_kalshi_event() for the full
        # writeup - same finding applies here): consistently ~3 hours
        # LATER than real kickoff, confirmed against both SportsGameOdds'
        # status.startsAt and Polymarket US's real startTime. Live
        # detection for Kalshi-venue matches uses bot/ev_liveness.py's
        # sharp-record-status signal instead.
        start_utc=None, flags=flags, raw={"markets": markets},
    )
    return game, None


def _pm_side_school(side: dict) -> str | None:
    """Resolve a marketSide to a canonical team via its team.safeName (the
    school name, e.g. "Wake Forest") - NOT team.abbreviation, which lives
    in a different, PM-only short-code space cfb_teams doesn't cover."""
    team = side.get("team") or {}
    return resolve(team.get("safeName")) or resolve(side.get("description"))


def _event_team_names(event: dict, slug_away_abbr: str,
                      slug_home_abbr: str) -> tuple[str | None, str | None]:
    """
    Bridge Polymarket US's slug abbreviations ("wag", "jmad") to canonical
    school names via the EVENT's own `teams` list, which (confirmed live)
    always carries both `abbreviation` and `safeName` for both teams.

    Needed for market families whose physical marketSides can't supply
    away/home directly the way moneyline/spread's can: total's sides
    carry no team at all (Over/Under), and team total's two sides carry
    the SAME team tag (the subject), not a complementary away/home pair -
    see normalize_polymarket_team_total(). Resolving the raw abbreviation
    text straight through cfb_teams (as mlb_ingest.py does for MLB) does
    NOT work here, because cfb_teams' registry is name-space only, not
    abbreviation-space - see cfb_teams.py's docstring for why.
    """
    by_abbr = {(t.get("abbreviation") or "").lower(): t.get("safeName")
              for t in (event.get("teams") or [])}
    away = resolve(by_abbr.get(slug_away_abbr))
    home = resolve(by_abbr.get(slug_home_abbr))
    return away, home


def normalize_polymarket_game(enriched: dict) -> tuple:
    """enriched: one {"event", "moneyline", "bbo"} dict from
    polymarket_client.list_cfb_games(). Returns (NormalizedGame, None) or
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

    if market.get("sportsMarketType") != polymarket_client.CFB_MONEYLINE_TYPE:
        return None, Reject(VENUE_PM, ref,
                            f"not a full-game winner market: "
                            f"{market.get('sportsMarketType')!r}")

    sides_by_long = {s.get("long"): s for s in market.get("marketSides", [])}
    if set(sides_by_long) != {True, False}:
        return None, Reject(VENUE_PM, ref,
                            "expected exactly one long and one short marketSide")

    away = _pm_side_school(sides_by_long[True])
    home = _pm_side_school(sides_by_long[False])
    if not (away and home):
        return None, Reject(VENUE_PM, ref,
                            f"unresolved team(s): long={sides_by_long[True].get('description')!r} "
                            f"short={sides_by_long[False].get('description')!r}")
    if away == home:
        return None, Reject(VENUE_PM, ref, f"away == home ({away})")

    # cross-check: slug abbreviations vs each physical side's own
    # abbreviation field - a raw-string comparison, independent of the
    # school-name registry used for away/home above.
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
        # comment on this same field.
        flags=flags, raw={"market": mk},
    )
    return total, None


def normalize_polymarket_total(entry: dict) -> tuple:
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.CFB_TOTAL_TYPE:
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

    # cross-check: description's line vs structured `line`, and its date
    # vs the slug/start date - total has no team to decode, description
    # exists only for these two extra checks.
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

    # away/home aren't needed for totals' own economics, but are needed
    # for match_key/game_key. Total's sides carry no team tag at all
    # (Over/Under), so this goes through the event's own `teams` list -
    # see _event_team_names()'s docstring for why the raw slug
    # abbreviation can't be resolved through cfb_teams directly.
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
        # comment on this same field.
        flags=flags, raw={"market": mk},
    )
    return spread, None


def normalize_polymarket_spread(entry: dict) -> tuple:
    """
    Unlike MLB, the covering team named in the description is a MASCOT
    ("Boilermakers"), not a school name - confirmed live 2026-09-12. It's
    decoded by matching that mascot text against the SAME market's own
    physical marketSide's team.name field (also a mascot) - a same-market
    self-consistency check, never routed through cfb_teams. The physical
    side's own top-level `description` is NOT used for this: on a spread
    market that field is the SIGNED LINE ("+7.50"/"-7.50"), confirmed
    live - a real bug the first live run of this function caught (see the
    module docstring). The pos/neg slug naming is still not trusted at
    all, exactly like MLB's spread.
    """
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.CFB_SPREAD_TYPE:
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

    slug_away = _pm_side_school(sides_by_long[True])
    slug_home = _pm_side_school(sides_by_long[False])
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

    desc = market.get("description") or ""
    parsed = _parse_polymarket_spread_description(desc)
    if not parsed:
        return None, Reject(VENUE_PM, ref,
                            "description did not match expected spread wording")

    # NOTE: the marketSide's own top-level `description` field is the
    # SIGNED LINE ("+7.50"/"-7.50") on a spread market, NOT a mascot -
    # confirmed live 2026-09-12 (unlike the winner market, where that same
    # field IS the mascot). The mascot lives at team.name (== team.alias).
    #
    # SECOND confirmed inconsistency, found the same live run: the
    # covering team in the description is NOT reliably a mascot either -
    # some games name it by MASCOT ("Boilermakers"), others by SCHOOL NAME
    # ("Virginia Tech" for an Old Dominion vs Virginia Tech market), with
    # no pattern found to predict which. So both are tried: a literal
    # mascot match against team.name, OR a cfb_teams-resolved match
    # against the already-resolved slug_away/slug_home school names.
    long_mascot = ((sides_by_long[True].get("team") or {}).get("name") or "").strip().lower()
    short_mascot = ((sides_by_long[False].get("team") or {}).get("name") or "").strip().lower()
    covering_text = parsed["team"].strip()
    covering_mascot = covering_text.lower()
    covering_school = resolve(covering_text)
    if covering_mascot == long_mascot or (covering_school and covering_school == slug_away):
        cover_is_long = True
        team = slug_away
    elif covering_mascot == short_mascot or (covering_school and covering_school == slug_home):
        cover_is_long = False
        team = slug_home
    else:
        return None, Reject(
            VENUE_PM, ref,
            f"description covering team {parsed['team']!r} matches neither "
            f"physical side by mascot ({long_mascot!r}/{short_mascot!r}) "
            f"or by school name ({slug_away!r}/{slug_home!r})")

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
                         price_source="kalshi_top_of_book"),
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
    physical marketSides carry the same team tag), same as MLB team
    total. The description here names the team by SCHOOL NAME, unlike
    spread's mascot - confirmed live."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.CFB_TEAM_TOTAL_TYPE:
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

    # Both physical sides carry the SAME team tag (confirmed live - this
    # is the "long is always Over/Yes" family, not a complementary
    # away/home pair like spread), so away/home come from the event's own
    # `teams` list, same bridge as total/overtime - NOT from the sides.
    slug_away, slug_home = _event_team_names(event, slug_away_abbr, slug_home_abbr)
    if not (slug_away and slug_home):
        return None, Reject(
            VENUE_PM, ref,
            f"unresolved team(s) via event.teams for abbreviations "
            f"{slug_away_abbr!r}/{slug_home_abbr!r}")
    if slug_away == slug_home:
        return None, Reject(VENUE_PM, ref, f"away == home ({slug_away})")

    # Defensive check on the "both sides same team" assumption itself:
    # if it ever stops holding, don't silently proceed.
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

    subject = _pm_side_school(sides_by_long[True])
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
# normalization: overtime
# --------------------------------------------------------------------------

def normalize_kalshi_overtime(mk: dict) -> tuple:
    """mk: one raw KXNCAAFOT market dict - part of a LADDER (>=1..>=6
    overtime periods), unlike MLB's single extras proposition. `line` is
    canonicalized as n - 0.5 so it's directly comparable to Polymarket
    US's own `line` field (which is always 0.5, since Polymarket US only
    ever lists the ">= 1" line - see module docstring)."""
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

    line = rules["n"] - 0.5
    floor_strike = _num(mk.get("floor_strike"))
    if floor_strike is not None and abs(floor_strike - rules["n"]) > 1e-9:
        return None, Reject(
            "kalshi", ticker,
            f"rules_primary n {rules['n']} != floor_strike {floor_strike}")

    strike_type = (mk.get("strike_type") or "").lower()
    if strike_type and strike_type != "greater_or_equal":
        return None, Reject("kalshi", ticker,
                            f"unexpected strike_type {strike_type!r} - not a "
                            f"plain 'at least N' contract, refusing to guess "
                            f"the shape")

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

    ot = NormalizedOvertime(
        venue="kalshi", sport=SPORT, game_date=rules["date"], away=away,
        home=home, line=line, event_ref=ticker, sides=sides,
        match_key=_ot_match_key(rules["date"], away, home, line),
        game_key=_ot_game_key(rules["date"], away, home, line),
        flags=flags, raw={"market": mk},
    )
    return ot, None


def normalize_polymarket_overtime(entry: dict) -> tuple:
    """entry: one {"event", "market", "bbo"} dict from
    polymarket_client.list_cfb_overtimes(). `long` = Yes (overtime
    happens), same Over/Under-style convention as total. Description here
    names teams by SCHOOL NAME (like team total, unlike spread/total/
    winner) - confirmed live - but no team is extracted from it; it's used
    only for the date cross-check, same as MLB's extras."""
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != polymarket_client.CFB_OVERTIME_TYPE:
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
    if line is None:
        return None, Reject(VENUE_PM, ref, "market has no `line` field")

    desc = market.get("description") or ""
    parsed = _parse_polymarket_ot_description(desc)
    if not parsed:
        return None, Reject(VENUE_PM, ref,
                            "description did not match expected overtime wording")

    # Overtime's sides carry no team tag either (Yes/No) - same bridge as total.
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
        home=home, line=line, event_ref=ref, sides=sides,
        match_key=_ot_match_key(game_date, away, home, line),
        game_key=_ot_game_key(game_date, away, home, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period in ("", "NS") else period, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return ot, None


# --------------------------------------------------------------------------
# top-level ingest
# --------------------------------------------------------------------------

def ingest(kalshi_markets: list | None = None,
          polymarket_games: list | None = None, *,
          today: date | None = None,
          max_days_ahead: int | None = None,
          relevant_match_keys: set | None = None) -> IngestResult:
    """`relevant_match_keys`: see ingest_spreads()'s docstring - identical
    "only fetch a Polymarket price for a market actually worth pricing"
    design, added 2026-09-21."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_CFB_GAME_SERIES_TICKER, status="open")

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
        raw_entries = polymarket_client.list_cfb_games(max_days_ahead, fetch_prices=False)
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
    """`relevant_match_keys`: see ingest_spreads()'s docstring."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_CFB_TOTAL_SERIES_TICKER, status="open")

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        total, reject = normalize_kalshi_total(mk)
        if total:
            kalshi_out.append(total)
        else:
            rejects.append(reject)

    if polymarket_totals is None:
        raw_entries = polymarket_client.list_cfb_totals(max_days_ahead, fetch_prices=False)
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
    """
    `relevant_match_keys` (added 2026-09-21, Michael: "lets fix this
    completely"): only meaningful when `polymarket_spreads` is left None
    (the real production path, not a test injecting its own pre-fetched
    list) - see bot/polymarket_price_filter.py's module docstring for the
    full design. Kalshi is ALWAYS ingested first and its own match_keys
    are ALWAYS kept; this parameter lets a caller (bot/ev_registry.py's
    +EV wrapper) ALSO keep Polymarket markets that have real sharp-book
    coverage but no Kalshi counterpart, so switching this on never
    silently drops a genuine +EV-only opportunity.
    """
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_CFB_SPREAD_SERIES_TICKER, status="open")

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        spread, reject = normalize_kalshi_spread(mk)
        if spread:
            kalshi_out.append(spread)
        else:
            rejects.append(reject)

    if polymarket_spreads is None:
        # Real production path: metadata-only fetch (no price yet), then
        # only price the markets actually worth pricing.
        raw_entries = polymarket_client.list_cfb_spreads(max_days_ahead, fetch_prices=False)
        poly_out, poly_rejects = polymarket_price_filter.filter_and_price(
            raw_entries, normalize_polymarket_spread, kalshi_out, relevant_match_keys)
        rejects.extend(poly_rejects)
    else:
        # A caller supplied its own (already-priced) list directly - e.g.
        # a test fixture, or a caller with a specific reason to bypass
        # filtering - used exactly as given, unchanged from before this
        # function had a filtering path at all.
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
    """`relevant_match_keys`: see ingest_spreads()'s docstring."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_CFB_TEAM_TOTAL_SERIES_TICKER, status="open")

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        total, reject = normalize_kalshi_team_total(mk)
        if total:
            kalshi_out.append(total)
        else:
            rejects.append(reject)

    if polymarket_team_totals is None:
        raw_entries = polymarket_client.list_cfb_team_totals(max_days_ahead, fetch_prices=False)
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
    """`relevant_match_keys`: see ingest_spreads()'s docstring. Overtime has
    no sharp-book coverage at all (see the arb architecture bullet in
    CLAUDE.md), so in practice this always stays None for this family -
    the Kalshi-match filtering alone still applies."""
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=config.KALSHI_CFB_OVERTIME_SERIES_TICKER, status="open")

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        ot, reject = normalize_kalshi_overtime(mk)
        if ot:
            kalshi_out.append(ot)
        else:
            rejects.append(reject)

    if polymarket_overtimes is None:
        raw_entries = polymarket_client.list_cfb_overtimes(max_days_ahead, fetch_prices=False)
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
