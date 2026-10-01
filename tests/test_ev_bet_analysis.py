"""
Tests for bot/ev_bet_analysis.py's grading/pnl math - the pure functions
that decide whether a real or dry-run +EV fill actually won, and what it
was worth. Network (sgo)/DB calls are not exercised here; resolve_pending
()'s own event-fetch/DB-write orchestration is covered by the live smoke
test this module's docstring describes, matching this project's existing
convention for API-touching code (e.g. bot/book_backtest.py's own split
between pure grading functions and its live-fetching _main()).
"""

import time

import pytest

from bot import config, ev_bet_analysis as eba


def _event(home_pts, away_pts):
    return {"results": {"game": {"home": {"points": home_pts},
                                 "away": {"points": away_pts}}}}


def _match_event(home_name, away_name, home_pts, away_pts):
    """A tennis 'match' event needs real team objects (unlike _event()
    above) since _grade() must resolve the winner's NAME from them - see
    the real 2026-09-19 bug this guards against."""
    return {
        "teams": {"home": {"names": {"long": home_name}},
                 "away": {"names": {"long": away_name}}},
        "results": {"game": {"home": {"points": home_pts},
                             "away": {"points": away_pts}}},
    }


def _fill(family="game", outcome="colorado_state", team=None, line=None,
         away="byu", home="colorado_state", size_dollars=2.0, fee=0.02,
         fill_price=0.10, sport="cfb", fair_prob=0.10, match_key="k1",
         venue="kalshi", source="pregame"):
    return {"family": family, "outcome": outcome, "team": team, "line": line,
           "away": away, "home": home, "size_dollars": size_dollars,
           "fee": fee, "fill_price": fill_price, "sport": sport,
           "fair_prob": fair_prob, "match_key": match_key, "venue": venue,
           "source": source}


# --- moneyline grading -----------------------------------------------------

def test_moneyline_home_win_grades_correctly():
    f = _fill(outcome="colorado_state")  # home
    result = eba._grade(f, _event(home_pts=30, away_pts=20))
    assert result == "win"


def test_moneyline_away_win_grades_as_loss_for_home_bet():
    f = _fill(outcome="colorado_state")  # home, but away wins
    result = eba._grade(f, _event(home_pts=10, away_pts=20))
    assert result == "loss"


def test_moneyline_tie_is_a_push():
    f = _fill(outcome="colorado_state")
    result = eba._grade(f, _event(home_pts=21, away_pts=21))
    assert result == "push"


def test_missing_score_grades_to_none_not_a_guess():
    f = _fill()
    result = eba._grade(f, {"results": {}})
    assert result is None


# --- tennis match grading - REAL BUG found live 2026-09-19: fill["home"]/
# fill["away"] for tennis are bot/tennis_ingest.py's player_a/player_b
# (an ALPHABETICAL sort label), not the event's real home/away. Reusing
# them as if they were interchangeable with the event's own home/away
# silently paired the WRONG name with the winning score. Regression-
# pinned against the exact two real matches that exposed this. ----------


def test_match_cristina_bucsa_actually_lost_0_2_but_was_graded_a_win():
    # REAL INCIDENT: SportsGameOdds' real event has home=Bucsa (0 sets),
    # away=Jovic (2 sets) - Bucsa LOST. Our fill (alphabetically) stores
    # away="cristina bucsa", home="iva jovic" - the OPPOSITE assignment.
    # Old buggy code graded this a WIN and paid out +$90.30 in real money.
    f = _fill(family="match", outcome="cristina bucsa", away="cristina bucsa",
             home="iva jovic", sport="tennis_wta")
    event = _match_event(home_name="Cristina Bucsa", away_name="Iva Jović",
                         home_pts=0, away_pts=2)
    assert eba._grade(f, event) == "loss"


def test_match_peyton_stearns_actually_won_but_was_graded_a_loss():
    # Same real incident, the complementary bet: SportsGameOdds' event has
    # home=Samsonova (0 sets), away=Stearns (2 sets) - Stearns WON. Our
    # fill stores away="liudmila samsonova", home="peyton stearns" -
    # again the opposite of the event's real labeling. Old buggy code
    # graded the Stearns bet a LOSS (-$9.50) when it should have won.
    f = _fill(family="match", outcome="peyton stearns", away="liudmila samsonova",
             home="peyton stearns", sport="tennis_wta")
    event = _match_event(home_name="Liudmila Samsonova", away_name="Peyton Stearns",
                         home_pts=0, away_pts=2)
    assert eba._grade(f, event) == "win"


def test_match_liudmila_samsonova_bet_correctly_graded_a_loss():
    f = _fill(family="match", outcome="liudmila samsonova", away="liudmila samsonova",
             home="peyton stearns", sport="tennis_wta")
    event = _match_event(home_name="Liudmila Samsonova", away_name="Peyton Stearns",
                         home_pts=0, away_pts=2)
    assert eba._grade(f, event) == "loss"


def test_match_is_a_push_on_a_tie():
    f = _fill(family="match", outcome="cristina bucsa", away="cristina bucsa",
             home="iva jovic", sport="tennis_wta")
    event = _match_event(home_name="Cristina Bucsa", away_name="Iva Jović",
                         home_pts=1, away_pts=1)
    assert eba._grade(f, event) == "push"


def test_match_missing_teams_grades_to_none_not_a_guess():
    f = _fill(family="match", outcome="cristina bucsa", away="cristina bucsa",
             home="iva jovic", sport="tennis_wta")
    event = {"results": {"game": {"home": {"points": 0}, "away": {"points": 2}}}}
    assert eba._grade(f, event) is None


# --- spread grading ---------------------------------------------------------

def test_spread_home_team_covers():
    f = _fill(family="spread", outcome="cover", team="colorado_state", line=-6.5)
    # home wins by 10, needed to win by >6.5 - covers
    result = eba._grade(f, _event(home_pts=30, away_pts=20))
    assert result == "win"


def test_spread_home_team_fails_to_cover():
    f = _fill(family="spread", outcome="cover", team="colorado_state", line=-6.5)
    # home wins by only 3 - does not cover -6.5
    result = eba._grade(f, _event(home_pts=23, away_pts=20))
    assert result == "loss"


def test_spread_no_cover_outcome_wins_when_team_fails_to_cover():
    f = _fill(family="spread", outcome="no_cover", team="colorado_state", line=-6.5)
    result = eba._grade(f, _event(home_pts=23, away_pts=20))
    assert result == "win"


def test_spread_away_team_line_uses_away_margin():
    f = _fill(family="spread", outcome="cover", team="byu", line=6.5)
    # away (byu) loses by only 3 - covers its own +6.5
    result = eba._grade(f, _event(home_pts=23, away_pts=20))
    assert result == "win"


def test_spread_exact_push():
    f = _fill(family="spread", outcome="cover", team="colorado_state", line=-10.0)
    result = eba._grade(f, _event(home_pts=30, away_pts=20))
    assert result == "push"


# --- total grading -----------------------------------------------------------

def test_total_over_wins_when_combined_exceeds_line():
    f = _fill(family="total", outcome="over", line=45.5)
    result = eba._grade(f, _event(home_pts=30, away_pts=20))
    assert result == "win"


def test_total_under_wins_when_combined_below_line():
    f = _fill(family="total", outcome="under", line=55.5)
    result = eba._grade(f, _event(home_pts=30, away_pts=20))
    assert result == "win"


def test_total_exact_push():
    f = _fill(family="total", outcome="over", line=50.0)
    result = eba._grade(f, _event(home_pts=30, away_pts=20))
    assert result == "push"


# --- team_total grading - REAL BUG found live 2026-09-19 (Michael: "pnl
# is clearly wrong because i am up in money"): _grade() had NO branch for
# family=="team_total" at all - every CFB team_total fill silently fell
# through to the final `return None` and stayed status='open' forever, no
# matter how long its game had already finished. Confirmed on 4 real
# fills stuck open since 2026-09-18; fixing this revealed 2 of them were
# real wins ($31.16 and $5.18) never counted in any PnL total. ----------


def test_team_total_over_wins_when_team_exceeds_its_own_line():
    # home="texas tech" scored 28 (per fill's own home field) - over 21.5
    f = _fill(family="team_total", outcome="yes", team="texas tech", line=21.5,
             away="houston", home="texas tech")
    result = eba._grade(f, _event(home_pts=28, away_pts=26))
    assert result == "win"


def test_team_total_under_loses_the_yes_over_bet():
    # texas tech scored 28, bet is "yes" (over) 30.5 - did not clear it
    f = _fill(family="team_total", outcome="yes", team="texas tech", line=30.5,
             away="houston", home="texas tech")
    result = eba._grade(f, _event(home_pts=28, away_pts=26))
    assert result == "loss"


def test_team_total_away_team_uses_its_own_away_points():
    # houston (away) scored 26 - over 21.5 -> yes wins
    f = _fill(family="team_total", outcome="yes", team="houston", line=21.5,
             away="houston", home="texas tech")
    result = eba._grade(f, _event(home_pts=28, away_pts=26))
    assert result == "win"


def test_team_total_no_outcome_wins_when_team_stays_under():
    f = _fill(family="team_total", outcome="no", team="texas tech", line=30.5,
             away="houston", home="texas tech")
    result = eba._grade(f, _event(home_pts=28, away_pts=26))
    assert result == "win"


def test_team_total_exact_push():
    f = _fill(family="team_total", outcome="yes", team="texas tech", line=28.0,
             away="houston", home="texas tech")
    result = eba._grade(f, _event(home_pts=28, away_pts=26))
    assert result == "push"


def test_team_total_missing_team_or_line_grades_to_none():
    f = _fill(family="team_total", outcome="yes", team=None, line=21.5)
    result = eba._grade(f, _event(home_pts=28, away_pts=26))
    assert result is None


def test_unknown_family_grades_to_none():
    f = _fill(family="overtime", outcome="over", line=10.0)
    result = eba._grade(f, _event(home_pts=30, away_pts=20))
    assert result is None


# --- realized pnl -------------------------------------------------------------
#
# REAL BUG found live 2026-09-19 (Michael: "make sure the expected gain is
# accurate"): `fee` is a PER-CONTRACT dollar amount (fee_coef*ask*(1-ask),
# same units as `ask` - dollars per $1 of face value), so the total fee
# for a $size stake is fee * (size/fill_price) CONTRACTS, not fee * size
# directly. The old code understated the real fee by a factor of
# 1/fill_price. Fixed; these tests are pinned to the corrected math.


def test_realized_pnl_win_pays_out_the_full_contract_value():
    f = _fill(size_dollars=2.0, fill_price=0.10, fee=0.02)
    pnl = eba._realized_pnl(f, "win")
    # 2.0 staked at 0.10 -> 20 "contracts" worth $1 each if win = $20,
    # gross pnl = 20 - 2 = 18, minus fee (0.02 * 2.0 / 0.10 = 0.40)
    assert pnl == pytest.approx(18.0 - 0.40)


def test_realized_pnl_loss_forfeits_the_full_stake():
    f = _fill(size_dollars=2.0, fill_price=0.10, fee=0.02)
    pnl = eba._realized_pnl(f, "loss")
    assert pnl == pytest.approx(-2.0 - 0.40)


def test_realized_pnl_push_only_loses_the_fee():
    f = _fill(size_dollars=2.0, fill_price=0.10, fee=0.02)
    pnl = eba._realized_pnl(f, "push")
    assert pnl == pytest.approx(-0.40)


# --- bucket/report aggregation -------------------------------------------------

def test_bucket_aggregates_wins_losses_and_pnl():
    # REAL BUG found live 2026-09-19 (Michael: "make sure the expected
    # gain is accurate"): net_edge is EV per CONTRACT, so expected_pnl
    # for a $size stake must divide by `ask` (the number of contracts
    # bought is size/ask) - `net_edge * size_dollars` alone understated
    # the true expected profit by a factor of 1/ask. Fixed; pinned here.
    fills = [
        {"result": "win", "fair_prob": 0.6, "realized_pnl": 5.0,
         "net_edge": 0.1, "size_dollars": 2.0, "ask": 0.5},
        {"result": "loss", "fair_prob": 0.6, "realized_pnl": -2.0,
         "net_edge": 0.1, "size_dollars": 2.0, "ask": 0.4},
        {"result": "push", "fair_prob": 0.5, "realized_pnl": -0.04,
         "net_edge": 0.05, "size_dollars": 2.0, "ask": 0.5},
    ]
    b = eba._bucket(fills)
    assert b.n == 3
    assert b.wins == 1
    assert b.losses == 1
    assert b.pushes == 1
    assert b.realized_pnl == pytest.approx(5.0 - 2.0 - 0.04)
    assert b.expected_pnl == pytest.approx(
        0.1 * 2.0 / 0.5 + 0.1 * 2.0 / 0.4 + 0.05 * 2.0 / 0.5)
    assert len(b.brier_terms) == 2  # push excluded from calibration scoring


# --- size-weighted average edge, added 2026-09-19 (Michael: "use the
# proportion of the volume placed times the expected value... so one bet
# doesn't influence the whole thing") -------------------------------------


def test_bucket_weighted_edge_is_dollar_weighted_not_contract_weighted():
    # A tiny stake at a thin ask (huge implied contract count -> huge
    # RAW expected_pnl) must NOT dominate the weighted edge the way it
    # dominates expected_pnl - this is exactly the real incident where a
    # single $15 bet at a $0.02 ask was 75% of a 56-bet expected_pnl total.
    fills = [
        {"result": "win", "fair_prob": 0.5, "realized_pnl": 1.0,
         "net_edge": 0.48, "size_dollars": 15.0, "ask": 0.02},   # thin outlier
        {"result": "loss", "fair_prob": 0.5, "realized_pnl": -1.0,
         "net_edge": 0.05, "size_dollars": 15.0, "ask": 0.50},   # normal bet, same stake
    ]
    b = eba._bucket(fills)
    assert b.staked == pytest.approx(30.0)
    # weighted by DOLLARS staked (15/30 each), not by contract count:
    assert b.weighted_edge == pytest.approx((0.48 * 15.0 + 0.05 * 15.0) / 30.0)
    # the raw expected_pnl is still hugely skewed by the same outlier -
    # proving the weighted stat is a genuinely different, not derived, number
    assert b.expected_pnl == pytest.approx(0.48 * 15.0 / 0.02 + 0.05 * 15.0 / 0.50)
    assert b.weighted_edge < 0.3  # nowhere near expected_pnl's distortion


def test_bucket_weighted_edge_is_zero_with_no_stake():
    b = eba._bucket([])
    assert b.staked == 0.0
    assert b.weighted_edge == 0.0


# --- edge-bucket breakdown, added 2026-09-19 ------------------------------


def test_print_edge_buckets_splits_by_decision_time_edge(capsys):
    fills = [
        {"net_edge": 0.03, "size_dollars": 10.0, "realized_pnl": -8.0, "result": "loss"},
        {"net_edge": 0.03, "size_dollars": 10.0, "realized_pnl": -9.0, "result": "loss"},
        {"net_edge": 0.12, "size_dollars": 10.0, "realized_pnl": +12.0, "result": "win"},
    ]
    eba._print_edge_buckets(fills)
    out = capsys.readouterr().out
    assert "edge [2%,5%)" in out
    assert "edge [10%,15%)" in out
    assert "W-L=0-2" in out  # the low-edge band's real record
    assert "W-L=1-0" in out  # the higher-edge band's real record


def test_print_edge_buckets_handles_no_fills(capsys):
    eba._print_edge_buckets([])
    out = capsys.readouterr().out
    assert "no resolved real fills yet" in out


# --- fair_prob bucket breakdown, added 2026-09-20 (Michael: "some of
# them are too high odds (+2000). create a cap...") ------------------


def test_print_fair_prob_buckets_splits_by_sharp_consensus_probability(capsys):
    fills = [
        {"fair_prob": 0.08, "size_dollars": 10.0, "realized_pnl": -10.0, "result": "loss"},
        {"fair_prob": 0.15, "size_dollars": 10.0, "realized_pnl": -10.0, "result": "loss"},
        {"fair_prob": 0.60, "size_dollars": 10.0, "realized_pnl": +8.0, "result": "win"},
    ]
    eba._print_fair_prob_buckets(fills)
    out = capsys.readouterr().out
    assert "fair_prob [0%,10%)" in out
    assert "fair_prob [10%,20%)" in out
    assert "fair_prob [50%,70%)" in out
    assert "W-L=1-0" in out  # the favorite band's real record


def test_print_fair_prob_buckets_handles_no_fills(capsys):
    eba._print_fair_prob_buckets([])
    out = capsys.readouterr().out
    assert "no resolved real fills yet" in out


# --- trading_health_check() - the performance-based kill switch added
# 2026-09-18 (Michael: "stop trading as soon as it is becoming obviously
# not profitable or trade is constantly being below ev level"). Follows
# this file's own stated convention of not touching a real DB - db.
# list_resolved_ev_fills() is monkeypatched to return plain dicts, same
# shape as _bucket()'s own tests above. -------------------------------


def _resolved(result, fair_prob, realized_pnl, dry_run=0, net_edge=0.05,
              size_dollars=2.0, ask=0.5):
    return {"result": result, "fair_prob": fair_prob, "realized_pnl": realized_pnl,
           "dry_run": dry_run, "net_edge": net_edge, "size_dollars": size_dollars,
           "ask": ask}


def test_health_check_keeps_trading_below_the_minimum_sample_size(monkeypatch):
    # Even a run of straight losses shouldn't trip the switch on a tiny
    # sample - exactly the "n=3 is illustrative, not a guarantee" trap
    # this project has already been careful about elsewhere.
    fills = [_resolved("loss", 0.6, -2.0) for _ in range(5)]
    monkeypatch.setattr(eba.db, "list_resolved_ev_fills", lambda: fills)
    result = eba.trading_health_check(min_n=15)
    assert result["keep_trading"] is True
    assert "15" in result["reason"] or "need" in result["reason"]


def test_health_check_ignores_dry_run_fills_for_the_sample_count(monkeypatch):
    # 20 dry-run losses must NOT count toward the real-money sample -
    # a dry-run result says nothing about whether real execution works.
    fills = [_resolved("loss", 0.6, -2.0, dry_run=1) for _ in range(20)]
    monkeypatch.setattr(eba.db, "list_resolved_ev_fills", lambda: fills)
    result = eba.trading_health_check(min_n=15)
    assert result["keep_trading"] is True
    assert result["n"] == 0


def test_health_check_trips_on_a_pnl_ci_entirely_below_zero(monkeypatch):
    fills = [_resolved("loss", 0.5, -2.04) for _ in range(20)]
    monkeypatch.setattr(eba.db, "list_resolved_ev_fills", lambda: fills)
    result = eba.trading_health_check(min_n=15)
    assert result["keep_trading"] is False
    assert "not profitable" in result["reason"]


def test_health_check_trips_on_a_calibration_gap(monkeypatch):
    # Model predicted these should win ~70% of the time (fair_prob=0.7);
    # they're actually winning only 20% - a real calibration failure, not
    # just a bad-variance streak, even though realized PnL swings enough
    # that the PnL-CI check alone might not catch it every time.
    fills = (
        [_resolved("win", 0.7, 15.0) for _ in range(4)]
        + [_resolved("loss", 0.7, -2.0) for _ in range(16)]
    )
    monkeypatch.setattr(eba.db, "list_resolved_ev_fills", lambda: fills)
    result = eba.trading_health_check(min_n=15)
    assert result["keep_trading"] is False
    assert "below EV level" in result["reason"]


def test_health_check_keeps_trading_when_performance_looks_fine(monkeypatch):
    fills = (
        [_resolved("win", 0.55, 3.0) for _ in range(11)]
        + [_resolved("loss", 0.55, -2.0) for _ in range(9)]
    )
    monkeypatch.setattr(eba.db, "list_resolved_ev_fills", lambda: fills)
    result = eba.trading_health_check(min_n=15)
    assert result["keep_trading"] is True
    assert result["n"] == 20


def test_resolve_pending_one_bad_fill_does_not_block_the_rest(monkeypatch):
    """REAL BUG found live 2026-09-19: before this fix, an exception
    raised while resolving ONE fill (the tennis game/match routing bug
    above is a real example that hit this) aborted resolve_pending()'s
    whole loop, leaving every fill queued after it in db.list_open_ev_
    fills()'s iteration order unresolved too - not just the one that
    actually failed. Tests the generic try/except isolation directly
    (not the specific tennis bug, which has its own dedicated test above)
    by forcing _grade() to raise for one specific fill id."""
    fills = []
    for i in (1, 2, 3):
        f = _fill(family="game", outcome="colorado state", sport="cfb")
        f["id"] = i
        f["event_ref"] = f"e{i}"
        f["game_date"] = "2020-01-01"  # old enough to resolve
        fills.append(f)

    monkeypatch.setattr(eba.db, "list_open_ev_fills", lambda: fills)
    monkeypatch.setattr(
        eba.sgo, "get_events_by_ids",
        lambda ids: [{"status": {"completed": True},
                     "results": {"game": {"home": {"points": 10}, "away": {"points": 0}}}}])
    real_grade = eba._grade

    def _grade_bombs_on_fill_2(fill, event):
        if fill["id"] == 2:
            raise RuntimeError("simulated crash resolving this one fill")
        return real_grade(fill, event)

    monkeypatch.setattr(eba, "_grade", _grade_bombs_on_fill_2)
    resolved_ids = []
    monkeypatch.setattr(
        eba.db, "mark_ev_fill_resolved",
        lambda fill_id, *a, **k: resolved_ids.append(fill_id))

    summary = eba.resolve_pending()

    assert resolved_ids == [1, 3]  # both good fills resolved despite fill 2 crashing
    assert summary["resolved"] == 2
    assert summary["errored"] == 1


def test_health_check_uses_the_configured_default_min_n(monkeypatch):
    fills = [_resolved("loss", 0.9, -2.0) for _ in range(config.EV_KILL_SWITCH_MIN_RESOLVED_BETS - 1)]
    monkeypatch.setattr(eba.db, "list_resolved_ev_fills", lambda: fills)
    result = eba.trading_health_check()  # no min_n override - uses config
    assert result["keep_trading"] is True


# --- _closing_fair_prob() - PREGAME closing-line-value, REDESIGNED
# 2026-09-22 (Michael: "clv for live game is very inaccurate a close to
# useles... pregame should be clv right before kickoff"). No longer
# re-derives anything from sharp_ingest/the fetched event's odds at all -
# just reads the last row THIS PROJECT ITSELF already logged (bot/
# ev_main.py's own <sport>_<family>_ev_evals tables, via
# db.last_eval_before()) strictly before the event's real kickoff
# (event["status"]["startsAt"]). db.last_eval_before() is mocked here -
# these are pure-function tests of _closing_fair_prob()'s own orchestration
# (reading startsAt, calling through with the right args, handling a
# missing kickoff/missing row), not of the DB query itself. -----------------


def _event_with_kickoff(starts_at="2026-09-13T17:00:00.000Z", completed=True):
    return {"status": {"startsAt": starts_at, "completed": completed}}


def test_closing_fair_prob_queries_local_history_before_real_kickoff(monkeypatch):
    calls = []
    monkeypatch.setattr(
        eba.db, "last_eval_before",
        lambda sport, family, match_key, venue, outcome, before_ts: (
            calls.append((sport, family, match_key, venue, outcome, before_ts))
            or {"fair_prob": 0.62, "n_books": 3}))
    fill = _fill(sport="cfb", family="spread", match_key="cfbspread|k|3.5",
                venue="kalshi", outcome="cover")
    fair, n_books = eba._closing_fair_prob(fill, _event_with_kickoff())
    assert fair == 0.62
    assert n_books == 3
    assert len(calls) == 1
    sport, family, match_key, venue, outcome, before_ts = calls[0]
    assert (sport, family, match_key, venue, outcome) == (
        "cfb", "spread", "cfbspread|k|3.5", "kalshi", "cover")
    # 2026-09-13T17:00:00Z as an epoch timestamp:
    assert before_ts == pytest.approx(
        eba._parse_iso_utc("2026-09-13T17:00:00.000Z").timestamp())


def test_closing_fair_prob_returns_none_without_a_real_kickoff_time():
    fill = _fill()
    fair, n_books = eba._closing_fair_prob(fill, _event_with_kickoff(starts_at=None))
    assert fair is None
    assert n_books is None


def test_closing_fair_prob_returns_none_when_nothing_was_logged_before_kickoff(monkeypatch):
    monkeypatch.setattr(eba.db, "last_eval_before", lambda *a, **k: None)
    fill = _fill()
    fair, n_books = eba._closing_fair_prob(fill, _event_with_kickoff())
    assert fair is None
    assert n_books is None


def test_resolve_one_never_computes_closing_fair_prob_for_a_live_fill(monkeypatch):
    """Live fills get their convergence signal from bot/ev_live.py's own
    short-horizon snapshot (live_snapshot_*), captured at fill time - this
    (now-pregame-only) function must never even be CALLED for one."""
    called = []
    monkeypatch.setattr(eba, "_closing_fair_prob", lambda *a, **k: called.append(1))
    event = {"status": {"completed": True},
            "results": {"game": {"home": {"points": 10}, "away": {"points": 3}}}}
    monkeypatch.setattr(eba.sgo, "get_events_by_ids", lambda ids: [event])
    monkeypatch.setattr(eba.db, "mark_ev_fill_resolved", lambda *a, **k: None)
    fill = _fill(family="game", outcome="colorado_state", away="byu",
                home="colorado_state", source="live")
    fill["id"] = 1
    fill["game_date"] = "2026-09-13"
    fill["event_ref"] = "sgo-e1"
    summary = {"resolved": 0, "unresolvable": 0, "still_pending": 0, "errored": 0}
    eba._resolve_one(fill, time.time(), summary)
    assert called == []


# --- _live_drift_by_delay() - live-bet convergence CURVE, added
# 2026-09-22 (Michael: "for live clv do multiple not just 60s") - one row
# per config.EV_LIVE_SNAPSHOT_DELAYS_S entry, sourced from
# db.list_live_snapshots() (mocked here) rather than columns on the fill
# itself. --------------------------------------------------------------


def _live_fill(id, fair_prob=0.50, ask=0.40, result="win"):
    f = _fill(sport="nfl", family="game", outcome="bears", source="live",
             fair_prob=fair_prob, fill_price=ask)
    f["id"] = id
    f["ts"] = 0.0
    f["ask"] = ask
    f["net_edge"] = fair_prob - ask
    f["dry_run"] = 0
    f["result"] = result
    return f


def _snap(fill_id, delay_s, fair_prob=None, ask=None, n_books=3):
    return {"fill_id": fill_id, "delay_s": delay_s, "snapshot_ts": 0.0,
           "ask": ask, "fair_prob": fair_prob, "n_books": n_books}


def test_live_drift_by_delay_is_empty_with_no_live_fills():
    assert eba._live_drift_by_delay([_fill(source="pregame")]) == []


def test_live_drift_by_delay_returns_one_row_per_delay(monkeypatch):
    fills = [_live_fill(1, fair_prob=0.50)]
    monkeypatch.setattr(
        eba.db, "list_live_snapshots",
        lambda fill_ids: [_snap(1, 10, fair_prob=0.52), _snap(1, 60, fair_prob=0.58)])
    rows = eba._live_drift_by_delay(fills)
    assert [r["delay_s"] for r in rows] == [10, 60]
    assert rows[0]["mean_sharp_drift"] == pytest.approx(0.02)
    assert rows[1]["mean_sharp_drift"] == pytest.approx(0.08)


def test_live_drift_by_delay_splits_win_rate_by_direction(monkeypatch):
    fills = [_live_fill(1, fair_prob=0.50, result="win"),
            _live_fill(2, fair_prob=0.50, result="loss")]
    monkeypatch.setattr(
        eba.db, "list_live_snapshots",
        lambda fill_ids: [_snap(1, 30, fair_prob=0.60),   # positive drift, won
                          _snap(2, 30, fair_prob=0.40)])  # negative drift, lost
    rows = eba._live_drift_by_delay(fills)
    assert len(rows) == 1
    r = rows[0]
    assert r["positive"] == {"n": 1, "decided": 1, "wins": 1, "win_rate": 1.0}
    assert r["negative"] == {"n": 1, "decided": 1, "wins": 0, "win_rate": 0.0}


def test_live_drift_by_delay_includes_ask_drift_when_present(monkeypatch):
    fills = [_live_fill(1, fair_prob=0.50, ask=0.40)]
    monkeypatch.setattr(
        eba.db, "list_live_snapshots",
        lambda fill_ids: [_snap(1, 10, fair_prob=0.52, ask=0.45)])
    rows = eba._live_drift_by_delay(fills)
    assert rows[0]["mean_ask_drift"] == pytest.approx(0.05)


def test_live_drift_by_delay_skips_a_delay_with_no_sharp_reading_at_all(monkeypatch):
    # A snapshot with ask but no fair_prob (sharp side never refreshed in
    # time) contributes no sharp-drift row for that delay.
    fills = [_live_fill(1)]
    monkeypatch.setattr(
        eba.db, "list_live_snapshots",
        lambda fill_ids: [_snap(1, 10, fair_prob=None, ask=0.45)])
    assert eba._live_drift_by_delay(fills) == []


def test_live_drift_by_delay_ignores_snapshots_for_unknown_fill_ids(monkeypatch):
    # Defensive: a snapshot whose fill_id isn't in the passed-in fills
    # (e.g. a race with a fill that got deleted) must not KeyError.
    fills = [_live_fill(1)]
    monkeypatch.setattr(
        eba.db, "list_live_snapshots",
        lambda fill_ids: [_snap(999, 10, fair_prob=0.55)])
    assert eba._live_drift_by_delay(fills) == []


# --- _fill_row()'s snapshot-aware drift column, added 2026-09-22 --------


def test_fill_row_live_sharp_drift_uses_the_latest_available_delay():
    f = _live_fill(1, fair_prob=0.50)
    snapshots = [_snap(1, 10, fair_prob=0.52), _snap(1, 60, fair_prob=0.61)]
    row = eba._fill_row(f, snapshots)
    assert row["live_sharp_drift"] == pytest.approx(0.11)  # 0.61 - 0.50, not 10s's 0.02


def test_fill_row_live_sharp_drift_is_none_without_snapshots():
    f = _live_fill(1, fair_prob=0.50)
    assert eba._fill_row(f, None)["live_sharp_drift"] is None
    assert eba._fill_row(f, [])["live_sharp_drift"] is None


def test_fill_row_live_sharp_drift_skips_snapshots_with_no_sharp_reading():
    f = _live_fill(1, fair_prob=0.50)
    snapshots = [_snap(1, 10, fair_prob=None, ask=0.45)]
    assert eba._fill_row(f, snapshots)["live_sharp_drift"] is None


# --- _print_line_movement() smoke test (just proves it doesn't crash and
# handles the "no CLV data yet" case, since it's print-only) -----------------


def test_print_line_movement_handles_fills_with_no_closing_data(capsys):
    eba._print_line_movement([_resolved("win", 0.6, 5.0)])
    assert capsys.readouterr().out == ""  # no CLV section printed at all


def test_print_line_movement_reports_positive_and_negative_clv(capsys):
    fills = [
        {**_resolved("win", 0.5, 3.0), "closing_fair_prob": 0.6},   # +0.1 CLV
        {**_resolved("loss", 0.5, -2.0), "closing_fair_prob": 0.4},  # -0.1 CLV
    ]
    eba._print_line_movement(fills)
    out = capsys.readouterr().out
    assert "Line movement" in out
    assert "positive CLV" in out
    assert "negative CLV" in out


# --- detailed per-bet listing, added 2026-09-20 (Michael: "give more
# detail report of the ev bets place") -----------------------------------


def test_american_odds_converts_fair_prob_correctly():
    assert eba._american_odds(0.10) == "+900"
    assert eba._american_odds(0.60) == "-150"
    assert eba._american_odds(None) == "n/a"
    assert eba._american_odds(0.0) == "n/a"
    assert eba._american_odds(1.0) == "n/a"


def _fill_row(id_, ts, match_key="cfbgame|2026-09-20|a-b", outcome="a",
             family="game", source="pregame", size_dollars=5.0, ask=0.4,
             fair_prob=0.5, net_edge=0.06, result="win", realized_pnl=2.0,
             closing_fair_prob=None):
    return {"id": id_, "ts": ts, "match_key": match_key, "outcome": outcome,
           "family": family, "source": source, "size_dollars": size_dollars,
           "ask": ask, "fair_prob": fair_prob, "net_edge": net_edge,
           "result": result, "realized_pnl": realized_pnl,
           "closing_fair_prob": closing_fair_prob}


def test_print_recent_fills_shows_most_recent_first(capsys):
    fills = [
        _fill_row(1, ts=100, match_key="cfbgame|2026-09-19|old-game"),
        _fill_row(2, ts=200, match_key="cfbgame|2026-09-20|new-game"),
    ]
    eba._print_recent_fills(fills)
    out = capsys.readouterr().out
    new_idx = out.index("new-game")
    old_idx = out.index("old-game")
    assert new_idx < old_idx  # most recent (higher ts) printed first


def test_print_recent_fills_caps_at_n(capsys):
    fills = [_fill_row(i, ts=i) for i in range(30)]
    eba._print_recent_fills(fills, n=5)
    out = capsys.readouterr().out
    assert "Most recent 5" in out


def test_print_recent_fills_handles_no_fills(capsys):
    eba._print_recent_fills([])
    out = capsys.readouterr().out
    assert "(none yet)" in out


def test_print_recent_fills_shows_clv_when_present(capsys):
    fills = [_fill_row(1, ts=1, fair_prob=0.40, closing_fair_prob=0.45)]
    eba._print_recent_fills(fills)
    out = capsys.readouterr().out
    assert "+0.050" in out


# --- _print_open_positions, added 2026-09-21 (Michael: "Add report with
# the bets placed and there remaining size") -----------------------------


def _open_fill(id_, ts, match_key="cfbgame|2026-09-20|a-b", outcome="a",
              venue="kalshi", size_dollars=5.0, fair_prob=0.5, net_edge=0.06,
              source="pregame", dry_run=0):
    return {"id": id_, "ts": ts, "match_key": match_key, "outcome": outcome,
           "venue": venue, "size_dollars": size_dollars, "fair_prob": fair_prob,
           "net_edge": net_edge, "source": source, "dry_run": dry_run}


def test_print_open_positions_handles_no_open_fills(capsys, monkeypatch):
    monkeypatch.setattr(eba.db, "today_ev_stake_dollars", lambda: 0.0)
    eba._print_open_positions([])
    out = capsys.readouterr().out
    assert "(none)" in out
    assert "Currently OPEN real positions (0)" in out


def test_print_open_positions_shows_real_open_positions(capsys, monkeypatch):
    monkeypatch.setattr(eba.db, "today_ev_stake_dollars", lambda: 12.0)
    monkeypatch.setattr(eba.config, "EV_MAX_DAILY_LOSS_DOLLARS", 50.0)
    monkeypatch.setattr(eba.config, "EV_MAX_CONCURRENT_POSITIONS", 5)
    fills = [
        _open_fill(1, ts=time.time(), match_key="nflgame|2026-09-20|bears-panthers",
                  outcome="bears", size_dollars=8.0),
    ]
    eba._print_open_positions(fills)
    out = capsys.readouterr().out
    assert "Currently OPEN real positions (1)" in out
    assert "bears-panthers" in out
    assert "$12.00" in out and "$50.00" in out  # today's stake vs budget
    assert "1 / 5" in out  # open count vs cap


def test_print_open_positions_excludes_dry_run_from_the_real_count(capsys, monkeypatch):
    monkeypatch.setattr(eba.db, "today_ev_stake_dollars", lambda: 0.0)
    fills = [
        _open_fill(1, ts=time.time(), dry_run=0),
        _open_fill(2, ts=time.time(), dry_run=1),
        _open_fill(3, ts=time.time(), dry_run=1),
    ]
    eba._print_open_positions(fills)
    out = capsys.readouterr().out
    assert "Currently OPEN real positions (1)" in out
    assert "2 open DRY-RUN position(s)" in out


# --- _daily_series() / _breakdown_by_sport_family() - Pikkit-mirroring
# dashboard data, added 2026-09-22 (Michael: "lets try mirror with
# pikkit. with the calendar thing. simulated/expected profits") --------


_daily_fill_id = [0]


def _daily_fill(resolved_ts, realized_pnl, net_edge=0.10, size_dollars=10.0,
                ask=0.40, result="win", sport="nfl", family="game", fair_prob=0.55):
    _daily_fill_id[0] += 1
    return {"id": _daily_fill_id[0], "resolved_ts": resolved_ts, "ts": resolved_ts - 100,
           "realized_pnl": realized_pnl, "net_edge": net_edge, "size_dollars": size_dollars,
           "ask": ask, "result": result, "sport": sport, "family": family,
           "fair_prob": fair_prob, "source": "pregame", "closing_fair_prob": None}


def test_daily_series_groups_by_resolved_date_and_accumulates():
    import datetime as _dt
    day1 = _dt.datetime(2026, 9, 20, 12, 0).timestamp()
    day2 = _dt.datetime(2026, 9, 21, 12, 0).timestamp()
    fills = [
        _daily_fill(day1, realized_pnl=5.0, result="win"),
        _daily_fill(day1, realized_pnl=-2.0, result="loss"),
        _daily_fill(day2, realized_pnl=3.0, result="win"),
    ]
    rows = eba._daily_series(fills)
    assert [r["date"] for r in rows] == ["2026-09-20", "2026-09-21"]
    assert rows[0]["n"] == 2
    assert rows[0]["realized_pnl"] == pytest.approx(3.0)
    assert rows[0]["cumulative_realized_pnl"] == pytest.approx(3.0)
    assert rows[1]["realized_pnl"] == pytest.approx(3.0)
    assert rows[1]["cumulative_realized_pnl"] == pytest.approx(6.0)  # running total


def test_daily_series_falls_back_to_ts_when_resolved_ts_missing():
    import datetime as _dt
    day = _dt.datetime(2026, 9, 20, 12, 0).timestamp()
    f = _daily_fill(day, realized_pnl=1.0)
    del f["resolved_ts"]
    f["ts"] = day
    rows = eba._daily_series([f])
    assert rows[0]["date"] == "2026-09-20"


def test_daily_series_tracks_expected_pnl_separately_from_realized():
    import datetime as _dt
    day = _dt.datetime(2026, 9, 20, 12, 0).timestamp()
    # net_edge=0.10, size=10.0, ask=0.40 -> expected = 0.10 * 10.0 / 0.40 = 2.5
    f = _daily_fill(day, realized_pnl=-5.0, net_edge=0.10, size_dollars=10.0, ask=0.40)
    rows = eba._daily_series([f])
    assert rows[0]["expected_pnl"] == pytest.approx(2.5)
    assert rows[0]["realized_pnl"] == pytest.approx(-5.0)  # genuinely different from expected
    assert rows[0]["cumulative_expected_pnl"] == pytest.approx(2.5)


def test_daily_series_empty_with_no_fills():
    assert eba._daily_series([]) == []


def test_expected_pnl_dollars_guards_against_missing_ask():
    f = _daily_fill(0.0, realized_pnl=0.0, net_edge=0.10, size_dollars=10.0)
    f["ask"] = None
    assert eba._expected_pnl_dollars(f) == 0.0
    f["ask"] = 0.0
    assert eba._expected_pnl_dollars(f) == 0.0


def test_breakdown_by_sport_family_groups_and_aggregates():
    fills = [
        _daily_fill(0.0, realized_pnl=5.0, sport="nfl", family="game", result="win"),
        _daily_fill(0.0, realized_pnl=-2.0, sport="nfl", family="game", result="loss"),
        _daily_fill(0.0, realized_pnl=3.0, sport="mlb", family="spread", result="win"),
    ]
    rows = eba._breakdown_by_sport_family(fills)
    assert len(rows) == 2
    nfl_row = next(r for r in rows if r["sport"] == "nfl")
    assert nfl_row["family"] == "game"
    assert nfl_row["n"] == 2
    assert nfl_row["wins"] == 1 and nfl_row["losses"] == 1
    assert nfl_row["realized_pnl"] == pytest.approx(3.0)
    mlb_row = next(r for r in rows if r["sport"] == "mlb")
    assert mlb_row["n"] == 1


def test_breakdown_by_sport_family_empty_with_no_fills():
    assert eba._breakdown_by_sport_family([]) == []


def test_print_breakdown_and_daily_series_smoke(capsys):
    """Just proves these don't crash on both empty and populated input -
    the aggregation math itself is already covered above."""
    eba._print_breakdown([])
    eba._print_daily_series([])
    fills = [_daily_fill(time.time(), realized_pnl=1.0)]
    eba._print_breakdown(fills)
    eba._print_daily_series(fills)
    out = capsys.readouterr().out
    assert "no resolved real fills yet" in out
    assert "nfl" in out


# --- CLV-implied PnL, added 2026-09-22 (Michael: "also add one based on
# clv calcuated to show the calculated pnl") - "if the closing line was
# right" theoretical profit, a lower-variance third lens alongside
# realized and expected PnL. ---------------------------------------------


def test_clv_implied_prob_uses_closing_fair_prob_for_a_pregame_fill():
    f = _fill(source="pregame")
    f["closing_fair_prob"] = 0.62
    assert eba._clv_implied_prob(f, {}) == 0.62


def test_clv_implied_prob_uses_latest_live_snapshot_for_a_live_fill():
    f = _fill(source="live")
    f["id"] = 7
    f["closing_fair_prob"] = None
    snaps = {7: [_snap(7, 10, fair_prob=0.50), _snap(7, 60, fair_prob=0.58)]}
    assert eba._clv_implied_prob(f, snaps) == 0.58  # the LATEST delay, not the first


def test_clv_implied_prob_is_none_for_a_live_fill_with_no_snapshots_yet():
    f = _fill(source="live")
    f["id"] = 7
    f["closing_fair_prob"] = None
    assert eba._clv_implied_prob(f, {}) is None


def test_clv_implied_pnl_dollars_matches_the_standard_edge_formula():
    f = _fill()
    f["ask"] = 0.40
    f["size_dollars"] = 10.0
    f["fee"] = 0.01
    # implied_prob=0.55 -> edge = 0.55 - 0.40 - 0.01 = 0.14 -> pnl = 0.14 * 10/0.40
    pnl = eba._clv_implied_pnl_dollars(f, implied_prob=0.55)
    assert pnl == pytest.approx(0.14 * 10.0 / 0.40)


def test_clv_implied_pnl_dollars_guards_missing_ask():
    f = _fill()
    f["ask"] = None
    assert eba._clv_implied_pnl_dollars(f, implied_prob=0.55) == 0.0


def test_bucket_summary_reports_clv_implied_pnl_with_coverage_count():
    f1 = _daily_fill(0.0, realized_pnl=1.0)   # pregame, closing_fair_prob=None -> not covered
    f1["closing_fair_prob"] = 0.60
    f1["fair_prob"] = 0.50
    f2 = _daily_fill(0.0, realized_pnl=-1.0)  # no closing prob at all -> not covered
    s = eba._bucket_summary([f1, f2])
    assert s["clv_implied_n"] == 1
    assert s["clv_implied_pnl"] is not None


def test_bucket_summary_clv_implied_pnl_is_none_with_zero_coverage():
    f = _daily_fill(0.0, realized_pnl=1.0)  # closing_fair_prob=None, source='pregame', no snaps
    s = eba._bucket_summary([f])
    assert s["clv_implied_n"] == 0
    assert s["clv_implied_pnl"] is None


def test_daily_series_tracks_cumulative_clv_implied_pnl(monkeypatch):
    import datetime as _dt
    day = _dt.datetime(2026, 9, 20, 12, 0).timestamp()
    f = _daily_fill(day, realized_pnl=1.0)
    f["closing_fair_prob"] = 0.60  # fair_prob=0.55 (default), ask=0.40, fee=0 (not set -> .get default 0.0)
    rows = eba._daily_series([f])
    assert rows[0]["clv_implied_n"] == 1
    assert rows[0]["clv_implied_pnl"] == pytest.approx((0.60 - 0.40) * 10.0 / 0.40)
    assert rows[0]["cumulative_clv_implied_pnl"] == pytest.approx(rows[0]["clv_implied_pnl"])
