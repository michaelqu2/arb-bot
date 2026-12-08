"""Paper test: a sportsbook moves, does Kalshi / Polymarket follow? (2026-11-30, Michael: "when kalshi
and fanduel agreed, we wait for fanduel to move, and kalshi doesn't move we take the odds" -> "ok lets go")

Pre-game only, NO ORDER CODE. The backtest (tools/kalshi_fast_signal.py) could only buy 1-3 minutes
after a move; this records it live: every SportsGameOdds move of the books in BOOKS (polled every few seconds), the exchange's own book at that moment (WebSocket), then
the exchange at +1 s .. +30 min and its LAST MID BEFORE THE START (= own CLV), and Kalshi's result.

Everything >= 1.5 pts is stored raw in data/move_lab.db; the RULES below are applied when reading, and
were fixed before any data existed (don't tune them on the data they are judged by):
  A  FanDuel and the exchange agreed (<= 1.5 pts), FanDuel moved 3+ pts, the exchange stayed
  B  FanDuel was 2+ pts ahead and moved 3+ more, the exchange stayed
  the same two for every other book, and SHARPS (two sharp books moving together), are exploratory rows.
Entry = the real ask 1 s after we see the move, fee included; one bet per proposition, side and rule (the rung
nearest 50c); ranges count GAMES, not bets. `python -m bot.move_lab [--report]`.
"""
from __future__ import annotations

import bisect
import collections
import json
import logging
import math
import os
import sqlite3
import sys
import threading
import time

import requests

from . import config, devig, line_shift, sgo_sharp

log = logging.getLogger("arb_bot.move_lab")
DB = os.getenv("MOVE_LAB_DB", "data/move_lab.db")
LEAGUES = ("NBA", "NFL", "NHL", "NCAAB", "NCAAF")
# sharp books first (2026-12-01, Michael: "make sure you have other sharpbook too"), betting exchanges, then the rest
SHARP = ("pinnacle", "circa", "betonline", "bookmakereu")
EXCHANGES = ("novig", "prophetexchange", "matchbook", "betfairexchange")
BOOKS = SHARP + EXCHANGES + ("fanduel", "draftkings", "caesars", "betrivers")
# the same books' player props through Owls (2026-12-01), as separate books "<book>_owls": which feed shows a
# real change first is table feed_changes / race()
OWLS_PROPS = ("fanduel", "draftkings", "pinnacle")
OWLS_GAP_S = 7.0
FEE = {"kalshi": 0.07, "polymarket": config.POLYMARKET_FEE_COEF}     # Polymarket US raised its taker fee to 0.11 (checked 2026-12-02)
HORIZON_S = 20 * 3600           # games starting within this are watched (rules only use the last 6 h)
MIN_TO_START_S = 600
WINDOW = (MIN_TO_START_S, 6 * 3600)       # a rule's default: moves 10 min to 6 h before the start
MIN_MOVE, MAX_WIDTH = 0.015, 0.06
MAX_GAP_S = 900                 # a book unseen this long: its next price is not a "move"
MAX_HOLD, MIN_HOLD = 0.15, -0.01
MARKS = (1, 2, 5, 10, 30, 60, 120, 300, 600, 1800)
REPEAT_S = 120
CLOSE_MAX_AGE_S = 900
# SportsGameOdds stat -> line_shift model, fitted ones only; any other line must match exactly
SHIFT = {"NBA": {"points": "points", "rebounds": "rebounds", "assists": "assists", "threePointersMade": "three_points_made",
                 "points+rebounds+assists": "pts_rebs_asts", "steals": "steals"},
         "NFL": {"receiving_yards": "receiving_yds", "receiving_receptions": "receptions", "rushing_yards": "rushing_yds",
                 "passing_yards": "passing_yds"}}
SHIFT["NCAAF"] = {}

SCHEMA = """CREATE TABLE IF NOT EXISTS moves (
 id INTEGER PRIMARY KEY, ts REAL, venue TEXT, ref TEXT, event_id TEXT, league TEXT, game TEXT, label TEXT, odd_id TEXT, line REAL,
 start REAL, book TEXT, kind TEXT, d REAL, v0 REAL, v1 REAL, moved_line INTEGER, book_age REAL, since_prev REAL, side INTEGER,
 k0 REAL, k60 REAL, k300 REAL, mid REAL, ask REAL, size REAL, width REAL, others TEXT, marks TEXT, close_mid REAL, close_done INTEGER DEFAULT 0,
 result TEXT);
CREATE INDEX IF NOT EXISTS moves_start ON moves(start);
CREATE TABLE IF NOT EXISTS feed_changes (t REAL, src TEXT, book TEXT, event_id TEXT, odd_id TEXT, line REAL, o REAL, u REAL, stamp REAL, start REAL,
 PRIMARY KEY (t, src, book, event_id, odd_id));
CREATE TABLE IF NOT EXISTS gaps (id INTEGER PRIMARY KEY, ts REAL, tag TEXT, venue TEXT, ref TEXT, event_id TEXT, league TEXT, game TEXT, label TEXT, odd_id TEXT,
 line REAL, start REAL, side INTEGER, mid REAL, ask REAL, size REAL, width REAL, n INTEGER, n_yes INTEGER, med REAL, books TEXT, close_mid REAL,
 close_done INTEGER DEFAULT 0, result TEXT, UNIQUE(tag, ref, side));"""


def conn(path: str | None = None) -> sqlite3.Connection:
    c = sqlite3.connect(path or DB, timeout=30, check_same_thread=False)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(SCHEMA)
    c.row_factory = sqlite3.Row
    return c


# ------------------------------------------------------------------ pure parts
def book_p(entry: dict, opp: dict, book: str, odd_id: str, line: float | None, stat_model: str | None):
    """(no-vig chance of `odd_id` at `line`, the book's own line, older lastUpdatedAt) or None. Pure."""
    from .ev_screener import american_to_decimal
    x, y = (entry.get("byBookmaker") or {}).get(book), (opp.get("byBookmaker") or {}).get(book)
    if not x or not y or not x.get("available") or not y.get("available"):
        return None
    u, u2 = sgo_sharp._ts(x.get("lastUpdatedAt")), sgo_sharp._ts(y.get("lastUpdatedAt"))
    try:
        d1, d2 = american_to_decimal(x.get("odds")), american_to_decimal(y.get("odds"))
    except (TypeError, ValueError):
        return None
    if not d1 or not d2 or not u or not u2 or not MIN_HOLD <= 1 / d1 + 1 / d2 - 1 <= MAX_HOLD:
        return None
    p = devig.power_two_way(1 / d1, 1 / d2)
    if p is None:
        return None
    ln = None
    bt = odd_id.split("-")[-2]
    if bt in ("sp", "ou"):
        f = "spread" if bt == "sp" else "overUnder"
        try:
            ln, ln2 = float(x.get(f)), float(y.get(f))
        except (TypeError, ValueError):
            return None
        if abs(ln + ln2 if bt == "sp" else ln - ln2) > 1e-9 or line is None:
            return None
        if abs(ln - line) > 1e-9:
            if bt != "ou" or not stat_model or not odd_id.endswith("-over") or abs(ln - line) > max(1.0, .2 * line):
                return None
            p = line_shift.prob_at_line(p, ln, line, "higher", stat_model)
            if p is None:
                return None
    return p, ln, min(u, u2)


class BookState:
    """One book on one market: what it said, and whether this reading is a move."""
    __slots__ = ("v", "ln", "upd", "seen", "hist")

    def __init__(self):
        self.v = self.ln = self.upd = self.seen = None
        self.hist = collections.deque(maxlen=60)

    def add(self, v: float, ln, upd: float, now: float):
        """Returns None or {kind, d, v0, upd0, moved_line}. Pure but for self."""
        out = None
        if self.v is not None and upd < self.upd:          # an older copy: ignore
            return None
        if self.seen is None or now - self.seen > MAX_GAP_S:
            self.hist.clear()
        elif abs(v - self.v) > 1e-6:
            d = v - self.v
            ten = next((h for h in self.hist if now - h[0] <= 600), self.hist[-1] if self.hist else None)
            base = [h for h in self.hist if now - h[0] > 600]
            ten = base[-1] if base else ten                # the price in force 10 min ago
            if abs(d) >= MIN_MOVE:
                out = {"kind": "step", "d": d, "v0": self.v, "upd0": self.upd, "moved_line": ln != self.ln}
            elif ten and abs(v - ten[1]) >= 0.03:
                out = {"kind": "ten", "d": v - ten[1], "v0": ten[1], "upd0": max(ten[0], now - 600), "moved_line": ln != ten[2]}
        if self.v is None or not self.hist or abs(v - self.v) > 1e-6:
            self.hist.append((now, v, ln))
        self.v, self.ln, self.upd, self.seen = v, ln, upd, now
        return out


def mid_at(series, t: float):
    """Exchange mid in force at time t (series = [(ts, mid)] of changes), None if we weren't watching yet. Pure."""
    i = bisect.bisect_right([s[0] for s in series], t) - 1
    return series[i][1] if i >= 0 else None


def top(lad: dict | None, up: str, down: str):
    """(mid, yes ask, yes size, no ask, no size) from ladders, None if one-sided. Pure."""
    if not lad or not lad.get(up) or not lad.get(down):
        return None
    ya, ys = lad[up][0][:2]
    na, ns = lad[down][0][:2]
    return (ya + 1 - na) / 2, ya, ys, na, ns


NAMES = {"fanduel": "FanDuel", "draftkings": "DraftKings", "pinnacle": "Pinnacle", "circa": "Circa", "betonline": "BetOnline", "bookmakereu": "Bookmaker",
         "novig": "Novig", "prophetexchange": "ProphetX", "matchbook": "Matchbook", "betfairexchange": "Betfair", "caesars": "Caesars", "betrivers": "BetRivers",
         "fanduel_owls": "FanDuel (Owls)", "draftkings_owls": "DraftKings (Owls)", "pinnacle_owls": "Pinnacle (Owls)"}
CODE = {"draftkings": "DK", "pinnacle": "PIN", "circa": "CIR", "betonline": "BOL", "bookmakereu": "BKM", "novig": "NOV", "prophetexchange": "PRO", "matchbook": "MAT",
        "betfairexchange": "BFX", "caesars": "CZR", "betrivers": "BR", "fanduel_owls": "FD-O", "draftkings_owls": "DK-O", "pinnacle_owls": "PIN-O"}


def _agreed(x):
    return lambda r: abs(r["g0"]) <= .015 and r["ad"] >= x


def _ahead(x):
    return lambda r: r["g0"] >= .02 and r["ad"] >= x


# (key, text, book or "sharps", test on r). r["g0"] = book minus exchange before, in the move's direction; r["ad"] = size
RULES = [("A", "FanDuel agreed, moved 3+", "fanduel", _agreed(.03)), ("B", "FanDuel 2+ ahead, moved 3+ more", "fanduel", _ahead(.03)),
         ("A5", "FanDuel agreed, moved 5+", "fanduel", _agreed(.05)),
         ("SHARPS", "Two sharp books moved 2+ within 10 min, the first had agreed", "sharps", _agreed(.015)),
         ("SHARPS-B", "Two sharp books moved 2+ within 10 min, the first was already 2+ ahead", "sharps", _ahead(.015))]
for _b in [b for b in NAMES if b != "fanduel"]:
    RULES += [(CODE[_b] + "-A", f"{NAMES[_b]} agreed, moved 3+", _b, _agreed(.03)), (CODE[_b] + "-B", f"{NAMES[_b]} 2+ ahead, moved 3+ more", _b, _ahead(.03))]
    if _b in SHARP + EXCHANGES:           # sharp lines move in smaller steps
        RULES.append((CODE[_b] + "-A2", f"{NAMES[_b]} agreed, moved 2+", _b, _agreed(.02)))
RULES.append(("BACK", "FanDuel only catching up, moved 3+ (control, should lose)", "fanduel", lambda r: r["g0"] <= -.02 and r["ad"] >= .03))
# 2026-12-02 (Michael: "widen it"): the same main rules, judged on moves at other times before the start
# (moves are recorded up to HORIZON_S out). Base rules keep 10 min - 6 h.
for _k in ("A", "FD-O-A", "DK-A", "DK-O-A", "NOV-B", "PIN-A2", "BACK"):
    _r = next(x for x in RULES if x[0] == _k)
    RULES += [(_k + "@LATE", _r[1] + " - 10 to 60 min before the start", _r[2], _r[3], (MIN_TO_START_S, 3600)),
              (_k + "@EARLY", _r[1] + " - 6 to 20 h before the start", _r[2], _r[3], (6 * 3600, HORIZON_S))]
MAIN_RULES = {"A", "B", "FD-O-A", "FD-O-B", "PIN-A", "PIN-B", "CIR-A", "CIR-B", "SHARPS"}


def sharp_pairs(rows: list[dict], window: float = 600.0) -> list[dict]:
    """A sharp book's 2+ pt move after ANOTHER sharp book's 2+ pt move the same way on the same market within
    `window`: the later row, judged against the exchange before the FIRST move. Pure."""
    out, seen = [], {}
    for r in sorted(rows, key=lambda x: x["ts"]):
        if r["book"] not in SHARP or r["kind"] != "step" or abs(r["d"]) < .02:
            continue
        k = (r["ref"], r["side"])
        first = next((x for x in seen.get(k, []) if x["book"] != r["book"] and r["ts"] - x["ts"] <= window), None)
        if first:
            out.append({**r, "book": "sharps", "v0": first["v0"], "k0": first["k0"], "d": first["d"]})
        seen.setdefault(k, []).append(r)
    return out


def bets_for(rows: list[dict], rule, venue: str | None = None, delay: int = 1) -> list[dict]:
    """Paper bets of one rule: first signal per (proposition, side, venue), nearest-50c rung. Pure."""
    key, _, book, test = rule[:4]
    lo, hi = rule[4] if len(rule) > 4 else WINDOW
    cand: dict = {}
    for r in (sharp_pairs(rows) if book == "sharps" else rows):
        if r["book"] != book or r["kind"] != "step" or r["k0"] is None or (venue and r["venue"] != venue):
            continue
        if not 0.05 < r["mid"] < 0.95 or (r["width"] or 9) > 0.04 or not lo <= r["start"] - r["ts"] <= hi:
            continue
        s, ad = r["side"], abs(r["d"])
        if (r["mid"] - r["k0"]) * s >= ad / 3 or not test({"g0": (r["v0"] - r["k0"]) * s, "ad": ad}):
            continue
        mk = json.loads(r["marks"] or "{}").get(str(delay))
        if not mk or mk[1] is None:
            continue                          # no offer left when our order would have landed
        cost = mk[1] + FEE[r["venue"]] * mk[1] * (1 - mk[1])
        close = r["close_mid"] if r["close_mid"] is None else (r["close_mid"] if s > 0 else 1 - r["close_mid"])
        won = None if r["result"] not in ("yes", "no") else (r["result"] == "yes") == (s > 0)
        b = {**r, "cost": cost, "entry": mk[1], "entry_size": mk[2], "close": close, "won": won, "mk": json.loads(r["marks"] or "{}")}
        cand.setdefault((r["venue"], r["event_id"], r["odd_id"], s), []).append(b)
    out = []
    for v in cand.values():
        t0 = min(b["ts"] for b in v)
        out.append(min((b for b in v if b["ts"] - t0 < 5), key=lambda b: abs(b["mid"] - .5)))
    return out


def cluster(pairs: list) -> tuple | None:
    """(mean per $1, low, high) of sum(x)/sum(cost) with ranges over games. pairs = (game, profit, cost). Pure."""
    if not pairs:
        return None
    tot = sum(c for _, _, c in pairs)
    m = sum(x for _, x, _ in pairs) / tot
    g = collections.defaultdict(float)
    for k, x, c in pairs:
        g[k] += x - m * c
    if len(g) < 8:
        return m, None, None
    se = math.sqrt(sum(v * v for v in g.values()) * len(g) / (len(g) - 1)) / tot
    return m, m - 1.96 * se, m + 1.96 * se


def summarize(rows: list[dict]) -> list[dict]:
    out, by = [], collections.defaultdict(list)
    for r in rows:
        by[r["book"]].append(r)
    by["sharps"] = [r for r in rows if r["book"] in SHARP]
    for rule in RULES:
        rows = by[rule[2]]
        for venue in ("kalshi", "polymarket"):
            b = bets_for(rows, rule, venue)
            cl = [x for x in b if x["close"] is not None]
            wn = [x for x in b if x["won"] is not None]

            def after(sec):
                v = [(x["mk"][str(sec)][0] - x["mid"]) * x["side"] for x in b if str(sec) in x["mk"] and x["mk"][str(sec)][0] is not None]
                return sum(v) / len(v) if v else None
            out.append({"rule": rule[0], "text": rule[1], "venue": venue, "main": rule[0] in MAIN_RULES, "n": len(b), "games": len({x["event_id"] for x in b}), "closed": len(cl),
                        "after": {str(s): after(s) for s in (1, 5, 30, 60, 300, 1800)},
                        "beat": sum(x["close"] > x["entry"] for x in cl) / len(cl) if cl else None,
                        "move": sum(x["close"] - (x["mid"] if x["side"] > 0 else 1 - x["mid"]) for x in cl) / len(cl) if cl else None,
                        "clv": cluster([(x["event_id"], x["close"] - x["cost"], x["cost"]) for x in cl]),
                        "result": cluster([(x["event_id"], float(x["won"]) - x["cost"], x["cost"]) for x in wn]), "graded": len(wn),
                        "size": sorted(x["entry_size"] * x["entry"] for x in b)[len(b) // 2] if b else None})
    return out


def owls_props(body: dict, league: str, events: list[dict]) -> list[tuple]:
    """Owls' /props body -> [(event, odd_id of the over, book, line, over, under, stamp)], only props of players and
    stats the SportsGameOdds event also lists (exact name, exactly one player). Pure."""
    from .kalshi_map import player_key
    from .owls_books import PROP_STATS, _am, _imp, find_game
    stats, out = PROP_STATS.get(league) or {}, []
    for g in body.get("data") or []:
        e = None if g.get("isLive") else find_game(g.get("awayTeam"), g.get("homeTeam"), sgo_sharp._ts(g.get("commenceTime")), events)
        if not e:
            continue
        names: dict = {}
        for pid, pl in (e.get("players") or {}).items():
            names.setdefault(player_key(pl.get("name") or f"{pl.get('firstName', '')} {pl.get('lastName', '')}"), []).append(pid)
        for bk in g.get("books") or []:
            if bk.get("key") not in OWLS_PROPS:
                continue
            cand: dict = {}
            for q in bk.get("props") or []:
                stat, o, u = stats.get(q.get("category")), _am(q.get("overPrice")), _am(q.get("underPrice"))
                stamp, pids = sgo_sharp._ts(q.get("lastUpdate") or bk.get("lastUpdate")), names.get(player_key(q.get("playerName") or ""), [])
                if not stat or o is None or u is None or not stamp or q.get("line") is None or q.get("withdrawn") or len(pids) != 1:
                    continue
                cand.setdefault(f"{stat}-{pids[0]}-game-ou-over", []).append((abs(_imp(o) - _imp(u)), float(q["line"]), float(o), float(u), stamp))
            for odd_id, rows in cand.items():
                _, ln, o, u, stamp = min(rows)
                out.append((e, odd_id, bk["key"], ln, float(o), float(u), stamp))
    return out


def race(rows: list, window: float = 900.0) -> dict:
    """Same book, same prop, same new price (line + both odds): which feed showed it to us first? rows =
    (t, src, book, event_id, odd_id, line, o, u). {book: {n, owls_first, sgo_first, median (Owls earlier by), only_owls, only_sgo}}. Pure."""
    by: dict = collections.defaultdict(list)
    for t, src, book, eid, odd, ln, o, u in rows:
        by[(book, eid, odd, ln, o, u)].append((t, src))
    res: dict = {}
    for (book, *_), v in by.items():
        r = res.setdefault(book, {"lead": [], "only_owls": 0, "only_sgo": 0})
        ow, sg = sorted(t for t, x in v if x == "owls"), sorted(t for t, x in v if x == "sgo")
        for t in ow:
            m = [x for x in sg if abs(x - t) <= window]
            if m:
                b = min(m, key=lambda x: abs(x - t))
                sg.remove(b)
                r["lead"].append(b - t)
            else:
                r["only_owls"] += 1
        r["only_sgo"] += len(sg)
    return {b: {"n": len(r["lead"]), "owls_first": sum(x > 1 for x in r["lead"]), "sgo_first": sum(x < -1 for x in r["lead"]),
                "median": sorted(r["lead"])[len(r["lead"]) // 2] if r["lead"] else None, "only_owls": r["only_owls"], "only_sgo": r["only_sgo"]}
            for b, r in res.items()}


# "Several books say the exchange is off" (2026-12-01, Michael). One row per (tag, market, side), the first time it is true in the last 6 h.
GAP_TAGS = [("M1", "4+ books, their middle price says 1%+"), ("M3", "4+ books, their middle price says 3%+"), ("U6", "6+ books and every one says it's +EV"),
            ("S2", "2+ sharp books and every one says 1%+"), ("NOPIN", "Regular books' middle says 1%+ but Pinnacle says no (control)")]


def gap_tags(chance: dict, ask: float, venue: str) -> tuple[list[str], int, int, float | None]:
    """chance = {book: chance of our side} at the exact number. (tags, books, books saying +EV, median EV). Pure."""
    cost = ask + FEE[venue] * ask * (1 - ask)
    ev = {b: p / cost - 1 for b, p in chance.items()}
    if not ev or not 0.03 < ask < 0.97:
        return [], 0, 0, None
    v = sorted(ev.values())
    med, yes = (v[(len(v) - 1) // 2] + v[len(v) // 2]) / 2, sum(x > 0 for x in v)
    if max(v) > .30:                                            # one wild quote: a bad price somewhere, not evidence
        return [], len(v), yes, med
    sh = [ev[b] for b in SHARP if b in ev]
    soft = sorted(x for b, x in ev.items() if b not in SHARP + EXCHANGES)
    t = [k for k, ok in (("M1", len(v) >= 4 and med >= .01), ("M3", len(v) >= 4 and med >= .03), ("U6", len(v) >= 6 and yes == len(v)),
                         ("S2", len(sh) >= 2 and min(sh) >= .01),
                         ("NOPIN", len(soft) >= 3 and soft[len(soft) // 2] >= .01 and ev.get("pinnacle", 1) <= 0)) if ok]
    return t, len(v), yes, med


def gap_summary(rows: list[dict]) -> list[dict]:
    """Per tag and exchange: one bet per (proposition, side), the rung nearest 50c. Pure."""
    out = []
    for tag, text in GAP_TAGS:
        for venue in ("kalshi", "polymarket"):
            best: dict = {}
            for r in rows:
                if r["tag"] == tag and r["venue"] == venue:
                    k = (r["event_id"], r["odd_id"], r["side"])
                    if k not in best or abs(r["mid"] - .5) < abs(best[k]["mid"] - .5):
                        best[k] = r
            b = []
            for r in best.values():
                cost = r["ask"] + FEE[venue] * r["ask"] * (1 - r["ask"])
                cl = None if r["close_mid"] is None else r["close_mid"] if r["side"] > 0 else 1 - r["close_mid"]
                b.append((r, cost, cl, None if r["result"] not in ("yes", "no") else (r["result"] == "yes") == (r["side"] > 0)))
            cl = [x for x in b if x[2] is not None]
            wn = [x for x in b if x[3] is not None]
            out.append({"tag": tag, "text": text, "venue": venue, "n": len(b), "games": len({x[0]["event_id"] for x in b}), "closed": len(cl),
                        "books": sum(x[0]["n"] for x in b) / len(b) if b else None, "ev": sum(x[0]["med"] for x in b) / len(b) if b else None,
                        "beat": sum(x[2] > x[0]["ask"] for x in cl) / len(cl) if cl else None,
                        "move": sum(x[2] - (x[0]["mid"] if x[0]["side"] > 0 else 1 - x[0]["mid"]) for x in cl) / len(cl) if cl else None,
                        "clv": cluster([(x[0]["event_id"], x[2] - x[1], x[1]) for x in cl]),
                        "result": cluster([(x[0]["event_id"], float(x[3]) - x[1], x[1]) for x in wn]), "graded": len(wn)})
    return out


def api(path: str | None = None, days: float = 60) -> dict:
    path = path or DB
    if not os.path.exists(path):
        return {"rules": [], "recent": [], "total": 0}
    c = conn(path)
    rows = [dict(r) for r in c.execute("SELECT * FROM moves WHERE ts > ? ORDER BY ts", (time.time() - days * 86400,))]
    chg = [tuple(r) for r in c.execute("SELECT t,src,book,event_id,odd_id,line,o,u FROM feed_changes WHERE t > ?", (time.time() - min(days, 7) * 86400,))]
    gp = [dict(r) for r in c.execute("SELECT * FROM gaps WHERE ts > ?", (time.time() - days * 86400,))]
    c.close()
    rec = []
    for rule in [x for x in RULES if x[0] in MAIN_RULES]:
        for b in bets_for(rows, rule):
            rec.append({k: b[k] for k in ("ts", "venue", "ref", "league", "game", "label", "line", "start", "book", "d", "v0", "v1", "k0", "mid", "side",
                                          "entry", "entry_size", "cost", "close", "won", "book_age", "since_prev")} | {"rule": rule[0], "marks": b["mk"]})
    try:
        st = json.load(open(os.path.join(os.path.dirname(path) or ".", "move_lab_status.json")))
    except (OSError, ValueError):
        st = None
    return {"rules": summarize(rows), "recent": sorted(rec, key=lambda x: -x["ts"])[:150], "total": len(rows), "race": race(chg), "gaps": gap_summary(gp), "status": st, "now": time.time()}


# ------------------------------------------------------------------ live
class Lab:
    def __init__(self):
        from . import kalshi_live_books, pm_live_books
        self.books_of = {"kalshi": kalshi_live_books.LIVE, "polymarket": pm_live_books.LIVE}
        self.db, self.dblock = conn(), threading.Lock()
        self.events: dict = {}                        # league -> {eventID: event}
        self.by_odd: dict = {}                        # (eid, odd_id) -> [market]
        self.markets: dict = {}                       # ref -> market
        self.state: dict = {}                         # (ref, book) -> BookState
        self.mids: dict = collections.defaultdict(lambda: collections.deque(maxlen=400))
        self.last: dict = {}                          # ref -> (ts, mid) last good pre-game sample
        self.logged: dict = {}
        self.feed: dict = {}                          # (src, book, eid, odd) -> (line, o, u)
        self.feed_t: dict = {}                        # (src, book, eid, odd) -> last time seen at all
        self.due: list = []                           # [t, sec, row id, market, side, book]
        self.marks: dict = {}
        self.lock = threading.Lock()
        self.n = collections.Counter()
        self.err: dict = {}

    def lad(self, m):
        return top(self.books_of[m["venue"]].ladders(m["ref"]), *(("yes", "no") if m["venue"] == "kalshi" else ("long", "short")))

    def poll(self, league):
        sess = requests.Session()
        fmt = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
        while True:
            t0, wait = time.time(), 120.0
            try:
                if sgo_sharp.ON:
                    evs = sgo_sharp._get_all(sess, leagueID=league, startsAfter=fmt(t0 - 600), startsBefore=fmt(t0 + HORIZON_S),
                                             bookmakerID=",".join(BOOKS), includeAltLines="false")
                else:                            # SportsGameOdds dropped (2026-12): the same games and books from Owls
                    from . import owls_feed
                    evs = [e for e in owls_feed.fetch_league(league, t0) if (sgo_sharp._ts((e.get("status") or {}).get("startsAt")) or 0) < t0 + HORIZON_S]
                now = time.time()
                evs = [e for e in evs if not (e.get("status") or {}).get("started") and not (e.get("status") or {}).get("cancelled")
                       and (sgo_sharp._ts((e.get("status") or {}).get("startsAt")) or 0) > now]
                self.events[league] = {e["eventID"]: e for e in evs}
                for e in evs:
                    self.scan(e, now)
                if evs:
                    near = min(sgo_sharp._ts(e["status"]["startsAt"]) for e in evs) - now
                    wait = 4.0 if near < 6 * 3600 else 10.0
                self.n["polls"] += 1
                self.err.pop(league, None)
            except Exception as ex:  # noqa: BLE001
                self.err[league] = str(ex)[:160]
                log.warning("%s: %s", league, str(ex)[:160])
                wait = 20.0
            time.sleep(max(0.5, wait - (time.time() - t0)))

    def scan(self, e, now):
        odds = e.get("odds") or {}
        st = sgo_sharp._ts(e["status"]["startsAt"])
        for odd_id, entry in odds.items():
            ms = self.by_odd.get((e["eventID"], odd_id), ())
            opp = odds.get(entry.get("opposingOddID") or "")
            if not ms or not opp:
                continue
            if odd_id.endswith("-ou-over") and entry.get("playerID") and sgo_sharp.ON:    # the feed race needs both feeds
                for b in OWLS_PROPS:
                    x, y = (entry.get("byBookmaker") or {}).get(b), (opp.get("byBookmaker") or {}).get(b)
                    try:
                        if x and y and x["available"] and y["available"]:
                            self.note("sgo", b, e["eventID"], odd_id, (float(x["overUnder"]), float(x["odds"]), float(y["odds"])),
                                      sgo_sharp._ts(x.get("lastUpdatedAt")), st, now)
                    except (KeyError, TypeError, ValueError):
                        pass
            for m in ms:
                m["start"] = st
                for b in BOOKS:
                    r = book_p(entry, opp, b, odd_id, m["line"], m["model"])
                    if not r or now - r[2] > 600:
                        continue
                    s = self.state.setdefault((m["ref"], b), BookState())
                    mv = s.add(*r, now)
                    if mv:
                        self.move(m, b, r, mv, now)

    def note(self, src, book, eid, odd_id, val, stamp, start, now):
        """One feed's price for one prop; a CHANGE (not a first sight or a return after a gap) is stored for race()."""
        k = (src, book, eid, odd_id)
        old, t = self.feed.get(k), self.feed_t.get(k, 0)
        self.feed[k], self.feed_t[k] = val, now
        if old is None or old == val or now - t > 300:
            return
        with self.dblock:
            self.db.execute("INSERT OR IGNORE INTO feed_changes VALUES (?,?,?,?,?,?,?,?,?,?)", (now, src, book, eid, odd_id, *val, stamp, start))
            self.db.commit()
        self.n[f"change_{src}_{book}"] += 1

    def poll_owls(self, league):
        from . import owls_client
        from .owls_books import PROPS, PROP_STATS
        if league not in PROPS or league not in PROP_STATS:
            return
        while True:
            t0, wait = time.time(), 60.0
            try:
                evs = list(self.events.get(league, {}).values())
                if evs:
                    busy = sum(bool(v) for v in self.events.values())
                    wait = max(OWLS_GAP_S, 60 * busy / max(1.0, 0.4 * owls_client.allowed_per_minute()))
                    b = owls_client.get(f"/api/v1/{PROPS[league]}/props", cache_s=max(2.0, wait - 2), low=True, books=",".join(OWLS_PROPS))
                    now = time.time()
                    for e, odd_id, book, ln, o, u, stamp in owls_props(b, league, evs):
                        ms = self.by_odd.get((e["eventID"], odd_id))
                        if not ms or now - stamp > 300:
                            continue
                        st = sgo_sharp._ts(e["status"]["startsAt"])
                        if st <= now:
                            continue
                        self.note("owls", book, e["eventID"], odd_id, (ln, o, u), stamp, st, now)
                        iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(stamp)) + f".{int(stamp % 1 * 1000):03d}Z"
                        mk = lambda x: {"byBookmaker": {book: {"odds": x, "available": True, "lastUpdatedAt": iso, "overUnder": ln}}}  # noqa: E731,B023
                        for m in ms:
                            r = book_p(mk(o), mk(u), book, odd_id, m["line"], m["model"])
                            if r:
                                mv = self.state.setdefault((m["ref"], book + "_owls"), BookState()).add(*r, now)
                                if mv:
                                    self.move(m, book + "_owls", r, mv, now)
                    self.n["owls_polls"] += 1
                self.err.pop("owls " + league, None)
            except Exception as ex:  # noqa: BLE001
                self.err["owls " + league] = str(ex)[:160]
                wait = 30.0
            time.sleep(max(0.5, wait - (time.time() - t0)))

    def move(self, m, b, r, mv, now):
        self.n["moves"] += 1
        s = 1 if mv["d"] > 0 else -1
        if m["start"] - now < MIN_TO_START_S or now - self.logged.get((m["ref"], b, s), 0) < REPEAT_S:
            return
        q = self.lad(m)
        if q is None:
            self.n["no_book"] += 1
            return
        mid, ya, ys, na, ns = q
        if ya + na - 1 > MAX_WIDTH or not 0.03 < mid < 0.97:
            return
        self.logged[(m["ref"], b, s)] = now
        ser = list(self.mids[m["ref"]])
        oth = {o: [round(x.v, 4), round(now - x.upd)] for o in BOOKS + tuple(x + "_owls" for x in OWLS_PROPS) if o != b and (x := self.state.get((m["ref"], o))) and x.v is not None}
        with self.dblock:
            cur = self.db.execute(
                "INSERT INTO moves (ts,venue,ref,event_id,league,game,label,odd_id,line,start,book,kind,d,v0,v1,moved_line,book_age,since_prev,side,"
                "k0,k60,k300,mid,ask,size,width,others,marks) VALUES (" + ",".join("?" * 28) + ")",
                (now, m["venue"], m["ref"], m["eid"], m["league"], m["game"], m["label"], m["odd_id"], m["line"], m["start"], b, mv["kind"], mv["d"], mv["v0"],
                 r[0], int(mv["moved_line"]), now - r[2], r[2] - mv["upd0"], s, mid_at(ser, mv["upd0"]), mid_at(ser, now - 60), mid_at(ser, now - 300),
                 mid, ya if s > 0 else na, ys if s > 0 else ns, ya + na - 1, json.dumps(oth), "{}"))
            self.db.commit()
            rid = cur.lastrowid
        self.n["logged"] += 1
        with self.lock:
            self.marks[rid] = {}
            self.due += [(now + sec, sec, rid, m, s, b) for sec in MARKS]

    def mark_loop(self):
        while True:
            now = time.time()
            with self.lock:
                ready = [d for d in self.due if d[0] <= now]
                self.due = [d for d in self.due if d[0] > now]
            for t, sec, rid, m, s, b in ready:
                if now - t > max(2, sec * .25) or now >= m["start"]:
                    continue                                     # late (Mac slept) or started: never back-filled
                q = self.lad(m)
                st = self.state.get((m["ref"], b))
                self.marks[rid][str(sec)] = [round(q[0], 4), q[1] if s > 0 else q[3], q[2] if s > 0 else q[4],
                                             round(st.v, 4) if st and st.v is not None else None] if q else [None, None, None, None]
                with self.dblock:
                    self.db.execute("UPDATE moves SET marks=? WHERE id=?", (json.dumps(self.marks[rid]), rid))
                    self.db.commit()
                if sec == MARKS[-1]:
                    self.marks.pop(rid, None)
            time.sleep(0.2)

    def sample_loop(self):
        while True:
            t0 = time.time()
            for ref, m in list(self.markets.items()):
                if m["start"] <= t0:
                    continue
                q = self.lad(m)
                if q is None or q[1] + q[3] - 1 > 0.10:
                    continue
                self.last[ref] = (t0, q[0])
                d = self.mids[ref]
                if not d or d[-1][1] != q[0]:
                    d.append((t0, q[0]))
            self.n["sample_ms"] = round(1000 * (time.time() - t0))
            time.sleep(max(1.0, 3 - (time.time() - t0)))

    def gap_loop(self):
        have = {(r[0], r[1], r[2]) for r in self.db.execute("SELECT tag, ref, side FROM gaps")}
        while True:
            t0 = time.time()
            try:
                new = []
                for ref, m in list(self.markets.items()):
                    if not MIN_TO_START_S <= m["start"] - t0 <= 6 * 3600:
                        continue
                    ch = {}
                    for b in BOOKS:
                        st = self.state.get((ref, b))
                        if st and st.v is not None and t0 - st.seen < 120 and t0 - st.upd < 900 and (st.ln is None or abs(st.ln - m["line"]) < 1e-9):
                            ch[b] = st.v
                    if len(ch) < 2:
                        continue
                    q = self.lad(m)
                    if q is None or q[1] + q[3] - 1 > .04 or not .05 < q[0] < .95:
                        continue
                    for s in (1, -1):
                        ask, size = (q[1], q[2]) if s > 0 else (q[3], q[4])
                        tags, n, yes, med = gap_tags({b: p if s > 0 else 1 - p for b, p in ch.items()}, ask, m["venue"])
                        for tag in tags:
                            if (tag, ref, s) not in have:
                                have.add((tag, ref, s))
                                new.append((t0, tag, m["venue"], ref, m["eid"], m["league"], m["game"], m["label"], m["odd_id"], m["line"], m["start"], s,
                                            q[0], ask, size, q[1] + q[3] - 1, n, yes, med, json.dumps({b: round(p, 4) for b, p in ch.items()})))
                if new:
                    with self.dblock:
                        self.db.executemany("INSERT OR IGNORE INTO gaps (ts,tag,venue,ref,event_id,league,game,label,odd_id,line,start,side,mid,ask,size,width,"
                                            "n,n_yes,med,books) VALUES (" + ",".join("?" * 20) + ")", new)
                        self.db.commit()
                    self.n["gaps"] += len(new)
            except Exception:  # noqa: BLE001
                log.exception("gaps")
            time.sleep(max(5, 30 - (time.time() - t0)))

    def map_loop(self):
        from . import kalshi_map, pm_map
        while True:
            try:
                evs = [e for d in list(self.events.values()) for e in d.values()]
                qs = kalshi_map.KMAP.quotes(evs, wait=True) if evs else []
                try:
                    qs = qs + (pm_map.PM.quotes(evs) if evs else [])
                except Exception:  # noqa: BLE001
                    log.exception("polymarket map")
                by_id = {e["eventID"]: e for e in evs}
                mk, odd = {}, collections.defaultdict(list)
                for q in qs:
                    e = by_id.get(q["event_id"])
                    o = q["odd_id"]
                    if not e or q["side"] not in ("yes", "long") or "-yn-" in o or o not in (e.get("odds") or {}) or q["ref"] in mk:
                        continue
                    if q["venue"] == "kalshi_bot" and "-away-" in o and "-ml-" in o:
                        continue                                  # the home ticker is the same bet
                    parts = o.split("-")
                    pid = "-".join(parts[1:-3])
                    pl = (e.get("players") or {}).get(pid)
                    t = e["teams"]
                    who = pl.get("name") or pid if pl else {"home": t["home"]["names"]["long"], "away": t["away"]["names"]["long"]}.get(pid, "Game")
                    mk[q["ref"]] = m = {
                        "venue": "kalshi" if q["venue"] == "kalshi_bot" else "polymarket", "ref": q["ref"], "eid": q["event_id"], "odd_id": o, "line": q["line"],
                        "league": e["leagueID"], "start": sgo_sharp._ts(e["status"]["startsAt"]), "model": SHIFT.get(e["leagueID"], {}).get(parts[0]) if pl else None,
                        "game": f'{t["away"]["names"]["long"]} @ {t["home"]["names"]["long"]}',
                        "label": f"{who} {parts[0] if pl or parts[0] != 'points' else ''} {parts[-2]} {parts[-3] if parts[-3] != 'game' else ''}".replace("  ", " ").strip()}
                    odd[(m["eid"], o)].append(m)
                self.markets, self.by_odd = mk, dict(odd)
                # stream only what a book prices, plus the neighbouring rungs (Polymarket's stream is capped)
                priced = {r for r, _ in list(self.state)}
                near = collections.defaultdict(list)
                for r in priced & set(mk):
                    near[(mk[r]["eid"], mk[r]["odd_id"])].append(mk[r]["line"])
                for v, lb in self.books_of.items():
                    lb.want({r for r, m in mk.items() if m["venue"] == v and any(
                        a is None or abs(a - m["line"]) <= 1.5 for a in near.get((m["eid"], m["odd_id"]), ()))})
            except Exception as ex:  # noqa: BLE001
                self.err["map"] = str(ex)[:160]
                log.exception("map")
            time.sleep(60 if self.books_of['kalshi'].cur else 10)

    def close_loop(self):
        while True:
            try:
                now = time.time()
                with self.dblock:
                    for tab in ("moves", "gaps"):
                        rows = self.db.execute(f"SELECT id, ref, start FROM {tab} WHERE close_done=0 AND start<=?", (now,)).fetchall()
                        for r in rows:
                            t, mid = self.last.get(r["ref"], (0, None))
                            ok = mid is not None and t <= r["start"] and r["start"] - t <= CLOSE_MAX_AGE_S
                            self.db.execute(f"UPDATE {tab} SET close_mid=?, close_done=1 WHERE id=?", (mid if ok else None, r["id"]))
                    self.db.commit()
            except Exception:  # noqa: BLE001
                log.exception("close")
            time.sleep(20)

    def settle_loop(self):
        from . import config
        while True:
            try:
                with self.dblock:
                    refs = [r[0] for r in self.db.execute("SELECT ref FROM moves WHERE venue='kalshi' AND result IS NULL AND start<? AND start>? UNION "
                                                          "SELECT ref FROM gaps WHERE venue='kalshi' AND result IS NULL AND start<? AND start>?",
                                                          (time.time() - 2 * 3600, time.time() - 10 * 86400) * 2)]
                for i in range(0, len(refs), 50):
                    r = requests.get(f"{config.KALSHI_API_BASE}/markets", params={"tickers": ",".join(refs[i:i + 50]), "limit": 100}, timeout=20)
                    r.raise_for_status()
                    for m in r.json().get("markets") or []:
                        if m.get("result") in ("yes", "no"):
                            with self.dblock:
                                self.db.execute("UPDATE moves SET result=? WHERE ref=?", (m["result"], m["ticker"]))
                                self.db.execute("UPDATE gaps SET result=? WHERE ref=?", (m["result"], m["ticker"]))
                                self.db.commit()
                    time.sleep(1)
            except Exception as ex:  # noqa: BLE001
                log.warning("settle: %s", str(ex)[:160])
            try:
                settle_polymarket(self.db, self.dblock)
            except Exception as ex:  # noqa: BLE001
                log.warning("settle polymarket: %s", str(ex)[:160])
            time.sleep(1200)

    def run(self):
        for f, *a in [(self.poll, lg) for lg in LEAGUES] + [(self.poll_owls, lg) for lg in LEAGUES] + [(self.map_loop,), (self.sample_loop,), (self.mark_loop,), (self.gap_loop,), (self.close_loop,), (self.settle_loop,)]:
            threading.Thread(target=f, args=a, daemon=True, name=f"{f.__name__}{''.join(a)}").start()
        while True:
            time.sleep(30)
            st = {"ts": time.time(), "games": {k: len(v) for k, v in self.events.items()}, "markets": collections.Counter(m["venue"] for m in self.markets.values()),
                  "priced": len(self.state), "counts": dict(self.n), "errors": self.err, "books": {v: b.status() for v, b in self.books_of.items()}}
            with open("data/move_lab_status.json", "w") as f:
                json.dump(st, f)
            log.info("%s", json.dumps(st))


def pm_result(market: dict) -> str | None:
    """A resolved Polymarket US market -> 'yes' (long side won) / 'no' / None (not resolved, or not 0/1). Pure."""
    if market.get("status") != "MARKET_STATUS_RESOLVED":
        return None
    try:
        long_price = float(json.loads(market.get("outcomePrices") or "[]")[0])
    except (ValueError, IndexError, TypeError):
        return None
    return "yes" if long_price == 1 else "no" if long_price == 0 else None


def settle_polymarket(db, lock, now: float | None = None, fetch=None) -> int:
    """Grade Polymarket moves/gaps (2026-12-02, Michael: "lets start observing polymarket too") from the market's own
    resolution. 'yes' = the long side won (move_lab prices long as its yes side)."""
    now = time.time() if now is None else now
    if fetch is None:
        from polymarket_us import PolymarketUS
        cl = PolymarketUS()
        fetch = lambda ref: cl.markets.retrieve_by_slug(ref)["market"]  # noqa: E731
    with lock:
        refs = [r[0] for r in db.execute("SELECT ref FROM moves WHERE venue='polymarket' AND result IS NULL AND start<? AND start>? UNION "
                                         "SELECT ref FROM gaps WHERE venue='polymarket' AND result IS NULL AND start<? AND start>?",
                                         (now - 3 * 3600, now - 10 * 86400) * 2)]
    n = 0
    for ref in refs:
        try:
            res = pm_result(fetch(ref))
        except Exception:  # noqa: BLE001
            continue
        if res:
            with lock:
                db.execute("UPDATE moves SET result=? WHERE ref=?", (res, ref))
                db.execute("UPDATE gaps SET result=? WHERE ref=?", (res, ref))
                db.commit()
            n += 1
        time.sleep(0.25)
    return n


def report():
    a = api()
    print(a["total"], "moves recorded")
    for b, r in (a.get("race") or {}).items():
        print(f"race {b}: {r}")
    pct = lambda t: "-" if not t else f"{100*t[0]:+.1f}%" + (f" ({100*t[1]:+.1f}..{100*t[2]:+.1f})" if t[1] is not None else "")  # noqa: E731
    c = lambda x: "  -  " if x is None else f"{100*x:+.2f}c"  # noqa: E731
    for r in a["rules"]:
        if r["n"]:
            print(f"{r['rule']:7s} {r['venue']:10s} n={r['n']:4d} games={r['games']:3d} | after 1s {c(r['after']['1'])} 30s {c(r['after']['30'])} 5m {c(r['after']['300'])} "
                  f"| to close {c(r['move'])} own CLV {pct(r['clv'])} | result {pct(r['result'])} n={r['graded']}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if "--report" in sys.argv:
        report()
    else:
        Lab().run()
