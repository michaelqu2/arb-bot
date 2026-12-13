"""Pinnacle's own feed via Owls (2026-11-29, stage 2 of the Owls switch).

GET /api/v2/pinnacle/{sport}?league=<sport>&marketIds=* returns Pinnacle's native guest-API
data, ~60 s old: {matchupId: {topics: {topic: matchup-with-embedded-markets}}}. Game
matchups (type "matchup", no parent) carry the two teams; player props are type "special",
category "Player Props", description "<Player> Total <Stat>", participants Over/Under, and a
"total" market whose prices carry the line (`points`) and Pinnacle's max stake (`limits`).
Checked against live responses 2026-11-29 (NBA 149 / NFL 391 upcoming priced props).

This adds Pinnacle's player props to the Owls board events built by bot/owls_feed.py, as
`<statID>-<PLAYER_ID>-game-ou-over/under` with the event's `players` filled in, so the
screener, the pick'em matcher (bot/pickem_board.py) and the Kalshi prop matcher
(bot/kalshi_map.py) use them unchanged.

Joining a Pinnacle game to a board game is strict: both team names must match
(kalshi_map.name_matches - "Georgia" = "Georgia Bulldogs", never "Georgia Southern") and
the start times must be within 6 hours, with exactly one candidate. Anything else is skipped.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime

from . import owls_client

log = logging.getLogger("arb_bot.owls_pinnacle")

SPORTS = {"NFL": "nfl", "NCAAF": "ncaaf", "NBA": "nba", "NCAAB": "ncaab", "NHL": "nhl", "MLB": "mlb",
          "WNBA": "wnba"}
_BB = {"Points": "points", "Rebounds": "rebounds", "Assists": "assists",
       "Pts & Rebs & Asts": "points+rebounds+assists", "Threes Made": "threePointersMade"}
_FB = {"Receptions": "receiving_receptions", "Receiving Yards": "receiving_yards",
       "Rushing Yards": "rushing_yards", "Passing Yards": "passing_yards", "Pass Attempts": "passing_attempts",
       "Pass Completions": "passing_completions", "Touchdown Passes": "passing_touchdowns",
       "Rush Attempts": "rushing_attempts", "Interceptions": "passing_interceptions",
       "Touchdowns": "touchdowns", "Field Goals": "fieldGoals_made"}
# Pinnacle's stat words -> the statIDs the rest of the code uses (bot/pickem_board.UD_STAT_MAP)
STATS = {"NBA": _BB, "NCAAB": _BB, "WNBA": _BB, "NFL": _FB, "NCAAF": _FB,
         "NHL": {"Shots On Goal": "shots_onGoal", "Goals": "goals", "Assists": "assists",
                 "Points": "goals+assists", "Saves": "goalie_saves"},
         "MLB": {"Strikeouts": "pitching_strikeouts", "Bases": "batting_totalBases",
                 "Home Runs": "batting_homeRuns", "Hits": "batting_hits"}}
MATCH_WINDOW_S = 6 * 3600
MIN_REFETCH_S = 115     # Pinnacle every ~2 min: keeps all processes near the 300k/month pace
FULL_REFETCH_S = 60     # ...every ~1 min while Owls runs at full pace with room left (2026-12-02, Michael:
                        # "dont slow it down ... keep going"); Pinnacle's own feed updates about once a minute


def refetch_s() -> float:
    try:
        if owls_client.PACE == "full" and owls_client.allowed_per_minute() >= owls_client.FULL_PER_MIN:
            return FULL_REFETCH_S
    except Exception:  # noqa: BLE001
        pass
    return MIN_REFETCH_S
_cache: dict = {}
_lock = threading.Lock()
_SUFFIX = {"jr", "sr", "ii", "iii", "iv", "v"}


def _ts(s) -> float | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def player_id(name: str, league: str) -> str:
    """'Austin Reaves' -> 'AUSTIN_REAVES_1_NBA' (same style as the old feed's ids). Pure."""
    from .kalshi_map import player_key
    return "_".join(player_key(name).upper().split()) + f"_1_{league}"


def in_play(ev: dict) -> bool:
    s = ev.get("status") or {}
    return bool(s.get("live") or s.get("started"))


def flatten(data: dict, live: bool | None = None) -> list[dict]:
    """{id: {topics: {...}}} -> one matchup per id (newest version across its topics). live=True: only
    in-play topics (.../live/..., isLive), False: only pre-game ones. Pure."""
    out = []
    for v in (data or {}).values():
        tops = [t for k, t in (v.get("topics") or {}).items() if isinstance(t, dict)
                and (live is None or bool(t.get("isLive") and "/live" in k) == live)]
        if tops:
            out.append(max(tops, key=lambda t: t.get("version") or 0))
    return out


def _am(x) -> str | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if -100 < v < 100 else (f"{v:+.0f}" if v == int(v) else f"{v:+.2f}")


def link_games(matchups: list[dict], events: list[dict]) -> dict:
    """Pinnacle game matchup id -> board event, when exactly one board game fits. Pure."""
    from .kalshi_map import name_matches
    out = {}
    for m in matchups:
        if m.get("type") != "matchup" or m.get("parentId") or (m.get("units") or "Regular") != "Regular":
            continue
        side = {p.get("alignment"): p.get("name") for p in m.get("participants") or []}
        st = _ts(m.get("startTime"))
        if not side.get("home") or not side.get("away") or st is None:
            continue
        hits = []
        for e in events:
            es_ = _ts((e.get("status") or {}).get("startsAt"))
            t = e.get("teams") or {}
            if es_ is None or abs(es_ - st) > MATCH_WINDOW_S:
                continue
            if name_matches(side["home"], (t.get("home") or {}).get("names") or {}) and \
                    name_matches(side["away"], (t.get("away") or {}).get("names") or {}):
                hits.append(e)
        if len(hits) == 1:
            out[m["id"]] = hits[0]
    return out


def add_props(league: str, events: list[dict], data: dict, upd_iso: str | None = None) -> int:
    """Put Pinnacle's player props into the matching board events. In place; returns props added."""
    stats = STATS.get(league) or {}
    ms = flatten(data)
    games = link_games(ms, events)
    n = 0
    for m in ms:
        sp = m.get("special") or {}
        desc = sp.get("description") or ""
        if sp.get("category") != "Player Props" or " Total " not in desc:
            continue
        ev = games.get(m.get("parentId"))
        if not ev or in_play(ev):
            # Pinnacle keeps listing its PRE-GAME props after the start (2026-11-30: Kent Johnson Under
            # 0.5 assists "57%" in the 1st period while Kalshi had 9c). Never on a game in progress.
            continue
        player, stat_words = desc.split(" Total ", 1)
        if "(" in stat_words or not player.strip():
            continue                                   # e.g. "(1st Half)" - not a full-game prop
        stat = stats.get(stat_words.strip())
        if not stat:
            continue
        side = {p.get("id"): (p.get("name") or "").lower() for p in m.get("participants") or []}
        mk = next((x for x in m.get("markets") or [] if x.get("period") == 0 and x.get("type") == "total"), None)
        if not mk:
            continue
        got = {}
        for p in mk.get("prices") or []:
            who = side.get(p.get("participantId"))
            if who in ("over", "under") and p.get("points") is not None:
                got[who] = (_am(p.get("price")), float(p["points"]))
        if set(got) != {"over", "under"} or None in (got["over"][0], got["under"][0]) or got["over"][1] != got["under"][1]:
            continue
        pid = player_id(player.strip(), league)
        ev.setdefault("players", {})[pid] = {"name": player.strip()}
        lim = next((x.get("amount") for x in mk.get("limits") or [] if x.get("type") == "maxRiskStake"), None)
        for ou in ("over", "under"):
            odd_id = f"{stat}-{pid}-game-ou-{ou}"
            entry = ev["odds"].setdefault(odd_id, {"oddID": odd_id, "statID": stat, "statEntityID": pid,
                                                   "playerID": pid, "periodID": "game", "betTypeID": "ou",
                                                   "sideID": ou, "byBookmaker": {}})
            entry["byBookmaker"]["pinnacle"] = {"odds": got[ou][0], "available": True, "overUnder": got[ou][1],
                                                "lastUpdatedAt": upd_iso, **({"limit": lim} if lim else {})}
            entry.setdefault("bookOverUnder", got[ou][1])
        n += 1
    return n


def fetch(league: str, now: float | None = None) -> tuple[dict, str | None]:
    """Pinnacle's feed for one league (cached), and its as-of time."""
    now = time.time() if now is None else now
    sport = SPORTS.get(league)
    if not sport:
        return {}, None
    with _lock:
        ts, cached = _cache.get(league, (0.0, None))
        if cached is not None and now - ts < refetch_s():
            return cached
    try:
        body = owls_client.get(f"/api/v2/pinnacle/{sport}", cache_s=refetch_s(), league=sport, marketIds="*")
    except RuntimeError as e:
        if cached is not None:
            return cached
        raise
    meta = body.get("meta") or {}
    got = (body.get("data") or {}, meta.get("cacheTimestamp") or meta.get("timestamp"))
    with _lock:
        _cache[league] = (now, got)
    return got


# --- Pinnacle game lines: full game, halves / quarters / periods, team totals -------------
# Pinnacle's period numbers (checked on live NFL / NHL lines 2026-11-29: NFL period 1 total
# 21.5 and period 3 total 7.5 against a 43.5 game total; NHL periods 1-3 totals 1.5-2 against
# a 6 game total). Hockey period 6 is regulation with a draw (3-way): left out. 2nd half and
# 4th quarter are left out (overtime treatment unconfirmed, as in bot/kalshi_map.py).
PERIODS = {"NFL": {0: "game", 1: "1h", 3: "1q", 4: "2q", 5: "3q"},
           "NCAAF": {0: "game", 1: "1h", 3: "1q", 4: "2q", 5: "3q"},
           "NBA": {0: "game", 1: "1h", 3: "1q", 4: "2q", 5: "3q"},
           "WNBA": {0: "game", 1: "1h", 3: "1q", 4: "2q", 5: "3q"},
           "NCAAB": {0: "game", 1: "1h"},
           "NHL": {0: "game", 1: "1p", 2: "2p", 3: "3p"},
           "MLB": {0: "game"}}
# A part-of-game total must look like that part of the game (share of the full-game total),
# or the whole period is skipped for that game - guards the period numbering above.
_SHARE = {"1h": (0.35, 0.65), "1q": (0.12, 0.38), "2q": (0.12, 0.38), "3q": (0.12, 0.38),
          "1p": (0.15, 0.5), "2p": (0.15, 0.5), "3p": (0.15, 0.5)}


def _period_ok(per: str, markets: list[dict], code: int) -> bool:
    if per == "game":
        return True
    tot = {x.get("period"): x for x in markets if x.get("type") == "total" and not x.get("isAlternate")}
    try:
        part, whole = float(tot[code]["prices"][0]["points"]), float(tot[0]["prices"][0]["points"])
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    lo, hi = _SHARE[per]
    return whole > 0 and lo <= part / whole <= hi


# Pinnacle's ALTERNATE spreads and totals (2026-12-13, Michael: price every Kalshi spread rung against a sharp fair
# price, not just the main line). Kept beside the main price as entry["alts"]["pinnacle"] = [[line, this side's
# american, other side's american, updated], ...] - the same shape bot/owls_books.py uses for props - on BOTH sides'
# entries (home spread rows carry the home line). Nothing on the board reads game-line alts except
# ev_screener.kalshi_leg_fairs (combo legs); the main line is untouched.
def _add_alts(ev: dict, m: dict, pmap: dict, upd_iso: str | None) -> int:
    n = 0
    fresh: dict = {}
    for x in m.get("markets") or []:
        per = pmap.get(x.get("period"))
        prices = x.get("prices") or []
        if not x.get("isAlternate") or x.get("status", "open") != "open" or not per or len(prices) != 2:
            continue
        by = {p.get("designation"): p for p in prices}
        t = x.get("type")
        if t == "spread" and set(by) == {"home", "away"}:
            sides = (("home", "away"), ("away", "home"))
            ids = {d: f"points-{d}-{per}-sp-{d}" for d in ("home", "away")}
        elif t == "total" and set(by) == {"over", "under"}:
            sides = (("over", "under"), ("under", "over"))
            ids = {d: f"points-all-{per}-ou-{d}" for d in ("over", "under")}
        else:
            continue
        for d, o in sides:
            a, b = _am(by[d].get("price")), _am(by[o].get("price"))
            if a is None or b is None or by[d].get("points") is None:
                continue
            fresh.setdefault(ids[d], []).append([float(by[d]["points"]), a, b, upd_iso])
    for odd_id, rows in fresh.items():
        entry = ev["odds"].get(odd_id)
        if entry is None:
            continue                        # no main line for this market on the board: nothing to sit beside
        entry.setdefault("alts", {})["pinnacle"] = rows
        n += len(rows)
    return n


def add_games(league: str, events: list[dict], data: dict, upd_iso: str | None = None) -> int:
    """Pinnacle's main (non-alternate) game lines into the matching board events: full game
    where the board has no Pinnacle price, plus halves / quarters / periods and team totals.
    In place; returns lines added."""
    pmap = PERIODS.get(league) or {}
    pre, lv = flatten(data, False), flatten(data, True)
    games = link_games(flatten(data), events)
    n = 0
    for m, m_live in [(x, False) for x in pre] + [(x, True) for x in lv]:
        ev = games.get(m.get("id"))
        if not ev or in_play(ev) != m_live:      # a pre-game price never on a game in progress
            continue
        if league in ("NCAAF", "NCAAB"):
            # The board names college teams with mascots ("Texas Longhorns"); Pinnacle uses the
            # school name ("Texas"), which is what the +EV bots' college resolver expects.
            for p in m.get("participants") or []:
                if p.get("alignment") in ("home", "away") and p.get("name"):
                    ev["teams"][p["alignment"]]["names"]["school"] = p["name"]
        n += _add_alts(ev, m, pmap, upd_iso)
        mks = [x for x in m.get("markets") or [] if not x.get("isAlternate") and x.get("status", "open") == "open"]
        for x in mks:
            per = pmap.get(x.get("period"))
            prices = x.get("prices") or []
            if not per or len(prices) != 2 or not _period_ok(per, mks, x.get("period")):
                continue
            t, rows = x.get("type"), []
            for p in prices:
                d, am = p.get("designation"), _am(p.get("price"))
                if am is None:
                    rows = []
                    break
                if t == "moneyline" and d in ("home", "away") and per == "game":
                    rows.append((f"points-{d}-game-ml-{d}", am, {}))
                elif t == "spread" and d in ("home", "away") and p.get("points") is not None:
                    rows.append((f"points-{d}-{per}-sp-{d}", am, {"spread": float(p["points"])}))
                elif t == "total" and d in ("over", "under") and p.get("points") is not None:
                    rows.append((f"points-all-{per}-ou-{d}", am, {"overUnder": float(p["points"])}))
                elif t == "team_total" and x.get("side") in ("home", "away") and d in ("over", "under") \
                        and p.get("points") is not None:
                    rows.append((f"points-{x['side']}-{per}-ou-{d}", am, {"overUnder": float(p["points"])}))
            if len({r[0] for r in rows}) != 2:
                continue
            if t in ("total", "team_total") and rows[0][2]["overUnder"] != rows[1][2]["overUnder"]:
                continue
            lim = next((y.get("amount") for y in x.get("limits") or [] if y.get("type") == "maxRiskStake"), None)
            for odd_id, am, extra in rows:
                parts = odd_id.split("-")
                entry = ev["odds"].setdefault(odd_id, {"oddID": odd_id, "statID": parts[0], "statEntityID": parts[1],
                                                       "periodID": parts[2], "betTypeID": parts[3], "sideID": parts[4],
                                                       "byBookmaker": {}})
                if "pinnacle" in entry["byBookmaker"]:
                    continue                    # the board's Pinnacle price stays
                entry["byBookmaker"]["pinnacle"] = {"odds": am, "available": True, "lastUpdatedAt": upd_iso,
                                                    **extra, **({"limit": lim} if lim else {})}
                for fld, ref in (("spread", "bookSpread"), ("overUnder", "bookOverUnder")):
                    if fld in extra:
                        entry.setdefault(ref, extra[fld])
                n += 1
    return n
