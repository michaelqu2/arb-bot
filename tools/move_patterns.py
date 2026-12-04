"""Which kinds of sportsbook moves make Kalshi move the most - and is any of it more than the cost? (2026-12-03,
Michael: "organize which types of movement creates the most money/movement compares to other ones too. run some test
and discover some patterns. even a small edge that can be stacked long term are very profitable"). Read-only.

Data: the live book-move recorder (bot/move_lab.py, data/move_lab.db, table moves): every 1.5+ pt move of a
sportsbook's no-vig chance on a prop/game line Kalshi also lists, with Kalshi's live book to the tick around it
(mid + our-side ask at +1 s .. +10 min, the last mid before the start) and Kalshi's result.

For each move (on the side the book moved toward):
  follow  = how far Kalshi's mid moved our way, from the moment of the move to the start (cents)
  cost    = what buying costs above the mid 1 s after the move: half the gap + Kalshi's taker fee (cents)
  net     = follow - cost: what buying would really have made, judged by Kalshi's own price at the start
            (Kalshi's start price was the best predictor of results in every past check)
  result  = win/loss return of buying at the ask + fee (noisy; shown, not used to rank)
One move per (prop, side, book) per 10 minutes. Ranges are counted per game. Patterns are found on the EARLIER
half of the games and re-measured on the LATER half; only what holds on the later half counts.
    .venv/bin/python tools/move_patterns.py [--min-games 15]
"""
from __future__ import annotations

import argparse
import collections as C
import itertools
import json
import math
import os
import sqlite3
import time

DB = os.path.join(os.path.dirname(__file__), "..", "data", "move_lab.db")
FEE = 0.07
SOFT = {"fanduel": "FanDuel", "fanduel_owls": "FanDuel", "draftkings": "DraftKings", "draftkings_owls": "DraftKings", "caesars": "Caesars",
        "betrivers": "BetRivers", "pinnacle": "Pinnacle", "pinnacle_owls": "Pinnacle", "circa": "Circa", "betonline": "BetOnline",
        "bookmakereu": "Bookmaker", "novig": "Novig", "prophetexchange": "ProphetX", "matchbook": "Matchbook", "betfairexchange": "Betfair"}


def band(x, edges, names):
    for e, n in zip(edges, names):
        if x < e:
            return n
    return names[-1]


def load():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=60)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("SELECT * FROM moves WHERE venue='kalshi' AND kind='step' AND close_mid IS NOT NULL ORDER BY ts")]
    seen, out = {}, []
    for r in rows:
        mk = json.loads(r["marks"] or "{}")
        m1 = mk.get("1")
        if not m1 or m1[0] is None or m1[1] is None or r["k0"] is None or r["start"] is None:
            continue
        lead = r["start"] - r["ts"]
        if not 600 <= lead <= 20 * 3600 or not .05 < r["mid"] < .95 or (r["width"] or 9) > .04:
            continue
        s = 1 if r["d"] > 0 else -1
        book = SOFT.get(r["book"], r["book"])
        key = (r["event_id"], r["odd_id"], r["line"], s, book)
        if key in seen and r["ts"] - seen[key] < 600:
            continue
        seen[key] = r["ts"]
        mid1 = m1[0] if s > 0 else 1 - m1[0]
        ask = m1[1]
        cost = (ask - mid1) + FEE * ask * (1 - ask)
        close = r["close_mid"] if s > 0 else 1 - r["close_mid"]
        follow = close - mid1
        ad, g0 = abs(r["d"]), (r["v0"] - r["k0"]) * s
        already = (r["mid"] - r["k0"]) * s / ad
        others = json.loads(r["others"] or "{}")
        oth = [p for b, (p, _a) in others.items() if SOFT.get(b, b) != book and p is not None]
        past = sum(((p if s > 0 else 1 - p) - (r["mid"] if s > 0 else 1 - r["mid"])) > .01 for p in oth)
        prop = "_1_" in (r["odd_id"] or "") or " ou" in (r["label"] or "") and "-" not in (r["odd_id"] or "")
        stat = (r["label"] or "").split(" ou")[0].split()[-1] if prop else "game line"
        won = None if r["result"] not in ("yes", "no") else (r["result"] == "yes") == (s > 0)
        f = {
            "book": book,
            "move size": band(ad, (.03, .05, .08), ("1.5-3 pts", "3-5 pts", "5-8 pts", "8+ pts")),
            "book vs Kalshi before": "agreed" if abs(g0) <= .015 else "book behind (catching up)" if g0 < 0 else "book already ahead",
            "Kalshi already moved": band(already, (1 / 3, 2 / 3), ("not yet", "partly", "mostly/fully")),
            "time to start": band(lead / 3600, (1, 3, 6), ("10-60 min", "1-3 h", "3-6 h", "6-20 h")),
            "league": r["league"] or "?",
            "stat": stat,
            "direction": "toward over/yes" if s > 0 else "toward under/no",
            "price of our side": band(mid1, (.3, .45, .55, .7), ("under 30c", "30-45c", "45-55c", "55-70c", "70c+")),
            "other books already there": "no other book" if not oth else band(past / len(oth), (.01, .5, .99), ("none", "under half", "half+", "all")),
            "Kalshi gap": "1c" if (r["width"] or 0) < .015 else "2-4c",
            "line moved too": "number moved" if r["moved_line"] else "same number",
            "book's last change": "n/a" if r["since_prev"] is None else band(r["since_prev"], (60, 600, 3600), ("<1 min ago", "1-10 min ago", "10-60 min ago", "1 h+ ago")),
        }
        out.append({"g": r["event_id"], "t": r["start"], "f": f, "follow": follow, "cost": cost, "net": follow - cost,
                    "won": won, "pcost": ask + FEE * ask * (1 - ask), "m30": None if not mk.get("30") or mk["30"][0] is None else ((mk["30"][0] if s > 0 else 1 - mk["30"][0]) - mid1)})
    return out


def agg(xs, key):
    v = [(x["g"], x[key]) for x in xs if x[key] is not None]
    if len(v) < 2:
        return None
    m = sum(a for _, a in v) / len(v)
    g = C.defaultdict(float)
    for k, a in v:
        g[k] += a - m
    se = math.sqrt(sum(e * e for e in g.values()) * len(g) / max(1, len(g) - 1)) / len(v)
    return m, m - 1.96 * se, m + 1.96 * se, len({k for k, _ in v})


def result(xs):
    w = [x for x in xs if x["won"] is not None]
    if not w:
        return None
    g = C.defaultdict(lambda: [0.0, 0.0])
    for x in w:
        g[x["g"]][0] += float(x["won"]) - x["pcost"]
        g[x["g"]][1] += x["pcost"]
    tot, st = sum(a for a, _ in g.values()), sum(b for _, b in g.values())
    m = tot / st
    se = math.sqrt(sum((a - m * b) ** 2 for a, b in g.values()) * len(g) / max(1, len(g) - 1)) / st
    return m, m - 1.96 * se, m + 1.96 * se


def c(x):
    return f"{100 * x:+.2f}c"


def row(lbl, xs, width=46):
    fo, co, ne, r = agg(xs, "follow"), agg(xs, "cost"), agg(xs, "net"), result(xs)
    m30 = agg(xs, "m30")
    if not fo:
        return
    print(f"  {lbl[:width]:{width}} {len(xs):6} moves {fo[3]:4} g | Kalshi follows {c(m30[0]) if m30 else '  -   '} in 30 s, {c(fo[0])} by start "
          f"| cost {c(co[0])} | NET {c(ne[0])} ({c(ne[1])}..{c(ne[2])})" + (f" | result {100 * r[0]:+.1f}%" if r else ""))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-games", type=int, default=15)
    a = ap.parse_args()
    X = load()
    games = sorted({(x["t"], x["g"]) for x in X})
    cut = games[len(games) // 2][0]
    E, L = [x for x in X if x["t"] < cut], [x for x in X if x["t"] >= cut]
    print(f"{len(X)} sportsbook moves on Kalshi markets, {len(games)} games "
          f"({time.strftime('%b %d', time.localtime(games[0][0]))} - {time.strftime('%b %d', time.localtime(games[-1][0]))}). "
          f"Earlier half {len(E)} moves, later half {len(L)}.")
    print("NET = how far Kalshi moved our way by the start minus what buying costs (half the gap + fee). Positive NET = money.\n")
    row("ALL MOVES", X)
    feats = list(X[0]["f"])
    for f in feats:
        print(f"\nby {f}:")
        g = C.defaultdict(list)
        for x in X:
            g[x["f"][f]].append(x)
        for k, v in sorted(g.items(), key=lambda kv: -(agg(kv[1], "follow") or (0,))[0]):
            if len({x["g"] for x in v}) >= 5:
                row(k, v)
    # pattern search: every single feature value and pair, found on the earlier half, checked on the later half
    idx_e, idx_l = C.defaultdict(list), C.defaultdict(list)
    for src, idx in ((E, idx_e), (L, idx_l)):
        for x in src:
            items = sorted(x["f"].items())
            for it in items:
                idx[(it,)].append(x)
            for p in itertools.combinations(items, 2):
                idx[p].append(x)
            for p in itertools.combinations(items, 3):
                idx[p].append(x)
    found = []
    for k, v in idx_e.items():
        ne = agg(v, "net")
        if not ne or ne[3] < a.min_games or ne[1] <= 0:
            continue
        nl = agg(idx_l.get(k, []), "net")
        found.append((k, ne, nl))
    held = [x for x in found if x[2] and x[2][3] >= a.min_games and x[2][0] > 0]
    print(f"\nPATTERN SEARCH: {len(idx_e)} patterns tried (1-3 conditions). {len(found)} had NET above 0 on the earlier half "
          f"(range above 0, {a.min_games}+ games); {len(held)} still positive on the later half; "
          f"{sum(1 for x in held if x[2][1] > 0)} with the later range above 0.")
    for k, ne, nl in sorted(held, key=lambda x: -x[2][1])[:25]:
        both = [x for x in X if all(x["f"][f] == v for f, v in k)]
        r = result(both)
        print(f"  {' + '.join(v for _, v in k)[:90]:90} earlier {c(ne[0])} ({ne[3]}g) | later {c(nl[0])} ({c(nl[1])}..{c(nl[2])}, {nl[3]}g)"
              + (f" | result {100 * r[0]:+.1f}%" if r else ""))


if __name__ == "__main__":
    main()
