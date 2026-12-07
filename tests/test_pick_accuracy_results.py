"""bot/pick_results.row (2026-12-06): one compact row per pick for the Pick'em results page."""
from bot import pick_results


def _p(**kw):
    p = {"ts": 1796500000.0, "start": 1796510000.0, "event_id": "nba:a@b", "game": "A @ B", "league": "NBA", "app": "underdog_std",
         "player": "X Y", "stat": "Points", "line": 8.5, "side": "over", "mult": 1.871, "be": 1.0, "p_best": .56, "p_exch": .57,
         "n_best": 3, "spread": .01, "edge": .048, "close_p": .55, "close_done": 1, "result": "win", "actual": 10.0, "books": {}}
    p.update(kw)
    return p


def test_row_kickoff_edge_result_and_filters():
    r = pick_results.row(_p())
    assert r["pay"] == 1.871 and r["r"] == 1 and r["x"] is None
    assert abs(r["k"] - (.55 * 1.871 - 1)) < 1e-4
    assert "all" in r["f"] and "bar" in r["f"] and "bar_exch" in r["f"]


def test_row_no_kickoff_price_and_void():
    r = pick_results.row(_p(close_done=0, result="void"))
    assert r["k"] is None and r["r"] is None and r["x"] == "void"
