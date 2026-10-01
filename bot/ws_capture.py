"""
Analyze a `bot.kalshi_ws` JSONL capture.

`python -m bot.kalshi_ws` writes one line every time a market's top of book
moves: {t, ticker, event, yes_ask_c, yes_ask_qty, yes_bid_c, ladder, seq}.
This reads those files back and answers the question the 6-second REST run
could not:

  * How often does the Kalshi book actually move during a live game?
  * When the ask jumps, does it STICK or snap back within a few seconds?
    (a move that reverts before the next REST poll is invisible to the
    REST bot — and if the "cheap" side keeps snapping back, the fat
    cross-venue gaps we saw are stale quotes, not fillable liquidity)
  * How deep is the top of book — is there size to actually hit?

Usage:
    python -m bot.ws_capture data/kalshi_ws_20260910.jsonl
    python -m bot.ws_capture data/kalshi_ws_*.jsonl --ticker KXMLBGAME-...
"""

from __future__ import annotations

import glob
import json
import statistics
import sys
from collections import defaultdict

# A price move that reverts within this many seconds would fall between two
# ~6s REST polls — the REST bot would never see it.
REST_POLL_S = 6.0


def load(paths: list[str]) -> list[dict]:
    """Read every JSONL file into one list of records, skipping blank/bad lines."""
    records: list[dict] = []
    for path in paths:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return records


def _percentile(values: list[float], pct: float) -> float | None:
    """Simple nearest-rank percentile (pct in 0..100)."""
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, round(pct / 100 * (len(s) - 1))))
    return s[k]


def _transient_moves(rows: list[dict], window_s: float) -> tuple[int, int]:
    """
    (transient, sustained) count of ask changes. A change at row i is
    'transient' if the ask returns to its pre-change value within window_s
    — and the restoring move is then not counted again — otherwise it is
    'sustained'. So a 50->42->50 round trip inside the window is one
    transient move, not one transient plus one sustained.
    """
    transient = sustained = 0
    skip_until = 0
    for i in range(1, len(rows)):
        if i < skip_until:
            continue
        prev = rows[i - 1].get("yes_ask_c")
        cur = rows[i].get("yes_ask_c")
        if cur == prev or prev is None or cur is None:
            continue
        t0 = rows[i]["t"]
        revert_idx = None
        for j in range(i + 1, len(rows)):
            if rows[j]["t"] - t0 > window_s:
                break
            if rows[j].get("yes_ask_c") == prev:
                revert_idx = j
                break
        if revert_idx is not None:
            transient += 1
            skip_until = revert_idx + 1  # don't recount the restoring move
        else:
            sustained += 1
    return transient, sustained


def analyze_ticker(rows: list[dict]) -> dict:
    rows = sorted(rows, key=lambda r: r["t"])
    times = [r["t"] for r in rows]
    span = (times[-1] - times[0]) if len(times) > 1 else 0.0
    gaps = [b - a for a, b in zip(times, times[1:])]

    asks = [r.get("yes_ask_c") for r in rows]
    priced = [a for a in asks if a is not None]
    ask_moves = sum(
        1 for a, b in zip(asks, asks[1:])
        if a is not None and b is not None and a != b
    )
    depths = [r.get("yes_ask_qty") for r in rows if r.get("yes_ask_qty")]
    transient, sustained = _transient_moves(rows, REST_POLL_S)

    return {
        "lines": len(rows),
        "span_s": round(span, 1),
        "gap_median_s": round(statistics.median(gaps), 2) if gaps else None,
        "gap_p10_s": round(_percentile(gaps, 10), 2) if gaps else None,
        "gap_max_s": round(max(gaps), 1) if gaps else None,
        "ask_moves": ask_moves,
        "ask_moves_per_min": round(ask_moves / span * 60, 2) if span else 0.0,
        "ask_min_c": min(priced) if priced else None,
        "ask_max_c": max(priced) if priced else None,
        "depth_median": int(statistics.median(depths)) if depths else 0,
        "depth_p10": int(_percentile(depths, 10)) if depths else 0,
        "transient_ask_moves": transient,
        "sustained_ask_moves": sustained,
        # what fraction of real ask jumps snapped back before a REST poll
        # would have caught them
        "transient_frac": round(transient / (transient + sustained), 2)
        if (transient + sustained) else None,
    }


def analyze(records: list[dict]) -> dict:
    by_ticker: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        if "t" in r and "ticker" in r:
            by_ticker[r["ticker"]].append(r)

    per = {tk: analyze_ticker(rows) for tk, rows in by_ticker.items()}
    times = [r["t"] for r in records if "t" in r]
    return {
        "tickers": len(per),
        "total_lines": len(records),
        "capture_span_s": round(max(times) - min(times), 1) if len(times) > 1 else 0.0,
        "per_ticker": per,
    }


def _fast_movers(per_ticker: dict, min_moves: int = 10) -> list[tuple[str, dict]]:
    """Markets whose median time between book moves is under the REST poll."""
    out = [
        (tk, s) for tk, s in per_ticker.items()
        if s["ask_moves"] >= min_moves
        and s["gap_median_s"] is not None
        and s["gap_median_s"] < REST_POLL_S
    ]
    return sorted(out, key=lambda kv: kv[1]["ask_moves"], reverse=True)


def format_report(summary: dict) -> str:
    per = summary["per_ticker"]
    L: list[str] = []
    L.append("=" * 66)
    L.append("  kalshi ws capture analysis")
    L.append("=" * 66)
    L.append(f"  markets      {summary['tickers']}")
    L.append(f"  book moves   {summary['total_lines']} lines")
    L.append(f"  span         {summary['capture_span_s'] / 60:.1f} min")
    L.append("")

    active = {tk: s for tk, s in per.items() if s["ask_moves"] > 0}
    L.append(f"  {len(active)} / {len(per)} markets had the ask move at all")
    if not active:
        L.append("  (nothing moved — capture a live game, not a quiet window)")
        return "\n".join(L)

    fast = _fast_movers(per)
    L.append("")
    L.append(f"  fast movers (median gap < {REST_POLL_S:.0f}s, >=10 ask moves): "
             f"{len(fast)}")
    for tk, s in fast[:12]:
        L.append(
            f"    {tk[-22:]:22}  {s['ask_moves']:4} moves  "
            f"med gap {s['gap_median_s']:5.1f}s  "
            f"depth ~{s['depth_median']:>5}  "
            f"snap-back {s['transient_frac']!s:>4}  "
            f"range {s['ask_min_c']}-{s['ask_max_c']}c")

    all_t = [s["transient_ask_moves"] for s in per.values()]
    all_s = [s["sustained_ask_moves"] for s in per.values()]
    tot = sum(all_t) + sum(all_s)
    L.append("")
    if tot:
        L.append(
            f"  across all markets: {sum(all_t)}/{tot} ask jumps "
            f"({sum(all_t) / tot * 100:.0f}%) snapped back within "
            f"{REST_POLL_S:.0f}s (invisible to REST polling)")
    busiest = max(per.items(), key=lambda kv: kv[1]["ask_moves"])
    L.append(f"  busiest market: {busiest[0]}  "
             f"({busiest[1]['ask_moves']} ask moves in "
             f"{busiest[1]['span_s'] / 60:.0f} min)")

    L.append("")
    L.append("-" * 66)
    L.append("  read: many fast movers with LOW snap-back  -> real, catchable")
    L.append("        in-game moves; streaming would beat REST here.")
    L.append("        few movers, or HIGH snap-back        -> quotes churn but")
    L.append("        don't hold; the fat gaps are stale, not fillable.")
    L.append("-" * 66)
    return "\n".join(L)


def main(argv: list[str]) -> None:
    args = [a for a in argv if not a.startswith("--")]
    only = None
    for a in argv:
        if a.startswith("--ticker="):
            only = a.split("=", 1)[1]

    paths: list[str] = []
    for pattern in args:
        paths.extend(sorted(glob.glob(pattern)))
    if not paths:
        print("no capture files matched; pass e.g. data/kalshi_ws_*.jsonl")
        return

    records = load(paths)
    if only:
        records = [r for r in records if r.get("ticker") == only]
    print(f"loaded {len(records)} records from {len(paths)} file(s)")
    print(format_report(analyze(records)))


if __name__ == "__main__":
    main(sys.argv[1:])
