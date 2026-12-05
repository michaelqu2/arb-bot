"""bot/pick_accuracy.py: shown edge vs edge at kickoff vs result, ranges counted per game."""
from bot import pick_accuracy as pa


def _p(game, edge, close, result, n_best=3, p=.55, ts=2e9):
    return {"event_id": game, "edge": edge, "close_p": close, "close_done": 1, "result": result, "n_best": n_best,
            "p_best": p, "mult": 1.0, "be": .5, "ts": ts, "p_exch": None}


def test_judge_kickoff_edge_and_result():
    ps = [_p(f"g{i}", .10, .52, "win" if i % 2 else "loss") for i in range(10)]
    j = pa.judge(ps)
    assert abs(j["shown"] - .10) < 1e-9
    assert abs(j["kick"]["m"] - .04) < 1e-9 and j["kick"]["lo"] is not None      # .52 / .5 - 1, 10 games -> a range
    assert abs(j["kept"] - .4) < 1e-9
    assert abs(j["result"]["m"] - 0.0) < 1e-9                                      # half won at 2x
    assert abs(j["said"] - .55) < 1e-9 and j["hit"] == .5


def test_old_nearby_kickoff_prices_are_not_used():
    j = pa.judge([_p("g", .06, .9, None, n_best=0, ts=pa.CLOSE_FIX_TS - 10)])
    assert j["kick"] is None


def test_bands_and_bars():
    assert [pa.band(x) for x in (.01, .03, .05, .08, .2)] == ["0-2%", "2-4%", "4-6%", "6-10%", "10%+"]
    assert pa.bar({"n_best": 3}) == .02 and pa.bar({"n_best": 1}) == .04 and pa.bar({"n_best": 0}) == .05
