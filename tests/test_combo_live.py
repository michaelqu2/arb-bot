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
