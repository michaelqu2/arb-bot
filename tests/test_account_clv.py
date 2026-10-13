"""bot/account_clv.py - pure CLV math plus the price/kickoff parsers, fed
the real response shapes seen 2026-10-13."""

import pytest

from bot import account_clv as c, db


def _f(ts, contract, price, qty=10.0, action="buy", fee=0.0):
    return {"ts": ts, "contract": contract, "price": price, "qty": qty, "action": action, "fee": fee}


def test_pregame_bet_references_kickoff_and_ignores_live_adds():
    fills = [_f(100, "yes", 0.40), _f(200, "yes", 0.50), _f(1100, "yes", 0.90)]
    ref = c.bet_reference(fills, "yes", kickoff=1000)
    assert ref["kind"] == "pregame" and ref["ref_ts"] == 1000
    assert ref["qty"] == 20 and ref["entry"] == pytest.approx(0.45)


def test_live_bet_references_first_buy_plus_delay():
    ref = c.bet_reference([_f(1500, "long", 0.3), _f(1600, "long", 0.4)], "long", kickoff=1000)
    assert ref["kind"] == "live" and ref["ref_ts"] == 1500 + c.LIVE_DELAY_S


def test_no_kickoff_or_no_buys_means_no_clv():
    assert c.bet_reference([_f(1, "yes", 0.4)], "yes", None) is None
    assert c.bet_reference([_f(1, "no", 0.4)], "yes", 1000) is None


def test_clv_for_bet_uses_the_midpoint_of_your_side():
    ref = {"kind": "pregame", "entry": 0.40, "qty": 10, "cost": 4.0, "fees": 0.1}
    price = {"a_ask": 0.46, "b_ask": 0.56, "a_fair": 0.45, "b_fair": 0.55}
    yes = c.clv_for_bet(ref, True, price)
    assert yes["clv_pts"] == pytest.approx(0.05) and yes["clv_pct"] == pytest.approx(0.125)
    assert yes["clv_gross"] == pytest.approx(0.5) and yes["clv_fees"] == pytest.approx(0.1)
    assert yes["clv_ev"] == pytest.approx(10 * 0.45 - 4.0 - 0.1)
    no = c.clv_for_bet(ref, False, price)
    assert no["close_fair"] == pytest.approx(0.55) and no["close_ask"] == pytest.approx(0.56)


def test_kickoff_from_mlb_style_ticker_is_eastern_time():
    ts = c.kickoff_from_ticker("KXMLBGAME-26OCT122000CLETB-CLE")
    # Oct 12 2026 20:00 EDT = Oct 13 00:00 UTC
    assert ts == pytest.approx(1791849600)
    assert c.kickoff_from_ticker("KXNFLGAME-26OCT12BUFLAR") is None


def test_kalshi_event_drops_the_market_suffix():
    assert c.kalshi_event("KXNFLRSHATT-26OCT11DENLAC-LACOHAMPTON8-11") == "KXNFLRSHATT-26OCT11DENLAC"


def test_kalshi_price_at_reads_the_last_candle_at_or_before(monkeypatch):
    candles = {"candlesticks": [
        {"end_period_ts": 940, "yes_ask": {"close_dollars": "0.30"}, "yes_bid": {"close_dollars": "0.28"}},
        {"end_period_ts": 1000, "yes_ask": {"close_dollars": "0.42"}, "yes_bid": {"close_dollars": "0.40"}},
        {"end_period_ts": 1120, "yes_ask": {"close_dollars": "0.90"}, "yes_bid": {"close_dollars": "0.88"}},
    ]}
    monkeypatch.setattr(c, "_kalshi_get", lambda path, params: candles)
    p = c.kalshi_price_at("KXNFLGAME-26OCT12BUFLAR-BUF", 1000)
    assert p["ts"] == 1000 and p["a_ask"] == pytest.approx(0.42) and p["b_ask"] == pytest.approx(0.60)
    assert p["a_fair"] == pytest.approx(0.41) and p["b_fair"] == pytest.approx(0.59)


def test_kalshi_price_skips_candles_with_an_empty_book(monkeypatch):
    candles = {"candlesticks": [
        {"end_period_ts": 900, "yes_ask": {"close_dollars": "0.30"}, "yes_bid": {"close_dollars": "0.28"}},
        {"end_period_ts": 960, "yes_ask": {}, "yes_bid": {"close_dollars": "0.40"}},
    ]}
    monkeypatch.setattr(c, "_kalshi_get", lambda path, params: candles)
    assert c.kalshi_price_at("KXA-B-C", 1000)["a_ask"] == pytest.approx(0.30)


def test_pm_price_at_long_and_short_buy_prices(monkeypatch):
    hist = {"history": [{"timestamp": 990, "longPrice": 0.53, "shortPrice": 0.48},
                        {"timestamp": 1010, "longPrice": 0.9}]}
    monkeypatch.setattr(c, "_connect", lambda method, body: hist)
    p = c.pm_price_at("aec-x", 1000)
    assert p["a_ask"] == 0.53 and p["b_ask"] == 0.48
    assert p["a_fair"] == pytest.approx((0.53 + 0.52) / 2)


def test_summary_is_stake_weighted():
    rows = [
        {"clv_pts": 0.10, "clv_pct": 0.25, "clv_stake": 4.0, "clv_ev": 1.0, "clv_gross": 1.1, "clv_fees": 0.1, "clv_kind": "pregame",
         "status": "settled", "pnl": -4.0},
        {"clv_pts": -0.02, "clv_pct": -0.04, "clv_stake": 1.0, "clv_ev": -0.02, "clv_gross": 0.0, "clv_fees": 0.02, "clv_kind": "live",
         "status": "open", "pnl": None},
        {"clv_pts": None},
    ]
    s = c.clv_summary(rows)
    assert s["bets"] == 2 and s["beat_close"] == 1
    assert s["avg_clv_pts"] == pytest.approx((0.4 - 0.02) / 5)
    assert s["actual_pnl"] == -4.0 and s["finished_clv_ev"] == 1.0
    assert (s["pregame"], s["live"]) == (1, 1)


def test_attach_clv_end_to_end_from_stored_rows():
    db.init_db()
    fills = [{"venue": "kalshi", "market": "KXNFLGAME-26OCT12BUFLAR-BUF", "fill_id": "1", "ts": 500.0,
              "event": "KXNFLGAME-26OCT12BUFLAR", "title": "Buffalo", "contract": "yes",
              "action": "buy", "qty": 10.0, "price": 0.40, "fee": 0.1, "origin": "manual",
              "order_id": None}]
    db.store_acct_clv("kalshi", "KXNFLGAME-26OCT12BUFLAR-BUF", "ok", 1000.0, ref_ts=1000.0,
                      price_ts=1000.0, a_ask=0.46, b_ask=0.56, a_fair=0.45, b_fair=0.55)
    from bot import account_sync as a
    rows = a.build_ledger(fills, [])
    c.attach_clv(rows, fills, db.list_acct_clv())
    assert rows[0]["clv_pts"] == pytest.approx(0.05) and rows[0]["clv_kind"] == "pregame"
    assert c.clv_coverage(rows) == {"ok": 1}


def test_a_thin_close_is_left_out_not_trusted():
    db.init_db()
    fills = [{"venue": "polymarket_us", "market": "atc-fwc-arg-cpv-2026-07-03-exact-score-other",
              "fill_id": "1", "ts": 500.0, "event": "fwc-arg-cpv-2026-07-03", "title": "Yes",
              "contract": "long", "action": "buy", "qty": 10.0, "price": 0.28, "fee": 0.0,
              "origin": "manual", "order_id": None}]
    db.store_acct_clv("polymarket_us", fills[0]["market"], "ok", 1000.0, ref_ts=1000.0,
                      price_ts=1000.0, a_ask=0.605, b_ask=0.60, a_fair=0.50, b_fair=0.50)
    from bot import account_sync as a
    rows = a.build_ledger(fills, [])
    c.attach_clv(rows, fills, db.list_acct_clv())
    assert rows[0]["clv_pts"] is None and rows[0]["clv_status"] == "wide_spread"
