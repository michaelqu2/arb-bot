"""Polymarket-side maker paper test (bot/pm_maker.py)."""
from types import SimpleNamespace

import pytest

from bot import arb_scanner, config, pm_maker

FEE = arb_scanner.compute_mlb_fees


def _side(ask, size=50):
    return SimpleNamespace(ask=ask, ask_size=size)


def _live(k_sd=0.50, k_sf=0.50, p_sd=0.46, p_sf=0.55, flags=(), key="mlb|2026-10-12|SD@SF"):
    m = SimpleNamespace(game_key=key, flags=list(flags),
                        kalshi=SimpleNamespace(sides={"SD": _side(k_sd), "SF": _side(k_sf)}),
                        polymarket=SimpleNamespace(sides={"SD": _side(p_sd), "SF": _side(p_sf)}))
    live = SimpleNamespace(matched=m)
    live.exec_map = {"kalshi": {"SD": ("K-SD", "yes"), "SF": ("K-SF", "yes")},
                     "pm": {"SD": ("P", "long"), "SF": ("P", "short")}}
    return live


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    for k, v in dict(MIN_ARB_EDGE=0.03, PM_MAKER_MAX_GAP_CENTS=2, PM_MAKER_KALSHI_SLIPPAGE_CENTS=0,
                     PM_MAKER_MAX_HEDGE_LOSS_CENTS=1, PM_MAKER_QUIET_S=5, PM_MAKER_LATENCY_S=0.3,
                     MAKER_ORDER_TTL_S=30, MAKER_REQUOTE_MIN_S=3).items():
        monkeypatch.setattr(config, k, v)


def _bid_vs(k_ask):
    for c in range(98, 0, -1):
        b = c / 100
        if 1 - b - k_ask - FEE(k_ask, b) > 0.03:
            return b


def test_quote_locks_the_edge_and_rests_just_below_the_polymarket_ask():
    live = _live()
    qs = {q[0]: q for q in pm_maker.best_pm_quote(live, FEE)}
    # bid on PM SD hedged by Kalshi SF @0.45
    b = _bid_vs(0.50)
    assert "SD" in qs and qs["SD"][2] == b and qs["SD"][1] == "SF"
    assert b < 0.46 and 0.46 - b <= 0.02 + 1e-9
    assert "SF" not in qs                       # its locking bid is far below 0.55


def test_no_quote_when_the_locking_bid_is_far_below_the_ask():
    live = _live(k_sf=0.56)           # bid would need to be way under PM SD's 0.47
    assert not any(q[0] == "SD" for q in pm_maker.best_pm_quote(live, FEE))


def test_rules_flags_block_but_staleness_and_disagreement_do_not():
    assert pm_maker.best_pm_quote(_live(flags=["DISAGREEMENT x", "STALE QUOTE: polymarket_us:SD"]), FEE)
    assert not pm_maker.best_pm_quote(_live(flags=["Kalshi rules text drifted"]), FEE)


def _set(live, venue, name, ask):
    (live.matched.kalshi if venue == "k" else live.matched.polymarket).sides[name].ask = ask


def test_fill_then_kalshi_still_there_is_hedged():
    pm, live = pm_maker.PMMakerPaper(None, variants=("none",)), _live()
    pm.on_tick(live, FEE, 100.0)
    bid = pm.state[("none", live.matched.game_key)]["order"]["bid"]
    _set(live, "p", "SD", bid)                    # a seller hits our bid
    pm.on_tick(live, FEE, 100.5)
    pm.on_tick(live, FEE, 100.9)
    r = pm.records[-1]
    assert r["outcome"] == "hedged" and r["pnl"] > 0


def test_fill_then_kalshi_runs_away_is_adverse():
    pm, live = pm_maker.PMMakerPaper(None, variants=("none",)), _live()
    pm.on_tick(live, FEE, 100.0)
    bid = pm.state[("none", live.matched.game_key)]["order"]["bid"]
    _set(live, "p", "SD", bid - 0.05)
    pm.on_tick(live, FEE, 100.5)
    _set(live, "k", "SF", 0.62)                   # hedge got much dearer
    pm.on_tick(live, FEE, 100.9)
    r = pm.records[-1]
    assert r["outcome"] == "adverse" and r["pnl"] < 0


def test_quiet_variant_waits_for_a_still_book():
    pm, live = pm_maker.PMMakerPaper(None), _live()
    pm.on_tick(live, FEE, 100.0)
    assert pm.stats["none"]["quotes"] == 1 and pm.stats["quiet"]["quotes"] == 0
    pm.on_tick(live, FEE, 106.0)
    assert pm.stats["quiet"]["quotes"] == 1
