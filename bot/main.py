"""
Entrypoint. Each cycle, for moneyline:

  1. ingest the full MLB catalog from both venues            (bot/mlb_ingest)
  2. pair games that appear on both, with strict checks      (bot/mlb_matcher)
  3. log a price snapshot for every paired game              (bot/db)
  4. log + (in DRY_RUN) simulate any arb that clears the edge threshold

There is no hand-maintained event list anymore. Matches that are flagged
(venues disagree on the odds, missing liquidity, doubleheader) are logged
but never auto-executed — see mlb_matcher / executor.

Totals, spread, and first-5-innings (F5) winner/total/spread all run the
same ingest -> match -> snapshot -> log steps (totals/spread added
2026-09-11; F5 added the same day, once the other two proved out), but
are MONITOR ONLY for now: bot/executor.py only knows how to price-recheck
and send moneyline legs (it calls polymarket_client.get_moneyline_bbo and
assumes away/home orientation), so an opportunity found on any of them is
logged, not executed. That's a separate step for later, once there's a
reason to build it — this one is only about giving every MLB market
family the same dry-run dataset game_evals gives moneyline.
"""

import logging
import os
import time

from . import config, db, polymarket_client
from . import arb_scanner, executor, mlb_ingest, mlb_matcher
from . import cfb_ingest, cfb_matcher
from . import nfl_ingest, nfl_matcher
from . import nfl_periods
from . import tennis_ingest, tennis_matcher
from .risk_manager import RiskManager

# Make sure the directories the log file and SQLite DB live in exist before
# anything tries to open them — otherwise the first run crashes on startup.
os.makedirs(os.path.dirname(config.LOG_PATH), exist_ok=True)
os.makedirs(os.path.dirname(config.DB_PATH), exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(config.LOG_PATH),
        logging.StreamHandler(),
    ],
)
# The polymarket-us SDK logs every HTTP request at INFO — too chatty for a
# loop that makes ~35 bbo calls a cycle.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("polymarket_us").setLevel(logging.WARNING)
log = logging.getLogger("arb_bot")


def _snapshot_game(game):
    """
    Store one price_snapshots row per venue-game. The table is YES/NO
    shaped, so we map: YES = home team wins, NO = away team wins.
    """
    home = game.sides.get(game.home)
    away = game.sides.get(game.away)
    db.log_snapshot(
        game.venue, game.event_ref,
        home.bid if home else None, home.ask if home else None,
        away.bid if away else None, away.ask if away else None,
    )


def _snapshot_total(total):
    """price_snapshots is YES/NO shaped — map YES = Over, NO = Under."""
    over = total.sides.get("over")
    under = total.sides.get("under")
    db.log_snapshot(
        total.venue, total.event_ref,
        over.bid if over else None, over.ask if over else None,
        under.bid if under else None, under.ask if under else None,
    )


def _snapshot_spread(spread):
    """price_snapshots is YES/NO shaped — map YES = covers, NO = doesn't."""
    cover = spread.sides.get("cover")
    no_cover = spread.sides.get("no_cover")
    db.log_snapshot(
        spread.venue, spread.event_ref,
        cover.bid if cover else None, cover.ask if cover else None,
        no_cover.bid if no_cover else None, no_cover.ask if no_cover else None,
    )


def _snapshot_f5_winner(f5win):
    """price_snapshots is YES/NO shaped — F5 winner's sides already ARE yes/no."""
    yes = f5win.sides.get("yes")
    no = f5win.sides.get("no")
    db.log_snapshot(
        f5win.venue, f5win.event_ref,
        yes.bid if yes else None, yes.ask if yes else None,
        no.bid if no else None, no.ask if no else None,
    )


def _snapshot_f5_total(total):
    """F5 analogue of _snapshot_total()."""
    over = total.sides.get("over")
    under = total.sides.get("under")
    db.log_snapshot(
        total.venue, total.event_ref,
        over.bid if over else None, over.ask if over else None,
        under.bid if under else None, under.ask if under else None,
    )


def _snapshot_f5_spread(spread):
    """F5 analogue of _snapshot_spread()."""
    cover = spread.sides.get("cover")
    no_cover = spread.sides.get("no_cover")
    db.log_snapshot(
        spread.venue, spread.event_ref,
        cover.bid if cover else None, cover.ask if cover else None,
        no_cover.bid if no_cover else None, no_cover.ask if no_cover else None,
    )


def _snapshot_tennis_players(record, player_a, player_b):
    """price_snapshots is YES/NO shaped — tennis has no home/away, so this
    is the player-keyed analogue of _snapshot_game() (whose sides are
    keyed by team, this one by canonical player key): YES = player_a,
    NO = player_b. Used by both match winner and set winner, whose sides
    are keyed by player identity rather than a fixed label."""
    a = record.sides.get(player_a)
    b = record.sides.get(player_b)
    db.log_snapshot(
        record.venue, record.event_ref,
        a.bid if a else None, a.ask if a else None,
        b.bid if b else None, b.ask if b else None,
    )


def poll_once(risk_manager):
    cycle_ts = time.time()
    _poll_moneyline(risk_manager, cycle_ts)
    _poll_totals(cycle_ts)
    _poll_spreads(cycle_ts)
    _poll_f5_winners(cycle_ts)
    _poll_f5_totals(cycle_ts)
    _poll_f5_spreads(cycle_ts)
    _poll_cfb_games(cycle_ts)
    _poll_cfb_totals(cycle_ts)
    _poll_cfb_spreads(cycle_ts)
    _poll_cfb_team_totals(cycle_ts)
    _poll_cfb_overtimes(cycle_ts)
    _poll_nfl_games(cycle_ts)
    _poll_nfl_totals(cycle_ts)
    _poll_nfl_spreads(cycle_ts)
    _poll_nfl_team_totals(cycle_ts)
    _poll_nfl_overtimes(cycle_ts)
    _poll_nfl_first_half_winners(cycle_ts)
    _poll_nfl_first_half_totals(cycle_ts)
    _poll_nfl_first_half_spreads(cycle_ts)
    _poll_nfl_first_half_team_totals(cycle_ts)
    for _period in nfl_periods.PERIODS:
        _poll_nfl_period_winners(_period, cycle_ts)
        _poll_nfl_period_spreads(_period, cycle_ts)
        _poll_nfl_period_totals(_period, cycle_ts)
    for _tour in tennis_ingest.TOURS:
        _poll_tennis_matches(_tour, cycle_ts)
        _poll_tennis_totals(_tour, "games", cycle_ts)
        _poll_tennis_spreads(_tour, "games", cycle_ts)
        _poll_tennis_set_winners(_tour, cycle_ts)
        _poll_tennis_spreads(_tour, "sets", cycle_ts)
        _poll_tennis_totals(_tour, "sets", cycle_ts)


def _poll_moneyline(risk_manager, cycle_ts):
    try:
        catalog = mlb_ingest.ingest()
    except Exception as e:  # noqa: BLE001 - one bad cycle shouldn't kill the loop
        log.error("Ingest failed this cycle: %s", e)
        return

    matched, match_rejects = mlb_matcher.match_games(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle: %d Kalshi games, %d Polymarket US games, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for game in matched:
        try:
            _process_matched_game(game, risk_manager, cycle_ts)
        except executor.LegFailure:
            log.error(
                "Leg failure on %s — halting further trading this cycle "
                "for manual review.", game.game_key)
            return
        except SystemExit as e:
            log.critical(str(e))
            raise
        except Exception as e:  # noqa: BLE001 - one bad game shouldn't kill the loop
            log.error("Error processing %s: %s", game.game_key, e)


def _poll_totals(cycle_ts):
    """
    Monitor-only twin of _poll_moneyline for totals (over/under) — see the
    module docstring for why this doesn't call the executor.
    """
    try:
        catalog = mlb_ingest.ingest_totals()
    except Exception as e:  # noqa: BLE001
        log.error("Totals ingest failed this cycle: %s", e)
        return

    matched, match_rejects = mlb_matcher.match_totals(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (totals): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for total in matched:
        try:
            _process_matched_total(total, cycle_ts)
        except Exception as e:  # noqa: BLE001 - one bad total shouldn't kill the loop
            log.error("Error processing %s: %s", total.game_key, e)


def _poll_spreads(cycle_ts):
    """Monitor-only twin of _poll_moneyline for spread (run line)."""
    try:
        catalog = mlb_ingest.ingest_spreads()
    except Exception as e:  # noqa: BLE001
        log.error("Spreads ingest failed this cycle: %s", e)
        return

    matched, match_rejects = mlb_matcher.match_spreads(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (spreads): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("SPREAD MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for spread in matched:
        try:
            _process_matched_spread(spread, cycle_ts)
        except Exception as e:  # noqa: BLE001 - one bad spread shouldn't kill the loop
            log.error("Error processing %s: %s", spread.game_key, e)


def _poll_f5_winners(cycle_ts):
    """Monitor-only twin of _poll_moneyline for F5 winner (away/home/tie)."""
    try:
        catalog = mlb_ingest.ingest_f5_winners()
    except Exception as e:  # noqa: BLE001
        log.error("F5 winner ingest failed this cycle: %s", e)
        return

    matched, match_rejects = mlb_matcher.match_f5_winners(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (F5 winner): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("F5 WINNER MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for f5win in matched:
        try:
            _process_matched_f5_winner(f5win, cycle_ts)
        except Exception as e:  # noqa: BLE001 - one bad match shouldn't kill the loop
            log.error("Error processing %s: %s", f5win.game_key, e)


def _poll_f5_totals(cycle_ts):
    """Monitor-only twin of _poll_moneyline for F5 total."""
    try:
        catalog = mlb_ingest.ingest_f5_totals()
    except Exception as e:  # noqa: BLE001
        log.error("F5 total ingest failed this cycle: %s", e)
        return

    matched, match_rejects = mlb_matcher.match_f5_totals(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (F5 total): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("F5 TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for total in matched:
        try:
            _process_matched_f5_total(total, cycle_ts)
        except Exception as e:  # noqa: BLE001 - one bad total shouldn't kill the loop
            log.error("Error processing %s: %s", total.game_key, e)


def _poll_f5_spreads(cycle_ts):
    """Monitor-only twin of _poll_moneyline for F5 spread."""
    try:
        catalog = mlb_ingest.ingest_f5_spreads()
    except Exception as e:  # noqa: BLE001
        log.error("F5 spread ingest failed this cycle: %s", e)
        return

    matched, match_rejects = mlb_matcher.match_f5_spreads(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (F5 spread): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("F5 SPREAD MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for spread in matched:
        try:
            _process_matched_f5_spread(spread, cycle_ts)
        except Exception as e:  # noqa: BLE001 - one bad spread shouldn't kill the loop
            log.error("Error processing %s: %s", spread.game_key, e)


def _process_matched_game(game, risk_manager, cycle_ts):
    _snapshot_game(game.kalshi)
    _snapshot_game(game.polymarket)

    # the full picture for this game this cycle — every matched game, not
    # just the ones that clear the edge threshold
    db.log_game_eval(cycle_ts, game, arb_scanner.best_combo(game))

    if game.flags:
        state = f" [{game.polymarket.live_state}]" if game.polymarket.live_state else ""
        log.warning("FLAGGED MATCH %s%s: %s", game.game_key, state,
                    " | ".join(game.flags))

    for opp in arb_scanner.check_matched_game(game):
        tag = "  [FLAGGED — logged only, not executable]" if game.flags else ""
        log.info(
            "OPPORTUNITY %s: %s @ %.3f + %s @ %.3f  "
            "combined=%.3f fees=%.3f net_edge=%.3f%s",
            game.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            game.game_key, game.kalshi.event_ref, game.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )
        if not config.CROSS_VENUE_LIVE:
            continue        # cross-venue orders paused (2026-10-22) - logged only
        # LegFailure / SystemExit propagate to poll_once, which stops the
        # cycle (leg failure) or the whole bot (kill switch).
        executor.execute_matched_opportunity(
            game, opp, risk_manager,
            trade_size_dollars=config.MAX_TRADE_SIZE_DOLLARS,
        )


def _process_matched_total(total, cycle_ts):
    _snapshot_total(total.kalshi)
    _snapshot_total(total.polymarket)

    db.log_total_eval(cycle_ts, total, arb_scanner.best_total_combo(total))

    if total.flags:
        state = f" [{total.polymarket.live_state}]" if total.polymarket.live_state else ""
        log.warning("FLAGGED TOTAL %s%s: %s", total.game_key, state,
                    " | ".join(total.flags))

    for opp in arb_scanner.check_matched_total(total):
        tag = "  [FLAGGED]" if total.flags else ""
        log.info(
            "TOTAL OPPORTUNITY (monitor only, not executed) %s: %s @ %.3f + "
            "%s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            total.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            total.game_key, total.kalshi.event_ref, total.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _process_matched_spread(spread, cycle_ts):
    _snapshot_spread(spread.kalshi)
    _snapshot_spread(spread.polymarket)

    db.log_spread_eval(cycle_ts, spread, arb_scanner.best_spread_combo(spread))

    if spread.flags:
        state = (f" [{spread.polymarket.live_state}]"
                 if spread.polymarket.live_state else "")
        log.warning("FLAGGED SPREAD %s%s: %s", spread.game_key, state,
                    " | ".join(spread.flags))

    for opp in arb_scanner.check_matched_spread(spread):
        tag = "  [FLAGGED]" if spread.flags else ""
        log.info(
            "SPREAD OPPORTUNITY (monitor only, not executed) %s: %s @ %.3f + "
            "%s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            spread.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            spread.game_key, spread.kalshi.event_ref, spread.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _process_matched_f5_winner(f5win, cycle_ts):
    _snapshot_f5_winner(f5win.kalshi)
    _snapshot_f5_winner(f5win.polymarket)

    db.log_f5_winner_eval(cycle_ts, f5win, arb_scanner.best_f5_winner_combo(f5win))

    if f5win.flags:
        state = (f" [{f5win.polymarket.live_state}]"
                if f5win.polymarket.live_state else "")
        log.warning("FLAGGED F5 WINNER %s%s: %s", f5win.game_key, state,
                    " | ".join(f5win.flags))

    for opp in arb_scanner.check_matched_f5_winner(f5win):
        tag = "  [FLAGGED]" if f5win.flags else ""
        log.info(
            "F5 WINNER OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            f5win.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            f5win.game_key, f5win.kalshi.event_ref, f5win.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _process_matched_f5_total(total, cycle_ts):
    _snapshot_f5_total(total.kalshi)
    _snapshot_f5_total(total.polymarket)

    db.log_f5_total_eval(cycle_ts, total, arb_scanner.best_f5_total_combo(total))

    if total.flags:
        state = (f" [{total.polymarket.live_state}]"
                if total.polymarket.live_state else "")
        log.warning("FLAGGED F5 TOTAL %s%s: %s", total.game_key, state,
                    " | ".join(total.flags))

    for opp in arb_scanner.check_matched_f5_total(total):
        tag = "  [FLAGGED]" if total.flags else ""
        log.info(
            "F5 TOTAL OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            total.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            total.game_key, total.kalshi.event_ref, total.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _process_matched_f5_spread(spread, cycle_ts):
    _snapshot_f5_spread(spread.kalshi)
    _snapshot_f5_spread(spread.polymarket)

    db.log_f5_spread_eval(cycle_ts, spread, arb_scanner.best_f5_spread_combo(spread))

    if spread.flags:
        state = (f" [{spread.polymarket.live_state}]"
                if spread.polymarket.live_state else "")
        log.warning("FLAGGED F5 SPREAD %s%s: %s", spread.game_key, state,
                    " | ".join(spread.flags))

    for opp in arb_scanner.check_matched_f5_spread(spread):
        tag = "  [FLAGGED]" if spread.flags else ""
        log.info(
            "F5 SPREAD OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            spread.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            spread.game_key, spread.kalshi.event_ref, spread.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


# --------------------------------------------------------------------------
# College football (CFB) — a second SPORT, wired 2026-09-13. Same ingest ->
# match -> snapshot -> log shape as every MLB family above; MONITOR ONLY,
# same reasoning as MLB's totals/spread/F5 - bot/executor.py only knows how
# to recheck/send MLB moneyline legs, so a CFB opportunity is logged
# (`opportunities` table, shape is generic enough to hold any leg) but
# never handed to the executor. Reuses the existing _snapshot_game/
# _snapshot_total/_snapshot_spread/_snapshot_f5_winner helpers above
# unchanged - cfb_ingest.py's NormalizedGame/NormalizedTotal/
# NormalizedSpread/NormalizedTeamTotal/NormalizedOvertime all carry the
# exact same `.sides` shapes those helpers already expect (team_total and
# overtime both use yes/no sides, the same shape _snapshot_f5_winner
# already handles), so no new snapshot helpers are needed here.
# --------------------------------------------------------------------------

def _poll_cfb_games(cycle_ts):
    """Monitor-only CFB analogue of _poll_moneyline."""
    try:
        catalog = cfb_ingest.ingest()
    except Exception as e:  # noqa: BLE001
        log.error("CFB game ingest failed this cycle: %s", e)
        return

    matched, match_rejects = cfb_matcher.match_games(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (CFB game): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("CFB GAME MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for game in matched:
        try:
            _process_matched_cfb_game(game, cycle_ts)
        except Exception as e:  # noqa: BLE001 - one bad game shouldn't kill the loop
            log.error("Error processing %s: %s", game.game_key, e)


def _process_matched_cfb_game(game, cycle_ts):
    _snapshot_game(game.kalshi)
    _snapshot_game(game.polymarket)

    db.log_cfb_game_eval(cycle_ts, game, arb_scanner.best_cfb_combo(game))

    if game.flags:
        state = f" [{game.polymarket.live_state}]" if game.polymarket.live_state else ""
        log.warning("FLAGGED CFB GAME %s%s: %s", game.game_key, state,
                    " | ".join(game.flags))

    for opp in arb_scanner.check_matched_cfb_game(game):
        tag = "  [FLAGGED]" if game.flags else ""
        log.info(
            "CFB GAME OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            game.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            game.game_key, game.kalshi.event_ref, game.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_cfb_totals(cycle_ts):
    """Monitor-only CFB analogue of _poll_totals."""
    try:
        catalog = cfb_ingest.ingest_totals()
    except Exception as e:  # noqa: BLE001
        log.error("CFB totals ingest failed this cycle: %s", e)
        return

    matched, match_rejects = cfb_matcher.match_totals(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (CFB total): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("CFB TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for total in matched:
        try:
            _process_matched_cfb_total(total, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", total.game_key, e)


def _process_matched_cfb_total(total, cycle_ts):
    _snapshot_total(total.kalshi)
    _snapshot_total(total.polymarket)

    db.log_cfb_total_eval(cycle_ts, total, arb_scanner.best_cfb_total_combo(total))

    if total.flags:
        state = f" [{total.polymarket.live_state}]" if total.polymarket.live_state else ""
        log.warning("FLAGGED CFB TOTAL %s%s: %s", total.game_key, state,
                    " | ".join(total.flags))

    for opp in arb_scanner.check_matched_cfb_total(total):
        tag = "  [FLAGGED]" if total.flags else ""
        log.info(
            "CFB TOTAL OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            total.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            total.game_key, total.kalshi.event_ref, total.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_cfb_spreads(cycle_ts):
    """Monitor-only CFB analogue of _poll_spreads."""
    try:
        catalog = cfb_ingest.ingest_spreads()
    except Exception as e:  # noqa: BLE001
        log.error("CFB spreads ingest failed this cycle: %s", e)
        return

    matched, match_rejects = cfb_matcher.match_spreads(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (CFB spread): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("CFB SPREAD MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for spread in matched:
        try:
            _process_matched_cfb_spread(spread, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", spread.game_key, e)


def _process_matched_cfb_spread(spread, cycle_ts):
    _snapshot_spread(spread.kalshi)
    _snapshot_spread(spread.polymarket)

    db.log_cfb_spread_eval(cycle_ts, spread, arb_scanner.best_cfb_spread_combo(spread))

    if spread.flags:
        state = (f" [{spread.polymarket.live_state}]"
                if spread.polymarket.live_state else "")
        log.warning("FLAGGED CFB SPREAD %s%s: %s", spread.game_key, state,
                    " | ".join(spread.flags))

    for opp in arb_scanner.check_matched_cfb_spread(spread):
        tag = "  [FLAGGED]" if spread.flags else ""
        log.info(
            "CFB SPREAD OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            spread.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            spread.game_key, spread.kalshi.event_ref, spread.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_cfb_team_totals(cycle_ts):
    """Monitor-only CFB analogue of _poll_totals, for team total."""
    try:
        catalog = cfb_ingest.ingest_team_totals()
    except Exception as e:  # noqa: BLE001
        log.error("CFB team total ingest failed this cycle: %s", e)
        return

    matched, match_rejects = cfb_matcher.match_team_totals(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (CFB team total): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("CFB TEAM TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for total in matched:
        try:
            _process_matched_cfb_team_total(total, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", total.game_key, e)


def _process_matched_cfb_team_total(total, cycle_ts):
    _snapshot_f5_winner(total.kalshi)
    _snapshot_f5_winner(total.polymarket)

    db.log_cfb_team_total_eval(cycle_ts, total,
                               arb_scanner.best_cfb_team_total_combo(total))

    if total.flags:
        state = f" [{total.polymarket.live_state}]" if total.polymarket.live_state else ""
        log.warning("FLAGGED CFB TEAM TOTAL %s%s: %s", total.game_key, state,
                    " | ".join(total.flags))

    for opp in arb_scanner.check_matched_cfb_team_total(total):
        tag = "  [FLAGGED]" if total.flags else ""
        log.info(
            "CFB TEAM TOTAL OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            total.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            total.game_key, total.kalshi.event_ref, total.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_cfb_overtimes(cycle_ts):
    """Monitor-only CFB analogue of _poll_totals, for overtime."""
    try:
        catalog = cfb_ingest.ingest_overtimes()
    except Exception as e:  # noqa: BLE001
        log.error("CFB overtime ingest failed this cycle: %s", e)
        return

    matched, match_rejects = cfb_matcher.match_overtimes(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (CFB overtime): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("CFB OVERTIME MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for ot in matched:
        try:
            _process_matched_cfb_overtime(ot, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", ot.game_key, e)


def _process_matched_cfb_overtime(ot, cycle_ts):
    _snapshot_f5_winner(ot.kalshi)
    _snapshot_f5_winner(ot.polymarket)

    db.log_cfb_overtime_eval(cycle_ts, ot, arb_scanner.best_cfb_overtime_combo(ot))

    if ot.flags:
        state = f" [{ot.polymarket.live_state}]" if ot.polymarket.live_state else ""
        log.warning("FLAGGED CFB OVERTIME %s%s: %s", ot.game_key, state,
                    " | ".join(ot.flags))

    for opp in arb_scanner.check_matched_cfb_overtime(ot):
        tag = "  [FLAGGED]" if ot.flags else ""
        log.info(
            "CFB OVERTIME OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            ot.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            ot.game_key, ot.kalshi.event_ref, ot.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


# NFL — a THIRD SPORT, wired 2026-09-13. Same ingest ->
# match -> snapshot -> log shape as every MLB family above; MONITOR ONLY,
# same reasoning as MLB's totals/spread/F5 - bot/executor.py only knows how
# to recheck/send MLB moneyline legs, so a NFL opportunity is logged
# (`opportunities` table, shape is generic enough to hold any leg) but
# never handed to the executor. Reuses the existing _snapshot_game/
# _snapshot_total/_snapshot_spread/_snapshot_f5_winner helpers above
# unchanged - nfl_ingest.py's NormalizedGame/NormalizedTotal/
# NormalizedSpread/NormalizedTeamTotal/NormalizedOvertime all carry the
# exact same `.sides` shapes those helpers already expect (team_total and
# overtime both use yes/no sides, the same shape _snapshot_f5_winner
# already handles), so no new snapshot helpers are needed here.
# --------------------------------------------------------------------------

def _poll_nfl_games(cycle_ts):
    """Monitor-only NFL analogue of _poll_moneyline."""
    try:
        catalog = nfl_ingest.ingest()
    except Exception as e:  # noqa: BLE001
        log.error("NFL game ingest failed this cycle: %s", e)
        return

    matched, match_rejects = nfl_matcher.match_games(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (NFL game): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("NFL GAME MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for game in matched:
        try:
            _process_matched_nfl_game(game, cycle_ts)
        except Exception as e:  # noqa: BLE001 - one bad game shouldn't kill the loop
            log.error("Error processing %s: %s", game.game_key, e)


def _process_matched_nfl_game(game, cycle_ts):
    _snapshot_game(game.kalshi)
    _snapshot_game(game.polymarket)

    db.log_nfl_game_eval(cycle_ts, game, arb_scanner.best_nfl_combo(game))

    if game.flags:
        state = f" [{game.polymarket.live_state}]" if game.polymarket.live_state else ""
        log.warning("FLAGGED NFL GAME %s%s: %s", game.game_key, state,
                    " | ".join(game.flags))

    for opp in arb_scanner.check_matched_nfl_game(game):
        tag = "  [FLAGGED]" if game.flags else ""
        log.info(
            "NFL GAME OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            game.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            game.game_key, game.kalshi.event_ref, game.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_nfl_totals(cycle_ts):
    """Monitor-only NFL analogue of _poll_totals."""
    try:
        catalog = nfl_ingest.ingest_totals()
    except Exception as e:  # noqa: BLE001
        log.error("NFL totals ingest failed this cycle: %s", e)
        return

    matched, match_rejects = nfl_matcher.match_totals(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (NFL total): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("NFL TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for total in matched:
        try:
            _process_matched_nfl_total(total, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", total.game_key, e)


def _process_matched_nfl_total(total, cycle_ts):
    _snapshot_total(total.kalshi)
    _snapshot_total(total.polymarket)

    db.log_nfl_total_eval(cycle_ts, total, arb_scanner.best_nfl_total_combo(total))

    if total.flags:
        state = f" [{total.polymarket.live_state}]" if total.polymarket.live_state else ""
        log.warning("FLAGGED NFL TOTAL %s%s: %s", total.game_key, state,
                    " | ".join(total.flags))

    for opp in arb_scanner.check_matched_nfl_total(total):
        tag = "  [FLAGGED]" if total.flags else ""
        log.info(
            "NFL TOTAL OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            total.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            total.game_key, total.kalshi.event_ref, total.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_nfl_spreads(cycle_ts):
    """Monitor-only NFL analogue of _poll_spreads."""
    try:
        catalog = nfl_ingest.ingest_spreads()
    except Exception as e:  # noqa: BLE001
        log.error("NFL spreads ingest failed this cycle: %s", e)
        return

    matched, match_rejects = nfl_matcher.match_spreads(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (NFL spread): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("NFL SPREAD MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for spread in matched:
        try:
            _process_matched_nfl_spread(spread, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", spread.game_key, e)


def _process_matched_nfl_spread(spread, cycle_ts):
    _snapshot_spread(spread.kalshi)
    _snapshot_spread(spread.polymarket)

    db.log_nfl_spread_eval(cycle_ts, spread, arb_scanner.best_nfl_spread_combo(spread))

    if spread.flags:
        state = (f" [{spread.polymarket.live_state}]"
                if spread.polymarket.live_state else "")
        log.warning("FLAGGED NFL SPREAD %s%s: %s", spread.game_key, state,
                    " | ".join(spread.flags))

    for opp in arb_scanner.check_matched_nfl_spread(spread):
        tag = "  [FLAGGED]" if spread.flags else ""
        log.info(
            "NFL SPREAD OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            spread.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            spread.game_key, spread.kalshi.event_ref, spread.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_nfl_team_totals(cycle_ts):
    """Monitor-only NFL analogue of _poll_totals, for team total."""
    try:
        catalog = nfl_ingest.ingest_team_totals()
    except Exception as e:  # noqa: BLE001
        log.error("NFL team total ingest failed this cycle: %s", e)
        return

    matched, match_rejects = nfl_matcher.match_team_totals(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (NFL team total): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("NFL TEAM TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for total in matched:
        try:
            _process_matched_nfl_team_total(total, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", total.game_key, e)


def _process_matched_nfl_team_total(total, cycle_ts):
    _snapshot_f5_winner(total.kalshi)
    _snapshot_f5_winner(total.polymarket)

    db.log_nfl_team_total_eval(cycle_ts, total,
                               arb_scanner.best_nfl_team_total_combo(total))

    if total.flags:
        state = f" [{total.polymarket.live_state}]" if total.polymarket.live_state else ""
        log.warning("FLAGGED NFL TEAM TOTAL %s%s: %s", total.game_key, state,
                    " | ".join(total.flags))

    for opp in arb_scanner.check_matched_nfl_team_total(total):
        tag = "  [FLAGGED]" if total.flags else ""
        log.info(
            "NFL TEAM TOTAL OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            total.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            total.game_key, total.kalshi.event_ref, total.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_nfl_overtimes(cycle_ts):
    """Monitor-only NFL analogue of _poll_totals, for overtime."""
    try:
        catalog = nfl_ingest.ingest_overtimes()
    except Exception as e:  # noqa: BLE001
        log.error("NFL overtime ingest failed this cycle: %s", e)
        return

    matched, match_rejects = nfl_matcher.match_overtimes(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (NFL overtime): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("NFL OVERTIME MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for ot in matched:
        try:
            _process_matched_nfl_overtime(ot, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", ot.game_key, e)


def _process_matched_nfl_overtime(ot, cycle_ts):
    _snapshot_f5_winner(ot.kalshi)
    _snapshot_f5_winner(ot.polymarket)

    db.log_nfl_overtime_eval(cycle_ts, ot, arb_scanner.best_nfl_overtime_combo(ot))

    if ot.flags:
        state = f" [{ot.polymarket.live_state}]" if ot.polymarket.live_state else ""
        log.warning("FLAGGED NFL OVERTIME %s%s: %s", ot.game_key, state,
                    " | ".join(ot.flags))

    for opp in arb_scanner.check_matched_nfl_overtime(ot):
        tag = "  [FLAGGED]" if ot.flags else ""
        log.info(
            "NFL OVERTIME OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            ot.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            ot.game_key, ot.kalshi.event_ref, ot.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


# --------------------------------------------------------------------------
# 1st Half — a fourth NFL market WINDOW (the NFL analogue of MLB's F5),
# added 2026-09-13. Monitor only, same reasoning as every family here past
# moneyline. Winner and team total reuse the yes/no-shaped
# _snapshot_f5_winner helper (same as overtime/team_total above); spread
# reuses _snapshot_spread. Combined total (below) reuses _snapshot_total -
# added after correcting the original build's "no Polymarket US
# counterpart" conclusion for the combined 1st-half total.
# --------------------------------------------------------------------------

def _poll_nfl_first_half_totals(cycle_ts):
    try:
        catalog = nfl_ingest.ingest_first_half_totals()
    except Exception as e:  # noqa: BLE001
        log.error("NFL 1st half total ingest failed this cycle: %s", e)
        return

    matched, match_rejects = nfl_matcher.match_first_half_totals(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (NFL 1st half total): %d Kalshi, %d Polymarket US, %d "
        "matched, %d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("NFL 1H TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for total in matched:
        try:
            _process_matched_nfl_first_half_total(total, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", total.game_key, e)


def _process_matched_nfl_first_half_total(total, cycle_ts):
    _snapshot_total(total.kalshi)
    _snapshot_total(total.polymarket)

    db.log_nfl_first_half_total_eval(
        cycle_ts, total, arb_scanner.best_nfl_first_half_total_combo(total))

    if total.flags:
        state = f" [{total.polymarket.live_state}]" if total.polymarket.live_state else ""
        log.warning("FLAGGED NFL 1H TOTAL %s%s: %s", total.game_key, state,
                    " | ".join(total.flags))

    for opp in arb_scanner.check_matched_nfl_first_half_total(total):
        tag = "  [FLAGGED]" if total.flags else ""
        log.info(
            "NFL 1H TOTAL OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            total.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            total.game_key, total.kalshi.event_ref, total.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_nfl_first_half_winners(cycle_ts):
    try:
        catalog = nfl_ingest.ingest_first_half_winners()
    except Exception as e:  # noqa: BLE001
        log.error("NFL 1st half winner ingest failed this cycle: %s", e)
        return

    matched, match_rejects = nfl_matcher.match_first_half_winners(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (NFL 1st half winner): %d Kalshi, %d Polymarket US, %d "
        "matched, %d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("NFL 1H WINNER MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for winner in matched:
        try:
            _process_matched_nfl_first_half_winner(winner, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", winner.game_key, e)


def _process_matched_nfl_first_half_winner(winner, cycle_ts):
    _snapshot_f5_winner(winner.kalshi)
    _snapshot_f5_winner(winner.polymarket)

    db.log_nfl_first_half_winner_eval(
        cycle_ts, winner, arb_scanner.best_nfl_first_half_winner_combo(winner))

    if winner.flags:
        state = f" [{winner.polymarket.live_state}]" if winner.polymarket.live_state else ""
        log.warning("FLAGGED NFL 1H WINNER %s%s: %s", winner.game_key, state,
                    " | ".join(winner.flags))

    for opp in arb_scanner.check_matched_nfl_first_half_winner(winner):
        tag = "  [FLAGGED]" if winner.flags else ""
        log.info(
            "NFL 1H WINNER OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            winner.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            winner.game_key, winner.kalshi.event_ref, winner.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_nfl_first_half_spreads(cycle_ts):
    try:
        catalog = nfl_ingest.ingest_first_half_spreads()
    except Exception as e:  # noqa: BLE001
        log.error("NFL 1st half spread ingest failed this cycle: %s", e)
        return

    matched, match_rejects = nfl_matcher.match_first_half_spreads(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (NFL 1st half spread): %d Kalshi, %d Polymarket US, %d "
        "matched, %d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("NFL 1H SPREAD MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for spread in matched:
        try:
            _process_matched_nfl_first_half_spread(spread, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", spread.game_key, e)


def _process_matched_nfl_first_half_spread(spread, cycle_ts):
    _snapshot_spread(spread.kalshi)
    _snapshot_spread(spread.polymarket)

    db.log_nfl_first_half_spread_eval(
        cycle_ts, spread, arb_scanner.best_nfl_first_half_spread_combo(spread))

    if spread.flags:
        state = f" [{spread.polymarket.live_state}]" if spread.polymarket.live_state else ""
        log.warning("FLAGGED NFL 1H SPREAD %s%s: %s", spread.game_key, state,
                    " | ".join(spread.flags))

    for opp in arb_scanner.check_matched_nfl_first_half_spread(spread):
        tag = "  [FLAGGED]" if spread.flags else ""
        log.info(
            "NFL 1H SPREAD OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            spread.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            spread.game_key, spread.kalshi.event_ref, spread.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_nfl_first_half_team_totals(cycle_ts):
    try:
        catalog = nfl_ingest.ingest_first_half_team_totals()
    except Exception as e:  # noqa: BLE001
        log.error("NFL 1st half team total ingest failed this cycle: %s", e)
        return

    matched, match_rejects = nfl_matcher.match_first_half_team_totals(
        catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (NFL 1st half team total): %d Kalshi, %d Polymarket US, %d "
        "matched, %d match-rejects, %d ingest-rejects",
        len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("NFL 1H TEAM TOTAL MATCH REJECT %s: %s", rej.match_key, rej.reason)

    for total in matched:
        try:
            _process_matched_nfl_first_half_team_total(total, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", total.game_key, e)


def _process_matched_nfl_first_half_team_total(total, cycle_ts):
    _snapshot_f5_winner(total.kalshi)
    _snapshot_f5_winner(total.polymarket)

    db.log_nfl_first_half_team_total_eval(
        cycle_ts, total, arb_scanner.best_nfl_first_half_team_total_combo(total))

    if total.flags:
        state = f" [{total.polymarket.live_state}]" if total.polymarket.live_state else ""
        log.warning("FLAGGED NFL 1H TEAM TOTAL %s%s: %s", total.game_key, state,
                    " | ".join(total.flags))

    for opp in arb_scanner.check_matched_nfl_first_half_team_total(total):
        tag = "  [FLAGGED]" if total.flags else ""
        log.info(
            "NFL 1H TEAM TOTAL OPPORTUNITY (monitor only, not executed) %s: "
            "%s @ %.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            total.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            total.game_key, total.kalshi.event_ref, total.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


# --------------------------------------------------------------------------
# Quarters (1st-4th) and 2nd Half — a fifth-through-ninth set of NFL
# market WINDOWS, added 2026-09-13 (see bot/nfl_periods.py). Monitor only,
# same reasoning as every family here past moneyline. ONE generic set of
# poll functions parametrized by `period`, called in a loop from
# poll_once() - unlike every other family, which gets its own named
# function - matching bot/nfl_periods.py's own parametrized design and
# bot/db.py's shared-table schema for these three.
# --------------------------------------------------------------------------

def _poll_nfl_period_winners(period, cycle_ts):
    label = nfl_periods.PERIODS[period]["label"]
    try:
        catalog = nfl_periods.ingest_period_winners(period)
    except Exception as e:  # noqa: BLE001
        log.error("NFL %s winner ingest failed this cycle: %s", label, e)
        return

    matched, match_rejects = nfl_periods.match_period_winners(
        catalog.kalshi, catalog.polymarket, period)

    log.info(
        "Cycle (NFL %s winner): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        label, len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("NFL %s WINNER MATCH REJECT %s: %s", label.upper(),
                    rej.match_key, rej.reason)

    for winner in matched:
        try:
            _process_matched_nfl_period_winner(winner, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", winner.game_key, e)


def _process_matched_nfl_period_winner(winner, cycle_ts):
    _snapshot_f5_winner(winner.kalshi)
    _snapshot_f5_winner(winner.polymarket)

    db.log_nfl_period_winner_eval(
        cycle_ts, winner, nfl_periods.best_period_winner_combo(winner))

    if winner.flags:
        state = f" [{winner.polymarket.live_state}]" if winner.polymarket.live_state else ""
        log.warning("FLAGGED NFL %s WINNER %s%s: %s",
                    nfl_periods.PERIODS[winner.period]["label"].upper(),
                    winner.game_key, state, " | ".join(winner.flags))

    for opp in nfl_periods.check_matched_period_winner(winner):
        tag = "  [FLAGGED]" if winner.flags else ""
        log.info(
            "NFL %s WINNER OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            nfl_periods.PERIODS[winner.period]["label"].upper(),
            winner.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            winner.game_key, winner.kalshi.event_ref, winner.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_nfl_period_spreads(period, cycle_ts):
    label = nfl_periods.PERIODS[period]["label"]
    try:
        catalog = nfl_periods.ingest_period_spreads(period)
    except Exception as e:  # noqa: BLE001
        log.error("NFL %s spread ingest failed this cycle: %s", label, e)
        return

    matched, match_rejects = nfl_periods.match_period_spreads(
        catalog.kalshi, catalog.polymarket, period)

    log.info(
        "Cycle (NFL %s spread): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        label, len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("NFL %s SPREAD MATCH REJECT %s: %s", label.upper(),
                    rej.match_key, rej.reason)

    for spread in matched:
        try:
            _process_matched_nfl_period_spread(spread, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", spread.game_key, e)


def _process_matched_nfl_period_spread(spread, cycle_ts):
    _snapshot_spread(spread.kalshi)
    _snapshot_spread(spread.polymarket)

    db.log_nfl_period_spread_eval(
        cycle_ts, spread, nfl_periods.best_period_spread_combo(spread))

    if spread.flags:
        state = f" [{spread.polymarket.live_state}]" if spread.polymarket.live_state else ""
        log.warning("FLAGGED NFL %s SPREAD %s%s: %s",
                    nfl_periods.PERIODS[spread.period]["label"].upper(),
                    spread.game_key, state, " | ".join(spread.flags))

    for opp in nfl_periods.check_matched_period_spread(spread):
        tag = "  [FLAGGED]" if spread.flags else ""
        log.info(
            "NFL %s SPREAD OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            nfl_periods.PERIODS[spread.period]["label"].upper(),
            spread.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            spread.game_key, spread.kalshi.event_ref, spread.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_nfl_period_totals(period, cycle_ts):
    label = nfl_periods.PERIODS[period]["label"]
    try:
        catalog = nfl_periods.ingest_period_totals(period)
    except Exception as e:  # noqa: BLE001
        log.error("NFL %s total ingest failed this cycle: %s", label, e)
        return

    matched, match_rejects = nfl_periods.match_period_totals(
        catalog.kalshi, catalog.polymarket, period)

    log.info(
        "Cycle (NFL %s total): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        label, len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("NFL %s TOTAL MATCH REJECT %s: %s", label.upper(),
                    rej.match_key, rej.reason)

    for total in matched:
        try:
            _process_matched_nfl_period_total(total, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", total.game_key, e)


def _process_matched_nfl_period_total(total, cycle_ts):
    _snapshot_total(total.kalshi)
    _snapshot_total(total.polymarket)

    db.log_nfl_period_total_eval(
        cycle_ts, total, nfl_periods.best_period_total_combo(total))

    if total.flags:
        state = f" [{total.polymarket.live_state}]" if total.polymarket.live_state else ""
        log.warning("FLAGGED NFL %s TOTAL %s%s: %s",
                    nfl_periods.PERIODS[total.period]["label"].upper(),
                    total.game_key, state, " | ".join(total.flags))

    for opp in nfl_periods.check_matched_period_total(total):
        tag = "  [FLAGGED]" if total.flags else ""
        log.info(
            "NFL %s TOTAL OPPORTUNITY (monitor only, not executed) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            nfl_periods.PERIODS[total.period]["label"].upper(),
            total.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            total.game_key, total.kalshi.event_ref, total.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


# --------------------------------------------------------------------------
# Tennis (ATP + WTA) - a FOURTH SPORT, wired 2026-09-14. Monitor only, same
# reasoning as every family here past MLB moneyline: bot/executor.py only
# knows how to recheck/send MLB moneyline legs. Match winner ALSO carries
# its own, separate reason to stay monitor-only regardless of that gate -
# see bot/tennis_resolution.py's confirmed retirement-settlement mismatch.
#
# Six families, ONE poll function per shape (parametrized by tour, and by
# `unit` for the two totals/spread shapes) rather than twelve near-
# duplicate functions - mirrors tennis_ingest.py's/tennis_matcher.py's own
# choice not to duplicate across tours, and bot/nfl_periods.py's earlier
# precedent for this kind of parametrized wiring in this exact file.
# --------------------------------------------------------------------------

def _poll_tennis_matches(tour, cycle_ts):
    label = tennis_ingest.TOURS[tour]["label"]
    try:
        catalog = tennis_ingest.ingest_matches(tour)
    except Exception as e:  # noqa: BLE001
        log.error("Tennis %s match ingest failed this cycle: %s", label, e)
        return

    matched, match_rejects = tennis_matcher.match_matches(catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (Tennis %s match): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        label, len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("TENNIS %s MATCH REJECT %s: %s", label.upper(), rej.match_key, rej.reason)

    for m in matched:
        try:
            _process_matched_tennis_match(m, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", m.game_key, e)


def _process_matched_tennis_match(matched, cycle_ts):
    _snapshot_tennis_players(matched.kalshi, matched.player_a, matched.player_b)
    _snapshot_tennis_players(matched.polymarket, matched.player_a, matched.player_b)

    db.log_tennis_match_eval(cycle_ts, matched, arb_scanner.best_tennis_match_combo(matched))

    if matched.flags:
        state = f" [{matched.polymarket.live_state}]" if matched.polymarket.live_state else ""
        log.warning("FLAGGED TENNIS %s MATCH %s%s: %s", matched.tour.upper(),
                    matched.game_key, state, " | ".join(matched.flags))

    for opp in arb_scanner.check_matched_tennis_match(matched):
        tag = "  [FLAGGED]" if matched.flags else ""
        log.info(
            "TENNIS %s MATCH OPPORTUNITY (monitor only, not executed - see "
            "tennis_resolution.py's retirement-mismatch finding) %s: %s @ "
            "%.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            matched.tour.upper(), matched.game_key, opp["leg_1"], opp["leg_1_price"],
            opp["leg_2"], opp["leg_2_price"], opp["combined_cost"],
            opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            matched.game_key, matched.kalshi.event_ref, matched.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"], opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_tennis_totals(tour, unit, cycle_ts):
    label = tennis_ingest.TOURS[tour]["label"]
    try:
        catalog = tennis_ingest.ingest_totals(tour, unit)
    except Exception as e:  # noqa: BLE001
        log.error("Tennis %s total %s ingest failed this cycle: %s", label, unit, e)
        return

    matched, match_rejects = tennis_matcher.match_totals(catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (Tennis %s total %s): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        label, unit, len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("TENNIS %s TOTAL %s MATCH REJECT %s: %s",
                    label.upper(), unit.upper(), rej.match_key, rej.reason)

    for t in matched:
        try:
            _process_matched_tennis_total(t, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", t.game_key, e)


def _process_matched_tennis_total(matched, cycle_ts):
    _snapshot_total(matched.kalshi)
    _snapshot_total(matched.polymarket)

    db.log_tennis_total_eval(cycle_ts, matched, arb_scanner.best_tennis_total_combo(matched))

    if matched.flags:
        state = f" [{matched.polymarket.live_state}]" if matched.polymarket.live_state else ""
        log.warning("FLAGGED TENNIS %s TOTAL %s %s%s: %s", matched.tour.upper(),
                    matched.unit.upper(), matched.game_key, state, " | ".join(matched.flags))

    for opp in arb_scanner.check_matched_tennis_total(matched):
        tag = "  [FLAGGED]" if matched.flags else ""
        log.info(
            "TENNIS %s TOTAL %s OPPORTUNITY (monitor only, not executed) %s: "
            "%s @ %.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            matched.tour.upper(), matched.unit.upper(), matched.game_key,
            opp["leg_1"], opp["leg_1_price"], opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            matched.game_key, matched.kalshi.event_ref, matched.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"], opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_tennis_spreads(tour, unit, cycle_ts):
    label = tennis_ingest.TOURS[tour]["label"]
    try:
        catalog = tennis_ingest.ingest_spreads(tour, unit)
    except Exception as e:  # noqa: BLE001
        log.error("Tennis %s spread %s ingest failed this cycle: %s", label, unit, e)
        return

    matched, match_rejects = tennis_matcher.match_spreads(catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (Tennis %s spread %s): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        label, unit, len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("TENNIS %s SPREAD %s MATCH REJECT %s: %s",
                    label.upper(), unit.upper(), rej.match_key, rej.reason)

    for s in matched:
        try:
            _process_matched_tennis_spread(s, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", s.game_key, e)


def _process_matched_tennis_spread(matched, cycle_ts):
    _snapshot_spread(matched.kalshi)
    _snapshot_spread(matched.polymarket)

    db.log_tennis_spread_eval(cycle_ts, matched, arb_scanner.best_tennis_spread_combo(matched))

    if matched.flags:
        state = f" [{matched.polymarket.live_state}]" if matched.polymarket.live_state else ""
        log.warning("FLAGGED TENNIS %s SPREAD %s %s%s: %s", matched.tour.upper(),
                    matched.unit.upper(), matched.game_key, state, " | ".join(matched.flags))

    for opp in arb_scanner.check_matched_tennis_spread(matched):
        tag = "  [FLAGGED]" if matched.flags else ""
        log.info(
            "TENNIS %s SPREAD %s OPPORTUNITY (monitor only, not executed) %s: "
            "%s @ %.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            matched.tour.upper(), matched.unit.upper(), matched.game_key,
            opp["leg_1"], opp["leg_1_price"], opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            matched.game_key, matched.kalshi.event_ref, matched.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"], opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def _poll_tennis_set_winners(tour, cycle_ts):
    label = tennis_ingest.TOURS[tour]["label"]
    try:
        catalog = tennis_ingest.ingest_set_winners(tour)
    except Exception as e:  # noqa: BLE001
        log.error("Tennis %s set winner ingest failed this cycle: %s", label, e)
        return

    matched, match_rejects = tennis_matcher.match_set_winners(catalog.kalshi, catalog.polymarket)

    log.info(
        "Cycle (Tennis %s set winner): %d Kalshi, %d Polymarket US, %d matched, "
        "%d match-rejects, %d ingest-rejects",
        label, len(catalog.kalshi), len(catalog.polymarket), len(matched),
        len(match_rejects), len(catalog.rejects),
    )
    for rej in match_rejects:
        log.warning("TENNIS %s SET WINNER MATCH REJECT %s: %s",
                    label.upper(), rej.match_key, rej.reason)

    for sw in matched:
        try:
            _process_matched_tennis_set_winner(sw, cycle_ts)
        except Exception as e:  # noqa: BLE001
            log.error("Error processing %s: %s", sw.game_key, e)


def _process_matched_tennis_set_winner(matched, cycle_ts):
    _snapshot_tennis_players(matched.kalshi, matched.player_a, matched.player_b)
    _snapshot_tennis_players(matched.polymarket, matched.player_a, matched.player_b)

    db.log_tennis_set_winner_eval(
        cycle_ts, matched, arb_scanner.best_tennis_set_winner_combo(matched))

    if matched.flags:
        state = f" [{matched.polymarket.live_state}]" if matched.polymarket.live_state else ""
        log.warning("FLAGGED TENNIS %s SET %d WINNER %s%s: %s", matched.tour.upper(),
                    matched.set_number, matched.game_key, state, " | ".join(matched.flags))

    for opp in arb_scanner.check_matched_tennis_set_winner(matched):
        tag = "  [FLAGGED]" if matched.flags else ""
        log.info(
            "TENNIS %s SET %d WINNER OPPORTUNITY (monitor only, not executed) "
            "%s: %s @ %.3f + %s @ %.3f  combined=%.3f fees=%.3f net_edge=%.3f%s",
            matched.tour.upper(), matched.set_number, matched.game_key,
            opp["leg_1"], opp["leg_1_price"], opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"], tag,
        )
        db.log_opportunity(
            matched.game_key, matched.kalshi.event_ref, matched.polymarket.event_ref,
            opp["leg_1"], opp["leg_1_price"], opp["leg_2"], opp["leg_2_price"],
            opp["combined_cost"], opp["est_fees"], opp["net_edge"],
        )


def main():
    db.init_db()
    risk_manager = RiskManager(state_path=config.MAIN_RISK_STATE_PATH)
    # 2026-10-10 (Michael: "use the websocket to find price"): this REST loop
    # no longer fetches Polymarket prices one market at a time. That volume
    # (thousands of bbo() calls per cycle once every family matched again)
    # kept this machine's IP behind Polymarket's Cloudflare block - which
    # also blocked the fast path's pre-trade checks. Prices now come from
    # bot.live_detector's WebSocket, which is also the only path that
    # trades. Set MAIN_POLYMARKET_REST_PRICES=1 to restore the old behavior.
    if not config.MAIN_POLYMARKET_REST_PRICES:
        polymarket_client.disable_rest_prices()
        log.info("Polymarket REST prices disabled in this process - "
                 "bot.live_detector (WebSocket) owns pricing and execution.")
    log.info(
        "Starting MLB arb scanner. Cycle every %ss. DRY_RUN=%s "
        "MAX_TRADE_SIZE=$%.2f MAX_DAILY_LOSS=$%.2f MIN_ARB_EDGE=%.3f",
        config.POLL_INTERVAL_SECONDS, config.DRY_RUN,
        config.MAX_TRADE_SIZE_DOLLARS, config.MAX_DAILY_LOSS_DOLLARS,
        config.MIN_ARB_EDGE,
    )
    if not config.DRY_RUN:
        log.warning(
            "DRY_RUN is False — this will attempt real order placement "
            "if _place_kalshi_order/_place_polymarket_order are implemented."
        )
    while True:
        poll_once(risk_manager)
        # 2026-10-13: this process's memory also creeps up on the 2 GB
        # server. Between cycles nothing is in flight, so exiting here lets
        # systemd (Restart=always) start a fresh process.
        mb = _process_memory_mb()
        if config.MAIN_MAX_MEMORY_MB > 0 and mb is not None and mb >= config.MAIN_MAX_MEMORY_MB:
            log.warning("Memory %.0f MB is over %d MB - exiting between cycles for a clean "
                        "restart", mb, config.MAIN_MAX_MEMORY_MB)
            return
        time.sleep(config.POLL_INTERVAL_SECONDS)


def _process_memory_mb():
    """Resident + swapped memory of this process in MB (Linux /proc), or None."""
    try:
        kb = 0
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith(("VmRSS:", "VmSwap:")):
                    kb += int(line.split()[1])
        return kb / 1024
    except (OSError, ValueError):
        return None


if __name__ == "__main__":
    main()
