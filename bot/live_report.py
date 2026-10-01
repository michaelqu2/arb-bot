"""
Summarize a bot.live_detector event log after a live-game run.

`bot/live_detector.py` logs each window as it happens (immediate, for
watching live) and appends the same events to
`data/live_windows_<date>.jsonl`. This is the after-the-fact digest —
the same two-step pattern every other tool here follows (bot/report.py,
bot/ws_capture.py, bot/ws_crosscheck.py): run live, then summarize.

A "close" event already carries everything about its window (game_key,
duration_s, peak_edge, the peak combo's prices and Kalshi size, flags) —
`live_detector.LiveGame.recompute()` fills a close event from
`window_peak_combo`, the best combo seen anywhere in the window, not just
the closing prices. "open" events are only needed to detect windows still
running when the log ends (no matching close yet).

Usage:
    python -m bot.live_report data/live_windows_*.jsonl
"""

from __future__ import annotations

import glob
import sys

from . import config
from .ws_capture import load


def summarize(records: list[dict]) -> dict:
    """
    Split events into closed windows (each a "close" record, complete on
    its own) and windows still open when the log ends (from a leftover
    "open" record with no matching "close").
    """
    pending_open: dict[str, dict] = {}
    closed: list[dict] = []
    last_t = 0.0

    for r in records:
        gk = r.get("game_key")
        t = r.get("t")
        if t is not None:
            last_t = max(last_t, t)
        if gk is None:
            continue
        if r.get("kind") == "open":
            pending_open[gk] = r
        elif r.get("kind") == "close":
            pending_open.pop(gk, None)
            closed.append(r)

    still_open = []
    for gk, r in pending_open.items():
        still_open.append({
            **r,
            "duration_so_far_s": round(last_t - r["t"], 1) if r.get("t") is not None else None,
        })

    return {"closed": closed, "still_open": still_open, "last_t": last_t}


def format_report(summary: dict) -> str:
    closed = summary["closed"]
    still_open = summary["still_open"]
    L = ["=" * 66, "  live detector run report", "=" * 66]

    if not closed and not still_open:
        L.append("\n  no windows ever opened - nothing cleared "
                 f"MIN_ARB_EDGE ({config.MIN_ARB_EDGE:.3f}) the whole run.")
        return "\n".join(L)

    L.append(f"\n  {len(closed)} closed window(s), {len(still_open)} still "
             "open when the log ends")

    if closed:
        total_s = sum(w.get("duration_s") or 0 for w in closed)
        best = max(closed, key=lambda w: w.get("peak_edge") or float("-inf"))
        L.append(f"  total time above threshold: {total_s:.1f}s across all games")
        L.append(f"  biggest window: {best['game_key']}  peak {best.get('peak_edge'):+.3f}  "
                 f"dur {best.get('duration_s'):.1f}s  "
                 f"kalshi_size ~{best.get('kalshi_ask_size')}"
                 f"{'  [FLAGGED]' if best.get('flags') else ''}")

        L.append("\n  all closed windows (largest peak first):")
        for w in sorted(closed, key=lambda w: w.get("peak_edge") or float("-inf"),
                        reverse=True):
            flag_tag = "  [FLAGGED]" if w.get("flags") else ""
            L.append(
                f"    {w['game_key']:26} peak {w.get('peak_edge'):+.3f}  "
                f"dur {w.get('duration_s', 0):6.1f}s  "
                f"{w.get('leg_1_price')} + {w.get('leg_2_price')}  "
                f"kalshi_size ~{w.get('kalshi_ask_size')!s:>8}{flag_tag}")

    if still_open:
        L.append("\n  still open when the log ends (may have continued past capture):")
        for w in still_open:
            flag_tag = "  [FLAGGED]" if w.get("flags") else ""
            L.append(
                f"    {w['game_key']:26} edge {w.get('net_edge'):+.3f}  "
                f"open {w.get('duration_so_far_s', 0):6.1f}s so far  "
                f"kalshi_size ~{w.get('kalshi_ask_size')!s:>8}{flag_tag}")

    return "\n".join(L)


def main(argv: list[str]) -> None:
    paths: list[str] = []
    for pattern in argv:
        paths.extend(sorted(glob.glob(pattern)))
    if not paths:
        print("no log files matched; pass e.g. data/live_windows_*.jsonl")
        return

    records = load(paths)
    print(f"loaded {len(records)} events from {len(paths)} file(s)")
    print(format_report(summarize(records)))


if __name__ == "__main__":
    main(sys.argv[1:])
