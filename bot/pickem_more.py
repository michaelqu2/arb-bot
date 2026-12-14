"""Sleeper and DraftKings Pick6 boards for the pick'em page (2026-11-30).

  Sleeper  public GET https://api.sleeper.app/lines/available (no login), each side with its REAL payout
           (`payout_multiplier`, decimal odds per pick; 1.78 is the standard even pick and entries multiply).
           Names from /v1/players/{sport} (saved for a day), game dates from /schedule/.
  Pick6    Owls /api/v2/pick6/{sport}: each side's `standingsMultiplier` (x the entry's base payout).

Both are turned into the same pick dicts as Underdog's board and matched by pickem_board.match_rows
(league + exact player + exact stat/period + same game, else left out). PrizePicks refuses automated
reads (403), so it isn't here. Detection only.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

from . import owls_client
from .pickem_board import _f, norm_name

log = logging.getLogger("arb_bot.pickem_more")

SLEEPER_STD = 1.78            # Sleeper's standard even pick; an entry's payout is the picks multiplied
SLEEPER_EVERY_S, PICK6_EVERY_S = 15, 10    # Sleeper 60 s until 2026-12-13 (15 s: its shaded payouts get corrected fast); Pick6 was 170 s; 10 s from 2026-12-08 (Owls Hall of Fame, ~80 of 380 requests/min used)
MAX_AGE_S = 900
_DIR = os.path.join(os.path.dirname(__file__), "..", "data", "sleeper")
_ET = ZoneInfo("America/New_York")
_H = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "gzip"}
G = "game"
_BB = {"points": ("points", G), "rebounds": ("rebounds", G), "assists": ("assists", G), "threes_made": ("threePointersMade", G),
       "pts_reb_ast": ("points+rebounds+assists", G), "points_and_rebounds": ("points+rebounds", G),
       "points_and_assists": ("points+assists", G), "rebounds_and_assists": ("rebounds+assists", G), "steals": ("steals", G),
       "blocks": ("blocks", G), "blocks_and_steals": ("blocks+steals", G), "first_qtr_points": ("points", "1q"),
       "first_qtr_rebounds": ("rebounds", "1q"), "first_qtr_assists": ("assists", "1q"),
       "double_double": ("doubleDouble", G)}                      # 2026-12-07
_FB = {"receiving_yards": ("receiving_yards", G), "receptions": ("receiving_receptions", G), "rushing_yards": ("rushing_yards", G),
       "rushing_attempts": ("rushing_attempts", G), "passing_yards": ("passing_yards", G), "passing_touchdowns": ("passing_touchdowns", G),
       "passing_attempts": ("passing_attempts", G), "pass_completions": ("passing_completions", G),
       "interceptions": ("passing_interceptions", G), "longest_reception": ("receiving_longestReception", G),
       "longest_rush": ("rushing_longestRush", G), "rushing_and_receiving_yards": ("rushing+receiving_yards", G),
       "anytime_touchdowns": ("touchdowns", G), "field_goal_made": ("fieldGoals_made", G),
       # 2026-12-07 (Michael: "price everything"): the same stat ids Underdog's map uses (bot/pickem_board.py)
       "tackles": ("defense_soloTackles", G), "assists": ("defense_assistedTackles", G),
       "tackles_and_assists": ("defense_combinedTackles", G), "sacks": ("defense_sacks", G),
       "extra_point_made": ("extraPoints_kicksMade", G), "kicking_points": ("kicking_totalPoints", G),
       "longest_passing_completion": ("passing_longestCompletion", G), "passing_and_rushing_yards": ("passing+rushing_yards", G)}
SLEEPER_STATS = {"NBA": _BB, "NCAAB": _BB, "NFL": _FB, "NCAAF": _FB,
                 "NHL": {"points": ("goals+assists", G), "shots": ("shots_onGoal", G), "assists": ("assists", G), "goals": ("goals", G),
                         "powerplay_points": ("powerPlay_goals+assists", G), "saves": ("goalie_saves", G), "blocked_shots": ("blocks", G)}}
SLEEPER_SPORTS = {"nba": "NBA", "nfl": "NFL", "cfb": "NCAAF", "nhl": "NHL", "cbb": "NCAAB"}
PICK6_STATS = {
    "NBA": {"Points": ("points", G), "Rebounds": ("rebounds", G), "Assists": ("assists", G), "3-Pointers Made": ("threePointersMade", G),
            "Pts + Rebs + Asts": ("points+rebounds+assists", G), "Points + Rebounds": ("points+rebounds", G),
            "Points + Assists": ("points+assists", G), "Assists + Rebounds": ("rebounds+assists", G), "Steals": ("steals", G),
            "1Q Points": ("points", "1q")},
    "NFL": {"Passing Yards": ("passing_yards", G), "Receiving Yards": ("receiving_yards", G), "Rushing Yards": ("rushing_yards", G),
            "Rush + Rec Yards": ("rushing+receiving_yards", G), "Field Goals Made": ("fieldGoals_made", G)},
    "NHL": {"Shots on Goal": ("shots_onGoal", G), "Points": ("goals+assists", G), "Assists": ("assists", G), "Goals": ("goals", G),
            "1P Shots on Goal": ("shots_onGoal", "1p")}}
PICK6_SPORTS = {"NBA": "nba", "NFL": "nfl", "NHL": "nhl"}


def _get(url: str):
    r = requests.get(url, headers=_H, timeout=60)
    r.raise_for_status()
    return r.json()


def _saved(name: str, max_age: float, fetch, shrink):
    """A small JSON kept on disk and refreshed when older than max_age (old copy on failure)."""
    fn = os.path.join(_DIR, name + ".json")
    try:
        if time.time() - os.path.getmtime(fn) < max_age:
            return json.load(open(fn))
    except (OSError, ValueError):
        pass
    try:
        v = shrink(fetch())
        os.makedirs(_DIR, exist_ok=True)
        with open(fn + ".tmp", "w") as f:
            json.dump(v, f)
        os.replace(fn + ".tmp", fn)
        return v
    except Exception as e:  # noqa: BLE001
        log.warning("sleeper %s: %s", name, e)
        try:
            return json.load(open(fn))
        except (OSError, ValueError):
            return {}


def sleeper_names(sport: str) -> dict:
    return _saved(f"players_{sport}", 86400, lambda: _get(f"https://api.sleeper.app/v1/players/{sport}"),
                  lambda d: {k: (p.get("full_name") or " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x))
                             for k, p in d.items() if isinstance(p, dict)})


def sleeper_dates(sport: str, season: str) -> dict:
    return _saved(f"schedule_{sport}", 6 * 3600, lambda: _get(f"https://api.sleeper.app/schedule/{sport}/regular/{season}"),
                  lambda d: {g["game_id"]: g["date"] for g in d if g.get("game_id") and g.get("date")})


def parse_sleeper(lines: list[dict], names: dict, dates: dict) -> list[dict]:
    """Sleeper lines -> pick dicts. names/dates: {sport: {...}}. Pure."""
    out = []
    for x in lines:
        lg = SLEEPER_SPORTS.get(x.get("sport"))
        stat = SLEEPER_STATS.get(lg, {}).get(x.get("wager_type"))
        o = {y.get("outcome"): y for y in x.get("options") or [] if y.get("status") == "active"}
        if not stat or x.get("status") != "active" or x.get("game_status") != "pre_game" or x.get("subject_type") != "player" \
                or not o or set(o) - {"over", "under"} or len({y.get("outcome_value") for y in o.values()}) != 1:
            continue
        name = names.get(x["sport"], {}).get(str(x.get("subject_id")))
        day = dates.get(x["sport"], {}).get(x.get("game_id"))
        line = _f(next(iter(o.values())).get("outcome_value"))
        mult = {k: _f(y.get("payout_multiplier")) for k, y in o.items()}
        if not name or not day or line is None or any(m is None or m <= 1 for m in mult.values()):
            continue
        out.append({"league": lg, "player": name, "norm": norm_name(name), "target": stat, "display_stat": x["wager_type"].replace("_", " "),
                    "line": line, "mult_over": mult["over"] / SLEEPER_STD if "over" in mult else None,
                    "mult_under": mult["under"] / SLEEPER_STD if "under" in mult else None,
                    "start_ts": None, "et_date": day, "updated_ts": (_f(x.get("updated_at")) or 0) / 1000 or None})
    return out


def parse_pick6(league: str, data: dict) -> list[dict]:
    """Pick6 cards -> pick dicts. One per player/stat: the More/Less line, else the card's default
    (More only). Paused, live and promo lines are skipped. Pure."""
    best: dict = {}
    stats = PICK6_STATS.get(league, {})
    for key, c in (data or {}).items():
        if not key.startswith("cards-"):
            continue
        mk, ents, comps = c.get("pickSixMarketById") or {}, c.get("entityInfoByDkId") or {}, c.get("competitionById") or {}
        for card in (c.get("pickCardByPickableId") or {}).values():
            if len(card.get("entities") or []) != 1 or len(card["entities"][0].get("compIds") or []) != 1:
                continue                                  # a combo of players
            e = card["entities"][0]
            name = (ents.get(str(e.get("dkId"))) or {}).get("fullName")
            comp = comps.get(str(e["compIds"][0])) or {}
            start = _iso_ts(comp.get("startTime"))
            if not name or start is None:
                continue
            for m in card.get("activePickableMarkets") or []:
                stat = stats.get((mk.get(str(m.get("pickSixMarketId"))) or {}).get("name"))
                prop = (mk.get(str(m.get("pickSixMarketId"))) or {}).get("propositionNameById")
                if not stat or prop != {"1": "More", "2": "Less"} or m.get("isPaused") or m.get("isLive") or m.get("promoPickTypeId") != 1:
                    continue
                sel = {s.get("statLinePropositionId"): _f(s.get("standingsMultiplier")) for s in m.get("activeSelections") or []}
                line = _f(m.get("targetValue"))
                if line is None or not sel.get(1):
                    continue
                rank = (2 in sel, m.get("pickableMarketId") == card.get("defaultPickableMarketId"))
                k = (norm_name(name), stat, start)
                if rank == (False, False) or (k in best and best[k][0] >= rank):
                    continue
                best[k] = (rank, {"league": league, "player": name, "norm": norm_name(name), "target": stat,
                                  "display_stat": mk[str(m["pickSixMarketId"])]["name"], "line": line, "mult_over": sel.get(1),
                                  "mult_under": sel.get(2), "start_ts": start, "et_date": None, "updated_ts": None})
    return [v[1] for v in best.values()]


def _iso_ts(s) -> float | None:
    try:
        return datetime.fromisoformat(str(s)[:19] + "+00:00").timestamp()
    except ValueError:
        return None


def et_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, _ET).strftime("%Y-%m-%d")


class More:
    """Both boards, refreshed in the background so a slow download never delays the screener."""

    def __init__(self):
        self.picks = {"sleeper": [], "pick6": []}
        self.ts = {"sleeper": 0.0, "pick6": 0.0}
        self.error = {"sleeper": None, "pick6": None}
        self._busy = threading.Lock()
        self.on_pick6 = None              # called with (picks, ts) after each fast Pick6 refresh
        self.on_sleeper = None            # same for Sleeper (2026-12-13)
        self.fast: set = set()            # apps refreshed by their own thread - _run() leaves them alone

    def _start_loop(self, app: str, fn, every: float, cb_attr: str) -> None:
        """Refresh one board every `every` s in its own thread and hand each changed board to the screener."""
        self.fast.add(app)

        def loop():
            last = None
            while True:
                t0 = time.time()
                try:
                    pks = fn()
                    self.picks[app], self.ts[app], self.error[app] = pks, time.time(), None
                    sig = (len(pks), max((p.get("updated_ts") or 0 for p in pks), default=0))
                    cb = getattr(self, cb_attr)
                    if cb and sig != last:
                        last = sig
                        cb(pks, time.time())
                except Exception as e:  # noqa: BLE001 - keep the last board until it's too old
                    self.error[app] = str(e)[:160]
                    log.exception("%s refresh failed", app)
                time.sleep(max(1.0, every - (time.time() - t0)))
        threading.Thread(target=loop, daemon=True, name=f"{app}-fast").start()

    def start_pick6(self) -> None:
        """Pick6 every PICK6_EVERY_S in its own thread (2026-12-08; was every 170 s inside the scan)."""
        self._start_loop("pick6", self._pick6, PICK6_EVERY_S, "on_pick6")

    def start_sleeper(self) -> None:
        """Sleeper every SLEEPER_EVERY_S in its own thread (2026-12-13). It used to refresh only from inside the full
        scan through _run(), which shared one lock with a Pick6 refresh; when that run stalled, Sleeper stopped
        refreshing and its board aged out to 0 picks (seen live: Sleeper sending ~1,100 usable lines, the board 0)."""
        self._start_loop("sleeper", self._sleeper, SLEEPER_EVERY_S, "on_sleeper")

    def _sleeper(self) -> list[dict]:
        lines = _get("https://api.sleeper.app/lines/available")
        self._note_live(lines)
        sports = {x.get("sport") for x in lines} & set(SLEEPER_SPORTS)
        season = {s: next(x.get("season") for x in lines if x.get("sport") == s) for s in sports}
        return parse_sleeper(lines, {s: sleeper_names(s) for s in sports}, {s: sleeper_dates(s, season[s]) for s in sports})

    def _note_live(self, lines: list[dict]) -> None:
        """Does Sleeper's public feed carry in-game lines? (2026-12-13, Michael: "is live sleeper possible") Saves a
        count of lines by game status, at most every 5 minutes, whenever any line isn't pre-game."""
        now = time.time()
        if now - getattr(self, "_live_note_ts", 0) < 300:
            return
        c: dict = {}
        for x in lines:
            k = f"{x.get('sport')}|{x.get('game_status')}|{x.get('status')}"
            c[k] = c.get(k, 0) + 1
        if all("|pre_game|" in k for k in c):
            return
        self._live_note_ts = now
        ex = next((x for x in lines if x.get("game_status") != "pre_game"), {})
        try:
            with open(os.path.join(_DIR, "live_probe.jsonl"), "a") as f:
                f.write(json.dumps({"ts": now, "counts": c, "example": ex}) + "\n")
        except OSError:
            pass

    def _pick6(self) -> list[dict]:
        out = []
        for lg, sp in PICK6_SPORTS.items():
            body = owls_client.get(f"/api/v2/pick6/{sp}", cache_s=max(2, PICK6_EVERY_S - 2), low=True)
            ts = _iso_ts((body.get("meta") or {}).get("cacheTimestamp"))
            if ts is None or time.time() - ts > MAX_AGE_S:
                continue
            out += [{**p, "updated_ts": ts} for p in parse_pick6(lg, body.get("data") or {})]
        return out

    def _run(self, now: float) -> None:
        try:
            for app, fn, every in (("sleeper", self._sleeper, SLEEPER_EVERY_S), ("pick6", self._pick6, PICK6_EVERY_S)):
                if app in self.fast or now - self.ts[app] < every:
                    continue
                try:
                    self.picks[app], self.ts[app], self.error[app] = fn(), time.time(), None
                except Exception as e:  # noqa: BLE001 - keep the last board until it's too old
                    self.error[app] = str(e)[:160]
        finally:
            self._busy.release()

    def get(self, now: float, wait: bool = False) -> dict:
        """{app: picks}, boards older than MAX_AGE_S dropped; starts a refresh when due."""
        if self._busy.acquire(blocking=False):
            t = threading.Thread(target=self._run, args=(now,), daemon=True, name="pickem-more")
            t.start()
            if wait:
                t.join()
        return {a: (p if now - self.ts[a] < MAX_AGE_S else []) for a, p in self.picks.items()}


MORE = More()
