"""Kalshi spread legs priced like pick'em picks - a paper test for combos (2026-12-13, Michael: "do spread leg ...
how about 6 leg or more parlay ... model this off pick'em. like how in pick'em the treshold of multiple sharp book,
exchange book, broader stuff").

Why spreads: Kalshi's likely spread rungs (70c+) won more often than their price in recorded combo requests
(tools/spread_legs.py, +4.4% per leg over 568 games) and all-spread combos are the one buyer test still positive
(+33% after 95 of 100 games, bot/combo_watch.py REG4). A combo pays the legs multiplied (x ~1.03 for different games)
with one fee, so legs with a real edge stack up.

Every full screener scan, for every pre-game Kalshi spread rung matched to a game (bot/kalshi_map.py, both sides:
YES = team -L covers, NO = other team +L covers):
  - Kalshi's mid for that side (live streamed book, else the REST listing),
  - the books' no-vig chance at EXACTLY that number: every sportsbook's main line at it + Pinnacle's alternates
    (power method per book, plain average - the pick'em finding: sharp books no more accurate than the rest),
  - the exchanges at that number (Polymarket US, Crypto.com/Underdog Predict, Novig...) as the agreement check.
A leg is recorded the first time its edge vs Kalshi's mid is 0%+, and again the first time it passes each filter
(the pick'em filters: bar = 2% with 3+ books / 4% with 1-2; exchange agrees = bar + an exchange 2%+; broader).
Then, until the start: Kalshi's mid and the books' chance at the number (kickoff = last read). Result from Kalshi.
Detection only - nothing is placed. `python -m bot.spread_test` = report (legs and simulated k-leg combos).
"""
from __future__ import annotations

import json
import logging
import math
import random
import threading
import time
from collections import defaultdict

import requests

from . import bet_test as bt
from . import config
from . import devig

log = logging.getLogger("arb_bot.spread_test")

EXCH = {"polymarket_bot", "cdna", "novig", "prophetexchange", "matchbook", "sporttrade"}
SELF = {"kalshi_bot", "kalshi"}
SHARP = {"pinnacle", "circa", "betonline", "bookmakereu"}
MIN_LEAD_S = 300
MAX_EDGE = 0.25
COMBO_MARKUP = 1.03          # different-game combos traded at ~1.03x the legs multiplied (bot/combo_watch.py)
COMBO_FEE = 0.07             # Kalshi's usual 0.07 x P x (1-P), assumed for combos (not published)
FILTERS = ("all", "bar", "bar_exch", "broad", "b3")
FILTER_NAMES = {"all": "Every leg at 0%+", "bar": "Clears its bar (2% with 3+ books, 4% with 1-2)",
                "bar_exch": "Bar + exchange agrees 2%+", "broad": "Broader (2+ books, 2%+, exchange / DraftKings / tight)",
                "b3": "3+ books, 2%+"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS spread_legs (id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, side TEXT, event_id TEXT, odd_id TEXT,
 league TEXT, game TEXT, team TEXT, line REAL, start REAL, mid REAL, ask REAL, p REAL, n_books INTEGER, n_sharp INTEGER,
 p_exch REAL, n_exch INTEGER, spread REAL, edge REAL, books TEXT, passes TEXT DEFAULT '{}', close_mid REAL, close_p REAL,
 close_ts REAL, close_done INTEGER DEFAULT 0, result TEXT, UNIQUE(ticker, side));
CREATE INDEX IF NOT EXISTS spread_legs_open ON spread_legs(close_done, start);
"""
_schema: set = set()


def conn():
    c = bt.conn()
    if bt.DB not in _schema:
        c.executescript(SCHEMA)
        c.commit()
        _schema.add(bt.DB)
    return c


def _same(a, b) -> bool:
    return a is not None and b is not None and abs(float(a) - float(b)) < 1e-6


def book_chances(entry: dict, opp: dict, line: float) -> dict:
    """{book: no-vig chance this side covers} at exactly `line`: main lines, then Pinnacle's alternates. Pure."""
    from .ev_screener import _quotes, american_to_decimal
    bt_ = "sp"
    qa, qb = _quotes(entry, bt_), _quotes(opp, bt_)
    out = {}
    for b in qa:
        if b in SELF or b not in qb or not _same(qa[b][2], line):
            continue
        p = devig.power_two_way(1 / qa[b][1], 1 / qb[b][1])
        if p is not None:
            out[b] = p
    for b, rows in (entry.get("alts") or {}).items():
        if b in out or b in SELF:
            continue
        for r in rows:
            if r[2] is not None and _same(r[0], line):
                da, db = american_to_decimal(r[1]), american_to_decimal(r[2])
                if da and db and (p := devig.power_two_way(1 / da, 1 / db)) is not None:
                    out[b] = p
    return out


def mid_of(lad: dict | None, listing: dict | None, side: str) -> tuple[float | None, float | None]:
    """(mid, ask) for one side of a Kalshi market: live ladders first, else the REST listing. Pure."""
    other = "no" if side == "yes" else "yes"
    a = o = None
    if lad is not None:
        a = (lad.get(side) or [[None]])[0][0]
        o = (lad.get(other) or [[None]])[0][0]
    elif listing:
        try:
            a, o = float(listing.get(f"{side}_ask_dollars")), float(listing.get(f"{other}_ask_dollars"))
        except (TypeError, ValueError):
            return None, None
    if a is None or o is None or not 0 < a < 1 or not 0 < o < 1:
        return None, a
    return (a + 1 - o) / 2, a


def passes(leg: dict) -> list[str]:
    """Which pick'em-style filters this leg passes right now. Pure."""
    e, n = leg["edge"], leg["n_books"]
    out = ["all"]
    bar = .02 if n >= 3 else .04
    ex = leg["p_exch"] / leg["mid"] - 1 if leg["p_exch"] is not None else None
    if e >= bar:
        out.append("bar")
        if ex is not None and ex >= .02:
            out.append("bar_exch")
    if n >= 3 and e >= .02:
        out.append("b3")
    if e >= .02 and n >= 2:
        dk = (leg["books"] or {}).get("draftkings")
        if (ex is not None and ex >= .02) or (dk is not None and dk / leg["mid"] - 1 >= .02) or (n >= 3 and leg["spread"] <= .03):
            out.append("broad")
    return out


def legs_now(events: list[dict], quotes: list[dict], now: float, ladders=None, listing=None) -> list[dict]:
    """Every pre-game Kalshi spread side with a mid and a book price at its number. Pure given ladders/listing."""
    from .ev_screener import opposing_id
    by_ev = {e.get("eventID"): e for e in events}
    out, seen = [], set()
    for q in quotes:
        if q.get("venue") != "kalshi_bot" or "-sp-" not in (q.get("odd_id") or "") or q.get("line") is None:
            continue
        k = (q["ref"], q["side"])
        if k in seen:
            continue
        seen.add(k)
        ev = by_ev.get(q.get("event_id"))
        if not ev:
            continue
        st = ev.get("status") or {}
        start = _ts(st.get("startsAt"))
        if not start or start - now < MIN_LEAD_S or st.get("live") or st.get("started"):
            continue
        odds = ev.get("odds") or {}
        entry = odds.get(q["odd_id"])
        opp_id = opposing_id(q["odd_id"], entry) if entry else None
        if not entry or not opp_id or opp_id not in odds:
            continue
        mid, ask = mid_of(ladders(q["ref"]) if ladders else None, (listing or {}).get(q["ref"]), q["side"])
        if mid is None or not 0.03 < mid < 0.97:
            continue
        ch = book_chances(entry, odds[opp_id], q["line"])
        books = {b: p for b, p in ch.items() if b not in EXCH}
        if not books:
            continue
        ex = [p for b, p in ch.items() if b in EXCH]
        p = sum(books.values()) / len(books)
        team = ((ev.get("teams") or {}).get(q["odd_id"].split("-")[1]) or {}).get("names") or {}
        out.append({"ticker": q["ref"], "side": q["side"], "event_id": q["event_id"], "odd_id": q["odd_id"],
                    "league": ev.get("leagueID"), "game": _game(ev), "team": team.get("long") or team.get("medium") or "",
                    "line": q["line"], "start": start, "mid": mid, "ask": ask, "p": p, "n_books": len(books),
                    "n_sharp": sum(b in SHARP for b in books), "p_exch": sum(ex) / len(ex) if ex else None, "n_exch": len(ex),
                    "spread": max(books.values()) - min(books.values()), "edge": p / mid - 1, "books": books})
    return out


def _ts(s) -> float | None:
    from .ev_screener import _parse_ts
    return _parse_ts(s) if s else None


def _game(ev: dict) -> str:
    t = ev.get("teams") or {}
    nm = lambda s: ((t.get(s) or {}).get("names") or {}).get("medium") or ((t.get(s) or {}).get("names") or {}).get("long") or s  # noqa: E731
    return f"{nm('away')} @ {nm('home')}"


COLS = ("ts ticker side event_id odd_id league game team line start mid ask p n_books n_sharp p_exch n_exch spread edge books").split()


class SpreadTest:
    def __init__(self):
        self.lock = threading.Lock()
        self.open: dict | None = None
        self.last_settle = 0.0
        self.last = {"ts": 0.0, "legs": 0, "new": 0}

    def step(self, events: list[dict], quotes: list[dict], now: float) -> int:
        from . import kalshi_live_books, kalshi_map
        listing = {m.get("ticker"): m for lg in kalshi_map.KMAP.markets.values() for ms in lg.values() for m in ms}
        legs = legs_now(events, quotes, now, kalshi_live_books.LIVE.ladders, listing)
        return self.record(legs, now)

    def record(self, legs: list[dict], now: float) -> int:
        new = 0
        cur = {(x["ticker"], x["side"]): x for x in legs}
        with self.lock, bt._lock:
            c = conn()
            if self.open is None:
                self.open = {(r["ticker"], r["side"]): {"id": r["id"], "start": r["start"], "passes": json.loads(r["passes"] or "{}")}
                             for r in c.execute("SELECT id, ticker, side, start, passes FROM spread_legs WHERE close_done=0")}
            for k, x in cur.items():
                ok = 0 <= x["edge"] <= MAX_EDGE
                o = self.open.get(k)
                if o is None and ok:
                    v = {**x, "ts": now, "books": json.dumps({b: round(p, 4) for b, p in x["books"].items()})}
                    cu = c.execute(f"INSERT OR IGNORE INTO spread_legs ({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})", [v[y] for y in COLS])
                    if not cu.rowcount:
                        continue
                    o = self.open[k] = {"id": cu.lastrowid, "start": x["start"], "passes": {}}
                    new += 1
                if o is None:
                    continue
                if ok:
                    added = False
                    for f in passes(x):
                        if f not in o["passes"]:
                            o["passes"][f] = {"ts": now, "mid": round(x["mid"], 4), "p": round(x["p"], 4), "edge": round(x["edge"], 4),
                                              "n": x["n_books"], "ex": None if x["p_exch"] is None else round(x["p_exch"], 4)}
                            added = True
                    if added:
                        c.execute("UPDATE spread_legs SET passes=? WHERE id=?", (json.dumps(o["passes"]), o["id"]))
                c.execute("UPDATE spread_legs SET close_mid=?, close_p=?, close_ts=? WHERE id=?", (x["mid"], x["p"], now, o["id"]))
            for k, o in list(self.open.items()):
                if now >= o["start"]:
                    c.execute("UPDATE spread_legs SET close_done=1 WHERE id=?", (o["id"],))
                    del self.open[k]
            c.commit()
        self.last = {"ts": now, "legs": len(legs), "new": new}
        if now - self.last_settle > 1800:
            self.last_settle = now
            threading.Thread(target=self._settle, daemon=True).start()
        return new

    @staticmethod
    def _settle():
        try:
            settle()
        except Exception:  # noqa: BLE001
            log.exception("spread test settle")


def settle(now: float | None = None, get=None) -> int:
    """Kalshi's own result for each finished leg (YES side: result as is; NO side: the opposite)."""
    now = time.time() if now is None else now
    get = get or (lambda t: requests.get(f"{config.KALSHI_API_BASE}/markets/{t}", timeout=10).json().get("market") or {})
    with bt._lock:
        rows = [dict(r) for r in conn().execute("SELECT id, ticker, side, start FROM spread_legs WHERE result IS NULL AND start<?", (now - 3 * 3600,))]
    out = []
    cache: dict = {}
    for r in rows:
        try:
            m = cache[r["ticker"]] if r["ticker"] in cache else cache.setdefault(r["ticker"], get(r["ticker"]))
        except Exception:  # noqa: BLE001
            continue
        res = (m.get("result") or "").lower()
        if res in ("yes", "no"):
            out.append(("win" if res == r["side"] else "loss", r["id"]))
        elif now - r["start"] > 5 * 86400:
            out.append(("unresolvable", r["id"]))
        time.sleep(0.05)
    with bt._lock:
        c = conn()
        c.executemany("UPDATE spread_legs SET result=? WHERE id=?", out)
        c.commit()
    return len(out)


T = SpreadTest()


# --- report ----------------------------------------------------------------------------------------------------------

def _cluster(items):
    """items = [(game, value)] -> (mean, lo, hi) with games as clusters. Pure."""
    if not items:
        return None
    by = defaultdict(list)
    for g, v in items:
        by[g].append(v)
    n = len(items)
    m = sum(v for _, v in items) / n
    if len(by) < 2:
        return m, None, None
    se = math.sqrt(len(by) / (len(by) - 1) * sum((sum(vs) - m * len(vs)) ** 2 for vs in by.values())) / n
    return m, m - 1.96 * se, m + 1.96 * se


def legs_for(rows: list[dict], f: str) -> list[dict]:
    """Each leg once, at the moment it first passed filter f (mid/p from then). Pure."""
    out = []
    for r in rows:
        p = (r["passes"] or {}).get(f)
        if p:
            out.append({**r, "mid0": p["mid"], "p0": p["p"], "edge0": p["edge"], "ts0": p["ts"]})
    return out


def combos(legs: list[dict], k: int, n: int = 2000, seed: int = 1) -> dict | None:
    """Simulated k-leg combos of graded legs: k legs from k different games starting the same day, priced at the legs'
    mids multiplied x COMBO_MARKUP plus the fee. Returns the books'-kickoff expected value and the actual result per $1.
    Pure (seeded)."""
    g = [x for x in legs if x["result"] in ("win", "loss")]
    by_day = defaultdict(list)
    for x in g:
        by_day[time.strftime("%Y-%m-%d", time.localtime(x["start"]))].append(x)
    days = [v for v in by_day.values() if len({x["event_id"] for x in v}) >= k]
    if not days:
        return None
    rnd = random.Random(seed)
    ev = act = 0.0
    m = 0
    for _ in range(n):
        d = rnd.choice(days)
        pick, used = [], set()
        for x in rnd.sample(d, len(d)):
            if x["event_id"] not in used:
                pick.append(x)
                used.add(x["event_id"])
            if len(pick) == k:
                break
        if len(pick) < k:
            continue
        price = min(.99, math.prod(x["mid0"] for x in pick) * COMBO_MARKUP)
        cost = price + COMBO_FEE * price * (1 - price)
        pk = math.prod((x["close_p"] if x["close_p"] is not None else x["p0"]) for x in pick)
        ev += pk / cost - 1
        act += (1 / cost if all(x["result"] == "win" for x in pick) else 0) - 1
        m += 1
    return {"n": m, "days": len(days), "ev": ev / m, "actual": act / m} if m else None


def report_data() -> dict:
    with bt._lock:
        rows = [dict(r) for r in conn().execute("SELECT * FROM spread_legs")]
    for r in rows:
        r["passes"] = json.loads(r["passes"] or "{}")
    out = {"legs": len(rows), "filters": {}}
    for f in FILTERS:
        L = legs_for(rows, f)
        if not L:
            continue
        kick = _cluster([(x["event_id"], x["close_p"] / x["mid0"] - 1) for x in L if x["close_p"] is not None and x["close_done"]])
        kal = _cluster([(x["event_id"], x["close_mid"] / x["mid0"] - 1) for x in L if x["close_mid"] is not None and x["close_done"]])
        gr = [x for x in L if x["result"] in ("win", "loss")]
        res = _cluster([(x["event_id"], (1 / x["mid0"] if x["result"] == "win" else 0) - 1) for x in gr])
        out["filters"][f] = {"n": len(L), "games": len({x["event_id"] for x in L}), "edge": sum(x["edge0"] for x in L) / len(L),
                             "kickoff": kick, "kalshi_close": kal, "graded": len(gr), "won": sum(x["result"] == "win" for x in gr),
                             "said": sum(x["p0"] for x in gr), "result": res,
                             "combos": {k: combos(L, k) for k in (2, 3, 4, 6)}}
    return out


def report() -> None:
    d = report_data()
    pc = lambda x: "n/a" if x is None else f"{100 * x:+.1f}%"  # noqa: E731
    rng = lambda c: "n/a" if not c else f"{pc(c[0])} ({pc(c[1])}..{pc(c[2])})" if c[1] is not None else pc(c[0])  # noqa: E731
    print(f"Kalshi spread legs (paper, pick'em-style pricing): {d['legs']} legs recorded")
    for f, a in d["filters"].items():
        print(f"\n{FILTER_NAMES[f]}: {a['n']} legs / {a['games']} games, edge vs Kalshi mid when it passed {pc(a['edge'])}")
        print(f"  books at kickoff vs that mid: {rng(a['kickoff'])} · Kalshi's own mid moved {rng(a['kalshi_close'])}")
        if a["graded"]:
            print(f"  graded {a['graded']}: won {a['won']} vs {a['said']:.1f} the books said · per $1 at the mid {rng(a['result'])}")
        for k, cb in a["combos"].items():
            if cb:
                print(f"  simulated {k}-leg combos ({cb['n']} draws, {cb['days']} days): kickoff value {pc(cb['ev'])}, actual {pc(cb['actual'])}")


if __name__ == "__main__":
    report()
