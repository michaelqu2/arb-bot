"""
Experiment tool, added 2026-09-16 (Michael: "run experiment on which sharp
book to use. sometimes you dont need all of them to increase the volumn of
trade avaible"). Tests every non-empty subset of bot/sharp_ingest.py's
SHARP_BOOKS (pinnacle/circa/betonline/bookmakereu) against the SAME
already-fetched live event data (one API sweep per sport, not one per
subset — SportsGameOdds returns every book's odds in `byBookmaker` on a
single event fetch regardless of which books SHARP_BOOKS names; the
subsets only change which of those already-downloaded books the LOCAL
devig/consensus math in bot/sharp_ingest.py._consensus() is allowed to
use), and reports, per (sport, family) and per subset:

  - records: how many (game/outcome-pair) records get created AT ALL —
    this only needs >=1 of the subset's books to have quoted, so a
    SMALLER subset can only ever match or UNDERCUT a larger one here
    (dropping a book can never invent a quote that book itself would
    have supplied). This is the mechanical ceiling on "how many bets
    could ever be considered."
  - actionable (n_books>=2): how many of those records clear
    config.MIN_SHARP_BOOKS_FOR_CONFIDENCE (2) — the real gate, since
    bot/ev_matcher.py's sharp_flags() flags anything under that, and
    bot/ev_executor.py refuses to touch a flagged match. THIS is "volume
    of trade available" in the sense that actually matters — a record
    that exists but never reaches 2 books is logged, never traded.

Michael's hypothesis (you don't always need all 4 books) is checked two
ways: (1) does a smaller, more RELIABLE subset (e.g. just the 2 books
that post earliest/most often) reach the actionable bucket on nearly as
many games as the full 4, meaning bookmakereu's marginal contribution is
small and its absence/lateness isn't costing much; (2) conversely,
whether the full 4-book "any 2 of 4" threshold is mechanically ALWAYS
>= any smaller subset's "both of these 2 must post" threshold (it is,
by construction — a smaller subset is a strict constraint on which
pairs count) — so the actual, useful question isn't "which subset is
BEST" but "how much of the full set's actionable volume does each
smaller subset already capture", which tells you whether it's safe to
simplify/weight toward fewer books without giving up real volume.

python -m bot.sharp_book_coverage
"""

from __future__ import annotations

import itertools
import time
from collections import defaultdict

from . import sharp_ingest as si
from . import sharp_odds_client as sgo

ALL_BOOKS = si.SHARP_BOOKS  # ("pinnacle", "circa", "betonline", "bookmakereu")

_SPORTS = ("nfl", "cfb")
_TENNIS_SPORTS = ("tennis_atp", "tennis_wta")


def _all_subsets(books):
    out = []
    for r in range(1, len(books) + 1):
        out.extend(itertools.combinations(books, r))
    return out


def _tally_moneyline(events, sport, subset, stats):
    for event in events:
        game, reject = si.normalize_sharp_moneyline(event, sport, books=subset)
        if game is not None:
            n = min(q.n_books for q in game.sides.values())
            stats["records"] += 1
            if n >= 2:
                stats["actionable"] += 1
        elif reject is not None and "no book quoted" in reject.reason:
            stats["book_reject"] += 1


def _tally_total(events, sport, subset, stats):
    for event in events:
        rec, reject = si.normalize_sharp_total(event, sport, books=subset)
        if rec is not None:
            n = min(q.n_books for q in rec.sides.values())
            stats["records"] += 1
            if n >= 2:
                stats["actionable"] += 1
        elif reject is not None and "no book quoted" in reject.reason:
            stats["book_reject"] += 1


def _tally_spread(events, sport, subset, stats):
    for event in events:
        recs, rejects = si.normalize_sharp_spreads(event, sport, books=subset)
        for rec in recs:
            n = min(q.n_books for q in rec.sides.values())
            stats["records"] += 1
            if n >= 2:
                stats["actionable"] += 1
        for rej in rejects:
            if "no book quoted" in rej.reason:
                stats["book_reject"] += 1


def _tally_tennis_match(events, sport, subset, stats):
    for event in events:
        match, reject = si.normalize_sharp_tennis_match(event, sport, books=subset)
        if match is not None:
            n = min(q.n_books for q in match.sides.values())
            stats["records"] += 1
            if n >= 2:
                stats["actionable"] += 1
        elif reject is not None and "no book quoted" in reject.reason:
            stats["book_reject"] += 1


_TALLY_FN = {
    "moneyline": _tally_moneyline,
    "total": _tally_total,
    "spread": _tally_spread,
    "match": _tally_tennis_match,
}


def run():
    subsets = _all_subsets(ALL_BOOKS)
    print(f"Testing {len(subsets)} non-empty subsets of {ALL_BOOKS}\n")

    results = {}  # (sport, family) -> {subset: stats}

    # NFL/CFB: moneyline, total, spread
    for sport in _SPORTS:
        t0 = time.time()
        events = list(sgo.iter_events(sport, odds_available=True))
        print(f"[{sport}] fetched {len(events)} events in {time.time()-t0:.1f}s")
        for family in ("moneyline", "total", "spread"):
            fn = _TALLY_FN[family]
            per_subset = {}
            for subset in subsets:
                stats = defaultdict(int)
                fn(events, sport, subset, stats)
                per_subset[subset] = dict(stats)
            results[(sport, family)] = per_subset

    # Tennis: match winner only (the only +EV family built for tennis)
    for sport in _TENNIS_SPORTS:
        t0 = time.time()
        events = list(sgo.iter_events(sport, odds_available=True))
        print(f"[{sport}] fetched {len(events)} events in {time.time()-t0:.1f}s")
        per_subset = {}
        for subset in subsets:
            stats = defaultdict(int)
            _tally_tennis_match(events, sport, subset, stats)
            per_subset[subset] = dict(stats)
        results[(sport, "match")] = per_subset

    print()
    _report(results)
    return results


def _fmt_subset(subset):
    abbrev = {"pinnacle": "PIN", "circa": "CIR", "betonline": "BOL", "bookmakereu": "BME"}
    return "+".join(abbrev[b] for b in subset)


def _report(results):
    full = tuple(ALL_BOOKS)

    for (sport, family), per_subset in results.items():
        full_stats = per_subset[full]
        full_actionable = full_stats.get("actionable", 0)
        print(f"=== {sport} {family} (full 4-book set: "
              f"{full_stats.get('records', 0)} records, "
              f"{full_actionable} actionable [>=2 books]) ===")
        # Sort subsets by actionable count desc, show size-1..4 breakdown
        rows = []
        for subset, stats in per_subset.items():
            rec = stats.get("records", 0)
            act = stats.get("actionable", 0)
            pct_of_full = (100.0 * act / full_actionable) if full_actionable else 0.0
            rows.append((len(subset), -act, subset, rec, act, pct_of_full))
        rows.sort()
        for size, _, subset, rec, act, pct in rows:
            print(f"  size={size}  {_fmt_subset(subset):16s}  "
                  f"records={rec:4d}  actionable={act:4d}  "
                  f"({pct:5.1f}% of full-4 actionable)")
        print()

    # Cross-family: single-book coverage ranking (how often is EACH lone
    # book present at all, i.e. records with that single-book subset)
    print("=== per-book SOLO coverage (records with just that one book) ===")
    solo_totals = defaultdict(int)
    for (sport, family), per_subset in results.items():
        for book in ALL_BOOKS:
            solo_totals[book] += per_subset[(book,)].get("records", 0)
    for book, n in sorted(solo_totals.items(), key=lambda kv: -kv[1]):
        print(f"  {book:12s}  {n:5d} total records across all sports/families")

    # Best PAIR by actionable volume, aggregated across everything
    print("\n=== per-pair actionable volume, aggregated across all sports/families ===")
    pair_totals = defaultdict(int)
    full_actionable_total = 0
    for (sport, family), per_subset in results.items():
        full_actionable_total += per_subset[full].get("actionable", 0)
        for pair in itertools.combinations(ALL_BOOKS, 2):
            pair_totals[pair] += per_subset[pair].get("actionable", 0)
    for pair, n in sorted(pair_totals.items(), key=lambda kv: -kv[1]):
        pct = (100.0 * n / full_actionable_total) if full_actionable_total else 0.0
        print(f"  {_fmt_subset(pair):16s}  actionable={n:5d}  "
              f"({pct:5.1f}% of the full-4-book total actionable volume)")
    print(f"\n  (full 4-book total actionable volume: {full_actionable_total})")


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.WARNING)
    run()
