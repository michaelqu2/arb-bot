"""
Pinnacle player-prop kickoff lines for Underdog legs - added 2026-10-15
(Michael: "make sure they are devigged and also use both comparison from
underdog, kalshi and a sharpbook too").

Pinnacle is the standard sharp book. Its website reads a public guest API
(guest.api.arcadia.pinnacle.com, the same key the site ships to every
browser) that answers from this machine with no login - checked live
2026-10-15. Player props are listed per league as "special" matchups
("Cade Cunningham Total Points", Over/Under) and priced in
/leagues/<id>/markets/straight (American odds, one line per prop).

Pinnacle keeps no public price history, so - exactly like Underdog's board
(bot/underdog_lines.py) - this snapshots the props of every OPEN Underdog
leg's player on each Underdog snapshot. The last snapshot at or before the
game's start is the Pinnacle kickoff line.

Devig: the two-way over/under is rescaled to sum to 1 (multiplicative, the
same baseline method bot/devig.py uses everywhere else here).

  same line as your pick -> p_pinnacle = devigged chance of your side
  different line         -> no price at your number; `pin_line_diff` says
      how far Pinnacle's line sits from yours, signed in your favour
      (Higher: Pinnacle line - your line; Lower: your line - Pinnacle line),
      e.g. you took Higher 24.5 while Pinnacle's line was 25.5 = +1.
"""

from __future__ import annotations

import logging
import time

import requests

from . import db
from .underdog_clv import _name_key

log = logging.getLogger("arb_bot.pinnacle_props")

_BASE = "https://guest.api.arcadia.pinnacle.com/0.1"
_HEADERS = {"X-API-Key": "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R", "Referer": "https://www.pinnacle.com/",
            "User-Agent": "Mozilla/5.0"}

# Underdog sport_id -> Pinnacle league id (checked live 2026-10-15).
LEAGUES = {"NBA": 487, "WNBA": 578, "NHL": 1456, "NFL": 889, "CFB": 880, "MLB": 246}

# (Underdog sport, Underdog stat) -> Pinnacle's stat words ("<player> Total <stat>").
STATS = {
    ("NBA", "points"): "Points", ("NBA", "rebounds"): "Rebounds", ("NBA", "assists"): "Assists",
    ("NBA", "pts_rebs_asts"): "Pts & Rebs & Asts", ("NBA", "three_points_made"): "Threes Made",
    ("WNBA", "points"): "Points", ("WNBA", "rebounds"): "Rebounds", ("WNBA", "assists"): "Assists",
    ("WNBA", "pts_rebs_asts"): "Pts & Rebs & Asts", ("WNBA", "three_points_made"): "Threes Made",
    ("NHL", "shots"): "Shots On Goal", ("NHL", "goals"): "Goals", ("NHL", "assists"): "Assists",
    ("NFL", "passing_yds"): "Passing Yards", ("NFL", "rushing_yds"): "Rushing Yards",
    ("NFL", "receiving_yds"): "Receiving Yards", ("NFL", "receptions"): "Receptions",
    ("NFL", "passing_att"): "Pass Attempts", ("NFL", "passing_comps"): "Pass Completions",
    ("NFL", "passing_tds"): "Touchdown Passes", ("NFL", "rush_rec_tds"): "Touchdowns",
    ("NFL", "rushing_att"): "Rush Attempts", ("NFL", "interceptions"): "Interceptions",
    ("CFB", "passing_yds"): "Passing Yards", ("CFB", "rushing_yds"): "Rushing Yards",
    ("CFB", "receiving_yds"): "Receiving Yards", ("CFB", "receptions"): "Receptions",
    ("MLB", "strikeouts"): "Strikeouts", ("MLB", "total_bases"): "Bases", ("MLB", "home_runs"): "Home Runs",
}
MATCH_WINDOW_S = 6 * 3600   # Pinnacle's start must be this close to Underdog's


def _get(path: str):
    r = requests.get(_BASE + path, headers=_HEADERS, timeout=20)
    r.raise_for_status()
    return r.json()


def american_to_decimal(a) -> float | None:
    try:
        a = float(a)
    except (TypeError, ValueError):
        return None
    if a >= 100:
        return 1 + a / 100
    if a <= -100:
        return 1 + 100 / -a
    return None


def parse_props(matchups: list[dict], markets: list[dict]) -> list[dict]:
    """Pinnacle player props as flat rows. Pure."""
    prices = {}
    for mk in markets:
        if mk.get("period") == 0 and mk.get("type") == "total":
            prices[mk["matchupId"]] = mk.get("prices") or []
    out = []
    for m in matchups:
        sp = m.get("special") or {}
        desc = sp.get("description") or ""
        if sp.get("category") != "Player Props" or " Total " not in desc:
            continue
        player, stat = desc.split(" Total ", 1)
        stat = stat.split(" (")[0].strip()
        side = {p.get("id"): (p.get("name") or "").lower() for p in m.get("participants") or []}
        over = under = line = None
        for p in prices.get(m.get("id"), []):
            who = side.get(p.get("participantId"))
            if who == "over":
                over, line = american_to_decimal(p.get("price")), p.get("points")
            elif who == "under":
                under = american_to_decimal(p.get("price"))
        if not over or not under or line is None:
            continue
        start = (m.get("parent") or {}).get("startTime") or m.get("startTime")
        out.append({"matchup_id": m.get("id"), "player": player.strip(), "player_key": _name_key(player),
                    "stat": stat, "line": float(line), "over_dec": over, "under_dec": under,
                    "start_ts": _iso(start)})
    return out


def _iso(s):
    if not s:
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def snapshot(open_legs: list[dict]) -> dict:
    """Store Pinnacle's current props for every open leg's player."""
    want = {}
    for leg in open_legs:
        league = LEAGUES.get((leg.get("sport_id") or "").upper())
        if league and STATS.get(((leg.get("sport_id") or "").upper(), leg.get("stat"))):
            want.setdefault(league, set()).add(_name_key(leg.get("player")))
    now, rows = time.time(), []
    for league, players in want.items():
        try:
            props = parse_props(_get(f"/leagues/{league}/matchups"), _get(f"/leagues/{league}/markets/straight"))
        except Exception as e:  # noqa: BLE001 - one league failing never stops the rest
            log.warning("Pinnacle league %s failed: %s", league, str(e)[:200])
            continue
        rows += [{**p, "ts": now, "league_id": league} for p in props if p["player_key"] in players]
    if rows:
        db.store_pin_prop_snaps(rows)
    return {"leagues": len(want), "stored": len(rows)}


def leg_close(leg: dict, snaps: list[dict]) -> dict:
    """Pure: this leg's Pinnacle kickoff line from the snapshots."""
    sport = (leg.get("sport_id") or "").upper()
    stat = STATS.get((sport, leg.get("stat")))
    start, line = leg.get("scheduled_ts"), leg.get("line")
    if not stat:
        return {"pin_status": "not_on_pinnacle"}
    if not start or line is None or leg.get("choice") not in ("higher", "lower"):
        return {"pin_status": "leg_incomplete"}
    key = _name_key(leg.get("player"))
    mine = [s for s in snaps if s["player_key"] == key and s["stat"] == stat and s["ts"] <= start
            and s.get("start_ts") and abs(s["start_ts"] - start) <= MATCH_WINDOW_S]
    if not mine:
        return {"pin_status": "no_snapshot"}
    close = max(mine, key=lambda s: s["ts"])
    out = {"pin_status": "ok", "pin_line": close["line"], "pin_close_ts": close["ts"],
           "pin_final": time.time() >= start}
    over_p, under_p = 1 / close["over_dec"], 1 / close["under_dec"]
    out["pin_overround"] = over_p + under_p
    if abs(close["line"] - line) > 1e-9:
        diff = close["line"] - line
        out.update({"pin_status": "different_line",
                    "pin_line_diff": diff if leg["choice"] == "higher" else -diff})
        return out
    mine_p = over_p if leg["choice"] == "higher" else under_p
    out["p_pinnacle"] = mine_p / out["pin_overround"]          # devigged
    return out


def attach(rows: list[dict]) -> None:
    snaps = db.list_pin_prop_snaps()
    for r in rows:
        if r.get("venue") != "underdog":
            continue
        for leg in r.get("legs") or []:
            leg.update(leg_close(leg, snaps))
