"""Find the real Kalshi market behind a SportsGameOdds game line (2026-11-29).

SportsGameOdds lists Kalshi prices but never says WHICH Kalshi market they are,
so the order book behind them could only be read for NFL/CFB, where the +EV bot
reads Kalshi itself. Michael: "everytime simulation places one, it needs to
verify the liquidity available" - so this maps full-game moneyline / total /
spread for NBA, NHL, NCAAB, NFL and NCAAF to Kalshi tickers directly.

Matching is deliberately strict (CLAUDE.md core risk: a wrong pairing is worse
than none). A Kalshi event is used only when its rules text gives both teams and
the scheduled date, exactly ONE SportsGameOdds game that day has one team
matching each name, and no name matches both teams. Anything else is skipped.

Output = quote-shaped dicts {venue: "kalshi_bot", event_id, odd_id, line, ref,
side} that bot/exchange_depth.attach() uses to read the right order book. No
price is taken from Kalshi's REST listing (it lags in play); the price check is
the order-book read itself.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import threading
import time
import unicodedata
from zoneinfo import ZoneInfo

log = logging.getLogger("arb_bot.kalshi_map")
ET = ZoneInfo("America/New_York")
REFRESH_S = 600

# SportsGameOdds league -> Kalshi series per bet type (full game only). Kept as the
# short-hand keys ('ml'/'ou'/'sp') build_quotes() also accepts.
SERIES = {
    "NBA": {"ml": "KXNBAGAME", "ou": "KXNBATOTAL", "sp": "KXNBASPREAD"},
    "NHL": {"ml": "KXNHLGAME", "ou": "KXNHLTOTAL", "sp": "KXNHLSPREAD"},
    "NCAAB": {"ml": "KXNCAAMBGAME", "ou": "KXNCAAMBTOTAL", "sp": "KXNCAAMBSPREAD"},
    "NFL": {"ml": "KXNFLGAME", "ou": "KXNFLTOTAL", "sp": "KXNFLSPREAD"},
    "NCAAF": {"ml": "KXNCAAFGAME", "ou": "KXNCAAFTOTAL", "sp": "KXNCAAFSPREAD"},
}
# Every game-line series, 2026-11-29 (Michael: "match as many kalshi markets as possible"):
# series -> (kind, SportsGameOdds periodID). kind: ml / ou (combined total) / sp (spread) /
# tt (one team's total). The period is ALSO checked against the rules text ("in the 1st half
# of the ...") so a series can never be read as the wrong part of the game. 2nd half and 4th
# quarter are left out on purpose: Kalshi's 2H includes overtime and whether the feed's does
# isn't confirmed; same for 4Q. Wording of every series checked against live markets.
_P = {"1h": "1H", "1q": "1Q", "2q": "2Q", "3q": "3Q", "1p": "1P", "2p": "2P", "3p": "3P"}
GAME_SPECS: dict = {lg: {} for lg in SERIES}
for _lg, _pre, _pers in (("NBA", "KXNBA", ("1h", "1q", "2q", "3q")), ("NCAAB", "KXNCAAMB", ("1h",)),
                         ("NFL", "KXNFL", ("1h", "1q", "2q", "3q")), ("NCAAF", "KXNCAAF", ("1h", "1q", "2q", "3q")),
                         ("NHL", "KXNHL", ("1p", "2p", "3p"))):
    GAME_SPECS[_lg].update({SERIES[_lg]["ml"]: ("ml", "game"), SERIES[_lg]["ou"]: ("ou", "game"),
                            SERIES[_lg]["sp"]: ("sp", "game"), f"{_pre}TEAMTOTAL": ("tt", "game")})
    for _p in _pers:
        GAME_SPECS[_lg][f"{_pre}{_P[_p]}TOTAL"] = ("ou", _p)
        GAME_SPECS[_lg][f"{_pre}{_P[_p]}SPREAD"] = ("sp", _p)
        if _p == "1h":
            GAME_SPECS[_lg][f"{_pre}1HTEAMTOTAL"] = ("tt", _p)
for _p in ("1q", "2q", "3q"):          # team totals by quarter: NBA lists them, the football series don't
    GAME_SPECS["NBA"][f"KXNBA{_P[_p]}TEAMTOTAL"] = ("tt", _p)
# Soccer (domestic leagues only): Kalshi settles after 90 minutes + stoppage time, and league
# games have no extra time, so that is the feed's full game too. MLS (playoffs) and the
# Champions/Europa League (knockouts) can go to extra time - left out. Moneyline is 3-way
# (draw), which the screener doesn't price, so only total / spread / team total / both score.
SOCCER = {"EPL": "KXEPL", "LA_LIGA": "KXLALIGA", "IT_SERIE_A": "KXSERIEA", "BUNDESLIGA": "KXBUNDESLIGA",
          "FR_LIGUE_1": "KXLIGUE1"}
for _lg, _pre in SOCCER.items():
    SERIES[_lg] = {}
    GAME_SPECS[_lg] = {f"{_pre}TOTAL": ("ou", "game"), f"{_pre}SPREAD": ("sp", "game"),
                       f"{_pre}TEAMTOTAL": ("tt", "game"), f"{_pre}BTTS": ("btts", "game")}
# One team's stat ladders: series -> (feed statID, the exact words after "<team> records N+").
TEAM_STATS = {"NFL": {"KXNFLFG": ("fieldGoals_made", "field goals"),
                      "KXNFLTEAMYDS": ("yards", "total yards of offense"),
                      "KXNFLTEAMSACK": ("defense_sacks", "sacks")}}
for _lg, _d in TEAM_STATS.items():
    for _ser in _d:
        GAME_SPECS[_lg][_ser] = ("tstat", "game")
_ALIAS_BT = {"ml": "ml", "ou": "ou", "sp": "sp"}

_PERIOD_RE = re.compile(r"\bin the (1st|2nd|3rd|4th)\s+(half|quarter|period)\b", re.I)
_UNIT = {"half": "h", "quarter": "q", "period": "p"}
_TT_RE = re.compile(r"^If (.+?) scores (?:more than|over) ([\d.]+) (?:points|goals)\b")
_BTTS_RE = re.compile(r"^If (.+?) and (.+?) both score a goal in the ")


def rules_period(text: str) -> str:
    """SportsGameOdds periodID the rules text is about: 'game' when no part of the game is
    named, '1h' / '2q' / '3p' ... otherwise. Pure."""
    m = _PERIOD_RE.search(text or "")
    return "game" if not m else f"{m.group(1)[0]}{_UNIT[m.group(2).lower()]}"


# Player props. Kalshi series -> spec: SportsGameOdds statID, the rules regex (player, value),
# mode "plus" ("N+" = over N-0.5) / "over" ("over L") / "once" (a yes/no with no number), and
# yn=True: a "1+" rung (strike 0.5) is ALSO the feed's yes/no market for that stat.
# Left out on purpose: NHL points/goals (feed's NHL "points" vs "goals+assists" not confirmed).
def _rec(words):
    return re.compile(rf"^If (.+?) records (\d+)\+ {re.escape(words)} in the ")


PROP_SERIES = {
    "NBA": {"KXNBAPTS": ("points", _rec("points"), "plus", False),
            "KXNBAREB": ("rebounds", _rec("rebounds"), "plus", False),
            "KXNBAAST": ("assists", _rec("assists"), "plus", False),
            "KXNBA3PT": ("threePointersMade", _rec("made three-pointers"), "plus", True),
            "KXNBAPRA": ("points+rebounds+assists", _rec("combined points, rebounds, and assists"), "plus", False),
            "KXNBASTL": ("steals", _rec("steals"), "plus", True),
            "KXNBABLK": ("blocks", _rec("blocks"), "plus", True),
            "KXNBA2D": ("doubleDouble", re.compile(r"^If (.+?) records a double double in the ()"), "once", True),
            "KXNBA3D": ("tripleDouble", re.compile(r"^If (.+?) records a triple double in the ()"), "once", True)},
    "NFL": {"KXNFLRECYDS": ("receiving_yards", _rec("receiving yards"), "plus", False),
            "KXNFLREC": ("receiving_receptions", _rec("receptions"), "plus", True),
            "KXNFLRSHYDS": ("rushing_yards", _rec("rushing yards"), "plus", False),
            "KXNFLPASSYDS": ("passing_yards", _rec("passing yards"), "plus", False),
            "KXNFLPASSTDS": ("passing_touchdowns", _rec("passing touchdowns"), "plus", True),
            "KXNFLPASSCOMP": ("passing_completions", _rec("passing completions"), "plus", False),
            "KXNFLPASSINT": ("passing_interceptions", _rec("passing interceptions"), "plus", True),
            "KXNFLRRYDS": ("rushing+receiving_yards", _rec("rushing and receiving yards combined"), "plus", False),
            "KXNFLTD": ("touchdowns", re.compile(r"^If (.+?) scores at least (\d+)\+ touchdowns in the "), "plus", True),
            "KXNFLLONGREC": ("receiving_longestReception",
                             re.compile(r"^If (.+?) records a longest reception of over ([\d.]+) yards in the "), "over", False),
            "KXNFLLONGRSH": ("rushing_longestRush",
                             re.compile(r"^If (.+?) records a longest rush of over ([\d.]+) yards in the "), "over", False),
            "KXNFLFIRSTTD": ("firstTouchdown", re.compile(r"^If (.+?) scores the first touchdown in ()"), "once", True)},
    "NHL": {"KXNHLAST": ("assists", _rec("assists"), "plus", False)},
}
_SUFFIX = {"jr", "sr", "ii", "iii", "iv", "v"}


def player_key(name: str) -> str:
    """'Deebo Samuel Sr.' / "Ja'Kobe Walter" / 'Jaxon Smith-Njigba' -> comparable key. Pure."""
    w = [x for x in re.sub(r"[-]", " ", _norm(name)).split() if x not in _SUFFIX]
    return " ".join(w)


def parse_prop(text: str, rx=None):
    """'If <player> records N+ <stat> in the <A> vs <B> ... game originally scheduled for <date>'
    -> (player, value text, A, B, date) or None. `rx` = the series' own regex. Pure."""
    m = (rx or re.compile(r"^If (.+?) records (\d+)\+ .+? in the ")).match(text or "")
    g = parse_rules(text)
    if not m or not g:
        return None
    return m.group(1), m.group(2), *g


def prop_quotes(league: str, series: str, markets: list, evs: list, cache: dict) -> list[dict]:
    """Quotes for one Kalshi prop series. Pure."""
    stat, rx, mode, yn = PROP_SERIES[league][series]
    out = []
    for m in markets:
        if m.get("status") not in ("active", "open"):
            continue
        p = parse_prop(m.get("rules_primary"), rx)
        if not p or rules_period(m.get("rules_primary")) != "game":
            continue
        player, val, a, b, day = p
        L = m.get("floor_strike")
        if mode == "once":
            if m.get("strike_type") not in ("greater", "structured") or (L is not None and abs(float(L) - 0.5) > 1e-9):
                continue
            L = None
        else:
            if L is None or m.get("strike_type") != "greater":
                continue
            want = int(val) - 0.5 if mode == "plus" else float(val)
            if abs(float(L) - want) > 1e-9:
                continue
        if (a, b, day) not in cache:
            cache[(a, b, day)] = match_event(a, b, day, evs)
        hit = cache[(a, b, day)]
        if not hit:
            continue
        e = hit[0]
        pk = player_key(player)
        pids = [pid for pid, pl in (e.get("players") or {}).items()
                if pk and player_key(pl.get("name") or f"{pl.get('firstName', '')} {pl.get('lastName', '')}") == pk]
        if len(pids) != 1:
            continue                                 # unknown or two players with that name: skip
        odds = e.get("odds") or {}
        base = {"venue": "kalshi_bot", "event_id": e.get("eventID"), "ref": m.get("ticker"), "source": "kalshi_map_prop"}
        over, under = f"{stat}-{pids[0]}-game-ou-over", f"{stat}-{pids[0]}-game-ou-under"
        if L is not None and over in odds:
            out += [{**base, "odd_id": over, "line": float(L), "side": "yes"},
                    {**base, "odd_id": under, "line": float(L), "side": "no"}]
        yes, no = f"{stat}-{pids[0]}-game-yn-yes", f"{stat}-{pids[0]}-game-yn-no"
        if yn and (L is None or abs(float(L) - 0.5) < 1e-9) and yes in odds:
            out += [{**base, "odd_id": yes, "line": None, "side": "yes"},
                    {**base, "odd_id": no, "line": None, "side": "no"}]
    return out


_SPORT_WORDS = ("men's college basketball", "Pro Basketball", "NHL", "Pro Football", "Professional Football",
                "professional football", "college football", "men's college football")
_DATE_RE = re.compile(r" (?:game|match) originally scheduled for (\w{3} \d{1,2}, \d{4})")
# "... the Tottenham vs Arsenal professional EPL soccer game ..." / "... Arsenal EPL match ..."
_SOCCER_TAIL = re.compile(r" (?:professional )?(?:EPL|La Liga|Serie A|Bundesliga|Ligue 1)(?: soccer)?$")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", re.sub(r"[.'’]", "", s.lower())).strip()


def parse_rules(text: str):
    """'... the <A> vs <B> <sport> game originally scheduled for Nov 29, 2026 ...' -> (A, B, date)
    or None. Pure."""
    m = _DATE_RE.search(text or "")
    if not m or " vs " not in text[:m.start()]:
        return None
    head = text[:m.start()]
    before, after = head.split(" vs ", 1)
    if " the " not in f" {before}":
        return None
    a = f" {before}".rsplit(" the ", 1)[1].strip()
    if " in " in f" {a}":                       # "... scores the first touchdown in Kansas City vs ..."
        a = f" {a}".rsplit(" in ", 1)[1].strip()
    b = None
    for w in _SPORT_WORDS:
        if after.endswith(" " + w):
            b = after[:-len(w) - 1].strip()
            break
    if b is None and _SOCCER_TAIL.search(after):
        b = _SOCCER_TAIL.sub("", after).strip()
    if not a or not b:
        return None
    try:
        day = dt.datetime.strptime(m.group(1), "%b %d, %Y").date()
    except ValueError:
        return None
    return a, b, day


# Kalshi school name -> the feed's, for the schools whose names really differ (found live
# 2026-11-29; every other difference is "St." vs "State", "Saint" vs "St", accents, "The").
_ALIASES = {"southern miss": "southern mississippi", "houston christian": "houston baptist",
            "detroit mercy": "detroit", "usc upstate": "sc upstate", "queens university": "queens",
            "iu indy": "iupui", "ut arlington": "texas arlington", "southeastern louisiana": "se louisiana",
            "miami florida": "miami"}    # Pinnacle's name (Owls feed, 2026-11-29)
# A name that is only the START of the feed's name is a match ("Boise State" -> "Boise State
# Broncos") unless what follows makes it another school ("Mississippi" -> "Mississippi State").
_OTHER_SCHOOL = {"state", "st", "tech", "a&m", "am", "christian", "southern", "northern", "eastern", "western",
                 "central", "international", "valley", "baptist", "upstate", "poly", "university", "college",
                 "methodist", "lutheran", "pacific", "atlantic", "gulf", "coast", "mountain", "wesleyan"}


def _canon(s: str) -> str:
    k = re.sub(r"-", " ", _norm(s))
    k = re.sub(r"^the ", "", k)
    k = re.sub(r"^saint ", "st ", k)
    k = re.sub(r" st$", " state", k)
    return _ALIASES.get(k, k)


def name_matches(kalshi_name: str, names: dict) -> bool:
    """Kalshi's short team name ('Los Angeles C', 'Boise St.', 'Seattle') vs SportsGameOdds'
    team names {long, medium, short, location}. Pure."""
    k = _canon(kalshi_name)
    if not k:
        return False
    for f in ("medium", "location", "long", "short"):
        if _canon(names.get(f, "")) == k:
            return True
    long_ = _canon(names.get("long", ""))
    med = _canon(names.get("medium", ""))
    # 'Los Angeles C' = Los Angeles + first letter of the nickname
    if len(k.split()) >= 2 and len(k.split()[-1]) == 1:
        city = " ".join(k.split()[:-1])
        if long_.startswith(city + " ") and long_[len(city) + 1:].startswith(k.split()[-1]):
            return True
        return False
    if med.startswith(k + " "):          # the feed's short name is longer: a different school
        return False
    if long_.startswith(k + " "):
        nxt = long_[len(k) + 1:].split()[0]
        return nxt not in _OTHER_SCHOOL and not nxt.startswith("(")   # "Miami" is not "Miami (OH)"
    return False


def _et_day(starts_at: str):
    try:
        t = dt.datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return t.astimezone(ET).date()


def match_event(a: str, b: str, day, events: list[dict]):
    """The single SportsGameOdds event that day with one team matching each name ->
    (event, {kalshi_name: 'home'|'away'}), else None. Pure."""
    found = []
    for e in events:
        if _et_day((e.get("status") or {}).get("startsAt")) != day:
            continue
        teams = e.get("teams") or {}
        sides = {}
        for nm in (a, b):
            hit = [s for s in ("home", "away") if name_matches(nm, (teams.get(s) or {}).get("names") or {})]
            if len(hit) != 1:
                break
            sides[nm] = hit[0]
        if len(sides) == 2 and len(set(sides.values())) == 2:
            found.append((e, sides))
    return found[0] if len(found) == 1 else None


def _side_of(team: str, sides: dict):
    return sides.get(team) or next((v for k, v in sides.items() if _canon(k) == _canon(team)), None)


def build_quotes(markets_by_league: dict, events_by_league: dict) -> list[dict]:
    """Kalshi markets {league: {series or 'ml'/'ou'/'sp': [market, ...]}} + SportsGameOdds
    events -> quotes. Pure."""
    out = []
    for league, by_key in markets_by_league.items():
        evs = events_by_league.get(league) or []
        if not evs:
            continue
        cache = {}
        for key, markets in by_key.items():
            if key in PROP_SERIES.get(league, {}):
                out += prop_quotes(league, key, markets, evs, cache)
                continue
            spec = (_ALIAS_BT[key], "game") if key in _ALIAS_BT else GAME_SPECS.get(league, {}).get(key)
            if not spec:
                continue
            kind, per = spec
            for m in markets:
                if m.get("status") not in ("active", "open"):
                    continue
                text = m.get("rules_primary")
                p = parse_rules(text)
                if not p or rules_period(text) != per:
                    continue
                if p not in cache:
                    cache[p] = match_event(*p, evs)
                hit = cache[p]
                if not hit:
                    continue
                e, sides = hit
                eid, tk = e.get("eventID"), m.get("ticker")
                q = lambda odd, line, side: {"venue": "kalshi_bot", "event_id": eid, "odd_id": odd,  # noqa: E731
                                             "line": line, "ref": tk, "side": side, "source": "kalshi_map"}
                if kind == "ml":
                    s = _side_of(m.get("yes_sub_title") or "", sides)
                    if s and per == "game":
                        out.append(q(f"points-{s}-game-ml-{s}", None, "yes"))
                    continue
                if kind == "btts":
                    mt = _BTTS_RE.match(text or "")
                    if mt and {_canon(mt.group(1)), _canon(mt.group(2))} == {_canon(x) for x in sides}:
                        out += [q(f"bothTeamsScored-all-{per}-yn-yes", None, "yes"),
                                q(f"bothTeamsScored-all-{per}-yn-no", None, "no")]
                    continue
                L = m.get("floor_strike")
                if L is None or m.get("strike_type") != "greater":
                    continue
                L = float(L)
                if kind == "ou":
                    if _TT_RE.match(text or ""):          # a one-team total in a combined-total series: skip
                        continue
                    out += [q(f"points-all-{per}-ou-over", L, "yes"), q(f"points-all-{per}-ou-under", L, "no")]
                    if abs(L - 0.5) < 1e-9 and f"points-all-{per}-yn-yes" in (e.get("odds") or {}):
                        # "will anyone score (in this period)" = over 0.5 (checked against prices 2026-11-29)
                        out += [q(f"points-all-{per}-yn-yes", None, "yes"), q(f"points-all-{per}-yn-no", None, "no")]
                elif kind == "tstat":
                    stat, words = TEAM_STATS[league][key]
                    mt = re.match(rf"^If (.+?) records (\d+)\+ {re.escape(words)} in the ", text or "")
                    if not mt or abs(int(mt.group(2)) - 0.5 - L) > 1e-9:
                        continue
                    s = _side_of(mt.group(1), sides)
                    if s:
                        out += [q(f"{stat}-{s}-{per}-ou-over", L, "yes"), q(f"{stat}-{s}-{per}-ou-under", L, "no")]
                elif kind == "tt":
                    mt = _TT_RE.match(text or "")
                    if not mt or abs(float(mt.group(2)) - L) > 1e-9:
                        continue
                    s = _side_of(mt.group(1), sides)
                    if s:
                        out += [q(f"points-{s}-{per}-ou-over", L, "yes"), q(f"points-{s}-{per}-ou-under", L, "no")]
                elif kind == "sp":
                    mt = re.match(r"(.+?) wins by (?:more than|over) ", m.get("yes_sub_title") or "")
                    s = _side_of(mt.group(1) if mt else "", sides)
                    if not s:
                        continue
                    o = "away" if s == "home" else "home"
                    # "<s> wins by more than L" = <s> -L covers; its NO = <other> +L covers
                    out += [q(f"points-{s}-{per}-sp-{s}", -L, "yes"), q(f"points-{o}-{per}-sp-{o}", L, "no")]
    return out


class KalshiMap:
    def __init__(self):
        self.markets: dict = {}
        self.ts = 0.0
        self.lock = threading.Lock()
        self.errors: dict = {}

    def _refresh(self, leagues) -> None:
        from . import kalshi_client
        got = {}
        for lg in leagues:
            want = {ser: ser for ser in list(GAME_SPECS.get(lg, {})) + list(PROP_SERIES.get(lg, {}))}
            for bt, ser in want.items():
                try:
                    got.setdefault(lg, {})[bt] = kalshi_client.list_markets(series_ticker=ser)
                    self.errors.pop(ser, None)
                except Exception as e:  # noqa: BLE001 - keep the last good list
                    self.errors[ser] = str(e)[:120]
                    got.setdefault(lg, {})[bt] = (self.markets.get(lg) or {}).get(bt, [])
        self.markets, self.ts = got, time.time()

    def _refresh_soon(self, leagues) -> None:
        """Re-read the Kalshi listings in a background thread (one at a time); until it
        finishes, the last good listing keeps being used."""
        if not self.lock.acquire(blocking=False):
            return                              # a refresh is already running

        def run():
            try:
                self._refresh(leagues)
            except Exception:  # noqa: BLE001
                log.exception("kalshi map refresh failed")
            finally:
                self.lock.release()
        threading.Thread(target=run, daemon=True, name="kalshi-map-refresh").start()

    def quotes(self, events: list[dict], now: float | None = None, wait: bool = False) -> list[dict]:
        """Quotes for every mappable line in `events` (Kalshi listings re-read every REFRESH_S)."""
        now = time.time() if now is None else now
        by_league = {}
        for e in events:
            if e.get("leagueID") in GAME_SPECS:
                by_league.setdefault(e["leagueID"], []).append(e)
        if not by_league:
            return []
        want = sorted(set(by_league) | set(self.markets))
        if now - self.ts > REFRESH_S or not set(by_league) <= set(self.markets):
            if wait:
                with self.lock:
                    self._refresh(want)
            else:
                self._refresh_soon(want)      # ~18 s for ~85 series: never inside the caller's loop
        mk = self.markets
        try:
            return build_quotes({lg: mk.get(lg) or {} for lg in by_league}, by_league)
        except Exception:  # noqa: BLE001
            log.exception("kalshi map failed")
            return []


KMAP = KalshiMap()
