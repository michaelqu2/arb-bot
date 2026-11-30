"""Replay every way of pricing a pick'em line on the lines the lab recorded (bot/pickem_lab.py),
with each pick's REAL payout. `--when first` (when the line was first seen) or `last` (final 30 min).
    .venv/bin/python tools/pickem_lab_report.py [--app underdog] [--when first]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bot import line_shift  # noqa: E402

DB = os.path.join(os.path.dirname(__file__), "..", "data", "arb_bot.db")
BE = {"underdog": 1 / math.sqrt(3.5), "sleeper": 1 / 1.78, "pick6": 1 / math.sqrt(3)}
SHARP = ("pinnacle", "betonline", "bookmakereu", "circa")
EX = ("kalshi_bot", "polymarket_bot", "cdna", "novig")


def mean(x):
    return sum(x) / len(x)


def median(x):
    x = sorted(x)
    n = len(x)
    return (x[n // 2] + x[(n - 1) // 2]) / 2


def methods(q: dict, L: float, ls: str | None) -> dict:
    at = {b: p for b, (l2, p) in q.items() if l2 == L}
    mv = {}
    if ls:
        for b, (l2, p) in q.items():
            if l2 != L and abs(l2 - L) <= max(1.0, 0.2 * L):
                r = line_shift.prob_at_line(p, l2, L, "higher", ls)
                if r is not None and .05 <= r <= .95:
                    mv[b] = r
    al = {**mv, **at}
    e = {}
    soft = [v for b, v in at.items() if b not in SHARP and b not in EX]
    ex = [v for b, v in at.items() if b in EX]
    if "pinnacle" in at:
        e["Pinnacle, same number"] = at["pinnacle"]
    elif "pinnacle" in mv:
        e["Pinnacle, other number (moved)"] = mv["pinnacle"]
    for b in ("fanduel", "draftkings", "caesars", "novig", "kalshi_bot", "polymarket_bot", "cdna"):
        if b in at:
            e[b] = at[b]
    if len(soft) >= 2:
        e["sportsbooks' average"] = mean(soft)
        if max(soft) - min(soft) <= .04:
            e["sportsbooks' average, agreeing within 4 pts"] = mean(soft)
    if ex:
        e["exchanges' average"] = mean(ex)
    if len(at) >= 2:
        e["everyone at this number, average"] = mean(list(at.values()))
        e["everyone at this number, median"] = median(list(at.values()))
    if len(at) >= 3 and max(at.values()) - min(at.values()) <= .05:
        e["3+ books agreeing within 5 pts"] = mean(list(at.values()))
    if len(al) >= 3:
        e["everyone, other numbers moved"] = mean(list(al.values()))
    if len(at) >= 3:
        e["worst case (least favourable book)"] = None      # handled per side below
    return e, at


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--app")
    ap.add_argument("--when", default="first", choices=("first", "last"))
    a = ap.parse_args()
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("SELECT * FROM pk_lab WHERE result IN ('over','under')" + (" AND app = ?" if a.app else ""),
                                       (a.app,) if a.app else ())]
    print(f"{len(rows)} graded lines ({a.when} reading)" + (f", {a.app}" if a.app else ""))
    print("ungraded:", dict(c.execute("SELECT COALESCE(result,'open'), COUNT(*) FROM pk_lab GROUP BY 1").fetchall()))
    agg: dict = {}
    for r in rows:
        snap = json.loads(r[a.when + "_json"] or "null")
        if not snap:
            continue
        e, at = methods(snap["q"], r["line"], r["ls_stat"])
        be = BE.get(r["app"], .54)
        for name, p in e.items():
            for side, mult in (("over", snap["mo"]), ("under", snap["mu"])):
                if mult is None:
                    continue
                if name.startswith("worst case"):
                    ps = min((v if side == "over" else 1 - v) for v in at.values())
                else:
                    ps = p if side == "over" else 1 - p
                ev = ps * mult / be - 1
                for cut in (0.0, .02, .04):
                    if cut <= ev <= .25:
                        g = agg.setdefault((cut, name), {"n": 0, "w": 0, "exp": 0.0, "ret": 0.0, "k": {}})
                        won = r["result"] == side
                        pay = (mult / be if won else 0) - 1
                        g["n"] += 1
                        g["w"] += won
                        g["exp"] += ev
                        g["ret"] += pay
                        k = (r["event_id"], r["player"])
                        g["k"][k] = g["k"].get(k, 0.0) + pay
    for cut in (0.0, .02, .04):
        print(f"\nEdge {100 * cut:.0f}%+ (per pick, real payout; result z counts one player-game once)")
        for (c2, name), g in sorted(agg.items(), key=lambda kv: -kv[1]["ret"] / kv[1]["n"]):
            if c2 != cut or g["n"] < 20:
                continue
            sd = math.sqrt(sum(v * v for v in g["k"].values())) or 1
            print(f"  {name:46s} {g['n']:5d} picks  won {100 * g['w'] / g['n']:5.1f}%  expected {100 * g['exp'] / g['n']:+5.1f}%"
                  f"  got {100 * g['ret'] / g['n']:+6.1f}%  z {g['ret'] / sd:+.1f}")


if __name__ == "__main__":
    main()
