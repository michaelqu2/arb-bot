"""Kalshi combos (parlays): are buyers overpaying, and by how much? (2026-12-02, read-only)

Michael: "focus on the combo features on polymarket/kalshi and see if they can be beaten".
Every combo fill is public (GET /markets/trades, tickers KXMVE*), and each combo market lists
its legs (mve_selected_legs) and, once settled, its result. For a sample of past fills this
records:
  - the price paid (yes_price, taker side)
  - each leg's Kalshi bid/ask midpoint in the minute of the fill (1-minute candlesticks)
  - "independent fair" = product of the legs' mids (each leg's side taken into account) -
    right only if the legs are unrelated; same-game legs are reported separately
  - the combo's own result (settled markets only)
Output: data/combo_study/fills.jsonl (one row per fill), then `--report` summarises
price paid vs independent fair vs how often it actually won, by legs / same-game / price.

    python tools/combo_study.py --days-ago 3 --hours 60 --windows 40     # collect
    python tools/combo_study.py --report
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
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict

import requests

B = "https://api.elections.kalshi.com/trade-api/v2"
OUT = os.path.join(os.path.dirname(__file__), "..", "data", "combo_study")
FILLS = os.path.join(OUT, "fills.jsonl")
S = requests.Session()
_last = [0.0]
_lock = threading.Lock()
POOL = ThreadPoolExecutor(8)


def get(path, **params):
    for attempt in range(5):
        with _lock:   # at most ~14 requests a second across all threads
            wait = 0.07 - (time.time() - _last[0])
            if wait > 0:
                time.sleep(wait)
            _last[0] = time.time()
        try:
            r = S.get(B + path, params={k: v for k, v in params.items() if v is not None}, timeout=30)
        except requests.RequestException:
            time.sleep(2 + attempt * 2)
            continue
        if r.status_code == 429:
            time.sleep(2 + attempt * 3)
            continue
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()
    return None


def mid_of(c):
    """Midpoint of a candle's closing bid/ask (dollars), else None."""
    def num(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None
    bid = num((c.get("yes_bid") or {}).get("close_dollars"))
    ask = num((c.get("yes_ask") or {}).get("close_dollars"))
    if bid is None or ask is None or ask <= 0 or ask < bid:
        return None, None, None
    return (bid + ask) / 2, bid, ask


_market_cache: dict = {}
_candle_cache: dict = {}


def market(t):
    if t not in _market_cache:
        j = get(f"/markets/{t}")
        _market_cache[t] = (j or {}).get("market")
    return _market_cache[t]


def leg_quote(leg_ticker, ts):
    """(mid, bid, ask) of the leg's YES in the minute that contains ts."""
    series = leg_ticker.split("-")[0]
    minute = int(ts // 60 * 60)
    key = (leg_ticker, minute // 3600)
    if key not in _candle_cache:
        h0 = minute // 3600 * 3600
        j = get(f"/series/{series}/markets/{leg_ticker}/candlesticks",
                start_ts=h0 - 120, end_ts=h0 + 3600 + 60, period_interval=1)
        _candle_cache[key] = {int(c["end_period_ts"]): c for c in (j or {}).get("candlesticks", [])}
    cs = _candle_cache[key]
    # the candle that ends at the end of the fill's minute; else the latest one before it
    best = None
    for end in sorted(cs):
        if end <= minute + 60:
            best = cs[end]
    return mid_of(best) if best else (None, None, None)


def collect(days_ago: float, hours: float, windows: int, win_s: int, max_fills: int, seed: int):
    os.makedirs(OUT, exist_ok=True)
    seen = set()
    if os.path.exists(FILLS):
        for line in open(FILLS):
            try:
                seen.add(json.loads(line)["trade_id"])
            except Exception:
                pass
    rnd = random.Random(seed)
    end = time.time() - days_ago * 86400 + hours * 3600
    start = time.time() - days_ago * 86400
    n_out = 0
    f = open(FILLS, "a")
    for w in range(windows):
        t0 = int(start + rnd.random() * (end - start - win_s))
        cur, trades = None, []
        while True:
            j = get("/markets/trades", limit=1000, min_ts=t0, max_ts=t0 + win_s, cursor=cur)
            if not j:
                break
            trades += j.get("trades", [])
            cur = j.get("cursor")
            if not cur or len(trades) > 20000:
                break
        combos = [x for x in trades if x["ticker"].startswith("KXMVE") and x["trade_id"] not in seen]
        rnd.shuffle(combos)
        combos = combos[: max(1, max_fills // windows)]
        print(f"window {w + 1}/{windows} {time.strftime('%m-%d %H:%M', time.gmtime(t0))}Z: "
              f"{len(trades)} trades, sampling {len(combos)} combo fills", flush=True)
        for x in combos:
            m = market(x["ticker"])
            if not m or not m.get("mve_selected_legs"):
                continue
            ts = time.mktime(time.strptime(x["created_time"][:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
            def one(lg):
                mid, bid, ask = leg_quote(lg["market_ticker"], ts)
                lm = market(lg["market_ticker"]) or {}
                return ({"ticker": lg["market_ticker"], "event": lg["event_ticker"], "side": lg["side"],
                             "yes_mid": mid, "yes_bid": bid, "yes_ask": ask, "result": lm.get("result"),
                             "status": lm.get("status")})
            legs = list(POOL.map(one, m["mve_selected_legs"]))   # a leg's requests run side by side
            row = {"trade_id": x["trade_id"], "ticker": x["ticker"], "ts": ts, "created": x["created_time"],
                   "price": float(x["yes_price_dollars"]), "count": float(x.get("count_fp") or 0),
                   "taker_side": x.get("taker_side"), "result": m.get("result"), "status": m.get("status"),
                   "collection": m.get("mve_collection_ticker"), "legs": legs}
            f.write(json.dumps(row) + "\n")
            f.flush()
            seen.add(x["trade_id"])
            n_out += 1
    print(f"saved {n_out} fills -> {FILLS}")


# --- report ---------------------------------------------------------------------------

def leg_p(lg):
    if lg["yes_mid"] is None:
        return None
    return lg["yes_mid"] if lg["side"] == "yes" else 1 - lg["yes_mid"]


def game_of(event_ticker):
    return event_ticker.split("-", 1)[1] if "-" in event_ticker else event_ticker


def summarise(rows, label):
    n = len(rows)
    if not n:
        return
    paid = sum(r["price"] for r in rows) / n
    fair = sum(r["fair"] for r in rows) / n
    won = sum(r["won"] for r in rows) / n
    stake = sum(r["price"] * r["count"] for r in rows)
    pnl = sum(((1.0 if r["won"] else 0.0) - r["price"]) * r["count"] for r in rows)
    # per-fill return for the BUYER per $1 (equal weight), and a rough range by game-day clusters
    rets = [((1.0 if r["won"] else 0.0) - r["price"]) / r["price"] for r in rows if r["price"] > 0]
    mu = sum(rets) / len(rets)
    sd = math.sqrt(sum((x - mu) ** 2 for x in rets) / max(1, len(rets) - 1))
    se = sd / math.sqrt(len(rets))
    ratio = sum(r["price"] for r in rows) / max(1e-9, sum(r["fair"] for r in rows))
    print(f"  {label:<32} n={n:>5}  paid {paid:6.3f}  indep.fair {fair:6.3f}  paid/fair {ratio:5.2f}  "
          f"won {won:6.3f}  buyer $-wtd {pnl / max(1e-9, stake):+6.1%}  per-$1 {mu:+6.1%} (±{1.96 * se:.1%})")


def clustered(rows, label):
    """Actual wins vs wins the prices expected, with the range taken over GAMES: every combo is
    filed under its first leg's game, and the misses inside one game are summed before squaring,
    so twenty combos riding on one result count as one piece of evidence, not twenty."""
    if not rows:
        return
    by = defaultdict(float)
    for r in rows:
        by[game_of(r["legs"][0]["event"])] += (1.0 if r["won"] else 0.0) - r["price"]
    exp = sum(r["price"] for r in rows)
    won = sum(1 for r in rows if r["won"])
    se = math.sqrt(sum(v * v for v in by.values())) or 1e-9
    print(f"  {label:<32} n={len(rows):>5} games={len(by):>4}  expected {exp:7.1f}  won {won:5d}  "
          f"z {(won - exp) / se:+.2f}")


def report():
    rows = []
    for line in open(FILLS):
        r = json.loads(line)
        if r.get("result") not in ("yes", "no") or r.get("taker_side") != "yes":
            continue
        ps = [leg_p(lg) for lg in r["legs"]]
        if any(p is None for p in ps):
            continue
        r["fair"] = math.prod(ps)
        r["won"] = r["result"] == "yes"
        r["n_legs"] = len(ps)
        games = [game_of(lg["event"]) for lg in r["legs"]]
        r["same_game"] = len(set(games)) < len(games)
        r["spread"] = sum((lg["yes_ask"] - lg["yes_bid"]) for lg in r["legs"]) / len(ps)
        rows.append(r)
    print(f"{len(rows)} settled YES-taker fills with every leg priced")
    if not rows:
        return
    summarise(rows, "all")
    print("by legs")
    for k in sorted({r["n_legs"] for r in rows}):
        b = [r for r in rows if (r["n_legs"] if r["n_legs"] < 8 else 8) == k or (k >= 8 and r["n_legs"] >= 8)]
        if k <= 8:
            summarise(b, f"{k}{'+' if k == 8 else ''} legs")
    print("same game vs not")
    summarise([r for r in rows if r["same_game"]], "some legs share a game")
    summarise([r for r in rows if not r["same_game"]], "all legs different games")
    print("by price paid")
    for lo, hi in ((0, .02), (.02, .1), (.1, .25), (.25, .5), (.5, 1.01)):
        summarise([r for r in rows if lo <= r["price"] < hi], f"paid {lo:.2f}-{hi:.2f}")
    print("by paid / independent fair")
    for lo, hi in ((0, .8), (.8, 1.0), (1.0, 1.2), (1.2, 1.5), (1.5, 99)):
        summarise([r for r in rows if lo <= r["price"] / max(1e-9, r["fair"]) < hi], f"ratio {lo}-{hi}")
    print("wins vs price, luck counted per game (a game's combos move together)")
    for lbl, sub in (("all", rows), ("some legs share a game", [r for r in rows if r["same_game"]]),
                     ("all legs different games", [r for r in rows if not r["same_game"]])):
        clustered(sub, lbl)
    print("by collection")
    for c in sorted({r["collection"] for r in rows}):
        summarise([r for r in rows if r["collection"] == c], c[:32])


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--days-ago", type=float, default=3.0, help="window start, days before now")
    ap.add_argument("--hours", type=float, default=60.0, help="window length in hours")
    ap.add_argument("--windows", type=int, default=40)
    ap.add_argument("--win-s", type=int, default=60)
    ap.add_argument("--max-fills", type=int, default=1200)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    if a.report:
        report()
    else:
        collect(a.days_ago, a.hours, a.windows, a.win_s, a.max_fills, a.seed)
        report()
    sys.exit(0)
