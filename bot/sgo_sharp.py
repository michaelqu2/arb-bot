"""Every sportsbook price from SportsGameOdds, on the Owls game list (2026-11-30, Michael: "lets just
dont use owl until the real time comes back ... sportsgameodds sharp price age so its faster").

Owls still supplies the LIST of games (ids the simulation, Kalshi/Polymarket matching and grading use)
and nothing else: its book prices are removed from every event and SportsGameOdds' put in their place.
When Owls' real-time Pinnacle returns, bot/owls_realtime.py puts that on top by itself.
  - Live: one small request (full-game and period main lines only) every LIVE_S (1.5 s): measured 0.27 s a
    call, Pinnacle 2-4 s old (Owls' board: 40-60 s). Sharp prices over MAX_LIVE_SHARP_S, other books
    over MAX_LIVE_OTHER_S, and closed sides are never used; Nevada books never on a live game.
  - Pre-game: each league in full about once a minute (its own thread, never slows the live loop).
  - Games join by both team names + start (find_game); one that doesn't join has no prices.
  - SportsGameOdds not answering: live has no prices at all; pre-game falls back to Owls' board.
Pro key: 300 requests/min, no monthly cap. SGO_SHARP=0 goes back to Owls' prices.
"""
from __future__ import annotations

import logging
import os
import threading
import time

import requests

log = logging.getLogger("arb_bot.sgo_sharp")

ON = os.getenv("SGO_SHARP", "1") != "0"
LEAGUES = {"NFL", "NCAAF", "NBA", "NCAAB", "WNBA", "NHL", "MLB", "ATP", "WTA", "EPL", "LA_LIGA", "BUNDESLIGA", "IT_SERIE_A", "FR_LIGUE_1"}
SHARP = ("pinnacle", "betonline", "bookmakereu", "circa")
SKIP_BOOKS = {"kalshi", "polymarket"}            # read directly from the exchanges
LIVE_S = float(os.getenv("SGO_SHARP_LIVE_S", "1.5"))
PRE_S = 60.0
MAX_LIVE_SHARP_S = 20.0
MAX_LIVE_OTHER_S = 60.0
MAX_PRE_AGE_S = 1800.0
DATA_OLD_S = 15.0            # live data older than this (feed not answering): not used
PRE_OLD_S = 600.0

_PERIODS = ("game", "1h", "1q", "2q", "3q", "1p", "2p", "3p")
LIVE_ODD_IDS = ",".join(
    [f"points-{s}-{p}-{bt}-{s}" for p in _PERIODS for s in ("home", "away") for bt in ("ml", "sp")]
    + [f"points-{w}-{p}-ou-{s}" for p in _PERIODS for w in ("all", "home", "away") for s in ("over", "under")])

_lock = threading.Lock()
_want: dict = {}             # league -> last asked
_live: dict = {"ts": 0.0, "games": []}
_pre: dict = {}              # league -> (ts, games)
_err: dict = {"live": None, "pre": None}
_threads: list = []
_note: dict = {}


def _ts(s):
    from .owls_feed import _ts as f
    return f(s)


def _get_all(sess: requests.Session, **params) -> list[dict]:
    from . import config
    out, cur = [], None
    for _ in range(12):
        r = sess.get("https://api.sportsgameodds.com/v2/events/", timeout=25,
                     headers={"x-api-key": config.SPORTSGAMEODDS_API_KEY or ""},
                     params={k: v for k, v in {"oddsAvailable": "true", "limit": 100, "cursor": cur, **params}.items() if v is not None})
        if r.status_code == 429:
            raise RuntimeError("rate limited (429)")
        r.raise_for_status()
        page = r.json()
        out += page.get("data") or []
        cur = page.get("nextCursor")
        if not cur:
            break
    return out


def compact(s: dict) -> dict | None:
    """One SportsGameOdds event -> only what apply() needs: every open two-sided price. Pure."""
    from .owls_feed import NO_LIVE_BOOKS
    st, t = s.get("status") or {}, s.get("teams") or {}
    if st.get("ended") or st.get("cancelled"):
        return None
    try:
        away, home = t["away"]["names"]["long"], t["home"]["names"]["long"]
    except (KeyError, TypeError):
        return None
    live = bool(st.get("live"))
    if not live and st.get("started"):
        return None
    odds_in, odds = s.get("odds") or {}, {}
    for odd_id, entry in odds_in.items():
        parts = odd_id.split("-")
        if len(parts) < 5 or parts[-2] not in ("ml", "sp", "ou", "yn", "eo"):
            continue
        fld = {"sp": "spread", "ou": "overUnder"}.get(parts[-2])
        opp = odds_in.get(entry.get("opposingOddID") or "")
        if not opp:
            continue
        books = {}
        obb = opp.get("byBookmaker") or {}
        for b, x in (entry.get("byBookmaker") or {}).items():
            y = obb.get(b)
            if b in SKIP_BOOKS or not isinstance(x, dict) or not isinstance(y, dict) or not x.get("available") or not y.get("available"):
                continue
            if live and b in NO_LIVE_BOOKS or x.get("odds") in (None, ""):
                continue
            u, u2 = _ts(x.get("lastUpdatedAt")), _ts(y.get("lastUpdatedAt"))
            if not u or not u2:
                continue
            rec = {"odds": x["odds"], "available": True, "lastUpdatedAt": x["lastUpdatedAt"], "sgo": True}
            if fld:
                try:
                    rec[fld] = float(x.get(fld))
                except (TypeError, ValueError):
                    continue
            if x.get("deeplink"):
                rec["deeplink"] = x["deeplink"]
            books[b] = (rec, min(u, u2))
        if books:
            odds[odd_id] = {"books": books, "playerID": entry.get("playerID"), "opp": entry.get("opposingOddID")}
    return {"league": s.get("leagueID"), "away": away, "home": home, "start": _ts(st.get("startsAt")), "live": live,
            "odds": odds, "players": s.get("players") or {}, "links": (s.get("links") or {}).get("bookmakers") or {}}


def live_step(sess, now: float | None = None) -> None:
    evs = _get_all(sess, live="true", oddID=LIVE_ODD_IDS)
    games = [g for g in map(compact, evs) if g and g["live"]]
    with _lock:
        _live.update(ts=time.time(), games=games)


def pre_step(sess, now: float) -> bool:
    due = [lg for lg, t in list(_want.items()) if now - t < 900 and now - _pre.get(lg, (0, None))[0] >= PRE_S]
    if not due:
        return False
    lg = min(due, key=lambda x: _pre.get(x, (0, None))[0])
    before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 7 * 86400))
    games = [g for g in map(compact, _get_all(sess, leagueID=lg, startsBefore=before)) if g and not g["live"]]
    with _lock:
        _pre[lg] = (time.time(), games)
    return True


def _run(name, fn, gap) -> None:
    sess = requests.Session()
    while True:
        t0, wait = time.time(), gap
        try:
            if fn(sess, t0) is False:
                wait = max(wait, 1.0)
            _err[name] = None
        except Exception as e:  # noqa: BLE001
            if _err[name] is None:
                log.warning("SportsGameOdds %s feed: %s", name, str(e)[:160].replace("\n", " "))
            _err[name] = str(e)[:160]
            wait = 5.0
        time.sleep(max(0.2, wait - (time.time() - t0)))


def start() -> None:
    with _lock:
        if _threads:
            return
        for name, fn, gap in (("live", live_step, LIVE_S), ("pre", pre_step, 0.5)):
            t = threading.Thread(target=_run, args=(name, fn, gap), name=f"sgo-{name}", daemon=True)
            _threads.append(t)
            t.start()


def apply(league: str, events: list[dict], live_games: list[dict], live_ts: float, pre_games: list[dict] | None, now: float) -> dict:
    """Owls' prices out, SportsGameOdds' in (in place). pre_games None = feed not answering: pre-game
    events keep Owls' board. Pure."""
    from . import owls_feed as of
    from .owls_books import find_game
    n = {"set": 0, "live_games": 0, "live_unmatched": 0, "pre_games": 0, "pre_unmatched": 0}

    def playing(e):
        return bool(e["status"]["live"] or e["status"].get("started"))
    lv, pre = [e for e in events if playing(e)], [e for e in events if not playing(e)]
    fresh = live_games if now - live_ts <= DATA_OLD_S else []
    for s in fresh:          # SportsGameOdds sees the start first: the game is in play from now on
        if s["league"] == league and (g := find_game(s["away"], s["home"], s["start"], pre)):
            g["status"].update(live=True, started=True)
            lv.append(g)
            pre.remove(g)
    jobs = [(fresh, lv, True)]
    if pre_games is not None:
        jobs.append((pre_games, pre, False))
    for src, ours, live in jobs:
        for e in ours:
            e["odds"] = {}
        for s in src:
            if s["league"] != league or s["live"] != live:
                continue
            g = find_game(s["away"], s["home"], s["start"], ours)
            if g is None:
                n["live_unmatched" if live else "pre_unmatched"] += 1
                continue
            n["live_games" if live else "pre_games"] += 1
            for b, u in s["links"].items():
                (g.setdefault("links", {}).setdefault("bookmakers", {}))[b] = u
            for odd_id, o in s["odds"].items():
                parts = odd_id.split("-")
                bt = parts[-2]
                if (league in of.TENNIS and bt != "ml") or (league in of.SOCCER and bt == "ml"):
                    continue
                bb = {}
                for b, (rec, upd) in o["books"].items():
                    age = now - upd
                    if age > (MAX_PRE_AGE_S if not live else MAX_LIVE_SHARP_S if b in SHARP else MAX_LIVE_OTHER_S):
                        continue
                    ln = rec.get("spread", rec.get("overUnder"))
                    if league in of.SOCCER and ln is not None and (ln * 2) != int(ln * 2):
                        continue
                    bb[b] = dict(rec)
                if not bb:
                    continue
                cur = {"oddID": odd_id, "statID": parts[0], "statEntityID": "-".join(parts[1:-3]), "periodID": parts[-3],
                       "betTypeID": bt, "sideID": parts[-1], "opposingOddID": o["opp"], "byBookmaker": bb}
                if o["playerID"]:
                    cur["playerID"] = o["playerID"]
                    if o["playerID"] in s["players"]:
                        g.setdefault("players", {}).setdefault(o["playerID"], s["players"][o["playerID"]])
                g["odds"][odd_id] = cur
                n["set"] += len(bb)
        of.set_reference_lines(ours)
    return n


def overlay(league: str, events: list[dict], now: float | None = None) -> list[dict]:
    """Returns `events`; never raises."""
    now = time.time() if now is None else now
    try:
        if not ON or not events or league not in LEAGUES:
            return events
        _want[league] = now
        start()
        with _lock:
            lv, lts, (pts, pre) = _live["games"], _live["ts"], _pre.get(league, (0.0, None))
        _note[league] = apply(league, events, lv, lts, pre if pre is not None and now - pts <= PRE_OLD_S else None, time.time())
    except Exception:  # noqa: BLE001
        log.exception("sgo sharp overlay failed")
    return events


def status(now: float | None = None) -> dict:
    return {"on": ON, "error": _err["live"] or _err["pre"], "live_age_s": round(time.time() - _live["ts"], 1) if _live["ts"] else None,
            "live_games": len(_live["games"]), "applied": dict(_note)}
