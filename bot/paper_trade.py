"""
A manual "what if I had actually traded this" simulator — DETECTION ONLY,
same as everything else in this codebase. It never places a real order:
DRY_RUN stays True, and this module doesn't even import bot.executor's
_place_*_order functions (which are still NotImplementedError). It just
answers the question this whole session kept circling back to: given an
opportunity `live_detector.py` already logged, does it survive a FRESH
price recheck right now, and if a hypothetical order had gone in at that
instant, what would the P&L have looked like? Reuses the exact
recheck -> decide -> simulate-fill pattern bot/executor.py already
established for MLB moneyline (see execute_matched_opportunity), just
generalized to work off any logged combo instead of one hardcoded sport.

Scoped to SAME-VENUE combos for now (both legs are Kalshi tickers - see
arb_scanner.same_venue_arb()). A cross-venue combo's Polymarket leg needs
a long/short-orientation decode that depends on the original MatchedX
object (which family it is, cover_is_long, etc.) - not recoverable from a
bare logged combo dict alone, so cross-venue replay isn't built here yet.

    python -m bot.paper_trade data/live_windows_20260914.jsonl \\
        --game-key "mlb|2026-09-14|SF@STL" --size 50
"""

from __future__ import annotations

import argparse
import json
import logging

from . import config, kalshi_client

log = logging.getLogger("paper_trade")

# Kalshi's per-contract fee coefficient is sport-specific (see config.py);
# Polymarket's 0.06 is confirmed uniform across every family in this
# project, but same-venue combos never touch Polymarket at all. Matched
# by game_key PREFIX, not exact sport name, since e.g. "tenniswtamatch"/
# "tenniswtasetwinner" both start with "tennis" and share one coefficient.
_SPORT_FEE_PREFIXES = (
    ("mlb", "KALSHI_FEE_COEF"),
    ("cfb", "KALSHI_CFB_FEE_COEF"),
    ("nfl", "KALSHI_NFL_FEE_COEF"),
    ("tennis", "KALSHI_TENNIS_FEE_COEF"),
)


def kalshi_fee_coef_for(game_key: str) -> float:
    prefix = game_key.split("|", 1)[0]
    for sport, attr in _SPORT_FEE_PREFIXES:
        if prefix.startswith(sport):
            return getattr(config, attr)
    raise ValueError(f"unrecognized sport prefix in game_key: {game_key!r}")


def load_last_same_venue_combo(jsonl_path: str, game_key: str) -> dict | None:
    """The most recent same_venue_open/close record for `game_key` in a
    live_windows_*.jsonl capture. That record already IS the combo shape
    (leg_1/leg_1_ref/leg_1_price/leg_2/leg_2_ref/leg_2_price/direction/
    net_edge) live_detector.py logged, so it can be handed straight to
    simulate_same_venue_trade() - no re-deriving needed. Returns None if
    the game_key never had a same-venue event in this file."""
    best = None
    with open(jsonl_path) as f:
        for line in f:
            r = json.loads(line)
            if r.get("game_key") == game_key and r.get("kind") in (
                    "same_venue_open", "same_venue_close"):
                best = r
    return best


def fresh_kalshi_ask(ticker: str) -> float | None:
    """One live REST call — the same recheck bot/executor.py already does
    right before sending a real order, reused as-is rather than
    re-derived."""
    try:
        return kalshi_client.get_market(ticker).get("yes_ask")
    except Exception as e:  # noqa: BLE001 - network layer, surface as "unknown"
        log.error("recheck fetch failed for %s: %s", ticker, e)
        return None


def simulate_same_venue_trade(game_key: str, combo: dict,
                              trade_size_dollars: float = 50.0,
                              *, fetch=fresh_kalshi_ask) -> dict:
    """
    Re-fetches BOTH legs' current Kalshi ask, recomputes net_edge fresh
    against config.MIN_ARB_EDGE, and only then reports a hypothetical
    fill - exactly mirroring bot/executor.py's execute_matched_opportunity
    (recheck -> decide -> simulate-fill), generalized to a same-venue
    combo. `fetch` is injectable for tests; defaults to the real REST
    call. ALWAYS simulated - no order is ever sent, and this function
    doesn't know how to send one even if DRY_RUN were False.

    Best-case assumption, stated plainly in the result: if the recheck
    still clears the threshold, this assumes BOTH legs fill instantly at
    the fresh ask shown. It does not model partial fills, queue position,
    or the latency between "recheck" and "an order actually reaching the
    exchange" - the same honest limitation bot/executor.py's own dry run
    has always had.
    """
    fee_coef = kalshi_fee_coef_for(game_key)
    leg_1_ref, leg_2_ref = combo["leg_1_ref"], combo["leg_2_ref"]

    fresh_1 = fetch(leg_1_ref)
    fresh_2 = fetch(leg_2_ref)
    result = {
        "game_key": game_key, "direction": combo["direction"],
        "logged_net_edge": combo.get("net_edge"),
        "logged_leg_1_price": combo.get("leg_1_price"),
        "logged_leg_2_price": combo.get("leg_2_price"),
        "recheck_leg_1_ask": fresh_1, "recheck_leg_2_ask": fresh_2,
    }
    if fresh_1 is None or fresh_2 is None:
        result["outcome"] = "no_live_ask_on_recheck"
        return result

    combined = fresh_1 + fresh_2
    fees = fee_coef * fresh_1 * (1 - fresh_1) + fee_coef * fresh_2 * (1 - fresh_2)
    net_edge = round(1.0 - combined - fees, 4)
    result["recheck_net_edge"] = net_edge
    result["recheck_fees"] = round(fees, 4)

    if net_edge <= config.MIN_ARB_EDGE:
        result["outcome"] = "edge_gone_on_recheck"
        return result

    # DRY RUN ONLY - simulated fill, matching bot/executor.py's
    # _dry_run_order exactly (assume both legs fill at the shown price).
    result["outcome"] = "simulated_fill"
    result["trade_size_dollars"] = trade_size_dollars
    result["simulated_pnl"] = round(net_edge * trade_size_dollars, 2)
    return result


def _print_report(result: dict) -> None:
    print(f"\n=== paper trade simulation: {result['game_key']} ===")
    print(f"direction: {result['direction']}")
    print(f"logged edge when detected: {result.get('logged_net_edge')} "
         f"({result.get('logged_leg_1_price')} + {result.get('logged_leg_2_price')})")
    print(f"fresh recheck right now:   leg_1={result['recheck_leg_1_ask']}  "
         f"leg_2={result['recheck_leg_2_ask']}")

    outcome = result["outcome"]
    if outcome == "no_live_ask_on_recheck":
        print("\nRESULT: NOT TRADEABLE - one side has no live ask right now.")
    elif outcome == "edge_gone_on_recheck":
        print(f"\nRESULT: EDGE GONE - recheck net edge {result['recheck_net_edge']:+.4f} "
             f"no longer clears the {config.MIN_ARB_EDGE:+.4f} threshold.")
        print("This is exactly what a real executor would do: recheck, see it's "
             "gone, and skip rather than trade a stale number.")
    else:
        print(f"\nRESULT: SIMULATED FILL (DRY RUN - no real order sent)")
        print(f"  recheck net edge: {result['recheck_net_edge']:+.4f}  "
             f"(fees ~{result['recheck_fees']:.4f})")
        print(f"  trade size: ${result['trade_size_dollars']:.2f}")
        print(f"  simulated P&L: ${result['simulated_pnl']:+.2f}")
        print("\n  NOTE: this assumes BOTH legs fill instantly at the price shown "
             "above. It does not model partial fills, queue position, or the "
             "delay between this recheck and a real order reaching the exchange "
             "- a real fill could easily be worse than this, or not happen at all.")
    print()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jsonl_path", help="a data/live_windows_*.jsonl capture")
    parser.add_argument("--game-key", required=True,
                        help="the game_key to simulate (e.g. 'mlb|2026-09-14|SF@STL')")
    parser.add_argument("--size", type=float, default=50.0,
                        help="hypothetical trade size in dollars (default 50)")
    args = parser.parse_args()

    combo = load_last_same_venue_combo(args.jsonl_path, args.game_key)
    if combo is None:
        print(f"No same-venue event found for {args.game_key!r} in {args.jsonl_path}")
        raise SystemExit(1)

    result = simulate_same_venue_trade(args.game_key, combo, args.size)
    _print_report(result)
