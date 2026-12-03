"""Kalshi moneyline FAVOURITES (80-99c) 30 min before the start, split by three signals (2026-12-02,
Michael: "for favorite examine +ev or any other method, such as how sportsbook move ... or how the
exchange book itself move"). Read-only, on the saved NBA/NFL games (data/kalshi_hist/ml_*: Kalshi
1-minute candles + Pinnacle's moneyline history + the result):
  - +EV: Pinnacle's no-vig chance vs what Kalshi charges (ask + taker fee)
  - Pinnacle's move in the hour before (toward / away from the favourite)
  - Kalshi's own move in the hour before
Each favourite bought at the ask (taker fee) at T-30; result per $1, range counted per game.
    .venv/bin/python tools/fav_signals.py [--at 30]
"""
from __future__ import annotations

import argparse
import bisect
import glob
import gzip
import json
import math
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
import kalshi_backtest as kb  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


def at(series, t):
    ts = [x[0] for x in series]
    j = bisect.bisect_right(ts, t) - 1
    return series[j] if j >= 0 else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--at", type=float, default=30, help="minutes before the start")
    a = ap.parse_args()
    B = []
    for fn in sorted(glob.glob(os.path.join(ROOT, "data", "kalshi_hist", "ml_*.json.gz"))):
        x = json.load(gzip.open(fn))
        fair = kb.fair_series_ml(x)          # Pinnacle: chance the HOME team wins
        if not fair:
            continue
        for q in x["q"]:
            tk = q["ref"]
            res = x["res"].get(tk)
            cs = [c for c in x["c"].get(tk) or [] if c[1] == c[1] and c[2] == c[2]]
            if res not in ("yes", "no") or len(cs) < 30:
                continue
            code, team = tk.split("-")[1][7:], tk.split("-")[2]
            home = code.endswith(team)
            t0 = x["start"] - a.at * 60
            now, hour = at(cs, t0), at(cs, t0 - 3600)
            fn_, fh = at(fair, t0), at(fair, t0 - 3600)
            if not now or not fn_ or now[0] < t0 - 600 or fn_[0] < t0 - 3 * 3600:
                continue
            bid, ask = now[1], now[2]
            if ask - bid > .10:
                continue
            ph = fn_[1] if home else 1 - fn_[1]                     # Pinnacle chance YES wins
            ph_h = None if not fh else (fh[1] if home else 1 - fh[1])
            for side, price, pf, pf_h, kmid_h, won in (
                    ("yes", ask, ph, ph_h, None if not hour else (hour[1] + hour[2]) / 2, res == "yes"),
                    ("no", 1 - bid, 1 - ph, None if ph_h is None else 1 - ph_h, None if not hour else 1 - (hour[1] + hour[2]) / 2, res == "no")):
                if not .80 <= price < .99:
                    continue
                cost = price + kb.tfee(price)
                kmid = (bid + ask) / 2 if side == "yes" else 1 - (bid + ask) / 2
                B.append({"g": x["event"], "lg": x["event"].split(":")[0], "price": price, "cost": cost, "won": won,
                          "edge": pf / cost - 1, "pin_move": None if pf_h is None else pf - pf_h,
                          "k_move": None if kmid_h is None else kmid - kmid_h, "gap": pf - kmid,
                          "ret": (1.0 if won else 0.0) / cost - 1})
    print(f"{len(B)} favourites (80-99c) bought at the ask {a.at:g} min before the start, "
          f"{len({b['g'] for b in B})} games (NBA + NFL, saved history)")

    def show(lbl, sub):
        if len(sub) < 20:
            print(f"  {lbl:46} n={len(sub)} (too few)")
            return
        g = defaultdict(float)
        for b in sub:
            g[b["g"]] += b["ret"]
        m = sum(b["ret"] for b in sub) / len(sub)
        se = math.sqrt(sum(v * v for v in g.values())) / len(sub)
        print(f"  {lbl:46} n{len(sub):4} games{len(g):4}  paid {100 * sum(b['price'] for b in sub) / len(sub):.1f}c "
              f"won {100 * sum(b['won'] for b in sub) / len(sub):5.1f}%  Pinnacle said {100 * sum(b['edge'] + 1 for b in sub) / len(sub) - 100:+5.1f}%"
              f"  result {100 * m:+5.1f}% ({100 * (m - 1.96 * se):+.1f}..{100 * (m + 1.96 * se):+.1f})")
    show("every favourite", B)
    for lg in sorted({b["lg"] for b in B}):
        show(f"league {lg}", [b for b in B if b["lg"] == lg])
    print("by Pinnacle's edge (fair / (ask + fee) - 1)")
    for lo, hi in ((-1, -.03), (-.03, -.01), (-.01, 0), (0, .01), (.01, .03), (.03, 1)):
        show(f"edge {lo:+.0%} to {hi:+.0%}", [b for b in B if lo <= b["edge"] < hi])
    print("by how Pinnacle moved in the hour before (+ = toward the favourite)")
    for lo, hi in ((-1, -.02), (-.02, -.005), (-.005, .005), (.005, .02), (.02, 1)):
        show(f"Pinnacle moved {lo:+.1%} to {hi:+.1%}", [b for b in B if b["pin_move"] is not None and lo <= b["pin_move"] < hi])
    print("by how Kalshi itself moved in the hour before")
    for lo, hi in ((-1, -.02), (-.02, -.005), (-.005, .005), (.005, .02), (.02, 1)):
        show(f"Kalshi moved {lo:+.1%} to {hi:+.1%}", [b for b in B if b["k_move"] is not None and lo <= b["k_move"] < hi])
    print("combinations")
    show("Pinnacle moved toward it, Kalshi didn't (yet)", [b for b in B if b["pin_move"] is not None and b["k_move"] is not None
                                                          and b["pin_move"] >= .01 and b["k_move"] < .005])
    show("Pinnacle above Kalshi's mid by 1+ pt", [b for b in B if b["gap"] >= .01])
    show("Pinnacle above Kalshi's mid by 2+ pts", [b for b in B if b["gap"] >= .02])


if __name__ == "__main__":
    main()
