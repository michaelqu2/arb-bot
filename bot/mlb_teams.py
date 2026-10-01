"""
MLB team registry — the single place that knows every way Kalshi and
Polymarket spell a team, and maps all of them onto one canonical code.

Why this file has to exist
--------------------------
The old note in CLAUDE.md said "both platforms use the same standard
3-letter codes, just different case/separators — no translation table
needed." Real API responses disprove that:

    team               kalshi ticker   kalshi prose     polymarket
    Arizona            "AZ"            "Arizona"        "ari" / "Arizona Diamondbacks"
    Athletics          "ATH"          "A's"            "oak" / "Athletics"
    Chicago Cubs       "CHC"          "Chicago C"      "chc" / "Chicago Cubs"
    Chicago White Sox  "CWS"          "Chicago WS"     "cws" / "Chicago White Sox"
    NY Mets            "NYM"          "New York M"     "nym" / "New York Mets"
    NY Yankees         "NYY"          "New York Y"     "nyy" / "New York Yankees"
    San Diego          "SD"           "San Diego"      "sd"  / "San Diego Padres"

Kalshi's ticker also concatenates the two team codes with no separator
("KXMLBGAME-26SEP112215SDSF"), and several codes are 2 letters, so you
cannot split "SDSF" positionally without already knowing the teams. Every
piece of matching logic therefore has to go through resolve() here, not
raw string slicing.

resolve() is deliberately strict: it returns None for anything it is not
sure about (including genuinely ambiguous inputs like a bare "New York"),
so callers reject rather than guess. That is the core-risk rule for this
whole project.
"""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Team:
    code: str          # canonical internal code used everywhere else
    full_name: str
    aliases: frozenset  # every spelling we've actually seen, pre-normalized


def _norm(text: str) -> str:
    """
    Fold a team string to a comparison key: lowercase, drop apostrophes and
    periods, turn separators into spaces, collapse whitespace.

    "A's"        -> "as"
    "St. Louis"  -> "st louis"
    "New York Y" -> "new york y"
    "CHW"        -> "chw"
    """
    s = text.strip().lower()
    s = re.sub(r"['.]", "", s)
    s = re.sub(r"[-_/]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _t(code, full_name, *aliases):
    all_forms = {code.lower(), full_name} | set(aliases)
    return Team(code=code, full_name=full_name,
                aliases=frozenset(_norm(a) for a in all_forms))


# One row per franchise. Aliases must stay unambiguous — never add a bare
# "chicago", "new york", or "los angeles", because two teams share each of
# those and resolve() must return None for them, not a coin flip.
TEAMS = [
    _t("ARI", "Arizona Diamondbacks", "arizona", "diamondbacks", "dbacks", "az"),
    _t("ATL", "Atlanta Braves", "atlanta", "braves"),
    _t("BAL", "Baltimore Orioles", "baltimore", "orioles"),
    _t("BOS", "Boston Red Sox", "boston", "red sox"),
    _t("CHC", "Chicago Cubs", "cubs", "chicago c", "chicago cubs", "chn"),
    _t("CWS", "Chicago White Sox", "white sox", "chicago ws", "chicago white sox",
       "chw", "cha"),
    _t("CIN", "Cincinnati Reds", "cincinnati", "reds"),
    _t("CLE", "Cleveland Guardians", "cleveland", "guardians", "indians"),
    _t("COL", "Colorado Rockies", "colorado", "rockies"),
    _t("DET", "Detroit Tigers", "detroit", "tigers"),
    _t("HOU", "Houston Astros", "houston", "astros"),
    _t("KC", "Kansas City Royals", "kansas city", "royals", "kcr", "kca"),
    _t("LAA", "Los Angeles Angels", "la angels", "angels", "los angeles a",
       "anaheim angels", "ana"),
    _t("LAD", "Los Angeles Dodgers", "la dodgers", "dodgers", "los angeles d",
       "lan"),
    _t("MIA", "Miami Marlins", "miami", "marlins", "florida marlins", "fla"),
    _t("MIL", "Milwaukee Brewers", "milwaukee", "brewers"),
    _t("MIN", "Minnesota Twins", "minnesota", "twins"),
    _t("NYM", "New York Mets", "ny mets", "mets", "new york m", "nyn"),
    _t("NYY", "New York Yankees", "ny yankees", "yankees", "new york y", "nya"),
    _t("OAK", "Athletics", "as", "oakland athletics", "oakland", "ath"),
    _t("PHI", "Philadelphia Phillies", "philadelphia", "phillies"),
    _t("PIT", "Pittsburgh Pirates", "pittsburgh", "pirates"),
    _t("SD", "San Diego Padres", "san diego", "padres", "sdp", "sdn"),
    _t("SF", "San Francisco Giants", "san francisco", "giants", "sfg", "sfn"),
    _t("SEA", "Seattle Mariners", "seattle", "mariners"),
    _t("STL", "St. Louis Cardinals", "st louis", "saint louis", "cardinals",
       "sln"),
    _t("TB", "Tampa Bay Rays", "tampa bay", "rays", "devil rays", "tbr", "tba"),
    _t("TEX", "Texas Rangers", "texas", "rangers"),
    _t("TOR", "Toronto Blue Jays", "toronto", "blue jays"),
    _t("WSH", "Washington Nationals", "washington", "nationals", "nats",
       "was", "wsn"),
]

# alias key -> canonical code. Built once, and it refuses to let two teams
# claim the same alias (that would be a silent matching bug).
_BY_ALIAS: dict[str, str] = {}
for _team in TEAMS:
    for _alias in _team.aliases:
        if _alias in _BY_ALIAS and _BY_ALIAS[_alias] != _team.code:
            raise RuntimeError(
                f"alias collision: '{_alias}' claimed by both "
                f"{_BY_ALIAS[_alias]} and {_team.code}"
            )
        _BY_ALIAS[_alias] = _team.code

CODES = frozenset(t.code for t in TEAMS)
_BY_CODE = {t.code: t for t in TEAMS}


def resolve(text: str) -> str | None:
    """
    Map any observed team string to its canonical code, or None if the
    string is unknown or ambiguous. None means "caller must not assume" —
    never treat it as a match.
    """
    if not text:
        return None
    return _BY_ALIAS.get(_norm(text))


def full_name(code: str) -> str:
    return _BY_CODE[code].full_name


def split_concatenated_pair(blob: str, known_code_raw: str) -> tuple[str, str] | None:
    """
    Kalshi event tickers glue the two team codes together with no separator
    ("SDSF"). Given the blob and one of the two raw codes we already know
    (from a single market's ticker suffix, e.g. "SF"), peel that code off
    the front or back and return (first_raw, second_raw) in blob order.

    Returns None if `known_code_raw` isn't at either end — the caller should
    then reject the market rather than guess how to split it.
    """
    blob = blob.upper()
    code = known_code_raw.upper()
    if blob.endswith(code) and len(blob) > len(code):
        return blob[: -len(code)], code
    if blob.startswith(code) and len(blob) > len(code):
        return code, blob[len(code):]
    return None
