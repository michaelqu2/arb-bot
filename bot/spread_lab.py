"""Spread category lab (2026-12-15, Michael: "run more study, data collection with categories of the spread").

tools/spread_legs.py only sees spread legs someone put in a combo request - a biased sample (people pick legs they
like). This records EVERY rung of every Kalshi full-game spread market in the combo collection, pre-game, so each
category below is judged on all legs, not chosen ones.

Every SNAP_EVERY_S (20 min) for each spread event starting within 36 h: every rung's yes bid / ask (Kalshi /markets).
Per rung it keeps the first snapshot and the LAST one before the start (the "kickoff" price), then Kalshi's result.
Each rung gives two legs: YES = team wins by more than L ("-L"), NO = the other team covers "+L".

Report (`python -m bot.spread_lab`): legs priced by the last pre-game mid, 3-97c, gap <= 6c, grouped by price band,
league, line, favourite/underdog side, gap, lead time, and a few combinations. For each: legs, games, average price,
won, edge at the mid (won / price - 1, range over games), edge buying at the ask + taker fee, and the two halves of time.
All data counts from REG_TS - nothing was looked at before the categories were fixed.
"""
from __future__ import annotations

import argparse
import collections
import json
import logging
import math
import os
import sqlite3
import time
from datetime import datetime

from . import combo_watch as cw

log = logging.getLogger("arb_bot.spread_lab")

DB = os.path.join(os.path.dirname(__file__), "..", "data", "spread_lab.db")
COLLECTION = "KXMVECROSSCATEGORY-R"
SNAP_EVERY_S = 20 * 60
LOOKAHEAD_S = 36 * 3600
REG_TS = 1797390000.0      # 2026-12-15 19:00 PT: categories fixed before any data

SCHEMA = """CREATE TABLE IF NOT EXISTS rungs (ticker TEXT PRIMARY KEY, event TEXT, series TEXT, team TEXT, line REAL,
 start REAL, first_ts REAL, first_bid REAL, first_ask REAL, last_ts REAL, last_bid REAL, last_ask REAL, n_snap INTEGER,
 result TEXT, settled_ts REAL)"""


def conn(path: str | None = None):
    p = path or DB
    os.makedirs(os.path.dirname(p), exist_ok=True)
    c = sqlite3.connect(p, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute(SCHEMA)
    c.execute("PRAGMA journal_mode=WAL")
    c.commit()
    return c


def is_full_spread(ev: str) -> bool:
    s = ev.split("-")[0]
    return s.endswith("SPREAD") and not any(x in s for x in ("1H", "2H", "1Q", "2Q", "3Q", "4Q", "1P", "2P", "3P"))


def team_line(ticker: str) -> tuple[str, float] | None:
    """'...-NYR3' -> ('NYR', 2.5). Pure."""
    suf = ticker.rsplit("-", 1)[-1]
    d = "".join(ch for ch in suf if ch.isdigit())
    t = suf[: len(suf) - len(d)] if d and suf.endswith(d) else None
    return (t, int(d) - 0.5) if t and d else None


def _f(x):
    try:
        v = float(x)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def snapshot(c, now: float | None = None, fetch=None) -> int:
    """One pass over every spread event in the collection. Returns rungs written."""
    now = now or time.time()
    fetch = fetch or cw.get
    j = fetch(f"/multivariate_event_collections/{COLLECTION}") or {}
    evs = [e["ticker"] for e in (j.get("multivariate_contract") or {}).get("associated_events") or [] if is_full_spread(e["ticker"])]
    n = 0
    for ev in evs:
        st = cw.game_start(ev, now)
        if st is None or not 0 < st - now <= LOOKAHEAD_S:
            continue
        mj = fetch("/markets", event_ticker=ev, limit=200) or {}
        for m in mj.get("markets") or []:
            tl = team_line(m["ticker"])
            bid, ask = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
            if not tl or bid is None or ask is None or not bid < ask:
                continue
            c.execute("""INSERT INTO rungs (ticker, event, series, team, line, start, first_ts, first_bid, first_ask,
                last_ts, last_bid, last_ask, n_snap) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)
                ON CONFLICT(ticker) DO UPDATE SET start=excluded.start, last_ts=excluded.last_ts, last_bid=excluded.last_bid,
                last_ask=excluded.last_ask, n_snap=n_snap+1""",
                      (m["ticker"], ev, ev.split("-")[0], tl[0], tl[1], st, now, bid, ask, now, bid, ask))
            n += 1
        time.sleep(0.05)
    c.commit()
    return n


def settle(c, now: float | None = None, fetch=None) -> int:
    now = now or time.time()
    fetch = fetch or cw.get
    todo = [r[0] for r in c.execute("SELECT ticker FROM rungs WHERE result IS NULL AND start < ?", (now - 4 * 3600,))]
    n = 0
    for i in range(0, len(todo), 100):
        j = fetch("/markets", tickers=",".join(todo[i:i + 100]), limit=100) or {}
        for m in j.get("markets") or []:
            if m.get("result") in ("yes", "no"):
                c.execute("UPDATE rungs SET result=?, settled_ts=? WHERE ticker=?", (m["result"], now, m["ticker"]))
                n += 1
            elif m.get("status") in ("settled", "finalized") or now - (m.get("close_ts") or now) > 10 * 86400:
                c.execute("UPDATE rungs SET result='void', settled_ts=? WHERE ticker=?", (now, m["ticker"]))
    c.commit()
    return n


# --- legs and categories -------------------------------------------------------------------------------------------

LEAGUE = [("NCAAMB", "College basketball (M)"), ("NCAAWB", "College basketball (W)"), ("NCAAF", "College football"),
          ("NHL", "NHL"), ("NBA", "NBA"), ("NFL", "NFL")]


def league_of(series: str) -> str:
    return next((n for k, n in LEAGUE if k in series), "Soccer / other")


def fav_teams(rows: list[dict]) -> dict:
    """event -> favourite team code: the team whose rungs at a shared line price higher (else whose best rung is
    higher). Pure."""
    by = collections.defaultdict(lambda: collections.defaultdict(dict))
    for r in rows:
        by[r["event"]][r["team"]][r["line"]] = (r["last_bid"] + r["last_ask"]) / 2
    out = {}
    for ev, teams in by.items():
        if len(teams) != 2:
            if len(teams) == 1:
                t = next(iter(teams))
                # only one team listed: it's the favourite when its smallest rung is above 50c
                lo = teams[t][min(teams[t])]
                out[ev] = t if lo > 0.5 else None
            continue
        a, b = list(teams)
        shared = set(teams[a]) & set(teams[b])
        if shared:
            ln = min(shared)
            out[ev] = a if teams[a][ln] > teams[b][ln] else b
        else:
            out[ev] = a if max(teams[a].values()) > max(teams[b].values()) else b
    return out


def legs(rows: list[dict]) -> list[dict]:
    """Two legs per settled rung, priced at the last pre-game mid. Pure."""
    fav = fav_teams(rows)
    out = []
    for r in rows:
        if r["result"] not in ("yes", "no") or r["last_bid"] is None:
            continue
        mid, gap = (r["last_bid"] + r["last_ask"]) / 2, r["last_ask"] - r["last_bid"]
        f = fav.get(r["event"])
        is_fav = None if f is None else (r["team"] == f)
        for side in ("yes", "no"):
            p = mid if side == "yes" else 1 - mid
            ask = r["last_ask"] if side == "yes" else 1 - r["last_bid"]
            # what the leg is: fav -L (fav covers), dog +L (dog covers), dog -L (dog wins by L), fav +L
            kind = None if is_fav is None else {(True, "yes"): "Favourite -L", (True, "no"): "Underdog +L",
                                                 (False, "yes"): "Underdog -L (wins by L)", (False, "no"): "Favourite +L"}[(is_fav, side)]
            out.append({"game": cw.game_of(r["event"]), "league": league_of(r["series"]), "line": r["line"], "p": p, "ask": ask,
                        "gap": gap, "won": int(r["result"] == side), "kind": kind, "lead_h": (r["start"] - r["last_ts"]) / 3600,
                        "drift": (mid - (r["first_bid"] + r["first_ask"]) / 2) * (1 if side == "yes" else -1),
                        "ts": r["start"]})
    return [x for x in out if 0.03 <= x["p"] <= 0.97 and x["gap"] <= 0.06]


def band(p):
    for lo, hi, n in ((0, .3, "<30c"), (.3, .5, "30-50c"), (.5, .65, "50-65c"), (.65, .75, "65-75c"), (.75, .85, "75-85c"),
                      (.85, .92, "85-92c"), (.92, 1, "92-97c")):
        if lo <= p < hi:
            return n


def line_band(l):
    return "line <2" if l < 2 else "line 2-5" if l < 5 else "line 5-10" if l < 10 else "line 10+"


def core(x):
    return 0.70 <= x["p"] <= 0.92 and x["line"] < 5 and x["league"] not in ("NBA", "NFL") and x["gap"] <= 0.04


CATEGORIES = [
    ("All legs", lambda x: True),
    *[(f"Price {b}", (lambda b: lambda x: band(x["p"]) == b)(b)) for b in ("<30c", "30-50c", "50-65c", "65-75c", "75-85c", "85-92c", "92-97c")],
    # 2026-12-16 fix: league / line / book-gap / drift categories used to hold BOTH legs of every rung (team -L and the
    # other team +L), which cancel by construction (always 50% won, 0% edge). They now count only the LIKELY side
    # (priced 50c+), the side the combo buyer actually takes.
    *[(f"{n} (likely side)", (lambda n: lambda x: x["league"] == n and x["p"] >= 0.5)(n)) for _, n in LEAGUE],
    ("Soccer / other (likely side)", lambda x: x["league"] == "Soccer / other" and x["p"] >= 0.5),
    *[(f"{b} (likely side)", (lambda b: lambda x: line_band(x["line"]) == b and x["p"] >= 0.5)(b)) for b in ("line <2", "line 2-5", "line 5-10", "line 10+")],
    *[(k, (lambda k: lambda x: x["kind"] == k)(k)) for k in ("Favourite -L", "Underdog +L", "Underdog -L (wins by L)", "Favourite +L")],
    ("Tight book, gap <=2c (likely side)", lambda x: x["gap"] <= 0.02 and x["p"] >= 0.5),
    ("Wider book, gap 3-6c (likely side)", lambda x: x["gap"] > 0.02 and x["p"] >= 0.5),
    ("Moved our way 2c+ (likely side)", lambda x: x["drift"] >= 0.02 and x["p"] >= 0.5),
    ("Moved against 2c+ (likely side)", lambda x: x["drift"] <= -0.02 and x["p"] >= 0.5),
    ("Core rule (70-92c, line <5, not NBA/NFL, gap <=4c)", core),
    ("Core rule, college basketball", lambda x: core(x) and x["league"].startswith("College basketball")),
    ("Core rule, NHL", lambda x: core(x) and x["league"] == "NHL"),
    ("Core rule, soccer / other", lambda x: core(x) and x["league"] == "Soccer / other"),
    ("Core rule, favourite side", lambda x: core(x) and x["kind"] in ("Favourite -L", "Favourite +L")),
    ("Core rule, underdog +L", lambda x: core(x) and x["kind"] == "Underdog +L"),
    ("NHL favourite -1.5 (wins by 2+)", lambda x: x["league"] == "NHL" and x["kind"] == "Favourite -L" and x["line"] == 1.5),
    ("NHL underdog +1.5", lambda x: x["league"] == "NHL" and x["kind"] == "Underdog +L" and x["line"] == 1.5),
    ("70-92c, NBA/NFL (control)", lambda x: 0.70 <= x["p"] <= 0.92 and x["league"] in ("NBA", "NFL")),
    ("70-92c, line 5+ (control)", lambda x: 0.70 <= x["p"] <= 0.92 and x["line"] >= 5),
]


def fee(p):
    return 0.07 * p * (1 - p)


def cluster(items):
    """(mean per $1, lo, hi) over games. items = (game, won, cost). Pure."""
    tot = sum(c for _, _, c in items)
    if not tot:
        return None
    m = sum(w for _, w, _ in items) / tot - 1
    g = collections.defaultdict(float)
    for k, w, c in items:
        g[k] += w - (1 + m) * c
    if len(g) < 8:
        return m, None, None
    se = math.sqrt(sum(v * v for v in g.values()) * len(g) / (len(g) - 1)) / tot
    return m, m - 1.96 * se, m + 1.96 * se


def summarize(lg: list[dict]) -> list[dict]:
    out = []
    ts = sorted(x["ts"] for x in lg)
    mid_t = ts[len(ts) // 2] if ts else 0
    for name, fn in CATEGORIES:
        xs = [x for x in lg if fn(x)]
        if not xs:
            out.append({"name": name, "n": 0})
            continue
        at_mid = cluster([(x["game"], x["won"], x["p"]) for x in xs])
        at_ask = cluster([(x["game"], x["won"], x["ask"] + fee(x["ask"])) for x in xs])
        h1 = cluster([(x["game"], x["won"], x["p"]) for x in xs if x["ts"] < mid_t])
        h2 = cluster([(x["game"], x["won"], x["p"]) for x in xs if x["ts"] >= mid_t])
        out.append({"name": name, "n": len(xs), "games": len({x["game"] for x in xs}), "avg_p": sum(x["p"] for x in xs) / len(xs),
                    "won": sum(x["won"] for x in xs) / len(xs), "mid": at_mid, "ask": at_ask, "h1": h1 and h1[0], "h2": h2 and h2[0]})
    return out


def verdict(s: dict) -> str:
    if not s["n"] or s["games"] < 30:
        return "too early"
    m, lo, hi = s["mid"]
    if lo is not None and lo > 0 and (s["h1"] or 0) > 0 and (s["h2"] or 0) > 0:
        return "PROMISING"
    if hi is not None and hi < 0:
        return "overpriced"
    return "unclear"


def report(path: str | None = None):
    c = conn(path)
    rows = [dict(r) for r in c.execute("SELECT * FROM rungs WHERE first_ts >= ?", (REG_TS,))]
    lg = legs(rows)
    tot = c.execute("SELECT COUNT(*), COUNT(DISTINCT event), SUM(result IS NOT NULL) FROM rungs").fetchone()
    print(f"spread lab: {tot[0]} rungs / {tot[1]} games recorded, {tot[2] or 0} settled; {len(lg)} gradeable legs")
    print(f"{'category':52} {'legs':>5} {'games':>5} {'price':>6} {'won':>6} {'edge@mid (range)':>22} {'@ask+fee':>9} {'half1':>7} {'half2':>7}  verdict")
    pct = lambda v: "   -  " if v is None else f"{v * 100:+6.1f}%"
    for s in summarize(lg):
        if not s["n"]:
            print(f"{s['name']:52} {0:>5}")
            continue
        m, lo, hi = s["mid"]
        rng = f"{m * 100:+.1f}% ({lo * 100:+.0f}..{hi * 100:+.0f})" if lo is not None else f"{m * 100:+.1f}%"
        print(f"{s['name']:52} {s['n']:>5} {s['games']:>5} {s['avg_p']:>6.2f} {s['won']:>6.1%} {rng:>22} {pct(s['ask'][0]):>9} "
              f"{pct(s['h1']):>7} {pct(s['h2']):>7}  {verdict(s)}")


def run():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    c = conn()
    while True:
        now = time.time()
        try:
            n = snapshot(c, now)
            s = settle(c, now)
            log.info("spread lab: %d rungs snapped, %d settled", n, s)
        except Exception:  # noqa: BLE001
            log.exception("spread lab pass")
        time.sleep(max(60, SNAP_EVERY_S - (time.time() - now)))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="store_true")
    a = ap.parse_args()
    run() if a.run else report()
