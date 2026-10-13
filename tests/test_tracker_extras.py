"""Underdog market CLV (bot/underdog_clv.py), arb-bot trade attribution
(bot/arb_sync.py) and the per-bet detail lookup (bot/account_sync.py)."""

import json

import pytest

from bot import account_sync as a, arb_sync, db, underdog_clv as uc


def test_interpolate_exact_between_and_outside():
    rungs = [(9.5, 0.80), (14.5, 0.55), (19.5, 0.30)]
    assert uc.interpolate(rungs, 14.5) == (0.55, "exact")
    p, how = uc.interpolate(rungs, 17.0)
    assert how == "interpolated" and p == pytest.approx(0.425)
    assert uc.interpolate(rungs, 25.5) is None


def test_player_rungs_match_names_loosely_but_exactly():
    ms = [{"ticker": "A", "yes_sub_title": "Michael Porter Jr.: 15+", "strike_type": "greater", "floor_strike": 14.5},
          {"ticker": "B", "yes_sub_title": "Michael Porter: 20+", "strike_type": "greater", "floor_strike": 19.5},
          {"ticker": "C", "yes_sub_title": "Jalen Duren: 10+", "strike_type": "greater", "floor_strike": 9.5}]
    assert [m["ticker"] for m in uc.player_rungs(ms, "Michael Porter Jr.")] == ["A", "B"]
    assert uc.player_rungs(ms, "Jalen Brunson") == []


def test_price_leg_without_a_comparable_series_is_no_market():
    leg = {"sport_id": "NFL", "stat": "fantasy_points", "line": 15.65, "choice": "higher", "scheduled_ts": 1}
    assert uc.price_leg(leg)["status"] == "no_market"


def test_price_leg_lower_side_and_interpolation(monkeypatch):
    markets = [{"ticker": "T1", "yes_sub_title": "Rhyne Howard: 15+", "strike_type": "greater", "floor_strike": 14.5},
               {"ticker": "T2", "yes_sub_title": "Rhyne Howard: 20+", "strike_type": "greater", "floor_strike": 19.5}]
    monkeypatch.setattr(uc, "_markets_around", lambda series, ts: markets)
    monkeypatch.setattr(uc.time, "sleep", lambda s: None)
    fair = {"T1": 0.70, "T2": 0.40}
    monkeypatch.setattr(uc.account_clv, "kalshi_price_at",
                        lambda t, ts: {"a_ask": fair[t] + 0.01, "b_ask": 1 - fair[t] + 0.01, "a_fair": fair[t]})
    leg = {"sport_id": "WNBA", "stat": "points", "player": "Rhyne Howard", "line": 17.0,
           "choice": "lower", "scheduled_ts": 1000}
    row = uc.price_leg(leg)
    assert row["status"] == "ok" and row["method"] == "interpolated"
    assert row["p"] == pytest.approx(1 - 0.55)


def test_attach_computes_leg_clv_and_market_ev():
    db.init_db()
    for i, p in enumerate((0.60, 0.55)):
        db.store_ud_leg_clv("e1", i, {"status": "ok", "p": p, "method": "exact"})
    rows = [{"venue": "underdog", "market": "e1", "multiplier": 3.5, "cost": 10.0,
             "legs": [{"decimal_price": 1.9}, {"decimal_price": 1.9}]}]
    uc.attach(rows)
    r = rows[0]
    assert r["market_ev"] == pytest.approx(3.5 * 0.60 * 0.55 - 1)
    assert r["legs"][0]["leg_clv"] == pytest.approx(0.60 - (1 / 1.9) / (2 / 1.9))
    assert uc.leg_summary(rows)["legs_beating_underdog"] == 2


def _bot_row(venue, market, pnl):
    return {"venue": venue, "market": market, "origin": "bot", "status": "settled", "pnl": pnl}


def test_arb_pnl_is_credited_once_per_market_and_only_for_filled_legs():
    db.init_db()
    db.upsert_arb_rows(trades=[
        {"trade_id": "server:1", "ts": 1.0, "game_key": "nflspread|2026-10-12|bills@rams|rams+2.5", "source": "live_detector",
         "kalshi_ref": "K1", "poly_ref": "P1", "leg_1_price": 0.4, "leg_2_price": 0.55, "size_dollars": 1,
         "status": "naked_kalshi", "resolved_ts": 2.0},
        {"trade_id": "server:2", "ts": 3.0, "game_key": "nflspread|2026-10-12|bills@rams|rams+2.5#miss2", "source": "live_detector",
         "kalshi_ref": "K1", "poly_ref": "P1", "leg_1_price": 0.4, "leg_2_price": 0.55, "size_dollars": 1,
         "status": "naked_kalshi", "resolved_ts": 4.0},
        {"trade_id": "server:3", "ts": 5.0, "game_key": "mlb|2026-10-12|CLE@TB", "source": "live_detector",
         "kalshi_ref": "K2", "poly_ref": "P2", "leg_1_price": 0.4, "leg_2_price": 0.55, "size_dollars": 1,
         "status": "unfilled", "resolved_ts": 6.0}])
    ledger = [_bot_row("kalshi", "K1", -0.04), _bot_row("polymarket_us", "P1", 5.0), _bot_row("kalshi", "K2", 9.0)]
    out = arb_sync.analyze(ledger)
    by = {t["trade_id"]: t for t in out["trades"]}
    assert by["server:1"]["pnl"] == pytest.approx(-0.04)      # Kalshi leg only (Polymarket never filled)
    assert by["server:2"]["pnl"] == 0.0                         # same market - not counted twice
    assert by["server:3"]["pnl"] == 0.0 and by["server:3"]["kalshi_leg"] is None
    assert out["trade_pnl"] == pytest.approx(-0.04) and out["one_leg"] == 2
    assert by["server:1"]["label"] == "bills@rams · rams+2.5"


def test_bet_detail_returns_fills_and_close():
    db.init_db()
    db.upsert_acct_rows(fills=[{"venue": "kalshi", "fill_id": "f1", "ts": 500.0, "market": "KXNFLGAME-26OCT12BUFLAR-BUF",
                               "event": "KXNFLGAME-26OCT12BUFLAR", "title": "Buffalo", "contract": "yes", "action": "buy",
                               "qty": 10.0, "price": 0.4, "fee": 0.1, "origin": "manual", "order_id": None}])
    db.store_acct_clv("kalshi", "KXNFLGAME-26OCT12BUFLAR-BUF", "ok", 1000.0, ref_ts=1000.0, price_ts=1000.0,
                      a_ask=0.46, b_ask=0.56, a_fair=0.45, b_fair=0.55)
    d = a.bet_detail("kalshi", "KXNFLGAME-26OCT12BUFLAR-BUF")
    assert len(d["fills"]) == 1 and d["close"]["kickoff_ts"] == 1000.0
    assert d["bet"]["clv_pts"] == pytest.approx(0.05)
    assert a.bet_detail("kalshi", "nope") is None
