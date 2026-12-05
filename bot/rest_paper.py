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


# Variants that rest at the book (2026-12-03, Michael: "test everything you can think of"). Each runs its own paper
# orders on the same live data. ask_min..ask_max = when to rest (the side's ask, c); keep_lo/keep_hi = cancel when
# the ask leaves this range; improve = rest this many cents ABOVE the best bid (jump the queue) when the gap allows.
BOOK_STRATS = (
    {"name": "fav", "ask_min": 90, "ask_max": 98, "keep_lo": 85, "keep_hi": 99, "improve": 0},      # the main test
    {"name": "fav_front", "ask_min": 90, "ask_max": 98, "keep_lo": 85, "keep_hi": 99, "improve": 1},  # 1c better: front of the line
    {"name": "fav80", "ask_min": 80, "ask_max": 89, "keep_lo": 75, "keep_hi": 92, "improve": 0},
    {"name": "coin", "ask_min": 40, "ask_max": 60, "keep_lo": 30, "keep_hi": 70, "improve": 0},      # does resting work off favourites?
    {"name": "dog", "ask_min": 15, "ask_max": 35, "keep_lo": 10, "keep_hi": 40, "improve": 0},       # history said +10% at the bid
)
# Variants of the sharp-move (OddsJam "Momentum") method. sides: over = YES only (the video), both = unders too;
# price: soft = a slow book's old price - cushion (the video), fair = Pinnacle's new price - 3c (no slow book needed)
SHARP_STRATS = (
    {"name": "sharp", "window": 3600, "sides": "over", "price": "soft"},
    {"name": "sharp_3h", "window": 3 * 3600, "sides": "over", "price": "soft"},
    {"name": "sharp_both", "window": 3600, "sides": "both", "price": "soft"},
    {"name": "sharp_fair", "window": 3600, "sides": "both", "price": "fair"},
)
# Book-move following, resting instead of taking (2026-12-03, Michael: "yes do that too"). Trigger = move_lab's rule A,
# the one that looked best: FanDuel and Kalshi agreed (within 1.5 pts), FanDuel moved 3+ pts, Kalshi hasn't followed
# (moved under a third of it), 10 min - 6 h before the start, Kalshi's gap <= 4c. Rest a bid on the side FanDuel moved
# toward instead of paying the ask + fee (props: no maker fee). bid = join the best bid; front = 1c above it when the
# gap allows. Never above FanDuel's new price - 1c. One try per market, side and variant; cancelled after FOLLOW_TTL_S,
# when Kalshi's best bid moves FOLLOW_BEHIND_C+ past ours (it followed without us), or at the start.
FOLLOW_BOOKS = ("fanduel", "fanduel_owls")
FOLLOW_STRATS = ({"name": "follow_bid", "improve": 0}, {"name": "follow_front", "improve": 1})
FOLLOW_MOVE, FOLLOW_AGREE, FOLLOW_WIDTH = 0.03, 0.015, 0.04
FOLLOW_WINDOW = (600, 6 * 3600)
FOLLOW_TTL_S, FOLLOW_BEHIND_C = 1800, 2
BREAK_WORDS = ("halftime", "end of", "end ", "intermission", "break", "timeout")


class RestSim:
    def __init__(self, path: str | None = None, clock=time.time):
        self.path = path or DB
        self.clock = clock
        self.meta: dict = {}                 # ticker -> {game, start, lg, kind}
        self.open: dict = {}                 # (ticker, side, strategy) -> order dict
        self.fills: dict = defaultdict(int)  # (ticker, side, strategy) -> orders that got fills
        self.mid: dict = {}                  # (ticker, side) -> current mid c
        self.pending: list = []              # filled orders still collecting marks
        self.books: dict = {}                # ticker -> the live book (the stream's own object)
        self.note_fn = None                  # game -> what ESPN says right now (live_rec sets it)
        self.db = sqlite3.connect(self.path, timeout=30)
        try:      # WAL: a long read (a report) no longer blocks the sim's writes ("database is locked", 2026-12-04)
            self.db.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(orders)")}
        for col, typ in (("strat", "TEXT DEFAULT 'fav'"), ("fair", "REAL"), ("soft", "REAL"), ("move_id", "INTEGER"), ("note", "TEXT")):
            if col not in cols:
                self.db.execute(f"ALTER TABLE orders ADD COLUMN {col} {typ}")
        # orders resting when the process stopped can't be followed any more: closed as they stood (a restart)
        self.db.execute("UPDATE orders SET status = CASE WHEN filled >= ? THEN 'filled' WHEN filled > 0 THEN 'partial' ELSE 'cancelled' END, "
                        "closed = ?, reason = 'recorder restarted' WHERE status = 'resting'", (SIZE - 1e-9, clock()))
        self.db.commit()
        for t, sd, st, n in self.db.execute("SELECT ticker, side, COALESCE(strat,'fav'), COUNT(*) FROM orders WHERE filled > 0 GROUP BY 1, 2, 3"):
            self.fills[(t, sd, st)] = n
        self.sharp_done = {tuple(r) for r in self.db.execute("SELECT strat, ticker, side FROM orders WHERE strat LIKE 'sharp%' OR strat LIKE 'follow%'")}

    def set_meta(self, ticker, game, start, lg, kind):
        self.meta[ticker] = {"game": game, "start": start, "lg": lg, "kind": kind}

    # --- orders ---------------------------------------------------------------------------
    def _place(self, t, side, price, ask, ahead, phase, now, strat="fav", extra=None):
        m = self.meta[t]
        extra = extra or {}
        note = None
        if phase == "in-game" and self.note_fn:
            try:
                note = self.note_fn(m["game"])
            except Exception:  # noqa: BLE001
                note = None
        cur = self.db.execute("INSERT INTO orders (ticker, side, game, lg, kind, start, phase, placed, price, ask0, ahead0, status, strat, fair, soft, move_id, note) "
                              "VALUES (?,?,?,?,?,?,?,?,?,?,?, 'resting', ?,?,?,?,?)",
                              (t, side, m["game"], m["lg"], m["kind"], m["start"], phase, now, price, ask, ahead, strat,
                               extra.get("fair"), extra.get("soft"), extra.get("move_id"), note))
        self.db.commit()
        self.open[(t, side, strat)] = {"id": cur.lastrowid, "price": price, "ahead": ahead, "filled": 0.0, "placed": now,
                                       "phase": phase, "behind_since": None, "start": m["start"], "kind": m["kind"], "strat": strat}

    def _close(self, key, now, reason):
        o = self.open.pop(key, None)
        if not o:
            return
        status = "filled" if o["filled"] >= SIZE - 1e-9 else "partial" if o["filled"] > 0 else "cancelled"
        self.db.execute("UPDATE orders SET status=?, filled=?, closed=?, reason=?, fill_ts=COALESCE(fill_ts, ?) WHERE id=?",
                        (status, o["filled"], now, reason, o.get("fill_ts", now) if o["filled"] > 0 else None, o["id"]))
        self.db.commit()
        if o["filled"] > 0:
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
        cfg = {c["name"]: c for c in BOOK_STRATS}
        for side in ("yes", "no"):
            bids, bid, ask = _side_book(book, side)
            if bid is not None and ask is not None:
                self.mid[(t, side)] = (bid + ask) / 2
            for key in [k for k in self.open if k[0] == t and k[1] == side]:
                o = self.open[key]
                o["ahead"] = min(o["ahead"], bids.get(o["price"], 0.0))     # cancels assumed behind us
                if o["phase"] == "pre-game" and m["start"] and now >= m["start"]:
                    self._close(key, now, "game started")
                    continue
                if key[2].startswith("follow"):
                    if now - o["placed"] >= FOLLOW_TTL_S:
                        self._close(key, now, "timed out")
                    elif bid is not None and bid - o["price"] >= FOLLOW_BEHIND_C:
                        self._close(key, now, "Kalshi moved without us")
                    continue
                c = cfg.get(key[2])
                if not c:                                                     # sharp variants: queue + start only
                    continue
                if ask is None or not c["keep_lo"] <= ask <= c["keep_hi"]:
                    self._close(key, now, "price left the range")
                    continue
                if bid is not None and bid - o["price"] >= LEFT_BEHIND_C:
                    o["behind_since"] = o["behind_since"] or now
                    if now - o["behind_since"] >= LEFT_BEHIND_S:
                        self._close(key, now, "left behind")
                else:
                    o["behind_since"] = None
            if bid is None or ask is None or not m["start"] or not 1 <= ask - bid <= GAP_MAX:
                continue
            if now < m["start"] - PRE_STOP_S:
                phase = "pre-game"
            elif now >= m["start"] + IN_START_S:
                phase = "in-game"
            else:
                continue
            for c in BOOK_STRATS:
                key = (t, side, c["name"])
                if key in self.open or self.fills[key] >= MAX_FILLS or not c["ask_min"] <= ask <= c["ask_max"]:
                    continue
                price = bid + c["improve"] if ask - bid > c["improve"] else bid
                self._place(t, side, price, ask, bids.get(price, 0.0), phase, now, c["name"])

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

    def sharp_move(self, mv: dict, now: float | None = None) -> dict:
        """OddsJam's "Momentum" method and its variants (SHARP_STRATS): Pinnacle moved SHARP_MOVE+ pts on a Kalshi
        market -> rest a bid on the side it moved toward. mv's v0/v1/others are YES (over) chances; d > 0 = toward
        YES. The video: overs only, a slow book (SOFT) still within SHARP_STALE of Pinnacle's old price, rest at that
        slow book's old price minus SHARP_CUSHION_C, only if SHARP_MIN_EDGE under Pinnacle's new price, within an hour
        of the start. One try per market, side and variant. Returns {variant: what happened}."""
        now = self.clock() if now is None else now
        t = mv.get("ref")
        m = self.meta.get(t)
        out = {}
        if not m or not m["start"]:
            return {"all": "skip"}
        book = self.books.get(t)
        side = "yes" if mv["d"] > 0 else "no"
        others = mv.get("others") or {}
        stale = [p for b, (p, _age) in others.items() if b.split("_")[0] in SOFT and abs(p - mv["v0"]) <= SHARP_STALE]
        fair = mv["v1"] if side == "yes" else 1 - mv["v1"]
        for c in SHARP_STRATS:
            name = c["name"]
            if c["sides"] == "over" and side != "yes":
                continue
            if (name, t, side) in self.sharp_done:
                out[name] = "skip"
                continue
            if not SHARP_LEAD_S <= m["start"] - now <= c["window"]:
                out[name] = "outside the window"
                continue
            if book is None:
                out[name] = "no live book"
                continue
            if c["price"] == "soft":
                if not stale:
                    out[name] = "no slow book left"
                    continue
                soft = min(stale) if side == "yes" else 1 - max(stale)     # the best price still up at a slow book
                price = math.floor(100 * soft) - SHARP_CUSHION_C
            else:
                soft = None
                price = math.floor(100 * fair) - 3
            if price < 2 or fair - price / 100 < SHARP_MIN_EDGE - 1e-9:
                out[name] = "not enough edge"
                continue
            bids, bid, ask = _side_book(book, side)
            self.sharp_done.add((name, t, side))
            extra = {"fair": fair, "soft": soft, "move_id": mv.get("id")}
            if ask is not None and ask <= price:            # Kalshi already sells it that cheap: a take, logged apart
                tname = name + "_take"
                self._place(t, side, ask, ask, 0.0, "pre-game", now, tname, extra)
                o = self.open[(t, side, tname)]
                o["filled"], o["fill_ts"] = SIZE, now
                self._close((t, side, tname), now, "taken at the ask")
                out[name] = "took the ask"
                continue
            self._place(t, side, price, ask, bids.get(price, 0.0), "pre-game", now, name, extra)
            out[name] = f"rested at {price}c (slow book {'-' if soft is None else round(100 * soft, 1)}, Pinnacle {100 * fair:.1f}, ask {ask})"
        return out

    def follow_move(self, mv: dict, now: float | None = None) -> dict:
        """FanDuel moved (move_lab rule A) and Kalshi hasn't followed -> rest a bid on Kalshi on the side FanDuel moved
        toward (FOLLOW_STRATS). mv: a move_lab.moves row - v0/v1 = FanDuel's YES chance before/after, k0 = Kalshi's YES
        mid before, mid = Kalshi's YES mid at the move, width = its gap, d > 0 = toward YES. Returns {variant: what}."""
        now = self.clock() if now is None else now
        t = mv.get("ref")
        m = self.meta.get(t)
        if not m or not m["start"] or mv.get("kind", "step") != "step" or mv.get("k0") is None or mv.get("mid") is None:
            return {"all": "skip"}
        s, ad = (1 if mv["d"] > 0 else -1), abs(mv["d"])
        if ad < FOLLOW_MOVE - 1e-9 or abs(mv["v0"] - mv["k0"]) > FOLLOW_AGREE + 1e-9:
            return {"all": "not rule A"}
        if (mv["mid"] - mv["k0"]) * s >= ad / 3 or not 0.05 < mv["mid"] < 0.95 or (mv.get("width") or 9) > FOLLOW_WIDTH + 1e-9:
            return {"all": "Kalshi already moved / thin"}
        if not FOLLOW_WINDOW[0] <= m["start"] - now <= FOLLOW_WINDOW[1]:
            return {"all": "outside the window"}
        book = self.books.get(t)
        if book is None:
            return {"all": "no live book"}
        side = "yes" if s > 0 else "no"
        fair = mv["v1"] if side == "yes" else 1 - mv["v1"]
        cap = math.floor(100 * fair) - 1
        bids, bid, ask = _side_book(book, side)
        out = {}
        for c in FOLLOW_STRATS:
            name = c["name"]
            if (name, t, side) in self.sharp_done:
                out[name] = "skip"
                continue
            if bid is None or ask is None:
                out[name] = "no two-sided book"
                continue
            price = min(bid + c["improve"] if ask - bid > c["improve"] else bid, cap)
            if price < 2:
                out[name] = "no room"
                continue
            self.sharp_done.add((name, t, side))
            self._place(t, side, price, ask, 0.0 if price > bid else bids.get(price, 0.0), "pre-game", now, name,
                        {"fair": fair, "move_id": mv.get("id")})
            out[name] = f"rested at {price}c (bid {bid}, ask {ask}, FanDuel now {100 * fair:.1f})"
        return out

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
        by = dict(self.db.execute("SELECT COALESCE(strat,'fav'), COUNT(*) FROM orders GROUP BY 1").fetchall())
        return {"resting": len(self.open), "orders": r[0], "with_fills": r[1] or 0, "by_strategy": by}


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
    ing = [r for r in rows if r["phase"] == "in-game" and (r["strat"] or "fav") in ("fav", "fav_front", "fav80", "coin", "dog")]
    if ing:
        brk = lambda r: bool(r.get("note")) and any(w in (r["note"] or "").lower() for w in BREAK_WORDS)  # noqa: E731
        show("in-game, placed during a break", [r for r in ing if brk(r)])
        show("in-game, placed in play", [r for r in ing if not brk(r)])
    rows = [r for r in rows if (r["strat"] or "fav") == "fav"]
    print(" main favourites test (fav) only:")
    for k in ("phase", "kind", "lg"):
        for v in sorted({r[k] for r in rows if r[k]}):
            show(f"{k} {v}", [r for r in rows if r[k] == v])
    for lo, hi in ((90, 93), (93, 96), (96, 99)):
        show(f"ask {lo}-{hi - 1}c when placed", [r for r in rows if lo <= r["ask0"] < hi])
    print("  cancel reasons:", dict(c.execute("SELECT COALESCE(reason, status), COUNT(*) FROM orders WHERE filled = 0 GROUP BY 1").fetchall()))


if __name__ == "__main__":
    report()
