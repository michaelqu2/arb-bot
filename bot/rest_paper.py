"""Paper resting orders on Kalshi favourites - nothing is ever sent (2026-12-03).

Michael: "ok we can build the resting order". Why: every way of TAKING a Kalshi price lost (half the
bid/ask gap + the taker fee ~2-3c), while buying at the bid came out +1.5-3% on 90-99c favourites in
114k past buys (tools/fav_search.py) - IF the bid fills, and resting bids fill most when the price is
about to turn against you. This measures exactly that, on the live books.

Runs inside bot/live_rec.py (same Kalshi orderbook_delta + trade stream). For every market side:
  PLACE  when the side is a favourite (ask ASK_MIN..ASK_MAX c), the bid/ask gap is 1..GAP_MAX c, the
         game is either more than a minute from its start (pre-game) or 2+ min in (in-game), and this
         side has had fewer than MAX_FILLS fills: a paper bid for SIZE contracts at the best bid, at the
         BACK of the queue (everything resting at that price is ahead of us).
  QUEUE  conservative: real trades at our price use up the queue ahead first; when the level shrinks
         without trades we assume the orders that left were BEHIND us (queue ahead = min(itself, level)).
  FILL   only from real trades: a trade where the taker sold into bids on our side at our price (after
         the queue ahead is gone), or any such trade at a worse price than ours (it went through us).
  CANCEL favourite under CANCEL_BELOW c / our bid 2c+ under the best bid for 60 s (then it re-joins) /
         a pre-game order when the game starts / the market stops streaming.
Every fill records: the side's mid +10 s, +60 s, +300 s and (pre-game) at the start - did we get picked
off? - then the result. Profit per contract = won - price - resting fee (none on player props; game
lines pay MAKER_COEF x P x (1-P), a quarter of the taker fee - Kalshi's fee type for those series).
Orders and fills: data/rest_paper.db. `python -m bot.rest_paper` prints the report.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import time
from collections import defaultdict

import requests

log = logging.getLogger("arb_bot.rest_paper")
DB = os.getenv("REST_PAPER_DB") or os.path.join(os.path.dirname(__file__), "..", "data", "rest_paper.db")
SIZE = 10
ASK_MIN, ASK_MAX = 90, 98          # cents
GAP_MAX = 3
CANCEL_BELOW = 85
LEFT_BEHIND_C, LEFT_BEHIND_S = 2, 60
MAX_FILLS = 3
PRE_STOP_S, IN_START_S = 60, 120
MARKS = (10, 60, 300)
MAKER_COEF = 0.0175
# OddsJam "Momentum" method (sharp_move)
SOFT = ("fanduel", "draftkings", "caesars", "betmgm", "betrivers", "fanatics", "hardrockbet")
SHARP_MOVE = 0.03          # Pinnacle's move toward the over, chance points
SHARP_STALE = 0.015        # a slow book within this of Pinnacle's OLD price hasn't moved yet
SHARP_CUSHION_C = 1
SHARP_MIN_EDGE = 0.03      # our price at least this far under Pinnacle's new price
SHARP_WINDOW_S, SHARP_LEAD_S = 3600, 60
B = "https://api.elections.kalshi.com/trade-api/v2"

SCHEMA = """CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, game TEXT, lg TEXT, kind TEXT,
 start REAL, phase TEXT, placed REAL, price INTEGER, ask0 INTEGER, ahead0 REAL, status TEXT, filled REAL DEFAULT 0, fill_ts REAL,
 closed REAL, reason TEXT, marks TEXT DEFAULT '{}', mid_start REAL, result TEXT, strat TEXT DEFAULT 'fav', fair REAL, soft REAL, move_id INTEGER);
CREATE INDEX IF NOT EXISTS orders_open ON orders(status, result);"""


def taker_fee(price_c: int) -> float:
    p = price_c / 100
    return 0.07 * p * (1 - p)


def maker_fee(price_c: int, kind: str) -> float:
    """Resting-order fee per contract, $. Player props: none. Game lines: a quarter of the taker fee. Pure."""
    if kind == "prop":
        return 0.0
    p = price_c / 100
    return MAKER_COEF * p * (1 - p)


def _side_book(book, side):
    """(bids dict cents->qty for this side, best bid c, best ask c) - YES bids are book.yes, NO bids book.no;
    a side's ask = 100 - the other side's best bid. Pure."""
    bids, opp = (book.yes, book.no) if side == "yes" else (book.no, book.yes)
    bid = max((p for p, q in bids.items() if q > 0), default=None)
    ob = max((p for p, q in opp.items() if q > 0), default=None)
    return bids, bid, None if ob is None else 100 - ob


class RestSim:
    def __init__(self, path: str | None = None, clock=time.time):
        self.path = path or DB
        self.clock = clock
        self.meta: dict = {}                 # ticker -> {game, start, lg, kind}
        self.open: dict = {}                 # (ticker, side) -> order dict
        self.fills: dict = defaultdict(int)
        self.mid: dict = {}                  # (ticker, side) -> current mid c
        self.pending: list = []              # filled orders still collecting marks
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(orders)")}
        for col, typ in (("strat", "TEXT DEFAULT 'fav'"), ("fair", "REAL"), ("soft", "REAL"), ("move_id", "INTEGER")):
            if col not in cols:
                self.db.execute(f"ALTER TABLE orders ADD COLUMN {col} {typ}")
        self.db.commit()
        self.books: dict = {}                # ticker -> the live book (the stream's own object)
        self.sharp_done: set = set()         # tickers already tried by the sharp-move strategy
        for t, s, n in self.db.execute("SELECT ticker, side, COUNT(*) FROM orders WHERE filled > 0 AND COALESCE(strat,'fav')='fav' GROUP BY 1, 2"):
            self.fills[(t, s)] = n
        self.sharp_done = {r[0] for r in self.db.execute("SELECT ticker FROM orders WHERE strat='sharp'")}

    def set_meta(self, ticker, game, start, lg, kind):
        self.meta[ticker] = {"game": game, "start": start, "lg": lg, "kind": kind}

    # --- orders ---------------------------------------------------------------------------
    def _place(self, t, side, price, ask, ahead, phase, now, strat="fav", extra=None):
        m = self.meta[t]
        extra = extra or {}
        cur = self.db.execute("INSERT INTO orders (ticker, side, game, lg, kind, start, phase, placed, price, ask0, ahead0, status, strat, fair, soft, move_id) "
                              "VALUES (?,?,?,?,?,?,?,?,?,?,?, 'resting', ?,?,?,?)",
                              (t, side, m["game"], m["lg"], m["kind"], m["start"], phase, now, price, ask, ahead, strat,
                               extra.get("fair"), extra.get("soft"), extra.get("move_id")))
        self.db.commit()
        key = (t, side) if strat == "fav" else (t, side, strat)
        self.open[key] = {"id": cur.lastrowid, "price": price, "ahead": ahead, "filled": 0.0, "placed": now,
                          "phase": phase, "behind_since": None, "start": m["start"], "kind": m["kind"], "strat": strat}

    def _close(self, key, now, reason):
        o = self.open.pop(key, None)
        if not o:
            return
        status = "filled" if o["filled"] >= SIZE - 1e-9 else "partial" if o["filled"] > 0 else "cancelled"
        self.db.execute("UPDATE orders SET status=?, filled=?, closed=?, reason=?, fill_ts=COALESCE(fill_ts, ?) WHERE id=?",
                        (status, o["filled"], now, reason, now if o["filled"] > 0 else None, o["id"]))
        self.db.commit()
        if o["filled"] > 0:
            if o.get("strat", "fav") == "fav":
                self.fills[key] += 1
            self.pending.append({"id": o["id"], "key": key, "ts": o.get("fill_ts", now), "marks": {}, "start": o["start"],
                                 "phase": o["phase"]})

    def on_book(self, book, now: float | None = None):
        now = self.clock() if now is None else now
        t = book.market_ticker
        m = self.meta.get(t)
        if not m or book.seq is None:
            return
        self.books[t] = book
        for key in [k for k in self.open if len(k) == 3 and k[0] == t]:           # other strategies: queue + start only
            o = self.open[key]
            bids = book.yes if key[1] == "yes" else book.no
            o["ahead"] = min(o["ahead"], bids.get(o["price"], 0.0))
            if m["start"] and now >= m["start"]:
                self._close(key, now, "game started")
        for side in ("yes", "no"):
            bids, bid, ask = _side_book(book, side)
            if bid is not None and ask is not None:
                self.mid[(t, side)] = (bid + ask) / 2
            key = (t, side)
            o = self.open.get(key)
            if o:
                o["ahead"] = min(o["ahead"], bids.get(o["price"], 0.0))     # cancels assumed behind us
                if ask is None or ask < CANCEL_BELOW:
                    self._close(key, now, "no longer a favourite")
                    continue
                if o["phase"] == "pre-game" and m["start"] and now >= m["start"]:
                    self._close(key, now, "game started")
                    continue
                if bid is not None and bid - o["price"] >= LEFT_BEHIND_C:
                    o["behind_since"] = o["behind_since"] or now
                    if now - o["behind_since"] >= LEFT_BEHIND_S:
                        self._close(key, now, "left behind")
                else:
                    o["behind_since"] = None
                continue
            if self.fills[key] >= MAX_FILLS or bid is None or ask is None or not ASK_MIN <= ask <= ASK_MAX \
                    or not 1 <= ask - bid <= GAP_MAX or not m["start"]:
                continue
            if now < m["start"] - PRE_STOP_S:
                phase = "pre-game"
            elif now >= m["start"] + IN_START_S:
                phase = "in-game"
            else:
                continue
            self._place(t, side, bid, ask, bids.get(bid, 0.0), phase, now)

    def on_trade(self, raw: dict, now: float | None = None):
        """A real fill on Kalshi. Taker 'no' sold into YES bids at yes_price; taker 'yes' into NO bids at 100 - yes_price."""
        now = self.clock() if now is None else now
        t = raw.get("market_ticker")
        try:
            yp = round(float(raw.get("yes_price_dollars")) * 100)
            n = float(raw.get("count_fp") or raw.get("count") or 0)
        except (TypeError, ValueError):
            return
        taker = raw.get("taker_side")
        side, px = ("yes", yp) if taker == "no" else ("no", 100 - yp) if taker == "yes" else (None, None)
        if not side or n <= 0:
            return
        for key in [k for k in self.open if k[0] == t and k[1] == side]:
            o = self.open[key]
            if px > o["price"]:
                continue
            if px < o["price"]:                       # it traded through our price: we were filled
                got = SIZE - o["filled"]
            elif o["ahead"] >= n:
                o["ahead"] -= n
                continue
            else:
                got = min(SIZE - o["filled"], n - o["ahead"])
                o["ahead"] = 0.0
            if got > 0:
                o["filled"] += got
                o.setdefault("fill_ts", now)
                if o["filled"] >= SIZE - 1e-9:
                    self._close(key, now, "filled")

    def sharp_move(self, mv: dict, now: float | None = None) -> str:
        """OddsJam's "Momentum" method (2026-12-03, Michael sent the video): Pinnacle moved 3+ pts toward the
        OVER on a player prop, a slow book still shows the old price -> rest a bid on Kalshi's YES ("N+" = the
        over) at the slow book's old price minus SHARP_CUSHION_C, only if that's SHARP_MIN_EDGE under Pinnacle's
        new price, within SHARP_WINDOW_S of the start. One try per market. Returns what happened (for the log)."""
        now = self.clock() if now is None else now
        t = mv.get("ref")
        m = self.meta.get(t)
        if not m or t in self.sharp_done:
            return "skip"
        if not m["start"] or not SHARP_LEAD_S <= m["start"] - now <= SHARP_WINDOW_S:
            return "outside the window"
        book = self.books.get(t)
        if book is None:
            return "no live book"
        others = mv.get("others") or {}
        stale = [p for b, (p, _age) in others.items() if b.split("_")[0] in SOFT and abs(p - mv["v0"]) <= SHARP_STALE]
        if not stale:
            return "no slow book left"
        soft = min(stale)                                   # the best (lowest) over price still up at a slow book
        price = math.floor(100 * soft) - SHARP_CUSHION_C
        if price < 2 or mv["v1"] - price / 100 < SHARP_MIN_EDGE:
            return "not enough edge"
        bids, bid, ask = _side_book(book, "yes")
        self.sharp_done.add(t)
        extra = {"fair": mv["v1"], "soft": soft, "move_id": mv.get("id")}
        if ask is not None and ask <= price:                # Kalshi already sells it that cheap: a take, logged apart
            self._place(t, "yes", ask, ask, 0.0, "pre-game", now, "sharp_take", extra)
            o = self.open[(t, "yes", "sharp_take")]
            o["filled"], o["fill_ts"] = SIZE, now
            self._close((t, "yes", "sharp_take"), now, "taken at the ask")
            return "took the ask"
        self._place(t, "yes", price, ask, bids.get(price, 0.0), "pre-game", now, "sharp", extra)
        return f"rested at {price}c (slow book {100 * soft:.1f}, Pinnacle {100 * mv['v1']:.1f}, ask {ask})"

    def drop_missing(self, tickers: set, now: float | None = None):
        """Markets no longer streamed: their resting orders are cancelled."""
        now = self.clock() if now is None else now
        for key in [k for k in self.open if k[0] not in tickers]:
            self._close(key, now, "market left the stream")

    def tick(self, now: float | None = None):
        """Markouts for recent fills (+10 s, +60 s, +300 s, and at the start for pre-game ones)."""
        now = self.clock() if now is None else now
        keep = []
        for f in self.pending:
            mid = self.mid.get(tuple(f["key"][:2]))
            changed = False
            for s in MARKS:
                if str(s) not in f["marks"] and now - f["ts"] >= s and mid is not None:
                    f["marks"][str(s)] = mid
                    changed = True
            if f["phase"] == "pre-game" and f["start"] and now >= f["start"] and "start" not in f["marks"]:
                f["marks"]["start"] = self.mid.get(tuple(f["key"][:2]))
                self.db.execute("UPDATE orders SET mid_start=? WHERE id=?", (f["marks"]["start"], f["id"]))
                changed = True
            if changed:
                self.db.execute("UPDATE orders SET marks=? WHERE id=?", (json.dumps(f["marks"]), f["id"]))
            done = all(str(s) in f["marks"] for s in MARKS) and (f["phase"] != "pre-game" or "start" in f["marks"])
            if not done and now - f["ts"] < 6 * 3600:
                keep.append(f)
        self.pending = keep
        self.db.commit()

    def status(self) -> dict:
        r = self.db.execute("SELECT COUNT(*), SUM(filled > 0) FROM orders").fetchone()
        return {"resting": len(self.open), "orders": r[0], "with_fills": r[1] or 0}


def settle(path: str | None = None) -> int:
    """Results for filled orders whose market has settled (Kalshi's own result)."""
    c = sqlite3.connect(path or DB, timeout=30)
    c.executescript(SCHEMA)
    tickers = [r[0] for r in c.execute("SELECT DISTINCT ticker FROM orders WHERE filled > 0 AND result IS NULL AND start < ?",
                                       (time.time() - 2 * 3600,))]
    n = 0
    for i in range(0, len(tickers), 100):
        try:
            j = requests.get(B + "/markets", params={"tickers": ",".join(tickers[i:i + 100]), "limit": 100}, timeout=30).json()
        except Exception:  # noqa: BLE001
            continue
        for m in j.get("markets") or []:
            if m.get("result") in ("yes", "no"):
                c.execute("UPDATE orders SET result=? WHERE ticker=? AND result IS NULL", (m["result"], m["ticker"]))
                n += 1
    c.commit()
    return n


# --- report ---------------------------------------------------------------------------

def report(path: str | None = None):
    c = sqlite3.connect(f"file:{path or DB}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("SELECT * FROM orders")]
    if not rows:
        print("no paper orders yet")
        return
    print(f"{len(rows)} paper orders, {sum(r['status'] == 'resting' for r in rows)} resting now, "
          f"{sum(r['filled'] > 0 for r in rows)} with a fill ({sum(r['filled'] for r in rows):.0f} contracts)")

    def show(lbl, sub):
        placed = len(sub)
        f = [r for r in sub if r["filled"] > 0]
        if not placed:
            return
        line = f"  {lbl:30} orders {placed:5}  filled {len(f):4} ({100 * len(f) / placed:4.1f}%)"
        mk = {}
        for s in ("10", "60", "300", "start"):
            xs = [(json.loads(r["marks"]).get(s) or 0) / 100 - r["price"] / 100 for r in f if json.loads(r["marks"]).get(s) is not None]
            if xs:
                mk[s] = sum(xs) / len(xs)
        line += "  price after fill vs ours: " + " ".join(f"{k}{'s' if k != 'start' else ''} {100 * v:+.1f}c" for k, v in mk.items())
        g = [r for r in f if r["result"] in ("yes", "no")]
        if g:
            per = defaultdict(lambda: [0.0, 0.0])
            for r in g:
                won = r["result"] == r["side"]
                fee = taker_fee(r["price"]) if r["strat"] == "sharp_take" else maker_fee(r["price"], r["kind"])
                prof = ((1.0 if won else 0.0) - r["price"] / 100 - fee) * r["filled"]
                per[r["game"]][0] += prof
                per[r["game"]][1] += r["price"] / 100 * r["filled"]
            tot, stake = sum(v[0] for v in per.values()), sum(v[1] for v in per.values())
            m = tot / stake
            se = math.sqrt(sum((v[0] - m * v[1]) ** 2 for v in per.values())) / stake
            line += f"  | settled {len(g)}: won {100 * sum(r['result'] == r['side'] for r in g) / len(g):.1f}% at {sum(r['price'] for r in g) / len(g):.1f}c avg, return {100 * m:+.2f}% ({100 * (m - 1.96 * se):+.1f}..{100 * (m + 1.96 * se):+.1f}) {len(per)} games"
        print(line)
    show("all", rows)
    for st in sorted({r["strat"] or "fav" for r in rows}):
        show(f"strategy {st}", [r for r in rows if (r["strat"] or "fav") == st])
    rows = [r for r in rows if (r["strat"] or "fav") == "fav"]
    print(" favourites only:")
    for k in ("phase", "kind", "lg"):
        for v in sorted({r[k] for r in rows if r[k]}):
            show(f"{k} {v}", [r for r in rows if r[k] == v])
    for lo, hi in ((90, 93), (93, 96), (96, 99)):
        show(f"ask {lo}-{hi - 1}c when placed", [r for r in rows if lo <= r["ask0"] < hi])
    print("  cancel reasons:", dict(c.execute("SELECT COALESCE(reason, status), COUNT(*) FROM orders WHERE filled = 0 GROUP BY 1").fetchall()))


if __name__ == "__main__":
    report()
