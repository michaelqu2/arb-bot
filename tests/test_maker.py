"""
Tests for bot/maker.py (maker mode, 2026-10-11). All network calls are
faked; the worker pool runs submitted work immediately so every decision is
deterministic. The cases that matter most for real money: the quote never
crosses the ask, a fill is hedged with EXACTLY the filled count, a moved/
short/unknown Polymarket hedge sells back (or stops) correctly, and a
kill-switch trip in the worker surfaces on the event loop.
"""

from types import SimpleNamespace

import pytest

from bot import arb_scanner, config, executor, maker
from bot.risk_manager import RiskManager

FEE = arb_scanner.compute_mlb_fees


class _NowPool:
    def submit(self, fn, *a, **k):
        fn(*a, **k)


def _side(ask, size=50, ref="x"):
    return SimpleNamespace(ask=ask, ask_size=size, ref=ref)


def _live(k_away=0.42, k_home=0.62, p_away=0.62, p_home=0.53, flags=(), key="mlb|2026-10-11|SD@SF"):
    matched = SimpleNamespace(
        game_key=key, flags=list(flags),
        kalshi=SimpleNamespace(sides={"SD": _side(k_away, ref="K-SD"), "SF": _side(k_home, ref="K-SF")}),
        polymarket=SimpleNamespace(sides={"SD": _side(p_away, ref="P-1"), "SF": _side(p_home, ref="P-1")}))
    live = SimpleNamespace(matched=matched)
    live.exec_map = {"kalshi": {"SD": ("K-SD", "yes"), "SF": ("K-SF", "yes")},
                     "pm": {"SD": ("P-1", "long"), "SF": ("P-1", "short")}}
    return live


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(config, "MIN_ARB_EDGE", 0.03)
    monkeypatch.setattr(config, "ARB_MAX_SLIPPAGE_CENTS", 0)
    monkeypatch.setattr(config, "MAKER_MAX_GAP_CENTS", 2)
    monkeypatch.setattr(config, "MAKER_CONTRACTS", 5)
    monkeypatch.setattr(config, "MAKER_MAX_ACTIVE", 2)
    monkeypatch.setattr(config, "MAKER_ORDER_TTL_S", 30)
    monkeypatch.setattr(config, "MAKER_REQUOTE_MIN_S", 3)
    monkeypatch.setattr(config, "MAKER_MAX_HEDGE_LOSS_CENTS", 1)
    monkeypatch.setattr(config, "MAX_TRADE_SIZE_DOLLARS", 10.0)
    monkeypatch.setattr(config, "MAKER_GUARD", "none")   # guard has its own tests below
    monkeypatch.setattr(config, "MAKER_QUIET_S", 5)
    monkeypatch.setattr(config, "MAKER_PAPER_LATENCY_S", 0.3)
    monkeypatch.setattr(maker.db, "has_arb_fill_attempt", lambda k: False)
    monkeypatch.setattr(maker.db, "record_arb_fill_attempt", lambda *a, **k: 7)
    monkeypatch.setattr(executor.db, "resolve_arb_fill_attempt", lambda *a, **k: None)
    monkeypatch.setattr(executor.db, "log_naked_position", lambda *a, **k: 11)


def _bid_for(p_ask):
    for c in range(98, 0, -1):
        k = c / 100
        if 1 - k - p_ask - FEE(k, p_ask) > 0.03:
            return k


# ---------------- best_quote ----------------

def test_quote_is_the_highest_bid_that_still_locks_the_edge_and_rests_below_the_ask():
    live = _live()                      # SF on PM @0.53 -> SD bid on Kalshi
    q = maker.best_quote(live, FEE, now=0)
    assert q.kalshi_name == "SD" and q.poly_name == "SF" and q.poly_side == "short"
    assert q.price == _bid_for(0.53) == 0.41
    assert q.price < live.matched.kalshi.sides["SD"].ask      # resting, never crossing
    assert 1 - q.price - 0.53 - FEE(q.price, 0.53) > 0.03


def test_no_quote_when_the_bid_would_cross_the_ask():
    # PM SF @0.40 -> locking SD bid ~0.54 >= the 0.42 ask: a direct arb,
    # which is the IOC path's job - the maker must not post a crossing bid.
    assert maker.best_quote(_live(p_home=0.40), FEE, now=0) is None


def test_no_quote_when_the_ask_is_more_than_the_max_gap_above_the_bid():
    assert maker.best_quote(_live(k_away=0.60, k_home=0.70, p_away=0.70), FEE, now=0) is None


@pytest.mark.parametrize("flag,blocks", [
    ("DISAGREEMENT SD ask 8c apart", False),
    ("STALE QUOTE: kalshi:SD no real trade in 9s", False),
    ("THIN BOOK: kalshi:SD filling 10 contracts", False),
    ("kalshi: SD: no ask quoted", False),
    ("STALE QUOTE: polymarket_us:SF no real trade in 9s", True),
    ("polymarket_us: SF: no live ask quoted", True),
    ("Polymarket US game resolution terms changed from the reviewed template", True),
])
def test_only_polymarket_side_and_rules_flags_block_quoting(flag, blocks):
    q = maker.best_quote(_live(flags=[flag]), FEE, now=0)
    assert (q is None) is blocks


def test_quote_count_is_capped_by_polymarket_size():
    live = _live()
    live.matched.polymarket.sides["SF"].ask_size = 2
    assert maker.best_quote(live, FEE, now=0).count == 2


# ---------------- on_tick: place / cancel ----------------

def _manager(monkeypatch, rm=None, fill_count=0.0):
    placed, canceled = [], []
    def place(ticker, side, price, size, *, count=None, resting_until=None,
              client_order_id_prefix="", reduce_only=False):
        placed.append(dict(ticker=ticker, side=side, price=price, count=count,
                           resting_until=resting_until, prefix=client_order_id_prefix))
        return {"order_id": f"o{len(placed)}", "fill_count": fill_count}
    monkeypatch.setattr(executor, "_place_kalshi_order", place)
    monkeypatch.setattr(executor, "_cancel_kalshi_order",
                        lambda oid, t: canceled.append(oid) or 999.0)   # removed all
    m = maker.MakerManager(rm or RiskManager(), pool=_NowPool(), clock=lambda: 1000.0)
    return m, placed, canceled


def test_tick_places_one_resting_order_with_expiry_and_tag(monkeypatch):
    m, placed, _ = _manager(monkeypatch)
    m.on_tick(_live(), FEE, now=100.0)
    m.on_tick(_live(), FEE, now=101.0)          # same quote: no second order
    assert len(placed) == 1
    assert placed[0]["resting_until"] == 1000 + 30 + 5 and placed[0]["prefix"] == "mk-"
    assert m.has_order("mlb|2026-10-11|SD@SF")


def test_tick_cancels_when_the_desired_price_changes(monkeypatch):
    m, placed, canceled = _manager(monkeypatch)
    m.on_tick(_live(), FEE, now=100.0)
    m.on_tick(_live(p_home=0.55), FEE, now=101.0)   # PM moved -> lower bid wanted
    assert canceled == ["o1"]
    assert not m.has_order("mlb|2026-10-11|SD@SF")


def test_tick_cancels_after_ttl(monkeypatch):
    m, _, canceled = _manager(monkeypatch)
    m.on_tick(_live(), FEE, now=100.0)
    m.on_tick(_live(), FEE, now=131.0)
    assert canceled == ["o1"]


def test_tick_respects_requote_spacing_and_active_cap(monkeypatch):
    m, placed, _ = _manager(monkeypatch)
    m.on_tick(_live(), FEE, now=100.0)
    m.on_tick(_live(p_home=0.55), FEE, now=101.0)    # cancels
    m.on_tick(_live(p_home=0.55), FEE, now=102.0)    # within MAKER_REQUOTE_MIN_S
    assert len(placed) == 1
    monkeypatch.setattr(config, "MAKER_MAX_ACTIVE", 1)
    m.on_tick(_live(key="mlb|g2"), FEE, now=110.0)
    m.on_tick(_live(key="mlb|g3"), FEE, now=110.0)
    assert len(placed) == 2


def test_no_quote_on_a_game_the_ioc_path_already_attempted(monkeypatch):
    m, placed, _ = _manager(monkeypatch)
    monkeypatch.setattr(maker.db, "has_arb_fill_attempt", lambda k: True)
    m.on_tick(_live(), FEE, now=100.0)
    assert placed == [] and not m.has_order("mlb|2026-10-11|SD@SF")


def test_positions_plus_resting_orders_never_exceed_the_position_cap(monkeypatch):
    rm = RiskManager(max_concurrent_positions=1)
    rm.open_position_count = 1
    m, placed, _ = _manager(monkeypatch, rm=rm)
    m.on_tick(_live(), FEE, now=100.0)
    assert placed == []


# ---------------- fills -> hedge ----------------

def _hedge_fakes(monkeypatch, pm_result):
    pm_calls, unwinds = [], []
    monkeypatch.setattr(executor, "_place_polymarket_order",
                        lambda slug, side, price, size, count=None:
                        pm_calls.append(dict(slug=slug, side=side, price=price, count=count))
                        or pm_result(count, price))
    monkeypatch.setattr(executor, "_resolve_via_unwind", lambda row, **k: unwinds.append(k))
    return pm_calls, unwinds


def test_fill_is_hedged_with_exactly_the_filled_count(monkeypatch):
    rm = RiskManager()
    m, _, canceled = _manager(monkeypatch, rm=rm)
    pm_calls, unwinds = _hedge_fakes(monkeypatch, lambda c, p: {"status": "filled",
                                                               "fill_count": float(c), "fill_price": p})
    live = _live()
    m.on_tick(live, FEE, now=100.0)
    m.on_fill({"order_id": "o1", "client_order_id": "mk-abc", "count_fp": "3.00"})
    assert [(c["side"], c["count"]) for c in pm_calls] == [("short", 3)]
    assert canceled == ["o1"]                 # remainder pulled after the first fill
    assert unwinds == [] and rm.has_executed(live.matched.game_key)
    m.on_tick(live, FEE, now=200.0)            # one game, one fill: never re-quoted
    assert m.has_order(live.matched.game_key)


def test_fill_without_a_client_tag_is_still_hedged(monkeypatch):
    m, _, _ = _manager(monkeypatch)
    pm_calls, _ = _hedge_fakes(monkeypatch, lambda c, p: {"status": "filled",
                                                          "fill_count": float(c), "fill_price": p})
    m.on_tick(_live(), FEE, now=100.0)
    m.on_fill({"order_id": "o1", "count_fp": "2.00"})
    assert pm_calls and pm_calls[0]["count"] == 2


def test_someone_elses_tagged_fill_is_ignored(monkeypatch):
    m, _, _ = _manager(monkeypatch)
    pm_calls, _ = _hedge_fakes(monkeypatch, lambda c, p: pytest.fail("must not hedge"))
    m.on_tick(_live(), FEE, now=100.0)
    m.on_fill({"order_id": "zzz", "client_order_id": "11e7-ioc", "count_fp": "2.00"})
    assert pm_calls == []


def test_polymarket_moved_too_far_sells_kalshi_back(monkeypatch):
    m, _, _ = _manager(monkeypatch)
    pm_calls, unwinds = _hedge_fakes(monkeypatch, lambda c, p: pytest.fail("must not hedge"))
    live = _live()
    m.on_tick(live, FEE, now=100.0)
    live.matched.polymarket.sides["SF"].ask = 0.70        # hedge would now lose a lot
    m.on_fill({"order_id": "o1", "client_order_id": "mk-a", "count_fp": "4.00"})
    assert pm_calls == [] and unwinds[0]["held_count"] == 4 and unwinds[0]["held_side"] == "yes"


def test_short_polymarket_hedge_sells_back_only_the_excess(monkeypatch):
    m, _, _ = _manager(monkeypatch)
    pm_calls, unwinds = _hedge_fakes(monkeypatch, lambda c, p: {"status": "partially_filled",
                                                               "fill_count": 1.0, "fill_price": p})
    m.on_tick(_live(), FEE, now=100.0)
    m.on_fill({"order_id": "o1", "client_order_id": "mk-a", "count_fp": "4.00"})
    assert unwinds[0]["held_count"] == 3


def test_unknown_polymarket_hedge_stops_without_selling_back(monkeypatch):
    rm = RiskManager()
    m, _, _ = _manager(monkeypatch, rm=rm)
    pm_calls, unwinds = _hedge_fakes(monkeypatch, lambda c, p: {"status": "unknown", "fill_count": None})
    m.on_tick(_live(), FEE, now=100.0)
    m.on_fill({"order_id": "o1", "client_order_id": "mk-a", "count_fp": "4.00"})
    assert unwinds == [] and rm.open_position_count == 1


def test_fill_that_beats_the_create_response_is_hedged_once(monkeypatch):
    m, _, _ = _manager(monkeypatch)
    pm_calls, _ = _hedge_fakes(monkeypatch, lambda c, p: {"status": "filled",
                                                          "fill_count": float(c), "fill_price": p})
    m.on_fill({"order_id": "o1", "client_order_id": "mk-a", "count_fp": "2.00"})   # parked
    m.on_tick(_live(), FEE, now=100.0)                                            # place -> o1
    assert [c["count"] for c in pm_calls] == [2]


def test_immediate_fill_in_the_create_response_is_hedged(monkeypatch):
    m, _, _ = _manager(monkeypatch, fill_count=5.0)
    pm_calls, _ = _hedge_fakes(monkeypatch, lambda c, p: {"status": "filled",
                                                          "fill_count": float(c), "fill_price": p})
    m.on_tick(_live(), FEE, now=100.0)
    m.on_fill({"order_id": "o1", "client_order_id": "mk-a", "count_fp": "5.00"})  # same fill, echoed
    assert [c["count"] for c in pm_calls] == [5]       # not hedged twice


def test_kill_switch_in_the_worker_surfaces_on_the_next_tick(monkeypatch):
    rm = RiskManager()
    m, _, _ = _manager(monkeypatch, rm=rm)
    _hedge_fakes(monkeypatch, lambda c, p: {"status": "filled", "fill_count": float(c), "fill_price": p})
    monkeypatch.setattr(rm, "record_pnl",
                        lambda *a, **k: (_ for _ in ()).throw(SystemExit("KILL SWITCH")))
    m.on_tick(_live(), FEE, now=100.0)
    m.on_fill({"order_id": "o1", "client_order_id": "mk-a", "count_fp": "1.00"})
    with pytest.raises(SystemExit):
        m.on_tick(_live(key="mlb|other"), FEE, now=101.0)


def test_cancel_leftovers_only_touches_maker_orders(monkeypatch):
    monkeypatch.setattr(executor, "_list_resting_kalshi_orders", lambda: [
        {"order_id": "a", "ticker": "T1", "client_order_id": "mk-1"},
        {"order_id": "b", "ticker": "T2", "client_order_id": "manual-order"},
        {"order_id": "c", "ticker": "T3", "client_order_id": None}])
    canceled = []
    monkeypatch.setattr(executor, "_cancel_kalshi_order", lambda oid, t: canceled.append(oid))
    assert maker.MakerManager(RiskManager(), pool=_NowPool()).cancel_leftovers() == 1
    assert canceled == ["a"]


# ---------------- order wire format ----------------

class _Resp:
    status_code = 201
    def raise_for_status(self): pass
    def json(self): return {"order_id": "o", "fill_count": "0.00"}


def test_resting_order_wire_format(monkeypatch):
    sent = {}
    monkeypatch.setattr(executor.kalshi_auth, "auth_headers", lambda *a, **k: {})
    monkeypatch.setattr(executor.requests, "post",
                        lambda url, json=None, headers=None, timeout=None: sent.update(json) or _Resp())
    executor._place_kalshi_order("T", "yes", 0.40, 2.0, count=5, resting_until=2000,
                                 client_order_id_prefix="mk-")
    assert sent["time_in_force"] == "good_till_canceled"
    assert sent["expiration_time"] == 2000 and sent["cancel_order_on_pause"] is True
    assert sent["client_order_id"].startswith("mk-") and sent["count"] == "5.00"


def test_default_order_is_still_immediate_or_cancel(monkeypatch):
    sent = {}
    monkeypatch.setattr(executor.kalshi_auth, "auth_headers", lambda *a, **k: {})
    monkeypatch.setattr(executor.requests, "post",
                        lambda url, json=None, headers=None, timeout=None: sent.update(json) or _Resp())
    executor._place_kalshi_order("T", "yes", 0.40, 2.0, count=5)
    assert sent["time_in_force"] == "immediate_or_cancel" and "expiration_time" not in sent


def test_resting_reduce_only_is_refused():
    with pytest.raises(ValueError):
        executor._place_kalshi_order("T", "no", 0.40, 2.0, count=1, reduce_only=True, resting_until=2000)


# ---------------- live_detector integration ----------------

def test_ioc_path_skips_a_game_the_maker_owns(monkeypatch):
    import bot.live_detector as ld
    calls = []
    monkeypatch.setattr(ld, "_attempt_real_execution", lambda *a, **k: calls.append(1))
    fake = SimpleNamespace(has_order=lambda gk: True)
    monkeypatch.setattr(ld, "_MAKER", fake)
    from tests.test_live_detector import _matched
    g = ld.LiveGame(_matched())
    g.matched.flags = []
    ld._maybe_execute(g, {}, object(), 100.0)
    assert calls == []


def test_maker_hooks_are_a_no_op_when_maker_mode_is_off(monkeypatch):
    import bot.live_detector as ld
    monkeypatch.setattr(ld, "_MAKER", None)
    from tests.test_live_detector import _matched
    import io
    g = ld.LiveGame(_matched())
    g.recompute(io.StringIO(), threshold=0.03, now=1.0, risk_manager=object())   # no crash


# --- a cancel that fails or removes nothing must keep the game locked ----

def test_failed_cancel_keeps_the_game_locked_until_the_kalshi_expiry_passes(monkeypatch):
    m, placed, _ = _manager(monkeypatch)
    monkeypatch.setattr(executor, "_cancel_kalshi_order",
                        lambda oid, t: (_ for _ in ()).throw(ConnectionError("down")))
    m.on_tick(_live(), FEE, now=100.0)
    m.on_tick(_live(p_home=0.55), FEE, now=101.0)     # wants a cancel -> fails
    m.on_tick(_live(), FEE, now=110.0)                # must NOT place a second order
    assert len(placed) == 1 and m.has_order("mlb|2026-10-11|SD@SF")
    m.on_tick(_live(), FEE, now=100.0 + 30 + 16)      # past TTL+5 Kalshi expiry window
    assert not m.has_order("mlb|2026-10-11|SD@SF")


def test_cancel_that_removed_nothing_keeps_the_game_locked(monkeypatch):
    m, placed, _ = _manager(monkeypatch)
    monkeypatch.setattr(executor, "_cancel_kalshi_order", lambda oid, t: 0.0)   # already filled?
    m.on_tick(_live(), FEE, now=100.0)
    m.on_tick(_live(p_home=0.55), FEE, now=101.0)
    m.on_tick(_live(), FEE, now=110.0)
    assert len(placed) == 1 and m.has_order("mlb|2026-10-11|SD@SF")


# --- backstop for a fill the feed missed ---------------------------------

def test_reconcile_hedges_a_fill_the_feed_never_reported(monkeypatch):
    m, _, _ = _manager(monkeypatch)
    pm_calls, _ = _hedge_fakes(monkeypatch, lambda c, p: {"status": "filled",
                                                          "fill_count": float(c), "fill_price": p})
    m.on_tick(_live(), FEE, now=1000.0)
    monkeypatch.setattr(executor, "_get_kalshi_order",
                        lambda oid: {"order_id": oid, "fill_count_fp": "3.00"})
    assert m.reconcile() == 1
    assert [c["count"] for c in pm_calls] == [3]
    assert m.reconcile() == 0                     # already handled: no double hedge
    assert len(pm_calls) == 1


def test_reconcile_ignores_orders_with_no_new_fill_and_unreadable_records(monkeypatch):
    m, _, _ = _manager(monkeypatch)
    pm_calls, _ = _hedge_fakes(monkeypatch, lambda c, p: pytest.fail("must not hedge"))
    m.on_tick(_live(), FEE, now=1000.0)
    monkeypatch.setattr(executor, "_get_kalshi_order", lambda oid: None)   # lagging 404
    assert m.reconcile() == 0
    monkeypatch.setattr(executor, "_get_kalshi_order",
                        lambda oid: {"order_id": oid, "fill_count_fp": "0.00"})
    assert m.reconcile() == 0 and pm_calls == []


# ---------------- adverse-move guard (2026-10-11) ----------------

def _set(live, venue, name, ask):
    rec = live.matched.kalshi if venue == "k" else live.matched.polymarket
    rec.sides[name].ask = ask


def test_guard_blocks_until_the_book_has_been_watched_long_enough():
    live, tr = _live(), maker.MoveTracker()
    tr.observe(live, 100.0)
    assert maker.best_quote(live, FEE, now=102, guard=tr.guard("both_quiet", live, 102, 5)) is None
    tr.observe(live, 106.0)
    assert maker.best_quote(live, FEE, now=106, guard=tr.guard("both_quiet", live, 106, 5)) is not None


def test_guard_blocks_right_after_kalshi_ask_drops_on_our_side():
    live, tr = _live(k_away=0.45), maker.MoveTracker()
    tr.observe(live, 100.0)
    _set(live, "k", "SD", 0.42)          # Kalshi SD ask just dropped toward our bid
    tr.observe(live, 108.0)
    g = tr.guard("kalshi_quiet", live, 110.0, 5)
    assert maker.best_quote(live, FEE, now=110, guard=g) is None
    assert maker.best_quote(live, FEE, now=110, guard=None) is not None   # unguarded would quote
    g = tr.guard("kalshi_quiet", live, 114.0, 5)                          # quiet again 6s later
    assert maker.best_quote(live, FEE, now=114, guard=g) is not None


def test_a_rising_kalshi_ask_does_not_block():
    live, tr = _live(k_away=0.40), maker.MoveTracker()
    tr.observe(live, 100.0)
    _set(live, "k", "SD", 0.42)
    tr.observe(live, 109.0)
    assert maker.best_quote(live, FEE, now=110, guard=tr.guard("kalshi_quiet", live, 110, 5))


def test_both_quiet_also_blocks_when_the_polymarket_hedge_just_got_dearer():
    live, tr = _live(p_home=0.51), maker.MoveTracker()
    tr.observe(live, 100.0)
    _set(live, "p", "SF", 0.53)          # hedge side rising on Polymarket
    tr.observe(live, 108.0)
    assert maker.best_quote(live, FEE, now=110, guard=tr.guard("kalshi_quiet", live, 110, 5))
    assert maker.best_quote(live, FEE, now=110, guard=tr.guard("both_quiet", live, 110, 5)) is None


def test_guard_fails_closed_on_a_missing_price_in_the_window():
    live, tr = _live(), maker.MoveTracker()
    _set(live, "k", "SD", None)
    tr.observe(live, 100.0)
    _set(live, "k", "SD", 0.42)
    tr.observe(live, 103.0)
    assert maker.best_quote(live, FEE, now=104, guard=tr.guard("kalshi_quiet", live, 104, 5)) is None


def test_real_manager_applies_the_configured_guard(monkeypatch):
    m, placed, _ = _manager(monkeypatch)
    monkeypatch.setattr(config, "MAKER_GUARD", "both_quiet")
    live = _live()
    m.on_tick(live, FEE, now=100.0)      # first sight: not watched long enough
    assert not placed
    m.on_tick(live, FEE, now=106.0)
    assert placed


# ---------------- paper maker ----------------

def _paper():
    return maker.PaperMaker(None, variants=("none", "both_quiet"))


def test_paper_fill_then_hedge_available_is_hedged_with_positive_pnl():
    pm, live = _paper(), _live()
    pm.on_tick(live, FEE, 100.0)                  # "none" quotes at once
    bid = pm.state[("none", live.matched.game_key)]["order"]["q"].price
    _set(live, "k", "SD", bid)
    pm.on_tick(live, FEE, 100.1)                  # before the order has landed: no fill
    assert pm.stats["none"]["fills"] == 0
    pm.on_tick(live, FEE, 100.5)                  # landed, ask at our bid -> fill
    assert pm.stats["none"]["fills"] == 1
    pm.on_tick(live, FEE, 100.9)                  # 0.3s later, hedge still at 0.53
    r = pm.records[-1]
    assert r["outcome"] == "hedged" and r["pnl"] > 0


def test_paper_adverse_when_polymarket_moves_before_the_hedge():
    pm, live = _paper(), _live()
    pm.on_tick(live, FEE, 100.0)
    bid = pm.state[("none", live.matched.game_key)]["order"]["q"].price
    _set(live, "k", "SD", bid - 0.03)             # Kalshi gaps through us
    pm.on_tick(live, FEE, 100.5)
    _set(live, "p", "SF", 0.62)                   # Polymarket follows
    pm.on_tick(live, FEE, 100.9)
    r = [x for x in pm.records if x["variant"] == "none"][-1]
    assert r["outcome"] == "adverse" and r["pnl"] < 0


def test_paper_guard_variant_skips_the_move_the_unguarded_one_gets_hit_by():
    pm, live = _paper(), _live(k_away=0.46)
    for t in (100.0, 106.0):                      # watched, quiet, but no quote yet (gap > 2c)
        pm.on_tick(live, FEE, t)
    _set(live, "k", "SD", 0.42)                   # Kalshi drops into quoting range
    pm.on_tick(live, FEE, 107.0)
    assert pm.stats["none"]["quotes"] == 1
    assert pm.stats["both_quiet"]["quotes"] == 0  # guard: Kalshi just dropped


def test_paper_cancel_stays_fillable_for_the_latency():
    pm, live = _paper(), _live()
    pm.on_tick(live, FEE, 100.0)
    _set(live, "p", "SF", 0.60)                   # quote no longer wanted -> cancel in flight
    pm.on_tick(live, FEE, 101.0)
    _set(live, "k", "SD", 0.30)                   # hit before the cancel lands
    pm.on_tick(live, FEE, 101.2)
    assert pm.stats["none"]["fills"] == 1
