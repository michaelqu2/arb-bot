"""
Tests for bot/db.py's arb_fills DB-backed helpers, added 2026-09-22
alongside wiring bot/live_detector.py to real execution (Michael: "wire
to the fast path"). This table is the cross-process dedup guard between
bot.main and bot.live_detector, which now both independently call
executor.execute_matched_opportunity() - see the table's own SCHEMA
comment for the real double-execution risk this closes. Each test gets
its own isolated SQLite file (tmp_path), matching test_db_ev_fills.py's
existing pattern.
"""

import sqlite3

import pytest

from bot import config, db


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    db.init_db()


def test_has_arb_fill_attempt_false_when_nothing_recorded():
    assert db.has_arb_fill_attempt("mlb|2026-09-22|SF@LAD") is False


def test_record_then_has_arb_fill_attempt_true():
    row_id = db.record_arb_fill_attempt(
        "mlb|2026-09-22|SF@LAD", "main", "KALSHI-TICK", "pm-slug", 0.45, 0.50, 10.0)
    assert row_id is not None
    assert db.has_arb_fill_attempt("mlb|2026-09-22|SF@LAD") is True


def test_record_arb_fill_attempt_stores_the_full_context():
    row_id = db.record_arb_fill_attempt(
        "mlb|2026-09-22|SF@LAD", "live_detector", "KALSHI-TICK", "pm-slug",
        0.45, 0.50, 10.0)
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT game_key, source, kalshi_ref, poly_ref, leg_1_price, "
            "leg_2_price, trade_size_dollars, status FROM arb_fills WHERE id = ?",
            (row_id,)).fetchone()
    assert row == ("mlb|2026-09-22|SF@LAD", "live_detector", "KALSHI-TICK",
                   "pm-slug", 0.45, 0.50, 10.0, "pending")


def test_record_arb_fill_attempt_is_atomic_second_call_loses_the_race():
    """THE real guarantee this table exists for: two processes racing the
    SAME game_key must never both get a row id back - game_key is UNIQUE,
    so the second INSERT hits sqlite3.IntegrityError, caught and turned
    into a None return rather than propagating."""
    first = db.record_arb_fill_attempt(
        "mlb|2026-09-22|SF@LAD", "main", "k1", "p1", 0.4, 0.5, 10.0)
    second = db.record_arb_fill_attempt(
        "mlb|2026-09-22|SF@LAD", "live_detector", "k1", "p1", 0.4, 0.5, 10.0)
    assert first is not None
    assert second is None


def test_record_arb_fill_attempt_different_game_keys_both_succeed():
    first = db.record_arb_fill_attempt(
        "mlb|2026-09-22|SF@LAD", "main", "k1", "p1", 0.4, 0.5, 10.0)
    second = db.record_arb_fill_attempt(
        "mlb|2026-09-22|NYY@BOS", "main", "k2", "p2", 0.4, 0.5, 10.0)
    assert first is not None
    assert second is not None
    assert first != second


def test_resolve_arb_fill_attempt_updates_status_and_pnl():
    row_id = db.record_arb_fill_attempt(
        "mlb|2026-09-22|SF@LAD", "main", "k1", "p1", 0.4, 0.5, 10.0)
    db.resolve_arb_fill_attempt(row_id, "complete", realized_pnl=1.23)
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT status, realized_pnl FROM arb_fills WHERE id = ?",
            (row_id,)).fetchone()
    assert row[0] == "complete"
    assert row[1] == pytest.approx(1.23)


def test_resolve_arb_fill_attempt_naked_leg_has_no_pnl():
    row_id = db.record_arb_fill_attempt(
        "mlb|2026-09-22|SF@LAD", "main", "k1", "p1", 0.4, 0.5, 10.0)
    db.resolve_arb_fill_attempt(row_id, "naked_kalshi")
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT status, realized_pnl FROM arb_fills WHERE id = ?",
            (row_id,)).fetchone()
    assert row[0] == "naked_kalshi"
    assert row[1] is None


# --- 2026-10-10: clean-miss release + retry stats -------------------------

def _rec(key):
    return db.record_arb_fill_attempt(key, "live_detector", "K", "P", 0.4, 0.4, 9.6)


def test_release_after_miss_frees_the_game_key_and_keeps_history():
    key = "cfb|2026-10-10|lsu@kentucky"
    row = _rec(key)
    db.release_arb_fill_after_miss(row)
    assert db.has_arb_fill_attempt(key) is False      # free to retry
    assert db.arb_miss_stats(key)[0] == 1             # history kept
    assert _rec(key) is not None                      # atomic guard still works


def test_miss_stats_counts_only_this_exact_game():
    a = "cfb|2026-10-10|texas a m@missouri"
    b = "cfb|2026-10-10|texas a m@missouri_state"   # shares a prefix, '_' inside
    for key in (a, a, b):
        db.release_arb_fill_after_miss(_rec(key))
    count_a, last_a = db.arb_miss_stats(a)
    assert count_a == 2 and last_a is not None
    assert db.arb_miss_stats(b)[0] == 1
    assert db.arb_miss_stats("cfb|2026-10-10|other@game") == (0, None)
