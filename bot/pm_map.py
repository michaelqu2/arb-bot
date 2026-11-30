"""Find the Polymarket US market behind a screener game line (2026-11-30, stage 1: moneylines).

Polymarket US's game listings (read through Owls' per-book feed, /api/v2/polymarketus/{sport}
?league=<key> - Polymarket's own event JSON, no Polymarket requests spent) carry only each
game's winner market; spreads/totals need the full event (a later stage). A winner market has
two marketSides, each naming its team (team.name, safeName, abbreviation) and home/away
(team.ordering).

Strict matching (CLAUDE.md core risk): a Polymarket event joins a screener event only when its
two teams match the screener's two teams by name (kalshi_map.name_matches, both ways), the
start times are within 6 h, and exactly one screener event fits; each side's home/away comes
from the team name and must agree with Polymarket's own ordering label. The market's text must
say the bet settles the way the sharp books' does (overtime / shootout included, tennis: the
official winner). Anything else is skipped.

Output: quotes {venue: "polymarket_bot", event_id, odd_id, line, ref: market slug, side:
"long"/"short"} - the shape bot/exchange_depth reads books with.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime

from . import owls_client

log = logging.getLogger("arb_bot.pm_map")
# screener league -> (Owls sport, Polymarket league key, settlement words required)
LEAGUES = {"NFL": ("nfl", "nfl", "Overtime is included"), "NCAAF": ("ncaaf", "cfb", "Overtime is included"),
           "NBA": ("nba", "nba", "Overtime is included"), "NCAAB": ("ncaab", "cbb", "Overtime is included"),
           "NHL": ("nhl", "nhl", "Overtime and any shootout are included"),
           "ATP": ("tennis", "atp", "settle to the winner of"), "WTA": ("tennis", "wta", "settle to the winner of")}
WINNER_TYPES = ("_team_full_game_winner", "tennis_match_winner")
MATCH_WINDOW_S = 6 * 3600
LIST_CACHE_S = 300


def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _names(team: dict) -> list[str]:
    return [x for x in (team.get("name"), team.get("alias"), team.get("safeName")) if x]


def _side_of(team: dict, ev: dict) -> str | None:
    """'home' / 'away' of the screener event this Polymarket team is, or None (none / both)."""
    from .kalshi_map import name_matches
    hits = set()
    for side in ("home", "away"):
        names = ((ev.get("teams") or {}).get(side) or {}).get("names") or {}
        if any(name_matches(n, names) for n in _names(team)):
            hits.add(side)
    return hits.pop() if len(hits) == 1 else None



# --- every other Polymarket market in a matched game (2026-11-30, stage 2) ----------------
# Read from the market's own settlement text (checked against live NBA/NFL/NHL/NCAAB markets):
#   spread:     "settle to Yes if <T> covers a +2.5 point|goal spread in ..."   long = <T> covers
#   total:      "settle to Yes if <A> and <B> combine for over 45.5 points ..."  long = Over
#   team total: "settle to Yes if <T> scores over 10.5 points|goals ..."         long = Over
#   prop:       "settle to Yes if <Player> records 2 or more assists in ..."     long = Over N-0.5
# Part of game from "in the first half of the" / "during the third period in the" ...; 2nd half
# and 4th quarter are skipped (overtime treatment), full game requires "Overtime is included".
_SPREAD = re.compile(r"settle to Yes if (?:the )?(?P<t>.+?) covers? an? (?P<l>[+-]\d+(?:\.\d+)?) (?:point|goal|run) spread (?P<rest>.*)")
_TOTAL = re.compile(r"settle to Yes if .+? and .+? combine for over (?P<l>\d+(?:\.\d+)?) (?:points|goals|runs) (?P<rest>.*)")
_TEAM_TOTAL = re.compile(r"settle to Yes if (?:the )?(?P<t>.+?) scores? over (?P<l>\d+(?:\.\d+)?) (?:points|goals|runs) (?P<rest>.*)")
_PROP = re.compile(r"settle to Yes if (?P<p>.+?) records (?P<n>\d+) or more (?P<stat>.+?) in the (?P<rest>.*)")
_PERIOD = re.compile(r"^(?:in|during) the (first|second|third|fourth) (half|quarter|period)\b")
_PER = {("first", "half"): "1h", ("first", "quarter"): "1q", ("second", "quarter"): "2q", ("third", "quarter"): "3q",
        ("first", "period"): "1p", ("second", "period"): "2p", ("third", "period"): "3p"}
# Polymarket's prop wording -> the statIDs the rest of the code uses (bot/owls_pinnacle.STATS)
PROP_STATS = {
    "points": "points", "total rebounds": "rebounds", "assists": "assists", "steals": "steals", "blocks": "blocks",
    "three-point field goals made": "threePointersMade",
    "points plus rebounds plus assists (the cumulative sum of points, rebounds, and assists)": "points+rebounds+assists",
    "passing yards": "passing_yards", "rushing yards": "rushing_yards", "receiving yards": "receiving_yards",
    "receptions": "receiving_receptions", "passing touchdowns": "passing_touchdowns",
    "passing attempts": "passing_attempts", "passing completions": "passing_completions",
    "rushing attempts": "rushing_attempts", "touchdowns (excluding passing touchdowns)": "touchdowns",
    "goals": "goals", "points (the cumulative sum of goals plus assists)": "goals+assists",
}


def _period(rest: str, desc: str) -> str | None:
    """'game', '1h', '2q', '3p' ... from the text after the bet, or None (not handled)."""
    m = _PERIOD.match(rest)
    if m:
        return _PER.get((m.group(1), m.group(2)))
    return "game" if "Overtime is included" in desc else None


def _team_key(team: dict):
    return team.get("id") or team.get("abbreviation") or team.get("name")


def _subject_ok(subject: str, team: dict) -> bool:
    s = subject.lower().strip()
    names = [x.lower() for x in (team.get("name"), team.get("alias"), team.get("safeName")) if x]
    nick = (team.get("name") or "").split()[-1:]          # "HOU Rockets" names "Houston Rockets"
    return any(s == n or s.endswith(" " + n) for n in names) or bool(nick and s.endswith(" " + nick[0].lower()))


def event_quotes(pe: dict, e: dict, sides_by_team: dict, league: str) -> list[dict]:
    """Spreads / totals / team totals / player props of one matched Polymarket event. Pure."""
    from .owls_pinnacle import player_id
    out = []
    q = lambda odd, line, side, slug: {"venue": "polymarket_bot", "event_id": e.get("eventID"), "odd_id": odd,  # noqa: E731
                                       "line": line, "ref": slug, "side": side, "source": "pm_map"}
    players = e.get("players") or {}
    for m in pe.get("markets") or []:
        if m.get("closed") or (m.get("sportsMarketType") or "").endswith(WINNER_TYPES):
            continue
        desc, slug = m.get("description") or "", m.get("slug")
        sd = {bool(x.get("long")): x for x in m.get("marketSides") or []}
        if set(sd) != {True, False}:
            continue
        lng, sht = sd[True], sd[False]
        try:
            line_field = float(m["line"]) if m.get("line") is not None else None
        except (TypeError, ValueError):
            line_field = None
        if (mm := _SPREAD.search(desc)):
            per, L = _period(mm.group("rest"), desc), float(mm.group("l"))
            t_long, t_short = lng.get("team") or {}, sht.get("team") or {}
            s_, o_ = sides_by_team.get(_team_key(t_long)), sides_by_team.get(_team_key(t_short))
            try:
                ok = (abs(float(lng.get("description")) - L) < 1e-9 and abs(float(sht.get("description")) + L) < 1e-9)
            except (TypeError, ValueError):
                ok = False
            if per and s_ and o_ and s_ != o_ and ok and _subject_ok(mm.group("t"), t_long) and \
                    (line_field is None or abs(abs(line_field) - abs(L)) < 1e-9):
                out += [q(f"points-{s_}-{per}-sp-{s_}", L, "long", slug), q(f"points-{o_}-{per}-sp-{o_}", -L, "short", slug)]
        elif (mm := _TOTAL.search(desc)):
            per, L = _period(mm.group("rest"), desc), float(mm.group("l"))
            if per and lng.get("description") == "Over" and sht.get("description") == "Under" and \
                    (line_field is None or abs(line_field - L) < 1e-9):
                out += [q(f"points-all-{per}-ou-over", L, "long", slug), q(f"points-all-{per}-ou-under", L, "short", slug)]
        elif (mm := _TEAM_TOTAL.search(desc)):
            per, L = _period(mm.group("rest"), desc), float(mm.group("l"))
            t_long, t_short = lng.get("team") or {}, sht.get("team") or {}
            s_ = sides_by_team.get(_team_key(t_long))
            if per and s_ and _team_key(t_long) == _team_key(t_short) and _subject_ok(mm.group("t"), t_long) and \
                    lng.get("description") in ("Over", "Yes") and (line_field is None or abs(line_field - L) < 1e-9):
                out += [q(f"points-{s_}-{per}-ou-over", L, "long", slug), q(f"points-{s_}-{per}-ou-under", L, "short", slug)]
        elif (mm := _PROP.search(desc)):
            stat = PROP_STATS.get(mm.group("stat"))
            pid = player_id(mm.group("p"), league)
            if stat and pid in players and lng.get("description") == "Yes" and "Overtime is included" in desc:
                L = int(mm.group("n")) - 0.5
                out += [q(f"{stat}-{pid}-game-ou-over", L, "long", slug), q(f"{stat}-{pid}-game-ou-under", L, "short", slug)]
    return out


def match_events(pm_events: list[dict], events: list[dict], words: str) -> list[dict]:
    """Polymarket events + screener events (one league) -> quotes: moneyline, plus every
    spread / total / team total / player prop of each matched game. Pure."""
    out = []
    for pe in pm_events:
        st = _ts(pe.get("startTime"))
        if st is None or pe.get("closed") or pe.get("ended"):
            continue
        for m in pe.get("markets") or []:
            if not any((m.get("sportsMarketType") or "").endswith(t) for t in WINNER_TYPES):
                continue
            if m.get("closed") or words not in (m.get("description") or ""):
                continue
            sides = [s for s in m.get("marketSides") or [] if s.get("team")]
            if len(sides) != 2 or {bool(s.get("long")) for s in sides} != {True, False}:
                continue
            cands = []
            for e in events:
                es = _ts((e.get("status") or {}).get("startsAt"))
                if es is None or abs(es - st) > MATCH_WINDOW_S:
                    continue
                got = {s["long"]: _side_of(s["team"], e) for s in sides}
                if None in got.values() or len(set(got.values())) != 2:
                    continue
                ordering = {s["long"]: s["team"].get("ordering") for s in sides}
                if any(o in ("home", "away") and o != got[k] for k, o in ordering.items()):
                    continue                       # Polymarket's own home/away disagrees: skip
                cands.append((e, got))
            if len(cands) != 1:
                continue
            e, got = cands[0]
            for long_, side in got.items():
                out.append({"venue": "polymarket_bot", "event_id": e.get("eventID"),
                            "odd_id": f"points-{side}-game-ml-{side}", "line": None, "ref": m.get("slug"),
                            "side": "long" if long_ else "short", "source": "pm_map"})
            by_team = {_team_key(sx["team"]): got[sx["long"]] for sx in sides}
            out += event_quotes(pe, e, by_team, (e.get("leagueID") or ""))
            break                                  # one winner market per event
    return out


class PMMap:
    def __init__(self):
        self.lists: dict = {}          # league -> (ts, [events])
        self.lock = threading.Lock()

    def _list(self, league: str, now: float) -> list[dict]:
        sport, key, _ = LEAGUES[league]
        with self.lock:
            ts, evs = self.lists.get(league, (0.0, None))
            if evs is not None and now - ts < LIST_CACHE_S:
                return evs
        try:
            data = owls_client.get(f"/api/v2/polymarketus/{sport}", cache_s=LIST_CACHE_S, league=key,
                                   marketIds="*").get("data") or {}
            # "full-<slug>" entries carry every market of a game; drop the winner-only twin
            full = {k[5:] for k in data if k.startswith("full-")}
            evs = [v for k, v in data.items() if isinstance(v, dict) and k not in full]
        except Exception as e:  # noqa: BLE001 - keep the last list
            log.warning("polymarket US list %s failed: %s", league, e)
            return evs or []
        with self.lock:
            self.lists[league] = (now, evs)
        return evs

    def quotes(self, events: list[dict], now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        by_league: dict = {}
        for e in events:
            if e.get("leagueID") in LEAGUES:
                by_league.setdefault(e["leagueID"], []).append(e)
        out = []
        for lg, evs in by_league.items():
            try:
                out += match_events(self._list(lg, now), evs, LEAGUES[lg][2])
            except Exception:  # noqa: BLE001
                log.exception("polymarket US map %s failed", lg)
        return out


PM = PMMap()
