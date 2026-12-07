"""1st-quarter / 1st-half football player stats from ESPN's play-by-play, for grading period props (2026-12-07,
Michael: "can we find away to grade 1st-half/1st quarter td props"). Owls' graded player stats are full game only, so
every 1H / 1Q prop (anytime TD, receiving / rushing / passing yards, receptions, passing TDs) voided in the pick test.

Source: ESPN's public API (free, no key, read-only):
  site.api.espn.com/apis/site/v2/sports/football/<league>/scoreboard?dates=YYYYMMDD   the day's games
  site.api.espn.com/apis/site/v2/sports/football/<league>/summary?event=<id>          box score (full names, totals)
  sports.core.api.espn.com/v2/sports/football/leagues/<league>/events/<id>/competitions/<id>/plays?limit=1000
      every play: quarter, yards (statYardage), who passed / rushed / caught it (participants, by athlete id)

A game is used only when it's final and it's the ONLY one whose two teams both match the Owls game (same name rule as
bot/kalshi_map.py) and start within 3 h of it. A player's stat is used only when his play-by-play totals of the
numbers it's built from, over the WHOLE game, equal ESPN's own box score exactly - a fumble after a catch, a penalty
or a yardage correction shows up there and that stat is left ungraded for him, never guessed (on the 12 NFL games
of 2026-12-06 about 94% of player stat lines matched; a 1-yard correction still leaves his TDs graded). Anytime TD = rushing +
receiving TDs (return TDs aren't counted, the same as the full-game grade in bot/owls_feed.py). Overtime is not
part of any period here.
"""
from __future__ import annotations

import logging
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import requests

log = logging.getLogger(__name__)
SITE = "https://site.api.espn.com/apis/site/v2/sports/football/{lg}"
CORE = "https://sports.core.api.espn.com/v2/sports/football/leagues/{lg}/events/{id}/competitions/{id}/plays"
ESPN_LEAGUE = {"nfl": "nfl", "ncaaf": "college-football"}
OUR_LEAGUE = {"nfl": "NFL", "ncaaf": "NCAAF"}
START_TOL_S = 3 * 3600
PERIODS = {"1q": (1,), "1h": (1, 2)}
_cache: dict = {}


def _get(url: str, ttl: float = 600, **params) -> dict:
    k = (url, tuple(sorted(params.items())))
    hit = _cache.get(k)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    r = requests.get(url, params=params, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    _cache[k] = (time.time(), r.json())
    return _cache[k][1]


def _ts(s: str) -> float | None:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


_SUFFIX = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv", "v"}


def name_ids(name: str, league: str) -> set[str]:
    """Every player id our feeds may use for this name (2026-12-07: the books' ids write "Alexander-Walker" as
    ALEXANDERWALKER and keep "Jr" - WENDELL_CARTER_JR - while ESPN's name gives ALEXANDER_WALKER / WENDELL_CARTER):
    hyphens joined or split, periods dropped, a suffix kept or dropped. Pure."""
    from .owls_pinnacle import player_id
    out = set()
    words = name.split()
    bases = {name, " ".join(w for w in words if w.lower() not in _SUFFIX)}
    for base in bases:
        for a in (base, base.replace("-", ""), base.replace("-", " ")):
            for b in (a, a.replace(".", ""), a.replace(".", " ")):
                out.add(player_id(" ".join(b.split()), league))
                bare = b.replace(".", "").split()
                if bare and bare[-1].lower() in _SUFFIX:          # a suffix the id maker drops: add it back as a word
                    out.add("_".join(player_id(" ".join(bare[:-1]), league).split("_")[:-2] + [bare[-1].upper(), "1", league]))
    return out


def find_game(events: list[dict], away: str, home: str, start: float) -> dict | None:
    """The one ESPN game for this matchup and start, or None. Pure."""
    from .kalshi_map import name_matches

    def names(c):
        t = c.get("team") or {}
        return {"long": t.get("displayName", ""), "medium": t.get("shortDisplayName", ""), "short": t.get("abbreviation", ""),
                "location": t.get("location", "")}
    hits = []
    for e in events:
        comp = (e.get("competitions") or [{}])[0]
        side = {c.get("homeAway"): c for c in comp.get("competitors") or []}
        t = _ts(e.get("date") or "")
        if "home" in side and "away" in side and t is not None and abs(t - start) <= START_TOL_S \
                and name_matches(away, names(side["away"])) and name_matches(home, names(side["home"])):
            hits.append(e)
    return hits[0] if len(hits) == 1 else None


def _athlete_id(ref: str) -> str | None:
    m = re.search(r"/athletes/(\d+)", ref or "")
    return m.group(1) if m else None


def box_totals(summary: dict) -> tuple[dict, dict]:
    """ESPN's box score -> ({athlete id: {stat: value}}, {athlete id: full name}). Pure."""
    want = {"passing": {"passingYards": "pass_yds", "passingTouchdowns": "pass_td"},
            "rushing": {"rushingYards": "rush_yds", "rushingTouchdowns": "rush_td"},
            "receiving": {"receptions": "rec", "receivingYards": "rec_yds", "receivingTouchdowns": "rec_td"}}
    tot, name = defaultdict(dict), {}
    for team in (summary.get("boxscore") or {}).get("players") or []:
        for g in team.get("statistics") or []:
            keys = want.get(g.get("name"))
            if not keys:
                continue
            for a in g.get("athletes") or []:
                aid, vals = str((a.get("athlete") or {}).get("id")), dict(zip(g.get("keys") or [], a.get("stats") or []))
                name[aid] = (a.get("athlete") or {}).get("displayName")
                for k, ours in keys.items():
                    try:
                        tot[aid][ours] = float(vals[k])
                    except (KeyError, TypeError, ValueError):
                        pass
    return dict(tot), name


def play_totals(plays: list[dict]) -> dict:
    """{athlete id: {period number: {stat: value}}} from the plays. Pure."""
    out: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    for p in plays:
        kind = (p.get("type") or {}).get("text") or ""
        per = (p.get("period") or {}).get("number")
        yds = p.get("statYardage")
        if per is None or yds is None:
            continue
        role = {x.get("type"): _athlete_id((x.get("athlete") or {}).get("$ref")) for x in p.get("participants") or []}
        if kind in ("Pass Reception", "Passing Touchdown") and role.get("passer") and role.get("receiver"):
            out[role["passer"]][per]["pass_yds"] += yds
            out[role["receiver"]][per]["rec_yds"] += yds
            out[role["receiver"]][per]["rec"] += 1
            if kind == "Passing Touchdown":
                out[role["passer"]][per]["pass_td"] += 1
                out[role["receiver"]][per]["rec_td"] += 1
        elif kind in ("Rush", "Rushing Touchdown") and role.get("rusher"):
            out[role["rusher"]][per]["rush_yds"] += yds
            if kind == "Rushing Touchdown":
                out[role["rusher"]][per]["rush_td"] += 1
    return out


# our statID -> (the play-by-play numbers it's built from, each must match the box score over the game; how)
STATS = {"passing_yards": (("pass_yds",), lambda s: s["pass_yds"]), "passing_touchdowns": (("pass_td",), lambda s: s["pass_td"]),
         "rushing_yards": (("rush_yds",), lambda s: s["rush_yds"]), "receiving_yards": (("rec_yds",), lambda s: s["rec_yds"]),
         "receiving_receptions": (("rec",), lambda s: s["rec"]),
         "touchdowns": (("rush_td", "rec_td"), lambda s: s["rush_td"] + s["rec_td"])}
ALL_KEYS = ("pass_yds", "pass_td", "rush_yds", "rush_td", "rec", "rec_yds", "rec_td")


def period_stats(summary: dict, plays: list[dict], league: str) -> dict:
    """{our player id: {(statID, period code): value}} for every player whose play-by-play matches the box score.
    Pure."""
    box, names = box_totals(summary)
    by_play = play_totals(plays)
    out, seen = {}, defaultdict(int)
    for aid, nm in names.items():
        for pid in name_ids(nm, league) if nm else ():
            seen[pid] += 1
    for aid, nm in names.items():
        if not nm:
            continue
        pp = by_play.get(aid, {})
        whole = defaultdict(float)
        for per, vals in pp.items():
            for k, v in vals.items():
                whole[k] += v
        # a number the box score doesn't list for him = he had none (0); the plays must agree
        ok = {k for k in ALL_KEYS if abs(whole.get(k, 0.0) - box.get(aid, {}).get(k, 0.0)) < 1e-9}
        vals = {}
        for code, pers in PERIODS.items():
            s = defaultdict(float)
            for per in pers:
                for k, v in pp.get(per, {}).items():
                    s[k] += v
            for stat, (keys, fn) in STATS.items():
                if all(k in ok for k in keys):
                    vals[(stat, code)] = float(fn(s))
        if vals:
            for pid in name_ids(nm, league):
                if seen[pid] == 1:                   # two players with one id: neither is graded under it
                    out[pid] = vals
    return out


def add_scores(ev: dict, g: dict, sport: str) -> int:
    """Put 1Q / 1H player stats on an Owls finished football game's event as odds[<stat>-<PLAYER>-<period>-ou-*].score
    (the keys bot/screener_sim.grade reads; never overwrites one already there). Returns stats added."""
    lg = ESPN_LEAGUE.get(sport)
    start = _ts(g.get("commenceTime") or "")
    away, home = g.get("awayTeam"), g.get("homeTeam")
    if not lg or start is None or not away or not home:
        return 0
    et = datetime.fromtimestamp(start, timezone.utc) - timedelta(hours=5)
    events, seen = [], set()
    for d in sorted({(et + timedelta(days=k)).strftime("%Y%m%d") for k in (-1, 0, 1)}):
        params = {"dates": d, "limit": 500, **({"groups": 80} if lg == "college-football" else {})}
        for e in _get(SITE.format(lg=lg) + "/scoreboard", 600, **params).get("events") or []:
            if e.get("id") not in seen:
                seen.add(e.get("id"))
                events.append(e)
    hit = find_game(events, away, home, start)
    if not hit or not (((hit.get("status") or {}).get("type") or {}).get("completed")):
        return 0
    summary = _get(SITE.format(lg=lg) + "/summary", 86400, event=hit["id"])
    plays = _get(CORE.format(lg=lg, id=hit["id"]), 86400, limit=1000).get("items") or []
    n = 0
    for pid, vals in period_stats(summary, plays, OUR_LEAGUE[sport]).items():
        for (stat, code), v in vals.items():
            for tail in ("ou-over", "ou-under", "yn-yes", "yn-no"):
                k = f"{stat}-{pid}-{code}-{tail}"
                if k not in ev["odds"]:
                    ev["odds"][k] = {"score": v}
            n += 1
    return n
