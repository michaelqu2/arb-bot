"""
Tests for the naked_positions table (bot/db.py) and its viewer/resolver
CLI (bot/naked_positions.py) — the alert-only safety net Michael chose
2026-09-16 over building automated unwind logic. Uses the same temp-DB
pattern test_report.py already established (monkeypatch config.DB_PATH,
db.init_db(), then read back with a real sqlite3 connection) rather than
mocking sqlite itself, since the whole point is proving the real SQL
round-trips correctly.
"""

import sqlite3

from bot import db, naked_positions


def _make_db(tmp_path, monkeypatch):
    db_path = tmp_path / "t.db"
    monkeypatch.setattr("bot.config.DB_PATH", str(db_path))
    db.init_db()
    return db_path


def test_log_naked_position_round_trips(tmp_path, monkeypatch):
    db_path = _make_db(tmp_path, monkeypatch)
    row_id = db.log_naked_position(
        "mlb|2026-09-20|SD@SF", "kalshi", "K-TICK", "yes", 0.40, 5.0,
        "polymarket_us", "P-SLUG", "short", 0.41)
    assert row_id is not None

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM naked_positions WHERE id = ?",
                       (row_id,)).fetchone()
    conn.close()
    assert row["game_key"] == "mlb|2026-09-20|SD@SF"
    assert row["filled_platform"] == "kalshi"
    assert row["filled_price"] == 0.40
    assert row["resolved"] == 0
    assert row["resolved_ts"] is None


def test_naked_positions_main_lists_open_positions(tmp_path, monkeypatch, capsys):
    db_path = _make_db(tmp_path, monkeypatch)
    db.log_naked_position(
        "mlb|2026-09-20|SD@SF", "kalshi", "K-TICK", "yes", 0.40, 5.0,
        "polymarket_us", "P-SLUG", "short", 0.41)

    monkeypatch.setattr("sys.argv", ["naked_positions", "--db", str(db_path)])
    rc = naked_positions.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "1 OPEN NAKED POSITION" in out
    assert "mlb|2026-09-20|SD@SF" in out
    assert "kalshi K-TICK" in out
    assert "--resolve 1" in out


def test_naked_positions_main_with_no_rows_says_so(tmp_path, monkeypatch, capsys):
    db_path = _make_db(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.argv", ["naked_positions", "--db", str(db_path)])
    rc = naked_positions.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "No open naked positions." in out


def test_naked_positions_resolve_removes_it_from_the_open_listing(
        tmp_path, monkeypatch, capsys):
    db_path = _make_db(tmp_path, monkeypatch)
    row_id = db.log_naked_position(
        "mlb|2026-09-20|SD@SF", "kalshi", "K-TICK", "yes", 0.40, 5.0,
        "polymarket_us", "P-SLUG", "short", 0.41)

    monkeypatch.setattr(
        "sys.argv",
        ["naked_positions", "--db", str(db_path), "--resolve", str(row_id)])
    rc = naked_positions.main()
    assert rc == 0
    capsys.readouterr()

    monkeypatch.setattr("sys.argv", ["naked_positions", "--db", str(db_path)])
    naked_positions.main()
    out = capsys.readouterr().out
    assert "No open naked positions." in out

    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT resolved, resolved_ts FROM naked_positions WHERE id = ?",
        (row_id,)).fetchone()
    conn.close()
    assert row[0] == 1
    assert row[1] is not None


def test_naked_positions_resolve_unknown_id_reports_failure(tmp_path, monkeypatch, capsys):
    db_path = _make_db(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "sys.argv", ["naked_positions", "--db", str(db_path), "--resolve", "999"])
    rc = naked_positions.main()
    out = capsys.readouterr().out
    assert rc == 1
    assert "No OPEN naked position with id 999" in out


def test_naked_positions_main_before_any_table_exists(tmp_path, monkeypatch, capsys):
    """A brand-new DB (or one from before this feature existed) has no
    naked_positions table yet - must report cleanly, not crash."""
    db_path = tmp_path / "empty.db"
    conn = sqlite3.connect(db_path)
    conn.close()
    monkeypatch.setattr("sys.argv", ["naked_positions", "--db", str(db_path)])
    rc = naked_positions.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "No naked_positions table yet" in out
