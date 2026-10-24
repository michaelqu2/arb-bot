"""
NFL period markets — 1st/2nd/3rd/4th Quarter and 2nd Half, a fifth-through-
ninth set of NFL market WINDOWS, added 2026-09-13 (Michael: "can you add
more market to the nfl", after the 1st-Half build). Same winner/spread/
total shape 1st Half already has (bot/nfl_ingest.py), extended to cover
every other period-scoped window both venues expose.

Built as ONE parametrized module instead of five more near-duplicate
blocks in nfl_ingest.py, because live data confirmed the underlying
wording is uniform across periods modulo a small, explicit set of
substitutions - the period phrase itself, and an "(excluding overtime)"
clause present ONLY for 4th Quarter and 2nd Half (confirmed on BOTH
venues: Kalshi says "(excluding overtime)" inline, Polymarket US adds a
separate sentence, "Overtime is not included if played.") - a 4th-quarter
or 2nd-half score would otherwise be ambiguous with OT, 1st/2nd/3rd
Quarter have no such ambiguity and confirmed live to lack the clause
entirely. Every other family here (1st Half, MLB's F5, CFB, full-game
NFL) is hand-written per family on purpose, matching this codebase's
established style of duplicating rather than abstracting so each
family's regex/tests are independently verifiable; the period families
break that pattern deliberately because five periods sharing byte-for-
byte identical structure (verified live below) made five more ~600-line
copies pure repetition risk (a regex fixed in one copy and forgotten in
another) rather than genuine independence.

Confirmed live 2026-09-13, for every one of the five periods:
  - Kalshi's real winner ticker is <PERIOD> (e.g. KXNFL2Q), NOT
    <PERIOD>WINNER (e.g. KXNFL2QWINNER) - the *WINNER series exist but
    are permanently empty, the same trap 1st Half's KXNFL1HWINNER had.
  - Winner is a THREE-outcome proposition (team/team/tie) exactly like
    1st Half, for the same reason (any bounded period can end level).
  - Kalshi's rules_secondary is byte-identical in shape across all three
    sibling winner markets in one event (checked directly for 2Q/3Q/4Q/
    2H, not just assumed from 1st Half's precedent) - so, like 1st Half,
    no outcome-based branching is needed in the resolution check.
  - Total is COMBINED on Polymarket US (`football_game_<period>_total`),
    never team-scoped - unlike 1st Half, none of these five periods has
    a matching per-period team-total series on Kalshi, so there is no
    team-total family here at all (1st Half's team total stays 1st-Half-
    only).
  - Spread's covering team decodes exactly like every other NFL spread
    family: description names the team by full "City Mascot" text,
    resolved directly via nfl_teams.resolve(), same pos/neg-reads-
    backwards gotcha, same decode mechanics.
  - Kalshi's rules text has a genuine, confirmed-live double-space quirk
    ("...in the 1st Quarter  of the...") on some periods/families - every
    regex below uses `\\s+`/`\\s*` around the period phrase rather than a
    literal single space, so this doesn't cause a silent parse failure.
  - Winner's Kalshi "yes"-clause case varies ("2nd Half" vs "2nd half" in
    different market fields for the SAME period) - every regex below is
    case-insensitive (re.I) rather than assuming one case.

Two independently-verified per-period fees: Kalshi's five extra winner/
spread/total series pairs (KXNFL1Q/2Q/3Q/4Q/2H and their SPREAD/TOTAL
siblings) all report the same `fee_multiplier: 1` as every other NFL
series; Polymarket US's period market objects all expose
`feeCoefficient: 0.06` too - `compute_nfl_fees()` applies unchanged.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime

from . import config, kalshi_client, polymarket_client
from . import pm_spread_wording
from .nfl_teams import resolve
from .nfl_ingest import (
    VENUE_PM, SPORT, Reject, SpreadSide, TotalSide, FIRST_HALF_TIE as TIE,
    _num, _money, _event_team_names, _pm_side_team, _kalshi_ticker_date,
    _parse_iso_utc, _MONTHS, _TICKER_MONTHS, _ET,
)
from .nfl_resolution import _check_kalshi_text, _check_poly_text, _LFMP_RE
from .arb_scanner import compute_nfl_fees

# --------------------------------------------------------------------------
# period metadata — the one place each period's wording/tickers/types live
# --------------------------------------------------------------------------

PERIODS: dict[str, dict] = {
    "1q": dict(
        label="1st Quarter", kalshi_phrase="1st Quarter", pm_phrase="first quarter",
        pm_slug="1q", overtime_excluded=False,
        kalshi_winner_ticker=config.KALSHI_NFL_1Q_WINNER_SERIES_TICKER,
        kalshi_spread_ticker=config.KALSHI_NFL_1Q_SPREAD_SERIES_TICKER,
        kalshi_total_ticker=config.KALSHI_NFL_1Q_TOTAL_SERIES_TICKER,
        pm_winner_type="football_team_first_quarter_winner",
        pm_spread_type="football_team_first_quarter_spread",
        pm_total_type="football_game_first_quarter_total",
    ),
    "2q": dict(
        label="2nd Quarter", kalshi_phrase="2nd Quarter", pm_phrase="second quarter",
        pm_slug="2q", overtime_excluded=False,
        kalshi_winner_ticker=config.KALSHI_NFL_2Q_WINNER_SERIES_TICKER,
        kalshi_spread_ticker=config.KALSHI_NFL_2Q_SPREAD_SERIES_TICKER,
        kalshi_total_ticker=config.KALSHI_NFL_2Q_TOTAL_SERIES_TICKER,
        pm_winner_type="football_team_second_quarter_winner",
        pm_spread_type="football_team_second_quarter_spread",
        pm_total_type="football_game_second_quarter_total",
    ),
    "3q": dict(
        label="3rd Quarter", kalshi_phrase="3rd Quarter", pm_phrase="third quarter",
        pm_slug="3q", overtime_excluded=False,
        kalshi_winner_ticker=config.KALSHI_NFL_3Q_WINNER_SERIES_TICKER,
        kalshi_spread_ticker=config.KALSHI_NFL_3Q_SPREAD_SERIES_TICKER,
        kalshi_total_ticker=config.KALSHI_NFL_3Q_TOTAL_SERIES_TICKER,
        pm_winner_type="football_team_third_quarter_winner",
        pm_spread_type="football_team_third_quarter_spread",
        pm_total_type="football_game_third_quarter_total",
    ),
    "4q": dict(
        label="4th Quarter", kalshi_phrase="4th Quarter", pm_phrase="fourth quarter",
        pm_slug="4q", overtime_excluded=True,
        kalshi_winner_ticker=config.KALSHI_NFL_4Q_WINNER_SERIES_TICKER,
        kalshi_spread_ticker=config.KALSHI_NFL_4Q_SPREAD_SERIES_TICKER,
        kalshi_total_ticker=config.KALSHI_NFL_4Q_TOTAL_SERIES_TICKER,
        pm_winner_type="football_team_fourth_quarter_winner",
        pm_spread_type="football_team_fourth_quarter_spread",
        pm_total_type="football_game_fourth_quarter_total",
    ),
    "2h": dict(
        label="2nd Half", kalshi_phrase="2nd Half", pm_phrase="second half",
        pm_slug="2h", overtime_excluded=True,
        kalshi_winner_ticker=config.KALSHI_NFL_2H_WINNER_SERIES_TICKER,
        kalshi_spread_ticker=config.KALSHI_NFL_2H_SPREAD_SERIES_TICKER,
        kalshi_total_ticker=config.KALSHI_NFL_2H_TOTAL_SERIES_TICKER,
        pm_winner_type="football_team_second_half_winner",
        pm_spread_type="football_team_second_half_spread",
        pm_total_type="football_game_second_half_total",
    ),
}


def _kalshi_winner_re(phrase):
    return re.compile(
        rf"If (?P<yes>.+?) wins the {re.escape(phrase)}(?:\s*\(excluding overtime\))?"
        rf"\s+of the (?P<away>.+?) vs (?P<home>.+?) Pro Football game "
        rf"originally scheduled for "
        rf"(?P<month>[A-Z][a-z]{{2}}) (?P<day>\d{{1,2}}), (?P<year>\d{{4}})",
        re.I)


def _kalshi_spread_re(phrase):
    return re.compile(
        rf"If (?P<team>.+?) wins by more than (?P<line>\d+(?:\.5)?) points in "
        rf"the {re.escape(phrase)}(?:\s*\(excluding overtime\))?\s+of the "
        rf"(?P<away>.+?) vs (?P<home>.+?) Pro Football game originally "
        rf"scheduled for "
        rf"(?P<month>[A-Z][a-z]{{2}}) (?P<day>\d{{1,2}}), (?P<year>\d{{4}})",
        re.I)


def _kalshi_total_re(phrase):
    return re.compile(
        rf"If .+? and .+? collectively score more than (?P<line>\d+(?:\.5)?) "
        rf"points in the {re.escape(phrase)}(?:\s*\(excluding overtime\))?\s+of "
        rf"the (?P<away>.+?) vs (?P<home>.+?) Pro Football game originally "
        rf"scheduled for "
        rf"(?P<month>[A-Z][a-z]{{2}}) (?P<day>\d{{1,2}}), (?P<year>\d{{4}})",
        re.I)


def _pm_winner_desc_re(phrase):
    return re.compile(
        # 2026-10-09: reworded live from "settle to the winner of the <period>
        # in ..." to "settle to the team that scores more points in the
        # <period> of the ...".
        rf"settle to the team that scores more points in the "
        rf"{re.escape(phrase)} of the .+? vs .+? "
        rf"professional football game scheduled for "
        rf"(?P<month>[A-Za-z]{{3}}) (?P<day>\d{{1,2}}), (?P<year>\d{{4}})",
        re.I)


def _pm_spread_desc_re(phrase):
    return re.compile(
        rf"settle to Yes if (?P<team>.+?) outscores .+? by more than "
        rf"(?P<line>\d+(?:\.5)?) points in the {re.escape(phrase)} of the "
        rf".+? vs .+? professional football game scheduled for "
        rf"(?P<month>[A-Za-z]{{3}}) (?P<day>\d{{1,2}}), (?P<year>\d{{4}})",
        re.I)


def _pm_total_desc_re(phrase):
    return re.compile(
        rf"settle to Yes if .+? and .+? combine for over "
        rf"(?P<line>\d+(?:\.5)?) points in the {re.escape(phrase)} of the "
        rf".+? vs .+? professional football game scheduled for "
        rf"(?P<month>[A-Za-z]{{3}}) (?P<day>\d{{1,2}}), (?P<year>\d{{4}})",
        re.I)


def _pm_winner_slug_re(slug):
    return re.compile(
        rf"^atc-nfl-([a-z0-9]+)-([a-z0-9]+)-(\d{{4}})-(\d{{2}})-(\d{{2}})-winner-"
        rf"{re.escape(slug)}-([a-z0-9]+|draw)$")


def _pm_spread_slug_re(slug):
    return re.compile(
        rf"^asc-nfl-([a-z0-9]+)-([a-z0-9]+)-(\d{{4}})-(\d{{2}})-(\d{{2}})-"
        rf"{re.escape(slug)}-(pos|neg)-.+$")


def _pm_total_slug_re(slug):
    return re.compile(
        rf"^tsc-nfl-([a-z0-9]+)-([a-z0-9]+)-(\d{{4}})-(\d{{2}})-(\d{{2}})-"
        rf"{re.escape(slug)}-.+$")


for _key, _meta in PERIODS.items():
    _meta["kalshi_winner_re"] = _kalshi_winner_re(_meta["kalshi_phrase"])
    _meta["kalshi_spread_re"] = _kalshi_spread_re(_meta["kalshi_phrase"])
    _meta["kalshi_total_re"] = _kalshi_total_re(_meta["kalshi_phrase"])
    _meta["pm_winner_desc_re"] = _pm_winner_desc_re(_meta["pm_phrase"])
    _meta["pm_spread_desc_re"] = _pm_spread_desc_re(_meta["pm_phrase"])
    _meta["pm_total_desc_re"] = _pm_total_desc_re(_meta["pm_phrase"])
    _meta["pm_winner_slug_re"] = _pm_winner_slug_re(_meta["pm_slug"])
    _meta["pm_spread_slug_re"] = _pm_spread_slug_re(_meta["pm_slug"])
    _meta["pm_total_slug_re"] = _pm_total_slug_re(_meta["pm_slug"])


def _parse_kalshi_date(m) -> date | None:
    month = _TICKER_MONTHS.get(m.group("month").upper()[:3])
    if not month:
        return None
    try:
        return date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None


def _parse_poly_date(m) -> date | None:
    month = _MONTHS.get(m.group("month")[:3].title())
    if not month:
        return None
    try:
        return date(int(m.group("year")), month, int(m.group("day")))
    except ValueError:
        return None


def _win_match_key(period, game_date, a, b, outcome) -> str:
    lo, hi = sorted((a, b))
    return f"nfl{period}win|{game_date.isoformat()}|{lo}-{hi}|{outcome}"


def _win_game_key(period, game_date, away, home, outcome) -> str:
    return f"nfl{period}win|{game_date.isoformat()}|{away}@{home}|{outcome}"


def _spread_match_key(period, game_date, team, line) -> str:
    return f"nfl{period}spread|{game_date.isoformat()}|{team}|{line}"


def _spread_game_key(period, game_date, away, home, team, line) -> str:
    return f"nfl{period}spread|{game_date.isoformat()}|{away}@{home}|{team}|{line}"


def _total_match_key(period, game_date, a, b, line) -> str:
    lo, hi = sorted((a, b))
    return f"nfl{period}total|{game_date.isoformat()}|{lo}-{hi}|{line}"


def _total_game_key(period, game_date, away, home, line) -> str:
    return f"nfl{period}total|{game_date.isoformat()}|{away}@{home}|{line}"


# --------------------------------------------------------------------------
# canonical records — one dataclass per shape, `period` distinguishes which
# of the five windows a given record is about; match_key/game_key fold the
# period into the namespace so e.g. 1Q and 3Q records can never collide.
# --------------------------------------------------------------------------

@dataclass
class NormalizedPeriodWinner:
    venue: str
    sport: str
    period: str
    game_date: date
    away: str
    home: str
    outcome: str                      # canonical team code | TIE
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
class NormalizedPeriodSpread:
    venue: str
    sport: str
    period: str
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
    cover_is_long: bool | None = None

    def two_sided(self) -> bool:
        return len(self.sides) == 2 and all(
            s.ask is not None for s in self.sides.values())


@dataclass
class NormalizedPeriodTotal:
    venue: str
    sport: str
    period: str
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
class PeriodIngestResult:
    kalshi: list
    polymarket: list
    rejects: list

    def all_records(self) -> list:
        return self.kalshi + self.polymarket


@dataclass
class MatchReject:
    match_key: str
    reason: str


# --------------------------------------------------------------------------
# normalization: winner (three-way: away / home / tie)
# --------------------------------------------------------------------------

def normalize_kalshi_period_winner(mk: dict, period: str) -> tuple:
    meta = PERIODS[period]
    ticker = mk.get("ticker", "?")
    m = meta["kalshi_winner_re"].search(mk.get("rules_primary", "") or "")
    if not m:
        return None, Reject("kalshi", ticker,
                            f"rules_primary did not match expected {meta['label']} "
                            f"winner wording")
    game_date = _parse_kalshi_date(m)
    if game_date is None:
        return None, Reject("kalshi", ticker, "bad date in rules_primary")

    away = resolve(m.group("away"))
    home = resolve(m.group("home"))
    if not (away and home):
        return None, Reject(
            "kalshi", ticker,
            f"unresolved team name(s): away={m.group('away')!r} "
            f"home={m.group('home')!r}")
    if away == home:
        return None, Reject("kalshi", ticker, f"away == home ({away})")

    yes_text = m.group("yes").strip()
    if yes_text.lower() == "neither team":
        outcome = TIE
    else:
        outcome = resolve(yes_text)
        if not outcome:
            return None, Reject("kalshi", ticker,
                                f"unresolved outcome team: {yes_text!r}")
        if outcome not in (away, home):
            return None, Reject(
                "kalshi", ticker,
                f"outcome team {outcome} is neither side ({away}/{home})")

    event_ticker = mk.get("event_ticker", "")
    ticker_date, _blob = _kalshi_ticker_date(event_ticker)
    if ticker_date is not None and ticker_date != game_date:
        return None, Reject(
            "kalshi", ticker,
            f"ticker date {ticker_date} != rules_primary date {game_date}")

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

    result = NormalizedPeriodWinner(
        venue="kalshi", sport=SPORT, period=period, game_date=game_date,
        away=away, home=home, outcome=outcome, event_ref=ticker, sides=sides,
        match_key=_win_match_key(period, game_date, away, home, outcome),
        game_key=_win_game_key(period, game_date, away, home, outcome),
        flags=flags, raw={"market": mk},
    )
    return result, None


def normalize_polymarket_period_winner(entry: dict, period: str) -> tuple:
    meta = PERIODS[period]
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != meta["pm_winner_type"]:
        return None, Reject(VENUE_PM, ref,
                            f"not a {meta['label']} winner market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = meta["pm_winner_slug_re"].match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref,
                            f"unexpected {meta['label']} winner slug shape: {ref!r}")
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
        outcome = TIE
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
    m = meta["pm_winner_desc_re"].search(desc)
    if not m:
        return None, Reject(VENUE_PM, ref,
                            f"description did not match expected {meta['label']} "
                            f"winner wording")
    desc_date = _parse_poly_date(m)
    if desc_date is None:
        return None, Reject(VENUE_PM, ref, "bad date in description")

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
    if game_date != desc_date:
        return None, Reject(
            VENUE_PM, ref,
            f"description date {desc_date} != slug/start date {game_date}")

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

    period_state = (event.get("period") or "").strip()
    result = NormalizedPeriodWinner(
        venue=VENUE_PM, sport=SPORT, period=period, game_date=game_date,
        away=away, home=home, outcome=outcome, event_ref=ref, sides=sides,
        match_key=_win_match_key(period, game_date, away, home, outcome),
        game_key=_win_game_key(period, game_date, away, home, outcome),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period_state in ("", "NS") else period_state, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return result, None


# --------------------------------------------------------------------------
# normalization: spread
# --------------------------------------------------------------------------

def normalize_kalshi_period_spread(mk: dict, period: str) -> tuple:
    meta = PERIODS[period]
    ticker = mk.get("ticker", "?")
    m = meta["kalshi_spread_re"].search(mk.get("rules_primary", "") or "")
    if not m:
        return None, Reject("kalshi", ticker,
                            f"rules_primary did not match expected {meta['label']} "
                            f"spread wording")
    game_date = _parse_kalshi_date(m)
    if game_date is None:
        return None, Reject("kalshi", ticker, "bad date in rules_primary")

    team = resolve(m.group("team"))
    away = resolve(m.group("away"))
    home = resolve(m.group("home"))
    if not (team and away and home):
        return None, Reject(
            "kalshi", ticker,
            f"unresolved team name(s): team={m.group('team')!r} "
            f"away={m.group('away')!r} home={m.group('home')!r}")
    if away == home:
        return None, Reject("kalshi", ticker, f"away == home ({away})")
    if team not in (away, home):
        return None, Reject(
            "kalshi", ticker,
            f"covering team {team} is neither side ({away}/{home})")

    line = float(m.group("line"))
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
    if ticker_date is not None and ticker_date != game_date:
        return None, Reject(
            "kalshi", ticker,
            f"ticker date {ticker_date} != rules_primary date {game_date}")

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

    spread = NormalizedPeriodSpread(
        venue="kalshi", sport=SPORT, period=period, game_date=game_date,
        away=away, home=home, team=team, line=line, event_ref=ticker, sides=sides,
        match_key=_spread_match_key(period, game_date, team, line),
        game_key=_spread_game_key(period, game_date, away, home, team, line),
        flags=flags, raw={"market": mk},
    )
    return spread, None


def normalize_polymarket_period_spread(entry: dict, period: str) -> tuple:
    meta = PERIODS[period]
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != meta["pm_spread_type"]:
        return None, Reject(VENUE_PM, ref,
                            f"not a {meta['label']} spread market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = meta["pm_spread_slug_re"].match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref,
                            f"unexpected {meta['label']} spread slug shape: {ref!r}")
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

    desc = market.get("description") or ""
    # Which team must cover - decoded from the "covers a +/-L point spread
    # in the <period> of" wording (2026-10-09) AND cross-checked against
    # each physical side's own signed line; see bot/pm_spread_wording.py.
    info, why = pm_spread_wording.decode(
        market, "point", scope=rf" in the {meta['pm_phrase']} of the ",
        same_team=lambda subj, side: resolve(subj) is not None
        and resolve(subj) == _pm_side_team(side))
    if info is None:
        return None, Reject(VENUE_PM, ref, why)
    cover_is_long = info["cover_is_long"]
    team = slug_away if cover_is_long else slug_home

    line = info["line"]
    struct_line = _num(market.get("line"))
    if struct_line is not None and abs(abs(struct_line) - line) > 1e-9:
        return None, Reject(
            VENUE_PM, ref,
            f"description line {line} != market line {struct_line}")

    desc_date = info["date"]
    if desc_date is None:
        return None, Reject(VENUE_PM, ref, "bad date in description")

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
    if game_date != desc_date:
        return None, Reject(
            VENUE_PM, ref,
            f"description date {desc_date} != slug/start date {game_date}")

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

    period_state = (event.get("period") or "").strip()
    spread = NormalizedPeriodSpread(
        venue=VENUE_PM, sport=SPORT, period=period, game_date=game_date,
        away=slug_away, home=slug_home, team=team, line=line, event_ref=ref,
        sides=sides,
        match_key=_spread_match_key(period, game_date, team, line),
        game_key=_spread_game_key(period, game_date, slug_away, slug_home, team, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period_state in ("", "NS") else period_state, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
        cover_is_long=cover_is_long,
    )
    return spread, None


# --------------------------------------------------------------------------
# normalization: total (combined score, Over/Under)
# --------------------------------------------------------------------------

def normalize_kalshi_period_total(mk: dict, period: str) -> tuple:
    meta = PERIODS[period]
    ticker = mk.get("ticker", "?")
    m = meta["kalshi_total_re"].search(mk.get("rules_primary", "") or "")
    if not m:
        return None, Reject("kalshi", ticker,
                            f"rules_primary did not match expected {meta['label']} "
                            f"total wording")
    game_date = _parse_kalshi_date(m)
    if game_date is None:
        return None, Reject("kalshi", ticker, "bad date in rules_primary")

    away = resolve(m.group("away"))
    home = resolve(m.group("home"))
    if not (away and home):
        return None, Reject(
            "kalshi", ticker,
            f"unresolved team name(s): away={m.group('away')!r} "
            f"home={m.group('home')!r}")
    if away == home:
        return None, Reject("kalshi", ticker, f"away == home ({away})")

    line = float(m.group("line"))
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
    if ticker_date is not None and ticker_date != game_date:
        return None, Reject(
            "kalshi", ticker,
            f"ticker date {ticker_date} != rules_primary date {game_date}")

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

    total = NormalizedPeriodTotal(
        venue="kalshi", sport=SPORT, period=period, game_date=game_date,
        away=away, home=home, line=line, event_ref=ticker, sides=sides,
        match_key=_total_match_key(period, game_date, away, home, line),
        game_key=_total_game_key(period, game_date, away, home, line),
        flags=flags, raw={"market": mk},
    )
    return total, None


def normalize_polymarket_period_total(entry: dict, period: str) -> tuple:
    meta = PERIODS[period]
    event = entry.get("event", {})
    market = entry.get("market", {})
    bbo = entry.get("bbo") or {}
    ref = market.get("slug") or "?"

    if market.get("sportsMarketType") != meta["pm_total_type"]:
        return None, Reject(VENUE_PM, ref,
                            f"not a {meta['label']} total market: "
                            f"{market.get('sportsMarketType')!r}")

    slug_match = meta["pm_total_slug_re"].match(ref)
    if not slug_match:
        return None, Reject(VENUE_PM, ref,
                            f"unexpected {meta['label']} total slug shape: {ref!r}")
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
    m = meta["pm_total_desc_re"].search(desc)
    if not m:
        return None, Reject(VENUE_PM, ref,
                            f"description did not match expected {meta['label']} "
                            f"total wording")
    if abs(float(m.group("line")) - line) > 1e-9:
        return None, Reject(
            VENUE_PM, ref,
            f"description line {m.group('line')} != market line {line}")

    desc_date = _parse_poly_date(m)
    if desc_date is None:
        return None, Reject(VENUE_PM, ref, "bad date in description")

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
    if game_date != desc_date:
        return None, Reject(
            VENUE_PM, ref,
            f"description date {desc_date} != slug/start date {game_date}")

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

    period_state = (event.get("period") or "").strip()
    total = NormalizedPeriodTotal(
        venue=VENUE_PM, sport=SPORT, period=period, game_date=game_date,
        away=away, home=home, line=line, event_ref=ref, sides=sides,
        match_key=_total_match_key(period, game_date, away, home, line),
        game_key=_total_game_key(period, game_date, away, home, line),
        scheduled_text=event.get("startTime"), start_utc=start_utc,
        live_state="" if period_state in ("", "NS") else period_state, flags=flags,
        raw={"event": event, "market": market, "bbo": bbo},
    )
    return total, None


# --------------------------------------------------------------------------
# top-level ingest
# --------------------------------------------------------------------------

def ingest_period_winners(period: str, kalshi_markets: list | None = None,
                          polymarket_winners: list | None = None, *,
                          max_days_ahead: int | None = None) -> PeriodIngestResult:
    meta = PERIODS[period]
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=meta["kalshi_winner_ticker"], status="open")
    if polymarket_winners is None:
        polymarket_winners = polymarket_client.list_nfl_period_markets(
            max_days_ahead, meta["pm_winner_type"])

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        winner, reject = normalize_kalshi_period_winner(mk, period)
        if winner:
            kalshi_out.append(winner)
        else:
            rejects.append(reject)

    poly_out = []
    for entry in polymarket_winners:
        winner, reject = normalize_polymarket_period_winner(entry, period)
        if winner:
            poly_out.append(winner)
        else:
            rejects.append(reject)

    return PeriodIngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def ingest_period_spreads(period: str, kalshi_markets: list | None = None,
                          polymarket_spreads: list | None = None, *,
                          max_days_ahead: int | None = None) -> PeriodIngestResult:
    meta = PERIODS[period]
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=meta["kalshi_spread_ticker"], status="open")
    if polymarket_spreads is None:
        polymarket_spreads = polymarket_client.list_nfl_period_markets(
            max_days_ahead, meta["pm_spread_type"])

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        spread, reject = normalize_kalshi_period_spread(mk, period)
        if spread:
            kalshi_out.append(spread)
        else:
            rejects.append(reject)

    poly_out = []
    for entry in polymarket_spreads:
        spread, reject = normalize_polymarket_period_spread(entry, period)
        if spread:
            poly_out.append(spread)
        else:
            rejects.append(reject)

    return PeriodIngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


def ingest_period_totals(period: str, kalshi_markets: list | None = None,
                         polymarket_totals: list | None = None, *,
                         max_days_ahead: int | None = None) -> PeriodIngestResult:
    meta = PERIODS[period]
    if kalshi_markets is None:
        kalshi_markets = kalshi_client.list_markets(
            series_ticker=meta["kalshi_total_ticker"], status="open")
    if polymarket_totals is None:
        polymarket_totals = polymarket_client.list_nfl_period_markets(
            max_days_ahead, meta["pm_total_type"])

    kalshi_out, rejects = [], []
    for mk in kalshi_markets:
        total, reject = normalize_kalshi_period_total(mk, period)
        if total:
            kalshi_out.append(total)
        else:
            rejects.append(reject)

    poly_out = []
    for entry in polymarket_totals:
        total, reject = normalize_polymarket_period_total(entry, period)
        if total:
            poly_out.append(total)
        else:
            rejects.append(reject)

    return PeriodIngestResult(kalshi=kalshi_out, polymarket=poly_out, rejects=rejects)


# --------------------------------------------------------------------------
# resolution — expected-text sets built per period from PERIODS metadata,
# reusing nfl_resolution.py's shared _check_kalshi_text/_check_poly_text.
# --------------------------------------------------------------------------

def _kalshi_winner_expected(period: str) -> dict:
    meta = PERIODS[period]
    expected = {
        f"{meta['label']} result payout phrasing": re.compile(
            rf"(wins the {re.escape(meta['kalshi_phrase'])}|neither team wins "
            rf"the {re.escape(meta['kalshi_phrase'])}) .+? vs .+? Pro Football "
            rf"game originally scheduled for", re.I),
        "tie resolves the Tie strike, not team strikes": re.compile(
            r"all team strikes resolve to No and the Tie strike resolves to Yes",
            re.I),
    }
    if meta["overtime_excluded"]:
        expected["excludes overtime"] = re.compile(r"excluding overtime", re.I)
    return expected


def _poly_winner_expected(period: str) -> dict:
    meta = PERIODS[period]
    expected = {
        "settles to winner of the period": re.compile(
            rf"settle to the team that scores more points in the "
            rf"{re.escape(meta['pm_phrase'])}", re.I),
        "tie -> settle to Tie": re.compile(
            r"same number of points.*?settle to Tie", re.I | re.S),
        # two weeks since 2026-10-09 - see bot/nfl_resolution.py
        "2-day or 2-week replay window": re.compile(r"within two (?:days|weeks)", re.I),
        "past window -> LFMP": _LFMP_RE,
    }
    if meta["overtime_excluded"]:
        expected["excludes overtime"] = re.compile(
            r"overtime is not included", re.I)
    return expected


def _kalshi_spread_expected(period: str) -> dict:
    meta = PERIODS[period]
    return {
        f"{meta['label']} points-line payout phrasing": re.compile(
            rf"wins by more than .+? points in the {re.escape(meta['kalshi_phrase'])}"
            rf"(?:\s*\(excluding overtime\))?\s+of the .+? vs .+? Pro Football "
            rf"game originally scheduled for", re.I),
    }


def _poly_spread_expected(period: str) -> dict:
    meta = PERIODS[period]
    expected = {
        "settles Yes on covering": re.compile(
            rf"settle to yes if .+? covers? an? [+-]\d+(?:\.\d+)? point spread "
            rf"in the {re.escape(meta['pm_phrase'])}", re.I),
        # two weeks since 2026-10-09 - see bot/nfl_resolution.py
        "2-day or 2-week replay window": re.compile(r"within two (?:days|weeks)", re.I),
        "past window -> LFMP": _LFMP_RE,
    }
    if meta["overtime_excluded"]:
        expected["excludes overtime"] = re.compile(
            r"overtime is not included", re.I)
    return expected


def _kalshi_total_expected(period: str) -> dict:
    meta = PERIODS[period]
    return {
        f"{meta['label']} combined-points payout phrasing": re.compile(
            rf"collectively score more than .+? points in the "
            rf"{re.escape(meta['kalshi_phrase'])}(?:\s*\(excluding overtime\))?"
            rf"\s+of the .+? vs .+? Pro Football game originally scheduled for",
            re.I),
    }


def _poly_total_expected(period: str) -> dict:
    meta = PERIODS[period]
    expected = {
        "settles Yes on combined points": re.compile(
            rf"settle to yes if .+? and .+? combine for over .+? points in "
            rf"the {re.escape(meta['pm_phrase'])}", re.I),
        # two weeks since 2026-10-09 - see bot/nfl_resolution.py
        "2-day or 2-week replay window": re.compile(r"within two (?:days|weeks)", re.I),
        "past window -> LFMP": _LFMP_RE,
    }
    if meta["overtime_excluded"]:
        expected["excludes overtime"] = re.compile(
            r"overtime is not included", re.I)
    return expected


def _kalshi_rules_text(record) -> str:
    raw = record.raw or {}
    market = raw.get("market", {})
    return "\n".join([market.get("rules_primary", "") or "",
                      market.get("rules_secondary", "") or ""]).strip()


def _poly_rules_text(record) -> str:
    raw = record.raw or {}
    return (raw.get("market", {}).get("description") or "").strip()


def period_winner_resolution_mismatch_flags(kalshi_winner, polymarket_winner,
                                            period: str) -> list:
    label = f"{PERIODS[period]['label']} winner"
    flags: list = []
    flags.extend(_check_kalshi_text(
        _kalshi_rules_text(kalshi_winner), _kalshi_winner_expected(period), label))
    flags.extend(_check_poly_text(
        _poly_rules_text(polymarket_winner), _poly_winner_expected(period), label))
    return flags


def period_spread_resolution_mismatch_flags(kalshi_spread, polymarket_spread,
                                            period: str) -> list:
    label = f"{PERIODS[period]['label']} spread"
    flags: list = []
    flags.extend(_check_kalshi_text(
        _kalshi_rules_text(kalshi_spread), _kalshi_spread_expected(period), label))
    flags.extend(_check_poly_text(
        _poly_rules_text(polymarket_spread), _poly_spread_expected(period), label))
    return flags


def period_total_resolution_mismatch_flags(kalshi_total, polymarket_total,
                                           period: str) -> list:
    label = f"{PERIODS[period]['label']} total"
    flags: list = []
    flags.extend(_check_kalshi_text(
        _kalshi_rules_text(kalshi_total), _kalshi_total_expected(period), label))
    flags.extend(_check_poly_text(
        _poly_rules_text(polymarket_total), _poly_total_expected(period), label))
    return flags


# --------------------------------------------------------------------------
# matcher
#
# REAL BUG found and fixed 2026-09-14, discovered in tennis but confirmed
# to apply here identically: `record.flags` (set once by this module's own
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
class MatchedPeriodWinner:
    period: str
    match_key: str
    game_date: date
    away: str
    home: str
    outcome: str
    kalshi: NormalizedPeriodWinner
    polymarket: NormalizedPeriodWinner
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return _win_game_key(self.period, self.game_date, self.away, self.home,
                             self.outcome)

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def period_winner_flags(k: NormalizedPeriodWinner, p: NormalizedPeriodWinner,
                        period: str, *, max_ask_gap: float | None = None) -> list:
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP
    meta = PERIODS[period]

    flags: list = []
    if not k.two_sided():
        flags.append(f"Kalshi {meta['label']} winner is missing a live ask on one side")
    if not p.two_sided():
        flags.append(f"Polymarket {meta['label']} winner is missing a live ask on one side")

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

    flags.extend(period_winner_resolution_mismatch_flags(k, p, period))

    for r in (k, p):
        for note in _fresh_venue_notes(r):
            flags.append(f"{r.venue}: {note}")

    return flags


def match_period_winners(kalshi_results: list, polymarket_results: list,
                         period: str, *, max_ask_gap: float | None = None) -> tuple:
    k_by_key: dict = {}
    for r in kalshi_results:
        k_by_key.setdefault(r.match_key, []).append(r)
    p_by_key: dict = {}
    for r in polymarket_results:
        p_by_key.setdefault(r.match_key, []).append(r)

    matched: list = []
    rejects: list = []
    label = PERIODS[period]["label"]

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket {label} winner "
                f"markets share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.away, k.home} != {p.away, p.home} or k.outcome != p.outcome:
            rejects.append(MatchReject(
                key,
                f"{label} winner details differ: Kalshi {k.away}/{k.home}"
                f"={k.outcome} vs Polymarket {p.away}/{p.home}={p.outcome}"))
            continue

        matched.append(MatchedPeriodWinner(
            period=period, match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, outcome=k.outcome,
            kalshi=k, polymarket=p,
            flags=period_winner_flags(k, p, period, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


@dataclass
class MatchedPeriodSpread:
    period: str
    match_key: str
    game_date: date
    away: str
    home: str
    team: str
    line: float
    kalshi: NormalizedPeriodSpread
    polymarket: NormalizedPeriodSpread
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return _spread_game_key(self.period, self.game_date, self.away, self.home,
                                self.team, self.line)

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def period_spread_flags(k: NormalizedPeriodSpread, p: NormalizedPeriodSpread,
                        period: str, *, max_ask_gap: float | None = None) -> list:
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP
    meta = PERIODS[period]

    flags: list = []
    if not k.two_sided():
        flags.append(f"Kalshi {meta['label']} spread is missing a live ask on one side")
    if not p.two_sided():
        flags.append(f"Polymarket {meta['label']} spread is missing a live ask on one side")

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

    flags.extend(period_spread_resolution_mismatch_flags(k, p, period))

    for spread in (k, p):
        for note in _fresh_venue_notes(spread):
            flags.append(f"{spread.venue}: {note}")

    return flags


def match_period_spreads(kalshi_spreads: list, polymarket_spreads: list,
                         period: str, *, max_ask_gap: float | None = None) -> tuple:
    k_by_key: dict = {}
    for spread in kalshi_spreads:
        k_by_key.setdefault(spread.match_key, []).append(spread)
    p_by_key: dict = {}
    for spread in polymarket_spreads:
        p_by_key.setdefault(spread.match_key, []).append(spread)

    matched: list = []
    rejects: list = []
    label = PERIODS[period]["label"]

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket {label} spread "
                f"markets share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if ({k.away, k.home} != {p.away, p.home} or k.team != p.team
                or k.line != p.line):
            rejects.append(MatchReject(
                key,
                f"{label} spread details differ: Kalshi {k.away}/{k.home} "
                f"{k.team}+{k.line} vs Polymarket {p.away}/{p.home} "
                f"{p.team}+{p.line}"))
            continue

        matched.append(MatchedPeriodSpread(
            period=period, match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, team=k.team, line=k.line,
            kalshi=k, polymarket=p,
            flags=period_spread_flags(k, p, period, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


@dataclass
class MatchedPeriodTotal:
    period: str
    match_key: str
    game_date: date
    away: str
    home: str
    line: float
    kalshi: NormalizedPeriodTotal
    polymarket: NormalizedPeriodTotal
    flags: list = field(default_factory=list)

    @property
    def game_key(self) -> str:
        return _total_game_key(self.period, self.game_date, self.away, self.home,
                               self.line)

    def tradeable(self) -> bool:
        return (not self.flags
                and self.kalshi.two_sided()
                and self.polymarket.two_sided())


def period_total_flags(k: NormalizedPeriodTotal, p: NormalizedPeriodTotal,
                       period: str, *, max_ask_gap: float | None = None) -> list:
    if max_ask_gap is None:
        max_ask_gap = config.MAX_VENUE_ASK_GAP
    meta = PERIODS[period]

    flags: list = []
    if not k.two_sided():
        flags.append(f"Kalshi {meta['label']} total is missing a live ask on one side")
    if not p.two_sided():
        flags.append(f"Polymarket {meta['label']} total is missing a live ask on one side")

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

    flags.extend(period_total_resolution_mismatch_flags(k, p, period))

    for total in (k, p):
        for note in _fresh_venue_notes(total):
            flags.append(f"{total.venue}: {note}")

    return flags


def match_period_totals(kalshi_totals: list, polymarket_totals: list,
                        period: str, *, max_ask_gap: float | None = None) -> tuple:
    k_by_key: dict = {}
    for total in kalshi_totals:
        k_by_key.setdefault(total.match_key, []).append(total)
    p_by_key: dict = {}
    for total in polymarket_totals:
        p_by_key.setdefault(total.match_key, []).append(total)

    matched: list = []
    rejects: list = []
    label = PERIODS[period]["label"]

    for key in sorted(k_by_key.keys() & p_by_key.keys()):
        ks = k_by_key[key]
        ps = p_by_key[key]

        if len(ks) > 1 or len(ps) > 1:
            rejects.append(MatchReject(
                key,
                f"{len(ks)} Kalshi and {len(ps)} Polymarket {label} total "
                f"markets share this key - pair by hand, don't auto-match"))
            continue

        k, p = ks[0], ps[0]

        if {k.away, k.home} != {p.away, p.home} or k.line != p.line:
            rejects.append(MatchReject(
                key,
                f"{label} total details differ: Kalshi {k.away}/{k.home}@{k.line} "
                f"vs Polymarket {p.away}/{p.home}@{p.line}"))
            continue

        matched.append(MatchedPeriodTotal(
            period=period, match_key=key, game_date=k.game_date,
            away=k.away, home=k.home, line=k.line,
            kalshi=k, polymarket=p,
            flags=period_total_flags(k, p, period, max_ask_gap=max_ask_gap),
        ))

    return matched, rejects


# --------------------------------------------------------------------------
# arb math — same compute_nfl_fees()/coefficients as every other NFL family
# (confirmed live, see module docstring).
# --------------------------------------------------------------------------

def _period_winner_combos(matched: MatchedPeriodWinner) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("yes", "no"), ("no", "yes")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_nfl_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "outcome": matched.outcome,
            "period": matched.period,
        })
    return out


def check_matched_period_winner(matched: MatchedPeriodWinner) -> list:
    return [c for c in _period_winner_combos(matched)
           if c["net_edge"] > config.MIN_ARB_EDGE]


def best_period_winner_combo(matched: MatchedPeriodWinner):
    combos = _period_winner_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _period_spread_combos(matched: MatchedPeriodSpread) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("cover", "no_cover"), ("no_cover", "cover")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_nfl_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "team": matched.team,
            "line": matched.line,
            "period": matched.period,
        })
    return out


def check_matched_period_spread(matched: MatchedPeriodSpread) -> list:
    return [c for c in _period_spread_combos(matched)
           if c["net_edge"] > config.MIN_ARB_EDGE]


def best_period_spread_combo(matched: MatchedPeriodSpread):
    combos = _period_spread_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _period_total_combos(matched: MatchedPeriodTotal) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("over", "under"), ("under", "over")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_nfl_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "line": matched.line,
            "period": matched.period,
        })
    return out


def check_matched_period_total(matched: MatchedPeriodTotal) -> list:
    return [c for c in _period_total_combos(matched)
           if c["net_edge"] > config.MIN_ARB_EDGE]


def best_period_total_combo(matched: MatchedPeriodTotal):
    combos = _period_total_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None
