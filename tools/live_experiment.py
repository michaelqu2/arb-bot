"""Which kinds of simulated bets actually make money? (2026-11-30, Michael: "keep running
experiments")

Reads every graded +EV bet in the simulation (all runs unless --run N), counts each bet ONCE (the
book with the best EV when it was recorded), and splits live / pregame by one thing at a time:
league, sharp-price age, EV size, odds, sharp books, the book, whether the price was still there
5-10 s later. Per group: profit vs expected, and z = (profit - expected) / spread of luck, where
bets on the same GAME are treated as one (they win and lose together). |z| < 2 is luck.
With this many groups a |z| around 2 turns up by chance; trust one only when it repeats in new data.
Run: .venv/bin/python tools/live_experiment.py [--run 2] [--min 30]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bot import ev_screener as es  # noqa: E402

DB = os.path.join(os.path.dirname(__file__), "..", "data", "arb_bot.db")


def bucket(v, cuts, fmt):
    if v is None:
        return "unknown"
    for c in cuts:
        if v < c:
            return "< " + fmt(c)
    return ">= " + fmt(cuts[-1])


def load(run):
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    q = "SELECT * FROM sim_bets WHERE result IN ('win','loss','push')" + (
        f" AND run_id = {int(run)}" if run else " AND run_id NOT IN (SELECT id FROM sim_runs WHERE side = 1)")
    rows = [dict(r) for r in c.execute(q)]
    marks: dict = {}
    for m in c.execute("SELECT bet_id, offset_s, book_odds, fair_p FROM sim_marks WHERE offset_s <= 300"):
        marks.setdefault(m["bet_id"], {})[m["offset_s"]] = m
    for r in rows:
        mk = marks.get(r["id"], {})
        r["mk"] = mk
        near = [mk[o] for o in (5, 10) if o in mk]
        r["still"] = None
        if near and r["odds"] is not None:
            d0 = es.american_to_decimal(r["odds"])
            r["still"] = any(m["book_odds"] is not None and es.american_to_decimal(m["book_odds"]) >= d0 - 1e-9 for m in near)
        r["ev30"] = next((mk[o]["fair_p"] * r["eff_decimal"] - 1 for o in (30, 60)
                          if o in mk and mk[o]["fair_p"] is not None), None)
    return rows


def best_only(rows):
    """One row per bet: the book with the best EV at the time (never the best result)."""
    out: dict = {}
    for r in rows:
        k = (r["run_id"], r["phase"], r["bet_key"])
        if k not in out or r["ev"] > out[k]["ev"]:
            out[k] = r
    return list(out.values())


def stats(rows):
    stake = sum(r["stake"] for r in rows)
    pnl, exp = sum(r["pnl"] for r in rows), sum(r["stake"] * r["ev"] for r in rows)
    games: dict = {}
    for r in rows:
        games[r["event_id"]] = games.get(r["event_id"], 0.0) + r["pnl"] - r["stake"] * r["ev"]
    sd = math.sqrt(sum(v * v for v in games.values()))
    sd0 = math.sqrt(sum(((sum(r["pnl"] for r in rows if r["event_id"] == g)) ** 2) for g in games)) if len(games) < 400 else sd
    return {"n": len(rows), "games": len(games), "stake": stake, "pnl": pnl, "exp": exp,
            "roi": pnl / stake if stake else 0, "z_exp": (pnl - exp) / sd if sd else 0, "z0": pnl / sd0 if sd0 else 0}


def line(name, rows):
    s = stats(rows)
    return (f"  {name:26s} {s['n']:5d} bets {s['games']:4d} games  profit {s['pnl']:+8.0f}  expected {s['exp']:+7.0f}  "
            f"ROI {100 * s['roi']:+6.1f}%  vs expected z {s['z_exp']:+5.1f}  vs zero z {s['z0']:+5.1f}")


def wait_rule(rows, wait_s: int, min_ev: float) -> list[dict]:
    """Only bets you could have made by waiting: at `wait_s` after the sighting, the SAME book still
    quotes the line and its price THEN is still min_ev good against the sharp price THEN. Settled at
    that later price. Uses nothing from after the bet."""
    out = []
    for r in rows:
        m = r["mk"].get(wait_s)
        if not m or m["fair_p"] is None or m["book_odds"] is None:
            continue
        d = es.eff_decimal(r["book"], es.american_to_decimal(m["book_odds"]))
        ev = m["fair_p"] * d - 1
        if ev < min_ev or ev > 0.15:
            continue
        pnl = r["stake"] * (d - 1) if r["result"] == "win" else -r["stake"] if r["result"] == "loss" else 0.0
        out.append(dict(r, ev=ev, pnl=pnl))
    return out


def rules(rows) -> None:
    ts = sorted(r["placed_ts"] for r in rows)
    mid = ts[len(ts) // 2]
    halves = (("first half", [r for r in rows if r["placed_ts"] <= mid]), ("second half", [r for r in rows if r["placed_ts"] > mid]))
    print(" RULES (a real rule should work in BOTH halves of time)")
    for name, f in (("bet at once, EV 2%+", lambda x: x), ("bet at once, EV 4%+", lambda x: [r for r in x if r["ev"] >= .04]),
                    *((f"wait {w}s, still {int(100 * e)}%+", lambda x, w=w, e=e: wait_rule(x, w, e))
                      for w in (10, 30, 60, 120) for e in (.02, .04, .06))):
        print(line(name, f(rows)) if f(rows) else f"  {name}: none")
        for hn, hs in halves:
            if f(hs):
                print(line("   " + hn, f(hs)))


DIMS = {
    "experiment group": lambda r: r["source"] if r["source"] in ("check ok", "check failed") else "main",
    "league": lambda r: r["league"],
    "book": lambda r: r["book"],
    "sharp books": lambda r: str(r["n_sharp"]),
    "sharp price age": lambda r: bucket(r["sharp_age_s"], (10, 30, 60, 120), lambda c: f"{c}s"),
    "EV": lambda r: bucket(r["ev"], (.01, .02, .03, .04, .06, .10), lambda c: f"{100 * c:g}%"),
    "chance (fair)": lambda r: bucket(r["fair_p"], (.2, .35, .5, .65, .8), lambda c: f"{100 * c:g}%"),
    "market": lambda r: r["bet_type"],
    "price there 5-10s later": lambda r: {True: "yes", False: "no", None: "not checked"}[r["still"]],
    "edge left after 30-60s": lambda r: bucket(r["ev30"], (0, .02, .04), lambda c: f"{100 * c:g}%"),
    "order book": lambda r: r["liq_status"] or "sportsbook / none",
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", type=int)
    ap.add_argument("--min", type=int, default=30, help="hide groups smaller than this")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    rows = best_only(load(a.run))
    out = {}
    for ph in ("live", "pregame"):
        rs = [r for r in rows if r["phase"] == ph]
        if not rs:
            continue
        print(f"\n{ph.upper()} - each bet once, at its best price" + (f" (run {a.run})" if a.run else " (all runs)"))
        print(line("ALL", rs))
        if ph == "live":
            rules(rs)
        for dim, f in DIMS.items():
            groups: dict = {}
            for r in rs:
                groups.setdefault(f(r), []).append(r)
            shown = {k: v for k, v in groups.items() if len(v) >= a.min}
            if len(groups) < 2 or not shown:
                continue
            print(f" by {dim}")
            for k, v in sorted(shown.items(), key=lambda kv: -len(kv[1])):
                print(line(str(k), v))
                out[(ph, dim, k)] = stats(v)
    if a.json:
        print(json.dumps({"|".join(map(str, k)): v for k, v in out.items()}))


if __name__ == "__main__":
    main()
