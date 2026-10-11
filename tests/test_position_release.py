"""Position-slot release (2026-10-11): naked/unknown positions that later
settle or get closed must stop counting toward MAX_CONCURRENT_POSITIONS,
and a fully hedged arb must never free a slot it didn't take."""
from bot import db, executor
from bot.risk_manager import RiskManager


def _naked(ticker, ts=None):
    rid = db.log_naked_position("g|" + ticker, "kalshi", ticker, "yes", 0.5, 2.5,
                                "polymarket_us", "slug", "short", None)
    if ts is not None:
        with db.get_conn() as conn:
            conn.execute("UPDATE naked_positions SET ts = ? WHERE id = ?", (ts, rid))
    return rid


def _rm_with_open(n):
    rm = RiskManager()
    for _ in range(n):
        rm.record_fill_result(0.0, position_closed=False)
    return rm


def test_settled_and_flat_positions_free_their_slots(monkeypatch):
    db.init_db()
    _naked("SETTLED"); _naked("FLAT"); _naked("STILLOPEN")
    states = {"SETTLED": "settled", "FLAT": "flat", "STILLOPEN": "open"}
    monkeypatch.setattr(executor, "_kalshi_position_state", lambda t: states[t])
    rm = _rm_with_open(3)
    assert not rm.can_trade(1.0)[0]
    assert executor.release_settled_positions(rm, counted_since=0) == 2
    assert rm.open_position_count == 1
    assert rm.can_trade(1.0)[0]
    assert [r["filled_ref"] for r in db.open_naked_positions()] == ["STILLOPEN"]
    # a second round frees nothing more
    assert executor.release_settled_positions(rm, counted_since=0) == 0
    assert rm.open_position_count == 1


def test_rows_from_before_this_process_are_resolved_but_not_uncounted(monkeypatch):
    db.init_db()
    _naked("OLD", ts=100.0)
    monkeypatch.setattr(executor, "_kalshi_position_state", lambda t: "settled")
    rm = _rm_with_open(1)          # this slot belongs to something else
    assert executor.release_settled_positions(rm, counted_since=1000.0) == 0
    assert rm.open_position_count == 1
    assert db.open_naked_positions() == []


def test_a_failed_check_leaves_the_slot_held(monkeypatch):
    db.init_db()
    _naked("X")
    def boom(t):
        raise RuntimeError("network")
    monkeypatch.setattr(executor, "_kalshi_position_state", boom)
    rm = _rm_with_open(1)
    assert executor.release_settled_positions(rm, counted_since=0) == 0
    assert rm.open_position_count == 1
    assert len(db.open_naked_positions()) == 1


def test_record_pnl_books_pnl_without_touching_the_open_count():
    rm = _rm_with_open(2)
    rm.record_pnl(0.25)
    assert rm.open_position_count == 2
    assert rm.daily_loss == 0.25
