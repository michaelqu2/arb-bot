from bot import config, db, ev_wide


def _row(**kw):
    r = {"book": "kalshi_bot", "feed_copy": True, "check": {"ok": True}, "stale": False, "ev": 0.04, "n_sharp": 2,
         "bet_type": "ml", "decimal": 1 / 0.50, "fair_p": 0.53, "start_ts": 2e9, "live": False,
         "event_id": "E1", "odd_id": "points-home-game-ml-home", "line": None, "league": "NBA",
         "event": "A @ B", "market": "Moneyline", "selection": "B",
         "liq": {"ok": True, "ref": "KXNBAGAME-X-B", "side": "yes"}}
    r.update(kw)
    return r


def test_passes_uses_the_bots_bars(monkeypatch):
    monkeypatch.setattr(config, "MIN_EV_EDGE", 0.02)
    assert ev_wide.passes(_row(), 1e9) is None
    assert ev_wide.passes(_row(feed_copy=False), 1e9) is None    # every exchange line (2026-11-30)
    assert ev_wide.passes(_row(book="polymarket_bot"), 1e9) is None
    assert ev_wide.passes(_row(book="cdna"), 1e9) is None
    assert ev_wide.passes(_row(book="novig"), 1e9)
    assert ev_wide.passes(_row(book="fliff"), 1e9)
    assert ev_wide.passes(_row(check={"ok": False}), 1e9)
    assert ev_wide.passes(_row(n_sharp=1), 1e9)                  # single book needs 15%
    assert ev_wide.passes(_row(ev=0.001), 1e9)
    assert ev_wide.passes(_row(ev=0.5), 1e9)
    assert ev_wide.passes(_row(liq={"ok": False}), 1e9)
    assert ev_wide.passes(_row(start_ts=5e8), 1e9)


def test_step_rechecks_the_book_and_records_once(monkeypatch):
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(config, "MIN_EV_EDGE", 0.02)
    good = {"yes": [[0.50, 100.0]]}
    placed = ev_wide.step([_row()], now=1e9, fetch=lambda ref: good)
    assert len(placed) == 1 and abs(placed[0]["ask"] - 0.50) < 1e-9
    with db.get_conn() as conn:
        row = conn.execute("SELECT book, event_id, odd_id, size_dollars, dry_run FROM ev_bot_placed").fetchone()
    assert row == ("kalshi_bot", "E1", "points-home-game-ml-home", config.EV_TRADE_SIZE_DOLLARS, 1)
    assert ev_wide.step([_row()], now=1e9 + 60, fetch=lambda ref: good) == []   # once per line


def test_step_skips_when_the_fresh_book_lost_the_edge(monkeypatch):
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(config, "MIN_EV_EDGE", 0.02)
    assert ev_wide.step([_row()], now=1e9, fetch=lambda ref: {"yes": [[0.53, 100.0]]}) == []
    assert ev_wide.step([_row()], now=1e9, fetch=lambda ref: None) == []


def test_step_does_nothing_with_real_orders_on(monkeypatch):
    monkeypatch.setattr(config, "EV_DRY_RUN", False)
    called = []
    assert ev_wide.step([_row()], now=1e9, fetch=lambda ref: called.append(ref)) == []
    assert not called


def test_live_needs_a_fresh_sharp_price(monkeypatch):
    monkeypatch.setattr(config, "MIN_EV_EDGE", 0.02)
    assert ev_wide.passes(_row(live=True, sharp_age_s=500), 1e9)
    assert ev_wide.passes(_row(live=True, sharp_age_s=None), 1e9)
    assert ev_wide.passes(_row(live=True, sharp_age_s=30), 1e9) is None


def test_one_bet_per_line_at_the_exchange_with_the_best_ev(monkeypatch):
    monkeypatch.setattr(config, "EV_DRY_RUN", True)
    monkeypatch.setattr(config, "MIN_EV_EDGE", 0.02)
    asks = {"k": .51, "p": .48}
    rows = [_row(liq={"ok": True, "ref": "k", "side": "yes"}),
            _row(book="polymarket_bot", ev=.08, decimal=1 / .48, liq={"ok": True, "ref": "p", "side": "yes"})]
    got = ev_wide.step(rows, now=1e9, fetch=lambda ref: {"yes": [[asks[ref], 100.0]]})
    assert [g["ref"] for g in got] == ["p"]
    with db.get_conn() as conn:
        assert conn.execute("SELECT book, source FROM ev_bot_placed").fetchall() == [("polymarket_bot", "wide")]


def test_each_exchange_is_reread_from_its_own_book(monkeypatch):
    from bot import exchange_depth
    monkeypatch.setattr(exchange_depth, "_kalshi_fetch", lambda t: {"yes": t})
    monkeypatch.setattr(exchange_depth, "_pm_fetch", lambda s: {x: {"long": x} for x in s})
    assert ev_wide._fetch("kalshi_bot", "A", 1.0) == {"yes": "A"}
    assert ev_wide._fetch("polymarket_bot", "B", 1.0) == {"long": "B"}
    assert ev_wide._fetch("cdna", "nope", 1.0) is None
