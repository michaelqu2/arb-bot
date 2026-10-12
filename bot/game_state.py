"""
Live game state from Polymarket US event records (2026-10-11), for maker
mode's "only quote during a break in play" guard.

WHY: every maker fill so far (3 real, 2 paper) came 0.05-0.6s after posting,
the instant a score/break of serve moved the game - Kalshi re-prices first,
Polymarket a moment later, so the hedge is gone. A resting bid during a
natural break (halftime, between quarters, MLB mid/end of an inning) can't
be hit by a play landing mid-order.

There is no game-state WebSocket (the Polymarket US SDK only streams market
data / trades) and SportsGameOdds' key went inactive 2026-10-11, so this
polls each sport's events list (`period` / `live` fields, the same ones
ingest already reads once per rescan) every POLL_S seconds through
polymarket_client._events_list - which honors the shared rate-limit
circuit breaker, so this can never hammer Polymarket into a ban.

Period strings are not documented. Every distinct (sport, period) seen is
appended to data/game_periods_<date>.jsonl so the break patterns can be
checked against real values; `is_break()` only recognises explicit break
wording and treats anything else as "in play" (fail closed: no quote).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time

from . import config, polymarket_client

log = logging.getLogger("game_state")

POLL_S = 30.0
STALE_S = 90.0          # a state older than this is unknown -> not a break

SERIES = {
    "nfl": config.POLYMARKET_US_NFL_SERIES_ID,
    "cfb": config.POLYMARKET_US_CFB_SERIES_ID,
    "mlb": config.POLYMARKET_US_MLB_SERIES_ID,
    "atp": config.POLYMARKET_US_TENNIS_ATP_SERIES_ID,
    "wta": config.POLYMARKET_US_TENNIS_WTA_SERIES_ID,
}

# Explicit break wording only (2026-10-12: + tennis 'SUS' = suspended, seen live). Football: halftime / end of a quarter /
# breaks. Baseball: "Mid 5th" (between halves) and "End 5th". Anything
# unrecognised is treated as in play.
_BREAK_RE = re.compile(
    r"^(ht|half|halftime|half\s*time|end(\s|$|of)|mid(\s|$)|break|sus$|suspended|"
    r"end\s*q\d|end\s*\d|q\d\s*end|between)", re.I)


def is_break(period: str | None) -> bool:
    return bool(period) and bool(_BREAK_RE.match(period.strip()))


class GameStatePoller:
    def __init__(self, out_path: str | None = None, *, clock=time.time):
        self.clock = clock
        self.out_path = out_path
        self.lock = threading.Lock()
        self.by_market: dict[str, tuple] = {}   # market slug -> (period, live, ts)
        self.seen: set[tuple] = set()
        self.client = None

    def _record_period(self, sport: str, period: str, slug: str) -> None:
        key = (sport, period)
        if key in self.seen:
            return
        self.seen.add(key)
        log.warning("GAME PERIOD seen: %s %r (e.g. %s) -> break=%s", sport, period, slug,
                    is_break(period))
        if self.out_path:
            with open(self.out_path, "a") as f:
                f.write(json.dumps({"t": self.clock(), "sport": sport, "period": period,
                                    "event": slug, "is_break": is_break(period)}) + "\n")

    def ingest_events(self, sport: str, events: list[dict], now: float) -> None:
        with self.lock:
            for ev in events:
                period = (ev.get("period") or "").strip()
                live = bool(ev.get("live"))
                if period and period != "NS":
                    self._record_period(sport, period, ev.get("slug") or "")
                for m in ev.get("markets") or []:
                    slug = m.get("slug")
                    if slug:
                        self.by_market[slug] = (period, live, now)

    def poll_once(self) -> None:
        if self.client is None:
            from polymarket_us import PolymarketUS
            self.client = PolymarketUS()
        for sport, sid in SERIES.items():
            events = polymarket_client._events_list(
                self.client, {"seriesId": sid, "active": True, "closed": False, "limit": 100})
            self.ingest_events(sport, events, self.clock())

    def state(self, market_slug: str | None):
        with self.lock:
            st = self.by_market.get(market_slug or "")
        if st is None or self.clock() - st[2] > STALE_S:
            return None
        return st

    def in_break(self, market_slug: str | None) -> bool:
        st = self.state(market_slug)
        return st is not None and is_break(st[0])
