"""1st-quarter / 1st-half NBA player stats from ESPN's play-by-play, for grading period props (2026-12-07, same
request as bot/espn_football.py). Owls' graded player stats are full game only, so Underdog's 1Q points / rebounds /
assists and 1H points / PRA voided in the pick test (63 picks by 2026-12-07).

Source: site.api.espn.com/apis/site/v2/sports/basketball/nba/{scoreboard,summary} (free, no key). The summary's
`plays` carry the quarter, scoreValue, and participants by athlete id: on a made shot the first is the scorer and the
second (if any) the assister; on a rebound the first is the rebounder (team rebounds have none).

Same rules as the football grader: one final game matching both teams within 3 h; a player's stat is used only when
his play-by-play totals of what it's built from equal ESPN's box score over the whole game (never guessed).
Overtime is not part of any period here.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from .espn_football import _get, _ts, find_game, name_ids

SITE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
PERIODS = {"1q": (1,), "1h": (1, 2)}
STATS = {"points": (("pts",), lambda s: s["pts"]), "rebounds": (("reb",), lambda s: s["reb"]),
         "assists": (("ast",), lambda s: s["ast"]), "threePointersMade": (("fg3",), lambda s: s["fg3"]),
         "points+rebounds+assists": (("pts", "reb", "ast"), lambda s: s["pts"] + s["reb"] + s["ast"]),
         "points+rebounds": (("pts", "reb"), lambda s: s["pts"] + s["reb"]),
         "points+assists": (("pts", "ast"), lambda s: s["pts"] + s["ast"]),
         "rebounds+assists": (("reb", "ast"), lambda s: s["reb"] + s["ast"])}
ALL_KEYS = ("pts", "reb", "ast", "fg3")


def box_totals(summary: dict) -> tuple[dict, dict]:
    """({athlete id: {pts, reb, ast, fg3}}, {athlete id: full name}). Pure."""
    tot, name = {}, {}
    for team in (summary.get("boxscore") or {}).get("players") or []:
        for g in team.get("statistics") or []:
            keys = g.get("keys") or []
            for a in g.get("athletes") or []:
                aid = str((a.get("athlete") or {}).get("id"))
                vals = dict(zip(keys, a.get("stats") or []))
                name[aid] = (a.get("athlete") or {}).get("displayName")
                try:
                    tot[aid] = {"pts": float(vals["points"]), "reb": float(vals["rebounds"]), "ast": float(vals["assists"]),
                                "fg3": float(str(vals["threePointFieldGoalsMade-threePointFieldGoalsAttempted"]).split("-")[0])}
                except (KeyError, TypeError, ValueError):
                    pass                                   # DNP rows carry no numbers: not graded
    return tot, name


def play_totals(plays: list[dict]) -> dict:
    """{athlete id: {period: {pts, reb, ast, fg3}}}. Pure."""
    out: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    for p in plays:
        per = (p.get("period") or {}).get("number")
        kind = (p.get("type") or {}).get("text") or ""
        who = [str((x.get("athlete") or {}).get("id")) for x in p.get("participants") or [] if (x.get("athlete") or {}).get("id")]
        if per is None or not who:
            continue
        if p.get("scoringPlay"):
            v = p.get("scoreValue") or 0
            out[who[0]][per]["pts"] += v
            if v == 3:
                out[who[0]][per]["fg3"] += 1
            if len(who) > 1 and not kind.startswith("Free Throw"):
                out[who[1]][per]["ast"] += 1
        elif kind.endswith("Rebound"):
            out[who[0]][per]["reb"] += 1
    return out


def period_stats(summary: dict, plays: list[dict], league: str = "NBA") -> dict:
    """{our player id: {(statID, period code): value}} for players whose play-by-play matches the box score. Pure."""
    box, names = box_totals(summary)
    by_play = play_totals(plays)
    ids = defaultdict(int)
    for nm in names.values():
        for pid in name_ids(nm, league) if nm else ():
            ids[pid] += 1
    out = {}
    for aid, nm in names.items():
        if not nm or aid not in box:
            continue
        pp = by_play.get(aid, {})
        whole = defaultdict(float)
        for vals in pp.values():
            for k, v in vals.items():
                whole[k] += v
        ok = {k for k in ALL_KEYS if abs(whole.get(k, 0.0) - box[aid][k]) < 1e-9}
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
                if ids[pid] == 1:                    # two players with one id: neither is graded under it
                    out[pid] = vals
    return out


def add_scores(ev: dict, g: dict) -> int:
    """Put 1Q / 1H NBA player stats on an Owls finished game's event (odds[<stat>-<PLAYER>-<period>-ou-*].score; never
    overwrites). Returns stats added."""
    start = _ts(g.get("commenceTime") or "")
    away, home = g.get("awayTeam"), g.get("homeTeam")
    if start is None or not away or not home:
        return 0
    et = datetime.fromtimestamp(start, timezone.utc) - timedelta(hours=5)
    events, seen = [], set()
    for d in sorted({(et + timedelta(days=k)).strftime("%Y%m%d") for k in (-1, 0, 1)}):
        for e in _get(SITE + "/scoreboard", 600, dates=d, limit=500).get("events") or []:
            if e.get("id") not in seen:
                seen.add(e.get("id"))
                events.append(e)
    hit = find_game(events, away, home, start)
    if not hit or not (((hit.get("status") or {}).get("type") or {}).get("completed")):
        return 0
    summary = _get(SITE + "/summary", 86400, event=hit["id"])
    n = 0
    for pid, vals in period_stats(summary, summary.get("plays") or []).items():
        for (stat, code), v in vals.items():
            for tail in ("ou-over", "ou-under", "yn-yes", "yn-no"):
                k = f"{stat}-{pid}-{code}-{tail}"
                if k not in ev["odds"]:
                    ev["odds"][k] = {"score": v}
            n += 1
    return n
