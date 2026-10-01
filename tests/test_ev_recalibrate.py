"""
Tests for bot/ev_recalibrate.py, added 2026-09-21 (Michael: "dont keep it
stale. keep adapting based on the results and how it works. This should
be dynamic."). Each test gets its own isolated SQLite file (tmp_path),
matching test_db_ev_fills.py's existing pattern, and inserts ev_fills
rows directly via SQL - focused on the recalibration LOGIC, not on
log_ev_fill's own object shape (already covered elsewhere).
"""

import pytest

from bot import config, db, ev_recalibrate as er


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    db.init_db()
    monkeypatch.setattr(er, "MIN_SAMPLE_SIZE", 5)  # keep test fixtures small


def _insert_fill(n_books, ask, fair_prob, realized_pnl, size_dollars=5.0,
                 book_disagreement=None, dry_run=0):
    with db.get_conn() as conn:
        conn.execute(
            """INSERT INTO ev_fills
               (ts, sport, family, match_key, event_ref, venue, ref, outcome,
                team, line, away, home, game_date, side, dry_run, fill_price,
                size_dollars, ask, fair_prob, n_books, book_disagreement, fee,
                net_edge, status, result, realized_pnl, source)
               VALUES (0, 'nfl', 'game', 'k', 'e', 'kalshi', 'r', 'bears',
                       NULL, NULL, 'bears', 'panthers', '2026-09-20', 'yes',
                       ?, ?, ?, ?, ?, ?, ?, 0.01, 0.05, 'resolved', 'win', ?, 'pregame')""",
            (dry_run, ask, size_dollars, ask, fair_prob, n_books,
             book_disagreement, realized_pnl),
        )


def test_skips_single_book_recalibration_below_the_minimum_sample():
    for _ in range(3):  # fewer than MIN_SAMPLE_SIZE (5)
        _insert_fill(n_books=1, ask=0.40, fair_prob=0.60, realized_pnl=+5.0)
    summary = er.recalibrate()
    assert summary["single_book"] is None
    assert db.list_dynamic_params() == []  # nothing written


def test_single_book_recalibration_steps_toward_a_profitable_threshold():
    # 6 fills with a big (~20pt) edge, all winners - profitable.
    for _ in range(6):
        _insert_fill(n_books=1, ask=0.40, fair_prob=0.60, realized_pnl=+5.0)
    summary = er.recalibrate()
    assert summary["single_book"] is not None
    assert summary["single_book"]["n"] == 6
    # Stepped only PARTWAY from the default toward the suggested value,
    # never jumping straight there.
    default = config.EV_SINGLE_BOOK_MIN_EDGE
    new_value = summary["single_book"]["new_value"]
    suggested = summary["single_book"]["suggested"]
    if abs(suggested - default) > 1e-9:
        assert new_value != pytest.approx(suggested)
        assert new_value != pytest.approx(default)
    params = {p["name"]: p for p in db.list_dynamic_params()}
    assert params["EV_SINGLE_BOOK_MIN_EDGE"]["value"] == pytest.approx(new_value)


def test_single_book_recalibration_does_not_move_when_unprofitable():
    # 6 fills with a big edge, but ALL losers - no candidate threshold
    # should qualify (ROI never turns positive).
    for _ in range(6):
        _insert_fill(n_books=1, ask=0.40, fair_prob=0.60, realized_pnl=-5.0)
    summary = er.recalibrate()
    assert summary["single_book"]["suggested"] == summary["single_book"]["current"]
    assert summary["single_book"]["new_value"] == pytest.approx(
        summary["single_book"]["current"])


def test_disagreement_recalibration_prefers_the_tightest_profitable_cap():
    # Low-disagreement fills profitable; high-disagreement fills losers -
    # the recalibration should settle on a tight cap, not a loose one.
    for _ in range(6):
        _insert_fill(n_books=3, ask=0.40, fair_prob=0.50, realized_pnl=+3.0,
                     book_disagreement=0.03)
    for _ in range(6):
        _insert_fill(n_books=3, ask=0.40, fair_prob=0.50, realized_pnl=-3.0,
                     book_disagreement=0.15)
    summary = er.recalibrate()
    assert summary["disagreement"] is not None
    # Suggested value should be small (near the tight/profitable cluster),
    # not anywhere near the losing 0.15 cluster.
    assert summary["disagreement"]["suggested"] < 0.10


def test_disagreement_recalibration_skipped_below_minimum_sample():
    for _ in range(3):
        _insert_fill(n_books=3, ask=0.40, fair_prob=0.50, realized_pnl=+3.0,
                     book_disagreement=0.05)
    summary = er.recalibrate()
    assert summary["disagreement"] is None


def test_dry_run_fills_are_excluded_from_recalibration():
    for _ in range(6):
        _insert_fill(n_books=1, ask=0.40, fair_prob=0.60, realized_pnl=+5.0,
                     dry_run=1)
    summary = er.recalibrate()
    assert summary["single_book"] is None  # only dry-run rows exist


def test_result_is_bounded_within_the_configured_range():
    for _ in range(10):
        _insert_fill(n_books=1, ask=0.10, fair_prob=0.90, realized_pnl=+50.0)
    summary = er.recalibrate()
    lo, hi = er._SINGLE_BOOK_EDGE_BOUNDS
    assert lo <= summary["single_book"]["new_value"] <= hi


def test_get_dynamic_param_falls_back_to_default_before_any_recalibration():
    assert db.get_dynamic_param("EV_SINGLE_BOOK_MIN_EDGE", 0.42) == pytest.approx(0.42)


def test_get_dynamic_param_reflects_a_written_value():
    db.set_dynamic_param("EV_SINGLE_BOOK_MIN_EDGE", 0.22, sample_size=10, note="test")
    assert db.get_dynamic_param("EV_SINGLE_BOOK_MIN_EDGE", 0.42) == pytest.approx(0.22)


def test_get_dynamic_param_fails_closed_on_a_missing_table(monkeypatch, tmp_path):
    # A DB file with no schema at all (never initialized) - must fall
    # back to the default rather than crashing the live matching path.
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "uninitialized.db"))
    assert db.get_dynamic_param("EV_SINGLE_BOOK_MIN_EDGE", 0.42) == pytest.approx(0.42)
