"""Live Kalshi recorder - read-only, no orders (2026-12-02).

Michael: "yes. also 3 looks promising. also what about the overshooting adjustment". One recording
answers three live questions:
  1. side-market lag: after a game's moneyline jumps, how long do its OTHER Kalshi markets
     (spreads, totals, team totals, quarters/halves, player props) take to catch up - and could
     you buy at the old price meanwhile?
  2. overshooting: after a jump, does the moneyline go too far and partly come back?
  3. resting orders during breaks: a bid resting at/near the best price while the game is
     stopped (timeout, end of quarter, halftime) - would it fill, would it be picked off, and
     what share of the visible resting size would it have been (reward estimate)?

Every OPEN Kalshi market of every game in progress (NBA, NHL, NCAAB, NFL, NCAAF; game lines from
bot/kalshi_map.GAME_SPECS + player props from PROP_SERIES) is streamed through the same
orderbook_delta + trade WebSocket the arb bots use. A game is "in progress" from 10 min before its
Kalshi milestone start until 5 h after. Files (UTC date, gzip - read with zcat / gzip.open), data/live_rec/:
  book_<d>.jsonl.gz  one line per change of a market's top of book:
                   t (our clock), k ticker, b best yes bid c, a best yes ask c, bq/aq sizes there,
                   bd/ad resting size within 3c of the best bid / best ask (both sides).
                   Every price change is written; a size-only change at most once per SIZE_ONLY_S.
  trade_<d>.jsonl.gz every real fill: t, k, p yes price $, n contracts, s taker side
  espn_<d>.jsonl.gz  every change of a game's state on ESPN's free scoreboard (polled every
                   ESPN_POLL_S): period, clock, status (e.g. "End of 2nd Quarter", "Halftime"),
                   scores, ESPN abbreviations + our guess at the Kalshi game key
  meta_<d>.jsonl.gz  once per market: series, event, game key, league, kind, strike, rules text
`python -m bot.live_rec` runs it (kept up by tools/keep_ev_running.sh).
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

from . import kalshi_map
from .kalshi_ws import KalshiOrderBookStream
from .rest_paper import SHARP_MOVE, RestSim, settle as rest_settle
MOVE_LAB_DB = os.getenv("MOVE_LAB_DB", os.path.join(os.path.dirname(__file__), "..", "data", "move_lab.db"))

log = logging.getLogger("arb_bot.live_rec")
B = "https://api.elections.kalshi.com/trade-api/v2"
OUT = os.path.join(os.path.dirname(__file__), "..", "data", "live_rec")
LEAGUES = ("NBA", "NHL", "NCAAB", "NFL", "NCAAF")
ESPN = {"NBA": "basketball/nba", "NHL": "hockey/nhl",
        "NCAAB": "basketball/mens-college-basketball?groups=50&limit=400",
        "NFL": "football/nfl", "NCAAF": "football/college-football?groups=80&limit=400"}
# ESPN abbreviation -> Kalshi code where they differ (bot/play_probe.py's list + NHL)
ALIASES = {"NBA": {"UTAH": "UTA", "WSH": "WAS", "NO": "NOP", "NY": "NYK", "GS": "GSW", "SA": "SAS"},
           "NFL": {"WSH": "WAS", "JAX": "JAC"},
           "NHL": {"NJ": "NJD", "SJ": "SJS", "LA": "LAK", "UTAH": "UTA"},
           "NCAAB": {"TA&M": "TXAM", "UL": "ULL", "APSU": "PEAY"}}
ROSTER_S = 180
ESPN_POLL_S = 5
PRE_S, POST_S = 6 * 3600, 5 * 3600     # 6 h before the start since 2026-12-03 (bot/rest_paper.py rests pre-game too)
MAX_TICKERS = 8000
DEPTH_C = 3
SIZE_ONLY_S = 5.0
ET = ZoneInfo("America/New_York")
S = requests.Session()


def _get(path, **params):
    for attempt in range(4):
        try:
            r = S.get(B + path, params={k: v for k, v in params.items() if v is not None}, timeout=30)
        except requests.RequestException:
            time.sleep(2 + 2 * attempt)
            continue
        if r.status_code == 429:
            time.sleep(2 + 3 * attempt)
            continue
        return r.json() if r.status_code == 200 else None
    return None


def game_key(event_ticker: str) -> str:
    return event_ticker.split("-", 1)[1] if "-" in event_ticker else event_ticker


def _iso(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


class Files:
    def __init__(self):
        os.makedirs(OUT, exist_ok=True)
        self._f: dict = {}
        self._flushed = 0.0

    def write(self, kind: str, rec: dict) -> None:
        d = datetime.now(timezone.utc).strftime("%Y%m%d")
        key = (kind, d)
        f = self._f.get(key)
        if f is None:
            for k in [k for k in self._f if k[0] == kind]:
                self._f.pop(k).close()
            f = self._f[key] = gzip.open(os.path.join(OUT, f"{kind}_{d}.jsonl.gz"), "at", compresslevel=6)
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        now = time.time()
        if now - self._flushed > 5:           # whole lines reach the disk every few seconds
            for g in self._f.values():
                g.flush()
            self._flushed = now


class Recorder:
    def __init__(self):
        self.files = Files()
        self.start_of: dict = {}           # game key -> milestone start ts (or None)
        self.meta_done: set = set()
        self.last_top: dict = {}
        self.stream: KalshiOrderBookStream | None = None
        self.stream_task = None
        self.tickers: set = set()
        self.sim = RestSim() if os.getenv("REST_PAPER", "1") != "0" else None    # paper resting orders (no orders sent)
        self.game_state: dict = {}           # Kalshi game key -> (ESPN status text, when we saw it)
        if self.sim:
            self.sim.note_fn = self.note_for

    # --- roster ---------------------------------------------------------------------------
    def series(self):
        for lg in LEAGUES:
            for ser, (kind, per) in kalshi_map.GAME_SPECS.get(lg, {}).items():
                yield lg, ser, f"{kind}:{per}"
            for ser in kalshi_map.PROP_SERIES.get(lg, {}):
                yield lg, ser, "prop"

    def _start(self, events):
        for ev in events:
            j = _get("/milestones", related_event_ticker=ev, limit=5) or {}
            ts = [_iso(m.get("start_date")) for m in j.get("milestones") or []
                  if ev in (m.get("related_event_tickers") or []) + (m.get("primary_event_tickers") or [])]
            ts = [t for t in ts if t]
            if ts:
                return min(ts)
        return None

    def roster(self) -> list:
        """Tickers of every open market of every game in progress (blocking)."""
        now = time.time()
        by_game: dict = {}
        for lg, ser, kind in self.series():
            cur = None
            while True:
                j = _get("/markets", series_ticker=ser, status="open", limit=1000, cursor=cur)
                if not j:
                    break
                for m in j.get("markets") or []:
                    g = game_key(m["event_ticker"])
                    by_game.setdefault(g, []).append((lg, ser, kind, m))
                cur = j.get("cursor")
                if not cur:
                    break
        live = []
        for g, ms in by_game.items():
            if g not in self.start_of or self.start_of[g] is None:
                ml = [m["event_ticker"] for lg, ser, kind, m in ms if kind == "ml:game"]
                self.start_of[g] = self._start(ml + list({m["event_ticker"] for *_, m in ms})[:2])
            st = self.start_of[g]
            if st and st - PRE_S <= now <= st + POST_S:
                live.append((g, ms))
        out = []
        for g, ms in live:
            ms.sort(key=lambda x: x[2] == "prop")          # game lines first
            for lg, ser, kind, m in ms:
                if m["ticker"] not in self.meta_done:
                    self.meta_done.add(m["ticker"])
                    self.files.write("meta", {"k": m["ticker"], "series": ser, "event": m["event_ticker"], "game": g,
                                              "lg": lg, "kind": kind, "start": self.start_of[g],
                                              "strike": m.get("floor_strike"), "sub": m.get("yes_sub_title"),
                                              "rules": (m.get("rules_primary") or "")[:300]})
                out.append(m["ticker"])
                if self.sim:
                    self.sim.set_meta(m["ticker"], g, self.start_of[g], lg, "prop" if kind == "prop" else kind.split(":")[0])
        return out[:MAX_TICKERS]

    # --- stream ---------------------------------------------------------------------------
    def on_change(self, book, event):
        if event == "trade":
            return
        if self.sim:
            try:
                self.sim.on_book(book)
            except Exception:  # noqa: BLE001 - the simulation must never stop the recording
                log.exception("rest sim book")
        bid, ask = book.best_yes_bid_cents(), book.yes_ask_cents()
        bq = book.yes.get(bid) if bid is not None else None
        aq = book.no.get(100 - ask) if ask is not None else None
        top = (bid, ask, bq, aq)
        prev = self.last_top.get(book.market_ticker)
        now = time.time()
        if prev and prev[0] == top:
            return
        # every price change is written; a size-only change at most once per SIZE_ONLY_S per market
        if prev and prev[0][:2] == top[:2] and now - prev[1] < SIZE_ONLY_S:
            return
        self.last_top[book.market_ticker] = (top, now)
        bd = sum(q for p, q in book.yes.items() if bid is not None and p >= bid - DEPTH_C)
        ad = sum(q for p, q in book.no.items() if ask is not None and 100 - p <= ask + DEPTH_C)
        self.files.write("book", {"t": round(time.time(), 3), "k": book.market_ticker, "b": bid, "a": ask,
                                  "bq": bq, "aq": aq, "bd": round(bd, 2), "ad": round(ad, 2)})

    def on_trade(self, raw):
        if self.sim:
            try:
                self.sim.on_trade(raw)
            except Exception:  # noqa: BLE001
                log.exception("rest sim trade")
        self.files.write("trade", {"t": round(time.time(), 3), "k": raw.get("market_ticker"),
                                   "p": raw.get("yes_price_dollars"), "n": raw.get("count_fp") or raw.get("count"),
                                   "s": raw.get("taker_side"), "ts": raw.get("ts")})

    async def restart_stream(self, tickers):
        rec = self

        class Stream(KalshiOrderBookStream):
            def _on_trade(self, m):
                rec.on_trade(m.get("msg", {}))
                super()._on_trade(m)

        old, old_task = self.stream, self.stream_task
        self.stream = Stream(tickers, on_change=self.on_change)
        self.stream_task = asyncio.ensure_future(self.stream.run())
        self.tickers = set(tickers)
        if old:
            await asyncio.sleep(5)          # let the new one subscribe first
            old.stop()
            if old_task:
                old_task.cancel()

    async def roster_loop(self):
        while True:
            try:
                tickers = await asyncio.to_thread(self.roster)
                new = set(tickers) - self.tickers
                gone = self.tickers - set(tickers)
                if new or (gone and len(gone) > 200):
                    log.info("roster: %d markets in %d live games (+%d new, -%d gone)", len(tickers),
                             len({t.split('-')[1] for t in tickers if '-' in t}), len(new), len(gone))
                    if tickers:
                        await self.restart_stream(tickers)
                    if self.sim:
                        self.sim.drop_missing(set(tickers))
                    elif self.stream:
                        self.stream.stop()
                        self.stream, self.tickers = None, set()
            except Exception:  # noqa: BLE001
                log.exception("roster failed")
            await asyncio.sleep(ROSTER_S)

    # --- ESPN -----------------------------------------------------------------------------
    def espn_once(self, last: dict):
        for lg, path in ESPN.items():
            base, _, q = path.partition("?")
            try:
                j = requests.get(f"https://site.api.espn.com/apis/site/v2/sports/{base}/scoreboard" + (f"?{q}" if q else ""),
                                 timeout=10).json()
            except Exception:  # noqa: BLE001
                continue
            for e in j.get("events") or []:
                st = e.get("status") or {}
                ty = st.get("type") or {}
                if ty.get("state") != "in" and not (ty.get("state") == "post" and last.get(e.get("id"), {}).get("state") == "in"):
                    continue
                comp = (e.get("competitions") or [{}])[0]
                side = {c.get("homeAway"): c for c in comp.get("competitors") or []}
                ab = {h: ((side.get(h) or {}).get("team") or {}).get("abbreviation") for h in ("away", "home")}
                al = ALIASES.get(lg, {})
                day = datetime.fromtimestamp(_iso(e.get("date")) or time.time(), ET).strftime("%y%b%d").upper()
                key = f"{day}{al.get(ab['away'], ab['away'])}{al.get(ab['home'], ab['home'])}"
                rec = {"lg": lg, "id": e.get("id"), "key": key, "away": ab["away"], "home": ab["home"],
                       "as": (side.get("away") or {}).get("score"), "hs": (side.get("home") or {}).get("score"),
                       "per": st.get("period"), "clock": st.get("displayClock"), "state": ty.get("state"),
                       "desc": ty.get("description"), "detail": ty.get("shortDetail")}
                sig = {k: rec[k] for k in ("as", "hs", "per", "clock", "state", "desc")}
                self.game_state[key] = (f"{rec['detail'] or rec['desc'] or ''}", time.time())
                if last.get(e.get("id")) != sig:
                    last[e.get("id")] = sig
                    self.files.write("espn", {"t": round(time.time(), 3), **rec})

    async def espn_loop(self):
        last: dict = {}
        while True:
            try:
                await asyncio.to_thread(self.espn_once, last)
            except Exception:  # noqa: BLE001
                log.exception("espn poll failed")
            await asyncio.sleep(ESPN_POLL_S)

    def note_for(self, game: str) -> str | None:
        """What ESPN's scoreboard says about this game right now ('Halftime', 'End of 2nd Quarter', '5:12 - 3rd'),
        if seen in the last 30 s - tags in-game paper orders as placed during a break or in play."""
        st = self.game_state.get(game)
        return st[0] if st and time.time() - st[1] <= 30 else None

    def sharp_moves(self, last_id: int) -> tuple[int, list]:
        """New Pinnacle moves toward the over on Kalshi markets, from the book-move recorder (data/move_lab.db,
        read-only) - the trigger for bot/rest_paper.RestSim.sharp_move."""
        import sqlite3
        try:
            c = sqlite3.connect(f"file:{MOVE_LAB_DB}?mode=ro", uri=True, timeout=5)
            c.row_factory = sqlite3.Row
            if last_id < 0:                      # start from now: moves already in the file are history
                return (c.execute("SELECT COALESCE(MAX(id), 0) FROM moves").fetchone()[0], [])
            rows = [dict(r) for r in c.execute("SELECT id, ref, book, kind, d, v0, v1, k0, mid, width, others FROM moves WHERE id > ? "
                                                "AND venue = 'kalshi' AND (book LIKE 'pinnacle%' OR book IN ('fanduel', 'fanduel_owls')) "
                                                "AND ABS(d) >= ? ORDER BY id", (last_id, SHARP_MOVE))]
            top = c.execute("SELECT COALESCE(MAX(id), ?) FROM moves", (last_id,)).fetchone()[0]
        except Exception:  # noqa: BLE001 - the move recorder may be busy; try again next time
            return last_id, []
        for r in rows:
            try:
                r["others"] = json.loads(r["others"] or "{}")
            except ValueError:
                r["others"] = {}
        return top, rows

    async def sim_loop(self):
        last_settle, last_move = 0.0, -1
        while self.sim:
            try:
                last_move, moves = await asyncio.to_thread(self.sharp_moves, last_move)
                for mv in moves:
                    fd = mv.get("book") in ("fanduel", "fanduel_owls")
                    res = self.sim.follow_move(mv) if fd else self.sim.sharp_move(mv)
                    what = {k: v for k, v in res.items() if v not in ("skip", "outside the window") and k != "all"}
                    if what:
                        log.info("%s move %s %+.1f pts: %s", "FanDuel" if fd else "sharp", mv["ref"], 100 * mv["d"], what)
                self.sim.tick()
                if time.time() - last_settle > 600:
                    last_settle = time.time()
                    await asyncio.to_thread(rest_settle)
                    log.info("rest sim: %s", self.sim.status())
            except Exception:  # noqa: BLE001
                log.exception("rest sim tick")
            await asyncio.sleep(2)

    async def run(self):
        await asyncio.gather(self.roster_loop(), self.espn_loop(), self.sim_loop())


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    log.info("live recorder started (read-only)")
    asyncio.run(Recorder().run())


if __name__ == "__main__":
    main()
