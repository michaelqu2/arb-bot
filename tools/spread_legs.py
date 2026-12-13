"""Which Kalshi spread legs are mispriced? (2026-12-13, Michael: "see like a specific category of maybe mispriced
spread ... multiple mispriced spread that combined together have huge profits").

Every spread leg anyone put in a combo request (data/combo_watch.db) is a priced observation: its yes bid/ask at the
request. This takes one observation per (ticker, side, hour), looks up how each spread market settled (Kalshi
/markets, cached in data/spread_leg_results.json), and asks, by category, whether legs won more often than their mid
said. Luck counted per game (all a game's legs ride on one score). Each category also shows the two halves of time
separately - a real pattern should hold in both.

A combo of k legs from a group that each win (1+e) times their price is worth ~(1+e)^k - 1, so a group that is +8% a leg
is ~+36% as a 4-leg combo, before the ~3% combo markup and fee. That multiplication is why per-leg edge matters.

    python tools/spread_legs.py            # fetch any missing results, then report
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
import time
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bot import combo_watch as cw  # noqa: E402

DB = os.path.join(os.path.dirname(__file__), "..", "data", "combo_watch.db")
CACHE = os.path.join(os.path.dirname(__file__), "..", "data", "spread_leg_results.json")


def is_spread(t: str) -> bool:
    return "SPREAD" in t.split("-")[0]


def load_obs():
    c = sqlite3.connect(DB)
    seen, obs = set(), []
    for ts, legs_s, n_live in c.execute("SELECT ts, legs, n_live FROM rfq WHERE legs LIKE '%SPREAD%'"):
        for lg in json.loads(legs_s):
            if not is_spread(lg["ticker"]):
                continue
            k = (lg["ticker"], lg["side"], int(ts // 3600))
            if k in seen:
                continue
            seen.add(k)
            sp = lg.get("sharp_p_yes")
            obs.append({"ts": ts, "ticker": lg["ticker"], "event": lg["event"], "side": lg["side"],
                        "bid": lg["yes_bid"], "ask": lg["yes_ask"], "live": lg.get("live"), "start": lg.get("start"),
                        "fair": None if sp is None else (sp if lg["side"] == "yes" else 1 - sp)})
    return obs


def fetch_results(tickers):
    cache = json.load(open(CACHE)) if os.path.exists(CACHE) else {}
    todo = [t for t in tickers if t not in cache or cache[t].get("result") not in ("yes", "no")]
    for i in range(0, len(todo), 100):
        j = cw.get("/markets", tickers=",".join(todo[i:i + 100]), limit=100) or {}
        for m in j.get("markets", []):
            cache[m["ticker"]] = {"result": m.get("result"), "strike": m.get("floor_strike"), "sub": m.get("yes_sub_title"),
                                  "status": m.get("status")}
        time.sleep(0.15)
    json.dump(cache, open(CACHE, "w"))
    return cache


def league(t):
    s = t.split("-")[0]
    for k in ("NCAAMB", "NCAAWB", "NCAAF", "NBA", "NFL", "NHL"):
        if k in s:
            return k
    return "soccer/other"


def period(t):
    s = t.split("-")[0]
    return "1H" if "1H" in s else "1Q" if "1Q" in s else "1P" if "1P" in s else "full game"


def team_of(t):
    return t.rsplit("-", 1)[1].rstrip("0123456789")


START_CACHE = os.path.join(os.path.dirname(__file__), "..", "data", "spread_leg_starts.json")


def add_starts(obs):
    """Each observation's game start (Kalshi milestone, cached) and whether it was in play then."""
    cache = json.load(open(START_CACHE)) if os.path.exists(START_CACHE) else {}
    for ev in sorted({o["event"] for o in obs}):
        g = ev.split("-", 1)[1]
        if g not in cache:
            cache[g] = cw.game_start(ev)
            time.sleep(0.1)
    json.dump(cache, open(START_CACHE, "w"))
    for o in obs:
        s = cache.get(o["event"].split("-", 1)[1])
        o["start"], o["live"] = s, (None if not s else o["ts"] >= s)


def favorites(obs):
    """event -> favourite team, from PRE-GAME prices only (in-game prices would make the favourite the eventual
    winner - a look-ahead the first version had): the team whose pre-game rungs reached the higher yes price."""
    top = defaultdict(lambda: defaultdict(float))
    for o in obs:
        if o["live"] is not False:
            continue
        top[o["event"]][team_of(o["ticker"])] = max(top[o["event"]][team_of(o["ticker"])], (o["bid"] + o["ask"]) / 2)
    fav = {}
    for ev, d in top.items():
        if len(d) >= 2:
            fav[ev] = max(d, key=d.get)
        elif d and max(d.values()) > .55:
            fav[ev] = next(iter(d))
    return fav


def p_taken(o, which="mid"):
    y = (o["bid"] + o["ask"]) / 2 if which == "mid" else o["ask"] if which == "ask" else o["bid"]
    if o["side"] == "yes":
        return y
    return 1 - ((o["bid"] + o["ask"]) / 2 if which == "mid" else o["bid"] if which == "ask" else o["ask"])


def line(name, v):
    if len(v) < 40:
        return
    by = defaultdict(lambda: [0.0, 0.0])
    for o in v:
        by[o["game"]][0] += o["won"] - o["p"]
        by[o["game"]][1] += o["p"]
    exp = sum(x[1] for x in by.values())
    tot = sum(x[0] for x in by.values())
    se = math.sqrt(sum(x[0] ** 2 for x in by.values())) or 1e-9
    e = tot / exp
    # straight bet at the ask + Kalshi taker fee, for reference
    cost = sum(o["pa"] + 0.07 * o["pa"] * (1 - o["pa"]) for o in v)
    roi = sum(o["won"] for o in v) / cost - 1
    mid = sorted(o["ts"] for o in v)[len(v) // 2]
    halves = []
    for h in (lambda o: o["ts"] < mid, lambda o: o["ts"] >= mid):
        w = [o for o in v if h(o)]
        ex = sum(o["p"] for o in w)
        halves.append((sum(o["won"] for o in w) - ex) / ex if ex else 0)
    print(f"  {name:<34} legs {len(v):5} games {len(by):4}  said {exp / len(v):5.1%} won {sum(o['won'] for o in v) / len(v):5.1%}"
          f"  edge vs mid {e:+6.1%} (z {tot / se:+.1f})  halves {halves[0]:+.0%} / {halves[1]:+.0%}   straight bet at ask {roi:+.1%}")


def main():
    obs = load_obs()
    add_starts(obs)
    res = fetch_results(sorted({o["ticker"] for o in obs}))
    fav = favorites(obs)
    rows = []
    for o in obs:
        r = res.get(o["ticker"]) or {}
        if r.get("result") not in ("yes", "no"):
            continue
        p, pa = p_taken(o), p_taken(o, "ask")
        if not (0.02 < p < 0.98):
            continue
        tm = team_of(o["ticker"])
        rows.append(o | {"p": p, "pa": pa, "won": float((r["result"] == "yes") == (o["side"] == "yes")),
                         "game": o["event"].split("-", 1)[1], "strike": r.get("strike"), "team": tm,
                         "fav": None if o["event"] not in fav else fav[o["event"]] == tm})
    print(f"{len(rows)} settled spread-leg observations, {len({o['game'] for o in rows})} games\n")
    G = [("all", lambda o: True),
         ("side yes (team covers)", lambda o: o["side"] == "yes"), ("side no (team doesn't)", lambda o: o["side"] == "no"),
         ("favourite covers (fav, yes)", lambda o: o["fav"] is True and o["side"] == "yes"),
         ("favourite doesn't (fav, no)", lambda o: o["fav"] is True and o["side"] == "no"),
         ("underdog wins by N (dog, yes)", lambda o: o["fav"] is False and o["side"] == "yes"),
         ("underdog doesn't (dog, no)", lambda o: o["fav"] is False and o["side"] == "no")]
    for lo, hi in ((0, .25), (.25, .45), (.45, .55), (.55, .75), (.75, 1)):
        G.append((f"price {lo:.0%}-{hi:.0%}", lambda o, lo=lo, hi=hi: lo <= o["p"] < hi))
    for lg in ("NBA", "NCAAMB", "NFL", "NCAAF", "NHL", "NCAAWB", "soccer/other"):
        G.append((f"league {lg}", lambda o, lg=lg: league(o["ticker"]) == lg))
    for pr in ("full game", "1H", "1Q", "1P"):
        G.append((f"period {pr}", lambda o, pr=pr: period(o["ticker"]) == pr))
    G += [("pre-game", lambda o: o["live"] is False), ("in play", lambda o: o["live"] is True),
          ("gap 1c", lambda o: o["ask"] - o["bid"] <= .011), ("gap 2-3c", lambda o: .011 < o["ask"] - o["bid"] <= .031),
          ("gap 4c+", lambda o: o["ask"] - o["bid"] > .031)]
    print("ONE CONDITION")
    for name, f in G:
        line(name, [o for o in rows if f(o)])
    print("\nTWO CONDITIONS (groups of 150+ legs where both halves are above zero)")
    found = []
    for i, (n1, f1) in enumerate(G[1:], 1):
        for n2, f2 in G[i + 1:]:
            v = [o for o in rows if f1(o) and f2(o)]
            if len(v) < 150:
                continue
            mid = sorted(o["ts"] for o in v)[len(v) // 2]
            ok = True
            for h in (lambda o: o["ts"] < mid, lambda o: o["ts"] >= mid):
                w = [o for o in v if h(o)]
                if sum(o["won"] for o in w) <= sum(o["p"] for o in w):
                    ok = False
            if ok:
                found.append((sum(o["won"] - o["p"] for o in v) / sum(o["p"] for o in v), f"{n1} + {n2}", v))
    for _, name, v in sorted(found, key=lambda x: -x[0])[:25]:
        line(name[:34], v)
    print(f"\n({len(found)} of the two-condition groups had both halves above zero)")
    fair_view("KALSHI", [o for o in rows if o.get("fair")])
    registered(obs, res, fav)


# Registered 2026-12-13 12:50 PT (Michael: "it already deserves a closer look"), fixed BEFORE any of its data, from
# the two patterns the first look found (each leg judged at its LAST pre-game price, one per leg, luck per game):
#   A. NHL favourite -1.5 covers (yes on the pre-game favourite's 1.5 rung): Dec 3-12 priced 38.8%, won 54.9%, 71 games -
#      but sharp books priced it the same (Pinnacle +1.5 won 46% vs 63% fair), so likely a hot streak, not Kalshi.
#   B. NCAAMB favourite covers (yes on the pre-game favourite's rungs): +7.2% vs mid, 326 games, both halves positive.
# Judged only on games from REG_TS on; decision at 100 games each. A combo of k such legs (different games) is worth
# about (1+e)^k / 1.03 - 1 before the fee (1.03 = the usual combo markup over the legs multiplied).
REG_TS = 1797195000.0          # 2026-12-13 12:50 PT
REG = {"A. NHL favourite -1.5 covers": lambda o, fav, res: "NHLSPREAD" in o["ticker"] and res["strike"] == 1.5
       and fav.get(o["event"]) == team_of(o["ticker"]) and o["side"] == "yes",
       "B. NCAAMB favourite covers": lambda o, fav, res: o["ticker"].startswith("KXNCAAMBSPREAD")
       and fav.get(o["event"]) == team_of(o["ticker"]) and o["side"] == "yes",
       # added 13:50 PT the same day, before any of its data: spread legs priced 70-90c (either side, full game) won
       # 85.9% vs 82.3% priced in Dec 2-13 combo requests (+4.4%, 568 games, both halves up); winner / total legs at
       # 70c+ did not (-0.6% / -1.7%). Judged from games starting after C_TS.
       "C. any spread leg priced 70-90c": lambda o, fav, res: o["start"] >= C_TS and .70 <= p_taken(o) < .90}
C_TS = 1797198600.0            # 2026-12-13 13:50 PT


def registered(obs, res, fav):
    last = {}
    for o in sorted(obs, key=lambda o: o["ts"]):
        r = res.get(o["ticker"]) or {}
        if o["live"] is False and o["start"] and o["start"] >= REG_TS and r.get("result") in ("yes", "no"):
            last[(o["ticker"], o["side"])] = o
    print(f"\nREGISTERED (games starting from Dec 13 12:50 PT; last pre-game price per leg)")
    for name, f in REG.items():
        v = [o for o in last.values() if f(o, fav, res[o["ticker"]])]
        by = defaultdict(lambda: [0.0, 0.0])
        for o in v:
            won = (res[o["ticker"]]["result"] == "yes") == (o["side"] == "yes")
            by[o["event"]][0] += won - p_taken(o)
            by[o["event"]][1] += p_taken(o)
        if not by:
            print(f"  {name:<34} no settled games yet (of 100)")
            continue
        e, ex = sum(x[0] for x in by.values()), sum(x[1] for x in by.values())
        se = math.sqrt(sum(x[0] ** 2 for x in by.values())) / ex
        m = e / ex
        print(f"  {name:<34} legs {len(v):4} games {len(by):3} of 100  edge vs mid {m:+.1%} (range {m - 1.96 * se:+.1%} to "
              f"{m + 1.96 * se:+.1%})  as a 3-leg combo ~{(1 + m) ** 3 / 1.03 - 1:+.0%}")


# --- Polymarket US (2026-12-13, Michael: "also incorporate polymarket with kalshi too") ----------------------------
PM_DB = os.path.join(os.path.dirname(__file__), "..", "data", "pm_combo_watch.db")
PM_CACHE = os.path.join(os.path.dirname(__file__), "..", "data", "pm_spread_leg_results.json")


def pm_results(slugs):
    """{slug: {"long": settled value of the long side or None, "sign": "+"/"-" of the covering line, "status"}}, cached."""
    import re
    from bot import pm_combo_watch as pm
    cache = json.load(open(PM_CACHE)) if os.path.exists(PM_CACHE) else {}
    todo = [x for x in slugs if x not in cache or cache[x].get("long") is None]
    now = time.time()
    for i, slug in enumerate(todo):
        try:
            m = pm.market(slug, now, max_age=0) or {}
        except Exception:  # noqa: BLE001 - leave it for next time
            continue
        mm = re.search(r"covers? an? ([+-])\s*\d", m.get("description") or "")
        cache[slug] = {"long": pm.leg_value(slug, "long", now), "sign": mm.group(1) if mm else None}
        time.sleep(0.25)
        if i % 200 == 199:
            json.dump(cache, open(PM_CACHE, "w"))
    json.dump(cache, open(PM_CACHE, "w"))
    return cache


def pm_main():
    from bot import pm_combo_watch as pm
    c = sqlite3.connect(PM_DB)
    seen, obs = set(), []
    for ts, legs_s in c.execute("SELECT ts, legs FROM rfq WHERE legs LIKE '%spread%'"):
        for lg in json.loads(legs_s):
            if "spread" not in (lg.get("type") or ""):
                continue
            k = (lg["slug"], lg["side"], int(ts // 3600))
            if k in seen:
                continue
            seen.add(k)
            obs.append({"ts": ts, "slug": lg["slug"], "side": lg["side"], "p": (lg["bid"] + lg["ask"]) / 2, "pa": lg["ask"],
                        "live": None if not lg.get("start") else ts >= lg["start"], "fair": lg.get("sharp_p"),
                        "game": pm.game_of(lg["slug"]), "lg": pm.league_of(lg["slug"])})
    res = pm_results(sorted({o["slug"] for o in obs}))
    rows = []
    for o in obs:
        r = res.get(o["slug"]) or {}
        if r.get("long") is None or not .02 < o["p"] < .98:
            continue
        v = r["long"] if o["side"] == "long" else 1 - r["long"]
        fav = None if not r.get("sign") else (r["sign"] == "-") == (o["side"] == "long")
        rows.append(o | {"won": v, "fav": fav})
    print(f"\nPOLYMARKET US: {len(rows)} settled spread-leg observations, {len({o['game'] for o in rows})} games "
          f"(one per leg per hour; price = mid)")
    G = [("all", lambda o: True), ("favourite covers", lambda o: o["fav"] is True), ("favourite doesn't", lambda o: o["fav"] is False),
         ("pre-game", lambda o: o["live"] is False), ("in play", lambda o: o["live"] is True)]
    for lo, hi in ((0, .25), (.25, .45), (.45, .55), (.55, .75), (.75, 1)):
        G.append((f"price {lo:.0%}-{hi:.0%}", lambda o, lo=lo, hi=hi: lo <= o["p"] < hi))
    for lg in ("CBB", "NBA", "NFL", "NHL", "CFB", "WCBB", "UCL"):
        G.append((f"league {lg}", lambda o, lg=lg: o["lg"] == lg))
    for lg in ("CBB", "NHL"):
        G.append((f"{lg} favourite covers", lambda o, lg=lg: o["lg"] == lg and o["fav"] is True))
    for name, f in G:
        line(name, [o for o in rows if f(o)])
    fair_view("POLYMARKET US", [o for o in rows if o.get("fair")])


def fair_view(title, rows):
    """Do legs priced under the sharp books' fair price win more? (fair recorded from 2026-12-13 for Polymarket and
    alternate Kalshi rungs; Kalshi main lines since 2026-12-02)."""
    print(f"\n{title}: price vs sharp fair - {len(rows)} legs with a fair price")
    E = lambda o: o["fair"] / o["p"] - 1   # noqa: E731
    for lo, hi in ((-9, -.05), (-.05, -.02), (-.02, .02), (.02, .05), (.05, .10), (.10, 9)):
        line(f"fair vs mid {lo:+.0%}..{hi:+.0%}", [o for o in rows if lo <= E(o) < hi])
    line("fair above the ASK", [o | {"p": o["pa"]} for o in rows if o["fair"] > o["pa"]])


if __name__ == "__main__":
    if "--pm" in sys.argv:
        pm_main()
    else:
        main()
