"""Pick'em test + "ready to place" (2026-12-01, Michael: "i want to focus lot more pick'em to make sure they can be
placed in use soon"). PAPER ONLY.

Every pick on Underdog / Sleeper / Pick6 (real payouts) and PrizePicks (standard payout, only near-even lines) that any
pricing method calls +EV is saved the moment it happens (and again when its class changes), with every book's number
and chance. Afterwards: was the same line and payout still on the app 10 s / 1 min / 5 min later (could you have
placed it), the app's own last line and payout before the start, the books' closing chance, and the result.

edge = chance x the pick's payout multiplier / break-even - 1, break-even = the app's best entry size.
STRATEGIES are fixed here and applied when reading; ranges count games. `ready()` = picks that pass every
reliability check right now, put into 2-pick entries.
"""
from __future__ import annotations

import collections
import json
import logging
import threading
import time

from . import bet_test as bt
from . import ev_screener as es

log = logging.getLogger("arb_bot.pick_test")
APPS = {"underdog_std": "Underdog entry (2+ picks)", "underdog": "Underdog single pick", "sleeper": "Sleeper", "pick6": "DraftKings Pick6", "prizepicks": "PrizePicks"}
REAL = {"underdog_board", "underdog_std_board", "sleeper_board", "pick6_board"}
EXCH = ("novig", "prophetexchange", "kalshi_bot", "polymarket_bot", "cdna", "matchbook", "sporttrade")
MAX_EDGE = 0.15
UNKNOWN_MAX_FAIR = 0.55
LEAD_S = 300
CLOSE_MAX_AGE_S = 900
FOLLOW = (10, 60, 300)

SCHEMA = """
CREATE TABLE IF NOT EXISTS picks (id INTEGER PRIMARY KEY, run INTEGER, ts REAL, app TEXT, bkey TEXT, cls TEXT, event_id TEXT, league TEXT, game TEXT, start REAL,
 player TEXT, stat TEXT, odd_id TEXT, line REAL, side TEXT, mult REAL, be REAL, p_best REAL, p_sharp REAL, p_books REAL, p_exch REAL, p_moved REAL, n_best INTEGER,
 n_sharp INTEGER, n_moved INTEGER, n_agree INTEGER, n_fresh INTEGER, spread REAL, edge REAL, held REAL, flags INTEGER, detail TEXT, marks TEXT DEFAULT '{}',
 close_p REAL, close_ts REAL, app_line REAL, app_mult REAL, close_done INTEGER DEFAULT 0, result TEXT, actual REAL, UNIQUE(run, bkey, cls));
CREATE INDEX IF NOT EXISTS picks_open ON picks(close_done, start);
"""
# 2026-12-14 (Michael: "how to account for the ones without kickoff price"): about half the graded picks had no kickoff
# price because the books had left the pick's number - and the line had nearly always moved the pick's way. These
# columns keep them: the books' chance at their NEW numbers converted back to the pick's number (close_est, from
# close_est_n books) and the books' median number at kickoff (close_mline).
_ADD = (("close_est", "REAL"), ("close_est_n", "INTEGER"), ("close_mline", "REAL"))
_ready_schema: set = set()


def conn():
    c = bt.conn()
    if bt.DB not in _ready_schema:
        c.executescript(SCHEMA)
        have = {r[1] for r in c.execute("PRAGMA table_info(picks)")}
        for col, typ in _ADD:
            if col not in have:
                c.execute(f"ALTER TABLE picks ADD COLUMN {col} {typ}")
        c.commit()
        _ready_schema.add(bt.DB)
    return c


# entry used per app: (picks, payout). Underdog 2 picks = 3.5x: confirmed by 78 of Michael's own entries. Sleeper: payouts multiply
# (1.78 = the standard pick). Pick6: 3 picks pay at least 6x (DraftKings). PrizePicks: 5-pick flex, ~54.2% a pick, not used for entries.
# Underdog since late Nov 2026 (Michael's account, California): each pick has its own price, an entry pays them
# multiplied -> per pick break-even 1 (bot/pickem_board.py).
# Underdog: an entry of 2+ picks pays 3.5x x the standard multipliers (each pick = x1.871 x multiplier), a single pick its own price.
ENTRY = {"underdog": (1, 1.0), "underdog_std": (2, 1.0), "sleeper": (2, 1.78 ** 2), "pick6": (3, 6.0), "prizepicks": (5, 1 / 0.5425 ** 5)}


def breakeven(app: str) -> float:
    n, pay = ENTRY[app]
    return (1 / pay) ** (1 / n)


def mean(v):
    v = list(v)
    return sum(v) / len(v) if v else None


def kickoff_estimate(quotes: dict, line: float, ls_stat: str | None, side: str) -> tuple[float | None, int, float | None]:
    """The books' kickoff prices at THEIR numbers moved to the pick's number: (chance of the pick's side or None, how
    many books, the books' median number). Only books within max(1, 20% of the line) of the pick's number, a stat with
    a fitted shape (bot/line_shift.py), 2+ books. Books still AT the number are used as they are. Pure."""
    from . import line_shift
    nums = sorted(float(v[0]) for v in (quotes or {}).values() if v and v[0] is not None)
    med = None if not nums else (nums[len(nums) // 2] if len(nums) % 2 else (nums[len(nums) // 2 - 1] + nums[len(nums) // 2]) / 2)
    vals = []
    for v in (quotes or {}).values():
        if not v or v[0] is None or v[1] is None:
            continue
        l2, p2 = float(v[0]), float(v[1])
        if l2 == line:
            vals.append(p2)
        elif ls_stat and es.nearby_ok(ls_stat, line) and abs(l2 - line) <= max(1.0, 0.2 * line):
            q = line_shift.prob_at_line(p2, l2, line, "higher", ls_stat)
            if q is not None and 0.03 <= q <= 0.97:
                vals.append(q)
    if len(vals) < 2:
        return None, len(vals), med
    p = sum(vals) / len(vals)
    return (p if side == "over" else 1 - p), len(vals), med


def sides(r: dict, now: float, be: float) -> list[dict]:
    """One board row -> its over and under as picks, every method's chance included. Pure."""
    app = r.get("book")
    if app not in APPS or r.get("live") or not r.get("player") or not r.get("start_ts") or r["start_ts"] - now < LEAD_S:
        return []
    if app != "prizepicks" and r.get("source") not in REAL:
        return []
    best, at = r.get("p_over_best"), r.get("best_books") or {}
    moved = r.get("moved") or {}
    ages = r.get("best_upd") or {}
    out = []
    for side, has, m in (("over", r.get("has_over"), r.get("mult_over")), ("under", r.get("has_under"), r.get("mult_under"))):
        if not has or (m is None and app != "prizepicks"):
            continue
        f = (lambda p: p if side == "over" else 1 - p)  # noqa: E731,B023
        mult = m if m is not None else 1.0
        sharp = f(r["p_over"]) if r.get("p_over") is not None and not r.get("estimated") and r.get("n_sharp") else None
        books = mean(f(p) for p in (r.get("mkt_books") or {}).values())
        ex = mean(f(p) for k, p in at.items() if k in EXCH)
        mv = {k: f(p) for k, p in moved.items()}
        # books that left the app's number: only meaningful when they all moved the same, favourable way
        ql = {k: q[0] for k, q in (r.get("quotes") or {}).items()}
        mvd = [p for k, p in mv.items() if k in ql and (ql[k] > r["line"]) == (side == "over")]
        p_moved = mean(mvd) if len(mvd) >= 4 and len(mvd) == len([k for k in ql if ql[k] != r["line"]]) else None
        e = lambda p: None if p is None else p * mult / be - 1  # noqa: E731,B023
        # 2026-12-02: one-book and nearby-number prices (bot/ev_screener.pickem_fair's new rules) are
        # recorded too, so the "one" / "near" / "bar" strategies can be judged; the older strategies
        # still ask for 2+ books themselves.
        cands = [x for x in (e(f(best)) if best is not None else None, e(sharp), e(p_moved)) if x is not None]
        if not cands or not 0 <= max(cands) <= MAX_EDGE:
            continue
        if app == "prizepicks" and max(x for x in (f(best) if best is not None else 0, sharp or 0)) > UNKNOWN_MAX_FAIR:
            continue
        agree = sum(f(p) * mult / be > 1 for p in at.values())
        out.append({"app": app, "bkey": f"{r['event_id']}|{r['odd_id']}|{app}|{r['line']}|{side}", "event_id": r["event_id"], "league": r["league"], "game": r["event"],
                    "start": r["start_ts"], "player": r["player"], "stat": r["stat"] + (f" {r['period']}" if r.get("period") else ""), "odd_id": r["odd_id"],
                    "line": r["line"], "side": side, "mult": mult, "be": be, "p_best": f(best) if best is not None else None, "p_sharp": sharp, "p_books": books,
                    "p_exch": ex, "p_moved": p_moved, "n_best": r.get("n_best") or 0, "n_sharp": r["n_sharp"] if sharp is not None else 0, "n_moved": len(mvd), "n_agree": agree,
                    "n_fresh": sum(1 for k in at if ages.get(k) and now - ages[k] <= 300), "spread": r.get("spread_best"),
                    "edge": e(f(best)) if best is not None and (r.get("n_best", 0) >= 2 or r.get("fair_basis") == "1-sided") else e(sharp) if sharp is not None
                    else e(p_moved) if p_moved is not None else e(f(best)),
                    "held": now - r["first_seen_ts"] if r.get("first_seen_ts") else 0.0, "flags": len(r.get("check_flags") or []),
                    "detail": {"books": {k: round(f(p), 4) for k, p in at.items()}, "numbers": ql, "flags": r.get("check_flags") or [],
                               "basis": r.get("fair_basis")}})
    return out


def cls(p: dict) -> str:
    t = max([x for x in (0.0, 0.02, 0.04) if (p["edge"] or 0) >= x], default=-1)
    s = p["p_sharp"] is not None and p["p_sharp"] * p["mult"] / p["be"] - 1 >= .02
    m = p["p_moved"] is not None and p["p_moved"] * p["mult"] / p["be"] - 1 >= .02
    return f"{t}|{int(p['n_best'] >= 4 and p['n_agree'] == p['n_best'])}|{int(s)}|{int(m)}|{int(p['n_fresh'] >= 3)}"


COLS = ("run ts app bkey cls event_id league game start player stat odd_id line side mult be p_best p_sharp p_books p_exch p_moved n_best n_sharp n_moved n_agree n_fresh "
        "spread edge held flags detail").split()


class PickTest:
    def __init__(self):
        self.have: set = set()
        self.open: dict = {}                 # id -> {ts, bkey..., marks}
        self.first: dict = {}                # bkey -> first time seen at 0%+ (for ready())
        self.now_picks: list[dict] = []
        self.last: dict = {}
        self.scan_ts = 0.0                   # last FULL scan (book prices); Underdog-only updates don't count
        self.last_settle = 0.0
        self.lock = threading.Lock()
        self.board: dict = {}                # "event|odd|app" -> the app's current line, payouts, start (for "why it's gone")

    def step(self, rows: list[dict], now: float, apps: set | None = None) -> int:
        """`rows` = current board rows (with `quotes`); apps = which apps this update covers (None = all)."""
        be = {a: breakeven(a) for a in APPS}
        cur: dict = {}
        picks = []
        for r in rows:
            if apps is not None and r.get("book") not in apps or r.get("book") not in APPS:
                continue
            k = f"{r['event_id']}|{r['odd_id']}|{r['book']}"
            cur[k] = r
            picks += sides(r, now, be[r["book"]])
        with self.lock:
            self.board = {k: v for k, v in self.board.items() if apps is not None and k.rsplit("|", 1)[-1] not in apps}
            self.board.update({k: {"line": r["line"], "mult_over": r.get("mult_over"), "mult_under": r.get("mult_under"), "start": r.get("start_ts"),
                                   "books": dict(r.get("best_books") or {}), "p_over": r.get("p_over_best")}   # over chances, for "how books moved"
                               for k, r in cur.items()})
            keep = [p for p in self.now_picks if apps is not None and p["app"] not in apps]
            live = {p["bkey"] for p in picks}
            self.first = {k: t for k, t in self.first.items() if k in live or (apps is not None and k.split("|")[-3] not in apps)}
            for p in picks:
                p["seen_s"] = now - self.first.setdefault(p["bkey"], now)
            self.now_picks = keep + picks
            if apps is None:
                self.scan_ts = now
        new = 0
        with bt._lock:
            c = conn()
            run = bt.current_run()
            if not self.have:
                self.have = {(x[0], x[1]) for x in c.execute("SELECT bkey, cls FROM picks WHERE run=?", (run,))}
            if not self.open:
                for x in c.execute("SELECT id, ts, app, event_id, odd_id, line, side, mult, start, marks FROM picks WHERE close_done=0"):
                    self.open[x["id"]] = {**dict(x), "marks": json.loads(x["marks"] or "{}")}
            for p in picks:
                k = (p["bkey"], cls(p))
                if k in self.have:
                    continue
                self.have.add(k)
                v = {**p, "run": run, "ts": now, "cls": k[1], "detail": json.dumps(p["detail"])}
                cu = c.execute(f"INSERT OR IGNORE INTO picks ({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})", [v[x] for x in COLS])
                if cu.rowcount:
                    new += 1
                    self.open[cu.lastrowid] = {"id": cu.lastrowid, "ts": now, "marks": {}, **{x: p[x] for x in ("app", "event_id", "odd_id", "line", "side", "mult", "start")}}
            for i, o in list(self.open.items()):
                if apps is not None and o["app"] not in apps:
                    continue
                if now >= o["start"]:
                    row = c.execute("SELECT close_ts FROM picks WHERE id=?", (i,)).fetchone()
                    ok = row and row["close_ts"] and o["start"] - row["close_ts"] <= CLOSE_MAX_AGE_S
                    c.execute("UPDATE picks SET close_done=1" + ("" if ok else ", close_p=NULL, app_line=NULL, app_mult=NULL, close_est=NULL, close_mline=NULL")
                              + " WHERE id=?", (i,))
                    del self.open[i]
                    continue
                r = cur.get(f"{o['event_id']}|{o['odd_id']}|{o['app']}")
                m = (r or {}).get("mult_" + o["side"])
                there = bool(r and r["line"] == o["line"] and (o["app"] == "prizepicks" or (m is not None and m >= o["mult"] - 1e-6)))
                age = now - o["ts"]
                due = [s for s in FOLLOW if str(s) not in o["marks"] and s <= age <= s * 3 + 90]
                if due:
                    for s in due:
                        o["marks"][str(s)] = int(there)
                    c.execute("UPDATE picks SET marks=? WHERE id=?", (json.dumps(o["marks"]), i))
                if r:
                    # only a real book price at OUR exact number counts as the kickoff price; a value converted from a
                    # nearby number is the same estimate that picked it, so it would grade itself (2026-12-03: those
                    # picks showed +9% at kickoff yet won 13 of 33)
                    # (one-sided prices at the number count too: real book prices, converted - not the pick's own estimate)
                    at = r.get("p_over_best") if r["line"] == o["line"] and ((r.get("n_best") or 0) >= 1 or r.get("fair_basis") == "1-sided") else None
                    if at is None:                   # the app moved: the books' chance at OUR number, when they still quote it
                        q = [p for k, (ln, p) in (r.get("quotes") or {}).items() if ln == o["line"]]
                        at = mean(q) if len(q) >= 2 else None
                    est, est_n, mline = kickoff_estimate(r.get("quotes") or {}, o["line"], r.get("ls_stat"), o["side"])
                    c.execute("UPDATE picks SET app_line=?, app_mult=?, close_ts=?, close_p=COALESCE(?, close_p), close_est=COALESCE(?, close_est),"
                              " close_est_n=COALESCE(?, close_est_n), close_mline=COALESCE(?, close_mline) WHERE id=?",
                              (r["line"], m, now, None if at is None else at if o["side"] == "over" else 1 - at,
                               est, est_n if est is not None else None, mline, i))
            c.commit()
        self.last = {"ts": now, "rows": len(cur), "picks": len(picks), "new": new}
        if now - self.last_settle > 900:
            self.last_settle = now
            threading.Thread(target=self._settle, daemon=True).start()
        return new

    def old(self, now: float) -> float | None:
        """Seconds since the last full scan when that's too long to use (the computer slept, the feed is down), else None."""
        return now - self.scan_ts if self.scan_ts and now - self.scan_ts > es.SCAN_STALE_S else None

    @staticmethod
    def _settle():
        try:
            settle()
        except Exception:  # noqa: BLE001
            log.exception("pick test settle")


def settle(now: float | None = None, fetch=None) -> int:
    from . import screener_sim as ss
    now = time.time() if now is None else now
    with bt._lock:
        rows = [dict(r) for r in conn().execute("SELECT id, event_id, odd_id, line, side, start FROM picks WHERE result IS NULL AND start<?", (now - 2.5 * 3600,))]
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
            out.append(("void", None, r["id"]))              # the game's player stats are in, this one isn't: didn't play
        elif now - r["start"] > 4 * 86400:
            out.append(("unresolvable", None, r["id"]))
    with bt._lock:
        c = conn()
        c.executemany("UPDATE picks SET result=?, actual=?, close_done=1 WHERE id=?", out)
        c.commit()
    return len(out)


# --- ready to place ----------------------------------------------------------------

# exch: a betting exchange at the app's number must also say this much (2026-12-03: the one pick-test filter whose
# picks kept their value to kickoff - Underdog entries +1.4%, range +0.3..+2.5, 95 graded / 53 games)
READY = {"edge": 0.02, "books": 3, "fresh": 2, "spread": 0.05, "seen": 45, "lead": 600, "exch": 0.02}


def check(p: dict, now: float) -> list[str]:
    """Why a pick isn't ready (empty = ready). Pure."""
    why = []
    if (p["edge"] or 0) < READY["edge"]:
        why.append(f"edge {100 * (p['edge'] or 0):.1f}%, needs {100 * READY['edge']:.0f}%")
    if p["app"] == "prizepicks":
        why.append("payout not known")
    if p.get("be") and p["mult"] / p["be"] >= 2.2:          # 2026-12-07: long shots lost the most at kickoff (pick_accuracy.LONG_PAY)
        why.append(f"long shot (pays x{p['mult'] / p['be']:.2f} per pick)")
    if p["n_best"] < READY["books"]:
        why.append(f"only {p['n_best']} book{'s' if p['n_best'] != 1 else ''} at this number")
    elif p["n_fresh"] < READY["fresh"]:
        why.append("book prices over 5 minutes old")
    if (p["spread"] or 0) > READY["spread"]:
        why.append(f"books disagree by {100 * p['spread']:.0f} points")
    if p["n_best"] and p["n_agree"] < 0.6 * p["n_best"]:
        why.append(f"only {p['n_agree']} of {p['n_best']} books say +EV")
    if p["seen_s"] < READY["seen"]:
        why.append("just appeared, being re-checked")
    if p["start"] - now < READY["lead"]:
        why.append("starts in under 10 minutes")
    if p["flags"]:
        why.append("sharp books disagree")
    ex = None if p.get("p_exch") is None else p["p_exch"] * p["mult"] / p["be"] - 1
    if ex is None:
        why.append("no betting exchange at this number")
    elif ex < READY["exch"]:
        why.append(f"betting exchanges say {100 * ex:+.1f}%, needs {100 * READY['exch']:.0f}%")
    return why


def ready(now: float | None = None) -> dict:
    """Picks passing every check, as 2-pick entries (different games), and the nearest misses."""
    now = time.time() if now is None else now
    old = T.old(now)
    with T.lock:
        ps = [] if old else [dict(p) for p in T.now_picks if p["start"] - now > 0]
    for p in ps:
        p["why"] = check(p, now)
        p.pop("detail", None)
        p["p"] = p["p_best"] if p["p_best"] is not None else p["p_sharp"]
    ok = sorted([p for p in ps if not p["why"]], key=lambda p: -p["edge"])
    miss = sorted([p for p in ps if p["why"] and (p["edge"] or 0) >= 0 and p["p"] is not None], key=lambda p: (len(p["why"]), -(p["edge"] or 0)))[:12]
    entries, used = [], set()
    for app in APPS:
        v = [p for p in ok if p["app"] == app]
        n, M = ENTRY[app]
        for a in v:
            if a["bkey"] in used:
                continue
            legs = [a]
            for x in v:
                if len(legs) < n and x["bkey"] not in used and x is not a and x["event_id"] not in {y["event_id"] for y in legs}:
                    legs.append(x)
            if len(legs) == n:
                used |= {x["bkey"] for x in legs}
                pp = mult = 1.0
                for x in legs:
                    pp, mult = pp * x["p"], mult * x["mult"]
                entries.append({"app": app, "app_name": APPS[app], "picks": legs, "payout": M * mult, "chance": pp, "ev": M * mult * pp - 1})
    return {"now": now, "entries": sorted(entries, key=lambda e: -e["ev"]), "singles": [p for p in ok if p["bkey"] not in used], "near": miss,
            "old": old, "checks": READY, "counts": {a: sum(p["app"] == a for p in ps) for a in APPS}, "apps": APPS}


# --- reading -----------------------------------------------------------------------

def _e(p, k):
    return None if p[k] is None else p[k] * p["mult"] / p["be"] - 1


def _ge(p, k, x):
    v = _e(p, k)
    return v is not None and v >= x


def _book_ge(p: dict, book: str, x: float) -> bool:
    """One book's own chance at the app's number (stored with the pick) gives x+ edge. Pure."""
    c = ((p.get("d") or {}).get("books") or {}).get(book)
    return c is not None and c * p["mult"] / p["be"] - 1 >= x


def _pay(p: dict) -> str:
    """Standard / reduced / boosted payout, per app (Underdog entries are stored as x1.871 per standard pick). Pure."""
    if p["app"] == "underdog":
        return "Own price (single pick)"
    m = p["mult"] / (3.5 ** 0.5) if p["app"] == "underdog_std" else p["mult"]
    return "Standard payout" if abs(m - 1) < .005 else "Reduced payout" if m < 1 else "Boosted payout"


BROAD_TS = 1796435400.0      # 2026-12-04 17:30 PT: the "broad" agreement rule is judged only from here on
STRATEGIES = [
    ("all", "Every +EV pick", "Books at the app's number say 0%+", lambda p: p["n_best"] >= 2 and _ge(p, "p_best", 0)),
    ("e2", "2%+ edge", "Books at the app's number say 2%+", lambda p: p["n_best"] >= 2 and _ge(p, "p_best", .02)),
    ("e4", "4%+ edge", "Books at the app's number say 4%+", lambda p: p["n_best"] >= 2 and _ge(p, "p_best", .04)),
    ("sharp", "Sharp books, 2%+", "Pinnacle and the other sharps at the app's number say 2%+", lambda p: _ge(p, "p_sharp", .02)),
    ("every", "Every book agrees", "4+ books at the app's number and every one says +EV", lambda p: p["n_best"] >= 4 and p["n_agree"] == p["n_best"]),
    ("exch", "Betting exchanges, 2%+", "Novig, ProphetX and similar at the app's number say 2%+", lambda p: _ge(p, "p_exch", .02)),
    # 2026-12-04 (Michael: "theres 4 bets right now which is so little"): found by looking at past picks (+2.3% at kickoff,
    # 163 picks), so judged only on picks from BROAD_TS on - see pick_accuracy.broad
    ("broad", "Broader agreement (from Dec 4)", "2%+ with 2+ books at the number, and an exchange or DraftKings 2%+ or 3+ books within 3 pts",
     lambda p: p["ts"] >= BROAD_TS and p["n_best"] >= 2 and _ge(p, "p_best", .02)
     and (_ge(p, "p_exch", .02) or _book_ge(p, "draftkings", .02) or (p["n_best"] >= 3 and (p["spread"] or 1) <= .03))),
    ("fresh", "2%+ on fresh prices", "2%+ with 3+ books updated in the last 5 minutes", lambda p: p["n_best"] >= 2 and _ge(p, "p_best", .02) and p["n_fresh"] >= 3),
    ("moved", "Books moved, app didn't", "4+ books all moved to a better number; the app still has the old one", lambda p: _ge(p, "p_moved", .02)),
    # 2026-12-02 (Michael: "keep tracking which ways to find the +EV odds are the most profitable")
    ("b3", "3+ books, 2%+", "Three or more books at the app's number, together 2%+", lambda p: p["n_best"] >= 3 and _ge(p, "p_best", .02)),
    ("fddk", "FanDuel and DraftKings both 2%+", "FanDuel's and DraftKings' own prices at the app's number each say 2%+",
     lambda p: _book_ge(p, "fanduel", .02) and _book_ge(p, "draftkings", .02)),
    ("pin", "Pinnacle 2%+", "Pinnacle's own price at the app's number says 2%+", lambda p: _book_ge(p, "pinnacle", .02)),
    ("std", "Standard payout, 2%+", "2%+ on picks paying the app's standard amount (no reduced or boosted multiplier)",
     lambda p: p["n_best"] >= 2 and _ge(p, "p_best", .02) and _pay(p) == "Standard payout"),
    # 2026-12-02 (tools/pickem_accuracy.py): the new pricing's edge bars, and its two new kinds of price
    ("bar", "Clears its safety bar", "Every book at the number averaged; needs 2%+ with 3+ books, 4%+ with 1-2, 5%+ from a nearby number",
     lambda p: _ge(p, "p_best", .02 if p["n_best"] >= 3 else .04 if p["n_best"] >= 1 else .05)),
    ("one", "One book only, 4%+", "Only one book at the app's number (pulled in when it says 60%+), 4%+", lambda p: p["n_best"] == 1 and _ge(p, "p_best", .04)),
    ("near", "Nearby number only, 5%+", "No book at the app's number; books at a nearby number moved to it, 5%+", lambda p: p["n_best"] == 0 and _ge(p, "p_best", .05)),
    ("ready", "Passes every ready check", "What the Pick'em page calls ready to place",
     lambda p: p["app"] != "prizepicks" and p["n_best"] >= READY["books"] and _ge(p, "p_best", READY["edge"]) and p["n_fresh"] >= READY["fresh"]
     and (p["spread"] or 0) <= READY["spread"] and p["n_agree"] >= .6 * p["n_best"] and not p["flags"]),
]
BY = {"league": lambda p: p["league"], "bet": lambda p: p["stat"], "edge": lambda p: "0-2%" if (p["edge"] or 0) < .02 else "2-4%" if p["edge"] < .04 else "4%+",
      "time": lambda p: (lambda h: "Under 1 h before" if h < 1 else "1-6 h before" if h < 6 else "Over 6 h before")((p["start"] - p["ts"]) / 3600),
      "sharps": lambda p: f"{min(3, p['n_sharp'])}{'+' if p['n_sharp'] >= 3 else ''} sharp book{'s' if p['n_sharp'] != 1 else ''}",
      "price": _pay,
      "spread": lambda p: p["side"].title()}


def gone(p: dict) -> bool | None:
    """Was it gone from the app by the next look (10 s, else 1 min)? None = not looked. Pure."""
    m = p["mk"]
    v = m.get("10", m.get("60"))
    return None if v is None else not v


# picks recorded before this had their kickoff price taken from the nearby-number estimate when no book was at the
# number: for those (n_best == 0 at the pick) the stored kickoff price isn't used
CLOSE_FIX_TS = 1796358300.0     # 2026-12-03 20:45 PT (the restart that brought this in)


def _close_ok(p: dict) -> bool:
    return p["close_done"] and p["close_p"] is not None and not (p["n_best"] == 0 and p["ts"] < CLOSE_FIX_TS)


def stats(v: list[dict]) -> dict:
    miss = [p for p in v if gone(p)]
    b = [p for p in v if not gone(p)]
    val = lambda p, q: q * p["mult"] / p["be"] - 1  # noqa: E731
    cl = [(p, p["close_p"]) for p in b if _close_ok(p)]
    wn = [p for p in b if p["result"] in ("win", "loss")]
    mv = [p for p in b if p["close_done"] and p["app_line"] is not None]
    s = {"n": len(b), "missed": len(miss), "games": len({p["event_id"] for p in b}), "ev": mean(p["edge"] for p in b if p["edge"] is not None), "closed": len(cl),
         "graded": len(wn), "won": sum(p["result"] == "win" for p in wn), "avail": None, "staked": None, "profit": sum((p["mult"] / p["be"] if p["result"] == "win" else 0) - 1 for p in wn) * 10,
         "beat": sum(val(p, q) > 0 for p, q in cl) / len(cl) if cl else None, "clv": bt.cluster([(p["event_id"], val(p, q), 1.0) for p, q in cl]), "sharp": None,
         "result": bt.cluster([(p["event_id"], (p["mult"] / p["be"] if p["result"] == "win" else 0) - 1, 1.0) for p in wn]), "cgames": len({p["event_id"] for p, _ in cl}),
         "app_moved": {"n": len(mv), "with": sum((p["app_line"] > p["line"]) == (p["side"] == "over") and p["app_line"] != p["line"] for p in mv),
                       "against": sum((p["app_line"] > p["line"]) != (p["side"] == "over") and p["app_line"] != p["line"] for p in mv)},
         "need": mean(p["be"] / p["mult"] for p in wn)}
    s["verdict"] = bt.verdict(s)
    return s


def api(run: int | None = None, by: str = "", strategy: str = "all") -> dict:
    cur = bt.current_run()
    run = run or cur
    with bt._lock:
        rows = [dict(r) for r in conn().execute("SELECT * FROM picks WHERE run=? ORDER BY ts", (run,))]
        runs = [dict(r) for r in conn().execute("SELECT * FROM runs ORDER BY id DESC")]
    for r in rows:
        r["mk"] = json.loads(r.pop("marks") or "{}")
        try:
            r["d"] = {"books": (json.loads(r.pop("detail") or "{}") or {}).get("books") or {}}
        except ValueError:
            r["d"] = {}
    by_a = collections.defaultdict(list)
    for r in rows:
        by_a[r["app"]].append(r)
    board = [{"key": k, "name": n, "text": t, "v": {a: stats(bt.pick(by_a[a], f)) for a in APPS}} for k, n, t, f in STRATEGIES]
    test = next((s[3] for s in STRATEGIES if s[0] == strategy), STRATEGIES[0][3])
    split = []
    if by in BY:
        g = collections.defaultdict(list)
        for a in APPS:
            for r in bt.pick(by_a[a], test):
                g[(a, BY[by](r))].append(r)
        split = [{"venue": a, "group": k, **stats(v)} for (a, k), v in sorted(g.items())]
    rec = sorted([r for a in APPS for r in bt.pick(by_a[a], test)], key=lambda r: -r["ts"])[:240]
    return {"now": time.time(), "run": run, "current": cur, "runs": runs, "phase": "pickem", "board": board, "split": split, "total": len(rows),
            "counts": {"pickem": len({r["bkey"] for r in rows})}, "last": {"pickem": T.last} if T.last else {},
            "recent": [{"id": r["id"], "ts": r["ts"], "book": r["app"], "league": r["league"], "game": r["game"], "market": r["stat"], "start": r["start"],
                        "selection": f"{r['player']} {r['side'].title()} {r['line']:g} {r['stat']}", "cost": r["be"] / r["mult"], "fair": r["p_best"] if r["p_best"] is not None else r["p_sharp"] if r["p_sharp"] is not None else r["p_moved"],
                        "ev": r["edge"], "n_books": r["n_best"], "n_agree": r["n_agree"], "result": r["result"], "later": r["close_p"] if _close_ok(r) else None,
                        "filled": None if gone(r) is None else not gone(r)} for r in rec]}


def pick_detail(pid: int) -> dict | None:
    with bt._lock:
        r = conn().execute("SELECT * FROM picks WHERE id=?", (pid,)).fetchone()
    if not r:
        return None
    r = dict(r)
    r["detail"], r["marks"] = json.loads(r["detail"] or "{}"), json.loads(r["marks"] or "{}")
    r["names"] = {k: es.book_name(k) for k in set(r["detail"].get("books", {})) | set(r["detail"].get("numbers", {}))}
    return r


T = PickTest()
