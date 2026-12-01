"""SportsGameOdds' sharp prices on the Owls board (2026-11-30, Michael: "just use sportsgameodds'
sharp book for pinnacle until owls come back again").

Owls' board stays the board (games, ids, every other book, exchanges). This replaces its Pinnacle
(and BetOnline / Bookmaker, and in play FanDuel / DraftKings) with SportsGameOdds' copy of the same
bet, which is far fresher: checked the same evening, live Pinnacle 5-10 s old vs ~45-60 s on Owls
(OKC @ Brooklyn -313 vs +105 with FanDuel -440), pre-game 5-9 s.
  - A background thread reads live games every LIVE_S and each wanted league pre-game every PRE_S
    (Pro key: 300 requests/min, no monthly cap). Games join by both team names + start (find_game);
    one that doesn't join is left out.
  - In play, Owls' own Pinnacle / BetOnline / Bookmaker copies are REMOVED: only a fresh SportsGameOdds
    price (MAX_LIVE_AGE_S) counts. Circa and the other Nevada books never on a live game.
  - Pre-game a SportsGameOdds price is used when it is at most MAX_PRE_AGE_S old, else Owls' stays.
  - A sport whose Owls real-time Pinnacle is up (bot/owls_realtime.py) is left to that feed.
SGO_SHARP=0 turns it off. If SportsGameOdds stops answering, pre-game falls back to Owls' board; in
play there is simply no Pinnacle.
"""
from __future__ import annotations

import logging
import os
import threading
import time

log = logging.getLogger("arb_bot.sgo_sharp")

ON = os.getenv("SGO_SHARP", "1") != "0"
LEAGUES = {"NFL", "NCAAF", "NBA", "NCAAB", "WNBA", "NHL", "MLB", "ATP", "WTA", "EPL", "LA_LIGA", "BUNDESLIGA", "IT_SERIE_A", "FR_LIGUE_1"}
SHARP = ("pinnacle", "betonline", "bookmakereu")
FAST = ("fanduel", "draftkings")                # in play: the reference test needs them fresh too
BOOKS = ",".join(SHARP + FAST)
LIVE_S = float(os.getenv("SGO_SHARP_LIVE_S", "4"))
PRE_S = 60.0
MAX_LIVE_AGE_S = 45.0
MAX_PRE_AGE_S = 900.0
DATA_OLD_S = 40.0            # live data older than this (feed not answering): not used

_lock = threading.Lock()
_want: dict = {}             # league -> last asked
_live: dict = {"ts": 0.0, "events": []}
_pre: dict = {}              # league -> (ts, events)
_err: str | None = None
_thread = None
_note: dict = {}


def _ts(s):
    from .owls_feed import _ts as f
    return f(s)


def _get_all(**params) -> list[dict]:
    from . import sharp_odds_client as sgo
    out, cur = [], None
    for _ in range(10):
        page = sgo._get("/events/", {"oddsAvailable": "true", "limit": 100, "bookmakerID": BOOKS, "cursor": cur, **params})
        out += page.get("data") or []
        cur = page.get("nextCursor")
        if not cur:
            break
    return out


def step(now: float | None = None) -> None:
    """One round: the live games, then at most one league's pre-game board."""
    global _err
    now = time.time() if now is None else now
    try:
        evs = _get_all(live="true")
        with _lock:
            _live.update(ts=time.time(), events=evs)
        due = [lg for lg, t in list(_want.items()) if now - t < 600 and now - _pre.get(lg, (0, None))[0] >= PRE_S]
        if due:
            lg = min(due, key=lambda x: _pre.get(x, (0, None))[0])
            before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 4 * 86400))
            evs = _get_all(leagueID=lg, startsBefore=before)
            with _lock:
                _pre[lg] = (time.time(), evs)
        _err = None
    except Exception as e:  # noqa: BLE001
        if str(e)[:80] != (_err or "")[:80]:
            log.warning("SportsGameOdds sharp feed: %s", str(e)[:200])
        _err = str(e)[:200]
        time.sleep(5)


def _loop() -> None:
    while True:
        t0 = time.time()
        step(t0)
        time.sleep(max(0.5, LIVE_S - (time.time() - t0)))


def start() -> None:
    global _thread
    with _lock:
        if _thread is None:
            _thread = threading.Thread(target=_loop, name="sgo-sharp", daemon=True)
            _thread.start()


def _quote(entry: dict, book: str, bt: str):
    """(american, line field, line, updated epoch, raw) for one book's open price, else None."""
    x = (entry.get("byBookmaker") or {}).get(book)
    if not isinstance(x, dict) or not x.get("available") or x.get("odds") in (None, ""):
        return None
    upd = _ts(x.get("lastUpdatedAt"))
    if not upd:
        return None
    fld = {"sp": "spread", "ou": "overUnder"}.get(bt)
    ln = None
    if fld:
        try:
            ln = float(x.get(fld))
        except (TypeError, ValueError):
            return None
    return x["odds"], fld, ln, upd, x


def apply(league: str, events: list[dict], live_evs: list[dict], live_ts: float, pre_evs: list[dict], now: float) -> dict:
    """SportsGameOdds prices onto the board events (in place). Pure."""
    from . import owls_feed as of
    from .owls_books import find_game
    n = {"set": 0, "removed": 0, "live_games": 0, "live_unmatched": 0, "pre_games": 0}
    ours_live = [e for e in events if e["status"]["live"] or e["status"].get("started")]
    ours_pre = [e for e in events if not (e["status"]["live"] or e["status"].get("started"))]
    # in play Owls' own sharp copies are too late to mean anything
    for e in ours_live:
        for entry in e["odds"].values():
            for b in SHARP:
                if (entry.get("byBookmaker") or {}).pop(b, None) is not None:
                    n["removed"] += 1
    jobs = []
    if now - live_ts <= DATA_OLD_S:
        jobs.append((live_evs, ours_live, True))
    jobs.append((pre_evs, ours_pre, False))
    touched = []
    for src, ours, live in jobs:
        for s in src:
            st = s.get("status") or {}
            if s.get("leagueID") != league or bool(st.get("live")) != live or st.get("ended") or st.get("cancelled"):
                continue
            if not live and st.get("started"):
                continue
            t = s.get("teams") or {}
            try:
                g = find_game(t["away"]["names"]["long"], t["home"]["names"]["long"], _ts(st.get("startsAt")), ours)
            except (KeyError, TypeError):
                g = None
            if g is None:
                n["live_unmatched"] += live
                continue
            n["live_games" if live else "pre_games"] += 1
            touched.append(g)
            names = s.get("players") or {}
            for odd_id, entry in (s.get("odds") or {}).items():
                parts = odd_id.split("-")
                if len(parts) < 5 or parts[-2] not in ("ml", "sp", "ou", "yn"):
                    continue
                bt = parts[-2]
                if (league in of.TENNIS and bt != "ml") or (league in of.SOCCER and bt == "ml"):
                    continue
                opp = (s.get("odds") or {}).get(entry.get("opposingOddID") or "")
                if not opp:
                    continue
                for b in SHARP + (FAST if live else ()):
                    q, q2 = _quote(entry, b, bt), _quote(opp, b, bt)
                    if not q or not q2 or now - min(q[3], q2[3]) > (MAX_LIVE_AGE_S if live else MAX_PRE_AGE_S):
                        continue                 # both sides open and recent, or not at all
                    if league in of.SOCCER and q[2] is not None and (q[2] * 2) != int(q[2] * 2):
                        continue
                    cur = g["odds"].get(odd_id)
                    if cur is None:
                        if b not in SHARP:
                            continue
                        cur = g["odds"][odd_id] = {"oddID": odd_id, "statID": parts[0], "statEntityID": "-".join(parts[1:-3]),
                                                   "periodID": parts[-3], "betTypeID": bt, "sideID": parts[-1], "byBookmaker": {}}
                        pid = entry.get("playerID")
                        if pid:
                            cur["playerID"] = pid
                            if pid in names:
                                g.setdefault("players", {}).setdefault(pid, names[pid])
                    old = cur.setdefault("byBookmaker", {}).get(b) or {}
                    if b in FAST and (_ts(old.get("lastUpdatedAt")) or 0) >= q[3]:
                        continue
                    cur["byBookmaker"][b] = {"odds": q[0], "available": True, "lastUpdatedAt": q[4]["lastUpdatedAt"],
                                             **({q[1]: q[2]} if q[1] else {}), "sgo": True,
                                             **({"deeplink": q[4]["deeplink"]} if q[4].get("deeplink") else
                                                {"deeplink": old["deeplink"]} if old.get("deeplink") else {})}
                    n["set"] += 1
    if touched or ours_live:
        of.set_reference_lines(touched + ours_live)
    return n


def overlay(league: str, events: list[dict], now: float | None = None) -> list[dict]:
    """Returns `events`; never raises."""
    now = time.time() if now is None else now
    try:
        if not ON or not events or league not in LEAGUES:
            return events
        from . import owls_feed as of
        from . import owls_realtime
        if (owls_realtime._state.get(of.SPORTS.get(league)) or {}).get("up"):
            return events                    # Owls' own real-time Pinnacle is back for this sport
        _want[league] = now
        start()
        with _lock:
            lv, lts, (pts, pre) = _live["events"], _live["ts"], _pre.get(league, (0.0, []))
        if not lts and not pts:
            return events                    # nothing read yet
        _note[league] = apply(league, events, lv, lts, pre if now - pts <= 600 else [], now)
    except Exception:  # noqa: BLE001
        log.exception("sgo sharp overlay failed")
    return events


def status(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    return {"on": ON, "error": _err, "live_age_s": max(0.0, round(time.time() - _live["ts"], 1)) if _live["ts"] else None,
            "live_games": len(_live["events"]), "applied": dict(_note)}
