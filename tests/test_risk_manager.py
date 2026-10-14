"""
Tests for bot/risk_manager.py — no coverage existed for this at all
before 2026-09-16, despite it being the one hard gate every executor
(arb and +EV) must pass before sending a real order. Written alongside
building real order placement, not after.
"""

import pytest

from bot import config
from bot.risk_manager import RiskManager


@pytest.fixture(autouse=True)
def _fixed_limits(monkeypatch):
    monkeypatch.setattr(config, "MAX_TRADE_SIZE_DOLLARS", 100.0)
    monkeypatch.setattr(config, "MAX_DAILY_LOSS_DOLLARS", 50.0)
    monkeypatch.setattr(config, "MAX_CONCURRENT_POSITIONS", 2)


def _rm(monkeypatch=None):
    return RiskManager()


# --- can_trade limits ----------------------------------------------------

def test_trade_within_limits_is_allowed():
    rm = _rm()
    allowed, _ = rm.can_trade(50.0)
    assert allowed is True


def test_trade_size_over_max_is_blocked():
    rm = _rm()
    allowed, reason = rm.can_trade(150.0)
    assert allowed is False
    assert "MAX_TRADE_SIZE_DOLLARS" in reason


def test_daily_loss_at_cap_blocks_further_trades(monkeypatch):
    rm = _rm()
    monkeypatch.setattr("bot.db.log_snapshot", lambda *a, **k: None)
    # record_fill_result itself raises SystemExit the instant the cap is
    # hit (via kill()) - can_trade's own daily-loss branch is only ever
    # reachable if kill_switch_active somehow got set WITHOUT going
    # through record_fill_result (kill_switch is checked first anyway).
    with pytest.raises(SystemExit):
        rm.record_fill_result(-50.0, position_closed=True)
    assert rm.kill_switch_active is True
    allowed, reason = rm.can_trade(10.0)
    assert allowed is False
    assert "kill switch" in reason


def test_concurrent_position_cap_blocks_a_third_position():
    rm = _rm()
    rm.record_fill_result(0.0, position_closed=False)
    rm.record_fill_result(0.0, position_closed=False)
    assert rm.open_position_count == 2
    allowed, reason = rm.can_trade(10.0)
    assert allowed is False
    assert "MAX_CONCURRENT_POSITIONS" in reason


def test_closing_a_position_frees_up_a_concurrent_slot():
    rm = _rm()
    rm.record_fill_result(0.0, position_closed=False)
    rm.record_fill_result(0.0, position_closed=False)
    rm.record_fill_result(5.0, position_closed=True)
    assert rm.open_position_count == 1
    allowed, _ = rm.can_trade(10.0)
    assert allowed is True


def test_open_position_count_never_goes_negative():
    rm = _rm()
    rm.record_fill_result(0.0, position_closed=True)  # close with nothing open
    assert rm.open_position_count == 0


# --- kill switch -----------------------------------------------------------

def test_kill_switch_raises_and_blocks_everything_after(monkeypatch):
    rm = _rm()
    monkeypatch.setattr("bot.db.log_snapshot", lambda *a, **k: None)
    with pytest.raises(SystemExit):
        rm.kill("manual test")
    assert rm.kill_switch_active is True
    allowed, reason = rm.can_trade(1.0)
    assert allowed is False
    assert "kill switch" in reason


def test_record_fill_result_triggers_kill_when_loss_cap_crossed(monkeypatch):
    rm = _rm()
    monkeypatch.setattr("bot.db.log_snapshot", lambda *a, **k: None)
    with pytest.raises(SystemExit):
        rm.record_fill_result(-60.0, position_closed=True)  # past the $50 cap
    assert rm.kill_switch_active is True


def test_record_fill_result_does_not_kill_below_the_cap():
    rm = _rm()
    rm.record_fill_result(-10.0, position_closed=True)
    assert rm.kill_switch_active is False


# --- has_executed / mark_executed dedup ------------------------------------
#
# Real gap found 2026-09-16 building order placement: without this, a
# persistent multi-cycle opportunity (already documented elsewhere in
# this project as the common case, not the exception) would get executed
# again on every single poll cycle instead of once.

def test_unexecuted_key_reports_false():
    rm = _rm()
    assert rm.has_executed("nflgame|2026-09-20|bears-panthers") is False


def test_mark_executed_makes_has_executed_true():
    rm = _rm()
    key = "nflgame|2026-09-20|bears-panthers"
    rm.mark_executed(key)
    assert rm.has_executed(key) is True


def test_dedup_is_scoped_per_key_not_global():
    rm = _rm()
    rm.mark_executed("game-a")
    assert rm.has_executed("game-a") is True
    assert rm.has_executed("game-b") is False


def test_marking_the_same_key_twice_is_a_harmless_noop():
    rm = _rm()
    key = "game-a"
    rm.mark_executed(key)
    rm.mark_executed(key)
    assert rm.has_executed(key) is True


# --- constructor overrides, added 2026-09-16 --------------------------
#
# Real need: bot/ev_main.py's +EV strategy is unhedged risk and gets its
# own, smaller caps (config.EV_TRADE_SIZE_DOLLARS/_MAX_DAILY_LOSS_DOLLARS/
# _MAX_CONCURRENT_POSITIONS) instead of arb's - a RiskManager instance
# must be able to run under DIFFERENT caps than the global config
# constants without a second config module or subclass.

def test_no_args_defaults_to_the_global_config_values():
    # unchanged behavior for every existing caller (bot/main.py, tests
    # above) that constructs RiskManager() with no arguments.
    rm = RiskManager()
    allowed, reason = rm.can_trade(100.0)  # exactly config.MAX_TRADE_SIZE_DOLLARS
    assert allowed is True
    allowed, reason = rm.can_trade(100.01)
    assert allowed is False
    assert "MAX_TRADE_SIZE_DOLLARS" in reason


def test_override_trade_size_is_independent_of_global_config():
    rm = RiskManager(max_trade_size_dollars=5.0)
    allowed, _ = rm.can_trade(5.0)
    assert allowed is True
    allowed, reason = rm.can_trade(5.01)
    assert allowed is False
    assert "MAX_TRADE_SIZE_DOLLARS" in reason
    # the global config value (100.0, from the fixture) must NOT have
    # leaked into this instance's own smaller cap
    assert rm.max_trade_size_dollars == 5.0


def test_override_daily_loss_cap_is_independent_of_global_config(monkeypatch):
    monkeypatch.setattr("bot.db.log_snapshot", lambda *a, **k: None)
    rm = RiskManager(max_daily_loss_dollars=10.0)
    with pytest.raises(SystemExit):
        rm.record_fill_result(-10.0, position_closed=True)
    assert rm.kill_switch_active is True


def test_override_concurrent_positions_is_independent_of_global_config():
    rm = RiskManager(max_concurrent_positions=1)
    rm.record_fill_result(0.0, position_closed=False)
    allowed, reason = rm.can_trade(1.0)
    assert allowed is False
    assert "MAX_CONCURRENT_POSITIONS" in reason


def test_two_instances_with_different_overrides_do_not_share_state():
    # arb's RiskManager and +EV's RiskManager run as separate instances in
    # separate processes in production, but even within one process/test
    # they must never share caps or daily-loss/position-count state.
    arb_rm = RiskManager(max_trade_size_dollars=25.0)
    ev_rm = RiskManager(max_trade_size_dollars=5.0)
    ev_rm.record_fill_result(-5.0, position_closed=True)
    assert arb_rm.daily_loss == 0.0
    assert arb_rm.max_trade_size_dollars == 25.0
    assert ev_rm.max_trade_size_dollars == 5.0


def test_daily_loss_survives_a_restart(tmp_path):
    path = str(tmp_path / "risk.json")
    rm = RiskManager(max_daily_loss_dollars=30, state_path=path)
    rm.record_pnl(-6.2)
    rm2 = RiskManager(max_daily_loss_dollars=30, state_path=path)
    assert abs(rm2.daily_loss + 6.2) < 1e-9


def test_a_restart_after_the_cap_still_refuses_trades(tmp_path, monkeypatch):
    from bot import risk_manager as rmod
    monkeypatch.setattr(rmod.db, "log_snapshot", lambda *a, **k: None)
    path = str(tmp_path / "risk.json")
    rm = RiskManager(max_daily_loss_dollars=1, state_path=path)
    try:
        rm.record_pnl(-1.5)
    except SystemExit:
        pass
    ok, why = RiskManager(max_daily_loss_dollars=1, state_path=path).can_trade(0.5)
    assert not ok and "daily loss" in why


def test_yesterdays_loss_is_not_carried_over(tmp_path):
    import json
    path = tmp_path / "risk.json"
    path.write_text(json.dumps({"day_start": 0, "daily_loss": -20}))
    assert RiskManager(state_path=str(path)).daily_loss == 0.0
