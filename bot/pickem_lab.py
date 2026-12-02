"""Pick'em lab (2026-11-30, Michael: "keep experiencing how underdog pick'em is the best and how
it should be compared to other books to give the most profits").

Records every pre-game pick'em line on the board (Underdog, Sleeper, Pick6) with its real per-pick
payout and EVERY book's own number and devigged chance - when first seen and again in the last 30
minutes before the game - then the player's real stat. Nothing is filtered by any method, so
tools/pickem_lab_report.py can replay every way of pricing a pick (Pinnacle, the books' average,
moved lines, exchanges, blends) on the same lines. Read-only; no bets, no simulation rows.
"""
from __future__ import annotations

import json
import logging
import threading
import time

from . import db

log = logging.getLogger("arb_bot.pickem_lab")
LAST_WINDOW_S = 30 * 60          # the "last" reading is kept fresh from here to the start
SETTLE_EVERY_S = 900
GIVE_UP_S = 4 * 86400
APPS = ("underdog_board", "underdog_std_board", "sleeper_board", "pick6_board")      # boards with real payouts

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pk_lab (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,          -- event|oddID|app|line
    app TEXT NOT NULL, league TEXT, event_id TEXT, event TEXT, start_ts REAL,
    player TEXT, stat TEXT, ls_stat TEXT, odd_id TEXT, line REAL,
    first_ts REAL, first_json TEXT,    -- {mo, mu, q: {book: [line, over chance]}, drop: {book: why}}
    last_ts REAL, last_json TEXT,
    actual REAL, result TEXT           -- over | under | void | unresolvable | NULL (open)
);
CREATE INDEX IF NOT EXISTS pk_lab_open ON pk_lab(result, start_ts);
"""


def _snap(r: dict) -> str:
    return json.dumps({"mo": r.get("mult_over"), "mu": r.get("mult_under"), "q": r.get("quotes") or {},
                       "drop": list(r.get("mkt_dropped") or {})}, separators=(",", ":"))


def wanted(r: dict, now: float) -> bool:
    return (r.get("source") in APPS and not r.get("period") and not r.get("live") and bool(r.get("player"))
            and bool(r.get("quotes")) and (r.get("start_ts") or 0) > now and float(r["line"]) * 2 % 2 == 1)


class Lab:
    def __init__(self):
        self.seen: set | None = None
        self.last_settle = 0.0
        self._busy = False

    def record(self, rows: list[dict], now: float) -> dict:
        new = upd = 0
        with db.get_conn() as conn:
            conn.executescript(_SCHEMA)
            if self.seen is None:
                self.seen = {r[0] for r in conn.execute("SELECT key FROM pk_lab WHERE start_ts > ?", (now - 86400,))}
            for r in rows:
                if not wanted(r, now):
                    continue
                key = f"{r['event_id']}|{r['odd_id']}|{r['book']}|{r['line']}"
                if key not in self.seen:
                    self.seen.add(key)
                    conn.execute("INSERT OR IGNORE INTO pk_lab (key, app, league, event_id, event, start_ts, player, stat, ls_stat,"
                                 " odd_id, line, first_ts, first_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                 (key, r["book"], r["league"], r["event_id"], r["event"], r["start_ts"], r["player"], r["stat"],
                                  r.get("ls_stat"), r["odd_id"], r["line"], now, _snap(r)))
                    new += 1
                if r["start_ts"] - now <= LAST_WINDOW_S:
                    conn.execute("UPDATE pk_lab SET last_ts = ?, last_json = ?, start_ts = ? WHERE key = ?",
                                 (now, _snap(r), r["start_ts"], key))
                    upd += 1
        if now - self.last_settle > SETTLE_EVERY_S and not self._busy:
            self.last_settle, self._busy = now, True
            threading.Thread(target=self._settle, args=(now,), daemon=True).start()
        return {"new": new, "updated": upd}

    def _settle(self, now: float) -> None:
        try:
            n = settle(now)
            if n:
                log.info("pick'em lab: %d lines graded", n)
        except Exception:  # noqa: BLE001
            log.exception("pick'em lab settle failed")
        finally:
            self._busy = False


def settle(now: float, fetch=None) -> int:
    """Grade lines whose game should be over (stat from the finished event's odds[oddID].score)."""
    if fetch is None:
        from . import owls_feed
        fetch = owls_feed.fetch_finished
    rows = db._acct_select("SELECT id, event_id, odd_id, line, start_ts FROM pk_lab WHERE result IS NULL AND start_ts < ?",
                           (now - 2.5 * 3600,))
    ids = sorted({r["event_id"] for r in rows})
    events: dict = {}
    for i in range(0, len(ids), 25):
        for e in fetch(ids[i:i + 25]):
            events[e.get("eventID")] = e
    out = []
    for r in rows:
        ev = events.get(r["event_id"])
        if ev:
            graded = any("-ou-over" in k and not k.startswith("points-") or "_1_" in k for k in ev["odds"])
            s = (ev["odds"].get(r["odd_id"]) or {}).get("score")
            if s is not None:
                out.append((s, "over" if s > r["line"] else "under", r["id"]))
                continue
            if graded and now - r["start_ts"] > 8 * 3600:      # player stats are in, this one isn't: didn't play / not tracked
                out.append((None, "void", r["id"]))
                continue
        if now - r["start_ts"] > GIVE_UP_S:
            out.append((None, "unresolvable", r["id"]))
    with db.get_conn() as conn:
        conn.executemany("UPDATE pk_lab SET actual = ?, result = ? WHERE id = ?", out)
    return len(out)


LAB = Lab()
