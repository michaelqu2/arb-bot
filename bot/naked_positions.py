"""
Lists currently-open naked positions — the record bot/executor.py writes
to the `naked_positions` table the moment a leg failure happens (one leg
filled, the other didn't). Originally built alert-only (Michael's first
answer, 2026-09-16): nothing sent an order automatically, a human had to
close it by hand and mark it resolved here. Later THAT SAME DAY Michael
asked for automated unwind on top of that, not instead of it (see
bot/executor.py's `_resolve_via_unwind`) - so as of this writing, most
leg failures should never even show up here anymore (a successful
automated unwind calls `db.resolve_naked_position()` itself, the instant
it closes the position for real). What DOES still show up here: any
unwind attempt that failed or only partially closed - genuinely stuck
naked risk that needs a human, exactly the case this script was always
for. `--resolve` is unchanged: mark one closed after fixing it by hand.

Usage:
    python -m bot.naked_positions               # list open naked positions
    python -m bot.naked_positions --resolve 3    # mark id 3 manually closed
    python -m bot.naked_positions --db path.db   # point at a specific DB
"""

import argparse
import sqlite3
import sys
import time

from . import config


def _fmt_age(ts: float) -> str:
    seconds = time.time() - ts
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.1f}m"
    return f"{seconds / 3600:.1f}h"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=config.DB_PATH,
                         help="DB path (default: config.DB_PATH / ARB_DB_PATH)")
    parser.add_argument("--resolve", type=int, metavar="ID",
                         help="Mark this naked position as manually closed.")
    args = parser.parse_args()

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    try:
        if args.resolve is not None:
            cur = conn.execute(
                "UPDATE naked_positions SET resolved = 1, resolved_ts = ? "
                "WHERE id = ? AND resolved = 0",
                (time.time(), args.resolve))
            conn.commit()
            if cur.rowcount == 0:
                print(f"No OPEN naked position with id {args.resolve} "
                      f"(already resolved, or id doesn't exist).")
                return 1
            print(f"Marked naked position {args.resolve} as resolved.")
            return 0

        try:
            rows = conn.execute(
                "SELECT * FROM naked_positions WHERE resolved = 0 "
                "ORDER BY ts").fetchall()
        except sqlite3.OperationalError:
            print("No naked_positions table yet — no leg failure has "
                  "happened against this DB.")
            return 0
    finally:
        conn.close()

    if not rows:
        print("No open naked positions.")
        return 0

    print(f"{len(rows)} OPEN NAKED POSITION(S) — close these by hand:\n")
    for r in rows:
        print(f"[id {r['id']}] opened {_fmt_age(r['ts'])} ago — {r['game_key']}")
        print(f"  HOLDING: {r['filled_platform']} {r['filled_ref']} "
              f"side={r['filled_side']} @ ${r['filled_price']:.4f} "
              f"(${r['filled_size_dollars']:.2f})")
        other_price = r["other_price_attempted"]
        other_price_str = f"${other_price:.4f}" if other_price is not None else "?"
        print(f"  (the {r['other_platform']} leg never filled: "
              f"{r['other_ref']} side={r['other_side']} "
              f"@ ~{other_price_str} attempted)")
        print(f"  Resolve once closed: "
              f"python -m bot.naked_positions --resolve {r['id']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
