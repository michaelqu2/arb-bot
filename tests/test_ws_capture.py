"""
Capture analysis. The metric that matters is transient vs sustained ask
moves — a jump that snaps back before a REST poll would catch it means the
quote isn't real depth you could have hit. That logic is pinned here.
"""

import json

from bot import ws_capture
from bot.ws_capture import _transient_moves, analyze, analyze_ticker


def _row(t, ask, qty=100, bid=None):
    return {"t": float(t), "ticker": "M", "event": "delta",
            "yes_ask_c": ask, "yes_ask_qty": qty, "yes_bid_c": bid, "seq": int(t)}


def test_transient_move_snaps_back_within_the_window():
    rows = [_row(0, 50), _row(1, 42), _row(3, 50)]  # 42 then back to 50 in 3s
    transient, sustained = _transient_moves(rows, window_s=6.0)
    assert (transient, sustained) == (1, 0)


def test_sustained_move_does_not_revert_in_the_window():
    # 50->42 at t=1, then back to 50 but not until t=10 (9s later, past the
    # 6s window) — so the 50->42 jump counts as sustained, and the 42->50
    # jump at t=10 never reverts either.
    rows = [_row(0, 50), _row(1, 42), _row(10, 50)]
    transient, sustained = _transient_moves(rows, window_s=6.0)
    assert (transient, sustained) == (0, 2)


def test_move_that_never_reverts_is_sustained():
    rows = [_row(0, 50), _row(1, 42), _row(2, 41), _row(3, 40)]
    transient, sustained = _transient_moves(rows, window_s=6.0)
    assert transient == 0
    assert sustained == 3


def test_none_asks_are_skipped_not_counted_as_moves():
    rows = [_row(0, 50), _row(1, None), _row(2, 50)]
    transient, sustained = _transient_moves(rows, window_s=6.0)
    assert (transient, sustained) == (0, 0)


def test_analyze_ticker_basic_stats():
    rows = [_row(0, 50, qty=200), _row(2, 48, qty=150),
            _row(4, 50, qty=200), _row(30, 55, qty=90)]
    s = analyze_ticker(rows)
    assert s["lines"] == 4
    assert s["span_s"] == 30.0
    assert s["ask_moves"] == 3          # 50->48, 48->50, 50->55
    assert s["ask_min_c"] == 48 and s["ask_max_c"] == 55
    assert s["depth_median"] == 175     # median of [90,150,200,200] = 175
    assert s["gap_max_s"] == 26.0       # the 4 -> 30 gap


def test_analyze_groups_by_ticker():
    recs = [
        {"t": 0.0, "ticker": "A", "yes_ask_c": 50, "yes_ask_qty": 10},
        {"t": 1.0, "ticker": "A", "yes_ask_c": 51, "yes_ask_qty": 10},
        {"t": 0.5, "ticker": "B", "yes_ask_c": 30, "yes_ask_qty": 5},
    ]
    out = analyze(recs)
    assert out["tickers"] == 2
    assert out["total_lines"] == 3
    assert out["per_ticker"]["A"]["ask_moves"] == 1
    assert out["per_ticker"]["B"]["ask_moves"] == 0


def test_load_skips_blank_and_malformed_lines(tmp_path):
    p = tmp_path / "c.jsonl"
    p.write_text(
        json.dumps({"t": 1.0, "ticker": "A"}) + "\n"
        "\n"
        "not json at all\n"
        + json.dumps({"t": 2.0, "ticker": "A"}) + "\n")
    assert len(ws_capture.load([str(p)])) == 2


def test_format_report_handles_a_dead_capture():
    recs = [{"t": 0.0, "ticker": "A", "yes_ask_c": 50, "yes_ask_qty": 1},
            {"t": 5.0, "ticker": "A", "yes_ask_c": 50, "yes_ask_qty": 1}]
    text = ws_capture.format_report(analyze(recs))
    assert "nothing moved" in text


def test_format_report_flags_fast_movers():
    recs = []
    for i in range(20):
        recs.append({"t": float(i), "ticker": "FAST",
                     "yes_ask_c": 50 + (i % 2), "yes_ask_qty": 500})
    text = ws_capture.format_report(analyze(recs))
    assert "fast movers" in text
    assert "FAST" in text
