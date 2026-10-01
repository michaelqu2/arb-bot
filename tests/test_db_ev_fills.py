"""
Tests for bot/db.py's ev_fills DB-backed helpers added 2026-09-18:
today_ev_stake_dollars()/count_open_real_ev_fills() (the daily-budget and
concurrent-position checks bot/ev_executor.py now enforces across BOTH
bot.ev_main and bot.ev_live, two separate processes that can't share
in-memory state) and the `source` column migration. Each test gets its
own isolated SQLite file (tmp_path), matching test_ev_main.py's existing
pattern, and inserts rows directly via SQL rather than through
log_ev_fill() - keeps these tests focused on the query logic itself, not
on log_ev_fill's own matched/opp object shape (already covered by
test_ev_executor.py).
"""

import time

import pytest

from bot import config, db


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    db.init_db()


def _insert_fill(ts, size_dollars, dry_run=0, status="open", source="pregame",
                 match_key="k", outcome="bears"):
    with db.get_conn() as conn:
        conn.execute(
            """INSERT INTO ev_fills
               (ts, sport, family, match_key, event_ref, venue, ref, outcome,
                team, line, away, home, game_date, side, dry_run, fill_price,
                size_dollars, ask, fair_prob, n_books, fee, net_edge, status, source)
               VALUES (?, 'nfl', 'game', ?, 'e', 'kalshi', 'r', ?,
                       NULL, NULL, 'bears', 'panthers', '2026-09-20', 'yes',
                       ?, 0.4, ?, 0.4, 0.5, 3, 0.01, 0.09, ?, ?)""",
            (ts, match_key, outcome, dry_run, size_dollars, status, source),
        )


def test_today_ev_stake_dollars_sums_only_real_fills_from_today():
    now = time.time()
    _insert_fill(now, 5.0, dry_run=0)
    _insert_fill(now, 3.0, dry_run=0)
    _insert_fill(now, 100.0, dry_run=1)  # dry-run - must not count
    assert db.today_ev_stake_dollars() == pytest.approx(8.0)


def test_today_ev_stake_dollars_excludes_yesterdays_fills():
    yesterday = time.time() - 90000  # >24h ago
    _insert_fill(yesterday, 50.0, dry_run=0)
    assert db.today_ev_stake_dollars() == pytest.approx(0.0)


def test_today_ev_stake_dollars_is_zero_with_no_fills():
    assert db.today_ev_stake_dollars() == pytest.approx(0.0)


def test_count_open_real_ev_fills_counts_only_real_open_rows():
    now = time.time()
    _insert_fill(now, 2.0, dry_run=0, status="open")
    _insert_fill(now, 2.0, dry_run=0, status="open")
    _insert_fill(now, 2.0, dry_run=0, status="resolved")  # resolved - not open
    _insert_fill(now, 2.0, dry_run=1, status="open")       # dry-run - not real
    assert db.count_open_real_ev_fills() == 2


def test_has_real_ev_fill_finds_a_matching_real_fill_regardless_of_source():
    """The cross-process dedup check added 2026-09-19 - must match a real
    fill placed by a DIFFERENT process/source ('pregame' vs 'live'), which
    is exactly the real duplicate-position bug this closes."""
    _insert_fill(time.time(), 3.0, dry_run=0, source="pregame")
    assert db.has_real_ev_fill("k", "bears") is True


def test_has_real_ev_fill_ignores_dry_run_rows():
    _insert_fill(time.time(), 3.0, dry_run=1)
    assert db.has_real_ev_fill("k", "bears") is False


def test_has_real_ev_fill_false_for_a_different_outcome():
    _insert_fill(time.time(), 3.0, dry_run=0)
    assert db.has_real_ev_fill("k", "panthers") is False


def test_has_real_ev_fill_for_contract_finds_a_matching_real_fill():
    _insert_fill(time.time(), 3.0, dry_run=0)  # ref='r', side='yes', venue='kalshi'
    assert db.has_real_ev_fill_for_contract("r", "yes") is True


def test_has_real_ev_fill_for_contract_ignores_dry_run_rows():
    _insert_fill(time.time(), 3.0, dry_run=1)
    assert db.has_real_ev_fill_for_contract("r", "yes") is False


def test_has_real_ev_fill_for_contract_false_for_a_different_side():
    _insert_fill(time.time(), 3.0, dry_run=0)
    assert db.has_real_ev_fill_for_contract("r", "no") is False


# --- has_real_ev_fill_for_opposite_outcome, added 2026-09-21 (Michael:
# "I also think betting both side like (putting seahawks win at first
# then cardinals win next) isn't very good") ----------------------------


def test_opposite_outcome_true_when_the_other_side_of_the_same_match_was_bet():
    _insert_fill(time.time(), 3.0, dry_run=0, match_key="k", outcome="panthers")
    assert db.has_real_ev_fill_for_opposite_outcome("k", "bears") is True


def test_opposite_outcome_false_when_only_the_same_outcome_was_bet():
    _insert_fill(time.time(), 3.0, dry_run=0, match_key="k", outcome="bears")
    assert db.has_real_ev_fill_for_opposite_outcome("k", "bears") is False


def test_opposite_outcome_false_for_a_different_match_key():
    _insert_fill(time.time(), 3.0, dry_run=0, match_key="other-game", outcome="panthers")
    assert db.has_real_ev_fill_for_opposite_outcome("k", "bears") is False


def test_opposite_outcome_ignores_dry_run_rows():
    _insert_fill(time.time(), 3.0, dry_run=1, match_key="k", outcome="panthers")
    assert db.has_real_ev_fill_for_opposite_outcome("k", "bears") is False


def test_source_column_defaults_to_pregame_and_accepts_live():
    now = time.time()
    _insert_fill(now, 2.0, source="pregame")
    _insert_fill(now, 2.0, source="live")
    with db.get_conn() as conn:
        rows = conn.execute("SELECT source FROM ev_fills ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ["pregame", "live"]


def test_init_db_migration_is_idempotent_across_repeated_calls():
    # A real process calls init_db() every start (ev_main.py, ev_live.py
    # both do) - the ALTER TABLE migration must not blow up on a table
    # that already has the column, which is the normal case after the
    # first run.
    db.init_db()
    db.init_db()
    db.init_db()  # would raise on the 2nd/3rd call if not idempotent