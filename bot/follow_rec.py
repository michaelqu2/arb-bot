"""Does a pick'em app follow when an exchange moves first? (2026-12-13, Michael: "lets say kalshi/other exchange
books/sharpbook and underdog agrees. then kalshi moves and underdog hasn't. usually underdog tends to follow up no?",
then "add the recording ... maybe we can increase the opportunity for sleeper").

Watches every full board scan. A "move" is recorded when, for one app line (Underdog / Sleeper / Pick6):
  - at the previous scan (<= 3 min ago) the exchanges and the sportsbooks agreed at the app's number (within 2 pts),
  - now the exchanges' chance at that number moved 3+ pts,
  - and the app still has the SAME line and the same payout on the side the move favours.
Then it notes, for that side at the ORIGINAL number: the app's line and payout, the exchanges' and the sportsbooks'
chance at +15 s / 1 / 5 / 15 / 60 min, the sportsbooks' last chance before the start (kickoff), and the result.

Exchange prices only refresh with a full scan (~1 min), so a move is seen up to a scan late, and the follow-up
marks are taken at the first board update after each time. Detection only - nothing is placed.
`python -m bot.follow_rec` = report.
"""
from __future__ import annotations

import json
import logging
import threading
import time

from . import bet_test as bt
from . import pick_test as pt

log = logging.getLogger("arb_bot.follow_rec")
APPS = ("underdog_std", "underdog", "sleeper", "pick6")
MOVE = 0.03            # exchanges' chance moved this much since the last scan
AGREE = 0.02           # ... and before it, exchanges and sportsbooks were this close
PREV_MAX_AGE_S = 180
COOLDOWN_S = 1800      # one record per line+side per 30 min
MARKS = (15, 60, 300, 900, 3600)
CLOSE_MAX_AGE_S = 900

SCHEMA = """
CREATE TABLE IF NOT EXISTS follows (id INTEGER PRIMARY KEY, ts REAL, app TEXT, event_id TEXT, odd_id TEXT, league TEXT, game TEXT,
 player TEXT, stat TEXT, start REAL, line REAL, side TEXT, mult REAL, be REAL, exch_before REAL, exch_after REAL, books_before REAL,
 books_after REAL, n_exch INTEGER, n_books INTEGER, prev_ts REAL, marks TEXT DEFAULT '{}', close_p REAL, close_ts REAL, close_line REAL,
 close_mult REAL, close_done INTEGER DEFAULT 0, result TEXT, actual REAL);
CREATE INDEX IF NOT EXISTS follows_open ON follows(close_done, start);
"""
_schema: set = set()


def conn():
    c = bt.conn()
    if bt.DB not in _schema:
        c.executescript(SCHEMA)
        c.commit()
        _schema.add(bt.DB)
    return c


def split(r: dict) -> tuple[float | None, float | None, int, int]:
    """The exchanges' and the sportsbooks' over chance at the app's number (mean of each), and how many of each. Pure."""
    at = r.get("best_books") or {}
    ex = [p for k, p in at.items() if k in pt.EXCH and p is not None]
    bk = [p for k, p in at.items() if k not in pt.EXCH and p is not None]
    return pt.mean(ex), pt.mean(bk), len(ex), len(bk)


def at_line(r: dict, line: float) -> tuple[float | None, float | None]:
    """Exchanges' / sportsbooks' over chance at `line` (the app's current number, else the books still quoting it). Pure."""
    if r.get("line") == line:
        ex, bk, _, _ = split(r)
        return ex, bk
    q = r.get("quotes") or {}
    ex = [p for k, (ln, p) in q.items() if ln == line and k in pt.EXCH]
    bk = [p for k, (ln, p) in q.items() if ln == line and k not in pt.EXCH]
    return pt.mean(ex), pt.mean(bk)


def detect(prev: dict, r: dict, now: float) -> dict | None:
    """A move record for this row, or None. prev = the same line's snapshot from the last full scan. Pure."""
    if not prev or now - prev["ts"] > PREV_MAX_AGE_S or r.get("line") != prev["line"] or r["start_ts"] - now < 60:
        return None
    ex, bk, nx, nb = split(r)
    if None in (ex, bk, prev["ex"], prev["bk"]) or abs(prev["ex"] - prev["bk"]) > AGREE:
        return None
    d = ex - prev["ex"]
    if abs(d) < MOVE:
        return None
    side = "over" if d > 0 else "under"
    m = r.get("mult_" + side)
    if not r.get("has_" + side) or m is None or prev.get("mult_" + side) is None or abs(m - prev["mult_" + side]) > 1e-6:
        return None
    f = (lambda p: p) if side == "over" else (lambda p: 1 - p)
    return {"ts": now, "app": r["book"], "event_id": r["event_id"], "odd_id": r["odd_id"], "league": r.get("league"),
            "game": r.get("event"), "player": r.get("player"), "stat": r.get("stat"), "start": r["start_ts"], "line": r["line"],
            "side": side, "mult": m, "be": pt.breakeven(r["book"]), "exch_before": f(prev["ex"]), "exch_after": f(ex),
            "books_before": f(prev["bk"]), "books_after": f(bk), "n_exch": nx, "n_books": nb, "prev_ts": prev["ts"]}


COLS = ("ts app event_id odd_id league game player stat start line side mult be exch_before exch_after books_before books_after "
        "n_exch n_books prev_ts").split()


class FollowRec:
    def __init__(self):
        self.snap: dict = {}         # key -> last full-scan snapshot
        self.recent: dict = {}       # (key, side) -> ts of the last record
        self.open: dict | None = None
        self.lock = threading.Lock()
        self.last_settle = 0.0
        self.last = {"ts": 0.0, "moves": 0, "open": 0}

    def step(self, rows: list[dict], now: float, apps: set | None = None) -> int:
        """rows = current board rows. apps None = a full scan (fresh exchange prices): look for moves. Every call
        also takes the follow-up marks for open records of the apps it covers."""
        cur = {f"{r['event_id']}|{r['odd_id']}|{r['book']}": r for r in rows
               if r.get("book") in APPS and (apps is None or r.get("book") in apps) and r.get("event_id") and r.get("start_ts")}
        new = []
        with self.lock:
            if apps is None:
                for k, r in cur.items():
                    rec = detect(self.snap.get(k), r, now)
                    if rec and now - self.recent.get((k, rec["side"]), 0) >= COOLDOWN_S:
                        self.recent[(k, rec["side"])] = now
                        new.append(rec)
                    ex, bk, _, _ = split(r)
                    self.snap[k] = {"ts": now, "line": r.get("line"), "ex": ex, "bk": bk,
                                    "mult_over": r.get("mult_over"), "mult_under": r.get("mult_under")}
                self.snap = {k: v for k, v in self.snap.items() if now - v["ts"] < 3600}
                self.recent = {k: t for k, t in self.recent.items() if now - t < COOLDOWN_S}
            with bt._lock:
                c = conn()
                if self.open is None:
                    self.open = {x["id"]: {**dict(x), "marks": json.loads(x["marks"] or "{}")} for x in c.execute(
                        "SELECT id, ts, app, event_id, odd_id, line, side, start, marks FROM follows WHERE close_done=0")}
                for rec in new:
                    cu = c.execute(f"INSERT INTO follows ({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})", [rec[x] for x in COLS])
                    self.open[cu.lastrowid] = {"id": cu.lastrowid, "marks": {}, **{x: rec[x] for x in ("ts", "app", "event_id", "odd_id", "line", "side", "start")}}
                for i, o in list(self.open.items()):
                    if apps is not None and o["app"] not in apps:
                        continue
                    if now >= o["start"]:
                        row = c.execute("SELECT close_ts FROM follows WHERE id=?", (i,)).fetchone()
                        ok = row and row["close_ts"] and o["start"] - row["close_ts"] <= CLOSE_MAX_AGE_S
                        c.execute("UPDATE follows SET close_done=1" + ("" if ok else ", close_p=NULL") + " WHERE id=?", (i,))
                        del self.open[i]
                        continue
                    r = cur.get(f"{o['event_id']}|{o['odd_id']}|{o['app']}")
                    if not r:
                        continue
                    f = (lambda p: p) if o["side"] == "over" else (lambda p: 1 - p)  # noqa: E731,B023
                    ex, bk = at_line(r, o["line"])
                    m = r.get("mult_" + o["side"]) if r.get("has_" + o["side"]) else None
                    age = now - o["ts"]
                    due = [s for s in MARKS if str(s) not in o["marks"] and s <= age <= s * 3 + 120]
                    if due:
                        snap = {"line": r.get("line"), "mult": m, "exch": None if ex is None else f(ex), "books": None if bk is None else f(bk)}
                        for s in due:
                            o["marks"][str(s)] = snap
                        c.execute("UPDATE follows SET marks=? WHERE id=?", (json.dumps(o["marks"]), i))
                    if bk is not None:
                        c.execute("UPDATE follows SET close_p=?, close_ts=?, close_line=?, close_mult=? WHERE id=?",
                                  (f(bk), now, r.get("line"), m, i))
                c.commit()
            self.last = {"ts": now, "moves": self.last["moves"] + len(new), "open": len(self.open)}
        if new:
            log.info("follow recorder: %d new exchange move(s): %s", len(new),
                     "; ".join(f"{x['app']} {x['player']} {x['side']} {x['line']:g} {x['stat']} exch {100 * x['exch_before']:.0f}->{100 * x['exch_after']:.0f}%" for x in new[:3]))
        if now - self.last_settle > 900:
            self.last_settle = now
            threading.Thread(target=self._settle, daemon=True).start()
        return len(new)

    @staticmethod
    def _settle():
        try:
            settle()
        except Exception:  # noqa: BLE001
            log.exception("follow recorder settle")


def settle(now: float | None = None, fetch=None) -> int:
    """Grade finished records from the final stats (same source as the pick test)."""
    from . import screener_sim as ss
    now = time.time() if now is None else now
    with bt._lock:
        rows = [dict(r) for r in conn().execute("SELECT id, event_id, odd_id, line, side, start FROM follows WHERE result IS NULL AND start<?", (now - 2.5 * 3600,))]
    ids = sorted({r["event_id"] for r in rows})
    ev: dict = {}
    for i in range(0, len(ids), 25):
        for e in (fetch or ss.fetch_results)(ids[i:i + 25]):
            ev[e.get("eventID")] = e
    out = []
    for r in rows:
        e = ev.get(r["event_id"])
        s = ((e or {}).get("odds") or {}).get(r["odd_id"], {}).get("score")
        if s is not None:
            s = float(s)
            out.append(("push" if s == r["line"] else "win" if (s > r["line"]) == (r["side"] == "over") else "loss", s, r["id"]))
        elif e and now - r["start"] > 8 * 3600 and any("_1_" in k and (v or {}).get("score") is not None for k, v in e["odds"].items()):
            out.append(("void", None, r["id"]))
        elif now - r["start"] > 4 * 86400:
            out.append(("unresolvable", None, r["id"]))
    with bt._lock:
        c = conn()
        c.executemany("UPDATE follows SET result=?, actual=?, close_done=1 WHERE id=?", out)
        c.commit()
    return len(out)


R = FollowRec()


def followed(rec: dict, mark: dict) -> str | None:
    """Did the app move against the side by this mark? 'line' / 'payout' / 'no', or None if not seen. Pure."""
    if not mark or mark.get("line") is None:
        return None
    if mark["line"] != rec["line"]:
        return "line" if (mark["line"] > rec["line"]) == (rec["side"] == "over") else "no"
    if mark.get("mult") is None:
        return "line"                                 # the side was taken off the board
    return "payout" if mark["mult"] < rec["mult"] - 1e-6 else "no"


def report_data(db: str | None = None) -> dict:
    with bt._lock:
        c = conn()
        rows = [dict(r) for r in c.execute("SELECT * FROM follows ORDER BY ts")]
    out: dict = {"n": len(rows), "apps": {}}
    for app in APPS:
        rs = [r for r in rows if r["app"] == app]
        if not rs:
            continue
        for r in rs:
            r["marks"] = json.loads(r["marks"] or "{}")
        fol = {}
        for s in MARKS:
            seen = [followed(r, r["marks"].get(str(s))) for r in rs]
            seen = [x for x in seen if x is not None]
            fol[s] = {"seen": len(seen), "line": seen.count("line"), "payout": seen.count("payout")}
        cl = [r for r in rs if r["close_done"] and r["close_p"] is not None]
        mv = [(r["close_p"] - r["books_before"]) / (r["exch_after"] - r["books_before"]) for r in cl if abs(r["exch_after"] - r["books_before"]) > 1e-9]
        gr = [r for r in rs if r["result"] in ("win", "loss")]
        out["apps"][app] = {
            "n": len(rs), "games": len({r["event_id"] for r in rs}), "follow": fol,
            "edge_at_move": pt.mean(r["exch_after"] * r["mult"] / r["be"] - 1 for r in rs),
            "kickoff": {"n": len(cl), "edge": pt.mean(r["close_p"] * r["mult"] / r["be"] - 1 for r in cl),
                        "books_moved": {"away": sum(x < -.1 for x in mv), "none": sum(-.1 <= x < .25 for x in mv),
                                        "part": sum(.25 <= x < .75 for x in mv), "all": sum(x >= .75 for x in mv)}},
            "result": {"n": len(gr), "won": sum(r["result"] == "win" for r in gr),
                       "per_dollar": pt.mean((r["mult"] / r["be"] if r["result"] == "win" else 0) - 1 for r in gr)}}
    return out


def report() -> None:
    d = report_data()
    print(f"Exchange-moves-first recorder: {d['n']} moves recorded")
    for app, a in d["apps"].items():
        em = "n/a" if a["edge_at_move"] is None else f"{100 * a['edge_at_move']:+.1f}%"
        print(f"\n{pt.APPS.get(app, app)}: {a['n']} moves in {a['games']} games, edge right after the move {em}")
        for s, f in a["follow"].items():
            if f["seen"]:
                print(f"  after {s // 60 or s}{'m' if s >= 60 else 's'}: app moved its line {f['line']}/{f['seen']}, cut the payout {f['payout']}/{f['seen']}")
        k = a["kickoff"]
        if k["n"]:
            b = k["books_moved"]
            print(f"  kickoff ({k['n']}): edge {100 * k['edge']:+.1f}% · sportsbooks moved toward the exchange: all the way {b['all']}, "
                  f"part {b['part']}, not {b['none']}, away {b['away']}")
        r = a["result"]
        if r["n"]:
            print(f"  graded {r['n']}: won {r['won']}, {100 * r['per_dollar']:+.1f}% per $1")


if __name__ == "__main__":
    report()
