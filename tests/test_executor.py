"""
Tests for bot/executor.py's real order-placement functions
(_place_kalshi_order / _place_polymarket_order) — written 2026-09-16
after finding no test coverage existed for them yet, despite being
real-money-adjacent code. Network/SDK calls are fully mocked; nothing
here ever makes a real HTTP request or touches real credentials, the
same "never test against production" discipline these functions'
own docstrings describe for manual verification.
"""

from dataclasses import dataclass, field

import pytest

from bot import executor
from bot.risk_manager import RiskManager


class _FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")


@pytest.fixture(autouse=True)
def _fake_kalshi_auth(monkeypatch):
    monkeypatch.setattr(
        executor.kalshi_auth, "auth_headers",
        lambda method, path: {"KALSHI-ACCESS-KEY": "test"})


@pytest.fixture(autouse=True)
def _stub_arb_fills_db(monkeypatch):
    """
    Added 2026-09-22 alongside the cross-process arb_fills dedup table
    (see bot/db.py's SCHEMA comment) - execute_matched_opportunity() now
    calls db.has_arb_fill_attempt()/record_arb_fill_attempt()/
    resolve_arb_fill_attempt() on EVERY call (not just leg-failure paths
    like naked_positions), so unlike _stub_naked_position_db (opt-in, per
    test) this needs to be autouse - every existing test in this file
    would otherwise hit the real, currently-live config.DB_PATH. Default
    behavior: no prior attempt exists (has_arb_fill_attempt=False),
    recording one always "succeeds" (never loses the cross-process race
    in a test), matching this file's existing behavior before this table
    existed. A test specifically exercising the dedup/race behavior
    overrides these with its own monkeypatch.setattr AFTER this fixture
    runs.
    """
    monkeypatch.setattr(executor.db, "has_arb_fill_attempt", lambda game_key: False)
    monkeypatch.setattr(executor.db, "record_arb_fill_attempt", lambda *a, **k: 1)
    monkeypatch.setattr(executor.db, "resolve_arb_fill_attempt", lambda *a, **k: None)
    # clean-miss retry policy (2026-10-10) - never touch the live DB
    monkeypatch.setattr(executor.db, "arb_miss_stats", lambda game_key: (0, None))
    monkeypatch.setattr(executor.db, "release_arb_fill_after_miss", lambda row_id: None)


# --------------------------------------------------------------------------
# _place_kalshi_order
# --------------------------------------------------------------------------

def test_kalshi_order_validates_side():
    with pytest.raises(ValueError):
        executor._place_kalshi_order("TICK", "long", 0.5, 10.0)


def test_kalshi_order_validates_price_range():
    with pytest.raises(ValueError):
        executor._place_kalshi_order("TICK", "yes", 1.5, 10.0)
    with pytest.raises(ValueError):
        executor._place_kalshi_order("TICK", "yes", 0.0, 10.0)


def test_kalshi_yes_side_maps_to_bid_at_the_same_price(monkeypatch):
    captured = {}

    def fake_post(url, json, headers, timeout):
        captured["url"] = url
        captured["json"] = json
        return _FakeResponse(200, {"order_id": "o1", "fill_count": "10.00",
                                   "average_fill_price": "0.4500"})

    monkeypatch.setattr(executor.requests, "post", fake_post)
    result = executor._place_kalshi_order("KXNFLGAME-ABC", "yes", 0.45, 4.5)

    assert captured["json"]["ticker"] == "KXNFLGAME-ABC"
    assert captured["json"]["side"] == "bid"
    assert captured["json"]["price"] == "0.4500"
    assert "portfolio/events/orders" in captured["url"]
    assert result["status"] == "filled"


def test_kalshi_no_side_maps_to_ask_at_inverted_price(monkeypatch):
    captured = {}

    def fake_post(url, json, headers, timeout):
        captured["json"] = json
        return _FakeResponse(200, {"order_id": "o1", "fill_count": "1.00",
                                   "average_fill_price": "0.5500"})

    monkeypatch.setattr(executor.requests, "post", fake_post)
    # buying NO at 0.45 -> sell YES at 0.55
    executor._place_kalshi_order("KXNFLGAME-ABC", "no", 0.45, 0.45)

    assert captured["json"]["side"] == "ask"
    assert captured["json"]["price"] == "0.5500"


def test_kalshi_count_computed_from_size_over_price(monkeypatch):
    captured = {}

    def fake_post(url, json, headers, timeout):
        captured["json"] = json
        return _FakeResponse(200, {"order_id": "o1", "fill_count": "0.00"})

    monkeypatch.setattr(executor.requests, "post", fake_post)
    executor._place_kalshi_order("TICK", "yes", 0.50, 25.0)
    assert captured["json"]["count"] == "50.00"  # 25 / 0.50 = 50 contracts


def test_kalshi_zero_fill_count_is_unfilled(monkeypatch):
    monkeypatch.setattr(
        executor.requests, "post",
        lambda *a, **k: _FakeResponse(200, {"order_id": "o1", "fill_count": "0"}))
    result = executor._place_kalshi_order("TICK", "yes", 0.5, 10.0)
    assert result["status"] == "unfilled"


def test_kalshi_http_error_propagates_not_silently_swallowed(monkeypatch):
    monkeypatch.setattr(
        executor.requests, "post",
        lambda *a, **k: _FakeResponse(400, {"error": "bad request"}))
    with pytest.raises(Exception):
        executor._place_kalshi_order("TICK", "yes", 0.5, 10.0)


# --------------------------------------------------------------------------
# _place_polymarket_order
# --------------------------------------------------------------------------

@dataclass
class _FakePolyClient:
    create_calls: list
    response: dict
    closed: bool = False
    order_record: object = None   # dict, Exception, or None (-> unreachable)

    def close(self):
        self.closed = True


class _FakeOrdersResource:
    def __init__(self, client):
        self._client = client

    def create(self, params):
        self._client.create_calls.append(params)
        return self._client.response

    def retrieve(self, order_id):
        rec = self._client.order_record
        if rec is None or isinstance(rec, Exception):
            raise rec or RuntimeError("unreachable")
        return {"order": rec}


def _install_fake_polymarket(monkeypatch, response, order_record=None):
    monkeypatch.setattr(executor.time, "sleep", lambda s: None)
    fake = _FakePolyClient(create_calls=[], response=response, order_record=order_record)
    fake.orders = _FakeOrdersResource(fake)

    class _FakePolymarketUSCls:
        def __init__(self, key_id, secret_key):
            self.key_id = key_id
            self.secret_key = secret_key

        def __getattr__(self, name):
            return getattr(fake, name)

    monkeypatch.setattr("polymarket_us.PolymarketUS", _FakePolymarketUSCls)
    monkeypatch.setattr(executor.config, "POLYMARKET_US_KEY_ID", "kid")
    monkeypatch.setattr(executor.config, "POLYMARKET_US_SECRET_KEY", "skey")
    return fake


def test_polymarket_order_validates_side():
    with pytest.raises(ValueError):
        executor._place_polymarket_order("slug", "yes", 0.5, 10.0)


def test_polymarket_missing_credentials_raises(monkeypatch):
    monkeypatch.setattr(executor.config, "POLYMARKET_US_KEY_ID", "")
    monkeypatch.setattr(executor.config, "POLYMARKET_US_SECRET_KEY", "")
    with pytest.raises(RuntimeError):
        executor._place_polymarket_order("slug", "long", 0.5, 10.0)


def test_polymarket_long_side_maps_to_buy_long_intent(monkeypatch):
    fake = _install_fake_polymarket(monkeypatch, {"id": "o1", "executions": []})
    executor._place_polymarket_order("slug-1", "long", 0.40, 4.0)
    assert fake.create_calls[0]["intent"] == "ORDER_INTENT_BUY_LONG"
    assert fake.create_calls[0]["marketSlug"] == "slug-1"
    assert fake.create_calls[0]["price"]["value"] == "0.4000"


def test_polymarket_short_side_maps_to_buy_short_intent(monkeypatch):
    fake = _install_fake_polymarket(monkeypatch, {"id": "o1", "executions": []})
    executor._place_polymarket_order("slug-1", "short", 0.40, 4.0)
    assert fake.create_calls[0]["intent"] == "ORDER_INTENT_BUY_SHORT"


def test_polymarket_empty_executions_but_order_filled_is_read_as_filled(monkeypatch):
    # REAL case, 2026-10-11: create() returned "executions": [] for an order
    # orders.retrieve() showed FILLED (cumQuantity 1, leavesQuantity 0).
    _install_fake_polymarket(
        monkeypatch, {"id": "o1", "executions": []},
        order_record={"id": "o1", "state": "ORDER_STATE_FILLED", "cumQuantity": 1,
                      "leavesQuantity": 0, "avgPx": {"value": "0.9650"},
                      "intent": "ORDER_INTENT_BUY_SHORT"})
    result = executor._place_polymarket_order("slug-1", "short", 0.035, 0.035, count=1)
    assert result["status"] == "filled" and result["fill_count"] == 1
    assert result["fill_price"] == 0.035   # avgPx is the LONG price for a short buy


def test_polymarket_canceled_order_is_unfilled(monkeypatch):
    _install_fake_polymarket(
        monkeypatch, {"id": "o1", "executions": []},
        order_record={"id": "o1", "state": "ORDER_STATE_CANCELED", "cumQuantity": 0,
                      "leavesQuantity": 0, "intent": "ORDER_INTENT_BUY_LONG"})
    result = executor._place_polymarket_order("slug-1", "long", 0.40, 4.0)
    assert result["status"] == "unfilled" and result["fill_count"] == 0


def test_polymarket_unconfirmable_order_is_unknown_not_unfilled(monkeypatch):
    _install_fake_polymarket(monkeypatch, {"id": "o1", "executions": []},
                             order_record=RuntimeError("timeout"))
    result = executor._place_polymarket_order("slug-1", "long", 0.40, 4.0)
    assert result["status"] == "unknown" and result["fill_count"] is None


def test_polymarket_short_execution_prices_are_converted():
    resp = {"id": "o1", "executions": [{"lastShares": "2", "lastPx": {"value": "0.96"}}]}
    r = executor._parse_polymarket_fill(resp, 2, "ORDER_INTENT_BUY_SHORT")
    assert r["fill_price"] == 0.04


def test_unknown_polymarket_state_after_kalshi_fill_stops_without_selling_back(monkeypatch):
    _stub_recheck(monkeypatch)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(executor.config, "ARB_MAX_SLIPPAGE_CENTS", 0)
    monkeypatch.setattr(executor, "_place_kalshi_order",
                        lambda *a, count=None, **k: {"status": "filled", "fill_price": 0.40,
                                                     "fill_count": float(count)})
    monkeypatch.setattr(executor, "_place_polymarket_order",
                        lambda *a, **k: {"status": "unknown", "fill_count": None})
    calls = _stub_naked_position_db(monkeypatch)
    monkeypatch.setattr(executor, "_resolve_via_unwind",
                        lambda *a, **k: pytest.fail("must NOT sell Kalshi back on unknown"))
    rm = RiskManager()
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(), rm, 10.0)
    assert rm.open_position_count == 1 and len(calls) == 1


def test_polymarket_send_exception_is_unknown_not_a_sell_back(monkeypatch):
    _stub_recheck(monkeypatch)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(executor, "_place_kalshi_order",
                        lambda *a, count=None, **k: {"status": "filled", "fill_price": 0.40,
                                                     "fill_count": float(count)})
    monkeypatch.setattr(executor, "_place_polymarket_order",
                        lambda *a, **k: (_ for _ in ()).throw(TimeoutError("timed out")))
    _stub_naked_position_db(monkeypatch)
    monkeypatch.setattr(executor, "_resolve_via_unwind",
                        lambda *a, **k: pytest.fail("must NOT sell Kalshi back on unknown"))
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(), RiskManager(), 10.0)


def test_polymarket_fill_price_is_volume_weighted_across_executions(monkeypatch):
    # two partial executions at different prices - the reported fill price
    # must be the size-weighted average, not just the last one.
    executions = [
        {"type": "EXECUTION_TYPE_PARTIAL_FILL", "lastShares": "5",
         "lastPx": {"value": "0.40", "currency": "USD"}},
        {"type": "EXECUTION_TYPE_FILL", "lastShares": "5",
         "lastPx": {"value": "0.50", "currency": "USD"}},
    ]
    _install_fake_polymarket(monkeypatch, {"id": "o1", "executions": executions})
    result = executor._place_polymarket_order("slug-1", "long", 0.45, 4.5)
    assert result["status"] == "filled"
    assert result["fill_price"] == pytest.approx(0.45)  # (5*0.40 + 5*0.50) / 10


def test_polymarket_quantity_computed_from_size_over_price(monkeypatch):
    fake = _install_fake_polymarket(monkeypatch, {"id": "o1", "executions": []})
    executor._place_polymarket_order("slug-1", "long", 0.25, 10.0)
    assert fake.create_calls[0]["quantity"] == 40  # 10 / 0.25


# --------------------------------------------------------------------------
# execute_matched_opportunity — the orchestration logic wrapping the two
# _place_*_order functions above. Two things here have NO other coverage
# and matter more than the HTTP-shape tests above: the per-game_key dedup
# gate (real gap found 2026-09-16 - see RiskManager.executed_game_keys),
# and the try/except around each leg send (a network exception on leg 2
# must not skip the naked-position LEG FAILURE warning by crashing past
# it - see execute_matched_opportunity's own inline comment).
# --------------------------------------------------------------------------

@dataclass
class _FakePolymarketGame:
    away: str = "SD"
    home: str = "SF"


@dataclass
class _FakeMatchedGame:
    game_key: str = "mlb|2026-09-20|SD@SF"
    flags: list = field(default_factory=list)
    polymarket: object = field(default_factory=_FakePolymarketGame)


def _opportunity(leg_1_price=0.40, leg_2_price=0.40, away_team="SD", home_team="SF"):
    return {
        "leg_1": f"kalshi:{away_team}", "leg_1_ref": "K-TICK",
        "leg_1_price": leg_1_price,
        "leg_2": f"polymarket_us:{home_team}", "leg_2_ref": "P-SLUG",
        "leg_2_price": leg_2_price,
        "direction": f"kalshi:{away_team}+pmus:{home_team}",
    }


def _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40):
    """Stubs Step 1's recheck to return fixed fresh asks, bypassing real
    network calls - the same seam test_ev_executor.py uses for its own
    recheck stub."""
    monkeypatch.setattr(
        executor.kalshi_client, "get_market",
        lambda ref: {"yes_ask": kalshi_ask})
    monkeypatch.setattr(
        executor, "_polymarket_us_ask",
        lambda ref, want_away: poly_ask)


def test_flagged_match_is_never_executed(monkeypatch):
    monkeypatch.setattr(executor, "_place_kalshi_order",
                        lambda *a, **k: pytest.fail("must not be called"))
    m = _FakeMatchedGame(flags=["DISAGREEMENT"])
    result = executor.execute_matched_opportunity(m, _opportunity(), RiskManager(), 10.0)
    assert result is None


def test_already_executed_game_key_is_skipped_before_any_recheck(monkeypatch):
    monkeypatch.setattr(
        executor.kalshi_client, "get_market",
        lambda ref: pytest.fail("must not even attempt a recheck"))
    m = _FakeMatchedGame()
    rm = RiskManager()
    rm.mark_executed(m.game_key)
    result = executor.execute_matched_opportunity(m, _opportunity(), rm, 10.0)
    assert result is None


def test_db_says_already_attempted_is_skipped_before_any_recheck(monkeypatch):
    """Cross-process dedup, added 2026-09-22 alongside wiring
    bot/live_detector.py to real execution - the DURABLE db check must
    refuse a game the OTHER process already attempted, even though THIS
    process's own in-memory RiskManager has never seen it before."""
    monkeypatch.setattr(
        executor.kalshi_client, "get_market",
        lambda ref: pytest.fail("must not even attempt a recheck"))
    monkeypatch.setattr(executor.db, "has_arb_fill_attempt", lambda game_key: True)
    m = _FakeMatchedGame()
    rm = RiskManager()
    result = executor.execute_matched_opportunity(m, _opportunity(), rm, 10.0)
    assert result is None
    # also syncs this process's own in-memory cache, so a LATER call in
    # the same process short-circuits without a second DB round trip
    assert rm.has_executed(m.game_key) is True


def test_losing_the_cross_process_race_at_record_time_aborts_before_sending(monkeypatch):
    """The ATOMIC guard (record_arb_fill_attempt returning None, e.g. from
    a real sqlite3.IntegrityError elsewhere) must abort before either leg
    is sent, even though the earlier has_arb_fill_attempt() pre-check
    said it was clear - this is exactly the narrow race window that
    pre-check alone can't close."""
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.db, "record_arb_fill_attempt", lambda *a, **k: None)
    monkeypatch.setattr(executor, "_place_kalshi_order",
                        lambda *a, **k: pytest.fail("must not send after losing the race"))
    m = _FakeMatchedGame()
    result = executor.execute_matched_opportunity(m, _opportunity(), RiskManager(), 10.0)
    assert result is None


def test_source_defaults_to_main_and_is_forwarded_to_record_arb_fill_attempt(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    captured = {}
    monkeypatch.setattr(
        executor.db, "record_arb_fill_attempt",
        lambda game_key, source, *a, **k: captured.update(source=source) or 1)
    monkeypatch.setattr(executor.config, "DRY_RUN", True)
    m = _FakeMatchedGame()
    executor.execute_matched_opportunity(m, _opportunity(), RiskManager(), 10.0)
    assert captured["source"] == "main"


def test_source_live_detector_is_forwarded_to_record_arb_fill_attempt(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    captured = {}
    monkeypatch.setattr(
        executor.db, "record_arb_fill_attempt",
        lambda game_key, source, *a, **k: captured.update(source=source) or 1)
    monkeypatch.setattr(executor.config, "DRY_RUN", True)
    m = _FakeMatchedGame()
    executor.execute_matched_opportunity(
        m, _opportunity(), RiskManager(), 10.0, source="live_detector")
    assert captured["source"] == "live_detector"


def test_both_legs_filled_resolves_arb_fill_attempt_as_complete_with_pnl(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.config, "DRY_RUN", True)
    resolved = {}
    monkeypatch.setattr(
        executor.db, "resolve_arb_fill_attempt",
        lambda row_id, status, realized_pnl=None: resolved.update(
            row_id=row_id, status=status, realized_pnl=realized_pnl))
    m = _FakeMatchedGame()
    executor.execute_matched_opportunity(m, _opportunity(), RiskManager(), 10.0)
    assert resolved["status"] == "complete"
    assert resolved["row_id"] == 1  # the autouse stub's fixed fake row id
    assert resolved["realized_pnl"] is not None


def test_leg_failure_resolves_arb_fill_attempt_as_naked(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(executor, "_place_kalshi_order",
                        lambda *a, **k: {"status": "filled", "fill_price": 0.40})
    monkeypatch.setattr(executor, "_place_polymarket_order",
                        lambda *a, **k: {"status": "unfilled", "fill_price": None})
    _stub_naked_position_db(monkeypatch)
    monkeypatch.setattr(executor, "_attempt_unwind", lambda *a, **k: None)
    resolved = {}
    monkeypatch.setattr(
        executor.db, "resolve_arb_fill_attempt",
        lambda row_id, status, realized_pnl=None: resolved.update(status=status))
    m = _FakeMatchedGame()
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(m, _opportunity(), RiskManager(), 10.0)
    assert resolved["status"] == "naked_kalshi"


def test_risk_manager_block_prevents_execution(monkeypatch):
    m = _FakeMatchedGame()
    result = executor.execute_matched_opportunity(
        m, _opportunity(), RiskManager(), executor.config.MAX_TRADE_SIZE_DOLLARS + 1)
    assert result is None


def test_recheck_fetch_failure_returns_none(monkeypatch):
    monkeypatch.setattr(
        executor.kalshi_client, "get_market",
        lambda ref: (_ for _ in ()).throw(RuntimeError("network down")))
    m = _FakeMatchedGame()
    result = executor.execute_matched_opportunity(m, _opportunity(), RiskManager(), 10.0)
    assert result is None


def test_no_live_ask_on_recheck_skips(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=None)
    m = _FakeMatchedGame()
    result = executor.execute_matched_opportunity(m, _opportunity(), RiskManager(), 10.0)
    assert result is None


def test_edge_gone_on_recheck_skips(monkeypatch):
    # fresh asks now combine to ~1.00 - no edge left, even before fees
    _stub_recheck(monkeypatch, kalshi_ask=0.55, poly_ask=0.50)
    m = _FakeMatchedGame()
    result = executor.execute_matched_opportunity(
        m, _opportunity(leg_1_price=0.40, leg_2_price=0.40), RiskManager(), 10.0)
    assert result is None


def test_dry_run_both_legs_fill_marks_executed_and_returns_complete(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.config, "DRY_RUN", True)
    m = _FakeMatchedGame()
    rm = RiskManager()
    result = executor.execute_matched_opportunity(m, _opportunity(), rm, 10.0)
    assert result["status"] == "complete"
    assert rm.has_executed(m.game_key) is True


def _stub_naked_position_db(monkeypatch):
    """Every leg-failure test below hits _record_naked_position(), which
    (as of 2026-09-16) writes a real row via db.log_naked_position() —
    stub it so these tests never touch the real, currently-live
    config.DB_PATH (data/arb_bot.db, actively written by a running
    bot.main process outside this test run). Returns the list of calls
    made, so a test can assert on what would have been recorded."""
    calls = []
    monkeypatch.setattr(
        executor.db, "log_naked_position",
        lambda *a, **k: calls.append((a, k)) or 1)
    return calls


def test_live_leg_1_filled_leg_2_unfilled_raises_leg_failure(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(executor, "_place_kalshi_order",
                        lambda *a, **k: {"status": "filled", "fill_price": 0.40})
    monkeypatch.setattr(executor, "_place_polymarket_order",
                        lambda *a, **k: {"status": "unfilled", "fill_price": None})
    calls = _stub_naked_position_db(monkeypatch)
    m = _FakeMatchedGame()
    rm = RiskManager()
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(m, _opportunity(), rm, 10.0)
    assert rm.open_position_count == 1  # a real naked position must be recorded
    assert rm.has_executed(m.game_key) is True  # never auto-retried next cycle
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == m.game_key
    assert args[1] == "kalshi" and args[2] == "K-TICK" and args[3] == "yes"
    assert args[4] == 0.40  # the real fill price, not just the pre-send ask
    assert args[6] == "polymarket_us" and args[7] == "P-SLUG"


def test_kalshi_unfilled_never_sends_polymarket(monkeypatch):
    """2026-10-10 leg-in flow: Polymarket is only ever sent AFTER a real
    Kalshi fill, for exactly that many contracts - so a Kalshi miss can no
    longer leave a naked Polymarket position (the old blind two-leg send
    could)."""
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(executor, "_place_kalshi_order",
                        lambda *a, **k: {"status": "unfilled", "fill_price": None,
                                         "fill_count": 0.0})
    monkeypatch.setattr(executor, "_place_polymarket_order",
                        lambda *a, **k: pytest.fail("must not send polymarket"))
    calls = _stub_naked_position_db(monkeypatch)
    rm = RiskManager()
    assert executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(), rm, 10.0) is None
    assert rm.open_position_count == 0
    assert calls == []

def test_live_neither_leg_filled_returns_none_without_raising(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(executor, "_place_kalshi_order",
                        lambda *a, **k: {"status": "unfilled", "fill_price": None})
    monkeypatch.setattr(executor, "_place_polymarket_order",
                        lambda *a, **k: {"status": "unfilled", "fill_price": None})
    m = _FakeMatchedGame()
    result = executor.execute_matched_opportunity(m, _opportunity(), RiskManager(), 10.0)
    assert result is None


def test_exception_sending_kalshi_leg_is_unknown_state_and_never_sends_polymarket(monkeypatch):
    """A raised Kalshi send (e.g. a timeout AFTER Kalshi processed it) means
    the position's state is UNKNOWN: alert + LegFailure, count it as open,
    and never send the Polymarket leg on top of an unknown Kalshi state."""
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(
        executor, "_place_kalshi_order",
        lambda *a, **k: (_ for _ in ()).throw(TimeoutError("kalshi timed out")))
    monkeypatch.setattr(executor, "_place_polymarket_order",
                        lambda *a, **k: pytest.fail("must not send polymarket"))
    calls = _stub_naked_position_db(monkeypatch)
    rm = RiskManager()
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(), rm, 10.0)
    assert rm.open_position_count == 1
    assert len(calls) == 1

def test_exception_sending_polymarket_leg_after_kalshi_fills_still_raises_leg_failure(monkeypatch):
    """The scenario that matters most: leg 1 is REALLY filled (real money
    at risk), leg 2's send blows up instead of returning cleanly - this
    MUST still surface as LegFailure (the naked-position alert), not a
    raw, unrelated exception that skips Step 3 entirely."""
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(executor, "_place_kalshi_order",
                        lambda *a, **k: {"status": "filled", "fill_price": 0.40})
    monkeypatch.setattr(
        executor, "_place_polymarket_order",
        lambda *a, **k: (_ for _ in ()).throw(ConnectionError("polymarket unreachable")))
    calls = _stub_naked_position_db(monkeypatch)
    m = _FakeMatchedGame()
    rm = RiskManager()
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(m, _opportunity(), rm, 10.0)
    assert rm.open_position_count == 1
    assert len(calls) == 1  # the naked position still gets recorded


# --------------------------------------------------------------------------
# _record_naked_position — the alert-only design Michael chose 2026-09-16
# over automated unwind logic. The one thing that matters beyond the DB
# write itself: a DB failure (disk full, locked file, whatever) must never
# suppress the LegFailure raise above it - losing the DB row would only
# lose visibility, but swallowing the raise would lose the halt itself.
# --------------------------------------------------------------------------

def test_record_naked_position_db_failure_does_not_raise(monkeypatch):
    monkeypatch.setattr(
        executor.db, "log_naked_position",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
    executor._record_naked_position(
        "mlb|2026-09-20|SD@SF", filled_platform="kalshi", filled_ref="K-TICK",
        filled_side="yes", filled_price=0.40, size_per_leg=5.0,
        other_platform="polymarket_us", other_ref="P-SLUG", other_side="short",
        other_price_attempted=0.40)  # must not raise


# --------------------------------------------------------------------------
# Automated unwind (added 2026-09-16, on top of the alert-only design
# above - Michael's explicit follow-up request the same day: keep the
# naked_positions alert AND add an automated close attempt). Network/SDK
# calls are fully mocked, same discipline as every other test in this file.
# --------------------------------------------------------------------------

def test_unwind_kalshi_prices_off_fresh_bid_minus_slippage(monkeypatch):
    monkeypatch.setattr(executor.kalshi_client, "get_market",
                        lambda ticker: {"yes_bid": 0.30})
    monkeypatch.setattr(executor.config, "UNWIND_KALSHI_SLIPPAGE_CENTS", 5.0)
    captured = {}

    def fake_post(url, json, headers, timeout):
        captured["json"] = json
        return _FakeResponse(200, {"order_id": "o1", "fill_count": "10.00",
                                   "average_fill_price": "0.2500"})

    monkeypatch.setattr(executor.requests, "post", fake_post)
    result = executor._unwind_kalshi_position("TICK", held_count=10.0, reference_price=0.35)

    # fresh bid 0.30 - 5c slippage = sell at 0.25 -> api side "ask" @ 0.2500
    assert captured["json"]["side"] == "ask"
    assert captured["json"]["price"] == "0.2500"
    assert captured["json"]["reduce_only"] is True
    assert captured["json"]["count"] == "10.00"  # exact held_count, not re-derived
    assert result["status"] == "filled"


def test_unwind_kalshi_falls_back_to_reference_price_when_quote_fetch_fails(monkeypatch):
    monkeypatch.setattr(
        executor.kalshi_client, "get_market",
        lambda ticker: (_ for _ in ()).throw(ConnectionError("no network")))
    monkeypatch.setattr(executor.config, "UNWIND_KALSHI_SLIPPAGE_CENTS", 5.0)
    captured = {}

    def fake_post(url, json, headers, timeout):
        captured["json"] = json
        return _FakeResponse(200, {"order_id": "o1", "fill_count": "1.00"})

    monkeypatch.setattr(executor.requests, "post", fake_post)
    executor._unwind_kalshi_position("TICK", held_count=1.0, reference_price=0.20)

    # reference_price 0.20 - 5c = sell at 0.15
    assert captured["json"]["price"] == "0.1500"


def test_unwind_kalshi_never_prices_below_a_cent(monkeypatch):
    monkeypatch.setattr(executor.kalshi_client, "get_market",
                        lambda ticker: {"yes_bid": 0.02})
    monkeypatch.setattr(executor.config, "UNWIND_KALSHI_SLIPPAGE_CENTS", 5.0)
    captured = {}

    def fake_post(url, json, headers, timeout):
        captured["json"] = json
        return _FakeResponse(200, {"order_id": "o1", "fill_count": "1.00"})

    monkeypatch.setattr(executor.requests, "post", fake_post)
    executor._unwind_kalshi_position("TICK", held_count=1.0, reference_price=0.02)

    # bid 0.02 - 5c would go negative -> floored to a 0.01 sell price
    assert captured["json"]["price"] == "0.0100"  # api "ask" (sell yes) price


def test_remaining_polymarket_position_reads_net_position_by_slug_key():
    resp = {"positions": {"SLUG-A": {"netPosition": "0.0000"}}}
    assert executor._remaining_polymarket_position(resp, "SLUG-A") == 0.0


def test_remaining_polymarket_position_nonzero_means_still_open():
    resp = {"positions": {"SLUG-A": {"netPosition": "-3.0000"}}}
    assert executor._remaining_polymarket_position(resp, "SLUG-A") == 3.0


def test_remaining_polymarket_position_falls_back_to_scanning_by_market_metadata_slug():
    resp = {"positions": {"some-internal-id": {
        "netPosition": "2.0000",
        "marketMetadata": {"slug": "SLUG-A"},
    }}}
    assert executor._remaining_polymarket_position(resp, "SLUG-A") == 2.0


def test_remaining_polymarket_position_empty_result_means_flat():
    resp = {"positions": {}}
    assert executor._remaining_polymarket_position(resp, "SLUG-A") == 0.0


def test_remaining_polymarket_position_unparseable_returns_none_not_a_guess():
    resp = {"positions": {"SLUG-A": {"netPosition": "not-a-number"}}}
    assert executor._remaining_polymarket_position(resp, "SLUG-A") is None


class _FakePolymarketClient:
    """Mimics polymarket_us.PolymarketUS's `.orders`/`.portfolio`/`.close()`
    surface for _unwind_polymarket_position - no real SDK/network involved."""
    def __init__(self, close_response, positions_response):
        self._close_response = close_response
        self._positions_response = positions_response
        self.close_called_with = None
        self.positions_called_with = None
        self.closed = False

    class _Orders:
        def __init__(self, outer):
            self._outer = outer

        def close_position(self, params):
            self._outer.close_called_with = params
            return self._outer._close_response

    class _Portfolio:
        def __init__(self, outer):
            self._outer = outer

        def positions(self, params):
            self._outer.positions_called_with = params
            return self._outer._positions_response

    @property
    def orders(self):
        return self._Orders(self)

    @property
    def portfolio(self):
        return self._Portfolio(self)

    def close(self):
        self.closed = True


def _stub_polymarket_client(monkeypatch, close_response, positions_response):
    fake = _FakePolymarketClient(close_response, positions_response)
    monkeypatch.setattr(executor, "_polymarket_client", lambda: fake)
    return fake


def test_unwind_polymarket_full_close_confirmed_via_positions_check(monkeypatch):
    monkeypatch.setattr(executor.polymarket_client, "get_moneyline_bbo",
                        lambda slug: {"longQuote": "0.30"})
    fake = _stub_polymarket_client(
        monkeypatch,
        close_response={"id": "c1", "executions": [
            {"lastShares": "10", "lastPx": {"value": "0.28"}}]},
        positions_response={"positions": {"P-SLUG": {"netPosition": "0.0000"}}})

    result = executor._unwind_polymarket_position("P-SLUG")

    assert fake.close_called_with["marketSlug"] == "P-SLUG"
    assert fake.close_called_with["slippageTolerance"]["bips"] == \
        executor.config.UNWIND_POLYMARKET_SLIPPAGE_BIPS
    assert fake.positions_called_with == {"market": "P-SLUG"}
    assert result["status"] == "filled"
    assert result["fill_price"] == 0.28
    assert result["remaining_position"] == 0.0
    assert fake.closed is True


def test_unwind_polymarket_partial_close_reports_partially_filled(monkeypatch):
    monkeypatch.setattr(executor.polymarket_client, "get_moneyline_bbo",
                        lambda slug: {"longQuote": "0.30"})
    _stub_polymarket_client(
        monkeypatch,
        close_response={"id": "c1", "executions": [
            {"lastShares": "4", "lastPx": {"value": "0.28"}}]},
        positions_response={"positions": {"P-SLUG": {"netPosition": "6.0000"}}})

    result = executor._unwind_polymarket_position("P-SLUG")
    assert result["status"] == "partially_filled"
    assert result["remaining_position"] == 6.0


def test_unwind_polymarket_bbo_fetch_failure_still_attempts_close(monkeypatch):
    monkeypatch.setattr(
        executor.polymarket_client, "get_moneyline_bbo",
        lambda slug: (_ for _ in ()).throw(ConnectionError("no network")))
    fake = _stub_polymarket_client(
        monkeypatch,
        close_response={"id": "c1", "executions": []},
        positions_response={"positions": {"P-SLUG": {"netPosition": "0.0000"}}})

    result = executor._unwind_polymarket_position("P-SLUG")

    assert "slippageTolerance" not in fake.close_called_with
    assert fake.close_called_with["marketSlug"] == "P-SLUG"
    assert result["status"] == "filled"  # positions check still confirms it


def test_attempt_unwind_dry_run_never_touches_the_network(monkeypatch):
    monkeypatch.setattr(executor.config, "DRY_RUN", True)
    monkeypatch.setattr(
        executor, "_unwind_kalshi_position",
        lambda *a, **k: pytest.fail("must not be called in DRY_RUN"))
    monkeypatch.setattr(
        executor, "_unwind_polymarket_position",
        lambda *a, **k: pytest.fail("must not be called in DRY_RUN"))

    result = executor._attempt_unwind("kalshi", "TICK", 5.0, 0.30)
    assert result["status"] == "filled"
    assert result["fill_price"] == 0.30


def test_attempt_unwind_dispatches_by_platform(monkeypatch):
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(executor, "_unwind_kalshi_position",
                        lambda ref, held, price, held_side="yes": {"status": "filled", "which": "kalshi"})
    monkeypatch.setattr(executor, "_unwind_polymarket_position",
                        lambda ref: {"status": "filled", "which": "poly"})

    assert executor._attempt_unwind("kalshi", "TICK", 1.0, 0.3)["which"] == "kalshi"
    assert executor._attempt_unwind("polymarket_us", "SLUG", 1.0, 0.3)["which"] == "poly"


def test_resolve_via_unwind_success_records_realized_loss_and_resolves_row(monkeypatch):
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(
        executor, "_attempt_unwind",
        lambda platform, ref, held, price, held_side="yes": {"status": "filled", "fill_price": 0.30,
                                            "fill_count": held})
    resolved = []
    monkeypatch.setattr(executor.db, "resolve_naked_position",
                        lambda row_id: resolved.append(row_id) or True)
    rm = RiskManager()
    rm.record_fill_result(0.0, position_closed=False)  # simulate the leg-failure bump
    assert rm.open_position_count == 1

    executor._resolve_via_unwind(
        42, platform="kalshi", ref="TICK", held_count=10.0, entry_price=0.40,
        risk_manager=rm, pair="mlb|2026-09-20|SD@SF")

    # bought at 0.40, sold at 0.30, 10 contracts -> -$1.00, a real loss
    assert rm.daily_loss == pytest.approx(-1.0)
    assert rm.open_position_count == 0
    assert resolved == [42]


def test_resolve_via_unwind_kalshi_partial_fill_does_not_resolve(monkeypatch):
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(
        executor, "_attempt_unwind",
        lambda platform, ref, held, price, held_side="yes": {"status": "partially_filled",
                                            "fill_price": 0.30, "fill_count": 4.0})
    resolved = []
    monkeypatch.setattr(executor.db, "resolve_naked_position",
                        lambda row_id: resolved.append(row_id) or True)
    rm = RiskManager()
    rm.record_fill_result(0.0, position_closed=False)

    executor._resolve_via_unwind(
        42, platform="kalshi", ref="TICK", held_count=10.0, entry_price=0.40,
        risk_manager=rm, pair="mlb|2026-09-20|SD@SF")

    assert rm.open_position_count == 1  # still open - never marked resolved
    assert resolved == []


def test_resolve_via_unwind_polymarket_nonzero_remaining_does_not_resolve(monkeypatch):
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(
        executor, "_attempt_unwind",
        lambda platform, ref, held, price, held_side="yes": {"status": "filled", "fill_price": 0.30,
                                            "fill_count": 10.0, "remaining_position": 3.0})
    resolved = []
    monkeypatch.setattr(executor.db, "resolve_naked_position",
                        lambda row_id: resolved.append(row_id) or True)
    rm = RiskManager()
    rm.record_fill_result(0.0, position_closed=False)

    executor._resolve_via_unwind(
        42, platform="polymarket_us", ref="P-SLUG", held_count=10.0,
        entry_price=0.40, risk_manager=rm, pair="mlb|2026-09-20|SD@SF")

    # even though status=="filled", a nonzero confirmed remaining position
    # must NOT be treated as closed for polymarket_us
    assert rm.open_position_count == 1
    assert resolved == []


def test_resolve_via_unwind_swallows_exceptions_and_leaves_position_open(monkeypatch):
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(
        executor, "_attempt_unwind",
        lambda *a, **k: (_ for _ in ()).throw(ConnectionError("kalshi unreachable")))
    rm = RiskManager()
    rm.record_fill_result(0.0, position_closed=False)

    executor._resolve_via_unwind(  # must not raise
        42, platform="kalshi", ref="TICK", held_count=10.0, entry_price=0.40,
        risk_manager=rm, pair="mlb|2026-09-20|SD@SF")

    assert rm.open_position_count == 1


def test_leg_failure_with_successful_unwind_ends_with_zero_open_positions(monkeypatch):
    """The end-to-end integration case: kalshi fills, polymarket_us doesn't,
    and the automated unwind successfully closes the kalshi position -
    LegFailure is still raised (the intended arb never happened), but
    risk_manager should show the position as closed, not open, with a
    real (small, negative) realized loss."""
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(
        executor, "_place_kalshi_order",
        lambda *a, **k: {"status": "filled", "fill_price": 0.40, "fill_count": 12.0})
    monkeypatch.setattr(executor, "_place_polymarket_order",
                        lambda *a, **k: {"status": "unfilled", "fill_price": None})
    _stub_naked_position_db(monkeypatch)
    monkeypatch.setattr(executor.db, "resolve_naked_position", lambda row_id: True)
    monkeypatch.setattr(
        executor, "_attempt_unwind",
        lambda platform, ref, held, price, held_side="yes": {"status": "filled", "fill_price": 0.35,
                                            "fill_count": held})

    m = _FakeMatchedGame()
    rm = RiskManager()
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(m, _opportunity(), rm, 10.0)

    assert rm.open_position_count == 0  # closed, not left open
    assert rm.daily_loss < 0  # a real (small) loss from the round trip


def test_leg_failure_with_failed_unwind_keeps_position_open(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(
        executor, "_place_kalshi_order",
        lambda *a, **k: {"status": "filled", "fill_price": 0.40, "fill_count": 12.0})
    monkeypatch.setattr(executor, "_place_polymarket_order",
                        lambda *a, **k: {"status": "unfilled", "fill_price": None})
    _stub_naked_position_db(monkeypatch)
    monkeypatch.setattr(
        executor, "_attempt_unwind",
        lambda platform, ref, held, price, held_side="yes": {"status": "unfilled", "fill_price": None,
                                            "fill_count": 0.0})

    m = _FakeMatchedGame()
    rm = RiskManager()
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(m, _opportunity(), rm, 10.0)

    assert rm.open_position_count == 1  # unwind failed - still naked


def test_leg_failure_skips_unwind_when_fill_count_missing(monkeypatch):
    """A malformed fill response with no fill_count must not trigger a
    guessed-size unwind attempt - fail closed, same discipline as every
    other 'don't guess' rule in this project."""
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(
        executor, "_place_kalshi_order",
        lambda *a, **k: {"status": "filled", "fill_price": 0.40})  # no fill_count
    monkeypatch.setattr(executor, "_place_polymarket_order",
                        lambda *a, **k: {"status": "unfilled", "fill_price": None})
    _stub_naked_position_db(monkeypatch)
    monkeypatch.setattr(
        executor, "_attempt_unwind",
        lambda *a, **k: pytest.fail("must not attempt an unwind with no known size"))

    m = _FakeMatchedGame()
    rm = RiskManager()
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(m, _opportunity(), rm, 10.0)

    assert rm.open_position_count == 1


# --- 2026-10-09: CFB moneyline execution - per-sport fee_fn, the
# DISAGREEMENT-only gate (fast path only), and price_source-based side ---

def test_disagreement_only_flag_still_blocks_by_default(monkeypatch):
    # bot/main.py's REST path never passes allow_disagreement - strict rule.
    _stub_recheck(monkeypatch)
    monkeypatch.setattr(executor, "_place_kalshi_order",
                        lambda *a, **k: pytest.fail("must not be called"))
    m = _FakeMatchedGame(flags=["DISAGREEMENT SD ask 7c apart"])
    assert executor.execute_matched_opportunity(m, _opportunity(), RiskManager(), 10.0) is None


def test_disagreement_only_flag_allowed_on_the_fast_path(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    monkeypatch.setattr(executor.config, "DRY_RUN", True)
    m = _FakeMatchedGame(flags=["DISAGREEMENT SD ask 7c apart",
                                "DISAGREEMENT SF ask 7c apart"])
    result = executor.execute_matched_opportunity(
        m, _opportunity(), RiskManager(), 10.0, allow_disagreement=True)
    assert result["status"] == "complete"


@pytest.mark.parametrize("hazard", [
    "STALE QUOTE: kalshi:SD no real trade in 30s",
    "STALE PRICE: kalshi:SD ask 0.40 is 9c from its last real trade price",
    "THIN BOOK: kalshi:SD filling 10 contracts costs 0.47 avg",
    "Polymarket US game resolution terms changed from the reviewed template",
    "polymarket_us: SD: no live ask quoted",
])
def test_any_non_disagreement_flag_still_blocks_on_the_fast_path(monkeypatch, hazard):
    _stub_recheck(monkeypatch)
    monkeypatch.setattr(executor, "_place_kalshi_order",
                        lambda *a, **k: pytest.fail("must not be called"))
    m = _FakeMatchedGame(flags=["DISAGREEMENT SD ask 7c apart", hazard])
    assert executor.execute_matched_opportunity(
        m, _opportunity(), RiskManager(), 10.0, allow_disagreement=True) is None


def test_recheck_uses_the_supplied_sport_fee_fn(monkeypatch):
    # 0.47 + 0.47: clears MIN_ARB_EDGE (0.03) with MLB's Kalshi fee (net
    # ~0.036) but NOT with CFB's double Kalshi fee (net ~0.028).
    from bot import arb_scanner
    monkeypatch.setattr(executor.config, "DRY_RUN", True)
    _stub_recheck(monkeypatch, kalshi_ask=0.47, poly_ask=0.47)
    assert executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(), RiskManager(), 10.0)["status"] == "complete"
    _stub_recheck(monkeypatch, kalshi_ask=0.47, poly_ask=0.47)
    assert executor.execute_matched_opportunity(
        _FakeMatchedGame(game_key="cfb|2026-10-10|a@b"), _opportunity(), RiskManager(),
        10.0, fee_fn=arb_scanner.compute_cfb_fees) is None


def test_polymarket_side_comes_from_price_source_not_team_name(monkeypatch):
    # The polymarket record says SF (the "home" team by name) is the LONG
    # side - the label must win over the away/home name comparison.
    from types import SimpleNamespace
    seen = {}
    monkeypatch.setattr(executor.kalshi_client, "get_market", lambda ref: {"yes_ask": 0.40})
    def fake_ask(ref, want_away):
        seen["want_long"] = want_away
        return 0.40
    monkeypatch.setattr(executor, "_polymarket_us_ask", fake_ask)
    monkeypatch.setattr(executor.config, "DRY_RUN", True)
    pm = SimpleNamespace(away="SD", home="SF", sides={
        "SF": SimpleNamespace(price_source="pmus_long_quote"),
        "SD": SimpleNamespace(price_source="pmus_short_quote")})
    m = _FakeMatchedGame(polymarket=pm)
    executor.execute_matched_opportunity(m, _opportunity(), RiskManager(), 10.0)
    assert seen["want_long"] is True



# --- 2026-10-10: equal contract counts, leg-in, WebSocket quotes ---------
# REAL BUG this replaces: the executor used to send trade_size/2 DOLLARS
# per leg - unequal contract counts whenever prices differ (0.14 + 0.745:
# 36 vs 7 contracts), i.e. a lopsided bet, not an arb.

def _record_orders(monkeypatch, kalshi_fill=None, poly_fill=None, slippage_cents=0):
    """Fake both venues, recording every order's count; fill amounts
    default to 'everything requested'. Slippage budget defaults to 0 so the
    count assertions stay exact; the slippage tests set it explicitly."""
    monkeypatch.setattr(executor.config, "ARB_MAX_SLIPPAGE_CENTS", slippage_cents)
    sent = []

    def k(ticker, side, price, size, *, reduce_only=False, count=None):
        sent.append(("kalshi", side, price, count, reduce_only))
        filled = count if kalshi_fill is None else kalshi_fill
        return {"status": "filled" if filled == count else "partially_filled",
                "fill_price": price, "fill_count": float(filled)}

    def pm(slug, side, price, size, count=None):
        sent.append(("polymarket_us", side, price, count, False))
        filled = count if poly_fill is None else poly_fill
        return {"status": "filled" if filled == count else
                ("partially_filled" if filled else "unfilled"),
                "fill_price": price if filled else None, "fill_count": float(filled)}

    monkeypatch.setattr(executor, "_place_kalshi_order", k)
    monkeypatch.setattr(executor, "_place_polymarket_order", pm)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    return sent


def test_both_legs_get_the_same_contract_count_even_at_lopsided_prices(monkeypatch):
    # Kalshi 0.14 + Polymarket 0.745 = 0.885/pair -> $10 buys 11 PAIRS
    # (old code: 36 Kalshi vs 7 Polymarket contracts).
    _stub_recheck(monkeypatch, kalshi_ask=0.14, poly_ask=0.745)
    sent = _record_orders(monkeypatch)
    result = executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(0.14, 0.745), RiskManager(), 10.0)
    assert [o[3] for o in sent] == [11, 11]
    assert result["status"] == "complete" and result["contracts"] == 11


def test_contract_count_is_capped_by_live_top_of_book_size(monkeypatch):
    sent = _record_orders(monkeypatch)
    rest_called = []
    monkeypatch.setattr(executor.kalshi_client, "get_market",
                        lambda ref: rest_called.append(ref))
    quotes = lambda: {"kalshi_ask": 0.40, "kalshi_size": 4,
                      "poly_ask": 0.40, "poly_size": 9}
    result = executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(), RiskManager(), 10.0, live_quotes=quotes)
    assert [o[3] for o in sent] == [4, 4]   # min(12 affordable, 4, 9)
    assert rest_called == []                 # WebSocket quotes only, no REST
    assert result["contracts"] == 4


def test_live_quotes_with_unknown_size_never_sends(monkeypatch):
    sent = _record_orders(monkeypatch)
    quotes = lambda: {"kalshi_ask": 0.40, "kalshi_size": None,
                      "poly_ask": 0.40, "poly_size": 9}
    assert executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(), RiskManager(), 10.0,
        live_quotes=quotes) is None
    assert sent == []


def test_live_quote_edge_gone_never_sends(monkeypatch):
    sent = _record_orders(monkeypatch)
    quotes = lambda: {"kalshi_ask": 0.55, "kalshi_size": 50,
                      "poly_ask": 0.50, "poly_size": 50}
    assert executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(), RiskManager(), 10.0,
        live_quotes=quotes) is None
    assert sent == []


def test_polymarket_is_sent_for_exactly_the_kalshi_fill(monkeypatch):
    # Kalshi fills 7 of 12 -> Polymarket must be sent for 7, not 12.
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    sent = _record_orders(monkeypatch, kalshi_fill=7)
    result = executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(), RiskManager(), 10.0)
    assert [(o[0], o[3]) for o in sent] == [("kalshi", 12), ("polymarket_us", 7)]
    assert result["contracts"] == 7


def test_partial_polymarket_fill_sells_back_exactly_the_kalshi_excess(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    sent = _record_orders(monkeypatch, poly_fill=5)   # Kalshi 12, PM 5
    _stub_naked_position_db(monkeypatch)
    unwinds = []
    monkeypatch.setattr(executor, "_resolve_via_unwind",
                        lambda row_id, **k: unwinds.append(k))
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(
            _FakeMatchedGame(), _opportunity(), RiskManager(), 10.0)
    assert [(o[0], o[3]) for o in sent] == [("kalshi", 12), ("polymarket_us", 12)]
    assert len(unwinds) == 1
    assert unwinds[0]["platform"] == "kalshi" and unwinds[0]["held_count"] == 7


def test_kalshi_unwind_sells_the_exact_count(monkeypatch):
    seen = {}
    monkeypatch.setattr(executor.kalshi_client, "get_market", lambda t: {"yes_bid": 0.30})
    monkeypatch.setattr(executor, "_place_kalshi_order",
                        lambda *a, **k: seen.update(k) or {"status": "filled"})
    executor._unwind_kalshi_position("K-TICK", 7, 0.40)
    assert seen["count"] == 7 and seen["reduce_only"] is True


def test_explicit_count_reaches_the_kalshi_wire(monkeypatch):
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.update(json)
        return _FakeResponse(200, {"fill_count": "3.00", "order_id": "o"})
    monkeypatch.setattr(executor.requests, "post", fake_post)
    executor._place_kalshi_order("K-TICK", "yes", 0.14, 99.0, count=3)
    assert captured["count"] == "3.00"


def test_explicit_count_reaches_the_polymarket_request():
    body = executor._build_polymarket_order_request("P-SLUG", "long", 0.745, 99.0, count=3)
    assert body["quantity"] == 3



# --- 2026-10-10: clean-miss retry policy ---------------------------------

def test_clean_kalshi_miss_releases_the_game_for_a_later_retry(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    _record_orders(monkeypatch, kalshi_fill=0)
    released = []
    monkeypatch.setattr(executor.db, "release_arb_fill_after_miss",
                        lambda row_id: released.append(row_id))
    rm = RiskManager()
    m = _FakeMatchedGame()
    assert executor.execute_matched_opportunity(m, _opportunity(), rm, 10.0) is None
    assert released == [1]
    assert rm.has_executed(m.game_key) is False   # in-memory lock cleared too


def test_a_real_fill_is_never_released_for_retry(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    _record_orders(monkeypatch)   # both legs fill fully
    monkeypatch.setattr(executor.db, "release_arb_fill_after_miss",
                        lambda row_id: pytest.fail("a fill must stay locked"))
    rm = RiskManager()
    m = _FakeMatchedGame()
    executor.execute_matched_opportunity(m, _opportunity(), rm, 10.0)
    assert rm.has_executed(m.game_key) is True


def test_retry_cooldown_blocks_a_quick_second_attempt(monkeypatch):
    sent = _record_orders(monkeypatch)
    _stub_recheck(monkeypatch)
    monkeypatch.setattr(executor.config, "ARB_RETRY_COOLDOWN_S", 20.0)
    monkeypatch.setattr(executor.db, "arb_miss_stats",
                        lambda key: (1, executor.time.time() - 5))
    assert executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(), RiskManager(), 10.0) is None
    assert sent == []


def test_attempt_cap_stops_retries(monkeypatch):
    sent = _record_orders(monkeypatch)
    _stub_recheck(monkeypatch)
    monkeypatch.setattr(executor.config, "ARB_MAX_ATTEMPTS_PER_GAME", 3)
    monkeypatch.setattr(executor.db, "arb_miss_stats", lambda key: (3, 0.0))
    assert executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(), RiskManager(), 10.0) is None
    assert sent == []



# --- 2026-10-10: bounded slippage budget on limit prices -----------------

def test_limit_prices_use_the_full_slippage_budget_when_the_edge_allows(monkeypatch):
    # 0.40 + 0.40: even at 0.42 + 0.42 (MLB fees ~0.023) the edge is ~0.137
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    sent = _record_orders(monkeypatch, slippage_cents=2)
    executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(), RiskManager(), 10.0)
    assert [(o[0], o[2]) for o in sent] == [("kalshi", 0.42), ("polymarket_us", 0.42)]
    assert [o[3] for o in sent] == [11, 11]   # floor(10 / 0.84), sized at the worse prices


def test_slippage_shrinks_so_the_worst_case_still_clears_the_minimum(monkeypatch):
    # 0.47 + 0.47 (MLB fees): edge at ask ~0.036 > 0.03, but +1c already
    # drops it to ~0.016 -> no slippage at all, priced exactly at the ask.
    _stub_recheck(monkeypatch, kalshi_ask=0.47, poly_ask=0.47)
    sent = _record_orders(monkeypatch, slippage_cents=2)
    executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(), RiskManager(), 10.0)
    assert [o[2] for o in sent] == [0.47, 0.47]


def test_slippage_never_pushes_a_limit_to_1_or_above(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.985, poly_ask=0.005)
    sent = _record_orders(monkeypatch, slippage_cents=2)
    executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(), RiskManager(), 10.0)
    assert all(o[2] <= 0.99 for o in sent)


def test_pnl_is_booked_from_actual_fill_prices(monkeypatch):
    from bot import arb_scanner
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.40)
    _record_orders(monkeypatch, slippage_cents=2)   # fakes fill AT the limit (0.42)
    result = executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(), RiskManager(), 10.0)
    expected = 11 * (1 - 0.42 - 0.42 - arb_scanner.compute_mlb_fees(0.42, 0.42))
    assert abs(result["pnl"] - expected) < 1e-9


# --- 2026-10-10: leg_map from the fast path's derived execution map ------

def _leg_map(**over):
    m = {"kalshi_ref": "K-TICK", "kalshi_side": "yes", "poly_ref": "P-SLUG", "poly_side": "short"}
    m.update(over)
    return m


def test_leg_map_sets_the_polymarket_side(monkeypatch):
    _stub_recheck(monkeypatch)
    sent = _record_orders(monkeypatch)
    executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(), RiskManager(), 10.0, leg_map=_leg_map(poly_side="long"))
    assert sent[1][1] == "long"


def test_kalshi_no_leg_sends_a_no_order_priced_from_no_ask(monkeypatch):
    # REST path: the recheck must read no_ask (not yes_ask) for a NO leg.
    monkeypatch.setattr(executor.kalshi_client, "get_market",
                        lambda ref: {"yes_ask": 0.70, "no_ask": 0.31})
    monkeypatch.setattr(executor, "_polymarket_us_ask", lambda ref, want_long: 0.62)
    sent = _record_orders(monkeypatch)
    result = executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(0.31, 0.62), RiskManager(), 10.0,
        leg_map=_leg_map(kalshi_side="no"))
    assert sent[0][:3] == ("kalshi", "no", 0.31)
    assert sent[1][0] == "polymarket_us" and sent[0][3] == sent[1][3]
    assert result["status"] == "complete"


def test_kalshi_no_leg_books_pnl_at_the_limit_not_the_reported_price(monkeypatch):
    from bot import arb_scanner
    quotes = lambda: {"kalshi_ask": 0.31, "kalshi_size": 50, "poly_ask": 0.62, "poly_size": 50}
    sent = []

    def k(ticker, side, price, size, *, reduce_only=False, count=None):
        sent.append(price)
        # a reported price in some OTHER convention must not be trusted
        return {"status": "filled", "fill_price": 0.69, "fill_count": float(count)}
    monkeypatch.setattr(executor, "_place_kalshi_order", k)
    monkeypatch.setattr(executor, "_place_polymarket_order",
                        lambda slug, side, price, size, count=None:
                        {"status": "filled", "fill_price": price, "fill_count": float(count)})
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(executor.config, "ARB_MAX_SLIPPAGE_CENTS", 0)
    result = executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(0.31, 0.62), RiskManager(), 10.0,
        live_quotes=quotes, leg_map=_leg_map(kalshi_side="no"))
    n = result["contracts"]
    expected = n * (1 - 0.31 - 0.62 - arb_scanner.compute_mlb_fees(0.31, 0.62))
    assert abs(result["pnl"] - expected) < 1e-9


def test_no_position_unwind_buys_yes_reduce_only_and_reports_no_terms(monkeypatch):
    seen = {}
    monkeypatch.setattr(executor.kalshi_client, "get_market", lambda t: {"no_bid": 0.40})
    def k(ticker, side, price, size, *, reduce_only=False, count=None):
        seen.update(side=side, price=price, reduce_only=reduce_only, count=count)
        return {"status": "filled", "fill_price": 0.63, "fill_count": float(count)}
    monkeypatch.setattr(executor, "_place_kalshi_order", k)
    monkeypatch.setattr(executor.config, "UNWIND_KALSHI_SLIPPAGE_CENTS", 5)
    result = executor._unwind_kalshi_position("K-TICK", 4, 0.31, held_side="no")
    # priced from min(no_bid 0.40, entry 0.31) = 0.31: sell NO at 0.26 ==
    # buy YES at 0.74, reduce-only (an IOC still fills at the real bid)
    assert seen == {"side": "yes", "price": 0.74, "reduce_only": True, "count": 4}
    assert result["fill_price"] == 0.37   # YES fill 0.63 -> NO exit 0.37


def test_partial_polymarket_fill_on_a_no_leg_unwinds_the_no_side(monkeypatch):
    quotes = lambda: {"kalshi_ask": 0.31, "kalshi_size": 50, "poly_ask": 0.62, "poly_size": 50}
    _record_orders(monkeypatch, poly_fill=2)
    _stub_naked_position_db(monkeypatch)
    unwinds = []
    monkeypatch.setattr(executor, "_resolve_via_unwind", lambda row_id, **k: unwinds.append(k))
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(
            _FakeMatchedGame(), _opportunity(0.31, 0.62), RiskManager(), 10.0,
            live_quotes=quotes, leg_map=_leg_map(kalshi_side="no"))
    assert unwinds[0]["held_side"] == "no"


@pytest.mark.parametrize("bad", [{"kalshi_ref": "OTHER"}, {"poly_ref": "OTHER"},
                                 {"poly_side": "?"}, {"kalshi_side": "?"}])
def test_leg_map_that_disagrees_with_the_combo_is_refused(monkeypatch, bad):
    _stub_recheck(monkeypatch)
    sent = _record_orders(monkeypatch)
    assert executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(), RiskManager(), 10.0, leg_map=_leg_map(**bad)) is None
    assert sent == []


def test_unwind_never_prices_above_entry_when_the_rest_bid_lags(monkeypatch):
    # 2026-10-11 live: bought 0.73, REST still showed bid 0.81 -> offered 0.76, missed
    prices = []
    monkeypatch.setattr(executor.kalshi_client, "get_market", lambda t: {"yes_bid": 0.81})
    def k(ticker, side, price, size, *, reduce_only=False, count=None):
        prices.append(round(1 - price, 2))   # side="no" price -> the yes sell price
        return {"status": "filled", "fill_price": 0.70, "fill_count": float(count)}
    monkeypatch.setattr(executor, "_place_kalshi_order", k)
    monkeypatch.setattr(executor.config, "UNWIND_KALSHI_SLIPPAGE_CENTS", 5)
    r = executor._unwind_kalshi_position("ZVE", 5, 0.73)
    assert prices == [0.68]
    assert r["status"] == "filled" and r["fill_count"] == 5


def test_unwind_retries_lower_and_sums_partial_fills(monkeypatch):
    calls = []
    fills = iter([0, 2, 3])
    monkeypatch.setattr(executor.kalshi_client, "get_market", lambda t: {"yes_bid": 0.50})
    def k(ticker, side, price, size, *, reduce_only=False, count=None):
        calls.append((round(1 - price, 2), count))
        got = next(fills)
        return {"status": "filled" if got else "unfilled",
                "fill_price": round(1 - price, 2) if got else None, "fill_count": float(got)}
    monkeypatch.setattr(executor, "_place_kalshi_order", k)
    monkeypatch.setattr(executor.config, "UNWIND_KALSHI_SLIPPAGE_CENTS", 5)
    monkeypatch.setattr(executor.config, "UNWIND_KALSHI_ATTEMPTS", 3)
    r = executor._unwind_kalshi_position("T", 5, 0.60)
    assert calls == [(0.45, 5), (0.40, 5), (0.35, 3)]
    assert r["status"] == "filled" and r["fill_count"] == 5
    assert r["fill_price"] == round((2 * 0.40 + 3 * 0.35) / 5, 4)


def test_unwind_gives_up_after_the_last_attempt(monkeypatch):
    n = []
    monkeypatch.setattr(executor.kalshi_client, "get_market", lambda t: {"yes_bid": 0.50})
    def k(ticker, side, price, size, *, reduce_only=False, count=None):
        n.append(1)
        return {"status": "unfilled", "fill_price": None, "fill_count": 0.0}
    monkeypatch.setattr(executor, "_place_kalshi_order", k)
    monkeypatch.setattr(executor.config, "UNWIND_KALSHI_ATTEMPTS", 3)
    r = executor._unwind_kalshi_position("T", 2, 0.50)
    assert len(n) == 3 and r["status"] == "unfilled" and r["fill_count"] == 0



def test_short_order_price_is_sent_in_long_terms():
    # live 2026-10-11: Polymarket reads the price field in LONG terms even for
    # SHORT intents; "pay at most 0.245 for the short" == sell long at >= 0.755
    body = executor._build_polymarket_order_request("S", "short", 0.245, 0.245, count=1)
    assert body["intent"] == "ORDER_INTENT_BUY_SHORT"
    assert body["price"]["value"] == "0.7550"
    body = executor._build_polymarket_order_request("S", "long", 0.245, 0.245, count=1)
    assert body["price"]["value"] == "0.2450"


def test_polymarket_sell_back_prices_short_in_long_terms_and_retries(monkeypatch):
    sent = []
    class _Orders:
        def create(self, body):
            sent.append((body["intent"], body["price"]["value"], body["quantity"]))
            return {"id": f"o{len(sent)}", "executions": []}
        def retrieve(self, oid):
            filled = oid == "o2"
            return {"order": {"id": oid, "state": "ORDER_STATE_FILLED" if filled else "ORDER_STATE_CANCELED",
                              "cumQuantity": 1 if filled else 0, "leavesQuantity": 0,
                              "avgPx": {"value": "0.8300"}, "intent": "ORDER_INTENT_SELL_SHORT"}}
    class _Portfolio:
        def positions(self, q):
            return {"positions": {}}
    class _Client:
        orders, portfolio = _Orders(), _Portfolio()
        def close(self): pass
    monkeypatch.setattr(executor, "_polymarket_client", lambda: _Client())
    monkeypatch.setattr(executor.polymarket_client, "get_moneyline_bbo",
                        lambda s: {"bestBid": {"value": "0.76"}, "bestAsk": {"value": "0.765"}})
    monkeypatch.setattr(executor.config, "UNWIND_KALSHI_SLIPPAGE_CENTS", 5)
    monkeypatch.setattr(executor.config, "UNWIND_KALSHI_ATTEMPTS", 3)
    monkeypatch.setattr(executor.time, "sleep", lambda s: None)
    r = executor._sell_polymarket_position("S", "short", 1, 0.225)
    # short bid = 1 - 0.765 = 0.235; base min(0.235, 0.225) = 0.225 -> 0.175, 0.125
    assert sent == [("ORDER_INTENT_SELL_SHORT", "0.8250", 1), ("ORDER_INTENT_SELL_SHORT", "0.8750", 1)]
    assert r["status"] == "filled" and r["fill_count"] == 1
    assert r["fill_price"] == 0.17      # long 0.83 reported -> short 0.17


def test_release_frees_a_flat_polymarket_position(monkeypatch):
    from bot.risk_manager import RiskManager
    executor.db.init_db()
    executor.db.log_naked_position("g", "polymarket_us", "SLUG", "short", 0.2, 0.2,
                                   "kalshi", "K", "no", 0.7)
    monkeypatch.setattr(executor, "_polymarket_position_state", lambda s: "flat")
    rm = RiskManager()
    rm.record_fill_result(0.0, position_closed=False)
    assert executor.release_settled_positions(rm, counted_since=0) == 1
    assert rm.open_position_count == 0


def test_fast_path_blocking_lets_only_kalshi_side_staleness_through():
    flags = ["DISAGREEMENT over ask 15c apart",
             "STALE PRICE: kalshi:under ask 0.06 is 9c from last trade",
             "THIN BOOK: kalshi:under only 3 contracts",
             "STALE QUOTE: kalshi:under no trade in 12s"]
    assert executor.fast_path_blocking(flags) == flags
    assert executor.fast_path_blocking(flags, True, False) == flags[1:]
    assert executor.fast_path_blocking(flags, True, True) == []
    pm = ["STALE QUOTE: polymarket_us:over no trade in 30s", "THIN BOOK: polymarket_us:over 1"]
    assert executor.fast_path_blocking(pm, True, True) == pm
    assert executor.fast_path_blocking(["Kalshi rules text drifted"], True, True) == \
        ["Kalshi rules text drifted"]


def test_arb_max_contracts_caps_a_fast_path_trade(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.14, poly_ask=0.745)
    sent = _record_orders(monkeypatch)
    monkeypatch.setattr(executor.config, "ARB_MAX_CONTRACTS", 1)
    result = executor.execute_matched_opportunity(
        _FakeMatchedGame(), _opportunity(0.14, 0.745), RiskManager(), 10.0)
    assert [o[3] for o in sent] == [1, 1]
    assert result["status"] == "complete" and result["contracts"] == 1


def _parallel_setup(monkeypatch, kalshi_fill=None, poly_fill=None):
    _stub_recheck(monkeypatch, kalshi_ask=0.14, poly_ask=0.745)
    sent = _record_orders(monkeypatch, kalshi_fill=kalshi_fill, poly_fill=poly_fill)
    monkeypatch.setattr(executor.config, "ARB_MAX_CONTRACTS", 1)
    monkeypatch.setattr(executor.config, "ARB_PARALLEL_LEGS", True)
    unwinds = []
    monkeypatch.setattr(executor, "_resolve_via_unwind",
                        lambda row, **k: unwinds.append((k["platform"], k["held_count"])))
    return sent, unwinds


def test_parallel_legs_both_filled(monkeypatch):
    sent, unwinds = _parallel_setup(monkeypatch)
    rm = RiskManager()
    r = executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.14, 0.745), rm, 10.0)
    assert sorted(o[0] for o in sent) == ["kalshi", "polymarket_us"] and all(o[3] == 1 for o in sent)
    assert r["status"] == "complete" and not unwinds and rm.open_position_count == 0


def test_parallel_legs_only_polymarket_filled_sells_it_back(monkeypatch):
    sent, unwinds = _parallel_setup(monkeypatch, kalshi_fill=0)
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.14, 0.745),
                                             RiskManager(), 10.0)
    assert unwinds == [("polymarket_us", 1)]


def test_parallel_legs_only_kalshi_filled_sells_it_back(monkeypatch):
    sent, unwinds = _parallel_setup(monkeypatch, poly_fill=0)
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.14, 0.745),
                                             RiskManager(), 10.0)
    assert unwinds == [("kalshi", 1)]


def test_parallel_legs_neither_filled_releases_for_retry(monkeypatch):
    sent, unwinds = _parallel_setup(monkeypatch, kalshi_fill=0, poly_fill=0)
    released = []
    monkeypatch.setattr(executor.db, "release_arb_fill_after_miss", lambda row: released.append(row))
    rm = RiskManager()
    r = executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.14, 0.745), rm, 10.0)
    assert r is None and released and not unwinds and rm.open_position_count == 0


def test_slippage_budget_goes_to_the_polymarket_leg_first(monkeypatch):
    # Kalshi 0.40 + Polymarket 0.50: room for some slippage but not 5c on both
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    sent = _record_orders(monkeypatch, slippage_cents=2)
    monkeypatch.setattr(executor.config, "ARB_KALSHI_SLIPPAGE_CENTS", 0)
    monkeypatch.setattr(executor.config, "ARB_POLY_SLIPPAGE_CENTS", 4)
    executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.40, 0.50),
                                         RiskManager(), 10.0)
    k = next(o for o in sent if o[0] == "kalshi")
    p = next(o for o in sent if o[0] == "polymarket_us")
    assert k[2] == 0.40                       # Kalshi at its ask: it fills anyway
    assert p[2] > 0.50                        # Polymarket gets the room
    from bot import arb_scanner
    fee = arb_scanner.compute_mlb_fees(k[2], p[2])
    assert 1.0 - k[2] - p[2] - fee > executor.config.MIN_ARB_EDGE   # still a locked edge


def test_kept_alive_connections_are_shared_and_never_closed(monkeypatch):
    monkeypatch.setattr(executor.config, "KEEP_ALIVE_CONNECTIONS", True)
    monkeypatch.setattr(executor, "_KALSHI_SESSION", None)
    a, b = executor._http(), executor._http()
    assert a is b and a is not executor.requests
    closed = []
    shared = type("C", (), {"close": lambda self: closed.append(1)})()
    other = type("C", (), {"close": lambda self: closed.append(2)})()
    monkeypatch.setattr(executor, "_PM_SHARED", shared)
    executor._pm_release(shared)
    executor._pm_release(other)
    assert closed == [2]
    monkeypatch.setattr(executor.config, "KEEP_ALIVE_CONNECTIONS", False)
    assert executor._http() is executor.requests


def test_parallel_attempt_logs_liquidity(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _stub_recheck(monkeypatch, kalshi_ask=0.14, poly_ask=0.745)
    _record_orders(monkeypatch, poly_fill=0)
    monkeypatch.setattr(executor.config, "ARB_MAX_CONTRACTS", 1)
    monkeypatch.setattr(executor.config, "ARB_PARALLEL_LEGS", True)
    monkeypatch.setattr(executor, "_resolve_via_unwind", lambda row, **k: None)
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.14, 0.745),
                                             RiskManager(), 10.0)
    import json
    import os
    folder = os.path.dirname(os.path.abspath(executor.config.DB_PATH))
    from pathlib import Path
    recs = [json.loads(l) for f in Path(folder).glob("arb_attempts_*.jsonl")
            for l in f.read_text().splitlines()]
    assert len(recs) == 1
    r = recs[0]
    assert r["kalshi_filled"] == 1 and r["poly_filled"] == 0
    assert "kalshi_size" in r and "poly_size" in r and r["kalshi_ask"] == 0.14
    # each venue's round trip on its first send is logged (2026-10-24)
    assert set(r["leg_s"]) == {"kalshi", "polymarket"}
    assert all(v >= 0 for v in r["leg_s"].values())


def test_kalshi_4xx_is_a_rejection_not_unknown_state(monkeypatch):
    class _Resp:
        status_code = 400
        text = '{"error": {"code": "invalid_parameters"}}'
        def raise_for_status(self): raise AssertionError("should not get here")
    monkeypatch.setattr(executor.requests, "post", lambda *a, **k: _Resp())
    monkeypatch.setattr(executor.kalshi_auth, "auth_headers", lambda *a: {})
    with pytest.raises(executor.OrderRejected) as e:
        executor._place_kalshi_order("T", "yes", 0.23, 0.23, count=1)
    assert "invalid_parameters" in str(e.value)


def test_parallel_kalshi_rejection_with_no_polymarket_fill_is_a_clean_miss(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.14, poly_ask=0.745)
    _record_orders(monkeypatch, poly_fill=0)
    def rejected(*a, **k):
        raise executor.OrderRejected("400 bad request")
    monkeypatch.setattr(executor, "_place_kalshi_order", rejected)
    monkeypatch.setattr(executor.config, "ARB_MAX_CONTRACTS", 1)
    monkeypatch.setattr(executor.config, "ARB_PARALLEL_LEGS", True)
    released, naked = [], []
    monkeypatch.setattr(executor.db, "release_arb_fill_after_miss", lambda row: released.append(row))
    monkeypatch.setattr(executor, "_record_naked_position", lambda *a, **k: naked.append(1))
    rm = RiskManager()
    r = executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.14, 0.745), rm, 10.0)
    assert r is None and released and not naked and rm.open_position_count == 0


def _seq_orders(monkeypatch, kalshi_fills, poly_fills):
    """Fake venues that fill per call from the given sequences."""
    sent = []
    kf, pf = iter(kalshi_fills), iter(poly_fills)

    def k(ticker, side, price, size, *, reduce_only=False, count=None, **kw):
        got = next(kf)
        sent.append(("kalshi", price, got))
        return {"status": "filled" if got else "unfilled", "fill_price": price if got else None,
                "fill_count": float(got)}

    def pm(slug, side, price, size, count=None):
        got = next(pf)
        sent.append(("polymarket_us", price, got))
        return {"status": "filled" if got else "unfilled", "fill_price": price if got else None,
                "fill_count": float(got)}
    monkeypatch.setattr(executor, "_place_kalshi_order", k)
    monkeypatch.setattr(executor, "_place_polymarket_order", pm)
    monkeypatch.setattr(executor.config, "DRY_RUN", False)
    monkeypatch.setattr(executor.config, "ARB_MAX_SLIPPAGE_CENTS", 0)
    monkeypatch.setattr(executor.config, "ARB_MAX_CONTRACTS", 1)
    monkeypatch.setattr(executor.config, "ARB_PARALLEL_LEGS", True)
    unwinds = []
    monkeypatch.setattr(executor, "_resolve_via_unwind",
                        lambda row, **kw: unwinds.append(kw["platform"]))
    return sent, unwinds


def test_polymarket_retry_fills_before_any_sell_back(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    sent, unwinds = _seq_orders(monkeypatch, [1], [0, 0, 1])
    monkeypatch.setattr(executor.config, "ARB_LEG_RETRIES", 3)
    r = executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.40, 0.50),
                                             RiskManager(), 10.0)
    assert r["status"] == "complete" and not unwinds
    pm_prices = [p for v, p, g in sent if v == "polymarket_us"]
    assert len(pm_prices) == 3 and pm_prices[1] >= pm_prices[0]   # retries may pay up
    from bot import arb_scanner
    assert 1 - 0.40 - pm_prices[1] - arb_scanner.compute_mlb_fees(0.40, pm_prices[1]) >= -0.01 - 1e-9


def test_polymarket_retries_exhausted_then_kalshi_is_sold_back(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    sent, unwinds = _seq_orders(monkeypatch, [1], [0, 0, 0, 0])
    monkeypatch.setattr(executor.config, "ARB_LEG_RETRIES", 3)
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.40, 0.50),
                                             RiskManager(), 10.0)
    assert sum(1 for v, *_ in sent if v == "polymarket_us") == 4 and unwinds == ["kalshi"]


def test_pm_first_miss_never_sends_kalshi(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    sent, unwinds = _seq_orders(monkeypatch, [], [0])
    monkeypatch.setattr(executor.config, "ARB_LEG_MODE", "pm_first")
    monkeypatch.setattr(executor.db, "release_arb_fill_after_miss", lambda row: None)
    r = executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.40, 0.50),
                                             RiskManager(), 10.0)
    assert r is None and [v for v, *_ in sent] == ["polymarket_us"] and not unwinds


def test_pm_first_fill_then_kalshi_retry_completes(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    sent, unwinds = _seq_orders(monkeypatch, [0, 1], [1])
    monkeypatch.setattr(executor.config, "ARB_LEG_MODE", "pm_first")
    monkeypatch.setattr(executor.config, "ARB_LEG_RETRIES", 2)
    r = executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.40, 0.50),
                                             RiskManager(), 10.0)
    assert r["status"] == "complete" and not unwinds
    assert [v for v, *_ in sent] == ["polymarket_us", "kalshi", "kalshi"]


def test_retry_cap_never_goes_below_the_floor():
    from bot import arb_scanner
    fee = arb_scanner.compute_mlb_fees
    cap = executor._retry_cap(0.40, fee, floor=-0.01, kalshi_leg=False, step=0.005, start=0.50)
    assert cap is not None and 1 - 0.40 - cap - fee(0.40, cap) >= -0.01 - 1e-9
    assert 1 - 0.40 - (cap + 0.005) - fee(0.40, cap + 0.005) < -0.01
    assert executor._retry_cap(0.40, fee, floor=0.5, kalshi_leg=False, step=0.005, start=0.5) is None


def _order(state, cum, avg="0.0000", intent="ORDER_INTENT_BUY_LONG"):
    return {"id": "o1", "state": state, "cumQuantity": cum, "leavesQuantity": 0 if state != "ORDER_STATE_NEW" else 1,
            "avgPx": {"value": avg}, "intent": intent}


def test_sync_final_result_reads_the_last_execution():
    # live shape 2026-10-12: NEW then EXPIRED, each carrying the order record
    resp = {"id": "o1", "executions": [{"type": "EXECUTION_TYPE_NEW", "order": _order("ORDER_STATE_NEW", 0)},
                                       {"type": "EXECUTION_TYPE_EXPIRED", "order": _order("ORDER_STATE_EXPIRED", 0)}]}
    r = executor._sync_final_result(resp, 1)
    assert r["status"] == "unfilled" and r["final"] is True
    filled = {"executions": [{"order": _order("ORDER_STATE_FILLED", 1, "0.7700", "ORDER_INTENT_BUY_SHORT")}]}
    r = executor._sync_final_result(filled, 1)
    assert r["status"] == "filled" and r["fill_price"] == 0.23        # short reported in long terms
    assert executor._sync_final_result({"executions": [{"order": _order("ORDER_STATE_NEW", 0)}]}, 1) is None
    assert executor._sync_final_result({"executions": []}, 1) is None


class _RestClient:
    def __init__(self, states):
        self.states, self.cancelled, self.created = list(states), [], []
        self.orders = self
    def create(self, body):
        self.created.append(body)
        return {"id": "o1", "executions": [{"order": _order("ORDER_STATE_NEW", 0)}]}
    def retrieve(self, oid):
        st = self.states.pop(0) if self.states else "ORDER_STATE_NEW"
        return {"order": _order(st, 1 if st == "ORDER_STATE_FILLED" else 0, "0.4500")}
    def cancel(self, oid, params):
        self.cancelled.append(oid)
    def close(self):
        pass


def test_resting_order_fill_is_caught(monkeypatch):
    c = _RestClient(["ORDER_STATE_NEW", "ORDER_STATE_FILLED"])
    monkeypatch.setattr(executor, "_polymarket_client", lambda: c)
    monkeypatch.setattr(executor.time, "sleep", lambda s: None)
    r = executor._place_polymarket_resting("S", "long", 0.45, 1, 2.0)
    assert r["status"] == "filled" and r["fill_count"] == 1
    assert c.created[0]["tif"] == "TIME_IN_FORCE_GOOD_TILL_DATE" and c.created[0]["goodTillTime"].endswith("Z")


def test_resting_order_expiry_is_a_clean_miss(monkeypatch):
    c = _RestClient(["ORDER_STATE_NEW", "ORDER_STATE_EXPIRED"])
    monkeypatch.setattr(executor, "_polymarket_client", lambda: c)
    monkeypatch.setattr(executor.time, "sleep", lambda s: None)
    r = executor._place_polymarket_resting("S", "long", 0.45, 1, 2.0)
    assert r["status"] == "unfilled" and not c.cancelled


def test_resting_order_that_never_resolves_is_cancelled_then_unknown(monkeypatch):
    c = _RestClient([])                        # stays NEW forever
    monkeypatch.setattr(executor, "_polymarket_client", lambda: c)
    clock = [1000.0]
    monkeypatch.setattr(executor.time, "time", lambda: clock[0])
    monkeypatch.setattr(executor.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    r = executor._place_polymarket_resting("S", "long", 0.45, 1, 2.0)
    assert c.cancelled == ["o1"] and r["status"] == "unknown"


def test_ab_mode_picks_one_of_the_configured_orders(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    seen = set()
    for _ in range(20):
        sent, unwinds = _seq_orders(monkeypatch, [1], [1])
        monkeypatch.setattr(executor.config, "ARB_LEG_MODE", "ab")
        monkeypatch.setattr(executor.config, "ARB_AB_MODES", "parallel,pm_first")
        r = executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.40, 0.50),
                                                 RiskManager(), 10.0)
        assert r["status"] == "complete"
        seen.add(tuple(v for v, *_ in sent))
    assert {("polymarket_us", "kalshi")} <= seen       # pm_first order seen
    assert len(seen) >= 1


def test_pm_rest_mode_uses_the_resting_order_then_kalshi(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    sent, unwinds = _seq_orders(monkeypatch, [1], [])
    monkeypatch.setattr(executor.config, "ARB_LEG_MODE", "pm_rest")
    rested = []
    monkeypatch.setattr(executor, "_place_polymarket_resting",
                        lambda slug, side, price, count, secs: rested.append(secs) or
                        {"status": "filled", "fill_count": 1.0, "fill_price": price})
    r = executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.40, 0.50),
                                             RiskManager(), 10.0)
    assert r["status"] == "complete" and rested == [executor.config.PM_REST_SECONDS]
    assert [v for v, *_ in sent] == ["kalshi"]


def test_parallel_polymarket_only_fill_retries_kalshi_before_selling_back(monkeypatch):
    # seen live 2026-10-12: parallel mode sold Polymarket back with 0 Kalshi retries
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    sent, unwinds = _seq_orders(monkeypatch, [0, 1], [1])
    monkeypatch.setattr(executor.config, "ARB_LEG_MODE", "parallel")
    monkeypatch.setattr(executor.config, "ARB_LEG_RETRIES", 2)
    r = executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.40, 0.50),
                                             RiskManager(), 10.0)
    assert r["status"] == "complete" and not unwinds
    assert sum(1 for v, *_ in sent if v == "kalshi") == 2


def test_claim_market_allows_one_real_trade_per_market_at_a_time():
    assert executor.claim_market("g1")
    assert not executor.claim_market("g1")
    assert executor.claim_market("g2")
    executor.release_market("g1")
    assert executor.claim_market("g1")
    executor.release_market("g1"); executor.release_market("g2")


def _rest_orders(monkeypatch, poly_fills):
    pf = iter(poly_fills)
    calls = []
    def rest(slug, side, price, count, seconds):
        got = next(pf); calls.append(("rest", price, got))
        return {"status": "filled" if got else "unfilled", "fill_price": price if got else None,
                "fill_count": float(got)}
    monkeypatch.setattr(executor, "_place_polymarket_resting", rest)
    return calls


def test_k_rest_sends_kalshi_first_then_rests_polymarket(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    sent, unwinds = _seq_orders(monkeypatch, [1], [])
    rests = _rest_orders(monkeypatch, [1])
    monkeypatch.setattr(executor.config, "ARB_LEG_MODE", "k_rest")
    r = executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.40, 0.50),
                                             RiskManager(), 10.0)
    assert r["status"] == "complete" and not unwinds
    assert [v for v, *_ in sent] == ["kalshi"] and len(rests) == 1


def test_k_rest_kalshi_miss_never_touches_polymarket(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    sent, unwinds = _seq_orders(monkeypatch, [0], [])
    rests = _rest_orders(monkeypatch, [])
    monkeypatch.setattr(executor.config, "ARB_LEG_MODE", "k_rest")
    monkeypatch.setattr(executor.db, "release_arb_fill_after_miss", lambda row: None)
    r = executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.40, 0.50),
                                             RiskManager(), 10.0)
    assert r is None and not rests and not unwinds


def test_k_rest_polymarket_never_fills_sells_kalshi_back(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    sent, unwinds = _seq_orders(monkeypatch, [1], [0, 0])
    _rest_orders(monkeypatch, [0])
    monkeypatch.setattr(executor.config, "ARB_LEG_MODE", "k_rest")
    monkeypatch.setattr(executor.config, "ARB_LEG_RETRIES", 2)
    with pytest.raises(executor.LegFailure):
        executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.40, 0.50),
                                             RiskManager(), 10.0)
    assert unwinds == ["kalshi"]


def test_fast_path_skips_a_polymarket_market_that_is_not_open(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    sent, unwinds = _seq_orders(monkeypatch, [], [])
    q = {"kalshi_ask": 0.40, "kalshi_size": 50, "poly_ask": 0.50, "poly_size": 50,
         "poly_state": "MARKET_STATE_HALTED"}
    r = executor.execute_matched_opportunity(_FakeMatchedGame(), _opportunity(0.40, 0.50),
                                             RiskManager(), 10.0, live_quotes=lambda: q)
    assert r is None and not sent


def test_fast_path_skips_a_polymarket_market_the_account_already_holds(monkeypatch):
    _stub_recheck(monkeypatch, kalshi_ask=0.40, poly_ask=0.50)
    sent, unwinds = _seq_orders(monkeypatch, [], [])
    opp = _opportunity(0.40, 0.50)
    monkeypatch.setattr(executor, "_PM_HELD", {opp["leg_2_ref"]})
    q = {"kalshi_ask": 0.40, "kalshi_size": 50, "poly_ask": 0.50, "poly_size": 50}
    r = executor.execute_matched_opportunity(_FakeMatchedGame(), opp, RiskManager(), 10.0,
                                             live_quotes=lambda: q)
    assert r is None and not sent


def test_refresh_polymarket_holdings_keeps_only_open_nonzero_positions(monkeypatch):
    class C:
        class portfolio:
            @staticmethod
            def positions(*a):
                return {"positions": {"a": {"netPosition": "-44"}, "b": {"netPosition": "0"},
                                      "c": {"netPosition": "3", "expired": True}}}
    monkeypatch.setattr(executor, "_polymarket_client", lambda: C())
    monkeypatch.setattr(executor, "_pm_release", lambda c: None)
    assert executor.refresh_polymarket_holdings() == 1
    assert executor.polymarket_slug_held("a") and not executor.polymarket_slug_held("b")
    monkeypatch.setattr(executor, "_PM_HELD", set())
