from bot import combo_watch as cw


def test_book_bid_ask_reads_both_sides():
    book = {"yes_dollars": [["0.40", "10"], ["0.42", "5"]], "no_dollars": [["0.55", "3"], ["0.50", "0"]]}
    assert cw.book_bid_ask(book) == (0.42, 0.45)
    assert cw.book_bid_ask({"yes_dollars": [["0.4", "1"]]}) is None


def test_mark_live_reprices_only_started_legs():
    legs = [{"event": "KXNBAGAME-26DEC13AB", "ticker": "A", "yes_bid": .30, "yes_ask": .34},
            {"event": "KXNBAGAME-26DEC14CD", "ticker": "C", "yes_bid": .60, "yes_ask": .62}]
    starts = {"KXNBAGAME-26DEC13AB": 100.0, "KXNBAGAME-26DEC14CD": 900.0}
    n = cw.mark_live(legs, 500.0, starts=starts.get, book=lambda t: (.50, .52))
    assert n == 1
    assert legs[0]["live"] and legs[0]["yes_bid"] == .50 and legs[0]["px"] == "book"
    assert not legs[1]["live"] and legs[1]["yes_bid"] == .60 and "px" not in legs[1]


def test_game_start_cached_and_unknown_retried_later(monkeypatch):
    cw._START.clear()
    calls = []

    def fetch(path, **kw):
        calls.append(kw)
        return {"milestones": [{"related_event_tickers": [kw["related_event_ticker"]], "start_date": "2026-12-13T20:00:00Z"}]}
    s = cw.game_start("KXNBAGAME-26DEC13AB", now=1.0, fetch=fetch)
    assert s and cw.game_start("KXNBASPREAD-26DEC13AB", now=2.0, fetch=fetch) == s and len(calls) == 1
    cw._START.clear()
    none = lambda path, **kw: (calls.append(kw), {})[1]
    assert cw.game_start("KXX-1", now=10.0, fetch=none) is None
    cw.game_start("KXX-1", now=20.0, fetch=none)
    assert len(calls) == 2           # cached miss
    cw.game_start("KXX-1", now=10.0 + cw.START_RETRY_S + 1, fetch=none)
    assert len(calls) == 3


def test_live_state():
    assert cw.live_state({"n_live": None, "n_legs": 2}) is None
    assert cw.live_state({"n_live": 0, "n_legs": 2}) == "pre-game"
    assert cw.live_state({"n_live": 1, "n_legs": 2}) == "mixed"
    assert cw.live_state({"n_live": 2, "n_legs": 2}) == "in play"


def test_pm_n_live_and_start():
    from bot import pm_combo_watch as pm
    legs = [{"start": 100.0}, {"start": 900.0}, {"start": None}]
    assert pm.n_live_of(legs, 500.0) == 1
    assert pm._start({"gameStartTime": "2026-12-13T21:25:00Z"}) == pm.parse_ts("2026-12-13T21:25:00Z")
    assert pm._start({}) is None


def test_is_break_and_live_break():
    assert cw.is_break({"status": "inprogress", "period_remaining_time": "0:00"}) is True
    assert cw.is_break({"status": "inprogress", "period_remaining_time": "4:10", "last_event_is_timeout": True}) is True
    assert cw.is_break({"status": "halftime"}) is True
    assert cw.is_break({"status": "inprogress", "period_remaining_time": "4:10"}) is False
    assert cw.is_break({"status": "scheduled", "period_remaining_time": "0:00"}) is None
    assert cw.is_break({"status": "closed"}) is None
    assert cw.is_break({"status": "inprogress", "clock": "0:00", "quarter": 2}) is True          # football
    assert cw.is_break({"status": "inprogress", "clock": "7:31", "quarter": 2}) is False
    assert cw.is_break({"status": "live", "match_status": "2nd_set"}) is None                    # tennis: unknown
    brk, play = {"live": True, "gs": {"brk": True}}, {"live": True, "gs": {"brk": False}}
    assert cw.live_break([brk, brk, {"live": False}]) == 1
    assert cw.live_break([brk, play]) == 0
    assert cw.live_break([brk, {"live": True, "gs": None}]) is None
    assert cw.live_break([{"live": False}]) is None


def test_game_state_cached_and_none_for_non_sports(monkeypatch, tmp_path):
    monkeypatch.setattr(cw, "GS_LOG", str(tmp_path / "s.jsonl"))
    cw._MS.clear(); cw._GS.clear()
    calls = []

    def fetch(path, **kw):
        calls.append(path)
        if path == "/milestones":
            return {"milestones": [{"category": "Sports", "type": "basketball_game", "id": "m1"}]}
        return {"live_data": {"details": {"status": "inprogress", "period": 2, "period_remaining_time": "0:00"}}}
    st = cw.game_state("KXNBAGAME-26DEC13AB", now=100.0, fetch=fetch)
    assert st["brk"] is True and st["period"] == 2
    assert cw.game_state("KXNBASPREAD-26DEC13AB", now=105.0, fetch=fetch) == st and len(calls) == 2
    cw._GS.clear()
    assert cw.game_state("KXBTC15M-26DEC140300", now=100.0, fetch=lambda p, **k: {"milestones": [{"category": "Crypto", "type": "x", "id": "y"}]}) is None


def test_reg5_rules():
    import json as _j
    leg = lambda t, ev, bid, ask, live=True: {"ticker": t, "event": ev, "side": "yes", "yes_bid": bid, "yes_ask": ask, "live": live}
    base = {"ts": cw.REG5_TS + 1, "indep_mid": .7, "same_game": 0, "n_live": 1, "live_break": 1}
    r = {**base, "legs": _j.dumps([leg("KXNBAGAME-26DEC13AB-A", "KXNBAGAME-26DEC13AB", .9, .92),
                                   leg("KXNHLGAME-26DEC13CD-C", "KXNHLGAME-26DEC13CD", .88, .9, False)])}
    got = {k for k, v in cw.reg5_rows([r]).items() if v}
    assert got == {"l_locked", "l_break_buy", "l_break_sell"}
    crypto = {**r, "legs": _j.dumps([leg("KXBTC15M-26DEC140300-00", "KXBTC15M-26DEC140300", .9, .92)])}
    assert not any(cw.reg5_rows([crypto]).values())
    assert not any(cw.reg5_rows([{**r, "ts": cw.REG5_TS - 10}]).values())
