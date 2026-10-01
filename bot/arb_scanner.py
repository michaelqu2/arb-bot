"""
Core arb math.

You buy both outcomes of one game, split across the two venues, for a
combined cost under $1 (after fees); holding both to settlement pays
exactly $1, so the gap is locked profit *if* the two contracts truly
resolve the same way (see bot/mlb_resolution.py).
"""

from . import config


def same_venue_arb(record, fee_coef: float) -> dict | None:
    """
    Added 2026-09-14, found while rechecking a live run's flagged windows
    by hand: buying BOTH complementary outcomes on the SAME venue for
    under $1 is a risk-free arb that needs no cross-venue settlement-
    correlation assumption at all (unlike every other combo in this file,
    which pairs Kalshi vs Polymarket US and depends on both sides
    resolving the same real-world way). Real, concrete case found the
    same night: a Kalshi tennis match-winner market (`carole monnet` /
    `sloane stephens`, two SEPARATELY quoted tickers) sat with combined
    ask ~0.79-0.83 for over an hour - genuinely below $1 on ONE venue's
    own book, not a cross-venue comparison.

    `record` is any Normalized* object with exactly two `.sides`, each
    carrying its own `.ask`/`.ask_size`/`.ref` (moneyline/match-winner/
    set-winner shapes - team sports and tennis alike). Only meaningful
    when the two sides are genuinely SEPARATE, independently-quoted
    instruments (different `.ref`) - a totals/spread/F5-winner-style
    yes/no pair on ONE Kalshi ticker is mathematically linked by
    construction (yes_ask = 100 - no_bid) and would trivially show ~$1
    every time, which isn't a real finding, just how a single order book
    works - so this returns None outright for same-ref sides rather than
    reporting a meaningless "edge" near zero.

    Returns a combo dict in the SAME shape every cross-venue combo here
    uses (leg_1/leg_2/direction/net_edge/etc.) so callers can log/report
    it identically, with `direction` naming the one venue twice (e.g.
    "kalshi:carole monnet+kalshi:sloane stephens") to make the same-venue
    nature obvious at a glance rather than looking like a normal
    cross-venue combo.
    """
    sides = list(record.sides.items())
    if len(sides) != 2:
        return None
    (name_a, side_a), (name_b, side_b) = sides
    if side_a.ref == side_b.ref:
        return None  # same instrument (e.g. one ticker's yes/no) - not a real finding
    if side_a.ask is None or side_b.ask is None:
        return None
    combined = side_a.ask + side_b.ask
    fees = fee_coef * side_a.ask * (1.0 - side_a.ask) + fee_coef * side_b.ask * (1.0 - side_b.ask)
    v = record.venue
    return {
        "leg_1": f"{v}:{name_a}", "leg_1_ref": side_a.ref,
        "leg_1_price": round(side_a.ask, 4),
        "leg_2": f"{v}:{name_b}", "leg_2_ref": side_b.ref,
        "leg_2_price": round(side_b.ask, 4),
        "direction": f"{v}:{name_a}+{v}:{name_b}",
        "kalshi_ask_size": min(s for s in (side_a.ask_size, side_b.ask_size) if s is not None)
                           if side_a.ask_size is not None and side_b.ask_size is not None else None,
        "combined_cost": round(combined, 4),
        "est_fees": round(fees, 4),
        "net_edge": round(1.0 - combined - fees, 4),
    }


def sweep_cost(ladder: list, target_contracts: float) -> tuple | None:
    """
    Added 2026-09-14, the natural follow-up to the trade-freshness/price-
    proximity checks: even a genuinely live, recently-traded quote can be a
    "huge edge, 1 contract" situation that looks identical to a real, deep
    opportunity until you check the actual ladder. Walks `ladder`
    ([(price, qty), ...], best price first — bot/kalshi_orderbook.py's
    yes_ask_ladder() or a Polymarket book's bids/offers list already give
    this shape) accumulating quantity until `target_contracts` is reached
    or the ladder runs out, and returns (size_weighted_avg_price,
    contracts_actually_available) — the second value can be less than
    `target_contracts` if the book is thinner than that. Returns None for
    an empty ladder. Pure/stateless on purpose so it's usable from either
    arb_scanner's own combo math or live_detector.py's depth check without
    either depending on the other.
    """
    if not ladder:
        return None
    filled = 0.0
    cost = 0.0
    for price, qty in ladder:
        if qty <= 0:
            continue  # a zero/negative level isn't "ladder exhausted" - skip it
        take = min(qty, target_contracts - filled)
        if take <= 0:
            break
        cost += take * price
        filled += take
        if filled >= target_contracts:
            break
    if filled <= 0:
        return None
    return (cost / filled, filled)


def realistic_fill(leg_1_ladder: list, leg_1_fee_coef: float,
                   leg_2_ladder: list, leg_2_fee_coef: float,
                   target_contracts: float) -> dict | None:
    """
    Added 2026-09-14, the natural follow-up once the fast-execution
    simulator's depth check went live: that check was BINARY (does the
    full `target_contracts` fit within config.SWEEP_PRICE_SLIPPAGE_CENTS
    of top-of-book, yes/no) - real live data the same night showed this
    throwing away real information constantly (a book with 9 clean
    contracts instead of 10 got the identical "missed" verdict as a book
    with 0). A real bot facing "9 fit cleanly, not 10" would just trade
    the 9, not walk away. This computes the actual size BOTH legs can
    support TOGETHER (the more-constrained leg wins - an arb needs
    matching quantity on both sides, buying more of one leg than the
    other isn't hedged) and the REAL, size-weighted edge at exactly that
    size, using the same quadratic fee formula every fee coefficient in
    this module already applies at a single price. Two-pass: first
    determines the shared `fillable` size from each leg's own sweep to
    `target_contracts`, then re-sweeps BOTH legs to that shared size
    specifically (a leg's own unconstrained sweep price at its larger
    individual max isn't the right price for the smaller shared trade).
    Returns None if either ladder is empty/missing or the shared fillable
    size is zero.
    """
    if not leg_1_ladder or not leg_2_ladder:
        return None
    r1 = sweep_cost(leg_1_ladder, target_contracts)
    r2 = sweep_cost(leg_2_ladder, target_contracts)
    if r1 is None or r2 is None:
        return None
    fillable = min(r1[1], r2[1])
    if fillable <= 0:
        return None
    avg_1, _ = sweep_cost(leg_1_ladder, fillable)
    avg_2, _ = sweep_cost(leg_2_ladder, fillable)
    fees = leg_1_fee_coef * avg_1 * (1.0 - avg_1) + leg_2_fee_coef * avg_2 * (1.0 - avg_2)
    return {
        "fillable_contracts": fillable,
        "leg_1_avg_price": round(avg_1, 4),
        "leg_2_avg_price": round(avg_2, 4),
        "realistic_net_edge": round(1.0 - (avg_1 + avg_2) - fees, 4),
    }


def compute_mlb_fees(kalshi_price: float, poly_price: float) -> float:
    """
    Estimated taker fee, in dollars, to buy ONE contract on each venue.

    Both venues: fee = COEF * P * (1 - P), peaking at P=0.5 (~0.875c on
    Kalshi's MLB series, ~1.5c on Polymarket US) and shrinking toward the
    extremes — so a $1 arb pair loses ~2.4c to fees at mid-price. Assumes
    taker on both legs (an arb can't wait on a resting order); Kalshi's
    per-order round-up to the cent is ignored. Coefficients + caveats live
    in config.py.

    ALSO used for spread/totals markets (added 2026-09), same coefficients:
    Kalshi's KXMLBTOTAL/KXMLBSPREAD series both report `fee_multiplier: 0.5`
    (identical to KXMLBGAME's) — the only difference is `fee_type`
    "quadratic" vs "quadratic_with_maker_fees", which only changes whether
    MAKERS also pay a fee, not the taker curve used here. Polymarket US's
    total AND spread markets both directly expose `feeCoefficient: 0.06` on
    the market object — confirmed identical to moneyline's live, not
    inferred, for both.
    """
    return (
        config.KALSHI_FEE_COEF * kalshi_price * (1.0 - kalshi_price)
        + config.POLYMARKET_FEE_COEF * poly_price * (1.0 - poly_price)
    )


def check_matched_game(matched) -> list:
    """
    matched: a bot.mlb_matcher.MatchedGame.

    A game has two teams. The only cross-venue hedges are "buy team X on
    Kalshi + buy the other team on Polymarket US" and the mirror of that —
    buying both teams on one venue is just ~$1 there, not an arb. So there
    are at most two opportunities per game.

    Returns the opportunity dicts that clear config.MIN_ARB_EDGE. Note this
    does NOT look at matched.flags — the caller decides whether a flagged
    game may act on an opportunity (main.py logs it; the executor refuses
    to trade it).
    """
    return [c for c in _combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def _combos(matched) -> list:
    """Both cross-venue directions that have a live ask on each leg, with the
    economics filled in (net_edge may be <= 0)."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for team_kalshi, team_poly in ((matched.away, matched.home),
                                   (matched.home, matched.away)):
        k_side = k.sides.get(team_kalshi)
        p_side = p.sides.get(team_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_mlb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{team_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{team_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{team_kalshi}+pmus:{team_poly}",
            "kalshi_team": team_kalshi,
            "pmus_team": team_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
        })
    return out


def best_combo(matched):
    """
    The better of the two cross-venue directions by net_edge, ALWAYS (even
    if negative), for logging the full picture each cycle. Returns None only
    when neither direction has a live ask on both legs.
    """
    combos = _combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


# --------------------------------------------------------------------------
# totals (over/under combined runs)
# --------------------------------------------------------------------------
#
# Same idea as the moneyline combos above, with Over/Under in place of the
# two teams: the hedge is "buy Over on one venue + buy Under on the other".
# matched.line is the SAME on both legs by construction — bot/mlb_matcher.py
# only ever pairs a Kalshi total with a Polymarket US total sharing the
# exact same (date, teams, line) key, so there's no risk of comparing two
# different lines here.

def _total_combos(matched) -> list:
    """Both cross-venue directions (Kalshi Over + PM Under, and the mirror)
    that have a live ask on each leg, with the economics filled in."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("over", "under"), ("under", "over")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_mlb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "line": matched.line,
        })
    return out


def check_matched_total(matched) -> list:
    """The totals analogue of check_matched_game() — matched is a
    bot.mlb_matcher.MatchedTotal. Ignores matched.flags, same reasoning."""
    return [c for c in _total_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_total_combo(matched):
    """The totals analogue of best_combo()."""
    combos = _total_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


# --------------------------------------------------------------------------
# spread (run line)
# --------------------------------------------------------------------------
#
# Same idea again: the hedge is "buy 'covers' on one venue + buy 'doesn't
# cover' on the other", for the ONE (team, line) matched.team/matched.line
# is about. bot/mlb_matcher.py only ever pairs a Kalshi spread with a
# Polymarket US spread sharing the exact same (date, team, line) key, so
# there's no risk of comparing two different lines or two different teams
# here.

def _spread_combos(matched) -> list:
    """Both cross-venue directions (Kalshi covers + PM doesn't, and the
    mirror) that have a live ask on each leg, with the economics filled in."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("cover", "no_cover"), ("no_cover", "cover")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_mlb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "team": matched.team,
            "line": matched.line,
        })
    return out


def check_matched_spread(matched) -> list:
    """The spread analogue of check_matched_game() - matched is a
    bot.mlb_matcher.MatchedSpread. Ignores matched.flags, same reasoning."""
    return [c for c in _spread_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_spread_combo(matched):
    """The spread analogue of best_combo()."""
    combos = _spread_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


# --------------------------------------------------------------------------
# first 5 innings (F5) — added 2026-09-11. Same math a third time, applied
# to the F5 window instead of the full game. compute_mlb_fees()'s
# coefficients apply unchanged here too: Kalshi's KXMLBF5/KXMLBF5SPREAD/
# KXMLBF5TOTAL series all report the same fee_multiplier 0.5, and
# Polymarket US's F5 market objects expose feeCoefficient 0.06 directly,
# confirmed live - not assumed just because the full-game versions do.

def _f5_winner_combos(matched) -> list:
    """Both cross-venue directions (Kalshi Yes + PM No, and the mirror) on
    ONE F5 outcome proposition (matched.outcome: a team code or "TIE")."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("yes", "no"), ("no", "yes")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_mlb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "outcome": matched.outcome,
        })
    return out


def check_matched_f5_winner(matched) -> list:
    """The F5-winner analogue of check_matched_game()."""
    return [c for c in _f5_winner_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_f5_winner_combo(matched):
    """The F5-winner analogue of best_combo()."""
    combos = _f5_winner_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _f5_total_combos(matched) -> list:
    """F5 analogue of _total_combos()."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("over", "under"), ("under", "over")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_mlb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "line": matched.line,
        })
    return out


def check_matched_f5_total(matched) -> list:
    """The F5-total analogue of check_matched_total()."""
    return [c for c in _f5_total_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_f5_total_combo(matched):
    """The F5-total analogue of best_total_combo()."""
    combos = _f5_total_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _f5_spread_combos(matched) -> list:
    """F5 analogue of _spread_combos()."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("cover", "no_cover"), ("no_cover", "cover")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_mlb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "team": matched.team,
            "line": matched.line,
        })
    return out


def check_matched_f5_spread(matched) -> list:
    """The F5-spread analogue of check_matched_spread()."""
    return [c for c in _f5_spread_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_f5_spread_combo(matched):
    """The F5-spread analogue of best_spread_combo()."""
    combos = _f5_spread_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


# --------------------------------------------------------------------------
# team total (one team's own runs) and extra innings — added 2026-09-12.
# Same math again; legs are the outcome's "yes"/"no" sides for both, since
# neither needed a cover_is_long-style decode (Polymarket US's `long` side
# is fixed as Yes for both - see bot/mlb_ingest.py). Kalshi's
# KXMLBTEAMTOTAL/KXMLBEXTRAS series report the same fee_multiplier 0.5;
# Polymarket US's team total and extras market objects both expose
# feeCoefficient 0.06 directly, confirmed live, not assumed.

def _team_total_combos(matched) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("yes", "no"), ("no", "yes")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_mlb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "team": matched.team,
            "line": matched.line,
        })
    return out


def check_matched_team_total(matched) -> list:
    """The team-total analogue of check_matched_spread()."""
    return [c for c in _team_total_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_team_total_combo(matched):
    """The team-total analogue of best_spread_combo()."""
    combos = _team_total_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _extras_combos(matched) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("yes", "no"), ("no", "yes")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_mlb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
        })
    return out


def check_matched_extras(matched) -> list:
    """The extras analogue of check_matched_game()."""
    return [c for c in _extras_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_extras_combo(matched):
    """The extras analogue of best_combo()."""
    combos = _extras_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


# ==========================================================================
# College football (CFB) — a second SPORT, added 2026-09-12. Same math,
# different fee coefficients: Kalshi's five KXNCAAF* series report
# `fee_multiplier: 1` (not MLB's unique 0.5 discount - confirmed live via
# /series/<ticker> for all five), so CFB pays the full 0.07 base rate,
# double MLB's per-contract fee. Polymarket US's CFB market objects all
# expose `feeCoefficient: 0.06` directly, confirmed live for all five
# families - identical to MLB's. Named with a cfb_ prefix throughout so
# these never collide with the MLB functions living in this same module.
# ==========================================================================

def compute_cfb_fees(kalshi_price: float, poly_price: float) -> float:
    """Estimated taker fee, in dollars, to buy ONE contract on each venue -
    the CFB analogue of compute_mlb_fees(), same quadratic shape, CFB's
    own (higher) Kalshi coefficient."""
    return (
        config.KALSHI_CFB_FEE_COEF * kalshi_price * (1.0 - kalshi_price)
        + config.POLYMARKET_CFB_FEE_COEF * poly_price * (1.0 - poly_price)
    )


def _cfb_combos(matched) -> list:
    """matched: a bot.cfb_matcher.MatchedGame. Both cross-venue directions
    that have a live ask on each leg, with the economics filled in."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for team_kalshi, team_poly in ((matched.away, matched.home),
                                   (matched.home, matched.away)):
        k_side = k.sides.get(team_kalshi)
        p_side = p.sides.get(team_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_cfb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{team_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{team_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{team_kalshi}+pmus:{team_poly}",
            "kalshi_team": team_kalshi,
            "pmus_team": team_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
        })
    return out


def check_matched_cfb_game(matched) -> list:
    """The CFB analogue of check_matched_game(). Ignores matched.flags,
    same reasoning - the caller decides whether a flagged game may act on
    an opportunity."""
    return [c for c in _cfb_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_cfb_combo(matched):
    """The CFB analogue of best_combo()."""
    combos = _cfb_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _cfb_total_combos(matched) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("over", "under"), ("under", "over")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_cfb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "line": matched.line,
        })
    return out


def check_matched_cfb_total(matched) -> list:
    return [c for c in _cfb_total_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_cfb_total_combo(matched):
    combos = _cfb_total_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _cfb_spread_combos(matched) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("cover", "no_cover"), ("no_cover", "cover")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_cfb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "team": matched.team,
            "line": matched.line,
        })
    return out


def check_matched_cfb_spread(matched) -> list:
    return [c for c in _cfb_spread_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_cfb_spread_combo(matched):
    combos = _cfb_spread_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _cfb_team_total_combos(matched) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("yes", "no"), ("no", "yes")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_cfb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "team": matched.team,
            "line": matched.line,
        })
    return out


def check_matched_cfb_team_total(matched) -> list:
    return [c for c in _cfb_team_total_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_cfb_team_total_combo(matched):
    combos = _cfb_team_total_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _cfb_overtime_combos(matched) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("yes", "no"), ("no", "yes")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_cfb_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "line": matched.line,
        })
    return out


def check_matched_cfb_overtime(matched) -> list:
    return [c for c in _cfb_overtime_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_cfb_overtime_combo(matched):
    combos = _cfb_overtime_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None
# ==========================================================================
# NFL — a THIRD SPORT, added 2026-09-13. Same math,
# different fee coefficients: Kalshi's five KXNFL* series report
# `fee_multiplier: 1` (not MLB's unique 0.5 discount - confirmed live via
# /series/<ticker> for all five), so NFL pays the full 0.07 base rate,
# double MLB's per-contract fee. Polymarket US's NFL market objects all
# expose `feeCoefficient: 0.06` directly, confirmed live for all five
# families - identical to MLB's. Named with a nfl_ prefix throughout so
# these never collide with the MLB functions living in this same module.
# ==========================================================================

def compute_nfl_fees(kalshi_price: float, poly_price: float) -> float:
    """Estimated taker fee, in dollars, to buy ONE contract on each venue -
    the NFL analogue of compute_mlb_fees(), same quadratic shape, NFL's
    own (higher) Kalshi coefficient."""
    return (
        config.KALSHI_NFL_FEE_COEF * kalshi_price * (1.0 - kalshi_price)
        + config.POLYMARKET_NFL_FEE_COEF * poly_price * (1.0 - poly_price)
    )


def _nfl_combos(matched) -> list:
    """matched: a bot.nfl_matcher.MatchedGame. Both cross-venue directions
    that have a live ask on each leg, with the economics filled in."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for team_kalshi, team_poly in ((matched.away, matched.home),
                                   (matched.home, matched.away)):
        k_side = k.sides.get(team_kalshi)
        p_side = p.sides.get(team_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_nfl_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{team_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{team_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{team_kalshi}+pmus:{team_poly}",
            "kalshi_team": team_kalshi,
            "pmus_team": team_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
        })
    return out


def check_matched_nfl_game(matched) -> list:
    """The NFL analogue of check_matched_game(). Ignores matched.flags,
    same reasoning - the caller decides whether a flagged game may act on
    an opportunity."""
    return [c for c in _nfl_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_nfl_combo(matched):
    """The NFL analogue of best_combo()."""
    combos = _nfl_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def compute_tennis_fees(kalshi_price: float, poly_price: float) -> float:
    """Estimated taker fee, in dollars, to buy ONE contract on each venue -
    tennis's own Kalshi coefficient (fee_multiplier 1, confirmed live for
    every one of the six families, same as CFB/NFL - see bot/config.py)."""
    return (
        config.KALSHI_TENNIS_FEE_COEF * kalshi_price * (1.0 - kalshi_price)
        + config.POLYMARKET_TENNIS_FEE_COEF * poly_price * (1.0 - poly_price)
    )


def _tennis_match_combos(matched) -> list:
    """matched: a bot.tennis_matcher.MatchedMatch. Both cross-venue
    directions (buy player X on Kalshi + the OTHER player on Polymarket
    US) that have a live ask on each leg."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for player_kalshi, player_poly in ((matched.player_a, matched.player_b),
                                       (matched.player_b, matched.player_a)):
        k_side = k.sides.get(player_kalshi)
        p_side = p.sides.get(player_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_tennis_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{player_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{player_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{player_kalshi}+pmus:{player_poly}",
            "kalshi_side": player_kalshi,
            "pmus_side": player_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
        })
    return out


def check_matched_tennis_match(matched) -> list:
    """Ignores matched.flags, same reasoning as every other check_matched_*
    - the caller decides whether a flagged match may act on an opportunity.
    See bot/tennis_resolution.py before ever treating this as executable:
    match winner has a confirmed retirement-settlement mismatch that
    isn't reflected in .flags at all (it's structural, not per-match)."""
    return [c for c in _tennis_match_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_tennis_match_combo(matched):
    combos = _tennis_match_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _tennis_total_combos(matched) -> list:
    """matched: a bot.tennis_matcher.MatchedTotal (game total or total
    sets, both share this shape). Same over/under combo shape as every
    other sport's totals family."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for kalshi_side, poly_side in (("over", "under"), ("under", "over")):
        k_side = k.sides.get(kalshi_side)
        p_side = p.sides.get(poly_side)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_tennis_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{kalshi_side}", "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{poly_side}", "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{kalshi_side}+pmus:{poly_side}",
            "kalshi_side": kalshi_side, "pmus_side": poly_side,
            "kalshi_ask": round(k_side.ask, 4), "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4), "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
        })
    return out


def check_matched_tennis_total(matched) -> list:
    return [c for c in _tennis_total_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_tennis_total_combo(matched):
    combos = _tennis_total_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _tennis_spread_combos(matched) -> list:
    """matched: a bot.tennis_matcher.MatchedSpread (game spread or set
    spread). Same cover/no_cover combo shape as every other sport's
    spread family."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for kalshi_side, poly_side in (("cover", "no_cover"), ("no_cover", "cover")):
        k_side = k.sides.get(kalshi_side)
        p_side = p.sides.get(poly_side)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_tennis_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{kalshi_side}", "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{poly_side}", "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{kalshi_side}+pmus:{poly_side}",
            "kalshi_side": kalshi_side, "pmus_side": poly_side,
            "kalshi_ask": round(k_side.ask, 4), "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4), "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
        })
    return out


def check_matched_tennis_spread(matched) -> list:
    return [c for c in _tennis_spread_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_tennis_spread_combo(matched):
    combos = _tennis_spread_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _tennis_set_winner_combos(matched) -> list:
    """matched: a bot.tennis_matcher.MatchedSetWinner. Same per-player
    combo shape as _tennis_match_combos()."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for player_kalshi, player_poly in ((matched.player_a, matched.player_b),
                                       (matched.player_b, matched.player_a)):
        k_side = k.sides.get(player_kalshi)
        p_side = p.sides.get(player_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_tennis_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{player_kalshi}", "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{player_poly}", "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{player_kalshi}+pmus:{player_poly}",
            "kalshi_ask": round(k_side.ask, 4), "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4), "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
        })
    return out


def check_matched_tennis_set_winner(matched) -> list:
    return [c for c in _tennis_set_winner_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_tennis_set_winner_combo(matched):
    combos = _tennis_set_winner_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _nfl_total_combos(matched) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("over", "under"), ("under", "over")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_nfl_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "line": matched.line,
        })
    return out


def check_matched_nfl_total(matched) -> list:
    return [c for c in _nfl_total_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_nfl_total_combo(matched):
    combos = _nfl_total_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _nfl_spread_combos(matched) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("cover", "no_cover"), ("no_cover", "cover")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_nfl_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "team": matched.team,
            "line": matched.line,
        })
    return out


def check_matched_nfl_spread(matched) -> list:
    return [c for c in _nfl_spread_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_nfl_spread_combo(matched):
    combos = _nfl_spread_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _nfl_team_total_combos(matched) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("yes", "no"), ("no", "yes")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_nfl_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "team": matched.team,
            "line": matched.line,
        })
    return out


def check_matched_nfl_team_total(matched) -> list:
    return [c for c in _nfl_team_total_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_nfl_team_total_combo(matched):
    combos = _nfl_team_total_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _nfl_overtime_combos(matched) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("yes", "no"), ("no", "yes")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_nfl_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
        })
    return out


def check_matched_nfl_overtime(matched) -> list:
    return [c for c in _nfl_overtime_combos(matched) if c["net_edge"] > config.MIN_ARB_EDGE]


def best_nfl_overtime_combo(matched):
    combos = _nfl_overtime_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


# --------------------------------------------------------------------------
# 1st Half — a fourth NFL market WINDOW (the NFL analogue of MLB's F5),
# added 2026-09-13. Same compute_nfl_fees()/coefficients as every other
# NFL family - confirmed live: KXNFL1H/KXNFL1HSPREAD/KXNFL1HTEAMTOTAL/
# KXNFL1HTOTAL all report the same fee_multiplier as the full-game
# series, and Polymarket US's 1st-half market objects expose the same
# feeCoefficient: 0.06.
# --------------------------------------------------------------------------

def _nfl_first_half_total_combos(matched) -> list:
    """matched: a bot.nfl_matcher.MatchedFirstHalfTotal (combined score)."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("over", "under"), ("under", "over")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_nfl_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "line": matched.line,
        })
    return out


def check_matched_nfl_first_half_total(matched) -> list:
    return [c for c in _nfl_first_half_total_combos(matched)
           if c["net_edge"] > config.MIN_ARB_EDGE]


def best_nfl_first_half_total_combo(matched):
    combos = _nfl_first_half_total_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _nfl_first_half_winner_combos(matched) -> list:
    """matched: a bot.nfl_matcher.MatchedFirstHalfWinner. The legs are the
    outcome's yes/no sides, same shape as F5 winner's combo builder."""
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("yes", "no"), ("no", "yes")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_nfl_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "outcome": matched.outcome,
        })
    return out


def check_matched_nfl_first_half_winner(matched) -> list:
    return [c for c in _nfl_first_half_winner_combos(matched)
           if c["net_edge"] > config.MIN_ARB_EDGE]


def best_nfl_first_half_winner_combo(matched):
    combos = _nfl_first_half_winner_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _nfl_first_half_spread_combos(matched) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("cover", "no_cover"), ("no_cover", "cover")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_nfl_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "team": matched.team,
            "line": matched.line,
        })
    return out


def check_matched_nfl_first_half_spread(matched) -> list:
    return [c for c in _nfl_first_half_spread_combos(matched)
           if c["net_edge"] > config.MIN_ARB_EDGE]


def best_nfl_first_half_spread_combo(matched):
    combos = _nfl_first_half_spread_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None


def _nfl_first_half_team_total_combos(matched) -> list:
    k, p = matched.kalshi, matched.polymarket
    out = []
    for side_kalshi, side_poly in (("yes", "no"), ("no", "yes")):
        k_side = k.sides.get(side_kalshi)
        p_side = p.sides.get(side_poly)
        if not k_side or not p_side or k_side.ask is None or p_side.ask is None:
            continue
        combined = k_side.ask + p_side.ask
        fees = compute_nfl_fees(k_side.ask, p_side.ask)
        out.append({
            "leg_1": f"kalshi:{side_kalshi}",
            "leg_1_ref": k_side.ref,
            "leg_1_price": round(k_side.ask, 4),
            "leg_2": f"polymarket_us:{side_poly}",
            "leg_2_ref": p_side.ref,
            "leg_2_price": round(p_side.ask, 4),
            "direction": f"kalshi:{side_kalshi}+pmus:{side_poly}",
            "kalshi_side": side_kalshi,
            "pmus_side": side_poly,
            "kalshi_ask": round(k_side.ask, 4),
            "pmus_ask": round(p_side.ask, 4),
            "kalshi_ask_size": k_side.ask_size,
            "combined_cost": round(combined, 4),
            "est_fees": round(fees, 4),
            "net_edge": round(1.0 - combined - fees, 4),
            "team": matched.team,
            "line": matched.line,
        })
    return out


def check_matched_nfl_first_half_team_total(matched) -> list:
    return [c for c in _nfl_first_half_team_total_combos(matched)
           if c["net_edge"] > config.MIN_ARB_EDGE]


def best_nfl_first_half_team_total_combo(matched):
    combos = _nfl_first_half_team_total_combos(matched)
    return max(combos, key=lambda c: c["net_edge"]) if combos else None
