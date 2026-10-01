"""
Dynamic recalibration of the book-confidence thresholds, added 2026-09-21
(Michael: "dont keep it stale. keep adapting based on the results and how
it works. This should be dynamic.") - a direct follow-up to bot/
ev_matcher.py's sharp_flags() redesign the same day, which replaced a
blunt "n_books >= N" floor with two forward-looking, UN-backtested design
choices (EV_SINGLE_BOOK_MIN_EDGE, EV_MAX_BOOK_DISAGREEMENT). Rather than
leave those as static config.py constants that never change again, this
module periodically re-derives them from real resolved bets and writes
the live-adjusted value to bot/db.py's ev_dynamic_params table, which
bot/ev_matcher.py reads through (with a short in-process cache - see that
module) instead of ever reading the config.py constant directly.

Deliberately CONSERVATIVE, matching this project's own established style
for anything that governs real money (see bot/ev_scanner.compute_trade_
size()'s explicit rejection of unclamped Kelly sizing for the identical
reason): a single recalibration pass never jumps straight to whatever the
raw analysis suggests. It (1) requires a minimum sample size per bucket
before touching anything (MIN_SAMPLE_SIZE) - a value change from noise is
worse than no change, (2) moves only a bounded FRACTION of the way toward
the suggested value each pass (STEP_FRACTION), so it takes several
recalibration cycles to reach a big correction, giving a chance to notice
and intervene if something looks wrong, and (3) clamps the result to a
sane absolute range (_SINGLE_BOOK_EDGE_BOUNDS / _DISAGREEMENT_BOUNDS) so
a bad analysis pass can never produce a nonsensical live threshold (e.g.
a negative edge requirement, or a disagreement cap so loose it accepts
anything).

python -m bot.ev_recalibrate runs one pass by hand; bot/ev_main.py's own
loop calls recalibrate() automatically on its own cadence (config.
EV_RECALIBRATE_INTERVAL_SECONDS), the same pattern already established
for bot/ev_bet_analysis.resolve_pending().
"""

from __future__ import annotations

import logging

from . import config, db

log = logging.getLogger("arb_bot.ev_recalibrate")

MIN_SAMPLE_SIZE = 15
STEP_FRACTION = 0.3

_SINGLE_BOOK_EDGE_BOUNDS = (0.05, 0.40)
_DISAGREEMENT_BOUNDS = (0.03, 0.20)

# Candidate thresholds tried for each parameter - coarse, deliberately
# not a fine-grained search over noisy small-sample data.
_SINGLE_BOOK_EDGE_CANDIDATES = [0.10, 0.15, 0.20, 0.25, 0.30, 0.35]
_DISAGREEMENT_CANDIDATES = [0.04, 0.06, 0.08, 0.10, 0.12, 0.15, 0.18]


def _roi(fills: list[dict]) -> float | None:
    staked = sum(f["size_dollars"] for f in fills)
    if staked <= 0:
        return None
    pnl = sum(f["realized_pnl"] or 0.0 for f in fills)
    return pnl / staked


def _best_threshold(fills: list[dict], field: str, candidates: list[float],
                    current: float, bounds: tuple) -> tuple:
    """
    Among `candidates`, find the LOWEST threshold T such that {fills with
    field-value >= T} has both a positive ROI and at least MIN_SAMPLE_SIZE
    fills - the loosest (most permissive) threshold the data actually
    supports, not the tightest. Returns (suggested_value, sample_size_used)
    - suggested_value is `current` (a no-op) if nothing qualifies.
    """
    for t in sorted(candidates):
        sub = [f for f in fills if f[field] is not None and f[field] >= t]
        if len(sub) < MIN_SAMPLE_SIZE:
            continue
        roi = _roi(sub)
        if roi is not None and roi > 0:
            clamped = max(bounds[0], min(bounds[1], t))
            return clamped, len(sub)
    return current, 0


def _step_toward(current: float, suggested: float) -> float:
    return current + STEP_FRACTION * (suggested - current)


def recalibrate() -> dict:
    """
    One recalibration pass over every real (dry_run=0) resolved ev_fill.
    Returns a summary dict for the caller to log - mirrors bot/ev_bet_
    analysis.resolve_pending()'s own return-a-summary-don't-print-here
    convention, so bot/ev_live.py or a scheduled job could call this
    silently too.
    """
    real = [f for f in db.list_resolved_ev_fills() if not f["dry_run"]]
    summary = {"single_book": None, "disagreement": None}

    single_book_fills = [f for f in real if f["n_books"] == 1]
    if len(single_book_fills) >= MIN_SAMPLE_SIZE:
        current = db.get_dynamic_param(
            "EV_SINGLE_BOOK_MIN_EDGE", config.EV_SINGLE_BOOK_MIN_EDGE)
        # These fills all cleared whatever EV_SINGLE_BOOK_MIN_EDGE was in
        # effect at decision time - the apparent edge is |fair_prob-ask|,
        # the same quantity sharp_flags() itself computes.
        for f in single_book_fills:
            f["_edge_estimate"] = abs(f["fair_prob"] - f["ask"])
        suggested, n = _best_threshold(
            single_book_fills, "_edge_estimate", _SINGLE_BOOK_EDGE_CANDIDATES,
            current, _SINGLE_BOOK_EDGE_BOUNDS)
        new_value = _step_toward(current, suggested)
        db.set_dynamic_param(
            "EV_SINGLE_BOOK_MIN_EDGE", new_value, len(single_book_fills),
            note=f"suggested={suggested:.3f} from n={n} qualifying fills "
                f"(of {len(single_book_fills)} single-book total), "
                f"stepped {current:.3f} -> {new_value:.3f}")
        summary["single_book"] = {
            "n": len(single_book_fills), "current": current,
            "suggested": suggested, "new_value": new_value}
        log.info("Recalibrated EV_SINGLE_BOOK_MIN_EDGE: %.3f -> %.3f "
                "(suggested %.3f from %d qualifying fills, %d total single-book)",
                current, new_value, suggested, n, len(single_book_fills))
    else:
        log.info("Skipping EV_SINGLE_BOOK_MIN_EDGE recalibration - only "
                "%d single-book real resolved fills (need %d)",
                len(single_book_fills), MIN_SAMPLE_SIZE)

    disagreement_fills = [f for f in real if f.get("book_disagreement") is not None]
    if len(disagreement_fills) >= MIN_SAMPLE_SIZE:
        current = db.get_dynamic_param(
            "EV_MAX_BOOK_DISAGREEMENT", config.EV_MAX_BOOK_DISAGREEMENT)
        # Inverted relative to single-book edge: we want the LOWEST cap
        # that still lets a profitable, adequately-sized sample through -
        # i.e. find the largest disagreement value X such that {fills
        # with disagreement <= X} is profitable, searched from the
        # TIGHTEST candidate outward (opposite direction from the
        # single-book search, which loosens outward from the smallest
        # edge).
        best = None
        for t in sorted(_DISAGREEMENT_CANDIDATES):
            sub = [f for f in disagreement_fills if f["book_disagreement"] <= t]
            if len(sub) < MIN_SAMPLE_SIZE:
                continue
            roi = _roi(sub)
            if roi is not None and roi > 0:
                best = (t, len(sub))
                break
        if best is not None:
            suggested, n = best
            suggested = max(_DISAGREEMENT_BOUNDS[0], min(_DISAGREEMENT_BOUNDS[1], suggested))
        else:
            suggested, n = current, 0
        new_value = _step_toward(current, suggested)
        db.set_dynamic_param(
            "EV_MAX_BOOK_DISAGREEMENT", new_value, len(disagreement_fills),
            note=f"suggested={suggested:.3f} from n={n} qualifying fills "
                f"(of {len(disagreement_fills)} multi-book total), "
                f"stepped {current:.3f} -> {new_value:.3f}")
        summary["disagreement"] = {
            "n": len(disagreement_fills), "current": current,
            "suggested": suggested, "new_value": new_value}
        log.info("Recalibrated EV_MAX_BOOK_DISAGREEMENT: %.3f -> %.3f "
                "(suggested %.3f from %d qualifying fills, %d total multi-book)",
                current, new_value, suggested, n, len(disagreement_fills))
    else:
        log.info("Skipping EV_MAX_BOOK_DISAGREEMENT recalibration - only "
                "%d resolved fills with disagreement data (need %d)",
                len(disagreement_fills), MIN_SAMPLE_SIZE)

    return summary


def _main():
    db.init_db()
    summary = recalibrate()
    print(summary)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    _main()
