import time

from bot import db, ev_line_tracker as lt


def test_schedule_early_marks_then_denser_near_kickoff_and_a_close():
    s = lt.schedule(0, 10 * 3600)
    assert s[:6] == [5, 15, 30, 60, 120, 300]
    assert all(b > a for a, b in zip(s, s[1:]))
    last2h = [x for x in s if x >= 8 * 3600]
    gaps = [b - a for a, b in zip(last2h, last2h[1:])]
    assert max(gaps) <= 600 + 1e-6               # every 10 min (or tighter) in the last 2 h
    assert s[-1] == 10 * 3600 - 30               # the close: 30 s before kickoff
    assert all(x < 10 * 3600 for x in s)


def test_schedule_bet_close_to_kickoff_and_live():
    assert lt.schedule(0, 200)[:4] == [5, 15, 30, 60] and lt.schedule(0, 200)[-1] == 170
    assert lt.schedule(100, 50) == []            # placed after the start: nothing pregame
    assert lt.schedule(0, None, live=True) == list(lt.LIVE_S)


def test_next_due_takes_the_latest_missed_slot_only():
    planned = [5, 15, 30, 60]
    assert lt.next_due(planned, set(), 40) == 30         # 5 and 15 are skipped, never back-filled
    assert lt.next_due(planned, {30}, 40) is None
    assert lt.next_due(planned, set(), 3) is None


def test_kalshi_book_prices_our_side():
    book = {"yes_dollars": [["0.40", "10"], ["0.42", "5"]], "no_dollars": [["0.55", "7"], ["0.56", "3"]]}
    y = lt.side_quote_from_kalshi_book(book, "yes")
    assert (y["venue_ask"], y["venue_bid"], y["venue_ask_qty"]) == (0.44, 0.42, 3.0)   # yes ask = 1 - best no bid
    n = lt.side_quote_from_kalshi_book(book, "no")
    assert (n["venue_ask"], n["venue_bid"]) == (0.58, 0.56)
    assert abs(y["venue_mid"] - 0.43) < 1e-9


def test_polymarket_bbo_prices_long_and_short():
    bbo = {"longQuote": {"value": "0.61"}, "shortQuote": {"value": "0.41"}, "bestBid": {"value": "0.59"}}
    assert lt.side_quote_from_pm_bbo(bbo, "long")["venue_mid"] == 0.6
    s = lt.side_quote_from_pm_bbo(bbo, "short")
    assert (s["venue_ask"], s["venue_bid"]) == (0.41, 0.39)


def test_line_moves_are_signed_for_us():
    f = {"line": 47.5}
    assert lt._line_move_for_us({**f, "outcome": "over"}, 48.5) == 1      # we have the lower total
    assert lt._line_move_for_us({**f, "outcome": "under"}, 48.5) == -1
    g = {"line": -6.5}
    assert lt._line_move_for_us({**g, "outcome": "cover"}, -7.5) == 1      # market now lays 7.5, we lay 6.5
    assert lt._line_move_for_us({**g, "outcome": "no_cover"}, -7.5) == -1


def test_moves_close_and_summary():
    fill = {"ts": 0, "fill_price": 0.50, "fair_prob": 0.55, "line": None, "outcome": "KC"}
    marks = [{"due_s": 60, "ts": 61, "venue_mid": 0.52, "venue_ask": 0.53, "fair_prob": 0.56, "n_books": 3},
             {"due_s": 300, "ts": 301, "venue_mid": 0.49, "venue_ask": 0.50, "fair_prob": 0.53, "n_books": 3},
             {"due_s": 900, "ts": 999, "venue_mid": 0.6, "venue_ask": 0.6, "fair_prob": 0.6, "n_books": 3}]
    mv = lt.moves(fill, marks)
    assert abs(mv[0]["venue_move"] - 0.02) < 1e-9 and abs(mv[0]["sharp_move"] - 0.01) < 1e-9 and abs(mv[0]["clv"] - 0.06) < 1e-9
    c = lt.close_of(mv, start_ts=500)              # the 999 mark is after kickoff
    assert c["due_s"] == 300 and abs(c["clv"] - 0.03) < 1e-9
    s = lt.summary([(fill, mv, 500)], now=1000)
    assert s["1m"]["venue_move"]["n"] == 1 and s["1m"]["venue_move"]["our_way"] == 1.0
    assert s["5m"]["venue_move"]["against"] == 1.0
    assert s["close"]["clv"]["mean"] == c["clv"]
    assert lt.at(mv, 3600) is None                          # not taken yet: no stand-in
    s2 = lt.summary([(fill, mv, 5000)], now=1000)           # game not started: no close yet, only "latest"
    assert s2["close"]["clv"]["n"] == 0 and s2["latest"]["clv"]["n"] == 1


def _fill(**kw):
    base = dict(ts=time.time() - 40, sport="nfl", family="game", match_key="nflgame|x", event_ref="E1",
                venue="kalshi", ref="KX-1", outcome="KC", team=None, line=None, away="BUF", home="KC",
                game_date="2026-11-27", side="yes", dry_run=1, fill_price=0.5, size_dollars=2.0, ask=0.5,
                fair_prob=0.55, n_books=3, fee=0.01, net_edge=0.04)
    base.update(kw)
    with db.get_conn() as conn:
        cols = ",".join(base)
        cur = conn.execute(f"INSERT INTO ev_fills ({cols}) VALUES ({','.join('?' * len(base))})", tuple(base.values()))
        return cur.lastrowid


def test_tick_takes_a_due_mark_records_kickoff_and_never_repeats(monkeypatch):
    db.init_db()
    fid = _fill()
    start = time.time() + 3 * 3600
    ev = {"eventID": "E1", "status": {"startsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start))}}
    monkeypatch.setattr(lt, "sharp_reading", lambda f, e: {"fair_prob": 0.57, "n_books": 3, "sharp_line": None})
    calls = []
    fetch = lambda ids: calls.append(ids) or [ev]
    quote = lambda f: {"venue_ask": 0.53, "venue_bid": 0.51, "venue_mid": 0.52, "venue_ask_qty": 9}
    assert lt.tick(fetch_events=fetch, quote_fn=quote) == 1
    marks = db._acct_select("SELECT * FROM ev_line_marks WHERE fill_id = ?", (fid,))
    assert len(marks) == 1 and marks[0]["due_s"] == 30 and marks[0]["fair_prob"] == 0.57 and marks[0]["venue_mid"] == 0.52
    track = db._acct_select("SELECT * FROM ev_line_track WHERE fill_id = ?", (fid,))[0]
    assert abs(track["start_ts"] - start) < 1
    assert lt.tick(fetch_events=fetch, quote_fn=quote) == 0      # nothing new due: no request at all
    assert len(calls) == 1


def test_tick_stops_tracking_at_kickoff():
    db.init_db()
    lt.ensure()
    fid = _fill(ts=time.time() - 7200)
    with db.get_conn() as conn:
        conn.execute("INSERT INTO ev_line_track (fill_id, start_ts) VALUES (?, ?)", (fid, time.time() - 60))
    assert lt.tick(fetch_events=lambda ids: [], quote_fn=lambda f: {}) == 0
    assert db._acct_select("SELECT done FROM ev_line_track WHERE fill_id = ?", (fid,))[0]["done"] == 1


def test_a_venue_error_still_records_the_sharp_side(monkeypatch):
    db.init_db()
    fid = _fill(source="live")
    monkeypatch.setattr(lt, "sharp_reading", lambda f, e: {"fair_prob": 0.6, "n_books": 2, "sharp_line": None})
    def boom(f):
        raise RuntimeError("book down")
    assert lt.tick(fetch_events=lambda ids: [{"eventID": "E1"}], quote_fn=boom) == 1
    m = db._acct_select("SELECT * FROM ev_line_marks WHERE fill_id = ?", (fid,))[0]
    assert m["fair_prob"] == 0.6 and m["venue_mid"] is None and "book down" in m["error"]
