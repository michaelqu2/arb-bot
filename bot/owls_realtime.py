"""Owls' real-time Pinnacle feed, used by itself whenever it is up (2026-11-30, Michael: "connect
it right now. make it switch itself on when it returns").

GET /api/v1/{sport}/realtime (MVP+): "sub-second Pinnacle pricing"; when Pinnacle's own feed has
nothing for a sport Owls serves PS3838 (a Pinnacle whitelabel) there and names it in meta.source.
It was DOWN when this was built (status page: "no data - down", last data 2026-11-30 09:40 UTC), so
the parsing follows Owls' API reference (owlsinsight.com/llms.txt) and is UNVERIFIED against live
data. Every check therefore fails closed: anything unexpected leaves the normal board untouched.

`overlay(league, events)` runs on every owls_feed.fetch_league() result, so the screener, the
simulation and the +EV bots all get it:
  - down: re-checked every 5 min per sport (a tiny empty reply), board prices used;
  - up: read every 5 s for a sport with games in play (60 s otherwise; slower on a small budget);
    Pinnacle's full-game moneyline / spread / total replaced, dated by when the feed last CONFIRMED
    that price (last_seen, else last_update) and used only when that is recent;
  - Pinnacle suspended the game or a market: Pinnacle's board copy of it is removed (it isn't a
    price you can take - the +490% "edge" of 2026-11-30 was such a leftover).
Every up/down change is logged and appended to data/owls_realtime_status.jsonl.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time

from . import owls_client

log = logging.getLogger("arb_bot.owls_realtime")

ON = os.getenv("OWLS_REALTIME", "1") != "0"
SPORTS = {"cricket", "mlb", "nba", "ncaab", "ncaaf", "nfl", "nhl", "soccer", "tennis", "wnba"}
DOWN_CHECK_S = 300
LIVE_S = float(os.getenv("OWLS_REALTIME_LIVE_S", "5"))
PREGAME_S = 60
MAX_LIVE_S = 30            # slowest live read, on a small request budget
CONFIRMED_LIVE_S = 60      # in play: a price not confirmed for this long isn't "real-time"
CONFIRMED_PRE_S = 900
STATUS_FILE = os.path.join(os.path.dirname(__file__), "..", "data", "owls_realtime_status.jsonl")
MAIN = {"h2h": "ml", "spreads": "sp", "totals": "ou"}

_lock = threading.Lock()
_state: dict = {}          # sport -> {"checked", "up", "body", "live", "changed", "note"}


def _stamp(x) -> float | None:
    """ISO string or epoch milliseconds/seconds -> epoch seconds."""
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        return float(x) / 1000 if x > 1e11 else float(x)
    from .owls_feed import _ts
    return _ts(x) if x else None


def interval(sport: str, live: bool) -> float:
    s = _state.get(sport) or {}
    if not s.get("up"):
        return DOWN_CHECK_S
    if not live:
        return PREGAME_S
    n = sum(1 for x in _state.values() if x.get("up") and x.get("live"))
    return min(MAX_LIVE_S, max(LIVE_S, 60 * max(1, n) / max(0.5, 0.4 * owls_client.allowed_per_minute())))


def usable(body: dict) -> bool:
    """Is this reply a running feed with games? Pure."""
    m = (body or {}).get("meta") or {}
    return bool(body and body.get("success") and isinstance(body.get("data"), list) and body["data"]
                and m.get("available") is not False and not (m.get("freshness") or {}).get("stale")
                and m.get("source") in ("pinnacle", "ps3838", None))


def _note_change(sport: str, up: bool, body: dict, now: float) -> None:
    m = (body or {}).get("meta") or {}
    log.warning("Owls real-time Pinnacle (%s) is %s", sport, "UP - using it" if up else "DOWN - back to the normal board")
    try:
        with open(STATUS_FILE, "a") as f:
            f.write(json.dumps({"t": round(now, 1), "sport": sport, "up": up, "source": m.get("source"),
                                "events": m.get("events"), "feed": m.get("feed")}) + "\n")
    except OSError:
        pass


def read(sport: str, live: bool, now: float | None = None) -> dict | None:
    """The feed's reply for a sport when it is up, else None. Reads at most every interval()."""
    now = time.time() if now is None else now
    if not ON or sport not in SPORTS:
        return None
    with _lock:
        s = _state.setdefault(sport, {"checked": 0.0, "up": None, "body": None, "live": False})
        s["live"] = live
        gap = interval(sport, live)
        if now - s["checked"] < gap:
            return s["body"] if s["up"] else None
        s["checked"] = now
    try:
        body = owls_client.get(f"/api/v1/{sport}/realtime", cache_s=max(1.0, gap - 0.5))
        up = usable(body)
    except Exception as e:  # noqa: BLE001 - never stops the board
        log.debug("owls realtime %s: %s", sport, e)
        return s["body"] if s["up"] else None       # its own timestamps say how old it is
    with _lock:
        was, s["up"], s["body"] = s["up"], up, body if up else None
    if up != was and (up or was):
        _note_change(sport, up, body, now)
    return s["body"]


def _event_for(rt: dict, events: list[dict], by_id: dict) -> dict | None:
    from .owls_books import find_game, same_team
    h, a = rt.get("home_team"), rt.get("away_team")
    if not h or not a:
        return None
    ev = by_id.get(rt.get("eventId"))
    if ev is not None:
        t = ev["teams"]
        return ev if same_team(h, t["home"]["names"]) and same_team(a, t["away"]["names"]) else None
    return find_game(a, h, _stamp(rt.get("commence_time")), events)


def _names(ev: dict, side: str) -> str:
    return ((ev.get("teams") or {}).get(side) or {}).get("names", {}).get("long")


def apply(league: str, events: list[dict], body: dict, now: float) -> dict:
    """Put the feed's Pinnacle prices on the board's events (in place). {set, removed, games}. Pure."""
    from . import owls_feed as of
    n = {"set": 0, "removed": 0, "games": 0}
    feed = ((body.get("meta") or {}).get("feed")) or {}
    by_id = {e["eventID"]: e for e in events}
    touched = []
    for rt in body.get("data") or []:
        if not isinstance(rt, dict):
            continue
        ev = _event_for(rt, events, by_id)
        if ev is None:
            continue
        phase, live = rt.get("phase"), bool(ev["status"]["live"])
        rt_live = phase in ("live", "suspended", "closed") or (phase is None and (rt.get("isLive") or rt.get("status") == "live"))
        if live and not rt_live:
            continue                       # a pre-match price for a game in play: never
        if rt_live and feed.get("stalled"):
            continue
        n["games"] += 1
        touched.append(ev)
        book = next((b for b in rt.get("bookmakers") or [] if b.get("key") in ("pinnacle", "ps3838", "pinnacle_mqtt")), None)
        fresh: dict = {}
        gone = set(MAIN.values()) if phase in ("suspended", "closed") else set()
        for m in (book or {}).get("markets") or []:
            bt = MAIN.get(m.get("key"))
            if bt is None or bt in gone:
                continue
            if m.get("suspended"):
                gone.add(bt)
                continue
            seen = max([t for t in (_stamp(m.get("last_seen")), _stamp(m.get("last_update"))) if t] or [0.0])
            if not seen or now - seen > (CONFIRMED_LIVE_S if rt_live else CONFIRMED_PRE_S) or seen > now + 60:
                continue
            if league in of.TENNIS and bt != "ml" or league in of.SOCCER and bt == "ml":
                continue                   # same limits as the board (tennis sets vs games, 3-way soccer)
            # the feed may spell the teams differently from the board: rename to the board's
            nm = {rt["home_team"]: _names(ev, "home"), rt["away_team"]: _names(ev, "away")}
            mk = {**m, "outcomes": [{**o, "name": nm.get(o.get("name"), o.get("name"))} for o in m.get("outcomes") or []]}
            iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(seen)) + f".{int(seen % 1 * 1000):03d}Z"
            of._add_market(fresh, "pinnacle", mk, _names(ev, "home"), _names(ev, "away"), iso, soccer=league in of.SOCCER)
        for odd_id, entry in fresh.items():
            cur = ev["odds"].setdefault(odd_id, {k: v for k, v in entry.items() if k != "byBookmaker"})
            cur.setdefault("byBookmaker", {})["pinnacle"] = {**entry["byBookmaker"]["pinnacle"], "realtime": True}
            n["set"] += 1
        for bt in gone:
            for side in ("home", "away") if bt in ("ml", "sp") else ("over", "under"):
                who = side if bt in ("ml", "sp") else "all"
                e = ev["odds"].get(f"points-{who}-game-{bt}-{side}")
                if e and (e.get("byBookmaker") or {}).pop("pinnacle", None) is not None:
                    n["removed"] += 1
    if touched:
        of.set_reference_lines(touched)
    return n


def overlay(league: str, events: list[dict], now: float | None = None) -> list[dict]:
    """Real-time Pinnacle onto these events when the feed is up. Returns `events`; never raises."""
    now = time.time() if now is None else now
    try:
        from . import owls_feed as of
        sport = of.SPORTS.get(league)
        if not ON or not events or not sport:
            return events
        body = read(sport, any(e["status"]["live"] for e in events), now)
        if body:
            n = apply(league, events, body, now)
            if sport in _state:
                _state[sport]["note"] = {league: n}
    except Exception:  # noqa: BLE001
        log.exception("owls realtime overlay failed")
    return events


def status(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    return {"on": ON, "up": sorted(k for k, s in _state.items() if s.get("up")),
            "down": sorted(k for k, s in _state.items() if s.get("up") is False),
            "checked_s": min([now - s["checked"] for s in _state.values() if s.get("checked")] or [None], key=lambda x: x or 0),
            "applied": {k: s.get("note") for k, s in _state.items() if s.get("note")}}
