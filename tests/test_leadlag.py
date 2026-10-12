"""Lead-lag paper test (bot/leadlag.py)."""
from types import SimpleNamespace

import pytest

from bot import arb_scanner, config, leadlag

FEE = arb_scanner.compute_mlb_fees


def _side(ask, size=50, ref="x"):
    return SimpleNamespace(ask=ask, ask_size=size, ref=ref)


def _live(k_sd=0.50, k_sf=0.52, p_sd=0.50, p_sf=0.52, flags=()):
    m = SimpleNamespace(game_key="mlb|2026-10-11|SD@SF", flags=list(flags),
                        kalshi=SimpleNamespace(sides={"SD": _side(k_sd, ref="K-SD"),
                                                      "SF": _side(k_sf, ref="K-SF")}),
                        polymarket=SimpleNamespace(sides={"SD": _side(p_sd, ref="P"),
                                                          "SF": _side(p_sf, ref="P")}))
    live = SimpleNamespace(matched=m)
    live.exec_map = {"kalshi": {"SD": ("K-SD", "yes"), "SF": ("K-SF", "yes")},
                     "pm": {"SD": ("P", "long"), "SF": ("P", "short")}}
    return live


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    for k, v in dict(MIN_ARB_EDGE=0.03, ARB_MAX_SLIPPAGE_CENTS=0, LEADLAG_MOVE_CENTS=2,
                     LEADLAG_CONFIRM_S=1.0, LEADLAG_MAX_AGE_S=3.0, LEADLAG_LATENCY_S=0.3,
                     LEADLAG_CONTRACTS=1, LEADLAG_COOLDOWN_S=10, MAX_TRADE_SIZE_DOLLARS=10).items():
        monkeypatch.setattr(config, k, v)


def _k(live, name, ask):
    live.matched.kalshi.sides[name].ask = ask


def _p(live, name, ask):
    live.matched.polymarket.sides[name].ask = ask


def _setup_move():
    """Kalshi SD drops 0.50 -> 0.40 at t=100 (news for SF), PM still old."""
    ll, live = leadlag.LeadLagPaper(None), _live()
    ll.on_tick(live, FEE, 90.0)
    _k(live, "SD", 0.40)
    ll.on_tick(live, FEE, 100.0)
    return ll, live


def test_no_signal_until_the_kalshi_move_has_held():
    ll, live = _setup_move()
    ll.on_tick(live, FEE, 100.5)
    assert ll.stats["signals"] == 0
    ll.on_tick(live, FEE, 101.2)        # held 1.2s, PM untouched: Kalshi SD 0.40 + PM SF 0.52
    assert ll.stats["signals"] == 1


def test_a_flicker_that_reverts_never_signals():
    ll, live = _setup_move()
    _k(live, "SD", 0.50)
    ll.on_tick(live, FEE, 100.4)
    ll.on_tick(live, FEE, 101.5)
    assert ll.stats["signals"] == 0


def test_no_signal_once_polymarket_has_already_moved():
    ll, live = _setup_move()
    _p(live, "SF", 0.60)
    ll.on_tick(live, FEE, 100.6)
    ll.on_tick(live, FEE, 101.2)
    assert ll.stats["signals"] == 0


def test_both_filled_when_prices_hold():
    ll, live = _setup_move()
    ll.on_tick(live, FEE, 101.2)
    ll.on_tick(live, FEE, 102.0)        # past both landings
    r = ll.records[-1]
    assert r["outcome"] == "both_filled" and r["pnl"] > 0


def test_pm_missed_when_polymarket_catches_up_before_landing():
    ll, live = _setup_move()
    ll.on_tick(live, FEE, 101.2)
    _p(live, "SF", 0.60)
    ll.on_tick(live, FEE, 101.4)        # before the PM order lands at 101.5
    ll.on_tick(live, FEE, 102.0)
    assert ll.records[-1]["outcome"] == "pm_missed" and ll.records[-1]["pnl"] == 0


def test_kalshi_missed_leaves_an_estimated_loss():
    ll, live = _setup_move()
    ll.on_tick(live, FEE, 101.2)
    ll.on_tick(live, FEE, 101.55)       # PM landed at 0.52
    _k(live, "SD", 0.47)                # Kalshi bounces before its order lands at 101.8
    ll.on_tick(live, FEE, 101.6)
    ll.on_tick(live, FEE, 102.0)
    r = ll.records[-1]
    assert r["outcome"] == "kalshi_missed" and r["pnl"] < 0


def test_rules_flags_block_but_disagreement_does_not():
    ll, live = _setup_move()
    live.matched.flags = ["DISAGREEMENT: venues 10c apart"]
    ll.on_tick(live, FEE, 101.2)
    assert ll.stats["signals"] == 1
    ll2, live2 = _setup_move()
    live2.matched.flags = ["resolution rules drifted"]
    ll2.on_tick(live2, FEE, 101.2)
    assert ll2.stats["signals"] == 0


def test_cooldown_limits_one_signal_per_game():
    ll, live = _setup_move()
    ll.on_tick(live, FEE, 101.2)
    ll.on_tick(live, FEE, 102.0)
    ll.on_tick(live, FEE, 102.5)
    assert ll.stats["signals"] == 1
