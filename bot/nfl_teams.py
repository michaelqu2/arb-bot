"""
NFL team registry — same hand-typed-roster design as mlb_teams.py (32
franchises is small and stable enough that a table is the right tool,
unlike CFB's 260+ schools — see cfb_teams.py's docstring for why THAT
one had to be built differently).

Why this needs a full table, not just "match the mascot"
----------------------------------------------------------
The first version of this file tried the simpler thing: every NFL
mascot word is unique league-wide, so just compare mascots. That broke
on real data. Kalshi's own rules_primary text uses TWO DIFFERENT team-
name conventions in the SAME sentence:

    "If New York G wins the NY Giants vs LA Rams Pro Football game..."
     ^^^^^^^^^^^^^ bare city (+ disambiguating letter)   ^^^^^^^^^ code + mascot

The leading "<team> wins" clause names the team by CITY ONLY ("Arizona",
"Denver"), appending a single disambiguating letter only for the two
cities that field two teams ("New York G"/"New York J", "Los Angeles
C"/"Los Angeles R") — confirmed live 2026-09-13 across all 32 open
KXNFLGAME markets. That bare-city form has NO mascot word to match at
all. It turns out to be exactly Polymarket US's own `team.safeName`
field, confirmed live, character for character — not a coincidence,
just the same convention both venues happen to use for the ambiguous
cities. The "<code> <Mascot>" form in the trailing "vs" clause is a
third, separate convention. All three (bare city, code+mascot, full
"City Mascot") need to resolve to the same canonical id, so a table
mapping every observed spelling is the safe way to do it — the same
reasoning mlb_teams.py already gives for its own roster.
"""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Team:
    code: str          # canonical id used everywhere else - the mascot, lowercase
    full_name: str
    aliases: frozenset


def _norm(text: str) -> str:
    s = text.strip().lower()
    s = re.sub(r"['.,]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _t(code, full_name, *aliases):
    all_forms = {code, full_name} | set(aliases)
    return Team(code=code, full_name=full_name,
               aliases=frozenset(_norm(a) for a in all_forms))


# One row per franchise. Aliases verified against live Kalshi rules_primary
# text (both the bare-city "yes" clause and the "<code> <Mascot>" vs
# clause) and Polymarket US's team.name/safeName/abbreviation, 2026-09-13.
TEAMS = [
    _t("cardinals", "Arizona Cardinals", "arizona", "ari cardinals", "ari"),
    _t("falcons", "Atlanta Falcons", "atlanta", "atl falcons", "atl"),
    _t("ravens", "Baltimore Ravens", "baltimore", "bal ravens", "bal"),
    _t("bills", "Buffalo Bills", "buffalo", "buf bills", "buf"),
    _t("panthers", "Carolina Panthers", "carolina", "car panthers", "car"),
    _t("bears", "Chicago Bears", "chicago", "chi bears", "chi"),
    _t("bengals", "Cincinnati Bengals", "cincinnati", "cin bengals", "cin"),
    _t("browns", "Cleveland Browns", "cleveland", "cle browns", "cle"),
    _t("cowboys", "Dallas Cowboys", "dallas", "dal cowboys", "dal"),
    _t("broncos", "Denver Broncos", "denver", "den broncos", "den"),
    _t("lions", "Detroit Lions", "detroit", "det lions", "det"),
    _t("packers", "Green Bay Packers", "green bay", "gb packers", "gb"),
    _t("texans", "Houston Texans", "houston", "hou texans", "hou"),
    _t("colts", "Indianapolis Colts", "indianapolis", "ind colts", "ind"),
    _t("jaguars", "Jacksonville Jaguars", "jacksonville", "jac jaguars",
       "jax jaguars", "jac", "jax"),
    _t("chiefs", "Kansas City Chiefs", "kansas city", "kc chiefs", "kc"),
    _t("raiders", "Las Vegas Raiders", "las vegas", "lv raiders", "lv"),
    _t("chargers", "Los Angeles Chargers", "los angeles c", "la chargers",
       "lac", "los angeles chargers"),
    _t("rams", "Los Angeles Rams", "los angeles r", "la rams", "lar",
       "los angeles rams"),
    _t("dolphins", "Miami Dolphins", "miami", "mia dolphins", "mia"),
    _t("vikings", "Minnesota Vikings", "minnesota", "min vikings", "min"),
    _t("patriots", "New England Patriots", "new england", "ne patriots", "ne"),
    # "nola saints"/"nola": Kalshi's vs-clause form, seen live 2026-10-09
    # ("MIN Vikings vs NOLA Saints") - unambiguous, only one NOLA team.
    _t("saints", "New Orleans Saints", "new orleans", "no saints", "no",
       "nola saints", "nola"),
    _t("giants", "New York Giants", "new york g", "ny giants", "nyg"),
    _t("jets", "New York Jets", "new york j", "ny jets", "nyj"),
    _t("eagles", "Philadelphia Eagles", "philadelphia", "phi eagles", "phi"),
    _t("steelers", "Pittsburgh Steelers", "pittsburgh", "pit steelers", "pit"),
    _t("seahawks", "Seattle Seahawks", "seattle", "sea seahawks", "sea"),
    _t("49ers", "San Francisco 49ers", "san francisco", "sf 49ers", "sf"),
    _t("buccaneers", "Tampa Bay Buccaneers", "tampa bay", "tb buccaneers", "tb"),
    _t("titans", "Tennessee Titans", "tennessee", "ten titans", "ten"),
    _t("commanders", "Washington Commanders", "washington", "was commanders",
       "was"),
]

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
    Map any observed NFL team string - Kalshi's bare-city "yes" clause
    ("New York G"), its "<code> <Mascot>" vs-clause form ("NY Giants"),
    or Polymarket US's team.name/safeName/abbreviation - to the canonical
    mascot code. Returns None for anything unrecognized or ambiguous;
    never guesses.
    """
    if not text:
        return None
    return _BY_ALIAS.get(_norm(text))


def full_name(code: str) -> str:
    return _BY_CODE[code].full_name
