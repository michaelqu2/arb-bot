"""
+EV executor — the single-leg analogue of bot/executor.py. Recheck the
specific contract's live price -> confirm the edge still clears
MIN_EV_EDGE -> send ONE order. There is no second leg to hedge with here:
a +EV bet is a genuinely UNHEDGED position, unlike the arb executor's
locked two-leg pair. `config.EV_DRY_RUN=True` (default) logs exactly what
it would send, with a real pre-trade price recheck, but sends nothing.

Originally built behind the SAME `config.DRY_RUN` flag as arb's executor
(2026-09-13, Michael's explicit direction: build the FULL pipeline up to
and including dry-run simulation, but stop short of the real
order-placement HTTP calls). Split onto its OWN `config.EV_DRY_RUN` flag
2026-09-16 once real order placement was built and verified end-to-end
(see CLAUDE.md's "Real order placement" section) and arb still had no
proven edge while +EV had already found a real signal — flipping one
shared flag would have turned on real orders for BOTH strategies despite
their very different evidence bases. `_place_kalshi_order`/`_place_
polymarket_order` are still REUSED from bot/executor.py, not duplicated —
exactly ONE place in this codebase ever implements the actual HTTP calls,
just now gated by two independent switches instead of one.
"""

import logging
import time

from . import config, db, ev_bet_analysis, ev_bridge, ev_liveness, ev_scanner, executor
from .ev_registry import VENUE_INGEST

# ev_live calls the executor on every price tick; the same "flagged" refusal once a minute per
# bet is enough (2026-11-30: 728 MB of log in 8 hours).
_said: dict = {}


def _say_again(k, every_s: float = 60.0) -> bool:
    now = time.monotonic()
    if now - _said.get(k, -1e9) < every_s:
        return False
    _said[k] = now
    return True


log = logging.getLogger("arb_bot.ev_executor")


class LegFailure(Exception):
    pass


def _refetch_venue_record(matched):
    """
    Re-run the SAME production ingest function ev_main.py's own polling
    loop uses (not a bespoke second "get one fresh price" path) and pull
    out the one record matching this match_key. Reuses the ALREADY-TESTED
    per-family decode logic (spread's cover_is_long backwards-reading
    gotcha included) instead of re-deriving it a second time here, which
    is exactly the kind of duplicated-logic risk CLAUDE.md's core-risk
    section warns about.
    """
    ingest_fn = VENUE_INGEST.get((matched.sport, matched.family))
    if ingest_fn is None:
        return None
    try:
        catalog = ingest_fn()
    except Exception as e:  # noqa: BLE001
        log.error("Recheck ingest failed for %s: %s", matched.match_key, e)
        return None

    records = catalog.kalshi if matched.venue == "kalshi" else catalog.polymarket
    for r in records:
        if r.match_key == matched.match_key:
            return r
    return None


def _polymarket_side_for_outcome(matched, outcome: str) -> str:
    """
    Which physical Polymarket US side ("long"/"short") prices `outcome`.
    Total: long is always Over. Team_total: long is always Yes (both
    physical Polymarket sides carry the SAME team tag, not a complementary
    team-vs-team pair - see cfb_ingest.NormalizedTeamTotal's docstring;
    confirmed live, no cover_is_long-style decode exists for this family).
    Spread: flips per market - reads the SAME `cover_is_long` field the
    ingest layer already decoded from the market's literal settlement
    description, rather than re-deriving the pos/neg gotcha here too.
    Moneyline/match-winner ("game"/"match"): reads the outcome's own
    recorded `price_source` (set once at ingest time on every Polymarket
    Side, "pmus_long_quote"/"pmus_short_quote") rather than assuming
    `matched.away` is always long — true for NFL/CFB (confirmed live: away
    is always long) but NOT for tennis, where player_a/player_b are just
    sorted alphabetically with no fixed relationship to long/short
    (bot/tennis_ingest.py). Falls back to the away-is-long assumption only
    if a record genuinely lacks price_source.

    REAL BUG found live 2026-09-19 (Michael: "there is DEFINITELY a lot of
    opportunity with polymarket. try to figure out bug if it exists"):
    before this branch existed, team_total fell into the spread branch
    below, which requires `matched.venue_record.cover_is_long` - a field
    team_total records never have (confirmed above) - so `getattr(...,
    None)` always returned None and this function ALWAYS raised
    ValueError for a team_total Polymarket outcome, silently caught by
    bot/ev_main.py's per-match try/except and logged as an error. Every
    real Polymarket CFB team_total +EV opportunity since that family was
    wired in (2026-09-18) has been failing this way - a direct, concrete
    answer to "why doesn't polymarket ever trade", at least for this one
    family, not just the already-documented thin-quote/low-confidence
    blocks found investigating the other families.
    """
    if matched.family == "total":
        return "long" if outcome == "over" else "short"
    if matched.family == "team_total":
        return "long" if outcome == "yes" else "short"
    if matched.family in ("game", "match"):
        side = matched.venue_record.sides.get(outcome)
        price_source = getattr(side, "price_source", None)
        if price_source in ("pmus_long_quote", "pmus_short_quote"):
            return "long" if price_source == "pmus_long_quote" else "short"
        return "long" if outcome == matched.away else "short"

    cover_is_long = getattr(matched.venue_record, "cover_is_long", None)
    if cover_is_long is None:
        raise ValueError(
            f"spread record for {matched.match_key} has no cover_is_long decode")
    is_cover = outcome == "cover"
    return "long" if (is_cover == cover_is_long) else "short"


def execute_ev_opportunity(matched, opportunity: dict, risk_manager,
                           trade_size_dollars: float | None = None,
                           source: str = "pregame"):
    """
    `matched` is a bot.ev_matcher.MatchedVsSharp, `opportunity` one dict
    from bot.ev_scanner.check_ev_opportunities(matched). `source`
    distinguishes bot.ev_main ("pregame", the default) from bot.ev_live
    ("live", wired in 2026-09-18) purely for bot/ev_bet_analysis.py's
    reporting - it changes nothing about how the trade itself is decided
    or sized.

    Recheck the live price -> confirm the edge still clears
    config.MIN_EV_EDGE -> send ONE order. Refuses outright to touch a
    flagged match, exactly like bot/executor.py does for arb.

    `trade_size_dollars`: if omitted (the normal case for every real
    caller), computed from `opportunity["net_edge"]` via
    bot/ev_scanner.compute_trade_size() - Michael's explicit direction
    2026-09-18 ("trade based on the percentage of profit"), replacing the
    old flat config.EV_TRADE_SIZE_DOLLARS. Kept as an explicit override
    parameter (not removed) only so tests can pin a specific dollar
    amount without also pinning the sizing formula's exact output.
    """
    key = matched.match_key
    outcome = opportunity["outcome"]
    if trade_size_dollars is None:
        trade_size_dollars = ev_scanner.compute_trade_size(
            opportunity["net_edge"], opportunity["fair_prob"])

    if matched.flags:
        if _say_again((key, outcome, matched.venue)):
            log.warning("Not executing %s %s (%s) - match is flagged: %s",
                        key, outcome, matched.venue, " | ".join(matched.flags))
        return None

    # Added 2026-09-20 (Michael: "some of them are too high odds (+2000).
    # create a cap since these high odds are generally not sustainable
    # and very inaccurate with sharp books"). Checked the real data before
    # picking a number: EVERY one of 17 resolved real bets with
    # fair_prob < 30% had LOST (0-17, -105% ROI on average across three
    # separate probability bands) - not a hunch, a clean, total losing
    # streak. The 30-50% band was also net negative (13-30, -18.9% ROI);
    # only 50%+ (favorites) was profitable (24-11 combined, +34% to +57%
    # ROI). Set the floor at the exact boundary the clean 0-17 losing
    # streak ends, not at Michael's own looser "+2000" example (~4.8%
    # implied probability) - our worst historical bet was already a much
    # tamer +1621 (~5.8%) and still lost, so a floor anywhere near +2000
    # wouldn't have actually excluded anything seen so far. This is a
    # floor only (reject bets that are TOO much of a longshot) - the
    # high-probability end showed no such problem, so there's no
    # matching ceiling.
    if opportunity["fair_prob"] < config.EV_MIN_FAIR_PROB:
        log.warning(
            "Not executing %s %s (%s) - fair_prob %.3f is below "
            "EV_MIN_FAIR_PROB (%.2f): sharp consensus is far less "
            "reliable this far into longshot territory, and every "
            "sub-30%% real bet placed so far has lost.",
            key, outcome, matched.venue, opportunity["fair_prob"],
            config.EV_MIN_FAIR_PROB)
        return None

    # Added 2026-09-21 (Michael: "fix the +ev based on what is losing
    # money... double check everything") - see config.EV_TOTAL_MAX_EDGE's
    # comment for the real data behind this: 'total' bets get WORSE, not
    # better, as their apparent edge grows, the opposite of every other
    # family - a large apparent edge on a near-50/50 combined-score line
    # is the classic signature of noise/staleness, not real value.
    if matched.family == "total" and opportunity["net_edge"] >= config.EV_TOTAL_MAX_EDGE:
        log.warning(
            "Not executing %s %s (%s) - net_edge %.3f on a 'total' bet is "
            ">= EV_TOTAL_MAX_EDGE (%.2f): real data shows 'total' edges "
            "this large are noise, not signal (ROI gets WORSE as edge "
            "grows for this family specifically).",
            key, outcome, matched.venue, opportunity["net_edge"],
            config.EV_TOTAL_MAX_EDGE)
        return None

    # Same real gap as bot/executor.py's mirror check (found 2026-09-16
    # building order placement): ev_main.py's polling loop calls this
    # again every cycle for every opportunity still clearing MIN_EV_EDGE
    # - a +EV mispricing against a stable sharp consensus can persist for
    # a while (more so than an arb gap), so without this, the SAME
    # unhedged outcome could get bet on repeatedly instead of once. Keyed
    # on match_key+outcome, not match_key alone, since one match can have
    # several genuinely distinct +EV outcomes (e.g. moneyline home vs
    # away) that are each their own separate bet, not duplicates of each
    # other.
    dedup_key = f"{key}|{outcome}"
    if risk_manager.has_executed(dedup_key):
        log.info(
            "Already attempted %s %s (%s) this run — refusing to bet the "
            "same outcome twice.", key, outcome, matched.venue)
        return None

    # REAL BUG found live 2026-09-19 (a fresh ~10h run found 5 real
    # duplicate positions, real money, real Kalshi money on the exact
    # same contract): the in-memory check above only guards against a
    # repeat WITHIN one process's own RiskManager - it has no idea
    # bot.ev_main (pregame) and bot.ev_live (live) are two SEPARATE
    # processes that can both reach this same match_key+outcome (a game
    # ev_main bets pregame later "goes live" and gets independently
    # re-evaluated by ev_live, which has never seen ev_main's fill).
    # db.has_real_ev_fill() is the cross-process source of truth, same
    # pattern as the daily-budget/concurrent-position checks below.
    if db.has_real_ev_fill(key, outcome):
        log.info(
            "Already have a REAL fill for %s %s (%s) from another process "
            "- refusing to bet the same outcome twice.", key, outcome, matched.venue)
        return None

    # Added 2026-09-21 (Michael: "I also think betting both side like
    # (putting seahawks win at first then cardinals win next) isn't very
    # good"), SOFTENED the same day (Michael: "i dont want to limit both
    # sides too much, make sure that still enough volumn for bets") - a
    # first version blocked this outright; a +EV bet IS unhedged (taking
    # both sides just pays fees on whichever leg loses, unlike arb's
    # two-leg lock), but an outright ban throws away real volume on cases
    # where the second side's edge is genuinely strong (the market/sharp
    # view moved enough since the first bet that both can independently
    # be real value). Recorded here (cheap, one query) and enforced later
    # as a HIGHER edge bar instead of a hard refusal - see the
    # EV_OPPOSITE_SIDE_MIN_EDGE check below, after the fresh recheck.
    has_opposite_side_fill = db.has_real_ev_fill_for_opposite_outcome(key, outcome)

    allowed, reason = risk_manager.can_trade(trade_size_dollars)
    if not allowed:
        log.warning("Trade blocked by risk manager: %s", reason)
        return None

    # Three DB-backed checks added 2026-09-18, all real-money-only (they
    # read dry_run=0 rows regardless of whether THIS attempt is itself a
    # dry run - a dry-run simulation should still reflect what a real
    # attempt would hit) and all queried fresh from the DB rather than
    # tracked in this process's own memory: bot.ev_main and bot.ev_live
    # are now two separate processes that can BOTH place real trades, so
    # in-memory state in one is invisible to the other - the DB is the
    # only shared source of truth. See config.py's EV_MAX_DAILY_LOSS_
    # DOLLARS/EV_MAX_CONCURRENT_POSITIONS/EV_KILL_SWITCH_* comments.
    spent_today = db.today_ev_stake_dollars()
    if spent_today + trade_size_dollars > config.EV_MAX_DAILY_LOSS_DOLLARS:
        log.warning(
            "Trade blocked: today's +EV stake $%.2f + this $%.2f trade "
            "would exceed the $%.2f daily budget.",
            spent_today, trade_size_dollars, config.EV_MAX_DAILY_LOSS_DOLLARS)
        return None

    open_count = db.count_open_real_ev_fills()
    if open_count >= config.EV_MAX_CONCURRENT_POSITIONS:
        log.warning(
            "Trade blocked: already at EV_MAX_CONCURRENT_POSITIONS (%d) "
            "real open positions.", config.EV_MAX_CONCURRENT_POSITIONS)
        return None

    # Added 2026-09-19 (Michael: "make sure that not too many bets are in
    # the same game") - counts ANY real bet already placed on this exact
    # real-world game, any family/outcome, not just this specific
    # match_key+outcome (the dedup check above already handles that
    # narrower case). See config.EV_MAX_BETS_PER_GAME's comment for the
    # real incident (14 of 25 fills on one game) this guards against.
    game_bet_count = db.count_real_ev_fills_for_game(
        matched.away, matched.home, matched.game_date.isoformat())
    if game_bet_count >= config.EV_MAX_BETS_PER_GAME:
        log.warning(
            "Trade blocked: already %d real bet(s) on %s @ %s (%s) - "
            "EV_MAX_BETS_PER_GAME (%d) reached, refusing to stack more "
            "correlated exposure on the same game.",
            game_bet_count, matched.away, matched.home,
            matched.game_date, config.EV_MAX_BETS_PER_GAME)
        return None

    health = ev_bet_analysis.trading_health_check()
    if not health["keep_trading"]:
        log.warning("Trade blocked by trading_health_check: %s", health["reason"])
        return None

    # --- Step 1: re-check the live price right now ---
    fresh_record = _refetch_venue_record(matched)
    if fresh_record is None:
        log.info("Could not refetch %s (%s) on recheck - skipping.",
                key, matched.venue)
        return None

    fresh_side = fresh_record.sides.get(outcome)
    if fresh_side is None or fresh_side.ask is None:
        log.info("No live ask on recheck for %s %s (%s) - skipping.",
                key, outcome, matched.venue)
        return None

    # REAL BUG found live 2026-09-19 (Michael: "pnl is clearly wrong"):
    # bot/ev_spread_reconstruct.py deliberately emits BOTH signed
    # combinations of a spread ladder rung ("texas tech covers -7.5" AND
    # "houston does NOT cover +7.5") as separate MatchedVsSharp records -
    # correct, since they're genuinely different sharp-consensus lookups.
    # But both can independently clear MIN_EV_EDGE and both trade through
    # the IDENTICAL physical Kalshi contract (same ticker, same yes/no
    # side) - confirmed on two real pairs of fills (ids 5+6 and 22+23,
    # 2026-09-18, both literally the same (ref, side) bought twice, ~10s
    # apart, $5.52+$5.52 and $15+$15 of real money on what was actually
    # ONE position, not two). The match_key|outcome dedup above can never
    # catch this since match_key differs by design (different team/line
    # framing of the same contract). Guard on the real physical contract
    # instead - only meaningful for kalshi, where reconstruction can
    # create this; Polymarket US opportunities are never reconstructed.
    if matched.venue == "kalshi":
        contract_side = ev_bridge.kalshi_contract_side(fresh_record, outcome, fresh_side)
        contract_key = f"kalshi_contract|{fresh_side.ref}|{contract_side}"
        if risk_manager.has_executed(contract_key):
            log.info(
                "Already attempted this exact Kalshi contract (%s side %s) "
                "this run via a different match_key/outcome (%s %s) - "
                "refusing to double up on the same real position.",
                fresh_side.ref, contract_side, key, outcome)
            return None
        # Cross-process analogue of the in-memory check above - same
        # ev_main/ev_live blind spot db.has_real_ev_fill() fixes for
        # match_key|outcome, found the same day.
        if db.has_real_ev_fill_for_contract(fresh_side.ref, contract_side):
            log.info(
                "Already have a REAL fill on this exact Kalshi contract "
                "(%s side %s) from another process - refusing to double "
                "up on the same real position.", fresh_side.ref, contract_side)
            return None

    fee_coef = ev_scanner._FEE_COEF.get((matched.venue, matched.sport))
    if fee_coef is None:
        log.error("No fee coefficient for venue=%s sport=%s - skipping.",
                  matched.venue, matched.sport)
        return None

    # Added 2026-09-19, found live investigating "make sure the expected
    # gain is accurate": a real fill (cfbspread houston|7.5 cover, ask
    # $0.02 vs a fair_prob of 0.50 - a 48-point gap) single-handedly
    # inflated that day's whole "Expected PnL" figure to $358 from that
    # ONE row, the exact signature of the "thin/stale one-lot quote"
    # pattern the arb side has full depth/trade-freshness protection for
    # (bot/live_detector.py's sweep_cost/_trade_freshness_notes) but
    # bot/ev_executor.py never got, deferred at the time ("we can build
    # that thing once my limit resets"). A genuine full depth check needs
    # the live order-book ladder ev_executor doesn't have access to (it
    # only does a REST top-of-book recheck, no WS book) - real future
    # work, not done here. This is a cheaper, immediately buildable
    # partial guard: refuse a price implausibly far from the sharp
    # consensus's own fair_prob, the same diagnostic signature every
    # thin-quote incident in this project has shared, without needing
    # book depth data at all.
    gap = abs(opportunity["fair_prob"] - fresh_side.ask)
    if gap > config.EV_MAX_ASK_FAIR_GAP:
        log.warning(
            "Trade blocked: %s %s (%s) ask %.3f is %.3f away from fair_prob "
            "%.3f (> EV_MAX_ASK_FAIR_GAP %.2f) - looks like a thin/stale "
            "quote, not a real price.", key, outcome, matched.venue,
            fresh_side.ask, gap, opportunity["fair_prob"], config.EV_MAX_ASK_FAIR_GAP)
        return None

    net_edge = ev_scanner.compute_edge(
        fresh_side.ask, opportunity["fair_prob"], fee_coef)
    if net_edge <= config.MIN_EV_EDGE:
        log.info("Opportunity for %s %s gone on recheck (net edge %.3f) - "
                "skipping.", key, outcome, net_edge)
        return None

    if has_opposite_side_fill and net_edge < config.EV_OPPOSITE_SIDE_MIN_EDGE:
        log.warning(
            "Not executing %s %s (%s) - already have a REAL fill on the "
            "OPPOSITE side of this proposition, and this edge (%.3f) "
            "doesn't clear the higher EV_OPPOSITE_SIDE_MIN_EDGE bar (%.2f) "
            "that applies when both sides are in play.",
            key, outcome, matched.venue, net_edge, config.EV_OPPOSITE_SIDE_MIN_EDGE)
        return None

    # Committing to a real send attempt from here on - mark it BEFORE
    # sending, unconditionally, same reasoning as bot/executor.py's mirror.
    risk_manager.mark_executed(dedup_key)
    if matched.venue == "kalshi":
        risk_manager.mark_executed(
            f"kalshi_contract|{fresh_side.ref}|{ev_bridge.kalshi_contract_side(fresh_record, outcome, fresh_side)}")

    # --- Step 2: send the ONE leg (no second leg to hedge with) ---
    log.info("Sending +EV order for %s %s (%s) @ %.4f, size $%.2f "
             "(EV_DRY_RUN=%s)", key, outcome, matched.venue, fresh_side.ask,
             trade_size_dollars, config.EV_DRY_RUN)

    # Computed regardless of EV_DRY_RUN so both the real send AND the fill
    # log below (db.log_ev_fill) always record the side that WOULD be/was
    # actually sent - not a placeholder.
    if matched.venue == "kalshi":
        # NOT hardcoded "yes" - a reconstructed spread record's "cover"
        # side (bot/ev_spread_reconstruct.py) trades through the OTHER
        # team's own ticker, buying NO on it, not YES. getattr/"yes"
        # fallback covers every other Side type in this codebase that
        # doesn't carry the field at all (moneyline/total sides, where
        # "yes" is always correct anyway).
        side_sent = ev_bridge.kalshi_contract_side(fresh_record, outcome, fresh_side)
    else:
        side_sent = _polymarket_side_for_outcome(matched, outcome)

    if config.EV_DRY_RUN:
        result = executor._dry_run_order(
            matched.venue, key, outcome, fresh_side.ask, trade_size_dollars)
    elif matched.venue == "kalshi":
        result = executor._place_kalshi_order(
            fresh_side.ref, side_sent, fresh_side.ask, trade_size_dollars)
    else:
        result = executor._place_polymarket_order(
            fresh_side.ref, side_sent, fresh_side.ask, trade_size_dollars)

    filled = result and result.get("status") == "filled"
    if not filled:
        log.warning("Order not filled for %s %s (%s).", key, outcome, matched.venue)
        return None

    fill_price = result.get("fill_price") or fresh_side.ask

    # REAL BUG found live 2026-09-20 (Michael: "check the report and fix
    # accordingly"): db.log_ev_fill() used to be handed the ORIGINAL
    # `opportunity` dict unchanged - its ask/net_edge/fee are whatever the
    # CALLER computed before this function ever ran its own fresh recheck
    # above (Step 1), not the fresh_side.ask/net_edge that actually cleared
    # EV_MAX_ASK_FAIR_GAP and MIN_EV_EDGE and got sent to the exchange.
    # Confirmed on a real fill (id=108, nflspread titans|6.5 cover): the
    # logged row showed ask=0.06 (a stale, WS-driven price from whenever
    # bot/ev_live.py last recomputed its combo) while the ACTUAL order was
    # sent at the fresh-rechecked 0.41 - a 35-point gap between what was
    # LOGGED and what was actually TRADED ON, silently corrupting every
    # edge-band/fair_prob-band/CLV calculation built on top of ev_fills
    # for any row where the caller's combo had drifted from the fresh
    # recheck (common - ev_live.py's combos are built from WS ticks that
    # can be seconds to minutes older than this function's own REST
    # recheck). fair_prob/n_books are untouched deliberately - they were
    # never rechecked here (the sharp side refreshes on its own separate
    # cadence), so opportunity's own values for those two are still
    # correct; only ask/net_edge/fee actually get refreshed in Step 1
    # above, so only those three are corrected before logging.
    logged_opportunity = dict(opportunity)
    logged_opportunity["ask"] = fresh_side.ask
    logged_opportunity["net_edge"] = net_edge
    logged_opportunity["fee"] = fee_coef * fresh_side.ask * (1.0 - fresh_side.ask)

    # Added 2026-09-22 (Michael: "Bucket bets by game-time-remaining at
    # placement... tag every live bet with % of game elapsed") - computed
    # HERE, at the real decision moment, not reconstructed later - see
    # bot/ev_liveness.elapsed_fraction()'s own docstring.
    elapsed_pct = ev_liveness.elapsed_fraction(matched.sharp_record, matched.sport)

    fill_id = None
    try:
        fill_id = db.log_ev_fill(matched, logged_opportunity, side_sent, config.EV_DRY_RUN,
                                 fill_price, trade_size_dollars, source=source,
                                 elapsed_pct_at_decision=elapsed_pct)
        # ev_bridge (imported at the top): the tracker's simulation follows the bot's own bets (2026-11-28)
        ev_bridge.log_placed(fill_id, matched, outcome, fill_price, logged_opportunity.get("fair_prob"),
                             logged_opportunity.get("net_edge"), trade_size_dollars, config.EV_DRY_RUN, source)
    except Exception as e:  # noqa: BLE001 - losing the log row must not lose the fill
        log.error("Could not record ev_fill for %s %s (%s) - THE LOG LINE "
                  "ABOVE/BELOW IS THE ONLY RECORD, don't miss it: %s",
                  key, outcome, matched.venue, e)

    # Unlike arb's two-leg fill, PnL here is NOT known immediately - this
    # is an unhedged position that only resolves when the game ends, so
    # record it as an OPEN position (position_closed=False), never a
    # fabricated instant PnL the way arb's execute_matched_opportunity does.
    risk_manager.record_fill_result(0.0, position_closed=False)
    log.info("+EV order filled for %s %s (%s) @ %.4f - resolves with the "
             "game, not immediately (unhedged, unlike arb).",
             key, outcome, matched.venue, fresh_side.ask)
    # fill_id: lets the caller (bot/ev_live.py, for a REAL live fill only)
    # schedule the short-horizon post-bet snapshot this same fill needs -
    # see that module's docstring on why "closing line" is meaningless for
    # an in-game bet and what replaces it. None on a dry-run or a logging
    # failure - both correctly skip scheduling any snapshot for a fill
    # that isn't real or was never actually recorded.
    return {"status": "filled", "fill_price": fresh_side.ask, "fill_id": fill_id}
