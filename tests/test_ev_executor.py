"""
Adversarial tests for bot/ev_executor.py. Plain pytest functions with
`_`-prefixed factory helpers, matching this repo's existing style.
Network/DB calls are monkeypatched out - _refetch_venue_record is the
only integration seam, and it's replaced directly rather than mocking the
real ingest functions it wraps.
"""

from dataclasses import dataclass, field
from datetime import date

import pytest

from bot import config, ev_executor, executor
from bot.risk_manager import RiskManager


@pytest.fixture(autouse=True)
def _no_real_db_writes(monkeypatch):
    # db.log_ev_fill would otherwise write a real row into whatever
    # config.DB_PATH is currently configured (the same live-production-DB
    # pollution risk CLAUDE.md's "Concurrent sessions" note already warns
    # about, just from a test run instead of a second session). A no-op
    # default here; tests that specifically want to assert on the call
    # (e.g. test_fill_is_recorded_to_ev_fills_with_dry_run_flag) override
    # this with their own monkeypatch.setattr AFTER this fixture runs.
    monkeypatch.setattr(ev_executor.db, "log_ev_fill", lambda *a, **k: None)
    # Same reasoning for the three DB-backed checks added 2026-09-18
    # (daily budget / concurrent positions / trading health) - default to
    # "everything's fine, allow the trade" so every EXISTING test's
    # behavior is unaffected; tests specifically exercising one of these
    # gates override the relevant patch themselves.
    monkeypatch.setattr(ev_executor.db, "today_ev_stake_dollars", lambda: 0.0)
    monkeypatch.setattr(ev_executor.db, "count_open_real_ev_fills", lambda: 0)
    monkeypatch.setattr(ev_executor.db, "count_real_ev_fills_for_game", lambda *a, **k: 0)
    monkeypatch.setattr(
        ev_executor.ev_bet_analysis, "trading_health_check",
        lambda *a, **k: {"keep_trading": True, "reason": "ok (test default)", "n": 0})
    # Two cross-process dedup checks added 2026-09-19 (a real ~10h live
    # run found 5 real duplicate positions from bot.ev_main + bot.ev_live
    # each independently betting the same outcome) - default to "no real
    # fill exists yet" so every EXISTING test's behavior is unaffected;
    # tests specifically exercising these gates override the patch
    # themselves.
    monkeypatch.setattr(ev_executor.db, "has_real_ev_fill", lambda *a, **k: False)
    monkeypatch.setattr(ev_executor.db, "has_real_ev_fill_for_contract", lambda *a, **k: False)
    # Added 2026-09-21 alongside the "don't bet both sides" guard -
    # default to "no opposite-side fill exists yet" so every EXISTING
    # test's behavior is unaffected; tests specifically exercising this
    # gate override the patch themselves.
    monkeypatch.setattr(
        ev_executor.db, "has_real_ev_fill_for_opposite_outcome", lambda *a, **k: False)


@dataclass
class _Side:
    ref: str
    ask: float | None
    price_source: str | None = None


@dataclass
class _FakeVenueRecord:
    sides: dict
    away: str = "bears"
    cover_is_long: bool | None = None


@dataclass
class _FakeSharpRecord:
    event_ref: str = "sgo-event-1"


@dataclass
class _FakeMatched:
    match_key: str
    sport: str
    family: str
    venue: str
    venue_record: object
    away: str = "bears"
    home: str = "panthers"
    game_date: object = None
    team: str | None = None
    line: float | None = None
    flags: list = field(default_factory=list)
    sharp_record: object = field(default_factory=_FakeSharpRecord)


def _opportunity(outcome="bears", ask=0.40, fair_prob=0.50):
    fee = config.KALSHI_NFL_FEE_COEF * ask * (1 - ask)
    return {"outcome": outcome, "ref": "v-bears", "ask": ask,
           "fair_prob": fair_prob, "n_books": 3, "fee": fee,
           "net_edge": fair_prob - ask - fee}


def _matched(venue="kalshi", family="game", flags=None, fresh_ask=0.40,
            cover_is_long=None):
    other_ask = None if fresh_ask is None else 1 - fresh_ask
    record = _FakeVenueRecord(
        sides={"bears": _Side(ref="v-bears", ask=fresh_ask),
              "panthers": _Side(ref="v-panthers", ask=other_ask)},
        cover_is_long=cover_is_long,
    )
    return _FakeMatched(match_key="k1", sport="nfl", family=family,
                        venue=venue, venue_record=record, flags=flags or [],
                        game_date=date(2026, 9, 20))


def test_flagged_match_is_never_executed(monkeypatch):
    m = _matched(flags=["DISAGREEMENT"])
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(), RiskManager(), 10.0)
    assert result is None


# --- EV_MIN_FAIR_PROB odds floor, added 2026-09-20 (Michael: "some of
# them are too high odds (+2000). create a cap...") - every resolved real
# bet with fair_prob under 30% had lost (0-17 across three probability
# bands); this refuses the trade before any recheck is even attempted. ---


def test_fair_prob_below_the_floor_is_refused_before_any_recheck(monkeypatch):
    m = _matched()
    monkeypatch.setattr(
        ev_executor, "_refetch_venue_record",
        lambda matched: pytest.fail("must not even attempt a recheck"))
    monkeypatch.setattr(config, "EV_MIN_FAIR_PROB", 0.30)
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(fair_prob=0.25), RiskManager(), 10.0)
    assert result is None


def test_fair_prob_at_or_above_the_floor_is_allowed_through(monkeypatch):
    m = _matched(fresh_ask=0.20)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(config, "EV_MIN_FAIR_PROB", 0.30)
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(fair_prob=0.30, ask=0.20), RiskManager(), 10.0)
    assert result is not None
    assert result["status"] == "filled"


# --- EV_TOTAL_MAX_EDGE cap, added 2026-09-21 (Michael: "fix the +ev
# based on what is losing money... double check everything") - real data
# showed 'total' family ROI gets WORSE as the apparent edge grows (the
# opposite of every other family), the classic signature of noise/
# staleness on a near-50/50 line rather than real value. See
# config.EV_TOTAL_MAX_EDGE's own comment for the full numbers. ----------


def test_total_family_edge_at_or_above_the_cap_is_refused(monkeypatch):
    m = _matched(family="total")
    monkeypatch.setattr(
        ev_executor, "_refetch_venue_record",
        lambda matched: pytest.fail("must not even attempt a recheck"))
    monkeypatch.setattr(config, "EV_TOTAL_MAX_EDGE", 0.10)
    # fair_prob=0.65, ask=0.50 -> raw edge ~15%, comfortably over the 10% cap
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(ask=0.50, fair_prob=0.65), RiskManager(), 10.0)
    assert result is None


def test_total_family_edge_below_the_cap_is_allowed_through(monkeypatch):
    m = _matched(family="total", fresh_ask=0.50)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(config, "EV_TOTAL_MAX_EDGE", 0.10)
    # fair_prob=0.58, ask=0.50 -> net edge ~6%: above MIN_EV_EDGE (5%),
    # below the 10% total cap, and well under EV_MAX_ASK_FAIR_GAP.
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(ask=0.50, fair_prob=0.58), RiskManager(), 10.0)
    assert result is not None
    assert result["status"] == "filled"


def test_edge_cap_does_not_apply_to_non_total_families(monkeypatch):
    """The same large edge that would be refused for 'total' must be
    allowed through untouched for 'game'/'spread'/etc - this cap is
    total-specific, not a general large-edge suspicion."""
    m = _matched(family="game", fresh_ask=0.35)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(config, "EV_TOTAL_MAX_EDGE", 0.10)
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(ask=0.35, fair_prob=0.65), RiskManager(), 10.0)
    assert result is not None
    assert result["status"] == "filled"


def test_already_executed_outcome_is_skipped_before_any_recheck(monkeypatch):
    """Real gap found 2026-09-16 building order placement (bot/executor.py's
    mirror test covers the arb side): without this, ev_main.py's poll loop
    would re-bet the SAME outcome every cycle a persistent +EV mispricing
    stays live, instead of once."""
    m = _matched()
    monkeypatch.setattr(
        ev_executor, "_refetch_venue_record",
        lambda matched: pytest.fail("must not even attempt a recheck"))
    rm = RiskManager()
    rm.mark_executed(f"{m.match_key}|bears")
    result = ev_executor.execute_ev_opportunity(m, _opportunity(), rm, 10.0)
    assert result is None


def test_dedup_key_is_scoped_per_outcome_not_just_match(monkeypatch):
    """One match can have several genuinely distinct +EV outcomes (e.g.
    moneyline home vs away) - marking one outcome executed must not block
    a different outcome on the SAME match."""
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    rm = RiskManager()
    rm.mark_executed(f"{m.match_key}|panthers")  # a DIFFERENT outcome
    result = ev_executor.execute_ev_opportunity(m, _opportunity(outcome="bears", ask=0.40), rm, 10.0)
    assert result is not None
    assert result["status"] == "filled"


def test_two_different_match_keys_sharing_one_physical_kalshi_contract_only_trade_once(monkeypatch):
    """REAL BUG found live 2026-09-19 (Michael: "pnl is clearly wrong
    because i am up in money"): bot/ev_spread_reconstruct.py deliberately
    emits both signed framings of one spread ladder rung ("team A covers
    -L" and "team B does not cover +L") as separate MatchedVsSharp
    records with different match_keys - but both trade through the
    IDENTICAL physical Kalshi contract (same ref, same side). Confirmed
    on two real pairs of fills that each bought the same contract twice,
    ~10s apart, for real money. The match_key|outcome dedup alone can't
    catch this since match_key differs by design; the contract-level
    guard must."""
    m1 = _matched(family="spread")
    m1.match_key = "cfbspread|2026-09-18|texas tech|-7.5"
    m2 = _matched(family="spread")
    m2.match_key = "cfbspread|2026-09-18|houston|7.5"
    # Both matches resolve to the SAME physical ticker+side on recheck -
    # the whole point of the reconstruction bug being guarded against.
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m1.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    rm = RiskManager()

    first = ev_executor.execute_ev_opportunity(m1, _opportunity(outcome="bears", ask=0.40), rm, 10.0)
    assert first is not None
    assert first["status"] == "filled"

    second = ev_executor.execute_ev_opportunity(m2, _opportunity(outcome="bears", ask=0.40), rm, 10.0)
    assert second is None


def test_same_ref_on_different_venues_does_not_trip_the_kalshi_contract_guard(monkeypatch):
    """The contract-level guard is kalshi-specific (Polymarket US
    opportunities are never reconstructed) - a polymarket match sharing a
    ref string with an unrelated kalshi match must not be blocked by it."""
    m = _matched(venue="polymarket_us", family="game")
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    rm = RiskManager()
    rm.mark_executed("kalshi_contract|v-bears|yes")  # unrelated kalshi contract, same ref string
    result = ev_executor.execute_ev_opportunity(m, _opportunity(outcome="bears", ask=0.40), rm, 10.0)
    assert result is not None
    assert result["status"] == "filled"


def test_real_fill_from_another_process_blocks_execution(monkeypatch):
    """REAL BUG found live 2026-09-19: a fresh ~10h run found 5 real
    duplicate positions - bot.ev_main (pregame) bought a contract, then
    bot.ev_live (live) independently bought the SAME match_key+outcome
    once the game went live, because each process's RiskManager only
    knows about its own in-memory executed_game_keys. db.has_real_ev_fill
    is the cross-process check that must catch what a fresh RiskManager
    (simulating a different process) cannot."""
    m = _matched()
    monkeypatch.setattr(ev_executor, "_refetch_venue_record",
                        lambda matched: pytest.fail("must not even attempt a recheck"))
    monkeypatch.setattr(ev_executor.db, "has_real_ev_fill", lambda key, outcome: True)
    rm = RiskManager()  # fresh - simulates a different process, nothing marked executed
    result = ev_executor.execute_ev_opportunity(m, _opportunity(), rm, 10.0)
    assert result is None


def test_real_fill_on_same_kalshi_contract_from_another_process_blocks_execution(monkeypatch):
    """Cross-process analogue of the reconstructed-spread duplicate-
    contract guard - a fresh RiskManager (different process) must still
    be blocked if the DB already shows a real fill on this exact
    (ref, side)."""
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(ev_executor.db, "has_real_ev_fill_for_contract", lambda ref, side: True)
    rm = RiskManager()
    result = ev_executor.execute_ev_opportunity(m, _opportunity(outcome="bears", ask=0.40), rm, 10.0)
    assert result is None


# --- "Both sides" edge bar, added 2026-09-21 (Michael: "I also think
# betting both side like (putting seahawks win at first then cardinals
# win next) isn't very good"), then SOFTENED the same day (Michael: "i
# dont want to limit both sides too much, make sure that still enough
# volumn for bets"): a REAL fill already on the opposite side no longer
# blocks the trade outright - it raises the required edge instead. -----


def test_opposite_side_fill_with_edge_below_the_higher_bar_is_refused(monkeypatch):
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(config, "EV_OPPOSITE_SIDE_MIN_EDGE", 0.10)
    monkeypatch.setattr(
        ev_executor.db, "has_real_ev_fill_for_opposite_outcome", lambda key, outcome: True)
    # fair_prob=0.47, ask=0.40 -> net edge ~5-6%, above MIN_EV_EDGE but
    # below the higher 10% opposite-side bar.
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(outcome="bears", ask=0.40, fair_prob=0.47), RiskManager(), 10.0)
    assert result is None


def test_opposite_side_fill_with_edge_above_the_higher_bar_is_allowed(monkeypatch):
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(config, "EV_OPPOSITE_SIDE_MIN_EDGE", 0.10)
    monkeypatch.setattr(
        ev_executor.db, "has_real_ev_fill_for_opposite_outcome", lambda key, outcome: True)
    # fair_prob=0.55, ask=0.40 -> net edge ~13-14%, clears the higher bar.
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(outcome="bears", ask=0.40, fair_prob=0.55), RiskManager(), 10.0)
    assert result is not None
    assert result["status"] == "filled"


def test_no_opposite_side_fill_uses_the_normal_edge_bar(monkeypatch):
    """Without an opposite-side fill, the higher bar never applies - a
    normal edge that clears MIN_EV_EDGE but not EV_OPPOSITE_SIDE_MIN_EDGE
    must still go through."""
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(config, "EV_OPPOSITE_SIDE_MIN_EDGE", 0.10)
    monkeypatch.setattr(
        ev_executor.db, "has_real_ev_fill_for_opposite_outcome", lambda key, outcome: False)
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(outcome="bears", ask=0.40, fair_prob=0.47), RiskManager(), 10.0)
    assert result is not None
    assert result["status"] == "filled"



def test_dry_run_fill_marks_the_outcome_executed(monkeypatch):
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    rm = RiskManager()
    ev_executor.execute_ev_opportunity(m, _opportunity(outcome="bears", ask=0.40), rm, 10.0)
    assert rm.has_executed(f"{m.match_key}|bears") is True


def test_risk_manager_block_prevents_execution(monkeypatch):
    m = _matched()
    rm = RiskManager()
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(), rm, config.MAX_TRADE_SIZE_DOLLARS + 1)
    assert result is None


def test_trade_size_defaults_to_the_edge_proportional_computation(monkeypatch):
    # Added 2026-09-18: omitting trade_size_dollars must size off the
    # opportunity's own net_edge via ev_scanner.compute_trade_size(),
    # not some hardcoded flat amount.
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    opp = _opportunity(ask=0.40)
    captured = {}
    monkeypatch.setattr(
        executor, "_dry_run_order",
        lambda venue, key, outcome, price, size: captured.update(size=size) or
        {"status": "filled", "fill_price": price})
    ev_executor.execute_ev_opportunity(m, opp, RiskManager())
    assert captured["size"] == ev_executor.ev_scanner.compute_trade_size(
        opp["net_edge"], opp["fair_prob"])


def test_trade_size_passes_fair_prob_through_for_the_odds_penalty(monkeypatch):
    # Added 2026-09-20 (Michael: "size the bet based on how much ev it
    # has as well as its odds") - a longshot opportunity's fair_prob must
    # actually reach compute_trade_size(), not just net_edge, or the odds
    # penalty silently never applies.
    m = _matched(fresh_ask=0.02)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(config, "EV_MIN_FAIR_PROB", 0.10)
    opp = _opportunity(ask=0.02, fair_prob=0.10)  # a longshot, at the floor
    captured = {}
    monkeypatch.setattr(
        executor, "_dry_run_order",
        lambda venue, key, outcome, price, size: captured.update(size=size) or
        {"status": "filled", "fill_price": price})
    ev_executor.execute_ev_opportunity(m, opp, RiskManager())
    full_size_no_penalty = ev_executor.ev_scanner.compute_trade_size(opp["net_edge"])
    assert captured["size"] < full_size_no_penalty  # the odds penalty actually applied


def test_daily_budget_block_prevents_execution(monkeypatch):
    monkeypatch.setattr(ev_executor.db, "today_ev_stake_dollars",
                        lambda: config.EV_MAX_DAILY_LOSS_DOLLARS)
    m = _matched()
    result = ev_executor.execute_ev_opportunity(m, _opportunity(), RiskManager(), 1.0)
    assert result is None


def test_daily_budget_allows_a_trade_that_fits_under_the_remaining_room(monkeypatch):
    monkeypatch.setattr(ev_executor.db, "today_ev_stake_dollars",
                        lambda: config.EV_MAX_DAILY_LOSS_DOLLARS - 5.0)
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    result = ev_executor.execute_ev_opportunity(m, _opportunity(ask=0.40), RiskManager(), 1.0)
    assert result is not None


def test_concurrent_position_block_prevents_execution(monkeypatch):
    monkeypatch.setattr(ev_executor.db, "count_open_real_ev_fills",
                        lambda: config.EV_MAX_CONCURRENT_POSITIONS)
    m = _matched()
    result = ev_executor.execute_ev_opportunity(m, _opportunity(), RiskManager(), 1.0)
    assert result is None


def test_trading_health_check_block_prevents_execution(monkeypatch):
    monkeypatch.setattr(
        ev_executor.ev_bet_analysis, "trading_health_check",
        lambda *a, **k: {"keep_trading": False, "reason": "obviously not profitable", "n": 20})
    m = _matched()
    result = ev_executor.execute_ev_opportunity(m, _opportunity(), RiskManager(), 1.0)
    assert result is None


def test_per_game_concentration_block_prevents_execution(monkeypatch):
    monkeypatch.setattr(ev_executor.db, "count_real_ev_fills_for_game",
                        lambda *a, **k: config.EV_MAX_BETS_PER_GAME)
    m = _matched()
    result = ev_executor.execute_ev_opportunity(m, _opportunity(), RiskManager(), 1.0)
    assert result is None


def test_per_game_concentration_allows_a_trade_under_the_cap(monkeypatch):
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(ev_executor.db, "count_real_ev_fills_for_game",
                        lambda *a, **k: config.EV_MAX_BETS_PER_GAME - 1)
    result = ev_executor.execute_ev_opportunity(m, _opportunity(ask=0.40), RiskManager(), 1.0)
    assert result is not None


def test_per_game_concentration_check_uses_this_games_own_away_home_date(monkeypatch):
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    captured = {}
    monkeypatch.setattr(
        ev_executor.db, "count_real_ev_fills_for_game",
        lambda away, home, game_date: captured.update(
            away=away, home=home, game_date=game_date) or 0)
    ev_executor.execute_ev_opportunity(m, _opportunity(ask=0.40), RiskManager(), 1.0)
    assert captured == {"away": m.away, "home": m.home,
                        "game_date": m.game_date.isoformat()}


def test_dry_run_fills_and_logs_without_a_real_order(monkeypatch):
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    rm = RiskManager()
    result = ev_executor.execute_ev_opportunity(m, _opportunity(ask=0.40), rm, 10.0)
    assert result is not None
    assert result["status"] == "filled"
    assert rm.open_position_count == 1  # unhedged position stays open, unlike arb


def test_recheck_failure_skips_rather_than_crashing(monkeypatch):
    m = _matched()
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: None)
    result = ev_executor.execute_ev_opportunity(m, _opportunity(), RiskManager(), 10.0)
    assert result is None


def test_edge_gone_on_recheck_skips(monkeypatch):
    # fresh ask moved up to exactly fair value - net edge now negative
    m = _matched(fresh_ask=0.50)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(outcome="bears", ask=0.40, fair_prob=0.50), RiskManager(), 10.0)
    assert result is None


def test_implausible_ask_fair_gap_blocks_a_thin_stale_quote(monkeypatch):
    # Real incident, 2026-09-19: a $0.02 ask against a 0.50 fair_prob (a
    # 48-point gap) - the classic thin/stale one-lot-quote signature -
    # must be refused, not treated as a legitimate huge edge.
    m = _matched(fresh_ask=0.02)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(outcome="bears", ask=0.02, fair_prob=0.50), RiskManager(), 10.0)
    assert result is None


def test_plausible_ask_fair_gap_is_not_blocked(monkeypatch):
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    result = ev_executor.execute_ev_opportunity(
        m, _opportunity(outcome="bears", ask=0.40, fair_prob=0.50), RiskManager(), 10.0)
    assert result is not None


def test_missing_ask_on_recheck_skips(monkeypatch):
    m = _matched(fresh_ask=None)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    result = ev_executor.execute_ev_opportunity(m, _opportunity(), RiskManager(), 10.0)
    assert result is None


def test_polymarket_side_moneyline_away_is_long():
    m = _matched(venue="polymarket_us", family="game")
    assert ev_executor._polymarket_side_for_outcome(m, "bears") == "long"
    assert ev_executor._polymarket_side_for_outcome(m, "panthers") == "short"


def test_polymarket_side_total_over_is_long():
    m = _matched(venue="polymarket_us", family="total")
    assert ev_executor._polymarket_side_for_outcome(m, "over") == "long"
    assert ev_executor._polymarket_side_for_outcome(m, "under") == "short"


def test_polymarket_side_spread_uses_cover_is_long_true():
    m = _matched(venue="polymarket_us", family="spread", cover_is_long=True)
    assert ev_executor._polymarket_side_for_outcome(m, "cover") == "long"
    assert ev_executor._polymarket_side_for_outcome(m, "no_cover") == "short"


def test_polymarket_side_spread_uses_cover_is_long_false():
    # the backwards-reading gotcha's OTHER physical orientation - must not
    # just default to "cover is always long".
    m = _matched(venue="polymarket_us", family="spread", cover_is_long=False)
    assert ev_executor._polymarket_side_for_outcome(m, "cover") == "short"
    assert ev_executor._polymarket_side_for_outcome(m, "no_cover") == "long"


def test_polymarket_side_spread_without_decode_raises():
    m = _matched(venue="polymarket_us", family="spread", cover_is_long=None)
    with pytest.raises(ValueError):
        ev_executor._polymarket_side_for_outcome(m, "cover")


def test_polymarket_side_team_total_yes_is_long():
    """REAL BUG found live 2026-09-19 (Michael: "there is DEFINITELY a
    lot of opportunity with polymarket. try to figure out bug if it
    exists"): team_total used to fall into the spread branch, which
    requires cover_is_long - a field team_total records never have (both
    physical Polymarket sides carry the SAME team tag, no cover_is_long
    decode exists) - so this ALWAYS raised ValueError for a team_total
    Polymarket outcome, silently failing every real CFB team_total +EV
    opportunity since that family was wired in. team_total gets its own
    branch now: long is always "yes", the same fixed convention as
    total's "long is always over" (no cover_is_long field needed to
    prove that, since team_total's own ingest never decodes one)."""
    m = _matched(venue="polymarket_us", family="team_total", cover_is_long=None)
    assert ev_executor._polymarket_side_for_outcome(m, "yes") == "long"
    assert ev_executor._polymarket_side_for_outcome(m, "no") == "short"


def test_polymarket_side_match_reads_price_source_not_away_label():
    # Tennis's "match" family: player_a/player_b are sorted alphabetically
    # (bot/tennis_ingest.py), with NO fixed relationship to long/short -
    # unlike NFL/CFB moneyline, `outcome == matched.away` would be WRONG
    # here. `matched.away` is deliberately set to the outcome that is
    # actually the SHORT side, to prove the price_source lookup - not the
    # away label - drives the answer.
    m = _matched(venue="polymarket_us", family="match")
    m.away = "bears"  # "bears" is really the short side below - a trap
    m.venue_record.sides["bears"].price_source = "pmus_short_quote"
    m.venue_record.sides["panthers"].price_source = "pmus_long_quote"
    assert ev_executor._polymarket_side_for_outcome(m, "bears") == "short"
    assert ev_executor._polymarket_side_for_outcome(m, "panthers") == "long"


def test_polymarket_side_match_falls_back_to_away_label_without_price_source():
    # A record with no price_source at all (e.g. a bare test double) still
    # degrades to the away-is-long assumption rather than crashing.
    m = _matched(venue="polymarket_us", family="match")
    assert ev_executor._polymarket_side_for_outcome(m, "bears") == "long"
    assert ev_executor._polymarket_side_for_outcome(m, "panthers") == "short"


# --- EV_DRY_RUN independence from arb's DRY_RUN, added 2026-09-16 ---------
# Real gap this split was built to close: both executors used to read the
# SAME config.DRY_RUN, so flipping it for +EV would have also turned on
# real arb order placement, despite arb having no proven edge. These
# prove the two flags genuinely don't interact in either direction.

def test_arb_dry_run_flip_alone_does_not_enable_real_ev_orders(monkeypatch):
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "DRY_RUN", False)     # arb's flag flipped live
    monkeypatch.setattr(config, "EV_DRY_RUN", True)   # +EV's own flag untouched
    monkeypatch.setattr(
        executor, "_place_kalshi_order",
        lambda *a, **k: pytest.fail("must not attempt a real order - EV_DRY_RUN is still True"))
    result = ev_executor.execute_ev_opportunity(m, _opportunity(ask=0.40), RiskManager(), 10.0)
    assert result is not None
    assert result["status"] == "filled"  # the simulated dry-run fill, not a real one


def test_fill_is_recorded_to_ev_fills_with_dry_run_flag(monkeypatch):
    """Real gap found 2026-09-16, the same day EV_DRY_RUN went live: without
    a durable fill log, a filled +EV order (dry-run or real) had no record
    anywhere but a scrolled-away log line - no way to grade it once the
    game resolves. db.log_ev_fill must be called with the FULL decision-
    time context, and the dry_run flag must reflect what config.EV_DRY_RUN
    actually was at send time."""
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    captured = {}
    monkeypatch.setattr(
        ev_executor.db, "log_ev_fill",
        lambda matched, opp, side, dry_run, fill_price, size, source="pregame", elapsed_pct_at_decision=None: captured.update(
            matched=matched, opp=opp, side=side, dry_run=dry_run,
            fill_price=fill_price, size=size, source=source))
    ev_executor.execute_ev_opportunity(m, _opportunity(ask=0.40), RiskManager(), 10.0)
    assert captured["matched"] is m
    assert captured["opp"]["outcome"] == "bears"
    assert captured["side"] == "yes"
    assert captured["dry_run"] is True
    assert captured["size"] == 10.0


def test_fill_is_logged_with_the_fresh_rechecked_ask_not_the_stale_caller_ask(monkeypatch):
    """REAL BUG found live 2026-09-20 (Michael: "check the report and fix
    accordingly"): db.log_ev_fill() used to be handed the ORIGINAL
    `opportunity` dict unchanged - its ask/net_edge/fee were whatever the
    CALLER computed before this function's own fresh recheck (Step 1) ran,
    not what actually cleared EV_MAX_ASK_FAIR_GAP/MIN_EV_EDGE and got sent
    to the exchange. Confirmed on a real fill: the caller's own combo said
    ask=0.06 (stale, WS-driven) while the fresh recheck - and the real
    order - used 0.41, a 35-point gap silently baked into every downstream
    edge-band/fair_prob-band/CLV calculation. fair_prob/n_books are NOT
    rechecked anywhere in this function, so they must stay exactly as the
    caller provided them - only ask/net_edge/fee get corrected."""
    m = _matched(fresh_ask=0.41)  # the FRESH recheck price
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    captured = {}
    monkeypatch.setattr(
        ev_executor.db, "log_ev_fill",
        lambda matched, opp, side, dry_run, fill_price, size, source="pregame", elapsed_pct_at_decision=None: captured.update(opp=opp))

    stale_opp = _opportunity(outcome="bears", ask=0.06, fair_prob=0.50)  # stale caller-side ask
    ev_executor.execute_ev_opportunity(m, stale_opp, RiskManager(), 10.0)

    assert captured["opp"]["ask"] == 0.41  # the fresh price, not the stale 0.06
    assert captured["opp"]["ask"] != stale_opp["ask"]
    assert captured["opp"]["fair_prob"] == 0.50  # untouched - never rechecked here
    # net_edge/fee must be recomputed FROM the fresh ask, not carried over stale
    expected_fee = config.KALSHI_NFL_FEE_COEF * 0.41 * (1 - 0.41)
    assert captured["opp"]["fee"] == pytest.approx(expected_fee)
    assert captured["opp"]["net_edge"] == pytest.approx(0.50 - 0.41 - expected_fee)


def test_ev_fill_log_failure_does_not_prevent_a_reported_fill(monkeypatch):
    # Mirrors bot/executor.py's naked-position logging discipline: a DB
    # write failure must never suppress the real result the caller needs.
    m = _matched(fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "EV_DRY_RUN", True)

    def _boom(*a, **k):
        raise RuntimeError("db is down")

    monkeypatch.setattr(ev_executor.db, "log_ev_fill", _boom)
    result = ev_executor.execute_ev_opportunity(m, _opportunity(ask=0.40), RiskManager(), 10.0)
    assert result is not None
    assert result["status"] == "filled"


def test_ev_dry_run_false_calls_the_real_kalshi_order_function(monkeypatch):
    m = _matched(venue="kalshi", fresh_ask=0.40)
    monkeypatch.setattr(ev_executor, "_refetch_venue_record", lambda matched: m.venue_record)
    monkeypatch.setattr(config, "DRY_RUN", True)       # arb's flag left alone
    monkeypatch.setattr(config, "EV_DRY_RUN", False)   # +EV's own flag flipped live
    captured = {}

    def fake_place_kalshi_order(ref, side, price, size):
        captured["ref"], captured["side"] = ref, side
        captured["price"], captured["size"] = price, size
        return {"status": "filled", "fill_price": price}

    monkeypatch.setattr(executor, "_place_kalshi_order", fake_place_kalshi_order)
    result = ev_executor.execute_ev_opportunity(m, _opportunity(ask=0.40), RiskManager(), 10.0)
    assert result is not None
    assert result["status"] == "filled"
    assert captured["ref"] == "v-bears"
    assert captured["side"] == "yes"
