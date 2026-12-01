"""FanDuel and DraftKings PLAYER PROPS from Owls on top of SportsGameOdds' copy, pre-game (2026-12-01, Michael:
"yes" to switching them). Measured the same day by bot/move_lab.py: for the same new price Owls showed it
~2 minutes before SportsGameOdds (FanDuel 8,112 changes, DraftKings 6,919); Pinnacle props stay on
SportsGameOdds (it is ~6 minutes ahead there).

  - A thread reads each league's /props about every GAP_S (the same request move_lab makes, so a copy saved by
    either process serves both and the Owls budget is paid once).
  - overlay(): replaces a book's two sides only when the player matches by exact name (exactly one), the quote
    is two-sided, open, at most MAX_AGE_S old and NEWER than the copy already there.
  - After each read the props on the screener's board are updated in place and Underdog's rows rebuilt, so an
    Underdog edge no longer waits for the next full scan.
Live games are left alone (bot/entry.py reads those itself). OWLS_PROPS=0 turns this off.
"""
from __future__ import annotations

import logging
import os
import threading
import time

log = logging.getLogger("arb_bot.owls_props")
ON = os.getenv("OWLS_PROPS", "1") != "0"
BOOKS = ("fanduel", "draftkings")
ASK = "fanduel,draftkings,pinnacle"      # move_lab's exact request: the saved copy is shared
GAP_S = 12.0
MAX_AGE_S = 300.0
MAX_HOLD = 0.15

_lock = threading.Lock()
_want: dict = {}             # league -> last asked
_quotes: dict = {}           # league -> (read ts, [rows])
_note: dict = {}
_err: dict = {}
_thread: list = []
on_update = None             # set by the screener: called with the league after each new read


def parse(body: dict, league: str) -> list[tuple]:
    """Owls /props -> [(away, home, start, player key, stat, book, line, over, under, stamp)], each book's most
    even line per player and stat, pre-game only. Pure."""
    from .kalshi_map import player_key
    from .owls_books import PROP_STATS, _am, _imp, _ts
    stats, out = PROP_STATS.get(league) or {}, []
    for g in body.get("data") or []:
        if g.get("isLive"):
            continue
        for bk in g.get("books") or []:
            if bk.get("key") not in BOOKS:
                continue
            best: dict = {}
            for q in bk.get("props") or []:
                stat, o, u = stats.get(q.get("category")), _am(q.get("overPrice")), _am(q.get("underPrice"))
                stamp = _ts(q.get("lastUpdate") or bk.get("lastUpdate"))
                if not stat or o is None or u is None or not stamp or q.get("line") is None or q.get("withdrawn"):
                    continue
                if not 0.995 <= _imp(o) + _imp(u) <= 1 + MAX_HOLD:
                    continue
                k, even = (player_key(q.get("playerName") or ""), stat), abs(_imp(o) - _imp(u))
                if k[0] and (k not in best or even < best[k][0]):
                    best[k] = (even, float(q["line"]), o, u, stamp)
            out += [(g.get("awayTeam"), g.get("homeTeam"), _ts(g.get("commenceTime")), *k, bk["key"], *v[1:]) for k, v in best.items()]
    return out


def put(events: list[dict], rows: list[tuple], now: float, add_new: bool = True) -> dict:
    """The quotes onto the events. Dicts other threads may be reading are replaced, never changed. Pure otherwise."""
    from .kalshi_map import player_key
    from .owls_books import _iso, _ts, find_game
    n = {"set": 0, "older": 0, "no_player": 0, "no_game": 0}
    games: dict = {}
    for a, h, st, pk, stat, book, ln, o, u, stamp in rows:
        if now - stamp > MAX_AGE_S or stamp > now + 30:
            continue
        gk = (a, h, st)
        if gk not in games:
            e = find_game(a, h, st, events) if a and h else None
            names: dict = {}
            if e and not (e["status"].get("live") or e["status"].get("started")) and (_ts(e["status"].get("startsAt")) or 0) > now:
                for pid, pl in (e.get("players") or {}).items():
                    names.setdefault(player_key(pl.get("name") or f"{pl.get('firstName', '')} {pl.get('lastName', '')}"), []).append(pid)
            else:
                e = None
            games[gk] = (e, names)
        e, names = games[gk]
        if e is None:
            n["no_game"] += 1
            continue
        pids = names.get(pk) or []
        if len(pids) != 1:
            n["no_player"] += 1
            continue
        ids = [f"{stat}-{pids[0]}-game-ou-{s}" for s in ("over", "under")]
        have = [e["odds"].get(i) for i in ids]
        if None in have and not (add_new and have == [None, None]):
            continue
        old = [((x or {}).get("byBookmaker") or {}).get(book) or {} for x in have]
        if any((_ts(x.get("lastUpdatedAt")) or 0) >= stamp for x in old):
            n["older"] += 1
            continue
        if have == [None, None]:
            e["odds"] = {**e["odds"], **{i: {"oddID": i, "statID": stat, "statEntityID": pids[0], "periodID": "game", "betTypeID": "ou",
                                             "sideID": s, "opposingOddID": j, "playerID": pids[0], "byBookmaker": {}}
                                         for i, j, s in zip(ids, ids[::-1], ("over", "under"))}}
            have = [e["odds"][i] for i in ids]
        for x, was, am in zip(have, old, (o, u)):
            rec = {"odds": am, "available": True, "lastUpdatedAt": _iso(stamp), "overUnder": ln, "owls": True}
            if was.get("deeplink") and was.get("overUnder") == ln:
                rec["deeplink"] = was["deeplink"]
            x["byBookmaker"] = {**(x.get("byBookmaker") or {}), book: rec}
        n["set"] += 1
    return n


def overlay(league: str, events: list[dict], now: float | None = None, add_new: bool = True) -> dict:
    """In place; never raises."""
    from .owls_books import PROP_STATS, PROPS
    now = time.time() if now is None else now
    try:
        if not ON or league not in PROPS or league not in PROP_STATS or not events:
            return {}
        _want[league] = now
        start()
        ts, rows = _quotes.get(league, (0.0, []))
        if now - ts > MAX_AGE_S:
            return {}
        n = put(events, rows, now, add_new)
        if add_new:
            _note[league] = n
        return n
    except Exception:  # noqa: BLE001
        log.exception("owls props overlay failed")
        return {}


def _run() -> None:
    from . import owls_client
    from .owls_books import PROPS
    while True:
        t0 = time.time()
        lgs = [lg for lg, t in list(_want.items()) if t0 - t < 900]
        for lg in lgs:
            try:
                wait = max(GAP_S, 60 * len(lgs) / max(1.0, 0.4 * owls_client.allowed_per_minute()))
                if time.time() - _quotes.get(lg, (0.0,))[0] < wait:
                    continue
                body = owls_client.get(f"/api/v1/{PROPS[lg]}/props", cache_s=max(2.0, wait - 5), low=True, books=ASK)
                _quotes[lg] = (time.time(), parse(body, lg))
                del body
                _err.pop(lg, None)
                if on_update:
                    on_update(lg)
            except Exception as e:  # noqa: BLE001
                _err[lg] = str(e)[:160]
        time.sleep(max(1.0, 3.0 - (time.time() - t0)))


def start() -> None:
    with _lock:
        if not _thread:
            t = threading.Thread(target=_run, name="owls-props", daemon=True)
            _thread.append(t)
            t.start()


def status(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    return {"on": ON, "read_s": {lg: round(now - v[0]) for lg, v in _quotes.items()}, "quotes": {lg: len(v[1]) for lg, v in _quotes.items()},
            "applied": dict(_note), "error": dict(_err)}
