"""Which Kalshi combos are priced under fair - and do those win? (2026-12-13, Michael: "keep testing what types of
kalshi combos might be profitable (focus on the price line, like how the fair price compared)").

Every traded + settled combo in data/combo_watch.db, judged by the BUYER's return per $1 after Kalshi's (estimated)
0.07 x P x (1-P) fee, luck counted per game (all of a game's combos ride on one score). Halves of time shown for every
group - a real pattern should hold in both.

Fair prices compared against the price paid:
  - legs:   Kalshi's own leg mids multiplied ("indep_mid").
  - sharp:  the sharp books' no-vig chance of every leg multiplied ("indep_sharp"; only when EVERY leg has one -
            main lines since Dec 2, Pinnacle alternate lines from Dec 13).
  - tilt:   for combos where only SOME legs have a sharp price: Kalshi's legs multiplied, corrected by each priced
            leg's sharp/Kalshi ratio ("est" fair = legs x prod(sharp_leg / kalshi_leg)).
  - owls:   Owls' same-game-parlay fair (bot/combo_quote.py), which allows for legs of one game moving together -
            legs multiplied can't (a same-game combo's legs aren't independent).
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bot import combo_watch as cw  # noqa: E402


def load():
    c = sqlite3.connect(cw.DB)
    c.row_factory = sqlite3.Row
    owls = {r["rfq_id"]: r["fair_p"] for r in c.execute("SELECT rfq_id, fair_p FROM combo_quote WHERE fair_p IS NOT NULL")}
    rows = []
    for r in c.execute("SELECT * FROM rfq WHERE fill_price IS NOT NULL AND result IN ('yes','no')"):
        r = dict(r)
        legs = json.loads(r["legs"])
        tilt, n_sh = 1.0, 0
        for lg in legs:
            k, sp = cw.leg_p(lg), lg.get("sharp_p_yes")
            lg["kind"] = cw._kind(lg["ticker"])
            if sp is not None and 0.01 < k < 0.99:
                s = sp if lg["side"] == "yes" else 1 - sp
                tilt *= s / k
                n_sh += 1
        r.update(legs=legs, won=r["result"] == "yes", tilt=tilt if n_sh else None, n_sh=n_sh,
                 est=r["indep_mid"] * tilt if n_sh else None, owls=owls.get(r["id"]),
                 kinds={lg["kind"] for lg in legs}, sport={cw.leg_league(lg["ticker"]) for lg in legs})
        rows.append(r)
    return rows


def ret(v):
    """(n, games, buyer return per $ after fee, low, high) - luck per game."""
    by = defaultdict(lambda: [0.0, 0.0])
    for r in v:
        cost = r["fill_price"] + cw.combo_fee(r["fill_price"])
        by[r["first_game"]][0] += (1.0 if r["won"] else 0.0) - cost
        by[r["first_game"]][1] += cost
    if not by:
        return None
    tot, st = sum(x[0] for x in by.values()), sum(x[1] for x in by.values())
    m = tot / st
    se = math.sqrt(sum((x[0] - m * x[1]) ** 2 for x in by.values())) / st
    return len(v), len(by), m, m - 1.96 * se, m + 1.96 * se


def show(name, v, min_n=60):
    a = ret(v)
    if not a or a[0] < min_n:
        return
    mid = sorted(r["ts"] for r in v)[len(v) // 2]
    h = [ret([r for r in v if (r["ts"] < mid) == first]) for first in (True, False)]
    hs = " / ".join(f"{x[2]:+.0%}" if x else "-" for x in h)
    flag = "  <-- both halves up, range above 0" if a[3] > 0 and all(x and x[2] > 0 for x in h) else \
        "  <-- both halves up" if all(x and x[2] > 0 for x in h) else ""
    print(f"  {name:<46} n {a[0]:5} games {a[1]:4}  buyer {a[2]:+6.1%} ({a[3]:+.0%} to {a[4]:+.0%})  halves {hs}{flag}")


BANDS = ((-9, -0.10), (-0.10, -0.03), (-0.03, 0.0), (0.0, 0.03), (0.03, 0.08), (0.08, 0.20), (0.20, 9))


def by_edge(title, rows, fair_key):
    print(title)
    for lo, hi in BANDS:
        show(f"fair {lo:+.0%}..{hi:+.0%} vs price paid", [r for r in rows if lo <= r[fair_key] / r["fill_price"] - 1 < hi])


def main():
    rows = load()
    print(f"{len(rows)} traded + settled Kalshi combos\n")
    show("all", rows)
    diff = [r for r in rows if not r["same_game"]]
    same = [r for r in rows if r["same_game"]]

    by_edge("\nA. vs KALSHI'S OWN LEGS multiplied (different-game combos only)", [r for r in diff if r["indep_mid"]], "indep_mid")

    sh = [r for r in diff if r["indep_sharp"]]
    by_edge(f"\nB. vs SHARP FAIR, every leg priced (different-game combos, {len(sh)})", sh, "indep_sharp")

    part = [r for r in diff if r["est"] and not r["indep_sharp"]]
    by_edge(f"\nC. vs ESTIMATED FAIR, some legs sharp-priced (different-game, {len(part)})", part, "est")

    ow = [r for r in same if r["owls"]]
    by_edge(f"\nD. SAME-GAME combos vs Owls' parlay fair ({len(ow)})", ow, "owls")

    print("\nE. legs individually under sharp fair (each priced leg's sharp/Kalshi ratio)")
    for name, f in (("every priced leg under fair (ratio > 1.02)", lambda r: r["n_sh"] and all(
                        (lg.get("sharp_p_yes") is None) or ((lg["sharp_p_yes"] if lg["side"] == "yes" else 1 - lg["sharp_p_yes"]) > cw.leg_p(lg) * 1.02)
                        for lg in r["legs"])),
                    ("legs tilt > +5% combined", lambda r: r["tilt"] and r["tilt"] > 1.05),
                    ("legs tilt +2..5%", lambda r: r["tilt"] and 1.02 < r["tilt"] <= 1.05),
                    ("legs tilt -2..+2%", lambda r: r["tilt"] and 0.98 <= r["tilt"] <= 1.02),
                    ("legs tilt < -2%", lambda r: r["tilt"] and r["tilt"] < 0.98)):
        show(name, [r for r in diff if f(r)])

    print("\nF. sharp/estimated edge 3%+ (different games), split")
    good = [r for r in diff if (r["indep_sharp"] or r["est"]) and (r["indep_sharp"] or r["est"]) / r["fill_price"] > 1.03]
    splits = [("2 legs", lambda r: r["n_legs"] == 2), ("3 legs", lambda r: r["n_legs"] == 3), ("4+ legs", lambda r: r["n_legs"] >= 4),
              ("price under 15c", lambda r: r["fill_price"] < .15), ("price 15-40c", lambda r: .15 <= r["fill_price"] < .40),
              ("price 40c+", lambda r: r["fill_price"] >= .40), ("every leg a spread", lambda r: r["kinds"] == {"spread"}),
              ("every leg a winner", lambda r: r["kinds"] == {"winner"}), ("every leg a total", lambda r: r["kinds"] == {"total"}),
              ("mixed kinds", lambda r: len(r["kinds"]) > 1), ("any leg in play", lambda r: (r.get("n_live") or 0) > 0),
              ("all pre-game", lambda r: r.get("n_live") == 0), ("2+ sharp books every leg", lambda r: (r["sharp_min_books"] or 0) >= 2)]
    for lg in ("NBA", "NCAAB", "NFL", "NCAAF", "NHL"):
        splits.append((f"only {lg}", lambda r, lg=lg: r["sport"] == {lg}))
    for name, f in splits:
        show(name, [r for r in good if f(r)], min_n=40)

    print("\nG. same leg mix, different fair edge: every leg a spread / winner / total, by sharp-or-estimated edge")
    for kind in ("spread", "winner", "total"):
        v = [r for r in diff if r["kinds"] == {kind} and (r["indep_sharp"] or r["est"])]
        for lo, hi in ((-9, 0), (0, 0.05), (0.05, 9)):
            show(f"every leg {kind}, edge {lo:+.0%}..{hi:+.0%}",
                 [r for r in v if lo <= (r["indep_sharp"] or r["est"]) / r["fill_price"] - 1 < hi], min_n=30)


# Registered 2026-12-13 (fixed before any of its data). The past data shows NO link between "priced under fair" and
# winning - but most combos had no sharp price on every leg, because alternate lines had none until today. Now that
# Pinnacle's alternates price far more legs, the same question is asked again on new combos only, at 100 games each:
REG_TS = 1797196200.0           # 2026-12-13 13:10 PT
REG = {
    "1. diff games, every leg sharp-priced, fair 5%+ over price": lambda r: not r["same_game"] and r["indep_sharp"]
        and r["indep_sharp"] / r["fill_price"] >= 1.05,
    "2. diff games, every leg sharp-priced, fair 0-5% over price": lambda r: not r["same_game"] and r["indep_sharp"]
        and 1.0 <= r["indep_sharp"] / r["fill_price"] < 1.05,
    "3. diff games, every leg sharp-priced, fair UNDER price (control)": lambda r: not r["same_game"] and r["indep_sharp"]
        and r["indep_sharp"] / r["fill_price"] < 1.0,
    "4. every leg a spread, every leg sharp-priced, fair 3%+ over price": lambda r: r["kinds"] == {"spread"}
        and r["indep_sharp"] and r["indep_sharp"] / r["fill_price"] >= 1.03,
    # 13:50 PT, before its data: all-spread combos priced 35c+ (mostly 2-leg, high-chance legs) made +28.7% Dec 2-13
    # (+17.7% counting each distinct combo once, +23.5% without Dec 4; both halves up), vs -4.5% for 35c+ all-winner
    "5. every leg a spread, priced 35c+": lambda r: r["ts"] >= 1797198600.0 and r["kinds"] == {"spread"} and r["fill_price"] >= .35,
    "6. every leg a winner, priced 35c+ (control)": lambda r: r["ts"] >= 1797198600.0 and r["kinds"] == {"winner"} and r["fill_price"] >= .35,
}


def registered(rows):
    print("\nREGISTERED (combos requested from Dec 13 13:10 PT; decision at 100 games each)")
    for name, f in REG.items():
        v = [r for r in rows if r["ts"] >= REG_TS and f(r)]
        a = ret(v)
        if not a:
            print(f"  {name:<66} no settled combos yet")
        else:
            print(f"  {name:<66} n {a[0]:4} games {a[1]:3} of 100  buyer {a[2]:+.1%} ({a[3]:+.0%} to {a[4]:+.0%})")


if __name__ == "__main__":
    main()
    registered(load())
