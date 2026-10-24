"""
Play-feed lead-time probe (2026-10-21, Michael: "can we not do the method of
these fastest trader where they see the play"). READ-ONLY - places no orders.

Question: does a FREE live-score feed ever tell us about a scoring play
BEFORE Kalshi's game-winner price moves? If it does, that gap is the window
fast traders use. If Kalshi always moves first, free feeds are useless for this.

Two logs, both on this server's clock (AWS Time Sync, sub-microsecond):
  data/play_probe_scores_<date>.jsonl  one line per score change we saw:
      sport, away, home, old/new score, t = when our poll received it
  data/play_probe_kalshi_<date>.jsonl  one line per change of a game-winner
      market's top of book: ticker, yes bid/ask, ts = Kalshi's own event time

Feeds (polled every config.PLAY_PROBE_POLL_S):
  * ESPN's public scoreboard (site.api.espn.com) for NBA, NFL, college
    football - one request per sport returns every game's live score.
    (cdn.nba.com, the NBA's own feed, refuses AWS addresses: 403.)
  * MLB Stats API linescore per live game (statsapi.mlb.com, MLB's own).

`python -m bot.play_probe` runs it; `python -m bot.play_probe --report`
compares the two logs (see `lead_times`).
"""
from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
import sys
import time

import requests

from . import config, kalshi_client

log = logging.getLogger("arb_bot.play_probe")

ESPN = {   # sport -> (ESPN path, Kalshi game-winner series)
    "nba": ("basketball/nba", "KXNBAGAME"),
    "nfl": ("football/nfl", "KXNFLGAME"),
    "cfb": ("football/college-football", "KXNCAAFGAME"),
}
MLB_SERIES = "KXMLBGAME"

# ESPN abbreviation -> Kalshi ticker code, only where they differ. A game
# whose codes can't be matched is skipped in the report, never guessed.
ALIASES = {
    "nba": {"UTAH": "UTA", "WSH": "WAS", "NO": "NOP", "NY": "NYK", "GS": "GSW", "SA": "SAS"},
    "nfl": {"WSH": "WAS", "JAX": "JAC"},
    "cfb": {},
    "mlb": {},
}


def _path(kind: str) -> str:
    folder = os.path.dirname(os.path.abspath(config.DB_PATH))
    return os.path.join(folder, time.strftime(f"play_probe_{kind}_%Y%m%d.jsonl"))


def _append(kind: str, rec: dict) -> None:
    try:
        with open(_path(kind), "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError as e:
        log.debug("could not write %s: %s", kind, e)


class ScorePoller:
    """Polls the free feeds and logs every score change of a live game."""

    def __init__(self, session=None, now=time.time):
        if session is None:
            session = requests.Session()
            session.headers["User-Agent"] = "Mozilla/5.0"
        self.s = session
        self.now = now
        self.last: dict = {}          # (sport, away, home) -> (away_score, home_score)
        self.mlb_live: dict = {}      # gamePk -> (away, home)
        self._mlb_checked = 0.0

    def poll_espn(self, sport: str) -> list:
        path, _ = ESPN[sport]
        params = {"groups": 80, "limit": 300} if sport == "cfb" else {}
        r = self.s.get(f"https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard",
                       params=params, timeout=5)
        r.raise_for_status()
        out = []
        for ev in r.json().get("events", []):
            comp = (ev.get("competitions") or [{}])[0]
            if (comp.get("status") or ev.get("status") or {}).get("type", {}).get("state") != "in":
                continue
            teams = {c.get("homeAway"): c for c in comp.get("competitors", [])}
            if "away" not in teams or "home" not in teams:
                continue
            away, home = teams["away"]["team"]["abbreviation"], teams["home"]["team"]["abbreviation"]
            score = (int(teams["away"].get("score") or 0), int(teams["home"].get("score") or 0))
            out.append((sport, away, home, score, (comp.get("status") or {}).get("displayClock"),
                        (comp.get("status") or {}).get("period")))
        return out

    def poll_mlb(self) -> list:
        t = self.now()
        if t - self._mlb_checked > 60:
            self._mlb_checked = t
            day = time.strftime("%Y-%m-%d", time.gmtime(t - 6 * 3600))   # US evening games
            r = self.s.get("https://statsapi.mlb.com/api/v1/schedule",
                           params={"sportId": 1, "date": day, "hydrate": "team"}, timeout=5).json()
            self.mlb_live = {g["gamePk"]: (g["teams"]["away"]["team"].get("abbreviation"),
                                           g["teams"]["home"]["team"].get("abbreviation"))
                             for d in r.get("dates", []) for g in d["games"]
                             if g["status"]["abstractGameState"] == "Live"}
        out = []
        for pk, (away, home) in self.mlb_live.items():
            ls = self.s.get(f"https://statsapi.mlb.com/api/v1/game/{pk}/linescore", timeout=5).json()
            score = (int(ls.get("teams", {}).get("away", {}).get("runs") or 0),
                     int(ls.get("teams", {}).get("home", {}).get("runs") or 0))
            out.append(("mlb", away, home, score, ls.get("inningState"), ls.get("currentInning")))
        return out

    def observe(self, rows) -> list:
        """Log rows whose score changed since the last poll; returns them."""
        changed = []
        t = self.now()
        for sport, away, home, score, clock, period in rows:
            key = (sport, away, home)
            prev = self.last.get(key)
            self.last[key] = score
            if prev is None or prev == score:
                continue
            rec = {"t": round(t, 3), "sport": sport, "away": away, "home": home,
                   "old": list(prev), "new": list(score), "clock": clock, "period": period}
            changed.append(rec)
            _append("scores", rec)
        return changed


def kalshi_tickers() -> list:
    out = []
    for series in [s for _, s in ESPN.values()] + [MLB_SERIES]:
        try:
            out += [m["ticker"] for m in kalshi_client.list_markets(series_ticker=series)]
        except Exception as e:  # noqa: BLE001
            log.warning("could not list %s: %s", series, e)
    return out


def _on_kalshi(book, event=None):
    ya, yb = book.yes_ask_cents(), book.best_yes_bid_cents()
    key = (ya, yb)
    if getattr(book, "_probe_last", None) == key:
        return
    book._probe_last = key
    now = time.time()
    # the first snapshot carries no Kalshi timestamp: fall back to receipt time
    _append("kalshi", {"ts": getattr(book, "exchange_ts_ms", None) or round(now * 1000), "t": round(now, 3),
                       "ticker": book.market_ticker, "ask": ya, "bid": yb})


async def run() -> None:
    from .kalshi_ws import KalshiOrderBookStream
    poller = ScorePoller()
    loop = asyncio.get_running_loop()
    while True:
        tickers = await loop.run_in_executor(None, kalshi_tickers)
        log.warning("play probe: watching %d Kalshi game-winner markets", len(tickers))
        stream = KalshiOrderBookStream(tickers, on_change=_on_kalshi)
        task = asyncio.ensure_future(stream.run())
        end = time.time() + 1800
        while time.time() < end:
            t0 = time.time()
            for fn in [lambda s=s: poller.poll_espn(s) for s in ESPN] + [poller.poll_mlb]:
                try:
                    rows = await loop.run_in_executor(None, fn)
                    for rec in poller.observe(rows):
                        log.info("SCORE %s %s@%s %s -> %s", rec["sport"], rec["away"], rec["home"],
                                 rec["old"], rec["new"])
                except Exception as e:  # noqa: BLE001 - a feed hiccup must not stop the probe
                    log.debug("feed poll failed: %r", e)
            await asyncio.sleep(max(0.0, config.PLAY_PROBE_POLL_S - (time.time() - t0)))
        stream.stop(); task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# ------------------------------------------------------------------ report
def kalshi_ticker_for(rec: dict, tickers) -> str | None:
    """The Kalshi game-winner ticker (home team's YES) for a score record, by
    matching both team codes in the event suffix; None when ambiguous."""
    al = ALIASES.get(rec["sport"], {})
    away, home = al.get(rec["away"], rec["away"]), al.get(rec["home"], rec["home"])
    hits = [t for t in tickers if t.rsplit("-", 1)[-1] == home and t.split("-")[1].endswith(away + home)]
    if len(hits) > 1:
        # same teams on several days (a playoff series): keep the one whose
        # ticker date ("26OCT23...") is the play's date in Eastern time
        from datetime import datetime
        from zoneinfo import ZoneInfo
        day = datetime.fromtimestamp(rec["t"], ZoneInfo("America/New_York")).strftime("%y%b%d").upper()
        hits = [t for t in hits if t.split("-")[1].startswith(day)]
    return hits[0] if len(hits) == 1 else None


def lead_times(scores, ticks, window_s: float = 30.0, move_cents: int = 3):
    """For each score change, when did that game's Kalshi price first move?
    Baseline = the home team's yes mid just before (t - window). The first
    tick within [t - window, t + window] whose mid differs by >= move_cents
    is the market's reaction. lead = reaction time - our receipt time:
    positive means the free feed told us FIRST (by that many seconds)."""
    by_ticker = {}
    for k in ticks:
        if k.get("ts") and k.get("ask") is not None and k.get("bid") is not None:
            by_ticker.setdefault(k["ticker"], []).append((k["ts"] / 1000.0, (k["ask"] + k["bid"]) / 2))
    for v in by_ticker.values():
        v.sort()
    tickers = list(by_ticker)
    out = []
    for rec in scores:
        tk = kalshi_ticker_for(rec, tickers)
        if not tk:
            out.append({**rec, "lead_s": None, "why": "no matching Kalshi market"})
            continue
        series = by_ticker[tk]
        t = rec["t"]
        before = [m for ts, m in series if ts <= t - window_s]
        if not before:
            out.append({**rec, "ticker": tk, "lead_s": None, "why": "no price before the play"})
            continue
        base = before[-1]
        move = next((ts for ts, m in series if t - window_s < ts <= t + window_s and abs(m - base) >= move_cents), None)
        out.append({**rec, "ticker": tk, "lead_s": None if move is None else round(move - t, 2),
                    "why": None if move is not None else "price didn't move"})
    return out


def report(day: str | None = None) -> None:
    day = day or time.strftime("%Y%m%d")
    folder = os.path.dirname(os.path.abspath(config.DB_PATH))
    load = lambda kind: [json.loads(l) for f in glob.glob(os.path.join(folder, f"play_probe_{kind}_{day}.jsonl")) for l in open(f)]
    res = lead_times(load("scores"), load("kalshi"))
    got = sorted(r["lead_s"] for r in res if r["lead_s"] is not None)
    print(f"score changes {len(res)}, matched with a price move {len(got)}")
    for why in sorted({r['why'] for r in res if r['why']}):
        print(f"  skipped ({why}): {sum(1 for r in res if r['why'] == why)}")
    if got:
        ahead = [x for x in got if x > 0]
        print(f"  feed AHEAD of Kalshi: {len(ahead)} ({100 * len(ahead) // len(got)}%)"
              f"  median lead {got[len(got) // 2]:+.1f}s  best {got[-1]:+.1f}s  worst {got[0]:+.1f}s")
        by = {}
        for r in res:
            if r["lead_s"] is not None:
                by.setdefault(r["sport"], []).append(r["lead_s"])
        for sp, v in sorted(by.items()):
            v.sort()
            print(f"  {sp}: n={len(v)} ahead={sum(1 for x in v if x > 0)} median {v[len(v) // 2]:+.1f}s")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("kalshi_ws").setLevel(logging.WARNING)
    if "--report" in sys.argv:
        report(sys.argv[sys.argv.index("--report") + 1] if len(sys.argv) > sys.argv.index("--report") + 1 else None)
    else:
        asyncio.run(run())
