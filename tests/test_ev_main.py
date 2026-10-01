"""
Wiring test for bot/ev_main.py — specifically that a qualifying +EV
opportunity actually reaches bot/ev_executor.py. This is a regression
test for a real gap found during a build-verification pass (2026-09-13):
ev_executor.py was built and fully tested, but nothing in ev_main.py's
polling loop ever called it, so it was dead code that could only ever
run if invoked manually. `python -c "import bot.ev_main"` still passed
and the full test suite still passed the whole time - only an explicit
"does the loop actually call the executor" check like this one would
have caught it.
"""

from datetime import date

from bot import config, db, ev_executor, ev_main
from bot.ev_matcher import MatchedVsSharp
from bot.nfl_ingest import GameSide, NormalizedGame
from bot.risk_manager import RiskManager
from bot.sharp_ingest import NormalizedSharpGame, SharpQuote


def _matched(venue="kalshi"):
    venue_sides = {
        "bears": GameSide(team="bears", ref="v-bears", bid=None, ask=0.40,
                          price_source="test"),
        "panthers": GameSide(team="panthers", ref="v-panthers", bid=None,
                             ask=0.60, price_source="test"),
    }
    venue_record = NormalizedGame(
        venue=venue, sport="nfl", game_date=date(2026, 9, 13), away="bears",
        home="panthers", event_ref="v-g", sides=venue_sides,
        match_key="nflgame|2026-09-13|bears-panthers", game_key="k",
    )
    sharp_sides = {
        "bears": SharpQuote(outcome="bears", fair_prob=0.50, n_books=3),
        "panthers": SharpQuote(outcome="panthers", fair_prob=0.50, n_books=3),
    }
    sharp_record = NormalizedSharpGame(
        sport="nfl", game_date=date(2026, 9, 13), away="bears", home="panthers",
        event_ref="s-g", sides=sharp_sides,
        match_key="nflgame|2026-09-13|bears-panthers", game_key="k",
    )
    return MatchedVsSharp(
        match_key="nflgame|2026-09-13|bears-panthers", game_date=date(2026, 9, 13),
        away="bears", home="panthers", venue=venue, sport="nfl", family="game",
        venue_record=venue_record, sharp_record=sharp_record, flags=[],
    )


def test_process_matched_calls_the_executor_for_a_qualifying_opportunity(
        tmp_path, monkeypatch):
    db_path = tmp_path / "t.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    db.init_db()

    calls = []
    monkeypatch.setattr(
        ev_executor, "execute_ev_opportunity",
        lambda matched, opp, rm, source="pregame": calls.append((matched, opp)))

    matched = _matched()
    ev_main._process_matched(
        matched, 1000.0, ev_main._LOG_EVAL[("nfl", "game")], RiskManager())

    assert len(calls) == 1
    called_matched, called_opp = calls[0]
    assert called_matched is matched
    assert called_opp["outcome"] == "bears"  # the underpriced side (0.40 ask vs 0.50 fair)


def test_process_matched_hands_off_a_live_game_without_logging_or_executing(
        tmp_path, monkeypatch):
    db_path = tmp_path / "t.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    db.init_db()

    exec_calls = []
    log_calls = []
    monkeypatch.setattr(
        ev_executor, "execute_ev_opportunity",
        lambda matched, opp, rm, trade_size_dollars: exec_calls.append(1))

    matched = _matched()
    matched.venue_record.live_state = "Top 3rd"  # Polymarket signal says it's live
    # keep it a strong underpriced opportunity - would clear threshold if processed

    def fake_log_eval(cycle_ts, m, combo):
        log_calls.append((cycle_ts, m, combo))

    ev_main._process_matched(matched, 1000.0, fake_log_eval, RiskManager())

    assert exec_calls == []
    assert log_calls == []


def test_process_matched_does_not_call_executor_when_nothing_clears_threshold(
        tmp_path, monkeypatch):
    db_path = tmp_path / "t.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    db.init_db()

    calls = []
    monkeypatch.setattr(
        ev_executor, "execute_ev_opportunity",
        lambda matched, opp, rm, source="pregame": calls.append((matched, opp)))

    matched = _matched()
    # fair-priced on both sides - after fees, net edge must be negative
    matched.venue_record.sides["bears"].ask = 0.50
    matched.venue_record.sides["panthers"].ask = 0.50

    ev_main._process_matched(
        matched, 1000.0, ev_main._LOG_EVAL[("nfl", "game")], RiskManager())

    assert calls == []


# --- poll_once() concurrency, added 2026-09-20 (Michael: "can we trying
# to drop pregame poll to 1 s or something similar") - the 10 (sport,
# family) pairs now run concurrently via a thread pool instead of one
# after another, since a measured real cycle (64.6s) was almost entirely
# independent network I/O with nothing shared between pairs. -----------


def test_poll_once_calls_every_family_exactly_once(monkeypatch):
    calls = []

    def fake_poll_family(sport, family, cycle_ts, risk_manager):
        calls.append((sport, family))

    monkeypatch.setattr(ev_main, "_poll_family", fake_poll_family)
    ev_main.poll_once(RiskManager())

    assert sorted(calls) == sorted(ev_main._VENUE_INGEST.keys())


def test_poll_once_one_family_erroring_does_not_block_the_others(monkeypatch):
    calls = []

    def fake_poll_family(sport, family, cycle_ts, risk_manager):
        if family == "spread":
            raise RuntimeError("boom")
        calls.append((sport, family))

    monkeypatch.setattr(ev_main, "_poll_family", fake_poll_family)
    ev_main.poll_once(RiskManager())  # must not raise

    expected = {k for k in ev_main._VENUE_INGEST if k[1] != "spread"}
    assert set(calls) == expected


def test_poll_once_genuinely_runs_families_concurrently_not_sequentially(monkeypatch):
    import threading
    import time as _time

    start_barrier = threading.Barrier(len(ev_main._VENUE_INGEST), timeout=5)
    seen_threads = set()
    lock = threading.Lock()

    def fake_poll_family(sport, family, cycle_ts, risk_manager):
        with lock:
            seen_threads.add(threading.get_ident())
        # If poll_once() ran these sequentially, this barrier would time
        # out (each call would be waiting alone) instead of every call
        # reaching it together.
        start_barrier.wait(timeout=5)

    monkeypatch.setattr(ev_main, "_poll_family", fake_poll_family)
    ev_main.poll_once(RiskManager())  # must not raise/time out

    assert len(seen_threads) == len(ev_main._VENUE_INGEST)


# --- Sharp-first ordering in _poll_family(), added 2026-09-21 (Michael:
# "lets fix this completely" - the Polymarket rate-limit fix). Sharp data
# is fetched BEFORE venue ingest now so its match_keys can be passed
# through as `relevant_match_keys`, letting a Polymarket-only +EV
# opportunity (real sharp coverage, no Kalshi counterpart) still get
# priced instead of being dropped by Kalshi-only filtering. -------------


class _FakeSharpRecord:
    def __init__(self, match_key):
        self.match_key = match_key


class _FakeSharpResult:
    def __init__(self, records):
        self.records = records
        self.rejects = []


class _FakeCatalog:
    def __init__(self):
        self.kalshi = []
        self.polymarket = []
        self.rejects = []


def test_poll_family_passes_sharp_match_keys_into_venue_ingest(monkeypatch):
    captured = {}

    def fake_venue_ingest(relevant_match_keys=None):
        captured["relevant_match_keys"] = relevant_match_keys
        return _FakeCatalog()

    monkeypatch.setitem(ev_main._VENUE_INGEST, ("nfl", "game"), fake_venue_ingest)
    monkeypatch.setitem(
        ev_main._SHARP_INGEST, "game",
        lambda sport: _FakeSharpResult([_FakeSharpRecord("k1"), _FakeSharpRecord("k2")]))

    ev_main._poll_family("nfl", "game", 1000.0, RiskManager())

    assert captured["relevant_match_keys"] == {"k1", "k2"}


def test_poll_family_fetches_sharp_before_venue_ingest(monkeypatch):
    order = []

    def fake_sharp_ingest(sport):
        order.append("sharp")
        return _FakeSharpResult([])

    def fake_venue_ingest(relevant_match_keys=None):
        order.append("venue")
        return _FakeCatalog()

    monkeypatch.setitem(ev_main._VENUE_INGEST, ("nfl", "game"), fake_venue_ingest)
    monkeypatch.setitem(ev_main._SHARP_INGEST, "game", fake_sharp_ingest)

    ev_main._poll_family("nfl", "game", 1000.0, RiskManager())

    assert order == ["sharp", "venue"]


def test_poll_family_venue_ingest_failure_does_not_crash_when_sharp_succeeded(monkeypatch):
    monkeypatch.setitem(ev_main._SHARP_INGEST, "game", lambda sport: _FakeSharpResult([]))

    def failing_venue_ingest(relevant_match_keys=None):
        raise RuntimeError("boom")

    monkeypatch.setitem(ev_main._VENUE_INGEST, ("nfl", "game"), failing_venue_ingest)

    ev_main._poll_family("nfl", "game", 1000.0, RiskManager())  # must not raise
