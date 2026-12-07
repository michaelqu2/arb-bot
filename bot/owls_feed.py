"""Owls Insight -> the event format the screener reads (2026-11-29, Michael: "switch to owls").

Everything downstream (bot/ev_screener.py, screener_sim, kalshi_map, ev_wide) reads
SportsGameOdds-shaped events: {eventID, leagueID, status{startsAt, live, started},
teams{home/away{names{long}}}, odds{oddID: {byBookmaker{book: {odds, available,
lastUpdatedAt, spread/overUnder}}}}}. This builds the same shape from Owls so none of
that code changes.

Stage 1 (this file): full-game moneyline / spread / total from Owls' merged board
(GET /api/v1/{sport}/odds - Pinnacle, Circa, FanDuel, DraftKings, Caesars, BetMGM, Novig,
Hard Rock, Bovada ... checked against live responses 2026-11-29), plus Kalshi prices read
straight from Kalshi (the kalshi_map listing's asks - no Owls requests). Props, periods,
BetOnline / Bookmaker (separate per-book formats) and scores come later.

Matching is strict: a book's outcome is used only when its name is exactly the game's
home or away team (or Over/Under); anything else is skipped, never guessed.
"""
from __future__ import annotations

import copy
import logging
import os
import threading
import time
from collections import Counter
from datetime import datetime, timezone

from . import owls_client

log = logging.getLogger("arb_bot.owls_feed")

# screener leagueID -> Owls sport
SPORTS = {"NFL": "nfl", "NCAAF": "ncaaf", "NBA": "nba", "NCAAB": "ncaab", "NHL": "nhl", "MLB": "mlb",
          "WNBA": "wnba", "ATP": "tennis", "WTA": "tennis",
          "EPL": "soccer", "LA_LIGA": "soccer", "IT_SERIE_A": "soccer", "BUNDESLIGA": "soccer", "FR_LIGUE_1": "soccer"}
TENNIS = {"ATP", "WTA"}
# Owls' soccer board mixes every competition; only these exact league labels are used (domestic
# leagues: no extra time, so the full game is 90 minutes + stoppage on every book and on Kalshi).
SOCCER = {"EPL": {"England - Premier League"}, "LA_LIGA": {"Spain - La Liga"}, "IT_SERIE_A": {"Italy - Serie A"},
          "BUNDESLIGA": {"Germany - Bundesliga"}, "FR_LIGUE_1": {"France - Ligue 1"}}


def tour_of(league_name) -> str | None:
    """Owls' tennis tournament label -> "ATP" / "WTA", or None (ITF, UTR, exhibitions, unlabelled).
    Challengers are the men's tour (Kalshi lists them with ATP). Pure."""
    s = (league_name or "").strip().lower()
    if not s or s.startswith(("itf", "utr")):
        return None
    if s.startswith("wta") or " wta" in s:
        return "WTA"
    if s.startswith("atp") or "challenger" in s:
        return "ATP"
    return None
# Owls book key -> the key the rest of the code uses (bot/ev_screener.BOOK_NAMES)
BOOKS = {"pinnacle": "pinnacle", "circa": "circa", "betonline": "betonline", "bookmaker": "bookmakereu",
         "fanduel": "fanduel", "draftkings": "draftkings", "betmgm": "betmgm", "caesars": "caesars",
         "bet365": "bet365", "novig": "novig", "hardrock": "hardrockbet", "bovada": "bovada",
         "1xbet": "1xbet", "south_point": "southpoint", "westgate": "superbook", "wynn": "wynnbet",
         "stations": "stationcasinos", "betr": "betrsportsbook", "fanatics": "fanatics",
         "betrivers": "betrivers", "lowvig": "lowvig", "fliff": "fliff"}
# Nevada books whose board prices for games IN PROGRESS are their pre-game prices with a
# fresh timestamp (checked 2026-11-29: Kings +315 at Circa/South Point/Wynn/Station in the
# 4th quarter while FanDuel had +10000). Left out of live games entirely.
NO_LIVE_BOOKS = {"circa", "southpoint", "wynnbet", "stationcasinos", "superbook"}
PINNACLE_PROPS = os.getenv("OWLS_PINNACLE_PROPS", "1") != "0"   # stage 2: Pinnacle's player props
MIN_REFETCH_S = 55          # one board read per league per screener poll at most
LIVE_REFETCH_S = float(os.getenv("OWLS_LIVE_REFETCH_S", "12"))   # a board with games in progress
EMPTY_RECHECK_S = 1800      # an empty league (off-season) is re-read every 30 min only
_cache: dict = {}           # league -> (ts, events)
_lock = threading.Lock()


def _iso(s) -> str | None:
    return s if isinstance(s, str) and s else None


def _ts(s) -> float | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _am(x) -> str | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if -100 < v < 100:
        return None
    return f"{v:+.0f}" if v == int(v) else f"{v:+.2f}"


def _event_key(league: str, e: dict) -> str:
    return e.get("eventId") or f"{league.lower()}:{e.get('away_team')}@{e.get('home_team')}-{(e.get('commence_time') or '')[:10]}"


def build_events(league: str, board: dict, now: float | None = None) -> list[dict]:
    """Owls merged board {book: [events]} -> screener events. Pure."""
    now = time.time() if now is None else now
    groups: dict = {}
    for okey, evs in (board or {}).items():
        book = BOOKS.get(okey)
        if not book or not isinstance(evs, list):
            continue
        for e in evs:
            if not e.get("home_team") or not e.get("away_team"):
                continue
            g = groups.setdefault(_event_key(league, e), {"rows": [], "home": e["home_team"], "away": e["away_team"]})
            if (e["home_team"], e["away_team"]) != (g["home"], g["away"]):
                continue                      # same id, different teams: never merge
            g["rows"].append((book, e))
    out = []
    for eid, g in groups.items():
        home, away = g["home"], g["away"]
        if league in TENNIS:
            tours = {tour_of(e.get("league")) for b, e in g["rows"] if e.get("league")}
            if tours != {league}:
                continue              # another tour, mixed labels, or no label at all: never guessed
        if league in SOCCER:
            labels = {e.get("league") for b, e in g["rows"] if e.get("league")}
            if not labels or not labels <= SOCCER[league]:
                continue
        starts = Counter(e.get("commence_time") for b, e in g["rows"] if e.get("commence_time"))
        pin = next((e.get("commence_time") for b, e in g["rows"] if b == "pinnacle" and e.get("commence_time")), None)
        start = pin or (starts.most_common(1)[0][0] if starts else None)
        live = any(e.get("status") == "live" for b, e in g["rows"])
        ev = {"eventID": eid, "leagueID": league, "source": "owls",
              "status": {"startsAt": start, "live": live, "started": live or bool(_ts(start) and _ts(start) < now),
                         "ended": False, "cancelled": False},
              "teams": {"home": {"names": {"long": home}}, "away": {"names": {"long": away}}},
              "links": {"bookmakers": {}}, "odds": {}}
        odds = ev["odds"]
        latest: dict = {}
        for book, e in g["rows"]:          # a book listed twice for one game: keep its newest copy
            t = max([_ts(b.get("last_update")) or 0 for b in e.get("bookmakers") or []] or [0])
            if book not in latest or t > latest[book][0]:
                latest[book] = (t, e)
        for book, (_, e) in latest.items():
            if live and book in NO_LIVE_BOOKS:
                continue
            for bk in e.get("bookmakers") or []:
                if bk.get("event_link"):
                    ev["links"]["bookmakers"][book] = bk["event_link"]
                for m in bk.get("markets") or []:
                    if league in TENNIS and m.get("key") != "h2h":
                        continue      # tennis spreads/totals can be games or sets: moneyline only
                    if league in SOCCER and m.get("key") == "h2h":
                        continue      # soccer moneyline is 3-way (draw)
                    _add_market(odds, book, m, home, away, m.get("last_update") or bk.get("last_update"),
                                soccer=league in SOCCER)
        if odds:
            out.append(ev)
    set_reference_lines(out)
    return out


def _add_market(odds: dict, book: str, m: dict, home: str, away: str, updated, soccer: bool = False) -> None:
    key, outs = m.get("key"), m.get("outcomes") or []
    if key not in ("h2h", "spreads", "totals", "btts") or len(outs) != 2 or (key == "btts" and not soccer):
        return
    rows, links = [], {}
    for o in outs:
        am = _am(o.get("price"))
        if am is None:
            return
        name = o.get("name")
        if soccer and o.get("point") is not None and (float(o["point"]) * 2) != int(float(o["point"]) * 2):
            return                    # quarter-goal Asian line (half win / half loss): not graded here
        if key == "btts":
            side = {"Yes": "yes", "No": "no"}.get(name)
            if not side:
                return
            rows.append((f"bothTeamsScored-all-game-yn-{side}", am, {}))
        elif key == "totals":
            side = {"Over": "over", "Under": "under"}.get(name)
            if not side or o.get("point") is None:
                return
            rows.append((f"points-all-game-ou-{side}", am, {"overUnder": float(o["point"])}))
        else:
            side = "home" if name == home else "away" if name == away else None
            if not side:
                return                                   # outcome isn't exactly one of the two teams
            if key == "h2h":
                rows.append((f"points-{side}-game-ml-{side}", am, {}))
            else:
                if o.get("point") is None:
                    return
                rows.append((f"points-{side}-game-sp-{side}", am, {"spread": float(o["point"])}))
        if isinstance(o.get("deepLink"), str) and o["deepLink"].startswith("http"):
            links[rows[-1][0]] = o["deepLink"]              # the book's own bet-slip link for this side
    if len({r[0] for r in rows}) != 2:
        return                                           # both outcomes named the same side
    lim = next((x.get("amount") for x in m.get("limits") or [] if x.get("type") == "maxRiskStake"), None)
    for odd_id, am, extra in rows:
        parts = odd_id.split("-")
        entry = odds.setdefault(odd_id, {"oddID": odd_id, "statID": parts[0], "statEntityID": parts[1],
                                         "periodID": parts[2], "betTypeID": parts[3], "sideID": parts[4],
                                         "byBookmaker": {}})
        entry["byBookmaker"][book] = {"odds": am, "available": True, "lastUpdatedAt": _iso(updated), **extra,
                                      **({"limit": lim} if lim else {}),
                                      **({"deeplink": links[odd_id]} if odd_id in links else {})}


def live_refetch_s() -> float:
    """How often a board with games in progress is re-read: every 12 s while the request budget
    allows (2026-11-30: at 55 s every 5-30 s reading after a live bet repeated the same saved
    prices), stretched so live boards use at most half of it - back to ~55 s on a small budget."""
    sports = {SPORTS[lg] for lg, (_, evs) in list(_cache.items()) if any(e["status"]["live"] for e in evs or [])}
    need = 60 * max(1, len(sports)) / max(0.5, 0.5 * owls_client.allowed_per_minute())
    return min(MIN_REFETCH_S, max(LIVE_REFETCH_S, need))


def fetch_league(league: str, now: float | None = None, live_only: bool = False) -> list[dict]:
    """Screener events for one league, with Owls' real-time Pinnacle prices on top whenever that
    feed is up (bot/owls_realtime.py)."""
    from . import owls_realtime, sgo_sharp
    # every book price from SportsGameOdds while Owls' real-time feed is down (bot/sgo_sharp.py)
    evs = _fetch_board(league, now, live_only)
    return owls_realtime.overlay(league, sgo_sharp.overlay(league, evs, now), now)


def _copy(evs: list[dict], live_only: bool) -> list[dict]:
    """live_only: just the games in play or past their start (cheap enough for the fast loop)."""
    if live_only:
        t = time.time()
        evs = [e for e in evs if e["status"]["live"] or e["status"].get("started") or (_ts(e["status"].get("startsAt")) or 9e18) < t]
    return copy.deepcopy(evs)


def _fetch_board(league: str, now: float | None = None, live_only: bool = False) -> list[dict]:
    """The normal board (cached; [] for leagues Owls isn't wired for yet)."""
    from . import sgo_sharp
    now = time.time() if now is None else now
    sport = SPORTS.get(league)
    if not sport:
        return []
    with _lock:
        ts, cached = _cache.get(league, (0.0, None))
        live = any(e["status"]["live"] for e in cached or [])
        # its prices aren't used while SportsGameOdds supplies them: only the game list / live status
        refetch = (30 if sgo_sharp.ON else live_refetch_s()) if live else MIN_REFETCH_S
        fresh = refetch if cached else EMPTY_RECHECK_S
        if cached is not None and now - ts < fresh:
            return _copy(cached, live_only)      # callers add prices in place; the cache stays clean
    try:
        board = owls_client.get(f"/api/v1/{sport}/odds", cache_s=refetch).get("data") or {}
    except RuntimeError as e:          # budget / key: keep the last good board rather than going blank
        if cached is not None:
            log.info("owls %s: %s - using the last board (%.0fs old)", league, e, now - ts)
            return _copy(cached, live_only)
        raise
    evs = build_events(league, board, now)
    if evs and PINNACLE_PROPS:
        from . import owls_pinnacle
        try:
            data, as_of = owls_pinnacle.fetch(league, now)
            n = owls_pinnacle.add_props(league, evs, data, as_of)
            g = owls_pinnacle.add_games(league, evs, data, as_of)
            log.debug("owls %s: %d Pinnacle props, %d Pinnacle game lines", league, n, g)
        except Exception as e:  # noqa: BLE001 - props never stop the game lines
            log.warning("owls %s: Pinnacle props failed: %s", league, e)
    if evs and not sgo_sharp.ON:
        from . import owls_books
        log.debug("owls %s extra books: %s", league, owls_books.add_all(league, evs, now))
    set_reference_lines(evs)
    with _lock:
        _cache[league] = (now, evs)
    return _copy(evs, live_only)


SHARP = ("pinnacle", "circa", "betonline", "bookmakereu")


def set_reference_lines(events: list[dict]) -> None:
    """Each line's reference number (bookSpread / bookOverUnder - what bot/sharp_ingest.py
    builds its consensus at, and the screener's fallback): the most common number among the
    sharp books, else among all books. In place. Pure."""
    for ev in events:
        for entry in (ev.get("odds") or {}).values():
            bb = entry.get("byBookmaker") or {}
            for fld, ref in (("spread", "bookSpread"), ("overUnder", "bookOverUnder")):
                sharp = Counter(b[fld] for k, b in bb.items() if k in SHARP and b.get(fld) is not None)
                every = Counter(b[fld] for b in bb.values() if b.get(fld) is not None)
                pick = (sharp or every).most_common(1)
                if pick:
                    entry[ref] = pick[0][0]


def add_kalshi(events: list[dict], now: float | None = None) -> int:
    """Kalshi prices straight from Kalshi for every line bot/kalshi_map.py can match: the
    listing's current yes/no ask, as the raw "kalshi_bot" price (the screener charges the
    fee). A Kalshi line ladder has many rungs per bet; the rung kept is the one at a sharp
    book's line (Pinnacle first), since only same-line prices are ever compared.
    In place; returns prices added."""
    from . import kalshi_map
    from .ev_screener import price_to_american
    now = time.time() if now is None else now
    try:
        quotes = kalshi_map.KMAP.quotes(events, now)
    except Exception:  # noqa: BLE001
        log.exception("kalshi map failed")
        return 0
    by_ticker = {m.get("ticker"): m for lg in kalshi_map.KMAP.markets.values() for ms in lg.values() for m in ms}
    by_id = {e.get("eventID"): e for e in events}
    fmt = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")  # noqa: E731
    listing_upd = fmt(kalshi_map.KMAP.ts or now)
    from . import kalshi_live_books
    try:                                  # stream every matched market (the arb bots' Kalshi feed)
        starts = {i: _ts((e.get("status") or {}).get("startsAt")) or 0.0 for i, e in by_id.items()}
        want = {q["ref"]: starts[q["event_id"]] for q in quotes if q["event_id"] in by_id}
        kalshi_live_books.LIVE.want(want, now, want)      # over the stream's limit, the latest games are left out
    except Exception:  # noqa: BLE001
        log.exception("kalshi live books failed")
    cands: dict = {}
    for q in quotes:
        e, m = by_id.get(q["event_id"]), by_ticker.get(q["ref"])
        entry = (e or {}).get("odds", {}).get(q["odd_id"])
        if not e or not entry:
            continue
        lad = kalshi_live_books.LIVE.ladders(q["ref"])
        live = lad is not None
        if live:                          # live book: current right now
            lv = lad.get(q["side"]) or []
            ask, upd = (lv[0][0] if lv else None), fmt(now)
        elif m:                           # REST listing (up to ~2 min old)
            try:
                ask, upd = float(m.get(f"{q['side']}_ask_dollars")), listing_upd
            except (TypeError, ValueError):
                continue
        else:
            continue
        if ask is None or not 0.01 < ask < 0.99:
            continue
        cands.setdefault((q["event_id"], q["odd_id"]), []).append((q["line"], ask, q["ref"], upd, live))
    n = 0
    for (eid, odd_id), rows in cands.items():
        entry = by_id[eid]["odds"][odd_id]
        bb = entry["byBookmaker"]
        fld = "spread" if "-sp-" in odd_id else "overUnder" if "-ou-" in odd_id else None
        if fld:
            want = [b.get(fld) for k, b in bb.items() if k in ("pinnacle", "circa", "betonline", "bookmakereu")]
            want = [w for w in want if w is not None] or [entry.get("bookSpread" if fld == "spread" else "bookOverUnder")]
            want = [w for w in want if w is not None]      # no sharp line and no reference line: no rung (was a crash)
            pick = next((r for w in want for r in rows if r[0] is not None and abs(r[0] - float(w)) < 1e-9), None)
        else:
            pick = rows[0] if len(rows) == 1 else None
        if not pick or "kalshi_bot" in bb:
            continue
        bb["kalshi_bot"] = {"odds": f"{price_to_american(pick[1]):+.2f}", "available": True, "lastUpdatedAt": pick[3],
                            "feedCopy": True, "kalshiTicker": pick[2], **({"liveBook": True} if pick[4] else {}),
                            **({fld: pick[0]} if fld else {})}
        n += 1
    return n


def key_status() -> dict:
    st = owls_client.status()
    return {"ok": st["key"], "reason": None if st["key"] else "OWLS_API_KEY missing in .env", "source": "owls",
            "tier": None, "remaining_month": st["remaining_month"], "allowed_per_minute": st["allowed_per_minute"]}


# --- finished games, for grading (screener_sim.settle) ------------------------------
# GET /api/v1/history/games?sport=&startDate=&endDate= returns archived games with
# homeScore/awayScore and periodScores (Q1..Q4 / periods), keyed by the same eventId as
# the odds board (checked 2026-11-29). Archived ~2 h after the start. The 2nd half and 4th
# quarter are not graded here (whether overtime counts is unconfirmed) - those stay open
# and end up "unresolvable", never guessed.
_PERIOD_SUM = {"1q": ("Q1",), "2q": ("Q2",), "3q": ("Q3",), "1h": ("Q1", "Q2"),
               "1p": ("1", "P1"), "2p": ("2", "P2"), "3p": ("3", "P3")}


def is_owls_id(event_id: str) -> bool:
    return bool(event_id) and ":" in event_id and "@" in event_id and event_id.rsplit("-", 1)[-1].isdigit()


def scored_event(g: dict) -> dict | None:
    """One archived game -> a gradeable event (finalized, odds[oddID].score). Pure."""
    h, a = g.get("homeScore"), g.get("awayScore")
    if h is None or a is None:
        return None
    per = {"game": (float(h), float(a))}
    ps = {str(p.get("period")): p for p in g.get("periodScores") or []}
    for code, labels in _PERIOD_SUM.items():
        got = [ps[x] for lbl in labels for x in (lbl,) if x in ps]
        if len(got) == len(labels) and all(p.get("home") is not None and p.get("away") is not None for p in got):
            per[code] = (float(sum(p["home"] for p in got)), float(sum(p["away"] for p in got)))
    odds = {}
    for code, (hs, as_) in per.items():
        for side, own in (("home", hs), ("away", as_)):
            for bt in ("ml", "sp"):
                odds[f"points-{side}-{code}-{bt}-{side}"] = {"score": own}
            for ou in ("over", "under"):
                odds[f"points-{side}-{code}-ou-{ou}"] = {"score": own}       # team total
        for ou in ("over", "under"):
            odds[f"points-all-{code}-ou-{ou}"] = {"score": hs + as_}
    return {"eventID": g.get("eventId"), "status": {"finalized": True, "ended": True}, "odds": odds,
            "teams": {"home": {"names": {"long": g.get("homeTeam")}}, "away": {"names": {"long": g.get("awayTeam")}}}}


# Owls' graded player stats (GET /api/v1/{sport}/props/results?game_id=, same game ids as the
# board; checked 2026-11-30 on real NBA/NFL games) -> the statIDs the screener uses. A sum is a
# tuple. Only entries with status "ok" are used: a player who didn't play gets no stat, so the bet
# voids (as the books settle it). NHL / college names unconfirmed - unmapped ones stay ungraded.
_BB_RES = {"points": "points", "rebounds": "rebounds", "assists": "assists", "steals": "steals",
           "blocks": "blocks", "turnovers": "turnovers", "threes_made": "threePointersMade",
           "pts_rebs_asts": "points+rebounds+assists", "pts_rebs": "points+rebounds",
           "pts_asts": "points+assists", "rebs_asts": "rebounds+assists",
           "double_double": "doubleDouble", "triple_double": "tripleDouble"}
_FB_RES = {"passing_yards": "passing_yards", "rushing_yards": "rushing_yards", "receiving_yards": "receiving_yards",
           "receptions": "receiving_receptions", "pass_attempts": "passing_attempts",
           "pass_completions": "passing_completions", "passing_tds": "passing_touchdowns",
           "rush_attempts": "rushing_attempts", "interceptions": "passing_interceptions",
           "longest_reception": "receiving_longestReception", "longest_rush": "rushing_longestRush",
           "field_goals_made": "fieldGoals_made",
           # anytime TD = rushing + receiving (return / defensive TDs aren't in these stats - rare)
           ("rushing_tds", "receiving_tds"): "touchdowns",
           ("rushing_yards", "receiving_yards"): "rushing+receiving_yards"}
PROP_RESULT_STATS = {"nba": _BB_RES, "ncaab": _BB_RES, "wnba": _BB_RES, "nfl": _FB_RES, "ncaaf": _FB_RES,
                     "nhl": {"goals": "goals", "assists": "assists", "points": "goals+assists",
                             "shots_on_goal": "shots_onGoal", "saves": "goalie_saves"}}
_LEAGUE_OF = {"nba": "NBA", "ncaab": "NCAAB", "wnba": "WNBA", "nfl": "NFL", "ncaaf": "NCAAF", "nhl": "NHL"}


def add_prop_scores(ev: dict, sport: str, entries: list[dict]) -> int:
    """Owls' graded player stats -> odds[<stat>-<PLAYER>-game-ou-*/yn-*].score on a finished
    event (bot/screener_sim.grade reads them). In place; returns stats added. Pure."""
    from .owls_pinnacle import player_id
    table, league = PROP_RESULT_STATS.get(sport) or {}, _LEAGUE_OF.get(sport)
    by_player: dict = {}
    for e in entries or []:
        if e.get("status") == "ok" and e.get("actual") is not None and e.get("playerName"):
            by_player.setdefault(e["playerName"], {})[e.get("category")] = e["actual"]
    n = 0
    for name, cats in by_player.items():
        pid = player_id(name, league)
        for cat, stat in table.items():
            parts = cat if isinstance(cat, tuple) else (cat,)
            if not all(c in cats for c in parts):
                continue
            try:
                val = float(sum(float(cats[c]) for c in parts))
            except (TypeError, ValueError):
                continue
            for tail in ("ou-over", "ou-under", "yn-yes", "yn-no"):
                ev["odds"][f"{stat}-{pid}-game-{tail}"] = {"score": val}
            n += 1
    return n


def _name_tokens(name: str) -> list[str]:
    import re
    import unicodedata
    t = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return [x for x in re.split(r"[^a-z]+", t) if x]


def tennis_same_player(full: str, short: str) -> bool:
    """Owls' finished matches name players surname-first with initials ("Dutra Da Silva D.",
    "Hernandez R. S. L."), the board in full ("Daniel Dutra da Silva"). The same player only when
    every surname word is in the full name and the initials are exactly initials of the words left
    over (at least one). Pure."""
    import re
    left = _name_tokens(full)
    words, initials = [], []
    for raw in (short or "").split():
        bits = _name_tokens(raw)
        (initials if re.fullmatch(r"([^\W\d_]\.?-?)+\.", raw) and all(len(b) == 1 for b in bits) else words).extend(bits)
    if not words or not initials:
        return False
    for w in words:
        if w not in left:
            return False
        left.remove(w)
    for i in initials:
        hit = next((x for x in left if x[0] == i), None)
        if hit is None:
            return False
        left.remove(hit)
    return True


def tennis_result(event_id: str, games: list[dict]) -> dict | None:
    """The finished match for a board id, as a gradeable event in the BOARD's home/away order.
    Both players must match, dates within a day, exactly one candidate, and the score must be a
    completed match (the winner has 2 or 3 sets) - a retirement part-way stays ungraded. Pure."""
    from datetime import date
    body = event_id.split(":", 1)[1]
    names, d8 = body.rsplit("-", 1)
    if "@" not in names:
        return None
    away, home = names.split("@", 1)
    day = date(int(d8[:4]), int(d8[4:6]), int(d8[6:8]))
    hits = []
    for g in games:
        h, a, d = g.get("homeTeam") or "", g.get("awayTeam") or "", (g.get("gameDate") or "")[:10]
        if "/" in h or "/" in a or not d or abs((date.fromisoformat(d) - day).days) > 1:
            continue
        hs, as_ = g.get("homeScore"), g.get("awayScore")
        if hs is None or as_ is None:
            continue
        if tennis_same_player(home, h) and tennis_same_player(away, a):
            hits.append((hs, as_))
        elif tennis_same_player(home, a) and tennis_same_player(away, h):
            hits.append((as_, hs))
    if len(set(hits)) != 1:
        return None
    hs, as_ = hits[0]
    if max(hs, as_) not in (2, 3) or hs == as_:
        return None
    return scored_event({"eventId": event_id, "homeTeam": home, "awayTeam": away, "homeScore": hs, "awayScore": as_})


def fetch_finished(event_ids: list[str]) -> list[dict]:
    """Gradeable events for Owls ids (one history request per sport and date span)."""
    from datetime import date, timedelta
    by_sport: dict = {}
    for i in event_ids:
        if not is_owls_id(i):
            continue
        sport = i.split(":", 1)[0]
        d = i.rsplit("-", 1)[-1]
        try:
            day = date(int(d[:4]), int(d[4:6]), int(d[6:8]))
        except ValueError:
            continue
        by_sport.setdefault(sport, set()).add(day)
    want = set(event_ids)
    out = []
    for sport, days in by_sport.items():
        lo, hi = min(days) - timedelta(days=1), max(days) + timedelta(days=1)
        offset = 0
        tennis: list[dict] = []
        for _ in range(20):
            d = owls_client.get("/api/v1/history/games", cache_s=600, sport=sport, startDate=lo.isoformat(),
                                endDate=hi.isoformat(), limit=100, offset=offset).get("data") or {}
            if sport == "tennis":          # named differently there - joined by player below
                tennis += d.get("games") or []
            for g in d.get("games") or []:
                if g.get("eventId") in want and sport != "tennis":
                    ev = scored_event(g)
                    if ev:
                        if sport in PROP_RESULT_STATS:     # player stats, for prop bets
                            try:
                                res = owls_client.get(f"/api/v1/{sport}/props/results", cache_s=21600,
                                                      game_id=g["eventId"]).get("data") or []
                                add_prop_scores(ev, sport, res if isinstance(res, list) else [])
                            except Exception as e:  # noqa: BLE001 - game lines still grade
                                log.warning("owls prop results %s: %s", g.get("eventId"), e)
                        if sport in ("nfl", "ncaaf"):      # 1Q / 1H player stats from ESPN's play-by-play (2026-12-07)
                            try:
                                from . import espn_football
                                espn_football.add_scores(ev, g, sport)
                            except Exception as e:  # noqa: BLE001 - game lines still grade
                                log.warning("espn play-by-play %s: %s", g.get("eventId"), e)
                        if sport == "nba":                 # 1Q / 1H player stats from ESPN's play-by-play (2026-12-07)
                            try:
                                from . import espn_basketball
                                espn_basketball.add_scores(ev, g)
                            except Exception as e:  # noqa: BLE001 - game lines still grade
                                log.warning("espn nba play-by-play %s: %s", g.get("eventId"), e)
                        if sport == "nhl":                 # Owls has no NHL player stats: the NHL's own box score
                            try:
                                from . import nhl_stats
                                nhl_stats.add_scores(ev, g)
                            except Exception as e:  # noqa: BLE001 - game lines still grade
                                log.warning("nhl box score %s: %s", g.get("eventId"), e)
                        out.append(ev)
            if not (d.get("pagination") or {}).get("hasMore"):
                break
            offset += 100
        if sport == "tennis":
            out += [e for e in (tennis_result(i, tennis) for i in sorted(want) if i.startswith("tennis:")) if e]
    return out


def _rung_at_sharp_line(entry: dict, odd_id: str, rows: list):
    """Of several (line, ...) rows for one bet, the one at a sharp book's line (Pinnacle first),
    else at the reference line; a bet with no line needs exactly one row. Pure."""
    fld = "spread" if "-sp-" in odd_id else "overUnder" if "-ou-" in odd_id else None
    if not fld:
        return (rows[0] if len(rows) == 1 else None), None
    bb = entry.get("byBookmaker") or {}
    want = [bb[k].get(fld) for k in SHARP if k in bb and bb[k].get(fld) is not None]
    want = want or [entry.get("bookSpread" if fld == "spread" else "bookOverUnder")]
    pick = next((r for w in want if w is not None for r in rows if r[0] is not None and abs(r[0] - float(w)) < 1e-9), None)
    return pick, fld


def add_polymarket(events: list[dict], now: float | None = None) -> int:
    """Polymarket US prices from its live order books (the arb bots' stream,
    bot/pm_live_books.py) for every market bot/pm_map.py matches - moneylines, spreads, totals,
    team totals, player props - on bets the screener already has. A ladder of lines keeps the
    rung at the sharp books' line. Set as the raw "polymarket_bot" price (the screener charges
    the fee), marked liveBook so the +EV bots' older copy never replaces it. Only the markets
    actually used are streamed. In place; returns count."""
    from . import pm_live_books, pm_map
    from .ev_screener import price_to_american
    now = time.time() if now is None else now
    try:
        quotes = pm_map.PM.quotes(events, now)
    except Exception:  # noqa: BLE001
        log.exception("polymarket US map failed")
        return 0
    by_id = {e.get("eventID"): e for e in events}
    cands: dict = {}
    for q in quotes:
        entry = (by_id.get(q["event_id"]) or {}).get("odds", {}).get(q["odd_id"])
        if entry:
            cands.setdefault((q["event_id"], q["odd_id"]), []).append((q["line"], q["ref"], q["side"]))
    picks = {}
    for (eid, odd_id), rows in cands.items():
        pick, fld = _rung_at_sharp_line(by_id[eid]["odds"][odd_id], odd_id, rows)
        if pick:
            picks[(eid, odd_id)] = (pick, fld)
    try:
        pm_live_books.LIVE.want({p[1] for p, _ in picks.values()}, now)
    except Exception:  # noqa: BLE001
        log.exception("polymarket live books failed")
    upd = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    n = 0
    for (eid, odd_id), ((line, slug, side), fld) in picks.items():
        lad = pm_live_books.LIVE.ladders(slug)
        lv = (lad or {}).get(side) or []
        if not lv or not 0.01 < lv[0][0] < 0.99:
            continue
        by_id[eid]["odds"][odd_id]["byBookmaker"]["polymarket_bot"] = {
            "odds": f"{price_to_american(lv[0][0]):+.2f}", "available": True, "lastUpdatedAt": upd,
            "feedCopy": True, "pmSlug": slug, "liveBook": True, **({fld: line} if fld else {})}
        n += 1
    return n
