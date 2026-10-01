"""
bot/paper_trade.py — a manual "what if I had actually traded this"
simulator, built 2026-09-14 after Michael asked for a way to simulate a
fake trading scenario against a real logged opportunity. DETECTION ONLY:
never places an order, just rechecks fresh prices and reports a
hypothetical fill — the exact recheck-decide-simulate pattern
bot/executor.py already uses for MLB moneyline, generalized to any
same-venue combo. Network calls are injected via the `fetch` param
(same pattern test_ev_executor.py uses), not monkeypatched deep into
kalshi_client.
"""

import json

import pytest

from bot import config, paper_trade


def test_kalshi_fee_coef_for_matches_each_sport_prefix():
    assert paper_trade.kalshi_fee_coef_for("mlb|2026-09-14|SF@STL") == config.KALSHI_FEE_COEF
    assert paper_trade.kalshi_fee_coef_for("cfb|2026-09-14|A@B") == config.KALSHI_CFB_FEE_COEF
    assert paper_trade.kalshi_fee_coef_for("nfl|2026-09-14|A@B") == config.KALSHI_NFL_FEE_COEF
    assert paper_trade.kalshi_fee_coef_for("nfl1hteamtotal|2026-09-14|A@B") == config.KALSHI_NFL_FEE_COEF
    assert paper_trade.kalshi_fee_coef_for(
        "tenniswtamatch|2026-09-14|a-b") == config.KALSHI_TENNIS_FEE_COEF
    assert paper_trade.kalshi_fee_coef_for(
        "tenniswtasetwinner|2026-09-14|a-b|1") == config.KALSHI_TENNIS_FEE_COEF


def test_kalshi_fee_coef_for_rejects_an_unknown_prefix():
    with pytest.raises(ValueError):
        paper_trade.kalshi_fee_coef_for("nba|2026-09-14|A@B")


def _combo(**overrides):
    combo = {
        "leg_1": "kalshi:A", "leg_1_ref": "T-A", "leg_1_price": 0.58,
        "leg_2": "kalshi:B", "leg_2_ref": "T-B", "leg_2_price": 0.37,
        "direction": "kalshi:A+kalshi:B", "net_edge": 0.033,
    }
    combo.update(overrides)
    return combo


def test_simulate_reports_a_fill_when_the_edge_survives_recheck():
    fetch = {"T-A": 0.58, "T-B": 0.37}.get
    result = paper_trade.simulate_same_venue_trade(
        "mlb|2026-09-14|SF@STL", _combo(), trade_size_dollars=100.0, fetch=fetch)
    assert result["outcome"] == "simulated_fill"
    assert result["recheck_net_edge"] > config.MIN_ARB_EDGE
    assert result["simulated_pnl"] == pytest.approx(
        result["recheck_net_edge"] * 100.0, abs=0.01)


def test_simulate_reports_edge_gone_when_the_price_moved_since_logging():
    # a fair recheck price - fees alone push this negative
    fetch = {"T-A": 0.48, "T-B": 0.52}.get
    result = paper_trade.simulate_same_venue_trade(
        "mlb|2026-09-14|SF@STL", _combo(), fetch=fetch)
    assert result["outcome"] == "edge_gone_on_recheck"
    assert "simulated_pnl" not in result  # never claim a fill that wouldn't happen


def test_simulate_reports_no_live_ask_when_a_leg_is_missing_on_recheck():
    fetch = {"T-A": 0.58, "T-B": None}.get
    result = paper_trade.simulate_same_venue_trade(
        "mlb|2026-09-14|SF@STL", _combo(), fetch=fetch)
    assert result["outcome"] == "no_live_ask_on_recheck"
    assert "recheck_net_edge" not in result


def test_simulate_never_calls_any_order_placement_function():
    """The module doesn't even import _place_*_order - a direct guard
    against this ever accidentally growing the ability to trade for real."""
    import inspect
    src = inspect.getsource(paper_trade)
    assert "_place_kalshi_order" not in src
    assert "_place_polymarket_order" not in src


def test_load_last_same_venue_combo_picks_the_most_recent_matching_record(tmp_path):
    path = tmp_path / "capture.jsonl"
    rows = [
        {"kind": "same_venue_open", "game_key": "mlb|2026-09-14|SF@STL",
         "leg_1_ref": "T-A", "leg_2_ref": "T-B", "leg_1_price": 0.58,
         "leg_2_price": 0.37, "direction": "kalshi:A+kalshi:B", "net_edge": 0.033},
        {"kind": "close", "game_key": "mlb|2026-09-14|SF@STL"},  # cross-venue - must be skipped
        {"kind": "same_venue_close", "game_key": "mlb|2026-09-14|SF@STL",
         "leg_1_ref": "T-A", "leg_2_ref": "T-B", "leg_1_price": 0.58,
         "leg_2_price": 0.32, "direction": "kalshi:A+kalshi:B", "net_edge": 0.0839},
        {"kind": "same_venue_open", "game_key": "mlb|2026-09-14|OTHER@GAME",
         "leg_1_ref": "X", "leg_2_ref": "Y"},
    ]
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")

    combo = paper_trade.load_last_same_venue_combo(str(path), "mlb|2026-09-14|SF@STL")
    assert combo["net_edge"] == 0.0839  # the LAST matching same-venue record, not the first


def test_load_last_same_venue_combo_returns_none_when_the_game_key_never_appears(tmp_path):
    path = tmp_path / "capture.jsonl"
    path.write_text(json.dumps({"kind": "same_venue_open", "game_key": "mlb|x|Y@Z"}) + "\n")
    assert paper_trade.load_last_same_venue_combo(str(path), "mlb|2026-09-14|SF@STL") is None
