"""
live_report: pairing bot.live_detector's open/close event log into closed
windows vs ones still running when the log ends, and the printed summary.
"""

from bot import live_report


def _open(t, game_key, edge=0.05, flags=None):
    return {"t": t, "kind": "open", "game_key": game_key, "net_edge": edge,
           "flags": flags or [], "leg_1_price": 0.4, "leg_2_price": 0.4,
           "kalshi_ask_size": 500}


def _close(t, game_key, peak, duration, flags=None):
    return {"t": t, "kind": "close", "game_key": game_key, "net_edge": peak,
           "peak_edge": peak, "duration_s": duration, "flags": flags or [],
           "leg_1_price": 0.4, "leg_2_price": 0.4, "kalshi_ask_size": 500}


def test_summarize_pairs_a_simple_open_close():
    recs = [_open(100, "g1"), _close(135, "g1", peak=0.037, duration=35.0)]
    out = live_report.summarize(recs)
    assert len(out["closed"]) == 1
    assert out["closed"][0]["duration_s"] == 35.0
    assert out["still_open"] == []


def test_summarize_leaves_an_unmatched_open_as_still_open():
    recs = [_open(100, "g1", edge=0.06)]
    out = live_report.summarize(recs)
    assert out["closed"] == []
    assert len(out["still_open"]) == 1
    assert out["still_open"][0]["game_key"] == "g1"
    assert out["still_open"][0]["duration_so_far_s"] == 0.0  # last_t == open t


def test_still_open_duration_uses_the_latest_timestamp_seen():
    recs = [_open(100, "g1"), {"t": 140, "kind": "open", "game_key": "g2"}]
    out = live_report.summarize(recs)
    g1 = next(w for w in out["still_open"] if w["game_key"] == "g1")
    assert g1["duration_so_far_s"] == 40.0  # 140 - 100


def test_summarize_handles_two_separate_windows_for_the_same_game():
    recs = [
        _open(0, "g1"), _close(10, "g1", peak=0.04, duration=10.0),
        _open(50, "g1"), _close(55, "g1", peak=0.05, duration=5.0),
    ]
    out = live_report.summarize(recs)
    assert len(out["closed"]) == 2
    assert out["still_open"] == []


def test_multiple_games_interleaved_are_kept_separate():
    recs = [
        _open(0, "g1"), _open(1, "g2"),
        _close(10, "g1", peak=0.04, duration=10.0),
        _close(20, "g2", peak=0.09, duration=19.0),
    ]
    out = live_report.summarize(recs)
    keys = {w["game_key"] for w in out["closed"]}
    assert keys == {"g1", "g2"}


def test_summarize_empty_input():
    out = live_report.summarize([])
    assert out["closed"] == [] and out["still_open"] == []


def test_records_without_game_key_are_ignored():
    recs = [{"t": 1.0, "kind": "open"}]  # malformed / unrelated record
    out = live_report.summarize(recs)
    assert out["closed"] == [] and out["still_open"] == []


# --- format_report --------------------------------------------------------

def test_format_report_handles_no_windows_at_all():
    text = live_report.format_report(live_report.summarize([]))
    assert "no windows ever opened" in text


def test_format_report_shows_closed_windows_sorted_by_peak():
    recs = [
        _open(0, "small"), _close(5, "small", peak=0.04, duration=5.0),
        _open(10, "big"), _close(40, "big", peak=0.15, duration=30.0),
    ]
    text = live_report.format_report(live_report.summarize(recs))
    assert "biggest window: big" in text
    # "big" (peak 0.15) should be listed before "small" (peak 0.04)
    assert text.index("big") < text.index("small")


def test_format_report_flags_still_open_windows_separately():
    recs = [_open(0, "g1", edge=0.09)]
    text = live_report.format_report(live_report.summarize(recs))
    assert "still open when the log ends" in text
    assert "g1" in text


def test_format_report_marks_flagged_games():
    recs = [_open(0, "g1"),
           _close(5, "g1", peak=0.04, duration=5.0, flags=["DISAGREEMENT x"])]
    text = live_report.format_report(live_report.summarize(recs))
    assert "[FLAGGED]" in text
