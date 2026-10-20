"""Measure each player-prop stat's distribution shape on Kalshi's ladders.

    python tools/fit_prop_shapes.py [max_bid_ask_spread=0.10]

Kalshi lists several "N+" lines for the same player and stat at once (e.g.
rushing yards 40+, 50+, 60+...). For every such ladder, predict each line's
price from every OTHER line's price under several shapes (normal, lognormal,
Poisson, negative binomial) and print the average error per stat, plus the
current bot/line_shift.py model's error. Use it to re-check or update
line_shift.MODELS as more games come in (first run 2026-10-20: see that
module's docstring). Read-only: only public Kalshi market data.
"""
import json, math, sys, collections as C
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bot import kalshi_client as k, line_shift as ls
from bot.underdog_clv import _SERIES

series = sorted(set(_SERIES.values()) | {"KXNHLSOG", "KXNHLSHOTS", "KXNHLSAVES", "KXNBAPA", "KXNBAPR", "KXNFLRUSHATT",
                                          "KXNFLRECYD", "KXNFLCOMP", "KXMLBRBI", "KXMLBRUNS", "KXNBASTL", "KXNBABLK"})
out = {}
for s in series:
    try:
        ms = k.list_markets(series_ticker=s, status="open")
    except Exception as e:  # noqa
        print(s, "ERR", str(e)[:80]); continue
    rows = []
    for m in ms:
        try:
            bid, ask = float(m.get("yes_bid_dollars") or 0), float(m.get("yes_ask_dollars") or 0)
        except ValueError:
            continue
        if m.get("strike_type") != "greater" or m.get("floor_strike") is None or not ask:
            continue
        who = (m.get("yes_sub_title") or m.get("title") or "").split(":")[0].strip()
        rows.append({"event": m["event_ticker"], "player": who, "line": float(m["floor_strike"]),
                     "bid": bid, "ask": ask, "vol": m.get("volume_fp") or m.get("volume"),
                     "oi": m.get("open_interest_fp") or m.get("open_interest")})
    print(s, len(ms), "rungs", len(rows))
    if rows:
        out[s] = rows
lad = out

MAX_SPREAD = float(sys.argv[1]) if len(sys.argv) > 1 else 0.10

STAT = {"KXNFLRSHYDS": "rushing_yds", "KXNFLRECYDS": "receiving_yds", "KXNFLPASSYDS": "passing_yds",
 "KXNFLREC": "receptions", "KXNFLPASSATT": "passing_att", "KXNBAPTS": "points", "KXNBAREB": "rebounds",
 "KXNBAAST": "assists", "KXNBAPRA": "pts_rebs_asts", "KXNBA3PT": "three_points_made", "KXNBASTL": "steals",
 "KXNBABLK": "blocks", "KXNHLPTS": "points", "KXNHLAST": "assists", "KXNHLGOAL": "goals", "KXMLBKS": "strikeouts",
 "KXMLBHIT": "hits", "KXMLBTB": "total_bases", "KXMLBHRR": "hits_runs_rbis", "KXMLBHR": "home_runs", "KXMLBRBI": "rbis", "KXNFLTD": "rush_rec_tds"}
ladders = C.defaultdict(list)
for s, rows in lad.items():
    for r in rows:
        if r["ask"] - r["bid"] > MAX_SPREAD or not r["bid"]:
            continue
        mid = (r["ask"] + r["bid"]) / 2
        if 0.04 <= mid <= 0.96:
            ladders[(s, r["event"], r["player"])].append((r["line"], mid))
ladders = {k: sorted(v) for k, v in ladders.items() if len({x[0] for x in v}) >= 2}
print("usable ladders", len(ladders), "rungs", sum(map(len, ladders.values())))


def ncdf(x): return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def nb_over(mean, r, line):
    # P(X > line), X ~ NegBin(mean, size r); r -> inf is Poisson
    k_max = math.floor(line)
    if r > 1e6:
        return ls._pois_over(mean, line)
    p = r / (r + mean)
    cdf, logt = 0.0, r * math.log(p)
    for k in range(0, k_max + 1):
        if k:
            logt += math.log((k - 1 + r) / k) + math.log(1 - p)
        cdf += math.exp(logt)
    return max(0.0, 1 - cdf)


def solve(f, target, lo, hi):
    if not (min(f(lo), f(hi)) <= target <= max(f(lo), f(hi))):
        return None
    inc = f(hi) > f(lo)
    for _ in range(70):
        mid = (lo + hi) / 2
        if (f(mid) < target) == inc:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def pred_normal(p, a, b, cv):
    mu = solve(lambda m: 1 - ncdf((a - m) / (cv * m)), p, a * 0.15, a * 6)
    return None if mu is None else 1 - ncdf((b - mu) / (cv * mu))


def pred_lognormal(p, a, b, sig):
    # log X ~ N(m, sig): P(X > a) = 1 - Phi((ln a - m)/sig)
    m = math.log(a) - sig * (-(ncdf_inv(1 - p)))  # placeholder replaced below
    return None


def ncdf_inv(q):
    lo, hi = -9, 9
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if ncdf(mid) < q else (lo, mid)
    return (lo + hi) / 2


def pred_logn(p, a, b, sig):
    z = ncdf_inv(1 - p)                       # ln a = m + sig*z
    m = math.log(a) - sig * z
    return 1 - ncdf((math.log(b) - m) / sig)


def pred_nb(p, a, b, r):
    mean = solve(lambda m: nb_over(m, r, a), p, 1e-4, 6 * a + 30)
    return None if mean is None else nb_over(mean, r, b)


def pred_current(p, a, b, stat):
    return ls.prob_at_line(p, a, b, "higher", stat)


def score(fn, keys):
    errs = []
    for k in keys:
        rungs = ladders[k]
        for i, (a, pa) in enumerate(rungs):
            for j, (b, pb) in enumerate(rungs):
                if i == j:
                    continue
                q = fn(k, pa, a, b)
                if q is not None:
                    errs.append(abs(q - pb))
    return (sum(errs) / len(errs) if errs else None), len(errs)


by_series = C.defaultdict(list)
for k in ladders:
    by_series[k[0]].append(k)

res = {}
print(f"{'series':14} {'lad':>4} {'pairs':>5} | current  | best normal cv | best lognorm sig | poisson | best negbin r")
for s, keys in sorted(by_series.items()):
    stat = STAT.get(s, s)
    cur = score(lambda k, p, a, b: pred_current(p, a, b, stat), keys)
    best_n = min(((score(lambda k, p, a, b, cv=cv: pred_normal(p, a, b, cv), keys)[0] or 9, cv)
                  for cv in [x / 100 for x in range(10, 121, 5)]))
    best_l = min(((score(lambda k, p, a, b, sg=sg: pred_logn(p, a, b, sg), keys)[0] or 9, sg)
                  for sg in [x / 100 for x in range(10, 151, 5)]))
    pois = score(lambda k, p, a, b: pred_nb(p, a, b, 1e9), keys)
    best_nb = min(((score(lambda k, p, a, b, r=r: pred_nb(p, a, b, r), keys)[0] or 9, r)
                   for r in [0.5, 1, 1.5, 2, 3, 4, 6, 8, 12, 20, 40, 1e9]))
    res[s] = {"stat": stat, "current": cur[0], "normal": best_n, "lognormal": best_l, "poisson": pois[0], "negbin": best_nb, "n": cur[1]}
    f = lambda x: "  —   " if x is None else f"{100 * x:5.2f}"
    print(f"{s:14} {len(keys):4} {cur[1]:5} | {f(cur[0])}pt | {f(best_n[0])}pt @{best_n[1]:.2f} | {f(best_l[0])}pt @{best_l[1]:.2f} | {f(pois[0])}pt | {f(best_nb[0])}pt @r={best_nb[1]:g}")
