"""
Parses the real ticker/slug formats observed on each platform, so you
don't have to manually extract team codes and dates yourself.

Kalshi ticker example: KXMLBGAME-26MAY272210COLLAD
  KXMLBGAME           -> series
  26MAY27             -> date: 2-digit year, 3-letter month, 2-digit day
  2210                -> time code (game start, roughly HHMM UTC)
  COLLAD              -> away+home team codes, 3 letters each, no separator

Polymarket slug example: mlb-lad-atl-2026-08-26
  mlb                 -> sport
  lad-atl             -> away+home team codes, hyphen separated
  2026-08-26          -> date, ISO format

Both platforms use the same standard 3-letter MLB team codes (matching
what you'd see on a scoreboard), just different case and separators —
that part does NOT need a translation table.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime

_MONTH_ABBR = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}

_KALSHI_TICKER_RE = re.compile(
    r"^KXMLBGAME-(\d{2})([A-Z]{3})(\d{2})(\d{4})([A-Z]{3})([A-Z]{3})$"
)
_POLYMARKET_SLUG_RE = re.compile(
    r"^mlb-([a-z]{2,3})-([a-z]{2,3})-(\d{4})-(\d{2})-(\d{2})$"
)


@dataclass
class ParsedGame:
    away_team: str   # uppercase 3-letter code
    home_team: str   # uppercase 3-letter code
    game_date: date
    raw: str


def parse_kalshi_ticker(ticker: str) -> ParsedGame:
    m = _KALSHI_TICKER_RE.match(ticker)
    if not m:
        raise ValueError(f"Ticker '{ticker}' doesn't match expected KXMLBGAME format")

    yy, mon_str, dd, _time_code, away, home = m.groups()
    if mon_str not in _MONTH_ABBR:
        raise ValueError(f"Unrecognized month abbreviation '{mon_str}' in '{ticker}'")

    year = 2000 + int(yy)
    game_date = date(year, _MONTH_ABBR[mon_str], int(dd))

    return ParsedGame(away_team=away, home_team=home, game_date=game_date, raw=ticker)


def parse_polymarket_slug(slug: str) -> ParsedGame:
    m = _POLYMARKET_SLUG_RE.match(slug)
    if not m:
        raise ValueError(f"Slug '{slug}' doesn't match expected mlb-away-home-date format")

    away, home, year, month, day = m.groups()
    game_date = date(int(year), int(month), int(day))

    return ParsedGame(
        away_team=away.upper(), home_team=home.upper(),
        game_date=game_date, raw=slug,
    )


if __name__ == "__main__":
    # Quick manual sanity check against the real examples we found.
    k = parse_kalshi_ticker("KXMLBGAME-26MAY272210COLLAD")
    print("Kalshi parsed:", k)
    p = parse_polymarket_slug("mlb-lad-atl-2026-08-26")
    print("Polymarket parsed:", p)
