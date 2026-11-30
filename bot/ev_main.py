"""
The PRE-GAME +EV sharp-book comparison loop — one of TWO separate builds
(Michael, 2026-09-13: "lets seperate two build. one build is live ingame
only... another is just pregame that does everything"). This one covers
every matched NFL/CFB market, pre-game AND up through kickoff, but STOPS
acting on a specific game the moment bot/ev_liveness.is_live() says it's
actually in progress — bot/ev_live.py picks it up from there. The two
builds partition every matched game between them rather than double-
processing the same one; see bot/ev_liveness.py's docstring for how
"is it live" gets decided (Polymarket's own live-state signal, with a
scheduled-kickoff time-window fallback for Kalshi-only matches or when
Polymarket's data is degraded).

A SEPARATE process from bot/main.py on purpose — the same reasoning
bot/live_detector.py already established for running alongside
bot/main.py instead of inside it: this strategy pulls from a THIRD data
source (SportsGameOdds) with a hard 10 req/min free-tier rate limit (see
bot/sharp_odds_client.py), completely incompatible with bot/main.py's
~15s Kalshi/Polymarket cycle — one full NFL+CFB ingest already takes
minutes just to stay under that limit.

Each cycle, for every (sport, family) pair: ingest the venue records
(reusing the SAME production nfl_ingest.py/cfb_ingest.py this project's
arb path already uses — no new venue-side parsing), ingest the sharp
consensus (bot/sharp_ingest.py), match each venue independently against
the sharp consensus (bot/ev_matcher.py — Kalshi and Polymarket US are
matched separately since a +EV bet is a single unhedged position on ONE
venue, not a two-leg pair), score every side (bot/ev_scanner.py), and log
an eval row for every matched item every cycle plus an opportunity row
for anything clearing config.MIN_EV_EDGE — UNLESS the game is already
live, in which case this cycle skips it entirely (no eval row, no
opportunity check, no executor call) and logs a one-line handoff note.

Every opportunity that clears config.MIN_EV_EDGE is handed to
bot/ev_executor.py's execute_ev_opportunity(), the SAME way bot/main.py's
_process_matched_game() hands an arb opportunity to bot/executor.py — the
EV_DRY_RUN gate (config.py, default True, SEPARATE from arb's own DRY_RUN
— see config.py's "+EV real order placement" section, 2026-09-16) lives
in ev_executor itself, not here, so under EV_DRY_RUN this only ever logs
what it WOULD send. This RiskManager instance is built with +EV's own,
smaller trade-size/loss caps (config.EV_TRADE_SIZE_DOLLARS/_MAX_DAILY_
LOSS_DOLLARS/_MAX_CONCURRENT_POSITIONS), not arb's.

python -m bot.ev_main
"""

import concurrent.futures
import logging
import time

from . import config, db, ev_bet_analysis, ev_db, ev_executor, ev_liveness, ev_matcher, ev_recalibrate, ev_scanner
from .ev_registry import LOG_EVAL, SHARP_INGEST, VENUE_INGEST
from .risk_manager import RiskManager

log = logging.getLogger("arb_bot.ev_main")

# Kept as module-level aliases (not just imported and used inline) since
# bot/ev_live.py and tests reference these by their ev_main.-qualified
# names too - see bot/ev_registry.py's docstring for why the actual dicts
# live there instead of here (breaks a circular import with ev_executor).
_VENUE_INGEST = VENUE_INGEST
_SHARP_INGEST = SHARP_INGEST
_LOG_EVAL = LOG_EVAL


def _process_matched(matched, cycle_ts, log_eval, risk_manager):
    if ev_liveness.is_live(matched):
        # Handed off to bot/ev_live.py - this cycle does NOT log an eval
        # row, check opportunities, or touch the executor for this game.
        # No DB row is a real gap in game_evals-style "every cycle, even
        # when nothing interesting happened" coverage for pre-game data,
        # but that's intentional: bot/ev_live.py owns this game's data
        # from here (its own JSONL window log), not this table.
        log.info("%s %s %s (%s) is now live - handing off to bot.ev_live",
                 matched.sport, matched.family, matched.match_key, matched.venue)
        return

    log_eval(cycle_ts, matched, ev_scanner.best_ev_opportunity(matched))

    if matched.flags:
        log.warning("FLAGGED %s %s %s (%s): %s", matched.sport, matched.family,
                   matched.match_key, matched.venue, " | ".join(matched.flags))

    for opp in ev_scanner.check_ev_opportunities(matched):
        tag = "  [FLAGGED]" if matched.flags else ""
        log.info(
            "+EV OPPORTUNITY %s %s %s %s: %s @ %.3f  fair=%.3f  n_books=%d  "
            "fee=%.3f  net_edge=%.3f%s",
            matched.venue, matched.sport, matched.family, matched.match_key,
            opp["outcome"], opp["ask"], opp["fair_prob"], opp["n_books"],
            opp["fee"], opp["net_edge"], tag,
        )
        ev_db.log_ev_opportunity(matched.sport, matched.family,
                                 matched.match_key, matched.venue, opp)
        # DRY_RUN-gated inside ev_executor itself (config.DRY_RUN, default
        # True) - this call always happens, but under DRY_RUN it only logs
        # what it would have sent. Same "hand every qualifying opportunity
        # to the executor, let the executor decide" pattern bot/main.py's
        # _process_matched_game() uses for arb. trade_size_dollars is left
        # unset (None) so ev_executor computes it from this opportunity's
        # own net_edge via ev_scanner.compute_trade_size() - see that
        # function's docstring (Michael, 2026-09-18: "trade based on the
        # percentage of profit").
        ev_executor.execute_ev_opportunity(matched, opp, risk_manager, source="pregame")


def _poll_family(sport: str, family: str, cycle_ts: float, risk_manager):
    # REORDERED 2026-09-21 (Michael: "lets fix this completely" - the
    # Polymarket rate-limit fix): sharp data is now fetched FIRST, before
    # venue ingest, so its match_keys can be passed into venue ingest as
    # `relevant_match_keys` - see bot/ev_registry.py's module comment and
    # bot/polymarket_price_filter.py's docstring for the full design. This
    # lets a Polymarket-only +EV opportunity (real sharp coverage, no
    # Kalshi counterpart) still get its price fetched, instead of the
    # venue ingest dropping it purely because it filtered against Kalshi
    # alone. Sharp ingest has no dependency on venue data at all, so this
    # reordering is free - nothing else about either ingest step changed.
    try:
        sharp_result = _SHARP_INGEST[family](sport)
    except Exception as e:  # noqa: BLE001
        log.error("%s %s sharp ingest failed this cycle: %s", sport, family, e)
        return

    sharp_match_keys = {r.match_key for r in sharp_result.records}
    try:
        catalog = _VENUE_INGEST[(sport, family)](relevant_match_keys=sharp_match_keys)
    except Exception as e:  # noqa: BLE001
        log.error("%s %s venue ingest failed this cycle: %s", sport, family, e)
        return

    log.info(
        "Cycle (%s %s): %d Kalshi, %d Polymarket US, %d sharp records, "
        "%d sharp ingest-rejects",
        sport, family, len(catalog.kalshi), len(catalog.polymarket),
        len(sharp_result.records), len(sharp_result.rejects),
    )

    log_eval = _LOG_EVAL[(sport, family)]
    for venue, records in (("kalshi", catalog.kalshi),
                           ("polymarket_us", catalog.polymarket)):
        matched, rejects = ev_matcher.match_against_sharp(
            records, sharp_result.records, venue, sport, family)
        for rej in rejects:
            log.warning("%s %s vs sharp MATCH REJECT (%s) %s: %s",
                       sport, family, venue, rej.match_key, rej.reason)
        # every price read -> the tracker's screener + paper simulation
        # (bot/ev_bridge.py); in-play games are published by bot/ev_live.py
        try:
            from . import ev_bridge
            ev_bridge.publish([m for m in matched if not ev_liveness.is_live(m)])
        except Exception as e:  # noqa: BLE001
            log.error("ev_bridge publish failed: %s", e)
        for m in matched:
            try:
                _process_matched(m, cycle_ts, log_eval, risk_manager)
            except Exception as e:  # noqa: BLE001 - one bad match shouldn't kill the cycle
                log.error("Error processing %s (%s): %s", m.match_key, venue, e)


def poll_once(risk_manager, cycle_ts: float | None = None):
    """
    Added 2026-09-20 (Michael: "can we trying to drop pregame poll to 1s
    or something similar"): runs every (sport, family) pair's own
    _poll_family() CONCURRENTLY via a thread pool instead of one after
    another. Measured before changing this: a full sequential cycle took
    64.6s wall-clock, almost entirely network I/O (Kalshi + Polymarket +
    SportsGameOdds, none of the ten pairs' fetches depend on each other's
    results) - genuine real-thread concurrency overlaps that I/O wait
    despite the GIL, cutting real cycle time toward whichever single
    family is slowest rather than the sum of all ten. Safe by
    construction: each family's match_keys are prefixed by that family
    (e.g. "nflgame|" vs "nflspread|"), so two threads can never race on
    the same dedup key/DB row. _poll_family() itself is completely
    unchanged - only how many of them run at once changed.
    """
    cycle_ts = cycle_ts if cycle_ts is not None else time.time()
    families = list(_VENUE_INGEST)
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=config.EV_POLL_MAX_WORKERS) as pool:
        futures = {
            pool.submit(_poll_family, sport, family, cycle_ts, risk_manager): (sport, family)
            for sport, family in families
        }
        for future in concurrent.futures.as_completed(futures):
            sport, family = futures[future]
            try:
                future.result()
            except Exception as e:  # noqa: BLE001 - one bad family shouldn't kill the cycle
                log.error("Error polling %s %s: %s", sport, family, e)


def main():
    db.init_db()
    # Polymarket's events list only carries each game's WINNER market since
    # ~2026-10-16; spreads/totals/team totals need the full event (same fix
    # bot/live_detector.py got 2026-10-24). Without this the +EV bot saw 0
    # Polymarket spreads/totals (found 2026-11-26).
    from . import polymarket_client
    polymarket_client.enable_full_event_markets()
    # Track how every bet's line moves after the fill until kickoff (2026-11-26,
    # Michael: "track the clv line (how lines move right after i bet) very
    # carefully") - its own thread, read-only, see bot/ev_line_tracker.py.
    from . import ev_line_tracker
    ev_line_tracker.start_thread()
    # +EV's OWN, smaller risk caps (config.EV_TRADE_SIZE_DOLLARS/
    # _MAX_DAILY_LOSS_DOLLARS/_MAX_CONCURRENT_POSITIONS), separate from
    # arb's bot/main.py RiskManager instance - a +EV bet is unhedged, so it
    # gets its own, more conservative caps rather than reusing arb's, which
    # were sized for hedged-pair slippage risk. See config.py's "+EV real
    # order placement" section, added 2026-09-16.
    risk_manager = RiskManager(
        max_trade_size_dollars=config.EV_TRADE_SIZE_MAX_DOLLARS,
        max_daily_loss_dollars=config.EV_MAX_DAILY_LOSS_DOLLARS,
        max_concurrent_positions=config.EV_MAX_CONCURRENT_POSITIONS,
    )
    log.info(
        "Starting +EV sharp-book scanner (separate process from bot/main.py "
        "- see this module's docstring for why). Cycle interval: %ds, "
        "fill-resolution interval: %ds",
        config.EV_POLL_INTERVAL_SECONDS, config.EV_RESOLVE_INTERVAL_SECONDS,
    )
    next_resolve_ts = 0.0  # due immediately on the first loop iteration
    next_recalibrate_ts = 0.0  # due immediately on the first loop iteration
    while True:
        poll_once(risk_manager)

        # Added 2026-09-16, the same day EV_DRY_RUN went live: without
        # this, a real fill sits in ev_fills until a human remembers to
        # run `python -m bot.ev_bet_analysis` by hand - games take days
        # to resolve, so nothing else in this loop would ever check.
        if time.time() >= next_resolve_ts:
            try:
                summary = ev_bet_analysis.resolve_pending()
                log.info("ev_fills resolution pass: %s", summary)
            except Exception as e:  # noqa: BLE001 - a bad resolve pass must not kill the loop
                log.error("ev_fills resolution pass failed: %s", e)
            next_resolve_ts = time.time() + config.EV_RESOLVE_INTERVAL_SECONDS

        # Added 2026-09-21 (Michael: "dont keep it stale. keep adapting
        # based on the results and how it works. This should be
        # dynamic.") - re-derives EV_SINGLE_BOOK_MIN_EDGE/EV_MAX_BOOK_
        # DISAGREEMENT from real resolved fills on its own cadence, same
        # fail-soft pattern as the resolve pass above.
        if time.time() >= next_recalibrate_ts:
            try:
                summary = ev_recalibrate.recalibrate()
                log.info("Recalibration pass: %s", summary)
            except Exception as e:  # noqa: BLE001 - a bad recalibration pass must not kill the loop
                log.error("Recalibration pass failed: %s", e)
            next_recalibrate_ts = time.time() + config.EV_RECALIBRATE_INTERVAL_SECONDS

        time.sleep(config.EV_POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
