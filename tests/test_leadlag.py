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


# ---------------- real execution (all order functions faked) ----------------

from bot import executor
from bot.risk_manager import RiskManager

SIG = {"gk": "mlb|2026-10-11|SD@SF", "kn": "SD", "pn": "SF", "k_ref": "K-SD", "k_kind": "yes",
       "p_ref": "P", "p_kind": "short", "k_lim": 0.40, "p_lim": 0.52, "k_ask": 0.40, "p_ask": 0.52}


@pytest.fixture
def fake(monkeypatch):
    calls = {"order": [], "unwind": [], "naked": 0}
    monkeypatch.setattr(executor.db, "record_arb_fill_attempt", lambda *a, **k: 1)
    monkeypatch.setattr(executor.db, "resolve_arb_fill_attempt", lambda *a, **k: None)
    monkeypatch.setattr(executor, "_record_naked_position",
                        lambda *a, **k: calls.__setitem__("naked", calls["naked"] + 1) or 9)
    monkeypatch.setattr(executor, "_resolve_via_unwind",
                        lambda row, **k: calls["unwind"].append((row, k["platform"], k["held_count"])))
    calls["pm"] = {"status": "filled", "fill_count": 1.0, "fill_price": 0.52}
    calls["k"] = {"status": "filled", "fill_count": 1.0, "fill_price": 0.40}

    def pm(slug, side, price, size, count=None):
        calls["order"].append(("pm", slug, side, price, count))
        r = calls["pm"]
        if isinstance(r, Exception):
            raise r
        return r

    def k(ticker, side, price, size, *, count=None, **kw):
        calls["order"].append(("k", ticker, side, price, count))
        return calls["k"]
    monkeypatch.setattr(executor, "_place_polymarket_order", pm)
    monkeypatch.setattr(executor, "_place_kalshi_order", k)
    return calls


def test_live_sends_both_legs_one_contract_and_books_the_pair(fake):
    rm = RiskManager()
    r = executor.execute_leadlag(SIG, rm, FEE)
    assert sorted(o[0] for o in fake["order"]) == ["k", "pm"]
    assert all(o[4] == 1 for o in fake["order"])
    assert r["status"] == "complete" and r["pnl"] > 0
    assert rm.open_position_count == 0


def test_live_neither_filled_is_no_exposure(fake):
    fake["pm"] = {"status": "unfilled", "fill_count": 0.0}
    fake["k"] = {"status": "unfilled", "fill_count": 0.0}
    rm = RiskManager()
    assert executor.execute_leadlag(SIG, rm, FEE)["status"] == "both_missed"
    assert rm.open_position_count == 0 and not fake["unwind"]


def test_live_only_polymarket_filled_sells_it_back(fake):
    fake["k"] = {"status": "unfilled", "fill_count": 0.0}
    rm = RiskManager()
    r = executor.execute_leadlag(SIG, rm, FEE)
    assert r["status"] == "kalshi_missed"
    assert fake["unwind"] == [(9, "polymarket_us", 1)]
    assert rm.open_position_count == 1          # until the (faked) unwind confirms


def test_live_only_kalshi_filled_sells_it_back(fake):
    fake["pm"] = {"status": "unfilled", "fill_count": 0.0}
    r = executor.execute_leadlag(SIG, RiskManager(), FEE)
    assert r["status"] == "pm_missed"
    assert fake["unwind"] == [(9, "kalshi", 1)]


@pytest.mark.parametrize("pm_result", [RuntimeError("timeout"), {"status": "unknown"}])
def test_live_unknown_polymarket_state_alerts_both_and_sells_nothing(fake, pm_result):
    fake["pm"] = pm_result
    r = executor.execute_leadlag(SIG, RiskManager(), FEE)
    assert r["status"] == "leg_unknown"
    assert fake["naked"] == 2 and not fake["unwind"]     # PM unknown + the known Kalshi fill


class _NowPool:
    def submit(self, fn, *a, **k):
        fn(*a, **k)


def test_go_live_respects_flag_cap_and_ioc_lock(monkeypatch, fake):
    monkeypatch.setattr(config, "LEADLAG_LIVE", True)
    monkeypatch.setattr(config, "LEADLAG_MAX_LIVE_PER_GAME", 2)
    locked = {"v": False}
    monkeypatch.setattr(leadlag.db, "has_arb_fill_attempt", lambda gk: locked["v"])
    ll = leadlag.LeadLagPaper(None, risk_manager=RiskManager(), pool=_NowPool())
    for _ in range(3):
        ll._go_live(dict(SIG), FEE)
    assert len(ll.live_results) == 2                 # per-game cap
    ll2 = leadlag.LeadLagPaper(None, risk_manager=RiskManager(), pool=_NowPool())
    locked["v"] = True
    ll2._go_live(dict(SIG), FEE)
    assert ll2.live_results == []                    # IOC path already traded the game


def test_signal_does_not_trade_when_live_flag_off(monkeypatch, fake):
    monkeypatch.setattr(config, "LEADLAG_LIVE", False)
    ll = leadlag.LeadLagPaper(None, risk_manager=RiskManager(), pool=_NowPool())
    live = _live()
    ll.on_tick(live, FEE, 90.0)
    _k(live, "SD", 0.40)
    ll.on_tick(live, FEE, 100.0)
    ll.on_tick(live, FEE, 101.2)
    assert ll.stats["signals"] == 1 and fake["order"] == []


def test_cap_zero_means_unlimited_and_games_trade_in_parallel(monkeypatch, fake):
    monkeypatch.setattr(config, "LEADLAG_LIVE", True)
    monkeypatch.setattr(config, "LEADLAG_MAX_LIVE_PER_GAME", 0)
    monkeypatch.setattr(config, "LEADLAG_MAX_PARALLEL", 4)
    monkeypatch.setattr(leadlag.db, "has_arb_fill_attempt", lambda gk: False)
    ll = leadlag.LeadLagPaper(None, risk_manager=RiskManager(), pool=_NowPool())
    for _ in range(5):
        ll._go_live(dict(SIG), FEE)
    assert len(ll.live_results) == 5


def test_same_game_never_has_two_real_trades_in_flight(monkeypatch, fake):
    monkeypatch.setattr(config, "LEADLAG_LIVE", True)
    monkeypatch.setattr(config, "LEADLAG_MAX_LIVE_PER_GAME", 0)
    monkeypatch.setattr(leadlag.db, "has_arb_fill_attempt", lambda gk: False)

    class _HeldPool:
        def __init__(self): self.jobs = []
        def submit(self, fn): self.jobs.append(fn)
    pool = _HeldPool()
    ll = leadlag.LeadLagPaper(None, risk_manager=RiskManager(), pool=pool)
    ll._go_live(dict(SIG), FEE)
    ll._go_live(dict(SIG), FEE)                      # first still in flight
    other = dict(SIG, gk="mlb|2026-10-11|LAD@MIL")
    ll._go_live(other, FEE)
    assert len(pool.jobs) == 2
    for j in pool.jobs:
        j()
    ll._go_live(dict(SIG), FEE)
    assert len(pool.jobs) == 3


def test_live_kalshi_no_leg_is_booked_at_its_limit_not_the_yes_price(fake):
    # live 2026-10-12: a NO bought for 0.73 is reported as a YES sell @ 0.27
    fake["pm"] = {"status": "unfilled", "fill_count": 0.0}
    fake["k"] = {"status": "filled", "fill_count": 1.0, "fill_price": 0.27}
    entries = []
    executor_unwind = executor._resolve_via_unwind
    import bot.executor as ex
    ex_unwind = lambda row, **k: entries.append(k["entry_price"])
    sig = dict(SIG, k_kind="no", k_lim=0.75)
    import pytest as _p
    mp = _p.MonkeyPatch()
    mp.setattr(ex, "_resolve_via_unwind", ex_unwind)
    try:
        r = ex.execute_leadlag(sig, RiskManager(), FEE)
    finally:
        mp.undo()
    assert r["status"] == "pm_missed" and entries == [0.75]
