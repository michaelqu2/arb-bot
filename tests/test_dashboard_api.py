"""
Tests for the JSON-serializing data functions bot/ev_bet_analysis.py added
for bot/dashboard.py (2026-09-22) - these must stay in agreement with the
existing _bucket()-based CLI report, and must never emit a value that
isn't valid JSON (float('inf') included bare, which json.dumps renders as
the non-standard token `Infinity` that browsers' JSON.parse rejects).
"""

import json

from bot import ev_bet_analysis as eba


def _resolved_fill(result="win", fair_prob=0.6, realized_pnl=5.0,
                   net_edge=0.1, size_dollars=2.0, ask=0.5,
                   closing_fair_prob=None, **extra):
    f = {"id": 1, "result": result, "fair_prob": fair_prob, "realized_pnl": realized_pnl,
        "net_edge": net_edge, "size_dollars": size_dollars, "ask": ask,
        "closing_fair_prob": closing_fair_prob}
    f.update(extra)
    return f


def test_bucket_summary_matches_bucket_aggregates():
    fills = [
        _resolved_fill(result="win", realized_pnl=5.0),
        _resolved_fill(result="loss", realized_pnl=-2.0, fair_prob=0.6),
    ]
    s = eba._bucket_summary(fills)
    assert s["n"] == 2
    assert s["wins"] == 1
    assert s["losses"] == 1
    assert s["realized_pnl"] == 3.0
    assert s["win_rate"] == 0.5


def test_bucket_summary_empty_is_zeroed_not_an_error():
    s = eba._bucket_summary([])
    assert s["n"] == 0
    assert s["win_rate"] is None
    assert s["ci"] is None
    assert s["clv"] is None


def test_bucket_summary_ci_verdict_reflects_sign():
    # All-win, all-positive-pnl fills -> CI entirely above zero.
    fills = [_resolved_fill(result="win", realized_pnl=v) for v in (4.0, 5.0, 6.0)]
    s = eba._bucket_summary(fills)
    assert s["ci"]["verdict"] == "positive"
    assert s["ci"]["small_sample"] is True  # n=3 < 30


def test_bucket_summary_clv_split_by_direction():
    fills = [
        _resolved_fill(result="win", fair_prob=0.40, closing_fair_prob=0.50),  # +CLV, win
        _resolved_fill(result="loss", fair_prob=0.50, closing_fair_prob=0.40),  # -CLV, loss
    ]
    s = eba._bucket_summary(fills)
    clv = s["clv"]
    assert clv["n"] == 2
    assert clv["positive"]["n"] == 1 and clv["positive"]["wins"] == 1
    assert clv["negative"]["n"] == 1 and clv["negative"]["wins"] == 0


def test_bucket_rows_sanitizes_infinity_to_none_for_json_safety():
    fills = [_resolved_fill(net_edge=0.30, realized_pnl=1.0)]
    rows = eba._bucket_rows(fills, "net_edge", [(0.25, float("inf"))])
    assert len(rows) == 1
    assert rows[0]["hi"] is None  # NOT float('inf')
    # must round-trip through real JSON encoding with no bare Infinity/NaN token
    text = json.dumps(rows)
    assert "Infinity" not in text
    assert "NaN" not in text


def test_bucket_rows_skips_empty_buckets():
    fills = [_resolved_fill(net_edge=0.30)]
    rows = eba._bucket_rows(fills, "net_edge", [(0.02, 0.05), (0.25, 0.50)])
    assert len(rows) == 1
    assert rows[0]["lo"] == 0.25


def test_fill_row_has_no_venue_key_since_resolved_fills_dont_select_it():
    # db.list_resolved_ev_fills()'s own SELECT never includes `venue` -
    # _fill_row() must not KeyError reading it (a real gap caught building
    # this feature, before it ever reached the dashboard).
    f = _resolved_fill(id=1, ts=100.0, match_key="mlb|x", outcome="cover",
                       family="spread", sport="mlb", dry_run=0)
    row = eba._fill_row(f)
    assert "venue" not in row
    assert row["match_key"] == "mlb|x"
    assert row["dry_run"] is False


def test_open_position_row_shape():
    f = {"match_key": "nfl|x", "outcome": "cover", "venue": "kalshi",
        "size_dollars": 5.0, "fair_prob": 0.55, "net_edge": 0.06,
        "source": "live", "ts": 0.0}
    row = eba._open_position_row(f)
    assert row["match_key"] == "nfl|x"
    assert row["venue"] == "kalshi"
    assert row["age_hours"] > 0


def test_api_data_is_valid_json_with_empty_db(monkeypatch):
    """End-to-end smoke test: api_data() against an empty DB must not
    crash and must produce genuinely parseable JSON (no bare Infinity/NaN,
    no missing keys the frontend's index.html expects)."""
    monkeypatch.setattr(eba.db, "list_resolved_ev_fills", lambda: [])
    monkeypatch.setattr(eba.db, "list_open_ev_fills", lambda: [])
    monkeypatch.setattr(eba.db, "list_dynamic_params", lambda: [])
    monkeypatch.setattr(eba.db, "today_ev_stake_dollars", lambda: 0.0)

    data = eba.api_data()
    text = json.dumps(data, default=str)
    assert "Infinity" not in text
    assert "NaN" not in text
    parsed = json.loads(text)
    for key in ("health", "dynamic_params", "open_positions", "summary",
               "edge_buckets", "fair_prob_buckets", "recent_fills"):
        assert key in parsed
    assert parsed["open_positions"]["real"] == []
    assert parsed["summary"]["real"]["n"] == 0
