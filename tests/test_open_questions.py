"""bot/open_questions.py: running results with ranges over games, and the status rule."""
from bot import open_questions as oq


def test_running_counts_games_and_ends_on_the_last_item():
    items = [(t, f"g{t % 10}", (1.0 if t % 3 else -1.0), 1.0) for t in range(200)]
    pts = oq.running(items)
    assert pts[-1]["n"] == 200 and pts[-1]["games"] == 10 and len(pts) <= oq.MAX_POINTS + 1
    assert [p["t"] for p in pts] == sorted(p["t"] for p in pts)


def test_status_needs_the_minimum_and_a_range_clear_of_zero():
    assert oq.status(None, 0, 10) == "early"
    assert oq.status({"m": .05, "lo": .01, "hi": .09}, 5, 10) == "early"
    assert oq.status({"m": .05, "lo": .01, "hi": .09}, 20, 10) == "holding"
    assert oq.status({"m": -.05, "lo": -.09, "hi": -.01}, 20, 10) == "failing"
    assert oq.status({"m": .01, "lo": -.03, "hi": .05}, 20, 10) == "unclear"
    assert oq.status({"m": .01, "lo": None, "hi": None}, 20, 10) == "early"
