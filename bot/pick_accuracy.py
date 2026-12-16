"""How accurate is the pick'em page's Edge number? (2026-12-04, Michael: "when it says +5.5% i want to see how accurate
it is based on all these sharp books and stuff after the filter ... also give a variation too (confidence interval)").

Every pick the pick test recorded (bot/pick_test.py, table picks in data/bet_test.db) at 0%+ shown edge, the FIRST
moment each side showed up, judged three ways - each with a 95% range counted per game (picks of one game move
together, so a game is one unit, bot/move_lab.cluster):
  - Edge at kickoff: the same books at the same number at the start, times the app's payout. Not luck-dependent: this
    is the best check of whether the shown edge was real;
  - Actual result per $1: the pick won or lost (noisy: a pick is ~a coin flip);
  - Said vs happened: the average chance shown vs how often it hit.
Split by the shown edge (is a +5.5% really +5.5%?), by how the price was built (3+ books / 1-2 / nearby number), and by
the page's filters. Real-payout apps only (Underdog, Sleeper, Pick6): PrizePicks' payout is assumed, so it's left out.
Read-only. `python -m bot.pick_accuracy`.
"""
from __future__ import annotations

import collections
import json
import math
import sqlite3
import threading
import time

from . import bet_test as bt
from .move_lab import cluster

APPS = ("underdog_std", "underdog", "sleeper", "pick6")
APP_NAME = {"underdog_std": "Underdog entries", "underdog": "Underdog singles", "sleeper": "Sleeper", "pick6": "DK Pick6"}
EDGE_BANDS = ((0, .02, "0-2%"), (.02, .04, "2-4%"), (.04, .06, "4-6%"), (.06, .10, "6-10%"), (.10, 9, "10%+"))
CLOSE_FIX_TS = 1796358300.0   # before this, a nearby-only pick's kickoff price came from an estimate (bot/pick_test.py)
_cache = {"t": 0.0, "v": None}
_lock = threading.Lock()


def basis(p: dict) -> str:
    if p.get("fbasis") == "1-sided":          # 2026-12-07: one-sided book prices at the number (ev_screener.ONE_SIDED_RATIO)
        return "one-sided prices"
    return "3+ books" if p["n_best"] >= 3 else "1-2 books" if p["n_best"] >= 1 else "nearby number"


# A pick paying this much or more per pick is a long shot (fair chance under ~45%). 2026-12-07 (Michael: "player odds
# that are extremely low ... might distort the results"): kickoff edge by per-pick payout over 3,550 graded picks -
# under x2.2 -2.3%, x2.2-3 -5.2%, x3-6 -12.8%; Exchange agrees' paper profit came from 4 long shots (-6% without them).
LONG_PAY = 2.2
NHL4_TS = 1796688600.0          # 2026-12-07 16:10 PT: the NHL 4+ books test counts from here
GRP_TS = 1797307800.0           # 2026-12-14 20:10 PT: the grouping tests below count from here


def bar(p: dict) -> float:
    return .04 if p.get("fbasis") == "1-sided" else .02 if p["n_best"] >= 3 else .04 if p["n_best"] >= 1 else .05


def band(e: float) -> str:
    return next(n for lo, hi, n in EDGE_BANDS if lo <= e < hi)


def broad(p: dict) -> bool:
    """The page's "Broader" agreement check (2026-12-04). Pure."""
    if p["edge"] < .02 or p["n_best"] < 2:
        return False
    dk = (p.get("books") or {}).get("draftkings")
    ex = p["p_exch"] is not None and p["p_exch"] * p["mult"] / p["be"] - 1 >= .02
    return ex or (dk is not None and dk * p["mult"] / p["be"] - 1 >= .02) or (p["n_best"] >= 3 and (p.get("spread") or 1) <= .03)


def load_all(db: str | None = None) -> dict[str, list[dict]]:
    """Every recorded moment of every pick at 0%+, oldest first, by pick (bkey). A pick is re-recorded when its
    class changes (payout, books, edge tier), so a pick shown at +0.5% can clear a filter 40 minutes later."""
    c = sqlite3.connect(f"file:{db or bt.DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute(
        "SELECT ts, app, bkey, event_id, league, game, player, stat, start, line, side, mult, be, p_best, p_sharp, p_exch, n_best, n_agree, n_fresh, spread, edge, flags, "
        "close_p, close_done, close_est, close_mline, app_line, result, actual, detail "
        "FROM picks WHERE edge IS NOT NULL AND edge >= 0 AND p_best IS NOT NULL ORDER BY ts")]
    c.close()
    out: dict[str, list[dict]] = {}
    for r in rows:
        if r["app"] not in APPS:
            continue
        try:
            d = json.loads(r.pop("detail") or "{}") or {}
            r["books"], r["fbasis"] = d.get("books") or {}, d.get("basis")
        except ValueError:
            r["books"], r["fbasis"] = {}, None
        out.setdefault(r["bkey"], []).append(r)
    tag_groups(out)
    return out


GROUP_WINDOW_S = 1800


def tag_groups(by_key: dict[str, list[dict]]) -> None:
    """Grouping tags, using only what was known at each moment (2026-12-14, Michael: "other ways to discover volume
    (grouping picks and stuff)"). On every recorded moment:
      g_apps    = how many apps showed this same prop (game, stat, number, side) at 0%+ in the last 30 minutes, itself included;
      g_stats   = how many of this player's stats pointed the same way (all overs / all unders) in the last 30 minutes;
      g_players = how many players in this game had a pick the same way in the last 30 minutes;
      rise      = edge now minus the edge when this pick was first shown (books moved, the app didn't).
    In place."""
    allm = sorted((r for rs in by_key.values() for r in rs), key=lambda r: r["ts"])
    seen: dict = collections.defaultdict(list)
    first: dict = {}
    for r in allm:
        odd = r["bkey"].split("|")[1] if "|" in r["bkey"] else r["bkey"]
        for tag, key, val in (("g_apps", ("a", r["event_id"], odd, r["line"], r["side"]), r["app"]),
                              ("g_stats", ("s", r["event_id"], r.get("player"), r["side"]), r.get("stat")),
                              ("g_players", ("p", r["event_id"], r["side"]), r.get("player"))):
            seen[key].append((r["ts"], val))
            r[tag] = len({v for t, v in seen[key] if r["ts"] - t <= GROUP_WINDOW_S})
        f0 = first.setdefault(r["bkey"], (r["edge"], r.get("p_best"), r["ts"]))
        r["rise"] = r["edge"] - f0[0]
        r["prise"] = (r.get("p_best") or 0) - (f0[1] or 0)        # the books' chance itself moved toward the pick
        r["since"] = r["ts"] - f0[2]                          # seconds on the board at 0%+ before this moment


def first_passing(by_key: dict[str, list[dict]], f) -> list[dict]:
    """Each pick once, at the FIRST moment it passes f (2026-12-07: counting only the first moment a pick showed up
    missed the 218 of 462 Broader picks that qualified later - median 39 min later; the page shows them then). Pure."""
    return [next(r for r in rs if f(r)) for rs in by_key.values() if any(f(r) for r in rs)]


def load(db: str | None = None) -> list[dict]:
    """Each pick at the first moment it showed up at 0%+."""
    return [rs[0] for rs in load_all(db).values()]


def kick_any(p: dict) -> float | None:
    """The pick's side's kickoff chance: the books' price at the pick's exact number when there is one, else the
    moved-line estimate (pick_test.kickoff_estimate). Pure."""
    if not p.get("close_done"):
        return None
    if p["close_p"] is not None and not (p["n_best"] == 0 and p["ts"] < CLOSE_FIX_TS):
        return p["close_p"]
    return p.get("close_est")


def moved_way(p: dict) -> int | None:
    """+1 the books' number at kickoff moved the pick's way, -1 against, 0 same, None unknown. Pure."""
    m = p.get("close_mline")
    if m is None or not p.get("close_done"):
        return None
    d = (m - p["line"]) * (1 if p["side"] == "over" else -1)
    return 1 if d > 0 else -1 if d < 0 else 0


def judge(ps: list[dict]) -> dict | None:
    """Shown edge vs kickoff edge vs result, with 95% ranges by game. Pure."""
    if not ps:
        return None
    cl = [p for p in ps if p["close_done"] and p["close_p"] is not None and not (p["n_best"] == 0 and p["ts"] < CLOSE_FIX_TS)]
    gr = [p for p in ps if p["result"] in ("win", "loss")]
    shown = sum(p["edge"] for p in ps) / len(ps)
    k = cluster([(p["event_id"], p["close_p"] * p["mult"] / p["be"] - 1, 1.0) for p in cl])
    a = cluster([(p["event_id"], (p["mult"] / p["be"] if p["result"] == "win" else 0) - 1, 1.0) for p in gr])
    h = cluster([(p["event_id"], (p["result"] == "win") - p["p_best"], 1.0) for p in gr])      # hit minus said
    said = sum(p["p_best"] for p in gr) / len(gr) if gr else None
    ka = [(p, kick_any(p)) for p in ps]
    ka = [(p, q) for p, q in ka if q is not None]
    k2 = cluster([(p["event_id"], q * p["mult"] / p["be"] - 1, 1.0) for p, q in ka])
    mw = [moved_way(p) for p in ps]
    mw = [x for x in mw if x is not None]
    return {"n": len(ps), "games": len({p["event_id"] for p in ps}), "shown": shown,
            "kick": None if not k else {"m": k[0], "lo": k[1], "hi": k[2], "n": len(cl), "games": len({p["event_id"] for p in cl})},
            "kept": None if not k or shown <= 0 else k[0] / shown,
            "result": None if not a else {"m": a[0], "lo": a[1], "hi": a[2], "n": len(gr), "games": len({p["event_id"] for p in gr})},
            "said": said, "hit": None if not gr else sum(p["result"] == "win" for p in gr) / len(gr),
            "hit_gap": None if not h else {"m": h[0], "lo": h[1], "hi": h[2]},
            # kickoff edge counting the moved-line estimate too (2026-12-14): covers ~twice the picks
            "kick_all": None if not k2 else {"m": k2[0], "lo": k2[1], "hi": k2[2], "n": len(ka), "games": len({p["event_id"] for p, _ in ka})},
            "moved": None if not mw else {"n": len(mw), "with": sum(x > 0 for x in mw) / len(mw), "against": sum(x < 0 for x in mw) / len(mw)}}


FILTERS = [
    ("all", "Every pick at 0%+", lambda p: True),
    ("bar", "Clears its bar (page default)", lambda p: p["edge"] >= bar(p)),
    ("bar_exch", "Clears its bar + exchange agrees (page default)", lambda p: p["edge"] >= bar(p) and p["p_exch"] is not None
     and p["p_exch"] * p["mult"] / p["be"] - 1 >= .02),
    ("b3", "3+ books, 2%+", lambda p: p["n_best"] >= 3 and p["edge"] >= .02),
    ("broad", "Broader agreement (2+ books; exchange or DraftKings 2%+ or books within 3 pts)", lambda p: broad(p)),
    # 2026-12-13 (Michael: "broader is good and good for exchange"): Broader, and an exchange also says 2%+.
    ("broad_exch", "Broader + exchange agrees (2+ books, 2%+, exchange 2%+)", lambda p: broad(p) and p["p_exch"] is not None
     and p["p_exch"] * p["mult"] / p["be"] - 1 >= .02),
    # 2026-12-07: found by searching ~800 simple rules on near-even picks (the one with the most picks whose kickoff
    # edge range stayed above zero, besides Broader): +0.9% at kickoff (0..+2), 142 picks / 34 games. A search finds
    # something by luck, so it's a hypothesis - judged only on picks after NHL4_TS.
    ("nhl4", "NHL, 4+ books at the number, near-even (found by search Dec 7 - unproven)",
     lambda p: p.get("league") == "NHL" and p["n_best"] >= 4 and p["mult"] / p["be"] < LONG_PAY and p["ts"] >= NHL4_TS),
    # 2026-12-14 grouping tests (Michael: "create some more category to test ... grouping picks"). Back-test on Nov 30 -
    # Dec 13 picks, near-even (under x2.2), first moment each passed - picked AFTER looking, so judged only from GRP_TS:
    #   sleeper   Sleeper 0%+: 465 picks / 154 games, kickoff -3.2% but result +5.9% (-2..+14). Judge it by RESULTS.
    #   apps2     same prop 0%+ on 2+ apps: 569 / 143 games, kickoff -3.8%, result +9.4% (0..+19), hit 61.5% vs said 57.9%
    #   apps2_b3  that, priced by 3+ books: 154 / 58 games, kickoff -0.5%, result +27.7% (+10..+45), hit 69% vs said 56%
    #   rose      edge rose 2+ pts since first shown, 2+ books: 253 / 113 games, kickoff +1.7% (+0.8..+2.7), both halves up
    #   stack     player 2+ stats the same way: 2,058 / 179 games, kickoff -2.5%, result +0.5% (a control - nothing seen)
    #   lean      game 4+ players the same way: 1,698 / 139 games, kickoff -2.1%, result -0.9% (control)
    ("sleeper", "Sleeper, every near-even pick at 0%+ (judge by results; from Dec 14)",
     lambda p: p["app"] == "sleeper" and p["mult"] / p["be"] < LONG_PAY and p["ts"] >= GRP_TS),
    ("apps2", "Same prop +EV on 2+ apps at once (from Dec 14)",
     lambda p: p.get("g_apps", 1) >= 2 and p["mult"] / p["be"] < LONG_PAY and p["ts"] >= GRP_TS),
    ("apps2_b3", "Same prop +EV on 2+ apps, 3+ books at the number (from Dec 14)",
     lambda p: p.get("g_apps", 1) >= 2 and p["n_best"] >= 3 and p["mult"] / p["be"] < LONG_PAY and p["ts"] >= GRP_TS),
    ("rose", "Edge rose 2+ pts since first shown, 2+ books (from Dec 14)",
     lambda p: p.get("rise", 0) >= .02 and p["n_best"] >= 2 and p["mult"] / p["be"] < LONG_PAY and p["ts"] >= GRP_TS),
    ("stack", "Player: 2+ of his stats point the same way (control, from Dec 14)",
     lambda p: p.get("g_stats", 1) >= 2 and p["mult"] / p["be"] < LONG_PAY and p["ts"] >= GRP_TS),
    ("lean", "Game: 4+ players' picks point the same way (control, from Dec 14)",
     lambda p: p.get("g_players", 1) >= 4 and p["mult"] / p["be"] < LONG_PAY and p["ts"] >= GRP_TS),
]


def compute(db: str | None = None) -> dict:
    by_key = load_all(db)
    ps = [rs[0] for rs in by_key.values()]
    out = {"ts": time.time(), "n": len(ps), "filters": [], "by_edge": {}, "by_basis": {}, "by_app": {}}
    for key, name, f in FILTERS:
        v = first_passing(by_key, f)
        out["filters"].append({"key": key, "name": name, **(judge(v) or {"n": 0})})
        g = collections.defaultdict(list)
        for p in v:
            g[band(p["edge"])].append(p)
        out["by_edge"][key] = [{"band": n, **(judge(g[n]) or {"n": 0})} for _, _, n in EDGE_BANDS]
    g = collections.defaultdict(list)
    for p in ps:
        g[basis(p)].append(p)
    for b in ("3+ books", "1-2 books", "one-sided prices", "nearby number"):
        gb = collections.defaultdict(list)
        for p in g[b]:
            gb[band(p["edge"])].append(p)
        out["by_basis"][b] = {"all": judge(g[b]), "bands": [{"band": n, **(judge(gb[n]) or {"n": 0})} for _, _, n in EDGE_BANDS]}
    for a in APPS:
        out["by_app"][APP_NAME[a]] = judge(first_passing(by_key, lambda p, a=a: p["app"] == a and p["edge"] >= bar(p)))
    return out


def cached(max_age: float = 600) -> dict:
    with _lock:
        if not _cache["v"] or time.time() - _cache["t"] > max_age:
            _cache["v"], _cache["t"] = compute(), time.time()
        return _cache["v"]


def _f(x, d=1):
    return "   -  " if x is None else f"{100 * x:+.{d}f}%"


def _r(j):
    if not j:
        return "-"
    return f"{_f(j['m'])} ({_f(j['lo'], 0).strip() if j['lo'] is not None else '?'}..{_f(j['hi'], 0).strip() if j['hi'] is not None else '?'}, {j['games']}g)"


def report(o: dict):
    print(f"{o['n']:,} picks at 0%+ shown edge (first moment each was shown), real-payout apps.\n")
    hdr = f"  {'':40} {'picks':>6} {'shown':>7}   {'edge at kickoff (95% range)':34} {'actual result per $1':34} said->hit"
    print("BY FILTER")
    print(hdr)
    for r in o["filters"]:
        if r["n"]:
            print(f"  {r['name'][:40]:40} {r['n']:6} {_f(r['shown']):>7}   {_r(r['kick']):34} {_r(r['result']):34} "
                  f"{'' if r['said'] is None else f'{100 * r[chr(115)+chr(97)+chr(105)+chr(100)]:.1f}->{100 * r[chr(104)+chr(105)+chr(116)]:.1f}'}")
    for key, name, _ in FILTERS:
        print(f"\nBY SHOWN EDGE - {name}")
        print(hdr)
        for r in o["by_edge"][key]:
            if r["n"]:
                print(f"  {r['band']:40} {r['n']:6} {_f(r['shown']):>7}   {_r(r['kick']):34} {_r(r['result']):34}")
    print("\nBY HOW THE PRICE WAS BUILT (every pick 0%+)")
    for b, v in o["by_basis"].items():
        a = v["all"]
        if a:
            print(f"  {b:40} {a['n']:6} {_f(a['shown']):>7}   {_r(a['kick']):34} {_r(a['result']):34}")
    print("\nBY APP (clears its bar)")
    for a, v in o["by_app"].items():
        if v:
            print(f"  {a:40} {v['n']:6} {_f(v['shown']):>7}   {_r(v['kick']):34} {_r(v['result']):34}")


if __name__ == "__main__":
    report(compute())
