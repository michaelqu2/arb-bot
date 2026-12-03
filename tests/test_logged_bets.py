"""Logged sportsbook bets (bot/ev_screener.py): graded from the final score, closing price of
your own book, and shown in the Bet Tracker (2026-12-02)."""
from bot import account_sync, ev_screener as es


def _bet(**kw):
    b = {"bet_key": "E1|points-home-game-sp-home|-3.5", "event_id": "E1", "league": "NBA", "event": "A @ B",
         "start_ts": 1000.0, "market": "Spread", "selection": "B -3.5", "book": "draftkings", "fair_p": 0.52,
         "odds": -105}
    b.update(kw)
    return b


def _final(home, away):
    return {"eventID": "E1", "status": {"ended": True, "finalized": True},
            "odds": {"points-home-game-sp-home": {"score": home, "opposingOddID": "points-away-game-sp-away"},
                     "points-away-game-sp-away": {"score": away, "opposingOddID": "points-home-game-sp-home"}}}


def test_auto_grade_win_and_manual_is_never_overwritten():
    a = es.log_bet(_bet(), 10.0)
    b = es.log_bet(_bet(), 10.0)
    es.set_result(b, "loss")                       # your own result stays
    n = es.settle_logged(now=1000 + 3 * 3600, fetch=lambda ids: [_final(110, 100)])
    assert n == 1
    rows = {r["logged_bet_id"]: r for r in es.ledger_rows()}
    assert rows[a]["result"] == "win" and rows[a]["graded"] == "auto"
    assert abs(rows[a]["pnl"] - 10 * (100 / 105)) < 1e-9
    assert rows[b]["result"] == "loss" and rows[b]["graded"] == "manual"


def test_cover_by_exactly_the_line_is_push_and_not_before_game_over():
    a = es.log_bet(_bet(bet_key="E1|points-home-game-sp-home|-10"), 20.0)
    assert es.settle_logged(now=1000 + 3600, fetch=lambda ids: [_final(110, 100)]) == 0   # too early to grade
    es.settle_logged(now=1000 + 3 * 3600, fetch=lambda ids: [_final(110, 100)])
    r = next(x for x in es.ledger_rows() if x["logged_bet_id"] == a)
    assert r["result"] == "push" and r["pnl"] == 0


def test_closing_prices_and_clv_rows():
    import time
    start = time.time() + 3600
    a = es.log_bet(_bet(start_ts=start), 10.0)
    ev = {"eventID": "E1", "odds": {"points-home-game-sp-home": {"byBookmaker": {
        "draftkings": {"odds": "-120", "spread": "-3.5", "available": True}}}}}
    es.update_closes({"E1|points-home-game-sp-home|-3.5": 0.56}, now=start - 60, events_by_id={"E1": ev})
    r = next(x for x in es.ledger_rows() if x["logged_bet_id"] == a)
    entry = 105 / 205
    assert r["clv_kind"] == "pregame" and abs(r["clv_pts"] - (0.56 - entry)) < 1e-9
    assert abs(r["close_ask"] - 120 / 220) < 1e-9            # your book's own last price
    assert r["venue"] == "draftkings" and r["origin"] == "manual" and r["status"] == "open" and r["at_risk"] == 10


def test_no_close_after_start():
    a = es.log_bet(_bet(), 10.0)
    es.update_closes({"E1|points-home-game-sp-home|-3.5": 0.9}, now=2000)   # after the 1000 start
    r = next(x for x in es.ledger_rows() if x["logged_bet_id"] == a)
    assert r["clv_pts"] is None


def test_snapshot_and_book_override():
    b = es.bet_from_snapshot({"bet_key": "E9|points-all-game-ou-over|210.5", "book": "fanduel", "fair_p": "0.5",
                              "selection": "Over 210.5", "league": "NBA"})
    assert b and b["event_id"] == "E9" and b["fair_p"] == 0.5
    assert es.bet_from_snapshot({"bet_key": "nonsense", "book": "fanduel"}) is None
    assert es.bet_from_snapshot({"bet_key": "E9|points-all-game-ou-over|210.5"}) is None   # no book


def test_tracker_shows_logged_bets_and_since_filter(monkeypatch):
    from bot import db
    db.init_db()
    monkeypatch.setattr(account_sync, "_all_ledger_rows", lambda: es.ledger_rows())
    es.log_bet(_bet(), 10.0)
    d = account_sync.api_data()
    assert any(r["venue"] == "draftkings" for r in d["bets"])
    assert d["venue_names"]["draftkings"] == es.book_name("draftkings")
    import time
    d2 = account_sync.api_data(since=time.time() + 60)
    assert not d2["bets"]
