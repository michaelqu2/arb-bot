"""NHL player stats from the NHL's own public site, for grading hockey props (2026-12-04, Michael: "yes" to an NHL
grader). Owls' graded player stats (/api/v1/nhl/props/results) return 0 players for every NHL game, so none of the
~10,600 NHL pick'em lines recorded since 2026-11-30 had ever been graded.

Source: api-web.nhle.com (free, no key, read-only):
  /v1/score/<YYYY-MM-DD>            the day's games (id, start time, team names, state)
  /v1/gamecenter/<id>/boxscore      per-player goals, assists, points, shots on goal, blocked shots; goalie saves
  /v1/gamecenter/<id>/play-by-play  rosterSpots: full first/last names (the box score has only "M. Backlund")
A game is used only when it's final, it's the ONLY game whose two team nicknames both match the Owls game and whose
start is within 3 h of it. A player is used only when his full name gives a player id no one else in that game has.
Power-play points aren't in the box score (only power-play goals) - those lines stay ungraded.
"""
from __future__ import annotations

import logging
from collections import defaultdict
import time
from datetime import datetime, timedelta, timezone

import requests

log = logging.getLogger(__name__)
BASE = "https://api-web.nhle.com/v1"
START_TOL_S = 3 * 3600
# statID in our odd ids -> how to read it from one box-score row
SKATER = {"goals": "goals", "assists": "assists", "goals+assists": "points", "shots_onGoal": "sog", "blocks": "blockedShots"}
GOALIE = {"goalie_saves": "saves"}
_cache: dict = {}


def _get(path: str, ttl: float = 600) -> dict:
    hit = _cache.get(path)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    r = requests.get(BASE + path, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    j = r.json()
    _cache[path] = (time.time(), j)
    return j


def _ts(s: str) -> float | None:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def _nick_ok(full: str, nhl_team: dict) -> bool:
    """'Calgary Flames' vs the NHL's {'commonName' or 'name': {'default': 'Flames'}}. Pure."""
    nick = ((nhl_team.get("commonName") or nhl_team.get("name") or {}).get("default") or "").strip().lower()
    return bool(nick) and (full or "").strip().lower().endswith(nick)


def find_game(games: list[dict], away: str, home: str, start: float) -> dict | None:
    """The one NHL game for this matchup and start time, or None. Pure."""
    hits = [g for g in games if _nick_ok(away, g.get("awayTeam") or {}) and _nick_ok(home, g.get("homeTeam") or {})
            and (t := _ts(g.get("startTimeUTC") or "")) is not None and abs(t - start) <= START_TOL_S]
    return hits[0] if len(hits) == 1 else None


def name_ids(name: str) -> set[str]:
    """Every player id our feeds may use for this name: hyphens and periods are written either way
    ("Nugent-Hopkins" -> NUGENT_HOPKINS or NUGENTHOPKINS, "J.T." -> JT or J_T). Pure."""
    from .owls_pinnacle import player_id
    out = set()
    for a in (name, name.replace("-", ""), name.replace("-", " ")):
        for b in (a, a.replace(".", ""), a.replace(".", " ")):
            out.add(player_id(" ".join(b.split()), "NHL"))
    return out


def player_stats(box: dict, pbp: dict) -> dict:
    """{player id ("SIDNEY_CROSBY_1_NHL"): {statID: value}} for every player who played. Pure."""
    names = {}
    for r in pbp.get("rosterSpots") or []:
        fn, ln = (r.get("firstName") or {}).get("default"), (r.get("lastName") or {}).get("default")
        if r.get("playerId") and fn and ln:
            names[r["playerId"]] = f"{fn} {ln}"
    out, dup = {}, set()
    for side in ("awayTeam", "homeTeam"):
        team = (box.get("playerByGameStats") or {}).get(side) or {}
        for grp, table in (("forwards", SKATER), ("defense", SKATER), ("goalies", GOALIE)):
            for p in team.get(grp) or []:
                name = names.get(p.get("playerId"))
                if not name:
                    continue
                vals = {sid: float(p[k]) for sid, k in table.items() if isinstance(p.get(k), (int, float))}
                for pid in name_ids(name):
                    if pid in out:
                        dup.add(pid)
                    out[pid] = vals
    for pid in dup:
        out.pop(pid, None)
    return out


def period_stats(box: dict, pbp: dict, period: int = 1) -> dict:
    """1st-period stats from the NHL's play-by-play (2026-12-07): {player id: {statID: value}} for shots on goal,
    goals, assists, points (skaters) and saves / goals against (goalies). A player's stat is used only when his
    play-by-play total over the whole game equals the box score (never guessed). Pure."""
    names = {}
    for r in pbp.get("rosterSpots") or []:
        fn, ln = (r.get("firstName") or {}).get("default"), (r.get("lastName") or {}).get("default")
        if r.get("playerId") and fn and ln:
            names[r["playerId"]] = f"{fn} {ln}"
    whole, first = defaultdict(lambda: defaultdict(float)), defaultdict(lambda: defaultdict(float))
    for p in pbp.get("plays") or []:
        kind, d = p.get("typeDescKey"), p.get("details") or {}
        per = (p.get("periodDescriptor") or {}).get("number")
        if (p.get("periodDescriptor") or {}).get("periodType") == "SO":
            continue                                         # shootout attempts aren't shots / goals
        add = []
        if kind == "shot-on-goal":
            add = [(d.get("shootingPlayerId"), "sog"), (d.get("goalieInNetId"), "saves")]
        elif kind == "goal":
            add = [(d.get("scoringPlayerId"), "sog"), (d.get("scoringPlayerId"), "goals"), (d.get("goalieInNetId"), "ga"),
                   (d.get("assist1PlayerId"), "assists"), (d.get("assist2PlayerId"), "assists")]
        for who, k in add:
            if who:
                whole[who][k] += 1
                if per == period:
                    first[who][k] += 1
    box_of = {}
    for side in ("awayTeam", "homeTeam"):
        team = (box.get("playerByGameStats") or {}).get(side) or {}
        for grp in ("forwards", "defense", "goalies"):
            for p in team.get(grp) or []:
                box_of[p.get("playerId")] = p
    rules = {"shots_onGoal": (("sog", "sog"),), "goals": (("goals", "goals"),), "assists": (("assists", "assists"),),
             "goals+assists": (("goals", "goals"), ("assists", "assists")), "goalie_saves": (("saves", "saves"),),
             "goalie_goalsAgainst": (("ga", "goalsAgainst"),)}
    out, dup = {}, set()
    for pl, name in names.items():
        b = box_of.get(pl)
        if not b:
            continue
        vals = {}
        for sid, parts in rules.items():
            if all(isinstance(b.get(bk), (int, float)) and abs(whole[pl][k] - b[bk]) < 1e-9 for k, bk in parts):
                vals[sid] = float(sum(first[pl][k] for k, _ in parts))
        if not vals:
            continue
        for pid in name_ids(name):
            if pid in out:
                dup.add(pid)
            out[pid] = vals
    for pid in dup:
        out.pop(pid, None)
    return out


def add_scores(ev: dict, g: dict) -> int:
    """Put NHL box-score stats on an Owls finished game's event as odds[<stat>-<PLAYER>-game-ou-*].score (same keys
    owls_feed.add_prop_scores writes; never overwrites one already there). Returns stats added."""
    start = _ts(g.get("commenceTime") or "")
    away, home = g.get("awayTeam"), g.get("homeTeam")
    if start is None or not away or not home:
        return 0
    et = datetime.fromtimestamp(start, timezone.utc) - timedelta(hours=5)
    games = []
    for d in {(et + timedelta(days=k)).date().isoformat() for k in (-1, 0, 1)}:
        games += _get(f"/score/{d}").get("games") or []
    seen, uniq = set(), []
    for x in games:
        if x.get("id") not in seen:
            seen.add(x.get("id"))
            uniq.append(x)
    hit = find_game(uniq, away, home, start)
    if not hit or hit.get("gameState") not in ("OFF", "FINAL"):
        return 0
    stats = player_stats(_get(f"/gamecenter/{hit['id']}/boxscore", 86400), _get(f"/gamecenter/{hit['id']}/play-by-play", 86400))
    n = 0
    for pid, vals in stats.items():
        for sid, v in vals.items():
            for tail in ("ou-over", "ou-under", "yn-yes", "yn-no"):
                k = f"{sid}-{pid}-game-{tail}"
                if k not in ev["odds"]:
                    ev["odds"][k] = {"score": v}
            n += 1
    # 1st period (Underdog's "1P Shots" / saves / goals against), from the play-by-play
    pbp = _get(f"/gamecenter/{hit['id']}/play-by-play", 86400)
    for pid, vals in period_stats(_get(f"/gamecenter/{hit['id']}/boxscore", 86400), pbp).items():
        for sid, v in vals.items():
            for tail in ("ou-over", "ou-under", "yn-yes", "yn-no"):
                k = f"{sid}-{pid}-1p-{tail}"
                if k not in ev["odds"]:
                    ev["odds"][k] = {"score": v}
            n += 1
    return n
