"""
Underdog's own pick'em board, judged against the sharp books - added
2026-11-27 (Michael: "where is the underdog and all the fantasy pick em
platform").

SportsGameOdds lists Underdog's LINES but a flat "+100" for every price, so
it can't tell a normal pick from one Underdog pays less on. Underdog's full
board is public (GET api.underdogfantasy.com/v1/over_under_lines, no login,
~4 MB gzipped) and every option carries its `payout_multiplier`: 1.0 for a
standard pick, e.g. 0.83 for a favourite Underdog discounts, 1.14 for one it
boosts - that number multiplies the entry's payout. So for an n-pick entry
paying M, a pick is worth taking when

    fair chance x payout_multiplier > (1 / M) ** (1 / n)

(the right-hand side is the page's "break-even per pick").

Each Underdog line is matched to the SAME prop in SportsGameOdds - same
league, same player (normalised name), same stat and period (UD_STAT_MAP,
each entry checked 2026-11-27 by matching Underdog's board lines against
SportsGameOdds' own copy of Underdog's lines), and a start time within 3
hours - and priced with ev_screener.pickem_fair(). Anything that doesn't
match exactly is left out, never guessed. Detection only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import unicodedata
from pathlib import Path

import threading
import time

import requests

from . import ev_screener

log = logging.getLogger("arb_bot.pickem_board")

UD_BOARD_URL = "https://api.underdogfantasy.com/v1/over_under_lines"
# Underdog's CDN refreshes the board every 10 s (Cache-Control max-age=10) and
# answers If-None-Match with a free 304, so a 10 s check costs ~nothing when
# nothing changed (measured 2026-11-28). Was 120 s, tied to the screener scan.
POLL_S = float(os.getenv("PICKEM_UD_POLL_S", "10"))
SESSION_FILE = Path(os.path.expanduser("~/.underdog/session.json"))

# Underdog sport_id -> SportsGameOdds leagueID.
UD_LEAGUES = {"NBA": "NBA", "CBB": "NCAAB", "WNBA": "WNBA", "NFL": "NFL", "CFB": "NCAAF", "NHL": "NHL", "MLB": "MLB"}
_BASKETBALL = {
    "points": ("points", "game"), "rebounds": ("rebounds", "game"), "assists": ("assists", "game"),
    "steals": ("steals", "game"), "blocks": ("blocks", "game"), "turnovers": ("turnovers", "game"),
    "three_points_made": ("threePointersMade", "game"), "pts_rebs_asts": ("points+rebounds+assists", "game"),
    "pts_rebs": ("points+rebounds", "game"), "pts_asts": ("points+assists", "game"),
    "rebs_asts": ("rebounds+assists", "game"), "blks_stls": ("blocks+steals", "game"),
    "period_1_points": ("points", "1q"), "period_1_rebounds": ("rebounds", "1q"), "period_1_assists": ("assists", "1q"),
    "period_1_2_points": ("points", "1h"), "period_1_2_pts_rebs_asts": ("points+rebounds+assists", "1h"),
    # 2026-12-07: priced from one-sided book prices (bot/owls_books.py)
    "double_doubles": ("doubleDouble", "game"), "triple_doubles": ("tripleDouble", "game"),
}
_FOOTBALL = {
    "receiving_yds": ("receiving_yards", "game"), "receiving_rec": ("receiving_receptions", "game"),
    "receiving_long": ("receiving_longestReception", "game"), "rushing_yds": ("rushing_yards", "game"),
    "rushing_att": ("rushing_attempts", "game"), "rushing_long": ("rushing_longestRush", "game"),
    "rush_rec_yds": ("rushing+receiving_yards", "game"), "passing_yds": ("passing_yards", "game"),
    "passing_tds": ("passing_touchdowns", "game"), "passing_att": ("passing_attempts", "game"),
    "passing_comps": ("passing_completions", "game"), "passing_ints": ("passing_interceptions", "game"),
    "passing_long": ("passing_longestCompletion", "game"), "passing_and_rushing_yds": ("passing+rushing_yards", "game"),
    "tackles_and_assists": ("defense_combinedTackles", "game"), "sacks": ("defense_sacks", "game"),
    "defensive_ints": ("defense_interceptions", "game"), "field_goals_made": ("fieldGoals_made", "game"),
    "extra_points_made": ("extraPoints_kicksMade", "game"), "kicking_points": ("kicking_totalPoints", "game"),
    "period_1_2_receiving_yds": ("receiving_yards", "1h"), "period_1_2_receiving_rec": ("receiving_receptions", "1h"),
    "period_1_2_rushing_yds": ("rushing_yards", "1h"), "period_1_2_passing_yds": ("passing_yards", "1h"),
    "period_1_2_passing_tds": ("passing_touchdowns", "1h"),
    "period_1_receiving_yds": ("receiving_yards", "1q"), "period_1_receiving_rec": ("receiving_receptions", "1q"),
    "period_1_rushing_yds": ("rushing_yards", "1q"), "period_1_passing_yds": ("passing_yards", "1q"),
    "period_1_passing_tds": ("passing_touchdowns", "1q"),
    # 2026-12-07: anytime TD (rushing + receiving, = the books' "touchdowns"), by period too; solo tackles
    "rush_rec_tds": ("touchdowns", "game"), "period_1_2_rush_rec_tds": ("touchdowns", "1h"),
    "period_1_rush_rec_tds": ("touchdowns", "1q"), "tackles": ("defense_soloTackles", "game"),
}
UD_STAT_MAP = {
    "NBA": _BASKETBALL, "NCAAB": _BASKETBALL, "WNBA": _BASKETBALL,
    "NFL": {**_FOOTBALL, "assists": ("defense_assistedTackles", "game")}, "NCAAF": _FOOTBALL,
    "NHL": {"points": ("goals+assists", "game"), "assists": ("assists", "game"), "goals": ("goals", "game"),
            "shots": ("shots_onGoal", "game"), "saves": ("goalie_saves", "game"), "blocked_shots": ("blocks", "game"),
            "power_play_points": ("powerPlay_goals+assists", "game"), "goals_against": ("goalie_goalsAgainst", "game"),
            "period_1_shots": ("shots_onGoal", "1p"), "period_1_saves": ("goalie_saves", "1p"),
            "period_1_goals_against": ("goalie_goalsAgainst", "1p")},
    "MLB": {"strikeouts": ("pitching_strikeouts", "game"), "total_bases": ("batting_totalBases", "game"),
            "hits": ("batting_hits", "game"), "home_runs": ("batting_homeRuns", "game"),
            "hits_runs_rbis": ("batting_hits+runs+rbi", "game")},
}
MATCH_WINDOW_S = 3 * 3600


def norm_name(n: str) -> str:
    n = unicodedata.normalize("NFKD", n or "").encode("ascii", "ignore").decode().lower()
    n = re.sub(r"\b(jr|sr|ii|iii|iv|v)\b\.?", "", n)
    return re.sub(r"[^a-z]", "", n)


# Michael's account (California). Without it the board is the generic Pick'em one (fixed payouts, x0.95 / x1.04) - not
# what his app shows. With it each pick has its own decimal price (Underdog Predictions: x1.90 / x1.86) and an
# entry pays those prices multiplied together. Checked 2026-12-01 against his app (Scottie Barnes points 24.5).
PRODUCT_EXPERIENCE_ID = "b34dfd93-d0e8-4da3-8bf4-45c15c548dec"
# Each pick is counted at exactly the price his app shows. One test entry paid a little less than the prices
# multiplied (x1.89 + x2.01 -> x3.64, not x3.80) - a single example, not built in (Michael, 2026-12-01: "yes" to showing
# exact prices and saying so on the page instead). The app's own entry payout is the final word.
PICKEM_PICK = 3.5 ** 0.5    # one standard pick of a 2-pick entry paying 3.5x, as a per-pick price (x1.871)
# Each pick's "multiplier" is then its own price (x1.90) and an entry pays them multiplied: break-even per pick 1.0
# (bot/pick_test.py ENTRY, entry.js PAY, screener.html PK_BE). See the end of parse_board for lines without one.


def _params() -> dict:
    """Underdog serves lines per state; use the state saved by
    bot/underdog_login.py when there is one (no login token is sent)."""
    params = {"product": "fantasy", "product_experience_id": PRODUCT_EXPERIENCE_ID}
    try:
        params.update(json.loads(SESSION_FILE.read_text()).get("params") or {})
    except Exception:  # noqa: BLE001 - defaults are fine
        pass
    return params


_SESSION = requests.Session()
_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json", "Accept-Encoding": "gzip"}


def std_params() -> dict:
    """The standard Pick'em board most states get (no account): fixed payouts on every line."""
    return {"product": "fantasy"}


def fetch_board(etag: str | None = None, params=None):
    """The board JSON, or None when it hasn't changed since `etag` (HTTP 304).
    Returns (board_or_None, new_etag)."""
    h = dict(_HEADERS)
    if etag:
        h["If-None-Match"] = etag
    r = _SESSION.get(UD_BOARD_URL, params=(params or _params)(), timeout=60, headers=h)
    if r.status_code == 304:
        return None, etag
    r.raise_for_status()
    return r.json(), r.headers.get("etag")


def _f(x) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_board(board: dict) -> list[dict]:
    """One dict per Underdog line: player, stat, line, each side's payout
    multiplier. Pure."""
    apps = {a["id"]: a for a in board.get("appearances") or []}
    players = {p["id"]: p for p in board.get("players") or []}
    games = {g["id"]: g for g in (board.get("games") or []) + (board.get("solo_games") or [])}
    out = []
    for ln in board.get("over_under_lines") or []:
        if ln.get("status") not in (None, "active") or ln.get("live_event"):
            continue
        st = ((ln.get("over_under") or {}).get("appearance_stat")) or {}
        a = apps.get(st.get("appearance_id"))
        p = players.get(a.get("player_id")) if a else None
        if not p:
            continue
        g = games.get(st.get("match_id") or a.get("match_id")) or {}
        mult, dec = {}, {}
        for o in ln.get("options") or []:
            if o.get("status") in (None, "active") and o.get("choice") in ("higher", "lower"):
                pred = _f(((o.get("odds") or {}).get("prediction") or {}).get("decimal"))
                mult[o["choice"]] = pred or _f(o.get("payout_multiplier"))
                if pred:
                    dec[o["choice"]] = pred
        value = _f(ln.get("stat_value"))
        if value is None or not mult:
            continue
        name = " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x)
        out.append({"line_id": ln.get("id"), "sport": p.get("sport_id"), "player": name, "norm": norm_name(name),
                    "stat": st.get("stat"), "display_stat": st.get("display_stat"), "line": value,
                    "mult_over": mult.get("higher"), "mult_under": mult.get("lower"),
                    "dec_over": dec.get("higher"), "dec_under": dec.get("lower"),
                    "start_ts": ev_screener._parse_ts(g.get("scheduled_at")), "game": g.get("full_team_names_title") or g.get("title"),
                    "updated_ts": max((ev_screener._parse_ts(o.get("updated_at")) or 0 for o in ln.get("options") or []), default=0) or None})
    # How Underdog pays (2026-12-02, Michael, checked in his app): a SINGLE pick pays its own price (x1.90); any entry of
    # 2+ picks pays the standard Pick'em payout (3.5x for 2) times each pick's standard multiplier - Klavzar + Eberle =
    # x3.5, Eberle + Ace Bailey (standard x1.05) = x3.64. So: the standard board (no account) = entries, every line
    # priced as one pick of a 2-pick 3.5x entry (multiplier x 1.871); his account's own prices = single picks.
    for r in out:
        r["ud_kind"] = "price" if (r["dec_over"] or r["dec_under"]) else "pickem"
        if r["ud_kind"] == "pickem":
            for k in ("mult_over", "mult_under"):
                r[k] = r[k] * PICKEM_PICK if r[k] else r[k]
    return out


def index_events(events: list[dict]) -> dict:
    """(league, normalised player, stat, period) -> [(event, odd_id, over, under)]."""
    idx: dict = {}
    for ev in events:
        league = ev.get("leagueID") or ""
        for odd_id, entry, under, stat, period, entity in ev_screener._ou_pairs(ev):
            if entity in ("home", "away", "all", ""):
                continue
            key = (league, norm_name(ev_screener._player_name(ev, entity)), stat, period)
            idx.setdefault(key, []).append((ev, odd_id, entry, under))
    return idx


# boards that publish each pick's own payout multiplier (everything else: payout unknown)
REAL_SOURCES = {"underdog_board", "underdog_std_board", "sleeper_board", "pick6_board"}
# Two Underdog boards (2026-12-02, Michael: "make sure it matches my underdog and also other people's"):
#   underdog      = his account's board (California): own-price lines + standard Pick'em lines
#   underdog_std  = the standard Pick'em board most states get (public, no account): fixed payouts only
UD_APPS = {"underdog": ("Underdog single pick", "underdog_board"), "underdog_std": ("Underdog entry (2+ picks)", "underdog_std_board")}


def underdog_rows(picks: list[dict], idx: dict, now: float | None = None, app: str = "underdog") -> list[dict]:
    """Underdog board lines that match a SportsGameOdds prop, with the fair
    chance at Underdog's line. Pure."""
    norm = []
    for pk in picks:
        league = UD_LEAGUES.get(pk["sport"])
        target = UD_STAT_MAP.get(league, {}).get(pk["stat"])
        if target:     # line_shift uses Underdog's stat names
            norm.append({**pk, "league": league, "target": target, "ls_stat": pk["stat"]})
    if app == "underdog":                     # his account: only the lines with their own price (single picks)
        norm = [pk for pk in norm if pk.get("ud_kind") == "price"]
    return match_rows(norm, idx, app, *UD_APPS[app])


def match_rows(picks: list[dict], idx: dict, app: str, app_name: str, source: str) -> list[dict]:
    """Any board's picks ({league, norm, target (stat, period), line, mult_over, mult_under, start_ts or
    et_date (the game's US date), ...}) matched to the screener's props. Pure."""
    from .pickem_more import et_date

    def same_game(ev, pk):
        s = ev_screener._event_info(ev)["start_ts"]
        if not s:
            return False
        if pk.get("start_ts"):
            return abs(s - pk["start_ts"]) <= MATCH_WINDOW_S
        return bool(pk.get("et_date")) and et_date(s) == pk["et_date"]

    out = []
    for pk in picks:
        league, target = pk["league"], pk["target"]
        cands = [c for c in idx.get((league, pk["norm"], *target), []) if same_game(c[0], pk)]
        if len(cands) != 1:          # none, or two games in the window: never guess
            continue
        ev, odd_id, entry, under = cands[0]
        info = ev_screener._event_info(ev)
        if info.pop("over"):
            continue
        ls_stat = pk.get("ls_stat") or ev_screener.PICKEM_STATS.get(ev_screener._SPORT_OF.get(league, ""), {}).get(target[0])
        ls_stat = ls_stat if target[1] == "game" else None
        fair = ev_screener.pickem_fair(entry, under, pk["line"], ls_stat, True, league=ev.get("leagueID") or league or "",
                                       is_qb=odd_id.split("-")[1] in ev_screener.passers(ev))
        if fair["p_over"] is None and fair["p_over_best"] is None:
            continue
        market, _ = ev_screener.describe(ev, odd_id, entry, pk["line"])
        upd = pk["updated_ts"]
        out.append({**info, **fair,
                    "key": f"{info['event_id']}|{odd_id[:-5]}|{app}", "prop_key": f"{info['event_id']}|{odd_id[:-5]}",
                    "odd_id": odd_id, "bet_type": "ou", "market": market, "player": pk["player"],
                    "stat": pk.get("display_stat") or pk.get("stat") or target[0], "period": ev_screener.PERIODS.get(target[1], target[1].upper()),
                    "book": app, "book_name": app_name, "line": pk["line"],
                    "has_over": pk["mult_over"] is not None, "has_under": pk["mult_under"] is not None,
                    "mult_over": pk["mult_over"], "mult_under": pk["mult_under"], "source": source,
                    "dec_over": pk.get("dec_over"), "dec_under": pk.get("dec_under"), "ud_kind": pk.get("ud_kind"),
                    "apps": {app: pk["line"]}, "updated_ts": upd, "stale": False,
                    "deeplink": None, "event_link": None})
    return out


class Board:
    """Underdog's board. With start(), a background thread checks it every
    POLL_S seconds (cheap 304 when unchanged) and calls `on_change` with the
    new picks; without it, get() refreshes lazily as before."""

    def __init__(self, params=None, app: str = "underdog"):
        self.params, self.app = params, app
        self.picks: list[dict] = []
        self.ts = 0.0               # last check (changed or not)
        self.changed_ts = 0.0       # last time the board actually changed
        self.version = 0
        self.error: str | None = None
        self.ok_ts = 0.0            # last time Underdog answered (changed or 304)
        self._etag: str | None = None
        self._thread = None
        self.on_change = None

    def refresh(self, now: float) -> bool:
        """One check. True when the board changed."""
        try:
            board, self._etag = fetch_board(self._etag, self.params)
            self.error = None
            self.ok_ts = now
            if board is not None:
                self.picks = parse_board(board)
                self.version += 1
                self.changed_ts = now
                return True
        except Exception as e:  # noqa: BLE001 - keep the last good board
            self.error = str(e)[:200]
            self._etag = None
            log.warning("Underdog board fetch failed: %s", self.error)
        finally:
            self.ts = now
        return False

    def get(self, now: float) -> list[dict]:
        if self._thread is None and now - self.ts >= POLL_S:
            self.refresh(now)
        return self.picks

    def start(self) -> None:
        if self._thread is not None:
            return

        def loop():
            while True:
                t0 = time.time()
                if self.refresh(t0) and self.on_change:
                    try:
                        self.on_change(self.picks, t0)
                    except Exception:  # noqa: BLE001
                        log.exception("Underdog board update failed")
                time.sleep(max(1.0, POLL_S - (time.time() - t0)))

        self._thread = threading.Thread(target=loop, daemon=True, name=f"underdog-board-{self.app}")
        self._thread.start()


BOARD = Board()
BOARD_STD = Board(std_params, "underdog_std")
