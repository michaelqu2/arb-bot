"""DraftKings Pick6 LIVE lines vs the live sportsbooks (2026-12-01, Michael: "yes, include them" - after a first check
found 7 live Pick6 picks at 2%+ out of 201 comparable ones in one snapshot, most resting on a single book).

Owls' Pick6 copy (GET /api/v2/pick6/{sport}, ~8 s old) carries the in-game lines with each side's real payout multiplier
and the player's current stat. bot/pickem_more.py skips them (pregame only); here they are:
  - priced against the live books' chance at EXACTLY that number (bot/entry.py's live props: FanDuel / DraftKings /
    Caesars / Pinnacle ... via Owls + SportsGameOdds, nothing older than 60 s, never estimated);
  - shown on the Pick'em page's Live tab (entry.live_board());
  - recorded: every pick that reaches 0%+ edge once per (prop, number, side), then followed: the books' chance at the same
    number and whether Pick6 still offers it at +10 s / +30 s / +60 s / +5 min, and graded from the box score.
Payout: the same 3-pick 6x entry the pregame test assumes (bot/pick_test.py ENTRY; third-party figure). Read-only.
LIVE_PICK6=0 turns the recorder off.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import threading
import time

from . import bet_test as bt
from . import entry as en
from .pickem_board import norm_name
from .pickem_more import PICK6_SPORTS, PICK6_STATS, _f, _iso_ts

log = logging.getLogger("arb_bot.live_pick6")
ON = os.getenv("LIVE_PICK6", "1") != "0"
EVERY_S = 3.0               # 2026-12-02 (Michael: "read pick6 faster, but I don't want to limit the volume"): was 10 s;
                            # Owls' own copy is ~8 s old, so this mostly saves waiting for our next read. Nothing filtered more.
MAX_FEED_AGE_S = 45.0          # Owls' copy older than this: not used
MARKS = (10, 30, 60, 300)

SCHEMA = """
CREATE TABLE IF NOT EXISTS live_picks (id INTEGER PRIMARY KEY, ts REAL, app TEXT, bkey TEXT UNIQUE, event_id TEXT, odd_id TEXT, league TEXT,
 game TEXT, player TEXT, stat TEXT, line REAL, side TEXT, mult REAL, be REAL, p REAL, n INTEGER, n_sharp INTEGER, edge REAL, book_age REAL,
 feed_age REAL, now_stat REAL, books TEXT, marks TEXT DEFAULT '{}', marks_done INTEGER DEFAULT 0, result TEXT, actual REAL, settled REAL);
"""
_ready: set = set()


def conn():
    c = bt.conn()
    if bt.DB not in _ready:
        c.executescript(SCHEMA)
        c.commit()
        _ready.add(bt.DB)
    return c


def parse(league: str, data: dict) -> list[dict]:
    """Owls' Pick6 cards -> every open LIVE single-player line (each number separately). Pure."""
    stats, out = PICK6_STATS.get(league, {}), []
    for key, c in (data or {}).items():
        if not key.startswith("cards-"):
            continue
        mk, ents = c.get("pickSixMarketById") or {}, c.get("entityInfoByDkId") or {}
        for card in (c.get("pickCardByPickableId") or {}).values():
            if len(card.get("entities") or []) != 1 or len(card["entities"][0].get("compIds") or []) != 1:
                continue
            name = (ents.get(str(card["entities"][0].get("dkId"))) or {}).get("fullName")
            for m in card.get("activePickableMarkets") or []:
                mkt = mk.get(str(m.get("pickSixMarketId"))) or {}
                stat = stats.get(mkt.get("name"))
                if not name or not stat or not m.get("isLive") or m.get("isPaused") or m.get("promoPickTypeId") != 1 \
                        or mkt.get("propositionNameById") != {"1": "More", "2": "Less"}:
                    continue
                sel = {s.get("statLinePropositionId"): _f(s.get("standingsMultiplier")) for s in m.get("activeSelections") or []}
                line = _f(m.get("targetValue"))
                if line is None or not (sel.get(1) or sel.get(2)):
                    continue
                out.append({"league": league, "player": name, "norm": norm_name(name), "stat_id": stat[0], "period": stat[1],
                            "display_stat": mkt.get("name"), "line": line, "mult_over": sel.get(1), "mult_under": sel.get(2),
                            "now_stat": _f(m.get("liveStatValue"))})
    return out


def _index(props: dict) -> dict:
    """(league, player, statID, period code) -> [prop]: the live props bot/entry.py reads."""
    idx = collections.defaultdict(list)
    for p in props.values():
        if not p.get("live"):
            continue
        parts = p["odd_id"].split("-")
        idx[(p.get("league"), norm_name(p["player"]), parts[0], parts[-3])].append(p)
    return idx


def price_lines(lines: list[dict], props: dict, now: float, be: float) -> list[dict]:
    """Each Pick6 side with the books' chance at that exact number (sides no book prices are dropped). Pure."""
    idx, out = _index(props), []
    for ln in lines:
        cands = idx.get((ln["league"], ln["norm"], ln["stat_id"], ln["period"])) or []
        if len(cands) != 1:                       # none, or two games: never guess
            continue
        p = cands[0]
        for side, mult in (("over", ln["mult_over"]), ("under", ln["mult_under"])):
            if not mult:
                continue
            v = en.price(p, ln["line"], side, now)
            if v["p"] is None:
                continue
            out.append({"key": p["key"], "event_id": p["event_id"], "odd_id": p["odd_id"], "app": "pick6", "app_name": "DraftKings Pick6",
                        "player": ln["player"], "stat": ln["display_stat"], "period": "", "game": p["game"], "league": ln["league"], "live": True,
                        "line": ln["line"], "side": side, "mult": mult, "be": be, "p": v["p"], "n": v["n"], "n_sharp": v["n_sharp"], "age": v["age"],
                        "spread": v["spread"], "edge": v["p"] * mult / be - 1, "now_stat": ln["now_stat"],
                        "books": {b["book"]: b["p"] for b in v["books"] if b["at"]}})
    return out


class Recorder:
    def __init__(self):
        self.rows: list[dict] = []
        self.ts = 0.0
        self.feed_ts: dict = {}
        self.err: dict = {}
        self.lock = threading.Lock()
        self.thread = None
        self.open: dict = {}                        # id -> row being followed

    def start(self):
        if ON and self.thread is None:
            self.thread = threading.Thread(target=self._loop, daemon=True, name="live-pick6")
            self.thread.start()

    def _loop(self):
        while True:
            t0 = time.time()
            try:
                self.step(t0)
            except Exception:  # noqa: BLE001
                log.exception("live pick6")
            time.sleep(max(1.0, EVERY_S - (time.time() - t0)))

    def lines(self, now: float) -> list[dict]:
        from . import owls_client
        out = []
        live = {e.get("leagueID") for e in en.events() if en.es._event_info(e)["live"]}
        for lg, sp in PICK6_SPORTS.items():
            if lg not in live:              # only sports with a game in progress (each read costs Owls budget)
                continue
            try:
                body = owls_client.get(f"/api/v2/pick6/{sp}", cache_s=max(1.0, EVERY_S - 1), low=True)
                ts = _iso_ts((body.get("meta") or {}).get("cacheTimestamp"))
                self.feed_ts[lg] = ts
                if ts is None or now - ts > MAX_FEED_AGE_S:
                    continue
                out += parse(lg, body.get("data") or {})
                self.err.pop(lg, None)
            except Exception as e:  # noqa: BLE001
                self.err[lg] = str(e)[:120]
        return out

    def step(self, now: float) -> None:
        from .pick_test import breakeven
        live = any(en.es._event_info(e)["live"] for e in en.events())
        if not live and not self.open:
            with self.lock:
                self.rows = []
            return
        en.LIVE.want()                              # keep the live book prices flowing while games are on
        lines = self.lines(now)
        rows = price_lines(lines, en.LIVE.props(), time.time(), breakeven("pick6")) if lines else []
        with self.lock:
            self.rows, self.ts = rows, now
        self.record(rows, lines, now)
        if now % 600 < EVERY_S:
            settle(now)

    def record(self, rows: list[dict], lines: list[dict], now: float) -> None:
        offered = {(ln["norm"], ln["stat_id"], ln["period"], ln["line"]): ln for ln in lines}
        by = {(r["key"], r["line"], r["side"]): r for r in rows}
        with bt._lock:
            c = conn()
            for r in rows:
                if r["edge"] < 0:
                    continue
                bkey = f"{r['key']}|{r['line']}|{r['side']}"
                cur = c.execute("INSERT OR IGNORE INTO live_picks (ts, app, bkey, event_id, odd_id, league, game, player, stat, line, side, mult, be, p, n, n_sharp,"
                                " edge, book_age, feed_age, now_stat, books) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (now, "pick6", bkey, r["event_id"], r["odd_id"], r["league"], r["game"], r["player"], r["stat"], r["line"], r["side"],
                                 r["mult"], r["be"], r["p"], r["n"], r["n_sharp"], r["edge"], r["age"],
                                 now - (self.feed_ts.get(r["league"]) or now), r["now_stat"], json.dumps(r["books"])))
                if cur.rowcount:
                    self.open[cur.lastrowid] = {"ts": now, "key": r["key"], "line": r["line"], "side": r["side"], "mult": r["mult"], "marks": {},
                                                "pk": (norm_name(r["player"]), r["odd_id"].split("-")[0], r["odd_id"].split("-")[-3])}
            for pid, o in list(self.open.items()):
                for m in MARKS:
                    if str(m) in o["marks"] or now - o["ts"] < m:
                        continue
                    r = by.get((o["key"], o["line"], o["side"]))
                    ln = offered.get((*o["pk"], o["line"]))
                    still = bool(ln) and abs((ln.get("mult_" + o["side"]) or 0) - o["mult"]) < .005
                    o["marks"][str(m)] = {"p": None if r is None else round(r["p"], 4), "n": None if r is None else r["n"], "still": still}
                done = len(o["marks"]) == len(MARKS) or now - o["ts"] > 900
                c.execute("UPDATE live_picks SET marks=?, marks_done=? WHERE id=?", (json.dumps(o["marks"]), int(done), pid))
                if done:
                    self.open.pop(pid)
            c.commit()


def settle(now: float | None = None, fetch=None) -> int:
    """Grade finished live picks from the box score (same rules as the pregame pick test)."""
    from . import screener_sim as ss
    now = time.time() if now is None else now
    with bt._lock:
        rows = [dict(r) for r in conn().execute("SELECT id, event_id, odd_id, line, side, ts FROM live_picks WHERE result IS NULL AND ts<?", (now - 3 * 3600,))]
    ev: dict = {}
    ids = sorted({r["event_id"] for r in rows})
    for i in range(0, len(ids), 25):
        for e in (fetch or ss.fetch_results)(ids[i:i + 25]):
            ev[e.get("eventID")] = e
    out = []
    for r in rows:
        e = ev.get(r["event_id"])
        s = ((e or {}).get("odds") or {}).get(r["odd_id"], {}).get("score")
        if s is not None:
            s = float(s)
            out.append(("push" if s == r["line"] else "win" if (s > r["line"]) == (r["side"] == "over") else "loss", s, now, r["id"]))
        elif now - r["ts"] > 4 * 86400:
            out.append(("unresolvable", None, now, r["id"]))
    with bt._lock:
        c = conn()
        c.executemany("UPDATE live_picks SET result=?, actual=?, settled=? WHERE id=?", out)
        c.commit()
    return len(out)


def summary() -> dict:
    """How the recorded live picks are doing so far."""
    with bt._lock:
        rows = [dict(r) for r in conn().execute("SELECT edge, n, mult, be, p, marks, result FROM live_picks")]
    g = [r for r in rows if r["result"] in ("win", "loss")]
    at30 = [(r, json.loads(r["marks"] or "{}").get("30")) for r in rows]
    at30 = [(r, m) for r, m in at30 if m]
    e30 = [m["p"] * r["mult"] / r["be"] - 1 for r, m in at30 if m["p"] is not None]
    # per-pick result in units of the pick's stake share: a win is worth mult / break-even, a loss loses it (a proxy - entries win or lose together)
    return {"recorded": len(rows), "graded": len(g), "won": sum(r["result"] == "win" for r in g), "expected_wins": round(sum(r["p"] for r in g), 2),
            "units": round(sum(r["mult"] / r["be"] - 1 if r["result"] == "win" else -1 for r in g), 2),
            "edge_at_bet": round(sum(r["edge"] for r in rows) / len(rows), 4) if rows else None,
            "still_30s": round(sum(m["still"] for _, m in at30) / len(at30), 3) if at30 else None,
            "edge_30s": round(sum(e30) / len(e30), 4) if e30 else None}


REC = Recorder()
