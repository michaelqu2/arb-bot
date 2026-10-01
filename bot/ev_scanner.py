"""
The +EV analogue of bot/arb_scanner.py. Instead of pairing two tradeable
legs into a locked-profit arb, this scores EACH SIDE of a single
MatchedVsSharp independently against the sharp consensus's fair
probability: edge = fair_prob - ask - fee(ask). A positive edge means the
venue's price is cheaper than what the sharp-book consensus says it's
really worth — a SINGLE, UNHEDGED bet with a statistical edge, not a
guaranteed profit (see bot/config.py's note on this being a fundamentally
different risk shape than the arb code: it wins or loses on that one
game, the same shape as a casino's edge, not "wins no matter what").
"""

from __future__ import annotations

from . import config

_FEE_COEF = {
    ("kalshi", "nfl"): config.KALSHI_NFL_FEE_COEF,
    ("polymarket_us", "nfl"): config.POLYMARKET_NFL_FEE_COEF,
    ("kalshi", "cfb"): config.KALSHI_CFB_FEE_COEF,
    ("polymarket_us", "cfb"): config.POLYMARKET_CFB_FEE_COEF,
    ("kalshi", "tennis_atp"): config.KALSHI_TENNIS_FEE_COEF,
    ("polymarket_us", "tennis_atp"): config.POLYMARKET_TENNIS_FEE_COEF,
    ("kalshi", "tennis_wta"): config.KALSHI_TENNIS_FEE_COEF,
    ("polymarket_us", "tennis_wta"): config.POLYMARKET_TENNIS_FEE_COEF,
    # MLB's fee constants predate the *_FEE_COEF naming convention CFB/NFL/
    # tennis use (see config.py) - KALSHI_FEE_COEF/POLYMARKET_FEE_COEF ARE
    # the MLB coefficients (0.035/0.06), not a generic default.
    ("kalshi", "mlb"): config.KALSHI_FEE_COEF,
    ("polymarket_us", "mlb"): config.POLYMARKET_FEE_COEF,
}


def compute_edge(ask: float, fair_prob: float, fee_coef: float) -> float:
    """
    Net EV per $1 staked buying this side at `ask`, after the venue's
    quadratic taker fee — the one-leg analogue of arb_scanner's
    `net_edge = 1 - combined - fees`.
    """
    fee = fee_coef * ask * (1.0 - ask)
    return fair_prob - ask - fee


def _odds_size_multiplier(fair_prob: float) -> float:
    """
    Added 2026-09-20 (Michael: "size the bet based on how much ev it has
    as well as its odds. if the odds are low the bet size should be low
    too"), alongside lowering config.EV_MIN_FAIR_PROB from 0.30 to 0.10 -
    real data (17 resolved bets with fair_prob < 30% had gone 0-17,
    -105% ROI) argued for keeping the floor tight, but Michael's call was
    to let more longshots through and control the real-dollar risk via
    SIZE instead of an outright ban - a reasonable alternative given the
    data is still a small sample, not a settled verdict. Scales linearly
    from config.EV_TRADE_SIZE_MIN_ODDS_MULTIPLIER at fair_prob ==
    EV_MIN_FAIR_PROB (the riskiest bet still allowed) up to 1.0 (no
    penalty) at fair_prob >= config.EV_TRADE_SIZE_FAIR_PROB_AT_FULL_SIZE -
    the same "well-set favorites showed no problem in the data" boundary
    already used for the fair_prob floor's own justification.
    """
    lo = config.EV_MIN_FAIR_PROB
    hi = config.EV_TRADE_SIZE_FAIR_PROB_AT_FULL_SIZE
    floor_mult = config.EV_TRADE_SIZE_MIN_ODDS_MULTIPLIER
    if fair_prob >= hi:
        return 1.0
    if fair_prob <= lo or hi <= lo:
        return floor_mult
    frac = (fair_prob - lo) / (hi - lo)
    return floor_mult + frac * (1.0 - floor_mult)


def compute_trade_size(net_edge: float, fair_prob: float | None = None) -> float:
    """
    Added 2026-09-18, Michael's explicit direction: "trade based on the
    percentage of profit (how much +ev it has)" instead of a flat dollar
    amount per bet. Simple linear scale from config.EV_TRADE_SIZE_MIN_
    DOLLARS (at edge <= 0) up to config.EV_TRADE_SIZE_MAX_DOLLARS (at edge
    >= config.EV_TRADE_SIZE_EDGE_AT_MAX) — deliberately NOT Kelly sizing:
    Kelly needs a bankroll and trusts the edge estimate at face value,
    which this project has repeatedly found can be a thin/stale quote
    artifact (see CLAUDE.md's "one-lot quote" findings) — a bounded linear
    scale can't blow up the stake on a single suspicious-looking huge
    edge the way unclamped Kelly could. A negative or zero edge (this
    function is only ever called on an edge that already cleared
    config.MIN_EV_EDGE, so this is defensive, not a real path) floors at
    the minimum size rather than betting nothing or something negative.

    `fair_prob`, added 2026-09-20: when given, the edge-based size above
    is further scaled down by _odds_size_multiplier() for a longshot bet
    - see that function's docstring. Optional (defaults to no odds
    penalty) so existing callers/tests that only care about edge-based
    sizing don't need to change. The result is still floored at
    EV_TRADE_SIZE_MIN_DOLLARS after the odds penalty - a real order still
    needs to clear whatever the practical minimum tradable size is, the
    odds penalty is about NOT going above what the edge alone would
    justify, not about producing an unplaceable sub-minimum order.
    """
    edge = max(0.0, net_edge)
    span = config.EV_TRADE_SIZE_MAX_DOLLARS - config.EV_TRADE_SIZE_MIN_DOLLARS
    frac = min(edge / config.EV_TRADE_SIZE_EDGE_AT_MAX, 1.0)
    size = config.EV_TRADE_SIZE_MIN_DOLLARS + frac * span
    if fair_prob is not None:
        size = max(config.EV_TRADE_SIZE_MIN_DOLLARS,
                   size * _odds_size_multiplier(fair_prob))
    return round(size, 2)


def book_disagreement(quote) -> float | None:
    """
    The spread (max - min) across a sharp consensus's own per-book
    fair_prob for one outcome - None when there's fewer than 2 books to
    compare (a single book has nothing to disagree with) or no per_book
    detail at all. Shared here (not private to one caller) so both
    bot/ev_matcher.py's sharp_flags() (the live flagging check) and this
    module's _combos() (which persists it onto every opportunity, so it
    reaches bot/db.py's ev_fills table for later recalibration - see
    bot/ev_recalibrate.py) compute the identical number, never two
    slightly-different versions of the same idea.
    """
    if not quote.per_book or len(quote.per_book) < 2:
        return None
    vals = quote.per_book.values()
    return max(vals) - min(vals)


def _combos(matched) -> list[dict]:
    fee_coef = _FEE_COEF.get((matched.venue, matched.sport))
    if fee_coef is None:
        return []

    out = []
    for outcome, side in matched.venue_record.sides.items():
        if side.ask is None:
            continue
        quote = matched.sharp_record.sides.get(outcome)
        if quote is None:
            continue
        edge = compute_edge(side.ask, quote.fair_prob, fee_coef)
        out.append({
            "venue": matched.venue,
            "outcome": outcome,
            "direction": f"{matched.venue}:{outcome}",
            "ref": side.ref,
            "ask": round(side.ask, 4),
            "fair_prob": round(quote.fair_prob, 4),
            "n_books": quote.n_books,
            "book_disagreement": book_disagreement(quote),
            "fee": round(fee_coef * side.ask * (1.0 - side.ask), 4),
            "net_edge": round(edge, 4),
        })
    return out


def check_ev_opportunities(matched) -> list[dict]:
    """
    Every side of `matched.venue_record` that clears config.MIN_EV_EDGE.
    Ignores matched.flags on purpose (same as arb_scanner.check_matched_
    game) — the caller decides whether a flagged match is loggable-only
    vs actionable.
    """
    return [c for c in _combos(matched) if c["net_edge"] > config.MIN_EV_EDGE]


def best_ev_opportunity(matched) -> dict | None:
    """
    The single best-edge side even if negative — used every cycle for
    full-picture logging, the same role arb_scanner.best_combo() plays.
    """
    combos = _combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None
