"""
Read the +EV dry-run database and report, honestly, how the sharp-book
comparison looks: edge distribution per (sport, family, venue), how often
it clears MIN_EV_EDGE, and what got logged to ev_opportunities.

    python -m bot.ev_report [--db data/arb_bot.db]

Same "run live, then summarize" two-step pattern as bot/report.py /
bot/live_report.py / bot/ws_capture.py. Everything here comes from the
`<sport>_<family>_ev_evals` tables bot/ev_main.py writes — one row per
matched item per cycle. `net_edge` is the sharp-consensus edge after
fees, and is usually negative; the question is how often and how far it
goes positive, and how confident the consensus behind any hit actually
is (`n_books`).

Unlike bot/report.py's arb read, a +EV hit is NOT a hedged/guaranteed
profit — see bot/config.py's note on this being a fundamentally
different risk shape (a single unhedged bet). This report says what was
observed, not that there is real edge here — the same "don't let
optimism creep back in" discipline CLAUDE.md holds every other report
tool in this project to.
"""

import argparse
import sqlite3
import statistics
from collections import defaultdict
from datetime import datetime

from . import config

_FAMILIES = [
    ("nfl", "game"), ("nfl", "total"), ("nfl", "spread"), ("nfl", "team_total"),
    ("cfb", "game"), ("cfb", "total"), ("cfb", "spread"), ("cfb", "team_total"),
    ("mlb", "game"), ("mlb", "total"), ("mlb", "spread"), ("mlb", "team_total"),
]

LEVELS = [0.0, 0.01, 0.02, round(config.MIN_EV_EDGE, 4)]


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _fmt_dur(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m"
    if seconds < 129600:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _read_evals(conn, sport, family):
    table = f"{sport}_{family}_ev_evals"
    try:
        rows = [dict(r) for r in conn.execute(
            f"SELECT ts, match_key, game_date, venue, outcome, ask, "
            f"fair_prob, n_books, fee, net_edge, tradeable, flags "
            f"FROM {table} ORDER BY ts")]
    except sqlite3.OperationalError:
        return []
    for r in rows:
        r["sport"] = sport
        r["family"] = family
    return rows


def _read_tennis_evals(conn):
    """
    tennis_match_ev_evals is ONE shared table for both tours (a `sport`
    column holds 'tennis_atp'/'tennis_wta'), not two separate
    <sport>_<family>_ev_evals tables like every other family - see
    bot/db.py's schema comment. _read_evals()'s naming convention can't
    find it, so it gets its own reader rather than silently never
    appearing in this report once real tennis data starts flowing.
    """
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT ts, sport, match_key, game_date, venue, outcome, ask, "
            "fair_prob, n_books, fee, net_edge, tradeable, flags "
            "FROM tennis_match_ev_evals ORDER BY ts")]
    except sqlite3.OperationalError:
        return []
    for r in rows:
        r["family"] = "match"
    return rows


def _read_opportunities(conn):
    try:
        return [dict(r) for r in conn.execute(
            "SELECT ts, sport, family, match_key, venue, ref, outcome, ask, "
            "fair_prob, n_books, fee, net_edge FROM ev_opportunities ORDER BY ts")]
    except sqlite3.OperationalError:
        return []


def report(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        all_rows = []
        for sport, family in _FAMILIES:
            all_rows.extend(_read_evals(conn, sport, family))
        all_rows.extend(_read_tennis_evals(conn))
        opps = _read_opportunities(conn)
    finally:
        conn.close()

    if not all_rows:
        print("No +EV eval tables have data yet - run `python -m bot.ev_main` first.")
        return

    cycles = sorted({r["ts"] for r in all_rows})
    span_s = cycles[-1] - cycles[0] if len(cycles) > 1 else 0.0
    priced = [r for r in all_rows if r["net_edge"] is not None]

    print("=" * 70)
    print("  +EV sharp-book comparison report")
    print("=" * 70)
    print("  !! Sharp consensus is built from real Pinnacle/Circa/BetOnline/")
    print("     Bookmaker data (SportsGameOdds Pro, active since 2026-09-15).")
    print("     A hit here is an UNHEDGED single-sided bet, not a guaranteed")
    print("     arb profit.")
    print("  !! Kalshi \"size\" numbers below are the SAME unverified REST")
    print("     issue bot/report.py already warns about for MLB (see that")
    print("     file's _SIZE_WARNING) - confirmed 2026-09-15 to ALSO affect")
    print("     NFL/CFB spread/total: size-to-open-interest ratios up to")
    print("     ~870,000x, vs under 120x on genuinely liquid Kalshi markets")
    print("     (KXFED/KXHIGHNY, checked directly as a baseline). A huge")
    print("     logged edge on a game/total/spread \"opportunity\" is NOT")
    print("     evidence it's fillable at any real size - this pre-game REST")
    print("     path has no independent size check the way live WebSocket")
    print("     data would; treat every ask SIZE here as unverified, the ask")
    print("     PRICE and the sharp consensus math are unaffected by this.")
    print("  !! A huge edge on a `spread polymarket_us` row, especially at a")
    print("     small n (games 4+ days out), is very likely a thin/stale ask")
    print("     tick, NOT a matching bug and NOT a real opportunity - traced")
    print("     live 2026-09-16 (team/line/sharp-consensus alignment all")
    print("     confirmed correct; a ~50% sharp fair_prob for a spread cover")
    print("     is the EXPECTED shape of a well-set line, not a red flag) and")
    print("     the specific market had NO live ask moments later. Same")
    print("     thin-quote artifact already established repeatedly on the")
    print("     arb side, now confirmed here too.")
    print(f"  window        {_fmt_ts(cycles[0])}  ->  {_fmt_ts(cycles[-1])}"
          f"   ({_fmt_dur(span_s)})")
    print(f"  cycles        {len(cycles)}")
    print(f"  rows total    {len(all_rows)}  ({len(priced)} had both a live "
          f"venue ask and a sharp consensus)")

    if not priced:
        print("\n  No row ever had both a live venue ask and a sharp consensus "
              "- nothing to score.")
        return

    edges = sorted(r["net_edge"] for r in priced)
    print("\n  net edge (fair_prob - venue_cost, after fees), across all priced rows")
    print(f"    worst {edges[0]:+.3f}   median {statistics.median(edges):+.3f}   "
          f"best {edges[-1]:+.3f}")
    for lvl in LEVELS:
        n = sum(1 for e in edges if e >= lvl)
        label = "break-even" if lvl == 0 else f">= {lvl:.2f}"
        bar = "#" * round(40 * n / len(edges))
        print(f"    edge {label:>10}: {n:5d} rows ({100 * n / len(edges):4.1f}%) {bar}")

    best = max(priced, key=lambda r: r["net_edge"])
    print(f"\n  best single observation: {best['sport']} {best['family']} "
          f"{best['match_key']} ({best['venue']})  edge {best['net_edge']:+.3f}  "
          f"n_books={best['n_books']}  ({_fmt_ts(best['ts'])})")

    print("\n  per (sport, family, venue) breakdown")
    groups = defaultdict(list)
    for r in priced:
        groups[(r["sport"], r["family"], r["venue"])].append(r)
    for (sport, family, venue), rows in sorted(groups.items()):
        row_edges = [r["net_edge"] for r in rows]
        clean = sum(1 for r in rows if not r["flags"])
        print(f"    {sport:<4} {family:<7} {venue:<14}  n={len(rows):5d}  "
              f"median={statistics.median(row_edges):+.3f}  "
              f"best={max(row_edges):+.3f}  clean(no flags)={clean}/{len(rows)}")

    print(f"\n  opportunities logged (cleared MIN_EV_EDGE={config.MIN_EV_EDGE}): "
          f"{len(opps)}")
    for o in opps[:20]:
        print(f"    {_fmt_ts(o['ts'])}  {o['sport']:<4} {o['family']:<7} "
              f"{o['venue']:<14} {o['match_key']}  {o['outcome']} @ {o['ask']:.3f}  "
              f"fair={o['fair_prob']:.3f}  n_books={o['n_books']}  "
              f"edge={o['net_edge']:+.3f}")
    if len(opps) > 20:
        print(f"    ... and {len(opps) - 20} more")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=config.DB_PATH)
    args = parser.parse_args()
    report(args.db)


if __name__ == "__main__":
    main()
