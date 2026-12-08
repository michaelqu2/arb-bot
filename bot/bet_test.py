"""The simulation: which kind of bet actually works? (2026-12-01, Michael: "make the simulation feel lot less
messy ... record see which option actual works and see if kalshi and others truly doesn't work under the +ev
dashboard"). PAPER ONLY - no order code.

One recorder: every +EV price the dashboard shows on Kalshi / Polymarket US / Crypto.com (0-20%), plus the best
regular sportsbook price at 2%+ as a comparison, bought with STAKE dollars at the order book's real fill. Saved
with everything behind it (each sharp and regular book's chance, how many agree, checks, spread, size, ages, time
to start). A side is saved again only when its class changes (EV tier, all books agree, check passes, 2+ sharps),
so any strategy can pick its own first moment.

Afterwards, the SAME exchange contract is read directly from its live book (so it never "disappears" when the line
moves): 1 s later (could we really have got it?), then up to 5 min (live) / 1 h (pregame), its last mid before the
start (own CLV), the sharp fair price, and the result (Kalshi's own settlement, else the final score).

STRATEGIES are fixed here, applied when reading; judged on own CLV after fee with ranges over GAMES.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import sqlite3
import threading
import time

from . import config, ev_screener as es
from .move_lab import cluster, top

log = logging.getLogger("arb_bot.bet_test")
DB = os.getenv("BET_TEST_DB") or os.path.join(os.path.dirname(__file__), "..", "data", "bet_test.db")
STAKE = 10.0
EXCHANGES = ("kalshi_bot", "polymarket_bot", "cdna")
FEE = {"kalshi_bot": 0.07, "polymarket_bot": config.POLYMARKET_FEE_COEF, "cdna": 0.07}   # Polymarket: 0.11 since at least 2026-12-01
MAX_EV = 0.20
MIN_BOOK_EV = 0.02                      # regular sportsbooks (comparison only)
MAX_LIVE_SHARP_S = 20.0
PREGAME_LEAD_S = 300
CLOSE_MAX_AGE_S = 900
LIVE_MARKS = (1, 5, 15, 30, 60, 120, 300)
PRE_MARKS = (1, 60, 300, 1800, 3600)
LATER = {"pregame": None, "live": "60"}  # the "own price later": pregame = the close, live = 60 s
OTHER = {"yes": "no", "no": "yes", "long": "short", "short": "long"}
TIERS = (0.0, 0.02, 0.04)

SCHEMA = """
CREATE TABLE IF NOT EXISTS bets (id INTEGER PRIMARY KEY, run INTEGER, ts REAL, phase TEXT, book TEXT, bkey TEXT, cls TEXT, event_id TEXT, league TEXT,
 game TEXT, start REAL, market TEXT, selection TEXT, odd_id TEXT, bet_type TEXT, line REAL, prop INTEGER, ref TEXT, ref_side TEXT, odds REAL,
 ask REAL, ask_size REAL, mid REAL, spread REAL, price REAL, cost REAL, stake REAL, avail REAL, fair REAL, ev REAL, n_sharp INTEGER, sharp_age REAL,
 n_books INTEGER, n_agree INTEGER, med_ev REAL, mkt_p REAL, check_ok INTEGER, held REAL, price_age REAL, detail TEXT, marks TEXT DEFAULT '{}',
 close_mid REAL, close_fair REAL, close_done INTEGER DEFAULT 0, result TEXT, score TEXT, UNIQUE(run, bkey, cls));
CREATE INDEX IF NOT EXISTS bets_open ON bets(close_done, start);
CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, name TEXT, started REAL, ended REAL);
"""
_lock = threading.Lock()
_conn: dict = {}


def conn() -> sqlite3.Connection:
    c = _conn.get(DB)
    if c is None:
        c = sqlite3.connect(DB, timeout=30, check_same_thread=False)
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        c.row_factory = sqlite3.Row
        if not c.execute("SELECT 1 FROM runs").fetchone():
            c.execute("INSERT INTO runs (id, name, started) VALUES (1, 'Test 1', ?)", (time.time(),))
        c.commit()
        _conn[DB] = c
    return c


def current_run() -> int:
    return conn().execute("SELECT MAX(id) FROM runs").fetchone()[0]


def reset(name: str = "") -> dict:
    """Finish this test (kept, still graded, openable) and start an empty one."""
    with _lock:
        c = conn()
        rid = current_run()
        if not c.execute("SELECT 1 FROM bets WHERE run=? LIMIT 1", (rid,)).fetchone():
            raise ValueError("this test is still empty")
        c.execute("UPDATE runs SET ended=? WHERE id=?", (time.time(), rid))
        new = c.execute("INSERT INTO runs (name, started) VALUES (?,?)", (name.strip()[:60] or f"Test {rid + 1}", time.time())).lastrowid
        c.commit()
    T.have.clear()
    from . import pick_test
    pick_test.T.have.clear()
    return {"id": new}


# --- recording --------------------------------------------------------------------

def imp(o: float) -> float:
    return 100 / (o + 100) if o > 0 else -o / (-o + 100)


def build(b: dict, now: float) -> dict | None:
    """One board row -> the row to save, or None when it couldn't really be bet. Pure."""
    book, phase = b.get("book"), "live" if b.get("live") else "pregame"
    ex = book in EXCHANGES
    ev = b.get("ev") or 0
    if b.get("fair_p") is None or not (0 < ev <= MAX_EV if ex else MIN_BOOK_EV <= ev <= MAX_EV):
        return None
    if phase == "pregame" and b.get("start_ts") and b["start_ts"] - now < PREGAME_LEAD_S:
        return None
    if phase == "live" and (b.get("sharp_age_s") is None or b["sharp_age_s"] > MAX_LIVE_SHARP_S):
        return None
    r = {"ref": None, "ref_side": None, "ask": None, "ask_size": None, "price": None, "avail": None}
    fair = b["fair_p"]
    if ex:
        L = b.get("liq") or {}
        if not L.get("ok") or L.get("empty") or not L.get("levels") or (L.get("ev_usd") or 0) < 1:
            return None
        from . import exchange_depth
        f = exchange_depth.fill(L["levels"], min(STAKE, L["ev_usd"]), L.get("ev_worst"))
        if not f or f["usd"] < 1:
            return None
        p = f["avg"]
        r.update(ref=L["ref"], ref_side=L["side"], ask=L["levels"][0][0], ask_size=L["levels"][0][1], price=p, avail=L["ev_usd"])
        cost, stake = p + FEE[book] * p * (1 - p), round(f["usd"], 2)
    else:
        if not b.get("eff_decimal"):
            return None
        cost, stake = 1 / b["eff_decimal"], STAKE
    ev = fair / cost - 1
    if not 0 < ev <= MAX_EV:
        return None
    sharp = {k: v for k, v in (b.get("sharp_books") or {}).items() if k != book}
    mkt = {k: v for k, v in (b.get("mkt_books") or {}).items() if k != book and k not in EXCHANGES and k not in sharp}
    allp = list(sharp.values()) + list(mkt.values())
    evs = sorted(p / cost - 1 for p in allp)
    ok = bool((b.get("check") or {}).get("ok", True))
    agree = sum(x > 0 for x in evs)
    tier = max(t for t in TIERS if ev >= t)
    every = len(evs) >= 4 and agree == len(evs)
    opp = (b.get("opp") or {}).get("prices") or {}
    mid = None
    if not ex and b.get("odds") and opp.get(book):
        mid = (imp(b["odds"]) + 1 - imp(opp[book])) / 2
    r.update(ts=now, phase=phase, book=book, bkey=f"{phase}|{b['event_id']}|{b['odd_id']}|{b.get('line')}|{book if ex else 'book'}",
             cls=f"{tier}|{int(every)}|{int(ok)}|{int(len(sharp) >= 2)}", event_id=b["event_id"], league=b["league"], game=b["event"], start=b.get("start_ts"),
             market=b["market"], selection=b["selection"], odd_id=b["odd_id"], bet_type=b["bet_type"], line=b.get("line"),
             prop=int("_1_" in b["odd_id"]), odds=b.get("odds"), mid=mid, spread=None, cost=cost, stake=stake, fair=fair, ev=ev, n_sharp=len(sharp),
             sharp_age=b.get("sharp_age_s"), n_books=len(evs), n_agree=agree,
             med_ev=(evs[(len(evs) - 1) // 2] + evs[len(evs) // 2]) / 2 if evs else None, mkt_p=b.get("mkt_p"), check_ok=int(ok),
             held=now - b["first_seen_ts"] if b.get("first_seen_ts") else None, price_age=now - b["updated_ts"] if b.get("updated_ts") else None,
             detail=json.dumps({"sharp": {k: round(v, 4) for k, v in sharp.items()}, "books": {k: round(v, 4) for k, v in mkt.items()},
                                "flags": (b.get("check") or {}).get("flags") or [], "opp": (b.get("opp") or {}).get("selection"),
                                "levels": ((b.get("liq") or {}).get("levels") or [])[:5]}))
    return r


def own_top(book: str, ref: str, side: str):
    """(mid on our side, our ask, size, spread) from the live book now; None = not readable."""
    if book == "kalshi_bot":
        from .kalshi_live_books import LIVE as B
        lad = B.ladders(ref)
    elif book == "polymarket_bot":
        from .pm_live_books import LIVE as B
        lad = B.ladders(ref)
    else:
        from .cdna_map import CDNA
        lad = CDNA.ladders(ref)
    q = top(lad, side, OTHER[side])
    return None if q is None else (q[0], q[1], q[2], q[1] + q[3] - 1)


COLS = ("run ts phase book bkey cls event_id league game start market selection odd_id bet_type line prop ref ref_side odds ask ask_size mid spread price cost "
        "stake avail fair ev n_sharp sharp_age n_books n_agree med_ev mkt_p check_ok held price_age detail").split()


class Test:
    def __init__(self):
        self.have: set = set()
        self.due: list = []                    # (t, sec, id, book, ref, side, marks dict)
        self.lock = threading.Lock()
        self.last: dict = {}
        self.started = False

    def start(self):
        if not self.started:
            self.started = True
            for f in (self.mark_loop, self.close_loop, self.settle_loop):
                threading.Thread(target=f, daemon=True, name=f"bet-test-{f.__name__}").start()

    def step(self, bets: list[dict], now: float, phase: str) -> int:
        """Board rows (exchange rows already carry `liq`) -> new saved bets."""
        rows, best = [], {}
        for b in bets:
            if ("live" if b.get("live") else "pregame") != phase:
                continue
            if b.get("book") in EXCHANGES:
                r = build(b, now)
                if r:
                    rows.append(r)
            elif self._usable(b.get("book")):
                r = build(b, now)
                if r and (r["bkey"] not in best or r["ev"] > best[r["bkey"]]["ev"]):
                    best[r["bkey"]] = r
        rows += list(best.values())
        new = 0
        with _lock:
            c = conn()
            run = current_run()
            if not self.have:
                self.have = {(x[0], x[1]) for x in c.execute("SELECT bkey, cls FROM bets WHERE run=?", (run,))}
            for r in rows:
                if (r["bkey"], r["cls"]) in self.have:
                    continue
                if r["ref"]:
                    q = own_top(r["book"], r["ref"], r["ref_side"])
                    if q is None:
                        continue               # no two-sided live book: couldn't be followed or judged
                    r["mid"], r["spread"] = q[0], q[3]
                r["run"] = run
                self.have.add((r["bkey"], r["cls"]))
                cur = c.execute(f"INSERT OR IGNORE INTO bets ({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})", [r[k] for k in COLS])
                if cur.rowcount:
                    new += 1
                    if r["ref"]:
                        m: dict = {}
                        t0 = time.time()                       # from the moment it's saved: a scan takes seconds
                        with self.lock:
                            self.due += [(t0 + s, s, cur.lastrowid, r["book"], r["ref"], r["ref_side"], m)
                                         for s in (LIVE_MARKS if phase == "live" else PRE_MARKS)]
            c.commit()
        self.last[phase] = {"ts": now, "rows": len(rows), "new": new}
        return new

    @staticmethod
    def _usable(book) -> bool:
        from . import screener_sim as ss
        return bool(book) and book not in ("kalshi", "polymarket") and (book in ss.US_LEGAL or book == "fliff") and book not in ss.NO_BOOK_READER

    def mark_loop(self):
        while True:
            now = time.time()
            with self.lock:
                ready = [d for d in self.due if d[0] <= now]
                self.due = [d for d in self.due if d[0] > now]
            if ready:
                with _lock:
                    c = conn()
                    for t, sec, rid, book, ref, side, m in ready:
                        if now - t > max(2, sec * .2):
                            continue                         # late (Mac slept): never back-filled
                        try:
                            q = own_top(book, ref, side)
                        except Exception:  # noqa: BLE001
                            q = None
                        m[str(sec)] = [round(q[0], 4), q[1], q[2]] if q else None
                        c.execute("UPDATE bets SET marks=? WHERE id=?", (json.dumps(m), rid))
                    c.commit()
            time.sleep(0.25)

    def fair_marks(self, events: list[dict], now: float, phase: str):
        """Sharp fair price afterwards (same line) + regular sportsbooks' own no-vig price; pregame: the running close."""
        from . import screener_sim as ss
        fair, prices, by_id = es.fair_by_bet_key(events), ss.book_prices(events), {e.get("eventID"): e for e in events}
        with _lock:
            c = conn()
            rows = c.execute("SELECT id, event_id, odd_id, line, book, ref, marks, ts FROM bets WHERE close_done=0 AND phase=? AND (phase='live' OR start>?)"
                             " AND ts>?", (phase, now, now - (330 if phase == "live" else 10 * 86400))).fetchall()
            for r in rows:
                if r["event_id"] not in by_id:
                    continue
                p = fair.get(f"{r['event_id']}|{r['odd_id']}|{r['line']}")
                own = None
                if not r["ref"]:
                    bp = (prices.get(f"{r['event_id']}|{r['odd_id']}") or {}).get(r["book"])
                    if bp and (r["line"] is None or bp[1] == r["line"]):
                        oo = ss.other_side_odds(by_id, prices, r["event_id"], r["odd_id"], r["book"], r["line"])
                        own = (imp(bp[0]) + 1 - imp(oo)) / 2 if oo is not None else None
                if phase == "pregame":
                    if p is not None:
                        c.execute("UPDATE bets SET close_fair=? WHERE id=?", (p, r["id"]))
                    if own is not None:
                        c.execute("UPDATE bets SET close_mid=?, score=? WHERE id=?", (own, f"t{now}", r["id"]))
                else:
                    m = json.loads(r["marks"] or "{}")
                    age = now - r["ts"]
                    for s in (30, 60):
                        if s <= age < s + 12 and f"f{s}" not in m:
                            m[f"f{s}"] = p
                            if not r["ref"]:
                                m[str(s)] = [own, None, None] if own is not None else None
                            c.execute("UPDATE bets SET marks=? WHERE id=?", (json.dumps(m), r["id"]))
                            for d in self.due:
                                if d[2] == r["id"]:
                                    d[6].update({k: v for k, v in m.items() if k.startswith("f")})
                                    break
            c.commit()

    def close_loop(self):
        last: dict = {}
        while True:
            try:
                now = time.time()
                with _lock:
                    c = conn()
                    rows = c.execute("SELECT id, phase, book, ref, ref_side, start, score FROM bets WHERE close_done=0").fetchall()
                got: dict = {}
                for r in rows:
                    if r["ref"] and r["phase"] == "pregame" and r["start"] and now < r["start"]:
                        k = (r["book"], r["ref"], r["ref_side"])
                        if k not in got:
                            try:
                                got[k] = own_top(*k)
                            except Exception:  # noqa: BLE001
                                got[k] = None
                        q = got[k]
                        if q and q[3] <= .10:
                            last[r["id"]] = (now, q[0])
                with _lock:
                    for r in rows:
                        if not r["start"] or now < r["start"]:
                            continue
                        if r["phase"] == "live":
                            if now - r["start"] > 60:
                                c.execute("UPDATE bets SET close_done=1 WHERE id=? AND ts<?", (r["id"], now - 400))
                        elif r["ref"]:
                            t, mid = last.pop(r["id"], (0, None))
                            c.execute("UPDATE bets SET close_mid=?, close_done=1 WHERE id=?", (mid if r["start"] - t <= CLOSE_MAX_AGE_S else None, r["id"]))
                        else:
                            t = float(r["score"][1:]) if (r["score"] or "").startswith("t") else 0
                            c.execute("UPDATE bets SET close_done=1, score=NULL" + ("" if r["start"] - t <= CLOSE_MAX_AGE_S else ", close_mid=NULL")
                                      + " WHERE id=?", (r["id"],))
                    c.commit()
            except Exception:  # noqa: BLE001
                log.exception("bet test close")
            time.sleep(20)

    def settle_loop(self):
        time.sleep(90)
        while True:
            try:
                settle()
            except Exception:  # noqa: BLE001
                log.exception("bet test settle")
            time.sleep(900)


def settle(now: float | None = None, kalshi=None, fetch=None) -> int:
    """Kalshi bets by Kalshi's own result; the rest by the final score."""
    from . import screener_sim as ss
    now = time.time() if now is None else now
    with _lock:
        rows = [dict(r) for r in conn().execute("SELECT * FROM bets WHERE result IS NULL AND COALESCE(start, ts) < ?", (now - 2 * 3600,))]
    res: dict = {}
    kal = sorted({r["ref"] for r in rows if r["book"] == "kalshi_bot" and r["ref"]})
    for i in range(0, len(kal), 50):
        for tk, out in (kalshi or _kalshi_results)(kal[i:i + 50]).items():
            for r in rows:
                if r["ref"] == tk and r["book"] == "kalshi_bot":
                    res[r["id"]] = ("win" if out == r["ref_side"] else "loss", f"Kalshi: {out}")
    rest = [r for r in rows if r["book"] != "kalshi_bot" or now - (r["start"] or r["ts"]) > 12 * 3600 and r["id"] not in res]
    ids = sorted({r["event_id"] for r in rest})
    ev: dict = {}
    for i in range(0, len(ids), 25):
        for e in (fetch or ss.fetch_results)(ids[i:i + 25]):
            ev[e.get("eventID")] = e
    for r in rest:
        e = ev.get(r["event_id"])
        g, txt = ss.grade(r, e) if e else (None, None)
        if g is None and now - (r["start"] or r["ts"]) > ss.SETTLE_GIVE_UP_S:
            g, txt = "unresolvable", "no final result after 5 days"
        if g and r["id"] not in res:
            res[r["id"]] = (g, txt)
    with _lock:
        c = conn()
        for rid, (g, txt) in res.items():
            c.execute("UPDATE bets SET result=?, score=?, close_done=1 WHERE id=?", (g, txt, rid))
        c.commit()
    return len(res)


def _kalshi_results(tickers: list[str]) -> dict:
    import requests

    from . import config
    for wait in (2, 5, 10, None):      # Kalshi's "too many requests" is brief - one used to stop the whole grading round
        r = requests.get(f"{config.KALSHI_API_BASE}/markets", params={"tickers": ",".join(tickers), "limit": 100}, timeout=20)
        if r.status_code != 429 or wait is None:
            break
        time.sleep(wait)
    r.raise_for_status()
    return {m["ticker"]: m["result"] for m in r.json().get("markets") or [] if m.get("result") in ("yes", "no")}


# --- reading ----------------------------------------------------------------------

def _says(r: dict, group: str, book: str) -> bool:
    """That book's chance (margin removed, stored with the bet) is above the price paid. Pure."""
    p = ((r.get("d") or {}).get(group) or {}).get(book)
    return p is not None and p > r["cost"]


STRATEGIES = [  # (key, name, what it bets, test)
    ("all", "Every +EV price", "Anything the dashboard shows above 0%", lambda r: True),
    ("ev2", "2%+ edge", "Edge of 2% or more", lambda r: r["ev"] >= .02),
    ("ev4", "4%+ edge", "Edge of 4% or more", lambda r: r["ev"] >= .04),
    ("chk", "2%+, sharp check passed", "2%+ and none of the dashboard's warnings", lambda r: r["ev"] >= .02 and r["check_ok"]),
    ("sh2", "2+ sharp books, 2%+", "At least two sharp books behind the price", lambda r: r["ev"] >= .02 and r["n_sharp"] >= 2),
    ("most", "Most books agree", "4+ other books and 75%+ of them also say +EV", lambda r: r["n_books"] >= 4 and r["n_agree"] / r["n_books"] >= .75),
    ("every", "Every book agrees", "4+ other books and every one says +EV", lambda r: r["n_books"] >= 4 and r["n_agree"] == r["n_books"]),
    ("both", "2+ sharps and every book", "2%+, two sharp books, and every other book agrees",
     lambda r: r["ev"] >= .02 and r["n_sharp"] >= 2 and r["n_books"] >= 4 and r["n_agree"] == r["n_books"]),
    # 2026-12-02 (Michael): "multiple sharp books agreeing might be better", "novig can also be a sharp book"
    ("sh3", "3+ sharp books", "Three or more sharp books behind the price", lambda r: r["n_sharp"] >= 3),
    ("nov", "Novig agrees", "Novig's own price (margin removed) also beats what you pay", lambda r: _says(r, "books", "novig")),
    ("pinnov", "Pinnacle and Novig both agree", "Pinnacle's and Novig's prices both beat what you pay", lambda r: _says(r, "sharp", "pinnacle") and _says(r, "books", "novig")),
    ("lone", "Only the sharp price says so", "Under half of the other books agree (control)", lambda r: r["n_books"] >= 4 and r["n_agree"] / r["n_books"] < .5),
]
BY = {"bet": lambda r: "Player props" if r["prop"] else {"ml": "Moneyline", "sp": "Spread", "ou": "Total"}.get(r["bet_type"], "Other"),
      "league": lambda r: r["league"],
      "edge": lambda r: "0-2%" if r["ev"] < .02 else "2-4%" if r["ev"] < .04 else "4-8%" if r["ev"] < .08 else "8%+",
      "time": lambda r: "Live" if r["phase"] == "live" else (lambda h: "Under 1 h before" if h < 1 else "1-6 h before" if h < 6 else "6-24 h before" if h < 24
                                                             else "Over a day before")(((r["start"] or r["ts"]) - r["ts"]) / 3600),
      "sharps": lambda r: f"{min(3, r['n_sharp'])}{'+' if r['n_sharp'] >= 3 else ''} sharp book{'s' if r['n_sharp'] != 1 else ''}",
      "price": lambda r: "Longshot (under 25c)" if r["cost"] < .25 else "25-45c" if r["cost"] < .45 else "45-55c" if r["cost"] < .55 else "55-75c" if r["cost"] < .75
      else "Favorite (75c+)",
      "spread": lambda r: "Sportsbook" if r["spread"] is None else "1c gap" if r["spread"] < .015 else "2c gap" if r["spread"] < .025 else "3-4c gap"
      if r["spread"] < .045 else "5c+ gap"}


def venue(book: str) -> str:
    return {"kalshi_bot": "kalshi", "polymarket_bot": "polymarket", "cdna": "cdna"}.get(book, "books")


def pick(rows: list[dict], test) -> list[dict]:
    """A strategy's bets: the first saved moment of each side that passes. Pure."""
    out: dict = {}
    for r in sorted(rows, key=lambda x: x["ts"]):
        if r["bkey"] not in out and test(r):
            out[r["bkey"]] = r
    return list(out.values())


def filled(r: dict) -> bool | None:
    """Was our price still offered 1 s later? None = not an exchange / not read. Pure."""
    m = r["mk"].get("1")
    if not r["ref"] or "1" not in r["mk"]:
        return None
    return bool(m and m[1] is not None and m[1] <= r["price"] + 0.0051)


def later(r: dict) -> float | None:
    """The same book's own price later: pregame its close, live 60 s after. Pure."""
    if r["phase"] == "pregame":
        return r["close_mid"] if r["close_done"] else None
    m = r["mk"].get("60")
    return m[0] if m else None


def stats(bets: list[dict]) -> dict:
    """One strategy row. Bets the exchange no longer offered 1 s later count as missed, not as bets. Pure."""
    miss = [r for r in bets if filled(r) is False]
    b = [r for r in bets if filled(r) is not False]
    cl = [(r, later(r)) for r in b]
    cl = [(r, x) for r, x in cl if x is not None]
    wn = [r for r in b if r["result"] in ("win", "loss")]
    fair = [(r, (r["close_fair"] if r["phase"] == "pregame" and r["close_done"] else r["mk"].get("f60") if r["phase"] == "live" else None)) for r in b]
    fair = [(r, x) for r, x in fair if x is not None]
    s = {"n": len(b), "missed": len(miss), "games": len({r["event_id"] for r in b}), "ev": sum(r["ev"] for r in b) / len(b) if b else None,
         "closed": len(cl), "graded": len(wn), "won": sum(r["result"] == "win" for r in wn),
         "staked": sum(r["stake"] for r in b), "avail": sorted(r["avail"] or r["stake"] for r in b)[len(b) // 2] if b else None,
         "beat": sum(x > r["cost"] for r, x in cl) / len(cl) if cl else None,
         "own": cluster([(r["event_id"], x / r["cost"] - 1, 1.0) for r, x in cl]),
         "moved": cluster([(r["event_id"], x - r.get("mid"), 1.0) for r, x in cl if r.get("mid") is not None]),
         "sharp": cluster([(r["event_id"], x / r["cost"] - 1, 1.0) for r, x in fair]),
         "result": cluster([(r["event_id"], (1 / r["cost"] - 1 if r["result"] == "win" else -1.0), 1.0) for r in wn]),
         "profit": sum(r["stake"] * (1 / r["cost"] - 1 if r["result"] == "win" else -1) for r in wn),
         "cgames": len({r["event_id"] for r, _ in cl})}
    # The judge (2026-12-03, Michael: "live sportsbook bets are definitely not luck ... your clv might have some problem"):
    # a sportsbook bet is judged by the SHARP price later - its own book's later no-vig price is a soft book's opinion, and
    # starts ~7% below the price paid (half the margin) even when nothing moves. Exchange bets keep their own price later
    # (Kalshi's own price was the best predictor in past tests), which starts below the cost by the fee + half the spread.
    books = bool(b) and all(r["book"] not in EXCHANGES for r in b)
    s["clv"] = s["sharp"] if books else s["own"]
    s["closed"] = len(fair) if books else s["closed"]
    s["cgames"] = len({r["event_id"] for r, _ in fair}) if books else s["cgames"]
    s["judge"] = "sharp" if books else "own"
    s["verdict"] = verdict(s)
    return s


def verdict(s: dict) -> str:
    """early / works / promising / unclear / fails, from own CLV after fee (range over games) and results. Pure."""
    c, r = s["clv"], s["result"]
    if s["closed"] < 50 or s["cgames"] < 15 or not c or c[1] is None:
        return "early"
    if c[2] < 0:
        return "fails"
    if c[1] > 0:
        return "works" if s["closed"] >= 200 and s["graded"] >= 200 and r and r[0] > 0 else "promising"
    return "unclear"


def load(run: int) -> list[dict]:
    with _lock:
        rows = [dict(r) for r in conn().execute(
            "SELECT id,ts,phase,book,bkey,event_id,league,game,start,market,selection,bet_type,line,prop,ref,odds,ask,mid,spread,price,cost,stake,avail,fair,ev,n_sharp,"
            "sharp_age,n_books,n_agree,check_ok,marks,close_mid,close_fair,close_done,result,score,detail FROM bets WHERE run=? ORDER BY ts", (run,))]
    for r in rows:
        r["mk"] = json.loads(r.pop("marks") or "{}")
        if r["book"] in FEE and r["price"]:          # re-price with today's fee (Polymarket went 0.06 -> 0.11; older bets were stored at 0.06)
            r["cost"] = r["price"] + FEE[r["book"]] * r["price"] * (1 - r["price"])
            r["ev"] = r["fair"] / r["cost"] - 1 if r["fair"] else r["ev"]
        try:
            d = json.loads(r.pop("detail") or "{}")
            r["d"] = {"sharp": d.get("sharp") or {}, "books": d.get("books") or {}}
        except ValueError:
            r["d"] = {}
    return rows


def api(run: int | None = None, phase: str = "pregame", by: str = "", strategy: str = "all") -> dict:
    cur = current_run()
    run = run or cur
    rows = load(run)
    mine = [r for r in rows if r["phase"] == phase]
    by_v = collections.defaultdict(list)
    for r in mine:
        by_v[venue(r["book"])].append(r)
    board = []
    for key, name, text, test in STRATEGIES:
        board.append({"key": key, "name": name, "text": text, "v": {v: stats(pick(by_v[v], test)) for v in ("kalshi", "polymarket", "cdna", "books")}})
    test = next((s[3] for s in STRATEGIES if s[0] == strategy), STRATEGIES[0][3])
    split = []
    if by in BY:
        g = collections.defaultdict(list)
        for v in ("kalshi", "polymarket", "cdna", "books"):
            for r in pick(by_v[v], test):
                g[(v, BY[by](r))].append(r)
        split = [{"venue": v, "group": k, **stats(b)} for (v, k), b in sorted(g.items())]
    rec = []
    for v in by_v:
        rec += pick(by_v[v], test)
    rec = sorted(rec, key=lambda r: -r["ts"])[:200]
    with _lock:
        runs = [dict(r) | {"n": conn().execute("SELECT COUNT(*) FROM bets WHERE run=?", (r["id"],)).fetchone()[0]} for r in conn().execute("SELECT * FROM runs ORDER BY id DESC")]
    return {"now": time.time(), "run": run, "current": cur, "runs": runs, "phase": phase, "board": board, "split": split, "total": len(rows),
            "counts": {p: len({r["bkey"] for r in rows if r["phase"] == p}) for p in ("pregame", "live")}, "last": T.last,
            "recent": [{k: r[k] for k in ("id", "ts", "book", "league", "game", "selection", "market", "cost", "stake", "fair", "ev", "n_sharp", "n_books", "n_agree", "result",
                                          "check_ok", "start")} | {"later": later(r), "filled": filled(r), "book_name": es.book_name(r["book"])} for r in rec]}


def bet(bid: int) -> dict | None:
    with _lock:
        r = conn().execute("SELECT * FROM bets WHERE id=?", (bid,)).fetchone()
    if not r:
        return None
    r = dict(r)
    r["detail"], r["marks"] = json.loads(r["detail"] or "{}"), json.loads(r["marks"] or "{}")
    r["book_name"] = es.book_name(r["book"])
    r["names"] = {k: es.book_name(k) for k in list(r["detail"].get("sharp", {})) + list(r["detail"].get("books", {}))}
    return r


T = Test()
