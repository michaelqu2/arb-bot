import pytest

from bot import config, executor, kalshi_combo, kalshi_internal
from bot.risk_manager import RiskManager


def _mkt(yes_ask=None, no_ask=None, yes_size=10, no_size=10, status="active"):
    return {"yes_ask": yes_ask, "no_ask": no_ask, "status": status,
            "raw": {"yes_ask_size_fp": str(yes_size), "yes_bid_size_fp": str(no_size)}}


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(config, "KALSHI_COMBO_LIVE", True)
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "KALSHI_COMBO_MIN_EDGE", 0.01)
    monkeypatch.setattr(config, "KALSHI_COMBO_COOLDOWN_S", 60)
    monkeypatch.setattr(config, "KALSHI_COMBO_MAX_TRIES_PER_GAME", 10)
    calls = {"unwind": [], "naked": []}
    monkeypatch.setattr(executor, "_resolve_via_unwind",
                        lambda row, **kw: calls["unwind"].append(kw))
    monkeypatch.setattr(executor, "_record_naked_position",
                        lambda pair, **kw: calls["naked"].append(kw) or 7)
    return calls


def _trader(markets, results, held=(), clock=None):
    sent = []

    def place(ticker, side, price, size, count=None, **kw):
        sent.append((ticker, side, price, count))
        r = results[ticker]
        if isinstance(r, Exception):
            raise r
        return {"fill_count": r, "fill_price": price}

    rm = RiskManager(max_trade_size_dollars=2, max_daily_loss_dollars=5, max_concurrent_positions=3)
    def quote(tk, side):
        m = markets[tk]
        px = m["yes_ask"] if side == "yes" else m["no_ask"]
        key = "yes_ask_size_fp" if side == "yes" else "yes_bid_size_fp"
        return (px, float(m["raw"][key])) if px is not None else None

    t = kalshi_combo.KalshiComboTrader(rm, place_order=place, held_tickers=lambda: list(held),
                                       now=clock or (lambda: 1_000_000.0), book_quote=quote)
    return t, sent, rm


A, B = "KXNCAAFGAME-26OCT17NDBYU-ND", "KXNCAAFSPREAD-26OCT17NDBYU-ND2"


def test_pair_edge_matches_fee_formula():
    e = kalshi_combo.pair_edge(0.65, 0.30, 0.07)
    assert e == pytest.approx(1 - 0.95 - 0.07 * 0.65 * 0.35 - 0.07 * 0.30 * 0.70)


def test_both_fill_is_locked_and_nothing_sold(live):
    t, sent, rm = _trader({A: _mkt(yes_ask=0.60), B: _mkt(no_ask=0.30)}, {A: 1, B: 1})
    rec = t.try_pair("KXNCAAFSPREAD+ML", A, "YES", B, "NO", 0.07)
    assert rec["outcome"] == "locked"
    assert sorted(sent) == [(A, "yes", 0.60, 1), (B, "no", 0.30, 1)]
    assert live["unwind"] == [] and rm.open_position_count == 0 and rm.daily_loss == 0


def test_one_leg_is_sold_back_on_its_own_side(live):
    t, sent, rm = _trader({A: _mkt(yes_ask=0.60), B: _mkt(no_ask=0.30)}, {A: 0, B: 1})
    rec = t.try_pair("x", A, "YES", B, "NO", 0.07)
    assert rec["outcome"] == "one_leg_sold_back"
    (kw,) = live["unwind"]
    assert kw["ref"] == B and kw["held_side"] == "no" and kw["held_count"] == 1
    assert kw["entry_price"] == 0.30          # NO leg: booked at the limit


def test_yes_leg_sell_back_uses_the_real_fill_price(live):
    t, sent, rm = _trader({A: _mkt(yes_ask=0.60), B: _mkt(no_ask=0.30)}, {A: 1, B: 0})
    t._place_real = t._place
    t._place = lambda tk, side, price, size, count=None: (
        {"fill_count": 1, "fill_price": 0.57} if tk == A else {"fill_count": 0})
    t.try_pair("x", A, "YES", B, "NO", 0.07)
    (kw,) = live["unwind"]
    assert kw["ref"] == A and kw["entry_price"] == 0.57


def test_neither_fill_costs_nothing(live):
    t, sent, rm = _trader({A: _mkt(yes_ask=0.60), B: _mkt(no_ask=0.30)},
                          {A: 0, B: executor.OrderRejected("400")})
    assert t.try_pair("x", A, "YES", B, "NO", 0.07)["outcome"] == "neither"
    assert live["unwind"] == [] and live["naked"] == []


def test_unknown_state_alerts_and_sends_nothing_more(live):
    t, sent, rm = _trader({A: _mkt(yes_ask=0.60), B: _mkt(no_ask=0.30)},
                          {A: 1, B: TimeoutError("read timed out")})
    rec = t.try_pair("x", A, "YES", B, "NO", 0.07)
    assert rec["outcome"] == "unknown"
    assert live["unwind"] == [] and len(live["naked"]) == 2 and len(sent) == 2
    assert rm.open_position_count == 2


def test_fresh_price_without_edge_is_not_traded(live):
    t, sent, _ = _trader({A: _mkt(yes_ask=0.66), B: _mkt(no_ask=0.33)}, {A: 1, B: 1})
    assert t.try_pair("x", A, "YES", B, "NO", 0.07) is None and sent == []


def test_no_size_at_the_ask_is_not_traded(live):
    t, sent, _ = _trader({A: _mkt(yes_ask=0.60), B: _mkt(no_ask=0.30, no_size=0.5)}, {A: 1, B: 1})
    assert t.try_pair("x", A, "YES", B, "NO", 0.07) is None and sent == []


def test_held_market_is_skipped(live):
    t, sent, _ = _trader({A: _mkt(yes_ask=0.60), B: _mkt(no_ask=0.30)}, {A: 1, B: 1}, held=[B])
    assert t.try_pair("x", A, "YES", B, "NO", 0.07) is None and sent == []


def test_off_switch_and_dry_run_send_nothing(live, monkeypatch):
    t, sent, _ = _trader({A: _mkt(yes_ask=0.60), B: _mkt(no_ask=0.30)}, {A: 1, B: 1})
    monkeypatch.setattr(config, "KALSHI_COMBO_LIVE", False)
    assert t.try_pair("x", A, "YES", B, "NO", 0.07) is None
    monkeypatch.setattr(config, "KALSHI_COMBO_LIVE", True)
    monkeypatch.setattr(config, "DRY_RUN", True)
    assert t.try_pair("x", A, "YES", B, "NO", 0.07) is None
    assert sent == []


def test_cooldown_and_per_game_cap(live, monkeypatch):
    clock = [1_000_000.0]
    t, sent, _ = _trader({A: _mkt(yes_ask=0.60), B: _mkt(no_ask=0.30)}, {A: 0, B: 0},
                         clock=lambda: clock[0])
    assert t.try_pair("x", A, "YES", B, "NO", 0.07) is not None
    assert t.try_pair("x", A, "YES", B, "NO", 0.07) is None          # cooldown
    monkeypatch.setattr(config, "KALSHI_COMBO_MAX_TRIES_PER_GAME", 2)
    clock[0] += 61
    assert t.try_pair("x", A, "YES", B, "NO", 0.07) is not None
    clock[0] += 61
    assert t.try_pair("x", A, "YES", B, "NO", 0.07) is None          # game cap
    assert len(sent) == 4


def test_risk_manager_refusal_sends_nothing(live):
    t, sent, rm = _trader({A: _mkt(yes_ask=0.60), B: _mkt(no_ask=0.30)}, {A: 1, B: 1})
    rm.open_position_count = 3
    assert t.try_pair("x", A, "YES", B, "NO", 0.07) is None and sent == []


# ------------------------------------------------------------------ scanner
def _m(ticker, event, yes=None, no=None, floor=None, ysz=5, nsz=5):
    return {"ticker": ticker, "event_ticker": event, "strike_type": "greater",
            "floor_strike": floor, "yes_ask_dollars": yes, "no_ask_dollars": no,
            "yes_ask_size_fp": ysz, "yes_bid_size_fp": nsz}


def test_scan_pairs_moneyline_only_with_its_own_series():
    ev = "26OCT17NDBYU"
    books = {
        "KXNCAAFGAME": [_m(f"KXNCAAFGAME-{ev}-ND", f"KXNCAAFGAME-{ev}", yes=0.60)],
        "KXNCAAFSPREAD": [_m(f"KXNCAAFSPREAD-{ev}-ND2", f"KXNCAAFSPREAD-{ev}", no=0.30, floor=1.5)],
        # an F5 market sharing the suffix must not pair with a full-game spread
        "KXMLBF5": [_m(f"KXMLBF5-{ev}-ND", f"KXMLBF5-{ev}", yes=0.01)],
    }
    found, _ = kalshi_internal.scan(lambda series_ticker: books.get(series_ticker, []))
    kinds = {(r[1], r[2]) for r in found}
    assert ("KXNCAAFSPREAD+ML", f"KXNCAAFGAME-{ev}-ND") in kinds
    assert not any("KXMLBF5" in r[2] and "NCAAF" in r[5] for r in found)
    tr = kalshi_internal.tradeable(found)
    assert tr and tr[0][2] == f"KXNCAAFGAME-{ev}-ND" and tr[0][6] == "NO"


def test_scan_ladder_only_low_yes_with_high_no():
    ev = "KXNCAAFTOTAL-26OCT17AB"
    books = {"KXNCAAFTOTAL": [_m(f"{ev}-40", ev, yes=0.50, no=0.52, floor=40.5),
                              _m(f"{ev}-50", ev, yes=0.30, no=0.40, floor=50.5)]}
    found, best = kalshi_internal.scan(lambda series_ticker: books.get(series_ticker, []))
    pairs = {(r[2], r[5]) for r in best}
    assert pairs == {(f"{ev}-40", f"{ev}-50")}      # never YES(high) + NO(low)
    assert found and found[0][4] == 0.50 and found[0][7] == 0.40


def test_tradeable_needs_size_and_min_edge(monkeypatch):
    monkeypatch.setattr(config, "KALSHI_COMBO_MIN_EDGE", 0.01)
    kalshi_internal.SZ.update({"a": (5, 0), "b": (0, 0.5), "c": (0, 5)})
    rows = [(0.02, "k", "a", "YES", 0.5, "b", "NO", 0.4),     # b too thin
            (0.005, "k", "a", "YES", 0.5, "c", "NO", 0.4),    # under min edge
            (0.03, "k", "a", "YES", 0.5, "c", "NO", 0.4),
            (0.05, "k 3-way", "e", "YESx3", (0.3, 0.3, 0.3), "", "", "")]
    assert kalshi_internal.tradeable(rows) == [rows[2]]


def test_recheck_without_edge_is_logged_as_passed_on(live, monkeypatch):
    logged = []
    monkeypatch.setattr(kalshi_combo, "_log_attempt", logged.append)
    t, sent, _ = _trader({A: _mkt(yes_ask=0.66), B: _mkt(no_ask=0.33)}, {A: 1, B: 1})
    assert t.try_pair("x", A, "YES", B, "NO", 0.07) is None and sent == []
    (rec,) = logged
    assert rec["outcome"] == "passed_on" and rec["reason"].startswith("edge")
    assert rec["a_px"] == 0.66 and rec["b_px"] == 0.33


def test_orderbook_ask_inverts_the_other_sides_bid(monkeypatch):
    class R:
        def raise_for_status(self): pass
        def json(self):
            return {"orderbook_fp": {"no_dollars": [["0.40", "5"], ["0.45", "0.5"]],
                                     "yes_dollars": [["0.50", "3"]]}}
    class H:
        def get(self, *a, **k): return R()
    monkeypatch.setattr(executor, "_http", lambda: H())
    monkeypatch.setattr(kalshi_combo.kalshi_auth, "auth_headers", lambda *a: {})
    assert kalshi_combo._orderbook_ask("T", "yes") == 0.60      # 0.45 level is dust
    assert kalshi_combo._orderbook_ask("T", "no") == 0.50
    assert kalshi_combo._orderbook_quote("T", "yes") == (0.60, 5.0)
