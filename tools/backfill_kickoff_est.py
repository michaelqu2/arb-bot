"""Fill the pick test's moved-line kickoff estimate (bot/pick_test.kickoff_estimate) for past picks, from the pick'em
lab's last reading before each game (pk_lab.last_json in data/arb_bot.db: every book's number and chance, taken in the
last 30 minutes). Only readings at most 15 minutes before the start are used. Only fills empty columns.
`python tools/backfill_kickoff_est.py`"""
from __future__ import annotations

import json
import sqlite3
import sys

sys.path.insert(0, ".")
from bot import bet_test as bt, pick_test as pt  # noqa: E402
from bot import config  # noqa: E402

MAX_GAP_S = 900


def main():
    lab = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True, timeout=60)
    snaps: dict = {}
    for ev, odd, ls, start, lt, js in lab.execute(
            "SELECT event_id, odd_id, ls_stat, start_ts, last_ts, last_json FROM pk_lab WHERE last_ts IS NOT NULL AND start_ts - last_ts <= ?", (MAX_GAP_S,)):
        k = (ev, odd)
        if k not in snaps or lt > snaps[k][1]:
            snaps[k] = (ls, lt, js)
    with bt._lock:
        c = pt.conn()
        rows = c.execute("SELECT id, event_id, odd_id, line, side FROM picks WHERE close_est IS NULL AND close_mline IS NULL").fetchall()
        n = 0
        for r in rows:
            s = snaps.get((r["event_id"], r["odd_id"]))
            if not s:
                continue
            q = (json.loads(s[2] or "{}") or {}).get("q") or {}
            est, k, med = pt.kickoff_estimate(q, r["line"], s[0], r["side"])
            if med is None:
                continue
            c.execute("UPDATE picks SET close_est=?, close_est_n=?, close_mline=? WHERE id=?", (est, k if est is not None else None, med, r["id"]))
            n += 1
        c.commit()
    print(f"{len(rows)} picks without an estimate, {len(snaps)} lab readings, filled {n}")


if __name__ == "__main__":
    main()
