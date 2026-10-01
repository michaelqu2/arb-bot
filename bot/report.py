"""
Read the dry-run database and report, honestly, whether Kalshi <->
Polymarket US MLB arbitrage looks real: how close the markets get to a
profitable pair, how often, for how long, and with how much size behind
the quote.

    python -m bot.report [--db data/arb_bot.db]

Everything here is derived from `game_evals` — one row per matched game per
poll cycle, written by bot/main.py. `net_edge` is profit per $1 pair after
estimated fees, and is usually negative; the question is how often and how
far it goes positive.
"""

import argparse
import sqlite3
import statistics
from collections import defaultdict
from datetime import datetime

from . import config

# net_edge thresholds to bucket against
LEVELS = [0.0, 0.01, 0.02, round(config.MIN_ARB_EDGE, 4)]

# Every "Kalshi size" number in this report comes from the REST API's
# yes_ask_size_fp field. Found live 2026-09-11/12: for MLB markets
# specifically, this field can be wildly larger than the market's own
# open_interest_fp - up to ~1,000,000x in observed cases - while every
# other Kalshi category checked (NFL, NBA, Fed, CPI, weather) looks
# completely normal. Confirmed NOT a bug in this code: the number matches
# the real REST orderbook's resting quantity at that exact price level
# to the decimal. Most likely explanation: this environment's MLB markets
# carry synthetic/seeded liquidity that doesn't represent real fillable
# depth. bot/live_detector.py's WebSocket-derived sizes do NOT show this
# problem and should be trusted instead - see CLAUDE.md's report.py bullet.
_SIZE_WARNING = (
    "  !! Kalshi \"size\" numbers below are UNVERIFIED for MLB (known\n"
    "     REST API issue, not a bug here - see CLAUDE.md). Do not treat them\n"
    "     as real fillable depth; trust bot/live_detector.py's live sizes instead."
)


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


def _episodes(by_game: dict, threshold: float) -> list:
    """Maximal runs of consecutive cycles where a game's net_edge >= threshold."""
    out = []
    for game_key, items in by_game.items():
        run, expect_idx = [], None
        for idx, row in sorted(items):
            hit = row["net_edge"] is not None and row["net_edge"] >= threshold
            if hit and (expect_idx is None or idx == expect_idx):
                run.append(row)
                expect_idx = idx + 1
            else:
                if run:
                    out.append(_episode(game_key, run))
                run = [row] if hit else []
                expect_idx = (idx + 1) if hit else None
        if run:
            out.append(_episode(game_key, run))
    return out


def _episode(game_key: str, run: list) -> dict:
    edges = [r["net_edge"] for r in run]
    sizes = [r["kalshi_ask_size"] for r in run if r["kalshi_ask_size"] is not None]
    return {
        "game_key": game_key,
        "cycles": len(run),
        "start_ts": run[0]["ts"],
        "end_ts": run[-1]["ts"],
        "duration_s": run[-1]["ts"] - run[0]["ts"],
        "peak_edge": max(edges),
        "peak_kalshi_size": max(sizes) if sizes else None,
        "tradeable_throughout": all(r["tradeable"] for r in run),
    }


def _widest_team(row):
    """(gap, cheaper_ask) for the team the two venues disagree on most."""
    pairs = [(row["kalshi_away_ask"], row["pmus_away_ask"]),
             (row["kalshi_home_ask"], row["pmus_home_ask"])]
    cands = [(abs(a - b), min(a, b)) for a, b in pairs
             if a is not None and b is not None]
    return max(cands) if cands else (None, None)


def _team_gap(row) -> float | None:
    return _widest_team(row)[0]


def _disagreement_windows(rows_by_game: dict, gap_threshold: float) -> list:
    """
    A window = a contiguous run of cycles where a game's largest per-team
    ask gap exceeds gap_threshold. For each, work out whether it
    CONVERGED (a later cycle for that game agreed again → real lagging
    book) or PERSISTED / is unresolved (ran to the game's last cycle →
    stale quote or structural), and whether the cheaper quote actually
    moved during it (moved → live-but-lagging; frozen → stale).
    """
    windows = []
    for game_key, rows in rows_by_game.items():
        rows = sorted(rows, key=lambda r: r["ts"])
        i = 0
        while i < len(rows):
            if (_team_gap(rows[i]) or 0) <= gap_threshold:
                i += 1
                continue
            j = i
            while j < len(rows) and (_team_gap(rows[j]) or 0) > gap_threshold:
                j += 1
            run = rows[i:j]
            after = rows[j:]
            converged = any((_team_gap(r) or 0) <= gap_threshold for r in after)
            # did the cheaper quote on the *disagreeing* team actually move?
            cheap_side_vals = {round(_widest_team(r)[1], 4) for r in run
                               if _widest_team(r)[1] is not None}
            edges = [r["net_edge"] for r in run if r["net_edge"] is not None]
            sizes = [r["kalshi_ask_size"] for r in run if r["kalshi_ask_size"]]
            windows.append({
                "game_key": game_key,
                "cycles": len(run),
                "duration_s": run[-1]["ts"] - run[0]["ts"],
                "converged": converged,
                "cheap_side_moved": len(cheap_side_vals) > 1,
                "in_game": any(r["game_period"] for r in run),
                "peak_edge": max(edges) if edges else None,
                "peak_kalshi_size": max(sizes) if sizes else None,
                "went_gross_positive": any(
                    r["combined_cost"] is not None and r["combined_cost"] < 1.0
                    for r in run),
            })
            i = j
    return windows


def report(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT ts, game_key, game_period, net_edge, combined_cost, "
            "est_fees, kalshi_ask, pmus_ask, kalshi_ask_size, kalshi_away_ask, "
            "kalshi_home_ask, pmus_away_ask, pmus_home_ask, tradeable, flags "
            "FROM game_evals ORDER BY ts")]
    except sqlite3.OperationalError:
        print("No game_evals table yet - run `python -m bot.main` first.")
        return
    finally:
        conn.close()

    if not rows:
        print("game_evals is empty - the bot hasn't completed a cycle yet.")
        return

    cycles = sorted({r["ts"] for r in rows})
    cycle_idx = {ts: i for i, ts in enumerate(cycles)}
    by_game = defaultdict(list)
    for r in rows:
        by_game[r["game_key"]].append((cycle_idx[r["ts"]], r))

    span_s = cycles[-1] - cycles[0]
    priced = [r for r in rows if r["net_edge"] is not None]

    print("=" * 66)
    print("  arb-bot dry-run report")
    print("=" * 66)
    print(_SIZE_WARNING)
    print(f"  window        {_fmt_ts(cycles[0])}  ->  {_fmt_ts(cycles[-1])}"
          f"   ({_fmt_dur(span_s)})")
    print(f"  cycles        {len(cycles)}"
          + (f"   (~{span_s / max(len(cycles) - 1, 1):.0f}s apart)"
             if len(cycles) > 1 else ""))
    print(f"  games seen    {len(by_game)} distinct, "
          f"{len(rows) / len(cycles):.1f} matched per cycle on average")
    print(f"  priced rows   {len(priced)} / {len(rows)} had a live ask on both legs")

    if not priced:
        print("\n  No game ever had a live ask on both venues at once - nothing to score.")
        return

    edges = sorted(r["net_edge"] for r in priced)
    print("\n  net edge per $1 pair (after estimated fees), across all priced rows")
    print(f"    worst {edges[0]:+.3f}   median {statistics.median(edges):+.3f}   "
          f"best {edges[-1]:+.3f}")
    for lvl in LEVELS:
        n = sum(1 for e in edges if e >= lvl)
        label = "break-even" if lvl == 0 else f">= {lvl:.2f}"
        bar = "#" * round(40 * n / len(edges))
        print(f"    edge {label:>10}: {n:5d} rows ({100 * n / len(edges):4.1f}%) {bar}")

    best = max(priced, key=lambda r: r["net_edge"])
    print(f"\n  best single observation: {best['game_key']}  "
          f"edge {best['net_edge']:+.3f}  ({_fmt_ts(best['ts'])}), "
          f"Kalshi size {best['kalshi_ask_size']}")

    for lvl in (0.0, LEVELS[-1]):
        eps = _episodes(by_game, lvl)
        tag = "positive" if lvl == 0 else f"edge >= {lvl:.2f} (executable)"
        print(f"\n  episodes with {tag}: {len(eps)}")
        if not eps:
            continue
        durs = sorted(e["duration_s"] for e in eps)
        cyc = sorted(e["cycles"] for e in eps)
        print(f"    duration:  median {_fmt_dur(statistics.median(durs))}, "
              f"max {_fmt_dur(durs[-1])}   "
              f"(cycles: median {statistics.median(cyc):.0f}, max {cyc[-1]})")
        one_cycle = sum(1 for c in cyc if c == 1)
        print(f"    {one_cycle}/{len(eps)} lasted a single cycle "
              f"(gone within one poll interval)")
        if lvl > 0:
            sizes = [e["peak_kalshi_size"] for e in eps
                     if e["peak_kalshi_size"] is not None]
            if sizes:
                small = sum(1 for s in sizes if s < 10)
                print(f"    Kalshi size at peak: median {statistics.median(sizes):.0f} "
                      f"contracts, {small}/{len(sizes)} under 10")
            clean = sum(1 for e in eps if e["tradeable_throughout"])
            print(f"    {clean}/{len(eps)} were un-flagged (actually actionable) "
                  f"for their whole run")
            for e in sorted(eps, key=lambda e: -e["peak_edge"])[:5]:
                print(f"      {e['game_key']:24} peak {e['peak_edge']:+.3f}  "
                      f"{_fmt_dur(e['duration_s'])}  "
                      f"size {e['peak_kalshi_size']}  "
                      f"{'clean' if e['tradeable_throughout'] else 'flagged'}")

    # --- venue-disagreement windows: the lagging-book hypothesis ---------
    rows_by_game = defaultdict(list)
    for r in rows:
        rows_by_game[r["game_key"]].append(r)
    wins = _disagreement_windows(rows_by_game, config.MAX_VENUE_ASK_GAP)
    profitable = [w for w in wins if w["peak_edge"] is not None and w["peak_edge"] > 0]

    print(f"\n  venue-disagreement windows (per-team ask > "
          f"{config.MAX_VENUE_ASK_GAP * 100:.0f}c apart): {len(wins)}  "
          f"[{sum(1 for w in wins if w['in_game'])} in-game]")
    if wins:
        conv = sum(1 for w in wins if w["converged"])
        print(f"    {conv}/{len(wins)} converged (venues re-agreed -> real lag), "
              f"the rest persisted or ran to game end")
        print(f"    {len(profitable)} had a positive net edge at peak "
              f"(a would-be arb after fees)")
    if profitable:
        cv = [w for w in profitable if w["converged"]]
        live = [w for w in cv if w["cheap_side_moved"]]
        durs = sorted(w["duration_s"] for w in cv)
        print(f"    of those: {len(cv)} converged, {len(live)} with the cheap "
              f"quote actually moving during the window (live, not frozen)")
        if durs:
            catchable = sum(1 for d in durs
                            if d > (span_s / max(len(cycles) - 1, 1)))
            print(f"    converged+profitable duration: median "
                  f"{_fmt_dur(statistics.median(durs))}, max {_fmt_dur(durs[-1])}; "
                  f"{catchable}/{len(durs)} outlasted one poll interval")
        for w in sorted(profitable, key=lambda w: -(w["peak_edge"] or 0))[:6]:
            print(f"      {w['game_key']:24} peak {w['peak_edge']:+.3f}  "
                  f"{_fmt_dur(w['duration_s'])}  "
                  f"{'converged' if w['converged'] else 'persisted '}  "
                  f"{'live' if w['cheap_side_moved'] else 'frozen'}  "
                  f"{'in-game' if w['in_game'] else 'pre-game'}  "
                  f"size {w['peak_kalshi_size']}")

    print("\n" + "-" * 66)
    executable = _episodes(by_game, LEVELS[-1])
    clean_exec = [e for e in executable if e["tradeable_throughout"]]
    real_lag = [w for w in profitable if w["converged"] and w["cheap_side_moved"]]
    if clean_exec:
        print(f"  Verdict: {len(clean_exec)} clean executable episode(s) - both")
        print("  venues agreed AND a real edge. Check DURATION above, but do NOT")
        print("  trust the SIZE numbers as-is (see the warning at the top) -")
        print("  cross-check against a live WebSocket size before believing this.")
    elif real_lag:
        print(f"  Verdict: no clean arb, but {len(real_lag)} lagging-book window(s)")
        print("  converged with a live cheap quote - the lag arb may be real.")
        print("  Next: can it be detected + both legs filled inside that window?")
    else:
        print("  Verdict: no clean arb and no convergent lagging-book window with")
        print("  a live quote. Keep collecting, or the edge isn't there after fees.")
    print("-" * 66)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=config.DB_PATH)
    report(ap.parse_args().db)


if __name__ == "__main__":
    main()
