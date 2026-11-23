"""
Shared (sport, family) -> function dispatch tables for the +EV subsystem,
factored out of bot/ev_main.py into their own module so bot/ev_executor.py
and bot/ev_live.py can both import them without a circular import (both
need the SAME venue-ingest dispatch bot/ev_main.py's own polling loop
uses, and ev_main.py itself needs to import ev_executor to call it when a
+EV opportunity clears threshold).
"""

import functools

from . import cfb_ingest, ev_db, ev_spread_reconstruct, mlb_ingest, nfl_ingest, sharp_ingest, tennis_ingest


# Every VENUE_INGEST entry now accepts `relevant_match_keys` (added
# 2026-09-21, Michael: "lets fix this completely" - the real fix for
# Polymarket's confirmed rate-limit crisis: only fetch a Polymarket price
# for a market that could plausibly match something on Kalshi OR sharp
# data, instead of pricing every market unconditionally). bot/ev_main.py/
# bot/ev_live.py now fetch sharp data FIRST each cycle and pass its
# match_keys in here, so a Polymarket-only +EV opportunity (real sharp
# coverage, no Kalshi counterpart) still survives - see bot/
# polymarket_price_filter.py's module docstring for the full two-phase
# design, and bot/cfb_ingest.py's/bot/nfl_ingest.py's ingest_*()
# functions for where the actual filtering happens. Every wrapper here
# accepts the parameter even where it's not threaded further (tennis,
# spread - see below) so bot/ev_main.py's call site never needs to know
# which families actually use it.


def _ev_ingest_nfl_game(relevant_match_keys=None):
    return nfl_ingest.ingest(relevant_match_keys=relevant_match_keys)


def _ev_ingest_nfl_totals(relevant_match_keys=None):
    return nfl_ingest.ingest_totals(relevant_match_keys=relevant_match_keys)


def _ev_ingest_nfl_spreads(relevant_match_keys=None):
    """
    Wraps nfl_ingest.ingest_spreads() for the +EV path ONLY - reconstructs
    the traditional signed "covers" price for Kalshi's side (see
    bot/ev_spread_reconstruct.py for the full real-incident writeup: Kalshi's
    spread ladder is a magnitude-only "wins by more than N" proposition,
    which only coincides with the standard spread bet for the favorite;
    matching it 1:1 against sharp books' signed-line consensus produced a
    real, large, systematic fake "edge" on nearly every underdog-side row).
    Polymarket US's spread side is UNCHANGED (it's already a genuine
    two-sided "covers" contract, not a ladder - see CLAUDE.md's Spread
    architecture bullet). The cross-venue ARB pipeline
    (bot/main.py/bot/live_detector.py) calls nfl_ingest.ingest_spreads()
    directly and never goes through this wrapper - completely unaffected.

    `relevant_match_keys` is DELIBERATELY NOT threaded into the inner
    ingest_spreads() call, added 2026-09-21 alongside the other families'
    Polymarket-price-filtering: sharp's own spread match_keys use the
    SIGNED-line convention (matching the reconstruction below, e.g.
    "team|-7.5"), while raw (pre-reconstruction) Kalshi spread match_keys
    - what ingest_spreads() itself filters Polymarket against - use the
    ladder's UNSIGNED "wins by more than N" convention. Passing sharp's
    signed keys in as relevant_match_keys would silently fail to overlap
    with Polymarket's own (Kalshi-ladder-convention-matching) match_keys,
    risking dropping real Polymarket coverage rather than preserving it -
    the exact opposite of this whole feature's purpose. Spread still gets
    the Kalshi-only volume reduction (confirmed safe: this is exactly the
    convention arb's own cross-venue spread matching already relies on),
    just not the extra sharp-only retention the other families get. A
    real, deliberate, documented scope limit - not an oversight.
    """
    catalog = nfl_ingest.ingest_spreads()
    return nfl_ingest.SpreadsIngestResult(
        kalshi=ev_spread_reconstruct.reconstruct_kalshi_spread_covers(
            catalog.kalshi, nfl_ingest._spread_match_key, nfl_ingest._spread_game_key),
        polymarket=ev_spread_reconstruct.sign_polymarket_spreads(
            catalog.polymarket, nfl_ingest._spread_match_key, nfl_ingest._spread_game_key),
        rejects=catalog.rejects,
    )


def _ev_ingest_nfl_team_totals(relevant_match_keys=None):
    return nfl_ingest.ingest_team_totals(relevant_match_keys=relevant_match_keys)


def _ev_ingest_cfb_game(relevant_match_keys=None):
    return cfb_ingest.ingest(relevant_match_keys=relevant_match_keys)


def _ev_ingest_cfb_totals(relevant_match_keys=None):
    return cfb_ingest.ingest_totals(relevant_match_keys=relevant_match_keys)


def _ev_ingest_cfb_spreads(relevant_match_keys=None):
    """CFB analogue of _ev_ingest_nfl_spreads() - same real finding, same
    fix, same deliberate non-threading of relevant_match_keys, see that
    function's docstring and bot/ev_spread_reconstruct.py."""
    catalog = cfb_ingest.ingest_spreads()
    return cfb_ingest.SpreadsIngestResult(
        kalshi=ev_spread_reconstruct.reconstruct_kalshi_spread_covers(
            catalog.kalshi, cfb_ingest._spread_match_key, cfb_ingest._spread_game_key),
        polymarket=ev_spread_reconstruct.sign_polymarket_spreads(
            catalog.polymarket, cfb_ingest._spread_match_key, cfb_ingest._spread_game_key),
        rejects=catalog.rejects,
    )


def _ev_ingest_cfb_team_totals(relevant_match_keys=None):
    return cfb_ingest.ingest_team_totals(relevant_match_keys=relevant_match_keys)


def _ev_ingest_mlb_game(relevant_match_keys=None):
    return mlb_ingest.ingest(relevant_match_keys=relevant_match_keys)


def _ev_ingest_mlb_totals(relevant_match_keys=None):
    return mlb_ingest.ingest_totals(relevant_match_keys=relevant_match_keys)


def _ev_ingest_mlb_spreads(relevant_match_keys=None):
    """MLB analogue of _ev_ingest_nfl_spreads()/_ev_ingest_cfb_spreads() -
    same real finding (Kalshi's run-line ladder is magnitude-only "wins by
    more than N runs", only coinciding with the standard "covers" bet for
    the favorite), same fix, same deliberate non-threading of
    relevant_match_keys - see that function's docstring and
    bot/ev_spread_reconstruct.py. Needed mlb_ingest.SpreadSide to gain a
    kalshi_side field first (added 2026-09-21 alongside this wiring - NFL/
    CFB's SpreadSide already had it)."""
    catalog = mlb_ingest.ingest_spreads()
    return mlb_ingest.SpreadsIngestResult(
        kalshi=ev_spread_reconstruct.reconstruct_kalshi_spread_covers(
            catalog.kalshi, mlb_ingest._spread_match_key, mlb_ingest._spread_game_key),
        polymarket=ev_spread_reconstruct.sign_polymarket_spreads(
            catalog.polymarket, mlb_ingest._spread_match_key, mlb_ingest._spread_game_key),
        rejects=catalog.rejects,
    )


def _ev_ingest_mlb_team_totals(relevant_match_keys=None):
    return mlb_ingest.ingest_team_totals(relevant_match_keys=relevant_match_keys)


def _ev_ingest_tennis(tour, relevant_match_keys=None):
    """Tennis's Polymarket price-filtering restructuring (bot/tennis_
    ingest.py) is NOT part of this pass - see CLAUDE.md's Polymarket
    fix-completely writeup for why (lower per-cycle volume than CFB/NFL,
    deferred as documented follow-up work). `relevant_match_keys` is
    accepted (and ignored) purely so bot/ev_main.py's call site can pass
    it uniformly to every VENUE_INGEST entry without a per-family branch."""
    return tennis_ingest.ingest_matches(tour)


VENUE_INGEST = {
    ("nfl", "game"): _ev_ingest_nfl_game,
    ("nfl", "total"): _ev_ingest_nfl_totals,
    ("nfl", "spread"): _ev_ingest_nfl_spreads,
    ("cfb", "game"): _ev_ingest_cfb_game,
    ("cfb", "total"): _ev_ingest_cfb_totals,
    ("cfb", "spread"): _ev_ingest_cfb_spreads,
    # Added 2026-09-18 (Michael: "lets try to find more pre game markets
    # that is acceptable (like all the cfb market)") - confirmed live that
    # SportsGameOdds carries real per-team total oddIDs for CFB (see
    # sharp_ingest.normalize_sharp_team_totals()'s docstring). Unlike
    # spread, no reconstruction wrapper is needed - cfb_ingest.
    # ingest_team_totals() is used directly, same as game/total.
    # Overtime was checked the same way and has NO sharp-book oddID at
    # all for CFB (confirmed live across every open event) - not added,
    # not a gap, there's genuinely nothing to compare it against.
    ("cfb", "team_total"): _ev_ingest_cfb_team_totals,
    # Added 2026-09-19 (Michael: "attempt to expand to more market") -
    # nfl_ingest.py already has the identical two-sided NormalizedTeamTotal
    # shape from the arb side; sharp_ingest.normalize_sharp_team_totals()
    # was extended the same day to accept sport="nfl" too (see that
    # function's docstring - unverified against real live NFL sharp data
    # until the first bot.ev_main cycle confirms real matched records).
    ("nfl", "team_total"): _ev_ingest_nfl_team_totals,
    # Tennis — a fourth sport for the +EV path, added 2026-09-14 (Michael:
    # "can you add the tennis market too... so I can test it more often" —
    # more frequent matches than NFL/CFB's weekly cadence). ATP/WTA are
    # kept as separate "sport" keys throughout this subsystem (not a
    # `tour` parameter threaded through every function) since
    # tennis_ingest.py's own match_key format already bakes the tour in
    # (e.g. "tennisatpmatch|..."); tennis_ingest.ingest_matches(tour)
    # needs that one argument bound, hence a small wrapper (see
    # _ev_ingest_tennis() above) rather than a bare function reference
    # like every other entry here.
    # UNVERIFIED past the venue-ingest layer (bot/tennis_ingest.py itself
    # IS already live-verified from the arb build) — see
    # sharp_odds_client.py's LEAGUE_IDS comment and sharp_ingest.py's
    # normalize_sharp_tennis_match() docstring for what still needs a
    # live pass once SportsGameOdds quota/Pro access allows it.
    ("tennis_atp", "match"): functools.partial(_ev_ingest_tennis, "atp"),
    ("tennis_wta", "match"): functools.partial(_ev_ingest_tennis, "wta"),
    # MLB — a fifth sport for the +EV path, added 2026-09-21 (Michael:
    # "expand market into player props and more related market since
    # there is no volumn" -> chose "Both, low-risk volume now then props";
    # MLB was already fully built on the arb side, so wiring it into +EV
    # is the "low-risk volume now" half). SportsGameOdds oddID convention
    # confirmed live identical to NFL/CFB/tennis (see sharp_ingest.py's
    # _RESOLVERS/_MATCH_KEY/_GAME_KEY entries and CLAUDE.md's MLB +EV
    # wiring note). Extra innings/F5 families are explicitly OUT of scope
    # this pass, matching how NFL periods/1st-half were deferred earlier.
    ("mlb", "game"): _ev_ingest_mlb_game,
    ("mlb", "total"): _ev_ingest_mlb_totals,
    ("mlb", "spread"): _ev_ingest_mlb_spreads,
    ("mlb", "team_total"): _ev_ingest_mlb_team_totals,
}

SHARP_INGEST = {
    "game": sharp_ingest.ingest_sharp_moneylines,
    "total": sharp_ingest.ingest_sharp_totals,
    "spread": sharp_ingest.ingest_sharp_spreads,
    "match": sharp_ingest.ingest_sharp_tennis_match,
    "team_total": sharp_ingest.ingest_sharp_team_totals,
}

LOG_EVAL = {
    ("nfl", "game"): ev_db.log_nfl_game_ev_eval,
    ("nfl", "total"): ev_db.log_nfl_total_ev_eval,
    ("nfl", "spread"): ev_db.log_nfl_spread_ev_eval,
    ("cfb", "game"): ev_db.log_cfb_game_ev_eval,
    ("cfb", "total"): ev_db.log_cfb_total_ev_eval,
    ("cfb", "spread"): ev_db.log_cfb_spread_ev_eval,
    ("cfb", "team_total"): ev_db.log_cfb_team_total_ev_eval,
    ("nfl", "team_total"): ev_db.log_nfl_team_total_ev_eval,
    ("tennis_atp", "match"): ev_db.log_tennis_match_ev_eval,
    ("tennis_wta", "match"): ev_db.log_tennis_match_ev_eval,
    ("mlb", "game"): ev_db.log_mlb_game_ev_eval,
    ("mlb", "total"): ev_db.log_mlb_total_ev_eval,
    ("mlb", "spread"): ev_db.log_mlb_spread_ev_eval,
    ("mlb", "team_total"): ev_db.log_mlb_team_total_ev_eval,
}
