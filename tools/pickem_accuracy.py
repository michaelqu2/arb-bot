"""How accurate is each way of pricing a pick'em line - with and without a sharp book? (2026-12-02,
read-only. Michael: "how to price the odds when no sharp book. and if theres sharp book how accurate
the result would be. and also what should be a reasonable price ... as well as the +ev value")

Uses the pick'em lab's graded lines (bot/pickem_lab.py, table pk_lab): every Underdog / Sleeper /
Pick6 full-game player prop with each book's no-vig over chance at that moment, and what happened.
One prop (game, player, stat, number) is counted ONCE even when several apps list it (the result is
the same); its reading with the most books is used ('last' 30 min before the start if recorded,
else when first seen).

For each pricing method, on the props where it exists:
  - log loss and Brier score (lower = better), and the same for a plain 50/50 guess on the same props
  - bias: average predicted over chance minus how often the over hit
  - calibration slope: 1.0 = right; under 1 = too confident (pull its prices toward 50%)
  - when it says a side is 55%+ / 57%+ / 60%+: how often that side actually hit
Paired comparisons (same props, ranges counted per GAME) say which method is really better.
Then: the "reasonable price" = the method's chance pulled toward 50% by its own measured slope, and
the edge to demand.
    .venv/bin/python tools/pickem_accuracy.py [--league NBA] [--when first|last|best]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sqlite3
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bot import line_shift  # noqa: E402

DB = os.path.join(os.path.dirname(__file__), "..", "data", "arb_bot.db")
SHARP = ("pinnacle", "betonline", "bookmakereu", "circa")
EX = ("kalshi_bot", "polymarket_bot", "cdna", "novig", "prophetx", "prophetexchange")
CLIP = 1e-4


def mean(x):
    return sum(x) / len(x)


def load(league: str | None, when: str):
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=60)
    c.row_factory = sqlite3.Row
    q = "SELECT * FROM pk_lab WHERE result IN ('over','under')" + (" AND league = ?" if league else "")
    best = {}
    for r in c.execute(q, (league,) if league else ()):
        r = dict(r)
        snaps = [json.loads(r[k]) for k in (("last_json", "first_json") if when != "first" else ("first_json",)) if r.get(k)]
        if when == "last":
            snaps = snaps[:1]
        for s in snaps:
            k = (r["event_id"], r["odd_id"], r["line"])
            if k not in best or len(s.get("q") or {}) > len(best[k][1].get("q") or {}):
                best[k] = (r, s)
    return list(best.values())


def estimates(q: dict, L: float, ls: str | None) -> dict:
    at = {b: p for b, (l2, p) in q.items() if l2 == L and 0.02 < p < 0.98}
    moved = {}
    if ls:
        for b, (l2, p) in q.items():
            if l2 != L and abs(l2 - L) <= max(1.0, 0.2 * L):
                r = line_shift.prob_at_line(p, l2, L, "higher", ls)
                if r is not None and .05 <= r <= .95:
                    moved[b] = r
    sharp = [v for b, v in at.items() if b in SHARP]
    ex = [v for b, v in at.items() if b in EX]
    reg = [v for b, v in at.items() if b not in SHARP and b not in EX]
    e = {}
    if "pinnacle" in at:
        e["A Pinnacle, same number"] = at["pinnacle"]
    if sharp:
        e["B any sharp book, same number"] = mean(sharp)
    if not sharp and any(b in SHARP for b in moved):
        e["C sharp book at ANOTHER number, moved"] = mean([v for b, v in moved.items() if b in SHARP])
    if reg:
        e["D regular books' average"] = mean(reg)
        e[f"D{min(len(reg), 3)} regular books' average - {min(len(reg), 3)}{'+' if len(reg) >= 3 else ''} book{'s' if len(reg) > 1 else ''}"] = mean(reg)
    for b in ("fanduel", "draftkings", "caesars", "betmgm"):
        if b in at:
            e[f"E {b} alone"] = at[b]
    if ex:
        e["F exchanges' average (Novig/Kalshi/...)"] = mean(ex)
    if sharp and reg:
        e["G blend: sharp half + regular half"] = 0.5 * mean(sharp) + 0.5 * mean(reg)
    if len(at) >= 2:
        e["H everyone at this number"] = mean(list(at.values()))
    if not at and moved:
        e["I no book at this number - others moved"] = mean(list(moved.values()))
    e["Z plain 50/50"] = 0.5
    e["_n_at"] = len(at)
    e["_has_sharp"] = bool(sharp)
    return e


def ll(p, y):
    p = min(1 - CLIP, max(CLIP, p))
    return -math.log(p if y else 1 - p)


def logit(p):
    p = min(1 - CLIP, max(CLIP, p))
    return math.log(p / (1 - p))


def slope_fit(ps, ys):
    """Logistic recalibration y ~ a + b*logit(p) by Newton. Returns (a, b)."""
    a, b = 0.0, 1.0
    xs = [logit(p) for p in ps]
    for _ in range(30):
        ga = gb = haa = hab = hbb = 0.0
        for x, y in zip(xs, ys):
            m = 1 / (1 + math.exp(-(a + b * x)))
            ga += y - m
            gb += (y - m) * x
            w = m * (1 - m)
            haa += w
            hab += w * x
            hbb += w * x * x
        det = haa * hbb - hab * hab
        if abs(det) < 1e-12:
            break
        da, db = (hbb * ga - hab * gb) / det, (haa * gb - hab * ga) / det
        a, b = a + da, b + db
        if abs(da) + abs(db) < 1e-8:
            break
    return a, b


def boot(groups: dict, fn, n=300, seed=1):
    keys = list(groups)
    rnd = random.Random(seed)
    out = []
    for _ in range(n):
        smp = [groups[rnd.choice(keys)] for _ in keys]
        out.append(fn([x for g in smp for x in g]))
    out.sort()
    return out[int(.025 * n)], out[int(.975 * n)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--league")
    ap.add_argument("--when", default="best", choices=("first", "last", "best"))
    a = ap.parse_args()
    data = load(a.league, a.when)
    games = len({r["event_id"] for r, _ in data})
    print(f"{len(data)} graded props (each counted once) in {games} games" + (f", {a.league}" if a.league else ""))
    obs = []          # (game, estimates, y)
    for r, s in data:
        e = estimates(s.get("q") or {}, r["line"], r["ls_stat"])
        obs.append((r["event_id"], e, 1 if r["result"] == "over" else 0))
    print(f"  with a sharp book at the number: {sum(e['_has_sharp'] for _, e, _ in obs)} · regular books only: "
          f"{sum((not e['_has_sharp']) and e['_n_at'] > 0 for _, e, _ in obs)} · no book at the number: "
          f"{sum(e['_n_at'] == 0 for _, e, _ in obs)}")
    names = sorted({k for _, e, _ in obs for k in e if not k.startswith("_")})
    print("\n1) ACCURACY of each method (lower log loss = better; 'skill' = how much better than 50/50 on the same props)")
    print(f"  {'method':46} {'props':>6} {'games':>5} {'logloss':>8} {'skill':>7} {'bias':>7} {'slope':>6}  over hit / said")
    fits = {}
    for nm in names:
        sub = [(g, e[nm], y) for g, e, y in obs if nm in e]
        if len(sub) < 40:
            continue
        L = mean([ll(p, y) for _, p, y in sub])
        L0 = mean([ll(.5, y) for _, _, y in sub])
        bias = mean([p for _, p, _ in sub]) - mean([y for _, _, y in sub])
        a0, b = slope_fit([p for _, p, _ in sub], [y for _, _, y in sub]) if nm != "Z plain 50/50" else (0, float("nan"))
        fits[nm] = (a0, b, len(sub))
        print(f"  {nm:46} {len(sub):6} {len({g for g, _, _ in sub}):5} {L:8.4f} {100 * (L0 - L) / L0:+6.2f}% {100 * bias:+6.1f} "
              f"{b:6.2f}  {100 * mean([y for *_, y in sub]):.1f}% / {100 * mean([p for _, p, _ in sub]):.1f}%")

    print("\n2) WHEN A METHOD SAYS A SIDE IS LIKELY - how often that side actually hit (props counted once; range by game)")
    for nm in ("A Pinnacle, same number", "B any sharp book, same number", "G blend: sharp half + regular half",
               "D regular books' average", "D1 regular books' average - 1 book", "D2 regular books' average - 2 books",
               "D3 regular books' average - 3+ books", "F exchanges' average (Novig/Kalshi/...)", "H everyone at this number",
               "C sharp book at ANOTHER number, moved", "I no book at this number - others moved"):
        for cut in (.55, .57, .60):
            hits = defaultdict(list)
            said = []
            for g, e, y in obs:
                if nm not in e:
                    continue
                p = e[nm]
                ps, yy = (p, y) if p >= .5 else (1 - p, 1 - y)
                if ps >= cut:
                    hits[g].append((yy, ps))
                    said.append(ps)
            n = sum(len(v) for v in hits.values())
            if n < 25:
                continue
            rate = sum(y for v in hits.values() for y, _ in v) / n
            lo, hi = boot(hits, lambda xs: sum(y for y, _ in xs) / len(xs))
            print(f"  {nm:46} says {int(cut * 100)}%+ : {n:5} picks, said {100 * mean(said):.1f}% avg -> hit {100 * rate:.1f}% "
                  f"(range {100 * lo:.1f}-{100 * hi:.1f})")

    print("\n3) HEAD TO HEAD on the same props (log-loss difference; negative = first one better; range by game)")
    for x, y in (("B any sharp book, same number", "D regular books' average"),
                 ("G blend: sharp half + regular half", "B any sharp book, same number"),
                 ("G blend: sharp half + regular half", "D regular books' average"),
                 ("D3 regular books' average - 3+ books", "D1 regular books' average - 1 book"),
                 ("F exchanges' average (Novig/Kalshi/...)", "D regular books' average"),
                 ("E fanduel alone", "E draftkings alone"),
                 ("H everyone at this number", "D regular books' average")):
        grp = defaultdict(list)
        for g, e, yy in obs:
            if x in e and y in e:
                grp[g].append(ll(e[x], yy) - ll(e[y], yy))
        n = sum(len(v) for v in grp.values())
        if n < 40:
            continue
        d = mean([v for vs in grp.values() for v in vs])
        lo, hi = boot(grp, mean)
        verdict = "first is better" if hi < 0 else "second is better" if lo > 0 else "no clear difference"
        print(f"  {x[:34]:34} vs {y[:34]:34} {n:5} props  {d:+.4f} ({lo:+.4f}..{hi:+.4f})  {verdict}")

    print("\n4) REASONABLE PRICE: what each method's '58%' really was (refitted on the results; over and under shown")
    print("   separately because overs and unders don't miss the same way). Few props = rough.")
    f = lambda a0, b, p: 1 / (1 + math.exp(-(a0 + b * logit(p))))  # noqa: E731
    for nm, (a0, b, n) in fits.items():
        if nm.startswith("Z") or b != b:
            continue
        print(f"  {nm:46} {n:5} props  slope {b:4.2f}   over said 58% -> {100 * f(a0, b, .58):.1f}%   "
              f"under said 58% -> {100 * (1 - f(a0, b, .42)):.1f}%   at 50/50 the over hits {100 * f(a0, b, .5):.1f}%")


if __name__ == "__main__":
    main()
