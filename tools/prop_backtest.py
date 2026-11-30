"""Which comparison is most accurate for a pick'em line? (2026-11-30, Michael: "keep experiencing
how underdog pick'em is the best and how it should be compared to other books")

Reads data/owls_hist/ (tools/fetch_prop_history.py). For every player prop, at T minutes before the
game, takes each book's last two-way price, and for every half-point line L that a soft book was
leading with (a stand-in for the pick'em app's number, which Owls doesn't archive) builds each
estimate of OVER L. Scores them on what really happened: log loss (lower = better) on exactly the
same lines, and the pick'em result of betting every side a method called +EV.
Luck is counted per PLAYER-GAME (one player's props win and lose together).
"""
from __future__ import annotations

import argparse
import collections as C
import glob
import gzip
import json
import math
import os
import re
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bot import devig, line_shift  # noqa: E402

HIST = os.path.join(os.path.dirname(__file__), "..", "data", "owls_hist")
LS = {"points": "points", "rebounds": "rebounds", "assists": "assists", "threes_made": "three_points_made",
      "pts_rebs_asts": "pts_rebs_asts", "pts_rebs": "pts_rebs", "pts_asts": "pts_asts", "rebs_asts": "rebs_asts",
      "steals": "steals", "blocks": "blocks", "turnovers": "turnovers", "receiving_yards": "receiving_yds",
      "rushing_yards": "rushing_yds", "passing_yards": "passing_yds", "receptions": "receptions",
      "passing_tds": "passing_tds", "pass_completions": "passing_comps", "pass_attempts": "passing_att",
      "rush_attempts": "rushing_att", "interceptions": "interceptions", "shots_on_goal": "shots", "goals": "goals",
      "hockey_assists": "assists", "hockey_points": "points_hockey", "saves": "saves", "strikeouts": "strikeouts",
      "strikeouts_pitcher": "strikeouts", "hits": "hits", "total_bases": "total_bases", "hits_runs_rbis": "hits_runs_rbis",
      "outs_recorded": "outs", "touchdowns": "rush_rec_tds", "earned_runs": "earned_runs", "walks": "walks"}
SOFT = ("fanduel", "draftkings", "caesars", "betmgm", "novig")
BE = 1 / math.sqrt(3.5)          # Underdog 2-pick 3.5x: chance each pick needs


def norm(n):
    n = re.sub(r"[^a-z ]", "", n.lower().replace("-", " "))
    return " ".join(w for w in n.split() if w not in ("jr", "sr", "ii", "iii", "iv"))


def dec(am):
    return 1 + am / 100 if am > 0 else 1 + 100 / -am


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def two_way(o, u, max_hold=0.12):
    if not o or not u or abs(o) < 100 or abs(u) < 100:
        return None
    a, b = 1 / dec(o), 1 / dec(u)
    if not -0.005 <= a + b - 1 <= max_hold:
        return None
    return devig.power_two_way(a, b)


def samples(mins: float, max_age_h: float = 6, sports=None):
    """One dict per (player prop, line L): books' own chance at L, each book's line + chance, result."""
    for fn in sorted(glob.glob(os.path.join(HIST, "*.json.gz"))):
        try:
            d = json.load(gzip.open(fn))
        except Exception:  # noqa: BLE001 - being written
            continue
        sport = d["game"]["sport"]
        if sports and sport not in sports:
            continue
        start = ts(d["game"]["commenceTime"])
        cut = start - mins * 60
        act = {(norm(p), c): float(v) for p, c, v in d["actual"]}
        last: dict = {}
        hist: dict = {}
        for p, c, bk, ln, o, u, t in d["rows"]:
            t = ts(t)
            if t > cut or ln is None:
                continue
            k = (norm(p), c)
            hist.setdefault((k, bk), []).append((t, ln, o, u))
            if t >= last.get(k, {}).get(bk, (0,))[0]:
                last.setdefault(k, {})[bk] = (t, ln, o, u)
        for k, books in last.items():
            if k not in act or k[1] not in LS:
                continue
            q = {}
            for bk, (t, ln, o, u) in books.items():
                p = two_way(o, u)
                if p is not None and cut - t <= max_age_h * 3600 and ln * 2 % 2 == 1:
                    q[bk] = (ln, p, cut - t)
            for L in sorted({q[b][0] for b in SOFT if b in q}):
                yield {"sport": sport, "game": d["game"]["eventId"], "player": k[0], "stat": k[1], "L": L, "q": q,
                       "over": act[k] > L, "start": start,
                       "hist": {b: hist.get((k, b), []) for b in q}}


def shift(q, L, stat):
    l2, p2, _ = q
    if l2 == L:
        return p2
    if abs(l2 - L) > max(1.0, 0.2 * L):
        return None
    r = line_shift.prob_at_line(p2, l2, L, "higher", LS[stat])
    return r if r is not None and 0.03 <= r <= 0.97 else None


def ll(p, y):
    p = min(max(p, 1e-3), 1 - 1e-3)
    return -math.log(p if y else 1 - p)


def logit(p):
    p = min(max(p, .02), .98)
    return math.log(p / (1 - p))


def sig(x):
    return 1 / (1 + math.exp(-x))


def mean(x):
    return sum(x) / len(x) if x else float("nan")


def estimates(s) -> dict:
    """Every method's chance of OVER L for one sample (missing ones left out)."""
    q, L, st = s["q"], s["L"], s["stat"]
    at = {b: q[b][1] for b in q if q[b][0] == L}
    sh = {b: v for b in q if (v := shift(q[b], L, st)) is not None}
    soft_at = [at[b] for b in SOFT if b in at]
    soft_sh = [sh[b] for b in SOFT if b in sh]
    e = {}
    for b in ("pinnacle", "fanduel", "draftkings", "caesars", "betmgm", "novig", "kalshi"):
        if b in at:
            e[b + " @L"] = at[b]
        elif b in sh:
            e[b + " moved"] = sh[b]
    if len(soft_at) >= 1:
        e["soft avg @L"] = mean(soft_at)
    if len(soft_sh) >= 2:
        e["soft avg (incl. moved lines)"] = mean(soft_sh)
    if sh:
        e["all books avg (moved)"] = mean(list(sh.values()))
    pin = sh.get("pinnacle")
    if pin is not None and soft_sh:
        m = mean(soft_sh)
        for w in (.3, .5, .7):
            e[f"{w:.0%} pinnacle + soft"] = sig(w * logit(pin) + (1 - w) * logit(m))
    return e


def score(rows, names, title):
    """Same rows for every method in `names`."""
    common = [r for r in rows if all(n in r["e"] for n in names)]
    if len(common) < 50:
        return
    print(f"\n{title}: {len(common)} lines, {len({(r['game'], r['player']) for r in common})} player-games")
    base = [ll(0.5, r["over"]) for r in common]
    print(f"   {'always 50%':32s} log loss {mean(base):.4f}")
    res = sorted((mean([ll(r['e'][n], r['over']) for r in common]), n) for n in names)
    ref = res[0][1]
    for v, n in res:
        g: dict = {}
        for r in common:
            k = (r["game"], r["player"])
            g[k] = g.get(k, 0) + ll(r["e"][n], r["over"]) - ll(r["e"][ref], r["over"])
        sd = math.sqrt(sum(x * x for x in g.values()))
        z = sum(g.values()) / sd if sd else 0
        print(f"   {n:32s} log loss {v:.4f}" + (f"   worse than best by z={z:.1f}" if n != ref else "   best"))


def bets(rows, name, edge, be=BE, cond=None):
    """Bet every side whose chance beats break-even by `edge` (EV of the pick)."""
    g: dict = {}
    n = win = 0
    exp = 0.0
    for r in rows:
        p = r["e"].get(name)
        if p is None or (cond and not cond(r)):
            continue
        for side, ps in ((True, p), (False, 1 - p)):
            if ps / be - 1 >= edge:
                w = r["over"] == side
                n += 1
                win += w
                exp += ps
                k = (r["game"], r["player"])
                g[k] = g.get(k, 0.0) + w - be
    sd = math.sqrt(sum(x * x for x in g.values())) or 1
    return n, win, exp, sum(g.values()) / sd


def bet_line(label, b, be=BE):
    n, win, exp, z = b
    if not n:
        return f"   {label:44s} none"
    return (f"   {label:44s} {n:5d} picks  won {100 * win / n:5.1f}%  expected {100 * exp / n:5.1f}%  "
            f"need {100 * be:.1f}%  edge/pick {100 * (win / n / be - 1):+5.1f}%  z {z:+.1f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mins", type=float, default=60)
    ap.add_argument("--sport")
    a = ap.parse_args()
    rows = list(samples(a.mins, sports=[a.sport] if a.sport else None))
    for r in rows:
        r["e"] = estimates(r)
    print(f"{len(rows)} lines, {len({r['game'] for r in rows})} games, {a.mins:.0f} min before the start; books:",
          dict(C.Counter(b for r in rows for b in r["q"])), dict(C.Counter(r["sport"] for r in rows)))
    P = [r for r in rows if "pinnacle" in r["q"]]
    same = [r for r in P if r["q"]["pinnacle"][0] == r["L"]]
    diff = [r for r in P if r["q"]["pinnacle"][0] != r["L"]]
    mix = ["30% pinnacle + soft", "50% pinnacle + soft", "70% pinnacle + soft"]
    score(same, ["pinnacle @L", "soft avg @L", "all books avg (moved)", *mix], "A. Pinnacle at the SAME number")
    score(diff, ["pinnacle moved", "soft avg @L", "all books avg (moved)", *mix], "B. Pinnacle at ANOTHER number")
    score([r for r in rows if "fanduel" in r["q"] and "draftkings" in r["q"]],
          ["soft avg @L", "soft avg (incl. moved lines)"], "C. No Pinnacle needed: books at this number vs. also books at other numbers")
    score([r for r in rows if "fanduel @L" in r["e"] and "draftkings @L" in r["e"]],
          ["fanduel @L", "draftkings @L", "soft avg @L"], "D. FanDuel vs DraftKings at the same number")
    for nm, rs, pk in (("same number", same, "pinnacle @L"), ("another number", diff, "pinnacle moved")):
        d = [r for r in rs if pk in r["e"] and "soft avg @L" in r["e"]]
        print(f"\nE. Pinnacle at {nm}, by how far it disagrees with the books at this number")
        for lo, hi in ((0, .02), (.02, .04), (.04, .07), (.07, .12), (.12, 1)):
            x = [r for r in d if lo <= abs(r["e"][pk] - r["e"]["soft avg @L"]) < hi]
            if len(x) >= 30:
                # in the direction Pinnacle leans: what each said, and what happened
                up = lambda r: r["e"][pk] > r["e"]["soft avg @L"]  # noqa: E731
                f = lambda p, r: p if up(r) else 1 - p  # noqa: E731
                print(f"   gap {100 * lo:4.0f}-{100 * hi:3.0f} pts: {len(x):5d} lines   Pinnacle said {100 * mean([f(r['e'][pk], r) for r in x]):5.1f}%"
                      f"   books said {100 * mean([f(r['e']['soft avg @L'], r) for r in x]):5.1f}%   happened {100 * mean([r['over'] == up(r) for r in x]):5.1f}%")
    print("\nF. Pick'em results: every side a method called good (standard payout, 2-pick 3.5x)")
    for edge in (.0, .02, .04):
        print(f"  edge {100 * edge:.0f}%+")
        for nm, rs, n in (("soft avg at this number", rows, "soft avg @L"), ("soft avg incl. other numbers", rows, "soft avg (incl. moved lines)"),
                          ("Pinnacle, same number", same, "pinnacle @L"), ("Pinnacle, other number (moved)", diff, "pinnacle moved"),
                          ("50/50 Pinnacle+books, same number", same, "50% pinnacle + soft"), ("50/50 Pinnacle+books, other number", diff, "50% pinnacle + soft"),
                          ("all books avg (moved)", rows, "all books avg (moved)")):
            print(bet_line(nm, bets(rs, n, edge)))


if __name__ == "__main__":
    main()
