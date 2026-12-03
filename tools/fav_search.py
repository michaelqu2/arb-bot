"""Search every pattern for profitable Kalshi FAVOURITES - found on earlier games, confirmed on later ones
(2026-12-02, Michael: "keep testing the favorite kalshi. try all the patterns ... sort ones that is profitable
and is there any movements"). Read-only, on data/fav_longshot/markets.jsonl (finished Kalshi sports markets
with 1-minute bid/ask before and during the game, and the result).

A "buy" = one side of one market at one moment, priced 70-99c:
  pre-game: 60 min and 1 min before the start;
  in-game: at 20 / 45 / 70 / 95 / 120 / 150 min after the start (only while the market was 15+ min from
  closing), with its MOVE since the previous moment (the "movements": dips, jumps).
Two ways to buy: at the ask + taker fee (what you can always do), and at the bid with no fee (a resting
order - a best case, since a resting bid doesn't always fill and fills most when the price is about to
turn against you).

Patterns = every single feature value and every pair of them (sport, market, price band, bid/ask gap,
pre-game drift, in-game minute, in-game move). DISCOVERY = the earliest 60% of games; a pattern passes if
it's positive there with its game-counted 95% range above zero, 30+ games. Then it's checked on the
remaining 40% (CONFIRM) - only what is still positive there is listed as holding up. With hundreds of
patterns tried, expect some discovery winners by luck; the confirm column is the one to trust.
    .venv/bin/python tools/fav_search.py [--lo 0.70] [--min-games 30]
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import os
from collections import defaultdict

ROOT = os.path.join(os.path.dirname(__file__), "..")
IN_GAME = (20, 45, 70, 95, 120, 150)
MAKER_GAP = 0.03


def fee(p):
    return 0.07 * p * (1 - p)


def band(x, edges, fmt):
    for lo, hi in zip(edges, edges[1:]):
        if lo <= x < hi:
            return fmt(lo, hi)
    return None


def buys(rows, lo):
    out = []
    for r in rows:
        g = r["event"].split("-", 1)[-1]
        sport, kind = r["label"].split()[0], ("prop" if "prop" in r["label"] else r["label"].split()[-1])
        marks = [("pre60", r.get("m60")), ("pre1", r.get("m1"))] + [(f"g{m}", r.get(f"g{m}")) for m in IN_GAME]
        prev = None
        for name, q in marks:
            if not q:
                prev = None if name.startswith("g") else prev
                continue
            bid, ask = q
            for side in ("yes", "no"):
                a = ask if side == "yes" else 1 - bid           # buy price at the ask
                b = bid if side == "yes" else 1 - ask           # resting bid price
                mid = (a + b) / 2
                if not lo <= a < 0.99:
                    continue
                pm = None
                if prev is not None:
                    pb, pa = prev
                    pmid = (pb + pa) / 2 if side == "yes" else 1 - (pb + pa) / 2
                    pm = mid - pmid
                won = r["result"] == side
                f = {"sport": sport, "market": kind,
                     "when": "pre-game 60m" if name == "pre60" else "pre-game 1m" if name == "pre1" else f"in-game {name[1:]}m",
                     "phase": "pre-game" if name.startswith("pre") else "in-game",
                     "price": band(a, (0.70, 0.80, 0.85, 0.90, 0.95, 0.99), lambda l, h: f"{int(l * 100)}-{int(h * 100)}c"),
                     "gap": band(a - b, (-1, 0.015, 0.035, 0.07, 2), lambda l, h: {-1: "gap 0-1c", 0.015: "gap 2-3c", 0.035: "gap 4-6c", 0.07: "gap 7c+"}[l])}
                if pm is not None:
                    f["move"] = band(pm, (-2, -0.10, -0.03, -0.005, 0.005, 0.03, 0.10, 2),
                                     lambda l, h: {-2: "fell 10c+", -0.10: "fell 3-10c", -0.03: "fell 1-3c", -0.005: "flat",
                                                   0.005: "rose 1-3c", 0.03: "rose 3-10c", 0.10: "rose 10c+"}[l])
                out.append({"g": g, "t": r["start"], "f": f, "won": won,
                            "taker": (1.0 if won else 0.0) / (a + fee(a)) - 1,
                            # a resting bid only counts when it's a real price: within MAKER_GAP of the ask (an
                            # empty book's 1c "bid" under a 90c ask would never fill - first run showed +286% from those)
                            "maker": (1.0 if won else 0.0) / b - 1 if b > 0.01 and a - b <= MAKER_GAP + 1e-9 else None})
            prev = q
    return out


def stat(sub, key):
    xs = [(b["g"], b[key]) for b in sub if b[key] is not None]
    if not xs:
        return None
    g, n = defaultdict(float), defaultdict(int)
    for gg, v in xs:
        g[gg] += v
        n[gg] += 1
    m = sum(v for _, v in xs) / len(xs)
    se = math.sqrt(sum((s - m * n[k]) ** 2 for k, s in g.items())) / len(xs)      # counted per game
    return m, m - 1.96 * se, m + 1.96 * se, len(xs), len(g)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lo", type=float, default=0.70)
    ap.add_argument("--min-games", type=int, default=30)
    a = ap.parse_args()
    rows = [json.loads(line) for line in open(os.path.join(ROOT, "data", "fav_longshot", "markets.jsonl"))]
    B = buys(rows, a.lo)
    games = sorted({(b["t"], b["g"]) for b in B})
    cut = games[int(len(games) * 0.6)][0]
    D = [b for b in B if b["t"] < cut]
    C = [b for b in B if b["t"] >= cut]
    print(f"{len(B)} favourite buys ({a.lo:.0%}-99c) from {len(rows)} markets, {len(games)} games. "
          f"Discovery = games before {__import__('time').strftime('%b %d', __import__('time').localtime(cut))} "
          f"({len(D)} buys), confirm = after ({len(C)} buys).")
    feats = sorted({k for b in B for k in b["f"]})
    keys = set()
    for b in B:
        items = sorted(b["f"].items())
        for x in items:
            keys.add((x,))
        for x, y in itertools.combinations(items, 2):
            keys.add((x, y))
    print(f"testing {len(keys)} patterns (every single feature value and every pair), both ways of buying\n")
    index = defaultdict(list)
    for i, b in enumerate(D):
        items = sorted(b["f"].items())
        for x in items:
            index[(x,)].append(i)
        for x, y in itertools.combinations(items, 2):
            index[(x, y)].append(i)
    cindex = defaultdict(list)
    for i, b in enumerate(C):
        items = sorted(b["f"].items())
        for x in items:
            cindex[(x,)].append(i)
        for x, y in itertools.combinations(items, 2):
            cindex[(x, y)].append(i)
    for how in ("taker", "maker"):
        found = []
        for k, ix in index.items():
            s = stat([D[i] for i in ix], how)
            if not s or s[4] < a.min_games or s[0] <= 0 or s[1] <= 0:
                continue
            cs = stat([C[i] for i in cindex.get(k, [])], how)
            found.append((k, s, cs))
        held = [x for x in found if x[2] and x[2][4] >= 15 and x[2][0] > 0]
        name = "BUY AT THE ASK (taker, after fee)" if how == "taker" else "RESTING BID (no fee, best case: assumes it fills)"
        print(f"== {name}: {len(found)} patterns positive in discovery (range above 0); {len(held)} still positive on the later games")
        fmt = lambda s: "      -      " if not s else f"{100 * s[0]:+5.1f}% ({100 * s[1]:+.1f}..{100 * s[2]:+.1f}) {s[4]}g"  # noqa: E731
        for k, s, cs in sorted(held, key=lambda x: -(x[2][1]))[:25]:
            lbl = " + ".join(v for _, v in k)
            ok = " <== confirmed (later range above 0)" if cs[1] > 0 else ""
            print(f"  {lbl:44} discovery {fmt(s):30} | later {fmt(cs)}{ok}")
        if not held:
            print("  nothing held up")
        print()
    print("MOVEMENTS overall (every sport, ask and bid, discovery + later together):")
    for ph in ("pre-game", "in-game"):
        for mv in ("fell 10c+", "fell 3-10c", "fell 1-3c", "flat", "rose 1-3c", "rose 3-10c", "rose 10c+"):
            sub = [b for b in B if b["f"].get("phase") == ph and b["f"].get("move") == mv]
            t, m = stat(sub, "taker"), stat(sub, "maker")
            if t:
                bid = "      -" if not m else f"{100 * m[0]:+5.1f}% ({100 * m[1]:+.1f}..{100 * m[2]:+.1f})"
                print(f"  {ph:9} {mv:11} ask {100 * t[0]:+5.1f}% ({100 * t[1]:+.1f}..{100 * t[2]:+.1f})  bid {bid}  {t[3]} buys {t[4]} games")


if __name__ == "__main__":
    main()
