"""Favorite-longshot check on Kalshi sports (2026-12-02, read-only).

Michael: "explain the favorite-longshot more and start them". Research on 300k+ Kalshi contracts
(Bürgi & Deng) found cheap contracts win less often than their price says and expensive ones
slightly more often. Does that hold on the SPORTS markets we can trade, after Kalshi's fee, and is
it big enough to be a strategy?

For a random sample of finished Kalshi sports markets (game winners, spreads, totals, team totals,
tennis matches, player props; last DAYS days):
  - the game's real start (Kalshi milestones `start_date`),
  - the market's yes bid/ask at two moments: ~60 min before the start and the last minute before
    it (1-minute candles),
  - the result.
Each market gives TWO buys at each moment: YES at the yes ask, NO at 1 - yes bid. Each buy is
graded: did it win, return per $1 after Kalshi's taker fee 0.07 x P x (1-P) per contract.
The report buckets buys by price paid and shows win rate vs. price and return per $1, with the
range counted per GAME (one game's markets all ride on the same result). A "maker" line also
shows buying at the BID (resting order, no fee on props) - an upper bound, since a resting order
isn't always filled.

    python tools/fav_longshot.py fetch [--days 60] [--per-series 500]   # resumable
    python tools/fav_longshot.py report
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
from bot import kalshi_map  # noqa: E402

B = "https://api.elections.kalshi.com/trade-api/v2"
OUT = os.path.join(ROOT, "data", "fav_longshot")
ROWS = os.path.join(OUT, "markets.jsonl")
S = requests.Session()
_lock = threading.Lock()
_last = [0.0]
GAP = 0.15                       # ~6-7 requests a second; other collectors share Kalshi's limit


def get(path, **params):
    for attempt in range(6):
        with _lock:
            w = GAP - (time.time() - _last[0])
            if w > 0:
                time.sleep(w)
            _last[0] = time.time()
        try:
            r = S.get(B + path, params={k: v for k, v in params.items() if v is not None}, timeout=30)
        except requests.RequestException:
            time.sleep(2 + 2 * attempt)
            continue
        if r.status_code == 429:
            time.sleep(2 + 3 * attempt)
            continue
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            return None
        return r.json()
    return None


def series_list():
    out = {}
    for lg, specs in kalshi_map.GAME_SPECS.items():
        for ser, (kind, per) in specs.items():
            if per == "game" and kind in ("ml", "ou", "sp", "tt"):
                out[ser] = f"{lg} {kind}"
    for lg, specs in kalshi_map.PROP_SERIES.items():
        for ser in specs:
            out[ser] = f"{lg} prop"
    for ser in ("KXATPMATCH", "KXWTAMATCH", "KXATPCHALLENGERMATCH"):
        out[ser] = "tennis ml"
    return out


def iso(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


_start: dict = {}


def start_of(event):
    if event not in _start:
        j = get("/milestones", related_event_ticker=event, limit=5) or {}
        ts = [iso(m.get("start_date")) for m in j.get("milestones") or []
              if event in (m.get("related_event_tickers") or []) + (m.get("primary_event_tickers") or [])]
        ts = [t for t in ts if t]
        _start[event] = min(ts) if ts else None
    return _start[event]


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


IN_GAME = (20, 45, 70, 95, 120, 150)     # minutes after the start ('g20' ...)
END_GUARD_S = 15 * 60                     # in-game prices only while >= 15 min before the market closed


def quotes(series, ticker, start, close):
    """{'m60', 'm1', 'g20' ... 'g150': (bid, ask)} from 1-minute candles: before the start, and
    in-game at fixed minutes after it - only while the market was still at least END_GUARD_S from
    closing (after a game ends Kalshi sits at ~1c/99c with the result known; those minutes would
    fake a favorite edge)."""
    j = get(f"/series/{series}/markets/{ticker}/candlesticks",
            start_ts=int(start - 70 * 60), end_ts=int(start + 160 * 60), period_interval=1) or {}
    out = {}
    for c in j.get("candlesticks") or []:
        end = int(c["end_period_ts"])
        bid = _num((c.get("yes_bid") or {}).get("close_dollars"))
        ask = _num((c.get("yes_ask") or {}).get("close_dollars"))
        if bid is None or ask is None or ask <= 0 or ask >= 1 or ask < bid:
            continue
        if end <= start - 55 * 60:
            out["m60"] = (bid, ask)          # last candle ending >= 55 min before the start
        if end <= start:
            out["m1"] = (bid, ask)
        for g in IN_GAME:
            t = start + g * 60
            if t - 60 < end <= t and close and end < close - END_GUARD_S:
                out[f"g{g}"] = (bid, ask)
    return out


def fetch(days, per_series, seed, only=None):
    os.makedirs(OUT, exist_ok=True)
    done = set()
    if os.path.exists(ROWS):
        for line in open(ROWS):
            try:
                done.add(json.loads(line)["ticker"])
            except Exception:
                pass
    rnd = random.Random(seed)
    f = open(ROWS, "a")
    pool = ThreadPoolExecutor(6)
    for ser, label in series_list().items():
        if only and ser not in only:
            continue
        ms, cur = [], None
        while True:
            j = get("/markets", series_ticker=ser, status="settled", limit=1000, cursor=cur,
                    min_close_ts=int(time.time() - days * 86400))
            if not j:
                break
            ms += [m for m in j.get("markets", []) if m.get("result") in ("yes", "no")]
            cur = j.get("cursor")
            if not cur or len(ms) > 20000:
                break
        rnd.shuffle(ms)
        ms = [m for m in ms if m["ticker"] not in done][:per_series]

        def one(m):
            st = start_of(m["event_ticker"])
            if not st:
                return None
            q = quotes(ser, m["ticker"], st, iso(m.get("close_time")))
            if not q:
                return None
            return {"ticker": m["ticker"], "event": m["event_ticker"], "series": ser, "label": label,
                    "start": st, "close": iso(m.get("close_time")), "result": m["result"], **{k: list(v) for k, v in q.items()}}

        n = 0
        for row in pool.map(one, ms):
            if row:
                f.write(json.dumps(row) + "\n")
                n += 1
        f.flush()
        print(f"{ser:24} {label:12} settled {len(ms):5} sampled, {n} with prices", flush=True)


# --- report -----------------------------------------------------------------------------

def fee(p):
    return 0.07 * p * (1 - p)


def buys(rows, when, maker=False):
    """(event, label, price, won, return per $1) for the YES and NO buy of each market."""
    out = []
    for r in rows:
        q = r.get(when)
        if not q:
            continue
        bid, ask = q
        for side, price in (("yes", bid if maker else ask), ("no", 1 - ask if maker else 1 - bid)):
            if not 0.01 <= price <= 0.99:
                continue
            won = (r["result"] == side)
            cost = price + (0 if maker else fee(price))
            out.append((r["event"], r["label"], price, won, (1.0 if won else 0.0) / cost - 1))
    return out


def table(bs, title):
    print(title)
    print("  price paid    buys games  avg price  won    return per $1 (95% range, by game)")
    edges = (0, .05, .10, .20, .35, .50, .65, .80, .90, .95, 1.0)
    for lo, hi in zip(edges, edges[1:]):
        b = [x for x in bs if lo <= x[2] < hi]
        if len(b) < 10:
            continue
        g = defaultdict(list)
        for x in b:
            g[x[0]].append(x[4])
        m = sum(x[4] for x in b) / len(b)
        se = math.sqrt(sum((sum(v) - m * len(v)) ** 2 for v in g.values())) / len(b)
        print(f"  {lo:4.2f}-{hi:4.2f}  {len(b):6} {len(g):5}   {sum(x[2] for x in b) / len(b):6.3f}  "
              f"{sum(x[3] for x in b) / len(b):6.3f}   {m:+6.1%} ({m - 1.96 * se:+.1%} .. {m + 1.96 * se:+.1%})")


def report():
    rows = [json.loads(line) for line in open(ROWS)]
    print(f"{len(rows)} finished markets, {len({r['event'] for r in rows})} games")
    for when, name in (("m60", "~60 min before the start"), ("m1", "last minute before the start")):
        table(buys(rows, when), f"\nBUY AT THE ASK (taker, after fee) - {name}")
    ing = []
    for r in rows:
        for g in IN_GAME:
            if r.get(f"g{g}"):
                ing += buys([{**r, "now": r[f"g{g}"]}], "now")
    table(ing, "\nIN-GAME, BUY AT THE ASK (taker, after fee) - every 20/45/70/95/120/150 min mark the market was still >15 min from closing")
    table(buys(rows, "m1", maker=True), "\nBUY AT THE BID (resting order, no fee) - last minute (upper bound: not every bid fills)")
    groups = defaultdict(list)
    for r in rows:
        groups[r["label"].split()[-1] if "prop" not in r["label"] else "prop"].append(r)
    for k, rs in sorted(groups.items()):
        table(buys(rs, "m1"), f"\nBY TYPE: {k} - ask, last minute")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("fetch", "report"))
    ap.add_argument("--days", type=float, default=60)
    ap.add_argument("--per-series", type=int, default=500)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--series", help="comma-separated series tickers (default: every series)")
    a = ap.parse_args()
    if a.cmd == "fetch":
        fetch(a.days, a.per_series, a.seed, set(a.series.split(",")) if a.series else None)
    report()
